"""audit_export 测试：tmp 造假四类记录，验证时间窗过滤 / json+csv 两格式 / 缺文件容错 / 只读性。"""
import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_go.audit_export import export_audit

# 时间窗：2026-06-01 ~ 2026-06-30（UTC，闭区间）
SINCE = datetime(2026, 6, 1, tzinfo=timezone.utc)
UNTIL = datetime(2026, 6, 30, tzinfo=timezone.utc)
TS_IN_ISO = "2026-06-15T10:00:00+00:00"
TS_IN_LATE = "2026-06-20T12:00:00+00:00"
TS_OUT_EARLY = "2026-01-05T08:00:00+00:00"
TS_OUT_LATE = "2026-09-01T08:00:00+00:00"
TS_IN_MS = int(datetime(2026, 6, 25, tzinfo=timezone.utc).timestamp() * 1000)  # epoch 毫秒
TS_OUT_MS = int(datetime(2026, 2, 1, tzinfo=timezone.utc).timestamp() * 1000)


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                    encoding="utf-8")


@pytest.fixture
def base(tmp_path: Path) -> Path:
    """构造四类记录的假数据根目录。"""
    root = tmp_path / "agent_go_data"

    # 任务 A：metering 4 条（窗内 ISO / 窗外 / 无 ts / 窗内 epoch 毫秒）
    _write_jsonl(root / "task-20260601-000000-111-aaaa" / "metering.jsonl", [
        {"role": "planner", "cost_usd": 0.01, "ts": TS_IN_ISO},
        {"role": "worker", "cost_usd": 0.02, "ts": TS_OUT_EARLY},
        {"role": "worker", "cost_usd": 0.03},                      # 无 ts
        {"role": "worker", "cost_usd": 0.04, "ts": TS_IN_MS},      # epoch 毫秒字符串兼容也验
    ])
    # 任务 B：metering 1 条窗内（验跨任务聚合 + task_id 注记）
    _write_jsonl(root / "task-20260602-000000-222-bbbb" / "metering.jsonl", [
        {"role": "planner", "cost_usd": 0.05, "ts": TS_IN_LATE},
    ])

    # decision_log：2 条（窗内/窗外）
    _write_jsonl(root / "decision_log.jsonl", [
        {"change": "worker_models.hard 调整", "confirmer": "approver:zhang.san",
         "_event_type": "decision", "ts": TS_IN_ISO},
        {"change": "旧决策", "confirmer": "cli", "_event_type": "decision",
         "ts": TS_OUT_LATE},
    ])

    # web_audit：2 条（窗内含嵌套 params / 窗外）
    _write_jsonl(root / "web_audit.jsonl", [
        {"op": "tasks.run", "params": {"repo": "/tmp/r", "task": "做点事"}, "ok": True,
         "ts": TS_IN_ISO},
        {"op": "tasks.cancel", "params": {}, "ok": True, "ts": TS_OUT_EARLY},
    ])

    # 任务 A events：registry/审批类过滤 + 时间窗
    _write_jsonl(root / "task-20260601-000000-111-aaaa" / "events.jsonl", [
        {"seq": 1, "ts": TS_IN_MS, "type": "plan", "data": {"steps": 3}},          # 非目标类型
        {"seq": 2, "ts": TS_IN_MS, "type": "review_decision", "data": {"decision": "approve"}},
        {"seq": 3, "ts": TS_IN_MS, "type": "subtask_start",                        # registry 在 data
         "data": {"sub_id": "sub-1", "registry": {"initiator": "cli"}}},
        {"seq": 4, "ts": TS_IN_MS, "type": "subtask_end",                          # registry 顶层
         "registry": {"initiator": "web:admin"}, "data": {}},
        {"seq": 5, "ts": TS_OUT_MS, "type": "confirm_plan", "data": {}},           # 目标类型但窗外
    ])
    # 任务 B events：1 条窗外 registry（不导出）
    _write_jsonl(root / "task-20260602-000000-222-bbbb" / "events.jsonl", [
        {"seq": 1, "ts": TS_OUT_MS, "type": "subtask_start",
         "data": {"registry": {"initiator": "cli"}}},
    ])
    return root


class TestJsonExport:
    def test_full_export_counts_and_files(self, base: Path, tmp_path: Path):
        out = tmp_path / "export"
        manifest = export_audit(out, base_dir=base)
        assert manifest["fmt"] == "json"
        assert manifest["missing"] == []
        assert set(manifest["files"]) == {"metering", "decision_log", "web_audit", "events"}
        for name, path in manifest["files"].items():
            assert Path(path).exists() and path.endswith(".json")
        # 无时间窗：全量（metering 5 条 + 无 ts 记录也保留；
        # events = 任务A 4 条 registry/审批类 + 任务B 1 条 registry）
        assert manifest["counts"] == {"metering": 5, "decision_log": 2,
                                      "web_audit": 2, "events": 5}

    def test_task_id_annotation(self, base: Path, tmp_path: Path):
        manifest = export_audit(tmp_path / "e", base_dir=base)
        metering = json.loads(Path(manifest["files"]["metering"]).read_text())["records"]
        by_task = {r["task_id"] for r in metering}
        assert by_task == {"task-20260601-000000-111-aaaa", "task-20260602-000000-222-bbbb"}
        events = json.loads(Path(manifest["files"]["events"]).read_text())["records"]
        assert all(r["task_id"] for r in events)

    def test_window_filtering(self, base: Path, tmp_path: Path):
        manifest = export_audit(tmp_path / "e", since=SINCE, until=UNTIL, base_dir=base)
        # metering：窗内 3（两条 ISO + 一条 epoch 毫秒）；无 ts 记录被排除；窗外 2 条排除
        assert manifest["counts"]["metering"] == 3
        # decision_log / web_audit：各剩 1 条窗内
        assert manifest["counts"]["decision_log"] == 1
        assert manifest["counts"]["web_audit"] == 1
        # events：窗内 3 条 registry/审批类（review_decision + registry×2）；窗外 confirm_plan 排除
        assert manifest["counts"]["events"] == 3
        metering = json.loads(Path(manifest["files"]["metering"]).read_text())["records"]
        assert TS_OUT_EARLY not in json.dumps(metering)
        events = json.loads(Path(manifest["files"]["events"]).read_text())["records"]
        types = {r["type"] for r in events}
        assert types == {"review_decision", "subtask_start", "subtask_end"}

    def test_iso_string_window(self, base: Path, tmp_path: Path):
        """since/until 传 ISO 字符串同样生效。"""
        manifest = export_audit(tmp_path / "e", since="2026-06-01T00:00:00+00:00",
                                until="2026-06-30T00:00:00+00:00", base_dir=base)
        assert manifest["counts"]["decision_log"] == 1


class TestCsvExport:
    def test_csv_roundtrip(self, base: Path, tmp_path: Path):
        out = tmp_path / "csv"
        manifest = export_audit(out, since=SINCE, until=UNTIL, fmt="csv", base_dir=base)
        assert all(p.endswith(".csv") for p in manifest["files"].values())
        for name in manifest["files"]:
            with open(manifest["files"][name], encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            assert len(rows) == manifest["counts"][name], name

    def test_csv_nested_cell_is_json(self, base: Path, tmp_path: Path):
        manifest = export_audit(tmp_path / "e", since=SINCE, until=UNTIL,
                                fmt="csv", base_dir=base)
        with open(manifest["files"]["web_audit"], encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1
        assert rows[0]["op"] == "tasks.run"
        assert json.loads(rows[0]["params"]) == {"repo": "/tmp/r", "task": "做点事"}
        assert rows[0]["ok"] == "true"


class TestTolerance:
    def test_empty_base_dir(self, tmp_path: Path):
        """根目录不存在 / 无任何记录：四文件仍生成（空），missing 全列，不抛异常。"""
        manifest = export_audit(tmp_path / "e", base_dir=tmp_path / "nothing")
        assert manifest["counts"] == {"metering": 0, "decision_log": 0,
                                      "web_audit": 0, "events": 0}
        assert sorted(manifest["missing"]) == ["decision_log", "events", "metering", "web_audit"]
        payload = json.loads(Path(manifest["files"]["web_audit"]).read_text())
        assert payload["count"] == 0 and payload["records"] == []

    def test_partial_sources(self, tmp_path: Path):
        base = tmp_path / "b"
        _write_jsonl(base / "decision_log.jsonl", [{"change": "x", "ts": TS_IN_ISO}])
        manifest = export_audit(tmp_path / "e", base_dir=base)
        assert manifest["counts"]["decision_log"] == 1
        assert sorted(manifest["missing"]) == ["events", "metering", "web_audit"]

    def test_corrupt_lines_skipped(self, tmp_path: Path):
        base = tmp_path / "b"
        base.mkdir()
        (base / "web_audit.jsonl").write_text(
            "not json\n" + json.dumps({"op": "ok1", "ts": TS_IN_ISO}) + "\n\n"
            "[1,2,3]\n", encoding="utf-8")
        manifest = export_audit(tmp_path / "e", base_dir=base)
        assert manifest["counts"]["web_audit"] == 1

    def test_default_base_dir_from_config(self, tmp_path: Path, monkeypatch):
        """base_dir 缺省时调用时解析 config.AGENT_GO_DIR（可 monkeypatch）。"""
        import agent_go.config as cfg
        fake = tmp_path / "cfg_data"
        _write_jsonl(fake / "decision_log.jsonl", [{"change": "y"}])
        monkeypatch.setattr(cfg, "AGENT_GO_DIR", fake)
        manifest = export_audit(tmp_path / "e")
        assert manifest["counts"]["decision_log"] == 1

    def test_invalid_fmt_rejected(self, tmp_path: Path):
        with pytest.raises(ValueError):
            export_audit(tmp_path / "e", fmt="xlsx", base_dir=tmp_path)


class TestReadOnly:
    def test_sources_untouched(self, base: Path, tmp_path: Path):
        """导出绝不修改源文件（逐字节比对）。"""
        before = {p: p.read_bytes()
                  for p in sorted(base.rglob("*.jsonl"))}
        export_audit(tmp_path / "e", since=SINCE, until=UNTIL, fmt="csv", base_dir=base)
        export_audit(tmp_path / "e2", base_dir=base)
        after = {p: p.read_bytes()
                 for p in sorted(base.rglob("*.jsonl"))}
        assert set(before) == set(after)
        assert before == after
