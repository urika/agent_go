"""rbac 模块测试（ADR-016 ENT-1）：角色权限矩阵 / trusted_header 三态 / token 模式不变。

Handler 层（web_handler 鉴权守卫接入 identity_mode）用真实短生命周期 HTTP 服务验证：
trusted_header 按 ROLE_PERMISSIONS 放行/拒绝（401/403），token 模式行为与历史一致。
"""
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Generator

import pytest

from agent_go.rbac import (
    ACTIONS,
    ROLES,
    ROLE_PERMISSIONS,
    Identity,
    can,
    identity_mode_of,
    resolve_identity,
)

# ── 期望矩阵（与任务规格一致：admin=全部；operator=run/resume/cancel/clean/review 查看；
#    approver=例外点 confirm/review.decide/merge + operator 权限；viewer=只读 read）──
EXPECTED = {
    "admin": {"read", "run", "resume", "cancel", "clean", "review.view",
              "confirm", "review.decide", "merge", "write"},
    "operator": {"read", "run", "resume", "cancel", "clean", "review.view"},
    "approver": {"read", "run", "resume", "cancel", "clean", "review.view",
                 "confirm", "review.decide", "merge"},
    "viewer": {"read"},
}


class TestRoleMatrix:
    def test_roles_and_actions_vocabulary(self):
        assert ROLES == ("admin", "operator", "approver", "viewer")
        for action in ("read", "run", "resume", "cancel", "clean", "review.view",
                       "confirm", "review.decide", "merge", "write"):
            assert action in ACTIONS

    def test_matrix_matches_spec(self):
        for role, expected in EXPECTED.items():
            assert set(ROLE_PERMISSIONS[role]) == expected, role

    def test_admin_has_all_actions(self):
        assert ROLE_PERMISSIONS["admin"] == frozenset(ACTIONS)

    @pytest.mark.parametrize("role", ROLES)
    @pytest.mark.parametrize("action", ACTIONS)
    def test_can_matrix(self, role, action):
        identity = Identity(user="u", role=role, mode="trusted_header")
        assert can(identity, action) == (action in EXPECTED[role])

    def test_can_denies_degenerate(self):
        assert can(None, "read") is False
        assert can(Identity(user="u", role="root"), "read") is False      # 未知角色
        assert can(Identity(user="u", role="admin"), "rm-rf") is False    # 未知动作
        assert can(Identity(user="u", role=""), "read") is False


class TestIdentityMode:
    def test_default_is_token(self):
        assert identity_mode_of(None) == "token"
        assert identity_mode_of({}) == "token"
        assert identity_mode_of({"web": {}}) == "token"

    def test_trusted_header(self):
        assert identity_mode_of({"web": {"identity_mode": "trusted_header"}}) == "trusted_header"

    def test_illegal_value_falls_back_token(self):
        assert identity_mode_of({"web": {"identity_mode": "oidc"}}) == "token"
        assert identity_mode_of({"web": {"identity_mode": ""}}) == "token"
        assert identity_mode_of({"web": None}) == "token"


class TestResolveTrustedHeader:
    """trusted_header 三态：合法 / 缺失 / 非法。"""

    CFG = {"web": {"identity_mode": "trusted_header"}}

    def test_valid_identity(self):
        identity = resolve_identity(
            {"X-Trusted-User": "zhang.san", "X-Trusted-Role": "approver"}, self.CFG)
        assert identity == Identity(user="zhang.san", role="approver", mode="trusted_header")
        assert can(identity, "confirm") and can(identity, "run")

    @pytest.mark.parametrize("role", ROLES)
    def test_all_roles_accepted(self, role):
        identity = resolve_identity(
            {"X-Trusted-User": "u1", "X-Trusted-Role": role}, self.CFG)
        assert identity is not None and identity.role == role

    def test_missing_user_rejected(self):
        assert resolve_identity({"X-Trusted-Role": "admin"}, self.CFG) is None

    def test_missing_role_rejected(self):
        assert resolve_identity({"X-Trusted-User": "zhang.san"}, self.CFG) is None

    def test_empty_headers_rejected(self):
        assert resolve_identity({}, self.CFG) is None

    def test_illegal_role_rejected(self):
        assert resolve_identity(
            {"X-Trusted-User": "u", "X-Trusted-Role": "root"}, self.CFG) is None
        assert resolve_identity(
            {"X-Trusted-User": "u", "X-Trusted-Role": "Admin"}, self.CFG) is None  # 大小写敏感
        assert resolve_identity(
            {"X-Trusted-User": "u", "X-Trusted-Role": ""}, self.CFG) is None

    def test_blank_user_rejected(self):
        assert resolve_identity(
            {"X-Trusted-User": "   ", "X-Trusted-Role": "viewer"}, self.CFG) is None

    def test_header_keys_case_insensitive_for_plain_dict(self):
        identity = resolve_identity(
            {"x-trusted-user": "li.si", "x-trusted-role": "viewer"}, self.CFG)
        assert identity is not None and identity.user == "li.si"


class TestResolveTokenMode:
    """token 模式：双 token 现状语义（web_handler 走原路径，此处校验库内等价实现）。"""

    def test_admin_token(self):
        identity = resolve_identity(
            {"Authorization": "Bearer sec"}, None, admin_token="sec", viewer_token="v")
        assert identity is not None and identity.role == "admin"
        assert identity.user.startswith("token:") and identity.token_hash

    def test_viewer_token_via_api_key_header(self):
        identity = resolve_identity(
            {"X-Api-Key": "v"}, None, admin_token="sec", viewer_token="v")
        assert identity is not None and identity.role == "viewer"

    def test_wrong_token_unauthenticated(self):
        assert resolve_identity(
            {"Authorization": "Bearer bad"}, None, admin_token="sec", viewer_token="v") is None

    def test_no_token_unauthenticated(self):
        assert resolve_identity({}, None, admin_token="sec", viewer_token="v") is None

    def test_no_tokens_configured_is_open_admin(self):
        identity = resolve_identity({}, None)
        assert identity == Identity(user="open", role="admin", mode="token")

    def test_headers_ignored_in_token_mode(self):
        """token 模式忽略受信身份头（防代理缺失时身份头直连伪造绕过）。"""
        identity = resolve_identity(
            {"X-Trusted-User": "attacker", "X-Trusted-Role": "admin"}, None,
            admin_token="sec", viewer_token="v")
        assert identity is None


# ── Handler 层：鉴权守卫接入 identity_mode ────────────────────────────────


@pytest.fixture
def base_env(tmp_path: Path, monkeypatch) -> Generator[dict, None, None]:
    """空任务数据目录 + 默认 config（token 模式），返回 server 启动工厂。"""
    import agent_go.web_server as ws
    from http.server import ThreadingHTTPServer

    agent_go_dir = tmp_path / "agent_go_data"
    agent_go_dir.mkdir(parents=True)
    monkeypatch.setattr(ws, "AGENT_GO_DIR", agent_go_dir)
    monkeypatch.setattr("agent_go.config.AGENT_GO_DIR", agent_go_dir)

    def _serve(**server_attrs) -> tuple[ThreadingHTTPServer, str]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), ws.WebHandler)
        for k, v in server_attrs.items():
            setattr(server, k, v)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        return server, base

    yield {"serve": _serve, "dir": agent_go_dir}


def _request(base: str, path: str, method: str = "GET", headers: dict = None,
             body: bytes = b"{}"):
    req = urllib.request.Request(base + path, data=body if method != "GET" else None,
                                 method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _trusted(role: str, user: str = "u1") -> dict:
    return {"X-Trusted-User": user, "X-Trusted-Role": role}


class TestHandlerTrustedHeaderMode:
    def test_get_requires_identity_headers(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        try:
            status, payload = _request(base, "/api/tasks")
            assert status == 401
            assert "X-Trusted-User" in payload["error"]
        finally:
            server.shutdown()
            server.server_close()

    def test_viewer_get_ok_write_forbidden(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        try:
            assert _request(base, "/api/tasks", headers=_trusted("viewer"))[0] == 200
            status, payload = _request(base, "/api/tasks/run", method="POST",
                                       headers=_trusted("viewer"))
            assert status == 403
            assert "viewer" in payload["error"]
        finally:
            server.shutdown()
            server.server_close()

    def test_operator_lifecycle_ops_pass_guard(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        h = _trusted("operator")
        try:
            # run 过守卫后进入业务校验（repo 为空 → 400），证明非 401/403
            assert _request(base, "/api/tasks/run", method="POST", headers=h)[0] == 400
            # resume/cancel 过守卫后任务不存在 → 404
            assert _request(base, "/api/tasks/task-20260101-000000/resume",
                            method="POST", headers=h)[0] == 404
            assert _request(base, "/api/tasks/task-20260101-000000/cancel",
                            method="POST", headers=h)[0] == 404
            # clean-old 过守卫后缺二次确认 → 400
            assert _request(base, "/api/tasks/clean-old", method="POST", headers=h)[0] == 400
            # DELETE 单任务清理 → 404（id 不存在）
            assert _request(base, "/api/tasks/task-20260101-000000",
                            method="DELETE", headers=h)[0] == 404
        finally:
            server.shutdown()
            server.server_close()

    def test_operator_cannot_decide_exception_points(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        h = _trusted("operator")
        try:
            assert _request(base, "/api/tasks/task-20260101-000000/confirm",
                            method="POST", headers=h)[0] == 403
            assert _request(base, "/api/tasks/task-20260101-000000/review/decision",
                            method="POST", headers=h)[0] == 403
            assert _request(base, "/api/tasks/task-20260101-000000/merge",
                            method="POST", headers=h)[0] == 403
        finally:
            server.shutdown()
            server.server_close()

    def test_operator_cannot_use_admin_write_plane(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        h = _trusted("operator")
        try:
            # 看板/config 属 admin 写面
            assert _request(base, "/api/kanban/cards", method="POST", headers=h)[0] == 403
            assert _request(base, "/api/config", method="PUT", headers=h)[0] == 403
        finally:
            server.shutdown()
            server.server_close()

    def test_approver_exception_points_pass_guard(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        h = _trusted("approver", "zhang.san")
        try:
            # confirm 过守卫（approver 有 confirm 权限）→ 任务不存在 404
            assert _request(base, "/api/tasks/task-20260101-000000/confirm",
                            method="POST", headers=h)[0] == 404
            # review 触发（review.view）→ 404；review 决策（review.decide）→ 404
            assert _request(base, "/api/tasks/task-20260101-000000/review",
                            method="POST", headers=h)[0] == 404
            assert _request(base, "/api/tasks/task-20260101-000000/review/decision",
                            method="POST", headers=h)[0] == 404
            # merge 终审 → 404
            assert _request(base, "/api/tasks/task-20260101-000000/merge",
                            method="POST", headers=h)[0] == 404
            # approver 兼 operator 权限：run 过守卫 → 400
            assert _request(base, "/api/tasks/run", method="POST", headers=h)[0] == 400
        finally:
            server.shutdown()
            server.server_close()

    def test_approver_cannot_use_admin_write_plane(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        try:
            assert _request(base, "/api/kanban/cards", method="POST",
                            headers=_trusted("approver"))[0] == 403
        finally:
            server.shutdown()
            server.server_close()

    def test_admin_role_full_access(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        h = _trusted("admin")
        try:
            assert _request(base, "/api/tasks", headers=h)[0] == 200
            # 管理写面过守卫 → 业务校验（title 缺失 400），非 401/403
            assert _request(base, "/api/kanban/cards", method="POST", headers=h)[0] == 400
            assert _request(base, "/api/tasks/run", method="POST", headers=h)[0] == 400
        finally:
            server.shutdown()
            server.server_close()

    def test_illegal_role_rejected_401(self, base_env):
        server, base = base_env["serve"](identity_mode="trusted_header")
        try:
            assert _request(base, "/api/tasks",
                            headers=_trusted("root"))[0] == 401
        finally:
            server.shutdown()
            server.server_close()


class TestHandlerTokenModeUnchanged:
    """回归红线：未启用 trusted_header（默认 token 模式）时行为与历史完全一致。"""

    def test_dual_token_behavior(self, base_env):
        server, base = base_env["serve"](admin_token="sec", viewer_token="view")
        try:
            # 无 token → 401；错 token → 401
            assert _request(base, "/api/tasks")[0] == 401
            assert _request(base, "/api/tasks?token=bad")[0] == 401
            # viewer 只读 GET 200；写操作 403（历史文案语义）
            status, payload = _request(base, "/api/tasks", headers={"Authorization": "Bearer view"})
            assert status == 200
            status, payload = _request(base, "/api/tasks/run", method="POST",
                                       headers={"Authorization": "Bearer view"})
            assert status == 403
            assert "viewer" in payload["error"]
            # admin 全操作：GET 200 / 写过守卫（业务 400）
            assert _request(base, "/api/tasks", headers={"Authorization": "Bearer sec"})[0] == 200
            assert _request(base, "/api/tasks/run", method="POST",
                            headers={"Authorization": "Bearer sec"})[0] == 400
            # 受信身份头在 token 模式下完全无效
            assert _request(base, "/api/tasks",
                            headers=_trusted("admin"))[0] == 401
        finally:
            server.shutdown()
            server.server_close()

    def test_open_when_no_tokens(self, base_env):
        server, base = base_env["serve"]()
        try:
            assert _request(base, "/api/tasks")[0] == 200
        finally:
            server.shutdown()
            server.server_close()
