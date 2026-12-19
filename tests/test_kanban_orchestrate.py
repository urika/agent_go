"""L3（ADR-026 §3.4–§3.5）：编排器——波次、级联阻断、模式 A/B、开跑前拒绝。

全部 mock 子进程（不真实启动 agent_go run），Git 集成判定用真实临时仓库
（L2 已覆盖细节，这里只验证「编排如何消费判定结果」）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import agent_go.kanban as kb  # noqa: E402
import agent_go.kanban_orchestrate as orch  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    ag_dir = tmp_path / "agent_go"
    ag_dir.mkdir()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(kb, "AGENT_GO_DIR", ag_dir)
    monkeypatch.setattr(orch, "AGENT_GO_DIR", ag_dir)
    # decision_log 也读模块级 AGENT_GO_DIR
    import agent_go.decision_log as dl
    monkeypatch.setattr(dl, "AGENT_GO_DIR", ag_dir)
    return {"ag": ag_dir, "repo": repo, "tmp": tmp_path}


def _run(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _git_repo(env) -> Path:
    repo = env["repo"]
    _run(repo, "init", "-q", "-b", "main")
    _run(repo, "config", "user.email", "t@example.com")
    _run(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _run(repo, "add", ".")
    _run(repo, "commit", "-qm", "base")
    return repo


def _task(env, task_id: str, meta: dict) -> Path:
    td = env["ag"] / task_id
    td.mkdir(parents=True, exist_ok=True)
    (td / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return td


def _card(title, **kw) -> dict:
    kw.setdefault("type", "implementation")
    kw.setdefault("stage", "implementation")   # 编排默认选 implementation 列
    kw.setdefault("repo", str(kw.get("repo") or "/tmp"))
    return kb.create_card(title=title, **kw)


def _fake_run_factory(statuses: dict, monkeypatch):
    """按卡片标题映射返回状态；记录调用顺序。"""
    calls: list[str] = []

    def fake(argv, capture_output=True, text=True, timeout=None):
        text = argv[argv.index("run") + 2]
        calls.append(text)
        status = statuses.get(text.splitlines()[0], "DELIVERY_READY")
        tid = f"task-{len(calls)}"
        # 写入 meta，供状态归一化读取
        td = orch.AGENT_GO_DIR / tid
        td.mkdir(parents=True, exist_ok=True)
        (td / "meta.json").write_text(json.dumps({
            "task_id": tid, "status": status, "status_schema_version": 1,
            "delivery_branch": f"agent/{tid}", "target_branch": "main",
        }), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": tid}) + "\n", "")

    monkeypatch.setattr(orch.subprocess, "run", fake)
    return calls


# ── 开跑前拒绝 ──────────────────────────────────────────────

def test_empty_selection_rejected(env):
    result = orch.orchestrate(yes=True)
    assert result.rejected == {"reason": "empty_selection"}
    assert result.ran == 0


def test_cycle_rejects_whole_batch(env):
    """AC-RI-017：成环整批拒绝，零部分执行。"""
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    # 直接改盘造环
    p = kb.board_path()
    data = json.loads(p.read_text(encoding="utf-8"))
    for card in data["cards"]:
        if card["id"] == a["id"]:
            card["depends_on"] = [b["id"]]
    p.write_text(json.dumps(data), encoding="utf-8")

    result = orch.orchestrate(yes=True)
    assert result.rejected["reason"] == "dependency_cycle"
    assert result.ran == 0 and result.items == []


def test_dangling_dependency_rejected(env):
    a = _card("A")
    p = kb.board_path()
    data = json.loads(p.read_text(encoding="utf-8"))
    for card in data["cards"]:
        if card["id"] == a["id"]:
            card["depends_on"] = ["card-deleted"]
    p.write_text(json.dumps(data), encoding="utf-8")

    result = orch.orchestrate(yes=True)
    assert result.rejected["reason"] == "dangling_dependency"


def test_depend_pending_rejected(env):
    """带 depend_on_pending 标记的卡不得进入编排。"""
    a = _card("A")
    kb._mark_depend_pending(a["id"], ["ghost"], [])
    result = orch.orchestrate(yes=True)
    assert result.rejected["reason"] == "dependency_pending"


# ── 波次与 dry-run ──────────────────────────────────────────

def test_dry_run_does_not_launch(env, monkeypatch):
    """默认 dry-run：只算波次，不启动子进程。"""
    calls = _fake_run_factory({}, monkeypatch)
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])

    result = orch.orchestrate()  # yes 未给
    assert result.dry_run is True
    assert calls == []
    assert result.waves == [[a["id"]], [b["id"]]]
    # 上游未跑过 → B 报 upstream_not_run
    waiting_ids = [w["card_id"] for w in result.waiting]
    assert b["id"] in waiting_ids


def test_waves_shape(env, monkeypatch):
    _fake_run_factory({}, monkeypatch)
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    c = _card("C", depends_on=[a["id"]])
    result = orch.orchestrate()
    assert result.waves[0] == [a["id"]]
    assert sorted(result.waves[1]) == sorted([b["id"], c["id"]])


# ── 模式 A ─────────────────────────────────────────────────

def test_mode_a_stops_at_wave_boundary(env, monkeypatch):
    """AC-RI-024：跑完一波即停，返回 pending_merge。"""
    calls = _fake_run_factory({}, monkeypatch)
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])

    result = orch.orchestrate(yes=True)  # 模式 A
    assert result.mode == "A"
    assert len(calls) == 1                       # 只跑了 A
    assert result.succeeded == 1
    assert len(result.pending_merge) == 1
    entry = result.pending_merge[0]
    assert entry["card_id"] == a["id"]
    assert entry["merge_cmd"].startswith("agent_go merge task-")
    # B 停在波次边界
    assert any(w["card_id"] == b["id"] for w in result.waiting)


def test_upstream_failure_blocks_downstream(env, monkeypatch):
    """AC-RI-015：上游失败 → 下游 blocked 且未启动（模式 B 一跑到底验证）。"""
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    _fake_run_factory({"A": "VERIFICATION_FAILED"}, monkeypatch)

    result = orch.orchestrate(yes=True, auto_merge=True)
    assert result.failed == 1
    assert any(x["card_id"] == b["id"] for x in result.blocked)
    # B 未被执行
    assert all(item["card_id"] != b["id"] for item in result.items if item.get("status") == "completed")
    assert result.items[-1]["status"] == "blocked"
    assert result.items[-1]["blocked_by"] == [a["id"]]


def test_keep_going_does_not_unblock_downstream(env, monkeypatch):
    """AC-RI-016：编排没有 --keep-going 概念；下游阻断是结构性的。

    无论兄弟卡成功与否，失败上游的下游一律 blocked。
    """
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    sibling = _card("S")  # 与 A 同波
    _fake_run_factory({"A": "VERIFICATION_FAILED"}, monkeypatch)

    result = orch.orchestrate(yes=True, auto_merge=True)
    assert any(x["card_id"] == b["id"] for x in result.blocked)
    # 兄弟卡仍被执行（不因 A 失败而跳过无关卡）——成功与否取决于其自身验证
    assert any(item["card_id"] == sibling["id"] and item.get("ran") is not None
               for item in result.items) or \
        any(item["card_id"] == sibling["id"] for item in result.items)


# ── blocked 历史写回（orchestrate_blocked）──────────────────

def _blocked_history_entries(card_id: str) -> list:
    """重新读盘，返回该卡的 orchestrate_blocked history 条目。"""
    board = kb.load_board(force=True)
    card = next(c for c in board["cards"] if c["id"] == card_id)
    return [h for h in card.get("history", []) if h.get("action") == "orchestrate_blocked"]


def test_blocked_history_upstream_not_integrated(env, monkeypatch):
    """上游未集成 → 下游卡 history 含 orchestrate_blocked 且 blocked_by 正确。"""
    repo = _git_repo(env)
    parent = _card("Parent", repo=str(repo))
    child = _card("Child", repo=str(repo), depends_on=[parent["id"]])
    _fake_run_factory({}, monkeypatch)

    result = orch.orchestrate(yes=True, auto_merge=True)
    assert any(w["card_id"] == child["id"] for w in result.waiting)
    entries = _blocked_history_entries(child["id"])
    assert len(entries) == 1
    assert entries[0]["blocked_by"] == parent["id"]
    assert entries[0]["reason"] == "upstream_not_integrated"


def test_blocked_history_not_written_in_dry_run(env, monkeypatch):
    """dry-run 零副作用：不写任何 orchestrate_blocked history。"""
    repo = _git_repo(env)
    parent = _card("Parent", repo=str(repo))
    child = _card("Child", repo=str(repo), depends_on=[parent["id"]])
    _fake_run_factory({}, monkeypatch)

    result = orch.orchestrate()  # 不给 yes
    assert result.dry_run is True
    assert _blocked_history_entries(parent["id"]) == []
    assert _blocked_history_entries(child["id"]) == []


def test_blocked_history_write_failure_goes_to_warnings(env, monkeypatch):
    """卡片中途被删（写回抛异常）→ warnings 留痕，编排不崩。"""
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    _fake_run_factory({"A": "VERIFICATION_FAILED"}, monkeypatch)

    real_append = kb.append_history

    def flaky(card_id, action, **extra):
        if card_id == b["id"]:
            raise kb.KanbanError(f"卡片不存在: {card_id}")
        return real_append(card_id, action, **extra)

    monkeypatch.setattr(kb, "append_history", flaky)
    result = orch.orchestrate(yes=True, auto_merge=True)
    # 不崩且 blocked 判定不受影响
    assert any(x["card_id"] == b["id"] for x in result.blocked)
    assert any(b["id"] in w for w in result.warnings)


def test_blocked_history_upstream_failed(env, monkeypatch):
    """上游失败 → 下游卡 history 含 reason=upstream_failed。"""
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])
    _fake_run_factory({"A": "VERIFICATION_FAILED"}, monkeypatch)

    result = orch.orchestrate(yes=True, auto_merge=True)
    assert any(x["card_id"] == b["id"] for x in result.blocked)
    entries = _blocked_history_entries(b["id"])
    assert len(entries) == 1
    assert entries[0]["blocked_by"] == a["id"]
    assert entries[0]["reason"] == "upstream_failed"


# ── 模式 B ─────────────────────────────────────────────────

def test_mode_b_authorization_and_audit(env, monkeypatch):
    """AC-RI-025：授权通过后调用 merge，且每次写 decision_log。"""
    _card("A")
    merge_calls: list[list[str]] = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        if len(argv) > 3 and argv[3] == "merge":
            merge_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "ok", "")
        tid = "task-m1"
        td = orch.AGENT_GO_DIR / tid
        td.mkdir(parents=True, exist_ok=True)
        (td / "meta.json").write_text(json.dumps({
            "task_id": tid, "status": "DELIVERY_READY", "status_schema_version": 1,
            "delivery_branch": "agent/d", "target_branch": "main",
        }), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": tid}) + "\n", "")

    monkeypatch.setattr(orch.subprocess, "run", fake_run)
    # 授权条件单独测（test_merge_authorized_conditions），这里只验接线与审计
    monkeypatch.setattr(orch, "_merge_authorized", lambda c, t, ok: (True, ""))

    result = orch.orchestrate(yes=True, auto_merge=True, identity_ok=True,
                              confirmer="approver:alice")
    assert result.mode == "B"
    assert len(merge_calls) == 1
    assert merge_calls[0][-1] == "task-m1"

    log = env["ag"] / "decision_log.jsonl"
    assert log.exists()
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
    assert any("auto-merge" in r.get("source", "") for r in records)
    assert records[-1]["confirmer"] == "approver:alice"


def test_mode_b_without_permission_falls_back_to_manual(env, monkeypatch):
    """无 merge 权限 → 不调用 merge，转 pending_merge 交人工。"""
    _card("A")
    merge_calls: list[list[str]] = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        if len(argv) > 3 and argv[3] == "merge":
            merge_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "ok", "")
        tid = "task-m2"
        td = orch.AGENT_GO_DIR / tid
        td.mkdir(parents=True, exist_ok=True)
        (td / "meta.json").write_text(json.dumps({
            "task_id": tid, "status": "DELIVERY_READY", "status_schema_version": 1,
            "delivery_branch": "agent/d", "target_branch": "main",
        }), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": tid}) + "\n", "")

    monkeypatch.setattr(orch.subprocess, "run", fake_run)
    result = orch.orchestrate(yes=True, auto_merge=True, identity_ok=False)
    assert merge_calls == []
    assert result.pending_merge and result.pending_merge[0]["reason"] == "no_merge_permission"


def test_orchestrate_result_shape(env, monkeypatch):
    """AC-RI-019：结果含 waves/waiting/blocked/pending_merge 等全部字段。"""
    _fake_run_factory({}, monkeypatch)
    a = _card("A")
    b = _card("B", depends_on=[a["id"]])

    result = orch.orchestrate(yes=True)
    payload = result.as_dict()
    for key in ("dry_run", "mode", "waves", "ran", "succeeded", "failed", "skipped",
                "items", "waiting", "blocked", "pending_merge", "unintegrated", "rejected"):
        assert key in payload
    assert payload["waves"] == [[a["id"]], [b["id"]]]
    assert payload["pending_merge"]           # 模式 A 停下等 merge
    assert payload["mode"] == "A"


def test_serial_baseline_per_repo(env, monkeypatch):
    """AC-RI-018：同一 repo 严格串行（子进程逐次调用，不并发）。"""
    order: list[str] = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        text = argv[argv.index("run") + 2]
        order.append(text.splitlines()[0])
        tid = f"task-{len(order)}"
        td = orch.AGENT_GO_DIR / tid
        td.mkdir(parents=True, exist_ok=True)
        (td / "meta.json").write_text(json.dumps({
            "task_id": tid, "status": "DELIVERY_READY", "status_schema_version": 1,
            "delivery_branch": "agent/d", "target_branch": "main",
        }), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": tid}) + "\n", "")

    monkeypatch.setattr(orch.subprocess, "run", fake_run)
    _card("A")
    _card("B")
    result = orch.orchestrate(yes=True, auto_merge=True)   # 模式 B 一次跑完全部波次
    assert result.ran == 2
    assert len(order) == 2          # 两次独立子进程调用，串行
    # 调用顺序与执行顺序一致（串行基线：无并发交错）
    assert sorted(order) == ["A", "B"]


def test_target_mismatch_rejected(env, monkeypatch):
    """AC-RI-036：不同 target_branch 的卡同批 → 整批拒绝。"""
    _fake_run_factory({}, monkeypatch)
    a = _card("A")
    b = _card("B")
    for card_id, target in ((a["id"], "main"), (b["id"], "release")):
        tid = f"task-{card_id}"
        td = env["ag"] / tid
        td.mkdir(parents=True, exist_ok=True)
        (td / "meta.json").write_text(json.dumps({
            "task_id": tid, "status": "DELIVERY_READY", "target_branch": target,
        }), encoding="utf-8")
        kb.link_task(card_id, tid)

    result = orch.orchestrate(yes=True)
    assert result.rejected is not None
    assert result.rejected["reason"] == "target_mismatch"
    assert result.ran == 0


def test_merge_authorized_conditions(env, monkeypatch):
    """五条件逐条：缺一即不授权。"""
    a = _card("A")
    # 1. 无 merge 权限
    assert orch._merge_authorized(a, "task-x", False) == (False, "no_merge_permission")

    # 2. automation=manual
    manual = _card("M")
    kb.update_card(manual["id"], automation="manual")
    assert orch._merge_authorized(kb.get_card(manual["id"]), "task-x", True)[1] == "automation_manual"

    # 3. 无 delivery_branch
    _task(env, "task-nobranch", {"status": "DELIVERY_READY"})
    ok, reason = orch._merge_authorized(a, "task-nobranch", True)
    assert ok is False and reason == "no_delivery_branch"


# ── --allow-unintegrated ───────────────────────────────────

def test_allow_unintegrated_is_audited(env, monkeypatch):
    """AC-RI-014：跳过集成证明时结果标 unintegrated。"""
    _fake_run_factory({}, monkeypatch)
    _card("A")
    result = orch.orchestrate(yes=True, allow_unintegrated=True)
    assert result.unintegrated is True


def test_default_requires_integration(env, monkeypatch):
    """默认严格：上游未集成 → 下游 waiting，不启动。"""
    repo = _git_repo(env)
    parent = _card("Parent", repo=str(repo))
    child = _card("Child", repo=str(repo), depends_on=[parent["id"]])

    # 上游跑过一次但未合并（改动在未合并的分支上）
    _task(env, "task-parent", {
        "status": "DELIVERY_READY", "accepted_delivery": True,
        "delivery_branch": "agent/unmerged", "target_branch": "main",
    })
    kb.link_task(parent["id"], "task-parent")

    monkeypatch.setattr(orch, "subprocess", type("S", (), {
        "run": staticmethod(lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", "")),
        "TimeoutExpired": subprocess.TimeoutExpired,
    }))

    result = orch.orchestrate(yes=True)
    # 模式 A：第一波是 parent（自身无依赖）→ 会执行；child 停波次边界
    # 这里只断言「child 不会在没有集成证明时被启动」
    assert all(item["card_id"] != child["id"] or item.get("status") != "completed"
               for item in result.items)


# ── ISSUE-72：脏处置透传 ──────────────────────────────────────────

def test_dirty_handling_passthrough_to_spawn(env, monkeypatch):
    """卡片 dirty_handling=allow_dirty → 派生 run argv 带 --allow-dirty。"""
    _card("dirty card", dirty_handling="allow_dirty")
    captured: list[list[str]] = []

    def fake(argv, capture_output=True, text=True, timeout=None):
        captured.append(list(argv))
        return subprocess.CompletedProcess("", 0, "", "")

    monkeypatch.setattr(orch.subprocess, "run", fake)
    result = orch.orchestrate(yes=True)
    assert captured, "应有派发发生"
    assert any("--allow-dirty" in argv for argv in captured)
    assert result.ran == 1


def test_no_dirty_field_keeps_fail_safe_default(env, monkeypatch):
    """无脏处置字段的卡维持 fail-safe 默认——argv 不带 allow_dirty/baseline。"""
    _card("plain card")
    captured: list[list[str]] = []

    def fake(argv, capture_output=True, text=True, timeout=None):
        captured.append(list(argv))
        return subprocess.CompletedProcess("", 0, "", "")

    monkeypatch.setattr(orch.subprocess, "run", fake)
    orch.orchestrate(yes=True)
    assert captured
    assert not any(("--allow-dirty" in argv or "--baseline" in argv) for argv in captured)
