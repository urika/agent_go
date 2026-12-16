"""kanban-audit 看板审计子命令（注册器模式 ADR-021，由 cli._discover_subcommands 自动发现）。

逐卡核对看板（~/.agent_go/kanban.json）与任务目录/交付分支的一致性，
调用 agent_go.kanban_audit.audit_cards，输出四类清单：
  orphans（repo/task 目录缺失）、mismatched（status 不一致）、
  stale（delivery 分支缺失/meta 不可读）、ok（一致）。

用法:
  agent_go kanban-audit [--json] [--tasks-dir DIR]

--json 输出机器可读结果；默认输出人类可读摘要。审计为只读信息项，
退出码恒为 EX_OK（看板损坏/读取失败时按空看板处理并提示）。
"""

from __future__ import annotations

from ..exit_codes import EX_OK

BUCKET_ORDER = ("orphans", "mismatched", "stale", "ok")
BUCKET_LABELS = {
    "orphans": "孤儿卡（repo/task 目录缺失）",
    "mismatched": "状态不一致（卡 vs meta.json）",
    "stale": "陈旧卡（delivery 分支缺失/meta 不可读）",
    "ok": "一致（ok）",
}


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "kanban-audit", help="看板审计：核对看板卡片与任务目录/交付分支一致性")
    parser.add_argument("--json", dest="json_mode", action="store_true",
                        help="机器可读 JSON 输出")
    parser.add_argument("--tasks-dir", dest="tasks_dir", default="",
                        help="任务根目录（默认 ~/.agent_go）")
    dispatch_map["kanban-audit"] = cmd_kanban_audit


def cmd_kanban_audit(args) -> None:
    import sys

    from .. import kanban
    from ..kanban_audit import audit_cards
    from ..config import AGENT_GO_DIR

    tasks_dir = getattr(args, "tasks_dir", "") or str(AGENT_GO_DIR)
    board = kanban.load_board(force=True)
    result = audit_cards(board, tasks_dir)
    counts = {k: len(result.get(k, [])) for k in BUCKET_ORDER}
    findings = sum(counts[k] for k in ("orphans", "mismatched", "stale"))

    if getattr(args, "json_mode", False):
        import json
        print(json.dumps({
            "tasks_dir": tasks_dir,
            "cards_total": sum(counts.values()),
            "counts": counts,
            "buckets": {k: result.get(k, []) for k in BUCKET_ORDER},
        }, ensure_ascii=False, indent=2))
        sys.exit(EX_OK)

    from ..console import _LazyConsole
    console = _LazyConsole()
    console.print("看板审计: %s（任务目录 %s）" % (kanban.board_path(), tasks_dir))
    for bucket in BUCKET_ORDER:
        items = result.get(bucket, [])
        console.print("  %s: %d" % (BUCKET_LABELS[bucket], len(items)))
        for it in items[:10]:
            reason = it.get("reason") or ""
            console.print("    - %s%s" % (
                it.get("card_id", "<unknown>"),
                (" — " + reason) if reason else ""))
        if len(items) > 10:
            console.print("    ...（其余 %d 项省略）" % (len(items) - 10))
    if findings:
        console.print("发现 %d 项问题（orphans/mismatched/stale）" % findings)
    else:
        console.print("全部一致，无问题")
    sys.exit(EX_OK)
