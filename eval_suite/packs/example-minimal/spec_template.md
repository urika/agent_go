# Task Spec：example-minimal 场景包示例

## 1. 目标（做什么）

示例场景包的最小任务模板：按场景替换本节，写清本次要完成的一件事（如：修复某个失败用例）。

## 2. 动机（为什么）

演示场景包如何通过 pack.json 的 spec_template 字段注入 Task Spec。真实业务场景在此写明驱动原因与预期收益。

## 3. 范围（动哪里，不动哪里）

需要改动：按场景填写，如 `agent_go/某模块.py`、`tests/test_某模块.py`。
不要动：CI 配置、其他无关模块、本场景包目录本身。

## 4. 约束

- 运行时仅用 stdlib，禁止引入第三方依赖。
- 所有用户可见输出走 Console，不使用裸 print()。

## 5. 验收标准（怎么算做完）

- AC-1: `pytest tests/ -q` 全部通过（该命令已列入包的 verification_commands 白名单预检）。
- AC-2: 改动范围不超过第 3 节所列文件。

## 6. 参考资料

- `agent_go/packs.py`（pack 加载与合并内核）
- `docs/design/cli-commands.md`（命令参考）

## 7. 已知风险

- 示例包仅用于演示与冒烟，不承载真实业务语义；误用于生产任务时应人工确认。
