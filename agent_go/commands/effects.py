"""持久副作用队列运维命令（P0/ADR-023）：list / drain / dead / retry。

注册器模式（ADR-021）：本文件由 cli._discover_subcommands 自动发现，无需改 cli.py。
默认队列为空且功能默认关闭——任何动作都安全。
"""

from __future__ import annotations


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "effects", help="持久副作用队列（P0/ADR-023，默认关）：list/drain/dead/retry")
    parser.add_argument("action", nargs="?", choices=["list", "drain", "dead", "retry"],
                        default="list",
                        help="list=待执行队列；drain=立即补投；dead=已放弃；"
                             "retry=重放 dead 行（位置参数一或多个 id，仅对 dead 行生效："
                             "generation+1、重新到期、attempts 归零重给满退避预算）")
    parser.add_argument("ids", nargs="*", metavar="id",
                        help="retry 的目标行 id（可多个；其他 action 忽略）")
    parser.add_argument("--limit", type=int, default=0,
                        help="drain 单次最多处理条数（0=不限）")
    parser.add_argument("--json", action="store_true", dest="json_mode",
                        help="JSON 输出")
    dispatch_map["effects"] = cmd_effects


def cmd_effects(args) -> None:
    from .. import effects
    from ..console import _LazyConsole

    console = _LazyConsole()
    action = getattr(args, "action", "list")
    as_json = bool(getattr(args, "json_mode", False))
    limit = int(getattr(args, "limit", 0) or 0)

    if action == "retry":
        ids = list(getattr(args, "ids", None) or [])
        result = effects.retry(ids)
        if as_json:
            console.data(result)
            return
        for item in result["retried"]:
            console.print(f"retried: id={item['id']}")
        for item in result["rejected"]:
            console.print(f"rejected: id={item['id']} reason={item['reason']}")
        if not result["retried"] and not result["rejected"]:
            console.print("retry: 未提供 id")
        return

    if action == "drain":
        stats = effects.drain(max_items=limit or None)
        if as_json:
            console.data(stats)
        else:
            console.print(
                "effect drain: processed={processed} succeeded={succeeded} "
                "failed={failed} dead={dead} skipped={skipped}".format(**stats))
        return

    include_dead = action == "dead"
    rows = effects.pending(include_dead=include_dead)
    if include_dead:
        rows = [row for row in rows if row.get("dead")]
    if as_json:
        console.data(rows)
        return
    if not rows:
        console.print("effect 队列为空")
        return
    console.table(
        ["kind", "key", "seq", "attempts", "due", "last_error"],
        [[str(r["kind"]), str(r["key"]), str(r["seq"]), str(r["attempts"]),
          f"{float(r['due']):.0f}", str(r.get("last_error") or "")[:60]] for r in rows],
    )
