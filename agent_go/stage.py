"""Ticket 阶段派生 + 结构化 attention（P2，ADR-023）。

对应 dsh-superagent 的 Ticket stage 表：阶段是**从已存事实派生**的，不额外写状态字段，
因此不会与 meta.json / results / verify_state 已有真源产生第二份事实。

派生顺序（首匹配行胜出）：
  1. ended      ACCEPTED_DELIVERY / CANCELLED（终态，无需人）
  2. person/delivery    meta.delivery_failed=true（外部投递失败）
  3. person/answer      meta.attention 有未清除的提问
  4. person/review      DELIVERY_READY（工作已完成，等人评审/合并）
  5. person/blocked     BLOCKED
  6. person/failed      VERIFICATION_FAILED / DELIVERY_FAILED（可 retry，等人或重跑）
  7. idle               PAUSED（等人恢复）
  8. working            EXECUTING / 未知状态

attention 契约（meta.json 可选键，只增不改）：
  {"question": str, "source": str, "trigger": str, "raised_at": iso, "cleared_at": iso|null,
   "cleared_reason": str}
  有 question 且 cleared_at 为空 ⇒ 阶段落 person/answer。clear 只打时间戳不删记录（审计）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

ENDED_STATUSES = frozenset({"ACCEPTED_DELIVERY", "CANCELLED"})
PERSON_STATUSES = {
    "DELIVERY_READY": "review",
    "BLOCKED": "blocked",
    "VERIFICATION_FAILED": "failed",
    "DELIVERY_FAILED": "failed",
}
STAGE_LABELS = (
    "person/delivery", "person/answer", "person/review", "person/blocked",
    "person/failed", "working/queued", "idle", "working", "ended",
)


def _now_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


def _status(meta: Dict[str, Any]) -> str:
    """规范化状态；延迟导入 status 避免模块级循环。"""
    try:
        from .status import normalize_task_status
        return normalize_task_status(meta.get("status"), meta)
    except Exception:  # pragma: no cover — 归一化失败按执行中处理（fail-open）
        return "EXECUTING"


# ── attention ────────────────────────────────────────────────


def current_attention(meta: Dict[str, Any]) -> Optional[dict]:
    """返回未清除的 attention；无/已清除/结构非法 → None。"""
    record = meta.get("attention")
    if not isinstance(record, dict):
        return None
    if record.get("cleared_at"):
        return None
    return record if str(record.get("question") or "").strip() else None


def raise_attention(meta: Dict[str, Any], question: str, *, source: str = "",
                    trigger: str = "", now: Optional[datetime] = None) -> dict:
    """登记一个等待人工回答的问题（一个 Ticket 同时只有一个）。

    重复 raise 覆盖问题与来源，但保留首次 raised_at（问题本身改变则重置）。
    """
    text = str(question or "").strip()
    if not text:
        raise ValueError("attention.question 不能为空")
    raw = meta.get("attention")
    previous: Dict[str, Any] = raw if isinstance(raw, dict) else {}
    same = (not previous.get("cleared_at")) and previous.get("question") == text
    record = {
        "question": text,
        "source": str(source or previous.get("source") or ""),
        "trigger": str(trigger or previous.get("trigger") or ""),
        "raised_at": previous.get("raised_at") if same and previous.get("raised_at") else _now_iso(now),
        "cleared_at": None,
    }
    meta["attention"] = record
    return record


def clear_attention(meta: Dict[str, Any], *, reason: str = "",
                    now: Optional[datetime] = None) -> bool:
    """清除 attention（打 cleared_at + 原因，不删记录）；无活动 attention → False。"""
    record = current_attention(meta)
    if record is None:
        return False
    record["cleared_at"] = _now_iso(now)
    record["cleared_reason"] = str(reason or "")
    return True


# ── 阶段派生 ─────────────────────────────────────────────────


def compute_stage(meta: Dict[str, Any]) -> Dict[str, Any]:
    """按首匹配表返回 {"stage", "action", "label", ...}。"""
    status = _status(meta)
    if status in ENDED_STATUSES:
        return {"stage": "ended", "action": None,
                "label": "ended", "outcome": status}
    if meta.get("delivery_failed") is True:
        return {"stage": "person", "action": "delivery", "label": "person/delivery"}
    if current_attention(meta) is not None:
        return {"stage": "person", "action": "answer", "label": "person/answer"}
    if status in PERSON_STATUSES:
        action = PERSON_STATUSES[status]
        return {"stage": "person", "action": action, "label": f"person/{action}"}
    if status == "PAUSED":
        return {"stage": "idle", "action": None, "label": "idle"}
    if status == "EXECUTING":
        return {"stage": "working", "action": None, "label": "working"}
    # 未知/legacy 状态：按执行中处理（fail-open，不制造"等人"假象）
    return {"stage": "working", "action": None, "label": "working"}


def stage_label(meta: Dict[str, Any]) -> str:
    """阶段标签（`person/review` 这类稳定字符串），供 CLI/web 展示与筛选。"""
    return str(compute_stage(meta)["label"])
