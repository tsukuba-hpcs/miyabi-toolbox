# miyabi-workspace：本地开发，Miyabi 跑实验

第一版已实现，见 [miyabi-workspace](../miyabi-workspace/SKILL.md)；本文记录设计依据，与实际行为不符时以实现为准并更新本文。`miyabi-workspace` 是 `miyabi-toolbox` 中与 `miyabi-mcp` 并列的独立组件。它只解决一个问题：**让远端作业使用本地 Git 中确定版本的代码，且后续开发不影响已排队的作业。**

## 组件边界

第一版只交付 `miyabi-workspace/SKILL.md` 和 `miyabi-workspace/bin/miyabi-sync`。Skill 说明如何组合现有工具；CLI 在工作站执行本地 Git 和 SSH 命令，发布快照并返回路径，不投递作业。

- `pi-env-mcp` 提供登录节点上的文件、终端访问和远端 MCP 托管。
- `miyabi-mcp` 在登录节点管理 PBS 投递、预算、作业账本和通知。它会保存 PBS 脚本，但不会冻结脚本引用的整个代码目录，也不需要反向访问工作站。
- Agent 将同步结果传给现有 `job_submit`，核查结果并在本地研究笔记中记录依据。可用 mrea，但不依赖它。

不新增 MCP Server、后台同步、远端开发分支或第二份作业账本。只使用 CLI 和 SSH 也能发布代码。

[miyabi-mcp DESIGN.md](../miyabi-mcp/DESIGN.md) §11.1 原先写着由 smooth-research 的 skill 配合 pi-env-mcp `upload` 制作快照、PBS 日志放在默认的 `.miyabi-mcp/logs/`，已改为指向本组件；toolbox README 的 skill 表和安装说明已加入本组件。

## 一次配置

工作站的 SSH 别名和 pi-env-mcp host 都叫 `miyabi-g`。完成主机信任与 SSH 复用认证（`ssh -fN miyabi-g` 打开主连接）后，按 [miyabi-mcp 的注册说明](../miyabi-mcp/README.md#register-with-an-agent) 托管远端 `miyabi-pbs`。所有 Agent 使用同一远端项目绝对路径 `P`，用 `pbs_context` 核对项目和策略。已有 project proxy 的团队由代理绑定 `P`，不同会话使用不同 recipient（pi-env-mcp 的 `--recipient`，即 miyabi-mcp 的 `receiver_id`）。

在工作站把 `miyabi-workspace/bin/miyabi-sync` 链接到 `PATH` 中的目录，并按 [toolbox README](../README.md#install) 的方式把 `miyabi-workspace` 链接到工作站各 Agent 的 skills 目录；README 现有的安装循环面向 Miyabi 上的 Agent。

在研究项目说明中写明 `P`、数据位置和计算环境。在 `/work` 上准备如下布局，不把快照或运行目录注册成单独的 PBS 项目：

```text
/work/GROUP/USER/demo/              # P
├── .miyabi-mcp/                    # 现有项目账本和策略
├── snapshots/<完整 commit>/        # 只读代码，含 pbs/job.sh 和 .miyabi-snapshot.json
├── envs/<环境>/                    # 计算环境，G 与 C 各建一份，不随代码传输
├── runs/<run>/                     # 一次投递的参数、日志、产物
└── datasets/                       # 已有数据，不随代码传输
```

**commit 标识代码，run 标识一次投递。** 同一 commit 跑 100 组参数只发布一次快照，分别创建 100 个运行目录。不同 run 可并行，不能用 commit 代替投递幂等键。

快照只读且不含 `.venv`，作业不能在快照里安装依赖（`uv run` 默认会先同步环境）。按 [python-env](../miyabi-pbs-shell-template/references/python-env.md) 在目标系统的登录节点由锁文件建立 `envs/<环境>/`：venv 不能在 G（aarch64）与 C（x86_64）间共用。环境与快照同理：锁文件变化时新建环境，不原地升级排队作业正在使用的环境。作业用该环境解释器的绝对路径，并在 `labels.env` 记下环境名和锁文件摘要。

`snapshots/` 专供本工具发布。采用 experiment-platform `release` 流程的实验使用它自己的实验根目录，不与本工具共用 `snapshots/`。

## 发布代码：拟议 CLI

在本地仓库根目录执行，默认 SSH 别名为 `miyabi-g`：

```bash
P=/work/GROUP/USER/demo
miyabi-sync --project-dir "$P" HEAD
```

stdout 只输出一个 JSON 对象，供 Agent 直接取值。失败时同样输出 `{"ok": false, "error": {"code": …, "message": …}}` 并以非零退出，说明写到 stderr。成功时例如：

```json
{
  "ok": true,
  "host": "miyabi-g",
  "commit": "0123456789abcdef0123456789abcdef01234567",
  "tree": "89abcdef0123456789abcdef0123456789abcdef",
  "archive_sha256": "…",
  "snapshot": "/work/GROUP/USER/demo/snapshots/0123456789abcdef0123456789abcdef01234567",
  "reused": false,
  "dirty": false,
  "pushed": false
}
```

`reused` 表示复用了已有快照；`dirty` 只在 `--allow-dirty` 时可能为 true，表示工作树有未随传的修改；`pushed` 表示该 commit 能否从本地已知的远端跟踪分支到达。

1. **确定版本。** 在本地把指定 revision 解析成完整 commit `rev`，后续只用这个值。只发布已提交内容，不上传 `.git`、本地环境或研究库。`rev` 是当前 HEAD 而工作树、暂存区有修改或有未被忽略的未跟踪文件时，默认拒绝，否则 Agent 会以为刚做的修改已在远端运行；`--allow-dirty` 才放行，快照仍只含 commit 内容。发布前建本地 ref `refs/miyabi/published/<rev>`，使该 commit 在 rebase、amend 后不被 gc 回收。`pushed: false` 时提醒推送：否则快照可能是这份代码唯一的副本。
2. **复用或传输。** 第一个 SSH 会话检查目标：`P/snapshots/$rev` 内有 `.miyabi-snapshot.json`、其中 commit 与 `rev` 一致且整个目录不可写时，直接复用。目标存在但不满足这些条件（来源不明、不完整或可写）时报错，不覆盖。目标不存在时，本地先把 `git archive "$rev"`（在仓库顶层执行：从子目录执行只会打包该子目录）写入临时文件，检查其退出码并计算大小和 sha256；归档超过 256 MiB（`--max-bytes`）时拒绝。再在第二个 SSH 会话中于 `snapshots/` 内建唯一临时目录 `.tmp-<commit 前 12 位>-<登录节点>-<远端 pid>-<时间>`，把归档送入同名的 `.tar` 临时文件，并在同一会话内完成：
   - 收到的字节数和 sha256 都与本地值一致，才用 `tar` 解包到临时目录，且 `tar` 须退出 0。只看 `tar` 的退出码不够：GNU tar 1.35 实测，流恰好断在文件边界时退出 0，只解出部分文件。先核对再解包，也不依赖 `git archive` 两次输出相同。
   - 写入 `.miyabi-snapshot.json`（commit、tree、archive_sha256、工具版本、发布时间），然后 `chmod -R a-w`。
   - 再次确认目标不存在后，用 `mv -T`（即 rename(2)）原子改名为 `snapshots/$rev`。不能用普通 `mv`：目标若已是可写目录，它会把临时目录挪进去并返回 0。`mv -T` 拒绝非空目标；检查与改名之间的窗口最多替换一个空目录，不会覆盖已有内容。
   - 临时目录必须与目标同在 `snapshots/` 下：同一文件系统内改名才原子；而且去掉写权限后，把目录移到另一父目录还需要该目录自身的写权限（更新 `..`），会以 EACCES 失败。
3. **并发与失败。** 同一版本并发发布时，改名失败的一方核对并复用先完成的快照，删除自己的临时目录。失败时返回非零，只清理自己的临时目录：它可能已去掉写权限，先 `chmod -R u+w` 再删除。传输中断不能让半份代码成为可复用快照。进程被强行终止时会留下 `.tmp-*`，名字中的登录节点、pid 和时间用于确认发布者已不在运行，之后手动删除。
4. **远端执行。** 远端逻辑是一段标准库 Python，CLI 把它作为 `python3 -I -B -c` 的参数随 ssh 发送，由登录节点的 `/usr/bin/python3`（3.9，`--remote-python` 可改）执行，远端不需要安装任何东西。
5. **SSH 会话。** 一次发布最多用两个 SSH 会话，均为 `ssh -T -o BatchMode=yes`，经已打开的主连接。一个主连接同时最多承载 10 个会话（见 miyabi-mcp README）；遇到 `Session open refused` 时像 notifyd 一样重试两次，仍失败则返回 `ssh_sessions_full`。

第一版适用于小型、可直接由 Git 导出的源码仓库。依赖 submodule、LFS、导出过滤（`export-ignore`、`export-subst`）或外部软链接的项目需另行核对实际材料。数据与计算环境版本另记，不能仅凭 commit 推断。登录节点只做轻量传输和检查，测试、构建和项目代码遵循 [miyabi-basic](../miyabi-basic/SKILL.md)。

## 投递：复用现有 miyabi-mcp

Agent 选取项目内唯一的 `run`，例如 `r-001`，通过 pi-env-mcp 在远端用 `mkdir` 新建 `D=$P/runs/$run`，拒绝覆盖。在 `$D` 中写入本次参数 `config.yaml` 和 `run.json`（run、commit、snapshot、环境、request_key、创建时间），随后对这两个文件 `chmod a-w`；`$D` 本身保持可写，供作业写产物。令 `S` 为 CLI 返回的 `snapshot`。

**一个 run 只对应一次投递。** 用同一 `request_key` 重试只会返回已有作业。作业实际运行后失败（节点故障、OOM 等）需要重跑时，新建一个 run：新目录、复制 config、新 key，并加 `labels.rerun_of=<原 run>`。不重用原目录，否则 `pbs.log` 和产物会被覆盖。

用 `pbs_queues` 确认资源后，向 `job_submit` 提供实际的 `group`、`queue`、`select`、`walltime` 及以下参数（路径均展开为远端绝对路径）：

| 参数 | 值 |
| --- | --- |
| `script` | `$S/pbs/job.sh` |
| `workdir` | `$S` |
| `env.RUN_DIR` | `$D` |
| `output` | `$D/pbs.log` |
| `labels.code_commit` | CLI 返回的完整 `commit` |
| `labels.env` | 环境名和锁文件摘要 |
| `request_key`、`client_ref` | `$run` |
| `notify` | 预计超过几分钟的作业必填，见下文 |

PBS 从 `$HOME` 启动。脚本在所有 `#PBS` 行之后切到只读快照，显式从本次运行目录读取参数并写入产物，不向共享快照写缓存或安装依赖。计算节点检查和模块加载照 [miyabi-pbs-shell-template](../miyabi-pbs-shell-template/SKILL.md) 的模板。`XDG_CACHE_HOME`、`TRITON_CACHE_DIR`、`HF_HOME` 等缓存默认落在 `$HOME`（Miyabi 上配额很小），按[存储放置](../miyabi-pbs-shell-template/references/filesystem-network.md)指到 `/work` 或作业本地目录。

```bash
set -eu
cd -- "${PBS_O_WORKDIR:?}"
# 计算节点检查、模块加载和缓存位置按模板与项目补充
PYTHON_BIN=/work/GROUP/USER/demo/envs/demo-g/bin/python   # 环境按项目替换
printf '%s\n' "PBS_JOBID=$PBS_JOBID" "MIYABI_SUBMIT_ID=${MIYABI_SUBMIT_ID:-}" "HOST=$(hostname)" >"${RUN_DIR:?}/job.env"
exec "$PYTHON_BIN" -B train.py --config "$RUN_DIR/config.yaml" --output "$RUN_DIR"
```

先 `dry_run=true` 核对计划、费用与告警，并确认 `code.mutable` 检查报告代码目录只读。预计超过几分钟的作业在 dry run 时就带上 `notify`，因为它计入 `plan_digest`。在授权范围内保持其余参数不变，10 分钟内带返回的 `plan_digest` 和 `dry_run=false` 投递，记录 PBS job ID。带 `notify` 时执行结果中 `next` 给出的命令后结束本轮；Pi 会话按 [miyabi-basic](../miyabi-basic/SKILL.md) 设置 `deliver`。

**超时不代表提交失败**：用原 `request_key` 重试（会返回已提交的作业），或查 `job_list`、`ledger_query(client_ref=$run)`，不重新创建目录或换键重投。项目服务模式下 `request_key` 和 plan 绑定到 receiver：只有原 recipient 的会话能用原键重试，其他会话会得到 `receiver_mismatch`，但仍能用 `job_list`、`ledger_query` 查看账本。新会话接手一次结果不明的提交时，确认不存在该 run 的作业（作业名默认取 `client_ref`）后才新建 run 重投；无法确认时交给用户。

## 结果与接续

用 `job_get` 看状态、退出码和日志尾。几分钟内结束的作业用 `job_wait` 短等；更长的作业等通知，收到后核查输出并 `notify_ack`。取消时用 `job_cancel` 预览后带摘要及原因确认。通过 pi-env-mcp 查看小报告，或用它的 `download` 或 `scp` 取回指标，大型产物留在远端。核对实际输出，不把正常退出当作研究结论。

研究笔记保留问题、项目路径、run、commit、job ID、环境、输入版本、证据路径和解释。`$D/run.json` 和 `$D/job.env` 让运行目录在没有笔记时也能说明自己。

清理快照前，用 `ledger_query(labels={"code_commit": rev})` 和 `job_list(labels={"code_commit": rev})` 核对依赖它的排队和运行作业，并核对笔记中计划复用它的实验；单个作业结束不代表快照可以删除。`pushed: false` 的 commit 先推送或保留 `refs/miyabi/published/<rev>`，否则删除快照可能丢掉这份代码。删除前先 `chmod -R u+w`。第一版不自动回收。

## 待验收

- A 排队时本地修改代码并发布 B，A 仍读原快照。
- 两个 Agent 同时发布同一 commit，最终只有一份完整快照；中断传输后重试不复用残缺内容。
- 传输流恰好断在文件边界（`tar` 退出 0）时不发布。
- 目标位置已有来源不明的可写目录时报错，临时目录不会被挪进其中。
- 工作树有修改时默认拒绝；`--allow-dirty` 时结果标 `dirty: true`，快照只含 commit 内容。
- 同一快照投递两组参数，配置、日志和结果互不覆盖；重跑使用新 run，不覆盖原 run。
- dry run 的 `code.mutable` 检查报告代码目录只读。
- SSH 会话被拒时按约定重试，仍失败则返回 `ssh_sessions_full`。
- 原会话关闭后，新 Agent 能从项目说明、笔记、运行目录和远端账本定位作业、代码与结果；在项目服务模式下不能用原键重试时，按上文处理。

## 验证记录

- 离线：`miyabi-workspace/tests` 的 12 个用例用本机模拟登录节点，覆盖发布与复用、四个并发发布者、在 tar 成员边界截断、目标处来源不明的目录、可写快照、未提交修改、会话被拒后的重试与 `ssh_sessions_full`。另手工构造了改名竞态（检查之后、改名之前出现对方的快照），结果为复用且不留临时目录。
- Miyabi-G，2026-12-15（JST），demo 仓库 `UnbearableFate/miyabi-workspace-demo`（私有），`P=/work/xg24i002/x10041/miyabi-workspace-demo`，`debug-mig` 1 个实例：
  - r-001、r-002 用 v1 快照投递，v2 快照在 01:14:14 发布，两作业在 01:14:28 后才开始运行，结果仍为 v1 和 v1 的 commit；r-003 用 v2 快照，结果为 v2。三者 `Exit_status=0`，配置、日志和结果各在自己的运行目录。
  - 三个发布者并发发布同一 commit：一个发布，两个复用。截断在成员边界的传输返回 `transfer_incomplete`，不留快照或临时文件，重试后正常发布。目标处预置的可写目录返回 `target_conflict`，内容原样保留。
  - 未提交修改被拒；dry run 的 `code.mutable` 报告只读；同一 `request_key` 再次提交返回同一作业（`idempotent: true`）；`ledger_query` 能按 `client_ref` 和 `labels.code_commit` 找到作业。
  - 未在真实环境验证：会话被拒（`ssh_sessions_full`）、项目服务模式下跨 receiver 的重试、`notify`。
