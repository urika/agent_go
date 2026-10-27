"""rules CLI 子命令组测试（桥接层：list/show/validate/replay/promote）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(*args, env_extra=None):
    """Run agent_go rules CLI as subprocess."""
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-m", "agent_go", "rules", *args],
        capture_output=True, text=True, cwd=str(REPO_ROOT), env=env, timeout=30,
    )
    return proc


def _make_rules_file(tmp_path, rules):
    p = tmp_path / "rules.jsonl"
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rules), encoding="utf-8")
    return p


_VALID_RULE = {
    "rule_id": "r-test-001",
    "version": 1,
    "stage": "verify",
    "condition": "status == 'failed'",
    "status": "shadow",
    "source": "test",
    "created": "2026-10-27",
}


class TestRulesList:
    def test_list_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        proc = _run_cli("list")
        assert proc.returncode == 0
        assert "暂无规则" in proc.stdout

    def test_list_with_rules(self, tmp_path, monkeypatch):
        rules_dir = tmp_path / ".agent_go" / "rules"
        rules_dir.mkdir(parents=True)
        _make_rules_file(rules_dir, [_VALID_RULE])
        monkeypatch.setenv("HOME", str(tmp_path))
        proc = _run_cli("list")
        assert proc.returncode == 0
        assert "r-test-001" in proc.stdout

    def test_list_json(self, tmp_path, monkeypatch):
        rules_dir = tmp_path / ".agent_go" / "rules"
        rules_dir.mkdir(parents=True)
        _make_rules_file(rules_dir, [_VALID_RULE])
        monkeypatch.setenv("HOME", str(tmp_path))
        proc = _run_cli("list", "--json")
        assert proc.returncode == 0
        data = json.loads(proc.stdout)
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["rule_id"] == "r-test-001"


class TestRulesShow:
    def test_show_exists(self, tmp_path, monkeypatch):
        rules_dir = tmp_path / ".agent_go" / "rules"
        rules_dir.mkdir(parents=True)
        _make_rules_file(rules_dir, [_VALID_RULE])
        monkeypatch.setenv("HOME", str(tmp_path))
        proc = _run_cli("show", "r-test-001")
        assert proc.returncode == 0
        data = json.loads(proc.stdout)
        assert data["rule_id"] == "r-test-001"
        assert data["status"] == "shadow"

    def test_show_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        proc = _run_cli("show", "nonexistent-id")
        assert proc.returncode == 1
        assert "不存在" in proc.stdout


class TestRulesValidate:
    def test_validate_missing_file(self, tmp_path):
        proc = _run_cli("validate", "--file", str(tmp_path / "nope.jsonl"))
        assert proc.returncode == 1

    def test_validate_valid(self, tmp_path):
        p = _make_rules_file(tmp_path, [_VALID_RULE])
        proc = _run_cli("validate", "--file", str(p))
        assert proc.returncode == 0
        assert "合法" in proc.stdout


class TestRulesNoSubcommand:
    def test_no_subcommand_shows_help(self):
        proc = _run_cli()
        assert proc.returncode == 0
        assert "用法" in proc.stdout or "list" in proc.stdout

    def test_unknown_subcommand(self):
        proc = _run_cli("bogus")
        assert proc.returncode != 0  # argparse rejects unknown subcommand


class TestRulesReplay:
    def test_replay_missing_states(self, tmp_path):
        proc = _run_cli("replay", "--states-file", str(tmp_path / "nope.jsonl"))
        assert proc.returncode == 1


class TestRulesPromote:
    def test_promote_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        proc = _run_cli("promote", "nonexistent")
        assert proc.returncode == 1
