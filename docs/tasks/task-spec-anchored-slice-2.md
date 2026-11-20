# Task Spec: Spec-Anchored 第二刀（合取门 / 证据写入 / 范围检测 / 决议）

> 需求基线：[Spec-Anchored 需求规格 v1.4](../design/spec-anchored-requirements-20261119.md) §7
> 契约基线：[ADR-025](../design/adr/ADR-025-spec-anchored-delivery-gate.md)（**当前 Proposed**）
> **门禁**：本文件只是开工计划。ADR-025 未 Accepted 并合并前，**不得实现本文件的任何代码**。
> 第二刀不包含修订链、PR 身份与真实任务验收（第三刀）。

## 1. 目标（做什么）

REQ-006 最终成功 = 原判定通过且（若锚定）规格门通过。
REQ-007 §3.7 的写入口全部改为 `finalize_delivery`；成功之后才写 `spec_hash_verified`。
REQ-008 `load_anchor_facts` 做快照字节校验并填满封闭字段；门无 I/O，且不把空的 `spec_hash_verified` 当失败。
REQ-009 验证循环分配 `verification_result_id`、记录当时 HEAD，并追加命令类 `ac_evidence`。
REQ-010 `agent_go spec check` 写入人工完成证明；commit 取自被检查的交付版本。
REQ-011 偏差决议按 §3.6 追加；同一偏差以追加顺序的最后一条为准。
REQ-014 第二刀前 ADR-025 已 Accepted 并合并；ADR-023 不满足该前置。
REQ-016 锚定任务交付前检测 §3 范围；越界追加带 `deviation_id` 的 `architecture_deviation`。
REQ-020 范围检测按 §3.9 固定基线与 Git 变更类型；diff/ref 无法判定时阻断。
REQ-021 `meta.delivery_evidence` 持久化 PR / merge 路由与 parent 证明；recover 依此校验。
REQ-023 `delivery_evidence` 的 two-parent / fast-forward 字段与 target tip / parent SHA 必须核验。

## 2. 动机（为什么）

第一刀只固化了输入契约（模式、AC 语法、快照、范围声明），交付仍是原判定。缺第二刀时，
「规格已声明」与「交付已证明」之间没有连接：命令类证据没有写入者、范围越界不产生偏差、
成功状态仍可由 7 处写入口各自写入。第二刀把这条链闭合，且不改变非锚定任务语义。

## 3. 范围（动哪里，不动哪里）

in-scope: `agent_go/spec.py`
in-scope: `agent_go/delivery.py`
in-scope: `agent_go/executor.py`
in-scope: `agent_go/pipeline.py`
in-scope: `agent_go/cli.py`
in-scope: `agent_go/recover.py`
in-scope: `tests/test_delivery_gate.py`  # 新建
in-scope: `tests/test_verification_evidence.py`  # 新建
in-scope: `tests/test_anchor_facts.py`  # 新建
in-scope: `tests/test_scope_guard.py`  # 新建
in-scope: `docs/design/module-catalog.md`
in-scope: `docs/spec.md`

明确不动：

- `agent_go/deviation.py` 的 `human_decision` 语义与偏差类型枚举。
- `agent_go/governance.py` 的追踪判定实现（只复用 `assess_traceability`）。
- `agent_go/spec_test.py` 的冻结管线（只消费其 `acceptance` 结果，见 ADR §2.10）。
- 非锚定任务的判定、恢复和状态名。

## 4. 约束

- `evaluate_accepted_delivery` 的现有条件一条不减；规格门只追加。
- 门必须是纯函数：无 I/O、无模型、不读 `spec_hash_verified` 决定通过。
- 任何无法判定（快照缺失、diff 失败、SHA 不可解析）→ `unknown` 并阻断，不得 fail-open。
- `ac_evidence` 与 `delivery_evidence` 的字段、存储位置、合并顺序严格按 ADR §2.6/§2.9。
- 非锚定任务的 meta 与状态逐字不变（除新增可选字段）。

## 5. 验收标准（怎么算做完）

- [ ] AC-001 无锚定任务不读规格门：`pytest tests/test_delivery_gate.py::test_unscoped_task_keeps_legacy_delivery`
- [ ] AC-004 原判定失败时，AC 证据齐全也不得成功：`pytest tests/test_delivery_gate.py::test_spec_gate_does_not_replace_delivery`
- [ ] AC-007 只有声明没有完成证明则门失败；有效人工证明在其余条件满足时使门通过：`pytest tests/test_delivery_gate.py::test_human_check_proof`
- [ ] AC-008 决议按追加顺序取值；`reject`/`rework`/空证据 `superseded`/未重验 `modify_spec` 阻断：`pytest tests/test_delivery_gate.py::test_resolution_events`
- [ ] AC-009（门半段）首次交付 `spec_hash_verified` 为空不失败；记录失真不是通过路径：`pytest tests/test_delivery_gate.py::test_corrupt_verified_hash_is_not_a_pass_path`
- [ ] AC-010 证据必须匹配同一次验证结果与 commit，否则门失败：`pytest tests/test_delivery_gate.py::test_evidence_must_match_verification`
- [ ] AC-011 验证循环写出带 ID 和当时 HEAD 的结果并追加证据：`pytest tests/test_verification_evidence.py::test_executor_writes_ac_evidence`
- [ ] AC-013 §3.7 全部写入口与 recover 都走 `finalize_delivery`：`pytest tests/test_delivery_gate.py::test_all_writers_use_finalize`
- [ ] AC-014 验证通过但越界时交付前产生偏差且门失败：`pytest tests/test_scope_guard.py::test_out_of_scope_blocks_when_verify_passes`
- [ ] AC-016 缺失或不符的 `spec_hash_verified` 标失真且不能写成功：`pytest tests/test_delivery_gate.py::test_missing_verified_hash_is_recorded_as_corrupt`
- [ ] AC-019 范围检测排除基线、按任务级 diff、检查删除与 rename 两端、diff 失败阻断：`pytest tests/test_scope_guard.py::test_diff_boundary_cases`
- [ ] AC-021 target 前进不污染；分支删除时仅凭持久化记录复算：`pytest tests/test_scope_guard.py::test_scope_recheck_uses_persisted_delivery_sha`
- [ ] AC-023 two-parent / fast-forward 的 `delivery_evidence` 与 parent SHA 核验：`pytest tests/test_scope_guard.py::test_merge_evidence_record`

## 6. 参考资料

- [ADR-025](../design/adr/ADR-025-spec-anchored-delivery-gate.md) §2.2–§2.12、§6。
- [需求规格 v1.4](../design/spec-anchored-requirements-20261119.md) §3.4–§3.9、§5、§7。
- 现有实现：`delivery.evaluate_accepted_delivery`、`pipeline` 收尾、`executor._run_verification_cmd`、`governance.assess_traceability`、`rbac.resolve_identity`。

## 7. 已知风险

- 只改门不改 executor：命令类 AC 永远没有可引用的验证身份；单测手工塞证据会掩盖这一点。
- 收口漏一处：PR / merge / recover 仍会写成成功；AC-013 必须逐处覆盖。
- 范围检测挂在失败分支：验证通过但越界不产生事件；REQ-016 禁止。
- 用时间戳排序决议：并发追加时结果不确定；只认文件追加顺序。
- 把 `unknown` 当失败重试：会放大人工介入；按 ADR §2.11 的退避与恢复路径处理。
