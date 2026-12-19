"""ISSUE-71 任务租约与 stale 检测/安全回收单测（agent_go/lease.py）。

覆盖验收点：
- 模拟过期租约：进程已死 + 心跳冻结 → stale 判定与安全清理标记
- 活进程不误判：pid 存活（测试进程自身）/ 心跳新鲜 / .task.lock 持有 → 不标不判 stale
- 清理幂等：重复 clean --stale 不重复处置（already_marked）
- trust 排除 stale：僵尸 EXECUTING 不进样本统计
- 集成：list 标注、doctor 软项、clean --stale、pipeline 心跳租约生命周期
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from agent_go import lease as lease_mod


# ── 测试脚手架 ───────────────────────────────────────────────


def _dead_pid() -> int:
    """拿一个确定已死亡的 pid：spawn true 立即回收（kill(0) → ProcessLookupError）。"""
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def _make_task(tmp_path, task_id, status="EXECUTING", schema_version=1,
               lease_pid=None, heartbeat=None, meta_extra=None):
    """造一个任务目录；lease_pid 非 None 时写租约，heartbeat 可回拨心跳。"""
    td = tmp_path / task_id
    td.mkdir()
    meta = {"task_id": task_id, "status": status, "subtasks": [], "results": []}
    if schema_version:
        meta["status_schema_version"] = schema_version
    if meta_extra:
        meta.update(meta_extra)
    (td / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if lease_pid is not None:
        lease_mod.write_lease(td, pid=lease_pid)
        if heartbeat is not None:
            lease = json.loads((td / "lease.json").read_text(encoding="utf-8"))
            lease["heartbeat"] = heartbeat
            (td / "lease.json").write_text(json.dumps(lease), encoding="utf-8")
    return td


def _age(path: Path, hours: float) -> None:
    old = time.time() - hours * 3600
    os.utime(path, (old, old))


# ── 租约读写 ─────────────────────────────────────────────────


class TestLeaseIO:
    def test_write_and_read(self, tmp_path):
        td = tmp_path / "task-a"
        td.mkdir()
        lease = lease_mod.write_lease(td)
        assert lease["pid"] == os.getpid()
        assert isinstance(lease["heartbeat"], float)
        loaded = lease_mod.read_lease(td)
        assert loaded["pid"] == os.getpid()
        assert "started_at" in loaded

    def test_write_lease_explicit_pid(self, tmp_path):
        td = tmp_path / "task-a"
        td.mkdir()
        lease_mod.write_lease(td, pid=12345)
        assert lease_mod.read_lease(td)["pid"] == 12345

    def test_touch_preserves_pid_and_refreshes_heartbeat(self, tmp_path):
        td = _make_task(tmp_path, "task-a", lease_pid=999)
        lp = td / "lease.json"
        data = json.loads(lp.read_text(encoding="utf-8"))
        data["heartbeat"] = time.time() - 7200
        lp.write_text(json.dumps(data), encoding="utf-8")

        assert lease_mod.touch_lease(td) is True
        refreshed = lease_mod.read_lease(td)
        assert refreshed["pid"] == 999, "刷新不应改写 pid"
        assert refreshed["heartbeat"] > time.time() - 60, "心跳应刷新到当前"

    def test_touch_without_lease_is_noop(self, tmp_path):
        td = tmp_path / "task-a"
        td.mkdir()
        assert lease_mod.touch_lease(td) is False

    def test_read_missing_or_invalid(self, tmp_path):
        td = tmp_path / "task-a"
        td.mkdir()
        assert lease_mod.read_lease(td) is None
        (td / "lease.json").write_text("not json", encoding="utf-8")
        assert lease_mod.read_lease(td) is None

    def test_remove_lease_idempotent(self, tmp_path):
        td = _make_task(tmp_path, "task-a", lease_pid=1)
        lease_mod.remove_lease(td)
        assert not (td / "lease.json").exists()
        lease_mod.remove_lease(td)  # 二次移除不抛错


class TestPidAlive:
    def test_self_alive(self):
        assert lease_mod.pid_alive(os.getpid()) is True

    def test_dead_pid(self):
        assert lease_mod.pid_alive(_dead_pid()) is False

    def test_invalid_pid_unknown(self):
        assert lease_mod.pid_alive(0) is None
        assert lease_mod.pid_alive(-1) is None
        assert lease_mod.pid_alive("999") is None
        assert lease_mod.pid_alive(None) is None


# ── stale 判定 ───────────────────────────────────────────────


class TestStaleInfo:
    def test_expired_lease_dead_process_is_stale(self, tmp_path):
        """模拟过期租约：进程已死 + 心跳冻结 2h（阈值 30min）→ stale。"""
        td = _make_task(tmp_path, "task-z", lease_pid=_dead_pid(),
                        heartbeat=time.time() - 2 * 3600)
        info = lease_mod.stale_info(td, threshold_minutes=30)
        assert info["candidate"] is True
        assert info["stale"] is True
        assert info["pid_alive"] is False
        assert any("进程已不存在" in r for r in info["reasons"])
        assert any("心跳超期" in r for r in info["reasons"])

    def test_dead_process_with_fresh_heartbeat_is_stale_for_listing(self, tmp_path):
        """「或」口径：pid 已死即 stale（心跳新鲜只说明刚死不久）；但安全清理另要求心跳超期。"""
        td = _make_task(tmp_path, "task-d", lease_pid=_dead_pid(),
                        heartbeat=time.time() - 10)
        info = lease_mod.stale_info(td, threshold_minutes=30)
        assert info["stale"] is True
        assert any("进程已不存在" in r for r in info["reasons"])
        assert info["heartbeat_age_min"] <= 30

    def test_live_process_fresh_heartbeat_not_stale(self, tmp_path):
        """活进程不误判：pid=当前测试进程（存活）+ 心跳新鲜 → 非 stale。"""
        td = _make_task(tmp_path, "task-live", lease_pid=os.getpid(),
                        heartbeat=time.time())
        info = lease_mod.stale_info(td, threshold_minutes=30)
        assert info["candidate"] is True
        assert info["stale"] is False
        assert info["pid_alive"] is True

    def test_live_process_expired_heartbeat_flagged_but_not_cleanable(self, tmp_path):
        """「或」口径：心跳超期即标注 stale（活但挂起的进程需要人注意）；清理侧因 pid 存活拒绝。"""
        td = _make_task(tmp_path, "task-hung", lease_pid=os.getpid(),
                        heartbeat=time.time() - 2 * 3600)
        info = lease_mod.stale_info(td, threshold_minutes=30)
        assert info["stale"] is True
        assert any("心跳超期" in r for r in info["reasons"])
        safe, reason = lease_mod._cleanup_safe(td, info)
        assert safe is False
        assert reason == "pid_alive"

    def test_no_lease_falls_back_to_meta_mtime(self, tmp_path):
        """无租约旧任务（存量僵尸）→ 回退 meta.json mtime 判活。"""
        td = _make_task(tmp_path, "task-old", status="EXECUTING")
        _age(td / "meta.json", hours=2)
        info = lease_mod.stale_info(td, threshold_minutes=30)
        assert info["stale"] is True
        assert info["has_lease"] is False

    def test_heartbeat_file_fallback(self, tmp_path):
        """无租约但有 heartbeat 文件（旧心跳机制任务）→ 用 heartbeat mtime。"""
        td = _make_task(tmp_path, "task-hb")
        hb = td / "heartbeat"
        hb.touch()
        _age(hb, hours=2)
        _age(td / "meta.json", hours=0.1)  # meta 很新，排除 meta 判活路径
        info = lease_mod.stale_info(td, threshold_minutes=30)
        assert info["stale"] is True

    def test_terminal_status_not_candidate(self, tmp_path):
        for status in ("completed", "DELIVERY_READY", "VERIFICATION_FAILED"):
            td = _make_task(tmp_path, f"task-{status}", status=status)
            _age(td / "meta.json", hours=24)
            info = lease_mod.stale_info(td, threshold_minutes=30)
            assert info["candidate"] is False, status
            assert info["stale"] is False

    def test_paused_not_candidate(self, tmp_path):
        """PAUSED 是用户主动暂停，不算僵尸。"""
        td = _make_task(tmp_path, "task-paused", status="PAUSED")
        _age(td / "meta.json", hours=24)
        assert lease_mod.stale_info(td, threshold_minutes=30)["stale"] is False

    def test_already_stale_aborted_not_recandidate(self, tmp_path):
        """已标记 stale_aborted 的任务不再重复判定（幂等基础）。"""
        td = _make_task(tmp_path, "task-marked", status="stale_aborted")
        _age(td / "meta.json", hours=24)
        info = lease_mod.stale_info(td, threshold_minutes=30)
        assert info["candidate"] is False
        assert lease_mod.is_stale_task_dir(td) is True  # 但仍算 stale（trust 排除）

    def test_missing_meta_not_stale(self, tmp_path):
        td = tmp_path / "task-empty"
        td.mkdir()
        assert lease_mod.stale_info(td)["candidate"] is False

    def test_missing_task_dir_not_stale(self, tmp_path):
        assert lease_mod.is_stale_task_dir(tmp_path / "task-none") is False


class TestThreshold:
    def test_config_override(self):
        assert lease_mod.stale_threshold_minutes({"lease": {"stale_minutes": 15}}) == 15

    def test_default_when_missing(self):
        assert lease_mod.stale_threshold_minutes({}) == 30

    def test_invalid_falls_back_to_default(self):
        assert lease_mod.stale_threshold_minutes({"lease": {"stale_minutes": "abc"}}) == 30
        assert lease_mod.stale_threshold_minutes({"lease": {"stale_minutes": -5}}) == 30
        assert lease_mod.stale_threshold_minutes({"lease": None}) == 30


# ── 安全清理 ─────────────────────────────────────────────────


class TestCleanupStaleTasks:
    def test_marks_dead_process_expired_heartbeat(self, tmp_path):
        """核心路径：进程已死 + 心跳超期 → 标记 stale_aborted（不删目录）。"""
        td = _make_task(tmp_path, "task-z", lease_pid=_dead_pid(),
                        heartbeat=time.time() - 2 * 3600)
        result = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert result["marked"] == ["task-z"]
        meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
        assert meta["status"] == "stale_aborted"
        assert "stale_aborted_at" in meta
        assert meta["stale_reasons"]
        assert td.exists(), "标记式清理不删除目录"
        assert (td / "lease.json").exists(), "过期租约作为证据保留"

    def test_live_process_never_marked(self, tmp_path):
        """绝不误删/误标活任务：pid 存活 + 心跳新鲜 → 跳过。"""
        td = _make_task(tmp_path, "task-live", lease_pid=os.getpid(),
                        heartbeat=time.time())
        result = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert result["marked"] == []
        meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
        assert meta["status"] == "EXECUTING"

    def test_dead_process_fresh_heartbeat_grace_window(self, tmp_path):
        """进程刚死但心跳未超期 → 冷却期内不处置（防抖）。"""
        _make_task(tmp_path, "task-fresh", lease_pid=_dead_pid(),
                   heartbeat=time.time())
        result = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert result["marked"] == []
        assert result["skipped_live"] == 1

    def test_task_lock_held_skips(self, tmp_path):
        """.task.lock 被活进程持有 → 拒绝处置（覆盖无租约旧任务的存活保护）。"""
        import fcntl
        td = _make_task(tmp_path, "task-locked")
        _age(td / "meta.json", hours=2)
        lock_file = (td / ".task.lock").open("a+", encoding="utf-8")
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
            assert result["marked"] == []
            meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
            assert meta["status"] == "EXECUTING"
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()

    def test_skips_preserved_and_adopted(self, tmp_path):
        """.preserved/.adopted 人工现场一律跳过（即使判据全中）。"""
        dead = _dead_pid()
        td1 = _make_task(tmp_path, "task-preserve", lease_pid=dead,
                         heartbeat=time.time() - 2 * 3600)
        td2 = _make_task(tmp_path, "task-adopted", lease_pid=dead,
                         heartbeat=time.time() - 2 * 3600)
        (td1 / "sub-1").mkdir()
        (td1 / "sub-1" / ".preserved").write_text("", encoding="utf-8")
        (td2 / "sub-2").mkdir()
        (td2 / "sub-2" / ".adopted").write_text("", encoding="utf-8")
        result = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert result["marked"] == []
        assert sorted(result["skipped_preserved"]) == ["task-adopted", "task-preserve"]

    def test_idempotent_second_run(self, tmp_path):
        """清理幂等：首轮标记后，二轮 already_marked 不重复处置。"""
        _make_task(tmp_path, "task-z", lease_pid=_dead_pid(),
                   heartbeat=time.time() - 2 * 3600)
        first = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert first["marked"] == ["task-z"]
        second = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert second["marked"] == []
        assert second["already_marked"] == 1

    def test_terminal_tasks_untouched(self, tmp_path):
        td = _make_task(tmp_path, "task-done", status="DELIVERY_READY")
        _age(td / "meta.json", hours=48)
        result = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert result["marked"] == []
        meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
        assert meta["status"] == "DELIVERY_READY"

    def test_legacy_running_status_marked(self, tmp_path):
        """存量 legacy running（无 schema_version）僵尸同样可被标记。"""
        td = _make_task(tmp_path, "task-legacy", status="running", schema_version=0)
        _age(td / "meta.json", hours=2)
        result = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert result["marked"] == ["task-legacy"]
        meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
        assert meta["status"] == "stale_aborted"

    def test_corrupt_meta_skipped(self, tmp_path):
        td = tmp_path / "task-bad"
        td.mkdir()
        (td / "meta.json").write_text("{broken", encoding="utf-8")
        result = lease_mod.cleanup_stale_tasks(tmp_path, threshold_minutes=30)
        assert result["marked"] == []


# ── 扫描与排除 ───────────────────────────────────────────────


class TestScanAndExclude:
    def test_scan_stale_tasks(self, tmp_path):
        _make_task(tmp_path, "task-z", lease_pid=_dead_pid(),
                   heartbeat=time.time() - 2 * 3600)
        _make_task(tmp_path, "task-live", lease_pid=os.getpid(), heartbeat=time.time())
        rows = lease_mod.scan_stale_tasks(tmp_path, threshold_minutes=30)
        assert [r["task_id"] for r in rows] == ["task-z"]
        assert rows[0]["reasons"]

    def test_exclude_stale_task_dirs(self, tmp_path):
        stale = _make_task(tmp_path, "task-z", lease_pid=_dead_pid(),
                           heartbeat=time.time() - 2 * 3600)
        live = _make_task(tmp_path, "task-live", lease_pid=os.getpid(),
                          heartbeat=time.time())
        done = _make_task(tmp_path, "task-done", status="DELIVERY_READY")
        marked = _make_task(tmp_path, "task-marked", status="stale_aborted")
        kept, excluded = lease_mod.exclude_stale_task_dirs(
            [stale, live, done, marked], threshold_minutes=30)
        assert set(excluded) == {stale, marked}
        assert set(kept) == {live, done}


# ── CLI 集成 ─────────────────────────────────────────────────


class TestCmdListAnnotation:
    def test_stale_task_annotated_with_guidance(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr("agent_go.cli.AGENT_GO_DIR", tmp_path)
        _make_task(tmp_path, "task-z", lease_pid=_dead_pid(),
                   heartbeat=time.time() - 2 * 3600)
        _make_task(tmp_path, "task-done", status="DELIVERY_READY")
        from agent_go.cli import cmd_list
        cmd_list()
        out = capsys.readouterr().out
        assert "task-z" in out
        assert "stale" in out
        assert "clean --stale" in out, "应输出安全处置指引"
        # 正常完成的任务不标注
        done_line = next(ln for ln in out.splitlines() if "task-done" in ln)
        assert "stale" not in done_line

    def test_no_stale_no_guidance_block(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr("agent_go.cli.AGENT_GO_DIR", tmp_path)
        _make_task(tmp_path, "task-live", lease_pid=os.getpid(), heartbeat=time.time())
        from agent_go.cli import cmd_list
        cmd_list()
        out = capsys.readouterr().out
        assert "安全处置" not in out


class TestCmdCleanStale:
    def test_clean_stale_marks_and_reports(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr("agent_go.cli.AGENT_GO_DIR", tmp_path)
        td = _make_task(tmp_path, "task-z", lease_pid=_dead_pid(),
                        heartbeat=time.time() - 2 * 3600)
        live = _make_task(tmp_path, "task-live", lease_pid=os.getpid(),
                          heartbeat=time.time())
        from agent_go.cli import cmd_clean
        cmd_clean(SimpleNamespace(stale=True, older_than=None, fixture_worktrees=False))
        out = capsys.readouterr().out
        assert "已标记 stale_aborted: task-z" in out
        meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
        assert meta["status"] == "stale_aborted"
        live_meta = json.loads((live / "meta.json").read_text(encoding="utf-8"))
        assert live_meta["status"] == "EXECUTING", "活任务不被处置"
        assert (live).exists() and td.exists(), "标记式清理不删目录"

    def test_clean_stale_empty(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr("agent_go.cli.AGENT_GO_DIR", tmp_path)
        from agent_go.cli import cmd_clean
        cmd_clean(SimpleNamespace(stale=True, older_than=None, fixture_worktrees=False))
        assert "无 stale 任务" in capsys.readouterr().out


class TestCmdTrustExcludesStale:
    def test_stale_excluded_from_task_count(self, tmp_path, capsys, monkeypatch):
        """僵尸 EXECUTING 不进 trust 样本；已完成任务保留。"""
        monkeypatch.setattr("agent_go.cli.AGENT_GO_DIR", tmp_path)
        _make_task(tmp_path, "task-z", lease_pid=_dead_pid(),
                   heartbeat=time.time() - 2 * 3600,
                   meta_extra={"repo": "/home/me/real-repo"})
        _make_task(tmp_path, "task-done", status="DELIVERY_READY",
                   meta_extra={"repo": "/home/me/real-repo"})
        marked = _make_task(tmp_path, "task-marked", status="stale_aborted",
                            meta_extra={"repo": "/home/me/real-repo"})
        from agent_go.cli import cmd_trust
        args = SimpleNamespace(watch_repo="", watch_off="", annotate="",
                               recent_window=30, include_bench=False, json_mode=True)
        cmd_trust(args)
        out = capsys.readouterr().out
        payload = json.loads(out[out.index("{"):])
        assert payload["task_count"] == 1, "stale 任务应排除出样本"
        assert payload["excluded_stale"] == 2
        assert marked.exists(), "trust 排除只影响统计，不动目录"
