# agent_go VSCode Bridge（薄扩展）

状态栏任务队列 + 选区一键提交工单。全部能力走 agent_go MCP 协议面
（见 `docs/user-guide-vscode-mcp.md`），零 npm 依赖、纯 JS 无构建步。

## 快速开始（开发模式加载）

```bash
# 1. 起 agent_go MCP 服务
agent_go mcp --http --port 8090

# 2. 以扩展开发模式挂载
ln -s "$(pwd)/integrations/vscode-agent-go" ~/.vscode/extensions/agent-go-vscode
# VSCode 里 "Developer: Reload Window"

# 3. 单测（无需 VSCode）
node --test integrations/vscode-agent-go/test/
```

命令面板新增：`agent_go: Submit Selection as Work Order` 等 4 条；设置搜 `agentGo`。

规格与验收：`spec.md`（AC-1..AC-6）。
