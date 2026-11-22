"""L4b（ADR-026 §3.7）：Web 端点 `POST /api/kanban/orchestrate`。

覆盖：默认 `yes=false`（只出计划）、409 互斥、模式 B 需要 merge 权限、
`--allow-unintegrated` 标记透出、以及 RBAC 动作映射。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Generator

import pytest

import agent_go.config as cfg
import agent_go.kanban as kb
import agent_go.profiles as prof
import agent_go.web_server as ws


@pytest.fixture
def ops_env(tmp_path: Path, monkeypatch) -> Path:
    adir = tmp_path / "agent_go"
    adir.mkdir()
    (adir / "config.json").write_text("{}", encoding="utf-8")
    for mod in (prof, cfg, ws, kb):
        monkeypatch.setattr(mod, "AGENT_GO_DIR", adir)
    monkeypatch.setattr(prof, "CONFIG_PATH", adir / "config.json")
    monkeypatch.setattr(cfg, "CONFIG_PATH", adir / "config.json")
    return adir


@pytest.fixture
def ops_server(ops_env, monkeypatch) -> Generator[str, None, None]:
    from http.server import ThreadingHTTPServer
    server = ThreadingHTTPServer(("127.0.0.1", 0), ws.WebHandler)
    server.admin_token = ""
    server.viewer_token = ""
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def _post(url: str, body: dict):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _plan(**over) -> dict:
    payload = {
        "dry_run": True, "mode": "A", "waves": [["card-a"], ["card-b"]],
        "ran": 0, "succeeded": 0, "failed": 0, "skipped": 0,
        "items": [], "waiting": [], "blocked": [], "pending_merge": [],
        "unintegrated": False, "rejected": None,
    }
    payload.update(over)
    return payload


def test_orchestrate_defaults_to_dry_run(ops_server, monkeypatch):
    """AC-RI-030：端点默认 yes=false，只返回计划。"""
    calls: list[list[str]] = []

    def fake_cli(argv, timeout=180):
        calls.append(list(argv))
        return {"ok": True, "exit_code": 0,
                "stdout": json.dumps(_plan()), "stderr": ""}

    monkeypatch.setattr(ws, "_run_cli", fake_cli)
    code, d = _post(f"{ops_server}/api/kanban/orchestrate", {})
    assert code == 200
    assert d["dry_run"] is True
    assert "--yes" not in calls[0]      # 未确认 → 不带 --yes


def test_orchestrate_yes_passes_flag(ops_server, monkeypatch):
    calls: list[list[str]] = []

    def fake_cli(argv, timeout=180):
        calls.append(list(argv))
        return {"ok": True, "exit_code": 0,
                "stdout": json.dumps(_plan(dry_run=False)), "stderr": ""}

    monkeypatch.setattr(ws, "_run_cli", fake_cli)
    code, d = _post(f"{ops_server}/api/kanban/orchestrate", {"yes": True})
    assert code == 200
    assert "--yes" in calls[0]
    assert d["dry_run"] is False


def test_orchestrate_mutex_409(ops_server, monkeypatch):
    """AC-RI-031：编排进行中再提交 → 409（含持有者信息）。"""
    from agent_go import web_kanban

    holder = web_kanban._acquire_orchestrate_lock("A")
    assert holder is None      # 测试进程自己先抢到
    try:
        code, d = _post(f"{ops_server}/api/kanban/orchestrate", {"yes": True})
        assert code == 409
        assert "holder" in d
    finally:
        web_kanban._release_orchestrate_lock()


def test_orchestrate_auto_merge_requires_merge_permission(ops_server, monkeypatch):
    """AC-RI-032：模式 B 无 merge 权限 → 403，不启动子进程。"""
    calls: list[list[str]] = []
    monkeypatch.setattr(ws, "_run_cli", lambda argv, timeout=180: calls.append(argv) or {
        "ok": True, "exit_code": 0, "stdout": json.dumps(_plan()), "stderr": ""})

    # 无 token 的 open 模式 → resolve_identity 返回 admin；显式改成 operator 验证拒绝
    from agent_go import web_kanban
    monkeypatch.setattr(web_kanban, "resolve_identity",
                        lambda *a, **k: type("I", (), {"role": "operator", "user": "bob"})())
    code, d = _post(f"{ops_server}/api/kanban/orchestrate", {"auto_merge": True, "yes": True})
    assert code == 403
    assert "merge" in d["error"]
    assert calls == []


def test_orchestrate_unintegrated_marked(ops_server, monkeypatch):
    """AC-RI-014：危险开关标记必须透出给前端。"""
    monkeypatch.setattr(ws, "_run_cli", lambda argv, timeout=180: {
        "ok": True, "exit_code": 0,
        "stdout": json.dumps(_plan(unintegrated=True)), "stderr": ""})
    code, d = _post(f"{ops_server}/api/kanban/orchestrate", {"allow_unintegrated": True})
    assert code == 200
    assert d["unintegrated"] is True


def test_orchestrate_failure_maps_422(ops_server, monkeypatch):
    """子进程失败 → 422（不开跑前拒绝也走同一映射，由 payload 区分）。"""
    monkeypatch.setattr(ws, "_run_cli", lambda argv, timeout=180: {
        "ok": False, "exit_code": 2, "stdout": "", "stderr": "编排未启动：dependency_cycle"})
    code, d = _post(f"{ops_server}/api/kanban/orchestrate", {"yes": True})
    assert code == 422
    assert "error" in d


def test_orchestrate_rbac_action_is_run():
    """AC-RI-033：RBAC 动作映射为 run（不是兜底 write）。"""
    from agent_go.web_handler import WebHandler

    class _Fake(WebHandler):
        def __init__(self, path: str):
            self.path = path
            self.command = "POST"

    assert _Fake("/api/kanban/orchestrate")._rbac_action("admin") == "run"
    # 对照：未列举的看板写端点仍是 write
    assert _Fake("/api/kanban/cards")._rbac_action("admin") == "write"


def test_orchestrate_audit_written(ops_server, ops_env, monkeypatch):
    monkeypatch.setattr(ws, "_run_cli", lambda argv, timeout=180: {
        "ok": True, "exit_code": 0, "stdout": json.dumps(_plan()), "stderr": ""})
    _post(f"{ops_server}/api/kanban/orchestrate", {})
    audit = ops_env / "web_audit.jsonl"
    assert audit.exists()
    rows = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(r.get("op") == "kanban.orchestrate" for r in rows)
