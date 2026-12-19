"""events-query 子命令：跨任务事件查询（注册器模式 ADR-021）。

只读扫描 AGENT_GO_DIR 下各任务目录的 events.jsonl（events_query.iter_task_events），
经 query_events 过滤、count_by_event/count_by_task 聚合后输出。本模块仅做参数
解析与输出格式化，不复制扫描/过滤/聚合逻辑。

选项：
  --type TYPE         按事件 type 精确过滤；
  --task TASK_ID      按来源任务目录名精确过滤；支持逗号分隔多值（如 a,b，
                      命中任一即入选，等价于多次单查的并集）；
  --since SPEC        起始时间：ISO（2026-12-01 / 2026-12-01T12:00:00）或
                      「N小时前/N分钟前」；非法值友好报错退出码 1；
  --until SPEC        截止时间，同 --since 口径；
  --subtask SUB_ID    按子任务 id（data.sub_id / data.subtask_id）过滤；
  --limit N           明细最多渲染 N 行（聚合始终全量）；
  --format json|md    输出格式（默认 md）。

退出码：正常 EX_OK=0；--since/--until 非法 EX_ERROR=1（友好报错）。
只读命令，不修改任何状态。
"""

from __future__ import annotations

import sys
from typing import List, Optional, Union

from ..exit_codes import EX_ERROR, EX_OK


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "events-query", help="跨任务事件查询：流式扫全部任务目录 events.jsonl")
    parser.add_argument("--type", dest="event_type", default=None,
                        help="按事件 type 精确过滤（如 verify/commit/task_end）")
    parser.add_argument("--task", dest="task_id", default=None,
                        help="按来源任务目录名精确过滤；支持逗号分隔多值（如 a,b）")
    parser.add_argument("--since", default=None,
                        help="起始时间：ISO（2026-12-01）或「N小时前/N分钟前」")
    parser.add_argument("--until", default=None,
                        help="截止时间：ISO 或「N小时前/N分钟前」")
    parser.add_argument("--subtask", dest="subtask_id", default=None,
                        help="按子任务 id 过滤（data.sub_id / data.subtask_id）")
    parser.add_argument("--limit", type=int, default=None,
                        help="明细最多渲染 N 行（聚合统计始终基于全量）")
    parser.add_argument("--format", dest="fmt", choices=["json", "md"], default="md",
                        help="输出格式：json=机读；md=人类可读（默认）")
    dispatch_map["events-query"] = cmd_events_query


def _truncate_str(value, limit=60):
    """超长字符串截断：>limit 取前 limit 字符加省略号「…」（与明细表 etype 口径一致，002503）。"""
    if not isinstance(value, str):
        return value
    return value if len(value) <= limit else value[:limit] + "…"


def render_md(rows, limit=None):
    """渲染入口：委托引擎 render_md，再对聚合表（## 按事件类型）type 列截断。

    聚合表 type 列与明细表 etype 采用同一截断口径（>60 取前 60 加「…」）；
    明细表、按任务表及其他列不动。
    """
    from ..events_query import render_md as _engine_render_md
    text = _engine_render_md(rows, limit=limit)
    out = []
    in_type_table = False
    for line in text.split("\n"):
        if line.startswith("## "):
            in_type_table = line.strip() == "## 按事件类型"
        elif (in_type_table and line.startswith("|")
              and not line.startswith("|---") and not line.startswith("| type |")):
            parts = line.split("|")  # ['', ' type ', ' count ', '']
            if len(parts) == 4:
                parts[1] = " %s " % _truncate_str(parts[1].strip())
                line = "|".join(parts)
        out.append(line)
    return "\n".join(out)


def _parse_task_ids(raw: Optional[str]) -> Union[str, List[str], None]:
    """把 --task 原始值解析为 query_events 的 task_id 入参。

    逗号分隔多值：按 ',' 分割 → 每项 strip() → 过滤空片段。
    - 未提供（None）或片段全为空 → None（不过滤，避免产生空 task_id）；
    - 单个片段 → str（与旧单值路径传法完全一致，无回归）；
    - 多个片段 → list[str]（query_events OR 语义：命中任一即入选，
      等价于分别单查的并集，事件保持扫描顺序）。
    """
    if raw is None:
        return None
    items = [item.strip() for item in raw.split(",")]
    items = [item for item in items if item]
    if not items:
        return None
    if len(items) == 1:
        return items[0]
    return items


def cmd_events_query(args) -> None:
    from ..config import AGENT_GO_DIR
    from ..console import _LazyConsole
    from ..events_query import (
        count_by_event, count_by_task, iter_task_events, query_events,
    )

    console = _LazyConsole()

    # 时间参数预解析：非法即友好报错（与 review-ledger 的 --since 口径一致）
    for flag in ("since", "until"):
        raw = getattr(args, flag, None)
        if raw is None:
            continue
        from ..events_query import parse_time_spec
        if parse_time_spec(raw) is None:
            console.error("--%s 需要 ISO 时间或「N小时前/N分钟前」，收到: %s" % (flag, raw))
            sys.exit(EX_ERROR)

    limit = getattr(args, "limit", None)
    if limit is not None and limit < 0:
        console.error("--limit 需要非负整数，收到: %s" % limit)
        sys.exit(EX_ERROR)

    # --task 解析：逗号分隔多值（_parse_task_ids：strip 每项、过滤空片段；
    # 单片段传 str 保持旧路径一致，多片段传 list[str] OR 语义，全空视为未提供）
    task_id = _parse_task_ids(getattr(args, "task_id", None))

    rows = list(iter_task_events(AGENT_GO_DIR))
    rows = query_events(
        rows,
        event_type=getattr(args, "event_type", None),
        task_id=task_id,
        since=getattr(args, "since", None),
        until=getattr(args, "until", None),
        subtask_id=getattr(args, "subtask_id", None),
    )

    if getattr(args, "fmt", "md") == "json":
        console.data({
            "total": len(rows),
            "events": rows,
            "by_event": count_by_event(rows),
            "by_task": count_by_task(rows),
        })
        sys.exit(EX_OK)

    console.force(render_md(rows, limit=limit))
    sys.exit(EX_OK)


# 兼容别名：编排层/外部以 handle_events_query 名义引用本命令入口
# （注册器模式内部仍走 dispatch_map["events-query"] = cmd_events_query）。
handle_events_query = cmd_events_query
