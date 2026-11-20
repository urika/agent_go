# ADR-023 制度三件套：持久副作用队列 / 观察放权 / 阶段派生（P0–P2）

> 状态：**Implemented**（2026-11-01）
> 依据：对 `deepseek-ai/dsh-superagent-prototype`（2026-10-31，MIT）的调研结论——
> 其可迁移价值不在代码（TypeScript/DSH bundle），而在三个制度：授权版本化、
> 副作用持久化、可派生的人机阶段。本 ADR 只落其中与 agent_go 现有骨架直接对齐的三项。
> 相关：`agent_go/effects.py`、`agent_go/stage.py`、`agent_go/triggers.py`、
> `agent_go/notify.py`、`agent_go/status.py`、`agent_go/web_data.py`、
> [ADR-020 长跑硬化 Durable State](ADR-020-long-run-durable-state.md)（**职责边界**：
> ADR-020 管编排状态/波次/attempt 断点；本 ADR 只管**外部副作用**的恰好一次）、
> [ADR-010 轨迹分层](ADR-010-trajectory-layering.md)（events.jsonl 是日志，不是队列）、
> [ADR-007 Accepted Delivery](ADR-007-accepted-delivery.md)（交付判据不变）。

## 背景

调研 dsh-superagent 后确认 agent_go 已有常驻骨架（`triggers.py` 事件源、
`events.py` 编排事件日志、`batch_runner.py` 看板队列、`notify.py` 多通道），
但与"无人值守长程"相比缺三件制度：

1. **外部副作用没有持久化**：通知/push/PR 是内联调用；`resume`/`recover` 只重建
   任务状态，不保证外部动作在 SIGKILL 后"不丢、不重"。`events.jsonl` 是 append-only
   日志（无 due/attempts/generation），不能当队列。
2. **触发器只有"全开"**：`triggers.py` 命中即建卡派发（`automation=manual` 仍需人确认
   计划，但卡片本身已落库）；没有"先影子记录、人工审阅后再放权"的档位。
3. **没有可派生的人机阶段**：`needs_human_review` 是事后合规标记；"在等人/在等评审/
   可重试的失败"只能靠读状态码与散落字段推断，CLI/web 无法给出稳定标签。

## 决策

### 1. P0：持久副作用队列（`agent_go/effects.py`，默认关）

- **存储**：`~/.agent_go/effects.sqlite3`（stdlib `sqlite3`，WAL + busy_timeout）。
  表 `effect(id, kind, key, payload, seq, generation, attempts, due, last_error, created, dead)`，
  `UNIQUE(kind, key)`。
- **语义**：`enqueue` 幂等 upsert——同 `(kind,key)` 只更新 payload、`generation+1`、
  `due=now`、清 `dead`，**保留 seq**（队列位置不变）；执行成功才 `DELETE`；
  失败按 `base × 2^(n-1)` 退避（封顶 `max_backoff`），用尽 `max_attempts` 置 `dead`
  保留记录。`ordered=True` 的 kind 严格按 seq，失败即阻塞该 kind 后续行（其他 kind 不受影响）。
- **接线（本次范围）**：`notify.notify_event` 在 `effects.enabled=true` 时先入队再 drain，
  入队失败自动退回内联；`cmd_run` / `cmd_resume` 启动时 `effects.recover()` 补投；
  `agent_go effects list|drain|dead`（`commands/effects.py`，注册器模式，未改 cli 核心分发）。
- **默认关**：`effects.enabled=false` 时零 IO、零行为变化。push/PR 等其余副作用留待后续接线
  （同一队列，新增 kind 即可）。

### 2. P1：触发器观察放权（`triggers.py`，`accept_mode`）

- 规则新增 `accept_mode: auto | observe | off`，**默认 `auto`**（保持既有行为）。
  - `auto`：建卡并派发（现状）；
  - `observe`：评估后只写决策日志 `~/.agent_go/triggers_decisions.jsonl`
    （`outcome=would_accept` + 拟建卡片参数），**不建卡**；
  - `off`：跳过该规则（不评估、不记日志、不推进状态）。
- **去重状态照常推进**：observe 记录即视为"已处理"，切到 auto 后**不补做历史事件**
  （与 dsh-superagent 的 accept mode 语义一致；避免切档瞬间卡片风暴）。
- **非法取值 fail-safe 落 observe** + warning（只记录、不动作），不静默升到 auto。
- `auto` 模式同时写 `outcome=accepted` 决策日志（审计面）；单条写失败 fail-open。

### 3. P2：阶段派生 + 结构化 attention（`agent_go/stage.py`）

- **阶段是从已存事实派生的纯函数**，不新增 `meta.json` 状态字段（避免与
  meta/results/verify_state 形成第二份事实）。首匹配表：
  `ended(ACCEPTED_DELIVERY/CANCELLED) → person/delivery(meta.delivery_failed) →
  person/answer(活动 attention) → person/review(DELIVERY_READY) → person/blocked(BLOCKED) →
  person/failed(VERIFICATION_FAILED/DELIVERY_FAILED) → idle(PAUSED) → working`。
- **attention 契约**（`meta.json` 可选键，只增不改）：
  `{question, source, trigger, raised_at, cleared_at|null, cleared_reason}`；
  有 question 且未 clear ⇒ `person/answer`。`clear_attention` 只打时间戳不删记录。
- **暴露面**：`status.task_stage(meta)`、`agent_go show` 的「🧭 阶段」行、
  web 任务列表 `stage` + `needs_attention` 字段。**本次不自动 raise**：调用点
  （如验证重试耗尽、goal 合规度不足）留待后续接入，先冻结数据契约与派生规则。

## 后果

- **正面**：外部通知具备崩溃后可续跑的语义；触发器可以"先观察后放权"，给企业/新仓上线
  一个安全档位；CLI/web 能稳定回答"这件活在等谁"。
- **代价**：`effects` 每次投递多一次 SQLite 读写（默认关时为零）；`triggers` 每次运行
  多一行决策日志（自动档也写，用于审计；体量按事件数线性增长，暂不做轮转）。
- **非目标**：不改 `pipeline` 的 DAG/完成边界（ADR-002/007）；不引入 dsh-superagent
  的 Ticket/Mandate 全模型（授权版本化需单独立项）；不把 `effects` 变成通用任务状态机
  （那是 ADR-020 的边界）。
- **回滚**：`effects.enabled=false` 即回到内联路径；`accept_mode` 缺省即 auto；
  `stage.py` 纯函数可整体不调用。三者均无数据迁移。

## 测试

- `tests/test_effects.py`（14 例）：幂等 upsert/seq/generation、退避与 dead、ordered 阻塞、
  无处理器 dead、notify 开/关两态、入队失败回退内联、recover、config.example 漂移。
- `tests/test_triggers.py`（+5 例）：observe 不建卡+写决策+状态推进、切 auto 不补历史、
  off 跳过、非法档位落 observe、auto 记 accepted。
- `tests/test_stage.py`（19 例）：阶段表逐行、legacy completed、优先级（ended >
  delivery > attention > review）、attention 生命周期与幂等。
- 回归：notify/config/status/cli/web/triggers 相关 507 例全绿；ruff 零新增；
  mypy 错误数 26（与 HEAD 基线一致，零新增）。
