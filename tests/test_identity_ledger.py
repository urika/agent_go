"""身份贯通两处落账测试（ADR-016 决策 3 后续切片）。

覆盖：
  - web_audit.actor：trusted_header → <role>:<identity>（rbac.resolve_identity）；
    token 模式 → token:<hash8>（与既有 auth 字段同源 sha256 前 8 位）；
    无任何身份信息（库内直调 / CLI 侧）→ "cli"；开放模式 → "open"（rbac 语义）。
  - decision_log.confirmer：web 侧 config put 按请求身份细化（token:<hash8> /
    <role>:<identity>）；非请求上下文直调回退旧系统身份 "web"；CLI 侧仍 "cli"；
    record/list 对任意字符串 confirmer 无格式假设（旧值不迁移）。
  - 回归红线：token 模式鉴权与审计行为不变（actor 为新增字段，旧行无该字段读侧兼容）。
  - audit_export：新字段 actor / 细化 confirmer 经 json/csv 导出 round-trip 带出。
"""
import hashlib
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Generator

import pytest

import agent_go.config as cfg
import agent_go.decision_log as dl
import agent_go.kanban as kb
import agent_go.profiles as prof
import agent_go.web_server as ws


def _hash8(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:8]


@pytest.fixture
def base_env(tmp_path: Path, monkeypatch) -> Generator[dict, None, None]:
    """空数据目录（web/config/profile/decision_log/kanban 全指向 tmp）+ server 工厂。"""
    from http.server import ThreadingHTTPServer

    adir = tmp_path / "agent_go"
    adir.mkdir(parents=True)
    (adir / "config.json").write_text("{}", encoding="utf-8")
    for mod in (ws, cfg, prof, dl, kb):
        monkeypatch.setattr(mod, "AGENT_GO_DIR", adir)
    monkeypatch.setattr(prof, "CONFIG_PATH", adir / "config.json")
    monkeypatch.setattr(cfg, "CONFIG_PATH", adir / "config.json")

    def _serve(**server_attrs):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ws.WebHandler)
        for k, v in server_attrs.items():
            setattr(server, k, v)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    yield {"serve": _serve, "dir": adir}


def _request(base: str, path: str, method: str = "GET", headers: dict = None,
             body: bytes = b"{}"):
    req = urllib.request.Request(base + path, data=body if method != "GET" else None,
                                 method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _post_json(base: str, path: str, payload: dict, headers: dict = None):
    return _request(base, path, method="POST", headers=headers,
                    body=json.dumps(payload).encode("utf-8"))


def _trusted(role: str, user: str) -> dict:
    return {"X-Trusted-User": user, "X-Trusted-Role": role}


def _jsonl(adir: Path, name: str) -> list:
    f = adir / name
    if not f.exists():
        return []
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()]


def _audits(adir: Path) -> list:
    return _jsonl(adir, "web_audit.jsonl")


def _decisions(adir: Path) -> list:
    return _jsonl(adir, "decision_log.jsonl")


def _mock_start_run(monkeypatch, task_id="task-20260101-000000"):
    monkeypatch.setattr(
        ws.task_runner, "start_run",
        lambda repo, task, parallel=1, goal=None, confirm_mode="auto": task_id)


RUN_BODY = {"repo": "/tmp", "task": "改进代码"}


class TestTokenModeActor:
    """token 模式（默认）：actor=token:<hash8>，confirmer 同格式；鉴权行为红线不变。"""

    def test_write_actor_token_hash8(self, base_env, monkeypatch):
        server, base = base_env["serve"](admin_token="sec", viewer_token="view")
        _mock_start_run(monkeypatch)
        try:
            status, _ = _post_json(base, "/api/tasks/run", RUN_BODY,
                                   headers={"Authorization": "Bearer sec"})
            assert status == 200
            run = [a for a in _audits(base_env["dir"]) if a["op"] == "tasks.run"][-1]
            assert run["actor"] == f"token:{_hash8('sec')}"
            assert run["auth"] == _hash8("sec")  # actor 与既有 auth 字段同源
        finally:
            server.shutdown()
            server.server_close()

    def test_query_token_actor(self, base_env, monkeypatch):
        """?token= 查询串兜底（与 _auth_role 的 SSE 兼容同源）。"""
        server, base = base_env["serve"](admin_token="sec")
        _mock_start_run(monkeypatch)
        try:
            status, _ = _post_json(base, "/api/tasks/run?token=sec", RUN_BODY)
            assert status == 200
            run = [a for a in _audits(base_env["dir"]) if a["op"] == "tasks.run"][-1]
            assert run["actor"] == f"token:{_hash8('sec')}"
        finally:
            server.shutdown()
            server.server_close()

    def test_config_put_confirmer_token_hash8(self, base_env):
        server, base = base_env["serve"](admin_token="sec")
        try:
            status, _ = _request(
                base, "/api/config", method="PUT", headers={"Authorization": "Bearer sec"},
                body=json.dumps({"field": "goal", "value": {}}).encode("utf-8"))
            assert status == 200
            decisions = _decisions(base_env["dir"])
            assert decisions and decisions[-1]["confirmer"] == f"token:{_hash8('sec')}"
            assert decisions[-1]["source"] == "config put"
            # config.put 审计行同样落 actor
            put = [a for a in _audits(base_env["dir"]) if a["op"] == "config.put"][-1]
            assert put["actor"] == f"token:{_hash8('sec')}"
        finally:
            server.shutdown()
            server.server_close()

    def test_token_mode_auth_unchanged(self, base_env):
        """回归红线：无 token 401 / 错 token 401，不因 actor 落账改变鉴权行为。"""
        server, base = base_env["serve"](admin_token="sec")
        try:
            assert _request(base, "/api/tasks/run", method="POST")[0] == 401
            assert _post_json(base, "/api/tasks/run", RUN_BODY,
                              headers={"Authorization": "Bearer bad"})[0] == 401
            assert _audits(base_env["dir"]) == []  # 拦截在守卫，不落审计
        finally:
            server.shutdown()
            server.server_close()


class TestOpenModeActor:
    def test_open_mode_actor_open(self, base_env, monkeypatch):
        """未配置 token 的开放模式：操作者为 "open"（rbac 语义，与 web:open 同口径）。"""
        server, base = base_env["serve"]()
        _mock_start_run(monkeypatch)
        try:
            status, _ = _post_json(base, "/api/tasks/run", RUN_BODY)
            assert status == 200
            run = [a for a in _audits(base_env["dir"]) if a["op"] == "tasks.run"][-1]
            assert run["actor"] == "open"
        finally:
            server.shutdown()
            server.server_close()

    def test_open_mode_confirmer_open(self, base_env):
        server, base = base_env["serve"]()
        try:
            status, _ = _request(
                base, "/api/config", method="PUT",
                body=json.dumps({"field": "goal", "value": {}}).encode("utf-8"))
            assert status == 200
            decisions = _decisions(base_env["dir"])
            assert decisions and decisions[-1]["confirmer"] == "open"
        finally:
            server.shutdown()
            server.server_close()


class TestTrustedHeaderActor:
    """trusted_header 模式：actor/confirmer = <role>:<identity>（rbac.resolve_identity）。"""

    def test_run_actor_role_identity(self, base_env, monkeypatch):
        server, base = base_env["serve"](identity_mode="trusted_header")
        _mock_start_run(monkeypatch)
        try:
            status, _ = _post_json(base, "/api/tasks/run", RUN_BODY,
                                   headers=_trusted("operator", "zhang.san"))
            assert status == 200
            run = [a for a in _audits(base_env["dir"]) if a["op"] == "tasks.run"][-1]
            assert run["actor"] == "operator:zhang.san"
        finally:
            server.shutdown()
            server.server_close()

    def test_config_put_confirmer_role_identity(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        try:
            status, _ = _request(
                base, "/api/config", method="PUT", headers=_trusted("admin", "li.si"),
                body=json.dumps({"field": "goal", "value": {}}).encode("utf-8"))
            assert status == 200
            decisions = _decisions(base_env["dir"])
            assert decisions and decisions[-1]["confirmer"] == "admin:li.si"
        finally:
            server.shutdown()
            server.server_close()

    def test_kanban_write_actor_via_context(self, base_env):
        """web_kanban 既有 _audit 调用点零改动：经请求上下文自动落 actor。"""
        server, base = base_env["serve"](identity_mode="trusted_header")
        try:
            status, _ = _post_json(
                base, "/api/kanban/cards",
                {"title": "卡片", "type": "discussion"}, headers=_trusted("admin", "li.si"))
            assert status == 200
            created = [a for a in _audits(base_env["dir"]) if a["op"] == "kanban.create"]
            assert created and created[-1]["actor"] == "admin:li.si"
        finally:
            server.shutdown()
            server.server_close()

    def test_delete_actor_role_identity(self, base_env, monkeypatch):
        server, base = base_env["serve"](identity_mode="trusted_header")
        td = base_env["dir"] / "task-20260101-000000"
        td.mkdir()
        (td / "meta.json").write_text(json.dumps({"task_id": td.name, "status": "FAILED"}),
                                      encoding="utf-8")
        monkeypatch.setattr(ws.task_runner, "is_running", lambda k: False)
        try:
            status, _ = _request(
                base, f"/api/tasks/{td.name}", method="DELETE",
                headers=_trusted("operator", "wang.wu"),
                body=json.dumps({"confirm": True}).encode("utf-8"))
            assert status == 200
            deleted = [a for a in _audits(base_env["dir"]) if a["op"] == "tasks.delete"]
            assert deleted and deleted[-1]["actor"] == "operator:wang.wu"
        finally:
            server.shutdown()
            server.server_close()

    def test_sequential_requests_isolated(self, base_env, monkeypatch):
        """连续请求身份隔离：第二条审计行不残留第一条的操作者。"""
        server, base = base_env["serve"](identity_mode="trusted_header")
        _mock_start_run(monkeypatch)
        try:
            assert _post_json(base, "/api/tasks/run", RUN_BODY,
                              headers=_trusted("operator", "zhang.san"))[0] == 200
            assert _post_json(base, "/api/tasks/run", RUN_BODY,
                              headers=_trusted("admin", "li.si"))[0] == 200
            actors = [a["actor"] for a in _audits(base_env["dir"])
                      if a["op"] == "tasks.run"]
            assert actors == ["operator:zhang.san", "admin:li.si"]
        finally:
            server.shutdown()
            server.server_close()


class TestActorFallback:
    """_audit 落账兜底链与旧行读侧兼容。"""

    def test_no_identity_defaults_cli(self, base_env):
        from agent_go.web_data import _audit
        _audit("unit.op", {"k": 1}, {"ok": True}, True)  # 无 token 无请求上下文
        rec = _audits(base_env["dir"])[-1]
        assert rec["actor"] == "cli"

    def test_token_only_derives_token_actor(self, base_env):
        from agent_go.web_data import _audit
        _audit("unit.op", {}, "done", True, "sec")
        rec = _audits(base_env["dir"])[-1]
        assert rec["actor"] == f"token:{_hash8('sec')}"
        assert rec["auth"] == _hash8("sec")

    def test_explicit_actor_param_wins(self, base_env):
        from agent_go.web_data import _audit
        _audit("unit.op", {}, "done", True, "sec", actor="approver:zhang.san")
        assert _audits(base_env["dir"])[-1]["actor"] == "approver:zhang.san"

    def test_request_actor_context_set_clear(self):
        from agent_go.web_data import clear_request_actor, request_actor, set_request_actor
        assert request_actor() == ""
        set_request_actor("operator:zhang.san")
        assert request_actor() == "operator:zhang.san"
        clear_request_actor()
        assert request_actor() == ""

    def test_old_rows_without_actor_read_compat(self, base_env):
        """旧格式审计行（无 actor）读侧兼容：api_audit 原样透出，.get 不炸。"""
        old_row = {"ts": "2026-10-26T00:00:00+00:00", "op": "old.op",
                   "params": {}, "ok": True, "result": "", "auth": "abcd1234"}
        (base_env["dir"] / "web_audit.jsonl").write_text(
            json.dumps(old_row, ensure_ascii=False) + "\n", encoding="utf-8")
        from agent_go.web_data import api_audit
        records = api_audit()["records"]
        assert records and records[0].get("actor") is None  # 旧行无该字段
        assert records[0]["op"] == "old.op"


class TestDecisionLogConfirmer:
    """decision_log：任意字符串 confirmer 无假设破坏；直调兜底保持旧系统身份。"""

    def test_record_and_list_verbatim(self, base_env):
        from agent_go.decision_log import list_decisions, record_decision
        record_decision(change="x", confirmer="approver:zhang.san", source="config put")
        record_decision(change="y", confirmer=f"token:{_hash8('sec')}", source="config put")
        record_decision(change="旧系统身份", confirmer="cli", source="router recommend")
        confirmers = [r["confirmer"] for r in list_decisions()]
        assert confirmers == ["cli", f"token:{_hash8('sec')}", "approver:zhang.san"]

    def test_put_config_field_direct_call_falls_back_web(self, base_env):
        """非请求上下文直调（库内/CLI 侧语义）：confirmer 回退旧值 "web"，不误记 cli。"""
        from agent_go.web_data import put_config_field
        put_config_field("goal", {})
        decisions = _decisions(base_env["dir"])
        assert decisions and decisions[-1]["confirmer"] == "web"

    def test_put_config_field_explicit_confirmer(self, base_env):
        from agent_go.web_data import put_config_field
        put_config_field("goal", {}, confirmer="operator:li.si")
        assert _decisions(base_env["dir"])[-1]["confirmer"] == "operator:li.si"


class TestAuditExportRoundTrip:
    """audit_export：actor / 细化 confirmer 经 json 与 csv 导出自然带出（零逻辑改动）。"""

    ROWS = {
        "web_audit.jsonl": [
            {"ts": "2026-10-27T00:00:00+00:00", "op": "tasks.run", "ok": True,
             "auth": _hash8("sec"), "actor": f"token:{_hash8('sec')}"},
            {"ts": "2026-10-27T00:01:00+00:00", "op": "kanban.create", "ok": True,
             "auth": "", "actor": "operator:zhang.san"},
        ],
        "decision_log.jsonl": [
            {"_event_type": "decision", "ts": "2026-10-27T00:02:00+00:00",
             "change": "config 字段修改: goal", "confirmer": f"token:{_hash8('sec')}",
             "source": "config put"},
            {"_event_type": "decision", "ts": "2026-10-27T00:03:00+00:00",
             "change": "旧决策", "confirmer": "web", "source": "config put"},
        ],
    }

    def test_json_export_carries_new_fields(self, base_env, tmp_path):
        from agent_go.audit_export import export_audit
        for name, rows in self.ROWS.items():
            (base_env["dir"] / name).write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8")
        manifest = export_audit(tmp_path / "out", base_dir=base_env["dir"])
        assert manifest["counts"]["web_audit"] == 2
        assert manifest["counts"]["decision_log"] == 2
        audits = json.loads(Path(manifest["files"]["web_audit"]).read_text())["records"]
        assert {r["actor"] for r in audits} == {f"token:{_hash8('sec')}", "operator:zhang.san"}
        decisions = json.loads(Path(manifest["files"]["decision_log"]).read_text())["records"]
        assert {r["confirmer"] for r in decisions} == {f"token:{_hash8('sec')}", "web"}

    def test_csv_export_carries_actor_column(self, base_env, tmp_path):
        from agent_go.audit_export import export_audit
        for name, rows in self.ROWS.items():
            (base_env["dir"] / name).write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                encoding="utf-8")
        manifest = export_audit(tmp_path / "out_csv", fmt="csv", base_dir=base_env["dir"])
        with open(manifest["files"]["web_audit"], encoding="utf-8") as f:
            header = f.readline().strip().split(",")
            rows = list(f)
        assert "actor" in header
        assert any("operator:zhang.san" in r for r in rows)
