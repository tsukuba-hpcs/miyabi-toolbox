# miyabi-workspace：本地工作树与 Miyabi 工作树一一对应

`miyabi-workspace` 是 `miyabi-toolbox` 中与 `miyabi-mcp` 并列的独立组件。它只解决一个问题：**本地每个 Git 工作树在 Miyabi 上有一个同名工作树，作业直接从那里运行。同步成功时，远端 HEAD 等于本次选定的本地 HEAD，暂存区和已跟踪文件干净。** 不保证目录逐文件相同，也不冻结代码。

## 模型与职责

- 本地工作树 A ↔ 远端工作树 `${P}-worktrees/A`，一一对应。Agent 在本地 A 上开发、提交，执行一次 `miyabi-sync`，远端 A 就检出到同一个 commit。
- 远端工作树是本地的镜像，不在远端开发。远端只做投递和运行。
- **以工作树为隔离单位。** `miyabi-sync` 不查 PBS。Agent 从投递起到所有依赖 A 的作业结束前，不同步或删除远端 A；本地可以继续开发。要并行跑另一个版本就新建本地工作树 B。作业启动时核对预期 commit，不符即退出，不替代运行期间的隔离。
- 一个工作树由一个 agent 管理，同名的同步和删除必须串行。Git 的锁不覆盖整个同步过程；工具只检测部分竞争，不提供跨会话互斥。不同名字可并行。
- 工作树用完后：本地合并、推送，用 `miyabi-sync --remove` 删除远端 A，再在本地 `git worktree remove`。

## 组件边界

`miyabi-workspace/SKILL.md` 说明工作流。工作站的 `bin/miyabi-sync` 通过 SSH 发送同一组件内的 `lib/remote.py`，不要求在远端安装工具，不投递作业。

- `pi-env-mcp`：agent 查看登录节点上的文件、运行命令（检查远端工作树、写运行目录）。`miyabi-sync` 自身经 OpenSSH 连接（`git push` 需要 ssh），与 pi-env-mcp 无关。
- `miyabi-mcp`：在登录节点投递、记账、通知。
- Agent 把同步结果传给 `job_submit`，在研究笔记中记录 run、commit 和作业。

不新增 MCP Server、后台同步或第二份作业账本。

## 一次配置

工作站的 SSH 别名为 `miyabi-g`（`--host` 可改），已打开复用的主连接（`ssh -fN miyabi-g`）。miyabi-mcp 按其 README 注册。所有 agent 使用同一个远端项目目录 `P`，用 `pbs_context` 核对。把 `miyabi-workspace/bin/miyabi-sync` 链接到 `PATH`，把 `miyabi-workspace` 链接到各 agent 的 skills 目录。

一个研究仓库对应一个 `P`。布局：

```text
/work/GROUP/USER/demo/              # P
├── .miyabi-mcp/                    # miyabi-mcp 账本和策略
├── repo.git/                       # 裸仓库，miyabi-sync 首次同步时创建
├── envs/<环境>/                    # 计算环境，G 与 C 各一份，不在 Git 中
├── runs/<run>/                     # 一次投递的参数、日志、产物
└── datasets/                       # 数据，不在 Git 中
/work/GROUP/USER/demo-worktrees/<名字>/  # 与 P 同级，detached HEAD
```

工作树里不放 `.venv`、数据和作业输出。环境按 [python-env](../miyabi-pbs-shell-template/references/python-env.md) 在目标系统的登录节点由锁文件建立；锁文件变化时新建环境，不原地升级排队作业正在用的环境。

## 对应关系

- **只有一个名字。** 取 `git rev-parse --show-toplevel` 的 basename，主工作树也一样。创建本地工作树时由使用者保证名字在项目内唯一；同名会指向同一个远端目录。不设别名、不保存映射。`--name` 仅用于 `--remove` 清理已没有本地工作树的目录。
- **远端引用。** `ref=refs/miyabi/worktrees/<名字>` 是推送目标，不代表已经检出。名字须完整匹配 `[A-Za-z0-9][A-Za-z0-9._-]{0,99}`，且 `git check-ref-format "$ref"` 通过，否则返回 `invalid_name`。删除时也做相同校验。

## CLI

在本地工作树内任意目录执行：

```bash
P=/work/GROUP/USER/demo
miyabi-sync --project-dir "$P"                 # 同步当前工作树
miyabi-sync --project-dir "$P" --list          # 列出远端工作树
miyabi-sync --project-dir "$P" --remove        # 删除当前工作树对应的远端工作树
miyabi-sync --project-dir "$P" --remove --name exp-a  # 清理遗留工作树
```

stdout 只输出一个 JSON 对象；失败时为 `{"ok": false, "error": {"code": …, "message": …}}`，非零退出；说明写到 stderr。同步成功时例如：

```json
{
  "ok": true,
  "host": "miyabi-g",
  "name": "exp-a",
  "commit": "0123456789abcdef0123456789abcdef01234567",
  "previous": "89abcdef0123456789abcdef0123456789abcdef",
  "changed": true,
  "worktree": "/work/GROUP/USER/demo-worktrees/exp-a",
  "dirty": false,
  "untracked": {"count": 0, "paths": []},
  "on_remote_branch": false
}
```

`previous` 是同步前远端工作树的 commit（新建时为 null）；`dirty` 只在 `--allow-dirty` 时可能为 true；`on_remote_branch` 表示该 commit 能否从本地已知的远端跟踪分支（如 GitHub 的 `origin/*`）到达。

`untracked` 列出远端额外文件（包括被忽略的文件），即使本次没有变化也返回。同步保留它们；Agent 投递前须检查，排除会影响导入、配置或执行的文件。

### 远端路径与归属

`P` 为已核对的项目物理绝对路径（`pwd -P`），`R=$P/repo.git`，`W=${P}-worktrees/<名字>`。所有 Git 命令使用绝对路径，避免 `git -C` 把相对路径解释到裸仓库内部。`P` 不存在返回 `project_missing`。

- 只有同步能初始化 `R`：在同级临时目录 `git init --bare`，写入仓库本地配置 `miyabi.workspace=true` 后改名发布，不覆盖已有目标。不同工作树并发首次同步时，未抢先发布的一方校验并复用已发布的仓库。
- 只接受带此标记的专用裸仓库。已有 `W` 必须是 `R` 登记在该绝对路径的 detached 工作树，顶层为 `W`，`--git-common-dir` 指向 `R`。`R`、`${P}-worktrees`、`W` 不允许是符号链接（包括断链）。归属不明返回 `target_conflict`，不接管、不覆盖、不删除，`--force` 也不例外。

### 同步

1. **本地确定版本。** 取当前工作树的 HEAD 作为完整 commit，没有提交时返回 `no_commit`。只同步 HEAD，不接受其他 revision。工作树或暂存区有修改、或有未被忽略的未跟踪文件时，返回 `dirty_worktree` 并列出路径：远端只能镜像提交过的内容，否则 agent 会以为刚做的修改已在远端。`--allow-dirty` 放行，远端仍只有 HEAD。同步前建本地引用 `refs/miyabi/synced/<commit>`，使运行记录里的 commit 在 squash 合并、rebase、删除分支后仍能找到。
2. **检查远端（SSH 会话 1）。** 按上节核对归属，分别读取远端引用和 `W` 的 HEAD。`W` 不存在则稍后新建；存在但暂存区或已跟踪文件有修改则返回 `remote_dirty` 和路径。引用和 HEAD 都已是目标 commit 时直接返回。
3. **推送（SSH 会话 2）。** `git push --force <host>:<P>/repo.git <commit>:refs/miyabi/worktrees/<名字>`，远端引用已是该 commit 时跳过。`--force`：本地可能 amend 或 rebase，这个引用只属于这一个工作树。Git 负责对象传输和单个引用的原子更新，不再打包快照。断线时引用可能已经更新，重试以远端实际状态为准。ssh 用 `GIT_SSH_COMMAND="ssh -o BatchMode=yes"`。仓库自己的 pre-push hook 照常执行，不绕过。
4. **检出（SSH 会话 3）。** 再查归属、已跟踪文件和暂存区，确认远端引用仍是目标 commit。
   - `W` 不存在：若该路径有已失效、未锁定的 detached 登记，先用 `git -C "$R" worktree remove "$W"` 仅清理这一条；然后 `git -C "$R" worktree add --detach "$W" "$commit"`。不做全局 `prune`。
   - `W` 存在：`git -C "$W" checkout --detach --no-overwrite-ignore "$commit"`。未跟踪文件挡住检出时返回 `checkout_failed` 和 Git 的说明；必须显式保护被忽略的文件，默认 checkout 会覆盖它们。
   - 返回成功前核对远端引用、HEAD 都等于目标 commit，且暂存区和已跟踪文件干净。发现引用或 HEAD 被并发改动时返回 `concurrent_update`，不自动回滚。
5. **远端执行。** 远端逻辑是一段标准库 Python，作为 `python3 -I -B -c` 的参数随 ssh 发送，由登录节点的 `/usr/bin/python3`（3.9，`--remote-python` 可改）执行，调用登录节点的 git（RHEL 9.8 自带 2.47.3）。计算节点不需要 git。
6. **SSH 会话。** 不计重试，一次同步最多三个会话，都经已打开的主连接。一个主连接同时最多承载 10 个会话；`git push` 或辅助程序遇到 `Session open refused` 时重试两次，仍失败返回 `ssh_sessions_full`。

### 列出

`--list` 只读，`worktrees` 数组取远端引用与 R 登记的同级及旧版工作树名字的并集，不扫描其他仓库的工作树。每项返回 `name`、`worktree`、`local`（本地 Git 是否有同名工作树）、`head`（实际检出的 commit）、`ref`（推送到的 commit）和 `state`。缺失的 commit 为 null。状态只描述版本关系，不表示可安全删除或投递：

| `state` | 含义 |
| --- | --- |
| `ready` | HEAD 和引用都存在且相同 |
| `out_of_sync` | 两者存在但不同 |
| `missing` | 有引用或登记但工作树目录不存在 |
| `legacy` | 仍登记在 `P/worktrees/<名字>`，同名同步及删除返回 `legacy_worktree`；相关作业全部结束后用 `git worktree move` 迁移，不自动移动 |
| `unregistered` | 工作树存在，但没有对应的推送引用 |

### 删除

`--remove` 默认取当前工作树名，也可指定 `--name`。先核对归属，再 `git -C "$R" worktree remove "$W"`，成功后才删除对应引用。只处理指定名字，不做全局 `prune`。

- 已跟踪文件有修改，或有未跟踪文件、被忽略的文件时，返回 `remote_dirty` 并列出路径；`--force` 才删除。被忽略的文件也算：`git worktree remove` 会把它们静默删掉，而作业误写进工作树的输出常在被忽略的目录里。
- 远端工作树不存在时仅清理该路径的失效登记和对应引用（如有），返回 `removed: false`。不创建裸仓库。
- 不检查作业：仍以它为 `workdir` 的排队作业会失败。
- 不动本地工作树和本地引用。

在 Miyabi-G（Git 2.47.3）已核对：`-C` 会改变 `worktree add` 相对路径的基准；`--no-overwrite-ignore` 会拒绝覆盖被忽略的文件；目录被手工删除后可用绝对路径 `worktree remove` 单独清理登记。

## 投递：复用 miyabi-mcp

运行目录的规则不变。Agent 选一个项目内唯一的 run 名，如 `r-001`，在远端 `mkdir $P/runs/r-001`（不加 `-p`，已存在即报错），写入参数文件和 `run.json`（run、worktree、commit、环境、request_key、创建时间），对这两个文件 `chmod a-w`；运行目录本身保持可写，供作业写产物。一个 run 只投递一次；作业运行后需要重跑时新建 run，并加 `labels.rerun_of`。

令 `W` 为同步结果的 `worktree`。`job_submit` 的参数：

| 参数 | 值 |
| --- | --- |
| `script` | `$W/pbs/job.sh` |
| `workdir` | `$W` |
| `env.RUN_DIR` | `$P/runs/<run>` |
| `env.EXPECTED_CODE_COMMIT` | 同步结果的完整 `commit`，与 `run.json` 和 `labels.code_commit` 相同 |
| `output` | `$RUN_DIR/pbs.log` |
| `labels.code_commit` | 同步结果的 `commit` |
| `labels.env` | 环境名和锁文件摘要 |
| `request_key`、`client_ref` | run 名 |
| `notify` | 预计超过几分钟的作业必填 |

miyabi-mcp 投递的是提交时保存的 PBS 脚本副本，脚本引用的代码却在运行时才读取。若排队期间从 A 同步到 B，就会用 A 的脚本和环境启动 B 的代码，不能把结果归给 B。因此脚本必须在运行任何项目代码前核对版本。

PBS 从 `$HOME` 启动。脚本切到 `W`，从 `.git` 指向的管理目录读取 detached HEAD，不要求计算节点安装 Git。只从运行目录读参数、向运行目录写产物（Python 用 `-B`，缓存指到 `/work` 或作业本地目录）。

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

工作树或 HEAD 不可读时直接失败；版本不符时保留 `job.env`，退出 78，不运行训练。确认原因后按新 run 重投。启动检查只能发现当时的 HEAD 不符，不能排除与检出重叠、运行中途同步或额外文件的影响。

dry run、`plan_digest`、超时后用原 `request_key` 重试、项目服务模式下的 receiver 规则见 SKILL。

### `code.mutable` 保持 warn

干净的工作树仍然可写。miyabi-mcp 不新增 Git 检查，不改判定逻辑，只调整提示：使用只读快照，或确保作业结束前不更新工作树。SKILL 说明此工作流预期收到该警告；Agent 须确认能遵守上述约束后再投递。

## 结果与记录

用 `job_get` 看状态、退出码和日志尾；几分钟内的作业用 `job_wait`，更长的等通知。正常退出不等于有结果，核对运行目录里的输出。研究笔记保留问题、`P`、run、工作树名、预期 commit、job ID、环境、证据路径和解释。用 `job.env` 核对启动时的 HEAD 与 `run.json` 一致；若版本不符、缺少核对记录或已知运行中发生过同步，不将结果归给某个 commit。

合并方式影响记录：squash 或 rebase 合并后，作业跑过的 commit 不在主线历史里。本地的 `refs/miyabi/synced/<commit>` 保留它们；远端 GitHub 只在分支被推送过时才有。不再需要时可删除这些引用：

```bash
git for-each-ref --format='delete %(refname)' refs/miyabi/synced/ | git update-ref --stdin
```

## 错误码

| 代码 | 含义 | 处理 |
| --- | --- | --- |
| `dirty_worktree` | 本地有未提交的修改（附 `paths`） | 提交；`--allow-dirty` 只同步 HEAD |
| `no_commit`、`not_a_repository`、`invalid_name` | 本地状态或参数不对 | 按说明修正 |
| `project_missing` | `P` 不存在 | 建立或改正路径 |
| `target_conflict` | `repo.git` 或 `${P}-worktrees/<名字>` 处有不是本工具建立的东西 | 查看后问用户；不删除、不覆盖 |
| `remote_dirty` | 远端工作树有修改（删除时也包括未跟踪、被忽略的文件） | 查看；需要的修改带回本地，其余经用户同意后丢弃或用 `--force` |
| `checkout_failed` | 检出受阻（包括会覆盖被忽略的文件），或 Git 锁被占用 | 核对 Git 提示，保留有用文件后重试 |
| `concurrent_update` | 操作期间检测到引用或 HEAD 被其他操作改动 | 停止同名并发操作，核对 `--list` 后再同步 |
| `push_failed` | `git push` 失败（附 git 的输出） | 看说明；网络问题重试 |
| `ssh_failed`、`ssh_timeout` | 连接失败或超时，远端操作可能仍在进行 | 确认上次操作结束后重试 |
| `ssh_sessions_full` | 主连接的 10 个会话已占满 | 关闭不再需要的 MCP 客户端后重试 |
| `remote_git_failed`、`remote_io` | 远端 git 或文件操作失败 | 看说明 |

同步可重试，不保证自动恢复。推送成功但尚未检出时，重跑会重新检查实际 HEAD，跳过已有的推送。检出不是文件系统事务；中断或空间不足可能留下脏文件或不完整目录，按上述检查拒绝覆盖，交由使用者检查。

## 限制

- 只同步 Git 跟踪的内容。submodule 不会在远端工作树中初始化；Git LFS 的 pre-push hook 会尝试向 Miyabi 上传 LFS 对象而失败；两者都不支持。
- 首次推送传输完整历史，历史中有大文件时会很慢；之后只传新增对象。
- 数据和计算环境不随代码同步，版本另记。
- 登录节点只做轻量的 git 操作；测试、构建和项目代码遵循 [miyabi-basic](../miyabi-basic/SKILL.md)。

## 验收场景

- 两个不同名字的工作树可并发首次同步，共用 `P/repo.git`，分别检出到 `${P}-worktrees/<名字>`，不在裸仓库内部。无变化时不推送；amend、rebase 后再同步，引用、HEAD 和已跟踪文件均正确。
- 同步不接受 `--name`；`exp.` 等非法名字返回 `invalid_name`。本地有未提交修改时拒绝，`--allow-dirty` 时结果标 `dirty: true`。
- 远端暂存或已跟踪文件有修改时拒绝同步。未跟踪和被忽略的文件保留并在 JSON 中列出，挡住检出时返回 `checkout_failed`，原文件不变。
- 外来裸仓库、普通目录、别的仓库的工作树、符号链接均返回 `target_conflict`，即使 `--remove --force` 也不动它们。
- 推送后断线，`--list` 区分 `missing`、`out_of_sync`；重试可恢复到 `ready`。另测缺引用的 `unregistered` 和 `local: false`。检出前引用被改动，返回 `concurrent_update`。
- 手工删除远端工作树后可重建，不清理其他登记。`--remove` 遇额外文件拒绝，确认归属后 `--force` 可删除；列表不再显示，本地不受影响。
- 会话被拒时按约定重试，仍失败返回 `ssh_sessions_full`。
- Miyabi-G 上：dry run 的 `code.mutable` 为 warn；正常作业的预期和启动 commit 一致，产物正确。另测投递后、启动前切换版本，保留两个 commit，退出 78，不执行训练。作业结束后走通合并、推送、`--remove`、`git worktree remove`。

## 验证记录

2026-12-15：离线使用真实 Git 和模拟 SSH 验证同步、故障恢复与删除。Miyabi-G 临时目录验证首次同步、无变化重试、amend、额外文件保护、`out_of_sync` 和删除。用已部署的 miyabi-mcp 对 demo 执行 dry run，`code.mutable` 为 warn；新提示文案由本地测试覆盖。demo 在工作站使用 detached 工作树验证正常运行与切换版本后退出 78。实际 PBS 投递与队列中的版本切换尚未验收。
