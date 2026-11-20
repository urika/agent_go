"""Spec-Anchored 证据写入：人工完成证明与偏差决议（ADR-025 §2.5、需求 v1.4 §3.5、§3.6）。

本模块只提供两个**追加**入口，供 CLI 命令调用：

  - `agent_go spec check`      → `append_human_check`（人工 `ac_evidence`）
  - `agent_go deviation resolve` → `append_deviation_resolution`（偏差决议事件）

不可越过的边界（与 ADR-025 §2.5 一致）：

  - 本模块不写成功状态：`accepted_delivery` / `status=ACCEPTED_DELIVERY` 只能由
    `delivery.finalize_delivery` 写；这里只追加证据，门（`spec_anchor_gate`）只核验。
  - 人工证明的 `commit_hash` 冻结自交付记录（`meta.delivery_evidence.delivery_commit`，
    回退 `meta.delivery_commit`），调用者不得另填一个 SHA（需求 §3.5）。
  - 偏差决议只追加到 `deviation_resolutions.jsonl`；本模块**不读也不写**
    `deviation.jsonl`——偏差事件的生产者是范围检测，不是这里。
  - 追加是唯一写方式：单次 write + flush + fsync（ADR-025 §2.9）。并行子任务与
    CLI 进程同时写任务目录时，追加文件是唯一低冲突且可审计的方案。

`actor` 的合法来源是 `rbac.resolve_identity`（`<role>:<user>`，token 模式为
`token:<hash8>`，`identity_mode=open` 时为 `local:open`）。本模块只校验它是非空
字符串，不校验格式——格式与身份由 rbac 负责，这里不重复实现。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from .spec import load_spec_snapshot, parse_ac_declarations
from .spec_anchor import AC_EVIDENCE_DIR, HUMAN_EVIDENCE_SOURCE, RESOLUTIONS_FILENAME

logger = logging.getLogger(__name__)

METHOD_HUMAN_CHECK = "human-check"

# §3.6 允许的决议取值。不在此集合内一律拒绝，不静默降级为未处置。
DECISIONS = ("approve", "modify_spec", "reject", "rework", "superseded")

# 单行证据上限（ADR-025 §2.9）：超限视为写入失败，不写半条影响同文件其他行。
MAX_LINE_BYTES = 64 * 1024

# 校验冻结 commit 时的 git 超时（秒）。
GIT_TIMEOUT = 10

_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_AC_ID_RE = re.compile(r"^AC-(\d+)$", re.IGNORECASE)


# ─── 内部工具 ────────────────────────────────────────────────────────

def _read_meta(task_root: Path) -> dict[str, Any]:
    """读取 `<task_dir>/meta.json`，必须是 JSON 对象。读不到/坏 JSON 一律失败。"""
    path = task_root / "meta.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"读取 meta.json 失败: {path}（{exc}）") from exc
    except ValueError as exc:
        raise ValueError(f"meta.json 不是合法 JSON: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"meta.json 不是 JSON 对象: {path}")
    return data


def _load_anchored_meta(task_root: Path) -> dict[str, Any]:
    """读取 meta 并要求 `spec_mode == "anchored"`（非锚定任务不写规格证据）。"""
    meta = _read_meta(task_root)
    spec_mode = str(meta.get("spec_mode") or "off")
    if spec_mode != "anchored":
        raise ValueError(f"任务不是锚定模式（spec_mode={spec_mode!r}），拒绝写入规格证据")
    return meta


def _canonical_ac_id(ac_id: Any) -> str:
    """把 `ac-1` / `AC-1` / `AC-001` 归一化成解析器的规范形式 `AC-001`。"""
    if not isinstance(ac_id, str) or not ac_id.strip():
        raise ValueError("ac_id 必须是非空字符串")
    raw = ac_id.strip()
    match = _AC_ID_RE.match(raw)
    if match:
        return f"AC-{int(match.group(1)):03d}"
    return raw


def _find_declaration(task_root: Path, meta: dict[str, Any], ac_id: Any) -> dict[str, Any]:
    """按快照里的 §5 声明查找该 AC。快照不可用、AC 未声明都失败。"""
    snapshot = load_spec_snapshot(task_root, meta)
    if not snapshot.get("ok") or snapshot.get("data") is None:
        raise ValueError(f"规格快照不可用：{snapshot.get('reason') or '未知原因'}")
    text = snapshot["data"].decode("utf-8", errors="replace")
    declarations, _ = parse_ac_declarations(text)
    wanted = _canonical_ac_id(ac_id)
    for declaration in declarations:
        if str(declaration.get("ac_id") or "") == wanted:
            return declaration
    raise ValueError(f"规格 §5 没有声明 {wanted}")


def _frozen_delivery_commit(meta: dict[str, Any]) -> str:
    """取任务侧冻结的交付 SHA。

    优先 `meta.delivery_evidence.delivery_commit`（ADR-025 §2.6 的持久化记录），
    仅在 `delivery_evidence` 不是 dict 时回退 `meta.delivery_commit`（投影字段）。
    两者都没有即失败：人工证明必须绑定一个真实的交付版本。
    """
    evidence = meta.get("delivery_evidence")
    if isinstance(evidence, dict):
        frozen = evidence.get("delivery_commit")
    else:
        frozen = meta.get("delivery_commit")
    if not isinstance(frozen, str) or not frozen.strip():
        raise ValueError("交付记录缺少冻结的 delivery_commit，无法写入人工证明")
    return frozen.strip()


def _verify_commit_is_commit(repo: Any, sha: str) -> None:
    """`git cat-file -e <sha>^{commit}`：仓库里必须存在该提交对象。"""
    if not _SHA_RE.match(sha):
        raise ValueError(f"commit 不是合法的 Git 对象名: {sha!r}")
    try:
        proc = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"无法在 {repo} 校验 commit {sha}（{exc}）") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        raise ValueError(
            f"commit 对象不存在或不是提交: {sha}（cwd={repo}"
            + (f"，git: {detail[-1]}" if detail else "")
            + "）"
        )


def _require_nonempty_str(value: Any, field_name: str) -> str:
    """非空字符串字段（actor / deviation_id / spec_hash）。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} 必须是非空字符串")
    return value.strip()


def _resolve_at(at: Optional[str]) -> str:
    """`at` 缺省为本地当前时间（秒精度 ISO 8601）；给了就必须是非空字符串。"""
    if at is None:
        return datetime.now().isoformat(timespec="seconds")
    if not isinstance(at, str) or not at.strip():
        raise ValueError("at 必须是非空字符串（ISO 8601）")
    return at.strip()


def _normalize_note(note: Any) -> Optional[str]:
    """note 归一化为去空白字符串；空即 None（human-check 有效要求 note 非空，由门判定）。"""
    if note is None:
        return None
    return str(note).strip() or None


def _normalize_evidence_ids(evidence_ids: Optional[Iterable[str]]) -> list[str]:
    """evidence_ids 归一化为 list[str]：单字符串按一个元素处理（不拆字符），空项丢弃。"""
    if evidence_ids is None:
        return []
    if isinstance(evidence_ids, str):
        raw: list[Any] = [evidence_ids]
    else:
        raw = list(evidence_ids)
    normalized: list[str] = []
    for item in raw:
        value = str(item).strip() if isinstance(item, str) else str(item)
        if value:
            normalized.append(value)
    return normalized


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    """追加一行 JSON：mkdir → 单次 write → flush → fsync（ADR-025 §2.9）。"""
    payload = json.dumps(record, ensure_ascii=False)
    size = len(payload.encode("utf-8"))
    if size > MAX_LINE_BYTES:
        raise ValueError(f"单行记录 {size} 字节超过 {MAX_LINE_BYTES} 上限（{path.name}）")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(payload + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        raise ValueError(f"追加写入失败 {path}（{exc}）") from exc


# ─── 人工完成证明（§3.5 / REQ-010） ──────────────────────────────────

def append_human_check(
    task_dir: Any,
    ac_id: str,
    note: Optional[str],
    actor: str,
    repo: Optional[Any] = None,
    commit_hash: Optional[str] = None,
    at: Optional[str] = None,
) -> dict[str, Any]:
    """追加一条 `human-check` 完成证明到 `ac_evidence/human.jsonl`，返回该记录。

    前置条件（任一不满足即 ValueError，不写任何内容）：
      - `<task_dir>/meta.json` 是 JSON 对象且 `spec_mode == "anchored"`；
      - 规格快照可用（`load_spec_snapshot` 通过：哈希、规范指针、字节一致）；
      - 该 AC 在快照 §5 中声明且 `method == "human-check"`（声明为命令的 AC、
        未声明的 AC 都拒绝——人工证明不能替代命令验收）；
      - 交付版本已冻结（`delivery_evidence.delivery_commit`，回退 `meta.delivery_commit`）；
        调用者若传 `commit_hash`，必须与冻结值相等，不接受另填；
      - `actor` 非空字符串。

    `repo` 非空时用 `git cat-file -e <sha>^{commit}` 核对冻结 SHA 在该仓库里确为提交。
    `at` 缺省为本地当前时间（秒精度）。

    人工检查不按验证循环的 attempt 划分：`attempt` 固定记 1，使事实层「同 AC 同哈希
    取 attempt 最大者」对人工证明保持确定性（人手检查没有重试序列）。
    """
    task_root = Path(task_dir)
    meta = _load_anchored_meta(task_root)

    declaration = _find_declaration(task_root, meta, ac_id)
    method = str(declaration.get("method") or "")
    if method != METHOD_HUMAN_CHECK:
        raise ValueError(
            f"{declaration.get('ac_id')} 的绑定方式是 {method or 'unknown'}，不是 human-check，"
            "不能用人工证明代替命令验收"
        )

    frozen = _frozen_delivery_commit(meta)
    if commit_hash is not None:
        supplied = str(commit_hash).strip()
        if not supplied:
            raise ValueError("commit_hash 不能为空字符串")
        if supplied != frozen:
            raise ValueError(
                f"调用者提供的 commit {supplied} 与冻结的交付 commit {frozen} 不一致，"
                "人工证明只能绑定被检查的交付版本"
            )
    commit = frozen
    if repo is not None:
        _verify_commit_is_commit(repo, commit)

    actor_value = _require_nonempty_str(actor, "actor")
    at_value = _resolve_at(at)

    record: dict[str, Any] = {
        "evidence_id": "ev-" + os.urandom(8).hex(),
        "ac_id": str(declaration.get("ac_id") or ""),
        "spec_hash": meta.get("spec_hash"),
        "method": METHOD_HUMAN_CHECK,
        "command": None,
        "result": "passed",
        # 人工检查不按 attempt 划分（固定 1，见 docstring）。
        "attempt": 1,
        "verification_result_id": None,
        "commit_hash": commit,
        "actor": actor_value,
        "at": at_value,
        "note": _normalize_note(note),
    }
    _append_jsonl(task_root / AC_EVIDENCE_DIR / f"{HUMAN_EVIDENCE_SOURCE}.jsonl", record)
    logger.info("[anchor_commands] 人工证明已追加 %s → %s", record["ac_id"], record["evidence_id"])
    return record


# ─── 偏差决议（§3.6 / REQ-011） ──────────────────────────────────────

def append_deviation_resolution(
    task_dir: Any,
    deviation_id: str,
    decision: str,
    note: Optional[str],
    actor: str,
    spec_hash: str,
    evidence_ids: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """追加一条偏差决议到 `deviation_resolutions.jsonl`，返回该记录。

    决议是追加事件，不改写偏差本身：同一 `deviation_id` 有多条决议时，以文件追加
    顺序的最后一条为准（时间戳不参与排序）。本函数不读、不写 `deviation.jsonl`，
    也不改 Plan / 规格 / KnowledgeStore。

    `decision` 只接受 §3.6 的五个取值；`evidence_ids` 归一化为 `list[str]`；
    `actor`、`spec_hash`、`deviation_id` 必须是非空字符串（`approve` 的解除条件
    需要 `spec_hash` 等于当前哈希，因此空哈希不可写）。
    """
    task_root = Path(task_dir)
    deviation = _require_nonempty_str(deviation_id, "deviation_id")
    decision_value = str(decision or "").strip()
    if decision_value not in DECISIONS:
        raise ValueError(
            f"决议取值非法: {decision!r}（只允许 {' / '.join(DECISIONS)}）"
        )
    hash_value = _require_nonempty_str(spec_hash, "spec_hash")
    actor_value = _require_nonempty_str(actor, "actor")

    record: dict[str, Any] = {
        "resolution_id": "res-" + os.urandom(8).hex(),
        "deviation_id": deviation,
        "decision": decision_value,
        "evidence_ids": _normalize_evidence_ids(evidence_ids),
        "spec_hash": hash_value,
        "actor": actor_value,
        "at": _resolve_at(None),
        "note": str(note or "").strip(),
    }
    _append_jsonl(task_root / RESOLUTIONS_FILENAME, record)
    logger.info("[anchor_commands] 偏差决议已追加 %s → %s", deviation, record["resolution_id"])
    return record
