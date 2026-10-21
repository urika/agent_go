"""OpenHandsBackend 单元测试（U1 REQ-002 / AC-003）——全 mock，零真实网络。

覆盖：注册与名称、available 端点配置判定、未配置端点 fail-fast 占位、
mock 成功路径（创建→轮询两次→完成→取回输出）、hard_timeout 超时归因、
网络异常不崩溃、协议字段宽容解析与"不做假成功"、密钥不进错误信息。
全部 HTTP 经 patch urllib.request.urlopen mock。
"""

from __future__ import annotations

import json
import logging
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import agent_go.backends.openhands_backend as ohb
from agent_go.backends.base import BackendContext
from agent_go.backends.openhands_backend import OpenHandsBackend
from agent_go.backends.registry import BackendRegistry

# urllib.request.urlopen 的 mock 目标（模块内经 urllib.request 属性访问调用）。
_URLOPEN = "agent_go.backends.openhands_backend.urllib.request.urlopen"

_BASE = "http://oh-selfhost.local:8000"


@pytest.fixture
def null_logger():
    return logging.getLogger("null-openhands")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    """隔离端点/密钥环境变量与磁盘配置，保证测试确定性、不触真实机密。"""
    monkeypatch.delenv("OPENHANDS_URL", raising=False)
    monkeypatch.delenv("OPENHANDS_API_KEY", raising=False)
    # available() 无参回退读用户配置文件——指向不存在的临时路径
    monkeypatch.setattr(ohb, "CONFIG_PATH", tmp_path / "no-config.json")


def _resp(payload) -> MagicMock:
    """构造 urlopen 返回的响应 mock（支持 with 上下文 + read 返回 JSON bytes）。"""
    mock = MagicMock(name="http-response")
    mock.read.return_value = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    mock.__enter__.return_value = mock
    return mock


def _ctx(tmp_path: Path, null_logger, **kw) -> BackendContext:
    defaults = dict(
        task_md="# 任务\n做点事", worktree=tmp_path, env={}, headless=True,
        sub_id="sub-1", task_id="task-1", logger=null_logger, config={},
        progress=False,
    )
    defaults.update(kw)
    return BackendContext(**defaults)


def _configured_ctx(tmp_path, null_logger, **kw) -> BackendContext:
    return _ctx(tmp_path, null_logger,
                config={"backends": {"openhands": {"base_url": _BASE}}}, **kw)


# ── 注册与元数据 ──


class TestRegistration:
    def test_name_and_fork_retry(self):
        assert OpenHandsBackend.name == "openhands"
        assert OpenHandsBackend.supports_fork_retry is False

    def test_registered_on_import(self):
        """@BackendRegistry.register 装饰器随模块导入生效（AC-003 注册成功）。"""
        assert "openhands" in BackendRegistry.list()
        assert BackendRegistry.get("openhands") is OpenHandsBackend


# ── available：端点配置判定 ──


class TestAvailable:
    def test_false_without_config(self):
        assert OpenHandsBackend.available() is False
        assert OpenHandsBackend.available({}) is False
        assert OpenHandsBackend.available({"backends": {"openhands": {}}}) is False

    def test_true_with_base_url(self):
        cfg = {"backends": {"openhands": {"base_url": _BASE}}}
        assert OpenHandsBackend.available(cfg) is True

    def test_env_url_counts(self, monkeypatch):
        monkeypatch.setenv("OPENHANDS_URL", _BASE)
        assert OpenHandsBackend.available() is True
        assert OpenHandsBackend.available({}) is True

    def test_disk_config_counts(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps(
            {"backends": {"openhands": {"base_url": _BASE}}}), encoding="utf-8")
        with patch.object(ohb, "CONFIG_PATH", cfg_file):
            assert OpenHandsBackend.available() is True


# ── 未配置端点：fail-fast 占位 ──


class TestNotConfigured:
    def test_run_fails_fast_without_endpoint(self, tmp_path, null_logger):
        with patch(_URLOPEN) as mock_open:
            res = OpenHandsBackend().run(_ctx(tmp_path, null_logger))
        mock_open.assert_not_called()  # 占位路径零网络
        assert res.returncode != 0
        assert res.returncode == 127  # 先决条件缺失（同 dsh CLI 缺失语义）
        assert "openhands endpoint not configured" in res.stderr
        assert "not configured" in res.stderr
        assert res.sandbox_type == "openhands"
        assert res.backend_time >= 0.0

    def test_run_fails_fast_with_blank_base_url(self, tmp_path, null_logger):
        ctx = _ctx(tmp_path, null_logger,
                   config={"backends": {"openhands": {"base_url": "   "}}})
        with patch(_URLOPEN) as mock_open:
            res = OpenHandsBackend().run(ctx)
        mock_open.assert_not_called()
        assert res.returncode != 0
        assert "not configured" in res.stderr


# ── mock 成功路径：创建 → 轮询两次 → 完成 ──


class TestRunSuccess:
    def test_full_roundtrip(self, tmp_path, null_logger, monkeypatch):
        monkeypatch.setenv("OPENHANDS_API_KEY", "sk-oh-secret-123")
        monkeypatch.setattr(ohb, "POLL_INTERVAL", 0.0)  # 免真实 sleep
        responses = [
            _resp({"conversation_id": "conv-1", "status": "running"}),
            _resp({"status": "running", "current": "step 2"}),
            _resp({"status": "finished"}),
            _resp({"messages": [
                {"role": "user", "content": "# 任务"},
                {"role": "assistant", "content": "全部完成"},
            ]}),
        ]
        with patch(_URLOPEN, side_effect=responses) as mock_open:
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 0
        assert res.stdout == "全部完成"
        assert res.sandbox_type == "openhands"
        assert res.kill_reason is None
        assert res.backend_time >= 0.0
        # 创建 + 两次轮询 + 取回输出 = 4 次调用
        assert mock_open.call_count == 4

    def test_create_request_shape(self, tmp_path, null_logger, monkeypatch):
        """POST body 含 task_md 与仓库上下文；token 只进 Authorization 头。"""
        monkeypatch.setenv("OPENHANDS_API_KEY", "sk-oh-secret-123")
        monkeypatch.setattr(ohb, "POLL_INTERVAL", 0.0)
        responses = [
            _resp({"conversation_id": "conv-1"}),
            _resp({"status": "finished"}),
            _resp({"messages": [{"role": "assistant", "content": "ok"}]}),
        ]
        with patch(_URLOPEN, side_effect=responses) as mock_open:
            OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        create_req = mock_open.call_args_list[0].args[0]
        assert create_req.get_method() == "POST"
        assert create_req.full_url == f"{_BASE}/conversations"
        body = json.loads(create_req.data.decode("utf-8"))
        assert body["initial_user_msg"].startswith("# 任务\n做点事")
        assert str(tmp_path) in body["initial_user_msg"]  # 仓库上下文说明
        assert create_req.headers.get("Authorization") == "Bearer sk-oh-secret-123"
        # 轮询与取回输出均为 GET，URL 以会话 id 寻址
        poll_req = mock_open.call_args_list[1].args[0]
        assert poll_req.get_method() == "GET"
        assert poll_req.full_url == f"{_BASE}/conversations/conv-1"
        out_req = mock_open.call_args_list[2].args[0]
        assert out_req.full_url == f"{_BASE}/conversations/conv-1/messages"

    def test_no_auth_header_without_key(self, tmp_path, null_logger, monkeypatch):
        monkeypatch.setattr(ohb, "POLL_INTERVAL", 0.0)
        responses = [
            _resp({"conversation_id": "conv-1"}),
            _resp({"status": "finished"}),
            _resp({"messages": [{"role": "assistant", "content": "ok"}]}),
        ]
        with patch(_URLOPEN, side_effect=responses) as mock_open:
            OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        create_req = mock_open.call_args_list[0].args[0]
        assert "Authorization" not in create_req.headers

    def test_env_url_configures_endpoint(self, tmp_path, null_logger, monkeypatch):
        """config 无 base_url 时回退 OPENHANDS_URL（仍可执行，非未配置失败）。"""
        monkeypatch.setenv("OPENHANDS_URL", _BASE)
        monkeypatch.setattr(ohb, "POLL_INTERVAL", 0.0)
        responses = [
            _resp({"conversation_id": "conv-1"}),
            _resp({"status": "finished"}),
            _resp({"messages": [{"role": "assistant", "content": "ok"}]}),
        ]
        with patch(_URLOPEN, side_effect=responses) as mock_open:
            res = OpenHandsBackend().run(_ctx(tmp_path, null_logger))
        assert res.returncode == 0
        assert mock_open.call_args_list[0].args[0].full_url == f"{_BASE}/conversations"


# ── mock 超时：轮询永不完成 + hard_timeout 小值 ──


class TestRunTimeout:
    def test_hard_timeout_attributed(self, tmp_path, null_logger):
        """POLL_INTERVAL(2s) > hard_timeout(1s)：预算判定在 sleep 前，立即超时。"""
        responses = [
            _resp({"conversation_id": "conv-1"}),
            _resp({"status": "running"}),
        ]
        with patch(_URLOPEN, side_effect=responses) as mock_open:
            res = OpenHandsBackend().run(
                _configured_ctx(tmp_path, null_logger, hard_timeout=1))
        assert mock_open.call_count == 2  # 创建 + 首次轮询后即判超时（不 sleep）
        assert res.returncode == 1
        assert res.kill_reason == "hard_timeout"
        assert "openhands timeout error" in res.stderr
        assert "timeout" in res.stderr
        assert "running" in res.stderr  # 保留最后状态归因

    def test_default_budget_timeout_kill_reason(self, tmp_path, null_logger):
        """无 hard_timeout 时用默认预算（600s）上限，kill_reason='timeout'。"""
        responses = [
            _resp({"conversation_id": "conv-1"}),
            _resp({"status": "running"}),
        ]
        with patch(_URLOPEN, side_effect=responses), \
             patch.object(ohb, "DEFAULT_BUDGET", 0.5):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert res.kill_reason == "timeout"


# ── mock 网络异常 → 失败结果而非崩溃 ──


class TestRunNetworkError:
    def test_create_network_error(self, tmp_path, null_logger):
        with patch(_URLOPEN, side_effect=urllib.error.URLError("connection refused")):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "openhands network error" in res.stderr
        assert "connection refused" in res.stderr
        assert res.sandbox_type == "openhands"

    def test_poll_network_error(self, tmp_path, null_logger):
        """轮询阶段的网络异常在独立 try 内：失败结果而非崩溃。"""
        responses = [
            _resp({"conversation_id": "conv-1"}),
            urllib.error.URLError("poll reset by peer"),
        ]
        with patch(_URLOPEN, side_effect=responses):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "network" in res.stderr
        assert "poll reset by peer" in res.stderr

    def test_http_error_attributed(self, tmp_path, null_logger):
        """HTTPError（4xx/5xx）归因为 network 失败并保留响应 body 尾部。"""
        http_err = urllib.error.HTTPError(
            f"{_BASE}/conversations", 500, "Internal Server Error", None, None)
        http_err.read = lambda: b'{"error": "boom"}'
        with patch(_URLOPEN, side_effect=http_err):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "HTTP 500" in res.stderr
        assert "boom" in res.stderr


# ── 协议字段宽容解析与"不做假成功" ──


class TestProtocolParsing:
    def test_lenient_field_shapes_accepted(self, tmp_path, null_logger, monkeypatch):
        """id 嵌套 / status 嵌套 / 顶层 final_message 均可解析成功。"""
        monkeypatch.setattr(ohb, "POLL_INTERVAL", 0.0)
        responses = [
            _resp({"data": {"id": "c-9"}}),
            _resp({"conversation": {"status": "finished"}}),
            _resp({"final_message": "直接取顶层"}),
        ]
        with patch(_URLOPEN, side_effect=responses) as mock_open:
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 0
        assert res.stdout == "直接取顶层"
        assert "c-9" in mock_open.call_args_list[1].args[0].full_url

    def test_content_block_messages(self, tmp_path, null_logger, monkeypatch):
        """messages 为分块 content 列表（[{"type":"text","text":...}]）时拼接。"""
        monkeypatch.setattr(ohb, "POLL_INTERVAL", 0.0)
        responses = [
            _resp({"conversation_id": "c-1"}),
            _resp({"status": "finished"}),
            _resp({"messages": [{"role": "assistant",
                                 "content": [{"type": "text", "text": "块文本"}]}]}),
        ]
        with patch(_URLOPEN, side_effect=responses):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 0
        assert res.stdout == "块文本"

    def test_create_response_missing_id_fails(self, tmp_path, null_logger):
        """创建响应取不到会话 id → 执行失败并保留响应尾部（不假成功）。"""
        with patch(_URLOPEN, side_effect=[_resp({"ok": "no-id-here"})]):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "openhands protocol error" in res.stderr
        assert "missing conversation id" in res.stderr
        assert "no-id-here" in res.stderr  # 响应尾部保留

    def test_status_response_missing_status_fails(self, tmp_path, null_logger):
        responses = [
            _resp({"conversation_id": "c-1"}),
            _resp({"foo": "bar-status-less"}),
        ]
        with patch(_URLOPEN, side_effect=responses):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "protocol" in res.stderr
        assert "missing status field" in res.stderr
        assert "bar-status-less" in res.stderr

    def test_error_terminal_status_fails(self, tmp_path, null_logger):
        """服务端报错终态（status=error）立即失败归因，不等超时。"""
        responses = [
            _resp({"conversation_id": "c-1"}),
            _resp({"status": "error", "detail": "agent crashed"}),
        ]
        with patch(_URLOPEN, side_effect=responses):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "openhands agent error" in res.stderr
        assert "error" in res.stderr

    def test_unrecognized_status_keeps_polling_until_timeout(
            self, tmp_path, null_logger):
        """未识别状态（paused/awaiting_input/...）保守继续轮询；预算耗尽→超时失败。"""
        responses = [
            _resp({"conversation_id": "c-1"}),
            _resp({"status": "awaiting_input"}),
        ]
        with patch(_URLOPEN, side_effect=responses):
            res = OpenHandsBackend().run(
                _configured_ctx(tmp_path, null_logger, hard_timeout=1))
        assert res.returncode == 1
        assert "timeout" in res.stderr
        assert "awaiting_input" in res.stderr

    def test_empty_output_is_failure(self, tmp_path, null_logger, monkeypatch):
        """完成终态但取不到任何输出文本 → 失败（零产出不做假成功）。"""
        monkeypatch.setattr(ohb, "POLL_INTERVAL", 0.0)
        responses = [
            _resp({"conversation_id": "c-1"}),
            _resp({"status": "finished"}),
            _resp({"messages": [{"role": "user", "content": "只问了没答"}]}),
        ]
        with patch(_URLOPEN, side_effect=responses):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "cannot extract final output" in res.stderr

    def test_non_json_response_fails_with_tail(self, tmp_path, null_logger):
        raw = MagicMock()
        raw.read.return_value = b"<html>gateway timeout</html>"
        raw.__enter__.return_value = raw
        with patch(_URLOPEN, side_effect=[raw]):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "protocol" in res.stderr
        assert "non-JSON response" in res.stderr


# ── 密钥纪律：token 绝不进错误信息 ──


class TestSecretDiscipline:
    def test_api_key_not_in_failure_messages(self, tmp_path, null_logger, monkeypatch):
        monkeypatch.setenv("OPENHANDS_API_KEY", "sk-oh-secret-123")
        with patch(_URLOPEN, side_effect=urllib.error.URLError("refused")):
            res = OpenHandsBackend().run(_configured_ctx(tmp_path, null_logger))
        assert res.returncode == 1
        assert "sk-oh-secret-123" not in res.stderr
        assert "sk-oh-secret-123" not in res.stdout
