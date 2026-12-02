"""SQLite storage, migration, submission recovery, and the project protocol."""
from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import shlex
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from base import ROOT, FakePbsCase
from miyabi_mcp import ledger, notify, notifyd, project_notify, storage, tools
from miyabi_mcp.project import Receiver
from miyabi_mcp.util import MiyabiError


class MigrationTests(FakePbsCase):
    def test_import_preserves_records_cursor_and_pending_notification(self):
        result = self.submit(request_key="legacy", notify={"notifier": "workstation"})
        job, number = result["job_id"], result["notify"]["notification"]["id"]
        self.finish(job)
        [message] = notify.poll(self.settings(), "workstation")["messages"]
        notify.report(self.settings(), message["msg_id"], {"status": "delivered"})
        before = self.ok_call("ledger_query", {"refresh": False})["records"]
        events = self.ok_call("ledger_query", {"format": "events", "refresh": False})
        exported = self.ok_call("ledger_query", {"format": "smooth-research", "refresh": False})["observations"]
        state = self.settings().state_dir

        report = storage.migrate(state)
        self.assertEqual(report["imported"]["notifications"], 1)
        self.assertEqual(self.ok_call("ledger_query", {"refresh": False})["records"], before)
        self.assertEqual(self.ok_call("ledger_query", {"format": "events", "refresh": False}), events)
        self.assertEqual(self.ok_call("ledger_query", {"format": "smooth-research", "refresh": False})
                         ["observations"], exported)
        current = ledger.Store(self.settings())
        self.assertEqual(current.read_object(current.request_path("legacy"))["job_id"], job)
        self.assertEqual(current.events(events["next_cursor"], 1), ([], events["next_cursor"]))
        self.assertEqual(project_notify.poll(self.settings(), "workstation")["messages"], [])
        self.assertTrue(Path(storage.rollback(state)["retained_database"]).is_file())
        self.assertIsNone(ledger.Store(self.settings()).database)

        storage.migrate(state)
        project_notify.claim(self.settings(), number, "workstation", "claude-A", {"method": "listener"})
        [replayed] = project_notify.poll(self.settings(), "workstation")["messages"]
        self.assertEqual((replayed["msg_id"], replayed["receiver_id"]), (message["msg_id"], "claude-A"))
        with self.assertRaisesRegex(MiyabiError, "accepted writes"):
            storage.rollback(state)

    def test_invalid_migration_does_not_publish(self):
        state = self.settings().require_project()
        (state / "requests").mkdir()
        request = state / "requests" / "pending.json"
        request.write_text('{"submit_id":"missing"}')
        with self.assertRaisesRegex(MiyabiError, "missing submission"):
            storage.migrate(state)
        self.assertTrue(request.is_file())
        self.assertFalse((state / storage.DATABASE).exists())


class ProjectServiceTests(FakePbsCase):
    def setUp(self):
        super().setUp()
        storage.migrate(self.settings().require_project(), empty_only=True)
        self.alice = Receiver("alice", "workstation", {"method": "listener"})
        self.bob = Receiver("bob", "workstation", {"method": "codex_queue", "thread": "bob-thread",
                                                   "remote": "unix:///tmp/codex-test.sock"})

    def project_settings(self, identity: Receiver | None = None, prefix: tuple[str, ...] = ()):
        return replace(self.settings(), project_service=True, receiver=identity or self.alice, project_exec=prefix)

    def project_call(self, name, args, identity=None, *, expect_ok=True):
        result = tools.run(name, self.project_settings(identity), args)
        if expect_ok:
            self.assertTrue(result["ok"], result)
        return result

    def plan(self, **args):
        args = {"script": str(self.script), "queue": "debug-g", "walltime": "00:02:00",
                "request_key": "request-A", **args}
        planned = self.project_call("job_submit", args)
        self.assertTrue(planned["valid"], planned["checks"])
        return {**args, "dry_run": False, "plan_digest": planned["plan_digest"]}

    def test_submission_binds_retry_and_group_to_the_original_receiver(self):
        args = self.plan(notify={"name": "eval", "expected": 1})
        first = self.project_call("job_submit", args)
        retry = self.project_call("job_submit", args)
        wrong = self.project_call("job_submit", args, self.bob, expect_ok=False)
        self.assertEqual(wrong["error"]["type"], "receiver_mismatch")
        self.assertEqual(first["job_id"], retry["job_id"])
        self.assertEqual(len(self.read_state()["jobs"]), 1)
        self.assertEqual(self.project_call("notify_list", {}, self.bob)["count"], 0)
        self.assertEqual(self.project_call("notify_list", {})["notifications"][0]["jobs"], [first["job_id"]])
        self.assertTrue(first["record"].startswith("miyabi-sqlite:"))
        self.assertFalse((self.settings().state_dir / "jobs").exists())

    def test_index_recovery_replays_without_resubmitting(self):
        args = self.plan()
        with mock.patch.object(ledger, "index_append", side_effect=OSError("cannot append index")):
            broken = self.project_call("job_submit", args, expect_ok=False)
        self.assertFalse(broken["ok"])
        self.assertEqual(len(self.read_state()["jobs"]), 1)
        store = ledger.Store(self.settings())
        self.assertEqual(len(store.database.list("index-pending")), 1)
        retried = self.project_call("job_submit", args)
        self.assertTrue(retried["idempotent"])
        self.assertEqual(store.database.list("index-pending"), [])
        self.assertEqual(len([e for e in ledger.index_entries(self.settings()) if e["type"] == "submitted"]), 1)

    def test_state_event_and_outbox_commit_together(self):
        args = self.plan(notify={"expected": 1})
        made = self.project_call("job_submit", args)
        job, number = made["job_id"], made["notify"]["notification"]["id"]
        self.finish(job)
        with mock.patch.object(notify, "_queue_message", side_effect=OSError("crash before outbox")):
            broken = self.project_call("job_get", {"job_ids": [job]}, expect_ok=False)
        self.assertFalse(broken["ok"])
        store = ledger.Store(self.settings())
        self.assertNotEqual(store.find(job)["state"]["execution_state"], "ended")
        self.assertFalse(any(e["kind"] == "ended" for e in store.events()[0]))
        self.assertEqual(store.read_object(notify._path(store.state, number))["status"], "open")
        self.project_call("job_get", {"job_ids": [job]})
        self.assertEqual(store.find(job)["state"]["execution_state"], "ended")
        self.assertEqual(store.read_object(notify._path(store.state, number))["status"], "fired")

    def test_lease_expires_and_only_target_receiver_can_ack(self):
        made = self.project_call("job_submit", self.plan(notify={"expected": 1}))
        job, number = made["job_id"], made["notify"]["notification"]["id"]
        self.finish(job)
        settings = self.settings()
        [first] = project_notify.poll(settings, "workstation")["messages"]
        self.assertEqual(project_notify.poll(settings, "workstation")["messages"], [])
        self.assertEqual(project_notify.poll(settings, "other-workstation")["messages"], [])
        with mock.patch.object(project_notify, "LEASE_SECONDS", 0):
            from time import time
            current_time = time() + project_notify.BATCH_SIZE * 200
            with mock.patch.object(project_notify.time, "time", return_value=current_time):
                [second] = project_notify.poll(settings, "workstation")["messages"]
        self.assertEqual(first["msg_id"], second["msg_id"])
        self.assertNotEqual(first["attempt_id"], second["attempt_id"])
        self.assertTrue(project_notify.report(settings, "workstation", first["msg_id"], first["attempt_id"],
                                              {"status": "delivered"})["stale"])
        project_notify.report(settings, "workstation", second["msg_id"], second["attempt_id"],
                              {"status": "uncertain"})
        self.assertEqual(project_notify.poll(settings, "workstation")["open_count"], 1)
        store = ledger.Store(settings)
        token = store.read_object(notify._path(store.state, number))["ack_token"]
        args = {"id": number, "msg_id": first["msg_id"], "ack_token": token}
        self.assertIn(first["msg_id"], first["message"])
        self.assertFalse(self.project_call("notify_ack", args, self.bob, expect_ok=False)["ok"])
        self.assertFalse(tools.run("notify_ack", settings, args)["ok"])
        self.assertFalse(self.project_call("notify_ack", {**args, "msg_id": "wrong"}, expect_ok=False)["ok"])
        self.assertEqual(self.project_call("notify_ack", args), self.project_call("notify_ack", args))
        self.assertTrue(project_notify.report(settings, "workstation", second["msg_id"], second["attempt_id"],
                                              {"status": "failed"})["stale"])
        final = project_notify.poll(settings, "workstation")
        self.assertEqual((final["messages"], final["open_count"], final["acknowledged"]), ([], 0, [first["msg_id"]]))

    def test_project_exec_delivers_to_a_scoped_listener(self):
        prefix = (sys.executable, "-c", "import os,sys; os.execv(sys.argv[1], sys.argv[1:])")
        settings = self.project_settings(prefix=prefix)
        created = tools.run("notify_create", settings, {"name": "timer", "timeout": 1})
        self.assertTrue(created["ok"], created)
        notification = created["notification"]["id"]
        store = ledger.Store(settings)
        notify._queue_message(store, notification, "final", "test due", [])
        command = shlex.split(created["daemon"]["listen_command"])
        self.assertEqual(json.loads(command[command.index("--project-exec-json") + 1]), list(prefix))
        self.assertIn("--receiver-id", command)
        options = notifyd.Options("workstation", remote_launcher=str(ROOT / "bin" / "miyabi-mcp"),
                                  project_exec=prefix, remote_project_dir=str(self.project), receiver_id="alice")
        directory = self.project / "local-daemon"
        with mock.patch.dict(os.environ, {"MIYABI_MCP_NOTIFYD_DIR": str(directory)}):
            [message] = notifyd.poll(options)["messages"]
            from miyabi_mcp.project_delivery import Receipts

            paths = notifyd._paths(options)
            paths["dir"].mkdir(parents=True)
            receipt = Receipts(paths["dir"])
            inbox = paths["dir"] / "receivers" / "alice"
            outcome = receipt.send(message, inbox)
            self.assertEqual(outcome, {"status": "delivered"})
            notifyd.report(options, str(self.project), message["msg_id"], outcome, attempt_id=message["attempt_id"])
            output = io.StringIO()
            with mock.patch.object(notifyd, "ensure"), contextlib.redirect_stdout(output):
                self.assertEqual(notifyd.listen(notification, options), 0)
            self.assertIn(message["msg_id"], output.getvalue())
        export = shlex.split(notify.export_command(settings, self.project))
        self.assertEqual(tuple(export[:len(prefix)]), prefix)
        self.assertEqual(export[len(prefix)], str(ROOT / "bin" / "miyabi-mcp"))

    def test_real_stdio_requires_project_metadata_and_isolates_receivers(self):
        params = StdioServerParameters(command=str(ROOT / "bin" / "miyabi-mcp"),
                                       args=["--project-dir", str(self.project), "serve", "--project-service"],
                                       env=dict(os.environ))

        async def main():
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                options = {"version": 1, "role": "agent", "notifier_id": "workstation"}
                alice = {"miyabi/session": {**options, "receiver_id": "alice"}}
                bob = {"miyabi/session": {**options, "receiver_id": "bob", "deliver": self.bob.deliver}}
                result = await session.call_tool("pbs_context", {"include_pbs": False})
                self.assertEqual(result.structuredContent["error"]["type"], "project_session_required")
                notifier = {"miyabi/session": {"version": 1, "role": "notifier", "notifier_id": "workstation"}}
                result = await session.call_tool("pbs_context", {"include_pbs": False}, meta=notifier)
                self.assertEqual(result.structuredContent["project_service"], {"protocol": 1, "poll_seconds": 180})
                result = await session.call_tool("notify_list", {}, meta=notifier)
                self.assertEqual(result.structuredContent["error"]["type"], "project_session_required")
                result = await session.call_tool("pbs_context", {"project": str(self.project.parent)}, meta=alice)
                self.assertEqual(result.structuredContent["error"]["type"], "project_mismatch")
                result = await session.call_tool("notify_create", {"timeout": 60}, meta=bob)
                self.assertFalse(result.isError, result.structuredContent)
                self.assertEqual(result.structuredContent["notification"]["deliver"], self.bob.deliver)
                result = await session.call_tool("notify_list", {}, meta=alice)
                self.assertEqual(result.structuredContent["count"], 0)

        anyio.run(main)

    def test_project_daemon_stays_up_when_idle_polls_is_zero(self):
        options = notifyd.Options("workstation", remote_launcher=str(ROOT / "bin" / "miyabi-mcp"),
                                  remote_project_dir=str(self.project), poll_seconds=1, idle_polls=0)
        seen = []

        def poll(opts, instance=None, exiting=None):
            seen.append(exiting)
            if len(seen) == 3:
                notifyd._paths(opts)["stop"].touch()
            return {"open_count": 0}

        with mock.patch.dict(os.environ, {"MIYABI_MCP_NOTIFYD_DIR": str(self.project / "notifyd")}), \
                mock.patch.object(notifyd, "poll", side_effect=poll), \
                mock.patch.object(notifyd.time, "monotonic", side_effect=itertools.count(0, 2)), \
                mock.patch.object(notifyd.signal, "signal"):
            self.assertEqual(notifyd.run(options), 0)
        self.assertEqual(seen, [None, None, None, "stopped"])

    def test_project_daemon_notices_parent_death_while_waiting(self):
        options = notifyd.Options("workstation", remote_launcher=str(ROOT / "bin" / "miyabi-mcp"),
                                  remote_project_dir=str(self.project), idle_polls=0)
        parent = 2319
        env = {"MIYABI_MCP_NOTIFYD_DIR": str(self.project / "notifyd"), "MIYABI_NOTIFYD_PARENT_PID": str(parent)}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(notifyd, "poll", return_value={"open_count": 0}) as poll, \
                mock.patch.object(notifyd.os, "getppid", side_effect=[parent] * 4 + [1, 1]), \
                mock.patch.object(notifyd.signal, "signal"):
            self.assertEqual(notifyd.run(options), 0)
            state = json.loads(notifyd._paths(options)["state"].read_text())
            self.assertEqual(state["status"], "stopped")
        poll.assert_called_once()
        self.assertEqual(len(poll.call_args.args), 2)  # no parentless exit report

    def test_killed_process_leaves_no_partial_sqlite_write(self):
        state = str(self.settings().state_dir)
        code = """
import sys
import time
from pathlib import Path
from miyabi_mcp.storage import Database

database = Database(Path(sys.argv[1]))
with database.transaction(write=True):
    database.put("test", "uncommitted", {"value": 1})
    print("ready", flush=True)
    time.sleep(30)
"""
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        with subprocess.Popen([sys.executable, "-c", code, state], stdout=subprocess.PIPE,
                              text=True, env=env) as process:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            process.kill()
            process.wait(timeout=5)
        database = storage.Database(Path(state))
        self.assertIsNone(database.get("test", "uncommitted"))
        with database.transaction() as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))


if __name__ == "__main__":
    unittest.main()
