"""cost-weekly 子命令（注册器模式 ADR-021，由 cli._discover_subcommands 自动发现）。

任务成本周报：扫 ~/.agent_go（或 --tasks-dir）下 task-*/metering.jsonl，
按 ISO 周聚合成本/用量，周倒序输出 Markdown 表格（默认）或 JSON。
全链 fail-open：缺目录/坏行/空数据不抛异常。
"""

from __future__ import annotations

import json
from pathlib import Path


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "cost-weekly", help="任务成本周报：按 ISO 周聚合 metering 用量与成本")
    parser.add_argument("--tasks-dir", default=None,
                        help="任务数据目录（默认 ~/.agent_go）")
    parser.add_argument("--weeks", type=int, default=0, metavar="N",
                        help="只显示最近 N 周（0=全部）")
    parser.add_argument("--json", dest="json_mode", action="store_true",
                        help="机器可读 JSON 输出")
    parser.add_argument("--markdown", dest="markdown_mode", action="store_true",
                        help="Markdown 表格输出（默认）")
    dispatch_map["cost-weekly"] = cmd_cost_weekly


def _load_local_models(tasks_dir: Path) -> set:
    """从 tasks_dir/config.json 读 local_model_cost 的键集合；失败返回空集。"""
    path = tasks_dir / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    cfg = data.get("local_model_cost")
    if not isinstance(cfg, dict):
        return set()
    return {str(k) for k in cfg.keys()}


def cmd_cost_weekly(args) -> None:
    from ..console import _LazyConsole
    from ..cost_weekly import aggregate_weekly, render_json, render_markdown, scan_task_dirs

    console = _LazyConsole()

    if getattr(args, "tasks_dir", None):
        tasks_dir = Path(args.tasks_dir).expanduser()
    else:
        from ..config import AGENT_GO_DIR
        tasks_dir = AGENT_GO_DIR

    rows = scan_task_dirs(tasks_dir)
    local_models = _load_local_models(tasks_dir)
    agg = aggregate_weekly(rows, tz_offset=8, local_models=local_models)
    weeks = getattr(args, "weeks", 0) or 0

    if getattr(args, "json_mode", False):
        console.force(render_json(agg, weeks=weeks))
    else:
        console.force(render_markdown(agg, weeks=weeks))
