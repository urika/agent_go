# agent_go 架构设计

> 一人维护，写下来是为了 6 个月后做决策时不重新考古
>
> **文档分层**：本文是 As-Built 技术架构；功能流程见 [design/functional-architecture.md](design/functional-architecture.md)，交付边界见 [design/delivery-design.md](design/delivery-design.md)，验证见 [design/verification-design.md](design/verification-design.md)，模块目录见 [design/module-catalog.md](design/module-catalog.md)，系统 ADR 见 [design/adr/](design/adr/)。

> **当前基线（2026-08-08，功能边界 2026-11-20 另见功能架构）**：产品成功以 Accepted Delivery 为边界；commit、verification、delivery 三层状态分离；Bench 按 suite 和 source batch 治理。本文中的历史 S 编号仅用于代码演进追溯，不代表当前 roadmap 阶段。记忆、资产供给、规则和 jev 的功能权限见 [design/functional-architecture.md](design/functional-architecture.md)；那些目标态组件尚未进入下面的 As-Built 数据流。

## 一句话

**agent_go 是 Claude Code 的编排层**：LLM 生成执行计划 → 拆解为子任务 → 在隔离 git worktree 中并发执行 → 验证 → commit → PR。

## 核心数据流

```
cmd_run(repo, task)
  ├── analyze_project()          → 项目文件列表
  ├── get_git_info()             → remote, branch, commit
  ├── generate_plan()            → LLM 返回结构化 JSON (plan)
  │     ├── 缓存: SHA256(task+repo) → 24h TTL
  │     ├── 路由: router.enabled 时按 planner 角色走 primary/fallback (降级留痕)
  │     ├── 计量: 每次 API 调用写 metering.jsonl (role/tokens/cost/latency)
  │     └── 降级: 外部API → 本地模型 → DECOMPOSE_RULES匹配 → 单任务兜底
  ├── confirm_plan()             → Y/S/D/E/R/N (--yes 跳过)
  ├── plan_to_subtasks()         → plan.steps → subtasks + 角色-Skill匹配 + difficulty 透传
  ├── estimate_task_duration()   → M4 时间预估 (历史中位数 × 拓扑波次)
  ├── _run_pipeline()
  │     ├── 禁用 gc.auto         → 并发 worktree 安全
  │     ├── 拓扑波次调度          → ThreadPoolExecutor, --parallel N
  │     │     └── 上游 failed/blocked → 下游标 blocked 并跳过 (block_on_failure 可关)
  │     ├── run_subtask()        → 每个子任务:
  │     │     ├── git worktree add -b agent_go/{task_id}/{sub_id}
  │     │     ├── git merge 上游 tag → 产物传递
  │     │     ├── 写 TASK.md (路径已重写到 worktree; --goal 时注入 /goal 循环指令)
  │     │     ├── Stop Hook 注入 (--goal-hook: .claude/settings.json + verify-goal.sh)
  │     │     ├── S4 模型路由: difficulty → worker_models → claude --model
  │     │     ├── claude -p (无头) 或 greywall -- claude (交互)
  │     │     ├── 验证循环: 失败 → 修复(注入 stdout/stderr+diff --stat) → 再验证,
  │     │     │   max_retries 可配(默认3), retry_timeout 硬超时, 达上限标 failed 并阻断下游
  │     │     ├── 可选 LLM 语义评估 (evaluator.enabled, shell 过后才触发)
  │     │     ├── git commit + tag ({task_id}/{sub_id})
  │     │     └── worker 计量: stream-json result → metering.jsonl (含 difficulty/真实模型)
  │     ├── 远程推送 (--remote)
  │     ├── 清理 worktree/tag + 恢复 gc.auto (failed/blocked 的 worktree 保留待审, agent_go inspect 查看)
  │     ├── 完成通知 (notify_event: desktop/webhook/command 三通道, 事件订阅)
  │     └── 最终报告 + meta.json
  └── cmd_pr()                    → PR 描述 + 质量仪表 (通过率/验证率/合并就绪指示)
```

## 任务状态流转

数据流（上图）回答"调用谁"，状态流转（下图）回答"任务在哪种状态间怎么走、在哪里被判生死"。分两层：任务级（`meta.status`）与子任务级（`results[].status`）。

### 任务级（`meta.status`）

```mermaid
stateDiagram-v2
    [*] --> EXECUTING: cmd_run
    EXECUTING --> DELIVERY_READY: 全部子任务成功
    EXECUTING --> VERIFICATION_FAILED: 能力失败
    EXECUTING --> BLOCKED: 约束阻断
    EXECUTING --> PAUSED: SIGINT/SIGTERM（无 failed）
    PAUSED --> EXECUTING: resume
    DELIVERY_READY --> ACCEPTED_DELIVERY: 交付通过
    DELIVERY_READY --> DELIVERY_FAILED: 交付失败
    EXECUTING --> CANCELLED: MCP cancel
```

> `recover` 按子任务 worktree 状态重判：commit+验证通过→completed、commit+验证失败→failed、无 commit+有改动→reset（resume 重跑）、无 commit+无改动→no_changes。**recover 永不替你 commit 孤儿改动**——commit 是唯一完成边界。

**M0 canonical 状态映射**（`agent_go/status.py`，v2 精简，8 状态）：

| 状态 | 类别 | 语义 |
|------|------|------|
| `EXECUTING` | 运行 | pipeline 运行中 / recover 发现需 resume 的工作 / resume 入口 |
| `PAUSED` | 暂停 | 信号中断（SIGINT/SIGTERM），可 resume |
| `DELIVERY_READY` | 半终态 | 全部子任务完成，交付待执行 |
| `ACCEPTED_DELIVERY` | 终态 | 交付门通过 |
| `VERIFICATION_FAILED` | 终态 | 能力失败（有 failed 子任务）|
| `BLOCKED` | 终态 | 约束阻断（plan 质量 / cost / metering / 依赖环，无能力失败）|
| `DELIVERY_FAILED` | 终态 | 交付门失败 |
| `CANCELLED` | 终态 | 用户取消 |

> v2 精简（2026-08-08）：从 14 状态精简至 8 状态。移除从未写入的 DRAFT/SPEC_REVIEW/ARCHITECTURE_REVIEW/VERIFYING。PLAN_REVIEW 合并入 BLOCKED，COMMITTED_UNVERIFIED 降级为子任务级标注。
> 状态是"为什么停"（原因），`failure_class` 是"根因是什么"（归因）——M0 会计以 failure_class 为准。

### 子任务级（`results[].status`）

```mermaid
stateDiagram-v2
    [*] --> Pending
    Pending --> Blocked: 上游 failed/blocked 或 L3 任务预算熔断 或 用户跳过
    Pending --> Running: worktree + merge 上游 / claude -p 启动(难度路由)
    Running --> Verifying: claude 产出完成 / 跑验证命令(4 阶段白名单)
    Verifying --> Fixing: 验证失败 retry 未满 / 注入 stdout+stderr+diff
    Fixing --> Verifying: 修复重跑 / retry_timeout 按难度缩放(hard×2.5)
    Verifying --> Completed: 验证通过 / git commit + tag(完成边界)
    Verifying --> Failed: retry 用尽 或 L2 子任务预算熔断
    Running --> NoChanges: claude 无改动
    Running --> Killed: timeout / IDLE 600s 静默 / goal 看门狗 / SIGKILL
    Killed --> Completed: cleanup_race (S12-P0) 全子任务已验证 计通过
    Killed --> Interrupted: 中途被杀 / 写 interrupted checkpoint
    Interrupted --> Pending: resume 重跑该子任务
    Completed --> [*]
    Failed --> [*]: worktree 保留 (inspect)
    Blocked --> [*]: worktree 保留 (inspect)
    NoChanges --> [*]
```

> **`Killed` 的去向由 `kill_reason` 决定**（S12-P0 落地，`bench.py:_collect_result`）：
> - `cleanup_race`（超时但全子任务完成已验证）→ **计 Completed**（v3 65 条假失败的修正）
> - `stuck_or_hardtimeout`（真卡死/重试墙钟到点）→ Failed（能力不足）
> - `over_budget_l2/l3`（预算到限）→ 单列，**不计能力失败分母**
> - `infra`（cost=0 / API 故障）→ 单列，不计能力失败
>
> 这把"进程被杀"与"任务失败"解耦——是 commit 边界之外、决定通过率可信度的第二道边界。详见 [design/timeout-kill-strategy-2026-08-06.md](design/timeout-kill-strategy-2026-08-06.md)。

## 关键设计决策

### Worktree 隔离而非 clone
每个子任务通过 `git worktree add -b agent_go/{task_id}/{sub_id}` 在独立分支中执行。所有 worktree 共享对象库，tag 命名空间 `{task_id}/{sub_id}` 防冲突。

### 产物传递：git merge 而非文件拷贝
上游子任务的 tag 直接 `git merge` 到下游 worktree，利用共享对象库的零拷贝特性。

### 并发安全：gc.auto 禁用
并发 worktree 操作共享对象库，执行前 `git config gc.auto 0`，结束时恢复原值。

### 三层降级
外部 LLM API (180s timeout) → 本地模型 (localhost:8000, 10s) → DECOMPOSE_RULES 关键词匹配 → 单任务兜底。
另有 plan 缓存（TTL 24h）前置跳过、generate_plan 3 次重试、confirm_plan S/D 重生成、5 轮重生成循环等兜底层，详见 CLAUDE.md「Plan 生成降级链」。

### 安全白名单
LLM 生成的验证命令必经 4 阶段校验：shlex 解析 → 6 类 shell 注入扫描 → 命令白名单查找 (35 种工具) → 逐 token 正则匹配。防御深度，default-deny。

### 沙箱环境
验证命令在净化环境中执行：剔除含 API_KEY/SECRET/TOKEN/PASSWORD 的环境变量 + 强制删除 AGENT_GO_API_KEY。

### 零外部依赖
纯 Python stdlib (`urllib`, `subprocess`, `json`, `logging`, `pathlib`)。

## 数据持久化

```
~/.agent_go/
├── config.json              ← 用户配置 (含 API provider/key/model)
├── role_skill_map.json      ← 角色-Skill 匹配规则
├── skills/<name>/SKILL.md   ← 用户 Skill (YAML frontmatter + Markdown)
├── agents/<type>.md         ← 用户自定义 Agent 类型
├── cache/plans/<sha256>.json ← Plan 缓存 (24h TTL)
├── verification_audit.jsonl ← 被拒验证命令的审计日志
└── task-<id>/
    ├── meta.json            ← 任务元数据 + results 数组 (含 failure_reason)
    ├── execution.log        ← 双格式: INFO人类可读 + DEBUG结构化JSON
    ├── metering.jsonl       ← 结构化计量: 每 API 调用一条 (role/tokens/cost/latency/result)
    ├── assessment.jsonl     ← 语义评估事件 (evaluator 写入，eval 假阳性率数据源)
    ├── plans/v{version}.json ← Plan 版本快照 (plan-history/plan-diff 数据源)
    ├── review.json          ← review --task 聚合评审结论 (仅生成时)
    └── sub-<n>/
        ├── work/            ← git worktree (执行后清理; failed/blocked 保留)
        ├── .preserved       ← 保留标记 (subtask_id/status/failure_reason/branch)
        ├── verify_state.json ← 验证循环状态 (resume 断点恢复)
        └── result.json      ← 单子任务结果
```

## 交付数据流与 meta 交付字段

M1 交付闭环（详见 [design/delivery-design.md](design/delivery-design.md)）在任务执行后把全部成功子任务汇总成单个 delivery branch，再经 PR 或显式 merge 交付。`meta.json` 中的交付相关字段：

| 字段 | 写入点 | 含义 |
|------|--------|------|
| `base_commit` / `base_branch` / `target_branch` | `cli.py:769-771`（执行前） | 交付基线：PR/merge 的 base |
| `delivery_branch` | `pipeline.py:913`（pipeline 收尾） | `agent_go/{task_id}/delivery`，全部成功子任务 commit 经 `git merge --no-ff` 汇总 |
| `delivery_attempted` / `delivery_failed` / `delivery_error` | `cli.py:1928-1930`（pr/merge 后） | 交付尝试标记与失败原因 |
| `pr_url` / `pr_head` / `pr_base` | `cli.py:1925-1927`（PR 创建后） | 真实 GitHub PR 引用 |
| `explicit_merge_commit` | `cli.py`（merge 路径 / 已合并 PR 同步） | 交付 merge commit；PR 已合并时由 `_fetch_merged_pr_commit` 同步为 GitHub 实际 merge commit |
| `accepted_delivery` | `delivery.py apply_delivery_result` | Accepted Delivery 判定快照 |

**数据流**（M1 交付闭环，2026-08-11 已在 2 个异构真实仓库端到端验证）：

```text
pipeline 收尾
  └─ create_delivery_branch()   → delivery_branch (meta.delivery_branch)
       └─ 临时 worktree 将成功子任务 commit 按序 --no-ff merge
  ├─ agent_go pr --push
  │    ├─ check_mergeability()  → mergeable/conflicts/ahead 预检
  │    ├─ git push delivery_branch
  │    ├─ gh pr create --head {delivery} --base {base}
  │    └─ meta 写回 pr_url/pr_head/pr_base → ACCEPTED_DELIVERY
  └─ agent_go merge
       ├─ meta 无 pr_url → 本地 merge 到 target_branch
       └─ meta 有 pr_url → _fetch_merged_pr_commit 查 GitHub 状态
            ├─ 已 MERGED → 同步 explicit_merge_commit → ACCEPTED_DELIVERY
            └─ OPEN     → 阻断（PR 与 merge 互斥交付路径）
```

**pr/merge 互斥**：同一任务 `agent_go pr` 与 `agent_go merge` 是互斥交付路径（`cli.py:1804`）。PR 已创建时 merge 被阻断或同步 GitHub merge commit，杜绝 7.3-问题 1 的「两个不同 merge commit」隐患。

## 测试

```bash
pytest tests/ -q           # 1948 tests
```

测试策略：mock 所有外部依赖 (git, claude, API)，验证逻辑正确性。NFR 专项测试在 `test_nfr_*.py`。

## 已知问题速查

- 2026-07-23 的 14 项已知问题（含下方原列的 3 项）均已修复，详见 [ISSUES.md](ISSUES.md)
- 当前无未修复的阻塞性问题

## 模块依赖与解耦原则

> **守则生效日期**：2026-07-25。所有后续改动（含 S8 模型评估落地）必须遵守。

### 解耦四原则

1. **核心模块不静态 import 增强模块**——pipeline / executor / subtask / cli-run 的顶部 import 不应包含可选增强（evaluator / notify / goal_injector / agent_loop / skills / router）。所有增强用函数内动态 import `from .X import Y`。

2. **每个增强调用点必须有 try/except 容错**——增强模块加载失败或运行时异常绝不中断核心流程。已有通用模式：
   ```python
   try:
       from .enhancement import enhance_func
       enhance_func(...)
   except Exception as e:
       logger.warning(f"增强功能 XXX 失败，跳过（不中断核心）: {e}")
   ```

3. **增强模块单向依赖核心**——增强可以 import 核心（api / config / metrics），核心不 import 增强。S8 bench 编排器需反向调用 `run_subtask` 时，**用 CLI subprocess 隔离**（`subprocess.run(["python", "agent_go.py", "run", ...])`），不做 Python import。读 metering.jsonl / meta.json 不 import 核心代码。

4. **增强功能开关统一**——每个增强都有 `enabled` flag（默认 False），关闭时不 import、不调用、不写文件。开关收口在 `config.py` 的 `DEFAULT_CONFIG` 。无开关的 always-on 基础设施（metering / S4 difficulty 路由）属于核心可观测性，不在此列。

### 核心 ↔ 评估数据契约

评估模块（eval.py / future: bench.py）与核心的耦合面收敛为两个文件格式。**核心改动不得破坏这两个格式（向后兼容约束）**：

**契约 1：`metering.jsonl`**（核心写入，eval/bench 读取）

每行一个 JSON 对象，必需字段：
- `role`, `actual_provider`, `actual_model`, `difficulty`
- `prompt_tokens`, `completion_tokens`, `cost_usd`, `latency_ms`
- `result` (success / failed / fallback / quality_fail), `fallback_reason`
- `task_id`, `subtask_id`

**契约 2：`meta.json` → `results[]`**（核心写入，eval/bench 读取）

每个 result 元素必需字段：
- `subtask_id`, `status` (completed / no_changes / failed / blocked)
- `verify_ok` (bool), `retry_count` (int)
- `timing.claude_execute_ms` (int), `duration_sec` (float)
- `difficulty` (string, optional)

### 当前耦合状态（2026-07-25 基线）

| 增强 | import 方式 | 开关 | 容错 | 状态 |
|------|-----------|------|------|------|
| Evaluator | 动态 + except | `evaluator.enabled` (False) | ✅ 评估失败不中断（fail_closed 可阻断） | ✅ 解耦完成 |
| Notify | 动态 + except | `behavior.notify_on_complete` (True) 或 `notify` 块 | ✅ 三层 try/except | ✅ 解耦完成 |
| GoalInjector (/goal) | 动态 + except | `goal.enabled` (False) | ✅ (02) | ✅ 解耦完成 |
| GoalInjector (Stop Hook) | 动态 + except | `goal.enable_goal_hook` (False) | ✅ (02) | ✅ 解耦完成 |
| AgentLoop | 动态 + except | `agent_loop.enabled` (False) | ✅ 失败回退 claude -p | ✅ 解耦完成 |
| Skills | 动态 + except | `skills` 字段非空 | ✅ (02) | ✅ 解耦完成 |
| MCP 消费层 (mcp_client) | 动态 + except | `mcp_servers` 非空 | ✅ server 失败降级 warning 不阻断 | ✅ 解耦完成（2026-08-01） |
| M4 时间预估 | planning 模块归位 | 无开关（always-on） | N/A | ✅ 已从 eval 解耦 |
| Metering | 动态 | `_metering_path` 非空 | ✅ OSError 兜底 | 核心可观测性 |
| S4 difficulty | N/A | `worker_models` 非空 | N/A | 核心可观测性 |

(02) = 2026-07-25 补 try/except。

### S8 评估机制隔离架构（✅ 已落地）

```
agent_go/bench.py（编排器，不 import pipeline/executor）
  通过 subprocess 调 CLI（完全进程隔离）
  agent_go/cross_judge.py（交叉评判，读 worktree 调用 evaluate_semantic）
  agent_go/pricing.py（定价表，eval/bench 共享，不依赖核心）
  eval_suite/（任务集 + fixtures + migrate_history.py + setup_local_model.py）
  
  CLI 入口：
    agent_go eval bench --tasks eval_suite/ --models M1,M2 --repeat 3
    agent_go eval models --results results.jsonl
    agent_go eval judge --results results.jsonl --judge-models M1,M2
    agent_go eval judge calibrate --llm-scores ... --human-scores ...
```

### S9 办公能力扩展架构（能力 A ✅ 已实现，能力 B ✅ 已实现）

> 设计稿见 [design/office-capability-extension.md](design/office-capability-extension.md)。补齐两个结构性缺口，使 agent_go 从"代码 diff 导向"扩展为"可交付任意产物"的编排器。**不自建 Office 编辑器**，复用已成标准的 Office MCP 生态。

```
能力 A：MCP 消费层（让子任务调用外部 MCP server 工具）——✅ 已实现（2026-08-01）
  agent_go/mcp_client.py
    MCPClientPool — 多 server 连接池，pipeline 启动时 start_all()，finally stop_all()
    MCPServerConnection — 单 server 生命周期（subprocess + JSON-RPC initialize 握手）
    命名空间约定：外部工具暴露为 mcp__{server}__{tool}（如 mcp__excel__read_sheet）
  集成点：
    pipeline.py — 启动拉起连接池 / 结束回收
    agent_loop.py — tools 字段合并原生 + MCP 工具，dispatch 按命名空间路由
    executor.py — claude CLI 路径透传 --mcp-config
  配置：config.json 新增 mcp_servers 节（command/args/env/enabled/tool_filter/scope）
  容错：server 启动失败降级 warning 不阻断 pipeline（与 notify/skills 同级）

能力 B：产物导出路径（让生成的文件交付到用户目录，不被 worktree 清理吃掉）——✅ 已实现（2026-08-01）
  agent_go/artifacts.py
    collect_from_worktree — 扫描 worktree/__artifacts__/** 收集产物
    export — 复制到 --artifact-dir/{task_id}/{sub_id}/
    render_export_summary — 生成导出清单（供 final report）
  集成点：
    pipeline.py — 清理 worktree 前调用 export
    executor.py — TASK.md 注入 __artifacts__/ 产物目录约定
  配置：--artifact-dir CLI + artifact_dir config（null = 向后兼容不导出）
  交付物分类：
    code-diff（代码变更）→ worktree → commit → tag → PR（现有）
    artifact（产物文件）→ __artifacts__/ → artifact_dir（新增）
```

**与解耦原则的关系**：MCP 消费层和产物导出属于 **核心编排能力**（pipeline 集成点），不是可选增强——它们改变交付模型本身。但 MCP server 连接本身遵循动态 import + try/except 容错（server 失败不阻断），延续解耦原则 2。

### S10 三平面与角色-知识同址架构（2026-10-26 review，proposed 叠加层）

> 用两个不变量重读现有架构（依据：[企业落地审计 2026-10-26](in/enterprise-landing-audit-20261026.md) + 多智能体组织讨论稿；需求侧见 PRD §4.11 F-ENT 组、roadmap §7.17）。本节是 review 与目标态叠加，不改变既有 As-Built 结构；S 编号延续。2026-11-20 起，记忆分类、注入权限和决策分层以功能架构第 4–5 节为准；本节三平面不变量仍然有效。

**不变量 1（三平面分离）**：协调平面（可涌现，mesh）｜工件平面（单一事实源）｜问责平面（必须设计，tree，责任链终止于人）。
**不变量 2（三元同址）**：角色 = 知识容器 × 决策权 × 责任登记，三条流必须在同一节点对齐——知识与决策权同址（"两次消息以内拿到"）、决策与责任同址（额度+升级路径）、供给与登记同步（spawn 时一起建立）。

#### 三平面现状映射（模块实证）

| 平面 | 现有承载 | 判定 |
|---|---|---|
| 协调 | `pipeline`（DAG 波次/ThreadPool）、`kanban`+`task_runner`（派发回流）、`router`+`models_registry`+`pricing`（模型路由）、`backends`（五臂 worker 池）、`replan`（受控一次） | ✅ 够用。mesh 程度低是**正确的**：单任务域协调复杂度未达切层级阈值（根协调消息占比判据） |
| 工件 | git（worktree/tag/delivery）、`meta.json`、`metering.jsonl`、`events`/`trajectory_signals`（ADR-010 三层关联）、`problems.jsonl`、`decision_log.jsonl`、`verify_state.json`、`plans/v*.json` | ✅ 最完整。"消息是传输层不是存储层"由 commit-boundary（ADR-002）强制执行 |
| 问责 | 三个例外点（plan 确认/merge/失败审查）、ADR-011 两轴安全、验证命令四阶段白名单、`web_audit.jsonl`、`cross_judge`（judge≠candidate）、`holdout_sha` 可复算 | 🔶 骨架已立，**两缺**：身份层（无 SSO/RBAC → HI 不可归属）、责任注册表（agent spawn 无登记） |

#### 三元同址检验（关键角色行）

| 角色 | 知识 | 决策权 | 责任登记 | 结论 |
|---|---|---|---|---|
| Planner | ✅ spec+skill inventory 注入 | ✅ 拆解 | 🔶 plan 版本留痕，无发起人身份 | 缺 ENT-1 |
| Worker | ✅ TASK.md+problems 有界注入（≤3，成本门） | ✅ 实现 | 🔶 commit 可追，spawn 无登记 | 缺 ENT-2 |
| Verifier/Reviewer | ✅ 独立取数（验收集/证据包） | ✅ 验证/审查结论落盘 | ✅ 同源隔离+可复算 | **最完整的一行**（制衡关系范本） |
| 知识管家 | 🔶 角色未建（ENT-3） | — | — | 元知识（skills 清单）无 owner |

#### 三个结构性发现

1. **问责平面两缺同源**：都根植于同一架构事实——单用户假设（config 单人、`~/.agent_go` 单租户）。身份层与责任注册表不是两个功能，是同一缺失的两面；ENT-1/ENT-2 应作为一个设计动作交付（"供给与登记同步"的工程含义）。
2. **协调平面不急着 mesh 化**：当前价值在把例外点从 Web 台扩展到多通道（IM 审批，ENT-4）与事件入口（触发器），而非改拓扑。拓扑切换等根协调消息占比触发线。
3. **工件平面已是差异化资产，演进只加消费者不加生产者**：五域对接审计证明企业对接＝adapter 问题。S10 期的工件平面新增消费面只有 wiki MCP（agent 读知识）与审计导出（人读账本）——保持单一事实源，**不建第二套知识库**。

#### 知识供给通道落位（四类知识 × 现有机制）

| 知识类 | 载体（现有） | 通道 | 状态 |
|---|---|---|---|
| 身份性 | `agents/<type>.json`+`role_skill_map`+`skills/*/SKILL.md` | 角色卡注入 | ✅（章程化版本管理＝ENT-3） |
| 状态性 | `meta`/`verify_state`/`plans/`（随任务归档） | 任务空间 | ✅ 天然符合"不强行入库" |
| 事实性 | git+`problems`+`decision_log`（+wiki vault 🔶 ENT-5） | 工件引用/有界注入 | ✅（owner 字段缺＝ENT-5） |
| 元知识 | skills 清单（+index.md 🔶） | planning 注入/检索 | 🔶 无保鲜 owner |

#### 演进落位（ENT/U 组在三平面上的投影）与架构红线

- **问责平面**：ENT-1（身份）｜ENT-2（责任注册表 → events 流）｜U5（决策门＝问责层 agent 侧接口）
- **工件平面**：ENT-5（owner 字段+一源两视图）｜ENT-7（场景包＝配置工件化）
- **协调平面**：ENT-4（触发器+IM 审批＝入口面）｜ENT-3（角色卡＝容器定义）｜U1–U3（worker 选型/长跑/加固）
- **红线（不变量，评审检查项）**：①问责面永不做成 agent（审批/审计/责任登记是机制）；②工件平面单一事实源；③协调面任何改动不触碰例外点语义（merge 终审永远是人）；④全部演进默认关、可独立禁用（延续解耦原则 4）。

**与解耦原则的关系**：S10 叠加层的全部演进项以"增强模块"形态落地（动态 import + enabled 开关 + try/except 容错），唯一的新增横切面是身份层（ENT-1，须 ADR）——不放宽解耦四原则，反而以红线 ④ 把它延伸到企业对接面。
