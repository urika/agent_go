"""RBAC 身份与权限（ADR-016 ENT-1：身份与多用户）。

四角色权限模型（纯 stdlib，零网络依赖；本模块不 import 任何 HTTP/网络设施）：

| 角色 | 权限 |
|---|---|
| admin | 全部操作（含 config/profile/看板等管理面写操作） |
| operator | run / resume / cancel / clean / review 查看（触发/查看失败审查），不含终审 |
| approver | 三个例外点人闸门（confirm 计划确认 / review.decide 失败审查决策 / merge 终审）+ operator 权限 |
| viewer | 只读 GET |

身份解析两种模式（config `web.identity_mode`，默认 "token"）：
  - "token"：现状双 token 语义完全不变（web_handler 走原 _auth_role 路径，
    本模块的 token 分支仅供库内消费/测试对齐，见 resolve_identity）；
  - "trusted_header"：反向代理终结 SSO 后注入受信身份头（ADR-016 决策 1b），
    从 X-Trusted-User / X-Trusted-Role 读取身份与角色，缺失或角色非法一律拒绝。
    信任边界是部署前提（仅回环/内网 + 身份头只可能来自代理），代码层不假装能防直连伪造。

接入点：web_handler._auth_guard（trusted_header 模式按 can() 放行/拒绝）；
审计贯通（web_audit.actor / decision_log.confirmer 细化为 <role>:<identity>）由后续切片落账。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Mapping, Optional

__all__ = [
    "ACTIONS",
    "IDENTITY_MODES",
    "Identity",
    "ROLES",
    "ROLE_PERMISSIONS",
    "TRUSTED_ROLE_HEADER",
    "TRUSTED_USER_HEADER",
    "can",
    "identity_mode_of",
    "resolve_identity",
]

# 受信身份头（trusted_header 模式；代理层注入）
TRUSTED_USER_HEADER = "X-Trusted-User"
TRUSTED_ROLE_HEADER = "X-Trusted-Role"

ROLES = ("admin", "operator", "approver", "viewer")

IDENTITY_MODES = ("token", "trusted_header")

# 动作词汇（与 web 写端点一一映射，见 web_handler._rbac_action）：
#   read           只读 GET（观测面）
#   run/resume/cancel  任务生命周期（operator 面）
#   clean          清理（clean-old 批量 / 单任务 DELETE）
#   review.view    触发/查看失败审查（不含决策）
#   confirm        例外点：plan 计划确认（R5b 回执）
#   review.decide  例外点：失败审查决策（approve/reject/changes-requested）
#   merge          例外点：merge 终审（含 pr 交付面归 admin）
#   write          其余写操作兜底（config put / profile / kanban / notes / insight /
#                  blind-spot / pr），仅 admin
ACTIONS = (
    "read", "run", "resume", "cancel", "clean", "review.view",
    "confirm", "review.decide", "merge", "write",
)

# 权限矩阵：admin 显式取全集（新增 ACTIONS 未同步表时 ruff/测试的矩阵用例会暴露漂移）
ROLE_PERMISSIONS: dict[str, frozenset] = {
    "admin": frozenset(ACTIONS),
    "operator": frozenset({"read", "run", "resume", "cancel", "clean", "review.view"}),
    "approver": frozenset({"read", "run", "resume", "cancel", "clean", "review.view",
                           "confirm", "review.decide", "merge"}),
    "viewer": frozenset({"read"}),
}


@dataclass
class Identity:
    """解析后的请求身份。

    user:   受信用户名（trusted_header）或 token 指纹（token 模式，"token:<hash8>"）；
            无鉴权配置的开放模式为 "open"
    role:   admin / operator / approver / viewer
    mode:   token / trusted_header
    token_hash: token 模式下 sha256 前 8 位（留痕用，不含明文）
    """

    user: str = ""
    role: str = ""
    mode: str = "token"
    token_hash: str = ""


def _hash8(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]


def _get_header(headers: Any, name: str) -> str:
    """大小写不敏感取 header（兼容 email.message.Message 与普通 dict）。"""
    try:
        v = headers.get(name)
    except (AttributeError, TypeError):
        return ""
    if v is None:
        # dict 场景：键大小写不敏感重查一遍
        try:
            lower = {str(k).lower(): val for k, val in headers.items()}
            v = lower.get(name.lower())
        except (AttributeError, TypeError):
            return ""
    if v is None:
        return ""
    return v if isinstance(v, str) else str(v)


def _extract_token(headers: Any) -> str:
    """token 模式：Authorization: Bearer <t> 或 X-Api-Key: <t>（与 web_handler 现状一致）。"""
    auth = _get_header(headers, "Authorization")
    api_key = _get_header(headers, "X-Api-Key")
    return auth[7:] if auth.startswith("Bearer ") else (api_key or "")


def identity_mode_of(config: Optional[Mapping[str, Any]]) -> str:
    """从 config 读 web.identity_mode；缺省/非法值一律回退 "token"（默认关闭红线）。"""
    web: Mapping[str, Any] = {}
    if isinstance(config, Mapping):
        web = config.get("web") or {}
        if not isinstance(web, Mapping):
            web = {}
    mode = str(web.get("identity_mode") or "token")
    return mode if mode in IDENTITY_MODES else "token"


def resolve_identity(
    headers: Any,
    config: Optional[Mapping[str, Any]] = None,
    *,
    admin_token: str = "",
    viewer_token: str = "",
) -> Optional[Identity]:
    """解析请求身份；缺失/非法返回 None（调用方拒绝）。

    trusted_header：X-Trusted-User + X-Trusted-Role（角色须在 ROLES 内），任一缺失/非法 → None。
    token：现状双 token 语义——两端 token 均未配置 → 开放（Identity(user="open", role="admin")，
    与 web_handler._auth_role 的 "open" 分支对齐）；配置了则须精确匹配，否则 None（未认证）。
    """
    mode = identity_mode_of(config)
    if mode == "trusted_header":
        user = _get_header(headers, TRUSTED_USER_HEADER).strip()
        role = _get_header(headers, TRUSTED_ROLE_HEADER).strip()
        if not user or role not in ROLE_PERMISSIONS:
            return None
        return Identity(user=user, role=role, mode=mode)
    # token 模式（默认；web_handler 实际走原路径，此分支为库内等价实现）
    if not admin_token and not viewer_token:
        return Identity(user="open", role="admin", mode="token")
    token = _extract_token(headers)
    if not token:
        return None
    if admin_token and token == admin_token:
        return Identity(user=f"token:{_hash8(token)}", role="admin",
                        mode="token", token_hash=_hash8(token))
    if viewer_token and token == viewer_token:
        return Identity(user=f"token:{_hash8(token)}", role="viewer",
                        mode="token", token_hash=_hash8(token))
    return None


def can(identity: Optional[Identity], action: str) -> bool:
    """角色是否具备动作权限；identity 为 None / 未知角色 / 未知动作 → False。"""
    if identity is None:
        return False
    perms = ROLE_PERMISSIONS.get(identity.role)
    if perms is None or action not in ACTIONS:
        return False
    return action in perms
