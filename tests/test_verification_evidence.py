"""Spec-Anchored 第二刀 L3：验证循环写入结果 ID / 当时 HEAD / AC 证据（ADR-025 §2.5）。"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go.executor import (
    _load_anchor_bindings,
    _run_verification_cmd,
    _write_ac_evidence_for_command,
)
from agent_go.spec import write_spec_snapshot

CMD = 'python3 -c "print(1)"'
LOGGER = logging.getLogger("test.verification_evidence")


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    return repo


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo,
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def test_executor_writes_ac_evidence(tmp_path):
    """AC-011：结果带 ID 与执行当时 HEAD；命中绑定时追加命令类证据。"""
    repo = _git_repo(tmp_path)
    head = _head(repo)
    env = os.environ.copy()

    entry = _run_verification_cmd(CMD, repo, 1, env, LOGGER, "t1", "s1")
    assert entry["verification_result_id"].startswith("vr-")
    assert entry["commit_hash"] == head
    assert entry["exit_code"] == 0

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    bindings = {"spec_hash": "a" * 64, "by_command": {CMD: ["AC-001"]}}
    records = _write_ac_evidence_for_command(task_dir, "s1", bindings, CMD, entry, LOGGER)

    assert len(records) == 1
    assert records[0]["ac_id"] == "AC-001"
    assert records[0]["result"] == "passed"
    assert records[0]["verification_result_id"] == entry["verification_result_id"]
    assert records[0]["commit_hash"] == head

    path = task_dir / "ac_evidence" / "sub-s1.jsonl"
    saved = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert saved == records


def test_failed_command_writes_failed_evidence(tmp_path):
    """失败命令写 result=failed，且 attempt / commit 保留。"""
    repo = _git_repo(tmp_path)
    entry = _run_verification_cmd(
        'python3 -c "raise SystemExit(3)"', repo, 2, os.environ.copy(), LOGGER, "t1", "s1")
    assert entry["exit_code"] == 3

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    bindings = {"spec_hash": "b" * 64, "by_command": {entry["command"]: ["AC-002"]}}
    records = _write_ac_evidence_for_command(
        task_dir, "s1", bindings, entry["command"], entry, LOGGER)
    assert records[0]["result"] == "failed"
    assert records[0]["attempt"] == 2


def test_unbound_or_rejected_command_writes_nothing(tmp_path):
    """未绑定命令或安全门禁拒绝的命令不产生证据。"""
    repo = _git_repo(tmp_path)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    bindings = {"spec_hash": "c" * 64, "by_command": {CMD: ["AC-001"]}}

    ok = _run_verification_cmd(CMD, repo, 1, os.environ.copy(), LOGGER, "t1", "s1")
    assert _write_ac_evidence_for_command(
        task_dir, "s1", bindings, "pytest tests/other.py", ok, LOGGER) == []

    rejected = _run_verification_cmd("rm -rf /", repo, 1, os.environ.copy(), LOGGER, "t1", "s1")
    assert rejected.get("rejected") is True
    assert _write_ac_evidence_for_command(
        task_dir, "s1", bindings, "rm -rf /", rejected, LOGGER) == []
    assert not (task_dir / "ac_evidence" / "sub-s1.jsonl").exists()


def test_load_anchor_bindings(tmp_path):
    """锚定任务解析命令绑定；非锚定或快照不可用时返回 None。"""
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    text = (
        "spec_mode: anchored\n\n"
        "## 1. 目标\nx\n\n## 3. 范围\nin-scope: `a.py`\n\n"
        "## 5. 验收标准\n"
        f"- [ ] AC-001 命令验收：`{CMD}`\n"
        "- [ ] AC-002 人工验收：human-check\n"
    )
    spec_hash, relpath = write_spec_snapshot(task_dir, text.encode("utf-8"))
    meta = {"spec_mode": "anchored", "spec_hash": spec_hash, "spec_snapshot": relpath}
    (task_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    bindings = _load_anchor_bindings(task_dir)
    assert bindings is not None
    assert bindings["spec_hash"] == spec_hash
    assert bindings["by_command"] == {CMD: ["AC-001"]}  # human-check 不进命令映射

    meta["spec_mode"] = "off"
    (task_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    assert _load_anchor_bindings(task_dir) is None


def test_evidence_append_is_failure_tolerant(tmp_path):
    """证据写入失败不得抛错（不阻断验证循环）。"""
    repo = _git_repo(tmp_path)
    entry = _run_verification_cmd(CMD, repo, 1, os.environ.copy(), LOGGER, "t1", "s1")
    # task_dir 指向不可创建路径 → 内部吞掉 OSError
    _write_ac_evidence_for_command(
        tmp_path / "file-not-dir", "s1",
        {"spec_hash": "d" * 64, "by_command": {CMD: ["AC-001"]}}, CMD, entry, LOGGER)
