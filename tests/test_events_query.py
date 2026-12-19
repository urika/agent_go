"""events_query 跨任务事件查询引擎测试。

覆盖（交付件⑦⑧）：
- 扫描容错：坏 JSON 行跳过、空目录、缺 events.jsonl、坏目录、单任务损坏不影响整体；
- 来源标记：每行带 task_id（目录名）；
- 过滤口径：event_type/task_id/subtask_id 精确匹配、多条件组合、纯函数不修改输入、
  多值 task_id（list OR 语义）与 CLI --task 逗号分隔解析；
- 时间两形态：ISO（日期/带时间/带偏移）与「N小时前/N分钟前」相对时间；非法返回 None；
- since/until 边界（含无时间戳行保留的 fail-open 口径）；
- 聚合器：count_by_event/count_by_task 计数与排序；
- render_md：明细表 + 双聚合表、limit 截断、空输入，及边界口径
  （空态提示行、单条结果无复数歧义、超长内容截断到 200 字符加省略标记）；
- 性能守卫：300 任务目录 × 20 行事件，5 秒内扫完。
"""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from agent_go.events_query import (
    count_by_event,
    count_by_task,
    iter_task_events,
    parse_time_spec,
    query_events,
    render_md,
)


def _write_events(task_dir, events):
    """把事件 dict 列表逐行写入 events.jsonl；字符串原样写入（用于坏行）。"""
    task_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    for e in events:
        lines.append(e if isinstance(e, str) else json.dumps(e, ensure_ascii=False))
    task_dir.joinpath("events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _event(etype="verify", ts_ms=1_700_000_000_000, seq=1, **data):
    return {"seq": seq, "ts": ts_ms, "type": etype, "data": data}


# ---------------------------------------------------------------- 扫描容错


class TestIterTaskEvents:
    def test_basic_scan_with_task_id(self, tmp_path):
        """正常扫描：行带 task_id 来源（目录名）。"""
        _write_events(tmp_path / "task-a", [_event("plan")])
        _write_events(tmp_path / "task-b", [_event("commit", seq=2)])
        rows = list(iter_task_events(tmp_path))
        assert len(rows) == 2
        by_task = {r["task_id"]: r["type"] for r in rows}
        assert by_task == {"task-a": "plan", "task-b": "commit"}

    def test_bad_json_line_skipped(self, tmp_path):
        """坏 JSON 行跳过，好行保留，不抛异常。"""
        _write_events(tmp_path / "task-a", [
            _event("plan"),
            "{not valid json",
            "",
            _event("verify", seq=3),
        ])
        rows = list(iter_task_events(tmp_path))
        assert [r["type"] for r in rows] == ["plan", "verify"]

    def test_non_dict_line_skipped(self, tmp_path):
        """非对象行（数组/标量）跳过。"""
        _write_events(tmp_path / "task-a", [
            "[1, 2, 3]",
            "42",
            json.dumps(_event("plan")),
        ])
        rows = list(iter_task_events(tmp_path))
        assert len(rows) == 1
        assert rows[0]["type"] == "plan"

    def test_missing_events_file_skipped(self, tmp_path):
        """无 events.jsonl 的任务目录跳过。"""
        (tmp_path / "task-empty").mkdir()
        _write_events(tmp_path / "task-a", [_event("plan")])
        rows = list(iter_task_events(tmp_path))
        assert len(rows) == 1
        assert rows[0]["task_id"] == "task-a"

    def test_broken_dir_does_not_break_others(self, tmp_path):
        """单任务损坏（events.jsonl 是目录而非文件）不影响整体。"""
        bad = tmp_path / "task-bad"
        bad.mkdir()
        bad.joinpath("events.jsonl").mkdir()  # 目录占位 → open 抛 IsADirectoryError
        _write_events(tmp_path / "task-good", [_event("plan")])
        rows = list(iter_task_events(tmp_path))
        assert len(rows) == 1
        assert rows[0]["task_id"] == "task-good"

    def test_missing_root_returns_empty(self, tmp_path):
        """根目录不存在 → 空迭代，不抛异常。"""
        rows = list(iter_task_events(tmp_path / "no-such-dir"))
        assert rows == []

    def test_empty_root_returns_empty(self, tmp_path):
        """空目录 → 空迭代。"""
        assert list(iter_task_events(tmp_path)) == []

    def test_non_dir_entries_skipped(self, tmp_path):
        """根下的普通文件跳过。"""
        tmp_path.joinpath("loose-file.txt").write_text("x", encoding="utf-8")
        _write_events(tmp_path / "task-a", [_event("plan")])
        rows = list(iter_task_events(tmp_path))
        assert len(rows) == 1

    def test_is_generator(self, tmp_path):
        """iter_task_events 是惰性生成器（流式）。"""
        import types
        gen = iter_task_events(tmp_path)
        assert isinstance(gen, types.GeneratorType)


# ---------------------------------------------------------------- 时间解析


class TestParseTimeSpec:
    def test_iso_date(self):
        """ISO 日期（无时间）→ UTC 零点 epoch 毫秒。"""
        result = parse_time_spec("2026-12-01")
        expected = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp() * 1000)
        assert result == expected

    def test_iso_datetime(self):
        """ISO 日期时间（无时区按 UTC）。"""
        result = parse_time_spec("2026-12-01T12:00:00")
        expected = int(datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        assert result == expected

    def test_iso_with_offset(self):
        """ISO 带偏移量按偏移解析。"""
        result = parse_time_spec("2026-12-01T00:00:00+08:00")
        expected = int(datetime(2026, 11, 30, 16, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        assert result == expected

    def test_relative_hours(self):
        """「N小时前」= now - N*3600s。"""
        now_ms = 1_700_000_000_000
        result = parse_time_spec("2小时前", now_ms=now_ms)
        assert result == now_ms - 2 * 3600_000

    def test_relative_minutes(self):
        """「N分钟前」= now - N*60s。"""
        now_ms = 1_700_000_000_000
        result = parse_time_spec("30分钟前", now_ms=now_ms)
        assert result == now_ms - 30 * 60_000

    def test_relative_zero(self):
        """「0分钟前」= now。"""
        now_ms = 1_700_000_000_000
        assert parse_time_spec("0分钟前", now_ms=now_ms) == now_ms

    def test_relative_default_now(self):
        """不传 now_ms 时用当前时间（允许 ±5s 误差）。"""
        before = int(time.time() * 1000)
        result = parse_time_spec("1小时前")
        after = int(time.time() * 1000)
        assert result is not None
        assert before - 3600_000 - 5000 <= result <= after - 3600_000 + 5000

    def test_invalid_returns_none(self):
        """非法输入返回 None。"""
        assert parse_time_spec("not-a-time") is None
        assert parse_time_spec("") is None
        assert parse_time_spec("   ") is None
        assert parse_time_spec("-5分钟前") is None  # 负数
        assert parse_time_spec("abc小时前") is None
        assert parse_time_spec(None) is None
        assert parse_time_spec(True) is None  # bool 拒绝
        assert parse_time_spec([1]) is None

    def test_epoch_passthrough(self):
        """int/float epoch 毫秒透传。"""
        assert parse_time_spec(1_700_000_000_000) == 1_700_000_000_000
        assert parse_time_spec(1_700_000_000_000.5) == 1_700_000_000_000


# ---------------------------------------------------------------- 过滤口径


class TestQueryEvents:
    def _rows(self):
        return [
            {"seq": 1, "ts": 1_700_000_000_000, "type": "plan",
             "data": {"steps": 3}, "task_id": "task-a"},
            {"seq": 2, "ts": 1_700_003_600_000, "type": "verify",
             "data": {"sub_id": "sub-1", "ok": True}, "task_id": "task-a"},
            {"seq": 3, "ts": 1_700_007_200_000, "type": "verify",
             "data": {"subtask_id": "sub-2", "ok": False}, "task_id": "task-b"},
            {"seq": 4, "ts": 1_700_010_800_000, "type": "commit",
             "data": {"tag": "t"}, "task_id": "task-b"},
        ]

    def test_filter_by_event_type(self):
        rows = query_events(self._rows(), event_type="verify")
        assert len(rows) == 2
        assert all(r["type"] == "verify" for r in rows)

    def test_filter_by_task_id(self):
        rows = query_events(self._rows(), task_id="task-b")
        assert len(rows) == 2
        assert all(r["task_id"] == "task-b" for r in rows)

    def test_filter_by_subtask_id_both_keys(self):
        """sub_id 与 subtask_id 两种载荷键都命中。"""
        assert len(query_events(self._rows(), subtask_id="sub-1")) == 1
        assert len(query_events(self._rows(), subtask_id="sub-2")) == 1
        assert query_events(self._rows(), subtask_id="sub-9") == []

    def test_combined_filters(self):
        rows = query_events(self._rows(), event_type="verify", task_id="task-a")
        assert len(rows) == 1
        assert rows[0]["data"]["sub_id"] == "sub-1"

    def test_since_until_epoch_ms(self):
        rows = query_events(self._rows(), since=1_700_003_600_000, until=1_700_007_200_000)
        assert [r["seq"] for r in rows] == [2, 3]  # 边界含端点

    def test_since_iso_string(self):
        """since 接受 ISO 字符串。"""
        iso = datetime.fromtimestamp(1_700_003_600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        rows = query_events(self._rows(), since=iso)
        assert [r["seq"] for r in rows] == [2, 3, 4]

    def test_until_relative_string(self):
        """until 接受「N小时前」相对字符串。"""
        now_ms = 1_700_010_800_000 + 3600_000  # 最后一行之后 1 小时
        rows = query_events(self._rows(), until="1小时前", since=None)
        # 无法注入 now——相对解析用真实当前时间，这里只验证不抛异常且是 list
        assert isinstance(rows, list)

    def test_no_timestamp_rows_kept(self):
        """无时间戳的行在 since/until 过滤下保留（fail-open 口径）。"""
        rows = self._rows() + [{"seq": 5, "type": "plan", "data": {}, "task_id": "task-a"}]
        out = query_events(rows, since=0)
        assert len(out) == 5  # 无 ts 的行保留

    def test_pure_function_no_mutation(self):
        """纯函数：不修改输入列表与行对象。"""
        rows = self._rows()
        snapshot = json.dumps(rows, sort_keys=True)
        query_events(rows, event_type="verify", since=0)
        assert json.dumps(rows, sort_keys=True) == snapshot

    def test_empty_rows(self):
        assert query_events([], event_type="verify") == []

    def test_no_filters_returns_all(self):
        rows = self._rows()
        assert query_events(rows) == rows  # 同一列表对象（无过滤时直接返回）

    def test_filter_by_task_id_list_union(self):
        """多值 task_id（list）命中任一即入选：两值事件的并集（OR 语义）。"""
        rows = query_events(self._rows(), task_id=["task-a", "task-b"])
        assert [r["seq"] for r in rows] == [1, 2, 3, 4]
        # 并集不小于任一单值结果
        assert len(rows) >= len(query_events(self._rows(), task_id="task-a"))
        assert len(rows) >= len(query_events(self._rows(), task_id="task-b"))

    def test_filter_by_task_id_list_with_nonexistent(self):
        """列表含不存在的 task_id 不影响其他值：a 的事件仍正常返回。"""
        rows = query_events(self._rows(), task_id=["task-a", "not-exist-task"])
        assert [r["seq"] for r in rows] == [1, 2]
        assert all(r["task_id"] == "task-a" for r in rows)
        # 与单值 task-a 结果一致（不存在值不产生副作用）
        assert rows == query_events(self._rows(), task_id="task-a")

    def test_filter_by_task_id_list_and_event_type_intersection(self):
        """多值 task 与 event_type 叠加：task 命中任一 AND type 精确匹配（交集）。"""
        rows = query_events(self._rows(), task_id=["task-a", "task-b"], event_type="verify")
        assert [r["seq"] for r in rows] == [2, 3]
        # task-a 的 plan 行（seq=1）与 task-b 的 commit 行（seq=4）被 type 排除
        assert all(r["type"] == "verify" for r in rows)
        assert {r["task_id"] for r in rows} == {"task-a", "task-b"}

    def test_filter_by_task_id_list_purity(self):
        """多值过滤同样不修改入参（纯函数口径一致）。"""
        rows = self._rows()
        snapshot = json.dumps(rows, sort_keys=True)
        query_events(rows, task_id=["task-a", "task-b"], event_type="verify")
        assert json.dumps(rows, sort_keys=True) == snapshot


# ---------------------------------------------------------------- CLI 多值 --task


class TestEventsQueryCliMultiTask:
    """CLI --task 逗号分隔多值解析（经 register/dispatch 真实驱动子命令）。"""

    def _run(self, monkeypatch, capsys, tasks_dir, task_arg, extra=None):
        """构造 events-query 子命令并执行，返回 --format json 的解析结果。"""
        import argparse
        from agent_go import console as console_mod
        from agent_go.commands import events_query as eq_cmd

        monkeypatch.setattr("agent_go.config.AGENT_GO_DIR", tasks_dir)
        # 确保输出走非 quiet 的默认 Console（_LazyConsole 按属性访问解析）
        monkeypatch.setattr(console_mod, "_default_console", console_mod.Console())
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers(dest="command")
        dispatch = {}
        eq_cmd.register(subparsers, dispatch)
        argv = ["events-query", "--task", task_arg, "--format", "json"]
        if extra:
            argv.extend(extra)
        args = parser.parse_args(argv)
        with pytest.raises(SystemExit) as exc_info:
            dispatch["events-query"](args)
        assert exc_info.value.code == 0
        return json.loads(capsys.readouterr().out)

    def test_cli_task_comma_multi_union(self, tmp_path, monkeypatch, capsys):
        """--task 'a,b' 命中两任务事件的并集。"""
        _write_events(tmp_path / "task-a", [_event("plan", seq=1)])
        _write_events(tmp_path / "task-b", [_event("verify", seq=2)])
        _write_events(tmp_path / "task-c", [_event("commit", seq=3)])
        payload = self._run(monkeypatch, capsys, tmp_path, "task-a,task-b")
        assert payload["total"] == 2
        assert set(payload["by_task"]) == {"task-a", "task-b"}
        assert {e["task_id"] for e in payload["events"]} == {"task-a", "task-b"}

    def test_cli_task_single_value_unchanged(self, tmp_path, monkeypatch, capsys):
        """单值 --task a 行为与改动前完全一致（回归守卫）。"""
        _write_events(tmp_path / "task-a", [_event("plan", seq=1)])
        _write_events(tmp_path / "task-b", [_event("verify", seq=2)])
        payload = self._run(monkeypatch, capsys, tmp_path, "task-a")
        assert payload["total"] == 1
        assert payload["events"][0]["task_id"] == "task-a"

    def test_cli_task_strip_and_empty_items(self, tmp_path, monkeypatch, capsys):
        """首尾空白与空项被清理：' a , , b ' 等价 'a,b'；全空项视为未提供。"""
        _write_events(tmp_path / "task-a", [_event("plan", seq=1)])
        _write_events(tmp_path / "task-b", [_event("verify", seq=2)])
        payload = self._run(monkeypatch, capsys, tmp_path, " task-a , , task-b ")
        assert payload["total"] == 2
        assert set(payload["by_task"]) == {"task-a", "task-b"}
        # 全空项 → 不过滤，返回全部事件
        payload_all = self._run(monkeypatch, capsys, tmp_path, " , , ")
        assert payload_all["total"] == 2

    def test_cli_task_multi_with_type_intersection(self, tmp_path, monkeypatch, capsys):
        """CLI 多值 --task 与 --type 叠加：task 命中任一 AND type 精确。"""
        _write_events(tmp_path / "task-a", [_event("plan", seq=1), _event("verify", seq=2)])
        _write_events(tmp_path / "task-b", [_event("verify", seq=3), _event("commit", seq=4)])
        payload = self._run(monkeypatch, capsys, tmp_path, "task-a,task-b",
                            extra=["--type", "verify"])
        assert payload["total"] == 2
        assert {e["seq"] for e in payload["events"]} == {2, 3}


# ---------------------------------------------------------------- 聚合器


class TestAggregators:
    def test_count_by_event(self):
        rows = [
            {"type": "verify", "task_id": "a"},
            {"type": "verify", "task_id": "a"},
            {"type": "plan", "task_id": "b"},
        ]
        result = count_by_event(rows)
        assert result == {"verify": 2, "plan": 1}  # 计数降序

    def test_count_by_event_sort_tie(self):
        """同计数按 type 升序。"""
        rows = [{"type": "b", "task_id": "x"}, {"type": "a", "task_id": "x"}]
        assert list(count_by_event(rows)) == ["a", "b"]

    def test_count_by_task(self):
        rows = [
            {"type": "verify", "task_id": "a"},
            {"type": "plan", "task_id": "b"},
            {"type": "plan", "task_id": "b"},
        ]
        assert count_by_task(rows) == {"b": 2, "a": 1}

    def test_missing_keys_skipped(self):
        """缺 type/task_id 的行不计入聚合。"""
        assert count_by_event([{"task_id": "a"}, {"type": "x"}]) == {"x": 1}
        assert count_by_task([{"type": "x"}, {"task_id": "a"}]) == {"a": 1}

    def test_empty(self):
        assert count_by_event([]) == {}
        assert count_by_task([]) == {}


# ---------------------------------------------------------------- Markdown 渲染


class TestRenderMd:
    def test_render_tables(self):
        rows = [
            {"seq": 1, "ts": 1_700_000_000_000, "type": "plan",
             "data": {}, "task_id": "task-a"},
            {"seq": 2, "ts": 1_700_003_600_000, "type": "verify",
             "data": {"sub_id": "sub-1"}, "task_id": "task-a"},
        ]
        md = render_md(rows)
        assert "# 跨任务事件查询" in md
        assert "| task_id | type | ts (ISO) | subtask_id | 内容 |" in md
        assert "| task-a | plan |" in md
        assert "sub-1" in md
        assert "## 按事件类型" in md
        assert "| verify | 1 |" in md
        assert "## 按任务" in md
        assert "| task-a | 2 |" in md

    def test_limit_truncates_detail_only(self):
        """limit 只截断明细表，聚合仍基于全量。"""
        rows = [
            {"seq": i, "ts": 1_700_000_000_000 + i * 1000, "type": "verify",
             "data": {}, "task_id": "task-a"}
            for i in range(5)
        ]
        md = render_md(rows, limit=2)
        assert "仅显示前 2 行，共 5 行" in md
        assert "| verify | 5 |" in md  # 聚合全量

    def test_empty_input(self):
        md = render_md([])
        assert "（无匹配事件）" in md

    def test_missing_ts_renders_dash(self):
        rows = [{"seq": 1, "type": "plan", "data": {}, "task_id": "task-a"}]
        md = render_md(rows)
        assert "| task-a | plan | - | - | - |" in md

    # ---------------------------------------------------------- 边界口径

    def test_empty_result_shows_explicit_empty_state_not_bare_header(self):
        """边界①：0 行结果输出明确空态提示行，而非空表头。"""
        md = render_md([])
        assert "（无匹配事件）" in md
        # 不渲染任何表头/分隔行（空表头是下游解析的噪音）
        assert "| task_id |" not in md
        assert "|---|" not in md
        assert "## 明细" not in md

    def test_single_row_no_plural_header_ambiguity(self):
        """边界②：单条结果标题为「明细（1 行）」，无复数表头歧义。"""
        rows = [{"seq": 1, "ts": 1_700_000_000_000, "type": "plan",
                 "data": {}, "task_id": "task-a"}]
        md = render_md(rows)
        assert "## 明细（1 行）" in md
        # 单条结果不应出现「多行/条」类复数措辞
        assert "多行" not in md and "多条" not in md

    def test_long_event_content_truncated_to_200_with_marker(self):
        """边界③：超长 event 内容截断到 200 字符并加省略标记。"""
        long_payload = "x" * 500
        rows = [{"seq": 1, "ts": 1_700_000_000_000, "type": "verify",
                 "data": {"note": long_payload}, "task_id": "task-a"}]
        md = render_md(rows)
        # 内容列单元格：截断标记存在，且完整 500 字符不出现
        assert "…" in md
        assert long_payload not in md
        # 内容列单元格长度受控：找到内容列所在行，竖线分段后末段 ≤ 200+1 字符
        detail_line = next(ln for ln in md.splitlines() if "| task-a | verify |" in ln)
        cells = detail_line.split("|")
        assert len(cells[-2].strip()) <= 201  # 200 字符 + 省略标记
        # 恰好 200 字符不截断（边界值）：json.dumps({"note": "y"*188}) 恰为
        # 10（{"note": "）+ 188 + 2（"}）= 200 字符
        rows_exact = [{"seq": 1, "ts": 1_700_000_000_000, "type": "verify",
                       "data": {"note": "y" * 188}, "task_id": "task-a"}]
        md_exact = render_md(rows_exact)
        assert "…" not in md_exact
        assert "y" * 188 in md_exact

    def test_render_md_empty_aggregate_placeholder(self):
        """聚合数据为零（行缺 type/task_id → 聚合为空）时，聚合表渲染
        「（无记录）」占位行而非空表体，且输出非空、表格结构合法。"""
        rows = [{"seq": 1, "ts": 1_700_000_000_000, "type": "", "data": {}}]
        md = render_md(rows)
        assert md  # 非空
        assert "（无记录）" in md
        # 两个聚合表（按事件类型/按任务）各出现一次占位行，且列数与表头一致（2 列）
        placeholder_lines = [ln for ln in md.splitlines() if "（无记录）" in ln]
        assert len(placeholder_lines) == 2
        for ln in placeholder_lines:
            cells = [c for c in ln.split("|") if c.strip()]
            assert len(cells) == 2

    def test_render_md_truncate_long_event_name(self):
        """事件名超过 60 字符时截断为前 60 字符加省略号「…」（按字符，含中文）。"""
        long_name = "事件" * 40  # 80 字符，超过 60
        rows = [{"seq": 1, "ts": 1_700_000_000_000, "type": long_name,
                 "data": {}, "task_id": "task-a"}]
        md = render_md(rows)
        truncated = long_name[:60] + "…"
        # 明细表行（5 列：task_id/type/ts/subtask_id/内容）：事件名被截断为前 60 字符加「…」，
        # 完整超长名不再出现；注意「按任务」聚合表也以 task_id 起头，需按列数区分（明细 5 列 / 聚合 2 列）
        detail_lines = [ln for ln in md.splitlines()
                        if ln.startswith("| task-a |") and len([c for c in ln.split("|") if c.strip()]) == 5]
        assert len(detail_lines) == 1
        assert truncated in detail_lines[0]
        assert long_name not in detail_lines[0]

    def test_render_md_truncate_long_type_in_aggregate_table(self):
        """聚合表（## 按事件类型）type 列截断口径与明细表 etype 一致（002503）：
        超过 60 字符取前 60 字符加省略号「…」，完整超长名不再出现。"""
        from agent_go.commands import events_query as eq_cmd

        long_name = "事件" * 40  # 80 字符，超过 60
        rows = [{"seq": 1, "ts": 1_700_000_000_000, "type": long_name,
                 "data": {}, "task_id": "task-a"}]
        md = eq_cmd.render_md(rows)
        truncated = long_name[:60] + "…"
        # 聚合表数据行：按「## 按事件类型」段落定位（2 列，与明细 4 列区分）
        agg_lines = []
        in_type_table = False
        for ln in md.splitlines():
            if ln.startswith("## "):
                in_type_table = ln.strip() == "## 按事件类型"
            elif in_type_table and ln.startswith("|") and not ln.startswith("|---") \
                    and not ln.startswith("| type |"):
                agg_lines.append(ln)
        assert len(agg_lines) == 1
        # 截断结果出现（前 60 字符 + 「…」），完整超长名不再出现
        assert truncated in agg_lines[0]
        assert long_name not in agg_lines[0]
        # 与明细表 etype 截断口径一致：同一输入下两处截断结果相同（同一 60 字符口径）
        engine_md = render_md(rows)
        detail_lines = [ln for ln in engine_md.splitlines()
                        if ln.startswith("| task-a |")
                        and len([c for c in ln.split("|") if c.strip()]) == 5]
        assert len(detail_lines) == 1
        assert truncated in detail_lines[0]


# ---------------------------------------------------------------- 性能守卫


class TestPerformanceGuard:
    def test_300_tasks_20_events_within_5s(self, tmp_path):
        """300 任务目录 × 20 行事件，5 秒内扫完（性能守卫）。"""
        base_ts = 1_700_000_000_000
        for i in range(300):
            task_dir = tmp_path / ("task-%03d" % i)
            events = [
                {"seq": j, "ts": base_ts + i * 1000 + j,
                 "type": "verify" if j % 2 == 0 else "commit",
                 "data": {"sub_id": "sub-%d" % (j % 4)}}
                for j in range(20)
            ]
            _write_events(task_dir, events)

        start = time.time()
        rows = list(iter_task_events(tmp_path))
        elapsed = time.time() - start

        assert len(rows) == 300 * 20
        assert elapsed < 5.0, "扫描 300 任务 × 20 行耗时 %.2fs，超过 5s 守卫" % elapsed


# ---------------------------------------------------------------- 多值 task_id 过滤（追加）


class TestQueryEventsMultiTaskId:
    """多值 task_id 过滤补充用例：并集语义、不存在值无副作用、与 event_type AND 叠加。"""

    def _rows(self):
        """最小事件集：t1×2（plan/verify）、t2×2（verify/commit）、t3×1（verify）。"""
        return [
            {"seq": 1, "ts": 1_700_000_000_000, "type": "plan",
             "data": {}, "task_id": "t1"},
            {"seq": 2, "ts": 1_700_000_001_000, "type": "verify",
             "data": {}, "task_id": "t1"},
            {"seq": 3, "ts": 1_700_000_002_000, "type": "verify",
             "data": {}, "task_id": "t2"},
            {"seq": 4, "ts": 1_700_000_003_000, "type": "commit",
             "data": {}, "task_id": "t2"},
            {"seq": 5, "ts": 1_700_000_004_000, "type": "verify",
             "data": {}, "task_id": "t3"},
        ]

    def test_multi_value_result_equals_union_of_single_filters(self):
        """① 两值结果 = 分别过滤 t1、t2 的并集（OR 语义），列表外 t3 被排除。"""
        rows = query_events(self._rows(), task_id=["t1", "t2"])
        single_t1 = query_events(self._rows(), task_id="t1")
        single_t2 = query_events(self._rows(), task_id="t2")
        expected = {r["seq"] for r in single_t1} | {r["seq"] for r in single_t2}
        assert {r["seq"] for r in rows} == expected == {1, 2, 3, 4}
        # 并集恰为两单值之并，且不含 t3（t3 的 verify 行不在列表内）
        assert all(r["task_id"] in ("t1", "t2") for r in rows)

    def test_nonexistent_value_has_no_side_effect(self):
        """② 含不存在值：t1 结果与单值完全一致，且不含其他 task 的事件。"""
        rows = query_events(self._rows(), task_id=["t1", "nonexistent"])
        assert [r["seq"] for r in rows] == [1, 2]
        # 与单值 task_id="t1" 结果完全一致（不存在值不产生副作用）
        assert rows == query_events(self._rows(), task_id="t1")
        # 无 t2/t3 事件泄漏
        assert {r["task_id"] for r in rows} == {"t1"}

    def test_multi_value_with_event_type_is_and_not_or(self):
        """③ 多 task × event_type：AND 叠加——既在 task 列表内又匹配 type。"""
        rows = query_events(self._rows(), task_id=["t1", "t2"], event_type="verify")
        # AND：t1 的 plan（seq=1）与 t2 的 commit（seq=4）虽在 task 列表内但 type 不符，被排除
        assert [r["seq"] for r in rows] == [2, 3]
        # 非 OR：若为 OR 语义会包含 t3 的 verify（seq=5）或 t1 的 plan（seq=1）
        seqs = [r["seq"] for r in rows]
        assert 5 not in seqs and 1 not in seqs
        assert all(r["type"] == "verify" and r["task_id"] in ("t1", "t2") for r in rows)