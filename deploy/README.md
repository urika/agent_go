# agent_go 部署指南（单机 → 部门级）

> **诚实声明：本文全部数字（内存、磁盘、并发、人数）均为估算基线，未经 bench 校准。**
> 上量前请以 `agent_go eval bench`（`docs/design/` 计量文档）与实际仓库规模实测复核。

本文件给出两档部署画像。所有路径/端口/鉴权语义以代码为准：
web 默认 `127.0.0.1:8091`（`agent_go/cli.py`、`agent_go/web_server.py serve_web`）。

## 画像一：单机（个人 / 1–3 人）

| 项 | 建议基线 | 依据 |
|---|---|---|
| 内存 | 8 GB（≥4 GB 可跑小仓库） | agent_go 进程本身很轻（stdlib）；大头是并发的 claude 子进程与 LLM 等待 |
| 磁盘 | 仓库工作区大小 × 5 + 10 GB | worktree 与主仓共享对象库（见下"worktree 磁盘"），每子任务新增的是**工作区检出**而非整仓拷贝 |
| 并发 | `--parallel 2–3` | ThreadPoolExecutor 拓扑波次并发（`pipeline.py`）；单机瓶颈通常在 claude 子进程与对象库写，不在 CPU |
| 拓扑 | 直接本机运行，web 台默认绑定 `127.0.0.1:8091` + `--admin-token` / `--viewer-token` 双 token | 现状即充分（ADR-016 决策 1：单人场景 token == 本人） |

启动方式：手动运行或 `deploy/agent_go.service`（systemd，默认绑回环）。

## 画像二：部门级（10–50 人）

| 项 | 建议基线 | 依据 |
|---|---|---|
| 内存 | 32 GB 起 | 按 6–10 个并发任务、每任务 `--parallel 3–4` 估算（约 24–40 个并发 claude 子进程）；**估算值，待实测** |
| 磁盘 | 500 GB–1 TB（SSD） | 多仓库 × 多任务 × 失败/阻塞 worktree 保留（`agent_go inspect` 待审），保留量随失败率线性增长，需定期清理 |
| 并发 | 总并发 ≤ 10 任务；单任务 `--parallel 3–4` | gc.auto 禁用后并发 worktree 共享对象库是安全的（见下），但 pack 竞争未消除，并发上限按"先加任务数、再加 parallel"的顺序扩 |
| 拓扑 | 反向代理（nginx/caddy）终结 SSO → agent_go（仅回环监听） | ADR-016 企业路径：受信身份头 + RBAC 四角色（admin/operator/approver/viewer），不引依赖；ADR-017 registry 同步登记每次 spawn |
| 多用户 | 共享 web 台入口与账本（web_audit.jsonl / decision_log.jsonl） | ADR-016：多用户 ≠ 多租户，`~/.agent_go` 仍是单目录单实例 |

### 并发与对象库（引用架构约束）

- 流水线启动前对共享对象库执行 `git config gc.auto 0`，结束后恢复
  （`docs/architecture.md` §并发安全：gc.auto 禁用）——这是 `--parallel` 并发 worktree 的前提。
- `--parallel N` 是 **ThreadPoolExecutor 上的拓扑波次并发**（上游失败/阻塞 → 下游 blocked 跳过），
  不是无界任务池；上调 N 前先确认磁盘（worktree 峰值 = 波内并行子任务数 × 单仓工作区大小）。
- 新并发路径必须评估对象库写竞争（`docs/roadmap.md` 风险表 NFR-8 条目）。

### worktree 磁盘模型（估算）

- 每个子任务一个 worktree：`agent_go/{task_id}/{sub_id}` 分支，共享 `.git` 对象库。
- 增量成本 ≈ 单仓**工作区检出大小**（不含 .git）；上游 tag 以 `git merge` 传入（零拷贝产物传递，ADR-003）。
- 任务成功 → worktree 清理；失败/阻塞 → **保留待审**（`agent_go inspect`）。保留是磁盘的主要不确定项。

## 镜像与容器

```bash
docker build -t agent_go:latest -f deploy/Dockerfile .           # 运行镜像（含 git）
docker build --build-arg INSTALL_DEV=true -t agent_go:dev .      # 附带 pytest（开发镜像）
```

容器内运行前提（镜像不含，按设计外置）：
- `claude` CLI 在 PATH 中（worker 实际执行 `claude -p`），或走 `worker_base_url` 代理路由；
- `AGENT_GO_API_KEY` 环境变量（env 优先于 config.json）；
- `-v` 挂载持久化 `/home/agentgo/.agent_go`，宿主目录属主 uid=1000（镜像内非 root 用户）。

## 数据与备份（引用 AGENTS.md 安全节）

任务数据、metering、configs 全部位于 **`~/.agent_go/`，属用户私有数据，按用户私有对待，
不得进入任何仓库或共享存储明文分发**（AGENTS.md §Security Considerations）。

备份点（按丢失代价排序）：

| 数据 | 位置 | 说明 |
|---|---|---|
| config.json | `~/.agent_go/config.json` | 含 API key 模板（`${VAR}` 从环境解析）；备份需 600 权限保管 |
| 任务账本 | `~/.agent_go/task-<id>/`（meta.json / metering.jsonl / events） | 问责与审计的事实源（commit 边界之外的部分） |
| 跨任务记忆 | `~/.agent_go/problems.jsonl`、`decision_log.jsonl`、`web_audit.jsonl` | 谦逊层与问责平面账本，append-only，可直接 rsync |
| git 对象库 | 各目标仓库 `.git` | worktree/tag 的真源；worktree 可随时重建，对象库必须备份 |

建议：低频全量（周）+ 账本类 jsonl 高频增量（cron rsync）；备份介质按用户私有数据同等权限管控。

## 相关

- ADR：[ADR-016 身份与多用户](../docs/design/adr/ADR-016-identity-multiuser.md)、
  [ADR-017 责任注册表](../docs/design/adr/ADR-017-responsibility-registry.md)、
  [ADR-003 DAG/Artifact](../docs/design/adr/ADR-003-dag-artifact-transfer.md)
- 架构：`docs/architecture.md` §数据持久化、§并发安全
- CLI 全量命令：`docs/design/cli-commands.md`；配置字段：`docs/design/config-schema.md`
