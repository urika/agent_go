"""跨仓资产供给消费（I-7 asset-supply/v1 / ADR-024）。

swe-eval 按 D9 hub 文件路径约定产出三件套（本模块只读投影件）：

1. ``results/quality/wiki-export/wiki-cards.jsonl`` — 知识卡投影（出口三检后）；
2. ``results/quality/typology.json`` — 实例分型 ``typology/v1``；
3. ``meta/patterns/registry.yaml`` — 模式册 ``pattern-registry/v1``。

任务执行时渲染「供给参考」段（分型提示 / validated 过程模式 / 已过审知识卡
指针），由 executor 注入 TASK.md——solver 上下文。**不读 wiki 原始页**（治理层
裁决：原始页含 human_review=pending 未过审内容），卡正文也不进 prompt（投影行
本身只有 page/facets/source 等元数据，正文不跨仓）。

泄漏边界（契约 I-7）：投影件已过生产者出口三检（R-10 零 f2p 用例名/答案键面）；
本模块只渲染分型/计数/模式陈述/知识卡指针，不补信息；R8 禁实例捷径仍适用。

全链 fail-open：未启用 / 路径缺失 / 坏行 / registry 解析失败 / 任何异常 →
None，绝不阻断任务（I-4 同款纪律）。patterns 为 YAML，PyYAML 属 dev 依赖
（runtime 可能缺失）——缺失时跳过模式段，其余段照常渲染。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from .instance_history import derive_instance_short, resolve_instance_id

try:  # PyYAML 是 dev 依赖（runtime 可能缺失）——缺失时模式段降级跳过
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - 取决于安装环境
    yaml = None  # type: ignore[assignment]

_DEFAULTS: dict[str, Any] = {
    # 总开关（默认关；显式 config 开启，不随 spec 元数据自动启用——治理门保持显式）
    "enabled": False,
    # swe-eval 三件套绝对路径（D9 hub 文件路径约定；空 = 该段不渲染）
    "wiki_export": "",
    "typology": "",
    "patterns": "",
    # 渲染上限（体量控制）
    "max_cards": 10,
    "max_patterns": 5,
}

_MODULE_LOGGER = logging.getLogger(__name__)

# 分型标签与方向提示——镜像 swe-eval scripts/supply_router.py（TYPE_NOTES 同步点，
# 契约 I-7：type 枚举变=breaking，须双侧同步）。typology/v1 当前 A/B 两型。
_TYPE_LABELS = {
    "A": "方差稳解",
    "B": "信息响应",
    "C": "gold-restricted",
    "D": "深信息",
    "U": "未分型",
}
_TYPE_NOTES = {
    "B": "可见测试通过但验收矩阵更宽——建议先枚举输入类别并逐簇自查",
    "D": "验收含参数化行为矩阵且题面未完整定义——规格缺口型，需一致定义",
    "A": "多信息面均曾解出——常规工程流程即可覆盖",
    "C": "完整测试可见亦未解出——非信息面问题（治理线另行处理）",
    "U": "证据不足——按常规工程流程处理",
}


def cfg(config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """合并用户 config 的 asset_supply 段与缺省（惯例同 instance_history.cfg）。"""
    merged = dict(_DEFAULTS)
    section = (config or {}).get("asset_supply")
    if isinstance(section, dict):
        merged.update(section)
    return merged


def _path(value: Any) -> Optional[Path]:
    """配置路径 → Path（空值 = None）。路径由 config 显式给出，不做越界限制。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _split_facets(value: Any) -> list[str]:
    """facet 值归一：list/tuple/set 或逗号分隔字符串（兼容中英文逗号/顿号）。"""
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [x.strip() for x in re.split(r"[,，、]", value) if x.strip()]
    return []


def resolve_facets(config: Optional[dict[str, Any]], task_dir: Any = None) -> list[str]:
    """facet 绑定解析：runtime `_supply_facets` 优先，task_dir/meta.json 兜底（resume 生效）。"""
    facets = _split_facets((config or {}).get("_supply_facets"))
    if facets:
        return facets
    if task_dir is not None:
        meta_path = Path(task_dir) / "meta.json"
        try:
            if meta_path.is_file():
                meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(meta, dict):
                    facets = _split_facets(meta.get("supply_facets"))
        except (OSError, json.JSONDecodeError, ValueError):
            facets = []
    return facets


def load_wiki_cards(path: Any) -> list[dict[str, Any]]:
    """读 wiki-cards.jsonl（知识卡投影，一行一卡）。

    fail-open：路径为空 / 文件缺失 → []；坏 JSON 行与非 dict 行跳过（problems.load 同款）。
    """
    p = _path(path)
    if p is None or not p.is_file():
        return []
    cards: list[dict[str, Any]] = []
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue  # 坏行跳过，不中断
                if isinstance(row, dict):
                    cards.append(row)
    except OSError as exc:
        _MODULE_LOGGER.warning("[asset_supply] 读知识卡投影失败（忽略）: %s", exc)
        return []
    return cards


def select_cards(
    cards: list[dict[str, Any]],
    *,
    facets: Any = (),
    max_cards: Any = 10,
) -> list[dict[str, Any]]:
    """三过滤：human_review==approved ∧ stale!=True ∧ facet 匹配（声明了 facets 时）。

    facet 匹配 = 卡 facets ∩ 声明 facets 非空；未声明 facets ⇒ 不做 facet 过滤
    （与生产者 wiki_export「无 --facet = 全量投影」语义一致）。按命中数/页名排序，
    `max_cards` 封顶。
    """
    wanted = {f.lower() for f in _split_facets(facets)}
    selected: list[dict[str, Any]] = []
    for card in cards or []:
        if str(card.get("human_review") or "").strip().lower() != "approved":
            continue
        if card.get("stale") is True:
            continue
        card_facets = _split_facets(card.get("facets"))
        if wanted and not ({f.lower() for f in card_facets} & wanted):
            continue
        selected.append(card)
    if wanted:
        selected.sort(key=lambda c: (
            -len({f.lower() for f in _split_facets(c.get("facets"))} & wanted),
            str(c.get("page") or ""),
        ))
    else:
        selected.sort(key=lambda c: str(c.get("page") or ""))
    try:
        cap = max(1, int(max_cards))
    except (TypeError, ValueError):
        cap = int(_DEFAULTS["max_cards"])
    return selected[:cap]


def load_typology(path: Any) -> dict[str, Any]:
    """读 typology.json（typology/v1）。缺失/坏 JSON/非预期结构 → {}（fail-open）。"""
    p = _path(path)
    if p is None or not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("instances"), dict):
        return {}
    return data


def find_instance_info(typology: dict[str, Any], instance_id: str) -> Optional[dict[str, Any]]:
    """instance_id → typology 条目。查找序：全 ID > instance_short（I-4 镜像规则）> 唯一前缀。"""
    instances = (typology or {}).get("instances")
    if not isinstance(instances, dict):
        return None
    iid = str(instance_id or "").strip()
    if not iid:
        return None
    info = instances.get(iid)
    if isinstance(info, dict):
        return info
    short = derive_instance_short(iid)
    info = instances.get(short)
    if isinstance(info, dict):
        return info
    candidates = [k for k in instances if k and iid.startswith(str(k))]
    if len(candidates) == 1 and isinstance(instances.get(candidates[0]), dict):
        return instances[candidates[0]]
    return None


def load_patterns(path: Any) -> list[dict[str, Any]]:
    """读 pattern-registry/v1 的 validated 模式（按 id 排序）。

    PyYAML 缺失 / 文件缺失 / 解析失败 → []（fail-open；runtime 零硬依赖）。
    契约 I-7：patterns 增删属生产者内部，消费侧只按 status==validated 过滤。
    """
    p = _path(path)
    if p is None or not p.is_file() or yaml is None:
        return []
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001 — 第三方解析器异常一律 fail-open
        return []
    patterns = data.get("patterns") if isinstance(data, dict) else None
    if not isinstance(patterns, list):
        return []
    validated: list[dict[str, Any]] = []
    for pattern in patterns:
        if not isinstance(pattern, dict):
            continue
        if str(pattern.get("status") or "").strip().lower() != "validated":
            continue
        if not str(pattern.get("statement") or "").strip():
            continue
        validated.append(pattern)
    validated.sort(key=lambda p: str(p.get("id") or ""))
    return validated


def render_supply_section(
    cards: list[dict[str, Any]],
    patterns: list[dict[str, Any]],
    instance_info: Optional[dict[str, Any]],
    *,
    instance_id: str = "",
    max_patterns: Any = 5,
    total_patterns: Optional[int] = None,
    total_cards: Optional[int] = None,
) -> str:
    """渲染供给参考 Markdown（纯函数，不 IO）。无任何内容 → 空串。

    `total_patterns`/`total_cards` 为切片前完整列表长度；超过实际渲染条数
    （上限封顶）时在对应段末尾追加截断提示行（形态对齐 instance_history 历史卡）。
    """
    sections: list[str] = []

    if isinstance(instance_info, dict):
        itype = str(instance_info.get("type") or "U").strip().upper() or "U"
        label = _TYPE_LABELS.get(itype, _TYPE_LABELS["U"])
        line = f"- 实例：`{derive_instance_short(instance_id) or instance_id or '-'}`；分型：`{itype}`（{label}"
        confidence = instance_info.get("confidence")
        if confidence is not None:
            line += f"，confidence {confidence}"
        line += "）"
        episodes = instance_info.get("episodes")
        if isinstance(episodes, list):
            resolved = sum(
                1 for ev in episodes
                if isinstance(ev, dict) and ev.get("verdict") == "resolved"
            )
            line += f"；历史 episodes {len(episodes)} 次：resolved {resolved} / failed {len(episodes) - resolved}"
        sections.append(
            "### 任务分型（typology/v1）\n"
            + line
            + f"\n- 提示：{_TYPE_NOTES.get(itype, _TYPE_NOTES['U'])}"
        )

    try:
        cap = max(1, int(max_patterns))
    except (TypeError, ValueError):
        cap = int(_DEFAULTS["max_patterns"])
    pattern_lines: list[str] = []
    for pattern in (patterns or [])[:cap]:
        pid = str(pattern.get("id") or "").strip()
        statement = str(pattern.get("statement") or "").strip()
        if not statement:
            continue
        pattern_lines.append(f"- {pid}: {statement}" if pid else f"- {statement}")
    if pattern_lines:
        body = "\n".join(pattern_lines)
        if total_patterns is not None and total_patterns > len(pattern_lines):
            body += (
                f"\n- 另有 {total_patterns - len(pattern_lines)} 条 validated 模式未展示"
                "（max_patterns 上限）"
            )
        sections.append(
            "### 可复用过程模式（pattern-registry/v1，validated）\n" + body
        )

    card_lines: list[str] = []
    for card in cards or []:
        page = str(card.get("page") or "").strip()
        if not page:
            continue
        facets = " / ".join(_split_facets(card.get("facets"))) or "-"
        source = str(card.get("source") or "").strip() or "-"
        card_lines.append(f"- `{page}` — facets: {facets}；来源：{source}")
    if card_lines:
        body = "\n".join(card_lines)
        if total_cards is not None and total_cards > len(card_lines):
            body += (
                f"\n- 另有 {total_cards - len(card_lines)} 张知识卡未展示"
                "（max_cards 上限）"
            )
        sections.append(
            "### 知识卡参考（wiki-export，approved）\n" + body
        )

    if not sections:
        return ""
    head = [
        "## 供给参考（跨仓资产投影，I-7 asset-supply/v1；仅供参考）",
        "",
        "- 口径：swe-eval 投影件（知识卡 approved/非 stale/R-10 零答案键面；模式仅 validated）。",
        "  这是跨实例泛化策略参考，不是本任务答案；以仓库真实行为与验收标准为准。",
    ]
    return "\n".join(head) + "\n\n" + "\n\n".join(sections) + "\n"


def build_supply_section(
    config: Optional[dict[str, Any]],
    logger: Optional[logging.Logger] = None,
    *,
    task_dir: Any = None,
    instance_id: str = "",
) -> Optional[str]:
    """编排入口（executor 调用）：enabled + 任一投影件 + 有内容 → 供给段文本。

    任何缺位 / 异常 → None（fail-open，调用方按无供给段处理，绝不阻断任务）。
    """
    log = logger or _MODULE_LOGGER
    try:
        c = cfg(config)
        if not c["enabled"]:
            return None
        wiki_path = str(c["wiki_export"]).strip()
        typology_path = str(c["typology"]).strip()
        patterns_path = str(c["patterns"]).strip()
        if not any((wiki_path, typology_path, patterns_path)):
            return None
        if patterns_path and yaml is None:
            log.debug("[asset_supply] PyYAML 不可用——跳过模式册段（fail-open）")

        iid = str(instance_id or "").strip() or resolve_instance_id(config, task_dir)
        facets = resolve_facets(config, task_dir)
        cards = (
            select_cards(load_wiki_cards(wiki_path), facets=facets, max_cards=c["max_cards"])
            if wiki_path else []
        )
        info = find_instance_info(load_typology(typology_path), iid) if typology_path else None
        patterns = load_patterns(patterns_path) if patterns_path else []

        if not cards and not patterns and info is None:
            return None
        return render_supply_section(
            cards, patterns, info,
            instance_id=iid, max_patterns=c["max_patterns"],
            total_patterns=len(patterns), total_cards=len(cards),
        ) or None
    except Exception as exc:  # noqa: BLE001 — 供给段绝不阻断任务
        log.warning("[asset_supply] 供给段构建失败（忽略）: %s", exc)
        return None
