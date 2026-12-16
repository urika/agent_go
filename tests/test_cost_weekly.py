"""tests/test_cost_weekly.py — 任务成本周报纯函数层测试。

tmp_path 构造 3 个任务、2 个自然周的 metering 样本（含坏行、缺 ts 行、
本地+云混合模型），断言：聚合数字精确、本地/云分离、坏行跳过、
空目录返回空聚合、tz 偏移不改变 ISO 周归属（固定日期断言）。
"""

import json

import pytest

from agent_go.cost_weekly import (
    aggregate_weekly,
    render_json,
    render_markdown,
    scan_task_dirs,
)

LOCAL_MODEL = "mlx-community/Qwen3.8-27B-4bit"
CLOUD_MODEL = "claude-sonnet-4-6"


def _write_metering(task_dir, lines, tmp_path):
    """写 metering.jsonl；lines 为 str（原样）或 dict（json 序列化）。"""
    task_dir.mkdir(parents=True, exist_ok=True)
    path = task_dir / "metering.jsonl"
    with path.open("w", encoding="utf-8") as f:
        for line in lines:
            if isinstance(line, str):
                f.write(line + "\n")
            else:
                f.write(json.dumps(line) + "\n")
    return path


def _row(role, model, ptok, ctok, cost, ts, task_id):
    return {
        "role": role,
        "model": model,
        "actual_model": model,
        "prompt_tokens": ptok,
        "completion_tokens": ctok,
        "cost_usd": cost,
        "ts": ts,
        "task_id": task_id,
    }


@pytest.fixture
def sample_tasks(tmp_path):
    """3 个任务、2 个自然周（2026-W50 与 2026-W51）的 metering 样本。

    W50（12-07 周一）：task-a（云 planner + 云 worker）、task-b（本地 planner）
    W51（12-14 周一）：task-a（云 worker）、task-c（本地 worker + 缺 ts 行）
    另含：坏 JSON 行、缺 metering 文件的 task-d。
    """
    _write_metering(tmp_path / "task-a", [
        _row("planner", CLOUD_MODEL, 1000, 200, 0.05, "2026-12-07T10:00:00", "task-a"),
        _row("worker", CLOUD_MODEL, 5000, 800, 0.20, "2026-12-07T11:00:00", "task-a"),
        _row("worker", CLOUD_MODEL, 3000, 400, 0.10, "2026-12-14T09:00:00", "task-a"),
    ], tmp_path)
    _write_metering(tmp_path / "task-b", [
        _row("planner", LOCAL_MODEL, 800, 100, 0.01, "2026-12-08T10:00:00", "task-b"),
    ], tmp_path)
    _write_metering(tmp_path / "task-c", [
        _row("worker", LOCAL_MODEL, 2000, 300, 0.02, "2026-12-15T10:00:00", "task-c"),
        # 缺 ts 行 → unknown 周
        {"role": "worker", "actual_model": CLOUD_MODEL, "prompt_tokens": 100,
         "completion_tokens": 10, "cost_usd": 0.03, "task_id": "task-c"},
    ], tmp_path)
    # task-d：坏 JSON 行 + 空行 + 缺字段行
    _write_metering(tmp_path / "task-d", [
        "{not valid json",
        "",
        {"role": "planner", "task_id": "task-d"},  # 缺全部计量字段
    ], tmp_path)
    # task-e：目录存在但没有 metering.jsonl
    (tmp_path / "task-e").mkdir()
    return tmp_path


class TestScanTaskDirs:
    def test_scan_counts_rows(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        # task-a 3 + task-b 1 + task-c 2 + task-d 1（坏行/空行跳过，缺字段行保留）= 7
        assert len(rows) == 7
        task_ids = {r["task_id"] for r in rows}
        assert task_ids == {"task-a", "task-b", "task-c", "task-d"}

    def test_missing_dir_returns_empty(self, tmp_path):
        assert scan_task_dirs(tmp_path / "does-not-exist") == []

    def test_empty_dir_returns_empty(self, tmp_path):
        assert scan_task_dirs(tmp_path) == []

    def test_bad_line_skipped(self, tmp_path):
        _write_metering(tmp_path / "task-x", [
            "{broken",
            _row("worker", CLOUD_MODEL, 1, 1, 0.1, "2026-12-07T10:00:00", "task-x"),
        ], tmp_path)
        rows = scan_task_dirs(tmp_path)
        assert len(rows) == 1
        assert rows[0]["role"] == "worker"

    def test_missing_fields_tolerated(self, tmp_path):
        _write_metering(tmp_path / "task-y", [
            {"role": "planner"},
        ], tmp_path)
        rows = scan_task_dirs(tmp_path)
        assert len(rows) == 1
        assert rows[0]["prompt_tokens"] is None
        assert rows[0]["ts"] is None


class TestAggregateWeekly:
    def test_week_keys(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        assert set(agg.keys()) == {"2026-W50", "2026-W51", "unknown"}

    def test_w50_exact_numbers(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        w50 = agg["2026-W50"]
        # task-a planner(1000/200/0.05 云) + task-a worker(5000/800/0.20 云)
        # + task-b planner(800/100/0.01 本地)
        assert w50["task_count"] == 2
        assert w50["planner_calls"] == 2
        assert w50["worker_calls"] == 1
        assert w50["input_tokens"] == 1000 + 5000 + 800
        assert w50["output_tokens"] == 200 + 800 + 100
        assert w50["cloud_cost_usd"] == pytest.approx(0.25)
        assert w50["local_cost_usd"] == pytest.approx(0.01)

    def test_w51_exact_numbers(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        w51 = agg["2026-W51"]
        # task-a worker(3000/400/0.10 云) + task-c worker(2000/300/0.02 本地)
        assert w51["task_count"] == 2
        assert w51["planner_calls"] == 0
        assert w51["worker_calls"] == 2
        assert w51["input_tokens"] == 3000 + 2000
        assert w51["output_tokens"] == 400 + 300
        assert w51["cloud_cost_usd"] == pytest.approx(0.10)
        assert w51["local_cost_usd"] == pytest.approx(0.02)

    def test_unknown_week_for_missing_ts(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        unk = agg["unknown"]
        # task-c 缺 ts 行：云 worker，100/10 tokens，0.03；
        # 另有 task-d 缺字段行（planner，无 ts，计量按 0）
        assert unk["task_count"] == 2
        assert unk["worker_calls"] == 1
        assert unk["planner_calls"] == 1
        assert unk["input_tokens"] == 100
        assert unk["output_tokens"] == 10
        assert unk["cloud_cost_usd"] == pytest.approx(0.03)
        assert unk["local_cost_usd"] == pytest.approx(0.0)

    def test_local_cloud_separation(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        total_local = sum(b["local_cost_usd"] for b in agg.values())
        total_cloud = sum(b["cloud_cost_usd"] for b in agg.values())
        assert total_local == pytest.approx(0.01 + 0.02)
        assert total_cloud == pytest.approx(0.05 + 0.20 + 0.10 + 0.03)

    def test_empty_rows_returns_empty_agg(self):
        assert aggregate_weekly([]) == {}

    def test_bad_rows_isolated(self):
        agg = aggregate_weekly([None, "not-a-dict", 42])
        assert agg == {}

    def test_tz_offset_does_not_change_iso_week(self):
        # 固定日期断言：2026-12-07T23:00 UTC 在 +8 下是 12-08 07:00（同属 W50）；
        # 在 -12 下是 12-07 11:00（也属 W50）。周一深夜不跨周。
        row = _row("worker", CLOUD_MODEL, 10, 10, 0.1, "2026-12-07T23:00:00", "t")
        for offset in (8, 0, -12, 14):
            agg = aggregate_weekly([row], tz_offset=offset)
            assert set(agg.keys()) == {"2026-W50"}, "offset=%s" % offset

    def test_tz_offset_can_shift_week_at_boundary(self):
        # 2026-12-13T23:30 UTC（周日）：+8 → 12-14 07:30 周一 → W51；
        # 0 → W50。证明 tz_offset 生效且 ISO 周归属由平移后时间决定。
        row = _row("worker", CLOUD_MODEL, 10, 10, 0.1, "2026-12-13T23:30:00", "t")
        assert set(aggregate_weekly([row], tz_offset=0).keys()) == {"2026-W50"}
        assert set(aggregate_weekly([row], tz_offset=8).keys()) == {"2026-W51"}

    def test_missing_local_models_all_cloud(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows)  # 不传 local_models → 全云
        total_local = sum(b["local_cost_usd"] for b in agg.values())
        total_cloud = sum(b["cloud_cost_usd"] for b in agg.values())
        assert total_local == 0.0
        assert total_cloud == pytest.approx(0.05 + 0.20 + 0.01 + 0.10 + 0.02 + 0.03)


class TestRender:
    def test_markdown_week_descending(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        md = render_markdown(agg)
        assert md.startswith("# 任务成本周报")
        # 周倒序：W51 在 W50 前；unknown 最后
        assert md.index("2026-W51") < md.index("2026-W50")
        assert md.index("2026-W50") < md.index("unknown")

    def test_markdown_empty(self):
        md = render_markdown({})
        assert "无计量数据" in md

    def test_markdown_weeks_limit(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        md = render_markdown(agg, weeks=1)
        assert "2026-W51" in md
        assert "2026-W50" not in md

    def test_json_roundtrip(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        data = json.loads(render_json(agg))
        assert set(data.keys()) == {"2026-W50", "2026-W51", "unknown"}
        assert data["2026-W50"]["task_count"] == 2

    def test_json_empty(self):
        assert json.loads(render_json({})) == {}

    def test_json_weeks_limit(self, sample_tasks):
        rows = scan_task_dirs(sample_tasks)
        agg = aggregate_weekly(rows, local_models={LOCAL_MODEL})
        data = json.loads(render_json(agg, weeks=1))
        assert "2026-W51" in data
        assert "2026-W50" not in data
