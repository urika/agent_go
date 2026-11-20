"""Spec-Anchored：§3 范围匹配与 L4 交付范围检测（REQ-016/017/020/021/022/023）。

第一刀：AC-022 路径匹配（`find_scope_violations`，纯算法）。
第二刀 L4：`check_delivery_scope` / `record_delivery_evidence`（ADR-025 §2.6、需求 §3.9）：
固定基线 diff、交付凭证核对、分支删除后的复算、越界追加一条 `architecture_deviation`。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go.spec import find_scope_violations, parse_scope_declaration, write_spec_snapshot
from agent_go.spec_anchor import (
    check_delivery_scope,
    load_anchor_facts,
    parse_delivery_evidence,
    record_delivery_evidence,
    spec_anchor_gate,
)

GIT_ID = ("user.name=spec-anchor", "user.email=spec-anchor@example.test")

SPEC_TEMPLATE = (
    "spec_mode: anchored\n\n"
    "# Task Spec: scope\n\n"
    "## 1. 目标（做什么）\n交付范围检测。\n\n"
    "## 3. 范围（动哪里，不动哪里）\n{scope}\n\n"
    "## 5. 验收标准（怎么算做完）\n"
    "- [ ] AC-001 命令验收：`pytest tests/test_scope_guard.py`\n"
)


# ─── 第一刀：纯算法路径匹配 ──────────────────────────────────────────

def test_scope_path_matching():
    """AC-022：目录前缀按完整路径段匹配；do-not-touch 覆盖 in-scope。"""
    decl = parse_scope_declaration(
        "in-scope: `tests/`\n"
        "in-scope: `agent_go/spec.py`\n"
        "do-not-touch: `tests/legacy/`\n"
    )
    in_scope, blocked = decl["in_scope"], decl["do_not_touch"]

    # 目录前缀按段匹配：tests/ 命中 tests/a.py，不命中 tests2/a.py
    assert find_scope_violations(["tests/a.py"], in_scope, blocked) == []
    assert find_scope_violations(["tests2/a.py"], in_scope, blocked) == ["tests2/a.py"]

    # 精确文件声明不做前缀匹配
    assert find_scope_violations(["agent_go/spec.py"], in_scope, blocked) == []
    assert find_scope_violations(["agent_go/spec.py.bak"], in_scope, blocked) == ["agent_go/spec.py.bak"]

    # do-not-touch 命中时覆盖 in-scope
    assert find_scope_violations(["tests/legacy/old.py"], in_scope, blocked) == [
        "tests/legacy/old.py"
    ]

    # 完全在 in-scope 之外
    assert find_scope_violations(["docs/readme.md"], in_scope, blocked) == ["docs/readme.md"]


def test_scope_matching_is_deterministic_for_renames():
    """rename 未启用检测时按旧路径删除 + 新路径新增分别检查（算法层）。"""
    decl = parse_scope_declaration("in-scope: `src/new/`\n")
    violations = find_scope_violations(
        ["src/old/a.py", "src/new/a.py"], decl["in_scope"], decl["do_not_touch"],
    )
    assert violations == ["src/old/a.py"]


# ─── 第二刀 L4：临时 git 仓库与任务目录 ──────────────────────────────

def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", GIT_ID[0], "-c", GIT_ID[1], *args],
        cwd=str(repo), capture_output=True, text=True,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} 失败: {proc.stderr}"
    return proc.stdout.strip()


def _init_repo(root: Path, files: dict[str, str]) -> tuple[Path, str]:
    """在 root/repo 建仓并提交基线；返回 (repo, base_commit)。"""
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    assert _git(repo, "init", "-b", "main")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _write(repo: Path, rel: str, content: str = "x = 1\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _make_task(root: Path, scope_lines: str, base_commit: str) -> tuple[Path, dict]:
    """建 task_dir 与 meta：写权威快照，meta 指向它并冻结 base_commit。"""
    task_dir = root / "task"
    task_dir.mkdir(parents=True, exist_ok=True)
    spec_text = SPEC_TEMPLATE.format(scope=scope_lines)
    spec_hash, relpath = write_spec_snapshot(task_dir, spec_text.encode("utf-8"))
    meta = {
        "task_id": "task-scope",
        "spec_mode": "anchored",
        "spec_hash": spec_hash,
        "spec_snapshot": relpath,
        "base_commit": base_commit,
    }
    return task_dir, meta


SCOPE_OK = "in-scope: `agent_go/`\n"


# ─── 第二刀 L4：pass / violation ─────────────────────────────────────

def test_scope_pass_in_temp_repo(tmp_path):
    """AC-014/AC-019：改动全在 in-scope、不碰 do-not-touch → pass，且不制造偏差事件。"""
    repo, base = _init_repo(tmp_path, {"agent_go/spec.py": "x = 1\n", "docs/adr/old.md": "adr\n"})
    _git(repo, "checkout", "-b", "delivery/t1")
    _write(repo, "agent_go/spec_anchor.py")
    _write(repo, "tests/test_scope_guard.py")
    delivery = _commit_all(repo, "work")

    task_dir, meta = _make_task(
        tmp_path,
        "in-scope: `agent_go/spec_anchor.py`\nin-scope: `tests/`\ndo-not-touch: `docs/adr/`\n",
        base,
    )
    record_delivery_evidence(
        meta, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )
    assert parse_delivery_evidence(meta)[0] == "valid"

    result = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert result["status"] == "pass"
    assert result["base_commit"] == base
    assert result["delivery_commit"] == delivery
    assert result["delivery_evidence_status"] == "valid"
    assert result["delivery_evidence"]["route"] == "pending"
    assert sorted(result["changed_paths"]) == ["agent_go/spec_anchor.py", "tests/test_scope_guard.py"]
    assert not (task_dir / "deviation.jsonl").exists()


def test_scope_violation_appends_one_deviation(tmp_path):
    """AC-016：越界 → violation，且恰好追加一条带 deviation_id 的 architecture_deviation。"""
    repo, base = _init_repo(tmp_path, {"agent_go/spec.py": "x = 1\n"})
    _git(repo, "checkout", "-b", "delivery/t1")
    _write(repo, "agent_go/spec_anchor.py")
    _write(repo, "docs/adr/sneaky.md")  # 越界（do-not-touch）
    delivery = _commit_all(repo, "work")

    task_dir, meta = _make_task(tmp_path, "in-scope: `agent_go/`\ndo-not-touch: `docs/`\n", base)
    record_delivery_evidence(
        meta, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )

    result = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert result["status"] == "violation"
    assert sorted(result["changed_paths"]) == ["agent_go/spec_anchor.py", "docs/adr/sneaky.md"]

    lines = (task_dir / "deviation.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["deviation_id"].startswith("dev-")
    assert len(event["deviation_id"]) == len("dev-") + 12
    assert event["deviation_type"] == "architecture_deviation"
    assert event["requires_approval"] is True
    assert event["spec_rewrite_required"] is False
    assert event["subtask_id"] == ""
    assert event["task_id"] == "task-scope"
    assert "docs/adr/sneaky.md" in event["evidence"]
    assert "docs/adr/sneaky.md" in event["summary"]
    # 写下的偏差能被 L1 事实层读到并阻断门（deviation_id 必须落盘）
    facts = load_anchor_facts(task_dir, result, meta)
    assert facts.scope_status == "violation"
    assert any(r == f"deviation_unresolved:{event['deviation_id']}" for r in spec_anchor_gate(facts)[1])
    # 无 task_dir 时只判定、不写盘（§3 声明由调用方以 spec_snapshot 传入）
    text = SPEC_TEMPLATE.format(scope="in-scope: `agent_go/`\ndo-not-touch: `docs/`\n")
    assert check_delivery_scope(meta, repo, spec_snapshot=text)["status"] == "violation"
    assert check_delivery_scope(meta, repo)["status"] == "unknown"  # 无声明来源 → fail-closed
    assert len((task_dir / "deviation.jsonl").read_text(encoding="utf-8").strip().splitlines()) == 1


def test_scope_rename_is_split_into_delete_and_add(tmp_path):
    """AC-014：--no-renames 下 rename = 删旧路径 + 增新路径，两条都要在范围内。"""
    repo, base = _init_repo(
        tmp_path, {"src/keep.py": "v = 1\n", "src/legacy/old.py": "v = 1\n"},
    )
    _git(repo, "checkout", "-b", "delivery/t1")
    (repo / "src/new").mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", "src/keep.py", "src/new/keep.py")
    delivery = _commit_all(repo, "rename")

    task_dir, meta = _make_task(tmp_path, "in-scope: `src/keep.py`\nin-scope: `src/new/`\n", base)
    record_delivery_evidence(
        meta, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )
    result = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert result["status"] == "pass"
    assert sorted(result["changed_paths"]) == ["src/keep.py", "src/new/keep.py"]

    # 新路径落在范围外 → 越界（旧路径合规也不豁免新路径）
    task_dir2, meta2 = _make_task(tmp_path / "bad", "in-scope: `src/keep.py`\n", base)
    record_delivery_evidence(
        meta2, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )
    result2 = check_delivery_scope(meta2, repo, task_dir=task_dir2)
    assert result2["status"] == "violation"
    assert result2["changed_paths"] == ["src/keep.py", "src/new/keep.py"]


def test_scope_deletion_checks_old_path(tmp_path):
    """AC-014：删除只看旧路径；删 do-not-touch 文件即越界。"""
    scope = "in-scope: `agent_go/`\ndo-not-touch: `docs/adr/`\n"

    repo, base = _init_repo(tmp_path / "ok", {"agent_go/spec.py": "x = 1\n", "agent_go/old.py": "x = 1\n"})
    _git(repo, "checkout", "-b", "delivery/t1")
    _git(repo, "rm", "agent_go/old.py")
    delivery = _commit_all(repo, "delete in-scope file")
    task_dir, meta = _make_task(tmp_path / "ok", scope, base)
    record_delivery_evidence(
        meta, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )
    ok = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert ok["status"] == "pass"
    assert ok["changed_paths"] == ["agent_go/old.py"]

    repo2, base2 = _init_repo(
        tmp_path / "bad", {"agent_go/spec.py": "x = 1\n", "docs/adr/gone.md": "adr\n"},
    )
    _git(repo2, "checkout", "-b", "delivery/t1")
    _git(repo2, "rm", "docs/adr/gone.md")
    delivery2 = _commit_all(repo2, "delete do-not-touch file")
    task_dir2, meta2 = _make_task(tmp_path / "bad", scope, base2)
    record_delivery_evidence(
        meta2, route="pending", delivery_commit=delivery2, delivery_branch="delivery/t1",
    )
    bad = check_delivery_scope(meta2, repo2, task_dir=task_dir2)
    assert bad["status"] == "violation"
    assert bad["changed_paths"] == ["docs/adr/gone.md"]


# ─── 第二刀 L4：分支删除后的复算 ─────────────────────────────────────

def test_deleted_branch_with_pr_evidence_still_recomputes(tmp_path):
    """AC-021/AC-023：PR 记录可用时，分支已删仍用冻结 SHA 复算范围。"""
    repo, base = _init_repo(tmp_path, {"agent_go/spec.py": "x = 1\n"})
    _git(repo, "checkout", "-b", "delivery/t1")
    _write(repo, "agent_go/spec_anchor.py")
    delivery = _commit_all(repo, "work")
    _git(repo, "checkout", "main")
    _git(repo, "branch", "-D", "delivery/t1")
    assert _git(repo, "branch", "--list", "delivery/t1") == ""

    task_dir, meta = _make_task(tmp_path, SCOPE_OK, base)
    record_delivery_evidence(
        meta, route="pr", delivery_commit=delivery, delivery_branch="delivery/t1",
        pr_url="https://example.test/pr/1", pr_head_sha=delivery, pr_base_sha=base,
    )
    result = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert result["status"] == "pass"
    assert result["delivery_evidence_status"] == "valid"
    assert result["changed_paths"] == ["agent_go/spec_anchor.py"]


def test_deleted_branch_with_merge_evidence_still_recomputes(tmp_path):
    """AC-021/AC-023：双亲 merge 用冻结 SHA 复算；target 前进不污染 diff；parent 不符 → unknown。"""
    repo, base = _init_repo(tmp_path, {"agent_go/spec.py": "x = 1\n"})
    _git(repo, "checkout", "-b", "delivery/t1")
    _write(repo, "agent_go/spec_anchor.py")
    delivery = _commit_all(repo, "work")
    _git(repo, "checkout", "main")
    _write(repo, "docs/release.md", "notes\n")  # 任务期间 target 前进（范围外改动）
    _commit_all(repo, "target advance")
    target_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "--no-ff", "-m", "merge delivery", "delivery/t1")
    merge_commit = _git(repo, "rev-parse", "HEAD")
    assert _git(repo, "rev-list", "--parents", "-n", "1", merge_commit).split()[1:] == [
        target_tip, delivery,
    ]
    _git(repo, "branch", "-D", "delivery/t1")

    task_dir, meta = _make_task(tmp_path, SCOPE_OK, base)
    record_delivery_evidence(
        meta, route="merge", delivery_commit=delivery, delivery_branch="delivery/t1",
        merge={
            "kind": "two_parent", "explicit_merge_commit": merge_commit,
            "first_parent_sha": target_tip, "second_parent_sha": delivery,
            "target_tip_sha": target_tip,
        },
    )
    result = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert result["status"] == "pass"
    # 只比较 base..delivery，target 前进带来的 docs/release.md 不计入
    assert result["changed_paths"] == ["agent_go/spec_anchor.py"]

    # fast_forward：merge_commit == delivery_commit 且 parent 为空 → 通过
    task_dir_ff, meta_ff = _make_task(tmp_path / "ff", SCOPE_OK, base)
    record_delivery_evidence(
        meta_ff, route="merge", delivery_commit=delivery, delivery_branch="delivery/t1",
        merge={
            "kind": "fast_forward", "explicit_merge_commit": delivery,
            "first_parent_sha": None, "second_parent_sha": None, "target_tip_sha": target_tip,
        },
    )
    assert check_delivery_scope(meta_ff, repo, task_dir=task_dir_ff)["status"] == "pass"

    # parent 与 Git 实际不符 → unknown（不 fail-open）
    task_dir_bad, meta_bad = _make_task(tmp_path / "bad", SCOPE_OK, base)
    record_delivery_evidence(
        meta_bad, route="merge", delivery_commit=delivery, delivery_branch="delivery/t1",
        merge={
            "kind": "two_parent", "explicit_merge_commit": merge_commit,
            "first_parent_sha": delivery, "second_parent_sha": delivery,
            "target_tip_sha": target_tip,
        },
    )
    assert check_delivery_scope(meta_bad, repo, task_dir=task_dir_bad)["status"] == "unknown"


def test_deleted_branch_without_evidence_is_unknown(tmp_path):
    """AC-023：分支已删且没有交付记录 → unknown；pending 记录被移动的分支同样 unknown。"""
    repo, base = _init_repo(tmp_path / "a", {"agent_go/spec.py": "x = 1\n"})
    _git(repo, "checkout", "-b", "delivery/t1")
    _write(repo, "agent_go/spec_anchor.py")
    delivery = _commit_all(repo, "work")
    _git(repo, "checkout", "main")
    _git(repo, "branch", "-D", "delivery/t1")

    task_dir, meta = _make_task(tmp_path / "a", SCOPE_OK, base)
    result = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert result["status"] == "unknown"
    assert result["delivery_evidence_status"] == "missing"
    assert result["delivery_evidence"] is None
    assert result["changed_paths"] == []

    # 有 pending 记录，但分支已被删除 → 无法核对 branch HEAD → unknown
    task_dir2, meta2 = _make_task(tmp_path / "b", SCOPE_OK, base)
    record_delivery_evidence(
        meta2, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )
    result2 = check_delivery_scope(meta2, repo, task_dir=task_dir2)
    assert result2["status"] == "unknown"
    assert result2["delivery_evidence_status"] == "valid"

    # pending 记录且分支指向别的 SHA → unknown
    _git(repo, "branch", "delivery/t1", "main")
    task_dir3, meta3 = _make_task(tmp_path / "c", SCOPE_OK, base)
    record_delivery_evidence(
        meta3, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )
    assert check_delivery_scope(meta3, repo, task_dir=task_dir3)["status"] == "unknown"


def test_unresolvable_commits_are_unknown(tmp_path):
    """AC-020：base_commit / delivery_commit 不可解析 → unknown。"""
    repo, base = _init_repo(tmp_path / "a", {"agent_go/spec.py": "x = 1\n"})
    ghost = "0" * 40

    # base_commit 不可解析
    task_dir, meta = _make_task(tmp_path / "a", SCOPE_OK, ghost)
    record_delivery_evidence(
        meta, route="pr", delivery_commit=base, delivery_branch="delivery/t1",
        pr_url="https://example.test/pr/2", pr_head_sha=base, pr_base_sha=ghost,
    )
    base_bad = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert base_bad["status"] == "unknown"
    assert base_bad["delivery_evidence_status"] == "valid"

    # delivery_commit 不可解析（记录本身合法）
    task_dir2, meta2 = _make_task(tmp_path / "b", SCOPE_OK, base)
    record_delivery_evidence(
        meta2, route="pr", delivery_commit=ghost, delivery_branch="delivery/t1",
        pr_url="https://example.test/pr/3", pr_head_sha=ghost, pr_base_sha=base,
    )
    delivery_bad = check_delivery_scope(meta2, repo, task_dir=task_dir2)
    assert delivery_bad["status"] == "unknown"
    assert delivery_bad["delivery_commit"] == ghost

    # repo 不是 git 仓库 → 对象核对失败 → unknown
    plain = tmp_path / "plain"
    plain.mkdir()
    assert check_delivery_scope(meta2, plain, task_dir=task_dir2)["status"] == "unknown"


def test_target_advance_does_not_contaminate(tmp_path):
    """AC-019：任务期间 target 前进不进入变更集（diff 固定 base_commit..delivery_commit）。"""
    repo, base = _init_repo(tmp_path, {"agent_go/spec.py": "x = 1\n"})
    _write(repo, "docs/release.md", "notes\n")
    _commit_all(repo, "target advance")  # 只在 target 上，不属于本任务
    _git(repo, "checkout", "-b", "delivery/t1", base)
    _write(repo, "agent_go/spec_anchor.py")
    delivery = _commit_all(repo, "work")
    _git(repo, "checkout", "main")

    task_dir, meta = _make_task(tmp_path, SCOPE_OK, base)
    record_delivery_evidence(
        meta, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )
    result = check_delivery_scope(meta, repo, task_dir=task_dir)
    assert result["status"] == "pass"
    assert result["changed_paths"] == ["agent_go/spec_anchor.py"]
    assert "docs/release.md" not in result["changed_paths"]


# ─── 第二刀 L4：声明与记录的自校验 ───────────────────────────────────

def test_scope_declaration_required(tmp_path):
    """AC-020：§3 声明缺失、含非法项或无 in-scope → unknown（阻断）。"""
    repo, base = _init_repo(tmp_path, {"agent_go/spec.py": "x = 1\n"})
    _git(repo, "checkout", "-b", "delivery/t1")
    _write(repo, "agent_go/spec_anchor.py")
    delivery = _commit_all(repo, "work")

    for idx, scope in enumerate(("do-not-touch: `docs/`\n", "in-scope: `src/*`\n", "")):
        task_dir, meta = _make_task(tmp_path / f"case{idx}", scope or "无声明\n", base)
        record_delivery_evidence(
            meta, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
        )
        result = check_delivery_scope(meta, repo, task_dir=task_dir)
        assert result["status"] == "unknown", scope

    # 显式传入快照/字节时无需 task_dir
    _task_dir, meta2 = _make_task(tmp_path / "case9", SCOPE_OK, base)
    record_delivery_evidence(
        meta2, route="pending", delivery_commit=delivery, delivery_branch="delivery/t1",
    )
    text = SPEC_TEMPLATE.format(scope=SCOPE_OK)
    assert check_delivery_scope(meta2, repo, spec_snapshot=text)["status"] == "pass"
    assert check_delivery_scope(meta2, repo, spec_snapshot=text.encode("utf-8"))["status"] == "pass"


def test_record_delivery_evidence_validates(tmp_path):
    """§2.6：记录写进 meta 并做投影；字段/路由冲突抛 ValueError。"""
    _task_dir, meta = _make_task(tmp_path, SCOPE_OK, "0" * 40)
    record = record_delivery_evidence(
        meta, route="pr", delivery_commit="a" * 40, delivery_branch="delivery/t1",
        pr_url="https://example.test/pr/4", pr_head_sha="a" * 40, pr_base_sha="0" * 40,
    )
    assert record["attempt_id"]
    assert record["recorded_at"]
    assert record["route"] == "pr"
    assert meta["delivery_commit"] == "a" * 40
    assert meta["pr_head_sha"] == "a" * 40
    assert "explicit_merge_commit" not in meta
    assert parse_delivery_evidence(meta)[0] == "valid"

    # pr_head_sha 与 delivery_commit 不一致
    with pytest.raises(ValueError):
        record_delivery_evidence(
            meta, route="pr", delivery_commit="b" * 40, delivery_branch="delivery/t1",
            pr_url="https://example.test/pr/5", pr_head_sha="c" * 40,
        )
    # pr 缺 PR 凭证
    with pytest.raises(ValueError):
        record_delivery_evidence(
            meta, route="pr", delivery_commit="b" * 40, delivery_branch="delivery/t1",
        )
    # 缺 delivery_branch
    with pytest.raises(ValueError):
        record_delivery_evidence(meta, route="pending", delivery_commit="d" * 40, delivery_branch="")
    # 未知路由
    with pytest.raises(ValueError):
        record_delivery_evidence(
            meta, route="local_advance", delivery_commit="e" * 40, delivery_branch="delivery/t1",
        )

    # merge 记录写入 explicit_merge_commit 投影
    _task_dir2, meta2 = _make_task(tmp_path / "m", SCOPE_OK, "0" * 40)
    record_delivery_evidence(
        meta2, route="merge", delivery_commit="f" * 40, delivery_branch="delivery/t1",
        merge={
            "kind": "fast_forward", "explicit_merge_commit": "f" * 40,
            "first_parent_sha": None, "second_parent_sha": None, "target_tip_sha": "0" * 40,
        },
    )
    assert meta2["explicit_merge_commit"] == "f" * 40
    assert parse_delivery_evidence(meta2)[0] == "valid"
