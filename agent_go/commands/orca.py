"""`agent_go orca` 子命令组（ADR-027）。

注册器模式（ADR-021）：本文件由 cli._discover_subcommands 自动发现，无需改 cli.py。

出站（orca_bridge）
- project：按 stage 与计数重算一个任务的 Orca 卡片字段（FR-A24）。--dry-run 只算不写，也不调用 orca。
- metrics：三项度量单列（D12）——人工介入时长、超时取消数、投递成功率与投影延迟。
- smoke：命令面冒烟（G-10）。只读，只打本机 Orca。

入站与接管（orca_inbound，ORC-3）
- precheck：冻结预检（D6）。swe-eval 在批跑、引擎有流量、评测 fixture 不干净，任一成立即非零退出，
  可直接作 Orca automation 的 --precheck。
- submit：通道一。再跑一次预检，经看板建卡（automation=manual，带 origin），由人在 Web 台派发。
- adopt／release：把失败子任务的现场交给人在 Orca 里修／解除在用标记（D7）。
- template／selfcheck：通道二的环境模板与启动自检。

整合默认全关：入站的 submit 需要 orca.inbound_enabled=true；其余命令只在人显式调用时才动。
"""

from __future__ import annotations

import sys

from ..console import _LazyConsole
from ..exit_codes import EX_ERROR, EX_USAGE

_STATE_ICON = {"clear": "✅", "frozen": "⛔", "unknown": "❓"}


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "orca", help="Orca 交互面整合（ADR-027，默认关）：project/metrics/smoke/precheck/submit/adopt/release")
    group = parser.add_subparsers(dest="orca_action", help="操作")
    project = group.add_parser("project", help="按 stage 与计数重放一个任务的 Orca 卡片字段")
    project.add_argument("--task", required=True, help="任务编号")
    project.add_argument("--dry-run", action="store_true", dest="dry_run",
                         help="只算不写，也不调用 orca")
    project.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    metrics = group.add_parser("metrics", help="人工介入时长、超时取消数、投递成功率与投影延迟（单列）")
    metrics.add_argument("--task", default="", help="只看一个任务；不给则看全部")
    metrics.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    smoke = group.add_parser("smoke", help="命令面冒烟：只读，只打本机 Orca")
    smoke.add_argument("--repo", default="", help="顺带核对这个仓库路径能否解析出卡片编号")
    smoke.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    precheck = group.add_parser("precheck", help="冻结预检：批跑进行中、引擎有流量、fixture 不干净则非零退出")
    precheck.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    submit = group.add_parser("submit", help="通道一：预检后经看板建卡（由人在 Web 台派发）")
    submit.add_argument("--pack", required=True, help="场景包名称")
    submit.add_argument("--repo", required=True, help="目标仓库的主检出路径")
    submit.add_argument("--dry-run", action="store_true", dest="dry_run", help="只预检、只算卡片字段，不建卡")
    submit.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    adopt = group.add_parser("adopt", help="把失败子任务的现场交给人在 Orca 里修（输出启动命令）")
    adopt.add_argument("--task", required=True, help="任务编号")
    adopt.add_argument("--sub", default="", help="只采用这一个子任务；不给则采用全部保留的现场")
    adopt.add_argument("--prompt", default="", help="替换默认的修复指引")
    adopt.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    release = group.add_parser("release", help="删除 .adopted 在用标记；之后 clean 才会清这个任务")
    release.add_argument("--task", required=True, help="任务编号")
    release.add_argument("--sub", default="", help="只解除这一个子任务的标记")
    release.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    template = group.add_parser("template", help="通道二的环境模板：settings 的 env 块、提示词、预检与自检命令")
    template.add_argument("--pack", required=True, help="场景包名称")
    template.add_argument("--repo", required=True, help="目标仓库的主检出路径")
    template.add_argument("--run-id", default="", dest="run_id", help="运行编号；不给则按当前时间生成")
    template.add_argument("--task", default="", help="任务文本（run 的位置参数）；不给则用「按场景包 … 的规格执行任务」")
    template.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    selfcheck = group.add_parser("selfcheck", help="启动自检：核对代理把本会话的请求强制走本地")
    selfcheck.add_argument("--model", default="", help="自检请求用的模型；不给则取 ANTHROPIC_MODEL")
    selfcheck.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    dispatch_map["orca"] = cmd_orca


def _print_precheck(console, report: dict) -> None:
    console.print(f"冻结预检（{report['checked_at']}）：{'通过' if report['ok'] else '未通过'}")
    for row in report["checks"]:
        console.print(f"  {_STATE_ICON.get(row['state'], '?')} {row['label']}: {row['detail']}")
    fixtures = report["fixtures"]
    console.print(f"  {'✅' if fixtures['clean'] else '⛔'} 评测 fixture: {fixtures['detail']}")
    console.print(f"  {'✅' if report['web_ok'] else '⚠️ '} Web 台: "
                   + ("可达" if report["web_ok"] else "不可达（orca:auto 的运行要求可达）"))


def _inbound(console, action: str, args, as_json: bool) -> None:
    from .. import orca_bridge, orca_inbound
    from ..config import load_config

    config = load_config()
    try:
        if action == "precheck":
            report = orca_inbound.precheck(config)
            if as_json:
                console.data(report)
            else:
                _print_precheck(console, report)
                if not report["ok"]:
                    console.warning("预检未通过：" + "；".join(report["reasons"]))
            if not report["ok"]:
                sys.exit(EX_ERROR)
            return

        if action == "submit":
            result = orca_inbound.submit(str(args.pack), str(args.repo), config,
                                         dry_run=bool(getattr(args, "dry_run", False)))
            if as_json:
                console.data(result)
            else:
                card = result["card"]
                console.print(("将建卡" if result["dry_run"] else "已建卡") + f": {card['title']}")
                console.print(f"  列: {card['stage']}｜automation: {card['automation']}｜来源: {card['origin']}"
                              f"｜场景包: {card['pack']}")
                console.print(f"  仓库: {card['repo']}")
                if not result["dry_run"]:
                    console.print(f"  卡片编号: {result['card_id']}")
                    console.print("  下一步：在 Web 台看板里派发。派发强制走人工确认，任务停在 Plan 门。")
                _print_precheck(console, result["precheck"])
            return

        if action == "template":
            result = orca_inbound.template(str(args.pack), str(args.repo), config,
                                           run_id=str(getattr(args, "run_id", "") or ""),
                                           task=str(getattr(args, "task", "") or ""))
            if as_json:
                console.data(result)
            else:
                console.print(f"运行编号: {result['run_id']}｜会话键: {result['session_key']}")
                console.print("\n1) 预检命令（建 automation 时填 --precheck）：")
                console.print(f"   {result['precheck_command']}")
                console.print("\n2) settings 文件的 env 块（逐字写入）：")
                console.print(f"   ANTHROPIC_BASE_URL={result['settings_env']['ANTHROPIC_BASE_URL']}")
                console.print("   ANTHROPIC_CUSTOM_HEADERS="
                              + result['settings_env']['ANTHROPIC_CUSTOM_HEADERS'].replace("\n", "\\n"))
                console.print(f"   AGENT_GO_ORIGIN={result['settings_env']['AGENT_GO_ORIGIN']}")
                console.print("\n3) 提示词：")
                for line in result["prompt"].splitlines():
                    console.print(f"   {line}")
                console.print("\n4) automation 创建命令（触发时间由你定，补 --trigger …）：")
                console.print(f"   {result['automation_command']}")
                console.print("\n5) 启动自检（会话开始后先跑一次）：")
                console.print(f"   {result['selfcheck_command']}")
                console.print("\n注意：")
                for note in result["notes"]:
                    console.print(f"  - {note}")
            return

        if action == "selfcheck":
            result = orca_inbound.selfcheck(model=str(getattr(args, "model", "") or ""))
            if as_json:
                console.data(result)
            elif result["ok"]:
                console.print(f"✅ 自检通过：响应头 X-Proxy-Route-Target={result['route_target']}，请求被强制走本地。")
            else:
                console.error(f"❌ 自检未通过：{result['reason']}")
            if not result["ok"]:
                sys.exit(EX_ERROR)
            return

        task_id = str(getattr(args, "task", "") or "")
        if action == "adopt":
            result = orca_inbound.adopt(task_id, config, sub=str(getattr(args, "sub", "") or ""),
                                        prompt=str(getattr(args, "prompt", "") or ""))
            if as_json:
                console.data(result)
            else:
                for item in result["adopted"]:
                    console.print(f"\n子任务 {item['sub_id']}（{item['status']}）: {item['failure_reason'] or '—'}")
                    console.print(f"  现场: {item['worktree']}")
                    console.print("  启动命令（由你执行）：")
                    console.print(f"  {item['command']}")
                console.print("\n注意：")
                for note in result["notes"]:
                    console.print(f"  - {note}")
            return

        if action == "release":
            result = orca_inbound.release(task_id, sub=str(getattr(args, "sub", "") or ""))
            if as_json:
                console.data(result)
            else:
                console.print(f"已解除任务 {result['task_id']} 的在用标记：" + "、".join(result["released"])
                              + "。clean 现在会清这个任务。")
            return
    except orca_inbound.InboundError as exc:
        if as_json:
            console.data({"ok": False, "error": str(exc)})
        else:
            console.error(f"❌ {exc}")
        sys.exit(exc.exit_code)
    except orca_bridge.OrcaError as exc:
        if as_json:
            console.data({"ok": False, "error": f"orca 命令失败：{exc}"})
        else:
            console.error(f"orca 命令失败: {exc}")
        sys.exit(EX_ERROR)
    except Exception as exc:  # noqa: BLE001 — 建卡等步骤抛出的业务错误也要干净地报出来
        from ..kanban import KanbanError
        if not isinstance(exc, KanbanError):
            raise
        if as_json:
            console.data({"ok": False, "error": str(exc)})
        else:
            console.error(f"❌ {exc}")
        sys.exit(EX_USAGE)


_INBOUND_ACTIONS = ("precheck", "submit", "adopt", "release", "template", "selfcheck")


def cmd_orca(args) -> None:
    from .. import orca_bridge
    from ..config import AGENT_GO_DIR, load_config

    console = _LazyConsole()
    action = str(getattr(args, "orca_action", "") or "")
    as_json = bool(getattr(args, "json_mode", False))

    if action in _INBOUND_ACTIONS:
        _inbound(console, action, args, as_json)
        return

    if action == "smoke":
        result = orca_bridge.smoke(str(getattr(args, "repo", "") or ""))
        if as_json:
            console.data(result)
        else:
            for name, check in result["checks"].items():
                console.print(f"{'✅' if check['ok'] else '❌'} {name}: {check['detail']}")
        if not result["ok"]:
            sys.exit(EX_ERROR)
        return

    task_id = str(getattr(args, "task", "") or "")
    task_dir = AGENT_GO_DIR / task_id
    if task_id and not task_dir.is_dir():
        console.error(f"任务不存在: {task_id}")
        sys.exit(EX_USAGE)

    if action == "metrics":
        dirs = [task_dir] if task_id else sorted(p for p in AGENT_GO_DIR.glob("task-*") if p.is_dir())
        result = orca_bridge.gate_metrics(dirs)
        if as_json:
            console.data(result)
        else:
            rate = result["projection_success_rate"]
            latency = result["projection_latency_ms"]
            console.print("Orca 投影度量（单列，不与 Accepted Delivery 并读）")
            console.print(f"  人工介入时长: {result['human_intervention_minutes']} 分钟（{result['gates_cleared']} 道门解除）")
            console.print(f"  超时取消数:   {result['gate_timeouts']}")
            console.print(f"  投递成功率:   {result['projection_succeeded']}/{result['projection_total']}"
                          + (f"（{rate * 100:.1f}%）" if rate is not None else ""))
            console.print("  投影延迟:     "
                          + (f"均值 {latency['mean']}ms，最大 {latency['max']}ms" if latency else "暂无数据"))
        return

    if action == "project":
        config = load_config()
        dry_run = bool(getattr(args, "dry_run", False))
        if not dry_run and not orca_bridge.projection_events(config):
            console.error("orca.enabled 未开启：重放会写 Orca 卡片，需要先开启出站开关。"
                          "只想看会写什么，加 --dry-run。")
            sys.exit(EX_USAGE)
        try:
            result = orca_bridge.replay_task(task_dir, config, dry_run=dry_run)
        except orca_bridge.OrcaError as exc:
            console.error(f"orca 命令失败: {exc}")
            sys.exit(EX_ERROR)
        if as_json:
            console.data(result)
        else:
            label = "将写入" if dry_run else "已写入"
            console.print(f"{label} {result['task_id']}: 看板状态={result['status']} "
                          f"未读={'是' if result['unread'] else '否'}")
            console.print(f"  评论: {result['comment']}")
        if not result.get("ok"):
            if not as_json:
                console.warning(f"未写入：{result.get('reason')}（仓库 {result.get('repo') or '?'}）")
            sys.exit(EX_ERROR)
        return

    console.print("用法: agent_go orca <project|metrics|smoke|precheck|submit|adopt|release|template|selfcheck> …"
                  "（各项加 --help 查看参数）")
    sys.exit(EX_USAGE)
