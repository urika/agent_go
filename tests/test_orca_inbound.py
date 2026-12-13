"""Orca 入站与接管（ADR-027 D6、D7、D10；ORC-3）的单元测试。

外部一律替身：不跑 pgrep／git／probe_claim，不连代理，不调 orca。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import agent_go.batch_runner as br
import agent_go.config as cfg
import agent_go.kanban as kb
import agent_go.kanban_orchestrate as orch
import agent_go.orca_bridge as ob
import agent_go.orca_inbound as oi
from agent_go import events
from agent_go.commands.orca import cmd_orca
from agent_go.exit_codes import EX_ERROR, EX_USAGE

DEAD_PID = 999_999_99          # 远超 pid 上限：kill(pid, 0) 一律 ESRCH


# ═══════════════════════════════════════════════════════════════
# 替身与夹具
# ═══════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _no_origin_marker(monkeypatch):
    monkeypatch.delenv(ob.ENV_ORIGIN, raising=False)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    base = tmp_path / "agent_go_home"
    base.mkdir()
    for module in (oi, ob, cfg, kb):
        monkeypatch.setattr(module, "AGENT_GO_DIR", base)
    return base


class _Proc:
    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, ""


def _fake_subprocess(table):
    """按 argv 前缀分派：{前缀元组: (退出码, 标准输出)}。"""
    def run(argv, **_kwargs):
        for prefix, outcome in table.items():
            if list(argv[:len(prefix)]) == list(prefix):
                return _Proc(*outcome)
        raise AssertionError(f"意外的子进程调用: {argv}")
    return run


def _quiet_all(monkeypatch, *, fixtures_clean=True):
    """把六个判据都换成「不成立」。"""
    clear = {"state": oi.CLEAR, "detail": ""}
    for name in ("_check_proc", "_check_sessions", "_check_engine_log", "_check_batch_state",
                 "_check_batch_lock", "_check_probe_claims"):
        monkeypatch.setattr(oi, name, lambda *a, _name=name, **k: dict(clear, id=_name, label=_name))
    monkeypatch.setattr(oi, "check_fixtures", lambda config: {
        "clean": fixtures_clean, "checked": 3, "dirty": [], "detail": "3 个 fixture 都干净"})
    monkeypatch.setattr(ob, "probe_web", lambda config, timeout=1.5: True)


def _frozen(monkeypatch, name="_check_proc"):
    monkeypatch.setattr(oi, name, lambda *a, **k: {
        "id": "x", "label": "批进程", "state": oi.FROZEN, "detail": "swe-eval 批进程在跑"})


def _write_log(path: Path, minutes_ago: int) -> None:
    stamp = (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%H:%M:%S")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{stamp} Started · request 7 · input 10\n", encoding="utf-8")
    fresh = time.time() - 30
    os.utime(path, (fresh, fresh))


def _swe_root(tmp_path: Path) -> Path:
    root = tmp_path / "swe-eval"
    (root / "results" / "experiments" / "exp-a").mkdir(parents=True)
    (root / "results" / "experiments" / "exp-a" / "batch.json").write_text(
        json.dumps({"state": "done", "pid": DEAD_PID}), encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "probe_claim.py").write_text("print('活占位 0 个')\n", encoding="utf-8")
    return root


def _config(tmp_path: Path, **orca) -> dict:
    section = {"inbound_enabled": True, "proxy_url": "http://127.0.0.1:4000",
               "engine_log": str(tmp_path / "llama-server.log"), "swe_eval_dir": str(tmp_path / "swe-eval"),
               "fixtures_dir": str(tmp_path / "fixtures")}
    section.update(orca)
    return {"orca": section}


def _task(home: Path, task_id: str = "task-20261213-100000-111-aaaa", subs=("sub-1",),
          repo: str = "/repo") -> Path:
    task_dir = home / task_id
    task_dir.mkdir(parents=True)
    (task_dir / "meta.json").write_text(json.dumps({"task_id": task_id, "repo": repo}), encoding="utf-8")
    for sub in subs:
        (task_dir / sub / "work").mkdir(parents=True)
        (task_dir / sub / ".preserved").write_text(json.dumps({
            "subtask_id": sub, "status": "failed", "failure_reason": "验证失败: pytest",
            "branch": f"agent_go/{task_id}/{sub}"}), encoding="utf-8")
    return task_dir


# ═══════════════════════════════════════════════════════════════
# 预检：六个「批跑进行中」判据
# ═══════════════════════════════════════════════════════════════


class TestFreezeChecks:
    def test_run_agent_process_is_frozen(self, monkeypatch):
        monkeypatch.setattr(oi.subprocess, "run", _fake_subprocess({
            ("pgrep", "-f", "run_agent.py"): (0, "4242\n4243\n")}))
        assert oi._check_proc()["state"] == oi.FROZEN

    def test_no_process_is_clear(self, monkeypatch):
        monkeypatch.setattr(oi.subprocess, "run", _fake_subprocess({
            ("pgrep", "-f", "run_agent.py"): (1, "")}))
        assert oi._check_proc()["state"] == oi.CLEAR

    def test_unreadable_process_list_is_unknown(self, monkeypatch):
        def boom(*_a, **_k):
            raise OSError("pgrep 不在")
        monkeypatch.setattr(oi.subprocess, "run", boom)
        assert oi._check_proc()["state"] == oi.UNKNOWN

    def test_active_swe_session_is_frozen(self, monkeypatch):
        monkeypatch.setattr(oi, "_get_json", lambda url, timeout: (
            {"sessions": [{"key": "swe-abc", "idle_min": 3}, {"key": "other", "idle_min": 0}]}, "", ""))
        row = oi._check_sessions(_config(Path("/tmp")))
        assert row["state"] == oi.FROZEN and "1 个" in row["detail"]

    def test_idle_swe_session_is_clear(self, monkeypatch):
        monkeypatch.setattr(oi, "_get_json", lambda url, timeout: (
            {"sessions": [{"key": "swe-abc", "idle_min": 15}]}, "", ""))
        assert oi._check_sessions(_config(Path("/tmp")))["state"] == oi.CLEAR

    def test_unparsable_idle_counts_as_active(self, monkeypatch):
        """读不到空闲时长时从严：宁可多判冻结。"""
        monkeypatch.setattr(oi, "_get_json", lambda url, timeout: (
            {"sessions": [{"key": "swe-abc"}]}, "", ""))
        assert oi._check_sessions(_config(Path("/tmp")))["state"] == oi.FROZEN

    def test_proxy_not_listening_is_clear(self, monkeypatch):
        """没有进程在监听，就没有批会经过它。"""
        monkeypatch.setattr(oi, "_get_json", lambda url, timeout: (None, "refused", "refused"))
        assert oi._check_sessions(_config(Path("/tmp")))["state"] == oi.CLEAR

    def test_unreadable_ledger_is_unknown(self, monkeypatch):
        monkeypatch.setattr(oi, "_get_json", lambda url, timeout: (None, "network", "timed out"))
        assert oi._check_sessions(_config(Path("/tmp")))["state"] == oi.UNKNOWN

    def test_missing_proxy_url_is_unknown(self):
        assert oi._check_sessions({"orca": {"proxy_url": " "}})["state"] == oi.UNKNOWN

    def test_proxy_url_falls_back_to_local_model_manager(self):
        assert oi.proxy_url({"local_model_manager": {"proxy_url": "http://127.0.0.1:4000/"}}) == "http://127.0.0.1:4000"
        assert oi.proxy_url({"orca": {"proxy_url": "http://x:1/"}}) == "http://x:1"

    def test_recent_engine_request_is_frozen(self, tmp_path):
        log = tmp_path / "llama-server.log"
        _write_log(log, minutes_ago=2)
        assert oi._check_engine_log(_config(tmp_path))["state"] == oi.FROZEN

    def test_old_engine_request_is_clear(self, tmp_path):
        log = tmp_path / "llama-server.log"
        _write_log(log, minutes_ago=20)
        assert oi._check_engine_log(_config(tmp_path))["state"] == oi.CLEAR

    def test_stale_engine_log_is_clear_without_reading(self, tmp_path):
        log = tmp_path / "llama-server.log"
        _write_log(log, minutes_ago=0)
        old = time.time() - 3600
        os.utime(log, (old, old))
        assert oi._check_engine_log(_config(tmp_path))["state"] == oi.CLEAR

    def test_engine_log_missing_path_or_file_is_unknown(self, tmp_path):
        assert oi._check_engine_log({"orca": {}})["state"] == oi.UNKNOWN
        assert oi._check_engine_log(_config(tmp_path))["state"] == oi.UNKNOWN

    def test_running_batch_with_live_pid_is_frozen(self, tmp_path):
        root = _swe_root(tmp_path)
        (root / "results" / "experiments" / "exp-a" / "batch.json").write_text(
            json.dumps({"state": "running", "pid": os.getpid()}), encoding="utf-8")
        assert oi._check_batch_state(_config(tmp_path))["state"] == oi.FROZEN

    def test_running_batch_with_dead_pid_is_clear(self, tmp_path):
        """state 不能单用：有陈旧记录写着 running，但进程早就不在。"""
        root = _swe_root(tmp_path)
        (root / "results" / "experiments" / "exp-a" / "batch.json").write_text(
            json.dumps({"state": "running", "pid": DEAD_PID}), encoding="utf-8")
        assert oi._check_batch_state(_config(tmp_path))["state"] == oi.CLEAR

    def test_live_batch_lock_is_frozen_and_stale_is_clear(self, tmp_path):
        root = _swe_root(tmp_path)
        lock = root / "results" / ".batch.lock"
        lock.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        assert oi._check_batch_lock(_config(tmp_path))["state"] == oi.FROZEN
        lock.write_text(json.dumps({"pid": DEAD_PID}), encoding="utf-8")
        assert oi._check_batch_lock(_config(tmp_path))["state"] == oi.CLEAR
        lock.write_text("not json", encoding="utf-8")
        assert oi._check_batch_lock(_config(tmp_path))["state"] == oi.UNKNOWN

    def test_live_probe_claim_is_frozen(self, tmp_path, monkeypatch):
        _swe_root(tmp_path)
        monkeypatch.setattr(oi.subprocess, "run", _fake_subprocess({
            (oi.sys.executable, str(tmp_path / "swe-eval" / "scripts" / "probe_claim.py"), "list"):
                (0, "exp-x  pid=1  ttl至=later  intent=rerun-gate\n活占位 1 个\n")}))
        assert oi._check_probe_claims(_config(tmp_path))["state"] == oi.FROZEN

    def test_no_probe_claim_is_clear_and_garbage_is_unknown(self, tmp_path, monkeypatch):
        _swe_root(tmp_path)
        prefix = (oi.sys.executable, str(tmp_path / "swe-eval" / "scripts" / "probe_claim.py"), "list")
        monkeypatch.setattr(oi.subprocess, "run", _fake_subprocess({prefix: (0, "活占位 0 个\n")}))
        assert oi._check_probe_claims(_config(tmp_path))["state"] == oi.CLEAR
        monkeypatch.setattr(oi.subprocess, "run", _fake_subprocess({prefix: (1, "Traceback …")}))
        assert oi._check_probe_claims(_config(tmp_path))["state"] == oi.UNKNOWN

    @pytest.mark.parametrize("check", ["_check_batch_state", "_check_batch_lock", "_check_probe_claims"])
    def test_swe_eval_location_unset_or_missing_is_unknown(self, tmp_path, check):
        assert getattr(oi, check)({"orca": {}})["state"] == oi.UNKNOWN
        assert getattr(oi, check)(_config(tmp_path))["state"] == oi.UNKNOWN


class TestFixtureCleanliness:
    def test_dirty_fixture_fails_the_check(self, tmp_path, monkeypatch):
        for name in ("task-mgr", "data-pipeline"):
            (tmp_path / "fixtures" / name / ".git").mkdir(parents=True)
        monkeypatch.setattr(oi.subprocess, "run", _fake_subprocess({
            ("git", "-C", str(tmp_path / "fixtures" / "data-pipeline"), "status", "--porcelain"):
                (0, " M src/a.py\n?? x\n"),
            ("git", "-C", str(tmp_path / "fixtures" / "task-mgr"), "status", "--porcelain"): (0, "\n")}))
        report = oi.check_fixtures(_config(tmp_path))
        assert report["clean"] is False and report["checked"] == 2
        assert report["dirty"] == ["data-pipeline（2 处未提交改动，如 M src/a.py）"]

    def test_clean_fixtures_pass(self, tmp_path, monkeypatch):
        (tmp_path / "fixtures" / "task-mgr" / ".git").mkdir(parents=True)
        monkeypatch.setattr(oi.subprocess, "run", _fake_subprocess({
            ("git", "-C", str(tmp_path / "fixtures" / "task-mgr"), "status", "--porcelain"): (0, "")}))
        assert oi.check_fixtures(_config(tmp_path))["clean"] is True

    def test_git_failure_counts_as_dirty(self, tmp_path, monkeypatch):
        (tmp_path / "fixtures" / "task-mgr" / ".git").mkdir(parents=True)
        monkeypatch.setattr(oi.subprocess, "run", _fake_subprocess({
            ("git", "-C", str(tmp_path / "fixtures" / "task-mgr"), "status", "--porcelain"): (128, "")}))
        assert oi.check_fixtures(_config(tmp_path))["clean"] is False

    def test_no_fixture_directory_is_clean(self, tmp_path):
        assert oi.check_fixtures(_config(tmp_path)) == {
            "clean": True, "checked": 0, "dirty": [], "detail": "0 个 fixture 都干净"}

    def test_default_directory_is_this_repository(self):
        assert oi.fixtures_dir({"orca": {}}).parts[-2:] == ("eval_suite", "fixtures")


class TestPrecheck:
    def test_all_clear_passes(self, monkeypatch, tmp_path):
        _quiet_all(monkeypatch)
        report = oi.precheck(_config(tmp_path))
        assert report["ok"] is True and report["frozen"] is False and report["reasons"] == []
        assert [row["id"] for row in report["checks"]] == [
            "_check_proc", "_check_sessions", "_check_engine_log", "_check_batch_state",
            "_check_batch_lock", "_check_probe_claims"]

    def test_frozen_check_fails_with_reason(self, monkeypatch, tmp_path):
        _quiet_all(monkeypatch)
        _frozen(monkeypatch)
        report = oi.precheck(_config(tmp_path))
        assert report["ok"] is False and report["frozen"] is True
        assert report["reasons"] == ["批进程：swe-eval 批进程在跑"]

    def test_unknown_check_fails(self, monkeypatch, tmp_path):
        _quiet_all(monkeypatch)
        monkeypatch.setattr(oi, "_check_engine_log", lambda config: {
            "id": "e", "label": "引擎日志", "state": oi.UNKNOWN, "detail": "读不到"})
        assert oi.precheck(_config(tmp_path))["ok"] is False

    def test_dirty_fixture_fails(self, monkeypatch, tmp_path):
        _quiet_all(monkeypatch, fixtures_clean=False)
        report = oi.precheck(_config(tmp_path))
        assert report["ok"] is False and any("fixture" in r for r in report["reasons"])

    def test_web_console_required_only_when_asked(self, monkeypatch, tmp_path):
        _quiet_all(monkeypatch)
        monkeypatch.setattr(ob, "probe_web", lambda config, timeout=1.5: False)
        assert oi.precheck(_config(tmp_path))["ok"] is True
        report = oi.precheck(_config(tmp_path), require_web=True)
        assert report["ok"] is False and any("Web 台" in r for r in report["reasons"])

    def test_a_crashing_check_never_passes(self, monkeypatch, tmp_path):
        _quiet_all(monkeypatch)

        def boom():
            raise RuntimeError("判据内部错误")
        monkeypatch.setattr(oi, "_check_sessions", boom)
        report = oi.precheck(_config(tmp_path))
        assert report["ok"] is False
        assert any("预检自身" in r for r in report["reasons"])


# ═══════════════════════════════════════════════════════════════
# 通道一：submit 建卡
# ═══════════════════════════════════════════════════════════════


class TestSubmit:
    def _pack(self, monkeypatch):
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {
            "name": name, "version": "1", "title": "每日依赖升级", "description": "升依赖"})

    def test_refused_while_inbound_disabled(self, tmp_path):
        with pytest.raises(oi.InboundError) as info:
            oi.submit("demo", str(tmp_path), {"orca": {"inbound_enabled": False}})
        assert info.value.exit_code == EX_USAGE and "inbound_enabled" in str(info.value)

    def test_fixture_repo_refused(self, home, tmp_path, monkeypatch):
        _quiet_all(monkeypatch)
        self._pack(monkeypatch)
        repo = Path("/x/eval_suite/fixtures/task-mgr")
        with pytest.raises(oi.InboundError) as info:
            oi.submit("demo", str(repo), {"orca": {"inbound_enabled": True}})
        assert info.value.exit_code == EX_USAGE and "D10" in str(info.value)

    def test_missing_repo_or_pack_refused(self, home, tmp_path, monkeypatch):
        _quiet_all(monkeypatch)
        with pytest.raises(oi.InboundError):
            oi.submit("demo", str(tmp_path / "nope"), _config(tmp_path))

        def missing(name):
            raise oi.InboundError("场景包不可用：不存在")
        monkeypatch.setattr(oi, "load_pack_info", missing)
        with pytest.raises(oi.InboundError) as info:
            oi.submit("nope", str(tmp_path), _config(tmp_path))
        assert info.value.exit_code == EX_USAGE

    def test_frozen_precheck_creates_no_card(self, home, tmp_path, monkeypatch):
        _quiet_all(monkeypatch)
        _frozen(monkeypatch)
        self._pack(monkeypatch)
        with pytest.raises(oi.InboundError) as info:
            oi.submit("demo", str(tmp_path), _config(tmp_path))
        assert info.value.exit_code == EX_ERROR and "批进程在跑" in str(info.value)
        assert not (home / "kanban.json").exists()

    def test_creates_manual_card_with_origin_and_pack(self, home, tmp_path, monkeypatch):
        _quiet_all(monkeypatch)
        self._pack(monkeypatch)
        result = oi.submit("demo", str(tmp_path), _config(tmp_path))
        assert result["ok"] and result["card_id"].startswith("card-")
        card = kb.get_card(result["card_id"])
        assert card["automation"] == "manual" and card["stage"] == "implementation"
        assert card["origin"] == "orca:submit" and card["pack"] == "demo"
        assert card["repo"] == str(tmp_path.resolve())
        assert card["title"] == "[场景包 demo] 每日依赖升级"
        assert "来源 orca:submit" in card["history"][0]["note"]

    def test_dry_run_creates_no_card(self, home, tmp_path, monkeypatch):
        _quiet_all(monkeypatch)
        self._pack(monkeypatch)
        result = oi.submit("demo", str(tmp_path), _config(tmp_path), dry_run=True)
        assert result["dry_run"] is True and result["card"]["automation"] == "manual"
        assert not (home / "kanban.json").exists()


class TestCardContract:
    def test_old_cards_get_no_new_keys_and_keep_classification(self, home):
        card = kb.create_card("讨论：新看板", "discussion")
        assert "origin" not in card and "pack" not in card
        assert card["automation"] == "pending"

    def test_origin_and_pack_are_validated(self, home):
        with pytest.raises(kb.KanbanError):
            kb.create_card("t", "discussion", origin="bad origin")
        with pytest.raises(kb.KanbanError):
            kb.create_card("t", "discussion", pack="../x")
        with pytest.raises(kb.KanbanError):
            kb.create_card("t", "discussion", automation="sometimes")

    def test_origin_is_not_updatable_after_creation(self, home):
        card = kb.create_card("t", "implementation", repo="/tmp", origin="orca:submit", pack="demo")
        try:
            kb.update_card(card["id"], origin="cli")
        except kb.KanbanError:
            pass                       # 白名单外的字段：拒绝或忽略都可以，就是不能改掉
        kb.update_card(card["id"], title="改名")
        after = kb.get_card(card["id"])
        assert after["origin"] == "orca:submit" and after["title"] == "改名"
        assert "origin" not in kb._UPDATABLE_FIELDS and "pack" not in kb._UPDATABLE_FIELDS


# ═══════════════════════════════════════════════════════════════
# 通道二：run 的准入（orca:auto）
# ═══════════════════════════════════════════════════════════════


class TestUnattendedAdmission:
    def test_requires_a_pack(self):
        refusal = ob.run_refusal({"orca": {"inbound_enabled": True}}, origin_value="orca:auto:r1")
        assert refusal and "--pack" in refusal and refusal.exit_code == EX_USAGE

    def test_frozen_precheck_refuses_with_ex_error(self, monkeypatch):
        _quiet_all(monkeypatch)
        _frozen(monkeypatch)
        refusal = ob.run_refusal({"orca": {"inbound_enabled": True}}, origin_value="orca:auto:r1", pack="demo")
        assert refusal and "预检未通过" in refusal and refusal.exit_code == EX_ERROR

    def test_clear_precheck_passes_and_requires_web(self, monkeypatch):
        _quiet_all(monkeypatch)
        config = {"orca": {"inbound_enabled": True}}
        assert ob.run_refusal(config, origin_value="orca:auto:r1", pack="demo") is None
        monkeypatch.setattr(ob, "probe_web", lambda config, timeout=1.5: False)
        refusal = ob.run_refusal(config, origin_value="orca:auto:r1", pack="demo")
        assert refusal and "Web 台" in refusal and refusal.exit_code == EX_ERROR

    def test_flags_still_refused_before_any_precheck(self, monkeypatch):
        def boom(*_a, **_k):
            raise AssertionError("旗标被拒时不该跑预检")
        monkeypatch.setattr(oi, "precheck", boom)
        refusal = ob.run_refusal({"orca": {"inbound_enabled": True}}, flags=("--force",),
                                 origin_value="orca:auto:r1", pack="demo")
        assert refusal and "--force" in refusal and refusal.exit_code == EX_USAGE

    def test_refusal_is_a_string_for_existing_callers(self):
        refusal = ob.run_refusal({}, origin_value="orca:submit")
        assert isinstance(refusal, str) and "inbound_enabled" in refusal
        assert getattr(refusal, "exit_code", EX_USAGE) == EX_USAGE


# ═══════════════════════════════════════════════════════════════
# 接管与释放（D7）
# ═══════════════════════════════════════════════════════════════


def _registered(monkeypatch, verdict=None):
    monkeypatch.setattr(ob, "card_id_for", lambda path, config: "repo-1::" + path)
    verdict = {"action": "keep", "cause": "no-rule-matched"} if verdict is None else verdict
    monkeypatch.setattr(oi, "cleanup_verdict", lambda worktree: verdict)


class TestAdopt:
    def test_unknown_task_refused(self, home):
        with pytest.raises(oi.InboundError):
            oi.adopt("task-nope", {})

    def test_running_task_refused(self, home):
        task_dir = _task(home)
        lock = (task_dir / ".task.lock").open("a+", encoding="utf-8")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(oi.InboundError) as info:
                oi.adopt(task_dir.name, {})
            assert "正在运行" in str(info.value)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        assert not list(task_dir.glob("*/.adopted"))

    def test_task_without_preserved_worktree_refused(self, home):
        task_dir = _task(home)
        (task_dir / "sub-1" / ".preserved").unlink()
        with pytest.raises(oi.InboundError) as info:
            oi.adopt(task_dir.name, {})
        assert ".preserved" in str(info.value)
        with pytest.raises(oi.InboundError):
            oi.adopt(task_dir.name, {}, sub="sub-9")

    def test_unregistered_repo_stops_with_registration_command(self, home, monkeypatch):
        task_dir = _task(home, repo="/Users/x/proj")
        monkeypatch.setattr(ob, "card_id_for", lambda path, config: None)
        with pytest.raises(oi.InboundError) as info:
            oi.adopt(task_dir.name, {})
        assert info.value.exit_code == EX_ERROR
        assert "orca repo add --path /Users/x/proj" in str(info.value)
        assert not list(task_dir.glob("*/.adopted")), "停下时不写标记"

    def test_cleanup_rule_that_would_remove_refuses(self, home, monkeypatch):
        task_dir = _task(home)
        _registered(monkeypatch, verdict={"action": "remove", "cause": "merged"})
        with pytest.raises(oi.InboundError) as info:
            oi.adopt(task_dir.name, {})
        assert "清理规则" in str(info.value) and info.value.exit_code == EX_ERROR
        assert not list(task_dir.glob("*/.adopted"))

    def test_missing_cleanup_verdict_refuses(self, home, monkeypatch):
        task_dir = _task(home)
        _registered(monkeypatch, verdict={})
        with pytest.raises(oi.InboundError):
            oi.adopt(task_dir.name, {})

    def test_fixture_worktree_refused(self, tmp_path, monkeypatch):
        """D10 机器面第 1 处：现场落在评测 fixture 下时不采用，退出码 EX_USAGE。"""
        fixture_home = tmp_path / "eval_suite" / "fixtures" / "home"
        fixture_home.mkdir(parents=True)
        monkeypatch.setattr(oi, "AGENT_GO_DIR", fixture_home)
        task_dir = _task(fixture_home)
        _registered(monkeypatch)
        with pytest.raises(oi.InboundError) as info:
            oi.adopt(task_dir.name, {})
        assert info.value.exit_code == EX_USAGE and "D10" in str(info.value)
        assert not list(task_dir.glob("*/.adopted"))

    def test_adopt_writes_marker_and_prints_launch_command(self, home, monkeypatch):
        task_dir = _task(home)
        _registered(monkeypatch)
        result = oi.adopt(task_dir.name, {})
        assert result["ok"] and [row["sub_id"] for row in result["adopted"]] == ["sub-1"]
        marker = json.loads((task_dir / "sub-1" / ".adopted").read_text(encoding="utf-8"))
        worktree = str(task_dir / "sub-1" / "work")
        assert marker["task_id"] == task_dir.name and marker["sub_id"] == "sub-1"
        assert marker["branch"] == f"agent_go/{task_dir.name}/sub-1" and marker["command"] == result["adopted"][0]["command"]
        command = result["adopted"][0]["command"]
        assert command.startswith("orca agent launch --agent claude --worktree path:" + worktree + " --prompt ")
        assert "agent_go resume " + task_dir.name in command
        types = [row["type"] for row in events.read_events(str(task_dir))]
        assert types == ["orca_adopt"]
        assert any("Claude Code 配置" in note for note in result["notes"])

    def test_custom_prompt_is_shell_quoted(self, home, monkeypatch):
        task_dir = _task(home)
        _registered(monkeypatch)
        result = oi.adopt(task_dir.name, {}, prompt='修 "这个" && 别动别的')
        assert result["adopted"][0]["command"].endswith(" --prompt " + "'修 \"这个\" && 别动别的'")

    def test_one_subtask_only(self, home, monkeypatch):
        task_dir = _task(home, subs=("sub-1", "sub-2"))
        _registered(monkeypatch)
        result = oi.adopt(task_dir.name, {}, sub="sub-2")
        assert [row["sub_id"] for row in result["adopted"]] == ["sub-2"]
        assert not (task_dir / "sub-1" / ".adopted").exists()


class TestReleaseAndClean:
    def test_release_removes_markers_and_reports(self, home, monkeypatch):
        task_dir = _task(home, subs=("sub-1", "sub-2"))
        _registered(monkeypatch)
        oi.adopt(task_dir.name, {})
        result = oi.release(task_dir.name, sub="sub-1")
        assert result["released"] == ["sub-1"]
        assert not (task_dir / "sub-1" / ".adopted").exists() and (task_dir / "sub-2" / ".adopted").exists()
        assert oi.release(task_dir.name)["released"] == ["sub-2"]
        assert "orca_release" in [row["type"] for row in events.read_events(str(task_dir))]

    def test_release_without_marker_is_an_error(self, home):
        _task(home)
        with pytest.raises(oi.InboundError):
            oi.release("task-20261213-100000-111-aaaa")

    def test_clean_skips_adopted_until_released(self, home, monkeypatch):
        from agent_go.cli import clean_task_dirs
        adopted = _task(home, "task-adopted-0000-0000-aaaa")
        plain = _task(home, "task-plain-0000-0000-bbbb")
        _registered(monkeypatch)
        oi.adopt(adopted.name, {})
        result = clean_task_dirs([adopted, plain])
        assert result["removed"] == [plain.name] and result["skipped_adopted"] == [adopted.name]
        assert adopted.exists() and not plain.exists()
        assert clean_task_dirs([adopted]) == {"removed": [], "repos_pruned": 0, "skipped_adopted": [adopted.name]}
        oi.release(adopted.name)
        assert clean_task_dirs([adopted])["removed"] == [adopted.name]


# ═══════════════════════════════════════════════════════════════
# 来源与场景包随派发传递
# ═══════════════════════════════════════════════════════════════


class TestDispatchProvenance:
    def test_spawn_injects_origin_into_child_env(self):
        from agent_go.task_runner import TaskRunner
        code = "import os; print(os.environ.get('AGENT_GO_ORIGIN', '<none>'))"
        plain = TaskRunner()._spawn([os.sys.executable, "-c", code], )
        marked = TaskRunner()._spawn([os.sys.executable, "-c", code], origin="orca:submit")
        try:
            assert plain.stdout.readline().strip() == "<none>"
            assert marked.stdout.readline().strip() == "orca:submit"
        finally:
            for proc in (plain, marked):
                proc.stdout.close()
                proc.stderr.close()
                proc.wait(timeout=10)

    def test_start_run_passes_pack_and_origin_only_when_present(self, monkeypatch):
        from agent_go.task_runner import TaskRunner, TaskRunnerError
        runner = TaskRunner()
        seen = {}

        def fake_spawn(argv, **kwargs):
            seen.update(argv=argv, kwargs=kwargs)
            raise OSError("停在启动这一步")
        monkeypatch.setattr(runner, "_spawn", fake_spawn)
        with pytest.raises(TaskRunnerError):
            runner.start_run("/repo", "t", pack="demo", origin="orca:submit")
        assert seen["argv"][seen["argv"].index("--pack") + 1] == "demo"
        assert seen["kwargs"] == {"origin": "orca:submit"}
        with pytest.raises(TaskRunnerError):
            runner.start_run("/repo", "t")
        assert "--pack" not in seen["argv"] and seen["kwargs"] == {}

    def test_batch_runner_passes_origin_and_forces_human_gate(self, monkeypatch):
        item = br.BatchItem(card_id="card-1", title="t", repo="/repo", task="t")
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(argv=argv, kwargs=kwargs)
            return _Proc(0, "")
        monkeypatch.setattr(br.subprocess, "run", fake_run)
        monkeypatch.setattr(br.kanban, "get_card", lambda cid: {"origin": "orca:submit", "pack": "demo"})
        monkeypatch.delenv("AGENT_GO_ORIGIN", raising=False)
        br.run_batch([item], dry_run=False)
        argv = seen["argv"]
        assert argv[argv.index("--pack") + 1] == "demo" and argv[argv.index("--confirm-mode") + 1] == "web"
        assert seen["kwargs"]["env"]["AGENT_GO_ORIGIN"] == "orca:submit"

    def test_batch_runner_keeps_old_cards_untouched(self, monkeypatch):
        item = br.BatchItem(card_id="card-1", title="t", repo="/repo", task="t")
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(argv=argv, kwargs=kwargs)
            return _Proc(0, "")
        monkeypatch.setattr(br.subprocess, "run", fake_run)
        monkeypatch.setattr(br.kanban, "get_card", lambda cid: {"title": "旧卡"})
        br.run_batch([item], dry_run=False)
        assert "env" not in seen["kwargs"] and "--confirm-mode" not in seen["argv"]

    def test_orchestrator_passes_origin_and_pack(self, monkeypatch):
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(argv=argv, kwargs=kwargs)
            return _Proc(0, "")
        monkeypatch.setattr(orch.subprocess, "run", fake_run)
        monkeypatch.setattr(orch, "_status_of_task", lambda task_id: "")
        record = orch._run_card({"id": "card-1", "repo": "/repo", "title": "t", "origin": "orca:submit",
                                 "pack": "demo"}, timeout=5)
        assert record["returncode"] == 0
        assert seen["argv"][seen["argv"].index("--pack") + 1] == "demo"
        assert seen["kwargs"]["env"]["AGENT_GO_ORIGIN"] == "orca:submit"
        orch._run_card({"id": "card-2", "repo": "/repo", "title": "t"}, timeout=5)
        assert "env" not in seen["kwargs"]


# ═══════════════════════════════════════════════════════════════
# FR-A21 限定版：worker 的强制本地路由头
# ═══════════════════════════════════════════════════════════════


class TestWorkerRouteHeader:
    def _apply(self, home, origin, backend="claude", env=None):
        from agent_go.executor import _apply_orca_route_header
        task_dir = home / "task-route"
        task_dir.mkdir(exist_ok=True)
        meta = {"task_id": "task-route"}
        if origin:
            meta["origin"] = origin
        (task_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        env = env if env is not None else {}
        return _apply_orca_route_header(env, task_dir, backend), env

    def test_orca_origin_worker_gets_forced_local_header(self, home):
        applied, env = self._apply(home, {"system": "orca", "mode": "auto", "initiator": "orca:auto:r1"},
                                   env={"ANTHROPIC_CUSTOM_HEADERS": "X-Claude-Code-Session-Id: k1\n"})
        assert applied is True
        assert env["ANTHROPIC_CUSTOM_HEADERS"] == "X-Claude-Code-Session-Id: k1\nX-Proxy-Route-To: local"

    def test_header_is_added_even_without_existing_headers(self, home):
        _, env = self._apply(home, {"system": "orca"})
        assert env == {"ANTHROPIC_CUSTOM_HEADERS": "X-Proxy-Route-To: local"}

    def test_other_origins_and_backends_are_untouched(self, home):
        assert self._apply(home, None)[1] == {}
        assert self._apply(home, {"system": "cli"})[1] == {}
        applied, env = self._apply(home, {"system": "orca"}, backend="pi", env={"A": "1"})
        assert applied is False and env == {"A": "1"}


# ═══════════════════════════════════════════════════════════════
# Web 台启动即补投
# ═══════════════════════════════════════════════════════════════


class TestWebStartupDrain:
    def test_drains_once_at_startup_without_waiting_a_period(self, monkeypatch):
        import agent_go.web_server as ws
        from agent_go import effects
        calls = []
        monkeypatch.setattr(ws, "load_config", lambda: {"orca": {"enabled": True},
                                                        "effects": {"enabled": True}})
        monkeypatch.setattr(effects, "enabled", lambda config=None: True)
        monkeypatch.setattr(effects, "drain", lambda *a, **k: calls.append(time.time()))
        thread = ws._start_drain_timer(interval=600)
        assert thread is not None
        deadline = time.time() + 3
        while not calls and time.time() < deadline:
            time.sleep(0.02)
        assert len(calls) == 1, "启动时立即补投一次，而不是等第一个周期"

    def test_no_thread_when_outbound_is_off(self, monkeypatch):
        import agent_go.web_server as ws
        from agent_go import effects
        monkeypatch.setattr(ws, "load_config", lambda: {"orca": {"enabled": False}})
        monkeypatch.setattr(effects, "enabled", lambda config=None: True)
        assert ws._start_drain_timer(interval=600) is None


# ═══════════════════════════════════════════════════════════════
# 通道二：模板与启动自检
# ═══════════════════════════════════════════════════════════════


class TestTemplate:
    def test_renders_env_block_prompt_and_commands(self, tmp_path, monkeypatch):
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {
            "name": "demo", "version": "1", "title": "t", "description": ""})
        result = oi.template("demo", str(tmp_path), _config(tmp_path), run_id="run-42")
        assert result["run_id"] == "run-42"
        key = result["session_key"]
        assert key.startswith("orc") and len(key) <= 64 and key.endswith("-run-42")
        assert len(key.split("-")[0]) == 8 and all(c in "0123456789abcdef" for c in key[3:8])
        env = result["settings_env"]
        assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000"
        assert env["ANTHROPIC_CUSTOM_HEADERS"] == f"X-Claude-Code-Session-Id: {key}\nX-Proxy-Route-To: local"
        assert env["AGENT_GO_ORIGIN"] == "orca:auto:run-42"
        import shlex
        run_line = result["run_command"]
        assert run_line == " ".join(shlex.quote(p) for p in (
            "agent_go", "run", str(tmp_path.resolve()), "按场景包 demo 的规格执行任务",
            "--yes", "--pack", "demo")), run_line
        assert "--repo" not in run_line, "run 的仓库是位置参数，没有 --repo"
        assert result["prompt"] == f"只执行下面这一条命令，然后原样报告它的输出，不要做别的：\n{run_line}"
        assert "--provider claude" in result["automation_command"]
        assert f"--workspace path:{tmp_path.resolve()}" in result["automation_command"]
        assert "--precheck 'agent_go orca precheck'" in result["automation_command"]
        assert result["precheck_command"] == "agent_go orca precheck"

    def test_custom_task_text_is_positional(self, tmp_path, monkeypatch):
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {"name": "demo", "version": "1", "title": "t", "description": ""})
        result = oi.template("demo", str(tmp_path), _config(tmp_path), task="修 CI 的三个失败用例")
        assert result["run_command"].startswith(f"agent_go run {tmp_path.resolve()} ")
        assert "修 CI 的三个失败用例" in result["run_command"] and "--pack demo" in result["run_command"]

    def test_run_id_is_generated_per_render(self, tmp_path, monkeypatch):
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {"name": "demo", "version": "1", "title": "t", "description": ""})
        first = oi.template("demo", str(tmp_path), _config(tmp_path))
        second = oi.template("demo", str(tmp_path), _config(tmp_path))
        assert first["session_key"][:8] != second["session_key"][:8] or first["run_id"] != second["run_id"]

    def test_bad_run_id_or_missing_proxy_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {"name": "demo", "version": "1", "title": "t", "description": ""})
        with pytest.raises(oi.InboundError):
            oi.template("demo", str(tmp_path), _config(tmp_path), run_id="bad id;rm -rf")
        with pytest.raises(oi.InboundError):
            oi.template("demo", str(tmp_path), {"orca": {"proxy_url": " "}})

    def test_fixture_repo_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {"name": "demo", "version": "1", "title": "t", "description": ""})
        repo = Path("/x/eval_suite/fixtures/task-mgr")
        monkeypatch.setattr(oi, "_resolve_repo", lambda path: repo)
        with pytest.raises(oi.InboundError) as info:
            oi.template("demo", str(repo), _config(tmp_path))
        assert "D10" in str(info.value)


class _Response:
    def __init__(self, headers: dict) -> None:
        self.headers = headers
        self.closed = False

    def read(self, * _a):
        return b"{}"

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Opener:
    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.requests = []

    def open(self, request, timeout=0):
        self.requests.append(request)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


_ENV = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:4000",
        "ANTHROPIC_CUSTOM_HEADERS": "X-Claude-Code-Session-Id: orcbbbb12-run-1\nX-Proxy-Route-To: local",
        "ANTHROPIC_MODEL": "m1", "ANTHROPIC_AUTH_TOKEN": "tok"}


class TestSelfcheck:
    def _selfcheck(self, monkeypatch, outcome):
        opener = _Opener(outcome)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
        return oi.selfcheck(_ENV), opener

    def test_forced_local_response_passes(self, monkeypatch):
        result, opener = self._selfcheck(monkeypatch, _Response({"X-Proxy-Route-Target": "local_forced"}))
        assert result == {"ok": True, "route_target": "local_forced"}
        request = opener.requests[0]
        assert request.full_url == "http://127.0.0.1:4000/v1/messages" and request.get_method() == "POST"
        assert request.get_header("X-proxy-route-to") == "local"
        assert request.get_header("X-claude-code-session-id") == "orcbbbb12-run-1"
        assert request.get_header("Authorization") == "Bearer tok"
        assert json.loads(request.data)["max_tokens"] == 1

    def test_wrong_or_missing_target_fails(self, monkeypatch):
        result, _ = self._selfcheck(monkeypatch, _Response({"X-Proxy-Route-Target": "cloud"}))
        assert result["ok"] is False and "cloud" in result["reason"]
        result, _ = self._selfcheck(monkeypatch, _Response({}))
        assert result["ok"] is False and "（没有）" in result["reason"]

    def test_http_error_still_checks_the_header(self, monkeypatch):
        error = urllib.error.HTTPError("http://x", 400, "bad", {"X-Proxy-Route-Target": "local_forced"}, None)
        assert self._selfcheck(monkeypatch, error)[0]["ok"] is True

    def test_request_that_never_reaches_the_proxy_fails(self, monkeypatch):
        result, _ = self._selfcheck(monkeypatch, urllib.error.URLError(ConnectionRefusedError()))
        assert result["ok"] is False and "没有发到代理" in result["reason"]

    def test_missing_base_url_or_header_fails_without_sending(self, monkeypatch):
        opener = _Opener(_Response({}))
        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
        assert "ANTHROPIC_BASE_URL" in oi.selfcheck(dict(_ENV, ANTHROPIC_BASE_URL=""))["reason"]
        assert "X-Proxy-Route-To" in oi.selfcheck(dict(_ENV, ANTHROPIC_CUSTOM_HEADERS="A: b"))["reason"]
        assert opener.requests == []


# ═══════════════════════════════════════════════════════════════
# 命令行
# ═══════════════════════════════════════════════════════════════


def _args(action, **overrides):
    base = dict(orca_action=action, json_mode=False, task="", repo="", pack="", sub="", prompt="",
                dry_run=False, run_id="", model="")
    base.update(overrides)
    return argparse.Namespace(**base)


def _patched(monkeypatch, tmp_path):
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: _config(tmp_path))


class TestCommands:
    def test_precheck_exit_code_follows_the_report(self, monkeypatch, tmp_path, capsys):
        _patched(monkeypatch, tmp_path)
        _quiet_all(monkeypatch)
        cmd_orca(_args("precheck"))
        assert "冻结预检" in capsys.readouterr().out
        _frozen(monkeypatch)
        with pytest.raises(SystemExit) as info:
            cmd_orca(_args("precheck", json_mode=True))
        assert info.value.code == EX_ERROR
        assert json.loads(capsys.readouterr().out)["ok"] is False

    def test_submit_prints_card_id(self, home, monkeypatch, tmp_path, capsys):
        _patched(monkeypatch, tmp_path)
        _quiet_all(monkeypatch)
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {
            "name": name, "version": "1", "title": "t", "description": ""})
        cmd_orca(_args("submit", pack="demo", repo=str(tmp_path)))
        out = capsys.readouterr().out
        assert "已建卡" in out and "卡片编号: card-" in out and "Web 台看板里派发" in out

    def test_submit_refusal_uses_its_exit_code(self, monkeypatch, tmp_path, capsys):
        _patched(monkeypatch, tmp_path)
        _quiet_all(monkeypatch)
        _frozen(monkeypatch)
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {
            "name": name, "version": "1", "title": "t", "description": ""})
        with pytest.raises(SystemExit) as info:
            cmd_orca(_args("submit", pack="demo", repo=str(tmp_path)))
        assert info.value.code == EX_ERROR
        assert "预检未通过" in capsys.readouterr().out

    def test_adopt_and_release_round_trip(self, home, monkeypatch, capsys):
        task_dir = _task(home)
        _registered(monkeypatch)
        monkeypatch.setattr(cfg, "load_config", lambda *a, **k: {})
        cmd_orca(_args("adopt", task=task_dir.name))
        out = capsys.readouterr().out
        assert "orca agent launch --agent claude --worktree path:" in out and "由你执行" in out
        cmd_orca(_args("release", task=task_dir.name))
        assert "已解除" in capsys.readouterr().out
        assert not (task_dir / "sub-1" / ".adopted").exists()

    def test_adopt_refusal_prints_the_registration_command(self, home, monkeypatch, capsys):
        task_dir = _task(home)
        monkeypatch.setattr(ob, "card_id_for", lambda path, config: None)
        monkeypatch.setattr(cfg, "load_config", lambda *a, **k: {})
        with pytest.raises(SystemExit) as info:
            cmd_orca(_args("adopt", task=task_dir.name))
        assert info.value.code == EX_ERROR
        assert "orca repo add --path" in capsys.readouterr().out

    def test_selfcheck_exit_code(self, monkeypatch, capsys):
        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener(
            _Response({"X-Proxy-Route-Target": "local_forced"})))
        monkeypatch.setenv("ANTHROPIC_BASE_URL", _ENV["ANTHROPIC_BASE_URL"])
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", _ENV["ANTHROPIC_CUSTOM_HEADERS"])
        cmd_orca(_args("selfcheck"))
        assert "自检通过" in capsys.readouterr().out
        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: _Opener(_Response({})))
        with pytest.raises(SystemExit) as info:
            cmd_orca(_args("selfcheck"))
        assert info.value.code == EX_ERROR

    def test_template_prints_env_block(self, monkeypatch, tmp_path, capsys):
        _patched(monkeypatch, tmp_path)
        monkeypatch.setattr(oi, "load_pack_info", lambda name: {
            "name": "demo", "version": "1", "title": "t", "description": ""})
        cmd_orca(_args("template", pack="demo", repo=str(tmp_path), run_id="run-7"))
        out = capsys.readouterr().out
        assert "ANTHROPIC_BASE_URL=http://127.0.0.1:4000" in out
        assert "\\nX-Proxy-Route-To: local" in out and "AGENT_GO_ORIGIN=orca:auto:run-7" in out
