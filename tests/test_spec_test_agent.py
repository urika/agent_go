"""spec_test_agent 测试（D1-C 生成会话工具桥，roadmap §7.15 第②项）。

端到端驱动真实代码路径：真实 git worktree + 真实 pytest 子进程，
只桩掉外部 LLM 边界（call_fn），验证：

- 仓库可见性：Grep/Read 结果真的进了模型上下文
- 自验红门：RunTests 判定「未修复跑红」；跑绿/收集错误被拒
- Submit 终局红门：不充分草稿被退回，可迭代改写后通过
- 沙箱：.git / 生产代码 / 既有文件 / 越界路径 / 参照修复路径全拒
- 清理：会话结束 worktree 不留草稿文件（含失败路径）
- 绿门探针：默认关；显式开且 worktree 干净时可用，仅返回布尔与用例名
- 协议适配：OpenAI 形 tool schema 转换
"""
import json
import subprocess
from pathlib import Path

import pytest

from agent_go import spec_test_agent
from agent_go.config import DEFAULT_CONFIG


def _cfg(**overrides):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg.setdefault("spec_test", {})
    cfg["spec_test"].update(overrides)
    return cfg


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(path), capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=str(path), capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(path), capture_output=True)
    (path / "lib").mkdir(parents=True, exist_ok=True)
    (path / "tests").mkdir(parents=True, exist_ok=True)
    # 问题态：add 实现是错的（应为 a + b）
    (path / "lib" / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8")
    (path / "tests" / "test_existing.py").write_text(
        "def test_existing():\n    assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(path), capture_output=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=str(path), capture_output=True)
    return path


GOOD_TEST = ("from calc import add\n\n\n"
             "def test_add_returns_sum():\n    assert add(1, 2) == 3\n")
WEAK_TEST = "def test_always_true():\n    assert True\n"


class Scripted:
    """按脚本重放 tool_calls 的桩 LLM；记录每轮 messages 供断言。"""

    def __init__(self, steps):
        self.steps = list(steps)
        self.i = 0
        self.calls = []

    def __call__(self, messages, tools):
        self.calls.append(json.loads(json.dumps(messages)))
        if self.i >= len(self.steps):
            return ("", [], 0.0, 0, 0)
        step = self.steps[self.i]
        self.i += 1
        if step is None:
            return ("没有更多动作", [], 0.0, 0, 0)
        tool_calls = [{"id": f"t{self.i}_{j}", "name": n, "input": a}
                      for j, (n, a) in enumerate(step)]
        return ("", tool_calls, 0.0, 0, 0)

    def all_text(self) -> str:
        return json.dumps(self.calls, ensure_ascii=False)


def _tool_results(messages, tool_name):
    """粗略取出某工具的结果（按调用顺序）。"""
    return [m["content"] for m in messages if m.get("role") == "tool"]


class TestHappyPath:
    def test_reads_repo_then_submits(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("Grep", {"pattern": "def add", "path": "lib"})],
            [("Read", {"file_path": "lib/calc.py"})],
            [("WriteTest", {"file_path": "tests/test_calc_add.py", "content": GOOD_TEST})],
            [("RunTests", {"paths": "tests/test_calc_add.py"})],
            [("Submit", {})],
        ])
        draft = spec_test_agent.draft_acceptance_agentic(
            "让 add 返回两数之和", _cfg(enabled=True), logger,
            worktree=repo, call_fn=script)

        assert draft is not None, "agents 应当交付草稿"
        assert draft["agentic"] is True
        assert script.i == 5, "Submit 成功后必须立刻结束会话（不再多调模型）"
        assert [f["path"] for f in draft["files"]] == ["tests/test_calc_add.py"]
        assert "assert add(1, 2) == 3" in draft["files"][0]["content"]
        # 仓库可见性：Grep/Read 的真实内容进了上下文
        joined = script.all_text()
        assert "calc.py:1" in joined, "Grep 结果应回填到模型上下文"
        assert "return a - b" in joined, "Read 结果应回填到模型上下文"
        # 自验红门
        red = draft["self_verify"]["red"]
        assert red["red"] is True and red["verdict"] == "red"
        assert draft["self_verify"]["tool_stats"]["RunTests"] >= 1
        # 清理：worktree 不留草稿
        assert not (repo / "tests" / "test_calc_add.py").exists()

    def test_tokens_and_cost_accumulate(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")

        class CostScript(Scripted):
            def __call__(self, messages, tools):
                r = super().__call__(messages, tools)
                return (r[0], r[1], 0.01, 10, 5)

        script = CostScript([
            [("WriteTest", {"file_path": "tests/test_calc_add.py", "content": GOOD_TEST})],
            [("Submit", {})],
        ])
        draft = spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert draft is not None
        assert draft["cost_usd"] == pytest.approx(0.02)
        assert draft["agentic_turns"] >= 2


class TestRedGate:
    def test_weak_test_rejected_then_fixed(self, tmp_path, logger):
        """Submit 时跑绿 ⇒ 退回；模型改写为真红后通过。"""
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("WriteTest", {"file_path": "tests/test_calc_add.py", "content": WEAK_TEST})],
            [("Submit", {})],   # 跑绿 → 退回
            [("WriteTest", {"file_path": "tests/test_calc_add.py", "content": GOOD_TEST})],
            [("Submit", {})],
        ])
        draft = spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert draft is not None
        assert "assert add(1, 2) == 3" in draft["files"][0]["content"]
        # 第一次 Submit 的拒绝理由必须回填（错误可得性）
        assert "红门未过" in script.all_text()

    def test_collection_error_not_counted_as_red(self, tmp_path, logger):
        """收集错误（import 不存在的模块）≠ 真红：Submit 必须被退回。"""
        repo = _git_repo(tmp_path / "repo")
        bad_import = "import definitely_missing_module_xyz\n\n\ndef test_x():\n    assert True\n"
        script = Scripted([
            [("WriteTest", {"file_path": "tests/test_broken.py", "content": bad_import})],
            [("Submit", {})],   # 收集错误 → 退回
            [("Abort", {"reason": "done"})],
        ])
        draft = spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert draft is None
        assert "红门未过(collection_error)" in script.all_text()

    def test_abort_returns_none_and_cleans(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("WriteTest", {"file_path": "tests/test_calc_add.py", "content": GOOD_TEST})],
            [("Abort", {"reason": "缺信息"})],
        ])
        draft = spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert draft is None
        assert not (repo / "tests" / "test_calc_add.py").exists()

    def test_max_turns_returns_none_and_cleans(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("Read", {"file_path": "lib/calc.py"})],
            [("Read", {"file_path": "lib/calc.py"})],
            [("Read", {"file_path": "lib/calc.py"})],
        ])
        draft = spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo,
            call_fn=script, max_turns=2)
        assert draft is None
        assert (repo / "lib" / "calc.py").read_text() == "def add(a, b):\n    return a - b\n"


class TestSandboxGuards:
    def test_read_git_denied(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("Read", {"file_path": ".git/config"})],
            [("Abort", {"reason": "guard"})],
        ])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert "VCS 元数据" in script.all_text()

    def test_write_production_code_denied(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("WriteTest", {"file_path": "lib/calc.py",
                            "content": "def add(a, b):\n    return a + b\n"})],
            [("Abort", {"reason": "guard"})],
        ])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert "只允许新增测试文件" in script.all_text()
        assert (repo / "lib" / "calc.py").read_text() == "def add(a, b):\n    return a - b\n"

    def test_overwrite_existing_test_denied(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("WriteTest", {"file_path": "tests/test_existing.py", "content": WEAK_TEST})],
            [("Abort", {"reason": "guard"})],
        ])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert "禁止覆盖" in script.all_text()

    def test_path_escape_denied(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("WriteTest", {"file_path": "../escape.py", "content": WEAK_TEST})],
            [("RunTests", {"paths": "../../etc/passwd"})],
            [("Abort", {"reason": "guard"})],
        ])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        text = script.all_text()
        assert "路径非法" in text
        assert not (tmp_path / "escape.py").exists()

    def test_reference_patch_path_denied(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        patch = tmp_path / "gold.patch"
        patch.write_text("--- a/x\n+++ b/x\n", encoding="utf-8")
        (repo / "gold.patch").write_text(patch.read_text(), encoding="utf-8")
        script = Scripted([
            [("Read", {"file_path": "gold.patch"})],
            [("Abort", {"reason": "guard"})],
        ])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo,
            call_fn=script, reference_patch=str(repo / "gold.patch"))
        assert "参照修复路径" in script.all_text()

    def test_syntax_error_rejected(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("WriteTest", {"file_path": "tests/test_bad.py", "content": "def f(:\n"})],
            [("Abort", {"reason": "guard"})],
        ])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert "语法错误" in script.all_text()


class TestGreenProbe:
    PATCH = (
        "diff --git a/lib/calc.py b/lib/calc.py\n"
        "--- a/lib/calc.py\n"
        "+++ b/lib/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )

    def _patch_file(self, tmp_path):
        p = tmp_path / "gold.patch"
        p.write_text(self.PATCH, encoding="utf-8")
        return p

    def test_disabled_by_default(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([
            [("WriteTest", {"file_path": "tests/test_calc_add.py", "content": GOOD_TEST})],
            [("GreenCheck", {})],
            [("Abort", {"reason": "done"})],
        ])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script)
        assert "绿门探针未启用" in script.all_text()

    def test_probe_reports_pass_without_leaking_patch(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        patch = self._patch_file(tmp_path)
        script = Scripted([
            [("WriteTest", {"file_path": "tests/test_calc_add.py", "content": GOOD_TEST})],
            [("GreenCheck", {})],
            [("Submit", {})],
        ])
        draft = spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo,
            call_fn=script, allow_green_probe=True, reference_patch=str(patch))
        assert draft is not None
        green = draft["self_verify"]["green"]
        assert green and green["passed"] is True
        # 只回布尔/用例名，不回补丁内容
        assert "return a + b" not in script.all_text()

    def test_probe_refuses_dirty_worktree(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        (repo / "dirty.txt").write_text("x", encoding="utf-8")
        patch = self._patch_file(tmp_path)
        script = Scripted([
            [("WriteTest", {"file_path": "tests/test_calc_add.py", "content": GOOD_TEST})],
            [("GreenCheck", {})],
            [("Abort", {"reason": "done"})],
        ])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo,
            call_fn=script, allow_green_probe=True, reference_patch=str(patch))
        assert "非干净" in script.all_text()


class TestProtocolAndInputs:
    def test_feedback_injected_into_first_message(self, tmp_path, logger):
        repo = _git_repo(tmp_path / "repo")
        script = Scripted([[("Abort", {"reason": "x"})]])
        spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree=repo, call_fn=script,
            feedback="绿门（参照修复上必须全部通过）: t.py rc=1")
        first = script.calls[0][0]["content"]
        assert "上一轮门失败证据" in first
        assert "rc=1" in first

    def test_openai_tool_schema_conversion(self):
        tools = spec_test_agent._tool_definitions(allow_green=False)
        out = spec_test_agent._tools_for_provider(tools, "openai")
        assert all(t["type"] == "function" for t in out)
        names = [t["function"]["name"] for t in out]
        assert "WriteTest" in names and "RunTests" in names and "Submit" in names
        # 不暴露通用 Bash
        assert "Bash" not in names

    def test_missing_worktree_fails_open(self, logger):
        assert spec_test_agent.draft_acceptance_agentic(
            "需求", _cfg(enabled=True), logger, worktree="/nonexistent-xyz") is None
