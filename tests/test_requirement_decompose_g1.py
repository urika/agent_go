"""G1（ADR-026 §3.1 / CAP-RI-1~4）：需求拆解的 Spec 质量保障。

覆盖 AC-RI-001~008：事实注入、注入不含答案性材料、每份 Spec 过 L1、
有界修复一次、修复禁用删减、四级 spec_status、仅 pass/warn 建卡、CLI 非 0 退出。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import agent_go.kanban as kb  # noqa: E402
import agent_go.requirement_decompose as rd  # noqa: E402

VALID_SPEC = """# Task Spec: 订单导出

task_type: feature

## 1. 目标（做什么）
实现订单导出的完整功能，覆盖分页、筛选与 CSV 落盘。

## 2. 动机（为什么）
运营需要按条件导出订单数据用于对账与月度结算。

## 3. 范围（动哪里，不动哪里）
只改 agent_go/export.py 与 tests/test_export.py，不动数据库表结构。

## 4. 约束
不新增第三方依赖。

## 5. 验收标准（怎么算做完）
- [ ] AC-001 导出可用：`pytest tests/test_export.py::test_export`
"""

THIN_SPEC = """# Task Spec: 空壳

## 1. 目标（做什么）
导出。
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    ag_dir = tmp_path / "agent_go"
    ag_dir.mkdir()
    repo = tmp_path / "repo"
    (repo / "agent_go").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "agent_go" / "export.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "tests" / "test_export.py").write_text("def test_export(): pass\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)

    monkeypatch.setattr(rd, "AGENT_GO_DIR", ag_dir, raising=False)
    monkeypatch.setattr(kb, "AGENT_GO_DIR", ag_dir)
    import agent_go.config as cfg
    monkeypatch.setattr(cfg, "AGENT_GO_DIR", ag_dir)
    return {"ag": ag_dir, "repo": repo, "tmp": tmp_path}


def _stub_api(monkeypatch, *, spec_texts: list[str], units: list[dict] | None = None):
    """按调用顺序：先 units JSON，再依次给 spec_texts（超出则重复最后一个）。"""
    units = units or [{"title": "订单导出", "goal": "导出订单 CSV", "task_type": "feature"}]
    calls: list[str] = []
    state = {"spec_index": 0}

    def fake_call(config, messages, log, **kwargs):
        user = messages[-1]["content"]
        calls.append(user)
        if "拆解为 3-8 个功能单元" in user:
            return json.dumps(units, ensure_ascii=False)
        index = min(state["spec_index"], len(spec_texts) - 1)
        state["spec_index"] += 1
        return spec_texts[index]

    monkeypatch.setattr(rd.api, "call_api", fake_call)
    return calls


def _run(env, **kwargs):
    return rd.decompose_requirement("做一个订单导出功能", repo=str(env["repo"]),
                                    config={"plan_api": {}}, **kwargs)


# ── AC-RI-001 注入四要素 ───────────────────────────────────

def test_prompt_injects_repo_facts(env, monkeypatch):
    """注入块含：相关文件清单、测试布局、L1 门槛原文、canonical 章节标题。"""
    calls = _stub_api(monkeypatch, spec_texts=[VALID_SPEC])
    _run(env)
    spec_prompt = next(c for c in calls if "仓库事实" in c)
    assert "agent_go/export.py" in spec_prompt
    assert "test_export.py" in spec_prompt
    assert "≥ 20 字符" in spec_prompt and "≥ 30 字符" in spec_prompt
    assert "## 1. 目标（做什么）*" in spec_prompt
    assert "## 5. 验收标准（怎么算做完）*" in spec_prompt


def test_prompt_injection_does_not_include_file_contents(env, monkeypatch):
    """注入只给清单，不给文件内容（防止变成供给）。"""
    (env["repo"] / "agent_go" / "export.py").write_text(
        "SECRET_IMPL = 'def export(): return 42'\n", encoding="utf-8")
    calls = _stub_api(monkeypatch, spec_texts=[VALID_SPEC])
    _run(env)
    spec_prompt = next(c for c in calls if "仓库事实" in c)
    assert "SECRET_IMPL" not in spec_prompt
    assert "def export(): return 42" not in spec_prompt


# ── AC-RI-002 注入不含答案性材料 ───────────────────────────

def test_prompt_has_no_answer_material(env, monkeypatch):
    calls = _stub_api(monkeypatch, spec_texts=[VALID_SPEC])
    _run(env)
    spec_prompt = next(c for c in calls if "仓库事实" in c)
    assert "不得引用任何其他任务的 Spec" in spec_prompt
    assert "现成解法" in spec_prompt
    assert "参考实现" not in spec_prompt


# ── AC-RI-003 每份 Spec 都过 L1 ────────────────────────────

def test_every_spec_is_validated(env, monkeypatch):
    _stub_api(
        monkeypatch,
        spec_texts=[VALID_SPEC],
        units=[
            {"title": "订单导出", "goal": "导出 CSV", "task_type": "feature"},
            {"title": "报表汇总", "goal": "汇总报表", "task_type": "feature"},
        ],
    )
    result = _run(env)
    assert len(result["specs"]) == 2
    assert all("spec_status" in spec for spec in result["specs"])
    assert all(spec["spec_status"] in ("pass", "warn", "fail", "generated_failed")
               for spec in result["specs"])


def test_thin_spec_is_fail(env, monkeypatch):
    """章节过短的 Spec 判 fail（不是静默通过）。"""
    _stub_api(monkeypatch, spec_texts=[THIN_SPEC])
    result = _run(env)
    spec = result["specs"][0]
    assert spec["spec_status"] == "fail"
    assert any(v["severity"] == "error" for v in spec["l1_violations"])


# ── AC-RI-004 有界修复一次 ─────────────────────────────────

def test_bounded_repair_once(env, monkeypatch):
    """先给坏 Spec（触发修复），修复后给合规 Spec → 只重生成一次。"""
    calls = _stub_api(monkeypatch, spec_texts=[THIN_SPEC, VALID_SPEC])
    result = _run(env)
    spec = result["specs"][0]
    assert spec["spec_repair_count"] == 1
    assert spec["spec_status"] == "pass"
    assert len(calls) == 3      # units + 初次生成 + 一次修复


def test_repair_is_bounded_to_one_even_if_still_bad(env, monkeypatch):
    """修复后仍不过 → 不再继续修（最多 1 次），最终 fail。"""
    calls = _stub_api(monkeypatch, spec_texts=[THIN_SPEC])
    result = _run(env)
    spec = result["specs"][0]
    assert spec["spec_repair_count"] == 1
    assert spec["spec_status"] == "fail"
    assert len(calls) == 3


def test_no_repair_when_generation_failed(env, monkeypatch):
    units = [{"title": "X", "goal": "y"}]

    def fake_call(config, messages, log, **kwargs):
        user = messages[-1]["content"]
        if "拆解为 3-8 个功能单元" in user:
            return json.dumps(units, ensure_ascii=False)
        raise RuntimeError("LLM down")

    monkeypatch.setattr(rd.api, "call_api", fake_call)
    result = _run(env)
    spec = result["specs"][0]
    assert spec["spec_status"] == "generated_failed"
    assert spec["spec_repair_count"] == 0
    assert result["needs_human"]


# ── AC-RI-005 修复 prompt 禁用删减 + 历史留痕 ──────────────

def test_repair_forbids_removal_and_logs(env, monkeypatch):
    calls = _stub_api(
        monkeypatch,
        spec_texts=[
            THIN_SPEC + "- [ ] AC-001 保留我：`pytest tests/test_export.py::test_x`\n",
            VALID_SPEC,
        ],
    )
    result = _run(env)
    repair_prompt = calls[-1]
    assert "不得删除或缩短" in repair_prompt
    assert "不得收窄" in repair_prompt
    assert "AC-001" in repair_prompt

    history = result["specs"][0]["spec_repair_history"]
    assert len(history) == 1
    assert history[0]["attempt"] == 1
    assert history[0]["violations"]
    assert isinstance(history[0]["changed_sections"], list)


# ── AC-RI-006 四级 spec_status ─────────────────────────────

def test_spec_status_classification(env, monkeypatch):
    assert rd._spec_status([], [], True) == "pass"
    assert rd._spec_status([], [object()], True) == "warn"
    assert rd._spec_status([object()], [], True) == "fail"
    assert rd._spec_status([], [], False) == "generated_failed"

    warn_spec = VALID_SPEC.replace(
        "- [ ] AC-001 导出可用：`pytest tests/test_export.py::test_export`",
        "- [ ] 导出可用：`pytest tests/test_export.py::test_export`",
    )
    _stub_api(monkeypatch, spec_texts=[warn_spec])
    result = rd.decompose_requirement("需求", repo=str(env["repo"]),
                                      config={"plan_api": {}})
    assert result["specs"][0]["spec_status"] == "warn"


# ── AC-RI-007 只有 pass/warn 建卡 ──────────────────────────

def test_only_passing_units_create_cards(env, monkeypatch):
    _stub_api(
        monkeypatch,
        spec_texts=[VALID_SPEC, THIN_SPEC],
        units=[
            {"title": "好单元", "goal": "导出 CSV", "task_type": "feature"},
            {"title": "坏单元", "goal": "x", "task_type": "feature"},
        ],
    )
    result = _run(env, auto_create=True)
    assert [s["spec_status"] for s in result["specs"]] == ["pass", "fail"]
    assert len(result["cards"]) == 1
    assert result["cards"][0]["unit"] == "好单元"
    assert result["cards"][0]["spec_status"] == "pass"
    assert len(result["needs_human"]) == 1
    assert result["needs_human"][0]["unit"] == "坏单元"


# ── AC-RI-008 CLI 非 0 退出 ────────────────────────────────

def test_decompose_exit_code_on_failures(env, monkeypatch):
    from agent_go.cli import _build_parser, cmd_kanban_decompose

    _stub_api(monkeypatch, spec_texts=[THIN_SPEC])
    args = _build_parser().parse_args(["kanban", "decompose", "-r", "做一个导出", "--json"])
    with pytest.raises(SystemExit) as exc:
        cmd_kanban_decompose(args)
    assert exc.value.code == 1


def test_decompose_exit_zero_when_all_pass(env, monkeypatch, capsys):
    from agent_go.cli import _build_parser, cmd_kanban_decompose

    _stub_api(monkeypatch, spec_texts=[VALID_SPEC])
    args = _build_parser().parse_args(["kanban", "decompose", "-r", "做一个导出", "--json"])
    cmd_kanban_decompose(args)   # 不抛 SystemExit
    payload = json.loads(capsys.readouterr().out)
    assert payload["needs_human"] == []
