"""测试 responsibility_registry.py — ENT-2 责任注册表（ADR-017）。

覆盖：
  1. build_registry_entry 四元组 + 上下文（ts / contract="v1"）
  2. log_registry_event 落盘 → load_registry 读回 round-trip（复用 events.jsonl 通道）
  3. validate_chain 责任链终点校验（缺失/非人类终点 → 违规；例外点/具名人类 → 合规）
  4. 旧任务目录（无登记）load_registry 返回空
  5. executor spawn 接线：run_subtask 后 events.jsonl 含 agent_spawn 登记条目
     （mock 风格对齐 tests/test_executor.py 单子任务用例）
  6. 登记失败 fail-open：结果 dict 标 registry_missing=True，不抛
  7. ADR-017 决策 5 批次 2 覆盖面：planner spawn（api.generate_plan）、
     verify 修复重试 spawn（executor._verify_changes fix 调用点）、
     mcp 消费路径（tests/test_mcp_client.py TestMCPClientPoolRegistry）——
     每个 spawn 点一处同步登记，无任务上下文跳过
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


# ═══════════════════════════════════════════════════════════════
# ADR-017 决策 5 批次 2：planner spawn（api.generate_plan）
# ═══════════════════════════════════════════════════════════════

class TestPlannerSpawnRegistration:
    """planner spawn 同步登记：sub_id=planner、permission_ref=plan_api:routing-rule、
    escalation_path=plan_confirm（人类例外点）；任务上下文取 config 私有键。"""

    _PLAN_JSON = '{"overview": "t", "steps": [], "dependencies": {}}'

    def _config(self, task_dir=None, with_context=True):
        cfg = {
            "plan_api": {"api_key": "sk-test", "provider": "anthropic",
                         "base_url": "https://api.anthropic.com/v1/messages",
                         "model": "plan-model-x", "max_tokens": 100, "temperature": 0},
            "_initiator": "web:admin",
        }
        if with_context and task_dir is not None:
            cfg["_task_id"] = "task-plan-1"
            cfg["_metering_path"] = str(task_dir / "metering.jsonl")
        return cfg

    def _generate(self, config, logger, repo):
        from agent_go.api import generate_plan
        with patch("agent_go.api.get_cache_key", return_value="k"), \
             patch("agent_go.api.load_cached_plan", return_value=None), \
             patch("agent_go.api.analyze_project", return_value="f.py"), \
             patch("agent_go.api.get_git_info",
                   return_value={"remote": "", "branch": "", "commit": ""}), \
             patch("agent_go.api.get_resource_map",
                   return_value={"directories": [], "key_files": []}), \
             patch("agent_go.api.repo_health_signal", return_value="ok"), \
             patch("agent_go.api.list_skills", return_value=[]), \
             patch("agent_go.api.load_role_skill_map", return_value={}), \
             patch("agent_go.api.call_api", return_value=self._PLAN_JSON) as mock_call:
            plan = generate_plan("任务", repo, config, logger, no_cache=True)
        return plan, mock_call

    def test_planner_spawn_registered_before_api_call(self, temp_repo, task_dir, logger):
        """plan API 调用前同步登记一条 agent_spawn（sub_id=planner，终点=plan_confirm）。"""
        from agent_go.api import generate_plan  # noqa: F401 - 确认可导入

        plan, mock_call = self._generate(self._config(task_dir), logger, temp_repo)
        assert mock_call.call_count == 1 and plan["overview"] == "t"

        entries = load_registry(task_dir)
        assert [e["subtask_id"] for e in entries] == ["planner"]
        entry = entries[0]
        assert entry["task_id"] == "task-plan-1"
        assert entry["registry"]["initiator"] == "web:admin"
        assert entry["registry"]["domain"] == "task-plan-1"
        assert entry["registry"]["permission_ref"] == "plan_api:routing-rule"
        assert entry["registry"]["escalation_path"] == "plan_confirm"
        assert entry["backend"] == "plan_api" and entry["model"] == "plan-model-x"
        assert entry["contract"] == "v1"
        # planner 登记的责任链合规（终点 = plan 确认例外点）
        assert validate_chain(entries) == []

    def test_planner_registration_skipped_without_task_context(self, temp_repo, logger):
        """任务外调用（无 _task_id/_metering_path）→ 不登记、不造全局文件、不阻断。"""
        with patch("agent_go.api.log_registry_event") as mock_log:
            plan, mock_call = self._generate(self._config(with_context=False), logger, temp_repo)
        mock_log.assert_not_called()
        assert mock_call.call_count == 1 and plan["overview"] == "t"

    def test_planner_registration_skipped_when_task_dir_missing(self, temp_repo, logger, tmp_path):
        """私有键存在但任务目录不存在（异常上下文）→ 跳过，不创建目录。"""
        cfg = {
            "plan_api": self._config()["plan_api"],
            "_task_id": "task-never-created",
        }
        with patch("agent_go.api.log_registry_event") as mock_log:
            self._generate(cfg, logger, temp_repo)
        mock_log.assert_not_called()
        assert not (tmp_path / "task-never-created").exists()


# ═══════════════════════════════════════════════════════════════
# ADR-017 决策 5 批次 2：verify 修复重试 spawn（executor._verify_changes）
# ═══════════════════════════════════════════════════════════════

class TestVerifyRepairSpawnRegistration:
    """verify 修复重试 spawn 同步登记：按 attempt 一条（sub_id={sub}#repair-{attempt}）。"""

    _SUBTASK_TPL = {
        "id": "sub-1", "title": "基础任务", "description": "执行操作",
        "verification": "pytest tests/",
        "risks": [], "depends_on": [], "skills": [], "agent_type": "developer",
        "agent_prompt": "work",
    }

    @staticmethod
    def _git_mock_always_fail():
        """git 操作成功、验证命令始终失败（驱动修复重试循环；对齐 test_executor.py）。"""
        def _run(cmd, **kw):
            cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
            if "status" in cmd_str and "--porcelain" in cmd_str:
                return MagicMock(returncode=0, stdout=" M main.py\n", stderr="")
            if "diff" in cmd_str and "--stat" in cmd_str:
                return MagicMock(returncode=0, stdout="1 file changed", stderr="")
            if any(g in cmd_str for g in ["git add", "git commit", "git tag"]):
                return MagicMock(returncode=0, stdout="", stderr="")
            if "pytest" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="test output")
            return MagicMock(returncode=0, stdout="", stderr="")
        return _run

    def test_repair_registered_once_per_attempt(self, temp_repo, task_dir, logger):
        """始终失败 → max_retries=2 → 恰好两条登记（#repair-1 / #repair-2）。"""
        from threading import Lock
        from agent_go.executor import _verify_changes

        with patch("subprocess.run", side_effect=self._git_mock_always_fail()), \
             patch("agent_go.backends.claude_backend._run_headless") as mock_fix:
            mock_fix.return_value = MagicMock(returncode=0)
            result = _verify_changes(
                "task-1", "sub-1", dict(self._SUBTASK_TPL), temp_repo, headless=True,
                task_md="# Task", env={}, tag_name="task-1/sub-1",
                active_pids=set(), active_pids_lock=Lock(), logger=logger,
                task_dir=task_dir,
                config={"verification": {"max_retries": 2}, "evaluator": {"enabled": False}},
            )

        assert result["verify_ok"] is False and result["retry_count"] == 2
        entries = load_registry(task_dir)
        # 事件量控制：同一 attempt 一条（run_repair 调用 N 次 = 登记恰好 N 条）
        assert [e["subtask_id"] for e in entries] == ["sub-1#repair-1", "sub-1#repair-2"]
        for entry in entries:
            assert entry["task_id"] == "task-1"
            assert entry["registry"]["domain"] == "task-1"
            assert entry["registry"]["permission_ref"] == "verify:allowlist"
            assert entry["registry"]["escalation_path"] == "failure_review"
            assert entry["registry"]["initiator"] == "cli"
            assert entry["backend"] and entry["contract"] == "v1"
        assert validate_chain(entries) == []

    def test_repair_uses_config_initiator(self, temp_repo, task_dir, logger):
        """修复登记 initiator 沿用 config._initiator（与 run_subtask P0 登记同源）。"""
        from threading import Lock
        from agent_go.executor import _verify_changes

        cfg = {"verification": {"max_retries": 1}, "evaluator": {"enabled": False},
               "_initiator": "web:admin"}
        with patch("subprocess.run", side_effect=self._git_mock_always_fail()), \
             patch("agent_go.backends.claude_backend._run_headless") as mock_fix:
            mock_fix.return_value = MagicMock(returncode=0)
            _verify_changes(
                "task-1", "sub-1", dict(self._SUBTASK_TPL), temp_repo, headless=True,
                task_md="# Task", env={}, tag_name="task-1/sub-1",
                active_pids=set(), active_pids_lock=Lock(), logger=logger,
                task_dir=task_dir, config=cfg,
            )

        entries = load_registry(task_dir)
        assert [e["subtask_id"] for e in entries] == ["sub-1#repair-1"]
        assert entries[0]["registry"]["initiator"] == "web:admin"

    def test_repair_first_pass_no_registration(self, temp_repo, task_dir, logger):
        """首次验证通过（无修复 spawn）→ 无修复登记。"""
        from threading import Lock
        from agent_go.executor import _verify_changes

        def _run(cmd, **kw):
            cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
            if "status" in cmd_str and "--porcelain" in cmd_str:
                return MagicMock(returncode=0, stdout=" M main.py\n", stderr="")
            if "diff" in cmd_str and "--stat" in cmd_str:
                return MagicMock(returncode=0, stdout="1 file changed", stderr="")
            if any(g in cmd_str for g in ["git add", "git commit", "git tag"]):
                return MagicMock(returncode=0, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=_run):
            result = _verify_changes(
                "task-1", "sub-1", dict(self._SUBTASK_TPL), temp_repo, headless=True,
                task_md="# Task", env={}, tag_name="task-1/sub-1",
                active_pids=set(), active_pids_lock=Lock(), logger=logger,
                task_dir=task_dir,
                config={"verification": {"max_retries": 2}, "evaluator": {"enabled": False}},
            )

        assert result["verify_ok"] is True and result["retry_count"] == 0
        assert load_registry(task_dir) == []
