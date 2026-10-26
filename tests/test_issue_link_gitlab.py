"""Problem ↔ GitLab Issue 联动（T-C2，ENT-4）测试——全部 mock `glab`，零外发零网络。

同构纪律对照 tests/test_issue_link.py（GitHub 侧）：默认关、默认 dry-run、
幂等三动作、title 去重、fail-open、脱敏。
"""
import json
import logging
import subprocess

from agent_go.issue_link import _issue_sync_entrypoint, issue_title, sync_problems
from agent_go.issue_link_gitlab import sync_gitlab
from agent_go.problems import load, record

PROJECT = "group/repo"
ISSUE_URL = "https://gitlab.com/group/repo/-/issues/42"


def _cfg(**kw):
    """构造 config：issues 段默认 enabled+gitlab_project，其余 kw 全并入 issues。"""
    issues = {"enabled": True, "gitlab_project": PROJECT}
    issues.update(kw)
    return {"issues": issues}


class _FakeGlab:
    """记录 glab 调用；按子命令返回预设结果（零真实 glab）。"""

    def __init__(self, issues=None, fail_all=False, fail_label=False, fail_list=False):
        self.calls = []
        self.issues = issues if issues is not None else []
        self.fail_all = fail_all
        self.fail_label = fail_label
        self.fail_list = fail_list

    def __call__(self, args, capture_output=True, text=True, timeout=30):
        self.calls.append(list(args))
        sub = " ".join(args[1:3])                    # args[0] == "glab"
        if self.fail_all:
            return subprocess.CompletedProcess(args, 1, "", "boom")
        if self.fail_list and sub == "issue list":
            return subprocess.CompletedProcess(args, 1, "", "list boom")
        if self.fail_label and sub == "issue create" and "--label" in args:
            return subprocess.CompletedProcess(args, 1, "", "could not add label: not found")
        if sub == "issue list":
            return subprocess.CompletedProcess(args, 0, json.dumps(self.issues), "")
        if sub == "issue create":
            return subprocess.CompletedProcess(args, 0, f"{ISSUE_URL}\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def actions(self):
        return [" ".join(c[1:3]) for c in self.calls]


def _patch_glab(monkeypatch, fake):
    monkeypatch.setattr("agent_go.issue_link_gitlab.subprocess.run", fake)
    monkeypatch.setattr("agent_go.issue_link_gitlab.shutil.which", lambda _n: "/usr/bin/glab")


# ── 开关与 fail-open ────────────────────────────────────────────────

def test_disabled_by_default_makes_no_calls(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-p", task_id="t")
    fake = _FakeGlab()
    _patch_glab(monkeypatch, fake)
    res = sync_gitlab(path, config=_cfg(enabled=False), dry_run=False)
    assert res == [] and fake.calls == []
    assert load(path)[0].github_issue == ""


def test_glab_missing_fails_open_with_empty_result(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-p", task_id="t")
    monkeypatch.setattr("agent_go.issue_link_gitlab.shutil.which", lambda _n: None)
    res = sync_gitlab(path, config=_cfg(), dry_run=False)      # enabled + project 都齐
    assert res == []                                            # fail-open：空结果，不抛异常
    assert load(path)[0].github_issue == ""                    # 未写标记，下次重试


def test_missing_project_skips_with_warning(tmp_path, monkeypatch, caplog):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-p", task_id="t")
    fake = _FakeGlab()
    _patch_glab(monkeypatch, fake)
    with caplog.at_level(logging.WARNING, logger="agent_go.issue_link_gitlab"):
        res = sync_gitlab(path, config={"issues": {"enabled": True}}, dry_run=False)
    assert res == [] and fake.calls == []                       # 整批跳过
    assert "gitlab_project" in caplog.text


# ── 三动作：create / note / close ──────────────────────────────────

def test_creates_issue_and_writes_back_then_idempotent(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="verification_failure:pytest -q", failure_class="verification_failure",
           task_id="task-x")
    fake = _FakeGlab()
    _patch_glab(monkeypatch, fake)

    rows = sync_gitlab(path, config=_cfg(), dry_run=False)
    assert rows[0]["action"] == "create" and rows[0]["ok"] is True
    assert fake.actions() == ["issue list", "issue create"]
    list_args, create_args = fake.calls
    assert "--output" in list_args and "json" in list_args      # JSON 输出旗标
    assert "--repo" in list_args and PROJECT in list_args
    assert create_args[1:3] == ["issue", "create"]
    assert "--description" in create_args                       # glab 用 --description（gh 为 --body）
    assert "--label" in create_args
    saved = load(path)[0]
    assert saved.github_issue == ISSUE_URL
    assert saved.issue_synced["number"] == "42" and saved.issue_synced["status"] == "opened"

    # 幂等：再同步无漂移 → 无新调用
    assert sync_gitlab(path, config=_cfg(), dry_run=False) == []
    assert len(fake.calls) == 2


def test_notes_on_recurrence_and_closes_on_resolution(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    p = record(path, failure_pattern="shell_fail:cmd", task_id="task-x")
    p.github_issue = "https://gitlab.com/group/repo/-/issues/7"
    p.issue_synced = {"occurrence_count": 1, "status": "opened", "number": "7"}
    p.occurrence_count = 2
    path.write_text(json.dumps(p.__dict__, ensure_ascii=False) + "\n", encoding="utf-8")

    fake = _FakeGlab()
    _patch_glab(monkeypatch, fake)
    rows = sync_gitlab(path, config=_cfg(), dry_run=False)
    assert rows[0]["action"] == "comment" and rows[0]["ok"] is True
    assert fake.actions() == ["issue note"]                     # 复发→note，无需 issue list
    assert fake.calls[0][3] == "7" and "--message" in fake.calls[0]

    # resolved → close（glab close 不带评论旗标：先 note 后 close，镜像 gh --comment）
    rows0 = load(path)
    rows0[0].status = "resolved"
    rows0[0].resolution_summary = "换用 shlex 解析后通过"
    path.write_text(json.dumps(rows0[0].__dict__, ensure_ascii=False) + "\n", encoding="utf-8")
    rows = sync_gitlab(path, config=_cfg(), dry_run=False)
    assert rows[0]["action"] == "close" and rows[0]["ok"] is True
    assert fake.actions() == ["issue note", "issue note", "issue close"]


def test_label_missing_retries_without_label(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-lab", task_id="t")
    fake = _FakeGlab(fail_label=True)
    _patch_glab(monkeypatch, fake)
    rows = sync_gitlab(path, config=_cfg(), dry_run=False)
    assert rows[0]["ok"] is True and rows[0]["action"] == "create"
    creates = [c for c in fake.calls if c[1:3] == ["issue", "create"]]
    assert len(creates) == 2 and "--label" not in creates[1]


def test_list_failure_skips_dedup_and_still_creates(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-ls", task_id="t")
    fake = _FakeGlab(fail_list=True)
    _patch_glab(monkeypatch, fake)
    rows = sync_gitlab(path, config=_cfg(), dry_run=False)
    assert rows[0]["ok"] is True and fake.actions() == ["issue list", "issue create"]


def test_glab_failure_fails_open_per_problem(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-boom", task_id="t")
    fake = _FakeGlab(fail_all=True)
    _patch_glab(monkeypatch, fake)
    rows = sync_gitlab(path, config=_cfg(), dry_run=False)
    assert rows[0]["ok"] is False and "glab issue create 失败" in rows[0]["detail"]
    assert load(path)[0].github_issue == ""                     # 失败不写标记

    def _timeout(*_a, **_k):
        raise subprocess.TimeoutExpired("glab", 30)
    monkeypatch.setattr("agent_go.issue_link_gitlab.subprocess.run", _timeout)
    rows = sync_gitlab(path, config=_cfg(), dry_run=False)
    assert rows[0]["ok"] is False and "超时" in rows[0]["detail"]


# ── dry-run 与去重 ─────────────────────────────────────────────────

def test_dry_run_plans_without_glab_calls(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-dry", task_id="t")
    fake = _FakeGlab()
    _patch_glab(monkeypatch, fake)
    rows = sync_gitlab(path, config=_cfg())                     # 默认 dry_run=True
    assert rows and rows[0]["action"] == "create" and rows[0]["ok"] is True
    assert "dry-run" in rows[0]["detail"]
    assert fake.calls == []                                     # 只打印计划，不调 glab
    assert load(path)[0].github_issue == ""


def test_title_prefix_dedup_adopts_existing_issue(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="verification_failure:pytest -q",
           failure_class="verification_failure", task_id="t")
    same_title = issue_title(load(path)[0])
    existing = [{"title": same_title, "web_url": "https://gitlab.com/group/repo/-/issues/9"}]
    fake = _FakeGlab(issues=existing)
    _patch_glab(monkeypatch, fake)
    rows = sync_gitlab(path, config=_cfg(), dry_run=False)
    assert fake.actions() == ["issue list"]                     # 同题已存在 → 不 create
    saved = load(path)[0]
    assert saved.github_issue == "https://gitlab.com/group/repo/-/issues/9"
    assert saved.issue_synced["number"] == "9"
    assert rows[0]["ok"] is True and "去重" in rows[0]["detail"]
    # 幂等：已被收编 → 下次无漂移
    assert sync_gitlab(path, config=_cfg(), dry_run=False) == []

    # 前缀方向也命中（failure_pattern 80 字符截断漂移容忍）
    path2 = tmp_path / "p2.jsonl"
    record(path2, failure_pattern="verification_failure:pytest -q", failure_class="verification_failure",
           task_id="t")
    fake2 = _FakeGlab(issues=[{"title": same_title[:30], "web_url": ISSUE_URL}])
    _patch_glab(monkeypatch, fake2)
    rows = sync_gitlab(path2, config=_cfg(), dry_run=False)
    assert fake2.actions() == ["issue list"] and rows[0]["ok"] is True
    assert load(path2)[0].github_issue == ISSUE_URL


# ── 脱敏（复用 issue_link 的 scrubbed；import 复用不复制） ──────────

def test_create_body_scrubs_paths_and_omits_evidence(tmp_path, monkeypatch):
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-scrub", task_id="t",
           summary="失败于 /Users/bob/proj/src/a.py",
           evidence="leaked /Users/bob/proj/.agent_go/task-1/output.log")
    fake = _FakeGlab()
    _patch_glab(monkeypatch, fake)
    sync_gitlab(path, config=_cfg(), dry_run=False)
    create_args = fake.calls[1]
    body = create_args[create_args.index("--description") + 1]
    title = create_args[create_args.index("--title") + 1]
    for text in (body, title):
        assert "/Users/" not in text and "/home/" not in text and ".agent_go" not in text
    assert "<home>" in body
    assert "evidence" not in body                               # 默认不外发本地证据
    path2 = tmp_path / "p2.jsonl"
    record(path2, failure_pattern="gl-scrub-ev", task_id="t",
           summary="失败于 /Users/bob/proj/src/a.py",
           evidence="leaked /Users/bob/proj/.agent_go/task-1/output.log")
    with_ev = sync_gitlab(path2, config=_cfg(include_evidence=True), dry_run=False)
    assert with_ev[0]["ok"] is True
    body2 = fake.calls[-1][fake.calls[-1].index("--description") + 1]
    assert "evidence" in body2 and "/Users/" not in body2       # 带证据时也脱敏


# ── 平台分派（issue_link._issue_sync_entrypoint） ─────────────────

def test_entrypoint_dispatches_by_platform(tmp_path, monkeypatch):
    from unittest.mock import patch

    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gl-dispatch", task_id="t")
    seen = {}

    with patch("agent_go.issue_link_gitlab.sync_gitlab", side_effect=lambda *a, **k: seen.setdefault("gitlab", (a, k)) or []):
        _issue_sync_entrypoint(_cfg(platform="gitlab"), path, task_id="t")   # 无 dry_run → GitLab 默认 True
    gl_args, gl_kw = seen["gitlab"]
    assert gl_args[0] == path and gl_kw["config"]["issues"]["platform"] == "gitlab"
    assert gl_kw["dry_run"] is True and gl_kw["task_id"] == "t"
    assert "repo" not in gl_kw                                  # repo 是 GitHub 专属，不透传

    with patch("agent_go.issue_link.sync_problems", side_effect=lambda *a, **k: seen.setdefault("gh", (a, k)) or {}):
        _issue_sync_entrypoint({"issues": {}}, path, dry_run=False, repo="o/r", limit=5)
    gh_args, gh_kw = seen["gh"]
    assert gh_args[0] == path and gh_kw["dry_run"] is False and gh_kw["repo"] == "o/r"
    assert gh_kw["limit"] == 5                                  # 既有路径参数不变

    with patch("agent_go.issue_link.sync_problems", side_effect=lambda *a, **k: seen.setdefault("gh2", k) or {}):
        with patch("agent_go.issue_link.logger") as mock_logger:
            _issue_sync_entrypoint({"issues": {"platform": "gitea"}}, path, dry_run=True)
    assert "gh2" in seen and mock_logger.warning.called         # 未知平台回退 GitHub 并警告


def test_github_side_unchanged_by_dispatch_addition(tmp_path, monkeypatch):
    """分派函数是纯新增：直接调用 sync_problems 的既有行为不受影响（GitHub 侧不劣化）。"""
    path = tmp_path / "problems.jsonl"
    record(path, failure_pattern="gh-keep", task_id="t")
    from agent_go import issue_link
    fake_calls = []

    def fake_run(args, **_k):
        fake_calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "https://github.com/o/r/issues/5\n", "")

    monkeypatch.setattr(issue_link.subprocess, "run", fake_run)
    monkeypatch.setattr(issue_link.shutil, "which", lambda _n: "/usr/bin/gh")
    res = sync_problems(path, config={"issues": {"enabled": True}})
    assert res["created"] == 1 and fake_calls and fake_calls[0][0] == "gh"
