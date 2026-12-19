"""本地后台队列批量执行（§7.13 后续）测试——mock 看板与子进程，零真实启动。"""
import json
import subprocess

import pytest

from agent_go import batch_runner
from agent_go.batch_runner import run_batch, select_cards


def _board(tmp_path, cards):
    board = {"schema": 1, "cards": cards}
    path = tmp_path / "kanban.json"
    path.write_text(json.dumps(board, ensure_ascii=False), encoding="utf-8")
    return path


def _card(cid, *, stage="implementation", ctype="implementation", repo="", **kw):
    base = {"id": cid, "title": f"卡片 {cid}", "type": ctype, "stage": stage, "repo": repo,
            "automation": "auto"}
    base.update(kw)
    return base


@pytest.fixture()
def kanban_board(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    path = _board(tmp_path, [
        _card("c-1", repo=str(repo)),
        _card("c-2", repo=str(repo), description="补充说明"),
        _card("c-3", repo=str(repo), automation="manual"),
        _card("c-4", repo=str(tmp_path / "missing")),          # repo 不存在 → 跳过
        _card("c-5", repo=str(repo), stage="design"),          # 不在 implementation 列
        _card("c-6", repo=str(repo), type="discussion"),       # 非可执行类型
        _card("c-7", repo=str(repo), archived=True),           # 已归档
    ])
    monkeypatch.setattr(batch_runner.kanban, "board_path", lambda: path)
    monkeypatch.setattr(batch_runner.kanban, "_board_cache", None, raising=False)
    return path, repo


def test_select_cards_filters(kanban_board):
    items = select_cards(stage="implementation", limit=10)
    assert [i.card_id for i in items] == ["c-1", "c-2", "c-3"]
    assert items[1].task.endswith("补充说明")            # 标题 + 描述
    assert [i.card_id for i in select_cards(limit=10, automation="manual")] == ["c-3"]
    assert [i.card_id for i in select_cards(limit=1)] == ["c-1"]
    assert select_cards(card_ids=["c-5"], limit=10)[0].card_id == "c-5"   # 显式指定不看列


def test_run_batch_dry_run_starts_nothing(kanban_board, monkeypatch):
    called = []
    monkeypatch.setattr(batch_runner.subprocess, "run", lambda *a, **k: called.append(a) or None)
    items = select_cards(limit=10)
    result = run_batch(items, dry_run=True)
    assert result.dry_run is True and result.ran == 0 and called == []
    assert [i["status"] for i in result.items] == ["planned"] * 3


def test_run_batch_serial_success_moves_card_to_operations(kanban_board, monkeypatch):
    moves, links, argv_seen = [], [], []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        argv_seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": "task-ok"}) + "\n", "")

    monkeypatch.setattr(batch_runner.subprocess, "run", fake_run)
    monkeypatch.setattr(batch_runner, "_task_status", lambda tid: "DELIVERY_READY")
    monkeypatch.setattr(batch_runner.kanban, "dispatch_card",
                        lambda cid, tid, to_stage="", note="": moves.append((cid, tid, to_stage)))
    monkeypatch.setattr(batch_runner.kanban, "link_task", lambda cid, tid: links.append((cid, tid)))

    result = run_batch(select_cards(limit=2), dry_run=False)
    assert result.ran == 2 and result.succeeded == 2 and result.failed == 0
    assert moves == [("c-1", "task-ok", "operations"), ("c-2", "task-ok", "operations")]
    assert len(argv_seen) == 2                                  # 串行：逐张启动
    assert argv_seen[0][:4] == [argv_seen[0][0], "-m", "agent_go", "--json"]
    assert "--yes" in argv_seen[0] and argv_seen[0][argv_seen[0].index("--parallel") + 1] == "1"


def test_run_batch_failure_stops_unless_keep_going(kanban_board, monkeypatch):
    def fake_run(argv, capture_output=True, text=True, timeout=None):
        return subprocess.CompletedProcess(argv, 1, json.dumps({"task_id": "task-bad"}) + "\n", "")

    links = []
    monkeypatch.setattr(batch_runner.subprocess, "run", fake_run)
    monkeypatch.setattr(batch_runner, "_task_status", lambda tid: "VERIFICATION_FAILED")
    monkeypatch.setattr(batch_runner.kanban, "link_task", lambda cid, tid: links.append(cid))
    monkeypatch.setattr(batch_runner.kanban, "dispatch_card",
                        lambda *a, **k: pytest.fail("失败任务不应流转到 operations"))

    result = run_batch(select_cards(limit=3), dry_run=False)
    assert result.ran == 1 and result.failed == 1               # 默认失败即停
    assert links == ["c-1"]

    result = run_batch(select_cards(limit=3), dry_run=False, keep_going=True)
    assert result.ran == 3 and result.failed == 3
    assert links == ["c-1", "c-1", "c-2", "c-3"]   # 两轮各自的链接调用


def test_run_batch_timeout_and_spawn_failure(kanban_board, monkeypatch):
    def fake_timeout(argv, **k):
        raise subprocess.TimeoutExpired(argv, 10)
    monkeypatch.setattr(batch_runner.subprocess, "run", fake_timeout)
    result = run_batch(select_cards(limit=1), dry_run=False, timeout=10)
    assert result.items[0]["status"] == "timeout" and result.failed == 1

    def fake_oserror(argv, **k):
        raise OSError("spawn boom")
    monkeypatch.setattr(batch_runner.subprocess, "run", fake_oserror)
    result = run_batch(select_cards(limit=1), dry_run=False)
    assert result.items[0]["status"] == "spawn_failed" and result.failed == 1


def test_run_batch_flow_failure_does_not_rollback(kanban_board, monkeypatch):
    monkeypatch.setattr(batch_runner.subprocess, "run",
                        lambda argv, **k: subprocess.CompletedProcess(argv, 0,
                                                                      json.dumps({"task_id": "t"}), ""))
    monkeypatch.setattr(batch_runner, "_task_status", lambda tid: "DELIVERY_READY")

    def boom(*_a, **_k):
        raise RuntimeError("kanban 写失败")
    monkeypatch.setattr(batch_runner.kanban, "dispatch_card", boom)
    result = run_batch(select_cards(limit=1), dry_run=False)
    assert result.succeeded == 1 and result.failed == 0          # 流转失败不回滚任务


_VALID_SPEC = (
    "# Task Spec: 导出模块\n\n"
    "## 1. 目标（做什么）\n实现订单导出的完整功能，覆盖分页与筛选参数。\n\n"
    "## 2. 动机（为什么）\n运营需要按条件导出订单数据用于对账。\n\n"
    "## 3. 范围（动哪里，不动哪里）\n只改 agent_go/export.py 与对应测试文件，不动数据库表结构。\n\n"
    "## 5. 验收标准（怎么算做完）\n"
    "- [ ] AC-001 导出可用：`pytest tests/test_export.py::test_export`\n"
)


def test_run_batch_passes_card_spec(kanban_board, monkeypatch, tmp_path):
    """通过 L1 的 Spec 必须传给执行链（与 Web dispatch 共用同一份预检）。"""
    from agent_go.batch_runner import BatchItem

    spec = tmp_path / "task.md"
    spec.write_text(_VALID_SPEC, encoding="utf-8")
    seen = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": "task-spec"}) + "\n", "")

    monkeypatch.setattr(batch_runner.subprocess, "run", fake_run)
    monkeypatch.setattr(batch_runner, "_task_status", lambda tid: "DELIVERY_READY")
    monkeypatch.setattr(batch_runner.kanban, "dispatch_card", lambda *a, **k: None)

    item = BatchItem(card_id="c-1", title="t", repo=str(tmp_path), task="x",
                     spec_path=str(spec))
    run_batch([item], dry_run=False)
    idx = seen[0].index("--spec")
    assert seen[0][idx + 1] == str(spec)


def test_run_batch_skips_spec_failing_l1(kanban_board, monkeypatch, tmp_path):
    """AC-RI-035：未过 L1 的 Spec 不传 --spec（按描述派发），与 dispatch 结论一致。"""
    from agent_go.batch_runner import BatchItem
    from agent_go.web_kanban import _usable_card_spec

    spec = tmp_path / "thin.md"
    spec.write_text("# Task Spec: 空壳\n\n## 1. 目标（做什么）\n导出。\n", encoding="utf-8")

    # 两条路径对同一份坏 Spec 的结论必须一致（都为空 = 不传 --spec）
    assert _usable_card_spec(str(spec), str(tmp_path), "c-1") == ""

    seen = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": "task-thin"}) + "\n", "")

    monkeypatch.setattr(batch_runner.subprocess, "run", fake_run)
    monkeypatch.setattr(batch_runner, "_task_status", lambda tid: "DELIVERY_READY")
    monkeypatch.setattr(batch_runner.kanban, "dispatch_card", lambda *a, **k: None)

    item = BatchItem(card_id="c-1", title="t", repo=str(tmp_path), task="x",
                     spec_path=str(spec))
    run_batch([item], dry_run=False)
    assert "--spec" not in seen[0]


def test_batch_item_as_dict_includes_spec_path():
    """AC-RI-034：JSON 输出与审计需要 spec_path。"""
    from agent_go.batch_runner import BatchItem

    item = BatchItem(card_id="c-1", title="t", repo="/tmp", task="x",
                     spec_path="/tmp/spec.md")
    assert item.as_dict()["spec_path"] == "/tmp/spec.md"


def test_batch_passes_spec_and_keeps_semantics(kanban_board, monkeypatch, tmp_path):
    """AC-RI-020：`batch` 的既有语义不变——失败即停 / `--keep-going` 继续，
    同时 `spec_path` 进入 argv 且 `as_dict` 输出该字段。"""
    from agent_go.batch_runner import BatchItem

    spec = tmp_path / "ok.md"
    spec.write_text(_VALID_SPEC, encoding="utf-8")

    seen: list[list[str]] = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        seen.append(list(argv))
        # 第一个任务失败，第二个成功
        code = 1 if len(seen) == 1 else 0
        tid = f"task-{len(seen)}"
        return subprocess.CompletedProcess(argv, code, json.dumps({"task_id": tid}) + "\n", "")

    monkeypatch.setattr(batch_runner.subprocess, "run", fake_run)
    monkeypatch.setattr(batch_runner, "_task_status", lambda tid: "VERIFICATION_FAILED"
                        if tid == "task-1" else "DELIVERY_READY")
    monkeypatch.setattr(batch_runner.kanban, "dispatch_card", lambda *a, **k: None)

    items = [
        BatchItem(card_id="c-1", title="A", repo=str(tmp_path), task="x", spec_path=str(spec)),
        BatchItem(card_id="c-2", title="B", repo=str(tmp_path), task="y", spec_path=str(spec)),
    ]

    # 默认失败即停：只跑第一个
    seen.clear()
    result = run_batch(items, dry_run=False)
    assert len(seen) == 1
    assert result.failed == 1
    assert "--spec" in seen[0]                       # spec_path 进入 argv

    # --keep-going：两个都跑
    seen.clear()
    result2 = run_batch(items, dry_run=False, keep_going=True)
    assert len(seen) == 2
    assert result2.ran == 2
    # as_dict 含 spec_path（RI-REQ-016）
    assert result2.items[0]["spec_path"] == str(spec)


def test_run_batch_skips_missing_spec(kanban_board, monkeypatch, tmp_path):
    """spec_path 不存在时不传 --spec（不阻断任务）。"""
    from agent_go.batch_runner import BatchItem

    seen = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": "task-nospec"}) + "\n", "")

    monkeypatch.setattr(batch_runner.subprocess, "run", fake_run)
    monkeypatch.setattr(batch_runner, "_task_status", lambda tid: "DELIVERY_READY")
    monkeypatch.setattr(batch_runner.kanban, "dispatch_card", lambda *a, **k: None)

    item = BatchItem(card_id="c-1", title="t", repo=str(tmp_path), task="x",
                     spec_path=str(tmp_path / "missing.md"))
    run_batch([item], dry_run=False)
    assert "--spec" not in seen[0]


# ── ISSUE-72：脏处置透传 ──────────────────────────────────────────

def _item_with_dirty(dirty: str = ""):
    from agent_go.batch_runner import BatchItem
    return BatchItem(card_id="c1", title="t", repo="/tmp", task="任务文本",
                     stage="implementation", automation="pending",
                     spec_path="", dirty_handling=dirty)


def test_batch_item_dirty_passthrough_argv(monkeypatch, tmp_path):
    """dirty_handling=allow_dirty → 派生 argv 带 --allow-dirty（ISSUE-72）。"""
    import subprocess as sp
    from agent_go import batch_runner as br
    item = _item_with_dirty("allow_dirty")
    seen: list[list[str]] = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        seen.append(list(argv))
        return sp.CompletedProcess(argv, 0, json.dumps({"task_id": "t-x"}) + "\n", "")

    monkeypatch.setattr(br.subprocess, "run", fake_run)
    monkeypatch.setattr(br, "_task_status", lambda tid: "DELIVERY_READY")
    br.run_batch([item], dry_run=False)
    assert seen and "--allow-dirty" in seen[0]


def test_batch_item_no_dirty_keeps_default(monkeypatch):
    """无脏处置字段 → argv 不带 allow_dirty/baseline（fail-safe 默认不变）。"""
    import subprocess as sp
    from agent_go import batch_runner as br
    item = _item_with_dirty("")
    seen: list[list[str]] = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        seen.append(list(argv))
        return sp.CompletedProcess(argv, 0, json.dumps({"task_id": "t-x"}) + "\n", "")

    monkeypatch.setattr(br.subprocess, "run", fake_run)
    monkeypatch.setattr(br, "_task_status", lambda tid: "DELIVERY_READY")
    br.run_batch([item], dry_run=False)
    assert seen and not any("--allow-dirty" in a or "--baseline" in a for a in seen)
