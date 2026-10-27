# Worker 锦标赛报告：domestic-fix2

- 生成时间：2026-10-27T20:54:13
- 口径：suite=smoke；repeat=1；指纹 `41a8e702de4f6eba1167ec6301a08e13e325867d02f0b4623d5c31e695392dcf`
- 数据：各臂结果按 (task_id, repeat) 去重取最后一条；臂间任务集合一致性校验通过
- 快照：workerT-domestic-fix2-snapshot.json
- pi-zhipuai-f（backend=pi，model=zhipuai-coding/glm-5.3-flash，batch=workerT-domfix2-20261027-pi-zhipuai-f）→ results_workerT_pi-zhipuai-f-20261027.jsonl
- dsh-zhipuai-f（backend=dsh，model=glm-5.3-flash，batch=workerT-domfix2-20261027-dsh-zhipuai-f）→ results_workerT_dsh-zhipuai-f-20261027.jsonl

| arm | backend | model | n | AD | binary_pass | pass_rate | subtask_fail | Cost/AD | $/pass | timeout_rate | failure_class |
|---|---|---|---|---|---|---|---|---|---|---|---|
| pi-zhipuai-f | pi | zhipuai-coding/glm-5.3-flash | 7 | 100.0% (7/7) | 100.0% (7/7) | 1.000 | 0/8=0.0% | $0.0041 | $0.0036 | 0.0% (0/7) | null:6, verification_failure:1 |
| dsh-zhipuai-f | dsh | glm-5.3-flash | 7 | 0.0% (0/7) | 0.0% (0/7) | 0.000 | 7/9=77.8% | unknown | unknown | 0.0% (0/7) | verification_failure:7 |

## 口径声明（固定，不得删改）

> 1) Metric Freeze Gate：本报告仅做本次锦标赛臂间内部对比，禁止与任何历史基线批次或外部榜单分数混比。
> 2) HI（人工介入）在 bench 口径下恒为 0；真实 HI 数据留 S0 影子阶段采集，本报告不含、不虚构 HI 读数。
> 3) 计费字段缺失的指标一律标注 unknown，不计为 0（缺失≠免费）。
