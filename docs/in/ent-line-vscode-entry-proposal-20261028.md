# 提案：ENT 线候选——VSCode 入口层（L3）最低成本落地

> 性质：提案 ≠ 变更（IIRS 纪律）。本文仅为提案包，采纳权在周闸门/PM。
> 日期：2026-10-28｜起草：swe-eval 会话（跨仓 dogfood 实证，见验证记录）
> 关联：docs/user-guide-vscode-mcp.md（落地件）、integrations/vscode-agent-go/（dogfood 产物）

## 一、信号引用（为什么现在提）

- **S-生态（外部调研，docs/research/ai-swe-ecosystem-industry-survey-20261027.md）**：
  入口层（AI IDE）是业界生态五层里竞争最白热化的一层（Cursor/Trae/Qoder 月活百万级）；
  agent_go 无 IDE 面，L3 为零。
- **S-协议（仓内一手）**：agent_go 已有标准 MCP HTTP/SSE 服务（mcp_http.py），
  2026-10-28 实测第三方客户端全协议互操作通过（V2-V6，真数据 225 任务可查）——
  入口层的"后端半边"已就绪，缺的只是 IDE 侧连接面。
- **S-dogfood（本提案落地过程本身）**：薄扩展 integrations/vscode-agent-go/
  由本会话按 SDD 流（spec→实现→8 例单测）产出并全部验证通过——「agent_go 开发
  VSCode 插件」能力验证为正，同时产物即入口层第一块砖。

## 二、提案内容（三个增量，按成本升序）

1. **接入指南**（已完成，随本提案入库）：docs/user-guide-vscode-mcp.md——Copilot
   agent mode / Claude Code / Cline 三种 MCP 客户端的连接配置、工具面速查、批期代理
   共用约束、故障排查。纯文档，零风险。
2. **薄扩展 v0.1**（已完成 dogfood，8 例单测 + 真服务互操作绿）：状态栏任务计数、
   选区一键提交（accept_tests 默认开）、队列 QuickPick、任务详情、轮询默认关。
   UI 交互面（AC-2/3/4）待 VSCode 运行时人工验收。
3. **tools/call 形态规范化**（新发现的技术债）：实测结构化载荷直接位于 result 顶层，
   偏离 MCP 规范（标准要求 content[] 包裹 + 可选 structuredContent）。建议立 issue
   修服务端，客户端已做三形态兼容过渡。

## 三、验证计划（采纳后）

- **V-1（已毕，作为基线证据）**：协议烟囱 V2-V6 全绿；单测 8/8；指南验证清单六项五绿一缓。
- **V-2（批期后空窗）**：run_task 真任务全流程——worker 后端与在飞批共用 localhost:4000
  单 worker 代理，批期避让。验收=微任务（~$0.004 级）经 MCP 提交→完成→review_task(analyze)
  出 diff 摘要。
- **V-3（反事实，若扩展代码改动）**：按 BR-4 T 期 transplant 重放同一工单改动前后对照；
  工程门=U6 口径（false-success≤2%、零 P0）。
- **V-4（UI 人工验收）**：VSCode 运行时跑 AC-2/3/4 三条交互面（15 分钟人工清单，
  附在扩展 README）。

## 四、回滚方案

- 指南/提案：文档，直接回滚无副作用。
- 扩展：未打包 vsix、未进 marketplace、未默认安装；删除 integrations/vscode-agent-go/
  目录即完全回滚。对 agent_go 主链路**零侵入**（纯客户端，全部走 MCP 协议面）。
- MCP 服务本身不动（mcp_http.py 为既有资产，本提案未改一行服务端代码）。

## 五、成本与风险

- 成本：本提案全部落地件已由起草会话完成（零新增工程预算）；后续维护面≈一个薄扩展 + 一份文档。
- 风险：①tools/call 形态偏差对第三方客户端的兼容负担（缓解：已兼容+issue）；②批期代理
  共用（缓解：指南 §4 已写明约束，扩展默认轮询关闭）；③UI 验收未毕（缓解：标注未验收项，
  不对外宣称 IDE 集成完成）。

## 六、建议决策

- [ ] 采纳 1+2（文档+扩展入库，ENT-8 候选占位）
- [ ] 立 issue：tools/call 形态规范化
- [ ] 排 V-2 空窗验证（fnf-probe-ab 批收官后）
