"""The notification daemon on the agent's machine, and the listener for Claude Code (DESIGN.md 9.3, 9.4).

An agent starts the daemon after submitting (`notifyd ensure`): it polls miyabi-mcp every --poll-seconds
(the server's notify_poll_seconds, written into the commands it returns), delivers on this machine,
reports back, and exits after two polls with nothing left to deliver, telling the server why it exited.
On a Miyabi login node it calls miyabi-mcp directly; elsewhere it runs `ssh <alias> <launcher> notify poll`.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from . import config, deliver as delivery
from .config import LAUNCHER
from .context import identify_host
from .util import Lock, MiyabiError, check_notifier, compact, now, now_iso, ok, read_json, write_json, digest_json

DEFAULT_POLL_SECONDS = config.NOTIFY_POLL_SECONDS
INBOX_KEEP_S = 7 * 86400   # an inbox is removed this long after its notification was acknowledged or closed
CLEAN_EVERY_S = 3600
TRANSIENT = (MiyabiError, OSError, subprocess.TimeoutExpired)


@dataclass
class Options:
    notifier: str
    remote: str | None = None            # ssh alias of the login node; None when running on it
    remote_launcher: str | None = None   # bin/miyabi-mcp on the login node
    poll_seconds: int = DEFAULT_POLL_SECONDS
    idle_polls: int = 2
    fail_notify_after: int = 3
    started_by: str = "run"              # ensure, listen or run: recorded when the daemon starts

    project_exec: tuple[str, ...] = ()
    remote_project_dir: str | None = None
    receiver_id: str | None = None

    def __post_init__(self) -> None:
        check_notifier(self.notifier)
        if self.idle_polls < 0:
            raise MiyabiError("invalid_arguments", "--idle-polls must be zero or positive")
        if self.receiver_id:
            check_notifier(self.receiver_id)
        if self.project_exec or self.remote_project_dir:
            if (self.remote or not self.remote_project_dir or not Path(self.remote_project_dir).is_absolute()
                    or not self.remote_launcher or not Path(self.remote_launcher).is_absolute()):
                raise MiyabiError("project_transport", "project transport requires an absolute project and launcher")

    def argv(self) -> list[str]:
        argv = ["--notifier", self.notifier, "--poll-seconds", str(self.poll_seconds),
                "--idle-polls", str(self.idle_polls), "--fail-notify-after", str(self.fail_notify_after),
                "--started-by", self.started_by]
        if self.remote_project_dir:
            argv += ["--remote-project-dir", self.remote_project_dir, "--remote-launcher", self.remote_launcher]
            if self.project_exec:
                argv += ["--project-exec-json", compact(list(self.project_exec))]
        elif self.remote:
            argv += ["--remote", self.remote, "--remote-launcher", self.remote_launcher or "miyabi-mcp"]
        return argv


def short_host() -> str:
    return socket.gethostname().split(".", 1)[0]


def on_miyabi() -> bool:
    return identify_host(socket.gethostname())[0] != "unknown" or bool(os.environ.get("MIYABI_MCP_WORK"))


def state_dir() -> Path:
    """On Miyabi under /work/<group>/<user>/.miyabi-mcp/notifyd (never $HOME); elsewhere the XDG state dir."""
    if os.environ.get("MIYABI_MCP_NOTIFYD_DIR"):
        return Path(os.environ["MIYABI_MCP_NOTIFYD_DIR"])
    if on_miyabi():
        return config.load().user_dir / "notifyd"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "miyabi-mcp" / "notifyd"


def local_commands() -> dict:
    """Named delivery commands of this machine (never taken from a notification)."""
    if on_miyabi():
        path = config.load().user_dir / "config.json"
    else:
        path = Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "miyabi-mcp" / "config.json"
    return (read_json(path, {}) or {}).get("deliver_commands", {})


# -- talking to miyabi-mcp ----------------------------------------------------------------------------------------

# ssh's master connection carries a limited number of sessions at once (sshd MaxSessions: on Miyabi the 11th was
# refused, 11-06), and every MCP client that reaches Miyabi through it holds one while it runs. ssh then falls back
# to a direct connection, which BatchMode cannot log in with, so the error ends in "Permission denied (publickey)".
REFUSED = "Session open refused by peer"
SESSIONS_FULL = "refused another session"
SESSION_RETRY_S = (2.0, 5.0)  # a short session (a poll, a check) frees its place within seconds


def _remote(opts: Options, args: list[str], timeout: float = 120) -> dict:
    ssh = os.environ.get("MIYABI_MCP_SSH", "ssh")
    # ssh hands the remote shell one command line: quote every argument (JSON outcomes contain quotes).
    command = shlex.join([opts.remote_launcher or "miyabi-mcp", *args])
    argv = [ssh, "-T", "-o", "BatchMode=yes", opts.remote, command]
    for wait in (*SESSION_RETRY_S, None):
        try:
            process = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False,
                                     stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MiyabiError("transport", f"ssh to {opts.remote} failed: {exc}") from None
        refused = REFUSED in (process.stderr or "") and not process.stdout.strip()  # nothing ran remotely
        if not refused or wait is None:
            break
        time.sleep(wait)
    try:
        data = json.loads(process.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        detail = (process.stderr or process.stdout).strip()[-500:]
        if refused:
            raise MiyabiError("ssh_sessions_full", f"ssh to {opts.remote}: its master connection {SESSIONS_FULL} "
                              f"({len(SESSION_RETRY_S) + 1} tries in {sum(SESSION_RETRY_S):.0f} s). One ssh connection "
                              "to Miyabi carries at most 10 sessions at once, and every MCP client that reaches "
                              "Miyabi through it (miyabi-mcp serve, pi-env-mcp) holds one while it runs: close the "
                              "ones no longer needed. The master itself is fine; ssh's fallback to a direct "
                              f"connection cannot log in under BatchMode. ssh said: {detail}") from None
        raise MiyabiError("transport", f"ssh to {opts.remote} failed (exit {process.returncode}): {detail}") from None
    if not data.get("ok"):
        error = data.get("error") or {}
        raise MiyabiError(error.get("type", "remote_error"), error.get("message", "miyabi-mcp failed"))
    return data


def _project_call(opts: Options, args: list[str]) -> dict:
    argv = [*opts.project_exec, opts.remote_launcher, "--project-dir", opts.remote_project_dir, *args]
    try:
        process = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False,
                                 stdin=subprocess.DEVNULL)
        result = json.loads(process.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise MiyabiError("transport", f"project-exec notification call failed: {exc}") from exc
    if not isinstance(result, dict):
        raise MiyabiError("transport", "project-exec did not return a notification response")
    if not result.get("ok"):
        error = result.get("error") or {}
        raise MiyabiError(error.get("type", "remote_error"), error.get("message", "project notification call failed"))
    if process.returncode:
        raise MiyabiError("transport", f"project-exec exited {process.returncode}")
    return result


def poll(opts: Options, instance: str | None = None, exiting: str | None = None) -> dict:
    """One poll; `exiting` turns it into this daemon's exit report (idle, stopped or error)."""
    if opts.remote_project_dir:
        extra = ["--interval", str(opts.poll_seconds)] + (["--instance", instance] if instance else [])
        if exiting:
            extra += ["--exiting", exiting]
        return _project_call(opts, ["notify", "poll", "--project-only", "--notifier", opts.notifier,
                                    "--caller", short_host(), *extra])
    if opts.remote:
        extra = ["--interval", str(opts.poll_seconds)] + (["--instance", instance] if instance else []) \
            + (["--exiting", exiting] if exiting else [])
        return _remote(opts, ["notify", "poll", "--notifier", opts.notifier, "--caller", short_host(), *extra])
    from . import notify

    return notify.poll(config.load(), opts.notifier, short_host(), interval=opts.poll_seconds, instance=instance,
                       exiting=exiting)


def report(opts: Options, project_dir: str, msg_id: str, outcome: dict, *, attempt_id: str | None = None) -> str | None:
    """Record one delivery attempt; returns the notification's status after it (failed: given up)."""
    if opts.remote_project_dir:
        if not attempt_id or project_dir != opts.remote_project_dir:
            raise MiyabiError("project_transport", "delivery report does not match this project and lease")
        return _project_call(opts, ["notify", "report", "--msg", msg_id, "--notifier", opts.notifier,
                                    "--attempt-id", attempt_id, "--outcome", compact(outcome)]).get("status")
    if opts.remote:
        return _remote(opts, ["--project-dir", project_dir, "notify", "report", "--msg", msg_id,
                              "--outcome", compact(outcome)]).get("status")
    from . import notify

    return notify.report(config.load(project_dir=project_dir), msg_id, outcome).get("status")


def targets(opts: Options) -> dict:
    """The open notifications this notifier delivers, with their targets (the server changes nothing)."""
    if opts.remote_project_dir:
        return _project_call(opts, ["notify", "targets", "--project-only", "--notifier", opts.notifier])
    if opts.remote:
        return _remote(opts, ["notify", "targets", "--notifier", opts.notifier])
    from . import notify

    return notify.targets(config.load(), opts.notifier)


def check_targets(opts: Options) -> list[dict]:
    """The open notifications whose target this machine cannot reach now, each with the reason."""
    commands, verdicts, problems = local_commands(), {}, []
    for item in targets(opts).get("notifications") or []:
        key = compact(item["deliver"])
        if key not in verdicts:
            verdicts[key] = delivery.check(item["deliver"], commands)
        if verdicts[key]:
            problems.append({"id": item["id"], "name": item.get("name"), "project_dir": item.get("project_dir"),
                             "deliver": item["deliver"], "problem": verdicts[key]})
    return problems


def ensure_checked(opts: Options) -> dict:
    """`notifyd ensure`, the start_command an agent runs right after registering a notification: start the
    daemon unless one runs, then check from here the targets of this notifier's open notifications. One that
    cannot be reached fails the command, so the agent that registered it hears of it in its own turn rather
    than nobody hearing of it once the jobs have ended."""
    result = ensure(opts)
    try:
        problems = check_targets(opts)
    except MiyabiError as exc:  # the daemon runs; only the check could not be made
        return {**result, "target_check": f"not made: {exc}"}
    if problems:
        names = "; ".join(f"{p['id']} ({p.get('name') or 'unnamed'}): {p['problem']}" for p in problems)
        raise MiyabiError("delivery_target_unreachable",
                          f"the daemon of {opts.notifier} runs, but {len(problems)} open notification(s) cannot reach "
                          f"their target from this machine: {names}. Point each at a reachable target with "
                          "notify_update(id=..., deliver={...}) (or notify_cancel it), then run this command again",
                          notifications=problems, daemon=result)
    return {**result, "target_check": "ok"}


# -- the daemon -----------------------------------------------------------------------------------------------------

def _paths(opts: Options) -> dict[str, Path]:
    directory = state_dir()
    if opts.remote_project_dir:
        key = digest_json([opts.project_exec, opts.remote_project_dir]).split(":", 1)[1][:32]
        directory = directory / "projects" / key
    return {"dir": directory, "state": directory / f"{opts.notifier}.json", "log": directory / f"{opts.notifier}.log",
            "lock": directory / "locks" / opts.notifier, "known": directory / f"known-{opts.notifier}.json",
            "closed": directory / f"closed-{opts.notifier}.json", "stop": directory / f"{opts.notifier}.stop"}


def _alive(state: dict | None) -> bool:
    if not state or state.get("status") != "running" or state.get("host") != short_host():
        return False
    try:
        os.kill(int(state["pid"]), 0)
    except (OSError, ValueError, KeyError):
        return False
    return True


def status(opts: Options) -> dict:
    paths = _paths(opts)
    state = read_json(paths["state"])
    return ok(running=_alive(state), state=state, state_dir=str(paths["dir"]), log=str(paths["log"]))


def _running(opts: Options, paths: dict, state: dict) -> dict:
    result = ok(running=True, started=False, pid=state["pid"], notifier=opts.notifier,
                poll_seconds=state.get("poll_seconds"), log=str(paths["log"]))
    if state.get("poll_seconds") != opts.poll_seconds:
        # A running daemon keeps its interval: say so instead of pretending the request was applied.
        result["requested_poll_seconds"] = opts.poll_seconds
        result["note"] = (f"the running daemon polls every {state.get('poll_seconds')} s and keeps that until it "
                          f"exits; to poll every {opts.poll_seconds} s run `notifyd stop`, then this command again")
    return result


def ensure(opts: Options, by: str = "ensure") -> dict:
    """Start the daemon unless one already runs here; return its status.

    A daemon that exits at once without taking over found the lock held: by a predecessor that is
    finishing its exit (or resumed at its exit report). Look again and, if none runs, start another.
    """
    paths = _paths(opts)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    for _attempt in range(3):
        state = read_json(paths["state"])
        if _alive(state):
            return _running(opts, paths, state)
        paths["stop"].unlink(missing_ok=True)
        with open(paths["log"], "ab", buffering=0) as log:
            process = subprocess.Popen([str(LAUNCHER), "notifyd", "run", *replace(opts, started_by=by).argv()],
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                       close_fds=True)
        deadline = time.monotonic() + 15
        while True:
            state = read_json(paths["state"]) or {}
            if state.get("pid") == process.pid and state.get("status") in {"running", "exiting", "exited_idle"}:
                return ok(running=True, started=True, pid=process.pid, notifier=opts.notifier,
                          poll_seconds=opts.poll_seconds, log=str(paths["log"]))
            if process.poll() is not None:
                break
            if time.monotonic() > deadline:
                raise MiyabiError("daemon_failed", f"the notification daemon did not start within 15 s; see {paths['log']}")
            time.sleep(0.2)
        if process.returncode != 0:
            raise MiyabiError("daemon_failed", f"the notification daemon exited ({process.returncode}); see {paths['log']}")
        time.sleep(0.5)
    state = read_json(paths["state"])
    if _alive(state):
        return _running(opts, paths, state)
    holder = Lock(paths["lock"]).holder()
    raise MiyabiError("daemon_failed", f"no notification daemon runs, and a new one cannot take the lock "
                      f"{paths['lock']} (held by {holder!r}): the process holding it is still alive, and the lock "
                      f"goes away when it exits. See {paths['log']}")


def stop(opts: Options) -> dict:
    paths = _paths(opts)
    paths["stop"].parent.mkdir(parents=True, exist_ok=True)
    paths["stop"].write_text(now_iso())
    state = read_json(paths["state"])
    if _alive(state):
        os.kill(int(state["pid"]), signal.SIGTERM)
    return ok(stopping=_alive(state))


def _log(paths: dict, **fields) -> None:
    with open(paths["log"], "a", encoding="utf-8") as stream:
        stream.write(compact({"at": now_iso(), **fields}) + "\n")


def _broken(opts: Options, paths: dict, known: dict, error: str, commands: dict) -> None:
    """Tell every known target that notifications are not getting through."""
    if opts.remote_project_dir:
        return  # Project delivery errors are logged and the leased messages remain recoverable.
    reopen = opts.remote and SESSIONS_FULL not in error  # a full master is running: reopening it does not help
    text = (f"[miyabi-mcp] notification channel broken on {opts.notifier}: {error}. Job notifications are not "
            f"being delivered; the daemon keeps retrying every {opts.poll_seconds} s. "
            + (f"If ssh to {opts.remote} fails, reopen its master connection (ssh -fN {opts.remote}). " if reopen else "")
            + "Check jobs directly with job_list meanwhile.")
    stamp = int(time.time())
    for notification_id, target in known.items():
        outcome = delivery.send(target, text, state_dir=paths["dir"], notification_id=notification_id,
                                msg_id=f"{notification_id}:broken-{stamp}", commands=commands)
        _log(paths, event="broken_notice", notification=notification_id, outcome=outcome)


def _given_up(paths: dict, message: dict, outcome: dict) -> None:
    """The final message of a notification was given up: tell the person at this machine (herdr), if possible."""
    reason = " ".join(str(part) for part in (outcome.get("code"), outcome.get("detail")) if part) \
        or outcome.get("status")
    title = f"miyabi-mcp: notification {message['notification_id']} was not delivered"
    body = (f"Delivery to {compact(message['deliver'])} failed: {reason}. The message was:\n{message['message']}")
    result = delivery.alert(message["deliver"], title, body)
    _log(paths, event="given_up", notification=message["notification_id"], alert=result)


def _clean_inboxes(paths: dict, closed: dict) -> None:
    """Remove the inbox of a notification acknowledged, cancelled or dismissed at least a week ago.
    A delivered one that nobody acknowledged keeps its inbox: its message may be unread."""
    cutoff = now() - timedelta(seconds=INBOX_KEEP_S)
    for notification_id, info in closed.items():
        if info.get("status") not in {"acknowledged", "cancelled", "dismissed"}:
            continue
        if not info.get("at") or datetime.fromisoformat(info["at"]) > cutoff:
            continue
        directory = paths["dir"]
        if info.get("receiver_id"):
            directory = directory / "receivers" / check_notifier(info["receiver_id"])
        box = delivery.inbox(directory, notification_id)
        if box.is_dir():
            shutil.rmtree(box, ignore_errors=True)
            _log(paths, event="inbox_removed", notification=notification_id, status=info["status"])


def _hand_over(opts: Options, paths: dict, lock: Lock, state: dict, instance: str) -> bool:
    """Leave after idle polls without stranding a notification registered meanwhile; True to leave.

    The local state says `exiting` and the lock is free before the server hears of the exit, so an agent
    that registers a notification now starts a new daemon (ensure does not count an exiting one). If the
    exit report finds open notifications, or cannot be sent, this daemon carries on, unless a new one
    already holds the lock. Every write of the state file happens under the lock.
    """
    state["status"] = "exiting"
    write_json(paths["state"], state)
    lock.release()
    try:
        result = poll(opts, instance, exiting="idle")
        busy = bool(result.get("open_count") or result.get("messages") or result.get("errors"))
    except TRANSIENT as exc:
        _log(paths, event="exit_report_failed", error=str(exc))
        busy = True
    try:
        lock.acquire()
    except MiyabiError:
        _log(paths, event="handed_over", holder=lock.holder())
        return True  # a newer daemon took over: leave its state file alone
    if not busy:
        return True
    state["status"] = "running"
    write_json(paths["state"], state)
    _log(paths, event="resumed", reason="work found at the exit report")
    return False


def _parent_pid(opts: Options) -> int | None:
    value = os.environ.get("MIYABI_NOTIFYD_PARENT_PID") if opts.remote_project_dir else None
    if not value:
        return None
    try:
        pid = int(value)
    except ValueError as exc:
        raise MiyabiError("invalid_arguments", "MIYABI_NOTIFYD_PARENT_PID must be a positive PID") from exc
    if pid <= 0:
        raise MiyabiError("invalid_arguments", "MIYABI_NOTIFYD_PARENT_PID must be a positive PID")
    return pid


def _parent_exited(parent_pid: int | None) -> bool:
    return parent_pid is not None and os.getppid() != parent_pid


def run(opts: Options) -> int:
    parent_pid = _parent_pid(opts)
    if _parent_exited(parent_pid):
        return 0
    paths = _paths(opts)
    paths["dir"].mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = Lock(paths["lock"], timeout=0)
    try:
        lock.acquire()
    except MiyabiError:
        print(f"notifyd for {opts.notifier} is already running: {lock.holder()}", flush=True)
        return 0
    stopping = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stopping.update(flag=True))
    instance = f"{short_host()}:{os.getpid()}:{int(time.time())}"
    state = {"notifier": opts.notifier, "pid": os.getpid(), "host": short_host(), "instance": instance,
             "started_at": now_iso(), "started_by": opts.started_by, "remote": opts.remote,
             "poll_seconds": opts.poll_seconds, "status": "running", "failures": 0}
    write_json(paths["state"], state)
    _log(paths, event="started", pid=os.getpid(), host=short_host(), poll_seconds=opts.poll_seconds,
         started_by=opts.started_by, remote=opts.remote)
    commands = local_commands() if not opts.remote_project_dir else {}
    receipts = None
    if opts.remote_project_dir:
        from .project_delivery import Receipts

        receipts = Receipts(paths["dir"])
    known = read_json(paths["known"], {}) or {}
    closed = read_json(paths["closed"], {}) or {}
    idle, failures, troubled, broken_sent = 0, 0, 0, False
    reason, cleaned = "error", None
    try:
        while True:
            if _parent_exited(parent_pid):
                reason = "parent_exited"
                break
            if stopping["flag"] or paths["stop"].exists():
                reason = "stopped"
                break
            more = False
            try:
                poll_started = now_iso()
                result = poll(opts, instance)
                if _parent_exited(parent_pid):
                    reason = "parent_exited"
                    break
                failures = 0
                if receipts:
                    receipts.acknowledge(result.get("acknowledged", []))
                for message in result.get("messages", []):
                    if _parent_exited(parent_pid):
                        break
                    if receipts:
                        directory = paths["dir"] / "receivers" / check_notifier(message["receiver_id"])
                        outcome = receipts.send(message, directory)
                        status = report(opts, message["project_dir"], message["msg_id"], outcome,
                                        attempt_id=message["attempt_id"])
                    else:
                        outcome = delivery.send(message["deliver"], message["message"], state_dir=paths["dir"],
                                                notification_id=message["notification_id"], msg_id=message["msg_id"],
                                                commands=commands)
                        status = report(opts, message["project_dir"], message["msg_id"], outcome)
                    _log(paths, event="delivery", msg_id=message["msg_id"], outcome=outcome, notification=status)
                    if not receipts and status == "failed" and outcome.get("status") not in {"delivered", "uncertain"}:
                        _given_up(paths, message, outcome)
                if _parent_exited(parent_pid):
                    reason = "parent_exited"
                    break
                more = bool(result.get("more"))
            except TRANSIENT as exc:
                failures += 1
                troubled += 1
                idle = 0
                state.update(last_poll_at=now_iso(), failures=failures, last_error=str(exc),
                             polls=state.get("polls", 0) + 1)
                _log(paths, event="poll_failed", failures=failures, error=str(exc))
                if troubled >= opts.fail_notify_after and not broken_sent:
                    _broken(opts, paths, known, str(exc), commands)
                    broken_sent = True
            else:
                errors = result.get("errors") or []
                if errors:
                    # Projects that could not be read may still have open notifications: never idle, and keep
                    # what was known about them.
                    troubled += 1
                    idle = 0
                    closed = {**closed, **(result.get("closed") or {})}
                    known = {key: value for key, value in {**known, **(result.get("targets") or {})}.items()
                             if key not in (result.get("closed") or {})}
                    _log(paths, event="poll_errors", errors=errors)
                    if troubled >= opts.fail_notify_after and not broken_sent:
                        first = errors[0]
                        _broken(opts, paths, known, f"{len(errors)} project(s) could not be polled, e.g. "
                                f"{first.get('project')}: {first.get('message')}", commands)
                        broken_sent = True
                else:
                    troubled, broken_sent = 0, False
                    known = result.get("targets") or {}
                    closed = result.get("closed") or {}
                    idle = idle + 1 if not result.get("open_count") else 0
                # closed first: a listener that misses its id in `known` then finds why in `closed`
                write_json(paths["closed"], closed)
                write_json(paths["known"], known)
                if cleaned is None or time.monotonic() - cleaned > CLEAN_EVERY_S:
                    _clean_inboxes(paths, closed)
                    cleaned = time.monotonic()
                state.update(last_poll_at=now_iso(), failures=0, last_error=None, open=result.get("open_count"),
                             errors=len(errors), polls=state.get("polls", 0) + 1)
                if not errors:
                    # A listener compares its own start with when this poll began: a notification created
                    # while the poll was under way is not in `known` yet, however late the poll ended.
                    state.update(last_ok_at=now_iso(), last_ok_started_at=poll_started)
                if opts.idle_polls > 0 and idle >= opts.idle_polls:
                    if _hand_over(opts, paths, lock, state, instance):
                        reason = "idle"
                        break
                    idle = 0
                    continue  # resumed: poll again at once, which also tells the server it runs
            write_json(paths["state"], state)
            if more:
                continue
            end = time.monotonic() + opts.poll_seconds * 2 ** min(failures, 3)
            while time.monotonic() < end and not stopping["flag"] and not paths["stop"].exists():
                if _parent_exited(parent_pid):
                    break
                time.sleep(min(1.0, max(0.0, end - time.monotonic())))
    except KeyboardInterrupt:
        reason = "stopped"
    finally:
        holding = lock.token is not None
        if holding:
            state["status"] = {"idle": "exited_idle", "stopped": "stopped", "parent_exited": "stopped"}.get(reason, "failed")
            state["stopped_at"] = now_iso()
            write_json(paths["state"], state)
            paths["stop"].unlink(missing_ok=True)
            lock.release()
        _log(paths, event="exited", reason=reason, last_ok_at=state.get("last_ok_at"), handed_over=not holding)
        # With a dead broker there is no transport on which to report the exit.
        if reason not in {"idle", "parent_exited"} and not _parent_exited(parent_pid):
            try:
                poll(opts, instance, exiting=reason)
            except TRANSIENT as exc:
                _log(paths, event="exit_report_failed", error=str(exc))
    return 0


# -- the listener (Claude Code) --------------------------------------------------------------------------------------

def _gone(notification_id: str, opts: Options, paths: dict, box: Path) -> str:
    """Why a notification is no longer open for this notifier, from the closed list the daemon keeps."""
    head = f"[miyabi-mcp] notification {notification_id} is no longer open for notifier {opts.notifier}"
    info = (read_json(paths["closed"], {}) or {}).get(notification_id)
    if info is None:
        return (head + ": it is neither open nor recently closed there. It may belong to another notifier, or the "
                "id may be wrong; notify_list shows each notification's notifier.")
    status, at = info.get("status"), info.get("at")
    if status == "cancelled":
        return head + f": it was cancelled at {at}; nothing will be delivered for it."
    if status == "failed":
        return head + f": its delivery failed at {at}; notify_list shows why."
    delivered = info.get("delivered_at")
    if delivered:
        text = head + (f": it was delivered at {delivered} (written to this machine's inbox; that alone does not "
                       "mean an agent read it)")
        if status in {"acknowledged", "dismissed"}:
            text += f", then {status} at {at}"
    else:
        text = head + f": it was {status} at {at}"
    shown = sorted(box.glob("*.shown"), key=lambda path: path.stat().st_mtime)
    if shown:
        taken = datetime.fromtimestamp(shown[-1].stat().st_mtime).astimezone().replace(microsecond=0).isoformat()
        text += f". The inbox here shows a listener took its last message at {taken}."
    else:
        text += ". Its message is not in this machine's inbox."
    return text + " Check notify_list."


def listen(notification_id: str, opts: Options) -> int:
    """Wait for a message of this notification in the local inbox; print it and exit 0.

    Exit 3 when the notification is no longer open for this notifier (the printed reason says whether it
    was cancelled, delivered or closed earlier, failed, or is not this notifier's), 75 when the daemon
    cannot be kept running.
    """
    from .notify import NOTIFICATION_ID

    if opts.remote_project_dir and (not opts.receiver_id or not NOTIFICATION_ID.fullmatch(notification_id)):
        raise MiyabiError("invalid_arguments", "a project listener needs its receiver ID and notification ID")
    try:
        ensure(opts, by="listen")
    except MiyabiError as exc:
        print(f"[miyabi-mcp] cannot start the notification daemon: {exc.message}", flush=True)
        return 75
    paths = _paths(opts)
    directory = paths["dir"]
    if opts.remote_project_dir:
        directory = directory / "receivers" / opts.receiver_id
    box = delivery.inbox(directory, notification_id)
    started = time.time()
    last_check = time.monotonic()
    while True:
        for path in sorted(box.glob("*.json")):
            shown = path.with_suffix(".shown")
            try:
                os.rename(path, shown)
            except FileNotFoundError:
                continue  # another listener took it
            os.utime(shown)  # its mtime now says when a listener took the message
            print(json.loads(shown.read_text())["message"], flush=True)
            return 0
        if time.monotonic() - last_check > 60:
            last_check = time.monotonic()
            state = read_json(paths["state"]) or {}
            polled_after = bool(state.get("last_ok_started_at")) and \
                datetime.fromisoformat(state["last_ok_started_at"]).timestamp() > started
            known = read_json(paths["known"], {}) or {}
            if polled_after and notification_id not in known and not any(box.glob("*.json")):
                print(_gone(notification_id, opts, paths, box), flush=True)
                return 3
            try:
                ensure(opts, by="listen")
            except MiyabiError as exc:
                print(f"[miyabi-mcp] the notification daemon stopped and cannot restart: {exc.message}", flush=True)
                return 75
        time.sleep(2)
