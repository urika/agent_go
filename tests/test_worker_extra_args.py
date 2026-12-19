"""worker_extra_args（P-5，EXP-ORC）测试。

覆盖：
- utils.worker_extra_cli_args 守卫取值（缺省/类型不符/正常）
- headless claude 主路径（subtask._run_one）注入 worker_extra_args["claude"]
- claude 交互路径（claude_backend._run_interactive）注入（含降级形态同源）
- pi / codex / opencode / dsh / zcode 各自命令构造处注入
- 默认空配置 = 现状（不追加任何旗标）

背景（需求包 I-6/P-5）：两臂用户级 MCP 全关。claude 的关闭面旗标 = --strict-mcp-config
（只认 --mcp-config 显式 server，与 mcp_servers 注入正交共存）；pi 无该旗标，等价物 = --no-mcp。
"""
import io
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_go.backends.base import BackendContext
from agent_go.utils import worker_extra_cli_args


@pytest.fixture
def null_logger():
    lg = logging.getLogger("test_worker_extra_args")
    lg.propagate = False
    lg.handlers = [logging.StreamHandler(io.StringIO())]
    yield lg
    lg.handlers = []


# ─────────────────────────────────────────────────────────────
# 守卫函数
# ─────────────────────────────────────────────────────────────

class TestWorkerExtraCliArgs:
    def test_returns_configured_list(self):
        cfg = {"worker_extra_args": {"claude": ["--strict-mcp-config"]}}
        assert worker_extra_cli_args(cfg, "claude") == ["--strict-mcp-config"]

    def test_missing_key_returns_empty(self):
        assert worker_extra_cli_args({"worker_extra_args": {"pi": ["--no-mcp"]}}, "claude") == []

    def test_empty_config_returns_empty(self):
        assert worker_extra_cli_args({}, "claude") == []
        assert worker_extra_cli_args(None, "claude") == []

    def test_non_dict_map_ignored(self, null_logger):
        assert worker_extra_cli_args({"worker_extra_args": ["--x"]}, "claude", null_logger) == []

    def test_non_string_items_ignored(self, null_logger):
        cfg = {"worker_extra_args": {"claude": "--strict-mcp-config"}}
        assert worker_extra_cli_args(cfg, "claude", null_logger) == []
        cfg = {"worker_extra_args": {"claude": ["--ok", 1]}}
        assert worker_extra_cli_args(cfg, "claude", null_logger) == []

    def test_returns_copy(self):
        cfg = {"worker_extra_args": {"claude": ["--flag"]}}
        out = worker_extra_cli_args(cfg, "claude")
        out.append("--mutated")
        assert cfg["worker_extra_args"]["claude"] == ["--flag"]


# ─────────────────────────────────────────────────────────────
# headless claude 主路径（subtask._run_one）
# ─────────────────────────────────────────────────────────────

class TestHeadlessClaudeInjection:
    def _capture_cmd(self, cfg=None):
        """捕获 _run_one 构造的 claude cmd（同 test_cost_control 的夹具骨架）。"""
        captured = {}
        import subprocess

        logger = logging.getLogger("test_worker_extra_args.headless")

        def fake_popen(cmd, *a, **kw):
            captured["cmd"] = list(cmd)
            import io as _io

            class _FakeP:
                pid = 12345
                returncode = 0
                stdout = _io.StringIO()
                stderr = _io.StringIO()
                stdin = _io.StringIO()

                def communicate(self, *a, **kw):
                    return ("", "")

                def wait(self, *a, **kw):
                    return 0

                def poll(self):
                    return 0

                def kill(self, *a, **kw):
                    pass
            return _FakeP()

        env = {"AGENT_GO_DIFFICULTY": "medium"}
        with patch.object(subprocess, "Popen", fake_popen):
            from agent_go.subtask import _run_headless
            _run_headless("task", "/tmp", env, logger, "sub-1", config=cfg or {})
        return captured["cmd"]

    def test_claude_flags_appended(self, null_logger):
        cfg = {"worker_extra_args": {"claude": ["--strict-mcp-config"]}}
        cmd = self._capture_cmd(cfg)
        assert "--strict-mcp-config" in cmd
        # 位置参数（prompt）之后追加不破坏 flag 解析，但须在命令尾部
        assert cmd[-1] == "--strict-mcp-config"

    def test_default_empty_no_inject(self, null_logger):
        assert "--strict-mcp-config" not in self._capture_cmd({})

    def test_invalid_type_ignored(self, null_logger):
        cfg = {"worker_extra_args": {"claude": "--strict-mcp-config"}}
        assert "--strict-mcp-config" not in self._capture_cmd(cfg)


# ─────────────────────────────────────────────────────────────
# CLI backends（pi / codex / opencode / dsh / zcode）
# ─────────────────────────────────────────────────────────────

def _backend_ctx(tmp_path, null_logger, config, task_md="# 任务\n做点事"):
    return BackendContext(
        task_md=task_md, worktree=tmp_path, env={}, headless=True,
        sub_id="sub-1", task_id="task-1", logger=null_logger, config=config,
    )


def _run_backend_popen(module, backend, ctx, which_value):
    proc = MagicMock()
    proc.pid = 4321
    proc.returncode = 0
    proc.communicate.return_value = ("", "")
    with patch(f"agent_go.backends.{module}.shutil.which", return_value=which_value), \
         patch(f"agent_go.backends.{module}.subprocess.Popen", return_value=proc) as mock_popen:
        backend.run(ctx)
    return mock_popen.call_args.args[0]


class TestPiBackendInjection:
    def test_pi_flags_injected(self, tmp_path, null_logger):
        from agent_go.backends.pi_backend import PiBackend
        cfg = {"worker_extra_args": {"pi": ["--no-mcp"]}}
        cmd = _run_backend_popen("pi_backend", PiBackend(), _backend_ctx(tmp_path, null_logger, cfg), "/bin/pi")
        assert "--no-mcp" in cmd
        assert cmd[-1].startswith("# 任务")  # 位置参数仍在尾部

    def test_pi_default_no_inject(self, tmp_path, null_logger):
        from agent_go.backends.pi_backend import PiBackend
        cmd = _run_backend_popen("pi_backend", PiBackend(), _backend_ctx(tmp_path, null_logger, {}), "/bin/pi")
        assert "--no-mcp" not in cmd


class TestCodexBackendInjection:
    def test_codex_flags_injected(self, tmp_path, null_logger):
        from agent_go.backends.codex_backend import CodexBackend
        cfg = {"worker_extra_args": {"codex": ["--strict-x"]}}
        cmd = _run_backend_popen("codex_backend", CodexBackend(), _backend_ctx(tmp_path, null_logger, cfg), "/bin/codex")
        assert "--strict-x" in cmd
        assert cmd[-1].startswith("# 任务")

    def test_codex_default_no_inject(self, tmp_path, null_logger):
        from agent_go.backends.codex_backend import CodexBackend
        cmd = _run_backend_popen("codex_backend", CodexBackend(), _backend_ctx(tmp_path, null_logger, {}), "/bin/codex")
        assert "--strict-x" not in cmd


class TestOpenCodeBackendInjection:
    def test_opencode_flags_injected(self, tmp_path, null_logger):
        from agent_go.backends.opencode_backend import OpenCodeBackend
        cfg = {"worker_extra_args": {"opencode": ["--no-plugins"]}}
        cmd = _run_backend_popen("opencode_backend", OpenCodeBackend(), _backend_ctx(tmp_path, null_logger, cfg), "/bin/oc")
        assert "--no-plugins" in cmd

    def test_opencode_default_no_inject(self, tmp_path, null_logger):
        from agent_go.backends.opencode_backend import OpenCodeBackend
        cmd = _run_backend_popen("opencode_backend", OpenCodeBackend(), _backend_ctx(tmp_path, null_logger, {}), "/bin/oc")
        assert "--no-plugins" not in cmd


class TestDshBackendInjection:
    def test_dsh_flags_before_positional(self, tmp_path, null_logger):
        from agent_go.backends.dsh_backend import DSHBackend
        cfg = {"worker_extra_args": {"dsh": ["--isolated"]}}
        ctx = _backend_ctx(tmp_path, null_logger, cfg)
        proc = MagicMock()
        proc.pid = 4321
        proc.returncode = 0
        proc.communicate.return_value = ("", "")
        with patch.object(DSHBackend, "_local_bin", return_value="/usr/local/bin/dsh"), \
             patch("agent_go.backends.dsh_backend.subprocess.Popen", return_value=proc) as mock_popen:
            DSHBackend().run(ctx)
        cmd = mock_popen.call_args.args[0]
        assert cmd[:2] == ["/usr/local/bin/dsh", "headless"]
        assert "--isolated" in cmd
        # 旗标必须插在位置参数 task_md 之前
        assert cmd.index("--isolated") < len(cmd) - 1
        assert cmd[-1].startswith("# 任务")

    def test_dsh_default_no_inject(self, tmp_path, null_logger):
        from agent_go.backends.dsh_backend import DSHBackend
        ctx = _backend_ctx(tmp_path, null_logger, {})
        proc = MagicMock()
        proc.pid = 4321
        proc.returncode = 0
        proc.communicate.return_value = ("", "")
        with patch.object(DSHBackend, "_local_bin", return_value="/usr/local/bin/dsh"), \
             patch("agent_go.backends.dsh_backend.subprocess.Popen", return_value=proc) as mock_popen:
            DSHBackend().run(ctx)
        assert "--isolated" not in mock_popen.call_args.args[0]


class TestZcodeBackendInjection:
    def test_zcode_flags_injected(self, tmp_path, null_logger):
        from agent_go.backends import zcode_backend
        cfg = {"worker_extra_args": {"zcode": ["--no-mcp"]}}
        ctx = _backend_ctx(tmp_path, null_logger, cfg)
        proc = MagicMock()
        proc.pid = 4321
        proc.returncode = 0
        proc.communicate.return_value = ("", "")
        with patch.object(zcode_backend, "_zcode_command_prefix",
                          return_value=(["/fake/ZCode", "bundle.cjs"], "")), \
             patch.object(zcode_backend, "_configured_model", return_value=""), \
             patch("agent_go.backends.zcode_backend.subprocess.Popen", return_value=proc) as mock_popen:
            zcode_backend.ZCodeBackend().run(ctx)
        cmd = mock_popen.call_args.args[0]
        assert "--no-mcp" in cmd
        assert cmd[:2] == ["/fake/ZCode", "bundle.cjs"]

    def test_zcode_default_no_inject(self, tmp_path, null_logger):
        from agent_go.backends import zcode_backend
        ctx = _backend_ctx(tmp_path, null_logger, {})
        proc = MagicMock()
        proc.pid = 4321
        proc.returncode = 0
        proc.communicate.return_value = ("", "")
        with patch.object(zcode_backend, "_zcode_command_prefix",
                          return_value=(["/fake/ZCode", "bundle.cjs"], "")), \
             patch.object(zcode_backend, "_configured_model", return_value=""), \
             patch("agent_go.backends.zcode_backend.subprocess.Popen", return_value=proc) as mock_popen:
            zcode_backend.ZCodeBackend().run(ctx)
        assert "--no-mcp" not in mock_popen.call_args.args[0]


# ─────────────────────────────────────────────────────────────
# claude 交互路径（claude_backend._run_interactive）
# ─────────────────────────────────────────────────────────────

class TestClaudeInteractiveInjection:
    def test_interactive_flags_injected(self, tmp_path, null_logger):
        from agent_go.backends import claude_backend
        cfg = {"worker_extra_args": {"claude": ["--strict-mcp-config"]}}
        ctx = BackendContext(
            task_md="# 任务", worktree=tmp_path, env={}, headless=False,
            sub_id="sub-1", task_id="task-1", logger=null_logger, config=cfg, agent=None,
        )
        fake_result = MagicMock()
        fake_result.returncode = 0
        with patch.object(claude_backend.shutil, "which", return_value=None), \
             patch("agent_go.backends.claude_backend.subprocess.run", return_value=fake_result) as mock_run:
            claude_backend.ClaudeBackend().run(ctx)
        cmd = mock_run.call_args.args[0]
        assert cmd[:2] == ["claude", str(tmp_path)]
        assert "--strict-mcp-config" in cmd

    def test_interactive_default_no_inject(self, tmp_path, null_logger):
        from agent_go.backends import claude_backend
        ctx = BackendContext(
            task_md="# 任务", worktree=tmp_path, env={}, headless=False,
            sub_id="sub-1", task_id="task-1", logger=null_logger, config={}, agent=None,
        )
        fake_result = MagicMock()
        fake_result.returncode = 0
        with patch.object(claude_backend.shutil, "which", return_value=None), \
             patch("agent_go.backends.claude_backend.subprocess.run", return_value=fake_result) as mock_run:
            claude_backend.ClaudeBackend().run(ctx)
        assert "--strict-mcp-config" not in mock_run.call_args.args[0]


# ─────────────────────────────────────────────────────────────
# DEFAULT_CONFIG / config.example.json 同步
# ─────────────────────────────────────────────────────────────

class TestConfigSync:
    def test_default_config_has_key(self):
        from agent_go.config import DEFAULT_CONFIG
        assert DEFAULT_CONFIG.get("worker_extra_args") == {}

    def test_example_json_has_key(self):
        import json
        root = Path(__file__).resolve().parent.parent
        example = json.loads((root / "config.example.json").read_text(encoding="utf-8"))
        assert example.get("worker_extra_args") == {}
