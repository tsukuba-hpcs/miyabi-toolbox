---
name: miyabi-basic
description: Basic rules for running programs on the Miyabi supercomputer. Use before running anything beyond light commands on a Miyabi login node (hostname miyabi-g*), such as tests, builds or run project code, and to choose between an interactive node and a miyabi-mcp batch job.
---

# Miyabi Basics

## 1. Login nodes: light work only

On a login node (`hostname` matches `miyabi-g*`), run only light programs:
editing, git, file inspection, scheduler queries, small scripts. Do not run
anything that needs much CPU or memory, or a GPU: unit or smoke tests, project
code, large builds, heavy imports such as `import torch`. If you cannot bound a
command's cost, treat it as heavy.

## 2. Quick single-node runs: an interactive node through a subagent

For unit tests, smoke tests and other single-node runs whose results you need
soon, start a subagent that takes an interactive node and runs them there:

```bash
qsub -I -q interact-g -W group_list="${GROUP_ID:?Set the PBS group}" -l select=1 -l walltime=01:00:00
```

- Before any work, check that `hostname` is a compute node (`mg<N>`).
- Keep the session until every related run is done, reusing it instead of
  queueing again; then exit to free the node.

## 3. Long runs: miyabi-mcp

Run long project workloads as batch jobs through the `miyabi-mcp` tools.

In a persistent Pi session with `miyabi-notify.ts` loaded, read `printenv PI_SESSION_ID` in Pi's bash
and set `notify.deliver` to `{"method":"pi","session":"<actual ID>"}` in both plan and submission
(unless the project proxy binds the receiver). Run the returned `daemon.start_command` on Pi's machine.
When notified, verify the outputs and `notify_ack` the final message.
