"""spec_to_test：需求 → AI 起草验收测试 → 人审冻结 → worker 实现 → verify 重放（ADR-012）。

落地四条护栏（缺一不可，见 docs/design/adr/ADR-012-spec-to-test-pipeline.md）：

① 冻结先于执行：草稿经人审后冻结到 ``<task_dir>/acceptance/``（含 sha256 manifest），
   在 worker 启动前注入 worktree 并**先行提交**进子任务 base——worker 视其为只读契约；
   verify 前/评测前按 manifest 恢复冻结版（剥除 worker 对测试文件的改动）。
② 验证命令 per-task 预生成：验收命令由本模块一次起草、随 Plan 确认门一并人审后冻结，
   不再由 per-subtask 现场生成（ISSUE-29 暴露面从 N×retry 收缩到 1×人工审）。
③ 可执行冻结 oracle 优先于 LLM 语义评估：验收命令走既有 shell 验证链（安全门禁/
   沙箱/超时/失败回修全部复用），失败即阻断；语义评估降级为补充（executor 侧实现）。
④ 生产/评测两口径：``source="drafted"``（人审冻结即真值锚）／``source="task"``
   （评测模式由任务定义提供，出题人≠解题人，见 ``freeze_from_provided``）。

设计约束：本模块所有公开函数**fail-open**——起草/冻结/注入/恢复任一步异常都返回
None/空值并记日志，绝不阻塞主交付链路（ADR-012「约束」节）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

# ── 常量 ──────────────────────────────────────────────────────────────

ACCEPTANCE_DIRNAME = "acceptance"
MANIFEST_NAME = "manifest.json"
FILES_DIRNAME = "files"
MANIFEST_SCHEMA_VERSION = 1

#: 未在 config 中声明 spec_test 段时的兜底默认（与 config.DEFAULT_CONFIG 保持一致）
_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "frozen_dir": "tests/acceptance",
    "require_review": True,
    "draft_role": "planner",
    "provided_dir": "",
    "gaps_file": "",                 # S-1：规则覆盖缺口清单（tools/s1_spec_scan.py 产物）→ 起草注意力输入
    "gaps_max_items": 12,            # 注入起草 prompt 的缺口条目上限（体量控制）
    "max_files": 8,
    "max_file_bytes": 20000,
    "max_commands": 5,
    # MCP 代审策略（ADR-012）：allow=宿主可代人工提交人审回执（留痕 channel/actor）；
    # deny=只允许 CLI/web 人工通道（严格独立性场景，如对外交付/评测）
    "mcp_review": "allow",
}

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def cfg(config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """读取 spec_test 配置段（缺省值与 DEFAULT_CONFIG 对齐）。"""
    merged = dict(_DEFAULTS)
    section = (config or {}).get("spec_test") or {}
    if isinstance(section, dict):
        merged.update({k: v for k, v in section.items() if v is not None})
    return merged


def is_enabled(config: Optional[dict[str, Any]]) -> bool:
    """管线总开关（默认关；CLI --accept-tests/--no-accept-tests 可覆盖）。"""
    return bool(cfg(config).get("enabled"))


def acceptance_root(task_dir: Path) -> Path:
    return Path(task_dir) / ACCEPTANCE_DIRNAME


def manifest_path(task_dir: Path) -> Path:
    return acceptance_root(task_dir) / MANIFEST_NAME


# ── 草稿清洗（安全面）─────────────────────────────────────────────────

def _safe_rel_path(raw: str) -> Optional[str]:
    """校验草稿文件路径：仅允许 frozen_dir 内的相对路径（绝对路径/越界一律拒绝）。"""
    if not raw or not isinstance(raw, str):
        return None
    p = raw.strip().replace("\\", "/")
    if p.startswith("/") or p.startswith("~"):
        return None
    if not p or p.endswith("/"):
        return None
    parts = [seg for seg in p.split("/") if seg not in ("", ".")]
    if not parts or any(seg == ".." for seg in parts):
        return None
    if ":" in parts[0]:  # Windows 盘符 / URL scheme
        return None
    return "/".join(parts)


def sanitize_draft(raw: Any, config: Optional[dict[str, Any]], logger: logging.Logger) -> Optional[dict[str, Any]]:
    """清洗 LLM 草稿：路径白名单 + 命令安全门禁 + 体量上限。不可用 → None。"""
    from .utils import _is_safe_verification_command

    conf = cfg(config)
    if not isinstance(raw, dict):
        logger.warning("[spec_test] 草稿格式非法（非 JSON 对象），丢弃")
        return None

    files: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw.get("files") or []:
        if len(files) >= int(conf["max_files"]):
            logger.warning(f"[spec_test] 草稿文件数超上限 {conf['max_files']}，截断")
            break
        if not isinstance(item, dict):
            continue
        rel = _safe_rel_path(str(item.get("path", "")))
        content = item.get("content")
        if not rel or not isinstance(content, str) or not content.strip():
            logger.warning(f"[spec_test] 丢弃非法草稿文件条目: path={item.get('path')!r}")
            continue
        if len(content.encode("utf-8")) > int(conf["max_file_bytes"]):
            logger.warning(f"[spec_test] 丢弃超体量草稿文件: {rel}")
            continue
        if rel in seen:
            continue
        seen.add(rel)
        files.append({"path": rel, "content": content})
    if not files:
        logger.warning("[spec_test] 草稿无可用文件，弃用")
        return None

    commands: list[str] = []
    for cmd in raw.get("commands") or []:
        if len(commands) >= int(conf["max_commands"]):
            break
        if not isinstance(cmd, str) or not cmd.strip():
            continue
        cmd = cmd.strip()
        safe, reason = _is_safe_verification_command(cmd)
        if not safe:
            logger.warning(f"[spec_test] 丢弃不安全验收命令: {cmd[:120]}（{reason}）")
            continue
        if cmd not in commands:
            commands.append(cmd)
    if not commands:
        logger.warning("[spec_test] 草稿无安全验收命令，弃用（降级为现状验证行为）")
        return None

    return {
        "files": files,
        "commands": commands,
        "notes": str(raw.get("notes") or "")[:2000],
        "model": str(raw.get("_model") or ""),
        "cost_usd": float(raw.get("_cost_usd") or 0.0),
    }


# ── 起草（LLM，一次/任务）─────────────────────────────────────────────

_DRAFT_SYSTEM = (
    "你是验收测试起草器。给定需求与仓库上下文，写出「只依赖需求即可判定是否完成」的验收测试。\n"
    "硬性要求：\n"
    "1. 只输出一个 JSON 对象，不要任何解释文字或 markdown 代码块之外的文本。\n"
    "2. JSON 结构：{\"notes\": str, \"files\": [{\"path\": str, \"content\": str}], \"commands\": [str]}。\n"
    "3. files[].path 必须是相对路径（不得绝对路径、不得含 ..）；content 是该文件完整内容；\n"
    "   测试文件数 ≤ {max_files}。\n"
    "4. commands 是从仓库根目录执行的非交互命令（每条都能独立判定通过/失败），\n"
    "   必须落在安全前缀白名单内（pytest / python3 -m pytest / npm test / go test / cargo test 等），\n"
    "   禁止 bash -c、重定向、管道、rm/curl/git push 等；条数 ≤ {max_commands}。\n"
    "5. 只写测试：不得修改或新增生产代码；测试必须「实现前失败、实现后通过」。\n"
    "6. 覆盖正常路径 + 至少 1 个边界/异常路径；断言具体行为，避免仅仅检查文件存在。\n"
    "7. 测试语言/框架跟随仓库既有约定（从上下文判断）。\n"
    "8. files 只能是**新增测试文件**：不得包含仓库中已存在的文件、不得包含非测试"
    "辅助文件（如 integration targets 的 plugin 副本）；优先放在仓库既有测试目录。\n"
    "9. 测试文件必须可被 pytest 独立收集：文件基名不得与标准库/已安装模块同名"
    "（types.py、json.py、test.py 等一律禁止）；只 import 仓库与测试依赖中确实存在的符号——"
    "对被测 API 的调用方式以仓库现有代码为准，不得凭记忆虚构签名或模块路径。\n"
    "10. 覆盖面：按需求中的行为逐条覆盖（每条行为 ≥1 个用例，用例名体现行为要点）；"
    "倾向按被测模块拆分多个测试文件而非全部塞进单文件；断言针对需求声明的**外部可见行为**，"
    "禁止对实现细节（内部调用序列/私有结构/具体字面量输出格式）过度约束。\n"
)


def load_coverage_gaps(path: Any, *, max_items: int = 12) -> Optional[dict[str, Any]]:
    """读取 S-1 规则覆盖缺口清单（``tools/s1_spec_scan.py`` 产物）——fail-open。

    接受两种形态：扫描报告的 ``{"gap_dimensions": [...]}`` 或裸条目列表。
    返回 ``{"count", "sha256", "text"}``；文件缺失/不可解析/无缺口 → ``None``
    （缺失即"无注意力输入"臂，起草照常进行，不阻塞主链）。
    """
    if not path:
        return None
    try:
        raw = json.loads(Path(str(path)).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    items = raw.get("gap_dimensions") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return None
    lines: list[str] = []
    for item in items[:max(0, int(max_items))]:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("subtask_id") or "?")
        reason = str(item.get("reason") or "gap")
        scope = str(item.get("scope") or "none")
        files = item.get("core_files") or []
        command = str(item.get("verification") or "")[:120]
        lines.append(f"- {sid}：{reason}（scope={scope}，核心文件 {len(files)} 个）"
                     + (f"；现行验证：{command}" if command else ""))
    if not lines:
        return None
    return {"count": len(lines), "sha256": hashlib.sha256(
        json.dumps(items, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest(),
        "text": "\n".join(lines)}


def _self_check_files(files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """交付前静态自检（D1-C v0.2 工具桥的零依赖形态）：语法可编译＋测试路径约定。

    语法错误/不可编译的文件直接剔除（收集错误毒杀 pytest 的前置拦截），
    剔除记录随 draft 返回（self_check），供调用方回喂下一轮起草。
    """
    import ast
    clean: dict[str, str] = {}
    rejected: list[str] = []
    for fname, content in files.items():
        try:
            ast.parse(content)
        except SyntaxError as e:
            rejected.append(f"{fname}: SyntaxError {e.msg} (line {e.lineno})")
            continue
        clean[fname] = content
    return clean, rejected


def draft_acceptance(
    task: str,
    config: dict[str, Any],
    logger: logging.Logger,
    *,
    spec_context: str = "",
    docs_context: str = "",
    repo_hint: str = "",
    coverage_gaps: Optional[dict[str, Any]] = None,
    feedback: str = "",
) -> Optional[dict[str, Any]]:
    """调用 LLM 起草验收测试；解析/清洗失败 → None（fail-open）。

    ``coverage_gaps``（S-1）：规则扫描出的覆盖缺口清单，作为**注意力分配器**注入
    prompt——缺口维度要求给出显式可执行测试。仅建议性输入，不改变安全门与人审门。
    ``feedback``（D1-C v0.2）：上一轮门失败的证据文本（红/绿门 detail），注入
    prompt 要求本轮针对性修正；空串＝首轮无回喂。
    """
    from . import api as _api

    conf = cfg(config)
    if coverage_gaps is None:
        coverage_gaps = load_coverage_gaps(conf.get("gaps_file"),
                                           max_items=int(conf.get("gaps_max_items", 12)))
    prompt = (_DRAFT_SYSTEM
              .replace("{max_files}", str(conf["max_files"]))
              .replace("{max_commands}", str(conf["max_commands"])))
    user_parts = [f"## 任务需求\n{task}"]
    if spec_context:
        user_parts.append(f"## Task Spec（需求/验收标准）\n{spec_context}")
    if docs_context:
        user_parts.append(f"## 参考文档（架构/设计，节选）\n{docs_context}")
    if coverage_gaps and coverage_gaps.get("text"):
        user_parts.append(
            "## 规则覆盖缺口（S-1 扫描；注意力分配）\n"
            "下列维度是规则扫描判为「验收面未锚定/缺验证」的地方，请优先为其写出**显式可执行**的"
            "验收测试；缺口清单只是注意力提示，不替代需求本身：\n"
            + str(coverage_gaps["text"]))
    if feedback:
        user_parts.append(
            "## 上轮门失败证据（回喂——本轮必须针对性修正）\n"
            "上一轮生成的验收测试在外部门校验中失败，证据如下。请逐条分析失败原因"
            "（断言目标错误/遗漏 import/行为理解偏差/覆盖缺失），在本轮起草中修正；"
            "不要原样重复上一轮的文件内容：\n" + str(feedback))
    if repo_hint:
        user_parts.append(f"## 仓库上下文\n{repo_hint}")
    if feedback:
        user_parts.append(
            "## 上一轮质量反馈（请修正以下问题后重新生成）\n" + feedback)
    user_parts.append("请输出 JSON。")
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]

    role = str(conf.get("draft_role") or "planner")
    t0 = time.time()
    _cost_before = _metering_cost_total(config)
    try:
        content = _api.call_api(config, messages, logger, role=role)
    except Exception as e:  # noqa: BLE001 - fail-open：起草失败不阻塞主链
        logger.warning(f"[spec_test] 起草调用失败（降级为现状验证行为）: {type(e).__name__}: {e}")
        return None
    latency_ms = (time.time() - t0) * 1000
    _cost_after = _metering_cost_total(config)
    draft_cost = None if (_cost_before is None or _cost_after is None) else max(0.0, _cost_after - _cost_before)

    raw = _extract_json_object(content or "")
    if raw is None:
        logger.warning("[spec_test] 起草响应无法解析为 JSON，弃用草稿")
        return None

    draft = sanitize_draft(raw, config, logger)
    if draft is None:
        return None
    # D1-C v0.2 交付前静态自检：语法不可编译文件剔除（收集错误毒杀前置拦截），
    # 全灭 ⇒ fail-open 返回 None；剔除记录进 draft 供回喂。
    _files = draft.get("files")
    # D1-C v0.2 静态自检——F3 双形兼容：sanitize 后 files 保持 list 形态
    # （[{path,content}]，spec_test v1 契约），dict 形态亦兼容。
    if isinstance(_files, list) and _files:
        _d = {f.get("path") or ("file_%d" % i): (f.get("content") or "")
              for i, f in enumerate(_files) if isinstance(f, dict)}
        clean, rejected = _self_check_files(_d)
        if rejected:
            logger.warning(f"[spec_test] 静态自检剔除 {len(rejected)} 个文件: "
                           + "; ".join(rejected[:3]))
        draft["files"] = [{"path": k, "content": v} for k, v in clean.items()]
        draft["self_check"] = {"rejected": rejected}
        if not clean:
            logger.warning("[spec_test] 静态自检后无剩余测试文件，弃用草稿")
            return None
    elif isinstance(_files, dict) and _files:
        clean, rejected = _self_check_files(_files)
        if rejected:
            logger.warning(f"[spec_test] 静态自检剔除 {len(rejected)} 个文件: "
                           + "; ".join(rejected[:3]))
        draft["files"] = clean
        draft["self_check"] = {"rejected": rejected}
        if not clean:
            logger.warning("[spec_test] 静态自检后无剩余测试文件，弃用草稿")
            return None
    draft["model"] = str((config.get("plan_api") or {}).get("model") or role)
    draft["latency_ms"] = latency_ms
    # 成本口径：无 metering 通道 → None（不可得），不冒充 0
    draft["cost_usd"] = draft_cost
    draft["cost_source"] = "metering_delta" if draft_cost is not None else "unavailable"
    draft["drafted_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    # S-1 A/B 臂标记：本次起草是否带缺口输入（只有存在缺口清单时才非空）
    draft["coverage_gaps"] = ({"count": int(coverage_gaps.get("count") or 0),
                               "sha256": str(coverage_gaps.get("sha256") or "")}
                              if coverage_gaps else None)
    # D1-C v0.2 回喂审计面：本轮起草是否带门失败证据（A/B 与链路核对用）
    draft["feedback_sha256"] = (hashlib.sha256(
        feedback.encode("utf-8")).hexdigest()[:16]) if feedback else None
    logger.info(
        f"[spec_test] 验收测试草稿就绪: {len(draft['files'])} 个文件 / "
        f"{len(draft['commands'])} 条命令 / {latency_ms:.0f}ms"
    )
    return draft


def _metering_cost_total(config: Optional[dict[str, Any]]) -> Optional[float]:
    """当前 metering.jsonl 的累计成本（用于起草调用的增量成本留痕）。

    起草发生在 Plan 阶段（pipeline 未启动、无并发子任务），差分口径安全。
    无 metering 通道 → None（"不可得"，不冒充 0）；文件缺失/坏行按 0 计入累计。
    """
    path = (config or {}).get("_metering_path")
    if not path:
        return None
    total = 0.0
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    total += float(json.loads(line).get("cost_usd") or 0.0)
                except (ValueError, TypeError):
                    continue
    except OSError:
        return 0.0
    return total


def _extract_json_object(text: str) -> Optional[dict[str, Any]]:
    """从 LLM 响应提取首个 JSON 对象（容忍代码块/前后杂音）。"""
    text = (text or "").strip()
    if not text:
        return None
    m = _JSON_FENCE_RE.search(text)
    if m:
        try:
            obj = json.loads(m.group(1))
            return obj if isinstance(obj, dict) else None
        except (ValueError, TypeError):
            pass
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except (ValueError, TypeError):
                        pass
                    break
        start = text.find("{", start + 1)
    return None


# ── 冻结 / 读取 ───────────────────────────────────────────────────────

def sanitize_review(payload: Any, config: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
    """校验人审回执（CLI 编辑 / web 确认通道统一入口）。

    形态：``{"decision": "approved"|"skipped", "edits": n, "files": [{"path","content"}]}``。
    路径走白名单、内容限体量；任一非法 → None（调用方按"未人审"降级）。
    """
    if not isinstance(payload, dict):
        return None
    decision = str(payload.get("decision") or "").strip().lower()
    if decision not in ("approved", "skipped"):
        return None
    conf = cfg(config)
    out: dict[str, Any] = {
        "decision": decision,
        "edits": max(0, int(payload.get("edits") or 0)),
    }
    files_in = payload.get("files")
    if isinstance(files_in, list):
        files: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in files_in:
            if not isinstance(item, dict) or len(files) >= int(conf["max_files"]):
                continue
            rel = _safe_rel_path(str(item.get("path") or ""))
            content = item.get("content")
            if not rel or rel in seen or not isinstance(content, str) or not content.strip():
                return None
            if len(content.encode("utf-8")) > int(conf["max_file_bytes"]):
                return None
            seen.add(rel)
            files.append({"path": rel, "content": content})
        if files:
            out["files"] = files
    return out


def merge_review(
    draft: dict[str, Any], review: Optional[dict[str, Any]], logger: logging.Logger
) -> dict[str, Any]:
    """把人审回执合并进草稿（按 path 覆盖内容；回执未含的文件保持原样）。"""
    if not review or not review.get("files"):
        return draft
    by_path = {f.get("path"): f for f in (draft.get("files") or [])}
    for item in review["files"]:
        rel, content = item["path"], item["content"]
        if rel in by_path:
            by_path[rel]["content"] = content
        else:
            logger.warning(f"[spec_test] 人审回执含未知文件（忽略）: {rel}")
    return draft


def save_draft(task_dir: Path, draft: dict[str, Any], logger: logging.Logger, reason: str = "") -> None:
    """未冻结草稿留档（跳过/未人审场景），供后续 `--accept-tests` 复用与人工核查。"""
    try:
        root = acceptance_root(Path(task_dir))
        root.mkdir(parents=True, exist_ok=True)
        payload = dict(draft)
        payload["_saved_reason"] = reason
        payload["_saved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_json_atomic(root / "DRAFT.json", payload)
        logger.info(f"[spec_test] 草稿已留档: {root / 'DRAFT.json'}（{reason or '未冻结'}）")
    except Exception as e:  # noqa: BLE001 - fail-open
        logger.debug(f"[spec_test] 草稿留档失败: {e}")


def freeze(
    task_dir: Path,
    draft: dict[str, Any],
    *,
    reviewed: bool,
    source: str = "drafted",
    logger: logging.Logger,
    review_edits: int = 0,
    frozen_dir: str = "",
    review_channel: str = "",
) -> Optional[dict[str, Any]]:
    """把人审后的草稿冻结到 ``<task_dir>/acceptance/``（files/ + manifest.json）。

    留痕（事后分析追溯）：review_channel（cli|web|mcp|provided）／drafted_at／
    draft_model／draft_cost_usd／review_edits；原始草稿另存 DRAFT.json（由调用方
    在起草后立即留档），冻结件与草稿的差异即"人审编辑"事实，可算采纳率/编辑距离。
    """
    task_dir = Path(task_dir)
    root = acceptance_root(task_dir)
    files_root = root / FILES_DIRNAME
    manifest: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source": source,
        "reviewed": bool(reviewed),
        "review_edits": int(review_edits),
        "review_channel": review_channel,
        "drafted_at": str(draft.get("drafted_at") or ""),
        "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "frozen_dir": frozen_dir or str(_DEFAULTS["frozen_dir"]),
        "notes": draft.get("notes", ""),
        "draft_model": draft.get("model", ""),
        "draft_cost_usd": (None if draft.get("cost_usd") is None else float(draft["cost_usd"])),
        "draft_cost_source": draft.get("cost_source", ""),
        # S-1 A/B 臂标记：起草时是否注入了规则覆盖缺口（None＝无缺口输入臂）
        "coverage_gaps": draft.get("coverage_gaps"),
        "files": [],
        "commands": list(draft.get("commands") or []),
    }
    try:
        for item in draft.get("files") or []:
            rel = _safe_rel_path(str(item.get("path", "")))
            if not rel:
                continue
            dest = files_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = item["content"].encode("utf-8")
            dest.write_bytes(data)
            manifest["files"].append({
                "path": rel,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            })
        if not manifest["files"] or not manifest["commands"]:
            logger.warning("[spec_test] 冻结内容不完整（无文件或无命令），放弃冻结")
            return None
        root.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(manifest_path(task_dir), manifest)
        logger.info(
            f"[spec_test] 已冻结验收测试: {len(manifest['files'])} 文件 / "
            f"{len(manifest['commands'])} 命令（reviewed={manifest['reviewed']}, source={source}）"
        )
        return manifest
    except Exception as e:  # noqa: BLE001 - fail-open
        logger.warning(f"[spec_test] 冻结失败（降级为现状验证行为）: {type(e).__name__}: {e}")
        return None


def load_manifest(task_dir: Optional[Path]) -> Optional[dict[str, Any]]:
    """读取冻结 manifest；不存在/损坏 → None。"""
    if not task_dir:
        return None
    p = manifest_path(Path(task_dir))
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("files"):
        return None
    return data


def usable_manifest(task_dir: Optional[Path], config: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """取「可用于验收」的冻结件：存在 + 命令非空 + 审阅要求满足（护栏①/④）。"""
    manifest = load_manifest(task_dir)
    if not manifest or not manifest.get("commands"):
        return None
    conf = cfg(config)
    if conf.get("require_review") and not manifest.get("reviewed"):
        return None
    return manifest


def acceptance_commands(task_dir: Optional[Path], config: Optional[dict[str, Any]]) -> list[str]:
    """冻结件里的验收命令（未启用/不可用时返回空列表）。"""
    if not is_enabled(config):
        return []
    manifest = usable_manifest(task_dir, config)
    return list(manifest.get("commands") or []) if manifest else []


def task_acceptance_view(task_dir: Path) -> dict[str, Any]:
    """验收测试只读视图（web 控制台 / MCP Resource / 事后分析共用）。

    返回：meta 段 + 冻结 manifest + 文件全文 + 原始草稿（DRAFT.json）+
    人审采纳率（adoption）+ 运行结果（acceptance / acceptance_restore /
    semantic_advisory）。纯读，不做任何写操作。
    """
    task_dir = Path(task_dir)
    meta: dict[str, Any] = {}
    try:
        meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    manifest = load_manifest(task_dir)
    files: list[dict[str, Any]] = []
    if manifest:
        root = acceptance_root(task_dir) / FILES_DIRNAME
        for item in manifest.get("files") or []:
            rel = _safe_rel_path(str(item.get("path") or ""))
            if not rel:
                continue
            try:
                content = (root / rel).read_text(encoding="utf-8", errors="replace")[:20000]
            except OSError:
                content = ""
            files.append({"path": rel, "sha256": item.get("sha256", ""),
                          "bytes": item.get("bytes", 0), "content": content})
    draft = None
    draft_files: dict[str, str] = {}
    draft_path = acceptance_root(task_dir) / "DRAFT.json"
    if draft_path.exists():
        try:
            d = json.loads(draft_path.read_text(encoding="utf-8"))
            draft = {
                "reason": d.get("_saved_reason", ""),
                "saved_at": d.get("_saved_at", ""),
                "drafted_at": d.get("drafted_at", ""),
                "model": d.get("model", ""),
                "cost_usd": float(d.get("cost_usd") or 0.0),
                "commands": d.get("commands") or [],
                "files": [f.get("path") for f in (d.get("files") or []) if isinstance(f, dict)],
            }
            draft_files = {str(f.get("path")): str(f.get("content") or "")
                           for f in (d.get("files") or []) if isinstance(f, dict)}
        except (json.JSONDecodeError, OSError):
            draft = None
    # 人审编辑事实（事后分析追溯）：冻结件 vs 原始草稿逐文件对比 → 采纳率可算
    for f in files:
        d_content = draft_files.get(f["path"])
        if d_content is None:
            f["edited"] = None  # 无草稿对照（如评测口径 provided）→ 不可判
        else:
            f["edited"] = d_content != f["content"]
            f["draft_lines"] = len(d_content.splitlines())
            f["frozen_lines"] = len(f["content"].splitlines())
    judged = [f for f in files if f.get("edited") is not None]
    adoption = round(sum(0 if f["edited"] else 1 for f in judged) / len(judged), 3) if judged else None

    runtime: list[dict[str, Any]] = []
    for r in meta.get("results") or []:
        if not isinstance(r, dict):
            continue
        for vr in r.get("verification_results") or []:
            if not isinstance(vr, dict) or vr.get("type") not in (
                    "acceptance", "acceptance_restore", "semantic_advisory"):
                continue
            runtime.append({
                "subtask_id": r.get("subtask_id", ""),
                "type": vr.get("type"),
                "command": vr.get("command", ""),
                "exit_code": vr.get("exit_code"),
                "attempt": vr.get("attempt"),
                "restored": vr.get("restored"),
                "passed": vr.get("passed"),
                "reason": (vr.get("reason") or "")[:200],
            })
    return {
        "task_id": task_dir.name,
        "enabled": bool((meta.get("acceptance") or {}).get("enabled") or manifest),
        "meta": meta.get("acceptance") or {},
        "manifest": manifest,
        "files": files,
        "draft": draft,
        "adoption": adoption,
        "runtime": runtime,
    }


def freeze_from_provided(
    task_dir: Path, config: Optional[dict[str, Any]], logger: logging.Logger
) -> Optional[dict[str, Any]]:
    """护栏④（评测口径）：从任务定义提供的目录冻结验收测试（出题人≠解题人）。

    ``spec_test.provided_dir`` 指向一个含测试文件与 ``manifest.json``/``commands.json``
    （或 ``commands.txt``）的目录；本函数只做「复制 + 记录」，不调用 LLM。
    """
    conf = cfg(config)
    raw_dir = str(conf.get("provided_dir") or "").strip()
    if not raw_dir:
        return None
    src = Path(raw_dir).expanduser()
    if not src.is_dir():
        logger.warning(f"[spec_test] provided_dir 不存在: {src}")
        return None
    try:
        commands: list[str] = []
        cmd_file = src / "commands.json"
        txt_file = src / "commands.txt"
        if cmd_file.exists():
            loaded = json.loads(cmd_file.read_text(encoding="utf-8"))
            commands = [str(c) for c in (loaded or [])]
        elif txt_file.exists():
            # 注释行（# 开头）是作者书写便利，不进入验收命令集
            commands = [ln.strip() for ln in txt_file.read_text(encoding="utf-8").splitlines()
                        if ln.strip() and not ln.strip().startswith("#")]
        files: list[dict[str, str]] = []
        for p in sorted(src.rglob("*")):
            if not p.is_file() or p.name in ("manifest.json", "commands.json", "commands.txt"):
                continue
            rel = _safe_rel_path(str(p.relative_to(src)))
            if not rel:
                continue
            files.append({"path": rel, "content": p.read_text(encoding="utf-8", errors="replace")})
        draft = {"files": files, "commands": commands, "notes": "provided by task definition", "model": "provided"}
        return freeze(task_dir, draft, reviewed=True, source="task", logger=logger,
                      frozen_dir=str(conf.get("frozen_dir") or ""), review_channel="provided")
    except Exception as e:  # noqa: BLE001 - fail-open
        logger.warning(f"[spec_test] 从 provided_dir 冻结失败: {type(e).__name__}: {e}")
        return None


# ── 注入 / 重放（护栏①）───────────────────────────────────────────────

def inject_into_worktree(
    worktree: Path,
    manifest: dict[str, Any],
    task_dir: Path,
    logger: logging.Logger,
    config: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """把冻结验收测试注入 worktree 并**先行提交**进 base（worker 只读契约）。

    先行提交的意义：冻结件成为子任务 base 的一部分，worker 的 diff 只含其自身改动；
    worker 若改动测试文件，将在 verify 前被 ``restore_frozen`` 剥除并恢复冻结版。
    """
    from .utils import _format_commit

    result: dict[str, Any] = {"injected": [], "commit": "", "error": ""}
    worktree = Path(worktree)
    frozen_dir = str(manifest.get("frozen_dir") or cfg(config).get("frozen_dir") or "").strip("/")
    if not frozen_dir:
        result["error"] = "frozen_dir 为空"
        return result
    files_root = acceptance_root(Path(task_dir)) / FILES_DIRNAME
    if not files_root.exists():
        result["error"] = "冻结件缺失"
        return result
    try:
        for item in manifest.get("files") or []:
            rel = _safe_rel_path(str(item.get("path", "")))
            if not rel:
                continue
            src = files_root / rel
            if not src.exists():
                continue
            dst = worktree / frozen_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            result["injected"].append(str(Path(frozen_dir) / rel))
        if not result["injected"]:
            result["error"] = "无文件注入"
            return result
        subprocess.run(["git", "add", "-A", "--", frozen_dir], cwd=str(worktree), capture_output=True)
        commit_msg = _format_commit("冻结验收测试（只读，spec-to-test）", sub_id="acceptance", scope="acceptance")
        subject = commit_msg.splitlines()[0]
        cp = subprocess.run(["git", "commit", "-m", commit_msg], cwd=str(worktree), capture_output=True, text=True)
        # 回报「冻结提交」的 HEAD 哈希（供 executor 自提交判定排除，防空转误判 completed）：
        # 新提交 / 二次注入（nothing-to-commit，HEAD 已是冻结提交）两种情形都要报。
        hp = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(worktree), capture_output=True, text=True)
        head_hash = hp.stdout.strip() if hp.returncode == 0 else ""
        if cp.returncode != 0:
            mp = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=str(worktree), capture_output=True, text=True)
            if mp.stdout.strip() != subject:
                head_hash = ""  # HEAD 不是冻结提交（如已有 worker 提交）→ 不排除
        result["commit"] = head_hash
        logger.info(f"[spec_test] 验收测试已注入 worktree: {len(result['injected'])} 文件 → {frozen_dir}/")
    except Exception as e:  # noqa: BLE001 - fail-open
        result["error"] = f"{type(e).__name__}: {e}"
        logger.warning(f"[spec_test] 注入失败（该子任务降级为无冻结 oracle）: {result['error']}")
    return result


def restore_frozen(
    worktree: Path, manifest: dict[str, Any], task_dir: Path, logger: logging.Logger
) -> dict[str, Any]:
    """按 manifest 恢复冻结版（剥除 worker 对测试文件的改动）。幂等，可多次调用。"""
    report: dict[str, Any] = {"checked": 0, "restored": [], "missing_source": []}
    worktree = Path(worktree)
    frozen_dir = str(manifest.get("frozen_dir") or "").strip("/")
    if not frozen_dir:
        return report
    files_root = acceptance_root(Path(task_dir)) / FILES_DIRNAME
    for item in manifest.get("files") or []:
        rel = _safe_rel_path(str(item.get("path", "")))
        if not rel:
            continue
        report["checked"] += 1
        src = files_root / rel
        dst = worktree / frozen_dir / rel
        try:
            frozen_bytes = src.read_bytes()
        except OSError:
            report["missing_source"].append(rel)
            continue
        try:
            current = dst.read_bytes() if dst.exists() else None
        except OSError:
            current = None
        if current != frozen_bytes:
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(frozen_bytes)
                report["restored"].append(str(Path(frozen_dir) / rel))
            except OSError as e:
                logger.warning(f"[spec_test] 恢复冻结文件失败: {rel}: {e}")
    if report["restored"]:
        logger.warning(
            f"[spec_test] 护栏①拦截：worker 改动了冻结验收测试，已恢复 {len(report['restored'])} 个文件 "
            f"→ {', '.join(report['restored'][:5])}"
        )
    return report


def restore_for_verify(
    worktree: Optional[Path], task_dir: Optional[Path], config: Optional[dict[str, Any]], logger: logging.Logger
) -> dict[str, Any]:
    """executor 侧统一入口：未启用/无冻结件时零开销 no-op。"""
    if not is_enabled(config) or not worktree or not task_dir:
        return {}
    manifest = usable_manifest(task_dir, config)
    if not manifest:
        return {}
    return restore_frozen(Path(worktree), manifest, Path(task_dir), logger)


def runtime_manifest(
    task_dir: Optional[Path], config: Optional[dict[str, Any]]
) -> Optional[dict[str, Any]]:
    """executor 侧取冻结件（未启用/不可用时 None）。"""
    if not is_enabled(config):
        return None
    return usable_manifest(task_dir, config)


# ── 展示 / 元数据 ────────────────────────────────────────────────────

def review_text(manifest: dict[str, Any]) -> str:
    """Plan 确认门展示用摘要（文件清单 + 命令 + 内容预览）。"""
    lines = [
        f"验收测试草稿（source={manifest.get('source', 'drafted')}，reviewed={manifest.get('reviewed')}）",
        f"命令: {'; '.join(manifest.get('commands') or [])}",
    ]
    notes = (manifest.get("notes") or "").strip()
    if notes:
        lines.append(f"说明: {notes[:300]}")
    return "\n".join(lines)


def draft_files_for_display(draft: dict[str, Any], preview_lines: int = 20) -> str:
    """草稿展示（人审门用）：逐文件列出前 N 行内容。"""
    out: list[str] = []
    for item in draft.get("files") or []:
        rel = item.get("path", "?")
        body_lines = (item.get("content") or "").splitlines()
        head = body_lines[:preview_lines]
        more = "" if len(body_lines) <= preview_lines else f"\n    …（共 {len(body_lines)} 行）"
        out.append(f"  ── {rel} ──\n    " + "\n    ".join(head) + more)
    return "\n".join(out)


def meta_block(manifest: Optional[dict[str, Any]]) -> dict[str, Any]:
    """写入 meta.json 的 acceptance 段（冻结事实，不含运行态）。"""
    if not manifest:
        return {"enabled": False, "frozen": False}
    return {
        "enabled": True,
        # frozen 是消费方（web 列表标识 / eval acceptance 队列归类）的判定键：有 manifest 即 True
        "frozen": True,
        "source": manifest.get("source", ""),
        "reviewed": bool(manifest.get("reviewed")),
        "review_edits": int(manifest.get("review_edits") or 0),
        "frozen_at": manifest.get("frozen_at", ""),
        "frozen_dir": manifest.get("frozen_dir", ""),
        "files": [f.get("path") for f in manifest.get("files") or []],
        "sha256": {f.get("path"): f.get("sha256") for f in manifest.get("files") or []},
        "commands": list(manifest.get("commands") or []),
        "draft_model": manifest.get("draft_model", ""),
        "draft_cost_usd": (None if manifest.get("draft_cost_usd") is None
                           else float(manifest.get("draft_cost_usd"))),
        "draft_cost_source": manifest.get("draft_cost_source", ""),
        "drafted_at": manifest.get("drafted_at", ""),
        "review_channel": manifest.get("review_channel", ""),
    }


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def open_in_editor(path: Path, logger: logging.Logger) -> bool:
    """用 $EDITOR/$VISUAL（兜底 vi）打开文件供人审编辑。失败返回 False。"""
    import os
    import shlex

    editor = os.environ.get("AGENT_GO_EDITOR") or os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    try:
        rc = subprocess.run(shlex.split(editor) + [str(path)]).returncode
        return rc == 0
    except Exception as e:  # noqa: BLE001 - 编辑失败不影响主链（视为未修改）
        logger.warning(f"[spec_test] 打开编辑器失败: {e}")
        return False


__all__ = [
    "ACCEPTANCE_DIRNAME",
    "acceptance_commands",
    "acceptance_root",
    "cfg",
    "draft_acceptance",
    "draft_files_for_display",
    "freeze",
    "freeze_from_provided",
    "inject_into_worktree",
    "is_enabled",
    "load_manifest",
    "manifest_path",
    "merge_review",
    "meta_block",
    "open_in_editor",
    "restore_for_verify",
    "restore_frozen",
    "review_text",
    "runtime_manifest",
    "sanitize_draft",
    "sanitize_review",
    "save_draft",
    "task_acceptance_view",
    "usable_manifest",
]
