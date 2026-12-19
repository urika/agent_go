# 配置 Schema 参考文档

> 状态：As-Built（对应 `config.py` `DEFAULT_CONFIG`）
> 更新日期：2026-12-17（新增 21e `architecture` 段；前次 2026-11-15 新增 21d `asset_supply` 段）
> 关联：[spec.md](../spec.md) config.py 接口签名、[ADR-005](adr/ADR-005-cost-control-layers.md) 成本控制层、[timeout-kill-strategy-2026-08-06.md](timeout-kill-strategy-2026-08-06.md) L1/L2/L3

本文档列出 `~/.agent_go/config.json` 的全部顶层配置块、字段、默认值、类型和语义。配置文件不存在时自动创建，与 `DEFAULT_CONFIG` 浅合并（用户配置覆盖默认值）。

API key 解析优先级：环境变量 `AGENT_GO_API_KEY` > `config.json` `plan_api.api_key`。模板变量 `${VAR_NAME}` 从环境变量解析。

---

## 顶层配置块一览（21 个主块，含 21a–21e）

| # | 配置块 | 默认开关 | 用途 |
|---|---|---|---|
| 1 | `plan_api` | — | LLM API 全局配置（provider / model / key / timeout） |
| 2 | `planner_api` | — | Plan 生成专用 API（非空时覆盖 `plan_api`） |
| 3 | `behavior` | — | 交互行为控制（自动确认 / 显示选项） |
| 4 | `verification` | — | 验证循环参数（重试次数 / 超时） |
| 5 | `goal` | `enabled: false` | Claude Code `/goal` Stop Hook 机制 |
| 6 | `agent_loop` | `enabled: false` | 自主 agent 循环模式 |
| 7 | `evaluator` | `enabled: false` | LLM 语义评估器 |
| 8 | `fallback` | — | 三级降级：外部 API → 本地模型 → 规则分解 |
| 9 | `cost_control` | `enabled: false` | 三层成本控制（L1/L2/L3）+ budget_mode |
| 10 | `skills` | — | Skill 自动发现和加载上限 |
| 11 | `agents` | — | Agent 类型默认配置 |
| 12 | `artifact_dir` | `null` | 产物导出目录 |
| 12a | `pipeline` | `local_model_serialize: true` | Pipeline 调度行为（T09 本地模型自动限流） |
| 12b | `lease` | `stale_minutes: 30` | 任务租约与 stale 回收（ISSUE-71）：list/doctor/trust/clean --stale 共用的心跳超期阈值 |
| 13 | `worker_models` | — | 难度→模型路由 |
| 14 | `worker_models_fallback` | — | 难度→模型降级备选 |
| 15 | `worker_models_degrades` | — | 预算降级时难度下移映射 |
| 16 | `worker_models_by_type` | — | Agent type→模型映射 |
| 16a | `worker_backend` / `worker_backend_by_difficulty` / `worker_backend_by_type` | `""` | B3/B4 worker backend 显式选择与声明式路由（见 13–16 末节） |
| 17 | `local_model_names` | — | 路由名→本地真实模型名映射 |
| 17a | `local_model_manager` | `enabled: false` | 本地模型生命周期管理（P0 只读面：`agent_go model status/list/current/diagnose`；设计 local-model-management-design） |
| 17d | `delivery` | `merge_strategy: no-ff` | 交付 merge 策略（D2/B1 可配置化；ff-only＝不可快进即中止） |
| 17e | `issues` | `enabled: false` | Problem ↔ GitHub issue 联动（ADR-015；默认关，只有 `--track-issues`／`issues sync --yes` 才外发） |
| 18 | `cache` | `enabled: true` | Plan 缓存 |
| 19 | `router` | `enabled: false` | 角色（planner/worker/reviewer）→ provider/model 路由 |
| 20 | `mcp_servers` | — | 外部 MCP server 配置 |
| 20a | `mcp_client` | `tool_mode: "proxy"` | MCP 消费层工具注入模式（T08 代理工具模式） |
| 21 | `knowledge` | `enabled: false` | C4 KnowledgeStore A/B 臂 + 葬礼回写质量 |
| 21a | `instance_history` | `enabled: false` | 实例历史卡（ADR-022/I-4）：同实例跨批评测档案注入 TASK.md |
| 21b | `effects` | `enabled: false` | 持久副作用队列（ADR-023）：通知等外部动作先落盘、崩溃后补投 |
| 21c | `orca` | `enabled: false` | Orca 交互面整合（ADR-027）：出站投影／入站开关／Orca 来源的停靠上限 |
| 21d | `asset_supply` | `enabled: false` | 跨仓资产供给参考（ADR-024/I-7）：swe-eval 三件套投影读取消费，供给参考段注入 TASK.md |
| 21e | `architecture` | `enabled: false` | 架构契约消费（ADR-028/B 段）：arch_contract/v1 读入，约束/检查单/ABB 注入 planner/reviewer/worker，meta 记录 hash |

---

## 1. `plan_api`

LLM API 全局配置。所有 LLM 调用（Plan 生成、评估器、agent loop）的默认基础。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `provider` | str | `"anthropic"` | API 提供商：`anthropic` / `openai` / `deepseek` / `custom` |
| `base_url` | str | `"https://api.anthropic.com/v1/messages"` | API 端点 |
| `api_key` | str | `""` | API 密钥（支持 `${VAR_NAME}` 模板变量） |
| `model` | str | `"claude-sonnet-4-20250514"` | Plan 生成使用的模型名 |
| `max_tokens` | int | `4096` | 最大输出 token 数 |
| `temperature` | float | `0.2` | 采样温度 |
| `timeout_ms` | int | `180000` | 请求超时（毫秒） |
| `worker_base_url` | str | `""` | Worker 子任务专用 base_url（覆盖 `base_url`，用于本地代理）。**推荐**（模型实体三层设计 P2）：worker 统一走此单值，模型→后端细粒度路由留代理侧。`worker_backends`（按模型名映射 ANTHROPIC_BASE_URL）已 **DEPRECATED**（部署拓扑放错层，与代理路由重复）——保留兼容（有则优先、无则本字段 fallback），使用时 warning 提示迁移，`config local` 自 2026-08-19 起不再生成该字段，新配置请只用本字段 |
| `worker_max_tokens` | int | `0` | Worker 最大 token（`0` = 使用 claude CLI 默认） |
| `local_models` | list | `[]` | 标记为本地模型的名称列表（metering cost 归零） |

**密钥解析**：`AGENT_GO_API_KEY` 环境变量 > `plan_api.api_key`。

---

## 2. `planner_api`

Plan 生成专用 API 配置。非空时**完全覆盖** `plan_api`（Planner 与 Worker 使用不同 provider/model/endpoint）。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| (同 `plan_api` 结构) | dict | `{}` | 空字典 = 不覆盖，使用 `plan_api` |

---

## 3. `behavior`

交互行为控制。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `auto_confirm_plan` | bool | `false` | 自动确认 Plan（`--yes`） |
| `auto_confirm_subtasks` | bool | `false` | 自动确认子任务分解 |
| `auto_verify_subtask` | bool | `false` | 自动执行验证命令 |
| `show_agent_prompt` | bool | `true` | 显示 agent prompt 详情 |
| `show_resource_map` | bool | `true` | 显示项目资源映射 |
| `max_plan_iterations` | int | `5` | Plan 生成最大重试次数 |
| `plan_preflight_repair_enabled` | bool | `true` | Plan 门禁不通过时启用预修复（LLM 定向修复 plan 缺陷后重提门禁） |
| `max_plan_repairs` | int | `1` | 预修复最大次数（防循环） |
| `notify_on_complete` | bool | `true` | 任务完成时发送通知 |
| `notify_command` | str | `""` | 自定义通知命令（覆盖内置通知通道） |
| `web_confirm_timeout_sec` | int | `1800` | `--confirm-mode web` 每道停靠的上限（秒/道），超时按取消处理。默认值即原 30 分钟（ADR-027 D3） |

---

## 4. `verification`

验证循环参数。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `max_retries` | int | `3` | 验证失败后最大修复重试次数 |
| `retry_timeout` | int | `300` | 每次重试超时（秒） |
| `run_timeout` | int | `1800` | Claude 执行超时（秒） |
| `block_on_failure` | bool | `true` | 验证失败时阻止下游子任务 |
| `diverge_similarity_threshold` | float | `0.3` | 打地鼠检测：连续两次语义评估缺陷指纹相似度低于此值 → 提前终止重试 |
| `revert_threshold` | int | `2` | 连续 revert 次数达到该值终止重试（检测「改了又改回」空转） |
| `no_progress_streak` | int | `3` | U3 watchdog v2：连续 N 轮 diff_stat_hash 不变且 failure_pattern 相同 → `no_progress_confirmed`，下一轮修复 prompt 注入合成负反馈（只打标+注入，不终止不阻断；仅在子任务有 base_commit 时激活） |
| `fork_retry` | bool | `false` | ADR-010 阶段 3：修复重试续跑 backend 上次会话（省冷启动 token），仅对声明 `supports_fork_retry` 的 backend 生效（当前 opencode）；默认关闭保测量口径 |
| `readonly_review` | object | `{enabled:false}` | 独立只读审查 subagent（两阶段审查，见下） |
| `architecture_review` | object | `{enabled:false}` | 架构合规独立审查（见下） |
| `scanners` | list | `[]` | T-C3/ENT-4 企业扫描器质量通道（`verify_chain.run_external_scanners`）：`[{name, command, blocking}]`，空 = 功能关；command 逐条过 `_is_safe_verification_command` 白名单，blocking 扫描未通过 → 零 LLM 成本短路判失败 |

### `verification.readonly_review`（独立只读审查 subagent）

验证失败时，用独立模型黑盒分析失败根因（不参与实现），审查意见注入修复 prompt，消除「实现者盲区」。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 是否启用只读审查（默认关，成本可控） |
| `threshold` | int | `2` | Reflexion 阈值化（B5）：retry_count ≥ 该值才触发审查（首次失败先给修复机会，避免每次重试都调独立模型） |
| `model` | str | `""` | 审查模型（空 = 复用 evaluator.model） |
| `provider` | str | `""` | 审查 API 提供商（空 = 复用 evaluator.provider） |
| `base_url` | str | `""` | 审查 API 端点（空 = 复用 evaluator.base_url） |
| `skill` | str | `""` | 审查维度 skill 名（空 = 内置通用模板）。配置后加载 `~/.agent_go/skills/<name>/SKILL.md` 的 body 作为「领域审查维度指引」注入审查 prompt |
| `max_tokens` | int | `2048` | 审查响应最大 token |
| `timeout_ms` | int | `90000` | 审查 API 调用超时（毫秒） |

### `verification.architecture_review`（架构合规独立审查）

对带 Architecture 约束的任务，用独立模型审查实现 diff 是否偏离架构决策（M1.4 架构合规的可选 LLM 复核层）。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 是否启用架构审查（默认关） |
| `model` | str | `""` | 审查模型（空 = 复用 evaluator.model） |
| `provider` | str | `""` | 审查 API 提供商（空 = 复用 evaluator.provider） |
| `base_url` | str | `""` | 审查 API 端点（空 = 复用 evaluator.base_url） |
| `max_tokens` | int | `2048` | 审查响应最大 token |
| `timeout_ms` | int | `90000` | 审查 API 调用超时（毫秒） |

---

## 5. `goal`

Claude Code `/goal` Stop Hook 机制。启用后在 worktree 中注入 `.claude/settings.json` + `verify-goal.sh`，Claude 完成任务时触发 goal 验收。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 是否启用 `/goal` 机制 |
| `max_turns` | int | `20` | Goal 验收最大轮次 |
| `timeout_seconds` | int | `600` | Goal 验收超时（秒） |
| `enable_goal_hook` | bool | `false` | 是否注入 Stop Hook（需要 worktree 写入权限） |
| `policy` | str | `"off"` | 最终执行策略（`off`/`verify`/`enforce`，goal-mechanism-design §3.3；B3 拍板默认 off，policy resolver 见 `goal_policy.py`） |

---

## 6. `agent_loop`

自主 agent 循环模式（`--agent-loop`）。不经过 Claude Code CLI，直接调 API + 执行工具。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 是否启用 agent loop |
| `max_turns` | int | `20` | 最大对话轮次 |
| `max_duration` | int | `600` | 最大运行时间（秒） |
| `api_timeout` | int | `120` | 每次 API 调用超时（秒） |
| `api_max_retries` | int | `3` | 网络/限流类错误的最大尝试次数（含首次）；4xx 配置类错误（除 408/409/425/429）不重试 |
| `api_retry_max_wait` | float | `30` | 单次退避上限（秒）；服务端 `Retry-After` 同样受此封顶 |

---

## 7. `evaluator`

LLM 语义评估器。验证命令通过后，调用 LLM 对 Claude 输出做语义判断。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 是否启用语义评估 |
| `fail_closed` | bool | `false` | `true` = 评估器故障时判定失败；`false` = 评估器故障时跳过 |
| `provider` | str | `"anthropic"` | 评估器 API 提供商 |
| `model` | str | `"claude-haiku-4-5-20251001"` | 评估器使用的模型（推荐低成本模型） |
| `base_url` | str | `"https://api.anthropic.com/v1/messages"` | 评估器 API 端点 |
| `api_key` | str | `""` | 评估器 API 密钥（空 = 复用 `plan_api.api_key`） |
| `prompt_template` | str | `"default"` | 评估 prompt 模板名称 |

---

## 7a. `spec_test`（ADR-012：spec-to-test 验收测试管线，默认关）

需求 → AI 起草验收测试 → Plan 确认门内人审 → 冻结 → worker 实现 → verify 重放。
启用后冻结测试为**可执行验收 oracle**，失败即阻断；oracle 通过时语义评估降级为补充。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 总开关（`--accept-tests` / `--no-accept-tests` 覆盖） |
| `frozen_dir` | str | `"tests/acceptance"` | 冻结测试注入 worktree 的仓库内相对目录（随 base 先行提交） |
| `require_review` | bool | `true` | `true` = 未经人审不冻结为 oracle（非交互运行自动降级为现状验证行为并留档草稿） |
| `draft_role` | str | `"planner"` | 起草调用的模型角色（经 `router.resolve_role`，不按 difficulty 细分） |
| `provided_dir` | str | `""` | 评测口径：任务定义提供的冻结测试目录（含命令清单 `commands.json`/`commands.txt`）；设置后不调 LLM |
| `gaps_file` | str | `""` | S-1：规则覆盖缺口清单路径（`tools/s1_spec_scan.py` 产物）；非空时作为注意力输入注入起草 prompt（`--spec-gaps` 可覆盖）。仅建议性输入，不改安全门/人审门 |
| `gaps_max_items` | int | `12` | 注入起草 prompt 的缺口条目上限（体量控制） |
| `max_files` | int | `8` | 草稿文件数上限（安全面） |
| `max_file_bytes` | int | `20000` | 单文件体量上限（安全面） |
| `max_commands` | int | `5` | 验收命令条数上限 |
| `oracle_priority` | bool | `true` | 护栏③：oracle 通过时语义评估失败降级 advisory（不阻断） |
| `mcp_review` | str | `"allow"` | MCP 代审策略：`allow`=宿主可代人工提交人审回执（留痕 actor）；`deny`=仅 CLI/web 人工通道（独立性要求场景） |

---

## 8. `fallback`

三级降级链。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `local_model_url` | str | `"http://localhost:8000/v1/chat/completions"` | 本地模型 API 端点 |
| `local_model_name` | str | `"qwen"` | 本地模型名称 |
| `enable_rules` | bool | `true` | 允许降级到规则分解（最末级） |

---

## 9. `cost_control`

三层成本控制。详见 [ADR-005](adr/ADR-005-cost-control-layers.md) 和 [timeout-kill-strategy-2026-08-06.md](timeout-kill-strategy-2026-08-06.md)。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | **`false`** | L2/L3 成本控制总开关。**默认关闭**——基线不可信时误杀率高，须 `eval cost-baseline` 校准后才开 |
| `l1_enabled` | bool | **`false`** | L1 单次调用硬上限开关。**注：默认关闭；运行时 cold-start 会自动启用以防止失控调用** |
| `max_budget_usd` | float | `0.50` | L3 任务级总预算上限 |
| `per_subtask_budget_usd` | dict | `{"easy": 0.20, "medium": 0.40, "hard": 1.00}` | L1 单次调用预算（按难度）。也支持标量格式（所有难度共用） |
| `subtask_multiplier` | float | `2.5` | L2 子任务跨重试上限 = `per_subtask_budget × subtask_multiplier` |
| `on_exceed` | str | `"stop"` | 预算超限时的动作（保留字段） |
| `budget_mode` | str | `"strict"` | 预算模式：`strict`（block）/ `degrade`（切换更便宜模型）/ `ignore`（关 L3，仅 L1/L2） |

**budget_mode 语义**：
- `strict`：超预算 → 剩余子任务标记 `blocked`，`kill_reason=over_budget_l3`
- `degrade`：超预算 → 剩余子任务使用 `worker_models_degrades` 降级模型，`degraded=True`，`max_retries→1`
- `ignore`：关闭 L3，仅保留 L1/L2

**reservation 机制**（仅 strict 模式）：wave 启动前预扣每个子任务的 L2 上限，防止并发启动同时超过任务预算。详见 [reservation 设计](#reservation-算法)。

---

## 10. `skills`

Skill 自动发现和加载上限。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `auto_discover` | bool | `false` | 自动扫描 `~/.agent_go/skills/` 并匹配 Skill |
| `max_auto_skills` | int | `3` | 自动加载的 Skill 数量上限（防止 prompt 膨胀） |

---

## 11. `agents`

Agent 类型默认配置。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `default` | str | `"developer"` | 默认 agent 类型（`developer` / `architect` / `reviewer` / `tester`） |

---

## 12. `artifact_dir`

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| (scalar) | str\|null | `null` | 产物导出目录。子任务 `worktree/__artifacts__/` 下的文件在任务完成后导出到此目录。`null` = 不导出 |

---

## 12a. `pipeline`

Pipeline 调度行为（T09 本地模型自动限流，并发调度原则 2026-09-04 拍板：云端可并行、本地串行）。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `local_model_serialize` | bool | `true` | `true`：`--parallel N > 1` 时，路由到已验证本地后端的子任务在波次内互斥串行（Semaphore=1），云端路由子任务不受影响仍并行。「本地路由」判定口径 = `executor.worker_routes_local`（与 worker `AGENT_GO_IS_LOCAL` 注入同链：cognitive/task_type/degrade/difficulty 解析 routed_model → `worker_backends`/`worker_base_url` → URL 指向本机（127.0.0.1/localhost/0.0.0.0/[::1]）→ 代理探测验证真本地）。置 `false` 关闭自动限流（如本地后端本身支持并发） |

---

## 12b. `lease`

任务租约与 stale 检测/安全回收（ISSUE-71，模块 `lease.py`）。任务启动时在任务目录写 `lease.json`（pid + started_at + heartbeat），pipeline 心跳线程周期刷新；进程异常退出后遗留为过期租约。stale 判据（list 标注／doctor 清点／trust 排除）：记录的进程已不存在**或**心跳超期；安全清理（`clean --stale`）另要求进程已死**且**心跳超期，只标记 `stale_aborted` 不删目录，活 pid／`.task.lock` 被持／`.preserved`／`.adopted` 现场一律跳过。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `stale_minutes` | int | `30` | stale 心跳超期阈值（分钟）。四个消费点共用：`list` 标注、`doctor` 第⑥项清点、`trust` 统计排除、`clean --stale` 处置 |

---

## 13–16. Worker 模型路由

### `worker_models`（难度→模型）

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `easy` | str | `""` | easy 难度子任务使用的模型名 |
| `medium` | str | `""` | medium 难度子任务使用的模型名 |
| `hard` | str | `""` | hard 难度子任务使用的模型名 |

空字符串 = 使用 claude CLI 默认模型。

### `worker_backend` 系列（B3/B4：worker backend 选择与路由）

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `worker_backend` | str | `""` | B3 全局显式 backend（如 `"pi"`，需本机已装对应 CLI） |
| `worker_backend_by_difficulty` | dict | `{easy/medium/hard: ""}` | B4 按难度路由 backend（空 = 不覆盖） |
| `worker_backend_by_type` | dict | `{}` | B4 按 agent_type 路由 backend（如 `{"explore": "pi"}`） |
| `worker_extra_args` | dict | `{}` | 按 backend 给 worker CLI 追加旗标。键 = backend 名（`claude`/`pi`/`codex`/`opencode`/`dsh`/`zcode`），值 = 追加旗标列表（list[str]）。空 = 现状（不追加）。适用面 = 有 CLI 命令面的 backend；openhands 为 HTTP 面、agent_loop 无 CLI，不消费此键。与 codex 专属的 `backends.codex.exec_args` 为叠加关系（两处都追加）。注入点：headless claude 主路径（`subtask._run_one`）、claude 交互路径（`claude_backend._run_interactive`，含 greywall/原生降级形态）、pi/codex/opencode/dsh/zcode 各自命令构造处 |
| `backend_promo` | dict | `{}` | 促销窗口路由（空 = 不启用）。字段：`backend` / `start` / `end`（YYYY-MM-DD 闭区间）/ `daily_start` / `daily_end`（HH:MM，支持跨午夜）/ `tz_offset`（默认 8 = 北京时间）。窗口内且无任何显式声明时优先用指定 backend，要求本机可用（`BaseBackend.available()`） |

解析优先级（高→低）：`subtask.backend` > `worker_backend` > `worker_backend_by_type` >
`worker_backend_by_difficulty` > `backend_promo`（窗口内） > agent_loop 自动规则 > claude 兜底。
解析出非 claude 时仅 headless 生效，交互模式回退 claude（pi/opencode/zcode 均为非交互 CLI）。
修复路径（fix/replan/reload）走同一解析（`backends/dispatch.run_repair`）。
**命名警示**：勿用 deprecated 的 `worker_backends`（模型名→`ANTHROPIC_BASE_URL` 映射，见
`plan_api.worker_base_url` 条目），与 B4 路由键语义完全不同。

`worker_extra_args` 示例（各 CLI 的 MCP 关闭面等价旗标不同）：
`{"claude": ["--strict-mcp-config"], "pi": ["--no-mcp"]}`
claude 的 `--strict-mcp-config` 语义 = 只认 `--mcp-config` 显式给出的 server（用户级/项目级/宿主级注册一律不可见），与 `mcp_servers` 配置的 S9-A 注入正交共存；pi 无该旗标，关闭面等价物是 `--no-mcp`。典型用法：同时配 claude 与 pi 两键，无论实际路由到哪个 backend 关闭面都成立。

`backend_promo` 示例（GLM Coding Plan Flash×ZCode 夜间免费，glm-5.3-flash 仅 ZCode 本体免费）：
`{"backend": "zcode", "start": "2026-09-04", "end": "2026-09-20", "daily_start": "23:00", "daily_end": "09:00"}`

### `worker_models_fallback`（难度→降级备选模型）

结构同 `worker_models`。当主模型不可用时使用。

### `worker_models_fallback_chain`（P0：难度→多级失败升级链）

值为模型 ID 数组，按验证失败/超时的重试顺序切换；空数组表示关闭。
旧的 `worker_models_fallback` 单值配置仍兼容，但新配置优先。

```json
{
  "worker_models_fallback_chain": {
    "easy": [],
    "medium": ["claude-opus-4-7"],
    "hard": ["kimi-for-coding", "glm-5.3", "deepseek-v4-pro", "local-mlx"]
  }
}
```

### evaluator 多级降级与低置信度复核（P0）

在 `router.roles.evaluator` 中使用 `fallbacks` 数组声明 provider/model 降级链。
模型可以只写 `model`，其 endpoint/key/thinking/JSON 能力从 `models.json` registry
解析；也可以显式覆盖 endpoint 或场景参数。primary 返回空内容、非法 JSON 或 API
不可用时自动按顺序尝试下一个 provider；有效但低置信度（默认 `<=0.5`）时自动
调用下一个 evaluator 做一次仲裁。

```json
{
  "router": {
    "enabled": true,
    "roles": {
      "evaluator": {
        "model": "kimi-k3",
        "fallbacks": [
          {"model": "glm-5.3"},
          {"model": "deepseek-v4-pro"},
          {"model": "local-mlx"}
        ]
      }
    }
  },
  "evaluator": {
    "arbitration": {"enabled": true, "confidence_threshold": 0.5}
  }
}
```

### `worker_models_degrades`（预算降级时难度下移）

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `easy` | str | `""` | easy 降级目标（空 = 不降级） |
| `medium` | str | `"easy"` | medium 降级到 easy 档模型 |
| `hard` | str | `"medium"` | hard 降级到 medium 档模型 |

### `worker_models_by_type`（Agent type→模型）

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| (agent type) | str | — | 按子任务 agent_type 指定模型（覆盖难度路由） |

### `worker_models_by_cognitive`（认知模式→模型，异构模型路由）

按认知模式（explore/implement/review）路由模型。优先级最高：配置后覆盖 `worker_models_by_type` 与 `worker_models[difficulty]`。认知模式来源：`subtask.cognitive_mode`（planner 可标注）或按 agent_type 推断（architect→explore, reviewer→review, 其余→implement）。例：`{"explore": "claude-haiku-4-5", "review": "claude-opus-4-8", "implement": "claude-sonnet-4-6"}`。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `explore` | str | `""` | 探索/分析类子任务模型（便宜模型） |
| `implement` | str | `""` | 实现类子任务模型（强模型） |
| `review` | str | `""` | 审查类子任务模型（独立模型） |

---

## 17d. `delivery`

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `merge_strategy` | str | `"no-ff"` | 交付 merge 策略：`no-ff`＝产生 merge commit（默认、现状）；`ff-only`＝不可快进即中止（D2/B1 决策点，改配置即可切换，无需改代码）。`agent_go merge --strategy` 可单次覆盖 |

## 17e. `issues`

Problem ↔ GitHub Issue 联动（ADR-015）。**默认关**；外发动作＝创建/评论/关闭 GitHub issue。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 总开关；`run --track-issues` 对单次运行开启，`issues sync --yes` 是等价的人工回填闸门 |
| `include_evidence` | bool | `false` | issue 正文是否带 `Problem.evidence`（默认不带——不外发本地原始失败输出） |

---

## 17a. `local_model_manager`

本地模型（llama-defender）生命周期管理——**P0 只读管理面**（设计：[local-model-management-design.md](local-model-management-design.md) §3/§4）。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 默认关；false 时 `agent_go model` 全部子命令明确报错，run 流程零影响 |
| `manage_script` | str | `""` | llama-defender 的 `manage.sh` 路径；其父目录即 defender 根（含 `configs/`、`anthropic_proxy.pid`） |
| `proxy_url` | str | `"http://127.0.0.1:4000"` | 本地代理地址（只读探测 /api/status、/metrics、/v1/models） |
| `wait_ready_timeout` | int | `120` | 就绪等待上限（秒）；P0 用于 `starting` 诊断说明，P1/P2 用于轮询 |

P1（`start/stop/switch`）/P2（`repair`＋pipeline 集成）/P3（web 监控）落地时再增 `auto_start`/`auto_repair`/`default_profile`/`plan_time_probe` 等键。

---

## 17. `local_model_names`

路由名→本地真实模型名映射。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| (model name) | str | — | 映射到本地后端真实模型名。如 `{"claude-haiku-4-5": "Qwen3.6-27B-4bit"}` |

当 `/status` 探测失败时的 fallback。

## 17b. `local_model_cost`

本地模型 TCO 显式归算（可选）。键为本地后端真实模型名，值为每次调用摊销成本（美元）。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| (model name) | float | — | 如 `{"mlx-community/Qwen3.6-27B-4bit": 0.0007}`；命中的本地调用按此计费并计入 $/pass 与 gate |

---

## 18. `cache`

Plan 缓存。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `true` | 启用 Plan 缓存 |
| `plan_ttl` | int | `86400` | Plan 缓存有效期（秒，默认 24h） |
| `max_entries` | int | `100` | 最大缓存条目数 |

---

## 19. `router`

角色感知路由。详见 [role-aware-routing-design.md](../in/role-aware-routing-design.md)。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 启用角色路由 |
| `roles` | dict | `{}` | 角色→provider/model 映射（`planner` / `worker` / `reviewer`，每个角色可设 `provider` / `model` / `fallback`） |
| `agent_type_mapping` | dict | `{"developer": "worker", "architect": "planner", "reviewer": "reviewer", "tester": "worker"}` | agent type → 路由角色映射 |
| `circuit_breaker` | dict | — | 断路器配置 |
| `circuit_breaker.failure_threshold` | int | `5` | 连续失败次数阈值 |
| `circuit_breaker.cooldown_seconds` | int | `60` | 断路器冷却时间（秒） |
| `circuit_breaker.half_open_requests` | int | `2` | 半开状态试探请求数 |

---

## 20. `mcp_servers`

外部 MCP server 配置。子任务可调用外部 MCP 工具，命名空间为 `mcp__{server}__{tool}`。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| (server name) | dict | — | 每个键是一个 server 配置 |

每个 server 配置：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `command` | str | 是 | 启动命令（如 `npx` / `python3`） |
| `args` | list | 是 | 命令参数 |
| `env` | dict | 否 | 环境变量 |
| `enabled` | bool | 否 | 是否启用（默认 `true`） |
| `tool_filter` | list | 否 | 允许调用的工具白名单 |
| `scope` | str | 否 | 作用域（`subtask` / `task`） |

内置示例：DEFAULT_CONFIG 自带 `playwright` 条目（`npx @playwright/mcp@latest`，`enabled:false`，`scope:worker`），供浏览器自动化任务启用。

---

## 20a. `mcp_client`

MCP 消费层工具注入模式（T08 代理工具模式，pi-mcp-adapter 借鉴，见 `docs/design/stage13-pi-extensions-review.md` §1）。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `tool_mode` | str | `"proxy"` | `"proxy"`：agent_loop 路径只注入单个 `mcp__proxy` 代理工具（~200 token），模型经 `op=list/describe/call` 动态发现与调用；`"full"`：回退为 `mcp__{server}__{tool}` 全量 schema 注入（T08 前行为） |

仅影响 agent_loop（直接 API）路径；subtask 的 `claude --mcp-config` 透传路径不受影响。代理工具的调用/失败语义与全量注入一致（失败返回 error dict，不阻断 pipeline）。

---

## 21. `knowledge`

C4 KnowledgeStore：修复重试时向 repair prompt 注入跨任务历史经验（Problem/deviation/verify_state），及葬礼回写的解法质量控制。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 注入臂开关（false=A/B 对照臂；`bench --with-knowledge` 等价开启） |
| `max_items` | int | `3` | 单次注入的最大经验条数 |
| `suppressed_ids` | list | `[]` | 按 Problem id 屏蔽错误知识（可淘汰机制） |
| `resolution_llm` | bool | `true` | 葬礼回写时用 LLM 把「失败报错+修复内容」总结为根因+做法（根因级 `resolution_summary`）；fail-open，失败/关闭降级为 diffstat 级摘要 |
| `snapshot` | bool | `true` | KV-cache 稳定快照（C4 前置修订）：每子任务首次构建的非空知识块跨重试冻结复用，注入块置于 TASK.md 之后构成逐轮字节一致的稳定前缀；`false` 退化为逐轮重建（对照/调试） |

---

## 21a. `instance_history`（实例历史卡，ADR-022 / FR-A11 / I-4，默认关）

同实例跨批评测档案注入：Task Spec 顶部元数据声明 `instance_id: <swe-eval 实例 ID>` 时 cli 自动启用（占位行不启用），任务执行时读 swe-eval `results/instance-archive/{instance_short}.jsonl`（instance_event/v1；D9 hub 文件路径约定——**文件路径即接口**，按路径直读，零新依赖），由 executor 在 TASK.md「## Spec 约束」段后注入「## 实例历史卡」表格（时间/批次/臂/判定/f2p 通过/p2p 回归，最新在前，`max_events` 上限）＋判定计数汇总与历史最佳 f2p。全链 fail-open；`enabled=false`（默认）时零 IO 零注入，行为逐字不变。详见 [ADR-022](adr/ADR-022-实例历史卡-instance-archive-消费.md)。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 总开关（默认关）。Spec 声明 `instance_id:` 非空时 cli 自动置 `true` 并写 runtime `_instance_id` 与 meta.json `instance_id`（resume 生效）；未声明 ⇒ 不启用（行为同现状） |
| `archive_dir` | str | `""` | swe-eval 仓 `results/instance-archive` 的**绝对路径**；空 = 静默不注入。instance_short 派生镜像 swe-eval 规则（含 `ansible-` → 首切后段前 8 字符；否则前 20 字符——双侧同步点，见 ADR-022） |
| `max_events` | int | `20` | 历史卡最多渲染事件条数（最新在前，体量控制；汇总统计基于全部事件） |

---

## 21b. `effects`（持久副作用队列，P0/ADR-023，默认关）

外部副作用（当前接线：通知）先写 `~/.agent_go/effects.sqlite3`，执行成功才出队；
崩溃后由下一次 `run` / `resume` 启动或 `agent_go effects drain` 补投。
`(kind, key)` 唯一：同一 key 重复入队只更新 payload（`generation+1`）并保留队列位置，
因此"入队成功但进程被杀"不会重复发送。默认关时零 IO、行为逐字不变。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 总开关。关闭＝通知走原内联路径（与历史行为一致） |
| `max_attempts` | int | `5` | 单条副作用最大尝试次数；用尽置 `dead`（保留记录供排障，不再重试） |
| `base_backoff_seconds` | number | `2` | 首次失败退避秒数，此后 `base × 2^(n-1)` |
| `max_backoff_seconds` | number | `300` | 单次退避上限（秒） |
| `db_path` | str | `""` | 空＝`~/.agent_go/effects.sqlite3`；可指到独立盘（绝对路径） |

运维：`agent_go effects list`（待执行）、`agent_go effects drain [--limit N]`（立即补投）、
`agent_go effects dead`（已放弃记录）、`agent_go effects retry <id>...`（人工救济：重放 dead 行，
仅对 dead=1 的行生效——generation+1、attempts 归零、due=now 重新给满退避预算；非 dead 行计入 rejected）。
详见 [ADR-023](adr/ADR-023-effects-observe-stage.md)。

> 触发器放权档位 `accept_mode` 属于 `~/.agent_go/triggers.json`（不是 `config.json`）：
> `auto`（默认）/`observe`（只写 `triggers_decisions.jsonl`，不建卡）/`off`；非法值 fail-safe 落 `observe`。

---

## 21c. `orca`（Orca 交互面整合，ADR-027，默认关）

agent_go 把任务状态**单向投影**到 Orca 的仓库卡片（评论、看板状态、未读）：不读 Orca 的状态，
不向 Orca 的编排发消息，Orca 里也没有批准动作——卡片评论带深链，回到 Web 台处理。
三个互相独立的开关默认全关，等于整合前的行为。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 出站总开关：门事件留痕、投影、重放、链接回投、停靠时探测 Web 台。要求 `effects.enabled=true`——`run` 启动时两者不一致即报配置错误并退出 |
| `inbound_enabled` | bool | `false` | 入站总开关：是否接受来源为 Orca 的运行（`AGENT_GO_ORIGIN` 以 `orca` 开头）。关闭时这类 `run` 一律拒绝 |
| `gate_timeout_sec` | int | `28800` | 来源为 Orca 的运行每道停靠的上限（秒/道），默认 8 小时。非 Orca 来源看 `behavior.web_confirm_timeout_sec` |
| `proxy_url` | str | `""` | 代理地址（入站预检的会话账本 `GET /api/sessions`）。空＝沿用 `local_model_manager.proxy_url` |
| `engine_log` | str | `""` | 引擎日志绝对路径（预检看最近 10 分钟有没有 `Started · request`）。空＝这一判据按「无法确认」处理 |
| `swe_eval_dir` | str | `""` | swe-eval 仓根目录（预检的三项批状态判据：`results/experiments/*/batch.json`、`results/.batch.lock`、`scripts/probe_claim.py list`）。空＝三项都按「无法确认」 |
| `fixtures_dir` | str | `""` | 评测 fixture 根目录（D10）。空＝本仓的 `eval_suite/fixtures` |
| `web_host` / `web_port` | str / int | `"127.0.0.1"` / `8091` | 可选覆盖（不在默认配置里）：深链与 Web 台探测使用的地址。Web 台换了端口而没设它，卡片上的深链会失效 |

**预检的语义（`agent_go orca precheck`，ADR-027 D6）**：六个「批跑进行中」判据（`pgrep -f run_agent.py`、
swe 会话空闲不到 15 分钟、引擎日志近 10 分钟有请求、swe-eval 的批状态／批锁／取样占位）任一成立即冻结；
再加评测 fixture 必须干净。**读不到的判据按「无法确认」处理，与冻结一样不放行**——上面四项位置留空时，
预检不会误判为通过。来源为 `orca:auto` 的运行在 `run` 内另加一条 Web 台可达。

第三个开关不在配置里：MCP 实例的环境变量 `AGENT_GO_MCP_EXPOSURE=full|readonly`（默认 `full`，
等于现状）。它不随 `orca.*` 变化——关掉整合不会把批准权放开。

**与 notify 的关系**：

- `notify.channels` 里的 `orca` 通道类型只用来挑事件（`events`，取值 `on_complete` / `on_failed` /
  `on_blocked` / `subtask_failed` / `on_gate`）；没配就全投。投影本身不依赖通知是否开启。
- 新增通知事件 `on_gate`（人工门：两道确认停靠的进入／解除／超时、评审待审、失败、阻断）。
  它只投给 `events` 里显式列了 `on_gate` 的通道；既有通道的默认事件集不变。
- command 配方新增变量：`gate_kind`、`gate_phase`、`deep_link`，以及 `{payload_file}`——一个临时
  文件路径，内容是出站信封 `projection/v1`（`schema_version`、`event`、`task_id`、`status`、
  `subtasks`、`gate{kind, since, deep_link}`、`duration_sec`、`cost_usd`、`preserved_worktrees`、
  `origin`、`seq`、`ts`），用完即删。

**command 配方样例（ORC-0：四个任务级事件）**——`notify.channels` 里加一条 command 通道，
`events` 列全四个任务级事件，完整信封经 `{payload_file}` 交给 webhook（内容不进命令行）：

```json
{"type": "command",
 "events": ["on_complete", "on_failed", "on_blocked", "subtask_failed"],
 "command": "curl -fsS -X POST -H 'Content-Type: application/json' --data-binary @{payload_file} https://hooks.example.internal/agent-go"}
```

要按事件区分动作，配多条通道各列一个事件，或在配方里用 `{event}` 分支。人工门事件（`on_gate`）
只投给显式列出它的通道；桌面弹窗加深链的样例：

```json
{"type": "command", "events": ["on_gate"],
 "command": "open "{deep_link}""}
```

变量只暴露系统生成的安全标量（`event`／`task_id`／`status`／`completed`／`total`／`failed`／
`blocked`／`duration_sec`／`cost_usd`／`message`／`gate_kind`／`gate_phase`／`deep_link`／
`payload_file`）；`failure_reason` 等 LLM 输出不进命令行（防注入），要看全文读 `{payload_file}`。

**环境变量**：

| 变量 | 取值 | 作用 |
|---|---|---|
| `AGENT_GO_ORIGIN` | `orca:auto:<run_id>` / `orca:submit` / `orca:mcp` | 来源标记。`run` 启动时写进 `meta.json` 的 `origin`（`{system, mode, run_id, initiator, received_at}`），并作为责任登记的 `initiator`；子进程继承。不超过 128 字符、字符集 `[A-Za-z0-9._:-]`，不合法则不写并告警。未设置时这些键都不出现 |
| `AGENT_GO_MCP_EXPOSURE` | `full`（默认）/ `readonly` | MCP 实例的暴露面。`readonly` 下：`cancel_task` 与 `review_task` 的 `approve`、`acceptance_review` 不可用；`run_task` 强制 `confirm_mode=web`；驳回与要求修改仍可用 |

**批准守卫（ADR-027 D4，防误用，不防对抗）**：任何经 MCP 中转、或带 Orca 来源标记的调用都不能让
人工门通过。CLI 的 `review --approve` 与 `merge` 在带 Orca 来源标记的进程里被拒（`EX_USAGE`）；
`orca.enabled` 或 `orca.inbound_enabled` 为 true 时，Web 台的写操作必须带 admin token，没配则
写操作返回 403，只读不受影响。

---

## 21d. `asset_supply`（跨仓资产供给参考，ADR-024 / I-7，默认关）

swe-eval 按 D9 hub 文件路径约定产出三件套投影：`results/quality/wiki-export/wiki-cards.jsonl`（知识卡投影，出口三检后）、`results/quality/typology.json`（`typology/v1`）、`meta/patterns/registry.yaml`（`pattern-registry/v1`）。`enabled=true` 时 executor 在 TASK.md「实例历史卡」后注入「## 供给参考」段：实例分型提示＋`status==validated` 过程模式＋`approved ∧ 非 stale ∧ facet 匹配`的知识卡指针（**卡正文不跨仓**）。facet 由 Spec 顶部元数据 `supply_facets: 安全, owasp-agentic-2026` 声明（未声明 = 不做 facet 过滤）。全链 fail-open（未启用/路径缺失/坏行/PyYAML 缺失 → 对应段省略，绝不阻断任务）；`enabled=false`（默认）时零 IO 零注入。详见 [ADR-024](adr/ADR-024-跨仓资产供给-asset-supply-消费.md)。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 总开关（默认关；**不随 spec 自动启用**——治理门显式 opt-in） |
| `wiki_export` | str | `""` | swe-eval `results/quality/wiki-export/wiki-cards.jsonl` 绝对路径；空=不渲染知识卡段 |
| `typology` | str | `""` | swe-eval `results/quality/typology.json` 绝对路径；空=不渲染分型段 |
| `patterns` | str | `""` | swe-eval `meta/patterns/registry.yaml` 绝对路径；需 PyYAML（dev 依赖），缺失时跳过模式段 |
| `max_cards` | int | `10` | 知识卡渲染上限 |
| `max_patterns` | int | `5` | validated 模式渲染上限 |

---

## 21e. `architecture`（架构契约消费，ADR-028 / B 段，默认关）

读取 archmeta 导出的 `arch_contract/v1` JSON（principles / target_states / transitions / debts / building_blocks / assembly_rules / architecture_constraints / checklist / version / source_hash），将**只读**架构约束、设计准入检查单（DEG）与相关 ABB 摘要注入 planner（spec_context）、architecture_review、deep review、readonly review 与 worker TASK.md；不改变架构决策权（仍归人/目标仓 ADR），不写 archmeta。默认关、全链 fail-open；`mode=blocking` 时为确定性交付门（契约不可用或 `require_review` 未获 approved 时阻断）。任务 meta 记录 `arch_contract_hash` / `arch_contract_version` / `architecture_contract`。详见 ADR-028（内部 ADR，公开树不随附）。

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enabled` | bool | `false` | 总开关（默认关；不随 spec 自动启用） |
| `arch_contract_path` | str | `""` | `arch_contract/v1` JSON 路径（空 = 尝试 Task Spec `arch_contract:` / task meta） |
| `mode` | str | `"advisory"` | `advisory`=只注入+记录；`blocking`=契约不可用/审查未通过时交付门阻断 |
| `require_review` | bool | `false` | blocking 模式下是否要求 `architecture_review.decision == approved` |
| `max_constraints` | int | `20` | 注入架构约束上限 |
| `max_checklist` | int | `12` | 注入 DEG 检查项上限 |
| `max_abb` | int | `8` | 注入相关 ABB 摘要上限 |
| `max_context_chars` | int | `6000` | 架构上下文最大字符数（超限截断） |

---

## reservation 算法

仅 `budget_mode=strict` 且 `cost_control.enabled=true` 时生效。

```
reservation_per_subtask = per_subtask_budget_usd[difficulty] × subtask_multiplier
```

在 wave 调度前执行：
1. 计算预算池：`pool = max_budget_usd OR Σ(per_subtask_budget × multiplier)`（全量 plan）
2. 计算可用额度：`available = pool - 已花费`（从 `metering.jsonl` 累计）
3. 逐子任务扣减：`reservation ≤ available` 则 admit 并 `available -= reservation`；否则 blocked
4. Blocked 子任务：`status=blocked`, `kill_reason=over_budget_l3`, `blocked_by=["cost_control"]`

reservation 是并发启动的安全网，实际成本仍由 L3 在下一 wave 复核。

---

## 配置加载语义

- 配置文件不存在 → 自动创建，使用 `DEFAULT_CONFIG` 深拷贝
- 配置文件存在 → 与 `DEFAULT_CONFIG` **浅合并**（顶层 key 覆盖，嵌套字段不递归合并）
- `${VAR_NAME}` → 从环境变量解析
- `AGENT_GO_API_KEY` 环境变量 > `plan_api.api_key`

> **注意**：浅合并意味着如果用户配置中写了 `"cost_control": {"max_budget_usd": 1.0}`，则 `per_subtask_budget_usd`、`subtask_multiplier` 等其他字段会丢失（回退到默认）。如需覆盖部分字段，需要在用户配置中写出完整的嵌套结构。
