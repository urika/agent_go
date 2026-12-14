"""测试 agents.py 角色卡章程字段（version/updated + charter 标记）

覆盖场景:
  - 带 version 的用户卡：load 带出 version/updated，list 标记 charter=ok
  - 缺 version 的用户卡：list 标记 charter=missing-version，load 不失败
  - version 字段非字符串（数字等）：容错归一为空串，不报错
  - 坏 JSON 用户卡：list 跳过（fail-open 不回归），其余卡与内置卡不受影响
  - 内置卡行：version/updated 输出空串，且不带 charter 标记

隔离：tmp_path + patch AGENT_GO_AGENTS_DIR，绝不触碰真实 ~/.agent_go/agents。
"""

import json
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_go.agents import list_agent_types, load_agent_type


def _make_agents_dir(tmp_path):
    """在临时目录下建用户卡目录，返回供 patch 用的路径。"""
    d = tmp_path / "agents"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_card(agents_dir, name, payload):
    """写入一张卡；payload 为 dict 时序列化为 JSON，字符串原样写入。"""
    if isinstance(payload, dict):
        payload = json.dumps(payload, ensure_ascii=False)
    (agents_dir / "{}.json".format(name)).write_text(payload, encoding="utf-8")


class TestUserCardWithVersion:
    """带 version 的用户卡：load/list 正确带出"""

    def test_load_carries_version_and_updated(self, tmp_path):
        d = _make_agents_dir(tmp_path)
        _write_card(d, "chartered-role", {
            "description": "有章程的角色",
            "version": "1.2.0",
            "updated": "2026-12-14",
        })
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            agent = load_agent_type("chartered-role")
        assert agent is not None
        assert agent.type_name == "chartered-role"
        assert agent.version == "1.2.0"
        assert agent.updated == "2026-12-14"

    def test_list_marks_charter_ok(self, tmp_path):
        d = _make_agents_dir(tmp_path)
        _write_card(d, "chartered-role", {
            "description": "有章程的角色",
            "version": "1.2.0",
            "updated": "2026-12-14",
        })
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            agents = list_agent_types()
        rows = [a for a in agents if a["type"] == "chartered-role"]
        assert len(rows) == 1
        assert rows[0]["source"] == "user"
        assert rows[0]["version"] == "1.2.0"
        assert rows[0]["updated"] == "2026-12-14"
        assert rows[0]["charter"] == "ok"


class TestUserCardMissingVersion:
    """缺 version 的用户卡：标记 missing-version 且 load 不失败"""

    def test_load_does_not_fail(self, tmp_path):
        d = _make_agents_dir(tmp_path)
        _write_card(d, "no-version-role", {"description": "无章程角色"})
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            agent = load_agent_type("no-version-role")
        assert agent is not None
        assert agent.version == ""
        assert agent.updated == ""

    def test_list_marks_missing_version(self, tmp_path):
        d = _make_agents_dir(tmp_path)
        _write_card(d, "no-version-role", {"description": "无章程角色"})
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            agents = list_agent_types()
        row = [a for a in agents if a["type"] == "no-version-role"][0]
        assert row["charter"] == "missing-version"
        assert row["version"] == ""
        assert row["updated"] == ""

    def test_explicit_empty_version_is_missing(self, tmp_path):
        """version 显式为空串同样视为 missing-version"""
        d = _make_agents_dir(tmp_path)
        _write_card(d, "empty-version-role", {"version": ""})
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            agents = list_agent_types()
        row = [a for a in agents if a["type"] == "empty-version-role"][0]
        assert row["charter"] == "missing-version"

    def test_non_string_version_tolerated(self, tmp_path):
        """version 为数字等非字符串：容错归一为空串，load/list 均不报错"""
        d = _make_agents_dir(tmp_path)
        _write_card(d, "numeric-version-role", {"version": 2, "updated": None})
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            agent = load_agent_type("numeric-version-role")
            agents = list_agent_types()
        assert agent is not None
        assert agent.version == ""
        row = [a for a in agents if a["type"] == "numeric-version-role"][0]
        assert row["version"] == ""
        assert row["charter"] == "missing-version"


class TestBadJsonUserCard:
    """坏 JSON 用户卡：list 跳过（fail-open 不回归）"""

    def test_bad_json_skipped_others_visible(self, tmp_path):
        d = _make_agents_dir(tmp_path)
        _write_card(d, "broken-card", "{not valid json")
        _write_card(d, "good-card", {"description": "ok", "version": "0.1"})
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            agents = list_agent_types()
        names = [a["type"] for a in agents]
        assert "broken-card" not in names
        good = [a for a in agents if a["type"] == "good-card"]
        assert len(good) == 1 and good[0]["charter"] == "ok"
        # 内置卡不受坏卡影响
        assert any(a["type"] == "developer" and a["source"] == "builtin" for a in agents)

    def test_bad_json_load_falls_back(self, tmp_path):
        """坏 JSON 用户卡 load 失败后降级（非内置名 → None，不抛异常）"""
        d = _make_agents_dir(tmp_path)
        _write_card(d, "broken-card", "{not valid json")
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            assert load_agent_type("broken-card") is None
            assert load_agent_type("developer").type_name == "developer"


class TestBuiltinRows:
    """内置卡行：version/updated 空串，不带 charter 标记"""

    def test_builtin_empty_version_fields(self, tmp_path):
        d = _make_agents_dir(tmp_path)
        with patch("agent_go.agents.AGENT_GO_AGENTS_DIR", d):
            agents = list_agent_types()
        builtins = [a for a in agents if a["source"] == "builtin"]
        assert len(builtins) >= 4
        for row in builtins:
            assert row["version"] == ""
            assert row["updated"] == ""
            assert "charter" not in row

    def test_builtin_load_default_empty(self):
        """内置卡 load 后 version/updated 为默认空串"""
        agent = load_agent_type("developer")
        assert agent is not None
        assert agent.version == ""
        assert agent.updated == ""
