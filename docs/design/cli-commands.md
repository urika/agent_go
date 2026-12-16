# agent_go CLI 命令参考

> 来源：AGENTS.md 拆分（2026-09-02）。完整命令清单从 AGENTS.md 迁出，AGENTS.md 只保留快速上手子集。

```bash
# Install
pip install -e .

export AGENT_GO_API_KEY="sk-ant-..."

# Run a task (also: python3 -m agent_go run, python3 agent_go.py run)
agent_go run <repo-path> '<task>'

# Headless with concurrency and remote push
agent_go run <repo-path> '<task>' --yes --parallel 3 --remote origin

# With explicit skills and agent type
agent_go run <repo-path> '<task>' --skill security-review --agent-type reviewer

# With verification loop and worktree preservation
agent_go run <repo-path> '<task>' --max-retries 5 --preserve-worktrees

# spec-to-test acceptance pipeline (ADR-012): draft acceptance tests -> human review inside
# the Plan confirmation gate -> freeze -> subtasks implement against the frozen oracle
agent_go run <repo-path> '<task>' --accept-tests                 # enable (config: spec_test.enabled)
agent_go run <repo-path> '<task>' --accept-tests --spec-gaps g.json   # S-1：规则覆盖缺口清单注入起草 prompt（注意力输入；不改安全门/人审门）
agent_go run <repo-path> '<task>' --accept-tests --spec docs/tasks/task-xxx.md
agent_go run <repo-path> '<task>' --no-accept-tests              # force disable

# With structured Task Spec (SDD input contract) — recommended for non-trivial tasks
agent_go spec template <repo-path> --output docs/tasks/task-xxx.md   # generate spec template
agent_go spec validate docs/tasks/task-xxx.md <repo-path>            # L1 admission gate
agent_go run <repo-path> --spec docs/tasks/task-xxx.md --yes         # run with spec
agent_go run <repo-path> --spec docs/tasks/task-xxx.md --force       # skip admission gate

# Auto git init for non-git target dir (local-only, no remote)
agent_go run <repo-path> '<task>' --auto-init

# Dirty working tree at run start: headless/--yes ABORTS (fail-safe) unless you pass one of:
#   --baseline    commit uncommitted changes as the baseline first (subtasks see correct HEAD)
#   --allow-dirty explicitly accept the risk (subtasks build from HEAD, won't see dirty changes)
# Orca-origin runs (AGENT_GO_ORIGIN starts with `orca`, ADR-027): --force / --allow-dirty / --baseline are
#   all refused, and so is a dirty working tree — the run exits with EX_USAGE before a task dir is created.
agent_go run <repo-path> '<task>' --yes --baseline

# Export subtask artifacts (worktree/__artifacts__/) to a directory before cleanup
agent_go run <repo-path> '<task>' --artifact-dir ~/Desktop/reports

# With custom config file
agent_go --config /path/to/config.json run <repo-path> '<task>'

# Resume an interrupted task
agent_go resume <task-id>

# Rebuild meta.json after a SIGKILL / abnormal interruption
agent_go recover <task-id>
agent_go recover <task-id> --dry-run    # scan only, don't update meta.json

# Inspect preserved worktrees after failed task
agent_go inspect <task-id>
agent_go inspect <task-id> --all    # show all subtasks
agent_go inspect <task-id> --json   # machine-readable

# Aggregate result review (M7): per-file diff summary + approve/reject
agent_go review --task <task-id>
agent_go review --task <task-id> --deep          # independent-model per-subtask analysis
agent_go review --task <task-id> --approve       # or --reject / --changes-requested

# Plan version history
agent_go plan-history <task-id>
agent_go plan-diff <task-id> --v1 1 --v2 2

# Execution replay (timeline visualization)
agent_go replay <task-id>
agent_go replay <task-id> --json
# 输出末尾附「瓶颈分析」小节：关键路径（逐波取最长子任务，wave 升序）、总 wall、idle_ratio 与 top3 耗时子任务；--json 时以末行 bottlenecks 键输出；数据不足时 fail-open 返回空结构

# Checkpoint management (worktree file snapshots)
agent_go checkpoint list <task-id>
agent_go checkpoint restore <task-id> --name <sub-id> [--target <dir>]
agent_go checkpoint delete <task-id> --name <sub-id>

# SDD governance / delivery (M1.2/M2.5): traceability matrix, deviations, manual merge
agent_go governance [--json]                      # spec/architecture compliance traceability
agent_go deviation [task-id] [--json]             # spec/architecture/acceptance deviation records
agent_go merge <task-id> [--push] [--remote origin]   # merge delivery branch into target
# 批准守卫（ADR-027 D4）：进程环境 AGENT_GO_ORIGIN 以 orca 开头时，review --approve 与 merge 被拒（EX_USAGE）——
#   批准须由人在 Web 台，或在没有来源标记的终端里完成；--changes-requested / --reject 不受限。
agent_go migrate failure-metadata [--apply]       # migrate historical task metadata

# Global Problem records (M5/B4+H3): cross-task failure memory — 「越用越聪明」查询入口
agent_go problems                               # 列出全部 Problem（按出现次数降序，含休眠/解法摘要）
agent_go problems --aggregate                   # 聚合分析（状态分布/复发数/top 失败模式）
agent_go problems --only <problem-id>           # 单个详情（生命周期/根因/历史解法/复发重开）
agent_go problems --json                        # 机器可读
agent_go trust                                  # #49 信任指标（阶段 D 放行门）：审查后修改率/交付后返工率/复发可见率/盲区命中率
agent_go trust --json                           # 机器可读；--all 含 bench 任务（默认真实任务口径）
agent_go trust --window N                       # 观察窗口：最近 N 个任务（D-0 口径，默认 30；0=不限）

# MCP server (JSON-RPC 2.0 over stdio, or HTTP/SSE)
agent_go mcp
agent_go mcp --http --host 127.0.0.1 --port 8090   # HTTP transport: POST /mcp + GET /mcp (SSE) + GET /health
AGENT_GO_MCP_HTTP_TOKEN=xxx agent_go mcp --http   # 启用 Bearer token 鉴权

# Monitor running tasks
agent_go status --watch

# Model benchmark / cross-judgment / evaluation / gate
agent_go eval bench --tasks eval_suite/ --candidate-models M1,M2 --repeat 3   # 启动前探测实际后端+校验定价（S12）
agent_go eval bench --suite golden                 # 预设套件: smoke/core/decision/stress/golden/phaseD
agent_go eval acceptance [--window-days 30] [--json]   # spec-to-test 四项口径聚合（ADR-012）
agent_go eval bench --with-delivery                # 本地交付 merge 闭合 accepted_delivery 判定（不推进 target 引用）
agent_go eval bench --source-batch results_v2      # 批次标识（跨批次追溯）
agent_go eval bench --worker-backend opencode --fork-retry   # ADR-010 阶段3 fork-retry A/B 注入臂（修复重试续跑 backend 会话；对照臂不加）
agent_go eval bench --timeout-margin 1.5            # B2 复测前置②：动态 timeout 余量倍数（默认 1.0＝现状；写入每条 record，不同余量批次禁止混比）
agent_go merge <task-id> --strategy ff-only          # D2：交付 merge 策略（默认取 config.delivery.merge_strategy，兜底 no-ff＝现状；ff-only 不可快进即中止）
agent_go issues sync                                 # M5 后续：Problem→GitHub issue 同步（默认 dry-run 预览；--yes 才创建/评论/关闭；--limit/--task/--include-evidence）
agent_go run <repo> '<task>' --track-issues          # 单次运行开启 issue 联动（只同步本次任务触达的 Problem；默认关）
agent_go kanban decompose -r '做一个用户中心系统' --repo <repo> [--stage brainstorm] [--auto-create] [--json]
agent_go kanban decompose --file requirements.md --auto-create
agent_go kanban batch --limit 3                      # §7.13：本地后台队列串行批跑 implementation 列卡片（默认 dry-run；--yes 启动；--cards/--automation/--keep-going；卡片 spec_path 会作为 --spec 传入）
agent_go eval baseline --candidate-models M1,M2    # 对照基线：claude -p 裸跑（不走 harness）
agent_go eval models --results eval_suite/results.jsonl
agent_go eval cost-baseline --results eval_suite/results_v3.jsonl,eval_suite/results_v4_calib.jsonl
agent_go eval judge --results eval_suite/results.jsonl --judge-models M1,M2
agent_go eval judge --judge-subcommand calibrate --llm-scores ... --human-scores ...
agent_go eval calibrate-difficulty --results eval_suite/results.jsonl            # dry-run
agent_go eval calibrate-difficulty --results eval_suite/results.jsonl --apply     # 写回任务 YAML difficulty
agent_go eval metric-freeze --results eval_suite/results.jsonl                   # 可复现 Metric Freeze 报告
agent_go eval batch-manifest                                                    # 批次基线 manifest（M0-10）
agent_go eval validate-schema --results eval_suite/results.jsonl                # Bench schema 校验
agent_go eval gate --baseline 0.05
agent_go eval gate --check-regression --update-baseline

# PR / CI workflow generation / cache / router / skills / agents / config
agent_go pr <task-id> --push
agent_go ci --dry-run
agent_go cache stats
agent_go router show
agent_go router set-role <role> --provider <p> --model <m> --base-url <url>
agent_go router recommend [--results FILE] [--apply] [--force]   # 基于 bench 结果推荐 router.roles + worker_models
agent_go models list                          # 列出模型池（models.json registry）
agent_go models add <id> --provider <p> --base-url <url> [--thinking] [--json-loose] [--tco $] [--tags ...]  # 注册新模型（零代码接入）
agent_go model status                         # 本地模型状态（只读：代理/后端/模型/metrics；设计 local-model-management-design）
agent_go model list                           # 本地档位清单（configs/*.conf，含当前激活标记）
agent_go model current                        # 配置档（active.conf）vs 运行档（代理 active_profile）
agent_go model diagnose [--json]              # 六级别诊断 + 建议命令（exit 0=healthy，1=其余级别）
# 以上需 config.local_model_manager.enabled=true；未启用时明确报错，run 流程零影响
agent_go skills list
agent_go skills show <name> [--json]
agent_go skills resolve <name>                 # trace a Skill's symlink resolution chain
agent_go agents
agent_go config                          # 查看当前生效配置
agent_go config local [--url ...]        # 一键生成并激活纯本地 profile（探测代理 + 备份）
agent_go config cloud                    # 恢复云端配置（备份保留）
agent_go config status                   # 当前模式 + plan/worker/evaluator/代理健康检查

# List / show / clean
agent_go list
agent_go show <task-id>
agent_go clean                        # 清理全部任务数据
agent_go clean --older-than 7         # 只清理早于 7 天前的任务（保留期）
agent_go clean --fixture-worktrees    # 只清理 eval_suite/fixtures/ 下失效 worktree 注册（ISSUE-38）

# Web 操作台（观测 + 处置：任务启动/恢复/取消/清理/审批/合并/PR + 验收测试人审与观测（spec-to-test）
#            + 配置中心 local⇄cloud + 健康检查 + 🗂 看板任务管理）
agent_go web --host 127.0.0.1 --port 8091   # 打开 http://127.0.0.1:8091
agent_go web --token xxx                     # admin Bearer token
agent_go web --viewer-token yyy              # viewer 只读 token（写操作 403）

# Spec（含 Spec-Anchored 证据与修订）
agent_go spec validate <spec> <repo> --spec-mode anchored  # 锚定准入（AC 语法 + in-scope）
agent_go spec check --task <id> --ac AC-001 --note "…"     # 写人工完成证明（commit 取冻结交付 SHA）
agent_go spec revise --task <id> --spec <new-spec>         # 新快照，旧证据失效、状态回到待重验

# 偏差决议（追加事件；同一偏差取最后一条）
agent_go deviation resolve --task <id> --deviation <dev-id> \
  --decision approve|modify_spec|reject|rework|superseded --note "…"

# 规则集管线（rule_set.py 桥接为一等子命令组）
agent_go rules list [--json]                 # 列出全部规则
agent_go rules show <rule_id>                # 显示规则详情
agent_go rules validate [--file PATH]        # 校验规则文件
agent_go rules replay --states-file PATH     # 对历史状态重放规则
agent_go rules promote <rule_id> --yes       # 提升 shadow 规则为 active

# ─── 注册器模式子命令（commands/ 插件目录自动发现，零 cli.py 修改）───
# 新增子命令：在 agent_go/commands/ 创建 .py 文件并实现 register(subparsers, dispatch_map)。
# 自动被 _discover_subcommands() 发现注册——不需要修改 cli.py（消除自引用接线缺口）。
agent_go hello [--name NAME]                 # 演示插件（commands/hello.py）
agent_go doctor [--json]                     # 环境自检（commands/doctor.py）：五项——config.json 结构与必填键
                                             #   plan_api.base_url／git 可用且在工作树内（两项硬项）；orca 可用性（软项，
                                             #   unavailable 不影响退出码）；effects 队列 pending（信息项，fail-open）；
                                             #   AGENT_GO_DIR 磁盘剩余 <2GB 告警（硬项语义，告警即失败）；硬项全过退出码 0，
                                             #   任一硬项失败退出码 1；--json 机器可读
agent_go kanban-audit [--json] [--tasks-dir DIR]   # 看板审计（commands/kanban_audit.py）：逐卡核对
                                             #   看板（~/.agent_go/kanban.json）与任务目录/交付分支一致性，
                                             #   输出四类清单——orphans（repo/task 目录缺失）、mismatched
                                             #   （status 不一致）、stale（delivery 分支缺失/meta 不可读）、
                                             #   ok（一致）；只读信息项，退出码恒为 0；--json 机器可读，
                                             #   --tasks-dir 覆盖默认任务根目录（~/.agent_go）
agent_go cost-weekly [--tasks-dir DIR] [--weeks N] [--json] [--markdown]
                                          # 任务成本周报（commands/cost_weekly.py）：扫
                                          #   ~/.agent_go（或 --tasks-dir）下 task-*/metering.jsonl，
                                          #   按 ISO 周聚合任务数/planner与worker调用/输入输出 tokens/
                                          #   云与本地成本（actual_model 命中 local_model_cost 键=本地）；
                                          #   ts 缺失行计入 unknown 周；默认 Markdown 周倒序表格，
                                          #   --json 机器可读，--weeks N 只显示最近 N 周；全链 fail-open
agent_go closure validate <task-id> [--json]   # 校验 ~/.agent_go/<task-id>/closure.json（commands/closure.py）
agent_go closure scan [--json]                 # 遍历 AGENT_GO_DIR 下全部 task-* 目录，统计缺失/损坏/合法三态
agent_go closure schema [--json]              # 输出 closure/v1 schema 描述（必填/可选字段与备注）
                                             #   closure/v1 字段约定：goal（str）与 commits（list）必填，
                                             #   side_effects／root_cause／unfinished 可选；坏 JSON、缺键、
                                             #   非 dict 均走错误清单路径（state=corrupt/invalid，逐条列出），
                                             #   不抛异常给用户；校验失败退出码 1，--json 输出机读结果
agent_go review-ledger [--since YYYY-MM-DD] [--format json|md]   # 人审决策台账（commands/review_ledger.py）：只读扫描
                                             #   AGENT_GO_DIR 各任务的 review 决策事件（events.jsonl，review.json 兜底），
                                             #   聚合 approve/reject/changes-requested 计数、按决策人分布；
                                             #   pending_tasks=有 delivery 分支但尚无 review 决策的任务数；
                                             #   默认窄口径：仅统计任务目录 created 在最近 30 天内的任务；
                                             #   --all 保留全量口径（不做 30 天过滤）；
                                             #   avg_decision_minutes=决策事件平均间隔（分钟）；
                                             #   --since 过滤该日期（UTC 零点）之前的决策事件，无时间戳的事件保留；
                                             #   --format md 人类可读（默认）／json 机读；--since 日期非法退出码 1；
                                             #   只读命令，不修改任何状态
agent_go contracts export <events|exit-codes|pricing> [--json]   # 契约导出（commands/contracts.py）：
                                             #   events → event_contracts.export_event_vocabulary；
                                             #   exit-codes → exit_code_contracts.export_exit_codes；
                                             #   pricing → pricing_contracts.export_pricing_snapshot；
                                             #   默认落盘 eval_suite/contracts/ 下既有约定的 *.json 路径，
                                             #   --json 将契约 JSON 打到 stdout（不落盘）
# 注：事件契约导出（agent_go/event_contracts.py）也可不经 CLI 消费——skip-if-missing 守卫直接
#   import 该模块消费；如需重新导出契约文件，可用 contracts export 或按其模块 docstring 内的命令执行。

# ─── Orca 交互面整合（ADR-027，默认关；commands/orca.py）───
agent_go orca project --task <task-id> [--dry-run] [--json]   # 按 stage 与计数重算该任务的 Orca 卡片字段
                                                              #   （评论／看板状态／未读）。写 Orca 需要 orca.enabled=true；
                                                              #   --dry-run 只算不写，也不调用 orca
agent_go orca metrics [--task <task-id>] [--json]             # 人工介入时长、超时取消数、投递成功率、投影延迟
                                                              #   （单列，不与 Accepted Delivery 并读；由 events.jsonl 派生）
agent_go orca smoke [--repo <path>] [--json]                  # 命令面冒烟：只读，只打本机 Orca（版本、旗标、卡片编号解析）
agent_go orca precheck [--json]                               # 冻结预检（D6）：swe-eval 在批跑／引擎有流量／fixture
                                                              #   不干净，任一成立即非零退出；可直接作 automation 的 --precheck
agent_go orca submit --pack <name> --repo <path> [--dry-run] [--json]
                                                              # 通道一（D6）：再跑一次预检，经看板建卡（automation=manual，
                                                              #   带 origin=orca:submit 与 pack），由人在 Web 台派发；需 inbound_enabled
agent_go orca adopt --task <task-id> [--sub <id>] [--prompt <text>] [--json]
                                                              # 接管（D7）：只对带 .preserved 的现场；先问 Orca 能否解析、
                                                              #   清理规则是否保留；写 .adopted，打印启动命令（不替人拉起）
agent_go orca release --task <task-id> [--sub <id>] [--json]  # 解除 .adopted；之后 clean 才会清这个任务
agent_go orca template --pack <name> --repo <path> [--run-id <id>] [--task <text>] [--json]
                                                              # 通道二（D6）环境模板：settings 的 env 块、提示词、预检与自检命令
agent_go orca selfcheck [--model <id>] [--json]                # 启动自检：核对代理回 X-Proxy-Route-Target: local_forced
agent_go effects list|drain|dead [--limit N] [--json]         # 持久副作用队列（ADR-023）：Orca 投影依赖它补投
```

**`orca submit` 建的卡与来源传播（ADR-027 D6）**：卡片新增两个可选字段 `origin` 与 `pack`（建卡时写入，
不可后改）。三条派发路径都把 `origin` 注入子进程环境、把 `pack` 变成 `--pack`：Web 看板派发、
`kanban batch`、`kanban orchestrate`。来源以 `orca` 开头的卡在 `kanban batch` 里强制
`--confirm-mode web`，不在批跑里无人值守直跑。旧卡片没有这两个字段，派发与整合前一致。
```
