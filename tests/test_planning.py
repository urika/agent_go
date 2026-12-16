"""S12-P2 G5/G6/P2：规划期分解质量检测测试（欠分解 + 过度分解 + 验证命令降级 + 函数引用检查）。"""
from agent_go.planning import (
    check_under_decomposition,
    DIFFICULTY_BASE_SUBTASKS, validate_plan_quality,
    check_agent_prompt_functions,
    repair_verification_mismatch,
)


def test_no_under_decomposition_normal_hard():
    """hard 任务 ≥3 子任务 → 不告警。"""
    subtasks = [
        {"id": "sub-1", "difficulty": "hard"},
        {"id": "sub-2", "difficulty": "medium"},
        {"id": "sub-3", "difficulty": "hard"},
    ]
    assert check_under_decomposition(subtasks) is False


def test_under_decomposition_hard_single():
    """hard 子任务但总子任务数 1 < 3 → 告警。"""
    subtasks = [{"id": "sub-1", "difficulty": "hard"}]
    assert check_under_decomposition(subtasks) is True


def test_under_decomposition_hard_two():
    """hard 子任务但总子任务数 2 < 3 → 告警。"""
    subtasks = [
        {"id": "sub-1", "difficulty": "hard"},
        {"id": "sub-2", "difficulty": "easy"},
    ]
    assert check_under_decomposition(subtasks) is True


def test_no_warning_without_hard():
    """无 hard 子任务（easy/medium）→ 不告警。"""
    subtasks = [
        {"id": "sub-1", "difficulty": "easy"},
        {"id": "sub-2", "difficulty": "medium"},
    ]
    assert check_under_decomposition(subtasks) is False


def test_empty_subtasks():
    assert check_under_decomposition([]) is False


def test_threshold_hard_three():
    """hard 阈值 = 3（V1 硬编码）。"""
    assert DIFFICULTY_BASE_SUBTASKS["hard"] == 3


# ═══════════════════════════════════════════════════════════════
# CR-G4: 难度启发式 hint + planner 主观难度交叉核对
# ═══════════════════════════════════════════════════════════════

import logging

from agent_go.planning import difficulty_hint, check_difficulty_mismatch


def _capture_warnings(fn):
    """跑 fn(logger) 并返回触发的 warning 文本列表。"""
    log = logging.getLogger("g4-test")
    log.setLevel(logging.WARNING)
    records = []

    class _H(logging.Handler):
        def emit(self, r):
            records.append(r.getMessage())
    log.addHandler(_H())
    try:
        fn(log)
    finally:
        log.removeHandler(_H())
    return records


def test_difficulty_hint_hard_keywords():
    """跨模块/重构/架构等结构性关键词 → hard。"""
    assert difficulty_hint({"description": "跨模块重构认证架构"}) == "hard"
    assert difficulty_hint({"agent_prompt": "refactor the data pipeline across modules"}) == "hard"


def test_difficulty_hint_easy_keywords():
    """helper/格式化/单点小改 → easy。"""
    assert difficulty_hint({"description": "add a format helper in utils.py"}) == "easy"


def test_difficulty_hint_multi_file_signals_hard():
    """提及 ≥3 个不同源码路径 → 倾向 hard（多文件改动）。"""
    desc = "修改 a.py, b.py, c.py 三个模块"
    assert difficulty_hint({"description": desc}) == "hard"


def test_difficulty_hint_neutral_returns_none():
    """中性描述（无强信号）→ None，不与 planner 唱反调。"""
    assert difficulty_hint({"description": "实现一个功能"}) is None


def test_difficulty_hint_empty_returns_none():
    assert difficulty_hint({}) is None
    assert difficulty_hint({"description": ""}) is None


def test_check_difficulty_mismatch_cross_two_tiers_warns():
    """planner 标 easy 但信号强烈倾向 hard（跨两档）→ 告警。"""
    subtasks = [{"id": "s1", "difficulty": "easy",
                 "description": "跨模块重构整个架构，涉及 a.py b.py c.py"}]
    warns = _capture_warnings(lambda lg: check_difficulty_mismatch(subtasks, lg))
    assert len(warns) == 1
    assert "G4" in warns[0] and "easy" in warns[0] and "hard" in warns[0]


def test_check_difficulty_mismatch_single_tier_no_warn():
    """单档差异（medium vs hard）不报（噪声大）。"""
    subtasks = [{"id": "s1", "difficulty": "medium",
                 "description": "跨模块重构架构 a.py b.py c.py"}]  # hint=hard, planned=medium → 1档差不报
    warns = _capture_warnings(lambda lg: check_difficulty_mismatch(subtasks, lg))
    assert warns == []


def test_check_difficulty_mismatch_agrees_no_warn():
    """planner 标的与 hint 一致（都 easy）→ 不告警。"""
    subtasks = [{"id": "s1", "difficulty": "easy", "description": "add a format helper"}]
    warns = _capture_warnings(lambda lg: check_difficulty_mismatch(subtasks, lg))
    assert warns == []


def test_check_difficulty_mismatch_neutral_hint_no_warn():
    """hint=None（中性）→ 不告警。"""
    subtasks = [{"id": "s1", "difficulty": "hard", "description": "实现功能"}]
    warns = _capture_warnings(lambda lg: check_difficulty_mismatch(subtasks, lg))
    assert warns == []


def test_validate_plan_quality_warns_rejected_verification_command():
    """verification_command_rejected 已降级为 warning（P1），不再 blocking。"""
    result = validate_plan_quality([{"id": "sub-1", "verification": "pytest tests && grep OK out.txt"}])
    # grep 不在白名单 → verification_command_rejected → warning（非 blocking）
    assert result["status"] == "warning"
    assert len(result["blocking_issues"]) == 0
    assert result["warnings"][0]["type"] == "verification_command_rejected"
    assert result["repairable_issues"][0]["type"] == "verification_command_rejected"


def test_build_plan_repair_feedback_is_bounded_and_actionable():
    from agent_go.planning import build_plan_repair_feedback

    quality = validate_plan_quality([{
        "id": "sub-1",
        "verification": "bash -c 'python -c \"print(1)\"'",
    }])
    feedback = build_plan_repair_feedback(quality, max_chars=500)
    assert len(feedback) <= 500
    assert "Plan 预检修复反馈" in feedback
    assert "不要使用 bash/sh -c" in feedback


def test_validate_plan_quality_empty_plan_is_blocked():
    """0 子任务必须阻断——goal_ab 实验实证：planner 把交付物 JSON schema 误当执行计划
    返回 → 0 steps → 真空 DELIVERY_READY 假成功。empty_plan 为 blocking + repairable。"""
    result = validate_plan_quality([])
    assert result["status"] == "blocked"
    assert result["blocking_issues"][0]["type"] == "empty_plan"
    assert any(i["type"] == "empty_plan" for i in result["repairable_issues"])


def test_build_plan_repair_feedback_empty_plan_hint():
    """empty_plan 的修复反馈须包含 schema 纠正提示。"""
    from agent_go.planning import build_plan_repair_feedback

    quality = validate_plan_quality([])
    feedback = build_plan_repair_feedback(quality)
    assert "empty_plan" in feedback
    assert "交付物 JSON" in feedback


def test_validate_plan_quality_detects_scope_and_requirement_gaps():
    result = validate_plan_quality([
        {"id": "sub-1", "verification": "pytest tests", "files": ["src/a.py"],
         "do_not_touch": ["src/a.py"], "requirement_ids": ["REQ-1"]},
    ], requirements=["REQ-1", "REQ-2"])
    assert result["status"] == "blocked"
    assert {issue["type"] for issue in result["blocking_issues"]} == {
        "scope_conflict", "requirement_coverage_incomplete",
    }


def test_validate_plan_quality_spec_do_not_touch_violation():
    """spec 级 do-not-touch（§3「明确不动的区域」）命中 → 确定性阻断（fail-close）。"""
    result = validate_plan_quality([
        {"id": "sub-1", "verification": "pytest tests", "files": ["src/admin.py"]},
    ], do_not_touch=["src/admin.py"])
    assert result["status"] == "blocked"
    types = {i["type"] for i in result["blocking_issues"]}
    assert "spec_do_not_touch_violation" in types


def test_validate_plan_quality_no_do_not_touch_no_violation():
    """无 do_not_touch 或未命中 → 不产生 spec_do_not_touch_violation。"""
    result = validate_plan_quality([
        {"id": "sub-1", "verification": "pytest tests", "files": ["src/main.py"]},
    ], do_not_touch=["src/admin.py"])
    types = {i["type"] for i in result["blocking_issues"]}
    assert "spec_do_not_touch_violation" not in types


def test_validate_plan_quality_files_hint_no_scope_conflict():
    """tester 场景：files_hint 引用 do_not_touch 文件不触发 scope_conflict（仅 files 参与冲突检查）。"""
    result = validate_plan_quality([
        {"id": "sub-1", "verification": "pytest tests/test_a.py::test_x", "files_hint": "src/a.py",
         "do_not_touch": ["src/a.py"]},
    ])
    assert result["status"] == "passed"
    assert "scope_conflict" not in {issue["type"] for issue in result["blocking_issues"]}


# ═══════════════════════════════════════════════════════════════
# P0/P1 回归测试：POSIX 命令白名单 + 验证命令降级 + 过度分解检测
# ═══════════════════════════════════════════════════════════════

def test_posix_commands_pass_verification_whitelist():
    """P0: ls/find/cat/head/wc/test/stat 等只读 POSIX 命令应通过白名单。"""
    commands = [
        "ls tests/",
        "ls -la tests/",
        "find . -name '*.py'",
        "find tests/ -type f",
        "cat README.md",
        "head -n 10 file.txt",
        "wc -l file.txt",
        "test -f config.json",
        "stat file.txt",
    ]
    for cmd in commands:
        result = validate_plan_quality([{"id": "sub-1", "verification": cmd}])
        assert result["status"] == "passed", f"命令 {cmd!r} 应通过但被拒绝: {result}"


def test_posix_commands_with_echo_chain():
    """P0: echo + POSIX 命令链（M0 真实失败场景）应全部通过。"""
    result = validate_plan_quality([{
        "id": "sub-1",
        "verification": "echo files created && ls tests/fixtures/sample.csv tests/fixtures/pipeline_valid.json"
    }])
    assert result["status"] == "passed", f"M0 场景应通过: {result}"


def test_verification_command_rejected_is_warning_not_blocked():
    """P1: 未知验证命令应产生 warning，不 blocking 任务执行。"""
    result = validate_plan_quality([{"id": "sub-1", "verification": "grep OK out.txt"}])
    assert result["status"] == "warning"
    assert len(result["blocking_issues"]) == 0
    warning_types = {w["type"] for w in result["warnings"]}
    assert "verification_command_rejected" in warning_types
    assert {i["type"] for i in result["repairable_issues"]} == {"verification_command_rejected"}


def test_valid_commands_no_warning():
    """pytest 等已知合法命令不产生任何 warning 或 issue。"""
    result = validate_plan_quality([{"id": "sub-1", "verification": "pytest tests/ -v"}])
    assert result["status"] == "passed"
    assert len(result["warnings"]) == 0
    assert len(result["blocking_issues"]) == 0


# ═══════════════════════════════════════════════════════════════
# P2: agent_prompt 函数引用静态检查
# ═══════════════════════════════════════════════════════════════

from pathlib import Path


def test_check_agent_prompt_functions_detects_unknown(tmp_path):
    """P2: agent_prompt 引用项目中不存在的函数 → 产生 warning。"""
    # 创建项目目录，包含一个简单源文件
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "utils.py").write_text("def existing_helper():\n    pass\n")
    subtasks = [
        {"id": "sub-1", "agent_prompt": "Please call load_filtered() to process data."},
    ]
    warnings = check_agent_prompt_functions(subtasks, repo=proj)
    assert len(warnings) >= 1
    assert warnings[0]["type"] == "unknown_function_in_agent_prompt"
    assert warnings[0]["function"] == "load_filtered"
    assert "load_filtered" in warnings[0]["agent_prompt_snippet"]


def test_check_agent_prompt_functions_recognizes_existing(tmp_path):
    """P2: agent_prompt 引用的函数在项目中存在 → 不产生 warning。"""
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "utils.py").write_text("def load_filtered():\n    pass\n\ndef process_pipeline():\n    pass\n")
    subtasks = [
        {"id": "sub-1", "agent_prompt": "Please call load_filtered() and process_pipeline() to complete the task."},
    ]
    warnings = check_agent_prompt_functions(subtasks, repo=proj)
    assert warnings == []


def test_check_agent_prompt_functions_skips_builtins(tmp_path):
    """P2: 内置函数和常见 stdlib 函数不产生 warning。"""
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "main.py").write_text("def main():\n    pass\n")
    subtasks = [
        {"id": "sub-1", "agent_prompt": "Use len(), sorted(), json.dumps(), and open() to read the file."},
    ]
    warnings = check_agent_prompt_functions(subtasks, repo=proj)
    # len, sorted, json.dumps, open 都是内置/stdlib → 无 warning
    unknown_funcs = {w["function"] for w in warnings}
    assert "len" not in unknown_funcs
    assert "sorted" not in unknown_funcs
    assert "json.dumps" not in unknown_funcs
    assert "open" not in unknown_funcs


def test_check_agent_prompt_functions_no_repo(tmp_path):
    """P2: 无 repo 时不扫描文件，所有函数视为未知（保守策略）。"""
    subtasks = [
        {"id": "sub-1", "agent_prompt": "Call load_filtered() to process data."},
    ]
    # 无 repo → 无项目函数库 → 不产生 warning（因为无法判断）
    warnings = check_agent_prompt_functions(subtasks, repo=None)
    assert warnings == []


def test_check_agent_prompt_functions_empty_subtasks():
    assert check_agent_prompt_functions([], repo=Path("/tmp")) == []


def test_check_agent_prompt_functions_no_agent_prompt(tmp_path):
    """P2: 无 agent_prompt 的子任务不触发检查。"""
    proj = tmp_path / "project"
    proj.mkdir()
    subtasks = [{"id": "sub-1", "agent_prompt": ""}]
    warnings = check_agent_prompt_functions(subtasks, repo=proj)
    assert warnings == []


def test_check_agent_prompt_functions_skips_shell_commands(tmp_path):
    """P2: shell 命令和路径不当作函数引用。"""
    proj = tmp_path / "project"
    proj.mkdir()
    subtasks = [
        {"id": "sub-1", "agent_prompt": "Run ./script.sh and /usr/bin/python to execute the pipeline."},
    ]
    warnings = check_agent_prompt_functions(subtasks, repo=proj)
    # ./script.sh 和 /usr/bin/python 不是函数引用 → 无 warning
    unknown_funcs = {w["function"] for w in warnings}
    assert "./script.sh" not in unknown_funcs
    assert "/usr/bin/python" not in unknown_funcs


def test_check_agent_prompt_functions_class_methods(tmp_path):
    """P2: 已知 class 的 method 调用不产生 warning。"""
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "models.py").write_text("class DataPipeline:\n    def run(self):\n        pass\n")
    subtasks = [
        {"id": "sub-1", "agent_prompt": "Instantiate DataPipeline and call pipeline.run() to execute."},
    ]
    warnings = check_agent_prompt_functions(subtasks, repo=proj)
    # DataPipeline 在项目中定义，pipeline.run() 中 pipeline 不是已知类型 → warning
    # DataPipeline.run 应被识别（DataPipeline 是已知 class）
    unknown_funcs = {w["function"] for w in warnings}
    # "pipeline.run" — "pipeline" 不在 project_funcs 中，所以会被标记
    # 但如果 Logic 正确，只有 pipeline.run 是 unknown (pipeline 是变量名不是 class)
    assert "DataPipeline" not in unknown_funcs


def test_validate_plan_quality_with_repo_integration(tmp_path):
    """P2: validate_plan_quality 传入 repo 时自动执行函数引用检查。"""
    proj = tmp_path / "project"
    proj.mkdir()
    (proj / "utils.py").write_text("def existing_func():\n    pass\n")
    result = validate_plan_quality(
        [{"id": "sub-1", "agent_prompt": "Call nonexistent_helper() to process.", "verification": "ls"}],
        repo=proj,
    )
    # 验证命令 ls 通过 + 无 blocking issue → status 为 passed 或 warning
    assert result["status"] in ("passed", "warning")
    # 应包含 P2 函数引用 warning
    func_warnings = [w for w in result["warnings"] if w["type"] == "unknown_function_in_agent_prompt"]
    assert len(func_warnings) >= 1
    assert func_warnings[0]["function"] == "nonexistent_helper"


# ═══════════════════════════════════════════════════════════════
# G7: 跨子任务文件重叠检测 + G6 过度分解升级为 blocking
# ═══════════════════════════════════════════════════════════════

from agent_go.planning import check_subtask_file_overlap


def test_file_overlap_without_dependency_is_blocking():
    """G7: 无依赖关系的子任务共享同一文件 → blocking issue。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/storage.py"], "verification": "pytest tests"},
    ]
    result = check_subtask_file_overlap(subtasks)
    types = {issue["type"] for issue in result["issues"]}
    assert "file_overlap_without_dependency" in types
    assert result["warnings"] == []
    # 集成进 validate_plan_quality → blocked
    full = validate_plan_quality(subtasks)
    assert full["status"] == "blocked"
    assert any(i["type"] == "file_overlap_without_dependency" for i in full["blocking_issues"])


def test_file_overlap_with_dependency_is_warning():
    """G7: 共享非核心文件（测试文件）的子任务在同一条依赖链上 → warning，不阻断。"""
    subtasks = [
        {"id": "sub-1", "files": ["tests/test_storage.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["tests/test_storage.py"], "depends_on": ["sub-1"], "verification": "pytest tests"},
    ]
    result = check_subtask_file_overlap(subtasks)
    assert result["issues"] == []
    assert any(w["type"] == "file_overlap_with_dependency" for w in result["warnings"])
    full = validate_plan_quality(subtasks)
    # warning（非 blocked）——但可能有 missing_verification 等 warning 混杂，重点是无 file_overlap blocking
    assert full["status"] in ("passed", "warning")
    assert not any(i["type"] == "file_overlap_without_dependency" for i in full["blocking_issues"])


def test_core_file_shared_ownership_is_warning_not_blocking():
    """A1（ISSUE-44 降级）: 核心源文件被同链串行子任务共享 → warning，不阻断、不计冲突。

    串行 merge 机制下分层共享是合法甜区（下游 merge 上游 tag 后增量编辑）；
    并行无序共享才阻断（file_overlap_without_dependency）。
    """
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/storage.py"], "depends_on": ["sub-1"], "verification": "pytest tests"},
    ]
    result = check_subtask_file_overlap(subtasks)
    assert result["issues"] == []
    assert any(w["type"] == "core_file_shared_ownership" for w in result["warnings"])
    full = validate_plan_quality(subtasks)
    assert full["status"] == "warning"
    assert not any(i["type"] == "core_file_shared_ownership" for i in full["blocking_issues"])
    assert any(w["type"] == "core_file_shared_ownership" for w in full["warnings"])
    assert full["plan_conflict_count"] == 0


def test_core_file_shared_ownership_not_repairable():
    """A1（ISSUE-44 降级）: 不再属于可修复问题类型，不进入 preflight 修订/阻断。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/storage.py"], "depends_on": ["sub-1"], "verification": "pytest tests"},
    ]
    full = validate_plan_quality(subtasks)
    repairable_types = {i["type"] for i in full["repairable_issues"]}
    assert "core_file_shared_ownership" not in repairable_types


def test_is_core_file_classification():
    """A1: 核心文件分类——源码实现为核心，测试/配置/文档为非核心。"""
    from agent_go.planning import _is_core_file
    assert _is_core_file("src/storage.py") is True
    assert _is_core_file("lib/utils.ts") is True
    assert _is_core_file("app/main.go") is True
    assert _is_core_file("tests/test_storage.py") is False
    assert _is_core_file("test_utils.py") is False
    assert _is_core_file("src/foo.test.ts") is False
    assert _is_core_file("config/settings.json") is False
    assert _is_core_file("pyproject.toml") is False
    assert _is_core_file("docs/README.md") is False
    assert _is_core_file("") is False
    assert _is_core_file(None) is False


def test_verification_not_anchored_suite_level_warning():
    """A2: 改动核心文件但验证为整仓/整目录级 → verification_not_anchored warning。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": "pytest tests/"},
    ]
    full = validate_plan_quality(subtasks)
    assert any(w["type"] == "verification_not_anchored" for w in full["warnings"])
    # warning 不阻断
    assert full["status"] in ("passed", "warning")


def test_verification_anchored_no_warning():
    """A2: 核心文件改动但验证锚定到具体函数/文件 → 无 verification_not_anchored。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": "pytest tests/test_storage.py::test_add"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(w["type"] == "verification_not_anchored" for w in full["warnings"])
    subtasks2 = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": "pytest tests/test_storage.py"},
    ]
    full2 = validate_plan_quality(subtasks2)
    assert not any(w["type"] == "verification_not_anchored" for w in full2["warnings"])


def test_verification_not_anchored_skips_non_core_files():
    """A2: 仅改测试/配置/文档文件时，整仓验证不触发 verification_not_anchored。"""
    subtasks = [
        {"id": "sub-1", "files": ["tests/test_storage.py"], "verification": "pytest tests/"},
        {"id": "sub-2", "files": ["config/settings.json"], "verification": "pytest"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(w["type"] == "verification_not_anchored" for w in full["warnings"])


def test_file_overlap_via_files_hint():
    """G7: files_hint 引用同一文件也应被检测（tester 场景不误报 scope_conflict 但需报重叠）。"""
    subtasks = [
        {"id": "sub-1", "files_hint": "src/cli.py", "verification": "pytest tests"},
        {"id": "sub-2", "files_hint": "src/cli.py", "verification": "pytest tests"},
    ]
    result = check_subtask_file_overlap(subtasks)
    assert any(i["type"] == "file_overlap_without_dependency" for i in result["issues"])


def test_file_overlap_no_common_file():
    """G7: 文件互斥 → 无重叠。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/cli.py"], "verification": "pytest tests/test_cli.py::test_main"},
        {"id": "sub-2", "files": ["src/storage.py"], "verification": "pytest tests/test_storage.py::test_add"},
    ]
    result = check_subtask_file_overlap(subtasks)
    assert result["issues"] == []
    assert result["warnings"] == []
    assert validate_plan_quality(subtasks)["status"] == "passed"


def test_over_decomposition_small_change_blocking():
    """G6 升级: ≤2 文件但 ≥3 子任务 → 过度分解 blocking。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/utils.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/utils.py"], "verification": "pytest tests"},
        {"id": "sub-3", "files": ["tests/test_utils.py"], "verification": "pytest tests"},
    ]
    full = validate_plan_quality(subtasks)
    assert full["status"] == "blocked"
    assert any(i["type"] == "over_decomposition" for i in full["blocking_issues"])


def test_no_over_decomposition_with_no_file_scope():
    """G6 升级: 文件作用域为空（无法判定改动面）时不触发过度分解阻断。"""
    subtasks = [
        {"id": "sub-1", "verification": "pytest tests"},
        {"id": "sub-2", "verification": "pytest tests"},
        {"id": "sub-3", "verification": "pytest tests"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(i["type"] == "over_decomposition" for i in full["blocking_issues"])


# ═══════════════════════════════════════════════════════════════
# G8: 独立可验证性检查（Split Design Benchmark 实证的拆分/合并判据）
# ═══════════════════════════════════════════════════════════════

def test_unverifiable_upstream_is_blocking():
    """G8: 被依赖的子任务无验证命令 → blocking（上游产物未经验证即被下游消费）。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": ""},
        {"id": "sub-2", "files": ["src/cli.py"], "depends_on": ["sub-1"], "verification": "pytest tests"},
    ]
    full = validate_plan_quality(subtasks)
    assert any(i["type"] == "unverifiable_upstream" for i in full["blocking_issues"])
    issue = next(i for i in full["blocking_issues"] if i["type"] == "unverifiable_upstream")
    assert issue["subtask_id"] == "sub-1"
    assert issue["depended_by"] == ["sub-2"]


def test_verifiable_upstream_passes():
    """G8: 被依赖的子任务有验证命令 → 不触发。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": "pytest tests/test_storage.py"},
        {"id": "sub-2", "files": ["src/cli.py"], "depends_on": ["sub-1"], "verification": "pytest tests"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(i["type"] == "unverifiable_upstream" for i in full["blocking_issues"])


def test_no_verification_no_dependents_not_blocked():
    """G8: 无验证命令但无下游依赖的子任务 → 仍保留原 missing_verification warning，不触发 G8。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/cli.py"], "verification": ""},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(i["type"] == "unverifiable_upstream" for i in full["blocking_issues"])
    assert any(w["type"] == "missing_verification" for w in full["warnings"])


# ── G8 扩展: verification 与自身改动文件匹配校验 ─────────────

def test_verification_mismatch_warns_other_step_file():
    """G8 扩展: 验证命令引用其他 step 专属文件 → warning。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/cli.py"], "verification": "pytest tests/test_storage.py"},
        {"id": "sub-2", "files": ["src/storage.py", "tests/test_storage.py"], "verification": "pytest tests/test_storage.py"},
    ]
    full = validate_plan_quality(subtasks)
    mismatch = [w for w in full["warnings"] if w["type"] == "verification_file_mismatch"]
    assert any(m["subtask_id"] == "sub-1" and m["verified_file"] == "tests/test_storage.py" for m in mismatch)
    assert not any(m["subtask_id"] == "sub-2" for m in mismatch)  # 本 step 拥有该文件，不告警


def test_verification_own_test_no_warning():
    """G8 扩展: 验证自己声明的测试文件 → 不告警。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/cli.py", "tests/test_cli.py"], "verification": "pytest tests/test_cli.py"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(w["type"] == "verification_file_mismatch" for w in full["warnings"])


def test_verification_file_not_owned_no_warning():
    """G8 扩展: 验证文件不属于任何 step（既有测试）→ 不告警（回归门是合理场景）。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/cli.py"], "verification": "pytest tests/test_models_utils.py"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(w["type"] == "verification_file_mismatch" for w in full["warnings"])


def test_verification_owner_direct_depends_on_no_warning():
    """ISSUE-64: 验证 depends_on 直接上游拥有的测试文件 → 合法依赖，不告警。

    回归样本：L1-r1 task-20261214-234442-567-4b8a——planner 给文档子任务挂
    测试子任务的测试文件，补 depends_on 后检查器仍误判，修复轮无法收敛 → BLOCKED。
    """
    subtasks = [
        {"id": "sub-1", "files": ["tests/test_cost_weekly.py"],
         "verification": "pytest tests/test_cost_weekly.py"},
        {"id": "sub-2", "files": ["docs/design/cost-weekly.md"], "depends_on": ["sub-1"],
         "verification": "pytest tests/test_cost_weekly.py"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(w["type"] == "verification_file_mismatch" for w in full["warnings"])


def test_verification_owner_transitive_depends_on_no_warning():
    """ISSUE-64: 传递依赖（sub-3 → sub-2 → sub-1 拥有文件）同样放行——上游 tag 逐波 merge，产物可见。"""
    subtasks = [
        {"id": "sub-1", "files": ["tests/test_x.py"], "verification": "pytest tests/test_x.py"},
        {"id": "sub-2", "files": ["src/a.py"], "depends_on": ["sub-1"],
         "verification": "pytest tests/test_a.py"},
        {"id": "sub-3", "files": ["docs/x.md"], "depends_on": ["sub-2"],
         "verification": "pytest tests/test_x.py"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(w["type"] == "verification_file_mismatch" for w in full["warnings"])


def test_verification_owner_outside_dep_chain_still_warns():
    """ISSUE-64 回归门: 拥有者不在依赖链上 → 仍告警（fail-closed 语义不放宽）。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/cli.py"], "verification": "pytest tests/test_storage.py"},
        {"id": "sub-2", "files": ["src/storage.py", "tests/test_storage.py"],
         "verification": "pytest tests/test_storage.py"},
        {"id": "sub-3", "files": ["docs/x.md"], "depends_on": ["sub-1"],
         "verification": "pytest tests/test_storage.py"},
    ]
    full = validate_plan_quality(subtasks)
    mismatch = [w for w in full["warnings"] if w["type"] == "verification_file_mismatch"]
    assert any(w["subtask_id"] == "sub-1" for w in mismatch)      # 无依赖引用他人文件 → 仍告警
    assert any(w["subtask_id"] == "sub-3" for w in mismatch)      # 依赖的是 sub-1，文件属 sub-2 → 仍告警
    assert not any(w["subtask_id"] == "sub-2" for w in mismatch)  # 自己拥有 → 不告警


# ── ISSUE-64: verification_file_mismatch 确定性修复（自动补 depends_on）──

def test_repair_mismatch_adds_owner_dependency():
    """ISSUE-64: 单拥有者 → 自动补 depends_on，重验后不再告警（L1-r1 v2 真实形态）。"""
    steps = [
        {"id": "sub-2", "files": ["tests/test_cost_weekly.py"],
         "verification": "pytest tests/test_cost_weekly.py"},
        {"id": "sub-4", "files": ["docs/design/cli-commands.md"],
         "verification": "python -m pytest tests/test_cost_weekly.py -q"},
    ]
    quality = validate_plan_quality(steps)
    assert any(w["type"] == "verification_file_mismatch" for w in quality["warnings"])
    applied = repair_verification_mismatch(steps, quality)
    assert applied == [{"subtask_id": "sub-4", "added_dependency": ["sub-2"],
                        "verified_file": "tests/test_cost_weekly.py"}]
    assert steps[1]["depends_on"] == ["sub-2"]
    full = validate_plan_quality(steps)
    assert not any(w["type"] == "verification_file_mismatch" for w in full["warnings"])


def test_repair_mismatch_cycle_guard_skips():
    """ISSUE-64: 拥有者已依赖本步骤时补边会成环 → 跳过不补（sub-2 depends_on sub-1）。"""
    steps = [
        {"id": "sub-1", "files": ["src/a.py"], "verification": "pytest tests/test_x.py"},
        {"id": "sub-2", "files": ["tests/test_x.py"], "depends_on": ["sub-1"],
         "verification": "pytest tests/test_x.py"},
        {"id": "sub-3", "files": ["docs/x.md"], "verification": "pytest tests/test_x.py"},
    ]
    quality = validate_plan_quality(steps)
    mismatch = [w for w in quality["warnings"] if w["type"] == "verification_file_mismatch"]
    assert any(w["subtask_id"] == "sub-1" for w in mismatch)  # sub-1 验证 sub-2 的测试文件
    assert any(w["subtask_id"] == "sub-3" for w in mismatch)
    applied = repair_verification_mismatch(steps, quality)
    # sub-2 → sub-1 已存在依赖，补 sub-1 → sub-2 会成环 → 跳过；sub-3 可安全补
    assert applied == [{"subtask_id": "sub-3", "added_dependency": ["sub-2"],
                        "verified_file": "tests/test_x.py"}]
    assert steps[1]["depends_on"] == ["sub-1"]  # sub-1 的 depends_on 未被改动（成环守卫生效）


def test_repair_mismatch_noop_without_issues():
    """ISSUE-64: 无 mismatch 问题时为空操作。"""
    steps = [{"id": "sub-1", "files": ["src/a.py"], "verification": "pytest tests/test_a.py"}]
    quality = validate_plan_quality(steps)
    assert repair_verification_mismatch(steps, quality) == []


def test_verification_downstream_owned_reason_conditional():
    """A3 试验读数（task-20261215-140626）：上游验证下游才创建的文件 → 理由给出条件化
    指引（点明执行时文件不存在、depends_on 会成环），不再误导 LLM 修复轮。"""
    steps = [
        {"id": "sub-1", "files": ["src/kanban_audit.py"],
         "verification": "pytest tests/test_kanban_audit.py"},
        {"id": "sub-4", "files": ["tests/test_kanban_audit.py"], "depends_on": ["sub-1"],
         "verification": "pytest tests/test_kanban_audit.py"},
    ]
    full = validate_plan_quality(steps)
    m = [w for w in full["warnings"]
         if w["type"] == "verification_file_mismatch" and w["subtask_id"] == "sub-1"]
    assert len(m) == 1
    assert "下游子任务" in m[0]["reason"]
    assert "会成环" in m[0]["reason"]
    assert "depends_on 或将该文件加入" not in m[0]["reason"]  # 不可行建议不再出现


# ═══════════════════════════════════════════════════════════════
# 改进 C（轻量版）：并行 wave 内跨文件 import 关系 warning
# ═══════════════════════════════════════════════════════════════

from agent_go.planning import check_parallel_import_relations


def test_parallel_import_relation_warning(tmp_path):
    """并行子任务：A 修改的文件被 B 修改的文件 import → warning。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "views.py").write_text("from src.blog import views", encoding="utf-8")
    (tmp_path / "src" / "blog").mkdir()
    (tmp_path / "src" / "blog" / "views.py").write_text("def get_post_list(): pass", encoding="utf-8")

    subtasks = [
        {"id": "sub-1", "files": ["src/blog/views.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/views.py"], "verification": "pytest tests"},
    ]
    warnings = check_parallel_import_relations(subtasks, tmp_path)
    rel = [w for w in warnings if w["type"] == "parallel_import_relation"]
    assert len(rel) >= 1, f"应检测到跨文件 import 关系: {warnings}"
    assert rel[0]["imported_file"] == "src/blog/views.py"
    assert rel[0]["importing_file"] == "src/views.py"

    # 集成进 validate_plan_quality → warning 但非 blocking
    full = validate_plan_quality(subtasks, repo=tmp_path)
    assert any(w["type"] == "parallel_import_relation" for w in full["warnings"])
    assert full["status"] == "warning", "import 关系是告警不阻断"


def test_parallel_import_relation_skips_dependent(tmp_path):
    """有依赖路径的子任务对 → 不告警（上游 merge 保证顺序一致性）。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "views.py").write_text("from src.blog import views", encoding="utf-8")
    (tmp_path / "src" / "blog").mkdir()
    (tmp_path / "src" / "blog" / "views.py").write_text("def get_post_list(): pass", encoding="utf-8")

    subtasks = [
        {"id": "sub-1", "files": ["src/blog/views.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/views.py"], "verification": "pytest tests",
         "depends_on": ["sub-1"]},
    ]
    warnings = check_parallel_import_relations(subtasks, tmp_path)
    assert not any(w["type"] == "parallel_import_relation" for w in warnings), \
        f"依赖链上的子任务不应告警: {warnings}"


def test_parallel_import_relation_no_match(tmp_path):
    """无 import 关系 / 文件不存在 → 不告警。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("import os", encoding="utf-8")
    subtasks = [
        {"id": "sub-1", "files": ["src/a.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/b.py"], "verification": "pytest tests"},
    ]
    warnings = check_parallel_import_relations(subtasks, tmp_path)
    assert not any(w["type"] == "parallel_import_relation" for w in warnings)
    # 无 repo → 不检测
    assert check_parallel_import_relations(subtasks, None) == []


# ═══════════════════════════════════════════════════════════════
# Goal Contract
# ═══════════════════════════════════════════════════════════════

def test_build_goal_contract_collects_evidence_and_constraints():
    from agent_go.planning import build_goal_contract
    subtasks = [
        {"id": "sub-1", "verification": "pytest tests/auth", "do_not_touch": ["migrations/"]},
        {"id": "sub-2", "verification": "ruff check src/", "scope_boundary": "只修改 checkout/ 目录"},
    ]
    contract = build_goal_contract("实现 checkout 重试", subtasks)
    assert contract["goal_description"] == "实现 checkout 重试"
    assert contract["delivery_required"] is True
    assert "pytest tests/auth" in contract["completion_evidence"]
    assert "ruff check src/" in contract["completion_evidence"]
    assert any("migrations/" in c for c in contract["constraints"])
    assert any("checkout/" in c for c in contract["constraints"])
    assert contract["missing_verification_subtasks"] == []


def test_build_goal_contract_detects_missing_verification():
    from agent_go.planning import build_goal_contract
    subtasks = [
        {"id": "sub-1", "verification": ""},
        {"id": "sub-2", "verification": "pytest tests"},
    ]
    contract = build_goal_contract("task", subtasks)
    assert "sub-1" in contract["missing_verification_subtasks"]
    assert "sub-2" not in contract["missing_verification_subtasks"]
    assert contract["completion_evidence"] == ["pytest tests"]


def test_build_goal_contract_empty_subtasks():
    from agent_go.planning import build_goal_contract
    contract = build_goal_contract("task", [], delivery_required=False)
    assert contract["delivery_required"] is False
    assert contract["completion_evidence"] == []


# ── 第二刀（2026-08-24）：L1.5 符号级冲突入门 / G5 仓库规模封顶 / REQ-AC 覆盖率分列 ──

def _write_symbol_repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir(parents=True)
    (src / "storage.py").write_text(
        "def save():\n    pass\n\ndef load():\n    pass\n", encoding="utf-8")
    return tmp_path


def test_symbol_conflict_parallel_is_blocking(tmp_path):
    """ISSUE-45：无依赖关系的子任务并行修改同一顶层符号 → blocking + repairable。"""
    repo = _write_symbol_repo(tmp_path)
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "description": "修改 save 增加缓存",
         "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/storage.py"], "description": "重构 save 的批量写入路径",
         "verification": "pytest tests"},
    ]
    full = validate_plan_quality(subtasks, repo=repo)
    assert any(i["type"] == "symbol_conflict" for i in full["blocking_issues"])
    assert full["status"] == "blocked"
    assert "symbol_conflict" in {i["type"] for i in full["repairable_issues"]}
    assert full["plan_conflict_count"] >= 1


def test_symbol_conflict_serial_chain_is_warning(tmp_path):
    """ISSUE-45：同一依赖链上的串行符号修改 → warning，不阻断（与 ISSUE-44 同哲学）。"""
    repo = _write_symbol_repo(tmp_path)
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "description": "修改 save 增加缓存",
         "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/storage.py"], "depends_on": ["sub-1"],
         "description": "在 save 缓存基础上接线到 CLI", "verification": "pytest tests"},
    ]
    full = validate_plan_quality(subtasks, repo=repo)
    assert not any(i["type"] == "symbol_conflict" for i in full["blocking_issues"])
    assert any(w["type"] == "symbol_conflict_with_dependency" for w in full["warnings"])
    assert full["status"] == "warning"


def test_symbol_conflict_no_repo_skipped():
    """无 repo 时符号级检测不生效（fail-open），其余检查不受影响。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/storage.py"], "verification": "pytest tests"},
        {"id": "sub-2", "files": ["src/models.py"], "verification": "pytest tests"},
    ]
    full = validate_plan_quality(subtasks)
    assert not any(i["type"] == "symbol_conflict" for i in full["blocking_issues"])


def test_under_decomposition_capped_by_file_count():
    """ISSUE-49：有效文件数 2 < hard 基准 3 → 阈值封顶为 2，2 个子任务不告警。"""
    subtasks = [
        {"id": "sub-1", "difficulty": "hard", "files": ["src/models.py"]},
        {"id": "sub-2", "difficulty": "medium", "files": ["src/cli.py"]},
    ]
    warns = _capture_warnings(lambda lg: check_under_decomposition(subtasks, logger=lg))
    assert warns == []


def test_under_decomposition_not_capped_when_files_sufficient():
    """ISSUE-49：有效文件数 5 ≥ 基准 3 → 阈值不封顶，2 个子任务仍告警。"""
    subtasks = [
        {"id": "sub-1", "difficulty": "hard",
         "files": ["src/a.py", "src/b.py", "src/c.py"]},
        {"id": "sub-2", "difficulty": "medium",
         "files": ["src/d.py", "src/e.py"]},
    ]
    warns = _capture_warnings(lambda lg: check_under_decomposition(subtasks, logger=lg))
    assert len(warns) >= 1
    assert any("G5" in w for w in warns)


def test_requirement_acceptance_coverage_split():
    """ISSUE-50③：REQ/AC 覆盖率分列——只覆盖 REQ 时 req=1.0、ac=0.0，并集口径仍阻断。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/a.py"], "verification": "pytest tests",
         "requirement_ids": ["REQ-1"]},
    ]
    full = validate_plan_quality(subtasks, requirements=["REQ-1", "AC-1"])
    assert full["plan_requirement_coverage"] == 1.0
    assert full["plan_acceptance_coverage"] == 0.0
    assert full["plan_coverage_basis"] == "acceptance_ids"
    assert any(i["type"] == "requirement_coverage_incomplete" for i in full["blocking_issues"])


def test_acceptance_coverage_structural_fallback():
    """S-1：无 spec 验收 ID 时回退为结构性验收覆盖（锚定比），并标注口径 basis。"""
    subtasks = [
        {"id": "sub-1", "files": ["src/a.py"], "verification": "pytest tests/test_a.py"},
        {"id": "sub-2", "files": ["src/b.py"], "verification": "pytest tests/"},
    ]
    full = validate_plan_quality(subtasks)  # 无 requirements → 无 AC ID
    assert full["plan_coverage_basis"] == "structural"
    assert full["plan_acceptance_coverage"] == 0.5  # sub-1 锚定（file），sub-2 整目录不锚定


def test_acceptance_coverage_none_without_verification():
    """既无 spec 验收 ID、也无验证命令 → 覆盖率与口径均为 None（不臆造）。"""
    subtasks = [{"id": "sub-1", "files": ["src/a.py"]}]
    full = validate_plan_quality(subtasks)
    assert full["plan_acceptance_coverage"] is None
    assert full["plan_coverage_basis"] is None


class TestSelfDevCoreFileGate:
    """自引用核心文件保护门：self_dev_core_file_violation。"""

    CORE = {"agent_go/pipeline.py", "agent_go/executor.py"}
    SAFE = {"agent_go/web_server.py", "docs/test.md", "tests/test_new.py"}

    def _make_subtask(self, sid="sub-1", files=None):
        return {"id": sid, "title": "test", "description": "test", "files": files or [],
                "verification": "true", "depends_on": []}

    def test_core_file_blocked(self):
        """核心文件在 files 中 → self_dev_core_file_violation 阻断。"""
        from agent_go.planning import validate_plan_quality
        subs = [self._make_subtask(files=["agent_go/pipeline.py"])]
        result = validate_plan_quality(subs, self_dev_core=self.CORE)
        assert result["status"] == "blocked"
        types = [i["type"] for i in result["blocking_issues"]]
        assert "self_dev_core_file_violation" in types

    def test_non_core_file_passes(self):
        """非核心文件 → 不触发自引用 gate。"""
        from agent_go.planning import validate_plan_quality
        subs = [self._make_subtask(files=["docs/readme.md", "tests/test_new.py"])]
        result = validate_plan_quality(subs, self_dev_core=self.CORE)
        types = [i["type"] for i in result.get("blocking_issues", [])]
        assert "self_dev_core_file_violation" not in types

    def test_no_self_dev_core_no_gate(self):
        """未传 self_dev_core（非自引用）→ 不检查。"""
        from agent_go.planning import validate_plan_quality
        subs = [self._make_subtask(files=["agent_go/pipeline.py"])]
        result = validate_plan_quality(subs, self_dev_core=None)
        types = [i["type"] for i in result.get("blocking_issues", [])]
        assert "self_dev_core_file_violation" not in types


def test_duplicate_subtask_id_blocks():
    """T-C2 消费侧实机形态（2026-12-15）：planner 4 步只给 2 个 id → 管线按 id 覆盖后
    一半交付物静默丢失。id 重复＝blocking 且可修复（planner 修复轮重排 id）。"""
    steps = [
        {"id": "sub-1", "files": ["src/a.py"], "verification": "pytest tests/test_a.py"},
        {"id": "sub-2", "files": ["src/b.py"], "verification": "pytest tests/test_b.py"},
        {"id": "sub-1", "files": ["tests/test_a.py"], "verification": "pytest tests/test_a.py"},
        {"id": "sub-2", "files": ["docs/x.md"], "verification": "pytest tests/test_b.py"},
    ]
    full = validate_plan_quality(steps)
    dup = [i for i in full["blocking_issues"] if i["type"] == "duplicate_subtask_id"]
    assert {i["subtask_id"] for i in dup} == {"sub-1", "sub-2"}
    assert "duplicate_subtask_id" in full["repairable_issues"][0]["type"] or any(
        i["type"] == "duplicate_subtask_id" for i in full["repairable_issues"]
    )


def test_unique_ids_no_duplicate_issue():
    """唯一 id 不触发 duplicate 检查。"""
    steps = [
        {"id": "sub-1", "files": ["src/a.py"], "verification": "pytest tests/test_a.py"},
        {"id": "sub-2", "files": ["docs/x.md"], "depends_on": ["sub-1"],
         "verification": "pytest tests/test_a.py"},
    ]
    full = validate_plan_quality(steps)
    assert not any(i["type"] == "duplicate_subtask_id" for i in full["blocking_issues"])


def test_verification_repo_existing_file_no_warning(tmp_path):
    """T-C2 消费侧 r3 实机（task-20261216-152831）：增补仓库中已存在的测试文件
    → 文件执行时必然可跑，计划内归属不构成失败风险，不告警。"""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_review_ledger.py").write_text("def test_x():\n    pass\n")
    steps = [
        {"id": "sub-1", "files": ["agent_go/review_ledger.py"],
         "verification": "pytest tests/test_review_ledger.py"},
        {"id": "sub-3", "files": ["tests/test_review_ledger.py"], "depends_on": ["sub-1"],
         "verification": "pytest tests/test_review_ledger.py"},
    ]
    full = validate_plan_quality(steps, repo=tmp_path)
    assert not any(w["type"] == "verification_file_mismatch" for w in full["warnings"])


def test_verification_repo_missing_file_still_warns(tmp_path):
    """repo 给定但文件不在 → 形态③（上游验证下游才创建的文件）仍告警，条件化文案生效。"""
    (tmp_path / "tests").mkdir()
    steps = [
        {"id": "sub-1", "files": ["agent_go/review_ledger.py"],
         "verification": "pytest tests/test_review_ledger.py"},
        {"id": "sub-3", "files": ["tests/test_review_ledger.py"], "depends_on": ["sub-1"],
         "verification": "pytest tests/test_review_ledger.py"},
    ]
    full = validate_plan_quality(steps, repo=tmp_path)
    m = [w for w in full["warnings"]
         if w["type"] == "verification_file_mismatch" and w["subtask_id"] == "sub-1"]
    assert len(m) == 1 and "下游子任务" in m[0]["reason"]
