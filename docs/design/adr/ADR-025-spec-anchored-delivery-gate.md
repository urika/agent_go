# ADR-025 Spec-Anchored 交付门与证据 / 范围契约

> 状态：**Accepted**（2026-11-20 签署；第二刀可开工）
> 签署：决策人 2026-11-20 授权；§7 四项按文档默认值确认，模块归属定为新建
> `agent_go/spec_anchor.py`（见附录 A.4）。
> 门禁效力：本 ADR 已满足第二刀前置；实现仍须遵守本文条款，不得扩大适用范围。
> 需求基线：[Spec-Anchored 需求规格 v1.4](../spec-anchored-requirements-20261119.md) §3、§7、§8。
> 相关：[ADR-007 Accepted Delivery](ADR-007-accepted-delivery.md)（原判定不变）、
> [ADR-002 完成边界](ADR-002-completion-boundaries.md)、
> [ADR-023 制度三件套](ADR-023-effects-observe-stage.md)（**不是**本门禁，勿混用）。
> 限定：[spec-closed-loop-design.md](../spec-closed-loop-design.md) §11.1、§11.5。

## 1. 背景

L2（Spec-First）下，规格只在执行前介入；交付是否成立由 `evaluate_accepted_delivery()`
独立判定，规格的逐条验收不参与。结果是三类失真无法区分：

- 规格已声明 AC，但没有任何证据表明它被执行过；
- 验证通过，但改动落在规格 §3 之外；
- 规格修订后，旧证据仍然「看起来」成立。

L3（Spec-Anchored）只对显式 opt-in 的任务，在原判定上**追加**一个确定性规格门。
不做 Spec-as-Source：代码仍可由人或 Agent 修改，规格不生成实现。

## 2. 决策

### 2.1 适用范围与默认

- 唯一解析：`spec.resolve_spec_mode(cli_mode, front_matter_mode, force)`。
  CLI 覆盖规格头；都未指定或 `--force` 返回 `off`。
- 只有 `meta.spec_mode == "anchored"` 的任务进入新门。
- 无 Spec、`off`、历史任务：判定、恢复、状态名逐字不变（REQ-002）。
- 不把 Spec 设为所有新任务的强制入口（限定 §11.5）。

### 2.2 合取判定

```text
base = evaluate_accepted_delivery(meta, repo)      # 现有条件一条不减
if meta.spec_mode != "anchored": return base
accepted = base.accepted_delivery and spec_anchor_gate(facts).ok
```

规格门只作为**追加条件**；原判定失败时，规格门通过也不得成功（AC-004）。
规格门是纯函数：无 I/O、无模型、不读 `spec_hash_verified` 决定通过与否。
门失败条件（需求 §3.4）：`snapshot_ok` 假、任一已声明 AC 无当前哈希下的有效最后一次
完成证明、`trace_status` 非 complete、`scope_status` 非 pass、存在仍阻断的偏差。

### 2.3 事实层与门的分离

`load_anchor_facts` 是唯一读盘者，返回封闭结构；`spec_anchor_gate` 只消费该结构。
字段（需求 §3.4，**本 ADR 冻结其名称与语义**）：

```text
spec_mode, spec_hash, spec_snapshot, snapshot_ok
ac_declarations, ac_evidence, verification_results
deviations, resolutions
scope_status, scope_changed_paths, scope_base_commit, scope_delivery_commit
delivery_evidence_status, delivery_evidence, pr_head_sha   # 见 2.6（解决 recover 复核）
trace_status, delivery_status, spec_hash_verified
```

`ScopeResult = {status, base_commit, delivery_commit, delivery_evidence_status,
delivery_evidence, changed_paths}`，`status ∈ {pass, violation, unknown}`；
`delivery_evidence_status ∈ {valid, invalid, missing}`。任何无法判定都返回 `unknown`
并阻断，不 fail-open。

**本 ADR 不涉及资产与信息注入**：Skill、场景包、ABB/SBB、instance 历史、
asset-supply 卡、Wiki 与 jev 建议均不进入 `AnchorFacts`，也不作为 AC 证据或门的输入。
注入清单属于任务记忆（功能架构 §4.1 的上下文包），本 ADR 既不要求也不据此放行。
跨仓口径见 §5。

### 2.4 成功状态的唯一写入口

`finalize_delivery(meta, repo, facts)` 是唯一允许写 `accepted_delivery=true` 或
`status=ACCEPTED_DELIVERY` 的地方；`spec_hash_verified` 只在该函数判定成功**之后**写入。
今天的写入口（第二刀必须全部收口，AC-013 逐处覆盖）：

| 位置 | 现状 |
|---|---|
| `delivery.apply_delivery_result` | 写原判定 |
| `delivery.apply_local_delivery`（约 390–394 行） | 无 failed/blocked 即写成功 |
| `pipeline` 收尾（约 1121–1125 行） | 原判定通过即写成功 |
| `cli.cmd_pr`：`gh pr create` 成功 | 直接写成功 |
| `cli.cmd_pr`：already exists 复用 | 直接写成功 |
| `cli.cmd_merge`：GitHub 已合并同步 | 直接写成功 |
| `cli.cmd_merge`：本地 merge 成功（约 3395–3412 行） | 无 failed/blocked 即写成功 |
| `recover`（约 292–326 行） | 保留旧成功，或因 PR / merge 升为成功 |

锚定任务的 `recover` 必须重算，不得因旧状态或 `pr_url` 升为成功。

### 2.5 证据与偏差的唯一生产者

| 产物 | 生产者 | 门 |
|---|---|---|
| 命令类 `ac_evidence` / `verification_result_id` | `executor` 验证循环 | 只核验 |
| 人工 `ac_evidence`（human-check） | `agent_go spec check` | 只核验 |
| 范围偏差事件 | `check_delivery_scope`（交付前） | 只核验 |
| 偏差决议 | `agent_go deviation resolve`（追加事件） | 只核验 |

- 验证循环为每条结果分配 `verification_result_id`，记录执行当时的 `git rev-parse HEAD`，
  并在命令命中某 AC 绑定时追加证据。**不做事后从交付集合里挑 commit。**
- `spec check` 的 `commit_hash` 取自被检查的交付版本，拒绝调用者自由填写；不写成功状态。
- 范围检测独立于失败路径：验证已通过仍要检测（REQ-016）。
- 决议按文件追加顺序取最后一条；时间戳不参与排序。`approve` 仅在
  `spec_rewrite_required=false` 且哈希等于当前时解除。

### 2.6 交付身份契约（`delivery_evidence`，本 ADR 新增）

范围复核必须能在分支被删除或移动后仍可判定，因此交付关系必须持久化，而不是
每次从可移动的 ref 重新推断：

```text
delivery_evidence = {
  route: "pr" | "explicit_merge" | "local_advance" | "none",
  delivery_commit: str,          # 任务侧冻结 SHA（= meta.delivery_commit）
  pr_head_sha: str | null,       # 实际 PR head OID，必须等于 delivery_commit
  pr_base: str | null,
  merge_kind: "merge_commit" | "fast_forward" | null,
  merge_commit: str | null,      # explicit_merge_commit
  merge_first_parent: str | null,   # 合并时的 target tip
  merge_second_parent: str | null,  # 必须等于 delivery_commit（ff 时为空）
  target_tip: str | null,
  recorded_at: str
}
```

判定规则：

- PR 路径：`pr_head_sha == delivery_commit`；查询失败或不一致 → `scope_status=unknown`。
- 双亲 merge：第二父 == `delivery_commit`，第一父 == 当时 target tip；
  **不得比较 `base_commit` 与 `explicit_merge_commit` 的整棵树**（第一父链含 target 前进）。
- fast-forward：`merge_commit == delivery_commit`。
- `recover` 范围复算：有可验证的 PR head / merge-parent 记录时，用冻结 SHA 复算，
  **不要求 branch ref 仍存在**；无此证据则要求 branch HEAD == 冻结 SHA，否则 fail-closed。
- 原 `evaluate_accepted_delivery` 对 delivery branch 存在性的要求保持不变（本契约只服务范围复算）。
- `delivery_evidence_status` 由记录自身推导：记录缺失 = `missing`；字段缺失、投影字段
  与记录冲突、或 Git 对象/父关系无法核对 = `invalid`；全部核对通过 = `valid`。
  非 `valid` 时 `scope_status=unknown` 并阻断。

范围 diff 固定为 `git diff --name-status -z --no-renames <meta.base_commit> <delivery_commit>`；
`base_commit` 取 dirty-baseline 处理完成后、创建子任务前的基线。每个变更路径必须命中至少
一条 `in-scope` 且不命中任何 `do-not-touch`；目录按完整路径段匹配。

### 2.7 修订

新哈希写新快照（`spec_snapshots/<hash>.md`），旧文件保留并在 `spec_revisions[]` 记账；
旧哈希下的 `ac_evidence` 全部失效。`spec_hash_verified` 在本次成功写入后才更新。

### 2.8 指标分层（可执行口径）

`accepted_delivery` 自本变更起按 `spec_mode` 分层报告。以下为**判定口径**，不是建议：

1. **分母分层**：锚定与非锚定各自独立统计，任何汇总数必须同时给出两层与各自 n。
2. **窗口**：按自然周或批次；同一窗口内不得跨层合并。
3. **unknown**：单列 `anchor_evidence_unknown`，不计入模型能力失败，也不计入成功。
4. **成本归属**：新增的 HEAD 读取、证据追加、范围 diff、PR/merge SHA 查询计入
   `verification_cost` / `delivery_cost`，不摊入 `model_cost`。
5. **历史基线隔离**：`delivery-20260820`、`decision-20260812` 等批次不含锚定任务，
   禁止回填或混比；锚定任务首个基线另行命名（建议 `anchored-<date>`）。
6. **方向声明**：锚定任务的 Accepted Delivery Rate 下降、Cost per AD 上升，属于口径
   变严的预期效应，不得表述为能力变化；对外必须同时给出非锚定层。
7. **样本门槛**：AC-017 的功能验收 n≥1；任何对外趋势结论要求 n≥10（与阶段 D 的
   ≥10 review 决策口径一致），不足时标注「样本不足」而不是给比例。

**实现落点**：`metrics.compute_spec_mode_layers()` 产出 `anchored` / `off` 两层
（各含 `n`、`accepted_delivery_count`、`accepted_delivery_rate`、`anchor_evidence_unknown`、
`cost_usd`、`cost_per_accepted_delivery_usd`），分母为 0 时给 `None`；`_note` 固定声明
不可合并与 n<10 的门槛。bench 记录写 `spec_mode` / `anchor_gate_reasons`，
`metric_report.build_metric_freeze_report` 另出 `spec_mode_layers` 与
`stress_spec_mode_layers`。`anchor_gate_reasons` 里 `scope_unknown` 与
`delivery_evidence_*` 计入 `anchor_evidence_unknown`；旧记录无该字段按非 unknown 处理。

### 2.9 事实来源、存储与投影

**trace_status（P1-1）**

- 唯一来源是 `governance.assess_traceability`（纯函数），不新增第二套判定。
- pipeline 收尾已写 `meta["traceability"]`（约 1082 行）；`load_anchor_facts` 只读取。
- 交付阶段（`pr` / `merge` / `recover`）在 `finalize_delivery` 前必须重算并覆盖
  `meta["traceability"]`，因为 `delivery_branch`、`pr_url`、`explicit_merge_commit`
  在此阶段才出现。
- 字段缺失或计算异常 → `trace_status="incomplete"`（fail-closed），不得 fail-open
  视为 complete。

**存储（P1-2）**

- `verification_results` 的权威存储仍是 `meta.results[].verification_results[]`，
  不新建第二份；只新增 `verification_result_id` 字段。
- `ac_evidence` 存 `<task_dir>/ac_evidence/<source>.jsonl`，append-only，每行一条
  **需求 §3.5** 的记录。`source` 为子任务 id（`sub-<id>`）或 `human`。
- 合并顺序：按 `meta.results` 的子任务顺序，同一文件内按行序，`human.jsonl` 最后。
  该顺序是「追加顺序」的唯一含义，不使用时间戳。
- 每次追加为单次 write + flush + fsync；单行超过 64 KiB 视为写入失败。
  该条无效但不得影响同文件其他行。
- 每条记录必须有 `evidence_id`；`evidence_id` 重复的记录视为无效。
- 选择 jsonl 而非 `meta.json` 的原因：并行子任务与 CLI 进程会同时写任务目录，
  meta 读改写会互相覆盖；追加文件是唯一低冲突且可审计的方案。

**扁平化投影（P1-3）**

- `AnchorFacts.verification_results` 由 `meta.results` 展平得到：
  `results` 顺序 → 每个 `verification_results` 顺序。
- 字段映射：`verification_result_id`（新）、`command`、`exit_code`、`attempt`（int）、
  `commit_hash`。
- 缺少 `verification_result_id` 或 `commit_hash` 的历史记录保留在原始 results 中，但
  **不可用作 AC 证据**（不删除、不补造）。
- 同一 `verification_result_id` 出现多次 → 该 id 无效。
- 原始记录上的 `type`（`acceptance` / `acceptance_restore` / `semantic_advisory` 等）
  不进入封闭字段，其可用性见 2.10。

### 2.10 与既有能力的复用边界

**spec_test（ADR-012）产生的验收结果（P1-4）**

- `acceptance` 结果由验证循环写出，天然获得 `verification_result_id`，可以作为 AC
  证据，但必须同时满足：命令字符串与 AC 绑定完全相等；`type="acceptance"`；
  若存在 `meta.acceptance` 的冻结 manifest，其 sha256 未变。
- `acceptance_restore` 是重放前的恢复动作，不得作为通过证据。
- `semantic_advisory` 是 LLM 结论，不得作为 AC 证据。
- `spec_test` 关闭时行为不变；本 ADR 不因此新增第二条证据通道。

**实现落点**：`spec_anchor.acceptance_manifest_drifted()` 逐文件比对 `meta.acceptance.sha256`
与 `acceptance/files/` 的实际字节；无冻结记录返回 False（无绑定可言），有记录但文件缺失、
哈希不符或无从核对时返回 True。`_flatten_verification_results()` 据此把 `acceptance`
结果标 `_invalid`，并把 `acceptance_restore` / `semantic_advisory` 一律标 `_invalid`。
`type` 仍不进封闭字段，只在事实层决定可用性。

**actor 的可信来源（P1-5）**

- `actor` 只能来自 `rbac.resolve_identity`：`<role>:<user>`；token 模式为
  `token:<hash8>`。不接受 `--actor` 之类自由填写，脚本与 CI 亦然。
- `identity_mode=open`（本地单机未配置 token）允许记 `actor="local:open"`，
  审计层据前缀区分；不因此放宽 human-check 的其他条件（`at`、`note`、commit 仍须有效）。
- 目的：让人工证明可追溯到人或角色，而不是任意字符串。

### 2.11 可用性与恢复（fail-closed 的边界）

- `unknown` 始终阻断，不降级为 fail-open。
- 瞬时失败（PR API 5xx/超时、网络错误）：最多 3 次指数退避后仍失败才记 `unknown`。
- Git 对象缺失（浅克隆、未 fetch）：先按记录中的 SHA 执行一次
  `git fetch --no-tags <remote> <sha>`，仍不可解析才记 `unknown`。
- 恢复路径：外部条件修复后重跑 `agent_go pr` / `agent_go merge` / `agent_go recover`，
  由 `finalize_delivery` 重算；**不提供手工写成功或跳过门的命令**。
- `--force` 只影响开跑时的模式解析（结果为 off），不能绕过已锚定任务的既有事实。
- `unknown` 按 §2.8 单列计数，不作为模型能力失败。

**实现落点**：`spec_anchor._ensure_commit()` 在 `git cat-file -e` 失败时调用
`_fetch_missing_object()`（`git fetch --no-tags <remote> <sha>`，remote 取
`meta.remote_url`，缺省 `origin`），补拉后仍不可解析才返回 unknown；该路径只用于
`check_delivery_scope` 的 `base_commit` / `delivery_commit`。
`cli._fetch_merged_pr_commit()` 对超时/网络/非零退出做 3 次指数退避（1s、2s）；
查询成功但未合并是确定性结论，不重试。

### 2.12 与 ADR-007 的关系（局部取代）

- 本 ADR 不修改 `evaluate_accepted_delivery` 的任何条件。
- 仅对 `spec_mode=anchored` 的任务，局部取代 ADR-007 中 recover 的
  「保留旧成功 / 因 `pr_url` 升为成功」：必须经 `finalize_delivery` 重算。
- 非锚定任务继续按 ADR-007；ADR-004（recover 不提交孤儿改动）与 ADR-002
  （commit 是完成边界）不变。

## 3. 后果

- **正面**：锚定任务的「成功」可被复核到规格版本、逐 AC 证据与范围；交付关系在分支
  删除后仍可判定；非锚定任务零行为变化。
- **代价**：验证循环多一次 HEAD 读取与证据追加；交付路径多一次 diff 与 SHA 核对；
  `finalize_delivery` 收口触及 7 处写入口与 `recover`，需逐处回归。
- **非目标**：不改原判定条件；不改偏差类型枚举；不把架构审查、Wiki、jev 纳入成功判定；
  不做 Spec-as-Source；不回填历史 `meta.json`。
- **回滚**：任务不带 `spec_mode=anchored` 即走旧路径；`--force` 强制 off；
  新增字段均为可选，缺失按 off / unknown 处理。

## 4. 与既有红线的边界

1. 限定 `spec-closed-loop-design.md` §11.1：后段「观测 + 标记」继续适用于非锚定任务；
   锚定任务的规格门是硬阻断，且只是原判定的追加条件。
2. 限定 §11.5：`spec_mode` 缺省即不进入新门；本期不强制所有任务使用 Spec。
3. 规则与 jev 不进入 `verdict`、AC 证据或成功状态写入路径。
4. `commit` 仍是完成边界；`recover` 不替用户提交孤儿改动（ADR-004）。

## 5. 与 swe-eval 供给实验的边界（N5 等）

swe-eval 的供给实验与这里的交付门回答不同问题：前者问「多给 agent 一些参考，能不能提高
解决率」，后者问「这次交付是否已被证据证明」。两者不得互相替代，也不得互相引用为结论。

**已发生的事实**（跨仓，只作背景，不作为本 ADR 的依据）：

- N5＝仓库测试模式检索（同模块既有测试样例注入，`SWE_TEST_PATTERN=1` 缺省关）。预注册
  `swe-eval/docs/n5-testpattern-prereg-20261117.md`；判读
  `swe-eval/results/experiments/exp-20261117-n5-testpattern-ab/JUDGMENT-20261118.md`。
- 读数：槽级 N5 2/16 vs off 3/16（−6.25pp，方向阴性）；N5 臂空转 83%（10/12 FULL-IDLE），
  高于同批 off 臂 71% 与历史先验 15–36%。判负并退役，资产保留 retired-candidate。
- 归因：注入完整既有测试文件诱导「仓库已有测试＝参考已足够」的错觉，放大自认完成信号。

**边界规则**：

1. 门不消费任何供给产物。N5 测试样例、spec card、EARS、失败锚、instance 历史、
   asset-supply 卡等，均不得写入 `ac_evidence`、`verification_results` 或
   `delivery_evidence`，也不得作为 `spec_anchor_gate` 的输入。
2. 供给只作用于上下文。其效果属于功能架构 §4.1 的注入层，由评测 A/B 判定；交付门不读、
   不评、不据此放行。
3. 判据正交。供给实验用统计判据（McNemar、resolve 率、空转率、墙钟）；交付门用确定性
   证据（哈希、逐 AC 证据、diff、SHA）。不得用 A/B 的显著性替代或推翻门的判定。
4. 反向不成立。门的通过/失败**不能**当作供给实验的能力证据：样本口径不同（锚定任务 vs
   评测实例），且门是 fail-closed，统计上必然有偏。
5. 不预埋能力。若将来要让门消费「本次任务引用了哪些资产」这类清单，必须新开 ADR 定义
   字段、来源、失效与回滚；本 ADR 明确不预留该通路。

**理由**：N5 的反噬表明「多给参考」既不产生完成证明，还可能削弱实现动力；把供给当证据会
把「agent 看到了什么」与「交付是否被证明」混为一谈，破坏失败归因，也会污染阶段 D 的
审查后修改率、盲区命中率与复发可见率等信任指标。

## 6. 测试计划

| AC | 覆盖点 |
|---|---|
| AC-001/004/006 | 非锚定不读门；原判定失败不得因证据齐全成功；合取 |
| AC-007/010/016 | 人工证明双向；证据必须匹配验证结果；失真哈希不是通过路径 |
| AC-008/011 | 决议取最后一条；验证循环写 ID + 当时 HEAD |
| AC-013 | 7 处写入口 + recover 全部走 `finalize_delivery` |
| AC-014/019/021/022 | 交付前范围偏差；diff 边界；target 前进/分支删除；路径匹配 |
| AC-023 | two-parent / fast-forward 的 `delivery_evidence`、target tip 与 parent SHA 核验 |
| AC-009/018 | 快照字节与规范指针（第一刀已覆盖） |
| AC-012/015/017 | 修订链；PR 正文哈希；真实任务人工验收 |

补充（不另编 AC，随 AC-001/003 覆盖）：

- 在任务目录注入 N5 类样例、instance 历史或 asset-supply 卡后，`AnchorFacts` 与门结果
  必须与未注入时逐字相同——证明门不消费供给产物。
- `trace_status` 缺失时按 `incomplete` 阻断（§2.9），不得出现「缺失即通过」。
- 同一 `evidence_id` / `verification_result_id` 重复时该条无效（§2.9）。
- `actor` 只接受 `rbac.resolve_identity` 的产物；自由填写被拒绝（§2.10）。
- 瞬时 PR API 失败在退避重试耗尽前不得写成 `unknown`（§2.11）。

## 7. 签署记录（Accepted 2026-11-20）

| # | 事项 | 决定 |
|---|---|---|
| 1 | `delivery_evidence` 的 `schema_version` 扩展 | 允许，只增不改；旧字段不得改义 |
| 2 | `check_delivery_scope` 结果写入 `events.jsonl` | 写摘要事件供排障，不参与判定 |
| 3 | `identity_mode=open` 下的 actor | 允许 `actor="local:open"`；其余 human-check 条件不放宽 |
| 4 | `unknown` 前的重试 | 3 次指数退避；Git 对象缺失时额外 1 次定向 fetch |
| 5 | 模块归属 | 新建 `agent_go/spec_anchor.py` 承载 facts/gate/scope；`spec.py` 保留第一刀 |

> 签署后进入实现；实现不得改变上述决定，若需变更须修订本 ADR 并重新签署。

## 附录 A：实施编排（第二刀）

> 执行进度（2026-11-20）：L1（facts/gate）、L2（`finalize_delivery` 收口 7 处写入口 + recover）、
> L3（executor 结果 ID / 当时 HEAD / `ac_evidence`）、L4（`check_delivery_scope` + 交付身份）、
> L5（`spec check` / `deviation resolve`）与 L6 集成测试均已落地；全量 4149 测试通过。
> L7（第三刀）修订链与 PR 身份亦已落地；仅 AC-017 的真实任务记录待执行。
>
> 评审 P1 收口复核（2026-11-20）：P1-1/2/3/5/7 已在代码中；P1-4（冻结验收件哈希与
> 不可用结果类型）、P1-6（定向 fetch + PR 查询退避）、P1-8（分层指标）此前只在正文，
> 现已补实现并加回归（`tests/test_anchor_review_followups.py`，12 例）；
> §7 决定 2（范围摘要写 `events.jsonl`）同步实现。全量 4146 绿。

### A.1 现在可做 / 必须等待

| 项 | 状态 | 说明 |
|---|---|---|
| 需求与契约冻结 | ✅ | 需求 v1.4 + 本文 §2 |
| 切片计划 | ✅ | `docs/tasks/task-spec-anchored-slice-2.md`、`-slice-3.md` |
| 接口签名冻结 | ✅ 本附录 | 见 A.2；变更须通知全部 lane |
| ADR 签署（§7 四项） | ⏳ | 决策人确认后改 Accepted 并合并 |
| 第二刀代码 | ⛔ | 等待签署 |

### A.2 先冻结的跨 lane 接口

```text
# spec.py（或 spec_anchor.py，见 A.4）
load_anchor_facts(task_dir, scope_result) -> AnchorFacts | error
spec_anchor_gate(facts) -> (ok, reasons)
check_delivery_scope(meta, repo, spec_snapshot) -> ScopeResult
parse_delivery_evidence(meta) -> (delivery_evidence_status, DeliveryEvidence | null)

# delivery.py
finalize_delivery(meta, repo, facts) -> result
record_delivery_evidence(meta, route, delivery_commit, **fields) -> None

# executor.py
_run_verification_cmd(...)                       # 结果新增 verification_result_id / commit_hash
append_ac_evidence(task_dir, record)             # 追加到 ac_evidence/<source>.jsonl
```

字段与语义以本文 §2.3、§2.6、§2.9 为准；实现不得自行增删封闭字段。

### A.3 并行泳道

| Lane | 内容 | 独占文件 | 依赖 | 可并行于 |
|---|---|---|---|---|
| L1 事实与门 | facts 加载、门、交付记录解析、trace_status 读取 | `spec.py`（新段）、`tests/test_anchor_facts.py`、`tests/test_delivery_gate.py`（门部分） | 接口冻结 | L3 全并行 |
| L3 证据写入 | 结果 ID、当时 HEAD、`ac_evidence` 追加 | `executor.py`、`tests/test_verification_evidence.py` | 接口冻结 | L1 全并行 |
| L4 范围检测 | `check_delivery_scope`、ScopeResult、路径匹配复用 | `spec.py`（另一段）或 `spec_anchor.py`、`tests/test_scope_guard.py` | L1 的 ScopeResult 类型 | L2 前半段 |
| L2 写入口收口 | `finalize_delivery`、7 处写入口、recover、交付记录写入 | `delivery.py`、`pipeline.py`、`recover.py`、`cli.py`（pr/merge 段） | L1 + L4 返回类型 | L3 |
| L5 CLI 命令 | `spec check`、`deviation resolve`、`pr_head_sha` 读取 | `cli.py` | L2 完成（同文件） | 无（串行） |
| L6 集成验收 | 全 AC 扫描、全量回归、真实任务前置 | `tests/`、文档 | L1–L5 | 最后 |

### A.4 波次与冲突治理

```text
Wave 0（现在）  接口冻结 + 切片 task spec            ✅
Wave 1          L1（事实/门） ∥ L3（证据写入）       文件不重叠
Wave 2          L4（范围检测）                       仅依赖 L1 的类型
Wave 3          L2（写入口收口）                     cli.py 只碰 pr/merge 段
Wave 4          L5（CLI 命令）                       与 L2 串行（cli.py 同文件）
Wave 5          L6（集成验收 + 全量回归）
```

- **单文件单 owner**：`spec.py`（L1 → L4 顺序）、`cli.py`（L2 → L5 顺序）、`executor.py`（L3）。
- 若要求 L1/L4 真正并行，应新建 `agent_go/spec_anchor.py` 承载 facts/gate/scope，
  `spec.py` 只保留第一刀。这是 §7 未决的模块归属项，需签署时一并确认。
- 任何 lane 改动 A.2 的签名，必须先改本附录并通知全部 lane。

### A.5 每个 lane 的完成定义

1. 本 lane 的 AC 可执行且通过；手工塞证据的测试不算（AC-011 必须从验证循环输出断言）。
2. 非锚定路径回归：`pytest tests/test_spec.py tests/test_cli.py tests/test_pipeline.py -q` 全绿。
3. 文档同步：公开接口变化更新 `docs/spec.md`；模块变化更新 `docs/design/module-catalog.md`。
4. 不引入新的成功状态写入口；收口只减不增。

### A.6 观测与回滚

- 每个 lane 合入后跑全量 `pytest tests/ -q`；出现非锚定回归即回滚该 lane。
- 锚定任务默认 `off`，不存在被动切换；`--force` 仍强制 off。
- 指标只记录不对外报（n<10），按 §2.8 分层。
