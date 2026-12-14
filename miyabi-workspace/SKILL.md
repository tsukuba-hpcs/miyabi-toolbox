---
name: miyabi-workspace
description: Develop in a local Git repository and run experiments on Miyabi without later edits changing queued jobs. Use on a workstation when submitting local code as Miyabi PBS jobs: publish a commit as a read-only snapshot with miyabi-sync, create a run directory, submit with miyabi-mcp, and record commit, run and job for later sessions.
---

# Miyabi Workspace: Develop Locally, Run on Miyabi

A job reads its code when it starts, not when it is submitted. Run every job from
a read-only snapshot of one commit, so that edits and new commits never change a
queued job. **A commit identifies code; a run identifies one submission.**

Tools: `bin/miyabi-sync` in this directory (workstation: local Git and ssh),
pi-env-mcp (files and shells on the login node), miyabi-mcp (PBS). Design and
rationale: [design/miyabi-workspace.md](../design/miyabi-workspace.md).

## Project layout

The research project's notes name the remote project directory `P` (absolute,
on `/work`), its data and its environments. Every agent uses the same `P`;
`pbs_context` confirms it and its policy.

```text
P/
├── .miyabi-mcp/              # miyabi-mcp ledger and policy (do not edit)
├── snapshots/<commit>/       # read-only code, written only by miyabi-sync
├── envs/<env>/               # environments, one per system (G aarch64, C x86_64)
├── runs/<run>/               # one submission: config, log, outputs
└── datasets/                 # data, never in Git
```

Snapshots hold no `.venv`. Build environments on the target system's login node
from the lock file ([python-env](../miyabi-pbs-shell-template/references/python-env.md));
when the lock file changes, build a new environment instead of upgrading one that
queued jobs use.

## 1. Publish the code

Commit first; then, from the local repository:

```bash
miyabi-sync --project-dir "$P" HEAD      # --host miyabi-g is the default
```

stdout is one JSON object. On success use `commit` and `snapshot`; `reused` says
the snapshot already existed, `pushed: false` that the commit is on no
remote-tracking branch (push it before the snapshot is ever deleted). On failure
(`ok: false`, exit 1) act on `error.code`:

| Code | Do |
| --- | --- |
| `dirty_worktree` | Commit the listed paths (or `git stash`). `--allow-dirty` publishes the commit without them; use it only when they must not run |
| `target_conflict` | Something not published by miyabi-sync is at `snapshots/<commit>`. Inspect it and ask the user; never delete or overwrite it to get past the error |
| `transfer_incomplete`, `ssh_failed`, `ssh_timeout` | Nothing was published; run the same command again |
| `ssh_sessions_full` | The ssh master carries at most 10 sessions: close MCP clients and agents no longer needed, then retry |
| `project_missing` | Create `P` (or fix the path) |

## 2. Create the run

Pick a run name unique in the project, e.g. `r-001` (it becomes the job name:
start with a letter). On the login node (pi-env-mcp `bash`/`write`):

```bash
D="$P/runs/r-001"
mkdir "$D"                    # no -p: an existing run is an error, never reused
# write $D/config.yaml (the parameters) and $D/run.json:
#   {"run": "r-001", "commit": "...", "snapshot": "...", "env": "...", "request_key": "r-001", "created_at": "..."}
chmod a-w "$D/config.yaml" "$D/run.json"
```

`$D` stays writable for the job's outputs. A run is submitted once. To repeat
it after the job ran and failed, create a new run (new directory, copied config,
new key) and label it `rerun_of=<old run>`; never reuse a run directory.

## 3. The job script

Keep it in the repository, e.g. `pbs/job.sh`, written from the
[shell templates](../miyabi-pbs-shell-template/SKILL.md) (compute-node guard,
modules). PBS starts the job in `$HOME`; after the `#PBS` lines:

```bash
set -eu
cd -- "${PBS_O_WORKDIR:?}"                   # the snapshot
PYTHON_BIN=/work/GROUP/USER/demo/envs/demo-g/bin/python
printf '%s\n' "PBS_JOBID=$PBS_JOBID" "MIYABI_SUBMIT_ID=${MIYABI_SUBMIT_ID:-}" "HOST=$(hostname)" >"${RUN_DIR:?}/job.env"
exec "$PYTHON_BIN" -B train.py --config "$RUN_DIR/config.yaml" --output "$RUN_DIR"
```

Read parameters from and write everything to `$RUN_DIR`; never write into the
snapshot (no installs, no caches). Point `XDG_CACHE_HOME`, `TRITON_CACHE_DIR`,
`HF_HOME` and similar away from `$HOME`
([storage](../miyabi-pbs-shell-template/references/filesystem-network.md)).

## 4. Submit with miyabi-mcp

After `pbs_queues`, call `job_submit` with the actual `group`, `queue`,
`select` and `walltime`, and (absolute remote paths):

| Argument | Value |
| --- | --- |
| `script` | `<snapshot>/pbs/job.sh` |
| `workdir` | `<snapshot>` |
| `env` | `{"RUN_DIR": "<D>"}` |
| `output` | `<D>/pbs.log` |
| `labels` | `{"code_commit": "<commit>", "env": "<env and lock digest>"}` (+ `rerun_of`) |
| `request_key`, `client_ref` | the run name |
| `notify` | required for jobs longer than a few minutes |

1. `dry_run=true`. Read every check; `code.mutable` must say the code is read
   from read-only directories. `notify` belongs in the dry run: it is part of
   `plan_digest`.
2. Within the scope the user authorized, call again with the same arguments,
   `dry_run=false` and the `plan_digest` (valid 10 minutes). Record the job ID.
   With `notify`, run the command `next` names and end the turn.
3. **A timeout is not a failure.** Repeat with the same `request_key` (it
   returns the job if one was submitted) or look with `job_list` and
   `ledger_query(client_ref=<run>)`. Never create a new run or key for it. Under a
   project proxy, keys and plans belong to the session (receiver) that made
   them: another session gets `receiver_mismatch` but can still read the ledger.
   Resubmit as a new run only after confirming no job of that run exists; if you
   cannot confirm it, ask the user.

Without hosted miyabi-mcp tools, the CLI on the login node does the same:
`<toolbox>/miyabi-mcp/bin/miyabi-mcp --project-dir "$P" call job_submit '<json>'`.

## 5. Results and records

- `job_get` (state, exit status, `tail_lines`); `job_wait` only for jobs of a
  few minutes. When notified, check the outputs, then `notify_ack`.
- Exit 0 is not a result: read the outputs in `$D`. Copy back small reports
  (pi-env-mcp `download` or `scp`); keep large artifacts on Miyabi.
- Research notes keep the question, `P`, run, commit, job ID, environment, input
  versions, evidence paths and interpretation. `run.json` and `job.env` let a
  later session identify a run without the notes.

## 6. Deleting a snapshot

Not automatic. Before deleting `snapshots/<commit>`, check
`ledger_query(labels={"code_commit": "<commit>"})`, `job_list` with the same
labels, and the notes for planned reuse; one finished job does not free a
snapshot. Push the commit first (or keep `refs/miyabi/published/<commit>`,
which miyabi-sync creates), then `chmod -R u+w` and delete, with the user's
agreement.

## Limits

For small source repositories exportable by `git archive` (default limit
256 MiB, `--max-bytes`). Submodules, LFS files, `export-ignore`/`export-subst`
and symlinks out of the tree are not resolved: check what the snapshot actually
contains. Data and environment versions are recorded separately; a commit
does not imply them. The login node only receives and unpacks; tests, builds and
project code run on compute nodes ([miyabi-basic](../miyabi-basic/SKILL.md)).
