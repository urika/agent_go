"""Spec-Anchored 第一刀：模式解析（REQ-001/002/003）。

对应需求 v1.4 §3.1、§5 AC-002 / AC-003。
"""

import argparse
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go import cli
from agent_go.spec import parse_spec, resolve_spec_mode
from agent_go.exit_codes import EX_ERROR


def _spec(mode_line: str) -> str:
    head = f"{mode_line}\n\n" if mode_line else ""
    return head + """# Task Spec: 模式解析

## 1. 目标（做什么）
REQ-001 验证 Spec-Anchored 模式解析在所有入口上保持一致的行为。

## 2. 动机（为什么）
避免 validate 与 run 两处判定漂移，导致同一份规格被不同解释。

## 3. 范围（动哪里，不动哪里）
in-scope: `agent_go/spec.py`
in-scope: `tests/`

### 需要改动
- `agent_go/spec.py`

## 5. 验收标准（怎么算做完）
- [ ] AC-001 模式判定与规格一致：`pytest tests/test_spec_mode.py::test_mode_resolution`

## 6. 参考资料
- docs/design/spec-anchored-requirements-20261119.md

## 7. 已知风险
- 规格头拼写错误若被静默升为锚定，会改变交付语义。
"""


def test_mode_resolution():
    """AC-003：显式 anchored 生效；CLI 覆盖规格头；--force 强制 off。"""
    assert resolve_spec_mode("anchored", "", False) == "anchored"
    assert resolve_spec_mode(None, "anchored", False) == "anchored"
    # CLI 覆盖规格头（两个方向）
    assert resolve_spec_mode("off", "anchored", False) == "off"
    assert resolve_spec_mode("anchored", "off", False) == "anchored"
    # --force 强制 off，且不能靠规格头锚定
    assert resolve_spec_mode("anchored", "anchored", True) == "off"
    assert resolve_spec_mode(None, "anchored", True) == "off"
    # 都未指定 => off
    assert resolve_spec_mode(None, "", False) == "off"
    assert resolve_spec_mode("", None, False) == "off"


def test_spec_without_mode_is_not_anchored():
    """AC-002：只传 --spec、规格头和 CLI 都未指定锚定时不锚定。"""
    spec = parse_spec(_spec(""))
    assert spec is not None
    assert spec.spec_mode == ""
    assert resolve_spec_mode(None, spec.spec_mode, False) == "off"

    # 只有 --spec（mode 未传）不构成锚定
    assert resolve_spec_mode(None, "", False) == "off"


def test_front_matter_mode_parsed():
    """规格头独立一行 spec_mode: anchored 被解析；未知取值按未指定处理。"""
    assert parse_spec(_spec("spec_mode: anchored")).spec_mode == "anchored"
    assert parse_spec(_spec("spec_mode: off")).spec_mode == "off"
    assert parse_spec(_spec("spec_mode: Anchored  # 注释")).spec_mode == "anchored"
    # 拼写错误 / 占位行 => 未指定 => off（不得静默升为锚定）
    assert parse_spec(_spec("spec_mode: anchor")).spec_mode == ""
    assert resolve_spec_mode(None, parse_spec(_spec("spec_mode: anchor")).spec_mode, False) == "off"


def test_validate_uses_same_resolver(tmp_path):
    """validate 与 run 共用同一解析函数；validate 对锚定任务执行 AC 语法检查。"""
    assert cli.resolve_spec_mode is resolve_spec_mode

    # 锚定 + 缺少绑定的 AC 行 => L1 拒绝
    bad = tmp_path / "bad.md"
    bad.write_text(_spec("spec_mode: anchored").replace(
        "- [ ] AC-001 模式判定与规格一致：`pytest tests/test_spec_mode.py::test_mode_resolution`",
        "- [ ] AC-001 模式判定与规格一致",
    ), encoding="utf-8")

    args = argparse.Namespace(
        spec_subcommand="validate", spec_path=str(bad), repo=None, spec_mode=None,
    )
    with pytest.raises(SystemExit) as exc:
        cli.cmd_spec(args)
    assert exc.value.code == EX_ERROR

    # CLI --spec-mode off 覆盖规格头 => 退回非锚定行为，同样内容通过
    args_off = argparse.Namespace(
        spec_subcommand="validate", spec_path=str(bad), repo=None, spec_mode="off",
    )
    cli.cmd_spec(args_off)
