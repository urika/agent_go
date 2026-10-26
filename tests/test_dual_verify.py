"""dual_verify 模块测试（U4 双验证：冻结验收测试独立复跑复核，roadmap §7.16）。

覆盖：
- agree_pass / disagree_pass（主验证过但复跑挂 = 假成功嫌疑）/ disagree_fail / agree_fail
- oracle_absent（无冻结验收测试，不算失败）
- 不安全命令拒绝（mixed：安全命令照跑；全不安全 → blocked）
- worktree 缺失 / 冻结件 sha256 不符 → blocked
- 沙箱 env 剥除敏感变量（judge != candidate 卫生面）
- 仅超时无确定性失败 → blocked（不可判，不冒充分歧）
- summarize 聚合（false_success_rate 口径 = disagree_pass / 主验证判过数）

全部本地 subprocess（python3 -c 形式的真冻结测试），零网络、零 git 依赖。
"""

import hashlib
import json
from pathlib import Path

from agent_go import dual_verify

# 候选实现（good = 正确；bad = 偏差 +1，冻结测试必挂）
CALC_GOOD = "def add(a, b):\n    return a + b\n"
CALC_BAD = "def add(a, b):\n    return a + b + 1\n"

# 冻结验收测试文件（ADR-012 形态：只依赖需求即可判定的测试）
FROZEN_TEST = (
    "import calc\n"
    "\n"
    "def test_add():\n"
    "    assert calc.add(1, 2) == 3\n"
    "\n"
    "def test_add_negative():\n"
    "    assert calc.add(-1, -2) == -3\n"
)

# 冻结验收命令（python -c 形式的真测试，可跑；cwd=沙箱根。导入后逐个调用测试函数，
# 断言真正执行——只 import 不调用的话断言不会跑，无法判定实现正确性）
PASS_CMD = (
    "python3 -c \"import sys; sys.path.insert(0, 'tests/acceptance'); "
    'import test_calc; test_calc.test_add(); test_calc.test_add_negative()"'
)
UNSAFE_CMD = 'bash -c "echo hacked"'


def _make_task(
    tmp_path: Path,
    name: str,
    impl: str,
    verify_ok: bool,
    commands=None,
    sha_ok: bool = True,
    worktree_exists: bool = True,
):
    """造一个最小任务目录：meta.json + acceptance 冻结件 + 候选代码目录。"""
    code_dir = tmp_path / f"{name}-code"
    code_dir.mkdir()
    (code_dir / "calc.py").write_text(impl, encoding="utf-8")

    task_dir = tmp_path / name
    task_dir.mkdir()
    meta = {
        "task_id": name,
        "results": [
            {
                "subtask_id": "s1",
                "status": "completed" if verify_ok else "failed",
                "verify_ok": verify_ok,
                "worktree": str(code_dir) if worktree_exists else str(tmp_path / "gone-worktree"),
            }
        ],
    }
    (task_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    files_root = task_dir / "acceptance" / "files"
    files_root.mkdir(parents=True)
    (files_root / "test_calc.py").write_text(FROZEN_TEST, encoding="utf-8")
    data = FROZEN_TEST.encode("utf-8")
    manifest = {
        "schema_version": 1,
        "source": "drafted",
        "reviewed": True,
        "frozen_at": "2026-10-27T00:00:00",
        "frozen_dir": "tests/acceptance",
        "files": [
            {
                "path": "test_calc.py",
                "sha256": hashlib.sha256(data).hexdigest() if sha_ok else "0" * 64,
                "bytes": len(data),
            }
        ],
        "commands": commands if commands is not None else [PASS_CMD],
    }
    (task_dir / "acceptance" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return task_dir


class TestRunDualVerifyVerdicts:
    def test_agree_pass(self, tmp_path):
        task_dir = _make_task(tmp_path, "task-agree", CALC_GOOD, verify_ok=True)
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "agree_pass"
        assert report["oracle_present"] is True
        assert report["main_verified"] is True
        assert report["independent_pass"] is True
        assert report["tests_run"] == 1
        assert report["command_results"][0]["exit_code"] == 0

    def test_disagree_pass_is_false_success_suspicion(self, tmp_path):
        # 主验证 verify_ok=True 但独立复跑挂 → 假成功嫌疑（L2 门 false-success 证据源）
        task_dir = _make_task(tmp_path, "task-fp", CALC_BAD, verify_ok=True)
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "disagree_pass"
        assert report["main_verified"] is True
        assert report["independent_pass"] is False
        assert report["tests_run"] == 1
        assert report["command_results"][0]["exit_code"] != 0

    def test_disagree_fail_is_false_failure_suspicion(self, tmp_path):
        task_dir = _make_task(tmp_path, "task-fn", CALC_GOOD, verify_ok=False)
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "disagree_fail"
        assert report["main_verified"] is False
        assert report["independent_pass"] is True

    def test_agree_fail(self, tmp_path):
        task_dir = _make_task(tmp_path, "task-af", CALC_BAD, verify_ok=False)
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "agree_fail"
        assert report["independent_pass"] is False


class TestOracleAbsentAndBlocked:
    def test_oracle_absent_not_a_failure(self, tmp_path):
        # 有 meta 无 acceptance/ 冻结产物 → oracle absent（主验证结论仍如实记录）
        code_dir = tmp_path / "bare-code"
        code_dir.mkdir()
        (code_dir / "calc.py").write_text(CALC_GOOD, encoding="utf-8")
        bare = tmp_path / "task-bare"
        bare.mkdir()
        meta = {
            "task_id": "task-bare",
            "results": [{"subtask_id": "s1", "status": "completed", "verify_ok": True, "worktree": str(code_dir)}],
        }
        (bare / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        report = dual_verify.run_dual_verify(bare)
        assert report["verdict"] == "oracle_absent"
        assert report["oracle_present"] is False
        assert report["main_verified"] is True
        assert report["independent_pass"] is None
        assert report["tests_run"] == 0

    def test_blocked_when_worktree_cleaned(self, tmp_path):
        task_dir = _make_task(tmp_path, "task-nowt", CALC_GOOD, verify_ok=True, worktree_exists=False)
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "blocked"
        assert "候选代码" in report["blocked_reason"]

    def test_blocked_when_meta_unreadable(self, tmp_path):
        task_dir = _make_task(tmp_path, "task-badmeta", CALC_GOOD, verify_ok=True)
        (task_dir / "meta.json").write_text("{corrupted", encoding="utf-8")
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "blocked"
        assert report["main_verified"] is None
        assert "主验证结论不可读" in report["blocked_reason"]

    def test_blocked_when_frozen_integrity_broken(self, tmp_path):
        # canonical 冻结件 sha256 与 manifest 不符 = 复核对象不再是原始冻结测试 → 不可判
        task_dir = _make_task(tmp_path, "task-tamper", CALC_GOOD, verify_ok=True, sha_ok=False)
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "blocked"
        assert "sha256" in report["blocked_reason"]

    def test_timeout_only_is_undecidable_blocked(self, tmp_path):
        slow_cmd = 'python3 -c "import time; time.sleep(30)"'
        task_dir = _make_task(tmp_path, "task-slow", CALC_GOOD, verify_ok=True, commands=[slow_cmd])
        report = dual_verify.run_dual_verify(task_dir, timeout=0.5)
        assert report["verdict"] == "blocked"
        assert report["command_results"][0]["timed_out"] is True
        assert "不可判" in report["blocked_reason"]


class TestUnsafeCommandRejected:
    def test_unsafe_rejected_but_safe_still_runs(self, tmp_path):
        task_dir = _make_task(tmp_path, "task-mixed", CALC_GOOD, verify_ok=True, commands=[UNSAFE_CMD, PASS_CMD])
        report = dual_verify.run_dual_verify(task_dir)
        rejected = [r for r in report["command_results"] if r.get("rejected")]
        assert len(rejected) == 1
        assert rejected[0]["reject_reason"]
        assert report["tests_run"] == 1  # 被拒命令不计入复跑数
        assert report["verdict"] == "agree_pass"

    def test_all_unsafe_blocks(self, tmp_path):
        task_dir = _make_task(tmp_path, "task-unsafe", CALC_GOOD, verify_ok=True, commands=[UNSAFE_CMD])
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "blocked"
        assert report["tests_run"] == 0
        assert report["command_results"][0]["rejected"] is True
        assert "安全门禁" in report["blocked_reason"]


class TestJudgeHygiene:
    def test_sandbox_env_strips_api_key(self, tmp_path, monkeypatch):
        # 复跑命令执行的是候选代码，沙箱 env 不得携带密钥（judge != candidate 卫生面）
        monkeypatch.setenv("AGENT_GO_API_KEY", "sk-test-secret")
        cmd = "python3 -c \"import os; assert 'AGENT_GO_API_KEY' not in os.environ\""
        task_dir = _make_task(tmp_path, "task-env", CALC_GOOD, verify_ok=True, commands=[cmd])
        report = dual_verify.run_dual_verify(task_dir)
        assert report["verdict"] == "agree_pass"
        assert report["command_results"][0]["exit_code"] == 0


class TestSummarize:
    def test_false_success_rate_denominator_is_main_pass(self):
        reports = [
            {"task_id": "a", "verdict": "agree_pass", "main_verified": True, "oracle_present": True},
            {"task_id": "b", "verdict": "disagree_pass", "main_verified": True, "oracle_present": True},
            {"task_id": "c", "verdict": "disagree_pass", "main_verified": True, "oracle_present": True},
            {"task_id": "d", "verdict": "agree_fail", "main_verified": False, "oracle_present": True},
            {"task_id": "e", "verdict": "oracle_absent", "main_verified": None, "oracle_present": False},
        ]
        s = dual_verify.summarize(reports)
        assert s["total"] == 5
        assert s["comparable"] == 4
        assert s["disagree"] == 2
        assert s["disagree_rate"] == 0.5
        assert s["false_success"] == 2
        # 分母 = comparable 中主验证判过的任务（a/b/c）→ 2/3
        assert s["false_success_rate"] == round(2 / 3, 4)
        assert s["false_failure"] == 0
        assert [r["task_id"] for r in s["disagree_refs"]] == ["b", "c"]

    def test_rates_none_when_no_denominator(self):
        s = dual_verify.summarize(
            [
                {"task_id": "x", "verdict": "oracle_absent", "main_verified": None, "oracle_present": False},
            ]
        )
        assert s["comparable"] == 0
        assert s["false_success_rate"] is None  # 不可得，不冒充 0
        assert s["disagree_rate"] is None

    def test_empty_and_malformed_inputs(self):
        assert dual_verify.summarize([])["total"] == 0
        # 非 dict 条目被丢弃；dict 但无 verdict 记 unknown
        s = dual_verify.summarize([None, "junk", {}])
        assert s["total"] == 1
        assert s["unknown_verdicts"] == 1
