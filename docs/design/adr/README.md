# 系统 ADR

本目录记录影响系统边界、数据契约、可靠性和产品验收的关键技术决策。

## ADR 清单

- [ADR-001 Worktree 隔离](ADR-001-worktree-isolation.md)
- [ADR-002 三层完成边界](ADR-002-completion-boundaries.md)
- [ADR-003 DAG 与 Artifact 传递](ADR-003-dag-artifact-transfer.md)
- [ADR-004 Recover 不自动提交孤儿改动](ADR-004-recover-no-orphan-commit.md)
- [ADR-005 分层成本控制](ADR-005-cost-control-layers.md)
- [ADR-006 Bench 进程隔离与批次治理](ADR-006-bench-isolation-and-batches.md)
- [ADR-007 Accepted Delivery](ADR-007-accepted-delivery.md)
- [ADR-008 数据驱动 timeout 设置模型（实测 P95 × 余量）](ADR-008-timeout-setting-model.md)
- [ADR-009 Bench 收敛优先于扩大全量矩阵](ADR-009-bench-convergence.md)
- [ADR-010 轨迹平台化三层切分（代理层不做 LLM 会话管理）](ADR-010-trajectory-layering.md)
- [ADR-011 Pipeline 本地模型自动限流（云端并行、本地串行）](ADR-011-local-model-serialize.md)
- [ADR-012 Spec-to-Test 验收测试管线（Accepted，默认关 opt-in）](ADR-012-spec-to-test-pipeline.md)
- [ADR-013 jev 离线复核排序试点的外发边界与本地数据面（Accepted，2026-10-05）](ADR-013-jev-offline-triage-egress.md)
- [ADR-014 规则集执行面与全局规则数据面（Proposed，P1 前须 Accepted）](ADR-014-rule-set-execution-plane.md)
- [ADR-015 Problem ↔ GitHub Issue 联动（Accepted，默认关的对外写入面）](ADR-015-problem-issue-linkage.md)
- [ADR-016 身份与多用户底座（Accepted 2026-10-27，ENT-1：反向代理终结 SSO+受信身份头+RBAC 四角色）](ADR-016-identity-multiuser.md)
- [ADR-017 责任注册表（Accepted 2026-10-27，ENT-2：spawn 同步登记 registry 四元组→events 流；fail-closed 分阶段）](ADR-017-responsibility-registry.md)
- [ADR-018 Jev 决策门接入（Proposed·设计已冻结，U5：默认关影子先行，本地级联零外发；Accepted 硬前置=M0.5 重跑达标）](ADR-018-jev-decision-gate.md)
- [ADR-019 Watchdog v2 无进展加固（Implemented，verify_state 契约 v3：streak/tool_history）](ADR-019-watchdog-v2-no-progress.md)
- [ADR-020 长跑硬化 Durable State（Proposed，U2：波次/attempt 级断点 + recover 长窗口扩展）](ADR-020-long-run-durable-state.md)
- [ADR-021 自引用开发隔离与子命令注册器（Accepted 2026-10-27：三层自动隔离 + commands/ 插件目录零 cli.py 修改）](ADR-021-self-dev-isolation-and-registry.md)
- [ADR-022 实例历史卡——instance-archive 消费（Implemented 2026-10-31，FR-A11/I-4：spec instance_id 绑定，executor 注入 TASK.md，默认关）](ADR-022-实例历史卡-instance-archive-消费.md)
- [ADR-023 制度三件套：持久副作用队列 / 观察放权 / 阶段派生（Implemented 2026-11-01，P0–P2：effects.py 默认关 + triggers accept_mode + stage.py 派生，移植自 dsh-superagent 调研）](ADR-023-effects-observe-stage.md)
- [ADR-024 跨仓资产供给——asset-supply 消费（Implemented 2026-11-15，I-7：spec supply_facets 绑定，executor 注入 TASK.md，默认关）](ADR-024-跨仓资产供给-asset-supply-消费.md)
- [ADR-025 Spec-Anchored 交付门与证据 / 范围契约（**Accepted 2026-11-20**；v1.4 第二刀前置已满足，实现按附录 A 编排）](ADR-025-spec-anchored-delivery-gate.md)
- [ADR-026 需求入口的卡片数据契约与多任务依赖编排（**Accepted 2026-11-20**；`depends_on`/`spec_status` 落盘 + 依赖满足用 Git 祖先检查，模式 A 默认 / 模式 B 显式授权）](ADR-026-requirement-intake-and-dependency-orchestration.md)

## 编号预留（不是已存在或已批准的决策）

- ADR-025 已于 2026-11-20 Accepted，第二刀前置已满足；
  ADR-023 是 effects / observe / stage 决策，不构成本门禁。
- ADR-026 已于 2026-11-20 Accepted，F-REQ 组前置已满足（实现按附录 A 编排）。
