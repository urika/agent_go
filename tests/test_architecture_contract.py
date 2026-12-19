"""B 段 architecture contract 消费层测试（arch_contract/v1，默认关 fail-open）。"""
import json
from pathlib import Path
from types import SimpleNamespace

from agent_go import architecture_contract as ac


def _contract(**overrides):
    data = {
        "schema_version": "arch_contract/v1",
        "version": "v0.13",
        "source_hash": "a" * 64,
        "principles": [{"id": "PR-1", "name": "评估先行"}],
        "architecture_constraints": [
            {"id": "PR-1", "kind": "principle", "statement": "判据先于看数"},
            {"id": "DEG-01", "kind": "design_entry_gate", "level": "HARD",
             "statement": "落仓与四层边界正确"},
        ],
        "checklist": [
            {"id": "DEG-01", "level": "HARD", "item": "落仓与四层边界正确",
             "anchor": "swe:docs/capability-layer-model.md"},
            {"id": "DEG-02", "level": "HARD", "item": "构建块复用先行", "anchor": "abb"},
        ],
        "building_blocks": {
            "abb": [
                {"id": "ABB-5", "name": "traj/v1 轨迹数据面", "contract_anchor": "契约 §4.8",
                 "consumers": "trajcore", "maturity": "在役"},
                {"id": "ABB-9", "name": "收官取证管线", "contract_anchor": "S-22",
                 "consumers": "batch_finale", "maturity": "在役"},
            ],
            "sbb": [],
        },
    }
    data.update(overrides)
    return data


def _write(tmp_path, data, name="contract.json"):
    p = tmp_path / name
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


class TestCfg:
    def test_defaults_disabled(self):
        c = ac.cfg(None)
        assert c["enabled"] is False
        assert c["mode"] == "advisory"
        assert c["require_review"] is False

    def test_invalid_mode_falls_back_to_advisory(self):
        c = ac.cfg({"architecture": {"enabled": True, "mode": "enforce"}})
        assert c["mode"] == "advisory"


class TestResolveContract:
    def test_disabled_returns_disabled_info(self, tmp_path):
        p = _write(tmp_path, _contract())
        data, info = ac.resolve_contract({"architecture": {"enabled": False,
                                                            "arch_contract_path": str(p)}})
        assert data is None
        assert info["status"] == "disabled"
        assert info["enabled"] is False

    def test_valid_contract_from_config_path(self, tmp_path):
        p = _write(tmp_path, _contract())
        data, info = ac.resolve_contract({
            "architecture": {"enabled": True, "arch_contract_path": str(p)},
        })
        assert data is not None
        assert info["status"] == "ok"
        assert info["arch_contract_hash"] == "a" * 64
        assert info["arch_contract_version"] == "v0.13"
        assert info["constraint_ids"] == ["PR-1", "DEG-01"]
        assert info["checklist_ids"] == ["DEG-01", "DEG-02"]
        assert info["abb_ids"] == ["ABB-5", "ABB-9"]

    def test_missing_contract_fail_open(self, tmp_path):
        data, info = ac.resolve_contract({
            "architecture": {"enabled": True,
                             "arch_contract_path": str(tmp_path / "missing.json")},
        })
        assert data is None
        assert info["status"] == "missing"
        assert ac.build_context({"architecture": {"enabled": True,
                                                  "arch_contract_path": str(tmp_path / "missing.json")}}) == ""

    def test_invalid_schema_fail_open(self, tmp_path):
        p = _write(tmp_path, _contract(schema_version="other/v1"))
        data, info = ac.resolve_contract({
            "architecture": {"enabled": True, "arch_contract_path": str(p)},
        })
        assert data is None
        assert info["status"] == "invalid"

    def test_spec_metadata_relative_path(self, tmp_path):
        spec_path = tmp_path / "docs" / "task.md"
        spec_path.parent.mkdir()
        spec_path.write_text("# Task\n", encoding="utf-8")
        p = _write(spec_path.parent, _contract(), "arch.json")
        spec_obj = SimpleNamespace(arch_contract="arch.json", source_path=spec_path)
        data, info = ac.resolve_contract(
            {"architecture": {"enabled": True}},
            spec_obj=spec_obj, spec_path=str(spec_path))
        assert data is not None
        assert info["status"] == "ok"
        assert Path(info["arch_contract_path"]).resolve() == p.resolve()

    def test_meta_fallback(self, tmp_path):
        p = _write(tmp_path, _contract(), "arch.json")
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        (task_dir / "meta.json").write_text(json.dumps({
            "architecture_contract": {"arch_contract_path": str(p)},
        }), encoding="utf-8")
        data, info = ac.resolve_contract(
            {"architecture": {"enabled": True}}, task_dir=task_dir)
        assert data is not None and info["status"] == "ok"

    def test_path_only_id_does_not_crash(self):
        spec_obj = SimpleNamespace(arch_contract="ARCH-CONTRACT-ID", source_path=None)
        data, info = ac.resolve_contract(
            {"architecture": {"enabled": True}}, spec_obj=spec_obj)
        assert data is None
        assert info["status"] == "id_only"


class TestContext:
    def test_plan_context_contains_constraints_checklist_abb(self, tmp_path):
        p = _write(tmp_path, _contract())
        ctx = ac.build_context({
            "architecture": {"enabled": True, "arch_contract_path": str(p)},
        }, section="plan", task_text="traj/v1 轨迹")
        assert "## 架构契约约束" in ctx
        assert "PR-1" in ctx and "DEG-01" in ctx and "ABB-5" in ctx
        assert "只读参考" in ctx
        assert "架构决策权归人" in ctx

    def test_review_context_heading(self, tmp_path):
        p = _write(tmp_path, _contract())
        ctx = ac.build_context({
            "architecture": {"enabled": True, "arch_contract_path": str(p)},
        }, section="review")
        assert "审查参考" in ctx

    def test_context_cap(self, tmp_path):
        p = _write(tmp_path, _contract())
        ctx = ac.build_context({
            "architecture": {"enabled": True, "arch_contract_path": str(p),
                             "max_constraints": 1, "max_checklist": 1,
                             "max_abb": 1, "max_context_chars": 600},
        })
        assert len(ctx) <= 620
        assert "PR-1" in ctx
        assert "DEG-02" not in ctx  # max_checklist=1

    def test_build_meta_and_attach_review(self, tmp_path):
        p = _write(tmp_path, _contract())
        meta = ac.build_meta({
            "architecture": {"enabled": True, "arch_contract_path": str(p),
                             "mode": "blocking", "require_review": True},
        })
        assert meta["status"] == "ok"
        assert meta["arch_contract_hash"] == "a" * 64
        assert meta["mode"] == "blocking"
        review = ac.attach_review_metadata({"decision": "approved"}, meta)
        assert review["arch_contract_hash"] == "a" * 64
        assert review["constraint_sources"] == ["PR-1", "DEG-01"]
        assert review["deviations"] == []


class TestArchitectureGate:
    def _meta(self, **ac_overrides):
        info = ac.build_meta({"architecture": {"enabled": True}})
        info.update(ac_overrides)
        return {"architecture_contract": info}

    def test_advisory_never_blocks(self):
        meta = self._meta(mode="advisory", status="invalid")
        assert ac.architecture_gate(meta) == (True, [])

    def test_blocking_requires_ok_contract(self):
        meta = self._meta(mode="blocking", status="missing")
        ok, reasons = ac.architecture_gate(meta)
        assert not ok and "architecture_contract_unavailable" in reasons

    def test_blocking_require_review(self):
        meta = self._meta(mode="blocking", status="ok", require_review=True)
        meta["architecture_review"] = {"decision": "changes_requested"}
        ok, reasons = ac.architecture_gate(meta)
        assert not ok
        assert "architecture_review_not_approved" in reasons
        assert "architecture_review_rejected" in reasons

    def test_blocking_review_approved_passes(self):
        meta = self._meta(mode="blocking", status="ok", require_review=True)
        meta["architecture_review"] = {"decision": "approved"}
        assert ac.architecture_gate(meta) == (True, [])

    def test_disabled_gate_passes(self):
        assert ac.architecture_gate({}) == (True, [])
