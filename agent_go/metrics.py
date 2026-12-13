import subprocess
import json
from pathlib import Path
from typing import Any, Optional

__all__ = [
    "collect_timing", "collect_change_stats",
    "collect_merge_result", "extract_usage",
    "estimate_cost", "DEFAULT_PRICING", "aggregate_metering",
    "compute_frozen_metrics", "is_valid_metric_task",
    "compute_spec_mode_layers",
    "aggregate_failure_classes", "local_tco_usd",
    "compute_trust_metrics", "compute_blind_spot_hit_rate",
    "compute_post_delivery_rework", "compute_acceptance_metrics",
]

# local_model_cost 配置缓存（local_tco_usd 惰性加载一次）
_local_tco_loaded: bool = False
_local_tco_cost: dict = {}


def local_tco_usd(model: str) -> float:
    """本地模型 TCO 成本（每次调用估算）。

    读取优先级（P2.2 local_model_cost 迁入 ① registry）：
    1. ① registry：按 backend_model（真实后端模型名，metering actual_model）或
       id 匹配，返回该实体的 cost.tco_per_call
    2. fallback config.local_model_cost[model]（兼容现有，registry 未注册时）

    本地模型 metering cost_usd=0，直接进 $/pass 会让 gate 视为"免费"失真。
    配置后返回该模型每次调用的 TCO 估算成本（电费 + 硬件折旧）。未配置返回 0。

    共享函数：bench（_collect_result 聚合 metering）与 eval（analyze_cost）
    均调用，保证 metric-freeze/gate 的本地基线 $/pass 含 TCO。
    """
    # ① registry 优先（按真实后端模型名/id 匹配）
    try:
        from .models_registry import load_registry
        for entity in load_registry().values():
            if entity.cost.tco_per_call and (
                entity.backend_model == model or entity.id == model
            ):
                return float(entity.cost.tco_per_call)
    except Exception:
        pass

    # fallback：config.local_model_cost（兼容现有）
    global _local_tco_loaded, _local_tco_cost
    if not _local_tco_loaded:
        _local_tco_loaded = True
        try:
            from .config import load_config
            _local_tco_cost = load_config().get("local_model_cost", {}) or {}
        except Exception:
            _local_tco_cost = {}
    if not _local_tco_cost:
        return 0.0
    return float(_local_tco_cost.get(model, 0.0) or 0.0)


def is_valid_metric_task(record: dict[str, Any]) -> bool:
    """Return whether a record belongs in product KPI denominators.

    Explicitly invalid records and harness/user/system failures are excluded;
    model, verification, timeout, and delivery outcomes remain observable.
    """
    if record.get("valid_task") is False or record.get("excluded") is True:
        return False
    return record.get("failure_class") not in {
        "budget_abort", "infrastructure_failure", "user_cancelled", "system_error",
    }


def _spec_mode_layer(record: dict[str, Any]) -> str:
    """ADR-025 §2.8：按 `spec_mode` 分层，缺失/未知值一律归入非锚定层。"""
    return "anchored" if str(record.get("spec_mode") or "off") == "anchored" else "off"


def _anchor_gate_unknown(record: dict[str, Any]) -> bool:
    """门是否因 `unknown` 阻断（证据无法判定，既非成功也不是模型能力失败）。

    `finalize_delivery` 把门原因写入 `anchor_gate_reasons`；范围/交付证据类原因
    以 `scope_unknown`、`delivery_evidence_*` 表示。记录缺失时按非 unknown 处理，
    避免把旧数据整批算成 unknown。
    """
    reasons = record.get("anchor_gate_reasons")
    if not isinstance(reasons, list):
        return False
    for reason in reasons:
        text = str(reason or "")
        if text == "scope_unknown" or text.startswith("delivery_evidence_"):
            return True
    return False


def compute_spec_mode_layers(records: list[dict[str, Any]]) -> dict[str, Any]:
    """锚定 / 非锚定分层指标（ADR-025 §2.8 判定口径，不是建议）。

    分母各自独立：任何汇总数必须同时给出两层与各自 n，禁止跨层合并成一个比率。
    `unknown` 单列在 `anchor_evidence_unknown`，不计入成功，也不计入模型能力失败。
    """
    layers: dict[str, Any] = {}
    for layer in ("anchored", "off"):
        subset = [r for r in records if is_valid_metric_task(r) and _spec_mode_layer(r) == layer]
        accepted = sum(1 for r in subset if r.get("accepted_delivery") is True)
        unknown = sum(1 for r in subset if _anchor_gate_unknown(r))
        cost = sum(float(r.get("total_cost_usd") or 0.0) for r in subset)
        layers[layer] = {
            "n": len(subset),
            "accepted_delivery_count": accepted,
            # 分母为 0 时给 None：没有观测不等于 0%
            "accepted_delivery_rate": round(accepted / len(subset), 6) if subset else None,
            "anchor_evidence_unknown": unknown,
            "cost_usd": round(cost, 6),
            "cost_per_accepted_delivery_usd": round(cost / accepted, 6) if accepted else None,
        }
    layers["_note"] = "分层不可合并；n<10 只标注样本不足，不给趋势结论（ADR-025 §2.8 第 7 条）"
    return layers


def compute_frozen_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute the M0-6 product and diagnostic metrics deterministically.

    Rates are decimals in [0, 1].  Empty denominators return ``None`` rather
    than zero so "no observations" cannot be confused with failure.
    """
    valid = [r for r in records if is_valid_metric_task(r)]
    excluded = [r for r in records if not is_valid_metric_task(r)]
    valid_count = len(valid)
    accepted_count = sum(1 for r in valid if r.get("accepted_delivery") is True)
    valid_cost = sum(float(r.get("total_cost_usd") or 0.0) for r in valid)

    def rate(numerator: int, denominator: int) -> Optional[float]:
        return round(numerator / denominator, 6) if denominator else None

    failure_summary = aggregate_failure_classes(records)
    failure_counts = failure_summary["failure_class_counts"]
    exclusion_reasons = failure_summary["excluded_reasons"]

    retries = sum(1 for r in valid if (r.get("total_retries") or 0) > 0)
    first_pass = sum(
        1 for r in valid
        if r.get("binary_pass") is True and (r.get("total_retries") or 0) == 0
    )
    timeout_count = sum(1 for r in valid if r.get("failure_class") == "timeout")
    delivery_failure_count = sum(1 for r in valid if r.get("failure_class") == "delivery_failure")
    pr_created_count = sum(1 for r in valid if r.get("pr_created") is True)
    accepted_elapsed = [float(r.get("elapsed_sec") or 0.0) for r in valid if r.get("accepted_delivery") is True]
    human_minutes = sum(float(r.get("human_intervention_minutes") or 0.0) for r in valid)
    diagnostic_pass = sum(float(r.get("pass_rate") or 0.0) for r in valid)

    return {
        "valid_task_count": valid_count,
        "excluded_task_count": len(excluded),
        "excluded_reasons": exclusion_reasons,
        "failure_class_counts": failure_counts,
        "failure_class_summary": failure_summary,
        "accepted_delivery_count": accepted_count,
        "accepted_delivery_rate": rate(accepted_count, valid_count),
        "valid_cost_usd": round(valid_cost, 6),
        "cost_per_accepted_delivery_usd": round(valid_cost / accepted_count, 6) if accepted_count else None,
        "first_pass_rate": rate(first_pass, valid_count),
        "time_to_accepted_delivery_sec": (
            round(sum(accepted_elapsed) / len(accepted_elapsed), 6) if accepted_elapsed else None
        ),
        "human_intervention_minutes": round(human_minutes, 6),
        "timeout_rate": rate(timeout_count, valid_count),
        "retry_rate": rate(retries, valid_count),
        "delivery_failure_rate": rate(delivery_failure_count, valid_count),
        "pr_creation_rate": rate(pr_created_count, valid_count),
        # Diagnostic only: compare within identical suite + source_batch.
        "pass_rate_diagnostic": rate(1, valid_count) if valid_count == 0 else round(diagnostic_pass / valid_count, 6),
        "dollar_per_pass_diagnostic_usd": round(valid_cost / diagnostic_pass, 6) if diagnostic_pass else None,
    }


def aggregate_failure_classes(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate failure classes without collapsing operational failures.

    Product metrics count timeout as a failure. Timed-out records are also
    marked right-censored for cost-baseline analysis; cleanup races are kept
    separate and never counted as timeout failures.
    """
    from .failure import FAILURE_CLASSES, failure_policy

    counts = {failure_class: 0 for failure_class in sorted(FAILURE_CLASSES)}
    costs = {failure_class: 0.0 for failure_class in sorted(FAILURE_CLASSES)}
    excluded_reasons: dict[str, int] = {}
    unclassified = 0
    valid_count = 0
    excluded_count = 0
    timeout_failure_count = 0
    timeout_right_censored_count = 0
    timeout_cleanup_race_count = 0

    for record in records:
        failure_class = record.get("failure_class")
        if failure_class in counts:
            counts[failure_class] += 1
            costs[failure_class] += float(record.get("total_cost_usd") or 0.0)
        else:
            unclassified += 1
        if is_valid_metric_task(record):
            valid_count += 1
        else:
            excluded_count += 1
            reason = failure_class or "invalid_task"
            excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1

        timed_out = bool(record.get("timed_out"))
        cleanup_race = record.get("kill_reason") == "cleanup_race"
        if cleanup_race:
            timeout_cleanup_race_count += 1
        if failure_class == "timeout" and not cleanup_race:
            timeout_failure_count += 1
        if timed_out and not cleanup_race:
            timeout_right_censored_count += 1

    capability_failure_count = sum(
        counts[failure_class]
        for failure_class in counts
        if failure_policy(failure_class)["capability_failure"]
    )
    return {
        "failure_class_counts": counts,
        "failure_class_cost_usd": {key: round(value, 6) for key, value in costs.items()},
        "valid_task_count": valid_count,
        "excluded_task_count": excluded_count,
        "excluded_reasons": excluded_reasons,
        "unclassified_count": unclassified,
        "capability_failure_count": capability_failure_count,
        "timeout_disposition": {
            "product_semantics": "failure",
            "timeout_failure_count": timeout_failure_count,
            "right_censored_for_cost_baseline_count": timeout_right_censored_count,
            "cleanup_race_count": timeout_cleanup_race_count,
        },
    }

def collect_timing(worktree_create_ms: float, merge_upstream_ms: float, claude_execute_ms: float,
                   verification_ms: float, git_commit_ms: float) -> dict[str, float]:
    return {
        "worktree_create_ms": round(worktree_create_ms),
        "merge_upstream_ms": round(merge_upstream_ms),
        "claude_execute_ms": round(claude_execute_ms),
        "verification_ms": round(verification_ms),
        "git_commit_ms": round(git_commit_ms),
    }


def collect_change_stats(worktree_path: Path) -> dict[str, Any]:
    insertions = 0
    deletions = 0
    actual_files = []

    numstat = subprocess.run(
        ["git", "diff", "--numstat", "HEAD"],
        cwd=str(worktree_path), capture_output=True, text=True
    )
    for line in numstat.stdout.strip().split("\n"):
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) >= 3:
            insertions += int(parts[0]) if parts[0] != "-" else 0
            deletions += int(parts[1]) if parts[1] != "-" else 0
            actual_files.append(parts[2])

    status_result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(worktree_path), capture_output=True, text=True
    )
    new_files = 0
    for line in status_result.stdout.strip().split("\n"):
        if line.startswith("??"):
            new_files += 1
            filename = line[3:]
            if filename not in actual_files:
                actual_files.append(filename)

    return {
        "files_changed": len(actual_files),
        "insertions": insertions,
        "deletions": deletions,
        "new_files": new_files,
        "modified_files": len(actual_files) - new_files,
        "actual_files": actual_files,
    }


def collect_merge_result(upstream_id: str, success: bool, conflict_files: Optional[list[str]] = None) -> dict[str, Any]:
    result: dict[str, Any] = {"upstream": upstream_id, "status": "success" if success else "conflict"}
    if conflict_files:
        result["conflict_files"] = conflict_files
    return result


def extract_usage(api_response: dict[str, Any], provider: str, model: str) -> dict[str, Any]:
    usage = api_response.get("usage", {})
    return {
        "prompt_tokens": usage.get("input_tokens", 0),
        "completion_tokens": usage.get("output_tokens", 0),
        "model": model,
        "provider": provider,
    }


# ═══════════════════════════════════════════════════════════════
# Cost Estimation
# ═══════════════════════════════════════════════════════════════

# 定价表：每百万 token 的价格（input, output），单位美元
# 来源：各 provider 官方定价页，2026-07 采集
DEFAULT_PRICING: dict[tuple[str, str], tuple[float, float]] = {
    # Anthropic
    ("anthropic", "claude-sonnet-4-20250514"):     (3.0, 15.0),
    ("anthropic", "claude-haiku-4-5-20251001"):    (0.80, 4.0),
    ("anthropic", "claude-opus-4-20250514"):        (15.0, 75.0),
    # OpenAI
    ("openai", "gpt-4o"):                           (2.50, 10.0),
    ("openai", "gpt-4o-mini"):                      (0.15, 0.60),
    # DeepSeek（deepseek-chat/reasoner 已于 2026-07-24 弃用，由 v4-flash 替代）
    ("deepseek", "deepseek-v4-flash"):              (0.14, 0.28),
    ("deepseek", "deepseek-v4-pro"):                (0.435, 0.87),
    ("deepseek", "deepseek-chat"):                  (0.27, 1.10),   # 已弃用，保留向后兼容
    ("deepseek", "deepseek-reasoner"):              (0.55, 2.19),   # 已弃用，保留向后兼容
    # DeepSeek 经代理 OpenAI 端点（provider=openai 时 provider 对齐，避免查不到 → 0）
    ("openai", "deepseek-v4-flash"):                (0.14, 0.28),
    ("openai", "deepseek-v4-pro"):                  (0.435, 0.87),
    # 智谱 GLM-5.3（anthropic 兼容直连，2026-08 官方 ¥4.2/¥16.8 ≈ $0.6/$2.4）
    ("anthropic", "glm-5.3"):                       (0.60, 2.40),
    ("zhipu", "glm-5.3"):                           (0.60, 2.40),
    # GLM-5.3-Flash（z.ai 标准价，与 pricing.py 对齐）。缺此条会让 agent_loop 臂
    # total_cost_usd=0，进而命中 bench 的 (total_cost==0) 分支被误标 kill_reason=infra
    ("anthropic", "glm-5.3-flash"):                 (0.15, 0.50),
    ("zhipu", "glm-5.3-flash"):                     (0.15, 0.50),
    # 月之暗面 Kimi K3 / kimi-for-coding（anthropic 兼容直连，$3/$15）
    ("anthropic", "kimi-for-coding"):               (3.0, 15.0),
    ("anthropic", "k3"):                            (3.0, 15.0),
    ("moonshot", "kimi-for-coding"):                (3.0, 15.0),
    ("moonshot", "k3"):                             (3.0, 15.0),
    # 本地模型 — 成本为 0
    ("custom", "*"):                                 (0.0, 0.0),
}


def estimate_cost(provider: str, model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """估算 API 调用成本（美元）。

    按 provider + model 查找定价表，计算 input + output token 的总成本。
    未匹配的 provider/model 组合返回 0（不阻塞流程）。

    Args:
        provider: "anthropic" | "openai" | "deepseek" | "custom"
        model: 具体模型名
        prompt_tokens: 输入 token 数
        completion_tokens: 输出 token 数

    Returns:
        估算成本（美元）
    """
    key = (provider, model)
    wildcard = (provider, "*")
    prices = DEFAULT_PRICING.get(key) or DEFAULT_PRICING.get(wildcard, (0, 0))
    input_cost = (prompt_tokens / 1_000_000) * prices[0]
    output_cost = (completion_tokens / 1_000_000) * prices[1]
    return input_cost + output_cost


def aggregate_metering(metering_path: Path) -> dict[str, Any]:
    """汇总 metering.jsonl，返回总 token / 总成本 / 总延迟。

    返回:
        {
            "total_calls": int,
            "prompt_tokens": int,
            "completion_tokens": int,
            "total_tokens": int,
            "cost_usd": float,
            "latency_ms": float,
            "by_role": {role: {"calls": int, "cost_usd": float}},
        }
    """
    totals: dict[str, Any] = {
        "total_calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "latency_ms": 0.0,
        "by_role": {},
    }
    if not metering_path.exists():
        return totals

    try:
        for line in metering_path.read_text(encoding="utf-8").strip().split("\n"):
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            totals["total_calls"] += 1
            pt = int(event.get("prompt_tokens", 0) or 0)
            ct = int(event.get("completion_tokens", 0) or 0)
            totals["prompt_tokens"] += pt
            totals["completion_tokens"] += ct
            totals["total_tokens"] += pt + ct
            totals["cost_usd"] += float(event.get("cost_usd", 0.0) or 0.0)
            totals["latency_ms"] += float(event.get("latency_ms", 0.0) or 0.0)

            role = str(event.get("role", "unknown"))
            if role not in totals["by_role"]:
                totals["by_role"][role] = {"calls": 0, "cost_usd": 0.0}
            totals["by_role"][role]["calls"] += 1
            totals["by_role"][role]["cost_usd"] += float(event.get("cost_usd", 0.0) or 0.0)
    except OSError:
        pass

    totals["cost_usd"] = round(totals["cost_usd"], 6)
    totals["latency_ms"] = round(totals["latency_ms"], 2)
    for role in totals["by_role"]:
        totals["by_role"][role]["cost_usd"] = round(totals["by_role"][role]["cost_usd"], 6)
    return totals


# K12 阈值（PRD §办公能力扩展）：MCP 工具调用成功率 ≥95%
MCP_TOOL_SUCCESS_THRESHOLD = 0.95


def compute_mcp_tool_success_rate(events: list[dict], exclude_user_config_errors: bool = True) -> dict[str, Any]:
    """K12：MCP 工具调用成功率（PRD ≥95%，排除用户配置错误）。

    Args:
        events: 工具派发结果事件列表，每项形如
            {"tool": "mcp__server__tool", "success": bool,
             "error_type": "server_error" | "user_config_error" | "timeout" | "other" | None}
            - user_config_error：工具未注册 / MCP 服务器未配置（用户环境问题，不计模型/agent 成败）
        exclude_user_config_errors: True（默认）时把 user_config_error 从分子分母都排除

    Returns:
        {"total": len(events), "denominator": n(计入分母数), "successes": k,
         "success_rate": 0-1 或 None(无计入事件), "excluded_user_config": int,
         "passes_threshold": bool(rate ≥ 0.95)}
    """
    if not events:
        return {"total": 0, "denominator": 0, "successes": 0,
                "success_rate": None, "excluded_user_config": 0,
                "passes_threshold": False}
    included = [e for e in events
                if not (exclude_user_config_errors and e.get("error_type") == "user_config_error")]
    n = len(included)
    k = sum(1 for e in included if e.get("success"))
    # 排除后无计入事件 → rate None（无数据可判，不过阈值）
    rate = round(k / n, 4) if n else None
    return {
        "total": len(events),
        "denominator": n,
        "successes": k,
        "success_rate": rate,
        "excluded_user_config": len(events) - n,
        "passes_threshold": bool(rate is not None and rate >= MCP_TOOL_SUCCESS_THRESHOLD),
    }


def _files_from_diff_stat(summary: str) -> list[str]:
    """从 diff --stat 文本解析文件列表（与 executor._extract_files_changed 同规则，
    此处重实现以避免 metrics ← executor 反向依赖）。"""
    import re
    files: list[str] = []
    for line in (summary or "").split("\n"):
        m = re.match(r"^\s*(\S+?)\s+\|", line)
        if m:
            files.append(m.group(1))
    return files


# 交付后返工统计的交付态集合
_REWORK_OK_STATES = ("completed", "DELIVERY_READY", "ACCEPTED_DELIVERY")


def _task_dir_ts(name: str) -> Optional[float]:
    """从任务目录名解析时间戳（task-YYYYMMDD-HHMMSS-...）→ epoch。

    解析失败返回 None（调用方回退到 meta.json mtime）。
    """
    import re as _re
    _m = _re.match(r"task-(\d{8})-(\d{6})", name)
    if not _m:
        return None
    try:
        from datetime import datetime as _dt
        return _dt.strptime(_m.group(1) + _m.group(2), "%Y%m%d%H%M%S").timestamp()
    except ValueError:
        return None


def select_recent_task_dirs(task_dirs: list[Path], window: Optional[int] = 30) -> list[Path]:
    """按任务时间戳取最近的 window 个任务目录（D-0「最近 N 个真实任务」窗口口径）。

    排序键：目录名时间戳（task-YYYYMMDD-HHMMSS）> meta.json mtime > 0（无法解析排最旧）。
    window None/<=0 表示不限（返回全量，仍按时间升序排，便于下游一致顺序）。
    """
    if window is None or window <= 0:
        return task_dirs
    def _key(td: Path) -> float:
        ts = _task_dir_ts(td.name)
        if ts is not None:
            return ts
        try:
            return (td / "meta.json").stat().st_mtime
        except OSError:
            return 0.0
    ordered = sorted(task_dirs, key=_key)
    return ordered[-window:]


def _delivery_anchor(meta: dict, td: Path, meta_path: Path) -> tuple[str, Optional[float]]:
    """交付锚点：(anchor_commit, anchor_ts)。

    锚点优先级：meta.explicit_merge_commit（显式交付 merge，精确）> 任务目录名
    时间戳（task-YYYYMMDD-HHMMSS，任务创建时刻；agent 工作在 agent_go/* 分支不进
    target 分支 log，故创建时刻起算安全）> meta.json mtime（兜底，注意元数据
    迁移会刷新 mtime）。anchor_ts 无法确定时返回 (anchor_commit, None)。
    """
    anchor_commit = str(meta.get("explicit_merge_commit") or "")
    anchor_ts: Optional[float] = None
    if anchor_commit:
        repo_str = str(meta.get("repo", "") or meta.get("repo_path", ""))
        try:
            ct = subprocess.run(
                ["git", "show", "-s", "--format=%ct", anchor_commit],
                cwd=repo_str, capture_output=True, text=True, timeout=10)
            if ct.returncode == 0 and ct.stdout.strip().isdigit():
                anchor_ts = float(ct.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
    if anchor_ts is None:
        anchor_ts = _task_dir_ts(td.name)
    if anchor_ts is None:
        try:
            anchor_ts = meta_path.stat().st_mtime
        except OSError:
            anchor_ts = None
    return anchor_commit, anchor_ts


def _post_delivery_touches(repo_str: str, target: str, task_id: str,
                           anchor_commit: str, anchor_ts: float,
                           files: list[str]) -> Optional[list[str]]:
    """锚点后 target 分支上触碰 files 的后续 commit 列表（newest → oldest）。

    排除锚点自身、排除 agent 自身 commit（双信号：消息含 task_id，或消息含
    ``agent_go:`` 固定标记——delivery 聚合 merge「agent_go: merge subtask …」/
    本地交付 merge「agent_go: local delivery of …」均带此前缀，收紧前
    其他 agent_go 任务的交付 merge 会误计人工返工）；近似锚点（无
    explicit merge commit）时丢弃最旧一个触碰 commit（视为交付 merge 本身，
    可能高估防护）。git 命令失败返回 None（fail-open，由调用方决定剔除或挂起）。
    """
    try:
        log = subprocess.run(
            ["git", "log", target, f"--since={int(anchor_ts)}",
             "--format=%H%x00%s", "--"] + files,
            cwd=repo_str, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if log.returncode != 0:
        return None
    commits = []
    for line in log.stdout.strip().split("\n"):
        if not line.strip():
            continue
        sha, _, subject = line.partition("\x00")
        if sha == anchor_commit or task_id in subject or "agent_go:" in subject:
            continue
        commits.append(sha)
    if not anchor_commit and commits:
        # 近似锚点：最旧一个触碰 commit 视为交付 merge 本身
        commits = commits[:-1]
    return commits


def compute_post_delivery_rework(task_dirs: list[Path],
                                 window_days: int = 14,
                                 now: Optional[float] = None,
                                 recent_window: Optional[int] = 30,
                                 judgment_window_days: Optional[int] = None) -> dict[str, Any]:
    """交付后返工率（#49 审查后修改率的自动信号，「审查行为入流」口径改造）。

    动机：显式 review 决策（review.json）长期无数据——人工审查实际发生在
    agent_go 之外（IDE / PR / 直接改代码）。本指标不承认 review 工作流，
    直接测量终局行为：交付的文件在观察窗口内是否又被目标分支上的
    后续 commit 修改（= 交付物被返工，即「审查后修改」的现实代理）。

    口径：
    - 分母：状态 ∈ {completed, DELIVERY_READY, ACCEPTED_DELIVERY}、repo 可访问、
      有可解析交付文件、且锚点时刻已满 window_days 观察期的任务。
    - 锚点：meta.explicit_merge_commit（显式交付 merge，精确）> 任务目录名时间戳
      （task-YYYYMMDD-HHMMSS，任务创建时刻；agent 工作在 agent_go/* 分支不进
      target 分支 log，故创建时刻起算安全）> meta.json mtime（兜底，注意元数据
      迁移会刷新 mtime）。显式锚点时锚点 commit 之后的任何触碰 commit 都计返工；
      近似锚点时丢弃最旧一个触碰 commit（视为交付 merge 本身，可能高估防护）。
    - 分子：分母任务中，交付文件在 (锚点, 锚点+window] 内被 target/base 分支上的
      后续 commit（排除锚点自身、排除 agent 自身 commit）修改。

    盲区漏报率（recall 维度，2026-08-29）：返工任务中「交付时三类预测性盲区
    标注（wa/inc/uac）全空」的比例——警报该响没响。注意口径：分母是返工任务
    （已知出问题）而非全部任务，测的是「返工时盲区系统是否给出过预警」。

    判定时间窗（judgment_window_days，2026-08-29 口径修正）：同
    compute_blind_spot_hit_rate——按任务目录名时间戳筛「创建 ≥ now -
    judgment_window_days」（建议 2×window_days+7），解析失败保留（fail-open）；
    None = 不限。个数窗 recent_window 之上的叠加筛选。

    fail-open：git 命令失败/仓库已删的任务不进分母。

    Returns:
        {"post_delivery_rework_rate": float|None, "rework_eligible_tasks": int,
         "reworked_tasks": int, "window_days": int,
         "blind_spot_miss_rate": float|None, "reworked_without_annotation": int,
         "reworked": [{"task_id", "commits", "annotated"}]}
    """
    import time as _time

    now = now if now is not None else _time.time()
    task_dirs = select_recent_task_dirs(task_dirs, recent_window)
    eligible = 0
    reworked = 0
    reworked_unannotated = 0
    reworked_list: list[dict] = []
    for td in task_dirs:
        if judgment_window_days:
            _ts = _task_dir_ts(td.name)
            if _ts is not None and now - _ts > judgment_window_days * 86400:
                continue
        meta_path = td / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get("status") not in _REWORK_OK_STATES:
            continue
        repo_str = str(meta.get("repo", "") or meta.get("repo_path", ""))
        if not repo_str or not (Path(repo_str) / ".git").exists():
            continue
        files: list[str] = []
        for r in meta.get("results") or []:
            if isinstance(r, dict):
                files.extend(_files_from_diff_stat(str(r.get("summary", ""))))
        # 去重、防御性过滤（限长防命令行过长）
        files = sorted({f for f in files if f and not f.startswith("/")})[:50]
        if not files:
            continue

        anchor_commit, anchor_ts = _delivery_anchor(meta, td, meta_path)
        if anchor_ts is None:
            continue
        if now - anchor_ts < window_days * 86400:
            continue  # 观察期不足
        eligible += 1

        target = str(meta.get("target_branch") or meta.get("base_branch") or "HEAD")
        task_id = str(meta.get("task_id") or td.name)
        blind = meta.get("blind_spots") or {}
        annotated = isinstance(blind, dict) and any(
            blind.get(k) for k in
            ("weakly_anchored_subtasks", "inconclusive_evaluations",
             "uncovered_acceptance_ids"))
        commits = _post_delivery_touches(
            repo_str, target, task_id, anchor_commit, anchor_ts, files)
        if commits is None:
            continue
        if commits:
            reworked += 1
            if not annotated:
                reworked_unannotated += 1
            reworked_list.append({"task_id": task_id, "commits": len(commits),
                                  "annotated": annotated})

    return {
        "post_delivery_rework_rate": round(reworked / eligible, 4) if eligible else None,
        "rework_eligible_tasks": eligible,
        "reworked_tasks": reworked,
        "window_days": window_days,
        "blind_spot_miss_rate": round(reworked_unannotated / reworked, 4) if reworked else None,
        "reworked_without_annotation": reworked_unannotated,
        "reworked": reworked_list[:20],
    }


_ATTRIBUTION_FILE = "blind_spot_attribution.json"
_ATTRIB_SIGS = ("weakly_anchored_subtasks", "inconclusive_evaluations",
                "uncovered_acceptance_ids")


def _load_attributions(td: Path) -> dict:
    """加载人工盲区归因注记（trust --annotate 写入，文件协议）。

    结构：{"items": {"<sig>:<key>": {"attribution": ..., "note": ..., "ts": ...}},
           "task_level": {"attribution": "missed", ...} | None}
    attribution ∈ confirmed（确认命中）/ false-hit（假阳性改判未命中）/
    false-clear（假阴性改判命中）/ missed（任务级漏报，仅 task_level）。
    容错：文件不存在/损坏 → 空 dict（注记是增强，不是依赖）。
    """
    p = td / _ATTRIBUTION_FILE
    if not p.exists():
        return {"items": {}, "task_level": None}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"items": {}, "task_level": None}
    if not isinstance(data, dict):
        return {"items": {}, "task_level": None}
    return {
        "items": data.get("items") if isinstance(data.get("items"), dict) else {},
        "task_level": data.get("task_level") if isinstance(data.get("task_level"), dict) else None,
    }


def write_attribution(td: Path, item: str, attribution: str,
                      note: str = "") -> tuple[bool, str]:
    """写入一条人工盲区归因注记（CLI 向导 / 单发 / Web 端点共用）。

    item 非空 → 项级（sig:key，attribution ∈ confirmed/false-hit/false-clear）；
    item 空 → 任务级（attribution 必须 missed）。同目标重复写入覆盖。
    Returns: (ok, message)。
    """
    if item:
        if attribution == "missed":
            return False, "missed 仅用于任务级注记（item 留空）"
        sig = item.partition(":")[0]
        if sig not in _ATTRIB_SIGS:
            return False, f"item 信号名非法: {sig}（合法: {'/'.join(_ATTRIB_SIGS)}）"
    elif attribution != "missed":
        return False, "任务级注记仅支持 missed（漏报）"
    import time as _time
    entry = {"attribution": attribution, "note": note[:200], "ts": _time.time()}
    path = td / _ATTRIBUTION_FILE
    data: dict = {"items": {}, "task_level": None}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = {
                    "items": loaded.get("items") if isinstance(loaded.get("items"), dict) else {},
                    "task_level": loaded.get("task_level") if isinstance(loaded.get("task_level"), dict) else None,
                }
        except (OSError, json.JSONDecodeError):
            pass
    if item:
        data["items"][item] = entry
    else:
        data["task_level"] = entry
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as e:
        return False, f"写入失败: {e}"
    return True, f"已注记 [{item or '任务级'}] → {attribution}" + (f"（{note[:60]}）" if note else "")


def compute_blind_spot_hit_rate(task_dirs: list[Path],
                                window_days: int = 14,
                                now: Optional[float] = None,
                                judgment_window_days: Optional[int] = None) -> dict[str, Any]:
    """盲区命中率：盲区标注项最终真出问题的比例（#49 放行门第三指标）。

    两级命中证据（ISSUE-54 口径改造，2026-08-29）：

    ① 即时终局证据（标注产生在 pipeline 收尾，当场可判）：
      - weakly_anchored_subtasks 项：该子任务最终 failed，或任务 review 被
        rejected / changes_requested。
      - inconclusive_evaluations 项：同上（评估不确定 → 后来真失败/被拒）。
      - uncovered_acceptance_ids 项：任务未 completed，或 goal_adherence.level == "low"
        （M4 回溯判定「执行全过但漏验收」），或 review 被拒。

    ② 交付后观察证据（复用 compute_post_delivery_rework 信号通道）：交付锚点后
      window_days 内，该标注项关联的交付文件被 target 分支上的人工 commit
      （排除 agent 自身）再次修改 → 盲区真兑现为返工，计命中。
      wa/inc 项关联文件 = 被标注子任务的 diff 文件（解析不出时回退任务级全集）；
      uac 项关联文件 = 任务级交付文件全集。

    判定口径（ISSUE-54 口径改造 + 死挂起终态化，2026-08-29）：
    - 命中：即时终局证据，或交付后 14d 窗口内关联文件被人工 commit 再改。
    - 未命中：窗口已满且无返工证据。
    - pending（挂起，不进分母）：repo 可达、有关联文件、无即时证据但观察期
      未满——「尚未出问题」≠「不出问题」。
    - N/A（不可观察，整项排除出 items）：repo 不可达（目标仓库已删，bench/
      smoke 临时目录的常见终局）或关联文件全集为空（no_changes/空 diffstat）。
      这类项时间无法给出答案，永久挂起只会稀释观察——如实排除并单独计数。
    命中率 = hits / (items - pending)，分母为「已具备判定条件」的标注项。

    判定时间窗（judgment_window_days，2026-08-29 口径修正）：判定类指标
    需要任务走完 window_days 观察期，「最近 N 个任务」滚动窗会把观察期内
    任务滚出视野（judged 样本永远出不来）。启用时按任务目录名时间戳筛
    「创建 ≥ now - judgment_window_days」，建议 2×window_days+7（覆盖完整
    判定周期 + 近期信号）；目录名解析失败的任务保留（fail-open）。
    None = 不限（兼容旧口径）。

    人工注记优先（2026-08-29，追溯闭环）：项级注记（confirmed/false-hit/
    false-clear）覆盖自动判定——人工结论即时判定，不等观察期；任务级 missed
    注记单独计数（漏报人工证据，进 miss 维度展示）。

    分母排除两类：unattributed_failures（本身已是失败，是「问题」而非「预测」）、
    baseline_dirty（环境标志位，非可命中的标注项）。

    Returns:
        {"blind_spot_hit_rate": float|None, "blind_spot_items": int,
         "blind_spot_hits": int, "blind_spot_judged": int,
         "blind_spot_pending": int, "blind_spot_na": int, "window_days": int,
         "attributed_items": int, "attributed_hits": int,
         "task_miss_attributed": int,
         "by_signal": {signal: {"items": n, "hits": m, "pending": p, "na": q}}}
    """
    import time as _time

    now = now if now is not None else _time.time()
    by_signal: dict[str, dict[str, int]] = {
        "weakly_anchored_subtasks": {"items": 0, "hits": 0, "pending": 0, "na": 0},
        "inconclusive_evaluations": {"items": 0, "hits": 0, "pending": 0, "na": 0},
        "uncovered_acceptance_ids": {"items": 0, "hits": 0, "pending": 0, "na": 0},
    }
    attributed_items = 0
    by_evidence: dict[str, int] = {"immediate": 0, "observed": 0, "attributed": 0}
    attributed_hits = 0
    task_miss_attributed = 0
    for td in task_dirs:
        if judgment_window_days:
            _ts = _task_dir_ts(td.name)
            if _ts is not None and now - _ts > judgment_window_days * 86400:
                continue
        meta_path = td / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        blind = meta.get("blind_spots") or {}
        attrib = _load_attributions(td)
        item_attribs = attrib.get("items") or {}
        if isinstance(attrib.get("task_level"), dict) and \
                attrib["task_level"].get("attribution") == "missed":
            task_miss_attributed += 1
        if not isinstance(blind, dict) or not any(
                blind.get(k) for k in by_signal):
            continue
        results = meta.get("results") or []
        failed_ids = {
            str(r.get("subtask_id")) for r in results
            if isinstance(r, dict) and r.get("status") == "failed" and r.get("subtask_id")
        }
        review_bad = False
        review_path = td / "review.json"
        if review_path.exists():
            try:
                decision = (json.loads(review_path.read_text(encoding="utf-8")) or {}).get("decision", "")
                review_bad = decision in ("rejected", "changes_requested")
            except (OSError, json.JSONDecodeError):
                pass
        # 任务级「出问题」：终局状态非交付/完成类（缺失状态保守不计）
        _ok_states = {"completed", "ACCEPTED_DELIVERY", "DELIVERY_READY"}
        task_not_completed = bool(meta.get("status")) and meta.get("status") not in _ok_states
        goal_low = (meta.get("goal_adherence") or {}).get("level") == "low"

        # 交付后观察证据的惰性准备：只有存在「无即时证据」的标注项时才解析
        # 文件集/锚点/git（git log 有成本，且大多数任务的标注会挂起到观察期满）
        files_by_subtask: dict[str, list[str]] = {}
        task_files: list[str] = []
        for r in results:
            if not isinstance(r, dict):
                continue
            r_files = _files_from_diff_stat(str(r.get("summary", "")))
            if r.get("subtask_id"):
                files_by_subtask[str(r["subtask_id"])] = r_files
            task_files.extend(r_files)
        task_files = sorted({f for f in task_files if f and not f.startswith("/")})[:50]

        anchor_commit: str = ""
        anchor_ts: Optional[float] = None
        window_open: Optional[bool] = None  # None=未计算
        repo_str = str(meta.get("repo", "") or meta.get("repo_path", ""))
        repo_ok = bool(repo_str and (Path(repo_str) / ".git").exists())
        target = str(meta.get("target_branch") or meta.get("base_branch") or "HEAD")
        task_id = str(meta.get("task_id") or td.name)

        def _observe_hit(item_files: list[str]) -> Optional[bool]:
            """交付后观察证据：True=返工命中 / False=观察期满无返工 / None=挂起。"""
            nonlocal anchor_commit, anchor_ts, window_open
            if window_open is None:
                anchor_commit, anchor_ts = _delivery_anchor(meta, td, meta_path)
                window_open = bool(
                    anchor_ts is not None
                    and now - anchor_ts >= window_days * 86400)
            if not window_open or anchor_ts is None:
                return None
            commits = _post_delivery_touches(
                repo_str, target, task_id, anchor_commit, anchor_ts, item_files)
            if commits is None:
                return None
            return bool(commits)

        def _judge(signal: str, item_key: str, immediate: bool) -> None:
            nonlocal attributed_items, attributed_hits
            st = by_signal[signal]
            att = (item_attribs.get(f"{signal}:{item_key}") or {}).get("attribution")
            if att in ("confirmed", "false-hit", "false-clear"):
                attributed_items += 1
                st["items"] += 1
                if att in ("confirmed", "false-clear"):
                    st["hits"] += 1
                    attributed_hits += 1
                    by_evidence["attributed"] += 1
                return
            if immediate:
                st["items"] += 1
                st["hits"] += 1
                by_evidence["immediate"] += 1
                return
            files = files_by_subtask.get(item_key) or task_files
            if not repo_ok or not files:
                st["na"] += 1
                return
            st["items"] += 1
            obs = _observe_hit(files)
            if obs is None:
                st["pending"] += 1
            elif obs:
                st["hits"] += 1
                by_evidence["observed"] += 1

        for sid in (blind.get("weakly_anchored_subtasks") or []):
            _judge("weakly_anchored_subtasks", str(sid),
                   str(sid) in failed_ids or review_bad)
        for sid in (blind.get("inconclusive_evaluations") or []):
            _judge("inconclusive_evaluations", str(sid),
                   str(sid) in failed_ids or review_bad)
        for ac_id in (blind.get("uncovered_acceptance_ids") or []):
            _judge("uncovered_acceptance_ids", str(ac_id),
                   task_not_completed or goal_low or review_bad)

    items = sum(v["items"] for v in by_signal.values())
    hits = sum(v["hits"] for v in by_signal.values())
    pending = sum(v["pending"] for v in by_signal.values())
    na = sum(v["na"] for v in by_signal.values())
    judged = items - pending
    return {
        "blind_spot_hit_rate": round(hits / judged, 4) if judged else None,
        "blind_spot_items": items,
        "blind_spot_hits": hits,
        "blind_spot_judged": judged,
        "blind_spot_pending": pending,
        "blind_spot_na": na,
        "attributed_items": attributed_items,
        "attributed_hits": attributed_hits,
        "by_evidence": by_evidence,
        "task_miss_attributed": task_miss_attributed,
        "window_days": window_days,
        "by_signal": by_signal,
    }


def compute_trust_metrics(task_dirs: list[Path],
                          recent_window: Optional[int] = 30,
                          judgment_window_days: Optional[int] = None) -> dict[str, Any]:
    """#49 信任指标（渐进自治放行门）：审查后修改率 / 复发可见率 / 盲区命中率。

    recent_window：D-0 提案「最近 N 个真实任务」观察窗口口径，默认 30
    （None/<=0 不限制，全量任务）。避免历史旧任务稀释新信号。

    数据来源：各 task_dir 的 meta.json（results[].problem_id）+ review.json（decision）。

    审查后修改率 = (rejected + changes_requested) / 有 review 决策的任务数
      —— 交付的「初始可信度」：用户审查后动手改的比例越低越可信。
    复发可见率   = 验证失败子任务中带 problem_id 的比例（分母口径 2026-08-29
                   收紧：仅 verify_ok is False——Problem 实体不覆盖非验证失败；
                   #50 接线（2026-08-15）前的历史失败天然无 pid，全量口径读数
                   含历史稀释，默认最近窗口为主口径）
      —— 学习闭环覆盖率：失败能否关联到历史 Problem（#50 接线后才有数据）。
    盲区命中率   = 已判定盲区标注项中最终真出问题的比例
      —— 即时终局证据 + 交付后 14d 返工证据（compute_blind_spot_hit_rate，
      ISSUE-54 口径）；观察期未满的标注项计 pending 不进分母。

    Returns:
        {"review_modification_rate": float|None, "reviewed_tasks": int,
         "recurrence_visibility_rate": float|None, "failed_subtasks": int,
         "blind_spot_hit_rate": float|None, "blind_spot_items": int,
         "blind_spot_hits": int, "blind_spot_judged": int,
         "blind_spot_pending": int, "blind_spot_na": int,
         "blind_spot_by_signal": dict}
    """
    reviewed = 0
    modified = 0
    failed_total = 0
    failed_with_problem = 0
    task_dirs = select_recent_task_dirs(task_dirs, recent_window)
    for td in task_dirs:
        meta_path = td / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for r in meta.get("results") or []:
            if isinstance(r, dict) and r.get("status") == "failed":
                # 口径收紧（2026-08-29 拆解修正）：Problem 实体只覆盖验证失败
                # （executor: status==failed and verify_ok is False 才录制），
                # 非验证失败（merge/commit 类，verify_ok 非 False）不进分母。
                if r.get("verify_ok") is not False:
                    continue
                failed_total += 1
                if r.get("problem_id"):
                    failed_with_problem += 1
        review_path = td / "review.json"
        if review_path.exists():
            try:
                decision = (json.loads(review_path.read_text(encoding="utf-8")) or {}).get("decision", "")
            except (OSError, json.JSONDecodeError):
                decision = ""
            if decision:
                reviewed += 1
                if decision in ("rejected", "changes_requested"):
                    modified += 1
    blind = compute_blind_spot_hit_rate(task_dirs, judgment_window_days=judgment_window_days)
    return {
        "review_modification_rate": round(modified / reviewed, 4) if reviewed else None,
        "reviewed_tasks": reviewed,
        "recurrence_visibility_rate": round(failed_with_problem / failed_total, 4) if failed_total else None,
        "failed_subtasks": failed_total,
        "blind_spot_hit_rate": blind["blind_spot_hit_rate"],
        "blind_spot_items": blind["blind_spot_items"],
        "blind_spot_hits": blind["blind_spot_hits"],
        "blind_spot_judged": blind["blind_spot_judged"],
        "blind_spot_pending": blind["blind_spot_pending"],
        "blind_spot_na": blind["blind_spot_na"],
        "blind_spot_attributed_items": blind["attributed_items"],
        "blind_spot_attributed_hits": blind["attributed_hits"],
        "task_miss_attributed": blind["task_miss_attributed"],
        "blind_spot_by_signal": blind["by_signal"],
        "blind_spot_by_evidence": blind["by_evidence"],
    }


def _read_meta_json(td: Path) -> dict:
    try:
        data = json.loads((td / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_json_file(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _delivery_accepted(meta: dict) -> bool:
    """是否 Accepted Delivery：显式字段优先（含显式 False），否则按终态状态近似判定。"""
    if "accepted_delivery" in meta:
        return bool(meta.get("accepted_delivery"))
    return str(meta.get("status") or "") in ("ACCEPTED_DELIVERY", "DELIVERY_READY")


def compute_acceptance_metrics(
    task_dirs: list[Path], window_days: Optional[int] = None
) -> dict[str, Any]:
    """spec-to-test 四项预注册口径的聚合（ADR-012，纯读）。

    口径（详见 ADR-012「整体流程与自动化 / 留痕边界」）：
      1. 首次验证通过率：`verification_results` 中 `type=acceptance` 且 `attempt=1` 的通过比例
      2. ISSUE-29/31 类误判信号：验收命令被安全门禁拒绝 / 不可执行（exit=127）比例，
         以及 oracle 与语义评估冲突（semantic_advisory）计数
      3. Cost per Accepted Delivery：验收启用队列 vs 其余队列（含起草差分成本）
      4. 人审干预分钟数：`frozen_at - drafted_at`（并入既有 Plan 确认门，只计增量）

    只读 meta.json + acceptance/{manifest.json,DRAFT.json}；不读冻结测试文件内容
    （编辑事实用 sha256 对比，避免大文件 IO）。
    """
    dirs = [Path(td) for td in task_dirs]
    if window_days:
        dirs = select_recent_task_dirs(dirs, window=window_days)

    cohort: dict[str, Any] = {"tasks": 0, "frozen": 0, "drafted": 0, "provided": 0, "degraded": 0}
    oracle: dict[str, Any] = {"first_attempt_total": 0, "first_attempt_passed": 0,
                              "all_attempts_total": 0, "all_attempts_passed": 0,
                              "restore_events": 0, "restored_files": 0}
    misjudge: dict[str, Any] = {"command_total": 0, "rejected": 0, "not_executable_127": 0,
                                "semantic_advisory": 0}
    review: dict[str, Any] = {"reviewed_tasks": 0, "channel_counts": {}, "edits_total": 0,
                              "files_total": 0, "files_edited": 0, "minutes": []}
    draft_cost_usd = 0.0
    draft_cost_unavailable = 0

    acc_cohort = {"tasks": 0, "cost_usd": 0.0, "accepted": 0}
    base_cohort = {"tasks": 0, "cost_usd": 0.0, "accepted": 0}

    for td in dirs:
        meta = _read_meta_json(td)
        if not meta:
            continue
        acc = meta.get("acceptance") or {}
        enabled = bool(acc.get("enabled"))
        try:
            cost = float(aggregate_metering(td / "metering.jsonl").get("cost_usd") or 0.0)
        except Exception:  # noqa: BLE001 - 聚合失败按 0 计，不阻塞
            cost = 0.0
        accepted = _delivery_accepted(meta)
        bucket = acc_cohort if enabled else base_cohort
        bucket["tasks"] += 1
        bucket["cost_usd"] += cost
        bucket["accepted"] += 1 if accepted else 0

        if not enabled:
            continue
        cohort["tasks"] += 1
        if acc.get("frozen"):
            cohort["frozen"] += 1
        if acc.get("source") in ("task", "provided"):
            cohort["provided"] += 1
        else:
            cohort["drafted"] += 1
        if acc.get("degraded"):
            cohort["degraded"] += 1
        if acc.get("draft_cost_usd") is None:
            draft_cost_unavailable += 1
        else:
            draft_cost_usd += float(acc["draft_cost_usd"])

        # 3) 人审留痕（渠道/编辑/耗时）
        if acc.get("reviewed") or acc.get("frozen"):
            review["reviewed_tasks"] += 1
            ch = str(acc.get("review_channel") or "unknown")
            review["channel_counts"][ch] = review["channel_counts"].get(ch, 0) + 1
            review["edits_total"] += int(acc.get("review_edits") or 0)
        manifest = _load_json_file(td / "acceptance" / "manifest.json")
        draft = _load_json_file(td / "acceptance" / "DRAFT.json")
        if manifest and draft:
            import hashlib as _hl
            draft_hashes = {}
            for f in draft.get("files") or []:
                if isinstance(f, dict) and f.get("path"):
                    draft_hashes[str(f["path"])] = _hl.sha256(
                        str(f.get("content") or "").encode("utf-8")).hexdigest()
            for mf in manifest.get("files") or []:
                if not isinstance(mf, dict) or not mf.get("path"):
                    continue
                review["files_total"] += 1
                dh = draft_hashes.get(str(mf["path"]))
                if dh is not None and dh != mf.get("sha256"):
                    review["files_edited"] += 1
        drafted_at, frozen_at = acc.get("drafted_at") or "", acc.get("frozen_at") or ""
        if drafted_at and frozen_at:
            try:
                from datetime import datetime as _dt
                d_t = _dt.fromisoformat(drafted_at)
                f_t = _dt.fromisoformat(frozen_at)
                mins = max(0.0, (f_t - d_t).total_seconds() / 60.0)
                review["minutes"].append(round(mins, 2))
            except (TypeError, ValueError):
                pass

        # 1) 首次验证通过率 + 2) 误判信号 + 护栏①拦截
        for r in meta.get("results") or []:
            if not isinstance(r, dict):
                continue
            for vr in r.get("verification_results") or []:
                if not isinstance(vr, dict):
                    continue
                vtype = vr.get("type")
                if vtype == "acceptance_restore":
                    oracle["restore_events"] += 1
                    oracle["restored_files"] += len(vr.get("restored") or [])
                    continue
                if vtype == "semantic_advisory":
                    misjudge["semantic_advisory"] += 1
                    continue
                if vtype != "acceptance":
                    continue
                oracle["all_attempts_total"] += 1
                passed = vr.get("exit_code") in (0, 127)
                if passed:
                    oracle["all_attempts_passed"] += 1
                if vr.get("attempt") == 1:
                    oracle["first_attempt_total"] += 1
                    if passed:
                        oracle["first_attempt_passed"] += 1
                misjudge["command_total"] += 1
                if vr.get("rejected"):
                    misjudge["rejected"] += 1
                if vr.get("exit_code") == 127:
                    misjudge["not_executable_127"] += 1

    def _rate(num: int, den: int) -> Optional[float]:
        return round(num / den, 4) if den else None

    minutes = sorted(review.pop("minutes"))
    review["minutes_count"] = len(minutes)
    review["minutes_total"] = round(sum(minutes), 2) if minutes else 0.0
    review["minutes_mean"] = round(sum(minutes) / len(minutes), 2) if minutes else None
    review["minutes_median"] = minutes[len(minutes) // 2] if minutes else None
    review["adoption_rate"] = _rate(
        review["files_total"] - review["files_edited"], review["files_total"])

    return {
        "window_days": window_days,
        "cohort": cohort,
        "oracle": dict(oracle, first_attempt_pass_rate=_rate(
            oracle["first_attempt_passed"], oracle["first_attempt_total"]),
            all_attempts_pass_rate=_rate(oracle["all_attempts_passed"], oracle["all_attempts_total"])),
        "misjudge": dict(misjudge, reject_rate=_rate(
            misjudge["rejected"] + misjudge["not_executable_127"], misjudge["command_total"])),
        "review": review,
        "cost": {
            "draft_cost_usd": round(draft_cost_usd, 4),
            "draft_cost_unavailable_tasks": draft_cost_unavailable,
            "acceptance_cohort": dict(acc_cohort, cost_per_ad=(
                round(acc_cohort["cost_usd"] / acc_cohort["accepted"], 4)
                if acc_cohort["accepted"] else None), cost_usd=round(acc_cohort["cost_usd"], 4)),
            "baseline_cohort": dict(base_cohort, cost_per_ad=(
                round(base_cohort["cost_usd"] / base_cohort["accepted"], 4)
                if base_cohort["accepted"] else None), cost_usd=round(base_cohort["cost_usd"], 4)),
        },
    }


# ═══════════════════════════════════════════════════════════════
# 阶段 D（自治）放行门判定（#49；阈值来源＝D-0/D-1 报告，2026-08-21/08-28）
# ═══════════════════════════════════════════════════════════════

#: 四项阈值与样本量门槛（D-1 对照表 + 放行条件更新；**数据不足一律不放行**＝fail-closed）
PHASE_D_GATE_CRITERIA: "dict[str, dict[str, Any]]" = {
    "review_modification_rate": {"max": 0.20, "min_n": 10, "n_key": "reviewed_tasks",
                                 "label": "审查后修改率（≤20%，需 ≥10 个 review 决策）"},
    "recurrence_visibility_rate": {"min": 0.80, "min_n": 5, "n_key": "failed_subtasks",
                                   "label": "复发可见率（≥80%，需 ≥5 个窗口内失败子任务）"},
    "post_delivery_rework_rate": {"max": 0.10, "min_n": 30, "n_key": "rework_eligible_tasks",
                                  "label": "交付后返工率（≤10% 成熟期线，需 ≥30 真实任务窗口）"},
    "blind_spot_hit_rate": {"min": 0.50, "max": 0.90, "min_n": 20, "n_key": "blind_spot_judged",
                            "label": "盲区命中率（50%~90%，需 ≥20 条已判定标注）"},
}


def phase_d_release_gate(trust: dict[str, Any],
                         rework: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """阶段 D（自治决策）放行门判定：四指标阈值 + 样本量门槛（D-1 口径）。

    - **无数据/样本不足 ⇒ 不放行**（fail-closed；不用"还没坏"当"可以放行"）。
    - 返回 ``{"allowed", "checks": [...], "blockers": [...]}``；``checks`` 逐项给
      读数/门槛/样本量/判定，供 `agent_go trust` 展示与报告引用。
    """
    merged = dict(trust or {})
    if rework:
        merged.update({k: v for k, v in rework.items() if k.startswith("post_delivery") or k == "rework_eligible_tasks"})
    checks: list[dict[str, Any]] = []
    blockers: list[str] = []
    for metric, spec in PHASE_D_GATE_CRITERIA.items():
        value = merged.get(metric)
        n = int(merged.get(spec["n_key"]) or 0)
        ok = True
        note = ""
        if value is None:
            ok, note = False, "无数据"
        elif n < int(spec["min_n"]):
            ok, note = False, f"样本不足（{n} < {spec['min_n']}）"
        elif "max" in spec and float(value) > float(spec["max"]):
            ok, note = False, f"超阈值（{value} > {spec['max']}）"
        elif "min" in spec and float(value) < float(spec["min"]):
            ok, note = False, f"低于阈值（{value} < {spec['min']}）"
        checks.append({"metric": metric, "label": spec["label"], "value": value, "n": n,
                       "min_n": spec["min_n"], "ok": ok, "note": note})
        if not ok:
            blockers.append(f"{metric}: {note}")
    return {"allowed": not blockers, "checks": checks, "blockers": blockers,
            "source": "trust-metrics-eval-d1-2026-08-28（D-1 阈值＋放行条件；数据不足不放行）"}
