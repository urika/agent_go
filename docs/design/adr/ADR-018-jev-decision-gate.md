# ADR-018 Jev 决策门接入运行时（U5：权限批复/工具选择/needs_human）

> 状态：**Proposed**（2026-10-27 起草；决策人 owner 签署后转 Accepted——L2 需求 §10 O-5 归属：架构）
> **评审记录（2026-10-27，owner 会话内授权评审）**：设计评审**通过、接入面/fail-open/数据面就此冻结**（实现可按本 ADR 落地）；但按本 ADR 门禁 1 的自我绑定，**Accepted 状态在本 ADR 上有硬前置**＝M0.5 预试批重跑达标（H6/靶方差/对齐/粗规则四件事门+池含正类）——届时随 owner 签署转 Accepted，此前不因评审通过而变更状态、不开启影子实测、不据影子数据宣称结论。
> 依据：`docs/roadmap.md` §7.16 阶段十五 U5「Jev 决策门接入」（`proposed`（需 ADR）：权限批复/工具选择/`needs_human` → 人工队列；接入 runtime 属边界变更）
> 相关：[ADR-013 jev 离线复核外发边界](ADR-013-jev-offline-triage-egress.md)（决策 1/8）、[ADR-014 规则集执行面](ADR-014-rule-set-execution-plane.md)（影子两态参照）、[L2 有界无人值守需求草稿](../l2-bounded-unattended-requirements-20261015.md)（§0/§4/§8 U5/§10 O-5）

## 上下文

- **U5 要做什么**：把 jev 决策接入 agent_go 运行时三个决策点——①**不可逆操作权限批复**（worker 即将执行不可逆动作时的门控）；②**工具选择排序**（候选工具的注意力分配）；③**`needs_human` 升级判定**（何时把任务踢回人工队列）。决策层本体已在本机上线且冒烟全绿 [实测]：本地 RSI-Jev 服务（:8022，零外发）＋级联网关（:8023，本地优先、低置信可升级官方、官方失效降级本地）。
- **在 L2 中的位置**：L2 门禁五件套（L2 需求 §4）的第 ② 层「Jev 决策门（工具选择/权限门控/needs_human；:8023，profiles 按族）」；roadmap §7.16 变更门禁自答中 U5 治「权限审批」这一人工介入源。
- **为什么必须 ADR**：[ADR-013](ADR-013-jev-offline-triage-egress.md) 决策 8 预埋了本件——「若试点判 Go 且队列要并入 review 流程、或被任何自动化消费，须另开 ADR 并经信任指标/评审门，本 ADR 不预授权」。runtime 内新增一处自动调用点（即便只记录）＋新数据面＝边界变更，与 ADR-014 裁决规则集执行面同理。
- **诚实前提——当前证据不构成放行依据**：jev 试点 M0.5 两次止损（2026-10-05 代理争用、池零样本；2026-10-22 批 0/29 全灭＝当前代理后端 Qwen3.6 弱于基线，建池 10 条后机械门两项 FAIL：H6 对照正=0／粗规则命中率 100%，零调用消耗，fail-closed 实战有效；归档见 `~/.agent_go/jev/jev-review-jev-m05-pre2-20261022/README.md`）。**重跑条件**（满足其一）：①代理后端恢复产出异质失败的模型；②任一未来批含 ≥3 条 `files_changed>0` 的 failed 子任务。在此之前，jev 在 agent_go 侧**没有任何有效性读数**——JEP-1 与试点口径均属离线复核排序场景，不可外推到 runtime 决策。
- **能力侧形态读数**（[实测]，L2 需求 §1.2）：闭集分类/工具选择本地≈官方；显式弃权 ~70%；自发 OOS 42.5%（级联 67.5–85%）；**红线零自动放行**；本地确定性零漂移——支撑「门控/排序/升级」三用途的形态可行性，但同样不是 runtime 有效性证据。

## 决策

1. **默认关＋影子先行**：`jev_gate.enabled=false` 默认关（ADR-012/014/015 同款纪律）。开启后第一阶段固定为影子模式（`jev_gate.mode=shadow`）——jev 建议与现状规则决策**同址落盘**形成逐条对照，但**不执行任何 jev 输出**：影子期不改变任何既有行为（含权限决定、工具序、needs_human 标记）。影子→生效的两态流转只经显式评估（见后果与门禁），无 force。
2. **三个决策点各自的接入面与 fail-open 语义**——jev 不可达/超时/解析异常 ⇒ 一律退回现有规则，**绝不阻断主链路**（ADR-015 决策 5 同款）：
   - **不可逆操作权限批复**：jev 只可投「建议升人工／建议拒绝／弃权」，**永不自动放行**（红线零自动放行延续为硬编码语义，不做成配置）；jev 弃权或不可达 ⇒ 走现状路径（现有白名单/人闸门），即 jev 在此点只能**收紧**不能**放松**。
   - **工具选择排序**：jev 只对候选工具做**软排序**（禁 top-k 截断，ADR-013 决策 1 同款），不否决工具、不改工具安全过滤；`judge != candidate` 铁律在此持续生效——jev 排序只影响注意力分配，**不替代任何验证结论**（U4 双验证与验证层不因此改变）。
   - **needs_human 升级判定**：jev 判 `needs_human` ⇒ 任务/子任务进人工队列。**队列复用 ENT-4 IM 审批通道与 Web 台既有例外点，不建新队列**——人工例外点仍只有 Plan 确认/merge 决策/失败审查三类（L2 §0），U5 只在其上增加触达项，不新增例外点实体。
   - 运行时调用必须**时间盒**（超时即视为不可达降级，默认秒级上限），与离线试点不限时的 B 会话调用不同。
3. **外发红线延续（与 ADR-013 的分工与差异）**：ADR-013＝离线复盘（bench 后、B 情境、人闸门逐条组装 state）；本 ADR＝运行时决策（自动组装 state、自动调用）——差异被承认并以更紧约束对冲：
   - runtime 只调**本地级联**（:8022/:8023，等价 `route=local` 零外发语义）；
   - jev-cascade **官方升级路径默认禁用**：须 `jev_gate.allow_official_escalation=true` 显式开启，且每次升级逐条记录（时间/触发决策点与题/state 类别自评）入审计日志——延续 ADR-013 决策 2 的逐次审计三项纪律；
   - state 自动组装继承 ADR-013 的禁入项纪律：不含路径明文/密钥/原始输出，仅白名单摘要字段（计数、形态枚举、指纹）。
4. **数据面（本地物料，不入库、不提交）**：`<task_dir>/jev_gate.jsonl`＝每次决策记录（decision_point／state 摘要指纹／jev 建议与置信与弃权标记／最终决策（影子期恒为规则决策）／source（local/official/degraded）／耗时／降级原因／ts）；`~/.agent_go/jev/gate/`＝聚合分析件（与 ADR-013 决策 4 的 `~/.agent_go/jev/` 命名空间同源）。保留期 ≥1 个季度，清理前归档分析件。
5. **不做**：不进 verdict／能力结论／任何 AC 分子分母（CON-1 延续）；不改 `pipeline/executor/subtask` 与 `meta.json` 契约（接入点经配置门控的旁路调用，`jev_gate.jsonl` 为任务目录附件而非必填字段）；不新增运行时外部依赖（级联客户端走本地 HTTP/既有 MCP 封装，缺位即降级为现状）；不做全放行通道（C 通道类）。

## 后果与门禁

- **正面**：L2 门禁五件套第 ② 层获得可审计、可回滚、默认关的接入形态；影子数据为「jev 建议 vs 现状规则 vs 人工事后裁决」三元对照提供真实任务样本，U5「治权限审批人工量」的命题变得可测。
- **代价**：新增一处 runtime 调用点（受时间盒＋fail-open 双重约束）与两个本地文件面；影子期每任务少量本地推理与日志体量；官方升级若显式开启则新增出境面（受决策 3 审计约束）。
- **门禁（逐级放行，前置未达则后续不启动）**：
  1. **接入前置＝jev 预试批（M0.5）重跑达标**：机械门四件事全过——H6 阳性对照命中率 ≥0.80（不过⇒整轮作废）／靶方差非退化（同类 <90%）／对齐预检通过／粗规则命中率 20–80%（选择性）——且池含 `files_changed>0` 正类（非零交付同质形态）。在此之前本 ADR 保持 **Proposed**：代码可以落地，但不得开启影子实测、不得据影子数据宣称任何结论。
  2. **影子转正＝影子期 ≥1 批真实数据后评估**：对照读数（jev 建议不劣于规则决策；权限点零「该升未升」漏报形态；无因 jev 介入产生的 P0/P1）＋ owner 签署后才允许 `mode=active`（且 active 仍受决策 2 的各点收紧语义约束）。
  3. `judge != candidate` 持续生效：工具选择排序永远只是注意力分配器，不进任何验证/裁决结论；验证层的独立复核（U4）不依赖、不引用 jev 排序。
- **回滚**：`jev_gate.enabled=false` 立即回到现状；删除数据面不影响 runtime 任何行为。

## 备选方案

- **直接 active 接入（跳过影子）**：否决——M0.5 尚无有效性读数，且 runtime 决策的错误代价不对称（误放行不可逆操作 ＞ 多一次人工审批）；默认关＋影子先行是 ADR-012/014 已验证的落地纪律。
- **等 M0.5 完全 Go 后再立本 ADR**：否决——L2 需求 §10 O-5 已把「Jev 决策层接入 runtime 的 ADR」列为交付物；接入面/fail-open/数据面须先冻结，避免实现期边界漂移。本 ADR 以门禁 1 把放行与试点结果硬绑定，立项≠放行。
- **为 needs_human 新建人工审批队列**：否决——ENT-4 IM 审批通道与 Web 台例外点已有人工触达面；新建队列会增殖例外点实体（与 L2「人工只保留例外点」的收缩方向相悖），且多一套队列状态机即多一处故障面。
- **needs_human/权限判定改调云端 LLM**：否决——违反 ADR-013 外发红线（调用即出境）；本地级联在闭集分类/工具选择上已≈官方（实测），无必要性。

## 影响面

- **runtime**：`pipeline.py`/`executor.py`/`subtask.py` 新增受 `jev_gate.*` 门控的旁路调用点（影子期只写 `jev_gate.jsonl`）；不改变既有契约与默认行为。
- **配置**：新增 `jev_gate.{enabled,mode,endpoints,timeout_s,allow_official_escalation}`，默认 `enabled=false`；落地时 `config.example.json` 与 `DEFAULT_CONFIG`（`config.py`）按漂移纪律同步。
- **数据面**：`<task_dir>/jev_gate.jsonl`＋`~/.agent_go/jev/gate/`（本地、不入库；见决策 4）。
- **Web/IM**：needs_human 队列项挂到既有 Web 台例外点与 ENT-4 IM 审批通道（复用触达与审批动作，不新增页面/队列实体；细节以 ENT 工作流实施件为准）。
- **文档同步**（Accepted/落地时）：roadmap §7.16 U5 状态更新；`docs/design/module-catalog.md` 增 jev_gate 条目；`docs/spec.md` 接口节同步。
- **不改变**：ADR-013 CON-1（离线试点半径照旧）；验证层（`evaluator.py`/`verify_chain.py`）与 U4 双验证；merge 永远是人工例外点。

## 引用

- 依据与位置：[L2 有界无人值守需求草稿 v0.1](../l2-bounded-unattended-requirements-20261015.md)（§0 前置三件、§4 门禁五件套、§8 U5、§10 O-5）、`docs/roadmap.md` §7.16
- 边界先例：[ADR-013 jev 离线复核排序试点的外发边界](ADR-013-jev-offline-triage-egress.md)（决策 1 CON-1、决策 2 逐次审计、决策 8 升格条件）、[ADR-014 规则集执行面](ADR-014-rule-set-execution-plane.md)（shadow/active 两态、promote 闸、fail-open）、[ADR-015 Problem ↔ Issue 联动](ADR-015-problem-issue-linkage.md)（默认关对外面格式参照）、ADR-012（默认关 opt-in 形态先例）
- 试点与判据：[jev 复核排序试点需求 v1.1（冻结）](../jev-review-triage-pilot-requirements-20261005.md)（§9.2 判据与四件事门、§11.1 M0.5 门槛）；M0.5 归档＝`~/.agent_go/jev/jev-review-jev-m05-pre2-20261022/README.md`（止损形态与重跑条件）
- 决策层实测：[Worker 成熟度评估](../worker-agent-maturity-assessment-20261015.md)（Jev 决策层读数：本地≈官方、弃权、OOS、红线零自动放行）
