"""job_submit: a dry run produces a checked plan and its digest; a commit with that digest runs qsub.

DESIGN.md 8.3. Checks fail closed; the user-level submit lock serializes the volatile re-checks and qsub
across projects (7.7); an idempotency key returns the job of an earlier call; an uncertain qsub result is
reconciled through MIYABI_SUBMIT_ID in the job's Variable_List before anything is resubmitted.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import subprocess
import time
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import observe, parse, policy as policies, states
from .config import Settings
from .ledger import Store, job_num, new_submit_id, register_project, submit_lock
from .pbs import Pbs
from .project import Receiver
from .util import (MiyabiError, digest_bytes, digest_json, hms_to_seconds, now_iso, ok, pbs_time,
                   seconds_to_hms, within)

# No spaces inside: `python x.py <config.yaml >train.log` and `cat <<EOF >notes.txt` are redirections.
PLACEHOLDER = re.compile(r"<[A-Za-z][A-Za-z0-9_:./-]*>")
CHANGES_DIR = re.compile(r"(?:^|[\s;&|(){}])(?:cd|pushd)(?=\s|;|$)")
CHUNK_RESOURCE = re.compile(r"([A-Za-z_][A-Za-z0-9_.-]*)=[^:=+]+")
# Chunk resources the site's qsub manual lists for select; others are not confirmed (vnode is rejected).
SELECT_RESOURCES = {"mpiprocs", "ompthreads", "mem"}
MIG_SLICE_NOTE = ("PBS assigns the MIG slice and it cannot be chosen. Slices can differ in compute (SM count) and in "
                  "BF16 results, so comparisons that must match bit for bit belong in the same job.")
JOB_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.+-]{0,229}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
JOB_ID_LINE = re.compile(r"\d+(?:\[\])?\.[A-Za-z0-9_.-]+")
FORBIDDEN_OUTPUT = ("/tmp", "/var/tmp", "/dev/shm", "/local")
PLAN_TTL_S = 600
MAX_SCRIPT_BYTES = 1 << 20
RESERVED_ENV = {"MIYABI_SUBMIT_ID", "MIYABI_CLIENT_REF", "MIYABI_PROJECT_DIR", "MIYABI_JOB_RECORD"}
STABLE = ("project_dir", "script_digest", "script_source", "queue", "group", "select", "walltime", "name", "workdir",
          "output", "join", "env", "depend", "array", "labels", "client_ref", "request_key", "interactive", "notify")


class Checks(list):
    def add(self, check_id: str, status: str, detail: str) -> None:
        self.append({"id": check_id, "status": status, "detail": detail})

    @property
    def failed(self) -> list[dict]:
        return [check for check in self if check["status"] == "fail"]


def select_units(select: str) -> int:
    total = 0
    for chunk in select.split("+"):
        match = re.match(r"\s*(\d+)", chunk)
        total += int(match.group(1)) if match else 1
    return total


def check_select(select: str, checks: Checks) -> None:
    """The chunk resources of `select`: malformed chunks and vnode fail, names outside the manual's list warn."""
    malformed, names = [], []
    for chunk in select.split("+"):
        parts = chunk.strip().split(":")
        if parts and parts[0].isdigit():
            parts = parts[1:]
        if not chunk.strip() or chunk.strip().startswith(":") or (not parts and not chunk.strip().isdigit()):
            malformed.append(chunk)
            continue
        for part in parts:
            match = CHUNK_RESOURCE.fullmatch(part)
            if match:
                names.append(match.group(1))
            else:
                malformed.append(chunk)
                break
    if malformed:
        checks.add("select.resources", "fail", "malformed select chunk(s) " + ", ".join(repr(c) for c in malformed)
                   + ": use <count>:<resource>=<value>[:...] joined by +")
    elif "vnode" in names:
        checks.add("select.resources", "fail", "qsub rejects vnode (Unknown Resource): nodes and MIG slices are "
                   "assigned by PBS and cannot be chosen")
    else:
        unconfirmed = sorted(set(names) - SELECT_RESOURCES)
        if unconfirmed:
            checks.add("select.resources", "warn", f"unconfirmed chunk resource(s) {', '.join(unconfirmed)}: the "
                       f"site's qsub manual lists {', '.join(sorted(SELECT_RESOURCES))}; qsub may reject others")
        else:
            checks.add("select.resources", "pass", ", ".join(sorted(set(names))) or "counts only")


def _placeholders(text: str) -> list[str]:
    """`<name>` placeholders left in the script, by line. Whole-line comments are skipped, apart from #PBS
    directives and the #! line, which are read as more than comments. Until 11-06 every comment was checked:
    a `<attempt>` in a remark failed a plan, and the only way past it, allow_placeholders, switched the check
    off for the whole script."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        read = stripped.startswith("#PBS") or (number == 1 and stripped.startswith("#!"))
        if stripped.startswith("#") and not read:
            continue
        found += [f"line {number}: {match}" for match in PLACEHOLDER.findall(line)]
    return found


def _changes_directory(text: str) -> bool:
    """Whether a line outside comments runs cd or pushd (no flow analysis: a hint, not a proof)."""
    return any(CHANGES_DIR.search(line) for line in text.splitlines() if not line.lstrip().startswith("#"))


def directives(text: str) -> list[str]:
    """PBS directive arguments: `#PBS` lines before the first executable line, as qsub reads them."""
    found = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#PBS"):
            found.append(stripped[4:].strip())
        elif stripped.startswith("#"):
            continue
        else:
            break
    return found


def directive_keys(arguments: list[str]) -> dict[str, str]:
    keys = {}
    for argument in arguments:
        try:
            words = shlex.split(argument)
        except ValueError:
            words = argument.split()
        for flag, value in zip(words, words[1:] + [""]):
            if flag in {"-l", "-W"}:
                keys[f"{flag} {value.split('=', 1)[0]}"] = value
            elif flag.startswith("-") and len(flag) == 2:
                keys[flag] = value
    return keys


def _overridden(plan: dict, found: dict[str, str], checks: Checks) -> None:
    """Warn about the script's #PBS lines that the command line (build_argv) overrides with another value; the
    same value changes nothing (11-06: every plan warned about a #PBS -W group_list equal to the project's)."""
    given = {"-q": plan["queue"], "-N": plan["name"], "-l select": f"select={plan['select']}",
             "-l walltime": f"walltime={plan['walltime']}", "-W group_list": f"group_list={plan['group']}"}
    if not plan["interactive"]:
        given.update({"-o": plan["output"] or "the default log", "-j": plan["join"]})
    if plan.get("depend"):
        given["-W depend"] = f"depend={plan['depend']}"
    changed = [f"{key} {found[key]} (it gives {given[key]})" for key in sorted(found)
               if key in given and found[key] != given[key]]
    if changed:
        checks.add("script.directives", "warn", "the command line overrides #PBS " + "; ".join(changed))


def env_string(env: dict[str, str]) -> str:
    parts = []
    for name, value in env.items():
        if "," in value or '"' in value or "'" in value:
            if "'" in value:
                raise MiyabiError("invalid_arguments", f"env {name}: a value with commas cannot contain '")
            value = f"'{value}'"
        parts.append(f"{name}={value}")
    return ",".join(parts)


def _accepts(queue: dict, units: int) -> bool:
    """MIG queues take 1 node and a number of instances from AVAIL_MIG; the others a node range."""
    if queue.get("mig_sizes"):
        return units in queue["mig_sizes"]
    return queue["min_nodes"] <= units <= queue["max_nodes"]


def _shape(queue: dict) -> str:
    sizes = queue.get("mig_sizes")
    if sizes:
        listed = ", ".join(str(n) for n in sizes[:-1]) + (" or " if len(sizes) > 1 else "") + str(sizes[-1])
        return f"{listed} MIG instance" + ("s" if sizes != [1] else "")
    return f"{queue['min_nodes']}–{queue['max_nodes']} nodes"


def _route(queues: list[dict], queue: str, units: int, checks: Checks) -> dict | None:
    top = [q for q in queues if q["name"] == queue and not q.get("parent")]
    if not top:
        child = next((q for q in queues if q["name"] == queue and q.get("parent")), None)
        if child:
            checks.add("queue.name", "fail", f"{queue} is a routing destination; submit to {child['parent']}")
        else:
            checks.add("queue.name", "fail", f"unknown queue {queue}")
        return None
    entry = top[0]
    if entry.get("routing"):
        children = [q for q in queues if q.get("parent") == queue]
        candidates = [q for q in children if _accepts(q, units)]
        if not candidates:
            accepted = "; ".join(f"{q['name']} {_shape(q)}" for q in children)
            checks.add("queue.shape", "fail", f"no destination of {queue} accepts {units} units ({accepted})")
            return None
        route = candidates[0]
    else:
        route = entry
        if not _accepts(route, units):
            checks.add("queue.shape", "fail", f"{queue} accepts {_shape(route)}, not {units}")
            return None
    checks.add("queue.shape", "pass", f"{units} units -> {route['name']}")
    if not route["enabled"]:
        checks.add("queue.status", "fail", f"{route['name']} is not enabled ({route['status']})")
    elif not route["started"]:
        checks.add("queue.status", "warn", f"{route['name']} is not started ({route['status']}); the job will wait")
    else:
        checks.add("queue.status", "pass", route["status"])
    return route


def _code_paths_writable(paths: list[Path]) -> list[str]:
    return [str(path) for path in paths if path.exists() and os.access(path, os.W_OK)]


def build_plan(settings: Settings, store: Store, args: dict, policy: dict) -> tuple[dict, Checks, dict]:
    checks = Checks()
    extra: dict[str, Any] = {}
    # -- script
    interactive = bool(args.get("interactive"))
    if interactive and any(args.get(k) is not None for k in ("script", "script_text", "array", "depend", "output", "join")):
        raise MiyabiError("invalid_arguments", "interactive allocations do not take a script, array, depend, output or join")
    if not interactive and bool(args.get("script")) == bool(args.get("script_text")):
        raise MiyabiError("invalid_arguments", "give exactly one of script (absolute path) or script_text")
    script_source = None
    if args.get("script"):
        path = Path(args["script"])
        if not path.is_absolute():
            raise MiyabiError("invalid_arguments", "script must be an absolute path")
        if not path.is_file():
            raise MiyabiError("invalid_arguments", f"script {path} does not exist")
        if path.stat().st_size > MAX_SCRIPT_BYTES:
            raise MiyabiError("invalid_arguments", "script is larger than 1 MiB")
        text = path.read_text(encoding="utf-8", errors="replace")
        script_source = str(path)
    elif not interactive:
        text = args["script_text"]
        if len(text.encode()) > MAX_SCRIPT_BYTES:
            raise MiyabiError("invalid_arguments", "script_text is larger than 1 MiB")
    else:
        text = ""
    extra["script_text"] = text
    if not interactive:
        syntax = subprocess.run([settings.command("bash"), "-n"], input=text, capture_output=True, text=True,
                                timeout=10, check=False)
        checks.add("script.syntax", "pass" if syntax.returncode == 0 else "fail",
                   "bash -n" if syntax.returncode == 0 else syntax.stderr.strip()[-500:])
        if _changes_directory(text):
            checks.add("script.cwd", "pass", "the script changes directory")
        else:
            checks.add("script.cwd", "warn", "the script never runs cd or pushd: a batch job starts in $HOME, and "
                       "workdir only sets $PBS_O_WORKDIR. If it uses relative paths, add after the #PBS lines: "
                       'cd -- "${PBS_O_WORKDIR:?}" || exit 1')
    placeholders = _placeholders(text)
    shown = "; ".join(placeholders[:10]) + (f"; and {len(placeholders) - 10} more" if len(placeholders) > 10 else "")
    if placeholders and not args.get("allow_placeholders"):
        checks.add("script.placeholders", "fail", f"unfilled placeholders: {shown}. Fill them in; move a remark "
                   "that only looks like one onto a comment line of its own (those are not checked, apart from "
                   "#PBS and #! lines); or pass allow_placeholders=true when the text is meant literally")
    elif placeholders:
        checks.add("script.placeholders", "warn", "allowed by caller: " + shown)
    found = directive_keys(directives(text))
    if args.get("array") or "-J" in found:
        # One plan, budget window and reservation would count a single subjob of the whole array.
        checks.add("array", "fail", "array jobs (array, or #PBS -J in the script) are not supported: their requested "
                   "amount, measured usage, cancellation and notifications are not accounted per subjob yet. "
                   "Submit the members as separate jobs (a notify group with `expected` waits for all of them)")
    # -- resources
    queue = args.get("queue")
    walltime = args.get("walltime")
    if not queue or not walltime:
        raise MiyabiError("invalid_arguments", "queue and walltime are required")
    walltime_s = hms_to_seconds(walltime)
    if not walltime_s:
        raise MiyabiError("invalid_arguments", "walltime must be HH:MM:SS and above zero")
    walltime = seconds_to_hms(walltime_s)
    if interactive and queue not in {"interact-g", "interact-c", "interact-mig"}:
        checks.add("queue.interactive", "fail", "use a top-level interact-g, interact-c or interact-mig queue")
    select = args.get("select") or f"{int(args.get('nodes', 1))}:mpiprocs=1"
    check_select(select, checks)
    units = select_units(select)
    queue_data = observe.queues(settings)
    route = _route(queue_data["queues"], queue, units, checks)
    unit = "mig_instance_hours" if route and route.get("mig") else "node_hours"
    requested = round(units * walltime_s / 3600, 6)
    system = route["system"] if route else None
    if route:
        if walltime_s > route["max_elapse_s"]:
            checks.add("queue.walltime", "fail", f"{walltime} exceeds {route['name']} maximum "
                       f"{seconds_to_hms(route['max_elapse_s'])}")
        else:
            checks.add("queue.walltime", "pass", f"≤ {seconds_to_hms(route['max_elapse_s'])}")
        stop = observe.snapshot(settings, max_age=60).get("scheduled_stop")
        if route.get("remain_elapse_s") is not None and walltime_s > route["remain_elapse_s"]:
            status = "fail" if policy["maintenance"] == "refuse_if_crossing" else "warn"
            checks.add("maintenance", status, f"walltime crosses the scheduled stop {stop}; the job will not start "
                       "before it")
        else:
            checks.add("maintenance", "pass", f"ends before the scheduled stop {stop}")
    # -- group
    projects = route["projects"] if route else []
    group = args.get("group")
    if not group:
        allowed = [p for p in projects if not policy.get("groups") or p in policy["groups"]]
        group = allowed[0] if len(allowed) == 1 else None
    if not group:
        checks.add("group", "fail", f"specify group; eligible: {projects}")
    elif projects and group not in projects:
        checks.add("group", "fail", f"{group} is not eligible for {queue} (eligible: {projects})")
    elif policy.get("groups") and group not in policy["groups"]:
        checks.add("group", "fail", f"policy allows groups {policy['groups']}")
    else:
        checks.add("group", "pass", group)
    # -- policy: queue and per-job caps
    if policy.get("queues") and queue not in policy["queues"]:
        checks.add("policy.queue", "fail", f"policy allows queues {policy['queues']}")
    per_job = policy.get("per_job", {})
    caps = []
    if unit == "node_hours" and "max_nodes" in per_job and units > per_job["max_nodes"]:
        caps.append(f"{units} nodes > {per_job['max_nodes']}")
    if unit == "mig_instance_hours" and "max_mig_instances" in per_job and units > per_job["max_mig_instances"]:
        caps.append(f"{units} MIG instances > {per_job['max_mig_instances']}")
    if "max_walltime" in per_job and walltime_s > hms_to_seconds(per_job["max_walltime"]):
        caps.append(f"walltime {walltime} > {per_job['max_walltime']}")
    cap_key = f"max_{unit}"
    if cap_key in per_job and requested > per_job[cap_key] + 1e-9:
        caps.append(f"{requested} {unit} > {per_job[cap_key]}")
    checks.add("policy.per_job", "fail" if caps else "pass", "; ".join(caps) or f"{requested} {unit} requested")
    # -- name, workdir, output, env, labels
    # Default job name: the client's reference (e.g. an attempt id), else the script's file name.
    name = args.get("name") or re.sub(r"[^A-Za-z0-9_.+-]", "-", args.get("client_ref") or Path(script_source or "job").stem)
    if not JOB_NAME.fullmatch(name) and not args.get("name"):
        name = "j-" + name[:228]
    if not JOB_NAME.fullmatch(name):
        raise MiyabiError("invalid_arguments", "name must start with a letter and use letters, digits, _ . + -")
    workdir = Path(args.get("workdir") or store.project_dir)
    if not workdir.is_absolute() or not workdir.is_dir():
        raise MiyabiError("invalid_arguments", f"workdir {workdir} must be an existing absolute directory")
    output = args.get("output")
    if output:
        if not output.startswith("/"):
            raise MiyabiError("invalid_arguments", "output must be an absolute path")
        if output.startswith(FORBIDDEN_OUTPUT):
            checks.add("output", "fail", f"{output} is node-local or temporary; PBS output there is lost")
        elif output.startswith("/home"):
            checks.add("output", "warn", "/home is small on Miyabi; prefer /work")
        else:
            checks.add("output", "pass", output)
    else:
        checks.add("output", "pass", f"default: {store.state}/logs/{name}-<stamp>-<id>.log")
    env = args.get("env") or {}
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise MiyabiError("invalid_arguments", "env must map names to string values")
    for key, value in env.items():
        if not ENV_NAME.fullmatch(key) or key in RESERVED_ENV or "\n" in value:
            raise MiyabiError("invalid_arguments", f"env {key!r} is not allowed")
    env_string(env)  # validates quoting
    labels = args.get("labels") or {}
    if not isinstance(labels, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in labels.items()):
        raise MiyabiError("invalid_arguments", "labels must map names to string values")
    if args.get("depend"):
        checks.add("depend", "warn", "afterok chains break when a parent fails; prefer a notification group")
    notify = None
    if args.get("notify") is not None:
        from .notify import check_spec, normalize_spec

        try:
            notify = normalize_spec(settings, args["notify"])
        except MiyabiError as exc:
            checks.add("notify", "fail", exc.message)
        else:
            checks.add("notify", *check_spec(store, notify))
    writable = sorted(set(_code_paths_writable([workdir] + ([Path(script_source).parent] if script_source else []))))
    recorded = bool(args.get("client_ref") or (args.get("labels") or {}).get("code_commit"))
    if writable and recorded:
        checks.add("code.mutable", "warn", "this run is tied to a recorded version, but the code it reads at run "
                   "time can still change: writable " + ", ".join(writable) + ". Run from a read-only snapshot "
                   "(e.g. git archive into <project>/snapshots/<commit>, chmod -R a-w) and set workdir to it")
    elif writable:
        checks.add("code.mutable", "pass", "code is read from writable directories (fine for development): "
                   + ", ".join(writable))
    else:
        checks.add("code.mutable", "pass", "code is read from read-only directories")
    plan = {
        "project_dir": str(store.project_dir), "system": system, "interactive": interactive,
        "script_source": script_source, "script_digest": digest_bytes(text.encode("utf-8")),
        "directives": directives(text), "queue": queue, "route": route["name"] if route else None,
        "group": group, "select": select, "units": units, "unit": unit, "walltime": walltime,
        "walltime_s": walltime_s, "requested_unit_hours": requested, "name": name, "workdir": str(workdir),
        "output": output, "join": args.get("join") or "oe", "env": dict(sorted(env.items())),
        "depend": args.get("depend"), "array": args.get("array"), "labels": dict(sorted(labels.items())),
        "client_ref": args.get("client_ref"), "request_key": args.get("request_key"),
        "expected_seconds": args.get("expected_seconds"), "note": args.get("note"), "notify": notify,
    }
    _overridden(plan, found, checks)
    if route and route.get("mig"):
        plan["mig_slice"] = MIG_SLICE_NOTE
    stable = {key: plan[key] for key in STABLE}
    if settings.receiver:
        stable.update(receiver=asdict(settings.receiver), request_key=args.get("request_key"))
    plan["plan_digest"] = digest_json(stable)
    return plan, checks, extra


def volatile_checks(settings: Settings, store: Store, plan: dict, policy: dict) -> Checks:
    """Checks that depend on live state; repeated inside the submit lock.

    The active table must postdate the user's latest qsub acceptance: a cached table read before it misses
    that job, and back-to-back commits would each see room under max_active_jobs (DESIGN.md 8.3).
    """
    checks = Checks()
    pbs = Pbs(settings)
    limits = pbs.limits()["limits"]
    row = next((r for r in limits if r["system"] == plan["system"] and r["project"] == plan["group"]), None)
    reserve = int(policy.get("reserve_accept_slots", 0))
    if row is None:
        checks.add("limit.accept", "warn", f"no --limit row for {plan['group']} on {plan['system']}")
    else:
        accept = row.get("accept") or {}
        room = accept.get("limit", 0) - accept.get("used", 0) - reserve
        checks.add("limit.accept", "pass" if room > 0 else "fail",
                   f"{accept.get('used')}/{accept.get('limit')} accepted, {reserve} reserved")
        run = row.get("run") or {}
        if run and run.get("used", 0) >= run.get("limit", 0):
            checks.add("limit.run", "warn", f"{run['used']}/{run['limit']} running: the job will queue")
    snap = observe.snapshot(settings, max_age=15, newer_than=observe.last_accepted(settings))
    active_ids = {job_num(row["job_id"]) for row in snap["jobs"]}
    records = list(store.records())  # one pass over the ledger: it holds every submission of the project
    project_active = [r for r in records if r.get("job_num") in active_ids]
    if "max_active_jobs" in policy:
        count = len(project_active)
        checks.add("policy.max_active_jobs", "pass" if count < policy["max_active_jobs"] else "fail",
                   f"{count} active in this project; limit {policy['max_active_jobs']}")
    for key, limit in (policy.get("label_limits") or {}).items():
        value = plan["labels"].get(key)
        if value is None:
            continue
        count = sum(1 for r in project_active if (r.get("labels") or {}).get(key) == value)
        checks.add(f"policy.label.{key}", "pass" if count < limit["max_active_jobs"] else "fail",
                   f"{count} active with {key}={value}; limit {limit['max_active_jobs']}")
    checks.extend(policies.window_checks(policy.get("budget_windows", []), policies.project_submissions(records),
                                         plan["unit"], plan["units"] * plan["walltime_s"], "project"))
    if policy.get("budget"):
        # Up-to-date states replace reservations by measurements; stale ones only reserve more.
        with contextlib.suppress(MiyabiError):
            records = observe.refreshed(store, records, snap)
        checks.append(policies.budget_check(policy["budget"], records, plan["unit"],
                                            plan["units"] * plan["walltime_s"]))
    user = policy.get("user") or {}
    if "max_active_jobs" in user:
        count = len(snap["jobs"])
        checks.add("user.max_active_jobs", "pass" if count < user["max_active_jobs"] else "fail",
                   f"{count} unfinished jobs of {settings.user}; limit {user['max_active_jobs']}")
    checks.extend(policies.window_checks(user.get("budget_windows", []), policies.user_submissions(settings),
                                         plan["unit"], plan["units"] * plan["walltime_s"], "user"))
    return checks


def build_argv(plan: dict, output: str, env: dict[str, str], script: Path) -> list[str]:
    argv = ["-q", plan["queue"], "-W", f"group_list={plan['group']}", "-l", f"select={plan['select']}",
            "-l", f"walltime={plan['walltime']}", "-N", plan["name"]]
    if plan.get("interactive"):
        return ["-I", *argv, "-S", "/bin/bash", "-v", env_string(env)]
    argv += ["-j", plan["join"], "-o", output]
    if plan.get("depend"):
        argv += ["-W", f"depend={plan['depend']}"]
    if plan.get("array"):
        argv += ["-J", plan["array"]]
    return argv + ["-v", env_string(env), str(script)]


def parse_job_id(stdout: str) -> str | None:
    for line in reversed(stdout.strip().splitlines()):
        if JOB_ID_LINE.fullmatch(line.strip()):
            return line.strip()
    return None


def reconcile(settings: Settings, record: dict) -> str | None:
    """Find a job carrying this record's MIYABI_SUBMIT_ID (after an uncertain qsub)."""
    pbs = Pbs(settings)
    name = record["name"][:64]
    snap = observe.snapshot(settings, max_age=0, force=True)
    candidates = [row["job_id"] for row in snap["jobs"] if row["job_name"] == name]
    details = pbs.detail(candidates) if candidates else {}
    history = [row["job_id"] for row in pbs.history(1, 200) if row["job_name"] == name]
    if history:
        details.update(pbs.detail(history, history=True))
    for job_id, fields in details.items():
        if parse.variable_list(fields.get("Variable_List")).get("MIYABI_SUBMIT_ID") == record["submit_id"]:
            return job_id
    return None


def bind_submission(settings: Settings, store: Store, record: dict, job_id: str, *, reconciled: bool = False) -> dict:
    """Bind a submission to the job qsub accepted (or reconciliation found); returns the stored record.

    The stored record is changed under its job lock rather than replaced by the caller's copy: once the
    job link exists, another process may record events, and an older copy would set `seq` back (repeated
    event IDs). Binding an already bound submission again changes nothing.
    """
    def change(current: dict) -> None:
        if not current.get("job_id"):
            current.update(job_id=job_id, job_num=job_num(job_id), status="submitted")
            current["submit"].update(accepted_ts=time.time(), indexed=False)
            if reconciled:
                current["submit"]["reconciled"] = True

    with store.transaction():
        store.bind(record["submit_id"], job_id)
        record = store.update(job_id, change)
        submit = record["submit"]
        if submit.get("indexed") is False:
            observe.mark_accepted(settings, submit["accepted_ts"])
            store.stage_index(submission_index(record), f"submitted:{record['submit_id']}")
            record = store.update(job_id, lambda current: current["submit"].update(indexed=True))
        if record.get("request_key"):
            store.write_object(store.request_path(record["request_key"]),
                               {"request_key": record["request_key"], "submit_id": record["submit_id"],
                                "job_id": job_id, "status": "submitted", "updated_at": now_iso()})
    store.flush_index()
    return record


def submission_index(record: dict) -> dict:
    submit = record["submit"]
    return {"type": "submitted", "job_id": record["job_id"], "submit_id": record["submit_id"],
            "name": record["name"], "queue": submit["queue"], "units": submit["units"],
            "unit": submit["unit"], "walltime_s": submit["walltime_s"], "requested": submit["requested_unit_hours"],
            "submitted_at": submit["submitted_at"], "labels": record.get("labels") or {}}


def first_events(settings: Settings, store: Store, job_id: str) -> list[dict]:
    """The `submitted` event, confirmed by one `qstat -f` when possible (DESIGN.md 7.3); nothing when the
    job already has events (a second bind of the same submission)."""
    record = store.find(job_id) or {}
    if record.get("seq"):
        return []
    details = {}
    queried = time.time()
    try:
        details = Pbs(settings).detail([job_id])
    except MiyabiError:
        pass
    fields = details.get(job_id) or next(iter(details.values()), None)
    events = []
    if fields and fields.get("job_state") in {"Q", "H", "W", "T"}:
        observation = {"kind": "submitted", "execution_state": "queued", "outcome": "unknown",
                       "raw_state": fields["job_state"], "pbs_time": pbs_time(fields.get("qtime"))}
        events.append(store.apply(job_id, observation, "qsub", observed_ts=queried))
    else:
        observation = {"kind": "submitted", "execution_state": "queued", "outcome": "unknown",
                       "raw_state": "submitted", "pbs_time": None}
        # Only qsub's acceptance vouches for this one: date it then. Once the job is bound, another process may
        # already have seen it run, and that later observation must stand.
        accepted = float((record.get("submit") or {}).get("accepted_ts") or queried)
        events.append(store.apply(job_id, observation, "qsub", observed_ts=accepted))
        if fields:
            later = states.from_detail(fields, history=False, cancel_requested=False,
                                       mig_hardware=settings.config.get("mig_hardware"))
            events.append(store.apply(job_id, later, "qstat -f", observed_ts=queried))
    return [event for event in events if event]


def _earlier(settings: Settings, store: Store, key: str, args: dict) -> dict | None:
    """The job an earlier call with this request_key submitted, or None if it submitted none (submit lock held).

    An earlier qsub with an unknown result is looked for first; without its job, only resubmit=true
    lets the caller submit again.
    """
    request = store.read_object(store.request_path(key))
    if not request:
        return None
    previous = store.read_submission(request["submit_id"])
    if previous and previous.get("receiver_id"):
        identity = settings.receiver
        if (identity is None or previous["receiver_id"] != identity.receiver_id
                or previous["notifier_id"] != identity.notifier_id):
            raise MiyabiError("receiver_mismatch", "request_key belongs to another receiver")
    if request.get("job_id"):
        record = store.find(request["job_id"]) or {}
        events = first_events(settings, store, request["job_id"]) if store.database and not record.get("seq") else []
        if events:
            record = store.find(request["job_id"]) or record
        return ok(idempotent=True, job_id=request["job_id"], submit_id=request["submit_id"],
                  record=store.locator(request["job_id"]), state=record.get("state"),
                  **({"events": events} if events else {}), **_rejoin(settings, store, record))
    if request.get("status") in {"submitting", "uncertain"}:
        # Already bound when the call stopped before the key named the job: the bind is completed then.
        known = (previous or {}).get("job_id")
        found = (known or reconcile(settings, previous)) if previous else None
        if found and previous:
            bound = bind_submission(settings, store, previous, found, reconciled=True)
            return ok(idempotent=True, job_id=found, submit_id=previous["submit_id"], record=store.locator(found),
                      events=first_events(settings, store, found), **({} if known else {"reconciled": True}),
                      **_rejoin(settings, store, bound))
        if not args.get("resubmit"):
            raise MiyabiError("submit_uncertain", "an earlier qsub with this request_key has an unknown result and "
                              "no job carries its submit ID; pass resubmit=true to submit again",
                              submit_id=request.get("submit_id"))
    return None


def _join(settings: Settings, store: Store, spec: dict | None, job_id: str) -> dict:
    """Add the job to its notification (job_submit notify=). Called under the submit lock, so a retry sees
    whether it joined. A failure is reported next to the job, never instead of it."""
    if not spec:
        return {}
    from .notify import join

    if spec.get("receiver_id") and (settings.receiver is None or spec["receiver_id"] != settings.receiver.receiver_id
                                    or spec["notifier"] != settings.receiver.notifier_id):
        identity = Receiver(spec["receiver_id"], spec["notifier"], spec["deliver"])
        settings = replace(settings, receiver=identity, project_service=True)
        store = Store(settings)
    try:
        return {"notify": join(settings, store, spec, job_id)}
    except MiyabiError as exc:
        return {"notify_error": exc.to_dict(),
                "warning": (f"job {job_id} was submitted WITHOUT a notification: {exc.message}. Nothing will tell "
                            f"you when it ends: create one with notify_create(job_ids=[\"{job_id}\"], ...) and run "
                            "its command, or follow the job with job_wait/job_get")}


def _rejoin(settings: Settings, store: Store, record: dict) -> dict:
    """On a retry, the notification its first call never joined: the job was found only now, or that call
    stopped between qsub and joining."""
    spec = (record.get("submit") or {}).get("notify")
    if not spec or not record.get("job_id") or record.get("notifications"):
        return {}
    return _join(settings, store, spec, record["job_id"])


def _key_check(store: Store, key: str) -> tuple[str, str]:
    """The dry run's view of the idempotency key. A used key only warns: retrying with it is the safe way to
    find out what an interrupted commit did, and a failed check would invite a new key (a second job)."""
    request = store.read_object(store.request_path(key)) or {}
    if request.get("job_id"):
        return "warn", (f"request_key was already used for job {request['job_id']}: a commit with it returns that "
                        "job and submits nothing. Only for a second, separate job use a new request_key")
    if request.get("status") in {"submitting", "uncertain"}:
        return "warn", ("an earlier qsub with this request_key has an unknown result: a commit looks for its job "
                        "first and submits again only with resubmit=true")
    if request:
        return "pass", f"an earlier qsub with this request_key was rejected ({request.get('status')}); it can be reused"
    return "pass", "not used before"


def _prune_plans(store: Store) -> None:
    """Delete plan files well past PLAN_TTL_S: commits refuse them anyway (plan_expired)."""
    cutoff = time.time() - 2 * PLAN_TTL_S
    if store.database:
        with store.transaction():
            expired = [key for key, item in store.database.list("plans")
                       if not within(item.get("created_at"), 2 * PLAN_TTL_S)]
            store.database.delete("plans", expired)
        return
    for path in (store.state / "plans").glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except FileNotFoundError:  # pruned by a concurrent dry run
            continue


def submit(settings: Settings, args: dict, *, interactive_qsub=None) -> dict:
    if args.get("interactive") and not args.get("dry_run", True) and interactive_qsub is None:
        raise MiyabiError("terminal_required", "use interactive_plan and run its launch_command in a persistent PTY")
    store = Store(settings)
    register_project(settings)
    dry_run = args.get("dry_run", True)
    key = args.get("request_key")
    if settings.receiver and (not isinstance(key, str) or not key.strip()):
        raise MiyabiError("request_key_required", "project submissions require a stable request_key")
    if key and not dry_run:
        # A retry of a call that already submitted gets that job back, even after its plan expired.
        with submit_lock(settings):
            earlier = _earlier(settings, store, key, args)
        if earlier:
            return earlier
    policy = policies.load(settings)
    plan, checks, extra = build_plan(settings, store, args, policy)
    if dry_run:
        used = bool(key) and bool((store.read_object(store.request_path(key)) or {}).get("job_id"))
        if key:
            checks.add("request_key", *_key_check(store, key))
        for check in checks if used else []:
            if check["id"] == "notify" and check["status"] == "fail":  # e.g. sealed by this very job
                check.update(status="warn", detail="does not apply: the key's job exists. " + check["detail"])
        if not checks.failed and not used:  # a commit with a used key submits nothing: no live limits to judge
            checks.extend(volatile_checks(settings, store, plan, policy))
        valid = not checks.failed
        if valid:
            _prune_plans(store)
            store.write_object(store.plan_path(plan["plan_digest"]), {
                "created_at": now_iso(), "plan": plan, "arguments": args if plan["interactive"] else None,
                **({"receiver": asdict(settings.receiver)} if settings.receiver else {}),
            })
        preview = build_argv(plan, plan["output"] or f"{store.state}/logs/{plan['name']}-<stamp>-<id>.log",
                             {**plan["env"], "MIYABI_SUBMIT_ID": "<id>"}, Path("<snapshot>"))
        return ok(dry_run=True, valid=valid, plan=plan, plan_digest=plan["plan_digest"] if valid else None,
                  checks=checks, qsub_preview=["qsub", *preview], expires_in_s=PLAN_TTL_S if valid else None,
                  next="call job_submit again with the same arguments, dry_run=false and this plan_digest"
                  if valid else "fix the failed checks")
    if checks.failed:
        raise MiyabiError("plan_rejected", "the plan has failed checks", checks=checks)
    exempt = plan["requested_unit_hours"] < float(policy.get("auto_commit_below_unit_hours", 0))
    if policy.get("require_plan", True) and not exempt:
        given = args.get("plan_digest")
        if not given:
            raise MiyabiError("plan_required", "run job_submit with dry_run=true first and pass its plan_digest")
        if given != plan["plan_digest"]:
            raise MiyabiError("plan_mismatch", "the arguments differ from the planned ones", expected=given,
                              actual=plan["plan_digest"])
        saved = store.read_object(store.plan_path(given))
        if not saved or not within(saved.get("created_at"), PLAN_TTL_S):
            raise MiyabiError("plan_expired", "the plan is older than 10 minutes or unknown; run the dry run again")
        identity = saved.get("receiver")
        if identity and (settings.receiver is None or identity != asdict(settings.receiver)):
            raise MiyabiError("receiver_mismatch", "the plan belongs to another receiver")
    pbs = Pbs(settings)
    with submit_lock(settings):
        if key:  # again under the lock: a concurrent call with the same key may have submitted meanwhile
            earlier = _earlier(settings, store, key, args)
            if earlier:
                return earlier
        live = volatile_checks(settings, store, plan, policy)
        if live.failed:
            raise MiyabiError("plan_rejected", "a live check failed", checks=live)
        submit_id = new_submit_id()
        directory = store.submission_dir(submit_id)
        output = plan["output"] or str(store.state / "logs" / f"{plan['name']}-"
                                       f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{submit_id[-6:]}.log")
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        env = {**plan["env"], "MIYABI_SUBMIT_ID": submit_id, "MIYABI_PROJECT_DIR": plan["project_dir"],
               "MIYABI_JOB_RECORD": str(directory)}
        if plan.get("client_ref"):
            env["MIYABI_CLIENT_REF"] = plan["client_ref"]
        record = {
            "schema_version": 1, "submit_id": submit_id, "job_id": None, "job_num": None, "origin": "submitted",
            "status": "submitting", "project_dir": plan["project_dir"], "system": plan["system"],
            "name": plan["name"], "labels": plan["labels"], "client_ref": plan.get("client_ref"),
            "request_key": key, "seq": 0, "state": None, "usage": None, "cancel_requested": False, "notes": [],
            **({"receiver_id": settings.receiver.receiver_id, "notifier_id": settings.receiver.notifier_id}
               if settings.receiver else {}),
            "verdict": {"status": "unreviewed"}, "notifications": [],
            "submit": {**{k: plan[k] for k in ("queue", "route", "group", "select", "units", "unit", "walltime",
                                                 "walltime_s", "requested_unit_hours", "workdir", "join", "depend",
                                                 "array", "plan_digest", "expected_seconds", "note",
                                                 "script_source", "script_digest", "interactive", "notify")},
                       "submitted_at": now_iso(), "host": os.uname().nodename.split(".")[0], "output": output,
                       "env_names": sorted(env), "actor": args.get("_actor")},
        }
        script = directory / "script.sh"
        argv = build_argv(plan, output, env, script)
        record["submit"]["argv"] = ["qsub", *argv]
        with store.transaction():
            store.new_submission(record)
            if not plan["interactive"]:
                script.write_text(extra["script_text"], encoding="utf-8")
            if key:
                store.write_object(store.request_path(key), {"request_key": key, "submit_id": submit_id,
                                                            "status": "submitting", "updated_at": now_iso()})
        reconciled = False
        try:
            result = (interactive_qsub(argv, cwd=Path(plan["workdir"]), output=Path(output))
                      if plan["interactive"] else pbs.qsub(argv, cwd=Path(plan["workdir"])))
        except MiyabiError as exc:
            result, job_id, reconciled = None, _uncertain(settings, store, record, str(exc)), True
        if result is not None:
            if result.returncode != 0:
                record.update(status="submit_failed", error=result.stderr.strip()[-2000:])
                with store.transaction():
                    store.write(record)
                    if key:
                        store.write_object(store.request_path(key), {"request_key": key, "submit_id": submit_id,
                                                                    "status": "failed", "updated_at": now_iso()})
                raise MiyabiError("qsub_failed", "qsub rejected the job", returncode=result.returncode,
                                  stdout=result.stdout[-2000:], stderr=result.stderr[-2000:], submit_id=submit_id)
            job_id = parse_job_id(result.stdout)
            if job_id is None:
                job_id = _uncertain(settings, store, record, f"unparsable qsub output: {result.stdout[-500:]!r}")
                reconciled = True
            else:
                bind_submission(settings, store, record, job_id)
        joined = _join(settings, store, plan.get("notify"), job_id)
    events = first_events(settings, store, job_id)
    from .notify import export_command

    response = ok(job_id=job_id, submit_id=submit_id, record=store.locator(job_id), output=output,
                  events=events, checks=checks + live, export_command=export_command(settings, store.project_dir),
                  **joined)
    if reconciled:
        response["reconciled"] = True
    if not plan.get("notify") and not plan["interactive"]:
        response["next"] = (f"No notification covers {job_id}: nothing will tell you when it ends. For a job of "
                            f"more than a few minutes create one now with notify_create(job_ids=[\"{job_id}\"], "
                            "...) and run the command its result names; for a shorter one use job_wait. Do not "
                            "wait with sleep or repeated job_get.")
    return response


def _uncertain(settings: Settings, store: Store, record: dict, reason: str) -> str:
    """After a qsub whose result is unknown: the job found by its submit ID (now bound), or submit_uncertain."""
    record.update(status="submit_uncertain", error=reason)
    with store.transaction():
        store.write(record)
        if record.get("request_key"):
            store.write_object(store.request_path(record["request_key"]),
                               {"request_key": record["request_key"], "submit_id": record["submit_id"],
                                "status": "uncertain", "updated_at": now_iso()})
    found = reconcile(settings, record)
    if found:
        bind_submission(settings, store, record, found, reconciled=True)
        return found
    retry = ("call job_submit again with the same request_key before resubmitting" if record.get("request_key") else
             f"if job_list later shows a job named {record['name']}, job_annotate(job_id=..., adopt=true) binds it "
             "to this submission")
    raise MiyabiError("submit_uncertain", f"qsub result unknown ({reason}); no job carries this submit ID yet. "
                      f"Check again later: {retry}", submit_id=record["submit_id"])
