"""I-7 asset-supply/v1 接线层测试：executor TASK.md 注入 + spec 元数据 + 漂移。

单元级读取/过滤/渲染用例见 tests/test_supply_consumer.py；本文件只测接线：
- _build_task_md 按 runtime config 注入「供给参考」段（fail-open，位置在历史卡后）；
- Spec `supply_facets:` 解析（占位行/行内注释/多分隔符）与模板说明。
"""

import json

from agent_go.spec import parse_spec, render_spec_template


_MIN_SPEC = """# Task Spec: 供给接线

## 1. 目标（做什么）
REQ-001 实现一个功能。

## 2. 动机（为什么）
需要它。

## 3. 范围（动哪里，不动哪里）
- `src/app.py`

## 4. 约束
- 不新增依赖

## 5. 验收标准（怎么算做完）
- [ ] AC-001 `pytest tests/test_app.py -q` 通过

## 6. 参考资料
无

## 7. 已知风险
无
"""


def _subtask():
    return {
        "id": "sub-1", "title": "实现功能", "description": "写代码",
        "files_hint": "*", "verification": "pytest", "risks": [],
        "depends_on": [], "skills": [], "agent_type": "developer",
        "agent_prompt": "work", "difficulty": "easy",
    }


def _card(page="sec.md", *, review="approved", stale=False, facets=None):
    return {
        "page": page,
        "title": ["knowledge_card", page],
        "source": "raw/a.pdf#page=1",
        "facets": ["安全"] if facets is None else facets,
        "human_review": review,
        "stale": stale,
        "body_chars": 100,
    }


def _cards_file(tmp_path, rows):
    p = tmp_path / "wiki-cards.jsonl"
    p.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return p


def _build(tmp_path, logger, config):
    from agent_go.executor import _build_task_md

    task_dir = tmp_path / "task"
    task_dir.mkdir(parents=True, exist_ok=True)
    worktree = tmp_path / "wt"
    worktree.mkdir(exist_ok=True)
    return _build_task_md(
        _subtask(), tmp_path, task_dir, worktree, logger,
        headless=True, config=config,
    )[0]


class TestBuildTaskMdInjection:
    def test_inject_supply_when_enabled(self, tmp_path, logger):
        cards = _cards_file(tmp_path, [_card("sec.md")])
        task_md = _build(tmp_path, logger, {
            "asset_supply": {"enabled": True, "wiki_export": str(cards)},
        })
        assert "## 供给参考" in task_md
        assert "`sec.md`" in task_md

    def test_disabled_no_section(self, tmp_path, logger):
        cards = _cards_file(tmp_path, [_card("sec.md")])
        task_md = _build(tmp_path, logger, {
            "asset_supply": {"enabled": False, "wiki_export": str(cards)},
        })
        assert "供给参考" not in task_md

    def test_pending_gate_no_section(self, tmp_path, logger):
        cards = _cards_file(tmp_path, [_card("sec.md", review="pending")])
        task_md = _build(tmp_path, logger, {
            "asset_supply": {"enabled": True, "wiki_export": str(cards)},
        })
        assert "供给参考" not in task_md

    def test_section_after_spec_constraints(self, tmp_path, logger):
        cards = _cards_file(tmp_path, [_card("sec.md")])
        task_md = _build(tmp_path, logger, {
            "asset_supply": {"enabled": True, "wiki_export": str(cards)},
            "_spec_scope": "只动 src/app.py",
            "_spec_acceptance": "pytest tests/test_app.py -q",
        })
        assert task_md.index("## Spec 约束") < task_md.index("## 供给参考")

    def test_section_after_history_card(self, tmp_path, logger):
        cards = _cards_file(tmp_path, [_card("sec.md")])
        archive = tmp_path / "instance-archive"
        archive.mkdir()
        (archive / "0ea40e09.jsonl").write_text(json.dumps({
            "ts": "2026-11-15T00:00:00", "batch": "b", "arm": "a",
            "verdict": "resolved", "f2p_pass": 1, "f2p_total": 1,
        }) + "\n", encoding="utf-8")
        task_md = _build(tmp_path, logger, {
            "asset_supply": {"enabled": True, "wiki_export": str(cards)},
            "instance_history": {"enabled": True, "archive_dir": str(archive)},
            "_instance_id": "instance_ansible__ansible-0ea40e09d1b3e4f5",
        })
        assert task_md.index("实例历史卡") < task_md.index("## 供给参考")

    def test_bad_paths_fail_open(self, tmp_path, logger):
        task_md = _build(tmp_path, logger, {
            "asset_supply": {
                "enabled": True,
                "wiki_export": str(tmp_path / "missing.jsonl"),
                "typology": str(tmp_path / "missing.json"),
                "patterns": str(tmp_path / "missing.yaml"),
            },
        })
        # 仍产出正常 TASK.md（无供给段，不抛异常）
        assert "# 子任务" in task_md
        assert "供给参考" not in task_md


class TestSupplyFacetsMetadata:
    def test_parse_facets(self):
        spec = parse_spec(_MIN_SPEC.replace(
            "# Task Spec: 供给接线",
            "# Task Spec: 供给接线\nsupply_facets: 安全, owasp-agentic-2026",
        ))
        assert spec is not None
        assert spec.supply_facets == "安全, owasp-agentic-2026"

    def test_parse_facets_with_inline_comment(self):
        spec = parse_spec(_MIN_SPEC.replace(
            "# Task Spec: 供给接线",
            "# Task Spec: 供给接线\nsupply_facets: 安全  # 本任务领域",
        ))
        assert spec is not None
        assert spec.supply_facets == "安全"

    def test_placeholder_or_comment_only_stays_empty(self):
        for line in ("supply_facets:", "supply_facets:  # 可选", "supply_facets:   #x"):
            spec = parse_spec(_MIN_SPEC.replace(
                "# Task Spec: 供给接线",
                f"# Task Spec: 供给接线\n{line}",
            ))
            assert spec is not None
            assert spec.supply_facets == ""

    def test_template_documents_supply_facets(self):
        assert "supply_facets" in render_spec_template()
