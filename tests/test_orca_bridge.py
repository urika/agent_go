"""Orca 交互面整合（agent_go/orca_bridge.py，ADR-027）。

对应 ADR §5.1 的单测清单与 §5.2 的禁用态回归：D1 寻址与降级、D2 七种门情形、
D3 停靠超时与 Web 台探测、D10 fixture 隔离、D12 依赖与度量。

全部 orca 调用走替身：测试不调用真实的 orca 命令，也不写任何 Orca 数据。
"""
from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_go.orca_bridge as ob
import agent_go.web_confirm as wc
from agent_go import events, notify

ON = {"orca": {"enabled": True}}
OFF: dict = {}
LINK = "http://127.0.0.1:8091/#task=task-a"
TRACE_WHITELIST = {"gate_kind", "event", "gate_seq", "task_id", "sub_id", "done", "total", "deep_link"}


class FakeOrca:
    """替身 orca 命令：记录每次调用的 argv 与关键字参数，按登记的路径应答 worktree show。"""

    def __init__(self, registered=()):
        self.calls = []
        self.registered = {str(path) for path in registered}
        self.hang_sets = 0          # 接下来这么多次 worktree set 超时
        self.version = ""
        self.help_text = ""

    def __call__(self, command, **kwargs):
        self.calls.append({"argv": list(command), "kwargs": kwargs})
        if command == ["orca", "--version"]:
            return SimpleNamespace(returncode=0, stdout=self.version, stderr="")
        if command[1:3] == ["worktree", "set"] and self.hang_sets > 0:
            self.hang_sets -= 1
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
        if "--help" in command:
            return SimpleNamespace(returncode=0, stdout=self.help_text, stderr="")
        if command[1:3] == ["worktree", "show"]:
            path = command[command.index("--worktree") + 1][len("path:"):]
            if path not in self.registered:
                body = {"ok": False, "error": {"code": "selector_not_found", "message": "no such worktree"}}
            else:
                body = {"ok": True, "result": {"worktree": {"id": f"r1::{path}"}}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(body), stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True}), stderr="")

    # ── 读取调用记录 ──
    def sets(self):
        return [call["argv"] for call in self.calls if call["argv"][1:3] == ["worktree", "set"]]

    def fields(self, argv):
        at = argv.index
        return {"selector": argv[at("--worktree") + 1], "comment": argv[at("--comment") + 1],
                "status": argv[at("--workspace-status") + 1], "unread": "--unread" in argv}


@pytest.fixture
def fake(monkeypatch):
    fake = FakeOrca()
    monkeypatch.setattr(ob.subprocess, "run", fake)
    ob._CARD_IDS.clear()
    yield fake
    ob._CARD_IDS.clear()


@pytest.fixture
def task_dir(tmp_path, monkeypatch):
    """一个任务目录，并让 AGENT_GO_DIR 指向它的上一级（重放扫描 task-* 用）。"""
    (tmp_path / "task-a").mkdir()
    monkeypatch.setattr(ob, "AGENT_GO_DIR", tmp_path)
    return tmp_path / "task-a"


@pytest.fixture
def no_web(monkeypatch):
    """测试机上可能真有 Web 台在跑：一律当作不可达，探测结果只由各用例自己决定。"""
    monkeypatch.setattr(ob, "probe_web", lambda config, timeout=1.5: True)


def _meta(status="DELIVERY_READY", results=(("s1", "completed"), ("s2", "completed"))):
    return {
        "task_id": "task-a", "task": "重构通知模块", "repo": "/repo", "status": status,
        "subtasks": [{"id": "s1", "title": "解析边界"}, {"id": "s2", "title": "写测试"}],
        "results": [{"subtask_id": sid, "status": st} for sid, st in results],
    }


def _ctx(td, meta, **extra):
    results_map = {r["subtask_id"]: dict(r) for r in meta.get("results", [])}
    return dict({"meta": meta, "results_map": results_map, "task_dir": str(td)}, **extra)


def _orca_calls(fake):
    """只看 orca 命令：替身也会记下既有的桌面通知（osascript），那不是整合的一部分。"""
    return [call for call in fake.calls if call["argv"][0] == "orca"]


def _rows(td, etype):
    return [e for e in events.read_events(str(td)) if e.get("type") == etype]


def _captured_gates(monkeypatch):
    seen = []
    monkeypatch.setattr(notify, "notify_event", lambda event, context, config: seen.append((event, context)))
    return seen


# ═══════════════════════════════════════════════════════════════
# D9 禁用态：零调用
# ═══════════════════════════════════════════════════════════════


class TestDisabledState:
    def test_no_orca_command_and_no_trace_when_disabled(self, task_dir, fake):
        notify.notify_event("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY")), OFF)
        assert _orca_calls(fake) == [], "既有通知照发，但没有一条 orca 命令"
        assert events.read_events(str(task_dir)) == []

    def test_hooks_are_none_when_disabled(self, task_dir):
        assert ob.park_hook(task_dir, OFF, kind="plan") is None
        assert ob.park_context(OFF, task="x", repo="/repo") is None
        assert ob.config_problem(OFF) is None
        assert ob.config_problem({"orca": {"enabled": True}, "effects": {"enabled": True}}) is None

    def test_pipeline_end_and_resume_do_nothing_when_disabled(self, task_dir, fake, monkeypatch):
        gates = _captured_gates(monkeypatch)
        ob.on_pipeline_end(task_dir, _meta(), "on_complete", [], OFF)
        ob.on_pipeline_end(task_dir, _meta("VERIFICATION_FAILED", (("s1", "failed"),)), "on_failed", [], OFF)
        ob.on_review_decision(task_dir, "task-a", "approved", OFF)
        ob.on_resume(task_dir, "task-a", OFF)
        assert gates == [] and _orca_calls(fake) == []

    def test_parked_file_is_byte_identical_without_context(self, task_dir, monkeypatch):
        seen = {}

        def decide(_seconds):
            # 轮询的间隙读停靠文件，然后以「人批准了」应答
            if "pending" not in seen:
                seen["pending"] = json.loads((task_dir / wc.PENDING_FILE).read_text(encoding="utf-8"))
                (task_dir / wc.DECISION_FILE).write_text(json.dumps({"stage": "plan", "decision": "Y"}))

        monkeypatch.setattr(wc, "time", SimpleNamespace(time=time.time, sleep=decide))
        decision = wc.web_confirm("plan", {"steps": []}, task_dir, logging.getLogger("t"), timeout=5)
        assert decision == "Y"
        assert set(seen["pending"]) == {"stage", "payload", "ts", "timeout_sec"}

    def test_parked_file_carries_repo_and_task_only_when_enabled(self, task_dir, monkeypatch):
        seen = {}

        def decide(_seconds):
            if "pending" not in seen:
                seen["pending"] = json.loads((task_dir / wc.PENDING_FILE).read_text(encoding="utf-8"))
                (task_dir / wc.DECISION_FILE).write_text(json.dumps({"stage": "plan", "decision": "Y"}))

        monkeypatch.setattr(wc, "time", SimpleNamespace(time=time.time, sleep=decide))
        wc.web_confirm("plan", {}, task_dir, logging.getLogger("t"), timeout=5,
                       park_context=ob.park_context(ON, task="给通知模块加开关", repo="/repo"))
        assert (seen["pending"]["repo"], seen["pending"]["task"]) == ("/repo", "给通知模块加开关")


# ═══════════════════════════════════════════════════════════════
# D1 投影
# ═══════════════════════════════════════════════════════════════


class TestProjection:
    def test_calls_are_argv_arrays_on_local_environment(self, task_dir, fake):
        fake.registered.add("/repo")
        ob.project_event("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY")), ON)
        assert fake.calls, "应有 orca 调用"
        for call in fake.calls:
            assert isinstance(call["argv"], list) and call["argv"][0] == "orca"
            assert not call["kwargs"].get("shell"), "不能经 shell"
            env_at = call["argv"].index("--environment")
            assert call["argv"][env_at + 1] == "local"
            assert call["argv"][-1] == "--json"
            assert call["kwargs"]["timeout"] == ob.COMMAND_TIMEOUT_SEC

    @pytest.mark.parametrize("label_setup, expected", [
        (("ACCEPTED_DELIVERY", (("s1", "completed"), ("s2", "completed"))),
         ("completed", False, "已交付 2/2")),
        (("CANCELLED", ()), ("completed", False, "已取消 0/2")),
        (("DELIVERY_READY", (("s1", "completed"), ("s2", "completed"))),
         ("in-review", True, "待评审 2/2")),
        (("VERIFICATION_FAILED", (("s1", "failed"), ("s2", "completed"))),
         ("in-progress", True, "待处理：失败 1/2")),
        (("BLOCKED", (("s1", "failed"), ("s2", "blocked"))),
         ("in-progress", True, "待处理：阻断 0/2")),
        (("PAUSED", ()), ("in-progress", False, "已暂停 0/2")),
        (("EXECUTING", ()), ("in-progress", False, "执行中 0/2")),
    ])
    def test_stage_mapping_follows_requirement_10_2(self, task_dir, fake, label_setup, expected):
        """§10.2 的映射表：stage → (看板状态, 未读, 评论)。"""
        fake.registered.add("/repo")
        status, results = label_setup
        ob.project_event("on_complete", _ctx(task_dir, _meta(status, results)), ON)
        fields = ob_fake_fields(fake)[0]
        assert fields["selector"] == "id:r1::/repo"
        assert (fields["status"], fields["unread"]) == (expected[0], expected[1])
        assert fields["comment"] == f"agent_go 重构通知模块: {expected[2]}" + (f" {LINK}" if expected[1] else "")

    def test_subtask_event_targets_that_subtasks_card(self, task_dir, fake):
        work = task_dir / "s1" / "work"
        fake.registered.update({"/repo", str(work)})
        ob.project_event("subtask_failed", {
            "task_dir": str(task_dir), "meta": _meta("VERIFICATION_FAILED", (("s1", "failed"),)),
            "subtask": {"id": "s1", "title": "解析边界"},
            "result": {"status": "failed", "failure_reason": "x"},
        }, ON)
        fields = ob_fake_fields(fake)
        assert len(fields) == 1
        assert fields[0]["selector"] == f"id:r1::{work}"
        assert (fields[0]["status"], fields[0]["unread"]) == ("in-progress", True)
        assert fields[0]["comment"] == f"agent_go 解析边界: 失败 {LINK}"

    def test_task_failure_projects_main_card_and_each_failed_subtask(self, task_dir, fake):
        meta = _meta("VERIFICATION_FAILED", (("s1", "failed"), ("s2", "blocked")))
        fake.registered.update({"/repo", str(task_dir / "s1" / "work"), str(task_dir / "s2" / "work")})
        ob.project_event("on_failed", _ctx(task_dir, meta), ON)
        fields = ob_fake_fields(fake)
        assert [f["selector"] for f in fields] == [
            "id:r1::/repo", f"id:r1::{task_dir / 's1' / 'work'}", f"id:r1::{task_dir / 's2' / 'work'}"]
        assert fields[0]["comment"] == f"agent_go 重构通知模块: 待处理：失败 0/2 {LINK}"
        assert fields[1]["comment"] == f"agent_go 解析边界: 失败 {LINK}"
        assert fields[2]["comment"] == f"agent_go 写测试: 阻断 {LINK}"

    def test_unregistered_repo_only_warns(self, task_dir, fake, caplog):
        with caplog.at_level(logging.WARNING, logger="agent_go.orca_bridge"):
            ob.project_event("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY")), ON)
        assert fake.sets() == []
        assert "未登记" in caplog.text
        assert _rows(task_dir, "orca_projection")[0]["data"]["ok"] is True

    def test_fixture_target_is_never_projected(self, task_dir, fake, caplog):
        """D10：评测 fixture 不得被采用为 agent 工作区，也不接收投影。"""
        fixture_repo = "/work/agent_go/eval_suite/fixtures/task-mgr"
        fake.registered.add(fixture_repo)
        meta = dict(_meta("ACCEPTED_DELIVERY"), repo=fixture_repo)
        with caplog.at_level(logging.WARNING, logger="agent_go.orca_bridge"):
            ob.project_event("on_complete", _ctx(task_dir, meta), ON)
        assert _orca_calls(fake) == [] and "fixture" in caplog.text

    def test_comment_is_one_line_and_at_most_200_chars(self):
        long = ob.comment("标" * 300, "待处理：失败 1/2", link="http://x/" + "a" * 100)
        assert len(long) <= ob.COMMENT_MAX and "\n" not in long
        assert long.startswith("agent_go " + "标" * ob.NAME_MAX + ": "), "短名截到 16 个字符"
        capped = ob.comment("n" * 16, "待处理：" + "x" * 400, link="http://x/")
        assert len(capped) == ob.COMMENT_MAX
        body = ob.comment("多行\n任务\t文本", "已交付 3/3")
        assert body == "agent_go 多行 任务 文本: 已交付 3/3"
        assert len(ob.short_name("x" * 100, "task-a")) == ob.NAME_MAX

    def test_hanging_call_degrades_and_stops_at_first_target(self, task_dir, fake):
        meta = _meta("VERIFICATION_FAILED", (("s1", "failed"), ("s2", "completed")))
        fake.registered.update({"/repo", str(task_dir / "s1" / "work")})
        fake.hang_sets = 1
        with pytest.raises(ob.OrcaError) as info:
            ob.project_event("on_failed", _ctx(task_dir, meta), ON)
        assert info.value.code == "timeout"
        # 第一个目标失败就停：没有再去解析或写子任务的卡片
        assert len(fake.calls) == 2
        row = _rows(task_dir, "orca_projection")[0]
        assert row["data"]["ok"] is False and "超时" in row["data"]["error"]

    def test_inline_delivery_never_raises_on_orca_failure(self, task_dir, fake):
        fake.registered.add("/repo")
        fake.hang_sets = 5
        notify.notify_event("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY")), ON)   # 不抛
        assert _rows(task_dir, "orca_projection")[0]["data"]["ok"] is False

    def test_projection_does_not_depend_on_notify_being_on(self, task_dir, fake):
        fake.registered.add("/repo")
        config = dict(ON, behavior={"notify_on_complete": False})
        notify.notify_event("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY")), config)
        assert ob_fake_fields(fake)[0]["status"] == "completed"

    def test_orca_channel_narrows_events_and_companion_rule(self, task_dir, fake):
        fake.registered.add("/repo")
        config = dict(ON, notify={"enabled": False, "channels": [{"type": "orca", "events": ["on_gate"]}]})
        ob.project_event("on_complete", _ctx(task_dir, _meta()), config)
        assert fake.sets() == [], "on_complete 不在挑选范围内"
        ob.project_event("on_gate", {"task_id": "task-a", "task": "x", "repo": "/repo", "task_dir": str(task_dir),
                                     "gate_kind": "review", "phase": "raised", "gate_seq": 1, "total": 2, "done": 2},
                         config)
        assert ob_fake_fields(fake)[0]["comment"].endswith("待评审 2/2 http://127.0.0.1:8091/#task=task-a")

    def test_companion_event_carries_projection_for_failure_gates(self, task_dir, fake):
        fake.registered.update({"/repo", str(task_dir / "s1" / "work")})
        meta = _meta("VERIFICATION_FAILED", (("s1", "failed"), ("s2", "completed")))
        notify.notify_event("on_failed", _ctx(task_dir, meta), ON)
        ob.project_event("on_gate", {"task_id": "task-a", "repo": "/repo", "task_dir": str(task_dir),
                                     "gate_kind": "failed", "phase": "raised", "gate_seq": 1}, ON)
        assert len(fake.sets()) == 2, "on_gate 自己的那份不重复投：任务级事件已经投过主卡与子卡"

    def test_effects_keep_projection_and_other_channels_apart(self, task_dir, fake, monkeypatch, tmp_path):
        fake.registered.add("/repo")
        import time as time_mod
        from agent_go import effects
        monkeypatch.setattr(effects, "AGENT_GO_DIR", tmp_path)
        delivered = []
        monkeypatch.setattr(notify, "_send_command",
                            lambda payload, channel, timeout: delivered.append(channel["command"]))
        config = dict(ON, effects={"enabled": True},
                      notify={"channels": [{"type": "command", "command": "echo hi"}]})
        fake.hang_sets = 2
        notify.notify_event("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY")), config)
        assert delivered == ["echo hi"]
        pending = {row["kind"]: row for row in effects.pending(config=config)}
        assert set(pending) == {"orca"} and pending["orca"]["attempts"] == 1
        assert pending["orca"]["key"].startswith("on_complete:") and pending["orca"]["key"].endswith(":orca")
        later = time_mod.time() + 600
        effects.drain(config=config, now=later)           # 第二次仍失败：其他通道不重发
        assert delivered == ["echo hi"] and pending["orca"]["attempts"] == 1
        assert effects.pending(config=config)[0]["attempts"] == 2
        effects.drain(config=config, now=later + 600)     # Orca 恢复：补投成功，行出队
        assert delivered == ["echo hi"] and len(fake.sets()) == 3
        assert effects.pending(config=config) == []


def ob_fake_fields(fake):
    return [fake.fields(argv) for argv in fake.sets()]


# ═══════════════════════════════════════════════════════════════
# D2 人工门事件
# ═══════════════════════════════════════════════════════════════


class TestGateEvents:
    def test_park_raise_then_decision_clears(self, task_dir, fake, no_web, monkeypatch):
        gates = _captured_gates(monkeypatch)
        hook = ob.park_hook(task_dir, ON, kind="plan", total=3, task="给通知模块加开关", repo="/repo")
        (task_dir / wc.DECISION_FILE).write_text(json.dumps({"stage": "plan", "decision": "Y"}))
        decision = wc.web_confirm("plan", {"steps": [1, 2, 3]}, task_dir, logging.getLogger("t"),
                                  timeout=5, on_gate=hook)
        assert decision == "Y"
        raised, cleared = _rows(task_dir, "gate_raised"), _rows(task_dir, "gate_cleared")
        assert [r["data"]["gate_seq"] for r in (raised[0], cleared[0])] == [1, 1]
        assert [g[1]["phase"] for g in gates] == ["raised", "cleared"]
        assert gates[1][1]["decision"] == "Y"

    def test_timeout_emits_gate_timeout(self, task_dir, fake, no_web, monkeypatch):
        gates = _captured_gates(monkeypatch)
        clock = {"now": 1000.0}
        monkeypatch.setattr(wc, "time", SimpleNamespace(
            time=lambda: clock["now"], sleep=lambda s: clock.__setitem__("now", clock["now"] + s)))
        hook = ob.park_hook(task_dir, ON, kind="subtasks", total=2)
        decision = wc.web_confirm("subtasks", {"subtasks": [1, 2]}, task_dir, logging.getLogger("t"),
                                  timeout=6, on_gate=hook)
        assert decision == "N"
        kinds = [g[1]["phase"] for g in gates]
        assert kinds == ["raised", "timeout"]
        row = _rows(task_dir, "gate_timeout")[0]
        assert row["data"]["gate_seq"] == 1 and row["data"]["total"] == 2

    def test_seq_increases_per_kind_and_restart_keeps_it(self, task_dir, fake, no_web, monkeypatch):
        _captured_gates(monkeypatch)
        for _ in range(2):
            ob.gate_event(task_dir, "task-a", "plan", "raised", ON)
            ob.gate_event(task_dir, "task-a", "plan", "cleared", ON)
        ob.gate_event(task_dir, "task-a", "subtasks", "raised", ON)
        ob.gate_event(task_dir, "task-a", "subtasks", "timeout", ON)
        trace = [(e["type"], e["data"]["gate_kind"], e["data"]["gate_seq"])
                 for e in events.read_events(str(task_dir)) if e["type"].startswith("gate_")]
        assert trace == [("gate_raised", "plan", 1), ("gate_cleared", "plan", 1),
                         ("gate_raised", "plan", 2), ("gate_cleared", "plan", 2),
                         ("gate_raised", "subtasks", 1), ("gate_timeout", "subtasks", 1)]

    def test_trace_payload_is_whitelisted_and_has_no_task_text(self, task_dir, fake, no_web, monkeypatch):
        _captured_gates(monkeypatch)
        ob.gate_event(task_dir, "task-a", "plan", "raised", ON, task="秘密的任务文本", decision="Y")
        data = _rows(task_dir, "gate_raised")[0]["data"]
        assert set(data) == TRACE_WHITELIST
        assert "秘密" not in json.dumps(data, ensure_ascii=False)

    def test_effect_key_is_task_kind_seq(self):
        assert ob.effect_key("on_gate", {"task_id": "task-a", "gate_kind": "plan", "gate_seq": 2}) == "task-a:plan:2"
        key = ob.effect_key("on_complete", {"meta": {"task_id": "task-a"}, "task_dir": "/x"})
        assert key.startswith("on_complete:") and key.endswith(":orca")

    def test_review_pending_failure_and_blocked_raise_gates(self, task_dir, fake, no_web, monkeypatch):
        """管线结束即人工门的进入。失败与阻断同时存在时都留痕，但只投一次 on_gate。"""
        fake.registered.add("/repo")
        gates = _captured_gates(monkeypatch)
        monkeypatch.setattr(notify, "notify_event",
                            lambda event, context, config: gates.append((event, context)))
        results = [{"subtask_id": "s1", "status": "failed"}, {"subtask_id": "s2", "status": "blocked"}]
        ob.on_pipeline_end(task_dir, _meta("BLOCKED", (("s1", "failed"), ("s2", "blocked"))),
                           "on_blocked", results, ON)
        ob.on_pipeline_end(task_dir, _meta(), "on_complete", [], ON)
        ob.on_pipeline_end(task_dir, _meta("ACCEPTED_DELIVERY"), "on_complete", [], ON)
        raised = [(e["data"]["gate_kind"], e["data"]["gate_seq"]) for e in _rows(task_dir, "gate_raised")]
        assert raised == [("failed", 1), ("blocked", 1), ("review", 1)]
        assert [(g[0], g[1]["gate_kind"], g[1]["phase"]) for g in gates] == [
            ("on_gate", "failed", "raised"), ("on_gate", "review", "raised")]

    def test_review_decision_and_resume_clear_gates(self, task_dir, fake, no_web, monkeypatch):
        gates = _captured_gates(monkeypatch)
        (task_dir / "meta.json").write_text(json.dumps(_meta("VERIFICATION_FAILED", (("s1", "failed"),))), encoding="utf-8")
        ob.on_review_decision(task_dir, "task-a", "changes-requested", ON)
        ob.on_resume(task_dir, "task-a", ON)
        cleared = [(e["data"]["gate_kind"], e["data"]["gate_seq"]) for e in _rows(task_dir, "gate_cleared")]
        assert cleared == [("review", 1), ("failed", 1)]
        assert [(g[1]["gate_kind"], g[1]["phase"], g[1]["decision"]) for g in gates] == [
            ("review", "cleared", "changes-requested"), ("failed", "cleared", "")]

    @pytest.mark.parametrize("decision, expected", [
        ("approved", ("in-review", False, "已批准 2/2")),
        ("changes-requested", ("in-review", True, "已驳回，待返工 2/2")),
        ("rejected", ("in-review", True, "已拒绝，待返工 2/2")),
    ])
    def test_review_decision_projection(self, task_dir, fake, no_web, decision, expected):
        fake.registered.add("/repo")
        (task_dir / "meta.json").write_text(json.dumps(_meta()), encoding="utf-8")
        ob.on_review_decision(task_dir, "task-a", decision, ON)
        fields = ob_fake_fields(fake)[0]
        assert (fields["status"], fields["unread"]) == expected[:2]
        assert fields["comment"] == f"agent_go 重构通知模块: {expected[2]}" + (f" {LINK}" if expected[1] else "")

    def test_park_cards_follow_the_mapping(self, task_dir, fake, no_web, monkeypatch):
        fake.registered.add("/repo")
        (task_dir / wc.PENDING_FILE).write_text(json.dumps({"stage": "plan", "payload": {}}), encoding="utf-8")
        hook = ob.park_hook(task_dir, ON, kind="plan", total=3, task="给通知模块加开关", repo="/repo")
        for phase, decision in (("raised", ""), ("cleared", "Y"), ("cleared", "N"), ("timeout", "")):
            hook(phase, decision)
        cards = [(f["status"], f["unread"], f["comment"]) for f in ob_fake_fields(fake)]
        assert cards == [
            ("in-progress", True, f"agent_go 给通知模块加开关: 待处理：Plan 确认 0/3 {LINK}"),
            ("in-progress", False, "agent_go 给通知模块加开关: 已继续 0/3"),
            ("in-progress", False, "agent_go 给通知模块加开关: 已取消 0/3"),
            ("in-progress", True, f"agent_go 给通知模块加开关: 已超时取消 0/3 {LINK}"),
        ]


# ═══════════════════════════════════════════════════════════════
# D3 停靠超时与 Web 台探测
# ═══════════════════════════════════════════════════════════════


class TestTimeoutAndProbe:
    def test_timeout_is_configurable_and_default_keeps_status_quo(self, monkeypatch):
        monkeypatch.delenv(ob.ENV_ORIGIN, raising=False)
        assert ob.resolve_gate_timeout({}) == 1800 == wc.DEFAULT_TIMEOUT_SEC
        assert ob.resolve_gate_timeout({"behavior": {"web_confirm_timeout_sec": 60}}) == 60
        assert ob.resolve_gate_timeout({"behavior": {"web_confirm_timeout_sec": "坏值"}}) == 1800

    def test_orca_origin_defaults_to_eight_hours(self, monkeypatch):
        monkeypatch.setenv(ob.ENV_ORIGIN, "orca:submit")
        assert ob.resolve_gate_timeout({}) == 28800
        assert ob.resolve_gate_timeout({"orca": {"gate_timeout_sec": 3600}}) == 3600
        assert ob.resolve_gate_timeout({"behavior": {"web_confirm_timeout_sec": 60}}) == 28800
        monkeypatch.delenv(ob.ENV_ORIGIN)
        assert ob.resolve_gate_timeout({"orca": {"gate_timeout_sec": 3600}}) == 1800, "非 Orca 来源不看这个键"

    def test_unreachable_web_console_warns_with_start_command(self, task_dir, fake, monkeypatch, caplog):
        monkeypatch.setattr(ob, "probe_web", lambda config, timeout=1.5: False)
        monkeypatch.setattr(notify, "notify_event", lambda *a, **k: None)
        log = logging.getLogger("orca-test-logger")
        with caplog.at_level(logging.WARNING, logger=log.name):
            hook = ob.park_hook(task_dir, ON, kind="plan", log=log)
            hook("raised")
        assert "Web 台不可达" in caplog.text and "agent_go web --port 8091" in caplog.text
        assert len(_rows(task_dir, "gate_raised")) == 1, "照常停靠"

    def test_probe_ignores_http_proxy_and_accepts_any_response(self, monkeypatch):
        seen = []

        class Opener:
            def open(self, url, timeout=None):
                seen.append(url)
                raise ob.urllib.error.HTTPError(url, 401, "unauthorized", {}, None)

        monkeypatch.setenv("http_proxy", "http://proxy.example:3128")
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
        monkeypatch.setattr(ob.urllib.request, "build_opener",
                            lambda *handlers: seen.append(handlers) or Opener())
        assert ob.probe_web({}) is True
        assert seen[-1] == "http://127.0.0.1:8091/", "探测的是 Web 台地址"
        handler = seen[0][0]
        assert isinstance(handler, ob.urllib.request.ProxyHandler) and handler.proxies == {}, "不走环境里的代理"


# ═══════════════════════════════════════════════════════════════
# 重放（FR-A24）、并发覆盖与链接回投（FR-A25）
# ═══════════════════════════════════════════════════════════════


class TestReplay:
    def test_replay_matches_event_projection(self, task_dir, fake, no_web, monkeypatch):
        """逐事件投影与重放走同一个函数，结果一致。"""
        fake.registered.add("/repo")
        # Plan 门停靠中：没有 meta.json，状态只在停靠文件与门事件里
        (task_dir / wc.PENDING_FILE).write_text(json.dumps({
            "stage": "plan", "payload": {}, "ts": "2026-12-13T00:00:00+00:00",
            "repo": "/repo", "task": "给通知模块加开关"}), encoding="utf-8")
        ob.gate_event(task_dir, "task-a", "plan", "raised", ON, total=3, repo="/repo", task="给通知模块加开关")
        via_event = ob_fake_fields(fake)[-1]["comment"]
        assert ob.replay_task(task_dir, ON, dry_run=True)["comment"] == via_event
        assert len(fake.sets()) == 1, "dry-run 不调用 orca"

    def test_replay_of_stage_states(self, task_dir, fake, no_web):
        fake.registered.add("/repo")
        cases = [
            (_meta("ACCEPTED_DELIVERY"), "completed", False, "agent_go 重构通知模块: 已交付 2/2"),
            (_meta("DELIVERY_READY"), "in-review", True, f"agent_go 重构通知模块: 待评审 2/2 {LINK}"),
            (_meta("VERIFICATION_FAILED", (("s1", "failed"), ("s2", "completed"))),
             "in-progress", True, f"agent_go 重构通知模块: 待处理：失败 1/2 {LINK}"),
            (_meta("PAUSED", ()), "in-progress", False, "agent_go 重构通知模块: 已暂停 0/2"),
        ]
        for meta, status, unread, comment in cases:
            (task_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            result = ob.replay_task(task_dir, ON, dry_run=True)
            assert (result["status"], result["unread"], result["comment"]) == (status, unread, comment)

    def test_replay_shows_rejected_review_and_timeout(self, task_dir, fake, no_web):
        (task_dir / "meta.json").write_text(json.dumps(_meta()), encoding="utf-8")
        (task_dir / "review.json").write_text(json.dumps({"decision": "changes-requested"}), encoding="utf-8")
        rejected = ob.replay_task(task_dir, ON, dry_run=True)
        assert rejected["unread"] is True and "已驳回，待返工" in rejected["comment"]

        other = task_dir.parent / "task-b"
        other.mkdir()
        events.emit_event(str(other), "gate_raised", gate_kind="subtasks", event="raised", gate_seq=1,
                          task_id="task-b", sub_id="", done=0, total=4, deep_link="")
        events.emit_event(str(other), "gate_timeout", gate_kind="subtasks", event="timeout", gate_seq=1,
                          task_id="task-b", sub_id="", done=0, total=4, deep_link="")
        timed_out = ob.replay_task(other, ON, dry_run=True)
        assert timed_out["unread"] is True and timed_out["comment"] == "agent_go task-b: 已超时取消 0/4 http://127.0.0.1:8091/#task=task-b"

    def test_replay_refuses_to_write_for_unregistered_repo(self, task_dir, fake, no_web):
        (task_dir / "meta.json").write_text(json.dumps(_meta()), encoding="utf-8")
        result = ob.replay_task(task_dir, ON)
        assert result["ok"] is False and result["reason"] == "repo_not_registered" and fake.sets() == []

    def test_clearing_one_gate_shows_the_other_parked_task(self, tmp_path, fake, no_web, monkeypatch):
        """同一仓库两个任务先后停靠：后者的门解除之后，卡片显示前者的状态。"""
        monkeypatch.setattr(ob, "AGENT_GO_DIR", tmp_path)
        fake.registered.add("/repo")
        first, second = tmp_path / "task-1", tmp_path / "task-2"
        for path, name, ts in ((first, "早停靠的任务", "2026-12-13T00:00:00+00:00"),
                               (second, "晚停靠的任务", "2026-12-13T01:00:00+00:00")):
            path.mkdir()
            (path / wc.PENDING_FILE).write_text(json.dumps(
                {"stage": "plan", "payload": {}, "ts": ts, "repo": "/repo", "task": name}), encoding="utf-8")
            ob.gate_event(path, path.name, "plan", "raised", ON, total=2, repo="/repo", task=name)
        (second / wc.PENDING_FILE).unlink()
        ob.gate_event(second, "task-2", "plan", "cleared", ON, total=2, repo="/repo", task="晚停靠的任务")
        comments = [f["comment"] for f in ob_fake_fields(fake)]
        assert comments == [
            "agent_go 早停靠的任务: 待处理：Plan 确认 0/2 http://127.0.0.1:8091/#task=task-1",
            "agent_go 晚停靠的任务: 待处理：Plan 确认 0/2 http://127.0.0.1:8091/#task=task-2",
            "agent_go 晚停靠的任务: 已继续 0/2",
            "agent_go 早停靠的任务: 待处理：Plan 确认 0/2 http://127.0.0.1:8091/#task=task-1",
        ]

    def test_back_post_links_once_per_link(self, task_dir, fake, no_web):
        fake.registered.add("/repo")
        meta = dict(_meta("ACCEPTED_DELIVERY"), pr_url="https://github.com/acme/api/pull/5123")
        (task_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        assert ob.back_post_links(task_dir, ON)["links"] == ["https://github.com/acme/api/pull/5123"]
        assert ob.back_post_links(task_dir, ON)["links"] == []
        adds = [call["argv"] for call in fake.calls if call["argv"][1:3] == ["reference", "add"]]
        assert len(adds) == 1 and adds[0][3] == "https://github.com/acme/api/pull/5123"
        assert adds[0][adds[0].index("--worktree") + 1] == "id:r1::/repo"
        assert ob.back_post_links(task_dir, OFF)["reason"] == "disabled"


# ═══════════════════════════════════════════════════════════════
# D12 依赖与度量
# ═══════════════════════════════════════════════════════════════


class TestMetricsAndDependency:
    def test_projection_requires_effects(self):
        problem = ob.config_problem({"orca": {"enabled": True}, "effects": {"enabled": False}})
        assert problem and "effects.enabled" in problem
        assert ob.config_problem({"orca": {"enabled": False}, "effects": {"enabled": False}}) is None

    def test_human_intervention_minutes_exclude_timeouts(self, task_dir):
        base = 1_700_000_000_000
        rows = [
            ("gate_raised", {"gate_kind": "plan", "gate_seq": 1}, base),
            ("gate_cleared", {"gate_kind": "plan", "gate_seq": 1}, base + 2 * 60_000),
            ("gate_raised", {"gate_kind": "review", "gate_seq": 1}, base + 3 * 60_000),
            ("gate_cleared", {"gate_kind": "review", "gate_seq": 1}, base + 3 * 60_000 + 30_000),
            ("gate_raised", {"gate_kind": "plan", "gate_seq": 2}, base),
            ("gate_timeout", {"gate_kind": "plan", "gate_seq": 2}, base + 9 * 60_000),
        ]
        (task_dir / events.EVENTS_FILENAME).write_text(
            "".join(json.dumps({"seq": i + 1, "ts": ts, "type": kind, "data": data}) + "\n"
                    for i, (kind, data, ts) in enumerate(rows)), encoding="utf-8")
        metrics = ob.gate_metrics([task_dir])
        assert metrics["gates_cleared"] == 2
        assert metrics["human_intervention_minutes"] == 2.5, "超时取消的不计入"
        assert metrics["gate_timeouts"] == 1

    def test_projection_success_rate_and_latency(self, task_dir):
        rows = [("on_complete", True, 120), ("on_gate", True, 480), ("on_gate", False, 15_000)]
        (task_dir / events.EVENTS_FILENAME).write_text("".join(
            json.dumps({"seq": i + 1, "ts": 0, "type": "orca_projection",
                        "data": {"event": event, "ok": ok, "latency_ms": ms}}) + "\n"
            for i, (event, ok, ms) in enumerate(rows)), encoding="utf-8")
        metrics = ob.gate_metrics([task_dir])
        assert metrics["projection_total"] == 3 and metrics["projection_succeeded"] == 2
        assert metrics["projection_success_rate"] == 0.6667
        assert metrics["projection_latency_ms"] == {"mean": 5200.0, "max": 15000}
        assert ob.gate_metrics([])["projection_success_rate"] is None

    def test_latency_is_completion_minus_event_time(self, task_dir, fake, monkeypatch):
        fake.registered.add("/repo")
        clock = {"now": 1700000000.0}
        monkeypatch.setattr(ob, "time", SimpleNamespace(time=lambda: clock["now"]))
        clock["now"] += 0.25
        ob.project_event("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY")), ON, event_ts=1700000000000)
        assert _rows(task_dir, "orca_projection")[0]["data"]["latency_ms"] == 250


# ═══════════════════════════════════════════════════════════════
# 配置、出站信封、子命令
# ═══════════════════════════════════════════════════════════════


class TestConfigAndCommand:
    def test_config_keys_in_sync_with_example(self):
        from agent_go.config import DEFAULT_CONFIG
        example = json.loads((Path(__file__).resolve().parent.parent / "config.example.json").read_text(
            encoding="utf-8"))
        assert example["behavior"]["web_confirm_timeout_sec"] == DEFAULT_CONFIG["behavior"]["web_confirm_timeout_sec"] == 1800
        for key, value in DEFAULT_CONFIG["orca"].items():
            assert example["orca"].get(key) == value, f"example.json 的 orca.{key} 与 DEFAULT_CONFIG 漂移"
        assert DEFAULT_CONFIG["orca"] == {
            "enabled": False, "inbound_enabled": False, "gate_timeout_sec": 28800,
            # 入站预检要读的外部位置（ORC-3）：默认都留空，不把机器目录写死在代码里
            "proxy_url": "", "engine_log": "", "swe_eval_dir": "", "fixtures_dir": "",
        }

    def test_envelope_has_schema_version_and_gate(self, task_dir):
        (task_dir / "meta.json").write_text(json.dumps(_meta("ACCEPTED_DELIVERY")), encoding="utf-8")
        payload = notify.build_payload("on_gate", {
            "task_id": "task-a", "task": "x", "repo": "/repo", "task_dir": str(task_dir),
            "gate_kind": "plan", "phase": "raised", "gate_seq": 1, "total": 3, "done": 0,
            "deep_link": LINK, "since": "2026-12-13T00:00:00+00:00"})
        envelope = notify.projection_envelope(payload)
        assert envelope["schema_version"] == "projection/v1"
        assert set(envelope) == {"schema_version", "event", "task_id", "status", "subtasks", "gate",
                                 "duration_sec", "cost_usd", "preserved_worktrees", "origin", "seq", "ts"}
        assert envelope["gate"] == {"kind": "plan", "since": "2026-12-13T00:00:00+00:00", "deep_link": LINK}
        assert envelope["subtasks"] == {"total": 3, "completed": 0, "failed": 0, "blocked": 0}
        plain = notify.projection_envelope(notify.build_payload("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY"))))
        assert plain["gate"] is None and plain["origin"] is None

    def test_payload_file_hands_envelope_to_recipe(self, task_dir, monkeypatch):
        seen = {}
        monkeypatch.setattr(notify.subprocess, "run",
                            lambda argv, **kw: seen.update(argv=argv) or _read_then_forget(argv[-1], seen))
        notify._send_command(notify.build_payload("on_complete", _ctx(task_dir, _meta("ACCEPTED_DELIVERY"))),
                             {"type": "command", "command": "cat {payload_file}"}, timeout=5)
        assert seen["envelope"]["schema_version"] == "projection/v1" and seen["gone"] is True

    def test_on_gate_only_reaches_channels_that_ask_for_it(self, task_dir, monkeypatch):
        sent = []
        monkeypatch.setattr(notify, "_send_command", lambda p, ch, t: sent.append(ch["name"]))
        context = {"task_id": "task-a", "gate_kind": "plan", "phase": "raised", "gate_seq": 1,
                   "task_dir": str(task_dir), "repo": "/repo"}
        config = {"notify": {"channels": [
            {"type": "command", "name": "默认通道", "command": "echo 1"},
            {"type": "command", "name": "门通道", "command": "echo 2", "events": ["on_gate"]},
            {"type": "orca", "command": "不该被当成命令执行"}]}}
        notify.notify_event("on_gate", context, config)
        assert sent == ["门通道"]
        sent.clear()
        notify.notify_event("subtask_failed", dict(context, subtask={"id": "s1"}, result={"status": "failed"}), config)
        assert sent == ["默认通道"], "既有事件的默认通道集不变"

    def test_cli_registers_orca_group(self):
        from agent_go.cli import _build_parser
        args = _build_parser().parse_args(["orca", "project", "--task", "task-a", "--dry-run", "--json"])
        assert (args.command, args.orca_action, args.task, args.dry_run, args.json_mode) == (
            "orca", "project", "task-a", True, True)

    def test_project_dry_run_prints_fields_without_calling_orca(self, tmp_path, monkeypatch):
        import agent_go.config as config_mod
        from agent_go.commands.orca import cmd_orca
        (tmp_path / "task-a").mkdir()
        (tmp_path / "task-a" / "meta.json").write_text(json.dumps(_meta("ACCEPTED_DELIVERY")), encoding="utf-8")
        monkeypatch.setattr(config_mod, "AGENT_GO_DIR", tmp_path)
        monkeypatch.setattr(config_mod, "load_config", lambda config_path=None: OFF)
        shown = []
        monkeypatch.setattr("agent_go.commands.orca._LazyConsole", lambda: SimpleNamespace(
            data=shown.append, print=shown.append, error=shown.append, warning=shown.append))
        cmd_orca(SimpleNamespace(orca_action="project", task="task-a", dry_run=True, json_mode=True))
        assert shown[0]["ok"] is True and shown[0]["status"] == "completed" and "已交付 2/2" in shown[0]["comment"]

    def test_project_refuses_to_write_while_disabled(self, tmp_path, monkeypatch):
        import agent_go.config as config_mod
        from agent_go.commands.orca import cmd_orca
        (tmp_path / "task-a").mkdir()
        (tmp_path / "task-a" / "meta.json").write_text(json.dumps(_meta()), encoding="utf-8")
        monkeypatch.setattr(config_mod, "AGENT_GO_DIR", tmp_path)
        monkeypatch.setattr(config_mod, "load_config", lambda config_path=None: OFF)
        shown = []
        monkeypatch.setattr("agent_go.commands.orca._LazyConsole", lambda: SimpleNamespace(
            data=shown.append, print=shown.append, error=shown.append, warning=shown.append))
        with pytest.raises(SystemExit) as info:
            cmd_orca(SimpleNamespace(orca_action="project", task="task-a", dry_run=False, json_mode=False))
        assert info.value.code == 2

    def test_smoke_reports_each_check(self, fake):
        from agent_go.commands.orca import cmd_orca
        fake.version = "1.4.308\n"
        fake.help_text = "Usage: orca worktree set --worktree <selector> [--comment <text>] [--workspace-status <id>] [--unread|--read] --environment <selector>"
        shown = []
        monkey = pytest.MonkeyPatch()
        try:
            monkey.setattr("agent_go.commands.orca._LazyConsole", lambda: SimpleNamespace(
                data=shown.append, print=shown.append, error=shown.append, warning=shown.append))
            cmd_orca(SimpleNamespace(orca_action="smoke", repo="", json_mode=True))
        finally:
            monkey.undo()
        assert shown[0]["ok"] is True
        assert set(shown[0]["checks"]) == {"cli_present", "version_ok", "set_flags", "environment_flag"}
        assert all("--environment" not in call["argv"] for call in fake.calls), "冒烟只读：不跑任何写命令"

    def test_web_console_starts_drain_timer_only_when_projection_needs_it(self, monkeypatch):
        import agent_go.web_server as ws
        started = []
        monkeypatch.setattr(ws, "threading", SimpleNamespace(
            Event=__import__("threading").Event,
            Thread=lambda target, name, daemon: started.append(name) or SimpleNamespace(start=lambda: None)))
        # 只开了持久队列、没开 Orca 投影：不启动线程，effects 的行为与整合前一致（§5.2 第 5 项）
        for config, expected in ((OFF, 0), (ON, 0), (dict(ON, effects={"enabled": True}), 1),
                                 ({"effects": {"enabled": True}}, 0)):
            started.clear()
            monkeypatch.setattr(ws, "load_config", lambda c=config: c)
            ws._start_drain_timer()
            assert len(started) == expected, config


def _read_then_forget(path, seen):
    seen["envelope"] = json.loads(Path(path).read_text(encoding="utf-8"))
    Path(path).unlink()
    seen["gone"] = Path(path).exists() is False
    return SimpleNamespace(returncode=0)
