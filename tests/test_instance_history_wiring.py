"""FR-A11（I-4 instance_event/v1）接线层测试：executor TASK.md 注入 + 配置同步。

单元级渲染/解析/加载用例见 tests/test_instance_history.py；本文件只测接线：
- _build_task_md 按 runtime config / meta.json 注入「实例历史卡」段（fail-open）；
- DEFAULT_CONFIG 与 config.example.json 的 instance_history 段同步（漂移防线）。
"""

import json

from agent_go.config import DEFAULT_CONFIG


_EVENT = {
    "ts": "2026-10-31T06:53:39.721347",
    "batch": "exp-20261031-gencontract-genarm",
    "run_id": "swe-x-1031065058",
    "arm": "arm_gold_tdd",
    "instance_id": "instance_ansible__ansible-0ea40e09d1b3",
    "verdict": "resolved",
    "f2p_pass": 1,
    "f2p_total": 1,
    "p2p_regression_count": 0,
    "salvage_flag": False,
}


def _subtask():
    return {
        "id": "sub-1", "title": "实现功能", "description": "写代码",
        "files_hint": "*", "verification": "pytest", "risks": [],
        "depends_on": [], "skills": [], "agent_type": "developer",
        "agent_prompt": "work", "difficulty": "easy",
    }


def _archive(tmp_path, events):
    """写一个 instance-archive 目录（ansible 实例 → short=0ea40e09）。"""
    arc_dir = tmp_path / "instance-archive"
    arc_dir.mkdir(exist_ok=True)
    (arc_dir / "0ea40e09.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8")
    return arc_dir


class TestBuildTaskMdInjection:
    """_build_task_md：实例历史卡注入段（位置=Spec 约束之后，fail-open）。"""

    def test_inject_card_when_enabled(self, tmp_path, logger):
        from agent_go.executor import _build_task_md

        task_dir = tmp_path / "task"
        task_dir.mkdir(parents=True)
        worktree = tmp_path / "wt"
        worktree.mkdir()
        arc_dir = _archive(tmp_path, [_EVENT])

        config = {
            "instance_history": {"enabled": True, "archive_dir": str(arc_dir)},
            "_instance_id": _EVENT["instance_id"],
        }
        task_md, _, _, _ = _build_task_md(
            _subtask(), tmp_path, task_dir, worktree, logger,
            headless=True, config=config,
        )
        assert "实例历史卡" in task_md
        assert "resolved=1" in task_md
        assert "arm_gold_tdd" in task_md

    def test_card_after_spec_section(self, tmp_path, logger):
        from agent_go.executor import _build_task_md

        task_dir = tmp_path / "task"
        task_dir.mkdir(parents=True)
        worktree = tmp_path / "wt"
        worktree.mkdir()
        arc_dir = _archive(tmp_path, [_EVENT])

        config = {
            "instance_history": {"enabled": True, "archive_dir": str(arc_dir)},
            "_instance_id": _EVENT["instance_id"],
            "_spec_acceptance": "- [ ] AC-001 `pytest tests/test_x.py`",
        }
        task_md, _, _, _ = _build_task_md(
            _subtask(), tmp_path, task_dir, worktree, logger,
            headless=True, config=config,
        )
        assert task_md.index("Spec 约束") < task_md.index("实例历史卡"), \
            "历史卡应位于 Spec 约束段之后"

    def test_no_card_when_disabled(self, tmp_path, logger):
        from agent_go.executor import _build_task_md

        task_dir = tmp_path / "task"
        task_dir.mkdir(parents=True)
        worktree = tmp_path / "wt"
        worktree.mkdir()
        _archive(tmp_path, [_EVENT])  # 档案在但未启用 → 不注入

        config = {
            "instance_history": {"enabled": False, "archive_dir": str(tmp_path / "instance-archive")},
            "_instance_id": _EVENT["instance_id"],
        }
        task_md, _, _, _ = _build_task_md(
            _subtask(), tmp_path, task_dir, worktree, logger,
            headless=True, config=config,
        )
        assert "实例历史卡" not in task_md

    def test_fail_open_on_missing_archive(self, tmp_path, logger):
        from agent_go.executor import _build_task_md

        task_dir = tmp_path / "task"
        task_dir.mkdir(parents=True)
        worktree = tmp_path / "wt"
        worktree.mkdir()

        config = {
            "instance_history": {
                "enabled": True, "archive_dir": str(tmp_path / "no-such-dir"),
            },
            "_instance_id": _EVENT["instance_id"],
        }
        task_md, _, _, _ = _build_task_md(
            _subtask(), tmp_path, task_dir, worktree, logger,
            headless=True, config=config,
        )
        assert "实例历史卡" not in task_md  # 档案缺失 → 静默不注入

    def test_resume_path_via_meta_json(self, tmp_path, logger):
        """resume 场景：runtime 无 `_instance_id`，从 task_dir/meta.json 兜底解析。"""
        from agent_go.executor import _build_task_md

        task_dir = tmp_path / "task"
        task_dir.mkdir(parents=True)
        worktree = tmp_path / "wt"
        worktree.mkdir()
        arc_dir = _archive(tmp_path, [_EVENT])
        (task_dir / "meta.json").write_text(
            json.dumps({"task_id": "t-1", "instance_id": _EVENT["instance_id"]}),
            encoding="utf-8")

        config = {"instance_history": {"enabled": True, "archive_dir": str(arc_dir)}}
        task_md, _, _, _ = _build_task_md(
            _subtask(), tmp_path, task_dir, worktree, logger,
            headless=True, config=config,
        )
        assert "实例历史卡" in task_md


class TestConfigSync:
    """instance_history 配置段：DEFAULT_CONFIG 与 config.example.json 同步。"""

    def test_defaults(self):
        section = DEFAULT_CONFIG.get("instance_history")
        assert section == {
            "enabled": False,
            "archive_dir": "",
            "max_events": 20,
        }

    def test_example_json_sync(self):
        """漂移防线：example 含同键同默认值（_comment 除外）。"""
        from pathlib import Path
        example = json.loads(
            (Path(__file__).resolve().parent.parent / "config.example.json").read_text(
                encoding="utf-8"))
        section = example.get("instance_history")
        assert isinstance(section, dict), "config.example.json 缺 instance_history 段"
        for key, value in DEFAULT_CONFIG["instance_history"].items():
            assert section.get(key) == value, f"example.json 的 {key} 与 DEFAULT_CONFIG 漂移"
