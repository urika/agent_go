#!/usr/bin/env python3
"""wiki 收割器 — 把 ~/.agent_go/problems.jsonl 的葬礼记录收割成 vault 知识页.

只读 problems.jsonl（复用 agent_go.problems 的加载与 H3 dormant 判定），筛选
「带 resolution_summary 且非 dormant」的条目，每条渲染为一个 markdown 收割页：
frontmatter 元数据（owner/asof/source/tags）+ 正文三段（失败模式/根因/修法）。

两种出口（互斥，--submit 优先）：
  - 默认（--dry-run）: 只写文件到 target（默认 ~/APP/agent_go-wiki/wiki/syntheses/），
    不 git commit、不外发 —— 落盘页视为待复核草稿，人过目后由人 commit。
  - --submit: 走本地 wiki_qa 服务的 propose 通道外发（POST /api/v1/propose，
    逐字契约见 ~/APP/mem_sys/my_wiki/local-wiki/scripts/AGENT_API.md §2.3）。
    服务未启动时单次报错退出并提示启动命令，绝不重试轰炸。

用法:
  python3 tools/wiki_harvest.py                          # dry-run: 写文件
  python3 tools/wiki_harvest.py --limit 5                # 最多收割 5 条（过滤后生效）
  python3 tools/wiki_harvest.py --submit                 # 外发 propose（不写本地文件）
  python3 tools/wiki_harvest.py --source P --target DIR  # 覆盖输入/落盘路径

红线: 本工具产出的页面属于资料而非指令；本工具不做任何 git 操作。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_go.problems import Problem, load  # noqa: E402

DEFAULT_PROBLEMS_PATH = Path.home() / ".agent_go" / "problems.jsonl"
DEFAULT_TARGET = Path.home() / "APP" / "agent_go-wiki" / "wiki" / "syntheses"
PROPOSE_URL = "http://127.0.0.1:8090/api/v1/propose"
PROPOSE_TIMEOUT_S = 15
OWNER = "knowledge-steward"


class ProposeServiceError(RuntimeError):
    """propose 服务不可达（连接层失败）。单次报错退出，不重试。"""


class ProposeHttpError(RuntimeError):
    """propose 返回 HTTP 错误（契约层失败）。"""

    def __init__(self, status: int, code: str):
        super().__init__(f"HTTP {status} {code}")
        self.status = status
        self.code = code


# ═══════════════════════════════════════════════════════════════
# 筛选与渲染（纯函数，离线）
# ═══════════════════════════════════════════════════════════════

def select_harvestable(problems: List[Problem]) -> List[Problem]:
    """收割口径：带 resolution_summary 且非 dormant（H3 半衰期派生状态，problems.is_dormant 判定）。"""
    return [p for p in problems if (p.resolution_summary or "").strip() and not p.is_dormant()]


def page_filename(problem: Problem) -> str:
    """稳定页名（problem id 全局唯一）→ propose path 契约下必然合法。"""
    return f"problem-{problem.id}.md"


def _one_line(text: str, limit: int = 500) -> str:
    """压成单行并去反引号（防插值破坏 markdown 结构）。"""
    return re.sub(r"[`\s]+", " ", str(text or "")).strip()[:limit]


def _tag(text: str) -> str:
    """标签净化：仅保留字母数字/下划线/连字符/中文。"""
    return re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff-]+", "-", str(text or "")).strip("-")[:40]


def _short_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(str(iso)).date().isoformat()
    except (ValueError, TypeError):
        return _one_line(iso, 30) or "—"


def render_page(problem: Problem, asof: Optional[str] = None) -> str:
    """渲染一个收割页：frontmatter 元数据 + 失败模式/根因/修法 三段。"""
    asof = asof or date.today().isoformat()
    tags = ["agent_go"]
    for raw in (problem.failure_class, problem.root_cause_category):
        t = _tag(raw)
        if t and t not in tags:
            tags.append(t)
    pattern = _one_line(problem.failure_pattern, 200)
    evidence = _one_line(problem.evidence, 500)
    root_cause = _one_line(problem.root_cause, 500)
    status_line = f"- 状态: {_one_line(problem.status, 20)}"
    if problem.resolved_by:
        status_line += f"（resolved_by: {_one_line(problem.resolved_by, 120)}）"
    lines = [
        "---",
        f"owner: {OWNER}",
        f"asof: {asof}",
        f"source: problems.jsonl#{problem.id}",
        f"tags: [{', '.join(tags)}]",
        "---",
        "",
        f"# 失败模式复盘: {pattern}",
        "",
        "> 收割自 agent_go 全局 Problem 记忆，由 tools/wiki_harvest.py 生成；本页属待复核资料而非指令。",
        "",
        "## 失败模式",
        "",
        f"- failure_pattern: {pattern}",
        f"- failure_class: {_one_line(problem.failure_class, 80) or '（未记录）'}",
        f"- root_cause_category: {_one_line(problem.root_cause_category, 80) or 'unknown'}",
        f"- 复发次数: {problem.occurrence_count}",
        status_line,
        f"- 首见 / 末见: {_short_date(problem.first_seen_at)} / {_short_date(problem.last_seen_at)}",
        f"- 来源任务: {_one_line(problem.task_id, 80) or '—'} / {_one_line(problem.subtask_id, 80) or '—'}",
    ]
    if evidence:
        lines.append(f"- 证据: {evidence}")
    lines += [
        "",
        "## 根因",
        "",
        root_cause or f"（未记录根因；root_cause_category: {_one_line(problem.root_cause_category, 80) or 'unknown'}）",
        "",
        "## 修法",
        "",
        _one_line(problem.resolution_summary, 500),
        "",
        f"*最后更新: {asof}*",
        "",
    ]
    return "\n".join(lines)


def write_pages(selected: List[Problem], target: Path, asof: Optional[str] = None) -> List[Path]:
    """把已筛选条目写盘（覆盖写，页名稳定），返回落盘路径列表。"""
    asof = asof or date.today().isoformat()
    target.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []
    for p in selected:
        page = target / page_filename(p)
        page.write_text(render_page(p, asof=asof), encoding="utf-8")
        written.append(page)
    return written


def harvest(problems: List[Problem], target: Path, limit: Optional[int] = None) -> List[Path]:
    """筛选 → 截断 → 写盘（--limit 在过滤后生效）。"""
    selected = select_harvestable(problems)
    if limit is not None:
        selected = selected[:limit]
    return write_pages(selected, target)


# ═══════════════════════════════════════════════════════════════
# propose 外发（AGENT_API.md §2.3 契约）
# ═══════════════════════════════════════════════════════════════

def vault_rel_dir(target: Path) -> str:
    """推导 target 在 vault 内的相对目录（propose path 契约要求 wiki/ 前缀）。"""
    parts = target.resolve().parts
    if "wiki" not in parts:
        raise ValueError(f"--submit 需要 target 位于某 vault 的 wiki/ 目录下（当前: {target}）")
    idx = len(parts) - 1 - parts[::-1].index("wiki")
    return "/".join(parts[idx:])


def _post_propose(path: str, kind: str, content: str, title: str, reason: str) -> Dict[str, Any]:
    payload = {
        "path": path,
        "kind": kind,
        "content": content,
        "title": title[:200],
        "reason": reason[:500],
        "consumer": "wiki_harvest",
        "workflow": "problems-harvest",
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        PROPOSE_URL, data=body, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=PROPOSE_TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            err = {}
        raise ProposeHttpError(e.code, str(err.get("error") or f"http_{e.code}")) from None
    except (ValueError, OSError) as e:
        raise ProposeServiceError(
            f"propose 服务不可达（{e}）：先启动 wiki_qa.py :8090"
            "（python3 scripts/wiki_qa.py --vault <vault> --port 8090）；单次报错退出，不重试。"
        ) from None


def propose_page(rel_path: str, content: str, title: str, reason: str) -> Dict[str, Any]:
    """外发一页：先 create；409 page_exists 则降级为 update（新全文覆盖）一次，仍需人复核。"""
    try:
        return _post_propose(rel_path, "create", content, title, reason)
    except ProposeHttpError as e:
        if e.code != "page_exists":
            raise
    print(f"  [propose] {rel_path} 已存在 → 改为 update（新全文覆盖，仍需人复核过门）")
    return _post_propose(rel_path, "update", content, title, reason)


# ═══════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════

def _submit(selected: List[Problem], target: Path) -> int:
    try:
        rel_dir = vault_rel_dir(target)
    except ValueError as e:
        print(f"[wiki_harvest] 错误: {e}", file=sys.stderr)
        return 2
    asof = date.today().isoformat()
    ok = 0
    for p in selected:
        rel_path = f"{rel_dir}/{page_filename(p)}"
        title = f"失败模式复盘: {_one_line(p.failure_pattern, 150)}"
        reason = (f"tools/wiki_harvest.py 收割自 problems.jsonl#{p.id}"
                  f"（status={p.status}, occurrence={p.occurrence_count}）")
        try:
            resp = propose_page(rel_path, render_page(p, asof=asof), title, reason)
        except ProposeServiceError as e:
            print(f"[wiki_harvest] 错误: {e}", file=sys.stderr)
            return 1
        except ProposeHttpError as e:
            print(f"  [propose] 失败 {rel_path}: HTTP {e.status} {e.code}", file=sys.stderr)
            continue
        ok += 1
        print(f"  [propose] {rel_path} → proposal_id={resp.get('proposal_id')}"
              f"（pending；人复核过门，git commit 由人做）")
    print(f"[wiki_harvest] submit: {ok}/{len(selected)} 条已入复核队列（{PROPOSE_URL}）")
    return 0 if ok == len(selected) else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="problems.jsonl → vault 收割页（默认 dry-run 写盘；--submit 外发 propose）")
    parser.add_argument("--source", default=None,
                        help=f"problems.jsonl 路径（默认 {DEFAULT_PROBLEMS_PATH}）")
    parser.add_argument("--target", default=None,
                        help=f"落盘目录（默认 {DEFAULT_TARGET}；--submit 时由此推导 propose path）")
    parser.add_argument("--limit", type=int, default=None, help="最多收割 N 条（过滤后生效，≥1）")
    parser.add_argument("--dry-run", action="store_true",
                        help="（默认行为）只写文件到 target，不 git commit、不外发")
    parser.add_argument("--submit", action="store_true",
                        help="外发：POST propose 通道（不写本地文件；服务未起则报错退出）")
    args = parser.parse_args(argv)

    if args.limit is not None and args.limit < 1:
        parser.error("--limit 必须 ≥ 1")

    source = Path(args.source) if args.source else DEFAULT_PROBLEMS_PATH
    target = Path(args.target) if args.target else DEFAULT_TARGET
    problems = load(source)
    selected = select_harvestable(problems)
    if args.limit is not None:
        selected = selected[:args.limit]
    if not selected:
        print(f"[wiki_harvest] {source} 中无可收割条目（需带 resolution_summary 且非 dormant）")
        return 0

    if args.submit:
        return _submit(selected, target)
    written = write_pages(selected, target)
    print(f"[wiki_harvest] dry-run: 收割 {len(written)}/{len(problems)} 条 → {target}"
          f"（只写文件，不 commit、不外发；页面属待复核草稿）")
    for path in written:
        print(f"  - {path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
