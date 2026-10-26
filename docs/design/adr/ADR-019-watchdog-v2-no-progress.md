# ADR-019 Watchdog v2 无进展加固（verify_state 契约 v3：streak / tool_history）

> 状态：**Implemented**（2026-10-27）
> 依据：U3「无进展加固」最小有效切片（PRD F-VERIFY-4/5 语义的正交通道）
> 相关：`agent_go/watchdog_v2.py`、`agent_go/executor.py`（`_verify_changes` 验证循环）、`docs/design/config-schema.md` §verification

## 背景

验证循环已有三类无进展信号，全部在「终止 / 换通道」侧发力：

- 打地鼠检测（`_defect_fingerprint` 相似度 < 阈值 → 提前终止）；
- 回退/振荡检测（`_diff_stat_hash` 重现 ≥ `revert_threshold` → 终止）；
- 失败模式重复（高相似度 → 局部重规划，受控一次）。

缺口场景：**允许继续重试，但 agent 每轮修法不变**——diff 无变化、同一命令反复
失败，重试预算被等价修法烧完。对此既不该终止（可能只是慢），也不该放任
（确定性浪费）。

## 决策

1. **只注入负反馈 + 打标，不动状态机**：不杀进程、不阻断、不消耗额外重试预算、
   不改 verify/retry 状态机；语义评估兜底逻辑不动。与既有通道正交。
2. **轮级 no-progress streak**：连续 `verification.no_progress_streak` 轮（默认 3）
   `diff_stat_hash` 不变**且** `failure_pattern` 相同 → `no_progress_confirmed=true`。
   diff 或失败面任一变化即重置。仅在子任务有 `base_commit`（hash 可得）时激活——
   默认开但零信号零动作。
3. **dup≥3 合成负反馈**：confirmed 时由纯函数
   `watchdog_v2.build_no_progress_feedback` 生成结构化文本（连续 N 轮说明 +
   上一轮 failure_pattern + 「不要重复相同修法，改用不同策略或缩小改动范围」指示），
   经 `_build_repair_prompt(no_progress_feedback=...)` 注入下一轮修复 prompt。
4. **工具历史 pin**：`verify_state.json` 新增 `tool_history`（每轮验证命令 hash
   列表）；同一命令 hash 累积出现 ≥3 次 → 负反馈点名「命令 X 已重复 3 次未改变
   结果」。存 hash 不存明文，命令名从内存映射 / `verification_results` 尽力重建。
5. **verify_state 契约 v3（字段只增不改）**：`schema_version` 2→3；新增
   `streak` / `tool_history`，仅在有数据时写入。旧格式（无新键）经
   `watchdog_v2.restore_watchdog_state` 加载返回中性默认值，绝不抛异常
   （fail-open，resume 兼容）。既有读取方（KnowledgeStore 等）全部 `.get`
   访问，不受影响。
6. **纯函数层**：全部逻辑在 `agent_go/watchdog_v2.py`（stdlib only、零状态零
   副作用）；`executor.py` 只加调用点（初始化 / resume 恢复 / 轮内更新+持久化 /
   prompt 注入），不改动任何既有判定分支的顺序与条件。

## 后果

- **正面**：等价修法空转从「静默烧预算」变为「确定性检测 + 显式策略切换指令」；
  打标进 verify_state 供事后归因（与 deviation/Problem 记录互补）。
- **代价**：每个失败轮多一次 `verify_state.json` 写入与一次 `git diff --stat`
  （后者与回退检测复用同一次计算的值，无额外调用）。
- **非目标**：不自动升级模型、不触发 replan（那是 C3 通道的职责）、不把
  no_progress_confirmed 计入 kill_reason / 状态机。

## 引用

- 实现：`agent_go/watchdog_v2.py`（`update_no_progress_streak` /
  `record_tool_round` / `detect_repeated_tools` / `build_no_progress_feedback` /
  `restore_watchdog_state`）；接线 `agent_go/executor.py`
- 配置：`verification.no_progress_streak`（默认 3）
- 测试：`tests/test_watchdog_v2.py`
