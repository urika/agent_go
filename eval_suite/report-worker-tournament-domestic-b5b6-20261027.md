# Worker 锦标赛报告：domestic-b5b6

- 生成时间：2026-10-27T06:43:53
- 口径：suite=smoke；repeat=1；指纹 `41a8e702de4f6eba1167ec6301a08e13e325867d02f0b4623d5c31e695392dcf`
- 数据：各臂结果按 (task_id, repeat) 去重取最后一条；臂间任务集合一致性校验通过
- 快照：workerT-domestic-b5b6-snapshot.json
- pi-zhipuai（backend=pi，model=zhipuai-coding/glm-5.3-flash，batch=workerT-domestic-20261027-pi-zhipuai）→ results_workerT_pi-zhipuai-20261027.jsonl
- dsh-zhipuai（backend=dsh，model=glm-5.3-flash，batch=workerT-domestic-20261027-dsh-zhipuai）→ results_workerT_dsh-zhipuai-20261027.jsonl
- claude-qwen38（backend=claude，model=claude-sonnet-4-6，batch=workerT-domestic-20261027-claude-qwen38）→ results_workerT_claude-qwen38-20261027.jsonl

| arm | backend | model | n | AD | binary_pass | pass_rate | subtask_fail | Cost/AD | $/pass | timeout_rate | failure_class |
|---|---|---|---|---|---|---|---|---|---|---|---|
| pi-zhipuai | pi | zhipuai-coding/glm-5.3-flash | 7 | 28.6% (2/7) | 28.6% (2/7) | 0.286 | 0/2=0.0% | $0.0026 | $0.0026 | 0.0% (0/7) | infrastructure_failure:5, null:2 |
| dsh-zhipuai | dsh | glm-5.3-flash | 7 | 0.0% (0/7) | 0.0% (0/7) | 0.000 | 2/2=100.0% | unknown | unknown | 0.0% (0/7) | infrastructure_failure:5, verification_failure:2 |
| claude-qwen38 | claude | claude-sonnet-4-6 | 7 | 0.0% (0/7) | 0.0% (0/7) | 0.000 | 2/2=100.0% | unknown | unknown | 0.0% (0/7) | infrastructure_failure:5, verification_failure:2 |

## 口径声明（固定，不得删改）

> 1) Metric Freeze Gate：本报告仅做本次锦标赛臂间内部对比，禁止与任何历史基线批次或外部榜单分数混比。
> 2) HI（人工介入）在 bench 口径下恒为 0；真实 HI 数据留 S0 影子阶段采集，本报告不含、不虚构 HI 读数。
> 3) 计费字段缺失的指标一律标注 unknown，不计为 0（缺失≠免费）。
