# Spec-Anchored 需求规格 v1.4

> 日期：2026-11-20
> 状态：v1.3 冻结基线上的 v1.4 契约澄清。ADR-025 已于 2026-11-20 Accepted，第二刀前置已满足；实现须遵守 ADR 条款。
> 实现状态（2026-11-20 追记，不改变本文任何语义）：三刀代码均已落地有单测（模式/AC 语法/不可变快照/范围声明；合取门/证据/范围 diff/决议/写入口收口；修订链/PR 身份）。AC-017 的真实锚定任务记录仍待执行，因此对外仍只称 Spec-First。
> 适用仓库：agent_go
> 相对 v1.3：只补 ADR 身份、AC-017 产物、范围 diff 边界、快照路径一致性；不改变 v1.3 已冻结的适用范围与合取判定。
> 取代：v1.3 对 ADR 身份、AC-017、范围检测边界和快照路径契约的未定义部分
> 上位：arXiv:2602.00180；本仓 PRD「Spec-First → Spec-Anchored，不做 Spec-as-Source」
> 限定而非废除：`docs/design/spec-closed-loop-design.md` §11.1、§11.5。见 §8。

未实现前，对外只称 Spec-First。v1.0–v1.3 保留为历史基线，不得作为新的开工依据。

---

## 0. 本轮审查如何落入本文

| 审查项 | 本文处置 |
|---|---|
| 第二刀 ADR 门禁没有具体身份 | 指定 ADR-025「Spec-Anchored 交付门与证据 / 范围契约」；尚未起草/Accepted，ADR-023 明确不是此门 |
| AC-017 不是可审查 AC | 改为 `human-check` 行，并规定私有原始工件与脱敏提交摘要位置 |
| §3 范围检测基点和变更类型未定义 | 固定 `base_commit`、交付提交、路径语法、`--no-renames` 与 unknown 阻断语义 |
| 显式 merge diff 会混入目标分支前进 | 固定 `delivery_commit` 为任务侧比较终点；merge commit 只验证父提交关系，不作为范围 diff 终点 |
| 路径匹配边界可能因实现而异 | 明确每个变更路径必须命中至少一个 in-scope 且不命中任何 do-not-touch，并定义目录前缀边界 |
| `meta.spec_snapshot` 与事实层读取路径不一致 | 要求 meta 指针与按哈希构造的规范相对路径逐字相等 |
| recover 使用 merge-parent 但记录结构未定义 | 固定 `meta.delivery_evidence`、`ScopeResult` / `AnchorFacts` 字段、写入位置与父提交校验 |
| `spec_hash_verified` 既是门的前置又是通过后的输出 | 改为通过后的结果。首次交付不读它。只有已经标成成功的记录缺字段或哈希不符，才算失真 |
| 命令类证据没有写入者，验证结果没有 ID 和当时的 commit | 验证循环分配 ID、记录当时 HEAD，并追加 `ac_evidence`。门只核验 |
| 测试通过但改了范围外文件不会产生偏差 | 交付前单独做范围检测，追加带 `deviation_id` 的事件。不依赖失败路径 |
| `AnchorFacts` 字段未封闭 | §3.4 列出封闭字段 |
| `spec check` 的 commit 可由调用者随意填 | 取自被检查的交付版本，不接受自由填写 |
| 多条决议以谁为准 | 追加顺序的最后一条，不看时间戳 |

v1.1–v1.3 已锁定、本轮不重开的决定：新门只约束显式锚定任务；成功是原判定与规格门的合取；无 Spec 任务语义不变；快照按原始字节不可变保存；人工声明不等于完成证明。

---

## 1. 核心概念

| 概念 | 定义 | 不是 |
|---|---|---|
| Spec-Anchored 任务 | `meta.spec_mode == "anchored"`。交付必须同时通过原 Accepted Delivery 判定和规格门。 | 所有带 `--spec` 的任务 |
| 无 Spec 任务 | 没有该字段，或值为 `off`。走 `evaluate_accepted_delivery()`。 | 需要迁移的历史豁免 |
| 原 Accepted Delivery 判定 | `delivery.evaluate_accepted_delivery()`。子任务、验证、commit、delivery branch、PR 或显式 merge、高风险告警、head/base。 | 规格门 |
| 规格事实 | `load_anchor_facts` 读盘后的封闭结构。纯函数只消费它。 | 门自己读文件 |
| 规格门 | `spec_anchor_gate(facts)`。无 I/O，无模型。决定这次能不能成功。 | 成功之后的记账字段 |
| `spec_hash_verified` | 成功写入之后的记账。表示哪一版规格曾经和这次成功绑定。 | 门的输入条件 |
| 完成证明 | 当前哈希下、该 AC 最后一次 attempt 的有效 `passed` 记录。 | 更早一次的通过 |
| 范围偏差 | 交付前检测出的、落在 §3 之外的改动。测试通过也要产生。 | 只有子任务失败才分类的偏差 |

本期不强制所有新任务都有 Spec。

---

## 2. 能力

| ID | 能力 | 完成判据 |
|---|---|---|
| CAP-0 | 模式隔离 | 非锚定任务的交付语义与现网一致 |
| CAP-1 | 启用接口 | validate 与 run 使用同一解析。`--force` 不能锚定 |
| CAP-2 | 可执行验收契约 | 锚定任务的 AC 行不符合 §3.2 不能开跑 |
| CAP-3 | 合取交付门 | 原判定失败或规格门失败都不得成功。全部写入口收口 |
| CAP-4 | 证据由验证循环写入 | 每次命令验证有 ID 和当时的 HEAD。门不制造证据 |
| CAP-5 | 人工检查与偏差决议可持久化 | 命令写入完成证明。决议按追加顺序取值 |
| CAP-6 | 修订可复原 | 新哈希重验后才能成功。旧正文按哈希读回 |
| CAP-7 | 范围检测独立于失败 | 测试通过但越界，交付前仍有 `architecture_deviation` |

架构审查、活文档自动同步、KnowledgeStore、swe-eval 供给，不在本期。

---

## 3. 功能

### 3.1 如何开启

唯一解析函数：`resolve_spec_mode(cli_mode, front_matter_mode, force) -> "anchored" | "off"`。`spec validate` 和 `run --spec` 都调用它。

| 输入 | 规则 |
|---|---|
| 规格头 | 独立一行 `spec_mode: anchored` 或 `spec_mode: off`。没有该行视为 `off` |
| CLI | `--spec-mode anchored` 或 `--spec-mode off`。不传视为未指定 |
| 优先级 | CLI 指定时覆盖规格头。都未指定则为 `off`。只传 `--spec` 不是锚定 |
| `--force` | 结果强制为 `off` |

### 3.2 AC 行语法

```text
- [ ] AC-<digits> <说明>: `<command>`
- [ ] AC-<digits> <说明>: human-check
```

- ID 在本规格内唯一。重复或缺失是 error。
- 绑定只认冒号后的那一段。说明里出现 “human-check” 不算。
- 一条 AC 的命令不算另一条的绑定。
- 命令仍走现有白名单。只有 suite 级命令维持 warning，不代替逐 AC 绑定。

### 3.3 快照与哈希

哈希是快照文件原始字节的 sha256。不做空白规范化，不改行尾。

锚定任务开跑前：

1. 把当时的规格原文写入 `spec_snapshots/<hash>.md`。同哈希已存在则不得改写。
2. `meta.spec_hash` 等于该文件字节的哈希。
3. `meta.spec_snapshot` 必须精确等于相对任务目录的规范路径 `spec_snapshots/<meta.spec_hash>.md`。加载器先校验 `spec_hash` 是 64 位小写十六进制，再自行构造该路径；不得信任 meta 中的任意路径、绝对路径、`..` 或符号链接。两者不一致即失败。
4. 单一的 `spec_snapshot.md` 可以是当前版副本，但不是权威；`spec_revisions[].snapshot` 也必须指向其对应哈希的规范路径。
5. 写入失败、或读回字节的哈希与 `meta.spec_hash` 不一致，不得进入执行。

无 Spec 任务不执行这四步。`spec_hash_verified` 在开跑时为空。空不是错误。

### 3.4 事实、门、记账

三段分开。

```text
check_delivery_scope(meta, repo, spec_snapshot) -> ScopeResult
load_anchor_facts(task_dir, scope_result) -> AnchorFacts | error
spec_anchor_gate(facts) -> (ok, reasons)
finalize_delivery(meta, repo, facts) -> result
```

`DeliveryEvidence` 是任务目录 `meta.json` 中当前 delivery attempt 的持久化事实源：

```text
DeliveryEvidence = {
  attempt_id: str,
  route: "pending" | "pr" | "merge",
  delivery_branch: str,
  delivery_commit: str,
  pr_url: str | null,
  pr_head_sha: str | null,
  pr_base_sha: str | null,
  merge: null | {
    kind: "two_parent" | "fast_forward",
    explicit_merge_commit: str,
    target_branch: str,
    target_tip_sha: str,
    first_parent_sha: str | null,
    second_parent_sha: str | null
  },
  recorded_at: str
}
```

`route="pending"` 表示 delivery branch 已冻结、尚无 PR / merge 证明；`route="pr"` 要有 `pr_url`、head/base SHA 且 `merge=null`；`route="merge"` 要有完整 `merge` 对象。`meta.delivery_commit`、`meta.pr_head_sha`、`meta.explicit_merge_commit` 等兼容字段必须与此记录一致，冲突即无效。

`ScopeResult` 固定为 `{status, base_commit, delivery_commit, delivery_evidence_status, delivery_evidence, changed_paths}`。`status` 只允许 `pass` / `violation` / `unknown`；提交字段是本次检查实际使用的完整 SHA，`changed_paths` 是规范化仓库相对路径。

`AnchorFacts` 只含这些字段，加载器和门不得各自加假设：

```text
spec_mode: "anchored" | "off"
spec_hash: str
spec_snapshot: str
snapshot_ok: bool
ac_declarations: [{ac_id, method, command}]
ac_evidence: [§3.5 的记录]
verification_results: [{verification_result_id, command, exit_code, attempt, commit_hash}]
deviations: [{deviation_id, deviation_type, spec_rewrite_required, requires_approval}]
resolutions: [§3.6 的记录，按文件追加顺序]
scope_status: "pass" | "violation" | "unknown"
scope_changed_paths: [str]
scope_base_commit: str
scope_delivery_commit: str
delivery_evidence_status: "valid" | "invalid" | "missing"
delivery_evidence: DeliveryEvidence | null
pr_head_sha: str | null
trace_status: "complete" | "incomplete" | "no_spec_ids"
delivery_status: str
spec_hash_verified: str | null
```

`check_delivery_scope` 是范围检测的唯一 I/O 生产者；越界时追加偏差事件，无法判定时返回 `unknown`，不伪造偏差。`load_anchor_facts` 是唯一读快照、证据、决议和验证结果的地方，并把 `ScopeResult` 合并进封闭的 `AnchorFacts`。它通过 `spec_hash` 构造规范路径，要求 `meta.spec_snapshot` 与该路径逐字节路径相等，再读取快照重算哈希。不一致、路径不规范或文件缺失时仍返回事实，`snapshot_ok=false`。它不改交付状态。

`spec_anchor_gate` 无 I/O、无模型。它不读 `spec_hash_verified` 来决定能不能通过。该字段只用于失真检查，见下文。

```text
base = evaluate_accepted_delivery(meta, repo)
if facts.spec_mode != "anchored":
    return base
ok = base.accepted_delivery and spec_anchor_gate(facts).ok
```

规格门失败的条件：

1. `snapshot_ok` 为假。
2. 任一条已声明 AC，在当前哈希下没有有效的最后一次完成证明。
3. `trace_status` 为 `incomplete` 或 `no_spec_ids`。追踪矩阵不代替逐 AC 证明。
4. `scope_status` 不是 `pass`。
5. 存在仍阻断的偏差。见 §3.6 与 §3.9。

原判定失败时，规格门通过也不得成功。

`spec_hash_verified` 的规则：

- 首次交付前它为空。门不得因此失败。
- 只有 `finalize_delivery` 判定成功并写入 `accepted_delivery=true` 之后，才把它设为当前 `spec_hash`。
- 若记录已经是 `ACCEPTED_DELIVERY`，但该字段缺失或与当前 `spec_hash` 不同，记为记录失真。这不是首次通过的路径，不能靠它把自己写成成功。

### 3.5 完成证明

```text
ac_evidence[] = {
  evidence_id: str,
  ac_id: str,
  spec_hash: str,
  method: "command" | "human-check",
  command: str | null,
  result: "passed" | "failed",
  attempt: int,
  verification_result_id: str | null,
  commit_hash: str,
  actor: str | null,
  at: str | null,
  note: str | null
}
```

同一 AC、同一 `spec_hash` 下，以 `attempt` 最大的一条为准。更早的通过不能覆盖更晚的失败。

一条证据有效，当且仅当它是该 AC 的最后一次 attempt，且：

- `spec_hash` 等于当前哈希，`result` 为 `passed`。
- `method=command` 时，`verification_result_id` 指向同一次验证结果。该结果的命令等于此 AC 绑定的命令，其 `commit_hash` 等于证据的 `commit_hash`，退出码表示通过。只落在交付 commit 集合里，不够。
- `method=human-check` 时，`actor`、`at`、`note` 都非空。`commit_hash` 由命令从被检查的交付版本读取，不接受调用者自由填写。没有 `verification_result_id`。

新哈希使旧证据全部失效。

命令类证据的写入者是验证循环，不是门，也不是 `spec check`。锚定任务每次执行验证命令时，`executor.py` 必须：

- 为该条结果分配 `verification_result_id`。
- 记录执行当时的 `git rev-parse HEAD`，不是事后从交付集合里挑一个 commit。
- 若该命令是某条 AC 的绑定，追加一条 `ac_evidence`。

今天的 `_run_verification_cmd` 只记截断命令、退出码和 attempt。没有结果 ID，也没有当时的 commit。不改这里，命令类证据无法核验。

人工完成证明仍由：

```text
agent_go spec check --task <id> --ac AC-001 --note "<text>"
```

它只对当前锚定任务、且该 AC 声明为 `human-check` 时追加证据。`commit_hash` 取被检查交付版本的 HEAD，拒绝调用者传入别的哈希。不直接写成功状态。

声明了 `human-check` 但没有有效完成证明，门失败。证明有效且其余条件满足，门可以通过。两个方向都要有测试。

### 3.6 偏差决议

追加事件，不靠把 `human_decision` 改成非空：

```text
deviation_resolutions[] = {
  resolution_id: str,
  deviation_id: str,
  decision: "approve" | "modify_spec" | "reject" | "rework" | "superseded",
  evidence_ids: [str],
  spec_hash: str,
  actor: str,
  at: str,
  note: str
}
```

同一 `deviation_id` 有多条决议时，以文件追加顺序的最后一条为准。时间戳不参与排序。

| decision | 门语义 |
|---|---|
| 无决议 | 未处置。阻断类型使门失败 |
| `approve` | 仅当 `spec_rewrite_required` 为假且 `spec_hash` 等于当前哈希时解除 |
| `modify_spec` | 不解除。新哈希重验通过前，门失败 |
| `reject` | 不解除 |
| `rework` | 不解除 |
| `superseded` | 仅当 `evidence_ids` 都是当前哈希下的有效通过证据时解除。空列表不解除 |

阻断类型是 `spec_deviation`、`acceptance_gap`、范围外 `architecture_deviation`。基础设施类且 `requires_approval=false` 的事件不单独因本表失败。

```text
agent_go deviation resolve --task <id> --deviation <deviation_id> --decision <value> --note "<text>"
```

决议不自动改 Plan，不自动改规格，不写 KnowledgeStore。旧偏差事件没有 `deviation_id` 的，不回填，也不能被本命令决议。

### 3.7 成功状态的唯一写入口

任何路径都不得自行把 `accepted_delivery` 设为真或把 `status` 写成 `ACCEPTED_DELIVERY`。只能调用 `finalize_delivery`。成功写入之后才设置 `spec_hash_verified`。

| 位置 | 今天的行为 |
|---|---|
| `delivery.py` `apply_delivery_result` | 写入原判定 |
| `delivery.py` bench local / local advance，约 390–394 行 | 无 failed/blocked 即写成功 |
| `pipeline.py` 约 1121–1125 行 | 原判定通过即写成功 |
| `cli.py` `gh pr create` 成功，及 already exists | 直接写成功 |
| `cli.py` merge：GitHub 已合并，约 3270–3272 行 | 直接写成功 |
| `cli.py` 本地 merge 成功，约 3372–3374 行 | 无 failed/blocked 即写成功 |
| `recover.py` 约 292–326 行 | 保留旧成功，或因已有 PR / merge commit 升为成功 |

锚定任务的 `recover` 必须重算。不得因旧状态或 `pr_url` 升为成功。无锚定任务维持今天的恢复规则。

### 3.8 修订

人修改规格并再次以锚定模式开跑或重验时：

- 新原文写入新的 `spec_snapshots/<new_hash>.md`。旧文件保留。
- `meta.spec_hash` 改为新哈希。旧哈希追加到 `spec_revisions[]`，至少有 `hash`、`snapshot`、`superseded_by`、`at`。
- 旧 `ac_evidence` 因哈希不符而失效。
- `spec_hash_verified` 在这次成功写入后才改为新哈希。成功之前保持空或旧值，门不读它。

只知道旧哈希、读不出旧正文，CAP-6 失败。

锚定任务的 PR 正文和失败备份 `PR.md` 包含：

```text
Spec: <spec_path>
Spec-Hash: <spec_hash>
```

### 3.9 范围检测

现有 `classify_deviation` 只在子任务失败时调用，且调用点没有传入范围违反。测试通过但改了 §3 之外的文件，不会产生 `architecture_deviation`。规格门因此不会失败。

范围声明必须能确定性解析为仓库相对路径，§3 使用以下行语法：

```text
in-scope: `agent_go/spec.py`
in-scope: `tests/`
do-not-touch: `docs/adr/`
```

`in-scope` 至少一条；`do-not-touch` 可选。路径为精确文件或目录前缀（目录以 `/` 结尾），使用 `/` 分隔；不接受绝对路径、空路径、`.` 或 `..` 段，也不支持 glob。目录前缀按路径段匹配：`tests/` 匹配 `tests/a.py`，不匹配 `tests2/a.py`。**每个变更路径必须命中至少一条 `in-scope`，且不得命中任何 `do-not-touch`；`do-not-touch` 优先。**重复项可去重；路径声明互相矛盾时判为 `unknown`。L1 对锚定任务验证该语法，缺少可解析的 `in-scope` 或路径非法时不得开跑。

每次交付尝试的权威记录是 §3.4 定义的 `DeliveryEvidence`，存于任务目录 `meta.json` 的 `delivery_evidence`，与对应 delivery 字段原子写入；recover 只读该持久化记录，不从分支名重新推断父关系。`delivery_commit` 是任务侧分支在本次 attempt 的冻结 SHA；同一 attempt 内不得重算。为兼容现有消费者，`meta.delivery_commit`、`meta.pr_head_sha`、`meta.explicit_merge_commit` 可以保留为投影字段，但必须与当前记录对应字段一致；不一致即证据无效。`load_anchor_facts` 将完整 `DeliveryEvidence` 纳入封闭事实结构。

范围检查首先解析并校验交付记录和 Git 对象：

- `route="pending"`（尚未 PR / merge）时，仅当本地 delivery branch HEAD 等于冻结的 `delivery_commit` 才有效。
- `route="pr"` 时，PR head OID 必须等于 `delivery_commit`；PR base OID 和 URL 一并持久化，作为本次 PR 交付记录。
- `route="merge"` 且 `kind="two_parent"` 时，必须从 `explicit_merge_commit` 实际读取到两个 parent，验证 `first_parent_sha == target_tip_sha`、`second_parent_sha == delivery_commit`，且与记录的 parent SHA 完全一致。
- `route="merge"` 且 `kind="fast_forward"` 时，必须有 `explicit_merge_commit == delivery_commit`，并验证 `target_tip_sha` 是该提交的祖先；parent SHA 字段为 `null`。

缺少记录、投影字段不一致、Git 对象不可解析或 parent 关系无法核对时，`delivery_evidence_status="invalid"`，范围结果为 `unknown` 并阻断。`recover` 对 `route="pr"` / `"merge"` 可用持久化 SHA 与实际 PR head / merge-parent 记录重算范围，**不要求分支 ref 仍存在或仍指向该 SHA**；`route="pending"` 没有独立交付凭证，必须验证分支 HEAD。此替代只适用于范围复算；原 `evaluate_accepted_delivery` 对 delivery branch 存在性的独立条件不变。

任务级范围检测由 `check_delivery_scope` 在调用 `finalize_delivery` 前执行，比较启动时固定的 `meta.base_commit` 与冻结的 `meta.delivery_commit`：

```text
git diff --name-status -z --no-renames <meta.base_commit> <meta.delivery_commit>
```

`base_commit` 必须是在 dirty-baseline 处理完成后、创建子任务前记录的任务基线；禁止使用执行结束时的当前分支 HEAD。基线中已有的改动因此不计入本任务。任务级检测检查 DAG 中本任务的全部交付改动（包括上游子任务），不能把本任务的上游 commit 从总 diff 中扣除。任务级违规不归因到单一子任务（`subtask_id=""`）；若未来需要子任务级归因，必须另比较该 worker 启动前、上游已合并后的 `execution_base_commit` 与其结果 commit。

PR 路径的范围 diff 终点始终是 `delivery_commit`，且 `pr_head_sha` 必须等于该值；查询失败或不一致即 `scope_status=unknown`。显式 merge 的 parent 校验按上述 `delivery_evidence.merge` 契约执行。**不得比较 `base_commit` 与 `explicit_merge_commit` 的整棵树**，因为其第一 parent 链可能包含任务期间 target 分支前进的提交。若分支被删除或移动，但持久化 delivery 记录及 Git 对象可验证，范围复算仍使用冻结 SHA；若没有此证据则 fail-closed。`delivery_evidence_status!="valid"` 时 `scope_status=unknown`，锚定任务阻断。

`--no-renames` 使 rename 表示为删除旧路径和新增新路径，两边都必须符合范围；删除检查旧路径，新增/复制检查新路径，修改、类型、权限、符号链接和 gitlink 变化均按其路径检查。diff 命令失败、基线或 `delivery_commit` 不可解析、merge 父提交不符合契约时结果为 `unknown` 并阻断锚定交付，不能 fail-open。任务级越界则追加一条 `architecture_deviation`，带新的 `deviation_id`；检测发生在验证已经通过的路径上，不依赖子任务失败。

无越界则不制造事件。已有决议不能代替这次检测。手工插入的决议事件不能当作 AC-014 的通过证据。

---

## 4. 需求

| ID | 需求 | 刀 |
|---|---|---|
| REQ-001 | 只有 `resolve_spec_mode` 返回 `anchored` 的任务受新门约束 | 1 |
| REQ-002 | 无 Spec 的新任务与旧任务交付语义不变 | 1 |
| REQ-003 | CLI 覆盖规格头；都未指定或 `--force` 则不是锚定。validate 与 run 使用同一函数 | 1 |
| REQ-004 | AC 行语法按 §3.2 | 1 |
| REQ-005 | 锚定任务按原始字节写入不可变快照；meta 指针必须等于规范相对路径。写入失败、路径不符或读回不一致不得开跑 | 1 |
| REQ-006 | 最终成功 = 原判定通过且（若锚定）规格门通过 | 2 |
| REQ-007 | §3.7 的写入口全部改为 `finalize_delivery`。成功之后才写 `spec_hash_verified` | 2 |
| REQ-008 | `load_anchor_facts` 做快照字节校验并填满 §3.4 的封闭字段。门无 I/O，且不把空的 `spec_hash_verified` 当失败 | 2 |
| REQ-009 | 验证循环分配 `verification_result_id`、记录当时 HEAD，并追加命令类 `ac_evidence`。同一 AC 以当前哈希下最后一次 attempt 为准 | 2 |
| REQ-010 | `agent_go spec check` 写入人工完成证明。commit 取自被检查的交付版本 | 2 |
| REQ-011 | 偏差决议按 §3.6 追加。同一偏差以追加顺序的最后一条为准 | 2 |
| REQ-012 | 修订产生新哈希和新快照。旧快照可按哈希读回。旧证据失效 | 3 |
| REQ-013 | 锚定任务 PR 正文含规格路径与哈希 | 3 |
| REQ-014 | 第二刀前 ADR-025「Spec-Anchored 交付门与证据 / 范围契约」已 Accepted 并合并；ADR-023 不满足该前置。ADR-025 含 §8 的指标分层 | 2 的前置 |
| REQ-015 | 不强制所有新任务使用 Spec | 非本期 |
| REQ-016 | 锚定任务交付前检测 §3 范围。越界则追加带 `deviation_id` 的 `architecture_deviation`，即使验证已通过 | 2 |
| REQ-017 | 锚定 Spec 的 §3 必须有可解析的 `in-scope` 路径声明；每个变更路径至少命中一个 in-scope 且不得命中 do-not-touch；目录前缀按路径段匹配 | 1 |
| REQ-018 | 以真实锚定任务验收全链，并在指定位置留下可审查的脱敏证据报告 | 3 的完成门 |
| REQ-019 | `meta.spec_snapshot` 必须匹配按 `spec_hash` 构造的规范相对路径；不得跟随任意路径或符号链接 | 1 |
| REQ-020 | 范围检测按 §3.9 固定基线和 Git 变更类型；diff/ref 无法判定时锚定任务阻断 | 2 |
| REQ-021 | `meta.delivery_commit` 冻结任务侧交付 SHA；`meta.pr_head_sha` / merge parent 与之不符或无法核对时锚定任务阻断 | 2 |
| REQ-022 | `do-not-touch` 路径优先于 `in-scope`；目录前缀按完整路径段匹配 | 1 |
| REQ-023 | `meta.delivery_evidence` 持久化 PR / merge 路由与 parent 证明；recover 依此校验，不依赖可移动 branch ref | 2 |

§7 与本表是同一映射。实现任务不得另编 REQ 号。

---

## 5. 验收标准

- [ ] AC-001 无锚定任务不读规格门：`pytest tests/test_delivery_gate.py::test_unscoped_task_keeps_legacy_delivery`
- [ ] AC-002 只传 `--spec`、规格头和 CLI 都未指定锚定，不锚定：`pytest tests/test_spec_mode.py::test_spec_without_mode_is_not_anchored`
- [ ] AC-003 显式 `anchored` 后 validate 与 run 都判定锚定；CLI 覆盖规格头；`--force` 强制 `off`：`pytest tests/test_spec_mode.py::test_mode_resolution`
- [ ] AC-004 原判定失败时，AC 证据齐全也不得成功：`pytest tests/test_delivery_gate.py::test_spec_gate_does_not_replace_delivery`
- [ ] AC-005 两个 AC 只有一条有命令时，另一条不算已绑定：`pytest tests/test_spec_anchored_l1.py::test_binding_does_not_cross_ac`
- [ ] AC-006 重复 ID、说明中含 human-check 但行尾无绑定，均为 error：`pytest tests/test_spec_anchored_l1.py::test_ac_grammar`
- [ ] AC-007 只有声明没有完成证明则门失败；有效人工证明在其余条件满足时使门通过：`pytest tests/test_delivery_gate.py::test_human_check_proof`
- [ ] AC-008 决议按追加顺序取值。`reject`、`rework`、空证据的 `superseded`、未重验的 `modify_spec` 阻断：`pytest tests/test_delivery_gate.py::test_resolution_events`
- [ ] AC-009 快照字节与哈希不一致时事实层标失败；纯函数不读盘。首次交付时 `spec_hash_verified` 为空，门不因此失败：`pytest tests/test_anchor_facts.py::test_snapshot_and_verified_field`
- [ ] AC-010 证据指向别的验证结果，或 commit 不是该次验证记录的 commit，门失败。同一 AC 先通过后失败，以最后一次为准：`pytest tests/test_delivery_gate.py::test_evidence_must_match_verification`
- [ ] AC-011 验证循环写出带 ID 和当时 HEAD 的结果，并追加命令类证据：`pytest tests/test_verification_evidence.py::test_executor_writes_ac_evidence`
- [ ] AC-012 新哈希使旧证据失效，且旧快照仍可按哈希读回原文字节：`pytest tests/test_spec_revision.py::test_revision_keeps_old_bytes`
- [ ] AC-013 §3.7 的写入口和 recover 都不绕过合取判定。成功之后才有 `spec_hash_verified`：`pytest tests/test_delivery_gate.py::test_all_writers_use_finalize`
- [ ] AC-014 验证通过但改动落在 §3 之外时，交付前产生 `architecture_deviation`，门失败。不依赖手工决议：`pytest tests/test_scope_guard.py::test_out_of_scope_blocks_when_verify_passes`
- [ ] AC-015 PR 正文含 `Spec-Hash`：`pytest tests/test_spec_revision.py::test_pr_body_contains_spec_hash`
- [ ] AC-016 已成功记录缺少 `spec_hash_verified` 或哈希不符时，标记录失真，且不能借这次检查把自己写成成功：`pytest tests/test_delivery_gate.py::test_corrupt_verified_hash_is_not_a_pass_path`
- [ ] AC-017 真实锚定任务的规格、验证、范围检测和修订证据可复核：human-check
- [ ] AC-018 `meta.spec_snapshot` 不是规范相对路径、或指向符号链接时事实层失败：`pytest tests/test_anchor_facts.py::test_snapshot_pointer_must_be_canonical`
- [ ] AC-019 范围检测排除任务基线、按任务级整体 diff 处理上游改动、检查删除和 rename 两端，diff 不可用时阻断：`pytest tests/test_scope_guard.py::test_diff_boundary_cases`
- [ ] AC-020 锚定 Spec 缺少 `in-scope`、含非法路径或冲突时 L1 拒绝；非锚定任务保持旧行为：`pytest tests/test_spec_anchored_l1.py::test_scope_declaration_l1`
- [ ] AC-021 target 前进不污染范围 diff；分支删除/移动时仅在持久化 delivery_evidence 与 commit 对象可验证时复算，否则阻断：`pytest tests/test_scope_guard.py::test_scope_recheck_uses_persisted_delivery_sha`
- [ ] AC-022 目录前缀按完整路径段匹配，且 `do-not-touch` 命中时覆盖 `in-scope`：`pytest tests/test_scope_guard.py::test_scope_path_matching`
- [ ] AC-023 two-parent merge 与 fast-forward 的 delivery_evidence 字段、target tip 和 parent SHA 均按 §3.9 核验；缺失或不匹配时阻断：`pytest tests/test_scope_guard.py::test_merge_evidence_record`

AC-017 的人工验收规程：使用 agent_go 已能走通的真实开发任务，不用 swe-eval 的 21 例。逐项确认验证失败不为成功；验证通过但越界改动仍阻断且范围偏差由交付前检测器产生；规格修订后成功指向新哈希、旧快照仍能读回原始字节。原始工件位于 `$AGENT_GO_DIR/<task-id>/`（缺省 `~/.agent_go/<task-id>/`），至少包含 `meta.json`、`spec_snapshots/<hash>.md`、`deviation.jsonl` 和交付 commit 标识。审查摘要提交到 `docs/evidence/spec-anchored/AC-017-<task-id>.md`，只记录 task ID、相关哈希/commit、各检查结果和工件相对路径；不得提交密钥、完整运行日志或其他用户私有数据。该摘要是 AC-017 的产物，不替代原始任务工件。

---

## 6. 范围

### 要改

- `agent_go/spec.py`：`resolve_spec_mode`、AC 语法。
- 新增快照写入与 `load_anchor_facts`。权威文件是 `spec_snapshots/<hash>.md`；新增 `check_delivery_scope` 范围检查。
- `agent_go/executor.py`：验证结果 ID、当时 HEAD、命令类 `ac_evidence`。这是 REQ-009 的写入者。
- 交付前范围检测。不放进现有的失败分类调用点里充当唯一生产者；按 §3.9 的固定基线和路径契约实现。
- `agent_go/delivery.py`：`finalize_delivery`；交付分支汇总时冻结 `meta.delivery_commit`。保留 `evaluate_accepted_delivery` 的现有条件。
- `agent_go/pipeline.py`、`cli.py`、`recover.py`：成功写入口改走收口函数；PR / merge 写入并由 recover 读取 `meta.delivery_evidence`。
- `cli.py`：`spec check`、`deviation resolve`；PR 创建 / 复用时读取并记录实际 `pr_head_sha`。
- 偏差事件增加稳定 `deviation_id`。不回填旧事件。
- 测试文件见 §5。
- `ADR-025` 已 Accepted（2026-11-20），第二刀可实现；ADR-023 是 effects / observe / stage 决策，不构成本门禁。落地后更新 `docs/design/module-catalog.md` 与 `docs/spec.md`。

### 不动

- 无 Spec 任务的判定、恢复和状态名。
- `evaluate_accepted_delivery` 的现有条件。
- 偏差类型枚举。
- 架构审查默认值。
- swe-eval。
- 历史 `meta.json`。不回填 `spec_mode`。

---

## 7. 开发拆分

第一刀不依赖交付状态变更语义，可以独立拆分。第二刀只有在 `ADR-025` Accepted 并合并、且本文 REQ-007、REQ-008、REQ-009、REQ-014、REQ-016、REQ-020、REQ-021、REQ-023 仍是开工契约时才能实现。不得把 ADR-023 误认为此门禁，也不得按 v1.2 的门语义提前写交付门。

| 刀 | 需求 | 单测 | 前置 |
|---|---|---|---|
| 1 解析、语法、不可变快照、范围声明 | REQ-001、002、003、004、005、015、017、019、022 | AC-002、003、005、006、009 的开跑前半段、018、020、022 | 无 |
| 2 合取门、证据写入、范围检测、决议 | REQ-006、007、008、009、010、011、014、016、020、021、023 | AC-001、004、007、008、009 的门半段、010、011、013、014、016、019、021、023 | `ADR-025` Accepted 并合并 |
| 3 修订链与 PR 身份及真实任务验收 | REQ-012、013、018 | AC-012、015、017 | 第二刀 AC 全绿 |

每刀单独一份 `docs/tasks/task-spec-anchored-slice-N.md`，§1 只引用本表 REQ。不要合成一次 `agent_go run`。

---

## 8. 治理

第二刀改变锚定任务上 `ACCEPTED_DELIVERY` 的含义，并增加元数据字段。明确的前置决策是 **ADR-025「Spec-Anchored 交付门与证据 / 范围契约」**：已接受（`docs/design/adr/ADR-025-spec-anchored-delivery-gate.md`，状态 Accepted，2026-11-20）。ADR-023 是 effects / observe / stage 的另一项 Implemented 决策，不能满足本门禁。ADR-025 未合并不得改写入口。该 ADR 至少写明：

1. 限定 `spec-closed-loop-design.md` §11.1。后段不硬阻断继续适用于非锚定任务。锚定任务的规格门是硬阻断，且只作为原判定的追加条件。
2. 限定 §11.5。`spec_mode` 缺省即不进入新门。本期不把 Spec 变成所有新任务的强制入口。
3. 列出 §3.7 的全部成功状态写入者，以及验证循环和范围检测这两个证据/偏差生产者。
4. 列出字段：`spec_mode`、`spec_hash`、`spec_hash_verified`、`spec_snapshot`、`spec_revisions`、`delivery_commit`、`pr_head_sha`、`delivery_evidence`。其 merge 结构逐字段登记 `kind`、`explicit_merge_commit`、`target_branch`、`target_tip_sha`、`first_parent_sha`、`second_parent_sha`；PR 结构登记 `pr_url`、`pr_head_sha`、`pr_base_sha`。另列 `ac_evidence`、`deviation_resolutions`、`verification_result_id` 和偏差 `deviation_id`。写明 `spec_hash_verified` 是成功后的记账，不是门的前置；范围 diff 比较 `base_commit → delivery_commit`，不比较 merge result tree；recover 用持久化 delivery_evidence 与 Git 对象验证交付提交。
5. 指标：`accepted_delivery` 从本变更起按 `spec_mode` 分层报告。另报锚定任务成功率。不得把变更前后的混合率当成同一口径比较。

---

## 9. 风险

- 把门的失败条件写成「`spec_hash_verified` 必须已等于当前哈希」，首次交付会死锁。REQ-008 禁止这样做。
- 只改门、不改 `executor.py`，命令类 AC 永远没有可引用的验证身份。单测若手工塞证据，会掩盖这一点。AC-011 必须从验证循环的输出断言。
- 范围检测若仍挂在子任务失败分支，AC-014 的真实步骤会落空。REQ-016 禁止只靠失败路径。
- 收口漏一处，PR、merge 或 recover 仍会写成成功。AC-013 必须覆盖表内每一处。
- 修订时覆盖单一 `spec_snapshot.md` 而不留按哈希寻址的文件，旧规格不可复原。REQ-012 禁止这样做。
- 把锚定与非锚定的成功数加在一起报北极星，会把更严的门说成能力变化。§8 第 5 项禁止这样做。

---

## 10. 参考

- `docs/design/spec-closed-loop-design.md` §11.1、§11.5。
- `agent_go/delivery.py` `evaluate_accepted_delivery`、约 390–394 行。
- `agent_go/pipeline.py` 约 1121–1125 行。
- `agent_go/cli.py` 约 1368–1375、3128–3155、3270–3272、3372–3374 行。
- `agent_go/recover.py` 约 292–326 行。
- `agent_go/executor.py` `_run_verification_cmd` 约 558 行；验证循环约 2045 行；`classify_deviation` 仅在失败时调用，约 3526 行。
- `agent_go/deviation.py`：现有 `human_decision` 四值。决议改由追加事件表达。
- `agent_go/governance.py`：追踪不完整只打标，且不证明逐 AC 通过。
