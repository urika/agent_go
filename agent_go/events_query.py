"""跨任务事件查询引擎：流式扫描全部任务目录的 events.jsonl，提供过滤与聚合。

events.jsonl 是编排级事件真源（events.py，ADR-010 阶段 2），但此前只能逐任务
查看。本模块补上跨任务查询面（只读）：

- ``iter_task_events(tasks_dir)``：流式扫全部任务目录的 events.jsonl，坏 JSON 行
  跳过、坏目录容错、单任务损坏不影响整体；每条行带 ``task_id`` 来源字段。
- ``query_events(rows, ...)``：纯函数过滤（event_type/task_id/since/until/
  subtask_id），since/until 接受 epoch 毫秒或 parse_time_spec 解析结果。
- ``parse_time_spec(spec, now_ms=None)``：时间解析，两形态——ISO（``fromisoformat``
  兼容 ``YYYY-MM-DD`` 与 ``YYYY-MM-DDTHH:MM:SS``）与「N小时前/N分钟前」相对时间；
  非法返回 None。
- ``count_by_event(rows)`` / ``count_by_task(rows)``：聚合器（纯函数）。

容错口径与 review_ledger 一致：任何目录/文件异常只跳过，不中断、不抛异常。
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Iterator, List, Optional, Union

EVENTS_FILENAME = "events.jsonl"

# render_md 单条事件内容（data 摘要）的最大渲染长度：超长截断并加省略标记
MAX_EVENT_CONTENT_CHARS = 200

# parse_time_spec 返回值：epoch 毫秒（int）或 None
TimeSpec = Optional[int]


def _iso_to_ms(value: str) -> Optional[int]:
    """ISO 字符串 → epoch 毫秒；无时区按 UTC 处理（与 review-ledger 口径一致）。"""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_utc())
    return int(dt.timestamp() * 1000)


def _utc():
    # Python 3.9 兼容：timezone.utc 的局部别名（避免顶层 import 散落）
    from datetime import timezone
    return timezone.utc


def parse_time_spec(spec: Union[str, int, float, None], now_ms: Optional[int] = None) -> TimeSpec:
    """时间规格 → epoch 毫秒；非法返回 None。

    两形态：
    - ISO：``datetime.fromisoformat`` 可解析的字符串（``2026-12-01``、
      ``2026-12-01T12:00:00``、带 ``+08:00``/``Z`` 偏移均可）；无时区按 UTC。
    - 相对：``N小时前`` / ``N分钟前``（N 为非负整数，含小数容错后取整）。

    已经是 int/float 的 epoch 毫秒直接透传（内部调用方便）。
    """
    if spec is None:
        return None
    if isinstance(spec, bool):  # bool 是 int 子类，显式拒绝
        return None
    if isinstance(spec, (int, float)):
        return int(spec)
    if not isinstance(spec, str):
        return None
    text = spec.strip()
    if not text:
        return None
    # 相对形态：N小时前 / N分钟前（也容忍「前」缺「小时/分钟」的写法？不——严格两形态）
    for suffix, unit_ms in (("小时前", 3600_000), ("分钟前", 60_000)):
        if text.endswith(suffix):
            num = text[: -len(suffix)].strip()
            try:
                n = float(num)
            except ValueError:
                return None
            if n < 0:
                return None
            base = now_ms if now_ms is not None else int(time.time() * 1000)
            return int(base - n * unit_ms)
    # ISO 形态
    return _iso_to_ms(text)


def iter_task_events(tasks_dir) -> Iterator[dict]:
    """流式扫 tasks_dir 下全部任务目录的 events.jsonl，逐行 yield 事件。

    每条 yield 的 dict 是原始事件（``{seq, ts, type, data}``）加来源字段
    ``task_id``（任务目录名）。容错：目录不存在/不可读返回空迭代；坏目录、
    缺文件、坏 JSON 行一律跳过，单任务损坏不影响整体。
    """
    root = Path(tasks_dir)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return  # 目录不存在/不可读 → 空迭代（generator 语义下 return 即 StopIteration）
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue  # 坏目录跳过
        task_id = entry.name
        path = entry / EVENTS_FILENAME
        try:
            f = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue  # 无文件/不可读 → 该任务无事件，跳过
        with f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # 坏 JSON 行跳过
                if not isinstance(event, dict):
                    continue  # 非对象行（数组/标量）跳过
                # 来源标记：顶层 task_id 统一以目录名为准（data 内若自带同名字段
                # 属于事件载荷，不动它）
                event["task_id"] = task_id
                yield event


def _row_ts_ms(row: dict) -> Optional[int]:
    """行时间戳（epoch 毫秒）；缺失/非法返回 None。"""
    ts = row.get("ts")
    if isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        return int(ts)
    if isinstance(ts, str):
        parsed = _iso_to_ms(ts)
        if parsed is not None:
            return parsed
        try:
            return int(ts)
        except ValueError:
            return None
    return None


def _row_subtask_id(row: dict) -> Optional[str]:
    """行的子任务 id：data.sub_id / data.subtask_id 任一命中。"""
    data = row.get("data")
    if not isinstance(data, dict):
        return None
    for key in ("sub_id", "subtask_id"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _event_content(row: dict, limit: int = MAX_EVENT_CONTENT_CHARS) -> str:
    """单条事件内容摘要（明细表「内容」列）：data 载荷 JSON 序列化。

    - 超长（> limit 字符）截断到 limit 并追加省略标记 ``…``；
    - 载荷内换行替换为空格（Markdown 表格单元格内换行会破坏表格结构）；
    - 竖线 ``|`` 转义为 ``\\|``（避免截断后恰好落在竖线上破坏表格）；
    - 空载荷/非 dict 载荷渲染 ``-``。
    """
    data = row.get("data")
    if not isinstance(data, dict) or not data:
        return "-"
    try:
        text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(data)
    if len(text) > limit:
        text = text[:limit] + "…"
    return text.replace("\n", " ").replace("|", "\\|")


def query_events(
    rows,
    event_type: Optional[str] = None,
    task_id: Union[str, List[str], None] = None,
    since: Union[str, int, float, None] = None,
    until: Union[str, int, float, None] = None,
    subtask_id: Optional[str] = None,
) -> list:
    """过滤纯函数：返回满足全部条件的行列表（不修改输入）。

    - event_type：精确匹配 ``row["type"]``；
    - task_id：精确匹配来源 ``row["task_id"]``；传 ``list[str]`` 时命中任一
      即入选（OR 语义）；
    - since / until：epoch 毫秒或 parse_time_spec 可解析的字符串（ISO/相对），
      非法字符串解析为 None 时**该侧不过滤**（与 review-ledger 的 fail-open 口径
      一致）；无时间戳的行在 since/until 过滤下保留（无法判定先后）；
    - subtask_id：匹配 ``data.sub_id`` 或 ``data.subtask_id``。
    """
    since_ms = parse_time_spec(since)
    until_ms = parse_time_spec(until)
    # task_id 规范化：None 保持不过滤；str 规范化为单元素列表；list[str] 直接用
    # （不修改入参本身，只读遍历）
    task_ids: Optional[tuple[str, ...]] = None
    if task_id is None:
        task_ids = None
    elif isinstance(task_id, str):
        task_ids = (task_id,)
    else:
        task_ids = tuple(task_id)
    out = []
    for row in rows:
        if event_type is not None and row.get("type") != event_type:
            continue
        if task_ids is not None and row.get("task_id") not in task_ids:
            continue
        if subtask_id is not None and _row_subtask_id(row) != subtask_id:
            continue
        if since_ms is not None or until_ms is not None:
            ts_ms = _row_ts_ms(row)
            if ts_ms is not None:  # 无时间戳的行保留
                if since_ms is not None and ts_ms < since_ms:
                    continue
                if until_ms is not None and ts_ms > until_ms:
                    continue
        out.append(row)
    return out


def count_by_event(rows) -> dict:
    """按事件 type 聚合计数：{type: count}，按计数降序、同数按 type 升序。"""
    counts: dict = {}
    for row in rows:
        etype = row.get("type")
        if not isinstance(etype, str) or not etype:
            continue
        counts[etype] = counts.get(etype, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def count_by_task(rows) -> dict:
    """按来源 task_id 聚合计数：{task_id: count}，按计数降序、同数按 task_id 升序。"""
    counts: dict = {}
    for row in rows:
        tid = row.get("task_id")
        if not isinstance(tid, str) or not tid:
            continue
        counts[tid] = counts.get(tid, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def render_md(rows, limit: Optional[int] = None) -> str:
    """Markdown 渲染：明细表 + 双聚合表（按事件 type / 按任务）。

    明细表最多渲染 limit 行（None 或 ≤0 表示全量）；聚合表始终基于**全量**
    rows 计算（与明细截断无关）。边界口径：

    - 0 行结果：输出明确的空态提示行「（无匹配事件）」，不渲染空表头；
    - 单条结果：明细表标题为「明细（1 行）」（单数无歧义，多行才用「N 行」）；
    - 超长事件内容：「内容」列截断到 ``MAX_EVENT_CONTENT_CHARS``（200）字符
      并追加省略标记 ``…``。
    """
    lines = ["# 跨任务事件查询", ""]
    if not rows:
        # 空态：明确提示行，而非空表头（表头无数据行时是噪音，且下游脚本
        # 解析空表会误判为「有表无数据」的异常态）
        lines.append("（无匹配事件）")
        return "\n".join(lines) + "\n"

    by_event = count_by_event(rows)
    by_task = count_by_task(rows)

    # 单条结果用「1 行」，与多行「N 行」区分，避免复数表头歧义
    lines.append("## 明细（%d 行）" % len(rows))
    if limit is not None and limit > 0 and len(rows) > limit:
        lines.append("")
        lines.append("（仅显示前 %d 行，共 %d 行）" % (limit, len(rows)))
    lines.append("")
    lines.append("| task_id | type | ts (ISO) | subtask_id | 内容 |")
    lines.append("|---|---|---|---|---|")
    shown = rows[:limit] if (limit is not None and limit > 0) else rows
    for row in shown:
        ts_ms = _row_ts_ms(row)
        if ts_ms is not None:
            ts_iso = datetime.fromtimestamp(ts_ms / 1000.0, tz=_utc()).strftime("%Y-%m-%d %H:%M:%S")
        else:
            ts_iso = "-"
        sub = _row_subtask_id(row) or "-"
        content = _event_content(row)
        etype = row.get("type", "-")
        # 事件名超长截断（002503）：超过 60 字符取前 60 字符加省略号「…」
        if isinstance(etype, str) and len(etype) > 60:
            etype = etype[:60] + "…"
        lines.append("| %s | %s | %s | %s | %s |" % (
            row.get("task_id", "-"), etype, ts_iso, sub, content))
    lines.append("")

    lines.append("## 按事件类型")
    lines.append("")
    lines.append("| type | count |")
    lines.append("|---|---|")
    if by_event:
        for etype, count in by_event.items():
            lines.append("| %s | %d |" % (etype, count))
    else:
        lines.append("| （无记录） | - |")  # 零事件占位行，保持表格结构合法
    lines.append("")

    lines.append("## 按任务")
    lines.append("")
    lines.append("| task_id | count |")
    lines.append("|---|---|")
    if by_task:
        for tid, count in by_task.items():
            lines.append("| %s | %d |" % (tid, count))
    else:
        lines.append("| （无记录） | - |")  # 零事件占位行，保持表格结构合法
    lines.append("")
    return "\n".join(lines)
