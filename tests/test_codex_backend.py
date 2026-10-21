"""CodexBackend 单元测试（阶段十五 U1 / AC-001 / AC-002）— 全 mock，零真实 CLI/网络。"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_go.backends.base import BackendContext, BaseBackend
from agent_go.backends.codex_backend import CodexBackend, _extract_final_text
from agent_go.backends.registry import BackendRegistry


@pytest.fixture
def null_logger():
    return logging.getLogger("null")


def _mock_popen(stdout="", stderr="", returncode=0):
    proc = MagicMock()
    proc.pid = 4321
    proc.returncode = returncode
    proc.communicate.return_value = (stdout, stderr)
    return proc


def _run(tmp_path: Path, null_logger, proc, which="/usr/bin/codex", **kw):
    """在 which/Popen 全 mock 下跑一次 run()，返回 (result, mock_popen, ctx)。"""
    defaults = dict(
        task_md="# 任务\n做点事", worktree=tmp_path, env={}, headless=True,
        sub_id="sub-1", task_id="task-1", logger=null_logger, config={},
    )
    defaults.update(kw)
    ctx = BackendContext(**defaults)
    with patch("agent_go.backends.codex_backend.shutil.which", return_value=which), \
         patch("agent_go.backends.codex_backend.subprocess.Popen", return_value=proc) as mock_popen:
        res = CodexBackend().run(ctx)
    return res, mock_popen, ctx


class TestCodexContract:
    """注册与契约（AC-001）：name / 继承 / available。"""

    def test_name_is_codex(self):
        assert CodexBackend.name == "codex"

    def test_registered_and_inherits_base(self):
        # 与 dsh 一致：模块内 @BackendRegistry.register 装饰器注册
        assert issubclass(CodexBackend, BaseBackend)
        assert BackendRegistry.get("codex") is CodexBackend
        assert "codex" in BackendRegistry.list()

    def test_no_fork_retry(self):
        assert CodexBackend.supports_fork_retry is False

    def test_available_false_when_cli_missing(self):
        with patch("agent_go.backends.codex_backend.shutil.which", return_value=None):
            assert CodexBackend.available() is False

    def test_available_true_when_cli_in_path(self):
        with patch("agent_go.backends.codex_backend.shutil.which", return_value="/usr/bin/codex"):
            assert CodexBackend.available() is True


class TestCodexRun:
    """run() 命令构造、输出捕获、超时与容错。"""

    def test_happy_path(self, tmp_path, null_logger):
        res, mock_popen, ctx = _run(tmp_path, null_logger,
                                    _mock_popen(stdout="全部完成", returncode=0),
                                    progress=False)
        assert res.returncode == 0
        assert res.sandbox_type == "codex"
        assert res.stdout == "全部完成"
        assert res.kill_reason is None
        # pid 生命周期：结束后从 active_pids 移除
        assert 4321 not in ctx.active_pids

    def test_command_and_popen_kwargs(self, tmp_path, null_logger):
        res, mock_popen, _ = _run(tmp_path, null_logger,
                                  _mock_popen(stdout="ok"),
                                  env={"FOO": "1"}, routed_model="gpt-6-astra",
                                  progress=False)
        cmd = mock_popen.call_args.args[0]
        assert cmd[0] == "/usr/bin/codex"
        assert cmd[1] == "exec"
        i = cmd.index("--model")
        assert cmd[i + 1] == "gpt-6-astra"
        assert cmd[-1].startswith("# 任务")          # 任务文本走 argv positional
        kwargs = mock_popen.call_args.kwargs
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["env"] == {"FOO": "1"}
        assert kwargs["stdin"] == subprocess.DEVNULL  # stdin 关闭防交互挂起
        assert res.returncode == 0

    def test_missing_cli_fail_fast_no_exception(self, tmp_path, null_logger):
        """AC-002：PATH 无 codex 时返回 infrastructure_failure 语义失败，不抛异常。"""
        res, mock_popen, _ = _run(tmp_path, null_logger, _mock_popen(),
                                  which=None, progress=False)
        assert res.returncode == 127
        assert res.sandbox_type == "codex"
        assert "codex CLI not found in PATH" in res.stderr
        assert "not found" in res.stderr
        assert res.kill_reason is None
        mock_popen.assert_not_called()

    def test_missing_cli_error_attribution(self, tmp_path, null_logger):
        """失败归因进 stderr 且 backend_time 已计量（镜像 dsh rc=127 分支）。"""
        res, _, _ = _run(tmp_path, null_logger, _mock_popen(), which=None, progress=False)
        assert isinstance(res.returncode, int)
        assert res.backend_time >= 0.0
        assert res.stdout == ""

    def test_hard_timeout_kills_and_reports(self, tmp_path, null_logger):
        proc = _mock_popen(returncode=-9)
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(cmd="codex", timeout=5),
            ("", "killed"),
        ]
        res, _, _ = _run(tmp_path, null_logger, proc, hard_timeout=5, progress=False)
        proc.kill.assert_called_once()
        assert res.kill_reason == "hard_timeout"
        assert res.returncode == -9

    def test_model_from_config_backend_section(self, tmp_path, null_logger):
        """routed_model 为空时从 backends.codex.model 取默认。"""
        res, mock_popen, _ = _run(
            tmp_path, null_logger, _mock_popen(stdout="ok"), progress=False,
            config={"backends": {"codex": {"model": "gpt-6-astra"}}})
        cmd = mock_popen.call_args.args[0]
        i = cmd.index("--model")
        assert cmd[i + 1] == "gpt-6-astra"

    def test_no_model_flag_when_unrouted(self, tmp_path, null_logger):
        """两处均空 → 用 CLI 默认模型，不传 --model。"""
        res, mock_popen, _ = _run(tmp_path, null_logger, _mock_popen(stdout="ok"),
                                  progress=False)
        assert "--model" not in mock_popen.call_args.args[0]
        assert res.returncode == 0

    def test_exec_args_appended_from_config(self, tmp_path, null_logger):
        """backends.codex.exec_args 追加到 argv（exec 与任务文本之间）。"""
        res, mock_popen, _ = _run(
            tmp_path, null_logger, _mock_popen(stdout="ok"), progress=False,
            config={"backends": {"codex": {"exec_args": ["--full-auto", "--skip-git-repo-check"]}}})
        cmd = mock_popen.call_args.args[0]
        assert "--full-auto" in cmd
        assert "--skip-git-repo-check" in cmd
        assert cmd[-1].startswith("# 任务")          # 任务文本仍是最后一个参数

    def test_exec_args_invalid_type_ignored(self, tmp_path, null_logger):
        """exec_args 非字符串列表 → 忽略（不崩溃、不追加）。"""
        res, mock_popen, _ = _run(
            tmp_path, null_logger, _mock_popen(stdout="ok"), progress=False,
            config={"backends": {"codex": {"exec_args": "--full-auto"}}})
        cmd = mock_popen.call_args.args[0]
        assert "--full-auto" not in cmd
        assert res.returncode == 0

    def test_headless_only(self, tmp_path, null_logger):
        """交互模式防御性拒绝（镜像 dsh），不拉起子进程。"""
        res, mock_popen, _ = _run(tmp_path, null_logger, _mock_popen(),
                                  headless=False, progress=False)
        assert res.returncode == 2
        assert "headless" in res.stderr
        mock_popen.assert_not_called()

    def test_zero_output_exit_zero_maps_to_failure(self, tmp_path, null_logger):
        """rc=0 但提取不到内容 → 零产出显式失败（同 dsh 语义）。"""
        res, _, _ = _run(tmp_path, null_logger, _mock_popen(stdout="", returncode=0),
                         progress=False)
        assert res.returncode == 1
        assert "zero output" in res.stderr

    def test_stderr_kept_as_tail(self, tmp_path, null_logger):
        """巨量 stderr 只保留末尾 _STDERR_TAIL 字符。"""
        from agent_go.backends.codex_backend import _STDERR_TAIL
        stderr = "x" * 5000 + "TAILMARKER"
        res, _, _ = _run(tmp_path, null_logger,
                         _mock_popen(stdout="ok", stderr=stderr, returncode=1),
                         progress=False)
        assert len(res.stderr) == _STDERR_TAIL
        assert res.stderr.endswith("TAILMARKER")

    def test_rc1_failure_passthrough(self, tmp_path, null_logger):
        """非零退出码正常透传（验证失败走 retry，不在这里触发回退）。"""
        res, _, _ = _run(tmp_path, null_logger,
                         _mock_popen(stdout="partial", stderr="turn failed", returncode=1),
                         progress=False)
        assert res.returncode == 1
        assert res.stderr == "turn failed"
        assert res.stdout == "partial"


class TestCodexOutputParsing:
    """宽容输出解析：纯文本直取 / JSON 提取 / 解析失败退回原文。"""

    def test_ndjson_stream_extracts_last_message(self):
        import json as _json
        stream = "\n".join(_json.dumps(e) for e in [
            {"type": "item.started", "item": {"type": "agent_message"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "全部完成"}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}},
        ]) + "\n"
        assert _extract_final_text(stream) == "全部完成"

    def test_single_json_object_with_response(self):
        import json as _json
        assert _extract_final_text(_json.dumps({"response": "DONE"})) == "DONE"

    def test_plain_text_passthrough(self):
        assert _extract_final_text("  最终回复文本  \n") == "最终回复文本"

    def test_json_without_text_falls_back_to_raw(self):
        import json as _json
        raw = _json.dumps({"type": "turn.completed", "usage": {}})
        # 提取不到文本字段 → 退回原文（不制造失败）
        assert _extract_final_text(raw) == raw

    def test_empty_stdout(self):
        assert _extract_final_text("") == ""
        assert _extract_final_text("   \n ") == ""
