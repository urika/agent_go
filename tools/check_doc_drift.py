#!/usr/bin/env python3
"""check_doc_drift.py — 文档与实现漂移检查器（ISSUE-61 CI 守卫）。

用法:
    python3 tools/check_doc_drift.py [--root REPO_ROOT]
    python -m tools.check_doc_drift [--root REPO_ROOT]

检查项（对应 docs/ISSUES.md §ISSUE-61）:
  1. 过期串零命中: README 旧计数 1864/1569 tests、"6 tools"；PRD §3.1 与
     functional-architecture 的「无依赖编排/规格门尚未实现」过期表述。
  2. 计数断言: 模块数 / 测试函数数 / 子命令数 / MCP 工具数从代码树容错推导
     （ast 解析注册面，失败给明确错误而非崩溃），与 README 数字声明比对；
     不硬编码当前计数。
  3. config-schema.md 段号唯一: 正则抽取 21[a-z] 段标号，断言无重复且 21a–21d 齐备。
  4. 关键状态一致性: PRD §4.0 F-REQ-3/4 不得仍标 proposed；requirement-intake
     Draft/未开工 标记与已勾选 AC-RI 不得并存；roadmap §7.18/§7.19 标题状态。
  5. roadmap 快照豁免: 公开仓 docs/roadmap.md 存在故意保留的旧快照——检测到
     显式快照标注（ROADMAP_SNAPSHOT_MARKERS）或命中 ROADMAP_SNAPSHOT_EXEMPT
     豁免清单时，跳过 roadmap 标题断言并在输出中记录该限制，绝不误报。

每个断言函数返回 (name, passed, detail)；任何 FAIL → 退出码 1。
"""
import argparse
import ast
import re
import sys
from collections import Counter
from pathlib import Path
from typing import List, Optional, Tuple

CheckResult = Tuple[str, bool, str]

DEFAULT_ROOT = Path(__file__).resolve().parent.parent

# ── ISSUE-61 过期串清单（零命中检查）─────────────────────────────────
# 每条为 (正则, 说明)；正则需自带防子串误报的边界（如 (?<!\d)）。
STALE_STRINGS = {
    "README.md": [
        (r"(?<![\d,.])1,?864(?!\d)", "旧 tests 计数 1864（badge/正文）"),
        (r"(?<![\d,.])1,?569(?!\d)", "旧 tests 计数 1569（正文）"),
        (r"(?<!\d)6 tools", "MCP 工具数过期表述 6 tools"),
    ],
    "docs/prd.md": [
        (r"多卡片之间当前无依赖编排", "PRD §3.1 过期表述：多卡片无依赖编排"),
    ],
    "docs/design/functional-architecture.md": [
        (r"该门尚未实现", "功能架构过期表述：规格门尚未实现"),
        (r"多卡片之间没有依赖编排", "功能架构过期表述：多卡片无依赖编排"),
    ],
}

# roadmap 公开快照特征：命中任一子串即视为「故意保留的旧快照」文件。
ROADMAP_SNAPSHOT_MARKERS = (
    "公开快照与本地的差异",
    "公开快照（提交",
    "两者的漂移属预期",
)
# 显式豁免清单：按断言名豁免（公开仓/本地可维护）；非空时同样触发快照豁免。
ROADMAP_SNAPSHOT_EXEMPT: List[str] = []

COUNT_TOLERANCE_REL = 0.20  # 大计数（actual >= 20）允许的相对容差
COUNT_TOLERANCE_SMALL = 0   # 小计数（actual < 20）要求精确一致


def _read(root: Path, rel: str) -> Optional[str]:
    """读仓库内相对路径文本；缺失/不可读返回 None（由调用方给出明确错误）。"""
    p = root / rel
    if not p.is_file():
        return None
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


# ── 代码树推导（容错；不硬编码当前计数）─────────────────────────────

def derive_module_count(root: Path) -> int:
    """模块数 = agent_go/*.py 顶层文件数。"""
    return len(list((root / "agent_go").glob("*.py")))


def derive_test_count(root: Path) -> Tuple[int, int]:
    """返回 (tests/ 下 test 函数粗计数, test_*.py 文件数)。"""
    files = sorted((root / "tests").glob("test_*.py"))
    rx = re.compile(r"(?m)^\s*def\s+test_\w+")
    n = 0
    for f in files:
        try:
            n += len(rx.findall(f.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue
    return n, len(files)


def _count_dispatch_map_entries(path: Path) -> int:
    """ast 统计 dispatch_map["x"] = ... 赋值数；ast 失败回退正则粗计。"""
    try:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
    except (SyntaxError, ValueError, OSError, UnicodeDecodeError):
        try:
            src = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return 0
        return len(re.findall(r'dispatch_map\["[^"]+"\]\s*=', src))
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
                        and t.value.id == "dispatch_map"):
                    n += 1
    return n


def derive_subcommand_count(root: Path) -> int:
    """顶层子命令数 = cli.py 的 subparsers.add_parser 数 + commands/*.py 的
    dispatch_map 注册键数（ast 解析，避开 __init__.py docstring 假阳性）。"""
    n = 0
    cli = _read(root, "agent_go/cli.py")
    if cli is not None:
        # 顶层注册挂在 subparsers 上；子命令组挂在 xxx_sub 等其他变量上，不计入
        n += len(re.findall(r"\bsubparsers\.add_parser\(", cli))
    cdir = root / "agent_go" / "commands"
    if cdir.is_dir():
        for f in sorted(cdir.glob("*.py")):
            if f.name == "__init__.py":
                continue
            n += _count_dispatch_map_entries(f)
    return n


def derive_mcp_tool_count(root: Path) -> int:
    """MCP 工具数：ast 解析 mcp_server.py 的 TOOLS 列表长度；
    ast 不可用时回退为「TOOLS = [ 至下一个顶层赋值之间 "name": 计数」（近似）。"""
    src = _read(root, "agent_go/mcp_server.py")
    if src is None:
        raise FileNotFoundError("agent_go/mcp_server.py 不存在或不可读")
    try:
        tree = ast.parse(src, filename="mcp_server.py")
    except (SyntaxError, ValueError):
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if (isinstance(t, ast.Name) and t.id == "TOOLS"
                            and isinstance(node.value, (ast.List, ast.Tuple))):
                        return len(node.value.elts)
    m = re.search(r"\bTOOLS\s*=\s*\[", src)
    if not m:
        raise ValueError("mcp_server.py 中找不到 TOOLS 列表定义")
    seg = src[m.end():]
    cut = re.search(r"(?m)^[A-Za-z_]\w*\s*=", seg)
    if cut:
        seg = seg[:cut.start()]
    return len(re.findall(r'"name"\s*:', seg))


# ── README 声明抽取与容差比对 ────────────────────────────────────

def _extract_claims(text: str, patterns: List[str]) -> List[int]:
    """按正则抽 README 里的数字声明（支持千分位逗号）。"""
    vals: List[int] = []
    for rx in patterns:
        for v in re.findall(rx, text):
            try:
                vals.append(int(v.replace(",", "")))
            except ValueError:
                continue
    return vals


def _within_tolerance(claim: int, actual: int) -> Tuple[bool, str]:
    """小计数（<20）精确一致；大计数允许 ±20% 相对容差（文档更新滞后容忍）。"""
    if actual < 20:
        tol = COUNT_TOLERANCE_SMALL
    else:
        tol = max(1, int(round(actual * COUNT_TOLERANCE_REL)))
    ok = abs(claim - actual) <= tol
    return ok, "声明 %d vs 推导 %d（容差 ±%d）" % (claim, actual, tol)


def _count_check(name: str, readme: Optional[str], claim_patterns: List[str],
                 actual: int, what: str) -> CheckResult:
    if readme is None:
        return (name, False, "README.md 缺失，无法比对计数声明")
    claims = _extract_claims(readme, claim_patterns)
    if not claims:
        return (name, True, "推导 %s=%d；README 无对应数字声明，无需比对" % (what, actual))
    bad = [msg for c in claims for ok, msg in [_within_tolerance(c, actual)] if not ok]
    if bad:
        return (name, False, "; ".join(bad))
    return (name, True, "推导 %s=%d；%d 条声明均在容差内" % (what, actual, len(claims)))


# ── 断言函数集合：每个返回 (name, passed, detail) ─────────────────

def check_stale_strings(root: Path) -> List[CheckResult]:
    """ISSUE-61 过期串零命中检查。"""
    results: List[CheckResult] = []
    for rel, patterns in STALE_STRINGS.items():
        name = "stale-strings/%s" % rel
        text = _read(root, rel)
        if text is None:
            results.append((name, False, "文档缺失，无法做零命中检查"))
            continue
        hits = []
        for rx, desc in patterns:
            c = len(re.findall(rx, text))
            if c:
                hits.append("%s ×%d" % (desc, c))
        if hits:
            results.append((name, False, "过期串命中: " + "; ".join(hits)))
        else:
            results.append((name, True, "%d 条过期串均零命中" % len(patterns)))
    return results


def check_module_count(root: Path, readme: Optional[str]) -> CheckResult:
    return _count_check(
        "count/modules", readme,
        [r"(?<![\d,.])(\d[\d,]*)\s*Python\s*modules",
         r"(?<![\d,.])(\d[\d,]*)\s*个?\s*Python\s*模块"],
        derive_module_count(root), "模块数")


def check_test_count(root: Path, readme: Optional[str]) -> CheckResult:
    """测试函数数声明比对 badge/N tests；「N test files」属文件数声明，单独比对。"""
    try:
        n, files = derive_test_count(root)
    except Exception as e:  # 推导失败给明确错误而非崩溃
        return ("count/tests", False, "测试数推导失败: %s: %s" % (type(e).__name__, e))
    func_res = _count_check(
        "count/tests", readme,
        [r"tests-(\d+)%20passed",
         r"(?<![\d,.])(\d[\d,]*)\s*\+?\s*tests\b"],
        n, "测试函数数")
    file_res = _count_check(
        "count/test-files", readme,
        [r"(?<![\d,.])(\d[\d,]*)\s*test files"],
        files, "测试文件数")
    if not func_res[1] and not file_res[1]:
        return ("count/tests", False, "%s；%s" % (func_res[2], file_res[2]))
    if not func_res[1]:
        return func_res
    if not file_res[1]:
        return file_res
    return ("count/tests", True, "%s；%s" % (func_res[2], file_res[2]))


def check_subcommand_count(root: Path, readme: Optional[str]) -> CheckResult:
    try:
        actual = derive_subcommand_count(root)
    except Exception as e:
        return ("count/subcommands", False,
                "子命令数推导失败: %s: %s" % (type(e).__name__, e))
    return _count_check(
        "count/subcommands", readme,
        [r"(?<![\d,.])(\d[\d,]*)\s*(?:\+\s*)?subcommands",
         r"(?<![\d,.])(\d[\d,]*)\s*个子命令"],
        actual, "子命令数")


def check_mcp_tool_count(root: Path, readme: Optional[str]) -> CheckResult:
    try:
        actual = derive_mcp_tool_count(root)
    except Exception as e:
        return ("count/mcp-tools", False,
                "MCP 工具数推导失败: %s: %s" % (type(e).__name__, e))
    return _count_check("count/mcp-tools", readme,
                        [r"(?<!\d)(\d[\d,]*)\s*tools"], actual, "MCP 工具数")


def check_config_schema_sections(root: Path) -> CheckResult:
    """config-schema.md：21[a-z] 段标号唯一（ISSUE-61 曾出现两个 21c）且 21a–21d 齐备。"""
    name = "config-schema/段号唯一"
    rel = "docs/design/config-schema.md"
    text = _read(root, rel)
    if text is None:
        return (name, False, "%s 缺失" % rel)
    # 段标号形如「## 21a. 标题」或「## 21a 标题」；排除 21a.1 子编号与 21ab
    labels = re.findall(r"(?m)^#{2,4}\s*21([a-z])(?:\.(?!\d)|\s)", text)
    if not labels:
        return (name, False, "未抽到任何 21x 段标号（正则 ^#{2,4}\\s*21[a-z]）")
    dupes = sorted(x for x, c in Counter(labels).items() if c > 1)
    missing = sorted(set("abcd") - set(labels))
    problems = []
    if dupes:
        problems.append("重复段号: " + ", ".join("21" + x for x in dupes))
    if missing:
        problems.append("缺少段号: " + ", ".join("21" + x for x in missing))
    if problems:
        return (name, False, "; ".join(problems) + "（共抽到 %d 个段标号）" % len(labels))
    return (name, True, "21x 段标号唯一且 21a–21d 齐备（%s）" % "".join(sorted(set(labels))))


def check_prd_freq34(root: Path) -> CheckResult:
    """PRD §4.0：F-REQ-3/4 已实现（ISSUE-61），状态列不得仍为 proposed。"""
    name = "prd/§4.0-F-REQ-3-4-状态"
    rel = "docs/prd.md"
    text = _read(root, rel)
    if text is None:
        return (name, False, "%s 缺失" % rel)
    m = re.search(r"(?m)^###\s+4\.0(?![\d.])", text)
    if not m:
        return (name, False, "未找到 §4.0 标题（^### 4.0）")
    rest = text[m.end():]
    nxt = re.search(r"(?m)^###\s+4\.1(?![\d.])", rest)
    seg = rest[: nxt.start()] if nxt else rest
    bad = []
    for rid in ("F-REQ-3", "F-REQ-4"):
        row = next((ln for ln in seg.splitlines() if rid in ln), None)
        if row is None:
            bad.append("%s 行缺失" % rid)
        elif re.search(r"\|\s*proposed\s*\|", row):
            bad.append("%s 状态仍为 proposed（已实现）" % rid)
    if bad:
        return (name, False, "; ".join(bad))
    return (name, True, "F-REQ-3/4 状态列均非 proposed")


def check_requirement_intake(root: Path) -> CheckResult:
    """requirement-intake：Draft/未开工 标记与已勾选 AC-RI 不得并存（ISSUE-61）。"""
    name = "requirement-intake/Draft-一致性"
    rel = "docs/design/requirement-intake-requirements-20261120.md"
    text = _read(root, rel)
    if text is None:
        return (name, False, "%s 缺失" % rel)
    draft = bool(re.search(r"状态[:：]\s*\*\*Draft\*\*", text)) or ("未开工" in text)
    checked = re.findall(r"(?m)^\s*[-*]\s*\[[xX]\]\s*AC-RI", text)
    if draft and checked:
        return (name, False,
                "标记 Draft/未开工，但存在 %d 条已勾选 AC-RI（自相矛盾）" % len(checked))
    if draft:
        return (name, True, "Draft 标记与零勾选 AC 一致")
    return (name, True, "非 Draft 状态；勾选 AC-RI %d 条" % len(checked))


def check_roadmap_titles(root: Path) -> CheckResult:
    """roadmap §7.18/§7.19 标题状态一致性；检测到公开快照特征时跳过并记录限制。"""
    name = "roadmap/§7.18-§7.19-标题一致性"
    rel = "docs/roadmap.md"
    text = _read(root, rel)
    if text is None:
        return (name, False, "%s 缺失" % rel)
    marker = next((mk for mk in ROADMAP_SNAPSHOT_MARKERS if mk in text), None)
    if marker is not None or ROADMAP_SNAPSHOT_EXEMPT:
        why = ("检测到公开快照标注「%s」" % marker) if marker else \
            "命中 ROADMAP_SNAPSHOT_EXEMPT 豁免清单"
        return (name, True,
                "SKIPPED（%s）：旧快照属故意保留，§7.18/§7.19 标题断言跳过，不误报" % why)
    problems = []
    m18 = re.search(r"(?m)^#{1,4}\s*7\.18(?![\d.])[^\n]*", text)
    if m18 is None:
        problems.append("§7.18 标题未找到")
    elif "交付门未实现" in m18.group(0):
        problems.append("§7.18 标题仍含「交付门未实现」")
    m19 = re.search(r"(?m)^#{1,4}\s*7\.19(?![\d.])[^\n]*", text)
    if m19 is None:
        problems.append("§7.19 标题未找到")
    elif re.search(r"proposed", m19.group(0), re.I):
        problems.append("§7.19 标题仍标 proposed")
    if problems:
        return (name, False, "; ".join(problems))
    return (name, True, "§7.18/§7.19 标题状态一致")


# ── 汇总与入口 ──────────────────────────────────────────────────

def check_all(root: Path) -> List[CheckResult]:
    readme = _read(root, "README.md")
    results: List[CheckResult] = []
    results.extend(check_stale_strings(root))
    results.append(check_module_count(root, readme))
    results.append(check_test_count(root, readme))
    results.append(check_subcommand_count(root, readme))
    results.append(check_mcp_tool_count(root, readme))
    results.append(check_config_schema_sections(root))
    results.append(check_prd_freq34(root))
    results.append(check_requirement_intake(root))
    results.append(check_roadmap_titles(root))
    return results


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="文档与实现漂移检查器（ISSUE-61 CI 守卫）")
    ap.add_argument("--root", default=str(DEFAULT_ROOT),
                    help="仓库根目录（默认本工具所在仓库）")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    results = check_all(root)
    failed = 0
    for name, passed, detail in results:
        if not passed:
            failed += 1
        print("[%s] %s — %s" % ("PASS" if passed else "FAIL", name, detail))
    print("\n共 %d 项检查，失败 %d 项（root=%s）" % (len(results), failed, root))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
