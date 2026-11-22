"""需求拆解服务：复杂需求 → 功能单元 → Task Spec（可选建卡）。

Web 端点（POST /api/kanban/decompose）与 CLI（agent_go kanban decompose）共用本模块，
避免两套 prompt/落盘逻辑漂移。纯服务层：不做审计、不碰 HTTP。

ADR-026 §3.1（CAP-RI-1~4）落地要点：

1. **生成时注入确定性事实**（RI-REQ-001/002）：相关文件清单、测试布局、L1 门槛原文、
   canonical 章节标题。**不注入文件内容或他任务 Spec 正文**——那会重演 N5 供给反噬
   （ADR-025 §5）：把「agent 看到什么」误当「交付是否被证明」。
2. **生成后 L1 闭环**（RI-REQ-003~005）：每份 Spec 都过 `validate_spec_l1`；有 error 时
   注入结构化违规清单重生成，最多 1 次，且修复 prompt 显式禁止删减验收/范围/AC。
3. **质量分级**（RI-REQ-006/007）：`pass`/`warn` 才自动建卡；`fail`/`generated_failed`
   进 `needs_human[]`，CLI 以非 0 退出。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from . import api, kanban

logger = logging.getLogger(__name__)

_MAX_UNITS = 8

# 单次拆解最多自动修复一次（与 plan preflight 的「默认最多修订一次」同口径）。
_MAX_SPEC_REPAIRS = 1

# 注入给起草侧的相关文件条数上限（体量控制：只给清单，不给内容）。
_MAX_CONTEXT_FILES = 40

_UNIT_SYSTEM = "You are a requirements analyst. Output ONLY valid JSON array."
_SPEC_SYSTEM = "You write Task Spec documents. Output ONLY Markdown."

# L1 门槛原文（与 spec._MIN_LENGTH 保持一致；写进 prompt 让模型不必猜）。
_L1_MIN_LENGTH = {"1": 20, "2": 15, "3": 30, "5": 20}

# canonical 章节标题（取自 spec._SPEC_TEMPLATE，避免格式漂移：
# 旧 prompt 用「## §1 目标」，靠别名兜底才能解析）。
_CANONICAL_SECTIONS = (
    "## 1. 目标（做什么）*",
    "## 2. 动机（为什么）*",
    "## 3. 范围（动哪里，不动哪里）*",
    "## 4. 约束",
    "## 5. 验收标准（怎么算做完）*",
    "## 6. 参考资料",
    "## 7. 已知风险",
)

# spec_status 四级（RI-REQ-006）。
SPEC_STATUS_PASS = "pass"
SPEC_STATUS_WARN = "warn"
SPEC_STATUS_FAIL = "fail"
SPEC_STATUS_GENERATED_FAILED = "generated_failed"


class RequirementDecomposeError(Exception):
    """拆解失败（输入为空、LLM 调用失败或返回不可解析）。"""


# ─── 注入块：仓库事实 + L1 门槛（RI-REQ-001/002）─────────────────────

def _repo_context(repo: str) -> dict[str, Any]:
    """收集仓库事实：文件清单与测试布局。**只读清单，不读文件内容**。"""
    repo_path = Path(repo) if repo else None
    if repo_path is None or not repo_path.is_dir():
        return {"files": [], "test_roots": [], "test_pattern": ""}
    try:
        from .spec import _repo_file_set

        files = sorted(_repo_file_set(repo_path))
    except Exception as exc:  # noqa: BLE001 - 事实收集失败不阻断拆解
        logger.debug("[decompose] 仓库文件清单读取失败（忽略）: %s", exc)
        files = []

    test_roots = sorted({
        str(Path(f).parent) + "/" for f in files
        if Path(f).name.startswith("test_") or Path(f).name.endswith("_test.py")
    })[:5]
    pattern = "pytest <root>/test_<name>.py::test_<case>" if files else ""
    return {"files": files, "test_roots": test_roots, "test_pattern": pattern}


def _related_files(files: list[str], unit: dict, limit: int = _MAX_CONTEXT_FILES) -> list[str]:
    """按单元标题/目标关键词召回相关文件（并补上同名测试文件）。

    关键词多为中文，而仓库路径多为英文，按子串匹配常召回不到。此时**回退到全量清单
    的前 limit 个**——宁可多给清单（仍只是路径，无内容），也不要让模型失去路径依据。
    """
    keywords = [
        token for token in re.split(r"[\s/、，,。.:：()（）\-_]+",
                                    f"{unit.get('title', '')} {unit.get('goal', '')}")
        if len(token) >= 2
    ]

    scored: list[tuple[int, str]] = []
    for path in files:
        lowered = path.lower()
        score = sum(1 for kw in keywords if kw.lower() in lowered)
        if score:
            scored.append((score, path))
    scored.sort(key=lambda item: (-item[0], item[1]))
    picked = [path for _score, path in scored[:limit]]

    if not picked:
        # 关键词（多为中文）与英文路径无交集：回退全量清单，保证模型有路径依据。
        return files[:limit]

    # 补上被选中源码文件的同名测试（帮助模型写出可执行的验收命令）
    extra: list[str] = []
    for path in picked:
        stem = Path(path).stem
        if stem.startswith("test_"):
            continue
        for candidate in files:
            name = Path(candidate).name
            if name in (f"test_{stem}.py", f"{stem}_test.py") and candidate not in picked:
                extra.append(candidate)
    return (picked + extra)[:limit]


def _facts_block(unit: dict, context: dict[str, Any]) -> str:
    """构造注入块。**只含事实与格式要求，不含答案性材料**（RI-REQ-002）。"""
    files = context.get("files") or []
    related = _related_files(files, unit) if files else []
    lines = ["===== 仓库事实（只读清单，仅用于确定路径与验收命令）====="]
    if related:
        lines.append("相关文件（仓库中已存在，路径必须逐字使用）：")
        lines.extend(f"- {path}" for path in related)
    elif files:
        lines.append(f"仓库共 {len(files)} 个已跟踪文件；本单元未匹配到明显相关文件，"
                     "引用路径前必须确认其存在。")
    else:
        lines.append("未提供仓库（无法校验路径存在性）：只写你确信存在的路径，或标注「新建」。")
    roots = context.get("test_roots") or []
    if roots:
        lines.append(f"测试根目录：{', '.join(roots)}")
    if context.get("test_pattern"):
        lines.append(f"验收命令形态：{context['test_pattern']}")

    lines.append("")
    lines.append("===== L1 硬门槛（未达即被拒绝执行）=====")
    lines.append(f"§1 目标 ≥ {_L1_MIN_LENGTH['1']} 字符；§2 动机 ≥ {_L1_MIN_LENGTH['2']} 字符；"
                 f"§3 范围 ≥ {_L1_MIN_LENGTH['3']} 字符；§5 验收标准 ≥ {_L1_MIN_LENGTH['5']} 字符。")
    lines.append("§5 每条验收写成：- [ ] AC-001 <说明>：`<可执行命令>`"
                 "（命令须在安全白名单内，如 pytest/ruff/npm）。")
    lines.append("")
    lines.append("===== 章节标题（逐字使用，不要改写）=====")
    lines.extend(_CANONICAL_SECTIONS)
    return "\n".join(lines)


# ─── prompt ──────────────────────────────────────────────────────────

def _unit_prompt(requirement: str) -> str:
    return (
        "你是一个需求分析专家。把以下复杂业务需求拆解为可独立交付的功能单元。"
        "每个功能单元应是单一模块/功能点（可独立实现和验证，避免跨模块耦合）。\n\n"
        f"===== 复杂需求 =====\n{requirement}\n===== 结束 =====\n\n"
        "输出要求：只输出合法 JSON 数组（不要 markdown 包裹），每个元素一个功能单元，字段：\n"
        '{"title": "功能单元标题（动词短语）", "goal": "该单元的目标", '
        '"scope_hint": "范围提示（改什么/不动什么）", "task_type": "feature|bugfix|refactor|test|docs|infra", '
        '"priority": 1-5的数（1最高）}\n'
        "拆解为 3-8 个功能单元，按业务逻辑排序（基础/依赖先行）。"
    )


def _spec_prompt(unit: dict, context: Optional[dict[str, Any]] = None) -> str:
    parts = [
        "为以下功能单元生成一份 Task Spec 需求文档（Markdown，7 章节）。\n\n",
        f"功能单元: {unit.get('title')}\n目标: {unit.get('goal', '')}\n",
        f"范围提示: {unit.get('scope_hint', '')}\n类型: {unit.get('task_type', 'feature')}\n\n",
    ]
    if context is not None:
        parts.append(_facts_block(unit, context) + "\n\n")
    parts.append(
        "输出 Markdown：一级标题 `# Task Spec: <标题>`，随后按上面给定的章节标题逐字书写。\n"
        "顶部可加元数据行 `task_type: <类型>`。\n"
        "硬性要求：\n"
        "1. 每个必填章节不得使用占位符或空章节；内容要具体到可执行。\n"
        "2. §5 验收标准必须含至少一条 `- [ ] AC-001 ...：` 形式的可执行命令。\n"
        "3. 只引用仓库事实清单里出现的路径，或明确标注「新建」。\n"
        "4. 不得引用任何其他任务的 Spec、实现代码片段或现成解法。\n"
    )
    return "".join(parts)


def _repair_prompt(unit: dict, spec_md: str, violations: list) -> str:
    """有界修复 prompt：注入违规清单 + 显式禁止删减（RI-REQ-004）。"""
    listing = "\n".join(
        f"- [{v.check}] §{v.section or '-'}: {v.message}"
        for v in violations[:12]
    )
    return (
        "下面这份 Task Spec 未通过 L1 准入审查，请只修正列出的问题后重新输出完整文档。\n\n"
        f"===== 当前文档 =====\n{spec_md}\n===== 结束 =====\n\n"
        f"===== 未通过项 =====\n{listing}\n===== 结束 =====\n\n"
        "修正规则（必须遵守）：\n"
        "1. 只允许补充、加长、修正路径与命令；**不得删除或缩短** §5 验收标准中的任何条目，"
        "不得收窄 §3 范围，不得移除 AC 条目、REQ 编号或约束。\n"
        "2. 若某章节被判「内容过短」，请补充实质内容（说明、边界、验收方式），"
        "不要重复标题或空话。\n"
        "3. 保持章节标题逐字不变。\n"
        "4. 只输出修正后的完整 Markdown，不要解释。\n"
    )


# ─── 解析 ────────────────────────────────────────────────────────────

def _parse_units(content: str) -> list[dict]:
    """解析 LLM 返回的功能单元（容错 markdown 包裹）；失败抛 RequirementDecomposeError。"""
    text = (content or "").strip()
    match = re.search(r"\[\s*\{.*\}\s*\]", text, re.S)
    if match:
        text = match.group(0)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise RequirementDecomposeError(f"LLM 返回无法解析为功能单元 JSON: {exc}") from exc
    if isinstance(data, dict):
        data = data.get("units") or data.get("features") or [data]
    if not isinstance(data, list):
        raise RequirementDecomposeError("LLM 返回不是功能单元数组")
    units = [u for u in data if isinstance(u, dict) and u.get("title")][:_MAX_UNITS]
    if not units:
        raise RequirementDecomposeError("未拆解出功能单元")
    return units


def _slug(title: str, index: int) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")[:40]
    return slug or f"unit-{index}"


# ─── 生成 + L1 闭环（RI-REQ-003~005）─────────────────────────────────

def _generate_spec(unit: dict, config: dict, log: logging.Logger,
                   context: Optional[dict[str, Any]] = None) -> tuple[str, bool]:
    """生成一份 Spec。返回 (markdown, 是否生成成功)。"""
    try:
        text = api.call_api(config, [
            {"role": "system", "content": _SPEC_SYSTEM},
            {"role": "user", "content": _spec_prompt(unit, context)},
        ], log)
        return text, True
    except Exception as exc:  # noqa: BLE001 - 单份 Spec 失败不阻断其余单元
        log.warning("[decompose] 单元 Spec 生成失败（%s）: %s", unit.get("title"), exc)
        return f"# Task Spec: {unit.get('title')}\n\n(生成失败: {exc})\n", False


def _validate(spec_md: str, repo: str) -> tuple[list, list]:
    """对一份 Spec 文本跑 L1。返回 (errors, warnings)；不可解析时 errors 含一条。"""
    from .spec import SpecViolation, parse_spec, validate_spec_l1

    spec = parse_spec(spec_md)
    if spec is None:
        return [SpecViolation(check="required", section="",
                              message="Spec 无法解析（缺少必要章节结构）")], []
    repo_path = Path(repo) if repo else None
    violations = validate_spec_l1(spec, repo_path, anchored=(spec.spec_mode == "anchored"))
    errors = [v for v in violations if v.severity != "warning"]
    warnings = [v for v in violations if v.severity == "warning"]
    return errors, warnings


def _spec_status(errors: list, warnings: list, generated: bool) -> str:
    """四级判定（RI-REQ-006）。"""
    if not generated:
        return SPEC_STATUS_GENERATED_FAILED
    if errors:
        return SPEC_STATUS_FAIL
    return SPEC_STATUS_WARN if warnings else SPEC_STATUS_PASS


def _sections_of(spec_md: str) -> list[str]:
    """文档里出现的章节号（供修复历史记录 changed_sections）。"""
    return sorted({m.group(1) for m in re.finditer(r"^##\s+(\d)\b", spec_md, re.MULTILINE)})


def _generate_and_validate(
    unit: dict, config: dict, log: logging.Logger, repo: str,
    context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """生成 → L1 → 有界修复 → 再 L1。返回该单元的 Spec 事实。"""
    spec_md, generated = _generate_spec(unit, config, log, context)
    errors, warnings = _validate(spec_md, repo)
    history: list[dict[str, Any]] = []

    repairs = 0
    while errors and generated and repairs < _MAX_SPEC_REPAIRS:
        repairs += 1
        before_sections = _sections_of(spec_md)
        try:
            repaired = api.call_api(config, [
                {"role": "system", "content": _SPEC_SYSTEM},
                {"role": "user", "content": _repair_prompt(unit, spec_md, errors)},
            ], log)
        except Exception as exc:  # noqa: BLE001 - 修复失败保留原判
            log.warning("[decompose] 单元 Spec 修复失败（%s）: %s", unit.get("title"), exc)
            break
        history.append({
            "attempt": repairs,
            "violations": [f"{v.check}:{v.section}" for v in errors],
            "changed_sections": sorted(set(_sections_of(repaired)) ^ set(before_sections)),
        })
        spec_md = repaired
        errors, warnings = _validate(spec_md, repo)

    return {
        "spec_md": spec_md,
        "spec_status": _spec_status(errors, warnings, generated),
        "l1_violations": [
            {"check": v.check, "section": v.section, "message": v.message,
             "severity": v.severity}
            for v in (errors + warnings)
        ],
        "spec_repair_count": repairs,
        "spec_repair_history": history,
    }


# ─── 主入口 ──────────────────────────────────────────────────────────

def decompose_requirement(
    requirement: str,
    *,
    repo: str = "",
    stage: str = "brainstorm",
    auto_create: bool = False,
    config: Optional[dict] = None,
    logger: Optional[logging.Logger] = None,
    cards_factory: Optional[Any] = None,
) -> dict[str, Any]:
    """把复杂需求拆解为功能单元，并为每个单元生成（并校验、必要时修复）Task Spec。

    Args:
        requirement: 需求原文（非空）
        repo: 目标仓库路径（用于事实注入与路径校验；可空）
        stage: auto_create 时的目标看板列
        auto_create: 是否同时创建 implementation 卡片；**仅 `pass`/`warn` 会被建卡**
        config: 配置覆盖（默认 load_config）；测试可注入
        logger: 日志器
        cards_factory: 建卡函数注入（默认 `kanban.create_card`；测试可替换）

    Returns:
        {"units": [...], "specs": [{unit, spec_path, spec_status, l1_violations,
          spec_repair_count, spec_repair_history}], "cards": [...], "needs_human": [...]}

    Raises:
        RequirementDecomposeError: 需求为空、LLM 调用失败或返回不可解析
    """
    from .config import AGENT_GO_DIR, load_config

    log = logger or globals()["logger"]
    requirement = (requirement or "").strip()
    if not requirement:
        raise RequirementDecomposeError("requirement 不能为空")

    config = dict(config or load_config())
    plan_api = dict(config.get("plan_api") or {})
    # 本地模型做需求拆解是长推理任务；默认 120s 常不够，这里 ×3
    plan_api["timeout_ms"] = int(plan_api.get("timeout_ms", 120000)) * 3
    config["plan_api"] = plan_api

    try:
        content = api.call_api(config, [
            {"role": "system", "content": _UNIT_SYSTEM},
            {"role": "user", "content": _unit_prompt(requirement)},
        ], log)
    except Exception as exc:
        raise RequirementDecomposeError(f"LLM 拆解失败: {exc}") from exc

    units = _parse_units(content)
    context = _repo_context(repo)

    specs_dir = Path(AGENT_GO_DIR) / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    create_card = cards_factory or kanban.create_card

    specs: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    needs_human: list[dict[str, Any]] = []

    for index, unit in enumerate(units, 1):
        outcome = _generate_and_validate(unit, config, log, repo, context)
        spec_md = outcome["spec_md"]
        spec_file = specs_dir / f"unit-{index}-{_slug(unit.get('title', ''), index)}.md"
        spec_file.write_text(spec_md, encoding="utf-8")

        entry = {
            "unit": str(unit.get("title", "")),
            "spec_path": str(spec_file),
            "spec_status": outcome["spec_status"],
            "l1_violations": outcome["l1_violations"],
            "spec_repair_count": outcome["spec_repair_count"],
            "spec_repair_history": outcome["spec_repair_history"],
        }
        specs.append(entry)

        if outcome["spec_status"] in (SPEC_STATUS_FAIL, SPEC_STATUS_GENERATED_FAILED):
            # 不自动建卡：失败单元进人工队列（RI-REQ-007）
            needs_human.append({
                "unit": entry["unit"],
                "spec_path": entry["spec_path"],
                "spec_status": entry["spec_status"],
                "l1_violations": outcome["l1_violations"],
            })
            continue
        if not auto_create:
            continue
        try:
            card = create_card(
                title=str(unit.get("title", ""))[:80], type="implementation",
                stage=stage, repo=repo,
                description=f"【目标】{unit.get('goal', '')}\n\n【范围】{unit.get('scope_hint', '')}",
                spec_path=str(spec_file),
                spec_status=outcome["spec_status"],
            )
            cards.append({"unit": entry["unit"], "card_id": card["id"],
                          "automation": card.get("automation"),
                          "spec_status": outcome["spec_status"]})
        except Exception as exc:  # noqa: BLE001 - 单卡失败不回滚其余单元
            cards.append({"unit": entry["unit"], "error": str(exc)[:80]})

    return {"units": units, "specs": specs, "cards": cards, "needs_human": needs_human}
