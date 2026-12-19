"""doctor 自检子命令单测（agent_go/commands/doctor.py）。

不依赖真机 git/orca：subprocess.run 与 shutil.disk_usage 全部用 monkeypatch 替身；
AGENT_GO_DIR 指向 tmp_path，保证磁盘/队列检测确定性。
"""

from __future__ import annotations

import json
from collections import namedtuple
from types import SimpleNamespace

import pytest

import agent_go.effects as effects_mod
from agent_go import config as config_mod
from agent_go.commands import doctor as doctor_mod

GB = 1024 ** 3
_Usage = namedtuple("usage", ["total", "used", "free"])
VALID_CONFIG = json.dumps({"plan_api": {"base_url": "https://api.example.com"}})


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _install_run(monkeypatch, git_ok=True, orca_ok=True):
    """替身 subprocess.run：git/orca 可用性可控。"""

    def fake_run(argv, **kwargs):
        cmd = list(argv)
        if cmd[:2] == ["git", "--version"]:
            return _Proc(0 if git_ok else 127,
                         "git version 2.39.0", "" if git_ok else "not found")
        if cmd[:2] == ["git", "rev-parse"]:
            return _Proc(0 if git_ok else 128, "true\n", "fatal: not a git repository")
        if cmd[:1] == ["orca"]:
            if orca_ok:
                return _Proc(0, "orca 1.2.3", "")
            raise FileNotFoundError("orca: command not found")
        return _Proc(127, "", "not found: %s" % cmd[0])

    monkeypatch.setattr(doctor_mod.subprocess, "run", fake_run)


def _install_disk(monkeypatch, free_bytes):
    """替身 shutil.disk_usage：剩余空间可控。"""

    def fake_disk_usage(path):
        return _Usage(total=100 * GB, used=100 * GB - free_bytes, free=free_bytes)

    monkeypatch.setattr(doctor_mod.shutil, "disk_usage", fake_disk_usage)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """AGENT_GO_DIR 隔离 + 默认 git/orca/disk 全部正常。"""
    monkeypatch.setattr(config_mod, "AGENT_GO_DIR", tmp_path)
    monkeypatch.setattr(effects_mod, "AGENT_GO_DIR", tmp_path)
    _install_run(monkeypatch)
    _install_disk(monkeypatch, 10 * GB)
    return SimpleNamespace(tmp=tmp_path)


def _write_config(tmp_path, text):
    (tmp_path / "config.json").write_text(text, encoding="utf-8")


def _run_doctor(json_mode=False):
    """跑 cmd_doctor，返回退出码；人读输出留在 capsys。"""
    with pytest.raises(SystemExit) as ei:
        doctor_mod.cmd_doctor(SimpleNamespace(json_mode=json_mode))
    return ei.value.code


def _status(results, name):
    return next(r for r in results if r["check"] == name)


# ── ① config 检查 ────────────────────────────────────────────


class TestConfigCheck:
    def test_config_ok(self, env):
        _write_config(env.tmp, VALID_CONFIG)
        results = doctor_mod.run_checks(env.tmp)
        assert _status(results, "config")["status"] == "pass"

    def test_config_missing_base_url(self, env):
        _write_config(env.tmp, json.dumps({"plan_api": {}}))
        results = doctor_mod.run_checks(env.tmp)
        assert _status(results, "config")["status"] == "fail"
        assert "base_url" in _status(results, "config")["detail"]

    def test_config_invalid_json(self, env):
        _write_config(env.tmp, "{not json")
        results = doctor_mod.run_checks(env.tmp)
        assert _status(results, "config")["status"] == "fail"

    def test_config_file_missing(self, env):
        results = doctor_mod.run_checks(env.tmp)
        assert _status(results, "config")["status"] == "fail"


# ── ② git 检查 ───────────────────────────────────────────────


class TestGitCheck:
    def test_git_unavailable_hard_fail(self, env, monkeypatch):
        _write_config(env.tmp, VALID_CONFIG)
        _install_run(monkeypatch, git_ok=False)
        assert _status(doctor_mod.run_checks(env.tmp), "git")["status"] == "fail"
        assert _run_doctor() == 1  # 硬项失败 → 退出码 1

    def test_git_ok(self, env):
        _write_config(env.tmp, VALID_CONFIG)
        assert _status(doctor_mod.run_checks(env.tmp), "git")["status"] == "pass"


# ── ③ orca 软项 ──────────────────────────────────────────────


class TestOrcaCheck:
    def test_orca_unavailable_soft_exit_0(self, env, monkeypatch):
        _write_config(env.tmp, VALID_CONFIG)
        _install_run(monkeypatch, orca_ok=False)
        results = doctor_mod.run_checks(env.tmp)
        assert _status(results, "orca")["status"] == "unavailable"
        assert _run_doctor() == 0  # 软项不影响退出码

    def test_orca_ok_version_output(self, env):
        _write_config(env.tmp, VALID_CONFIG)
        results = doctor_mod.run_checks(env.tmp)
        row = _status(results, "orca")
        assert row["status"] == "pass"
        assert "orca 1.2.3" in row["detail"]


# ── ④ effects.pending 计数 ───────────────────────────────────


class TestEffectsCheck:
    def test_effects_pending_count(self, env):
        _write_config(env.tmp, VALID_CONFIG)
        cfg = {"effects": {"enabled": True, "db_path": ""}}
        effects_mod.enqueue("notify", "k1", {}, config=cfg)
        effects_mod.enqueue("notify", "k2", {}, config=cfg)
        row = _status(doctor_mod.run_checks(env.tmp), "effects")
        assert row["status"] == "pass"
        assert "effects.pending=2" in row["detail"]

    def test_effects_empty_queue(self, env):
        _write_config(env.tmp, VALID_CONFIG)
        row = _status(doctor_mod.run_checks(env.tmp), "effects")
        assert "effects.pending=0" in row["detail"]


# ── ⑤ 磁盘水位（告警即硬项失败） ────────────────────────────


class TestDiskCheck:
    def test_disk_ok_exit_0(self, env, monkeypatch):
        _write_config(env.tmp, VALID_CONFIG)
        _install_disk(monkeypatch, 10 * GB)
        assert _run_doctor() == 0

    def test_disk_low_warns_exit_1(self, env, monkeypatch):
        _write_config(env.tmp, VALID_CONFIG)
        _install_disk(monkeypatch, 1 * GB)
        results = doctor_mod.run_checks(env.tmp)
        assert _status(results, "disk")["status"] == "fail"
        assert _run_doctor() == 1


# ── --json 输出 ──────────────────────────────────────────────


class TestJsonOutput:
    def test_json_parseable_and_complete(self, env, capsys):
        _write_config(env.tmp, VALID_CONFIG)
        code = _run_doctor(json_mode=True)
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        names = [c["check"] for c in payload["checks"]]
        assert names == ["config", "git", "orca", "effects", "disk", "stale_tasks"]
        for item in payload["checks"]:
            assert set(item) == {"check", "status", "detail"}


# ── ⑥ stale 任务清点（ISSUE-71，软项） ───────────────────────


class TestStaleTasksCheck:
    def _stale_task(self, tmp_path, task_id):
        """造一个 stale 任务：EXECUTING + 租约 pid 已死 + 心跳 2h 前冻结。"""
        import os
        import subprocess
        import time as _time
        from agent_go import lease as lease_mod
        td = tmp_path / task_id
        td.mkdir()
        (td / "meta.json").write_text(json.dumps({
            "task_id": task_id, "status": "EXECUTING", "status_schema_version": 1,
        }), encoding="utf-8")
        dead = subprocess.Popen(["true"])
        dead.wait()
        lease_mod.write_lease(td, pid=dead.pid)
        old = _time.time() - 2 * 3600
        os.utime(td / "lease.json", (old, old))
        lp = td / "lease.json"
        data = json.loads(lp.read_text(encoding="utf-8"))
        data["heartbeat"] = old
        lp.write_text(json.dumps(data), encoding="utf-8")
        return td

    def test_no_stale_pass(self, env):
        _write_config(env.tmp, VALID_CONFIG)
        row = _status(doctor_mod.run_checks(env.tmp), "stale_tasks")
        assert row["status"] == "pass"
        assert "stale任务=0" in row["detail"]

    def test_stale_warn_soft_exit_0(self, env):
        _write_config(env.tmp, VALID_CONFIG)
        self._stale_task(env.tmp, "task-zombie")
        row = _status(doctor_mod.run_checks(env.tmp), "stale_tasks")
        assert row["status"] == "warn"
        assert "task-zombie" in row["detail"]
        assert "clean --stale" in row["detail"]
        assert _run_doctor() == 0  # 软项不影响退出码
