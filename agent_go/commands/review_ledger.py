"""review-ledger 子命令：人审决策台账统计（注册器模式 ADR-021）。

只读扫描 AGENT_GO_DIR 下各任务目录的 review 决策事件（events.jsonl /
review.json 兜底），调用 review_ledger.aggregate 纯函数聚合后输出。
本模块仅做参数解析与输出格式化，不复制聚合逻辑。

选项：
  --since YYYY-MM-DD  过滤时间戳早于该日期（UTC 零点）的事件；
                      无时间戳的事件保留（无法判定先后）。
  --format json|md    输出格式（默认 md）。
  --all               pending_tasks 恢复全量口径（默认仅统计 meta.json
                      created 距今 ≤30 天的任务；无 created 的旧任务不计入）。

决策间隔口径：仅对能与最近前置待审事件（delivery 就绪 / 门挂起 gate_raised）
配对的决策计算 avg_decision_minutes；无配对的决策跳过、不进入分母，
计入 skipped_unpaired 字段。

退出码：正常 EX_OK=0；--since 日期非法 EX_ERROR=1（友好报错）。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..exit_codes import EX_ERROR, EX_OK

# pending_tasks 默认口径：仅统计 created 距今 ≤30 天的任务目录
PENDING_RECENT_DAYS = 30


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "review-ledger", help="人审决策台账：approve/reject/changes-requested 统计")
    parser.add_argument("--since", default=None,
                        help="仅统计该日期（YYYY-MM-DD，UTC 零点）及之后的决策事件")
    parser.add_argument("--format", dest="fmt", choices=["json", "md"], default="md",
                        help="输出格式：json=机读；md=人类可读（默认）")
    parser.add_argument("--all", dest="all_tasks", action="store_true",
                        help="pending_tasks 用全量口径（默认仅统计最近 %d 天创建的任务）" % PENDING_RECENT_DAYS)
    dispatch_map["review-ledger"] = cmd_review_ledger


def _parse_since(value):
    """YYYY-MM-DD → epoch 毫秒（UTC 零点）；非法返回 None。"""
    try:
        dt = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return int(dt.timestamp() * 1000)


def _recent_pending_tasks(tasks_dir, decided_tasks, days: int = PENDING_RECENT_DAYS) -> int:
    """窄口径 pending_tasks：遍历任务目录，仅统计 meta.json created 距今 ≤days 天、
    有 delivery 分支且无 review 决策的任务。created 缺失/格式异常/meta 不可解析
    的旧任务一律不计入；目录/文件异常安全兜底，不抛异常。
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    count = 0
    root = Path(tasks_dir)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
            meta = json.loads(entry.joinpath("meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # 坏目录/坏 meta 跳过
        if not isinstance(meta, dict):
            continue
        if entry.name in decided_tasks:
            continue
        if not str(meta.get("delivery_branch") or "").strip():
            continue
        created = meta.get("created")
        if not isinstance(created, str) or not created:
            continue  # 无 created 的旧任务不计入
        try:
            dt = datetime.fromisoformat(created)
        except ValueError:
            continue  # created 格式异常不计入
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt >= cutoff:
            count += 1
    return count


def _scan_gate_events(tasks_dir) -> dict:
    """扫描任务目录 events.jsonl，收集门挂起（gate_raised, gate_kind=review）
    事件时间戳，返回 {task_id: [ts_ms]}。只读容错：坏目录/坏行跳过，不抛异常。"""
    gates: dict = {}
    root = Path(tasks_dir)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return gates
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
            with entry.joinpath("events.jsonl").open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if str(event.get("type") or "") != "gate_raised":
                        continue
                    data = event.get("data")
                    data = data if isinstance(data, dict) else {}
                    if str(data.get("gate_kind") or "") != "review":
                        continue
                    ts_ms = event.get("ts")
                    if isinstance(ts_ms, int) and ts_ms > 0:
                        gates.setdefault(entry.name, []).append(ts_ms)
        except OSError:
            continue  # 坏目录跳过
    return gates


def _paired_decision_stats(events, delivery_info, gate_events=None):
    """决策间隔配对口径（修正无配对决策被计入导致首跑恒为 0 的问题）：

    仅对能与最近前置待审事件配对的决策计算分钟间隔：
      - 前置候选：同任务 delivery 就绪时间（delivery_info ts_ms）与
        门挂起时间（events.jsonl gate_raised, gate_kind=review）；
      - 取不晚于决策时间的最近候选；无候选的决策跳过，不进入分母；
      - 返回 (avg_decision_minutes, skipped_unpaired)。
    """
    if not isinstance(events, list):
        return 0, 0
    gaps: list = []
    skipped = 0
    gates = gate_events if isinstance(gate_events, dict) else {}
    delivery = delivery_info if isinstance(delivery_info, dict) else {}
    for event in events:
        if not isinstance(event, dict):
            continue
        ts_ms = event.get("ts_ms")
        if not isinstance(ts_ms, int):
            skipped += 1  # 无决策时间，无法配对
            continue
        candidates: list = []
        task_id = event.get("task_id")
        if isinstance(task_id, str) and task_id:
            d = delivery.get(task_id)
            if isinstance(d, dict) and isinstance(d.get("ts_ms"), int) and d["ts_ms"] <= ts_ms:
                candidates.append(d["ts_ms"])
            for gate_ts in gates.get(task_id) or []:
                if isinstance(gate_ts, int) and gate_ts <= ts_ms:
                    candidates.append(gate_ts)
        if not candidates:
            skipped += 1  # 无前置待审事件可配对，跳过不计数
            continue
        gaps.append((ts_ms - max(candidates)) / 60000.0)
    avg = round(sum(gaps) / len(gaps), 1) if gaps else 0
    return avg, skipped


def cmd_review_ledger(args) -> None:
    from ..config import AGENT_GO_DIR
    from ..console import _LazyConsole
    from ..review_ledger import aggregate, scan_review_events, _scan_delivery_info

    console = _LazyConsole()

    since_ms = None
    since_raw = getattr(args, "since", None)
    if since_raw:
        since_ms = _parse_since(since_raw)
        if since_ms is None:
            console.error("--since 需要 YYYY-MM-DD 格式（如 2026-12-01），收到: %s" % since_raw)
            sys.exit(EX_ERROR)

    events = scan_review_events(AGENT_GO_DIR)
    if since_ms is not None:
        # 早于 since 的丢弃；无时间戳的事件保留（无法判定先后）
        events = [e for e in events if not isinstance(e.get("ts_ms"), int) or e["ts_ms"] >= since_ms]

    delivery_info = _scan_delivery_info(AGENT_GO_DIR)
    stats = aggregate(events, delivery_info)
    # 决策间隔配对口径：仅配对最近前置待审事件（delivery 就绪/门挂起），
    # 无配对的决策跳过并计入 skipped_unpaired
    avg_minutes, skipped_unpaired = _paired_decision_stats(
        events, delivery_info, _scan_gate_events(AGENT_GO_DIR))
    stats = dict(stats, avg_decision_minutes=avg_minutes, skipped_unpaired=skipped_unpaired)
    if not getattr(args, "all_tasks", False):
        # 窄口径：pending_tasks 仅统计最近 30 天创建的任务（--all 恢复全量）
        decided_tasks = set()
        for event in events:
            if isinstance(event, dict):
                task_id = event.get("task_id")
                if isinstance(task_id, str) and task_id:
                    decided_tasks.add(task_id)
        stats = dict(stats, pending_tasks=_recent_pending_tasks(AGENT_GO_DIR, decided_tasks))
    if since_raw:
        stats = dict(stats, since=since_raw)

    if getattr(args, "fmt", "md") == "json":
        console.data(stats)
        sys.exit(EX_OK)

    # md：人类可读汇总
    by_decision = stats.get("by_decision") or {}
    by_reviewer = stats.get("by_reviewer") or {}
    console.print("## review 决策台账")
    if since_raw:
        console.print("- 统计范围：%s 及之后" % since_raw)
    console.print("- 决策事件总数：%d" % stats.get("total", 0))
    console.print("- 待审任务（有 delivery 分支但无决策）：%d" % stats.get("pending_tasks", 0))
    console.print("- 平均决策间隔（分钟）：%s" % stats.get("avg_decision_minutes", 0))
    console.print("- 间隔配对跳过（无前置待审事件）：%d" % stats.get("skipped_unpaired", 0))
    if by_decision:
        console.print("- 按决策：")
        for key in sorted(by_decision):
            console.print("  - %s: %d" % (key, by_decision[key]))
    if by_reviewer:
        console.print("- 按决策人：")
        for key in sorted(by_reviewer):
            console.print("  - %s: %d" % (key, by_reviewer[key]))
    if not events:
        console.print("（无决策事件）")
    sys.exit(EX_OK)
