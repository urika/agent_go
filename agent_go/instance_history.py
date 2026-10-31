"""实例历史卡（FR-A11 / 跨仓契约 I-4，instance_event/v1）。

swe-eval 批收官把逐实例评测事件追加到 `results/instance-archive/{instance_short}.jsonl`
（D9 hub 文件路径约定：文件路径即接口，agent_go 按路径直读，零新依赖）。本模块在
任务执行时读同实例档案，渲染「历史卡」由 executor 注入 TASK.md——让 worker 看到
该实例跨批评测的判定 / f2p 计数 / 回归计数（L0 级结果，无解法内容），避免盲目
重复已失败路径。

消费边界（fail-open）：未启用 / 未配置 / 档案缺失 / 坏行 → 无历史卡，绝不阻断任务。
字段容忍：instance_event/v1 演进中实测已含契约未登记的 salvage_flag；读取侧只取
已知字段、容忍未知字段增删（I-4 变更约束：schema 字段增删须知悉本消费方，ADR-022）。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

_DEFAULTS: dict[str, Any] = {
    # 总开关：spec 声明 instance_id 时 cli 自动置 True（仿 L5 acceptance_tests 惯例）
    "enabled": False,
    # swe-eval 仓 results/instance-archive 的绝对路径（D9 hub 文件路径约定）
    "archive_dir": "",
    # 历史卡最多渲染事件数（最新在前，体量控制）
    "max_events": 20,
}

_MODULE_LOGGER = logging.getLogger(__name__)

# instance_short 文件名安全字符（字母数字._-；防路径注入/越界）
_SHORT_SAFE = re.compile(r"^[\w.\-]+$")


def cfg(config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """合并用户 config 的 instance_history 段与缺省（惯例同 spec_test.cfg）。"""
    merged = dict(_DEFAULTS)
    section = (config or {}).get("instance_history")
    if isinstance(section, dict):
        merged.update(section)
    return merged


def derive_instance_short(instance_id: str) -> str:
    """镜像 swe-eval instance_archive.py 的 instance_short 派生规则（I-4 路径约定）。

    含 "ansible-" → 取首个分隔后一段的前 8 字符（实例 commit SHA 前 8 位）；
    否则取 instance_id 前 20 字符。双侧同步约束见 ADR-022。
    """
    iid = instance_id or ""
    if "ansible-" in iid:
        return iid.split("ansible-", 1)[1][:8]
    return iid[:20]


def load_instance_events(
    archive_dir: Any,
    instance_short: str,
    logger: Optional[logging.Logger] = None,
) -> list[dict[str, Any]]:
    """读 {archive_dir}/{instance_short}.jsonl（append-only 事件流）。

    fail-open：目录 / 文件缺失返回 []；坏 JSON 行跳过（problems.load 同款纪律）。
    """
    log = logger or _MODULE_LOGGER
    short = (instance_short or "").strip()
    if not short:
        return []
    if not _SHORT_SAFE.match(short):
        log.warning("[instance_history] 非法 instance_short（忽略）: %r", short)
        return []
    path = Path(archive_dir).expanduser() / f"{short}.jsonl"
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue  # 坏行跳过，不中断
                if isinstance(ev, dict):
                    events.append(ev)
    except OSError as exc:
        log.warning("[instance_history] 读档案失败（忽略）: %s", exc)
        return []
    return events


def _fmt_cell(value: Any) -> str:
    """表格单元格：None / 空 → 占位符。"""
    if value is None or value == "":
        return "-"
    return str(value)


def _best_f2p(events: list[dict[str, Any]]) -> Optional[str]:
    """最佳 f2p 通过（pass 优先，其次通过率）。无任何带读数事件 → None。"""
    best: Optional[tuple[int, float, dict[str, Any]]] = None
    for ev in events:
        try:
            p, t = ev.get("f2p_pass"), ev.get("f2p_total")
            if p is None or t is None or int(t) <= 0:
                continue
            p, t = int(p), int(t)
        except (TypeError, ValueError):
            continue
        ratio = p / t
        if best is None or (p, ratio) > (best[0], best[1]):
            best = (p, ratio, ev)
    if best is None:
        return None
    p, _, ev = best
    return f"{p}/{ev.get('f2p_total')}（{ev.get('batch') or '-'}，{ev.get('arm') or '-'}）"


def render_history_card(
    events: list[dict[str, Any]],
    *,
    instance_id: str = "",
    max_events: int = 20,
) -> str:
    """渲染历史卡 Markdown（纯函数，不 IO）。事件最新在前；汇总统计基于全部事件。"""
    ordered = list(reversed(events))  # append-only 文件序≈时间序 → 最新在前
    shown = ordered[:max(1, max_events)]

    verdicts = [str(ev.get("verdict") or "unknown") for ev in events]
    tally: dict[str, int] = {}
    for v in verdicts:
        tally[v] = tally.get(v, 0) + 1
    summary = " / ".join(f"{k}={tally[k]}" for k in sorted(tally))
    best_f2p = _best_f2p(events)

    lines = [
        "## 实例历史卡（同实例跨批评测档案，仅供参考）",
        "",
        f"- 实例：`{instance_id or '-'}`（事件 {len(events)} 条"
        + (f"，仅展示最新 {len(shown)} 条" if len(shown) < len(events) else "") + "）",
        f"- 汇总：{summary}"
        + (f"；历史最佳 f2p 通过 {best_f2p}" if best_f2p else ""),
        "- 口径：swe-eval instance_event/v1（L0 判定与计数，无解法内容）。历史失败",
        "  方向仅作参考——先核实再行动，勿盲目重复已失败路径。",
        "",
        "| 时间 | 批次 | 臂 | 判定 | f2p 通过 | p2p 回归 |",
        "|---|---|---|---|---|---|",
    ]
    for ev in shown:
        ts = str(ev.get("ts") or "")[:19]  # 截掉微秒
        verdict = _fmt_cell(ev.get("verdict")) or "unknown"
        if ev.get("salvage_flag"):
            verdict += "（salvage）"
        f2p = "-"
        if ev.get("f2p_pass") is not None or ev.get("f2p_total") is not None:
            f2p = f"{_fmt_cell(ev.get('f2p_pass'))}/{_fmt_cell(ev.get('f2p_total'))}"
        lines.append(
            f"| {ts or '-'} | {_fmt_cell(ev.get('batch'))} | {_fmt_cell(ev.get('arm'))} "
            f"| {verdict} | {f2p} | {_fmt_cell(ev.get('p2p_regression_count'))} |"
        )
    lines.append("")
    return "\n".join(lines)


def resolve_instance_id(config: Optional[dict[str, Any]], task_dir: Any = None) -> str:
    """实例 ID 解析：runtime config `_instance_id` 优先，task_dir/meta.json 兜底（resume 生效）。"""
    iid = str((config or {}).get("_instance_id") or "").strip()
    if iid:
        return iid
    if task_dir is not None:
        meta_path = Path(task_dir) / "meta.json"
        try:
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
                # 非 dict（合法 JSON 的 list/str/数字）不具 .get——按缺实例 ID 处理
                if isinstance(meta, dict):
                    iid = str(meta.get("instance_id") or "").strip()
        except (OSError, json.JSONDecodeError, ValueError):
            iid = ""
    return iid


def build_history_card(
    config: Optional[dict[str, Any]],
    logger: Optional[logging.Logger] = None,
    *,
    task_dir: Any = None,
    instance_id: str = "",
) -> Optional[str]:
    """编排入口（executor 调用）：enabled + archive_dir + 实例绑定 + 非空事件 → 卡文本。

    任何缺位 / 异常 → None（fail-open，调用方按无卡处理，绝不阻断任务）。
    """
    try:
        c = cfg(config)
        if not c["enabled"] or not str(c["archive_dir"]).strip():
            return None
        iid = str(instance_id or "").strip() or resolve_instance_id(config, task_dir)
        if not iid:
            return None
        events = load_instance_events(c["archive_dir"], derive_instance_short(iid), logger=logger)
        if not events:
            return None
        try:
            max_events = max(1, int(c["max_events"]))
        except (TypeError, ValueError):
            max_events = int(_DEFAULTS["max_events"])
        return render_history_card(events, instance_id=iid, max_events=max_events)
    except Exception as exc:  # noqa: BLE001 — 历史卡绝不阻断任务
        (logger or _MODULE_LOGGER).warning("[instance_history] 历史卡构建失败（忽略）: %s", exc)
        return None
