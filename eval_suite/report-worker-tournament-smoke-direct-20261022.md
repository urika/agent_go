# Worker 锦标赛报告：smoke-direct

- 生成时间：2026-10-22T01:36:43
- 口径：suite=smoke；repeat=1；指纹 `41a8e702de4f6eba1167ec6301a08e13e325867d02f0b4623d5c31e695392dcf`
- 数据：各臂结果按 (task_id, repeat) 去重取最后一条；臂间任务集合一致性校验通过
- 快照：workerT-smoke-direct-snapshot.json
- pi-zai（backend=pi，model=zai-global/glm-5.3-flash，batch=workerT-direct-20261022-pi-zai）→ results_workerT_pi-zai-20261022.jsonl
- opencode-zai（backend=opencode，model=zai-coding-plan/glm-5.3-flash，batch=workerT-direct-20261022-opencode-zai）→ results_workerT_opencode-zai-20261022.jsonl

| arm | backend | model | n | AD | binary_pass | pass_rate | subtask_fail | Cost/AD | $/pass | timeout_rate | failure_class |
|---|---|---|---|---|---|---|---|---|---|---|---|
| pi-zai | pi | zai-global/glm-5.3-flash | 7 | 71.4% (5/7) | 85.7% (6/7) | 0.929 | 1/8=12.5% | $0.0258 | $0.0152 | 14.3% (1/7) | null:4, infrastructure_failure:1, timeout:1, verification_failure:1 |
| opencode-zai | opencode | zai-coding-plan/glm-5.3-flash | 7 | 0.0% (0/7) | 0.0% (0/7) | 0.000 | 7/8=87.5% | unknown | unknown | 0.0% (0/7) | verification_failure:7 |

## 口径声明（固定，不得删改）

> 1) Metric Freeze Gate：本报告仅做本次锦标赛臂间内部对比，禁止与任何历史基线批次或外部榜单分数混比。
> 2) HI（人工介入）在 bench 口径下恒为 0；真实 HI 数据留 S0 影子阶段采集，本报告不含、不虚构 HI 读数。
> 3) 计费字段缺失的指标一律标注 unknown，不计为 0（缺失≠免费）。
