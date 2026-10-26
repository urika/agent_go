"""测试 watchdog_v2（U3 无进展加固）— 轮级 no-progress 计数 / dup≥3 合成负反馈 /
工具历史 pin。

覆盖：
  1. streak 累计与重置（diff 变了重置 / failure_pattern 变了重置 / 阈值确认）
  2. dup≥3 负反馈文本契约（含 failure_pattern 与策略切换指示）
  3. 旧格式 verify_state 加载不报错（restore_watchdog_state fail-open）
  4. 工具重复检测（command_hash / record_tool_round / detect_repeated_tools）
  5. _persist_verify_state v3 契约（新字段可选写入）/ _build_repair_prompt 注入
  6. 验证循环集成：confirmed 打标落盘 + 下一轮修复 prompt 收到负反馈
"""

import json
from threading import Lock
from unittest.mock import MagicMock, patch

import pytest

from agent_go import watchdog_v2
from agent_go.executor import (
    VERIFY_STATE_SCHEMA_VERSION,
    _build_repair_prompt,
    _load_verify_state,
    _persist_verify_state,
    _verify_changes,
)


# ═══════════════════════════════════════════════════════════════
# 共享 fixtures（与 test_executor.py 同构）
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
    d = tmp_path / ".agent_go" / "task-watchdog-test"
    d.mkdir(parents=True)
    return d


# ═══════════════════════════════════════════════════════════════
# 1. 轮级 no-progress streak
# ═══════════════════════════════════════════════════════════════

class TestNoProgressStreak:

    def test_streak_accumulates_to_confirm(self):
        """连续 3 轮同 hash 同 pattern → count=3 且 confirmed（默认阈值 3）。"""
        streak = None
        for i in range(3):
            streak = watchdog_v2.update_no_progress_streak(
                streak, "hash-a", "pytest tests/")
            assert streak["count"] == i + 1
            assert streak["no_progress_confirmed"] is (i + 1 >= 3)
        assert streak["diff_stat_hash"] == "hash-a"
        assert streak["failure_pattern"] == "pytest tests/"

    def test_streak_resets_when_diff_changes(self):
        """diff 变了（修复产生新 diff）→ 重置为 1，不确认。"""
        streak = watchdog_v2.update_no_progress_streak(None, "hash-a", "p")
        streak = watchdog_v2.update_no_progress_streak(streak, "hash-a", "p")
        assert streak["count"] == 2
        streak = watchdog_v2.update_no_progress_streak(streak, "hash-b", "p")
        assert streak["count"] == 1
        assert streak["no_progress_confirmed"] is False
        assert streak["diff_stat_hash"] == "hash-b"

    def test_streak_resets_when_pattern_changes(self):
        """hash 不变但 failure_pattern 变了（失败面变了）→ 重置为 1。"""
        streak = watchdog_v2.update_no_progress_streak(None, "hash-a", "p1")
        streak = watchdog_v2.update_no_progress_streak(streak, "hash-a", "p1")
        assert streak["count"] == 2
        streak = watchdog_v2.update_no_progress_streak(streak, "hash-a", "p2")
        assert streak["count"] == 1

    def test_threshold_config_respected(self):
        """阈值 2 → 第 2 轮即确认；阈值可经配置收紧。"""
        streak = watchdog_v2.update_no_progress_streak(
            None, "h", "p", threshold=2)
        assert streak["no_progress_confirmed"] is False
        streak = watchdog_v2.update_no_progress_streak(
            streak, "h", "p", threshold=2)
        assert streak["count"] == 2
        assert streak["no_progress_confirmed"] is True

    def test_missing_hash_is_neutral(self):
        """无 diff_stat_hash（无 base_commit / git 失败）→ 无信号，返回中性状态。"""
        streak = watchdog_v2.update_no_progress_streak(None, "h", "p")
        streak = watchdog_v2.update_no_progress_streak(streak, "h", "p")
        assert streak["no_progress_confirmed"] is True or streak["count"] == 2
        neutral = watchdog_v2.update_no_progress_streak(streak, "", "p")
        assert neutral == {"count": 0, "diff_stat_hash": "",
                           "failure_pattern": "", "no_progress_confirmed": False}
        assert watchdog_v2.update_no_progress_streak(None, None, "p")["count"] == 0

    def test_old_or_garbage_streak_treated_as_first_round(self):
        """旧格式 / 非法 streak 输入 → 按首轮计（count=1），不报错。"""
        for bad in (None, "garbage", 123, [], {}, {"count": "x"}):
            streak = watchdog_v2.update_no_progress_streak(bad, "h", "p")
            assert streak["count"] == 1
            assert streak["no_progress_confirmed"] is False

    def test_threshold_below_one_clamped(self):
        """threshold < 1 收敛到 1（首轮即确认），不抛异常。"""
        streak = watchdog_v2.update_no_progress_streak(None, "h", "p", threshold=0)
        assert streak["no_progress_confirmed"] is True
        streak = watchdog_v2.update_no_progress_streak(None, "h", "p", threshold="bad")
        assert streak["count"] == 1  # 非法阈值回退默认 3


# ═══════════════════════════════════════════════════════════════
# 2. dup≥3 合成负反馈文本
# ═══════════════════════════════════════════════════════════════

class TestBuildNoProgressFeedback:

    def _confirmed_streak(self):
        streak = None
        streak = watchdog_v2.update_no_progress_streak(streak, "hash-a", "pytest tests/ -x")
        streak = watchdog_v2.update_no_progress_streak(streak, "hash-a", "pytest tests/ -x")
        streak = watchdog_v2.update_no_progress_streak(streak, "hash-a", "pytest tests/ -x")
        assert streak["no_progress_confirmed"] is True
        return streak

    def test_empty_when_not_confirmed(self):
        """未确认（count < 阈值）→ 空字符串（不注入）。"""
        streak = watchdog_v2.update_no_progress_streak(None, "h", "p")
        assert watchdog_v2.build_no_progress_feedback(streak) == ""
        assert watchdog_v2.build_no_progress_feedback(None) == ""
        assert watchdog_v2.build_no_progress_feedback("bad") == ""

    def test_feedback_contains_pattern_and_strategy_directive(self):
        """确认时：含轮数、failure_pattern、策略切换指示（不重复修法/换策略/缩小范围）。"""
        text = watchdog_v2.build_no_progress_feedback(self._confirmed_streak())
        assert "连续 **3** 轮" in text
        assert "pytest tests/ -x" in text, "必须列出上一轮 failure_pattern"
        assert "不要重复相同的修法" in text
        assert "不同策略" in text
        assert "缩小改动范围" in text
        assert "hash-a" in text

    def test_feedback_names_repeated_commands(self):
        """重复命令列表 → 点名命令与次数。"""
        text = watchdog_v2.build_no_progress_feedback(
            self._confirmed_streak(),
            [{"command": "pytest tests/", "count": 3}])
        assert "命令 `pytest tests/` 已重复出现 3 次未改变结果" in text
        assert "不要再原样重跑" in text

    def test_feedback_skips_garbage_repeated_entries(self):
        """非法 repeated 条目（非 dict / 空命令）→ 跳过，不报错。"""
        text = watchdog_v2.build_no_progress_feedback(
            self._confirmed_streak(),
            ["bad", {"command": "", "count": 3}, {"command": "ok", "count": "x"}])
        assert "已重复出现" not in text
        assert "不要重复相同的修法" in text


# ═══════════════════════════════════════════════════════════════
# 3. 旧格式 verify_state 兼容（restore fail-open）
# ═══════════════════════════════════════════════════════════════

class TestRestoreWatchdogState:

    def test_old_format_state_loads_without_error(self):
        """旧格式 verify_state（v2，无 streak/tool_history 键）→ 中性默认值。"""
        old_state = {
            "schema_version": 2, "subtask_id": "sub-1", "verification": "pytest",
            "attempts": 2, "max_retries": 3, "history": [], "verification_results": [],
            "failure_analysis": "", "effective_strategy": "",
            "reflexion_triggered": False,
        }
        streak, tool_history, command_names = watchdog_v2.restore_watchdog_state(old_state)
        assert streak is None
        assert tool_history == []
        assert command_names == {}
        # 非法输入 / 空输入同样不抛异常
        assert watchdog_v2.restore_watchdog_state(None) == (None, [], {})
        assert watchdog_v2.restore_watchdog_state("bad") == (None, [], {})
        assert watchdog_v2.restore_watchdog_state([1, 2]) == (None, [], {})

    def test_valid_state_roundtrip(self):
        """v3 状态 → streak/tool_history 完整恢复，command_names 从 results 重建。"""
        state = {
            "streak": {"count": 2, "diff_stat_hash": "h1",
                       "failure_pattern": "p", "no_progress_confirmed": False},
            "tool_history": [["a1", "a2"], ["a1", "a2"], ["a1"]],
            "verification_results": [{"command": "pytest tests/", "exit_code": 1}],
        }
        streak, tool_history, command_names = watchdog_v2.restore_watchdog_state(state)
        assert streak == {"count": 2, "diff_stat_hash": "h1",
                          "failure_pattern": "p", "no_progress_confirmed": False}
        assert tool_history == [["a1", "a2"], ["a1", "a2"], ["a1"]]
        assert command_names.get(watchdog_v2.command_hash("pytest tests/")) == "pytest tests/"
        # 恢复后可继续累计（resume 语义）
        streak = watchdog_v2.update_no_progress_streak(streak, "h1", "p")
        assert streak["count"] == 3
        assert streak["no_progress_confirmed"] is True

    def test_malformed_fields_sanitized(self):
        """streak/tool_history 字段损坏 → 净化处理，绝不抛异常。"""
        state = {
            "streak": "garbage",
            "tool_history": ["notalist", ["ok-hash", 123, None], {"bad": 1}],
        }
        streak, tool_history, _ = watchdog_v2.restore_watchdog_state(state)
        assert streak is None
        assert tool_history == [["ok-hash"]]
        # 缺键的 streak（半旧格式）也按 None 处理
        streak, _, _ = watchdog_v2.restore_watchdog_state({"streak": {"count": 5}})
        assert streak is None

    def test_load_verify_state_old_file_end_to_end(self, task_dir):
        """_load_verify_state 读取旧格式文件 + restore → 全链路不报错。"""
        sub = task_dir / "sub-1"
        sub.mkdir(parents=True)
        (sub / "verify_state.json").write_text(json.dumps({
            "subtask_id": "sub-1", "attempts": 2, "max_retries": 3,
            "history": [], "verification_results": [],
        }), encoding="utf-8")
        saved = _load_verify_state(task_dir, "sub-1")
        assert saved is not None
        streak, tool_history, _ = watchdog_v2.restore_watchdog_state(saved)
        assert streak is None and tool_history == []


# ═══════════════════════════════════════════════════════════════
# 4. 工具历史 pin / 重复动作检测
# ═══════════════════════════════════════════════════════════════

class TestToolHistory:

    def test_command_hash_stable_and_normalized(self):
        """同命令（含空白差异）同 hash；不同命令不同 hash。"""
        assert watchdog_v2.command_hash("pytest  tests/") == watchdog_v2.command_hash(" pytest tests/ ")
        assert watchdog_v2.command_hash("pytest tests/") != watchdog_v2.command_hash("pytest tests/ -x")
        assert len(watchdog_v2.command_hash("x")) == 16
        assert watchdog_v2.command_hash(None) == watchdog_v2.command_hash("")

    def test_record_tool_round_appends_dedup_hashes(self):
        """每轮追加该轮命令 hash 列表（轮内去重），不修改入参。"""
        history = []
        history = watchdog_v2.record_tool_round(history, ["pytest tests/", "ruff check ."])
        history = watchdog_v2.record_tool_round(history, ["pytest tests/", "pytest tests/"])
        assert len(history) == 2
        assert len(history[1]) == 1, "同轮内重复命令只记一次 hash"
        assert history[0] == [watchdog_v2.command_hash("pytest tests/"),
                              watchdog_v2.command_hash("ruff check .")]
        # 非法输入容忍
        assert watchdog_v2.record_tool_round(None, None) == [[]]
        assert watchdog_v2.record_tool_round("bad", ["ok"]) == [[watchdog_v2.command_hash("ok")]]
        assert watchdog_v2.record_tool_round([], [None, 42, "  "]) == [[]]

    def test_detect_repeated_tools_across_rounds(self):
        """跨轮累积：同一命令 3 轮 → 命中 count=3；2 轮 → 不命中。"""
        h = watchdog_v2.command_hash("pytest tests/")
        two = watchdog_v2.record_tool_round(
            *([watchdog_v2.record_tool_round([], ["pytest tests/"]), ["pytest tests/"]]))
        assert watchdog_v2.detect_repeated_tools(two) == []
        three = watchdog_v2.record_tool_round(two, ["pytest tests/"])
        assert watchdog_v2.detect_repeated_tools(three) == [{"hash": h, "count": 3}]

    def test_detect_repeated_tools_same_round_duplicates(self):
        """同轮内同命令出现 ≥3 次 → 命中（工具滥用/重复动作）。"""
        h = watchdog_v2.command_hash("pytest tests/")
        history = [[h, h, h]]
        assert watchdog_v2.detect_repeated_tools(history) == [{"hash": h, "count": 3}]

    def test_detect_repeated_tools_deterministic_order_and_garbage(self):
        """多条命中按 count 降序、hash 升序；非法条目跳过。"""
        history = [["bbb", "ccc"], ["bbb"], ["bbb"], ["ccc"], ["ccc"], ["aaa"],
                   ["not-a-list"], [42, None]]
        result = watchdog_v2.detect_repeated_tools(history)
        assert [r["hash"] for r in result] == ["bbb", "ccc"], "count 同为 3 时按 hash 升序"
        assert result[0]["count"] == 3
        assert watchdog_v2.detect_repeated_tools(None) == []
        assert watchdog_v2.detect_repeated_tools("bad") == []
        # min_repeat 可调（0 收敛到 1）
        assert watchdog_v2.detect_repeated_tools([["x"], ["x"]], min_repeat=2) == [{"hash": "x", "count": 2}]
        assert watchdog_v2.detect_repeated_tools([["x"]], min_repeat=0) == [{"hash": "x", "count": 1}]

    def test_derive_failure_pattern(self):
        """失败模式派生：规范化连接 + 截断；空输入 → 空串。"""
        assert watchdog_v2.derive_failure_pattern(["pytest  tests/"]) == "pytest tests/"
        assert watchdog_v2.derive_failure_pattern(["a", "", "b"]) == "a; b"
        assert watchdog_v2.derive_failure_pattern([]) == ""
        assert len(watchdog_v2.derive_failure_pattern(["x" * 500])) == 200


# ═══════════════════════════════════════════════════════════════
# 5. 持久化契约 v3 + prompt 注入
# ═══════════════════════════════════════════════════════════════

class TestPersistAndPromptContract:

    def test_persist_writes_new_fields_only_when_passed(self, tmp_path):
        """传 streak/tool_history → 写入且 schema_version=3；不传 → 不产生新键。"""
        streak = {"count": 3, "diff_stat_hash": "h", "failure_pattern": "p",
                  "no_progress_confirmed": True}
        _persist_verify_state(
            tmp_path, "sub-1", "pytest", 2, 3, [], [],
            streak=streak, tool_history=[["a"], ["a"], ["a"]])
        state = json.loads((tmp_path / "sub-1" / "verify_state.json").read_text(encoding="utf-8"))
        assert state["schema_version"] == VERIFY_STATE_SCHEMA_VERSION == 3
        assert state["streak"]["no_progress_confirmed"] is True
        assert state["tool_history"] == [["a"], ["a"], ["a"]]

        _persist_verify_state(tmp_path, "sub-2", "pytest", 0, 3, [], [])
        state2 = json.loads((tmp_path / "sub-2" / "verify_state.json").read_text(encoding="utf-8"))
        assert "streak" not in state2, "旧调用方不产生新键（向后兼容）"
        assert "tool_history" not in state2

    def test_repair_prompt_includes_feedback_section(self):
        """no_progress_feedback 非空 → 注入为独立小节；空 → 不出现。"""
        feedback = "### ⚠️ 无进展警示（连续多轮无 diff 变化）\n\n- 测试负反馈"
        prompt = _build_repair_prompt(
            "# Task", ["pytest"], ["FAIL"], "diff", 1, 3, [],
            no_progress_feedback=feedback)
        assert "无进展警示" in prompt
        assert "测试负反馈" in prompt
        assert prompt.index("验证失败") < prompt.index("无进展警示") < prompt.index("失败命令及输出"), \
            "负反馈应位于失败头之后、失败细节之前（策略级元指令显著性）"
        plain = _build_repair_prompt("# Task", ["pytest"], ["FAIL"], "diff", 1, 3, [])
        assert "无进展警示" not in plain

    def test_default_config_and_example_in_sync(self):
        """DEFAULT_CONFIG 与 config.example.json 均含 no_progress_streak=3（防漂移）。"""
        from agent_go.config import DEFAULT_CONFIG
        assert DEFAULT_CONFIG["verification"]["no_progress_streak"] == 3
        import pathlib
        example = json.loads(pathlib.Path("config.example.json").read_text(encoding="utf-8"))
        assert example["verification"]["no_progress_streak"] == 3


# ═══════════════════════════════════════════════════════════════
# 6. 验证循环集成（_verify_changes）
# ═══════════════════════════════════════════════════════════════

class TestVerifyLoopIntegration:
    """模拟「修复无效果」：diff 恒定 + 验证始终失败（同 test_executor 回退检测）。"""

    _SUBTASK_TPL = {
        "id": "sub-1", "title": "基础任务", "description": "执行操作",
        "verification": "pytest tests/", "risks": [], "depends_on": [],
        "skills": [], "agent_type": "developer", "agent_prompt": "work",
    }

    @staticmethod
    def _git_stuck():
        """git 命令成功、验证始终失败、累积 diff 恒定（修复无效果）。"""
        def _run(cmd, **kw):
            cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
            if "status" in cmd_str and "--porcelain" in cmd_str:
                return MagicMock(returncode=0, stdout=" M main.py\n", stderr="")
            if "diff" in cmd_str and "--stat" in cmd_str:
                return MagicMock(returncode=0, stdout="1 file changed, 10 insertions(+)", stderr="")
            if any(g in cmd_str for g in ["git add", "git commit", "git tag"]):
                return MagicMock(returncode=0, stdout="", stderr="")
            if "pytest" in cmd_str:
                return MagicMock(returncode=1, stdout="", stderr="FAIL")
            return MagicMock(returncode=0, stdout="", stderr="")
        return _run

    def test_feedback_injected_into_third_fix(self, temp_repo, task_dir, logger):
        """回退检测放宽（revert_threshold=99）时：第 3 轮 confirm → 第 3 次修复
        prompt 含负反馈（failure_pattern + 策略切换指示 + 重复命令点名），
        verify_state 落盘 streak/tool_history。"""
        with patch("subprocess.run", side_effect=self._git_stuck()), \
             patch("agent_go.backends.claude_backend._run_headless") as mock_fix:
            mock_fix.return_value = MagicMock(returncode=0)
            result = _verify_changes(
                "task-1", "sub-1", dict(self._SUBTASK_TPL), temp_repo, headless=True,
                task_md="# Task", env={}, tag_name="task-1/sub-1",
                active_pids=set(), active_pids_lock=Lock(), logger=logger,
                task_dir=task_dir,
                config={"verification": {"max_retries": 3, "revert_threshold": 99},
                        "_base_commit": "abc123"},
            )
        assert result["verify_ok"] is False
        assert mock_fix.call_count == 3, "应执行 3 次修复（retry 0/1/2 轮失败后）"
        third_prompt = mock_fix.call_args_list[2].args[0]
        assert "无进展警示" in third_prompt
        assert "连续 **3** 轮" in third_prompt
        assert "pytest tests/" in third_prompt, "负反馈应含上一轮 failure_pattern"
        assert "不要重复相同的修法" in third_prompt
        assert "已重复出现 3 次未改变结果" in third_prompt, "dup≥3 命令点名"
        # 前两次修复不注入（尚未确认）
        assert "无进展警示" not in mock_fix.call_args_list[0].args[0]
        assert "无进展警示" not in mock_fix.call_args_list[1].args[0]
        # 打标落盘（第 4 轮早段持久化携带 confirm 后的 streak）
        state = json.loads((task_dir / "sub-1" / "verify_state.json").read_text(encoding="utf-8"))
        assert state["schema_version"] == 3
        assert state["streak"]["no_progress_confirmed"] is True
        assert state["streak"]["count"] == 3
        assert len(state["tool_history"]) >= 3
        # 不改状态机：结果仍按原重试预算判失败，无新增 kill_reason
        assert result["kill_reason"] is None

    def test_flag_lands_before_revert_termination(self, temp_repo, task_dir, logger):
        """默认 revert_threshold=2 与 streak=3 同轮命中：回退检测终止前先打标
        落盘（confirm 状态可见），修复 prompt 不注入（循环已终止，正交不干预）。"""
        with patch("subprocess.run", side_effect=self._git_stuck()), \
             patch("agent_go.backends.claude_backend._run_headless") as mock_fix:
            mock_fix.return_value = MagicMock(returncode=0)
            result = _verify_changes(
                "task-1", "sub-1", dict(self._SUBTASK_TPL), temp_repo, headless=True,
                task_md="# Task", env={}, tag_name="task-1/sub-1",
                active_pids=set(), active_pids_lock=Lock(), logger=logger,
                task_dir=task_dir,
                config={"verification": {"max_retries": 3, "revert_threshold": 2,
                                          "replan": {"enabled": False}},
                        "_base_commit": "abc123"},
            )
        assert result["verify_ok"] is False
        assert result["kill_reason"] == "verify_revert", "回退检测仍按原语义终止"
        assert mock_fix.call_count == 2
        for c in mock_fix.call_args_list:
            assert "无进展警示" not in c.args[0], "终止轮前不注入（无下一轮修复）"
        state = json.loads((task_dir / "sub-1" / "verify_state.json").read_text(encoding="utf-8"))
        assert state["streak"]["no_progress_confirmed"] is True, "打标在终止前落盘"

    def test_watchdog_inactive_without_base_commit(self, temp_repo, task_dir, logger):
        """无 _base_commit（无 diff_stat_hash）→ watchdog 不激活，verify_state 无新键。"""
        with patch("subprocess.run", side_effect=self._git_stuck()), \
             patch("agent_go.backends.claude_backend._run_headless") as mock_fix:
            mock_fix.return_value = MagicMock(returncode=0)
            result = _verify_changes(
                "task-1", "sub-1", dict(self._SUBTASK_TPL), temp_repo, headless=True,
                task_md="# Task", env={}, tag_name="task-1/sub-1",
                active_pids=set(), active_pids_lock=Lock(), logger=logger,
                task_dir=task_dir,
                config={"verification": {"max_retries": 1}},
            )
        assert result["verify_ok"] is False
        for c in mock_fix.call_args_list:
            assert "无进展警示" not in c.args[0]
        state = json.loads((task_dir / "sub-1" / "verify_state.json").read_text(encoding="utf-8"))
        assert "streak" not in state and "tool_history" not in state
