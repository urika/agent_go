# ADR-022: 实例历史卡——swe-eval instance-archive 消费

> 状态：**Implemented**（2026-10-31，有单测）
> 依据：跨仓契约 `tdd-cross-repo-contract-20261031.md` FR-A11（P2）／I-4（instance_event/v1）／D9（hub 文件路径约定）
> 关联：[ADR-012](ADR-012-spec-to-test-pipeline.md)（spec 元数据声明式自动启用的惯例）、[ADR-013](ADR-013-jev-offline-triage-egress.md)（跨仓数据消费的外发/边界纪律）

## 背景

swe-eval 批收官把逐实例评测事件追加到 `results/instance-archive/{instance_short}.jsonl`（append-only JSONL，一个实例一个文件，跨批次/跨臂累积）。此前 agent_go 侧 worker 跑同一实例时对这些历史**完全无感知**——每轮尝试都从零开始，可能盲目重复已被多批评测证伪的失败路径。

跨仓契约 `tdd-cross-repo-contract-20261031.md` 落了三条与本决策直接相关的约定：

| 条目 | 内容 | 对本决策的约束 |
|---|---|---|
| **FR-A11（P2）** | agent_go 消费 instance-archive，把同实例跨批评测史注入 worker 上下文 | 功能需求 |
| **I-4（instance_event/v1）** | 逐实例评测事件 schema（ts/batch/run_id/arm/instance_id/verdict/f2p_pass/f2p_total/p2p_regression_count…）；schema 字段增删须知悉本消费方 | 消费字段集与变更约束 |
| **D9（hub 文件路径约定）** | 文件路径即接口：生产方写到约定路径，消费方按路径直读 | 集成方式——不引 RPC/共享库 |

D9 与 agent_go 运行时**零外部依赖**纪律（stdlib only）天然契合：按路径直读 JSONL 只需 `json`/`pathlib`，零新依赖、零新服务。

## 决策

### 决策 1：新模块 `instance_history.py`（纯函数 + fail-open 编排）

单一新模块承载全部消费逻辑：`cfg`（缺省合并，惯例同 `spec_test.cfg`）/ `derive_instance_short` / `load_instance_events` / `render_history_card`（纯函数，不 IO）/ `resolve_instance_id` / `build_history_card`（executor 调用的编排入口）。executor 与 cli 只做薄接线，不内联解析逻辑。

**fail-open 全链**：未启用 / `archive_dir` 未配置 / 档案缺失 / 坏 JSON 行 / 任何异常 → 无历史卡，**绝不阻断任务**（`build_history_card` 整体 try/except 返回 None；坏行跳过，同 `problems.load` 纪律）。

### 决策 2：绑定 = Task Spec 元数据 `instance_id:`（声明式启用，仿 L5 acceptance_tests 惯例）

```
instance_id: <swe-eval 实例 ID>   # 顶部元数据行，占位行（空或仅注释）不启用
```

- `spec.py` 解析该行（同 `acceptance_tests` 的剥行内注释纪律：`值  # 注释` 取值，`# ...` 占位 ⇒ 空）。
- cli 侧非空 ⇒ 自动置 `instance_history.enabled=true` + 写 runtime `_instance_id`。
- **持久化（resume 生效）**：cli 把 `instance_id` 写入 meta.json；`resolve_instance_id` 解析优先级 = runtime `_instance_id` > task_dir/meta.json，resume 路径无需重读 spec。
- 未声明 ⇒ 不启用，行为逐字不变（零 opt-in 负担、零意外注入）。

### 决策 3：executor 注入点与位置

`_build_task_md` 在「## Spec 约束（来自 Task Spec）」段（§3 范围 + §5 验收）**之后**注入历史卡段，先于「上游子任务上下文」：

```markdown
## 实例历史卡（同实例跨批评测档案，仅供参考）

- 实例：`<instance_id>`（事件 N 条，仅展示最新 M 条）
- 汇总：failed=3 / resolved=1；历史最佳 f2p 通过 8/10（batch-xx，arm-yy）
- 口径：swe-eval instance_event/v1（L0 判定与计数，无解法内容）。历史失败
  方向仅作参考——先核实再行动，勿盲目重复已失败路径。

| 时间 | 批次 | 臂 | 判定 | f2p 通过 | p2p 回归 |
|---|---|---|---|---|---|
```

事件**最新在前**（append-only 文件序反转），`max_events`（默认 20）封顶体量；汇总计数与历史最佳 f2p 基于**全部**事件。位置在 Spec 约束后，使「需求上下文 → 同实例历史证据」相邻成组。

### instance_short 派生规则镜像（双侧同步点）

`derive_instance_short` **逐字镜像** swe-eval `instance_archive.py` 的规则：含 `"ansible-"` → 首个 `"ansible-"` 后一段的前 8 字符（实例 commit SHA 前 8 位）；否则 instance_id 前 20 字符。消费侧额外做文件名安全字符校验（`[\w.\-]+`，防路径注入/越界）。

**同步约束**：此规则是两个仓库之间**无契约测试覆盖**的隐式耦合点——任一侧修改派生规则即静默失配（读不到档案 → fail-open 无卡，难察觉）。swe-eval 侧改动该规则时必须同步本模块（并在其契约变更通知中登记本消费方，见 I-4）。

### 字段容忍原则

读取侧只取已知字段（ts/batch/run_id/arm/instance_id/verdict/f2p_pass/f2p_total/p2p_regression_count/salvage_flag），**未知字段一律忽略**。实例：instance_event/v1 实测已含契约未登记的 `salvage_flag`（消费侧已顺手展示——判定列追加「（salvage）」标记），未引起任何破坏。原则：schema 加字段对本消费方永远安全；删字段/改语义须走 I-4 变更知会。

### 泄漏边界

历史卡只含 **L0 级**内容：判定（verdict）与计数（f2p 通过/p2p 回归），**无任何解法内容**（无 diff、无 patch、无失败日志正文）。对比：I-2 修复轮反馈为 L2 用例名级；本接口粒度更粗、更安全——worker 看到的是「哪些方向被判负多少次」，而非「上次怎么改的」。不存在评测答案键泄漏面。

## 声称效果与观察面

- **声称效果**：worker 在动手前可见同实例跨批评测史，避免盲目重复已失败路径（负反馈定向，而非重复试错）；与 llama.cpp F4-a 的证据流注入**同构、层不同**——同为「把历史证据注入 worker 上下文」，F4-a 在 llama.cpp 仓内证据流层，本卡在 agent_go 任务编排层读跨仓评测档案。
- **机读指标**：首版以 **TASK.md 含「实例历史卡」段**为观察面（可直接 grep 验证注入是否发生）；meta.json 已埋 `instance_id` 字段（绑定事实）。效果类指标（如同实例重复失败率下降）**待验收后再定**，不在首版承诺。

## 回滚路径

- `instance_history.enabled=false`（**默认**）→ 零 IO 零注入，行为逐字不变；即便 enabled，`archive_dir` 为空仍静默不注入。
- spec 未声明 `instance_id:` ⇒ cli 不自动启用，行为同现状。
- 撤底：删除 cli/executor 两处薄接线 + 模块本身即可，无数据迁移、无外部副作用（本特性纯只读消费）。

## 后果

- **正面**：跨仓评测资产从「只进归档」变为「反哺执行」；声明式绑定零配置负担（spec 一行即启用）；fail-open 保证任何档案问题不伤主链路。
- **负面**：instance_short 派生规则成为双侧隐式同步点（见上，失配静默）；历史卡为 prompt 增量（受 max_events 封顶，默认 20 条 ≈ 数百 token）。
- **风险**：档案被手工编辑/损坏 → 坏行跳过、渲染可用部分（可接受，L0 参考信息）；worker 过度服从历史失败（「历史失败方向仅作参考」措辞已对冲）。

## 实施

- 模块：`agent_go/instance_history.py`（2026-10-31）；接线：`cli.py`（spec 绑定自动启用 + meta.json `instance_id`）、`executor.py` `_build_task_md`（注入点）、`spec.py`（元数据解析 + 模板行）、`config.py` `DEFAULT_CONFIG.instance_history`。
- 测试：`tests/test_instance_history_wiring.py`。
