"""看板依赖编排（ADR-026 L3，Accepted 2026-11-20）。

与 `batch_runner` 的分工：
  - `batch`：无依赖、按创建顺序串行跑，失败即停 / `--keep-going` 继续；
  - 本模块：按 `depends_on` 拓扑波次执行，上游未集成则下游 `waiting`、上游失败则
    下游 `blocked`（`--keep-going` 不解除阻断）。

两种形态（ADR-026 §3.4）：
  - **模式 A（默认）**：每波跑完即停，返回 `pending_merge[]` 供人工 merge；
    人 merge 后再跑一次，依赖满足重算后推进下一波。
  - **模式 B（`--auto-merge`）**：波内成功后按五条件授权调用 `agent_go merge`，
    每次写 `decision_log`；任一条件不满足则该卡转人工。

不可越过的边界：
  - 本模块**不写** `accepted_delivery` / `status`——成功状态只由 `agent_go run`
    内部（`delivery.finalize_delivery`）写入；
  - 依赖满足的唯一判据是 `kanban_deps`（Git 祖先检查），不看 `accepted_delivery`
    或任务状态；
  - 开跑前若依赖图有环 / 悬空 / target 不一致 → **整批拒绝**，零部分执行。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import kanban
from .config import AGENT_GO_DIR

logger = logging.getLogger(__name__)

RUNNABLE_TYPES = ("implementation", "periodic")
DEFAULT_TIMEOUT = 3600

# 模式 B 的授权条件之一：架构级/困难任务不自动合并（ADR-026 §3.4）。
_MANUAL_AUTOMATION = "manual"

# 上游状态里出现即视为「本次不可用」，下游阻断或等待。
_FAILED_STATES = frozenset({"VERIFICATION_FAILED", "DELIVERY_FAILED", "BLOCKED", "CANCELLED"})
_NOT_READY_STATES = frozenset({"EXECUTING", "PAUSED"})

_SUCCESS_STATES = frozenset({"DELIVERY_READY", "ACCEPTED_DELIVERY"})


@dataclass
class OrchestrateResult:
    """编排结果（与 BatchResult 同构并扩展，见 ADR-026 §3.5）。"""

    dry_run: bool = True
    mode: str = "A"
    waves: List[List[str]] = field(default_factory=list)
    ran: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    items: List[Dict[str, Any]] = field(default_factory=list)
    waiting: List[Dict[str, Any]] = field(default_factory=list)
    blocked: List[Dict[str, Any]] = field(default_factory=list)
    pending_merge: List[Dict[str, Any]] = field(default_factory=list)
    unintegrated: bool = False
    rejected: Optional[Dict[str, Any]] = None
    warnings: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "dry_run": self.dry_run, "mode": self.mode, "waves": self.waves,
            "ran": self.ran, "succeeded": self.succeeded, "failed": self.failed,
            "skipped": self.skipped, "items": self.items,
            "waiting": self.waiting, "blocked": self.blocked,
            "pending_merge": self.pending_merge, "unintegrated": self.unintegrated,
            "rejected": self.rejected, "warnings": self.warnings,
        }

    @property
    def ok(self) -> bool:
        """无拒绝、无失败、无级联阻断。

        `waiting` 不算失败（依赖尚未满足是正常的排队状态）；模式 A 的
        `pending_merge` 也不算失败（merge 是刻意保留的人工例外点）。
        """
        return self.rejected is None and self.failed == 0 and not self.blocked


# ─── 选卡与预检 ──────────────────────────────────────────────────────

def _board_cards() -> List[dict]:
    """当前看板的未归档卡片。"""
    return [
        c for c in (kanban.load_board(force=True).get("cards") or [])
        if isinstance(c, dict) and not c.get("archived")
    ]


def _select(cards: Sequence[str], stage: str, limit: int) -> List[dict]:
    """按 card_ids 或 stage 选可执行卡（可执行类型 + repo 存在）。"""
    wanted = {c for c in cards if c}
    selected: List[dict] = []
    for card in _board_cards():
        card_id = str(card.get("id") or "")
        if wanted:
            if card_id not in wanted:
                continue
        elif str(card.get("stage") or "") != stage:
            continue
        if str(card.get("type") or "") not in RUNNABLE_TYPES:
            logger.warning("[orchestrate] 跳过 %s：类型不可执行（%s）", card_id, card.get("type"))
            continue
        repo = str(card.get("repo") or "")
        if not repo or not Path(repo).is_dir():
            logger.warning("[orchestrate] 跳过 %s：repo 为空或不存在（%s）", card_id, repo or "<空>")
            continue
        selected.append(card)
        if limit and len(selected) >= limit:
            break
    return selected


def _precheck(selected: List[dict], board: List[dict]) -> Optional[Dict[str, Any]]:
    """开跑前整批拒绝条件（ADR-026 §3.5）。返回拒绝原因或 None。"""
    if not selected:
        return {"reason": "empty_selection"}

    ids = {str(c.get("id")) for c in selected}
    full_deps = {
        str(c.get("id")): kanban._normalize_depends_on(c.get("depends_on"))
        for c in selected
    }
    board_ids = {str(c.get("id")) for c in board}
    # 悬空 = 依赖指向看板里根本不存在的卡（删卡/归档），与「未被选中」不同。
    dangling = [
        {"card_id": cid, "missing": dep}
        for cid, deps in full_deps.items() for dep in deps if dep not in board_ids
    ]
    if dangling:
        return {"reason": "dangling_dependency", "dangling": dangling}

    # 环检测与波次只在**本批**范围内进行（批外依赖由后面的集成检查把关）。
    graph = {
        cid: [d for d in deps if d in ids]
        for cid, deps in full_deps.items()
    }
    cycle = kanban._find_cycle(graph)
    if cycle:
        return {"reason": "dependency_cycle", "cycle": cycle}

    pending = [str(c.get("id")) for c in selected if c.get(kanban.DEPEND_PENDING)]
    if pending:
        return {"reason": "dependency_pending", "pending": pending}

    targets = {str(c.get("id")): _target_of(c) for c in selected}
    if len({t for t in targets.values() if t}) > 1:
        return {"reason": "target_mismatch", "targets": targets}

    return None


def _latest_task_id(card: dict) -> str:
    """最新 attempt 的任务 id（`task_ids[-1]`，与 ADR-026 §3.2.2 一致）。"""
    ids = [str(t) for t in (card.get("task_ids") or []) if t]
    return ids[-1] if ids else ""


def _meta_of(task_dir: Path) -> dict:
    try:
        data = json.loads((Path(task_dir) / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _latest_meta(card: dict) -> dict:
    task_id = _latest_task_id(card)
    return _meta_of(AGENT_GO_DIR / task_id) if task_id else {}


def _target_of(card: dict) -> str:
    """卡片对应任务的 target 分支（取最新关联任务的 meta；无则空）。"""
    meta = _latest_meta(card)
    return str(meta.get("target_branch") or meta.get("base_branch") or "")


def _normalized_status(meta: dict) -> str:
    try:
        from .status import normalize_task_status
        return str(normalize_task_status(meta.get("status", ""), meta))
    except Exception:  # noqa: BLE001 - 归一化失败不得让编排崩
        return str(meta.get("status") or "")


# ─── 波次与依赖判定 ──────────────────────────────────────────────────

def _waves_for(selected: List[dict]) -> List[List[str]]:
    """本批卡的拓扑波次（只在本批范围内分层；批外依赖视为已满足，由预检把关）。"""
    ids = {str(c.get("id")) for c in selected}
    local = [
        {"id": c.get("id"),
         "depends_on": [d for d in kanban._normalize_depends_on(c.get("depends_on")) if d in ids]}
        for c in selected
    ]
    return kanban.topological_waves(local)


def _upstream_cards(card: dict, board_by_id: Dict[str, dict]) -> List[dict]:
    """该卡依赖的上游卡片（查全看板，不只本批——批外上游也要核验）。"""
    out: List[dict] = []
    for dep in kanban._normalize_depends_on(card.get("depends_on")):
        dep_card = board_by_id.get(dep)
        if dep_card is not None:
            out.append(dep_card)
    return out


def _unsatisfied(
    card: dict,
    board_by_id: Dict[str, dict],
    require_integrated: bool,
) -> List[Dict[str, Any]]:
    """未满足的上游明细。

    `require_integrated=True`（默认）：用 `kanban_deps` 的 Git 祖先检查，逐上游按其
    自身的 target / repo 判定（不同上游可能在不同仓库）。
    `require_integrated=False`（`--allow-unintegrated`）：只做状态前置过滤。
    """
    unmet: List[Dict[str, Any]] = []
    for upstream in _upstream_cards(card, board_by_id):
        task_id = _latest_task_id(upstream)
        upstream_card_id = str(upstream.get("id") or "")
        if not task_id:
            # 上游卡还没跑过 → 不可能已集成
            unmet.append({
                "task_id": "", "card_id": upstream_card_id, "reason": "upstream_not_run",
            })
            continue

        if require_integrated:
            from .kanban_deps import check_integration

            meta = _meta_of(AGENT_GO_DIR / task_id)
            target = str(meta.get("target_branch") or meta.get("base_branch") or "main")
            repo = meta.get("repo") or upstream.get("repo") or ""
            state = check_integration(
                AGENT_GO_DIR / task_id,
                Path(str(repo)) if repo else None,
                target,
            )
            if not state.integrated:
                unmet.append({
                    "task_id": task_id, "card_id": upstream_card_id,
                    "reason": state.reason, "route": state.route, "commit": state.commit,
                })
            continue

        meta = _meta_of(AGENT_GO_DIR / task_id)
        status = _normalized_status(meta)
        if status in _FAILED_STATES or status in _NOT_READY_STATES:
            unmet.append({
                "task_id": task_id, "card_id": upstream_card_id,
                "reason": f"not_success:{status}",
            })
    return unmet


# ─── 单卡执行 ────────────────────────────────────────────────────────

def _parse_task_id(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        tid = event.get("task_id") or (event.get("data") or {}).get("task_id")
        if tid:
            return str(tid)
    return ""


def _run_card(card: dict, timeout: int) -> Dict[str, Any]:
    """启动一次 `agent_go run`（子进程），返回执行记录。

    与 Web dispatch / batch 共用 `spec_gate` 的 L1 预检，保证同一份 Spec 结论一致。
    """
    from .spec_gate import usable_spec_path

    repo = str(card.get("repo") or "")
    text = str(card.get("title") or "")
    if card.get("description"):
        text += "\n\n" + str(card["description"])
    text = text[:4000]

    argv = [sys.executable, "-m", "agent_go", "--json", "run", repo, text,
            "--yes", "--parallel", "1"]
    # ISSUE-72：卡片脏处置字段透传（建卡时定，派生 run 继承）——共享工作树的常驻脏
    # 文件曾令编排派生全灭（fail-safe 中止）；allow_dirty/baseline 由建卡决策，
    # 这里只透传，不改变无字段卡片的 fail-safe 默认。
    _dh = str(card.get("dirty_handling") or "")
    if _dh == "allow_dirty":
        argv += ["--allow-dirty"]
    elif _dh == "baseline":
        argv += ["--baseline"]
    spec = usable_spec_path(card.get("spec_path"), repo, label=str(card.get("id")))
    if spec:
        argv += ["--spec", spec]
    # ADR-027 D6：卡片的来源与场景包随派发传下去（旧卡片两样都没有，与整合前一致）
    origin = str(card.get("origin") or "").strip()
    pack = str(card.get("pack") or "").strip()
    if pack:
        argv += ["--pack", pack]
    record: Dict[str, Any] = {
        "task_id": "", "returncode": None, "status": "", "spec_used": bool(spec),
    }
    # 首派挂起排隐（20261217-002310）：派生输出持久化到 per-card 文件——capture_output
    # 缓冲会随编排异常退出丢失，挂起现场不可诊断；三种出口（完成/超时/spawn 失败）
    # 都把可得输出落盘，事后可定位。
    dispatch_log_dir = AGENT_GO_DIR / "logs" / "orchestrate"
    try:
        dispatch_log_dir.mkdir(parents=True, exist_ok=True)
        dispatch_log_path = dispatch_log_dir / f"{card.get('id') or 'card'}-{int(time.time())}.log"
        _dispatch_fh = open(dispatch_log_path, "w", encoding="utf-8")
    except OSError:
        dispatch_log_path = None
    try:
        if origin:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                  env=dict(os.environ, AGENT_GO_ORIGIN=origin))
        else:
            # 没有来源的卡片，调用形态与整合前一致
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        stdout, returncode = proc.stdout or "", proc.returncode
        if dispatch_log_path:
            _dispatch_fh.write(stdout or "")
            _dispatch_fh.write(f"\n[exit={returncode}]\n")
            _dispatch_fh.close()
    except subprocess.TimeoutExpired as exc:
        if dispatch_log_path:
            try:
                _dispatch_fh.write(str(exc.stdout or "") + f"\n[timeout after {timeout}s]\n")
                _dispatch_fh.close()
            except Exception:
                pass
        record.update({"returncode": -1, "status": "timeout",
                       "dispatch_log": str(dispatch_log_path) if dispatch_log_path else ""})
        return record
    except OSError as exc:
        if dispatch_log_path:
            try:
                _dispatch_fh.close()
            except Exception:
                pass
        record.update({"returncode": None, "status": "spawn_failed", "error": str(exc)[:200]})
        return record

    task_id = _parse_task_id(stdout)
    record["returncode"] = returncode
    record["task_id"] = task_id
    if returncode not in (0, None):
        # ISSUE-72：派发失败（常见为准入拒绝，如脏工作区 fail-safe）——原因入卡
        # history 与 per-card 明细，不再只给汇总（B3 夜间批四卡全灭时无明细可诊断）。
        _err_tail = ""
        for _line in reversed((stdout or "").splitlines()):
            _line = _line.strip()
            if _line:
                _err_tail = _line[:200]
                break
        record["dispatch_error"] = _err_tail
        try:
            kanban.append_history(str(card.get("id") or ""), "dispatch_failed",
                                  note=f"exit={returncode} {_err_tail}")
        except Exception:
            logger.warning("[orchestrate] dispatch_failed 历史写入失败（忽略）")
    if task_id:
        record["status"] = _status_of_task(task_id) or ("failed" if returncode else "unknown")
    else:
        record["status"] = "failed" if returncode else "unknown"
    return record


def _status_of_task(task_id: str) -> str:
    meta = _meta_of(AGENT_GO_DIR / task_id)
    return _normalized_status(meta) if meta else ""


# ─── 模式 B：合并授权 ────────────────────────────────────────────────

def _merge_authorized(card: dict, task_id: str, identity_ok: bool) -> tuple[bool, str]:
    """模式 B 的五条件（ADR-026 §3.4）。返回 (是否授权, 不满足原因)。"""
    if not identity_ok:
        return False, "no_merge_permission"
    if str(card.get("automation") or "") == _MANUAL_AUTOMATION:
        return False, "automation_manual"
    meta = _meta_of(AGENT_GO_DIR / task_id)
    if meta.get("high_risk_warnings"):
        return False, "high_risk_warning"
    repo = str(meta.get("repo") or card.get("repo") or "")
    delivery_branch = str(meta.get("delivery_branch") or "")
    target = str(meta.get("target_branch") or meta.get("base_branch") or "main")
    if not delivery_branch or not repo:
        return False, "no_delivery_branch"
    try:
        from .delivery import check_mergeability
        mc = check_mergeability(repo, delivery_branch, target)
    except Exception as exc:  # noqa: BLE001 - 预检异常按不授权处理
        return False, f"mergeability_error:{str(exc)[:80]}"
    if mc.get("error") or not mc.get("mergeable"):
        return False, "not_mergeable"
    return True, ""


# ─── blocked 历史写回（仅真跑路径；dry-run 零副作用）──────────────────

def _record_blocked_history(result: "OrchestrateResult", card_id: str,
                            blocked_by: List[str], reason: str) -> None:
    """给 blocked 卡写一条 orchestrate_blocked history；失败计入 warnings 不中断。"""
    try:
        kanban.append_history(card_id, "orchestrate_blocked",
                              blocked_by=",".join(blocked_by), reason=reason)
    except Exception as exc:  # noqa: BLE001 - 写回失败（如卡片已删）不得中断编排
        result.warnings.append(f"orchestrate_blocked history 写入失败（{card_id}）: {exc}")


def _auto_merge(card: dict, task_id: str, identity_ok: bool,
                confirmer: str, result: OrchestrateResult) -> None:
    """按五条件执行 merge；并写 decision_log（无论成败）。"""
    card_id = str(card.get("id") or "")
    ok, reason = _merge_authorized(card, task_id, identity_ok)
    if not ok:
        result.pending_merge.append({
            "card_id": card_id, "task_id": task_id, "reason": reason,
            "merge_cmd": f"agent_go merge {task_id}",
        })
        return

    argv = [sys.executable, "-m", "agent_go", "merge", task_id]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=180)
        merged = proc.returncode == 0
        detail = (proc.stderr or proc.stdout or "")[-200:]
    except (OSError, subprocess.SubprocessError) as exc:
        merged, detail = False, str(exc)[:200]

    try:
        from .decision_log import record_decision
        # record_decision 的签名不含 actual（复跑后回填），成败写进 change 文本。
        record_decision(
            change=(
                f"kanban orchestrate --auto-merge: {card_id} → {task_id}"
                f"（{'merged' if merged else 'failed: ' + detail}）"
            ),
            evidence_refs=[task_id],
            confirmer=confirmer,
            source="kanban orchestrate --auto-merge",
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不阻断编排
        logger.warning("[orchestrate] decision_log 写入失败（忽略）: %s", exc)

    if merged:
        result.pending_merge.append({
            "card_id": card_id, "task_id": task_id, "merged": True,
            "merge_cmd": f"agent_go merge {task_id}",
        })
    else:
        result.blocked.append({
            "card_id": card_id, "blocked_by": [card_id],
            "reason": f"auto_merge_failed:{detail}",
        })


# ─── 主入口 ──────────────────────────────────────────────────────────

def orchestrate(
    *,
    cards: Optional[Sequence[str]] = None,
    stage: str = "implementation",
    limit: int = 0,
    yes: bool = False,
    auto_merge: bool = False,
    allow_unintegrated: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
    identity_ok: bool = False,
    confirmer: str = "",
) -> OrchestrateResult:
    """按依赖波次执行看板卡片（ADR-026 §3.5）。

    Args:
        yes: 不给即 dry-run（只输出计划，不启动任何任务）。
        auto_merge: 模式 B；未给即模式 A（每波结束停下等人工 merge）。
        allow_unintegrated: 跳过集成证明的显式危险开关（结果标 `unintegrated`）。
        identity_ok: 调用方已确认具备 `merge` 权限（模式 B 的条件之一）。
        confirmer: 写入 decision_log 的身份（ADR-016 口径）。
    """
    result = OrchestrateResult(
        dry_run=not yes,
        mode="B" if auto_merge else "A",
        unintegrated=bool(allow_unintegrated),
    )

    board = _board_cards()
    selected = _select(cards or [], stage, limit)
    rejected = _precheck(selected, board)
    if rejected is not None:
        result.rejected = rejected
        return result

    board_by_id = {str(c.get("id")): c for c in board}
    result.waves = _waves_for(selected)

    if result.dry_run:
        _plan_only(selected, board_by_id, result, allow_unintegrated)
        return result

    failed: set[str] = set()

    for wave_index, wave in enumerate(result.waves, 1):
        for card_id in wave:
            card = board_by_id.get(card_id)
            if card is None:
                continue
            item: Dict[str, Any] = {
                "card_id": card_id,
                "title": str(card.get("title") or ""),
                "wave": wave_index,
            }
            deps = kanban._normalize_depends_on(card.get("depends_on"))

            blockers = [d for d in deps if d in failed]
            if blockers:
                item.update({"status": "blocked", "blocked_by": blockers})
                result.items.append(item)
                result.blocked.append({"card_id": card_id, "blocked_by": blockers})
                _record_blocked_history(result, card_id, blockers, "upstream_failed")
                result.skipped += 1
                failed.add(card_id)
                continue

            unmet = _unsatisfied(card, board_by_id, not allow_unintegrated)
            if unmet:
                item.update({"status": "waiting", "unsatisfied": unmet})
                result.items.append(item)
                result.waiting.append({"card_id": card_id, "unsatisfied": unmet})
                _record_blocked_history(
                    result, card_id,
                    [str(u.get("card_id") or "") for u in unmet if u.get("card_id")],
                    "upstream_not_integrated",
                )
                result.skipped += 1
                continue

            run = _run_card(card, timeout)
            item.update(run)
            result.items.append(item)
            result.ran += 1
            task_id = str(run.get("task_id") or "")
            status = str(run.get("status") or "")

            if status in _SUCCESS_STATES:
                result.succeeded += 1
                if task_id:
                    if auto_merge:
                        _auto_merge(card, task_id, identity_ok, confirmer, result)
                    else:
                        result.pending_merge.append(_pending_merge_entry(card_id, task_id))
            else:
                result.failed += 1
                failed.add(card_id)

        # 模式 A：一波结束即停（merge 是人工例外点，ADR-026 §3.4）
        if not auto_merge:
            remaining = [cid for later in result.waves[wave_index:] for cid in later]
            for cid in remaining:
                result.waiting.append({
                    "card_id": cid,
                    "unsatisfied": [{"reason": "wave_boundary"}],
                })
            break

    return result


def _pending_merge_entry(card_id: str, task_id: str) -> Dict[str, Any]:
    meta = _meta_of(AGENT_GO_DIR / task_id)
    return {
        "card_id": card_id,
        "task_id": task_id,
        "delivery_branch": str(meta.get("delivery_branch") or ""),
        "pr_url": meta.get("pr_url") or None,
        "merge_cmd": f"agent_go merge {task_id}",
    }


def _plan_only(selected: List[dict], board_by_id: Dict[str, dict],
               result: OrchestrateResult, allow_unintegrated: bool) -> None:
    """dry-run：只算波次与依赖状态，不启动任何子进程。"""
    for wave_index, wave in enumerate(result.waves, 1):
        for card_id in wave:
            card = board_by_id.get(card_id)
            if card is None:
                continue
            deps = kanban._normalize_depends_on(card.get("depends_on"))
            item: Dict[str, Any] = {
                "card_id": card_id,
                "title": str(card.get("title") or ""),
                "wave": wave_index,
                "depends_on": deps,
            }
            unmet = _unsatisfied(card, board_by_id, not allow_unintegrated)
            if unmet:
                item.update({"status": "waiting", "unsatisfied": unmet})
                result.waiting.append({"card_id": card_id, "unsatisfied": unmet})
            else:
                item["status"] = "ready"
            result.items.append(item)
