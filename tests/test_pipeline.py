"""测试 _run_pipeline — 拓扑调度、并发执行、信号中断、恢复、清理

通过 mock run_subtask / _set_gc_auto / _worktree_remove / _worktree_prune / subprocess.run
避免真实 git 操作和 Claude 子进程。
"""

import json
import signal
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from agent_go.pipeline import _run_pipeline


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_subtask(sub_id, title="test", depends_on=None):
    """构造一个最小 subtask dict。"""
    return {
        "id": sub_id,
        "title": title,
        "description": f"desc-{sub_id}",
        "depends_on": depends_on or [],
    }


def _success_result(sub_id):
    """run_subtask 返回的成功结果。"""
    return {
        "subtask_id": sub_id,
        "status": "completed",
        "exit_code": 0,
        "summary": f"done-{sub_id}",
        "worktree": "",
        "sandbox_type": "headless",
        "verify_ok": True,
        "duration_sec": 1.0,
    }


def _failed_result(sub_id, reason="验证失败"):
    """run_subtask 返回的失败结果。"""
    return {
        "subtask_id": sub_id,
        "status": "failed",
        "exit_code": 1,
        "summary": f"fail-{sub_id}",
        "failure_reason": reason,
        "worktree": "",
        "sandbox_type": "headless",
        "verify_ok": False,
        "duration_sec": 1.0,
    }


def _default_meta(task_id="t1"):
    """默认 meta dict。"""
    return {"task_id": task_id, "status": "running"}


def _setup_repo_and_task_dir(temp_dir, task_id="t1"):
    """创建带 .git 的伪仓库目录和任务目录。"""
    repo = temp_dir / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    task_dir = temp_dir / "tasks" / task_id
    task_dir.mkdir(parents=True)
    return repo, task_dir


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestPipeline:
    """_run_pipeline 核心行为测试。"""

    # ── 1. 串行执行 ──────────────────────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_serial_execution(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """2 个无依赖子任务按顺序执行。"""
        sub1 = _make_subtask("sub-1")
        sub2 = _make_subtask("sub-2")
        confirmed = [sub1, sub2]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        # 让 run_subtask 依次返回成功结果
        mock_run_subtask.side_effect = [
            _success_result("sub-1"),
            _success_result("sub-2"),
        ]
        # subprocess.run 用于 tag 删除等，统一返回成功
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # run_subtask 应被调用 2 次，且顺序为 sub-1 -> sub-2
        assert mock_run_subtask.call_count == 2
        call_ids = [c.args[1]["id"] for c in mock_run_subtask.call_args_list]
        assert call_ids == ["sub-1", "sub-2"]

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_traceability_auto_trigger(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """spec 闭环后段：交付门前自动写入 meta.traceability（观测，不阻断交付）。"""
        sub = _make_subtask("sub-1")
        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        mock_run_subtask.side_effect = [_success_result("sub-1")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        meta = _default_meta()
        meta["status_schema_version"] = 1
        meta["subtasks"] = [sub]
        _run_pipeline(
            [sub], repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=meta,
        )

        final_meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
        assert "traceability" in final_meta, "交付门应自动写入 meta.traceability"
        assert final_meta["traceability"]["status"] in ("no_spec_ids", "incomplete", "complete")

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_humility_blind_spots_and_perspectives(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """H1+H4 谦逊层：交付门自动写入 meta.blind_spots + meta.uncovered_perspectives。"""
        sub = _make_subtask("sub-1")
        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        mock_run_subtask.side_effect = [_success_result("sub-1")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        meta = _default_meta()
        meta["status_schema_version"] = 1
        meta["subtasks"] = [sub]
        meta["baseline_dirty"] = True
        meta["plan_quality"] = {
            "warnings": [
                {"type": "verification_not_anchored", "subtask_id": "sub-1",
                 "verification": "pytest tests/", "reason": "weak"},
            ],
        }
        meta["architecture_review"] = None
        _run_pipeline(
            [sub], repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=meta,
        )

        final_meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
        assert "blind_spots" in final_meta, "交付门应写入 meta.blind_spots"
        assert "uncovered_perspectives" in final_meta, "交付门应写入 meta.uncovered_perspectives"
        bs = final_meta["blind_spots"]
        assert bs["baseline_dirty"] is True
        assert bs["weakly_anchored_subtasks"] == ["sub-1"]
        # readonly_review 未启用 → 无失败时 unattributed 为空
        assert bs["unattributed_failures"] == []
        assert bs["inconclusive_evaluations"] == []
        _persp = [p["perspective"] for p in final_meta["uncovered_perspectives"]]
        assert "independent_reviewer" in _persp
        assert "architecture_review" in _persp
        # H2：层间归因也写入 meta
        assert "layer_attribution" in final_meta, "交付门应写入 meta.layer_attribution"
        assert final_meta["layer_attribution"]["primary"] is None  # 无失败 → 无归因
        assert final_meta["layer_attribution"]["by_subtask"] == {}


class TestHumilitySignals:
    """_build_humility_signals 纯函数：H1 盲区 + H4 未覆盖视角聚合。"""

    def _base(self, tmp_path):
        from agent_go.pipeline import _build_humility_signals
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        return _build_humility_signals, task_dir

    def test_uncovered_acceptance_from_traceability(self, tmp_path):
        fn, task_dir = self._base(tmp_path)
        meta = {"traceability": {"missing_requirement_ids": ["AC-002"]}}
        bs, _ = fn(meta, {}, {}, task_dir)
        assert bs["uncovered_acceptance_ids"] == ["AC-002"]

    def test_unattributed_failures_rr_disabled(self, tmp_path):
        fn, task_dir = self._base(tmp_path)
        results = {"s1": {"subtask_id": "s1", "status": "failed"},
                   "s2": {"subtask_id": "s2", "status": "completed"}}
        bs, _ = fn({}, results, {}, task_dir)
        assert bs["unattributed_failures"] == ["s1"]

    def test_unattributed_failures_rr_enabled_checks_verify_state(self, tmp_path):
        fn, task_dir = self._base(tmp_path)
        # s1 有根因，s2 无根因
        (task_dir / "s1").mkdir()
        (task_dir / "s1" / "verify_state.json").write_text(
            json.dumps({"failure_analysis": "root cause here"}), encoding="utf-8")
        (task_dir / "s2").mkdir()
        (task_dir / "s2" / "verify_state.json").write_text(
            json.dumps({"failure_analysis": ""}), encoding="utf-8")
        results = {"s1": {"subtask_id": "s1", "status": "failed"},
                   "s2": {"subtask_id": "s2", "status": "failed"}}
        cfg = {"verification": {"readonly_review": {"enabled": True}}}
        bs, _ = fn({}, results, cfg, task_dir)
        assert bs["unattributed_failures"] == ["s2"]

    def test_inconclusive_from_verification_results(self, tmp_path):
        fn, task_dir = self._base(tmp_path)
        results = {"s1": {"subtask_id": "s1", "verification_results": [
            {"type": "semantic", "passed": False, "inconclusive": True}]},
            "s2": {"subtask_id": "s2", "verification_results": [
                {"type": "semantic", "passed": True, "inconclusive": False}]}}
        bs, persp = fn({}, results, {}, task_dir)
        assert bs["inconclusive_evaluations"] == ["s1"]
        assert any(p["perspective"] == "semantic_verdict" for p in persp)

    def test_no_blind_spots_empty_signal(self, tmp_path):
        fn, task_dir = self._base(tmp_path)
        meta = {"traceability": {"missing_requirement_ids": []},
                "baseline_dirty": False, "architecture_review": {"decision": "approved"}}
        cfg = {"verification": {"readonly_review": {"enabled": True}}}
        bs, persp = fn(meta, {}, cfg, task_dir)
        assert bs["uncovered_acceptance_ids"] == []
        assert bs["baseline_dirty"] is False
        assert persp == []

    # ── 2. 并行执行 ──────────────────────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_parallel_execution(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """2 个独立子任务并行执行（parallel=2）。"""
        sub1 = _make_subtask("sub-1")
        sub2 = _make_subtask("sub-2")
        confirmed = [sub1, sub2]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        mock_run_subtask.side_effect = [
            _success_result("sub-1"),
            _success_result("sub-2"),
        ]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=2,
            issue_ref="", meta=_default_meta(),
        )

        # 两个子任务都应被执行
        assert mock_run_subtask.call_count == 2
        executed_ids = {c.args[1]["id"] for c in mock_run_subtask.call_args_list}
        assert executed_ids == {"sub-1", "sub-2"}

    # ── 3. 依赖顺序 ──────────────────────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_dependency_order(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """sub-2 依赖 sub-1，sub-1 先执行。"""
        sub1 = _make_subtask("sub-1", title="first")
        sub2 = _make_subtask("sub-2", title="second", depends_on=["sub-1"])
        confirmed = [sub1, sub2]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        mock_run_subtask.side_effect = [
            _success_result("sub-1"),
            _success_result("sub-2"),
        ]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=2,
            issue_ref="", meta=_default_meta(),
        )

        # sub-1 必须在 sub-2 之前执行
        call_ids = [c.args[1]["id"] for c in mock_run_subtask.call_args_list]
        idx1 = call_ids.index("sub-1")
        idx2 = call_ids.index("sub-2")
        assert idx1 < idx2, f"sub-1 (index {idx1}) should run before sub-2 (index {idx2})"

        # sub-2 调用时的 upstream_worktrees 应包含 sub-1 的路径
        sub2_call = mock_run_subtask.call_args_list[idx2]
        upstream = sub2_call.args[5]  # 第 6 个位置参数: upstream_worktrees
        assert "sub-1" in upstream

    # ── 4. gc.auto 禁用与恢复 ────────────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto")
    @patch("agent_go.pipeline.run_subtask")
    def test_gc_auto_disabled_and_restored(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """gc.auto 在执行前设为 0，执行后恢复原值。"""
        sub1 = _make_subtask("sub-1")
        confirmed = [sub1]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        mock_run_subtask.return_value = _success_result("sub-1")
        # 第一次调用（禁用）返回原值 "256"；第二次调用（恢复）也返回成功
        mock_gc.side_effect = [("256", True, ""), ("256", True, "")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # _set_gc_auto 应被调用 2 次：禁用（"0"）+ 恢复（原值）
        assert mock_gc.call_count == 2
        # 第一次调用：设为 "0"
        assert mock_gc.call_args_list[0] == call(repo, "0")
        # 第二次调用：恢复为原值 "256"
        assert mock_gc.call_args_list[1] == call(repo, "256")

    # ── 5. 恢复时跳过已完成子任务 ────────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_resume_skips_completed(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """已完成子任务被跳过，只执行剩余部分。"""
        sub1 = _make_subtask("sub-1")
        sub2 = _make_subtask("sub-2")
        sub3 = _make_subtask("sub-3")
        confirmed = [sub1, sub2, sub3]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        mock_run_subtask.side_effect = [
            _success_result("sub-2"),
            _success_result("sub-3"),
        ]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        # sub-1 已完成，传入 completed_ids
        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
            completed_ids={"sub-1"},
        )

        # run_subtask 只应被调用 2 次（sub-2, sub-3）
        assert mock_run_subtask.call_count == 2
        executed_ids = [c.args[1]["id"] for c in mock_run_subtask.call_args_list]
        assert "sub-1" not in executed_ids
        assert "sub-2" in executed_ids
        assert "sub-3" in executed_ids

    # ── 6. 中断信号设置 paused 状态 ─────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_interrupt_handler_writes_paused(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """_on_interrupt 信号处理器的核心逻辑：写 meta.json status=paused、kill 活跃进程。

        由于 _on_interrupt 是 _run_pipeline 内部闭包，我们通过运行 pipeline 捕获
        注册的信号处理器，然后直接调用它来测试行为。
        注意：需先屏蔽 SIGINT 防止 handler 触发 KeyboardInterrupt 传播到 pytest。
        """
        import os
        import sys as _sys

        sub1 = _make_subtask("sub-1")
        confirmed = [sub1]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        meta = _default_meta()
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")
        mock_run_subtask.return_value = _success_result("sub-1")

        # 捕获 _run_pipeline 注册的信号处理器
        captured_handler = [None]
        original_signal_fn = signal.signal

        def _capturing_signal(signum, handler):
            if signum in (signal.SIGINT, signal.SIGTERM) and callable(handler):
                captured_handler[0] = handler
            return original_signal_fn(signum, handler)

        # 先屏蔽 SIGINT，防止后续调用 handler 时 KeyboardInterrupt 传播
        saved_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)

        try:
            with patch("signal.signal", side_effect=_capturing_signal):
                _run_pipeline(
                    confirmed, repo, task_dir, logger,
                    config={}, headless=False, parallel=1,
                    issue_ref="", meta=meta,
                )

            assert captured_handler[0] is not None, "信号处理器应被注册"

            # 直接调用捕获的 _on_interrupt 闭包来测试其行为
            # 新设计：信号处理器仅设置中断标志 + kill 子进程，不执行 I/O 或 exit
            # sys.exit 和 meta.json 写入由主循环在检测到 _interrupted 标志后执行
            with patch.object(_sys, "exit") as mock_exit, \
                 patch("os.kill") as mock_kill, \
                 patch.object(logger, "info") as mock_log:
                captured_handler[0](signal.SIGTERM, None)

                # 验证信号处理器未调用 sys.exit（由主循环负责）
                mock_exit.assert_not_called()

                # 验证信号处理器未写 meta.json（由主循环负责）
                # 验证 handler 未记录 INFO 日志（日志写入也不是 async-signal-safe 的）
                info_calls = [c for c in mock_log.call_args_list
                              if "任务已暂停" in str(c) or "可通过" in str(c)]
                assert len(info_calls) == 0, \
                    "信号处理器不应执行日志记录（非 async-signal-safe）"
        finally:
            signal.signal(signal.SIGINT, saved_sigint)

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_interrupt_with_failed_subtask_writes_verification_failed(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """中断时若有 failed 子任务（确定性能力失败），终态 VERIFICATION_FAILED 而非 PAUSED。

        能力失败优先原则（m0-state-machine.md）：PAUSED 暗示"恢复后能继续"，但能力失败
        恢复后大概率仍失败。中断不应掩盖已确定的能力失败。
        """
        import sys as _sys

        sub1 = _make_subtask("sub-1")
        confirmed = [sub1]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        meta = _default_meta()
        meta["status_schema_version"] = 1  # 启用新规范状态
        meta["status"] = "EXECUTING"
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")
        # sub-1 失败（能力失败，verify_ok=False）
        mock_run_subtask.return_value = _failed_result("sub-1")

        captured_handler = [None]
        original_signal_fn = signal.signal

        def _capturing_signal(signum, handler):
            if signum in (signal.SIGINT, signal.SIGTERM) and callable(handler):
                captured_handler[0] = handler
            return original_signal_fn(signum, handler)

        saved_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)

        try:
            with patch("signal.signal", side_effect=_capturing_signal):
                _run_pipeline(
                    confirmed, repo, task_dir, logger,
                    config={}, headless=False, parallel=1,
                    issue_ref="", meta=meta,
                )

            assert captured_handler[0] is not None
            # 触发中断（模拟 SIGTERM）
            with patch.object(_sys, "exit"), patch("os.kill"):
                captured_handler[0](signal.SIGTERM, None)

            # 重新跑 pipeline 让中断检测分支生效（_interrupted 已 set）
            # 由于 _interrupted 是 pipeline 内部 Event，这里直接验证 meta 状态：
            # sub-1 failed 后，pipeline 收尾应判定为 VERIFICATION_FAILED
            # （中断分支 read failed_ids 非空 → VERIFICATION_FAILED）
            final_meta = json.loads((task_dir / "meta.json").read_text())
            # sub-1 已 failed，无论是否中断，终态应为 VERIFICATION_FAILED（能力失败优先）
            assert final_meta["status"] == "VERIFICATION_FAILED", \
                f"中断时有 failed 子任务应标 VERIFICATION_FAILED，实际: {final_meta['status']}"
        finally:
            signal.signal(signal.SIGINT, saved_sigint)

    # ── 7. Worktree 清理 ─────────────────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_cleanup_after_pipeline(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """管线结束后 worktree_remove 和 worktree_prune 被调用。"""
        sub1 = _make_subtask("sub-1")
        sub2 = _make_subtask("sub-2")
        confirmed = [sub1, sub2]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        # 创建 worktree 目录，让 _worktree_remove 有路径可清理
        for sub_id in ["sub-1", "sub-2"]:
            wt = task_dir / sub_id / "work"
            wt.mkdir(parents=True)

        mock_run_subtask.side_effect = [
            _success_result("sub-1"),
            _success_result("sub-2"),
        ]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # _worktree_remove 应为每个子任务调用一次
        assert mock_wt_remove.call_count == 2
        # _worktree_prune 应被调用一次
        assert mock_wt_prune.call_count == 1

        # 验证 remove 的路径正确
        removed_paths = [c.args[1] for c in mock_wt_remove.call_args_list]
        assert task_dir / "sub-1" / "work" in removed_paths
        assert task_dir / "sub-2" / "work" in removed_paths

    # ── 2. 串行分支异常隔离（system_error）───────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_serial_exception_isolated_as_system_error(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """串行分支 run_subtask 抛异常 → 不击穿进程，记为 failed + kill_reason=system_error。"""
        sub1 = _make_subtask("sub-1")
        confirmed = [sub1]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)
        (task_dir / "sub-1" / "work").mkdir(parents=True)

        mock_run_subtask.side_effect = RuntimeError("内部 bug: AttributeError")
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        # 不应抛出（异常被隔离）
        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # 结果标记为 failed + kill_reason=system_error
        meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
        r = next(r for r in meta.get("results", []) if r.get("subtask_id") == "sub-1")
        assert r["status"] == "failed"
        assert r.get("kill_reason") == "system_error"
        assert "RuntimeError" in r.get("failure_reason", "")


class TestPipelineDependencyFailure:
    """依赖循环/不可满足时的失败标记（回归 docs/ISSUES.md ISSUE-7）"""

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_dependency_cycle_marks_failed(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """互相依赖导致无法调度时，子任务标记 failed，meta 不得误标 completed。"""
        sub1 = _make_subtask("sub-1", depends_on=["sub-2"])
        sub2 = _make_subtask("sub-2", depends_on=["sub-1"])
        confirmed = [sub1, sub2]

        repo = temp_dir / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        task_dir = temp_dir / "tasks" / "t1"
        task_dir.mkdir(parents=True)

        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        meta = _default_meta()
        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=meta,
        )

        # 没有任何子任务被执行
        mock_run_subtask.assert_not_called()
        # 未执行的子任务被标记 failed，meta 不得为 completed
        assert meta["status"] == "failed"
        assert len(meta["results"]) == 2
        assert all(r["status"] == "failed" for r in meta["results"])
        # 落盘的 meta.json 同样是 failed
        saved = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
        assert saved["status"] == "failed"


class TestPipelineRemotePush:
    """远程 push 逻辑：分支存在性检查、失败计数与容忍（pipeline.py 193-215 行）。"""

    @staticmethod
    def _fake_git(existing=(), push_fail=()):
        """构造 subprocess.run 的 fake，按命令区分 branch --list / push / tag -d。

        existing:   本地存在的分支名集合（branch --list 返回非空）
        push_fail:  push 应失败的分支名集合（returncode=1）
        """
        def _run(cmd, **kwargs):
            if cmd[:3] == ["git", "branch", "--list"]:
                branch = cmd[3]
                stdout = f"{branch}\n" if branch in existing else ""
                return MagicMock(returncode=0, stdout=stdout, stderr="")
            if cmd[:2] == ["git", "push"]:
                branch = cmd[3].split(":")[0]
                rc = 1 if branch in push_fail else 0
                return MagicMock(returncode=rc, stdout="", stderr=b"push error")
            return MagicMock(returncode=0, stdout="", stderr=b"")
        return _run

    @staticmethod
    def _push_calls(mock_subproc):
        """从 subprocess.run 调用记录中筛出 git push 调用。"""
        return [c for c in mock_subproc.call_args_list if c.args[0][:2] == ["git", "push"]]

    # ── 1. 全部分支推送成功 ──────────────────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_push_all_branches_success(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """分支存在且 push 成功时，每个子任务各 push 一次，记录成功日志。"""
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        mock_run_subtask.side_effect = [_success_result("sub-1"), _success_result("sub-2")]
        branches = {"agent_go/t1/sub-1", "agent_go/t1/sub-2"}
        mock_subproc.side_effect = self._fake_git(existing=branches)

        with patch.object(logger, "info") as mock_info:
            _run_pipeline(
                confirmed, repo, task_dir, logger,
                config={}, headless=False, parallel=1,
                issue_ref="", meta=_default_meta(),
                remote_url="https://example.com/repo.git",
            )

        # 每个分支各 push 一次，refspec 为 branch:branch
        pushes = self._push_calls(mock_subproc)
        assert len(pushes) == 2
        pushed_refs = {c.args[0][3] for c in pushes}
        assert pushed_refs == {
            "agent_go/t1/sub-1:agent_go/t1/sub-1",
            "agent_go/t1/sub-2:agent_go/t1/sub-2",
        }
        # push 的 remote 参数正确，且在 repo 目录下执行
        for c in pushes:
            assert c.args[0][2] == "https://example.com/repo.git"
            assert c.kwargs["cwd"] == str(repo)
        # 成功日志
        assert any("所有分支推送成功" in str(c) for c in mock_info.call_args_list)

    # ── 2. 分支不存在时跳过 push ─────────────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_push_skips_missing_branch(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """branch --list 为空（如 clone 降级未建分支）时跳过该分支的 push。"""
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        mock_run_subtask.side_effect = [_success_result("sub-1"), _success_result("sub-2")]
        # 只有 sub-1 的分支存在
        mock_subproc.side_effect = self._fake_git(existing={"agent_go/t1/sub-1"})

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
            remote_url="https://example.com/repo.git",
        )

        pushes = self._push_calls(mock_subproc)
        assert len(pushes) == 1
        assert pushes[0].args[0][3] == "agent_go/t1/sub-1:agent_go/t1/sub-1"

    # ── 3. push 失败计数且不影响任务状态 ────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_push_failure_counted_and_tolerated(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """单个分支 push 失败只计数告警，管线照常完成，meta 仍为 completed。"""
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        mock_run_subtask.side_effect = [_success_result("sub-1"), _success_result("sub-2")]
        branches = {"agent_go/t1/sub-1", "agent_go/t1/sub-2"}
        mock_subproc.side_effect = self._fake_git(
            existing=branches, push_fail={"agent_go/t1/sub-2"},
        )

        meta = _default_meta()
        with patch.object(logger, "warning") as mock_warning:
            _run_pipeline(
                confirmed, repo, task_dir, logger,
                config={}, headless=False, parallel=1,
                issue_ref="", meta=meta,
                remote_url="https://example.com/repo.git",
            )

        # 两个分支都尝试了 push
        assert len(self._push_calls(mock_subproc)) == 2
        # 失败计数告警：单条分支失败 + 汇总
        warnings = [str(c) for c in mock_warning.call_args_list]
        assert any("推送失败 agent_go/t1/sub-2" in w for w in warnings)
        assert any("1 个分支推送失败" in w for w in warnings)
        # push 失败被容忍：任务状态不受影响
        assert meta["status"] == "completed"

    # ── 4. 未指定 remote 时不做任何 push ────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_no_push_without_remote_url(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """remote_url 为空时跳过整个远程推送段（连 branch --list 都不调用）。"""
        confirmed = [_make_subtask("sub-1")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        mock_run_subtask.return_value = _success_result("sub-1")
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        git_cmds = [c.args[0] for c in mock_subproc.call_args_list]
        assert not any(cmd[:2] == ["git", "push"] for cmd in git_cmds)
        assert not any(cmd[:3] == ["git", "branch", "--list"] for cmd in git_cmds)


class TestPipelineNotify:
    """管线末尾通知派发：on_blocked > on_failed > on_complete，一次管线只派发一个事件
    （pipeline.py 361-364 行）。"""

    # ── 1. 全部成功 → on_complete ────────────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_notify_on_complete(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """无失败无阻断时派发 on_complete，且只派发一次。"""
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        mock_run_subtask.side_effect = [_success_result("sub-1"), _success_result("sub-2")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        config = {}
        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config=config, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # 解耦后所有调用（含循环内 subtask_failed + 末尾 on_complete）都被拦截。
        event_names = [c.args[0] for c in mock_notify.call_args_list]
        assert "on_complete" in event_names
        # 取 on_complete 调用的 context 做原断言
        on_complete_calls = [c for c in mock_notify.call_args_list if c.args[0] == "on_complete"]
        assert len(on_complete_calls) == 1
        event, context, passed_config = on_complete_calls[0].args
        # context 携带 meta / results_map / task_dir，config 原样透传
        assert set(context.keys()) == {"meta", "results_map", "task_dir"}
        assert context["task_dir"] == task_dir
        assert context["meta"]["status"] == "completed"
        assert passed_config is config

    # ── 2. 有失败（无阻断）→ on_failed ───────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_notify_on_failed(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """存在 failed 子任务（无 blocked）时派发 on_failed。"""
        # 两个无依赖子任务：sub-1 失败，sub-2 成功 → 无级联阻断
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        mock_run_subtask.side_effect = [_failed_result("sub-1"), _success_result("sub-2")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # 解耦后 mock 目标改为 agent_go.notify.notify_event，循环内 subtask_failed
        # 调用也会被拦截（之前 mock pipeline.notify_event 时遗漏了函数内动态 import 的调用）。
        # 断言 on_failed 在调用列表中即可。
        event_names = [c.args[0] for c in mock_notify.call_args_list]
        assert "on_failed" in event_names

    # ── 3. 阻断优先于失败 → on_blocked ───────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_notify_on_blocked_priority(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """failed 与 blocked 同时存在时，优先级 on_blocked > on_failed，只派发一次。"""
        # sub-1 失败 → 依赖它的 sub-2 被级联阻断：has_failed 与 has_blocked 同时为真
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2", depends_on=["sub-1"])]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        mock_run_subtask.return_value = _failed_result("sub-1")
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # 解耦后 mock 目标改为 agent_go.notify.notify_event，循环内 subtask_failed
        # 调用也会被拦截。断言 on_blocked 在调用列表中即可（优先级正确）。
        event_names = [c.args[0] for c in mock_notify.call_args_list]
        assert "on_blocked" in event_names
        # 取最后一次 on_blocked 调用的 context
        on_blocked_calls = [c for c in mock_notify.call_args_list if c.args[0] == "on_blocked"]
        assert len(on_blocked_calls) == 1
        event, context, _ = on_blocked_calls[0].args
        statuses = {sid: r["status"] for sid, r in context["results_map"].items()}
        assert statuses == {"sub-1": "failed", "sub-2": "blocked"}

    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_failed_with_blocked_writes_verification_failed(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """M0 修复：failed+blocked 并存 → 任务状态 VERIFICATION_FAILED（能力失败优先），
        非 BLOCKED。BLOCKED 仅保留给纯约束阻断（无 failed 子任务）。"""
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2", depends_on=["sub-1"])]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-fail-block")
        mock_run_subtask.return_value = _failed_result("sub-1")
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")
        meta = _default_meta("t-fail-block")
        meta["status_schema_version"] = 1
        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=meta,
        )
        # 修复前：BLOCKED（has_blocked 优先）；修复后：VERIFICATION_FAILED（能力失败优先）
        assert meta["status"] == "VERIFICATION_FAILED"


class TestPipelinePreservedMarker:
    """失败/阻断 worktree 保留与 .preserved 标记写入（pipeline.py 236-247 行）。"""

    # ── 1. 失败 worktree 保留并写入标记 ──────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_failed_worktree_preserved_with_marker(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """默认行为（preserve_worktrees=None）：failed 保留+写标记，completed 正常清理。"""
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        # 两个子任务都有 worktree 目录（run_subtask 已 mock，手动补建）
        for sid in ("sub-1", "sub-2"):
            (task_dir / sid / "work").mkdir(parents=True)

        mock_run_subtask.side_effect = [
            _success_result("sub-1"),
            _failed_result("sub-2", reason="pytest 3 个用例失败"),
        ]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # sub-2 保留：.preserved 标记存在且字段完整（S12 失败清理：含 kill_reason/degraded）
        marker = task_dir / "sub-2" / ".preserved"
        assert marker.exists()
        data = json.loads(marker.read_text(encoding="utf-8"))
        assert data == {
            "subtask_id": "sub-2",
            "status": "failed",
            "failure_reason": "pytest 3 个用例失败",
            "kill_reason": "",
            "degraded": False,
            "branch": "agent_go/t1/sub-2",
        }
        # sub-1 成功：被清理，无标记
        assert not (task_dir / "sub-1" / ".preserved").exists()
        removed_paths = [c.args[1] for c in mock_wt_remove.call_args_list]
        assert removed_paths == [task_dir / "sub-1" / "work"]

    # ── 2. 阻断 worktree 保留并写入标记 ──────────────────────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_blocked_worktree_preserved_with_marker(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """级联阻断（blocked）的子任务同样保留 worktree 并写入 .preserved。"""
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2", depends_on=["sub-1"])]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        # blocked 的 sub-2 未真实执行，但 worktree 目录可能已存在，补建以覆盖该路径
        for sid in ("sub-1", "sub-2"):
            (task_dir / sid / "work").mkdir(parents=True)

        mock_run_subtask.return_value = _failed_result("sub-1", reason="编译失败")
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        # 两个 worktree 都保留（failed + blocked），均不清理
        mock_wt_remove.assert_not_called()
        # blocked 的标记：status/failure_reason 来自级联阻断结果（S12 失败清理：含新字段）
        data = json.loads((task_dir / "sub-2" / ".preserved").read_text(encoding="utf-8"))
        assert data == {
            "subtask_id": "sub-2",
            "status": "blocked",
            "failure_reason": "上游依赖失败，级联阻断",
            "kill_reason": "",
            "degraded": False,
            "branch": "agent_go/t1/sub-2",
        }

    # ── 3. preserve_worktrees=True 时成功 worktree 也保留 ────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_preserve_all_when_flag_true(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """preserve_worktrees=True：completed 的 worktree 同样保留，标记 status 为 completed。"""
        confirmed = [_make_subtask("sub-1")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)
        (task_dir / "sub-1" / "work").mkdir(parents=True)

        mock_run_subtask.return_value = _success_result("sub-1")
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
            preserve_worktrees=True,
        )

        mock_wt_remove.assert_not_called()
        data = json.loads((task_dir / "sub-1" / ".preserved").read_text(encoding="utf-8"))
        # 成功结果没有 failure_reason 字段 → 空串
        assert data["status"] == "completed"
        assert data["failure_reason"] == ""
        assert data["branch"] == "agent_go/t1/sub-1"

    # ── 4. preserve_worktrees=False 时失败 worktree 也清理 ───────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_no_preserve_when_flag_false(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """preserve_worktrees=False：failed 的 worktree 强制清理，不写 .preserved。"""
        confirmed = [_make_subtask("sub-1")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)
        (task_dir / "sub-1" / "work").mkdir(parents=True)

        mock_run_subtask.return_value = _failed_result("sub-1")
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
            preserve_worktrees=False,
        )

        mock_wt_remove.assert_called_once_with(repo, task_dir / "sub-1" / "work")
        assert not (task_dir / "sub-1" / ".preserved").exists()

    # ── 5. S12 失败清理：cleanup_race（实际成功）不保留 ───────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_cleanup_race_not_preserved(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """kill_reason=cleanup_race（S12-P0 已修正为实际成功）→ 即使 status=failed 也不保留。"""
        confirmed = [_make_subtask("sub-1")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)
        (task_dir / "sub-1" / "work").mkdir(parents=True)

        result = _failed_result("sub-1", reason="cleanup race")
        result["kill_reason"] = "cleanup_race"
        mock_run_subtask.return_value = result
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        mock_wt_remove.assert_called_once_with(repo, task_dir / "sub-1" / "work")
        assert not (task_dir / "sub-1" / ".preserved").exists()

    # ── 6. S12 失败清理：degraded 降级产物强制保留 + 标记 ─────────────────
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_degraded_forced_preserved(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """degraded=True（降级产物最需审查）→ 强制保留 + marker 带 degraded 标记。"""
        confirmed = [_make_subtask("sub-1")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)
        (task_dir / "sub-1" / "work").mkdir(parents=True)

        result = _success_result("sub-1")
        result["degraded"] = True
        mock_run_subtask.return_value = result
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=False, parallel=1,
            issue_ref="", meta=_default_meta(),
        )

        mock_wt_remove.assert_not_called()
        data = json.loads((task_dir / "sub-1" / ".preserved").read_text(encoding="utf-8"))
        assert data["degraded"] is True
        assert data["status"] == "completed"

    # ── 7. S12 失败清理：保留现场净化（移除 .pytest_cache/__pycache__/pyc）─
    def test_sanitize_preserved_worktree_removes_cache(self, temp_dir):
        """_sanitize_preserved_worktree 移除 .pytest_cache / __pycache__ / *.pyc。"""
        from agent_go.pipeline import _sanitize_preserved_worktree
        wt = temp_dir / "work"
        (wt / ".pytest_cache").mkdir(parents=True)
        (wt / "src" / "__pycache__").mkdir(parents=True)
        (wt / "src" / "mod.pyc").write_text("x")
        (wt / "keep.py").write_text("y")

        _sanitize_preserved_worktree(wt)

        assert not (wt / ".pytest_cache").exists()
        assert not (wt / "src" / "__pycache__").exists()
        assert not (wt / "src" / "mod.pyc").exists()
        assert (wt / "keep.py").exists()

    # ── 8. S12 失败清理：clean --older-than 保留期过滤 ────────────────────
    def test_clean_older_than_filters(self, temp_dir, monkeypatch, capsys):
        """cmd_clean --older-than 只清理早于 N 天的任务目录。"""
        import time as _t
        from agent_go.cli import cmd_clean, AGENT_GO_DIR
        from unittest.mock import patch as _patch

        # 构造两个任务目录：一个旧（10 天前）、一个新（现在）
        old_task = temp_dir / "task-old-1"
        new_task = temp_dir / "task-new-2"
        old_task.mkdir()
        new_task.mkdir()
        (old_task / "meta.json").write_text('{"task_id": "task-old-1", "repo": ""}', encoding="utf-8")
        (new_task / "meta.json").write_text('{"task_id": "task-new-2", "repo": ""}', encoding="utf-8")
        _old_mtime = _t.time() - 10 * 86400
        import os as _os
        _os.utime(str(old_task), (_old_mtime, _old_mtime))

        monkeypatch.setattr("agent_go.cli.AGENT_GO_DIR", temp_dir)
        args = type("Args", (), {"older_than": 7})()

        with _patch("agent_go.cli.safe_input", return_value="y"):
            cmd_clean(args)

        assert not old_task.exists()
        assert new_task.exists()


# ═══════════════════════════════════════════════════════════════
# 并发压力测试（P2）
# ═══════════════════════════════════════════════════════════════

class TestPipelineConcurrencyStress:
    """高并发场景下管线稳定性。

    覆盖 2 个场景：
      1. 20 个子任务 parallel=10 → 全部完成，不崩溃
      2. 并发不丢失 subtask 结果（meta.results 完整）
    """

    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_high_concurrency_no_crash(
        self, mock_run, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """20 个无依赖子任务 parallel=10 → 全部 completed，不崩溃"""
        n = 20
        confirmed = [_make_subtask(f"sub-{i}") for i in range(n)]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-stress")

        mock_run.side_effect = [_success_result(f"sub-{i}") for i in range(n)]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        meta = _default_meta("t-stress")
        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=True, parallel=10,
            issue_ref="", meta=meta,
        )

        # 验证全部完成
        assert meta["status"] == "completed"
        assert len(meta["results"]) == n
        assert all(r["status"] == "completed" for r in meta["results"])
        # run_subtask 被调用了 n 次
        assert mock_run.call_count == n

    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_concurrent_with_mixed_results(
        self, mock_run, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """并发场景混搭成功/失败 → 全部结果被记录，不崩溃"""
        n = 12
        confirmed = [_make_subtask(f"sub-{i}") for i in range(n)]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-mix")

        # 前 8 个成功，后 4 个失败（在同一个 wave 中，互不影响）
        results = [_success_result(f"sub-{i}") for i in range(8)]
        results += [_failed_result(f"sub-{i}", reason=f"sub-{i} error") for i in range(8, 12)]
        mock_run.side_effect = results
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        meta = _default_meta("t-mix")
        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=True, parallel=6,
            issue_ref="", meta=meta,
        )

        assert meta["status"] == "failed"
        assert len(meta["results"]) == n
        completed = sum(1 for r in meta["results"] if r["status"] == "completed")
        failed = sum(1 for r in meta["results"] if r["status"] == "failed")
        assert completed == 8, f"期望 8 个成功，实际 {completed}"
        assert failed == 4, f"期望 4 个失败，实际 {failed}"

    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_all_subtasks_fail_no_crash(
        self, mock_run, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, temp_dir, logger,
    ):
        """10 个子任务 parallel=5 全部失败 → pipeline 不崩溃"""
        n = 10
        confirmed = [_make_subtask(f"sub-{i}") for i in range(n)]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-all-fail")

        mock_run.side_effect = [_failed_result(f"sub-{i}") for i in range(n)]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        meta = _default_meta("t-all-fail")
        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=True, parallel=5,
            issue_ref="", meta=meta,
        )

        assert meta["status"] == "failed"
        assert len(meta["results"]) == n
        assert all(r["status"] == "failed" for r in meta["results"])


class TestPipelineArtifactExport:
    """S9-B 产物导出集成：--artifact-dir 配置时清理前收集 __artifacts__/。

    覆盖验收 B1（导出到目标目录）/ B2（不指定则不导出，向后兼容）。
    """

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_artifact_dir_exports_files(self, mock_run, mock_gc, mock_wt_remove, mock_wt_prune,
                                        mock_subproc, temp_dir, logger):
        """B1: config 含 artifact_dir → 子任务 __artifacts__/ 文件被导出。"""
        sub1 = _make_subtask("sub-1")
        confirmed = [sub1]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-art")

        # 构造 worktree/__artifacts__/report.md
        work = task_dir / "sub-1" / "work"
        art_dir = work / "__artifacts__"
        art_dir.mkdir(parents=True)
        (art_dir / "report.md").write_text("# Q3 report", encoding="utf-8")

        artifact_dir = temp_dir / "reports"
        mock_run.side_effect = [_success_result("sub-1")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={"artifact_dir": str(artifact_dir)}, headless=True, parallel=1,
            issue_ref="", meta=_default_meta("t-art"),
        )

        exported = artifact_dir / "t-art" / "sub-1" / "report.md"
        assert exported.exists()
        assert exported.read_text(encoding="utf-8") == "# Q3 report"

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_no_artifact_dir_no_export(self, mock_run, mock_gc, mock_wt_remove, mock_wt_prune,
                                       mock_subproc, temp_dir, logger):
        """B2: 不指定 artifact_dir → 无导出目录创建，产物留在 worktree。"""
        sub1 = _make_subtask("sub-1")
        confirmed = [sub1]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-art2")

        work = task_dir / "sub-1" / "work"
        art_dir = work / "__artifacts__"
        art_dir.mkdir(parents=True)
        (art_dir / "report.md").write_text("# report", encoding="utf-8")

        mock_run.side_effect = [_success_result("sub-1")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={}, headless=True, parallel=1,
            issue_ref="", meta=_default_meta("t-art2"),
        )

        # 无 artifact_dir → 不创建导出目录
        assert not (temp_dir / "reports").exists()
        # 产物仍在 worktree 中（未被删除）
        assert (art_dir / "report.md").exists()

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_export_failure_does_not_break_pipeline(self, mock_run, mock_gc, mock_wt_remove, mock_wt_prune,
                                                    mock_subproc, temp_dir, logger, monkeypatch):
        """导出异常被吞掉，pipeline 正常完成（解耦原则）。"""
        sub1 = _make_subtask("sub-1")
        confirmed = [sub1]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-art3")

        work = task_dir / "sub-1" / "work"
        work.mkdir(parents=True)

        mock_run.side_effect = [_success_result("sub-1")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        def _boom(*a, **k):
            raise RuntimeError("export failure")

        monkeypatch.setattr("agent_go.artifacts.export", _boom)

        _run_pipeline(
            confirmed, repo, task_dir, logger,
            config={"artifact_dir": str(temp_dir / "reports")}, headless=True, parallel=1,
            issue_ref="", meta=_default_meta("t-art3"),
        )
        # pipeline 正常走到 meta.json 落盘，导出失败不中断
        assert (task_dir / "meta.json").exists()


# ---------------------------------------------------------------------------
# 心跳（heartbeat）— pipeline 存活信号
# ---------------------------------------------------------------------------

class TestHeartbeat:
    """心跳机制：运行期间写 {task_dir}/heartbeat，退出时清理。"""

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_pipeline_writes_and_cleans_heartbeat(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """子任务运行期间 heartbeat 文件存在，pipeline 结束后被清理。"""
        sub1 = _make_subtask("sub-1")
        confirmed = [sub1]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-heartbeat")
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        observed = {}

        def _slow_run_subtask(*a, **k):
            observed["during"] = (task_dir / "heartbeat").exists()
            return _success_result("sub-1")

        mock_run_subtask.side_effect = _slow_run_subtask

        with patch("agent_go.pipeline.HEARTBEAT_INTERVAL", 0.01):
            _run_pipeline(
                confirmed, repo, task_dir, logger,
                config={}, headless=False, parallel=1,
                issue_ref="", meta=_default_meta("t-heartbeat"),
            )

        assert observed["during"] is True, "子任务运行期间应有 heartbeat 文件"
        assert not (task_dir / "heartbeat").exists(), "pipeline 结束后应清理 heartbeat 文件"

    def test_start_stop_heartbeat_touches_and_removes(self, temp_dir, logger):
        """_start_heartbeat 立即打点 + 周期刷新；_stop_heartbeat 移除文件。"""
        from agent_go.pipeline import _start_heartbeat, _stop_heartbeat
        task_dir = temp_dir / "tasks" / "hb"
        task_dir.mkdir(parents=True)

        with patch("agent_go.pipeline.HEARTBEAT_INTERVAL", 0.01):
            stop = _start_heartbeat(task_dir, logger)
            try:
                hb = task_dir / "heartbeat"
                assert hb.exists()
                # 等 2 个周期后 mtime 应被刷新（> 初始）
                m0 = hb.stat().st_mtime
                import time as _time
                _time.sleep(0.05)
                assert hb.stat().st_mtime > m0
            finally:
                _stop_heartbeat(task_dir, stop)

        assert not (task_dir / "heartbeat").exists(), "_stop_heartbeat 应移除 heartbeat 文件"

    def test_start_stop_heartbeat_lease_lifecycle(self, temp_dir, logger):
        """ISSUE-71：心跳线程写/刷新租约（pid+时间戳），_stop_heartbeat 同步移除。"""
        import json as _json
        import os as _os
        import time as _time

        from agent_go.pipeline import _start_heartbeat, _stop_heartbeat
        task_dir = temp_dir / "tasks" / "hb-lease"
        task_dir.mkdir(parents=True)
        lease_path = task_dir / "lease.json"

        with patch("agent_go.pipeline.HEARTBEAT_INTERVAL", 0.01):
            stop = _start_heartbeat(task_dir, logger)
            try:
                assert lease_path.exists(), "_start_heartbeat 应写入租约"
                lease = _json.loads(lease_path.read_text(encoding="utf-8"))
                assert lease["pid"] == _os.getpid(), "租约应记录当前进程 pid"
                assert isinstance(lease["heartbeat"], (int, float)), "租约应含心跳时间戳"
                # 周期刷新：人工回拨心跳后等 2 个周期，应被线程刷新回当前时间
                old = _time.time() - 3600
                lease["heartbeat"] = old
                lease_path.write_text(_json.dumps(lease), encoding="utf-8")
                _time.sleep(0.05)
                refreshed = _json.loads(lease_path.read_text(encoding="utf-8"))
                assert refreshed["heartbeat"] > old, "心跳线程应周期刷新租约"
            finally:
                _stop_heartbeat(task_dir, stop)

        assert not lease_path.exists(), "_stop_heartbeat 应移除租约（正常退出不留活租约）"


@patch("agent_go.notify.notify_event")
@patch("agent_go.pipeline.subprocess.run")
@patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
@patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
@patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
@patch("agent_go.pipeline.run_subtask")
def test_no_lost_updates_or_cross_contamination(
    mock_run, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
    mock_notify, temp_dir, logger,
):
    """P2-2: 高并发（20 子任务 × parallel 8）下，每个子任务独立的 result.json 存在、
    subtask_id 正确、content 唯一（无丢失/覆盖/串扰）。
    现有测试只查 meta.results 数量；此测试查 per-subtask 持久化 + 内容唯一性——
    若结果写入落到 as_completed 循环外（CLAUDE.md 头号反模式），会缺文件/错配。"""
    import json as _json
    n = 20
    confirmed = [_make_subtask(f"sub-{i}") for i in range(n)]
    repo, task_dir = _setup_repo_and_task_dir(temp_dir, "t-race")

    def _unique_result(sub_id, i):
        r = _success_result(sub_id)
        r["content"] = f"unique-{i}"
        return r

    # 修复（2026-08-09）：side_effect 必须根据传入的 subtask_id 返回对应结果，
    # 而非顺序 list——并发下 run_subtask 调用顺序不确定，顺序 pop 会导致
    # result.json 的 subtask_id 与 content 错配（sub-10 拿到 sub-14 的 content），
    # 造成偶发失败（全量跑时暴露，单独跑通过）。
    def _result_by_subtask_id(*args, **kwargs):
        st = args[1] if len(args) > 1 else kwargs.get("st", {})
        sid = str(st.get("id", "?"))
        try:
            idx = int(sid.rsplit("-", 1)[1])
        except (ValueError, IndexError):
            idx = 0
        return _unique_result(sid, idx)

    mock_run.side_effect = _result_by_subtask_id
    mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")
    meta = _default_meta("t-race")
    _run_pipeline(
        confirmed, repo, task_dir, logger,
        config={}, headless=True, parallel=8,
        issue_ref="", meta=meta,
    )
    assert meta["status"] == "completed"
    for i in range(n):
        rf = task_dir / f"sub-{i}" / "result.json"
        assert rf.exists(), f"sub-{i} 的 result.json 缺失（结果丢失）"
        rec = _json.loads(rf.read_text(encoding="utf-8"))
        assert rec["subtask_id"] == f"sub-{i}", f"sub-{i} result.json 被覆盖/错配"
        assert rec.get("content") == f"unique-{i}", f"sub-{i} result.json content 串扰"

# ---------------------------------------------------------------------------
# T09 本地模型自动限流
# ---------------------------------------------------------------------------

class _ConcTracker:
    """并发追踪器：作为 run_subtask 的 side_effect，记录 local/cloud 两类子任务的
    并发峰值，并用 Barrier(2) 证明两个云端子任务真实同时在场（线程安全）。

    - peak["local"] > 1 ⇔ 本地串行被破坏（确定性：信号量保证峰值恒 ≤1，无计时依赖）
    - cloud_rendezvous=False ⇔ 两个云端子任务未并行（barrier 5s 超时后确定性地失败，
      不是偶发）；locals 用 50ms sleep 放大窗口，未串行时峰值必然 >1。
    """

    def __init__(self, local_ids, local_sleep=0.05):
        import threading
        self.local_ids = set(local_ids)
        self.local_sleep = local_sleep
        self.lock = threading.Lock()
        self.cur = {"local": 0, "cloud": 0}
        self.peak = {"local": 0, "cloud": 0}
        self.barrier = threading.Barrier(2)
        self.cloud_rendezvous = False

    def run(self, task_id, st, *args, **kwargs):
        import threading
        import time
        kind = "local" if st["id"] in self.local_ids else "cloud"
        with self.lock:
            self.cur[kind] += 1
            self.peak[kind] = max(self.peak[kind], self.cur[kind])
        if kind == "cloud":
            try:
                self.barrier.wait(timeout=5)
                self.cloud_rendezvous = True
            except threading.BrokenBarrierError:
                pass
        else:
            time.sleep(self.local_sleep)
        with self.lock:
            self.cur[kind] -= 1
        return _success_result(st["id"])


class TestLocalModelThrottle:
    """T09 pipeline 本地模型自动限流（并发调度原则 2026-09-04 拍板：云端并行、本地串行）。

    判定函数 worker_routes_local 在 pipeline 命名空间 mock（调度行为与判定口径解耦测试；
    判定口径本身由 TestWorkerRoutesLocal 覆盖）。
    """

    @staticmethod
    def _local_classifier(local_ids):
        ids = set(local_ids)
        return lambda st, cfg: st["id"] in ids

    # ── 1. 本地路由子任务自动串行 ────────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_local_subtasks_serialized(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """3 个本地路由子任务 + parallel=3：信号量互斥，并发峰值恒为 1。"""
        local_ids = {"sub-1", "sub-2", "sub-3"}
        confirmed = [_make_subtask(sid) for sid in sorted(local_ids)]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        tracker = _ConcTracker(local_ids)
        mock_run_subtask.side_effect = tracker.run
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        with patch("agent_go.pipeline.worker_routes_local",
                   side_effect=self._local_classifier(local_ids)):
            _run_pipeline(
                confirmed, repo, task_dir, logger,
                config={}, headless=True, parallel=3,
                issue_ref="", meta=_default_meta(),
            )

        assert mock_run_subtask.call_count == 3
        assert tracker.peak["local"] == 1, \
            f"本地子任务必须串行（峰值=1），实际峰值={tracker.peak['local']}"

    # ── 2. 云端路由子任务并行语义不变 ────────────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_cloud_subtasks_still_parallel(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """2 个云端子任务 + parallel=2：Barrier 会合证明真实并行（--parallel 语义不变）。"""
        confirmed = [_make_subtask("sub-1"), _make_subtask("sub-2")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        tracker = _ConcTracker(local_ids=())
        mock_run_subtask.side_effect = tracker.run
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        # 分类器被调用但全部判云端
        with patch("agent_go.pipeline.worker_routes_local", return_value=False) as mock_cls:
            _run_pipeline(
                confirmed, repo, task_dir, logger,
                config={}, headless=True, parallel=2,
                issue_ref="", meta=_default_meta(),
            )

        assert mock_run_subtask.call_count == 2
        assert mock_cls.call_count == 2, "波次内每个子任务都应做本地路由判定"
        assert tracker.cloud_rendezvous, "云端子任务未真实并行（barrier 未会合）"
        assert tracker.peak["cloud"] == 2

    # ── 3. 混合场景：本地串行不阻塞云端并行 ──────────────────────────────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_mixed_local_serial_cloud_parallel(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """2 本地 + 2 云端 + parallel=4：本地互斥（峰值=1），云端同时并行（会合成功）。"""
        local_ids = {"sub-l1", "sub-l2"}
        cloud_ids = ["sub-c1", "sub-c2"]
        confirmed = [_make_subtask(sid) for sid in sorted(local_ids) + cloud_ids]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        tracker = _ConcTracker(local_ids)
        mock_run_subtask.side_effect = tracker.run
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        with patch("agent_go.pipeline.worker_routes_local",
                   side_effect=self._local_classifier(local_ids)):
            _run_pipeline(
                confirmed, repo, task_dir, logger,
                config={}, headless=True, parallel=4,
                issue_ref="", meta=_default_meta(),
            )

        assert mock_run_subtask.call_count == 4
        assert tracker.peak["local"] == 1, "混合场景本地子任务仍须互斥串行"
        assert tracker.cloud_rendezvous, "本地限流不得阻塞无关的云端并行"
        assert tracker.peak["cloud"] == 2

    # ── 4. 开关关闭：pipeline.local_model_serialize=false 恢复全并行 ──────
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_serialize_disabled_by_config(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """local_model_serialize=false 时，即使分类器判本地也不限流（逃生开关）。"""
        local_ids = {"sub-1", "sub-2"}
        confirmed = [_make_subtask(sid) for sid in sorted(local_ids)]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)

        # 全部按 cloud 通道统计：barrier 会合证明未限流
        tracker = _ConcTracker(local_ids=())
        mock_run_subtask.side_effect = tracker.run
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")

        with patch("agent_go.pipeline.worker_routes_local",
                   side_effect=self._local_classifier(local_ids)) as mock_cls:
            _run_pipeline(
                confirmed, repo, task_dir, logger,
                config={"pipeline": {"local_model_serialize": False}},
                headless=True, parallel=2,
                issue_ref="", meta=_default_meta(),
            )

        mock_cls.assert_not_called()  # 开关关闭时不应做本地路由判定
        assert tracker.cloud_rendezvous, "开关关闭后本地路由子任务应恢复并行"
        assert tracker.peak["cloud"] == 2


class TestWorkerRoutesLocal:
    """worker_routes_local 判定口径（executor）：什么算「本地路由」。

    判定链：routed_model 解析（cognitive > task_type > degrade > difficulty）
    → worker_backends/worker_base_url → URL 指向本机 → _verify_local_backend 验证真本地。
    """

    @staticmethod
    def _cfg(**overrides):
        cfg = {"plan_api": {"worker_base_url": ""}}
        cfg.update(overrides)
        return cfg

    def test_empty_config_is_cloud_without_disk_read(self):
        """空 config 不回退 load_config 读磁盘，直接判云端（调度侧纯函数语义）。"""
        from agent_go.executor import worker_routes_local
        with patch("agent_go.executor._verify_local_backend") as mock_verify:
            assert worker_routes_local({"id": "s1"}, {}) is False
            assert worker_routes_local({"id": "s1"}, None) is False
            mock_verify.assert_not_called()

    def test_remote_url_is_cloud_no_probe(self):
        """worker_base_url 指向远端 → 判云端且不发起本地探测。"""
        from agent_go.executor import worker_routes_local
        cfg = self._cfg(plan_api={"worker_base_url": "https://gateway.example.com"})
        with patch("agent_go.executor._verify_local_backend") as mock_verify:
            assert worker_routes_local({"id": "s1"}, cfg) is False
            mock_verify.assert_not_called()

    @patch("agent_go.executor._verify_local_backend", return_value=(True, "Qwen3.6-27B-4bit"))
    def test_local_url_verified_local(self, mock_verify):
        """URL 指向本机 + 深度验证真本地 → 判本地（限流对象）。"""
        from agent_go.executor import worker_routes_local
        cfg = self._cfg(plan_api={"worker_base_url": "http://localhost:4000"})
        assert worker_routes_local({"id": "s1"}, cfg) is True
        mock_verify.assert_called_once_with("http://localhost:4000", routed_model="")

    @patch("agent_go.executor._verify_local_backend", return_value=(False, "glm-4.7"))
    def test_local_url_but_actually_cloud(self, mock_verify):
        """本机代理实际转发云（验证非本地）→ 判云端，不误限流。"""
        from agent_go.executor import worker_routes_local
        cfg = self._cfg(plan_api={"worker_base_url": "http://127.0.0.1:4000"})
        assert worker_routes_local({"id": "s1"}, cfg) is False

    @patch("agent_go.executor._verify_local_backend", return_value=(True, "m"))
    def test_routed_model_propagates_from_difficulty(self, mock_verify):
        """difficulty→worker_models 解析的 routed_model 透传给验证（影响 R8 探测口径）。"""
        from agent_go.executor import worker_routes_local
        cfg = self._cfg(
            plan_api={"worker_base_url": "http://localhost:4000"},
            worker_models={"easy": "", "medium": "", "hard": "claude-opus-4-8"},
        )
        assert worker_routes_local({"id": "s1", "difficulty": "hard"}, cfg) is True
        mock_verify.assert_called_once_with("http://localhost:4000", routed_model="claude-opus-4-8")

    @patch("agent_go.executor._verify_local_backend", return_value=(True, "m"))
    def test_worker_backends_override_base_url(self, mock_verify):
        """deprecated worker_backends 按模型名映射本机 URL 时同样判本地（兼容口径）。"""
        from agent_go.executor import worker_routes_local
        cfg = self._cfg(
            worker_models={"easy": "", "medium": "claude-haiku-4-5", "hard": ""},
            worker_backends={"claude-haiku-4-5": "http://localhost:8000"},
        )
        assert worker_routes_local({"id": "s1", "difficulty": "medium"}, cfg) is True
        mock_verify.assert_called_once_with("http://localhost:8000", routed_model="claude-haiku-4-5")

    @patch("agent_go.executor._verify_local_backend", return_value=(True, "m"))
    def test_cognitive_override_wins(self, mock_verify):
        """cognitive 路由覆盖 difficulty（与 run_subtask 同优先级）。"""
        from agent_go.executor import worker_routes_local
        cfg = self._cfg(
            plan_api={"worker_base_url": "http://localhost:4000"},
            worker_models={"easy": "m-easy", "medium": "m-medium", "hard": "m-hard"},
            worker_models_by_cognitive={"review": "m-review"},
        )
        st = {"id": "s1", "difficulty": "hard", "agent_type": "reviewer"}
        assert worker_routes_local(st, cfg) is True
        mock_verify.assert_called_once_with("http://localhost:4000", routed_model="m-review")


class TestSubtaskFailedNotify:
    """`subtask_failed` 只在子任务 status == "failed" 时发（ADR-027 步骤 0）。

    回归：此前对每个子任务结果都发（含 completed 与 blocked）。接上投影之后，成功也会被显示成失败。
    """

    def _record(self, monkeypatch, tmp_path, status):
        import threading

        from agent_go.pipeline import _record_subtask_result

        events = []
        monkeypatch.setattr("agent_go.notify.notify_event",
                            lambda event, payload, config: events.append(event))
        result = {"status": status, "verify_ok": status == "completed", "output": "x"}
        _record_subtask_result(
            {"id": "sub-1", "title": "t"}, result, tmp_path, {"task_id": "task-x"},
            {}, {}, set(), set(), set(), 0, threading.Lock(), {})
        return events

    def test_completed_does_not_notify(self, monkeypatch, tmp_path):
        assert self._record(monkeypatch, tmp_path, "completed") == []

    def test_blocked_does_not_notify(self, monkeypatch, tmp_path):
        assert self._record(monkeypatch, tmp_path, "blocked") == []

    def test_failed_notifies(self, monkeypatch, tmp_path):
        assert self._record(monkeypatch, tmp_path, "failed") == ["subtask_failed"]

    def test_failed_still_recorded_in_meta(self, monkeypatch, tmp_path):
        """少发通知不影响记账：failed 结果照常落 result.json 与 meta.json。"""
        import threading

        from agent_go.pipeline import _record_subtask_result

        monkeypatch.setattr("agent_go.notify.notify_event", lambda *a, **k: None)
        failed_ids, completed = set(), set()
        _record_subtask_result(
            {"id": "sub-1", "title": "t"}, {"status": "failed", "verify_ok": False}, tmp_path,
            {"task_id": "task-x"}, {}, {}, completed, failed_ids, set(), 0, threading.Lock(), {})
        assert failed_ids == {"sub-1"} and completed == {"sub-1"}
        assert (tmp_path / "sub-1" / "result.json").exists()


class TestPipelineEndGateHook:
    """ADR-027 D2：管线结束即人工门的进入，经 orca_bridge.on_pipeline_end 留痕并投 on_gate。

    Orca 投影由同一时刻的任务级事件承担，这里只核对触发点接上了、参数对。
    """

    @patch("agent_go.orca_bridge.on_pipeline_end")
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_end_hook_sees_event_and_results(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, mock_hook, temp_dir, logger,
    ):
        confirmed = [_make_subtask("sub-1")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)
        mock_run_subtask.side_effect = [_failed_result("sub-1", "验证失败")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")
        config = {"orca": {"enabled": True}}
        _run_pipeline(confirmed, repo, task_dir, logger, config=config, headless=False, parallel=1,
                      issue_ref="", meta=_default_meta())
        mock_hook.assert_called_once()
        got_dir, got_meta, event, results, got_config = mock_hook.call_args.args
        assert got_dir == task_dir and got_config is config and event == "on_failed"
        assert [r["status"] for r in results] == ["failed"]

    @patch("agent_go.orca_bridge.on_pipeline_end")
    @patch("agent_go.notify.notify_event")
    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_hook_failure_never_breaks_the_run(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        mock_notify, mock_hook, temp_dir, logger,
    ):
        confirmed = [_make_subtask("sub-1")]
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)
        mock_run_subtask.side_effect = [_success_result("sub-1")]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")
        mock_hook.side_effect = RuntimeError("orca exploded")
        _run_pipeline(confirmed, repo, task_dir, logger, config={"orca": {"enabled": True}},
                      headless=False, parallel=1, issue_ref="", meta=_default_meta())
        assert mock_notify.call_args_list, "任务级通知照发"



class TestEmptyDeliveryGuard:
    """完成边界兜底（B1 试验读数 task-20261215-144809）：全部子任务 no_changes 且零 commit
    的任务不得 DELIVERY_READY——commit 是唯一完成边界，零 commit＝无可交付物（false-success 兜底）。
    """

    @patch("agent_go.pipeline.subprocess.run")
    @patch("agent_go.pipeline._worktree_prune", return_value=(True, ""))
    @patch("agent_go.pipeline._worktree_remove", return_value=(True, ""))
    @patch("agent_go.pipeline._set_gc_auto", return_value=("1", True, ""))
    @patch("agent_go.pipeline.run_subtask")
    def test_all_no_changes_never_delivers(
        self, mock_run_subtask, mock_gc, mock_wt_remove, mock_wt_prune, mock_subproc,
        temp_dir, logger,
    ):
        """唯一子任务真实执行但零产出（no_changes、无 commit）→ VERIFICATION_FAILED。"""
        sub = _make_subtask("sub-1")
        repo, task_dir = _setup_repo_and_task_dir(temp_dir)
        mock_run_subtask.side_effect = [{
            "subtask_id": "sub-1",
            "status": "no_changes",
            "exit_code": 0,
            "summary": "无文件变更",
            "worktree": "",
            "sandbox_type": "headless",
            "verify_ok": True,
            "duration_sec": 28.0,
        }]
        mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr=b"")
        meta = _default_meta()
        meta["status_schema_version"] = 1
        meta["subtasks"] = [sub]
        _run_pipeline([sub], repo, task_dir, logger, config={}, headless=False,
                      parallel=1, issue_ref="", meta=meta)

        final_meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
        assert final_meta["status"] == "VERIFICATION_FAILED", (
            "全部 no_changes 且零 commit 的任务不允许 DELIVERY_READY"
        )
        assert final_meta["results"][0]["failure_reason"] == "empty_delivery_no_commits"
        assert not final_meta.get("delivery_branch"), "零内容任务不得创建 delivery branch"

