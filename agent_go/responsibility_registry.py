"""责任注册表（ENT-2 首切片，ADR-017）—— agent spawn 同步登记的观察面。

ADR：docs/design/adr/ADR-017-responsibility-registry.md（状态 Proposed）。
回答每个 agent 进程的四个问题：**谁**（initiator）、在**哪个域**（domain）、
凭**什么权限**（permission_ref，引用而非授权本体）、失控时**找谁**（escalation_path，
终点必须是人类例外点）。

设计要点（按 ADR-017 决策）：
- **不建第二套存储**：登记作为 ``agent_spawn`` 事件落在任务既有 events 流
  （``<task_dir>/events.jsonl``，events.py），``registry`` 是事件上的字段组——
  trajectory 回放天然获得"每段 agent 轨迹的责任头"。
- **写入时机 = spawn 同步**：登记必须先于 worker 进程启动落盘（崩溃窗口论证
  对齐 ADR-004：最失控的时刻最需要登记）。
- **首切片 fail-open**：ADR 尚为 Proposed，登记失败只记 warning + 调用方结果标记
  ``registry_missing``，不阻断执行；ADR Accepted 后按决策 2 切换 fail-closed
  （无登记的 agent 不允许运行）。
- **责任链终点 = 人类例外点**（决策 4）：plan 确认 / merge 终审 / 失败审查三个
  例外点之一，或具名人类（ADR-016 字符串身份）；「纯 agent 闭环审批链」检测
  留待审批接入时启用，本切片先落终点校验。
"""

from __future__ import annotations

import re
import time

from .events import emit_event, read_events

# 登记事件类型（挂在 events 流上；data 即 build_registry_entry 的返回值）
REGISTRY_EVENT_TYPE = "agent_spawn"

# 登记契约版本（字段组语义版本化；permission_ref 引用的外部规则版本是后续演进项）
REGISTRY_CONTRACT_VERSION = "v1"

# 人类例外点（ADR-017 决策 4）：escalation_path 终点必须落在其中之一
HUMAN_EXCEPTION_ENDPOINTS = ("plan_confirm", "failure_review", "merge")

# 具名人类端点形态（ADR-016 字符串身份，后补不返工）：
#   "<channel>:<identity>"（web:admin / human:alice）或 "<scope>.<identity>"（config.owner）
_NAMED_IDENTITY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*[:.]\S+$")


def build_registry_entry(task_id, subtask_id, initiator, domain, permission_ref,
                         escalation_path, backend, model) -> dict:
    """构造一条责任登记（registry 四元组 + spawn 上下文）。

    四元组（ADR-017 决策 1）：
      - initiator：发起身份（系统身份 ``cli``/``web:admin``，与 decision_log.confirmer
        取值同源；ADR-016 落地后细化为 ``<role>:<identity>``，字段语义不变）；
      - domain：作用域（本切片 = task_id；ADR 全文形态为仓库路径/工作区）；
      - permission_ref：权限依据的引用（本切片 = worker 路由摘要
        backend + difficulty/cognitive 两轴模型），登记层不复述权限内容；
      - escalation_path：责任链升级终点（"|" 分隔多跳，终点必须是人类例外点）。

    上下文：backend/model（实际派发的 worker 后端与两轴路由结果）、
    task_id/subtask_id（join 键）、ts（epoch 毫秒，与 events.jsonl 同口径）、
    contract（登记契约版本）。
    """
    return {
        "task_id": str(task_id),
        "subtask_id": str(subtask_id),
        "backend": str(backend or ""),
        "model": str(model or ""),
        "ts": int(time.time() * 1000),
        "contract": REGISTRY_CONTRACT_VERSION,
        "registry": {
            "initiator": str(initiator or ""),
            "domain": str(domain or ""),
            "permission_ref": str(permission_ref or ""),
            "escalation_path": str(escalation_path or ""),
        },
    }


def log_registry_event(logger, task_dir, entry: dict) -> bool:
    """把登记条目同步追加进任务 events 流（复用 events.emit_event，同一通道与格式）。

    写入后做读回确认：emit_event 自身 fail-open 吞错，不读回则真实落盘失败
    （磁盘满等）无从观测。返回是否确认落盘——首切片调用方对 False 仅记
    warning + 标记 registry_missing（fail-open）；ADR Accepted 后改 fail-closed。
    """
    sub_id = str((entry or {}).get("subtask_id") or "?")
    if not task_dir:
        logger.warning(f"[registry] {sub_id} 登记跳过：无 task_dir（registry_missing）")
        return False
    try:
        emit_event(str(task_dir), REGISTRY_EVENT_TYPE, **dict(entry))
        # 读回确认（pipeline 并发下只要求"存在"，不要求是最后一条）
        for ev in reversed(read_events(str(task_dir))):
            data = ev.get("data") if isinstance(ev, dict) else None
            if (isinstance(data, dict)
                    and ev.get("type") == REGISTRY_EVENT_TYPE
                    and data.get("subtask_id") == entry.get("subtask_id")
                    and data.get("ts") == entry.get("ts")):
                return True
        logger.warning(f"[registry] {sub_id} 登记读回未命中（registry_missing）")
        return False
    except Exception as exc:  # noqa: BLE001 - fail-open 首切片：登记失败不阻断 spawn
        logger.warning(f"[registry] {sub_id} 登记失败（registry_missing）: {exc}")
        return False


def load_registry(task_dir) -> list:
    """读回该任务全部登记条目（type=agent_spawn 事件的 data，按落盘顺序）。

    旧任务目录（无登记 / 无 events.jsonl）返回空列表。
    """
    if not task_dir:
        return []
    entries: list = []
    for ev in read_events(str(task_dir)):
        if not isinstance(ev, dict) or ev.get("type") != REGISTRY_EVENT_TYPE:
            continue
        data = ev.get("data")
        if isinstance(data, dict) and isinstance(data.get("registry"), dict):
            entries.append(data)
    return entries


def _is_human_endpoint(endpoint: str) -> bool:
    """判定责任链单个终点是否为人类例外点 / 具名人类（ADR-017 决策 4）。

    - 例外点 token：plan_confirm / failure_review / merge（允许
      "exception:failure_review" 带前缀写法——按最后一个 ":" 段匹配）；
    - 具名人类：ADR-016 字符串身份形态（web:admin / config.owner / human:alice）。
      「agent 审批 agent」的闭环终点（如 agent:auto_fix）本切片暂按具名形态放行，
      纯 agent 闭环审批链检测留给审批接入时启用。
    """
    text = (endpoint or "").strip()
    if not text:
        return False
    token = text.lower().rsplit(":", 1)[-1].strip()
    if token in HUMAN_EXCEPTION_ENDPOINTS:
        return True
    return bool(_NAMED_IDENTITY_RE.match(text))


def validate_chain(entries) -> list:
    """纯函数：校验登记条目的责任链终点是否为人类例外点（ADR-017 决策 4）。

    对每个条目取 ``registry.escalation_path``（"|" 分隔多跳，取最后一跳为终点）：
    终点非空、且是例外点 token 或具名人类，否则记一条违规。
    返回违规清单（人类可读字符串；空列表 = 全部合规）。不抛异常、无副作用。
    """
    violations: list = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        sub_id = str(entry.get("subtask_id") or entry.get("sub_id") or "?")
        raw_registry = entry.get("registry")
        registry = raw_registry if isinstance(raw_registry, dict) else {}
        path = str(registry.get("escalation_path") or "").strip()
        if not path:
            violations.append(
                f"{sub_id}: escalation_path 为空 — 责任链终点缺失（ADR-017 决策 4）")
            continue
        endpoint = path.split("|")[-1].strip()
        if not _is_human_endpoint(endpoint):
            violations.append(
                f"{sub_id}: escalation_path 终点 '{endpoint}' 非人类例外点"
                f"（需 {'/'.join(HUMAN_EXCEPTION_ENDPOINTS)} 或具名身份）")
    return violations
