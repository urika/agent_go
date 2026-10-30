"""spec_test D1-C v0.2 改造测试（feedback 回喂＋覆盖面约束＋交付前静态自检）。

出典：swe-eval gencontract 冒烟 H-GC1 判负＋桌面复算绿门 0/3（重生成=盲重掷，
根因=draft_acceptance 无失败证据回喂通道）——agent_go roadmap §7.15 登记块
（4d5d1db）三项改造的接口层测试。
"""
import json

import pytest

from agent_go import spec_test
from agent_go.config import DEFAULT_CONFIG


def _cfg(**overrides):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg.setdefault("spec_test", {})
    cfg["spec_test"].update(overrides)
    return cfg


def _payload(files=None):
    return {
        "notes": "验收草稿",
        "files": files if files is not None else [
            {"path": "test_acceptance_foo.py",
             "content": "def test_foo_behaves():\n    assert True\n"},
        ],
        "commands": ["pytest test_acceptance_foo.py -v"],
    }


class TestFeedbackInjection:
    def test_feedback_injected_into_user_message(self, logger, monkeypatch):
        """feedback 非空 ⇒ 注入「上轮门失败证据」节，且位于任务需求之后。"""
        captured = {}

        def fake_call(config, messages, log, role=None):
            captured["messages"] = messages
            return json.dumps(_payload())

        monkeypatch.setattr("agent_go.api.call_api", fake_call)
        spec_test.draft_acceptance(
            "任务需求文本", _cfg(enabled=True), logger,
            feedback="绿门未过: test_x.py: rc=1（参照修复上未全绿）")
        user = captured["messages"][1]["content"]
        assert "上轮门失败证据" in user
        assert "rc=1" in user
        assert "本轮必须针对性修正" in user
        assert user.index("## 任务需求") < user.index("## 上轮门失败证据")

    def test_no_feedback_no_section(self, logger, monkeypatch):
        """feedback 空串（首轮）⇒ 不出现回喂节。"""
        captured = {}

        def fake_call(config, messages, log, role=None):
            captured["messages"] = messages
            return json.dumps(_payload())

        monkeypatch.setattr("agent_go.api.call_api", fake_call)
        spec_test.draft_acceptance("任务", _cfg(enabled=True), logger)
        assert "上轮门失败证据" not in captured["messages"][1]["content"]

    def test_feedback_recorded_in_draft(self, logger, monkeypatch):
        """feedback 透传记录进 draft（A/B 与审计面）。"""
        captured = {}

        def fake_call(config, messages, log, role=None):
            captured["messages"] = messages
            return json.dumps(_payload())

        monkeypatch.setattr("agent_go.api.call_api", fake_call)
        draft = spec_test.draft_acceptance(
            "任务", _cfg(enabled=True), logger, feedback="红门未全部跑红: t.py")
        assert draft is not None
        assert draft.get("feedback_sha256")


class TestSelfCheck:
    def test_syntax_error_file_stripped(self, logger, monkeypatch):
        """语法不可编译文件在交付前被剔除（收集错误毒杀前置拦截）。"""
        monkeypatch.setattr("agent_go.api.call_api", lambda *a, **k: json.dumps(
            _payload(files=[
                {"path": "test_good.py", "content": "def test_ok():\n    assert True\n"},
                {"path": "test_bad.py", "content": "def test_broken(:\n    pass\n"},
            ])))
        draft = spec_test.draft_acceptance("任务", _cfg(enabled=True), logger)
        assert draft is not None
        paths = [f["path"] for f in draft["files"]]
        assert paths == ["test_good.py"]
        assert len(draft["self_check"]["rejected"]) == 1
        assert "SyntaxError" in draft["self_check"]["rejected"][0]

    def test_all_files_bad_fails_open(self, logger, monkeypatch):
        """全部文件语法错误 ⇒ fail-open 返回 None（与既有降级语义一致）。"""
        monkeypatch.setattr("agent_go.api.call_api", lambda *a, **k: json.dumps(
            _payload(files=[
                {"path": "test_bad.py", "content": "not even python(((\n"},
            ])))
        assert spec_test.draft_acceptance("任务", _cfg(enabled=True), logger) is None

    def test_non_test_dict_files_passthrough(self, logger, monkeypatch):
        """list 形态 files（F3 双形兼容）同样过自检。"""
        monkeypatch.setattr("agent_go.api.call_api", lambda *a, **k: json.dumps(
            _payload(files=[
                {"path": "test_a.py", "content": "def test_a():\n    assert 1\n"},
                {"path": "test_b.py", "content": "def test_b(:\n    assert 1\n"},
            ])))
        draft = spec_test.draft_acceptance("任务", _cfg(enabled=True), logger)
        assert draft is not None
        assert [f["path"] for f in draft["files"]] == ["test_a.py"]


class TestCoverageConstraint:
    def test_system_prompt_has_coverage_rule(self):
        """覆盖面约束（规则 10）在系统提示中：逐行为覆盖/多文件倾向/行为断言。"""
        from agent_go.spec_test import _DRAFT_SYSTEM
        assert "逐条覆盖" in _DRAFT_SYSTEM
        assert "多个测试文件" in _DRAFT_SYSTEM
        assert "外部可见行为" in _DRAFT_SYSTEM
