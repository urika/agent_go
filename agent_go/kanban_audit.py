"""看板审计：逐卡核对看板与任务目录/交付分支的一致性（纯函数，无副作用）。

audit_cards(kanban_state, tasks_dir) -> {"orphans", "stale", "mismatched", "ok"}
每项 {"card_id": str, "reason": str}。

分类规则（按优先级，每卡只归一类）：
  1. orphans    —— 卡指向的 repo 路径或 task 目录不存在（含非 dict 坏卡）；
  2. mismatched —— 卡 status 与任务 meta.json status 不一致；
  3. stale      —— delivery 分支缺失、meta.json 不可读/非法等陈旧问题；
  4. ok         —— 其余（reason 为空串）。

坏数据容错：缺字段卡、空看板、None/垃圾输入一律不抛异常。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

__all__ = ["audit_cards"]


def _card_id(card: Any) -> str:
    """提取卡 id；坏卡返回 <unknown>（不抛异常）。"""
    if isinstance(card, dict):
        cid = card.get("id")
        if isinstance(cid, str) and cid.strip():
            return cid.strip()
    return "<unknown>"


def _git_ref_exists(repo: Path, branch: str) -> bool:
    """检查分支 ref 是否存在：先看 .git/refs/heads/<branch>，再看 packed-refs。

    只读文件系统，不跑 git 子进程（保持纯函数语义）。
    """
    if not branch:
        return False
    git_dir = repo / ".git"
    try:
        if git_dir.is_file():
            # worktree/submodule: .git 是文件，内容 "gitdir: <path>"
            first = git_dir.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            if not first or not first[0].startswith("gitdir:"):
                return False
            git_dir = Path(first[0][len("gitdir:"):].strip())
            if not git_dir.is_absolute():
                git_dir = (repo / git_dir).resolve()
        if not git_dir.is_dir():
            return False
    except OSError:
        return False
    try:
        if (git_dir / "refs" / "heads" / branch).exists():
            return True
        packed = git_dir / "packed-refs"
        if packed.exists():
            target = "refs/heads/" + branch
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or line.startswith("^"):
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == target:
                    return True
    except OSError:
        return False
    return False


def _load_meta(task_dir: Path) -> Optional[dict]:
    """读任务 meta.json；不存在/不可读/非法 JSON 返回 None。"""
    meta_path = task_dir / "meta.json"
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _audit_one_card(card: Any, tasks_dir: Path) -> dict:
    """审计单卡，返回 {"card_id", "reason"}（含归类所需信息见调用方）。"""
    card_id = _card_id(card)
    if not isinstance(card, dict):
        return {"card_id": card_id, "reason": "card_not_a_dict", "bucket": "orphans"}

    repo_raw = card.get("repo")
    repo = Path(repo_raw) if isinstance(repo_raw, str) and repo_raw.strip() else None
    if repo is not None and not repo.is_dir():
        return {"card_id": card_id, "reason": f"repo_missing:{repo}", "bucket": "orphans"}

    task_ids = card.get("task_ids")
    task_ids = [t for t in task_ids if isinstance(t, str) and t.strip()] if isinstance(task_ids, list) else []

    meta_status: Optional[str] = None
    card_status = card.get("status")
    for task_id in task_ids:
        task_dir = tasks_dir / task_id
        if not task_dir.is_dir():
            return {"card_id": card_id, "reason": f"task_dir_missing:{task_id}", "bucket": "orphans"}
        meta = _load_meta(task_dir)
        if meta is None:
            return {"card_id": card_id, "reason": f"meta_unreadable:{task_id}", "bucket": "stale"}
        status = meta.get("status")
        meta_status = status if isinstance(status, str) else ""
        # delivery 分支核对（仅当 meta 声明了分支）
        branch = meta.get("delivery_branch")
        if isinstance(branch, str) and branch.strip():
            if repo is None or not _git_ref_exists(repo, branch.strip()):
                return {"card_id": card_id, "reason": f"delivery_branch_missing:{task_id}:{branch}", "bucket": "stale"}
        # 卡 status 与 meta.status 一致性（卡未填 status 则跳过该检查）
        if isinstance(card_status, str) and card_status.strip() and card_status.strip() != meta_status:
            return {"card_id": card_id, "reason": f"status_mismatch:{task_id}:card={card_status.strip()}/meta={meta_status}", "bucket": "mismatched"}

    if not task_ids and repo is None:
        # 无 repo 也无 task：讨论卡等正常形态，视为 ok
        pass
    return {"card_id": card_id, "reason": "", "bucket": "ok"}


def audit_cards(kanban_state: Any, tasks_dir: Any) -> dict:
    """核对看板卡片与任务目录/交付分支的一致性。

    参数:
      kanban_state: 看板 dict（{"cards": [...]}）；None/非法结构按空看板处理。
      tasks_dir:    任务根目录（str 或 Path），其下每个 task_id 一个子目录。

    返回:
      {"orphans": [...], "stale": [...], "mismatched": [...], "ok": [...]}
      每项 {"card_id": str, "reason": str}；ok 项 reason 为空串。
      archived 卡片跳过（不参与审计）。
    """
    result: dict = {"orphans": [], "stale": [], "mismatched": [], "ok": []}
    root: Path
    try:
        root = Path(tasks_dir) if tasks_dir else Path(".")
    except TypeError:
        root = Path(".")

    cards: Any = None
    if isinstance(kanban_state, dict):
        cards = kanban_state.get("cards")
    if not isinstance(cards, list):
        return result

    for card in cards:
        if isinstance(card, dict) and card.get("archived") is True:
            continue
        entry = _audit_one_card(card, root)
        bucket = entry.pop("bucket")
        result[bucket].append(entry)

    return result
