# -*- coding: utf-8 -*-
"""tests/test_deps_model.py — web_frontend_deps_model 单元测试。"""
import json

import pytest

from agent_go.web_frontend_deps_model import fetch_deps_graph, normalize_deps_graph


def _raw():
    return {
        "nodes": [
            {"id": "c1", "status": "done", "title": "A"},
            {"id": "c2", "status": "doing", "title": "B"},
            {"id": "c3", "status": "todo", "title": "C"},
            {"id": "c4", "title": "D"},  # 无 status → 回退 spec_status/空串
        ],
        "edges": [{"from": "c2", "to": "c1"}],
        "levels": {"c1": 0, "c2": 1, "c3": 2, "c4": 0},
    }


class TestNormalize:
    def test_grouped_by_level_sorted(self):
        out = normalize_deps_graph(_raw())
        assert [len(g) for g in out["levels"]] == [2, 1, 1]  # level 0,1,2
        assert [n["id"] for n in out["levels"][0]] == ["c1", "c4"]
        assert [n["id"] for n in out["levels"][1]] == ["c2"]
        assert [n["id"] for n in out["levels"][2]] == ["c3"]

    def test_levels_ascending_order(self):
        raw = _raw()
        raw["levels"] = {"c1": 5, "c2": -1, "c3": 3, "c4": 0}
        out = normalize_deps_graph(raw)
        ids = [[n["id"] for n in g] for g in out["levels"]]
        assert ids == [["c2"], ["c4"], ["c3"], ["c1"]]

    def test_nodes_keep_id_and_status(self):
        out = normalize_deps_graph(_raw())
        flat = {n["id"]: n for g in out["levels"] for n in g}
        assert flat["c1"] == {"id": "c1", "status": "done"}
        assert flat["c4"]["status"] == ""  # 无 status 回退空串

    def test_status_falls_back_to_spec_status(self):
        raw = {"nodes": [{"id": "x", "spec_status": "review"}], "edges": [], "levels": {"x": 0}}
        out = normalize_deps_graph(raw)
        assert out["levels"][0][0]["status"] == "review"

    def test_edges_preserved(self):
        out = normalize_deps_graph(_raw())
        assert out["edges"] == [{"from": "c2", "to": "c1"}]

    def test_missing_level_defaults_to_zero(self):
        raw = {"nodes": [{"id": "a", "status": "todo"}, {"id": "b", "status": "todo"}],
               "edges": [], "levels": {}}
        out = normalize_deps_graph(raw)
        assert len(out["levels"]) == 1
        assert sorted(n["id"] for n in out["levels"][0]) == ["a", "b"]

    def test_node_level_field_used_when_levels_map_missing(self):
        raw = {"nodes": [{"id": "a", "level": 2}, {"id": "b", "level": 0}],
               "edges": []}
        out = normalize_deps_graph(raw)
        assert [g[0]["id"] for g in out["levels"]] == ["b", "a"]

    def test_deterministic_order_within_level(self):
        raw = {"nodes": [{"id": b, "status": ""} for b in ["z", "a", "m"]],
               "edges": [], "levels": {b: 0 for b in ["z", "a", "m"]}}
        out = normalize_deps_graph(raw)
        assert [n["id"] for n in out["levels"][0]] == ["a", "m", "z"]

    @pytest.mark.parametrize("raw", [None, {}, "junk", [], 42])
    def test_bad_raw_returns_empty(self, raw):
        out = normalize_deps_graph(raw)
        assert out == {"levels": [], "edges": []}

    def test_missing_nodes_or_edges_fields(self):
        out = normalize_deps_graph({"levels": {"a": 0}})
        assert out == {"levels": [], "edges": []}

    def test_non_dict_nodes_skipped(self):
        raw = {"nodes": ["junk", {"id": "ok", "status": "done"}], "edges": None}
        out = normalize_deps_graph(raw)
        assert [n["id"] for n in out["levels"][0]] == ["ok"]
        assert out["edges"] == []


class TestFetch:
    def test_fetch_calls_normalize(self, monkeypatch):
        payload = json.dumps(_raw()).encode("utf-8")

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return payload

        seen = {}

        def fake_urlopen(url, timeout=None):
            seen["url"] = url
            return _Resp()

        monkeypatch.setattr("agent_go.web_frontend_deps_model.urlopen", fake_urlopen)
        out = fetch_deps_graph("http://127.0.0.1:8091/")
        assert seen["url"] == "http://127.0.0.1:8091/api/kanban/deps-graph"
        assert [len(g) for g in out["levels"]] == [2, 1, 1]