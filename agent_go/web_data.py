"""Web 观察平台数据层：17+ 观测 GET API 的纯数据组装函数。

拆分自 web_server.py（ISSUE-55）。本模块只读 meta.json / metering.jsonl /
execution.log / replay 时间线等任务数据，不触碰 HTTP 传输与鉴权；
HTTP 路由在 web_handler.py，写处置端点在 web_ops.py / web_kanban.py。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .status import task_status, normalize_task_status, task_stage
from .stage import current_attention
from .metrics import _load_attributions
from .profiles import ProfileError, health_check, list_profiles
from .task_runner import task_runner
# 复用 eval 的 JSONL/JSON 读取（与 bench/cross_judge 同源，避免实现漂移）
from .eval import _read_jsonl, _read_json

logger = logging.getLogger(__name__)


def _root() -> Any:
    """返回组合层 agent_go.web_server 模块对象（延迟导入，避免循环依赖）。

    测试与调用方的 monkeypatch 统一打在 web_server 命名空间（AGENT_GO_DIR /
    CONFIG_PATH / load_config / probe_local_models / _run_cli /
    _bench_results_path / _resolve_workspace_file）。数据层对这些可 patch 的
    叶子符号必须经组合层做运行时解析，保证拆分后补丁语义与拆分前完全一致。
    """
    from . import web_server
    return web_server


MAX_LOG_LINE = 2000  # execution.log 单行截断长度（防大响应）

# 任务目录前缀：只有匹配 task-* 的目录才纳入观察（与 cmd_list 一致）
_TASK_PREFIX = "task-"

# task_id 合法格式：task-YYYYMMDD-HHMMSS[-mmm-hhhh]（兼容新旧两种格式）
# 严格校验防止路径穿越（../../etc/passwd 之类）
_TASK_ID_RE = re.compile(r"^task-\d{8}-\d{6}(?:-\d{3}-[0-9a-f]{4})?$")
# sub_id 合法格式：字母数字 + 连字符/下划线，禁止路径分隔符
_SUB_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _valid_task_id(task_id: str) -> bool:
    """校验 task_id 格式，防止路径穿越。"""
    return bool(_TASK_ID_RE.match(task_id))


def _valid_sub_id(sub_id: str) -> bool:
    """校验 sub_id 格式，禁止路径分隔符与 ..。"""
    return bool(_SUB_ID_RE.match(sub_id))


def _task_dir(task_id: str) -> Optional[Path]:
    """返回校验通过的任务目录 Path，不合法或不存在返回 None。"""
    if not _valid_task_id(task_id):
        return None
    td = _root().AGENT_GO_DIR / task_id
    return td if td.is_dir() else None


def _list_task_dirs() -> list[Path]:
    if not _root().AGENT_GO_DIR.exists():
        return []
    return sorted(
        d for d in _root().AGENT_GO_DIR.iterdir()
        if d.is_dir() and d.name.startswith(_TASK_PREFIX) and (d / "meta.json").exists()
    )


def _task_meta(task_dir: Path) -> dict:
    return _read_json(task_dir / "meta.json")


def api_tasks(include_legacy: bool = False) -> list[dict]:
    """任务清单（轻量，不含 subtasks 明细）。

    include_legacy=False（默认）：仅展示新规范状态任务（status_schema_version 存在）。
    include_legacy=True：仅展示历史归档任务（无 status_schema_version），状态值经
        normalize_task_status 归一化后展示，供归档页面查询。
    """
    out = []
    for td in _list_task_dirs():
        meta = _task_meta(td)
        if not meta:  # eval._read_json 不存在/坏文件返回 {}
            continue
        has_schema = bool(meta.get("status_schema_version"))
        # 默认视图与归档视图互斥：新规范 vs legacy
        if include_legacy and has_schema:
            continue
        if not include_legacy and not has_schema:
            continue
        results = meta.get("results", []) or []
        # 从 results 汇总执行指标
        total_elapsed = 0.0
        retries = 0
        for r in results:
            total_elapsed += r.get("duration_sec", 0) or 0
            retries += r.get("retry_count", 0) or 0
        # 成本从 metering.jsonl 聚合（meta.json results 不含 cost）
        metering_records = _read_jsonl(td / "metering.jsonl")
        cost = sum(r.get("cost_usd", 0) or 0 for r in metering_records)
        try:
            mtime = td.joinpath("meta.json").stat().st_mtime
        except OSError:
            continue  # 目录刚被 clean 清理的竞态窗口，跳过
        out.append({
            "id": td.name,
            "task": meta.get("task", ""),
            # 归档视图：legacy 状态归一化展示（completed→DELIVERY_READY 等），复用筛选/颜色
            "status": normalize_task_status(meta.get("status"), meta) if include_legacy else task_status(meta),
            # P2/ADR-023：由已存事实派生（person/* | working | idle | ended）＋是否有待答问题
            "stage": task_stage(meta),
            "needs_attention": current_attention(meta) is not None,
            "repo": meta.get("repo", ""),
            "subtask_count": len(meta.get("subtasks", []) or []),
            "completed": sum(1 for r in results if r.get("status") == "completed"),
            "failed": sum(1 for r in results if r.get("status") == "failed"),
            "blocked": sum(1 for r in results if r.get("status") == "blocked"),
            "cost_usd": round(cost, 4),
            "total_elapsed_sec": round(total_elapsed, 1),
            "total_retries": retries,
            "created": meta.get("created", ""),
            "mtime": mtime,
            # U1：web 确认模式待确认标记（pending_confirmation.json 存在 → 列表 🔔）
            "pending_confirmation": (td / "pending_confirmation.json").exists(),
            # spec-to-test（ADR-012）：列表标识（冻结/降级；不做文件读取，保持列表轻量）
            "acceptance": {
                "enabled": bool((meta.get("acceptance") or {}).get("enabled")),
                "frozen": bool((meta.get("acceptance") or {}).get("frozen")),
                "degraded": bool((meta.get("acceptance") or {}).get("degraded")),
            },
            # ADR-025 交付证据视图入口标识（仅锚定任务显示入口；不读快照文件，保持列表轻量）
            "spec_anchored": str(meta.get("spec_mode") or "off") == "anchored",
        })
    return sorted(out, key=lambda x: x["mtime"], reverse=True)


def api_task_acceptance(task_id: str) -> Optional[dict]:
    """验收测试（spec-to-test，ADR-012）只读数据面（web 控制台）。

    数据组装下沉在 spec_test.task_acceptance_view（与 MCP Resource 共用）；
    本函数只做 task_id 校验与 404 语义。
    """
    from . import spec_test

    td = _task_dir(task_id)
    if td is None:
        return None
    return spec_test.task_acceptance_view(td)


def api_task(task_id: str) -> Optional[dict]:
    td = _task_dir(task_id)
    if td is None:
        return None
    meta = _task_meta(td)
    if not meta:
        return None
    subtasks = meta.get("subtasks", []) or []
    results = meta.get("results", []) or []
    # 按 subtask_id 匹配：运行中/崩溃恢复的任务 results 是完成顺序而非
    # 子任务顺序（pipeline 结束时才重排），下标配对会张冠李戴
    results_by_id = {r.get("subtask_id"): r for r in results
                     if isinstance(r, dict) and r.get("subtask_id")}
    items = []
    for i, st in enumerate(subtasks):
        r = results_by_id.get(st.get("id")) or {}
        items.append({
            "id": st.get("id", f"sub-{i+1}"),
            "title": st.get("title", ""),
            "difficulty": st.get("difficulty", ""),
            "task_type": st.get("task_type", ""),  # CR-G3：任务类型（security/bugfix/...）
            "depends_on": st.get("depends_on", []) or [],
            "skills": st.get("skills", []) or [],
            "agent_type": st.get("agent_type", ""),
            "verification": st.get("verification", []) or [],
            "status": r.get("status", "pending"),
            "duration_sec": r.get("duration_sec"),
            "retry_count": r.get("retry_count"),
            "verify_ok": r.get("verify_ok"),
            "exit_code": r.get("exit_code"),
            "summary": r.get("summary", ""),
            "failure_reason": r.get("failure_reason", ""),
            "worktree": r.get("worktree", ""),
            "agent_type_source": r.get("agent_type_source",
                                       st.get("_agent_type_source", "")),
        })
    return {
        "id": td.name,
        "task": meta.get("task", ""),
            "status": task_status(meta),
        "repo": meta.get("repo", ""),
        "created_at": meta.get("created", ""),
        "subtasks": items,
        # U5：本 web 实例是否托管该任务进程（cancel 边界标识数据源）
        "managed": task_runner.is_running(td.name),
        "meta": {
            k: meta.get(k) for k in ("planner_model", "source_batch")
            if meta.get(k)
        },
        # 谦逊层（#51）：已知盲区 + 未覆盖视角 + 层间归因（纯透传 meta 已聚合数据）
        "blind_spots": meta.get("blind_spots") or {},
        "uncovered_perspectives": meta.get("uncovered_perspectives") or [],
        "layer_attribution": meta.get("layer_attribution") or {},
        # 盲区人工归因注记（P1.5 四按钮状态回显）
        "blind_spot_attributions": _load_attributions(td),        # M4 goal 回溯：合规度正交维度（纯透传，与 status 正交）
        "goal_adherence": meta.get("goal_adherence") or {},
        # spec-to-test（ADR-012）：验收测试摘要（详情页/列表标识；明细走 /acceptance 端点）
        "acceptance": _acceptance_summary(td, meta),
        # ADR-025 交付证据视图入口标识（仅锚定任务显示入口）
        "spec_anchored": str(meta.get("spec_mode") or "off") == "anchored",
    }


def _acceptance_summary(td: Path, meta: dict) -> dict:
    """meta.json.acceptance + 冻结件存在性 → 列表/详情用轻量摘要。"""
    block = meta.get("acceptance") or {}
    frozen = False
    try:
        from . import spec_test
        frozen = spec_test.load_manifest(td) is not None
    except Exception:  # noqa: BLE001 - 数据面降级：摘要失败不影响详情
        frozen = False
    return {
        "enabled": bool(block.get("enabled")),
        "frozen": bool(block.get("frozen", frozen)),
        "source": block.get("source", ""),
        "reviewed": block.get("reviewed", block.get("review_decision") == "approved"),
        "degraded": bool(block.get("degraded")),
        "review_decision": block.get("review_decision", ""),
        "commands": len(block.get("commands") or []),
    }


def api_subtask_detail(task_id: str, sub_id: str) -> Optional[dict]:
    if not _valid_sub_id(sub_id):
        return None
    td = _task_dir(task_id)
    if td is None:
        return None
    meta = _task_meta(td)
    if not meta:
        return None
    subtasks = meta.get("subtasks", []) or []
    results = meta.get("results", []) or []
    # 按 subtask_id 匹配（同 api_task：results 顺序不保证等于子任务顺序）
    results_by_id = {r.get("subtask_id"): r for r in results
                     if isinstance(r, dict) and r.get("subtask_id")}
    idx = next((i for i, st in enumerate(subtasks)
                if st.get("id") == sub_id), None)
    if idx is None:
        return None
    st = subtasks[idx]
    r = results_by_id.get(sub_id) or {}
    # ADR-010 阶段 3 三层关联：确定性重算会话 key（与 worker 请求头/metering/
    # 代理台账同一身份），并按 subtask_id 从 metering 提取代理层 worker_diag
    # 记录（模型级：turns/hit_ratio/canonical_mismatch/loop_detected）。
    from . import diag as _diag
    session_key = _diag.session_key(task_id, sub_id)
    proxy_diag = []
    try:
        for rec in _read_jsonl(td / "metering.jsonl"):
            if rec.get("role") != "worker_diag" or rec.get("subtask_id") != sub_id:
                continue
            proxy_diag.append({
                "session_key": rec.get("session_key", ""),
                "proxy_turns": rec.get("proxy_turns"),
                "hit_ratio_p50": rec.get("hit_ratio_p50"),
                "hit_ratio_p90": rec.get("hit_ratio_p90"),
                "injection_counts": rec.get("injection_counts") or {},
                "canonical_mismatch_count": rec.get("canonical_mismatch_count", 0),
                "loop_detected": bool(rec.get("loop_detected")),
                "result": rec.get("result", ""),
            })
    except Exception:
        proxy_diag = []  # fail-open：metering 缺失不影响详情页
    return {
        "id": sub_id,
        "title": st.get("title", ""),
        "description": st.get("description", ""),
        "difficulty": st.get("difficulty", ""),
        "task_type": st.get("task_type", ""),  # CR-G3：任务类型（security/bugfix/...）
        "depends_on": st.get("depends_on", []) or [],
        "files_hint": st.get("files_hint", []) or [],
        "risks": st.get("risks", []) or [],
        "skills": st.get("skills", []) or [],
        "agent_type": st.get("agent_type", ""),
        "verification": st.get("verification", []) or [],
        "agent_prompt": (st.get("agent_prompt") or "")[:2000],
        # 三层关联 join 键（编排级事件 subtask_start.session_key 同源）
        "session_key": session_key,
        "session_key8": _diag.session_key8(session_key),
        "proxy_diag": proxy_diag,
        "result": {
            "status": r.get("status"),
            "duration_sec": r.get("duration_sec"),
            "retry_count": r.get("retry_count"),
            "verify_ok": r.get("verify_ok"),
            "exit_code": r.get("exit_code"),
            "summary": r.get("summary", ""),
            "failure_reason": r.get("failure_reason", ""),
            "worktree": r.get("worktree", ""),
            "change_stats": r.get("change_stats", {}),
            "verification_results": r.get("verification_results", []),
            "merge_results": r.get("merge_results", []),
            "sandbox_type": r.get("sandbox_type", ""),
            "agent_type_source": r.get("agent_type_source", ""),
            "skills_unresolved": r.get("skills_unresolved", []) or [],
            # ADR-010 阶段 3：轨迹归因信号（无轨迹源 backend 为 None）
            "trajectory_signals": r.get("trajectory_signals"),
        },
    }


def _extract_subtask_log(task_id: str, sub_id: str, limit: int = 400) -> list[dict]:
    """从 execution.log 提取该子任务的日志段。

    匹配规则：以子任务启动/提交标记为段落边界（如含 sub_id 的 INFO/DEBUG 行）。
    返回 [{line_no, text}]，每行截断 MAX_LOG_LINE 字符。
    """
    if not _valid_sub_id(sub_id):
        return []
    td = _task_dir(task_id)
    if td is None:
        return []
    log_path = td / "execution.log"
    if not log_path.exists():
        return []
    lines_out = []
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
    except OSError:
        return []
    # 边界匹配：避免 sub-1 误命中 sub-10/sub-11（子任务 >9 个时）
    sub_pat = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(sub_id)
                         + r"(?![A-Za-z0-9_-])")
    # 找子任务相关行：行内含 sub_id（作为 sub-N 出现的部分）
    start_idx = None
    for i, ln in enumerate(all_lines):
        if sub_pat.search(ln):
            start_idx = i
            break
    if start_idx is None:
        return []
    # 段落上边界：从 start_idx 往前回退到本子任务的启动标记行；
    # 遇到其他子任务的 "[subtask]" 标记即停（不得跨段）
    begin = start_idx
    for i in range(start_idx - 1, max(-1, start_idx - 200), -1):
        line = all_lines[i]
        if "[subtask]" in line or "start subtask" in line.lower():
            if sub_pat.search(line):
                begin = i
            break
    # 下边界：往后到下一个子任务启动标记或文件尾
    end = len(all_lines)
    for i in range(start_idx + 1, min(len(all_lines), start_idx + 3000)):
        if "[subtask]" in all_lines[i] and not sub_pat.search(all_lines[i]):
            end = i
            break
    for i in range(begin, min(end, len(all_lines))):
        ln = all_lines[i].rstrip("\n")
        lines_out.append({
            "line_no": i + 1,
            "text": ln[:MAX_LOG_LINE],
        })
        if len(lines_out) >= limit:
            break
    return lines_out


def api_metering(task_id: str) -> Optional[dict]:
    td = _task_dir(task_id)
    if td is None:
        return None
    records = _read_jsonl(td / "metering.jsonl")
    by_role: dict[str, dict] = {}
    rows = []
    for rec in records:
        role = rec.get("role", "unknown")
        cost = rec.get("cost_usd", 0) or 0
        prompt = rec.get("prompt_tokens", 0) or 0
        completion = rec.get("completion_tokens", 0) or 0
        latency = rec.get("latency_ms", 0) or 0
        agg = by_role.setdefault(role, {"count": 0, "cost": 0.0, "prompt": 0,
                                        "completion": 0, "latency": 0.0})
        agg["count"] += 1
        agg["cost"] += cost
        agg["prompt"] += prompt
        agg["completion"] += completion
        agg["latency"] += latency
        rows.append({
            "role": role,
            "virtual_model": rec.get("virtual_model", ""),
            "actual_model": rec.get("actual_model", ""),
            "routed_model": rec.get("routed_model", ""),
            "difficulty": rec.get("difficulty", ""),
            "subtask_id": rec.get("subtask_id", ""),
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cost_usd": cost,
            "latency_ms": latency,
            "result": rec.get("result", ""),
            "ts": rec.get("ts", ""),
        })
    summary = {}
    for role, agg in by_role.items():
        summary[role] = {
            "count": agg["count"],
            "cost_usd": round(agg["cost"], 4),
            "prompt_tokens": agg["prompt"],
            "completion_tokens": agg["completion"],
            "latency_ms": round(agg["latency"], 1),
        }
    return {"summary": summary, "rows": rows}


def api_replay(task_id: str) -> Optional[dict]:
    from .replay import _build_timeline, _collect_summary
    td = _task_dir(task_id)
    if td is None:
        return None
    data = _read_json(td / "meta.json")
    if not data:
        return None
    try:
        timeline = _build_timeline(data)
        summary = _collect_summary(data)
    except Exception as exc:  # pragma: no cover - 防御性
        logger.debug("replay build failed: %s", exc)
        return {"timeline": [], "summary": {}, "error": str(exc)}
    return {"timeline": timeline, "summary": summary}


def api_plan(task_id: str) -> Optional[dict]:
    td = _task_dir(task_id)
    if td is None:
        return None
    plan_md = ""
    plan_md_path = td / "PLAN.md"
    if plan_md_path.exists():
        try:
            plan_md = plan_md_path.read_text(encoding="utf-8")[:20000]
        except OSError:
            plan_md = ""
    versions = []
    plans_dir = td / "plans"
    if plans_dir.is_dir():
        for p in sorted(plans_dir.glob("v*.json")):
            versions.append({
                "version": p.stem,
                "mtime": p.stat().st_mtime,
                "content": (p.read_text(encoding="utf-8", errors="replace") or "")[:20000],
            })
    return {"plan_md": plan_md, "versions": versions}


# ═══════════════════════════════════════════════════════════════
# 全局视图（跨任务聚合）— 解决观测缺口 B：无全局聚合视图
# ═══════════════════════════════════════════════════════════════

def _parse_date(ts: str) -> str:
    """从 metering ts（ISO 格式）提取 YYYY-MM-DD，失败返回空。"""
    if not ts or not isinstance(ts, str):
        return ""
    # 形如 2026-08-02T16:04:20 或 2026-08-02 16:04:20
    return ts[:10] if len(ts) >= 10 and ts[4] == "-" else ""


def api_overview() -> dict:
    """总览大盘：KPI 卡片 + 近 7 天成本趋势 + 健康告警。

    数据源：遍历所有任务的 meta.json + metering.jsonl。
    """
    today = time.strftime("%Y-%m-%d")
    # 新规范状态分组：13 个 canonical state 按阶段聚合为大盘可读的分类
    # DELIVERY_READY = 旧 completed（交付物就绪）；ACCEPTED_DELIVERY = 已验收
    task_counts = {"total": 0, "in_progress": 0, "delivered": 0,
                   "failed": 0, "blocked": 0, "today_delivered": 0, "today_cost": 0.0}
    # canonical → 大盘分组映射
    _IN_PROGRESS = {"EXECUTING", "PAUSED"}
    _DELIVERED = {"DELIVERY_READY", "ACCEPTED_DELIVERY"}
    _FAILED = {"VERIFICATION_FAILED", "DELIVERY_FAILED"}
    _BLOCKED = {"BLOCKED"}
    _CANCELLED = {"CANCELLED"}
    cost_by_day: dict[str, float] = {}  # YYYY-MM-DD -> cost
    dollar_per_pass_rate = None
    completed_with_cost = 0
    total_cost_for_pass = 0.0

    for td in _list_task_dirs():
        meta = _task_meta(td)
        if not meta:
            continue
        # 历史数据归档：跳过未迁移到新规范状态的任务（与 api_tasks 一致）
        if not meta.get("status_schema_version"):
            continue
        task_counts["total"] += 1
        status = task_status(meta)
        if status in _IN_PROGRESS:
            task_counts["in_progress"] += 1
        elif status in _DELIVERED:
            task_counts["delivered"] += 1
            created = meta.get("created", "")
            if created.startswith(today):
                task_counts["today_delivered"] += 1
        elif status in _FAILED:
            task_counts["failed"] += 1
        elif status in _BLOCKED:
            task_counts["blocked"] += 1
        # CANCELLED 不计入任何正/负向 KPI（用户主动取消）

        results = meta.get("results", []) or []
        completed = sum(1 for r in results if r.get("status") == "completed")

        # 成本按天聚合（从 metering 的 ts）
        metering = _read_jsonl(td / "metering.jsonl")
        task_cost = 0.0
        for rec in metering:
            cost = rec.get("cost_usd", 0) or 0
            task_cost += cost
            day = _parse_date(rec.get("ts", ""))
            if day:
                cost_by_day[day] = cost_by_day.get(day, 0.0) + cost

        # $/pass rate（completed > 0 时才计入）
        if completed > 0 and task_cost > 0:
            completed_with_cost += completed
            total_cost_for_pass += task_cost

    if completed_with_cost > 0:
        dollar_per_pass_rate = round(total_cost_for_pass / completed_with_cost, 6)

    task_counts["today_cost"] = round(cost_by_day.get(today, 0.0), 4)

    # 近 7 天趋势
    days_7 = []
    for i in range(6, -1, -1):
        d = time.strftime("%Y-%m-%d", time.localtime(time.time() - i * 86400))
        days_7.append({"date": d, "cost": round(cost_by_day.get(d, 0.0), 4)})

    return {
        "kpi": task_counts,
        "dollar_per_pass_rate": dollar_per_pass_rate,
        "cost_trend_7d": days_7,
    }


def api_cost() -> dict:
    """全局成本分析：by_model / by_role 分解 + Top N 任务。

    数据源：全部任务的 metering.jsonl（按 actual_model / role 聚合）。
    """
    by_model: dict[str, dict] = {}
    by_role: dict[str, dict] = {}
    task_costs: list[dict] = []
    total_cost = 0.0

    for td in _list_task_dirs():
        metering = _read_jsonl(td / "metering.jsonl")
        task_cost = sum(r.get("cost_usd", 0) or 0 for r in metering)
        if task_cost > 0:
            task_costs.append({"task_id": td.name, "cost": round(task_cost, 4)})
        total_cost += task_cost
        for rec in metering:
            # 过滤验证重试占位符（非真实模型调用，cost=0/tokens=null，避免污染模型列表）
            if rec.get("actual_model") == "verify_retry" or rec.get("result") == "retry":
                continue
            cost = rec.get("cost_usd", 0) or 0
            model = rec.get("actual_model") or rec.get("virtual_model") or "unknown"
            role = rec.get("role", "unknown")
            m = by_model.setdefault(model, {"cost": 0.0, "calls": 0,
                                            "prompt_tokens": 0, "completion_tokens": 0,
                                            "routed_model": "", "resolved": True})
            m["cost"] += cost
            m["calls"] += 1
            m["prompt_tokens"] += rec.get("prompt_tokens", 0) or 0
            m["completion_tokens"] += rec.get("completion_tokens", 0) or 0
            # 记录路由名（用于 UI 标注路由别名→真实后端）+ 解析置信度
            rm = rec.get("routed_model", "") or ""
            if rm and not m.get("routed_model"):
                m["routed_model"] = rm
            if rec.get("actual_model_resolved") is False:
                m["resolved"] = False  # 任一记录回退则标记整组未解析
            r = by_role.setdefault(role, {"cost": 0.0, "calls": 0})
            r["cost"] += cost
            r["calls"] += 1

    # 排序 + 占比
    def _with_pct(d: dict, total: float) -> list[dict]:
        items = [{"name": k, **{kk: round(vv, 4) if isinstance(vv, float) else vv
                                for kk, vv in v.items()},
                  "pct": round(v["cost"] / total * 100, 2) if total > 0 else 0}
                 for k, v in d.items()]
        return sorted(items, key=lambda x: x["cost"], reverse=True)

    task_costs.sort(key=lambda x: x["cost"], reverse=True)
    return {
        "total_cost": round(total_cost, 4),
        "by_model": _with_pct(by_model, total_cost),
        "by_role": _with_pct(by_role, total_cost),
        "top_tasks": task_costs[:20],
    }


def api_models() -> dict:
    """模型生产力对比：生产 metering 聚合 + bench results.jsonl 对照。

    生产数据：从全部任务 metering 聚合每模型（worker 角色）的 cost/calls/task 数。
    Bench 数据：读 eval_suite/results.jsonl（bench 产物），按 model 聚合。
    """
    # ── 生产数据 ──
    prod: dict[str, dict] = {}
    for td in _list_task_dirs():
        for rec in _read_jsonl(td / "metering.jsonl"):
            # 过滤验证重试占位符（非真实模型调用）
            if rec.get("actual_model") == "verify_retry" or rec.get("result") == "retry":
                continue
            model = rec.get("actual_model") or rec.get("virtual_model") or "unknown"
            # 只统计 worker 角色的（代表实际执行模型）
            if rec.get("role") != "worker":
                continue
            m = prod.setdefault(model, {"cost": 0.0, "calls": 0, "tasks": set(),
                                        "routed_model": "", "resolved": True})
            m["cost"] += rec.get("cost_usd", 0) or 0
            m["calls"] += 1
            m["tasks"].add(td.name)
            rm = rec.get("routed_model", "") or ""
            if rm and not m.get("routed_model"):
                m["routed_model"] = rm
            if rec.get("actual_model_resolved") is False:
                m["resolved"] = False
    prod_rows = [{
        "model": k,
        "cost": round(v["cost"], 4),
        "calls": v["calls"],
        "task_count": len(v["tasks"]),
        "avg_cost_per_call": round(v["cost"] / v["calls"], 6) if v["calls"] else 0,
        "routed_model": v.get("routed_model", ""),
        "resolved": v.get("resolved", True),
    } for k, v in prod.items()]
    prod_rows.sort(key=lambda x: x["cost"], reverse=True)

    # ── Bench 数据 ──
    bench_rows = []
    bench_path = _root()._bench_results_path()
    if bench_path.exists():
        from .bench import analyze_model_productivity
        analysis = analyze_model_productivity(bench_path)
        if "models" in analysis:
            for model, info in analysis["models"].items():
                bench_rows.append({
                    "model": model,
                    "sample_size": info.get("sample_size", 0),
                    "avg_pass_rate": info.get("avg_pass_rate", 0),
                    "avg_cost_usd": info.get("avg_cost_usd", 0),
                    "dollar_per_pass": info.get("dollar_per_pass", 0),
                    "recommendation": info.get("recommendation", ""),
                })

    return {"production": prod_rows, "bench": bench_rows}


# ═══════════════════════════════════════════════════════════════
# 数据对象黑洞（P1）— assessment / cross_judge / bench-results / baseline
# ═══════════════════════════════════════════════════════════════

def api_assessment(task_id: str) -> Optional[dict]:
    """假阳性评估事件（task 级 assessment.jsonl）。

    返回逐事件明细 + 聚合（按 passed/confidence 分布）。
    """
    td = _task_dir(task_id)
    if td is None:
        return None
    records = _read_jsonl(td / "assessment.jsonl")
    passed = sum(1 for r in records if r.get("passed"))
    failed = sum(1 for r in records if not r.get("passed"))
    by_model: dict[str, int] = {}
    for r in records:
        m = r.get("evaluator_model", "unknown")
        by_model[m] = by_model.get(m, 0) + 1
    return {
        "total": len(records),
        "passed": passed,
        "failed": failed,
        "false_positive_rate": round(failed / len(records), 4) if records else 0,
        "by_evaluator_model": by_model,
        "records": records[:200],  # 限制响应大小
    }


def api_cross_judge() -> dict:
    """交叉评判矩阵（cross_judge_scores.jsonl）。

    返回 candidate × judge 的评分矩阵 + 自评拦截统计。
    """
    path = _root()._resolve_workspace_file("cross_judge_scores.jsonl")
    records = _read_jsonl(path)
    # 按 candidate_model × judge_model 聚合
    matrix: dict[tuple[str, str], list[float]] = {}
    self_blocked = 0
    errors = 0
    for r in records:
        if r.get("error"):
            if "自评禁止" in (r.get("error") or ""):
                self_blocked += 1
            else:
                errors += 1
            continue
        cand = r.get("candidate_model", "?")
        judge = r.get("judge_model", "?")
        score = r.get("semantic_score", 0)
        matrix.setdefault((cand, judge), []).append(score)

    matrix_rows = [{
        "candidate": cand, "judge": judge,
        "avg_score": round(sum(scores) / len(scores), 2),
        "samples": len(scores),
        "avg_false_positive": None,  # 单独算
    } for (cand, judge), scores in matrix.items()]

    return {
        "total_records": len(records),
        "self_blocked": self_blocked,
        "errors": errors,
        "matrix": matrix_rows[:200],
        "source_path": str(path),
    }


def api_bench_results() -> dict:
    """bench 模型对照结果（eval_suite/results.jsonl）。"""
    path = _root()._bench_results_path()
    records = _read_jsonl(path)
    # 按 model 聚合
    by_model: dict[str, dict] = {}
    for r in records:
        m = r.get("model", "?")
        agg = by_model.setdefault(m, {"runs": 0, "completed": 0, "failed": 0,
                                       "total_cost": 0.0, "pass_rates": []})
        agg["runs"] += 1
        agg["completed"] += r.get("completed", 0) or 0
        agg["failed"] += r.get("failed", 0) or 0
        agg["total_cost"] += r.get("total_cost_usd", 0) or 0
        if r.get("pass_rate") is not None:
            agg["pass_rates"].append(r["pass_rate"])

    model_rows = [{
        "model": m,
        "runs": v["runs"],
        "avg_pass_rate": round(sum(v["pass_rates"]) / len(v["pass_rates"]), 4)
                         if v["pass_rates"] else 0,
        "total_cost": round(v["total_cost"], 4),
    } for m, v in by_model.items()]
    model_rows.sort(key=lambda x: x["total_cost"], reverse=True)

    return {
        "total_runs": len(records),
        "by_model": model_rows,
        "records": records[:200],  # 最近 200 条
        "source_path": str(path),
    }


def api_baseline() -> dict:
    """claude 裸跑基线（eval_suite/baseline.jsonl）+ $/pass 门禁基线。

    合并两个 baseline 概念：
    1. bench baseline.jsonl（claude -p 裸跑对照）
    2. cost_baseline.json（$/pass 门禁回归基线，全局）
    """
    # 1. bench baseline
    bench_path = _root()._resolve_workspace_file("eval_suite/baseline.jsonl")
    bench_records = _read_jsonl(bench_path)

    # 2. cost 门禁基线
    cost_baseline_path = _root().CONFIG_PATH.parent / "cost_baseline.json"
    cost_baseline = _read_json(cost_baseline_path)

    return {
        "bench_baseline": {
            "total_runs": len(bench_records),
            "records": bench_records[:100],
            "source_path": str(bench_path),
        },
        "cost_gate_baseline": {
            "data": cost_baseline,
            "source_path": str(cost_baseline_path),
        },
    }


# ═══════════════════════════════════════════════════════════════
# 配置查看（P2-1）+ 磁盘运维（P2-2）
# ═══════════════════════════════════════════════════════════════

def api_profiles() -> dict:
    """配置中心数据源：profile 列表 + 当前模式（R3）。"""
    return list_profiles()


def api_health() -> dict:
    """模型端点健康检查：plan/worker/evaluator/本地代理 + mismatch（R4）。"""
    return health_check()


def api_proxy_policies() -> dict:
    """代理路由策略可视（R9 消费）：GET <代理>/api/route/policies。

    配置中心展示代理的模型→后端路由偏好/云端模型/智能路由阈值，替代盲猜
    （部署拓扑 ③ 对 agent_go 可视）。代理不可达/未实现时返回 ok=False。
    """
    import urllib.request as _ur
    from .profiles import DEFAULT_LOCAL_URL
    # R9 由本地代理（llama.cpp）提供，无论当前配置云端/本地都指向本地代理
    proxy_url = DEFAULT_LOCAL_URL
    url = f"{proxy_url}/api/route/policies"
    try:
        with _ur.urlopen(url, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": str(e), "proxy_url": proxy_url}
    if not isinstance(data, dict):
        return {"ok": False, "error": f"代理返回非对象结构: {type(data).__name__}", "proxy_url": proxy_url}
    data["ok"] = True
    data["proxy_url"] = proxy_url
    return data


# ── ADR-016 决策 3：请求级操作者上下文（web_audit.actor / decision_log.confirmer 落账）──
# 写路由（web_ops do_POST/do_PUT/do_DELETE）过鉴权后 set_request_actor 注入本请求身份，
# 请求结束 clear_request_actor（ThreadingHTTPServer 每请求一线程，线程局部即请求局部）。
# _audit / put_config_field 落账时读取——web_kanban 等既有 _audit 调用点零改动即得身份。
_actor_ctx = threading.local()


def set_request_actor(actor: str) -> None:
    """注入当前请求操作者（<role>:<identity> / token:<hash8> / open）。"""
    _actor_ctx.actor = str(actor or "")


def clear_request_actor() -> None:
    """请求结束清除（防 keep-alive 同线程上的后续请求读到上一请求身份）。"""
    _actor_ctx.actor = ""


def request_actor() -> str:
    """当前请求操作者；未被写路由注入时返回空串（调用方自行兜底）。"""
    return str(getattr(_actor_ctx, "actor", "") or "")


def actor_of_token(token: str) -> str:
    """token 模式操作者：token:<hash8>（复用审计 auth 字段的同源 sha256 前 8 位）。"""
    if not token:
        return ""
    return "token:" + hashlib.sha256(token.encode()).hexdigest()[:8]


def _audit(op: str, params: dict, result: Any, ok: bool, token: str = "",
           actor: Optional[str] = None) -> None:
    """写操作审计行（R16 + ADR-016 决策 3）：append ~/.agent_go/web_audit.jsonl。

    params 摘要截断（任务描述可能很长）；token 只存 sha256 前 8 位（操作者区分，不存明文）。
    actor（操作者身份）取值优先级：显式入参 > 请求上下文（trusted_header 的
    <role>:<identity>，由 web_ops 写路由注入）> token:<hash8>（token 模式，与 auth
    同源哈希）> "cli"（无任何身份信息，如 CLI/库内直调）。旧行无该字段，
    读侧以 .get("actor") 兼容（api_audit 原样透出，不迁移不返工）。
    """

    def _clip(v: Any) -> Any:
        if isinstance(v, str):
            return v[:200]
        if isinstance(v, dict):
            return {k: _clip(x) for k, x in v.items()}
        if isinstance(v, list):
            return [_clip(x) for x in v[:10]]
        return v

    token_hash = hashlib.sha256(token.encode()).hexdigest()[:8] if token else ""
    if actor is None:
        actor = request_actor() or (f"token:{token_hash}" if token_hash else "cli")
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "op": op,
        "params": _clip(params),
        "ok": ok,
        "result": _clip(result) if not isinstance(result, str) else result[:300],
        "auth": token_hash,
        "actor": actor,
    }
    try:
        with (_root().AGENT_GO_DIR / "web_audit.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        logger.warning("audit write failed: %s", e)


def _task_status_of(task_id: str) -> str:
    """任务当前状态（meta.json 唯一事实源，经 status.py 归一化）。"""
    td = _task_dir(task_id)
    if td is None:
        return ""
    meta_path = td / "meta.json"
    if not meta_path.exists():
        return ""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return ""
    return normalize_task_status(meta.get("status", ""), meta)


_RUNNING_STATES = {"EXECUTING", "PLANNING"}


def api_task_review(task_id: str) -> Optional[dict]:
    """读取任务 review.json（R9 决策持久化结果）。"""
    td = _task_dir(task_id)
    if td is None:
        return None
    rj = td / "review.json"
    if not rj.exists():
        return {"task_id": task_id, "decision": None}
    try:
        data = json.loads(rj.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    data["task_id"] = task_id
    return data


def api_merge_preview(task_id: str) -> Optional[dict]:
    """merge 确认弹窗数据（D5）：delivery/target 分支、ahead 数、可合并性、冲突文件。"""
    td = _task_dir(task_id)
    if td is None:
        return None
    try:
        meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    repo = meta.get("repo", "")
    delivery_branch = meta.get("delivery_branch") or ""
    target = meta.get("target_branch") or meta.get("base_branch") or "main"
    result: dict[str, Any] = {
        "task_id": task_id,
        "repo": repo,
        "delivery_branch": delivery_branch,
        "target_branch": target,
        "pr_url": meta.get("pr_url") or "",
        "explicit_merge_commit": meta.get("explicit_merge_commit") or "",
    }
    if not delivery_branch or not repo or not Path(repo).exists():
        result["mergeable"] = False
        result["error"] = "无 delivery_branch 或仓库不存在"
        return result
    from .delivery import check_mergeability
    mc = check_mergeability(repo, delivery_branch, target)
    result.update({
        "mergeable": bool(mc.get("mergeable")),
        "ahead": mc.get("ahead", 0),
        "conflicts": mc.get("conflicts") or [],
    })
    if mc.get("error"):
        result["error"] = mc["error"]
    return result


def api_deviation(task_id: str) -> Optional[dict]:
    """任务偏差记录聚合（R12）：类型/根因分布 + 事件列表。"""
    td = _task_dir(task_id)
    if td is None:
        return None
    from .deviation import load as load_deviations, aggregate_deviations
    from dataclasses import asdict
    events = load_deviations(td)
    agg = aggregate_deviations(events)
    agg["task_id"] = task_id
    agg["events"] = [
        {k: d.get(k) for k in ("deviation_type", "root_cause_category", "summary",
                               "subtask_id", "timestamp", "failure_class")}
        for e in events[-50:]
        for d in [asdict(e)]
    ]
    return agg


def api_local_tco() -> dict:
    """本地模型 TCO 面板（R13）：is_local metering 调用数 × local_model_cost。

    D1：返回 estimated: true，前端必须显著标注"估算成本，非真实账单"。
    """
    from .metrics import local_tco_usd
    per_model: dict[str, dict[str, Any]] = {}
    total_calls = 0
    for mj in _root().AGENT_GO_DIR.glob("task-*/metering.jsonl"):
        try:
            with mj.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not rec.get("is_local"):
                        continue
                    model = rec.get("actual_model") or rec.get("routed_model") or "unknown"
                    slot = per_model.setdefault(model, {"calls": 0, "tokens": 0})
                    slot["calls"] += 1
                    slot["tokens"] += (rec.get("prompt_tokens") or 0) + (rec.get("completion_tokens") or 0)
                    total_calls += 1
        except OSError:
            continue
    rows = []
    total_tco = 0.0
    for model, slot in sorted(per_model.items(), key=lambda kv: -kv[1]["calls"]):
        unit = local_tco_usd(model)
        tco = round(unit * slot["calls"], 6)
        total_tco += tco
        rows.append({"model": model, "calls": slot["calls"], "tokens": slot["tokens"],
                     "unit_cost": unit, "tco_usd": tco,
                     "configured": unit > 0})
    unconfigured = [r["model"] for r in rows if not r["configured"]]
    return {
        "estimated": True,
        "total_calls": total_calls,
        "total_tco_usd": round(total_tco, 6),
        "by_model": rows,
        "unconfigured_models": unconfigured,
        "note": "未配置 local_model_cost 的模型按 0 计（配置中心可编辑 local_model_cost）" if unconfigured else "",
    }


def api_config_diff(name: str) -> Optional[dict]:
    """当前生效配置 vs 目标 profile 的字段级差异（R15）。"""
    from .profiles import profile_path
    path = profile_path(name)
    if not path.exists():
        return None
    try:
        target_saved = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    current = _root().load_config()
    # 目标 profile 同样走 DEFAULT merge（与 load_config 语义一致）
    from .config import DEFAULT_CONFIG
    target = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in target_saved.items():
        if isinstance(v, dict) and isinstance(target.get(k), dict):
            target[k].update(v)
        else:
            target[k] = v

    diffs: list[dict[str, Any]] = []

    def _walk(prefix: str, cur: Any, tgt: Any) -> None:
        if isinstance(cur, dict) and isinstance(tgt, dict):
            for key in sorted(set(cur) | set(tgt)):
                _walk(f"{prefix}{key}" if not prefix else f"{prefix}.{key}",
                      cur.get(key), tgt.get(key))
            return
        if cur != tgt:
            diffs.append({"field": prefix, "current": cur, "target": tgt})

    _walk("", current, target)
    return {"profile": name, "diff_count": len(diffs), "diffs": diffs[:100]}


_CONFIG_EDIT_WHITELIST = {
    "worker_models": dict, "worker_backends": dict, "local_models": list,
    "local_model_cost": dict, "goal": dict, "evaluator": dict,
    "plan_api.worker_base_url": str, "planner_api.base_url": str,
}


def put_config_field(field: str, value: Any, confirmer: str = "") -> dict:
    """白名单字段编辑（R14）：写入当前生效配置文件（profile 或 config.json）。

    校验：字段在白名单 + 值类型与白名单声明一致；api_key 等敏感字段永不接受。
    保存后新任务生效（load_config 每次读文件，天然热生效）。
    confirmer（M6.2 决策落 log 的确认者，ADR-016 决策 3 细化）：显式传入优先，
    缺省取请求上下文身份（trusted_header → <role>:<identity>；token → token:<hash8>），
    仍无（非请求上下文直调）回退旧系统身份 "web"。
    """
    if field not in _CONFIG_EDIT_WHITELIST:
        raise ProfileError(
            f"字段不在白名单: {field}（允许: {', '.join(sorted(_CONFIG_EDIT_WHITELIST))}）")
    expected = _CONFIG_EDIT_WHITELIST[field]
    if not isinstance(value, expected):
        raise ProfileError(f"字段 {field} 值类型应为 {expected.__name__}，收到 {type(value).__name__}")
    from .profiles import active_config_source
    target = active_config_source()
    try:
        data = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    except json.JSONDecodeError as e:
        raise ProfileError(f"配置文件损坏: {target}: {e}") from e
    if "." in field:
        top, sub = field.split(".", 1)
        data.setdefault(top, {})[sub] = value
    else:
        data[field] = value
    target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    # M6.2：配置修改决策落 log（confirmer 语义见 ADR-016 决策 3）
    try:
        from .decision_log import record_decision
        record_decision(
            change=f"config 字段修改: {field}",
            confirmer=confirmer or request_actor() or "web",
            source="config put",
        )
    except Exception:
        pass
    return {"field": field, "saved_to": str(target), "effective": "新任务生效"}


def api_task_report(task_id: str, fmt: str) -> Optional[dict]:
    """任务报告（M5.2.1）：复用 CLI `agent_go report --output -`（单一实现，行为一致）。"""
    td = _task_dir(task_id)
    if td is None:
        return None
    result = _root()._run_cli(["report", task_id, "--format", fmt, "--output", "-"], timeout=60)
    if not result["ok"]:
        return {"ok": False, "error": result["stderr"][-200:] or result["stdout"][-200:]}
    return {"ok": True, "content": result["stdout"]}


def api_worktrees(task_id: str) -> Optional[dict]:
    """保留 worktree 清单（R17，inspect 同逻辑）。"""
    td = _task_dir(task_id)
    if td is None:
        return None
    meta_path = td / "meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    except (json.JSONDecodeError, OSError):
        meta = {}
    entries = []
    for st in meta.get("subtasks", []):
        sid = st.get("id", "")
        sub_dir = td / sid
        wt_path = sub_dir / "work"
        preserved_file = sub_dir / ".preserved"
        result_file = sub_dir / "result.json"
        result: dict[str, Any] = {}
        if result_file.exists():
            try:
                result = json.loads(result_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
        status = result.get("status", "unknown")
        worktree_exists = wt_path.exists() and (wt_path / ".git").exists()
        is_preserved = preserved_file.exists()
        if not is_preserved and status not in ("failed", "blocked") and not worktree_exists:
            continue
        preserved_data: dict[str, Any] = {}
        if is_preserved:
            try:
                preserved_data = json.loads(preserved_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
        entries.append({
            "subtask_id": sid,
            "status": status,
            "worktree": str(wt_path) if worktree_exists else "",
            "branch": preserved_data.get("branch", f"agent_go/{task_id}/{sid}"),
            "preserved": is_preserved,
            "failure_reason": result.get("failure_reason", preserved_data.get("failure_reason", "")),
        })
    return {"task_id": task_id, "worktrees": entries}


MAX_TRAJECTORY_EVENTS = 2000  # 轨迹事件截断上限（防大响应）
MAX_DIFF_CHARS = 200 * 1024   # worktree diff 全文截断上限（~200KB）


def api_trajectory(task_id: str, sub_id: str, attempt: int = 0) -> Optional[dict]:
    """子任务执行级轨迹（ADR-010 阶段 1/2）：trajectory/<sub_id>[.attempt-N].jsonl。

    attempt=0（默认）取最新 attempt（无 attempt 文件时回退旧格式 <sub_id>.jsonl）。
    仅 task 不存在 / id 非法时返回 None（路由层 404）。轨迹文件不存在时返回
    available=False（非 404）——只有部分 backend（dsh/opencode）落轨迹文件，
    前端据此显示「该 backend 无执行级轨迹」。坏行跳过，超限截断。
    """
    if not _valid_sub_id(sub_id):
        return None
    td = _task_dir(task_id)
    if td is None:
        return None
    base: dict[str, Any] = {"task_id": task_id, "subtask_id": sub_id,
                            "available": False, "events": [], "truncated": False,
                            "attempt": 0, "attempts": [], "signals": None}
    traj_dir = td / "trajectory"
    attempts = sorted(
        int(p.stem.rsplit("-", 1)[1])
        for p in traj_dir.glob(f"{sub_id}.attempt-*.jsonl")
        if p.stem.rsplit("-", 1)[1].isdigit()
    ) if traj_dir.exists() else []
    base["attempts"] = attempts
    if attempt > 0:
        traj_path = traj_dir / f"{sub_id}.attempt-{attempt}.jsonl"
        base["attempt"] = attempt
    elif attempts:
        base["attempt"] = attempts[-1]
        traj_path = traj_dir / f"{sub_id}.attempt-{attempts[-1]}.jsonl"
    else:
        traj_path = traj_dir / f"{sub_id}.jsonl"  # 旧格式回退
    if not traj_path.exists():
        return base
    events: list[dict] = []
    truncated = False
    try:
        with open(traj_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                if len(events) >= MAX_TRAJECTORY_EVENTS:
                    truncated = True
                    break
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # 坏行跳过（partial write / 采集失败残留）
    except OSError:
        return base
    base["available"] = True
    base["events"] = events
    base["truncated"] = truncated
    # ADR-010 阶段 3：对当前展示的 attempt 提取归因信号（排障横幅数据源）。
    # worktree 基准取自 meta results；取不到则跳过路径违规判定（不误报）。
    try:
        from .trajectory_signals import extract_signals
        _wt = ""
        _meta_path = td / "meta.json"
        if _meta_path.exists():
            _meta = json.loads(_meta_path.read_text(encoding="utf-8"))
            for _r in _meta.get("results", []):
                if (_r.get("subtask_id") or _r.get("id")) == sub_id:
                    _wt = _r.get("worktree", "") or ""
                    break
        base["signals"] = extract_signals(events, _wt)
    except Exception:
        pass  # fail-open：信号缺失不影响轨迹展示
    return base


def _run_git(cwd: Path, args: list) -> tuple:
    """在指定目录执行 git 命令，返回 (returncode, stdout, stderr)。

    异常/超时归一为 returncode=-1，stderr 为原因；调用方按非零 rc 统一失败。
    """
    try:
        p = subprocess.run(["git"] + list(args), cwd=str(cwd),
                           capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return -1, "", "git 命令超时（30s）"
    except OSError as e:
        return -1, "", f"git 执行失败: {e}"
    return p.returncode, p.stdout, p.stderr


def api_worktree_diff(task_id: str, sub_id: str) -> Optional[dict]:
    """子任务 worktree 现场（排障页）：git diff HEAD --stat / status --short / diff 全文。

    仅 task 不存在 / id 非法时返回 None（路由层 404）；sub 不在 meta.subtasks、
    worktree 已清理、git 执行失败均返回 available=False + reason（非 404）。
    worktree 路径由 _task_dir + 校验后的 sub_id 拼接，无路径穿越面。
    """
    if not _valid_sub_id(sub_id):
        return None
    td = _task_dir(task_id)
    if td is None:
        return None
    base: dict[str, Any] = {"task_id": task_id, "subtask_id": sub_id,
                            "available": False, "reason": "",
                            "stat": "", "status": "", "diff": "",
                            "diff_truncated": False}
    meta = _task_meta(td)
    sub_ids = {st.get("id") for st in (meta.get("subtasks", []) or [])
               if isinstance(st, dict)}
    if sub_id not in sub_ids:
        base["reason"] = "subtask not found"
        return base
    wt = td / sub_id / "work"
    # 与 api_worktrees 同口径：目录 + .git 都存在才算有效 worktree
    if not wt.is_dir() or not (wt / ".git").exists():
        base["reason"] = "worktree 不存在（已清理或未保留；默认仅失败/阻断子任务保留现场）"
        return base
    rc, stat, err = _run_git(wt, ["diff", "HEAD", "--stat"])
    if rc != 0:
        base["reason"] = f"git diff --stat 失败: {err.strip()[:200]}"
        return base
    rc, status_out, err = _run_git(wt, ["status", "--short"])
    if rc != 0:
        base["reason"] = f"git status 失败: {err.strip()[:200]}"
        return base
    rc, diff, err = _run_git(wt, ["diff", "HEAD"])
    if rc != 0:
        base["reason"] = f"git diff 失败: {err.strip()[:200]}"
        return base
    truncated = len(diff) > MAX_DIFF_CHARS
    base.update({"available": True, "stat": stat, "status": status_out,
                 "diff": diff[:MAX_DIFF_CHARS], "diff_truncated": truncated})
    return base


# ── Bench 复核（🧪 Bench 页）：eval_suite/results_*.jsonl + 题目 YAML ──

# bench 批次文件名白名单：results_*.jsonl，防路径穿越
_BENCH_BATCH_RE = re.compile(r"^results_[A-Za-z0-9_.-]+\.jsonl$")
MAX_TASK_FILE_CHARS = 512 * 1024  # 任务产物文本截断上限（~512KB）
# 产物查看白名单：execution.log 在任务根目录，TASK.md/context.md 在 sub 目录下
_TASK_FILE_WHITELIST = ("TASK.md", "context.md", "execution.log")


def _eval_suite_dir() -> Path:
    """eval_suite 目录定位（优先 cwd、回退仓库根，经组合层便于测试 patch）。"""
    return Path(_root()._resolve_workspace_file("eval_suite"))


def api_bench_result_files() -> dict:
    """eval_suite/results_*.jsonl 批次列表（mtime 倒序），供 Bench 页批次下拉。"""
    base = _eval_suite_dir()
    items: list[dict[str, Any]] = []
    if base.is_dir():
        for p in base.glob("results_*.jsonl"):
            if not p.is_file() or not _BENCH_BATCH_RE.match(p.name):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            items.append({"name": p.name, "mtime": st.st_mtime, "size": st.st_size})
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"batches": items, "count": len(items)}


def _load_bench_task_defs(suites: list) -> Optional[dict]:
    """加载题目原文 YAML：eval_suite/<suite>_tasks/tasks/*.yaml，回退 eval_suite/tasks/*.yaml。

    yaml 是 dev 依赖，runtime 可能缺失：返回 None 表示降级（页面照常渲染，
    题目原文为空）。正常返回 dict：task_id → {task, difficulty, repo, verification}。
    """
    try:
        import yaml
    except ImportError:
        return None
    base = _eval_suite_dir()
    dirs = [base / f"{s}_tasks" / "tasks" for s in suites if s]
    dirs.append(base / "tasks")  # 老批次 fallback（与 tools/gen_bench_review_index.py 同目录）
    defs: dict[str, Any] = {}
    for d in dirs:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.yaml")):
            try:
                data = yaml.safe_load(f.read_text(encoding="utf-8"))
            except Exception:
                continue  # 坏 yaml 跳过，不阻断整个批次
            if not isinstance(data, dict) or not data.get("id"):
                continue
            defs.setdefault(str(data["id"]), {
                "task": data.get("task", "") or "",
                "difficulty": data.get("difficulty", "") or "",
                "repo": data.get("repo", "") or "",
                "verification": data.get("verification", []) or [],
            })
    return defs


def api_bench_review(batch: str) -> Optional[dict]:
    """单个 bench 批次的复核数据（🧪 Bench 页主体）。

    batch 为结果文件名（results_*.jsonl；白名单正则 + 解析后路径仍须在
    eval_suite 内，双重防穿越）；文件不存在返回 None（路由层 404）。
    臂 = worker_backend+model 分组；任务按结果中出现顺序，run 按臂+repeat 排序。
    """
    if not batch or not _BENCH_BATCH_RE.match(batch):
        return None
    base = _eval_suite_dir()
    path = (base / batch).resolve()
    if base.resolve() not in path.parents:
        return None
    if not path.is_file():
        return None
    records = [r for r in _read_jsonl(path) if isinstance(r, dict)]

    def _arm_label(r: dict) -> str:
        return f"{r.get('worker_backend') or '?'} / {r.get('model') or '?'}"

    # 臂汇总：按 worker_backend+model 分组
    arms_map: dict[str, dict[str, Any]] = {}
    for r in records:
        label = _arm_label(r)
        arm = arms_map.setdefault(label, {"label": label, "binary_pass": 0, "total": 0, "cost": 0.0})
        arm["total"] += 1
        if r.get("binary_pass"):
            arm["binary_pass"] += 1
        arm["cost"] += r.get("total_cost_usd") or 0
    arms = sorted(arms_map.values(), key=lambda a: a["label"])
    for a in arms:
        a["cost"] = round(a["cost"], 4)

    # 题目原文（yaml 缺失时 defs=None，页面降级显示空原文）
    suites: list[str] = []
    for r in records:
        s = r.get("suite")
        if s and s not in suites:
            suites.append(s)
    defs = _load_bench_task_defs(suites)

    # 任务：按结果中出现顺序组织，run 归属 task_id
    task_order: list[str] = []
    first_rec: dict[str, dict] = {}
    runs_by_task: dict[str, list] = {}
    for r in records:
        if not r.get("task_id"):
            continue
        tid = str(r["task_id"])
        if tid not in runs_by_task:
            task_order.append(tid)
            first_rec[tid] = r
            runs_by_task[tid] = []
        task_dir = r.get("task_dir") or ""
        runs_by_task[tid].append({
            "repeat": r.get("repeat"),
            "worker_backend": r.get("worker_backend") or "",
            "model": r.get("model") or "",
            "arm": _arm_label(r),
            "binary_pass": r.get("binary_pass"),
            "semantic_pass": r.get("semantic_pass"),
            "kill_reason": r.get("kill_reason") or "",
            "elapsed_sec": r.get("elapsed_sec"),
            "total_cost_usd": r.get("total_cost_usd"),
            "accepted_delivery": r.get("accepted_delivery"),
            "agent_task_id": Path(task_dir).name if task_dir else "",
            "task_dir_exists": bool(task_dir) and Path(task_dir).is_dir(),
        })
    tasks = []
    for tid in task_order:
        y = (defs or {}).get(tid, {})
        runs = sorted(runs_by_task[tid],
                      key=lambda x: (x["arm"], x["repeat"] if x["repeat"] is not None else 0))
        tasks.append({
            "task_id": tid,
            "difficulty": first_rec[tid].get("difficulty") or y.get("difficulty") or "",
            "task_text": y.get("task", ""),
            "verification": y.get("verification", []),
            "repo": y.get("repo", ""),
            "runs": runs,
        })
    return {"batch": batch, "yaml_available": defs is not None,
            "total_runs": len(records), "arms": arms, "tasks": tasks}


def api_task_file(task_id: str, sub_id: str, name: str) -> Optional[dict]:
    """任务产物文本查看：白名单 TASK.md/context.md/execution.log。

    execution.log 在任务根目录（sub_id 传 "-" 或空，忽略）；TASK.md/context.md
    在 sub 目录下。id 非法 / 任务不存在 / name 不在白名单 → None（路由层 404）；
    文件不存在 → available=False（非 404）。内容超 512KB 截断 + truncated 标记。
    """
    if name not in _TASK_FILE_WHITELIST:
        return None
    td = _task_dir(task_id)
    if td is None:
        return None
    if name == "execution.log":
        path = td / name
    else:
        if not _valid_sub_id(sub_id):
            return None
        path = td / sub_id / name
    base: dict[str, Any] = {"task_id": task_id, "subtask_id": sub_id, "name": name,
                            "available": False, "content": "", "truncated": False, "size": 0}
    if not path.is_file():
        return base
    try:
        size = path.stat().st_size
        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read(MAX_TASK_FILE_CHARS + 1)
    except OSError:
        return base
    truncated = len(content) > MAX_TASK_FILE_CHARS
    base.update({"available": True, "content": content[:MAX_TASK_FILE_CHARS],
                 "truncated": truncated, "size": size})
    return base


def api_delivery_diff(task_id: str) -> Optional[dict]:
    """交付分支 diff（Bench 页「交付 diff」）：git diff <base_commit>..<delivery_branch>。

    repo/base_commit/delivery_branch 取自 meta.json，缺任一 → available=False+reason
    （非 404）；仅 task 不存在 / id 非法返回 None。repo 为 meta.json 中的本地路径，
    只读 git diff（--stat + 全文，200KB 截断），风险可接受。
    """
    td = _task_dir(task_id)
    if td is None:
        return None
    base: dict[str, Any] = {"task_id": task_id, "available": False, "reason": "",
                            "repo": "", "base_commit": "", "delivery_branch": "",
                            "stat": "", "diff": "", "diff_truncated": False}
    meta = _task_meta(td)
    repo = str(meta.get("repo") or "")
    base_commit = str(meta.get("base_commit") or "")
    branch = str(meta.get("delivery_branch") or "")
    base.update({"repo": repo, "base_commit": base_commit, "delivery_branch": branch})
    if not (repo and base_commit and branch):
        base["reason"] = "meta.json 缺少 repo/base_commit/delivery_branch（非交付任务或旧格式）"
        return base
    repo_path = Path(repo)
    if not repo_path.is_dir():
        base["reason"] = f"repo 目录不存在: {repo}"
        return base
    rc, stat, err = _run_git(repo_path, ["diff", f"{base_commit}..{branch}", "--stat"])
    if rc != 0:
        base["reason"] = f"git diff --stat 失败: {err.strip()[:200]}"
        return base
    rc, diff, err = _run_git(repo_path, ["diff", f"{base_commit}..{branch}"])
    if rc != 0:
        base["reason"] = f"git diff 失败: {err.strip()[:200]}"
        return base
    truncated = len(diff) > MAX_DIFF_CHARS
    base.update({"available": True, "stat": stat,
                 "diff": diff[:MAX_DIFF_CHARS], "diff_truncated": truncated})
    return base


def api_audit(limit: int = 100) -> dict:
    """写操作审计记录（U6/R16 消费端）：web_audit.jsonl 尾部 limit 行倒序。"""
    path = _root().AGENT_GO_DIR / "web_audit.jsonl"
    if not path.exists():
        return {"records": [], "total": 0}
    try:
        lines = path.read_text(encoding="utf-8").strip().split("\n")
    except OSError:
        return {"records": [], "total": 0}
    records = []
    for line in reversed(lines[-limit:]):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return {"records": records, "total": len(lines)}


def api_decisions(limit: int = 100) -> dict:
    """决策历史（M6.3）：decision_log.jsonl 倒序读取。"""
    from .decision_log import list_decisions, decision_count
    return {"records": list_decisions(limit), "total": decision_count()}


_INSIGHT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _insights_dir() -> Path:
    d = _root().AGENT_GO_DIR / "insights"
    d.mkdir(parents=True, exist_ok=True)
    return d


def api_insights() -> dict:
    """洞察报告列表（M6.3）：~/.agent_go/insights/*.md。"""
    d = _insights_dir()
    items = []
    for p in sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        items.append({
            "name": p.stem,
            "mtime": mtime,
            "size": p.stat().st_size,
        })
    return {"reports": items}


def api_insight_report(name: str) -> Optional[dict]:
    """读取单个洞察报告内容。"""
    if not _INSIGHT_NAME_RE.match(name):
        return None
    p = _insights_dir() / f"{name}.md"
    if not p.exists() or not p.is_file():
        return None
    try:
        content = p.read_text(encoding="utf-8")
    except OSError:
        return None
    return {"name": name, "content": content}


def api_bench_batches() -> dict:
    """可选的 insight 生成目标批次（eval_suite/baselines 下含 manifest.json 的目录）。

    返回对象列表（前端下拉展示）：name/records/created_at。
    """
    base = Path.cwd() / "eval_suite" / "baselines"
    items: list[dict[str, Any]] = []
    if base.is_dir():
        for p in sorted(base.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_dir() and (p / "manifest.json").exists():
                try:
                    manifest = json.loads((p / "manifest.json").read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    manifest = {}
                items.append({
                    "name": p.name,
                    "records": manifest.get("record_count", 0),
                    "created_at": manifest.get("created_at", ""),
                })
    return {"batches": items, "count": len(items)}



def api_notes(task_id: str) -> Optional[dict]:
    """任务备注列表（M5.2 协作：多用户沟通）。追加式 notes.jsonl。"""
    td = _task_dir(task_id)
    if td is None:
        return None
    path = td / "notes.jsonl"
    notes = []
    if path.exists():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        notes.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            pass
    return {"task_id": task_id, "notes": notes}


def add_note(task_id: str, author: str, text: str) -> dict:
    """追加任务备注。author 取 web token 角色标识（admin/viewer），无 token 为 local。"""
    td = _task_dir(task_id)
    if td is None:
        raise ProfileError("task not found")
    text = (text or "").strip()
    if not text:
        raise ProfileError("备注内容不能为空")
    if len(text) > 2000:
        raise ProfileError("备注过长（≤2000 字符）")
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "author": author,
        "text": text,
    }
    try:
        with (td / "notes.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        raise ProfileError(f"备注写入失败: {e}") from e
    return rec


def api_config() -> dict:
    """只读展示用户配置（config.json + role_skill_map.json + 熔断器状态）。"""
    config = _root().load_config()
    sensitive_keys = ("api_key", "token")

    # 脱敏：api_key/token 字段一律隐藏（长 key 保留前后 4 字符便于辨认，
    # 短 key 完全遮蔽）；递归处理嵌套 dict 与 list
    def _mask(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {k: _mask(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [_mask(item, key) for item in value]
        if key in sensitive_keys and isinstance(value, str) and value:
            return value[:4] + "..." + value[-4:] if len(value) > 8 else "***"
        return value

    config = _mask(config)

    # role_skill_map
    rsmap_path = _root().CONFIG_PATH.parent / "role_skill_map.json"
    role_skill_map = _read_json(rsmap_path) if rsmap_path.exists() else None

    return {
        "config": config,
        "config_path": str(_root().CONFIG_PATH),
        "role_skill_map": role_skill_map,
        "role_skill_map_path": str(rsmap_path),
    }


def api_storage() -> dict:
    """磁盘占用分析：task 目录大小排行 + 孤儿目录（无 meta.json）检测。

    数据源：遍历 AGENT_GO_DIR。用于运维（748+ 任务累积监控）。
    """
    if not _root().AGENT_GO_DIR.exists():
        return {"total_size": 0, "total_size_mb": 0.0,
                "task_count": 0, "orphan_count": 0,
                "top_tasks": [], "orphans": []}

    def _dir_size(path: Path) -> int:
        total = 0
        for p in path.iterdir():
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
            elif p.is_dir():
                total += _dir_size(p)
        return total

    tasks = []
    orphans = []
    total = 0
    for d in _root().AGENT_GO_DIR.iterdir():
        if not d.is_dir() or not d.name.startswith(_TASK_PREFIX):
            continue
        try:
            size = _dir_size(d)
        except OSError:
            continue
        total += size
        has_meta = (d / "meta.json").exists()
        entry: dict[str, Any] = {"name": d.name, "size": size, "has_meta": has_meta}
        if has_meta:
            tasks.append(entry)
        else:
            orphans.append(entry)

    tasks.sort(key=lambda x: int(x["size"] or 0), reverse=True)
    total_mb = round(total / 1024 / 1024, 2)
    # M5.3 磁盘告警：超过阈值提示清理（规模化资源管理）
    alert = ""
    if total_mb > 5000:
        alert = (f"磁盘占用 {total_mb:.0f}MB 超过 5GB，建议 "
                 "`agent_go clean --older-than 7` 清理历史任务")
    elif orphans:
        alert = f"检测到 {len(orphans)} 个孤儿目录（无 meta.json），建议 `agent_go clean --orphans` 清理"
    return {
        "total_size": total,
        "total_size_mb": total_mb,
        "task_count": len(tasks),
        "orphan_count": len(orphans),
        "top_tasks": tasks[:20],  # 最大的 20 个
        "orphans": orphans,
        "alert": alert,
    }


# ═══════════════════════════════════════════════════════════════
# 阶段十六 UI 配套（task-list-2026-10-26 §UI 层配套评估）——只读展示面
# 知识 tab / 任务责任卡片 / 配置中心扩展 / 启动表单场景包下拉
# ═══════════════════════════════════════════════════════════════

KNOWLEDGE_TOP_N = 50  # 知识 tab problems 人读列表上限（按出现次数降序）


def api_knowledge(limit: int = KNOWLEDGE_TOP_N) -> dict:
    """知识 tab（T-B2/T-B5）：全局 Problem 人读列表 + 聚合 + wiki vault 提示。

    - 数据源 AGENT_GO_DIR/problems.jsonl（与 CLI `agent_go problems` 同源）；
      列表按 occurrence_count 降序取 top N，逐条带 is_expired / is_dormant
      徽标位（直接复用 problems.py 派生判定，不在展示层重复实现）。
    - wiki：配置 mcp_servers.wiki 存在时透出 vault 路径提示（vault_path 字段
      优先，缺省拼 command+args）；T-B5 未落地时 configured=False。
    - fail-open：problems 文件缺失/损坏 → 空列表；配置读取失败 → wiki 未接入。
    """
    from .problems import aggregate, is_expired, load as load_problems

    problems_path = _root().AGENT_GO_DIR / "problems.jsonl"
    problems = load_problems(problems_path)
    now = datetime.now()
    rows = []
    for p in sorted(problems, key=lambda x: -x.occurrence_count)[:max(1, limit)]:
        rows.append({
            "id": p.id,
            "failure_pattern": p.failure_pattern,
            "failure_class": p.failure_class,
            "status": p.status,
            "occurrence_count": p.occurrence_count,
            "owner": p.owner or "",
            "expires_at": p.expires_at or "",
            "stale_after_days": p.stale_after_days,
            "is_expired": is_expired(p, now),
            "is_dormant": p.is_dormant(now),
            "first_seen_at": p.first_seen_at,
            "last_seen_at": p.last_seen_at,
            "summary": p.summary,
            "resolution_summary": p.resolution_summary,
            "root_cause": p.root_cause,
        })
    wiki = {"configured": False, "hint": ""}
    try:
        server = (_root().load_config().get("mcp_servers") or {}).get("wiki")
        if isinstance(server, dict):
            wiki["configured"] = True
            vault = str(server.get("vault_path") or server.get("vault") or "").strip()
            if not vault:
                parts = [str(server.get("command") or "")]
                parts += [str(a) for a in (server.get("args") or []) if a]
                vault = " ".join(x for x in parts if x)
            wiki["hint"] = vault
    except Exception as exc:  # noqa: BLE001 - fail-open：配置面失败不阻断列表
        logger.debug("knowledge wiki hint resolve failed: %s", exc)
    return {
        "total": len(problems),
        "problems": rows,
        "aggregate": aggregate(problems, now),
        "wiki": wiki,
        "source_path": str(problems_path),
    }


def api_task_registry(task_id: str) -> Optional[dict]:
    """任务详情「责任」卡片（T-A2 / ADR-017）：agent_spawn 登记投影 + 链校验。

    仅 task 不存在 / id 非法返回 None（路由层 404）。无登记（P0 前旧任务，
    无 events.jsonl 或无 agent_spawn 事件）返回 registered=False（非 404），
    前端显示「P0 前任务无登记」。escalation_hops 把 "|" 分隔的升级路径拆成
    逐跳数组供逐条展示。
    """
    td = _task_dir(task_id)
    if td is None:
        return None
    from .responsibility_registry import load_registry, validate_chain

    entries = load_registry(td)
    violations = validate_chain(entries)
    items = []
    for e in entries:
        registry = e.get("registry") or {}
        path = str(registry.get("escalation_path") or "")
        items.append({
            "subtask_id": str(e.get("subtask_id") or ""),
            "backend": str(e.get("backend") or ""),
            "model": str(e.get("model") or ""),
            "ts": e.get("ts"),
            "contract": str(e.get("contract") or ""),
            "initiator": str(registry.get("initiator") or ""),
            "domain": str(registry.get("domain") or ""),
            "permission_ref": str(registry.get("permission_ref") or ""),
            "escalation_path": path,
            "escalation_hops": [h.strip() for h in path.split("|") if h.strip()],
        })
    return {
        "task_id": task_id,
        "registered": bool(items),
        "entries": items,
        "violations": violations,
        "chain_ok": not violations,
    }


def api_catalog() -> dict:
    """配置中心扩展 + 启动表单场景包下拉的只读目录（T-C6/T-C1/T-C5/T-B3）。

    四个数据源与 CLI 同源：agents.list_agent_types（角色卡）、triggers.load_rules
    （触发器规则，规则文件不存在 → 未配置=关闭）、config 的 mcp_servers/issues/
    verification.scanners（连接器目录，同 cli cmd_connectors）、packs.list_packs
    （场景包）。全部只读；任一数据源失败降级为空（fail-open，不阻断其他源）。
    """
    # 角色卡清单（list_agent_types：type/description/source）
    try:
        from .agents import list_agent_types
        agent_types = list_agent_types()
    except Exception as exc:  # noqa: BLE001
        logger.warning("catalog agent types 读取失败: %s", exc)
        agent_types = []
    # 触发器规则（只读展示；缺省=关闭）
    try:
        from . import triggers
        trigger_rows = [{
            "name": str(r.get("name") or ""),
            "type": str(r.get("type") or ""),
            "enabled": r.get("enabled") is not False,  # 缺省视为启用（与内核一致）
            "kanban_column": str(r.get("kanban_column") or ""),
        } for r in triggers.load_rules() if isinstance(r, dict)]
        triggers_configured = triggers.rules_path().exists()
    except Exception as exc:  # noqa: BLE001
        logger.warning("catalog triggers 读取失败: %s", exc)
        trigger_rows = []
        triggers_configured = False
    # 连接器目录（同 cli cmd_connectors 数据源；_ 前缀键为注释样例，跳过）
    try:
        config = _root().load_config()
    except Exception as exc:  # noqa: BLE001
        logger.warning("catalog config 读取失败: %s", exc)
        config = {}
    mcp = {k: v for k, v in (config.get("mcp_servers") or {}).items()
           if isinstance(v, dict) and not str(k).startswith("_")}
    issues = config.get("issues") or {}
    scanners = (config.get("verification") or {}).get("scanners") or []
    connectors = {
        "mcp_servers": [{
            "name": str(name),
            "enabled": bool(v.get("enabled", True)),
            "scope": str(v.get("scope") or "-"),
            "tools": [str(t) for t in (v.get("tool_filter") or [])],
        } for name, v in sorted(mcp.items())],
        "issues": {
            "platform": str(issues.get("platform", "github")),
            "enabled": bool(issues.get("enabled", False)),
        },
        "scanners": [{
            "name": str(s.get("name", "")),
            "blocking": bool(s.get("blocking", False)),
            "command": str(s.get("command", ""))[:80],
        } for s in scanners if isinstance(s, dict)],
    }
    # 场景包（启动表单下拉：name/version/source）
    try:
        from .packs import list_packs
        packs = list_packs()
    except Exception as exc:  # noqa: BLE001
        logger.warning("catalog packs 读取失败: %s", exc)
        packs = []
    return {
        "agent_types": agent_types,
        "triggers": {"configured": triggers_configured, "rules": trigger_rows},
        "connectors": connectors,
        "packs": packs,
    }
