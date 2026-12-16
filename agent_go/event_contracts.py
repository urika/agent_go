"""事件词汇契约导出（export_event_vocabulary）。

背景：``agent_go/events.py`` 的 TaskEvent 词汇**没有运行时常量**（无枚举/常量字典），
词汇真源是 events.py 模块 docstring 中的词汇表（type → data 关键字段 → 发射点）。
本模块的 description 策略：以该 docstring 表格为唯一事实来源，把每个事件类型转写为
``{name, description}``，description 保留表格中的语义（data 关键字段 + 发射点）；
若未来 events.py 引入常量字典，应改为 import 复用并删除本文件的镜像表。

输出结构::

    {"version": "1.0", "events": [{"name": ..., "description": ...}, ...]}

version 语义：词汇契约版本（新增事件类型 → 次版本；破坏性变更 → 主版本）。

重新导出命令示例（交付物④兜底）::

    python -m agent_go.event_contracts > eval_suite/contracts/event_vocabulary.json
"""

from __future__ import annotations

import json
from pathlib import Path

# 词汇契约版本（语义化：新增事件类型递增次版本）。
CONTRACT_VERSION = "1.0"

# 镜像自 events.py 模块 docstring 词汇表（ADR-010 最小集 + task_end + ADR-017/027 扩展）。
# 每项: (name, description)；description 来源 = events.py docstring 表格行。
_EVENT_VOCABULARY: list = [
    ("plan", "任务计划生成（发射点 cli.cmd_run；data: steps, source(api/local/rule), iteration）"),
    ("decompose", "计划分解为子任务（发射点 cli.cmd_run；data: subtasks, waves）"),
    ("subtask_start", "子任务开始执行（发射点 executor.run_subtask；data: sub_id, title, difficulty, backend, model）"),
    ("agent_spawn", "spawn 前同步登记责任四元组（发射点 executor.run_subtask，ADR-017/ENT-2；data: sub_id, registry{initiator/domain/permission_ref/escalation_path}, backend, model, contract）"),
    ("model_attempt", "一次模型调用尝试（发射点 executor / run_repair 后；data: sub_id, attempt, backend, model, returncode, kill_reason, elapsed_sec）"),
    ("verify", "子任务验证结果（发射点 executor._verify_changes 后；data: sub_id, ok, failed_commands, rejected_commands, semantic_fail）"),
    ("commit", "子任务 tag 写入完成（发射点 executor tag 写入后；data: sub_id, tag, has_changes）"),
    ("retry", "修复重试（发射点 executor 修复重试；data: sub_id, attempt, max_retries, reason）"),
    ("subtask_end", "子任务结束（发射点 executor.run_subtask 末尾；data: sub_id, status, failure_class, retries）"),
    ("task_end", "任务完成（发射点 pipeline 完成；data: status_counts, total_subtasks）"),
    ("gate_raised", "人工门进入（发射点 orca_bridge，仅出站开关开启时写；ADR-027 D2；data: gate_kind, event, gate_seq, task_id, sub_id, done, total, deep_link）"),
    ("gate_cleared", "人工门解除（发射点 orca_bridge；ADR-027 D2；data 同 gate_raised）"),
    ("gate_timeout", "人工门超时（发射点 orca_bridge；ADR-027 D2；data 同 gate_raised）"),
    ("orca_projection", "投影到 Orca 卡片的结果（发射点 orca_bridge；ADR-027 D12；data: event, ok, latency_ms, error）"),
    ("orca_reference", "PR／issue 链接回投（发射点 orca_bridge；ADR-027 D1；data: url）"),
    ("orca_adopt", "失败子任务现场交给人接管（发射点 orca_inbound；ADR-027 D7；data: sub_id, worktree）"),
    ("orca_release", "解除在用标记（发射点 orca_inbound；ADR-027 D7；data: sub_id）"),
]


def export_event_vocabulary() -> dict:
    """导出事件词汇契约（纯函数，无副作用）。

    Raises:
        ValueError: 词汇为空时拒绝导出（空词汇拒绝约束）。

    Returns:
        ``{"version": str, "events": [{"name": str, "description": str}, ...]}``
    """
    events = [{"name": name, "description": desc} for name, desc in _EVENT_VOCABULARY]
    if not events:
        raise ValueError("事件词汇为空：拒绝导出空契约")
    return {"version": CONTRACT_VERSION, "events": events}


def _validate_contract(data, source: str = "contract") -> None:
    """校验契约数据结构；任何违规抛 ``ValueError`` 并附明确原因。"""
    if not isinstance(data, dict):
        raise ValueError(f"{source}: 契约必须是 JSON 对象，实际为 {type(data).__name__}")
    version = data.get("version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"{source}: version 字段缺失或非法")
    events = data.get("events")
    if not isinstance(events, list):
        raise ValueError(f"{source}: events 必须是列表")
    if not events:
        raise ValueError(f"{source}: events 为空（空词汇拒绝）")
    for i, ev in enumerate(events):
        if not isinstance(ev, dict):
            raise ValueError(f"{source}: events[{i}] 必须是对象")
        if not isinstance(ev.get("name"), str) or not ev["name"]:
            raise ValueError(f"{source}: events[{i}].name 缺失或非法")
        if not isinstance(ev.get("description"), str):
            raise ValueError(f"{source}: events[{i}].description 缺失或非法")


def load_event_contracts(path) -> dict:
    """安全读取并校验事件词汇契约文件（供 skip-if-missing 守卫消费）。

    文件不存在、JSON 损坏、结构缺字段、空词汇等任何异常均抛 ``ValueError``
    并附明确原因，而非以不可控异常崩溃。

    Args:
        path: 契约文件路径（``eval_suite/contracts/events-vocabulary.json``）。

    Returns:
        解析后的契约 dict（``{"version": ..., "events": [...]}``）。
    """
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"契约文件不存在或不是常规文件: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"契约文件读取/解析失败: {p}: {exc}") from exc
    _validate_contract(data, source=str(p))
    return data


def main() -> None:
    """``python -m agent_go.event_contracts`` 入口：打印 JSON 契约到 stdout。"""
    print(json.dumps(export_event_vocabulary(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
