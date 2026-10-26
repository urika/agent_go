# ADR-020 长跑硬化 Durable State（U2：波次/attempt 级断点 + recover 长窗口扩展）

> 状态：**Proposed**（2026-10-27 起草；owner 签署后转 Accepted——roadmap §7.16 阶段十五 U2）
> **签署修订区（留白，随 owner 评审签署填写）**：签署日期 ／ 实现状态锚点（P0/P1 落地 commit）／ 随签修订
> （对齐 [ADR-017](ADR-017-responsibility-registry.md) 随签修订体例：分阶段偏离、字段取值简化、覆盖面分批
> 等如有，在此逐条登记）——
> 依据：roadmap §7.16 U2「长跑硬化：durable state + checkpoint/resume；`recover` 语义扩展到长任务窗口」；
> [L2 需求草稿 §8 U2](../l2-bounded-unattended-requirements-20261015.md)（无人值守窗口=小时到天级）
> 相关：[ADR-002 三层完成边界](ADR-002-completion-boundaries.md)（commit 唯一完成边界——对账只引用 git 事实）、
> [ADR-004 recover 不收养孤儿改动](ADR-004-recover-no-orphan-commit.md)（恢复语义的诚实底座）、
> [ADR-010 轨迹分层](ADR-010-trajectory-layering.md)（events.jsonl / fork_retry 原语边界）、
> [ADR-012 Spec-to-Test](ADR-012-spec-to-test-pipeline.md)（U4 冻结 oracle 的跨窗口一致性）、
> [ADR-017 责任注册表](ADR-017-responsibility-registry.md)（签署修订① fail-open/fail-closed 哲学对齐）、
> [ADR-018 Jev 决策门](ADR-018-jev-decision-gate.md)（U5 影子数据面协同）、
> [ADR-019 Watchdog v2](ADR-019-watchdog-v2-no-progress.md)（verify_state 契约 v3：streak/tool_history）

## 上下文

L2 无人值守窗口是**小时到天级**（L2 需求 §2/§4）：一次 run 跨越睡眠周期、机器重启、供应商限流后的等待。
现状的 durable 面是为「分钟级任务 + 偶发 SIGKILL」设计的；本 ADR 诚实盘点它离「跨天窗口崩溃后无损失续跑」差多少。

### 已有的 durable 面（盘点，[实测] 代码事实）

1. **子任务完成态（已达）**：`pipeline._record_subtask_result` 每个 subtask 完成立即**原子写** meta.json
   （write tmp + rename，P0 Layer 4）+ 独立 `result.json` 双写——任意崩溃时点，已完成子任务状态不丢。
2. **verify_state.json 契约 v3（ADR-019）**：attempt 计数 / verification_history / verification_results /
   `streak` / `tool_history`；每轮验证命令执行后与语义评估后各落盘一次；resume 时 executor Phase 4
   恢复（含 `watchdog_v2.restore_watchdog_state` 旧格式中性默认，fail-open）。
3. **checkpoint.py（P4-2）**：Claude 启动**前**对 worktree 按 files_hint 做文件内容快照到
   `checkpoints/<sub_id>/files/`（sha256 前缀清单）。**注意：它是回滚基线，不是编排状态**——
   不记录波次/attempt 进度，粒度=子任务级文件副本；写失败仅 warning（fail-open）。
4. **events.jsonl（ADR-010 阶段 2）**：append-only、seq 单调、per-path 锁、fail-open；
   读取方坏行跳过——崩溃撕裂尾行不损坏后续追加。
5. **heartbeat**：30s 周期 touch `{task_dir}/heartbeat`；`_cleanup_stale_tasks` 以 heartbeat mtime
   （回退 meta mtime）>1h 判 `stale_aborted`，保留 results 供 recover。
6. **metering.jsonl**：append-only，成本数据天然跨崩溃 durable；L3 熔断额度按 metering 重聚合可重建。
7. **recover（ADR-004）**：只按 worktree/commit/verify 分类重建 meta（completed / failed / no_changes /
   committed_unverified / reset_failed…），永不 commit orphan；与 run/resume 共用 flock task lock
   （进程死亡自动释放）。

### 崩溃窗口丢什么（缺口清单，诚实）

- **波次中间态无 durable 游标，边界事件不入 durable 流**：wave 是运行时按 completed_ids 拓扑分层
  即时计算的（无持久 wave cursor）；wave_start/wave_complete 走 `console.emit`（UI/JSON 模式通道），
  **不落 events.jsonl**。恢复时"哪些波已完成"只能从 meta.results 推导——推导本身健全，缺的是
  **对账面**：崩溃时点 meta.json / result.json / verify_state / worktree 分支四者可能不一致
  （meta 原子写成功前被 kill），recover 现在不做多方对账。
- **attempt 进行中的 worker 现场不可恢复**：claude -p 无会话 resume 原语（ADR-010 已明示 dsh 同理不做；
  opencode 臂有 fork_retry `--session` 续跑，默认关）。kill -9 于修复轮中段，该轮 LLM 现场丢弃——
  恢复语义=attempt 计数续接、当前轮重跑。
- **纯内存跨轮态丢失**：打地鼠指纹列表（`_semantic_fail_fingerprints`）、degrade 安全阀连败计数
  （`config["_degrade_fail_streak"]`，S12-P1 G4）——崩溃即丢，resume 从头累计（watchdog streak
  已入 v3，是例外不是常态）。
- **环境状态残留**：gc.auto 只在正常/中断退出路径恢复，SIGKILL 后 repo 的 gc.auto 残留禁用值；
  孤儿 worktree 归属只靠 `{task_id}/{sub_id}` 目录命名约定，无 in-flight 语义区分。
- **长窗口判活有"死活"无"进度"**：heartbeat 只 touch 空文件——能区分"在跑 vs 已死"（1h 阈值），
  不能定位崩溃时点在哪个波次/attempt；跨天窗口的 recover/人工排障缺最后已知进度。
- **持久化写失败全部静默**：verify_state/events/metering 写失败只记 debug/warning——fail-open
  对的方向，但 resume 端无法区分"状态完整"与"状态写失败降级"。

### resume 粒度现状

子任务级重跑（completed_ids 之外的 failed/blocked 乐观重跑、级联按本次结果重估）＋ verify attempt
级续接（retry_count/history/streak 从 verify_state 恢复；当前 attempt 的部分 shell 结果按设计丢弃重跑）。
**结论：现状不是没有断点，而是断点边界没有被声明、对账与实测没有被钉死**——U2 的主要工作是把
混合粒度的边界讲清楚、补齐缺口、用 kill -9 注入实测验证，而不是新造一套状态机。

## 决策

1. **波次边界 durable：真源声明 + resume/recover 对账（P0）**。不新建 wave cursor 存储：
   波次恢复的唯一真源 = meta.json `results`（per-subtask 原子写已保证波内完成项不丢）；波次拓扑
   在 resume 时由 completed_ids 用**同一纯函数重算**。P0 增量两件：
   - **对账**：resume/recover 入口做 meta.results ↔ result.json ↔ worktree 分支/tag 三方对账，
     不一致以「最保守可证」为准（有 commit+tag → 完成边界成立（ADR-002）；meta 有 result 但
     无 commit → 降级未完成重跑），对账结论落 events.jsonl（新增 `resume_reconcile` 事件）；
   - **波次边界入 durable 流**：wave_start/wave_complete 词汇补进 events.jsonl（ADR-010 词汇表
     只增不改），使事件链可回答"崩溃时点在第几波"。
2. **attempt 级断点：确认已达面 + 内存态入契约 v4（P1）**。verify_state v3 的 resume 恢复路径
   **完整**（executor Phase 4 + watchdog restore，含 streak/tool_history）——本 ADR 确认其为
   attempt 级断点的既有底座。P1 增量 = 把仍在内存的跨 attempt 态纳入 **verify_state v4
   （字段只增不改，沿用 v2→v3 体例）**：打地鼠指纹列表、degrade 连败计数。**诚实边界**：
   不承诺 LLM 会话级续跑（claude -p 无原语）——attempt 级续跑的上限 = 验证/修复 attempt 级
   （计数、历史、streak、指纹续接），当前轮 worker 现场按 ADR-004 丢弃重跑；fork_retry
   （默认关）是 backend 特性加速项，不是 U2 的依赖项。
3. **长窗口心跳与孤儿清理（recover 语义扩展）**：
   - **心跳升级为带进度摘要的原子写**：30s 周期不变，内容从空 touch 改为小 JSON
     （wave_idx / completed 数 / 当前 sub_id，tmp+rename）——崩溃后可定位最后已知时点；
     判活语义不变（mtime + 1h stale 阈值维持）。
   - **recover 扩展三项**：① gc.auto 残留回收（检测任务目录存在且 repo gc.auto 处于本管线
     禁用值时恢复原值，幂等，环境一致性）；② in-flight worktree 归属判定——对 heartbeat 冻结
     且 meta 无 result 的 worktree 标 `interrupted_in_flight`（区别于 no_changes：曾有 claude
     进程但无 commit），处置仍按 ADR-004 reset；③ 锁/token——task lock 为 flock，进程死亡自动
     释放，**不做租约化**；web token 过期只影响 web 控制面、不影响 CLI resume（resume 无 token
     依赖），跨天认证刷新归 web 层，不在本 ADR。
4. **快照写失败 fail-open + 显式标注（对齐 ADR-017 签署修订①的哲学）**。恢复增强面的持久化
   失败**不阻断执行**——与 ADR-017 registry 的 fail-closed 是刻意对比：问责底座无登记不运行；
   恢复增强无快照降级为新起，损失的是恢复粒度不是安全性。增量 = **显式标注**：verify_state /
   events 写失败时，在下一成功写入的事件上带 `state_persistence_degraded: true`（或独立
   `durable_state_degraded` 事件）；resume 消费端读到标注按**降级语义**处理（streak 等取中性
   默认重启，不误信不完整状态），不报错不阻断。
5. **与 U3/U4/U5 的协同点**：
   - **U3（ADR-019）**：streak/tool_history 恢复已完整；P1 的 v4 与 watchdog 字段同文件演进，
     schema_version 单调递增、旧读方 `.get` 兼容体例延续。
   - **U4（ADR-012）**：冻结验收测试 manifest 是 sha256 冻结件，resume 后 verify 每轮重放前经
     `restore_for_verify` 恢复**同一冻结版**——oracle 跨窗口无漂移，双验证一致性由冻结机制天然
     保证；U2 的职责只是把它纳入门禁实测（kill 后 resume 的 acceptance 重放 hash 不变）。
   - **U5（ADR-018）**：jev_gate.jsonl 按任务目录 append（task_id 维度），影子对照分析**按
     task_id 聚合而非进程生命周期**——跨窗口 resume 不破坏对照链；协同约束 = U5 数据面维持
     meta.json 契约外的附件语义，U2 对账不得把 jev_gate.jsonl 计入恢复真源。

## 门禁（L2 放行门前置：durable resume 实测验证）

- **注入矩阵（kill -9 / 只读磁盘）**：①波次边界后（wave N 完成、N+1 未启动）；②波次中段
  （并行子任务运行中）；③修复 attempt 进行中（verify 失败→修复 prompt 已注入）；
  ④持久化写失败模拟（注入 OSError）。
- **P0（波次级，全过才进 P1）**：①②注入后 `resume` 不丢任何已完成波次——completed_ids 对账
  100%（meta / result.json / worktree 三方一致）；events.jsonl 可读行 seq 单调无跳变；
  metering 成本无重复计入；gc.auto 已回收；波次事件链可定位崩溃时点。
- **P1（attempt 级）**：③注入后 resume 续接 attempt 计数与 streak（不重置回 1）、指纹跨窗口
  保留（v4 后）；④注入后执行不中断、结果带 degraded 标注、resume 降级语义正确（中性默认，
  不崩溃不误信）。
- **测试形态**：集成测试注入（mock subprocess / 文件系统 OSError）为主；至少一次真实任务手工
  kill 演练记录（演练脚本入 `tools/`）。诚实声明：真实 kill -9 时序在 CI 不可稳定复现，
  不承诺 CI 化。

## 非目标

- 不做跨实例分布式状态/共享存储（单实例单账本，ADR-017 同款边界）。
- 不做实时热备/双写副本（恢复语义=断点续跑，不是零 RPO）。
- 不做 LLM 会话级续跑承诺（受 backend 原语限制；fork_retry 是可选加速项）。
- 不改 commit=完成边界与 ADR-004 的 orphan 处置（recover 永不 commit orphan）。
- 不做锁租约化/分布式锁（flock 已随进程死亡释放）。

## 后果

- **正面**：跨天窗口的崩溃损失从「整任务语义模糊、人工排障无从下手」收敛为「至多重跑当前
  attempt」；恢复时点可定位（心跳摘要）；状态降级显式可审计；波次事件入 durable 流后
  trajectory 回放（ADR-010）获得编排级波次骨架。
- **代价**：每波/每 attempt 一次对账与心跳 JSON 写（本地小文件，量级可忽略）；verify_state v4
  契约扩展需同步 KnowledgeStore 等既有读取方测试；recover 增 gc.auto/归属判定两处 git 读写。
- **风险**：对账保守降级可能把「meta 已写、commit 已有」的边缘态误判重跑——宁重跑勿假完成，
  与 L2 false-success ≤2% 门同向，可接受；波次事件入 events.jsonl 增加事件量（每波 2 条，
  线性于波次数，可忽略）。

## 引用

- 现状代码：`agent_go/pipeline.py`（`_record_subtask_result` per-subtask 原子写 / wave 拓扑分层 /
  heartbeat）、`agent_go/executor.py`（`_persist_verify_state` v3 / Phase 4 恢复 / P4-2 checkpoint
  快照点）、`agent_go/checkpoint.py`（文件快照=回滚基线，非编排状态）、`agent_go/recover.py`
  （分类语义）、`agent_go/events.py`（append-only seq / 坏行跳过）、`agent_go/cli.py`
  （`cmd_resume` / `_cleanup_stale_tasks`）、`agent_go/watchdog_v2.py`（restore 中性默认）
- ADR：002 / 004 / 010 / 012 / 017 / 018 / 019（见头部相关链接）
- 需求：[L2 需求草稿](../l2-bounded-unattended-requirements-20261015.md) §8 U2；roadmap §7.16 阶段十五
