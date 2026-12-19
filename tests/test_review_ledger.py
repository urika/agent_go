"""review_ledger 扫描容错与聚合口径测试（sub-4）。

覆盖：
- 扫描容错：坏 JSON 行跳过、空目录跳过、缺 events.jsonl 跳过、review.json 兜底；
- 聚合口径：多决策人 by_reviewer 计数、pending 计数、avg_decision_minutes
  （含无决策/无 delivery 时间戳时返回 0 的边界值）。
仅依赖 agent_go.review_ledger 公开 API（scan_review_events / aggregate）。
"""

import argparse
import contextlib
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from agent_go.review_ledger import aggregate, scan_review_events


def _write_events(task_dir, events):
    """把事件 dict 列表逐行写入 events.jsonl；字符串原样写入（用于坏行）。"""
    task_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    for e in events:
        lines.append(e if isinstance(e, str) else json.dumps(e))
    task_dir.joinpath("events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _gate_event(decision="approved", decider="alice", ts_ms=1000000000000, **extra):
    data = {"gate_kind": "review", "decision": decision}
    if decider is not None:
        data["decider"] = decider
    data.update(extra)
    return {"type": "gate_cleared", "ts": ts_ms, "data": data}


# ---------------------------------------------------------------- 扫描容错


class TestScanFaultTolerance:
    def test_bad_json_line_skipped(self, tmp_path):
        """坏 JSON 行跳过，好行正常提取，不抛异常。"""
        task = tmp_path / "task-1"
        _write_events(task, [
            "{not valid json",
            _gate_event(decision="approved", decider="alice", ts_ms=1000),
            "",
            '{"type": "gate_cleared"',  # 截断行
            _gate_event(decision="reject", decider="bob", ts_ms=2000),
        ])
        records = scan_review_events(tmp_path)
        assert len(records) == 2
        assert {r["decider"] for r in records} == {"alice", "bob"}
        assert [r["ts_ms"] for r in records] == [1000, 2000]  # 按 ts 升序

    def test_empty_dir_skipped(self, tmp_path):
        """空任务目录（无任何文件）跳过，返回空列表。"""
        (tmp_path / "task-empty").mkdir()
        assert scan_review_events(tmp_path) == []

    def test_missing_events_file_skipped(self, tmp_path):
        """缺 events.jsonl 的任务目录跳过；其他目录正常。"""
        (tmp_path / "task-noevents").mkdir()
        _write_events(tmp_path / "task-ok", [_gate_event(ts_ms=5000)])
        records = scan_review_events(tmp_path)
        assert len(records) == 1
        assert records[0]["task_id"] == "task-ok"

    def test_non_review_events_ignored(self, tmp_path):
        """非决策事件（无 decision / 非 review 门）不产出记录。"""
        _write_events(tmp_path / "t", [
            {"type": "subtask_started", "ts": 1, "data": {}},
            {"type": "gate_cleared", "ts": 2, "data": {"gate_kind": "deploy"}},
            {"type": "gate_cleared", "ts": 3, "data": {"gate_kind": "review", "decision": "????"}},
        ])
        assert scan_review_events(tmp_path) == []

    def test_review_json_fallback(self, tmp_path):
        """无 events.jsonl 但有 review.json 时走兜底路径。"""
        task = tmp_path / "task-r"
        task.mkdir()
        task.joinpath("review.json").write_text(
            json.dumps({"decision": "changes-requested", "decider": "carol",
                        "reviewed_at": "2026-12-15T10:00:00+00:00"}),
            encoding="utf-8")
        records = scan_review_events(tmp_path)
        assert len(records) == 1
        assert records[0]["source"] == "review.json"
        assert records[0]["decision"] == "changes-requested"
        assert records[0]["decider"] == "carol"

    def test_missing_root_dir_returns_empty(self, tmp_path):
        """根目录不存在也不抛异常。"""
        assert scan_review_events(tmp_path / "no-such-dir") == []


# ---------------------------------------------------------------- 聚合口径


class TestAggregate:
    def test_empty_events(self):
        result = aggregate([])
        assert result == {"total": 0, "by_decision": {}, "by_reviewer": {},
                          "pending_tasks": 0, "avg_decision_minutes": 0}

    def test_multiple_reviewers_counted(self):
        """多决策人 by_reviewer 计数；decider 缺失归入 unknown。"""
        events = [
            {"task_id": "t1", "decision": "approve", "decider": "alice", "ts_ms": 1000},
            {"task_id": "t1", "decision": "reject", "decider": "alice", "ts_ms": 2000},
            {"task_id": "t2", "decision": "approve", "decider": "bob", "ts_ms": 3000},
            {"task_id": "t3", "decision": "approve", "decider": None, "ts_ms": 4000},
            {"task_id": "t3", "decision": "approve", "ts_ms": 5000},  # 无 decider 键
        ]
        result = aggregate(events)
        assert result["total"] == 5
        assert result["by_decision"] == {"approve": 4, "reject": 1}
        assert result["by_reviewer"] == {"alice": 2, "bob": 1, "unknown": 2}

    def test_pending_tasks_counted(self):
        """有 delivery 分支但无决策的任务计为 pending；已决策的不计。"""
        delivery = {
            "t1": {"branch": "agent_go/t1", "ts_ms": 1000},   # 已决策
            "t2": {"branch": "agent_go/t2", "ts_ms": 2000},   # pending
            "t3": {"branch": "", "ts_ms": 3000},              # 无分支 → 不计
            "t4": {"branch": "agent_go/t4", "ts_ms": None},   # pending（有分支无决策）
        }
        events = [{"task_id": "t1", "decision": "approve", "decider": "a", "ts_ms": 1500}]
        result = aggregate(events, delivery)
        assert result["pending_tasks"] == 2  # t2, t4

    def test_avg_decision_minutes(self):
        """决策时间与 delivery 时间间隔取平均（分钟）。"""
        delivery = {
            "t1": {"branch": "b1", "ts_ms": 0},
            "t2": {"branch": "b2", "ts_ms": 0},
        }
        events = [
            {"task_id": "t1", "decision": "approve", "ts_ms": 60000},   # 1 分钟
            {"task_id": "t2", "decision": "approve", "ts_ms": 180000},  # 3 分钟
        ]
        result = aggregate(events, delivery)
        assert result["avg_decision_minutes"] == 2.0

    def test_avg_zero_when_no_delivery_timestamp(self):
        """缺 delivery 时间戳时 avg 返回 0（文档化口径）。"""
        delivery = {"t1": {"branch": "b1", "ts_ms": None}}
        events = [{"task_id": "t1", "decision": "approve", "ts_ms": 60000}]
        assert aggregate(events, delivery)["avg_decision_minutes"] == 0

    def test_avg_zero_when_no_decisions(self):
        """无决策事件时 avg 返回 0（边界值）。"""
        delivery = {"t1": {"branch": "b1", "ts_ms": 1000}}
        assert aggregate([], delivery)["avg_decision_minutes"] == 0

    def test_bad_events_skipped_not_raised(self):
        """坏事件（非 dict / 缺字段）跳过，不抛异常。"""
        events = [None, "string", 42,
                  {"task_id": "t1", "decision": "approve", "decider": "a"}]
        result = aggregate(events)
        assert result["total"] == 1
        assert result["by_decision"] == {"approve": 1}

    def test_input_not_mutated(self):
        """aggregate 为纯函数，不修改输入。"""
        events = [{"task_id": "t1", "decision": "approve", "decider": "a", "ts_ms": 1}]
        snapshot = json.dumps(events)
        aggregate(events, {"t1": {"branch": "b", "ts_ms": 0}})
        assert json.dumps(events) == snapshot


# ---------------------------------------------------------------- 端到端


class TestEndToEnd:
    def test_scan_then_aggregate(self, tmp_path):
        """扫描真实目录结构后聚合，口径自洽。"""
        _write_events(tmp_path / "task-a", [
            _gate_event(decision="approved", decider="alice", ts_ms=60000),
            _gate_event(decision="reject", decider="bob", ts_ms=180000),
        ])
        (tmp_path / "task-b").mkdir()  # 空目录
        (tmp_path / "task-c").mkdir()  # 有 meta 无 events → pending
        task_c = tmp_path / "task-c"
        task_c.joinpath("meta.json").write_text(
            json.dumps({"delivery_branch": "agent_go/task-c", "delivery_ts_ms": 0}),
            encoding="utf-8")

        records = scan_review_events(tmp_path)
        assert len(records) == 2
        # 手工构造 delivery_info（与 task-a/task-c 口径一致），仅用公开 API
        delivery = {
            "task-a": {"branch": "agent_go/task-a", "ts_ms": 0},
            "task-c": {"branch": "agent_go/task-c", "ts_ms": 0},
        }
        result = aggregate(records, delivery)
        assert result["total"] == 2
        assert result["by_reviewer"] == {"alice": 1, "bob": 1}
        assert result["pending_tasks"] == 1  # task-c
        assert result["avg_decision_minutes"] == 2.0  # (1 + 3) / 2

    def test_scan_records_sorted(self, tmp_path):
        """记录按 (task_id, ts_ms) 升序。"""
        _write_events(tmp_path / "task-b", [_gate_event(ts_ms=9000)])
        _write_events(tmp_path / "task-a", [_gate_event(ts_ms=7000)])
        records = scan_review_events(tmp_path)
        assert [(r["task_id"], r["ts_ms"]) for r in records] == [
            ("task-a", 7000), ("task-b", 9000)]


# ---------------------------------------------------------------- 决策间隔配对口径（sub-sub-1）


class TestPairedDecisionStats:
    """_paired_decision_stats：仅配对最近前置待审事件，无配对跳过不计数。"""

    @staticmethod
    def _stats(events, delivery=None, gates=None):
        from agent_go.commands.review_ledger import _paired_decision_stats
        return _paired_decision_stats(events, delivery, gates)

    def test_paired_via_delivery(self):
        events = [{"task_id": "t1", "decision": "approve", "ts_ms": 60000}]
        delivery = {"t1": {"branch": "b", "ts_ms": 0}}
        avg, skipped = self._stats(events, delivery)
        assert avg == 1.0 and skipped == 0

    def test_unpaired_skipped(self):
        """delivery 无时间戳 → 无配对，跳过不计数。"""
        events = [{"task_id": "t1", "decision": "approve", "ts_ms": 60000}]
        delivery = {"t1": {"branch": "b", "ts_ms": None}}
        avg, skipped = self._stats(events, delivery)
        assert avg == 0 and skipped == 1

    def test_paired_via_gate_event(self):
        """无 delivery 时间戳但门挂起可配对。"""
        events = [{"task_id": "t1", "decision": "approve", "ts_ms": 90000}]
        avg, skipped = self._stats(events, None, {"t1": [30000]})
        assert avg == 1.0 and skipped == 0

    def test_nearest_preceding_candidate_wins(self):
        """多候选取不晚于决策时间的最近者。"""
        events = [{"task_id": "t1", "decision": "approve", "ts_ms": 90000}]
        delivery = {"t1": {"branch": "b", "ts_ms": 0}}
        avg, skipped = self._stats(events, delivery, {"t1": [30000]})
        assert avg == 1.0 and skipped == 0  # 最近前置 = 30000，非 0

    def test_candidate_after_decision_unpaired(self):
        """候选晚于决策时间 → 非前置，跳过。"""
        events = [{"task_id": "t1", "decision": "approve", "ts_ms": 60000}]
        delivery = {"t1": {"branch": "b", "ts_ms": 120000}}
        avg, skipped = self._stats(events, delivery)
        assert avg == 0 and skipped == 1

    def test_mixed_paired_and_unpaired(self):
        """部分配对：仅配对决策进入分母，其余计入 skipped_unpaired。"""
        events = [
            {"task_id": "t1", "decision": "approve", "ts_ms": 60000},
            {"task_id": "t2", "decision": "reject", "ts_ms": 120000},
        ]
        delivery = {"t1": {"branch": "b", "ts_ms": 0}}
        avg, skipped = self._stats(events, delivery)
        assert avg == 1.0 and skipped == 1

    def test_avg_interval_paired(self):
        """配对场景：delivery 就绪 + 门挂起后跟决策事件，
        avg_decision_minutes 等于最近前置候选到决策的间隔，skipped_unpaired 为 0。"""
        events = [
            {"task_id": "t1", "decision": "approve", "ts_ms": 300000},  # 决策 @5min
        ]
        # delivery 就绪 @0min，门挂起 @2min → 最近前置候选 = 120000（2min）
        delivery = {"t1": {"branch": "agent_go/t1", "ts_ms": 0}}
        gates = {"t1": [120000]}
        avg, skipped = self._stats(events, delivery, gates)
        assert avg == 3.0  # (300000 - 120000) / 60000 = 3.0 分钟
        assert skipped == 0

    def test_avg_interval_unpaired_skipped(self):
        """不配对场景（首跑）：仅有决策事件、无前置待审事件，
        该决策被跳过、skipped_unpaired 为 1；配对为空时均值按模块既有
        空值约定返回 0（不产生虚假的非零间隔）。"""
        events = [
            {"task_id": "t1", "decision": "approve", "ts_ms": 300000},
        ]
        # 无任何 delivery / 门挂起候选 → 无法配对
        avg, skipped = self._stats(events, {}, {})
        assert avg == 0  # 空值约定：无配对时均值为 0，而非虚假 0 秒间隔
        assert skipped == 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# ---------------------------------------------------------------- 窄口径 pending_tasks（sub-sub-3）


class TestRecentPendingTasks:
    """_recent_pending_tasks 窄口径：仅统计 meta.json created 距今 ≤30 天、
    有 delivery 分支且无 review 决策的任务；--all 全量口径恢复 aggregate 原值。"""

    @staticmethod
    def _make_task(root, name, created=None, delivery_branch=None):
        if delivery_branch is None:
            delivery_branch = "agent_go/" + name
        task = root / name
        task.mkdir(parents=True, exist_ok=True)
        meta = {"delivery_branch": delivery_branch}
        if created is not None:
            meta["created"] = created
        task.joinpath("meta.json").write_text(json.dumps(meta), encoding="utf-8")
        return task

    def test_recent_task_counted_old_task_excluded(self, tmp_path):
        """窄口径：30 天内创建的任务计入，40 天前的旧任务不计入。"""
        from agent_go.commands.review_ledger import _recent_pending_tasks
        now = datetime.now(timezone.utc)
        recent = (now - timedelta(days=5)).isoformat()
        old = (now - timedelta(days=40)).isoformat()
        self._make_task(tmp_path, "task-new", created=recent)
        self._make_task(tmp_path, "task-old", created=old)
        assert _recent_pending_tasks(tmp_path, decided_tasks=set()) == 1

    def test_old_task_included_when_all_tasks(self, tmp_path):
        """--all 全量口径：aggregate 的 pending_tasks 不做 30 天过滤，旧任务计入。"""
        from agent_go.commands import review_ledger as rl
        from agent_go.review_ledger import aggregate
        now = datetime.now(timezone.utc)
        recent = (now - timedelta(days=5)).isoformat()
        old = (now - timedelta(days=40)).isoformat()
        self._make_task(tmp_path, "task-new", created=recent)
        self._make_task(tmp_path, "task-old", created=old)
        # 手工构造全量口径 delivery（与 _scan_delivery_info 语义一致）
        delivery = {
            "task-new": {"branch": "agent_go/task-new", "ts_ms": 0},
            "task-old": {"branch": "agent_go/task-old", "ts_ms": 0},
        }
        full = aggregate([], delivery)["pending_tasks"]
        assert full == 2  # 全量：新旧都计入
        narrow = rl._recent_pending_tasks(tmp_path, decided_tasks=set())
        assert narrow == 1  # 窄口径：仅近期任务
        # 口径差异：全量（--all 保留 aggregate 值）> 窄口径
        assert full > narrow

    def test_missing_created_not_counted(self, tmp_path):
        """无 created 字段的目录不计入窄口径。"""
        from agent_go.commands.review_ledger import _recent_pending_tasks
        self._make_task(tmp_path, "task-no-created", created=None)
        assert _recent_pending_tasks(tmp_path, decided_tasks=set()) == 0

    def test_bad_created_format_not_counted(self, tmp_path):
        """created 格式异常的目录不计入窄口径，不抛异常。"""
        from agent_go.commands.review_ledger import _recent_pending_tasks
        self._make_task(tmp_path, "task-bad", created="not-a-date")
        assert _recent_pending_tasks(tmp_path, decided_tasks=set()) == 0

    def test_decided_task_excluded_even_if_recent(self, tmp_path):
        """已有 review 决策的近期任务不计入窄口径。"""
        from agent_go.commands.review_ledger import _recent_pending_tasks
        now = datetime.now(timezone.utc)
        recent = (now - timedelta(days=2)).isoformat()
        self._make_task(tmp_path, "task-decided", created=recent)
        assert _recent_pending_tasks(tmp_path, decided_tasks={"task-decided"}) == 0

    def test_naive_created_treated_as_utc(self, tmp_path):
        """无时区信息的 created 按 UTC 处理，近期任务仍计入。"""
        from agent_go.commands.review_ledger import _recent_pending_tasks
        recent = (datetime.now(timezone.utc) - timedelta(days=3)).replace(tzinfo=None).isoformat()
        self._make_task(tmp_path, "task-naive", created=recent)
        assert _recent_pending_tasks(tmp_path, decided_tasks=set()) == 1

    def test_missing_dir_returns_zero(self, tmp_path):
        """根目录不存在返回 0，不抛异常。"""
        from agent_go.commands.review_ledger import _recent_pending_tasks
        assert _recent_pending_tasks(tmp_path / "no-such", decided_tasks=set()) == 0


# ---------------------------------------------------------------- --since 与窄窗口径叠加（sub-sub-1）


class TestSinceWindowOverlap:
    """--since 与 30 天窄窗口径的叠加语义边界（钉死现状行为）。

    实现口径（cmd_review_ledger）：
    - --since 只过滤**决策事件**（事件 ts_ms 轴）：早于 since 的事件丢弃，
      无 ts_ms 的事件保留（无法判定先后）；
    - 30 天窄窗只过滤 **pending_tasks**（meta.json created 轴），与 --since
      是两条独立的轴，二者不互相收紧/放大；
    - --all 恢复 pending_tasks 全量口径（不做 30 天 created 过滤），但决策
      事件仍受 --since 过滤。
    """

    @staticmethod
    def _make_task(root, name, created_days_ago, decision_days_ago=None, decider="alice"):
        """造一个任务目录：meta.json（created=now-created_days_ago）+ 可选决策事件。"""
        now = datetime.now(timezone.utc)
        task = root / name
        task.mkdir(parents=True, exist_ok=True)
        meta = {"delivery_branch": "agent_go/" + name}
        if created_days_ago is not None:
            meta["created"] = (now - timedelta(days=created_days_ago)).isoformat()
        task.joinpath("meta.json").write_text(json.dumps(meta), encoding="utf-8")
        if decision_days_ago is not None:
            event = {"type": "gate_cleared",
                     "ts": int((now - timedelta(days=decision_days_ago)).timestamp() * 1000),
                     "data": {"gate_kind": "review", "decision": "approved", "decider": decider}}
            _write_events(task, [event])
        return task

    @staticmethod
    def _run(tmp_path, monkeypatch, since=None, all_tasks=False):
        """以 json 格式跑 cmd_review_ledger，返回解析后的 stats dict。"""
        import argparse
        import agent_go.config as config_mod
        from agent_go.commands.review_ledger import cmd_review_ledger
        monkeypatch.setattr(config_mod, "AGENT_GO_DIR", tmp_path)
        args = argparse.Namespace(since=since, fmt="json", all_tasks=all_tasks)
        buf = io.StringIO()
        with pytest.raises(SystemExit) as excinfo:
            with contextlib.redirect_stdout(buf):
                cmd_review_ledger(args)
        assert excinfo.value.code == 0
        return json.loads(buf.getvalue())

    def test_since_earlier_than_window_start_does_not_widen(self, tmp_path, monkeypatch):
        """① --since 早于 30 天窗起点：--since 不放大窗口，决策事件全保留。

        3 个决策事件（2/10/60 天前）+ 2 个无决策任务（created 5/60 天前）。
        --since 取 90 天前（早于 30 天窗起点）：决策事件不受影响（total=3），
        pending_tasks 仍按 30 天 created 窄口径（仅 1 个近期无决策任务计入）。
        """
        self._make_task(tmp_path, "t-2d", created_days_ago=2, decision_days_ago=2)
        self._make_task(tmp_path, "t-10d", created_days_ago=10, decision_days_ago=10)
        self._make_task(tmp_path, "t-60d", created_days_ago=60, decision_days_ago=60)
        self._make_task(tmp_path, "t-pending-new", created_days_ago=5)   # 无决策，窗内
        self._make_task(tmp_path, "t-pending-old", created_days_ago=60)  # 无决策，窗外
        since = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
        stats = self._run(tmp_path, monkeypatch, since=since)
        assert stats["total"] == 3  # 决策事件不受 30 天窗影响，全保留
        assert stats["pending_tasks"] == 1  # 窄口径：仅 created ≤30 天的 1 个无决策任务

    def test_since_later_than_window_start_tightens_events(self, tmp_path, monkeypatch):
        """② --since 晚于窗起点：取交集，仅保留 since 之后的决策事件。

        3 个决策事件（2/10/60 天前），--since 取 15 天前：仅 2/10 天前的 2 个
        事件保留（total=2），60 天前事件被丢弃；pending_tasks 不受影响（窄口径 1）。
        """
        self._make_task(tmp_path, "t-2d", created_days_ago=2, decision_days_ago=2)
        self._make_task(tmp_path, "t-10d", created_days_ago=10, decision_days_ago=10)
        self._make_task(tmp_path, "t-60d", created_days_ago=60, decision_days_ago=60)
        self._make_task(tmp_path, "t-pending-new", created_days_ago=5)   # 无决策，窗内
        self._make_task(tmp_path, "t-pending-old", created_days_ago=60)  # 无决策，窗外
        since = (datetime.now(timezone.utc) - timedelta(days=15)).strftime("%Y-%m-%d")
        stats = self._run(tmp_path, monkeypatch, since=since)
        assert stats["total"] == 2  # 交集：仅 since（15 天前）之后的 2 个决策事件
        assert stats["pending_tasks"] == 1  # 窄口径不受 --since 影响

    def test_decision_in_window_task_created_outside_still_counted(self, tmp_path, monkeypatch):
        """③ 决策事件在窗内、任务 created 在窗外：仍计入决策统计（钉死现状）。

        任务 created=40 天前（窗外），但决策事件 5 天前（窗内）。现状实现：
        30 天窗只过滤 pending_tasks（created 轴），不过滤决策事件（ts 轴），
        因此该决策事件照常计入 total/by_decision，且任务因已有决策不再进
        pending_tasks。这是钉死的现状行为（与直觉"窗外任务整体不计"不同）。
        """
        self._make_task(tmp_path, "t-old-created", created_days_ago=40, decision_days_ago=5)
        stats = self._run(tmp_path, monkeypatch, since=None)
        assert stats["total"] == 1  # 决策事件在窗内即计入，不看任务 created
        assert stats["by_decision"] == {"approve": 1}
        assert stats["pending_tasks"] == 0  # 已有决策的任务不进 pending

    def test_since_keeps_no_timestamp_events(self, tmp_path, monkeypatch):
        """--since 不丢弃无时间戳的决策事件（review.json 兜底且 reviewed_at 非法）。"""
        task = tmp_path / "t-nots"
        task.mkdir(parents=True)
        task.joinpath("meta.json").write_text(json.dumps(
            {"delivery_branch": "agent_go/t-nots",
             "created": (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()}),
            encoding="utf-8")
        task.joinpath("review.json").write_text(json.dumps(
            {"decision": "approved", "decider": "bob", "reviewed_at": "not-a-date"}),
            encoding="utf-8")
        since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        stats = self._run(tmp_path, monkeypatch, since=since)
        assert stats["total"] == 1  # 无 ts_ms 的事件保留（无法判定先后）
        assert stats["by_reviewer"] == {"bob": 1}

    def test_since_with_all_tasks_keeps_event_filter(self, tmp_path, monkeypatch):
        """--all 恢复 pending_tasks 全量口径，但决策事件仍受 --since 过滤。"""
        self._make_task(tmp_path, "t-2d", created_days_ago=2, decision_days_ago=2)
        self._make_task(tmp_path, "t-60d", created_days_ago=60, decision_days_ago=60)
        self._make_task(tmp_path, "t-pending-old", created_days_ago=60)  # 无决策
        since = (datetime.now(timezone.utc) - timedelta(days=15)).strftime("%Y-%m-%d")
        stats = self._run(tmp_path, monkeypatch, since=since, all_tasks=True)
        assert stats["total"] == 1  # 决策事件仍受 --since 过滤（仅 2 天前事件）
        assert stats["pending_tasks"] == 2  # 全量口径：新旧无决策任务都计入

    def test_invalid_since_exits_with_error(self, tmp_path, monkeypatch):
        """--since 非法日期：友好报错，退出码 EX_ERROR=1。"""
        import agent_go.config as config_mod
        from agent_go.commands.review_ledger import cmd_review_ledger
        monkeypatch.setattr(config_mod, "AGENT_GO_DIR", tmp_path)
        args = argparse.Namespace(since="garbage", fmt="json", all_tasks=False)
        with pytest.raises(SystemExit) as excinfo:
            cmd_review_ledger(args)
        assert excinfo.value.code == 1
