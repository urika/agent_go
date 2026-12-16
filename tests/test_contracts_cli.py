"""contracts 命令组测试：三目标分发、非法目标、--json 输出。"""

from __future__ import annotations

import argparse
import json

import pytest

from agent_go.commands import contracts as contracts_cmd
from agent_go import event_contracts, exit_code_contracts, pricing_contracts


def _build_parser():
    parser = argparse.ArgumentParser(prog="agent_go")
    subparsers = parser.add_subparsers(dest="command")
    contracts_cmd.register(subparsers, {})
    return parser


def _parse(argv):
    parser = _build_parser()
    dispatch = {}
    contracts_cmd.register(parser._subparsers._group_actions[0], dispatch)
    args = parser.parse_args(argv)
    return args, dispatch


# ---------- 三目标分发（monkeypatch 断言调用） ----------

def test_export_events_dispatches(monkeypatch, tmp_path, capsys):
    called = {}

    def fake_export():
        called["events"] = True
        return {"version": "9.9", "events": [{"name": "x", "description": "d"}]}

    monkeypatch.setattr(event_contracts, "export_event_vocabulary", fake_export)
    monkeypatch.setattr(contracts_cmd, "_CONTRACTS_DIR", tmp_path)

    args, dispatch = _parse(["contracts", "export", "events"])
    rc = dispatch["contracts"](args)
    assert rc == 0
    assert called.get("events") is True
    out = tmp_path / "events-vocabulary.json"
    assert out.is_file()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["version"] == "9.9"


def test_export_exit_codes_dispatches(monkeypatch, tmp_path):
    called = {}

    def fake_export():
        called["exit_codes"] = True
        return {"version": "1.0", "exit_codes": [{"name": "EX_OK", "value": 0, "meaning": "成功"}]}

    monkeypatch.setattr(exit_code_contracts, "export_exit_codes", fake_export)
    monkeypatch.setattr(contracts_cmd, "_CONTRACTS_DIR", tmp_path)

    args, dispatch = _parse(["contracts", "export", "exit-codes"])
    rc = dispatch["contracts"](args)
    assert rc == 0
    assert called.get("exit_codes") is True
    out = tmp_path / "exit-codes.json"
    assert out.is_file()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["exit_codes"][0]["value"] == 0


def test_export_pricing_dispatches(monkeypatch, tmp_path):
    called = {}
    fake_path = tmp_path / "pricing-snapshot.json"

    def fake_export(now=None):
        called["pricing"] = True
        return {"version": 1, "generated_at": "t", "models": {}, "excluded": []}

    monkeypatch.setattr(pricing_contracts, "export_pricing_snapshot", fake_export)
    monkeypatch.setattr(pricing_contracts, "CONTRACT_PATH", fake_path)

    args, dispatch = _parse(["contracts", "export", "pricing"])
    rc = dispatch["contracts"](args)
    assert rc == 0
    assert called.get("pricing") is True
    assert fake_path.is_file()


# ---------- 非法目标 ----------

def test_invalid_target_rejected_by_parser():
    parser = _build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["contracts", "export", "bogus"])
    assert exc_info.value.code == 2


def test_invalid_target_returns_usage_error(monkeypatch, capsys):
    rc = contracts_cmd._export_target("bogus")
    assert rc == 2  # EX_USAGE


def test_missing_action_returns_usage_error():
    args = argparse.Namespace(contracts_action=None, target=None, json_mode=False)
    rc = contracts_cmd.cmd_contracts(args)
    assert rc == 2  # EX_USAGE


# ---------- --json 输出 ----------

@pytest.mark.parametrize("target,export_attr", [
    ("events", "export_event_vocabulary"),
    ("exit-codes", "export_exit_codes"),
    ("pricing", "export_pricing_snapshot"),
])
def test_json_output_parsable(monkeypatch, capsys, target, export_attr):
    module = {"events": event_contracts, "exit-codes": exit_code_contracts,
              "pricing": pricing_contracts}[target]

    def fake_export(*a, **kw):
        return {"version": "1.0", "marker": target}

    monkeypatch.setattr(module, export_attr, fake_export)

    args, dispatch = _parse(["contracts", "export", target, "--json"])
    rc = dispatch["contracts"](args)
    assert rc == 0
    captured = capsys.readouterr().out
    data = json.loads(captured)  # 必须可被 json.loads 解析
    assert data["marker"] == target


def test_real_export_json_roundtrip(capsys):
    """不打桩：真实 export 函数的 JSON 输出也可解析（冒烟）。"""
    args, dispatch = _parse(["contracts", "export", "exit-codes", "--json"])
    rc = dispatch["contracts"](args)
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["version"]
    assert isinstance(data["exit_codes"], list)