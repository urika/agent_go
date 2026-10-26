"""tools/wiki_harvest.py 离线测试 — 零网络、tmp fixture.

覆盖: 收割口径（带 resolution_summary 且非 dormant 才收）/ 渲染元数据（owner/asof/source/tags）
/ --limit 截断。禁止任何网络调用（--submit 的真实外发路径不在本文件测试范围）。
"""
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import wiki_harvest  # noqa: E402
from tools.wiki_harvest import main  # noqa: E402


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

def _row(**over):
    base = {
        "id": "p-000000000001",
        "failure_pattern": "pytest: command not found",
        "failure_class": "verification_failure",
        "task_id": "task-a",
        "subtask_id": "sub-1",
        "summary": "worktree 未继承 venv",
        "evidence": "pytest: command not found",
        "root_cause_category": "environment",
        "occurrence_count": 2,
        "first_seen_at": "2026-08-01T10:00:00",
        "last_seen_at": "2026-09-01T10:00:00",
        "status": "resolved",
        "root_cause": "venv 路径相对任务目录，worktree 切换后失效",
        "resolved_by": "task-a/sub-1",
        "stale_after_days": 90,
        "resolution_summary": "TASK.md 注明 source venv 后修复",
        "schema_version": 1,
    }
    base.update(over)
    return base


def _write_problems(path: Path, rows: list) -> Path:
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _patch_paths(monkeypatch, tmp_path, rows):
    """monkeypatch 输入路径与 target（main 在调用时读模块常量）。"""
    source = _write_problems(tmp_path / "problems.jsonl", rows)
    target = tmp_path / "vault" / "wiki" / "syntheses"
    monkeypatch.setattr(wiki_harvest, "DEFAULT_PROBLEMS_PATH", source)
    monkeypatch.setattr(wiki_harvest, "DEFAULT_TARGET", target)
    return target


# ---------------------------------------------------------------------------
# 主场景：3 条 fixture → 只收割 1 条；元数据与三段正文齐备
# ---------------------------------------------------------------------------

def test_harvest_filter_and_metadata(tmp_path, monkeypatch):
    now = datetime.now()
    rows = [
        _row(id="p-harvest0001", status="resolved",
             resolution_summary="TASK.md 注明 source venv 后修复"),
        _row(id="p-nosumm00002", status="opened", resolution_summary=""),
        _row(id="p-dormant0003", status="opened",
             resolution_summary="历史修复（复发重开，长期未复发）",
             last_seen_at=(now - timedelta(days=200)).isoformat(), stale_after_days=90),
    ]
    target = _patch_paths(monkeypatch, tmp_path, rows)

    assert main([]) == 0
    pages = sorted(target.glob("*.md"))
    assert [p.name for p in pages] == ["problem-p-harvest0001.md"]  # 只收割 1 条

    text = pages[0].read_text(encoding="utf-8")
    assert "owner: knowledge-steward" in text
    assert re.search(r"^asof: \d{4}-\d{2}-\d{2}$", text, re.M)
    assert "source: problems.jsonl#p-harvest0001" in text
    assert "tags: [agent_go," in text
    for section in ("## 失败模式", "## 根因", "## 修法"):
        assert section in text
    assert "TASK.md 注明 source venv 后修复" in text
    assert "*最后更新:" in text


def test_dry_run_never_touches_network(tmp_path, monkeypatch):
    """默认路径零外发：urlopen 被替换为炸弹，dry-run 仍应正常完成。"""
    rows = [_row(id="p-harvest0001", resolution_summary="修法一")]
    target = _patch_paths(monkeypatch, tmp_path, rows)

    def _boom(*args, **kwargs):
        raise AssertionError("dry-run 不得发起任何网络请求")

    monkeypatch.setattr(wiki_harvest.urllib.request, "urlopen", _boom)
    assert main([]) == 0
    assert len(list(target.glob("*.md"))) == 1


# ---------------------------------------------------------------------------
# --limit：过滤后截断生效
# ---------------------------------------------------------------------------

def test_limit_truncates_after_filter(tmp_path, monkeypatch):
    rows = [
        _row(id="p-harvest0001", resolution_summary="修法一"),
        _row(id="p-harvest0002", failure_pattern="merge conflict in tag namespace",
             resolution_summary="修法二"),
        _row(id="p-nosumm00003", status="opened", resolution_summary=""),
    ]
    target = _patch_paths(monkeypatch, tmp_path, rows)

    assert main(["--limit", "1"]) == 0
    pages = list(target.glob("*.md"))
    assert [p.name for p in pages] == ["problem-p-harvest0001.md"]

    # 对照：不设 limit 时两条可收割条目都落盘
    assert main([]) == 0
    assert len(list(target.glob("*.md"))) == 2


def test_limit_must_be_positive(tmp_path, monkeypatch):
    rows = [_row(id="p-harvest0001", resolution_summary="修法一")]
    _patch_paths(monkeypatch, tmp_path, rows)
    try:
        main(["--limit", "0"])
        raise SystemExit("argparse 应当报错退出")
    except SystemExit as e:
        assert e.code == 2
