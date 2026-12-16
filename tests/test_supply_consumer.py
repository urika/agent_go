"""I-7 asset-supply/v1 消费层测试（supply_consumer.py）。

覆盖：三件套读取（wiki-cards.jsonl / typology.json / registry.yaml）、三过滤
（approved ∧ 非 stale ∧ facet）、渲染边界（只出指针不出正文）、fail-open 三态、
config.example.json 漂移防线、以及真仓投影冒烟（路径缺席时 skip）。
"""

import ast
import json
import os
from pathlib import Path

import pytest

from agent_go import supply_consumer as sc
from agent_go.config import DEFAULT_CONFIG

_REAL_WIKI_EXPORT = Path(os.environ.get(
    "SWE_EVAL_WIKI_EXPORT",
    "/Users/jinsongwang/APP/swe-eval/results/quality/wiki-export/wiki-cards.jsonl",
))


def _card(page="a.md", *, review="approved", stale=False, facets=None, source="raw/a.pdf#page=1"):
    return {
        "page": page,
        "title": ["knowledge_card", page],
        "source": source,
        "facets": ["安全", "owasp-agentic-2026"] if facets is None else facets,
        "human_review": review,
        "stale": stale,
        "body_chars": 1234,
    }


def _write_jsonl(path, rows):
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _write_typology(path, instances):
    path.write_text(json.dumps({
        "schema_version": "typology/v1",
        "instances": instances,
        "arm_stats": {},
        "type_distribution": {},
    }, ensure_ascii=False), encoding="utf-8")
    return path


def _write_patterns(path):
    path.write_text(
        "schema_version: pattern-registry/v1\n"
        "patterns:\n"
        "  - id: PT-b\n"
        "    statement: beta 模式\n"
        "    status: validated\n"
        "  - id: PT-a\n"
        "    statement: alpha 模式\n"
        "    status: validated\n"
        "  - id: PT-c\n"
        "    statement: 候选模式\n"
        "    status: candidate\n",
        encoding="utf-8",
    )
    return path


class TestCfg:
    def test_defaults(self):
        c = sc.cfg(None)
        assert c["enabled"] is False
        assert c["wiki_export"] == ""
        assert c["max_cards"] == 10
        assert c["max_patterns"] == 5

    def test_merge_overrides(self):
        c = sc.cfg({"asset_supply": {"enabled": True, "max_cards": 3}})
        assert c["enabled"] is True
        assert c["max_cards"] == 3
        assert c["max_patterns"] == 5


class TestLoadWikiCards:
    def test_missing_or_empty_path(self, tmp_path):
        assert sc.load_wiki_cards("") == []
        assert sc.load_wiki_cards(tmp_path / "nope.jsonl") == []

    def test_skips_bad_lines_and_non_dict(self, tmp_path):
        p = tmp_path / "cards.jsonl"
        p.write_text(
            json.dumps(_card("a.md"), ensure_ascii=False) + "\n"
            "not-json\n"
            '["list-not-dict"]\n'
            "\n"
            + json.dumps(_card("b.md"), ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        cards = sc.load_wiki_cards(p)
        assert [c["page"] for c in cards] == ["a.md", "b.md"]

    def test_unknown_fields_tolerated(self, tmp_path):
        row = _card("a.md")
        row["future_field"] = {"x": 1}
        p = _write_jsonl(tmp_path / "cards.jsonl", [row])
        assert sc.load_wiki_cards(p)[0]["future_field"] == {"x": 1}


class TestSelectCards:
    def test_approved_only(self):
        cards = [_card("ok.md"), _card("pending.md", review="pending")]
        assert [c["page"] for c in sc.select_cards(cards)] == ["ok.md"]

    def test_stale_excluded(self):
        cards = [_card("ok.md"), _card("old.md", stale=True)]
        assert [c["page"] for c in sc.select_cards(cards)] == ["ok.md"]

    def test_missing_stale_treated_fresh(self):
        row = _card("ok.md")
        row.pop("stale")
        assert len(sc.select_cards([row])) == 1

    def test_facet_intersection(self):
        cards = [
            _card("sec.md", facets=["安全", "owasp"]),
            _card("perf.md", facets=["性能"]),
        ]
        assert [c["page"] for c in sc.select_cards(cards, facets=["安全"])] == ["sec.md"]

    def test_facet_requires_any_hit(self):
        cards = [_card("sec.md", facets=["安全"]), _card("perf.md", facets=["性能"])]
        assert sc.select_cards(cards, facets=["数据库"]) == []

    def test_no_facets_means_no_facet_filter(self):
        cards = [_card("sec.md", facets=["安全"]), _card("perf.md", facets=["性能"])]
        assert len(sc.select_cards(cards, facets=[])) == 2

    def test_string_facets_with_chinese_separators(self):
        cards = [_card("sec.md", facets=["安全"])]
        assert len(sc.select_cards(cards, facets="性能，安全")) == 1

    def test_max_cards_cap_and_stable_order(self):
        cards = [_card(f"{i:02d}.md") for i in range(5)]
        selected = sc.select_cards(cards, max_cards=2)
        assert [c["page"] for c in selected] == ["00.md", "01.md"]

    def test_bad_max_cards_falls_back(self):
        cards = [_card("a.md")]
        assert len(sc.select_cards(cards, max_cards="oops")) == 1


class TestTypology:
    def test_load_rejects_wrong_shape(self, tmp_path):
        assert sc.load_typology("") == {}
        p = tmp_path / "t.json"
        p.write_text("[]", encoding="utf-8")
        assert sc.load_typology(p) == {}

    def test_find_full_short_and_prefix(self, tmp_path):
        p = _write_typology(tmp_path / "t.json", {
            "0ea40e09": {"type": "B", "confidence": 77, "episodes": []},
            "abcdef12": {"type": "A", "confidence": 40, "episodes": []},
        })
        typology = sc.load_typology(p)
        assert sc.find_instance_info(typology, "0ea40e09")["type"] == "B"
        # ansible 全 ID → I-4 镜像派生 short
        full = "instance_ansible__ansible-0ea40e09d1b3e4f5"
        assert sc.find_instance_info(typology, full)["type"] == "B"
        # 唯一前缀匹配
        assert sc.find_instance_info(typology, "abcdef123456")["type"] == "A"
        assert sc.find_instance_info(typology, "") is None
        assert sc.find_instance_info(typology, "ffffffff") is None


class TestPatterns:
    def test_missing_path(self, tmp_path):
        assert sc.load_patterns("") == []
        assert sc.load_patterns(tmp_path / "nope.yaml") == []

    @pytest.mark.skipif(sc.yaml is None, reason="PyYAML 未安装（runtime 可选）")
    def test_filters_validated_and_sorts(self, tmp_path):
        p = _write_patterns(tmp_path / "registry.yaml")
        patterns = sc.load_patterns(p)
        assert [x["id"] for x in patterns] == ["PT-a", "PT-b"]

    def test_bad_yaml_fail_open(self, tmp_path):
        p = tmp_path / "registry.yaml"
        p.write_text("patterns: [unclosed\n", encoding="utf-8")
        assert sc.load_patterns(p) == []


class TestRender:
    def test_all_sections(self):
        section = sc.render_supply_section(
            [_card("sec.md")],
            [{"id": "PT-a", "statement": "alpha"}],
            {"type": "B", "confidence": 77, "episodes": [
                {"verdict": "resolved"}, {"verdict": "failed"},
            ]},
            instance_id="instance_ansible__ansible-0ea40e09d1b3",
        )
        assert "## 供给参考" in section
        assert "任务分型" in section
        assert "`B`（信息响应" in section
        assert "resolved 1 / failed 1" in section
        assert "PT-a: alpha" in section
        assert "`sec.md`" in section
        assert "安全 / owasp-agentic-2026" in section

    def test_no_body_or_body_chars(self):
        section = sc.render_supply_section([_card("sec.md")], [], None)
        assert "body_chars" not in section
        assert "1234" not in section

    def test_empty_inputs_render_empty(self):
        assert sc.render_supply_section([], [], None) == ""

    def test_unknown_type_falls_back_to_u(self):
        section = sc.render_supply_section([], [], {"type": "Z"})
        assert "`Z`" in section
        assert "证据不足" in section


class TestTruncationNotice:
    def test_patterns_truncated_notice(self):
        patterns = [
            {"id": f"PT-{i:02d}", "statement": f"模式 {i}"} for i in range(8)
        ]
        section = sc.render_supply_section(
            [], patterns, None, max_patterns=3, total_patterns=len(patterns),
        )
        assert "另有 5 条 validated 模式未展示（max_patterns 上限）" in section

    def test_cards_truncated_notice(self):
        cards = [_card(f"{i:02d}.md") for i in range(6)]
        section = sc.render_supply_section(
            cards, [], None, max_patterns=5, total_cards=len(cards),
        )
        assert "另有 6 张知识卡未展示（max_cards 上限）" not in section  # 未传 max_cards 切片参数时 cards 全量渲染
        # 模拟 select_cards 封顶后的传入形态：2 张渲染，total=6
        section = sc.render_supply_section(cards[:2], [], None, total_cards=6)
        assert "另有 4 张知识卡未展示（max_cards 上限）" in section

    def test_no_notice_when_not_truncated(self):
        patterns = [{"id": "PT-a", "statement": "alpha"}]
        cards = [_card("a.md")]
        section = sc.render_supply_section(
            cards, patterns, None, max_patterns=1, total_patterns=1, total_cards=1,
        )
        assert "未展示" not in section
        # total 小于渲染条数也不追加
        section = sc.render_supply_section(
            cards, patterns, None, total_patterns=0, total_cards=0,
        )
        assert "未展示" not in section

    def test_backward_compatible_without_totals(self):
        patterns = [
            {"id": f"PT-{i:02d}", "statement": f"模式 {i}"} for i in range(8)
        ]
        cards = [_card(f"{i:02d}.md") for i in range(4)]
        legacy = sc.render_supply_section(cards, patterns, None, max_patterns=3)
        explicit = sc.render_supply_section(
            cards, patterns, None, max_patterns=3,
            total_patterns=None, total_cards=None,
        )
        assert legacy == explicit
        assert "未展示" not in legacy


class TestBuildSupplySection:
    def test_disabled_returns_none(self, tmp_path):
        p = _write_jsonl(tmp_path / "cards.jsonl", [_card()])
        assert sc.build_supply_section(
            {"asset_supply": {"enabled": False, "wiki_export": str(p)}}) is None

    def test_enabled_without_paths_returns_none(self):
        assert sc.build_supply_section({"asset_supply": {"enabled": True}}) is None

    def test_enabled_with_cards(self, tmp_path):
        p = _write_jsonl(tmp_path / "cards.jsonl", [_card("sec.md")])
        section = sc.build_supply_section({
            "asset_supply": {"enabled": True, "wiki_export": str(p)},
        })
        assert section and "`sec.md`" in section

    def test_pending_cards_do_not_render(self, tmp_path):
        p = _write_jsonl(tmp_path / "cards.jsonl", [_card(review="pending")])
        assert sc.build_supply_section({
            "asset_supply": {"enabled": True, "wiki_export": str(p)},
        }) is None

    def test_facets_from_runtime_config(self, tmp_path):
        cards = [
            _card("sec.md", facets=["安全"]),
            _card("perf.md", facets=["性能"]),
        ]
        p = _write_jsonl(tmp_path / "cards.jsonl", cards)
        section = sc.build_supply_section({
            "asset_supply": {"enabled": True, "wiki_export": str(p)},
            "_supply_facets": ["安全"],
        })
        assert "`sec.md`" in section
        assert "perf.md" not in section

    def test_facets_from_meta_json_resume(self, tmp_path):
        p = _write_jsonl(tmp_path / "cards.jsonl", [
            _card("sec.md", facets=["安全"]),
            _card("perf.md", facets=["性能"]),
        ])
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        (task_dir / "meta.json").write_text(
            json.dumps({"supply_facets": "性能"}), encoding="utf-8")
        section = sc.build_supply_section(
            {"asset_supply": {"enabled": True, "wiki_export": str(p)}},
            task_dir=task_dir,
        )
        assert "`perf.md`" in section
        assert "sec.md" not in section

    def test_typology_only_section(self, tmp_path):
        p = _write_typology(tmp_path / "t.json", {
            "0ea40e09": {"type": "A", "confidence": 49, "episodes": []},
        })
        section = sc.build_supply_section({
            "asset_supply": {"enabled": True, "typology": str(p)},
            "_instance_id": "0ea40e09",
        })
        assert section and "任务分型" in section

    def test_bad_paths_fail_open(self, tmp_path):
        section = sc.build_supply_section({
            "asset_supply": {
                "enabled": True,
                "wiki_export": str(tmp_path / "missing.jsonl"),
                "typology": str(tmp_path / "missing.json"),
                "patterns": str(tmp_path / "missing.yaml"),
            },
        })
        assert section is None

    def test_any_exception_fail_open(self, monkeypatch):
        def boom(*_a, **_k):
            raise RuntimeError("boom")
        monkeypatch.setattr(sc, "load_wiki_cards", boom)
        assert sc.build_supply_section({
            "asset_supply": {"enabled": True, "wiki_export": "/whatever"},
        }) is None


class TestConfigDrift:
    def test_example_json_syncs_with_defaults(self):
        example = json.loads(
            (Path(__file__).resolve().parent.parent / "config.example.json")
            .read_text(encoding="utf-8"))
        assert "asset_supply" in example
        section = example["asset_supply"]
        assert isinstance(section, dict)
        defaults = DEFAULT_CONFIG["asset_supply"]
        for key, value in defaults.items():
            assert key in section, f"config.example.json asset_supply 缺 {key}"
            assert section[key] == value, f"asset_supply.{key} 漂移"


class TestRealProjectionSmoke:
    """真仓投影冒烟：schema 事实源＝swe-eval wiki-export 实样（缺席 skip）。"""

    @pytest.mark.skipif(not _REAL_WIKI_EXPORT.is_file(),
                        reason="swe-eval wiki-export 投影不在本机")
    def test_schema_and_approval_gate(self):
        cards = sc.load_wiki_cards(_REAL_WIKI_EXPORT)
        assert cards, "投影件存在但无有效行"
        required = {"page", "title", "source", "facets", "human_review", "stale", "body_chars"}
        for card in cards:
            assert required <= set(card), f"投影行字段面漂移: {sorted(card)}"
            assert isinstance(card["facets"], list)
        # 机械门：消费侧只放行 approved；当前 pending 卡一律不渲染
        selected = sc.select_cards(cards)
        assert all(c["human_review"] == "approved" for c in selected)
        assert all(c["stale"] is not True for c in selected)


SUPPLY_ROUTER_PATH = os.environ.get(
    "SWE_EVAL_SUPPLY_ROUTER",
    "/Users/jinsongwang/APP/swe-eval/scripts/supply_router.py",
)


def _load_authority_type_notes():
    """从 supply_router.py 源码文本解析 TYPE_NOTES 字面量（不 import/exec）。"""
    text = Path(SUPPLY_ROUTER_PATH).read_text(encoding="utf-8")
    start = text.find("TYPE_NOTES = {")
    assert start != -1, f"{SUPPLY_ROUTER_PATH} 中未找到 TYPE_NOTES 赋值"
    open_idx = text.index("{", start)
    depth = 0
    in_str = None
    end = -1
    for i in range(open_idx, len(text)):
        ch = text[i]
        if in_str:
            if ch == "\\":
                continue
            if ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"'):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    assert end != -1, "TYPE_NOTES 字典大括号未配对闭合"
    fragment = text[open_idx:end + 1]
    try:
        notes = ast.literal_eval(fragment)
    except (ValueError, SyntaxError) as exc:
        raise AssertionError(
            f"TYPE_NOTES 片段无法 literal_eval 解析: {exc}\n片段: {fragment!r}"
        ) from exc
    assert isinstance(notes, dict), f"TYPE_NOTES 解析结果非 dict: {type(notes)}"
    return notes


@pytest.mark.skipif(not os.path.exists(SUPPLY_ROUTER_PATH),
                    reason="swe-eval 仓不在本机")
class TestTypeNotesMirror:
    """契约 I-7：supply_consumer._TYPE_NOTES 镜像 swe-eval supply_router.TYPE_NOTES。"""

    def test_type_notes_keys_match(self):
        authority = _load_authority_type_notes()
        assert set(sc._TYPE_NOTES) == set(authority), (
            f"键集合不一致: supply_consumer={sorted(sc._TYPE_NOTES)} "
            f"authority={sorted(authority)}"
        )

    def test_type_notes_texts_match(self):
        authority = _load_authority_type_notes()
        for key in authority:
            assert sc._TYPE_NOTES.get(key) == authority[key], (
                f"键 {key!r} 提示文本不一致:\n"
                f"  supply_consumer: {sc._TYPE_NOTES.get(key)!r}\n"
                f"  authority:       {authority[key]!r}"
            )

    def test_type_labels_cover_same_keys(self):
        authority = _load_authority_type_notes()
        assert set(sc._TYPE_LABELS) == set(authority), (
            f"labels 键面与 notes 不一致: labels={sorted(sc._TYPE_LABELS)} "
            f"authority={sorted(authority)}"
        )
