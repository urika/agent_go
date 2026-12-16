"""Web 看板（Kanban）切面：看板视图数据 + 看板写端点 mixin。

拆分自 web_server.py（ISSUE-55）：
  - api_kanban / _task_status_snapshot：/api/kanban 的卡片分组视图与任务状态
    快照缓存（meta 签名失效重建）；
  - WebKanbanMixin：/api/kanban/* 写端点实现（建卡/拆解/导入 spec/更新/流转/
    归档/删除/审批/派发/降级建议），由 web_handler.WebHandler 组合。
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from . import kanban
from .config import load_config
from .kanban import KanbanError
from .rbac import can, resolve_identity
from .status import task_status
from .task_runner import task_runner
from .web_data import (
    _RUNNING_STATES,
    _audit,
    _list_task_dirs,
    _root,
    _task_meta,
    _task_status_of,
)

logger = logging.getLogger(__name__)


def _usable_card_spec(spec_path: str, repo: str, card_id: str) -> str:
    """卡片 Spec 能否直接进 `run --spec`：存在、可解析、过 L1 才返回原路径。

    判定逻辑已单点化到 `spec_gate.usable_spec_path`（ADR-026 §3.6），本函数仅保留
    既有调用形态；不合格返回空串（调用方按描述派发，保持旧行为），并留告警。
    """
    from .spec_gate import usable_spec_path

    return usable_spec_path(spec_path, repo, label=card_id, log=logger)


# ── 任务状态快照（api_kanban 复用，meta 签名缓存避免每请求全量解析）──

_task_status_cache: dict[str, dict] = {}
_task_status_sig: str = ""
_task_status_lock = threading.Lock()


def _task_status_snapshot() -> dict[str, dict]:
    """task_id → {task_id, status, task} 快照，按各 meta.json 的 mtime:size 签名
    缓存；任务无变化时 /api/kanban 复用，避免每次请求全量 open+json.loads（O(tasks)）。
    任务目录/meta 变化（含新增/清理）都会使签名失效。
    """
    global _task_status_cache, _task_status_sig
    parts: list[str] = []
    dirs: list[Path] = []
    for td in _list_task_dirs():
        dirs.append(td)
        meta_p = td / "meta.json"
        try:
            parts.append(f"{td.name}:{meta_p.stat().st_mtime:.6f}:{meta_p.stat().st_size}")
        except OSError:
            continue
    sig = f"{_root().AGENT_GO_DIR}\n" + "|".join(parts)
    if sig == _task_status_sig:
        return _task_status_cache
    status_map: dict[str, dict] = {}
    for td in dirs:
        meta = _task_meta(td)
        if not meta:
            continue
        status_map[td.name] = {
            "task_id": td.name,
            "status": task_status(meta),
            "task": meta.get("task", ""),
        }
    with _task_status_lock:
        _task_status_cache = status_map
        _task_status_sig = sig
    return status_map


def api_kanban(include_archived: bool = False) -> dict:
    """看板数据（Kanban）：卡片按 stage 分组 + 关联任务实时状态派生。

    看板 stage 与执行状态正交：卡片只存 task_ids 软链接，latest_task 从
    meta.json 实时派生（复用 _list_task_dirs/task_status，mtime 签名缓存），
    不冗余在卡片上。archived 卡片默认不返回；include_archived=True 时按其
    stage 分组返回（卡片带 archived:true，供前端归档视图/取消归档）。
    """
    board = kanban.load_board()
    status_map = _task_status_snapshot()
    grouped: dict[str, list] = {key: [] for key, _ in kanban.STAGES}
    for card in board.get("cards", []):
        if card.get("archived") and not include_archived:
            continue
        stage = card.get("stage", "")
        if stage not in grouped:
            continue  # 历史脏数据（非法 stage）防御性跳过
        c = dict(card)
        tids = c.get("task_ids") or []
        latest = None
        for tid in reversed(tids):  # 最近一次派发优先
            if tid in status_map:
                latest = status_map[tid]
                break
        if latest is None and tids:
            # 关联任务已被清理 → 标记 unknown（不丢弃链接信息）
            latest = {"task_id": tids[-1], "status": "unknown", "task": ""}
        c["latest_task"] = latest
        grouped[stage].append(c)
    return {
        "stages": [{"key": k, "label": label} for k, label in kanban.STAGES],
        "card_types": kanban.CARD_TYPES,
        "cards": grouped,
        "total": sum(len(v) for v in grouped.values()),
    }


_ORCHESTRATE_LOCK = "orchestrate.lock"
# 编排锁的持锁句柄（进程内单实例；进程退出时 fcntl 自动释放）
_ORCHESTRATE_LOCK_FH: list = []


def _orchestrate_lock_path():
    """编排互斥锁文件（ADR-026 §L4 设计 §2.2）：与 kanban.lock 不同，覆盖整段长跑。"""
    return _root().AGENT_GO_DIR / _ORCHESTRATE_LOCK


def _acquire_orchestrate_lock(mode: str) -> Optional[dict]:
    """抢编排锁（fcntl 非阻塞）。成功返回 None；已被持有返回持有者信息。"""
    try:
        import fcntl
    except ImportError:  # 非 Unix：退化为无锁（仅进程内天然串行于 HTTP 线程）
        return None
    path = _orchestrate_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")  # noqa: SIM115 - 句柄随进程生命周期存活
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        try:
            fh.seek(0)
            holder = json.loads(fh.read() or "{}")
        except (OSError, ValueError):
            holder = {}
        fh.close()
        return holder if isinstance(holder, dict) else {}
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"mode": mode, "started_at": _now_iso_str()}, ensure_ascii=False))
        fh.flush()
    except OSError:
        pass
    _ORCHESTRATE_LOCK_FH.append(fh)   # 保持句柄存活，进程退出自动释放
    return None


def _release_orchestrate_lock() -> None:
    while _ORCHESTRATE_LOCK_FH:
        fh = _ORCHESTRATE_LOCK_FH.pop()
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError, ValueError):
            pass
        try:
            fh.close()
        except OSError:
            pass


def _now_iso_str() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def _parse_last_json(stdout: str) -> Optional[dict]:
    """从子进程 stdout 取最后一个 JSON 对象（编排输出是单个缩进 JSON，容错逐行回退）。"""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    # 退化：从后往前找第一个能解析的「以 { 开头」的行块
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if not lines[index].lstrip().startswith("{"):
            continue
        try:
            data = json.loads("\n".join(lines[index:]))
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


class WebKanbanMixin:
    """看板写端点 mixin（由 web_handler.WebHandler 组合进 HTTP handler）。

    方法体与原 web_server.WebHandler 实现逐行一致；仅依赖组合层提供的
    _reply_json（TYPE_CHECKING 声明供 mypy 静态检查）。
    """

    if TYPE_CHECKING:
        def _reply_json(self, code: int, payload: Any,
                        extra_headers: Optional[dict] = None) -> None: ...

        # 由组合层（BaseHTTPRequestHandler）提供；mixin 自身没有这个属性
        headers: Any

    # ── 看板（Kanban）写操作 ─────────────────────────────────

    def _kanban_card_or_reply(self, card_id: str) -> Optional[dict]:
        """看板写端点共用前置：id 格式非法 → 400；不存在 → 404；通过返回卡片。"""
        try:
            card = kanban.get_card(card_id)
        except KanbanError as e:
            self._reply_json(400, {"error": str(e)})
            return None
        if card is None:
            self._reply_json(404, {"error": f"卡片不存在: {card_id}"})
            return None
        return card

    def _op_kanban_create(self, body: dict, token: str) -> None:
        title = str(body.get("title") or "").strip()
        ctype = str(body.get("type") or "")
        if not title:
            self._reply_json(400, {"error": "title 不能为空"})
            return
        if ctype not in kanban.CARD_TYPES:
            self._reply_json(400, {"error": f"type 须为 {'/'.join(kanban.CARD_TYPES)}"})
            return
        # 非法 stage / implementation 缺 repo → KanbanError → 422（except 链）
        card = kanban.create_card(
            title=title, type=ctype,
            stage=str(body.get("stage") or "brainstorm"),
            repo=str(body.get("repo") or "").strip(),
            description=str(body.get("description") or ""),
            cron=str(body.get("cron") or "").strip(),
            spec_path=str(body.get("spec_path") or "").strip())
        _audit("kanban.create", {"card_id": card["id"], "title": title, "type": ctype},
               card, True, token)
        self._reply_json(200, {"ok": True, "card": card})

    def _op_kanban_decompose(self, body: dict, token: str) -> None:
        """需求拆解：复杂需求 → 功能单元 → Task Spec（可选建卡）。

        逻辑在 `requirement_decompose.decompose_requirement`（与 CLI 共用），
        本方法只负责 HTTP 状态映射与审计。
        """
        from .requirement_decompose import RequirementDecomposeError, decompose_requirement

        requirement = str(body.get("requirement") or "").strip()
        if not requirement:
            self._reply_json(400, {"error": "requirement 不能为空"})
            return
        auto_create = bool(body.get("auto_create", False))
        repo = str(body.get("repo") or "").strip()
        stage = str(body.get("stage") or "brainstorm")

        try:
            result = decompose_requirement(
                requirement, repo=repo, stage=stage,
                auto_create=auto_create, logger=logger,
            )
        except RequirementDecomposeError as exc:
            _audit("kanban.decompose", {"requirement": requirement[:100]}, str(exc), False, token)
            self._reply_json(422, {"error": str(exc)})
            return

        _audit("kanban.decompose",
               {"requirement": requirement[:100], "units": len(result["units"]),
                "auto_create": auto_create},
               {"units": len(result["units"]), "cards": len(result["cards"])}, True, token)
        note = ("人工 review spec 后可用 agent_go spec validate 准入审查；卡片已进入看板编排流"
                if auto_create else "")
        self._reply_json(200, {"ok": True, **result, "note": note})

    def _op_kanban_import_spec(self, body: dict, token: str) -> None:
        """POST /api/kanban/import-spec：从 Task Spec 需求文档生成看板卡片。

        body: {spec_path, stage?, repo?, type?} → 解析 spec → 组装卡片 → 创建。
        """
        from .spec import parse_spec
        spec_path = str(body.get("spec_path") or "").strip()
        if not spec_path:
            self._reply_json(400, {"error": "spec_path 不能为空"})
            return
        spec = parse_spec(Path(spec_path))
        if spec is None:
            self._reply_json(422, {"error": f"Spec 解析失败或文件不存在: {spec_path}"})
            return
        stage = str(body.get("stage") or "brainstorm")
        repo = str(body.get("repo") or "").strip()
        ctype = str(body.get("type") or "implementation")
        title = spec.title or Path(spec_path).stem
        desc_parts = []
        if spec.goal:
            desc_parts.append(f"【目标】{spec.goal}")
        if spec.acceptance:
            desc_parts.append(f"【验收】{spec.acceptance}")
        if spec.scope:
            desc_parts.append(f"【范围】{spec.scope}")
        description = "\n\n".join(desc_parts)
        try:
            card = kanban.create_card(
                title=title, type=ctype, stage=stage, repo=repo,
                description=description, spec_path=spec_path,
            )
        except Exception as e:
            self._reply_json(422, {"error": f"创建卡片失败: {e}"})
            return
        _audit("kanban.import_spec", {"spec_path": spec_path, "card_id": card["id"]},
               card, True, token)
        self._reply_json(200, {"ok": True, "card": card,
                               "flow": f"{card['stage']} → design → implementation → operations"})

    def _op_kanban_update(self, card_id: str, body: dict, token: str) -> None:
        if self._kanban_card_or_reply(card_id) is None:
            return
        # null 安全（与 create 一致）：null 视为未传，跳过；title/repo/cron/spec_path strip，
        # description 保留原文（markdown 缩进/首尾空格可能是有意为之）。
        fields = {}
        for k in ("title", "description", "repo", "cron", "spec_path"):
            if k in body and body[k] is not None:
                v = body[k]
                fields[k] = str(v).strip() if k != "description" else str(v)
        if not fields:
            self._reply_json(400, {"error": "无可更新字段（title/description/repo/cron/spec_path）"})
            return
        card = kanban.update_card(card_id, **fields)
        _audit("kanban.update", {"card_id": card_id, "fields": sorted(fields)},
               card, True, token)
        self._reply_json(200, {"ok": True, "card": card})

    def _op_kanban_move(self, card_id: str, body: dict, token: str) -> None:
        if self._kanban_card_or_reply(card_id) is None:
            return
        stage = str(body.get("stage") or "")
        if not stage:
            self._reply_json(400, {"error": "stage 不能为空"})
            return
        card = kanban.move_card(card_id, stage, note=str(body.get("note") or ""))
        _audit("kanban.move", {"card_id": card_id, "stage": stage}, card, True, token)
        self._reply_json(200, {"ok": True, "card": card})

    def _op_kanban_archive(self, card_id: str, body: dict, token: str) -> None:
        if self._kanban_card_or_reply(card_id) is None:
            return
        archived = body.get("archived", True)
        if not isinstance(archived, bool):
            self._reply_json(400, {"error": "archived 必须为布尔值（true/false）"})
            return
        card = kanban.archive_card(card_id, archived=archived)
        _audit("kanban.archive", {"card_id": card_id, "archived": archived},
               card, True, token)
        self._reply_json(200, {"ok": True, "card": card})

    def _op_kanban_delete(self, card_id: str, token: str) -> None:
        if self._kanban_card_or_reply(card_id) is None:
            return
        # 已派发过任务的卡片 → KanbanError → 422（except 链）
        kanban.delete_card(card_id)
        _audit("kanban.delete", {"card_id": card_id}, {"deleted": card_id}, True, token)
        self._reply_json(200, {"ok": True, "deleted": card_id})

    def _op_kanban_review(self, card_id: str, body: dict, token: str) -> None:
        """operations 列审批（W3.3）：approve→approved；reject/changes-requested→rejected + 回退 implementation。"""
        if self._kanban_card_or_reply(card_id) is None:
            return
        decision = str(body.get("decision") or "")
        if decision not in ("approve", "reject", "changes-requested"):
            self._reply_json(400, {"error": "decision 必须是 approve/reject/changes-requested"})
            return
        comment = str(body.get("comment") or "")
        try:
            card = kanban.review_card(card_id, decision, comment)
        except kanban.KanbanError as e:
            self._reply_json(422, {"error": str(e)})
            return
        _audit("kanban.review", {"card_id": card_id, "decision": decision, "comment": comment},
               card, True, token)
        self._reply_json(200, {"ok": True, "card": card, "decision": decision})

    def _op_kanban_dispatch(self, card_id: str, body: dict, token: str) -> None:
        """派发执行：implementation/periodic 卡片 → task_runner.start_run，
        成功后原子 link_task + 自动流转到 implementation 列（dispatch_card 单锁）。"""
        card = self._kanban_card_or_reply(card_id)
        if card is None:
            return
        if card.get("type") not in ("implementation", "periodic"):
            self._reply_json(422, {"error": "仅 implementation/periodic 卡片可派发执行"})
            return
        repo = (card.get("repo") or "").strip()
        if not repo or not Path(repo).is_dir():
            self._reply_json(422, {"error": f"卡片 repo 为空或路径不存在: {repo or '<空>'}"})
            return
        try:
            parallel = int(body.get("parallel") or 1)
        except (TypeError, ValueError):
            self._reply_json(400, {"error": "parallel 必须为正整数"})
            return
        confirm_mode = str(body.get("confirm_mode") or "auto")
        if confirm_mode not in ("auto", "web"):
            self._reply_json(400, {"error": "confirm_mode 须为 auto/web"})
            return
        # W1.3 按列路由：automation=manual（架构/困难任务）→ 强制人工确认计划（web 模式），
        # 防止本地模型直接跑困难任务；auto/pending → 按请求 confirm_mode（默认 auto 本地队列）
        automation = card.get("automation", "pending")
        if automation == "manual" and confirm_mode == "auto":
            confirm_mode = "web"
            logger.info("[kanban] 卡片 %s automation=manual → 强制 confirm_mode=web（人工确认计划）", card_id)
        # 幂等防护：卡片已有运行中任务（EXECUTING/PLANNING 或托管句柄存活）→ 拒绝重复派发
        for tid in reversed(card.get("task_ids") or []):
            st = _task_status_of(tid)
            if st in _RUNNING_STATES or task_runner.is_running(tid):
                self._reply_json(409, {
                    "error": f"卡片已有运行中任务（{tid}，状态 {st}），不可重复派发。"
                             "可先取消或等待其结束。",
                    "task_id": tid,
                })
                return
        # 任务文本 = 标题 + 描述（截断防御，防超长 argv）
        task_text = card.get("title", "")
        if card.get("description"):
            task_text += "\n\n" + card["description"]
        task_text = task_text[:4000]
        # W2.1 异步派发：wait_for_id=False 立即返回（不阻塞等 task_id，本地模型 plan 生成
        # 可能 >30s 导致 HTTP 超时）；task_id 解析后经 on_task_id 回调 link_task + 自动流转。
        def _on_task_id(tid: str) -> None:
            try:
                # W3.1：design 列卡片（系统架构/困难任务）只 link 不流转——
                # 停留 design 列待计划确认（R5b web 确认）；确认后由 _op_confirm 流转。
                card_now = kanban.get_card(card_id)
                if card_now and card_now.get("stage") == "design":
                    kanban.link_task(card_id, tid)
                    logger.info("[kanban] 卡片 %s (design) 仅链接任务 %s，待计划确认后流转", card_id, tid)
                else:
                    kanban.dispatch_card(card_id, tid, note=f"派发任务 {tid}")
                    logger.info("[kanban] 卡片 %s 任务已派发: %s", card_id, tid)
            except Exception as e:
                logger.warning("[kanban] dispatch_card 回调失败: %s", e)
        # W2.2 状态回流：任务退出后读 meta.json，完成 → operations，失败 → blocked
        def _on_exit(tid: str, code: int) -> None:
            try:
                from .status import normalize_task_status
                import json as _json
                meta_path = _root().AGENT_GO_DIR / tid / "meta.json"
                if not meta_path.exists():
                    return
                meta = _json.loads(meta_path.read_text(encoding="utf-8"))
                status = normalize_task_status(meta.get("status", ""), meta)
                new_stage = None
                if status in ("DELIVERY_READY", "ACCEPTED_DELIVERY"):
                    new_stage = "operations"
                # 失败（FAILED/BLOCKED/VERIFICATION_FAILED/CANCELLED）：停留 implementation
                # 列（看板无 blocked 列），不流转——卡片保留在执行列标失败态，通知带
                # 现场链接（worktree + inspect 命令），人工介入处理后手动流转。
                if new_stage:
                    kanban.move_card(card_id, new_stage, note=f"任务 {tid} 结束（{status}）")
                    logger.info("[kanban] 状态回流 卡片 %s → %s（task %s，status=%s）",
                                card_id, new_stage, tid, status)
                # W2.3 完成/失败通知（notify.py 多通道：desktop/webhook/command）
                try:
                    from .notify import notify_event
                    from .config import load_config as _load_cfg
                    _cfg = _load_cfg()
                    _evt = "on_complete" if status in ("DELIVERY_READY", "ACCEPTED_DELIVERY") else (
                        "on_blocked" if status in ("FAILED", "BLOCKED", "VERIFICATION_FAILED", "CANCELLED") else "")
                    if _evt:
                        _payload = {
                            "task_id": tid,
                            "task": meta.get("task", card.get("title", "")),
                            "status": status,
                            "result": new_stage,
                            "card_id": card_id,
                            "summary": (meta.get("summary") or "")[:200],
                            "failure_reason": (meta.get("failure_reason") or "")[:200],
                        }
                        # W3.2：blocked 时附现场链接（保留 worktree 路径 + inspect 提示）
                        if status in ("FAILED", "BLOCKED", "VERIFICATION_FAILED", "CANCELLED"):
                            _wts = [r.get("worktree", "") for r in meta.get("results", [])
                                    if r.get("status") in ("failed", "blocked") and r.get("worktree")]
                            if _wts:
                                _payload["worktrees"] = _wts
                            _payload["inspect_cmd"] = f"agent_go inspect {tid}"
                        notify_event(_evt, _payload, _cfg)
                except Exception as _ne:
                    logger.warning("[kanban] 通知发送失败（不影响回流）: %s", _ne)
            except Exception as e:
                logger.warning("[kanban] 状态回流失败: %s", e)
        # 结构化需求入口：卡片关联的 Task Spec 必须真正进入 run --spec，
        # 否则 L1 准入、REQ/AC 追踪与锚定模式全部落空（Spec 只变成一段描述文本）。
        # 但 Spec 未过 L1 时本次按描述派发（保持原行为），避免把必然失败的子进程
        # 派发出去；告警提示先修 Spec，由人决定何时启用严格契约。
        _spec_path = str(card.get("spec_path") or "").strip()
        if _spec_path:
            _spec_path = _usable_card_spec(_spec_path, repo, card_id)
        # ADR-027 D6（VG-19）：卡片的来源与场景包随派发传下去——origin 进子进程环境，pack 变成 --pack。
        # 旧卡片没有这两个字段，调用形态与整合前一致。
        _extra: dict = {}
        if card.get("origin"):
            _extra["origin"] = str(card["origin"])
        if card.get("pack"):
            _extra["pack"] = str(card["pack"])
        task_runner.start_run(repo, task_text, parallel=parallel,
                              confirm_mode=confirm_mode, wait_for_id=False,
                              on_task_id=_on_task_id, on_exit=_on_exit,
                              spec_path=_spec_path, **_extra)
        result = {"ok": True, "status": "starting",
                  "note": "任务后台派发中（task_id 解析后自动关联并流转到 implementation 列）"}
        _audit("kanban.dispatch", {"card_id": card_id, "repo": repo}, result, True, token)
        self._reply_json(200, result)

    def _op_kanban_orchestrate(self, body: dict, token: str) -> None:
        """POST /api/kanban/orchestrate：按依赖波次编排（ADR-026 L4b）。

        默认 `yes=false`（与 CLI 一致但更保守：Web 端点默认只返回波次计划）。
        走子进程 `agent_go kanban orchestrate --json`，不在 Web 进程内重跑编排逻辑
        —— 编排状态的事实源是各任务 meta.json + kanban.json，Web 重启不影响。
        """
        auto_merge = bool(body.get("auto_merge"))
        allow_unintegrated = bool(body.get("allow_unintegrated"))
        yes = bool(body.get("yes"))

        # 模式 B 需要 merge 权限（_rbac_action 只映射到 run，管不到 body 的 auto_merge）
        if auto_merge:
            identity = resolve_identity(self.headers, load_config())
            if not can(identity, "merge"):
                _audit("kanban.orchestrate", {"auto_merge": True}, "无 merge 权限", False, token)
                self._reply_json(403, {"error": "模式 B（--auto-merge）需要 merge 权限"})
                return

        if yes:
            holder = _acquire_orchestrate_lock("B" if auto_merge else "A")
            if holder is not None:
                self._reply_json(409, {
                    "error": "已有编排在运行", "holder": holder,
                })
                return
        try:
            argv = ["kanban", "orchestrate", "--json"]
            if yes:
                argv.append("--yes")
            if auto_merge:
                argv.append("--auto-merge")
            if allow_unintegrated:
                argv.append("--allow-unintegrated")
            stage = str(body.get("stage") or "").strip()
            if stage:
                argv += ["--stage", stage]
            cards = body.get("cards") or []
            if cards:
                argv += ["--cards", ",".join(str(c) for c in cards)]
            limit = int(body.get("limit") or 0)
            if limit:
                argv += ["--limit", str(limit)]
            timeout = int(body.get("timeout") or 0)
            if timeout:
                argv += ["--timeout", str(timeout)]

            # 编排是长跑：超时按「单卡 timeout × 张数」估算，外加余量
            _cards = len(cards) if cards else int(body.get("limit") or 5)
            _run_timeout = max(180.0, float(timeout or 3600) * max(1, _cards) * 0.2)
            result = _root()._run_cli(argv, timeout=_run_timeout)
        finally:
            _release_orchestrate_lock()

        payload: dict = {"ok": result.get("ok", False)}
        parsed = _parse_last_json(result.get("stdout") or "")
        if parsed is not None:
            payload.update(parsed)
        if not payload["ok"]:
            payload.setdefault("error", (result.get("stderr") or "").strip()[-300:] or "编排失败")
        if allow_unintegrated:
            payload["unintegrated"] = True     # 前端必须显式展示该标记
        _audit("kanban.orchestrate",
               {"auto_merge": auto_merge, "yes": yes, "cards": len(cards)},
               {"ok": payload["ok"]}, bool(payload["ok"]), token)
        self._reply_json(200 if payload["ok"] else 422, payload)

    def _op_kanban_suggest_degrade(self, card_id: str, token: str) -> None:
        """W4.3 自动降级建议：对失败卡片调用 insight 分析失败原因，生成降级/修复建议。"""
        import logging as _logging
        try:
            card = kanban.get_card(card_id)
        except kanban.KanbanError as e:
            self._reply_json(404, {"error": str(e)})
            return
        if card is None:
            self._reply_json(404, {"error": "卡片不存在"})
            return
        task_ids = card.get("task_ids") or []
        if not task_ids:
            self._reply_json(422, {"error": "卡片无关联任务，无法生成降级建议"})
            return
        task_id = task_ids[-1]
        # W4.3 任务级证据组装（构造 materialize_evidence 兼容结构）
        try:
            from .config import AGENT_GO_DIR, load_config
            from .eval import _insight_llm, _parse_insight_suggestions
            td = AGENT_GO_DIR / task_id
            meta = json.loads((td / "meta.json").read_text(encoding="utf-8")) if (td / "meta.json").exists() else {}
            results = meta.get("results", [])
            failed_records = [
                {"sub_id": r.get("subtask_id"), "status": r.get("status"),
                 "failure_reason": (r.get("failure_reason") or "")[:300],
                 "verify_ok": r.get("verify_ok"), "retries": r.get("retry_count")}
                for r in results if r.get("status") in ("failed", "blocked")
            ]
            failure_classes: dict = {}
            for r in failed_records:
                fc = (r.get("failure_reason") or "unknown").split(";")[0][:40]
                failure_classes[fc] = failure_classes.get(fc, 0) + 1
            cost = round(sum(float(r.get("cost_usd", 0) or 0) for r in results), 4)
            config = load_config()
            env_snapshot = {
                "plan_model": (config.get("plan_api") or {}).get("model", ""),
                "goal_policy": (config.get("goal") or {}).get("policy", "off"),
                "worker_models": config.get("worker_models", {}),
                "router_enabled": (config.get("router") or {}).get("enabled", False),
            }
            evidence = {
                "schema": "insight-evidence/1",
                "source_batch": task_id,
                "suite": "task",
                "manifest": {},
                "metrics": {
                    "task_count": len(results),
                    "valid_cost_usd": cost,
                    "pass_rate_diagnostic": round((len(results) - len(failed_records)) / len(results), 3) if results else 0,
                    "failure_class_counts": failure_classes,
                },
                "failure_modes": {
                    "by_failure_class": failure_classes,
                    "by_model": {},
                    "by_task": {r["sub_id"]: 1 for r in failed_records},
                    "failed_records": failed_records,
                },
                "per_task": {},
                "environment": env_snapshot,
                "problems_history": [],
                "record_count": len(results),
                "evidence_hash": "task-level",
            }
            goal = f"分析任务 {task_id}（{meta.get('task','')[:60]}）失败原因并给出降级/修复建议"
            content = _insight_llm(evidence, goal, "", config, _logging.getLogger(__name__))
            suggestions = _parse_insight_suggestions(content)
            if not suggestions:
                self._reply_json(422, {"error": "LLM 分析未产出有效建议"})
                return
            _audit("kanban.suggest_degrade", {"card_id": card_id, "task_id": task_id},
                   f"{len(suggestions)} 条建议", True, token)
            self._reply_json(200, {
                "task_id": task_id,
                "suggestions": suggestions[:3],
                "goal": goal,
            })
        except Exception as e:
            _logging.getLogger(__name__).exception("suggest_degrade failed")
            self._reply_json(500, {"error": f"降级建议生成失败: {e}"})


# ── 依赖图视图（build_deps_graph，供前端图渲染；纯读，不改任何卡片）──


def build_deps_graph(stage: Optional[str] = None) -> dict:
    """看板依赖图：{nodes, edges, levels, cycles, generated_at}。

    - 取指定 stage（None=全板）的非归档卡；
    - 节点：{id, title, stage, spec_status, task_ids（数量）}；
    - 边：depends_on 非空 → {from: card_id, to: dep_id}（语义 from 依赖 to）；
      指向图外卡片的悬空依赖不进图；
    - level：无依赖=0，有依赖=max(dep level)+1；环成员=-1；
    - 环检测自实现 Kahn 算法（入度 0 反复剥离，剩余入度>0 节点恰为环成员），
      不引入新依赖（graphlib 在 py3.9 可用，此处未使用）。
    """
    board = kanban.load_board()
    cards = []
    for card in board.get("cards", []):
        if not isinstance(card, dict) or card.get("archived"):
            continue
        if stage is not None and card.get("stage") != stage:
            continue
        if card.get("id"):
            cards.append(card)
    ids = {str(c["id"]) for c in cards}
    nodes = [
        {
            "id": str(c["id"]),
            "title": c.get("title", ""),
            "stage": c.get("stage", ""),
            "spec_status": c.get("spec_status", ""),
            "task_ids": len(c.get("task_ids") or []),
        }
        for c in cards
    ]
    deps: dict[str, list[str]] = {}
    edges: list[dict] = []
    for c in cards:
        cid = str(c["id"])
        kept = [d for d in kanban._normalize_depends_on(c.get("depends_on")) if d in ids]
        deps[cid] = kept
        for d in kept:
            edges.append({"from": cid, "to": d})
    # Kahn 拓扑剥离：边方向 dep → card（dep 必须先完成）；入度=依赖数；
    # 剥离时把 level 沿反向边传播为 max(dep level)+1。
    rev: dict[str, list[str]] = {c2: [] for c2 in ids}
    indeg = {c2: len(v2) for c2, v2 in deps.items()}
    for card, ds in deps.items():
        for d in ds:
            rev[d].append(card)
    levels: dict[str, int] = {}
    queue = sorted(seed for seed in ids if indeg[seed] == 0)
    for seed in queue:
        levels[seed] = 0
    while queue:
        u = queue.pop()
        for v in rev[u]:
            if levels[u] + 1 > levels.get(v, -1):
                levels[v] = levels[u] + 1
            indeg[v] -= 1
            if indeg[v] == 0:
                queue.append(v)
    cycle_members = sorted(cid for cid in ids if cid not in levels)
    for cid in cycle_members:
        levels[cid] = -1
    return {
        "nodes": nodes,
        "edges": edges,
        "levels": levels,
        "cycles": {"cycle_members": cycle_members},
        "generated_at": _now_iso_str(),
    }
