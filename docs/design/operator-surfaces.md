# agent_go 人工与 Agent 操作面

> 更新日期：2026-11-20（对照 `web_*` / `rbac.py` / `mcp_server.py` / `cli.py` 实现 review 后重写）
> 定位：回答「除了 LLM 自行驱动，人如何操作 agent_go」。三个面：Web 操作台、MCP 服务面、CLI。
> 相关：[functional-architecture.md](functional-architecture.md)（人工例外点）、
> [mcp-server-interface-design.md](mcp-server-interface-design.md)（协议细节）、
> [web-console-full-ops-design.md](web-console-full-ops-design.md)（Web 设计）、
> [cli-commands.md](cli-commands.md)（命令全集）。

## 0. 总览

| 面 | 使用者 | 入口 | 能做什么 | 明确不能做什么 |
|---|---|---|---|---|
| Web 操作台 | 人（浏览器） | `agent_go web [--port 8091]` | 观测、启动/恢复/取消、Plan 确认、验收测试人审、审查决策、merge/PR、看板、配置中心 | 不直接改代码；不支持批量清理 UI；写操作受角色限制 |
| MCP 服务面 | 外部 Agent/宿主 | `agent_go mcp`（stdio）或 `mcp --http` | 7 个工具覆盖任务全生命周期 + 7 Resources + 3 Prompts | 不暴露完整 CLI；工具面封闭（新能力走 Resource 或扩 action） |
| CLI | 人 / 脚本 | `agent_go <cmd>` | 全部能力，含 Web/MCP 未覆盖的批量与运维命令 | merge 无交互提示，调用命令本身即审批 |
| Orca 卡片（投影面，默认关） | 人（Orca 桌面） | 仓库主检出卡片的评论／看板状态／未读 | 看到任务停靠、失败、待评审，经评论里的深链回到 Web 台处理 | 不能在 Orca 里批准；不是状态来源；agent_go 不读它（ADR-027） |
| Orca 接管现场（默认关） | 人（Orca 桌面 + 自己的终端） | `agent_go orca adopt` 打印的 `orca agent launch` 命令 | 在失败子任务的 worktree 里让 Orca 拉起的会话修（用你自己的 Claude 配置），修完 `agent_go resume` 续跑 | agent_go 不替人拉起、不合并、不把修复当验收；`.adopted` 任务 clean 跳过，先 `orca release`（ADR-027 D7）；详见 [Orca 接管手册](orca-adoption-handbook.md) |

**人工例外点只有三个**：Plan 确认（`plan_confirm`）、失败审查（`failure_review`）、merge 决策（`merge`）。
定义见 `responsibility_registry.HUMAN_EXCEPTION_ENDPOINTS`，可用 `agent_go registry <task>` 查询。

## 1. Web 操作台（人工面）

启动与鉴权：

```bash
agent_go web                                  # 默认 127.0.0.1:8091；无 token = open（等同 admin）
agent_go web --token <ADMIN> --viewer-token <VIEWER>
```

- 传输：stdlib `ThreadingHTTPServer` + 单文件 SPA；无外部前端依赖。
- 两种身份模式（`web.identity_mode`）：
  - `token`（默认）：`--token` = admin，`--viewer-token` = viewer；未配置 token 时视为 open/admin（**默认姿态是开放的，只绑回环**）。
  - `trusted_header`（ADR-016，opt-in）：反向代理注入 `X-Trusted-User` / `X-Trusted-Role`，由 `rbac.py` 判权。
- RBAC 四角色（`rbac.ROLE_PERMISSIONS`）：

| 角色 | 权限 | 典型能力 |
|---|---|---|
| `admin` | 全部 | 配置写入、看板写、PR、备注、洞察生成、删除/清理 |
| `operator` | read / run / resume / cancel / clean / review.view | 启动与处置任务，不能确认 Plan、不能做审查决策、不能 merge |
| `approver` | operator + confirm + review.decide + merge | 承担三个人工门 |
| `viewer` | read | 只读 GET |

路由分组（前缀 `/api`，实现见 `web_handler.py` / `web_ops.py` / `web_kanban.py` / `web_data.py`）：

| 用途 | 代表端点 |
|---|---|
| 任务观测 | `GET /api/tasks`、`/api/tasks/<id>`、`/<sub>/detail`、`/log`、`/metering`、`/replay`、`/plan`、`/trajectory`、`/worktree-diff`、`/delivery-diff` |
| 交付与审查 | `GET /api/tasks/<id>/review`、`/merge-preview`、`/deviation`；`POST /review`、`/review/decision`、`/merge`、`/pr` |
| 生命周期 | `POST /api/tasks/run`、`/<id>/resume`、`/<id>/cancel`、`/clean-old`；`DELETE /api/tasks/<id>` |
| Plan 确认 | `GET /api/tasks/<id>/pending-confirmation`；`POST /api/tasks/<id>/confirm` |
| 验收测试（ADR-012） | `GET /api/tasks/<id>/acceptance`（只读）；人审回执随 `confirm` 提交 |
| 看板 | `GET /api/kanban`、`/classification-stats`、`/cost-quality`、`/deps-graph`（依赖图数据，viewer 可读）；`POST /api/kanban/cards…`（建卡/移动/归档/派发/审批/降级建议/导入 spec/拆解） |
| 配置中心 | `GET /api/config`、`/profiles`、`/health`；`PUT /api/config`（8 个白名单字段）；`POST /api/profile/{local,cloud,activate}` |
| 知识与洞察 | `GET /api/knowledge`、`/catalog`、`/insights`、`/bench-*`、`/audit`、`/decisions`（全部只读） |
| 实时刷新 | `GET /api/events?interval=5`（SSE，mtime 签名变化才推 `refresh`） |

人工门的交互：

- **Plan 确认**：任务需以 `confirm_mode=web` 启动（UI 下拉或看板 `automation=manual`）。子进程写
  `pending_confirmation.json` 并阻塞轮询 `confirmation_decision.json`（2s，默认 1800s 超时自动取消）。
  UI 按钮：`Y` 确认 / `R` 重新生成 / `N` 取消；验收测试草稿在同一屏内可编辑或跳过。
- **审查决策**：`POST /review/decision`，动作 `approve|reject|changes-requested`，写
  `review_decision.json` + `review_history.jsonl`，并记审计。
- **merge**：先 `merge-preview` 检查冲突与 PR 互斥；再两步确认（分支信息 → 是否 push）；服务端 409 保护任务锁。

安全与边界：

- 写入 body 上限 64 KiB；任务/子任务/卡片 ID 正则校验防路径穿越。
- 无 token 时 `open` 视为 admin——生产/多人环境必须显式配置 token 或 trusted_header。
- viewer 的写请求返回 403（前端只在 401 时重新提示 token）。
- 只读面：知识、目录、审计、决策、存储、总览、成本、模型、洞察、bench 及验收面板。
- 未接入 UI 的操作：`clean-old` 端点存在但无按钮（用 `agent_go clean`）；`kanban batch` 仅 CLI。

## 2. MCP 服务面（Agent 面）

启动：

```bash
agent_go mcp                                   # stdio（宿主启动子进程）
agent_go mcp --http --host 127.0.0.1 --port 8090
```

- stdio：NDJSON JSON-RPC 2.0，协议 `2024-11-05`；能力 `tools/resources/prompts`。
- HTTP：`POST /mcp`（同步等待）+ `GET /mcp`（SSE）+ `/health`；Bearer 鉴权来自
  `AGENT_GO_MCP_HTTP_TOKEN`，未配置即无鉴权。
- 沙箱：`AGENT_GO_MCP_ALLOWED_REPOS`（glob allowlist，缺省仅 server cwd）与
  `AGENT_GO_MCP_MAX_CONCURRENT`（默认 3）。这是唯一安全边界，默认收紧。
- 每个工具调用都会 spawn `python -m agent_go --json <cmd> … --yes` 子进程，任务不随 MCP 会话退出而终止。
- 批准守卫（ADR-027 D4）：启动环境 `AGENT_GO_MCP_EXPOSURE=readonly` 的实例裁到动作——`cancel_task`
  与 `review_task` 的 `approve`、`acceptance_review` 返回 `AGENT_GO_MCP_READONLY`；`run_task` 强制
  `confirm_mode=web`（实际停在 Plan 门）；驳回与要求修改仍可用。默认 `full`，等于现状。

工具面（**封闭 7 件**，`tests/test_mcp_server.py` 断言名称与数量）：

| 工具 | 用途 |
|---|---|
| `run_task` | 创建并执行任务；`wait`、`parallel`、`confirm_mode=auto\|web`、`accept_tests` |
| `resume_task` | 从断点续跑 paused/interrupted 任务 |
| `inspect_task` | 只读状态、成本、子任务、保留现场、日志尾部 |
| `review_task` | `analyze` / `approve` / `reject` / `changes_requested` / `acceptance`（读）/ `acceptance_review`（Plan 门回执） |
| `governance_task` | 只读追踪矩阵与架构合规报告 |
| `list_tasks` | 带状态过滤的分页列表 |
| `cancel_task` | 终止任务；`confirm=true` 时先经宿主 sampling 询问 |

Resources（7）：`tasks/list`、`tasks/{id}/{summary,plan,metering,log/recent,review,acceptance}`。
Prompts（3）：`diagnose_failure`、`review_and_decide`、`resume_or_restart`。

消费侧（agent_go 作为 MCP client）：

- `mcp_servers` 配置外部 server；工具命名 `mcp__{server}__{tool}`。
- 默认 `mcp_client.tool_mode=proxy`：只注入一个 `mcp__proxy`（list/describe/call），避免 schema 膨胀。
- 外部默认全关（示例里的 playwright `enabled=false`）；连接失败降级 warning，不阻断 pipeline。

## 3. CLI（人 + 脚本）

按用途分组（完整参数见 [cli-commands.md](cli-commands.md)）：

- 任务：`run` / `resume` / `inspect` / `status` / `list` / `show` / `report`
- 交付：`review` / `pr` / `merge`
- 规格：`spec template|validate|check|revise`
- 治理与反馈：`governance` / `deviation`（含 `resolve`）/ `problems` / `trust` / `registry` / `audit-export`
- 编排：`kanban`（`batch` 默认 dry-run，`--yes` 才执行）/ `triggers`
- 运维：`clean` / `recover` / `migrate` / `replay` / `checkpoint` / `plan-history` / `plan-diff`
- 模型与配置：`model`（P0 只读）/ `models` / `config` / `router`
- 评测：`eval …`
- 服务：`web` / `mcp`
- Orca（ADR-027，默认关）：出站 `orca project`（重放卡片字段）／`orca metrics`（三项度量）／`orca smoke`（命令面冒烟，只读）；入站与接管 `orca precheck`（冻结预检，可作 automation 的 `--precheck`）／`orca submit`（通道一：预检后建 `automation=manual` 的卡，由人在看板派发）／`orca adopt`／`orca release`（接管现场与解除在用标记）／`orca template`／`orca selfcheck`（通道二的环境模板与启动自检）
- 扩展：`commands/` 插件自动注册（ADR-021）

人机在环节制：

| 开关 | 行为 |
|---|---|
| `--yes/-y` | 跳过 Plan/子任务/验证确认（headless） |
| `--confirm-mode web` | 停在 Plan 门，等浏览器提交回执（headless/MCP 下唯一保留人工的方式） |
| `--interactive` | TUI 监控 |
| `--step-confirm` | 每个 DAG 波次前暂停（Enter 继续 / s 跳过 / q 暂停） |
| `--spec-mode anchored` | 启用 Spec-Anchored 门（逐 AC 证据 + 不可变快照） |
| `--force` | 跳过 Spec 准入，并强制 `spec_mode=off` |

## 4. 看板全流程覆盖（建卡 → 拆解 → 派发 → 执行验证 → 回流）

| 步骤 | Web 操作台 | CLI | MCP |
|---|---|---|---|
| 建卡 | ✅ UI 建卡 / 拖拽 / 编辑 | ✅ `kanban import-spec`；`kanban decompose --auto-create` 自动建卡 | ❌ 无看板工具 |
| 需求拆解 | ✅ 看板工具栏「🧩 拆解需求」→ `POST /api/kanban/decompose`（LLM → 功能单元 → Task Spec 到 `~/.agent_go/specs/`，可选建卡） | ✅ `kanban decompose -r/--file`（与 Web 共用 `requirement_decompose`） | ❌ |
| 派发 | ✅ 单卡派发；`automation=manual` 强制 `confirm_mode=web` | ✅ `kanban batch --cards c1,c2` / `--stage implementation`（串行，默认 dry-run，`--yes` 才跑） | ❌ 无卡片关联；`run_task` 只跑任务 |
| 执行 + 验证 | ✅ 子进程 `agent_go run` → Plan/拆解/worktree/verify/retry | ✅ 同左（batch 逐张调用 run，透传 `--spec`） | ✅ `run_task`（可选 `spec_path` → `--spec`）→ 同一 pipeline |
| 回流 | ✅ `on_exit`：`DELIVERY_READY/ACCEPTED_DELIVERY` → operations；失败留 implementation 并通知 | ✅ 成功 `dispatch_card → operations`；失败仅 `link_task` 留存 | ❌ 无看板状态 |

**结论**：

- **Web**：五步齐备（拆解入口已补进看板工具栏）。
- **CLI**：五步齐备（`decompose` 新增；batch 已透传 `--spec`）。
- **MCP**：只覆盖「执行验证」。工具面封闭 7 件，不参与看板；但 `run_task` 已支持
  `spec_path` → `--spec`，因此 Agent 面可以使用 Task Spec 与 Spec-Anchored 准入。

**边界说明**：看板状态（建卡/派发/回流）是编排层的职责，MCP 不扩工具去改看板；
需要全流程编排时走 Web 或 CLI。

## 5. 本次 review 发现并修正的文档漂移

| # | 漂移 | 处置 |
|---|---|---|
| 1 | `spec.md` 把 Web 描述为「只读 Web 观察平台」「只读全 GET」 | 已改为「观测 + 处置」，补角色、写端点、确认协议 |
| 2 | `spec.md` 只写 `serve_web(host, port, token)`，漏 viewer token / identity_mode / RBAC 四角色 | 已补 |
| 3 | `mcp-server-interface-design.md` 验收章节写「6 个工具」 | 已改为 7（含 `governance_task`） |
| 4 | `cli-commands.md` Web 段只有 `--token`，缺 `--viewer-token`、`spec check/revise`、`deviation resolve` | 已补 |
| 5 | CLI `kanban batch` 不传卡片 `spec_path`，拆解产物进不了执行链 | 已修：`run_batch` 追加 `--spec`（存在时），补 2 例测试 |
| 6 | 需求拆解只有 Web API；CLI 无命令、Web 无按钮；MCP 不能传 Task Spec | 已补：共用 `requirement_decompose`；新增 CLI `kanban decompose`；看板工具栏「🧩 拆解需求」；MCP `run_task.spec_path` |

仍然成立的设计约束（非缺陷，但需知晓）：

- 无 token 的 Web 是 open/admin；只在回环绑定下安全。
- viewer 写操作返回 403，前端不会重新提示 token。
- `clean-old` 有端点无 UI；批量清理与 `kanban batch` 属 CLI。
- MCP 工具面封闭 7 件；新能力必须走 Resources 或扩既有 action，并同步更新测试断言。
