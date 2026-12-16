"""测试 instance_history.py + spec.py 的 instance_id 元数据解析（FR-A11 / 跨仓契约 I-4，instance_event/v1）。

测试隔离原则：档案 jsonl / meta.json 一律落在 tmp_path，不触碰 ~/.agent_go；
render_history_card 为纯函数直接断言文本；spec 解析用内联 Markdown 文本。
"""

import inspect
import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests._instance_archive_loader import load_provider_module
from agent_go.instance_history import (
    build_history_card,
    cfg,
    derive_instance_short,
    load_instance_events,
    render_history_card,
    resolve_instance_id,
)
from agent_go.spec import _SPEC_TEMPLATE, parse_spec, render_spec_template

# swe-eval instance_event/v1 实测事件行（exp-20261031-gencontract-genarm 批，直接可用）
_SAMPLE_EVENT = {
    "ts": "2026-10-31T06:53:39.721347",
    "batch": "exp-20261031-gencontract-genarm",
    "run_id": "swe-x-1031065058",
    "arm": "arm_gold_tdd",
    "instance_id": "instance_ansible__ansible-0ea40e09d1b3",
    "verdict": "resolved",
    "f2p_pass": 1,
    "f2p_total": 1,
    "p2p_regression_count": 0,
    "salvage_flag": False,
}


def _event(**overrides):
    """基于实测样例派生事件（未覆盖字段保持原值；容忍未知字段增删）。"""
    return {**_SAMPLE_EVENT, **overrides}


def _write_archive(tmp_path, short, lines):
    """在 tmp_path/archive/ 下写 {short}.jsonl，返回档案目录（append-only 文件序）。"""
    d = tmp_path / "archive"
    d.mkdir(exist_ok=True)
    d.joinpath(f"{short}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return d


def _dump(events):
    """事件列表 → jsonl 行列表。"""
    return [json.dumps(e, ensure_ascii=False) for e in events]


def _spec_text(meta_lines=()):
    """构造带顶部元数据行的最小 Task Spec 文本。"""
    lines = ["# Task Spec: 实例历史卡绑定测试", ""]
    lines.extend(meta_lines)
    lines += [
        "",
        "## 1. 目标（做什么）",
        "REQ-001 完成某功能。",
        "## 2. 动机（为什么）",
        "背景说明。",
        "## 3. 范围（动哪里，不动哪里）",
        "- `agent_go/foo.py`",
        "## 5. 验收标准（怎么算做完）",
        "- [ ] AC-001 `pytest tests/test_foo.py`",
    ]
    return "\n".join(lines)


# ═══ cfg 合并 ═══════════════════════════════════════════════════════


class TestCfg:
    """instance_history 配置段合并（惯例同 spec_test.cfg）。"""

    def test_defaults_when_section_missing_or_not_dict(self):
        """段缺失 / None / 非 dict → 纯缺省拷贝。"""
        defaults = {"enabled": False, "archive_dir": "", "max_events": 20}
        for config in (None, {}, {"instance_history": "x"}, {"instance_history": [1, 2]}):
            assert cfg(config) == defaults

    def test_merge_overrides_keep_other_defaults(self):
        """用户段覆盖对应键，其余键保持缺省。"""
        merged = cfg({"instance_history": {"enabled": True, "archive_dir": "/tmp/x"}})
        assert merged == {"enabled": True, "archive_dir": "/tmp/x", "max_events": 20}
        # 不回写源 config / 缺省表
        assert cfg(None) == {"enabled": False, "archive_dir": "", "max_events": 20}


# ═══ instance_short 派生 ════════════════════════════════════════════


class TestDeriveShort:
    """镜像 swe-eval instance_archive.py 的 instance_short 派生规则。"""

    def test_ansible_branch_first_split(self):
        """含 "ansible-" → 按首个分隔切分取后段前 8 字符（多段时取第一段）。"""
        # 实测样例 ID：首个 "ansible-" 命中第二段（"ansible__" 无连字符）
        assert derive_instance_short("instance_ansible__ansible-0ea40e09d1b3") == "0ea40e09"
        # 显式多段：切分点在首个 "ansible-"
        assert derive_instance_short("pre-ansible-aaa111222333-ansible-bbb") == "aaa11122"
        # 后段不足 8 字符 → 全取
        assert derive_instance_short("ansible-0ea4") == "0ea4"

    def test_plain_branch_first_20(self):
        """不含 "ansible-" → 取前 20 字符；不足 20 → 全取。"""
        assert derive_instance_short("astropy_astropy-12345abcdef") == "astropy_astropy-1234"
        assert derive_instance_short("django__django-1") == "django__django-1"

    def test_empty_and_none(self):
        """空串 / None → ""（不抛异常）。"""
        assert derive_instance_short("") == ""
        assert derive_instance_short(None) == ""


# ═══ 档案读取 ══════════════════════════════════════════════════════


class TestLoadEvents:
    """读 {archive_dir}/{instance_short}.jsonl（fail-open 纪律）。"""

    def test_load_preserves_file_order(self, tmp_path, logger):
        """正常多行 → 全量返回且保持文件序（append-only ≈ 时间序）。"""
        events = [
            _event(ts="2026-10-01T00:00:00.000000", batch="b1", arm="a1", verdict="failed"),
            _event(ts="2026-10-02T00:00:00.000000", batch="b2", arm="a2", verdict="resolved"),
            _event(ts="2026-10-03T00:00:00.000000", batch="b3", arm="a3", verdict="resolved"),
        ]
        d = _write_archive(tmp_path, "0ea40e09", _dump(events))
        loaded = load_instance_events(d, "0ea40e09", logger=logger)
        assert [ev["batch"] for ev in loaded] == ["b1", "b2", "b3"]
        assert loaded[0]["verdict"] == "failed"

    def test_skips_bad_and_non_dict_lines(self, tmp_path, logger):
        """坏 JSON 行 / 非 dict 行 / 空行跳过，好行保留。"""
        lines = [
            json.dumps(_event(batch="good1")),
            "not a json line {{{",
            "",  # 空行
            json.dumps([1, 2]),  # 合法 JSON 但非 dict
            '"一个字符串"',  # 合法 JSON 但非 dict
            json.dumps(_event(batch="good2")),
        ]
        d = _write_archive(tmp_path, "0ea40e09", lines)
        loaded = load_instance_events(d, "0ea40e09", logger=logger)
        assert [ev["batch"] for ev in loaded] == ["good1", "good2"]

    def test_missing_dir_or_file_returns_empty(self, tmp_path, logger):
        """目录 / 文件不存在 → []（不抛异常）。"""
        assert load_instance_events(tmp_path / "nope", "0ea40e09", logger=logger) == []
        d = tmp_path / "archive"
        d.mkdir()
        assert load_instance_events(d, "absent00", logger=logger) == []

    def test_illegal_short_returns_empty(self, tmp_path, logger):
        """short 为空或含非法字符（/、空格；含 .. 亦无事件可读）→ []。"""
        d = _write_archive(tmp_path, "0ea40e09", _dump([_event()]))
        assert load_instance_events(d, "", logger=logger) == []
        assert load_instance_events(d, "a/b", logger=logger) == []
        assert load_instance_events(d, "../0ea40e09", logger=logger) == []
        assert load_instance_events(d, "has space", logger=logger) == []
        assert load_instance_events(d, "..", logger=logger) == []


# ═══ 历史卡渲染 ════════════════════════════════════════════════════


class TestRenderCard:
    """render_history_card（纯函数，不 IO）。"""

    def test_title_and_columns(self):
        """标题行与六列表头（时间/批次/臂/判定/f2p 通过/p2p 回归）。"""
        card = render_history_card([_event()], instance_id="instance_ansible__ansible-0ea40e09d1b3")
        lines = card.splitlines()
        assert lines[0] == "## 实例历史卡（同实例跨批评测档案，仅供参考）"
        assert "| 时间 | 批次 | 臂 | 判定 | f2p 通过 | p2p 回归 |" in card
        assert "|---|---|---|---|---|---|" in card
        # 实测样例事件整行渲染（ts 截微秒 / f2p p/t / p2p 计数）
        assert (
            "| 2026-10-31T06:53:39 | exp-20261031-gencontract-genarm "
            "| arm_gold_tdd | resolved | 1/1 | 0 |" in card
        )
        assert "`instance_ansible__ansible-0ea40e09d1b3`" in card
        assert "事件 1 条" in card

    def test_latest_event_first(self):
        """表格事件最新在前（文件序反转）。"""
        old = _event(ts="2026-10-01T00:00:00.000000", batch="b-old")
        new = _event(ts="2026-10-31T23:59:59.000000", batch="b-new")
        card = render_history_card([old, new])
        rows = [ln for ln in card.splitlines() if ln.startswith("| 2026")]
        assert len(rows) == 2
        assert "b-new" in rows[0]
        assert "b-old" in rows[1]

    def test_max_events_truncates_display_but_summary_full(self):
        """max_events 只截断展示行；汇总统计（含最佳 f2p）基于全部事件。"""
        events = [
            _event(ts="2026-10-01T00:00:00", batch="b-old", arm="a-old",
                   verdict="resolved", f2p_pass=3, f2p_total=4),
            _event(ts="2026-10-02T00:00:00", batch="b2", arm="a2", verdict="failed",
                   f2p_pass=None, f2p_total=None),
            _event(ts="2026-10-03T00:00:00", batch="b3", arm="a3", verdict="resolved",
                   f2p_pass=1, f2p_total=2),
            _event(ts="2026-10-04T00:00:00", batch="b-new", arm="a-new", verdict="failed",
                   f2p_pass=0, f2p_total=1),
        ]
        card = render_history_card(events, max_events=2)
        assert "事件 4 条" in card
        assert "仅展示最新 2 条" in card
        # 汇总基于全部 4 条（而非展示的 2 条）
        assert "failed=2 / resolved=2" in card
        # 最佳 f2p（3/4，最老事件）虽不在展示行，仍进汇总子句
        assert "历史最佳 f2p 通过 3/4（b-old，a-old）" in card
        assert "| b-old |" not in card  # 老事件确未展示

    def test_none_fields_dash_and_unknown_verdict(self):
        """None / 空字段渲染 -；verdict 缺失在汇总计为 unknown。"""
        ev = _event(ts=None, batch="", arm=None, verdict=None,
                    f2p_pass=None, f2p_total=None, p2p_regression_count=None)
        card = render_history_card([ev])
        assert "| - | - | - | - | - | - |" in card
        assert "unknown=1" in card
        assert "resolved=" not in card

    def test_ts_truncated_to_19_chars(self):
        """ts 截前 19 字符（去微秒）。"""
        card = render_history_card([_event(ts="2026-10-31T06:53:39.721347")])
        assert "| 2026-10-31T06:53:39 |" in card
        assert ".721347" not in card

    def test_salvage_flag_suffix(self):
        """salvage_flag 真值 → 判定后缀（salvage）。"""
        card = render_history_card([
            _event(verdict="failed", salvage_flag=True),
            _event(verdict="resolved", salvage_flag=False),
        ])
        assert "failed（salvage）" in card
        assert "resolved（salvage）" not in card

    def test_f2p_single_side_none(self):
        """f2p 两字段全 None → -；单边 None 用 - 补位成 p/t。"""
        card = render_history_card([
            _event(batch="b-left", f2p_pass=None, f2p_total=3),
            _event(batch="b-right", f2p_pass=2, f2p_total=None),
            _event(batch="b-none", f2p_pass=None, f2p_total=None),
        ])
        assert "| -/3 |" in card
        assert "| 2/- |" in card
        # 全 None → 单独的 - 单元格
        assert "| arm_gold_tdd | resolved | - | 0 |" in card

    def test_best_f2p_pass_count_then_ratio(self):
        """最佳 f2p：pass 数优先，同 pass 比通过率。"""
        by_pass = render_history_card([
            _event(batch="bA", arm="aA", f2p_pass=2, f2p_total=4),  # pass 多、率低
            _event(batch="bB", arm="aB", f2p_pass=1, f2p_total=1),  # 率高、pass 少
        ])
        assert "历史最佳 f2p 通过 2/4（bA，aA）" in by_pass

        by_ratio = render_history_card([
            _event(batch="bC", arm="aC", f2p_pass=1, f2p_total=1),
            _event(batch="bD", arm="aD", f2p_pass=1, f2p_total=2),
        ])
        assert "历史最佳 f2p 通过 1/1（bC，aC）" in by_ratio

    def test_best_f2p_clause_absent_without_valid_readings(self):
        """无任何合格读数事件（字段缺失 / total<=0）→ 最佳子句不出现。"""
        card = render_history_card([
            _event(f2p_pass=1, f2p_total=0),   # total=0 → 不计
            _event(f2p_pass=None, f2p_total=None),
            _event(f2p_pass=None, f2p_total=2),
        ])
        assert "历史最佳" not in card
        assert "resolved=3" in card  # 判定汇总不受 f2p 读数缺失影响


# ═══ 实例 ID 解析 ══════════════════════════════════════════════════


class TestResolveInstanceId:
    """runtime config `_instance_id` 优先，task_dir/meta.json 兜底（resume 生效）。"""

    def test_runtime_config_takes_priority(self, tmp_path):
        """runtime _instance_id 存在时优先于 meta.json。"""
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        (task_dir / "meta.json").write_text(
            json.dumps({"instance_id": "meta-id"}), encoding="utf-8")
        assert resolve_instance_id({"_instance_id": "runtime-id"}, task_dir) == "runtime-id"

    def test_meta_json_fallback(self, tmp_path):
        """runtime 缺失 → 读 task_dir/meta.json 的 instance_id。"""
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        (task_dir / "meta.json").write_text(
            json.dumps({"instance_id": "instance_ansible__ansible-0ea40e09d1b3"}),
            encoding="utf-8")
        assert resolve_instance_id({}, task_dir) == "instance_ansible__ansible-0ea40e09d1b3"
        # 无 task_dir / 空 config → ""
        assert resolve_instance_id({}, None) == ""
        assert resolve_instance_id(None, task_dir) == "instance_ansible__ansible-0ea40e09d1b3"

    def test_bad_meta_returns_empty(self, tmp_path):
        """meta 缺失 / 坏 JSON / 非 dict → ""（不抛异常）。"""
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        # 文件缺失（目录在）
        assert resolve_instance_id({}, task_dir) == ""
        # 坏 JSON
        (task_dir / "meta.json").write_text("{broken json", encoding="utf-8")
        assert resolve_instance_id({}, task_dir) == ""
        # 合法 JSON 但非 dict（list / str）
        (task_dir / "meta.json").write_text("[1, 2]", encoding="utf-8")
        assert resolve_instance_id({}, task_dir) == ""
        (task_dir / "meta.json").write_text('"abc"', encoding="utf-8")
        assert resolve_instance_id({}, task_dir) == ""


# ═══ 编排入口 ══════════════════════════════════════════════════════


class TestBuildHistoryCard:
    """build_history_card：缺位 / 异常 → None（fail-open，绝不阻断任务）。"""

    IID = "instance_ansible__ansible-0ea40e09d1b3"
    SHORT = "0ea40e09"

    def _archive_with_events(self, tmp_path, events=None):
        """建档案目录并写入样例事件，返回 (config, archive_dir)。"""
        events = events if events is not None else [_event()]
        d = _write_archive(tmp_path, self.SHORT, _dump(events))
        return {"instance_history": {"enabled": True, "archive_dir": str(d)}}, d

    def test_disabled_returns_none(self, tmp_path, logger):
        """enabled=False → None（档案即便有事件）。"""
        config, _ = self._archive_with_events(tmp_path)
        config["instance_history"]["enabled"] = False
        assert build_history_card(config, logger, instance_id=self.IID) is None

    def test_no_archive_dir_returns_none(self, tmp_path, logger):
        """archive_dir 空 / 缺失 → None。"""
        assert build_history_card(
            {"instance_history": {"enabled": True, "archive_dir": ""}}, logger,
            instance_id=self.IID) is None
        assert build_history_card({"instance_history": {"enabled": True}}, logger,
                                  instance_id=self.IID) is None

    def test_no_instance_id_returns_none(self, tmp_path, logger):
        """实例 ID 全缺（显式 / runtime / meta）→ None。"""
        config, _ = self._archive_with_events(tmp_path)
        assert build_history_card(config, logger) is None
        # task_dir 存在但无 meta.json → 仍 None
        assert build_history_card(config, logger, task_dir=tmp_path) is None

    def test_empty_archive_returns_none(self, tmp_path, logger):
        """档案目录在但无该实例事件 → None。"""
        d = tmp_path / "archive"
        d.mkdir()
        config = {"instance_history": {"enabled": True, "archive_dir": str(d)}}
        assert build_history_card(config, logger, instance_id=self.IID) is None

    def test_normal_card_explicit_id_beats_runtime(self, tmp_path, logger):
        """正常出卡：显式 instance_id 参数优先于 runtime _instance_id。"""
        config, _ = self._archive_with_events(tmp_path, [
            _event(verdict="resolved"),
            _event(ts="2026-10-30T00:00:00", batch="b2", arm="a2", verdict="failed"),
        ])
        config["_instance_id"] = "instance_runtime_only"
        card = build_history_card(config, logger, instance_id=self.IID)
        assert card is not None
        assert card.splitlines()[0] == "## 实例历史卡（同实例跨批评测档案，仅供参考）"
        assert f"`{self.IID}`" in card
        assert "runtime_only" not in card  # runtime ID 未被采用
        assert "failed=1 / resolved=1" in card
        assert "历史最佳 f2p 通过 1/1（exp-20261031-gencontract-genarm，arm_gold_tdd）" in card

    def test_meta_json_fallback_card(self, tmp_path, logger):
        """无显式 / runtime ID 时用 meta.json 兜底出卡（resume 场景）。"""
        config, _ = self._archive_with_events(tmp_path)
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        (task_dir / "meta.json").write_text(
            json.dumps({"instance_id": self.IID}), encoding="utf-8")
        card = build_history_card(config, logger, task_dir=task_dir)
        assert card is not None
        assert f"`{self.IID}`" in card
        assert "resolved=1" in card

    def test_invalid_max_events_falls_back_to_20(self, tmp_path, logger):
        """max_events 非法值（不可 int()）→ 回退 20：3 条事件全展示、无截断注记。"""
        config, _ = self._archive_with_events(tmp_path, [
            _event(ts="2026-10-01T00:00:00", batch="b1", verdict="resolved"),
            _event(ts="2026-10-02T00:00:00", batch="b2", verdict="resolved"),
            _event(ts="2026-10-03T00:00:00", batch="b3", verdict="resolved"),
        ])
        config["instance_history"]["max_events"] = "not-a-number"
        card = build_history_card(config, logger, instance_id=self.IID)
        assert card is not None
        assert "事件 3 条" in card
        assert "仅展示" not in card
        assert "resolved=3" in card

    def test_zero_max_events_clamps_to_one(self, tmp_path, logger):
        """max_events=0 → 钳到 1：仅展示最新 1 条，汇总仍计全部。"""
        config, _ = self._archive_with_events(tmp_path, [
            _event(ts="2026-10-01T00:00:00", batch="b1", verdict="resolved"),
            _event(ts="2026-10-02T00:00:00", batch="b2", verdict="resolved"),
            _event(ts="2026-10-03T00:00:00", batch="b3", verdict="resolved"),
        ])
        config["instance_history"]["max_events"] = 0
        card = build_history_card(config, logger, instance_id=self.IID)
        assert card is not None
        assert "仅展示最新 1 条" in card
        assert "resolved=3" in card

    def test_fail_open_on_internal_error(self, logger):
        """任何内部异常 → None（不向外抛）。"""

        class _BoomConfig(dict):
            def get(self, *args, **kwargs):
                raise RuntimeError("boom")

        # 带键实例化保证真值（空 dict 会在 cfg 的 `config or {}` 处短路）
        assert build_history_card(_BoomConfig({"x": 1}), logger) is None


# ═══ spec.py instance_id 元数据解析 ═════════════════════════════════


class TestSpecInstanceId:
    """parse_spec 的 `instance_id:` 元数据行解析（FR-A11）。"""

    def test_normal_value_parsed(self):
        """正常行 → 去空白后的完整值。"""
        spec = parse_spec(_spec_text(["instance_id: instance_ansible__ansible-0ea40e09d1b3"]))
        assert spec.instance_id == "instance_ansible__ansible-0ea40e09d1b3"

    def test_inline_comment_stripped(self):
        """剥 `\\s+#` 起的行内注释，值保留。"""
        spec = parse_spec(_spec_text(
            ["instance_id: instance_ansible__ansible-0ea40e09d1b3  # 绑定 swe-eval 实例"]))
        assert spec.instance_id == "instance_ansible__ansible-0ea40e09d1b3"
        spec2 = parse_spec(_spec_text(["instance_id: instance-x # 单空格注释"]))
        assert spec2.instance_id == "instance-x"

    def test_placeholder_lines_stay_empty(self):
        """占位行（值为空 / 仅注释 / # 开头）→ 保持空（不启用历史卡）。"""
        template_style = parse_spec(_spec_text([
            "instance_id:  # 可选。绑定 swe-eval 评测实例 ID（跨仓契约 I-4）。",
        ]))
        assert template_style.instance_id == ""
        bare = parse_spec(_spec_text(["instance_id:"]))
        assert bare.instance_id == ""

    def test_missing_line_stays_empty(self):
        """无 instance_id 行 → ""。"""
        spec = parse_spec(_spec_text())
        assert spec.instance_id == ""

    def test_rendered_template_parses_to_empty(self):
        """渲染模板不应导致解析出非空值；模板占位行为注释形态。"""
        rendered = render_spec_template()
        assert parse_spec(rendered).instance_id == ""
        # 模板原文中的占位行是注释形态（值位置以 # 开头）
        assert re.search(r"^instance_id:\s*#", _SPEC_TEMPLATE, re.MULTILINE)
        assert re.search(r"^instance_id:\s*#", rendered, re.MULTILINE)


# ---- 双侧镜像守卫（ADR-022 / I-4）：agent_go.derive_instance_short ↔ swe-eval 源码 ----

_CORPUS = [
    "instance_ansible__ansible-0ea40e09d1b3e4f5",
    "instance_ansible__ansible-42355d181a11b51ebfc56f6f4b3d9c74e01cb13b-v1055803c",
    "plain_id_1234567890abcdefghij",
    "x",
    "",
]


class TestInstanceShortMirror:
    """对照 swe-eval instance_archive.py 的 instance_short 派生规则做镜像断言。

    对齐 I-7 先例（tests/test_supply_consumer.py）：提供侧规则经共享 loader
    活链加载（tests/_instance_archive_loader.py），不再静态拷贝派生表达式；
    提供侧文件缺席时 skip 而非 fail（skip-if-missing）。
    """

    @pytest.fixture(scope="class")
    def external_short(self):
        mod = load_provider_module()
        if mod is None:
            pytest.skip("swe-eval instance_archive.py 不可用（缺席环境跳过）")
        # 提供侧派生为 main() 内联表达式：从活链加载的模块源码提取，
        # 绑定 iid 求值——规则变更时本守卫自动跟随，而非依赖人工拷贝。
        src = inspect.getsource(mod.main)
        m = re.search(r"short\s*=\s*(.+)", src)
        if m is None:
            pytest.skip("提供侧未找到 short 派生表达式（结构漂移，需人工核对）")
        expr = m.group(1).strip()

        def external_short(iid):
            return eval(expr, {}, {"iid": iid})  # noqa: S307 — 受控提取的提供侧表达式

        return external_short

    def test_corpus_mirror_matches_internal(self, external_short):
        """逐语料断言内部实现与外部源码语义一致。"""
        for name in _CORPUS:
            assert derive_instance_short(name) == external_short(name), name

    def test_known_rule_anchored_values(self):
        """锚定已知规则：含 'ansible-' → 首切后段前 8 字符；否则前 20 字符。"""
        assert derive_instance_short("instance_ansible__ansible-0ea40e09d1b3e4f5") == "0ea40e09"
        assert derive_instance_short(
            "instance_ansible__ansible-42355d181a11b51ebfc56f6f4b3d9c74e01cb13b-v1055803c"
        ) == "42355d18"
        assert derive_instance_short("plain_id_1234567890abcdefghij") == "plain_id_1234567890a"
        assert derive_instance_short("x") == "x"
        assert derive_instance_short("") == ""


# ---- skip-if-missing 行为对照：提供侧缺席时守卫应 skip 而非 fail ----


class TestInstanceShortGuardSkipsWhenProviderMissing:
    """对照用例：monkeypatch 覆盖提供侧路径使其不存在。

    断言 loader 返回 None，且守卫逻辑触发 pytest.skip（skip 而非 fail）。
    """

    def test_instance_short_guard_skips_when_provider_missing(self, monkeypatch, tmp_path):
        """提供侧路径指向不存在文件 → load 返回 None → 守卫 skip。"""
        missing = tmp_path / "no_such_instance_archive.py"
        assert not missing.exists()
        # 环境变量覆盖 loader 的提供侧路径（loader 内 provider_path() 优先读该变量）
        monkeypatch.setenv("AGENT_GO_INSTANCE_ARCHIVE", str(missing))

        mod = load_provider_module()
        assert mod is None, "提供侧路径不存在时 loader 必须返回 None"

        # 守卫逻辑镜像 TestInstanceShortMirror.external_short fixture：
        # 加载为 None 时必须 pytest.skip，而不是继续断言导致 fail
        def guard():
            m = load_provider_module()
            if m is None:
                pytest.skip("swe-eval instance_archive.py 不可用（缺席环境跳过）")

        with pytest.raises(pytest.skip.Exception):
            guard()


# ---- 提供侧规则漂移 → 守卫红（红对照）：漂移派生必须被守卫捕获 ----


def _drifted_provider_main():
    """漂移 stub：模拟提供侧派生规则变更（错误地取前 4 字符）。"""
    short = iid[:4]
    return short


class _DriftedProviderModule:
    """最小提供侧替身：仅暴露 main，供守卫提取 short 派生表达式。"""

    main = staticmethod(_drifted_provider_main)


class TestInstanceShortGuardRedOnProviderDrift:
    """红对照用例：monkeypatch loader 返回漂移提供侧，守卫必须 fail（红）。

    与 skip-if-missing 用例互为对照：缺席 → skip；漂移 → 断言错误（守卫红），
    确保提供侧规则变更不会被静默放过。
    """

    def test_instance_short_guard_red_on_provider_drift(self, monkeypatch):
        """提供侧派生漂移 → 守卫逐语料断言失败（AssertionError）。"""
        # monkeypatch 模块级 loader：返回漂移 stub（用例结束自动还原）
        monkeypatch.setattr(
            sys.modules[__name__], "load_provider_module", lambda *a, **k: _DriftedProviderModule
        )

        # 守卫逻辑镜像 TestInstanceShortMirror.external_short fixture
        def guard():
            mod = load_provider_module()
            if mod is None:
                pytest.skip("swe-eval instance_archive.py 不可用（缺席环境跳过）")
            src = inspect.getsource(mod.main)
            m = re.search(r"short\s*=\s*(.+)", src)
            if m is None:
                pytest.skip("提供侧未找到 short 派生表达式（结构漂移，需人工核对）")
            expr = m.group(1).strip()

            def external_short(iid):
                return eval(expr, {}, {"iid": iid})  # noqa: S307 — 受控提取的提供侧表达式

            for name in _CORPUS:
                assert derive_instance_short(name) == external_short(name), name

        with pytest.raises(AssertionError):
            guard()
