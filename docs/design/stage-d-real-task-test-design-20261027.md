# 阶段 D 真实任务测试设计（种子计划 v0.1）

> 状态：**设计稿（待 PM 确认任务清单）** ｜ 日期：2026-10-27 ｜ 适用仓：agent_go
> 上位依据：[阶段 D 放行门判读 2026-10-27](trust-metrics-eval-d1-20261027.md)——四指标均无数据（n=0）
> 目标：在 3–4 周内产出阶段 D 首轮有效判读，同时喂 ENT-5 知识积累和 M5 问题跟踪验收

## 0. 核心原则

**不做假数据**——所有任务必须是真实需要的工作（agent_go / rsi-jev 等自有仓的
真活）。仪器只认"repo 路径不含 fixture/eval_suite"，但纪律上不用垃圾任务凑数。

## 1. 四指标对任务的要求

| 指标 | 需要什么 | 谁产生 | 怎么产生 |
|---|---|---|---|
| 审查后修改率 ≤20% | ≥10 次 review 决策 | 你 | 每次交付后跑 `agent_go review --task <id>`，做出 approve/reject/changes_requested 决策 |
| 复发可见率 ≥80% | ≥5 个 verify 失败子任务 | agent_go 自动 | 真实任务中的失败子任务自动绑定 Problem（`#50 接线`） |
| 交付后返工率 ≤10% | ≥30 个 accepted delivery + 14d 观察 | 你 + 时间 | 30 个真实任务交付后 14 天内是否有返工（重开 issue/修复 bug） |
| 盲区命中率 50–90% | ≥20 条盲区标注 + 14d 判定 | agent_go 自动 + 你确认 | 谦逊层自动标注盲区（"我不确定 X"）；14d 后人工判定该盲区是否真出了问题 |

## 2. 任务设计原则

- **小**：每任务 ≤2 小时完成、1–3 子任务——高交付率＝更多 accepted delivery 进分母
- **真**：从 backlog（ISSUES/roadmap/日常维护）里挑，不做合成练习
- **多样**：覆盖 bugfix / feature / docs / test / refactor 五类——让盲区标注有分布
- **有挑战**：每周 1 个"大概率失败"任务（难 bug、边界条件）——制造失败→重试→修复循环，喂 Problem 积累

## 3. 三周排期

### 第一周（种子，10 任务）
| 日 | 任务类型 | 示例（agent_go / rsi-jev 真活） | 交付后动作 |
|---|---|---|---|
| D1 | docs 小修 | module-catalog 补 codex/openhands 描述精化 | review + approve |
| D2 | 小 bugfix | tools/jev_local.py 文档字符串修正 | review + approve |
| D3 | 小 feature | `agent_go model status` 输出加 JSON 格式 | review + changes_requested |
| D4 | test 补强 | test_worker_tournament.py 补边界用例 | review + approve |
| D5 | **挑战**：难 bugfix | 一个 ISSUE 里标记为 hard 的问题 | review（可能 reject） |
| D6 | docs | rsi-jev README 更新延迟实测数据 | review + approve |
| D7 | refactor 小 | 某工具文件函数抽提 | review + approve |
| D8 | 小 feature | `agent_go problems list --filter` 加过滤 | review + approve |
| D9 | test 补强 | test_pi_zai_setup.py 补 zshrc 解析边界 | review + approve |
| D10 | **挑战**：边界 | 跨模块路径的 bugfix | review（可能 reject 或 changes） |

**第一周产出**：10 个 delivery + 10 个 review 决策 + 若干盲区标注开始计时。

### 第二周（上量，15 任务）
- 继续从 backlog 挑小任务，每天 2–3 个
- 混入 1 个中等复杂度 feature（如 `worker_tournament report --format json`）
- 混入 1 个"大概率失败"任务（如 agent_go 内部某个 ISSUE-hard 的）

**第二周产出**：累计 25 个 delivery。返工观察期从 D1 起开始倒计时。

### 第三周（收尾 + 观察，≥5 任务补满 30）
- 剩余 5–10 个任务补满 ≥30 delivery
- 停止新增，等首批任务的 14d 观察期到

**第三周产出**：≥30 delivery、≥10 review 决策、≥5 verify 失败子任务、≥20 盲区标注（大部分应已过观察期）。

### 第四周末：跑 `agent_go trust` 出首轮有效判读

## 4. 关键操作纪律

| 操作 | 怎么做 | 喂哪条指标 |
|---|---|---|
| 每任务交付后 **必跑 review** | `agent_go review --task <task_id>`，做出真实判断 | 审查后修改率 |
| 失败子任务**不 clean** | worktree 保留，Problem 自动绑定 | 复发可见率 |
| 交付后**正常使用** | 合并的代码跑在日常工作中——如果发现 bug 就回来修（＝返工信号） | 交付后返工率 |
| 盲区标注**14d 后确认** | 谦逊层标了"不确定"的地方，两周后回看有没有真出事 | 盲区命中率 |

## 5. 时间线

```
Week 1: D1–D10 种子批 → 10 delivery, 10 review, 盲区标注开始计时
Week 2: D11–D25 上量 → 25 delivery 累计
Week 3: D26–D30+ 补满 → ≥30 delivery；首批 14d 观察期开始到期
Week 4: 首批观察期满 → agent_go trust 出首轮有效判读
```

**最早可判日：约 11 月下旬**（假设本周启动）。

## 6. 任务清单候选（示例，PM 确认后替换为真活）

以下从各仓 backlog 挑选的小任务示例（标 ★ 的是建议"挑战"任务）：

**agent_go 仓**
1. `tools/pi_zai_setup.py` 加 `--json` 输出格式
2. `agent_go model diagnose` 加 exit code 区分（0=healthy, 1=warning, 2=fail）
3. `test_backends.py` 补 codex_backend 与 openhands_backend 的 mock 交互测试
4. `docs/design/cli-commands.md` 补 `model` 子命令文档
5. `agent_go problems` CLI 加 `--since <date>` 过滤
6. ★ ISSUE 里某个标记 hard 的 bugfix
7. `worker_tournament.py` 加 `--dry-run` 模式（不真跑 bench）
8. `eval bench` 输出加进度条替代逐行打印
9. `agent_go trust` 加 `--since <date>` 窗口控制
10. `spec validate` 报告中文/英文错误消息统一

**rsi-jev 仓**
11. `tools/jev_local.py` 加 `--version` flag
12. `gateway/jev_cascade.py` 加 `/v1/models` 端点透传
13. `eval/harness.py` 补 items_example.jsonl 的负控测试
14. README 延迟表加 27B 对照列
15. ★ `eval/harness.py` 加 image request 支持（对本地臂测试）

**其他自有仓**
16–30. 按 backlog 实际需求定（swe-eval 仪表盘改进、wiki MCP 工具补强等）

## 7. 风险与对策

| 风险 | 对策 |
|---|---|
| 没时间每天跑任务 | 任务粒度压到 ≤1h；周末补量（一天 3–4 个小任务也行） |
| 全通过→失败子任务不够 5 个 | 每周至少 1 个"大概率失败"任务（标 ★ 的难任务） |
| 返工率超 10% | 这是真实读数——如果真是 10%+ 就如实报，阶段 D 本来就要看真数据 |
| 盲区标注不够 20 条 | 30 个任务 × 平均 1 条标注/任务 ≈ 30 条，够；如不足可调谦逊层敏感度 |

## 8. 成功判据

- ≥30 accepted delivery（分母）
- ≥10 review 决策
- ≥5 verify 失败子任务
- ≥20 盲区标注已判定
- `agent_go trust` 输出四指标均有数值（不再"无数据"）
- 阶段 D 放行门首次可判（不论放行与否——不放行也是有效读数）
