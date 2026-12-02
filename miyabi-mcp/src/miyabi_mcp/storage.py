"""Project database and its explicit file-ledger cutover."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .util import Lock, MiyabiError, compact, read_json, read_lines

DATABASE = "ledger.sqlite3"
LEGACY_OBJECTS = {
    "submissions": "submissions/*/record.json",
    "requests": "requests/*.json",
    "plans": "plans/*.json",
    "notifications": "notifications/N-*.json",
}
SCHEMA = """
CREATE TABLE objects (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (kind, key)
);
CREATE TABLE jobs (
    number TEXT PRIMARY KEY,
    submit_id TEXT NOT NULL UNIQUE
);
CREATE TABLE events (
    month TEXT NOT NULL,
    line INTEGER NOT NULL,
    id TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL,
    PRIMARY KEY (month, line)
);
CREATE TABLE metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO metadata VALUES ('dirty', '0');
PRAGMA user_version = 1;
"""


def _connect(path: Path) -> sqlite3.Connection:
    # mode=rw fails if a rollback moved the database after this Store was created.
    return sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)


def _lock(state: Path) -> Lock:
    # Cover readers and writers with the same cross-node lock, including recovery of a hot journal.
    return Lock(state / "locks" / "sqlite")


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Database:
    def __init__(self, state: Path):
        self.state = state
        self.connection: sqlite3.Connection | None = None

    @contextmanager
    def transaction(self, *, write: bool = False):
        if self.connection is not None:
            yield self.connection
            return
        with _lock(self.state):
            conn = _connect(self.state / DATABASE)
            try:
                if conn.execute("PRAGMA user_version").fetchone() != (1,):
                    raise MiyabiError("ledger_version", "unsupported SQLite ledger schema")
                if conn.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                    raise MiyabiError("ledger_journal", "the project ledger requires DELETE journal mode")
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                self.connection = conn
                yield conn
                if write:
                    if conn.total_changes:
                        conn.execute("UPDATE metadata SET value='1' WHERE key='dirty'")
                    conn.commit()
            finally:
                self.connection = None
                conn.close()

    def get(self, kind: str, key: str) -> dict | None:
        with self.transaction() as db:
            row = db.execute("SELECT body FROM objects WHERE kind=? AND key=?", (kind, key)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, kind: str, key: str, body: dict, *, insert: bool = False) -> None:
        clause = "" if insert else " ON CONFLICT(kind, key) DO UPDATE SET body=excluded.body"
        with self.transaction(write=True) as db:
            db.execute("INSERT INTO objects VALUES (?, ?, ?)" + clause, (kind, key, compact(body)))

    def list(self, kind: str) -> list[tuple[str, dict]]:
        with self.transaction() as db:
            rows = db.execute("SELECT key, body FROM objects WHERE kind=? ORDER BY key", (kind,)).fetchall()
        return [(key, json.loads(body)) for key, body in rows]

    def delete(self, kind: str, keys: list[str]) -> None:
        if keys:
            with self.transaction(write=True) as db:
                db.executemany("DELETE FROM objects WHERE kind=? AND key=?", [(kind, key) for key in keys])

    def bind(self, submit_id: str, number: str) -> None:
        with self.transaction(write=True) as db:
            db.execute("INSERT INTO jobs VALUES (?, ?) ON CONFLICT(number) DO NOTHING", (number, submit_id))
            owner, = db.execute("SELECT submit_id FROM jobs WHERE number=?", (number,)).fetchone()
            if owner != submit_id:
                raise MiyabiError("ledger_conflict", f"job {number} is already bound to {owner}")

    def find(self, number: str) -> dict | None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT body FROM jobs JOIN objects ON key=submit_id AND kind='submissions' WHERE number=?",
                (number,),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def append_event(self, event: dict) -> None:
        with self.transaction(write=True) as db:
            tail = db.execute("SELECT month, line FROM events ORDER BY month DESC, line DESC LIMIT 1").fetchone()
            event_month = event["observed_at"][:7]
            bucket = max(event_month, tail[0]) if tail else event_month
            line = tail[1] + 1 if tail and tail[0] == bucket else 1
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (bucket, line, event["event_id"], compact(event)))

    def events(self, cursor: str | None, limit: int | None) -> tuple[list[dict], str | None]:
        month, line = parse_cursor(cursor)
        with self.transaction() as db:
            rows = db.execute(
                "SELECT month, line, body FROM events WHERE (month, line) > (?, ?) ORDER BY month, line LIMIT ?",
                (month, line, -1 if limit is None else limit),
            ).fetchall()
        next_cursor = f"{rows[-1][0]}:{rows[-1][1]}" if rows else cursor
        return [json.loads(row[2]) for row in rows], next_cursor


def parse_cursor(cursor: str | None) -> tuple[str, int]:
    if not cursor:
        return "", 0
    if not isinstance(cursor, str) or not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2]):[0-9]+", cursor):
        raise MiyabiError("invalid_arguments", "cursor must have the form YYYY-MM:line")
    month, offset = cursor.split(":")
    return month, min(int(offset), 2**63 - 1)


def _legacy_paths(state: Path) -> dict[str, list[Path]]:
    return {kind: sorted(state.glob(pattern)) for kind, pattern in {
        **LEGACY_OBJECTS, "jobs": "jobs/*", "events": "events/*.jsonl",
    }.items()}


def _import(db: sqlite3.Connection, files: dict[str, list[Path]], state: Path) -> dict:
    submissions: dict[str, dict] = {}
    counts = {kind: 0 for kind in files}
    for kind in LEGACY_OBJECTS:
        for path in files[kind]:
            body = read_json(path)
            key = path.parent.name if kind == "submissions" else path.stem
            if not isinstance(body, dict):
                raise MiyabiError("ledger_migration", f"invalid {kind} record at {path}")
            if kind == "submissions":
                if body.get("submit_id") != key:
                    raise MiyabiError("ledger_migration", f"unexpected submit_id at {path}")
                submissions[key] = body
            if kind == "notifications" and body.get("id") != key:
                raise MiyabiError("ledger_migration", f"unexpected notification ID at {path}")
            if kind == "requests" and body.get("submit_id") not in submissions:
                raise MiyabiError("ledger_migration", f"request refers to a missing submission at {path}")
            db.execute("INSERT INTO objects VALUES (?, ?, ?)", (kind, key, compact(body)))
            counts[kind] += 1

    bindings = {}
    for path in files["jobs"]:
        target = path.resolve()
        if target.parent != state / "submissions" or target.name not in submissions:
            raise MiyabiError("ledger_migration", f"job has no matching submission at {path}")
        bindings[path.name] = target.name
    for key, record in submissions.items():
        if job_id := record.get("job_id"):
            number = job_id.split(".", 1)[0]
            if bindings.setdefault(number, key) != key:
                raise MiyabiError("ledger_migration", f"conflicting bindings for job {job_id}")
    db.executemany("INSERT INTO jobs VALUES (?, ?)", bindings.items())
    for record in submissions.values():
        if record.get("job_id") and (record.get("submit") or {}).get("indexed") is False:
            from .submit import submission_index
            from .util import now_iso

            key = f"submitted:{record['submit_id']}"
            entry = {**submission_index(record), "project_dir": str(state.parent), "index_key": key,
                     "at": now_iso()}
            db.execute("INSERT INTO objects VALUES (?, ?, ?)", ("index-pending", key, compact(entry)))

    counts["jobs"] = len(bindings)

    for path in files["events"]:
        for line, text in enumerate(read_lines(path), 1):
            event = json.loads(text)
            if event["job_id"].split(".", 1)[0] not in bindings:
                raise MiyabiError("ledger_migration", f"event for an unbound job at {path}:{line}")
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (path.stem, line, event["event_id"], compact(event)))
            counts["events"] += 1
    return counts


def migrate(state: Path, *, empty_only: bool = False) -> dict:
    """Callers quiesce legacy writers before publish. Startup may initialize an empty project only."""
    with _lock(state):
        path = state / DATABASE
        if path.exists():
            return {"backend": "sqlite", "already_migrated": True}
        files = _legacy_paths(state)
        if empty_only and any(files.values()):
            raise MiyabiError("ledger_migration_required", "quiesce file writers and run ledger-storage migrate first")
        fd, name = tempfile.mkstemp(prefix=".ledger-", suffix=".sqlite3", dir=state)
        os.close(fd)
        temporary = Path(name)
        try:
            db = _connect(temporary)
            try:
                db.executescript(SCHEMA)
                db.execute("BEGIN IMMEDIATE")
                counts = _import(db, files, state)
                db.commit()
                if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise MiyabiError("ledger_migration", "SQLite integrity check failed after import")
            finally:
                db.close()
            os.replace(temporary, path)
            sync_directory(state)
        except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
            raise MiyabiError("ledger_migration", f"could not import file ledger: {exc}") from exc
        finally:
            temporary.unlink(missing_ok=True)
        return {"backend": "sqlite", "imported": counts}


def rollback(state: Path) -> dict:
    """Return to the file ledger only before the database has accepted a write."""
    with _lock(state):
        path = state / DATABASE
        if not path.exists():
            return {"backend": "files", "already_rolled_back": True}
        db = _connect(path)
        try:
            dirty = db.execute("SELECT value FROM metadata WHERE key='dirty'").fetchone()
        finally:
            db.close()
        if dirty != ("0",):
            raise MiyabiError("ledger_has_writes", "SQLite accepted writes; retain the database for recovery")
        fd, name = tempfile.mkstemp(prefix="ledger-rollback-", suffix=".sqlite3", dir=state)
        os.close(fd)
        os.replace(path, name)
        sync_directory(state)
        return {"backend": "files", "retained_database": name}
