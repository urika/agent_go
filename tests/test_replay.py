"""tests/test_replay.py — 执行回放瓶颈分析（compute_bottlenecks）与渲染追加段测试。

fixture 形态与 agent_go/replay.py::_load_task_data 可读形态一致：
任务目录含 meta.json（subtasks: [{id,title,depends_on}]、results: [{subtask_id,duration_sec,status}]），
可选 metering.jsonl / plans/v*.json。
"""

import json

import pytest

from agent_go.replay import (
    _load_task_data,
    _render_ascii_timeline,
    _render_json_timeline,
    compute_bottlenecks,
)

EMPTY = {"critical_path": [], "total_wall_sec": 0.0, "idle_ratio": 0.0, "top3": []}


def _make_task(tmp_path, subtasks, results, task_id="t-1"):
    """构造 _load_task_data 可读的任务目录并返回 data dict。"""
    meta = {
        "task_id": task_id,
        "task": "demo task",
        "repo": "demo/repo",
        "created": "2026-12-14T10:00:00",
        "status": "completed",
        "subtasks": subtasks,
        "results": results,
    }
    (tmp_path / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    data = _load_task_data(tmp_path)
    assert data is not None
    return data


def _result(sid, dur, status="completed"):
    return {"subtask_id": sid, "duration_sec": dur, "status": status, "verify_ok": True}


# ── a) 两波依赖链：critical_path 按 wave 升序且逐波取最长 ──────────

class TestCriticalPathTwoWaves:
    def test_two_wave_chain_takes_longest_per_wave(self, tmp_path):
        # wave0: s1(3s) 与 s3(7s) 并行；wave1: s2 依赖 s1(5s)
        subtasks = [
            {"id": "s1", "title": "step one", "depends_on": []},
            {"id": "s3", "title": "step three", "depends_on": []},
            {"id": "s2", "title": "step two", "depends_on": ["s1"]},
        ]
        results = [_result("s1", 3), _result("s3", 7), _result("s2", 5)]
        data = _make_task(tmp_path, subtasks, results)
        assert data["waves"][0] == ["s1", "s3"] or data["waves"][0] == ["s3", "s1"]
        assert set(data["waves"][0]) == {"s1", "s3"}
        assert data["waves"][1] == ["s2"]

        bn = compute_bottlenecks(data)
        cp = bn["critical_path"]
        assert [it["id"] for it in cp] == ["s3", "s2"]          # 逐波取最长
        assert [it["wave"] for it in cp] == [0, 1]              # wave 升序
        assert [it["duration_sec"] for it in cp] == [7, 5]
        assert bn["total_wall_sec"] == pytest.approx(12.0)      # 7 + 5


# ── b) 同波并行：取该波 duration_sec 最大者 ────────────────────────

class TestSameWaveParallel:
    def test_parallel_wave_picks_max_duration(self, tmp_path):
        subtasks = [
            {"id": "a", "title": "task a", "depends_on": []},
            {"id": "b", "title": "task b", "depends_on": []},
        ]
        results = [_result("a", 3), _result("b", 7)]
        data = _make_task(tmp_path, subtasks, results)
        assert set(data["waves"][0]) == {"a", "b"}  # 同波内顺序不保证

        bn = compute_bottlenecks(data)
        cp = bn["critical_path"]
        assert len(cp) == 1
        assert cp[0]["id"] == "b"
        assert cp[0]["duration_sec"] == pytest.approx(7.0)
        assert bn["total_wall_sec"] == pytest.approx(7.0)
        # top3 按耗时降序
        assert [it["id"] for it in bn["top3"]] == ["b", "a"]


# ── c) 空数据 fail-open ───────────────────────────────────────────

class TestFailOpen:
    def test_empty_dict_returns_empty_structure(self):
        assert compute_bottlenecks({}) == EMPTY

    def test_no_subtasks_no_results_returns_empty(self, tmp_path):
        data = _make_task(tmp_path, [], [])
        assert compute_bottlenecks(data) == EMPTY

    def test_missing_meta_returns_none_and_no_raise(self, tmp_path):
        assert _load_task_data(tmp_path) is None

    def test_missing_wave_info_treated_as_wave_minus_one(self):
        # wave 信息缺失时按 wave=-1 处理，不得 KeyError
        data = {
            "subtasks": [{"id": "x", "title": "x"}],
            "results_map": {"x": {"duration_sec": 5}},
            "waves": [],
        }
        bn = compute_bottlenecks(data)
        assert bn["critical_path"][0]["wave"] == -1
        assert bn["critical_path"][0]["id"] == "x"

    def test_bad_duration_type_does_not_raise(self):
        data = {
            "subtasks": [{"id": "x"}],
            "results_map": {"x": {"duration_sec": "not-a-number"}},
            "waves": [["x"]],
        }
        bn = compute_bottlenecks(data)  # 不抛异常
        assert bn["critical_path"][0]["duration_sec"] == 0.0


# ── d) idle_ratio 数学断言（pytest.approx） ────────────────────────

class TestIdleRatio:
    def test_idle_ratio_hand_computed(self, tmp_path):
        # wave0: a=4s, b=3s 并行（取最长 4）；wave1: c 依赖 a，6s
        # wall = 4 + 6 = 10；全部 duration 总和 = 4+3+6 = 13
        # idle_ratio = 1 - total_dur/wall = 1 - 13/10 = -0.3
        # 注：wave-serial 口径下 wall 为逐波最长之和 ≤ duration 总和，
        #     故 idle_ratio ≤ 0 是该口径的数学性质；此处手算断言公式本身。
        subtasks = [
            {"id": "a", "depends_on": []},
            {"id": "b", "depends_on": []},
            {"id": "c", "depends_on": ["a"]},
        ]
        results = [_result("a", 4), _result("b", 3), _result("c", 6)]
        data = _make_task(tmp_path, subtasks, results)

        bn = compute_bottlenecks(data)
        assert bn["total_wall_sec"] == pytest.approx(10.0)
        assert bn["idle_ratio"] == pytest.approx(-0.3)
        assert bn["idle_ratio"] == pytest.approx(
            1.0 - sum(r["duration_sec"] for r in results) / bn["total_wall_sec"]
        )

    def test_zero_wall_fail_open_zero(self, tmp_path):
        # 全部 duration 缺失 → wall=0 → idle_ratio 必须 fail-open 返回 0.0
        subtasks = [{"id": "a", "depends_on": []}]
        results = [{"subtask_id": "a", "status": "completed"}]  # 无 duration_sec
        data = _make_task(tmp_path, subtasks, results)
        bn = compute_bottlenecks(data)
        assert bn["total_wall_sec"] == 0.0
        assert bn["idle_ratio"] == 0.0


# ── e) ASCII 渲染：含「瓶颈分析」标记且既有内容不变 ────────────────

class TestAsciiRendering:
    def test_ascii_contains_bottleneck_section(self, tmp_path):
        subtasks = [{"id": "s1", "title": "step one", "depends_on": []}]
        results = [_result("s1", 5)]
        data = _make_task(tmp_path, subtasks, results)

        out = _render_ascii_timeline(data)
        assert "瓶颈分析" in out
        assert "关键路径: s1" in out

    def test_ascii_existing_content_unchanged_prefix(self, tmp_path):
        # 瓶颈小节是追加段：标记之前的内容与基线（头部 + Wave Topology）一致
        subtasks = [{"id": "s1", "title": "step one", "depends_on": []}]
        results = [_result("s1", 5)]
        data = _make_task(tmp_path, subtasks, results)

        out = _render_ascii_timeline(data)
        head, sep, tail = out.partition("\n\n  ⏱ 瓶颈分析")
        assert sep, "瓶颈分析追加段应存在"
        # 基线既有内容
        assert "📋 执行回放: t-1" in head
        assert "任务: demo task" in head
        assert "Wave Topology:" in head
        assert head.endswith("Wave Topology:  W1: step one")
        # 追加段内容
        assert "关键路径: s1" in tail


# ── f) JSON 渲染：含 bottlenecks 键且既有键齐全 ────────────────────

class TestJsonRendering:
    def test_json_last_line_has_bottlenecks(self, tmp_path):
        subtasks = [
            {"id": "s1", "title": "step one", "depends_on": []},
            {"id": "s2", "title": "step two", "depends_on": ["s1"]},
        ]
        results = [_result("s1", 3), _result("s2", 5)]
        data = _make_task(tmp_path, subtasks, results)

        out = _render_json_timeline(data)
        lines = [ln for ln in out.split("\n") if ln]
        assert lines, "JSON 渲染不应为空"

        # 既有事件行逐行可解析且键齐全（ts/event/data）
        for ln in lines[:-1]:
            event = json.loads(ln)
            assert set(event) >= {"ts", "event", "data"}
        assert json.loads(lines[0])["event"] == "task.start"

        # 末行附 bottlenecks 键
        last = json.loads(lines[-1])
        assert "bottlenecks" in last
        bn = last["bottlenecks"]
        assert set(bn) == {"critical_path", "total_wall_sec", "idle_ratio", "top3"}
        assert [it["id"] for it in bn["critical_path"]] == ["s1", "s2"]