# agent_go 功能架构与流程设计

> 状态：As-Built 主链 + 2026-11-20 概念架构目标态
> 更新日期：2026-11-20
> 关联：[prd.md](../prd.md) · [roadmap.md](../roadmap.md) · [software-development-lifecycle.md](software-development-lifecycle.md) · [architecture.md](../architecture.md) · [spec-anchored-requirements-20261119.md](spec-anchored-requirements-20261119.md) · [spec-closed-loop-design.md](spec-closed-loop-design.md)

agent_go 是 Phase 3–4 的交付编排器：消费已形成的任务规格，隔离执行、验证并交付可审查变更。它不把需求管理、架构决策权或第二套知识库纳入自身。

本文区分两层：

- **As-Built**：当前代码已经承担的功能。
- **目标态**：2026-11-20 概念架构。未落地前不得写成已支持能力。

## 1. 不变量

1. 执行闭环回答“这次交付是否成立”。学习闭环只回答“下次可以参考什么”，不能回写成功状态。
2. 近期目标是 Spec-First → Spec-Anchored，不是 Spec-as-Source。规格绑定和证明一次交付；代码仍可由人或 Agent 修改。
3. 只有显式 `spec_mode=anchored` 的任务才追加规格门。无 Spec 任务继续使用原 Accepted Delivery 判定。该门已实现（`spec_gate.py`，仅在 `spec_mode=anchored` 时追加；需求基线见 v1.4）。
4. 输入按权威使用，不能把所有上下文当成同等约束：
   1. 本次 Task Spec，以及目标仓库已批准的 ADR / 接口契约。二者冲突时停止并交给人。
   2. 目标仓库的代码、测试和配置，表示现状。
   3. 已发布资产：Skill、场景包，以及 archmeta 中有契约和版本的 ABB / SBB。
   4. 经验：Problem、Wiki、历史失败。只作参考，不是指令。
   5. 评测投影：实例历史、分型、模式。默认关闭，不得含答案。
5. 规则和 jev 是决策支持，不是交付裁判。验证退出码、安全白名单和 Accepted Delivery 判定不由它们改写。
6. 人工例外点仍是 Plan 确认、merge 决策和失败审查。

## 2. 功能主链

```text
任务输入（目标 + 可选 Task Spec）
  -> 上下文选择（项目事实 / 已发布资产 / 有限经验）
  -> Plan 生成与确认
  -> 子任务拆解
  -> worktree 隔离执行
  -> 验证 / 有界修复
  -> 交付分支汇总
  -> PR 或显式 merge
  -> Accepted Delivery
        |
        +-> 锚定任务（目标态）：再过规格门
        |
        +-> 收尾只产生候选，不自动发布记忆或资产
```

As-Built 主链是 `Plan -> Decompose -> Execute -> Verify -> Delivery`。交付分支、PR / merge 和 `evaluate_accepted_delivery()` 已落地。架构审查默认关闭；Spec 追踪和 goal 合规度是交付后的正交观测，尚未成为硬交付门。

**产品需求输入的 As-Built 路径**（2026-11-20 核对）：

| 入口 | 能力 | 边界 |
|---|---|---|
| 一句话目标 | `agent_go run <repo> '<task>'` | 项目事实由 analyzer 采集；无结构化验收 |
| 单任务 Task Spec | `run --spec`（L1 准入 + 7 章节注入 Plan） | Spec 未过 L1 直接退出；`--force` 跳过审查 |
| 需求 → 多任务拆解 | Web 看板 `POST /api/kanban/decompose`：LLM 拆 3–8 个功能单元 → 逐单元生成 Spec → 可选建卡 | 只做拆解与建卡，不自动依次执行 |
| Spec → 看板卡片 | `kanban import-spec` / `POST /api/kanban/import-spec` | 卡片携带 `spec_path` |
| 卡片 → 执行 | `POST /api/kanban/cards/<id>/dispatch` → `run --spec`（L1 通过时） | 拆解产物常因章节过短未过 L1，此时按描述派发 |

缺口（未实现，不是文档承诺）：需求级 PRD 不自动分解为多层 Task Spec 树；拆解生成的 Spec
质量依赖 LLM 且不自动加长补全；多卡片依赖编排已实现（`depends_on` 声明＋校验＋拓扑波次，`kanban orchestrate`，见 roadmap §7.19）；需求变更不反向
追踪已有任务。补齐设计见 [需求入口能力规格](requirement-intake-requirements-20261120.md)。

上下文选择和收尾晋升是目标态旁路。它们可以减少探索成本，但不能单独构成完成证明。

## 3. 阶段职责

| 阶段 | 输入 | 输出 | 决策层 | Gate |
|---|---|---|---|---|
| 准入 | 用户目标、可选 Task Spec | 是否开跑；锚定任务的规格快照 | 确定性 L1 / L1.5 | 非法规格或锚定快照失败则不开跑 |
| 上下文选择 | 仓库事实、资产目录、经验索引 | 本次引用清单 | 规则过滤；jev 只标缺口 | 未发布、过期或不兼容资产不注入 |
| Plan | Spec、仓库摘要、资产卡片 | Plan JSON | LLM 生成；规则做预检 | 用户确认；`--yes` 不跳过硬门 |
| Decompose | Plan | DAG 子任务 | 确定性冲突检查 | 依赖环、符号冲突阻断 |
| Execute | 子任务、worktree、已选资产接口 | commit / result | LLM 实现；规则收紧危险动作 | commit 是完成边界 |
| Verify | commit、AC 绑定的命令 | 验证结果 | 命令结果为权威；规则归类；jev 只排序 | 退出码；修复有上限 |
| Delivery | 已验证 commit | delivery branch、PR 或 merge | 确定性判定 | 原 Accepted Delivery |
| 规格锚定 | 规格快照、逐 AC 证据、偏差决议 | 规格门结果 | 纯函数，无模型 | 仅锚定任务；与原判定合取 |
| 收尾晋升 | 失败、决策和重复实现 | Problem / Wiki 提案 / 资产候选 | 人审 | 无自动发布权 |

架构审查保持默认关闭，不进入规格门。范围外改动要阻断锚定交付，必须先有可靠的偏差事件生产者；只在子任务失败后分类，不能覆盖“测试通过但越界”的情况。

## 4. 记忆与资产管理

不新建统一记忆库。agent_go 只选择、引用和记录权限，正文留在各自权威源。

| 记忆 | 回答的问题 | 权威位置 | 规则 |
|---|---|---|---|
| 任务记忆 | 这次依据什么、验了什么、交付了什么 | 任务目录：Plan 版本、`meta.json`、验证与偏差记录；目标态另有不可变规格快照和 `ac_evidence` | 创建后不覆盖。规格修订产生新快照，旧证据失效 |
| 项目记忆 | 这个仓库必须遵守什么 | 目标仓库代码、ADR、契约、`AGENTS.md`、项目 Skill | agent_go 只读并引用，不代写组织级架构决策 |
| 可复用资产 | 有哪些已验证能力可选 | Skill、场景包；架构级 ABB / SBB 登记在 archmeta | 无契约、无版本、无验证证据，不进入执行上下文 |
| 经验记忆 | 过去哪种失败反复出现 | `problems.jsonl` 是运行记录；Wiki 是人审后的可读视图 | 只追加候选。页面属于资料，不是指令 |
| 评测投影 | 同实例或同类任务有哪些已审参考 | swe-eval 投影，经 ADR-022 / ADR-024 消费 | 默认关闭、fail-open、限额；不读未审正文 |

### 4.1 注入

每次运行形成任务上下文包。目标态要求在任务记忆中记录实际引用的 ID、版本或哈希、来源和选择原因。预算不足时注入卡片，正文按需读取。

| 阶段 | 注入 | 不注入 |
|---|---|---|
| Plan | 规格约束、相关 ADR / 契约摘要、少量兼容资产候选 | 资产实现全文、未审经验、评测答案 |
| Execute | 已选资产的接口和适用条件、仓库局部地图、固定条数的相关经验 | 全部历史问题、整库 Wiki |
| Verify | 当前 AC 绑定的命令或人工检查要求 | 其他任务的修法、gold patch |
| Delivery | 交付证据；锚定任务再加逐 AC 证据 | 新的长期知识写入 |

archmeta 负责架构资产账本和设计件到 Task Spec 的确定性打包，不拥有目标仓库的决策权。`agent_go-wiki` 负责人审后的运行经验。二者都不替代本次 Spec。`agent_go` 在 `config.architecture.enabled=true` 时只读消费 archmeta 导出的 `arch_contract/v1`（ADR-028（内部 ADR，公开树不随附））：把架构约束/设计准入检查单/相关 ABB 摘要注入 planner、architecture_review、reviewer 与 worker，并在任务 meta 记录 `arch_contract_hash`；不改变架构决策权。

### 4.2 晋升

任务成功或失败只生成候选：

- 已验证的失败修法进入 Problem；达到阈值后由收割器生成 Wiki 提案，人批准后发布。
- 新的项目架构决定回到目标仓库补 ADR 或契约测试。
- 同一做法至少两处复用、能一句话写清契约，且有测试或适应度检查时，才提交 archmeta 评估是否升为 ABB。
- Skill 被多次调用，不自动变成 ABB。一次任务成功，不自动变成通用资产。

## 5. 决策分层

| 层 | 职责 | 权限 |
|---|---|---|
| 确定性门禁 | 规格语法、命令白名单、依赖和符号冲突、验证退出码、交付条件 | 可阻断。不调用模型 |
| 已发布规则 | 已知失败分类、重复无进展、必须转人工的危险动作 | 生效前只记录；生效后只能收紧，不能放宽安全门 |
| jev | 审查排序、工具注意力、建议升级人工、指出规则缺口 | 不自动放行，不进 verdict、AC 或成功状态。超时则退回规则 |
| LLM | Plan、实现和修复尝试 | 不单独宣布完成或架构合规 |

判断顺序是：确定性门禁、已发布规则、规则未覆盖时的 jev、最后才是 LLM 生成。LLM 的产出必须回到命令验证。

当前状态：

- `rule_set.py` 的离线规则管线已落地，但 ADR-014 未 Accepted，运行时不得调用规则改变结果。
- ADR-018 的 jev 运行时门仍是 Proposed。默认关闭、先影子运行；预试批达标前不开启实测，也不根据影子数据宣布有效。
- KnowledgeStore 保持默认关闭，不作为默认记忆通道。

## 6. 角色边界

- `planner`：生成和拆分计划，不直接修改业务代码。
- `architect`：分析架构和技术方案，默认只读；不拥有 archmeta 或目标仓库的决策权。
- `developer`：在隔离 worktree 中实现。
- `tester`：补充或执行测试。
- `reviewer`：审查 diff、Spec 和架构合规性，不作为 Worker 的隐式重试。
- `delivery`：汇总 commit、创建或更新 PR，不重新执行 Agent。

目标态另有三个职责，它们是现有模块上的薄层，不是新的自治 Agent：

- **Context Resolver**：过滤并选择本次可引用的项目事实、资产和经验。
- **Bundle Recorder**：把引用及哈希写入任务记忆。
- **Promotion Inbox**：把候选分别送往 Problem、Wiki 提案和 archmeta 评审，自身无发布权。

## 7. 状态流转

```text
cmd_run → EXECUTING
    ├─ 全部成功 → DELIVERY_READY → ACCEPTED_DELIVERY
    ├─ 能力失败 → VERIFICATION_FAILED
    ├─ 约束阻断 → BLOCKED
    ├─ SIGINT/SIGTERM（无 failed）→ PAUSED → resume → EXECUTING
    └─ MCP cancel → CANCELLED
```

八状态定义见 [m0-state-machine.md](m0-state-machine.md)。

- `VERIFICATION_FAILED`：验证未通过，计入能力分母。
- `BLOCKED`：计划质量、成本、依赖环等约束阻断，不计入能力分母。
- `DELIVERY_FAILED`：执行结果可能完成，但交付分支或 PR 失败。
- `ACCEPTED_DELIVERY`：代码、验证和交付满足产品契约。

目标态下，锚定任务的 `ACCEPTED_DELIVERY` 还要求规格门通过。无锚定任务的状态名和判定保持不变。规格门落地前，不得把现有成功任务报告为 Spec-Anchored。

## 8. 失败与回退

| 信号 | 默认动作 |
|---|---|
| 单次代码或测试错误 | 有界 repair retry |
| 连续无进展 | 标记 `no_progress`，停止无效重试 |
| 上游失败 | 下游 `BLOCKED` |
| 预算超限 | `budget_abort` 或受控降级 |
| 验证失败 | 记录偏差，子任务失败；不自动改 Spec 或 Plan |
| 锚定任务的未处置规格 / 验收 / 范围偏差 | 目标态阻断交付。当前仅记录，不改变状态 |
| 架构审查意见 | 默认 fail-open，不进入交付判定 |
| PR 创建失败 | `DELIVERY_FAILED`，保留现场并允许独立重试 |

## 9. 实现对照

| 能力 | 状态 |
|---|---|
| Plan、DAG、worktree、验证修复、delivery branch、PR / merge | As-Built |
| L1 规格准入、规格快照副本、追踪与 goal 合规度 | As-Built；后两者是观测，不是硬门 |
| Problem 记录、Wiki 收割提案、Skill / 场景包 | As-Built；Wiki 发布仍需人审 |
| 实例历史与 swe-eval 资产投影 | As-Built，默认关闭 |
| Spec-Anchored 模式、不可变规格快照、§3 范围声明 | As-Built（2026-11-20，第一刀；仅 opt-in 输入契约，不改变交付状态） |
| 逐 AC 证据、合取交付门、范围 diff、修订链 | As-Built（2026-11-20，ADR-025 Accepted；三刀均落地，仅 AC-017 真实任务验收待执行） |
| 分层指标（锚定 / 非锚定，unknown 单列） | As-Built（`metrics.compute_spec_mode_layers` + Metric Freeze 报告） |
| 上下文包记录、资产兼容性过滤、晋升收件箱 | 目标态 |
| 规则运行时、jev 运行时门 | 设计已冻结或草案已有；未获运行时授权 |

## 10. 明确不做

- 不把 Spec 变成所有新任务的强制入口。
- 不以 Spec-as-Source 作为全系统目标。仅接口、schema、策略配置等能稳定再生成的局部资产可以试点。
- 不把 Wiki、评测投影或 jev 建议写成可覆盖 Spec、ADR 和用户指令的内容。
- 不让规则或 jev 自动放行不可逆操作，也不让它们进入成功状态的写入路径。
- 不从一次成功任务自动晋升 ABB，不把 archmeta 设成目标仓库的平行决策者。
