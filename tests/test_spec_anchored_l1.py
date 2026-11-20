"""Spec-Anchored 第一刀：AC 行语法与 §3 范围声明的 L1 检查（REQ-004/017/022）。

对应需求 v1.4 §3.2、§3.9、§5 AC-005 / AC-006 / AC-020。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_go.spec import (
    parse_ac_declarations,
    parse_spec,
    parse_scope_declaration,
    validate_spec_l1,
)


def _anchored_spec(acceptance: str, scope: str = "in-scope: `agent_go/spec.py`\nin-scope: `tests/`") -> str:
    return f"""spec_mode: anchored

# Task Spec: 语法

## 1. 目标（做什么）
REQ-001 验证锚定任务的 AC 行语法与范围声明在 L1 上被确定性检查。

## 2. 动机（为什么）
避免开跑后才发现验收不可执行，或范围声明无法约束交付改动。

## 3. 范围（动哪里，不动哪里）
{scope}

## 5. 验收标准（怎么算做完）
{acceptance}

## 6. 参考资料
- docs/design/spec-anchored-requirements-20261119.md
"""


def test_binding_does_not_cross_ac():
    """AC-005：两个 AC 只有一条有命令时，另一条不算已绑定。"""
    text = (
        "- [ ] AC-001 命令验收：`pytest tests/test_a.py::test_a`\n"
        "- [ ] AC-002 人工验收：human-check\n"
    )
    declarations, errors = parse_ac_declarations(text)
    assert errors == []
    by_id = {d["ac_id"]: d for d in declarations}
    assert by_id["AC-001"]["method"] == "command"
    assert by_id["AC-001"]["command"] == "pytest tests/test_a.py::test_a"
    assert by_id["AC-002"]["method"] == "human-check"
    assert by_id["AC-002"]["command"] is None


def test_ac_grammar():
    """AC-006：重复 ID、说明含 human-check 但行尾无绑定，均为 error。"""
    text = (
        "- [ ] AC-001 第一条：`pytest tests/test_a.py::test_a`\n"
        "- [ ] AC-001 重复 ID：`pytest tests/test_b.py::test_b`\n"
        "- [ ] AC-002 这里提到 human-check 但没绑定\n"
    )
    _, errors = parse_ac_declarations(text)
    messages = " ".join(e.message for e in errors)
    assert "重复" in messages
    assert "human-check" in messages
    assert all(e.severity != "warning" for e in errors)

    # 验收行缺少 AC ID 也是 error
    _, missing = parse_ac_declarations("- [ ] 没有 ID 的验收行：`pytest tests/test_a.py::test_a`\n")
    assert any("缺少 AC" in e.message for e in missing)


def test_scope_declaration_l1():
    """AC-020：缺少 in-scope / 非法路径时 L1 拒绝；非锚定保持旧行为。"""
    no_scope = _anchored_spec(
        "- [ ] AC-001 命令验收：`pytest tests/test_a.py::test_a`",
        scope="### 需要改动\n- `agent_go/spec.py`",
    )
    spec = parse_spec(no_scope)
    errors = [v for v in validate_spec_l1(spec, None, anchored=True) if v.check == "scope_decl"]
    assert errors and "in-scope" in errors[0].message

    bad_scope = _anchored_spec(
        "- [ ] AC-001 命令验收：`pytest tests/test_a.py::test_a`",
        scope="in-scope: `/abs/path.py`\nin-scope: `../up.py`\nin-scope: `src/*.py`",
    )
    spec = parse_spec(bad_scope)
    errors = [v for v in validate_spec_l1(spec, None, anchored=True) if v.check == "scope_decl"]
    assert len(errors) >= 3

    # 非锚定：同样的非法范围声明不产生新检查（REQ-002 语义不变）
    spec_off = parse_spec(bad_scope)
    legacy = [v for v in validate_spec_l1(spec_off, None, anchored=False) if v.check == "scope_decl"]
    assert legacy == []

    # 正向：合法锚定规格不产生 scope_decl / ac_grammar 违规
    good = _anchored_spec("- [ ] AC-001 命令验收：`pytest tests/test_a.py::test_a`")
    ok = validate_spec_l1(parse_spec(good), None, anchored=True)
    assert [v for v in ok if v.check in ("scope_decl", "ac_grammar")] == []


def test_scope_declaration_parsing():
    """目录以 / 结尾；do-not-touch 可选；重复去重；同一路径按 do-not-touch 优先。"""
    decl = parse_scope_declaration(
        "in-scope: `agent_go/spec.py`\n"
        "in-scope: `tests/`\n"
        "in-scope: `tests/`\n"
        "do-not-touch: `docs/adr/`\n"
    )
    assert decl["errors"] == []
    assert decl["in_scope"] == ["agent_go/spec.py", "tests/"]
    assert decl["do_not_touch"] == ["docs/adr/"]

    # 同一路径出现在两处：不报错，由 do-not-touch 优先语义处理（REQ-022）
    decl = parse_scope_declaration("in-scope: `tests/`\ndo-not-touch: `tests/`\n")
    assert decl["errors"] == []
    assert decl["in_scope"] == ["tests/"]
    assert decl["do_not_touch"] == ["tests/"]

    # 行内注释与模块其他元数据行一致（`  # 新建`）
    decl = parse_scope_declaration("in-scope: `tests/test_new.py`  # 新建\n")
    assert decl["errors"] == []
    assert decl["in_scope"] == ["tests/test_new.py"]


def test_suite_level_command_is_warning_not_error():
    """suite 级命令只给 warning，不代替逐 AC 绑定。"""
    _, errors = parse_ac_declarations("- [ ] AC-001 全量：`pytest tests/`\n")
    assert errors and all(e.severity == "warning" for e in errors)
