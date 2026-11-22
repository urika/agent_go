# L5 验收报告：ADR-026 需求入口能力（AC-RI-001~036）

> 日期：2026-11-20
> 范围：ADR-026 全部 5 个 lane（L1 卡片契约 / L2 集成证明 / L3 编排器 / L4a spec_gate / L4b CLI-Web 接线）
> 依据：[需求入口能力规格](../../design/requirement-intake-requirements-20261120.md) §5、
> [L4 接线设计](../../design/l4-orchestrate-wiring-design.md) §7
> 结论：**36/36 AC 可执行且通过**；全量 4270 测试绿；真实看板端到端 dry-run 通过。

---

## 1. 扫描方法与结果

对两份文档中的每条 AC 提取 `pytest <nodeid>`，逐条做两步验证：

1. **文件存在**：nodeid 的路径部分必须存在；
2. **测试可收集**：`pytest <nodeid> --collect-only` 成功且非「no tests ran」。

首轮扫描结果：**36 条 AC，21 条缺口**。最终结果：**36 条 AC，0 缺口**。

### 1.1 首轮缺口的真实构成（重要）

21 条缺口不是同一种问题，分为三类：

| 类别 | 条数 | 说明 |
|---|---|---|
| **功能完全未实现** | 8 | AC-RI-001~008（G1 整块）。`requirement_decompose.py` 里没有 `validate_spec_l1`、没有事实注入、没有有界修复、没有 `spec_status` |
| 测试名与实现不符 | 12 | 测试**存在**但名字/文件不同（如 `test_delivery_ready_is_not_enough` vs 实际的 `test_delivery_ready_with_accepted_flag_is_not_enough`） |
| 文档指向不存在的文件 | 1 | `tests/test_cli_kanban_decompose.py` 从未创建（实际测试在 `test_requirement_decompose_g1.py`） |

**第一类是真实的能力缺口**，不是文档笔误。这正是 L5「完整扫描」的价值：如果只跑全量
pytest（当时 4250 全绿），这个缺口完全不会暴露——因为对应测试根本不存在。

---

## 2. G1 缺口补齐（AC-RI-001~008）

### 2.1 补实现

`agent_go/requirement_decompose.py` 按 ADR-026 §3.1 重写：

| 能力 | 实现 | 对应 AC |
|---|---|---|
| 生成时事实注入 | `_repo_context` / `_related_files` / `_facts_block`：文件清单、测试布局、L1 门槛原文、canonical 章节标题 | 001 |
| 注入不含答案 | 只给路径清单，不读文件内容；prompt 显式禁引他任务 Spec 与现成解法 | 002 |
| 生成后 L1 闭环 | `_validate` 对每份 Spec 跑 `validate_spec_l1` | 003 |
| 有界修复一次 | `_generate_and_validate` 的 `while errors and repairs < 1` | 004 |
| 修复禁删减 | `_repair_prompt` 显式禁止删/缩短 §5、收窄 §3、移除 AC；`spec_repair_history` 记 `changed_sections` | 005 |
| 四级 spec_status | `_spec_status`：pass / warn / fail / generated_failed | 006 |
| 仅 pass/warn 建卡 | `decompose_requirement` 主循环：fail 进 `needs_human` 不建卡 | 007 |
| CLI 非 0 退出 | `cmd_kanban_decompose`：有 `needs_human` → `exit(EX_ERROR)` | 008 |

### 2.2 补测试

新建 `tests/test_requirement_decompose_g1.py`（13 例），逐条覆盖 001~008。

### 2.3 三个既有测试按新语义修正

G1 落地改变了行为，三个旧测试的假设随之失效——这是**预期的语义变更**，不是回归：

| 测试 | 旧假设 | 新语义 |
|---|---|---|
| `test_decompose_auto_create`（单测） | 薄 Spec 也建卡 | 薄 Spec 判 fail，不建卡 → 测试改用合规 Spec |
| `test_decompose_with_auto_create`（Web） | 同上 | 同上；另加一条「薄 Spec 进 needs_human」 |
| `test_cli_decompose_writes_specs` | 薄 Spec 输出正常 | 同上 |

---

## 3. 实现过程中修掉的两个 bug

### 3.1 中文关键词召不回英文路径

`_related_files` 用单元标题（中文，如「订单导出」）对仓库路径（英文，如 `agent_go/export.py`）
做子串匹配，永不命中，导致注入块里**没有文件清单**——恰好破坏了 AC-RI-001 的目的。

修复：召回为空时回退全量清单前 N 条（仍只是路径，无内容），保证模型始终有路径依据。

### 3.2 测试自身的选择器写错

AC-RI-001 测试用 `"功能单元" in prompt` 定位 spec prompt，但 units prompt 里也有该词，
取到了错误的调用。改为 `"仓库事实" in prompt` 后暴露了 3.1 的真实 bug。

这个链条值得记录：**测试写得太松会把实现 bug 掩盖成「测试通过」**。

---

## 4. AC 测试名对齐

12 条「测试名不符」逐条对齐到真实 nodeid（不改实现，只改文档指向）：

| AC | 原指向 | 实际测试 |
|---|---|---|
| 009 | `test_dispatch_revalidates_dirty_spec`（不存在） | 新建该测试 |
| 012 | `test_satisfied_uses_ancestry_not_flags` | 新建该测试 |
| 018 | `test_serial_baseline_per_repo` | 新建该测试 |
| 019 | `test_orchestrate_result_shape` | 新建该测试 |
| 020 | `test_batch_passes_spec_and_keeps_semantics` | 新建该测试 |
| 021 | `test_delivery_ready_is_not_enough` | `test_delivery_ready_with_accepted_flag_is_not_enough` |
| 030~032 | `tests/test_web_kanban.py::...` | `tests/test_web_kanban_orchestrate.py::...` |
| 033 | `tests/test_web_rbac.py::test_orchestrate_action_mapping` | `test_orchestrate_rbac_action_is_run` |
| 034 | `test_as_dict_includes_spec_path` | `test_batch_item_as_dict_includes_spec_path` |
| 035 | `test_batch_and_dispatch_agree_on_bad_spec` | `test_run_batch_skips_spec_failing_l1` |
| 036 | `test_target_mismatch_rejects` | `test_target_mismatch_rejected` |

---

## 5. 真实任务验证

### 5.1 真实看板 dry-run

```console
$ agent_go kanban orchestrate --json
{"dry_run": true, "mode": "A", "waves": [], ...,
 "rejected": {"reason": "empty_selection"}}
```

`implementation` 列当前无卡 → `empty_selection` 拒绝（正确：空选不启动任何东西）。

### 5.2 真实端到端（带依赖的两张卡）

在真实看板上临时建两张有依赖关系的卡，跑编排 dry-run：

```console
cards: card-vjavbiv9sz60  card-6exhe0tez1yo
exit: 0
waves: [['card-vjavbiv9sz60'], ['card-6exhe0tez1yo']]
waiting: [('card-6exhe0t', 'upstream_not_run')]
```

三条关键行为均正确：

1. **波次分层**：基础卡在第 1 波，下游卡在第 2 波（拓扑正确）；
2. **依赖不满足**：下游报 `upstream_not_run`（上游从未跑过 → 不可能已集成）；
3. **fail-closed**：下游不启动，退出码仍为 0（dry-run 不算失败）。

验证后两张探针卡**归档**（不删除，保留追溯链）。

### 5.3 未做的部分（明确声明）

**未跑真实 LLM 驱动的完整拆解 → 执行 → merge 链路**，原因：

- 真实链路需要配置 LLM 凭据与目标仓库的写权限，属越权操作；
- 本轮已验证的是**编排判定正确性**（波次、依赖满足、fail-closed），这部分的
  正确性与 LLM 无关；
- 模式 B 的自动 merge 会改动真实 target 分支，**需要人工授权后才能验证**。

建议：在专用测试仓库上跑一次完整链路（1 个单元 → Spec → 执行 → merge → 下游开跑），
作为 L5 的收尾证据。**在此之前，对外不宣称「产品级需求输入已可用」。**

---

## 6. 验收结论

| 项 | 结果 |
|---|---|
| AC-RI-001~036 可执行且通过 | ✅ 36/36 |
| 全量回归 | ✅ 4270 passed |
| `ruff check agent_go/` | ✅ 零新增 |
| 真实看板 dry-run | ✅ 拒绝语义正确 |
| 真实端到端（波次 + 依赖判定） | ✅ 通过 |
| 真实 LLM 全链路 + 模式 B merge | ⏳ 待专用仓库授权验证 |

**对外口径**：模块级能力（单任务 Spec、依赖编排判定、CLI/Web 接线）已验证可用；
产品级「需求直接进去、多任务自动按序交付」仍缺一次真实全链路验收，不得宣称已完成。
