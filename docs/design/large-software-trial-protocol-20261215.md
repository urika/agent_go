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
| A1 | closure/v1 校验器＋CLI（roadmap 约定有、代码零落点，今天核验） | — | — | — | — | |
| A2 | 跨任务 review 决策台账聚合（Stage D 计数目前靠手数，ISSUE-65） | — | — | — | — | |
| A3 | kanban 卡↔任务目录一致性审计（陈年测试残留卡真实痛点） | — | — | — | — | |

### T-B 长程（≥8 子任务强制，parallel 1，SIGKILL→recover→resume）

| run | 任务 | 子任务数/波次 | 墙钟 | 中断点 | recover 判定 | resume 结果 | AD |
|---|---|---|---|---|---|---|---|
| B1 | 待定（大颗粒真实任务） | — | — | — | — | — | — |
| B2 | | | | | | | |
| B3 | | | | | | | |

### T-C 跨仓（agent_go 提供 + 沙箱消费仓，契约面各不同）

| run | 契约面 | 提供侧任务 | 消费侧任务 | 合并顺序 | 契约测试 | AD |
|---|---|---|---|---|---|---|
| C1 | events.jsonl 事件词汇 | 待定 | 待定 | — | — | — |
| C2 | exit_codes 语义码 | | | | | |
| C3 | pricing 模型价目表 | | | | | |

## 3. 基线结论（go/no-go，全部跑完后填写）

（待填）
