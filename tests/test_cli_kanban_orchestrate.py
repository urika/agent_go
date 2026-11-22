"""L4b（ADR-026 §3.7 / L4 设计）：`kanban orchestrate` 的 CLI 接线。

覆盖：默认 dry-run、`--yes` 才启动、退出码四态、JSON 结构与 `--auto-merge` 权限拒绝。
编排逻辑本身由 `test_kanban_orchestrate.py` 覆盖，这里只验接线。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import agent_go.kanban as kb  # noqa: E402
import agent_go.kanban_orchestrate as orch  # noqa: E402
from agent_go.cli import _build_parser, cmd_kanban_orchestrate  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    ag_dir = tmp_path / "agent_go"
    ag_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(kb, "AGENT_GO_DIR", ag_dir)
    monkeypatch.setattr(orch, "AGENT_GO_DIR", ag_dir)
    import agent_go.decision_log as dl
    monkeypatch.setattr(dl, "AGENT_GO_DIR", ag_dir)
    return {"ag": ag_dir, "repo": repo}


def _args(argv: list[str]):
    return _build_parser().parse_args(["kanban", "orchestrate", *argv])


def _card(title: str, repo: str, **kw) -> dict:
    kw.setdefault("type", "implementation")
    kw.setdefault("stage", "implementation")
    return kb.create_card(title=title, repo=repo, **kw)


def _no_launch(monkeypatch):
    """任何子进程调用都视为失败（dry-run 断言用）。"""
    def fake(*a, **k):
        raise AssertionError("dry-run 不应启动子进程")
    monkeypatch.setattr(orch.subprocess, "run", fake)


# ── 默认 dry-run ───────────────────────────────────────────

def test_default_dry_run(env, monkeypatch, capsys):
    """AC-RI-027：不给 --yes 只列计划，不启动任何任务。"""
    _no_launch(monkeypatch)
    _card("A", str(env["repo"]))

    cmd_kanban_orchestrate(_args([]))
    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "波次 1" in out
    assert "确认执行请加 --yes" in out


def test_yes_launches(env, monkeypatch):
    """给 --yes 才真启动（子进程被调用）。"""
    launched: list[list[str]] = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        launched.append(list(argv))
        tid = "task-1"
        td = orch.AGENT_GO_DIR / tid
        td.mkdir(parents=True, exist_ok=True)
        (td / "meta.json").write_text(json.dumps({
            "task_id": tid, "status": "DELIVERY_READY", "status_schema_version": 1,
            "delivery_branch": "agent/d", "target_branch": "main",
        }), encoding="utf-8")
        import subprocess as sp
        return sp.CompletedProcess(argv, 0, json.dumps({"task_id": tid}) + "\n", "")

    monkeypatch.setattr(orch.subprocess, "run", fake_run)
    _card("A", str(env["repo"]))
    cmd_kanban_orchestrate(_args(["--yes"]))
    assert len(launched) == 1


# ── JSON 输出 ─────────────────────────────────────────────

def test_json_shape(env, monkeypatch, capsys):
    """AC-RI-029：--json 输出含 waves/waiting/blocked/pending_merge。"""
    _no_launch(monkeypatch)
    _card("A", str(env["repo"]))
    cmd_kanban_orchestrate(_args(["--json"]))
    payload = json.loads(capsys.readouterr().out)
    for key in ("dry_run", "mode", "waves", "waiting", "blocked", "pending_merge",
                "items", "unintegrated", "rejected"):
        assert key in payload
    assert payload["dry_run"] is True
    assert payload["mode"] == "A"


# ── 退出码 ────────────────────────────────────────────────

def test_exit_codes(env, monkeypatch, capsys):
    """AC-RI-028：0=正常，2=开跑前拒绝/用法错误。"""
    _no_launch(monkeypatch)

    # 空选 → 拒绝 → 2
    with pytest.raises(SystemExit) as exc:
        cmd_kanban_orchestrate(_args(["--json"]))
    assert exc.value.code == 2
    capsys.readouterr()

    # 有卡、dry-run → 0（不抛 SystemExit）
    _card("A", str(env["repo"]))
    cmd_kanban_orchestrate(_args(["--json"]))
    capsys.readouterr()


def test_exit_code_on_cycle(env, monkeypatch, capsys):
    """成环 → 整批拒绝 → 退出码 2，且错误信息含 cycle。"""
    _no_launch(monkeypatch)
    a = _card("A", str(env["repo"]))
    b = _card("B", str(env["repo"]), depends_on=[a["id"]])
    board = kb.board_path()
    data = json.loads(board.read_text(encoding="utf-8"))
    for card in data["cards"]:
        if card["id"] == a["id"]:
            card["depends_on"] = [b["id"]]
    board.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        cmd_kanban_orchestrate(_args([]))
    assert exc.value.code == 2
    assert "dependency_cycle" in (capsys.readouterr().out + capsys.readouterr().err)



# ── 模式 B 权限 ───────────────────────────────────────────

def test_auto_merge_requires_merge_permission(env, monkeypatch, capsys):
    """AC-RI-032：无 merge 权限时拒绝（不静默降级为模式 A）。"""
    _no_launch(monkeypatch)
    import agent_go.cli as cli
    monkeypatch.setattr(cli, "_orchestrate_identity", lambda: (False, "operator:bob"))
    _card("A", str(env["repo"]))

    with pytest.raises(SystemExit) as exc:
        cmd_kanban_orchestrate(_args(["--auto-merge"]))
    assert exc.value.code == 2
    assert "merge 权限" in (capsys.readouterr().out + capsys.readouterr().err)


def test_auto_merge_with_permission_runs_mode_b(env, monkeypatch, capsys):
    """有 merge 权限时进入模式 B（dry-run 也标 mode=B）。"""
    _no_launch(monkeypatch)
    import agent_go.cli as cli
    monkeypatch.setattr(cli, "_orchestrate_identity", lambda: (True, "approver:alice"))
    _card("A", str(env["repo"]))

    cmd_kanban_orchestrate(_args(["--auto-merge", "--json"]))
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "B"


# ── 危险开关标记 ──────────────────────────────────────────

def test_allow_unintegrated_is_marked(env, monkeypatch, capsys):
    """AC-RI-014：JSON 结果必须带 unintegrated 标记。"""
    _no_launch(monkeypatch)
    _card("A", str(env["repo"]))
    cmd_kanban_orchestrate(_args(["--allow-unintegrated", "--json"]))
    payload = json.loads(capsys.readouterr().out)
    assert payload["unintegrated"] is True


def test_pending_merge_carries_merge_cmd(env, monkeypatch, capsys):
    """模式 A 停下时给出可直接复制的 merge 命令。"""
    import subprocess as sp

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        tid = "task-9"
        td = orch.AGENT_GO_DIR / tid
        td.mkdir(parents=True, exist_ok=True)
        (td / "meta.json").write_text(json.dumps({
            "task_id": tid, "status": "DELIVERY_READY", "status_schema_version": 1,
            "delivery_branch": "agent/d", "target_branch": "main",
        }), encoding="utf-8")
        return sp.CompletedProcess(argv, 0, json.dumps({"task_id": tid}) + "\n", "")

    monkeypatch.setattr(orch.subprocess, "run", fake_run)
    _card("A", str(env["repo"]))
    cmd_kanban_orchestrate(_args(["--yes", "--json"]))
    payload = json.loads(capsys.readouterr().out)
    assert payload["pending_merge"]
    assert payload["pending_merge"][0]["merge_cmd"] == "agent_go merge task-9"
