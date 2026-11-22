# ADR-026 需求入口的卡片数据契约与多任务依赖编排

> 状态：**Accepted**（2026-11-20 签署；F-REQ 组可开工）
> 签署：决策人 2026-11-20 确认 §7 五项，并一并采纳 §6.2 的建议默认值（见 §6.2 表）。
> 门禁效力：本 ADR 已满足 F-REQ 组前置；实现仍须遵守本文条款，不得扩大适用范围。
> 需求基线：[需求入口能力规格 v0.1](../requirement-intake-requirements-20261120.md)（F-REQ 组）
> 相关：[ADR-007 Accepted Delivery](ADR-007-accepted-delivery.md)（原判定不变）、
> [ADR-002 完成边界](ADR-002-completion-boundaries.md)（commit 是完成边界）、
> [ADR-001 Worktree 隔离](ADR-001-worktree-isolation.md)（不引入共享工作区）、
> [ADR-025 Spec-Anchored 交付门](ADR-025-spec-anchored-delivery-gate.md)（证据看 Git 对象，不看标记字段）、
> [ADR-016 身份与 RBAC](ADR-016-identity-multiuser.md)（actor/confirmer 来源）
> 限定：PRD §1.1a「三个例外点长期保留人工决策」——本 ADR §3.2 只做**显式、可审计的委托**，
> 不取消例外点。

## 1. 背景

需求入口链路已具备三段能力（单任务 `--spec`、需求拆解、卡片派发），但没有覆盖
「拆出来的多个任务按依赖顺序交付」。要补这一层，必须先冻结两处数据契约：

1. **卡片要不要携带质量与顺序信息**（`spec_status` / `depends_on`）；
2. **「依赖已满足」用什么事实判定**。

第 2 点是本 ADR 的主要动机——它不是参数选择，而是**判据正确性**问题。

### 1.1 现状核查（实现事实，非推测）

| 事实 | 证据 | 影响 |
|---|---|---|
| `accepted_delivery` 可因**仅有 `pr_url`** 而为真 | `delivery.evaluate_accepted_delivery` 的 `missing_pr_or_explicit_merge` 分支；`cli.cmd_pr` 在 `gh pr create` 成功后以 `legacy_mode="unconditional"` 调 `finalize_delivery` | 用它当依赖判据会把「PR 已开、尚未合并」当成「上游已集成」 |
| `normalize_task_status` 对规范状态提前返回，不再看 `accepted_delivery` | `status.py:44-54`（`if value in TASK_STATES: return value` 在第 47 行） | `DELIVERY_READY` + `accepted_delivery=True` 仍返回 `DELIVERY_READY`；状态与交付结论不可互相推导 |
| 真实任务普遍没有 `delivery_commit` | 本机 260 个 `task-*/meta.json`：`delivery_commit` 0 个、`delivery_branch` 134 个、`explicit_merge_commit` 117 个 | 祖先检查**必须以 `explicit_merge_commit` 为主证据**，`delivery_commit` 只对锚定任务存在（ADR-025） |
| `apply_local_delivery(advance_target=False)` 产生 merge commit 但不推进 target | `delivery.py:547-650`（`advance_target` 分支在 631 行，`delivery_mode="bench_local"` 在 650 行） | 「有 merge commit」≠「已进 target」；必须真的做祖先检查 |
| 只有任务级锁，没有仓库级锁 | `task_lock.py` 为 `task_dir/.task.lock`；`pipeline.py` 同 | 同 repo 并发的互斥**必须由编排层自己保证**，不能假设底层会拦 |
| 看板是宽松 dict、`BOARD_VERSION=1`、存量卡片无新字段 | `kanban.load_board`；本机 `kanban.json` 存量卡片字段为 archived/automation/created/cron/description/history/id/repo/spec_path/stage/task_ids/title/type/updated | 新字段必须可选、旧卡不得迁移、旧实例可能无视新字段 |
| 卡片的写端点 RBAC 兜底「write」（仅 admin） | `web_handler._rbac_action` 未列举 kanban 写端点 | 编排属写操作；不显式映射则 operator 无法编排 |

结论：**用 `accepted_delivery` 或任务状态做依赖判据都不成立**，必须改用 Git 对象关系。

## 2. 决策（总览）

```text
依赖满足(upstream) := 集成证明(upstream) 且 上游最新 attempt 未失败
集成证明(upstream) := 存在可核验的 merge 事实，其 commit 是 target 当前 tip 的祖先
```

- 状态字段（`DELIVERY_READY` / `ACCEPTED_DELIVERY`）与 `accepted_delivery` 只作
  **前置过滤**，不作集成证明。
- 默认编排（模式 A）在波次边界停下，等人工 merge；显式授权（模式 B，`--auto-merge`）
  才由编排调用 `agent_go merge`，且必须留审计。

## 3. 决策细则

### 3.1 卡片数据契约

#### 3.1.1 `depends_on`（顺序声明）

```text
"depends_on": [card_id, ...]     # 缺失 = []（旧卡兼容，不回填、不迁移）
```

- 只表达**先后顺序**，不表达产物契约；产物传递仍只走 git（§3.3）。
- 写入校验（全部确定性，失败抛 `KanbanError` → CLI 非 0 / HTTP 422）：
  1. 每个 id 必须存在于同一看板；
  2. 不得包含自身；
  3. 加入后整图无环（拓扑排序可完成）。
- 建卡时的鸡生蛋：`create_card` 单卡接口允许依赖**已存在**的卡片；批量建卡（拆解
  `--auto-create`）必须**两阶段**——先建全部卡片，再统一写依赖，最后统一做环检测。
  任一步失败 → 已建卡片保留并标记 `depend_on_pending`，不静默回滚（避免丢失人已审内容）。
- 删除：`delete_card` 已有「派发过任务的卡片不可删除」约束，保持不变。被删除卡片的
  下游**不级联删除**，编排时报 `dangling_dependency` 并阻断（§3.2.4）。

#### 3.1.2 `spec_status`（UI 缓存，不是判定输入）

```text
"spec_status": "pass" | "warn" | "fail" | "generated_failed"
```

- **唯一用途**：看板展示与人工筛选。**不得**作为派发或依赖判定的输入。
- 派发/批跑时一律用当前 Spec 文件重算 L1（`web_kanban._usable_card_spec` 的既有语义）。
  生成时的 `pass` 不等于永久 `pass`。
- 缺失（旧卡）视为「未评定」，不视为 `fail`；派发时按当前文件现算。

#### 3.1.3 版本与兼容

- `BOARD_VERSION` 维持 1：新增字段全部可选，旧版本读新看板会忽略未知键，新版本读旧看板
  缺失键按默认值处理。**不写迁移脚本、不回填历史卡片**。
- 旧实例（未升级）会无视 `depends_on` 直接派发：这是已知风险，见 §6.3。多实例混跑
  场景必须统一升级后才能使用编排。

### 3.2 依赖满足判据

#### 3.2.1 集成证明（唯一判据）

按顺序取第一个可核验的证据，全部失败则判「未满足」：

```text
route=merge 且 kind=two_parent:
    explicit_merge_commit 的 second_parent == 上游交付改动的 tip
    且 explicit_merge_commit 是 target tip 的祖先（git merge-base --is-ancestor）

route=merge 且 kind=fast_forward:
    explicit_merge_commit == 上游交付 tip 且是 target tip 的祖先

PR 路径（route=pr）:
    pr_head_sha 已合入 target —— 以「pr_head_sha 是 target tip 的祖先」为判据
    （PR 是否 marked MERGED 不单独作证据，因为它不保证本地 target 已同步）

无 ADR-025 交付记录的旧任务（本机 260 个中的绝大多数）:
    explicit_merge_commit 存在且是 target tip 的祖先 → 满足
    delivery_branch 存在且其 tip 是 target tip 的祖先 → 满足（合并后分支未删的常见形态）
    否则 → 未满足，原因记 unresolved_delivery_evidence
```

- 任一 Git 查询失败（仓库不可读、对象缺失、ref 不存在）→ **未满足**（fail-closed），
  不猜、不降级为「已满足」。
- 允许一次定向 `git fetch --no-tags <remote> <sha>` 补对象（与 ADR-025 §2.11 同口径），
  仍不可解析才判未满足。
- **不以 ADR-025 的 `spec_anchor_gate` 作为判据**：那是锚定任务的交付门，本 ADR 只问
  「上游改动是否已在 target 上」。

#### 3.2.2 前置过滤（不是证明）

在集成证明之前，上游必须同时满足：

```text
- 存在关联任务 card.task_ids，且取其最后一个（最新 attempt）
- meta.json 可读，且 normalize_task_status 不 ∈ {BLOCKED, CANCELLED, VERIFICATION_FAILED,
  DELIVERY_FAILED, EXECUTING, PAUSED}
- meta.accepted_delivery is True   # 只作过滤：排除明显不成立的上游
```

意图：「最新 attempt 已失败或仍在跑」时不必再做 Git 检查，直接判未满足，让阻断原因更可读。
**注意**：过滤通过不等于满足；`accepted_delivery=True` 且 PR 未合并时，§3.2.1 会判未满足。

#### 3.2.3 `--require verified` 的重新定义

原需求草稿的 `--require verified` 会放宽到 `DELIVERY_READY`——那会让下游工作在缺少上游
改动的基线上，与本 ADR 的核心判据冲突。本 ADR **取消该语义**，改名为：

```text
--require integrated   （默认，唯一正确语义）  上游改动必须已在 target
--allow-unintegrated   （显式危险开关）        跳过 §3.2.1，只做 §3.2.2 过滤
```

`--allow-unintegrated` 必须：写 `decision_log`（`confirmer` 取 RBAC 身份，
`evidence_refs` 指向卡片与被跳过的上游任务）、在编排结果与 Web 审计中标记
`unintegrated=true`、且下游任务 `meta` 注入 `anchor_upstream_unintegrated` 供事后归因。
它不是「宽松模式」，是**明知有集成风险仍继续**的显式声明。

### 3.3 产物传递

- 唯一通道：**先合并、后开跑**。下游 `run` 启动时的 `base_commit` 取当时 target HEAD，
  自然包含已合并的上游改动。
- 不引入：跨任务 worktree 共享、cherry-pick 传递、跨任务 artifact 目录
  （分别与 ADR-001、ADR-002 的边界冲突，且没有证据表明必要）。
- 因此**同一 repo 的多张卡必须严格串行**：并行会让两个任务的 `base_commit` 相同，
  各自交付后合并到同一 target 必然冲突或丢更新。跨 repo 才允许并行。

### 3.4 编排形态：模式 A（默认）+ 模式 B（显式授权）

PRD §1.1a 规定 merge 是保留的人工例外点。本 ADR 给出两种形态，默认最保守。

#### 模式 A：波次边界停下（默认）

```text
orchestrate --dry-run（默认）        只输出「现在可跑哪些卡」与阻断原因，不启动
orchestrate --yes                    逐波执行，每波结束即停，输出待人工 merge 清单
```

- 跑完一个波次后**不自动 merge**；返回 `pending_merge[]`（含 task_id、delivery_branch、
  PR URL、可复制的 `agent_go merge <task-id>` 命令）。
- 人执行 merge 后，再次 `orchestrate --yes` 会重新计算依赖满足并推进到下一波。
- 人介入次数 = 波数 − 1。这是**刻意的**：merge 决策留在人手上。

#### 模式 B：`--auto-merge`（显式授权委托）

- 波次内全部任务成功并达到 `DELIVERY_READY` 后，编排对每个任务调用
  `agent_go merge <task-id>`（复用既有命令，不新增合并实现）。
- 授权条件（全部满足才执行，任一不满足则该卡转人工）：
  1. 调用方显式传 `--auto-merge`；
  2. RBAC 身份具备 `merge` 权限（`rbac.can(identity, "merge")`）；
  3. 该卡 `automation != "manual"`（架构级/困难任务不自动合并）；
  4. 任务无 `high_risk_warnings`；
  5. mergeability 预检通过（复用 `delivery.check_mergeability`）。
- 每条自动合并必须写 `decision_log.record_decision(change=..., confirmer=<role:user>,
  evidence_refs=[task_id, delivery_branch], source="kanban orchestrate --auto-merge")`。
- 失败即停：某卡 merge 失败 → 该波剩余卡不 merge，编排停止，下游不启动。
- **回滚**：`--auto-merge` 不引入新状态；已合并的 commit 由 `git revert` 或目标分支回退
  （与今天人工 merge 后的回滚方式相同）。

### 3.5 编排算法（波次与级联阻断）

```text
cards := 选中的可执行卡（未归档、type ∈ {implementation, periodic}）
if 图中存在环 → 整批拒绝（不部分执行），返回环上的卡片列表
if 存在悬空依赖（依赖指向不存在/已删除卡） → 整批拒绝

for wave in topological_waves(cards):
    for card in wave:                      # 波内串行（同 repo 强制）
        blockers := [d for d in card.depends_on if state(d) in {failed, blocked}]
        if blockers:  mark card blocked(blocked_by=blockers); 不启动
        elif not satisfied_all(card.depends_on):  mark card waiting(unsatisfied=[...]); 不启动
        else: run card（传 --spec 当且仅当当前文件通过 L1）
    若本波有 failed/blocked →
        模式 A: 停止，返回 pending_merge + 阻断清单
        模式 B: 对成功卡执行 merge 授权流程；merge 失败即停
```

- 阻断语义与 `pipeline` 的任务内 DAG 对齐：上游失败 → 下游 `blocked` 且**不执行**。
- `--keep-going` 只允许跳过**失败卡的无关兄弟**（同波内无依赖关系的卡），
  **不解除**任何下游阻断。
- 结果结构与 `BatchResult` 同构，追加：`waves`、`waiting`、`blocked`、`blocked_by`、
  `pending_merge`、`unintegrated`。

### 3.6 与 `kanban batch` 的分工

| | `kanban batch` | `kanban orchestrate` |
|---|---|---|
| 依赖 | 无（按创建顺序） | `depends_on` 拓扑波次 |
| 失败语义 | 失败即停 / `--keep-going` 继续跑后续 | 下游级联阻断（`--keep-going` 不解除） |
| 合并 | 不合并 | 模式 A 停下等人工；模式 B 授权后合并 |
| 用途 | 同质任务批跑 | 有先后关系的需求单元 |

`batch` 的语义**保持不变**（改变它会破坏既有脚本）。两者并存，由人按场景选择。

同一处不一致必须消除：`batch_runner` 目前把 `spec_path` 直接传给 `--spec` 而不做 L1 预检，
`web_kanban._usable_card_spec` 则先预检、不过则按描述派发。同一份 Spec 走两条路径会
一个成功一个 `exit(EX_ERROR)`。本 ADR 规定**统一为 `_usable_card_spec` 语义**：
预检不过则按描述派发并告警（不静默、不阻断批跑）。

### 3.7 操作面接线

- CLI：新增 `agent_go kanban orchestrate [--cards] [--stage] [--limit] [--yes]
  [--auto-merge] [--allow-unintegrated] [--json]`。
  **修正（2026-11-20 核对）**：本节原先写「走 `commands/` 注册器，不改 CLI 核心分发」，
  该说法不成立——`cli._discover_subcommands` 只注册**顶层**命令，`kanban` 的子命令在
  `main()` 的 kanban 分支里硬编码分发。因此本项对 `cli.py` 的改动是「kanban 段加参数定义 +
  `main()` 加一行 `elif sub == "orchestrate"`」，如实记入影响面，见
  [L4 接线设计](../l4-orchestrate-wiring-design.md) §0。
- Web：`POST /api/kanban/orchestrate`。RBAC 动作显式映射为 `run`（与 `POST /api/tasks/run` 同权）；
  `--auto-merge` 额外要求 `merge` 权限。未显式映射会落到兜底 `write`（仅 admin），
  使 operator 无法编排，属实现缺陷，须在接线时一并修。
- 卡片删除/归档不改 RBAC。

## 4. 后果

- **正面**：依赖判据从「标记字段」换成「Git 对象关系」，下游基线缺失上游改动这一类
  静默错误不再可能；同一份卡片数据同时承载质量（`spec_status`）与顺序（`depends_on`）；
  `batch` 与 `orchestrate` 的边界清晰。
- **代价**：编排链路变长（每个波次需要人工 merge，模式 A 下人介入 = 波数−1）；
  实现需新增一条 Git 祖先检查路径（含 fail-closed 分支）；旧实例无视新字段。
- **非目标**：不改 `evaluate_accepted_delivery`；不改 `pipeline` 的任务内 DAG；
  不改 `batch` 语义；不做 PRD 多层分解；不做 Spec-as-Source；不引入跨任务工作区共享；
  不取消 merge 人工例外点（模式 B 是显式委托，不是取消）。
- **回滚**：不使用 `depends_on` 与 `orchestrate` 即回到今天的行为（`batch` / 单卡派发）；
  `spec_status` 只是展示字段，移除不影响任何判定。

## 5. 测试计划

| AC | 覆盖点 |
|---|---|
| RI-REQ-009 | `depends_on` 读写往返；旧卡缺失即 `[]`；不写迁移 |
| RI-REQ-010 | 自依赖/悬空 id/成环被拒；两阶段建卡成功；半途失败保留已建卡并标 `depend_on_pending` |
| RI-REQ-011 | 集成证明四条路径（two_parent / fast_forward / PR head 祖先 / 旧任务 merge commit）；`pr_url` 存在但未合并 → 未满足 |
| RI-REQ-012 | `--allow-unintegrated` 跳过证明但写 decision_log 并标 `unintegrated`；默认严格 |
| RI-REQ-013 | 上游失败 → 下游 `blocked` 且未启动；`--keep-going` 不解除下游阻断 |
| RI-REQ-014 | 成环/悬空整批拒绝，零部分执行 |
| RI-REQ-015 | 同 repo 波内串行；跨 repo 才并行 |
| RI-REQ-016 | `batch` 语义不变；`spec_path` 进入 argv 与 `as_dict`；L1 预检语义与 `_usable_card_spec` 一致 |
| RI-REQ-017 | 无跨任务工作区共享：断言不产生共享 worktree / 不 cherry-pick |
| 模式 B | 授权五条件逐条；缺一即转人工；每次自动 merge 有 decision_log |
| 兼容 | 旧看板（无新字段）可读可写；新看板被旧代码读取时不丢字段 |

补充（不另编 AC）：

- Git 查询异常（仓库不可读/对象缺失）→ 未满足，且不出现「异常即通过」。
- `DELIVERY_READY` + `accepted_delivery=True` 仍判未满足（状态不可替代证明）。
- `apply_local_delivery(advance_target=False)` 的 merge commit（未进 target）判未满足。

## 6. 风险与签署前待定项

### 6.1 已识别风险

- **模式 B 稀释例外点**：自动 merge 会让「merge 决策」逐步无人。缓解：默认关闭、
  五条件全满足才执行、每次写 decision_log、`automation=manual` 一律转人工。
- **祖先检查依赖本地 target 是最新**：本地未 fetch 时可能误判未满足。缓解：允许一次
  定向 fetch；判未满足而不判满足（错向安全）。
- **两阶段建卡的中间态**：`depend_on_pending` 卡片可能被误派发。缓解：该标记使卡片在
  编排中被跳过，并在 UI 显示需人工补齐依赖；单卡派发不受影响（单卡本就不保证顺序）。
- **旧实例混跑**：未升级实例无视 `depends_on`，可能乱序派发。缓解：文档要求多实例统一
  升级；本 ADR 不引入强制版本拒绝（会破坏既有部署）。

### 6.2 签署前须确认（本 ADR 的决策项，不是实现细节）

| # | 事项 | 建议默认 |
|---|---|---|
| 1 | 模式 B 的委托范围 | 仅 `--auto-merge` 且五条件全满足；其余一律人工 |
| 2 | `--allow-unintegrated` 是否保留 | 保留，但必须写 decision_log 且标 `unintegrated` |
| 3 | 编排的 RBAC 动作 | 复用 `run`；`--auto-merge` 额外要求 `merge` |
| 4 | 两阶段建卡失败时是否回滚已建卡 | 不回滚（保留已审内容），标 `depend_on_pending` |
| 5 | 是否升 `BOARD_VERSION` | 不升（字段全可选）；若签署要求防混跑再改为 2 |

### 6.3 未解决项（不阻塞签署，随实现登记）

- 需求变更的反向追踪（上游 Spec 改了，已建下游卡是否失效）——本期不做。
- 跨 repo 编排时 target 不一致的语义（不同 repo 不同 target 分支）——默认要求同批同
  `target_branch`，否则拒绝。
- `orchestrate` 与 `triggers` 自动建卡的交互（触发器建的卡无依赖）——按无依赖处理。

## 7. 签署记录（Accepted 2026-11-20）

| # | 事项 | 决定 |
|---|---|---|
| 1 | 依赖满足判据 | **通过**：Git 祖先检查（`explicit_merge_commit` / `delivery_branch` tip / `pr_head_sha` 是否为 target tip 祖先）；`accepted_delivery` 与任务状态只作前置过滤 |
| 2 | 编排形态 | **通过**：模式 A 默认（波次边界停下等人工 merge）+ 模式 B `--auto-merge` 显式授权（五条件全满足） |
| 3 | `spec_status` 定位 | **通过**：UI 缓存，不作判定输入；派发/批跑一律用当前文件重算 L1 |
| 4 | `batch` 语义 | **通过**：不变（失败即停 / `--keep-going`）；L1 预检对齐 `_usable_card_spec`（不过则按描述派发并告警） |
| 5 | `BOARD_VERSION` | **通过**：维持 1（新字段全部可选，不写迁移、不回填历史卡片） |

§6.2 的五项一并确认（采纳建议默认值）：

| # | 事项 | 决定 |
|---|---|---|
| 1 | 模式 B 的委托范围 | 仅 `--auto-merge` 且五条件全满足；其余一律人工 |
| 2 | `--allow-unintegrated` 是否保留 | 保留；必须写 `decision_log` 且标 `unintegrated` |
| 3 | 编排的 RBAC 动作 | 复用 `run`；`--auto-merge` 额外要求 `merge` |
| 4 | 两阶段建卡失败时是否回滚已建卡 | 不回滚（保留已审内容），标 `depend_on_pending` |
| 5 | 是否升 `BOARD_VERSION` | 不升 |

> 签署后进入实现；实现不得改变上述决定，若需变更须修订本 ADR 并重新签署。

## 附录 A：实施编排

> 执行进度（2026-11-20）：**L1–L5 全部落地**。L5 完整扫描发现 G1（AC-RI-001~008）
> 此前**整块未实现**（`requirement_decompose.py` 无 L1 闭环），已按 §3.1 补齐。
> 现状：**AC-RI-001~036 全绿（36/36）**，全量 4270 测试通过、ruff 零新增，
> 真实看板 dry-run 与端到端波次判定已验证。验收报告：
> [L5 验收报告](../../evidence/requirement-intake/L5-acceptance-20261120.md)。

| Lane | 内容 | 独占文件 | 状态 |
|---|---|---|---|
| L1 卡片契约 | `depends_on` / `spec_status` 字段、校验、两阶段建卡、拓扑波次 | `kanban.py`、`tests/test_kanban_deps.py`（L1 段） | ✅ 已实现（17 例） |
| L2 集成证明 | 祖先检查、四路径、fail-closed、定向 fetch | 新建 `kanban_deps.py`、`tests/test_kanban_deps.py`（L2 段） | ✅ 已实现（13 例） |
| L3 编排器 | 波次、级联阻断、模式 A/B、decision_log | 新建 `kanban_orchestrate.py`、`tests/test_kanban_orchestrate.py` | ✅ 已实现（17 例） |
| L4a `spec_gate` + batch | L1 预检单点化、`as_dict` 补 `spec_path` | 新建 `spec_gate.py`、`batch_runner.py`、`web_kanban.py` | ✅ 已实现（19 例） |
| L4b CLI/Web 接线 | CLI 子命令、Web 端点、互斥锁、RBAC 映射 | `cli.py`、`web_kanban.py`、`web_handler.py`、`web_ops.py` | ✅ 已实现（17 例） |
| **L5 验收** | **AC-RI-001~036 全扫描 + 真实任务验证** | `tests/`、`docs/evidence/` | ✅ **36/36 通过**（G1 缺口已补，13 例新增） |

**L5 关键发现**：首轮扫描 36 条 AC 有 21 条缺口，其中 **8 条是功能完全未实现**
（G1：事实注入 / L1 闭环 / 有界修复 / 四级 spec_status / 建卡闸门），另 12 条是测试名
与实现不符、1 条指向不存在的文件。只跑全量 pytest 无法暴露第一类缺口——对应测试并不存在。

依赖：L1 → L3；L2 → L3；L4 依赖 L1+L3。L1 与 L2 可并行（文件不重叠）。

**L4b 实现要点（与本文 §3.7 的差异，已回写）**：

- CLI 分发确实落在 `main()` 的 kanban 分支（一行），与 §3.7 修正一致；未使用 `commands/` 注册器。
- 退出码：原设计把「开跑前拒绝」定为 3，但 `exit_codes.py` 的 3 已表示系统错误，
  实现改用 **2**（输入/用法问题）。
- `--auto-merge` 在 CLI 侧无 `merge` 权限时**直接拒绝**（不静默降级为模式 A，
  否则会让人误以为已自动交付）；Web 侧返回 403。
- Web 互斥用独立锁文件 `~/.agent_go/orchestrate.lock`（`kanban.lock` 只在单次读改写时短暂持有）。

L1/L2/L3 落地要点（供 L4b 消费的已冻结接口）：

```text
# kanban.py（L1）
validate_depends_on(card_id, depends_on, board=None) -> list[str]   # 非法抛 KanbanError
set_depends_on(card_id, depends_on) -> dict
create_cards_with_dependencies(specs) -> {cards, key_to_id, errors}  # 两阶段，失败标 depend_on_pending
topological_waves(cards=None) -> list[list[card_id]]
card_dependency_state(cards=None) -> {cycle, dangling, pending}
SPEC_STATUSES / DEPEND_PENDING

# kanban_deps.py（L2）
check_integration(task_dir, repo, target_branch, *, remote=None) -> IntegrationState
dependency_satisfied(upstream_task_ids, agent_go_dir, repo, target_branch, *, remote=None)
    -> (ok, unmet[{task_id, reason, route, commit, details}])
is_ancestor(repo, ancestor, descendant) -> True | False | None   # None = 不可判定

# kanban_orchestrate.py（L3）
orchestrate(*, cards=None, stage="implementation", limit=0, yes=False,
            auto_merge=False, allow_unintegrated=False, timeout=3600,
            identity_ok=False, confirmer="") -> OrchestrateResult
OrchestrateResult.as_dict() -> {dry_run, mode, waves, ran, succeeded, failed, skipped,
                                items, waiting, blocked, pending_merge,
                                unintegrated, rejected}

# spec_gate.py（L4a）
usable_spec_path(spec_path, repo=None, *, label="", log=None) -> str
```

每 lane 完成定义：本 lane AC 通过；`pytest tests/test_kanban_deps.py
tests/test_kanban_orchestrate.py tests/test_web_kanban.py -q` 全绿；文档同步
`docs/spec.md` 与模块目录。
