"""B 段 architecture contract 接线测试：spec 元数据 / planner-review 注入 / meta / delivery gate。"""
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_go.config import DEFAULT_CONFIG
from agent_go.spec import parse_spec

_MIN_SPEC = """# Task Spec: 架构契约接线

design_ref: docs/design-demo.md
arch_contract: ../contracts/arch_contract.json  # 相对 spec 目录
req_anchor: S-23
unknown_future_meta: whatever

## 1. 目标（做什么）
实现一个功能。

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


def _contract():
    return {
        "schema_version": "arch_contract/v1",
        "version": "v0.13",
        "source_hash": "b" * 64,
        "architecture_constraints": [
            {"id": "PR-1", "kind": "principle", "statement": "判据先于看数"},
            {"id": "DEG-01", "kind": "design_entry_gate", "level": "HARD",
             "statement": "落仓与四层边界正确"},
        ],
        "checklist": [
            {"id": "DEG-01", "level": "HARD", "item": "落仓与四层边界正确", "anchor": "a"},
        ],
        "building_blocks": {"abb": [
            {"id": "ABB-5", "name": "traj/v1 轨迹数据面", "contract_anchor": "§4.8",
             "consumers": "trajcore", "maturity": "在役"},
        ]},
    }


class TestSpecMetadata:
    def test_parses_design_ref_arch_contract_req_anchor(self):
        spec = parse_spec(_MIN_SPEC)
        assert spec is not None
        assert spec.design_ref == "docs/design-demo.md"
        assert spec.arch_contract == "../contracts/arch_contract.json"
        assert spec.req_anchor == "S-23"

    def test_placeholders_and_inline_comment(self):
        text = _MIN_SPEC.replace(
            "design_ref: docs/design-demo.md",
            "design_ref:  # 可选",
        ).replace(
            "req_anchor: S-23",
            "req_anchor: S-23  # 追踪锚",
        )
        spec = parse_spec(text)
        assert spec is not None
        assert spec.design_ref == ""
        assert spec.req_anchor == "S-23"


class TestConfigDrift:
    def test_example_json_has_architecture_section(self):
        example = json.loads(
            (Path(__file__).resolve().parent.parent / "config.example.json")
            .read_text(encoding="utf-8"))
        assert "architecture" in example
        section = example["architecture"]
        defaults = DEFAULT_CONFIG["architecture"]
        for key, value in defaults.items():
            assert section.get(key) == value, f"architecture.{key} 漂移"


class TestPlanAndReviewInjection:
    def test_executor_task_md_contains_contract_constraints(self, tmp_path, logger):
        from agent_go.executor import _build_task_md
        contract_path = tmp_path / "arch_contract.json"
        contract_path.write_text(json.dumps(_contract(), ensure_ascii=False), encoding="utf-8")
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        worktree = tmp_path / "wt"
        worktree.mkdir()
        subtask = {
            "id": "sub-1", "title": "实现 traj", "description": "接入轨迹数据面",
            "files_hint": "*", "verification": "pytest", "risks": [],
            "depends_on": [], "skills": [], "agent_type": "developer",
            "agent_prompt": "work", "difficulty": "easy",
        }
        task_md, _, _, _ = _build_task_md(
            subtask, tmp_path, task_dir, worktree, logger,
            headless=True,
            config={"architecture": {"enabled": True,
                                     "arch_contract_path": str(contract_path)}},
        )
        assert "架构契约约束" in task_md
        assert "PR-1" in task_md and "DEG-01" in task_md and "ABB-5" in task_md

    def test_architecture_review_prompt_contains_contract_context(self, logger):
        from agent_go.governance import architecture_review
        captured = {}

        def fake_call(cfg, messages, log):
            captured["prompt"] = messages[0]["content"]
            return json.dumps({
                "decision": "approved", "summary": "ok", "boundaries": [],
                "dependency_direction": [], "constraints": ["不改 b"],
                "deviations": ["无偏离"], "risks": [],
            })

        subtasks = [{"id": "sub-1", "title": "实现", "files": ["a.py"],
                     "scope_boundary": "只改 a.py", "do_not_touch": ["b.py"],
                     "requirement_ids": ["REQ-001"], "depends_on": []}]
        with patch("agent_go.api.call_api", side_effect=fake_call):
            res = architecture_review(
                "task", subtasks,
                {"architecture_review": {"enabled": True}, "plan_api": {}},
                logger, architecture_context="## 架构契约约束\n- PR-1 判据先于看数")
        assert "PR-1 判据先于看数" in captured["prompt"]
        assert res["decision"] == "approved"
        assert res["deviations"] == ["无偏离"]

    def test_architecture_review_accepts_verification_nested_config(self, logger):
        from agent_go.governance import architecture_review
        with patch("agent_go.api.call_api", return_value=json.dumps({
                "decision": "changes_requested", "summary": "偏离",
                "boundaries": [], "dependency_direction": [],
                "constraints": [], "deviations": ["DEG-01"], "risks": []})):
            res = architecture_review(
                "task", [{"id": "sub-1", "title": "实现"}],
                {"verification": {"architecture_review": {"enabled": True}},
                 "plan_api": {}}, logger)
        assert res is not None
        assert res["decision"] == "changes_requested"
        assert res["deviations"] == ["DEG-01"]

    def test_readonly_review_prompt_contains_contract_context(self, tmp_path, logger):
        from agent_go.review_agent import run_readonly_review

        contract_path = tmp_path / "arch_contract.json"
        contract_path.write_text(json.dumps(_contract(), ensure_ascii=False), encoding="utf-8")
        captured = {}

        def fake_call(cfg, messages, log):
            captured["prompt"] = messages[0]["content"]
            return json.dumps({"root_cause": "实现缺陷", "blind_spot": "无", "suggestions": "修"})

        cfg = {
            "verification": {"readonly_review": {"enabled": True}},
            "architecture": {"enabled": True, "arch_contract_path": str(contract_path)},
            "plan_api": {},
        }
        with patch("agent_go.api.call_api", side_effect=fake_call), \
             patch("agent_go.config.meter_event"):
            result = run_readonly_review(
                {"id": "sub-1", "title": "实现", "description": "desc"},
                tmp_path, "pytest -q", ["pytest -q"], ["failed"],
                "diff --git a/a.py b/a.py", cfg, logger)
        assert result is not None
        assert "架构契约约束" in captured["prompt"]
        assert "PR-1" in captured["prompt"]
        assert "DEG-01" in captured["prompt"]

    def test_traceability_arch_compliance_carries_contract_evidence(self):
        from agent_go.governance import build_traceability_matrix
        meta = {
            "subtasks": [], "results": [],
            "architecture_contract": {
                "arch_contract_hash": "c" * 64, "arch_contract_version": "v0.13",
                "constraint_ids": ["PR-1", "DEG-01"],
            },
            "architecture_review": {
                "decision": "approved", "summary": "ok", "constraints": ["x"], "risks": [],
                "arch_contract_hash": "c" * 64, "constraint_sources": ["PR-1", "DEG-01"],
                "deviations": ["dev-1"],
            },
        }
        report = build_traceability_matrix(meta)
        arch = report["architecture_compliance"]
        assert arch["arch_contract_hash"] == "c" * 64
        assert arch["constraint_sources"] == ["PR-1", "DEG-01"]
        assert arch["deviations"] == ["dev-1"]


class TestCmdRunPlannerAndMeta:
    def test_spec_contract_injected_into_plan_and_meta_pinned(self, tmp_path):
        from agent_go.cli import _build_parser, cmd_run
        repo = tmp_path / "repo"
        repo.mkdir()
        contract_path = tmp_path / "arch_contract.json"
        contract_path.write_text(json.dumps(_contract(), ensure_ascii=False), encoding="utf-8")
        spec_path = tmp_path / "task-spec.md"
        spec_path.write_text(_MIN_SPEC.replace(
            "arch_contract: ../contracts/arch_contract.json  # 相对 spec 目录",
            "arch_contract: arch_contract.json  # 相对 spec 目录",
        ), encoding="utf-8")
        home = tmp_path / "agent_go_home"
        plan = {"overview": "o", "steps": [{"id": "s1", "title": "t", "description": "d"}]}
        captured = {}

        def fake_generate(*args, **kwargs):
            captured["spec_context"] = kwargs.get("spec_context", "")
            return plan

        args = _build_parser().parse_args([
            "run", str(repo), "test task", "--spec", str(spec_path), "--force"])
        with patch("agent_go.cli.AGENT_GO_DIR", home), \
             patch("agent_go.cli.load_config", return_value={
                 "behavior": {}, "architecture": {"enabled": True}}), \
             patch("agent_go.cli.setup_logger", return_value=MagicMock()), \
             patch("agent_go.cli._detect_tool_versions", return_value={}), \
             patch("agent_go.cli.load_agent_type", return_value=None), \
             patch("agent_go.cli.generate_plan", side_effect=fake_generate), \
             patch("agent_go.cli.confirm_plan", return_value=(plan, [])), \
             patch("agent_go.cli.plan_to_subtasks", return_value=[{"id": "s1", "title": "t"}]), \
             patch("agent_go.cli.plan_to_md", return_value="# plan"), \
             patch("agent_go.cli.confirm_subtasks", side_effect=lambda subs, cfg, log: subs), \
             patch("agent_go.cli._run_pipeline"):
            cmd_run(args)

        assert "架构契约约束" in captured["spec_context"]
        assert "PR-1" in captured["spec_context"] and "DEG-01" in captured["spec_context"]
        metas = list(home.rglob("meta.json"))
        assert metas, "task meta.json 未写入"
        meta = json.loads(metas[0].read_text(encoding="utf-8"))
        assert meta["design_ref"] == "docs/design-demo.md"
        assert meta["req_anchor"] == "S-23"
        assert meta["arch_contract_hash"] == "b" * 64
        assert meta["arch_contract_version"] == "v0.13"
        assert meta["arch_contract_status"] == "ok"
        assert meta["architecture_contract"]["constraint_ids"] == ["PR-1", "DEG-01"]
        assert meta["architecture_contract"]["checklist_ids"] == ["DEG-01"]
        assert meta["architecture_contract"]["abb_ids"] == ["ABB-5"]

    def test_cmd_run_attaches_review_evidence_to_meta(self, tmp_path):
        from agent_go.cli import _build_parser, cmd_run
        repo = tmp_path / "repo"
        repo.mkdir()
        contract_path = tmp_path / "arch_contract.json"
        contract_path.write_text(json.dumps(_contract(), ensure_ascii=False), encoding="utf-8")
        home = tmp_path / "agent_go_home"
        plan = {"overview": "o", "steps": [{"id": "s1", "title": "t", "description": "d"}]}
        review = {"decision": "changes_requested", "summary": "偏离",
                  "boundaries": [], "dependency_direction": [],
                  "constraints": ["PR-1"], "deviations": ["DEG-01"], "risks": []}
        args = _build_parser().parse_args(["run", str(repo), "test task"])
        with patch("agent_go.cli.AGENT_GO_DIR", home), \
             patch("agent_go.cli.load_config", return_value={
                 "behavior": {},
                 "architecture": {"enabled": True,
                                  "arch_contract_path": str(contract_path)}}), \
             patch("agent_go.cli.setup_logger", return_value=MagicMock()), \
             patch("agent_go.cli._detect_tool_versions", return_value={}), \
             patch("agent_go.cli.load_agent_type", return_value=None), \
             patch("agent_go.cli.generate_plan", return_value=plan), \
             patch("agent_go.cli.confirm_plan", return_value=(plan, [])), \
             patch("agent_go.cli.plan_to_subtasks", return_value=[{"id": "s1", "title": "t"}]), \
             patch("agent_go.cli.plan_to_md", return_value="# plan"), \
             patch("agent_go.cli.confirm_subtasks", side_effect=lambda subs, cfg, log: subs), \
             patch("agent_go.governance.architecture_review", return_value=dict(review)), \
             patch("agent_go.cli._run_pipeline"):
            cmd_run(args)

        metas = list(home.rglob("meta.json"))
        assert metas, "task meta.json 未写入"
        meta = json.loads(metas[0].read_text(encoding="utf-8"))
        arch_review = meta["architecture_review"]
        assert arch_review["decision"] == "changes_requested"
        assert arch_review["arch_contract_hash"] == "b" * 64
        assert arch_review["constraint_sources"] == ["PR-1", "DEG-01"]
        assert arch_review["deviations"] == ["DEG-01"]


class TestDeliveryGate:
    def _meta(self, contract, review=None):
        meta = {
            "status": "EXECUTING", "results": [],
            "architecture_contract": contract,
        }
        if review is not None:
            meta["architecture_review"] = review
        return meta

    def test_advisory_does_not_add_reason(self):
        from agent_go.delivery import evaluate_accepted_delivery
        meta = self._meta({"enabled": True, "mode": "advisory", "status": "invalid"})
        reasons = evaluate_accepted_delivery(meta)["accepted_delivery_reasons"]
        assert not any(r.startswith("architecture_") for r in reasons)

    def test_blocking_unavailable_contract_adds_reason(self):
        from agent_go.delivery import evaluate_accepted_delivery
        meta = self._meta({"enabled": True, "mode": "blocking", "status": "missing"})
        reasons = evaluate_accepted_delivery(meta)["accepted_delivery_reasons"]
        assert "architecture_contract_unavailable" in reasons

    def test_blocking_require_review(self):
        from agent_go.delivery import evaluate_accepted_delivery
        contract = {"enabled": True, "mode": "blocking", "status": "ok",
                    "require_review": True}
        reasons = evaluate_accepted_delivery(self._meta(contract))["accepted_delivery_reasons"]
        assert "architecture_review_not_approved" in reasons
        reasons = evaluate_accepted_delivery(
            self._meta(contract, {"decision": "approved"}))["accepted_delivery_reasons"]
        assert "architecture_review_not_approved" not in reasons
