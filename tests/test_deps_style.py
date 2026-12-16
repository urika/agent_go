# -*- coding: utf-8 -*-
"""tests/test_deps_style.py — DEPS_GRAPH_CSS 常量断言。"""

from agent_go.web_frontend_deps_style import DEPS_GRAPH_CSS


def test_css_is_nonempty_string():
    assert isinstance(DEPS_GRAPH_CSS, str)
    assert DEPS_GRAPH_CSS.strip() != ""


def test_contains_key_class_names():
    for cls in (".deps-graph", ".deps-level", ".deps-node"):
        assert cls in DEPS_GRAPH_CSS, f"missing {cls}"


def test_contains_status_classes():
    for cls in (".deps-status-completed", ".deps-status-failed", ".deps-status-pending"):
        assert cls in DEPS_GRAPH_CSS


def test_looks_like_css():
    # 含选择器花括号结构与声明分号
    assert "{" in DEPS_GRAPH_CSS and "}" in DEPS_GRAPH_CSS
    assert ";" in DEPS_GRAPH_CSS
    # 括号配对
    assert DEPS_GRAPH_CSS.count("{") == DEPS_GRAPH_CSS.count("}")