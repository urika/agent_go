"""Spec-Anchored 第二刀 L1：事实加载与纯函数门（ADR-025 §2.2–§2.4）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go.spec import write_spec_snapshot
from agent_go.spec_anchor import (
    evaluate_conjunctive,
    is_record_distorted,
    load_anchor_facts,
    spec_anchor_gate,
)

CMD = "pytest tests/test_a.py::test_a"


def _spec_text(ac_lines: list[str]) -> str:
    return (
        "spec_mode: anchored\n\n"
        "# Task Spec: gate\n\n"
        "## 1. 目标（做什么）\n验证门的合取与证据匹配。\n\n"
        "## 3. 范围（动哪里，不动哪里）\n"
        "in-scope: `agent_go/spec_anchor.py`\n\n"
        "## 5. 验收标准（怎么算做完）\n" + "\n".join(ac_lines) + "\n"
    )


def _task(
    tmp_path: Path,
    *,
    mode: str = "anchored",
    ac_lines: list[str] | None = None,
    results: list[dict] | None = None,
    evidence: list[dict] | None = None,
    trace: str = "complete",
    scope_status: str = "pass",
    deviations: list[dict] | None = None,
    resolutions: list[dict] | None = None,
    status: str = "EXECUTING",
    verified: str | None = "__unset__",
) -> tuple[Path, dict]:
    task_dir = tmp_path / "task"
    task_dir.mkdir(exist_ok=True)
    # 同一 tmp_path 多次构造时清理上一轮产物，避免事件残留
    for stale in ("deviation.jsonl", "deviation_resolutions.jsonl"):
        (task_dir / stale).unlink(missing_ok=True)
    if (task_dir / "ac_evidence").exists():
        for item in (task_dir / "ac_evidence").glob("*.jsonl"):
            item.unlink()
    ac_lines = ac_lines if ac_lines is not None else [f"- [ ] AC-001 命令验收：`{CMD}`"]
    spec_hash, relpath = write_spec_snapshot(task_dir, _spec_text(ac_lines).encode("utf-8"))

    meta = {
        "spec_mode": mode,
        "spec_hash": spec_hash,
        "spec_snapshot": relpath,
        "status": status,
        "traceability": {"status": trace},
        "results": results if results is not None else [],
    }
    if verified != "__unset__":
        meta["spec_hash_verified"] = verified

    if evidence and not meta["results"]:
        # 证据按 meta.results 的子任务顺序读取；无结果时补一个占位子任务
        meta["results"] = [{"sub_id": "s1"}]
    if evidence:
        directory = task_dir / "ac_evidence"
        directory.mkdir(exist_ok=True)
        lines = "\n".join(json.dumps(item, ensure_ascii=False) for item in evidence)
        (directory / "sub-s1.jsonl").write_text(lines + "\n", encoding="utf-8")
    for name, records in (
        ("deviation.jsonl", deviations),
        ("deviation_resolutions.jsonl", resolutions),
    ):
        if records:
            (task_dir / name).write_text(
                "\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n",
                encoding="utf-8",
            )
    return task_dir, meta


def _vr(result_id: str = "vr1", *, exit_code: int = 0, commit: str = "abc123") -> dict:
    return {
        "sub_id": "s1",
        "verification_results": [{
            "verification_result_id": result_id,
            "command": CMD,
            "exit_code": exit_code,
            "attempt": 1,
            "commit_hash": commit,
        }],
    }


def _cmd_evidence(**overrides) -> dict:
    record = {
        "evidence_id": "e1",
        "ac_id": "AC-001",
        "method": "command",
        "command": CMD,
        "result": "passed",
        "attempt": 1,
        "verification_result_id": "vr1",
        "commit_hash": "abc123",
        "actor": None,
        "at": None,
        "note": None,
    }
    record.update(overrides)
    return record


def _human_evidence(**overrides) -> dict:
    record = {
        "evidence_id": "h1",
        "ac_id": "AC-002",
        "method": "human-check",
        "command": None,
        "result": "passed",
        "attempt": 1,
        "verification_result_id": None,
        "commit_hash": "abc123",
        "actor": "approver:alice",
        "at": "2026-11-20T10:00:00",
        "note": "manual check ok",
    }
    record.update(overrides)
    return record


def _facts(task_dir: Path, meta: dict, scope_status: str = "pass"):
    facts = load_anchor_facts(task_dir, {"status": scope_status}, meta)
    # 证据记录需要当前哈希
    for record in facts.ac_evidence:
        record.setdefault("spec_hash", facts.spec_hash)
    return facts


def test_unscoped_task_keeps_legacy_delivery(tmp_path):
    """AC-001：非锚定任务原样返回原判定，不读门。"""
    task_dir, meta = _task(tmp_path, mode="off")
    facts = load_anchor_facts(task_dir, None, meta)
    assert facts.anchored is False
    assert evaluate_conjunctive(True, facts) == (True, [])
    assert evaluate_conjunctive(False, facts) == (False, [])


def test_spec_gate_does_not_replace_delivery(tmp_path):
    """AC-004：原判定失败时，证据齐全也不得成功。"""
    task_dir, meta = _task(
        tmp_path,
        results=[_vr()],
        evidence=[_cmd_evidence()],
    )
    facts = _facts(task_dir, meta)
    ok, reasons = spec_anchor_gate(facts)
    assert ok is True and reasons == []
    assert evaluate_conjunctive(False, facts) == (False, ["base_not_accepted"])


def test_human_check_proof(tmp_path):
    """AC-007：只有声明没有证明则失败；有效人工证明可通过。"""
    ac_lines = ["- [ ] AC-002 人工验收：human-check"]
    task_dir, meta = _task(tmp_path, ac_lines=ac_lines, evidence=[_human_evidence()])
    facts = _facts(task_dir, meta)
    assert spec_anchor_gate(facts)[0] is True

    # 去掉 actor/at/note 任一项 → 无效
    for field in ("actor", "at", "note"):
        task_dir, meta = _task(
            tmp_path, ac_lines=ac_lines,
            evidence=[_human_evidence(**{field: ""})],
        )
        facts = _facts(task_dir, meta)
        ok, reasons = spec_anchor_gate(facts)
        assert ok is False and any("ac_unproven" in r for r in reasons)

    # 完全没有证据
    task_dir, meta = _task(tmp_path, ac_lines=ac_lines)
    assert spec_anchor_gate(_facts(task_dir, meta))[0] is False


def test_resolution_events(tmp_path):
    """AC-008：决议按追加顺序取最后一条；reject/rework/空 superseded/未重验 modify_spec 阻断。"""
    deviation = {
        "deviation_id": "d1",
        "deviation_type": "acceptance_gap",
        "requires_approval": True,
        "spec_rewrite_required": False,
    }

    def run(decisions: list[dict], deviations=None):
        task_dir, meta = _task(
            tmp_path,
            results=[_vr()],
            evidence=[_cmd_evidence()],
            deviations=[deviation] if deviations is None else deviations,
            resolutions=decisions,
        )
        facts = _facts(task_dir, meta)
        return spec_anchor_gate(facts)

    assert run([], deviations=[]) == (True, [])  # 无偏差 → 不阻断
    assert run([])[0] is False                    # 未处置
    assert run([{"deviation_id": "d1", "decision": "reject"}])[0] is False
    assert run([{"deviation_id": "d1", "decision": "rework"}])[0] is False
    assert run([{"deviation_id": "d1", "decision": "modify_spec"}])[0] is False
    assert run([{"deviation_id": "d1", "decision": "superseded", "evidence_ids": []}])[0] is False

    # approve 需要当前哈希；最后一条决议生效
    task_dir, meta = _task(
        tmp_path, results=[_vr()], evidence=[_cmd_evidence()],
        deviations=[deviation],
    )
    facts = _facts(task_dir, meta)
    approve = {"deviation_id": "d1", "decision": "approve", "spec_hash": facts.spec_hash}
    stale = {"deviation_id": "d1", "decision": "approve", "spec_hash": "0" * 64}
    task_dir2, meta2 = _task(
        tmp_path, results=[_vr()], evidence=[_cmd_evidence()],
        deviations=[deviation], resolutions=[approve, stale],
    )
    # 最后一条 stale 生效 → 阻断
    assert spec_anchor_gate(_facts(task_dir2, meta2))[0] is False

    task_dir3, meta3 = _task(
        tmp_path, results=[_vr()], evidence=[_cmd_evidence()],
        deviations=[deviation], resolutions=[stale, approve],
    )
    assert spec_anchor_gate(_facts(task_dir3, meta3))[0] is True

    # superseded 需要有效通过证据
    task_dir4, meta4 = _task(
        tmp_path, results=[_vr()], evidence=[_cmd_evidence()],
        deviations=[deviation],
        resolutions=[{"deviation_id": "d1", "decision": "superseded", "evidence_ids": ["e1"]}],
    )
    assert spec_anchor_gate(_facts(task_dir4, meta4))[0] is True


def test_evidence_must_match_verification(tmp_path):
    """AC-010：证据指向别的验证结果或 commit 不符 → 失败；最后一次 attempt 为准。"""
    # 指向不存在的验证结果
    task_dir, meta = _task(
        tmp_path, results=[_vr()], evidence=[_cmd_evidence(verification_result_id="vr-other")],
    )
    assert spec_anchor_gate(_facts(task_dir, meta))[0] is False

    # commit 与验证记录不一致
    task_dir, meta = _task(
        tmp_path, results=[_vr()], evidence=[_cmd_evidence(commit_hash="deadbeef")],
    )
    assert spec_anchor_gate(_facts(task_dir, meta))[0] is False

    # 验证记录退出码非 0
    task_dir, meta = _task(
        tmp_path, results=[_vr(exit_code=1)], evidence=[_cmd_evidence()],
    )
    assert spec_anchor_gate(_facts(task_dir, meta))[0] is False

    # 同一 AC 先通过后失败 → 以最后一次为准
    task_dir, meta = _task(
        tmp_path,
        results=[_vr()],
        evidence=[_cmd_evidence(), _cmd_evidence(evidence_id="e2", attempt=2, result="failed")],
    )
    ok, reasons = spec_anchor_gate(_facts(task_dir, meta))
    assert ok is False and any("ac_unproven" in r for r in reasons)


def test_corrupt_verified_hash_is_not_a_pass_path(tmp_path):
    """AC-016 / AC-009：空或失真哈希不被门当作通过条件，只标记记录失真。"""
    task_dir, meta = _task(tmp_path, results=[_vr()], evidence=[_cmd_evidence()])
    facts = _facts(task_dir, meta)
    assert spec_anchor_gate(facts)[0] is True       # 空 spec_hash_verified 不阻断
    assert is_record_distorted(facts) is False      # 尚未标记成功

    task_dir, meta = _task(
        tmp_path, results=[_vr()], evidence=[_cmd_evidence()],
        status="ACCEPTED_DELIVERY", verified=None,
    )
    facts = _facts(task_dir, meta)
    assert is_record_distorted(facts) is True
    assert spec_anchor_gate(facts)[0] is True       # 门不读它

    task_dir, meta = _task(
        tmp_path, results=[_vr()], evidence=[_cmd_evidence()],
        status="ACCEPTED_DELIVERY", verified="0" * 64,
    )
    assert is_record_distorted(_facts(task_dir, meta)) is True


def test_trace_and_scope_block(tmp_path):
    """trace_status 非 complete 或 scope 非 pass 时阻断（fail-closed）。"""
    task_dir, meta = _task(tmp_path, results=[_vr()], evidence=[_cmd_evidence()], trace="incomplete")
    ok, reasons = spec_anchor_gate(_facts(task_dir, meta))
    assert ok is False and any("traceability" in r for r in reasons)

    task_dir, meta = _task(tmp_path, results=[_vr()], evidence=[_cmd_evidence()])
    ok, reasons = spec_anchor_gate(_facts(task_dir, meta, scope_status="unknown"))
    assert ok is False and any("scope_unknown" in r for r in reasons)


# ─── L6 集成：finalize_delivery 端到端 ────────────────────────────────

def _init_repo_with_delivery(tmp_path: Path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()

    def run(*args: str):
        return subprocess.run(args, cwd=repo, check=True, capture_output=True, text=True)

    run("git", "init", "-q")
    # 初始分支名取决于 git 配置（init.defaultBranch）：runner 上通常是 master，本例要的是 main
    run("git", "symbolic-ref", "HEAD", "refs/heads/main")
    run("git", "config", "user.email", "t@example.com")
    run("git", "config", "user.name", "t")
    (repo / "hello.txt").write_text("base\n", encoding="utf-8")
    run("git", "add", ".")
    run("git", "commit", "-qm", "base")
    base = run("git", "rev-parse", "HEAD").stdout.strip()

    run("git", "checkout", "-qb", "delivery")
    (repo / "hello.txt").write_text("base\nchange\n", encoding="utf-8")
    run("git", "add", ".")
    run("git", "commit", "-qm", "change")
    delivery = run("git", "rev-parse", "HEAD").stdout.strip()
    run("git", "checkout", "-q", "main")
    return repo, base, delivery


def _anchored_integration_task(tmp_path: Path, *, with_evidence: bool):
    from agent_go.delivery import finalize_delivery, record_pr_evidence

    repo, base, delivery = _init_repo_with_delivery(tmp_path)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    spec_text = (
        "spec_mode: anchored\n\n"
        "## 1. 目标\n实现 hello 变更并验证。\n\n"
        "## 3. 范围\nin-scope: `hello.txt`\n\n"
        "## 5. 验收标准\n"
        f"- [ ] AC-001 命令验收：`{CMD}`\n"
    )
    spec_hash, relpath = write_spec_snapshot(task_dir, spec_text.encode("utf-8"))

    meta = {
        "task_id": "task-int",
        "repo": str(repo),
        "status": "DELIVERY_READY",
        "status_schema_version": 2,
        "spec_mode": "anchored",
        "spec_hash": spec_hash,
        "spec_snapshot": relpath,
        "base_commit": base,
        "base_branch": "main",
        "target_branch": "main",
        "delivery_branch": "delivery",
        "requirement_ids": ["REQ-001"],
        "acceptance_criteria_ids": ["AC-001"],
        "subtasks": [{
            "id": "1", "requirement_ids": ["REQ-001"],
            "acceptance_criteria_ids": ["AC-001"], "verification": CMD,
        }],
        "results": [{
            "subtask_id": "1", "status": "completed", "verify_ok": True,
            "commit_hash": delivery,
            "verification_results": [{
                "verification_result_id": "vr1", "command": CMD,
                "exit_code": 0, "attempt": 1, "commit_hash": delivery,
            }],
        }],
        "delivery_attempted": True,
        "pr_url": "https://example.com/pr/1",
        "pr_head": "delivery",
        "pr_base": "main",
    }
    assert record_pr_evidence(
        meta, repo, "https://example.com/pr/1", "delivery", "main") is True

    if with_evidence:
        directory = task_dir / "ac_evidence"
        directory.mkdir()
        record = {
            "evidence_id": "e1", "ac_id": "AC-001", "spec_hash": spec_hash,
            "method": "command", "command": CMD, "result": "passed", "attempt": 1,
            "verification_result_id": "vr1", "commit_hash": delivery,
            "actor": None, "at": None, "note": None,
        }
        (directory / "sub-1.jsonl").write_text(
            json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")

    result = finalize_delivery(meta, repo, task_dir=task_dir)
    return result, meta, spec_hash


def test_finalize_delivery_anchored_end_to_end(tmp_path):
    """锚定任务：原判定 + 规格门（含范围 diff）都通过才成功。"""
    result, meta, spec_hash = _anchored_integration_task(tmp_path, with_evidence=True)
    assert result["accepted_delivery"] is True
    assert meta["status"] == "ACCEPTED_DELIVERY"
    assert meta["spec_hash_verified"] == spec_hash
    assert meta["accepted_delivery_reasons"] == []


def test_finalize_delivery_anchored_blocks_without_evidence(tmp_path):
    """缺 AC 证据时，即使原判定通过也不得成功，且不写 spec_hash_verified。"""
    result, meta, _ = _anchored_integration_task(tmp_path, with_evidence=False)
    assert result["accepted_delivery"] is False
    assert meta["status"] == "DELIVERY_FAILED"
    assert "spec_hash_verified" not in meta
    assert any("ac_unproven" in r for r in meta["accepted_delivery_reasons"])


def test_finalize_delivery_off_path_unchanged():
    """非锚定任务：按既有写入口语义收尾，不读门。"""
    from agent_go.delivery import finalize_delivery

    meta = {
        "status": "DELIVERY_READY", "status_schema_version": 2,
        "delivery_attempted": True, "pr_url": "https://example.com/pr/1",
        "results": [{"subtask_id": "1", "status": "completed", "verify_ok": True}],
    }
    result = finalize_delivery(meta, None, legacy_mode="unconditional")
    assert result["accepted_delivery"] is True
    assert meta["status"] == "ACCEPTED_DELIVERY"
    assert "spec_hash_verified" not in meta
