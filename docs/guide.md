# Main2Main Flow — 使用指南

## 背景与目标

vllm-ascend 是 vLLM 的昇腾（Ascend NPU）硬件适配插件，其代码以 vLLM 的某个特定 commit 为基础，通过继承和覆写 vLLM 内部接口来实现昇腾硬件支持。随着 vLLM 上游 main 分支持续演进，接口签名、内部类结构、配置项等会不断变化，vllm-ascend 必须跟随这些变化做出相应适配，否则就会出现运行时错误甚至编译失败。

这个同步过程被称为 **main2main 升级**。每次升级本质上是：

1. 找出 vLLM 从"当前已同步版本"到"目标版本"之间新增的所有 commit
2. 分析这些 commit 改动了哪些接口或内部实现
3. 在 vllm-ascend 中做出对应修改，确保适配层与新版 vLLM 保持兼容
4. 跑 e2e CI 验证修改是否正确
5. 通过后提交 PR

过去这个过程完全靠人工完成，耗时且容易遗漏。**Main2Main Flow** 将其自动化：它由确定性脚本（commit 检测、步骤规划、版本引用更新、CI 校验）与 AI Agent（通过 `opencode` 驱动的单 agent 工作流）协同驱动，全流程无需人工介入即可完成一次 vLLM 版本升级。

整个系统还有一条**经验反馈闭环**：Flow 与 [vllm-report](https://github.com/vllm-ascend/vllm-report) 知识库协作——运行时 clone 该仓库并通过 MCP 动态查询历史适配经验（guides / lessons / impact analysis），每次运行的失败教训又会沉淀回 vllm-report 的 lessons，形成"经验复用 → 新教训 → 再复用"的循环。此外 vllm-report 的 `daily_refresh.sh` 会持续追踪 main2main PR 的 CI 结果（`track_pr_ci`），把 CI 失败摘要转成可供 adapter 查询的 lesson。

---

## 快速开始

### 前置条件

- Python 3.10–3.13
- 已安装 [opencode](https://opencode.ai) CLI 工具
- 本地已有 vllm 和 vllm-ascend 的 git 仓库，或可以访问 GitHub 进行 clone
- 如需运行 e2e 测试：目标机器上有昇腾 NPU 设备，并配置好 Docker 容器环境
- 如需自动推 PR：已安装并登录 `gh`（GitHub CLI）

### 安装

```bash
# 进入项目目录
cd main2main_flow

# 安装项目依赖
pip install -e .
```

安装完成后，`kickoff` 命令会被注册为可执行入口。

### 运行方式

**方式一：直接指定本地仓库路径**

```bash
kickoff \
  --vllm-path /path/to/vllm \
  --vllm-ascend-path /path/to/vllm-ascend
```

这是最常见的用法。两个仓库必须是已经 clone 好的本地 git 仓库，vllm 仓库的 HEAD 即为目标版本。

**方式二：指定升级目标 commit**

```bash
kickoff \
  --vllm-path /path/to/vllm \
  --vllm-ascend-path /path/to/vllm-ascend \
  --target-commit a1b2c3d4e5f6...  # 40 位 SHA
```

不传 `--target-commit` 时，默认跑到 vllm 仓库当前 HEAD。如果你希望只同步到某个中间版本而不是最新 HEAD，可以手动指定。

**方式三：传 GitHub URL（自动 clone）**

```bash
kickoff \
  --vllm-path https://github.com/vllm-project/vllm.git \
  --vllm-ascend-path https://github.com/vllm-project/vllm-ascend.git
```

如果本地没有仓库，可以直接传 GitHub URL。Flow 会在启动时自动 clone 到 `workspace/repos/` 目录下，后续操作均在 clone 出来的副本中进行，不影响任何已有目录。

**方式四：使用环境变量（适合 CI 脚本）**

```bash
export VLLM_PATH=/path/to/vllm
export VLLM_ASCEND_PATH=/path/to/vllm-ascend
export PUSH_TO_GITHUB=true
export GITHUB_REPO=vllm-project/vllm-ascend

kickoff
```

所有 CLI 参数都有对应的环境变量，适合在 CI/CD 流水线中使用。

### 跳过特定阶段

```bash
# 跳过 e2e 测试（仅验证 AI 适配结果）
SKIP_E2E_TEST=true kickoff \
  --vllm-path /path/to/vllm \
  --vllm-ascend-path /path/to/vllm-ascend

# 跳过 AI 分析（仅做确定性操作：commit 检测、步骤规划、引用更新）
SKIP_AI_ANALYSIS=true kickoff \
  --vllm-path /path/to/vllm \
  --vllm-ascend-path /path/to/vllm-ascend
```

跳过 e2e 测试时，所有步骤在 AI 适配和 pre-CI 校验通过后即视为完成，不会真正执行 NPU 测试。跳过 AI 分析时，只执行确定性操作（commit checkout、引用替换），不运行 opencode agent。

### 环境变量完整说明

| 变量 | 说明 | 默认值 |
|---|---|---|
| `VLLM_PATH` | vllm 本地路径或 GitHub URL。CLI `--vllm-path` 优先级更高 | `workspace/repos/vllm` |
| `VLLM_ASCEND_PATH` | vllm-ascend 本地路径或 GitHub URL。CLI `--vllm-ascend-path` 优先级更高 | `workspace/repos/vllm-ascend` |
| `VLLM_TARGET_COMMIT` | 目标 vllm commit SHA（40 位）。不设置则以 vllm HEAD 为目标 | vllm HEAD |
| `SKIP_E2E_TEST` | 设为 `true` 跳过所有 e2e NPU 测试，所有步骤直接视为通过 | `false` |
| `SKIP_AI_ANALYSIS` | 设为 `true` 跳过 AI 分析阶段，只做引用更新等确定性操作 | `false` |
| `PUSH_TO_GITHUB` | 设为 `true` 在全部步骤成功后自动创建 PR | `false` |
| `GITHUB_REPO` | PR 目标仓库，格式 `owner/name`（如 `vllm-project/vllm-ascend`） | — |
| `HEAD_FORK` | 推送目标 fork 仓库（默认 `vllm-ascend-ci/vllm-ascend`） | — |
| `GH_TOKEN` | GitHub PAT（CI 推送与 PR 创建必需） | — |
| `PR_LABELS` | PR 标签，逗号分隔（默认 `main2main`） | `main2main` |
| `PR_DRAFT` | 是否创建 draft PR（默认 `false`，正常创建 open PR；设 `true` 可切回 draft） | `false` |
| `MAIN2MAIN_MODEL` | opencode 模型。按角色覆盖：`MAIN2MAIN_MODEL_ADAPT`、`MAIN2MAIN_MODEL_FIX`、`MAIN2MAIN_MODEL_REVIEW` | `deepseek/deepseek-flash` |
| `MAIN2MAIN_REASONING_EFFORT` | 启动时查询各模型支持的推理档位，默认选可识别的最高档。可设为 `default` 保留模型默认值，或指定 `low` 等档位。模型名中显式指定的 `#variant` 优先。查询失败或无匹配档位时沿用模型默认值。 | `max` |
| `MAIN2MAIN_TIMEOUT_MIN` | opencode 总超时分钟（默认 30） | `30` |
| `MAIN2MAIN_STALE_SEC` | opencode 输出静默超时秒（默认 300） | `300` |
| `MAIN2MAIN_WORKSPACE` | workspace 根目录（默认 `<repo>/workspace`） | `<repo>/workspace` |
| `MAIN2MAIN_TEST_CASES` | 空格分隔的测试用例列表 | — |
| `MAIN2MAIN_LINE_BUDGET` / `MAIN2MAIN_COMMIT_BUDGET` | step 拆分阈值：effective 行数 / 每步 commit 数 | `2000` / `35` |
| `MAIN2MAIN_TEST_TIMEOUT` | e2e 每 suite 耗时超时兜底（秒），超时 kill 归为 env flake | `1800` |
| `MAIN2MAIN_PAIR_ALIGNED_DEVICES` | 设为 `1` 开启 a3 双 die 配对调度（suite 按偶数槽位对齐） | `0` |
| `MAIN2MAIN_HANG_QUIET_S` | e2e 无输出早杀秒数，防止挂死 suite 拖垮整轮 | — |
| `MAIN2MAIN_UT_VENV` | 持久 CPU-UT venv 目录（跨 attempt/step 复用） | `workspace/ut_venv` |
| `MAIN2MAIN_KEEP_BRANCH` | 设为 `true` 时跳过 vllm-ascend setup 的 `git reset --hard origin/main`，复用既有分支做增量 | `false` |
| `MAIN2MAIN_KEEP_BRANCHES` | push 后保留的旧 `main2main_auto_*` 分支数 | `3` |
| `MAIN2MAIN_RUN_TESTS_REMOTE` | 在远程主机上执行 e2e（`user@host` 或 `env`） | — |
| `MAIN2MAIN_REMOTE_HOST`、`MAIN2MAIN_REMOTE_CONTAINER` | SSH 主机和容器名，远程 e2e 用 | — |
| `MAIN2MAIN_UT_GATE` | 设为 `0` 跳过质量门禁中的 UT 检查（仅 format + mypy） | `1` |
| `MAIN2MAIN_GATE_FAILURE_PR` | 设为 `0` 时，static/UT 门禁失败不创建 draft PR（改为仅推送备份分支） | `1` |
| `MAIN2MAIN_GATE_FAILURE_BACKUP` | 设为 `0` 时，门禁失败不推送 `main2main_auto_*` 备份分支 | `1` |
| `MAIN2MAIN_PRE_CI_STATICS` | 设为 `1` 恢复每步 pre-CI 的 mypy + CPU-UT（默认 `0`：推迟到最终质量门禁，pre-CI 记为 `skipped`/`deferred`） | `0` |
| `MAIN2MAIN_GATE_CONFIRM_FULL` | 设为 `0` 跳过"减量修复轮转绿后必须全量确认"的全量轮（跳过即接受未重跑项未验证） | `1` |
| `MAIN2MAIN_PARALLEL_BASELINE` | 首次规划时先切到基线提交，再并行执行接口扫描和 CPU UT 基线采集。设为 `0` 恢复串行 | `1` |
| `MAIN2MAIN_SESSION_TOKEN_LIMIT` | OpenCode 最近一次完成的步骤超过该 token 数时，下次独立调用新建会话。设为 `0` 关闭主动切换 | `750000` |
| `MAIN2MAIN_REUSE_QA` | 同一步重试时，只有各仓库版本、差异、评审输入和已通过的 review.json 都没变化，才复用上次 QA 结果。仍执行接口风险检查 | `1` |
| `MAIN2MAIN_REUSE_DEFERRED_E2E` | 后续步骤首轮可省去已登记到最终门禁且证据未变的本地失败套件。设为 `0` 逐步执行 | `1` |
| `MAIN2MAIN_RELEASE_GATE` | 设为 `0` 跳过所有 release-lane 校验（pre-CI/gate 不使用 release worktree；worktree 本身仍会构建） | `1` |
| `MAIN2MAIN_BASELINE_MAIN_AHEAD` | 设为 `0` 时，当 vllm-ascend main 的 vLLM pin 领先或等于 `main2main_baseline` 的 pin 也仍 replay baseline（默认 `1`：直接 reset 到 upstream main、从 main 的 pin 开始升级，`mode=main_ahead`，pin 相等也算领先；祖先判断在 vLLM 仓库里做，无法判定时回退 replay 并记录原因） | `1` |
| `MAIN2MAIN_BASELINE_PR_STATE` | 设为 `0` 关闭「baseline 顶端提交所属 PR 已合入 → 直接 reset 到 upstream main」这一判据（默认 `1`：`gh api repos/<repo>/commits/<sha>/pulls` 查 merged/closed/open，`merged` 记 `mode=pr_merged` 并跳过 replay；任何 API 失败降级为 `unknown`，绝不让 rebase 因 GitHub 不可达而失败） | `1` |
| `MAIN2MAIN_BASELINE_CLOSED_PR_RESET` | 设为 `1` 时，baseline 顶端提交所属 PR 被 closed（未合入）也 reset 到 upstream main；默认只告警并照常 replay | `0` |
| `MAIN2MAIN_BASELINE_SQUASH` | 设为 `0` 关闭 replay 前的提交收敛：baseline 上若有同一文件被多个提交反复修改（review feedback / CI fix 轮次），先合成一笔再 replay，保证每个文件只解一次冲突（默认 `1`） | `1` |
| `MAIN2MAIN_RELEASE_UT_BASELINE` | 设为 `0` 关闭 `release_ut_baseline.json` allowlist——release-lane UT 失败将阻塞 push | `1` |
| `MAIN2MAIN_RELEASE_TEST_CASES` | 空白分隔的 e2e node 列表，覆盖 gate 的 release-tag smoke 测试集（默认取 `test_policy.json` 的 `release_smoke` 键；设为空则整体禁用 smoke） | policy |
| `MAIN2MAIN_EXTENDED_E2E` | 设为 `0` 把 gate 主 e2e 退回旧版 23 例回归集（默认 `1` 跑 32 例扩展集 + own-diff 分诊，见 Step 3c+） | `1` |
| `MAIN2MAIN_EXTENDED_MODE` | `fixed`（默认）跑 `test_policy.json` `extended_e2e` 固定集（32 例、失败面配权、无 310p，~19min；14 卡滚动编排模拟 1117s，上限 1800s）；`full` 解析 label 全集减去各类扣除（数小时） | `fixed` |
| `MAIN2MAIN_EXTENDED_FIX_ROUNDS` | gate 主 e2e own-diff 失败后的 adapter-fix 轮数（每轮只重跑失败 suite） | `3` |
| `MAIN2MAIN_EXTENDED_MAX_MIN` | gate 主 e2e 墙钟兜底（分钟），`0` 关闭 | `360` |
| `MAIN2MAIN_EXTENDED_TEST_CASES` | 空白分隔的 gate 主 e2e 用例列表，整体替代两种来源（漂移护栏仍生效） | — |
| `MAIN2MAIN_EXTENDED_INCLUDE_SKIPPED` | 设为 `1` 在 `full` 模式保留上游 `skip_tests` 文件（`fixed` 模式无效果） | `0` |
| `MAIN2MAIN_MYPY_VENV` | 持久 mypy lint venv 目录（numpy spec 与 triton-ascend 约束不一致时自动重建；任何失败回退系统 mypy） | `workspace/mypy_venv` |
| `MAIN2MAIN_PR_WATCH` | 设为 `0` 关闭 push 后的 PR CI 闭环监控（见 Step 5.5） | `1` |
| `MAIN2MAIN_PR_WATCH_TIMEOUT_MIN` | 监控总预算（分钟），超时后停止并评论 | `360` |
| `MAIN2MAIN_PR_WATCH_ROUND_TIMEOUT_MIN` | 单轮 CI（同一 head sha）轮询超时（分钟） | `200` |
| `MAIN2MAIN_PR_WATCH_FIX_ROUNDS` | rebase/adapter 修复轮预算 | `2` |
| `MAIN2MAIN_PR_WATCH_RERUNS` | infra 失败自动重跑预算 | `2` |
| `MAIN2MAIN_PR_WATCH_POLL_SEC` | check-run 轮询间隔（秒） | `300` |
| `MAIN2MAIN_PR_WATCH_BASELINE` | 设为 `0` 跳过修复后的 `main2main_baseline` 回写 | `1` |
| `MAIN2MAIN_PR_WATCH_COMMENT` | 设为 `0` 关闭 exhausted/timeout/inherited 时的 PR 评论 | `1` |
| `SKIP_TRACK_PR_CI` | 跳过 vllm-report `daily_refresh.sh` 的 step 10（PR CI 追踪，见下文生态闭环） | `false` |

---

## 工作流总览

整个 Flow 由 `Main2MainFlow` 类（`main2main_flow/flow.py`）驱动，节点顺序为：

`initialize` → `analyze_commit_and_plan_step` → `process_steps`（循环 `_ai_analysis` + `_run_e2e_test`；pre-CI + critic 循环最多 5 次 attempt，e2e 失败最多重试 3 轮）→ `_final_quality_gate`（只要完成 ≥1 步就执行，包括中途失败的 run；先回 `last_verified_commit` 再校验）→ `generate_final_post` → `persist_lessons` → `push_to_github` → `_monitor_pr_ci`（PR CI 闭环监控，见 Step 5.5）

流程通过字符串信号传递控制权：`HasCommit`、`HasNoCommit`、`UpgradeCompleted`、`UpgradeFailed`，定义在 `scripts/utils/utils.py`。注意提前退出的分支：

- `HasNoCommit`：上游没有需要适配的新 commit，直接结束，不创建 PR
- **0 步完成**：`process_steps` 后若没有任何 step 通过 e2e（`current_step == 0`），不创建 PR（避免提交一个"失败描述 + 损坏 diff"的 PR），只生成 manual review issue
- **质量门禁失败**：gate 的静态 fix（5 轮，含 release smoke 的 own-diff 修复）或回归 e2e（4 次）预算耗尽仍不过时，同样不 push，改由 workflow 创建 manual review issue

![Flow 结构图](images/workflow.png)

---

## 各步骤详解

滚动调度会读取 vllm-ascend 的 `.github/workflows/scripts/` 和 `configs/` 中的耗时表，优先采用新版 `configs/estimated_times.yaml` 的同名记录。需要占满卡池的套件优先，其次是预计至少 900 秒的长套件，其余套件按卡数和预估时长降序调度。指定 `preserve_order` 时保留调用方顺序。

依赖固定物理卡号的套件在运行时独占预留卡位。最后一个这样的套件退出后，调度器将预留卡位归还给普通套件。

已延期的失败仅在 pytest 节点选择器完全一致、原始日志和摘要可读、测试文件及堆栈源码指纹均未变化时才允许复用。结果写入 `step_e2e_reused`。修复重试、修复后的全量确认和最终门禁都会照常执行。最终门禁仍须提供对应结果。

### Step 0 — baseline rebase（`Create working branch` 前置步）

每日运行先把 fork 的 `main2main_baseline` 重放到当天 upstream main（`scripts/utils/baseline_rebase.py`），再从这个分支开始适配。replay 前按固定顺序做三个判定，每条都在日志里写明结论：

1. **baseline 顶端提交的 PR 是否已合入**（`_pr_state_for_commit`）：`gh api repos/<repo>/commits/<sha>/pulls` 返回 `merged` 时，main 已持有同一内容的 squash 提交，但 git 看不到祖先关系，逐笔重放会把 PR 里 review-feedback 改过的同一批文件再冲突一遍。此时直接 reset 到 upstream main（`mode=pr_merged`），不 replay、不烧 adapter 轮次。`closed` 只告警（`MAIN2MAIN_BASELINE_CLOSED_PR_RESET=1` 才 reset），`open`/API 失败继续走 replay。run 52343353979（12/28）就是反例：5 个提交里 4 个反复改同一批 GDN 文件，3 轮预算在第 4 个提交前耗尽，作业在 `Create working branch` 退出，flow 一步没跑、0 PR。
2. **vLLM pin 比对**（`_pins_at_or_ahead`）：main 的 pin 领先或等于 baseline 的 pin 时直接 reset 到 main（`mode=main_ahead`，pin 相等也算领先）。前置步不传 `vllm_path`，所以函数会自动探测 `<workspace>/vllm-upstream`；`pr_maintenance` 传 `workspace_dir`（PR 树不能 reset），因此被排除在自动探测之外。
3. **提交收敛**（`_squash_for_single_replay`）：baseline 上若有同一文件被多个提交反复修改（review feedback / CI fix 轮次），先把 `upstream..head` 合成一笔再 replay，保证每个文件只解一次冲突；提交之间文件不相交时不收敛（本来就一文件一轮）。

`RebaseResult` 新增 `pr_state`/`pr_detail`/`vllm_path`/`squashed_commits` 四个字段（写进 `prestep-result.json`），并固定打印一行 `[baseline-rebase] summary: mode=… ok=… fresh=… rounds=… pr_state=… pin_compare=yes/no squashed=N`，以后「为什么 4 分钟就失败」看这一行即可。

### Step 1 — `initialize`

初始化阶段清理工作区并规范化路径。每次运行都会彻底删除并重建 `workspace/` 目录，确保本次运行的所有产物与上次运行完全隔离。

路径规范化逻辑：优先使用 CLI 参数，其次读取对应环境变量，最后使用默认值（`workspace/repos/<name>`）。如果最终得到的路径是一个 GitHub URL（以 `https://` 或 `git@` 开头），则自动执行 `git clone`。

`initialize` 还会：

- 保存 `original_vllm_ref` / `original_ascend_ref`（用作 PR squash 基线；squash 基线优先取 `refs/remotes/upstream/main` 指向的 SHA，即 workflow 中 rebase 到的上游 commit，避免把历次 run 的 sync commit 累积进 PR）
- 修复 `.github/workflows/scripts/gitleaks.sh` 的可执行权限（git 不追踪 +x，checkout 后需要 `chmod 755`，否则 format.sh 会误报失败）
- **clone vllm-report 知识库**（浅克隆到 `workspace/repos/vllm-report`），并安装其 MCP server 依赖（`mcp>=2.0.0`、`anyio>=4.0.0`）
- **配置并验证 opencode MCP**：把 vllm-report 的 MCP server 写入 opencode 配置（项目根 `opencode.json` + 全局 `~/.config/opencode/opencode.jsonc`，以 `python -m src.mcp_server_app` 启动），并在 init 时做 8s 启动探测，失败只告警不阻断

**输出 state 字段**：`vllm_path`、`vllm_ascend_path`、`target_commit`、`original_vllm_ref`、`original_ascend_ref`、`vllm_report_path`。

---

### Step 2 — `analyze_commit_and_plan_step`

回答两个问题：需要同步多少内容、怎么分批同步。

#### 子步骤 2.1 — 检测 commit 范围（`detect_commits.py`）

vllm-ascend 用 `.github/vllm-main-verified.commit`（fallback 到 `docs/source/conf.py` 的 `myst_substitutions.main_vllm_commit`）记录当前已适配并验证过的 vllm commit SHA（base commit）。`compat_tag` 同时给出对应的 vllm release tag（如 `v0.27.1`），用于 `vllm_version_is()` 版本 guard 的正确性校验。

检测逻辑：读取 verified commit 作为 base，读取 vllm 仓库 HEAD（或 `target_commit`）作为 target。若两者相同，返回 `HasNoCommit`，流程结束；否则返回 `HasCommit`，继续规划。

检测结果写入 `workspace/detect.json`。

#### 子步骤 2.2 — 规划适配步骤（`plan_steps.py`）

将 base 到 target 之间所有修改了 `vllm/` 目录的 commit 拆分为若干"步骤"（step）。拆分目的是控制每一步的改动量，避免单次适配涉及过多文件变化导致 AI 分析不准或 CI 定位困难。

**分组算法**（以 UTC 日历天为硬边界）：

1. `git log --reverse base..target` 按时间正序列出所有 commit，取 committer epoch 换算成 **UTC 日历天**（不用 author date——rebase/merge 后顺序会乱，按天分桶会把积压拆碎）
2. 对每个 commit，使用 `git diff-tree --numstat` 仅统计 `vllm/` 目录下的增删行数
3. **impact 分析路由**：若 vllm-report 数据可用，通过 MCP `get_commit_impact_batch` 批量查询每个 commit 是否影响 vllm-ascend（`ascend_affected`）。不影响 ascend 的 commit 记 0 行（`_effective_lines`），仅并入步骤推进 verified.commit，adapter 会把它判为 no-op。未修改 `vllm/` 的 commit（docs、tests、CI 脚本）同样保留在计划里——effective lines 为 0，但仍计入当天的 commit 数
4. 把连续的 commit 按日历天分桶（每天一个桶）
5. 每个桶（天）单独决策：
   - 当天累计 effective lines ≤ `MAIN2MAIN_LINE_BUDGET`（默认 2000）**且** commit 数 ≤ `MAIN2MAIN_COMMIT_BUDGET`（默认 35）→ **整天作为 1 步**
   - 否则按 effective lines **均分**成 `MAIN2MAIN_MAX_STEPS_PER_DAY`（默认 2）步——这是硬上限，一天永远不拆出超过 2 步（代价是失败二分变粗，收益是每天最多 2 轮 e2e+UT 验证；更细的线性累加会让 5 天积压碎成 24 步来回弹跳）
   - 当天只有 1 个 commit，或当天 effective lines 为 0（全是 no-op）→ 直接 1 步

> 注意：不是"每 2000 行线性累加"。`LINE_BUDGET`/`COMMIT_BUDGET` 只决定**当天是 1 步还是拆成 2 步**，天与天之间不合并（一个 step 不会横跨多天）。

若所有 commit 都未修改 `vllm/`，会生成一个覆盖整个范围的 no-op step，确保 `verified.commit` 推进、e2e 仍会跑。

**输出**：
- `workspace/steps.json`：完整步骤计划
- `workspace/steps/step-*/` 目录：每步写入 `upstream.patch`（vllm 上游 diff）与 `changed_files.txt`（变更文件列表）
- `state.steps`、`state.total_steps`、`state.release_tag`

---

### Step 3 — `process_steps`（核心循环）

每一步依次调用 `_ai_analysis` 和 `_run_e2e_test`。AI 适配的 pre-CI 和审核最多尝试 5 次。单步 E2E 最多跑 5 轮，默认连续 3 轮出现相同的失败套件和用例时提前停止修复。

#### Step 3a — `_ai_analysis`

**准备阶段**（确定性操作）：

1. `git checkout` vllm 到本步 `end_commit`，确保 AI agent 读取 vllm 源码时看到的是与 upstream patch 对应的版本
2. 调用 `update_commit_reference.py`：扫描 vllm-ascend 仓库所有被 git 追踪的文件，将文件内容中出现的旧 commit SHA 批量替换为新 SHA（严格 40 位十六进制）。首轮（`retry_count == 0`）执行一次，重试轮次跳过

**AI 适配循环**（最多 5 次 attempt）：

每次循环调用 `opencode run` 启动一个 AI agent，然后执行 pre-CI 校验与 critic review。通过则退出循环，否则将错误日志反馈给下一轮 agent 以 `fix` 模式重新适配。整个 pre-CI + critic 循环共享 5 次 attempt 预算（实测能把 30+ 个违规收敛到个位数，如 run 34078835752 的 34→30→5），并带零进展检测：fix 后 diff 无变化会立即判败，避免无效重试烧穿预算。

**调用方式**：通过 `subprocess.Popen` 启动 `opencode run --format json --auto`，以 JSON 流式输出实时事件。超时控制：总超时默认 30 分钟（`MAIN2MAIN_TIMEOUT_MIN`），输出静默超时默认 5 分钟（`MAIN2MAIN_STALE_SEC`）。session 模式复用：同一 step 的 attempt 2/3 与 stale timeout 重试都复用同一 opencode session，不重发 reference 全文。

**AI agent 工作模式**

agent 在 `agents/adapter/SKILL.md` 模板中接收完整任务上下文，包括：`patch_path`、`changed_files_path`、`ascend_path`、`vllm_path`、`release_tag`、`step_dir`、`mode`、`error_logs`（fix 模式）。

**两种运行模式**：

- **`adapt` 模式**（首次执行或新步骤，role=`adapter`）：agent 从 upstream patch 出发，分析上游改动并将其适配到 vllm-ascend。reference 注入 `adaptation-patterns.md` + `common-pitfalls.md` 全文，step-1 额外注入 `code-structure-guide.md`
- **`fix` 模式**（pre-CI 或 e2e 失败后，role=`adapter-fix`）：不重发 reference（已在 session 上下文中），只注入 `error_logs` 内联的错误日志内容（每文件截 16000 字符）

**MCP 知识库调用**：SKILL.md 明确 MCP 是 PRIMARY、grep 是 FALLBACK。adapter 在分析上游 patch 时优先调用 vllm-report 的 MCP 工具（`get_adaptation_guide`、`get_adaptation_lessons`、`get_cross_project_mapping`、`get_commit_impact_batch` 等），命中历史 lessons 后按沉淀的 fix_guidance 一次做对。CI 日志中 MCP 调用带 `[MCP] ←/→` 标记，便于核对是否真的在用知识库。

**pre-CI 校验**（`pre_ci_check.py`）是 AI 适配环节的"快速门"，在 NPU 测试前用确定性规则拦截常见错误：

- **version_strings**：扫描本次 `git diff upstream/main` 中新增的行，找出 `vllm_version_is("...")` 调用，检查版本号是否与 `release_tag` 一致
- **temp_files**：检查工作区是否有 `.patch`、`.log`、`.jsonl`、`vllm_changes.md` 等临时文件
- **broken_imports**：验证新增的 `from vllm.X import Y` 引用的模块在 vllm 源码树中存在；若在 `vllm_version_is` guard 内，自动补 `# type: ignore[import-not-found]`。提供 release worktree 时再做**符号级检查**：未 guard 的新 import 其符号必须同时存在于 pinned release 树（缺失即报 `symbol 'Y' not found in the pinned release vllm tree`——unguarded import 会让 release lane 在 import 时崩溃）
- **format**：跑 `format.sh`（`_check_format`），只报非自动修复类错误（ruff E501/F821/F841、codespell 等），过滤 gitleaks/shellcheck 环境噪声；失败后重跑一次区分"自动修复后已干净"与"真实残留"
- **mypy**：`_check_mypy`（仅传入 `vllm_path` 时），lint 等价隔离 venv（持久复用，`MAIN2MAIN_MYPY_VENV`，默认 `workspace/mypy_venv`，与 UT venv 同一 marker/重建模式），main 树跑 3 个 python 版本（3.10/3.11/3.12）；提供 release worktree（`vllm_release_path`，由 flow 构建 pinned release tag 的 `workspace/repos/vllm-release`）时**追加 release 树 pass（仅 3.10）**——同一 call site main 树干净、release 树报 `Missing positional argument` 正是 dataclass 契约漂移的特征（PR #16296 类失败可静态抓住）
- **ut**：`_check_ut`（仅传入 `vllm_path` 时），main vllm 版本的 CPU-UT batch（见 Step 3c 的 UT 说明；release 批仅在 final gate 跑，pre-CI 不跑）

> **默认推迟**（`MAIN2MAIN_PRE_CI_STATICS=0`，2026-12-03 起）：mypy 与 UT **不在每步 pre-CI 执行**，而是记为 `skipped: true, deferred: true`，`detail` 指向最终质量门禁。原因：每次 attempt 都付一次完整 27k UT + 3 个 mypy 版本（约 10–12 分钟），run 47029546736 的 19 次 attempt 烧掉约 3.5 小时 CPU 换来 21.7 分钟真实 e2e，而门禁只要在**累积 diff** 上跑一次就能证明同样的事。设 `MAIN2MAIN_PRE_CI_STATICS=1` 可恢复每步静态检查（排查"哪一步破坏类型契约"时用）。门禁失败修复轮只重跑上轮失败的检查项（mypy 挂了只跑 mypy、UT 挂了只跑失败 node），减量轮转绿后必须在同一棵树跑一次全量确认（`MAIN2MAIN_GATE_CONFIRM_FULL=0` 可显式关闭，但等于接受未重跑项未验证）。

mypy 与 UT（在 `MAIN2MAIN_PRE_CI_STATICS=1` 或门禁内）在 `ThreadPoolExecutor(max_workers=2)` 中**并行执行**（release mypy pass 在 mypy worker 内串行追加，峰值资源不变）。UT 使用**持久 venv**（`MAIN2MAIN_UT_VENV`，默认 `workspace/ut_venv`），跨 attempt、跨 step 创建或复用（venv 内记录的 numpy spec 与本次从 triton-ascend 读到的 spec 一致才复用，否则重建）；完整 pytest 日志写 `ut_full.log`（门禁写 `ut_gate.log`/`ut_gate_reduced.log`，避免减量轮截断全量证据），`log_path`/`venv_python` 键随 `pre_ci_check.json` 输出。push 前的 final quality gate 在最终累积 diff 上统一执行（见 Step 3c）。

release worktree 缺失（构建失败或 `MAIN2MAIN_RELEASE_GATE=0`）时，`run_check` 输出一条 `release_lane` 伪 check（`skipped: true`，detail 说明原因）——缺席有记录、永不 fail step。

校验结果写入 `workspace/steps/<step-id>/pre_ci_check.json`（每次尝试覆盖）。

**adapter-qa**（独立 critic）：仅在 pre_ci 通过后运行，用独立 opencode session 做对抗式 review，注入 `agents/adapter-qa/SKILL.md` + `review-lessons.md` 全文 + 当前 diff（截 8000 字符）+ upstream patch（截 4000 字符）。产出 `review.json`（`verdict`/`issues`），失败时写 `adapter-qa.md` 并把 issues 喂给 fix 模式。

**_ai_analysis 阶段的全部输出**（每步）：

| 文件 | 内容 |
|---|---|
| `workspace/steps/<step-id>/upstream.patch` | 本步 vllm 上游变更的完整 diff（仅 `vllm/` 目录） |
| `workspace/steps/<step-id>/changed_files.txt` | 本步变更的 vllm 文件名列表 |
| `workspace/steps/<step-id>/pre_ci_check.json` | pre-CI 校验结果（每次尝试覆盖） |
| `workspace/steps/<step-id>/step_summary.md` | AI 生成的本步适配总结（`AdaptResult.step_summary`） |
| `workspace/steps/<step-id>/step_target.patch` | vllm-ascend 本步全量变更（`git diff HEAD`） |
| `workspace/steps/<step-id>/opencode.log` | opencode agent 完整对话日志 |
| `workspace/steps/<step-id>/opencode_raw.jsonl` | opencode 原始 JSON 事件流 |
| `workspace/steps/<step-id>/opencode_stderr.log` | opencode 子进程 stderr |
| `workspace/steps/<step-id>/adapter-qa.md` | QA critic 发现的 issues（文本） |
| `workspace/steps/<step-id>/review.json` | QA critic 的结构化 verdict |
| `workspace/steps/<step-id>/opencode_qa.log` | QA session 对话日志 |
| `workspace/steps/<step-id>/opencode_qa_raw.jsonl` | QA session 原始事件流 |

同时更新 flow state：`cur_vllm_commit`、`cur_ascend_commit`、`cur_patch_path`、`changed_files`，供 `_run_e2e_test` 使用。

---

### Step 3b — `_run_e2e_test`

在真实的昇腾 NPU 环境中执行 e2e CI 测试套件。支持本地执行和通过 SSH 在远程机器上执行两种模式。

#### 环境搭建

1. **vllm 仓库**：clone（若不存在）或 fetch（若已存在），checkout 到 `cur_vllm_commit`，然后以 `VLLM_TARGET_DEVICE=empty` 运行 `pip install -e .`
2. **vllm-ascend 仓库**：clone 或 fetch，checkout 到 `cur_ascend_commit`
3. **应用 step_target.patch**：若存在 patch 文件，通过 `git apply` 应用到 vllm-ascend
4. **安装 vllm-ascend 依赖**：运行 `pip install -r requirements-dev.txt`

远程执行时，上述步骤被打包成一个 shell 脚本，通过 `ssh <host> docker exec <container> sh -c "..."` 在远端容器中执行。

#### 测试用例选择

测试用例来源（合并语义：并集去重，blocklist 最终生效）：
1. `MAIN2MAIN_TEST_CASES` 环境变量（空格分隔）
2. `main2main_flow/test_policy.json` 的 `allowlist`（总是包含）与 `blocklist`（总是排除）
3. 若合并结果为空，回退到按 `changed_files` 自动选择相关测试文件

当前 allowlist 固定 23 个用例（one_card 13 + two_card 5 + four_card 5，含节点级条目），blocklist 7 项（不稳定的超大模型用例与 one_card 的 dspark spec decoding 节点——dspark 由 four_card 的 w4a8 节点代表）。用例集由 `tests/test_policy_duration_budget.py` 钉住（makespan pin）：每个用例必须带上游实测时长快照（`_RECORDED_S`，取自 vllm-ascend `test_config.yaml` 的 `estimated_times`），且整个集合满足硬约束——贪心调度不超过 **4 轮**、任一单用例时长不超过 **20 分钟**（1200s）、全部用例总 wall 不超过 **20 分钟**（1200s；2026-09-15 二次修订放宽自 15min，当日首次修订曾从 25min 收紧到 15min，实测过紧）。2026-09-15 首轮把 7 个重用例降级进 extended_e2e，同日二次修订回纳 5 个（disaggregated_encoder、prefix_caching、deepseek_v3_2_w8a8_pruning、vlm、test_basic graph_mode 节点——1200s 预算下穷举的最大子集），仅 pipeline_parallel（524s，无近期失败史，PP 拓扑由上游 PR CI 覆盖）与 qwen3_mrv2_eplb（300s，eplb 面在 extended 有两层覆盖）留 extended。记录墙钟 1164s（19.4min、4 轮），dspark V2 节点（401s）留守作 V2 哨兵。改选集必须同步更新 `_RECORDED_S` 快照并复算 makespan（CI 自动校验）。

#### 测试调度

`run_tests.py` 把每个 test 文件当作一个独立 suite 并行执行，按卡数贪心 bin-packing（first-fit decreasing），尽量将多个 suite 塞进同一轮次同时运行。每个 suite 分配到独立的设备 ID 范围，通过 `ASCEND_RT_VISIBLE_DEVICES` 环境变量隔离。不同轮次串行执行。调度细节：

- **可用卡数探测**：initialize 阶段 `pin_free_npu_chips()` 用 `npu-smi info` 按 HBM 占用（<20GB 视为空闲）把 `ASCEND_RT_VISIBLE_DEVICES` 钉到空闲 chip 上（远端机器走 SSH+docker 通道探测；全部 chip 被占则 fatal，探测不可用则跳过交给 fallback）；随后从该 env（逗号列表）或 `/dev/davinci[0-9]*` 设备数量得出卡数，卡数不足时自动降级调度
- **pair-aligned 双 die 配对**（`MAIN2MAIN_PAIR_ALIGNED_DEVICES=1`，a3 机型）：每个 suite 按偶数槽位对齐分配（`need + (need & 1)`），单卡用例也占 2 个槽位，避免跨 die 干扰
- **设备覆写用例私有轮**：源码中硬编码物理设备的 suite（运行时按 `RemoteEPDServer`/`RemotePDServer`/`ASCEND_RT_VISIBLE_DEVICES =` 模式自动检测，当前命中 `test_disaggregated_encoder.py` 与 `test_deepseek_v3_2_w8a8_pruning.py`）强制独占一轮，不与其他 suite 拼轮
- **超时兜底**：每个 suite 受 `MAIN2MAIN_TEST_TIMEOUT`（默认 1800s）保护，超时被 kill 的失败归为 env flake 而非代码 bug；另有 `MAIN2MAIN_HANG_QUIET_S` 无输出早杀，防止挂死 suite 拖垮整轮

每个 suite 的测试结果由 `ci_log_summary.py` 解析日志并分类：
- `passed`：所有用例通过
- `env_flake_pass`：有失败用例，但全部被识别为环境抖动（env flake），视为通过
- `failed`：存在代码 bug 导致的失败（`code_bugs_count > 0`）
- `summary_error`：日志解析失败，无法判断

只要任何一个 suite 报告 `failed`，整轮测试即为失败；所有 suite 均为 `passed` 或 `env_flake_pass` 时，测试视为通过。

**输出文件**（每步每轮次）：

| 文件 | 内容 |
|---|---|
| `workspace/steps/<step-id>/tests/round-<n>-<slug>.log` | suite 完整原始日志 |
| `workspace/steps/<step-id>/tests/round-<n>-<slug>-summary.json` | suite 结构化摘要（`code_bugs`/`env_flakes`） |
| `workspace/steps/<step-id>/tests/round-<n>-result.json` | 本轮汇总（`can_commit`、`ci_result`、`suite_results`） |
| `workspace/steps/<step-id>/tests/round-<n>-test-errors.txt` | 失败 suite 的 summary + log tail（喂给 fix 模式） |

**重试逻辑**（在 `process_steps` 的 while 循环中实现）：

| 条件 | 行为 |
|---|---|
| adapter 判定 no-op（无 vllm-ascend 代码改动，`is_noop=true` 且首轮） | 跳过本步 per-step e2e，直接 commit（verified.commit 推进），`current_step++` |
| 测试通过 | `current_step++`，`retry_count` 重置为 0，进入下一步 |
| 全部失败均在容忍额度内且已确认重复 | 停止该步的 AI 修复，将失败套件交给最终门禁复验 |
| 测试失败且还有修复机会 | 增加 `retry_count`，以 fix 模式重新进入 `_ai_analysis` |
| 达到轮数上限、连续失败止损，或修复反复未改变已测试的代码 | 如果剩余失败均为普通测试失败且数量在容忍范围内，保留当前步骤并继续。否则回退本步，按 `UpgradePartial` 处理之前的进度 |

`MAIN2MAIN_GATE_E2E_TOLERATE_FAILURES=N` 同时控制单步和最终主线 E2E，未设置时为 `0`。计数单位是交给测试运行器的套件，可以是文件或指定的 pytest 节点。只有正常报告失败的测试（pytest 退出码 1）可以暂时保留。收集错误、测试运行器异常和静态检查失败不能使用这个额度。`final_status.json` 中的 `step_e2e_tolerated` 按步骤列出待复验的套件，`run_result.md` 保留原始失败记录。

**本地 E2E 基线与重复失败**。开启容忍后，首次出现可比对的失败时，流程为升级前的 vLLM 和完成基线 rebase 后的 vllm-ascend HEAD 分别创建临时 Git 工作树，只复测失败套件。复测复用当前运行环境，不切换主工作树，不重新安装依赖。设置 `MAIN2MAIN_E2E_BASELINE=0` 可关闭额外的基线测试。基线不可用或复测缺少结果时，不能据此认定为历史失败。

本地基线工作树缺少生成的 `vllm/_version.py` 时，流程只给基线 pytest 子进程补充 `VLLM_VERSION`。优先保留有效的显式版本，其次使用该提交上的精确稳定标签，其他情况用 `0.0.0.dev0`，避免 `dev` 导致收集失败。最终门禁中，如果已尝试基线对照却没有匹配证据，即使调用栈在改动文件之外，也会在现有预算内尝试一次修复。

**端口冲突与设备超时**。单步测试会等同批套件结束，再单独复跑疑似冲突的套件。最终主线门禁复用原有的失败重试，遇到这类信号时改为串行。只有两次都明确报告端口占用（如 `EADDRINUSE` 或 HCCL `EI0019` 且明确提示端口已绑定），失败用例记录完整且没有其他错误时，才记为 `env_flake_pass`。这类套件不计入失败数，也不占用容忍额度，额度为 0 时同样适用。单步记录在 `step_e2e_environment`，最终门禁仍会复验。单独的 107020、507014 或同时出现的算子超时、断言失败均不能据此豁免。

`quality_gate/gate_e2e_result.json` 的 `environment_excluded` 和 PR 描述会列出最终仍因端口冲突无法验证的套件。原始日志保留在测试目录中。PR CI 若因环境失败，可评论 `/ci rerun`。若 CI 复现了代码错误，可评论 `/pr main2main --fix`，由修复流程读取 PR 的 CI 日志。

每个有源码改动的步骤仍执行首轮测试。仅当失败节点、异常信息、项目调用栈、设备错误码与故障算子、测试文件及栈中源码均匹配时，才能依据基线、之前已暂缓的步骤或本步骤连续两轮的记录提前结束修复。远程模式不使用此优化。原始基线日志位于 `workspace/base_e2e/tests/`，比对结果和提前停止原因写入 `workspace/base_e2e/comparisons.jsonl`。最终门禁仍执行暂缓套件及正常的同树失败重试。与基线相同的剩余失败仍占用公共容忍额度。

设置 `SKIP_E2E_TEST=true` 时，此方法直接返回 `True`（视为通过）。`_run_e2e_test` 的结果（含 `can_commit`/`ci_result`/逐 suite 摘要）写入 `tests/round-<n>-result.json`。

---

### Step 3c — `_final_quality_gate`

push 前执行的质量门禁。只要本 run 完成了 ≥1 步就会执行（包括后续步骤失败的中途 run），并且**先重新 checkout 到 `last_verified_commit`**——门禁验证的是"已通过步骤的累积状态"，而不是包含损坏改动的树。在**最终累计 diff** 上复刻 CI 的三个检查（format / mypy / UT）。由于每步 pre-CI 默认已把 mypy/UT 推迟（`MAIN2MAIN_PRE_CI_STATICS=0`），**这里默认是整轮 run 唯一执行 mypy/CPU-UT 的地方**——所以失败时 `error_logs` 必须带上失败检查的完整日志（`quality_gate.json` 只有摘要），否则 adapter 无从修起。

当 UT 修复改动了 `tests/ut` 下的 Python 文件，且本轮没有待复查的 mypy 错误时，下一轮在复测失败节点的同时对改动文件做 Python 3.10 增量类型检查。已有 mypy 失败时保留原复查范围。单独修复 mypy 时，若修改了断言或 `expected*` 赋值，流程会恢复该测试文件在本轮修复前的版本。减量轮通过后默认仍执行全量确认。

两个预算相互独立：

- **静态 fix 预算（5 轮，静态与 release smoke own-diff 共享）**：format/mypy/UT/release smoke 失败进入 adapter fix 模式，每轮 fix 后重新确认（最后一轮的 fix 也会被复验——从未复验的 fix 与失败无法区分，run 31691299310 的教训）。静态检查按工作树 diff sha 记忆化：revert 后树与已通过版本字节一致时不再重跑
- **回归 e2e 预算（4 次）**：当最后一步没有通过 per-step e2e（no-op 判定可能出错或 e2e 失败）时触发。首次失败先在同一棵树上重试一次（抖动的回归不应直接毁掉 gate 的修复成果，连续两次失败才证明是确定性的）

**减量修复轮（`failed_scope_from`）**：第一轮全量；失败后下一轮只重跑上一轮失败的检查项——mypy 挂了只跑 mypy（并收窄到报错的 python 版本 / 只在 release 树报错才跑 release 树 pass），UT 挂了只跑 `quality_gate.json` 里记录的 `failed_ut_nodes`（`_check_ut(node_ids=...)`，秒级而不是 10 分钟），`format` 永远跑（它的 `--fix` hook 会改树，后续检查必须看到 hook 后的树）。代价是**减量轮永远不是最终裁决**：UT 子集改变单进程 collection 顺序，既可能掩盖也可能制造污染型失败，所以减量轮转绿后必须在同一棵树上跑一次全量确认（`MAIN2MAIN_GATE_CONFIRM_FULL=0` 可显式关闭，等于接受未重跑项未验证）。UT 失败没有 node 粒度（collection 崩溃、超时被杀）时 `ut_nodes` 为空 → 下一轮自动回到全量。所有失败项都标 `harness_error`（mypy 读不到目标文件、环境坏了）时 `harness_only=true`，flow 直接判败、不烧 adapter 轮次（run 47029546736 的 18 轮环境补丁）。日志分别落 `quality_gate/ut_gate.log`（全量）与 `ut_gate_reduced.log`（减量，避免截断全量证据）。

检查内容与 pre-CI 一致：

- **format**：跑完整 `bash format.sh`
- **mypy**：`_check_mypy` 用 lint 等价的隔离 venv（`--system-site-packages` + 按 triton-ascend metadata 安装匹配的 numpy；持久复用，与 pre-CI 共享同一 `mypy_venv`），main 树 3 个 python 版本各一遍；提供 release worktree 时追加 release 树 pass（仅 3.10），与 pre-CI 双树一致
- **UT**：`_check_ut`（`ut_check.py`）跑 CPU-UT（全部 `tests/ut/*` 中 CPU 路由的用例），**两个 batch**：main 树 batch + release worktree batch（`VLLM_VERSION=<tag>` 强制 release guard 按 CI release leg 的方式解析；`-k` 额外排除 `test_vllm_version_is`——该用例用 mock env 测 fallback，真设 VLLM_VERSION 必挂）。release 批失败项若命中 `scripts/utils/release_ut_baseline.json` 的 node ID 则**不阻塞**（计数写进 detail、完整日志仍落 `ut_full.log`）；`MAIN2MAIN_RELEASE_UT_BASELINE=0` 关闭 allowlist。每文件独立进程 + 假 npu-smi 注入（PATH 前置一个 `exit 1` 的 npu-smi 脚本，骗过 `tests/ut/conftest.py` 的 mock 检测），持久 venv 复用（与 pre-CI 共享同一 `ut_venv`），每文件 300s 超时。UT batch 内设置 `HF_HUB_OFFLINE=1` + `VLLM_USE_MODELSCOPE=True`，与 PR CI 的 cpu-0 runner 环境对齐。`MAIN2MAIN_UT_GATE=0` 可整体去掉 gate 的 UT 检查。减量轮传 `node_ids` 只跑失败用例（结果里带 `reduced: true`），全量轮写 `ut_gate.log`、减量轮写 `ut_gate_reduced.log`。

release-lane 失败的价值：vllm-ascend PR CI 的 mypy/cpu-ut 只跑 main pin，release leg 只有 e2e——release 侧的 dataclass 契约漂移（如 PR #16296 的 `InputBatch.max_seq_len_np`）以前只能等昂贵的 e2e 矩阵暴露，现在 release mypy pass + release UT batch 在 push 前静态/廉价地抓住。

**release-tag e2e smoke（主 lane e2e 绿后，每棵树一次）**：静态与 UT 都抓不住的生命周期时序类缺陷（PR #16382 的 `AscendBlockTables.compute_slot_mappings` 在 spec-decode capture 阶段才 AttributeError）由这里兜底——这是三层 release 检查中唯一真正执行 release 引擎的层。机制：`run_tests(skip_setup=True)`，流程进程注入 `PYTHONPATH=<release worktree>` 遮蔽已安装的 main vllm + `VLLM_VERSION=<tag>` 让 `vllm_version_is` 走 release 分支（与 release UT batch 同一遮蔽机制，主 lane 环境零扰动、不 checkout 不重装）；用例取 `test_policy.json` 的 `release_smoke` 键（5 个 one_card 节点 + 2 个 extract_hidden_states 节点 + 1 个 two_card mrope 节点 + 1 个 four_card dspark-w4a8 节点，约 12min）。两个 extract_hidden_states 节点是 2026-09-15 补的 release-lane 哨兵：MRV2-unsupported 类（PR 16296/16382，vLLM #49811 的 extract_hidden_states speculator 仅存在于 vllm main）在 release 腿引擎初始化即 pydantic ValidationError 崩溃，任一节点即可暴露，且都是 1 卡便宜节点，藏在 test_hang 的墙钟之下不增加总时长，执行前有 lane 探针（`_release_lane_probe`：`import vllm` 必须解析进 release worktree **且** `vllm_version_is` 为 True——树身份与版本解析任一错位都响亮跳过，不烧卡时不产出误导性结果）。mrope 节点（test_spec_decode.py::test_hang）是 2026-09-14 加入的 release 专属用例（不在主 lane allowlist 内）：PR #16483 的 own-diff 把 drafter 初始化改成读 `ModelConfig.mrope_num_dims`（vllm main 才有的属性），v0.28.0 腿 AttributeError——而 allowlist 全部是非 mrope 模型，永远走不进 `uses_mrope` 分支，主 lane 与旧 smoke 都看不见；上游 CI 正是用该用例在 v0.28.0 腿抓到的。dflash 与 dspark-w4a8 哨兵是 2026-09-15（PR #16575）补的：该 PR 的 `build_draft_attn_metadatas` 覆写绕过 lane-aware shim 直调 main-only `_build_uniform_attn_metadata`（上游 #56181 才有），v0.28.0 腿任何 dflash/dspark 引擎启动必崩——MTP 用例不经过该调用点形态，4 用例旧 smoke 看不见，上游 CI release 双腿才暴露。release 通道 vllm 来自 release worktree、vllm_ascend/tests 来自 PR 树，哨兵执行的就是 PR 树 adapter 代码 against release vllm。远程 e2e 模式下自跳过（容器内 git clone 的树看不到本地 release worktree，只设 VLLM_VERSION 会骗过版本判定）。失败先同树重试一次（flake 吸收），再按 traceback 文件 ∩ 累计 adaptation diff 分诊：交集非空 → **own-diff**，进共享 5 轮 adapter-fix 预算；全部在 diff 外或无法提取文件 → **upstream-inherited**（#16382 形态：基线分支代码破坏 release tag），写 `quality_gate/release_smoke_inherited.json` 留证、不阻塞、不烧 adapter。

门禁失败进入 fix 模式时，错误详情（含 UT 失败用例的 traceback 摘要）通过 `error_logs` 喂给 adapter，静态修复后重新跑 e2e 回归确认没有破坏功能。两个预算耗尽仍不过 → 不 push，由 workflow 创建 manual review issue。

### Step 3c+ — gate 主 e2e `_run_gate_e2e`（扩展覆盖集 + own-diff 分诊）

静态检查通过后、release smoke 之前，如果最后一步未通过完整 E2E、门禁修复改变了运行时代码，或有任何步骤暂时保留了失败套件，就执行主线 E2E。所有暂时保留的套件都会去重后加入扩展集，即使后续步骤已经通过。若最后一步未通过 E2E，还会补跑单步固定集，以发现缩小范围重试时可能遗漏的回归。

本地门禁在测试子进程的 `PYTHONPATH` 首位放置临时目录，只链接当前检出的 `vllm/` 包，并在运行前核对模块路径。这样回退后不会加载上一步留在 `site-packages` 中的新版 vLLM，也能避免上游的 `tools` 包遮蔽 vllm-ascend 的 `tools.send_mm_request`。发布版验证仍使用单独的 release 工作树。

**用例源**（`extended_e2e.py`，默认 `MAIN2MAIN_EXTENDED_MODE=fixed`）：`test_policy.json` 的 **`extended_e2e` 固定键**——32 例（2026-10-18 六次修订：19 单卡 + 9 双卡 + 4 四卡；2026-09-16 四次修订曾从 55 例裁到 36 例），**按最近 CI 失败面配权**（依据 vllm-report `pr_ci_results/2026-09-15-failure-analysis.json`，窗口 09-08→09-15 共 15 类）：extract_hidden_states（3 个 PR 复现，含 release lane MRV2 不支持类）、gumbel_sample、mamba copy-funcs、Kimi-K3 DSpark drafter、DSparkSpeculator draft_watermarker、PCP NPU-op 崩溃族（per-step 已有节点）各收其对应 e2e 文件，原失败加权锚点保留（extract_hidden_states、gumbel、mamba、CP deepseek_v4；Kimi-K3/DSpark 已于 2026-09-20 移入 blocklist），2026-10-18 再补上游 PR CI 失败面：dspark/dflash/guided decoding；2/4 卡覆盖 13 条，**结构性排除全部 `_310p` 套件**（a3-16 池绝对跑不了 310P 硬件路径，两种模式下运行时都剔除，override 也不例外）。裁掉的 19 例是高耗时且无近期失败史的面（两条普通 data_parallel、gemma4、qwen3moe_lora、双卡 qwen3_moe_eplb、llama32/reranker lora、draft_parallel/ngram/suffix、batch_invariant_tp4、profiling_chunk、minicpm、minimax sparse_attn 单卡、xlite、multistream_overlap、npu_ipc_weight_transfer、graphex_norm_quant_fusion、completion_with_prompt_embeds）——被裁面仍有代表：DP 由 spec_decode_data_parallel 守、EPLB 由四卡 mrv2_eplb + 30s eplb_map 守、minimax 由四卡 m3 守。pipeline_parallel（524s、无近期失败史）此前已被裁出——PP 拓扑由上游 PR CI 覆盖。实测墙钟：旧 28 例有效集在 2026-10-17 gate run（38996027002）为 2474s；新 32 例中 27 个保留用例用该 run 实测 suite 时长、SP 功能性节点实测 312s、4 个新锚点暂用上游 estimated_times（1020/600/600/690），14 卡滚动调度模拟 1117s（16 卡 1101s），钉 1800s 上限，首跑后按 elapsed_s 回填。2026-10-18 同轮删掉 6 个树上已消失的幻影条目（policy 计数=有效计数），并修 `_load_estimated_times` 只读 `test_config.yaml` 的 bug——上游已把表拆到 `estimated_times.yaml`，此前所有 suite 都退化成 600s 默认、调度失明。离线筛选用例，运行时有四个护栏兜住列表过期：allowlist 已覆盖（策略漂移，那些每步都跑）、上游 `skip_tests` 新收入、`_310p` 套件、树上已消失（2026-09-13 幻影文件教训），命中即剔除并记录。`MAIN2MAIN_EXTENDED_MODE=full` 切换为全集解析器（数小时），`MAIN2MAIN_EXTENDED_TEST_CASES` 整体覆盖两种来源（护栏仍生效）。排序（两种模式相同）：测试文件 import 的 `vllm_ascend.*`/`tests.*` 模块与适配 diff 相交的为 tier1 先跑，其余随后，两层内部按预估时长升序；但 gate 不传 `preserve_order`，滚动调度器按 LPT（卡数多→估时长）重排，避免四卡大用例排在单卡之后拉长墙钟。注意 `main2main_tests.json` 不是来源：它是定时回归子集（18 条）且全部 ⊆ 固定集。

**失败分诊**先在同一份代码上重跑一次普通失败套件。若回溯中的文件都在本次改动之外，记录为 `inherited` 并写入 `quality_gate/gate_e2e_inherited.json`。其余失败进入 adapter 修复，默认最多 3 轮（`MAIN2MAIN_EXTENDED_FIX_ROUNDS`），总预算默认 360 分钟（`MAIN2MAIN_EXTENDED_MAX_MIN`）。失败集合不变时提前止损。修复改变代码后，先复查静态检查，再复验失败套件和各步骤暂时保留的套件。

**导入错误的分诊例外**：pytest exit 4 的套件默认不进修复轮，但日志里出现 `No module named '<我们自己的根>…'` 或 `cannot import name … from '<我们自己的根>…'` 时例外——模块挪动/改名时，坏掉的 import 写在我们自己的文件里（例如 `vllm_ascend/patch/platform/patch_example_connector.py`），adapter 本来就能改。识别范围是 `vllm`、`vllm_ascend`、`tools`、`tests`、`examples` 五个根、且必须带至少一个点（裸 `No module named 'vllm'` 是环境坏了，不是可适配的 import）。这类套件记 `import_blocked`：进 adapter 修复轮、不参与 `inherited` 判定、修好后正常复验；仍红按普通失败阻塞，且**永不被容忍**（`tolerated` 不收导入阻塞）。非以上根的三方模块缺失（`torchcodec`、`numpy`…）仍按 exit 4 处理。run 51818474811：上游 `a29e776c` 把 `ec_connector/example_connector.py` 挪到 `ec_connector/example/connector.py`，28 套 e2e 全部 collection error，旧规则判 `inherited` 并永久移出修复轮 → 整个 run 不发 PR。run 51880470548：`two_card/test_disaggregated_encoder.py` 收集期报 `No module named 'tools.send_mm_request'` 并以 **exit 2**（不是 4）退出，旧规则既不认 exit 2 也不认仓库内模块，gate 记成 `invalid test run or incomplete summary` → `error` → 0 PR；现在 exit 2 与 exit 4 同表处理，只有带上述根名的 import 才例外。

**最终判定**使用同一个上限 N，合并计算复验后仍失败的套件和新增失败套件。普通失败数在 1 到 N 之间时，门禁记录 `tolerated`，在 `quality_gate/gate_e2e_result.json` 和 PR 描述中列出失败项。超限、导入错误、待复验结果缺失或修复后未完成复验都阻止创建 PR。`inherited` 只表示失败归因，本身不豁免失败。release smoke 独立判定。`MAIN2MAIN_EXTENDED_E2E=0` 启用旧版回归流程，最终回归仍要求通过。

### Step 4 — `generate_final_post`

无论升级成功还是中途失败都会执行。做四件事：

1. **Squash step commits**：把 `process_steps` 期间累积的 per-step checkpoint commits 用 `git reset --soft original_ascend_ref` + `git commit` 压成单个 commit，确保 PR 只有一个 commit
2. **生成 PR body**：从各步 `step_summary.md` 提取 `Files`/`Upstream vLLM change`/`vllm-ascend adaptation` 三列表格，PR 日期取自 vllm target commit 的合入时间（非当前时间）。文件列表以 gate 后重新生成的**累计 patch** 为准（避免只显示最后一步）；未被 step_summary 归属的文件，调用 **description-fill** agent（只读分析 role）补齐归属分析
3. **回滚 verified.commit**：若 `last_verified_commit != target`，把 `.github/vllm-main-verified.commit` 回滚到最后一个 e2e 通过的 commit，确保失败运行不会把 baseline 指向未验证 commit
4. **0 步完成分支**：若 `current_step == 0`，写 `final_status.json`（`status: failed, steps_completed: 0`），不生成 PR body/patch

**输出**：`workspace/final_summary.md`（PR body）、`workspace/final_target.patch`、`workspace/final_status.json`

### Step 4.5 — `persist_lessons`

push 之前把本 run 的适配经验沉淀回 vllm-report 的 lessons（clone 每次重建，不先写就会丢）：

- 每步若经过 ≥1 轮 e2e fix（`retry_count >= 1`），调用 `submit_step_lesson` 记录该步的失败模式与最终修复
- gate 静态修复成功后调用 `submit_gate_lesson` 记录门禁失败模式与修复；pre-CI 修复成功调用 `submit_pre_ci_lesson`；pre-CI 预算耗尽调用 `submit_pre_ci_exhausted_lesson`，让下次 run 避开同类死角
- `persist_lessons` 汇总本 run 全部 lessons，写入 vllm-report `data/vllm-ascend/lessons/<date>.json` 并推送

下次运行时 adapter 通过 `get_adaptation_lessons` 命中这些 lessons，避免重复踩坑。

---

### Step 5 — `push_to_github`

仅在 `PUSH_TO_GITHUB=true` 且至少有 1 步成功时执行（0 步完成时 `flow.run` 跳过 push，由 workflow 创建 manual review issue）。若 final quality gate 失败，不创建普通 PR 也不更新 `main2main_baseline`，而是按 `quality_gate/gate_status.json` 的 `kind` 保留适配成果：

- `static`（format/mypy/UT/imports/security，以及 gate-e2e `static_failed` 判定）：创建带 `main2main` label 的 **draft PR**（`update_baseline=False`），供 `/main2main --fix` 修复验证；`MAIN2MAIN_GATE_FAILURE_PR=0` 退回 branch-only 备份。
- `e2e` / `smoke`：只推送 `main2main_auto_<timestamp>` **备份分支**（`push_backup_branch` 将 `final_target.patch` 重放到已恢复的基线；不发 PR——2026-10-15 “红 e2e 不发 PR” 规则）；`MAIN2MAIN_GATE_FAILURE_BACKUP=0` 关闭备份。

`final_status` 仍为 `failed`。`generate_final_post` 在 gate 失败时会先把包含未提交 gate 修复的累计工作树 diff 写入 `final_target.patch`，再恢复 `original_ascend_ref`。

**执行流程**：

1. 找到 `workspace/final_target.patch`（或复用当前分支已有 commit）
2. 创建新分支 `main2main_auto_<timestamp>`（或 `MAIN2MAIN_KEEP_BRANCH=true` 时复用现有分支）
3. 应用 patch（若需），跑 `format.sh`，`git commit`（已有分支则 `--amend --no-edit`，把 format 修复合进现有 commit）
4. 推送到 fork 仓库（`HEAD_FORK`，默认 `vllm-ascend-ci/vllm-ascend`），`--force-with-lease`
5. 最后的安全网：`_git_push` 若检测到 `original_ascend_ref..HEAD` 多于 1 个 commit，会再次 force-squash 成单个 commit
6. `gh pr create` 创建非 draft PR（默认；`PR_DRAFT=true` 可创建 draft，最多重试 5 次），body 取自 `final_summary.md`
7. 添加 PR labels（默认 `main2main`，并确保加入 `ai-review`），确认 label 生效后评论 `/review`（初始 PR 先跑 AI review，不直接 `/ci run`；`pr_test.yaml` 不监听 `labeled`，只打 label 不会启动任何 workflow；label 或 `/review` 评论失败在 baseline 回写后 fail-loud）
8. 清理旧的 main2main auto PR（按 title pattern 匹配）——保留前 1 个旧 PR（PR number 最大的一条），更旧的 open PR 一律关闭并评论指向新 PR；不再按 draft 状态判断是否保留
9. 推送 `main2main_baseline` ref 到 fork，供下次增量运行
10. 清理旧的 `main2main_auto_*` 分支（保留最新 N 个，`MAIN2MAIN_KEEP_BRANCHES` 默认 3）；所有 open main2main PR 的 head 分支无论多旧都保留（保护查询失败则整轮跳过清理，宁可不清也不误删 open PR 的分支）

**输出**：GitHub PR URL（打印到 stdout 并写入 `/tmp/main2main/pr_url.txt`）

### Step 5.5 — PR CI 闭环监控（`pr_ci_monitor.py`）

PR 创建后，上游 `E2E` workflow 是双版本矩阵（main pin + release tag）的**唯一执行者**——flow 自己的 gate 从不跑 release-lane 引擎。`MAIN2MAIN_PR_WATCH`（默认开启）让 flow 在 push 之后继续驻留：轮询该 PR 的 check-runs 直到终态，然后按失败类别修复（预算内循环，直到绿/预算耗尽/确证非本 PR 可修）。上游 CI 仍是唯一测试执行者——监控器自身不跑任何测试。

**失败分类与动作**：

| 类别 | 判定签名 | 动作 |
|---|---|---|
| rebase 冲突 | job 日志含 `CONFLICT (` / `error: could not apply`（cpu-ut 对移动的 origin/main rebase） | 确定性 `git rebase` upstream/main；冲突时走 1 轮 adapter-fix（冲突文件 + 双侧 diff 作 error_logs），lease 强推 + baseline 回写 |
| CSRC 漂移 | 日志含 `CSRC build workflows changed` | 同 rebase 处理 |
| infra | 失败日志无任何测试失败签名（setup/runner/缓存类） | `gh run rerun --failed`（预算内） |
| content | 其余（pytest/mypy 失败） | own-diff 分诊（见下） |
| 聚合器 | `ci-gate` 自身失败 | 永不单独处置——修好真实 job 它自然绿 |

**content 的 own-diff 分诊**：从失败日志提取根因 `.py` 路径（traceback 帧 + `vllm_ascend|tests` 路径），与适配 diff（`base...head`）求交——根因完全在 diff 外 = upstream-inherited（#16382 形态），只记录证据 + PR 评论，不烧修复轮；否则（保守含"无路径可提取"）进入 adapter-fix 轮，error_logs = 失败 job 日志文件（与 gate 修复轮同一 payload 契约）。adapter 判定 `env-flake`（no-op + summary 声明）时改为重跑失败 job 而非推送。

**终态语义**：`green`（round 0 即绿）/ `fixed`（修复后绿）/ `inherited`（全部失败非本 PR 可修）/ `exhausted` / `timeout` / `pr-closed` / `no-ci`（15 分钟宽限后仍无任何 CI）/ `error`。exhausted/timeout/inherited 会在 PR 上发一条确定性模板评论（失败 check + 已做动作 + 证据路径）。`ci-gate` 绿才算闭环完成。

**关键机制**：修复以追加 commit + `--force-with-lease` 推送（每日 14:00 UTC 的 bot 会 force-with-lease 重写分支，所以成功修复后同时把分支回写到 fork 的 `main2main_baseline`，让下次日跑继承修复而不是重演同一冲突）。证据落 `workspace/pr_ci_watch/round-N/`（checks.json、失败 job 日志、triage.json、adapter_result.json）+ `pr_ci_watch_result.json`，随 run artifact 上传。监控器自身的任何失败只记录、不上抛——执行到这一步时 run 本身已经成功。独立运行：`python -m main2main_flow.scripts.utils.pr_ci_monitor --ascend-path <path> [--pr-url <url>]`。

### 独立维护命令（`pr_maintenance`）

`pr_ci_monitor` 只在**本次 run 的 PR** 上工作；已创建但仍未合并的 `main2main` PR 需要一个常驻入口。`main2main_flow/pr_maintenance/` 提供这组命令，由 vllm-ascend 的 `/main2main` slash command 与外部调度器经 `repository_dispatch`（`main2main-patrol` 事件，每两小时一次）触发的巡检（`pr_main2main_command.yml`）调用，安装时跟踪本仓库的 `main` 分支：

```bash
python3 -m main2main_flow.pr_maintenance parse          --args "--fix"
python3 -m main2main_flow.pr_maintenance discover       # {"prs": [...]}，最新冲突 PR 查询
python3 -m main2main_flow.pr_maintenance patrol         # 巡检：只看最新 open PR，状态判断后评论至多一条命令
python3 -m main2main_flow.pr_maintenance guard          --pr 16372
python3 -m main2main_flow.pr_maintenance rebase         --pr 16372 --workspace <dir>
python3 -m main2main_flow.pr_maintenance resolve-review --pr 16372 --workspace <dir> [--findings F001]
python3 -m main2main_flow.pr_maintenance fix-scan       --pr 16372 --round 1 [--source-run-id <id>] [--wait-minutes 15]
python3 -m main2main_flow.pr_maintenance fix-apply      --pr 16372 --round 1 --workspace <dir>
python3 -m main2main_flow.pr_maintenance fix-writeback  --pr 16372 --round 1 --verify-result success \
                                                       --head-sha <sha> --verify-branch <branch> --verify-sha <sha> \
                                                       --run-id <id>
```

### Patrol 巡检状态机（`main2main-patrol`）

外部调度器每 2 小时触发 `repository_dispatch: main2main-patrol`；workflow 只运行 `python3 -m main2main_flow.pr_maintenance patrol`，**不直接执行** rebase/fix，而是根据状态评论至多一条 slash command，由 `/pr main2main` / `/ci` 命令链路执行真正操作。所有判断确定性执行（不调用 LLM）：

```mermaid
flowchart TD
    A["main2main-patrol 每 2 小时触发"] --> B["选择最新 open main2main PR<br/>（PR number 最大；不处理旧 PR）"]
    B --> C{"PR 忙碌?<br/>pending status（ai-review / ci-*）<br/>或 pr_test / ai_review / main2main command run 在跑<br/>或 15 分钟内刚 push"}
    C -- 是 --> Z["本轮不操作，等待下一轮"]
    C -- 否 --> D{"AI review 当前 head 有 open finding?"}
    D -- 是 --> E["评论 /pr main2main --resolve-review"]
    D -- 否 --> F{"mergeable_state = dirty（冲突）?"}
    F -- 是 --> G["评论 /pr main2main --rebase"]
    F -- 否 --> H{"ci-basic / ci-e2e-main2main commit status 失败?"}
    H -- 是 --> I{"失败 job 日志分类<br/>（复用 pr_ci_monitor.classify_log）"}
    I -- "infra / 非代码问题" --> J["评论 /ci rerun"]
    I -- "content / code" --> K["评论 /pr main2main --fix"]
    I -- "rebase / csrc 特征" --> G
    I -- "unknown / 证据不足" --> Z
    H -- 否 --> L{"AI review 已清零<br/>且 ci-e2e-main2main 尚未运行?"}
    L -- 是 --> M["评论 /ci run"]
    L -- 否 --> Z
```

命令执行后的衔接：

```mermaid
flowchart LR
    E["/pr main2main --resolve-review"] --> E1["push 修复 + 重新请求 AI review 验证已修 finding<br/>（不立即 /ci run）"]
    E1 --> E2["下一轮 patrol：无 open finding 后评论 /ci run"]
    G["/pr main2main --rebase"] --> G1["push 新 head 后 rebase.py 自动评论 /ci run"]
    K["/pr main2main --fix"] --> K1["write-back 验证绿并 push 后自动评论 /ci run<br/>（未 push 则没有 /ci run）"]
    J["/ci rerun"] --> J1["只重跑失败 job，不需要 /ci run"]
    M["/ci run"] --> M1["触发 pr_test / ci-e2e-main2main"]
```

要点：

- **Busy 检测**：当前 head 上 `ai-review` / `ci-basic` / `ci-e2e` / `ci-e2e-a5` / `ci-e2e-main2main` status 为 `pending`，或对应 Actions run 处于 queued/in_progress，或 `pushed_recently`（15 分钟），任一成立本轮跳过；查询 `pr_main2main_command.yml` 的运行需要 workflow 的 `run-name` 带 `PR #<n>`，并排除 patrol 自身 `GITHUB_RUN_ID`。
- **去重**：patrol 评论在首行命令后附隐藏标记 `<!-- main2main-patrol head=<sha> action=<action> [key=<attempt>] -->`。同一 head + 同一 action 不重复评论；`/ci rerun` 的 key 带失败尝试标识（如 status `updated_at`），新的失败尝试允许下一轮再次 rerun；`--fix`/`--rebase`/`--resolve-review` 产生新 head 后允许再次触发。
- **AI review 门禁**：初始 PR 由 `push_to_github` 打 `main2main` + `ai-review` label 并评论 `/review`；patrol 发现当前 head 有 open finding 评论 `--resolve-review`，`--resolve-review` 只请求重新验证 finding、不自动 `/ci run`；无 open finding 后 patrol 评论 `/ci run` 并写入持久 `review-cleared` 标记（后续新 head 不重复要求 AI review，符合“只对初始 PR 做 AI review”）。
- **CI 失败分类**：针对当前 head 的 `ci-basic` / `ci-e2e-main2main` 失败 status（轻量层 pre-commit/mypy 失败会让 `ci-e2e-main2main` 根本不运行）；拉取失败 job 日志用 `classify_log` 分类——全是 `infra` → `/ci rerun`；有 `content` → `--fix`；有 `rebase`/`csrc` → `--rebase`；有 `unknown` 或证据不足 → 不操作。`--fix` 后新 head 再次失败可在下一轮再次触发 `--fix`；失败处理优先于 `/ci run` 的显式 `ci-run` marker，`--fix` 只按 `head + fix` 去重。
- **资格**：只处理 author=`submitter-dev`、label=`main2main`、head 在 `submitter-dev/vllm-ascend` 的最新 open PR；个人 PR 一律拒绝。
- **rebase**：复用 `baseline_rebase.rebase_baseline(strict=True, allow_ai=True)` 的 pin/`.github/` marker/语法守卫；`use_fresh`（会丢掉适配 commit）一律回滚并报失败，绝不让 PR 分支被重置成上游。成功后 `--force-with-lease` 推送并评论 `/ci run` 重新触发 CI（`pr_test.yaml` 不监听 `synchronize`，也不再监听 `labeled`）。
- **resolve-review**：先 `pre_rebase`（纯冲突/无 finding 也能 rebase-only push），再收集 AI review 状态评论里的 open findings + 未解决的人类 review thread，跑一轮 agent 改代码；`.github/` 与工具配置在 agent 前后用 `ci_config_guard` 快照/回滚（只丢 CI 改动，代码改动保留），无改动不推送；推送前过共享 ruff gate（自动修复并随 agent commit 提交，真实错误阻断推送）；推送后逐条回复并 resolve 已修 thread、评论 `/review` 请求 AI review 复验（无 `ai-review` label 时先补 label），**不评论 `/ci run`**（等 patrol 确认无 finding 后评论）。
- **fix（`/main2main --fix`，vllm-ascend `_main2main_pr_job.yaml` 的 `mode: fix` 四段链）**：`fix-scan` 收集 PR head（round 1）或上一轮验证 run（round 2，按 check-run `details_url` 的 run id 识别本链 job）的失败 check-run，拉 job 日志 + `selected-test-logs-*` 双通道证据，用 `pr_ci_monitor` 的签名分类——rebase/csrc 签名转 `--rebase`、infra 只报告、content 继续——证据写入 `/tmp/main2main-fix`（scan.json + logs/ + artifacts/）并上传为 fix-evidence artifact。**当前 head 还没有任何 CI 结论时**（例如 PR 27819 上 `--resolve-review` 推新 head 后没人重新 `/ci run`，旧 head `9f564a1` 的 `ci-e2e-main2main` 失败仍在）：scan 先单次探测，若当前 head 没有 `ci-*` status，就解析 PR 上最新的 `ci-gate` 报告评论（`<!-- vllm-ascend-ci-gate-report -->`：其中 commit 短 sha + 失败 suite 的 run 链接，短 sha 通过 commits API 或失败 run 的 `ci-gate-result-*` artifact 展开）并以该 run 的失败 job 为证据；只接受可修家族（`pre-commit`、`unit-test`/`cpu-ut`、`end-to-end-test`/`end-to-end-test-upstream`）的失败 job，gate 级报错（无失败 suite，如审批/标签/标题）或只有其他 job（`codeql`、`prepare`、`select-tests`、csrc cache、suite publisher）的则会跳过，继续按时间倒序查 bot `/ci run` accepted 评论里的历史 PR head（`**Commit**: <sha>`，最多 5 个）的 `ci-*` 失败 status 找最近一个可修失败（`evidence_source=previous_ci_run`），都找不到才 no-op；`head_sha`（apply 基线、writeback lease）仍保持为当前 head，`scan.json` 记录 `evidence_head_sha`/`evidence_source`/`evidence_run_ids`/`evidence_suites`，PR 评论写明两个 head，`build_fix_prompt` 提醒 agent 先核对当前树、不要回退中间 commit 的修复。当前 head 有 pending `ci-*` status 时仍走原等待逻辑，已有已结算结论（绿或失败）时不回退旧证据。`fix-apply` 下载证据，在 fork 检出（round 2 从上一轮验证分支继续，上下文经 git 历史传递）跑一轮 agent；CI 配置快照/回滚、ruff gate + 仓库 pre-commit hooks 本地镜像 CI 校验、agent 不提交不推送；结果推到 fork 的 `main2main/fix/{pr}/r{round}` 验证分支（PR head 不动），失败目标经仓库自身 `select_tests.py` 路由（UT→CPU 组、E2E→归属硬件）。`verify`（workflow 侧）按失败涉及的 vLLM 版本矩阵调用 `_selected_tests.yaml`。`fix-writeback` 在验证绿（或 pre-commit-only 场景的 `skipped`）时 `--force-with-lease` 写回 PR head、回写 fork baseline、评论 `/ci run` 重新触发 CI；失败时只报告并 dispatch 恰好一轮重试（round 上限 2；dispatch payload 的输入名与工作流声明逐字一致，round 2 用 `source-run-id` 指向失败验证 run）。验证分支的检查名即 `_selected_tests.yaml` 的内层 job 名，vLLM 版本从 job 日志的 vllm checkout 行与 artifact 名双通道提取。
- **baseline 回写**：`--rebase` / `--resolve-review` / `--fix` 成功推送后，把分支 `--force-with-lease` 回写到 fork 的 `main2main_baseline`（与 `pr_ci_monitor` 同理：让次日日跑继承修复而不是重演同一冲突）。带级别守卫——仅当分支的 vLLM 同步级别（解析分支上 `main2main: sync vllm upstream (old...new)` 标记）≥ baseline 当前级别才覆盖：相等直接写，不等时由 vLLM 的 compare API 判定（`ahead` 才写），在飞的旧 PR 任务或已被新日跑取代的 PR 都不会把 baseline 拉回去；fetch/push 失败只记日志，不影响已推上 PR 的修复。
- **env 契约**：`GH_TOKEN`（api）、`MAIN2MAIN_PUSH_TOKEN`（仅 git push 用）、`MAIN2MAIN_MODEL`、`MAIN2MAIN_GIT_NAME`/`MAIN2MAIN_GIT_EMAIL`。

---

## 生态闭环（vllm-report）

Flow 的运行效果与 [vllm-report](https://github.com/vllm-ascend/vllm-report) 的每日刷新任务（`daily_refresh.sh`）互相加强：

```
main2main run → adapter 适配 → push PR → PR CI
                                          ↓
                        daily_refresh step 10: track_pr_ci（最近 7 天 PR）
                        → pr_ci_results/<date>.json（失败 PR 的最深层异常）
                                          ↓
                        失败摘要转成 lessons → 写入 lessons/<date>.json
                                          ↓
                        下次 adapter 调 get_adaptation_lessons → 命中 → 一次做对
```

- **step 10 / track_pr_ci**：`gh` 搜索标题含 "adapt to vLLM main" 的 PR，拉取 CI check 结果，对失败 check 从日志提取最深异常（TypeError/ImportError/AttributeError/RuntimeError 等），写 JSON；支持 `--skip-track-pr-ci` 跳过。**lane 分类**：每个 check 按名称归入 vllm lane（`vllm@<40-hex>` = main pin、`vllm@vX.Y.Z` = release tag），record 带 `ci_class`（release-only/main/both/none）——release-only 失败指向 pinned-release 适配缺口（PR #16296 形态）而非主 lane 适配错误；checks 为空且 `mergeStateStatus=CONFLICTING` 记为 `blocked-conflicting`（无 merge ref，e2e 从未运行）而非无信号的 unknown。**去重**：已分析且 CI 结论与 lane 分类均未变的 PR 复用旧记录（`already_analyzed: true`），跳过日志拉取，把 5 分钟缩短到 ~1 分钟
- **lesson 命中**：adapter 的 MCP 调用是"经验复用 → 新教训 → 再复用"循环的关键一环。本仓库 `main2main_flow/scripts/utils/track_pr_ci.py` 与 vllm-report 的版本保持同步，方便在本仓库内维护/测试

---

## 工作区目录结构

每次运行都会在项目根目录下创建（或覆盖）`workspace/` 目录。运行完成后目录结构如下：

```
workspace/
├── detect.json                           # 检测结果：base/target commit 和 compat_tag
├── steps.json                            # 完整步骤计划
├── final_summary.md                      # PR body（Changes 表格）
├── final_target.patch                    # gate 后重新生成的累计 patch
├── final_status.json                     # 运行结果状态（status/steps_completed/old/new commit）
├── gate_final_patch                      # final quality gate 后重新生成的累计 patch（PR 描述事实来源）
├── repos/                                # 自动 clone 的仓库（仅在传入 GitHub URL 时存在）
│   ├── vllm/
│   ├── vllm-ascend/
│   ├── vllm-release/                     # pinned release tag 的 worktree（release-lane mypy/UT 校验用；initialize 时从 `.github/vllm-release-tag.commit` 构建）
│   └── vllm-report/                      # 知识库 + MCP server（每次运行重新 clone）
├── quality_gate/                         # final quality gate 产物（final_gate.patch、gate_e2e_result.json、gate_e2e_inherited.json、gate-e2e/tests/ 轮日志、gate-e2e-statics/）
└── steps/
    ├── step-1/
    │   ├── upstream.patch
    │   ├── changed_files.txt
    │   ├── upstream-fix-context.diff
    │   ├── pre_ci_check.json
    │   ├── analysis.md                   # adapter 的分析/修复过程记录
    │   ├── step_summary.md
    │   ├── step_target.patch
    │   ├── result.json                   # adapter 输出的结构化结果（status/files_touched）
    │   ├── opencode.log
    │   ├── opencode_raw.jsonl
    │   ├── opencode_stderr.log
    │   ├── adapter-qa.md
    │   ├── review.json
    │   ├── opencode_qa.log
    │   └── tests/
    │       ├── round-0-<slug>.log
    │       ├── round-0-<slug>-summary.json
    │       ├── round-0-result.json
    │       └── round-0-test-errors.txt
    ├── step-2/
    │   └── ...
    └── step-N/
        └── ...
```

每次运行开始时 `workspace/` 会被完全清空，因此如果需要保留上次运行的产物，请在运行前手动备份。

---

## AI Agent 参考文档

AI agent 在分析和适配过程中会参考项目内置的参考文档，这些文档编码了 vllm-ascend 适配工作的领域知识。文档位于 `main2main_flow/agents/`：

| 文件 | 角色 | 主要内容 |
|---|---|---|
| `adapter/SKILL.md` | adapter | 任务上下文、Rules、Guard 决策树、15 项完成前 checklist、Format rules、MCP PRIMARY 规则、fix mode 工作流、Output 规范 |
| `adapter/reference/adaptation-patterns.md` | adapter | 12 类上游变更模式的适配指引（constructor signature、new attribute、method signature change 等） |
| `adapter/reference/common-pitfalls.md` | adapter | 常见陷阱与修复（version guard 方向、import-not-found、[valid-type]、hit_length、Triton 参数、triton-ascend kernel 约束等）+ Additional QA-level checks + Fix mode workflow |
| `adapter/reference/code-structure-guide.md` | adapter | vllm-ascend 子系统静态映射表，仅 step-1 注入，用于代码定位 |
| `adapter/reference/upstream-contract-drift.md` | adapter | 上游契约漂移（接口改名/删除/变形）的标准适配套路：识别信号、读契约源头、建 old→new 映射、家族 grep、verify 循环（KV-Cache Layout Refactor 案例） |
| `adapter-qa/SKILL.md` | adapter-qa | 独立 reviewer 任务规范、输出 `review.json` 的 JSON shape |
| `adapter-qa/reference/review-lessons.md` | adapter-qa | Review 最佳实践 §1-8（带经典案例）+ §9 Pre-Submit Checklist |
| `description-fill/SKILL.md` | description-fill | 只读分析 role：为 PR 描述中未被 step_summary 归属的文件补齐上游变更分析 |

这些文档随着项目演进应当持续维护，当出现新的适配错误类型或发现 agent 存在分析盲区时，应将相关经验沉淀到对应文档中，以提升后续运行的适配准确率。
