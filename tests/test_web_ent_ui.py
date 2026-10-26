"""阶段十六 UI 配套批测试：知识 tab / 责任卡片 / 配置目录 / 场景包下拉。

task-list-2026-10-26.md §UI 层配套评估（T-A2 / T-B2 / T-B3 / T-C1 / T-C5 / T-C6）：
三个新只读 GET 端点（/api/knowledge、/api/tasks/<id>/registry、/api/catalog）的
数据层字段与徽标逻辑 + handler 路由 404 / 鉴权（沿用既有模式）。
全部只读展示面：不触碰写处置端点（web_ops）。
"""
import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Generator

import pytest


@pytest.fixture
def ent_env(tmp_path: Path, monkeypatch) -> Generator[dict, None, None]:
    """构造阶段十六数据环境：problems / registry 任务 / triggers / packs / 角色卡。

    AGENT_GO_DIR 与 load_config 均打在 web_server 命名空间（web_data 经 _root()
    运行时解析，与既有 web 测试同一 patch 面）。
    """
    import agent_go.web_server as ws

    data_dir = tmp_path / "agent_go_data"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(ws, "AGENT_GO_DIR", data_dir)
    monkeypatch.setattr("agent_go.config.AGENT_GO_DIR", data_dir)

    # problems.jsonl：三条 Problem（resolved×2 排第一 / 已过期 / 已休眠）
    from agent_go import problems as problems_mod

    problems_path = data_dir / "problems.jsonl"
    dormant = problems_mod.record(
        problems_path, failure_pattern="pytest_not_found",
        failure_class="verification_failure", task_id="task-x",
        summary="worktree 未继承 venv", stale_after_days=7)
    all_p = problems_mod.load(problems_path)
    for p in all_p:  # 手工把 last_seen_at 回拨 30 天（record 只写 now）→ 触发休眠
        if p.id == dormant.id:
            p.last_seen_at = (datetime.now() - timedelta(days=30)).isoformat()
    problems_mod._save(problems_path, all_p)
    problems_mod.record(
        problems_path, failure_pattern="shell_fail",
        failure_class="verification_failure", owner="alice",
        expires_at=(datetime.now() - timedelta(days=1)).isoformat())
    p3 = problems_mod.record(problems_path, failure_pattern="loop_truncation")
    problems_mod.record(problems_path, failure_pattern="loop_truncation")
    problems_mod.mark_resolved(
        problems_path, p3.id, resolved_by="commit-1",
        resolution_summary="循环体截断：逐项处理移入循环内")

    # 任务 A：带 agent_spawn 登记（一条链合规 + 一条终点非人类例外点）
    task_a = data_dir / "task-20261026-100000-111-aaaa"
    task_a.mkdir()
    (task_a / "meta.json").write_text(json.dumps({
        "task": "登记任务", "status": "DELIVERY_READY", "status_schema_version": 1,
        "repo": "/tmp/r", "subtasks": [], "results": [],
    }), encoding="utf-8")
    from agent_go.responsibility_registry import build_registry_entry
    ok_entry = build_registry_entry(
        task_a.name, "sub-1", initiator="web:admin", domain=task_a.name,
        permission_ref="claude/easy", escalation_path="web:admin|plan_confirm",
        backend="claude", model="claude-haiku-4-5")
    bad_entry = build_registry_entry(
        task_a.name, "sub-2", initiator="cli", domain=task_a.name,
        permission_ref="dsh/hard", escalation_path="agent:fixer|auto_fixer",
        backend="dsh", model="m1")
    with (task_a / "events.jsonl").open("w", encoding="utf-8") as f:
        for seq, e in enumerate([ok_entry, bad_entry], start=1):
            f.write(json.dumps({"seq": seq, "ts": e["ts"], "type": "agent_spawn",
                                "data": e}, ensure_ascii=False) + "\n")

    # 任务 B：P0 前旧任务（无 events.jsonl → 无登记）
    task_b = data_dir / "task-20200101-000000-222-bbbb"
    task_b.mkdir()
    (task_b / "meta.json").write_text(json.dumps({
        "task": "旧任务", "status": "DELIVERY_READY", "status_schema_version": 1,
        "repo": "/tmp/r2", "subtasks": [], "results": [],
    }), encoding="utf-8")

    # triggers.json：两条规则（interval 启用 / file_watch 停用）
    (data_dir / "triggers.json").write_text(json.dumps({"triggers": [
        {"name": "weekly-report", "type": "interval",
         "match": {"every_minutes": 10080}, "kanban_column": "brainstorm"},
        {"name": "paused-watch", "type": "file_watch", "enabled": False,
         "match": {"dir": "/tmp"}, "kanban_column": "backlog"},
    ]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr("agent_go.triggers.AGENT_GO_DIR", data_dir)

    # packs：用户包 + 内置包各一（list_packs 双根路径常量，测试可替换）
    import agent_go.packs as packs_mod
    user_root = tmp_path / "user_packs"
    builtin_root = tmp_path / "builtin_packs"
    monkeypatch.setattr(packs_mod, "USER_PACKS_ROOT", user_root)
    monkeypatch.setattr(packs_mod, "BUILTIN_PACKS_ROOT", builtin_root)
    for root, name, ver in [(user_root, "ent-release", "1.2.0"),
                            (builtin_root, "example-minimal", "0.1.0")]:
        pack_dir = root / name
        pack_dir.mkdir(parents=True)
        (pack_dir / "pack.json").write_text(
            json.dumps({"name": name, "version": ver}), encoding="utf-8")

    # 角色卡：用户自定义一张（developer/architect 等 builtin 由 agents 模块提供）
    import agent_go.agents as agents_mod
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    monkeypatch.setattr(agents_mod, "AGENT_GO_AGENTS_DIR", agents_dir)
    (agents_dir / "security-reviewer.json").write_text(json.dumps({
        "type": "security-reviewer", "description": "安全审查角色卡",
    }, ensure_ascii=False), encoding="utf-8")

    # load_config：固定最小配置（连接器目录数据源；不含 wiki → 知识页显示未接入）
    base_cfg = {
        "mcp_servers": {
            "_comment": "注释样例键应被目录跳过",
            "playwright": {"command": "npx", "args": ["@playwright/mcp@latest"],
                           "enabled": False, "scope": "worker"},
        },
        "issues": {"platform": "github", "enabled": False},
        "verification": {"scanners": [
            {"name": "semgrep", "blocking": False, "command": "semgrep scan"}]},
    }
    monkeypatch.setattr(ws, "load_config", lambda: json.loads(json.dumps(base_cfg)))

    yield {"dir": data_dir, "task_a": task_a.name, "task_b": task_b.name,
           "problems_path": problems_path}


@pytest.fixture
def base_url(ent_env) -> Generator[str, None, None]:
    """真实短生命周期 HTTP 服务（与 test_web_server.py 同模式，无 token=开放）。"""
    import agent_go.web_server as ws
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), ws.WebHandler)
    server.admin_token = ""
    server.viewer_token = ""
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def _get(url: str):
    with urllib.request.urlopen(url) as r:
        return r.status, json.loads(r.read())


class TestApiKnowledge:
    """GET /api/knowledge（T-B2）：字段 + 徽标逻辑 + wiki 提示。"""

    def test_rows_sorted_with_badges(self, ent_env):
        from agent_go.web_data import api_knowledge
        d = api_knowledge()
        assert d["total"] == 3
        counts = [p["occurrence_count"] for p in d["problems"]]
        assert counts == sorted(counts, reverse=True)  # 按出现次数降序
        top = d["problems"][0]
        assert top["failure_pattern"] == "loop_truncation"
        assert top["status"] == "resolved"
        assert "循环体截断" in top["resolution_summary"]
        by_pattern = {p["failure_pattern"]: p for p in d["problems"]}
        # 已过期徽标位（T-B1 expires_at 已过）
        assert by_pattern["shell_fail"]["is_expired"] is True
        assert by_pattern["shell_fail"]["owner"] == "alice"
        assert by_pattern["shell_fail"]["expires_at"]
        # 已休眠徽标位（H3 半衰期：opened 且 30 天未复发 > 7 天）
        assert by_pattern["pytest_not_found"]["is_dormant"] is True
        assert by_pattern["pytest_not_found"]["is_expired"] is False
        assert by_pattern["pytest_not_found"]["stale_after_days"] == 7
        # 聚合（复用 problems.aggregate）
        assert d["aggregate"]["total"] == 3
        assert d["aggregate"]["status_counts"]["resolved"] == 1
        assert d["aggregate"]["dormant_count"] == 1
        # wiki 未接入（fixture 配置无 mcp_servers.wiki）
        assert d["wiki"]["configured"] is False
        assert d["source_path"].endswith("problems.jsonl")

    def test_top_n_limit(self, ent_env):
        from agent_go.web_data import api_knowledge
        assert len(api_knowledge(limit=2)["problems"]) == 2

    def test_wiki_hint_from_vault_path(self, ent_env, monkeypatch):
        import agent_go.web_server as ws
        from agent_go.web_data import api_knowledge
        cfg = {"mcp_servers": {"wiki": {
            "command": "uvx", "args": ["wiki-mcp"],
            "vault_path": "/Users/me/agent_go-wiki",
            "tool_filter": ["search", "read", "list"], "enabled": True}}}
        monkeypatch.setattr(ws, "load_config", lambda: cfg)
        d = api_knowledge()
        assert d["wiki"]["configured"] is True
        assert d["wiki"]["hint"] == "/Users/me/agent_go-wiki"

    def test_wiki_hint_fallback_command_args(self, ent_env, monkeypatch):
        import agent_go.web_server as ws
        from agent_go.web_data import api_knowledge
        cfg = {"mcp_servers": {"wiki": {
            "command": "uvx", "args": ["wiki-mcp", "--vault", "/vault/x"], "enabled": True}}}
        monkeypatch.setattr(ws, "load_config", lambda: cfg)
        d = api_knowledge()
        assert d["wiki"]["configured"] is True
        assert "/vault/x" in d["wiki"]["hint"]


class TestApiTaskRegistry:
    """GET /api/tasks/<id>/registry（T-A2 / ADR-017）。"""

    def test_registered_with_chain_violation(self, ent_env):
        from agent_go.web_data import api_task_registry
        d = api_task_registry(ent_env["task_a"])
        assert d["registered"] is True
        assert d["task_id"] == ent_env["task_a"]
        assert len(d["entries"]) == 2
        sub1 = d["entries"][0]
        assert sub1["subtask_id"] == "sub-1"
        assert sub1["initiator"] == "web:admin"
        assert sub1["domain"] == ent_env["task_a"]
        assert sub1["permission_ref"] == "claude/easy"
        assert sub1["escalation_hops"] == ["web:admin", "plan_confirm"]
        assert sub1["contract"] == "v1"
        assert sub1["backend"] == "claude"
        # sub-2 终点 auto_fixer 非人类例外点 → 链校验失败
        assert d["chain_ok"] is False
        assert len(d["violations"]) == 1
        assert "sub-2" in d["violations"][0]

    def test_legacy_task_no_registry(self, ent_env):
        from agent_go.web_data import api_task_registry
        d = api_task_registry(ent_env["task_b"])
        assert d["registered"] is False  # 前端显示「P0 前任务无登记」
        assert d["entries"] == []
        assert d["violations"] == []
        assert d["chain_ok"] is True

    def test_unknown_or_invalid_task_none(self, ent_env):
        from agent_go.web_data import api_task_registry
        assert api_task_registry("task-20990101-000000-333-cccc") is None
        assert api_task_registry("../../etc/passwd") is None  # 路径穿越面

    def test_valid_chain_ok(self, ent_env):
        from agent_go.web_data import api_task_registry
        # 只留合规条目 → chain_ok
        entries = [{"subtask_id": "sub-1", "registry": {
            "escalation_path": "cli|failure_review"}}]
        task_dir = Path(ent_env["dir"]) / ent_env["task_a"]
        with (task_dir / "events.jsonl").open("w", encoding="utf-8") as f:
            f.write(json.dumps({"seq": 1, "ts": 1, "type": "agent_spawn",
                                "data": entries[0]}) + "\n")
        d = api_task_registry(ent_env["task_a"])
        assert d["chain_ok"] is True
        assert d["registered"] is True


class TestApiCatalog:
    """GET /api/catalog（T-C6 角色卡 / T-C1 触发器 / T-C5 连接器 / T-B3 场景包）。"""

    def test_agent_types(self, ent_env):
        from agent_go.web_data import api_catalog
        types = {a["type"]: a for a in api_catalog()["agent_types"]}
        assert types["security-reviewer"]["source"] == "user"
        assert types["security-reviewer"]["description"] == "安全审查角色卡"
        assert types["developer"]["source"] == "builtin"
        assert types["architect"]["source"] == "builtin"

    def test_triggers_rules(self, ent_env):
        from agent_go.web_data import api_catalog
        tg = api_catalog()["triggers"]
        assert tg["configured"] is True
        rules = {r["name"]: r for r in tg["rules"]}
        assert rules["weekly-report"]["type"] == "interval"
        assert rules["weekly-report"]["enabled"] is True  # 缺省视为启用（与内核一致）
        assert rules["paused-watch"]["enabled"] is False

    def test_triggers_unconfigured_means_off(self, ent_env):
        (ent_env["dir"] / "triggers.json").unlink()
        from agent_go.web_data import api_catalog
        tg = api_catalog()["triggers"]
        assert tg["configured"] is False
        assert tg["rules"] == []

    def test_connectors_same_source_as_cli(self, ent_env):
        from agent_go.web_data import api_catalog
        cn = api_catalog()["connectors"]
        names = [s["name"] for s in cn["mcp_servers"]]
        assert "playwright" in names
        assert all(not n.startswith("_") for n in names)  # 注释样例键跳过
        pw = next(s for s in cn["mcp_servers"] if s["name"] == "playwright")
        assert pw["enabled"] is False
        assert pw["scope"] == "worker"
        assert pw["tools"] == []
        assert cn["issues"] == {"platform": "github", "enabled": False}
        assert cn["scanners"][0]["name"] == "semgrep"
        assert cn["scanners"][0]["blocking"] is False

    def test_packs(self, ent_env):
        from agent_go.web_data import api_catalog
        packs = {p["name"]: p for p in api_catalog()["packs"]}
        assert packs["ent-release"] == {"name": "ent-release", "version": "1.2.0",
                                        "source": "user"}
        assert packs["example-minimal"]["source"] == "builtin"


class TestRoutes:
    """handler 路由：三端点 200 形状 + 404（沿用既有模式）。"""

    def test_knowledge(self, base_url):
        status, d = _get(f"{base_url}/api/knowledge")
        assert status == 200
        assert d["total"] == 3
        assert isinstance(d["problems"], list)
        assert "aggregate" in d and "wiki" in d

    def test_task_registry(self, base_url, ent_env):
        _, d = _get(f"{base_url}/api/tasks/{ent_env['task_a']}/registry")
        assert d["registered"] is True
        assert d["chain_ok"] is False
        _, d = _get(f"{base_url}/api/tasks/{ent_env['task_b']}/registry")
        assert d["registered"] is False

    def test_task_registry_404(self, base_url):
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(
                f"{base_url}/api/tasks/task-20990101-000000-333-cccc/registry")
        assert ei.value.code == 404

    def test_catalog(self, base_url):
        status, d = _get(f"{base_url}/api/catalog")
        assert status == 200
        assert any(a["type"] == "developer" for a in d["agent_types"])
        assert any(p["name"] == "ent-release" for p in d["packs"])
        assert d["triggers"]["configured"] is True

    def test_unknown_api_404(self, base_url):
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(f"{base_url}/api/ent-unknown")
        assert ei.value.code == 404


class TestRoutesAuth:
    """新 GET 端点沿用既有 admin/viewer 鉴权（read 档：两角色均可读）。"""

    def test_knowledge_auth(self, ent_env):
        import agent_go.web_server as ws
        from http.server import ThreadingHTTPServer

        server = ThreadingHTTPServer(("127.0.0.1", 0), ws.WebHandler)
        server.admin_token = "sec"
        server.viewer_token = "view"
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        host, port = server.server_address[:2]
        base = f"http://127.0.0.1:{port}"
        try:
            # 无 token → 401
            with pytest.raises(urllib.error.HTTPError) as ei:
                urllib.request.urlopen(f"{base}/api/knowledge")
            assert ei.value.code == 401
            # viewer（只读角色）→ 三端点均可读
            for path in ("/api/knowledge", "/api/catalog",
                         f"/api/tasks/{ent_env['task_a']}/registry"):
                req = urllib.request.Request(
                    f"{base}{path}", headers={"Authorization": "Bearer view"})
                with urllib.request.urlopen(req) as r:
                    assert r.status == 200
            # 认证后访问不存在任务 → 404（非 401）
            req = urllib.request.Request(
                f"{base}/api/tasks/task-20990101-000000-333-cccc/registry",
                headers={"Authorization": "Bearer view"})
            with pytest.raises(urllib.error.HTTPError) as ei:
                urllib.request.urlopen(req)
            assert ei.value.code == 404
        finally:
            server.shutdown()
            server.server_close()
