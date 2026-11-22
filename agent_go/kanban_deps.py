"""依赖满足的集成证明（ADR-026 §3.2，Accepted 2026-11-20）。

判据（唯一，不可用标记字段替代）：

    上游改动是否**已经进入 target 分支**

    satisfied(upstream) := 上游最新 attempt 未失败
                           且 存在可核验的 merge 事实，其 commit 是 target tip 的祖先

为什么不能用 `accepted_delivery` 或任务状态：
  - `accepted_delivery` 可因「仅创建了 PR、尚未合并」而为真
    （`delivery.evaluate_accepted_delivery` 的 `missing_pr_or_explicit_merge` 分支，
    `cli.cmd_pr` 在 `gh pr create` 成功后即以 `legacy_mode="unconditional"` 写成功）；
  - `normalize_task_status` 对规范状态提前返回，`DELIVERY_READY` + `accepted_delivery=True`
    仍返回 `DELIVERY_READY`；
  - 两者都不是「已进 target」的证明，而下游 `base_commit` 取的是 target HEAD。

边界：
  - 本模块只读（Git 查询 + 任务 meta 读取），**不写**任何成功状态或卡片字段；
  - 任何无法判定的情况一律 `integrated=False`（fail-closed），不猜、不降级为满足；
  - 允许一次定向 `git fetch --no-tags <remote> <sha>` 补对象（与 ADR-025 §2.11 同口径）。
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

GIT_TIMEOUT = 10
FETCH_TIMEOUT = 30

# 上游状态里一旦出现即判「最新 attempt 未成功」，无需再做 Git 检查。
NON_SUCCESS_STATES = frozenset({
    "BLOCKED", "CANCELLED", "VERIFICATION_FAILED", "DELIVERY_FAILED", "EXECUTING", "PAUSED",
})

# 集成证明的来源路由（写进原因串，便于排障与审计）。
ROUTE_MERGE = "explicit_merge"
ROUTE_DELIVERY_BRANCH = "delivery_branch"
ROUTE_PR_HEAD = "pr_head"


@dataclass
class IntegrationState:
    """一条上游的集成判定结果。`reason` 是稳定枚举串（供编排归因与测试断言）。"""

    task_id: str = ""
    integrated: bool = False
    route: str = ""
    commit: str = ""
    target: str = ""
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


# ─── Git 原语（全部 fail-closed）──────────────────────────────────────

def _git(repo: Path, args: list[str], timeout: int = GIT_TIMEOUT) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(
            ["git"] + args, cwd=str(repo), capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("[kanban_deps] git %s 失败: %s", " ".join(args), exc)
        return None


def _git_text(repo: Path, args: list[str]) -> Optional[str]:
    proc = _git(repo, args)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.strip()


def resolve_commit(repo: Path, ref: str) -> Optional[str]:
    """把 ref 解析为完整 SHA；不可解析返回 None。"""
    if not ref:
        return None
    return _git_text(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"]) or None


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> Optional[bool]:
    """`git merge-base --is-ancestor`：True/False；无法判定返回 None（调用方 fail-closed）。

    merge-base 的退出码语义：0=是祖先，1=不是祖先，其他=错误（对象缺失等）。
    """
    if not ancestor or not descendant:
        return None
    proc = _git(repo, ["merge-base", "--is-ancestor", ancestor, descendant])
    if proc is None:
        return None
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def _fetch_object(repo: Path, sha: str, remote: Optional[str]) -> bool:
    """定向 fetch 补对象（ADR-025 §2.11 同口径）：成功补回返回 True。"""
    if not sha:
        return False
    remotes = [remote] if remote else ["origin"]
    for name in remotes:
        if not name:
            continue
        proc = _git(repo, ["fetch", "--no-tags", str(name), sha], timeout=FETCH_TIMEOUT)
        if proc is not None and proc.returncode == 0 and resolve_commit(repo, sha):
            logger.info("[kanban_deps] 定向 fetch 补回对象 %s（remote=%s）", sha[:12], name)
            return True
    return False


def _ensure_object(repo: Path, sha: str, remote: Optional[str]) -> bool:
    if not sha:
        return False
    if resolve_commit(repo, sha):
        return True
    return _fetch_object(repo, sha, remote) and bool(resolve_commit(repo, sha))


# ─── 任务 meta 读取（唯一事实源）─────────────────────────────────────

def _read_meta(task_dir: Optional[Path]) -> dict:
    if task_dir is None:
        return {}
    try:
        data = json.loads((Path(task_dir) / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _status_of(meta: dict) -> str:
    """任务状态（经 status.py 归一化；失败回退原值，不抛）。"""
    try:
        from .status import normalize_task_status
        return str(normalize_task_status(meta.get("status", ""), meta))
    except Exception:  # noqa: BLE001 - 归一化失败不得让判定崩
        return str(meta.get("status") or "")


# ─── 集成证明 ────────────────────────────────────────────────────────

def _candidate_commits(meta: dict) -> list[tuple[str, str]]:
    """按 ADR-026 §3.2.1 的优先级产出 (route, commit) 候选。

    顺序：ADR-025 显式 merge → 旧任务的 explicit_merge_commit → delivery 分支 tip
    → PR head。前一个不足以证明时才看下一个（调用方逐个验证祖先关系）。
    """
    out: list[tuple[str, str]] = []

    evidence = meta.get("delivery_evidence")
    if isinstance(evidence, dict):
        merge = evidence.get("merge")
        if isinstance(merge, dict):
            commit = str(merge.get("explicit_merge_commit") or "")
            if commit:
                out.append((ROUTE_MERGE, commit))
        pr_head = str(evidence.get("pr_head_sha") or "")
        if pr_head:
            out.append((ROUTE_PR_HEAD, pr_head))
        delivery_commit = str(evidence.get("delivery_commit") or "")
        if delivery_commit:
            out.append((ROUTE_DELIVERY_BRANCH, delivery_commit))

    # 存量任务（无 ADR-025 记录）的实际形态：explicit_merge_commit 有值。
    legacy_merge = str(meta.get("explicit_merge_commit") or "")
    if legacy_merge and (ROUTE_MERGE, legacy_merge) not in out:
        out.append((ROUTE_MERGE, legacy_merge))

    delivery_branch = str(meta.get("delivery_branch") or "")
    if delivery_branch:
        out.append((ROUTE_DELIVERY_BRANCH, delivery_branch))

    pr_head = str(meta.get("pr_head_sha") or "")
    if pr_head and (ROUTE_PR_HEAD, pr_head) not in out:
        out.append((ROUTE_PR_HEAD, pr_head))

    return out


def check_integration(
    task_dir: Optional[Path],
    repo: Optional[Path],
    target_branch: str,
    *,
    remote: Optional[str] = None,
) -> IntegrationState:
    """判定一个上游任务是否已集成进 target（ADR-026 §3.2）。

    顺序：先做状态前置过滤（失败/运行中的上游不必查 Git），再逐条验证候选 commit 是否为
    target tip 的祖先。

    所有无法判定的情况都返回 `integrated=False` 并给出稳定 `reason`：
      - `no_task` / `no_meta`           任务或 meta 缺失
      - `upstream_not_success`          上游最新 attempt 状态属失败/运行中
      - `no_target`                     target 分支不可解析
      - `no_delivery_evidence`          没有任何可核验的交付候选
      - `object_unresolvable`           候选 commit 对象缺失且定向 fetch 后仍不可解析
      - `not_ancestor`                  候选 commit 不是 target tip 的祖先（未合并）
    """
    task_id = Path(task_dir).name if task_dir else ""
    state = IntegrationState(task_id=task_id, target=target_branch)

    meta = _read_meta(task_dir)
    if task_dir is None:
        state.reason = "no_task"
        return state
    if not meta:
        state.reason = "no_meta"
        return state

    status = _status_of(meta)
    state.details["status"] = status
    state.details["accepted_delivery"] = meta.get("accepted_delivery")
    if status in NON_SUCCESS_STATES:
        state.reason = "upstream_not_success"
        return state

    if repo is None or not Path(repo).is_dir():
        state.reason = "no_repo"
        return state
    repo = Path(repo)

    target_sha = resolve_commit(repo, target_branch)
    if not target_sha:
        state.reason = "no_target"
        return state
    state.details["target_sha"] = target_sha

    candidates = _candidate_commits(meta)
    if not candidates:
        state.reason = "no_delivery_evidence"
        return state

    saw_unresolvable = False
    saw_not_ancestor = False
    for route, ref in candidates:
        commit = resolve_commit(repo, ref)
        if not commit and _ensure_object(repo, ref, remote):
            commit = resolve_commit(repo, ref)
        if not commit:
            # 形如分支名的 ref 可能在对象存在但不是 ref；用原值比对祖先关系会失败，
            # 这里统一记「不可解析」，继续看下一个候选。
            saw_unresolvable = True
            continue
        ok = is_ancestor(repo, commit, target_sha)
        if ok is None:
            saw_unresolvable = True
            continue
        if ok:
            state.integrated = True
            state.route = route
            state.commit = commit
            state.reason = "integrated"
            return state
        saw_not_ancestor = True

    state.reason = "object_unresolvable" if (saw_unresolvable and not saw_not_ancestor) else "not_ancestor"
    return state


def dependency_satisfied(
    upstream_task_ids: list[str],
    agent_go_dir: Path,
    repo: Optional[Path],
    target_branch: str,
    *,
    remote: Optional[str] = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """一组上游任务是否全部集成（ADR-026 §3.2.2 前置过滤 + §3.2.1 证明）。

    只取每个上游的**最后一个** task_id（最新 attempt，与卡片 `task_ids[-1]` 语义一致）。
    返回 (全部满足, 未满足明细[{task_id, reason, route, commit}])。
    """
    unmet: list[dict[str, Any]] = []
    for task_id in upstream_task_ids:
        task_dir = Path(agent_go_dir) / task_id if task_id else None
        state = check_integration(task_dir, repo, target_branch, remote=remote)
        if not state.integrated:
            unmet.append({
                "task_id": state.task_id or task_id,
                "reason": state.reason,
                "route": state.route,
                "commit": state.commit,
                "details": state.details,
            })
    return (not unmet), unmet
