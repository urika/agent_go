"""审计导出（ENT-1 配套）：聚合导出四类问责记录到指定目录（只读）。

四类记录与来源（ADR-016 身份贯通的账本面）：
  - metering     ~/.agent_go/task-*/metering.jsonl（逐任务计量，ts 为本地 ISO 字符串）
  - decision_log ~/.agent_go/decision_log.jsonl（决策记录，ts 为 UTC ISO 字符串）
  - web_audit    ~/.agent_go/web_audit.jsonl（Web 写操作审计，存在才导出）
  - events       ~/.agent_go/task-*/events.jsonl 中的 registry / 审批类事件
                 （ADR-017 registry 字段事件 + confirm/approval/decision/review 类 type）

约定：
  - 只读：仅以读模式打开源文件，绝不修改/移动/删除；输出只落在 out_dir；
  - 时间窗过滤按记录 ts 字段容错解析（epoch 秒/毫秒、ISO 带或不带时区、datetime）；
    指定了时间窗但记录无有效 ts → 排除（不可证在窗内）；未指定窗 → 全量含无 ts 记录；
  - 跨任务记录补 task_id 注记（导出副本字段，不动源文件；记录自带 task_id 时不覆盖）；
  - json 输出 {"count", "records", ...} 包装；csv 用 stdlib csv（列=全记录键并集排序，
    嵌套 dict/list 序列化为 JSON 字符串）；
  - 返回导出清单 dict（files/counts/missing）。
"""
from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Union

from . import config as _config

__all__ = ["export_audit"]

# events.jsonl 中视为 registry/审批类的事件 type 关键词（子串匹配，覆盖未来新增词汇）
REGISTRY_APPROVAL_KEYWORDS = ("registry", "confirm", "approv", "decision", "review")

# metering/events 逐任务文件名（与 config.meter_event / events.emit_event 契约一致）
_METERING_FILENAME = "metering.jsonl"
_EVENTS_FILENAME = "events.jsonl"


def _parse_ts(value: Any) -> Optional[float]:
    """容错解析时间戳 → epoch 秒。支持 datetime / epoch 秒与毫秒（数值或字符串）/ ISO 字符串。

    ISO 带时区按其时区；不带时区（metering 本地 ISO）按本地时区解释；
    无法解析返回 None。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, bool):  # bool 是 int 子类，显式排除
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if float(value) > 1e12 else float(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            v = float(s)
            return v / 1000.0 if v > 1e12 else v
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.timestamp()  # naive → 本地时区；aware → 精确
    return None


def _in_window(rec: dict, since_ts: Optional[float], until_ts: Optional[float]) -> bool:
    """时间窗过滤（闭区间）。指定了窗但记录无有效 ts → False（审计口径：不可证在窗内）。"""
    if since_ts is None and until_ts is None:
        return True
    ts = _parse_ts(rec.get("ts"))
    if ts is None:
        return False
    if since_ts is not None and ts < since_ts:
        return False
    if until_ts is not None and ts > until_ts:
        return False
    return True


def _read_jsonl(path: Path) -> list[dict]:
    """容错读取 JSONL：坏行/非对象行跳过，文件不可读返回空。"""
    out: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _is_registry_or_approval_event(rec: dict) -> bool:
    """events.jsonl 记录是否属 registry/审批类：type 含审批关键词，或带 registry 字段
    （ADR-017：registry 挂在事件上，顶层或 data 内）。"""
    etype = str(rec.get("type") or "")
    if any(k in etype for k in REGISTRY_APPROVAL_KEYWORDS):
        return True
    if "registry" in rec:
        return True
    data = rec.get("data")
    return isinstance(data, dict) and "registry" in data


def _collect_task_scoped(
    base: Path, filename: str, since_ts: Optional[float], until_ts: Optional[float],
    predicate=None,
) -> tuple[list[dict], bool]:
    """聚合 task-*/<filename> 记录（补 task_id 注记）；返回 (记录, 是否找到源文件)。"""
    records: list[dict] = []
    found = False
    for path in sorted(base.glob(f"task-*/{filename}")):
        found = True
        task_id = path.parent.name
        for rec in _read_jsonl(path):
            if predicate is not None and not predicate(rec):
                continue
            if not _in_window(rec, since_ts, until_ts):
                continue
            item = dict(rec)
            item.setdefault("task_id", task_id)
            records.append(item)
    return records, found


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _write_json(path: Path, records: list[dict], meta: dict) -> None:
    payload = dict(meta)
    payload["count"] = len(records)
    payload["records"] = records
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                    encoding="utf-8")


def _write_csv(path: Path, records: list[dict]) -> None:
    fieldnames = sorted({k for r in records for k in r})
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(fieldnames)
        for r in records:
            writer.writerow([_cell(r.get(k)) for k in fieldnames])


def export_audit(
    out_dir: Union[str, Path],
    since: Any = None,
    until: Any = None,
    fmt: str = "json",
    *,
    base_dir: Union[str, Path, None] = None,
) -> dict:
    """聚合导出四类审计记录，返回导出清单。

    Args:
        out_dir: 输出目录（自动创建；每类一个 <类名>.<fmt> 文件）
        since/until: 时间窗（闭区间；ISO 字符串 / epoch 秒 / datetime 均可）
        fmt: "json" | "csv"
        base_dir: 数据根目录（默认 ~/.agent_go，调用时解析以便测试注入）
    """
    if fmt not in ("json", "csv"):
        raise ValueError(f"fmt 须为 json/csv，收到 {fmt!r}")
    base = Path(base_dir) if base_dir is not None else Path(_config.AGENT_GO_DIR)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    since_ts, until_ts = _parse_ts(since), _parse_ts(until)

    metering, metering_found = _collect_task_scoped(base, _METERING_FILENAME, since_ts, until_ts)
    events, events_found = _collect_task_scoped(
        base, _EVENTS_FILENAME, since_ts, until_ts, predicate=_is_registry_or_approval_event)

    decision_path = base / "decision_log.jsonl"
    decision_found = decision_path.exists()
    decisions = ([r for r in _read_jsonl(decision_path)
                  if _in_window(r, since_ts, until_ts)] if decision_found else [])

    audit_path = base / "web_audit.jsonl"
    audit_found = audit_path.exists()
    audits = ([r for r in _read_jsonl(audit_path)
               if _in_window(r, since_ts, until_ts)] if audit_found else [])

    categories: dict[str, tuple[list[dict], bool]] = {
        "metering": (metering, metering_found),
        "decision_log": (decisions, decision_found),
        "web_audit": (audits, audit_found),
        "events": (events, events_found),
    }
    meta = {"since": str(since) if since is not None else None,
            "until": str(until) if until is not None else None}
    manifest: dict[str, Any] = {"out_dir": str(out), "fmt": fmt,
                                "since": meta["since"], "until": meta["until"],
                                "files": {}, "counts": {}, "missing": []}
    for name, (records, found) in categories.items():
        path = out / f"{name}.{fmt}"
        if fmt == "json":
            _write_json(path, records, meta)
        else:
            _write_csv(path, records)
        manifest["files"][name] = str(path)
        manifest["counts"][name] = len(records)
        if not found:
            manifest["missing"].append(name)
    return manifest
