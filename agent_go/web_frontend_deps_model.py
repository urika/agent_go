# -*- coding: utf-8 -*-
"""deps-graph 前端数据模型层（纯函数，零第三方依赖）。

封装拉取 /api/kanban/deps-graph 数据与规范化逻辑：
- normalize_deps_graph(raw): 接收 build_deps_graph 形状的 dict
  （含 nodes 与 edges，levels 为 {card_id: level} 映射），
  返回按 level 升序分组的层级结构，每组为有序节点列表，
  节点保留 id 与 status；边信息原样保留供渲染使用。
- fetch_deps_graph(base_url): 标准库 urllib 调 GET /api/kanban/deps-graph
  并调用 normalize。
"""
import json
from urllib.request import urlopen

__all__ = ["normalize_deps_graph", "fetch_deps_graph"]


def _node_status(node):
    """节点 status：优先 status 字段，回退 spec_status，再回退空串。"""
    status = node.get("status")
    if status is None:
        status = node.get("spec_status", "")
    return status or ""


def _node_level(node, levels_map):
    """节点 level：优先 levels 映射，回退节点自带 level，缺失容错为 0。"""
    nid = node.get("id")
    if isinstance(levels_map, dict) and nid in levels_map:
        try:
            return int(levels_map[nid])
        except (TypeError, ValueError):
            pass
    if node.get("level") is not None:
        try:
            return int(node["level"])
        except (TypeError, ValueError):
            pass
    return 0


def normalize_deps_graph(raw):
    """规范化依赖图 → {levels: [[{id, status}, ...], ...], edges: [...]}。

    - levels：按 level 升序分组的层级列表，每组内按 id 字典序排序（确定性）；
    - 缺失 level 的节点容错归入 level 0；
    - edges 原样保留（含 from/to），供渲染使用；
    - raw 非 dict / 缺字段时返回空结构，不抛异常。
    """
    if not isinstance(raw, dict):
        return {"levels": [], "edges": []}
    nodes = raw.get("nodes")
    if not isinstance(nodes, list):
        nodes = []
    levels_map = raw.get("levels")
    edges = raw.get("edges")
    if not isinstance(edges, list):
        edges = []

    grouped = {}  # level -> list[node dict]
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        if nid is None:
            continue
        level = _node_level(node, levels_map)
        grouped.setdefault(level, []).append({"id": nid, "status": _node_status(node)})

    ordered = [
        sorted(grouped[level], key=lambda n: str(n["id"]))
        for level in sorted(grouped)
    ]
    return {"levels": ordered, "edges": edges}


def fetch_deps_graph(base_url):
    """GET {base_url}/api/kanban/deps-graph 并规范化；失败抛出异常。"""
    url = base_url.rstrip("/") + "/api/kanban/deps-graph"
    with urlopen(url, timeout=10) as resp:  # noqa: S310 - 本地只读 GET
        payload = json.loads(resp.read().decode("utf-8"))
    return normalize_deps_graph(payload)
