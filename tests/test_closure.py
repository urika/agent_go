# -*- coding: utf-8 -*-
"""tests/test_closure.py — closure/v1 核心模块与 CLI 子命令组全量测试。

覆盖：
1) load_closure：正常加载 / 文件缺失 / 坏 JSON（不抛异常）
2) validate_closure：合法通过、缺 goal、缺 commits、goal 非字符串、commits 非列表、
   data 非 dict、未知/可选键容忍、返回错误清单而非抛异常
3) scan：临时 AGENT_GO_DIR 下合法/损坏/缺失三态计数 + --json 可解析
4) schema：export_schema() version='closure/v1' + `agent_go closure schema --json` 可解析

AGENT_GO_DIR 一律通过 monkeypatch 指向 tmp_path，不写真实 HOME。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_go import closure as closure_mod
from agent_go import config as config_mod
from agent_go.commands import closure as closure_cmd


def _run_cmd(args):
    """跑 cmd_closure，返回退出码。"""
    with pytest.raises(SystemExit) as ei:
        closure_cmd.cmd_closure(args)
    return ei.value.code


def _json_out(capsys):
    """解析 console.data 打到 stdout 的 JSON。"""
    text = capsys.readouterr().out
    return json.loads(text)


# ── ① load_closure ───────────────────────────────────────────


class TestLoadClosure:
    def test_load_valid(self, tmp_path):
        data = {"goal": "g", "commits": ["abc"]}
        (tmp_path / "closure.json").write_text(json.dumps(data), encoding="utf-8")
        assert closure_mod.load_closure(tmp_path) == data

    def test_load_missing_returns_none(self, tmp_path):
        assert closure_mod.load_closure(tmp_path) is None

    def test_load_missing_dir_returns_none(self, tmp_path):
        assert closure_mod.load_closure(tmp_path / "no_such_dir") is None

    def test_load_bad_json_returns_error_dict(self, tmp_path):
        (tmp_path / "closure.json").write_text("{not json", encoding="utf-8")
        result = closure_mod.load_closure(tmp_path)
        assert isinstance(result, dict)
        assert "error" in result
        assert "parse failed" in result["error"]

    def test_load_non_dict_json(self, tmp_path):
        (tmp_path / "closure.json").write_text("[1, 2]", encoding="utf-8")
        assert closure_mod.load_closure(tmp_path) == [1, 2]


# ── ② validate_closure ───────────────────────────────────────


class TestValidateClosure:
    def test_valid_passes(self):
        ok, errors = closure_mod.validate_closure({"goal": "g", "commits": ["a"]})
        assert ok is True
        assert errors == []

    def test_missing_goal(self):
        ok, errors = closure_mod.validate_closure({"commits": []})
        assert ok is False
        assert any("goal" in e for e in errors)

    def test_missing_commits(self):
        ok, errors = closure_mod.validate_closure({"goal": "g"})
        assert ok is False
        assert any("commits" in e for e in errors)

    def test_goal_not_string(self):
        ok, errors = closure_mod.validate_closure({"goal": 123, "commits": []})
        assert ok is False
        assert any("goal" in e and "str" in e for e in errors)

    def test_commits_not_list(self):
        ok, errors = closure_mod.validate_closure({"goal": "g", "commits": "abc"})
        assert ok is False
        assert any("commits" in e and "list" in e for e in errors)

    def test_data_not_dict(self):
        for bad in (None, "str", 42, ["list"], 3.14):
            ok, errors = closure_mod.validate_closure(bad)
            assert ok is False
            assert any("not a dict" in e for e in errors)

    def test_optional_keys_tolerated(self):
        data = {
            "goal": "g", "commits": ["a"],
            "side_effects": [], "root_cause": "x", "unfinished": ["y"],
            "schema": "closure/v1", "task_id": "task-1", "gates": {},
            "commit": {"sha": "abc"}, "root_causes": ["r"],
            "review_decision": "approve", "recorded_at": "2026-12-15",
        }
        ok, errors = closure_mod.validate_closure(data)
        assert ok is True
        assert errors == []

    def test_optional_key_wrong_type_reported(self):
        ok, errors = closure_mod.validate_closure(
            {"goal": "g", "commits": [], "side_effects": "not-a-list"})
        assert ok is False
        assert any("side_effects" in e for e in errors)

    def test_unknown_keys_tolerated(self):
        ok, errors = closure_mod.validate_closure(
            {"goal": "g", "commits": [], "brand_new_key": {"x": 1}})
        assert ok is True
        assert errors == []

    def test_returns_list_not_exception(self):
        # 多种坏输入均返回 (bool, list)，不抛异常
        for bad in ({}, {"goal": None}, {"commits": {}}, "junk", 7):
            ok, errors = closure_mod.validate_closure(bad)
            assert isinstance(ok, bool)
            assert isinstance(errors, list)
            assert all(isinstance(e, str) for e in errors)


# ── ③ scan（CLI 层，AGENT_GO_DIR 注入 tmp_path）──────────────


@pytest.fixture
def agent_dir(tmp_path, monkeypatch):
    d = tmp_path / "agent_go_home"
    d.mkdir()
    monkeypatch.setattr(config_mod, "AGENT_GO_DIR", d)
    return d


def _make_task(agent_dir, name, content=None):
    td = agent_dir / name
    td.mkdir()
    if content is not None:
        (td / "closure.json").write_text(content, encoding="utf-8")
    return td


class TestScan:
    def test_three_state_counts(self, agent_dir, capsys):
        _make_task(agent_dir, "task-ok", json.dumps({"goal": "g", "commits": ["a"]}))
        _make_task(agent_dir, "task-bad", "{broken json")
        _make_task(agent_dir, "task-missing")
        _make_task(agent_dir, "task-invalid", json.dumps({"goal": 1}))
        code = _run_cmd(SimpleNamespace(closure_action="scan", json_mode=True))
        assert code == 0
        result = _json_out(capsys)
        assert result["counts"] == {"valid": 1, "corrupt": 2, "missing": 1}
        assert result["total"] == 4
        states = {t["task_id"]: t["state"] for t in result["tasks"]}
        assert states == {"task-ok": "valid", "task-bad": "corrupt",
                          "task-missing": "missing", "task-invalid": "corrupt"}

    def test_empty_dir(self, agent_dir, capsys):
        code = _run_cmd(SimpleNamespace(closure_action="scan", json_mode=True))
        assert code == 0
        result = _json_out(capsys)
        assert result["counts"] == {"valid": 0, "corrupt": 0, "missing": 0}
        assert result["total"] == 0

    def test_human_readable_output(self, agent_dir, capsys):
        _make_task(agent_dir, "task-ok", json.dumps({"goal": "g", "commits": []}))
        _make_task(agent_dir, "task-missing")
        code = _run_cmd(SimpleNamespace(closure_action="scan", json_mode=False))
        assert code == 0
        out = capsys.readouterr().out
        assert "合法: 1" in out
        assert "缺失: 1" in out

    def test_non_task_dirs_ignored(self, agent_dir, capsys):
        (agent_dir / "random_dir").mkdir()
        _make_task(agent_dir, "task-x", json.dumps({"goal": "g", "commits": []}))
        code = _run_cmd(SimpleNamespace(closure_action="scan", json_mode=True))
        result = _json_out(capsys)
        assert result["total"] == 1
        assert result["tasks"][0]["task_id"] == "task-x"


# ── ④ validate（CLI 层）──────────────────────────────────────


class TestValidateCmd:
    def test_valid_task(self, agent_dir, capsys):
        _make_task(agent_dir, "task-1", json.dumps({"goal": "g", "commits": ["a"]}))
        code = _run_cmd(SimpleNamespace(task_id="task-1", closure_action="validate",
                                        json_mode=True))
        assert code == 0
        result = _json_out(capsys)
        assert result["state"] == "valid"
        assert result["valid"] is True
        assert result["errors"] == []

    def test_missing_task(self, agent_dir, capsys):
        code = _run_cmd(SimpleNamespace(task_id="nope", closure_action="validate",
                                        json_mode=True))
        assert code != 0
        result = _json_out(capsys)
        assert result["state"] == "missing"

    def test_corrupt_task(self, agent_dir, capsys):
        _make_task(agent_dir, "task-2", "{bad")
        code = _run_cmd(SimpleNamespace(task_id="task-2", closure_action="validate",
                                        json_mode=True))
        assert code != 0
        result = _json_out(capsys)
        assert result["state"] == "corrupt"

    def test_invalid_task(self, agent_dir, capsys):
        _make_task(agent_dir, "task-3", json.dumps({"goal": 5}))
        code = _run_cmd(SimpleNamespace(task_id="task-3", closure_action="validate",
                                        json_mode=True))
        assert code != 0
        result = _json_out(capsys)
        assert result["state"] == "invalid"
        assert result["errors"]


# ── ⑤ schema ─────────────────────────────────────────────────


class TestSchema:
    def test_export_schema_version(self):
        data = closure_mod.export_schema()
        assert data["version"] == "closure/v1"
        assert data["filename"] == "closure.json"
        assert "goal" in data["required"]
        assert "commits" in data["required"]
        assert "side_effects" in data["optional"]
        assert "root_cause" in data["optional"]
        assert "unfinished" in data["optional"]

    def test_schema_cli_json(self, capsys):
        code = _run_cmd(SimpleNamespace(closure_action="schema", json_mode=True))
        assert code == 0
        data = _json_out(capsys)
        assert data["version"] == "closure/v1"

    def test_schema_cli_human(self, capsys):
        code = _run_cmd(SimpleNamespace(closure_action="schema", json_mode=False))
        assert code == 0
        out = capsys.readouterr().out
        assert "closure/v1" in out
        assert "goal" in out

    def test_no_action_usage_error(self, capsys):
        code = _run_cmd(SimpleNamespace(closure_action=None, json_mode=False))
        assert code != 0