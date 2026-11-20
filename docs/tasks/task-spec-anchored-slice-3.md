# Task Spec: Spec-Anchored 第三刀（修订链 / PR 身份 / 真实任务验收）

> 需求基线：[Spec-Anchored 需求规格 v1.4](../design/spec-anchored-requirements-20261119.md) §7
> 契约基线：[ADR-025](../design/adr/ADR-025-spec-anchored-delivery-gate.md)
> **门禁**：前置于第二刀全部 AC 通过。第二刀未开工前，本文件仅为计划。

## 1. 目标（做什么）

REQ-012 修订产生新哈希和新快照；旧快照可按哈希读回；旧证据失效。
REQ-013 锚定任务 PR 正文与失败备份 `PR.md` 含规格路径与哈希。
REQ-018 以真实锚定任务验收全链，并在 `docs/evidence/spec-anchored/` 留下脱敏证据报告。

## 2. 动机（为什么）

规格会改。若修订只覆盖单一副本，旧正文不可复原，也无法解释「当时为什么通过」；
若 PR 不带规格身份，审查者无法把变更与规格版本对应。真实任务验收则回答「门在真实
交付上是否可用」，这是从 implemented 走向 accepted 的必要证据。

## 3. 范围（动哪里，不动哪里）

in-scope: `agent_go/spec.py`
in-scope: `agent_go/cli.py`
in-scope: `agent_go/delivery.py`
in-scope: `tests/test_spec_revision.py`  # 新建
in-scope: `docs/evidence/spec-anchored/`  # 新建
in-scope: `docs/design/module-catalog.md`
in-scope: `docs/spec.md`

明确不动：

- 第二刀的门语义与写入口收口。
- 非锚定任务的快照行为：仍写单一的当前版副本，不按哈希寻址。
- 历史任务元数据：不回填 `spec_revisions`。

## 4. 约束

- 快照按原始字节与哈希寻址；同哈希不得改写，旧文件永久保留。
- `spec_revisions[]` 至少含 `hash`、`snapshot`、`superseded_by`、`at`。
- 新哈希使旧 `ac_evidence` 全部失效；`spec_hash_verified` 在成功写入后才更新。
- PR 正文只加 `Spec:` 与 `Spec-Hash:` 两行，不改变现有 head/base 语义。
- AC-017 的原始工件留在用户任务目录，提交摘要必须脱敏（无密钥、无完整日志）。

## 5. 验收标准（怎么算做完）

- [ ] AC-012 新哈希使旧证据失效，旧快照仍可按哈希读回原文字节：`pytest tests/test_spec_revision.py::test_revision_keeps_old_bytes`
- [ ] AC-015 PR 正文含 `Spec-Hash`：`pytest tests/test_spec_revision.py::test_pr_body_contains_spec_hash`
- [ ] AC-017 真实锚定任务的规格、验证、范围检测和修订证据可复核：human-check

AC-017 规程：使用 agent_go 已能走通的真实开发任务（不用 swe-eval 的 21 例）。逐项确认：
验证失败不为成功；验证通过但越界仍阻断且偏差由交付前检测器产生；修订后成功指向新哈希、
旧快照仍能读回原始字节。原始工件位于 `$AGENT_GO_DIR/<task-id>/`；脱敏摘要提交到
`docs/evidence/spec-anchored/AC-017-<task-id>.md`。

## 6. 参考资料

- [ADR-025](../design/adr/ADR-025-spec-anchored-delivery-gate.md) §2.7、§2.8。
- [需求规格 v1.4](../design/spec-anchored-requirements-20261119.md) §3.8、§5。
- 第一刀快照实现：`spec.write_spec_snapshot` / `spec.load_spec_snapshot`。

## 7. 已知风险

- 覆盖单一 `spec_snapshot.md` 而不留按哈希寻址的文件，旧规格不可复原。
- 修订后忘记清空 `spec_hash_verified` 或旧证据，会让旧结论继续「成立」。
- 真实任务验收若只跑一次且不记录工件，无法复核；AC-017 要求留档。
