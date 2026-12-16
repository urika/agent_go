"""Web 操作台交付证据只读端点测试（ADR-025 Spec-Anchored 交付门投影）。

GET /api/tasks/<task_id>/delivery-evidence：
  - 锚定任务（meta.spec_mode == "anchored"）→ 200，字段与 AnchorFacts 封闭结构对齐；
  - 非锚定任务 → 404 {"error": "not_anchored"}；
  - meta.json 缺失 / 坏 JSON / 任务目录不存在 → 404 {"error": "task_not_found"}。

不启动真实 HTTP 服务：直接构造 WebHandler 子类实例调用 do_GET 路由（跟随既有
test_web_kanban_orchestrate 的 _Fake(WebHandler) 形态）。
"""
import json
from pathlib import Path

import pytest

import agent_go.config as cfg
import agent_go.profiles as prof
import agent_go.web_server as ws
from agent_go.spec import canonical_snapshot_relpath, spec_bytes_hash


@pytest.fixture
def de_env(tmp_path: Path, monkeypatch) -> Path:
    adir = tmp_path / "agent_go"
    adir.mkdir()
    (adir / "config.json").write_text("{}", encoding="utf-8")
    for mod in (prof, cfg, ws):
        monkeypatch.setattr(mod, "AGENT_GO_DIR", adir)
    monkeypatch.setattr(prof, "CONFIG_PATH", adir / "config.json")
    monkeypatch.setattr(cfg, "CONFIG_PATH", adir / "config.json")
    return adir


def _call_get(path: str) -> tuple[int, dict]:
    """直接调用 WebHandler.do_GET，不启动 HTTP 服务。"""
    from agent_go.web_handler import WebHandler

    class _Fake(WebHandler):
        def __init__(self, req_path: str):
            self.path = req_path
            self.command = "GET"
            self.headers = {}
            self.status: int = 0
            self.payload: dict = {}

        def _auth_guard(self, query: str = "", required: str = "read") -> bool:
            return True

        def _reply_json(self, code: int, payload, extra_headers=None) -> None:
            self.status = code
            self.payload = payload

        def _reply_html(self, body: str) -> None:  # pragma: no cover - 本测试不触达
            self.status = 200

    fake = _Fake(path)
    fake.do_GET()
    return fake.status, fake.payload


def _write_snapshot(task_dir: Path, spec_text: str) -> tuple[str, str]:
    """写入符合 load_spec_snapshot 校验的规范快照，返回 (spec_hash, spec_snapshot)。"""
    data = spec_text.encode("utf-8")
    spec_hash = spec_bytes_hash(data)
    relpath = canonical_snapshot_relpath(spec_hash)
    dest = task_dir / relpath
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return spec_hash, relpath


_MIN_SPEC = """# 任务规格

## 5. 验收标准

- [ ] AC-001 测试通过: `pytest -q`
"""


def _mk_anchored_task(adir: Path, task_id: str) -> Path:
    td = adir / task_id
    td.mkdir(parents=True)
    spec_hash, relpath = _write_snapshot(td, _MIN_SPEC)
    (td / "meta.json").write_text(json.dumps({
        "task_id": task_id, "task": "锚定任务", "status": "EXECUTING",
        "status_schema_version": 1, "repo": "/tmp/repo",
        "spec_mode": "anchored",
        "spec_hash": spec_hash,
        "spec_snapshot": relpath,
        "traceability": {"status": "complete"},
        "subtasks": [], "results": [],
    }), encoding="utf-8")
    return td


def _mk_plain_task(adir: Path, task_id: str, spec_mode: str = "off") -> Path:
    td = adir / task_id
    td.mkdir(parents=True)
    (td / "meta.json").write_text(json.dumps({
        "task_id": task_id, "task": "普通任务", "status": "EXECUTING",
        "status_schema_version": 1, "repo": "/tmp/repo",
        "spec_mode": spec_mode, "subtasks": [], "results": [],
    }), encoding="utf-8")
    return td


TID_ANCHORED = "task-20261214-100000-111-aaaa"
TID_PLAIN = "task-20261214-100000-222-bbbb"
TID_BROKEN = "task-20261214-100000-333-cccc"
TID_MISSING_META = "task-20261214-100000-444-dddd"


class TestDeliveryEvidence:
    def test_anchored_200_with_gate_fields(self, de_env):
        _mk_anchored_task(de_env, TID_ANCHORED)
        code, d = _call_get(f"/api/tasks/{TID_ANCHORED}/delivery-evidence")
        assert code == 200
        expected_keys = {
            "spec_mode", "spec_hash", "snapshot_ok", "ac_declarations",
            "ac_evidence", "scope_status", "scope_changed_paths",
            "delivery_evidence_status", "delivery_evidence", "trace_status",
            "gate_ok", "gate_failures",
        }
        assert expected_keys <= set(d)
        assert d["spec_mode"] == "anchored"
        assert d["snapshot_ok"] is True
        assert d["ac_declarations"] == 1
        assert d["ac_evidence"] == 0
        assert d["scope_status"] == "unknown"
        assert d["scope_changed_paths"] == 0
        assert d["delivery_evidence_status"] == "missing"
        assert d["delivery_evidence"] is None
        assert d["trace_status"] == "complete"
        assert isinstance(d["gate_ok"], bool)
        assert isinstance(d["gate_failures"], list)

    def test_anchored_gate_failures_include_unproven_ac(self, de_env):
        _mk_anchored_task(de_env, TID_ANCHORED)
        code, d = _call_get(f"/api/tasks/{TID_ANCHORED}/delivery-evidence")
        assert code == 200
        assert d["gate_ok"] is False
        assert any("ac_unproven:AC-001" in r for r in d["gate_failures"])
        assert any(r.startswith("scope_") for r in d["gate_failures"])

    def test_non_anchored_404_not_anchored(self, de_env):
        _mk_plain_task(de_env, TID_PLAIN, spec_mode="off")
        code, d = _call_get(f"/api/tasks/{TID_PLAIN}/delivery-evidence")
        assert code == 404
        assert d == {"error": "not_anchored"}

    def test_broken_meta_json_404_task_not_found(self, de_env):
        td = de_env / TID_BROKEN
        td.mkdir(parents=True)
        (td / "meta.json").write_text("{not valid json", encoding="utf-8")
        code, d = _call_get(f"/api/tasks/{TID_BROKEN}/delivery-evidence")
        assert code == 404
        assert d == {"error": "task_not_found"}

    def test_missing_meta_404_task_not_found(self, de_env):
        td = de_env / TID_MISSING_META
        td.mkdir(parents=True)
        code, d = _call_get(f"/api/tasks/{TID_MISSING_META}/delivery-evidence")
        assert code == 404
        assert d == {"error": "task_not_found"}

    def test_unknown_task_404_task_not_found(self, de_env):
        code, d = _call_get("/api/tasks/task-20261214-100000-999-eeee/delivery-evidence")
        assert code == 404
        assert d == {"error": "task_not_found"}

    def test_invalid_task_id_404(self, de_env):
        # 路径穿越形态在路由层被拒（unquote 后段数不符），同样 404 不泄漏数据
        code, d = _call_get("/api/tasks/..%2Fetc/delivery-evidence")
        assert code == 404
        assert "error" in d
