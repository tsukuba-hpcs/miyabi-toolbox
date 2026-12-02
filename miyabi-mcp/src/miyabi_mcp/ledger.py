"""The per-project job ledger in <project>/.miyabi-mcp/ and the user-level index (DESIGN.md 7.1–7.7).

Records are replaced atomically; events are append-only and never edited; every write that must not
interleave across login nodes holds a Lock. Ended jobs are final: only a `reconciled` event follows.
"""

from __future__ import annotations

import copy
import json
import os
import socket
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

from .config import Settings
from .storage import DATABASE, Database
from .util import (Lock, MiyabiError, append_line, compact, digest_bytes, now_iso, read_json, read_lines,
                   short_id, write_json)

STATE_KEYS = ("kind", "execution_state", "outcome", "raw_state", "pbs_time", "exit_status", "observed_at",
              "source", "seq")
EXPORTED_KINDS = {"submitted", "queued", "held", "running", "ended", "unknown", "reconciled"}


def host() -> str:
    return socket.gethostname().split(".", 1)[0]


def job_num(job_id: str) -> str:
    return job_id.split(".", 1)[0]


def month(iso: str) -> str:
    return iso[:7]


class Store:
    """One project's ledger."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.state = settings.require_project()
        self.project_dir = settings.project_dir
        self.database = Database(self.state) if (self.state / DATABASE).exists() else None

    def transaction(self):
        return self.database.transaction(write=True) if self.database else nullcontext()

    def read_object(self, path: Path) -> dict | None:
        if self.database:
            return self.database.get(path.parent.name, path.stem)
        return read_json(path)

    def write_object(self, path: Path, body: dict) -> None:
        if self.database:
            self.database.put(path.parent.name, path.stem, body)
        else:
            write_json(path, body)

    # -- paths and locks --------------------------------------------------------------------------------------
    def submission_dir(self, submit_id: str) -> Path:
        return self.state / "submissions" / submit_id

    def job_dir(self, job_id: str) -> Path:
        return self.state / "jobs" / job_num(job_id)

    def locator(self, job_id: str) -> str:
        if self.database:
            return f"miyabi-sqlite:{quote(str(self.state / DATABASE), safe='/')}#job={quote(job_id, safe='')}"
        return str(self.job_dir(job_id) / "record.json")

    def lock(self, name: str, timeout: float = 30) -> Lock:
        return Lock(self.state / "locks" / name, timeout=timeout)

    # -- records ----------------------------------------------------------------------------------------------
    def new_submission(self, record: dict) -> Path:
        submit_id = record["submit_id"]
        directory = self.submission_dir(submit_id)
        directory.mkdir(mode=0o700, parents=True)
        if self.database:
            self.database.put("submissions", submit_id, record, insert=True)
        else:
            write_json(directory / "record.json", record)
        return directory

    def write(self, record: dict) -> None:
        if self.database:
            self.database.put("submissions", record["submit_id"], record)
        else:
            write_json(self.submission_dir(record["submit_id"]) / "record.json", record)

    def read_submission(self, submit_id: str) -> dict | None:
        if self.database:
            return self.database.get("submissions", submit_id)
        return read_json(self.submission_dir(submit_id) / "record.json")

    def bind(self, submit_id: str, job_id: str) -> None:
        if self.database:
            self.database.bind(submit_id, job_num(job_id))
            return
        link = self.job_dir(job_id)
        link.parent.mkdir(parents=True, exist_ok=True)
        target = Path("..") / "submissions" / submit_id
        try:
            os.symlink(target, link)
        except FileExistsError:
            if os.readlink(link) != str(target):
                raise MiyabiError("ledger_conflict", f"job {job_id} is already bound to {os.readlink(link)}")

    def find(self, job_id: str) -> dict | None:
        if self.database:
            return self.database.find(job_num(job_id))
        return read_json(self.job_dir(job_id) / "record.json")

    def records(self) -> Iterator[dict]:
        if self.database:
            yield from (record for _, record in self.database.list("submissions"))
            return
        for path in sorted((self.state / "submissions").glob("*/record.json")):
            record = read_json(path)
            if record:
                yield record

    def update(self, job_id: str, change) -> dict:
        """Read-modify-write one bound record under its job lock."""
        with self.transaction() if self.database else self.lock(f"job-{job_num(job_id)}"):
            record = self.find(job_id)
            if record is None:
                raise MiyabiError("not_in_ledger", f"job {job_id} is not in this project's ledger")
            change(record)
            self.write(record)
            return record

    # -- events -----------------------------------------------------------------------------------------------
    def _append_event(self, event: dict) -> None:
        """Append to the month of the event, or to the newest month file if that is later: a reader's cursor
        has left older files, so an event written into one (clock skew between login nodes, or a month
        turning while the event waited for the lock) would never reach it."""
        with self.lock("events"):
            directory = self.state / "events"
            newest = max((path.stem for path in directory.glob("*.jsonl")), default="")
            append_line(directory / f"{max(month(event['observed_at']), newest)}.jsonl", compact(event))

    def apply(self, job_id: str, observation: dict, source: str, *, observed_ts: float | None,
              correction_of: str | None = None, note: str | None = None) -> dict | None:
        """Record an observation as the next event when it changes the job's state. Returns the event.

        `observed_ts` is when the PBS query behind the observation started (None only for a correction, which
        rests on evidence rather than a query). An observation whose query started before the one behind the
        recorded state is older than that state and is dropped: two refreshes at once (an agent's call and
        notifyd, say) can finish in either order, and the older one applied last would take the state back
        (running -> held) and record changes that never happened.
        """
        kind = observation["kind"]
        if kind == "reconciled" and not (correction_of and note):
            raise MiyabiError("invalid_arguments", "a reconciled event needs correction_of and note (the evidence)")
        with self.transaction() if self.database else self.lock(f"job-{job_num(job_id)}"):
            record = self.find(job_id)
            if record is None:
                raise MiyabiError("not_in_ledger", f"job {job_id} is not in this project's ledger")
            last = record.get("state") or {}
            if kind != "reconciled":
                if last.get("execution_state") == "ended":
                    return None
                if observed_ts is not None and observed_ts < float(last.get("observed_ts") or 0):
                    return None
                if (observation["execution_state"], observation["raw_state"]) == (
                        last.get("execution_state"), last.get("raw_state")):
                    return None
            seq = int(record.get("seq") or 0) + 1
            event = {
                "event_id": f"miyabi-pbs:{job_id}:{seq}", "job_id": job_id, "seq": seq, "kind": kind,
                "observed_at": now_iso(), "observer": host(), "source": source,
                "execution_state": observation["execution_state"], "outcome": observation["outcome"],
                "raw_state": observation["raw_state"], "locator": self.locator(job_id),
            }
            for key in ("pbs_time", "exit_status", "usage", "token", "pbs"):
                if observation.get(key) is not None:
                    event[key] = observation[key]
            if record.get("client_ref"):
                event["client_ref"] = record["client_ref"]
            if correction_of:
                event["correction_of"] = correction_of
                event["note"] = note
            before = copy.deepcopy(record)
            record["seq"] = seq
            record["state"] = {key: event.get(key) for key in STATE_KEYS}
            stamps = [stamp for stamp in (observed_ts, last.get("observed_ts")) if stamp is not None]
            if stamps:
                record["state"]["observed_ts"] = max(stamps)
            # Where the job ran, raw: a later observation without these fields keeps the earlier values.
            placement = {**(last.get("pbs") or {}), **(event.get("pbs") or {})}
            if placement:
                record["state"]["pbs"] = placement
            if event.get("usage"):
                record["usage"] = event["usage"]
            if event.get("token") is not None:
                record["token_reported"] = event["token"]
            self._commit(record, before, event)
            if self.database and event["execution_state"] == "ended":
                from .notify import evaluate_job

                evaluate_job(self, job_id)
            if self.database and event["execution_state"] == "ended":
                self.stage_index({"type": "ended", "job_id": job_id, "outcome": event["outcome"],
                                  "usage": event.get("usage"), "at": event["observed_at"]},
                                 event["event_id"])
        if event["execution_state"] == "ended":
            if self.database:
                self.flush_index()
            else:
                index_append(self.settings, {"type": "ended", "job_id": job_id, "project_dir": str(self.project_dir),
                                             "outcome": event["outcome"], "usage": event.get("usage"),
                                             "at": event["observed_at"]})
        return event

    def note(self, job_id: str, kind: str, raw_state: str, **extra: Any) -> dict:
        """A non-state event (cancel_requested, cancel_failed, annotated): it consumes a seq but changes no state.

        cancel_requested makes a later signal exit count as cancelled; cancel_failed (qdel refused) undoes that.
        """
        with self.transaction() if self.database else self.lock(f"job-{job_num(job_id)}"):
            record = self.find(job_id)
            if record is None:
                raise MiyabiError("not_in_ledger", f"job {job_id} is not in this project's ledger")
            last = record.get("state") or {}
            seq = int(record.get("seq") or 0) + 1
            event = {"event_id": f"miyabi-pbs:{job_id}:{seq}", "job_id": job_id, "seq": seq, "kind": kind,
                     "observed_at": now_iso(), "observer": host(), "source": "miyabi-mcp",
                     "execution_state": last.get("execution_state", "unknown"),
                     "outcome": last.get("outcome", "unknown"), "raw_state": raw_state,
                     "locator": self.locator(job_id), **extra}
            before = copy.deepcopy(record)
            record["seq"] = seq
            if kind in {"cancel_requested", "cancel_failed"}:
                record["cancel_requested"] = kind == "cancel_requested"
            self._commit(record, before, event)
            return event

    def _commit(self, record: dict, before: dict, event: dict) -> None:
        """Write the record that takes `seq`, then append its event (job lock held).

        The other order repeats an event ID: once the event is appended, a failed record write (a full /work
        quota still lets a small append through) leaves `seq` behind and the next event reuses it. If the
        append fails, the record is put back, so it never claims an event the log lacks.
        """
        self.write(record)
        if self.database:
            self.database.append_event(event)
            return
        try:
            self._append_event(event)
        except BaseException:
            self.write(before)
            raise

    def events(self, cursor: str | None = None, limit: int | None = None) -> tuple[list[dict], str | None]:
        """Events in append order from `cursor` ("YYYY-MM:<lines consumed>")."""
        if self.database:
            return self.database.events(cursor, limit)
        start_month, start_line = (cursor.split(":", 1) if cursor else ("", "0"))
        start_line_n = int(start_line)
        result: list[dict] = []
        next_cursor = cursor
        for path in sorted((self.state / "events").glob("*.jsonl")):
            name = path.stem
            if name < start_month:
                continue
            skip = start_line_n if name == start_month else 0
            for index, line in enumerate(read_lines(path)):
                if index < skip:
                    continue
                if limit is not None and len(result) >= limit:
                    return result, next_cursor
                result.append(json.loads(line))
                next_cursor = f"{name}:{index + 1}"
        return result, next_cursor

    # -- idempotency keys and plans ---------------------------------------------------------------------------
    def request_path(self, key: str) -> Path:
        return self.state / "requests" / (digest_bytes(key.encode("utf-8")).split(":", 1)[1][:32] + ".json")

    def plan_path(self, plan_digest: str) -> Path:
        return self.state / "plans" / (plan_digest.split(":", 1)[-1][:32] + ".json")


    def stage_index(self, entry: dict, key: str) -> None:
        body = {"at": now_iso(), "project_dir": str(self.project_dir), **entry}
        if self.database:
            self.database.put("index-pending", key, {**body, "index_key": key})
        else:
            index_append(self.settings, body)

    def flush_index(self) -> None:
        if self.database is None:
            return
        with self.transaction():
            entries = self.database.list("index-pending")
            for _, entry in entries:
                index_append(self.settings, entry)
            self.database.delete("index-pending", [key for key, _ in entries])


# -- user level ---------------------------------------------------------------------------------------------------

def _user_lock(settings: Settings, name: str, timeout: float = 30) -> Lock:
    return Lock(settings.user_dir / "locks" / name, timeout=timeout)


@contextmanager
def submit_lock(settings: Settings):
    with _user_lock(settings, "submit", timeout=120):
        registry = read_json(settings.user_dir / "projects.json", {}) or {}
        projects = {Path(name) for name in (registry.get("projects") or {})}
        if settings.project_dir:
            projects.add(settings.project_dir)
        for project in sorted(projects):
            if (project / ".miyabi-mcp" / DATABASE).is_file():
                Store(settings.with_project(str(project))).flush_index()
        yield


def register_project(settings: Settings) -> None:
    if settings.project_dir is None:
        return
    path = settings.user_dir / "projects.json"
    with _user_lock(settings, "projects"):
        data = read_json(path, {"schema_version": 1, "projects": {}})
        entry = data["projects"].setdefault(str(settings.project_dir), {"first_used": now_iso()})
        entry["last_used"] = now_iso()
        write_json(path, data)


def index_append(settings: Settings, entry: dict) -> None:
    entry = {"at": now_iso(), **entry}
    with _user_lock(settings, "index"):
        path = settings.user_dir / "index" / f"{month(entry['at'])}.jsonl"
        key = entry.get("index_key")
        if key and any(json.loads(line).get("index_key") == key for line in read_lines(path)):
            return
        append_line(path, compact(entry))


def index_entries(settings: Settings) -> Iterator[dict]:
    for path in sorted((settings.user_dir / "index").glob("*.jsonl"), reverse=True):
        for line in reversed(list(read_lines(path))):
            yield json.loads(line)


def index_owner(settings: Settings, job_id: str) -> str | None:
    """The project directory that submitted (or adopted) `job_id`, from the user index."""
    number = job_num(job_id)
    for entry in index_entries(settings):
        if entry.get("type") in {"submitted", "adopted"} and job_num(entry.get("job_id", "")) == number:
            return entry.get("project_dir")
    return None


def index_owners(settings: Settings) -> dict[str, str]:
    """Job number -> owning project directory for every job in the user index, in one pass (newest wins)."""
    owners: dict[str, str] = {}
    for entry in index_entries(settings):
        if entry.get("type") in {"submitted", "adopted"} and entry.get("job_id") and entry.get("project_dir"):
            owners.setdefault(job_num(entry["job_id"]), entry["project_dir"])
    return owners


def new_submit_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + short_id(3)
