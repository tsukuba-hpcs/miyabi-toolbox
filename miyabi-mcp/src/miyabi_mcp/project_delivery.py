"""A workstation's rebuildable record of project delivery attempts."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from . import deliver
from .util import compact


class Receipts:
    def __init__(self, directory: Path):
        self.path = directory / "deliveries.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS attempts (
                    msg_id TEXT PRIMARY KEY,
                    attempt_id TEXT NOT NULL,
                    outcome TEXT NOT NULL
                )
            """)

    def send(self, message: dict, directory: Path) -> dict:
        msg_id, attempt_id = message["msg_id"], message["attempt_id"]
        with closing(sqlite3.connect(self.path)) as db:
            prior = db.execute("SELECT outcome FROM attempts WHERE msg_id=? AND attempt_id=?",
                               (msg_id, attempt_id)).fetchone()
            if prior:
                return json.loads(prior[0])
            outcome = deliver.send(message["deliver"], message["message"], state_dir=directory,
                                   notification_id=message["notification_id"], msg_id=msg_id)
            db.execute("""
                INSERT INTO attempts VALUES (?, ?, ?)
                ON CONFLICT(msg_id) DO UPDATE SET attempt_id=excluded.attempt_id, outcome=excluded.outcome
            """, (msg_id, attempt_id, compact(outcome)))
            db.commit()
            return outcome

    def acknowledge(self, messages: list[str]) -> None:
        if messages:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.executemany("DELETE FROM attempts WHERE msg_id=?", [(message,) for message in messages])
