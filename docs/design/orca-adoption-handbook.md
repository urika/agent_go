# Orca 接管手册（ADR-027 D7）

> 适用：失败子任务的现场已保留、需要人在 Orca 里拉起会话进场修复的场景。
> 相关：[operator-surfaces.md](operator-surfaces.md)（操作面总览）、[cli-commands.md](cli-commands.md)（命令全集）。

## ① 何时用接管

仅当**子任务失败且现场被保留**时使用接管：worktree、分支与中间产物还在（`agent_go inspect <task-id>` 可查），且问题适合由人驱动 Orca 会话来修。自动重试能解决、或直接 `resume` 能续跑的情形都不必接管——接管是"机器修不动、人来修"的例外通道，不是常规操作。

## ② 前置条件

- 任务所属仓库已登记进 Orca（主检出路径可被解析出卡片归属）。
- Orca 清理规则对该任务的 worktree 评估结果为 `keep`；若已被判 `clean` 清掉，现场不复存在，无从接管。
- 接管前先由人运行 `orca workspace cleanup preview --json`，确认该 worktree 的 `evaluation.action` 为 `keep`——`agent_go orca adopt` 会自动核对这一点，但人工先看一眼可避免白跑。

## ③ 操作步骤

1. `agent_go orca adopt --task <id>`：写 `.adopted` 在用标记，并打印 `orca agent launch` 启动命令（可加 `--sub <sub_id>` 只接管一个子任务）。
2. 由人手动执行这条 `orca agent launch` 命令，在失败子任务的 worktree 里拉起会话进行修复。
3. 修复提交留在子任务分支上——agent_go 不替人拉起、不合并、也不把修复当验收。
4. `agent_go orca release --task <id>`：解除接管标记。
5. `agent_go resume <id>`：续跑任务。

## ④ 注意事项

- `.adopted` 标记会被 agent_go 的 clean 清理跳过——即 `agent_go clean` 命令与 Web 台的清理任务目录功能都不会动被接管的任务（此处的 clean 指 agent_go 侧清理，与 Orca 自身的清理规则无关），接管期间现场不会被误清理；`release` 之后 clean 才会清这个任务。
- 拉起的会话使用你自己的 Claude 配置，不走 agent_go 的模型路由与计量。
- **会话内的 Orca 操作走 `orca-cli` 技能**（拉起会话的 Claude 环境自带，`$orca-cli` / `$orchestration` 触发；内容为 discovery stub，运行时向 `orca` 可执行文件取版本匹配指南）：读/等/发终端、评论、开关面板都用它，不要裸 `git worktree` 或 ad hoc PTY 摸 Orca 状态。
- **边界与 ADR-027 一致**：接管会话里只做修复与本地提交；不做合并（merge 仍走 agent_go 人工门）、不代 agent_go 做验收判定。`orchestration` 技能（Orca worker fan-out）在接管会话中**不用于**分发 agent_go 的开发任务——那会与 agent_go 自身管线形成双编排（ADR-027 单接缝原则）；它只在 EXP-ORC（ORC-4）对照实验的 Orca 委派臂中使用。
- 接管结束后执行 `orca terminal close` 关闭面板，避免残留会话占着 worktree。

