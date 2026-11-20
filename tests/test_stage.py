"""Stage 派生与 attention 单测（agent_go/stage.py，P2/ADR-023）。"""

from __future__ import annotations

from datetime import datetime

import pytest

from agent_go import stage
from agent_go.status import task_stage

T0 = datetime(2026, 11, 1, 12, 0, 0)


def _meta(status: str, **extra) -> dict:
    return {"status": status, "status_schema_version": 1, **extra}


class TestComputeStage:
    @pytest.mark.parametrize("status,label", [
        ("ACCEPTED_DELIVERY", "ended"),
        ("CANCELLED", "ended"),
        ("DELIVERY_READY", "person/review"),
        ("BLOCKED", "person/blocked"),
        ("VERIFICATION_FAILED", "person/failed"),
        ("DELIVERY_FAILED", "person/failed"),
        ("PAUSED", "idle"),
        ("EXECUTING", "working"),
    ])
    def test_table(self, status, label):
        assert stage.stage_label(_meta(status)) == label

    def test_legacy_completed_is_review(self):
        assert stage.stage_label({"status": "completed"}) == "person/review"

    def test_unknown_status_is_working(self):
        assert stage.stage_label({}) == "working"
        assert stage.stage_label({"status": "totally-unknown"}) == "working"

    def test_delivery_failure_wins_over_status(self):
        meta = _meta("DELIVERY_READY", delivery_failed=True)
        assert stage.stage_label(meta) == "person/delivery"

    def test_attention_wins_over_review(self):
        meta = _meta("DELIVERY_READY")
        stage.raise_attention(meta, "选 A 还是 B？", now=T0)
        assert stage.stage_label(meta) == "person/answer"

    def test_ended_wins_over_attention(self):
        meta = _meta("ACCEPTED_DELIVERY")
        stage.raise_attention(meta, "还有问题？", now=T0)
        assert stage.stage_label(meta) == "ended"

    def test_status_delegation(self):
        assert task_stage(_meta("DELIVERY_READY")) == "person/review"


class TestAttention:
    def test_raise_and_clear_lifecycle(self):
        meta = {}
        record = stage.raise_attention(meta, "需要确认部署窗口", source="github:42", now=T0)
        assert record["question"] == "需要确认部署窗口"
        assert record["raised_at"] == T0.isoformat(timespec="seconds")
        assert stage.current_attention(meta) is record
        assert stage.clear_attention(meta, reason="已确认", now=T0) is True
        assert stage.current_attention(meta) is None
        assert meta["attention"]["cleared_at"] == T0.isoformat(timespec="seconds")
        assert meta["attention"]["cleared_reason"] == "已确认"
        # 已清除后再 clear → False（幂等）
        assert stage.clear_attention(meta) is False

    def test_empty_question_rejected(self):
        with pytest.raises(ValueError):
            stage.raise_attention({}, "   ")

    def test_repeat_same_question_keeps_raised_at(self):
        meta = {}
        first = stage.raise_attention(meta, "q", now=T0)
        later = datetime(2026, 11, 1, 13, 0, 0)
        second = stage.raise_attention(meta, "q", now=later)
        assert second["raised_at"] == first["raised_at"]

    def test_new_question_resets_raised_at(self):
        meta = {}
        stage.raise_attention(meta, "q1", now=T0)
        later = datetime(2026, 11, 1, 13, 0, 0)
        second = stage.raise_attention(meta, "q2", now=later)
        assert second["raised_at"] == later.isoformat(timespec="seconds")

    def test_malformed_record_is_inactive(self):
        assert stage.current_attention({"attention": "boom"}) is None
        assert stage.current_attention({"attention": {"question": ""}}) is None
