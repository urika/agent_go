"""Task Spec 解析与准入审查（S11-P0）。

Task Spec 是 agent_go 的结构化输入契约（SDD 的工程实现）。一个 Markdown 文件，
按 7 个章节组织，被解析后注入 Plan prompt 的不同位置。

章节规范（带 * 为 L1 硬门禁必填）：
    ## 1. 目标（做什么）          *
    ## 2. 动机（为什么）          *
    ## 3. 范围（动哪里，不动哪里）  *
    ## 4. 约束
    ## 5. 验收标准（怎么算做完）    *
    ## 6. 参考资料
    ## 7. 已知风险

L1 准入审查（确定性检查，0 误判）：
    硬门禁（error，阻断执行）：
        1. 必填章节完整性（§1/§2/§3/§5 必须存在且非空）
        2. 文件路径有效性（Spec 引用的路径在 repo 中存在，或最近似匹配）
        3. 验证命令白名单（Spec 中的验证命令遵循 SAFE_VERIFICATION_PREFIXES）
        4. 章节长度下限（防敷衍：「修 bug」之类过短目标）
    软警告（warning，提示不阻断）：
        5. §5 验收标准锚定粒度（至少一条 function/file 级锚定命令，A2）
        6. §5 验收标准带稳定 AC ID（REQ/AC 追踪链条源头）

L1 通过后返回结构化 TaskSpec，由 generate_plan 注入 prompt。
"""

import ast
import hashlib
import re
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .utils import SAFE_VERIFICATION_PREFIXES, classify_verification_scope

__all__ = [
    "TaskSpec",
    "SpecViolation",
    "StepConflict",
    "parse_spec",
    "validate_spec_l1",
    "render_spec_template",
    "extract_file_paths",
    "detect_step_conflicts",
    # Spec-Anchored L3（第一刀）
    "SpecSnapshotError",
    "resolve_spec_mode",
    "parse_ac_declarations",
    "write_spec_snapshot",
    "canonical_snapshot_relpath",
    "load_spec_snapshot",
    "parse_scope_declaration",
    "find_scope_violations",
]

logger = logging.getLogger(__name__)

# 7 个章节的匹配模式：## N. 名称（容许中英文标点、可选星号标记）
# 章节以「## 」开头的标题行界定，内容延续到下一个「## 」标题或文件末尾。
_SECTION_KEYS = {
    "goal": "1",
    "motivation": "2",
    "scope": "3",
    "constraint": "4",
    "acceptance": "5",
    "reference": "6",
    "risk": "7",
}

# 每个章节可接受的中英文标题别名
_SECTION_ALIASES = {
    "1": ["目标", "goal", "做什么"],
    "2": ["动机", "motivation", "为什么", "背景", "why"],
    "3": ["范围", "scope", "动哪里"],
    "4": ["约束", "constraint", "设计约束"],
    "5": ["验收", "acceptance", "验收标准", "怎么算做完", "完成标准"],
    "6": ["参考", "reference", "参考资料", "references"],
    "7": ["风险", "risk", "已知风险"],
}

# L1 必填章节
_REQUIRED_SECTIONS = ["1", "2", "3", "5"]

# 章节长度下限（字符数，去空白后）
_MIN_LENGTH = {
    "1": 20,  # 目标
    "2": 15,  # 动机
    "3": 30,  # 范围
    "5": 20,  # 验收标准
}


@dataclass
class TaskSpec:
    """解析后的 Task Spec。"""

    title: str = ""
    # 7 章节内容（原始 Markdown 文本，已 strip）
    goal: str = ""           # §1 目标 *
    motivation: str = ""     # §2 动机 *
    scope: str = ""          # §3 范围 * （含「需要改动」和「明确不动」）
    constraint: str = ""     # §4 约束
    acceptance: str = ""     # §5 验收标准 *
    reference: str = ""      # §6 参考资料
    risk: str = ""           # §7 已知风险
    source_path: Optional[Path] = None
    # CR-G3：任务类型（security/bugfix/refactor/test/docs/...），从 spec 顶部
    # `task_type: xxx` 元数据行解析。非空时作为任务级 task_type 默认，优先于
    # role_skill_map 关键词检测，并经 worker_models_by_type[type] 覆盖难度路由。
    task_type: str = ""
    # CR-TD：任务级成本预算（USD），从 spec 顶部 `budget: X.XX` 元数据行解析。
    # 非空时注入该任务的 cost_control.max_budget_usd（L3 上限），覆盖 config 默认。
    budget: Optional[float] = None
    # L5 TDD（2026-10-31）：`acceptance_tests: <目录|文件>` 元数据行——**人写**
    # 验收测试的落点（相对 spec 文件目录；绝对路径亦可）。非空 ⇒ cli 自动
    # 启用 spec_test 并设 provided_dir：冻结 → 注入 worker 工作树（只读可见）
    # → 实现驱动（红→绿）。这是 TDD 的产品形态（测试由需求方提供，非隐藏答案键）。
    acceptance_tests: str = ""
    # FR-A11（I-4，2026-10-31）：`instance_id: <swe-eval 实例 ID>` 元数据行——把本
    # 任务绑定到 swe-eval 评测实例。非空 ⇒ cli 自动启用 instance_history：任务执行
    # 时读 results/instance-archive/{instance_short}.jsonl（D9 hub 文件路径约定，
    # 绝对路径由 config.instance_history.archive_dir 提供）注入实例历史卡。
    instance_id: str = ""
    # I-7（asset-supply/v1，2026-11-15）：`supply_facets: 安全, owasp-...` 元数据行——
    # 声明本任务关注的领域/框架 facet。config.asset_supply.enabled=true 时按此过滤
    # 知识卡投影（跨仓缓存件由 config.asset_supply.* 提供路径）；空 = 不做 facet 过滤。
    supply_facets: str = ""
    # Spec-Anchored L3（2026-11-20）：顶部 `spec_mode: anchored|off` 声明。空 = 未指定
    # （按 off 处理）。CLI `--spec-mode` 覆盖此值；`--force` 一律 off。见需求 v1.4 §3.1。
    spec_mode: str = ""
    # I-8/B 段（2026-12-17）：archmeta 架构契约元数据（sdd_pack --emit-metadata 产物）。
    # 只读参考；未知/缺失时保持空、不阻断。`arch_contract` 可指向 arch_contract/v1
    # JSON 文件（相对 spec 目录/仓根）或契约 ID；`req_anchor` 为 REQ/AC 追踪链源头。
    design_ref: str = ""
    arch_contract: str = ""
    req_anchor: str = ""

    @property
    def is_complete(self) -> bool:
        """L1 必填章节是否都非空。"""
        return all(getattr(self, k) for k in ("goal", "motivation", "scope", "acceptance"))


@dataclass
class SpecViolation:
    """L1 硬门禁的单项违规。"""

    check: str          # 检查项标识：required / path / whitelist / length / anchoring / ac_id
    section: str        # 相关章节号（如 "1"）或 ""
    message: str        # 人可读说明
    suggestion: str = ""  # 修复建议（如最近似文件名）
    severity: str = "error"  # error = 阻断执行；warning = 提示但不阻断


# ─── 解析 ────────────────────────────────────────────────────────────

def _split_sections(text: str) -> dict[str, str]:
    """把 Markdown 按「## 」二级标题切成 {章节号: 内容}。

    容错：标题行可能是「## 1. 目标」「## 1 目标」「## 目标」「## 1.目标」。
    通过遍历别名表把标题映射回章节号 1-7。
    """
    lines = text.splitlines()
    sections: dict[str, list[str]] = {}
    current_key: Optional[str] = None
    title_line = ""

    for line in lines:
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            heading = m.group(1).strip().lower()
            current_key = _match_section_key(heading)
            if current_key:
                sections.setdefault(current_key, [])
                # 标题行本身不纳入内容
                continue
            # 不是已知章节标题 → 当作正文归入当前章节（容错）
            if current_key:
                sections[current_key].append(line)
        else:
            # 一级标题 # Title 作为整个 Spec 的 title
            tm = re.match(r"^#\s+(.+?)\s*$", line)
            if tm and current_key is None:
                title_line = tm.group(1).strip()
                continue
            if current_key:
                sections[current_key].append(line)

    result = {k: "\n".join(v).strip() for k, v in sections.items()}
    result["__title__"] = title_line
    return result


def _match_section_key(heading: str) -> Optional[str]:
    """把标题文本映射回章节号 1-7。先匹配数字前缀，再匹配别名。"""
    # 「1.」「1、」「1 」等数字前缀
    num_m = re.match(r"^(\d)\s*[.、:：\s]?\s*(.*)$", heading)
    if num_m:
        num = num_m.group(1)
        if num in _SECTION_ALIASES:
            return num
    # 别名匹配
    for num, aliases in _SECTION_ALIASES.items():
        for alias in aliases:
            if alias in heading:
                return num
    return None


def parse_spec(text_or_path) -> Optional[TaskSpec]:
    """解析 Task Spec 文本或文件路径，返回 TaskSpec。

    Args:
        text_or_path: str（Markdown 文本）或 Path/str 路径（读取文件）

    Returns:
        TaskSpec，或 None（文件不存在/读取失败）
    """
    source_path = None
    if isinstance(text_or_path, Path):
        source_path = text_or_path
        if not text_or_path.exists():
            logger.warning("Spec 文件不存在: %s", text_or_path)
            return None
        text = text_or_path.read_text(encoding="utf-8", errors="replace")
    elif isinstance(text_or_path, str) and (
        "\n" not in text_or_path and len(text_or_path) < 500 and "/" in text_or_path or text_or_path.endswith(".md")
    ):
        # 看起来像路径（短、含 / 或 .md 后缀、无换行）
        p = Path(text_or_path)
        if p.exists():
            source_path = p
            text = p.read_text(encoding="utf-8", errors="replace")
        else:
            text = text_or_path
    else:
        text = str(text_or_path)

    sections = _split_sections(text)
    title = sections.pop("__title__", "")

    # CR-G3：解析顶部元数据行 `task_type: xxx`（任务类型，优先于关键词检测）。
    # 不尾锚 `$`：允许行内注释（task_type: security  # ...）；占位行 `task_type:  # 可选`
    # 因 # 非字首而自然不匹配 → task_type 保持空（交关键词检测）。
    _tt_match = re.search(r"^task_type:\s*([A-Za-z_][\w-]*)", text, re.MULTILINE)
    task_type = _tt_match.group(1).lower() if _tt_match else ""
    # CR-TD：解析顶部元数据行 `budget: X.XX`（任务级成本预算 USD）。仅数字；占位/注释行不匹配。
    _budget_match = re.search(r"^budget:\s*(\d+(?:\.\d+)?)", text, re.MULTILINE)
    budget = float(_budget_match.group(1)) if _budget_match else None
    # L5 TDD（2026-10-31）：解析顶部元数据行 `acceptance_tests: <路径>`——人写验收
    # 测试目录/文件（相对 spec 文件目录）。取整行后剥行内注释（`\s+#`）再判空：
    # 占位行（`acceptance_tests:` 后空或仅注释）⇒ 保持空（不启用 TDD 管线）。
    # 刻意不用 `[^#\n]` 类字符类——`\s*` 会回溯出让位符匹配空白，把 `#` 吃进值
    # （2026-10-31 首版实测 bug：`acceptance_tests:  # 注释` 解析出 `' #'`）。
    _at_match = re.search(r"^acceptance_tests:[ \t]*([^\n]*)", text, re.MULTILINE)
    acceptance_tests = ""
    if _at_match:
        _at_raw = re.split(r"\s+#", _at_match.group(1).strip(), maxsplit=1)[0].strip()
        if _at_raw and not _at_raw.startswith("#"):
            acceptance_tests = _at_raw
    # FR-A11：解析顶部元数据行 `instance_id: <swe-eval 实例 ID>`（实例历史卡绑定）。
    # 同 acceptance_tests 的剥注释纪律：占位行（空或仅注释）⇒ 保持空（不启用历史卡）。
    _iid_match = re.search(r"^instance_id:[ \t]*([^\n]*)", text, re.MULTILINE)
    instance_id = ""
    if _iid_match:
        _iid_raw = re.split(r"\s+#", _iid_match.group(1).strip(), maxsplit=1)[0].strip()
        if _iid_raw and not _iid_raw.startswith("#"):
            instance_id = _iid_raw
    # I-7（asset-supply/v1）：解析顶部元数据行 `supply_facets: <facet 列表>`——
    # 同剥注释纪律；占位行/仅注释 ⇒ 空（不做 facet 过滤）。
    _sf_match = re.search(r"^supply_facets:[ \t]*([^\n]*)", text, re.MULTILINE)
    supply_facets = ""
    if _sf_match:
        _sf_raw = re.split(r"\s+#", _sf_match.group(1).strip(), maxsplit=1)[0].strip()
        if _sf_raw and not _sf_raw.startswith("#"):
            supply_facets = _sf_raw
    # Spec-Anchored L3：解析顶部 `spec_mode: anchored|off`（独立一行）。只认这两个值；
    # 其他取值/占位行一律按「未指定」处理（→ off），避免把拼写错误静默升为锚定。
    _sm_match = re.search(r"^spec_mode:[ \t]*([^\n]*)", text, re.MULTILINE)
    spec_mode = ""
    if _sm_match:
        _sm_raw = re.split(r"\s+#", _sm_match.group(1).strip(), maxsplit=1)[0].strip().lower()
        if _sm_raw in ("anchored", "off"):
            spec_mode = _sm_raw
    # I-8/B 段：架构契约元数据（同剥注释纪律；占位行/仅注释 ⇒ 空）。
    def _meta_value(field: str) -> str:
        m = re.search(r"^%s:[ \t]*([^\n]*)" % re.escape(field), text, re.MULTILINE)
        if not m:
            return ""
        raw = re.split(r"\s+#", m.group(1).strip(), maxsplit=1)[0].strip()
        return raw if raw and not raw.startswith("#") else ""

    design_ref = _meta_value("design_ref")
    arch_contract = _meta_value("arch_contract")
    req_anchor = _meta_value("req_anchor")

    spec = TaskSpec(
        title=title,
        goal=sections.get("1", ""),
        motivation=sections.get("2", ""),
        scope=sections.get("3", ""),
        constraint=sections.get("4", ""),
        acceptance=sections.get("5", ""),
        reference=sections.get("6", ""),
        risk=sections.get("7", ""),
        source_path=source_path,
        task_type=task_type,
        budget=budget,
        acceptance_tests=acceptance_tests,
        instance_id=instance_id,
        supply_facets=supply_facets,
        spec_mode=spec_mode,
        design_ref=design_ref,
        arch_contract=arch_contract,
        req_anchor=req_anchor,
    )
    return spec


# ─── 文件路径提取 ─────────────────────────────────────────────────────

# 反引号或引号包裹的路径，或常见代码路径模式（src/...、tests/...）
_PATH_PATTERN = re.compile(
    r"`([^`]+\.\w+)`"              # `path/to/file.py`
    r"|(?<![\w/])(\.?[\w\-./]*?/[\w\-./]+\.\w{1,6})(?![\w])"  # 含 / 的文件路径
)


def extract_file_paths(text: str) -> list[str]:
    """从文本中提取看起来像文件路径的字符串（去重，保序）。"""
    found: list[str] = []
    seen: set[str] = set()
    for m in _PATH_PATTERN.finditer(text):
        path = (m.group(1) or m.group(2) or "").strip().strip("`").strip("'").strip('"')
        # 过滤明显不是路径的（无扩展名或太短）
        if not path or "." not in path or len(path) < 3:
            continue
        # 排除 URL 和绝对路径：相对文件路径不以 / 开头，且不含 URL scheme
        if path.startswith("/") or "://" in path or "@" in path:
            continue
        # 排除 URL 的一部分：检查匹配位置前后的窗口是否含 URL scheme
        window = text[max(0, m.start() - 10):m.start() + 5]
        if "://" in window:
            continue
        if path not in seen:
            seen.add(path)
            found.append(path)
    return found


_DO_NOT_TOUCH_MARK = re.compile(
    r"(?:明确|禁止|请勿|不要|不可)?\s*(?:不动的区域|不动|不改动|禁止修改|不可修改|不修改)"
)

# 新建文件标记：§3 中标记为"新建/新增/待创建/to be created"的路径不要求已存在于 git ls-files
_NEW_FILE_MARK = re.compile(
    r"(?:新建|新增|待创建|to.be.created|new.file)", re.IGNORECASE
)


def extract_new_files(scope_text: str) -> set[str]:
    """提取标记为「新建」的路径——这些路径不要求已存在于 git ls-files。

    用法：在 §3 范围中，将新建文件路径放在含"新建"标记的行内，如：
      - `tests/test_new_feature.py`（新建）
    本函数逐行匹配：行含 NEW_FILE_MARK 且行内有路径 → 该行所有路径豁免存在性检查。
    """
    text = scope_text or ""
    exempt: set[str] = set()
    for line in text.splitlines():
        if _NEW_FILE_MARK.search(line):
            for path in extract_file_paths(line):
                exempt.add(path)
    return exempt


def extract_do_not_touch(scope_text: str) -> list[str]:
    """从 §3 范围文本的「明确不动的区域」小节提取禁止改动文件路径（确定性，零 LLM）。

    §3 范围含两个子小节：需要改动 / 明确不动。「明确不动」通常放在末尾，
    本函数截取「不动」标记之后的文本并提取文件路径，作为 spec 级 do-not-touch
    硬约束，供 plan 预检（spec_do_not_touch_violation）与执行期校验消费。
    """
    text = scope_text or ""
    m = _DO_NOT_TOUCH_MARK.search(text)
    if not m:
        return []
    return extract_file_paths(text[m.start():])


def _verification_text(value) -> str:
    """把 step.verification 归一化为文本（支持 str / list[str]）。"""
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return str(value or "")


def map_acceptance_to_steps(acceptance_text: str, steps: list[dict]) -> list[str]:
    """硬映射（确定性，零 LLM）：按 §5 验收标准的 AC ID + 反引号验证命令，
    回填 steps 的 acceptance_criteria_ids。返回未匹配的 AC ID 列表。

    设计依据（spec-closed-loop-design.md §4.2 映射分两层）：
    planner 软映射不可靠（漏标 ID——冒烟实证：deepseek planner 对 3 条 AC 全部漏标），
    硬映射用「AC 行的反引号命令 ⊆ step.verification」确定性匹配兜底。

    匹配规则：AC 行内每条反引号命令，若出现在某 step 的 verification 中 → 该 AC 归属该 step。
    无验证命令的 AC（纯人工检查项）无法确定性匹配 → 留在返回的 unmapped。
    """
    unmapped: list[str] = []
    ac_cmds: dict[str, list[str]] = {}
    for line in (acceptance_text or "").splitlines():
        _id_m = _AC_ID.search(line)
        if not _id_m:
            continue
        _num = _id_m.group(1) or _id_m.group(2) or ""
        ac_id = f"AC-{int(_num):03d}" if _num.isdigit() else f"AC-{_num}"
        cmds = _CMD_INLINE.findall(line)
        ac_cmds[ac_id] = cmds
        if not cmds:
            unmapped.append(ac_id)
            continue
        matched = False
        for st in steps:
            ver = _verification_text(st.get("verification"))
            if any(c in ver for c in cmds):
                ids = st.setdefault("acceptance_criteria_ids", [])
                if ac_id not in ids:
                    ids.append(ac_id)
                matched = True
        if not matched:
            unmapped.append(ac_id)
    # 兜底归属：未匹配的 AC 归给「验证为空的 step」（如 docs 任务的轻验证步骤，
    # planner 未写 verification——冒烟实证：deepseek planner 对 docs 任务产出空验证 []）。
    # 同时把 AC 的验证命令填入该 step 的 verification（否则 traceability 的
    # verification_coverage=0 会持续标记「验证覆盖不完整」）。
    if unmapped:
        empty_verification_steps = [st for st in steps
                                    if not _verification_text(st.get("verification")).strip()]
        if empty_verification_steps:
            _fill_cmds = [c for ac in unmapped for c in ac_cmds.get(ac, [])]
            for st in empty_verification_steps:
                ids = st.setdefault("acceptance_criteria_ids", [])
                for ac_id in unmapped:
                    if ac_id not in ids:
                        ids.append(ac_id)
                if _fill_cmds:
                    st["verification"] = _fill_cmds
            unmapped = []
    return unmapped


def _repo_file_set(repo: Optional[Path]) -> set[str]:
    """获取 repo 中已跟踪的文件集合（git ls-files），用于路径校验。"""
    if repo is None or not repo.exists():
        return set()
    try:
        if (repo / ".git").exists():
            r = subprocess.run(
                ["git", "ls-files"], cwd=str(repo),
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0:
                return {f.strip() for f in r.stdout.splitlines() if f.strip()}
        return set()
    except (FileNotFoundError, subprocess.SubprocessError) as e:
        logger.debug("git ls-files 失败: %s", e)
        return set()


def _fuzzy_match(path: str, file_set: set[str]) -> Optional[str]:
    """路径不在 file_set 中时，找最近似的一个（文件名匹配）。"""
    if not file_set:
        return None
    basename = Path(path).name
    if not basename:
        return None
    # 精确文件名匹配
    candidates = [f for f in file_set if Path(f).name == basename]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        # 取路径最相似的
        return min(candidates, key=lambda f: _edit_distance(path, f))
    # 包含文件名的
    contains = [f for f in file_set if basename in f]
    if contains:
        return min(contains, key=lambda f: _edit_distance(path, f))
    # 编辑距离回退：在 basename 级别找最近的（如 usr.py → user.py）
    same_ext = [f for f in file_set if Path(f).suffix == Path(basename).suffix]
    pool = same_ext or list(file_set)
    best = None
    best_d = None
    for f in pool:
        d = _edit_distance(basename, Path(f).name)
        # 阈值：编辑距离不超过 basename 长度的 40%（避免无关匹配）
        if d <= max(2, len(basename) * 0.4):
            if best_d is None or d < best_d:
                best_d, best = d, f
    return best


def _edit_distance(a: str, b: str) -> int:
    """简单 Levenshtein 距离（路径较短，O(n*m) 可接受）。"""
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(
                prev[j] + 1,
                cur[j - 1] + 1,
                prev[j - 1] + (0 if ca == cb else 1),
            ))
        prev = cur
    return prev[-1]


# ─── 验证命令白名单检查 ───────────────────────────────────────────────

# 验证命令的常见出现形式：代码块里的 shell 命令、行内的反引号命令
_CMD_BLOCK = re.compile(r"```(?:bash|shell|sh)?\s*\n(.*?)```", re.DOTALL)
_CMD_INLINE = re.compile(r"`((?:python3?|pytest|npm|yarn|cargo|go|make|ruby|rspec|rubocop)\s[^`]+)`")

# 稳定验收 ID（AC-xxx / ac-xxx），与 governance.py 的 _AC_ID 前缀约定一致
_AC_ID = re.compile(r"\b(?:AC-(\w+)|ac[-_]?(\w+))\b")


def _extract_verification_commands(text: str) -> list[str]:
    """从验收标准/约束文本中提取候选验证命令。"""
    cmds: list[str] = []
    for block in _CMD_BLOCK.findall(text):
        for line in block.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                cmds.append(line)
    cmds.extend(_CMD_INLINE.findall(text))
    return cmds


def extract_verification_scopes(text: str) -> dict:
    """A2 函数级验收契约：提取验收文本中的验证命令并按锚定粒度分类。

    返回:
        {
            "commands": [...],                          # 提取到的验证命令
            "scopes": {cmd: scope},                     # 每条命令的粒度（function/file/suite/static/none）
            "has_function_level": bool,                # 是否存在 function 级锚定
            "has_anchored": bool,                       # 是否存在 function 或 file 级锚定
        }

    供 Spec 验收契约评估：验收标准若只给出整仓/整目录测试（suite 级），
    「局部测试通过 ≠ 功能接入真实执行路径」的风险高；应至少有一条 function/file 级
    锚定命令（如 `pytest tests/test_x.py::test_add` / `-k add`）。
    """
    commands = _extract_verification_commands(text)
    scopes = {cmd: classify_verification_scope(cmd) for cmd in commands}
    scope_values = set(scopes.values())
    return {
        "commands": commands,
        "scopes": scopes,
        "has_function_level": "function" in scope_values,
        "has_anchored": bool(scope_values & {"function", "file"}),
    }


def _cmd_matches_whitelist(cmd: str) -> bool:
    """检查单条命令是否匹配安全白名单前缀。"""
    cmd = cmd.strip()
    if not cmd:
        return True
    # 去掉前导 env 赋值（如 FOO=bar python ...）
    cmd = re.sub(r"^[A-Z_][A-Z0-9_]*=\S+\s+", "", cmd)
    for prefix in SAFE_VERIFICATION_PREFIXES:
        if cmd == prefix or cmd.startswith(prefix + " "):
            return True
    return False


# ─── L1 硬门禁 ────────────────────────────────────────────────────────

def validate_spec_l1(
    spec: TaskSpec,
    repo: Optional[Path] = None,
    anchored: bool = False,
) -> list[SpecViolation]:
    """L1 硬门禁：4 项确定性检查。返回违规列表（空列表 = 通过）。

    Args:
        spec: 解析后的 TaskSpec
        repo: 仓库路径（用于文件路径校验；None 时跳过路径检查）
        anchored: 是否为 Spec-Anchored 任务。True 时追加 AC 行语法（§3.2）与
            §3 范围声明（§3.9）的确定性检查；False 时行为与历史版本逐字一致。

    Returns:
        SpecViolation 列表。空列表表示全部通过。
    """
    violations: list[SpecViolation] = []

    # 检查 1：必填章节完整性
    section_values = {
        "1": spec.goal, "2": spec.motivation, "3": spec.scope, "5": spec.acceptance,
    }
    section_names = {"1": "目标", "2": "动机", "3": "范围", "5": "验收标准"}
    for num, val in section_values.items():
        if not val.strip():
            violations.append(SpecViolation(
                check="required",
                section=num,
                message=f"必填章节缺失或为空：§{num} {section_names[num]}",
            ))

    # 检查 2：章节长度下限（仅对已填的必填章节检查，避免与检查 1 重复报错）
    field_map = {"1": spec.goal, "2": spec.motivation, "3": spec.scope, "5": spec.acceptance}
    for num, val in field_map.items():
        if val.strip() and len(val.strip()) < _MIN_LENGTH[num]:
            violations.append(SpecViolation(
                check="length",
                section=num,
                message=f"§{num} {section_names[num]} 内容过短（{len(val.strip())} < {_MIN_LENGTH[num]} 字符），疑似敷衍",
            ))

    # 检查 3：文件路径有效性（§3 范围 + §4 约束中引用的路径）
    # 标记为「新建」的路径豁免存在性检查（greenfield 场景——新文件尚不存在是合法的）
    if repo is not None:
        file_set = _repo_file_set(repo)
        if file_set:
            scope_text = f"{spec.scope}\n{spec.constraint}"
            new_files = extract_new_files(scope_text)
            for path in extract_file_paths(scope_text):
                if path not in file_set and path not in new_files:
                    suggestion = _fuzzy_match(path, file_set) or ""
                    violations.append(SpecViolation(
                        check="path",
                        section="3",
                        message=f"Spec 引用的文件路径在仓库中不存在：{path}",
                        suggestion=f"最接近的匹配：{suggestion}" if suggestion else "请确认路径或仓库范围（新建文件请加「新建」标记）",
                    ))

    # 检查 4：验证命令白名单（§5 验收标准 + §4 约束中的命令）
    cmd_text = f"{spec.acceptance}\n{spec.constraint}"
    for cmd in _extract_verification_commands(cmd_text):
        if not _cmd_matches_whitelist(cmd):
            violations.append(SpecViolation(
                check="whitelist",
                section="5",
                message=f"验证命令不在安全白名单内：{cmd}",
                suggestion=f"允许的前缀包括：{', '.join(SAFE_VERIFICATION_PREFIXES[:8])}{' ...' if len(SAFE_VERIFICATION_PREFIXES) > 8 else ''}",
            ))

    # 检查 5（warning）：§5 验收标准锚定粒度（A2 函数级验收契约）
    # 「整仓/整目录测试通过 ≠ 目标函数被覆盖」，应至少一条 function/file 级锚定命令。
    scopes = extract_verification_scopes(spec.acceptance)
    if scopes.get("commands") and not scopes.get("has_anchored"):
        violations.append(SpecViolation(
            check="anchoring",
            section="5",
            message="验收标准只有 suite 级验证命令（整仓/整目录），局部测试通过≠目标函数被覆盖",
            suggestion="建议至少一条 function/file 级锚定命令（如 `pytest tests/test_x.py::test_add` 或 `-k add`）",
            severity="warning",
        ))

    # 检查 6（warning）：§5 验收标准带稳定 AC ID（REQ/AC 追踪链条源头）
    if spec.acceptance.strip() and not _AC_ID.search(spec.acceptance):
        violations.append(SpecViolation(
            check="ac_id",
            section="5",
            message="验收标准未标注 AC-xxx ID，将无法追踪 requirement → 验收 → 交付",
            suggestion="建议格式：- [ ] AC-001 登录返回 JWT：`pytest tests/test_login.py::test_login`",
            severity="warning",
        ))

    # 检查 7-8（仅锚定任务）：AC 行语法 + §3 范围声明。非锚定任务不执行，
    # 保证 REQ-002（无 Spec/非锚定交付语义与现网一致）。
    if anchored:
        _, ac_errors = parse_ac_declarations(spec.acceptance)
        violations.extend(ac_errors)
        scope_decl = parse_scope_declaration(spec.scope)
        if not scope_decl["in_scope"] and not scope_decl["errors"]:
            violations.append(SpecViolation(
                check="scope_decl",
                section="3",
                message="锚定任务的 §3 缺少可解析的 in-scope 声明",
                suggestion="例：in-scope: `agent_go/spec.py` / in-scope: `tests/`（目录以 / 结尾）",
            ))
        for err in scope_decl["errors"]:
            violations.append(SpecViolation(
                check="scope_decl",
                section="3",
                message=f"§3 范围声明非法：{err}",
                suggestion="路径须为仓库相对路径，不接受绝对路径、`.`/`..` 段、glob 或空路径",
            ))

    return violations


# ─── Spec 模板生成 ────────────────────────────────────────────────────

_SPEC_TEMPLATE = """# Task Spec: <任务名称>

> 生成于 {timestamp} | 仓库: {repo}
> agent_go 输入契约（SDD）。带 * 的章节为必填（L1 准入审查）。

task_type:  # 可选。任务类型，优先于关键词检测，经 worker_models_by_type[type] 覆盖难度路由。
            # 常用值：security / bugfix / refactor / test / docs；留空 = 关键词自动检测。
budget:     # 可选。任务级成本预算（USD），如 0.30；注入 cost_control.max_budget_usd（L3 上限），
            # 覆盖 config 默认。留空 = 用 config / CLI --budget 值。
acceptance_tests:  # 可选。**人写验收测试**目录（相对本 spec 文件，或绝对路径）。
                   # 非空 ⇒ 自动启用 TDD（L5）：测试冻结后注入 worker 工作树（只读可见），
                   # worker 实现至测试全绿即完成（红→绿驱动）。目录内需含测试文件，
                   # 可选 commands.json / commands.txt 声明验收命令；缺注释命令会被忽略。
                   # 留空 = 不启用（行为同现状）。
instance_id:  # 可选。绑定 swe-eval 评测实例 ID（跨仓契约 I-4，instance_event/v1）。
              # 非空 ⇒ 自动启用实例历史卡：任务执行时读 swe-eval instance-archive
              # 同实例档案（须在 config.instance_history.archive_dir 配置其
              # results/instance-archive 绝对路径），把跨批评测判定/计数注入 TASK.md
              # （L0 级结果，无解法内容）。留空 = 不注入（行为同现状）。
supply_facets:  # 可选。领域/框架 facet（逗号分隔，如：安全, owasp-agentic-2026）。
                # 跨仓契约 I-7（asset-supply/v1）：config.asset_supply.enabled=true 时
                # 按此过滤 swe-eval 知识卡投影（approved ∧ 非 stale ∧ facet 匹配），
                # 分型/模式/卡指针注入 TASK.md。留空 = 不做 facet 过滤（仍走 approved 门）。
                # 默认关：须在 config.asset_supply 配置三件套路径并显式启用。
design_ref:  # 可选。archmeta 设计件引用（sdd_pack --emit-metadata 产物；只读元数据）。
arch_contract:  # 可选。arch_contract/v1 JSON 路径（相对 spec 目录/仓根）或契约 ID。
                # config.architecture.enabled=true 时读取并注入架构约束/检查单/ABB；
                # 默认关 fail-open。
req_anchor:  # 可选。REQ/AC 追踪链源头（如 S-23；sdd_pack --req 产物）。

## 1. 目标（做什么）*

<一段话描述这个任务要达成的最终效果。若可拆分，为每条需求标注稳定 ID（REQ-xxx），
供追踪 requirement → 验收 → 交付。例：REQ-001 支持 JWT 登录>

## 2. 动机（为什么）*

<为什么要做。关联 Issue / PRD 章节在此引用。>

## 3. 范围（动哪里，不动哪里）*

### 需要改动的文件/模块
{scope_change_hint}

### 明确不动的区域
<- 明确列出禁止改动的模块，阻止 Planner 猜测 ->

## 4. 约束

<技术约束、设计约束、兼容性要求。如：迁移必须可回滚、不新增依赖、保持某 API 签名不变。>

## 5. 验收标准（怎么算做完）*

<可自动化判定的验收条件，每条带稳定 ID（AC-xxx）并尽量写成可锚定的验证命令（函数/文件级）。
例：
- [ ] AC-001 登录返回 JWT：`pytest tests/test_login.py::test_login`
- [ ] AC-002 新字段默认值为 False：`pytest tests/test_config.py::test_default_false`
提示：AC ID 用于追踪「每条验收是否被测试覆盖」，缺 ID 无法回溯。>

## 6. 参考资料

<设计文档链接、类似实现的 commit hash、相关 Issue 编号。>

## 7. 已知风险

<用户已知的风险点。如：大表迁移锁表、兼容性问题。Planner 会在分解时考虑。>
"""


def render_spec_template(repo: Optional[Path] = None) -> str:
    """生成空白 Task Spec 模板。

    如果提供 repo，预填「需要改动」区域的模块/文件列表提示。
    """
    from datetime import datetime
    timestamp = datetime.now().strftime("%Y-%m-%d")
    repo_str = str(repo) if repo else "<repo-path>"

    if repo is not None and repo.exists():
        try:
            if (repo / ".git").exists():
                r = subprocess.run(
                    ["git", "ls-files"], cwd=str(repo),
                    capture_output=True, text=True, timeout=5,
                )
                files = [f for f in r.stdout.splitlines() if f.strip()][:30] if r.returncode == 0 else []
            else:
                files = []
            if files:
                # 按顶层目录分组，取最常见的前几个
                top_dirs: dict[str, int] = {}
                for f in files:
                    top = f.split("/")[0] if "/" in f else "."
                    top_dirs[top] = top_dirs.get(top, 0) + 1
                dirs_sorted = sorted(top_dirs.items(), key=lambda x: -x[1])[:8]
                hint_lines = ["# 仓库主要目录（参考，按需修改）："]
                for d, n in dirs_sorted:
                    hint_lines.append(f"#   {d}/  ({n} 文件)")
                hint_lines.append("# ")
                hint_lines.append("<- 在此列出本次需要改动的具体文件，如：src/models/user.py ->")
                scope_hint = "\n".join(hint_lines)
            else:
                scope_hint = "<- 在此列出本次需要改动的文件 ->"
        except (FileNotFoundError, subprocess.SubprocessError):
            scope_hint = "<- 在此列出本次需要改动的文件 ->"
    else:
        scope_hint = "<- 在此列出本次需要改动的文件 ->"

    # 直接使用 _SPEC_TEMPLATE（错别字已在模板中修正）
    return _SPEC_TEMPLATE.format(timestamp=timestamp, repo=repo_str, scope_change_hint=scope_hint)


# ─── L1.5 AST 冲突检测（S11 L1.5，学术驱动） ─────────────────────────

# 需要符号级冲突检测的文件扩展名
_PY_EXT = {".py", ".pyi"}


@dataclass
class StepConflict:
    """L1.5 检测到的多 step 冲突。"""

    file: str              # 冲突文件
    steps: list            # 涉及冲突的 step id 列表
    symbols: list          # 同名符号列表（符号级冲突时非空；文件级为空）
    severity: str          # "symbol"（高置信）/ "file"（低置信，需注意）
    message: str           # 人可读说明


def _extract_top_level_symbols(file_path: Path) -> set[str]:
    """用 ast 提取一个 Python 文件的顶层符号（函数/类/模块级赋值名）。

    纯静态，零 LLM。解析失败返回空集（非 Python 或不解析）。
    """
    if file_path.suffix not in _PY_EXT or not file_path.exists():
        return set()
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except (SyntaxError, UnicodeDecodeError):
        return set()
    symbols: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    symbols.add(t.id)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            if isinstance(node.target, ast.Name):
                symbols.add(node.target.id)
    return symbols


def _step_text(step: dict) -> str:
    """step 的检索文本（title + description + agent_prompt）。"""
    parts = []
    for k in ("title", "description", "agent_prompt"):
        v = step.get(k)
        if isinstance(v, str):
            parts.append(v)
    return " ".join(parts)


def detect_step_conflicts(steps: list, repo: Path) -> list[StepConflict]:
    """检测 Plan steps 之间的文件/符号冲突（L1.5）。

    论文 arXiv:2603.24284（The Specification Gap）证明：多 Agent 协调失败
    的主要来源是「同一文件/同一符号被独立修改」。本函数用 AST 纯静态检测
    （零 LLM 成本），在 Plan 确认后、执行前拦截。

    检测逻辑：
      1. 按 step 的 files 分组，找出被 ≥2 个 step 修改的文件
      2. 对冲突文件，用 ast 提取其顶层符号，检查各 step 文本是否引用同名符号
         - 引用同一符号 → severity="symbol"（高置信冲突，几乎必然集成失败）
         - 仅同文件不同符号 → severity="file"（低置信，可能可并行）

    Args:
        steps: Plan 的 steps 列表（每个含 id/files/title/description/agent_prompt）
        repo: 仓库路径（解析文件路径用）

    Returns:
        StepConflict 列表。空列表 = 无冲突。
    """
    conflicts: list[StepConflict] = []

    # 1. 文件 → step 映射
    file_steps: dict[str, list] = {}
    for step in steps:
        files = step.get("files") or []
        if isinstance(files, str):
            files = [files]
        for f in files:
            if not isinstance(f, str) or not f:
                continue
            # 规范化：去掉前导 ./（仅当确以 ./ 开头，避免误伤绝对路径的 /）
            norm = f[2:] if f.startswith("./") else f
            if Path(norm).is_absolute():
                norm = "/".join(Path(norm).parts[-3:])  # 取尾部 3 段，尽力匹配
            file_steps.setdefault(norm, []).append(step)

    # 2. 找被 ≥2 个 step 修改的文件
    repo_path = Path(repo) if repo else None
    for file, steps_on_file in file_steps.items():
        if len(steps_on_file) < 2:
            continue
        # 文件级冲突（低置信，先用文件级兜底）
        file_abs = repo_path / file if repo_path else None
        symbols = _extract_top_level_symbols(file_abs) if file_abs else set()

        # 3. 符号级：检查各 step 文本是否引用同一符号
        matched_symbols: list = []
        if symbols:
            symbol_mentions: dict[str, list] = {}
            for step in steps_on_file:
                text = _step_text(step)
                for sym in symbols:
                    # 用单词边界匹配，避免 "verify" 匹配到 "verified" 的误报
                    if re.search(rf"\b{re.escape(sym)}\b", text):
                        symbol_mentions.setdefault(sym, []).append(step.get("id"))
            for sym, step_ids in symbol_mentions.items():
                if len(step_ids) >= 2:
                    matched_symbols.append(sym)

        if matched_symbols:
            # 符号级冲突：只列出真正引用冲突符号的 step
            conflict_steps = sorted({
                sid
                for sym in matched_symbols
                for sid in symbol_mentions.get(sym, [])
            })
            conflicts.append(StepConflict(
                file=file,
                steps=conflict_steps,
                symbols=matched_symbols,
                severity="symbol",
                message=(f"符号级冲突：多个 step 修改 {file} 的同一符号 "
                         f"{', '.join(matched_symbols)}。这些修改必然相互覆盖，"
                         f"建议合并为同一 step 或通过依赖顺序执行。"),
            ))
        else:
            conflicts.append(StepConflict(
                file=file,
                steps=[s.get("id") for s in steps_on_file],
                symbols=[],
                severity="file",
                message=(f"文件级冲突：多个 step（{'/'.join(str(s.get('id')) for s in steps_on_file)}）"
                         f"修改同一文件 {file}。若改动区域不重叠可并行，"
                         f"否则建议合并或调整依赖。"),
            ))

    return conflicts


# ─── Spec-Anchored L3（第一刀） ────────────────────────────────────────
#
# 需求基线：docs/design/spec-anchored-requirements-20261119.md v1.4
# 本段只实现第一刀（§7）：模式解析、AC 行语法、不可变快照、§3 范围声明。
# 交付门（finalize_delivery / 逐 AC 证据 / 偏差决议 / 范围 diff）属第二刀，
# 受 ADR-025 门禁，不在本模块实现。

_SPEC_MODE_ANCHORED = "anchored"
_SPEC_MODE_OFF = "off"

SNAPSHOT_DIR = "spec_snapshots"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class SpecSnapshotError(Exception):
    """锚定任务无法建立可信快照（写入失败或同哈希内容冲突）。"""


def resolve_spec_mode(
    cli_mode: Optional[str] = None,
    front_matter_mode: Optional[str] = None,
    force: bool = False,
) -> str:
    """唯一模式解析函数（REQ-003）：CLI 覆盖规格头；都未指定或 --force 则为 off。

    `spec validate` 与 `run --spec` 必须调用同一函数，避免两处判定漂移。
    只有返回值恰为 "anchored" 的任务才进入规格门。
    """
    if force:
        return _SPEC_MODE_OFF
    for raw in (cli_mode, front_matter_mode):
        value = (raw or "").strip().lower()
        if value == _SPEC_MODE_ANCHORED:
            return _SPEC_MODE_ANCHORED
        if value == _SPEC_MODE_OFF:
            return _SPEC_MODE_OFF
    return _SPEC_MODE_OFF


# ── AC 行语法（§3.2 / REQ-004） ──────────────────────────────────────

_AC_LINE_RE = re.compile(r"^[-*]\s*\[[ xX]\]\s*AC-(\d+)\s+(.*)$")
# 绑定只认冒号后的那一段（§3.2）。同时接受半角 `:` 与全角 `：`——仓库既有
# 模板与 L1 提示均用全角，仅认半角会让按官方模板写出的规格无法锚定。
_AC_BINDING_RE = re.compile(r"[:：]\s*(?:`([^`]+)`|(human-check))\s*$")


def parse_ac_declarations(acceptance_text: str) -> tuple[list[dict], list[SpecViolation]]:
    """解析 §5 的逐 AC 声明，返回 (declarations, errors)。

    语法（只认冒号后的那一段为绑定）：
        - [ ] AC-001 <说明>: `<command>`
        - [ ] AC-001 <说明>: human-check

    确定性规则：
      - ID 在本规格内唯一；重复、缺失（验收行没有 AC ID）均为 error。
      - 说明里出现 "human-check" 但行尾无绑定，为 error（AC-006）。
      - 一条 AC 的命令不会绑定到另一条（逐行独立解析）。
      - 命令必须通过安全白名单；suite 级命令只给 warning，不代替逐 AC 绑定。
    """
    declarations: list[dict] = []
    errors: list[SpecViolation] = []
    seen: set[str] = set()

    for raw_line in (acceptance_text or "").splitlines():
        line = raw_line.rstrip()
        if not line.lstrip().startswith(("- [", "* [")):
            continue
        m = _AC_LINE_RE.match(line.strip())
        ac_id = ""
        rest = ""
        if m:
            ac_id = f"AC-{int(m.group(1)):03d}"
            rest = m.group(2)
        else:
            # 验收行存在但没有稳定 AC ID —— 无法逐 AC 绑定证明。
            if "AC-" not in line:
                errors.append(SpecViolation(
                    check="ac_grammar",
                    section="5",
                    message=f"锚定任务的验收行缺少 AC-<digits> ID：{line.strip()}",
                    suggestion="改成：- [ ] AC-001 <说明>: `<command>` 或 `human-check`",
                ))
                continue

        binding = _AC_BINDING_RE.search(rest)
        if not binding:
            if "human-check" in rest:
                message = f"{ac_id} 的说明中出现 human-check，但行尾没有绑定（不会被当作人工验收）"
            else:
                message = f"{ac_id} 缺少绑定（行尾须为 `command` 或 human-check）"
            errors.append(SpecViolation(
                check="ac_grammar",
                section="5",
                message=message,
                suggestion="绑定只认冒号后的那一段，且必须位于行尾",
            ))
            continue

        if ac_id in seen:
            errors.append(SpecViolation(
                check="ac_grammar",
                section="5",
                message=f"AC ID 重复：{ac_id}（ID 必须在本规格内唯一）",
            ))
            continue
        seen.add(ac_id)

        command = binding.group(1)
        if binding.group(2):
            declarations.append({"ac_id": ac_id, "method": "human-check", "command": None})
            continue

        command = (command or "").strip()
        declarations.append({"ac_id": ac_id, "method": "command", "command": command})
        if not _cmd_matches_whitelist(command):
            errors.append(SpecViolation(
                check="ac_grammar",
                section="5",
                message=f"{ac_id} 的命令不在安全白名单内：{command}",
            ))
        elif classify_verification_scope(command) == "suite":
            errors.append(SpecViolation(
                check="ac_grammar",
                section="5",
                message=f"{ac_id} 只有 suite 级命令（整仓/整目录），不能代替逐 AC 绑定：{command}",
                suggestion="补 function/file 级锚定命令，如 `pytest tests/test_x.py::test_case`",
                severity="warning",
            ))

    return declarations, errors


# ── 不可变快照（§3.3 / REQ-005、REQ-019） ─────────────────────────────

def spec_bytes_hash(data: bytes) -> str:
    """快照哈希 = 原始字节的 sha256（不做空白规范化、不改行尾）。"""
    return hashlib.sha256(data).hexdigest()


def canonical_snapshot_relpath(spec_hash: str) -> str:
    """按哈希构造权威快照的相对任务目录路径：spec_snapshots/<hash>.md。"""
    if not isinstance(spec_hash, str) or not _HEX64_RE.match(spec_hash):
        raise ValueError(f"spec_hash 必须是 64 位小写十六进制: {spec_hash!r}")
    return f"{SNAPSHOT_DIR}/{spec_hash}.md"


def write_spec_snapshot(task_dir: Path, data: bytes) -> tuple[str, str]:
    """把规格原始字节写入不可变快照，返回 (hash, 规范相对路径)。

    同哈希文件已存在时不得改写：内容一致视为幂等命中；内容不一致说明快照被
    篡改或发生哈希冲突，抛 SpecSnapshotError 而不是覆盖历史字节。
    """
    spec_hash = spec_bytes_hash(data)
    relpath = canonical_snapshot_relpath(spec_hash)
    dest = Path(task_dir) / relpath
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if spec_bytes_hash(dest.read_bytes()) != spec_hash:
            raise SpecSnapshotError(f"快照已存在但字节不同，拒绝改写: {relpath}")
        return spec_hash, relpath
    dest.write_bytes(data)
    if spec_bytes_hash(dest.read_bytes()) != spec_hash:
        raise SpecSnapshotError(f"快照读回哈希不一致: {relpath}")
    return spec_hash, relpath


def _has_symlink_component(task_dir: Path, relpath: str) -> bool:
    """检查相对路径中是否有任一段是符号链接（不跟随、不信任）。"""
    current = Path(task_dir)
    for part in relpath.split("/"):
        current = current / part
        if current.is_symlink():
            return True
    return False


def load_spec_snapshot(task_dir: Path, meta: dict) -> dict:
    """按 meta 指针读取权威快照，返回 {"ok", "data", "relpath", "reason"}。

    校验顺序（任一不符即 ok=False，且绝不跟随任意路径/符号链接）：
      1. meta.spec_hash 是 64 位小写十六进制；
      2. meta.spec_snapshot 与按哈希构造的规范相对路径逐字相等；
      3. 路径各段无符号链接；
      4. 读回字节的哈希等于 meta.spec_hash。

    注意：本函数只提供第一刀的事实读取；是否阻断交付由第二刀的规格门决定。
    """
    meta = meta or {}
    spec_hash = meta.get("spec_hash") or ""
    pointer = meta.get("spec_snapshot") or ""
    result: dict[str, Any] = {"ok": False, "data": None, "relpath": "", "reason": ""}

    if not _HEX64_RE.match(spec_hash):
        result["reason"] = "spec_hash 缺失或不是 64 位小写十六进制"
        return result

    expected = canonical_snapshot_relpath(spec_hash)
    result["relpath"] = expected
    if pointer != expected:
        result["reason"] = f"spec_snapshot 不是规范相对路径（期望 {expected}）"
        return result

    task_root = Path(task_dir)
    if _has_symlink_component(task_root, expected):
        result["reason"] = "快照路径包含符号链接"
        return result

    dest = task_root / expected
    if not dest.is_file():
        result["reason"] = f"快照文件缺失: {expected}"
        return result

    data = dest.read_bytes()
    if spec_bytes_hash(data) != spec_hash:
        result["reason"] = "快照字节哈希与 meta.spec_hash 不一致"
        return result

    result.update({"ok": True, "data": data})
    return result


# ── §3 范围声明（§3.9 / REQ-017、REQ-022） ───────────────────────────

_SCOPE_DECL_RE = re.compile(r"^\s*(in-scope|do-not-touch)\s*:\s*(.+?)\s*$", re.MULTILINE)
_GLOB_CHARS = set("*?[]{}")


def _normalize_declared_path(raw: str) -> tuple[Optional[str], Optional[str]]:
    """校验并规范化一条声明路径。返回 (path, error)。"""
    # 允许行内注释（`  # 新建`），与本模块其他元数据行一致。
    raw = re.split(r"\s+#", raw, maxsplit=1)[0]
    path = raw.strip().strip("`").strip()
    if not path:
        return None, "空路径"
    if path.startswith("/") or path.startswith("~"):
        return None, f"不接受绝对路径：{path}"
    if "\\" in path:
        return None, f"只接受 / 分隔：{path}"
    if any(ch in _GLOB_CHARS for ch in path):
        return None, f"不支持 glob：{path}"

    is_dir = path.endswith("/")
    body = path[:-1] if is_dir else path
    if not body:
        return None, "空路径"
    segments = body.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None, f"包含空段 / . / ..：{path}"
    return (body + "/" if is_dir else body), None


def parse_scope_declaration(scope_text: str) -> dict:
    """解析 §3 的 in-scope / do-not-touch 行声明。

    语法：
        in-scope: `agent_go/spec.py`
        in-scope: `tests/`
        do-not-touch: `docs/adr/`

    返回 {"in_scope": [...], "do_not_touch": [...], "errors": [...]}。
    同一路径同时出现在两处时不做 error：按 REQ-022，do-not-touch 优先。
    """
    in_scope: list[str] = []
    do_not_touch: list[str] = []
    errors: list[str] = []

    for kind, raw in _SCOPE_DECL_RE.findall(scope_text or ""):
        path, error = _normalize_declared_path(raw)
        if error or path is None:
            errors.append(error or "空路径")
            continue
        target = in_scope if kind == "in-scope" else do_not_touch
        if path not in target:
            target.append(path)

    return {"in_scope": in_scope, "do_not_touch": do_not_touch, "errors": errors}


def _path_matches(path: str, declared: str) -> bool:
    """精确文件相等；目录声明按完整路径段前缀匹配（tests/ 不匹配 tests2/a.py）。"""
    if declared.endswith("/"):
        return path.startswith(declared)
    return path == declared


def find_scope_violations(
    paths: list[str],
    in_scope: list[str],
    do_not_touch: Optional[list[str]] = None,
) -> list[str]:
    """返回落在 §3 之外的变更路径。

    每个路径必须命中至少一条 in-scope，且不得命中任何 do-not-touch；
    do-not-touch 命中时覆盖 in-scope（REQ-022）。
    """
    blocked = do_not_touch or []
    violations: list[str] = []
    for path in paths:
        if any(_path_matches(path, decl) for decl in blocked):
            violations.append(path)
            continue
        if not any(_path_matches(path, decl) for decl in in_scope):
            violations.append(path)
    return violations


def record_spec_revision(task_dir: Path, meta: dict, data: bytes) -> tuple[str, str]:
    """记录一次规格修订（ADR-025 §2.7 / REQ-012）。

    - 新原文写入新的 ``spec_snapshots/<new_hash>.md``；旧文件按哈希保留、不覆盖；
    - 旧哈希追加到 ``meta.spec_revisions[]``（hash / snapshot / superseded_by / at）；
    - ``meta.spec_hash`` 与 ``meta.spec_snapshot`` 指向新版本；
    - 旧 ``ac_evidence`` 因哈希不符自动失效（不需要删除）；
    - ``spec_hash_verified`` 不在此处改写：成功重验后由 finalize 写入。
    """
    from datetime import datetime

    old_hash = str(meta.get("spec_hash") or "")
    old_snapshot = str(meta.get("spec_snapshot") or "")
    new_hash, new_relpath = write_spec_snapshot(Path(task_dir), data)

    if old_hash and old_hash != new_hash:
        revisions = meta.get("spec_revisions")
        if not isinstance(revisions, list):
            revisions = []
        if not any(isinstance(r, dict) and r.get("hash") == old_hash for r in revisions):
            revisions.append({
                "hash": old_hash,
                "snapshot": old_snapshot or canonical_snapshot_relpath(old_hash),
                "superseded_by": new_hash,
                "at": datetime.now().isoformat(timespec="seconds"),
            })
        meta["spec_revisions"] = revisions

    meta["spec_hash"] = new_hash
    meta["spec_snapshot"] = new_relpath
    return new_hash, new_relpath
