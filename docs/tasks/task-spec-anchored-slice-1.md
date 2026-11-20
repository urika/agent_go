# Task Spec: Spec-Anchored 第一刀（解析 / 语法 / 不可变快照 / 范围声明）

> 需求基线：[Spec-Anchored 需求规格 v1.4](../design/spec-anchored-requirements-20261119.md) §7
> 本文件只覆盖第一刀。第二刀（合取交付门 / 证据写入 / 范围 diff）受 ADR-025 门禁，
> 第三刀（修订链 / PR 身份 / 真实任务验收）须第二刀 AC 全绿。二者不得并入本次任务。

## 1. 目标（做什么）

REQ-001 只有 `resolve_spec_mode` 返回 `anchored` 的任务受新门约束。
REQ-002 无 Spec 的新任务与旧任务交付语义不变。
REQ-003 CLI 覆盖规格头；都未指定或 `--force` 则不是锚定；validate 与 run 使用同一函数。
REQ-004 AC 行语法按需求 §3.2。
REQ-005 锚定任务按原始字节写入不可变快照；meta 指针必须等于规范相对路径；写入失败、路径不符或读回不一致不得开跑。
REQ-015 不强制所有新任务使用 Spec。
REQ-017 锚定 Spec 的 §3 必须有可解析的 `in-scope` 路径声明；L1 对路径语法 fail-closed。
REQ-019 `meta.spec_snapshot` 必须匹配按 `spec_hash` 构造的规范相对路径；不得跟随任意路径或符号链接。
REQ-022 `do-not-touch` 路径优先于 `in-scope`；目录前缀按完整路径段匹配。

## 2. 动机（为什么）

Spec-Anchored 的交付门必须以确定性输入为前提：模式判定漂移会让同一份规格被两种解释；
不可执行或不可绑定的 AC 会让逐 AC 证明无米下锅；范围声明不可解析则交付前越界检测失效。
第一刀只固化这些输入契约，不改变任何成功状态写入路径，因此可独立于 ADR-025 落地。

## 3. 范围（动哪里，不动哪里）

in-scope: `agent_go/spec.py`
in-scope: `agent_go/cli.py`
in-scope: `tests/test_spec_mode.py`  # 新建
in-scope: `tests/test_spec_anchored_l1.py`  # 新建
in-scope: `tests/test_anchor_facts.py`  # 新建
in-scope: `tests/test_scope_guard.py`  # 新建
in-scope: `docs/spec.md`

明确不动：

- `agent_go/delivery.py`、`agent_go/pipeline.py`、`agent_go/executor.py`、`agent_go/recover.py` 的成功写入口。
- 偏差类型枚举与 `agent_go/deviation.py` 的 `human_decision` 语义。
- 非锚定任务的判定、恢复与状态名。

## 4. 约束

- 默认 `off`：无 `spec_mode` 行、未传 `--spec-mode`、或传 `--force` 时，行为与历史版本逐字一致。
- 快照哈希必须是文件原始字节的 sha256，不做空白规范化、不改行尾。
- 所有新判定必须确定性、零 LLM，且不产生 I/O 之外的副作用。
- 不新增运行时依赖（stdlib only）。

## 5. 验收标准（怎么算做完）

- [ ] AC-002 只传 `--spec`、规格头和 CLI 都未指定锚定，不锚定：`pytest tests/test_spec_mode.py::test_spec_without_mode_is_not_anchored`
- [ ] AC-003 显式 `anchored` 后 validate 与 run 都判定锚定；CLI 覆盖规格头；`--force` 强制 `off`：`pytest tests/test_spec_mode.py::test_mode_resolution`
- [ ] AC-005 两个 AC 只有一条有命令时，另一条不算已绑定：`pytest tests/test_spec_anchored_l1.py::test_binding_does_not_cross_ac`
- [ ] AC-006 重复 ID、说明中含 human-check 但行尾无绑定，均为 error：`pytest tests/test_spec_anchored_l1.py::test_ac_grammar`
- [ ] AC-009（开跑前半段）快照字节与哈希一致；字节被改写时事实层标失败：`pytest tests/test_anchor_facts.py::test_snapshot_and_verified_field`
- [ ] AC-018 `meta.spec_snapshot` 不是规范相对路径、或指向符号链接时事实层失败：`pytest tests/test_anchor_facts.py::test_snapshot_pointer_must_be_canonical`
- [ ] AC-020 锚定 Spec 缺少 `in-scope`、含非法路径时 L1 拒绝；非锚定任务保持旧行为：`pytest tests/test_spec_anchored_l1.py::test_scope_declaration_l1`
- [ ] AC-022 目录前缀按完整路径段匹配，且 `do-not-touch` 命中时覆盖 `in-scope`：`pytest tests/test_scope_guard.py::test_scope_path_matching`

## 6. 参考资料

- [需求规格 v1.4](../design/spec-anchored-requirements-20261119.md) §3.1–§3.3、§3.9、§5、§7。
- [Roadmap §7.18](../roadmap.md)（切片、ADR-025 前置、分层度量）。
- [spec-closed-loop-design.md](../design/spec-closed-loop-design.md) §11.1、§11.5。

## 7. 已知风险

- 若把「未指定」误判为 anchored，会把更严的门静默施加到存量任务；AC-002 钉住默认 off。
- 若快照只写单一 `spec_snapshot.md`，修订后旧正文不可复原；REQ-019/AC-018 钉住按哈希寻址。
- 若绑定解析接受「说明里出现 human-check」，人工验收可被文案伪造；AC-006 钉住行尾绑定。
