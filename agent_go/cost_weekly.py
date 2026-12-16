"""任务成本周报纯函数层（roadmap OPS「月度用量核对」数据底座）。

三层纯函数（不做 IO 副作用之外的任何事，全链 fail-open）：
  scan_task_dirs(tasks_dir)   扫 <tasks_dir>/task-*/metering.jsonl，逐行取计量字段；
                              坏 JSON 行跳过、缺文件/缺目录容错、缺字段容忍。
  aggregate_weekly(rows, tz_offset=8)
                              按 ISO 周聚合为 {"2026-W50": {...}}；本地/云判定：
                              actual_model 命中 local_model_cost 配置键=本地，否则云；
                              ts 缺失或不可解析的行计入 "unknown" 周。
  render_markdown(agg) / render_json(agg)
                              周倒序表格 / JSON 渲染。

零外部依赖（stdlib only），不改任何既有模块。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

__all__ = [
    "scan_task_dirs",
    "aggregate_weekly",
    "render_markdown",
    "render_json",
]

# 每行 metering 只取这些字段（容忍缺失，缺失按 0/None 处理）
_ROW_FIELDS = (
    "role", "model", "actual_model",
    "prompt_tokens", "completion_tokens", "cost_usd", "ts",
)

_UNKNOWN_WEEK = "unknown"


def _coerce_number(value: Any) -> float:
    """把 token/cost 字段安全转成 float；bool/非法值按 0。"""
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _coerce_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def scan_task_dirs(tasks_dir) -> List[dict]:
    """扫描 tasks_dir 下所有 task-*/metering.jsonl，返回扁平行列表。

    每行取 role/model/actual_model/prompt_tokens/completion_tokens/cost_usd/ts，
    另附 task_id（目录名）与 source_file（文件路径）便于溯源。
    坏 JSON 行跳过；文件不可读、目录不存在均容错（返回已扫到的部分/空列表）。
    """
    rows: List[dict] = []
    try:
        base = Path(tasks_dir)
        if not base.is_dir():
            return rows
        task_dirs = sorted(base.glob("task-*"))
    except OSError:
        return rows

    for task_dir in task_dirs:
        if not task_dir.is_dir():
            continue
        metering = task_dir / "metering.jsonl"
        if not metering.is_file():
            continue
        try:
            raw_lines = metering.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue  # 缺文件/不可读容错
        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue  # 坏 JSON 行跳过
            if not isinstance(obj, dict):
                continue
            row: Dict[str, Any] = {"task_id": task_dir.name, "source_file": str(metering)}
            for field in _ROW_FIELDS:
                row[field] = obj.get(field)
            rows.append(row)
    return rows


def _iso_week_key(dt: datetime) -> str:
    """ISO 周键，如 2026-W50（ISO 8601 周历，跨年归属由 isocalendar 决定）。"""
    iso = dt.isocalendar()
    return "%04d-W%02d" % (iso[0], iso[1])


def _parse_ts(ts: Any, tz_offset: float) -> Optional[datetime]:
    """解析 ts 字符串为 aware datetime（先按 UTC 解读，再按 tz_offset 平移）。

    返回 None 表示缺失/不可解析（调用方计入 unknown 周）。
    支持带 Z、带 ±HH:MM 偏移、以及朴素 ISO 字符串。
    """
    if not ts or not isinstance(ts, str):
        return None
    text = ts.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        # 朴素时间：按 UTC 解读后应用 tz_offset
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc) + timedelta(hours=tz_offset)
    return dt


def _empty_bucket() -> Dict[str, Any]:
    return {
        "task_count": 0,
        "planner_calls": 0,
        "worker_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cloud_cost_usd": 0.0,
        "local_cost_usd": 0.0,
    }


def aggregate_weekly(rows: Iterable[dict], tz_offset: float = 8,
                     local_models: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """按 ISO 周聚合行数据。

    tz_offset：把 UTC 时间平移该小时数后再取 ISO 周（默认 +8）。
    local_models：本地模型名集合（通常来自 config 的 local_model_cost 键）；
                  None 视为空集合（全部按云计）。
    ts 缺失/不可解析的行计入 "unknown" 周。
    """
    local_set = set(local_models) if local_models else set()
    agg: Dict[str, Any] = {}
    seen_tasks: Dict[str, set] = {}

    for row in rows or []:
        if not isinstance(row, dict):
            continue
        dt = _parse_ts(row.get("ts"), tz_offset)
        week = _iso_week_key(dt) if dt else _UNKNOWN_WEEK

        bucket = agg.get(week)
        if bucket is None:
            bucket = _empty_bucket()
            agg[week] = bucket
            seen_tasks[week] = set()

        role = _coerce_str(row.get("role")).strip().lower()
        if role == "planner":
            bucket["planner_calls"] += 1
        elif role == "worker":
            bucket["worker_calls"] += 1

        bucket["input_tokens"] += int(_coerce_number(row.get("prompt_tokens")))
        bucket["output_tokens"] += int(_coerce_number(row.get("completion_tokens")))

        cost = _coerce_number(row.get("cost_usd"))
        actual_model = _coerce_str(row.get("actual_model")).strip()
        if actual_model in local_set:
            bucket["local_cost_usd"] += cost
        else:
            bucket["cloud_cost_usd"] += cost

        task_id = _coerce_str(row.get("task_id"))
        if task_id:
            seen_tasks[week].add(task_id)

    # task_count 依赖全部行扫完后才知道，统一回填
    for week, bucket in agg.items():
        bucket["task_count"] = len(seen_tasks.get(week, set()))
        bucket["cloud_cost_usd"] = round(bucket["cloud_cost_usd"], 6)
        bucket["local_cost_usd"] = round(bucket["local_cost_usd"], 6)

    return agg


def _week_sort_key(week: str) -> tuple:
    """周倒序排序键：unknown 排最后，其余按 ISO 周降序。"""
    if week == _UNKNOWN_WEEK:
        return (1, 0, 0)
    try:
        # 形如 2026-W50
        year_s, _, w_s = week.partition("-W")
        return (0, -int(year_s), -int(w_s))
    except ValueError:
        return (0, 0, 0)


def _sorted_weeks(agg: Dict[str, Any], weeks: Optional[int] = None) -> List[str]:
    weeks_sorted = sorted(agg.keys(), key=_week_sort_key)
    if weeks is not None and weeks > 0:
        # 只显示最近 N 周：从倒序头部截取，unknown 不参与截取
        real = [w for w in weeks_sorted if w != _UNKNOWN_WEEK]
        unknown = [w for w in weeks_sorted if w == _UNKNOWN_WEEK]
        weeks_sorted = real[:weeks] + unknown
    return weeks_sorted


def render_markdown(agg: Dict[str, Any], weeks: Optional[int] = None) -> str:
    """周倒序 Markdown 表格；空聚合返回一句说明（不抛异常）。"""
    week_keys = _sorted_weeks(agg, weeks)
    if not week_keys:
        return "# 任务成本周报\n\n（无计量数据）\n"

    lines = [
        "# 任务成本周报",
        "",
        "| 周 | 任务数 | planner 调用 | worker 调用 | 输入 tokens | 输出 tokens | 云成本($) | 本地成本($) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for week in week_keys:
        b = agg.get(week) or _empty_bucket()
        lines.append(
            "| %s | %d | %d | %d | %d | %d | %.4f | %.4f |" % (
                week,
                b.get("task_count", 0),
                b.get("planner_calls", 0),
                b.get("worker_calls", 0),
                b.get("input_tokens", 0),
                b.get("output_tokens", 0),
                b.get("cloud_cost_usd", 0.0),
                b.get("local_cost_usd", 0.0),
            )
        )
    return "\n".join(lines) + "\n"


def render_json(agg: Dict[str, Any], weeks: Optional[int] = None) -> str:
    """JSON 渲染（周倒序键序）；空聚合渲染为 {}。"""
    week_keys = _sorted_weeks(agg, weeks)
    ordered = {week: agg[week] for week in week_keys}
    return json.dumps(ordered, ensure_ascii=False, indent=2)
