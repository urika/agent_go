"""`spec_gate.usable_spec_path`：卡片 Spec 的 L1 预检（ADR-026 §3.6 / RI-REQ-016）。

这是「同一份 Spec 走 dispatch / batch 结论一致」的单点实现，因此这里的断言既是
函数行为测试，也是两条执行路径一致性的基础。
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go.spec_gate import usable_spec_path  # noqa: E402

LOGGER = logging.getLogger("test.spec_gate")

VALID = (
    "# Task Spec: 导出模块\n\n"
    "## 1. 目标（做什么）\n实现订单导出的完整功能，覆盖分页与筛选参数。\n\n"
    "## 2. 动机（为什么）\n运营需要按条件导出订单数据用于对账。\n\n"
    "## 3. 范围（动哪里，不动哪里）\n只改 agent_go/export.py 与对应测试文件，不动数据库表结构。\n\n"
    "## 5. 验收标准（怎么算完应）\n"
    "- [ ] AC-001 导出可用：`pytest tests/test_export.py::test_export`\n"
)


def _write(tmp_path: Path, text: str, name: str = "spec.md") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_valid_spec_returns_path(tmp_path):
    spec = _write(tmp_path, VALID)
    assert usable_spec_path(spec, tmp_path, label="c-1") == str(spec)


def test_empty_spec_path_returns_empty(tmp_path):
    assert usable_spec_path("", tmp_path) == ""
    assert usable_spec_path(None, tmp_path) == ""


def test_missing_file_returns_empty(tmp_path):
    assert usable_spec_path(tmp_path / "nope.md", tmp_path, label="c-1") == ""


def test_short_sections_fail_l1(tmp_path):
    """章节过短是拆解产物的典型失败形态：必须返回空（按描述派发）。"""
    spec = _write(tmp_path, "# Task Spec: 空壳\n\n## 1. 目标（做什么）\n导出。\n")
    assert usable_spec_path(spec, None, label="c-1") == ""


def test_missing_required_section_fails(tmp_path):
    spec = _write(tmp_path, "# Task Spec: 无验收\n\n## 1. 目标（做什么）\n" + "长" * 30 + "\n")
    assert usable_spec_path(spec, None, label="c-1") == ""


def test_warning_only_still_usable(tmp_path):
    """只有 warning（如缺 AC ID）不阻断——与 `run --spec` 的 error 判定一致。"""
    text = VALID.replace(
        "- [ ] AC-001 导出可用：`pytest tests/test_export.py::test_export`",
        "- [ ] 导出可用：`pytest tests/test_export.py::test_export`",
    )
    spec = _write(tmp_path, text)
    assert usable_spec_path(spec, tmp_path, label="c-1") == str(spec)


def test_unparseable_spec_returns_empty(tmp_path):
    """`parse_spec` 返回 None 时不得放行。"""
    spec = _write(tmp_path, "", name="empty.md")
    assert usable_spec_path(spec, None, label="c-1") == ""


def test_precheck_exception_does_not_raise(tmp_path, monkeypatch):
    """预检过程抛异常 → 返回空（不得阻断派发，也不得向上抛）。"""
    import agent_go.spec as spec_mod

    def boom(*args, **kwargs):
        raise RuntimeError("parse exploded")

    monkeypatch.setattr(spec_mod, "parse_spec", boom)
    spec = _write(tmp_path, VALID)
    assert usable_spec_path(spec, tmp_path, label="c-1") == ""


def test_returns_str_not_path(tmp_path):
    """返回类型必须是 str（调用方拼接 argv）。"""
    spec = _write(tmp_path, VALID)
    result = usable_spec_path(spec, tmp_path, label="c-1")
    assert isinstance(result, str)
    assert result == str(spec)
