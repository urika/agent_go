# 企业落地审计与竞品调研（2026-10-26）

> 用途：阶段十六（ENT 组）与 PRD F-ENT 需求组的依据文档。来源＝2026-10-26 产品视角竞品调研（联网核验）+ 五能力域对接审计（基于代码实证）+ 多智能体组织理论讨论稿（本地：《多智能体组织与企业知识治理——讨论整理》，2026-10，基于 Prime Intellect《On the Nature of the Swarm》）。
> 性质：分析输入，不构成承诺。

## 1. 竞品格局要点（2026-10 联网核验）

- 品类成立：Gartner 2026 首发《Enterprise AI Coding Agents 魔力象限》（GitHub/OpenAI 均为 Leader）；市场约 $9.8–11B 年化（2026-04）。
- 头部读数：Devin（Cognition）$1B+ ARR、$48B 估值（2026-09 E 轮）、ACU 计量；Factory $1.5B 估值（2026-04）、客户 NVIDIA/Adobe/EY 等、定位 5000+ 工程师组织；Copilot 5000 万用户（2026-07）、coding agent 仅 GitHub.com 云端（GHES 架构性不支持）；Claude Enterprise SAML/OIDC+SCIM+审计+功能 kill switch；OpenHands Enterprise「Agent Control Plane」（2026-05）自托管 VPC。
- 信任缺口是行业共同摩擦：90% 开发者周活但仅 29% 完全信任 agent 产出（JetBrains/Uvik 2026）。
- 国内：Trae 企业版/灵码/CodeBuddy/文心快码以 IDE 型助手为主，私有化是标配卖点；编排级/交付级自治平台基本空缺。
- 定位结论：agent_go 对标且差异化 OpenHands Enterprise 赛道（治理密度更高、模型无关、$0.0041/AD 实测读数可辩护）；不与 Devin/Copilot 正面竞争。

## 2. 五能力域对接审计（代码实证）

| 能力域 | 内侧成熟度 | 企业侧 adapter | 判断 |
|---|---|---|---|
| 需求管理 | 高（Task Spec 门禁/plan-diff/看板/issue_link） | 缺（仅 GitHub Issues） | 补一个 Jira/GitLab adapter 即通 |
| 架构设计 | 中高（15 ADR/deviation/decision_log） | 缺 | 走 MCP 注入路线，不建集成 |
| 开发过程管理 | 高（例外点模型/governance 命令组） | 半缺 | 多用户化是阻塞项 |
| 质量管理 | 高（verify_chain/spec_test 冻结验收/cross_judge 同源隔离/holdout_sha 可复算） | 缺 | 验证链接企业扫描器最划算 |
| 数据管理和治理 | 最高（metering/events 轨迹三层关联/指标冻结/key_ref） | 缺产品面 | 做「导出+报表」即兑现存量资产 |

对接面四件已就位：MCP Server/Client、CLI JSON+退出码、Web API+双 token、文件契约（JSONL）。企业对接主要工程量在 adapter，不在改流水线。

## 3. 组织角色 → agent 映射（三层）

- 第一层·今天已可映射：developer（五臂 backend）/architect（只读）/reviewer（cross_judge）/tester（spec_test 冻结验收）。
- 第二层·补角色卡即可（不改核心）：需求分析 BA / 项目协调 PMO（看板升格）/ DevOps（pr/merge 执行、无最终决定权）/ 知识管家（元知识保鲜+复盘收割）。
- 第三层·不映射为 agent、映射为基础设施：审批官（例外点+额度表+needs_human 队列）、责任主体（责任注册表）、审计员（审计导出面）、安稳红线（验证过滤+ADR-011 两轴）。
- 理论依据（讨论稿第二章）：协调拓扑可涌现，问责拓扑必须设计；责任链必须终止于人类；四眼原则＝提议者≠批准者且批准者独立取数（cross_judge 已实现）。
- 核验修正：讨论稿假设的「常驻 agent 持续付费」成本模型在 agent_go 不成立——角色＝章程（JSON 角色卡）+记忆（文件层）+按需实例（worker），上下文不常驻，映射不受该成本模型约束。

## 4. 知识管理审计

- 已建成且领先：半衰期 dormant+suppressed 淘汰+复发重开（生命周期状态机）；知识有效性实证（knowledge_injected 落 id → A/B 三门槛判定）；葬礼回写；evidence_hash 不可变绑定。
- 事实账目（2026-10）：C4 A/B 已两轮（2026-08-21 smoke、2026-09-05 decision 双臂 29×2×2）均 **ROLLBACK**（ADR 0.914→0.983 升，但 $/AD +19.6% > 10% 容忍门；注入参与率 4~6/58 低）；`knowledge.enabled` 维持默认关；重约挂 T07 口径（2026-10-05 核账：problems 30 条、带解法 13 条，积累中）。
- 缺口：①无所有权模型（problem/decision 条目无 owner/有效期字段）②人读视图缺失（一源两视图只建了 agent 侧）③检索层天花板（token Jaccard，无语义检索——当前规模够用）④角色私有记忆层（全局池现状合理，角色体系扩展后再分）⑤problems.jsonl 单机单点（与多用户同根）。

## 5. 企业落地三档判定

1. 现在可用（零新开发）：单机/小团队私有化试点——L2 白名单三类任务（CI 修复/依赖升级/测试补全）× 既有门禁 × 成本报表。
2. 补 2–3 项 P0 可达（1–2 季度）：部门级（10–50 人）——需 ENT-1 身份+审计导出、ENT-4 工单 adapter（至少其一）、ENT-6 部署打包。
3. 明确不支持：组织级（500+ 工程师）铺开、跨企业 SaaS、强监管正式采购（无 SSO/租户/HA/合规认证；AD 46.9% 距 L2 门 AD≥95% 尚远）。

## 6. 缺口 → 需求映射

ENT-1 身份与多用户（SSO/RBAC/审计导出）｜ENT-2 责任注册表｜ENT-3 角色章程与扩展角色卡｜ENT-4 企业集成 adapter（工单+扫描器+MCP 注入）｜ENT-5 知识治理收口（owner 字段/人读视图/重约挂 T07）｜ENT-6 部署打包。
与阶段十五合流点：U5（决策门）＝问责层 agent 侧接口；U6（白名单试点）＝额度表+例外点的最小组织验证、首个可售场景包。

2026-10-26 补充（WorkBuddy 品类调研，见 §8）：ENT-4 扩**事件触发器**与**飞书/钉钉 IM 审批通道**；U6 扩**场景包产品化**。知识基础设施补充（wiki MCP，见 §9）：ENT-5 人读视图与收割通道的现成底座。

## 7. 竞品信息源

Gartner Enterprise AI Coding Agents Market Guide 2026；devin.ai/pricing；Cognition 2026-09 E 轮报道；factory.com/news（Factory 2.0）；GitHub Copilot Statistics 2026（secondtalent.com）；github.com/orgs/community/discussions/167952（GHES 不支持原因）；claude.com/solutions/enterprise；openhands.dev/enterprise（Agent Control Plane）；JetBrains Research AI Coding Agent Adoption 2026；Uvik AI Coding Assistant Statistics 2026；国内横评（东方财富号 2026-08、CSDN 2026-10、腾讯云开发者 2026-02）。

## 8. WorkBuddy 与企业智能体平台品类调研（2026-10-26 补充）

### 8.1 WorkBuddy 画像

腾讯 CodeBuddy 团队 2026 年推出的 AI Agent 办公工作台 + Enterprise 一站式平台（workbuddy.cn / codebuddy.cn/work）。核心事实：多 Agent 并行、多模态指令交付；**20+ 技能包、5 大模型自由切、Credits 计量（5000 起送）、"1 分钟配置即刻开工"**；Claw 桌面远程控制；自动化/定时任务；连接器；记忆功能；One ID Agent Suite 打通腾讯文档/网盘/乐享（创作→沉淀→复用）；飞书接入经 AAMP（@larktask/feishu-task-agent）——本地实证（~/APP/mem_sys/tools/aamp-workbuddy-lite-fix）：**智能体-Bot 绑定状态机**（pending→bound→ready、首次配对、幂等重配）、本地守护进程全生命周期命令（install/start/status/list/update）、ACP（Agent Client Protocol）就绪检查、按 agent 登录授权。

定位判别：WorkBuddy＝办公智能体（全职场、多模态、操控电脑）；agent_go＝交付编排层（工程师、git-first、可审计交付）——不同赛道，借鉴功能模式而非产品形态。钛媒体判断印证品类逻辑：快速起量靠企业生态集成而非模型能力。

### 8.2 企业 AI 转型功能需求清单 × agent_go 覆盖度

| 需求层 | 品类水位 | agent_go |
|---|---|---|
| 入口 | IM Bot 绑定标配（AAMP/钉钉 AI 助理） | Web 台✅；IM 入口缺 |
| 编排 | 画布+人审节点+**触发器/定时**标配 | DAG+例外点✅（领先）；触发器缺 |
| 知识 | RAG 管线+连接器目录+记忆标配 | wiki MCP 方案已论证🔶；problems 机制领先 |
| 复用 | **模板/技能包市场**、"1 分钟上手"标配 | spec template 有地基，产品化缺 |
| 治理 | 权限/SSO/审计/配额/私有化（选型首要标准） | 私有化/多模型/审计数据✅；身份/配额缺（ENT-1） |
| 信任 | 人审/评测/可观测普遍薄弱 | **全面领先**（例外点/门禁/holdout_sha） |

### 8.3 借鉴结论（变更门禁过滤后）

- **强借鉴三项**：①**场景包产品化**（U6 交付物）：L2 白名单三类封装为 spec 模板+worker 配置+门禁阈值+成本基线的一键场景包（"1 分钟可用"颗粒度）；②**事件触发器**（U2/ENT-4）：issue 创建/CI 失败/定时→自动建任务入看板队列（ADR-015 事件模型为地基）——无人值守的定义就是"不等人发起"；③**IM 审批入口**（ENT-4 中国变体）：三个例外点的审批经飞书/钉钉卡片（不是任务入口搬进 IM），AAMP 绑定状态机为参考实现；agent_go notify 多通道补 inbound 即可。
- **观察两项**：ACP（Agent Client Protocol，agent-客户端互操作标准化——挂 F-BACKEND-1 评估注记）；连接器目录+能力标签（可发现/可测试/带声明——并入 ENT-4 交付物）。
- **明确不借三项**：低代码画布（与 spec/plan 文本优先+git-first 冲突）；桌面操控/多模态办公（PRD 边界外，爆炸半径与额度表冲突）；通用记忆产品化（反向输出机会——problems 半衰期/葬礼/A-B 淘汰比品类严格一代）。

信息源：workbuddy.cn；codebuddy.cn/work；cloud.tencent.com/developer/article/2638189；feishu.cn/content/article/7651905073454304222；tmtpost.com/8113359；cn.chinadaily.com.cn（Agent Suite/One ID，2026-06）；cloudstudio.net/user-center（Buddy Academy 课程）；dify.ai；vellum.ai（Top 13，2026-03）；dataiku.com（2026-08）；rasa.com（2026-05）；cloudsufi.com（采购指南）；developer.aliyun.com/article/1749426（选型五维）；betteryeah.com（平台对比，2026-01）；developer.volcengine.com（2026-06）；爱分析榜单（2026-08，eet-china.com/mp/a520190.html）；help.aliyun.com（百炼×钉钉）。

## 9. 知识基础设施调研补充：wiki MCP（2026-10-26）

`urika/openclaw-wiki`（`~/APP/mem_sys/my_wiki/local-wiki`，路径半年三迁须钉绝对路径）：可审计策展知识库服务。服务面＝`wiki_mcp.py`（stdio MCP，只读三工具 wiki_search/read/list + wiki:// resources；"检索+原文不代答"、"资料非指令"）与 `wiki_qa.py`（:8090 HTTP：召回不拒答＋**锚点验证** path#L行@hash8＋**propose→token 复核→人 git commit** 受控写；人用面双闸门可拒答）。同 BM25 内核，语义层默认关；姊妹库 fin-wiki/game_wiki 三库分域。

对 agent_go 的三个用途（已论证）：①**立即可接**——`mcp_servers` 配置级接入 dogfood 路径（tool_filter 只读三工具），同时是 F-ENT-4 MCP 消费路线的首次实战验证；②**ENT-5 实现底座**——用 wiki-template 起 agent_go 运行时知识独立 vault（problems/decision 收割走 propose 通道），一源两视图（Obsidian 人读+MCP agent 读），不混入研究库；③**设计参照**——propose 复核（ENT-2 写入面范本）、锚点验证（holdout_sha 同族）、"资料非指令"（MCP client 注入红线）。

互补缺口：wiki 侧 156 source : 5 synthesis 收割短板 × agent_go 侧 problems 葬礼经验 13 条待出口——两个系统的缺口互为对方的解（收割通道＝知识管家角色首职）。边界：单机单人 127.0.0.1 与 agent_go 同信任域；企业化时与 ENT-1 同根。
