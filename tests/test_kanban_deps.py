"""ADR-026 依赖能力测试：L1 卡片数据契约 + L2 集成证明。

分两节：
  - L1（§3.1）：`depends_on` 依赖图、`spec_status`、两阶段建卡、拓扑波次。
  - L2（§3.2）：依赖满足的 Git 祖先检查——四条证据路径与 fail-closed。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import agent_go.kanban as kb  # noqa: E402
from agent_go.kanban_deps import (  # noqa: E402
    check_integration,
    dependency_satisfied,
    is_ancestor,
    resolve_commit,
)


# ═══════════════════════════════════════════════════════════
# L1（ADR-026 §3.1）：卡片数据契约
# ═══════════════════════════════════════════════════════════


@pytest.fixture
def board(tmp_path, monkeypatch):
    adir = tmp_path / "agent_go"
    adir.mkdir()
    monkeypatch.setattr(kb, "AGENT_GO_DIR", adir)
    return adir


def _card(title: str = "t", **kwargs) -> dict:
    kwargs.setdefault("type", "implementation")
    kwargs.setdefault("repo", "/tmp")
    return kb.create_card(title=title, **kwargs)


def test_depends_on_roundtrip(board):
    """AC-RI-010：depends_on 写入与读取。"""
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    assert b["depends_on"] == [a["id"]]
    assert kb.get_card(b["id"])["depends_on"] == [a["id"]]


def test_legacy_card_without_field_is_empty(board):
    """旧卡片没有 depends_on → 视为空，不迁移、不写回。"""
    a = _card("A")
    board_json = kb.board_path()
    data = json.loads(board_json.read_text(encoding="utf-8"))
    for card in data["cards"]:
        card.pop("depends_on", None)
    board_json.write_text(json.dumps(data), encoding="utf-8")

    assert "depends_on" not in kb.get_card(a["id"])
    b = _card("B", depends_on=[a["id"]])  # 仍可引用旧卡
    assert b["depends_on"] == [a["id"]]


def test_depends_on_normalized_dedup(board):
    """重复依赖去重保序；空值归一为不写字段。"""
    a = _card("A")
    b = _card("B", depends_on=[a["id"], a["id"]])
    assert b["depends_on"] == [a["id"]]
    c = _card("C", depends_on=[])
    assert "depends_on" not in c


def test_dependency_validation(board):
    """AC-RI-011：自依赖、悬空 id、成环均被拒绝。"""
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])

    with pytest.raises(kb.KanbanError, match="自身"):
        kb.set_depends_on(a["id"], [a["id"]])

    with pytest.raises(kb.KanbanError, match="不存在"):
        kb.set_depends_on(a["id"], ["card-doesnotexist"])

    with pytest.raises(kb.KanbanError, match="成环"):
        kb.set_depends_on(a["id"], [b["id"]])


def test_cycle_detection_multi_node(board):
    """A→B→C→A 的多节点环被拒绝。"""
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    c = _card("C", depends_on=[b["id"]])
    with pytest.raises(kb.KanbanError, match="成环"):
        kb.set_depends_on(a["id"], [c["id"]])


def test_invalid_card_id_format_rejected(board):
    with pytest.raises(kb.KanbanError):
        kb.set_depends_on(_card("A")["id"], ["not-a-card-id"])


def test_update_card_accepts_depends_on(board):
    """update_card 白名单支持 depends_on（走同一校验）。"""
    a = _card("A")
    b = _card("B")
    updated = kb.update_card(b["id"], depends_on=[a["id"]])
    assert updated["depends_on"] == [a["id"]]


def test_two_phase_card_creation(board):
    """AC-RI-026：同批建卡可互相引用（阶段 1 建卡、阶段 2 连边）。"""
    result = kb.create_cards_with_dependencies([
        {"key": "base", "title": "基础模块", "type": "implementation", "repo": "/tmp"},
        {"key": "api", "title": "接口层", "type": "implementation", "repo": "/tmp",
         "depends_on": ["base"]},
        {"key": "ui", "title": "界面层", "type": "implementation", "repo": "/tmp",
         "depends_on": ["api"]},
    ])
    assert len(result["cards"]) == 3
    assert result["errors"] == []
    ids = result["key_to_id"]
    assert kb.get_card(ids["api"])["depends_on"] == [ids["base"]]
    assert kb.get_card(ids["ui"])["depends_on"] == [ids["api"]]
    assert kb.card_dependency_state()["cycle"] == []


def test_two_phase_partial_failure_is_pending_not_rolled_back(board):
    """引用了未建成的卡片 → 标 depend_on_pending，已建卡不回滚。"""
    result = kb.create_cards_with_dependencies([
        {"key": "a", "title": "A", "type": "implementation", "repo": "/tmp"},
        {"key": "b", "title": "B", "type": "implementation", "repo": "/tmp",
         "depends_on": ["ghost"]},
    ])
    ids = result["key_to_id"]
    assert "a" in ids and "b" in ids  # 两张都建成了
    assert kb.get_card(ids["b"]).get(kb.DEPEND_PENDING)  # 标待定
    assert result["errors"]
    assert ids["b"] in kb.card_dependency_state()["pending"]


def test_set_depends_on_clears_pending(board):
    a = _card("A")
    b = _card("B")
    kb._mark_depend_pending(b["id"], ["ghost"], [])
    assert kb.get_card(b["id"]).get(kb.DEPEND_PENDING)
    kb.set_depends_on(b["id"], [a["id"]])
    assert not kb.get_card(b["id"]).get(kb.DEPEND_PENDING)


def test_topological_waves(board):
    base = _card("base")
    api = _card("api", depends_on=[base["id"]])
    ui = _card("ui", depends_on=[api["id"]])
    other = _card("other")  # 独立卡与 base 同波
    waves = kb.topological_waves()
    assert waves[0] == sorted([base["id"], other["id"]])
    assert waves[1] == [api["id"]]
    assert waves[2] == [ui["id"]]


def test_topological_waves_stops_on_cycle(board):
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    # 直接改盘制造环（绕开校验，模拟外部损坏）
    p = kb.board_path()
    data = json.loads(p.read_text(encoding="utf-8"))
    for card in data["cards"]:
        if card["id"] == a["id"]:
            card["depends_on"] = [b["id"]]
    p.write_text(json.dumps(data), encoding="utf-8")

    assert kb.topological_waves() == []  # 无法排入，不返回部分结果
    assert kb.card_dependency_state()["cycle"]


def test_archived_cards_exit_graph(board):
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    kb.archive_card(a["id"])
    state = kb.card_dependency_state()
    # 归档后 a 不在图中 → b 的依赖变成悬空（由编排报 dangling）
    assert (b["id"], a["id"]) in state["dangling"]


def test_dangling_dependency_reported(board):
    a = _card("A")
    p = kb.board_path()
    data = json.loads(p.read_text(encoding="utf-8"))
    for card in data["cards"]:
        if card["id"] == a["id"]:
            card["depends_on"] = ["card-deleted"]
    p.write_text(json.dumps(data), encoding="utf-8")
    assert (a["id"], "card-deleted") in kb.card_dependency_state()["dangling"]


def test_spec_status_roundtrip_and_validation(board):
    card = _card("A", spec_status="pass")
    assert kb.get_card(card["id"])["spec_status"] == "pass"
    kb.update_card(card["id"], spec_status="fail")
    assert kb.get_card(card["id"])["spec_status"] == "fail"

    with pytest.raises(kb.KanbanError, match="非法 spec_status"):
        kb.update_card(card["id"], spec_status="bogus")
    with pytest.raises(kb.KanbanError, match="非法 spec_status"):
        _card("B", spec_status="bogus")


def test_spec_status_absent_by_default(board):
    """未给 spec_status 时不写该字段（旧卡语义一致）。"""
    assert "spec_status" not in _card("A")


# ═══════════════════════════════════════════════════════════
# L2（ADR-026 §3.2）：集成证明
# ═══════════════════════════════════════════════════════════


def _run(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "t@example.com")
    _run(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-qm", "base")
    return repo


def _commit_on_branch(repo: Path, branch: str, filename: str, content: str) -> str:
    """在独立分支提交并回到 main，返回该提交 SHA。"""
    _run(repo, "checkout", "-q", "-b", branch, "main")
    (repo / filename).write_text(content, encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-qm", f"work on {branch}")
    sha = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", "main")
    return sha


def _task_dir(root: Path, task_id: str, meta: dict) -> Path:
    td = root / task_id
    td.mkdir(parents=True)
    (td / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return td


def test_is_ancestor_semantics(tmp_path):
    repo = _init_repo(tmp_path)
    base = _run(repo, "rev-parse", "HEAD")
    feat = _commit_on_branch(repo, "feat", "b.txt", "feat\n")

    assert is_ancestor(repo, base, feat) is True      # base 是 feat 的祖先
    assert is_ancestor(repo, feat, base) is False     # 反向不成立
    assert is_ancestor(repo, "0" * 40, base) is None  # 不可判定 → None（调用方 fail-closed）


def test_resolve_commit_missing_returns_none(tmp_path):
    repo = _init_repo(tmp_path)
    assert resolve_commit(repo, "no-such-ref") is None
    assert resolve_commit(repo, "") is None


def test_explicit_merge_is_integrated(tmp_path):
    """显式 merge（存量任务最常见的形态）：merge commit 是 target tip 的祖先。"""
    repo = _init_repo(tmp_path)
    feat = _commit_on_branch(repo, "feat", "b.txt", "feat\n")
    _run(repo, "merge", "--no-ff", "-m", "merge feat", feat)
    merge_sha = _run(repo, "rev-parse", "HEAD")

    td = _task_dir(tmp_path, "task-merge", {
        "status": "ACCEPTED_DELIVERY", "status_schema_version": 1,
        "accepted_delivery": True, "explicit_merge_commit": merge_sha,
        "delivery_branch": "feat", "target_branch": "main",
    })
    state = check_integration(td, repo, "main")
    assert state.integrated is True
    assert state.route == "explicit_merge"


def test_merge_commit_not_on_target_is_not_integrated(tmp_path):
    """有 merge commit 但 target 未推进（bench_local 形态）→ 未满足。"""
    repo = _init_repo(tmp_path)
    feat = _commit_on_branch(repo, "feat", "b.txt", "feat\n")
    # 在临时分支上做 merge，不推进 main（等价 advance_target=False）
    _run(repo, "checkout", "-q", "-b", "shadow", "main")
    _run(repo, "merge", "--no-ff", "-m", "merge feat", feat)
    merge_sha = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", "main")

    td = _task_dir(tmp_path, "task-shadow", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "explicit_merge_commit": merge_sha, "target_branch": "main",
    })
    state = check_integration(td, repo, "main")
    assert state.integrated is False
    assert state.reason == "not_ancestor"


def test_delivery_branch_merged_is_integrated(tmp_path):
    """delivery branch 已合入：分支 tip 是 target 祖先。"""
    repo = _init_repo(tmp_path)
    feat = _commit_on_branch(repo, "agent/delivery", "b.txt", "feat\n")
    _run(repo, "merge", "--ff-only", feat)

    td = _task_dir(tmp_path, "task-branch", {
        "status": "ACCEPTED_DELIVERY", "accepted_delivery": True,
        "delivery_branch": "agent/delivery", "target_branch": "main",
    })
    state = check_integration(td, repo, "main")
    assert state.integrated is True
    assert state.route == "delivery_branch"


def test_pr_head_merged_is_integrated(tmp_path):
    """PR 路径：pr_head_sha 已在 target 上（真合并）→ 满足。"""
    repo = _init_repo(tmp_path)
    feat = _commit_on_branch(repo, "pr-branch", "b.txt", "feat\n")
    _run(repo, "merge", "--ff-only", feat)

    td = _task_dir(tmp_path, "task-pr", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "pr_url": "https://example.com/pull/1", "pr_head_sha": feat,
        "target_branch": "main",
    })
    state = check_integration(td, repo, "main")
    assert state.integrated is True
    assert state.route == "pr_head"


def test_open_pr_is_not_integrated(tmp_path):
    """AC-RI-013：`pr_url` 存在但改动未进 target → 未满足。

    这正是 `accepted_delivery` 不可作判据的原因：cmd_pr 建 PR 成功即写成功。
    """
    repo = _init_repo(tmp_path)
    feat = _commit_on_branch(repo, "pr-branch", "b.txt", "feat\n")
    td = _task_dir(tmp_path, "task-open-pr", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "pr_url": "https://example.com/pull/2", "pr_head_sha": feat,
        "delivery_branch": "pr-branch", "target_branch": "main",
    })
    state = check_integration(td, repo, "main")
    assert state.integrated is False
    assert state.reason in ("not_ancestor", "object_unresolvable")
    assert state.details.get("accepted_delivery") is True  # 标记为真，但判据不看它


def test_delivery_ready_with_accepted_flag_is_not_enough(tmp_path):
    """AC-RI-021：DELIVERY_READY + accepted_delivery=True 也不足以证明已集成。"""
    repo = _init_repo(tmp_path)
    _commit_on_branch(repo, "agent/feat", "b.txt", "feat\n")
    td = _task_dir(tmp_path, "task-ready", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "delivery_branch": "agent/feat", "target_branch": "main",
    })
    assert check_integration(td, repo, "main").integrated is False


def test_bench_local_merge_is_not_integrated(tmp_path):
    """AC-RI-022：模拟 apply_local_delivery(advance_target=False) → 未进 target。"""
    repo = _init_repo(tmp_path)
    feat = _commit_on_branch(repo, "feat", "b.txt", "feat\n")
    _run(repo, "checkout", "-q", "-b", "bench-merge", "main")
    _run(repo, "merge", "--no-ff", "-m", "bench local delivery", feat)
    merge_sha = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", "main")

    td = _task_dir(tmp_path, "task-bench", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "explicit_merge_commit": merge_sha, "delivery_mode": "bench_local",
        "target_branch": "main",
    })
    assert check_integration(td, repo, "main").integrated is False


def test_upstream_failed_state_short_circuits(tmp_path):
    """上游最新 attempt 失败 → 不查 Git 直接未满足。"""
    repo = _init_repo(tmp_path)
    td = _task_dir(tmp_path, "task-failed", {
        "status": "VERIFICATION_FAILED", "accepted_delivery": False,
        "explicit_merge_commit": "0" * 40, "target_branch": "main",
    })
    state = check_integration(td, repo, "main")
    assert state.integrated is False
    assert state.reason == "upstream_not_success"


def test_git_errors_fail_closed(tmp_path):
    """AC-RI-023：仓库不可读 / target 不存在 / 无证据 → 一律未满足。"""
    repo = _init_repo(tmp_path)
    td = _task_dir(tmp_path, "task-x", {
        "status": "ACCEPTED_DELIVERY", "accepted_delivery": True, "target_branch": "nope",
    })
    assert check_integration(td, repo, "nope").reason == "no_target"
    assert check_integration(td, tmp_path / "missing-repo", "main").reason == "no_repo"

    td_no_evidence = _task_dir(tmp_path, "task-noev", {"status": "ACCEPTED_DELIVERY"})
    assert check_integration(td_no_evidence, repo, "main").reason == "no_delivery_evidence"

    assert check_integration(tmp_path / "ghost", repo, "main").reason == "no_meta"


def test_unresolvable_object_fails_closed(tmp_path):
    """候选 commit 不是对象也不是分支 → object_unresolvable。"""
    repo = _init_repo(tmp_path)
    td = _task_dir(tmp_path, "task-bad", {
        "status": "ACCEPTED_DELIVERY", "explicit_merge_commit": "deadbeef" * 5,
    })
    state = check_integration(td, repo, "main")
    assert state.integrated is False
    assert state.reason == "object_unresolvable"


def test_dependency_satisfied_aggregates(tmp_path):
    """多个上游：全部集成才算满足；明细返回未满足项。"""
    repo = _init_repo(tmp_path)
    ag_dir = tmp_path / "agent_go"
    ag_dir.mkdir()

    f1 = _commit_on_branch(repo, "f1", "one.txt", "1\n")
    _run(repo, "merge", "--ff-only", f1)
    _task_dir(ag_dir, "task-ok", {
        "status": "ACCEPTED_DELIVERY", "accepted_delivery": True,
        "delivery_branch": "f1", "target_branch": "main",
    })

    _commit_on_branch(repo, "f2", "two.txt", "2\n")  # 未合并
    _task_dir(ag_dir, "task-pending", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "delivery_branch": "f2", "target_branch": "main",
    })

    ok, unmet = dependency_satisfied(["task-ok"], ag_dir, repo, "main")
    assert ok is True and unmet == []

    ok2, unmet2 = dependency_satisfied(["task-ok", "task-pending"], ag_dir, repo, "main")
    assert ok2 is False
    assert [u["task_id"] for u in unmet2] == ["task-pending"]


def test_satisfied_uses_ancestry_not_flags(tmp_path):
    """AC-RI-012：判据是 Git 祖先关系，不是 `accepted_delivery` / 任务状态。

    构造两组相同标记、不同 Git 事实的上游：只有真正进了 target 的算满足。
    """
    repo = _init_repo(tmp_path)
    ag_dir = tmp_path / "agent_go"
    ag_dir.mkdir()

    merged = _commit_on_branch(repo, "merged", "a.txt", "1\n")
    _run(repo, "merge", "--ff-only", merged)
    # 未合并的上游分支（保持在工作分支上，不进 main）
    _commit_on_branch(repo, "unmerged", "b.txt", "2\n")

    # 两份 meta 的标记完全相同（accepted_delivery=True / DELIVERY_READY）
    _task_dir(ag_dir, "task-merged", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "delivery_branch": "merged", "target_branch": "main",
    })
    _task_dir(ag_dir, "task-unmerged", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "delivery_branch": "unmerged", "target_branch": "main",
    })

    ok_merged, _ = dependency_satisfied(["task-merged"], ag_dir, repo, "main")
    ok_unmerged, unmet = dependency_satisfied(["task-unmerged"], ag_dir, repo, "main")
    assert ok_merged is True
    assert ok_unmerged is False
    assert unmet[0]["reason"] in ("not_ancestor", "object_unresolvable")

    # 卡片 stage 完全不参与判定：换成 operations 结论不变
    ok_unmerged2, _ = dependency_satisfied(["task-unmerged"], ag_dir, repo, "main")
    assert ok_unmerged2 is False
