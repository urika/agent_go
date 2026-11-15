# ADR-024: 跨仓资产供给——swe-eval asset-supply/v1 消费

> 状态：**Implemented**（2026-11-15，有单测）
> 依据：跨仓契约 `tdd-cross-repo-contract-20261031.md` **I-7（asset-supply/v1）**／`asset-mapping-design-20261115.md` §9.6（输出四方向＋出口三检）／I-4＋[ADR-022](ADR-022-实例历史卡-instance-archive-消费.md)（消费形态模板）
> 关联：[ADR-012](ADR-012-spec-to-test-pipeline.md)（spec 元数据声明式自动启用的惯例）、[ADR-013](ADR-013-jev-offline-triage-egress.md)（跨仓数据消费的外发/边界纪律）

## 背景

swe-eval 的资产映射体系按 D9 hub 文件路径约定产出三件套投影（本决策只读）：

| # | 投影件 | schema | 内容 |
|---|---|---|---|
| ① | `results/quality/wiki-export/wiki-cards.jsonl` | 一行一卡：`{page,title,source,facets[],human_review,stale,body_chars}` | 知识卡**指针**（出口三检后；无正文） |
| ② | `results/quality/typology.json` | `typology/v1`（instances/type/confidence/episodes/arm_stats） | 实例分型与跨批 episode 计数 |
| ③ | `meta/patterns/registry.yaml` | `pattern-registry/v1`（patterns/case_groups） | 已验证过程模式（status==validated） |

此前 agent_go solver 对这三件套**完全无感知**：跨实例已经验证过的过程模式、实例响应分型、已过审知识卡，都进不了 TASK.md。I-7 于 2026-11-15 登记（生产者侧行已在契约文档在位），本 ADR 落消费侧。

落地前实测的三条事实（决定了实现边界）：

1. **投影卡当前 10 行全部 `human_review: pending`**——消费侧 `approved` 门是机械前置，当前真实仓行使输出 **0 卡**。这不是缺陷，是治理门按预期工作；要行使供给需生产者侧先完成人审。
2. **投影行只有元数据、没有正文**（`body_chars` 只是长度）——供给卡是**指针**（page/facets/source），正文不跨仓，符合 R-10 与「只读投影件不读 wiki 原始页」的治理裁决。
3. **registry.yaml 是 YAML**，而 agent_go runtime 零外部依赖（stdlib only）。PyYAML 属 dev 依赖：缺失时跳过模式段（fail-open），wiki 卡（JSONL）与 typology（JSON）不受影响。

## 决策

### 决策 1：新模块 `supply_consumer.py`（纯函数 + fail-open 编排）

单一模块承载全部消费逻辑：`cfg` / `load_wiki_cards` / `select_cards` / `load_typology` / `find_instance_info` / `load_patterns` / `render_supply_section`（纯函数，不 IO）/ `build_supply_section`（executor 调用的编排入口）。executor 只做薄接线，不内联解析逻辑（与 ADR-022 同构）。

**fail-open 全链**：未启用 / 三路径全空 / 文件缺失 / 坏 JSON 行 / registry 解析失败 / PyYAML 缺失 / 任何异常 → 对应段省略或整体 None，**绝不阻断任务**。

### 决策 2：config `asset_supply` 段（默认关，路径留空）

```json
"asset_supply": {
  "enabled": false,
  "wiki_export": "",
  "typology": "",
  "patterns": "",
  "max_cards": 10,
  "max_patterns": 5
}
```

- **不把机器绝对路径写进 `DEFAULT_CONFIG`**（可移植；用户在自己的 `~/.agent_go/config.json` 填 swe-eval 三件套路径）。
- **不随 spec 元数据自动启用**（与 I-4 的 `instance_id` 自动启用不同）：供给面直接进 solver prompt，治理门保持显式 opt-in。spec 声明 `supply_facets` 只写 runtime 绑定，不翻 `enabled`。
- `enabled=false`（默认）⇒ 零 IO、零注入，行为逐字不变。

### 决策 3：三过滤 + facet 绑定 = spec 元数据 `supply_facets:`

```
supply_facets: 安全, owasp-agentic-2026   # 顶部元数据行；占位行/仅注释不启用
```

- `spec.py` 解析该行（同 `instance_id`/`acceptance_tests` 的剥行内注释纪律）。
- cli 非空 ⇒ 写 runtime `_supply_facets` + meta.json `supply_facets`（resume 生效）；**不**自动启用 `asset_supply`。
- 过滤规则：`human_review == "approved"` ∧ `stale is not True` ∧（声明了 facets 时）卡 facets ∩ 声明 facets 非空。
- **未声明 facets ⇒ 不做 facet 过滤**（与生产者 `wiki_export.py`「无 `--facet` = 全量投影」语义一致）；approved/非 stale 两道门始终生效。
- facet 值归一兼容逗号/中文逗号/顿号分隔；大小写不敏感。

### 决策 4：注入点 = executor TASK.md（历史卡后、上游上下文前）

操作指南原写「spec_test_agent/agents.py architect 角色的输入段」——实测该路径不存在：`agent_go/agents.py` 只是 Agent 类型配置加载器（无 prompt 组装），`agent_go/spec_test_agent.py` 是**验收测试起草器**（不是 solver）。agent_go 唯一已验证的 solver 输入面是 executor 的 `_build_task_md`（I-4 先例），因此本决策落在 TASK.md：

```
## Spec 约束 → ## 实例历史卡（I-4）→ ## 供给参考（I-7）→ ## 上游子任务上下文
```

planner prompt（plan 生成阶段）注入是另一条可选面，本版**未做**（留给后续按需评估；不改 plan 输出契约）。

### 决策 5：渲染内容 = 三件套（各自独立 fail-open）

```markdown
## 供给参考（跨仓资产投影，I-7 asset-supply/v1；仅供参考）

- 口径：…跨实例泛化策略参考，不是本任务答案…

### 任务分型（typology/v1）
- 实例：`0ea40e09`；分型：`B`（信息响应，confidence 77）；历史 episodes N 次：resolved X / failed Y
- 提示：<方向级提示>

### 可复用过程模式（pattern-registry/v1，validated）
- PT-idle-invariant: <statement>

### 知识卡参考（wiki-export，approved）
- `page.md` — facets: 安全 / …；来源：raw/...#page=9
```

- **typology**：只取 type/confidence/episodes 计数；方向提示 `_TYPE_NOTES` **逐字镜像** swe-eval `scripts/supply_router.py`（契约 I-7 的 type 枚举同步点）。不渲染 `detail.solve_classes` 等更细面。
- **patterns**：只取 `status==validated` 且 `statement` 非空的条目，按 id 排序，`max_patterns` 封顶（契约：patterns 增删属生产者内部，消费侧只认 status）。
- **wiki cards**：只渲染 page/facets/source 指针，`max_cards` 封顶；**不读正文、不渲染 body**。
- 无任何内容 → None（无空标题段）。

### 决策 6：泄漏边界（与 I-7 契约一致）

1. **只读投影件，不读 wiki 原始页**（原始页含 `human_review=pending` 未过审内容；治理层裁决 §9.6）。
2. 投影件已过生产者**出口三检**（R-10 f2p 用例名全扫 / facet 完整性 / freshness 90 天）；本模块不补信息。
3. 跨仓供给的定位是「跨实例泛化策略参考」（型/模式/历史计数），**R8 禁实例捷径仍适用**；渲染文本显式声明「不是本任务答案，以仓库真实行为与验收标准为准」。
4. 与 I-6（L5 验收测试注入）正交：L5 的完整验收测试可见性是合法开发域输入，本接口不改变它。

### 决策 7：版本纪律

- I-7 投影行**字段增删=兼容**（读取侧只取已知字段、容忍未知字段）；**删字段/type 枚举变=breaking**（须双侧同步）；**facet 词表增删须通报**。
- `_TYPE_NOTES` 与生产者 `supply_router.py` 是**双侧同步点**；type 枚举变更时同步本模块。
- patterns 只按 `status==validated` 过滤，不硬编码条目。

## 后果

- 默认关：零 IO、零注入、零回归风险；回滚 = `asset_supply.enabled=false`（或删段）→ 行为逐字归零。
- 当前真实仓**行使输出 0 卡**（10 卡全 pending）——机械门正确；验收用例用 fixture 覆盖 approved 路径，真仓冒烟只断言 schema 与门不变量。
- **无 PyYAML 环境**：模式段跳过（其余段正常）。若需确定性全量供给，建议生产者后续增 `registry.json` 投影（本版不改对方仓）。
- 未做：planner prompt 注入、type-card `.md` 正文读取（三件套之外）、知识卡正文跨仓（治理边界外）。

## 测试

- `tests/test_supply_consumer.py`：三件套读取/三过滤/渲染边界/fail-open/配置漂移/真仓投影 schema 冒烟（路径缺席 skip）。
- `tests/test_supply_consumer_wiring.py`：`_build_task_md` 注入位置（Spec 约束后、历史卡后）、pending 门、坏路径 fail-open、`supply_facets` 解析与模板说明。
