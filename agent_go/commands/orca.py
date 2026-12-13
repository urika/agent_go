"""`agent_go orca` 子命令组（ADR-027）。

注册器模式（ADR-021）：本文件由 cli._discover_subcommands 自动发现，无需改 cli.py。

- project：按 stage 与计数重算一个任务的 Orca 卡片字段（FR-A24）。--dry-run 只算不写，也不调用 orca。
- metrics：三项度量单列（D12）——人工介入时长、超时取消数、投递成功率与投影延迟。
- smoke：命令面冒烟（G-10）。只读，只打本机 Orca。

入站的 precheck、submit、adopt、release 属 roadmap ORC-3，尚未落地。
整合默认全关：本组三个操作都不改变任何既有命令的行为。
"""

from __future__ import annotations

import sys

from ..console import _LazyConsole
from ..exit_codes import EX_ERROR, EX_USAGE


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "orca", help="Orca 交互面整合（ADR-027，默认关）：project/metrics/smoke")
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
    dispatch_map["orca"] = cmd_orca


def cmd_orca(args) -> None:
    from .. import orca_bridge
    from ..config import AGENT_GO_DIR, load_config

    console = _LazyConsole()
    action = str(getattr(args, "orca_action", "") or "")
    as_json = bool(getattr(args, "json_mode", False))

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

    console.print("用法: agent_go orca <project|metrics|smoke> …（各项加 --help 查看参数）")
    sys.exit(EX_USAGE)
