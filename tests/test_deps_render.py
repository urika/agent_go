# -*- coding: utf-8 -*-
"""tests/test_deps_render.py — render_deps_graph 渲染规则测试。

覆盖：分层正确（level 数与每层节点数）、节点含状态文本、
依赖边的缩进表达（-> <id>）、HTML 转义、空图。
"""

from agent_go.web_frontend_deps_render import render_deps_graph


def _layers():
    return [
        {
            "level": 0,
            "nodes": [
                {"id": "card-a", "status": "ok", "deps": ["card-b", "card-c"]},
            ],
        },
        {
            "level": 1,
            "nodes": [
                {"id": "card-b", "status": "blocked", "deps": []},
                {"id": "card-c", "status": "ok", "deps": []},
            ],
        },
    ]


def test_layer_count_and_nodes_per_layer():
    html = render_deps_graph(_layers())
    assert html.count('class="deps-level ') == 2
    assert 'deps-level-0' in html
    assert 'deps-level-1' in html
    assert html.count('class="deps-node ') == 3


def test_node_shows_id_and_status_text():
    html = render_deps_graph(_layers())
    assert 'card-a' in html
    assert 'blocked' in html
    assert 'deps-status-blocked' in html
    assert 'deps-status-ok' in html
    assert 'deps-node-status' in html


def test_dep_edges_rendered_as_indented_arrow_list():
    html = render_deps_graph(_layers())
    assert '<ul class="deps-node-deps">' in html
    assert '<li class="deps-edge">-&gt; card-b</li>' in html
    assert '<li class="deps-edge">-&gt; card-c</li>' in html
    # 无依赖的节点不渲染依赖列表
    assert html.count('<ul class="deps-node-deps">') == 1


def test_html_escaping_of_special_chars():
    layers = [
        {
            "level": 0,
            "nodes": [
                {"id": '<script>alert("x")</script>', "status": "ok & <b>", "deps": ["<img onerror=1>"]},
            ],
        },
    ]
    html = render_deps_graph(layers)
    assert '<script>' not in html
    assert '&lt;script&gt;' in html
    assert 'ok &amp; &lt;b&gt;' in html
    assert '-&gt; &lt;img onerror=1&gt;' in html


def test_empty_graph_returns_placeholder():
    for empty in (None, [], "garbage"):
        html = render_deps_graph(empty)
        assert 'deps-graph-empty' in html
        assert '<div class="deps-graph deps-graph-empty"></div>' == html


def test_missing_status_falls_back_to_unknown_class():
    layers = [{"level": 0, "nodes": [{"id": "x", "deps": []}]}]
    html = render_deps_graph(layers)
    assert 'deps-status-unknown' in html
