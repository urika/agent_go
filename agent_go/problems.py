"""Problem 实体数据层 — 跨任务失败一等公民（B4 决策）+ 知识生命周期（H3 谦逊层）.

设计依据：
  - B4 决策（business-architecture.md）：聚合优先 + 最小状态机骨架
    三态 opened → analyzed → resolved + 复发重开；failure_pattern 去重。
  - H3 谦逊层（humility-layer-design.md）：半衰期（stale_after_days → dormant 派生状态）
    + 葬礼（resolution_summary，KnowledgeStore 直接输入）。
  - A5 决策：全局 ~/.agent_go/problems.jsonl（跨任务累积）；任务级存原始（deviation.jsonl），
    全局聚合 Problem。
  - 知识治理（T-B1）：owner / expires_at 显式治理字段（is_expired 供展示层降权标注），
    与 H3 半衰期（stale_after_days → dormant）互补，不替代。

设计原则（与 deviation.py 同风格）：
  - 纯数据模块：仅 stdlib（json/dataclasses/hashlib/pathlib/typing）
  - 接口参数化：所有函数显式接收路径参数
  - 追加写 JSONL：record 是 upsert（重写整文件），失败不抛异常

用法：
    from .problems import record, mark_analyzed, mark_resolved, load, aggregate

    record(PROBLEMS_PATH, failure_pattern="shell_fail", failure_class="verification_failure",
           task_id="task-x", subtask_id="sub-1", evidence="pytest: command not found")
    mark_resolved(PROBLEMS_PATH, "p-shell_fail-abc123", resolved_by="commit-x",
                  resolution_summary="worktree 未继承 venv；TASK.md 注明 source venv 后修复")
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional


# ═══════════════════════════════════════════════════════════════
# 常量
# ═══════════════════════════════════════════════════════════════

PROBLEM_STATES = ("opened", "analyzed", "resolved")

# 显式状态转移表（B4 三态状态机 + 复发重开）——与既有分支行为一一对应：
#   opened → analyzed   （mark_analyzed：根因归属）
#   opened → resolved   （mark_resolved：H3 葬礼；record_resolution 新建即 resolved）
#   analyzed → resolved （mark_resolved：分析后修复）
#   resolved → opened   （record 复发重开：上次修复未生效）
# dormant 是派生状态（is_dormant），不参与 status 转移，故不在表内。
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "opened": ("analyzed", "resolved"),
    "analyzed": ("resolved",),
    "resolved": ("opened",),  # 复发重开（B4 状态机）
}

DEFAULT_STALE_AFTER_DAYS = 90  # H3 半衰期默认值

PROBLEMS_FILENAME = "problems.jsonl"


def is_transition_allowed(from_state: str, to_state: str) -> bool:
    """纯函数：from_state → to_state 是否为 TRANSITIONS 表中的合法迁移。"""
    return to_state in TRANSITIONS.get(from_state, ())


def _now_iso() -> str:
    return datetime.now().isoformat()


# ═══════════════════════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════════════════════

@dataclass
class Problem:
    """跨任务失败的一等公民（B4 + H3）。

    字段分组：
      身份与去重：id / failure_pattern / failure_class
      来源与复发：task_id / subtask_id / first_seen_at / last_seen_at / occurrence_count
      证据：      summary / evidence / root_cause_category
      生命周期：  status（opened|analyzed|resolved）/ root_cause / resolved_by / github_issue
      H3 半衰期：stale_after_days（未复发超期 → dormant 派生状态，不新增状态机节点）
      H3 葬礼：  resolution_summary（resolved 时记录「为何曾重要、如何被修」）
      Issue 联动（ADR-015）：github_issue（远端 URL）/ issue_synced（上次同步时的
                 occurrence_count/status/number——判定 create/comment/close 漂移，幂等）
      知识治理（T-B1）：owner（知识域所有者）/ expires_at（ISO8601 显式有效期；
                 is_expired 判过期，展示层降权标注；与半衰期互补，不替代）
    """

    id: str
    failure_pattern: str
    failure_class: str = ""
    task_id: str = ""
    subtask_id: str = ""
    summary: str = ""
    evidence: str = ""
    root_cause_category: str = "unknown"
    occurrence_count: int = 1
    first_seen_at: str = ""
    last_seen_at: str = ""
    status: str = "opened"
    root_cause: str = ""
    resolved_by: str = ""
    github_issue: str = ""
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS
    resolution_summary: str = ""
    issue_synced: dict[str, Any] = field(default_factory=dict)
    owner: Optional[str] = None
    expires_at: Optional[str] = None
    schema_version: int = 1

    def __post_init__(self):
        if not self.id:
            self.id = make_problem_id(self.failure_pattern)
        if not self.first_seen_at:
            self.first_seen_at = _now_iso()
        if not self.last_seen_at:
            self.last_seen_at = self.first_seen_at

    def is_dormant(self, now: Optional[datetime] = None) -> bool:
        """H3 半衰期：派生状态（不写入 status）。

        规则：opened 且距 last_seen_at 超过 stale_after_days → 视为休眠
        （长期未复发的失败，置信度下降；analyzed/resolved 不参与休眠判定）。
        """
        if self.status != "opened":
            return False
        now = now or datetime.now()
        try:
            last = datetime.fromisoformat(self.last_seen_at)
        except (ValueError, TypeError):
            return False
        return (now - last) > timedelta(days=self.stale_after_days)


def make_problem_id(failure_pattern: str) -> str:
    """由 failure_pattern 派生稳定 id（跨任务唯一，去重键）。"""
    digest = hashlib.sha256((failure_pattern or "").encode("utf-8")).hexdigest()[:12]
    return f"p-{digest}"


def is_expired(record: Problem, now: Optional[datetime] = None) -> bool:
    """知识治理（T-B1）：显式有效期判定（供展示层降权标注，不改动状态机）。

    规则：expires_at 非空且早于 now → 过期。与 H3 半衰期互补：
    is_dormant 管「长期未复发」，is_expired 管「知识本身被声明了失效时间」。
    fail-safe：expires_at 为空或解析失败 → 视为不过期（不降权）。
    """
    exp = (record.expires_at or "").strip()
    if not exp:
        return False
    now = now or datetime.now()
    try:
        return datetime.fromisoformat(exp) < now
    except (ValueError, TypeError):
        return False


def apply_transition(record: Problem, to: str, **ctx: Any) -> Optional[Problem]:
    """按 TRANSITIONS 表执行状态迁移（就地修改 record）。

    合法迁移 → 应用副作用字段并返回 record；非法迁移 → 拒绝，
    record 原样不动，返回 None。副作用口径与既有 mark_analyzed/
    mark_resolved 分支逐字一致：
      to=analyzed：root_cause[:500] / root_cause_category（ctx 缺省 "unknown"）
      to=resolved：resolved_by[:200] / resolution_summary[:500] /
                   root_cause 非空时覆盖 [:500]
      to=opened（复发重开）：无副作用字段（resolution_summary/resolved_by
                   保留为历史证据）
    """
    if not is_transition_allowed(record.status, to):
        return None
    if to == "analyzed":
        record.root_cause = ctx.get("root_cause", "")[:500]
        record.root_cause_category = ctx.get("root_cause_category", "unknown")
    elif to == "resolved":
        record.resolved_by = ctx.get("resolved_by", "")[:200]
        record.resolution_summary = ctx.get("resolution_summary", "")[:500]
        rc = ctx.get("root_cause", "")
        if rc:
            record.root_cause = rc[:500]
    record.status = to
    return record


# ═══════════════════════════════════════════════════════════════
# 持久化（JSONL 追加/重写，失败不抛异常）
# ═══════════════════════════════════════════════════════════════

def load(problems_path: Path | str) -> list[Problem]:
    """读取全局 problems.jsonl（容错：坏行跳过）。"""
    path = Path(problems_path)
    if not path.exists():
        return []
    problems: list[Problem] = []
    for line in path.read_text(encoding="utf-8").strip().split("\n"):
        if not line:
            continue
        try:
            data = json.loads(line)
            problems.append(Problem(
                id=data.get("id", ""),
                failure_pattern=data.get("failure_pattern", ""),
                failure_class=data.get("failure_class", ""),
                task_id=data.get("task_id", ""),
                subtask_id=data.get("subtask_id", ""),
                summary=data.get("summary", ""),
                evidence=data.get("evidence", ""),
                root_cause_category=data.get("root_cause_category", "unknown"),
                occurrence_count=int(data.get("occurrence_count", 1)),
                first_seen_at=data.get("first_seen_at", ""),
                last_seen_at=data.get("last_seen_at", ""),
                status=data.get("status", "opened"),
                root_cause=data.get("root_cause", ""),
                resolved_by=data.get("resolved_by", ""),
                github_issue=data.get("github_issue", ""),
                stale_after_days=int(data.get("stale_after_days", DEFAULT_STALE_AFTER_DAYS)),
                resolution_summary=data.get("resolution_summary", ""),
                issue_synced=dict(data.get("issue_synced") or {}),
                owner=data.get("owner"),
                expires_at=data.get("expires_at"),
            ))
        except (json.JSONDecodeError, KeyError, ValueError):
            continue
    return problems


def _save(problems_path: Path, problems: list[Problem]) -> None:
    """整体重写 problems.jsonl（record 是 upsert，需重写）。失败静默（非关键路径）。"""
    try:
        problems_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(asdict(p), ensure_ascii=False) for p in problems]
        problems_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    except OSError:
        pass


def record(
    problems_path: Path | str,
    *,
    failure_pattern: str,
    failure_class: str = "",
    task_id: str = "",
    subtask_id: str = "",
    summary: str = "",
    evidence: str = "",
    root_cause_category: str = "unknown",
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
    owner: Optional[str] = None,
    expires_at: Optional[str] = None,
) -> Optional[Problem]:
    """记录一次失败（upsert）。

    - 新 failure_pattern → 新建 Problem（opened，occurrence_count=1）
    - 已有 pattern → occurrence_count++、last_seen_at 更新
      - 若 status=resolved → 重开为 opened（复发重开：说明上次修复未生效；
        resolution_summary/resolved_by 保留为历史证据）
    - 知识治理（T-B1）：owner/expires_at 非None 时覆盖（不传则保留原值，
      upsert 重写不丢已有治理字段）
    """
    if not failure_pattern:
        return None
    path = Path(problems_path)
    problems = load(path)
    for p in problems:
        if p.failure_pattern == failure_pattern:
            p.occurrence_count += 1
            p.last_seen_at = _now_iso()
            if p.task_id and task_id and p.task_id != task_id:
                p.summary = (p.summary + f"；又见于 {task_id}")[:300] if p.summary else f"又见于 {task_id}"
            if is_transition_allowed(p.status, "opened"):
                p.status = "opened"  # 复发重开（B4 状态机，查 TRANSITIONS 表）
            if owner is not None:
                p.owner = owner
            if expires_at is not None:
                p.expires_at = expires_at
            _save(path, problems)
            return p
    # 新 Problem
    prob = Problem(
        id=make_problem_id(failure_pattern),
        failure_pattern=failure_pattern,
        failure_class=failure_class,
        task_id=task_id,
        subtask_id=subtask_id,
        summary=summary[:300],
        evidence=evidence[:500],
        root_cause_category=root_cause_category,
        stale_after_days=stale_after_days,
        owner=owner,
        expires_at=expires_at,
    )
    problems.append(prob)
    _save(path, problems)
    return prob


def mark_analyzed(
    problems_path: Path | str,
    problem_id: str,
    *,
    root_cause: str,
    root_cause_category: str = "unknown",
) -> Optional[Problem]:
    """opened → analyzed：根因归属（复用 readonly_review 产物，不新增 LLM 调用）。"""
    path = Path(problems_path)
    problems = load(path)
    for p in problems:
        if p.id == problem_id:
            if apply_transition(p, "analyzed", root_cause=root_cause,
                                root_cause_category=root_cause_category) is None:
                return None  # 非法迁移（TRANSITIONS 表外）→ 拒绝
            _save(path, problems)
            return p
    return None


def mark_resolved(
    problems_path: Path | str,
    problem_id: str,
    *,
    resolved_by: str,
    resolution_summary: str,
    root_cause: str = "",
) -> Optional[Problem]:
    """→ resolved（H3 葬礼：resolution_summary 必填，记录「为何曾重要、如何被修」）。"""
    path = Path(problems_path)
    problems = load(path)
    for p in problems:
        if p.id == problem_id:
            if apply_transition(p, "resolved", resolved_by=resolved_by,
                                resolution_summary=resolution_summary,
                                root_cause=root_cause) is None:
                return None  # 非法迁移（TRANSITIONS 表外）→ 拒绝
            _save(path, problems)
            return p
    return None


def summarize_resolution(
    failure_pattern: str,
    failure_output: str,
    fix_summary: str,
    *,
    config: Optional[dict] = None,
    logger: Optional[logging.Logger] = None,
) -> Optional[dict]:
    """LLM 根因级解法总结（C4 回写质量升级）：{'root_cause', 'fix_approach'}。

    动机：diffstat 级 resolution_summary（「修过 X 文件 +N 行」）没有根因语义，
    KnowledgeStore 注入时 worker 拿不到「为什么错、怎么修对」。此处用一次 LLM
    调用把「失败报错 + 修复内容」总结为根因+做法；总结的根因同时是更好的
    匹配信号（缓解验证命令串 pattern 粒度太粗的问题）。

    fail-open：开关关闭（knowledge.resolution_llm=false）/ 未配置模型 /
    调用或解析失败 → 返回 None，调用方降级为 diffstat 级摘要。
    """
    lg = logger or logging.getLogger(__name__)
    cfg = config or {}
    if not (cfg.get("knowledge", {}) or {}).get("resolution_llm", True):
        return None
    api_cfg = cfg.get("planner_api") or cfg.get("plan_api") or {}
    if not api_cfg.get("model"):
        return None
    try:
        from .api import call_api
        prompt = (
            "你是故障复盘助手。一个编码子任务在自动验证中失败，经重试后修复成功。"
            "根据以下信息总结「根因」和「解法」，各一句话（各≤60字，说清为什么错、怎么修对）。\n"
            f"失败模式: {failure_pattern[:120]}\n"
            f"首次失败输出(节选): {failure_output[:800]}\n"
            f"修复内容: {fix_summary[:300]}\n"
            '只输出 JSON: {"root_cause": "...", "fix_approach": "..."}，不要输出其他内容。'
        )
        text = call_api(cfg, [{"role": "user", "content": prompt}], lg) or ""
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(text[start:end + 1])
        rc = str(data.get("root_cause") or "").strip()[:200]
        fa = str(data.get("fix_approach") or "").strip()[:200]
        if not rc or not fa:
            return None
        return {"root_cause": rc, "fix_approach": fa}
    except Exception as e:
        lg.warning(f"[problems] resolution LLM 总结失败（降级 diffstat 级）: {e}")
        return None


def derive_retry_pattern(verification_results: list, kill_reason: str = "") -> str:
    """从验证结果派生「重试后修复」的失败模式（与失败路径的兜底派生口径一致）。

    优先级：kill_reason > 首个失败验证命令 > 首个语义评估失败原因。
    供 C4 葬礼回写在子任务最终成功时反推「曾经失败的模式」。
    """
    kr = kill_reason or ""
    if kr and kr != "none":
        return kr
    first_fail = next(
        (vr.get("command", "")[:80] for vr in verification_results
         if isinstance(vr, dict) and vr.get("exit_code", 0) not in (0, -1)
         and not vr.get("rejected")),
        "")
    if first_fail:
        return first_fail
    return next(
        ((vr.get("reason", "") or "")[:80] for vr in verification_results
         if isinstance(vr, dict) and vr.get("type") == "semantic"
         and not vr.get("passed", True)),
        "")


def record_resolution(
    problems_path: Path | str,
    *,
    failure_pattern: str,
    failure_class: str = "",
    task_id: str = "",
    subtask_id: str = "",
    resolution_summary: str,
    root_cause: str = "",
) -> Optional[Problem]:
    """C4 葬礼回写：子任务重试后最终成功 → 「失败模式 + 如何被修」回写全局 Problem。

    动机：record 只在最终失败时写，知识库永远攒不下 resolution_summary，
    KnowledgeStore（C4）注入臂因此只有「模式」没有「解法」。本函数在
    重试后成功的场景补写葬礼数据：record（upsert，累计 occurrence）
    → mark_resolved（最新解法覆盖）。已 resolved 的 pattern 会先按
    record 语义复发重开、再以新解法重新 resolved。
    root_cause：LLM 根因总结（summarize_resolution），非空时落 Problem.root_cause。
    """
    if not failure_pattern or not resolution_summary:
        return None
    prob = record(problems_path, failure_pattern=failure_pattern,
                  failure_class=failure_class, task_id=task_id,
                  subtask_id=subtask_id,
                  summary=resolution_summary[:120])
    if prob is None:
        return None
    return mark_resolved(problems_path, prob.id,
                         resolved_by=f"{task_id}/{subtask_id}",
                         resolution_summary=resolution_summary,
                         root_cause=root_cause)


# ═══════════════════════════════════════════════════════════════
# 聚合分析（B4 首要消费者：复发率 / top 失败模式 / 趋势）
# ═══════════════════════════════════════════════════════════════

def aggregate(problems: list[Problem], now: Optional[datetime] = None) -> dict[str, Any]:
    """聚合分析：状态分布 / 复发率 / top 模式 / 休眠数。

    Returns:
        {
          "total": int,
          "status_counts": {opened/analyzed/resolved: int},
          "dormant_count": int,          # H3 半衰期派生
          "recurrence_count": int,       # occurrence_count > 1 的数量（复发过）
          "total_occurrences": int,      # 全部 occurrence_count 之和
          "top_patterns": [(pattern, occurrence_count), ...]  # 按发生次数排序 top 5
        }
    """
    now = now or datetime.now()
    status_counts = {s: 0 for s in PROBLEM_STATES}
    dormant = 0
    recurrence = 0
    total_occ = 0
    for p in problems:
        status_counts[p.status] = status_counts.get(p.status, 0) + 1
        if p.is_dormant(now):
            dormant += 1
        if p.occurrence_count > 1:
            recurrence += 1
        total_occ += p.occurrence_count
    top = sorted(
        ((p.failure_pattern, p.occurrence_count) for p in problems),
        key=lambda x: -x[1],
    )[:5]
    return {
        "total": len(problems),
        "status_counts": status_counts,
        "dormant_count": dormant,
        "recurrence_count": recurrence,
        "total_occurrences": total_occ,
        "top_patterns": top,
    }
