"""需求拆解服务与 CLI 命令（Web/CLI 共用）。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go import cli
from agent_go import config as cfg
from agent_go import requirement_decompose as rd
from agent_go.exit_codes import EX_ERROR, EX_USAGE

UNITS = (
    '[{"title": "用户注册", "goal": "支持注册", "scope_hint": "auth.py", '
    '"task_type": "feature", "priority": 1},'
    '{"title": "用户登录", "goal": "支持登录", "scope_hint": "auth.py", '
    '"task_type": "feature", "priority": 2}]'
)
# ADR-026 §3.1 起每份 Spec 都要过 L1，故用合规 Spec（薄 Spec 走 test_requirement_decompose_g1.py）。
SPEC = """# Task Spec: 单元

## 1. 目标（做什么）
实现该功能单元的完整能力，覆盖主要输入与失败路径。

## 2. 动机（为什么）
业务需要这个能力来完成端到端流程。

## 3. 范围（动哪里，不动哪里）
只改 auth.py 与该模块的测试文件，不动其他模块的对外接口。

## 5. 验收标准（怎么算做完）
- [ ] AC-001 单元可用：`pytest tests/test_auth.py::test_unit`
"""


def _fake_call(units: str = UNITS, spec: str = SPEC):
    calls = {"n": 0}

    def fake(config, messages, logger, **kwargs):
        calls["n"] += 1
        # 第一次是功能单元拆解；之后每份 Spec 生成（含可能的修复）都返回同一份合规 Spec。
        return units if calls["n"] == 1 else spec

    return fake


def test_decompose_writes_specs(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", tmp_path)
    monkeypatch.setattr(rd.api, "call_api", _fake_call())

    result = rd.decompose_requirement("做一个用户中心系统")

    assert [u["title"] for u in result["units"]] == ["用户注册", "用户登录"]
    assert result["cards"] == []
    paths = [Path(s["spec_path"]) for s in result["specs"]]
    assert len(paths) == 2
    assert all(p.is_file() for p in paths)
    assert all(p.parent == tmp_path / "specs" for p in paths)


def test_decompose_auto_create(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", tmp_path)
    monkeypatch.setattr(rd.api, "call_api", _fake_call())
    created = []

    def fake_create(**kwargs):
        created.append(kwargs)
        return {"id": f"card-{len(created)}", "automation": "auto"}

    monkeypatch.setattr(rd.kanban, "create_card", fake_create)

    result = rd.decompose_requirement("做一个用户中心系统", repo="/tmp/repo", auto_create=True)

    assert [c["card_id"] for c in result["cards"]] == ["card-1", "card-2"]
    assert all(c["automation"] == "auto" for c in result["cards"])
    assert created[0]["repo"] == "/tmp/repo"
    assert created[0]["spec_path"].endswith(".md")
    assert "【目标】" in created[0]["description"]


def test_decompose_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", tmp_path)

    with pytest.raises(rd.RequirementDecomposeError):
        rd.decompose_requirement("   ")

    def boom(config, messages, logger):
        raise RuntimeError("api down")

    monkeypatch.setattr(rd.api, "call_api", boom)
    with pytest.raises(rd.RequirementDecomposeError, match="LLM 拆解失败"):
        rd.decompose_requirement("需求")

    monkeypatch.setattr(rd.api, "call_api", lambda *a, **k: "not-json")
    with pytest.raises(rd.RequirementDecomposeError, match="无法解析"):
        rd.decompose_requirement("需求")


def test_cli_decompose_writes_specs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", tmp_path)
    monkeypatch.setattr(rd.api, "call_api", _fake_call())

    args = argparse.Namespace(
        requirement="做一个用户中心系统", file="", repo="", stage="brainstorm",
        auto_create=False, json_mode=False,
    )
    cli.cmd_kanban_decompose(args)

    out = capsys.readouterr().out
    assert "拆解出 2 个功能单元" in out
    assert "Task Spec" in out
    assert len(list((tmp_path / "specs").glob("*.md"))) == 2


def test_cli_decompose_reads_file_and_requires_input(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", tmp_path)
    monkeypatch.setattr(rd.api, "call_api", _fake_call())
    req = tmp_path / "req.md"
    req.write_text("从文件读取的需求", encoding="utf-8")

    cli.cmd_kanban_decompose(argparse.Namespace(
        requirement="", file=str(req), repo="", stage="brainstorm",
        auto_create=False, json_mode=False,
    ))
    assert len(list((tmp_path / "specs").glob("*.md"))) == 2

    with pytest.raises(SystemExit) as exc:
        cli.cmd_kanban_decompose(argparse.Namespace(
            requirement="", file="", repo="", stage="brainstorm",
            auto_create=False, json_mode=False,
        ))
    assert exc.value.code == EX_USAGE


def test_cli_decompose_llm_failure_exits(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", tmp_path)

    def boom(config, messages, logger):
        raise RuntimeError("api down")

    monkeypatch.setattr(rd.api, "call_api", boom)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_kanban_decompose(argparse.Namespace(
            requirement="需求", file="", repo="", stage="brainstorm",
            auto_create=False, json_mode=False,
        ))
    assert exc.value.code == EX_ERROR
