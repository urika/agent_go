"""知识治理字段（T-B1）测试 — problems.owner/expires_at + decision_log.owner.

覆盖：
  - 旧格式记录（无治理字段）加载不报错且新字段为 None（向前兼容）
  - 带 owner/expires_at 的记录经 upsert 重写后字段保真（round-trip）
  - is_expired 三态（无 expiry / 未过期 / 已过期）+ fail-safe
  - decision_log 带 owner 字段 JSON round-trip；旧格式行兼容
"""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import agent_go.config as cfg
import agent_go.decision_log as dl
from agent_go.decision_log import list_decisions, record_decision
from agent_go.problems import (
    Problem,
    is_expired,
    load,
    record,
)

NOW = datetime(2026, 10, 26, 12, 0, 0)


def _p(tmp_path):
    return tmp_path / "problems.jsonl"


def _old_format_line() -> str:
    """T-B1 之前的旧格式 Problem 行（无 owner/expires_at 键）。"""
    old = {
        "id": "p-legacy123456",
        "failure_pattern": "shell_fail",
        "failure_class": "verification_failure",
        "task_id": "task-old",
        "subtask_id": "sub-1",
        "summary": "旧格式记录",
        "evidence": "pytest: command not found",
        "root_cause_category": "unknown",
        "occurrence_count": 2,
        "first_seen_at": "2026-01-01T00:00:00",
        "last_seen_at": "2026-01-02T00:00:00",
        "status": "opened",
        "root_cause": "",
        "resolved_by": "",
        "github_issue": "",
        "stale_after_days": 90,
        "resolution_summary": "",
        "issue_synced": {},
        "schema_version": 1,
    }
    return json.dumps(old, ensure_ascii=False)


class TestProblemLegacyLoad:
    def test_old_format_loads_with_none_fields(self, tmp_path):
        """旧格式记录（无新字段键）加载不报错，owner/expires_at 为 None。"""
        path = _p(tmp_path)
        path.write_text(_old_format_line() + "\n", encoding="utf-8")
        problems = load(path)
        assert len(problems) == 1
        p = problems[0]
        assert p.failure_pattern == "shell_fail"
        assert p.occurrence_count == 2
        assert p.owner is None
        assert p.expires_at is None

    def test_old_format_survives_rewrite(self, tmp_path):
        """旧格式记录经 record（读全文件→upsert→重写整文件）后不丢数据。"""
        path = _p(tmp_path)
        path.write_text(_old_format_line() + "\n", encoding="utf-8")
        record(path, failure_pattern="new_pattern", task_id="task-new")
        problems = load(path)
        assert len(problems) == 2
        legacy = next(p for p in problems if p.failure_pattern == "shell_fail")
        assert legacy.occurrence_count == 2  # 未被新写入污染
        assert legacy.task_id == "task-old"
        assert legacy.owner is None

    def test_default_construction_fields_none(self):
        p = Problem(id="p-1", failure_pattern="x")
        assert p.owner is None
        assert p.expires_at is None


class TestGovernanceRoundTrip:
    def test_record_with_owner_expires_roundtrip(self, tmp_path):
        """带 owner/expires_at 的记录经重写（record 另一 pattern）后字段保真。"""
        path = _p(tmp_path)
        record(path, failure_pattern="shell_fail", task_id="task-1",
               owner="alice", expires_at="2027-10-26T00:00:00")
        record(path, failure_pattern="diverge", task_id="task-2")  # 触发整文件重写
        problems = {p.failure_pattern: p for p in load(path)}
        kept = problems["shell_fail"]
        assert kept.owner == "alice"
        assert kept.expires_at == "2027-10-26T00:00:00"

    def test_upsert_preserves_fields_when_not_passed(self, tmp_path):
        """upsert 未传 owner/expires_at → 保留原值（不覆盖为 None）。"""
        path = _p(tmp_path)
        record(path, failure_pattern="shell_fail",
               owner="alice", expires_at="2027-10-26T00:00:00")
        p = record(path, failure_pattern="shell_fail", task_id="task-2")
        assert p.occurrence_count == 2
        assert p.owner == "alice"
        assert p.expires_at == "2027-10-26T00:00:00"

    def test_upsert_overrides_when_passed(self, tmp_path):
        path = _p(tmp_path)
        record(path, failure_pattern="shell_fail", owner="alice")
        p = record(path, failure_pattern="shell_fail", owner="bob",
                   expires_at="2027-01-01T00:00:00")
        assert p.owner == "bob"
        assert p.expires_at == "2027-01-01T00:00:00"
        assert load(path)[0].owner == "bob"  # 落盘保真

    def test_raw_jsonl_keeps_governance_keys(self, tmp_path):
        """落盘 JSONL 行包含治理字段键（asdict 声明字段，不丢键）。"""
        path = _p(tmp_path)
        record(path, failure_pattern="shell_fail", owner="alice",
               expires_at="2027-10-26T00:00:00")
        data = json.loads(path.read_text(encoding="utf-8").strip())
        assert data["owner"] == "alice"
        assert data["expires_at"] == "2027-10-26T00:00:00"


class TestIsExpired:
    def _p_with(self, expires_at):
        return Problem(id="p-1", failure_pattern="x", expires_at=expires_at,
                       first_seen_at="2026-01-01T00:00:00",
                       last_seen_at="2026-01-01T00:00:00")

    def test_no_expiry_not_expired(self):
        assert is_expired(self._p_with(None), now=NOW) is False
        assert is_expired(self._p_with(""), now=NOW) is False
        assert is_expired(self._p_with("  "), now=NOW) is False

    def test_future_expiry_not_expired(self):
        p = self._p_with((NOW + timedelta(days=1)).isoformat())
        assert is_expired(p, now=NOW) is False

    def test_past_expiry_expired(self):
        p = self._p_with((NOW - timedelta(days=1)).isoformat())
        assert is_expired(p, now=NOW) is True

    def test_boundary_equal_not_expired(self):
        """expires_at == now → 尚未过期（严格早于 now 才过期）。"""
        p = self._p_with(NOW.isoformat())
        assert is_expired(p, now=NOW) is False

    def test_unparseable_fail_safe(self):
        """解析失败 → 视为不过期（fail-safe，不降权）。"""
        assert is_expired(self._p_with("not-a-date"), now=NOW) is False

    def test_defaults_to_now(self):
        p = self._p_with((datetime.now() - timedelta(days=1)).isoformat())
        assert is_expired(p) is True

    def test_dormant_untouched(self):
        """互补性回归：is_expired 不影响 H3 半衰期语义。"""
        p = Problem(id="p-1", failure_pattern="x",
                    first_seen_at="2026-01-01T00:00:00",
                    last_seen_at="2026-01-01T00:00:00")
        assert p.is_dormant(NOW) is True
        assert is_expired(p, now=NOW) is False


@pytest.fixture
def log_env(tmp_path: Path, monkeypatch) -> Path:
    adir = tmp_path / "agent_go"
    adir.mkdir()
    (adir / "config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", adir)
    monkeypatch.setattr(cfg, "CONFIG_PATH", adir / "config.json")
    monkeypatch.setattr(dl, "AGENT_GO_DIR", adir)
    return adir


class TestDecisionLogOwner:
    def test_record_with_owner_roundtrip(self, log_env):
        """带 owner 的决策记录 JSON 序列化/加载 round-trip 保真。"""
        event = record_decision(change="worker_models.hard: sonnet → opus",
                                confirmer="cli", owner="alice", source="router recommend")
        assert event.owner == "alice"
        recs = list_decisions()
        assert len(recs) == 1
        assert recs[0]["owner"] == "alice"
        assert recs[0]["change"].startswith("worker_models")

    def test_record_without_owner_is_none(self, log_env):
        record_decision(change="x", confirmer="cli")
        recs = list_decisions()
        assert recs[0].get("owner", "missing") is None

    def test_old_format_line_without_owner_loads(self, log_env):
        """旧格式决策行（无 owner 键）加载不报错。"""
        old = {"_event_type": "decision", "change": "旧格式决策", "confirmer": "cli",
               "ts": "2026-01-01T00:00:00+00:00", "schema_version": 1}
        (log_env / dl.DECISION_LOG_FILENAME).write_text(
            json.dumps(old, ensure_ascii=False) + "\n", encoding="utf-8")
        recs = list_decisions()
        assert len(recs) == 1
        assert recs[0]["change"] == "旧格式决策"
        assert recs[0].get("owner") is None

    def test_mixed_old_and_new_lines(self, log_env):
        """旧格式行与新格式行（带 owner）共存，均正常读出。"""
        record_decision(change="新决策", owner="bob")
        old = {"_event_type": "decision", "change": "旧决策", "confirmer": "web",
               "ts": "2026-01-01T00:00:00+00:00"}
        path = log_env / dl.DECISION_LOG_FILENAME
        with open(str(path), "a", encoding="utf-8") as f:
            f.write(json.dumps(old, ensure_ascii=False) + "\n")
        recs = list_decisions()
        assert [r["change"] for r in recs] == ["旧决策", "新决策"]  # 倒序
        assert recs[0].get("owner") is None
        assert recs[1]["owner"] == "bob"
