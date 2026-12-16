"""tests/test_kanban_audit.py — audit_cards 四类判定与坏数据容错。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_go.kanban_audit import audit_cards


def _mk_repo(tmp_path: Path, name: str = "repo", branches=()) -> Path:
    repo = tmp_path / name
    for b in branches:
        ref = repo / ".git" / "refs" / "heads" / b
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text("0" * 40, encoding="utf-8")
    repo.mkdir(parents=True, exist_ok=True)
    return repo


def _mk_task(tasks_dir: Path, task_id: str, status: str = "done",
             delivery_branch: str | None = None) -> Path:
    task_dir = tasks_dir / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    meta = {"status": status}
    if delivery_branch is not None:
        meta["delivery_branch"] = delivery_branch
    (task_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return task_dir


def _assert_items(items, expected_ids):
    assert [it["card_id"] for it in items] == expected_ids
    for it in items:
        assert isinstance(it["reason"], str)


class TestOrphans:
    def test_repo_missing(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        state = {"cards": [{"id": "c1", "repo": str(tmp_path / "nope"), "task_ids": []}]}
        r = audit_cards(state, tasks_dir)
        _assert_items(r["orphans"], ["c1"])
        assert r["orphans"][0]["reason"].startswith("repo_missing")
        assert not r["stale"] and not r["mismatched"] and not r["ok"]

    def test_task_dir_missing(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        repo = _mk_repo(tmp_path)
        state = {"cards": [{"id": "c1", "repo": str(repo), "task_ids": ["t1"]}]}
        r = audit_cards(state, tasks_dir)
        _assert_items(r["orphans"], ["c1"])
        assert "task_dir_missing" in r["orphans"][0]["reason"]

    def test_non_dict_card(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        r = audit_cards({"cards": ["junk", 42, None]}, tasks_dir)
        _assert_items(r["orphans"], ["<unknown>", "<unknown>", "<unknown>"])
        assert all(it["reason"] == "card_not_a_dict" for it in r["orphans"])

    def test_tasks_dir_missing_still_orphans(self, tmp_path):
        state = {"cards": [{"id": "c1", "task_ids": ["t1"]}]}
        r = audit_cards(state, tmp_path / "nonexistent")
        _assert_items(r["orphans"], ["c1"])


class TestStale:
    def test_meta_unreadable(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        (tasks_dir / "t1").mkdir(parents=True)
        (tasks_dir / "t1" / "meta.json").write_text("{broken", encoding="utf-8")
        state = {"cards": [{"id": "c1", "task_ids": ["t1"]}]}
        r = audit_cards(state, tasks_dir)
        _assert_items(r["stale"], ["c1"])
        assert "meta_unreadable" in r["stale"][0]["reason"]

    def test_meta_not_dict(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        (tasks_dir / "t1").mkdir(parents=True)
        (tasks_dir / "t1" / "meta.json").write_text("[1,2]", encoding="utf-8")
        r = audit_cards({"cards": [{"id": "c1", "task_ids": ["t1"]}]}, tasks_dir)
        _assert_items(r["stale"], ["c1"])

    def test_delivery_branch_missing(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        repo = _mk_repo(tmp_path, branches=())  # no refs
        _mk_task(tasks_dir, "t1", status="done", delivery_branch="agent_go/t/1")
        state = {"cards": [{"id": "c1", "repo": str(repo), "task_ids": ["t1"]}]}
        r = audit_cards(state, tasks_dir)
        _assert_items(r["stale"], ["c1"])
        assert "delivery_branch_missing" in r["stale"][0]["reason"]

    def test_delivery_branch_missing_no_repo(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        _mk_task(tasks_dir, "t1", status="done", delivery_branch="agent_go/t/1")
        r = audit_cards({"cards": [{"id": "c1", "task_ids": ["t1"]}]}, tasks_dir)
        _assert_items(r["stale"], ["c1"])
        assert "delivery_branch_missing" in r["stale"][0]["reason"]

    def test_packed_refs_counted(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        repo = tmp_path / "repo"
        git_dir = repo / ".git"
        git_dir.mkdir(parents=True)
        (git_dir / "packed-refs").write_text(
            "# pack-refs with: peeled fully-peeled \n"
            + "0" * 40 + " refs/heads/agent_go/t/1\n", encoding="utf-8")
        _mk_task(tasks_dir, "t1", status="done", delivery_branch="agent_go/t/1")
        r = audit_cards({"cards": [{"id": "c1", "repo": str(repo), "task_ids": ["t1"]}]}, tasks_dir)
        assert r["stale"] == [] and r["orphans"] == [] and r["mismatched"] == []
        _assert_items(r["ok"], ["c1"])


class TestMismatched:
    def test_status_mismatch(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        _mk_task(tasks_dir, "t1", status="failed")
        state = {"cards": [{"id": "c1", "task_ids": ["t1"], "status": "done"}]}
        r = audit_cards(state, tasks_dir)
        _assert_items(r["mismatched"], ["c1"])
        assert "status_mismatch" in r["mismatched"][0]["reason"]

    def test_card_status_empty_skips_check(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        _mk_task(tasks_dir, "t1", status="failed")
        r = audit_cards({"cards": [{"id": "c1", "task_ids": ["t1"], "status": "  "}]}, tasks_dir)
        _assert_items(r["ok"], ["c1"])


class TestOk:
    def test_all_consistent_is_ok(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        repo = _mk_repo(tmp_path, branches=("agent_go/t/1",))
        _mk_task(tasks_dir, "t1", status="done", delivery_branch="agent_go/t/1")
        state = {"cards": [{"id": "c1", "repo": str(repo), "task_ids": ["t1"], "status": "done"}]}
        r = audit_cards(state, tasks_dir)
        _assert_items(r["ok"], ["c1"])
        assert r["ok"][0]["reason"] == ""
        assert not r["orphans"] and not r["stale"] and not r["mismatched"]

    def test_discussion_card_ok(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        r = audit_cards({"cards": [{"id": "c1", "title": "讨论"}]}, tasks_dir)
        _assert_items(r["ok"], ["c1"])

    def test_archived_skipped(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        state = {"cards": [{"id": "c1", "task_ids": ["nope"], "archived": True}]}
        r = audit_cards(state, tasks_dir)
        assert r["orphans"] == [] and r["ok"] == []


class TestBadInput:
    @pytest.mark.parametrize("state", [None, {}, {"cards": None}, {"cards": "x"}, "junk", 42, []])
    def test_empty_or_garbage_board(self, state, tmp_path):
        r = audit_cards(state, tmp_path)
        assert r == {"orphans": [], "stale": [], "mismatched": [], "ok": []}

    def test_missing_fields_card_is_ok(self, tmp_path):
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()
        r = audit_cards({"cards": [{}]}, tasks_dir)
        _assert_items(r["ok"], ["<unknown>"])

    def test_tasks_dir_none_uses_cwd(self):
        r = audit_cards({"cards": [{"id": "c1", "task_ids": ["__no_such_task__"]}]}, None)
        _assert_items(r["orphans"], ["c1"])