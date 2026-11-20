"""Spec-Anchored 交付门：事实加载与纯函数判定（ADR-025 Accepted 2026-11-20）。

边界（与 ADR-025 一致）：
  - `load_anchor_facts` 是唯一读快照、AC 证据、偏差与决议的地方；
  - `check_delivery_scope` 是唯一做 git 复核并追加范围偏差的地方（L4，§2.6 / §3.9）；
  - `spec_anchor_gate` 无 I/O、无模型，只消费封闭事实；
  - 门不读 `spec_hash_verified` 决定通过与否（它只用于失真检查）；
  - 门不消费任何供给产物（N5 样例、instance 历史、asset 卡等）。

非锚定任务不进入本模块的门；调用方必须先按 `spec.resolve_spec_mode` 判定。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .deviation import DeviationEvent, write as write_deviation_event
from .spec import (
    find_scope_violations,
    load_spec_snapshot,
    parse_ac_declarations,
    parse_scope_declaration,
    parse_spec,
)

logger = logging.getLogger(__name__)

AC_EVIDENCE_DIR = "ac_evidence"
DEVIATION_FILENAME = "deviation.jsonl"
RESOLUTIONS_FILENAME = "deviation_resolutions.jsonl"
HUMAN_EVIDENCE_SOURCE = "human"

# ADR-025 §3.6：只有这三类偏差会因未处置而阻断。
BLOCKING_DEVIATION_TYPES = ("spec_deviation", "acceptance_gap", "architecture_deviation")

_DECISIONS = {"approve", "modify_spec", "reject", "rework", "superseded"}

_DELIVERY_ROUTES = {"pending", "pr", "merge"}


@dataclass
class AnchorFacts:
    """封闭事实结构（ADR-025 §2.3）。加载器不得增删字段。"""

    spec_mode: str = "off"
    spec_hash: str = ""
    spec_snapshot: str = ""
    snapshot_ok: bool = False
    ac_declarations: list[dict[str, Any]] = field(default_factory=list)
    ac_evidence: list[dict[str, Any]] = field(default_factory=list)
    verification_results: list[dict[str, Any]] = field(default_factory=list)
    deviations: list[dict[str, Any]] = field(default_factory=list)
    resolutions: list[dict[str, Any]] = field(default_factory=list)
    scope_status: str = "unknown"
    scope_changed_paths: list[str] = field(default_factory=list)
    scope_base_commit: str = ""
    scope_delivery_commit: str = ""
    delivery_evidence_status: str = "missing"
    delivery_evidence: Optional[dict[str, Any]] = None
    pr_head_sha: Optional[str] = None
    trace_status: str = "incomplete"
    delivery_status: str = ""
    spec_hash_verified: Optional[str] = None

    @property
    def anchored(self) -> bool:
        return self.spec_mode == "anchored"


# ─── I/O：事实加载 ────────────────────────────────────────────────────

def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        logger.warning("[spec_anchor] 读取失败 %s: %s", path, exc)
        return {}


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    """按行读取追加事件。坏行跳过并记 warning，不影响其他行。"""
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.warning("[spec_anchor] 读取失败 %s: %s", path, exc)
        return []
    for lineno, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            logger.warning("[spec_anchor] 坏行跳过 %s:%d", path, lineno)
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _evidence_sources(meta: dict[str, Any]) -> list[str]:
    """按 meta.results 的子任务顺序，human 最后（ADR-025 §2.9）。"""
    sources: list[str] = []
    for result in meta.get("results") or []:
        if not isinstance(result, dict):
            continue
        # 现网 results 使用 subtask_id；resume/bench 兼容 sub_id 与 id。
        sub_id = str(
            result.get("sub_id") or result.get("id") or result.get("subtask_id") or ""
        ).strip()
        if sub_id:
            sources.append(f"sub-{sub_id}")
    sources.append(HUMAN_EVIDENCE_SOURCE)
    return sources


def _load_ac_evidence(task_dir: Path, meta: dict[str, Any]) -> list[dict[str, Any]]:
    directory = Path(task_dir) / AC_EVIDENCE_DIR
    records: list[dict[str, Any]] = []
    for source in _evidence_sources(meta):
        records.extend(_load_jsonl(directory / f"{source}.jsonl"))

    # evidence_id 重复 → 该 id 的全部记录无效（ADR §2.9）
    counts: dict[str, int] = {}
    for record in records:
        evidence_id = str(record.get("evidence_id") or "")
        if not evidence_id:
            record["_invalid"] = True
            continue
        counts[evidence_id] = counts.get(evidence_id, 0) + 1
    for record in records:
        evidence_id = str(record.get("evidence_id") or "")
        if evidence_id and counts.get(evidence_id, 0) > 1:
            record["_invalid"] = True
    return records


def acceptance_manifest_drifted(meta: dict[str, Any], task_dir: Optional[Any]) -> bool:
    """冻结验收件是否已偏离 `meta.acceptance` 记录的 sha256（ADR-025 §2.10）。

    spec_test（ADR-012）产生的 `acceptance` 结果要能作为 AC 证据，前提之一是
    冻结 manifest 的 sha256 未变。没有可对照的冻结记录（spec_test 未启用）返回
    False——没有 manifest 就没有可核对的绑定；记录存在但文件缺失、或哈希不符返回
    True，此时属于 acceptance 的结果不得再充当证据。
    """
    block = meta.get("acceptance")
    if not isinstance(block, dict):
        return False
    fingerprints = block.get("sha256")
    if not isinstance(fingerprints, dict) or not fingerprints:
        return False
    if task_dir is None:
        return True  # 有记录却无从核对 → 按失真处理（fail-closed）
    try:
        from .spec_test import FILES_DIRNAME, acceptance_root
    except Exception:  # noqa: BLE001 - 导入失败不得让事实层崩溃
        return True
    root = acceptance_root(Path(task_dir)) / FILES_DIRNAME
    for rel, expected in fingerprints.items():
        try:
            actual = hashlib.sha256((root / str(rel)).read_bytes()).hexdigest()
        except OSError:
            return True
        if actual != str(expected):
            return True
    return False


# §2.10：这两类结果不是通过证据（恢复动作 / LLM 结论），不进 AC 核验。
_NON_EVIDENCE_TYPES = ("acceptance_restore", "semantic_advisory")


def _flatten_verification_results(
    meta: dict[str, Any], acceptance_drifted: bool = False,
) -> list[dict[str, Any]]:
    """把 results[].verification_results[] 展平为任务级列表（ADR §2.9）。

    `type` 不进封闭字段（§2.9），但 §2.10 的可用性在这里落地：恢复动作与语义
    结论一律标 `_invalid`；冻结件哈希已偏离时，acceptance 来源的结果同样失效。
    """
    flat: list[dict[str, Any]] = []
    for result in meta.get("results") or []:
        if not isinstance(result, dict):
            continue
        for entry in result.get("verification_results") or []:
            if not isinstance(entry, dict):
                continue
            entry_type = str(entry.get("type") or "")
            invalid = not (entry.get("verification_result_id") and entry.get("commit_hash"))
            if entry_type in _NON_EVIDENCE_TYPES:
                invalid = True
            if entry_type == "acceptance" and acceptance_drifted:
                invalid = True
            row = {
                "verification_result_id": entry.get("verification_result_id"),
                "command": entry.get("command"),
                "exit_code": entry.get("exit_code"),
                "attempt": entry.get("attempt"),
                "commit_hash": entry.get("commit_hash"),
                "_invalid": invalid,
            }
            flat.append(row)

    counts: dict[str, int] = {}
    for row in flat:
        result_id = str(row.get("verification_result_id") or "")
        if result_id:
            counts[result_id] = counts.get(result_id, 0) + 1
    for row in flat:
        result_id = str(row.get("verification_result_id") or "")
        if result_id and counts.get(result_id, 0) > 1:
            row["_invalid"] = True
    return flat


def parse_delivery_evidence(meta: dict[str, Any]) -> tuple[str, Optional[dict[str, Any]]]:
    """校验 meta.delivery_evidence，返回 (status, record)。

    status ∈ {valid, invalid, missing}；任何字段缺失、投影字段冲突或
    route 与 merge 结构不匹配都判 invalid（ADR §2.6）。
    """
    record = meta.get("delivery_evidence")
    if not isinstance(record, dict) or not record:
        return "missing", None

    required = ("attempt_id", "route", "delivery_branch", "delivery_commit", "recorded_at")
    if any(not record.get(key) for key in required):
        return "invalid", record
    if record.get("route") not in _DELIVERY_ROUTES:
        return "invalid", record

    delivery_commit = str(record.get("delivery_commit") or "")
    # 兼容投影字段必须与记录一致
    projections = {
        "delivery_commit": delivery_commit,
        "pr_head_sha": record.get("pr_head_sha"),
        "explicit_merge_commit": (record.get("merge") or {}).get("explicit_merge_commit")
        if isinstance(record.get("merge"), dict) else None,
    }
    for key, expected in projections.items():
        if key in meta and meta.get(key) and expected and str(meta.get(key)) != str(expected):
            return "invalid", record

    route = record.get("route")
    merge = record.get("merge")
    if route == "pr":
        if merge is not None:
            return "invalid", record
        if not record.get("pr_url"):
            return "invalid", record
        if str(record.get("pr_head_sha") or "") != delivery_commit:
            return "invalid", record
    elif route == "merge":
        if not isinstance(merge, dict):
            return "invalid", record
        kind = merge.get("kind")
        if kind not in ("two_parent", "fast_forward"):
            return "invalid", record
        if kind == "two_parent":
            if not merge.get("explicit_merge_commit") or not merge.get("target_tip_sha"):
                return "invalid", record
            if str(merge.get("second_parent_sha") or "") != delivery_commit:
                return "invalid", record
            if not merge.get("first_parent_sha"):
                return "invalid", record
        else:
            if str(merge.get("explicit_merge_commit") or "") != delivery_commit:
                return "invalid", record
            if merge.get("first_parent_sha") or merge.get("second_parent_sha"):
                return "invalid", record
    return "valid", record


def load_anchor_facts(
    task_dir: Path,
    scope_result: Optional[dict[str, Any]] = None,
    meta: Optional[dict[str, Any]] = None,
) -> AnchorFacts:
    """读取锚定任务的全部交付事实。不修改交付状态。"""
    task_root = Path(task_dir)
    if meta is None:
        meta = _load_json(task_root / "meta.json")

    spec_mode = str(meta.get("spec_mode") or "off")
    spec_hash = str(meta.get("spec_hash") or "")
    snapshot = load_spec_snapshot(task_root, meta)

    declarations: list[dict[str, Any]] = []
    if snapshot.get("ok") and snapshot.get("data") is not None:
        text = snapshot["data"].decode("utf-8", errors="replace")
        declarations, _ = parse_ac_declarations(text)

    trace = meta.get("traceability")
    trace_status = str((trace or {}).get("status") or "incomplete") if isinstance(trace, dict) else "incomplete"

    scope = scope_result or {}
    evidence_status, evidence = parse_delivery_evidence(meta)

    return AnchorFacts(
        spec_mode=spec_mode,
        spec_hash=spec_hash,
        spec_snapshot=str(meta.get("spec_snapshot") or ""),
        snapshot_ok=bool(snapshot.get("ok")),
        ac_declarations=declarations,
        ac_evidence=_load_ac_evidence(task_root, meta),
        verification_results=_flatten_verification_results(
            meta, acceptance_manifest_drifted(meta, task_root)),
        deviations=_load_jsonl(task_root / DEVIATION_FILENAME),
        resolutions=_load_jsonl(task_root / RESOLUTIONS_FILENAME),
        scope_status=str(scope.get("status") or "unknown"),
        scope_changed_paths=list(scope.get("changed_paths") or []),
        scope_base_commit=str(scope.get("base_commit") or ""),
        scope_delivery_commit=str(scope.get("delivery_commit") or ""),
        delivery_evidence_status=evidence_status,
        delivery_evidence=evidence,
        pr_head_sha=meta.get("pr_head_sha") or None,
        trace_status=trace_status,
        delivery_status=str(meta.get("status") or ""),
        spec_hash_verified=meta.get("spec_hash_verified") or None,
    )


# ─── L4：交付身份与范围检测（ADR-025 §2.6 / 需求 v1.4 §3.9） ──────────

_GIT_TIMEOUT = 10


def _now_iso() -> str:
    return datetime.now().isoformat()


def _new_attempt_id() -> str:
    return f"att-{datetime.now().strftime('%Y%m%dT%H%M%S')}-{os.urandom(4).hex()}"


def record_delivery_evidence(
    meta: dict[str, Any],
    *,
    route: str,
    delivery_commit: str,
    delivery_branch: str,
    attempt_id: Optional[str] = None,
    pr_url: Optional[str] = None,
    pr_head_sha: Optional[str] = None,
    pr_base_sha: Optional[str] = None,
    merge: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """写入本次交付尝试的 DeliveryEvidence 及其投影字段（纯内存，不写文件）。

    记录结构按 ADR-025 §2.6：route / delivery_commit / pr_head_sha / pr_base /
    merge / recorded_at。写完后用 `parse_delivery_evidence` 自校验：字段缺失、
    route 与 merge 结构不匹配或投影字段冲突都抛 ValueError（fail-closed），
    调用方不得把无效记录写进 meta.json。
    """
    if route not in _DELIVERY_ROUTES:
        raise ValueError(f"未知交付路由: {route}")

    record: dict[str, Any] = {
        "attempt_id": attempt_id or _new_attempt_id(),
        "route": route,
        "delivery_branch": delivery_branch,
        "delivery_commit": delivery_commit,
        "pr_url": pr_url,
        "pr_head_sha": pr_head_sha,
        "pr_base_sha": pr_base_sha,
        "merge": merge,
        "recorded_at": _now_iso(),
    }
    meta["delivery_evidence"] = record
    meta["delivery_commit"] = delivery_commit
    if pr_head_sha is not None:
        meta["pr_head_sha"] = pr_head_sha
    if merge:
        meta["explicit_merge_commit"] = merge.get("explicit_merge_commit")

    status, _ = parse_delivery_evidence(meta)
    if status != "valid":
        raise ValueError(f"交付记录无效（{status}）：route={route} commit={delivery_commit}")
    return record


def _git(repo: Any, args: list[str]) -> Optional[subprocess.CompletedProcess]:
    """在 repo 内跑一条 git 命令；任何 OSError/超时都返回 None（调用方判 unknown）。"""
    try:
        return subprocess.run(
            ["git"] + args, cwd=str(repo), capture_output=True, timeout=_GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("[spec_anchor] git %s 执行失败: %s", " ".join(args), exc)
        return None


def _git_text(repo: Any, args: list[str]) -> Optional[str]:
    """跑 git 并返回去空白的 stdout；非零退出或异常返回 None。"""
    proc = _git(repo, args)
    if proc is None or proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace").strip()


def _commit_exists(repo: Any, sha: str) -> bool:
    """`git cat-file -e <sha>^{commit}`：对象存在且可解析为 commit。"""
    if not sha:
        return False
    proc = _git(repo, ["cat-file", "-e", f"{sha}^{{commit}}"])
    return proc is not None and proc.returncode == 0


# ADR-025 §2.11：Git 对象缺失时补一次定向 fetch，仍不可解析才判 unknown。
_FETCH_REMOTE_CANDIDATES = ("origin",)
_OBJECT_FETCH_TIMEOUT = 30


def _fetch_missing_object(repo: Any, sha: str, remote: Optional[str] = None) -> bool:
    """按记录中的 SHA 执行一次 `git fetch --no-tags <remote> <sha>`（§2.11）。

    只在该对象确实无法解析时调用；成功返回 True。浅克隆、未 fetch 是最常见的
    对象缺失原因，补拉一次即可判定，不必把任务推到 unknown。任何异常按失败返回，
    由调用方继续 fail-closed。
    """
    if not sha:
        return False
    remotes = [remote] if remote else list(_FETCH_REMOTE_CANDIDATES)
    for name in remotes:
        if not name:
            continue
        try:
            proc = subprocess.run(
                ["git", "fetch", "--no-tags", str(name), sha],
                cwd=str(repo), capture_output=True, timeout=_OBJECT_FETCH_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("[spec_anchor] 定向 fetch %s 失败: %s", sha[:12], exc)
            continue
        if proc.returncode == 0 and _commit_exists(repo, sha):
            logger.info("[spec_anchor] 定向 fetch 补回对象 %s（remote=%s）", sha[:12], name)
            return True
    return False


def _ensure_commit(repo: Any, sha: str, remote: Optional[str] = None) -> bool:
    """对象可解析 → True；否则补一次定向 fetch 再判定（§2.11）。"""
    if not sha:
        return False
    if _commit_exists(repo, sha):
        return True
    if not _fetch_missing_object(repo, sha, remote):
        return False
    return _commit_exists(repo, sha)


def _merge_parents(repo: Any, sha: str) -> Optional[list[str]]:
    """读 merge commit 的 parent 列表；对象不存在或输出异常返回 None。"""
    if not sha:
        return None
    text = _git_text(repo, ["rev-list", "--parents", "-n", "1", sha])
    if not text:
        return None
    parts = text.split()
    if not parts or parts[0] != sha:
        return None
    return parts[1:]


def _route_verified(repo: Any, record: dict[str, Any], delivery_commit: str) -> bool:
    """按 route 核对交付凭证（§3.9 判定规则）。任何不符都返回 False → unknown。"""
    route = str(record.get("route") or "")
    if route == "pending":
        # 尚未 PR / merge：只能认本地 delivery branch HEAD
        head = _git_text(repo, ["rev-parse", "--verify", str(record.get("delivery_branch") or "")])
        return bool(head) and head == delivery_commit
    if route == "pr":
        # PR 路径：PR head OID 必须等于冻结 SHA（parse_delivery_evidence 已查，这里再守一遍）
        return str(record.get("pr_head_sha") or "") == delivery_commit
    if route != "merge":
        return False
    merge = record.get("merge")
    if not isinstance(merge, dict):
        return False
    kind = merge.get("kind")
    explicit = str(merge.get("explicit_merge_commit") or "")
    if kind == "two_parent":
        parents = _merge_parents(repo, explicit)
        if parents is None or len(parents) != 2:
            return False
        if parents[0] != str(merge.get("first_parent_sha") or ""):
            return False
        return parents[1] == delivery_commit
    if kind == "fast_forward":
        if explicit != delivery_commit:
            return False
        return not merge.get("first_parent_sha") and not merge.get("second_parent_sha")
    return False


def _parse_name_status(payload: bytes) -> Optional[list[tuple[str, str]]]:
    """解析 `git diff --name-status -z` 输出（NUL 分隔，状态在前、路径在后）。

    `--no-renames` 下不应出现 R/C；为防御异常输出仍按两个路径消费（新旧路径都要在
    范围内）。token 结构不完整返回 None → 调用方判 unknown，绝不猜。
    """
    tokens = payload.split(b"\x00")
    while tokens and not tokens[-1]:
        tokens.pop()

    entries: list[tuple[str, str]] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx].decode("utf-8", errors="replace").strip()
        idx += 1
        if not status or idx >= len(tokens):
            return None
        if status[0] in ("R", "C"):
            if idx + 1 >= len(tokens):
                return None
            old_path = tokens[idx].decode("utf-8", errors="replace")
            new_path = tokens[idx + 1].decode("utf-8", errors="replace")
            idx += 2
            entries.append((status, old_path))
            entries.append((status, new_path))
            continue
        entries.append((status, tokens[idx].decode("utf-8", errors="replace")))
        idx += 1
    return entries


def _name_status(repo: Any, base_commit: str, delivery_commit: str) -> Optional[list[tuple[str, str]]]:
    """固定 diff：`git diff --name-status -z --no-renames <base> <delivery>`（§2.6）。"""
    proc = _git(
        repo,
        ["diff", "--name-status", "-z", "--no-renames", base_commit, delivery_commit],
    )
    if proc is None or proc.returncode != 0:
        return None
    return _parse_name_status(proc.stdout)


def _scope_text(
    meta: dict[str, Any],
    task_dir: Optional[Any],
    spec_snapshot: Optional[Any],
) -> Optional[str]:
    """取 §3 文本：优先用调用方给的快照，否则按 meta 指针读权威快照（校验不过 → None）。"""
    if spec_snapshot is not None:
        if isinstance(spec_snapshot, bytes):
            return spec_snapshot.decode("utf-8", errors="replace")
        if isinstance(spec_snapshot, dict):
            data = spec_snapshot.get("data")
            if not spec_snapshot.get("ok") or data is None:
                return None
            if isinstance(data, bytes):
                return data.decode("utf-8", errors="replace")
            return str(data)
        return str(spec_snapshot)
    if task_dir is None:
        return None
    snapshot = load_spec_snapshot(Path(task_dir), meta)
    if not snapshot.get("ok") or snapshot.get("data") is None:
        logger.warning("[spec_anchor] 范围检测读快照失败: %s", snapshot.get("reason"))
        return None
    return snapshot["data"].decode("utf-8", errors="replace")


@dataclass
class _ScopeDeviationEvent(DeviationEvent):
    """范围偏差事件：在标准 DeviationEvent 上追加 `deviation_id`（§3.9 / REQ-016）。

    `agent_go.deviation.DeviationEvent` 没有 `deviation_id` 字段（其历史消费者按
    `_event_type` 识别），而范围偏差必须带唯一 ID 才能被决议处置。本子类只补一个
    字段，写盘仍走 `deviation.write`（asdict 因此带上该字段），不改动 deviation.py。
    """

    deviation_id: str = ""


def _append_scope_deviation(
    task_dir: Any,
    meta: dict[str, Any],
    violations: list[str],
    base_commit: str,
    delivery_commit: str,
) -> None:
    """越界时追加恰好一条 architecture_deviation；任务级归因（subtask_id=""）。"""
    listing = ", ".join(sorted(violations))
    event = _ScopeDeviationEvent(
        deviation_id="dev-" + os.urandom(6).hex(),
        task_id=str(meta.get("task_id") or ""),
        subtask_id="",
        deviation_type="architecture_deviation",
        root_cause_category="decomposition_error",
        summary=f"交付范围越界（任务级）：{listing}",
        evidence=(
            f"越界路径: {sorted(violations)}; "
            f"base_commit={base_commit} delivery_commit={delivery_commit}"
        ),
        failure_pattern="scope_violation",
        requires_approval=True,
        spec_rewrite_required=False,
    )
    write_deviation_event(Path(task_dir) / DEVIATION_FILENAME, event)


def check_delivery_scope(
    meta: dict[str, Any],
    repo: Any,
    task_dir: Optional[Any] = None,
    spec_snapshot: Optional[Any] = None,
) -> dict[str, Any]:
    """交付前任务级范围检测（ScopeResult）。

    返回 {"status", "base_commit", "delivery_commit", "delivery_evidence_status",
    "delivery_evidence", "changed_paths"}，`status ∈ {pass, violation, unknown}`。
    任何无法判定（记录无效、对象不存在、route 凭证不符、ref 读不到、diff 失败、
    §3 声明不可解析）都返回 unknown 并阻断锚定交付——不 fail-open。

    越界时若给了 task_dir，追加一条 `architecture_deviation`（带新 deviation_id）。
    diff 固定为 `base_commit..delivery_commit`：不比较 base 与 explicit_merge_commit
    的整棵树，因此 target 分支在任务期间前进不会污染本任务的变更集。
    """
    meta = meta if isinstance(meta, dict) else {}
    base_commit = str(meta.get("base_commit") or "")
    evidence_status, record = parse_delivery_evidence(meta)
    recorded = record if isinstance(record, dict) else {}
    delivery_commit = str(recorded.get("delivery_commit") or meta.get("delivery_commit") or "")

    def _unknown(reason: str) -> dict[str, Any]:
        logger.debug("[spec_anchor] 范围判定 unknown: %s", reason)
        return {
            "status": "unknown",
            "base_commit": base_commit,
            "delivery_commit": delivery_commit,
            "delivery_evidence_status": evidence_status,
            "delivery_evidence": record,
            "changed_paths": [],
        }

    if evidence_status != "valid" or not recorded:
        return _unknown(f"delivery_evidence_{evidence_status}")
    if not base_commit or not delivery_commit:
        return _unknown("base_commit/delivery_commit 缺失")
    remote = str(meta.get("remote_url") or "") or None
    for sha in (base_commit, delivery_commit):
        # §2.11：对象缺失先按记录的 SHA 定向 fetch 一次，仍不可解析才 unknown。
        if _commit_exists(repo, sha):
            continue
        if not _ensure_commit(repo, sha, remote):
            return _unknown(f"commit_{sha[:12]}_不可解析")
    if not _route_verified(repo, recorded, delivery_commit):
        return _unknown(f"route_{recorded.get('route')}_凭证不符")

    text = _scope_text(meta, task_dir, spec_snapshot)
    if text is None:
        return _unknown("规格快照不可用")
    spec = parse_spec(text)
    if spec is None:
        return _unknown("规格不可解析")
    declaration = parse_scope_declaration(spec.scope or "")
    if declaration.get("errors") or not declaration.get("in_scope"):
        return _unknown("§3 范围声明不可用")

    entries = _name_status(repo, base_commit, delivery_commit)
    if entries is None:
        return _unknown("范围 diff 失败")

    changed_paths = [path for _status, path in entries]
    violations = find_scope_violations(
        changed_paths, declaration["in_scope"], declaration.get("do_not_touch") or [],
    )
    if violations and task_dir is not None:
        _append_scope_deviation(task_dir, meta, violations, base_commit, delivery_commit)
    # ADR-025 §7 决定 2：范围检测摘要写 events.jsonl，供排障；不参与判定。
    if task_dir is not None:
        from .events import emit_event
        emit_event(
            str(task_dir), "scope_check",
            status="violation" if violations else "pass",
            changed_count=len(changed_paths),
            violation_count=len(violations),
            base_commit=base_commit,
            delivery_commit=delivery_commit,
            route=recorded.get("route"),
            evidence_status=evidence_status,
        )
    return {
        "status": "violation" if violations else "pass",
        "base_commit": base_commit,
        "delivery_commit": delivery_commit,
        "delivery_evidence_status": evidence_status,
        "delivery_evidence": record,
        "changed_paths": changed_paths,
    }


# ─── 纯函数：门 ──────────────────────────────────────────────────────

def _attempt_of(record: dict[str, Any], fallback: int) -> int:
    raw = record.get("attempt", fallback)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback


def _last_evidence(evidence: list[dict[str, Any]], ac_id: str, spec_hash: str) -> Optional[dict[str, Any]]:
    """同一 AC、同一哈希下 attempt 最大的一条；同 attempt 以追加顺序后者为准。"""
    candidates = [
        (idx, record)
        for idx, record in enumerate(evidence)
        if str(record.get("ac_id") or "") == ac_id
        and str(record.get("spec_hash") or "") == spec_hash
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda item: (_attempt_of(item[1], -1), item[0]))[1]


def _find_result(facts: AnchorFacts, result_id: str) -> Optional[dict[str, Any]]:
    for row in facts.verification_results:
        if row.get("_invalid"):
            continue
        if str(row.get("verification_result_id") or "") == result_id:
            return row
    return None


def _evidence_valid(facts: AnchorFacts, record: dict[str, Any], declaration: dict[str, Any]) -> bool:
    if record.get("_invalid"):
        return False
    if str(record.get("spec_hash") or "") != facts.spec_hash:
        return False
    if str(record.get("result") or "") != "passed":
        return False
    method = str(record.get("method") or "")
    if method != declaration.get("method"):
        return False
    if method == "human-check":
        if not all(record.get(key) for key in ("actor", "at", "note", "commit_hash")):
            return False
        return not record.get("verification_result_id")
    if method != "command":
        return False
    expected_command = str(declaration.get("command") or "")
    if not expected_command:
        return False
    result_id = str(record.get("verification_result_id") or "")
    if not result_id:
        return False
    result = _find_result(facts, result_id)
    if result is None:
        return False
    if str(result.get("command") or "") != expected_command:
        return False
    if str(result.get("commit_hash") or "") != str(record.get("commit_hash") or ""):
        return False
    exit_code = result.get("exit_code")
    if not isinstance(exit_code, (int, str)):
        return False
    try:
        return int(exit_code) == 0
    except (TypeError, ValueError):
        return False


def _proof_ok(facts: AnchorFacts, declaration: dict[str, Any]) -> bool:
    ac_id = str(declaration.get("ac_id") or "")
    last = _last_evidence(facts.ac_evidence, ac_id, facts.spec_hash)
    if last is None:
        return False
    return _evidence_valid(facts, last, declaration)


def _last_resolution(facts: AnchorFacts, deviation_id: str) -> Optional[dict[str, Any]]:
    found = None
    for record in facts.resolutions:
        if str(record.get("deviation_id") or "") == deviation_id:
            found = record
    return found


def _all_evidence_ids_valid(facts: AnchorFacts, evidence_ids: list[str]) -> bool:
    if not evidence_ids:
        return False
    by_id = {
        str(record.get("evidence_id") or ""): record
        for record in facts.ac_evidence
        if not record.get("_invalid")
    }
    declarations = {str(d.get("ac_id") or ""): d for d in facts.ac_declarations}
    for evidence_id in evidence_ids:
        record = by_id.get(str(evidence_id))
        if record is None:
            return False
        declaration = declarations.get(str(record.get("ac_id") or ""))
        if declaration is None or not _evidence_valid(facts, record, declaration):
            return False
    return True


def _blocking_deviations(facts: AnchorFacts) -> list[str]:
    reasons: list[str] = []
    for deviation in facts.deviations:
        deviation_type = str(deviation.get("deviation_type") or "")
        if deviation_type not in BLOCKING_DEVIATION_TYPES:
            continue
        if deviation.get("requires_approval") is False:
            continue
        deviation_id = str(deviation.get("deviation_id") or "")
        if not deviation_id:
            reasons.append("deviation_missing_id")
            continue
        resolution = _last_resolution(facts, deviation_id)
        if resolution is None:
            reasons.append(f"deviation_unresolved:{deviation_id}")
            continue
        decision = str(resolution.get("decision") or "")
        if decision not in _DECISIONS:
            reasons.append(f"deviation_unresolved:{deviation_id}")
        elif decision == "approve":
            if deviation.get("spec_rewrite_required") or str(resolution.get("spec_hash") or "") != facts.spec_hash:
                reasons.append(f"deviation_approve_stale:{deviation_id}")
        elif decision == "superseded":
            if not _all_evidence_ids_valid(facts, list(resolution.get("evidence_ids") or [])):
                reasons.append(f"deviation_superseded_unproven:{deviation_id}")
        else:  # modify_spec / reject / rework
            reasons.append(f"deviation_blocked:{deviation_id}:{decision}")
    return reasons


def spec_anchor_gate(facts: AnchorFacts) -> tuple[bool, list[str]]:
    """纯函数门：决定锚定交付能否成功。返回 (ok, reasons)。"""
    reasons: list[str] = []

    if not facts.snapshot_ok:
        reasons.append("snapshot_invalid")
    if facts.trace_status != "complete":
        reasons.append(f"traceability_{facts.trace_status or 'incomplete'}")
    if facts.scope_status != "pass":
        reasons.append(f"scope_{facts.scope_status or 'unknown'}")

    for declaration in facts.ac_declarations:
        if not _proof_ok(facts, declaration):
            reasons.append(f"ac_unproven:{declaration.get('ac_id')}")

    reasons.extend(_blocking_deviations(facts))
    return (not reasons, reasons)


def evaluate_conjunctive(base_accepted: bool, facts: AnchorFacts) -> tuple[bool, list[str]]:
    """原判定与规格门的合取（ADR §2.2）。非锚定任务原样返回原判定。"""
    if not facts.anchored:
        return base_accepted, []
    if not base_accepted:
        return False, ["base_not_accepted"]
    return spec_anchor_gate(facts)


def is_record_distorted(facts: AnchorFacts) -> bool:
    """已标记成功的记录缺 `spec_hash_verified` 或与当前哈希不符（ADR §2.4）。"""
    if facts.delivery_status != "ACCEPTED_DELIVERY":
        return False
    return not facts.spec_hash_verified or facts.spec_hash_verified != facts.spec_hash
