# 规格：agent_go VSCode 桥接扩展（v0.1）

> 本规格即 SDD 工单的 spec 侧输入（验收标准逐条可测）；
> 验收测试管线（spec-to-test，ADR-012）从本文件生成/核对验收件。
> 2026-10-28 由 swe-eval 会话按「用 agent_go 开发 VSCode 扩展」dogfood 计划起草。

## 1. 问题与目标

agent_go 的交互面是 CLI + Web 看板；开发者日常驻留在 VSCode。目标：**不离开编辑器**
即可（a）感知 agent_go 任务队列状态；（b）把当前工作区的选区/意图一键转为结构化工单；
（c）跟踪单张工单的执行与验收。

非目标：不做完整 IDE 集成（MCP 直连路径已覆盖全部能力，本扩展是交互糖）；
不做多租户/远程（单机 MCP，127.0.0.1）。

## 2. 用户故事

- US-1 作为开发者，我想在状态栏看到 agent_go 运行中任务数，点开看队列——不切窗口。
- US-2 作为开发者，我想选中一段代码、输入一句意图，就变成 agent_go 工单（选区作为上下文附带）。
- US-3 作为开发者，我想点开一张工单看到进度/子任务/成本/日志尾。
- US-4 作为运维者，我想默认**不**轮询 MCP 服务（共享部署礼貌），需要时显式开启。

## 3. 验收标准（AC 与验证映射）

| # | 验收标准 | 验证方式 | 状态 |
|---|---|---|---|
| AC-1 | MCP 客户端完成 initialize 握手（protocolVersion 协商、session id 捕获与回传、通知无 id） | `test/mcpClient.test.js`（6 例，node --test） | ✅ |
| AC-2 | 状态栏显示运行中任务计数，服务不可达显示降态不抛异常 | 人工（VSCode 运行时）；逻辑层经 AC-1 客户端间接覆盖 | ✅逻辑/⏳UI |
| AC-3 | `agent-go.submitSelection`：无工作区/无编辑器 fail-loud；有选区时作为附加上下文提交 `run_task(repo=工作区根, accept_tests=true)` | 人工（VSCode 运行时） | ⏳UI |
| AC-4 | 队列 QuickPick 选择任务行可打开详情（inspect_task 含日志尾 30 行） | 人工（VSCode 运行时） | ⏳UI |
| AC-5 | 轮询默认关闭（pollIntervalSec=0），togglePolling 可开/停 | 配置默认值断言（package.json manifest） | ✅ |
| AC-6 | 零 npm 依赖：`npm ls --all` 空树；manifest 可解析且 engine ≥1.85 | 部署脚本断言 | ✅ |

## 4. 约束

- 纯 JS 无构建步（extension.js/mcpClient.js），Node ≥18（fetch 内置）；不引入 vscode-test
  electron 重验证链（那是二阶段 T2 的事，见提案）。
- 全部能力走 MCP 协议面，扩展不含任何 agent_go 私有 API 直调。
- 默认配置对共享服务礼貌：轮询默认 0；run_task 永远异步（wait=false）。

## 5. 已知边界（诚实清单）

- UI 层三条 AC（AC-2/3/4 交互面）需 VSCode 运行时人工验收——本批验证完成协议/逻辑面
  （AC-1/5/6）+ 真实服务互操作（V2-V6，见 user-guide §6 验证清单）；
- run_task 全流程（worker 侧）批期避让未跑，恢复窗口见提案验证计划。
