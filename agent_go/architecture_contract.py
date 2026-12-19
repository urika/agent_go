"""跨仓架构契约消费（archmeta `arch_contract/v1`，B 段接入）。

archmeta 以只读账本导出机器可读契约（`archmeta export --json`），其中包含：
principles / target_states / transitions / debts / building_blocks(ABB/SBB) /
assembly_rules / architecture_constraints / checklist / version / source_hash。

本模块做三件事（全链 fail-open，默认关；不改变架构决策权归属）：

1. **读取**：按 config.architecture.arch_contract_path / Task Spec 元数据
   `arch_contract:` / task meta 顺序解析 JSON；校验 `schema_version`，
   计算 pin（优先 `source_hash`，否则文件 sha256）。
2. **渲染**：把架构约束、设计准入检查单（DEG）、相关 ABB 摘要渲染成只读上下文，
   供 planner（spec_context）、架构审查（governance.architecture_review）、
   reviewer（deep review / readonly review）使用。
3. **证据/门**：产出的 `architecture_contract` 字段写入任务 meta（含
   `arch_contract_hash` / status / version / 约束 ID）；`mode=blocking` 时
   提供确定性交付门（缺契约或 review 未通过 → 阻断），默认 `advisory`。

纪律：
- 架构决策权归人/目标仓 ADR；本模块只消费只读投影，不写 archmeta，不替代 Task Spec。
- 任何缺位/坏 JSON/schema 不符/异常 → status 记录、上下文为空、绝不阻断任务。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "arch_contract_path": "",
    # advisory=只注入与记录；blocking=契约缺失/无效或架构审查未通过时交付门阻断
    "mode": "advisory",
    "require_review": False,
    "max_constraints": 20,
    "max_checklist": 12,
    "max_abb": 8,
    "max_context_chars": 6000,
}

_MODULE_LOGGER = logging.getLogger(__name__)
_SCHEMA = "arch_contract/v1"


def cfg(config: Optional[dict[str, Any]]) -> dict[str, Any]:
    """合并 config 的 architecture 段与缺省；mode 非法值 fail-safe 落 advisory。"""
    merged = dict(_DEFAULTS)
    section = (config or {}).get("architecture")
    if isinstance(section, dict):
        merged.update(section)
    mode = str(merged.get("mode") or "advisory").strip().lower()
    merged["mode"] = mode if mode in ("advisory", "blocking") else "advisory"
    return merged


def _looks_like_path(value: str) -> bool:
    raw = str(value or "").strip()
    return bool(raw) and ("/" in raw or raw.endswith(".json") or os.path.sep in raw)


def _candidate_path(raw: str, bases: list[Any]) -> Optional[Path]:
    raw = str(raw or "").strip()
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    if p.is_absolute():
        return p if p.is_file() else None
    for base in bases:
        if not base:
            continue
        cand = Path(base) / p
        if cand.is_file():
            return cand
    return None


def _meta_from_task_dir(task_dir: Any) -> dict[str, Any]:
    if task_dir is None:
        return {}
    try:
        path = Path(task_dir) / "meta.json"
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        pass
    return {}


def _resolve_raw_candidates(config: Optional[dict[str, Any]], spec_obj: Any,
                            meta: Optional[dict[str, Any]], task_dir: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    c = cfg(config)
    if str(c.get("arch_contract_path") or "").strip():
        out.append(("config", str(c["arch_contract_path"]).strip()))
    runtime = str((config or {}).get("_arch_contract_path") or "").strip()
    if runtime:
        out.append(("runtime", runtime))
    if spec_obj is not None:
        raw = str(getattr(spec_obj, "arch_contract", "") or "").strip()
        if raw:
            out.append(("spec", raw))
    if isinstance(meta, dict):
        raw = str(meta.get("arch_contract") or "").strip()
        if raw:
            out.append(("meta", raw))
        ac = meta.get("architecture_contract")
        if isinstance(ac, dict):
            raw = str(ac.get("arch_contract_path") or ac.get("arch_contract") or "").strip()
            if raw:
                out.append(("meta", raw))
    if not (isinstance(meta, dict) and meta):
        m = _meta_from_task_dir(task_dir)
        if m:
            out.extend(_resolve_raw_candidates(config, None, m, None)[:1])
    return out


def resolve_contract(
    config: Optional[dict[str, Any]],
    *,
    spec_obj: Any = None,
    spec_path: Any = None,
    task_dir: Any = None,
    meta: Optional[dict[str, Any]] = None,
    repo: Any = None,
) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    """解析并加载架构契约。返回 (contract_dict|None, info_dict)。

    info_dict 可直接持久化为 meta.architecture_contract（不含完整契约正文）。
    任何失败都不抛异常（fail-open）；status ∈ disabled/not_configured/missing/
    invalid/id_only/ok。
    """
    c = cfg(config)
    info: dict[str, Any] = {
        "enabled": bool(c.get("enabled")),
        "mode": c["mode"],
        "require_review": bool(c.get("require_review")),
        "status": "disabled",
        "arch_contract_path": "",
        "arch_contract_id": "",
        "arch_contract_hash": "",
        "arch_contract_version": "",
        "arch_contract_file_sha256": "",
        "constraint_ids": [],
        "checklist_ids": [],
        "abb_ids": [],
        "error": "",
    }
    if not c.get("enabled"):
        return None, info

    bases: list[Any] = []
    if spec_path:
        bases.append(Path(str(spec_path)).resolve().parent)
    if spec_obj is not None and getattr(spec_obj, "source_path", None):
        bases.append(Path(str(spec_obj.source_path)).resolve().parent)
    if repo:
        bases.append(Path(str(repo)))
    bases.append(Path.cwd())

    candidates = _resolve_raw_candidates(config, spec_obj, meta, task_dir)
    if not candidates:
        info["status"] = "not_configured"
        return None, info

    resolved: Optional[Path] = None
    chosen_raw = ""
    for source, raw in candidates:
        chosen_raw = raw
        found = _candidate_path(raw, bases)
        if found is not None:
            resolved = found
            break
        if source in ("config", "runtime"):
            # 显式配置优先且不因缺失静默回退；仍记录为 missing
            info["status"] = "missing"
            info["arch_contract_path"] = raw
            info["error"] = "arch_contract 文件不存在: %s" % raw
            return None, info
        if _looks_like_path(raw):
            info["status"] = "missing"
        else:
            info["status"] = "id_only"
        info["arch_contract_id"] = raw if not _looks_like_path(raw) else ""

    if resolved is None:
        if info["status"] == "disabled":
            info["status"] = "not_configured"
        if not info["error"] and chosen_raw:
            info["error"] = "未能定位架构契约: %s" % chosen_raw
        return None, info

    try:
        raw_bytes = resolved.read_bytes()
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        info["status"] = "invalid"
        info["arch_contract_path"] = str(resolved)
        info["error"] = "arch_contract JSON 解析失败: %s" % str(exc)[:200]
        return None, info

    if not isinstance(data, dict) or data.get("schema_version") != _SCHEMA:
        info["status"] = "invalid"
        info["arch_contract_path"] = str(resolved)
        info["error"] = "schema_version 不是 %s" % _SCHEMA
        return None, info

    file_sha = hashlib.sha256(raw_bytes).hexdigest()
    source_hash = str(data.get("source_hash") or "").strip()
    constraints = data.get("architecture_constraints") or []
    checklist = data.get("checklist") or []
    abb = ((data.get("building_blocks") or {}).get("abb")
           if isinstance(data.get("building_blocks"), dict) else []) or []

    def _ids(items: Any) -> list[str]:
        out: list[str] = []
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and str(item.get("id") or "").strip():
                out.append(str(item["id"]).strip())
            elif isinstance(item, str) and item.strip():
                out.append(item.strip())
        return out

    info.update({
        "status": "ok",
        "arch_contract_path": str(resolved),
        "arch_contract_id": info.get("arch_contract_id", ""),
        "arch_contract_hash": source_hash or file_sha,
        "arch_contract_version": str(data.get("version") or ""),
        "arch_contract_file_sha256": file_sha,
        "constraint_ids": _ids(constraints),
        "checklist_ids": _ids(checklist),
        "abb_ids": _ids(abb),
        "error": "",
    })
    return data, info


def _truncate(text: str, limit: int) -> str:
    text = str(text or "").strip()
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _relevant_abb(data: dict[str, Any], text: str, max_items: int) -> list[dict[str, Any]]:
    blocks_raw = data.get("building_blocks")
    blocks = blocks_raw if isinstance(blocks_raw, dict) else {}
    abb_raw = blocks.get("abb")
    abb = abb_raw if isinstance(abb_raw, list) else []
    abb = [x for x in abb if isinstance(x, dict)]
    if not abb:
        return []
    tokens = set(re.findall(r"[A-Za-z0-9_.\-]{3,}|[\u4e00-\u9fff]{2,}", (text or "").lower()))
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, item in enumerate(abb):
        hay = " ".join(str(item.get(k) or "") for k in
                       ("id", "name", "contract_anchor", "consumers", "notes")).lower()
        score = sum(1 for tok in tokens if tok in hay)
        scored.append((score, idx, item))
    scored.sort(key=lambda x: (-x[0], x[1]))
    top = [item for score, _idx, item in scored if score > 0][:max_items]
    return top or abb[:max_items]


def render_context(
    data: dict[str, Any],
    info: dict[str, Any],
    *,
    section: str = "plan",
    task_text: str = "",
    subtasks: Any = None,
    max_constraints: int = 20,
    max_checklist: int = 12,
    max_abb: int = 8,
    max_chars: int = 6000,
) -> str:
    """把架构契约渲染为只读 Markdown 约束段（纯函数，不 IO）。"""
    if not isinstance(data, dict):
        return ""
    heading = "## 架构契约约束（arch_contract/v1，只读参考）"
    note = ("这些约束来自 archmeta 的只读架构投影，不替代 Task Spec / 目标仓 ADR；"
            "架构决策权归人/目标仓，冲突时以 Task Spec 与已批准 ADR 为准。")
    if section == "review":
        heading = "## 架构契约约束（arch_contract/v1，审查参考）"
        note = ("以下是只读架构约束与设计准入检查单，请逐条对照；不替代 Task Spec / "
                "目标仓 ADR，架构决策权归人/目标仓。")

    lines = [heading, ""]
    meta_bits = []
    if info.get("arch_contract_path"):
        meta_bits.append("contract: `%s`" % info["arch_contract_path"])
    if info.get("arch_contract_version"):
        meta_bits.append("version: %s" % info["arch_contract_version"])
    if info.get("arch_contract_hash"):
        meta_bits.append("hash: %s" % info["arch_contract_hash"][:24])
    if meta_bits:
        lines.append("- " + "；".join(meta_bits))
    lines.append("- " + note)
    lines.append("")

    constraints = data.get("architecture_constraints") or []
    if isinstance(constraints, list) and constraints:
        lines.append("### 架构约束（architecture_constraints）")
        shown = 0
        for item in constraints:
            if shown >= max(0, int(max_constraints)):
                break
            if isinstance(item, dict):
                cid = str(item.get("id") or "").strip()
                level = str(item.get("level") or "").strip()
                statement = str(item.get("statement") or item.get("text") or "").strip()
                if not statement:
                    continue
                prefix = "[%s%s]" % (cid or "ARCH", (" " + level) if level else "")
                lines.append("- %s %s" % (prefix, _truncate(statement, 240)))
            elif isinstance(item, str) and item.strip():
                lines.append("- " + _truncate(item, 240))
            else:
                continue
            shown += 1
        if shown:
            lines.append("")

    checklist = data.get("checklist") or []
    if isinstance(checklist, list) and checklist:
        lines.append("### 设计准入检查单（DEG）")
        shown = 0
        for item in checklist:
            if shown >= max(0, int(max_checklist)):
                break
            if not isinstance(item, dict):
                continue
            gid = str(item.get("id") or "").strip()
            level = str(item.get("level") or "").strip()
            text = str(item.get("item") or item.get("text") or "").strip()
            if not gid and not text:
                continue
            anchor = str(item.get("anchor") or "").strip()
            line = "- %s%s %s" % (gid or "DEG", (" [%s]" % level) if level else "",
                                  _truncate(text, 220))
            if anchor:
                line += "（锚点：%s）" % _truncate(anchor, 100)
            lines.append(line)
            shown += 1
        if shown:
            lines.append("")

    task_text = str(task_text or "")
    if isinstance(subtasks, list):
        task_text += "\n" + "\n".join(
            "%s %s" % (x.get("title", ""), x.get("description", ""))
            for x in subtasks if isinstance(x, dict)
        )
    abb = _relevant_abb(data, task_text, max(0, int(max_abb)))
    if abb:
        lines.append("### 相关构建块摘要（ABB/SBB）")
        for item in abb:
            aid = str(item.get("id") or "").strip()
            name = _truncate(str(item.get("name") or "").strip(), 80)
            contract = _truncate(str(item.get("contract_anchor") or "").strip(), 80)
            maturity = _truncate(str(item.get("maturity") or "").strip(), 30)
            bits = [b for b in (name, ("契约 " + contract) if contract else "",
                                maturity) if b]
            lines.append("- %s %s" % (aid or "ABB", "；".join(bits)))
        lines.append("")

    text = "\n".join(lines).rstrip() + "\n"
    cap = int(max_chars) if str(max_chars).isdigit() else 6000
    if cap > 0 and len(text) > cap:
        text = text[: max(0, cap - 20)].rstrip() + "\n...（架构契约上下文已截断）\n"
    return text


def build_context(
    config: Optional[dict[str, Any]],
    *,
    spec_obj: Any = None,
    spec_path: Any = None,
    task_dir: Any = None,
    meta: Optional[dict[str, Any]] = None,
    repo: Any = None,
    section: str = "plan",
    task_text: str = "",
    subtasks: Any = None,
    contract: Optional[dict[str, Any]] = None,
    info: Optional[dict[str, Any]] = None,
) -> str:
    """编排入口：enabled + 契约可读 → 只读架构约束上下文；否则空串（fail-open）。"""
    try:
        c = cfg(config)
        if not c.get("enabled"):
            return ""
        if contract is None or info is None:
            contract, info = resolve_contract(
                config, spec_obj=spec_obj, spec_path=spec_path,
                task_dir=task_dir, meta=meta, repo=repo)
        if not isinstance(contract, dict) or not isinstance(info, dict):
            return ""
        if info.get("status") != "ok":
            return ""
        return render_context(
            contract, info, section=section, task_text=task_text, subtasks=subtasks,
            max_constraints=c["max_constraints"], max_checklist=c["max_checklist"],
            max_abb=c["max_abb"], max_chars=c["max_context_chars"],
        )
    except Exception as exc:  # noqa: BLE001 — 架构契约绝不阻断任务
        _MODULE_LOGGER.warning("[architecture_contract] 构建架构上下文失败（忽略）: %s", exc)
        return ""


def build_meta(
    config: Optional[dict[str, Any]],
    *,
    spec_obj: Any = None,
    spec_path: Any = None,
    task_dir: Any = None,
    meta: Optional[dict[str, Any]] = None,
    repo: Any = None,
) -> dict[str, Any]:
    """返回写入任务 meta 的 architecture_contract 摘要（fail-open）。"""
    try:
        _data, info = resolve_contract(
            config, spec_obj=spec_obj, spec_path=spec_path,
            task_dir=task_dir, meta=meta, repo=repo)
        return info
    except Exception as exc:  # noqa: BLE001
        _MODULE_LOGGER.warning("[architecture_contract] 构建 meta 失败（忽略）: %s", exc)
        return {
            "enabled": bool(cfg(config).get("enabled")),
            "mode": cfg(config).get("mode", "advisory"),
            "require_review": bool(cfg(config).get("require_review")),
            "status": "error",
            "error": str(exc)[:200],
        }


def attach_review_metadata(review: Optional[dict[str, Any]], info: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """把契约 hash / 约束来源 / 偏差字段附加到 architecture_review 结果。"""
    if not isinstance(review, dict):
        return review
    if isinstance(info, dict):
        review.setdefault("arch_contract_hash", info.get("arch_contract_hash", ""))
        review.setdefault("arch_contract_path", info.get("arch_contract_path", ""))
        review.setdefault("arch_contract_version", info.get("arch_contract_version", ""))
        review.setdefault("constraint_sources", list(info.get("constraint_ids") or []))
    review.setdefault("deviations", list(review.get("deviations") or []))
    return review


def architecture_gate(meta: Optional[dict[str, Any]]) -> tuple[bool, list[str]]:
    """确定性架构门（仅 mode=blocking 生效）。

    advisory：永远放行。blocking：契约不可用、require_review 未获 approved、
    或 review 给出 rejected/changes_requested 时阻断。
    """
    ac = (meta or {}).get("architecture_contract")
    if not isinstance(ac, dict) or not ac.get("enabled"):
        return True, []
    if str(ac.get("mode") or "advisory").strip().lower() != "blocking":
        return True, []
    reasons: list[str] = []
    if ac.get("status") != "ok":
        reasons.append("architecture_contract_unavailable")
    review = (meta or {}).get("architecture_review")
    if ac.get("require_review"):
        if not isinstance(review, dict) or review.get("decision") != "approved":
            reasons.append("architecture_review_not_approved")
    if isinstance(review, dict) and review.get("decision") in ("rejected", "changes_requested"):
        reasons.append("architecture_review_rejected")
    return (not reasons), reasons
