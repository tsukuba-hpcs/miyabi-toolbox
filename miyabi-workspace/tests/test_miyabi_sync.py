"""miyabi-sync against a local "login node": a fake ssh that runs the remote command with sh on this machine.

Covers the design's acceptance items that need no PBS: publication and reuse, concurrent publishers, a transfer
cut at a tar member boundary (GNU tar exits 0 there), an unknown directory at the target, uncommitted changes,
refused ssh sessions and an older snapshot staying untouched by a newer publication.
"""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "miyabi-sync"
FAKE_SSH = r'''import os, subprocess, sys
args = sys.argv[1:]
while args and args[0].startswith("-"):
    if args.pop(0) == "-o":
        args.pop(0)
command = " ".join(args[1:])  # ssh joins the remote words into one command line for the remote shell
counter = os.environ.get("FAKE_SSH_REFUSALS")
if counter:
    with open(counter) as stream:
        left = int(stream.read() or 0)
    if left > 0:
        with open(counter, "w") as stream:
            stream.write(str(left - 1))
        sys.stderr.write("mux_client_request_session: session request failed: Session open refused by peer\n")
        sys.stderr.write("user@login: Permission denied (publickey).\n")
        sys.exit(255)
cut = os.environ.get("FAKE_SSH_TRUNCATE")
if cut and "publish" in command:
    data = sys.stdin.buffer.read()[:int(cut)]
    sys.exit(subprocess.run(["sh", "-c", command], input=data).returncode)
sys.exit(subprocess.run(["sh", "-c", command]).returncode)
'''
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1"}


def make_writable(path):
    for root, dirs, files in os.walk(path):
        os.chmod(root, 0o755)
        for name in files:
            full = os.path.join(root, name)
            if not os.path.islink(full):
                os.chmod(full, 0o644)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="miyabi-sync-test-"))
        self.addCleanup(lambda: (make_writable(self.tmp), shutil.rmtree(self.tmp)))
        self.repo = self.tmp / "repo"
        self.project = self.tmp / "work" / "demo"
        self.project.mkdir(parents=True)
        (self.tmp / "ssh.py").write_text(FAKE_SSH)
        self.env = {**os.environ, **GIT_ENV, "HOME": str(self.tmp), "MIYABI_SYNC_RETRY_S": "0,0",
                    "MIYABI_SYNC_SSH": f"{sys.executable} {self.tmp / 'ssh.py'}"}
        self.git("init", "-q", "-b", "main", str(self.repo), cwd=self.tmp)
        (self.repo / "pbs").mkdir()
        (self.repo / "pbs" / "job.sh").write_text("#!/bin/bash\necho job\n")
        os.chmod(self.repo / "pbs" / "job.sh", 0o755)
        (self.repo / "src").mkdir()
        for i in range(3):
            (self.repo / "src" / f"m{i}.py").write_text(f"VALUE = {i}\n" + "# padding\n" * 200)
        (self.repo / "train.py").write_text("print('v1')\n")
        self.commit("v1")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def sync(self, *args, env=None, cwd=None):
        process = subprocess.run([sys.executable, str(CLI), "--project-dir", str(self.project),
                                  "--remote-python", sys.executable, *args], cwd=cwd or self.repo,
                                 env={**self.env, **(env or {})}, capture_output=True, text=True, timeout=120)
        lines = process.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, f"stdout must be one JSON object: {process.stdout!r} {process.stderr}")
        result = json.loads(lines[0])
        self.assertEqual(process.returncode == 0, result["ok"], process.stderr)
        return result, process.stderr

    def leftovers(self):
        return sorted(p.name for p in (self.project / "snapshots").glob(".tmp-*"))

    def test_publish_then_reuse(self):
        head = self.git("rev-parse", "HEAD")
        result, _ = self.sync()
        snapshot = self.project / "snapshots" / head
        self.assertEqual(result["snapshot"], str(snapshot))
        self.assertEqual((result["commit"], result["tree"]), (head, self.git("rev-parse", "HEAD^{tree}")))
        self.assertEqual((result["reused"], result["dirty"], result["pushed"]), (False, False, False))
        self.assertEqual((snapshot / "train.py").read_text(), "print('v1')\n")
        self.assertTrue(os.access(snapshot / "pbs" / "job.sh", os.X_OK))
        manifest = json.loads((snapshot / ".miyabi-snapshot.json").read_text())
        self.assertEqual((manifest["tool"], manifest["commit"], manifest["archive_sha256"]),
                         ("miyabi-sync", head, result["archive_sha256"]))
        for root, dirs, files in os.walk(snapshot):
            for path in [root] + [os.path.join(root, n) for n in files]:
                self.assertFalse(os.lstat(path).st_mode & 0o222, f"{path} is writable")
        self.assertFalse((snapshot / ".git").exists())
        self.assertEqual(self.git("rev-parse", f"refs/miyabi/published/{head}"), head)
        self.assertEqual(self.leftovers(), [])
        again, _ = self.sync()
        self.assertEqual((again["reused"], again["archive_sha256"]), (True, result["archive_sha256"]))

    def test_newer_commit_leaves_older_snapshot_alone(self):
        first, _ = self.sync()
        (self.repo / "train.py").write_text("print('v2')\n")
        self.commit("v2")
        second, _ = self.sync()
        self.assertNotEqual(first["snapshot"], second["snapshot"])
        self.assertEqual((Path(first["snapshot"]) / "train.py").read_text(), "print('v1')\n")
        self.assertEqual((Path(second["snapshot"]) / "train.py").read_text(), "print('v2')\n")

    def test_older_revision_and_subdirectory(self):
        old = self.git("rev-parse", "HEAD")
        (self.repo / "train.py").write_text("print('v2')\n")
        self.commit("v2")
        (self.repo / "train.py").write_text("uncommitted\n")  # irrelevant to an older revision
        result, _ = self.sync(old, cwd=self.repo / "src")
        self.assertEqual((result["commit"], result["dirty"]), (old, False))
        snapshot = Path(result["snapshot"])
        self.assertTrue((snapshot / "pbs" / "job.sh").is_file(), "the whole tree, not only src/")
        self.assertEqual((snapshot / "train.py").read_text(), "print('v1')\n")

    def test_dirty_worktree_is_refused_unless_allowed(self):
        (self.repo / "train.py").write_text("print('edited')\n")
        result, _ = self.sync()
        self.assertEqual(result["error"]["code"], "dirty_worktree")
        self.assertEqual(result["error"]["paths"], ["train.py"])  # " M train.py": the leading blank matters
        self.assertFalse((self.project / "snapshots").exists())
        self.git("mv", "src/m0.py", "src/renamed file.py")
        result, _ = self.sync()
        self.assertEqual(sorted(result["error"]["paths"]), ["src/renamed file.py", "train.py"])
        self.git("reset", "-q", "--hard")
        self.git("checkout", "--", "train.py")
        (self.repo / "new_module.py").write_text("x = 1\n")  # untracked, not ignored
        result, _ = self.sync()
        self.assertEqual(result["error"]["code"], "dirty_worktree")
        self.assertIn("new_module.py", result["error"]["paths"])
        result, stderr = self.sync("--allow-dirty")
        self.assertTrue(result["dirty"])
        self.assertIn("WITHOUT", stderr)
        self.assertFalse((Path(result["snapshot"]) / "new_module.py").exists())

    def test_pushed_follows_remote_tracking_branches(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        result, stderr = self.sync()
        self.assertTrue(result["pushed"])
        self.assertNotIn("no remote-tracking branch", stderr)

    def test_unknown_directory_at_target_is_not_touched(self):
        head = self.git("rev-parse", "HEAD")
        target = self.project / "snapshots" / head
        target.mkdir(parents=True)
        (target / "notes.txt").write_text("someone else's\n")
        result, _ = self.sync()
        self.assertEqual(result["error"]["code"], "target_conflict")
        self.assertEqual(sorted(p.name for p in target.iterdir()), ["notes.txt"])
        self.assertEqual(self.leftovers(), [])

    def test_empty_or_foreign_snapshot_is_a_conflict(self):
        head = self.git("rev-parse", "HEAD")
        (self.project / "snapshots" / head).mkdir(parents=True)
        self.assertEqual(self.sync()[0]["error"]["code"], "target_conflict")

    def test_writable_snapshot_is_a_conflict(self):
        result, _ = self.sync()
        snapshot = Path(result["snapshot"])
        os.chmod(snapshot / "src", 0o755)
        result, _ = self.sync()
        self.assertEqual(result["error"]["code"], "target_conflict")
        self.assertIn("writable", result["error"]["message"])

    def test_truncated_at_member_boundary_is_not_published(self):
        head = self.git("rev-parse", "HEAD")
        archive = self.tmp / "a.tar"
        with open(archive, "wb") as stream:
            subprocess.run(["git", "archive", "--format=tar", head], cwd=self.repo, stdout=stream, check=True)
        with tarfile.open(archive) as tar:
            cut = tar.getmembers()[-1].offset  # the stream ends right before the last member's header
        probe = self.tmp / "probe"
        probe.mkdir()
        subprocess.run(["sh", "-c", f"head -c {cut} {archive} | tar -x -C {probe}"], check=True)  # tar says 0
        result, _ = self.sync(env={"FAKE_SSH_TRUNCATE": str(cut)})
        self.assertEqual(result["error"]["code"], "transfer_incomplete")
        self.assertFalse((self.project / "snapshots" / head).exists())
        self.assertEqual(self.leftovers(), [])
        self.assertEqual([p.name for p in (self.project / "snapshots").iterdir()], [])
        retry, _ = self.sync()
        self.assertFalse(retry["reused"])

    def test_concurrent_publishers_leave_one_snapshot(self):
        with ThreadPoolExecutor(4) as pool:
            results = [r for r, _ in pool.map(lambda _: self.sync(), range(4))]
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertEqual(sorted(r["reused"] for r in results), [False, True, True, True])
        self.assertEqual(len({r["snapshot"] for r in results}), 1)
        self.assertEqual([p.name for p in (self.project / "snapshots").iterdir()], [results[0]["commit"]])

    def test_refused_sessions_are_retried_then_reported(self):
        counter = self.tmp / "refusals"
        counter.write_text("2")
        result, _ = self.sync(env={"FAKE_SSH_REFUSALS": str(counter)})
        self.assertTrue(result["ok"])
        (self.repo / "train.py").write_text("print('v2')\n")
        self.commit("v2")
        counter.write_text("3")
        result, _ = self.sync(env={"FAKE_SSH_REFUSALS": str(counter)})
        self.assertEqual(result["error"]["code"], "ssh_sessions_full")

    def test_missing_project_and_bad_revision(self):
        result, _ = self.sync("no-such-rev")
        self.assertEqual(result["error"]["code"], "unknown_revision")
        process = subprocess.run([sys.executable, str(CLI), "--project-dir", str(self.tmp / "absent"),
                                  "--remote-python", sys.executable], cwd=self.repo, env=self.env,
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(process.stdout)["error"]["code"], "project_missing")


if __name__ == "__main__":
    unittest.main()
