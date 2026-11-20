"""ADR-025 评审 P1 的代码落地回归：P1-4 / P1-6 / P1-8。

覆盖点：
  - P1-4 冻结验收件的 sha256 偏离后，`acceptance` 结果不得再充当 AC 证据；
         `acceptance_restore` / `semantic_advisory` 一律不可用。
  - P1-6 Git 对象缺失时按冻结 SHA 定向 fetch 一次；PR 查询瞬时失败按指数退避重试。
  - P1-8 `accepted_delivery` 按 `spec_mode` 分层，`unknown` 单列不计能力失败。
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go import spec_anchor
from agent_go.metrics import compute_spec_mode_layers
from agent_go.spec_anchor import load_anchor_facts

CMD = "pytest tests/test_a.py::test_a"


# ─── P1-4：冻结验收件哈希与不可用结果类型 ─────────────────────────────

def _anchored_task(tmp_path: Path, *, acceptance: dict | None = None) -> tuple[Path, dict]:
    from agent_go.spec import write_spec_snapshot

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    text = (
        "spec_mode: anchored\n\n"
        "## 1. 目标\nx\n\n"
        "## 3. 范围\nin-scope: `agent_go/spec_anchor.py`\n\n"
        "## 5. 验收标准\n"
        f"- [ ] AC-001 命令验收：`{CMD}`\n"
    )
    spec_hash, relpath = write_spec_snapshot(task_dir, text.encode("utf-8"))
    meta = {
        "spec_mode": "anchored",
        "spec_hash": spec_hash,
        "spec_snapshot": relpath,
        "traceability": {"status": "complete"},
        "results": [{
            "sub_id": "s1",
            "verification_results": [{
                "verification_result_id": "vr1",
                "command": CMD,
                "exit_code": 0,
                "attempt": 1,
                "commit_hash": "abc123",
                "type": "acceptance",
            }],
        }],
    }
    if acceptance is not None:
        meta["acceptance"] = acceptance
        files_root = task_dir / "acceptance" / "files"
        files_root.mkdir(parents=True)
        (files_root / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    return task_dir, meta


def _write_manifest(meta: dict, task_dir: Path, *, tamper: bool = False) -> None:
    content = (task_dir / "acceptance" / "files" / "test_a.py").read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    meta["acceptance"] = {"sha256": {"test_a.py": digest}}
    if tamper:
        (task_dir / "acceptance" / "files" / "test_a.py").write_text(
            "def test_a():\n    assert False\n", encoding="utf-8")


def test_acceptance_result_valid_when_manifest_intact(tmp_path):
    task_dir, meta = _anchored_task(tmp_path, acceptance={})
    _write_manifest(meta, task_dir)
    facts = load_anchor_facts(task_dir, {"status": "pass"}, meta)
    assert facts.verification_results[0]["_invalid"] is False


def test_acceptance_result_invalid_when_manifest_drifted(tmp_path):
    """P1-4：冻结件被改写后，acceptance 结果不得充当证据（fail-closed）。"""
    task_dir, meta = _anchored_task(tmp_path, acceptance={})
    _write_manifest(meta, task_dir, tamper=True)
    assert spec_anchor.acceptance_manifest_drifted(meta, task_dir) is True
    facts = load_anchor_facts(task_dir, {"status": "pass"}, meta)
    assert facts.verification_results[0]["_invalid"] is True


def test_restore_and_semantic_results_are_never_evidence(tmp_path):
    """P1-4：acceptance_restore / semantic_advisory 不是通过证据。"""
    task_dir, meta = _anchored_task(tmp_path)
    meta["results"][0]["verification_results"] = [
        {
            "verification_result_id": "vr-restore", "command": CMD, "exit_code": 0,
            "attempt": 1, "commit_hash": "abc123", "type": "acceptance_restore",
        },
        {
            "verification_result_id": "vr-semantic", "command": CMD, "exit_code": 0,
            "attempt": 1, "commit_hash": "abc123", "type": "semantic_advisory",
        },
        {
            "verification_result_id": "vr-accept", "command": CMD, "exit_code": 0,
            "attempt": 1, "commit_hash": "abc123", "type": "acceptance",
        },
    ]
    facts = load_anchor_facts(task_dir, {"status": "pass"}, meta)
    validity = {row["verification_result_id"]: row["_invalid"] for row in facts.verification_results}
    assert validity == {"vr-restore": True, "vr-semantic": True, "vr-accept": False}


def test_manifest_record_without_task_dir_fails_closed(tmp_path):
    """有冻结记录却无从核对（无 task_dir）→ 按失真处理。"""
    task_dir, meta = _anchored_task(tmp_path, acceptance={})
    _write_manifest(meta, task_dir)
    assert spec_anchor.acceptance_manifest_drifted(meta, None) is True


# ─── P1-6：定向 fetch 与 PR 查询退避 ─────────────────────────────────

def test_missing_object_triggers_one_directed_fetch(tmp_path):
    """对象缺失 → 调用一次 `git fetch --no-tags <remote> <sha>`（§2.11）。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    with mock.patch.object(spec_anchor.subprocess, "run", side_effect=fake_run):
        assert spec_anchor._ensure_commit(repo, "deadbeef", "origin") is False

    fetch_calls = [c for c in calls if c[:2] == ["git", "fetch"]]
    assert fetch_calls == [["git", "fetch", "--no-tags", "origin", "deadbeef"]]


def test_present_object_skips_fetch(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    with mock.patch.object(spec_anchor, "_commit_exists", return_value=True), \
            mock.patch.object(spec_anchor, "_fetch_missing_object") as fetch:
        assert spec_anchor._ensure_commit(repo, "abc123", "origin") is True
    fetch.assert_not_called()


def test_pr_query_retries_with_backoff(tmp_path, monkeypatch):
    """瞬时失败重试 3 次；退避间隔按 2**n 增长，耗尽后返回空串。"""
    import agent_go.cli as cli

    repo = tmp_path / "repo"
    repo.mkdir()
    sleeps: list[int] = []
    attempts: list[int] = []

    def fake_run(*args, **kwargs):
        attempts.append(1)
        raise subprocess.TimeoutExpired(cmd="gh", timeout=30)

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert cli._fetch_merged_pr_commit("https://example.com/pull/1", str(repo)) == ""
    assert len(attempts) == 3
    assert sleeps == [1, 2]


def test_pr_query_unmerged_is_not_retried(tmp_path, monkeypatch):
    """查询成功但未合并是确定性结论，不重试。"""
    import agent_go.cli as cli

    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[int] = []

    def fake_run(*args, **kwargs):
        calls.append(1)
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"state": "OPEN"}), stderr="")

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: None)

    assert cli._fetch_merged_pr_commit("https://example.com/pull/1", str(repo)) == ""
    assert len(calls) == 1


# ─── P1-8：分层指标 ─────────────────────────────────────────────────

def _metric_record(**overrides) -> dict:
    record = {
        "accepted_delivery": False,
        "binary_pass": False,
        "elapsed_sec": 10,
        "failure_class": "model_failure",
        "pass_rate": 0,
        "total_cost_usd": 1.0,
        "total_retries": 0,
        "spec_mode": "off",
    }
    record.update(overrides)
    return record


def test_layers_are_independent_denominators():
    """锚定与非锚定各自独立统计，禁止合并成一个比率。"""
    records = [
        _metric_record(spec_mode="anchored", accepted_delivery=True),
        _metric_record(spec_mode="anchored", accepted_delivery=False),
        _metric_record(spec_mode="off", accepted_delivery=True),
    ]
    layers = compute_spec_mode_layers(records)
    assert layers["anchored"]["n"] == 2
    assert layers["anchored"]["accepted_delivery_rate"] == 0.5
    assert layers["off"]["n"] == 1
    assert layers["off"]["accepted_delivery_rate"] == 1.0


def test_unknown_is_counted_separately():
    """`unknown` 单列，不计入成功，也不计为能力失败。"""
    records = [
        _metric_record(spec_mode="anchored", anchor_gate_reasons=["scope_unknown"]),
        _metric_record(spec_mode="anchored", anchor_gate_reasons=["ac_unproven:AC-001"]),
    ]
    layers = compute_spec_mode_layers(records)
    assert layers["anchored"]["anchor_evidence_unknown"] == 1
    assert layers["anchored"]["accepted_delivery_count"] == 0
    assert layers["anchored"]["accepted_delivery_rate"] == 0.0


def test_empty_layer_rate_is_none_not_zero():
    layers = compute_spec_mode_layers([_metric_record(spec_mode="off")])
    assert layers["anchored"]["n"] == 0
    assert layers["anchored"]["accepted_delivery_rate"] is None
    assert layers["anchored"]["cost_per_accepted_delivery_usd"] is None


def test_metric_report_carries_spec_mode_layers(tmp_path):
    """Metric Freeze 报告必须同时给出两层与各自 n（§2.8 第 1 条）。"""
    from agent_go.bench_schema import BENCH_SCHEMA_VERSION
    from agent_go.metric_report import build_metric_freeze_report

    record = {
        "bench_schema_version": BENCH_SCHEMA_VERSION,
        "task_id": "task-1", "task_version": "v1", "suite": "core",
        "source_batch": "batch-1", "model": "m1", "planner_model": "p1",
        "judge_model": "j1", "repeat": 1, "difficulty": "easy",
        "failure_class": None, "accepted_delivery": True,
        "delivery_branch_created": True, "pr_created": True,
        "spec_compliance": None, "architecture_compliance": None,
        "total_cost_usd": 1.0, "elapsed_sec": 12.0,
        "binary_pass": True, "pass_rate": 1.0, "total_retries": 0,
        "spec_mode": "anchored", "anchor_gate_reasons": [],
    }
    results = tmp_path / "results.jsonl"
    results.write_text(json.dumps(record) + "\n", encoding="utf-8")
    catalog = tmp_path / "task_catalog.json"
    catalog.write_text("{}\n", encoding="utf-8")

    report = build_metric_freeze_report(results, catalog_path=catalog, config_path=results)
    layers = report["spec_mode_layers"]
    assert layers["anchored"]["n"] == 1
    assert layers["off"]["n"] == 0
    assert "不可合并" in layers["_note"]
