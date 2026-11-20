"""Spec-Anchored 第三刀：修订链与 PR 身份（REQ-012/013）。

对应需求 v1.4 §3.8、§5 AC-012 / AC-015。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go import cli
from agent_go.spec import record_spec_revision, write_spec_snapshot
from agent_go.spec_anchor import load_anchor_facts, spec_anchor_gate

CMD = "pytest tests/test_a.py::test_a"


def _spec(version: str) -> bytes:
    return (
        "spec_mode: anchored\n\n"
        f"# Task Spec: revision-{version}\n\n"
        "## 1. 目标\n验证修订链。\n\n"
        "## 3. 范围\nin-scope: `agent_go/spec.py`\n\n"
        "## 5. 验收标准\n"
        f"- [ ] AC-001 命令验收：`{CMD}`\n"
    ).encode("utf-8")


def test_revision_keeps_old_bytes(tmp_path):
    """AC-012：新哈希使旧证据失效；旧快照仍可按哈希读回原文字节。"""
    task_dir = tmp_path / "task"
    task_dir.mkdir()

    v1 = _spec("v1")
    old_hash, old_rel = write_spec_snapshot(task_dir, v1)
    old_bytes = (task_dir / old_rel).read_bytes()
    meta = {"spec_mode": "anchored", "spec_hash": old_hash, "spec_snapshot": old_rel}

    v2 = _spec("v2")
    new_hash, new_rel = record_spec_revision(task_dir, meta, v2)

    assert new_hash != old_hash
    assert meta["spec_hash"] == new_hash
    assert meta["spec_snapshot"] == new_rel
    assert (task_dir / new_rel).read_bytes() == v2
    # 旧文件按哈希保留，字节不变
    assert (task_dir / old_rel).read_bytes() == old_bytes

    revisions = meta["spec_revisions"]
    assert revisions[-1]["hash"] == old_hash
    assert revisions[-1]["snapshot"] == old_rel
    assert revisions[-1]["superseded_by"] == new_hash
    assert revisions[-1]["at"]

    # 同一旧哈希重复修订不重复追加
    record_spec_revision(task_dir, meta, _spec("v3"))
    assert sum(1 for r in meta["spec_revisions"] if r["hash"] == old_hash) == 1


def test_old_evidence_invalid_after_revision(tmp_path):
    """旧哈希下的 AC 证据在新哈希下不再成立（门失败）。"""
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    v1 = _spec("v1")
    old_hash, old_rel = write_spec_snapshot(task_dir, v1)
    meta = {
        "spec_mode": "anchored", "spec_hash": old_hash, "spec_snapshot": old_rel,
        "traceability": {"status": "complete"},
        "results": [{
            "subtask_id": "1",
            "verification_results": [{
                "verification_result_id": "vr1", "command": CMD,
                "exit_code": 0, "attempt": 1, "commit_hash": "abc123",
            }],
        }],
    }
    evidence_dir = task_dir / "ac_evidence"
    evidence_dir.mkdir()
    (evidence_dir / "sub-1.jsonl").write_text(json.dumps({
        "evidence_id": "e1", "ac_id": "AC-001", "spec_hash": old_hash,
        "method": "command", "command": CMD, "result": "passed", "attempt": 1,
        "verification_result_id": "vr1", "commit_hash": "abc123",
        "actor": None, "at": None, "note": None,
    }) + "\n", encoding="utf-8")

    facts_before = load_anchor_facts(task_dir, {"status": "pass"}, meta)
    assert spec_anchor_gate(facts_before)[0] is True

    record_spec_revision(task_dir, meta, _spec("v2"))

    facts_after = load_anchor_facts(task_dir, {"status": "pass"}, meta)
    ok, reasons = spec_anchor_gate(facts_after)
    assert ok is False
    assert any("ac_unproven" in r for r in reasons)


def test_pr_body_contains_spec_hash():
    """AC-015：锚定任务的 PR 正文含 Spec / Spec-Hash；非锚定不追加。"""
    block = cli._spec_identity_block({
        "spec_mode": "anchored",
        "spec_path": "docs/specs/x.md",
        "spec_hash": "a" * 64,
    })
    assert "Spec: docs/specs/x.md" in block
    assert f"Spec-Hash: {'a' * 64}" in block
    assert cli._spec_identity_block({"spec_mode": "off"}) == ""


def test_cli_revise_updates_meta(tmp_path, monkeypatch):
    """`agent_go spec revise` 写新快照并重置为待重验。"""
    monkeypatch.setattr(cli, "AGENT_GO_DIR", tmp_path)
    task_dir = tmp_path / "t1"
    task_dir.mkdir()
    old_hash, old_rel = write_spec_snapshot(task_dir, _spec("v1"))
    (task_dir / "meta.json").write_text(json.dumps({
        "task_id": "t1", "spec_mode": "anchored", "spec_hash": old_hash,
        "spec_snapshot": old_rel, "status": "ACCEPTED_DELIVERY",
        "status_schema_version": 2, "accepted_delivery": True,
    }), encoding="utf-8")

    new_spec = tmp_path / "new.md"
    new_spec.write_bytes(_spec("v2"))
    cli.cmd_spec(argparse.Namespace(
        spec_subcommand="revise", task="t1", spec_path=str(new_spec)))

    meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["spec_hash"] != old_hash
    assert meta["status"] == "DELIVERY_READY"
    assert meta["accepted_delivery"] is False
    assert meta["accepted_delivery_reasons"] == ["spec_revised_pending_reverify"]
    assert meta["spec_revisions"][-1]["hash"] == old_hash
    # 旧快照仍可读
    assert (task_dir / old_rel).exists()
