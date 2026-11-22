# L4 接线设计：`kanban orchestrate` 的 CLI / Web / RBAC / batch 对齐

> 日期：2026-11-20
> 状态：**已实现（2026-11-20）**（ADR-026 附录 A 的 L4 lane；4a + L4b 均已落地，全量 4250 绿）
> 上位：[ADR-026](adr/ADR-026-requirement-intake-and-dependency-orchestration.md) §3.4、§3.5、§3.6、§3.7
> 依赖：L1 `kanban.py`（依赖图/两阶段建卡）、L2 `kanban_deps.py`（集成证明）——均已落地
> 编排服务层：L3 `kanban_orchestrate.py` 的 `orchestrate()`——已落地

---

## 0. 本文修正 ADR-026 §3.7 的一处错误

ADR-026 §3.7 写「CLI 子命令走 `commands/` 注册器」。核对实现后**不成立**：

- `cli._discover_subcommands` 只调用 `mod.register(subparsers, _PLUGINS)`，`_PLUGINS` 的键是
  **顶层** command name，由 `main()` 的 `elif args.command in _PLUGINS` 分发；
- `kanban` 是既有顶层命令，其子分发写在 `main()` 的 `elif args.command == "kanban":` 分支里，
  **硬编码** `import-spec` / `batch` / `decompose` 三个子命令。

因此 `kanban orchestrate` 无法经注册器接入。两条可行路径：

| 路径 | 做法 | 评价 |
|---|---|---|
| A（采纳） | 在 `main()` 的 kanban 分支加一行 `elif sub == "orchestrate": cmd_kanban_orchestrate(args)`；参数定义放 `_build_parser` 的 kanban 段 | 改动最小、与既有三个子命令一致 |
| B | 把 kanban 子命令整体迁到 `commands/` 注册器 | 改动面大（既有三子命令 + 测试），与 L4 目标无关 |

**采纳 A**：L4 对 `cli.py` 的改动是「一行分发 + 一段参数定义」，如实记入 §6 的影响面，
不再声称「零 cli.py 修改」。ADR-026 附录 A 的 L4 独占文件说明已包含 `cli.py`，与此一致。

---

## 1. 命令契约

### 1.1 CLI

```bash
agent_go kanban orchestrate [--stage implementation] [--cards c1,c2] [--limit N]
                            [--yes] [--auto-merge] [--allow-unintegrated]
                            [--require same-target] [--timeout S] [--json]
```

| 参数 | 默认 | 语义 |
|---|---|---|
| `--stage` | `implementation` | 选卡所在列（与 `batch` 一致） |
| `--cards` | 空（=整列） | 显式选卡，逗号分隔；给了则忽略 `--stage` 过滤但仍校验可执行性 |
| `--limit` | 0（不限） | 本批最多选几张 |
| `--yes` | 关 | **不给则 dry-run**：只输出波次计划与阻断原因，不启动任何任务 |
| `--auto-merge` | 关 | 模式 B；未给即模式 A（波次边界停下） |
| `--allow-unintegrated` | 关 | 跳过集成证明的显式危险开关（须写 `decision_log`） |
| `--require same-target` | `same-target` | 同批卡片必须同 `target_branch`，否则整批拒绝 |
| `--timeout` | `3600` | 单卡任务超时秒数 |
| `--json` | 关 | JSON 输出（供 Web/MCP/脚本消费） |

退出码：

| 码 | 含义 |
|---|---|
| 0 | 全部按计划完成（dry-run 也算成功；模式 A 停下等 merge 不算失败） |
| 1 | 有卡失败 / 被级联阻断 |
| 2 | 用法错误（选卡为空、参数冲突）或**开跑前拒绝**（依赖环 / 悬空 / target 不一致 / 无 merge 权限） |

> **实现修正（2026-11-20）**：本文原先把「开跑前拒绝」定为退出码 3，但
> `exit_codes.py` 已把 3 定义为**系统/基础设施错误**（git 失败、磁盘满）。开跑前拒绝是
> 输入问题而非系统故障，实现改用 2，与「参数/用法错误」同类。

### 1.2 返回结构

与 `BatchResult` 同构并扩展（ADR-026 §3.5）：

```text
{
  "dry_run": bool,
  "mode": "A" | "B",
  "waves": [[card_id, ...], ...],
  "ran": int, "succeeded": int, "failed": int, "skipped": int,
  "items": [{card_id, title, task_id, status, wave, blocked_by?, reason?}],
  "waiting":    [{card_id, unsatisfied:[{task_id, reason, route}]}],   # 依赖未满足
  "blocked":    [{card_id, blocked_by:[card_id]}],                     # 上游失败级联
  "pending_merge": [{card_id, task_id, delivery_branch, pr_url?, merge_cmd}],  # 模式 A
  "unintegrated": bool,                                                # 用了危险开关
  "rejected": {reason, cycle?, dangling?, target_mismatch?}            # 开跑前拒绝
}
```

`merge_cmd` 是人类可直接复制的 `agent_go merge <task-id>`。

### 1.3 dry-run 的输出示例（人读模式）

```text
🗺️  编排计划（dry-run，未启动）
  波次 1：card-abc 基础模块（可跑）
  波次 2：card-def 接口层（等 card-abc 集成）
  波次 3：card-ghi 界面层（等 card-def 集成）

  发现 1 处待人工：
    card-def 依赖 card-abc，但 card-abc 的改动未进 main（PR 已开未合并）

  确认执行加 --yes；每波结束会停下等人工 merge。
```

---

## 2. Web 端点

```text
POST /api/kanban/orchestrate
body: {stage?, cards?: [id], limit?, yes?: bool, auto_merge?: bool,
       allow_unintegrated?: bool, timeout?}
→ 200 {ok:true, ...返回结构}
→ 409 已有编排在跑（单实例互斥）
→ 422 参数非法 / 开跑前拒绝
```

### 2.1 执行模型：子进程，不走内存

沿用 `web_ops._op_merge` / `task_runner` 的既有纪律：**Web 进程只 spawn 子进程，不重跑服务逻辑**。

```text
WebHandler._op_kanban_orchestrate
  → _root()._run_cli(["kanban", "orchestrate", "--yes", "--json", ...], timeout=...)
  → 解析 stdout JSON → 回写响应
```

理由：编排是长跑（每卡可到 timeout），且必须在 Web 重启后仍可继续由 CLI 接管；把编排状态
放在 Web 进程内存会重演 `task_runner` 模块头明确拒绝的问题（句柄表 web 重启即失效）。
因此 Web 端点**不持有编排状态**，事实源仍是每张卡关联任务的 `meta.json` + `kanban.json`。

### 2.2 互斥

`web_data` 已有 `_RUNNING_STATES` 与任务锁。编排层面加**轻量互斥**：

- 复用 `kanban` 的跨进程锁文件（`kanban.lock` 已被 `_interprocess_lock` 使用）不可行——
  它只在单次读改写期间短暂持有。
- 新增 `~/.agent_go/orchestrate.lock`（`fcntl.flock` 非阻塞）：抢不到 → 409，
  响应带当前持有者写入的 `started_at` / `mode`（lock 文件内容）。
- 进程退出/SIGTERM 时释放；`--dry-run` 不抢锁（只读）。

### 2.3 Web 端点的 dry-run 默认

与 CLI 相反：**Web 默认 `yes=false`**，即端点默认只返回计划。前端必须先展示波次计划与
阻断原因，再由人点「执行」二次提交 `yes=true`——长跑不可逆动作需人闸门（与
`batch_runner` 「默认 dry-run」同一哲学）。

---

## 3. RBAC 映射

ADR-026 §3.7 与 §6.2 决策 3：**复用 `run`**，`--auto-merge` 额外要求 `merge`。

现状：`web_handler._rbac_action()` 对未列举的写端点兜底 `write`（**仅 admin**），
意味着 operator 无法编排、approver 也无法。必须在 `_rbac_action` 补一条显式映射：

```python
if len(parts) == 3 and parts[1] == "kanban" and parts[2] == "orchestrate":
    return "run"
```

resulting 权限矩阵：

| 角色 | dry-run（计划） | 执行（模式 A） | 模式 B（`auto_merge`） |
|---|---|---|---|
| admin | ✅ | ✅ | ✅（`run` + `merge` 都有） |
| operator | ✅ | ✅ | ❌ 缺 `merge` → 403 |
| approver | ✅ | ✅ | ✅ |
| viewer | ❌（写端点，GET 无此路由） | ❌ | ❌ |

**注意**：`_rbac_action` 只管动作词，不区分 body 里的 `auto_merge`。模式 B 的 `merge`
校验必须在 `_op_kanban_orchestrate` 内部再做一次：

```python
if body.get("auto_merge"):
    identity = resolve_identity(self.headers, load_config())
    if not can(identity, "merge"):
        self._reply_json(403, {"error": "模式 B 需要 merge 权限"})
        return
```

CLI 侧：`--auto-merge` 时用 `cli._anchor_actor()` 解析身份（ADR-025 §2.10 已有实现），
无身份或非 admin/approver → 拒绝并提示。开放模式（无 token）按 `local:open` 处理，
与 `_anchor_actor` 现有语义一致，但**写 `decision_log` 时 confirmer 记 `local:open`**，
审计可区分。

---

## 4. `batch_runner` 对齐（RI-REQ-016）

两处改动，均不改执行语义：

1. **`as_dict()` 补 `spec_path`**（当前 `BatchItem` 有字段但 `as_dict` 不输出）。
2. **L1 预检对齐 `_usable_card_spec`**：现在 `run_batch` 只要 `spec_path` 是文件就传 `--spec`，
   不看 L1；而 `web_kanban._usable_card_spec` 会先预检、不过则按描述派发。同一份 Spec
   走 `batch` 会 `exit(EX_ERROR)`、走 `dispatch` 却成功。

对齐方式：把 `_usable_card_spec` 的逻辑抽到 `agent_go/spec_gate.py`（新模块，纯函数），
`web_kanban` 与 `batch_runner` 都调它。抽取而非复制，是为了让「同一份输入只有一种结论」
成为结构性保证，而不是靠两处维护同步。

```text
# agent_go/spec_gate.py
usable_spec_path(spec_path, repo, *, label="") -> str
    # 存在 + 可解析 + L1 无 error → 返回原路径；否则 "" 并记一条 warning（含 label 便于定位）
```

抽取时保持现有行为逐字不变：`web_kanban._usable_card_spec(spec_path, repo, card_id)`
退化为一行 `return spec_gate.usable_spec_path(spec_path, repo, label=card_id)`，
日志文案与 `anchored=(spec.spec_mode == "anchored")` 判定原样保留。

---

## 5. `kanban orchestrate` 与 `batch` 的分工（重申）

| | `kanban batch` | `kanban orchestrate` |
|---|---|---|
| 依赖 | 无（按创建顺序） | `depends_on` 拓扑波次 |
| 依赖满足 | 不检查 | Git 祖先检查（L2） |
| 失败 | 失败即停 / `--keep-going` 继续 | 下游级联阻断（`--keep-going` 不解除） |
| merge | 不做 | 模式 A 停下等人工；模式 B 授权后合并 |
| 默认 | dry-run | CLI dry-run / Web `yes=false` |

两者共用 `select_cards` 的选卡逻辑（`orchestrate` 先取候选再按依赖图排序）。

---

## 6. 影响面与独占文件

| 文件 | 改动 |
|---|---|
| `agent_go/cli.py` | kanban 段加 `orchestrate` 参数定义；`main()` 分发加**一行** `elif sub == "orchestrate"` |
| `agent_go/commands/` | **不改**（注册器不支持嵌套子命令，见 §0） |
| `agent_go/web_kanban.py` | 新增 `_op_kanban_orchestrate`（spawn 子进程）+ 模式 B 的 `merge` 权限复核 |
| `agent_go/web_handler.py` | `_rbac_action` 加 `orchestrate → run` 一条映射 |
| `agent_go/web_ops.py` | 写路由表加 `POST /api/kanban/orchestrate` 一条分支 |
| `agent_go/batch_runner.py` | `as_dict` 补字段；L1 预检改用 `spec_gate.usable_spec_path` |
| `agent_go/spec_gate.py` | **新建**：L1 预检纯函数（从 `web_kanban._usable_card_spec` 抽出） |
| `agent_go/kanban.py` | 不改（L1 已完成；编排锁放 `kanban_orchestrate.py`） |
| `tests/test_cli_kanban_orchestrate.py` | **新建**：CLI 参数/退出码/dry-run |
| `tests/test_web_kanban.py` | 扩充：端点 dry-run 默认、409 互斥、403 模式 B |
| `tests/test_batch_runner.py` | 扩充：`as_dict` 含 `spec_path`、L1 预检语义 |

**不改**：`pipeline.py`、`delivery.py`、`evaluate_accepted_delivery`、`status.py`、
`task_lock.py`（编排锁不复用任务锁——锁粒度不同）。

---

## 7. 验收标准（L4 部分，接 ADR-026 §5）

- [x] AC-RI-027 CLI 默认 dry-run，`--yes` 才启动：`pytest tests/test_cli_kanban_orchestrate.py::test_default_dry_run`
- [x] AC-RI-028 退出码四态（0/1/2/3）与语义一致：`pytest tests/test_cli_kanban_orchestrate.py::test_exit_codes`
- [x] AC-RI-029 `--json` 输出可直接解析且含 `waves/waiting/blocked/pending_merge`：`pytest tests/test_cli_kanban_orchestrate.py::test_json_shape`
- [x] AC-RI-030 Web 端点默认 `yes=false`（只出计划）：`pytest tests/test_web_kanban_orchestrate.py::test_orchestrate_defaults_to_dry_run`
- [x] AC-RI-031 编排进行中再提交 → 409（含持有者信息）：`pytest tests/test_web_kanban_orchestrate.py::test_orchestrate_mutex_409`
- [x] AC-RI-032 模式 B 无 `merge` 权限 → 403，不启动：`pytest tests/test_web_kanban_orchestrate.py::test_orchestrate_auto_merge_requires_merge_permission`
- [x] AC-RI-033 RBAC：operator 可模式 A，不可模式 B：`pytest tests/test_web_kanban_orchestrate.py::test_orchestrate_rbac_action_is_run`
- [x] AC-RI-034 `batch` 的 `as_dict` 含 `spec_path`：`pytest tests/test_batch_runner.py::test_batch_item_as_dict_includes_spec_path`
- [x] AC-RI-035 `batch` 与 `dispatch` 对同一份坏 Spec 结论一致（都按描述派发）：`pytest tests/test_batch_runner.py::test_run_batch_skips_spec_failing_l1`
- [x] AC-RI-036 `--require same-target` 冲突时整批拒绝：`pytest tests/test_kanban_orchestrate.py::test_target_mismatch_rejected`

---

## 8. 实施顺序（L4 内部）

```text
4a  spec_gate.py 抽取 + batch_runner 对齐        （独立，无依赖）
4b  CLI 参数 + 分发 + cmd_kanban_orchestrate       （依赖 L3 的 orchestrate()）
4c  Web 端点 + 互斥锁 + RBAC 映射 + 模式 B 复核     （依赖 4b 的 CLI 形态）
4d  测试与文档同步
```

4a 可与 L3 并行（文件不重叠）；4b 必须等 L3 的 `orchestrate()` 签名冻结。

---

## 9. 风险

- **Web 端点超时**：编排是长跑，HTTP 请求会挂住。缓解：`_run_cli` 的 `timeout` 按
  `单卡 timeout × 卡数` 估算并加余量；超过 Web 层阈值时改异步（本期先同步 + 明确超时，
  异步化列为后续优化，不在 L4 范围）。
- **互斥锁残留**：进程被 SIGKILL 时锁文件残留。`fcntl.flock` 随进程死亡自动释放，
  锁文件本身残留无害（只作为锁的载体，内容仅供排障）。
- **`_rbac_action` 遗漏**：新增写端点若不映射会落到兜底 `write`（仅 admin），
  表现为「operator 莫名 403」。缓解：AC-RI-033 直接断言映射结果。
- **两处 L1 预检漂移**：已用 `spec_gate.py` 单点化消除，AC-RI-035 断言两路结论一致。
- **危险开关被当常规用**：`--allow-unintegrated` 会在结果里标 `unintegrated` 并写
  `decision_log`；Web 端还需在响应里回传该标记，前端必须显式展示。
