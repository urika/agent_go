# Task Spec: rules CLI Run 1 — CLI 骨架 + list/show 命令

task_type: feature
budget: 0.50

## 1. 目标（做什么）*

为 agent_go 新增 `agent_go rules` 一等子命令组（本 Run 只做骨架 + list/show）。REQ 编号：

- REQ-001 CLI 子命令分发骨架：`agent_go rules` 不带子命令时显示 help；带未知子命令时报错并提示可用命令
- REQ-002 `agent_go rules list`：列出 `~/.agent_go/rules/rules.jsonl` 中全部规则（ID、条件、状态 active/shadow、覆盖数），支持 `--json` 输出结构化结果
- REQ-003 `agent_go rules show <rule_id>`：显示单条规则详情（完整 DSL 定义、来源标签、影子/生效状态、holdout_sha）；不存在时报错 exit 1
- REQ-004 新增测试文件 `tests/test_rules_cli.py`：覆盖 list（空清单/有规则/--json）、show（存在/不存在）、未知子命令，≥8 例测试

## 2. 动机（为什么）*

`agent_go/rule_set.py` P0 已落地（受限 DSL、清单、影子→生效两态、41 例测试），但仅可通过 `python3 -m agent_go.rule_set` 调用——不是一等 CLI 子命令。产品化需要 `agent_go rules` 命令组，这是五命令组（list/show/validate/replay/promote）的第一步。

## 3. 范围（动哪里，不动哪里）*

### 需要改动的文件/模块

- `agent_go/cli.py`（新增 `rules` 子命令注册与分发；新建 `tests/test_rules_cli.py` 测试文件）

### 明确不动的区域

- `agent_go/pipeline.py`、`agent_go/executor.py`、`agent_go/subtask.py`
- `agent_go/rule_set.py` 的既有函数签名与行为（只 import 复用，不修改）
- `agent_go/web_server.py` 及 web 子模块
- `agent_go/mcp_server.py`

## 4. 约束

- 复用 `agent_go/rule_set.py` 既有纯函数（`load_rules`、`parse_rule` 等），不重写底层逻辑
- 所有用户面输出通过 `Console` 类（`agent_go/console.py`），不用 bare print
- 子命令注册模式照抄 `agent_go problems` 或 `agent_go trust` 的先例（subparsers.add_parser + set_defaults）
- `--json` 输出为合法 JSON（ensure_ascii=False），可直接 pipe 到 jq
- 不新增外部依赖

## 5. 验收标准（怎么算做完）*

- [ ] AC-001 `agent_go rules list` 输出规则清单（空清单时提示"暂无规则"）：`pytest tests/test_rules_cli.py -k test_list`
- [ ] AC-002 `agent_go rules list --json` 输出 JSON 数组：`pytest tests/test_rules_cli.py -k test_list_json`
- [ ] AC-003 `agent_go rules show <id>` 输出规则详情：`pytest tests/test_rules_cli.py -k test_show`
- [ ] AC-004 `agent_go rules show <不存在的id>` 报错 exit 1：`pytest tests/test_rules_cli.py -k test_show_not_found`
- [ ] AC-005 `agent_go rules` 无子命令显示 help exit 0：`pytest tests/test_rules_cli.py -k test_no_subcommand`
- [ ] AC-006 未知子命令报错 exit 2：`pytest tests/test_rules_cli.py -k test_unknown`
- [ ] AC-007 全量测试通过：`pytest tests/test_rules_cli.py tests/test_rule_set.py -q` 全绿
- [ ] AC-008 ruff 零新增报错：`ruff check agent_go/cli.py --select=E,F,W --ignore=E501`

## 6. 参考资料

- `agent_go/rule_set.py`（底层实现：load_rules/parse_rule/RuleSet 等）
- `agent_go/cli.py` 既有子命令注册模式（搜 `problems` 或 `trust` 子命令）
- `agent_go/console.py` Console 类
- `tests/test_rule_set.py`（底层 41 例测试，了解数据结构）
- `docs/design/rule-set-pipeline-design-20261005.md`（管线概念设计）

## 7. 已知风险

- `cli.py` 已有大量子命令（run/resume/list/show/...约 30 个）——新增 `rules` 需确认与现有 `list`/`show` 不冲突（`rules` 是独立子命令组，不会冲突）
- `~/.agent_go/rules/rules.jsonl` 可能不存在（P0 落地后默认无规则文件）——list 需处理空文件/不存在文件场景
- Console 类可能需要从子命令函数内实例化（查看 problems 子命令先例确认用法）
