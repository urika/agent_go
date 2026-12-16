# agent_go 接口规格速查

> 浓缩自 19 份独立 SPEC。每个模块列出公共接口签名和一行说明。
> **快照日期：2026-08-09** — 接口签名和当前核心模块已对齐源码。详细流程见 `design/functional-architecture.md`，交付/验证契约见对应设计文档。

## cli.py — CLI 入口

```
cmd_run(args)            → Plan → Execute 主流程
cmd_resume(args)         → 中断恢复
cmd_recover(args)        → SIGKILL 后从 worktree 重建 meta.json (--dry-run 只扫描)
cmd_list()               → 列出历史任务
cmd_show(args)           → 查看任务详情
cmd_status(args)         → 实时监控 (--watch / --no-tui)
cmd_pr(args)             → PR 交付 (M1.2)：推 delivery_branch (--push)，gh pr create --head/--base，失败归 delivery_failed
cmd_merge(args)          → 显式交付 (M1.2)：merge delivery_branch 到 target_branch，记录 explicit_merge_commit
cmd_review(args)         → 审查任务结果(--task/--approve/--reject/--changes-requested) 或代码
cmd_config()             → 查看/编辑配置
cmd_clean()              → 清理任务目录和 tags
cmd_skills()             → 列出已安装 Skill (list / show <name>)
cmd_agents()             → 列出 Agent 类型
cmd_cache(args)          → Plan 缓存管理 (list/clean/clear/stats)
cmd_inspect(args)        → 查看保留的 worktree 现场 (failed/blocked)
cmd_router(args)         → 角色感知模型路由配置 (show/enable/disable/set-role)
 cmd_checkpoint(args)     → 检查点快照管理 (list/restore/delete)
 cmd_governance(args)     → M1.4 SDD 治理报告 (traceability_matrix + architecture_compliance, --json)
 cmd_eval(args)           → 离线评估 (quality/perf/cost/reliability/ux/gate/bench/models/judge/acceptance/all)
plan-history(args)       → Plan 版本历史
plan-diff(args)          → Plan 版本对比 (--v1/--v2)
replay(args)             → 执行回放时间线 (--json)
ci(args)                 → GitHub Actions workflow 生成 (--dry-run)
mcp(args)                → MCP server (stdio / --http HTTP+SSE)
doctor(args)             → 环境自检 (commands/doctor.py 注册器插件)：config/git/disk 硬项＋orca(软)／effects 队列(信息)，--json；任一硬项失败 EX_ERROR=1
```
`run`/`resume` 支持 `--preserve-worktrees`（保留全部）/ `--no-preserve`（强制清理），
默认仅保留 failed/blocked 子任务的 worktree 供人工审查。
`run` 另支持 `--max-retries` / `--no-verify-block` / `--goal` / `--goal-hook` / `--semantic-eval` /
`--accept-tests` / `--no-accept-tests` / `--agent-loop` / `--interactive` / `--step-confirm` /
`--auto-init` / `--parallel N` / `--remote` / `--spec-mode anchored|off`（Spec-Anchored，opt-in；
CLI 覆盖规格头，`--force` 一律 off）。

## spec.py — Task Spec 解析与 L1 准入门禁 (S11-P0)

```
cmd_spec(args)                           → spec template / validate / show 子命令
  spec template <repo> --output PATH     → 生成 7-section Task Spec 模板
  spec validate <path> <repo>            → L1 确定性准入门禁：必填节/文件路径有效性/验证白名单/长度下限
parse_spec(path)                         → 解析 Task Spec Markdown → dict（§1-§7）
validate_spec_constraints(spec, repo)    → 逐条检查约束（files/do_not_touch/verification/acceptance_criteria）
build_spec_context(spec)                 → 将 Spec 约束转为 Plan prompt 注入文本
```

Spec-Anchored 第一刀（需求 v1.4 §7，交付门不在本刀）：

```
resolve_spec_mode(cli, header, force)    → "anchored" | "off"（validate 与 run 的唯一解析）
parse_ac_declarations(acceptance)        → (逐 AC 声明, 语法违规)；只认冒号后的行尾绑定
write_spec_snapshot(task_dir, bytes)     → (sha256, "spec_snapshots/<hash>.md")；同哈希不得改写
load_spec_snapshot(task_dir, meta)       → {ok, data, relpath, reason}；校验规范路径/符号链接/字节哈希
parse_scope_declaration(§3)              → {in_scope, do_not_touch, errors}
find_scope_violations(paths, in, out)    → 越界路径；目录按完整路径段匹配，do-not-touch 优先
```

`spec validate --spec-mode anchored|off` 与 `run --spec-mode` 共用同一解析；锚定任务
额外检查 AC 行语法与 §3 范围声明。非锚定任务不执行这些检查（语义与历史版本一致）。

```
spec revise --task ID --spec PATH        → 写新快照并把旧哈希记入 meta.spec_revisions[]；
                                           旧 AC 证据因哈希不符失效，状态回到待重验
```

锚定任务的 PR 正文与失败备份 `PR.md` 追加两行：`Spec: <spec_path>`、`Spec-Hash: <hash>`。

## spec_anchor.py — Spec-Anchored 交付门（ADR-025 Accepted）

```
load_anchor_facts(task_dir, scope_result=None, meta=None) → AnchorFacts
  · 唯一读快照 / ac_evidence / deviation / resolutions 的地方；不改交付状态
spec_anchor_gate(facts)                  → (ok, reasons)：纯函数，无 I/O、无模型
evaluate_conjunctive(base, facts)        → 原判定 ∧ 规格门；非锚定原样返回原判定
parse_delivery_evidence(meta)            → (valid|invalid|missing, record)
is_record_distorted(facts)               → 已成功记录缺/错 spec_hash_verified
record_delivery_evidence(meta, ...)      → 写 delivery_evidence（route/pending|pr|merge）
check_delivery_scope(meta, repo, ...)    → 交付前范围 diff（pass|violation|unknown）
```

约定：

- `ac_evidence` 存 `<task_dir>/ac_evidence/<sub-<id>|human>.jsonl`，append-only；
  合并顺序按 `meta.results`，`human` 最后；`evidence_id` 重复即该条无效。
- `verification_results` 由 `meta.results[].verification_results[]` 展平；缺
  `verification_result_id` 或 `commit_hash` 的记录不可作为 AC 证据。
- 门不消费 Skill / 场景包 / instance 历史 / asset-supply / Wiki / jev 等供给产物。
- `trace_status` 只读 `meta.traceability.status`；缺失按 `incomplete` fail-closed。

## anchor_commands.py — Spec-Anchored 证据写入

```
spec check --task ID --ac AC-001 --note TEXT   → append_human_check：人工完成证明
deviation resolve --task ID --deviation d1 \
  --decision approve|modify_spec|reject|rework|superseded --note TEXT
                                               → append_deviation_resolution：追加决议事件
```

- `actor` 只能来自 `rbac.resolve_identity`（open 模式记 `local:open`），拒绝自由填写。
- `spec check` 的 commit 取冻结的 `delivery_evidence.delivery_commit`，不接受别的 SHA。
- 两者只追加证据/决议，不写成功状态。

## delivery.py — 交付分支与 Accepted Delivery 判定 (M1)

```
create_delivery_branch(repo, task_id, base_commit, results)     → (ok, branch, err) 创建 delivery branch + 汇总 commit
evaluate_accepted_delivery(meta, repo)                           → {accepted_delivery, delivery_failed, reasons}
apply_delivery_result(meta, repo)                                → 持久化交付判定到 meta
check_mergeability(repo, delivery_branch, target_branch)         → {mergeable, conflicts, ahead, base_sha, head_sha, error}
```

PR/merge 集成（`cmd_pr` / `cmd_merge`，M1.2）：

- `cmd_pr <task-id> [--offline] [--push] [--remote]`：head=delivery_branch、base=target；创建前 mergeability 预检；成功写 pr_url/pr_head/pr_base + ACCEPTED_DELIVERY；失败写 delivery_failed + DELIVERY_FAILED
- `cmd_merge <task-id> [--push]`：merge 前 mergeability 预检；成功推进 target + explicit_merge_commit + ACCEPTED_DELIVERY；冲突阻断不污染

## failure.py — 失败分类与 kill reason 映射

```
classify_failure(subtask_result, kill_reason)  → 映射到 {model,verification,timeout,budget,infra,delivery,user,system}_failure
get_failure_summary(results)                   → 任务级失败摘要（含 failure_class 分布）
```

## status.py — Canonical 任务状态映射 (M0)

```
CANONICAL_STATUSES               → 8 状态常量：EXECUTING/PAUSED/DELIVERY_READY/ACCEPTED_DELIVERY/
                                    VERIFICATION_FAILED/BLOCKED/DELIVERY_FAILED/CANCELLED
resolve_status(meta, results)    → 从 results[] 推导当前 canonical 状态
is_terminal(status)              → 终态判定
```

## api.py — LLM Plan 生成 + 缓存

```
generate_plan(task, repo, config, logger, ...)  → 调用 LLM → 返回 plan dict
call_api(config, messages, logger)              → 统一 Anthropic/OpenAI/DeepSeek/Custom
decompose_fallback(task, repo, config, logger)  → 三层降级：本地模型→规则→单任务
get_cache_key(task, repo)                       → SHA256 缓存键
load_cached_plan(key, task, config, logger)     → 读缓存
save_cached_plan(key, plan, task, repo, config) → 写缓存
```

## pipeline.py — 拓扑波次调度器

```
_run_pipeline(confirmed, repo, task_dir, ..., preserve_worktrees=None) → 核心调度 (内部，cli.py 调用)
  ── Wave 拓扑排序 + ThreadPoolExecutor
  ── SIGINT → _interrupted → 杀子进程 → meta["status"]="paused" → sys.exit(0)
  ── 远程推送、worktree/tag 清理、gc.auto 恢复
  ── preserve_worktrees: None=保留 failed/blocked，True=全保留，False=全清理
  ── S12 失败清理策略：保留判定接入 kill_reason（cleanup_race 实际成功不保留；
     degraded 降级产物强制保留+标记）；保留现场净化（.pytest_cache/__pycache__/pyc）
  ── mcp_client: MCPClientPool start_all() 启动 / finally stop_all() 回收（外部 MCP 工具）
  ── S9-B 产物导出：config.artifact_dir 时清理 worktree 前调用 artifacts.export，final report 渲染清单
  ── T09 本地模型自动限流：worker_routes_local 判定为本地路由的子任务共用 Semaphore(1)
     互斥串行，云端子任务优先提交、并行语义不变（pipeline.local_model_serialize 可关）
notify_event(event, context, config) → 任务完成/失败通知 (M1)
_sanitize_preserved_worktree(wt) → S12 失败清理：净化保留 worktree（移除运行时缓存）
```

## planning.py — 规划辅助 (M4 + P0/P1/P2 扩展)

```
estimate_task_duration(subtasks, parallel, tasks_dir)     → 历史子任务耗时中位数 × 拓扑波次 (M4)
check_under_decomposition(subtasks, logger)               → G5 欠分解检测（hard + 子任务数<阈值 → 告警）
check_difficulty_mismatch(subtasks, logger)               → CR-G4 难度交叉核对（planner vs 启发式跨两档告警）
difficulty_hint(subtask)                                   → CR-G4 启发式难度推断（关键词 + 多文件信号）
check_agent_prompt_functions(subtasks, repo, logger)      → P2 agent_prompt 函数引用静态检查（对比项目源码）
validate_plan_quality(subtasks, requirements, repo)       → 确定性预执行检查（scope/dep/requirement + P2 集成；
                                                             含 G6 过度分解 blocking：≥3 子任务且 ≤2 文件；
                                                             A1 核心文件串行共享为 warning 级，ISSUE-44；
                                                             G8 verification 文件归属校验认 depends_on
                                                             〔直接/传递上游拥有即放行〕，ISSUE-64）
repair_verification_mismatch(steps, plan_quality)         → ISSUE-64 确定性修复：verification_file_mismatch
                                                             自动补 depends_on（拥有者明确且补边不成环才动手；
                                                             其余留给 LLM 修订/warning-track 升级，fail-closed 不变）
```

## executor.py — 子任务执行器

```
run_subtask(task_id, subtask, repo, task_dir, ..., metering_path="", config=None) → 单子任务端到端
  ── _create_worktree() → _git_merge_upstream() → _build_task_md()
  ── checkpoint 快照（提交前，回滚用）
  ── BackendRegistry 分发（backends/: claude / agent_loop）→ _verify_changes() → commit + tag
  ── 修复循环（fix/replan/reload）同样经 backends.dispatch.run_repair 分发，tag_name 强制留空，
     commit 完成边界由 executor 独占
  ── metering_path → AGENT_GO_METERING_PATH env → worker 计量写入
  ── config → 运行时配置贯通（max_retries/goal/evaluator/worker_models）
  ── S4: difficulty → worker_models 映射 → AGENT_GO_CLAUDE_MODEL env
  ── 失败结果含 failure_reason（验证命令 + exit code + stderr 尾部，M2）
  ── S5: agent_loop 混合策略（_is_simple_task 判定：agent_type 不为 architect/reviewer
        + 关键词不含 探索/调研/重构/迁移/refactor/migrate/explore
        + files_hint ** 通配符 ≤1 + 上游依赖 ≤2）
  ── MCP 消费：claude --mcp-config 透传外部 MCP 工具（mcp_client 配置）
  ── 语义评估：evaluator.enabled → shell 验证过后触发；fail_closed 可阻断
  ── S9-B: config.artifact_dir 时 TASK.md 注入 __artifacts__/ 产物目录约定
_build_sandbox_env()        → 净化环境变量 (敏感词剔除 + AGENT_GO_API_KEY 强制删)
_apply_resource_limits()    → setrlimit (失败不阻塞)
_verify_changes()           → 验证循环 + 修复重试（retry_count 注入 context.md + metering）
worker_routes_local(subtask, config) → T09 本地路由判定（与 AGENT_GO_IS_LOCAL 注入同链，
                              无副作用；pipeline 波次预分类用，复用 _verify_local_backend 缓存）
```

## subtask.py — Claude 调用原语

```
_run_headless(task_md, worktree, env, logger, ..., hard_timeout=0, config=None) → claude -p 无头模式
  ── 交互检测 (正则 + 退出码 130) → 最多 2 次重试
  ── hard_timeout：硬超时 kill（retry_timeout 接线）
  ── goal 配置优先级：运行时 config > env > 磁盘 (goal.enabled/max_turns/timeout_seconds)
  ── S4: AGENT_GO_CLAUDE_MODEL env → claude --model；计量记录 difficulty/真实模型
  ── stream-json result 事件提取 usage/cost → 写 metering.jsonl (worker 角色)
  ── S12-P0 G1：IDLE/hard_timeout/goal kill 决策点写 kill_state 事件 (kill_reason) 到
     metering.jsonl，返回值附带 kill_reason → executor 归因写入子任务结果
  ── S12-P3：IDLE_TIMEOUT 多维活性 + grace 复检门 —— stuck 判定从纯事件静默升级为
     S1(claude 事件) ∨ S2(worktree git status 文件活性) ∨ S3(进程树 CPU) 三信号；
     单次静默进入 STUCK_GRACE_SEC=120 宽限态，复检 S2/S3 仍无活性才 kill（kill_reason=stuck），
     慢工具（build/test 静默写产物或有 CPU 消耗）不再被误杀。S2/S3 采样惰性（仅宽限态启用）
_git_merge_upstream(src, dst, tag, logger, ...)   → 上游产物 merge
```

## ui.py — 终端交互

```
confirm_plan(plan, config, ...)    → Y/S/D/E/R/N 确认
confirm_subtasks(subtasks, ...)    → Y/N/E/A/D 确认
plan_to_subtasks(plan, logger)     → Plan.steps → subtasks (注入 agent_prompt + 资源清单)
```

## config.py — 配置与日志

```
load_config()                → ~/.agent_go/config.json，浅合并 DEFAULT_CONFIG
get_api_key(config)          → env AGENT_GO_API_KEY > config.api_key
setup_logger(task_id, dir)   → 双格式: INFO人类 + DEBUG JSON
log_event(logger, event, d)  → DEBUG JSON 事件
meter_event(path, event)     → 结构化计量事件写 metering.jsonl (role/cost/tokens)
write_censored_event(path, level, sub_id, spent, budget, reason)
                             → S10 熔断时写 cost_censored 事件（右删失标记，测量/控制解耦）
safe_input(prompt)           → input() 包装，EOF → ""
```

`cost_control` 配置块（S10/S12）：`enabled`(默认 False，L2/L3 总开关) + `l1_enabled`(默认 True，L1 独立开关，冷启动防单次失控) + `max_budget_usd`(L3) + `per_subtask_budget_usd`(按难度，L1 冷启动宽松默认 easy 0.20/medium 0.40/hard 1.00) + `subtask_multiplier`(L2) + `on_exceed` + `budget_mode`(S12-P1：`strict`/`degrade`/`ignore`)。

## console.py — 输出抽象

```
Console(quiet, verbose)      → print/force/info/success/warning/error/debug
                              → sep/title/subtitle/table/data/data_table
_LazyConsole()               → 代理，每次属性访问动态解析 Console (解决 import 时序)
set_default_console(c)       → 替换全局实例 (cli.py cmd_run 调用)
get_default_console()        → 获取当前实例
```

## git_utils.py — Git 操作

```
analyze_project(repo)        → git ls-files 或 find
get_git_info(repo)           → remote, branch, commit
get_resource_map(repo, info) → 目录 + 关键文件清单
_worktree_create/remove/prune(repo, ...) → worktree 生命周期
_set_gc_auto(repo, "0"|"1") → gc.auto 读写 (并发安全)
```

## utils.py — 共享工具

```
read_reference_docs(paths, repo, logger)     → 参考文档读取 (路径穿越防御)
_is_safe_verification_command(cmd)           → 4 阶段白名单校验 → (bool, reason)
_log_rejected_command(cmd, reason, logger)   → 审计 JSONL 写入
_safe_append_to_file(path, text, logger)     → 锁文件 + 原子追加
_format_commit(title, issue_ref, sub_id)     → Conventional Commits
_detect_commit_prefix(title)                 → feat/fix/refactor/docs/test/chore
_slugify(text)                               → 分支名适用短标识
```

## agents.py — Agent 类型系统

```
load_agent_type(name, project_root)  → 用户定义 > 内置 (developer/architect/reviewer/tester)
list_agent_types()                   → 所有可用类型
get_claude_command(agent, worktree)  → 构建 claude CLI 参数 (headless/交互/greywall)
get_agent_env(agent)                 → AGENT_GO_AGENT_TYPE 环境变量
AgentType.version/updated            → 角色卡章程字段 (可选；缺失/非字符串归一空串，内置卡恒为空)
list_agent_types() 条目              → 含 version/updated/charter ("ok" | "missing-version"，仅用户卡版本治理)
```

## skills.py — Skill 加载

```
load_skill(name, project_root)      → YAML frontmatter + Markdown body
load_skills(names)                   → 批量加载
render_skill_for_plan(skill)         → Plan prompt 注入格式 (500 字符截断)
render_skill_for_execution(skill)    → TASK.md 注入格式 (完整)
discover_skills(task)                → 关键词自动匹配 (实验性)
```

## role_skill_map.py — 角色-Skill 匹配

```
load_role_skill_map(project_root)    → 加载匹配规则（项目 > 全局 > 默认三层合并）
apply_rules(step, role_map, skills)  → 注入 required/recommended skills + agent_type + task_type
_match_rule(rule, step)              → 规则匹配：keywords / agent_type / file_patterns / exclude_keywords (P2)
```

## metrics.py — 数据采集

```
collect_timing(wt, merge, claude, verify, commit) → 5 阶段 ms 采集
collect_change_stats(worktree)                    → git diff --numstat
collect_merge_result(upstream, success, files)    → merge 成功/冲突
extract_usage(api_response, provider, model)      → token 用量
estimate_cost(provider, model, pt, ct)            → 按定价表估算美元成本
aggregate_metering(metering_path)                 → 汇总 metering.jsonl (总量 + by_role)
```

## router.py — 角色感知模型路由

```
resolve_provider(agent_type, config)  → agent_type → planner/worker/reviewer 路由 (router.enabled 控制)
call_with_role(route, messages, api_key, logger, ...) → primary → fallback 降级，含熔断器
                                      → 返回 (content, metering)，降级留痕 fallback_reason
                                      违规时 metering 含 policy_violation 字段
```

## evaluator.py — 验证评估

```
evaluate_semantic(subtask, worktree, config, logger) → 语义评估 (evaluator.enabled)
  ── API 失败 → passed=False + confidence=0.0（fail_open 时代默认不阻断；fail_closed 阻断）
  ── 响应解析失败 → passed=False（default-deny）
  ── 写 assessment.jsonl（评估假阳性数据，assessment.py 消费）
  ── 计量含 difficulty / 估算 tokens（CJK 感知：CJK 1 token，ASCII 1/4 token）
```

## goal_injector.py — /goal Stop Hook 注入

```
GoalInjector.inject(worktree, cmds, ...)   → 写 .claude/settings.json + scripts/verify-goal.sh
                                            （hook 命令过 4 级白名单，全不合格则不注入）
GoalInjector.build_goal_condition(cmds)    → 生成 /goal condition 字符串
GoalInjector.cleanup(worktree)             → 清理注入文件
```
开关：`goal.enable_goal_hook`（默认 false，CLI `--goal-hook`）；TASK.md goal 指令 `goal.enabled`（默认 false，CLI `--goal`）。

## notify.py — 多通道事件通知 (M1)

```
notify_event(event, context, config)   → 唯一入口：on_complete/on_failed/on_blocked/subtask_failed
                                        + on_gate（人工门，ADR-027 D2：只投给显式列了它的通道）
  ── _resolve_notify_config()          → notify 块解析 + behavior.notify_* 兼容层
  ── build_payload()                   → 聚合 failure_reason/metering/.preserved（白名单字段）
  ── desktop / webhook / command 通道   → webhook 支持 generic/slack/dingtalk/wecom/ntfy
  ── ${VAR} 环境变量插值、https 校验、超时重试、故障隔离
  ── command 配方变量：{gate_kind} {gate_phase} {deep_link} {payload_file}（临时文件，内容是
     出站信封 projection/v1，projection_envelope()）
  ── 通道类型 orca：只用来挑投影的事件；投影本身走 notify.orca effect，见 orca_bridge.py
```

## orca_bridge.py — Orca 交互面整合（ADR-027，默认全关）

三个互相独立的开关：`orca.enabled`（出站）、`orca.inbound_enabled`（入站）、
环境变量 `AGENT_GO_MCP_EXPOSURE`（MCP 暴露面，在 mcp_server.py）。全关时本模块不调用 orca 命令、
不写留痕，既有调用形态不变。

```
-- 门事件（D2）：留痕 events.jsonl，再投 on_gate（经 effects 或内联）
gate_event(task_dir, task_id, kind, phase, config, *, done, total, sub_id, repo, task, decision, log)
park_hook(task_dir, config, *, kind, total, task, repo, log) → web_confirm 的回调；关闭时 None
park_context(config, *, task, repo) → 停靠文件的附加字段 {repo, task}；关闭时 None
park_kwargs(...)                              → 上面两者的打包；关闭时是空字典
on_pipeline_end(task_dir, meta, event, results, config)   管线结束：审查待审／失败／阻断的进入
on_review_decision(task_dir, task_id, decision, config)   审查决策落盘：评审门的解除
on_resume(task_dir, task_id, config)                     resume 启动：失败／阻断门的解除
-- 投影（D1）
projection_events(config) → frozenset     出站投影覆盖哪些事件；总开关关闭时为空集
card_fields(*, kind, phase, decision, label, counts, accepted) → (看板状态, 是否未读, 评论正文)
project_event(event, context, config, event_ts=None)      失败抛 OrcaError 交给 effects 重试
replay_task(task_dir, config, *, dry_run=False) → dict    重放；与逐事件投影共用 card_fields
back_post_links(task_dir, config) → dict                 PR／issue 链接回投，同一条只挂一次
-- 准入与守卫（D4／D5／D6／D9）
origin(env=None) / parse_origin(value) / origin_block(env=None)
run_refusal(config, flags, *, dirty, origin_value, pack="") → Refusal|None   run 的准入
approval_refused(action, origin_value) → str|None               CLI 批准闸
mcp_exposure(env=None) → "full"|"readonly"
task_origin(task_dir) → dict|None            任务 meta.origin（只认 system=orca）
under_fixture(path) → bool                   路径是否落在 eval_suite/fixtures 下（D10）
-- 度量与冒烟
gate_metrics(task_dirs) → dict             人工介入时长／超时取消数／投递成功率／投影延迟
smoke(repo="") → dict                      命令面冒烟，只读
```

`run_refusal` 返回的是 `Refusal`（`str` 的子类，带 `exit_code`）：准入拒绝为 `EX_USAGE`，
`orca:auto` 的预检未通过为 `EX_ERROR`；既有按字符串判断「理由里含某句话」的调用不受影响。

## orca_inbound.py — Orca 入站与接管（ADR-027 D6／D7／D10，ORC-3，默认关）

```
-- 预检（D6）：六个「批跑进行中」判据 + 评测 fixture 干净；读不到算「无法确认」，不放行
precheck(config, *, require_web=False) → {ok, frozen, reasons, checks[], fixtures, web_ok, checked_at}
check_fixtures(config) → {clean, checked, dirty[], detail}      D10 机器面第 3 处
proxy_url(config) / engine_log_path(config) / swe_eval_dir(config) / fixtures_dir(config)
-- 通道一：submit 建卡
submit(pack, repo, config, *, dry_run=False) → {ok, card_id, card, precheck}
load_pack_info(name) → {name, version, title, description}      包不可用抛 InboundError
-- 接管与释放（D7）
adopt(task_id, config, *, sub="", prompt="") → {ok, adopted[], notes[]}
release(task_id, *, sub="") → {ok, released[]}
adopted_markers(task_dir) / default_prompt(...) / launch_command(worktree, prompt) / cleanup_verdict(worktree)
-- 通道二：模板与启动自检
template(pack, repo, config, *, run_id="", task="") → {run_id, session_key, settings_env, prompt, run_command, automation_command, ...}
# run_command ＝ agent_go run <仓库> "<任务文本>" --yes --pack <名称>（仓库与任务是位置参数，没有 --repo）
selfcheck(env=None, *, model="", timeout=30.0) → {ok, route_target?, reason?}
```

数据契约（只增不改）：

- `events.jsonl` 的 orca 相关行：`gate_raised`／`gate_cleared`／`gate_timeout`
  （白名单 `task_id, sub_id, gate_kind, event, gate_seq, ts, done, total, deep_link`，不带任务文本）、
  `orca_projection`（`event, ok, latency_ms, error`）、`orca_reference`（`url`）、
  `orca_adopt`（`sub_id, worktree`）、`orca_release`（`sub_id`）。
- 幂等键：人工门 `<task_id>:<gate_kind>:<gate_seq>`；其余事件沿用通知的内容键加 `:orca`。
- 看板卡片新增两个**建卡时写入、不可后改**的可选字段：`origin`（`[A-Za-z0-9._:-]{1,128}`）与
  `pack`（场景包名）。旧卡片没有这两个键，不回填；`update_card` 的白名单不含它们。
- 任务目录下的 `<sub_id>/.adopted`：接管标记，JSON `{adopted_at, task_id, sub_id, worktree, branch, command}`。
  有它的任务 `clean`（CLI 与 Web）跳过，`orca release` 删除。
- `meta.json` 可选键 `origin`（ADR-027 D5）：来源为 Orca 的运行才出现。
- `pending_confirmation.json` 可选顶层键 `repo`、`task`：仅在出站开启时写入，重放靠它们认出仍在停靠的任务。
- effects 新增 kind `orca`（处理器 `_handle_orca_effect`）；处理器抛 `effects.Discard` 表示「不再重试」，
  该行标为 dead 并保留。

## eval.py — 离线评估

```
analyze_quality(meta)           → Q1-Q10 质量指标 + 综合评分
analyze_performance(meta, log)  → P1-P6 性能指标
analyze_cost(tasks_dir)         → API 费用 + per-model/per-role 拆分
                                  计价双轨：优先真实 cost_usd（metering 通道），
                                  缺失时按 MODEL_PRICES × token 重算（rebuilt 通道）
                                  + cost_source_breakdown {metering, rebuilt}
                                  + unknown_model_events（价目表覆盖度监控）
                                  + fallback_events（降级事件计数，PRD 铁律留痕字段）
                                   + $/pass rate（历史诊断指标；产品主指标见 compute_frozen_metrics）
gate_cost(baseline, tasks_dir)  → 绝对阈值门禁：actual > baseline → 不通过
                                  无数据（actual=None）→ passed=True（不阻挡 CI）
gate_cost_regression(tasks_dir) → 回归门禁（PRD "不劣化"语义）：
                                  对比 .agent_go/cost_baseline.json 基线，
                                  劣化 > tolerance(10%) → 不通过
                                  首次运行自动建立基线；update=True 强制重置
load/save_cost_baseline(dir)    → 基线文件读写（cost_baseline.json）
analyze_reliability(tasks_dir)  → 任务完成率 + sandbox 分布 + 阻断率
                                  + K5 resume_success_rate（中断恢复成功率，
                                    被中断过的任务中最终 completed 比例）
analyze_ux(tasks_dir)           → 文档使用率 + Agent/Skill 分布
aggregate_quality/perf(dir)     → 跨任务聚合
estimate_task_duration(subtasks, parallel, tasks_dir) → M4 时间预估（历史中位数 × 拓扑波次）
cmd_eval(args)                  → eval CLI，子命令（含 acceptance：spec-to-test 四项口径聚合）：
                                  quality|perf|cost|reliability|ux|gate|all
                                  + bench|models|judge（见 bench.py / cross_judge.py）
                                  gate 支持 --baseline X（绝对阈值，默认 0.05）
                                            --check-regression（对比历史基线）
                                            --update-baseline（重置基线）

# 模型分级元数据（见 design/model-evaluation-and-tiering.md §1）
MODEL_PRICES                    → {model: {prompt, completion}} 定价表（USD/百万tokens）
MODEL_TIER                      → {frontier/value/lite: [models]} 模型档位（见 pricing.py）
PROVIDER_DEFAULT_MODEL          → provider → 默认模型（旧日志缺 model 字段时回退）
```

## recover.py — 崩溃恢复 (SIGKILL)

```
recover_meta(task_dir, dry_run=False) → 从 worktree 状态重建 meta.json
  ── commit + verify-pass → completed；commit + verify-fail → failed
  ── no commit + orphan changes → reset（resume 重跑）；no commit + no changes → no_changes
  ── 永不代提交 orphan 变更（commit 是唯一完成边界）
```

## replay.py — 执行回放时间线

```
cmd_replay(args) → 读 meta/metering/results，ASCII 时间线 / --json 结构化输出
```

## checkpoint.py — 检查点快照

```
take_snapshot(worktree, task_dir, sub_id)   → 快照文件 (提交前)
restore_snapshot(worktree, checkpoint, ...) → 回滚恢复
list_checkpoints(task_dir)                  → 列出快照
delete_checkpoint(task_dir, sub_id)         → 删除快照
```

## mcp_server.py — MCP server (stdio, JSON-RPC 2.0)

> **状态**：7 工具 + 7 Resources + 3 Prompts 已落地（工具面收敛：spec-to-test 不新增工具，
> 以 Resource + `review_task` 扩 action 承载，见下）。

```
TOOLS = [run_task, resume_task, inspect_task, review_task, governance_task, list_tasks, cancel_task]
          run_task 可选参数：spec_path（→ --spec，L1 准入 + 锚定证据）/ accept_tests / confirm_mode=web
          review_task action 扩展：acceptance（读验收状态）/ acceptance_review（提交验收草稿人审回执）
RESOURCES = [Task List, Task Summary, Latest Plan, Metering Data, Recent Log, Review Status, Acceptance Tests]
PROMPTS = [diagnose_failure, review_and_decide, resume_or_restart]
  ── spawn agent_go 子进程，解析 stdout JSONL → notifications/progress
  ── repo allowlist (AGENT_GO_MCP_ALLOWED_REPOS) fail-closed
  ── AGENT_GO_MCP_EXPOSURE=readonly：裁到动作的批准守卫（ADR-027 D4，见 operator-surfaces）
  ── wait=true 流式；wait=false 异步返回 task_id 轮询
```

## mcp_http.py — MCP server HTTP/SSE transport

```
agent_go mcp --http --host 127.0.0.1 --port 8090
  ── POST /mcp (JSON-RPC) + GET /mcp (SSE 推送) + GET /health
  ── AGENT_GO_MCP_HTTP_TOKEN → Bearer token 鉴权
```

## mcp_client.py — MCP 消费层

```
MCPClientPool(config)          → 多 server 连接池 (start_all/stop_all/get_server)
MCPServerConnection(command)   → 单 server 生命周期 (subprocess + JSON-RPC initialize 握手)
_tool_prefix = "mcp__{server}__{tool}"  → 外部工具命名空间（agent_loop tools 合并 + claude --mcp-config 透传）
  ── server 启动失败降级 warning，不阻断 pipeline
  ── T08 代理工具模式（默认，config.mcp_client.tool_mode=proxy）：agent_loop 只注入单个
     mcp__proxy 代理工具（PROXY_TOOL_DEFINITION，~200 token），op=list/describe/call 动态发现；
     tool_mode=full 回退全量 schema 注入；dispatch 对 mcp__proxy 优先进入 op 分发
```

## assessment.py — 评估假阳性数据层

```
write(task_dir, event)         → 追加 AssessmentEvent 到 assessment.jsonl
load_all(task_dir)             → 读取全部事件
compute_false_positive_rate(task_dir) → 语义评估假阳性率（eval/bench 消费）
```

## artifacts.py — 产物导出（S9-B）

```
ARTIFACT_DIR_NAME = "__artifacts__"     → worktree 内约定产物目录（声明制）
collect_from_worktree(worktree, sub_id) → 扫描 worktree/__artifacts__/** 返回产物列表
export(task_id, results, artifact_dir, task_dir) → 复制到 artifact_dir/{task_id}/{sub_id}/（含保留 worktree）
render_export_summary(export_result)    → 生成导出清单（final report 展示）
  ── pipeline 清理 worktree 前调用；导出失败降级 warning 不中断任务
```

## lint.py — AST 静态检查

```
lint_for_loop_truncation(path) → 检测 for 循环体被截断（循环变量在循环外使用）
```

## web_server.py — Web 操作台（观测 + 处置，agent_go web）

> 分层：`web_server` 组合/入口 · `web_handler` 传输与鉴权 · `web_ops` 写端点 ·
> `web_kanban` 看板 · `web_data` 只读数据 · `web_frontend` 单文件 SPA。
> 操作面详解与角色矩阵见 [operator-surfaces.md](design/operator-surfaces.md)。

```
观测（GET，只读）：
api_tasks()             → 任务清单（含 metering 聚合成本）
api_task(task_id)       → 任务详情（subtasks[] + results[]）
api_subtask_detail / _extract_subtask_log → 子任务详情 / 日志段
api_metering / api_replay / api_plan      → 计量 / 回放 / Plan 版本
api_task_review / api_merge_preview / api_deviation / api_delivery_diff
api_task_acceptance     → spec-to-test 冻结件与人审留痕（只读）
api_task_registry / api_trajectory / api_worktree_diff
api_overview/cost/models/bench_*/insights/audit/decisions/storage/knowledge/catalog
api_config()            → 配置展示（api_key 递归脱敏）

处置（POST/PUT/DELETE，需 admin 或对应 RBAC 权限）：
POST /api/tasks/run | /<id>/resume | /<id>/cancel | /clean-old
DELETE /api/tasks/<id>
POST /api/tasks/<id>/review | /review/decision | /merge | /pr | /confirm | /notes
PUT  /api/config        → 仅白名单字段（worker_models / local_models / goal / evaluator 等 8 项）
POST /api/profile/{local,cloud,activate}
POST /api/kanban/…      → 建卡/移动/归档/派发/审批/降级建议/导入 spec/拆解
  派发：卡片 spec_path 存在且过 L1 时传 `run --spec`；否则按标题+描述派发并记 warning
        （看板拆解生成的 Spec 常因章节过短未过 L1，避免派发必然失败的子进程）

鉴权：
  --token <ADMIN> / --viewer-token <VIEWER>；无 token = open（等同 admin，且只绑回环）
  web.identity_mode = token（默认）| trusted_header（rbac: admin/operator/approver/viewer）
  GET read；写操作需 admin（或 operator/approver 对应动作）；viewer 写 → 403

人工门：
  Plan 确认：pending_confirmation.json → confirmation_decision.json（2s 轮询，1800s 超时取消）
  审查决策 / merge / PR：服务端校验任务锁与 mergeability，写 audit 与 decision_log

SSE：GET /api/events?interval=5，按 meta/kanban mtime 签名变化推 refresh
安全：默认 127.0.0.1；body ≤64KiB；任务/子任务/卡片 ID 正则校验；不触碰 worktree 内容（diff 为只读 git 查询）
```

## agent_loop.py — 自主 Agent 循环 (--agent-loop)

```
run_agent_loop(task_md, worktree, env, logger, config) → 工具调用 ReAct 循环
  ── _is_simple_task() 判定：简单任务走直接 API，复杂任务保留 claude -p
  ── tools 合并 ToolRegistry.definitions() + mcp_client 外部工具（mcp__ 命名空间；
     T08 默认代理模式注入单个 mcp__proxy，tool_mode=full 回退全量注入）
  ── 每轮写 metering（virtual_model=agentgo-worker，含 token 统计）
  ── 上限：max_turns（默认 20）/ max_duration（默认 600s）/ api_timeout（120s）
```

## tool_executor.py — Agent 循环工具注册表

```
ToolRegistry() → Read/Write/Edit/Bash 等工具定义 + bash 安全规则 + 文件操作
execute_tool(name, args, worktree, ...) → 工具分发执行（返回 ToolResult 结构化结果）
```

## tui.py — 状态面板

```
cmd_status_tui()  → curses 多面板实时监控（agent_go status --watch）
```

## bench.py — 模型对照评估编排器

> **状态**：S8 P0 已落地 + S10-P1 schema 扩展 + S10-P2 P1 字段/代码质量/对照基线/动态 timeout + S12 运行前模型-价格预检。子进程隔离（不 import 核心），读 metering.jsonl + meta.json 数据契约。

```
cmd_bench(args)                            → 对照运行编排器
  ── 启动前 S12 预检：_preflight_model_pricing 探测实际后端模型 + 校验定价覆盖
       （缺定价交互询问/--yes 仅告警；路由名有定价则沿用）
  ── --tasks eval_suite/                   标准任务集（YAML，带 ground-truth 验证）
   ── --models M1,M2,M3                     被评模型（每模型跑所选 suite 任务）
  ── --repeat N                            每任务重复 N 次（默认 3）
  ── --output results.jsonl                JSONL 落盘
   ── --source-batch NAME                   批次标识（baseline / results_v2 / smoke-*）
   ── --suite smoke|core|decision|stress    按任务套件筛选（默认全部 canonical 任务）
  ── 内部 subprocess 调 agent_go run（--yes --headless --preserve-worktrees --parallel 1）
       --parallel 1：S10-P2 顺序执行，消除并发对 elapsed/cost 的干扰
  ── 动态 timeout（S10-P2）：_dynamic_timeout = max(任务YAML配置, 子任务数×150s+120s)
       _estimate_subtasks_from_history 从已有 results.jsonl 推断子任务数，避免多子任务被截断
  ── 读 AGENT_GO_DIR/task-*/meta.json + metering.jsonl
  ── record 字段（S10-P1 扩展）：
       timed_out     bool   任务是否因超时被强制终止（cooperative timeout SIGTERM/SIGKILL）
       judge_model   string semantic evaluator 模型（role=evaluator 的 actual_model）
       planner_model string plan 生成模型（role=planner 的 actual_model）
        source_batch  string 批次标识（跨批次追溯）
        bench_schema_version int 当前固定为 1
        task_version  string 任务 YAML 内容版本
        suite         string smoke/core/decision/stress/canonical
        repeat        int 从 1 开始的重复编号
        difficulty    string easy/medium/hard
  ── record 字段（S10-P2 P1 扩展）：
       semantic_pass Optional[bool]  全部子任务语义评估显式通过（跳过/未启用→None）
       binary_pass   bool    all_verify_ok AND semantic_pass is not False（二元通过，K1 口径）
       per_subtask   json[]  每子任务 {sub_id,status,retries,verify_ok,semantic_ok}
       plan_step_count int    Planner 分解步骤数（subtasks 长度）
   ── record 字段（S10-P2 代码质量 §4.1）：
       lint_errors   int    _collect_quality：各保留 worktree 的 ruff(E/F/W)+mypy 错误数之和
        tests_broken  int    worktree pytest 失败用例数之和（基线全绿→失败=回归）
   ── record 产品交付字段：suite / risk_types / high_variance
        delivery_branch_created / pr_created / accepted_delivery
        spec_compliance / architecture_compliance / failure_class
        accepted_delivery 语义（CR-#4，2026-08-08）：
          - 生产 run（delivery_attempted=True）：须交付产物（commit + delivery 分支 + PR/merge）
          - harness/bench run（无 delivery_attempted）：由代码正确性判定——全部子任务
            completed/no_changes + verify_ok 即 accepted（harness 从不 push 分支/PR）
        no_changes 子任务计为通过（CR-#1）；claude 崩溃但产出验证通过 → completed（CR-失败修复）

cmd_baseline(args)                         → 对照基线编排器（S10-P2 §2.3）
  ── claude -p 裸跑（不走 agent_go harness），临时副本中执行
  ── stream-json 提取 total_cost_usd；任务 YAML verification 全绿→pass
  ── 对临时副本跑 ruff/mypy/pytest → lint_errors / tests_broken
  ── 默认输出 eval_suite/baseline.jsonl（--output 可覆盖）
  ── 用于量化 harness 相对裸跑的 pass_rate / 耗时 / 成本 / 代码质量 ROI

cmd_models(args)                           → 决策矩阵展示
  ── --results results.jsonl               读取 bench 产出
  ── 按模型聚合：pass_rate / dollar_per_pass / k8 / sample_size / recommendation
   ── $/pass 仅作同 suite、同 source_batch 内的诊断指标
   ── 产品主指标：Cost per Accepted Delivery = valid_cost / accepted_delivery_count
   ── Metric Freeze：agent_go eval metric-freeze --results <path> --source-batch <batch>
   ── Batch manifest：agent_go eval batch-manifest --results <path> --source-batch <batch>
   ── K8 修订（§3.4）= 通过 record 中 total_retries==0 占比；仅作诊断指标
  ── 代码质量（S10-P2）：avg_lint_errors / avg_tests_broken / code_regression_rate
       （通过 record 中 tests_broken>0 占比，§3.5 代码回归率）
  ── 决策规则：pass_rate<60%→discouraged, >=85%→recommended, <3样本→insufficient

analyze_model_productivity(path) → 与 cmd_models 同逻辑，返回 dict 供编程调用
_collect_quality(task_dir)         → 聚合保留 worktree 的 {lint_errors, tests_broken}
_lint_errors_for_worktree(wt)     → ruff E/F/W + mypy 对变更 .py 文件的错误数（工具缺失→0）
_tests_broken_for_worktree(wt)    → pytest 失败用例数（工具缺失→0）
_git_diff_files(wt)               → 变更 .py 文件列表（HEAD~1..HEAD）
```

## cross_judge.py — 交叉评判矩阵

> **状态**：S8 P1 简化版已落地 + S10-P1 自评偏差量化。N 模型互评（禁绝自评）+ 人工校准。

```
cmd_judge(args)                            → 交叉评判 + 校准 CLI
  ── --results results.jsonl               bench 产出（含 task_dir 路径）
  ── --judge-models M1,M2                  评判模型列表（逗号分隔）
  ── --output cross_judge_scores.jsonl     评分落盘
  ── --judge-subcommand calibrate           人工校准模式

cross_judge_results(bench_results, judges) → 逐条调用 evaluate_semantic（读 worktree git diff）
  ── 硬约束：judge 与 candidate 不同 provider（禁绝自评，LLM-as-Judge 自偏防护）
  ── 评分尺度（目标 rubric）：correctness/completeness/code_quality（1-5）+ false_positive(bool)
  ── 当前实现（P1 简化）：四维退化为单一 semantic_score（由 reason 文本启发式提取），
     false_positive = not passed。P2 计划升级 evaluator.py prompt 为结构化 rubric，
     产出独立四维分，届时 semantic_score = avg(correctness, completeness, code_quality)。
  ── S10-P1：每条结果携带 self_judge_model（bench record 的 judge_model，即自评模型身份）

_print_self_bias_report(bench_results, scores) → 自评偏差量化报告（S10-P1）
  ── 口径：自评通过（pass_rate>0）的 record 中，
       被 cross-judge 判 false_positive 的占比 + cross-judge 评分 <3/5 的占比
  ── 解读：false_positive 率越高 → semantic evaluator 自评越乐观（漏检越多）

calibrate_judge(llm_path, human_csv)       → 人工校准
  ── human CSV: task_id,candidate_model,correctness,... 
  ── 输出每 judge: avg_divergence / agreement_rate / verdict
  ── 分歧 ≤1.0→✓reliable, 1.0-1.5→⚠marginal, >1.5→✗unreliable
```

## pricing.py — 大模型定价表

> **状态**：从 eval.py 迁出。S8 P0 落地。48 个模型（2026-07 最新）+ 档位元数据。

```
MODEL_PRICES        → {model: {prompt, completion}} 定价表（USD/百万tokens）
MODEL_TIER          → {frontier/value/lite: [models]} 模型档位（供 difficulty 路由）
PROVIDER_DEFAULT_MODEL → provider → 默认模型（7 个 provider 含 google/volcengine/moonshot/zhipu）
resolve_price(model)      → S12 运行前预检：解析模型定价（精确匹配 + 版本后缀回退），缺价返回 None
missing_price_models(list) → 返回缺定价的模型列表（预检用）
format_price_for_report   → 报告用定价串，缺价标注 ⚠️
```

## workflow_gen.py — CI 生成

## spec_test.py — Spec-to-Test 验收测试管线（ADR-012，默认关）

```
is_enabled(config)                       → 总开关（spec_test.enabled；--accept-tests 覆盖）
cfg(config)                              → spec_test 配置段（缺省值对齐 DEFAULT_CONFIG）
draft_acceptance(task, config, logger, *, spec_context, docs_context, repo_hint, coverage_gaps)
                                         → LLM 起草验收测试 {files, commands, notes, model}；任何失败 → None（fail-open）；
                                           S-1：coverage_gaps（或配置 spec_test.gaps_file）作为注意力输入注入 prompt，
                                           草稿记录 coverage_gaps{count,sha256} 作 A/B 臂标记
load_coverage_gaps(path, *, max_items)   → 读规则覆盖缺口清单（tools/s1_spec_scan.py 产物；缺失/无缺口 → None，fail-open）
sanitize_draft(raw, config, logger)      → 清洗：路径白名单（禁绝对/`..`）+ 命令安全门禁（_is_safe_verification_command）
freeze(task_dir, draft, *, reviewed, source, logger, review_edits, frozen_dir)
                                         → 冻结到 <task_dir>/acceptance/（files/ + manifest.json 含逐文件 sha256）
load_manifest(task_dir) / usable_manifest(task_dir, config)
                                         → 读取/可用性判定（require_review 时未审阅件不可作 oracle）
freeze_from_provided(task_dir, config, logger)
                                         → 护栏④评测口径：从 spec_test.provided_dir 取任务定义冻结件（source="task"，不调 LLM）
acceptance_commands(task_dir, config)    → 冻结件中的验收命令（未启用/不可用 → []）
inject_into_worktree(worktree, manifest, task_dir, logger, config)
                                         → 注入冻结测试并先行提交进子任务 base（worker 只读契约）
restore_frozen(worktree, manifest, task_dir, logger)
                                         → 按 manifest 恢复冻结版（剥除 worker 改动；幂等）——护栏①
restore_for_verify(worktree, task_dir, config, logger) / runtime_manifest(task_dir, config)
                                         → executor 侧统一入口（未启用时零开销 no-op）
save_draft(task_dir, draft, logger, reason)
                                         → 未冻结草稿留档（DRAFT.json：跳过/未人审场景）
task_acceptance_view(task_dir)           → 只读验收视图（web 控制台/MCP Resource 共用）：manifest+文件全文+草稿+采纳率+运行结果
sanitize_review(payload, config)         → 人审回执校验（CLI 编辑/web 确认/MCP 统一入口；decision=approved|skipped，files 白名单+体量）
merge_review(draft, review, logger)      → 回执按 path 合并进草稿（未知文件忽略）
meta_block(manifest)                     → meta.json 的 acceptance 段（source/reviewed/sha256/commands）
```

web 面（操作台，ADR-012）：

```
GET  /api/tasks/<id>/acceptance          → 只读验收数据面：冻结 manifest + 文件全文 + 草稿留档 + 运行结果
                                           （type∈{acceptance,acceptance_restore,semantic_advisory}），viewer 可用
GET  /api/tasks/<id>                     → 详情含 acceptance 摘要（enabled/frozen/source/reviewed/degraded/commands）
GET  /api/tasks（列表）                   → 每项 acceptance{frozen,degraded} 标识（不读文件，保持轻量）
POST /api/tasks/<id>/confirm             → 现支持可选的 acceptance 人审回执（仅 stage=plan）：
                                           {decision: approved|skipped, edits: n, files:[{path,content}]}
                                           非法回执 400 拒收、不落盘；合法回执写入 confirmation_decision.json
                                           由 web_confirm 透传给 CLI（未带 = 未人审 → require_review 降级）
前端：确认卡片 renderAcceptanceDraft（逐文件展开编辑 + 跳过勾选）；详情页 renderAcceptancePanel（只读）
```

executor 侧消费：`run_subtask` 启动前注入（先于 `pre_work_head` 捕获）；`_verify_changes` 在提交前/
每轮重放前/修复提交前恢复冻结版，验收命令合入 `cmds`（结果 `type=acceptance`），oracle 通过时语义
评估失败降级 `semantic_advisory`（`spec_test.oracle_priority`，护栏③）；冻结件注入提交不参与
"worker 自提交"判定（防空转误判 completed）。

CLI/交互：`--accept-tests` / `--no-accept-tests` 覆盖开关；草稿随 Plan 确认门一并人审
（CLI：`[T]` 审阅/编辑、`[K]` 跳过；web：确认卡片内逐文件编辑 + 跳过勾选）。
`require_review=true` 时无人审路径（headless 且非 web 确认）自动降级为现状验证行为并留档草稿。

## local_model.py — 本地模型生命周期管理 P0（只读管理面）

```
LocalModelManager(config, *, console=None, proxy_url=None, manage_script=None)
                                         → 读 config.local_model_manager 段；不做任何探测
availability()                           → (ok, reason)：未启用/缺 manage_script/proxy_url 时的明确原因（fail-open 前置）
_api_status() / _metrics() / _models_ok()
                                         → 只读探测 /api/status（契约 api_version=2）、/metrics、/v1/models（diag.fetch_json，2s）
proxy_pid() / proxy_process_alive()      → pidfile（defender 根 /anthropic_proxy.pid）读取与存活判定
current_profile()                        → configs/active.conf 软链目标 stem（坏链也返回目标，缺失 → ""）
list_profiles()                          → configs/*.conf 清单：profile/name/desc/memory/model/port/backend/active
status()                                 → 只读状态汇总（代理/后端/模型/档位/engines/metrics 摘要；全失败只降级字段）
diagnose()                               → {level, reasons, advice}；level ∈ healthy/starting/backend_down/
                                           proxy_down/model_drift/down（设计 §3.4）
format_status_text(status)               → CLI 人读行（纯格式化，无副作用）
```

CLI：

```
agent_go model status|list|current|diagnose [--json]     # 需 config.local_model_manager.enabled=true
```

边界（硬性）：**只读**——本模块不 import subprocess、不执行 manage.sh、不写任何文件（AST 级测试断言）；
默认关且未启用时命令 exit 1 并给出开启指引；fail-open——探测失败只降级字段/诊断级别。
诊断 exit code：`healthy` → 0，其余级别 → 1（供脚本判健康）。
P1（start/stop/switch）/P2（repair＋pipeline 集成）/P3（web 监控）不在 P0 范围。

---

## issue_link.py — Problem ↔ GitHub Issue 联动（ADR-015；默认关）

```
tracking_enabled(config)                 → issues.enabled（默认 false；--track-issues 对单次运行开启）
needs_sync(problem)                      → ""（已同步）/ create / comment（复发）/ close（已 resolved）
sync_problem(problem, *, config, dry_run, repo)
                                         → (ok, action, detail)；gh 缺失/失败/超时 → (False, ...)（fail-open）
sync_problems(problems_path, *, config, task_id, dry_run, repo, limit)
                                         → 批量幂等同步；task_id 非空只处理该任务触达的 Problem；返回汇总 dict
```

CLI：`agent_go issues sync [--yes] [--task ID] [--limit N] [--repo R] [--include-evidence] [--json]`（默认 dry-run）；
`agent_go run … --track-issues` 在流水线结束后同步本次任务触达的 Problem。外发正文对家目录/`.agent_go` 脱敏，
默认不含 `evidence`；失败项不写 `issue_synced`（下次自动重试）。

## requirement_decompose.py — 需求拆解服务（Web / CLI 共用）

```
decompose_requirement(requirement, *, repo="", stage="brainstorm", auto_create=False, config=None, logger=None)
  → {units: [...], specs: [{unit, spec_path}], cards: [{unit, card_id, automation} | {unit, error}]}
  ── LLM 拆 3-8 个功能单元 → 每单元生成 7 章节 Task Spec 到 ~/.agent_go/specs/unit-N-<slug>.md
  ── auto_create 时建 implementation 卡片（带 spec_path；automation=auto）
  ── 失败抛 RequirementDecomposeError（空输入 / LLM 失败 / 返回不可解析）
CLI：agent_go kanban decompose -r TEXT | --file PATH [--repo] [--stage] [--auto-create] [--json]
Web：POST /api/kanban/decompose（同一服务；页头「🧩 拆解需求」）
```

## batch_runner.py — 本地后台队列批量执行（roadmap §7.13 后续）

```
select_cards(*, stage="implementation", limit=5, card_ids=None, automation="")
                                         → 从看板取可批跑卡片（implementation/periodic；repo 必须存在）
run_batch(items, *, dry_run=True, keep_going=False, timeout=3600, parallel=1)
                                         → 串行执行（`agent_go --json run … --yes --parallel 1`）；成功 → 卡片流转 operations；
                                           失败默认即停（--keep-going 继续）；流转失败不回滚已跑任务
                                         → 卡片 spec_path 存在时追加 `--spec`（与 Web dispatch 对齐；缺失只告警）
```

CLI：`agent_go kanban batch [--stage C] [--cards c1,c2] [--limit N] [--automation auto|manual|review] [--yes] [--keep-going] [--timeout S] [--json]`（默认 dry-run）。

CLI：`agent_go kanban orchestrate [--stage C] [--cards c1,c2] [--limit N] [--yes] [--auto-merge]
[--allow-unintegrated] [--timeout S] [--json]`（ADR-026；默认 dry-run）。
  - 按 `depends_on` 拓扑波次执行；依赖满足用 Git 祖先检查（`kanban_deps`），不看 `accepted_delivery`。
  - 模式 A（默认）每波结束停下，返回 `pending_merge[]`（含 `agent_go merge <id>`）；人 merge 后重跑推进下一波。
  - 模式 B `--auto-merge`：五条件全满足才自动 merge，每次写 `decision_log`；无 `merge` 权限直接拒绝（退出码 2）。
  - 开跑前拒绝（环/悬空/`depend_on_pending`/target 不一致）→ 整批不执行，退出码 2。
Web：`POST /api/kanban/orchestrate`（默认 `yes=false` 只出计划；`orchestrate.lock` 互斥 → 409；
      RBAC 复用 `run`，模式 B 额外要 `merge` → 403；响应透出 `unintegrated` 标记）。

## rule_set.py — 规则集管线 P0（离线；概念设计 rule-set-pipeline-design §7）

```
parse_condition(text)                    → 受限 DSL 解析为 AST（and/or/not + == != >= <= > <；字段点路径；字面量 int/float/str/bool/null）
eval_condition(condition, state)         → 三值求值 (True|False|None, reason)；缺失字段/类型不匹配 → None；任何异常 fail-open
rule_fires(rule, state)                  → (bool, reason)：仅当结果恰为 True 记命中
default_rules_path()                     → ~/.agent_go/rules/rules.jsonl
rule_sha(rule) / verify_frozen(rule)     → 冻结哈希（rule_id/version/stage/condition/cover）与执行前校验
validate_rule(rule) / check_fields(rule, states)
                                         → 清单 schema+DSL 校验 / 规则引用字段在样本中的可达性
load_rules(path) / save_rules(rules, path)
                                         → JSONL 读写（save 原子替换、按 rule_id+version 排序）
make_rule(...) / upsert_rule(rules, rule)
                                         → 构造（自动 frozen_sha256）/ 合并（同条件去重、换条件升版回 candidate）
promote_rule(rules, rule_id, to, *, report=None, regression_ok=False) / retire_rule(rules, rule_id, reason)
                                         → 状态流转；→ active 强制验证闸②（holdout_n≥100 ∧ holdout_sha ∧ regression_ok）；传 report（replay 产物）则先复算校验再盖章 metrics，regression_ok 仅由人显式背书
candidate_to_rule(cand) / import_candidates(path, rules)
                                         → rule_candidates.jsonl（condition 或 feature/op/threshold）导入
generate_candidates(labeled, *, min_cover, min_precision, max_candidates)
                                         → 单特征阈值扫描（数值阈值每字段上限 NUMERIC_THRESHOLD_CAP=20，超限取等距分位点）；签名只收 (state, 人工标签)＝标签源闸①
load_labeled_states(states_dir, labels_path)
                                         → 读取 state/*.json + labels.jsonl（只收 origin=human）
replay_report(rules, labeled, *, statuses)
                                         → 离线复算：逐规则 tp/fp/fn/tn、precision/recall、fire_rate、联合覆盖、未知字段
holdout_sha_of(report)
                                         → 复算报告的 holdout 摘要（样本 ref 集/标签分布/规则身份/统计；剔时间戳）——promote 盖章依据
shadow_evaluate(rules, state, stage) / append_decisions(task_dir, decisions)
                                         → 影子执行纯函数 + rule_decisions.jsonl 追加（P1 接入点；失败 fail-open）
```

CLI（P0 形态；`agent_go rules` 子命令随 P1 接入 cli.py）：

```
python3 -m agent_go.rule_set [--rules PATH] list|show|validate|import-candidates|generate|replay|promote|retire
       promote <rule_id> --to active [--report REPORT.json] [--regression-ok]   # 报告盖章校验；无报告＝声明值检查
```

边界：零网络、零 runtime 接入；规则只读 state；promote→active 无 force 逃逸；影子记录失败不阻断主链路。
