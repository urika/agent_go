"""AG-2 验证机械前置层测试：MechanicalGate + ChainEvalStrategy。"""

import logging
import subprocess
import time

import pytest

import agent_go.evaluator as evaluator_mod
import agent_go.verify_chain as verify_chain
from agent_go.verify_chain import ChainEvalStrategy, MechanicalGate


@pytest.fixture
def logger():
    return logging.getLogger("test_verify_chain")


class TestMechanicalGate:
    def test_empty_diff_fails(self):
        v = MechanicalGate().verify("", "修复登录模块")
        assert v["passed"] is False
        rules = {c["rule_name"]: c for c in v["checks"]}
        assert rules["non_empty_diff"]["passed"] is False
        assert "empty diff" in rules["non_empty_diff"]["detail"]

    def test_whitespace_diff_fails(self):
        assert MechanicalGate().verify("   \n  ", "task")["passed"] is False

    def test_valid_diff_passes(self):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
        v = MechanicalGate().verify(diff, "修复 a.py 的逻辑")
        assert v["passed"] is True

    def test_non_diff_content_passes(self):
        # 非 diff 类输出（text 任务）只要有内容即合法（与上游同规则）
        assert MechanicalGate().verify("一些文本输出", "task")["passed"] is True

    def test_topic_relevance_advisory_never_blocks(self, logger):
        # 中文描述关键词与 diff 无重叠 → 只记 advisory，不拦截
        v = MechanicalGate().verify("--- a/x.py\n+++ b/x.py\n", "修复登录模块的认证逻辑", logger)
        assert v["passed"] is True
        advisory = [c for c in v["checks"] if c["rule_name"] == "topic_relevance"]
        assert advisory and advisory[0]["passed"] is True
        assert "advisory" in advisory[0]["detail"]

    def test_first_failure(self):
        v = MechanicalGate().verify("", "task")
        assert "empty diff" in MechanicalGate.first_failure(v)
        ok = MechanicalGate().verify("content", "task")
        assert MechanicalGate.first_failure(ok) == "mechanical_check_failed"


class TestChainEvalStrategy:
    def _subtask(self):
        return {"id": "s1", "title": "修复登录", "description": "修复登录模块"}

    def test_empty_diff_short_circuits_zero_cost(self, monkeypatch, tmp_path, logger):
        called = []
        monkeypatch.setattr(evaluator_mod, "_get_worktree_diff",
                            lambda wt, base_commit="": "")
        monkeypatch.setattr(evaluator_mod, "_default_semantic_eval",
                            lambda *a, **kw: called.append(1) or {"passed": True})

        result = ChainEvalStrategy()(self._subtask(), tmp_path, "pytest -q",
                                     [], {}, logger)
        assert result["passed"] is False
        assert result["cost_usd"] == 0.0
        assert result["confidence"] == 1.0
        assert result["reason"].startswith("[mechanical]")
        assert called == [], "机械闸拦截时不得发起 LLM 调用"

    def test_pass_delegates_to_default(self, monkeypatch, tmp_path, logger):
        diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
        monkeypatch.setattr(evaluator_mod, "_get_worktree_diff",
                            lambda wt, base_commit="": diff)
        sentinel = {"passed": True, "confidence": 0.9, "reason": "ok",
                    "suggestions": "", "cost_usd": 0.01, "latency_ms": 100}
        monkeypatch.setattr(evaluator_mod, "_default_semantic_eval",
                            lambda *a, **kw: dict(sentinel))

        result = ChainEvalStrategy()(self._subtask(), tmp_path, "pytest -q",
                                     [], {}, logger)
        assert result["passed"] is True
        assert result["cost_usd"] == 0.01
        # 机械检查痕迹附加（审计），不改结论
        assert "mechanical_checks" in result
        assert all(c["passed"] for c in result["mechanical_checks"])

    def test_diff_base_prefers_pre_work_head(self, monkeypatch, tmp_path, logger):
        seen = {}

        def fake_diff(wt, base_commit=""):
            seen["base"] = base_commit
            return "--- a/a.py\n+++ b/a.py\n"

        monkeypatch.setattr(evaluator_mod, "_get_worktree_diff", fake_diff)
        monkeypatch.setattr(evaluator_mod, "_default_semantic_eval",
                            lambda *a, **kw: {"passed": True})
        ChainEvalStrategy()(self._subtask(), tmp_path, "v", [],
                            {"_pre_work_head": "abc123", "_base_commit": "root"}, logger)
        assert seen["base"] == "abc123"


class TestStrategyRegistration:
    def test_chain_registered(self):
        names = [s["name"] for s in evaluator_mod.list_strategies()]
        assert "chain" in names

    def test_evaluate_routes_to_chain(self, monkeypatch, tmp_path, logger):
        monkeypatch.setattr(evaluator_mod, "_get_worktree_diff",
                            lambda wt, base_commit="": "")
        monkeypatch.setattr(evaluator_mod, "_default_semantic_eval",
                            lambda *a, **kw: {"passed": True})
        result = evaluator_mod.evaluate(
            {"id": "s1", "title": "t", "description": "d"},
            tmp_path, "pytest -q", [],
            {"evaluator": {"strategy": "chain"}}, logger)
        assert result["passed"] is False  # 空 diff 被机械闸拦截
        assert result["cost_usd"] == 0.0


# ═══════════════════════════════════════════════════════════
# run_external_scanners 并行化（ThreadPoolExecutor）用例
# ═══════════════════════════════════════════════════════════

class TestRunExternalScannersParallel:
    """并行扫描器：加速比 / 超时隔离 / 结构一致 / 空列表 / 缺键容错。"""

    _KEYS = {"name", "command", "exit_code", "passed", "blocking",
             "duration_sec", "stderr_tail", "status"}

    @staticmethod
    def _config(*entries):
        return {"verification": {"scanners": list(entries)}}

    @staticmethod
    def _fake_run(delay=0.0, fail=None):
        """替换 _run_scanner_command 的假子进程：sleep 模拟耗时，fail 指定命令抛异常。"""
        def run(command, cwd, timeout):
            if delay:
                time.sleep(delay)
            if fail and fail in command:
                raise RuntimeError(f"boom on {command}")
            return 0, ""
        return run

    def test_parallel_wallclock_much_less_than_serial(self, monkeypatch, tmp_path):
        # 3 个扫描器各 sleep 0.3s：串行≈0.9s，并行（≤3 workers）≈0.3s；
        # 阈值 0.7s 留余量，慢 CI 上仍稳定
        monkeypatch.setattr(verify_chain, "_run_scanner_command",
                            self._fake_run(delay=0.3))
        cfg = self._config(*({"name": f"s{i}", "command": "pytest -q"} for i in range(3)))
        t0 = time.time()
        out = verify_chain.run_external_scanners(cfg, tmp_path)
        elapsed = time.time() - t0
        assert elapsed < 0.7, f"并行未生效：elapsed={elapsed:.2f}s"
        assert out["all_passed"] is True
        assert [r["name"] for r in out["results"]] == ["s0", "s1", "s2"]

    def test_timeout_entry_isolated_others_normal(self, monkeypatch, tmp_path):
        # entry 自带 timeout 优先：bandit 超时，pip-audit 正常返回
        def run(command, cwd, timeout):
            if "bandit" in command:
                raise subprocess.TimeoutExpired(cmd=command, timeout=timeout)
            time.sleep(0.05)
            return 0, "clean"
        monkeypatch.setattr(verify_chain, "_run_scanner_command", run)
        cfg = self._config(
            {"name": "bandit", "command": "python3 -m bandit -r agent_go", "timeout": 1},
            {"name": "pip-audit", "command": "pytest -q"},
        )
        out = verify_chain.run_external_scanners(cfg, tmp_path)
        bandit, audit = out["results"]
        assert bandit["status"] == "timeout"
        assert "timeout" in bandit["stderr_tail"]
        assert bandit["passed"] is False
        assert audit["status"] == "executed" and audit["passed"] is True
        assert out["all_passed"] is False
        assert out["blocking_failed"] is False

    def test_entry_timeout_field_takes_priority_over_global(self, monkeypatch, tmp_path):
        seen = {}
        def run(command, cwd, timeout):
            seen["timeout"] = timeout
            return 0, ""
        monkeypatch.setattr(verify_chain, "_run_scanner_command", run)
        cfg = self._config({"name": "x", "command": "pytest -q", "timeout": 7})
        verify_chain.run_external_scanners(cfg, tmp_path, timeout=120)
        assert seen["timeout"] == 7
        # 非法 timeout（非正数/类型错）→ 回退全局 timeout
        cfg2 = self._config({"name": "x", "command": "pytest -q", "timeout": 0})
        verify_chain.run_external_scanners(cfg2, tmp_path, timeout=55)
        assert seen["timeout"] == 55

    def test_exception_entry_recorded_as_error(self, monkeypatch, tmp_path):
        monkeypatch.setattr(verify_chain, "_run_scanner_command",
                            self._fake_run(fail="pytest -q"))
        cfg = self._config(
            {"name": "bad", "command": "pytest -q"},
            {"name": "ok", "command": "pytest tests -q"},
        )
        out = verify_chain.run_external_scanners(cfg, tmp_path)
        bad = next(r for r in out["results"] if r["name"] == "bad")
        ok = next(r for r in out["results"] if r["name"] == "ok")
        assert bad["status"] == "error" and "RuntimeError" in bad["stderr_tail"]
        assert ok["status"] == "executed" and ok["passed"] is True

    def test_structure_identical_to_serial_shape(self, monkeypatch, tmp_path):
        # 聚合顶层键 + 每条结果键集与串行版逐字段兼容（rejected 条目额外带 reason）
        monkeypatch.setattr(verify_chain, "_run_scanner_command", self._fake_run())
        cfg = self._config(
            {"name": "ok", "command": "pytest -q", "blocking": True},
            {"name": "unsafe", "command": "rm -rf /tmp/x"},
        )
        out = verify_chain.run_external_scanners(cfg, tmp_path)
        assert set(out.keys()) == {"results", "all_passed", "blocking_failed"}
        for r in out["results"]:
            assert self._KEYS <= set(r.keys())
        ok, unsafe = out["results"]
        assert ok["status"] == "executed" and ok["passed"] is True
        assert unsafe["status"] == "rejected" and "reason" in unsafe
        assert out["all_passed"] is False
        assert out["blocking_failed"] is False  # rejected 非 blocking

    def test_empty_scanners_zero_threadpool(self, monkeypatch, tmp_path):
        # 空列表/缺键/类型错 → 同形空聚合，不创建线程池、不起子进程
        def boom(*a, **kw):
            raise AssertionError("空 scanners 不得执行子进程")
        monkeypatch.setattr(verify_chain, "_run_scanner_command", boom)
        monkeypatch.setattr(verify_chain, "ThreadPoolExecutor", boom)
        for cfg in ({}, {"verification": {}},
                    {"verification": {"scanners": []}},
                    {"verification": {"scanners": "not-a-list"}},
                    {"verification": {"scanners": [None, 42]}}):
            out = verify_chain.run_external_scanners(cfg, tmp_path)
            assert out == {"results": [], "all_passed": True, "blocking_failed": False}

    def test_missing_keys_tolerated(self, monkeypatch, tmp_path):
        # 缺 name → scanner-N 默认名；缺 command → 空命令被白名单拒绝；
        # 缺 blocking → False；缺 timeout → 全局 timeout
        monkeypatch.setattr(verify_chain, "_run_scanner_command", self._fake_run())
        cfg = self._config({}, {"name": "named-no-cmd"})
        out = verify_chain.run_external_scanners(cfg, tmp_path)
        first, second = out["results"]
        # 缺 name 的条目用默认名 scanner-1；空命令被白名单拒绝
        assert first["name"] == "scanner-1" and first["status"] == "rejected"
        assert first["blocking"] is False
        # 有 name 无 command：名字取显式值，空命令同样拒绝
        assert second["name"] == "named-no-cmd" and second["status"] == "rejected"
        # 缺 blocking → False；缺 timeout → 全局 timeout（正常执行路径）
        cfg2 = self._config({"name": "plain", "command": "pytest -q"})
        out2 = verify_chain.run_external_scanners(cfg2, tmp_path)
        plain = out2["results"][0]
        assert plain["blocking"] is False and plain["status"] == "executed"

    def test_scanner_verdict_timeout_status(self):
        # timeout 状态与 error 同口径：blocking → fail（fail-closed），非 blocking → skipped
        from agent_go.verify_chain import scanner_verdict
        assert scanner_verdict({"status": "timeout", "blocking": True}) == "fail"
        assert scanner_verdict({"status": "timeout", "blocking": False}) == "skipped"

    def test_results_preserve_entry_order_under_parallel(self, monkeypatch, tmp_path):
        # 乱序完成（反向 sleep）下结果仍按 entry 顺序回填
        def run(command, cwd, timeout):
            idx = int(command.split("num")[-1])
            time.sleep((4 - idx) * 0.05)
            return 0, ""
        monkeypatch.setattr(verify_chain, "_run_scanner_command", run)
        # command 尾号与 idx 对应：s1→num1 … s4→num4（反向 sleep 制造乱序完成）
        cfg = self._config(*({"name": f"s{i}", "command": f"pytest -q num{i}"} for i in range(1, 5)))
        out = verify_chain.run_external_scanners(cfg, tmp_path)
        assert [r["name"] for r in out["results"]] == ["s1", "s2", "s3", "s4"]
        assert all(r["passed"] for r in out["results"])
