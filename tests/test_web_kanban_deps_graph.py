"""build_deps_graph 直调测试（不起 web server）。

板数据直接写 kanban.json（绕过建卡校验，便于构造互依赖环），
monkeypatch kanban.AGENT_GO_DIR 到 tmp_path 隔离。
"""
import json
from pathlib import Path

import pytest

import agent_go.kanban as kb
import agent_go.web_kanban as wk


@pytest.fixture
def board_env(tmp_path: Path, monkeypatch) -> Path:
    adir = tmp_path / "agent_go"
    adir.mkdir()
    monkeypatch.setattr(kb, "AGENT_GO_DIR", adir)
    return adir


def _write_board(adir: Path, cards: list) -> None:
    (adir / "kanban.json").write_text(
        json.dumps({"version": 1, "cards": cards}, ensure_ascii=False),
        encoding="utf-8",
    )


def _card(card_id: str, stage: str = "design", depends_on=None,
          archived: bool = False, task_ids=None, spec_status: str = "") -> dict:
    c = {
        "id": card_id,
        "title": f"卡 {card_id}",
        "stage": stage,
        "type": "discussion",
        "repo": "",
        "description": "",
        "task_ids": task_ids or [],
        "archived": archived,
    }
    if depends_on:
        c["depends_on"] = depends_on
    if spec_status:
        c["spec_status"] = spec_status
    return c


def test_three_level_chain(board_env):
    _write_board(board_env, [
        _card("card-a"),
        _card("card-b", depends_on=["card-a"]),
        _card("card-c", depends_on=["card-b"]),
    ])
    g = wk.build_deps_graph()
    assert g["levels"] == {"card-a": 0, "card-b": 1, "card-c": 2}
    assert g["edges"] == [
        {"from": "card-b", "to": "card-a"},
        {"from": "card-c", "to": "card-b"},
    ]
    assert g["cycles"]["cycle_members"] == []


def test_mutual_cycle(board_env):
    _write_board(board_env, [
        _card("card-a", depends_on=["card-b"]),
        _card("card-b", depends_on=["card-a"]),
    ])
    g = wk.build_deps_graph()
    assert g["levels"] == {"card-a": -1, "card-b": -1}
    assert g["cycles"]["cycle_members"] == ["card-a", "card-b"]


def test_no_deps_level_zero(board_env):
    _write_board(board_env, [_card("card-a"), _card("card-b")])
    g = wk.build_deps_graph()
    assert g["levels"] == {"card-a": 0, "card-b": 0}
    assert g["edges"] == []
    assert g["cycles"]["cycle_members"] == []


def test_stage_filter(board_env):
    _write_board(board_env, [
        _card("card-a", stage="brainstorm"),
        _card("card-b", stage="design"),
    ])
    g = wk.build_deps_graph(stage="design")
    assert [n["id"] for n in g["nodes"]] == ["card-b"]
    assert set(g["levels"]) == {"card-b"}
    # None = 全板
    g_all = wk.build_deps_graph()
    assert {n["id"] for n in g_all["nodes"]} == {"card-a", "card-b"}


def test_archived_excluded(board_env):
    _write_board(board_env, [
        _card("card-a"),
        _card("card-b", archived=True, depends_on=["card-a"]),
    ])
    g = wk.build_deps_graph()
    assert [n["id"] for n in g["nodes"]] == ["card-a"]
    assert g["edges"] == []


def test_empty_board(board_env):
    _write_board(board_env, [])
    g = wk.build_deps_graph()
    assert g["nodes"] == []
    assert g["edges"] == []
    assert g["levels"] == {}
    assert g["cycles"]["cycle_members"] == []
    assert g["generated_at"]


def test_node_fields(board_env):
    _write_board(board_env, [
        _card("card-a", spec_status="pass", task_ids=["t1", "t2"]),
    ])
    g = wk.build_deps_graph()
    assert g["nodes"] == [{
        "id": "card-a",
        "title": "卡 card-a",
        "stage": "design",
        "spec_status": "pass",
        "task_ids": 2,
    }]


def test_dangling_dep_ignored(board_env):
    _write_board(board_env, [_card("card-a", depends_on=["card-missing"])])
    g = wk.build_deps_graph()
    assert g["edges"] == []
    assert g["levels"] == {"card-a": 0}
