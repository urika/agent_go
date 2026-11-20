"""Spec-Anchored 第二刀 L5：人工证明与偏差决议的追加入口（ADR-025 §2.5、需求 v1.4 §3.5/§3.6）。

覆盖点：
  - 人工证明写入唯一一行，字段封闭且 `commit_hash` 冻结自交付记录；
  - 非锚定任务 / 快照不可用 / AC 声明为命令 / AC 未声明 / 无冻结 commit /
    调用者另填 SHA / 空 actor 全部拒绝，且不留下任何文件；
  - 给了 repo 时必须能用 `git cat-file -e <sha>^{commit}` 核对到该提交；
  - 五种决议取值均接受、非法取值拒绝、追加顺序即取值顺序；
  - 决议只写 `deviation_resolutions.jsonl`，不碰 `deviation.jsonl`。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go.anchor_commands import (
    DECISIONS,
    append_deviation_resolution,
    append_human_check,
)
from agent_go.spec import write_spec_snapshot

CMD = "pytest tests/test_a.py::test_a"
COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40
MISSING_COMMIT = "0123456789" * 4  # 合法对象名形状，但仓库里不存在

RECORD_FIELDS = {
    "evidence_id", "ac_id", "spec_hash", "method", "command", "result",
    "attempt", "verification_result_id", "commit_hash", "actor", "at", "note",
}


def _spec_text(ac_lines: list[str]) -> str:
    return (
        "spec_mode: anchored\n\n"
        "# Task Spec: anchor commands\n\n"
        "## 1. 目标（做什么）\n写出人工证明与偏差决议的追加入口。\n\n"
        "## 3. 范围（动哪里，不动哪里）\n"
        "in-scope: `agent_go/anchor_commands.py`\n"
        "in-scope: `tests/test_anchor_commands.py`\n\n"
        "## 5. 验收标准（怎么算做完）\n" + "\n".join(ac_lines) + "\n"
    )


DEFAULT_AC_LINES = [
    "- [ ] AC-001 人工复核交付证据：human-check",
    f"- [ ] AC-002 守护命令通过：`{CMD}`",
]


def _task(
    tmp_path: Path,
    *,
    mode: str = "anchored",
    ac_lines: list[str] | None = None,
    delivery_commit: str | None = COMMIT,
    delivery_evidence: dict | None = None,
    meta_overrides: dict | None = None,
    write_meta: bool = True,
) -> tuple[Path, dict]:
    """在 tmp_path 下构造真实任务目录（真快照 + meta.json）。"""
    task_dir = tmp_path / "task"
    task_dir.mkdir(parents=True, exist_ok=True)
    lines = ac_lines if ac_lines is not None else list(DEFAULT_AC_LINES)
    spec_hash, relpath = write_spec_snapshot(task_dir, _spec_text(lines).encode("utf-8"))

    meta: dict = {
        "spec_mode": mode,
        "spec_hash": spec_hash,
        "spec_snapshot": relpath,
        "status": "EXECUTING",
    }
    if delivery_commit is not None:
        meta["delivery_commit"] = delivery_commit
    if delivery_evidence is not None:
        meta["delivery_evidence"] = delivery_evidence
    if meta_overrides:
        meta.update(meta_overrides)
    if write_meta:
        (task_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return task_dir, meta


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _human_records(task_dir: Path) -> list[dict]:
    return _read_jsonl(task_dir / "ac_evidence" / "human.jsonl")


def _resolution_records(task_dir: Path) -> list[dict]:
    return _read_jsonl(task_dir / "deviation_resolutions.jsonl")


# ─── 人工完成证明：成功路径 ──────────────────────────────────────────

def test_human_check_writes_single_record(tmp_path):
    """人工证明成功：恰好追加一行，字段封闭，commit/哈希绑定当前交付。"""
    task_dir, meta = _task(tmp_path)

    record = append_human_check(
        task_dir, "AC-001", "  已手工复核交付证据  ", "reviewer:alice",
        commit_hash=COMMIT, at="2026-11-20T10:00:00",
    )

    assert set(record) == RECORD_FIELDS
    assert record["evidence_id"].startswith("ev-")
    assert len(record["evidence_id"]) == len("ev-") + 16
    assert record["ac_id"] == "AC-001"
    assert record["spec_hash"] == meta["spec_hash"]
    assert record["method"] == "human-check"
    assert record["command"] is None
    assert record["result"] == "passed"
    assert record["attempt"] == 1
    assert record["verification_result_id"] is None
    assert record["commit_hash"] == COMMIT
    assert record["actor"] == "reviewer:alice"
    assert record["at"] == "2026-11-20T10:00:00"
    assert record["note"] == "已手工复核交付证据"

    lines = _human_records(task_dir)
    assert len(lines) == 1
    assert lines[0] == record


def test_human_check_defaults_at_and_accepts_lowercase_ac_id(tmp_path):
    """`at` 缺省为本地当前时间；小写/短写 AC ID 归一化成 AC-001。"""
    task_dir, _ = _task(tmp_path)

    record = append_human_check(task_dir, "ac-1", "复核完成", "role:ops")

    assert record["ac_id"] == "AC-001"
    assert isinstance(record["at"], str) and "T" in record["at"] and len(record["at"]) >= 19
    assert record["commit_hash"] == COMMIT


def test_human_check_uses_frozen_commit_from_delivery_evidence(tmp_path):
    """`delivery_evidence.delivery_commit` 优先于 `meta.delivery_commit` 投影字段。"""
    task_dir, _ = _task(
        tmp_path,
        delivery_commit=OTHER_COMMIT,
        delivery_evidence={
            "attempt_id": "att-1",
            "route": "pr",
            "delivery_branch": "agent-go/task",
            "delivery_commit": COMMIT,
            "pr_url": "https://example.invalid/pr/1",
            "pr_head_sha": COMMIT,
            "recorded_at": "2026-11-20T10:00:00",
        },
    )

    record = append_human_check(task_dir, "AC-001", "复核完成", "role:ops")

    assert record["commit_hash"] == COMMIT


def test_human_check_appends_in_order_and_keeps_previous_lines(tmp_path):
    """追加语义：多次调用逐行累加，evidence_id 各不相同，顺序即调用顺序。"""
    task_dir, _ = _task(tmp_path)

    first = append_human_check(task_dir, "AC-001", "第一次复核", "role:ops")
    second = append_human_check(task_dir, "AC-001", "第二次复核", "role:qa")

    lines = _human_records(task_dir)
    assert [line["evidence_id"] for line in lines] == [first["evidence_id"], second["evidence_id"]]
    assert first["evidence_id"] != second["evidence_id"]
    assert [line["note"] for line in lines] == ["第一次复核", "第二次复核"]


# ─── 人工完成证明：拒绝路径 ──────────────────────────────────────────

@pytest.mark.parametrize("mode", ["off", "", "spec-first"])
def test_human_check_rejects_non_anchored_meta(tmp_path, mode):
    """非锚定任务不写规格证据（off / 空值 / 拼写错误都按非锚定处理）。"""
    task_dir, _ = _task(tmp_path, mode=mode)

    with pytest.raises(ValueError, match="锚定"):
        append_human_check(task_dir, "AC-001", "复核完成", "role:ops")
    assert _human_records(task_dir) == []


def test_human_check_rejects_missing_meta(tmp_path):
    """meta.json 缺失：任务不可能被判定为锚定，直接失败。"""
    task_dir, _ = _task(tmp_path, write_meta=False)

    with pytest.raises(ValueError, match="meta.json"):
        append_human_check(task_dir, "AC-001", "复核完成", "role:ops")
    assert _human_records(task_dir) == []


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_human_check_rejects_unusable_snapshot(tmp_path, damage):
    """快照缺失或字节被改写：事实层读不出声明，拒绝写人工证明。"""
    task_dir, meta = _task(tmp_path)
    snapshot_path = task_dir / meta["spec_snapshot"]
    if damage == "missing":
        snapshot_path.unlink()
    else:
        snapshot_path.write_bytes(b"tampered spec")

    with pytest.raises(ValueError, match="快照"):
        append_human_check(task_dir, "AC-001", "复核完成", "role:ops")
    assert _human_records(task_dir) == []


def test_human_check_rejects_ac_declared_as_command(tmp_path):
    """声明为命令验收的 AC 不能靠人工证明通过（AC-002 绑定 pytest）。"""
    task_dir, _ = _task(tmp_path)

    with pytest.raises(ValueError, match="human-check"):
        append_human_check(task_dir, "AC-002", "我手动跑过了", "role:ops")
    assert _human_records(task_dir) == []


def test_human_check_rejects_unknown_ac(tmp_path):
    """规格里没有该 AC：拒绝（未知 ID 与错方法的 AC 都要报错）。"""
    task_dir, _ = _task(tmp_path)

    with pytest.raises(ValueError, match="没有声明"):
        append_human_check(task_dir, "AC-999", "复核完成", "role:ops")
    assert _human_records(task_dir) == []


def test_human_check_rejects_missing_frozen_commit(tmp_path):
    """没有冻结交付 SHA：人工证明无法绑定版本，拒绝写入。"""
    task_dir, _ = _task(tmp_path, delivery_commit=None)

    with pytest.raises(ValueError, match="delivery_commit"):
        append_human_check(task_dir, "AC-001", "复核完成", "role:ops")
    assert _human_records(task_dir) == []


def test_human_check_rejects_caller_supplied_other_commit(tmp_path):
    """调用者不得另填 SHA：与冻结值不一致即拒绝（需求 §3.5）。"""
    task_dir, _ = _task(tmp_path)

    with pytest.raises(ValueError, match="不一致"):
        append_human_check(task_dir, "AC-001", "复核完成", "role:ops", commit_hash=OTHER_COMMIT)
    assert _human_records(task_dir) == []


@pytest.mark.parametrize("actor", ["", "   ", None, 123])
def test_human_check_rejects_invalid_actor(tmp_path, actor):
    """actor 必须是非空字符串（来源是 rbac.resolve_identity 的产物）。"""
    task_dir, _ = _task(tmp_path)

    with pytest.raises(ValueError, match="actor"):
        append_human_check(task_dir, "AC-001", "复核完成", actor)
    assert _human_records(task_dir) == []


def test_human_check_rejects_invalid_at(tmp_path):
    """给了 at 就必须是非空字符串，不能写空时间。"""
    task_dir, _ = _task(tmp_path)

    with pytest.raises(ValueError, match="at"):
        append_human_check(task_dir, "AC-001", "复核完成", "role:ops", at="  ")
    assert _human_records(task_dir) == []


def test_human_check_empty_note_is_recorded_as_none(tmp_path):
    """note 为空时记 None（由门判定无效），不伪造文字。"""
    task_dir, _ = _task(tmp_path)

    record = append_human_check(task_dir, "AC-001", "", "role:ops")

    assert record["note"] is None


# ─── 人工完成证明：仓库核对 ──────────────────────────────────────────

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


@requires_git
def test_human_check_repo_verification(tmp_path):
    """给了 repo：冻结 SHA 必须是该仓库里真实存在的提交；对象缺失即拒绝。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tester@example.invalid")
    _git(repo, "config", "user.name", "tester")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "init")
    head = _git(repo, "rev-parse", "HEAD")

    # 1) 真实存在的交付提交 → 通过
    ok_dir, _ = _task(tmp_path / "ok", delivery_commit=head)
    record = append_human_check(ok_dir, "AC-001", "复核完成", "role:ops", repo=repo)
    assert record["commit_hash"] == head

    # 2) 仓库里没有该对象 → 拒绝
    bad_dir, _ = _task(tmp_path / "bad", delivery_commit=MISSING_COMMIT)
    with pytest.raises(ValueError, match="commit 对象不存在"):
        append_human_check(bad_dir, "AC-001", "复核完成", "role:ops", repo=repo)
    assert _human_records(bad_dir) == []

    # 3) repo 路径不可用（不是 git 仓库）→ 拒绝，不静默接受
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ValueError, match="commit 对象不存在"):
        append_human_check(ok_dir, "AC-001", "复核完成", "role:ops", repo=plain)


# ─── 偏差决议 ────────────────────────────────────────────────────────

@pytest.mark.parametrize("decision", list(DECISIONS))
def test_resolution_accepts_all_decisions(tmp_path, decision):
    """§3.6 的五种决议取值都接受，字段完整。"""
    task_dir = tmp_path / "task"

    record = append_deviation_resolution(
        task_dir, "dev-abc123", decision, "  说明文字  ", "reviewer:alice", "c" * 64,
        evidence_ids=["ev-1", "ev-2"],
    )

    assert record == {
        "resolution_id": record["resolution_id"],
        "deviation_id": "dev-abc123",
        "decision": decision,
        "evidence_ids": ["ev-1", "ev-2"],
        "spec_hash": "c" * 64,
        "actor": "reviewer:alice",
        "at": record["at"],
        "note": "说明文字",
    }
    assert record["resolution_id"].startswith("res-")
    assert len(record["resolution_id"]) == len("res-") + 16
    assert isinstance(record["at"], str) and "T" in record["at"]
    assert _resolution_records(task_dir) == [record]


@pytest.mark.parametrize("decision", ["", "approved", "APPROVE", "skip", "modify-spec", None])
def test_resolution_rejects_invalid_decision(tmp_path, decision):
    """非法取值一律拒绝，且不写任何决议行。"""
    task_dir = tmp_path / "task"

    with pytest.raises(ValueError, match="决议取值非法"):
        append_deviation_resolution(task_dir, "dev-abc123", decision, "说明", "role:ops", "c" * 64)
    assert _resolution_records(task_dir) == []


def test_resolutions_append_in_call_order(tmp_path):
    """同一偏差多次决议时，文件行序即追加顺序（时间戳不参与排序）。"""
    task_dir = tmp_path / "task"

    for decision in ("reject", "rework", "approve"):
        append_deviation_resolution(task_dir, "dev-abc123", decision, f"{decision} 说明", "role:ops", "c" * 64)

    records = _resolution_records(task_dir)
    assert [record["decision"] for record in records] == ["reject", "rework", "approve"]
    assert len({record["resolution_id"] for record in records}) == 3


@pytest.mark.parametrize(
    "evidence_ids,expected",
    [
        (None, []),
        ([], []),
        ("ev-1", ["ev-1"]),                     # 单个字符串不拆成字符
        (("ev-1", "ev-2"), ["ev-1", "ev-2"]),   # 有序容器保序
        (["ev-1", "  ", " ev-2 "], ["ev-1", "ev-2"]),  # 空项丢弃、去空白
    ],
)
def test_resolution_normalizes_evidence_ids(tmp_path, evidence_ids, expected):
    """evidence_ids 归一化为 list[str]。"""
    task_dir = tmp_path / "task"

    record = append_deviation_resolution(
        task_dir, "dev-abc123", "superseded", "说明", "role:ops", "c" * 64, evidence_ids=evidence_ids,
    )

    assert record["evidence_ids"] == expected


def test_resolution_rejects_empty_required_fields(tmp_path):
    """deviation_id / spec_hash / actor 必须非空（否则 approve 无法比对当前哈希）。"""
    task_dir = tmp_path / "task"

    with pytest.raises(ValueError, match="deviation_id"):
        append_deviation_resolution(task_dir, "  ", "approve", "说明", "role:ops", "c" * 64)
    with pytest.raises(ValueError, match="spec_hash"):
        append_deviation_resolution(task_dir, "dev-abc123", "approve", "说明", "role:ops", "")
    with pytest.raises(ValueError, match="actor"):
        append_deviation_resolution(task_dir, "dev-abc123", "approve", "说明", "", "c" * 64)
    assert _resolution_records(task_dir) == []


def test_resolution_does_not_touch_deviation_file(tmp_path):
    """决议只追加事件：不改写已有 deviation.jsonl。"""
    task_dir = tmp_path / "task"
    task_dir.mkdir(parents=True, exist_ok=True)
    deviation_path = task_dir / "deviation.jsonl"
    original = json.dumps(
        {"deviation_id": "dev-abc123", "deviation_type": "architecture_deviation"}, ensure_ascii=False
    ) + "\n"
    deviation_path.write_text(original, encoding="utf-8")

    append_deviation_resolution(task_dir, "dev-abc123", "approve", "同意", "role:ops", "c" * 64)

    assert deviation_path.read_text(encoding="utf-8") == original
    assert len(_resolution_records(task_dir)) == 1
