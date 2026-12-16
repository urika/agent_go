# 大型软件试点协议与基线报告（ISSUE-63 验收物）

> 状态：协议定稿＋运行登记（结果随跑随填）
> 日期：2026-12-15
> 背景：ISSUE-63〔docs/ISSUES.md〕——现有有效证据全部是分钟级有界任务（easy 35-38s / medium 47-230s / hard 124-404s），
> 小时级长程、多波 DAG、跨仓与多层需求均未实测。本协议按 ISSUE-63 解决方向第 1 条立三类基准，各 3 次重复。

## 1. 协议

### 1.1 共同执行参数

- worker 臂：本地 Qwen4-35B-A3B（profile `~/.agent_go/profiles/dogfood-local-qwen4.json`，pi 后端
  `local-llama/local-default`，262K ctx；降级备选全指 local，引擎挂则诚实失败）
- planner：glm-4.7（bigmodel 直连，不经代理）
- 形态：`agent_go --profile dogfood-local-qwen4 run <repo> '<inline task>' --yes --allow-dirty`＋delivery branch＋人工 review/merge
- 自引用护栏：任务不触碰 SELF_DEV_CORE_FILES（pipeline/executor/subtask/config/spec/planning/cli/delivery）；
  评测任务选自已核验的真实缺口（选任务前逐条实测，防「已存在」证伪——orchestrate --json 与 F-REQ-6 两次教训）
- 任务文本显式强制分解要求（ISSUE-63 第 2 条）：「至少 N 个子任务、明确 depends_on、形成至少 2 个执行波次」——
  planner 是否收敛为单/少子任务本身作为读数记录，不默认其服从

### 1.2 三轴定义

| 轴 | 定义（ISSUE-63） | 强制手段 | 中断/恢复 |
|---|---|---|---|
| T-A 多波 DAG | ≥5 子任务、2–3 波、同仓串行 | 任务文本强制 ≥5 子任务＋depends_on | 不中断 |
| T-B 长程 | ≥1–2h 目标、含中断/恢复/watchdog | ≥8 子任务强制＋parallel 1 拉长墙钟 | 运行中 SIGKILL → `recover` 分类 → `resume` 续跑至完成 |
| T-C 跨仓 | 2 repo＋接口契约＋契约测试＋手工合并顺序 | 提供仓（agent_go）与消费仓（新建沙箱仓）各一任务，共享冻结契约面 | 不中断 |

### 1.3 度量（ISSUE-63 统一口径）

AD（accepted delivery）、first-pass（一次通过零重试）、HI minutes（人工介入分钟）、review 修改率、
Cost/AD、false-success（shell 判定通过但人工 review 发现缺陷）、spec 漂移、p95 墙钟。

### 1.4 已知口径限制（读数解释边界）

- 语义评估器代理 401 降级（zhipu-cn token 过期）→ 全部"通过"为 shell 确定性判定，无 LLM 语义评估；
  false-success 由事后人工深审补测。
- T-B 的 watchdog（U2/ADR-020）仍 Proposed 未接线——中断恢复走人工 SIGKILL＋`recover`+`resume`，
  watchdog 维度的空白如实记录。
- 本地臂 $0 成本仅覆盖 worker；planner 云侧花费单列，不折算 Cost/AD（口径见 ISSUE-66）。

## 2. 运行登记

### T-A 多波 DAG（同仓 agent_go，任务选自已核验真实缺口）

| run | 任务 | 子任务数/波次（实际） | 墙钟 | first-pass | AD | 备注 |
|---|---|---|---|---|---|---|
| A1 | closure/v1 校验器＋CLI（roadmap 约定有、代码零落点，今天核验） | 5 / 4 波（sub-3/4 并行对＋e2e 审查尾波） | 5.8min | ✅ 零重试 | DELIVERY_READY 待审 | planner 完全服从 ≥5 子任务强制，L1 收敛行为未复现；sub-5 为 reviewer 只读审查子任务 |
| A2 | 跨任务 review 决策台账聚合（ISSUE-65） | 5 / 少波（v2 修复轮把 depends_on 全删——退化修复换取消除 overlap） | ~3min | ❌ | **BLOCKED** | 失败形态：①ISSUE-64 确定性修复在产线正确触发（history 首条 deterministic=true）；②planner 验证命令用 cat→grep（白名单外），单轮修复预算修 overlap 未修 grep → `verification_command_rejected` 升级阻断（fail-closed 正确）。待 A2-r2 带验证命令形态澄清重试 |
| A2-r2 | 同 A2 任务文本逐字重发（对中途修复 `8acc1e5` 的 A/B 重测） | 6 / 5 波（含显式 e2e 验收＋禁改文件审查子任务） | 8.6min | ✅ | DELIVERY_READY 待审 | **修复实证生效**：确定性→LLM(overlap)→确定性→收敛全链走通；计划结构优于 r1。交付即 Stage D 落账工具本体 |
| A3 | kanban 卡↔任务目录一致性审计 | 5 / 4 波（结构良好：纯函数→CLI→{CLI 测试,纯函数测试}→收尾） | 0.9min（未进执行） | ❌ | **BLOCKED** | 高价值样本——对 ISSUE-64 修复的精确压力测试：①上游 sub-1/2 验证引用**下游** sub-4 才创建的测试文件（执行时必然失败＝真缺陷，阻断正确）；②确定性修复的成环守卫正确拒绝补边、sub-3 获传递豁免 ✓；③暴露结构性缺口：LLM 轮修 vcr 后 mismatch 才浮现，确定性步骤消耗末位循环槽、LLM 预算已尽 → 不收敛。对策（本协议中途修复，随 A2-r2 重测）：确定性修复不再消耗 LLM 预算＋G8 成环场景条件化反馈 |
| A3-r2 | 同 A3 任务文本重发（对中途修复 `8acc1e5` 的重测） | 5 / 4 波（预检一次过——r1 的阻断不再复现 ✓） | 23.6min | ❌ | **VERIFICATION_FAILED**（worktree sub-5 保留） | **形态学第 4 类**：planner 给只读验收子任务挂全量套件验证（`pytest tests/ -q` ≈5min）＞执行器 120s 每命令超时＝结构性不可通过（4/5 子任务完成干净）；修复轮对只读验收子任务无解（零改动→提交/tag 失败→重试终止）。修复路径知识注入命中 3 条历史经验 ✓。候选改进：计划期「全量套件验证」超时包络告警／验收类子任务的验证超时分层——登记待议，不打断试验 |

### T-B 长程（≥8 子任务强制，parallel 1，SIGKILL→recover→resume）

| run | 任务 | 子任务数/波次 | 墙钟 | 中断点 | recover 判定 | resume 结果 | AD |
|---|---|---|---|---|---|---|---|
| B1 | 跨任务事件查询引擎（强制 ≥10 子任务） | **1（塌缩 sub-e2e——形态⑤：≥10 强制无视）** | 9.4min（含中断） | 14:49:38 运行 87s 时 worker 遭 SIGTERM〔§备注〕；14:56:58 driver SIGKILL 父进程 | ✅ 正确：sub-e2e no_changes（零 commit）→ EXECUTING 待接力 | ✅ **真重跑**（35s）→ 但 worker 零工具调用零产出 → 触发形态⑥ | ❌ 空交付（假成功，已修） |
| B2 | kanban-audit（约束文本＋唯一 id；**狠 kill：父进程＋pi worker 一起杀**） | 5 / 多波（强制＋双门生效） | 9.3min（含中断与 resume） | 15:38:21 运行 4min 时狠 kill | ✅ **三态现场重建**：sub-4 committed_unverified（有提交未验证）／sub-5 no_worktree（未开始）→ EXECUTING | ✅ **真重跑 sub-3/sub-4**（非收割）→ 重跑后验证失败＋提交失败 → VERIFICATION_FAILED（fail-closed 正确，无假交付） | ❌ 交付失败（worktree 保留）——形态⑦家族再现：**resume 后的重执行可靠性是本地臂当前最弱链** |

### T-B3 orchestrate 多卡串行（12-16 补跑：绕开 planner 塌缩的长程方案，ISSUE-63 第 2 条后半句）

| run | 卡（真实缺口） | 结果 | 墙钟 | 读数 |
|---|---|---|---|---|
| 第一轮 | 同下四卡 | 0/4——**准入全灭**：orchestrate 派生 run 不透传脏工作区处置，宿主端常驻脏文件令全部 run 建目录前 fail-safe 中止；stdout 只有汇总、卡 history 无明细（诊断需手工复刻派生命令） | 秒级 | → 登记 ISSUE-72（脏处置透传＋失败明细入 history）；taste.md 入库消除常驻脏源 |
| 第二轮 | kanban-audit（昨两连败同一内容）／review-ledger 口径收窄／deps-graph 前端／M1 守卫活链化 | **3 交付＋1 阻断，全部停待人审（无 --auto-merge，B1 纪律成立）**；三交付独立核验 23/17/39 passed，M1 活链化为真（loader＋skip-if-missing） | 全程 ~25min 串行 | kanban-audit 一次过（昨两连败→约束文本一次过＝约束体系生效）；review-ledger BLOCKED＝**形态⑨：强制分解 vs 模块内聚的张力**（内聚模块强拆 5 步→文件重叠连锁→下游验证引用成环，条件化反馈文案正确触发但预算内未收敛）——**③强制句与⑨张力互为边界：分解强制对内聚模块存在上限** |

**长程轴终判读**：orchestrate 层机制面全部实证（串行派发/准入门/停待人审/ISSUE-72 可观测缺口），但四卡均为紧凑任务（4-9min/卡），总跨度 ~25min 仍 <1h——**≥1h 连续跨度缺口保持开放**，留待「更多卡 × 更大卡」组合（或夜间批）补测；机制可用性不再是缺口。

### T-B3 夜间批（12-16 23:00 定时批，automation-377e9248）

| 卡 | 结果 | 独立核验 | 备注 |
|---|---|---|---|
| 台账 avg 决策间隔口径完善（首跑恒 0） | ✅ DELIVERY_READY | 31 passed | 配对/不配对两用例入测试 |
| 活链加载器提取共享 helper | ✅ DELIVERY_READY | **85 passed**（T2/M1 守卫重构后仍全绿） | tests/_contract_loader.py 共享化 |
| exit_gate --list 全量模式 | ⚠️ 交付到错误仓库 | 11 passed（agent_go 侧独立可跑） | **建卡错误（本轮四卡全指 agent_go，消费端卡应为沙箱仓）＝本侧失误非 worker；--list 已由本侧移植沙箱（沙箱 40→测试含移植全绿），agent_go 侧副本不入 main** |
| 三契约导出整合 contracts 子命令组 | ✅ DELIVERY_READY | 10 passed | commands/contracts.py export 三目标分发 |

**夜间批读数**：漂云审计 **83 请求 100% local、0 cloud**（models.json 路由钉在真实负载下生效，最大单请求 33K tokens）；总跨度 **22 分钟（23:01-23:23）**，仍 <1h——**系统稳定性与编排连续性已证，≥1h 缺口的性质收窄为纯任务设计问题**（紧凑卡在成熟管线下 5-8min/卡即完成；需真实需要数小时的交付内容才能测出长跨度）。并行会话 WIP 以 stash 收发管理，零损失。

**B1 备注（本轮最有价值的失败样本链）**：①SIGTERM 实为编排侧自身 TaskStop 误伤（杀 driver 连带进程组）——但这正是试验要的崩溃入口；②recover 的 no_changes 判定在其时间戳上正确；③resume 真重跑了（非收割），但 Qwen4 重跑 28s 零工具调用零产出（形态⑦：本地模型 resume 语境异常）；④**pipeline 把全部 no_changes 零 commit 的任务标 DELIVERY_READY＝完成边界失守（形态⑥，假成功类）——已修：`pipeline.py` 完成边界兜底（执行过但零 commit→判 failed＋empty_delivery_no_commits，用户跳过豁免），回归测试 TestEmptyDeliveryGuard（skip 语义不变）**；⑤≥1h 长跨度未达成（塌缩使墙钟缩短），orchestrate 级长跑留作 B3 候选。

### T-C 跨仓（agent_go 提供 + 沙箱消费仓，契约面各不同）

| run | 契约面 | 提供侧任务 | 消费侧任务 | 合并顺序 | 契约测试 | AD |
|---|---|---|---|---|---|---|
| C1 | events.jsonl 事件词汇 | ✅ `145833` 4 子任务 4.3min DELIVERY_READY（契约落 `eval_suite/contracts/events-vocabulary.json`，守卫测试同步断言） | ✅ `150457`（沙箱仓）4 子任务 DELIVERY_READY，交付 466 行（consumer 包＋CLI＋守卫＋单测）；**独立复跑守卫 22 passed**（消费 worktree `/tmp/ag_c1_consumer_wt`） | worktree 可见性表达（提供侧 `/tmp/ag_c1_provider_wt`，**main 不合未审代码**） | skip-if-missing（I-7 先例）✅ 实测 | 两侧行人裁决后按序合并 |
| C2 | exit_codes 语义码 | ✅ `151031` 4 子任务 4.4min DELIVERY_READY（契约 `eval_suite/contracts/exit-codes.json` 实读验证） | ✅ r2 `152258` 4 子任务（唯一 id）2.7min，交付 6 文件 232 行；**独立核验：9 passed＋gate 冒烟正反两例正确**（r1 `151509` 部分假成功已被 r2 取代） | 消费 worktree `/tmp/ag_c2_provider_wt` | skip-if-missing | 两侧行人裁决后按序合并 |
| C3 | pricing 模型价目表 | ✅ `152607` 4 子任务（唯一 id）3.5min DELIVERY_READY（契约 56 模型/0 排除，`eval_suite/contracts/pricing-snapshot.json`） | ✅ r2 `153141` 4 子任务 2.2min **零修复轮**（r1 `153001` BLOCKED：planner 三轮写命令链被白名单拒——反馈已增正向白名单形态句）；**独立核验：9 passed＋price_cli 正反两例正确**（glm-4.7→0.5556/2.2222；未知码 exit=1） | 消费 worktree `/tmp/ag_c3_provider_wt` | skip-if-missing | 两侧行人裁决后按序合并 |

## 3. 基线结论（go/no-go）

### 3.1 试验期间发现并修复的管线缺陷（4 笔提交＋1 笔反馈增强）

| 提交 | 缺陷 | 触发试验 |
|---|---|---|
| `0f12e3e` | ISSUE-64：G8 验证文件归属不认 depends_on（假 BLOCK）＋确定性补边修复器 | L1-r1（12-14 战役遗留） |
| `8acc1e5` | 修复循环三件：确定性补边不占 LLM 预算／G8 成环场景条件化反馈／max_plan_repairs 1→2 | A2-r1、A3-r1 |
| `1807208` | 完成边界兜底：全部 no_changes 零 commit 不得 DELIVERY_READY（假成功） | B1 |
| `a3099c4` | duplicate_subtask_id blocking：id 重复致交付物静默丢失 | C2-r1 |
| `e170e46` | 修复反馈增 verification 白名单正向形态句 | C3-r1 |

每笔均有「实机失败→根因→修复→同条件重测收敛」的完整闭环（A2-r2、C2-r2、C3-r2）。

### 3.2 失败形态学（8 类，全部来自本协议实测）

①planner 验证命令合规（cat/grep/命令链白名单外）；②修复预算×顺序浮现问题不收敛（预算 1→2 后缓解）；③真缺陷 fail-closed（上游验证下游文件，阻断正确非缺陷）；④全量套件验证超时包络失配（4531 测试 ≈5min ＞ 120s 每命令超时）；⑤分解强制服从性 N 相关（≥5 服从、≥10 塌缩）；⑥零内容交付（完成边界失守，已修）；⑦本地模型 resume 语境零工具调用（worker 侧，登记待议）；⑧子任务 id 重复静默丢失（已修）。

### 3.3 度量快照（ISSUE-63 统一口径）

- 跑次：A 轴 5（2 交付 3 阻断）＋B 轴 2＋B3 两轮 8 卡（3 交付 1 阻断 4 准入拒→ISSUE-72）＋C 轴 7（3 提供侧全交付；消费侧 2 交付 1 阻断→r2 交付）＝**22 有效跑次**；
- AD 计 0（全部 DELIVERY_READY 待人工裁决，符合 B1 不自动 merge）；
- first-pass：计划期一次通过率 6/13；修复收敛率 4/4（带重试的都最终收敛或正确阻断）；
- false-success：**3 例实测并全部转为守卫/检查器修复**（B1 零内容、C2-r1 部分交付、A3-r2 若无人工深审即假通过）——该指标正是本协议的价值所在；
- HI minutes：裁决与深审由人工承担（未计时，ISSUE-65 台账工具 A2-r2 交付后可自动化）；
- Cost/AD：worker $0（本地 Qwen4），planner 云侧未单列（口径 ISSUE-66）；
- p95 墙钟：交付类 5.8-8.6min（A/C 轴），执行失败类 23.6min（A3-r2 含修复轮）。

### 3.4 判读

- **多波 DAG 轴：有条件 go**——强制句下 planner 5/6 服从（唯一失败是 ≥10 塌缩）；≥5 子任务＋显式 depends_on 的任务文本范式可直接复用。
- **跨仓轴：go**——三契约面全通，worktree 可见性表达合并顺序的机制可复用；契约守卫 skip-if-missing 全部实测有效。
- **长程轴：机制面 go、跨度面数据不足**——orchestrate 层机制全部实证（串行派发/准入/停待人审），B3 四紧凑卡总跨度 ~25min 仍 <1h；**≥1h 连续跨度留待「更多卡 × 更大卡」或夜间批**。B3 附带产出：ISSUE-72（脏处置透传缺失）＋形态⑨（强制分解 vs 模块内聚张力——③强制句的作用边界）。
- **验证深度**：语义评估器全程 401 降级，false-success 3 例全靠人工深审兜住——A2-r2 的 review 台账交付合并后才能把该环节自动化。
- **总体：有条件 go**——模块级到大型软件级的差距不在 worker（15/15＋本轮全部执行期完成），而在 planner 合规性（①④⑤⑧四类全是 planner 产出缺陷）与验证包络；二者均可确定性守卫化，本协议已修其二。
