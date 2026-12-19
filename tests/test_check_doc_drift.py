"""tests/test_check_doc_drift.py — 文档漂移检查器测试（ISSUE-61）。

用 tmp_path 构造最小文档样例驱动检查器函数，不依赖仓库真实漂移状态：
  - 干净样例 → check_all 全 PASS、main() 退出码 0；
  - 故意漂移样例 → 对应 check FAIL、main() 退出码 1。

通过 importlib 直接加载 tools/check_doc_drift.py（tools 为命名空间包，
不依赖 sys.path/cwd）。
"""
import importlib.util
from pathlib import Path

import pytest

_TOOLS_PATH = Path(__file__).resolve().parent.parent / "tools" / "check_doc_drift.py"
_spec = importlib.util.spec_from_file_location("check_doc_drift", _TOOLS_PATH)
cdd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cdd)


# ── 样例树构造 ──────────────────────────────────────────────────

def _write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def make_tree(base, *, mcp_tools=7, cli_subcmds=5, plugin_subcmds=10,
              test_funcs=50, test_files=2,
              readme_tools=None, readme_tests=None, readme_files=None,
              stale_readme=False, stale_prd=False, stale_funcarch=False,
              freq34_proposed=False, draft_conflict=False, intake_done=False,
              schema_dup=False, schema_missing=False,
              roadmap_snapshot=True, roadmap_stale_titles=False):
    """构造一份最小可检仓库样例，返回根目录 Path。"""
    root = Path(base)
    _write(root / "agent_go" / "cli.py",
           "\n".join("subparsers.add_parser('c%d')" % i for i in range(cli_subcmds)))
    tools_list = ",\n".join(
        '{"name": "tool_%d", "inputSchema": {"type": "object"}}' % i
        for i in range(mcp_tools))
    _write(root / "agent_go" / "mcp_server.py", "TOOLS = [\n%s,\n]\n" % tools_list)
    plugin = "\n".join('dispatch_map["cmd_%d"] = None' % i for i in range(plugin_subcmds))
    _write(root / "agent_go" / "commands" / "hello.py",
           "def register(subparsers, dispatch_map):\n%s\n" % plugin)
    # docstring 里的 dispatch_map 示例不应被计入（走 ast 路径）
    _write(root / "agent_go" / "commands" / "__init__.py",
           '"""\n    dispatch_map["my-command"] = cmd_my_command\n"""\n')
    for j in range(test_files):
        _write(root / "tests" / ("test_sample%d.py" % j),
               "\n".join("def test_a%d_%d():\n    pass" % (j, i) for i in range(test_funcs)))

    n_tests = test_funcs * test_files
    rt = readme_tests if readme_tests is not None else n_tests
    rf = readme_files if readme_files is not None else test_files
    rl = readme_tools if readme_tools is not None else mcp_tools
    badge = "tests-%d%%20passed" % rt
    stale_lines = ""
    if stale_readme:
        badge = "tests-1864%20passed"
        stale_lines = "- tests/ # 1569 tests across 4 test files\n- exposes 6 tools\n"
    _write(root / "README.md",
           "# agent_go\n"
           "[![Tests](https://img.shields.io/badge/%s-green)](tests/)\n"
           "- MCP server: %d tools\n"
           "- %d subcommands\n"
           "- 2 Python modules\n"
           "%s- pytest tests/  # %d tests across %d test files\n"
           % (badge, rl, cli_subcmds + plugin_subcmds, stale_lines, rt, rf))

    prd_31 = ("多卡片之间当前无依赖编排，顺序由人排。" if stale_prd else "依赖编排已实现。")
    freq = "proposed" if freq34_proposed else "已实现"
    _write(root / "docs" / "prd.md",
           "# PRD\n\n## 3.1 需求入口\n- %s\n\n### 4.0 需求入口（F-REQ 组）\n"
           "| 编号 | 能力 | 状态 |\n|---|---|---|\n"
           "| F-REQ-3 | 卡片依赖 | %s |\n| F-REQ-4 | 依赖编排 | %s |\n"
           "| F-REQ-5 | 串行安全 | proposed |\n\n### 4.1 其他\n" % (prd_31, freq, freq))

    fa = "# 功能架构\n\n规格门按 spec_mode=anchored 追加。\n"
    if stale_funcarch:
        fa += "\n该门尚未实现，需求基线见 v1.4。\n\n多卡片之间没有依赖编排。\n"
    _write(root / "docs" / "design" / "functional-architecture.md", fa)

    if draft_conflict:
        ri = "> 状态：**Draft**（需求基线，未开工）\n\n- [x] AC-RI-001 xx\n- [ ] AC-RI-002 yy\n"
    elif intake_done:
        ri = "> 状态：已实现（AC-RI 36/36）\n\n- [x] AC-RI-001 xx\n"
    else:
        ri = "> 状态：**Draft**（需求基线，未开工）\n\n- [ ] AC-RI-001 xx\n"
    _write(root / "docs" / "design" / "requirement-intake-requirements-20261120.md", ri)

    labels = ["21a", "21b", "21c", "21d"]
    if schema_dup:
        labels.append("21c")
    if schema_missing:
        labels.remove("21d")
    sections = "\n".join("## %s. 段落%s\n\n内容\n" % (x, x) for x in labels)
    _write(root / "docs" / "design" / "config-schema.md",
           "# config schema\n\n| 一览 |\n|---|\n\n" + sections)

    snapshot = ""
    if roadmap_snapshot:
        snapshot = ("> **公开快照与本地的差异（2026-12-13 起）**：公开仓的 roadmap 是旧快照，"
                    "两者的漂移属预期。\n")
    t18 = ("## 7.18 L2→L3 Spec-Anchored（交付门未实现）" if roadmap_stale_titles
           else "## 7.18 L2→L3 Spec-Anchored（交付门已实现）")
    t19 = ("## 7.19 需求入口（proposed，2026-11-20）" if roadmap_stale_titles
           else "## 7.19 需求入口（已实现）")
    _write(root / "docs" / "roadmap.md",
           "# roadmap\n\n%s\n## 7.17 x\n\n%s\n\n%s\n" % (snapshot, t18, t19))
    return root


def _by_name(results):
    return {name: (passed, detail) for name, passed, detail in results}


# ── 推导函数 ───────────────────────────────────────────────

def test_derive_test_count(tmp_path):
    root = make_tree(tmp_path, test_funcs=7, test_files=3)
    assert cdd.derive_test_count(root) == (21, 3)


def test_derive_mcp_tools(tmp_path):
    assert cdd.derive_mcp_tool_count(make_tree(tmp_path, mcp_tools=3)) == 3


def test_dispatch_map_docstring_not_counted(tmp_path):
    # __init__.py docstring 里的 dispatch_map 示例不计入
    assert cdd.derive_subcommand_count(make_tree(tmp_path)) == 15


def test_derive_mcp_missing_file_no_crash(tmp_path):
    root = make_tree(tmp_path)
    (root / "agent_go" / "mcp_server.py").unlink()
    name, passed, detail = cdd.check_mcp_tool_count(root, "")
    assert name == "count/mcp-tools" and not passed and "推导失败" in detail


# ── 干净样例全过 ──────────────────────────────────────────────

def test_clean_tree_all_pass(tmp_path):
    results = cdd.check_all(make_tree(tmp_path))
    bad = [(n, d) for n, p, d in results if not p]
    assert not bad, bad
    assert len(results) == 11


# ── 过期串（ISSUE-61 清单）───────────────────────────────────

def test_stale_readme_detected(tmp_path):
    res = _by_name(cdd.check_all(make_tree(tmp_path, stale_readme=True)))
    passed, detail = res["stale-strings/README.md"]
    assert not passed
    for frag in ("1864", "1569", "6 tools"):
        assert frag in detail
    # 6 tools 同时触发 mcp 计数断言（6 vs 7，小计数要求精确）
    assert not res["count/mcp-tools"][0]


def test_stale_prd_and_funcarch(tmp_path):
    res = _by_name(cdd.check_all(make_tree(tmp_path, stale_prd=True,
                                            stale_funcarch=True)))
    assert not res["stale-strings/docs/prd.md"][0]
    fp, fd = res["stale-strings/docs/design/functional-architecture.md"]
    assert not fp
    assert "规格门尚未实现" in fd and "无依赖编排" in fd


# ── 关键状态一致性 ────────────────────────────────────────────

def test_freq34_proposed_detected(tmp_path):
    res = _by_name(cdd.check_all(make_tree(tmp_path, freq34_proposed=True)))
    passed, detail = res["prd/§4.0-F-REQ-3-4-状态"]
    assert not passed
    assert "F-REQ-3" in detail and "F-REQ-4" in detail
    assert "F-REQ-5" not in detail  # F-REQ-5 本就 proposed，不应误报


def test_draft_conflict_detected(tmp_path):
    res = _by_name(cdd.check_all(make_tree(tmp_path, draft_conflict=True)))
    passed, detail = res["requirement-intake/Draft-一致性"]
    assert not passed
    assert "已勾选 AC-RI" in detail


def test_intake_done_consistent(tmp_path):
    res = _by_name(cdd.check_all(make_tree(tmp_path, intake_done=True)))
    assert res["requirement-intake/Draft-一致性"][0]


def test_schema_duplicate_detected(tmp_path):
    res = _by_name(cdd.check_all(make_tree(tmp_path, schema_dup=True)))
    passed, detail = res["config-schema/段号唯一"]
    assert not passed and "重复段号: 21c" in detail


def test_schema_missing_detected(tmp_path):
    res = _by_name(cdd.check_all(make_tree(tmp_path, schema_missing=True)))
    passed, detail = res["config-schema/段号唯一"]
    assert not passed and "缺少段号: 21d" in detail


# ── roadmap 快照豁免与标题断言 ────────────────────────────────

def test_roadmap_snapshot_skips_even_if_stale(tmp_path):
    # 有显式快照标注时，即使标题仍过期也不误报，且记录 SKIPPED 限制
    res = _by_name(cdd.check_all(make_tree(tmp_path, roadmap_stale_titles=True)))
    passed, detail = res["roadmap/§7.18-§7.19-标题一致性"]
    assert passed and "SKIPPED" in detail


def test_roadmap_exempt_list_triggers_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(cdd, "ROADMAP_SNAPSHOT_EXEMPT", ["manual"])
    res = _by_name(cdd.check_all(make_tree(tmp_path, roadmap_snapshot=False)))
    passed, detail = res["roadmap/§7.18-§7.19-标题一致性"]
    assert passed and "ROADMAP_SNAPSHOT_EXEMPT" in detail


def test_roadmap_titles_drift_no_snapshot(tmp_path):
    res = _by_name(cdd.check_all(
        make_tree(tmp_path, roadmap_snapshot=False, roadmap_stale_titles=True)))
    passed, detail = res["roadmap/§7.18-§7.19-标题一致性"]
    assert not passed
    assert "交付门未实现" in detail and "proposed" in detail


def test_roadmap_titles_clean_no_snapshot(tmp_path):
    res = _by_name(cdd.check_all(make_tree(tmp_path, roadmap_snapshot=False)))
    assert res["roadmap/§7.18-§7.19-标题一致性"][0]


def test_roadmap_missing_heading_fails(tmp_path):
    root = make_tree(tmp_path, roadmap_snapshot=False)
    _write(root / "docs" / "roadmap.md", "# roadmap\n\n## 7.17 x\n")
    res = _by_name(cdd.check_all(root))
    passed, detail = res["roadmap/§7.18-§7.19-标题一致性"]
    assert not passed and "未找到" in detail


# ── 计数容差与 main 入口 ─────────────────────────────────────

@pytest.mark.parametrize("claim,should_pass", [(95, True), (60, False)])
def test_test_count_tolerance(tmp_path, claim, should_pass):
    # 大计数（100）容差 ±20：95 过 / 60 不过
    res = _by_name(cdd.check_all(make_tree(tmp_path, readme_tests=claim)))
    assert res["count/tests"][0] == should_pass


def test_main_exit_codes(tmp_path, capsys):
    assert cdd.main(["--root", str(make_tree(tmp_path / "clean"))]) == 0
    assert cdd.main(["--root",
                     str(make_tree(tmp_path / "drift", stale_readme=True))]) == 1
    out = capsys.readouterr().out
    assert "PASS" in out and "FAIL" in out
