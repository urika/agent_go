"""Tests for agent_go MCP Server (mcp_server.py)."""

import io, json, os, sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agent_go.mcp_server as mcp_mod
from agent_go.mcp_server import MCPServer, MCPError, TOOLS


# ── Fixtures ──────────────────────────────────────────────────────

@pytest.fixture
def server(tmp_path):
    with patch.object(mcp_mod, "AGENT_GO_DIR", tmp_path):
        s = MCPServer()
        s._max_concurrent = 5
        yield s


# ── Tool schemas ──────────────────────────────────────────────────

class TestToolSchemas:
    def test_seven_tools(self):
        assert len(TOOLS) == 7
        names = [t["name"] for t in TOOLS]
        assert names == ["run_task", "resume_task", "inspect_task", "review_task",
                         "governance_task", "list_tasks", "cancel_task"]

    def test_list_tasks_schema(self):
        t = next(x for x in TOOLS if x["name"] == "list_tasks")
        assert t["annotations"]["readOnlyHint"] is True
        props = t["inputSchema"]["properties"]
        assert props["status"]["enum"] == ["running", "completed", "failed", "all"]
        assert props["limit"]["default"] == 20
        assert props["limit"]["maximum"] == 50

    def test_cancel_task_schema(self):
        t = next(x for x in TOOLS if x["name"] == "cancel_task")
        assert t["annotations"]["destructiveHint"] is True
        assert t["annotations"]["idempotentHint"] is True
        assert t["inputSchema"]["required"] == ["task_id"]

    def test_run_task_required_fields(self):
        t = next(x for x in TOOLS if x["name"] == "run_task")
        assert "repo" in t["inputSchema"]["required"]
        assert "task" in t["inputSchema"]["required"]
        props = t["inputSchema"]["properties"]
        assert props["repo"]["type"] == "string"
        assert props["task"]["type"] == "string"
        assert props["parallel"]["default"] == 1
        assert props["wait"]["default"] is False
        assert props["spec_path"]["type"] == "string"

    def test_resume_task_required(self):
        t = next(x for x in TOOLS if x["name"] == "resume_task")
        assert t["inputSchema"]["required"] == ["task_id"]

    def test_inspect_task_annotations(self):
        t = next(x for x in TOOLS if x["name"] == "inspect_task")
        assert t["annotations"]["readOnlyHint"] is True
        assert t["annotations"]["destructiveHint"] is False

    def test_review_task_action_enum(self):
        t = next(x for x in TOOLS if x["name"] == "review_task")
        assert set(t["inputSchema"]["properties"]["action"]["enum"]) == {
            "analyze", "approve", "reject", "changes_requested",
            # spec-to-test（ADR-012）：验收测试读 + Plan 门人审回执（不新增工具，扩既有审批工具）
            "acceptance", "acceptance_review",
        }

    def test_run_task_acceptance_params(self):
        t = next(x for x in TOOLS if x["name"] == "run_task")
        props = t["inputSchema"]["properties"]
        assert props["accept_tests"]["default"] is False
        assert props["confirm_mode"]["enum"] == ["auto", "web"]

    def test_acceptance_resource_registered(self):
        from agent_go.mcp_server import RESOURCES
        uris = [r["uri"] for r in RESOURCES]
        assert "agent_go://tasks/{task_id}/acceptance" in uris
        # URI 解析须放行该 resource（否则 resources/read 报 invalid）
        srv = MCPServer()
        assert srv._parse_resource_uri("agent_go://tasks/task-20261005-000000-000-abcd/acceptance") == (
            "acceptance", "task-20261005-000000-000-abcd")

    def test_all_tools_have_annotations(self):
        for t in TOOLS:
            assert "annotations" in t
            assert "title" in t["annotations"]
            assert t["annotations"]["readOnlyHint"] in (True, False)


# ── Repo allowlist ────────────────────────────────────────────────

class TestRepoAllowlist:
    def test_default_allows_cwd(self, server):
        cwd = os.getcwd()
        assert server._check_repo_allowed(cwd) is True
        assert server._check_repo_allowed(cwd + "/subdir") is True

    def test_custom_glob_pattern(self, server, tmp_path):
        base = str(tmp_path)
        out = str(tmp_path.parent / "outside")
        server._allowed_repos = [base + "/*"]
        assert server._check_repo_allowed(base + "/proj") is True
        assert server._check_repo_allowed(base + "/proj/sub") is True
        assert server._check_repo_allowed(out) is False

    def test_multiple_patterns(self, server, tmp_path):
        a = str(tmp_path / "a")
        b = str(tmp_path / "b")
        c = str(tmp_path / "c")
        server._allowed_repos = [a + "/*", b + "/*"]
        assert server._check_repo_allowed(a + "/proj") is True
        assert server._check_repo_allowed(b + "/proj") is True
        assert server._check_repo_allowed(c + "/proj") is False

    def test_repo_is_base_dir(self, server, tmp_path):
        d = str(tmp_path)
        server._allowed_repos = [d + "/*"]
        assert server._check_repo_allowed(d) is True


# ── Error model ───────────────────────────────────────────────────

class TestErrorModel:
    def test_mcp_error(self):
        e = MCPError("AGENT_GO_TASK_NOT_FOUND", "任务不存在: task-xxx", retryable=False)
        assert e.code == "AGENT_GO_TASK_NOT_FOUND"
        assert e.retryable is False

    def test_mcp_error_retryable(self):
        e = MCPError("AGENT_GO_TIMEOUT", "超时", retryable=True)
        assert e.retryable is True

    def test_mcp_error_with_fix(self):
        e = MCPError("AGENT_GO_TASK_NOT_FOUND", "任务不存在: task-xxx",
                     fix={"tool": "list_tasks", "params": {"status": "all"}})
        d = e.to_dict()
        assert d["fix"]["tool"] == "list_tasks"
        assert d["retryable"] is False

    def test_mcp_error_with_context(self):
        e = MCPError("AGENT_GO_TASK_FAILED", "任务失败", context={"failed_subtasks": ["sub-2"]})
        assert e.to_dict()["context"]["failed_subtasks"] == ["sub-2"]

    def test_error_template_task_not_found(self):
        tpl = mcp_mod._error_template("AGENT_GO_TASK_NOT_FOUND", "task-abc")
        assert tpl["fix"]["tool"] == "list_tasks"
        assert tpl["retryable"] is False

    def test_error_template_fills_task_id(self):
        tpl = mcp_mod._error_template("AGENT_GO_TASK_RUNNING", "task-xyz")
        assert tpl["fix"]["params"]["task_id"] == "task-xyz"

    def test_error_template_unknown_code(self):
        tpl = mcp_mod._error_template("UNKNOWN_CODE")
        assert tpl["message"] == ""


# ── Resources / Prompts 原语 ──────────────────────────────────────

class TestResourcesPrompts:
    def test_resources_list(self, server):
        r = server._handle_resources_list()
        assert len(r["resources"]) == 8
        uris = [x["uri"] for x in r["resources"]]
        assert "agent_go://tasks/{task_id}/summary" in uris
        assert "agent_go://tasks/{task_id}/log/recent" in uris
        assert "agent_go://tasks/{task_id}/acceptance" in uris
        assert "agent_go://tasks/{task_id}/trajectory" in uris

    def test_prompts_list(self, server):
        r = server._handle_prompts_list()
        names = [p["name"] for p in r["prompts"]]
        assert names == ["diagnose_failure", "review_and_decide", "resume_or_restart"]

    def test_prompts_get_diagnose(self, server):
        r = server._handle_prompts_get("diagnose_failure", {"task_id": "task-abc"})
        assert "task-abc" in r["messages"][0]["content"]

    def test_prompts_get_unknown(self, server, capsys):
        server._dispatch_tool("nope", {}, None, 1)  # unrelated, just warm capsys
        try:
            server._handle_prompts_get("nope", {})
            assert False, "should raise"
        except mcp_mod.MCPError as e:
            assert e.code == "AGENT_GO_PROMPT_NOT_FOUND"

    def test_resource_uri_parse(self, server):
        assert server._parse_resource_uri("agent_go://tasks/list") == ("list", None)
        assert server._parse_resource_uri("agent_go://tasks/task-1/summary") == ("summary", "task-1")
        assert server._parse_resource_uri("agent_go://tasks/task-1/log/recent") == ("log/recent", "task-1")
        assert server._parse_resource_uri("agent_go://tasks/task-1/plan") == ("plan", "task-1")
        assert server._parse_resource_uri("http://evil/x") is None
        assert server._parse_resource_uri("agent_go://tasks/task-1/bogus") is None

    def test_resources_read_summary(self, server, tmp_path):
        task_id = "task-res-summary"
        td = tmp_path / task_id
        td.mkdir()
        (td / "meta.json").write_text(json.dumps({
            "task_id": task_id, "status": "completed", "task": "测试", "repo": "/tmp/repo",
            "subtasks": [{"id": "s1"}],
            "results": [{"subtask_id": "s1", "status": "completed", "duration_sec": 5}]
        }), encoding="utf-8")
        with patch.object(server, "_aggregate_cost", return_value=0.1):
            r = server._handle_resources_read(f"agent_go://tasks/{task_id}/summary")
        import json as _j
        data = _j.loads(r["contents"][0]["text"])
        assert data["status"] == "completed"
        assert data["progress"]["completed"] == 1
        assert data["cost_usd"] == 0.1

    def test_resources_read_log(self, server, tmp_path):
        task_id = "task-res-log"
        td = tmp_path / task_id
        td.mkdir()
        (td / "meta.json").write_text(json.dumps({"status": "running"}), encoding="utf-8")
        (td / "execution.log").write_text("\n".join(f"l{i}" for i in range(100)), encoding="utf-8")
        r = server._handle_resources_read(f"agent_go://tasks/{task_id}/log/recent")
        assert r["contents"][0]["mimeType"] == "text/plain"
        assert "l99" in r["contents"][0]["text"]

    def test_resources_read_missing_task(self, server, capsys):
        try:
            server._handle_resources_read("agent_go://tasks/task-nope/summary")
            assert False, "should raise"
        except mcp_mod.MCPError as e:
            assert e.code == "AGENT_GO_TASK_NOT_FOUND"
            assert e.fix is not None

    def test_resources_read_invalid_uri(self, server):
        try:
            server._handle_resources_read("bad-uri")
            assert False, "should raise"
        except mcp_mod.MCPError as e:
            assert e.code == "AGENT_GO_RESOURCE_INVALID"

    def test_resources_read_trajectory_with_files(self, server, tmp_path):
        task_id = "task-res-traj"
        td = tmp_path / task_id
        td.mkdir()
        traj = td / "trajectory"
        traj.mkdir()
        (traj / "b_second.jsonl").write_text('{"step": 1}\nnot-json-bad-line\n{"step": 2}\n', encoding="utf-8")
        (traj / "a_first.jsonl").write_text('{"step": 0}\n', encoding="utf-8")
        r = server._handle_resources_read(f"agent_go://tasks/{task_id}/trajectory")
        text = r["contents"][0]["text"]
        assert r["contents"][0]["mimeType"] == "text/plain"
        # 按文件名排序，a 在 b 前；含来源文件名分隔行
        assert text.index("# --- trajectory/a_first.jsonl ---") < text.index("# --- trajectory/b_second.jsonl ---")
        # 坏行被跳过，合法行保留
        assert '"step": 0' in text and '"step": 2' in text
        assert "not-json-bad-line" not in text

    def test_resources_read_trajectory_no_dir(self, server, tmp_path):
        task_id = "task-res-traj-empty"
        td = tmp_path / task_id
        td.mkdir()
        r = server._handle_resources_read(f"agent_go://tasks/{task_id}/trajectory")
        assert "无轨迹数据" in r["contents"][0]["text"]


# ── JSON-RPC protocol ─────────────────────────────────────────────

class TestProtocol:
    def test_send(self, server, capsys):
        server._send({"jsonrpc": "2.0", "id": 1, "result": "ok"})
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"jsonrpc": "2.0", "id": 1, "result": "ok"}

    def test_result(self, server, capsys):
        server._result(42, {"hello": "world"})
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"jsonrpc": "2.0", "id": 42, "result": {"hello": "world"}}

    def test_error(self, server, capsys):
        server._error(1, -32000, "Bad thing", {"detail": "x"})
        captured = capsys.readouterr()
        resp = json.loads(captured.out)
        assert resp["error"]["code"] == -32000
        assert resp["error"]["data"]["detail"] == "x"

    def test_notify(self, server, capsys):
        server._notify("notifications/progress", {"progress": 1, "total": 4})
        captured = capsys.readouterr()
        n = json.loads(captured.out)
        assert n["method"] == "notifications/progress"
        assert n["params"]["progress"] == 1


# ── Tool dispatch ─────────────────────────────────────────────────

class TestDispatch:
    def test_unknown_tool(self, server, capsys):
        server._dispatch_tool("nope", {}, None, 1)
        captured = capsys.readouterr()
        resp = json.loads(captured.out)
        assert resp["error"]["code"] == -32602

    def test_inspect_nonexistent_task(self, server, capsys):
        server._dispatch_tool("inspect_task", {"task_id": "task-nonexistent"}, None, 1)
        captured = capsys.readouterr()
        resp = json.loads(captured.out)
        assert resp["error"]["code"] == -32000
        assert resp["error"]["data"]["error"]["code"] == "AGENT_GO_TASK_NOT_FOUND"

    def test_run_task_repo_not_allowed(self, server, capsys):
        server._allowed_repos = ["/allowed/*"]
        server._dispatch_tool("run_task", {"repo": "/evil/path", "task": "do stuff"}, None, 1)
        captured = capsys.readouterr()
        resp = json.loads(captured.out)
        assert resp["error"]["code"] == -32000
        assert resp["error"]["data"]["error"]["code"] == "AGENT_GO_REPO_INVALID"

    def test_resume_nonexistent_task(self, server, capsys):
        server._dispatch_tool("resume_task", {"task_id": "task-nonexistent"}, None, 1)
        captured = capsys.readouterr()
        resp = json.loads(captured.out)
        assert resp["error"]["data"]["error"]["code"] == "AGENT_GO_TASK_NOT_FOUND"

    def test_review_nonexistent_task(self, server, capsys):
        server._dispatch_tool("review_task", {"task_id": "task-nonexistent", "action": "analyze"}, None, 1)
        captured = capsys.readouterr()
        resp = json.loads(captured.out)
        assert resp["error"]["data"]["error"]["code"] == "AGENT_GO_TASK_NOT_FOUND"


# ── List / Cancel tasks ───────────────────────────────────────────

class TestListCancelTasks:
    def _mk_task(self, tmp_path, task_id, status):
        td = tmp_path / task_id
        td.mkdir(exist_ok=True)
        (td / "meta.json").write_text(json.dumps({
            "task_id": task_id, "task": f"任务{task_id}", "repo": "/tmp/r",
            "status": status, "subtasks": [{"id": "s1"}],
            "results": [{"subtask_id": "s1", "status": "completed", "duration_sec": 1}]
        }), encoding="utf-8")
        return td

    def test_list_tasks_all(self, server, tmp_path):
        self._mk_task(tmp_path, "task-a", "completed")
        self._mk_task(tmp_path, "task-b", "failed")
        r = server._tool_list_tasks({"status": "all"})
        assert r["total"] == 2
        statuses = {t["status"] for t in r["tasks"]}
        assert statuses == {"completed", "failed"}

    def test_list_tasks_filter(self, server, tmp_path):
        self._mk_task(tmp_path, "task-a", "completed")
        self._mk_task(tmp_path, "task-b", "failed")
        r = server._tool_list_tasks({"status": "failed"})
        assert r["total"] == 1
        assert r["tasks"][0]["task_id"] == "task-b"

    def test_list_tasks_pagination(self, server, tmp_path):
        for i in range(5):
            self._mk_task(tmp_path, f"task-{i}", "completed")
        r = server._tool_list_tasks({"limit": 2, "offset": 0})
        assert len(r["tasks"]) == 2
        assert r["has_more"] is True
        r2 = server._tool_list_tasks({"limit": 2, "offset": 4})
        assert len(r2["tasks"]) == 1
        assert r2["has_more"] is False

    def test_cancel_task_running(self, server, tmp_path):
        task_id = "task-cancel"
        td = self._mk_task(tmp_path, task_id, "running")
        proc = MagicMock()
        proc.poll.return_value = None
        server._running[task_id] = proc
        r = server._tool_cancel_task({"task_id": task_id})
        assert r["cancelled"] is True
        assert r["status"] == "cancelled"
        proc.terminate.assert_called_once()
        # meta.json 已标记
        meta = json.loads((td / "meta.json").read_text(encoding="utf-8"))
        assert meta["status"] == "cancelled"
        assert "cancelled_at" in meta

    def test_cancel_task_not_running(self, server, tmp_path):
        task_id = "task-done"
        self._mk_task(tmp_path, task_id, "completed")
        r = server._tool_cancel_task({"task_id": task_id})
        assert r["cancelled"] is False

    def test_cancel_task_nonexistent(self, server, capsys):
        try:
            server._tool_cancel_task({"task_id": "task-nope"})
            assert False, "should raise"
        except mcp_mod.MCPError as e:
            assert e.code == "AGENT_GO_TASK_NOT_FOUND"
            assert e.fix["tool"] == "list_tasks"


# ── Inspect task with synthetic data ──────────────────────────────

class TestInspectTask:
    def _setup(self, tmp_path, task_id, meta, sub_dirs=None):
        """Create a synthetic task in AGENT_GO_DIR. Server's AGENT_GO_DIR = tmp_path via fixture."""
        td = tmp_path / task_id
        td.mkdir(parents=True)
        (td / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        if sub_dirs:
            for d in sub_dirs:
                (td / d).mkdir(parents=True, exist_ok=True)
        return td

    def test_inspect_with_meta(self, server, tmp_path):
        task_id = "task-test-inspect"
        self._setup(tmp_path, task_id, {
            "task_id": task_id, "task": "测试任务", "repo": "/tmp/repo",
            "status": "completed",
            "subtasks": [{"id": "sub-1", "title": "步骤一"}],
            "results": [{"subtask_id": "sub-1", "title": "步骤一",
                         "status": "completed", "duration_sec": 12,
                         "verify_ok": True, "retry_count": 0,
                         "change_stats": {"files_changed": 2, "insertions": 10, "deletions": 3}}]
        })
        result = server._tool_inspect({"task_id": task_id})
        assert result["task_id"] == task_id
        assert result["status"] == "completed"
        assert result["progress"]["total"] == 1
        assert result["progress"]["completed"] == 1
        assert len(result["subtasks"]) == 1
        assert result["subtasks"][0]["changes"]["files"] == 2

    def test_inspect_with_logs(self, server, tmp_path):
        task_id = "task-test-logs"
        td = self._setup(tmp_path, task_id, {"task_id": task_id, "status": "running", "subtasks": [], "results": []})
        log = "\n".join(f"line {i}" for i in range(100))
        (td / "execution.log").write_text(log, encoding="utf-8")
        result = server._tool_inspect({"task_id": task_id, "include_log_tail": True, "log_lines": 10})
        assert len(result["log_tail"]) == 10
        assert result["log_tail"][0] == "line 90"

    def test_inspect_with_preserved(self, server, tmp_path):
        task_id = "task-test-preserved"
        self._setup(tmp_path, task_id, {
            "task_id": task_id, "status": "failed",
            "subtasks": [{"id": "sub-1"}, {"id": "sub-2"}],
            "results": [
                {"subtask_id": "sub-1", "status": "completed"},
                {"subtask_id": "sub-2", "status": "failed", "failure_reason": "编译错误"}
            ]
        }, sub_dirs=["sub-2"])
        result = server._tool_inspect({"task_id": task_id})
        preserved = result["preserved_worktrees"]
        assert len(preserved) == 1
        assert preserved[0]["id"] == "sub-2"
        assert preserved[0]["failure_reason"] == "编译错误"


# ── Governance report (M1.4) ─────────────────────────────────────

class TestGovernanceTask:
    def _setup(self, tmp_path, task_id, meta):
        td = tmp_path / task_id
        td.mkdir(parents=True)
        (td / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        return td

    def test_governance_report(self, server, tmp_path):
        task_id = "task-gov-mcp"
        self._setup(tmp_path, task_id, {
            "task_id": task_id, "task": "测试", "status": "completed",
            "subtasks": [{
                "id": "sub-1", "title": "实现",
                "requirement_ids": ["REQ-001"], "acceptance_criteria_ids": ["AC-001"],
                "verification": "pytest", "verification_results": [{"passed": True}],
            }],
            "plan_quality": {"requirement_ids": ["REQ-001"]},
            "delivery_branch": "agent_go/task-gov-mcp/delivery",
            "accepted_delivery": True,
        })
        result = server._tool_governance({"task_id": task_id})
        assert result["task_id"] == task_id
        assert "traceability_matrix" in result
        assert result["traceability_matrix"]["delivery"]["accepted_delivery"] is True
        assert result["architecture_compliance"]["reviewed"] is False
        assert result["assessment"]["status"] == "complete"

    def test_governance_missing_task(self, server, tmp_path):
        with pytest.raises(Exception):
            server._tool_governance({"task_id": "task-missing"})


# ── Cost aggregation ──────────────────────────────────────────────

class TestCostAggregation:
    def test_no_metering(self, server, tmp_path):
        assert server._aggregate_cost(tmp_path) == 0.0

    def test_sum_cost(self, server, tmp_path):
        metering = tmp_path / "metering.jsonl"
        metering.write_text(
            '{"role":"planner","cost_usd":0.05}\n{"role":"worker","cost_usd":0.12}\n{"latency_ms":100}\n',
            encoding="utf-8"
        )
        assert server._aggregate_cost(tmp_path) == 0.17

    def test_handles_bad_lines(self, server, tmp_path):
        metering = tmp_path / "metering.jsonl"
        metering.write_text(
            '{"role":"planner","cost_usd":0.05}\nnot-json\n{"role":"worker","cost_usd":0.10}\n',
            encoding="utf-8"
        )
        assert server._aggregate_cost(tmp_path) == 0.15

    def test_empty_file(self, server, tmp_path):
        (tmp_path / "metering.jsonl").write_text("", encoding="utf-8")
        assert server._aggregate_cost(tmp_path) == 0.0


# ── Wait/events loop ──────────────────────────────────────────────

class TestWaitEvents:
    """Test _wait_with_events: reads --json event stream + polls meta.json."""

    def _mock_proc(self, exited: bool = False, returncode: int = 0):
        proc = MagicMock()
        proc.stdout = io.StringIO()
        if exited:
            proc.poll.return_value = returncode
        else:
            proc.poll.return_value = None
        return proc

    def test_completed_immediately(self, server, tmp_path):
        task_id = "task-test-events"
        td = tmp_path / task_id
        td.mkdir()
        meta = {"task_id": task_id, "status": "completed", "subtasks": [], "results": []}
        (td / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        proc = self._mock_proc(exited=True)
        with patch.object(server, "_aggregate_cost", return_value=0.42):
            result = server._wait_with_events(proc, task_id, 10)
        assert result["status"] == "completed"
        assert result["cost_usd"] == 0.42

    def test_timeout_returns_snapshot(self, server, tmp_path):
        task_id = "task-test-timeout"
        td = tmp_path / task_id
        td.mkdir()
        meta = {"task_id": task_id, "status": "running", "subtasks": [], "results": []}
        (td / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        proc = self._mock_proc(exited=False)
        with patch.object(server, "_aggregate_cost", return_value=0.0):
            result = server._wait_with_events(proc, task_id, 0.5)
        assert result["status"] == "running"
        assert "timeout_hint" in result

    def test_progress_notification(self, server, tmp_path):
        task_id = "task-test-progress"
        td = tmp_path / task_id
        td.mkdir()
        meta = {
            "task_id": task_id, "status": "running",
            "subtasks": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}, {"id": "s4"}],
            "results": [
                {"subtask_id": "s1", "status": "completed", "duration_sec": 10},
                {"subtask_id": "s2", "status": "completed", "duration_sec": 15},
            ]
        }
        (td / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        proc = self._mock_proc(exited=False)
        notifications = []
        original = server._send
        def track(msg):
            if msg.get("method") == "notifications/progress":
                notifications.append(msg["params"])
            original(msg)
        server._send = track
        with patch.object(server, "_aggregate_cost", return_value=0.0):
            result = server._wait_with_events(proc, task_id, 0.5, token="abc123")
        assert any(n.get("progressToken") == "abc123" for n in notifications)

    def test_event_stream_updates_activity(self, server, tmp_path):
        """Verify lifecycle events from stdout update progress message."""
        task_id = "task-test-stream"
        td = tmp_path / task_id
        td.mkdir()
        meta = {"task_id": task_id, "status": "running",
                "subtasks": [{"id": "s1"}, {"id": "s2"}], "results": []}
        (td / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

        ev_subtask_start = json.dumps({
            "event": "subtask_start", "level": "event",
            "ts": "2026-07-27T12:00:00",
            "data": {"data": {"sub_id": "s1", "title": "Step one"}}
        }) + "\n"
        ev_subtask_done = json.dumps({
            "event": "subtask_complete", "level": "event",
            "ts": "2026-07-27T12:00:05",
            "data": {"data": {"sub_id": "s1", "status": "completed"}}
        }) + "\n"

        proc = MagicMock()
        proc.stdout = io.StringIO(ev_subtask_start + ev_subtask_done)
        proc.poll.return_value = 0

        notifications = []
        original = server._send
        def track(msg):
            if msg.get("method") == "notifications/progress":
                notifications.append(msg["params"])
            original(msg)
        server._send = track

        with patch.object(server, "_aggregate_cost", return_value=0.0):
            result = server._wait_with_events(proc, task_id, 5, token="tok1")

        progress_messages = [n.get("message", "") for n in notifications]
        assert any("Executing s1" in m for m in progress_messages) or \
               any("Completed s1" in m for m in progress_messages)


# ── Thread-safety (concurrent tasks) ──────────────────────────────

class TestConcurrency:
    def test_capacity_limit(self, server):
        server._max_concurrent = 2
        server._running["task-a"] = MagicMock()
        server._running["task-b"] = MagicMock()
        with server._lock:
            assert len(server._running) >= server._max_concurrent

    def test_lock_held(self, server):
        with server._lock:
            server._running["x"] = "test"
        assert server._running["x"] == "test"


# ── Build completed ───────────────────────────────────────────────

class TestBuildCompleted:
    def test_empty(self, server):
        r = server._build_completed("task-x", {})
        assert r["task_id"] == "task-x"
        assert r["status"] == "unknown"
        assert r["cost_usd"] == 0.0

    def test_with_results(self, server):
        meta = {
            "status": "completed",
            "subtasks": [{"id": "s1"}],
            "results": [{"subtask_id": "s1", "status": "completed", "duration_sec": 5,
                         "verify_ok": True, "retry_count": 1,
                         "change_stats": {"files_changed": 1, "insertions": 5, "deletions": 0}}]
        }
        r = server._build_completed("task-y", meta)
        assert r["status"] == "completed"
        assert r["duration_sec"] == 5
        assert r["results"][0]["changes"]["files"] == 1

    def test_timed_out_snapshot(self, server):
        meta = {"status": "running"}
        r = server._build_completed("task-z", meta, timed_out=True)
        assert r["status"] == "running"
        assert "timeout_hint" in r


# ── Agent_go subprocess ───────────────────────────────────────────

class TestSubprocess:
    def test_argv_build(self, server):
        argv = server._argv("run", "/repo", "task desc", "--parallel", "3")
        assert "-m" in argv
        assert "agent_go" in argv
        assert "--yes" in argv
        assert "--json" in argv
        assert argv[3] == "--json"  # 顶层 flag 前置（argparse 不接受子命令后的顶层参数）
        assert argv[4] == "run"
        assert argv[5] == "/repo"
        assert argv[6] == "task desc"
        assert argv[7] == "--parallel"
        assert argv[8] == "3"

    def test_argv_resume(self, server):
        argv = server._argv("resume", "task-abc")
        assert argv[3] == "--json"
        assert argv[4] == "resume"
        assert argv[5] == "task-abc"

    def test_parse_jsonl_last(self, server):
        text = '{"a":1}\n{"b":2}\nnot-json\n{"c":3}\n'
        assert server._parse_jsonl_last(text) == {"c": 3}

    def test_parse_jsonl_last_empty(self, server):
        assert server._parse_jsonl_last("") is None
        assert server._parse_jsonl_last("not-json") is None


# ── spec-to-test（ADR-012）：验收测试 MCP 面 ────────────────────────

class TestAcceptanceMcpSurface:
    """Resource 只读视图 + review_task(acceptance/acceptance_review) + run_task 参数。"""

    @staticmethod
    def _mk_frozen_task(tmp_path, task_id="task-20261005-000000-000-abcd"):
        import logging

        from agent_go import spec_test
        td = tmp_path / task_id
        td.mkdir()
        logger = logging.getLogger("mcp-acc-test")
        draft = {
            "files": [{"path": "test_acc.py", "content": "def test_ok():\n    assert 0\n"}],
            "commands": ["pytest tests/acceptance/test_acc.py -q"],
            "notes": "n", "model": "m",
        }
        spec_test.save_draft(td, draft, logger, reason="drafted")
        reviewed = json.loads(json.dumps(draft))
        reviewed["files"][0]["content"] = "def test_ok():\n    assert True\n"
        spec_test.freeze(td, reviewed, reviewed=True, logger=logger,
                         frozen_dir="tests/acceptance", review_edits=1, review_channel="mcp")
        (td / "meta.json").write_text(json.dumps({
            "task_id": task_id, "status": "VERIFICATION_FAILED", "task": "t", "repo": "/tmp/repo",
            "subtasks": [], "results": [{"subtask_id": "sub-1", "verification_results": [
                {"type": "acceptance", "command": "pytest tests/acceptance/test_acc.py -q",
                 "exit_code": 0, "attempt": 1},
                {"type": "acceptance_restore", "attempt": 2,
                 "restored": ["tests/acceptance/test_acc.py"]},
            ]}],
            "acceptance": {"enabled": True, "frozen": True, "reviewed": True},
        }), encoding="utf-8")
        return td, task_id

    def test_resource_read_acceptance(self, server, tmp_path):
        _td, task_id = self._mk_frozen_task(tmp_path)
        r = server._handle_resources_read(f"agent_go://tasks/{task_id}/acceptance")
        data = json.loads(r["contents"][0]["text"])
        assert data["enabled"] is True
        assert data["manifest"]["review_channel"] == "mcp"
        assert data["files"][0]["edited"] is True, "冻结件与原始草稿不同 → 应标人审编辑过"
        assert data["adoption"] == 0.0
        assert {x["type"] for x in data["runtime"]} == {"acceptance", "acceptance_restore"}

    def test_review_task_acceptance_read(self, server, tmp_path):
        _td, task_id = self._mk_frozen_task(tmp_path)
        r = server._tool_review({"task_id": task_id, "action": "acceptance"})
        assert r["task_id"] == task_id and r["manifest"]["reviewed"] is True

    def test_acceptance_review_requires_pending(self, server, tmp_path):
        _td, task_id = self._mk_frozen_task(tmp_path)
        with pytest.raises(MCPError) as ei:
            server._tool_review({"task_id": task_id, "action": "acceptance_review",
                                 "acceptance_decision": "approved"})
        assert ei.value.code == "AGENT_GO_ACCEPTANCE_NO_PENDING"
        assert ei.value.retryable is True

    def test_acceptance_review_rejects_bad_stage(self, server, tmp_path):
        td, task_id = self._mk_frozen_task(tmp_path)
        (td / "pending_confirmation.json").write_text(
            json.dumps({"stage": "subtasks", "payload": {}, "ts": "", "timeout_sec": 600}), encoding="utf-8")
        with pytest.raises(MCPError) as ei:
            server._tool_review({"task_id": task_id, "action": "acceptance_review"})
        assert ei.value.code == "AGENT_GO_ACCEPTANCE_STAGE"

    def test_acceptance_review_invalid_files_rejected(self, server, tmp_path):
        td, task_id = self._mk_frozen_task(tmp_path)
        (td / "pending_confirmation.json").write_text(
            json.dumps({"stage": "plan", "payload": {}, "ts": "", "timeout_sec": 600}), encoding="utf-8")
        with pytest.raises(MCPError) as ei:
            server._tool_review({"task_id": task_id, "action": "acceptance_review",
                                 "acceptance_decision": "approved",
                                 "files": [{"path": "../../evil.py", "content": "x"}]})
        assert ei.value.code == "AGENT_GO_ACCEPTANCE_INVALID"
        assert not (td / "confirmation_decision.json").exists(), "非法回执不得落盘"

    def test_acceptance_review_writes_decision(self, server, tmp_path):
        td, task_id = self._mk_frozen_task(tmp_path)
        (td / "pending_confirmation.json").write_text(
            json.dumps({"stage": "plan", "payload": {}, "ts": "", "timeout_sec": 600}), encoding="utf-8")
        r = server._tool_review({
            "task_id": task_id, "action": "acceptance_review",
            "acceptance_decision": "approved", "edits": 1,
            "files": [{"path": "test_acc.py", "content": "def test_ok():\n    assert True\n"}],
            "plan_decision": "Y",
        })
        assert r["decision"] == "Y" and r["acceptance"]["decision"] == "approved"
        wt = (td / "confirmation_decision.json").read_text(encoding="utf-8")
        data = json.loads(wt)
        assert data["stage"] == "plan" and data["acceptance"]["files"][0]["path"] == "test_acc.py"

    def test_run_task_appends_acceptance_flags(self, server, monkeypatch):
        from unittest.mock import MagicMock
        captured = {}

        monkeypatch.setattr(server, "_check_repo_allowed", lambda repo: True)

        def _fake_spawn(cmd):
            captured["cmd"] = list(cmd)
            proc = MagicMock()
            proc.pid = 123
            return proc

        monkeypatch.setattr(server, "_spawn", _fake_spawn)
        monkeypatch.setattr(server, "_read_agentgo_start", lambda proc: "task-20261005-000000-000-abcd")
        monkeypatch.setattr(server, "_start_activity_monitor", lambda proc, tid: None)
        server._tool_run_task({"repo": "/tmp/repo", "task": "x",
                               "accept_tests": True, "confirm_mode": "web"}, token="")
        cmd = captured["cmd"]
        assert "--accept-tests" in cmd and cmd[cmd.index("--confirm-mode") + 1] == "web"
        # --yes 仍随 _argv 基座携带（交互确认全跳过）；--json 保持顶层前置
        assert "--yes" in cmd and cmd[3] == "--json"

    def test_run_task_appends_spec_path(self, server, tmp_path, monkeypatch):
        from unittest.mock import MagicMock

        spec = tmp_path / "task.md"
        spec.write_text("spec_mode: off\n", encoding="utf-8")
        captured = {}
        monkeypatch.setattr(server, "_check_repo_allowed", lambda repo: True)

        def _fake_spawn(cmd):
            captured["cmd"] = list(cmd)
            proc = MagicMock()
            proc.pid = 1
            return proc

        monkeypatch.setattr(server, "_spawn", _fake_spawn)
        monkeypatch.setattr(server, "_read_agentgo_start",
                            lambda proc: "task-20261120-000000-000-abcd")
        monkeypatch.setattr(server, "_start_activity_monitor", lambda proc, tid: None)
        server._tool_run_task({"repo": "/tmp/repo", "task": "x",
                               "spec_path": str(spec)}, token="")
        cmd = captured["cmd"]
        assert cmd[cmd.index("--spec") + 1] == str(spec)

    def test_run_task_rejects_missing_spec(self, server, monkeypatch):
        monkeypatch.setattr(server, "_check_repo_allowed", lambda repo: True)
        with pytest.raises(MCPError) as exc:
            server._tool_run_task({"repo": "/tmp/repo", "task": "x",
                                   "spec_path": "/definitely/missing.md"}, token="")
        assert exc.value.code == "AGENT_GO_SPEC_INVALID"

    def test_acceptance_review_policy_deny(self, server, tmp_path, monkeypatch):
        """spec_test.mcp_review=deny ⇒ 拒绝代审（只允许 CLI/web 人工通道），且不落盘。"""
        td, task_id = self._mk_frozen_task(tmp_path)
        (td / "pending_confirmation.json").write_text(
            json.dumps({"stage": "plan", "payload": {}, "ts": "", "timeout_sec": 600}), encoding="utf-8")
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(json.dumps({"spec_test": {"mcp_review": "deny"}}), encoding="utf-8")
        import agent_go.config as _cfg_mod
        monkeypatch.setattr(_cfg_mod, "CONFIG_PATH", cfg_path)
        # 隔离环境中的 AGENT_GO_PROFILE：否则 load_config 会绕过 CONFIG_PATH 读真实 profile 配置
        monkeypatch.delenv("AGENT_GO_PROFILE", raising=False)
        with pytest.raises(MCPError) as ei:
            server._tool_review({"task_id": task_id, "action": "acceptance_review",
                                 "acceptance_decision": "approved"}, token="tok")
        assert ei.value.code == "AGENT_GO_ACCEPTANCE_POLICY"
        assert not (td / "confirmation_decision.json").exists()

    def test_acceptance_review_records_actor(self, server, tmp_path):
        """身份留痕：token 哈希前 8 位，不落明文。"""
        td, task_id = self._mk_frozen_task(tmp_path)
        (td / "pending_confirmation.json").write_text(
            json.dumps({"stage": "plan", "payload": {}, "ts": "", "timeout_sec": 600}), encoding="utf-8")
        server._tool_review({"task_id": task_id, "action": "acceptance_review",
                             "acceptance_decision": "skipped"}, token="secret-token")
        data = json.loads((td / "confirmation_decision.json").read_text(encoding="utf-8"))
        import hashlib as _hl
        assert data["review_actor"] == "mcp:" + _hl.sha256(b"secret-token").hexdigest()[:8]
        assert "secret-token" not in json.dumps(data)
