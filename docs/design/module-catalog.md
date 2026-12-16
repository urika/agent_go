# agent_go 模块职责目录

> 状态：As-Built 模块映射
> 更新日期：2026-12-14（新增 commands/doctor.py：环境自检子命令〔五项自检：config.json 结构与必填键 plan_api.base_url／git 可用＋在工作树内＝硬项；orca 可用性＝软项（unavailable 不影响退出码）；effects 队列 pending＝信息项（fail-open）；AGENT_GO_DIR 磁盘剩余 <2GB 告警＝硬项语义告警即失败；硬项全过 EX_OK=0、任一硬项失败 EX_ERROR=1；--json 机器可读〕＋agents.py 增角色卡章程字段 version/updated〔可选；缺失/非字符串容错归一空串，内置卡恒空〕与 list_agent_types() 条目 charter 标记〔缺 version → missing-version，仅用户卡版本治理〕）＋前次 2026-12-13（新增 orca_bridge.py：Orca 交互面整合 ORC-1／ORC-2〔ADR-027：出站单向投影到 Orca 卡片（评论／看板状态／未读，选择器 `id:<repoId>::<path>`，显式 `--environment local`，单次命令 15 秒超时）、人工门事件 on_gate 与 events.jsonl 留痕 gate_raised／gate_cleared／gate_timeout、停靠超时可配（behavior.web_confirm_timeout_sec／orca.gate_timeout_sec）与 Web 台探测、重放 `orca project`、链接回投、三项度量 `orca metrics`、命令面冒烟 `orca smoke`、三道批准闸（MCP 只读暴露面／CLI 批准拒绝／Web 写操作鉴权）、来源标记 AGENT_GO_ORIGIN → meta.origin 与责任登记 initiator、run 准入；三个开关默认全关〕＋commands/orca.py：`orca project|metrics|smoke` 子命令组；notify.py 增 on_gate 事件、orca 通道类型、出站信封 projection/v1 与 command 配方的 {payload_file}；web_confirm.py 增 on_gate 回调与 park_context；effects.py 修 drain 把 effects 段而非完整配置传给处理器的缺陷并增 Discard；web_server.py 增 60 秒定时补投（仅投影与持久队列都开时）；web_handler.py 整合启用时开放模式的写操作返回 403；同批 ORC-3：新增 orca_inbound.py〔预检／submit 建卡／adopt／release／template／selfcheck；run 准入对 orca:auto 再跑预检、worker 对 Orca 来源加 X-Proxy-Route-To: local（FR-A21 限定版）、看板卡新增 origin／pack 并随三条派发路径传递、clean 跳过 .adopted〕；前次 2026-11-15：新增 supply_consumer.py：跨仓资产供给消费 I-7〔ADR-024：只读 swe-eval 三件套投影（wiki-cards.jsonl/typology.json/registry.yaml）＋三过滤 approved∧非 stale∧facet → executor 注入 TASK.md「供给参考」段，全链 fail-open 默认关〕；前次 2026-11-01：新增 effects.py：持久副作用队列 P0〔ADR-023：SQLite effects.sqlite3，kind+key 幂等/seq 保序/generation 防覆盖/指数退避/dead；notify 接线 + run/resume 启动补投 + `effects list|drain|dead`，默认关〕＋stage.py：Ticket 阶段派生与结构化 attention P2〔ADR-023：首匹配表 person/*/working/idle/ended，不写第二份状态；status.task_stage/cmd_show/web_data 暴露〕＋triggers.py 增 accept_mode 三档 P1〔auto 默认/observe 只记决策不建卡/off 跳过，非法值 fail-safe 落 observe〕；前次 2026-10-31：新增 instance_history.py：实例历史卡 FR-A11/I-4〔ADR-022：spec 元数据 instance_id 绑定 → cli 自动启用 → executor 在 TASK.md「## Spec 约束」后注入同实例跨批评测史，读 swe-eval instance-archive（instance_event/v1，D9 文件路径即接口）；全链 fail-open 默认关，状态 implemented（有单测）〕；前次 2026-10-27：新增 issue_link_gitlab.py：GitLab 工单联动 T-C2/ENT-4（issue_link._issue_sync_entrypoint 按 issues.platform 分派，同 ADR-015 纪律默认关）＋新增 watchdog_v2.py：U3 无进展加固纯函数层〔ADR-019〕＋dual_verify.py：U4 双验证事后独立复核 harness〔默认不进主链路〕；前次 2026-10-26：新增 packs.py 场景包内核 ENT-7（--pack 已接线，真实业务包留待 U6）＋triggers.py 事件触发器内核 ENT-4（triggers check 已接线，规则缺省即关）＋problems/decision_log 增 owner/expires_at 治理字段（ENT-5a）＋tools/wiki_harvest.py 收割器（ENT-5b，vault ~/APP/agent_go-wiki）；前次：2026-10-21 新增 codex_backend/openhands_backend：阶段十五 U1 worker 锦标赛臂（spec task-worker-tournament-harness-20261021，默认关）；前次：2026-10-05 新增 issue_link.py：Problem↔issue 联动（ADR-015，默认关）＋batch_runner.py：看板串行批跑；前次：local_model.py：本地模型生命周期 P0 只读管理面；前次：rule_set.py：规则集管线 P0（概念设计 rule-set-pipeline-design §7，零 runtime 接入）；前次：B16 spec_test.py：spec-to-test 验收测试管线（ADR-012）；再前次：2026-09-05 ISSUE-55 web_server.py 拆分为 web_data/web_ops/web_kanban/web_handler/web_frontend + 组合层；B8 dsh_backend + ADR-010 阶段 1 harvest_trajectory 钩子；B7 zcode_backend + B6 opencode_backend + B4 声明式 backend 路由 + B3 pi_backend + B2 AgentLoop 加固）

| 模块 | 主要职责 | 关键输出 |
|---|---|---|
| `cli.py` | CLI 命令、参数和运行入口 | task/meta/命令结果 |
| `api.py` | LLM API、Plan、降级和缓存 | Plan JSON |
| `ui.py` | Plan/子任务确认和交互 | confirmed plan/tasks |
| `planning.py` | 计划检查（validate_plan_quality 确定性预检：scope/依赖/覆盖/G6 过度分解/G8 验证文件归属〔ISSUE-64：认 depends_on 直接/传递上游〕＋repair_verification_mismatch 确定性补 depends_on）、难度和耗时预估 | warnings/estimate |
| `pipeline.py` | DAG wave、并发（含 T09 本地模型限流串行）、生命周期和清理 | meta/results |
| `executor.py` | 单子任务 worktree、Claude、验证和 commit | result/commit/tag |
| `subtask.py` | Claude headless、watchdog、进程控制 | subprocess result/metering |
| `delivery.py` | delivery branch 创建与 commit 汇总、Accepted Delivery 判定、mergeability 预检 | delivery branch / delivery result |
| `governance.py` | M1.4 SDD 治理：spec requirement 提取、架构审查决策、traceability_matrix / architecture_compliance | governance report |
| `recover.py` | 从 worktree 重建中断状态 | recovered meta |
| `git_utils.py` | Git 仓库、worktree 和 gc 操作 | Git operation result |
| `failure.py` | 失败分类和 kill reason 映射 | failure class |
| `config.py` | 配置、日志和计量写入 | config/metering |
| `metrics.py` | 运行时指标和成本计算 | metrics |
| `bench.py` | Bench 编排和单任务结果采集 | results JSONL |
| `bench_schema.py` | Bench record schema 校验 | valid/invalid record |
| `batch_governance.py` | Bench source batch 和 manifest | batch metadata |
| `metric_report.py` | 产品指标汇总 | Accepted Delivery report |
| `cross_judge.py` | 交叉评判和人工校准 | judge scores |
| `evaluator.py` | 语义评估和失败摘要 | semantic result |
| `router.py` | 角色和 provider 路由 | routed model |
| `pricing.py` | 模型价格和档位 | price/tier |
| `mcp_server.py` | 对外 MCP Server | MCP tools/resources |
| `mcp_client.py` | 消费外部 MCP 工具（T08 代理工具模式：单代理工具动态发现 / 全量注入可配） | MCP tool calls |
| `artifacts.py` | 产物收集和导出 | artifact manifest |
| `checkpoint.py` | worktree 快照和恢复 | snapshot |
| `notify.py` | 多通道事件通知（desktop / webhook / command / IM 适配器）；ADR-027：人工门事件 `on_gate`（只投给显式列了它的通道）、通道类型 `orca`（只挑投影的事件）、出站信封 `projection/v1` 与 command 配方的 `{payload_file}`；Orca 投影经 effects 时单独成 kind `orca` | notification events |
| `goal_injector.py` | 在 worktree 内注入 Claude Code `/goal` Stop Hook | goal hook config |
| `role_skill_map.py` | Config-driven 规则匹配：keywords / file patterns / agent type → skills | matched skills |
| `agents.py` | Agent 类型定义（developer/architect/reviewer/tester）的 Claude 配置；角色卡章程字段 version/updated（可选，容错读取归一空串，内置卡恒空），list_agent_types() 条目增 charter 标记（ok／missing-version） | agent config |
| `skills.py` | Skill 加载器：解析 YAML frontmatter + Markdown body 的 SKILL.md | rendered skills |
| `spec.py` | Task Spec 解析与 L1 准入门禁：模板生成/校验/Plan 约束注入；Spec-Anchored 第一刀（模式解析/AC 语法/不可变快照/范围声明） | spec validation result |
| `spec_anchor.py` | Spec-Anchored 交付门（ADR-025 Accepted）：`load_anchor_facts` 读快照/AC 证据/偏差/决议；`spec_anchor_gate` 纯函数判定；`parse_delivery_evidence` / `record_delivery_evidence` 交付身份；`check_delivery_scope` 交付前范围 diff（fail-closed，对象缺失先定向 fetch，摘要写 events.jsonl）；`acceptance_manifest_drifted` 校验冻结验收件哈希并排除 restore/advisory 结果；不消费任何供给产物 | gate result / scope result / reasons |
| `anchor_commands.py` | Spec-Anchored 证据写入命令内核：`append_human_check`（AC 必须 human-check，commit 取冻结交付 SHA，actor 由 rbac 解析）、`append_deviation_resolution`（追加决议事件） | evidence / resolution record |
| `requirement_decompose.py` | 需求拆解服务（Web/CLI 共用）：复杂需求 → 3-8 个功能单元 → 每单元 Task Spec（~/.agent_go/specs/）+ 可选建卡；失败显式抛错 | units / specs / cards |
| `status.py` | Canonical 8 状态映射与 M0 任务状态判定 | canonical status |
| `stage.py` | Ticket 阶段派生 + 结构化 attention（P2/ADR-023）：从 meta 已存事实按首匹配表派生 `person/delivery|answer|review|blocked|failed` / `working` / `idle` / `ended`（不写第二份状态）；attention `{question, source, trigger, raised_at, cleared_at}` 只增不改，clear 打时间戳不删记录 | stage label / attention |
| `utils.py` | 共享工具：验证命令白名单/参考文档读取/commit 格式化/slugify | utility functions |
| `assessment.py` | 语义评估假阳性数据层：事件模型/持久化/假阳性率计算 | assessment events |
| `metadata_migration.py` | 历史任务元数据迁移工具（schema 升级/字段补齐） | migrated metadata |
| `eval.py` | 评估分析：quality / perf / cost (per-role) / reliability / UX + eval gate | eval report |
| `replay.py` | 执行回放时间线：从 meta/metering/results 重建可视化 | timeline (ASCII/JSON) |
| `events.py` | TaskEvent 最小词汇 + 每任务 append-only `events.jsonl`（ADR-010 阶段 2 编排级事件真源，fail-open/线程安全） | task events |
| `effects.py` | 持久副作用队列（P0/ADR-023，默认关）：SQLite `effects.sqlite3`，`kind+key` 幂等 upsert（seq 保序 / generation 防覆盖）、失败指数退避、dead 保留、ordered 保序阻塞；notify 接线 + run/resume 启动补投 + `effects list|drain|dead` 命令 | effect queue |
| `orca_bridge.py` | Orca 交互面整合（ADR-027，默认全关）：把任务状态单向投影到 Orca 仓库卡片（评论≤200 字符／看板状态／未读；`orca worktree set`，选择器 `id:<repoId>::<path>`，显式 `--environment local`，单次 15 秒超时，失败交 effects 重试）；人工门事件（两道停靠的进入／解除／超时、评审待审、失败、阻断）留痕 `events.jsonl` 并投 `on_gate`；停靠超时按来源取（默认 1800，Orca 来源默认 28800）与 Web 台探测；重放、链接回投、三项度量、命令面冒烟；三道批准闸、来源标记、run 准入。卡片字段只由 `card_fields` 决定，逐事件投影与重放共用 | orca projection / gates |
| `orca_inbound.py` | Orca 入站与接管（ADR-027 D6／D7／D10，ORC-3，默认关）：`precheck` 冻结预检（swe-eval 批跑三项／引擎日志／run_agent 进程／swe 会话／评测 fixture 干净，读不到的判据按「无法确认」处理；`orca:auto` 的运行在 `run` 内再跑一次并加 Web 台可达）；`submit` 通道一（预检→看板建 `automation=manual` 卡，带 `origin`／`pack`）；`adopt`／`release` 接管（只对 `.preserved`；先问 Orca 能否解析与清理规则是否保留；写 `.adopted`，打印启动命令，不替人拉起）；`template`／`selfcheck` 通道二（settings 的 env 块、每次渲染唯一的会话键 `orc<5hex>-<run_id>`、核对代理回的 `X-Proxy-Route-Target: local_forced`） | orca inbound / adopt |
| `responsibility_registry.py` | ENT-2 责任注册表首切片（ADR-017）：agent spawn 同步登记四元组（initiator/domain/permission_ref/escalation_path）以 `agent_spawn` 事件落 events 流 + 责任链人类终点校验（首切片 fail-open 标 `registry_missing`，ADR Accepted 后 fail-closed） | registry entries |
| `trajectory_signals.py` | 轨迹归因信号提取（ADR-010 阶段 3）：只读消费 trajectory/*.jsonl，提取 path_violations（ISSUE-58 隔离绕过）/repeated_edits/tool_errors 等；纯函数 fail-open，不改 pass/fail 判定 | trajectory signals |
| `agent_loop.py` | 自主 agent 循环（`--agent-loop`）：tool-use ReAct 直接 API 调用；B2 stuck 检测/no-progress 信号/explore 只读/scope advisory | loop result |
| `tool_executor.py` | Agent loop 工具注册和执行（Read/Write/Edit/Bash/Grep/Glob/View + 安全规则 + 只读模式） | tool results |
| `backends/` | 阶段十三 worker backend 抽象包：BaseBackend/BackendContext/SubtaskResult（base，含 ADR-010 harvest_trajectory 钩子 + 阶段 3 fork-retry 契约 resume_session/supports_fork_retry/load_resume_session）、BackendRegistry/resolve_backend_name（registry）、ClaudeBackend（claude_backend）、AgentLoopBackend（agent_loop_backend）、PiBackend（pi_backend，B3）、OpenCodeBackend（opencode_backend，B6，支持 fork-retry 会话续跑）、ZCodeBackend（zcode_backend，B7）、DSHBackend（dsh_backend，B8）、CodexBackend（codex_backend，阶段十五 U1：codex exec CLI 封装，宽容输出解析，仅显式选择）、OpenHandsBackend（openhands_backend，阶段十五 U1：自托管 OpenHands HTTP 适配（stdlib urllib），端点未配置 fail-fast 占位，仅显式选择）、修复路径分发 repair_timeout/run_repair（dispatch，含 fork_retry 会话注入） | SubtaskResult |
| `console.py` | 统一输出抽象层：quiet / verbose 模式，延迟默认绑定，表格渲染 | console output |
| `commands/` | 子命令插件目录（注册器模式，2026-10-27）：`_discover_subcommands()` 自动发现 `commands/*.py` 中的 `register(subparsers, _PLUGINS)` 并注册——新增子命令**零 cli.py 修改**（消除自引用接线缺口）；fail-open（插件损坏不阻断主 CLI）；`hello.py` 为演示插件 | plugin subcommands |
| `commands/orca.py` | `agent_go orca` 子命令组：出站 `project`（重放卡片字段，`--dry-run` 只算不写）／`metrics`（人工介入时长、超时取消数、投递成功率、投影延迟，单列）／`smoke`（命令面冒烟，只读）；入站与接管 `precheck`／`submit`／`adopt`／`release`／`template`／`selfcheck`（ORC-3，见 orca_inbound.py） | plugin subcommands |
| `commands/doctor.py` | `agent_go doctor` 环境自检（2026-12-14）：五项自检——config.json 结构与必填键 plan_api.base_url（硬）／git 可用＋在工作树内（硬）／orca 可用性（软，unavailable 不影响退出码）／effects 队列 pending（信息，fail-open）／AGENT_GO_DIR 磁盘剩余 <2GB 告警（硬语义，告警即失败）；硬项全过 EX_OK=0、任一失败 EX_ERROR=1；--json 机器可读 | plugin subcommands |
| `tui.py` | Curses 状态仪表盘：实时显示并发子任务进度 | TUI display |
| `workflow_gen.py` | GitHub Actions workflow 自动生成（`ci` 命令） | workflow YAML |
| `web_server.py` | Web 操作台组合/入口层（ISSUE-55 拆分后）：serve_web/main 入口 + 可 patch 叶子符号 + 全量 re-export（公共 API 不变） | HTTP JSON/HTML/SSE |
| `web_data.py` | Web 观测 GET 数据层：17+ api_* 纯函数、任务目录/id 校验、web_audit.jsonl 审计追加 | task/metrics JSON |
| `web_ops.py` | Web 写处置端点 mixin（WebOpsMixin）：do_POST/do_PUT/do_DELETE + run/resume/cancel/clean/review/merge/pr/confirm/notes/insight/config put | op result + audit |
| `web_kanban.py` | Web 看板切面：api_kanban 视图 + 任务状态快照缓存 + WebKanbanMixin（建卡/拆解/导入 spec/流转/归档/审批/派发/降级建议） | kanban JSON/cards |
| `web_handler.py` | Web 传输/鉴权/SSE：WebHandler = WebOpsMixin + BaseHTTPRequestHandler；token 模式 admin/viewer，trusted_header 模式经 rbac 四角色（admin/operator/approver/viewer）+ GET 路由 + SSE 事件流 | HTTP JSON/SSE |
| `web_frontend.py` | Web 单文件前端 SPA 模板（_SPA_HTML，无外部资源依赖） | HTML/JS |
| `lint.py` | AST 静态检查：可疑 Python 代码模式（如循环体截断） | lint warnings |
| `mcp_http.py` | MCP Server HTTP/SSE transport：POST /mcp + GET /mcp (SSE) + /health | HTTP response |
| `kanban.py` | 看板数据层：~/.agent_go/kanban.jsonl 单文件存储（mtime 缓存+原子写+锁），5 阶段列 × 3 类卡片，阶段流转 + reconcile_cards 惰性状态回流 | kanban board state |
| `profiles.py` | Profile 管理：local⇄cloud 一键切换（config local/cloud/status）、健康检查、本地 profile 模板生成 | active profile |
| `task_runner.py` | Web 子进程任务运行器：spawn agent_go --yes --json，meta.json 唯一事实源，SIGINT cancel | subprocess task run |
| `web_confirm.py` | Web 计划确认协议：pending/decision 文件协议 + 阻塞轮询，30min 超时自动取消；ADR-027：可选 `on_gate` 回调（停靠的进入／解除／超时三处触发）与 `park_context`（停靠文件附加字段），不传时行为逐字不变 | confirm decision |
| `knowledge.py` | C4 KnowledgeStore 注入臂：从 Problem/deviation/verify_state 提取历史经验注入 repair prompt（可开关/suppressed_ids+dormant 可淘汰/knowledge_injected 埋点）；KV-cache 稳定快照（resolve_repair_knowledge，knowledge.snapshot 默认开：首次非空知识块跨重试冻结复用，注入块置于 TASK.md 后稳定前缀位） | knowledge context |
| `knowledge_ab.py` | C4 A/B 判定分析器：两臂 pass_rate/ADR/$/AD 汇总 + 三门槛判定（ADR↑/成本不劣化/可淘汰）→ PRODUCTIZE/ROLLBACK | A/B verdict report |
| `problems.py` | 跨任务 Problem 实体（B4/H3）：三态+复发重开、半衰期 dormant、葬礼 resolution_summary、LLM 根因级 summarize_resolution、全局 problems.jsonl upsert | Problem records |
| `replan.py` | C3 局部重规划（F-VERIFY-6）：无进展触发一次 Plan 拆分建议（LLM+启发式兜底），最多一次/继承父预算 | replan suggestion |
| `deviation.py` | Spec/Architecture/acceptance 偏差记录：模型、持久化、聚合（M2.5） | deviation records |
| `models_registry.py` | 模型池 Model Registry：models.json 加载（mtime 缓存）+ ModelEntity + key_ref 解析（env/secret 不存明文） | model entities |
| `review_agent.py` | 只读独立审查 subagent：两阶段 review | review analysis |
| `diag.py` | llama-defender 诊断数据面客户端（R13-R16 消费侧）：session key/fail-open fetch/ledger/metrics/archive 封装 | diag payloads |
| `exit_codes.py` | 语义化进程退出码（CLI 工具可脚本化判断） | exit code |
| `evidence.py` | M6.1 证据物化层：immutable bench 批次聚合为 LLM 可推理证据包（evidence_hash 校验） | evidence package |
| `decision_log.py` | M6.2 决策记录：关键决策追加 decision_log.jsonl（evidence_refs 绑定 + actual 回填） | decision entries |
| `task_lock.py` | M5.2 任务级互斥锁：is_task_locked 前置探测 + TaskLock 上下文（merge 与 run/resume 互斥） | task lock |
| `task_report.py` | 任务统计报表生成器：只读聚合任务 JSONL（total/completed/tags_distribution，多形态+归一+容错） | stats report |
| `goal_policy.py` | Goal Loop 最终执行策略 resolver（goal-mechanism-design §3.3/§4） | goal policy |
| `spec_test.py` | spec-to-test 验收测试管线（ADR-012）：起草→清洗→冻结（sha256 manifest）→注入 worktree（先于 worker 提交）→verify 重放恢复；全链 fail-open，默认关 | 冻结验收 oracle |
| `local_model.py` | 本地模型生命周期管理 **P0 只读管理面**（设计 local-model-management-design §3/§4）：`agent_go model status/list/current/diagnose`——读 /api/status（契约 api_version=2）、/metrics、/v1/models 与 configs/*.conf，输出六级别诊断（healthy/starting/backend_down/proxy_down/model_drift/down）＋建议命令；**只读**（不 import subprocess、不写任何文件）、默认关（enabled=false 时命令报错）、fail-open；P1（start/stop/switch）/P2（repair＋pipeline 集成）/P3（web 监控）未落地 | 本地模型状态/诊断 |
| `issue_link.py` | Problem ↔ GitHub Issue 联动（ADR-015；M5 后续 A6 决策）：`issues.enabled` **默认关**，只有 `run --track-issues`／`issues sync --yes` 才外发；幂等三动作（create/comment/close，靠 `issue_synced` 漂移判定）；默认不外发本地 evidence 且对家目录/`.agent_go` 脱敏；gh 缺失/失败/超时一律 fail-open | Problem↔issue 同步 |
| `issue_link_gitlab.py` | Problem ↔ GitLab Issue 联动（T-C2，ENT-4；与 GitHub 侧同构）：`issues.platform=gitlab` 时经 `issue_link._issue_sync_entrypoint` 分派；同一 `issues.enabled` 开关（默认关）＋默认 dry-run；幂等三动作（create/note/close，`glab issue close` 无评论旗标→先 note 后 close）＋`glab issue list`（`-O/--output json`）title 前缀去重；`issues.gitlab_project` 必填（缺失整批跳过）；glab 缺失/失败/超时一律 fail-open；脱敏/正文复用 issue_link（import 不复制） | Problem↔issue 同步（GitLab） |
| `batch_runner.py` | 本地后台队列批量执行（roadmap §7.13 后续）：把看板当队列，按序**串行**跑 implementation/periodic 卡片（`--parallel 1`，避免本地后端/共享代理争用）；默认 dry-run，`--yes` 才启动；失败即停（`--keep-going` 可继续）；成功后卡片回流 operations；流转失败不回滚已跑任务 | 看板串行批跑 |
| `packs.py` | 场景包内核（ENT-7/U6，`--pack` 已接线 cmd_run）：内置 `eval_suite/packs/` + 用户 `~/.agent_go/packs/`（同名用户优先）；load/validate fail-closed（verification_commands 逐条过安全白名单）+ config_overlay 深合并（CLI 覆盖优先）+ spec_template 注入准入；真实业务包留待 U6 锦标赛数据反哺 | pack.json/深合并配置 |
| `triggers.py` | 事件触发器内核（ENT-4/C1，`triggers check` 已接线）：规则 `~/.agent_go/triggers.json` **缺省即关闭**；github_issue（gh 拉取按 number 去重）/interval（状态文件）/file_watch 三类 → kanban 公开 API 建卡（automation 默认 manual 沿用 W1 纪律）；**accept_mode auto|observe|off（P1/ADR-023，默认 auto）**：observe 只写 `triggers_decisions.jsonl`（would_accept + 拟建卡）不建卡，off 跳过，非法值 fail-safe 落 observe；单规则异常 fail-open，状态仅建卡/记录成功后原子回写 | triggers_state.json/triggers_decisions.jsonl/看板卡 |
| `watchdog_v2.py` | U3 watchdog v2 无进展加固**纯函数层**（ADR-019）：轮级 no-progress streak（连续 N 轮 diff_stat_hash 不变且 failure_pattern 相同 → `no_progress_confirmed`）＋ dup≥3 合成负反馈文本（点名重复命令+策略切换指示，注入 repair prompt）＋ tool_history pin（每轮验证命令 hash 列表，同命令 ≥3 次点名）；默认开、仅在有 base_commit（diff_stat_hash 可得）时激活；不终止不阻断不改状态机；旧格式 verify_state 加载 fail-open | streak/负反馈文本 |
| `dual_verify.py` | U4 双验证（roadmap §7.16）：**事后独立复核 harness，不进执行主链路**——对已完成任务取 ADR-012 冻结验收测试（sha256 完整性校验）在独立临时环境（复制候选代码＋覆盖回冻结版测试＋剥敏感 env＋ulimit）复跑，与 meta.json 主验证结论对比（`judge != candidate`：不消费 worker 自报验证输出）；命令安全门禁复用 `utils._is_safe_verification_command`（不安全拒执留痕）；verdict：agree_pass/agree_fail/disagree_pass（假成功嫌疑）/disagree_fail（假失败嫌疑）/oracle_absent（不算失败）/blocked（不可判不冒充一致）；`summarize` 聚合 false_success_rate（U6 放行门口径）；只读 meta.json，不 import executor/pipeline | 复核报告/分歧率 |
| `rule_set.py` | 规则集管线 P0（概念设计 rule-set-pipeline-design §7）：受限 DSL（AST 解析、禁 eval、三值 fail-open）＋清单 `~/.agent_go/rules/rules.jsonl`（frozen_sha256 校验＋promote 验证闸 holdout≥100）＋候选导入/生成（签名只收人工标签＝标签源闸①）＋历史样本离线复算报告（`holdout_sha` 可复算；`promote --report` 盖章验证）；**零 runtime 接入**（影子执行 `shadow_evaluate` 为 P1 接入点） | 规则清单/复算报告 |
| `instance_history.py` | 实例历史卡（FR-A11/I-4/ADR-022）：读 swe-eval instance-archive（instance_event/v1）渲染同实例跨批评测历史卡，executor 注入 TASK.md；绑定=spec 元数据 instance_id；全链 fail-open，默认关 | 历史卡文本 |
| `supply_consumer.py` | 跨仓资产供给消费（I-7/ADR-024）：只读 swe-eval 三件套投影（wiki-cards.jsonl / typology.json / registry.yaml），三过滤 approved∧非 stale∧facet（spec 元数据 `supply_facets`），渲染「供给参考」段（分型提示/validated 模式/卡指针）由 executor 注入 TASK.md；全链 fail-open，默认关 | 供给参考段文本 |

## 模块变更规则

- 新增核心模块必须更新本目录。
- 公共接口变更必须同步 `docs/spec.md`。
- 状态、数据契约或边界变更必须新增/更新 ADR。
- 实现状态必须区分 `implemented`、`tested`、`dogfooded`、`accepted`。

---

## 附录：模块详细职责（原 AGENTS.md Key Modules 表，2026-09-02 迁入）

| Module | Purpose |
|--------|---------|
| `cli.py` | CLI commands: run, resume, recover, list, show, status, pr, merge, config, clean, inspect, review, router, cache, eval, ci, skills, agents, spec, governance, deviation, problems, migrate, plan-history, plan-diff, replay, checkpoint, mcp, web |
| `api.py` | LLM API: generate_plan, call_api, decompose_fallback, plan cache |
| `ui.py` | Interactive prompts: confirm_plan, confirm_subtasks, plan_to_subtasks |
| `executor.py` | Core subtask runner: worktree create, skill load, claude spawn, verify loop |
| `pipeline.py` | Wave scheduler, concurrency, worktree preservation/cleanup, remote push, SIGINT |
| `subtask.py` | claude -p headless runner, git merge upstream, worker metering, difficulty env；goal watchdog（goal turn=验证循环轮数：Bash 命中 AGENT_GO_VERIFY_HINT token 交集≥2 才计数，hint 空回退全工具计数；GOAL_TIMEOUT 按难度缩放 ×1/1.5/2.5） |
| `notify.py` | Multi-channel event notification: desktop/webhook/command, IM adapters; P0/ADR-023: `effects.enabled=true` 时先入持久队列再投（崩溃后 run/resume 补投），关闭时走原内联路径；ADR-027: manual-gate event `on_gate` (only to channels that list it), channel type `orca` (event filter only), outbound envelope `projection/v1` and the `{payload_file}` recipe variable; the Orca projection is its own effects kind `orca` |
| `goal_injector.py` | /goal Stop Hook injection: .claude/settings.json + verify-goal.sh |
| `goal_policy.py` | Goal Loop final execution policy resolver (goal-mechanism-design §3.3/§4) |
| `spec_test.py` | Spec-to-test acceptance pipeline (ADR-012): draft → sanitize → freeze (sha256 manifest) → inject into worktree (committed before worker) → restore/replay before verify; fail-open, default off |
| `local_model.py` | Local model lifecycle **P0 read-only surface** (design §3/§4): `agent_go model status/list/current/diagnose` — reads /api/status (contract api_version=2), /metrics, /v1/models, configs/*.conf; six-level diagnosis + advice; **read-only** (no subprocess import, writes nothing), default off, fail-open; P1/P2/P3 not landed | local model status/diagnosis |
| `issue_link.py` | Problem ↔ GitHub issue linkage (ADR-015): **default off**; only `run --track-issues` or `issues sync --yes` writes out; idempotent create/comment/close via `issue_synced` drift; evidence omitted and home paths scrubbedby default; fail-open on gh errors | problem↔issue sync |
| `issue_link_gitlab.py` | Problem ↔ GitLab issue linkage (T-C2, ENT-4; isomorphic with GitHub side): dispatched by `issue_link._issue_sync_entrypoint` when `issues.platform=gitlab`; same `issues.enabled` gate (default off) + dry-run by default; idempotent create/note/close (`glab issue close` has no comment flag → note then close) plus title-prefix dedup via `glab issue list -O json`; `issues.gitlab_project` required; fail-open on glab errors; scrubbing/body reused from issue_link | problem↔issue sync (GitLab) |
| `batch_runner.py` | Local background batch queue (roadmap §7.13): drains kanban implementation/periodic cards **serially** (`--parallel 1`); dry-run by default, `--yes` to start; stop-on-failure (`--keep-going`); on success the card moves to operations; flow failures never roll back a finished task | serial kanban batch |
| `rule_set.py` | Rule-set pipeline P0 (concept design §7): restricted DSL (AST parse, no `eval`, three-valued fail-open) + manifest `~/.agent_go/rules/rules.jsonl` (frozen_sha256 verify, promote gate holdout≥100) + candidate import/generation (human labels only = gate ①) + offline replay report; **zero runtime integration** (`shadow_evaluate` is the P1 hook) |
| `git_utils.py` | Project analysis, worktree create/remove/prune, gc.auto control |
| `skills.py` | Skill loading, discovery, rendering (YAML frontmatter + Markdown), symlink resolution |
| `agents.py` | Agent type system: developer/architect/reviewer/tester; claude/greywall command; optional role-card charter fields version/updated (missing/non-string normalize to empty, builtin cards always empty); list_agent_types() entries carry a charter marker (ok / missing-version) |
| `role_skill_map.py` | Config-driven rule matching: keywords, file patterns, agent type |
| `router.py` | Role-aware model routing: planner/worker/reviewer, fallback + circuit breaker |
| `models_registry.py` | 模型池（① Model Registry）：models.json 加载（mtime 缓存）+ ModelEntity（endpoint/thinking/JSON 遵从/TCO/quality_tags）+ key_ref 解析（env/secret，不存明文） |
| `evaluator.py` | LLM semantic evaluation + failure summary for verification loop；策略注册表（`EvalStrategy`：default/visual/chain），config `evaluator.strategy` 路由 |
| `verify_chain.py` | AG-2 验证机械前置层（吸收 llama-defender verification_chain L1）：MechanicalGate 空/畸形 diff 零成本短路 + ChainEvalStrategy（机械闸→委托 default LLM 评估），opt-in `evaluator.strategy="chain"` |
| `llama_contracts.py` | AG-1 llama-defender 共享契约包（叶子模块）：SignalSnapshot + EscalationDecision（任务级语义），CONTRACT_VERSION=1 对齐；漂移检测 `tools/check_llama_contracts.py` |
| `metrics.py` | Data collection: timing/change stats, estimate_cost, aggregate_metering, trust metrics (#49 放行门：review/交付后返工率/复发可见率/盲区命中率), `compute_spec_mode_layers`（ADR-025 §2.8 锚定/非锚定分层指标，unknown 单列） |
| `config.py` | Config loading, logging, API key resolution, meter_event |
| `utils.py` | Commit formatting, slugify, shell safety, version detection, tool version probing |
| `spec.py` | Task Spec parsing + L1 admission review (S11-P0); Spec-Anchored slice-1 (mode/AC grammar/immutable snapshot/scope declaration) |
| `spec_anchor.py` | Spec-Anchored delivery gate (ADR-025): anchor facts loader + pure gate + delivery evidence validation + pre-delivery scope diff |
| `anchor_commands.py` | Spec-Anchored evidence writers: human-check AC evidence + deviation resolution events |
| `requirement_decompose.py` | Requirement → feature units → Task Specs (+ optional kanban cards), shared by web API and CLI |
| `delivery.py` | Task-level delivery contract (M1.2) |
| `governance.py` | SDD traceability matrix + architecture compliance (M1.4) |
| `deviation.py` | Spec/Architecture/acceptance deviation records: model, persistence, aggregation (M2.5) |
| `problems.py` | Cross-task Problem entity (B4/H3): 三态+复发重开, 半衰期(stale_after_days→dormant), 葬礼(resolution_summary), 全局 ~/.agent_go/problems.jsonl upsert；「越用越聪明」数据层；C4 葬礼回写（record_resolution：重试后成功回写「模式+解法」；summarize_resolution LLM 根因级总结，knowledge.resolution_llm 开关，fail-open 降级 diffstat 级） |
| `replan.py` | C3 局部重规划（F-VERIFY-6）：无进展触发一次 Plan 拆分建议（LLM+启发式兜底），最多一次/继承父预算/默认人工确认/不扩大任务图；AG-3 确定性决策层（`decide_escalation` 决策表 + `TaskCircuitBreaker` 熔断 + 幂等闸，agent 侧自有失败信号口径，输出 EscalationDecision 契约）；AG-4/5 reload 动作（task-context 证据包 + pin 锚点，task_context.enabled 默认关，fail-open 降级 split/retry） |
| `knowledge.py` | C4 KnowledgeStore A/B 注入臂：从 Problem/deviation/verify_state 提取历史经验注入 repair prompt（可开关/可淘汰/knowledge_injected 埋点）；KV-cache 稳定快照（resolve_repair_knowledge，knowledge.snapshot 默认开，C4 前置修订） |
| `status.py` | Canonical task state machine (M0-2, 8 states); P2/ADR-023: `task_stage(meta)` derives the ticket stage via `stage.py` without mutating meta |
| `stage.py` | Ticket stage derivation + structured attention (P2/ADR-023): first-match table `person/*` / `working` / `idle` / `ended` from stored facts; attention record `{question, source, trigger, raised_at, cleared_at}` (clear stamps, never deletes) |
| `effects.py` | Durable side-effect queue (P0/ADR-023, default off): SQLite `effects.sqlite3`, idempotent `(kind,key)` upsert (seq order preserved, generation guards overwrite), exponential backoff, dead-letter retention, ordered-kind blocking; notify wiring + run/resume recovery + `effects` CLI |
| `orca_bridge.py` | Orca interaction-surface integration (ADR-027, all switches default off): one-way projection of task state onto Orca repo cards (comment ≤200 chars / board status / unread; `orca worktree set`, selector `id:<repoId>::<path>`, explicit `--environment local`, 15 s per command, failures retried by effects); manual-gate events (both park gates raised / cleared / timed out, review pending, failed, blocked) traced to `events.jsonl` and emitted as `on_gate`; park timeout by origin (default 1800, Orca origin 28800) plus web-console probe; replay, link back-post, three metrics, command-surface smoke; three approval guards, origin marker, run admission. Card fields come only from `card_fields`, shared by per-event projection and replay |
| `orca_inbound.py` | Orca inbound and adoption (ADR-027 D6/D7/D10, ORC-3, default off): `precheck` freeze check (swe-eval batch state / batch lock / probe claims, engine log, `run_agent.py` process, active `swe` sessions, clean eval fixtures; an unreadable check counts as unknown and never passes; `orca:auto` runs re-run it inside `run` and additionally require the web console); `submit` channel one (precheck → kanban card with `automation=manual`, `origin`, `pack`); `adopt` / `release` (only `.preserved` worktrees; asks Orca whether the worktree resolves and whether cleanup keeps it; writes `.adopted`, prints the launch command, never launches for the human); `template` / `selfcheck` channel two (settings env block, per-render session key `orc<5hex>-<run_id>`, verifies the proxy returns `X-Proxy-Route-Target: local_forced`) | orca inbound / adopt |
| `commands/orca.py` | `agent_go orca` subcommands: `project` (replay card fields; `--dry-run` computes only) / `metrics` (human-intervention minutes, gate timeouts, projection success rate and latency, kept separate) / `smoke` (read-only command-surface smoke); inbound and adoption `precheck` / `submit` / `adopt` / `release` / `template` / `selfcheck` (ORC-3, see orca_inbound.py) |
| `commands/doctor.py` | `agent_go doctor` environment self-check: five checks — config.json structure with required `plan_api.base_url` (hard) / git available + inside a work tree (hard) / orca availability (soft, unavailable never affects the exit code) / effects queue pending count (info, fail-open) / free disk under AGENT_GO_DIR < 2 GB warns (hard semantics: warning fails); all hard checks pass → EX_OK, any hard failure → EX_ERROR; `--json` machine-readable |
| `exit_codes.py` | Semantic process exit codes for CLI tools |
| `failure.py` | Stable failure classes and policy (M0-3) |
| `eval.py` | Quality/perf/cost (per-role)/reliability/UX analysis + eval gate ($/pass baseline + regression) |
| `planning.py` | Plan quality checks (`validate_plan_quality` deterministic preflight incl. ISSUE-64 depends_on-aware verification-file check + `repair_verification_mismatch` deterministic depends_on backfill), difficulty and duration estimates |
| `pricing.py` | Model price table (52 models), MODEL_TIER, provider defaults |
| `replay.py` | Execution replay timeline: load meta/metering/results, ASCII/JSON visualization |
| `checkpoint.py` | Worktree file snapshot manager: take/restore/delete |
| `recover.py` | Rebuild meta.json from worktree state after SIGKILL/abnormal interruption |
| `metadata_migration.py` | Auditable failure-metadata migration for historical task dirs (`migrate failure-metadata`) |
| `mcp_server.py` | MCP server over stdio: 7 tools (run_task/resume_task/inspect_task/review_task/governance_task/list_tasks/cancel_task) + resources + prompts |
| `mcp_http.py` | MCP server HTTP/SSE transport: POST /mcp + GET /mcp (SSE) + GET /health, Bearer auth |
| `mcp_client.py` | MCP consumption layer: subtasks call external MCP tools, namespaced `mcp__{server}__{tool}`；T08 代理工具模式（默认）：agent_loop 注入单个 `mcp__proxy` 代理工具（op=list/describe/call 动态发现），`mcp_client.tool_mode=full` 回退全量 schema 注入 |
| `bench.py` | Model benchmark orchestrator: eval bench over eval_suite tasks；子进程强制 --no-goal（对照实验不引入 goal 变量，防 watchdog 误杀口径噪声）；语义判定取末次有效 verdict（verification_results 跨重试累积）；`plan_quality_blocked` 单列 kill_reason=plan_gate_blocked（不计能力失败） |
| `bench_schema.py` | Versioned Bench record schema + JSONL validator (M0-4) |
| `batch_governance.py` | Result batch governance + immutable baseline manifests (M0-10) |
| `metric_report.py` | Reproducible Metric Freeze report generation (M0-9) |
| `cross_judge.py` | Cross-model judgment matrix (self-bias prevention) + human calibration |
| `assessment.py` | False-positive evaluation data layer: AssessmentEvent model, persistence, aggregation |
| `artifacts.py` | Artifact export (S9-B): collect worktree/__artifacts__/ into --artifact-dir before cleanup |
| `diag.py` | llama-defender 诊断数据面客户端（R13-R16 消费侧 C1-C7）：session key 构造/截断口径、fail-open fetch、ledger/metrics/archive/ctx_config/props 封装 |
| `agent_loop.py` | Autonomous agent loop (--agent-loop): tool-use ReAct loop；B2 hardening: stuck 检测（连续重复调用先提醒后终止）/ no-progress 信号 / explore 只读模式 / scope advisory（files_hint 越界写入提示） |
| `tool_executor.py` | Tool registry for agent loop: Read/Write/Edit/Bash/Grep/Glob/View + bash safety rules + readonly mode |
| `backends/` | 阶段十三 worker backend 抽象包（B1/B2/B3/B4/B6/B7/B8）：base（BaseBackend/BackendContext/SubtaskResult + ADR-010 阶段 1 harvest_trajectory 可选钩子，默认 [] fail-open）、registry（BackendRegistry/resolve_backend_name，显式声明 + B4 by_type/by_difficulty 声明式路由）、claude_backend（claude -p/greywall，progress 开关）、agent_loop_backend（直接 API 路径）、pi_backend（B3：pi -p --mode json NDJSON 事件流解析 + 聚合计量 + 零产出错误映射，仅 headless）、opencode_backend（B6：opencode run --format json --auto——**2026-10-22 移除 --pure**（opencode v2.0.32 已删该 flag，传参即 USAGE exit 1）；step_finish 计量 + readonly 映射 plan agent + Go 挂起 hard_timeout 兜底，仅 headless）、zcode_backend（B7：ELECTRON_RUN_AS_NODE zcode.cjs --json --mode plan\|yolo，单 JSON 输出 + 模型由用户 config 决定无 per-run 标志，仅 headless）、dsh_backend（B8；**2026-10-22 适配 0.2.x**：优先本地 dsh 二进制 `dsh headless <task>`（npx 钉包 0.1.2 回退保留）；zai-glm provider 需 headless profile 显式携带 llm-pi-ai 适配器且 maxTokens≤131072（z.ai 硬限），cwd=worktree、positional task；非 readonly 注入 DSH_PERMISSION_MODE=danger-full-access、readonly 审批失败闭合天然只读；计量/轨迹读 session 日志（projectKey cwd 编码 + zstd -dc + version 探测，全程 fail-open），actual_model 从日志回读；harvest_trajectory 防腐翻译落盘 trajectory/{sub_id}.jsonl；仅 headless）、codex_backend（阶段十五 U1：CodexBackend 封装 `codex exec`——cwd=worktree、模型三级回退（routed_model→backends.codex.model→CLI 默认）、宽容输出解析（单 JSON/NDJSON/原文回退，解析失败=执行失败保 stderr 尾 2000 字符）、CLI 缺失 fail-fast rc=127、hard_timeout 超时 kill、附加参数经 backends.codex.exec_args；真机冒烟未做（留运行手册），仅 headless 显式选择）、openhands_backend（阶段十五 U1：OpenHandsBackend 自托管 HTTP 适配——stdlib urllib，端点取 backends.openhands.base_url 或 OPENHANDS_URL、token 仅从 OPENHANDS_API_KEY 且不落日志；最小三段协议 create→poll→fetch，终态仅认 finished/completed/done/success（宁超时不假成功）、宽容字段解析；未配置端点 fail-fast rc=127 占位；真机协议联调留运行手册，仅显式选择）、dispatch（修复路径 fix/replan/reload 统一分发 + repair_timeout 消重） |
| `console.py` | Console output abstraction: quiet/verbose modes, lazy default binding, tables |
| `tui.py` | Curses status dashboard |
| `review_agent.py` | Read-only independent review subagent, two-phase review |
| `workflow_gen.py` | GitHub Actions workflow generation (ci command) |
| `web_server.py` | Web 操作台组合/入口层（ISSUE-55 于 2026-09-05 T12 拆分，4903 → 238 行）：保留 serve_web/main 入口、被测试 monkeypatch 的叶子符号（AGENT_GO_DIR/CONFIG_PATH/load_config/probe_local_models/_run_cli/_bench_results_path/_resolve_workspace_file），原公开符号全量 re-export——调用方与测试 import 路径零改动 |
| `web_data.py` | Web 观测 GET 数据层（拆分自 web_server.py）：17+ api_* 纯函数（tasks/detail/log/metering/replay/plan/overview/cost/models/assessment/cross-judge/bench/baseline/profiles/health/storage/notes/insights/config 等）、_task_dir/_list_task_dirs 路径校验（防穿越）、_audit 审计追加；对可 patch 叶子符号经 `_root()` 在组合层命名空间运行时解析（monkeypatch 语义不变） |
| `web_ops.py` | Web 写处置端点 mixin（WebOpsMixin(WebKanbanMixin)，拆分自 web_server.py）：do_POST/_route_write_api/do_PUT/do_DELETE + 任务生命周期（run/resume/cancel/clean-old）、审批/交付（review/review-decision/merge/pr/confirm）、notes/blind-spot 归因/insight 生成、PUT /api/config 白名单编辑；全操作写 web_audit.jsonl |
| `web_kanban.py` | Web 看板切面（拆分自 web_server.py）：api_kanban 卡片分组视图 + _task_status_snapshot（meta mtime:size 签名缓存）+ WebKanbanMixin 看板写端点（create/decompose/import-spec/update/move/archive/delete/review/dispatch/suggest-degrade，含 W2 异步派发回调与状态回流） |
| `web_handler.py` | Web 传输/鉴权/SSE 层（拆分自 web_server.py）：WebHandler = WebOpsMixin + BaseHTTPRequestHandler；_auth_role/_auth_guard（admin/viewer/open 三态 + Bearer/X-Api-Key/query token）、_reply* 响应工具、do_GET/_route_api 观测路由、_stream_events SSE（任务目录 + kanban.json 签名轮询推送） |
| `web_frontend.py` | 单文件前端 SPA 模板（拆分自 web_server.py）：_SPA_HTML 内嵌 HTML/JS，无外部资源依赖，由 WebHandler `/` 路由原样返回 |
| `kanban.py` | 看板数据层：~/.agent_go/kanban.json 单文件存储（mtime 缓存 + 原子写 + 锁），5 阶段列（brainstorm→operations）× 3 类卡片（discussion/implementation/periodic），阶段流转 + history，task_ids 软链接执行任务（与 status.py 执行态正交，不动 meta.json）；**ADR-026 L1**：`depends_on` 依赖图（存在性/自依赖/环校验）、`spec_status`（仅展示缓存，不作判定输入）、两阶段建卡 `create_cards_with_dependencies`、`topological_waves` / `card_dependency_state` |
| `kanban_deps.py` | **ADR-026 L2** 依赖满足的集成证明：`check_integration` / `dependency_satisfied` 用 `git merge-base --is-ancestor` 判定上游改动是否已进 target（四路径：explicit_merge / delivery branch tip / PR head / 存量任务）；`accepted_delivery` 与任务状态只作前置过滤；Git 异常一律 fail-closed（IntegrationState / unmet 明细） |
| `kanban_orchestrate.py` | **ADR-026 L3** 看板依赖编排：`orchestrate()` 按 `depends_on` 拓扑波次执行（波内串行），上游未集成则下游 `waiting`、上游失败则下游 `blocked`（结构性，不可由 `--keep-going` 解除）；开跑前对环/悬空/`depend_on_pending`/target 不一致整批拒绝；模式 A 每波结束停下返回 `pending_merge[]`，模式 B `--auto-merge` 五条件授权调 `agent_go merge` 并写 `decision_log`。CLI `kanban orchestrate`（默认 dry-run）/ Web `POST /api/kanban/orchestrate`（默认 `yes=false`，独立 `orchestrate.lock` 互斥，RBAC 复用 `run`，模式 B 额外要 `merge`） |
| `spec_gate.py` | **ADR-026 4a** 卡片 Spec 的 L1 预检单点实现：`usable_spec_path()` 通过才让 `--spec` 进入执行链，否则按描述派发并告警；`web_kanban` 派发与 `batch_runner` 批跑共用，保证同一份 Spec 结论一致 |
| `requirement_decompose.py` | 需求拆解（Web/CLI 共用）：需求 → 3–8 功能单元 → Task Spec → 可选建卡；**ADR-026 G1**：生成时注入仓库事实清单与 L1 门槛（不含文件内容/他任务正文）、生成后逐份跑 `validate_spec_l1`、有界修复 1 次（禁删验收/范围/AC）、四级 `spec_status`（pass/warn/fail/generated_failed），仅 pass/warn 自动建卡，fail 进 `needs_human` | units / specs / cards / needs_human |
| `profiles.py` | Profile 管理：local⇄cloud 一键切换（config local/cloud/status）、.current_profile、健康检查（mismatch 检测）、本地 profile 模板生成 |
| `task_runner.py` | Web 子进程任务运行器（Thin shell 同哲学）：spawn agent_go --yes --json，meta.json 唯一事实源，SIGINT cancel |
| `web_confirm.py` | R5b Web 计划确认协议：pending/decision 文件协议 + 阻塞轮询，30min 超时自动取消；ADR-027: optional `on_gate` hook (raised / cleared / timeout) and `park_context` (extra keys on the parked file); identical behavior when neither is passed |
| `lint.py` | AST-based static checks: suspicious for-loop body truncation |
| `decision_log.py` | M6.2 决策记录：模型推荐/配置修改/profile 切换/交付决策追加 `~/.agent_go/decision_log.jsonl`（evidence_refs 绑定依据，actual 复跑后回填），可审计可复盘 |
| `evidence.py` | M6.1 证据物化层：immutable bench 批次聚合为 LLM 可推理的结构化证据包（evidence_hash 校验 manifest），eval insight 只能基于真实数据推理 |
| `task_lock.py` | M5.2 任务级互斥锁：is_task_locked 前置探测（web 409 检查）+ TaskLock 上下文管理器，merge 与 run/resume 并发改 worktree 互斥 |
| `knowledge_ab.py` | C4 KnowledgeStore A/B 判定分析器：两臂 pass_rate/ADR/$/AD 汇总 + 三门槛判定（ADR↑ + 成本不劣化 + 错误知识可淘汰）→ PRODUCTIZE/ROLLBACK |
| `attribution_watch.py` | P2 盲区归因监视（opt-in）：trust --watch-repo 开启；watch index（repo→交付任务文件集/盲区项）+ Stop Hook 合并式注入（幂等/可卸载）+ 会话改动交集聚合提醒（无命中静默） |
| `task_report.py` | 任务统计报表生成器：generate_task_report 只读聚合任务 JSONL（total/completed/uncompleted/tags_distribution，多形态兼容 + 标签归一 + 解码失败跳过） |
