# miyabi-mcp

An MCP server and CLI that lets coding agents (Claude Code, Codex, pi, any MCP client) use Miyabi's PBS:
query queues and jobs, submit and cancel jobs within a project policy, keep a per-project job ledger,
and get notified when jobs (or groups of jobs) end. Design and rationale: [DESIGN.md](DESIGN.md) (Chinese).

The server always runs on a Miyabi login node, next to PBS. An agent on a login node starts it directly;
an agent elsewhere has pi-env-mcp run it there. It never runs workloads: those go to PBS jobs.
Notifications are delivered by a small daemon on the agent's own machine, which the agent starts.

## Install

On a Miyabi login node (the server):

```bash
cd /work/<group>/<user>/miyabi-toolbox/miyabi-mcp
uv sync --frozen --python /usr/bin/python3.11     # .venv on /work; no interpreter download, nothing in $HOME
bin/miyabi-mcp --project-dir /work/<group>/<user>/<project> context --pretty
```

On the agent's machine, if it is not a Miyabi node (for the notification daemon): clone this repository and
run `uv sync` in `miyabi-mcp/`. `bin/miyabi-mcp` runs from `.venv` (Python ≥ 3.11). A venv is tied to the
CPU architecture: on Miyabi-C login nodes build another one with
`UV_PROJECT_ENVIRONMENT=.venv-$(uname -m) uv sync --frozen --python /usr/bin/python3.11`.

## Register with an agent

An agent on a workstation reaches the server through pi-env-mcp, which runs it on the login node inside the
connection it already holds: register the server with pi-env-mcp, and only pi-env-mcp with the agent. The
server's tools then appear as `miyabi_pbs__<tool>`; in Claude Code, with pi-env-mcp registered as `miyabi-g`,
that is `mcp__miyabi-g__miyabi_pbs__job_submit`. Without `npm link`, use `node <pi-env-mcp>/dist/cli.js` for
`pi-env-mcp`.

```bash
# On the workstation, where the login node is a pi-env-mcp host named miyabi-g (pi-env-mcp add, trust)
pi-env-mcp mcp add miyabi-pbs --host miyabi-g -- \
  /work/<group>/<user>/miyabi-toolbox/miyabi-mcp/bin/miyabi-mcp serve --project <project> \
  --notifier $(hostname -s) --local-launcher <clone>/miyabi-mcp/bin/miyabi-mcp --remote-alias miyabi-g
pi-env-mcp mcp list      # starts it on the login node and lists its tools; exit 1 if it fails

# The agent registers pi-env-mcp only
claude mcp add --scope user miyabi-g -- pi-env-mcp serve --host miyabi-g

# An agent on a Miyabi login node starts the server itself
claude mcp add --scope local miyabi-pbs -- \
  /work/<group>/<user>/miyabi-toolbox/miyabi-mcp/bin/miyabi-mcp serve --project-dir /work/<group>/<user>/<project>
```

```toml
# Codex (~/.codex/config.toml)
[mcp_servers.miyabi-g]
command = "pi-env-mcp"
args = ["serve", "--host", "miyabi-g"]
tool_timeout_sec = 3600   # as pi-env-mcp's README advises: Codex waits 60 s by default
```

- `--project <name>` means `/work/<group>/<user>/<name>`; `--project-dir` takes any path. Without either, pass
  `project` in tool calls: a hosted server starts in the host's cwd (else the remote home), which names no project.
- `--notifier`, `--local-launcher` and `--remote-alias` tell the server the agent's machine, where
  `bin/miyabi-mcp` lives there and what that machine calls the login node, so the commands it returns run as
  they are. `--remote-alias` is both the pi-env-mcp host (the `terminal_open.host` of interactive plans) and the
  ssh alias that notifyd and `export_command` use: give the two the same name.
- In pi-env-mcp's `config.json`, give the entry `"timeout": 300` (`mcp add` has no option for it). pi-env-mcp
  allows a hosted server 60 s per request, counted again from each progress report. job_wait reports progress
  and stops at 45 s by default, but a submit (lock, qsub, first look) reports none. A call that times out is
  cancelled on the server, yet a submit may already have gone through: retry it with the same `request_key`,
  which returns that job, or check `job_list` before submitting again (job_submit's description says so).
- Do not set `--description` for it: pi-env-mcp shows that instead of the server's instructions.

notifyd and `export_command` still reach the login node with plain `ssh -T -o BatchMode=yes <alias>`, through
your ssh master connection (open it with `ssh -fN miyabi-g`).

One ssh master connection to Miyabi carries at most 10 sessions at once. Every `pi-env-mcp serve` (one per
agent; the servers it hosts take none of their own) holds one for as long as it runs, and notifyd's polls and
`export_command` take one briefly. Past that, ssh reports `Session open refused by peer` and then
`Permission denied (publickey)`: its fallback to a direct connection cannot log in under BatchMode. Close agents
and MCP clients you no longer need. notifyd retries a refused session twice, then reports `ssh_sessions_full`.
Agents that only have a shell (for example through pi-env-mcp's `bash`) use the CLI:
`bin/miyabi-mcp --project-dir <dir> call <tool> '<json arguments>'` prints the same JSON as the tool.

A server keeps the code it started with for as long as its client runs. `pbs_context.server.commit` names that
commit (so does `serverInfo.version`, which pi-env-mcp does not pass on). Once the checkout has moved on, every
result carries a `server_note`; restart the server to load the new code, since this README may already describe
it. Behind pi-env-mcp, either reconnect the host with its `hosts` tool (`reconnect: true`, which also closes that
host's terminals) or restart the agent's pi-env-mcp.

### Trust it once

Agents ask before each MCP tool call they cannot classify as safe, so without this step an agent stops and
waits for a person at every `notify_create` or `job_submit`. When you install miyabi-mcp, decide whether to
trust it. If you do, run `trust` once on the agent's machine. It asks for confirmation, then approves every
miyabi-mcp tool and the notification daemon commands (`<launcher> notifyd …`, `<launcher> notify listen …`)
in that agent's config:

```bash
bin/miyabi-mcp trust --agent claude --via miyabi-g     # hosted: allows mcp__miyabi-g__miyabi_pbs__<each tool>
bin/miyabi-mcp trust --agent codex --via miyabi-g      # per-tool approval_mode = "approve" + rules/miyabi-mcp.rules
bin/miyabi-mcp trust --agent claude                    # registered directly as miyabi-pbs: allows mcp__miyabi-pbs
bin/miyabi-mcp trust --agent codex --server miyabi_mcp # direct: default_tools_approval_mode = "approve"
```

- `--via` is the agent's name for pi-env-mcp; `--server` is this server's name, in pi-env-mcp (with `--via`)
  or in the agent (default `miyabi-pbs`). With `--via`, only miyabi-mcp's tools are approved, not pi-env-mcp's
  own `bash` and file tools, so re-run `trust` after an upgrade adds tools.
- Claude Code: entries go into `permissions.allow` of `~/.claude/settings.json` (`--scope project|local`
  for the project's files) and leave `ask`, which would otherwise win. Codex: `$CODEX_HOME/config.toml` (the
  server must already be registered there) and `$CODEX_HOME/rules/miyabi-mcp.rules`. The previous file is kept
  as `<file>.miyabi-mcp.bak`; a second run changes nothing. Restart the agent afterwards.
- `--launcher` must match the server's `--local-launcher` when that names `bin/miyabi-mcp` by another path
  (default: the `bin/miyabi-mcp` you run). `--print` shows the change and writes nothing.
- Without a terminal it changes nothing unless given `--yes`. An agent installing miyabi-mcp asks the user
  first and passes `--yes` only after they have chosen to trust it.
- What trusting still leaves in place: every submission goes through a checked dry-run plan, the project policy
  and its budget; `job_cancel` only cancels jobs this project submitted.

## Project service and SQLite

A pi-env-mcp project proxy can share one connection and one hosted miyabi-mcp across agents. Configure its
remote launcher with `--local-launcher` pointing to the matching miyabi-mcp on the workstation, then let
the proxy start `miyabi-mcp --project-dir /absolute/project serve --project-service`. A fresh project gets
`.miyabi-mcp/ledger.sqlite3`. A populated file ledger requires the explicit cutover below. One project
service holds a project lock for its lifetime. The ordinary server and CLI can still query legacy projects.

The proxy authenticates its local sessions and replaces `params._meta["miyabi/session"]` with an object
containing `version: 1`, `role: "agent"`, `receiver_id`, and `notifier_id`. IDs are stable, at most
128 characters, and use letters, digits, dots, underscores, or hyphens, beginning with a letter or digit.
The proxy can set `deliver` to a validated `codex_queue` route with a thread and local Unix socket,
or a `pi` route with a session ID. A Pi route must be bound by the proxy, not overridden by tool arguments.
The default is `listener`. The trusted stdio parent owns this identity binding. The service checks the
project and refuses a notification, plan, retry, or acknowledgment scoped to a different receiver.
Every project-mode submission uses a stable `request_key`.

Set `MIYABI_PROJECT_EXEC_JSON` in the remote server's launch environment to the workstation's argv
prefix for `pi-env-mcp project-exec ... --`. Generated commands append the absolute remote launcher and
arguments. Project-mode notifyd calls `notify poll --project-only --notifier ID`,
`notify targets --project-only --notifier ID`, and
`notify report --notifier ID --msg ID --attempt-id ID --outcome JSON` through that prefix.
The commands put `--project-dir` before the remote subcommand. The same transport carries ledger export. The broker can read `project_service.poll_seconds` from
`pbs_context(include_pbs=false)` using metadata with `version: 1`, `role: "notifier"`, and `notifier_id`.
It can supervise `notifyd run --idle-polls 0` from startup so notification delivery does not depend on
the submitting agent surviving long enough to start a listener. Pass the actual parent PID as
`MIYABI_NOTIFYD_PARENT_PID` to that project daemon. It exits when reparented, leaving in-flight leases
available for recovery. Project-exec used by a notifier attaches to a running broker.

Each final message carries the original notification ID, stable message ID, and ACK token. Only
`notify_ack(id=..., msg_id=..., ack_token=...)` by the bound receiver closes it. The server leases due
messages and retries unacknowledged finals with backoff. Repeated delivery can occur across crashes.
Use its stable message ID when deciding whether to repeat downstream work. The workstation keeps a
rebuildable SQLite record of delivery attempts and a receiver-specific listener inbox. Existing tmux,
Herdr, command and file adapters remain available to file-ledger projects. Project mode uses the Claude
listener or Codex queue.

### Cut over an existing project

1. Test with a copy of the project. Stop old MCP servers, CLI writers, interactive launches, and all
   legacy notification pollers that can reach it. Keep a consistent backup of the project state files.
2. Run `miyabi-mcp --project-dir "$PROJECT" ledger-storage migrate` on the login node. It imports
   submissions, job bindings, event positions, request keys, saved plans, and notifications into a private
   database and checks it before publication. Scripts, output files, and `MIYABI_JOB_RECORD` directories
   stay in place. Original files are retained for rollback. Historical event locators stay byte-stable.
   New SQLite records use opaque `miyabi-sqlite:` locators and are read through the tools.
3. Check counts, current records, event cursors, pending submissions, and notifications before restarting
   writers. Imported final deliveries remain unconfirmed unless already acknowledged. Use the operator CLI
   `notify claim --id ID --receiver-id ID --notifier ID --deliver JSON` to bind an imported notification
   to a verified receiver. Add `--transfer` only for an explicit reassignment. This rotates the ACK token
   and preserves the message ID and history.
4. Before the SQLite ledger accepts writes, `ledger-storage rollback` restores the file backend and
   retains the imported database. After a write, the command refuses to select the older files. Recover
   from the current database and reconcile PBS submissions before considering any manual export or
   downgrade. Changing the pi-env transport is independent of this storage cutover.

SQLite uses DELETE journaling and an application lock for both reads and writes, including journal
recovery. The user-level submit lock and ownership index remain cross-project. Qualification on the
target Lustre mount requires isolated concurrency and abrupt-process-exit tests, plus checks of the
records and event history after recovery. See the [SQLite network filesystem guidance](https://sqlite.org/useovernet.html).

## Where things are written

Nothing goes to `$HOME` on Miyabi. Everything a project keeps is under `<project>/.miyabi-mcp/` (mode 700,
self-ignored by git): job records and script snapshots (`submissions/<submit_id>/`, linked from
`jobs/<job number>`), append-only events (`events/`), default PBS output (`logs/`), notifications, plans and
the project `policy.json`. User-level files are in `/work/<group>/<user>/.miyabi-mcp/`: `config.json`
(e.g. `mig_hardware`), the default `policy.json`, the shared `qstat` snapshot, the job index across projects,
notifier heartbeats and the submit lock. The notification daemon keeps its state, log and inbox in
`notifyd/` there when it runs on a login node, and in `${XDG_STATE_HOME:-~/.local/state}/miyabi-mcp/notifyd/`
on a workstation.

Locks are `flock` on files in the `locks/` directories, so the file system must support flock (on Miyabi,
`/work` is Lustre mounted with `flock`). After upgrading from a version that used lock leases, restart every
miyabi-mcp process (MCP servers, notifyd): old and new processes do not exclude each other. Keep a project on
one login node if you can. Locks and the order of observations also hold across login nodes, but running
one project from several login nodes at once has not been tested.

## Policy

`<project>/.miyabi-mcp/policy.json` limits what agents can submit in that project (unknown keys or wrong
types, including a file that holds `null` or a list instead of an object, stop all writes). Install one with `bin/miyabi-mcp --project-dir <dir> init --policy file.json`.

```json
{
  "queues": ["debug-mig"],
  "per_job": {"max_mig_instances": 1, "max_walltime": "00:10:00"},
  "budget_windows": [{"window": "24h", "max_requested_mig_instance_hours": 1.0, "max_jobs": 6}],
  "budget": {"unit": "node_hours", "limit": 200, "warn_at": 0.8,
             "factors": {"node_hours": 1, "mig_instance_hours": 0.25}, "source": "docs/constraints.md:34"},
  "max_active_jobs": 2,
  "require_plan": true
}
```

Keys: `groups`, `queues`, `per_job` (`max_nodes`, `max_mig_instances`, `max_walltime`, `max_node_hours`,
`max_mig_instance_hours`), `max_active_jobs`, `label_limits` (`{"agent": {"max_active_jobs": 6}}`),
`budget_windows` (`window`, `max_jobs`, `max_requested_node_hours`, `max_requested_mig_instance_hours`),
`budget` (`unit`, `limit`, `warn_at` default 0.8, `factors`, `source`), `reserve_accept_slots` (default 4),
`require_plan` (default true), `auto_commit_below_unit_hours`, `maintenance` (`refuse_if_crossing` or
`warn`), `cancel_scope` (`project` or `any`). The user-level file may
also set `user: {max_active_jobs, budget_windows}` across all projects. The server enforces the policy; an
agent with shell access to the project could still edit the file, so do not ask agents to change it.

`budget` caps the project's total use in one unit. The projection is the measured usage of ended jobs, plus
the full request (units × walltime) of every job without a measurement yet (queued, running, unknown, an
uncertain submission, or ended without a recorded walltime), plus the job being submitted, each multiplied
by the factor of its ledger unit (`node_hours`, `mig_instance_hours`). A submission qsub rejected counts
nothing; a job that ended without starting counts 0. When the projection exceeds `limit` the dry run fails,
and the commit fails too: it is checked again under the user-level submit lock, so concurrent submissions
cannot cross the limit together. From `warn_at` × `limit` the check warns, which is the moment to report the
budget to the user; raising `limit` is their decision. A ledger unit without a factor fails the check.
`ledger_query(format="summary")` shows `budget` (used, reserved, total, fraction, jobs missing a
measurement); filtered by `labels` it gives one stage's use. The site's TOKEN stays separate
(`token_reported`). `budget_windows` measures something else: requested amounts within a time window, per unit.

## Tools

| Tool | Does |
| --- | --- |
| `pbs_context` | plane, host, project and state directory, PBS projects, scheduled stop, effective policy, the server's version and commit |
| `pbs_queues` | queue shapes and status (REMAIN_ELAPSE), project limits, occupancy, token budget |
| `job_list`, `job_get` | jobs from one shared `qstat -ll` snapshot (`fields` picks top-level fields); details from `qstat [-H] -f`; output tails |
| `job_submit` | dry run → checked plan + `plan_digest` (covering `notify`); same arguments + `dry_run=false` + digest → qsub; `notify` adds the job to a notification group; a commit with a used `request_key` returns that job, even after its plan expired; array jobs (`array`, `#PBS -J`) are refused for now: submit the members separately with a notify group |
| `interactive_plan` | checked interactive allocation plan → `launch_command` and pi-env-mcp `terminal_open` arguments; submission happens when that command runs in a PTY |
| `allocation_check` | verify the calling shell's compute host, target architecture, nodefile and live PBS allocation; fails outside a confirmed running allocation |
| `job_cancel` | dry run → targets + digest; commit with a reason → qdel; each target gets a `result` (`cancelled`, `cancelling`, `qdel_failed`, `ended_without_qdel`); error `qdel_failed` when nothing was cancelled |
| `job_wait` | bounded wait (≤ 45 s) for short jobs; lists the notifications the jobs belong to |
| `notify_create`, `notify_update`, `notify_list`, `notify_cancel`, `notify_ack` | notifications for job groups, a queue reopening, or a timeout; `notify_cancel` also dismisses a delivered, unacknowledged one |
| `ledger_query` | records, summary (with `budget` when the policy sets one), events, or smooth-research observations; `export_command` prints them as JSONL |
| `job_annotate` | labels, notes, application-level verdicts; `adopt` jobs submitted elsewhere (one project only: the check and the claim happen under the user-level submit lock), or a job whose qsub result was uncertain (it binds to that submission) |

## Batch job scripts

`job_submit` snapshots the script and runs qsub in `workdir` (default: the project directory). PBS starts a
batch job in `$HOME`: `workdir` only sets `$PBS_O_WORKDIR`, so the script changes directory itself, after its
`#PBS` lines (PBS stops reading directives at the first command):

```bash
#!/bin/bash
#PBS -j oe
cd -- "${PBS_O_WORKDIR:?}" || exit 1
```

Among the dry-run checks:

- `script.cwd` warns when the script never runs `cd` or `pushd`.
- `script.placeholders` fails on a `<name>` without spaces in the script and gives line numbers. Whole-line
  comments are skipped, except `#PBS` directives and the `#!` line; a comment at the end of a command line is
  checked. Redirections such as `<in.txt >out.txt` do not match. Fill the placeholder in, move a remark onto
  a comment line of its own, or pass `allow_placeholders=true` (it then warns).
- `queue.shape` checks `select`: it counts nodes on G and C queues and MIG instances on MIG queues, which
  accept 1, 2 or 4 instances. `select.resources` fails on `vnode`, which qsub rejects, and warns on chunk
  resources other than `mpiprocs`, `ompthreads` and `mem`.

**MIG slices.** PBS assigns the slice; a job cannot choose it. The site lists MIG#0–#2 with 32 SMs and MIG#3
with 26 SMs, 24 GB each, and jobs have run on both 2g.24gb and 1g.24gb. Slices can differ in compute and in
BF16 results, so comparisons that must match bit for bit belong in one job; when the slice matters, record it
inside the job (`nvidia-smi -L`). MIG plans carry this note as `plan.mig_slice`. Billing does not depend on
the slice: batch MIG costs 0.25 token per instance-hour, and interactive MIG costs none. The ledger counts
MIG use in `mig_instance_hours` labelled `GH200 MIG` (the default of `mig_hardware` in the user-level
`config.json`; the label is taken when a job is seen to end, and a running server reads the file only at start).

## Interactive compute allocations

Use an interactive allocation for short iterative tests, builds and debugging. `miyabi-mcp` checks resources
and policy and keeps the job ledger; pi-env-mcp's persistent terminal carries the shell. Both servers must be
configured, and the Miyabi installation of `bin/miyabi-mcp` and its Python environment must be usable from the
selected compute system. G is aarch64; C needs its own x86_64 venv.

1. Call `pbs_context`, then `pbs_queues` to inspect current queues, accounting groups, limits and remaining
   walltime before maintenance. Select a top-level `interact-g`, `interact-c` or `interact-mig` queue;
   indented destinations such as `interact-g_n1` are not submission targets. `select` counts nodes for
   G/C and MIG instances for MIG. Omit `group` only when there is exactly one eligible choice.
2. Call `interactive_plan`, for example:

   ```json
   {"queue":"interact-g","nodes":1,"walltime":"00:05:00",
    "name":"interactive-check","request_key":"project-check-001"}
   ```

   Optional arguments: `select` (e.g. `1:mpiprocs=1`), `group`, `name`, `workdir`, `env`, `labels`,
   `client_ref`, `note`, and the usual `project`. `queue`, `walltime` and `request_key` are required.
   This checks the same queue, group, per-job, concurrency and budget policies as batch submissions.
   It returns `valid`, `checks`, `plan`, `plan_digest`, `qsub_preview` and, on success,
   `launch_command`, `terminal_open` and `allocation_check_command`. It submits **no PBS job**.
   Choose a fresh request key per intended allocation, and reuse that key for retries of that allocation.
3. Within 10 minutes, pass the returned `terminal_open` object to **pi-env-mcp `terminal_open`**. Adjust
   its `host` to the configured pi-env-mcp login alias if necessary (normally `miyabi-g`). The command
   uses `exec ... interactive-start <plan_digest>` so completion closes the terminal. Keep the returned
   `terminal_id`; all subsequent input goes to that same terminal. The runner rechecks policy at launch,
   runs `qsub -I`, records its exact job ID and prints a JSON submission result with the transcript path
   and a check command tied to that job. The user-level submit lock is released once PBS accepts the job,
   so queue waiting does not block other submissions.
4. Read output with pi-env-mcp `terminal_read` until the compute shell appears. An accepted job ID or
   quiet output is not evidence of a ready shell. `job_get` and `job_wait` with `when="started"` provide
   scheduler state; `job_wait` waits at most 45 seconds. For longer waits, create a notification with
   `when="started"` for the recorded job and keep the terminal connection alive. A terminal tool timeout
   leaves the allocation queued or running; do not start another terminal to repeat the submission.
5. Send the returned `allocation_check_command` followed by `\n` using pi-env-mcp `terminal_send`:

   ```json
   {"terminal_id":"t1","input":"<allocation_check_command>\n","timeout":10}
   ```

   Replace the placeholder with the returned command. Require exit 0 and `ok=true` before executing
   workloads. The check combines the current hostname, architecture, `PBS_JOBID`, `PBS_NODEFILE`,
   live PBS RUNNING state, owner and execution hosts. It also reports `remaining_walltime_s` (`null`
   means unknown). Calling `allocation_check` on the login-side MCP server checks that server's shell;
   it cannot confirm the compute shell in your terminal. Recheck after any shell/host change.
6. In the confirmed compute shell, `cd "$MIYABI_PROJECT_DIR"` (or the requested `workdir`), establish
   [modules](../miyabi-pbs-shell-template/references/module.md) and select the project's interpreter.
   Exports, loaded modules, cwd and REPL state persist across `terminal_send` calls. Run fallible tests
   in a child shell, inspect their exit code, and save logs under `/work`, for example:

   ```bash
   # CHECK_SCRIPT must already point to the intended validation script.
   export CHECK_SCRIPT
   export LOG_ROOT="$MIYABI_PROJECT_DIR/validation/$PBS_JOBID"
   mkdir -p "$LOG_ROOT"
   bash -o pipefail -c 'bash "$CHECK_SCRIPT" 2>&1 | tee "$LOG_ROOT/validation.log"'
   printf 'validation exit=%s\n' "$?"
   ```

   Check remaining walltime before starting each substantial step. Tests, application imports, builds
   and GPU work belong in this confirmed allocation, not on the login host. `C-c` through
   `terminal_send(keys=["C-c"])` interrupts foreground work; inspect the shell before sending more input.
7. Preserve required scratch outputs and stop your own background processes. Send `exit\n` to release
   the allocation; the terminal closes when qsub ends, without falling back to a login shell. Use
   `job_get` to confirm completion and inspect application outputs; FINISH alone is not success.
   To cancel a queued or running allocation, use `job_cancel` dry-run and commit with the exact job ID,
   digest and reason, then `terminal_close`. Normal terminal exit does not require a separate cancel.

The CLI equivalent of step 2 is
`bin/miyabi-mcp --project-dir <dir> call interactive_plan '<JSON above>'`; run its returned command in a
persistent PTY, never pi-env-mcp `bash` or a pipe. Interactive jobs use the ordinary ledger, labels,
budget accounting, `job_list`, `job_get`, `job_cancel` and notifications. Their `submit.interactive` is
true; `output` points to a raw terminal transcript under `.miyabi-mcp/logs/`, rather than a PBS output
file. `job_get(tail_lines=…)` reads this transcript and reports `output_source="terminal_transcript"`.
Store important application logs separately. There is no batch script snapshot for these jobs.

Closing the terminal, restarting pi-env-mcp or losing its connection ends the terminal session. The
runner attempts to cancel its exact allocation on a caught disconnect; abrupt process/node failure
cannot guarantee cleanup. Check `job_get` and cancel any remaining job before starting a replacement.
Re-running a launch with the same `request_key` returns the existing job and never reattaches a shell or
creates another allocation. An uncertain submission is reconciled by `MIYABI_SUBMIT_ID`; do not bypass
that result with a new key. Re-plan after plan expiry; use a new key only for an intentional new allocation.

## Notifications

### Pi sessions

Pi started at the trusted `miyabi-toolbox` repository root discovers the project extension on `/reload`.
For other projects, install it once on the machine running Pi and `notifyd`, from this `miyabi-mcp` directory:

```bash
mkdir -p ~/.pi/agent/extensions
ln -s "$PWD/pi/miyabi-notify.ts" ~/.pi/agent/extensions/miyabi-notify.ts
```

Use `/reload` in Pi (or start `pi -e ./pi/miyabi-notify.ts` instead of installing). In Pi's **bash tool**,
read `printenv PI_SESSION_ID`. Use its actual value, not the variable name, in both dry run and submission:

```json
{"notify":{"deliver":{"method":"pi","session":"<PI_SESSION_ID>"}}}
```

For existing jobs use the same `deliver` object in `notify_create` or `notify_update`. Run the returned
`daemon.start_command` on Pi's machine, not `listen_command`. Restart any pre-upgrade server and daemon.
`ensure` checks for the session inbox, not a live Pi process. `delivered` means queued under
`~/.pi/agent/miyabi-inbox/<session>/` on that machine. Only the matching TUI/RPC session reads it,
including after `/resume`. The extension checks every five seconds while idle and starts a model turn
with a visible custom message. Keep only one copy of that session open. Crashes can cause repeats;
verify job outputs and acknowledge the final notification as usual. Notification data is not authorization
for further work.

### Registering and receiving notifications

A notification tells an agent that jobs ended, whether it is busy or idle. One notification covers a group:

```json
{"queue": "regular-g", "walltime": "01:10:00", "script": "/work/…/train.pbs", "dry_run": false, "plan_digest": "…",
 "notify": {"name": "E12-seeds", "expected": 3, "message": "all seeds done: run stats/aggregate.py"}}
```

Jobs submitted with the same `name` join the group while it is open; it is sealed when `expected` jobs have
joined (or with `notify_update(seal=true)`), and fires once when all of them have ended. A fired group takes no
more jobs: a later job with that name starts a new group. The dry-run plan and its digest
include the normalized `notify`. With `early_failure` (default on) a failing member is reported at once, and
a member whose state turns unknown (PBS has lost track of it) is reported once; the group keeps waiting
in both cases, and these interim messages need no acknowledgment. If the job is submitted but joining the
notification fails, the result has `notify_error` and a `warning`: nothing will report that job. A job whose
qsub result was uncertain joins its notification when it is found, including on a retry with the same
`request_key`.

After every submission or `notify_create` that registers or joins a notification, run the command named in
the result's `next`, even when a daemon seems to be running: it is idempotent and checks the daemon on your
own machine.

- With the default `deliver` = `listener`, run `listen_command` (Claude Code: the Bash tool with
  `run_in_background: true`). It starts the daemon if needed and exits when the message arrives; the exit
  notice is the message. The daemon delivers by writing to the machine's inbox, so a message nobody listens
  for is never seen: `start_command` alone does not show it. This holds for any agent, not only Claude Code.
- An agent that cannot use a background command chooses a `deliver` that reaches it and runs `start_command`:
  `pi` (`session`, see below), `herdr` (`agent`: a unique agent name or the pane id of a pane hosting the agent), `tmux` (`target`),
  `codex_queue` (`thread`, `remote`), `command` (a name in the machine's config) or `file` (`path`). tmux and
  codex_queue are not yet verified live.
- `start_command` also checks, on that machine, the target of every open notification of the notifier: a herdr
  agent or tmux target that does not exist, a command not configured, or codex not installed makes it fail
  with `delivery_target_unreachable`, naming the notification and the live herdr agents. Fix the target with
  `notify_update(id, deliver=...)` and run it again. A message given up after five attempts leaves the
  notification `failed`, with the reason in `notify_list` (`failure`, `delivery`) and in `job_get`/`job_wait`;
  where herdr runs, the daemon also raises a herdr notification for the person at the machine.
  `notify_update(deliver=...)` on a failed notification delivers its final message again.

Once the receiver runs, an agent with no work left that does not need the jobs ends its turn: the listener's
exit (or the pi, herdr, tmux or codex_queue message) wakes it. Waiting with `sleep`, `job_get` or one `job_wait`
after another only spends turns. The `next` of a submission or `notify_create` says so. An agent whose
session ends with its turn (`claude -p`, `codex exec`) cannot wait that way, since its background listener
dies with it: it runs `listen_command` in the foreground instead. A submission without `notify` gets a `next`
pointing at `notify_create`, since nothing will report that job.

One notification has one receiver: the agent that submitted the jobs and will act on the result. A
coordinator follows the jobs with `notify_list` and `job_get` rather than listening. When two agents must both
wake, create two notifications for the group (different `name`, each with its own `deliver`): the listener
inbox is first come, first served, not a broadcast.

`notify listen` exits 0 after printing the message, 75 when the daemon cannot be kept running, and 3 when the
notification is no longer open for that notifier (judged only from a poll that began after the listener
started). With 3 the text says why: it was cancelled; it was
delivered and taken from this machine's inbox at a given time (delivered means written to the inbox, not
read); or it belongs to another notifier (`notify_list` shows which).

The daemon polls the login node every `notify_poll_seconds` (user-level `config.json`, default 180; the server
writes it into the returned commands), delivers locally and reports back. With nothing left it polls twice
more, reports its exit and exits; a running daemon keeps the interval it started with. `notify_create` and
`notify_list` show the daemon's `state`: `running`, `idle_exited` (normal when nothing is open), `stopped`,
`stale` (no poll for two intervals plus a minute; it may have been killed) or `never`. A `hint` to run the
command appears only when the notifier has open notifications and its daemon is not running. `notify_list`
also returns a `summary`: open notifications, delivered ones not yet acknowledged, and each daemon's state.
When polling fails, or a project cannot be read, three rounds in a row, the daemon sends a "notification
channel broken" message to every known target (for example after the ssh master closed). It logs starts,
exits, errors and deliveries to `<notifier>.log` in its state directory. Manage it with
`bin/miyabi-mcp notifyd ensure|status|stop --notifier <name> [--remote <alias> --remote-launcher <path>]`.

When notified, read the jobs with `job_get`, then call `notify_ack` with the token from the final message.
`job_wait` lists the notifications of the jobs it waited for and how to close them. A delivered notification
nobody acknowledged (for example a listener message no one read) can be closed with `notify_cancel`: it
becomes `dismissed`, needs no token and is not an acknowledgment. Seven days after a notification was
acknowledged, cancelled or dismissed, the daemon removes its inbox.

## Export format

`ledger_query(format="smooth-research")` returns an `observations` array: one Observation per exported ledger
event (submitted, queued, held, running, ended, unknown), in append order, with `next_cursor`. The CLI prints
the same observations as JSON Lines, one canonical object per line (sorted keys, no spaces, UTF-8), which
is what `export_command` runs:

```bash
bin/miyabi-mcp --project-dir <dir> ledger --format smooth-research --jsonl > observations.jsonl
```

`--cursor <c>` resumes after a cursor (`""` starts at the beginning); only then is
`{"next_cursor": …}` written, to stderr, after stdout has been flushed. Without `--cursor` stderr is empty, so
`> file 2>&1` also yields one object per line. Pretty-printed, an ended MIG job looks like this:

```json
{
  "attempt_id": "ATT-0001-1",
  "execution_ref": {
    "executor_namespace": "miyabi-pbs",
    "kind": "hpc_job",
    "locator": "/work/<group>/<user>/<project>/.miyabi-mcp/jobs/3790001/record.json",
    "opaque_id": "3790001.opbs"
  },
  "execution_state": "ended",
  "observed_at": "2026-11-03T14:05:10+09:00",
  "occurred_at": "2026-11-03T14:04:31+09:00",
  "outcome": "success",
  "raw_state": "F Exit_status=0",
  "record_id": "miyabi-pbs:3790001.opbs:3",
  "source": "miyabi-mcp",
  "source_ref": "qstat -H -f 3790001.opbs @miyabi-g2",
  "source_sequence": 3,
  "usage": {
    "accounting_ref": "miyabi-pbs:3790001.opbs",
    "basis": "measured",
    "hardware": "GH200 MIG",
    "quantity": 0.171389,
    "resource_type": "gpu_mig_instance",
    "source_ref": "resources_used.walltime=00:10:17 x nvnodes-mig=1",
    "unit": "mig_instance_hours"
  }
}
```

- `usage` appears only on an ended job with a measured walltime. `quantity` is walltime × nodes in
  `node_hours` (G and C) or walltime × instances in `mig_instance_hours` (MIG). The native record
  (`format="records"`) keeps the same `usage` without `accounting_ref`, which the export adds as
  `miyabi-pbs:<job_id>`.
- No `usage`: events before the end, a job that never started (`raw_state` `FINISH no-start`), or one whose
  PBS history expired before it was seen to end. Nothing is written as 0 in its place. A job that did run
  can still measure 0 (`resources_used.walltime=00:00:00`, for example a script that exits at once).
- `attempt_id` is present only for jobs submitted with a `client_ref`; `occurred_at` is PBS's own time
  when known.
- The site TOKEN is not mixed into usage: `include_token=true` adds `token_usages` with
  `unit` `miyabi_token`, `basis` `reported` and `accounting_ref` `miyabi-pbs:<job_id>:token`.
- A correction (`reconciled`) would carry `correction_of` and `note`; nothing generates one yet.
- The same event always exports to the same bytes; fields added to the native ledger (such as where the
  job ran, `state.pbs`) are not exported.

## Tests

```bash
uv sync && .venv/bin/python -m unittest discover -s tests -v     # fake PBS and fake ssh; submits nothing
node --test tests/pi-notify.test.mjs                            # Node 24+, simulated Pi session
```

The fake PBS replays anonymized output captured on miyabi-g1 (2026-10-30).

## Status (v0.1)

Verified on Miyabi-G (2026-10-30): read-only queries against live PBS; the MCP server over `ssh -T`;
submission with a project policy (debug-mig); cancelling held and running jobs; Exit_status of qdel on a
running job (271) and of a walltime kill (−29); a background-command notification over ssh from a
workstation; a debug-mig job (its slice was 2g.24gb; PBS assigns slices, see Batch job scripts); the
notification daemon on a workstation over real ssh; and, in smooth-research's end-to-end test, a group of
three jobs notified once through the listener, acknowledged and exported into `rl run record`. herdr, tmux
and codex_queue delivery and Miyabi-C have not been run live. The 2026-11-05 changes (daemon states and exit
reports, the 60 s interval, budget, MIG shapes, export output) are covered by the fake-PBS tests only.

Interactive verification (2026-10-31 UTC / 2026-11-01 JST), through pi-env-mcp on `miyabi-g`: a one-node
`interact-g` allocation on `mg0004` (job `3752062.opbs`) passed both allocation guards, retained shell
variables/cwd across calls, survived a failing child check and exited normally (PBS Exit_status 0).
A second allocation on `mg0032` (`3752112.opbs`) ran all 52 tests successfully, then was cancelled through
`job_cancel` (PBS Exit_status 265, ledger outcome `cancelled`). Both were confirmed finished, with no
active jobs left in the test project. Transcript tails, idempotent launch retries and rejection of login-side
allocation checks were also verified. C and MIG interactive allocations, and real connection-loss cleanup, remain untested live;
fake-PBS tests cover C/MIG planning and disconnect cleanup before and after receipt of the job ID.

Hosted by pi-env-mcp (2026-11-06, commit 69f2f5a on miyabi-g1): smooth-research's joint test ran a Claude and a
Codex coordinator against the hosted server with read-only calls and dry runs. A run of the hosted server on the
fake PBS checked the rest:
- job_wait progress kept a 90 s call past pi-env-mcp's 60 s request timeout;
- a cancelled wait stopped polling, and the next call was answered within 0.08 s;
- a job that ended during a wait was reported 6 s later;
- when the client closed pi-env-mcp's stdin, pi-env-mcp exited 0.11 s later and left no process on the node.

notifyd and `export_command`, still over ssh, were not exercised in this round.
