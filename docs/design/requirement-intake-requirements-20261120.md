# 需求入口能力规格：Spec 质量保障与多任务依赖编排 v0.1

> 日期：2026-11-20
> 状态：**Implemented**（F-REQ-1~7 已落地，AC-RI 勾选 26/26；与 roadmap §7.19 一致；后续变更须按 §8 补 ADR）
> 适用仓库：agent_go
> 上位：[PRD §3.1 产品范围](../prd.md)、[功能架构 §2 功能主链](functional-architecture.md)、
> [北极星三支柱](../prd.md#11a-北极星全自主交付渐进自治)（Spec 质量是最高杠杆，P9）
> 关联：[ADR-025 Spec-Anchored 交付门](adr/ADR-025-spec-anchored-delivery-gate.md)、
> [ADR-007 Accepted Delivery](adr/ADR-007-accepted-delivery.md)、
> [ADR-012 Spec-to-Test](adr/ADR-012-spec-to-test-pipeline.md)
> 定位：**不扩大执行能力，只补齐「需求进入系统」这一段的质量与编排。**
> 对外口径：本文全部能力落地并通过验收前，不得宣称「支持产品级需求输入开发」。

---

## 0. 现状核对（实测，不是推测）

本节只记录已核对的事实，作为缺口定义的依据。核对时间 2026-11-20。

### 0.1 需求输入链路 As-Built

| 环节 | 实现 | 核对结论 |
|---|---|---|
| 一句话目标 | `run <repo> '<task>'` | 可用；无结构化验收 |
| 单任务 Spec | `run --spec` → `parse_spec` → `validate_spec_l1` → 注入 Plan | 可用；L1 有 error 直接 `sys.exit(EX_ERROR)` |
| 需求 → 功能单元 | `requirement_decompose.decompose_requirement`（Web `POST /api/kanban/decompose` + CLI `kanban decompose` 共用） | 可用；**生成后不做任何校验** |
| 单元 → Task Spec | 同上，逐单元调一次 LLM | 可用；**无 repo 上下文注入** |
| Spec → 卡片 | `kanban import-spec` / decompose `--auto-create` | 可用；卡片携带 `spec_path` |
| 卡片 → 执行 | `POST /api/kanban/cards/<id>/dispatch` → `run --spec`（L1 通过时） | **2026-11-20 已修**：原先 `task_runner.start_run` 不传 `--spec`，`spec_path` 被静默丢弃 |
| 卡片批跑 | `kanban batch` → `batch_runner.run_batch` | 可用；`--spec` 已传递（2026-11-20 修）；`as_dict()` 仍不输出 `spec_path` |

### 0.2 Spec 生成质量的实测失败形态

以 `requirement_decompose` 现有 `_spec_prompt` 的格式直接产出的 Spec 送入
`validate_spec_l1(anchored=False)`，稳定触发：

| L1 检查 | 实测结果 | 根因 |
|---|---|---|
| 检查 2 章节长度 | `§1 目标` 9 < 20、`§2 动机` 6 < 15、`§3 范围` 5–19 < 30 | prompt 未给出长度下限，模型按"写要点"倾向输出短句 |
| 检查 3 路径有效性 | 未触发（decompose 未把 repo 传给生成侧，`repo=None` 时该检查被跳过） | **这不是通过，是没检查**——一旦接入 repo 校验，幻觉路径会批量触发 |
| 检查 6 AC ID（warning） | 必然触发 | prompt 未要求 `AC-xxx` 格式 |
| 检查 7–8 锚定语法 | 未触发（非锚定） | 拆解产物无法直接升为锚定任务 |

结论：**拆解产物默认过不了 L1**，而 `run --spec` 遇 L1 error 即退出。因此当前
`--auto-create` 建的卡片在派发时只能降级为「按描述派发」——结构化需求在最后一步失效。

### 0.3 多任务编排 As-Built

| 能力 | 现状 |
|---|---|
| 卡片依赖字段 | **不存在**。`kanban.create_card` 无依赖参数；`_UPDATABLE_FIELDS` 不含该字段 |
| 批跑顺序 | `batch_runner` 按看板 `cards` 数组顺序（即创建顺序）串行，**无依赖感知** |
| 失败语义 | 默认失败即停；`--keep-going` 继续跑后续卡片（**不区分下游**） |
| 任务内 DAG | `pipeline` 有完整实现：`depends_on`、波次估算、`blocked_ids` 级联阻断、上游失败则下游不启动 |
| 跨任务编排 | 无。任务内 DAG 逻辑未复用到卡片层 |

结论：**任务内 DAG 已经很成熟，卡片的依赖编排是纯空白**；不需要新调度器，需要把
既有的波次/级联语义提升一层并补一个持久化字段。

### 0.4 落地约束（设计必须遵守）

1. **`meta.json` + `status.py` 是唯一事实源**（`task_runner` 模块头明确约束）。卡片
   `stage` 是人手工改的展示字段，不得充当依赖闸门。
2. **Accepted Delivery 要求每个任务各自产出 `pr_url` 或 `explicit_merge_commit`**
   （`evaluate_accepted_delivery` 的 `missing_pr_or_explicit_merge`）。因此跨卡片产物
   只能经「先合并、后开跑」传递，不能靠并行共享工作区。
3. **`base_commit` 在 run 启动时取当时 HEAD**（cli.py）。串行执行时下游自然包含上游改动；
   并行执行时两者共享同一基线，合并到同一 target 必然冲突或丢更新。
4. **`--parallel` 是同一 repo 内的危险旋钮**，既有 `batch_runner` 已选择 `parallel=1`，
   本设计沿用该决策而非放宽。

---

## 1. 缺口定义

### G1 需求拆解后的 Spec 质量保障

**问题陈述**：拆解是「LLM 生成 + 直接落盘」，没有验收、没有修复、没有分级。质量
不可知，失败在派发时才暴露，且暴露方式是「静默降级为描述」而非阻断。

**要解决的三件事**：
1. 生成时给足确定性事实，让模型不必猜（路径、测试布局、L1 门槛、章节规范）。
2. 生成后有校验与有界修复，把可机械修正的缺陷修掉。
3. 修不掉的必须**显式标出**，不得进入自动派发。

### G2 多任务依赖编排

**问题陈述**：需求拆解出的 3–8 个功能单元天然有先后（基础先行）。当前卡片之间没有
依赖关系，批跑按创建顺序串行、失败即停——「哪张卡能跑」完全靠人判断。

**要解决的三件事**：
1. 卡片可声明依赖，且声明本身可校验（存在性、自依赖、环）。
2. 「依赖已满足」由执行事实判定，不由人改的 stage 判定。
3. 上游失败必须**阻断**下游（而不是像 `--keep-going` 那样继续），且阻断原因可查。

---

## 2. 能力

| ID | 能力 | 完成判据 |
|---|---|---|
| CAP-RI-1 | 生成时事实注入 | 拆解生成的 Spec 章节内不再出现仓库中不存在的路径；章节长度满足 L1 下限 |
| CAP-RI-2 | 生成后 L1 闭环 | 每份 Spec 都经过 `validate_spec_l1`，有界修复一次，历史可查 |
| CAP-RI-3 | 质量分级与闸门 | 只有 `pass`/`warn` 的单元自动建卡；`fail` 进人工队列，不静默降级 |
| CAP-RI-4 | 派发前复验 | 卡片 `spec_status` 为 fail 或 Spec 文件已损坏时，派发前拒绝或降级并留痕 |
| CAP-RI-5 | 卡片依赖声明 | `depends_on` 可写、可校验（存在性/自依赖/环）、旧数据兼容 |
| CAP-RI-6 | 事实判定的依赖满足 | 上游满足只看其最新任务的 `meta.json`（`accepted_delivery`），不看 stage |
| CAP-RI-7 | 波次编排与级联阻断 | 按拓扑波次执行；上游失败/阻断则下游不启动且标记 `blocked_by` |
| CAP-RI-8 | 串行安全基线 | 同一 repo 严格串行；跨 repo 才允许并行（默认仍串行） |

---

## 3. 功能设计

### 3.1 G1：Spec 生成质量保障

#### 3.1.1 生成侧注入确定性事实（CAP-RI-1）

拆解时对每个功能单元构造注入块，替代当前只有一个 `scope_hint` 的做法：

| 注入项 | 来源 | 解决的问题 |
|---|---|---|
| 相关文件清单 | `git ls-files` 全量 → 按 unit 标题/目标关键词召回 top-N（含测试文件） | 路径幻觉（L1 检查 3） |
| 测试布局 | 从已跟踪文件推断：测试根目录、命名约定（`test_*.py` / `*_test.go`） | 验收命令不可执行 |
| L1 硬门槛原文 | §1≥20 / §2≥15 / §3≥30 / §5≥20 字符；AC ID 格式；命令白名单前缀 | 敷衍短章（检查 2）、缺 AC ID（检查 6） |
| canonical 章节标题 | 直接用 `render_spec_template` 的章节名（`## 1. 目标（做什么）*`） | 当前 prompt 用 `## §1 目标`，靠别名兜底才能解析，格式漂移风险 |

**纪律**：注入的是仓库事实与格式要求，不含任何"参考实现"或答案；不得把其他任务的
Spec 正文当样例（避免跨任务串味，与 ADR-025 §5 的供给边界一致）。

#### 3.1.2 生成后有界修复（CAP-RI-2）

```text
generate(unit) -> spec_md
violations = validate_spec_l1(parse_spec(spec_md), repo, anchored=False)
if errors and repairs < max_spec_repairs:      # 默认 1
    regenerate(unit, spec_md, violations)      # 注入结构化违规清单
    revalidate
```

- 语义与 `_preflight_repair_plan`（cli.py）一致：**有界、留痕、只许补不许删**。
- 修复 prompt 必须显式禁止：删减 `§5 验收标准`、放宽 `§3 范围`、移除 AC 条目来"消除"违规。
- 记录 `spec_repair_count`、`spec_repair_history[{attempt, violations, changed_sections}]`。
- 修复调用计入任务/拆解成本（`plan_repair` 同口径）。

#### 3.1.3 质量分级与派发闸门（CAP-RI-3 / CAP-RI-4）

```text
spec_status = "pass"   # 0 error, 0 warning
            | "warn"   # 0 error, ≥1 warning（如缺 AC ID、只有 suite 级命令）
            | "fail"   # ≥1 error（修复后仍不过）
            | "generated_failed"   # LLM 调用失败/无法解析
```

| 状态 | 自动建卡 | 派发 |
|---|---|---|
| `pass` | 是 | 传 `--spec` |
| `warn` | 是（响应与卡片标注 warn） | 传 `--spec`，告警附 warning 明细 |
| `fail` / `generated_failed` | **否** | 拒绝派发；进 `needs_human[]` |

- `decompose_requirement` 返回值扩为含 `spec_status`、`l1_violations`、`needs_human`。
- 卡片持久化 `spec_status`；`_usable_card_spec`（2026-11-20 已落地）在派发前再算一次
  L1 —— **生成时的 pass 不等于永久 pass**，Spec 文件可能被后续编辑改坏。
- `needs_human` 在 Web 拆解结果面板与 CLI 退出码上可见（有 fail 项时 CLI 非 0）。

#### 3.1.4 明确不做

- **不做 PRD 多层分解**（PRD → epic → unit）：单层「需求文本 → 3–8 单元」为 As-Built，
  多层拆解的收益未经验证，先不引入层级与状态机。
- **不做自动补全验收命令**：只校验与告警，命令由人/LLM 给出，不由系统臆造。
- **不做 Spec-as-Source**：拆解产物仍是可被人改的契约，不是代码生成源。

### 3.2 G2：多任务依赖编排

#### 3.2.1 卡片依赖字段（CAP-RI-5）

卡片模型追加：

```text
"depends_on": [card_id, ...]      # 缺失/空 = 无依赖（旧卡片兼容，不做迁移）
```

- `create_card(..., depends_on=...)` 与 `_UPDATABLE_FIELDS` 白名单追加该字段。
- 写入时确定性校验：`card_id` 存在、非自身、**无环**（拓扑排序检测，环则 `KanbanError`
  → 422）。删除卡片时不级联删除引用，但编排时报 `dangling_dependency` 并阻断下游。
- `depends_on` 只表达**顺序**，不表达产物契约；产物传递仍是 git（见 3.2.4）。

#### 3.2.2 依赖满足的判据（CAP-RI-6）

> **判据以 [ADR-026](adr/ADR-026-requirement-intake-and-dependency-orchestration.md) §3.2 为准。**
> 本节早期草稿曾以 `accepted_delivery` 为判据，已作废：`accepted_delivery` 可因「仅创建了
> PR、尚未合并」而为真，而下游 `base_commit` 取 target HEAD，取不到未合并的改动。

**唯一判据 = 集成证明**（不看卡片 `stage`、不看 `automation`、不看 `accepted_delivery`）：

```text
satisfied(upstream) := 上游最新 attempt 未失败
                       且 存在可核验的 merge 事实，其 commit 是 target 当前 tip 的祖先
```

证据按序取：

| 上游交付形态 | 判据 |
|---|---|
| ADR-025 two_parent merge | `explicit_merge_commit` 是 target tip 的祖先 |
| ADR-025 fast_forward | `explicit_merge_commit` == 上游 tip 且是 target tip 的祖先 |
| PR 路径 | `pr_head_sha` 是 target tip 的祖先（PR marked MERGED 不单独作证据） |
| 无 ADR-025 记录的旧任务 | `explicit_merge_commit` 或 `delivery_branch` 的 tip 是 target tip 的祖先 |

- 任一 Git 查询失败 → **未满足**（fail-closed）；允许一次定向 fetch 补对象，仍失败才判未满足。
- `accepted_delivery` 与任务状态只作**前置过滤**（排除失败/运行中），不作证明。
- 原草稿的 `--require verified`（放宽到 `DELIVERY_READY`）**取消**：它会让下游工作在
  缺少上游改动的基线上。改为 `--allow-unintegrated` 显式危险开关，必须写 `decision_log`
  并在结果中标 `unintegrated`。

#### 3.2.3 波次编排与级联阻断（CAP-RI-7）

新入口 `agent_go kanban orchestrate`（Web 对应 `POST /api/kanban/orchestrate`）：

```text
waves = topological_waves(selected_cards)      # 复用 pipeline 的波次语义
for wave in waves:
    for card in wave:                          # 波内串行（见 3.2.4）
        if any(dep blocked_or_failed for dep in card.depends_on):
            mark card blocked(blocked_by=[...]); continue    # 不启动
        run card（传 --spec if usable）
        成功 -> 记 completed；失败 -> 记 failed，其下游在后续波次被阻断
```

- 返回结构与 `BatchResult` 同构，追加 `waves`、`blocked`、`blocked_by`。
- **阻断语义与 pipeline 对齐**：上游失败 → 下游 `blocked` 且**不执行**；
  `--keep-going` 只跳过失败卡片的**无关兄弟**，不解除下游阻断。
- 依赖环、悬空依赖 → 开跑前拒绝整批（不部分执行）。

#### 3.2.4 串行安全基线（CAP-RI-8）

| 场景 | 决策 | 理由 |
|---|---|---|
| 同一 repo 的多张卡 | **严格串行**（波内也串行） | `base_commit` 取启动时 HEAD；并行共享基线 → 合并到同一 target 冲突/丢更新 |
| 不同 repo 的卡片 | 允许并行，默认仍串行 | 无 target 竞争；并行需显式 `--parallel N` |
| 上游产物传递 | 依赖「先合并再开跑」 | Accepted Delivery 要求各自产出 PR/merge；下游 base 含上游改动 |

**不引入跨任务工作区共享或 cherry-pick 传递**：这与 ADR-001 worktree 隔离、ADR-002
完成边界冲突，且没有证据表明必要。

#### 3.2.5 `batch` 的处置（CAP-RI-10）

`kanban batch` 保持现状语义（无依赖、按创建顺序），作为「没有依赖声明时的简易队列入
口」。理由：改变既有入口的失败语义（`--keep-going`）属于行为破坏，且 `batch` 的
使用场景（同质任务批跑）与依赖编排不同。

`batch_runner` 的 `--spec` 传递已于 2026-11-20 修复（与 `task_runner.start_run` 同口径：
文件存在才传，不存在则告警）。本项**仅剩** `BatchItem.as_dict()` 补 `spec_path` 字段，
供 JSON 输出与审计对齐；不改任何执行语义。

---

## 4. 需求

| ID | 需求 | 能力 |
|---|---|---|
| RI-REQ-001 | 拆解生成 Spec 时注入：相关文件清单、测试布局、L1 门槛原文、canonical 章节标题 | CAP-RI-1 |
| RI-REQ-002 | 注入内容不得含参考实现、其他任务的 Spec 正文或任何答案性材料 | CAP-RI-1 |
| RI-REQ-003 | 每份生成的 Spec 必须经 `validate_spec_l1(..., repo, anchored=False)` | CAP-RI-2 |
| RI-REQ-004 | 存在 error 时注入结构化违规清单重生成，最多 1 次；修复不得删减验收/范围/AC | CAP-RI-2 |
| RI-REQ-005 | 记录 `spec_repair_count` 与 `spec_repair_history`，并计入拆解成本 | CAP-RI-2 |
| RI-REQ-006 | 产出 `spec_status ∈ {pass, warn, fail, generated_failed}` 与 `l1_violations` 明细 | CAP-RI-3 |
| RI-REQ-007 | 仅 `pass`/`warn` 自动建卡；`fail`/`generated_failed` 进 `needs_human[]`，CLI 非 0 退出 | CAP-RI-3 |
| RI-REQ-008 | 卡片持久化 `spec_status`；派发前用当前文件重算 L1，不吃旧结论 | CAP-RI-4 |
| RI-REQ-009 | 卡片支持 `depends_on: [card_id]`，缺失视为无依赖，旧数据不迁移 | CAP-RI-5 |
| RI-REQ-010 | 写入依赖时校验：id 存在、非自身、无环；失败返回 `KanbanError`（422） | CAP-RI-5 |
| RI-REQ-011 | 依赖满足 = **集成证明**：上游最新 attempt 未失败，且存在可核验 merge 事实（`explicit_merge_commit` / `delivery_branch` tip / `pr_head_sha`）是 target tip 的祖先。`accepted_delivery` 与任务状态只作前置过滤，不作证明；Git 查询失败一律未满足 | CAP-RI-6 |
| RI-REQ-012 | 提供 `--allow-unintegrated` 显式危险开关（跳过集成证明）：必须写 `decision_log`、结果标 `unintegrated`、下游 meta 记 `anchor_upstream_unintegrated`。原 `--require verified` 语义取消 | CAP-RI-6 |
| RI-REQ-018 | 编排默认停在波次边界（模式 A），返回 `pending_merge[]` 供人工 merge；`--auto-merge` 为模式 B，须五条件全满足（显式开关、`merge` 权限、`automation!=manual`、无高风险告警、mergeability 通过）且逐次写 `decision_log` | CAP-RI-7 |
| RI-REQ-013 | 编排按拓扑波次执行；上游失败/阻断时下游不启动并记 `blocked_by` | CAP-RI-7 |
| RI-REQ-014 | 依赖环或悬空依赖 => 整批开跑前拒绝，不部分执行 | CAP-RI-7 |
| RI-REQ-015 | 同一 repo 严格串行（波内亦串行）；跨 repo 并行需显式 `--parallel` | CAP-RI-8 |
| RI-REQ-016 | `kanban batch` 语义不变；仅补 `as_dict` 的 `spec_path` 字段（`--spec` 传递已修复，须加回归锁住）；L1 预检语义对齐 `_usable_card_spec`（不过则按描述派发并告警） | CAP-RI-10 |
| RI-REQ-017 | 上游产物只经 git 传递（先合并后开跑）；不引入工作区共享或 cherry-pick 通道 | CAP-RI-8 |
| RI-REQ-019 | 建卡两阶段：批量建卡先建全部再统一写依赖并环检测；失败保留已建卡并标 `depend_on_pending`，不静默回滚 | CAP-RI-5 |

---

## 5. 验收标准

### G1

- [x] AC-RI-001 生成 Prompt 含注入块四要素：`pytest tests/test_requirement_decompose_g1.py::test_prompt_injects_repo_facts`
- [x] AC-RI-002 注入不含参考实现/他任务正文：`pytest tests/test_requirement_decompose_g1.py::test_prompt_has_no_answer_material`
- [x] AC-RI-003 每份 Spec 都经过 L1：`pytest tests/test_requirement_decompose_g1.py::test_every_spec_is_validated`
- [x] AC-RI-004 有 error 时触发且仅触发一次重生成：`pytest tests/test_requirement_decompose_g1.py::test_bounded_repair_once`
- [x] AC-RI-005 修复 prompt 含禁用删减条款，且历史留痕：`pytest tests/test_requirement_decompose_g1.py::test_repair_forbids_removal_and_logs`
- [x] AC-RI-006 `spec_status` 四级判定正确：`pytest tests/test_requirement_decompose_g1.py::test_spec_status_classification`
- [x] AC-RI-007 只有 pass/warn 自动建卡，fail 进 needs_human：`pytest tests/test_requirement_decompose_g1.py::test_only_passing_units_create_cards`
- [x] AC-RI-008 CLI 有 fail 项时非 0 退出：`pytest tests/test_requirement_decompose_g1.py::test_decompose_exit_code_on_failures`
- [x] AC-RI-009 派发前重算 L1，生成后损坏的 Spec 被拒：`pytest tests/test_web_kanban.py::TestDispatch::test_dispatch_revalidates_dirty_spec`

### G2

- [x] AC-RI-010 `depends_on` 写入与读取，旧卡片缺失即空：`pytest tests/test_kanban_deps.py::test_depends_on_roundtrip`
- [x] AC-RI-011 自依赖、悬空 id、成环均被拒绝：`pytest tests/test_kanban_deps.py::test_dependency_validation`
- [x] AC-RI-012 依赖满足看 Git 祖先关系，不看 `stage` / `accepted_delivery`：`pytest tests/test_kanban_deps.py::test_satisfied_uses_ancestry_not_flags`
- [x] AC-RI-013 `pr_url` 存在但未合并时判未满足：`pytest tests/test_kanban_deps.py::test_open_pr_is_not_integrated`
- [x] AC-RI-014 `--allow-unintegrated` 可跳过证明，但写 `decision_log` 并标 `unintegrated`：`pytest tests/test_kanban_orchestrate.py::test_allow_unintegrated_is_audited`
- [x] AC-RI-015 上游失败时下游 blocked 且未启动：`pytest tests/test_kanban_orchestrate.py::test_upstream_failure_blocks_downstream`
- [x] AC-RI-016 `--keep-going` 不解除下游阻断：`pytest tests/test_kanban_orchestrate.py::test_keep_going_does_not_unblock_downstream`
- [x] AC-RI-017 成环整批拒绝、部分不执行：`pytest tests/test_kanban_orchestrate.py::test_cycle_rejects_whole_batch`
- [x] AC-RI-018 同一 repo 波内串行、跨 repo 才并行：`pytest tests/test_kanban_orchestrate.py::test_serial_baseline_per_repo`
- [x] AC-RI-019 编排结果含 waves/blocked/blocked_by/pending_merge：`pytest tests/test_kanban_orchestrate.py::test_orchestrate_result_shape`
- [x] AC-RI-020 `batch` 语义不变，`spec_path` 进入 argv 与 `as_dict`：`pytest tests/test_batch_runner.py::test_batch_passes_spec_and_keeps_semantics`
- [x] AC-RI-021 `DELIVERY_READY` + `accepted_delivery=True` 仍判未满足：`pytest tests/test_kanban_deps.py::test_delivery_ready_with_accepted_flag_is_not_enough`
- [x] AC-RI-022 `apply_local_delivery(advance_target=False)` 的 merge commit（未进 target）判未满足：`pytest tests/test_kanban_deps.py::test_bench_local_merge_is_not_integrated`
- [x] AC-RI-023 Git 查询失败一律未满足，不出现「异常即通过」：`pytest tests/test_kanban_deps.py::test_git_errors_fail_closed`
- [x] AC-RI-024 模式 A 停在波次边界并返回 `pending_merge[]`：`pytest tests/test_kanban_orchestrate.py::test_mode_a_stops_at_wave_boundary`
- [x] AC-RI-025 模式 B 五条件缺一转人工，且每次自动 merge 写 `decision_log`：`pytest tests/test_kanban_orchestrate.py::test_mode_b_authorization_and_audit`
- [x] AC-RI-026 两阶段建卡；半途失败保留已建卡并标 `depend_on_pending`：`pytest tests/test_kanban_deps.py::test_two_phase_card_creation`

---

## 6. 范围

### 要改

- `agent_go/requirement_decompose.py`：事实注入、L1 闭环、有界修复、质量分级、`needs_human`。
- `agent_go/spec.py`：抽出可复用的「注入块构造」与「违规清单序列化」（供修复 prompt 使用）；
  `validate_spec_l1` 本身不改。
- `agent_go/kanban.py`：`depends_on` 字段、白名单、环检测；`spec_status` 持久化字段。
- 新增 `agent_go/kanban_orchestrate.py`：波次编排 + 依赖满足判定 + 级联阻断（纯服务层）。
- `agent_go/cli.py`：`kanban orchestrate` 子命令；`kanban decompose` 退出码与非 JSON 输出。
- `agent_go/web_kanban.py`：`POST /api/kanban/orchestrate`；拆解结果展示 `needs_human`；
  派发前用 `spec_status` 复验。
- `agent_go/batch_runner.py`：`as_dict` 补 `spec_path`；为已修复的 `--spec` 传递补回归（不改执行语义）。
- 测试：`tests/test_requirement_decompose.py`、`tests/test_kanban_deps.py`、
  `tests/test_kanban_orchestrate.py`、`tests/test_cli_kanban_decompose.py`，
  扩充 `tests/test_web_kanban.py`、`tests/test_batch_runner.py`。

### 不动

- `pipeline` 的任务内 DAG、波次与级联阻断语义（只被复用，不改）。
- `evaluate_accepted_delivery` 的条件（ADR-007 不变）。
- `delivery` / 锚定交付门 / `spec_anchor`（ADR-025 体系不变）。
- `run --spec` 的 L1 阻断语义（有 error 即退出；不引入自动修复，见 §9 风险）。
- `kanban batch` 的失败即停与 `--keep-going` 语义。
- 卡片 `stage` 的展示语义（不被降级为闸门）。
- 历史 `kanban.json` 不做回填迁移。

---

## 7. 开发拆分

| 刀 | 需求 | 前置 | 可并行于 |
|---|---|---|---|
| 1 Spec 事实注入 + L1 闭环 | RI-REQ-001~005 | 无（纯函数与 prompt） | 刀 2 |
| 2 质量分级 + 建卡闸门 + 派发复验 | RI-REQ-006~008 | 刀 1 的 status 枚举 | 刀 3 |
| 3 卡片依赖字段 + 校验 | RI-REQ-009~010 | 无 | 刀 1/2 |
| 4 编排器 + 依赖满足 + 级联阻断 | RI-REQ-011~015、017 | 刀 3 | 刀 2 |
| 5 CLI/Web 接线 + batch 修正 + 全量回归 | RI-REQ-016 | 刀 2、4 | 无（串行收尾） |

单文件单 owner：`requirement_decompose.py`（刀 1→2）、`kanban.py`（刀 3）、
新增 `kanban_orchestrate.py`（刀 4）、`cli.py`/`web_kanban.py`（刀 5）。

每刀完成定义：本刀 AC 可执行且通过；`pytest tests/test_spec.py tests/test_cli.py
tests/test_web_kanban.py -q` 全绿；文档同步 `docs/spec.md` 与模块目录。

---

## 8. 治理

- **ADR 前置**：已起草 [ADR-026 需求入口的卡片数据契约与多任务依赖编排](adr/ADR-026-requirement-intake-and-dependency-orchestration.md)
  （**Accepted**，2026-11-20）。它冻结 `depends_on` / `spec_status` 字段语义、依赖满足判据
  （**Git 祖先检查**，不是 `accepted_delivery`）、模式 A/B 的 merge 授权边界、与
  `kanban batch` 的分工与回滚路径。实现须遵守其条款，不得扩大适用范围。
- **判据唯一性**：`accepted_delivery` 与任务状态只作前置过滤；集成证明必须来自 Git 对象。
  任何实现若以标记字段代替祖先检查，视为偏离本规格。
- **不新增运行时依赖**（stdlib only）。
- **不改成功状态写入路径**：编排只调用既有 `agent_go run` / `agent_go merge`，不自行写
  `accepted_delivery` / `status`。
- **度量**：拆解成功率（`pass` / `fail` 占比）、修复触发率与生效率、编排阻断率、
  模式 B 自动 merge 次数单列统计；不与 Accepted Delivery 混合报（口径见 ADR-025 §2.8）。

---

## 9. 风险

- **修复被用来"消除"违规**：模型可能删掉验收条目让 L1 通过。缓解：RI-REQ-004 的禁用条款 +
  `spec_repair_history` 记录 `changed_sections` + 修复前后 AC 数量比对，减少即判失败。
- **注入变成供给**：把 repo 片段当参考会重演 N5 反噬（ADR-025 §5）。缓解：只注入文件
  **清单与布局**，不注入文件内容；RI-REQ-002 明确排除答案性材料。
- **依赖满足过严导致空转**：要求「已在 target」意味着每波都要先人工 merge，链路变长，
  人介入次数 ≈ 波数−1。缓解：模式 B（`--auto-merge`）为显式授权，条件全满足才自动合并；
  默认严格是刻意的——宁可空转也不在错基线上开发。
- **串行导致吞吐下降**：同 repo 串行是安全基线，大需求会变慢。缓解：这是与既有
  `batch_runner` 一致的选择；吞吐靠跨 repo 并行而不是同 repo 并发。
- **卡片 stage 与依赖不一致**：人把卡片拖到 operations 但改动未进 target，依赖仍判不满足。
  这是刻意行为（ADR-026 §3.2），需在 UI 上说明「阶段是展示，不是闸门」。
- **模式 B 稀释 merge 例外点**：自动合并会让「merge 决策」逐步无人。缓解：默认关闭、
  五条件全满足才执行、每次写 `decision_log`、`automation=manual` 一律转人工（ADR-026 §3.4）。
- **旧实例无视新字段**：未升级实例会跳过 `depends_on` 乱序派发。缓解：文档要求多实例
  统一升级；不引入强制版本拒绝（会破坏既有部署，ADR-026 §6.1）。
- **`fail` 单元被人工强行派发**：绕过闸门会回到今天的静默降级。缓解：派发端点对
  `fail` 返回 422；确需派发须显式 `--force-spec`，且写入审计。

---

## 10. 参考

- `agent_go/requirement_decompose.py`（拆解现状）、`agent_go/spec.py`（L1 规则与模板）。
- `agent_go/pipeline.py` `_estimate_wave_count` / 级联阻断（波次语义来源）。
- `agent_go/cli.py` `_preflight_repair_plan`（有界修复的既有范式）。
- `agent_go/batch_runner.py`（串行决策与既有缺陷）。
- `agent_go/delivery.py` `evaluate_accepted_delivery`（依赖满足判据的依据）。
- [ADR-007](adr/ADR-007-accepted-delivery.md)、[ADR-025](adr/ADR-025-spec-anchored-delivery-gate.md) §5 供给边界。
