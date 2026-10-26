# ADR-017 责任注册表（ENT-2：agent spawn 同步登记）

> 状态：**Accepted**（2026-10-27；2026-10-26 Proposed，owner 会话内授权评审签署；随签修订三处见下）
> **实现状态与签署修订（2026-10-27）**：P0 切片已落地（`33416db`）——`responsibility_registry.py`（四元组构造/events 落盘读回/validate_chain 责任链终点校验）+ executor `run_subtask` spawn 点同步登记（`agent_spawn` 事件）+ `agent_go registry <task>` 查询。与原决策的三处分阶段偏离，随本 ADR 接受：①**决策 2 的 fail-closed 分阶段启用**——P0 为 fail-open+结果显式标 `registry_missing`（观察面先行，避免登记写异常阻断全部任务）；fail-closed（登记缺失不启动 spawn）在 ENT-1 部署形态（部门级）启用前切换，切换本身记 decision_log。②**字段取值 P0 简化**——`domain` 取 task_id（非 repo 路径）、`permission_ref` 取 backend+难度轴摘要（非 spec/路由规则引用全形式）；字段语义均为字符串身份，细化不返工。③**决策 5 覆盖面分批**——P0 只覆盖 worker spawn 点；planner/verify 重试/mcp 消费路径的登记随后续批次补齐。
> 依据：`docs/architecture.md` §三元同址检验——Worker 行"commit 可追，spawn 无登记 → 缺 ENT-2"；
> §演进落位"ENT-2（责任注册表 → events 流）"；红线 ①"问责面永不做成 agent"
> 相关：[ADR-016 身份与多用户](ADR-016-identity-multiuser.md)（身份供给方）、[ADR-010 轨迹分层](ADR-010-trajectory-layering.md)（events 流）、[ADR-004 recover 不收养孤儿改动](ADR-004-recover-no-orphan-commit.md)（同步写入时机的崩溃论证）

## 背景

架构审计给出的事实：每个 worker 子任务**commit 可追**（git worktree + namespaced branch/tag），
但 **spawn 无登记**——`run_subtask` 起一个 claude 进程时，没有任何一条记录回答
"**谁**、在**哪个域**、凭**什么权限**、失控时**找谁**"。
三个人类例外点（plan 确认 / merge 终审 / 失败审查）之外的整条 agent 执行链是**无登记运行**的：
问题发生后只能从 worktree 反推"发生了什么"，推不出"是谁放进来的、权限边界是什么、
该升级给谁"。

与 [ADR-016](ADR-016-identity-multiuser.md) 的关系按架构文档"两缺同源"处理：
身份层与责任注册表是**同一缺失的两面，作为设计动作成对交付**（"供给与登记同步"）。

## 决策

1. **事件 schema：`registry` 字段（挂在 events 流事件上，不建新存储）**：
   ```json
   {
     "event": "agent_spawn",
     "ts": "2026-10-26T08:00:00Z",
     "task_id": "t-xxx", "sub_id": "s-2",
     "registry": {
       "initiator": "cli",
       "domain": "repo:/Users/u/proj",
       "permission_ref": "spec:admitted|model:routing-rule|verify:allowlist",
       "escalation_path": "web:admin|config.owner"
     }
   }
   ```
   - `initiator`：发起身份。**先记系统身份**（`cli` / `web:admin`，与 `decision_log.confirmer`
     现行取值同源）；ADR-016 落地后细化为 `<role>:<identity>`——**后补不返工**，
     字段语义是"字符串身份"，升级只改取值粒度。
   - `domain`：作用域（仓库路径 / 工作区），回答"这个 agent 在哪里干活"。
   - `permission_ref`：权限依据的**引用**而非授权本体（spec 准入 / 路由规则 / 验证命令白名单），
     保持单一事实源，登记层不复述权限内容。
   - `escalation_path`：责任链升级终点，必须是**人类例外点**（见决策 4）。
2. **写入时机 = spawn 同步，不可异步补录**：`registry` 事件在 `run_subtask` 派发路径上
   **先于 claude 进程启动**落盘。理由是崩溃窗口论证（对齐 ADR-004 的诚实边界）：
   SIGKILL / 断电后 `recover` 只分类 worktree 状态、不重建执行叙事——异步补录意味着
   "进程死了登记没写"，而**恰恰是最失控的时刻最需要登记**。同步写失败（磁盘满等）→
   spawn 不启动（fail-closed）：无登记的 agent 不允许运行，这是登记制度而不是记账习惯。
3. **落 events 流**：复用 `events` / `trajectory_signals`（ADR-010 三层关联），
   registry 是事件上的一个字段组而非独立 jsonl——避免第二套存储，trajectory 层天然获得
   "每段 agent 轨迹的责任头"。
4. **责任链终点 = 人类例外点；纯 agent 闭环审批链 = 契约违规**：
   `escalation_path` 的终点必须落在三个例外点之一（plan 确认 / merge 终审 / 失败审查）或
   具名人类（ADR-016 身份）。任何实现若形成"agent 审批 agent、失败无人接"的闭环，
   视为对红线 ① 的**契约违规**（评审检查项，不是风格建议）。
5. **覆盖面**：`run_subtask`（worker）、planner 调用（generate_plan）、verify 自动重试 spawn、
   以及 mcp 消费路径发起的外部调用。每个 spawn 点一处同步登记；**默认开**（与红线 ④ 的例外说明：
   registry 是问责底座而非增强功能，关闭它等于关闭问责平面自身——
   但实现仍按 S10 模式落新模块、可禁用，禁用必须在 config 显式声明并记入 decision_log）。

## 后果

- **正面**：任何 agent 进程存在即有四元组（谁/哪/凭什么/失控找谁）；trajectory 回放（ADR-010）
  从"行为序列"升级为"带责任头的序列"；HI 归属（ADR-016 落地后）能定位到发起人而非仅角色。
- **代价**：spawn 路径多一次同步写（local jsonl append，量级可忽略但属新增延迟点）；
  fail-closed 意味着磁盘异常会阻止任务启动（这是特性不是缺陷，但要有告警面）；
  `permission_ref` 引用的外部规则若漂移（如白名单改动），历史登记指向的可能是旧版规则——
  以登记时的规则版本号为准（后续演进项，不阻塞本 ADR）。
- **非目标**：不做授权引擎（registry 只登记引用）；不做实时拦截（登记不是防火墙）；
  不做跨实例汇总（单实例单账本）。

## 引用

- 现状依据：`agent_go/executor.py` + `agent_go/subtask.py`（spawn 路径）、`agent_go/pipeline.py`（波次派发）、
  `agent_go/decision_log.py`（confirmer 系统身份取值同源）
- 存储层：`events` / `trajectory_signals`（ADR-010）；`~/.agent_go/`（`docs/architecture.md` §数据持久化）
- 关联：[ADR-016](ADR-016-identity-multiuser.md)、[ADR-002 完成边界](ADR-002-completion-boundaries.md)、
  `docs/architecture.md` §演进落位（红线 ①④）
