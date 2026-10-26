"""测试 responsibility_registry.py — ENT-2 责任注册表首切片（ADR-017）。

覆盖：
  1. build_registry_entry 四元组 + 上下文（ts / contract="v1"）
  2. log_registry_event 落盘 → load_registry 读回 round-trip（复用 events.jsonl 通道）
  3. validate_chain 责任链终点校验（缺失/非人类终点 → 违规；例外点/具名人类 → 合规）
  4. 旧任务目录（无登记）load_registry 返回空
  5. executor spawn 接线：run_subtask 后 events.jsonl 含 agent_spawn 登记条目
     （mock 风格对齐 tests/test_executor.py 单子任务用例）
  6. 登记失败 fail-open：结果 dict 标 registry_missing=True，不抛
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_go.responsibility_registry import (
    REGISTRY_CONTRACT_VERSION,
    REGISTRY_EVENT_TYPE,
    build_registry_entry,
    load_registry,
    log_registry_event,
    validate_chain,
)


# ═══════════════════════════════════════════════════════════════
# fixtures（对齐 tests/test_executor.py）
# ═══════════════════════════════════════════════════════════════

@pytest.fixture
def temp_repo(tmp_path):
    repo = tmp_path / "source_repo"
    repo.mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "README.md").write_text("# Test Project", encoding="utf-8")
    return repo


@pytest.fixture
def task_dir(tmp_path):
    d = tmp_path / ".agent_go" / "task-registry-test"
    d.mkdir(parents=True)
    return d


@pytest.fixture
def basic_subtask():
    return {
        "id": "sub-1",
        "title": "基础任务",
        "description": "执行基础操作",
        "agent_prompt": "请修改 main.py",
        "verification": "",
        "risks": [],
        "depends_on": [],
        "skills": [],
        "agent_type": "developer",
    }


def _make_subprocess_mock(returncode=0, stdout="", stderr=""):
    m = MagicMock()
    m.returncode = returncode
    m.stdout = stdout
    m.stderr = stderr
    return m


# ═══════════════════════════════════════════════════════════════
# build_registry_entry
# ═══════════════════════════════════════════════════════════════

class TestBuildRegistryEntry:
    def test_four_tuple_and_context(self):
        entry = build_registry_entry(
            task_id="t-1", subtask_id="s-2", initiator="web:admin",
            domain="t-1", permission_ref="backend:claude|difficulty:hard|cognitive:implement",
            escalation_path="failure_review", backend="claude", model="m-x")

        assert entry["registry"] == {
            "initiator": "web:admin",
            "domain": "t-1",
            "permission_ref": "backend:claude|difficulty:hard|cognitive:implement",
            "escalation_path": "failure_review",
        }
        assert entry["task_id"] == "t-1"
        assert entry["subtask_id"] == "s-2"
        assert entry["backend"] == "claude"
        assert entry["model"] == "m-x"
        assert isinstance(entry["ts"], int) and entry["ts"] > 0
        assert entry["contract"] == REGISTRY_CONTRACT_VERSION == "v1"

    def test_empty_values_coerced_to_strings(self):
        entry = build_registry_entry("t", "s", None, "", "", "", None, None)
        assert entry["registry"]["initiator"] == ""
        assert entry["registry"]["escalation_path"] == ""
        assert entry["backend"] == "" and entry["model"] == ""


# ═══════════════════════════════════════════════════════════════
# 落盘 / 读回 round-trip
# ═══════════════════════════════════════════════════════════════

class TestLogAndLoadRoundTrip:
    def test_round_trip(self, logger, task_dir):
        entry = build_registry_entry(
            "t-1", "s-1", "cli", "t-1", "backend:claude|difficulty:medium",
            "failure_review", "claude", "m-x")

        assert log_registry_event(logger, task_dir, entry) is True

        # 原始 events.jsonl：复用既有事件格式 {"seq","ts","type","data"}
        raw = [json.loads(line) for line in
               (task_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        reg_events = [ev for ev in raw if ev["type"] == REGISTRY_EVENT_TYPE]
        assert len(reg_events) == 1
        assert reg_events[0]["data"]["registry"] == entry["registry"]
        assert reg_events[0]["data"]["contract"] == "v1"
        assert "seq" in reg_events[0] and "ts" in reg_events[0]

        # load_registry 读回
        loaded = load_registry(task_dir)
        assert len(loaded) == 1
        assert loaded[0]["registry"] == entry["registry"]
        assert loaded[0]["subtask_id"] == "s-1"

    def test_multiple_entries_in_order(self, logger, task_dir):
        for i in range(3):
            entry = build_registry_entry("t-1", f"s-{i}", "cli", "t-1",
                                         "p", "failure_review", "claude", "m")
            assert log_registry_event(logger, task_dir, entry) is True
        assert [e["subtask_id"] for e in load_registry(task_dir)] == ["s-0", "s-1", "s-2"]

    def test_no_task_dir_fails_open(self, logger):
        entry = build_registry_entry("t", "s", "cli", "t", "p", "failure_review", "claude", "m")
        assert log_registry_event(logger, None, entry) is False


# ═══════════════════════════════════════════════════════════════
# validate_chain
# ═══════════════════════════════════════════════════════════════

class TestValidateChain:
    @staticmethod
    def _entry(sub_id, escalation):
        return {"subtask_id": sub_id,
                "registry": {"initiator": "cli", "domain": "t", "permission_ref": "p",
                             "escalation_path": escalation}}

    def test_valid_exception_endpoints(self):
        entries = [self._entry("s-1", "failure_review"),
                   self._entry("s-2", "plan_confirm"),
                   self._entry("s-3", "merge")]
        assert validate_chain(entries) == []

    def test_valid_named_human_endpoints(self):
        entries = [self._entry("s-1", "web:admin"),
                   self._entry("s-2", "web:admin|config.owner"),
                   self._entry("s-3", "human:alice"),
                   self._entry("s-4", "exception:failure_review")]
        assert validate_chain(entries) == []

    def test_missing_endpoint_is_violation(self):
        violations = validate_chain([self._entry("s-1", "")])
        assert len(violations) == 1 and "s-1" in violations[0] and "escalation_path" in violations[0]

    def test_registry_group_missing_is_violation(self):
        violations = validate_chain([{"subtask_id": "s-1"}])
        assert len(violations) == 1

    def test_non_human_endpoint_is_violation(self):
        violations = validate_chain([self._entry("s-1", "cli"),
                                     self._entry("s-2", "claude"),
                                     self._entry("s-3", "web:admin|agent_auto")])
        assert len(violations) == 3
        assert all("非人类例外点" in v for v in violations)

    def test_empty_and_garbage_input(self):
        assert validate_chain([]) == []
        assert validate_chain(None) == []
        assert validate_chain(["not-a-dict"]) == []


# ═══════════════════════════════════════════════════════════════
# 旧任务目录
# ═══════════════════════════════════════════════════════════════

class TestLegacyTaskDir:
    def test_load_registry_empty_for_dir_without_events(self, tmp_path):
        assert load_registry(tmp_path) == []

    def test_load_registry_empty_for_events_without_registration(self, tmp_path):
        (tmp_path / "events.jsonl").write_text(
            json.dumps({"seq": 1, "ts": 1, "type": "subtask_start", "data": {"sub_id": "s-1"}}) + "\n",
            encoding="utf-8")
        assert load_registry(tmp_path) == []


# ═══════════════════════════════════════════════════════════════
# executor spawn 接线（mock 风格对齐 tests/test_executor.py）
# ═══════════════════════════════════════════════════════════════

class TestExecutorSpawnRegistration:
    @patch("agent_go.executor.load_agent_type", return_value=None)
    @patch("agent_go.backends.claude_backend._run_headless")
    @patch("subprocess.run")
    @patch("agent_go.executor._worktree_create")
    def test_spawn_registers_agent_spawn_event(self, mock_wt_create, mock_subprocess,
                                               mock_headless, mock_load_agent,
                                               temp_repo, task_dir, logger, basic_subtask):
        """run_subtask spawn 后 events.jsonl 含 agent_spawn 登记条目，initiator 取 config._initiator。"""
        mock_wt_create.return_value = (True, "")
        mock_subprocess.return_value = _make_subprocess_mock()
        mock_headless.return_value = _make_subprocess_mock(returncode=0)

        from agent_go.executor import run_subtask
        result = run_subtask("test-task", basic_subtask, temp_repo, task_dir,
                             logger, headless=True,
                             config={"_initiator": "web:admin"})

        entries = load_registry(task_dir)
        assert len(entries) == 1, "spawn 应同步登记一条 agent_spawn"
        entry = entries[0]
        assert entry["task_id"] == "test-task"
        assert entry["subtask_id"] == "sub-1"
        assert entry["registry"]["initiator"] == "web:admin"
        assert entry["registry"]["domain"] == "test-task"
        assert entry["registry"]["escalation_path"] == "failure_review"
        assert "backend:" in entry["registry"]["permission_ref"]
        assert entry["backend"] and entry["model"] is not None
        assert entry["contract"] == "v1"
        assert result["registry_missing"] is False
        # 登记事件的责任链合规（终点 = failure_review 例外点）
        assert validate_chain(entries) == []

    @patch("agent_go.executor.load_agent_type", return_value=None)
    @patch("agent_go.backends.claude_backend._run_headless")
    @patch("subprocess.run")
    @patch("agent_go.executor._worktree_create")
    def test_spawn_default_initiator_cli(self, mock_wt_create, mock_subprocess,
                                         mock_headless, mock_load_agent,
                                         temp_repo, task_dir, logger, basic_subtask):
        """无 config._initiator 时 initiator 回退系统身份 'cli'。"""
        mock_wt_create.return_value = (True, "")
        mock_subprocess.return_value = _make_subprocess_mock()
        mock_headless.return_value = _make_subprocess_mock(returncode=0)

        from agent_go.executor import run_subtask
        run_subtask("test-task", basic_subtask, temp_repo, task_dir,
                    logger, headless=True)

        entries = load_registry(task_dir)
        assert entries and entries[0]["registry"]["initiator"] == "cli"

    @patch("agent_go.executor.log_registry_event", return_value=False)
    @patch("agent_go.executor.load_agent_type", return_value=None)
    @patch("agent_go.backends.claude_backend._run_headless")
    @patch("subprocess.run")
    @patch("agent_go.executor._worktree_create")
    def test_registration_failure_marks_result_open_fail(self, mock_wt_create, mock_subprocess,
                                                         mock_headless, mock_load_agent,
                                                         mock_log_reg,
                                                         temp_repo, task_dir, logger, basic_subtask):
        """登记失败 fail-open：warning + 结果标 registry_missing=True，不抛、不阻断执行。"""
        mock_wt_create.return_value = (True, "")
        mock_subprocess.return_value = _make_subprocess_mock()
        mock_headless.return_value = _make_subprocess_mock(returncode=0)

        from agent_go.executor import run_subtask
        result = run_subtask("test-task", basic_subtask, temp_repo, task_dir,
                             logger, headless=True)

        mock_log_reg.assert_called_once()
        assert result["registry_missing"] is True
        assert result["status"] in ("completed", "no_changes", "failed")
