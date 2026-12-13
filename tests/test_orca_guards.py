"""Orca 整合的批准守卫、来源标记与准入（ADR-027 D4、D5、D6、D9）。

三道闸（D4）：MCP 只读暴露面裁到动作；CLI 的 review --approve 与 merge 在带 Orca 来源标记的
进程里被拒；整合启用后 Web 台的写操作必须带 admin token。
来源标记（D5）：AGENT_GO_ORIGIN → meta.origin，责任登记的 initiator 取同一个值。
准入（D6、D9）：来源为 Orca 的 run 在入站关闭、带禁用旗标、工作区有未提交改动、或走尚未
开放的无人值守通道时被拒，且不建任务目录、不改动目标仓库。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import agent_go.config as cfg
import agent_go.mcp_server as mcp_mod
import agent_go.orca_bridge as ob
import agent_go.profiles as prof
import agent_go.web_server as ws
from agent_go.cli import _build_parser
from agent_go.exit_codes import EX_USAGE
from agent_go.mcp_server import MCPServer

INBOUND_ON = {"behavior": {}, "orca": {"inbound_enabled": True}}
WEB_TID = "task-20261213-100000-111-aaaa"


@pytest.fixture(autouse=True)
def no_origin_marker(monkeypatch):
    """测试机环境里不该残留来源标记；每个用例自己决定要不要设。"""
    monkeypatch.delenv(ob.ENV_ORIGIN, raising=False)
    monkeypatch.delenv(ob.ENV_MCP_EXPOSURE, raising=False)


@pytest.fixture(autouse=True)
def _restore_default_console():
    """cmd_run 会把全局默认 console 换成静默的（--yes 隐含 quiet）。

    不恢复会抑制后续测试文件的 console.print 输出，让它们基于 stdout 的断言成片失败
    （同 tests/test_cli.py 的 TestCmdRunBaseline）。
    """
    from agent_go.console import get_default_console, set_default_console
    previous = get_default_console()
    yield
    set_default_console(previous)


@pytest.fixture
def home(tmp_path, monkeypatch):
    base = tmp_path / "agent_go_home"
    base.mkdir()
    monkeypatch.setattr("agent_go.cli.AGENT_GO_DIR", base)
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", base)
    return base


# ═══════════════════════════════════════════════════════════════
# D5 来源标记
# ═══════════════════════════════════════════════════════════════


class TestOriginMarker:
    @pytest.mark.parametrize("value, mode, run_id", [
        ("orca:auto:task-20261213-123456-abcd", "auto", "task-20261213-123456-abcd"),
        ("orca:submit", "submit", None),
        ("orca:mcp", "mcp", None),
    ])
    def test_three_values(self, value, mode, run_id):
        block = ob.parse_origin(value)
        assert block["system"] == "orca" and block["mode"] == mode and block["run_id"] == run_id
        assert block["initiator"] == value
        assert block["received_at"].endswith("+00:00")

    @pytest.mark.parametrize("value", [
        "", "cli", "orca", "orca:", "orca:other", "orca:auto", "orca:submit:x",
        "orca:auto:a b", "orca:auto:x/y", "orca:auto:" + "r" * 200,
    ])
    def test_invalid_marker_is_not_written(self, value):
        assert ob.parse_origin(value) is None

    def test_unmarked_process_has_no_origin(self):
        assert ob.origin_block() == (None, None)
        os.environ[ob.ENV_ORIGIN] = "orca bad"
        try:
            block, warning = ob.origin_block()
        finally:
            del os.environ[ob.ENV_ORIGIN]
        assert block is None and "不是合法的来源标记" in warning

    def test_marker_is_read_from_the_environment_of_the_caller(self):
        assert ob.origin({"AGENT_GO_ORIGIN": " orca:mcp "}) == "orca:mcp"
        assert ob.is_orca_origin("orca-ish") and not ob.is_orca_origin("cli")


def _run_cmd_run(home, config, repo, *extra):
    """把 cmd_run 跑到管线入口（沿用 tests/test_cli.py 的降级路径脚手架）。返回管线收到的 config。"""
    from agent_go.cli import cmd_run
    plan = {"overview": "o", "steps": [{"id": "s1", "title": "t", "description": "d"}]}
    args = _build_parser().parse_args(["run", str(repo), "test task", "--yes", *extra])
    with patch("agent_go.cli.load_config", return_value=config), \
         patch("agent_go.cli.setup_logger", return_value=MagicMock()), \
         patch("agent_go.cli._detect_tool_versions", return_value={}), \
         patch("agent_go.cli.load_agent_type", return_value=None), \
         patch("agent_go.cli.generate_plan", return_value=plan), \
         patch("agent_go.cli.confirm_plan", return_value=(plan, [])), \
         patch("agent_go.cli.plan_to_subtasks", return_value=[{"id": "s1", "title": "t"}]), \
         patch("agent_go.cli.plan_to_md", return_value="# plan"), \
         patch("agent_go.cli.confirm_subtasks", side_effect=lambda subs, c, log: subs), \
         patch("agent_go.cli._run_pipeline") as pipeline:
        cmd_run(args)
    return pipeline.call_args.args[4]


def _written_meta(home):
    files = list(home.glob("task-*/meta.json"))
    assert len(files) == 1, files
    return json.loads(files[0].read_text(encoding="utf-8"))


class TestOriginOnRun:
    def test_marked_run_writes_origin_and_initiator(self, home, tmp_path, monkeypatch):
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:submit")
        repo = tmp_path / "repo"
        repo.mkdir()
        config = _run_cmd_run(home, dict(INBOUND_ON, behavior={}), repo)
        meta = _written_meta(home)
        assert meta["origin"]["mode"] == "submit" and meta["origin"]["initiator"] == "orca:submit"
        assert config["_initiator"] == "orca:submit", "责任登记的 initiator 取同一个值"

    def test_unmarked_run_has_no_origin_key(self, home, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        config = _run_cmd_run(home, {"behavior": {}}, repo)
        assert "origin" not in _written_meta(home)
        assert "_initiator" not in config

    def test_subprocesses_inherit_the_marker(self, home, tmp_path, monkeypatch):
        """worker 的环境是 os.environ.copy()：标记随环境传给子进程，这里验证的就是这条链路。"""
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:mcp")
        child = subprocess.run([sys.executable, "-c", "import os; print(os.environ['AGENT_GO_ORIGIN'])"],
                               capture_output=True, text=True)
        assert child.stdout.strip() == "orca:mcp"


# ═══════════════════════════════════════════════════════════════
# D6／D9 run 的准入
# ═══════════════════════════════════════════════════════════════


class TestRunAdmission:
    def test_unmarked_run_is_never_refused(self):
        assert ob.run_refusal({}, flags=("--force",), dirty=True) is None

    def test_orca_run_refused_while_inbound_disabled(self):
        refusal = ob.run_refusal({}, origin_value="orca:submit")
        assert refusal and "inbound_enabled" in refusal

    @pytest.mark.parametrize("flag", ["--force", "--allow-dirty", "--baseline"])
    def test_forced_flags_are_refused(self, flag):
        refusal = ob.run_refusal(INBOUND_ON, flags=(flag,), origin_value="orca:submit")
        assert refusal and flag in refusal

    def test_dirty_worktree_is_refused_not_committed(self):
        refusal = ob.run_refusal(INBOUND_ON, dirty=True, origin_value="orca:submit")
        assert refusal and "未提交改动" in refusal

    def test_unattended_channel_requires_a_pack(self):
        """通道二只对场景包开放：没有 --pack 的 orca:auto 运行连预检都不跑。"""
        refusal = ob.run_refusal(INBOUND_ON, origin_value="orca:auto:run-1")
        assert refusal and "--pack" in refusal
        assert refusal.exit_code == EX_USAGE

    def test_submit_origin_does_not_precheck_inside_run(self, monkeypatch):
        """orca:submit 的预检在 submit 建卡时做过；run 内再做等于不信任人刚亲手做的派发。"""
        from agent_go import orca_inbound

        def boom(*_args, **_kwargs):
            raise AssertionError("run 不该为 orca:submit 跑预检")
        monkeypatch.setattr(orca_inbound, "precheck", boom)
        assert ob.run_refusal(INBOUND_ON, origin_value="orca:submit", pack="") is None

    def test_semi_supervised_run_passes(self):
        assert ob.run_refusal(INBOUND_ON, origin_value="orca:submit") is None

    def test_refusal_is_visible_even_in_quiet_mode(self, home, tmp_path, monkeypatch, capsys):
        """--yes 进 quiet，拒绝理由仍要打印：无人值守的 agent 只能靠这段输出诊断。"""
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:submit")
        repo = tmp_path / "repo"
        repo.mkdir()
        with pytest.raises(SystemExit):
            _run_cmd_run(home, {"behavior": {}}, repo)
        captured = capsys.readouterr()
        assert "inbound_enabled" in (captured.out + captured.err)

    def test_cmd_run_refuses_before_creating_task_dir(self, home, tmp_path, monkeypatch):
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:submit")
        repo = tmp_path / "repo"
        repo.mkdir()
        with pytest.raises(SystemExit) as info:
            _run_cmd_run(home, {"behavior": {}}, repo)
        assert info.value.code == EX_USAGE
        assert list(home.iterdir()) == [], "拒绝时不建任务目录"

    def test_cmd_run_leaves_dirty_repo_untouched(self, home, tmp_path, monkeypatch):
        repo = tmp_path / "repo"
        repo.mkdir()

        def git(*argv):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *argv],
                                  capture_output=True, text=True)

        assert git("init", "-q").returncode == 0
        (repo / "a.py").write_text("print('hi')\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "init")
        head = git("rev-parse", "HEAD").stdout.strip()
        (repo / "a.py").write_text("print('changed')\n", encoding="utf-8")
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:submit")
        with pytest.raises(SystemExit) as info:
            _run_cmd_run(home, INBOUND_ON, repo)
        assert info.value.code == EX_USAGE
        assert git("rev-parse", "HEAD").stdout.strip() == head, "人的未提交改动没有被 commit"
        assert git("status", "--porcelain").stdout.strip() == "M a.py"

    def test_cmd_run_refuses_forced_flag_on_orca_run(self, home, tmp_path, monkeypatch):
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:submit")
        repo = tmp_path / "repo"
        repo.mkdir()
        with pytest.raises(SystemExit) as info:
            _run_cmd_run(home, INBOUND_ON, repo, "--force")
        assert info.value.code == EX_USAGE


# ═══════════════════════════════════════════════════════════════
# D4 第一道闸：MCP 暴露面
# ═══════════════════════════════════════════════════════════════


@pytest.fixture
def server(tmp_path):
    with patch.object(mcp_mod, "AGENT_GO_DIR", tmp_path):
        instance = MCPServer()
        instance._max_concurrent = 5
        (tmp_path / "task-x").mkdir()
        yield instance


def _call(server, name, args):
    return server._handle_tool_call(name, args, "", 7)


def _error_code(response):
    return response["error"]["data"]["error"]["code"]


class TestMcpExposure:
    def test_exposure_defaults_to_full(self):
        assert ob.mcp_exposure() == "full"
        assert ob.mcp_exposure({ob.ENV_MCP_EXPOSURE: " READONLY "}) == "readonly"
        assert ob.mcp_exposure({ob.ENV_MCP_EXPOSURE: "bogus"}) == "full", "取值不合法按 full，等于现状"

    def test_full_exposure_is_status_quo(self, server):
        args = {"repo": "/tmp/repo", "task": "x", "confirm_mode": "auto"}
        server._enforce_exposure("run_task", args)
        assert args["confirm_mode"] == "auto"
        server._enforce_exposure("cancel_task", {})
        server._enforce_exposure("review_task", {"action": "approve"})
        response = _call(server, "review_task", {"task_id": "task-x", "action": "approve"})
        assert "error" not in response, "full 下 approve 照常落盘"

    @pytest.mark.parametrize("name, args", [
        ("cancel_task", {"task_id": "task-x"}),
        ("review_task", {"task_id": "task-x", "action": "approve"}),
        ("review_task", {"task_id": "task-x", "action": "acceptance_review"}),
    ])
    def test_readonly_refuses_approval_actions(self, server, monkeypatch, name, args):
        monkeypatch.setenv(ob.ENV_MCP_EXPOSURE, "readonly")
        response = _call(server, name, args)
        assert _error_code(response) == "AGENT_GO_MCP_READONLY"
        error = response["error"]["data"]["error"]
        assert error["retryable"] is False and "Web 台" in error["message"]
        assert error["fix"]["description"], "给出可执行的下一步"
        assert not (mcp_mod.AGENT_GO_DIR / "task-x" / "review_decision.json").exists(), "拒绝即不落盘"

    @pytest.mark.parametrize("action", ["changes_requested", "reject"])
    def test_readonly_still_accepts_rejection(self, server, monkeypatch, action):
        monkeypatch.setenv(ob.ENV_MCP_EXPOSURE, "readonly")
        response = _call(server, "review_task", {"task_id": "task-x", "action": action, "comment": "请修改"})
        assert response["result"]["decision"] == action
        history = (mcp_mod.AGENT_GO_DIR / "task-x" / "review_history.jsonl").read_text(encoding="utf-8")
        assert json.loads(history)["comment"] == "请修改"

    def test_readonly_run_task_stops_at_plan_gate(self, server, monkeypatch):
        monkeypatch.setenv(ob.ENV_MCP_EXPOSURE, "readonly")
        captured = {}
        monkeypatch.setattr(server, "_check_repo_allowed", lambda repo: True)
        monkeypatch.setattr(server, "_spawn", lambda cmd: captured.update(cmd=list(cmd)) or MagicMock(pid=1))
        monkeypatch.setattr(server, "_read_agentgo_start", lambda proc: "task-20261213-000000-000-abcd")
        monkeypatch.setattr(server, "_start_activity_monitor", lambda proc, tid: None)
        _call(server, "run_task", {"repo": "/tmp/repo", "task": "x", "confirm_mode": "auto"})
        cmd = captured["cmd"]
        assert cmd[cmd.index("--confirm-mode") + 1] == "web", "请求的是 auto，实际停在 Plan 门"

    def test_exposure_does_not_follow_orca_switches(self, server, monkeypatch):
        """关掉整合不会把批准权放开：暴露面只看环境变量。"""
        monkeypatch.setattr(ob, "enabled", lambda config: True)
        server._enforce_exposure("review_task", {"action": "approve"})     # full：不拒
        monkeypatch.setenv(ob.ENV_MCP_EXPOSURE, "readonly")
        with pytest.raises(mcp_mod.MCPError):
            server._enforce_exposure("review_task", {"action": "approve"})

    def test_review_history_carries_origin_when_marked(self, server, monkeypatch):
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:mcp")
        _call(server, "review_task", {"task_id": "task-x", "action": "changes_requested"})
        record = json.loads((mcp_mod.AGENT_GO_DIR / "task-x" / "review_history.jsonl").read_text(encoding="utf-8"))
        assert record["origin"]["mode"] == "mcp" and record["origin"]["initiator"] == "orca:mcp"

    def test_review_history_has_no_origin_key_when_unmarked(self, server):
        _call(server, "review_task", {"task_id": "task-x", "action": "approve"})
        record = json.loads((mcp_mod.AGENT_GO_DIR / "task-x" / "review_history.jsonl").read_text(encoding="utf-8"))
        assert "origin" not in record

    def test_mcp_decision_clears_review_gate_when_enabled(self, server, monkeypatch):
        seen = []
        monkeypatch.setattr(ob, "on_review_decision", lambda *a, **k: seen.append(a))
        monkeypatch.setattr("agent_go.config.load_config", lambda config_path=None: {"orca": {"enabled": True}})
        _call(server, "review_task", {"task_id": "task-x", "action": "changes_requested"})
        assert seen == [(mcp_mod.AGENT_GO_DIR / "task-x", "task-x", "changes-requested", {"orca": {"enabled": True}})]

    def test_mcp_decision_does_not_touch_orca_when_disabled(self, server, monkeypatch):
        # 关闭判断在 on_review_decision 内部：这里盯住底层的留痕函数，它不该被碰到
        monkeypatch.setattr(ob, "_trace", lambda *a, **k: pytest.fail("整合关闭时不应留痕"))
        monkeypatch.setattr("agent_go.config.load_config", lambda config_path=None: {})
        assert _call(server, "review_task", {"task_id": "task-x", "action": "reject"})["result"]["decision"] == "reject"


# ═══════════════════════════════════════════════════════════════
# D4 第二道闸：CLI 批准
# ═══════════════════════════════════════════════════════════════


def _review_args(**overrides):
    base = dict(task_id="task-x", repo=None, yes=False, pr_ref="", approve=False, reject=False,
                changes_requested=False, comment_text="", deep=False)
    base.update(overrides)
    return SimpleNamespace(**base)


class TestCliApprovalGuard:
    def test_approve_refused_with_orca_marker(self, monkeypatch):
        from agent_go import cli
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:x")
        with patch.object(cli, "_show_task_review") as show, pytest.raises(SystemExit) as info:
            cli.cmd_review(_review_args(approve=True))
        assert info.value.code == EX_USAGE
        show.assert_not_called()

    def test_merge_refused_with_orca_marker(self, monkeypatch):
        from agent_go import cli
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:x")
        with patch.object(cli, "AGENT_GO_DIR", Path("/nonexistent")), pytest.raises(SystemExit) as info:
            cli.cmd_merge(SimpleNamespace(task_id="task-x", push=False, remote="origin"))
        assert info.value.code == EX_USAGE

    def test_rejection_still_allowed_with_orca_marker(self, monkeypatch):
        """D8：人在 Orca 里看完 diff，在自己的终端登记驳回——这不是批准。"""
        from agent_go import cli
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:x")
        with patch.object(cli, "_show_task_review") as show:
            cli.cmd_review(_review_args(changes_requested=True, comment_text="请修改"))
        show.assert_called_once()

    def test_unmarked_terminal_is_untouched(self, monkeypatch):
        from agent_go import cli
        with patch.object(cli, "_show_task_review") as show:
            cli.cmd_review(_review_args(approve=True))
        show.assert_called_once()


# ═══════════════════════════════════════════════════════════════
# D4 第三道闸：Web 台写操作
# ═══════════════════════════════════════════════════════════════


@pytest.fixture
def web(tmp_path, monkeypatch):
    base = tmp_path / "agent_go"
    base.mkdir()
    config_file = base / "config.json"
    config_file.write_text("{}", encoding="utf-8")
    for mod in (prof, cfg, ws):
        monkeypatch.setattr(mod, "AGENT_GO_DIR", base)
    for mod in (prof, cfg, ws):
        monkeypatch.setattr(mod, "CONFIG_PATH", config_file)
    task = base / WEB_TID
    task.mkdir()
    (task / "pending_confirmation.json").write_text('{"stage": "plan"}', encoding="utf-8")
    from http.server import ThreadingHTTPServer
    from agent_go.web_handler import WebHandler
    WebHandler._orca_lock_cache.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), WebHandler)
    server.admin_token = ""
    server.viewer_token = ""
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}", config_file=config_file,
                          cache=WebHandler._orca_lock_cache)
    server.shutdown()
    server.server_close()


def _request(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=dict({"Content-Type": "application/json"}, **(headers or {})))
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


class TestWebWriteLock:
    def test_disabled_console_stays_open(self, web):
        code, body = _request("POST", f"{web.url}/api/tasks/{WEB_TID}/confirm", {"stage": "plan", "decision": "Y"})
        assert code == 200 and body["status"] == "accepted"

    def test_enabled_console_refuses_writes_without_admin_token(self, web):
        web.config_file.write_text(json.dumps({"orca": {"enabled": True}}), encoding="utf-8")
        stamp = web.config_file.stat()
        os.utime(web.config_file, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        code, body = _request("POST", f"{web.url}/api/tasks/{WEB_TID}/confirm", {"stage": "plan", "decision": "Y"})
        assert code == 403 and "admin token" in body["error"]
        assert not (web.config_file.parent / WEB_TID / "confirmation_decision.json").exists(), "拒绝即不写决策文件"

    def test_reads_are_not_affected(self, web):
        web.config_file.write_text(json.dumps({"orca": {"inbound_enabled": True}}), encoding="utf-8")
        stamp = web.config_file.stat()
        os.utime(web.config_file, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        code, body = _request("GET", f"{web.url}/api/tasks")
        assert code == 200 and body["tasks"] == []


# ═══════════════════════════════════════════════════════════════
# D2：三个非停靠触发点接到同一个入口
# ═══════════════════════════════════════════════════════════════

OUTBOUND_ON = {"orca": {"enabled": True}}


class TestGateClearHooks:
    def test_resume_clears_failure_gates_when_enabled(self, home, tmp_path, monkeypatch):
        from agent_go import cli
        task_id = "task-gate"
        td = home / task_id
        td.mkdir()
        (td / "meta.json").write_text(json.dumps({
            "task_id": task_id, "task": "t", "repo": str(tmp_path / "repo"), "status": "VERIFICATION_FAILED",
            "subtasks": [{"id": "sub-1", "title": "步骤一"}],
            "results": [{"subtask_id": "sub-1", "status": "failed", "failure_reason": "x"}]}), encoding="utf-8")
        seen = []
        monkeypatch.setattr(ob, "on_resume", lambda *a, **k: seen.append(a))
        args = _build_parser().parse_args(["resume", task_id, "--yes"])
        with patch("agent_go.cli.load_config", return_value=OUTBOUND_ON), \
             patch("agent_go.cli.setup_logger", return_value=MagicMock()), \
             patch("agent_go.cli._run_pipeline"):
            cli.cmd_resume(args)
        assert seen == [(td, task_id, OUTBOUND_ON)]

    def test_resume_does_not_touch_orca_when_disabled(self, home, tmp_path, monkeypatch):
        from agent_go import cli
        task_id = "task-gate"
        td = home / task_id
        td.mkdir()
        (td / "meta.json").write_text(json.dumps({
            "task_id": task_id, "task": "t", "repo": str(tmp_path / "repo"), "status": "VERIFICATION_FAILED",
            "subtasks": [{"id": "sub-1", "title": "步骤一"}],
            "results": [{"subtask_id": "sub-1", "status": "failed"}]}), encoding="utf-8")
        monkeypatch.setattr(ob, "_trace", lambda *a, **k: pytest.fail("整合关闭时不应留痕"))
        args = _build_parser().parse_args(["resume", task_id, "--yes"])
        with patch("agent_go.cli.load_config", return_value={}), \
             patch("agent_go.cli.setup_logger", return_value=MagicMock()), \
             patch("agent_go.cli._run_pipeline"):
            cli.cmd_resume(args)

    @pytest.mark.parametrize("kwargs, decision", [
        ({"approve": True}, "approved"),
        ({"changes_requested": True}, "changes-requested"),
        ({"reject": True}, "rejected"),
    ])
    def test_review_decision_clears_review_gate(self, home, monkeypatch, kwargs, decision):
        from agent_go import cli
        td = home / "task-r"
        td.mkdir()
        (td / "meta.json").write_text(json.dumps({
            "task_id": "task-r", "task": "t", "repo": "/repo", "status": "DELIVERY_READY",
            "subtasks": [{"id": "sub-1", "title": "步骤一"}],
            "results": [{"subtask_id": "sub-1", "status": "completed"}]}), encoding="utf-8")
        seen = []
        monkeypatch.setattr(ob, "on_review_decision", lambda *a, **k: seen.append(a))
        with patch("agent_go.cli.load_config", return_value=OUTBOUND_ON), \
             patch.object(cli, "_build_quality_dashboard", return_value=""):
            cli._show_task_review("task-r", **kwargs)
        assert seen == [(td, "task-r", decision, OUTBOUND_ON)]
        assert json.loads((td / "review.json").read_text(encoding="utf-8"))["decision"] == decision

    def test_review_view_only_does_not_raise_a_gate_event(self, home, monkeypatch):
        from agent_go import cli
        (home / "task-r").mkdir()
        (home / "task-r" / "meta.json").write_text(json.dumps({"task_id": "task-r", "status": "DELIVERY_READY",
                                                                "subtasks": [], "results": []}), encoding="utf-8")
        monkeypatch.setattr(ob, "on_review_decision", lambda *a, **k: pytest.fail("只看不决策，不是门事件"))
        with patch("agent_go.cli.load_config", return_value=OUTBOUND_ON), \
             patch.object(cli, "_build_quality_dashboard", return_value=""):
            cli._show_task_review("task-r")


# ═══════════════════════════════════════════════════════════════
# §5.2 禁用态回归第 1 项：orca 可执行文件零调用
# ═══════════════════════════════════════════════════════════════


class TestDisabledStateSmoke:
    """三个开关全关时，四个通知事件与人工门只走既有通道，不调用 orca 可执行文件。

    用放在 PATH 最前面的替身 orca 记录调用。不替换 subprocess.run，
    所以不经过 subprocess 模块的调用也会被记下。
    """

    @pytest.fixture
    def orca_shim(self, tmp_path, monkeypatch):
        shim = tmp_path / "bin" / "orca"
        shim.parent.mkdir()
        shim.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$ORCA_SMOKE_LOG"\nexit 1\n', encoding="utf-8")
        shim.chmod(0o755)
        log = tmp_path / "orca-calls.log"
        monkeypatch.setenv("ORCA_SMOKE_LOG", str(log))
        monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ.get('PATH', '')}")
        return log

    @pytest.mark.parametrize("queue_on", [False, True])
    def test_notification_events_never_call_orca(self, orca_shim, tmp_path, monkeypatch, queue_on):
        import agent_go.effects as effects
        import agent_go.notify as notify
        from agent_go import events
        monkeypatch.setattr(effects, "AGENT_GO_DIR", tmp_path)
        task_dir = tmp_path / "task-a"
        task_dir.mkdir()
        config = {"behavior": {"notify_on_complete": False},
                  "orca": {"enabled": False, "inbound_enabled": False}}
        if queue_on:
            config["effects"] = {"enabled": True}
        meta = {"task_id": "task-a", "task": "t", "repo": "/repo", "status": "VERIFICATION_FAILED",
                "subtasks": [{"id": "sub-1", "title": "步骤一"}],
                "results": [{"subtask_id": "sub-1", "status": "failed", "failure_reason": "x"}]}
        results_map = {"sub-1": meta["results"][0]}
        context = {"meta": meta, "results_map": results_map, "task_dir": str(task_dir)}
        for event in ("on_complete", "on_failed", "on_blocked"):
            notify.notify_event(event, context, config)
        notify.notify_event("subtask_failed", dict(context, subtask=meta["subtasks"][0], result=meta["results"][0]),
                            config)
        notify.notify_event("on_gate", {"task_id": "task-a", "task_dir": str(task_dir), "repo": "/repo",
                                        "gate_kind": "plan", "phase": "raised", "gate_seq": 1}, config)
        # 人工门的各个触发点：关闭时要么拿到 None／空字典，要么是空操作
        assert ob.park_hook(task_dir, config, kind="plan") is None
        assert ob.park_kwargs(task_dir, config, kind="subtasks", total=2) == {}
        ob.on_pipeline_end(task_dir, meta, "on_failed", results_map.values(), config)
        ob.on_review_decision(task_dir, "task-a", "approved", config)
        ob.on_resume(task_dir, "task-a", config)
        assert ob.back_post_links(task_dir, config)["reason"] == "disabled"
        assert events.read_events(str(task_dir)) == []
        calls = orca_shim.read_text(encoding="utf-8") if orca_shim.exists() else ""
        assert calls == "", f"整合关闭时不应调用 orca：{calls}"

    def test_shim_itself_catches_a_real_call(self, orca_shim):
        """对照：替身确实在 PATH 上、确实会留下记录，否则上面那条断言是空的。"""
        with pytest.raises(ob.OrcaError):
            ob.card_id_for("/repo", None)
        assert orca_shim.read_text(encoding="utf-8").strip().endswith("--environment local --json")
