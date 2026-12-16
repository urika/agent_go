# -*- coding: utf-8 -*-
"""依赖图视图集成测试（sub-sub-4）。

覆盖渲染函数关键结构：分层正确、节点含状态、依赖边表达、样式类完整，
以及 raw -> normalize -> render 的端到端用例。测试相互独立、可重复。
"""

import pytest

from agent_go.web_frontend_deps_model import normalize_deps_graph
from agent_go.web_frontend_deps_render import render_deps_graph
from agent_go.web_frontend_deps_style import DEPS_GRAPH_CSS


# ---------------------------------------------------------------------------
# fixtures：多 level、跨层依赖
# ---------------------------------------------------------------------------

@pytest.fixture
def layers():
    """3 层结构，含跨层依赖（level0 -> level2 直接依赖）。"""
    return [
        {"level": 0, "nodes": [
            {"id": "card-a", "status": "completed", "deps": ["card-b", "card-c"]},
        ]},
        {"level": 1, "nodes": [
            {"id": "card-b", "status": "running", "deps": ["card-c"]},
        ]},
        {"level": 2, "nodes": [
            {"id": "card-c", "status": "pending", "deps": []},
            {"id": "card-d", "status": "failed", "deps": []},
        ]},
    ]


@pytest.fixture
def raw_graph():
    """build_deps_graph 形状的原始 dict（levels 为 {card_id: level} 映射）。"""
    return {
        "nodes": [
            {"id": "card-a", "status": "completed"},
            {"id": "card-b", "status": "running"},
            {"id": "card-c", "status": "pending"},
        ],
        "levels": {"card-a": 0, "card-b": 1, "card-c": 2},
        "edges": [
            {"from": "card-a", "to": "card-b"},
            {"from": "card-b", "to": "card-c"},
        ],
    }


# ---------------------------------------------------------------------------
# 1) 分层正确：层数、每层节点归属
# ---------------------------------------------------------------------------

class TestLayering:
    def test_layer_count(self, layers):
        html = render_deps_graph(layers)
        assert html.count('class="deps-level ') == 3

    def test_nodes_belong_to_correct_layer(self, layers):
        html = render_deps_graph(layers)
        # 每层行内应包含且仅包含该层节点（按节点 id span 判定，
        # 避免依赖边列表中的文本干扰）
        def node_in(row, nid):
            return '<span class="deps-node-id">{}</span>'.format(nid) in row

        level0_row = html.split('deps-level-0')[1].split('deps-level-1')[0]
        assert node_in(level0_row, "card-a")
        assert not node_in(level0_row, "card-b")
        level1_row = html.split('deps-level-1')[1].split('deps-level-2')[0]
        assert node_in(level1_row, "card-b")
        assert not node_in(level1_row, "card-c")
        level2_row = html.split('deps-level-2')[1]
        assert node_in(level2_row, "card-c")
        assert node_in(level2_row, "card-d")

    def test_level_classes_present(self, layers):
        html = render_deps_graph(layers)
        for n in (0, 1, 2):
            assert "deps-level-{}".format(n) in html

    def test_empty_graph_placeholder(self):
        for empty in (None, [], {}):
            html = render_deps_graph(empty)
            assert "deps-graph" in html
            assert "deps-graph-empty" in html


# ---------------------------------------------------------------------------
# 2) 节点卡片含 id 与 status 文本
# ---------------------------------------------------------------------------

class TestNodeCards:
    def test_node_contains_id_and_status(self, layers):
        html = render_deps_graph(layers)
        assert "card-a" in html
        assert "completed" in html
        assert "running" in html
        assert "pending" in html
        assert "failed" in html

    def test_status_class_per_node(self, layers):
        html = render_deps_graph(layers)
        assert "deps-status-completed" in html
        assert "deps-status-running" in html
        assert "deps-status-pending" in html
        assert "deps-status-failed" in html

    def test_node_id_escaped(self):
        html = render_deps_graph([{"level": 0, "nodes": [
            {"id": "<script>x</script>", "status": "ok"},
        ]}])
        assert "<script>" not in html
        assert "&lt;script&gt;" in html


# ---------------------------------------------------------------------------
# 3) 依赖边以缩进/箭头表达出现
# ---------------------------------------------------------------------------

class TestDependencyEdges:
    def test_edges_rendered_as_arrow_list(self, layers):
        html = render_deps_graph(layers)
        assert "-&gt;" in html  # 转义后的箭头 "->"
        assert "deps-edge" in html
        # card-a 依赖 card-b 与 card-c
        card_a_row = html.split("card-a")[1].split("</div>")[0]
        assert "card-b" in card_a_row
        assert "card-c" in card_a_row

    def test_node_without_deps_has_no_edge_list(self, layers):
        html = render_deps_graph(layers)
        # card-c / card-d 无依赖，不应出现空依赖列表
        card_d_row = html.split("card-d")[1].split("</div>")[0]
        assert "deps-node-deps" not in card_d_row

    def test_edge_target_escaped(self):
        html = render_deps_graph([{"level": 0, "nodes": [
            {"id": "x", "status": "ok", "deps": ["<b>y</b>"]},
        ]}])
        assert "<b>" not in html
        assert "&lt;b&gt;" in html


# ---------------------------------------------------------------------------
# 4) 输出包含 DEPS_GRAPH_CSS 中的关键类名
# ---------------------------------------------------------------------------

class TestStyleClassCoverage:
    def test_key_classes_from_css_appear_in_html(self, layers):
        html = render_deps_graph(layers)
        key_classes = [".deps-graph", ".deps-level", ".deps-node",
                       ".deps-node-id", ".deps-status"]
        for cls in key_classes:
            assert cls.lstrip(".") in html, "missing class {}".format(cls)

    def test_css_constants_nonempty_and_sane(self):
        assert isinstance(DEPS_GRAPH_CSS, str)
        assert DEPS_GRAPH_CSS.strip()
        assert DEPS_GRAPH_CSS.count("{") == DEPS_GRAPH_CSS.count("}")

    def test_rendered_html_has_no_script(self, layers):
        html = render_deps_graph(layers)
        assert "<script" not in html.lower()


# ---------------------------------------------------------------------------
# 5) 端到端：raw -> normalize -> render
# ---------------------------------------------------------------------------

class TestEndToEnd:
    def test_normalize_then_render(self, raw_graph):
        normalized = normalize_deps_graph(raw_graph)
        # normalize 输出层级列表（每层为节点列表），render 容错接受
        html = render_deps_graph(normalized["levels"])
        assert "card-a" in html
        assert "card-b" in html
        assert "card-c" in html
        assert "completed" in html
        assert "deps-graph" in html

    def test_normalize_groups_levels_correctly(self, raw_graph):
        normalized = normalize_deps_graph(raw_graph)
        levels = normalized["levels"]
        assert len(levels) == 3
        assert [n["id"] for n in levels[0]] == ["card-a"]
        assert [n["id"] for n in levels[1]] == ["card-b"]
        assert [n["id"] for n in levels[2]] == ["card-c"]
        assert len(normalized["edges"]) == 2

    def test_normalize_tolerates_garbage(self):
        for bad in (None, {}, "not-a-dict", {"nodes": None}, {"nodes": [None, 3]}):
            result = normalize_deps_graph(bad)
            assert result == {"levels": [], "edges": []}

    def test_normalize_missing_level_defaults_to_zero(self):
        result = normalize_deps_graph({"nodes": [{"id": "x"}]})
        assert len(result["levels"]) == 1
        assert result["levels"][0][0]["id"] == "x"
        assert result["levels"][0][0]["status"] == ""