---
name: miyabi-workspace
description: Develop locally and run Git HEAD as Miyabi PBS jobs. Sync a named worktree with miyabi-sync, isolate queued and running jobs, submit with miyabi-mcp and record versions and results.
---

# Miyabi Workspace

**One local worktree per independent experiment, one run directory per submission.**
Miyabi copies the PBS script at submission but reads the code at runtime. From
submission until **all** jobs using a remote worktree have finished, never sync,
edit or remove it. You may continue editing locally. For another version, create
a new local worktree with a unique basename. Serialize operations on each name;
`miyabi-sync` neither checks PBS nor locks the worktree across sessions.

## 1. Sync from the workstation

Confirm the project's absolute `/work` path `P` with `pbs_context`. Use one `P`
per repository across agents. Keep data in `datasets/` and environments in
`envs/` under `P`, not in Git. Build a separate [environment](../miyabi-pbs-shell-template/references/python-env.md)
per system and lock file; never upgrade one in use. Leave `.miyabi-mcp/` alone.

Commit the code and job script first. From inside the local worktree:

```bash
miyabi-sync --project-dir "$P" --list    # inspect remote versions, not job status
miyabi-sync --project-dir "$P"           # default SSH alias: miyabi-g
```

Use the JSON `worktree` (`W`) and full `commit`. The tool pushes HEAD to
`P/repo.git` and checks it out detached at `${P}-worktrees/<local basename>`.
For `P=/work/GROUP/USER/bb-muon`, use `/work/GROUP/USER/bb-muon-worktrees/<name>`,
never a directory inside `P`. Pass `P` itself to `--project-dir` and PBS.
`--list` shows only the sync repository's registrations and refs, not other clones' worktrees.
Same names share a target. Inspect `untracked.paths` with pi-env-mcp **even when
`changed` is false**: ignored files can also affect imports or configuration.
`on_remote_branch` refers to local remote-tracking branches, not Miyabi. Keep
`refs/miyabi/synced/<commit>` locally for versions lost to amend, rebase or squash.
The first push transfers history; submodules and LFS are unsupported. Do not run
project code, builds or tests on login nodes.

On failure, read `error.code` and `message`:

- `legacy_worktree` (`--list` state `legacy`): do not reuse the name or submit from the old path. After all dependent jobs finish, verify ownership and an absent destination, then use `git -C "$P/repo.git" worktree move "$P/worktrees/$name" "${P}-worktrees/$name"` on Miyabi (create the sibling parent first if absent). Recheck `--list`.
- `dirty_worktree`: commit first. `--allow-dirty` syncs HEAD without local edits.
- `remote_dirty`, `checkout_failed`: inspect paths, save useful changes and resolve conflicts before retrying. Never overwrite unknown files (`target_conflict`).
- `ssh_sessions_full`: close idle MCP clients. After disconnects or `concurrent_update`, confirm prior operations have stopped. Check `--list`: `head` is checked out, `ref` is pushed. Retry sync to finish an interrupted checkout. `ready` means matching versions only.

## 2. Prepare and submit

On the login node via pi-env-mcp, `mkdir "$P/runs/$run"` without `-p` for a
unique run (e.g. `r-001`). In that directory `D`, write `config.json` and
`run.json` (run, worktree, commit, environment, request_key, creation time).
`chmod a-w` both files; leave `D` writable. Use a fresh run and `labels.rerun_of`
for a rerun.

In the committed [PBS script](../miyabi-pbs-shell-template/SKILL.md), keep the
compute-node guard. Before running project code, verify the detached HEAD:

```bash
set -eu
cd -- "${PBS_O_WORKDIR:?}"
gitdir=$(sed -n 's/^gitdir: //p' .git)
CODE_COMMIT=$(cat "${gitdir:?}/HEAD")
printf '%s\n' "PBS_JOBID=$PBS_JOBID" "MIYABI_SUBMIT_ID=${MIYABI_SUBMIT_ID:-}" "HOST=$(hostname)" \
  "EXPECTED_CODE_COMMIT=${EXPECTED_CODE_COMMIT:?}" "CODE_COMMIT=$CODE_COMMIT" >"${RUN_DIR:?}/job.env"
if [ "$CODE_COMMIT" != "$EXPECTED_CODE_COMMIT" ]; then
  echo "Workspace changed: expected $EXPECTED_CODE_COMMIT, found $CODE_COMMIT" >&2
  exit 78
fi
export CODE_COMMIT
PYTHON_BIN=/work/GROUP/USER/demo/envs/demo-g/bin/python
exec "$PYTHON_BIN" -B train.py --config "$RUN_DIR/config.json" --output "$RUN_DIR"
```

Keep outputs in `D` and caches on `/work` or job-local storage, never in `W`.
After `pbs_queues`, call `job_submit` with group, queue, select, walltime and:

| Argument | Value |
| --- | --- |
| `script`, `workdir` | `<W>/pbs/job.sh`, `<W>` |
| `env` | `{"RUN_DIR":"<D>","EXPECTED_CODE_COMMIT":"<commit>"}` |
| `output` | `<D>/pbs.log` |
| `labels` | `{"code_commit":"<commit>","env":"<env and lock digest>"}` |
| `request_key`, `client_ref` | run name |
| `notify` | required beyond a few minutes; include in dry run |

1. `dry_run=true`: read all checks. `code.mutable` is an expected warning; proceed only if you can keep `W` unchanged until completion.
2. Within user authorization, repeat with `dry_run=false` and the returned `plan_digest` (10 minutes). Record the job ID. With `notify`, run the command named in `next` and end the turn.
3. On timeout retry with the **same** `request_key` or check `job_list` and `ledger_query(client_ref=<run>)`. Project proxy plans and keys belong to the original receiver. On `receiver_mismatch` inspect the ledger; never resubmit under a new key while submission is uncertain.

## 3. Verify and clean up

Use `job_wait` only for short jobs, `job_get` for exit status and log tail. Check
outputs and compare both commits in `job.env` with `run.json`. Exit 78 means a
version mismatch, not a training result. Do not attribute results to a commit if
verification is missing, versions differ or the worktree changed during execution.
Record question, project, run, worktree, commit, job ID, environment, inputs,
evidence paths and interpretation. After checking notified jobs, `notify_ack`.

After all dependent jobs finish, `miyabi-sync --project-dir "$P" --remove`
removes only the remote worktree and its ref. For a deleted local worktree use
`--remove --name <name>` from another worktree. `--force` discards remote edits
and extra files, including ignored ones; obtain approval first.
