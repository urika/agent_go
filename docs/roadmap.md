# agent_go Roadmap：可靠地产出可合并交付物
> **公开快照与本地的差异（2026-12-13 起）**：公开仓（urika/agent_go）的 `docs/roadmap.md` 是
> ORC 组登记前的公开快照（提交 `ac9a94d`，无跨仓细节），仅为链接检查与公开文档完整性保留；
> **本文件是权威版本**，含 ORC 组、裁决记录等，只留本地（既定口径）。两者的漂移属预期。


> 版本：v4.9
> 更新日期：2026-11-20（Spec-Anchored 需求升级 v1.4；第一刀输入契约落地；ADR-025 已起草为 Proposed；第二刀仍受 ADR 前置约束）
> 当前阶段：M0-M4、M4.5（模型池化，hard 94.4%）已 `accepted`；本地模型管理 P0（只读管理面）已落地（2026-10-05）；阶段八（诊断数据面）、谦逊层 H1-H4、Web 操作台全功能、决策辅助 M6.1-M6.5、看板编排 W1-W4 已交付；阶段 C C1/C2/C3 + C4 KnowledgeStore A/B smoke 与葬礼回写链路已落地；bench 交付闭环基线 `delivery-20260820`（ADR=0.7045）已建立；阶段十三「多 Backend 架构」已 `accepted（有条件）`（B1-B8 全部落地，Go 套餐评估待额度重置）；**阶段十五「Worker 选型与有界无人值守」`proposed`（2026-10-15，U1–U6；U1 锦标赛基建已落地）**；**阶段十六「企业组织面与工作流对接」`proposed`（2026-10-26，ENT-1–7）**
> 产品主线：用户输入一次开发任务，agent_go 最终交付一个可审查、可合并的 PR。
> 北极星目标：**全自主交付（渐进自治）**——把人工介入从每个环节降到只剩「例外点」，而非追求人类完全不参与。
> Goal/Loop 调研输入：[archive/reference/research-goal-loop-mechanism-2026-08-08.md](archive/reference/research-goal-loop-mechanism-2026-08-08.md)
> 当前执行清单：[task-list-2026-08-20.md](task-list-2026-08-20.md)（历史：[m0-task-list.md](m0-task-list.md)）

## 1. 产品目标

agent_go 当前不追求成为完整的 Agent 平台、项目管理系统或 IDE。当前唯一产品目标是：

```text
需求输入
  -> Plan
  -> 子任务执行
  -> 验证与修复
  -> 变更汇总
  -> 正确目标分支
  -> 可审查 PR
  -> 用户可合并
```

### 1.1 Accepted Delivery 定义

一次任务只有同时满足以下条件，才算 Accepted Delivery：

- 所有必要子任务完成，或明确标记为无需执行。
- 所有必要验证通过，且没有未处理的高风险告警。
- 代码变更已提交到明确的 delivery branch。
- delivery branch 与目标 base branch、PR head/base 关系正确。
- 用户可以通过 PR 或显式 merge 命令取得完整变更。
- `meta.json` 持久化 `commit_hash`、`target_branch`、`delivery_branch` 和 `pr_url`（如已创建）。
- 失败任务保留可审查现场，并提供 inspect/review/resume 指引。

### 1.2 产品不承诺

当前阶段不承诺以下能力：

- 自动替代需求管理、排期和人员协作系统。
- 自动决定所有复杂任务的最佳架构方案。
- 通过 KnowledgeStore 或自进化机制保证成功率必然提升。
- 通过单一模型 benchmark 结果保证生产质量。
- 同时维护 Office、IDE、CI、多个 Agent Runtime 等所有产品表面。

### 1.3 现有能力底座

以下能力已经存在于代码库，可作为 M0-M3 的实现基础，但不自动代表 Accepted Delivery：

- Plan -> Decompose -> Execute 主流程。
- Git worktree 隔离、DAG wave 调度和上游 artifact 传递。
- 验证、修复重试、blocked 阻断和失败 worktree 保留。
- 结构化 metering、模型路由、成本控制和恢复命令。
- `review`、MCP Server、MCP Client、产物导出和 CLI JSON 输出。

后续验收关注这些能力是否共同形成可靠交付，而不是继续单独增加模块数量。

### 1.4 SDD 能力分层

SDD 能力按产品关键路径分三层建设，不把所有治理能力一次性前置：

| 能力 | 当前基础 | 固定落地阶段 | 验收证据 |
|---|---|---|---|
| 规范可追踪 | Task Spec、Plan、Subtask、Verification 与追踪矩阵已有 | M1.4/M3 历史基线已完成；逐 AC 版本绑定与交付门见 L3 Spec-Anchored | requirement/acceptance criterion 到 Plan、测试和 PR 的追踪矩阵 |
| 架构可审查 | 架构文档、architect agent、合规字段已有 | M1.4 基础架构审查；M3 验证价值 | Architecture Decision、Review decision、architecture compliance report |
| 交付可验证 | Accepted Delivery 判定已有 | M1.1-M1.3 | delivery branch、commit 汇总、PR head/base、mergeability |
| 偏差可反馈 | failure class、retry、review、recover 已有 | M2.1-M2.4；M3 评估 | spec/architecture deviation、failure pattern、effective strategy、人工介入时间 |

M1.4/M3 的最小追踪、架构字段和真实任务验证属于历史基线，不代表逐 AC 规格锚定门已实现。Spec-Anchored 只对显式 opt-in 任务追加判定，不把 Spec 变成所有任务的强制入口。

Bench 在进入正式 decision baseline 前，遵循 [ADR-009 Bench 收敛决策](design/adr/ADR-009-bench-convergence.md) 和 [Bench 收敛计划](archive/design/bench-convergence-plan.md)：先完成数据/状态清理、Plan/Verifier 收敛和 Golden Tasks，再扩大任务矩阵。

### 1.5 全自主交付目标（北极星）

「全自主交付」不是单一维度的静态终点，而是三根支柱同时成熟、且**每升一级自治必须同步增加审计/回滚能力**的渐进过程：

| 支柱 | 含义 | 衡量 |
|---|---|---|
| ① 工程闭环 | 产物可靠到达目标分支、可追溯、失败可分类可恢复 | Accepted Delivery Rate / Delivery Failure Rate |
| ② 智能闭环 | 从失败中学习，不重复同类错误 | 首次验证通过率 / 复发率 / 重试成本 |
| ③ 人机信任 | 成本可控、可审计、可回滚、不被「虚假控制感」欺骗 | Cost per AD / Human Intervention Minutes / audit 覆盖 |

**关键边界**（源自 SDD 学术综述 `sdd-references-and-frameworks.md`）：

- 当前定位 L2（Spec-First）→ 目标 L3（Spec-Anchored），**不以 L5（Spec-as-Source 全自动）为近期目标**。
- 同源审查是「回响」（P10）：全自主 merge 前必须有「不同源独立验证」兜底，`judge != candidate` 是铁律。
- 提高自治度的最高杠杆是 **Spec 质量**（P9：恢复完整 spec 即恢复单 Agent 89% 上限），而非堆更多 Agent。

「全自主交付」的可测量定义：

```text
Accepted Delivery Rate 逼近 1  ∧  Human Intervention Minutes → 0  ∧  Cost per AD 持续下降
```

且每个可自动化的环节（Plan 确认、merge 决策、失败审查除外，这三者是「例外点」）都应在无人工介入下闭环。

## 2. Roadmap 管理规则

### 2.1 统一状态

路线图只使用以下状态，不再使用“代码完成”直接代表产品完成：

| 状态 | 含义 |
|---|---|
| `proposed` | 已提出，尚未确认价值 |
| `designed` | 方案已确定，尚未实现 |
| `implemented` | 代码已实现 |
| `tested` | 自动化测试覆盖完成 |
| `dogfooded` | 已在真实任务中使用 |
| `measured` | 指标数据已采集并可复现 |
| `accepted` | 满足产品验收门禁 |
| `deferred` | 暂缓，不进入当前关键路径 |

只有 `accepted` 才能从当前路线图移入“已完成”。

### 2.2 变更门禁

任何新增功能必须回答：

- 它是否直接提高 Accepted Delivery Rate？
- 它是否直接降低 Cost per Accepted Delivery？
- 它是否直接降低人工介入时间或交付失败率？
- 是否有真实用户场景和可执行验收？
- 是否会增加主交付链路的复杂度和故障面？

如果以上问题无法回答，该功能进入 `proposed/deferred`，不进入当前实施计划。

## 3. 指标契约

旧版 bench v1/v2/v3/v4 数据存在采集器漂移、timeout 误判、基础设施失败混入和 `$/pass` 分母偏差。旧数据只能作为 exploratory 数据，不用于季度达标判定。

### 3.1 唯一产品指标

#### Accepted Delivery Rate

```text
Accepted Delivery Rate
= Accepted Delivery 数 / 有效任务数
```

任务级依赖链中，部分子任务完成但无法形成可交付 PR，只计为失败或未完成，不计为部分成功。

#### Cost per Accepted Delivery

```text
Cost per Accepted Delivery
= 有效成本总额 / Accepted Delivery 数
```

成本必须区分：

- `model_cost`
- `verification_cost`
- `review_cost`
- `infrastructure_failure`
- `budget_abort`

#### First-pass Rate

```text
First-pass Rate
= 首次执行即完成验证的完整任务数 / 有效任务数
```

#### Time to Accepted Delivery

从任务启动到产生可审查交付分支或 PR 的总时间，而不是只统计某个 Claude 子进程的耗时。

#### Human Intervention Minutes

用户在 Plan 修改、失败审查、手动合并和恢复操作上实际花费的时间。

### 3.2 故障分类

所有任务必须使用稳定的 failure class：

```text
model_failure
verification_failure
timeout
budget_abort
infrastructure_failure
delivery_failure
user_cancelled
system_error
```

基础设施失败不得伪装成模型失败；预算中止不得伪装成能力失败；交付失败必须独立计数。

### 3.3 Metric Freeze Gate

在进入真实 KPI 考核前，必须冻结：

- 固定任务集和版本。
- 固定采集器和 schema 版本。
- 固定模型、配置、timeout 和 retry 策略。
- 固定失败分类和分母规则。
- 每条记录包含 `source_batch`、`schema_version` 和运行配置摘要。
- Bench 案例按 `smoke`、`core`、`decision`、`stress` 分 suite 管理；canonical 案例保留，日常运行按 suite 精简。
- 旧数据与新基线禁止直接混比。

## 4. 当前阶段：M0 产品契约与指标冻结

目标：让团队能够可信回答“什么算成功、多少钱、多久、为什么失败”。

### M0.1 产品契约

交付物：

- Accepted Delivery 状态定义。
- delivery branch、target branch、PR head/base 规则。
- `completed`、`completed_unverified`、`verification_failed`、`delivery_failed`、`blocked`、`cancelled` 状态语义。
- 失败恢复和人工介入路径。

验收：

- 文档、CLI、MCP 响应和 `meta.json` 使用同一套状态语义。
- 不存在“Claude 退出码为 0 就等于交付成功”的隐含判断。

### M0.2 指标冻结

交付物：

- 新 bench schema。
- 任务级成功和成本公式。
- failure class 分类。
- Metric Freeze Gate 检查命令和报告。

验收：

- 同一批数据重复计算结果一致。
- 能区分模型失败、基础设施失败、timeout、预算中止和交付失败。
- 输出 Accepted Delivery Rate 和 Cost per Accepted Delivery。

状态：`accepted`（M0-1 至 M0-12 已实现；正式固定 baseline 已生成：`decision-20260812`，35 任务 canonical，`pass_rate_diagnostic=0.924`、`first_pass_rate=0.864`、`$/pass=$0.0193`，`eval gate` 通过，据此标记为产品 `accepted`）。

## 5. 阶段一：M1 交付闭环

目标：解决“代码做出来但没有可靠到达用户目标分支”的最高优先级问题。

状态：`accepted`（M1.1-M1.4 交付物与验收全部达成，2026-08-12 完成正式验收。真实交付证据：urika/agent_go PR#38 MERGED、urika/vibe-astock PR#1 OPEN、urika/llama-defender PR#8 MERGED，均 head=delivery branch、base=main；多子任务依赖链 + 非 main 默认分支端到端验证通过；192 项 M1 相关测试通过。唯一 ⚠️ 项为架构审查硬门禁，属刻意保留的 fail-open 设计。指标口径：bench harness 不创建真实 PR，formal baseline（decision-20260812）`accepted_delivery_count=0` 为设计预期，`accepted_delivery_rate` 有效值由上述真实 PR 提供证据，两项口径并存成立）。

### M1.1 交付分支模型

交付物：

- 每个 task 明确记录 `base_commit`、`base_branch`、`delivery_branch`。✅（`cli.py:763` meta 初始化 + `_record_git_meta`；真实任务 meta.json 均含三项）
- 所有成功子任务的 commit hash 可追溯。✅（`results[].commit_hash` 逐子任务记录，`cmd_inspect`/`replay` 可查）
- 多子任务结果汇总到一个明确的 delivery branch。✅（`delivery.py:create_delivery_branch` 聚合全部已接受子任务 commit）
- 上游 artifact merge 和最终交付 merge 语义分离。✅（子任务内 `git merge` upstream tag 属 artifact 传递；`cmd_merge`/`create_delivery_branch` 属交付 merge）

验收：

- 单子任务真实 Git 仓库端到端通过。✅（urika/agent_go PR#38 MERGED，2026-08-09；urika/vibe-astock PR#1 OPEN，head=delivery branch）
- 多子任务依赖链真实 Git 仓库端到端通过。✅（task-20260809-084815：3 subtask / 2 依赖链 → ACCEPTED_DELIVERY）
- 非 `main` 默认分支（如 `master`、`develop`）可以正确执行。✅（task-20260809-113310：base_branch=`fix/dogfooding-issues`，2 subtask 全部 completed + delivery branch 生成）
- 不依赖提交时间窗口判断 worker 是否产生了 commit。✅（以 `commit_hash` 存在性为准，见 `recover.py` "commit 是完成边界"）

### M1.2 PR 交付

交付物：

- `cmd_pr` 使用明确的 `head` 和 `base`，禁止把当前工作目录 HEAD 误推到 `main`。✅（`cli.py:1897` head=delivery_branch、base=target_branch，无 delivery_branch 则拒绝）
- `pr_url`、head branch、base branch 写入任务结果。✅（`meta.pr_url/pr_head/pr_base`，成功与 PR 复用路径均持久化）
- PR 创建失败归类为 `delivery_failure`，不能报告为 completed。✅（`cli.py:1980` `delivery_failed=True`、`accepted_delivery=False`、status=DELIVERY_FAILED）
- 提供显式 `agent_go merge` 或等价的人工交付命令。✅（`cmd_merge`，含 mergeability 预检 + PR-open 阻断 + 已合并 PR commit 同步）

验收：

- 生成的 PR head/base 正确。✅（urika/vibe-astock#1 head=`agent_go/.../delivery` base=main；urika/llama-defender#8 MERGED head/base 一致）
- PR 包含全部已接受子任务变更。✅（`create_delivery_branch` 聚合全部已完成子任务 commit 后创建 PR；`test_create_delivery_branch_aggregates_commits`）
- 交付失败时可以从 delivery branch 重试，不需要重新执行 Claude。✅（`cmd_pr` 从保留的 delivery branch 直接重新推送/创建 PR，不重跑 worker；`test_cmd_pr_gh_real_failure_marks_delivery_failed`）

### M1.3 交付状态与恢复

交付物：

- commit、verification、delivery 三种状态分离。✅（subtask `status`=completed/failed/no_changes（commit+verify）；delivery 独立为 `delivery_failed/accepted_delivery/status=ACCEPTED_DELIVERY/DELIVERY_FAILED`）
- `recover` 和 `resume` 使用 task lock、base commit 和 commit hash。✅（`recover.py:238` / `pipeline.py:311` 共享 `.task.lock`（fcntl LOCK_EX|LOCK_NB）；以 commit hash 与 verify 日志判定）
- 已提交但未验证的任务进入 `committed_unverified`，不得直接进入下游。✅（`recover.py:214` 有 commit + verify 未知 → committed_unverified；`resume` 接力重验证后下游 wave 才可执行）

验收：

- SIGTERM、SIGKILL、PR 创建失败、merge 冲突等场景均可区分。✅（recover 按 commit/verify 状态分类；PR 失败→DELIVERY_FAILED；merge 冲突→`check_mergeability` 报告冲突文件）
- recover 不会破坏运行中的 task。✅（`.task.lock` 非阻塞独占锁，BlockingIOError 即拒绝并发，与 pipeline/resume 互斥）
- resume 不会重复提交或混入旧 worktree 改动。✅（recover 无条件 reset orphan 变更、不替用户 commit；`test_resets_*`/`test_no_commits_no_orphan_no_changes` 等 56 项恢复测试覆盖）

### M1.4 SDD 最小治理闭环

目标：在交付闭环中建立最小的"规范可追踪、架构可审查"能力，避免 SDD 只停留在输入格式和 Prompt 注入层。

交付物：

- 为 Spec requirement 和 acceptance criterion 分配稳定 ID。✅（`governance.extract_spec_requirements`，REQ-xxx/AC-xxx + 变体归一化 + 编号条款兜底）
- Plan step、subtask、verification 和 delivery record 支持引用 requirement ID。✅（plan `requirement_ids`/`acceptance_criteria_ids` 透传 + `validate_plan_quality` 覆盖率检查）
- 执行前生成最小 Architecture Decision，记录边界、依赖方向和关键约束。✅（`governance.architecture_review`，LLM 审查，fail-open）
- Architecture Review 产生 `approved`、`rejected` 或 `changes_requested` 决策。✅（决策持久化到 `meta.architecture_review`）
- 生成任务级 `traceability_matrix` 和 `architecture_compliance` 摘要。✅（`governance.build_traceability_matrix`）
- 未通过的架构审查不得进入执行，除非用户明确覆盖并留下审计记录。⚠️（决策已生成并持久化；`architecture_review.enabled` 默认 false，未作为硬门禁）

验收：

- 一个真实任务可以从 requirement 追踪到 Plan、测试和 PR。✅（`agent_go governance <task-id>`）
- 架构审查结果持久化到任务产物，并在 CLI、MCP 和报告中可见。✅（`governance` CLI + `governance_task` MCP tool）
- 缺少 requirement/acceptance criterion 映射的任务被标记为追踪不完整，而不是静默通过。✅（`assess_traceability` status=incomplete）
- 该能力不自动替代人工做复杂架构决策。✅（默认关闭，fail-open）

## 6. 阶段二：M2 核心可靠性

目标：在交付闭环成立后，降低失败和人工恢复成本。

状态：`accepted`（M2.1-M2.5 交付物与验收达成，2026-08-12 完成正式验收。M2.5 偏差反馈为本轮补齐实现（deviation.py + `agent_go deviation` CLI + executor 集成），M2.2 failure_analysis/effective_strategy 持久化补全到 verify_state.json；Plan preflight repair 作为 M2.1 的执行前确定性修订能力补齐。全量 2134 测试通过。CI yaml 依赖阻塞已修复。两处 ⚠️ 属刻意保守：有界 Reflexion 每次 retry 触发（非阈值后）、`/goal` 保持默认关闭）。

### M2.1 验证与失败阻断

交付物：

- shell、lint/type/test、semantic evaluator 的职责边界。✅（executor 验证循环：shell 命令确定性检查 + evaluator.py LLM 语义评估分层，失败上下文注入 `_build_repair_prompt` executor.py:640-703）
- Plan preflight repair。✅（`cli._preflight_repair_plan` 在 Worker 启动前检查确定性 Plan 缺陷；最多自动修订一次，重新校验失败则阻断；记录 `plan_repair_count`/`plan_repair_history`）
- 验证失败上下文和 repair retry 记录。✅（`results[].verification_results` 记录 exit_code/stdout/stderr tail/retry_count；metering 记录 retry 成本）
- 上游失败时下游明确 blocked。✅（pipeline.py:442-448 依赖链级联：upstream failed/blocked → downstream blocked）
- 无进展检测，避免重复 retry 消耗预算。
  - ✅ 已落地（2026-08-11）：回退/振荡检测 `diff_stat_hash` + `verification.revert_threshold`（默认 2），同一累积状态出现 ≥ 阈值即终止并标记 `verify_revert`；打地鼠检测 `diverge_similarity_threshold`。见 [workflow-vs-subagent-review.md](design/workflow-vs-subagent-review.md)。
- 循环状态埋点：`diff_stat_hash`、`failure_pattern`、`effective_strategy`、`no_progress`。✅（diff_stat_hash 随 retry 记录；`verify_revert`/diverge 终止信号映射为 failure_pattern=no_progress*，写入 deviation.jsonl（deviation.py）；`effective_strategy` 由 readonly_review 写入 verify_state.json，M2.2 补全）
- 有界 Reflexion：仅在 retry 达到阈值后分析根因，不改变默认成功语义。✅（2026-08-16 补齐：Reflexion 阈值化 retry≥2 触发（faebd0b，B5=b 决策落地）+ verify_state 稳定契约版本化（1d00870）；readonly_review 独立模型黑盒分析，结果仅注入 repair prompt 不改变任务状态）

验收：

- 注入验证失败后，系统能自动修复或明确阻断。✅（修复重试 + blocked 阻断 + G8 拒绝短路；`test_verification_failure_marks_failed`/`test_revert_detection_terminates_early`）
- 重试次数、成本、失败原因可查询。✅（`results[].retry_count/total_cost_usd/failure_reason`；metering.jsonl）
- 连续无进展不会无限消耗 token。✅（revert_threshold=2 提前终止 + diverge 检测 + L2 子任务成本上限）
- 循环状态可供后续 KnowledgeStore 消费，但不会在 M2 自动修改历史知识。✅（verify_state.json + deviation.jsonl 持久化，只读消费）

### M2.2 Goal/Loop 受控增强

调研结论表明，当前系统已有硬迭代上限、资源预算和程序化验证，但缺少无进展检测、根因分析和策略升级。M2 只实现低风险、可观测的部分：

- retry 间记录 diff/stat 哈希。✅（`_diff_stat_hash` executor.py:987 + `_diff_stat_hashes` 累积）
- 连续两次无实质变化时提前终止，标记 `no_progress`。✅（revert_threshold=2 检测同态终止，kill_reason=verify_revert → failure_pattern=no_progress，deviation.py 映射）
- retry 达到阈值后，可调用独立 evaluator 生成 `failure_analysis`。✅（readonly_review 独立模型生成 root_cause；M2.2 补全后写入 verify_state.json 的 failure_analysis 字段）
- Reflexion 结果只用于下一次 repair prompt，不直接改变任务状态。✅（`_build_repair_prompt` 注入 readonly_review，status 判定不受影响）
- 每次额外分析必须受 token、次数和任务预算约束。✅（readonly_review timeout_ms/max_tokens 配置；metering role=reviewer 单独计费，受 L2/L3 成本控制约束）
- `/goal` 继续默认关闭，直到语义 goal 通过独立实验验证。✅（config.goal.enabled 默认 false，--goal 显式开启）

验收：

- 无进展任务不会跑满全部 retry 上限。✅（revert/diverge 检测提前终止；`test_revert_detection_terminates_early`/`test_divergence_early_terminates`）
- `failure_analysis` 和 `effective_strategy` 写入 `verify_state.json`。✅（`_persist_verify_state` 新增参数，readonly_review 结果持久化；`test_verify_state_persists_failure_analysis`）
- Reflexion 失败或超时会降级为普通 repair，不阻塞主流程。✅（`_safe_optional_call` fail-open，executor.py:1626-1642）
- 额外 Reflexion 成本可单独计量。✅（metering role=reviewer 事件，`test_review_enabled_parses_response` 断言）

### M2.3 成本与进程边界

交付物：

- 单次调用、子任务、任务级预算的统一语义。✅（L1 `claude --max-budget-usd` per difficulty subtask.py:288；L2 子任务累计 `_meter_cost_for_sub` executor.py；L3 任务级 `max_budget_usd`/动态默认预算 pipeline.py:474-529）
- 并发启动前 reservation。✅（`_subtask_budget_reservation` pipeline.py:156，波前预检）
- metering 不可用时 fail-safe。✅（pipeline.py:495 metering_unavailable → infrastructure_failure，不误判模型）
- Claude 及其子进程整体回收。✅（`_terminate_process_group` SIGTERM→SIGKILL subtask.py:332-342）

验收：

- 并发任务不会在预算检查竞态下无限超支。✅（reservation + 波前原子检查；`--budget-mode` strict/degrade/ignore）
- `cost_censored` 不重复计费。✅（pipeline.py:112-113 控制审计事件不计入累计消费）
- timeout、budget abort 和 infrastructure failure 可区分。✅（failure.py KILL_REASON_CLASS 映射 + classify_failure 优先级）

### M2.4 人工审查与恢复体验

交付物：

- 失败摘要、保留 worktree、review、resume 指引统一。✅（`cmd_inspect` 列保留 worktree + `cmd_review` 汇总 + resume 指引，cli.py:1091/1250）
- `inspect -> review -> resume -> delivery` 形成闭环。✅（inspect 现场查看 → review 批准 → resume 重跑失败子任务 → pr/merge 交付）
- CLI 和 MCP 返回同样的核心状态和修复建议。✅（MCP tools run/resume/inspect/review/governance + diagnose_failure 与 CLI 共享 `task_status`/meta 读取）

验收：

- 用户无需阅读完整日志即可判断下一步动作。✅（review CLI 输出批准/拒绝/建议 + inspect 状态摘要；cli.py:1503 给出明确下一步命令）
- 失败任务的人工恢复时间可以测量。✅（meta 记录 created/finished 时间戳 + elapsed；`agent_go status` 汇总）

### M2.5 Spec/Architecture 偏差反馈

目标：把失败从一次性错误升级为可定位、可修复、可复用的偏差记录，但不在 M2 自动修改全局知识或 Spec。

交付物：

- `spec_deviation`：需求、范围或验收标准与实现的偏差。✅（deviation.py `DeviationEvent.deviation_type`，支持 spec_deviation 类型）
- `architecture_deviation`：模块边界、依赖方向或架构约束偏差。✅（scope_violation 检测 → architecture_deviation，executor L1 范围合规）
- `acceptance_gap`：未满足的验收标准及其验证证据。✅（semantic_fail/failed_cmds → acceptance_gap + evidence）
- 偏差根因分类：Spec 不完整、Plan 误解、拆解错误、实现错误、验证不足、交付汇总错误。✅（`ROOT_CAUSE_CATEGORIES` 6 类 + `classify_deviation` 确定性启发式）
- 偏差修复状态、人工决策和是否需要回写 Spec 的记录。✅（`human_decision`/`spec_rewrite_required`/`requires_approval` 字段）
- 偏差数据与 `failure_pattern`、`effective_strategy` 关联。✅（kill_reason→failure_pattern=no_progress 映射；effective_strategy 从 readonly_review 传入）

验收：

- 每个未通过的真实任务都能区分执行失败、Spec 偏差、架构偏差和交付失败。✅（classify_deviation：infra→非能力偏差 requires_approval=False；scope→architecture_deviation；semantic/失败命令→acceptance_gap；delivery_failure 单列）
- 偏差记录能进入下一次 repair prompt，但不会未经批准修改全局 Plan 或知识库。✅（deviation 记录只持久化供查询，修复仍走验证循环，无自动回写）
- 偏差的人工处理时间和重复发生率可统计。✅（`aggregate_deviations` 输出 resolved/require_approval/spec_rewrite_pending + by_root_cause/by_failure_class 分布，`agent_go deviation` CLI 查询）

状态：`accepted`（M2.5 于 2026-08-12 补齐实现，见阶段二状态行；deviation.py 数据层 + `agent_go deviation` CLI + executor 失败集成）。

## 7. 阶段三：M3 真实任务验证

目标：验证产品主线，而不是继续用单元测试数量替代产品证据。

状态：`accepted`（M3.1-M3.2 于 2026-08-12 完成真实仓库 dogfood 验证。12 个任务 × 2 真实仓库（vibe-astock / llama-defender）× 6 类场景（新增功能/bug 修复/跨文件重构/测试补充/依赖配置迁移/失败恢复），通过率 11/12（91.7%），总成本 $0.20（$0.017/任务）。evaluator diff 累积基座缺陷在此阶段发现并修复（真实仓库多 commit 历史导致 `root..HEAD` 失效 → 改用 `_base_commit`）。归档基线 `m3-dogfood-20260812`）。

### M3.1 Dogfood 任务集

使用 10-20 个真实工程任务，覆盖：

- 新增功能。✅（ld-add-message-char-estimator / ld-add-text-similarity-batch，均通过）
- bug 修复。✅（va-fix-is-weekend-invalid-date / va-fix-validate-trade-date-robustness，均通过）
- 跨文件重构。✅（ld-refactor-scrub-ansi-shared 通过；va-refactor-tx-symbol-dedup 失败——agent 产出正确但验证命令跑全量 tests/ 触发既有失败，属验证命令设计经验）
- 测试补充。✅（ld-test-session-tier-boundaries / ld-test-detect-content-type / va-test-strip-model-noise，均通过）
- 依赖或配置迁移。✅（ld-config-migrate-sieve-defaults / va-config-add-cache-ttl，均通过）
- 一个明确的失败恢复场景。✅（ld-recover-pipe-verification：验证命令门禁合规要求触发失败恢复闭环，通过）

每个任务必须记录：

- 是否产生 Accepted Delivery。✅（results.jsonl `accepted_delivery` 字段；fixture 模式无真实 PR 但有 delivery_branch）
- 是否需要人工改 Plan。✅（0/12 需人工改 Plan，Plan 一次性生成）
- 是否需要人工修复代码。✅（0/12 需人工修复，2 个重试后自动通过）
- 总耗时。✅（`elapsed_sec`，12 任务 41.4 分钟）
- 总成本。✅（`total_cost_usd`，$0.2038）
- 重试次数。✅（`total_retries`，3 个任务触发重试）
- 人工介入分钟数。✅（0——全自动化，无人工介入）
- 失败分类。✅（9 success / 2 timeout / 1 verification_failure，0 infrastructure）
- requirement/acceptance criterion 追踪完整性。✅（`agent_go governance <task-id>` 可查 traceability_matrix）
- architecture review 结果和偏差数量。✅（默认 fail-open；deviation.jsonl 记录 1 条 timeout 偏差，正确标记为非能力偏差）
- spec/architecture deviation 及其修复状态。✅（`agent_go deviation` 聚合查询；1 条 deviation requires_approval=False）
- Goal Contract、最终 `goal_mode`、Goal backend、Goal turns、Goal stop reason 和 Goal evidence。⚠️（`/goal` 默认关闭，M3 未启用语义 goal——属刻意保守，见 M2.2）
- 是否触发 Goal、是否发生 Goal timeout/budget stop、Goal 额外成本和人工介入时间。⚠️（同上，Goal 未启用，N/A）

### M3.2 产品验收门禁

M3 不预先承诺绝对 KPI，先建立可信基线。至少需要：

- 100% 任务有完整结果记录。✅（12/12 完整 jsonl 记录）
- 100% 任务有明确最终状态。✅（全部有 status + failure_class）
- 0 个交付成功但找不到目标分支或 PR 的任务。✅（fixture 模式 delivery_branch 全部生成；真实 PR 证据见 M1: urika/llama-defender#8 MERGED）
- infrastructure failure 与 model failure 分开统计。✅（0 infrastructure / 2 timeout / 1 verification_failure / 9 success，分开统计）
- 所有失败任务都有可执行恢复路径。✅（失败任务 worktree 保留，`agent_go inspect` + `resume` 可恢复；va-refactor 的失败因验证命令设计，修正验证命令即可恢复）
- 关键 requirement 都能追踪到测试和最终交付物。✅（governance traceability_matrix + verification_results）
- 架构审查结果与最终变更一致，或有明确的人工覆盖记录。✅（architecture_review 默认 fail-open，deviation.jsonl 记录偏差供审查）

完成 M3 后，基于真实数据设定下一阶段目标，而不是继续沿用未经验证的 `$0.05` 或 `K1 ≥97%` 目标。✅（M3 实测 $/任务 $0.017，$0.05 目标已达成；真实仓库通过率 91.7%）

## 7.5 阶段四：M4 goal 回溯

目标：`completed` 不再只是「无 subtask 失败」的否定式判定，而是回看 goal/acceptance/overview 的合规度，避免「执行都过但漏了验收」的假交付。

状态：`accepted`（2026-08-20 收口）。对应 `business-architecture.md` 缺口 2（goal 回溯断裂）。实现：`planning.compute_goal_adherence`（确定性、零 LLM）在 pipeline 收尾写入 `meta.goal_adherence`；13 项测试（tests/test_goal_adherence.py）。

### M4.1 交付物

- `completed` 判定回看 goal/acceptance/overview，缺失验收不得静默通过。✅（四个维度：契约证据执行覆盖 / 无验证静默通过子任务 / 验收 ID 覆盖 / 交付要求达成）
- goal 合规度作为与 `status` 正交的维度记录（不改变 verification 决定 status 的语义，见 A1 决策）。✅（`meta.goal_adherence`：level=full/partial/low/unknown + score + gaps + detail；失败任务不打 needs_human_review）
- 合规度低的任务在 review/replay/status 中可见，供人判断是否需人工补验收。✅（review 报告 🎯 节 + `show` ⚠️ 提示 + replay 摘要 + Web 详情透传；`needs_human_review=True` 时明示「建议人工补验收」）

### M4.2 验收

- 一个「执行全过但漏了验收标准」的任务被标记为合规度不足，而非 completed。✅（TestSilentAcceptanceMiss 6 用例：证据未执行/被拒绝/未通过/静默通过/AC 未覆盖/交付未达成）
- goal 合规度可查询、可追溯。✅（meta 持久化 + review/show/replay/web 四面可见，gaps 含 type+detail 可审计）

## 7.6 阶段五：M5 问题跟踪与 Issue 联动

目标：把失败从「单任务内」升级为「跨任务可聚合」的一等公民（Problem 实体），支撑根因分析和复发率统计。

| M | 内容 | 状态 |
|---|------|------|
| **M5 问题跟踪** | 全局 `~/.agent_go/problems.jsonl`，跨任务累积 Problem 实体：三态 + 复发重开、半衰期（stale_after_days→dormant）、葬礼（resolution_summary）；`agent_go problems` CLI（列表/聚合/详情/JSON） | `implemented`（2026-08-16：d0335ff 数据层 + d7150a3 CLI 收尾）；**待验收数据**（`measured`→`accepted` 的前置）＝真实任务窗口的复发可见率/根因聚合读数（与 §7.7 阶段 D「#49 信任指标」放行门同源）；**核账（2026-10-05）**：窗口内真实任务 n=0（见 §11 等外部窗口），当前读数均为空 ⇒ 只能随真实使用推进，不刷样本 |
| **Issue 联动**（原 M6） | `--track-issues` 显式开启（默认关，避免 issue 洪水，见 A6 决策）；Problem 状态机 + GitHub issue 联动 | ✅ **`implemented`（2026-10-05，默认关）**：`agent_go/issue_link.py`＋`agent_go issues sync`（默认 dry-run，`--yes` 才外发）＋`run --track-issues`（只同步本次任务触达的 Problem）；幂等三动作 create/comment/close（`issue_synced` 漂移判定）、正文默认不含 evidence 且路径脱敏、gh 失败/超时 fail-open；ADR＝[ADR-015](design/adr/ADR-015-problem-issue-linkage.md)（Accepted）；10 例测试（全 mock gh）。**待验收数据**＝真实开启后的 issue 生命周期读数（同 §7.7 样本口径）。「M6」编号自 2026-08-17 起由决策辅助系列使用（§7.12），故本项称 Issue 联动避免歧义 |

## 7.7 阶段六：智能闭环与自治（决策门后）

目标：从「反应式」升级到「反思式」，再逐步收敛人工介入点，向全自主交付（渐进自治）演进。

### 决策门（对应 `business-architecture.md` B 类决策）

| 决策 | 问题 | 结论 |
|------|------|---------|
| B2 定位 | 交付工具 vs bench 工具 | ✅ 交付工具（M1 证据） |
| B5 循环智能层级 | 反应式 → 反思式？ | ✅ 已拍板 B5=b（2026-08-16）：先做最小止血 + 埋点，Reflexion 阈值化已落地（faebd0b + 1d00870） |
| B4 问题跟踪定位 | issue 状态机 vs 聚合 vs Reflexion 记忆源 | ✅ 聚合 + Reflexion 记忆源：M5 Problem 实体已落地（承载复发/解法），GitHub issue 联动 deferred |
| B1 merge 策略 | 分叉时 ff-only 失败 vs 自动 merge commit | 未拍板：ff-only 保守提示 + 手动命令兜底（现状沿用） |
| B3 spec ROI | 0 次使用还做 4 天闭环吗 | ✅ 已冒烟（2026-08-15，5 任务）：R2 追踪完整率 0→100%（4/4 有效交付）、R1 80%（唯一失败为本地 worker 能力，与 spec 无关）→ **弱正 ROI，spec 闭环保留轻量形态** |

### 能力清单（按自治度递进，每级设产品价值门禁）

**阶段 A — 补齐工程闭环（最高优先）**
- A1 文件所有权约束：同一核心文件只允许一个 subtask 负责（规划期 + L1 门禁强制）。✅ 已实现（88d0c5a，`_is_core_file` + `core_file_shared_ownership` blocking）。⚠️ 2026-08-24 降级为 warning（ISSUE-44：串行 merge 机制下分层共享合法，blocking 误杀合法计划，三臂 bench 10 run 0 执行即 BLOCKED）；并行无序共享仍 blocking（`file_overlap_without_dependency`）。
- A2 函数级验收契约：subtask 验收绑定函数/行为级条件（`_extract_verification_commands` 扩展）。✅ 已实现（f6e2cb0，`classify_verification_scope` 五级锚定 + suite 级弱锚定告警）。
- A3 未提交基线处理：启动检测 dirty worktree，`--baseline` 显式提交或强提示。✅ 已实现（`get_dirty_files`/`commit_baseline`；`--allow-dirty`/`--baseline`；headless 默认 fail-safe 中止；meta 记录 `baseline_dirty`/`baseline_action`）。
- A4 M4 goal 回溯（见 §7.5，✅ accepted 2026-08-20）。

**阶段 B — spec 闭环验证（✅ 冒烟完成，弱正 ROI 留轻量）**
- B1 spec 持久化 + 闭环实施。✅ 已实现（d5cc175：ID 链条/锚定门禁/spec 快照/后段注入/traceability 自动触发/do-not-touch fail-close；b01c644 冒烟实证修复：预算头寸口径 + AC 硬映射兜底 + e2e 路径）。
- ~~B2 AST 冲突检测器（P9，97% 精度零 LLM 成本）加进 Spec Gate~~ ✅ **已落地（2026-10-05 核账纠正）**：`spec.detect_step_conflicts`（符号级「两 step 改同一函数」）已接入 Plan 确认链（`cli.py`）+ 确定性门 L1.5（`planning.py`，ISSUE-45），tests/test_spec_l15.py 覆盖；原「未启动」为过时状态。
- B3 5+ 真实任务冒烟。✅ 已完成（2026-08-15，结论见 B3 决策行）。

**阶段 C — 智能闭环（B5=b 已拍板）**
- C1 数据埋点补全（verify_state schema 前向兼容 KnowledgeStore）。✅ 已实现（1d00870，verify_state 稳定契约版本化 + reflexion 来源标记）。
- C2 Reflexion 批评层：改「retry≥2 触发」，受 token/次数/预算约束。✅ 已实现（faebd0b）。
- C3 局部重规划：失败触发一次 Plan 拆分建议，默认人工确认。✅ 已实现（2026-08-21，无进展信号 verify_revert/divergence/失败模式重复触发一次拆分修复；契约遵守 F-VERIFY-6：最多一次、继承父预算（L2 预检）、replan_triggered/replan_succeeded 入 result+log_event、交互模式人工确认/headless 需 verification.replan.auto_apply=true、拆分步只注入修复 prompt 不扩大任务图；tests/test_replan.py 17 用例）。
- C4 KnowledgeStore A/B：历史经验注入 vs 无，仅 ADR↑ + 成本不劣化 + 可淘汰才产品化。🔨 实现+smoke 链路验证完成（2026-08-21）：`knowledge.py` 三源提取（Problem/deviation/verify_state）注入 repair prompt，`--with-knowledge` 注入臂 + `knowledge_arm` 臂标记 + `knowledge_injected` 埋点 + 可淘汰（suppressed_ids/dormant 排除）；smoke 7×2×2 臂注入链路真实生效，但参与度仅 2/28（problems.jsonl 全 opened 无 resolution_summary），两臂指标差异为噪声级。✅ 同日补葬礼回写链路（`record_resolution`：重试后成功自动回写「失败模式+解法」，problem_resolution_written 埋点），知识库从此能攒「解法」级经验。全量 decision A/B 待知识库积累后重约。

**阶段 D — 自治决策（谨慎）**
- D1 Reviewer 灰度（高风险任务，review cost ≤ 主任务 20% 门禁）。**状态（2026-10-05）**：仍暂缓——放行门即下图 #49 四指标（`agent_go trust` 现直接打印"阶段 D 放行门"逐项判定，数据不足一律不放行=fail-closed）；当前窗口真实任务 n=0 ⇒ 门未动。
- D2 自动 merge 策略落地（B1 决策后）。**已完成一半（2026-10-05）**：策略**可配置化**——`delivery.merge_strategy`（`no-ff`＝现状默认 / `ff-only`＝不可快进即中止）＋`agent_go merge --strategy` 单次覆盖；**B1 的选择从此是配置项而非代码改动**。**自动触发（成功后无需人工敲 merge）仍待 B1 拍板**——它会改变 M1 交付语义（自动推进 target），需独立决策与回归。
- D3 目标态：人只在「例外点」介入（Plan 确认 + merge 决策 + 失败审查），其余全自动。
- **放行门（#49 信任指标）**：审查后修改率下降 + 盲区命中率高 + 复发可见率上升——交底可信，才允许自动化升级。D-0 现状报告（2026-08-21，[trust-metrics-baseline](../docs/design/trust-metrics-baseline-2026-08-21.md)）：~~不可判定~~ → 三指标已有两路自动读数：交付后返工率 1.6%（2/128，行动项 1 ✅）、盲区命中率 0/15（行动项 2 ✅，`agent_go trust`）；复发可见率真实样本仍不足（problem 录制上线后 n=5），剩余前置 = 攒 ≥30 真实任务窗口。**D-1 放行评估（2026-08-28，[trust-metrics-eval-d1](../docs/design/trust-metrics-eval-d1-2026-08-28.md)）：不放行**——返工率 3.8% 达标（成熟期线），复发可见率方向对但 n=1，审查后修改率 n=3 < 10 不可判定，盲区命中率 0/37 低于 50% 下限（口径失灵，阻塞项 A1）；行动项 A1 口径修复 + A2 攒 ≥10 review 决策 + A3 攒失败样本。**A1 已修复（2026-08-29，ISSUE-54 ✅）**：两级证据口径（即时终局 + 交付后 14d 返工），观察期未满标注计 pending 不进分母——根因是旧口径把「观察期未满」当未命中（谦逊层 08-15 才落地，全部标注不足 14d），非标注过保守；重算 37 条全 pending，指标转为「样本不足」待观察期成熟（D-1 报告附录）。

**阶段 E — Spec-as-Source 探索（不排期，试点）**
- 仅在安全/受限域（OpenAPI→stub 类）试点 L5，验证「再生测试」质量门禁。

### 关键路径

```text
阶段 A（工程闭环）✅ ──┬─ A4 goal 回溯（M4，收尾中）
                      └─ A5 问题跟踪（M5 ✅；Issue 联动 deferred）
阶段 B（spec 闭环）✅ 冒烟弱正 ROI → 阶段 C（智能闭环：C1/C2 ✅ → C3 局部重规划 / C4 KnowledgeStore A/B）
                               → 阶段 D（自治，依赖 C + B1 + 信任指标放行门）
                               → 阶段 E（仅试点）
```

## 7.8 阶段七：模型与执行能力（M4.5 里程碑，已完成 2026-08-15）

目标：从「单一模型链」升级为「**模型池化 + 难度自适应执行**」——hard 任务通过率从 0/6 到 94.4%。

### 背景（实验证据驱动）

hard（功能系统级）任务在 Plan→拆分→worker 局部执行的流程下全部失败（本地 35B 0/6）。对照实验证明根因是**拆分丢失全局上下文**，而非模型能力——端到端单模型执行同一任务成功。由此建立「拆分 vs 端到端」判定框架并落地模型池化。

### 已交付

| 能力 | 说明 | 证据 |
|------|------|------|
| **e2e 端到端模式** | hard/架构级任务不拆分子任务，保留全局上下文（worktree 隔离 + 验证循环 + goal + metering 全保留）；判定框架：L0 `--e2e`/`--split` flag > L1 `min_difficulty` > L2 架构级特征信号 > L3 默认拆分 | hard 通过率 0/6 → 33%（首个跃迁） |
| **模型实体三层设计**（P1-P3） | ① `models.json` registry（endpoint/key_ref/thinking/JSON 遵从/TCO/quality_tags，`agent_go models list/add`）② `router.roles` 角色绑定（planner/evaluator/worker/reviewer，thinking 场景覆盖）③ 部署拓扑收敛代理侧（worker_backends deprecated） | 接入新模型零代码（GLM/K3/v4-pro 声明式适配） |
| **方案 B 生产配置** | planner=K3（coding 拆解强）+ evaluator=GLM（JSON 评估稳定，规避 K3 纯 thinking 缺陷）+ worker 混合路由 + goal force | hard 17/18（94.4%）、medium/easy 6/6（100%）、真实 dogfood 通过 |
| **R8 路由归因** | 代理响应头携带 route_target/actual_model/cost，metering is_local 纠正（force_fallback 回退不再误判本地） | 成本/归因可信，选型决策依据 |
| **验证命令白名单扩展** | pip/pip3 install 支持（`&&` 组合命令逐段校验） | db-performance 通过 |
| **看板** | 5 阶段 × 3 类型卡片任务管理（web-only，SSE + 审计） | 冒烟验证通过 |
| **R9 策略可视** | 配置中心展示代理路由策略（模型偏好/云端模型/阈值） | 联合测试通过 |

### 通过率演进（6 个 canonical hard 任务，同口径）

```text
本地 35B 拆分           0/6  (0%)
e2e + v4-flash         2/6  (33%)   ← e2e 端到端模式
e2e + v4-pro           3/6  (50%)
e2e + GLM              5/6  (83%)
e2e + K3               3/6  (50%)
e2e + K3 planner + GLM evaluator   17/18 (94.4%，3 次重跑)  ← 方案 B
```

架构改进贡献排序：e2e 端到端（0→33%）> planner/evaluator 上强模型（33→83%）> 角色互补（83→94.4%）> 验证白名单扩展。

### 验收标准（全部达成）

1. 接入新模型 = `agent_go models add` + `router.roles` 绑定，**零代码改动**（thinking/JSON/TCO 声明式）
2. 全难度可用：hard 94.4% + medium/easy 100%
3. 真实仓库功能任务端到端 DELIVERY_READY + merge 交付
4. 成本/归因可信（R8 修正后 metering）
5. 模型选型有数据依据（[model-selection-report.md](design/model-selection-report.md)：6 组合对比）

### 与 §7.7 阶段六的关系

本阶段是阶段六「智能闭环」的**执行能力底座**：模型池化 + 难度自适应 + 归因可信后，阶段 C（Reflexion/局部重规划）和阶段 D（自治决策）的「换模型/归因复盘」才有可靠基础。

## 7.9 阶段八：诊断数据面消费与契约治理（已完成 2026-08-19）

目标：llama-defender R13-R16 诊断数据面（会话台账/轮级指标/请求档案/ctx_config/backend props）的消费侧落地——让「代理侧可见」变成「agent_go 计量、评测、处置可用」；同步完成三项目架构 review 的 agent_go 侧整改。

### 已交付

| 能力 | 说明 | 证据 |
|------|------|------|
| **C1 会话头注入** | worker/planner/evaluator 统一携带 `X-Claude-Code-Session-Id`（md5(task:sub)[:8]+可读后缀），台账按会话精确归因 | 实测 `/api/sessions` 见 `key_source=header` |
| **C2 诊断入计量** | R13 四头（diag_request_id/prompt_processed_n/hit_ratio/epoch_count）入 metering；子任务结束追加 `worker_diag` 事件 | metering.jsonl 实测含 session_key |
| **C3 评测诊断维度** | `eval analyze_cost` 增 route_distribution（cloud>30% 告警）/hit_ratio_by_model/injection_counts | test_eval 增补 5 用例 |
| **C4 轮级看门狗** | 执行期间轮询 session ledger 检测重复轮（v1 检测+上报不杀进程，干预走 verify/retry） | tests/test_diag_watchdog.py（6 用例） |
| **C5 批次可复现** | bench 快照 ctx_config/route_config → proxy_context sidecar 入 batch manifest | `eval batch-manifest --proxy-context` |
| **C6 失败处置提速** | `inspect` 输出 ledger/archive/metrics 取数提示；`review --deep` 附 sent_view 档案摘要 | — |
| **C7 健康检查扩展** | `config status` 增 ctx_config/backend_props（501 结构化降级显示） | 活代理实测正确 |
| **契约测试 F 组** | `tools/check_llama_defender_contract.py` 增 6 用例固化 R13-R16 消费面 | 20 PASS / 0 FAIL / 1 SKIP（F6=服务方 known-issue L-6） |
| **Review 整改（A-1/A-2/A-3）** | `worker_backends` 收敛单值 `worker_base_url`；真实模型探测切 `/api/status` JSON（HTML 降级兜底）；`diag.CONTRACT_API_VERSION="2"` 契约版本标注 | ISSUE-41~43；全量 2598 测试通过 |

设计原则：诊断消费**全部 fail-open**（代理不可达/端点缺失/字段缺失一律跳过，绝不阻断主流程）；header 构造/截断口径以代理侧契约文档（api_version="2"）为唯一权威。

文档：[diag-dataplane-consumer-requirements-20260819.md](design/diag-dataplane-consumer-requirements-20260819.md)（需求+实施记录）、[three-project-architecture-review-20260819.md](design/three-project-architecture-review-20260819.md)（三项目 review，P1 项 swe-eval S-1/S-2 同日落地）。

## 7.10 阶段九：谦逊层与信任指标（已完成 2026-08-16）

目标：产品叙事从「自动化」升级为「可信的自动化」——每次自动化升级以「先证明交底可信」为前提（设计：[humility-layer-design.md](design/humility-layer-design.md)）。

### 已交付

| 能力 | 说明 | 证据 |
|------|------|------|
| **H1 交付盲区清单 + H4 未覆盖视角** | 交底报告标注「没验证什么」与未采用的备选视角 | 705e372 |
| **H2 层间归因** | 失败可定位到「层」（修 spec / 修 plan / 调预算 / 换模型） | 8fb9182 |
| **H3 Problem 实体数据层** | 半衰期 + 葬礼，M5 地基（见 §7.6） | d0335ff |
| **#48 交底报告 + #49 信任指标 + #50 信任体验** | `metrics.compute_trust_metrics`：审查后修改率 / 盲区命中率 / 复发可见率 | 8339cab |
| **#51/#52 谦逊层 UI** | Web 任务详情盲区卡片 + `inspect` 失败历史 | 98a2d59 |

信任指标是阶段 D（自治决策）的放行门：审查后修改率下降 + 盲区命中率高 + 复发可见率上升——交底可信，才允许自动化升级。

## 7.11 阶段十：Web 操作台全功能与协作扩展（已完成 2026-08-13 ~ 08-18）

目标：把 CLI 能力完整搬到 Web 操作台（观测 + 处置 + 配置中心），并向多用户协作扩展。

### 已交付

- **Web 操作台全功能（R1-R17）**：观测 + 处置（run/resume/cancel/clean/review/merge/pr/confirm）+ 配置中心（local⇄cloud）+ SSE。纯本地 Golden Path 端到端验收通过（[web-golden-path-acceptance-2026-08-13.md](archive/reference/web-golden-path-acceptance-2026-08-13.md)：10/10 步骤、纯本地 $0.00、终态 ACCEPTED_DELIVERY、审计链完整）。
- **协作扩展**：任务报告导出（md/html，a390192）、多用户角色（admin/viewer 双 token，a74bb1c）、任务级互斥锁 + 报告 Web 化（cccc467）、任务备注（86d409b）、规模化保护（并发上限 + 磁盘告警，62cda1e）。
- **可靠性 P0**：多级模型降级链（evaluator fallback/fallbacks + worker_models_fallback_chain）+ 低置信度 evaluator 仲裁（5bf4bec，防假阳性/假阴性污染验证门禁）。
- **发布准备**：QUICKSTART 5 分钟上手 + 打包验证（e38bbb2）；CI 首次全绿（ruff 64 / mypy 156 预存错误清零，04e547f/4bde81d）。
- **生态沉淀**：模型评测方法论（1e384a0，M5.4——评测流程/可信度/教训）。

注：本阶段协作扩展在提交记录中使用「M5.x」编号（M5.1 降级链样本 / M5.2 协作 / M5.3 规模化 / M5.4 生态），与 §7.6「M5 问题跟踪」是两条并行线，编号沿用历史、不再迁移。

## 7.12 阶段十一：决策辅助 M6.1-M6.5（已完成 2026-08-17 ~ 08-19）

目标：证据驱动的策略建议层，**不升级为自动决策执行层**（设计：[decision-assistant-design.md](design/decision-assistant-design.md)；用户指南：[user-guide-decision-assistant.md](user-guide-decision-assistant.md)）。

三边界：① 目标由人定义（LLM 不改目标）；② 建议不直接执行（requires_approval，确认后走 --apply）；③ 证据强制绑定（强制 `--results` manifest 校验，无证据拒答，输出必带 `evidence_refs`）。

| M | 能力 | 状态 |
|---|------|------|
| M6.1 | `eval insight` MVP：证据物化（失败模式/成本/环境快照，evidence.py）+ 结构化建议 | ✅ 4f743c4 |
| M6.2 | decision log：统一决策记录（change/evidence/goal/expected/actual），可审计可复盘 | ✅ 2af73c1 |
| M6.3 | Web 🧠 洞察 tab：洞察报表 + 决策历史展示 | ✅ fd4e218 |
| M6.4 | 规则初筛 + LLM 精排：`router recommend` 升级为确定性问题识别 + LLM 跨维权衡 | ✅ 6c68a09 |
| M6.5 | `insight --apply-suggestion N`：确认后自动应用（config 修改 + 备份 + 审计，可回滚） | ✅ 77ed831 |
| M6.6 | 全自动决策 | **明确不做**（目标由人定义是产品红线） |

注：本系列沿用「M6」编号，与 §7.6 原「M6 issue 联动」不同——后者已改称 Issue 联动（deferred）。

## 7.13 阶段十二：看板驱动的智能任务编排（W1-W4 已交付，2026-08-19 ~ 08-21）

目标：基于看板把任务按「可自动化程度」分流到成本-能力最优路径——本地模型是「模块工厂」而非「系统架构师」（设计：[kanban-task-orchestration.md](design/kanban-task-orchestration.md)、[kanban-board.md](design/kanban-board.md)）。

### 已交付

- **看板 MVP + 二期**：5 阶段列 × 3 类卡片（5bd2022）；归档视图 / 跨进程锁 / 状态快照缓存 / 派发幂等（6849065）；派发原子化 `dispatch_card` 单锁 link+move + 输入卫生（fd30a73）。
- **W1 任务分类器**：卡片 `automation` 字段（auto/manual/review）+ 分类规则（架构级关键词 / difficulty=hard → design 列云端+人工；明确 spec 模块 → implementation 列本地队列）+ dispatch 按列路由（automation=manual 强制 confirm_mode=web 人工确认计划）；PoC 验证通过（7807742）。
- **W2 派发与回流闭环**：dispatch 异步化——立即返回 + 后台执行 + 回调关联（7dc03c9）；任务完成自动流转看板卡片（7bb20fe）；完成/失败通知接入 on_exit → notify_event（a9558c7）。
- **W3 计划确认与审批**：design 列计划确认——确认通过后才流转 implementation（b41af99）；blocked 通知带现场链接 + 失败回流逻辑修复（53e1fdb）；operations 列审批——approve 终确认 / reject 回退重做（9be4f36）。
- **W4 自学习与成本自适应**：分类器自学习——分类准确率统计与可视化（ab5472c）；成本-质量自适应——本地队列 vs 云端 $/pass 权衡分析（6a5300d）；自动降级建议——失败卡片一键 insight 分析生成修复建议（7b78441）。
- **验收测试**：看板工作流端到端验收——manual/auto 判定 + dispatch 流转 + 失败降级通知带现场链接（72a4708）。

### 后续（未排期）

- ~~本地后台队列批量执行（implementation 列零边际成本异步跑批）~~ ✅ **已落地（2026-10-05）**：`agent_go kanban batch`＋`agent_go/batch_runner.py`——把看板当队列（不新增持久化队列文件），取 implementation/periodic 卡片**串行**跑（`--parallel 1`；并发会互相饿死本地后端/共享代理，见 jev 预试批教训）；默认 dry-run、`--yes` 才启动；失败即停（`--keep-going` 可继续）；成功回流 operations，流转失败不回滚任务；6 例测试。

## 7.14 阶段十三：多 Backend 架构

目标：把 agent_go 从“Claude Code 包装器”演进为“可插拔多 Agent Runtime 编排器”，在保持默认路径稳定的前提下，引入开源/定制化 backend，并通过 bench 验证其 Accepted Delivery Rate 和 Cost per Accepted Delivery。

状态：`accepted（有条件）`（2026-09-05 翻转，B1-B8 全部落地；唯一遗留为 Go 套餐评估——**核账（2026-10-05）**：重置窗口 ~09-15 已过且 `eval_suite/` 无 qwen3.8 臂记录 ⇒ 到点未执行，现可直接提上，见 §11）。B2 AgentLoop 复测前置四件已落 3 件（网络重试鲁棒性／timeout 余量旋钮／定价表补条，见下 B2 行），④扩样 n≥20 待复测轮。历史：proposed（等待 AgentLoop 改造基线或 Pi backend PoC 数据）。

架构 review（2026-09-03）确认：worker backend 单点依赖 Claude Code 是当前最大结构性风险（P0），本阶段即为对该风险的正面回应。

### 背景

当前 worker 层强依赖 Claude Code CLI：

- `claude -p` 是黑盒，能力不可观测、成本不可精确控制。
- AgentLoop 是直接 API 的实验性补充，但缺少 verification/scope/stuck 等关键能力，只能处理“简单任务”。
- 开源 coding agent（如 [Pi](https://github.com/earendil-works/pi)）已提供 headless/RPC/JSON mode、多 provider、可扩展工具集，满足 agent_go worker backend 的最小契约。

本阶段不是要替换 Claude Code，而是要建立“按任务特征选择最优 backend”的能力。

### 交付物

| 里程碑 | 内容 | 验收标准 |
|---|---|---|
| ~~**B0 执行层重构（前置）**~~ | 已并入 B2（2026-09-03 决策）：B1 落地证明 backend 抽象不依赖 executor 全量拆分；executor 修复循环拆分随 B2 完成，`web_server.py` 拆分挂到下一个 Web 需求触发 | 见 B2 |
| **B1 标准 backend 接口** ✅ 已完成（73cfcea） | 抽象 `BaseBackend` / `BackendContext` / `SubtaskResult` + `BackendRegistry`，Claude Code 和 AgentLoop 全部适配到同一接口 | 新增 backend 不再修改 `executor.py` 的硬编码 if/else；单元测试覆盖接口契约（tests/test_backends.py） |
| **B2 AgentLoop 能力补齐** ✅ 代码 + bench A/B 完成（2026-09-05 T11） | 修复路径（fix/replan/reload）纳入 backend 分发（backends/dispatch.py）；ACI 工具集 Grep/Glob/View；stuck 检测；no-progress 信号；scope advisory；explore 只读模式 | golden 6 × repeat 2 同模型同端点 A/B（复用 B5 claude 臂）：pass 8/12 vs 10/12（easy/medium 子集 7/8 vs 8/8），$/pass -26%——**触发条件 1 不成立（成本 ✓ 通过率 ✗），维持 B4 保守路由不扩大**；复测前置四件（详见 stage13-b2 §6）：**①网络重试鲁棒性 ✅（2026-10-05）**——重试从"盲目 3 次"改为可重试判定（408/409/425/429/5xx 重试；401/403/404/422 等配置类 4xx 立即失败）+ 指数退避加抖动 + 尊重 `Retry-After`（`agent_loop.api_max_retries`／`api_retry_max_wait` 可调）；**②timeout 校准 ✅（2026-10-05）**——`bench --timeout-margin` 慢速臂余量旋钮（默认 1.0＝现状；写入每条 record 供口径核对，不同余量批次禁止混比）；**③metrics 遗留定价表 ✅（2026-10-05）**——补 `("anthropic"/"zhipu","glm-5.3-flash")＝$0.15/$0.50`（与 pricing.py 同源、两表一致性有测试钉住；缺条曾使 agent_loop 臂 cost=0 并被 `(total_cost==0)` 分支误标 `kill_reason=infra`）；**④扩样 n≥20 待复测时执行** |
| **B3 Pi backend PoC** ✅ PoC + 小规模批量完成 | 接入 `pi -p --mode json --no-session`（pi_backend.py）：NDJSON 事件流解析、聚合计量、hard_timeout、readonly 工具白名单、零产出错误映射；显式选择入口 subtask.backend / config.worker_backend / bench --worker-backend | golden 6 任务 × 2 臂（deepseek-pro / kimi-for-coding）累计 11/12 通过，唯一失败为已修复的基础设施 bug + 额度耗尽（详见 stage13-b3 设计文档）；B5 正式验收待同模型双臂 + repeat≥2 |
| **B4 backend 路由配置** ✅ | `worker_backend_by_difficulty` / `worker_backend_by_type` 声明式路由（registry.resolve_backend_name，优先级：subtask.backend > worker_backend > by_type > by_difficulty > agent_loop > claude），初始与修复路径同策略；命名避开 deprecated 的 worker_backends | 配置即可切换子任务 backend，无需改代码 ✓（8 个路由优先级测试） |
| **B5 bench 对比基线** ✅ | Claude Code vs Pi 双臂（同模型 glm-5.3-flash 同端点，golden 6 × repeat 2）：pass_rate 持平 83%，pi elapsed 略优、lint 略多 | 不劣化成立 ✓（详见 stage13-b3 设计文档 B5 节）；pi backend 可选启用，默认路径仍为 claude |
| **B6 OpenCode backend** ✅ 实现 + 冒烟 + 批量完成 | 接入 `opencode run --format json --auto --pure`（opencode_backend.py）：NDJSON 事件流解析（step_finish 计量/tool_use 计数/text 终稿）、聚合计量、hard_timeout（Go 额度耗尽静默挂起的唯一兜底）、readonly 映射内置 plan agent、零产出失败映射、**snapshot 禁用**（影子仓库跨目录污染修复）；路由/bench 入口复用 B3/B4 既有机制 | 契约实测 + 单元测试 13 例 + mimo-v2.5-free 冒烟 + **glm-5.3-flash 臂 golden 6×2 dedup 后 12/12 通过**（免费窗口 $0；首跑真实 7/8，含补跑偏向，详见 stage13-b6）；批量暴露并修复 3 个基础设施 bug（files_hint 归一化 / snapshot 污染 / promo 测试 hermetic） |
| **B7 ZCode backend** ✅ 实现 + 冒烟 + 批量完成 | 接入 ZCode 内置 CLI（zcode_backend.py）：`ELECTRON_RUN_AS_NODE=1 zcode.cjs --json --mode plan\|yolo --cwd --prompt`，单 JSON 输出解析（response/usage）、聚合计量（cost=0，套餐计费）、readonly→plan、零产出失败映射；独特价值：glm-5.3-flash 夜间免费活动（9-04 至 9-20，23:00-09:00）仅 ZCode 本体完全免费；**大促规则已落地**：`backend_promo` 促销窗口路由（窗口内无显式声明时优先 zcode，显式声明优先，到期自动失效） | 契约实测 + 单元测试 11 例 + glm-5.3-flash 冒烟 ✓ + promo 路由 10 例；**zcode 臂 golden 6×2 首跑 10/12（$0，12 条全真实零伪记录）**，add-simple-caching 2 败复查 3/3 判为方差；局限：无 per-run 模型标志、依赖闭源桌面 app（stage13-b7） |
| **B8 DeepSeek Harness backend** ✅ 实现 + 冒烟 + 批量完成 | 接入 `dsh --profile headless`（dsh_backend.py，pin 0.1.2-rc.1）：非 readonly 注入 `DSH_PERMISSION_MODE=danger-full-access`（readonly 显式移除防继承）、退出码/零产出映射、session 日志计量（usage 含 cacheReadTokens，日志即真源）、`projectKey()` cwd 编码移植；**同步落地 ADR-010 阶段 1**：`harvest_trajectory` 钩子，dsh 为首个 full-fidelity 数据源（轨迹防腐翻译落盘 trajectory/{sub_id}.jsonl） | 手工冒烟 ✓（只读+编辑双任务）+ 单元测试 16 例 + **golden 6×2 首跑 11/12**（唯一失败为 planner 臆测 API 被规划门拦下，非 dsh worker 失败；~420s 均值快于 claude/zcode）；轨迹采集首次实战验证（151 事件/26 step）（stage13-b8） |

### 关键路径

```text
B1 标准 backend 接口 ✅（73cfcea）
  -> B2 AgentLoop 补齐 ✅ 代码 + bench A/B 完成（2026-09-05：pass 8/12 vs 10/12、$/pass -26%，触发条件 1 不成立，维持保守路由）
  -> B3 Pi backend PoC ✅（0ea5ce8 之后；golden 6 任务 × 2 臂累计 11/12）
  -> B4 backend 路由配置 ✅（worker_backend_by_difficulty / by_type 声明式路由）
  -> B5 bench A/B ✅（2026-09-04：glm-5.3-flash 同端点双臂，pass 持平 83%，pi 不劣化）
  -> B6 OpenCode backend ✅（opencode_backend.py + 冒烟通过；Zen 免费模型零成本臂可用）
  -> B7 ZCode backend ✅（zcode_backend.py + 冒烟通过；glm-5.3-flash 夜间免费窗口零成本通道）
  -> B7 批量 ✅（2026-09-05：zcode 臂 golden 6×2 首跑 10/12，$0；add-simple-caching 2 败复查 3/3 通过判为方差，四臂对比完成）
  -> B8 DeepSeek Harness ✅（dsh_backend.py + 冒烟 + golden 6×2 首跑 11/12；ADR-010 阶段 1 harvest_trajectory 同步落地并实战验证）
  -> accepted（pi / opencode / zcode backend 可选启用；Go 套餐评估待额度窗口）
```

### 轨迹平台化（ADR-010，阶段十三后续主线）

三层切分：backend 层拥有 LLM 会话真源（私有契约，只读采集）；agent_go 平台层
拥有任务编排事件日志（唯一真源）+ 能力 seam；代理层保持协议级横切（路由/压缩/
注入/diag/流量留痕），**不做 LLM 会话管理**；代理压缩按路由分流（云端路由透传、
本地模型路由保留管理——`claude -p` 无上下文长度旗标，本地窗口防护只能由代理承担，
详见 ADR-010 补充）。演进：阶段 1 轨迹采集（`harvest_trajectory` 钩子，只采集不消费）——
✅ dsh 臂已实战验证（2026-09-05，151 事件/26 step）+ opencode 臂已落地（2026-09-06，
NDJSON 事件流防腐翻译，真实冒烟 10 事件含 cache 命中可见）；claude 黑盒不做 →
阶段 2 平台 TaskEvent 词汇 + meta.json 降为投影（✅ 2026-09-06 价值验证通过并落地骨架：
events.py 编排级事件日志 + executor/cli/pipeline 埋点 + per-attempt 轨迹命名；
meta.json 投影化维持双写节奏，replay/recover 迁移暂缓）→
阶段 3 fork-retry / 轨迹归因 / 三层关联（按需；**轨迹归因已落地** 2026-09-06：
trajectory_signals.py 提取 path_violations=ISSUE-58 隔离绕过/repeated_edits 等信号，
入 meta results + subtask_end 事件 + 排障页归因横幅，不改 pass/fail 判定；
**fork-retry opencode 臂已落地** 2026-09-06：`verification.fork_retry=true` 时
修复重试经 `--session` 续跑上次会话（sessionID 从事件流捕获落盘），默认关闭；
dsh headless 0.1.2-rc.1 无 resume 原语不做）。
另：ISSUE-59 bench 兜底扫描错配历史同名目录假阳性已修复（exclude_dirs，2026-09-06）。
详见 [ADR-010](design/adr/ADR-010-trajectory-layering.md)。

### 不做的事

- 不在生产关键路径默认启用未经验证的 backend。
- 不要求所有 backend 100% 能力 parity；未支持能力（如 MCP 透传）在路由时降级或 fallback。
- 不替代现有 Claude Code 默认路径，直到 bench 证明更优。

## 7.15 阶段十四：Spec-to-Test 验收测试管线

状态：`implemented`（2026-10-05 落地，默认关，opt-in；ADR=[ADR-012](design/adr/ADR-012-spec-to-test-pipeline.md)）；**待验收数据**（`measured`→`accepted` 的前置）＝落地验收四项的实测读数（首次验证通过率提升／ISSUE-29·31 类误判率下降／Cost per AD 不升／人审介入分钟数不增，见本节末「落地验收」），现无读数（默认关、需真实任务数据）；**核账（2026-10-05）**：窗口内真实任务 n=0 且 `spec_test.enabled` 默认关 ⇒ 四项判据尚无分母，需真实使用开启。按 §2.2 变更门禁逐问自答，见下（门禁自答已过，落地为默认关能力：`spec_test.enabled=false`）。

落地形态（2026-10-05）：`spec_test.py` 模块 + `--accept-tests/--no-accept-tests` + `spec_test` 配置段。起草（复用 planner 角色）→ **Plan 确认门内人审**（CLI：[T] 编辑/[K] 跳过；**web 操作台：确认卡片内逐文件编辑 + 跳过勾选，回执随确认提交**；未启用时不改变既有交互）→ 冻结到 `<task_dir>/acceptance/`（sha256 manifest）→ 子任务启动前注入 worktree 并**先行提交进 base**（worker 只读契约，TASK.md 注明）→ verify 每轮重放前恢复冻结版（剥除 worker 改动）+ 冻结提交不参与"worker 自提交"判定（防空转误判 completed）→ 验收命令随冻结件预生成进入验证链（`type=acceptance`）→ 可执行 oracle 通过时语义评估降级 advisory（护栏③）。评测口径：`spec_test.provided_dir` 从任务定义取冻结件（出题人≠解题人，不调 LLM——护栏④）。**web 只读面**：任务详情页「验收测试」区（冻结状态/命令/文件全文/人审留痕（渠道/采纳率/起草→冻结耗时/起草成本/逐文件编辑事实）/运行结果含护栏①拦截与 advisory）+ 列表冻结/降级标识 + `GET /api/tasks/<id>/acceptance`（viewer 可用）。**agent 面（MCP）**：不新增工具（工具面封闭 7 件）——`run_task` 扩 `accept_tests`/`confirm_mode=web`、`review_task` 扩 `acceptance`（读）/`acceptance_review`（在 Plan 确认门代宿主提交人审回执，留痕 channel=mcp）、Resource `agent_go://tasks/{task_id}/acceptance`（与 web 同一数据组装）。**事后分析追溯**：`DRAFT.json`（原始草稿）+ manifest（`review_channel`/`review_edits`/`drafted_at`/`draft_cost_usd`）+ `verification_results`（acceptance/acceptance_restore/semantic_advisory）——四项预注册口径的数据面已完整，并落地聚合命令 `agent_go eval acceptance [--window-days N] [--json]`（`metrics.compute_acceptance_metrics`：首次验证通过率/误判信号/人审干预分钟数/Cost per AD 队列对比）。默认关；`require_review=true` 时无人审路径自动降级为现状验证行为并留档草稿。

目标：给验证循环提供**可信可执行 oracle**——需求+架构设计 → LLM 起草验收测试（Plan 阶段）→ 人审（并入 Plan 确认门）→ 冻结 → worker 以契约可见条件实现 → verify 重放冻结测试。直接回应 ISSUE-29/31/40 的同根（验证无可信 oracle）。

变更门禁自答：

- 提高 Accepted Delivery Rate？是——假成功（ISSUE-40）与误判失败（ISSUE-29/31）直接压低该率；冻结可执行测试是其中可执行面的最强 oracle 形态。
- 降低 Cost per AD？方向性成立——重试轮次以可信目标收敛（swe-eval 实证：同任务无反馈回路 180min 烧穿 vs 有验收测试 14min 解出）；代价=每任务一次起草调用+人审时间（并入既有确认门，不新增例外点）。
- 降低人工介入时间或交付失败率？失败率是；介入时间取决于草稿质量（人审只看草稿 diff，采纳率是拍板前采集的度量）。
- 真实用户场景与可执行验收？场景=工程师给 agent_go 喂需求而仓库无可信验证；验收口径已预注册于 ADR-012（首次验证通过率/误判率/Cost per AD/干预分钟数四项）。
- 主链路复杂度？可控——无新 runtime 能力；冻结测试执行与 verify 同沙箱（ISSUE-31 约束）；需求文档缺位时管线降级为现状行为。

四条护栏（必须全有）：①冻结先于 worker 启动，worker 对冻结测试只读（重放/剥除同款保护）；②验证命令 per-task 预生成替代 per-subtask 现场生成；③可执行 oracle 优先于 LLM 语义评估（evaluator 分层）；④生产/评测两口径分清（bench 模式出题人≠解题人）。

**〔2026-10-29 外部判负回喂：D1-C v0.2 需求登记（源=swe-eval gencontract 冒烟 H-GC1 判负＋桌面复算，swe-eval `b4f858e`/REPORT-20261029.md；swe-eval 侧绿门/参照补丁门槛已就绪）〕**——桌面复算实测=重生成环（MAX_REGEN=2）下绿门仍 0/3＋生成失败 2/5，根因=`draft_acceptance` 接口无失败证据回喂参数 ⇒ 重生成为同分布盲重掷，充分性信息物理上到不了生成器。三项改造需求（P1，供排期）：①`draft_acceptance` 增 **feedback 参数**（门失败证据——哪个断言在参照修复上挂了＋参照实际输出——注入起草提示）②生成会话**自验工具桥**（交付前在 worktree 自跑红/绿，把不充分锚点拦在生成会话内部）③起草 prompt 增**覆盖面约束**（按 spec 行为逐条覆盖、多文件倾向、断言针对 spec 行为非实现细节——`474af86` 内容约束的延伸）。验收=swe-eval 桌面复算重跑（5 实例红/绿/覆盖三门）全过后进同门槛三臂冒烟（H-GC1 ≤1）；跨仓链路=swe-eval L-112（v0.2 状态在案）。

**〔2026-10-31 第②项落地：生成会话自验工具桥（agentic 起草）〕**——新增 `agent_go/spec_test_agent.py`＋`draft_acceptance_agentic()`：把起草从「一次 completion」升级为 **≤max_turns 的工具会话**——Read/Grep/Glob/View 读真实仓库（消除凭先验虚构 API/导入/fixture 的幻觉源）、WriteTest 仅新增测试文件（禁覆盖既有件/禁改生产代码/语法前置拦截）、RunTests 在 worktree 内自跑 pytest 并按与 swe-eval 同口径判红（收集错误≠真红、rc=0 非红）、Submit 终局红门后才交付、Abort 放弃；沙箱拒绝 `.git`／生产代码路径／既有文件／越界路径／参照修复路径，会话结束清理不留草稿。**绿门探针 opt-in 默认关**：开启时仅返回通过/失败＋失败用例名（不回补丁内容），且要求起始 worktree 干净（`git apply`/`-R` 回滚边界）；默认零 gold 接触的理由=design §3.1 自审 caveat 未独立复核，绿门仍由评测侧离线＋feedback 回喂。测试 18 例（真实 git worktree＋真实 pytest 子进程，仅桩 LLM 边界：仓库可见性/红门口径/四类沙箱拒绝/清理/探针/OpenAI schema 转换）。swe-eval 侧接线 `scripts/generate_anchors.py --agentic`（必配 `--worktree`；`--green-probe` opt-in）＋7 例回归（含回喂环 `build_feedback` 防回归锚——该装配曾被整文件恢复冲掉）。**验收**：机制面绿；成效仍按本节末「落地验收」四项采集，桌面 5 实例红/绿/覆盖三门须实模型 metered 调用（人工放行）后方进同门槛三臂冒烟。

落地验收（待采集，落地当刻不宣称）：首次验证通过率提升 / ISSUE-29·31 类误判率下降 / Cost per AD 不升 / 人审介入分钟数不增（以"并入 Plan 确认门"为前提）；草稿质量按人审采纳率与编辑距离采集。已知边界：e2e 模式（`--e2e`/hard 判定）暂不接入起草（无 Plan 确认门）；评测模式用 `provided_dir`。

诚实声明：swe-eval tdd 证据为 gold test 上界，产线草稿测试效应打折；对照基线是"验证误判"而非"无测试"。

**延伸候选（2026-10-05 登记，S-1）：覆盖驱动的 TDD 输入生成**——用"规则+jev"覆盖扫描（覆盖/证据完整度**前瞻可测**；有效性**事后回填**；格位风险待留出表）定位 spec 的欠覆盖维度，作为起草阶段的**注意力分配器**（J-only⇒必须显式可执行测试；双缺⇒补证据/人工裁决、**不进开发**；R-only⇒回归测试钉住）；自身有效性用 A/B 自证（覆盖驱动 vs 均匀生成；**同测试预算**下比 resolved/首过/返工/缺陷逃逸，配对＋McNemar）。前置＝留出表 ≥100 标签＋新 ADR（spec 全文外发面）；概念设计＝[rule-set-pipeline-design-20261005.md](design/rule-set-pipeline-design-20261005.md) §10；需求登记＝O-15。**P0 完成（2026-10-05，v0.3 修正）**：`tools/s1_coverage_audit.py`（13 例）＋[findings](design/s1-coverage-audit-findings-20261005.md)——**缺口效应经同批同模型对照后不成立**（29% vs 29%，OR=0.99，p=0.87；缺口 98% 来自旧批缺 telemetry ⇒ **仪表缺口**）；**成立的是 warning vs passed 的区分度**（同批同模型 +12~37pp）⇒ **S-1 的靶改用 warning 群体**；两伪迹定案、验收覆盖字段从未产出。**下一步＝S-1 A/B**（方法本身验证）。**P0 仪器落地（2026-10-05）**：`tools/s1_spec_scan.py`（缺口清单，7 例）＋`plan_acceptance_coverage` 结构性回退口径（含 `plan_coverage_basis`）；A/B 预注册＝概念设计 §10.1（含 kill 判据）。**起草端接入已落地（2026-10-05）**：`--spec-gaps <缺口清单>`／`spec_test.gaps_file` 把扫描缺口作为**注意力输入**注入验收测试起草 prompt（`load_coverage_gaps` 解析、体量上限 `gaps_max_items`、缺失/无缺口 fail-open 不阻塞）；草稿与冻结 manifest 记录 `coverage_gaps{count,sha256}` 作 A/B 臂标记；仅建议性输入，不改安全门／人审门（ADR-012 四条护栏不变）。

## 7.16 阶段十五：Worker 选型与有界无人值守（proposed，2026-10-15）

目标：把北极星"全自主交付（渐进自治）"推进到 **L2 有界无人值守**——在白名单任务类上无人值守执行，
人工只保留例外点（Plan 确认 / merge 决策 / 失败审查）。

依据：[Worker 成熟度评估](design/worker-agent-maturity-assessment-20261015.md)（行业一手数据 + 自栈 1762 条
bench 读数）、[L2 需求草稿 v0.1](design/l2-bounded-unattended-requirements-20261015.md)。

| # | 事项 | 状态 | 说明 |
|---|---|---|---|
| U1 | Worker 锦标赛 | **基建已实现（2026-10-21，67 测试全绿+门禁过，spec 8/8 AC）**：codex/openhands backend（默认关）+ `tools/worker_tournament.py`；真机冒烟（2026-10-21 smoke×2 臂）：**管线 PASS（含中断恢复实战）**，能力数据无效（误入共享代理、秒败形态；重跑须代理空闲或直连）；codex 真机冒烟阻塞（shim+无密钥）；重跑 #2（smoke-valid）：B5/B6 直连形态不可达（pi/opencode 的 zai provider 已被并行会话删、无 API key），替代组局 claude-代理臂＝有效（当前本地栈 0/7 真实读数）×dsh 臂＝无效（CLI 0.2.0 破坏）；重跑 #3：zai provider 已恢复（pi 重建+opencode 零配置）——**pi-zai 臂有效：pass 6/7、AD 5/7、Cost/AD $0.0258（首个有效能力读数）**，opencode 臂根因＝CLI 升级参数不兼容。**✅ 2026-10-22 修复闭环＋首轮有效锦标赛（smoke-b5b6 三臂全有效）：opencode-zai AD 7/7·Cost/AD $0.0041 ／ pi-zai 6/7·$0.0249 ／ dsh-zai 5/7·$0.0058**（全直连 z.ai 同门禁；修复＝opencode 去 --pure、dsh 本地二进制+llm-pi-ai 适配器+maxTokens 钳制、--config-file 实装；测试 299 绿）——详见 spec §8。**⚠️ 正式批（decision×repeat2×三臂）2026-10-27 首跑止损：z.ai API 按量与 coding plan 双通道 429（1113 余额耗尽，10-22 后耗尽），归档 invalid-workerT-zai1027-20261027/；重发唯一解锁＝充值/续订，配置资产保留即发** | 同一批真实任务/同一门禁，对比 Claude Code+Opus 5.5（主）vs Codex+GPT-6 Astra（影子）vs OpenHands（自托管 POC）；判据 AD/HI/失败形态/$/pass，**不比 SWE-bench 分** |
| U2 | 长跑硬化 | `proposed`（**ADR-020 已立项 2026-10-27**：P0 波次级对账/P1 attempt 级断点切分，签署修订区留白） | durable state + checkpoint/resume；`recover` 语义扩展到长任务窗口 |
| U3 | 无进展加固 | **P0 已实现（2026-10-27，ADR-019，`33416db`）**：watchdog_v2.py streak/dup≥3 合成负反馈/tool_history pin 已接线 executor（verify_state v3 向后兼容，默认开不阻断） | watchdog v2（轮级 no-progress/重复动作）+ `dup≥3` 合成负反馈 + 工具历史 pin |
| U4 | 双验证 | **P0 已实现（2026-10-27，`33416db`）**：dual_verify.py + `verify-dual` CLI——冻结验收测试 sha256 校验后独立沙箱复跑（judge != candidate），verdict 含 disagree_pass（假成功嫌疑，U6 门证据源）；运行时 probe 复跑挂后续 | 复用 §7.15 Spec-to-Test 的**冻结验收测试**（ADR-012，默认关）作为独立 oracle + 通用 probe 复跑 + 独立复核；`judge != candidate` |
| U5 | Jev 决策门接入 | `proposed`（**ADR-018 已立·设计冻结**，Accepted 硬前置=M0.5 重跑达标） | 权限批复/工具选择/`needs_human` → 人工队列；接入 runtime 属边界变更；默认关影子先行+本地级联零外发 |
| U6 | L2 白名单试点 | `proposed`（**配套件已落**：场景包框架 ENT-7 P0＋l2_gate_report 四门读数器 2026-10-27；**能力边界声明**：本项＝[开发主体能力评估](design/agent-go-dev-entity-capability-assessment-20261027.md)第一梯队的产品化视图） | 3 类（CI 修复/依赖升级/测试补全）三阶段；放行门：AD≥95%、零 P0、HI≤0.5 次/任务、false-success≤2%；交付物含**场景包产品化**（ENT-7：三类场景一键封装，对标 WorkBuddy 技能包模式，2026-10-26 补入——试点数据直接成为包内容） |

**变更门禁回答**（§2.2）：①提高 AD？U1–U4 直接作用于交付率与假成功，U6 是产品目标本身。②降低 Cost/AD？
U1 可换更低成本 worker，U2/U3 减少 token/时间失控。③降低人工/失败率？U3/U4/U5 分别治无进展、验证
误判、权限审批。④真实场景与验收？白名单 3 类 + 每类 ≥30 任务基线 + 需求草稿 §6 门槛。⑤增加复杂度/
故障面？全部默认关/影子先行；U5 需 ADR；merge 永远是人工例外点。

**边界**：本条不改变 M1–M4 主链路；不承诺开放 feature 开发与无人值守 merge；行业数据口径见评估文档 §7。

## 7.17 阶段十六：企业组织面与工作流对接（proposed，2026-10-26）

目标：把「私有化、可审计、模型无关的交付编排层」从单机形态推进到**部门级（10–50 人）企业工作流**——补齐横切组织面（身份/问责）与域级 adapter，使五大企业能力域（需求/架构/过程/质量/数据治理）可经既有标准对接面（MCP Server/Client、CLI JSON、Web API、文件契约）接入，不改主交付链路。

依据：[企业落地审计与竞品调研 2026-10-26](in/enterprise-landing-audit-20261026.md)——市场侧（Gartner 2026 企业级 AI 编码代理新品类、约 $10B 年化；OpenHands Enterprise「Agent Control Plane」同赛道且无垄断者；国内编排级平台空缺）＋能力侧（五域对接审计：内侧建成、外侧缺 adapter）＋理论侧（多智能体组织讨论稿 2026-10：三层分离——协调可涌现/工件单一事实源/问责必须设计；责任链终止于人类）＋品类侧（§8 WorkBuddy 调研：技能包/触发器/IM 审批三模式借鉴，2026-10-26 二次补充）＋知识侧（§9 wiki MCP：ENT-5 一源两视图与收割通道底座）。需求全文见 PRD §4.11（F-ENT 组）。

| # | 事项 | 状态 | 说明 |
|---|---|---|---|
| ENT-1 | 身份与多用户底座 | `proposed`（**ADR-016 已 Accepted 2026-10-27**；P0 切片已落：rbac.py 四角色+trusted_header+审计导出） | OIDC/SAML SSO + RBAC（admin/viewer 外增 operator/approver）+ 审计导出（任务/决策/审批/成本四类）；身份进入 metering/decision_log/web_audit 全链路——HI 指标可归属的前提；企业采购 P0 硬门槛。现有 token 双角色机制为地基 |
| ENT-2 | 责任注册表 | `proposed`（**ADR-017 已 Accepted 2026-10-27**；P0 切片已落：agent_spawn 登记→events+registry 查询；fail-closed 分阶段） | agent/子代理创建时同步登记：发起人/任务域/权限边界（引用 ADR-011 两轴）/升级路径（指向人类例外点）→ events 流可检索；讨论稿设计清单中唯一完全空白的构件，实施成本低（数据管道现成）；责任链终点必须是人类 |
| ENT-3 | 角色章程与扩展角色卡 | `proposed` | agents/<type>.json 升格为章程（版本管理+变更审批）；新增四张第二层角色卡（BA/PMO/DevOps/知识管家，纯配置层复用 role_skill_map）；问责面角色明确不映射为 agent（由 ENT-1/2 机制承载） |
| ENT-4 | 企业集成 adapter | `proposed`（**P0 已大量落地 2026-10-26/27**：事件触发器 ✅triggers.py；GitLab 工单 ✅issue_link_gitlab.py+`--platform` 分派；扫描器 ✅verify_chain.scanners+ChainEvalStrategy；连接器目录 ✅`connectors` 命令+Web 配置中心子块；**剩 IM 审批通道待用户飞书/钉钉凭据**） | 工单：Jira/GitLab 至少其一接 issue_link（复用 ADR-015 平台无关事件模型，默认关）；质量：verify_chain 挂企业扫描器（静态/SBOM/安全）；规范注入走 MCP client 不另建通道；**事件触发器**（issue/CI/定时→看板队列，无人值守前提，2026-10-26 补入）；**IM 审批通道**（例外点审批经飞书/钉钉卡片，AAMP 绑定状态机参考，不做 IM 任务入口）；**连接器目录**（MCP server/adapter 清单面）；全部可独立禁用，IM 断链退回 Web 台 |
| ENT-5 | 知识治理收口 | `proposed`（**owner/有效期字段 ✅＋收割链路闭环 ✅ 2026-10-27**：13 条提案 11 批 2 拒入 agent_go-wiki 复核过门待人 commit；📚知识 tab Web 面已落；重约仍挂 T07 触发线——带解法条目停滞 13 条） | problems/decision_log 增 owner+有效期字段（补全半衰期保鲜契约）；人读视图（一源两视图，**底座＝wiki MCP 方案**：wiki-template 起 agent_go 独立 vault，Obsidian 人读+MCP agent 读，problems 收割走 propose 通道——审计 §9）；KnowledgeStore 重约按 T07 口径（30 条/带解法 13 条积累中，两轮 ROLLBACK 为当前基线）；元知识保鲜归知识管家 |
| ENT-6 | 部署打包 | `proposed` | Docker/systemd 部署单元 + 单机→部门级并发画像与资源基线；不承诺 HA/多实例 |
| ENT-7 | 场景包产品化（2026-10-26 补入，WorkBuddy 技能包模式） | `proposed` | L2 白名单三类封装为一键场景包（spec 模板+worker 配置+验证集+门禁阈值+成本基线，`run --pack` 级门槛，新环境首单 ≤10 分钟）；首批 ci-repair/dep-upgrade/test-backfill **与 U6 同批场景**，试点数据直接反哺；包有版本、门禁不静默变更、离线可分发；需求见 PRD F-ENT-7 |

**变更门禁回答**（§2.2）：①提高 AD？ENT-4 验证链企业扫描器直接治假成功（false-success≤2% 是 L2 门之一）；ENT-5 知识注入已在 A/B 中证 ADR 0.914→0.983（成本门未过，重约待知识库积累）。②降低 Cost/AD？ENT-4/5 降低人审与重试成本；ENT-1 使成本可按人/部门归属，是成本治理前提。③降低人工/失败率？ENT-1/2 使 HI 可归属可度量（无身份则指标失真）；ENT-5 人读视图降审查时间。④真实场景与验收？落地三档判定（审计 §5）：单机试点＝今天可用、部门级＝补 ENT-1/4/6、组织级＝明确不支持；首个企业场景包＝U6 白名单三类。⑤复杂度/故障面？全部不改主交付链路（adapter/配置/注册表层）；ENT-1 为新增横切面、ENT-2 为数据契约变更，均须 ADR；全部默认关/独立交付，与 U1–U4 不抢关键路径。

**边界**：不承诺组织级（500+ 工程师）铺开与无人值守 merge；不新建 agent 专用知识库（一源两视图）；问责面基础设施化、不做进 agent。与阶段十五合流点：**U5（Jev 决策门）＝问责层的 agent 侧接口；U6（L2 白名单）＝额度表+例外点的最小组织验证、首个可售场景包**——ENT 组为其提供组织面前提。**架构视图**：[architecture.md §S10 三平面与角色-知识同址架构](architecture.md)（2026-10-26 review——ENT/U 组在三平面上的投影与四条架构红线）。

## 7.18 L2→L3 Spec-Anchored（designed；第一刀已实现，交付门未实现）

**目标**：只对显式 `spec_mode=anchored` 的任务，在原 Accepted Delivery 判定上追加规格门；无 Spec / 非锚定任务保持现有交付语义。近期不做 Spec-as-Source。

**需求基线**：[Spec-Anchored 需求规格 v1.4](design/spec-anchored-requirements-20261119.md)（2026-11-20；在冻结的 v1.3 上补充四项契约澄清）。第一刀只固化输入契约；文档冻结不等于交付门已实现，也不等于第二刀已获放行。

**ADR 门禁**：第二刀前置为 **ADR-025「Spec-Anchored 交付门与证据 / 范围契约」**，已于 2026-11-20 **Accepted**（[ADR-025](design/adr/ADR-025-spec-anchored-delivery-gate.md)）；前置已满足，第二刀按附录 A 的泳道与波次实现。ADR-023 是 effects / observe / stage 决策，与此交付门无关。

| 切片 | 范围 | 状态 / 前置 |
|---|---|---|
| 1. 模式、AC 语法、不可变快照、范围声明 | 唯一 `resolve_spec_mode`；锚定模式 AC 行门；按原始字节哈希的不可变快照、`meta.spec_snapshot` 规范路径校验；`in-scope` / `do-not-touch` L1 声明语法和路径段匹配；无 Spec 回归测试 | ✅ 已实现（2026-11-20，`spec.py` + CLI + 4 个单测文件；全量 4083 绿）；不改变交付状态 |
| 2. 合取门与事实生产者 | `finalize_delivery` 收口全部 writer；持久化 `delivery_evidence`（route、PR head/base SHA、merge kind/commit/target tip/first+second parent）；冻结 `delivery_commit` 并核验交付关系；验证循环产生带结果 ID/HEAD 的逐 AC 证据；人工检查命令；偏差决议事件；交付前范围 diff | ✅ 已实现（2026-11-20）：L1 事实/门、L2 写入口收口（`finalize_delivery` + recover）、L3 验证证据、L4 范围 diff / 交付身份、L5 `spec check` / `deviation resolve`；全量 4149 绿 |
| 3. 修订、PR 身份与真实任务验收 | 按哈希保存旧正文（`spec revise`）；新哈希重验；PR 正文 `Spec`/`Spec-Hash`；AC-017 脱敏证据模板 | ✅ 已实现（2026-11-20）：REQ-012/013 有单测；AC-017 仍需一条真实锚定任务记录（模板见 `docs/evidence/spec-anchored/README.md`） |

**范围 diff 契约**：任务级始终比较 dirty-baseline 处理完成后记录的 `meta.base_commit` 与冻结的任务侧 `meta.delivery_commit`，不比较 `explicit_merge_commit` 的整棵树。`meta.delivery_evidence` 持久化 route、delivery SHA、PR head/base SHA，或 `merge.{kind,explicit_merge_commit,target_branch,target_tip_sha,first_parent_sha,second_parent_sha}`；recover 按该记录和 Git commit 对象校验。显式 merge 必须验证第二父提交等于 `delivery_commit`（fast-forward 时 merge SHA 等于 delivery SHA，target tip 是其祖先）；因此 target 在任务期间前进的第一父提交不会混入范围 diff。分支已删除或移动时，只有记录与对象仍可验证才能复算；否则 fail-closed。该替代只适用于范围复算，原 Accepted Delivery 对 delivery branch 的条件仍独立生效。目录范围按路径段匹配；每个变更路径须命中至少一条 in-scope 且不命中 do-not-touch。rename 按旧路径删除 + 新路径新增检查。`meta.spec_snapshot` 必须等于按哈希构造的规范相对路径，路径不符或符号链接不能通过事实加载。细节以需求规格 §3.3、§3.9 为准。

**切片计划与编排**：三刀各自的开工契约已就位——[slice-1](tasks/task-spec-anchored-slice-1.md)（已实现）、[slice-2](tasks/task-spec-anchored-slice-2.md)、[slice-3](tasks/task-spec-anchored-slice-3.md)；并行泳道、接口冻结与波次见 [ADR-025 附录 A](design/adr/ADR-025-spec-anchored-delivery-gate.md)。第二刀在 ADR Accepted 前不得动代码。

**验收与度量**：自动化 AC 全绿后，须用真实锚定任务完成 AC-017；原始工件留在用户任务目录，脱敏摘要提交到 `docs/evidence/spec-anchored/`。ADR-025 必须规定 `accepted_delivery` 按 `spec_mode` 分层报告并单列锚定任务成功率；不得把两种严格度混成同一趋势。实现与真实任务验收完成前，对外仍只称 Spec-First。

## 7.19 需求入口：Spec 质量保障与多任务依赖编排（proposed，2026-11-20）

**目标**：补齐「产品需求进入系统」这一段，使「一段需求 → 拆解 → 多任务按序交付」可用且
可信。不扩大执行能力，只修入口的质量与顺序。

**依据**：登记前对入口链路做过实测核对（[规格 §0](design/requirement-intake-requirements-20261120.md)）：
① 拆解产物默认过不了 L1（章节长度 9/6/19 字符 vs 门槛 20/15/30），而 `run --spec` 遇 L1 error
即退出，`--auto-create` 的卡片只能降级为按描述派发；② 卡片无 `depends_on` 字段，`batch`
按创建顺序串行且失败即停，跨卡顺序全靠人排；③ `batch_runner` 与 `task_runner` 都曾丢弃
`spec_path`（`task_runner` 已于 2026-11-20 修复）。

**需求全文**：[需求入口能力规格 v0.1](design/requirement-intake-requirements-20261120.md)
（CAP-RI-1~8 / RI-REQ-001~017 / AC-RI-001~020 / 五刀拆分）。

| # | 事项 | 状态 | 说明 |
|---|---|---|---|
| F-REQ-1 | Spec 生成质量保障 | `proposed` | 生成时注入仓库文件清单/测试布局/L1 门槛原文/canonical 章节名（不注入文件内容，避免 N5 类供给反噬）；生成后 `validate_spec_l1` + 有界修复 1 次（禁删验收/范围/AC）；四级 `spec_status` |
| F-REQ-2 | 建卡与派发闸门 | `proposed` | 仅 pass/warn 自动建卡，fail 进 `needs_human[]`（CLI 非 0）；派发前用当前文件重算 L1，不吃旧结论 |
| F-REQ-3 | 卡片依赖声明 | `proposed` | `depends_on: [card_id]`，写入校验存在性/自依赖/环；旧卡片缺失即空，不回填 |
| F-REQ-4 | 依赖编排与级联阻断 | `proposed` | 新 `kanban orchestrate`：拓扑波次 + **依赖满足用 Git 祖先检查**（`explicit_merge_commit`/分支 tip/`pr_head_sha` 是否为 target tip 祖先；`accepted_delivery` 只作前置过滤）+ 上游失败下游不启动；`--allow-unintegrated` 为显式危险开关；成环整批拒绝 |
| F-REQ-5 | 串行安全基线 | `proposed` | 同一 repo 严格串行（`base_commit` 取启动 HEAD，并行会冲突/丢更新）；跨 repo 才并行，默认仍串行 |
| F-REQ-6 | `batch` 缺陷修正 | `proposed` | `--spec` 传递已于 2026-11-20 修复（需补回归锁住）；本项仅剩 `BatchItem.as_dict()` 补 `spec_path`；`batch` 的失败即停与 `--keep-going` 语义不变 |
| F-REQ-7 | merge 委托（模式 A/B） | `proposed` | 默认模式 A：跑完一波即停，返回 `pending_merge[]` 等人工 merge（人介入 ≈ 波数−1）；模式 B `--auto-merge` 显式授权，五条件全满足才自动合并并逐次写 `decision_log` |

**ADR 前置**：**[ADR-026](design/adr/ADR-026-requirement-intake-and-dependency-orchestration.md)
已于 2026-11-20 Accepted**，冻结卡片数据契约（`depends_on` / `spec_status`）、
依赖满足判据（Git 祖先检查）、模式 A/B 的 merge 委托边界与回滚路径；F-REQ 组前置已满足，
实现按附录 A 五 lane 编排。ADR-026 同时纠正了需求草稿的两处错误：`accepted_delivery`
可因「仅创建 PR」为真、以及 `--require verified` 与「先合并后开跑」自相矛盾。

**实施进度（2026-11-20）**：**L1–L5 全部完成**。L5 完整扫描发现 G1（AC-RI-001~008）
此前整块未实现（`requirement_decompose.py` 无 L1 闭环），已按 ADR-026 §3.1 补齐
（事实注入 / L1 闭环 / 有界修复 / 四级 spec_status / 建卡闸门）。现状：**AC-RI-001~036
全绿（36/36）**，全量 4270 绿、ruff 零新增；真实看板 dry-run 与端到端波次判定已验证
（[L5 验收报告](evidence/requirement-intake/L5-acceptance-20261120.md)）。

**未完成项（对外口径）**：真实 LLM 全链路（拆解 → 执行 → merge）与模式 B 自动 merge
需要在专用仓库上人工授权验证；在此之前**不得宣称「产品级需求输入已可用」**。

**明确不做**：PRD → 多层 epic → 任务树的自动分解；Spec-as-Source；跨任务工作区共享或
cherry-pick 产物传递（与 ADR-001/ADR-002 冲突）。

**度量**：拆解成功率（pass/fail 占比）、修复触发率与生效率、编排阻断率单列统计；不与
Accepted Delivery 混比（口径同 ADR-025 §2.8）。

## 8. 扩展能力决策门

以下能力暂不排入固定实施日期，只在 M3 完成后按实验结果决定。

### 多 Backend / Agent Runtime

状态：从“暂缓”提升为“阶段十三：accepted（有条件）”；B1-B8 全部落地（2026-09-05），B5 双臂 bench 证明 pi backend 不劣化（pass 持平 83%），pi / opencode / zcode / dsh 可经 worker_backend / 路由配置可选启用，默认路径仍为 claude；五臂 golden 批量齐备（claude 10/12、pi 10/12、opencode 12/12 dedup 后、zcode 首跑 10/12、dsh 首跑 11/12）；B8 dsh 落地时同步完成 ADR-010 阶段 1（harvest_trajectory 钩子实战验证，dsh 为首个 full-fidelity 轨迹数据源）；Go 套餐评估待额度重置。

触发条件（满足其一即启动）：

1. AgentLoop 补齐 verification/scope/stuck/ACI 工具集后，在 canonical 简单任务上通过 A/B 验收（通过率不劣化、成本下降）。
2. 出现明确满足最小契约的开源 backend（如 Pi），且接入 PoC 在 5-10 个 canonical 任务上跑通。
3. 真实用户场景要求使用非 Claude Code backend（如本地模型、成本约束、合规要求）。

决策标准：

- 必须证明新 backend 不降低 `Accepted Delivery Rate`。
- 必须证明新 backend 不提高 `Cost per Accepted Delivery`（或提供不可替代的非成本收益，如可用性、合规性）。
- 必须降低对单一黑盒 runtime 的依赖风险。
- 接入必须走标准 backend 接口，不得成为新的硬编码特例分支。

当前候选评估：

- **Pi**：[Pi Agent Harness](https://github.com/earendil-works/pi) 已满足最小契约（headless `-p`、`--mode json/rpc`、多 provider、可指定 worktree、内置文件/shell/探索工具）。优先作为 Claude Code 平替 backend 接入。
- **OpenCode**：有子 agent 和权限模型，但文件编辑精度和 git 集成弱于 Pi，作为第二候选。
- **SWE-agent**：更适合单 issue harness，与 agent_go 的 plan/decompose 层冲突，不直接作为 worker backend，但其 ACI 设计可用于改进 AgentLoop。

### KnowledgeStore

先做 A/B 实验：无历史经验 vs 注入历史验证命令和失败模式。只有在 Accepted Delivery Rate 提升、成本不劣化且错误知识可淘汰时，才进入产品化。

M2 产生的 `failure_pattern`、`effective_strategy` 和 `no_progress` 只是候选数据，不代表已经建立 KnowledgeStore。

### Spec 闭环

Spec 闭环的历史弱正 ROI 基线见阶段 B；L2→L3 的需求、切片、ADR 门禁和度量口径统一见 §7.18，避免维护第二份实施计划。

### Reviewer 灰度

只对高风险任务开启，必须证明人工审查时间下降或 Accepted Delivery Rate 提升，且 review cost 不超过主任务成本的 20%。

### Branching Workflow

仅在 hard 任务存在可识别的策略分叉、且主路径失败有明确替代方案时启用。分支预算必须独立计量。

局部重规划是 Branching 的前置能力，但最多允许一次，且必须继承父任务预算，不允许递归扩张任务图。

### 语义 Goal

Goal 分为 Goal Contract、Goal Recommendation、Goal Policy 和 Goal Evidence 四层。Goal Contract 默认生成，用于 Plan、verification、治理和交付追踪；Goal Loop 不对所有任务默认开启。

分阶段落地：

1. **Goal Contract 标准化**：从 Task/Spec/acceptance/verification 生成 `goal_contract`，写入 Plan/Subtask/meta，并在 status/review/replay 中可见。
2. **Goal Policy Auto**：增加 `auto|off|force|hook` 策略；Planner 只提供 recommendation，用户覆盖优先，系统确定性策略负责最终解析。
3. **Provider Adapter**：统一 Claude CLI 原生 Goal、Claude Agent SDK、Kimi Code Goal 和 agent_go internal watchdog 的状态、预算、轮次和退出原因。
4. **真实任务 A/B**：用 10-20 个长任务比较 Goal off 与 Goal auto/force，只有 Accepted Delivery 不下降、成本可接受、人工介入下降、false-success 接近 0 时，才扩大默认范围。

当前 `--goal` 保留为显式 force 兼容入口，`--no-goal` 保留为 off 覆盖入口，Goal 默认仍关闭；Goal 不得绕过 Plan Preflight、verification、commit、pipeline、delivery 或 Accepted Delivery 判定。

**A/B 实验结论（2026-08-12，3 任务 × 2 模式小样本）**：6/6 全部 DELIVERY_READY，两臂成功率无差异；force 模式平均成本高 ~30%（仅在实际触发多轮继续时）；goal_turns 计量正确（5/0/8）。小样本不支持默认启用，`goal_policy.policy` 保持 `off`。详见 [goal-ab-experiment-2026-08-12.md](archive/design/goal-ab-experiment-2026-08-12.md)。

### 局部重规划与策略重置

执行前的 Plan preflight repair 已作为 M2 可靠性能力落地：只修复确定性 Plan 缺陷，最多自动修订一次，不能删除需求或放宽验收约束。执行中的局部重规划已落地为 C3（无进展/错误模式重复/变更规模异常时提出一次拆分修复建议，默认先请求人工确认）；**"自动策略重置"（headless 免确认自动执行拆分修复）已具备且默认关**——`verification.replan.auto_apply=false`（显式置 true 才自动执行，且仍受"最多一次、继承父预算、不扩大任务图"三条契约约束，tests/test_replan.py 覆盖默认关与 auto 执行两条路径）。是否对真实任务默认开启属阶段 D 决策（待放行门）。

### MCP/Office/IDE/CI 扩展

只有存在真实用户场景、端到端验收和独立成功率指标时进入 roadmap。功能接入不等于产品成功，必须能证明对 Accepted Delivery 或人工成本有贡献。

### 本地模型生命周期管理

弱模型 worker 实验（goal_ab，2026-08-12）已证明本地模型（经 llama-defender 代理）可作为生产 worker 后端，但启停/切换/监控依赖人工操作 manage.sh。将本地模型纳入 agent_go 管理，分阶段落地（设计：[local-model-management-design.md](design/local-model-management-design.md)）：

1. **P0 只读管理面**：`agent_go model status/list/current/diagnose`；分级诊断（proxy/backend/模型漂移）。
2. **P1 启停与切换**：`model start/stop/switch`，切换四步原子序列（switch→stop-backend→reload→start-backend）+ 失败回滚 + 活跃任务并发保护。
3. **P2 服务保活 + Pipeline 集成**：诊断→修复阶梯（reload→start-backend→restart，逐级幂等升级）；pre-flight readiness；`auto_start`/`auto_repair`；**Plan 前模型感知快照注入 planner**（本地不可达时按云端路由，fail-open）；执行中不打断在途任务。不可达且修复失败时明确归因 `infrastructure_failure`。
4. **P3 监控**：status 面板 + web 页面展示后端健康与 ttft 指标。

默认 `local_model_manager.enabled=false`，不改变现有 difficulty→worker_models→worker_backends 路由语义。**P0 已落地（2026-10-05，只读管理面）**：`agent_go/local_model.py`＋`agent_go model status/list/current/diagnose`（六级别诊断＋建议命令；只读、默认关、fail-open；tests 23 例；真机只读冒烟 healthy）；**P1（start/stop/switch）** 落地前需真机验收＋活跃任务并发保护；**P2（repair＋pre-flight＋plan 快照注入）属 runtime 边界变更，需独立 ADR**；P3 待排。

### H3 自进化

在 KnowledgeStore、失败分类和指标冻结之前不启动。没有可信历史数据，自进化只会放大测量错误和错误经验。

**第一条具体回路已登记（2026-10-05，规则迭代回路）**：jev 复核排序试点第二阶段（[需求文档 §9.4／O-12](design/jev-review-triage-pilot-requirements-20261005.md)）提供"可信历史数据"一项的实现路径——人工真值标签＋弃权探针（规则覆盖边界）＋冻结指纹可复算；产物为**规则候选**，四道闸：①标签源只许人工/程序化真值（禁止用 jev 输出标注，jev 仅作"规则不够用"的指针）；②留出验证（≥100 条带标签、跨批）且旧样本不得回退；③以代码＋测试落地并走信任指标门＋边界 ADR；④每次扩张后按同一预注册判据重度量（jev 增量区应收缩）。KnowledgeStore 仍是 H3 的独立前置（C4 已 ROLLBACK）。**实现方案已出（2026-10-05）**：规则集管线概念设计 [rule-set-pipeline-design-20261005.md](design/rule-set-pipeline-design-20261005.md)（受限 DSL／清单／影子→生效两态／四闸／P0–P2；范式＝运行中 tdd 臂实测 tdd 7/10 vs nudge 2/10 vs plain 1/10、配对零负）；立项＝O-14（Go/Conditional 后与 O-12 同批；P1 起需新 ADR）。**✅ P0 已落地（2026-10-05，离线；同日补强）**：`agent_go/rule_set.py`＋`tests/test_rule_set.py` **41 例**；CLI `python3 -m agent_go.rule_set`（生成→导入→复算全链冒烟通过）；补强＝`replay` 产可复算 `holdout_sha`＋`promote --report` 盖章校验、候选数值阈值分位点上限 20；零 runtime 接入（`shadow_evaluate` 为 P1 接入点）；module-catalog／spec.md 已同步。**下一步（P1）**：影子接入 review triage 后置点，只记 `rule_decisions.jsonl`——**门已就绪：[ADR-014](design/adr/ADR-014-rule-set-execution-plane.md)（Proposed，Accepted 后方可接入）**。

## 9. 暂缓清单

在 M0-M3 通过前，以下事项不进入关键路径：

- ~~多 Runtime Worker~~（已提升为阶段十三并于 2026-09-05 `accepted（有条件）`，B1-B8 全部落地，见 §7.14）
- IDE 插件
- 完整项目管理和 issue 生命周期
- 自动 Skill 蒸馏
- 自动编排拓扑自演化
- 多方案探索模式
- 大规模 Office 能力扩展
- 以 benchmark 排名为目标的模型扩展

已有功能的安全修复、正确性修复和必要测试不受此限制。

## 10. 关键风险

| 风险 | 影响 | 对策 |
|---|---|---|
| 交付分支语义错误 | 用户拿不到可合并代码 | M1 真实 Git 端到端门禁 |
| KPI 口径再次漂移 | 错误模型和成本决策 | Metric Freeze Gate + schema version |
| 成本控制误杀 | 用户不再信任自动执行 | L1/L2/L3 分层，预算基线校准后启用 |
| 自动修复无进展 | token 和时间失控 | diff/验证结果无进展检测 |
| 扩展能力分散资源 | 核心交付链路延期 | 新功能必须通过产品价值评审 |
| 历史知识污染 | 后续 Plan 质量下降 | 来源、置信度、过期和人工回滚机制 |
| 多 backend 质量不齐 | 新 backend 未达默认路径能力即启用，拉低 ADR | 标准接口 + bench A/B + 默认不启用，fallback 到 Claude Code |
| 超大模块可维护性 | `executor.py`（~3.1K 行）继续膨胀，改动风险和 review 成本上升 | executor 修复循环拆分已随 B2 完成（backends/dispatch.py）；`web_server.py` 已拆分（2026-09-05 T12：5 模块 + 238 行组合层，行为等价）；executor.py 主体仍挂触发线（>5500 行或单 diff >400 行）；新功能落入新模块而非超大文件（NFR-8） |
| git 对象库并发共享 | 并发 worktree 共享同一对象库，pack/gc 竞争导致偶发执行失败 | `gc.auto` 已禁用；新并发路径必须评估对象库写竞争（NFR-8） |
| 文档与代码漂移 | PRD/roadmap/catalog 与实现脱节，决策依据失真 | doc-sync 规则强制（接口变更同步 spec.md、契约变更新增 ADR）；review 时抽查 |
| worker 供应商锁定/版本漂移 | 换模型即换能力基线，历史对比失效 | 锦标赛保留影子臂；版本变化=重跑基线（G1 版本纪律） |
| 无人值守越界 | 无门禁自动合并/部署导致生产事故 | merge 永远人工例外点；`delivery.merge_strategy` 不自动触发；P0 即回退（§7.16 U6） |
| 企业对接面扩大 | adapter/身份/多用户引入新故障面与安全面（SSO 配置错误、adapter 越权、IM 审批入站伪造） | 全部默认关、可独立禁用且禁用后与现状一致；ENT-1 横切面与 ENT-2 数据契约均须 ADR；IM 通道走绑定状态机（pending→ready 幂等）+来源校验，断链退回 Web 台；问责面基础设施化不做进 agent（§7.17） |

## 11. 当前决策

当前关键路径为：

```text
M0 产品契约与指标冻结  ✅ accepted
  -> M1 交付闭环        ✅ accepted
  -> M2 核心可靠性      ✅ accepted
  -> M3 真实任务验证    ✅ accepted
  -> M4.5 模型池化      ✅ accepted（hard 94.4%、方案 B）
  -> 阶段八 诊断数据面   ✅ 完成（2026-08-19）
  -> 阶段九 谦逊层       ✅ 完成（信任指标放行门已立）
  -> 阶段十 Web 全功能   ✅ 完成（Golden Path 验收 + 协作扩展）
  -> 阶段十一 决策辅助   ✅ M6.1-M6.5（建议层，M6.6 明确不做）
  -> 阶段十二 看板编排   ✅ W1-W4（分类器/派发回流/计划确认审批/自学习与成本自适应）
  -> M4 goal 回溯       ✅ accepted（2026-08-20，compute_goal_adherence）
  -> M5 问题跟踪        ✅ implemented；Issue 联动（原 M6）deferred
  -> 阶段 B spec 闭环   ✅ 冒烟弱正 ROI，留轻量
  -> L2→L3 Spec-Anchored 设计已冻结（v1.4）；ADR-025 待起草/Accepted，第二刀受其门禁
  -> 阶段 C 智能闭环    C1/C2/C3 ✅ + C4 KnowledgeStore A/B smoke ✅（葬礼回写链路已闭环）
  -> 阶段 D 自治决策    → 信任指标放行门达标 + B1 决策后
  -> 阶段 E Spec-as-Source  仅试点
  -> 阶段十三 多 Backend 架构  ✅ accepted（有条件，B1-B8 全部落地；Go 套餐评估待额度重置）
  -> 阶段十五 Worker 选型与有界无人值守  → proposed（U1–U6；入口＝U1 锦标赛）
  -> 阶段十六 企业组织面与工作流对接    → proposed（ENT-1–7；与 U5/U6 合流；不改主链路）
```

下一阶段推进队列（2026-09-05 重排，按优先级）：

**已完成主线**（保留口径备查）：bench 交付闭环 ✅（2026-08-20，`--with-delivery` + 首个 ADR 基线 `delivery-20260820`）；M4 goal 回溯 ✅；C3 局部重规划 ✅（2026-08-21）；阶段十三 B1-B8 ✅ + 五臂 golden 批量齐备（claude 10/12、pi 10/12、opencode 12/12 dedup 后、zcode 首跑 10/12、dsh 首跑 11/12，B6/B7 $0）。

**立即可做（无外部依赖，按序推进）**：

1. ~~**B8 dsh 冒烟 → DSHBackend → golden 6×2**~~ ✅（2026-09-05 轨道 A 全部完成）：冒烟双任务通过（审批模板=DSH_PERMISSION_MODE + z.ai 直连 glm-5.3-flash，本地代理 wedge 绕过）→ DSHBackend 16 例单测 → **golden 6×2 首跑 11/12**（唯一失败为 planner 臆测被规划门拦下，非 dsh worker 失败；~420s 快于 claude/zcode）；**ADR-010 阶段 1 同步落地并实战验证**（trajectory jsonl 每子任务落盘，151 事件/26 step）。五臂对比齐备，详见 [stage13-b8](design/stage13-b8-dsh-assessment.md)。
2. ~~**mcp_client 代理工具模式**~~ ✅（2026-09-05 T08）：`mcp__proxy` 单工具（list/describe/call，~200 token）替代全量 schema 注入，默认 proxy 模式、`mcp_client.tool_mode=full` 可回退；仅接 agent_loop 注入点，消费降级语义不变（tests +16 例）。
3. **C4 前置修订：知识注入 KV-cache 稳定快照**（pi 插件借鉴②）→ 然后 **C4 KnowledgeStore A/B**（delivery-20260820 基线两臂对比）。⚠️ 顺序敏感：C4 绕过此修订直接启动会导致注入口径返工（逐轮重建打爆本地模型前缀缓存）。✅ 前置修订已落地（2026-09-05：`knowledge.snapshot` 默认开，`resolve_repair_knowledge` 快照冻结 + 注入块移至 TASK.md 后稳定前缀位；tests/test_knowledge.py +6 用例）；✅ **decision 双臂 A/B 完成**（c4-kv-ctl / c4-kv-inj-20260905，29 任务 × repeat 2 × 2 臂，本地代理串行，Ornith-1.5-35B 后端——与 delivery-20260820 Qwen3.8 基线按 Metric Freeze 不混比，两臂内部对比）：ADR 0.914→0.983 ✅（任务级 28/29→29/29，唯一翻转 batch-done），但 $/AD $0.00167→$0.00200（+19.6% > 10% 容忍）❌，可淘汰记录不足 —— 判定 **ROLLBACK**（与 08-21 smoke 同结论：ADR 升、成本门不过；注入参与率 4~6/58 仍低，inj 臂重试 6 次反多于 ctl 4 次，成本差主要来自重试次数而非注入 token）。`knowledge.enabled` 维持默认关，全量重约待知识库积累（T07 口径）。**核账（2026-10-05 实测）**：`~/.agent_go/problems.jsonl` 30 条 Problem、其中带解法（`resolution_summary`）**13 条**（9-05 A/B 时为 4~6/58 参与度）——重约前置在改善，仍受环境窗口约束。
4. ~~**pipeline 本地模型自动限流**~~ ✅（2026-09-05 T09，ADR-011）：本地路由子任务经任务级 Semaphore(1) 自动串行，云端 --parallel 语义不变；判定与 `AGENT_GO_IS_LOCAL` 同源，逃生开关 `pipeline.local_model_serialize`（tests +11 例）。
5. ~~**随手项**：`zai/glm-5.3-flash` 定价覆盖~~ ✅（2026-09-05 T10）：pricing.py $0.15/$0.50（z.ai 标准价）+ MODEL_TIER value 档。
6. ~~**opencode harvester：ADR-010 阶段 1 钩子扩展至第二臂**~~ ✅（2026-09-06）：run() 落盘原始 NDJSON 事件流（worktree 同级 `opencode_events.ndjson`，executor 新实例调钩子故实例状态不可靠），`harvest_trajectory` 防腐翻译为平台事件（合成 turn 边界 + step/tool/usage 词汇，与 dsh 同 schema）；真实冒烟通过（Zen 免费模型，25s $0，10 事件含 cacheReadTokens，第二步 cache 命中 20736 可见）；tests +4 例。claude 黑盒无解、不做。
7. ~~**ADR-010 阶段 2 启动评估**~~ ✅（2026-09-06，[value-check](design/adr010-phase2-value-check.md)）：opencode/Zen 臂 golden 6×1（$0）产出 3 失败 + 1 重试恢复案例；轨迹在 worker 级失败中提供决定性因果信息（直接促成 ISSUE-58 PWD 泄漏 P1 根因确认与修复），dsh plan_gate_blocked 边界案例证明规划级归因需 TaskEvent 补位——**阶段 2 背书启动，切入面收窄为 TaskEvent 骨架事件**；meta.json 投影化维持双写节奏；新待办：per-attempt 轨迹命名（重试覆盖失败 attempt 轨迹）、bench 目录复用异常待查（两条结果指向 0905 旧任务目录，pass 真实性存疑）。
8. **jev 失败子任务复核排序试点（已批准·M0 签署完成 2026-10-05）**（2026-10-05）：离线／B 情境／软排序——对冻结批 failed 子任务产出"内容型根因"复核优先级队列＋双通道弃权探针清单，用预注册判据量出能否**超出粗规则**地省人审；需求与冻结清单见 [jev-review-triage-pilot-requirements-20261005](design/jev-review-triage-pilot-requirements-20261005.md)（**v1.1 已冻结**，§16 签署表／§17 开跑手册）。**题面重冻 v1.1（2026-10-05）**：按官方 cookbook batching 落地 **Q3 `ranking_noul` 第二排序器**（同调用发送、同 state 一次发送；仅探索对照不进判据）——①+③ 形态；因 v1.0 无任何 jev 调用发生，重冻不废弃数据；测试 21 例全绿。**M0 签署（2026-10-05）**：owner／消费方＝jinsongwang；PM 确认 τ=0.60、H1、ROI 门槛、时间盒；**suite＝`decision` × `delivery-20260820` 口径**（29 个互异任务；该口径实测 0.34 failed 子任务/次、$0.0094/次——预试 29 次≈$0.3、正式 ~87 次≈$0.9；**排除低失败臂** c4-kv-inj 2%／arm_cloud 0%）；[ADR-013](design/adr/ADR-013-jev-offline-triage-egress.md) 已 **Accepted**。**✅ 薄版工具已落地（2026-10-05）**：`tools/jev_triage.py`（build/check/packets/call/record/analyze/queue；零网络、零 runtime 写入）＋`tests/test_jev_triage.py` **36 例全绿**（含存根 stdio server 端到端与探针判读）；同日补齐 `--label`（盲标＋单条耗时）、`--import-labels`（整批校验/跨轮合并）、**`--probe`**（程序化探针：干净环境复跑最近一轮验证命令 → `probe.jsonl`——与 runtime 同源的沙箱 env／资源上限、执行前过 `_is_safe_verification_command`、副作用模式默认跳过（`--probe-force` 才执行）、`--confirmed` 才执行、结果不进 state；判读 env_or_harness／content／undecidable，另出 `probe_summary.json` 含探针-人一致率＝探索性指标）、`--call` IPC 健壮性与完整性门集合比对；真实产物冒烟通过（存活 task_dir 批：正确识别 2 条 failed、2 个 task_dir 已清，`--check` 按设计拒绝退化样本）。**预试批首跑中止（2026-10-05，根因＝共享代理争用）**：16:49 启动（decision × repeat 1、`claude-sonnet-4-6`＋`--with-delivery`、parallel 2），至 17:05 仅完成 2/29 且**两条均 timeout（0 条可入池 failed 子任务）**；诊断＝代理（llama.cpp `anthropic_proxy.py` :4000）被并发占用（swe-eval 会话自 14:47 起运行，17 点后代理请求**全部 499**、单请求 **253–297s**），计划调用被拖至超时。本批产出：2 条结果记录（1 通过但计费 $0.22、1 计划期超时）、成本 ≈$0.22、**池零样本**。**重跑条件**：代理空闲（单请求延迟恢复到秒级）后重跑同一命令；批间注意与 swe-eval 不共享代理时段。**核账（2026-10-05 20:5x 实测）**：条件**未满足**——swe-eval 仍在跑（`run_agent.py` 91583 ＋ `claude -p` worker 91629 ＋ `batch_sentinel.py` 95360）；代理 `/api/status` 虽 200/0.5s（元数据端点），但 `/metrics` 近 96 次请求中 **67 次 499**（客户端取消）＝争用特征仍在 ⇒ 继续等其结束再跑预试批（S-1 A/B 同因受阻）。**M0.5 第 2 次尝试（2026-10-22）**：预检五绿后重跑（decision×29，0/29 全灭＝当前代理后端 Qwen3.6 弱于基线）→ 建池 10 条 → **机械门两项 FAIL 止损（H6 对照正=0／粗规则 100%，零调用消耗，fail-closed 实战有效）**；交叉核证 claude-proxy 池同样 正=0 ⇒ 结构性零交付同质形态。重跑条件与归档见 `~/.agent_go/jev/jev-review-jev-m05-pre2-20261022/README.md`。**下一步**：重跑预试批 → M0.5 四件事门（H6／靶方差／对齐／粗规则选择性）。**标注**＝程序化探针（干净环境复跑验证命令）＋LLM 预标注（本地模型优先）＋人工终审三层，真值仍是人，人工 4.5–10 人时（探针与人工标注链已落地；**LLM 预标注 `prelabels.jsonl` 未实现**，选型＝O-13）。**边界**：不进 runtime／verdict／AC，不新增运行时依赖。**第二阶段（O-12，Go/Conditional 后议）**：①数据闭环三件——回包 `model` 版本记录、复核 `outcome` 回写、跨轮 `labels.jsonl`（需求文档 §6.2/§7）；②规则收敛——非机械耦合子集上的特征/规则挖掘（只许人工标签输入，jev 仅作"规则不够用"的指针；多轮累积 ≥100 条带标签后开轮；留出验证）；③落地出口 ADR（新规则若进 review/信号面属边界变更，须单开）。

9. **阶段十五入口 U1：Worker 锦标赛（proposed，2026-10-15）**：用现有 `eval bench` 在同一批真实任务、
   同一门禁下对比主/影子/自托管 worker（判据 AD/HI/失败形态/$/pass，**不比 SWE-bench 分**）；
   结果直接决定 L2 试点 worker 选型。需求与门槛见 [L2 需求草稿](design/l2-bounded-unattended-requirements-20261015.md)，
   行业与自栈证据见 [Worker 成熟度评估](design/worker-agent-maturity-assessment-20261015.md)。

10. **阶段十六入口 ENT-1/ENT-2（proposed，2026-10-26）**：身份与多用户底座（OIDC SSO+RBAC+审计导出，
    企业落地 P0 硬门槛，新增横切面须 ADR）与责任注册表（agent spawn 同步登记→events 流，数据契约变更
    须 ADR，实施成本低）。依赖审计见 [enterprise-landing-audit-20261026](in/enterprise-landing-audit-20261026.md)，
    需求见 PRD §4.11。ENT-3 角色卡与 ENT-5 知识 owner 字段可随 ENT-1/2 顺路小步交付；ENT-4/6 等部门级
    试点需求触发。**2026-10-26 二次补充（WorkBuddy 品类调研，审计 §8/§9）**：ENT-4 扩为五通道
    （+事件触发器、飞书/钉钉 IM 审批〔AAMP 绑定状态机参考〕、连接器目录）；新增 ENT-7 场景包产品化
    并与 U6 合流；ENT-5 人读视图底座定为 wiki MCP 方案；ENT-4 立即可做的第一步＝wiki MCP 配置级接入
    dogfood 路径（`mcp_servers` 一条配置，tool_filter 只读三工具）。**落地编排与 UI 配套评估**见
    [task-list-2026-10-26](task-list-2026-10-26.md)（四轨道并行：问责两链 ADR 先行／工件五件全并行／
    入口面小串行／挂靠触发；UI 总判断＝无新产品表面，唯一结构性改动＝鉴权层）。

**等外部窗口（到点触发，不占当前排期）**：
- ~~Go 套餐额度重置（~09-15）后评估 opencode qwen3.8 臂~~ ✅ **已执行（2026-10-27）**：额度探针 PASS（Go 免费档活）→ golden 6×2 × `opencode-go/qwen3.8-flash`（opencode 后端，直连 Go provider，模型 id 勘误＝Go 档为 qwen3.8-flash/max、无裸 qwen3.8）→ **binary_pass 8/12（66.7%）**，elapsed 中位 78s，成本 $0.22。对照五臂基线（claude 11/12、b5 10/12、b8 11/12）——Go 免费档 flash 差 2–3 任务（add-simple-caching 与 security-hardening 双 0/2，1 条 verification_failure），免费档可用但弱于付费臂。结论：Go 套餐可作为**零成本影子臂/冒烟臂**，不做主交付路径。产物：`results_go_qwen38flash_20261027.jsonl`（source-batch go-qwen38-flash-20261027）。
- 阶段 D 放行评估：A1 口径已修（ISSUE-54 ✅），剩余为**纯样本积累**（≥10 review 决策 + 失败样本），靠真实任务运行自然达成，不刻意刷样本。**判读已跑（2026-10-27，[eval-d1](design/trust-metrics-eval-d1-20261027.md)）：⛔ 暂不放行——四指标均无数据（n=0 真实任务，fail-closed 正确）。测试设计已出：[种子计划](design/stage-d-real-task-test-design-20261027.md)——3 周内 ≥30 真实 delivery、≥10 review、≥5 失败、≥20 盲区标注；最早 11 月下旬出首轮有效判读。****核账（2026-10-05 实测）**：窗口内**真实任务 n=0**（`~/.agent_go` 现存 11 个 `task-*` 全为 fixture/eval_suite 任务）⇒ `review_modification_rate`/`recurrence_visibility_rate`/`blind_spot_hit_rate` 三指标**均无数据**，门未动；样本只能靠真实使用积累，**不得用 bench 数据顶替**（`trust` 默认已排除 bench，`--all` 仅供诊断）。
- zcode 官方独立 CLI 发布后迁移（zai-org/feedback#444）。
- ~~ISSUE-55 巨型模块拆分（web_server 4838 / executor 3103 行）：web_server 拆分等下一个 Web 需求触发~~ web_server 侧 ✅（2026-09-05 T12）：4903 行拆为 web_frontend/web_data/web_ops/web_kanban/web_handler 5 模块 + 238 行组合层，公共 API 行为等价（AST 级验证，tests 225 过）；executor.py 半侧仍登记，触发线不变（**2026-10-05 实测 3514 行**，未达 >5500 行触发线；单 diff >400 行触发线同样按需判定）。

**长期候选**：pi-subagents 式确定性 workflow 脚本（plan 模板固化）；代理层压缩参照 context-mode「工具结果外置 + FTS5/BM25 按需检索」路线（理念借鉴，ELv2 不引入代码）。**ADR-010 阶段 3 已闭合（2026-10-05 核账）**：三项均有落地记录——轨迹归因（`trajectory_signals.py`，2026-09-06）、fork-retry（opencode 臂 `--session` 续跑，2026-09-06；dsh 无 resume 原语明确不做）、三层关联 join 键（平台事件 `session_key`＋子任务详情代理诊断，`5695325`）。

在可信 Accepted Delivery 基线建立前，不对「年度 K1 ≥97%」「$/pass ≤$0.03」等绝对目标做硬承诺。当前实测基线：真实仓库通过率 91.7%（11/12）、$/任务 $0.017；**首个有效 ADR 基线 `delivery-20260820`**（2026-08-20，`--with-delivery` 本地交付闭环）：ADR=0.7045（31/44 valid）、Cost per AD=$0.0171、pass_rate_diagnostic=0.75、first_pass_rate=0.727、timeout_rate=9.1%、delivery_failure=0、human_intervention=0、eval gate 通过（$/pass=$0.0156）。口径：decision suite 29 任务 × repeat 2、worker 经本地代理（Qwen3.8-27B），与 decision-20260812 云端基线禁止直接混比。
