"""需求拆解服务：复杂需求 → 功能单元 → Task Spec（可选建卡）。

Web 端点（POST /api/kanban/decompose）与 CLI（agent_go kanban decompose）共用本模块，
避免两套 prompt/落盘逻辑漂移。纯服务层：不做审计、不碰 HTTP。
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

_UNIT_SYSTEM = "You are a requirements analyst. Output ONLY valid JSON array."
_SPEC_SYSTEM = "You write Task Spec documents. Output ONLY Markdown."


class RequirementDecomposeError(Exception):
    """拆解失败（输入为空、LLM 调用失败或返回不可解析）。"""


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


def _spec_prompt(unit: dict) -> str:
    return (
        "为以下功能单元生成一份 Task Spec 需求文档（Markdown，7 章节）。\n\n"
        f"功能单元: {unit.get('title')}\n目标: {unit.get('goal', '')}\n"
        f"范围提示: {unit.get('scope_hint', '')}\n类型: {unit.get('task_type', 'feature')}\n\n"
        "输出 Markdown，章节：# Task Spec: <标题>\n## §1 目标\n## §2 动机\n## §3 范围\n"
        "## §4 约束\n## §5 验收标准（可执行命令/测试）\n## §6 参考资料\n## §7 已知风险\n"
        "顶部加元数据行: task_type: <类型>"
    )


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


def _generate_spec(unit: dict, config: dict, log: logging.Logger) -> str:
    try:
        return api.call_api(config, [
            {"role": "system", "content": _SPEC_SYSTEM},
            {"role": "user", "content": _spec_prompt(unit)},
        ], log)
    except Exception as exc:  # noqa: BLE001 - 单份 Spec 失败不阻断其余单元
        log.warning("[decompose] 单元 Spec 生成失败（%s）: %s", unit.get("title"), exc)
        return f"# Task Spec: {unit.get('title')}\n\n(生成失败: {exc})\n"


def decompose_requirement(
    requirement: str,
    *,
    repo: str = "",
    stage: str = "brainstorm",
    auto_create: bool = False,
    config: Optional[dict] = None,
    logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """把复杂需求拆解为功能单元，并为每个单元生成 Task Spec。

    Args:
        requirement: 需求原文（非空）
        repo: 建卡/范围提示用的仓库路径（可空）
        stage: auto_create 时的目标看板列（brainstorm/requirements/design/implementation/operations）
        auto_create: 是否同时创建 implementation 卡片（带 spec_path）
        config: 配置覆盖（默认 load_config）；测试可注入
        logger: 日志器

    Returns:
        {"units": [...], "specs": [{"unit","spec_path"}], "cards": [{"unit","card_id","automation"} | {"unit","error"}]}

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

    specs_dir = Path(AGENT_GO_DIR) / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    specs: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []

    for index, unit in enumerate(units, 1):
        spec_md = _generate_spec(unit, config, log)
        spec_file = specs_dir / f"unit-{index}-{_slug(unit.get('title', ''), index)}.md"
        spec_file.write_text(spec_md, encoding="utf-8")
        specs.append({"unit": str(unit.get("title", "")), "spec_path": str(spec_file)})

        if not auto_create:
            continue
        try:
            card = kanban.create_card(
                title=str(unit.get("title", ""))[:80], type="implementation",
                stage=stage, repo=repo,
                description=f"【目标】{unit.get('goal', '')}\n\n【范围】{unit.get('scope_hint', '')}",
                spec_path=str(spec_file),
            )
            cards.append({"unit": str(unit.get("title", "")),
                          "card_id": card["id"], "automation": card.get("automation")})
        except Exception as exc:  # noqa: BLE001 - 单卡失败不回滚其余单元
            cards.append({"unit": str(unit.get("title", "")), "error": str(exc)[:80]})

    return {"units": units, "specs": specs, "cards": cards}
