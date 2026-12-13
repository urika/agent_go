"""事件触发器内核单测（agent_go/triggers.py）。

AGENT_GO_DIR（triggers + kanban 两模块）monkeypatch 到 tmp_path；全部 stub，无真实网络/gh 调用。
覆盖：无规则文件=零动作、interval 到点/未到点/状态回写、github_issue 假 subprocess 去重
（gh 失败不污染 seen）、file_watch 基线+新文件触发、fail-open 隔离。
"""
import json
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import agent_go.kanban as kb
import agent_go.triggers as tg

T0 = datetime(2026, 1, 1, 12, 0, 0)

GH_JSON = [{"number": 101, "title": "修复登录超时", "labels": [{"name": "bug"}]},
           {"number": 102, "title": "Add metrics", "labels": []}]


@pytest.fixture
def trig_env(tmp_path: Path, monkeypatch) -> Path:
    """触发器 + 看板数据目录都指向 tmp（triggers.json/triggers_state.json/kanban.json 隔离）。"""
    adir = tmp_path / "agent_go"
    adir.mkdir()
    monkeypatch.setattr(tg, "AGENT_GO_DIR", adir)
    monkeypatch.setattr(kb, "AGENT_GO_DIR", adir)
    return adir


def _write_rules(adir: Path, triggers: list) -> None:
    (adir / "triggers.json").write_text(
        json.dumps({"triggers": triggers}, ensure_ascii=False), encoding="utf-8")


def _read_state(adir: Path) -> dict:
    return json.loads((adir / "triggers_state.json").read_text(encoding="utf-8"))


def _interval_rule(name: str = "tick", every: float = 30, prefix: str = "[tick] ",
                   card_extra: dict = None) -> dict:
    card = {"title_prefix": prefix}
    card.update(card_extra or {})
    return {"name": name, "type": "interval", "enabled": True,
            "match": {"every_minutes": every}, "kanban_column": "brainstorm", "card": card}


def _gh_rule(name: str = "gh", repo: str = "org/repo", label: str = "",
             prefix: str = "issue:") -> dict:
    match = {"repo": repo}
    if label:
        match["label"] = label
    return {"name": name, "type": "github_issue", "enabled": True, "match": match,
            "kanban_column": "brainstorm", "card": {"title_prefix": prefix}}


class TestDisabled:
    def test_no_rules_file_zero_actions(self, trig_env):
        """默认不存在 triggers.json → 功能整体关闭，check_once 零动作。"""
        assert tg.check_once(now=T0) == []

    def test_empty_triggers_list(self, trig_env):
        _write_rules(trig_env, [])
        assert tg.check_once(now=T0) == []

    def test_malformed_rules_file(self, trig_env):
        (trig_env / "triggers.json").write_text("{not json", encoding="utf-8")
        assert tg.check_once(now=T0) == []

    def test_invalid_structure(self, trig_env):
        (trig_env / "triggers.json").write_text(json.dumps({"foo": 1}), encoding="utf-8")
        assert tg.check_once(now=T0) == []

    def test_disabled_rule_skipped(self, trig_env):
        rule = _interval_rule()
        rule["enabled"] = False
        _write_rules(trig_env, [rule])
        assert tg.check_once(now=T0) == []


class TestInterval:
    def test_first_check_fires_and_writes_state(self, trig_env):
        _write_rules(trig_env, [_interval_rule()])
        actions = tg.check_once(now=T0)
        assert len(actions) == 1
        a = actions[0]
        assert a["trigger"] == "tick"
        assert a["dedup_key"] == f"tick:interval:{T0.isoformat(timespec='seconds')}"
        card = a["kanban_card"]
        assert card["title"] == "[tick] 定时触发"
        assert card["stage"] == "brainstorm"
        assert card["type"] == "discussion"
        assert card["automation"] == "manual"  # W1 纪律：默认人工确认
        assert card["history"][0]["action"] == "create"
        # 状态回写
        assert _read_state(trig_env)["interval"]["tick"] == T0.isoformat(timespec="seconds")

    def test_not_due_no_fire(self, trig_env):
        _write_rules(trig_env, [_interval_rule(every=30)])
        tg.check_once(now=T0)
        assert tg.check_once(now=T0 + timedelta(minutes=29)) == []
        assert _read_state(trig_env)["interval"]["tick"] == T0.isoformat(timespec="seconds")

    def test_due_again_fires_and_updates_state(self, trig_env):
        _write_rules(trig_env, [_interval_rule(every=30)])
        tg.check_once(now=T0)
        later = T0 + timedelta(minutes=30)
        actions = tg.check_once(now=later)
        assert len(actions) == 1
        assert _read_state(trig_env)["interval"]["tick"] == later.isoformat(timespec="seconds")

    def test_invalid_every_minutes_no_crash(self, trig_env):
        _write_rules(trig_env, [_interval_rule(every=0)])
        assert tg.check_once(now=T0) == []
        rule = _interval_rule(name="tick2")
        rule["match"] = {}
        _write_rules(trig_env, [rule])
        assert tg.check_once(now=T0) == []

    def test_automation_override(self, trig_env):
        _write_rules(trig_env, [_interval_rule(prefix="", card_extra={"automation": "auto"})])
        actions = tg.check_once(now=T0)
        assert actions[0]["kanban_card"]["automation"] == "auto"


class TestGithubIssue:
    def _patch_gh(self, monkeypatch, calls: list, payload=None, returncode: int = 0) -> None:
        def fake_run(args, **kwargs):
            calls.append(list(args))
            assert kwargs.get("capture_output") is True  # 硬约束：必须 capture_output
            out = json.dumps(GH_JSON if payload is None else payload, ensure_ascii=False)
            return types.SimpleNamespace(returncode=returncode, stdout=out, stderr="boom")

        monkeypatch.setattr(tg.subprocess, "run", fake_run)

    def test_fetch_dedup_and_card(self, trig_env, monkeypatch):
        calls: list = []
        self._patch_gh(monkeypatch, calls)
        _write_rules(trig_env, [_gh_rule()])
        actions = tg.check_once(now=T0)
        assert len(actions) == 2
        # subprocess 只调 gh，参数含 --repo
        assert calls[0][0] == "gh" and calls[0][1] == "issue"
        assert "--repo" in calls[0] and "org/repo" in calls[0]
        assert actions[0]["trigger"] == "gh"
        assert actions[0]["dedup_key"] == "gh:issue:101"
        assert actions[0]["kanban_card"]["title"] == "issue:修复登录超时"
        assert "GitHub issue #101" in actions[0]["kanban_card"]["description"]
        # 状态回写 + 同一批 issue 第二轮不再建卡（按 issue number 去重）
        assert _read_state(trig_env)["github_issue"]["gh"] == [101, 102]
        assert tg.check_once(now=T0) == []

    def test_gh_failure_keeps_seen(self, trig_env, monkeypatch):
        """gh 失败轮：零动作且不回写 seen；恢复后同一批 issue 仍触发（不漏报）。"""
        calls: list = []
        self._patch_gh(monkeypatch, calls, returncode=1)
        _write_rules(trig_env, [_gh_rule()])
        assert tg.check_once(now=T0) == []
        assert not (trig_env / "triggers_state.json").exists()
        self._patch_gh(monkeypatch, calls, returncode=0)
        assert len(tg.check_once(now=T0)) == 2

    def test_label_forwarded_to_gh(self, trig_env, monkeypatch):
        calls: list = []
        self._patch_gh(monkeypatch, calls, payload=[GH_JSON[0]])
        _write_rules(trig_env, [_gh_rule(label="bug")])
        assert len(tg.check_once(now=T0)) == 1
        assert "--label" in calls[0] and "bug" in calls[0]

    def test_missing_repo_no_crash(self, trig_env):
        _write_rules(trig_env, [_gh_rule(repo="")])
        assert tg.check_once(now=T0) == []

    def test_gh_timeout_no_crash(self, trig_env, monkeypatch):
        def fake_run(args, **kwargs):
            raise tg.subprocess.TimeoutExpired(cmd="gh", timeout=30)

        monkeypatch.setattr(tg.subprocess, "run", fake_run)
        _write_rules(trig_env, [_gh_rule()])
        assert tg.check_once(now=T0) == []


class TestFileWatch:
    def _fw_rule(self, adir: Path, name: str = "fw", glob: str = "*.md") -> Path:
        watched = adir / "watched"
        watched.mkdir(exist_ok=True)
        return {"name": name, "type": "file_watch", "enabled": True,
                "match": {"dir": str(watched), "glob": glob},
                "kanban_column": "brainstorm", "card": {"title_prefix": "新文件: "}}

    def test_baseline_then_new_file_triggers(self, trig_env):
        _write_rules(trig_env, [self._fw_rule(trig_env)])
        (trig_env / "watched" / "a.md").write_text("x", encoding="utf-8")
        # 首轮仅记基线，不触发（防已有文件卡片风暴）
        assert tg.check_once(now=T0) == []
        assert _read_state(trig_env)["file_watch"]["fw"] == [str(trig_env / "watched" / "a.md")]
        # 新出现文件触发
        (trig_env / "watched" / "b.md").write_text("y", encoding="utf-8")
        actions = tg.check_once(now=T0)
        assert len(actions) == 1
        assert actions[0]["kanban_card"]["title"] == "新文件: b.md"
        assert actions[0]["dedup_key"].endswith("b.md")
        # 去重：同一文件第二轮不再建卡
        assert tg.check_once(now=T0) == []

    def test_glob_filter(self, trig_env):
        _write_rules(trig_env, [self._fw_rule(trig_env, glob="*.md")])
        (trig_env / "watched" / "a.md").write_text("x", encoding="utf-8")
        assert tg.check_once(now=T0) == []  # 基线
        (trig_env / "watched" / "c.txt").write_text("x", encoding="utf-8")
        assert tg.check_once(now=T0) == []  # *.md 不含 c.txt
        (trig_env / "watched" / "d.md").write_text("x", encoding="utf-8")
        assert len(tg.check_once(now=T0)) == 1

    def test_missing_dir_no_crash(self, trig_env):
        rule = {"name": "fw", "type": "file_watch", "enabled": True,
                "match": {"dir": str(trig_env / "nope"), "glob": "*"},
                "kanban_column": "brainstorm", "card": {}}
        _write_rules(trig_env, [rule])
        assert tg.check_once(now=T0) == []

    def test_card_origin_from_rule(self, trig_env):
        """ADR-027 §12.5：规则的 card.origin 是固定来源标记，建卡时写入；不给则不写。"""
        rule = self._fw_rule(trig_env, name="fw-origin")
        rule["card"]["origin"] = "orca:submit"
        _write_rules(trig_env, [rule])
        (trig_env / "watched" / "a.md").write_text("x", encoding="utf-8")
        assert tg.check_once(now=T0) == []  # 基线
        (trig_env / "watched" / "b.md").write_text("y", encoding="utf-8")
        actions = tg.check_once(now=T0)
        assert len(actions) == 1
        import agent_go.kanban as kb
        card = kb.get_card(actions[0]["kanban_card"]["id"])
        assert card["origin"] == "orca:submit"

    def test_card_origin_default_absent(self, trig_env):
        _write_rules(trig_env, [self._fw_rule(trig_env, name="fw-plain")])
        (trig_env / "watched" / "a.md").write_text("x", encoding="utf-8")
        assert tg.check_once(now=T0) == []
        (trig_env / "watched" / "b.md").write_text("y", encoding="utf-8")
        actions = tg.check_once(now=T0)
        import agent_go.kanban as kb
        card = kb.get_card(actions[0]["kanban_card"]["id"])
        assert "origin" not in card

    def test_proposal_carries_origin(self, trig_env):
        rule = self._fw_rule(trig_env, name="fw-obs")
        rule["accept_mode"] = "observe"
        rule["card"]["origin"] = "file_watch:demo"
        _write_rules(trig_env, [rule])
        (trig_env / "watched" / "a.md").write_text("x", encoding="utf-8")
        assert tg.check_once(now=T0) == []
        (trig_env / "watched" / "b.md").write_text("y", encoding="utf-8")
        actions = tg.check_once(now=T0)
        assert len(actions) == 1
        assert actions[0]["would_accept"]["origin"] == "file_watch:demo"


class TestFailOpen:
    def test_bad_rule_does_not_block_good_rule(self, trig_env):
        _write_rules(trig_env, [
            {"name": "bad", "type": "no_such_type", "match": {}, "card": {}},
            _interval_rule(),
        ])
        actions = tg.check_once(now=T0)
        assert [a["trigger"] for a in actions] == ["tick"]

    def test_card_create_failure_isolated(self, trig_env):
        """建卡失败的规则状态不回写（下轮可重试），其余规则正常建卡并回写。"""
        _write_rules(trig_env, [
            {"name": "broken-card", "type": "interval", "match": {"every_minutes": 30},
             "kanban_column": "brainstorm", "card": {"card_type": "implementation"}},  # 缺 repo
            _interval_rule(name="ok"),
        ])
        actions = tg.check_once(now=T0)
        assert [a["trigger"] for a in actions] == ["ok"]
        state = _read_state(trig_env)
        assert "broken-card" not in state.get("interval", {})
        assert state["interval"]["ok"] == T0.isoformat(timespec="seconds")

    def test_bad_kanban_column_no_crash(self, trig_env):
        rule = _interval_rule()
        rule["kanban_column"] = "no-such-column"
        _write_rules(trig_env, [rule])
        assert tg.check_once(now=T0) == []

    def test_missing_name_no_crash(self, trig_env):
        _write_rules(trig_env, [{"type": "interval", "match": {"every_minutes": 1}, "card": {}}])
        assert tg.check_once(now=T0) == []


class TestAcceptMode:
    """P1/ADR-023 放权三档：auto（默认）/ observe（只记决策）/ off（跳过）。"""

    def _decisions(self, adir: Path) -> list:
        path = adir / "triggers_decisions.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    def test_observe_records_without_card(self, trig_env):
        rule = _interval_rule()
        rule["accept_mode"] = "observe"
        _write_rules(trig_env, [rule])
        actions = tg.check_once(now=T0)
        assert len(actions) == 1
        a = actions[0]
        assert a["accept_mode"] == "observe" and "kanban_card" not in a
        assert a["would_accept"]["title"] == "[tick] 定时触发"
        assert kb.load_board().get("cards") == []          # 不建卡
        decisions = self._decisions(trig_env)
        assert len(decisions) == 1
        assert decisions[0]["outcome"] == "would_accept"
        assert decisions[0]["dedup_key"] == a["dedup_key"]
        # 状态照常推进：同轮再跑不重复记录
        assert tg.check_once(now=T0) == []

    def test_switch_to_auto_does_not_replay_history(self, trig_env):
        rule = _interval_rule()
        rule["accept_mode"] = "observe"
        _write_rules(trig_env, [rule])
        tg.check_once(now=T0)
        rule["accept_mode"] = "auto"
        _write_rules(trig_env, [rule])
        assert tg.check_once(now=T0) == []                  # observe 已推进去重状态
        actions = tg.check_once(now=T0 + timedelta(minutes=30))
        assert actions and actions[0]["accept_mode"] == "auto"

    def test_off_skips_rule(self, trig_env):
        rule = _interval_rule()
        rule["accept_mode"] = "off"
        _write_rules(trig_env, [rule])
        assert tg.check_once(now=T0) == []
        assert self._decisions(trig_env) == []
        assert not (trig_env / "triggers_state.json").exists()

    def test_invalid_mode_falls_back_to_observe(self, trig_env):
        rule = _interval_rule()
        rule["accept_mode"] = "definitely-not-a-mode"
        _write_rules(trig_env, [rule])
        actions = tg.check_once(now=T0)
        assert actions and actions[0]["accept_mode"] == "observe"
        assert kb.load_board().get("cards") == []

    def test_auto_records_accepted_decision(self, trig_env):
        _write_rules(trig_env, [_interval_rule()])
        actions = tg.check_once(now=T0)
        assert actions[0]["accept_mode"] == "auto"
        decisions = self._decisions(trig_env)
        assert decisions and decisions[0]["outcome"] == "accepted"
        assert decisions[0]["kanban_card"] == actions[0]["kanban_card"]["id"]
