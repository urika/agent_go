"""Problem ↔ GitLab Issue 联动（T-C2；ENT-4 工单通道）——GitHub 联动（issue_link.py，ADR-015）的同构平行模块。

与 GitHub 侧纪律一致（不重构 GitHub 代码，避免回归）：
  - **默认关**：同一开关 `issues.enabled`（默认 False；A6 人闸门语义不变）；
    `issues.platform=gitlab` 时由 `issue_link._issue_sync_entrypoint` 分派到本模块。
  - **默认 dry-run**：`sync_gitlab` 默认 dry_run=True，只返回计划动作，不调 glab。
  - **fail-open**：glab 缺失/失败/超时 → 记警告、返回空结果/失败行，绝不阻塞主链路；
    失败项不写 `issue_synced`，下次同步自然重试。
  - **幂等**：与 GitHub 相同的三动作状态机（无 issue→create、复发→note、resolved→close），
    复用 `issue_link.needs_sync` 与 `Problem.issue_synced` 漂移判定；
    额外用 `glab issue list` 按 title 前缀去重，避免重复建 issue（列表失败→跳过去重直接 create，fail-open）。
  - **不外发本地证据**：复用 issue_link 的 scrubbed/issue_title/issue_body（import 复用，不复制）。

glab 版本要求与已知差异（相对 gh）：
  - `glab issue list` 的 JSON 输出走 `-O/--output json`（官方 CLI 长期支持；无 `--json` 短旗标）。
    极老版本无 JSON 输出 → 解析失败时按 fail-open 跳过去重直接 create（文档注记）。
  - `glab issue create` 用 `--description`（gh 为 `--body`）。
  - `glab issue close` **不支持**随关闭附评论（gh 有 `--comment`），故 close 动作＝先 note 后 close 两次调用。
  - 项目定位：`issues.gitlab_project`（如 "group/repo"）必填；缺失→整批跳过并 warning。

字段复用：GitLab issue URL 同样写入 `Problem.github_issue` / `issue_synced`（URL 正则
`/issues/(\\d+)` 对 GitLab `/-/issues/N` 同样命中；单 Problem 只归属一个平台，混用平台
需用户自行避免——与既有 GitHub 路径同一约定，不新增字段）。
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from .issue_link import (
    GH_TIMEOUT,
    ISSUE_LABEL,
    DEFAULT_LIMIT,
    _issue_number,
    _mark,
    include_evidence,
    issue_body,
    issue_title,
    needs_sync,
    scrubbed,
    tracking_enabled,
)
from .problems import Problem, _save, load

logger = logging.getLogger(__name__)


def _gitlab_project(config: Optional[Dict[str, Any]]) -> str:
    """解析目标项目（issues.gitlab_project，如 "group/repo"）；空＝未配置。"""
    return str((config or {}).get("issues", {}).get("gitlab_project") or "").strip()


def _glab(args: List[str], timeout: int = GH_TIMEOUT) -> Tuple[int, str, str]:
    proc = subprocess.run(["glab", *args], capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _list_issue_index(project: str) -> Dict[str, str]:
    """拉取已联动 issue 索引（title → web_url；仅打开中、带联动标签）。

    任何失败（非零退出/超时/非 JSON）都只记警告并返回空 dict：
    跳过 title 去重、直接走 create（fail-open，宁可重复也不阻塞）。
    """
    try:
        rc, out, err = _glab(["issue", "list", "--repo", project, "--label", ISSUE_LABEL,
                              "--output", "json", "--per-page", "100"])
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("[issue_link_gitlab] glab issue list 失败（跳过 title 去重）: %s", e)
        return {}
    if rc != 0:
        logger.warning("[issue_link_gitlab] glab issue list 失败（跳过 title 去重）: %s",
                       (err or "").strip()[:200])
        return {}
    try:
        rows = json.loads(out or "[]")
    except json.JSONDecodeError:
        logger.warning("[issue_link_gitlab] glab issue list 输出非 JSON（glab 版本过旧？跳过 title 去重）")
        return {}
    index: Dict[str, str] = {}
    for row in rows or []:
        if isinstance(row, dict):
            title = str(row.get("title") or "")
            if title:
                index[title] = str(row.get("web_url") or "")
    return index


def _find_existing(title: str, existing: Dict[str, str]) -> Tuple[str, str]:
    """按 title（精确或任一方向前缀）找已建 issue；返回 (url, number)，未命中 ("", "")。

    前缀匹配是为容忍 failure_pattern 在 80 字符截断处的轻微漂移。
    """
    if title in existing:
        url = existing[title]
        return url, _issue_number(url)
    for ex_title, url in existing.items():
        if ex_title.startswith(title) or title.startswith(ex_title):
            return url, _issue_number(url)
    return "", ""


def _sync_one(problem: Problem, *, config: Optional[Dict[str, Any]] = None,
              project: str = "", existing: Optional[Dict[str, str]] = None
              ) -> Tuple[bool, str, str]:
    """同步单条 Problem 到 GitLab（镜像 issue_link.sync_problem）；返回 (ok, action, detail)。"""
    action = needs_sync(problem)
    if not action:
        return True, "", "已同步"
    with_evidence = include_evidence(config)
    existing = existing or {}
    try:
        if action == "create":
            title = issue_title(problem)
            hit_url, hit_number = _find_existing(title, existing)
            if hit_url:
                problem.github_issue = hit_url
                _mark(problem, number=hit_number)
                return True, action, f"已存在同题 issue（title 去重，幂等跳过 create）: {hit_url}"
            args = ["issue", "create", "--title", title,
                    "--description", issue_body(problem, with_evidence=with_evidence),
                    "--label", ISSUE_LABEL, "--repo", project]
            rc, out, err = _glab(args)
            if rc != 0 and "label" in (err or "").lower():
                # label 不存在于项目：去掉 --label 重试一次（不因标签缺失漏报 issue；同 GitHub 侧）
                args = [a for a in args if a not in ("--label", ISSUE_LABEL)]
                rc, out, err = _glab(args)
            if rc != 0:
                return False, action, f"glab issue create 失败: {err.strip()[:200]}"
            url = out.strip().splitlines()[-1].strip() if out.strip() else ""
            if not url:
                return False, action, "glab issue create 失败: 输出中无 issue URL"
            problem.github_issue = url
            _mark(problem, number=_issue_number(url))
            return True, action, url

        target = str((problem.issue_synced or {}).get("number") or "") or problem.github_issue
        if not target:
            return False, action, "缺少 issue 引用（issue_synced.number / github_issue 均为空）"

        if action == "comment":
            body = (f"复发：occurrence_count → {problem.occurrence_count}"
                    f"（last_seen {problem.last_seen_at}，task {scrubbed(problem.task_id or '-')}）")
            rc, _out, err = _glab(["issue", "note", target, "--message", body, "--repo", project])
            if rc != 0:
                return False, action, f"glab issue note 失败: {err.strip()[:200]}"
            _mark(problem)
            return True, action, problem.github_issue

        if action == "close":
            # glab issue close 不带评论旗标（与 gh 不同）：先 note 说明修复，再 close
            body = f"已修复：{scrubbed(problem.resolution_summary or problem.root_cause or '见本地 Problem 详情')}"
            rc, _out, _err = _glab(["issue", "note", target, "--message", body, "--repo", project])
            if rc != 0:
                logger.warning("[issue_link_gitlab] 关闭前 note 失败（继续 close）: %s",
                               problem.github_issue)
            rc, _out, err = _glab(["issue", "close", target, "--repo", project])
            if rc != 0:
                return False, action, f"glab issue close 失败: {err.strip()[:200]}"
            _mark(problem)
            return True, action, problem.github_issue
    except subprocess.TimeoutExpired:
        return False, action, f"glab 调用超时（{GH_TIMEOUT}s）"
    except OSError as e:
        return False, action, f"glab 调用失败: {e}"
    return False, action, f"未知动作: {action}"


def sync_gitlab(problems: Union[Path, str, List[Problem]],
                config: Optional[Dict[str, Any]] = None, dry_run: bool = True, *,
                task_id: str = "", limit: int = DEFAULT_LIMIT) -> List[Dict[str, Any]]:
    """批量同步 Problem → GitLab issue（幂等、fail-open、默认 dry-run）。

    与 GitHub 侧 `sync_problems` 同构：
      - `issues.enabled` 默认关；非 dry_run 且未启用且非单任务路径 → 直接空结果（A6 人闸门）；
      - glab 缺失 → 警告 + 空结果（fail-open，不逐条失败）；
      - 单条 glab 失败 → 失败行（ok=False），不写 `issue_synced`，下次重试；
      - `issues.gitlab_project` 未配置 → 整批跳过并 warning（dry-run 也不例外：无项目即无语义）。

    返回 details 行列表（[{problem_id, action, ok, detail}]，镜像 GitHub summary["details"]）。
    """
    path: Optional[Path] = None
    if isinstance(problems, (str, Path)):
        path = Path(problems)
        items = load(path)
    else:
        items = list(problems)

    if not dry_run and not tracking_enabled(config) and not task_id:
        logger.warning("[issue_link_gitlab] issues.enabled=false（A6 默认关）："
                       "加 issues sync --yes 或 run --track-issues 才外发")
        return []
    project = _gitlab_project(config)
    if not project:
        logger.warning("[issue_link_gitlab] issues.gitlab_project 未配置（如 \"group/repo\"）：跳过 GitLab 同步")
        return []

    targets: List[Problem] = []
    for p in items:
        if task_id and p.task_id != task_id:
            continue
        if needs_sync(p):
            targets.append(p)
    targets = targets[: max(1, int(limit or DEFAULT_LIMIT))]
    if not targets:
        return []
    if dry_run:
        return [{"problem_id": p.id, "action": needs_sync(p), "ok": True,
                 "detail": "dry-run（未执行）"} for p in targets]
    if not shutil.which("glab"):
        logger.warning("[issue_link_gitlab] glab CLI 不可用（未安装或不在 PATH）：本次跳过（fail-open）")
        return []

    index: Dict[str, str] = {}
    if any(needs_sync(p) == "create" for p in targets):
        index = _list_issue_index(project)

    details: List[Dict[str, Any]] = []
    changed = False
    for problem in targets:
        ok, action, detail = _sync_one(problem, config=config, project=project, existing=index)
        if not action:
            continue
        details.append({"problem_id": problem.id, "action": action, "ok": ok, "detail": detail})
        if not ok:
            logger.warning("[issue_link_gitlab] %s %s 失败: %s", problem.id, action, detail)
            continue
        changed = True
    if changed and path is not None:
        _save(path, items)
    return details
