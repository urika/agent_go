# ADR-021: 自引用开发隔离与子命令注册器

> 状态：**Accepted**（2026-10-27）
> 依据：自引用运行实测五次失败（2026-10-27 SDD 首次尝试）；三阶段隔离方案设计评审通过
> 关联：[runtime-design-decisions.md §自引用开发隔离](../runtime-design-decisions.md)、[ADR-020](ADR-020-long-run-durable-state.md)（长跑耐久态）

## 背景

agent_go 作为编排工具，当目标仓库为自身时（自引用开发），出现五类问题：

| 问题 | 根因 | 严重度 |
|---|---|---|
| 脏仓 prompt 在 nohup 下卡死 | 交互提示与非交互不兼容 | 低 |
| Greenfield 路径被 L1 门拒 | L1 路径检查未考虑新建文件 | 低 |
| worktree 指向 fixture 而非主仓 | bench 模式绑定 fixture 结构 | 中 |
| 规划阶段挂起 | plan_api 依赖的代理被并行会话拖慢 | 中 |
| 僵尸任务（meta 停在 EXECUTING） | 父进程退出时结果未回收 | 高 |

核心问题：**agent_go 不知道自己在操作自己**——核心模块被修改时会影响正在运行的进程。

## 决策

### 决策 1：三层自动隔离（不做完全禁止，不要求用户标记）

| 层 | 机制 | 位置 |
|---|---|---|
| **自动检测** | 内容标记（`agent_go/cli.py`+`config.py`+`pipeline.py` 三文件共存）→ `config["_self_dev"]=True` | `cli.py` repo 解析后 |
| **核心文件硬阻断** | `SELF_DEV_CORE_FILES`（8 模块）→ `self_dev_core_file_violation` plan gate（不可自动修复） | `planning.py` validate_plan_quality |
| **安全配置覆盖** | 强制 `auto_confirm=False` + `max_retries≤2` + `evaluator=on` + `skills.auto_discover=False` | `cli.py` config 加载后 |

**不禁止自引用的理由**：Dogfooding 是发现 bug 的最佳途径（本次发现 5 个）。
**不要求用户标记的理由**：自动检测更安全（用户可能忘记标记）。

**核心文件集**（8 模块，可经 `SELF_DEV_CORE_FILES` 常量调整）：
`pipeline.py`、`executor.py`、`subtask.py`、`config.py`、`spec.py`、`planning.py`、`cli.py`、`delivery.py`

**非核心文件不阻断**（81/89 个模块可自由修改）：docs/、tests/、tools/、web/、所有非核心 .py。

### 决策 2：子命令注册器模式（消除接线缺口）

**问题**：cli.py 在核心保护集内 → 新增子命令被阻断 → 新模块成为"孤岛"。

**方案**：`agent_go/commands/` 插件目录 + `_discover_subcommands()` 自动发现。

```
agent_go/commands/
  __init__.py     # 说明文档
  hello.py        # 演示插件
  my_feature.py   # ← 新增子命令只需创建此文件
```

插件约定：
```python
def register(subparsers, dispatch_map):
    parser = subparsers.add_parser("my-feature", help="...")
    parser.add_argument("--input", required=True)
    dispatch_map["my-feature"] = cmd_my_feature

def cmd_my_feature(args):
    from agent_go.console import _LazyConsole
    _LazyConsole().force("...")
```

- `_PLUGINS` 分发表由 `main()` else 分支消费
- 导入失败 fail-open（插件损坏不阻断主 CLI）
- **零 cli.py 修改**——自引用开发全链路自治（模块 → commands/ → CLI 可用）

### 决策 3：Greenfield 路径标记

§3 范围中标「(新建)」的路径豁免 L1 存在性检查（`extract_new_files()`）——确定性标记，零 LLM。未标记的缺失路径仍报错（防止拼写错误）。

### 决策 4：meta.json 自引用标记

```json
{
  "self_development": {
    "detected": true,
    "enforced_gates": ["self_dev_core_file_violation"],
    "config_overrides": ["auto_confirm=False", "max_retries<=2", ...]
  }
}
```

下游消费：`trust`（自引用任务不计入正常 Stage D 统计）、`review`（提示额外审查）、`show`（显示标记）。

## 备选方案（已否决）

| 方案 | 否决理由 |
|---|---|
| 完全禁止自引用 | Dogfooding 价值高；问题可修不需要极端 |
| 手动 `--self-dev` flag | 用户可能忘记标记 |
| Bootstrap 链（Go 编译器模式） | 当前阶段过度工程 |
| 修改 bench 支持非 fixture 仓库 | bench 架构假设合理；自引用用 `run` 不用 `bench` |

## 后果

- **正面**：自引用开发从"五次全败"变为"非核心变更可全链路自治"；核心模块保护消除运行中突变风险；注册器模式使新增子命令的边际成本降为零。
- **负面**：核心模块（8 个）变更必须直接实现（不经 agent_go 编排）——这是有意的保守。
- **风险**：`_SELF_DEV_MARKERS` 内容标记法可能误报（外部仓库碰巧有同名文件）——概率极低（三文件共存），可接受。

## 实施

- 自引用隔离：commit `fd77dca`（2026-10-27）——182 测试全绿
- 注册器模式：commit `a7efc35`（2026-10-27）——268 测试全绿
- 测试：`tests/test_planning.py::TestSelfDevCoreFileGate`（3 例）、`tests/test_spec.py::TestGreenfieldPathExempt`（2 例）、`tests/test_command_registry.py`（5 例）
