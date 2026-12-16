"""review 决策台账：流式扫描任务目录 events.jsonl，提取 review 决策事件。

背景：人审结论（approve / reject / changes-requested）由 ``cli._show_task_review``
落盘 review.json，并经 ``orca_bridge.on_review_decision`` 在 events.jsonl 留下
``gate_cleared``（gate_kind=review, decision=...）痕迹（ADR-027 D2/D8）。本模块
只读扫描，不写任何文件，供台账/统计类消费端使用。

契约：
- ``scan_review_events(tasks_dir)`` 返回事件 dict 列表，按（任务目录名, ts）排序；
- 每个事件：``task_id`` / ``decision``（规范化 approve|reject|changes-requested）/
  ``raw_decision`` / ``decider``（决策人，可能为 None）/ ``ts_ms`` / ``ts``（ISO）/
  ``source``（events.jsonl 或 review.json）；
- 容错：坏 JSON 行跳过、无 events.jsonl 的任务目录跳过、坏目录跳过，绝不抛异常；
- 流式：逐行读取，不整文件载入内存；
- ``aggregate(events, delivery_info=None)`` 纯函数聚合：total / by_decision /
  by_reviewer / pending_tasks / avg_decision_minutes（无数据时返回 0，口径见 docstring）；
- Python 3.9 兼容，仅标准库。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger("agent_go")

EVENTS_FILENAME = "events.jsonl"

# 决策词规范化：events.jsonl 用过去分词（approved），CLI 参数用动词（approve）。
_DECISION_ALIASES = {
    "approve": "approve", "approved": "approve", "accept": "approve",
    "reject": "reject", "rejected": "reject", "deny": "reject", "denied": "reject",
    "changes-requested": "changes-requested", "changes_requested": "changes-requested",
    "request-changes": "changes-requested", "request_changes": "changes-requested",
}
VALID_DECISIONS = ("approve", "reject", "changes-requested")

# 决策人字段的可能键名（不同写入点口径不一，逐一尝试）。
_DECIDER_KEYS = ("decider", "decided_by", "reviewer", "actor", "user", "by", "operator")


def _normalize_decision(value) -> Optional[str]:
    """把各种写法的决策词规范化为 approve|reject|changes-requested；不认识返回 None。"""
    if not isinstance(value, str):
        return None
    return _DECISION_ALIASES.get(value.strip().lower())


def _iso_from_ms(ts_ms) -> Optional[str]:
    """epoch 毫秒 → ISO 8601 UTC；非法值返回 None。"""
    try:
        ms = int(ts_ms)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(timespec="milliseconds")
    except (OverflowError, OSError, ValueError):
        return None


def _decider_of(data: dict) -> Optional[str]:
    for key in _DECIDER_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _event_to_record(task_id: str, event: dict) -> Optional[dict]:
    """单条 events.jsonl 记录 → review 决策记录；非决策事件返回 None。

    识别两类形态（容错，宁缺勿滥）：
    1. ``gate_cleared`` 且 ``data.gate_kind == "review"`` 且带 ``decision``（现行主路径）；
    2. 任意 type 含 "review" 的事件且 ``decision`` 可规范化（兼容未来词汇）。
    """
    if not isinstance(event, dict):
        return None
    etype = str(event.get("type") or "")
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    raw = data.get("decision", event.get("decision"))
    decision = _normalize_decision(raw)
    if decision is None:
        return None
    if etype != "gate_cleared" and "review" not in etype.lower():
        return None
    if etype == "gate_cleared" and str(data.get("gate_kind") or "") != "review":
        return None
    ts_ms = event.get("ts")
    return {
        "task_id": task_id,
        "decision": decision,
        "raw_decision": str(raw),
        "decider": _decider_of(data),
        "ts_ms": ts_ms if isinstance(ts_ms, int) else None,
        "ts": _iso_from_ms(ts_ms),
        "source": EVENTS_FILENAME,
    }


def _scan_events_file(task_dir: Path, task_id: str) -> list:
    """流式读取单个 events.jsonl；坏行/坏文件跳过，不抛异常。"""
    out: list = []
    try:
        with task_dir.joinpath(EVENTS_FILENAME).open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue  # 坏 JSON 行跳过
                record = _event_to_record(task_id, event)
                if record is not None:
                    out.append(record)
    except OSError:
        pass  # 无文件/不可读 → 该任务无决策，跳过
    return out


def _scan_review_json(task_dir: Path, task_id: str) -> Optional[dict]:
    """兜底：review.json 是人审结论的落盘真源（orca 关闭时 events.jsonl 无痕迹）。"""
    try:
        conclusion = json.loads(task_dir.joinpath("review.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(conclusion, dict):
        return None
    decision = _normalize_decision(conclusion.get("decision"))
    if decision is None:
        return None
    reviewed_at = conclusion.get("reviewed_at")
    ts_ms = None
    ts_iso = None
    if isinstance(reviewed_at, str) and reviewed_at:
        ts_iso = reviewed_at
        try:
            ts_ms = int(datetime.fromisoformat(reviewed_at).timestamp() * 1000)
        except ValueError:
            ts_ms = None
    return {
        "task_id": task_id,
        "decision": decision,
        "raw_decision": str(conclusion.get("decision")),
        "decider": _decider_of(conclusion),
        "ts_ms": ts_ms,
        "ts": ts_iso,
        "source": "review.json",
    }


def scan_review_events(tasks_dir) -> list:
    """流式遍历 tasks_dir 下所有任务目录，提取 review 决策事件。

    每个任务目录优先读 events.jsonl（逐行流式）；若该文件无任何决策痕迹，
    再兜底读 review.json（人审结论落盘真源）。返回记录列表，按
    (task_id, ts_ms or 0) 升序。任何目录/文件异常都只跳过，不中断。
    """
    results: list = []
    root = Path(tasks_dir)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return results  # 目录不存在/不可读 → 空列表
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue  # 坏目录跳过
        task_id = entry.name
        records = _scan_events_file(entry, task_id)
        if not records:
            fallback = _scan_review_json(entry, task_id)
            if fallback is not None:
                records.append(fallback)
        results.extend(records)
    results.sort(key=lambda r: (r.get("task_id") or "", r.get("ts_ms") or 0))
    return results


def _scan_delivery_info(tasks_dir) -> dict:
    """轻量扫描任务目录 meta.json，提取 delivery 分支与交付时间戳（供 aggregate 用）。

    返回 {task_id: {"branch": str, "ts_ms": int|None}}；目录/文件异常一律跳过。
    只读不写，纯扫描。
    """
    info: dict = {}
    root = Path(tasks_dir)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return info
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
            meta = json.loads(entry.joinpath("meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # 坏目录/坏 meta 跳过
        if not isinstance(meta, dict):
            continue
        branch = str(meta.get("delivery_branch") or "").strip()
        ts_ms = None
        for key in ("delivery_ts_ms", "delivered_at_ms", "delivery_ts"):
            value = meta.get(key)
            if isinstance(value, int) and value > 0:
                ts_ms = value
                break
        if ts_ms is None:
            delivered_at = meta.get("delivered_at")
            if isinstance(delivered_at, str) and delivered_at:
                try:
                    ts_ms = int(datetime.fromisoformat(delivered_at).timestamp() * 1000)
                except ValueError:
                    ts_ms = None
        info[entry.name] = {"branch": branch, "ts_ms": ts_ms}
    return info


def aggregate(events: list, delivery_info: Optional[dict] = None) -> dict:
    """对 scan_review_events 产出的事件列表做纯函数聚合统计（无 I/O 副作用）。

    参数：
      - events: 事件 dict 列表（含 task_id/decision/decider/ts_ms 等字段）；
      - delivery_info: 可选，_scan_delivery_info 产出的 {task_id: {branch, ts_ms}}；
        缺省时 pending_tasks=0、avg_decision_minutes 仅按决策事件自身时间无法计算→0。

    输出 dict：
      - total: 事件总数；
      - by_decision: 按 approve/reject/changes-requested 计数；
      - by_reviewer: 按决策人计数（decider 缺失归入 "unknown"）；
      - pending_tasks: 有 delivery 分支但无任何 review 决策的任务数；
      - avg_decision_minutes: 决策时间与任务 delivery 时间平均间隔（分钟）；
        无可用配对数据时返回 0（文档化口径：缺 delivery 时间戳或无决策事件均为 0）。

    容错：坏事件/坏字段跳过，不抛异常；不修改输入。
    """
    total = 0
    by_decision: dict = {}
    by_reviewer: dict = {}
    decided_tasks: set = set()
    gaps: list = []
    if isinstance(events, list):
        for event in events:
            if not isinstance(event, dict):
                continue
            total += 1
            decision = event.get("decision")
            if isinstance(decision, str) and decision:
                by_decision[decision] = by_decision.get(decision, 0) + 1
            decider = event.get("decider")
            key = decider.strip() if isinstance(decider, str) and decider.strip() else "unknown"
            by_reviewer[key] = by_reviewer.get(key, 0) + 1
            task_id = event.get("task_id")
            if isinstance(task_id, str) and task_id:
                decided_tasks.add(task_id)
            # 决策时间 - delivery 时间 → 间隔分钟（仅当两者都有）
            ts_ms = event.get("ts_ms")
            if isinstance(task_id, str) and isinstance(ts_ms, int) and delivery_info:
                d = delivery_info.get(task_id)
                if isinstance(d, dict) and isinstance(d.get("ts_ms"), int):
                    gaps.append((ts_ms - d["ts_ms"]) / 60000.0)

    pending_tasks = 0
    if isinstance(delivery_info, dict):
        for task_id, d in delivery_info.items():
            if isinstance(d, dict) and d.get("branch") and task_id not in decided_tasks:
                pending_tasks += 1

    avg_decision_minutes = round(sum(gaps) / len(gaps), 1) if gaps else 0
    return {
        "total": total,
        "by_decision": by_decision,
        "by_reviewer": by_reviewer,
        "pending_tasks": pending_tasks,
        "avg_decision_minutes": avg_decision_minutes,
    }
