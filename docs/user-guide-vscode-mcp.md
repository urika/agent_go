# 用户指南：在 VSCode 里通过 MCP 驱动 agent_go

> 版本：v1.0（2026-10-28）｜适用：agent_go MCP HTTP 服务（`mcp_http.py`，Streamable HTTP + SSE）
> 前置：agent_go ≥ 含 `mcp_http.py` 的版本；VSCode ≥ 1.95（Copilot agent mode / 任意 MCP 客户端扩展）

## 0. 这份指南解决什么

VSCode 里的编码智能体（GitHub Copilot agent mode、Claude Code 插件、Cline、Continue 等任何
支持 MCP 的 agent）可以连接本机运行的 agent_go MCP 服务，把 agent_go 当作**结构化批量交付后端**：
IDE 里的 agent 负责"听懂你的意图"，agent_go 负责"计划→隔离执行→验收→报告"的工程闭环。

分工一句话：**IDE agent = 交互入口；agent_go = 交付引擎**（规格驱动、工单制、带治理审计）。

## 1. 启动 agent_go MCP 服务

```bash
# 最小启动（仅本地回环）
agent_go mcp --http --host 127.0.0.1 --port 8090

# 推荐：配置仓库白名单 + 鉴权 token
export AGENT_GO_MCP_ALLOWED_REPOS="/Users/jinsongwang/workspace/agent_go:/Users/jinsongwang/APP/swe-eval"
export AGENT_GO_MCP_HTTP_TOKEN="$(openssl rand -hex 16)"   # 记下这个值，VSCode 配置要用
agent_go mcp --http --host 127.0.0.1 --port 8090
```

- 传输：`POST /mcp`（JSON-RPC）＋ `GET /mcp`（SSE 通知流）＋ `GET /health`
- **仓库白名单**：`AGENT_GO_MCP_ALLOWED_REPOS`（冒号分隔绝对路径）；不在名单内的 `run_task` 会被
  `AGENT_GO_REPO_INVALID` 拒绝——这是安全边界，不要为图省事设成 `/`
- 鉴权：`AGENT_GO_MCP_HTTP_TOKEN` 启用 Bearer token；不设则仅本机裸奔（单机可接受，局域网部署必须设）
- 健康检查：`curl http://127.0.0.1:8090/health`

## 2. VSCode 侧连接配置

### 2.1 GitHub Copilot agent mode（原生 MCP 客户端）

工作区根目录放 `.vscode/mcp.json`（可参考本仓库 `integrations/vscode-agent-go/.vscode/mcp.json`）：

```json
{
  "servers": {
    "agent-go": {
      "type": "http",
      "url": "http://127.0.0.1:8090/mcp",
      "headers": { "Authorization": "Bearer <你的token>" }
    }
  }
}
```

保存后 Copilot agent mode 面板会出现 agent_go 工具集（首次需点 Start）。之后在 agent 对话里即可：

> 「把 issue #42 的修复交给 agent_go：repo 用当前工作区，启用验收测试管线，跑完给我 diff 摘要」

Copilot 会依次调用 `run_task(repo, task, accept_tests=true)` → `inspect_task` 轮询 →
`review_task(analyze)` 出 per-file diff 摘要 → 把结果读给你。

### 2.2 Claude Code（VSCode 插件形态）

`~/.claude.json` 或项目 `.mcp.json`：

```json
{
  "mcpServers": {
    "agent-go": {
      "type": "http",
      "url": "http://127.0.0.1:8090/mcp",
      "headers": { "Authorization": "Bearer <你的token>" }
    }
  }
}
```

### 2.3 Cline / Continue 等扩展

均支持 HTTP MCP server，填同一 URL + header 即可（Cline 在 MCP Servers 面板 → Remote Server）。

## 3. 工具面速查（IDE agent 能驱动什么）

**Tools（7，2026-10-28 实测 `tools/list`）**：

| 工具 | 用途 | 只读 |
|---|---|---|
| `run_task` | 提交结构化工程任务（LLM 出 Plan→拆子任务→worktree 隔离并发→验证重试→报告）；`accept_tests=true` 直通 spec-to-test 验收管线（ADR-012）；`confirm_mode="web"` 停在 Plan 人审门 | 否 |
| `resume_task` | 断点续跑 | 否 |
| `inspect_task` | 进度/子任务/成本/日志尾，运行中可任意轮询 | 是 |
| `review_task` | analyze（diff 摘要）/ approve / reject / acceptance_review（人审回执） | 否 |
| `governance_task` | SDD 治理报告：traceability_matrix、架构符合性 | 是 |
| `list_tasks` | 任务概要列表（状态过滤+分页） | 是 |
| `cancel_task` | 取消（不可逆；confirm=true 走 sampling 向宿主确认） | 否 |

**Prompts（3，SOP 流程模板，引导宿主 agent 按规程走）**：`diagnose_failure`（失败诊断流程）、
`review_and_decide`（审查→决策）、`resume_or_restart`（续跑或重跑决策）。

**Resources（7）**：Task List / Task Summary / Latest Plan / Metering Data / Recent Log /
Review Status / Acceptance Tests。

⚠️ **客户端兼容性注记（2026-10-28 实测）**：`tools/call` 的结构化载荷**直接位于 result 顶层**
（无标准 `content[]` 包裹、无 `structuredContent` 包装）——对 MCP 规范的偏差。第三方客户端
（含本仓 `integrations/vscode-agent-go/mcpClient.js`）已做三形态兼容；正式客户端接入前建议
先跑一次 `tools/call` 核对形态，或推动服务端回归标准包裹（issue 待提）。

**典型安全姿势**：IDE agent 默认只用只读工具（list/inspect/governance）；写类工具（run/cancel/review approve）
建议在 Copilot 的工具确认开着（默认开）的状态下使用，且 `run_task` 的 repo 必须在白名单内。

## 4. 成本与代理约束（本机现状须知）

- worker 后端 `claude-*` 指向 `http://localhost:4000`（anthropic_proxy）。**该代理与 swe-eval 在飞批次共用
  单 worker（PROXY_MAX_CONCURRENT=1）**：批期提交任务会排队（est_wait 悲观，实测可能等 1-2 个批 run 周期）。
  批期建议：只提交不紧急的小任务，或等批收官空窗。
- 云通道（planner=bigmodel.cn / evaluator=z.ai）不占本地代理；纯云任务不受批期影响。
- 成本参考：锦标赛实测 opencode 臂 $0.0041/AD、M3 真实仓库 $0.017/任务。

## 5. 薄扩展开箱即用（可选）

`integrations/vscode-agent-go/` 是一个零依赖薄扩展（状态栏任务计数 + 选区一键提交 + 进度跟踪），
也是"用 agent_go 开发 VSCode 扩展"能力验证的产物与场景包模板。安装：

```bash
cd integrations/vscode-agent-go
code --install-extension $(find . -name "*.vsix" -maxdepth 1)  # 若已打包
# 或开发模式：软链到 ~/.vscode/extensions/ 后重载窗口
```

不做扩展也可以——纯 MCP 路径（第 2 节）已经覆盖全部能力，扩展只是交互糖。

## 6. 验证清单（本指南随附验证记录）

| # | 验证项 | 状态 |
|---|---|---|
| V1 | MCP HTTP 服务可启动、/health 200 | ✅ 2026-10-28 |
| V2 | initialize 握手（protocolVersion 协商） | ✅ 2026-10-28 |
| V3 | tools/list 返回 7 工具 + 7 资源 + 3 prompts | ✅ 2026-10-28 |
| V4 | list_tasks 真实数据返回（total=225） | ✅ 2026-10-28 |
| V5 | inspect_task 历史任务返回结构化状态（ACCEPTED_DELIVERY 单） | ✅ 2026-10-28 |
| V6 | 第三方客户端（本仓 mcpClient.js，8 例单测 + 真服务互操作） | ✅ 2026-10-28 |
| V7 | run_task 真实任务（含 worker 全流程） | ⏳ 批期后空窗（worker 后端与在飞批共用 localhost:4000 单 worker 代理，批期避让） |

## 7. 故障排查

| 症状 | 原因与处置 |
|---|---|
| Copilot 看不到 agent-go 工具 | `.vscode/mcp.json` 未 Start；或 URL 写成 `/` 未带 `/mcp` 路径 |
| `AGENT_GO_REPO_INVALID` | repo 不在 `AGENT_GO_MCP_ALLOWED_REPOS`，用绝对路径更新白名单后重启服务 |
| 401 | token 不匹配：服务端 `AGENT_GO_MCP_HTTP_TOKEN` 与客户端 header 不一致 |
| run_task 长时间排队 | 见第 4 节代理共用约束；`inspect_task` 看排队状态，或换云通道后端 |
| SSE 收不到进度通知 | 中间代理缓冲 SSE；本机回环不受影响 |
