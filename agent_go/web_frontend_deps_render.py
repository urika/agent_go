# -*- coding: utf-8 -*-
"""分层 HTML 渲染模块（ISSUE-72 拆分切面：只读依赖图渲染）。

输入为规范化的层级结构（与 web_frontend_deps_model 的层级输出同构，
但不 import 该模块——模型未就绪时本模块可独立使用/测试）：

    layers = [
        {"level": 0, "nodes": [{"id": "card-a", "status": "ok", "deps": ["card-b"]}, ...]},
        {"level": 1, "nodes": [...]},
        ...
    ]

输出为纯 HTML 字符串（内联 class，无 JS、无前端框架）：
- 每层一个 div 行，class 含 ``deps-level`` 与 ``deps-level-{n}`` 标记；
- 每个节点一张卡片，class 含 ``deps-node`` 与 ``deps-status-{status}``；
- 卡片内显示节点 id 与 status 文本，一律 ``html.escape``；
- 依赖边简化表达：在节点卡片内以缩进列表 ``-> <id>`` 列出其依赖，
  不做拖拽或任何交互。

空图（None / 空列表 / 无节点）返回合法的占位 HTML，不抛异常。
"""

from __future__ import annotations

from html import escape
from typing import Any, Optional

__all__ = ["render_deps_graph"]


def _node_id(node: Any) -> str:
    if isinstance(node, dict):
        return str(node.get("id", ""))
    return ""


def _node_status(node: Any) -> str:
    if isinstance(node, dict):
        return str(node.get("status", "") or "")
    return ""


def _node_deps(node: Any) -> list:
    if isinstance(node, dict):
        deps = node.get("deps")
        if isinstance(deps, (list, tuple)):
            return [str(d) for d in deps if d]
    return []


def _render_node(node: Any) -> str:
    """渲染单张节点卡片；所有动态文本经 html.escape。"""
    nid = _node_id(node)
    status = _node_status(node)
    status_class = "deps-status-" + escape(status.lower().replace(" ", "-")) if status else "deps-status-unknown"
    parts = [
        '<div class="deps-node {cls}">'.format(cls=status_class),
        '<span class="deps-node-id">{id}</span>'.format(id=escape(nid) if nid else escape("<unknown>")),
    ]
    if status:
        parts.append('<span class="deps-node-status">{s}</span>'.format(s=escape(status)))
    deps = _node_deps(node)
    if deps:
        items = "".join(
            '<li class="deps-edge">-&gt; {d}</li>'.format(d=escape(d)) for d in deps
        )
        parts.append('<ul class="deps-node-deps">{items}</ul>'.format(items=items))
    parts.append("</div>")
    return "".join(parts)


def _render_layer(layer: Any) -> str:
    """渲染单层：一个 div 行，内含该层全部节点卡片。"""
    level = -1
    nodes: list = []
    if isinstance(layer, dict):
        lv = layer.get("level")
        if isinstance(lv, int):
            level = lv
        raw_nodes = layer.get("nodes")
        if isinstance(raw_nodes, (list, tuple)):
            nodes = list(raw_nodes)
    elif isinstance(layer, (list, tuple)):
        # 容错：直接给节点列表的层
        nodes = list(layer)
    level_class = "deps-level-{n}".format(n=level) if level >= 0 else "deps-level-cycle"
    cards = "".join(_render_node(n) for n in nodes)
    return '<div class="deps-level {cls}">{cards}</div>'.format(cls=level_class, cards=cards)


def render_deps_graph(layers: Optional[list]) -> str:
    """把层级数据渲染为只读依赖图 HTML 字符串。

    参数:
        layers: 层级列表，每项 {"level": int, "nodes": [{"id","status","deps"}]}；
                None 或空列表视为空图。
    返回:
        纯 HTML 字符串（含内联 class，无 JS）。空图返回占位 div。
    """
    if not layers or not isinstance(layers, (list, tuple)):
        return '<div class="deps-graph deps-graph-empty"></div>'
    rows = []
    for layer in layers:
        html_row = _render_layer(layer)
        rows.append(html_row)
    body = "".join(rows)
    if not body:
        return '<div class="deps-graph deps-graph-empty"></div>'
    return '<div class="deps-graph">{body}</div>'.format(body=body)
