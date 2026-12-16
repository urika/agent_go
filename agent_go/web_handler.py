"""Web 操作台传输层：HTTP 路由、鉴权（admin/viewer 多角色）、SSE 实时推送。

拆分自 web_server.py（ISSUE-55）。WebHandler 组合 web_ops.WebOpsMixin
（写处置，含 web_kanban.WebKanbanMixin 看板写端点）与
BaseHTTPRequestHandler：自身保留鉴权守卫、响应工具、GET 观测路由与
SSE 事件流；数据组装在 web_data.py，前端模板在 web_frontend.py。
"""
from __future__ import annotations

import json
import logging
import re
import time
from http.server import BaseHTTPRequestHandler
from typing import Any, Optional
from urllib.parse import unquote, urlparse

from . import kanban
from .rbac import can, resolve_identity
from .web_data import (
    _extract_subtask_log,
    _list_task_dirs,
    _root,
    _task_dir,
    _task_status_of,
    api_assessment,
    api_audit,
    api_baseline,
    api_bench_batches,
    api_bench_result_files,
    api_bench_results,
    api_bench_review,
    api_catalog,
    api_config,
    api_config_diff,
    api_cost,
    api_cross_judge,
    api_decisions,
    api_delivery_diff,
    api_deviation,
    api_health,
    api_insight_report,
    api_insights,
    api_knowledge,
    api_local_tco,
    api_merge_preview,
    api_metering,
    api_models,
    api_notes,
    api_overview,
    api_plan,
    api_profiles,
    api_proxy_policies,
    api_replay,
    api_storage,
    api_subtask_detail,
    api_task,
    api_task_acceptance,
    api_task_file,
    api_task_report,
    api_task_review,
    api_tasks,
    api_task_registry,
    api_trajectory,
    api_worktree_diff,
    api_worktrees,
)
from .web_frontend import _SPA_HTML
from .web_kanban import api_kanban, build_deps_graph
from .web_ops import WebOpsMixin

logger = logging.getLogger(__name__)


class WebHandler(WebOpsMixin, BaseHTTPRequestHandler):
    """只读观察 API handler。"""

    protocol_version = "HTTP/1.1"
    server_version = "agent_go-web/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass  # 静默 access log

    # ── 鉴权 ─────────────────────────────────────────────────

    def _auth_role(self, query: str = "") -> str:
        """请求角色：admin / viewer / open（无鉴权配置，全开放）/ ""（未认证）。

        P1.2 多用户角色：--admin-token（或兼容 --token）全部操作；--viewer-token 只读。
        """
        admin = getattr(self.server, "admin_token", None) or ""
        viewer = getattr(self.server, "viewer_token", None) or ""
        if not admin and not viewer:
            return "open"  # 未配置任何 token → 向后兼容（全开放）
        auth = self.headers.get("Authorization", "")
        api_key = self.headers.get("X-Api-Key", "")
        token = auth[7:] if auth.startswith("Bearer ") else (api_key or "")
        # EventSource 无法自定义请求头，允许 ?token= query 传递（仅 SSE 等场景）
        if not token:
            for pair in query.split("&"):
                if pair.startswith("token="):
                    token = unquote(pair[6:])
        if admin and token == admin:
            return "admin"
        if viewer and token == viewer:
            return "viewer"
        return ""

    def _auth_ok(self, query: str = "") -> bool:
        return self._auth_role(query) != ""

    def _auth_guard(self, query: str = "", required: str = "read") -> bool:
        """鉴权守卫。required=read：admin/viewer 均可；required=admin：仅 admin（写操作）。

        401 = 未认证（无有效 token）；403 = 认证但角色权限不足（viewer 访问写操作）。

        ADR-016 ENT-1：identity_mode=trusted_header 时改走 RBAC（rbac.ROLE_PERMISSIONS）
        放行/拒绝；token 模式（默认）行为与历史完全一致（回归红线，不改此分支）。
        """
        if self._identity_mode() == "trusted_header":
            return self._auth_guard_trusted_header(required)
        role = self._auth_role(query)
        if role == "open":
            if required == "admin" and self._orca_write_lock():
                self._reply_json(403, {"error": "forbidden: Orca 整合已启用，写操作必须带 admin token"
                                                "（agent_go web --admin-token <token>）；只读不受影响"})
                return False
            return True
        if role == "":
            self._reply_json(401, {"error": "unauthorized"})
            return False
        if required == "admin" and role != "admin":
            self._reply_json(403, {"error": "forbidden: viewer 角色无写操作权限"})
            return False
        return True

    def _orca_write_lock(self) -> bool:
        """出站或入站任一开启时，没配 token 的开放模式不再放行写操作（ADR-027 D4 第三道闸）。

        整合默认全关，开放模式与整合前完全一致。配置按文件 mtime 缓存；读不到按未启用处理。
        """
        try:
            root = _root()
            sig: Any = ("mtime", str(root.CONFIG_PATH), root.CONFIG_PATH.stat().st_mtime_ns)
        except (OSError, AttributeError):
            sig = ("none",)
        cache = WebHandler._orca_lock_cache
        if cache.get("sig") != sig:
            locked = False
            try:
                from .orca_bridge import integration_enabled
                locked = integration_enabled(_root().load_config())
            except Exception as exc:  # noqa: BLE001 — 配置读取失败不阻断服务，按未启用处理
                logger.warning("[orca] 读取整合开关失败（按未启用处理）: %s", exc)
            cache.update(sig=sig, on=locked)
        return bool(cache.get("on"))

    # ── ADR-016 ENT-1：trusted_header 模式 RBAC 守卫 ─────────

    # identity_mode 读取缓存（按 config 文件 mtime 失效；server.identity_mode 属性优先）
    _identity_mode_cache: dict = {"sig": None, "mode": "token"}
    _orca_lock_cache: dict = {"sig": None, "on": False}

    def _identity_mode(self) -> str:
        """身份模式解析：server.identity_mode 属性（测试/部署注入）> config web.identity_mode。

        缺省/非法值一律 "token"（默认关闭红线）；读取失败回退 "token"。
        """
        override = getattr(self.server, "identity_mode", "")
        if override:
            return str(override)
        root = _root()
        sig: Any = None
        try:
            sig = ("mtime", root.CONFIG_PATH.stat().st_mtime_ns)
        except (OSError, AttributeError):
            sig = ("none",)
        cache = WebHandler._identity_mode_cache
        if cache.get("sig") == sig:
            return str(cache.get("mode") or "token")
        mode = "token"
        try:
            web = (root.load_config().get("web") or {})
            if isinstance(web, dict):
                raw = str(web.get("identity_mode") or "token")
                if raw in ("token", "trusted_header"):
                    mode = raw
        except Exception as exc:  # pragma: no cover - 配置读取失败不阻断服务
            logger.warning("[identity] 读取 web.identity_mode 失败（回退 token）: %s", exc)
        cache.update(sig=sig, mode=mode)
        return mode

    def _auth_guard_trusted_header(self, required: str) -> bool:
        """trusted_header 模式守卫：受信身份头解析 + ROLE_PERMISSIONS 判权。

        401 = 身份头缺失/非法（X-Trusted-User / X-Trusted-Role）；
        403 = 身份合法但角色无该动作权限。
        """
        identity = resolve_identity(self.headers, {"web": {"identity_mode": "trusted_header"}})
        if identity is None:
            self._reply_json(
                401, {"error": "unauthorized: 受信身份头缺失或非法"
                              "（需代理注入 X-Trusted-User / X-Trusted-Role）"})
            return False
        action = self._rbac_action(required)
        if not can(identity, action):
            self._reply_json(403, {"error": f"forbidden: 角色 {identity.role} 无 {action} 权限"})
            return False
        return True

    def _rbac_action(self, required: str) -> str:
        """HTTP 方法 + 路径 → RBAC 动作（映射按 rbac.ROLE_PERMISSIONS 词汇）。

        required != admin 为只读 GET → "read"（四角色均可）；写操作按端点细分，
        未列举的写端点（config/profile/kanban/notes/insight/blind-spot/pr）兜底 "write"（仅 admin）。
        """
        if required != "admin":
            return "read"
        path = unquote(urlparse(self.path).path)
        parts = [p for p in path.split("/") if p]
        method = (getattr(self, "command", "") or "").upper()
        if method == "DELETE" and len(parts) == 3 and parts[1] == "tasks":
            return "clean"          # DELETE /api/tasks/<id> 单任务清理
        if len(parts) == 3 and parts[1] == "tasks" and parts[2] == "clean-old":
            return "clean"
        if len(parts) == 3 and parts[1] == "tasks" and parts[2] == "run":
            return "run"
        if len(parts) == 4 and parts[1] == "tasks":
            if parts[3] == "resume":
                return "resume"
            if parts[3] == "cancel":
                return "cancel"
            if parts[3] == "review":
                return "review.view"   # 触发/查看失败审查（决策端点在下行）
            if parts[3] == "confirm":
                return "confirm"       # 例外点：plan 计划确认
            if parts[3] == "merge":
                return "merge"         # 例外点：merge 终审
        if (len(parts) == 5 and parts[1] == "tasks" and parts[3] == "review"
                and parts[4] == "decision"):
            return "review.decide"     # 例外点：失败审查决策
        # ADR-026 §6.2 决策 3：编排复用 run 权限（否则落到兜底 write，operator 无法编排）；
        # 模式 B（--auto-merge）的 merge 权限在 _op_kanban_orchestrate 内二次校验。
        if len(parts) == 3 and parts[1] == "kanban" and parts[2] == "orchestrate":
            return "run"
        return "write"

    def _request_actor(self, query: str = "") -> str:
        """当前请求操作者身份（ADR-016 决策 3 → web_audit.actor / decision_log.confirmer）。

        trusted_header 模式：<role>:<identity>（rbac.resolve_identity 结果）；
        token 模式：token:<hash8>（呈现 token 的 sha256 前 8 位，含 ?token= 查询串
        兜底，与 _auth_role 的 SSE 兼容同源）；未配置任何 token 的开放模式为 "open"
        （rbac 语义，与 _op_confirm 的 web:open 同口径）；解析失败（写请求理论上已被
        _auth_guard 拦截，此处防御）回退 "cli"。
        """
        from .web_data import actor_of_token
        admin = getattr(self.server, "admin_token", None) or ""
        viewer = getattr(self.server, "viewer_token", None) or ""
        identity = resolve_identity(
            self.headers, {"web": {"identity_mode": self._identity_mode()}},
            admin_token=admin, viewer_token=viewer)
        if identity is not None:
            if identity.mode == "trusted_header":
                return f"{identity.role}:{identity.user}"
            return identity.user  # token:<hash8> / open
        token = ""
        for pair in query.split("&"):
            if pair.startswith("token="):
                token = unquote(pair[6:])
        if token and ((admin and token == admin) or (viewer and token == viewer)):
            return actor_of_token(token)
        return "cli"

    # ── 工具 ─────────────────────────────────────────────────

    def _reply(self, code: int, content_type: str, body: bytes,
               extra_headers: Optional[dict] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _reply_json(self, code: int, payload: Any,
                    extra_headers: Optional[dict] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._reply(code, "application/json; charset=utf-8", body, extra_headers)

    def _reply_html(self, body: str) -> None:
        self._reply(200, "text/html; charset=utf-8", body.encode("utf-8"))

    # ── 路由 ─────────────────────────────────────────────────

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if path in ("/", "/index.html"):
            self._reply_html(_SPA_HTML)
            return
        if path == "/health":
            self._reply_json(200, {"status": "ok", "server": "agent_go-web"})
            return
        if path.startswith("/api/"):
            if not self._auth_guard(parsed.query, required="read"):
                return
            self._route_api(path, parsed.query)
            return
        self._reply_json(404, {"error": f"not found: {path}"})

    def _route_api(self, path: str, query: str) -> None:
        parts = [p for p in path.split("/") if p]
        # parts[0] == "api"
        try:
            if len(parts) == 2 and parts[1] == "tasks":
                self._reply_json(200, {"tasks": api_tasks()})
                return
            if len(parts) == 2 and parts[1] == "archive":
                # 历史归档任务（无 status_schema_version），状态归一化展示
                self._reply_json(200, {"tasks": api_tasks(include_legacy=True)})
                return
            if len(parts) == 3 and parts[1] == "tasks":
                data = api_task(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "metering":
                data = api_metering(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "replay":
                data = api_replay(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "plan":
                data = api_plan(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 5 and parts[1] == "tasks" and parts[4] == "detail":
                data = api_subtask_detail(parts[2], parts[3])
                if data is None:
                    self._reply_json(404, {"error": "subtask not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 5 and parts[1] == "tasks" and parts[4] == "log":
                data_log = _extract_subtask_log(parts[2], parts[3])
                self._reply_json(200, {"lines": data_log})
                return
            # ── 排障页（trajectory / worktree 现场；404 仅当 task 不存在）──
            if len(parts) == 5 and parts[1] == "tasks" and parts[4] == "trajectory":
                _attempt = next((p[8:] for p in query.split("&")
                                 if p.startswith("attempt=")), "")
                data = api_trajectory(parts[2], parts[3],
                                      attempt=int(_attempt) if _attempt.isdigit() else 0)
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 5 and parts[1] == "tasks" and parts[4] == "worktree-diff":
                data = api_worktree_diff(parts[2], parts[3])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            # ── ADR-025 交付证据只读投影（锚定任务；viewer 可读）──
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "delivery-evidence":
                from .web_ops import api_delivery_evidence
                data, err = api_delivery_evidence(parts[2])
                if err is not None:
                    self._reply_json(404, {"error": err})
                else:
                    self._reply_json(200, data)
                return
            # ── Bench 页配套（交付 diff / 产物文本；404 仅当 task 不存在）──
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "delivery-diff":
                data = api_delivery_diff(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 5 and parts[1] == "tasks" and parts[4] == "file":
                name = next((unquote(p[5:]) for p in query.split("&")
                             if p.startswith("name=")), "")
                if not name:
                    self._reply_json(400, {"error": "缺少 name 参数"})
                    return
                data = api_task_file(parts[2], parts[3], name)
                if data is None:
                    self._reply_json(404, {"error": "file not found"})
                else:
                    self._reply_json(200, data)
                return
            # ── 审批/交付数据（M2/R9-R10）──
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "review":
                data = api_task_review(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "report":
                fmt = next((unquote(p[7:]) for p in query.split("&")
                            if p.startswith("format=")), "html")
                if fmt not in ("md", "html"):
                    self._reply_json(400, {"error": "format 须为 md/html"})
                    return
                data = api_task_report(parts[2], fmt)
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                elif not data.get("ok"):
                    self._reply_json(500, {"error": data.get("error", "报告生成失败")})
                else:
                    content = data["content"]
                    ctype = "text/html; charset=utf-8" if fmt == "html" else "text/markdown; charset=utf-8"
                    self._reply(200, ctype, content.encode("utf-8"))
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "merge-preview":
                data = api_merge_preview(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            # ── 全局视图（P0-2）──
            if len(parts) == 2 and parts[1] == "overview":
                self._reply_json(200, api_overview())
                return
            if len(parts) == 2 and parts[1] == "cost":
                self._reply_json(200, api_cost())
                return
            if len(parts) == 2 and parts[1] == "models":
                self._reply_json(200, api_models())
                return
            # ── 数据对象黑洞（P1）──
            if len(parts) == 3 and parts[1] == "assessment":
                data = api_assessment(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 2 and parts[1] == "cross-judge":
                self._reply_json(200, api_cross_judge())
                return
            if len(parts) == 2 and parts[1] == "bench-results":
                self._reply_json(200, api_bench_results())
                return
            if len(parts) == 2 and parts[1] == "baseline":
                self._reply_json(200, api_baseline())
                return
            # ── 配置查看（P2-1）──
            if len(parts) == 2 and parts[1] == "config":
                self._reply_json(200, api_config())
                return
            # ── 磁盘运维（P2-2）──
            if len(parts) == 2 and parts[1] == "storage":
                self._reply_json(200, api_storage())
                return
            # ── 看板（Kanban）──
            if len(parts) == 2 and parts[1] == "kanban":
                # ?archived=1 → 归档视图（含已归档卡片，供取消归档）
                include_archived = "archived" in query
                # 惰性状态回流：打开看板即修正卡片状态（覆盖 CLI resume/孤儿进程/web 重启
                # 等所有完成路径，不依赖 task_runner on_exit 托管句柄）
                try:
                    moved = kanban.reconcile_cards(_task_status_of)
                    if moved:
                        logger.info("[kanban] 惰性回流修正 %d 张卡片状态", len(moved))
                except Exception as _re:
                    logger.warning("[kanban] 惰性回流失败（不影响读取）: %s", _re)
                self._reply_json(200, api_kanban(include_archived=include_archived))
                return
            if len(parts) == 3 and parts[1] == "kanban" and parts[2] == "classification-stats":
                self._reply_json(200, kanban.classification_stats())
                return
            if len(parts) == 3 and parts[1] == "kanban" and parts[2] == "cost-quality":
                self._reply_json(200, kanban.cost_quality_analysis())
                return
            if len(parts) == 3 and parts[1] == "kanban" and parts[2] == "deps-graph":
                # ?stage=xxx 过滤阶段（缺省 None=全板）；纯读，viewer 可读
                stage = next((unquote(p[6:]) for p in query.split("&")
                              if p.startswith("stage=")), None)
                self._reply_json(200, build_deps_graph(stage))
                return
            # ── 配置中心 + 健康检查（M1/R3-R4）──
            if len(parts) == 2 and parts[1] == "profiles":
                self._reply_json(200, api_profiles())
                return
            if len(parts) == 2 and parts[1] == "health":
                self._reply_json(200, api_health())
                return
            # ── M3 观测端点（R12/R13/R15/R17）──
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "deviation":
                data = api_deviation(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 2 and parts[1] == "local-tco":
                self._reply_json(200, api_local_tco())
                return
            if len(parts) == 2 and parts[1] == "audit":
                self._reply_json(200, api_audit())
                return
            # ── M6.3 洞察与决策 ──
            if len(parts) == 2 and parts[1] == "decisions":
                self._reply_json(200, api_decisions())
                return
            if len(parts) == 2 and parts[1] == "insights":
                self._reply_json(200, api_insights())
                return
            if len(parts) == 3 and parts[1] == "insights":
                data = api_insight_report(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "report not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 2 and parts[1] == "bench-batches":
                self._reply_json(200, api_bench_batches())
                return
            # ── 🧪 Bench 复核页（results_*.jsonl 批次）──
            if len(parts) == 3 and parts[1] == "bench" and parts[2] == "batches":
                self._reply_json(200, api_bench_result_files())
                return
            if len(parts) == 3 and parts[1] == "bench" and parts[2] == "review":
                batch = next((unquote(p[6:]) for p in query.split("&")
                              if p.startswith("batch=")), "")
                if not batch:
                    self._reply_json(400, {"error": "缺少 batch 参数"})
                    return
                data = api_bench_review(batch)
                if data is None:
                    self._reply_json(404, {"error": "batch not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 2 and parts[1] == "proxy-policies":
                self._reply_json(200, api_proxy_policies())
                return
            if len(parts) == 3 and parts[1] == "config" and parts[2] == "diff":
                name = next((unquote(p[5:]) for p in query.split("&")
                             if p.startswith("name=")), "")
                if not name or not re.match(r"^[A-Za-z0-9_-]+$", name):
                    self._reply_json(400, {"error": "invalid profile name"})
                    return
                data = api_config_diff(name)
                if data is None:
                    self._reply_json(404, {"error": "profile not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "worktrees":
                data = api_worktrees(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "notes":
                data = api_notes(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "acceptance":
                data = api_task_acceptance(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "pending-confirmation":
                td = _task_dir(parts[2])
                if td is None:
                    self._reply_json(404, {"error": "task not found"})
                    return
                pf = td / "pending_confirmation.json"
                if not pf.exists():
                    self._reply_json(200, {"pending": None})
                    return
                try:
                    self._reply_json(200, {"pending": json.loads(pf.read_text(encoding="utf-8"))})
                except (json.JSONDecodeError, OSError):
                    self._reply_json(500, {"error": "pending 文件损坏"})
                return
            # ── 阶段十六 UI 配套（只读展示面）：知识 / 责任卡片 / 目录 ──
            if len(parts) == 2 and parts[1] == "knowledge":
                self._reply_json(200, api_knowledge())
                return
            if len(parts) == 2 and parts[1] == "catalog":
                self._reply_json(200, api_catalog())
                return
            if len(parts) == 4 and parts[1] == "tasks" and parts[3] == "registry":
                data = api_task_registry(parts[2])
                if data is None:
                    self._reply_json(404, {"error": "task not found"})
                else:
                    self._reply_json(200, data)
                return
            if len(parts) == 2 and parts[1] == "events":
                self._stream_events(query)
                return
        except Exception as exc:  # pragma: no cover - 防御性
            logger.exception("api error on %s", path)
            self._reply_json(500, {"error": str(exc)})
            return
        self._reply_json(404, {"error": f"not found: {path}"})

    # ── SSE：任务状态实时刷新 ───────────────────────────────

    def _stream_events(self, query: str) -> None:
        """SSE：周期轮询任务目录 mtime，有变化即推送 refresh 事件。"""
        params = {}
        for pair in query.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                params[k] = unquote(v)
        try:
            interval = max(2, min(30, int(params.get("interval", "5"))))
        except ValueError:
            interval = 5
        last_signature = self._tasks_signature()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            while True:
                time.sleep(interval)
                sig = self._tasks_signature()
                if sig != last_signature:
                    last_signature = sig
                    body = json.dumps({"type": "refresh"}, ensure_ascii=False)
                    self.wfile.write(f"event: message\ndata: {body}\n\n".encode("utf-8"))
                    self.wfile.flush()
                else:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    @staticmethod
    def _tasks_signature() -> str:
        sigs = []
        for td in _list_task_dirs():
            meta_p = td / "meta.json"
            try:
                sigs.append(f"{td.name}:{meta_p.stat().st_mtime:.0f}:{meta_p.stat().st_size}")
            except OSError:
                continue
        # 看板数据变化也触发 SSE refresh（kanban.json 不在任务目录内）
        try:
            kb = kanban.board_path()
            sigs.append(f"kanban:{kb.stat().st_mtime:.0f}:{kb.stat().st_size}")
        except OSError:
            pass
        return "|".join(sigs)
