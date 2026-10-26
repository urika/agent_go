"""场景包（pack）框架：加载与合并内核（ENT-7 / U6）。

场景包是把「一类任务的 Spec 模板 + 配置覆盖 + 验证命令白名单 + 门禁参数」打包成
可分发、可覆盖的目录单元。布局：

    内置包：eval_suite/packs/<name>/pack.json        （随仓库分发）
    用户包：~/.agent_go/packs/<name>/pack.json       （同名时用户优先，覆盖内置）

pack.json schema（必需键 *）：
    {
      "name": "...",                     * 包名（与目录名一致）
      "version": "...",                  * 版本字符串
      "description": "...",              可选，一句话用途
      "spec_template": "spec.md"|null,   相对包目录的 Task Spec 模板路径；null = 无
      "config_overlay": {...},           深合并进运行配置的对象（嵌套 dict 合并，标量/列表覆盖）
      "verification_commands": [...],    字符串数组；逐条过验证命令安全预检（fail-closed）
      "gate": {...},                     可选门禁参数（max_retries / 预算阈值等），仅标注由调用方消费
      "cost_baseline": "..."             可选标注性字段，内核不做语义约束
    }

失败语义（fail-closed）：包缺失 / 非法 JSON / 缺必需键 / 类型不符 / 验证命令不安全 /
spec_template 路径逃逸或文件缺失，一律抛 PackError，错误信息含可执行修复提示。

主会话接线（cmd_run --pack）调用序：load_pack → validate_pack → apply_pack →
resolve_spec（spec 路径注入 Task Spec 准入）。
"""

import copy
import json
import logging
from pathlib import Path
from typing import Any, Optional

from .utils import _is_safe_verification_command

__all__ = [
    "PackError",
    "list_packs",
    "load_pack",
    "validate_pack",
    "apply_pack",
    "resolve_spec",
]

logger = logging.getLogger(__name__)

# 两个包根路径：模块级常量，测试通过 monkeypatch 替换。
BUILTIN_PACKS_ROOT = Path(__file__).resolve().parent.parent / "eval_suite" / "packs"
USER_PACKS_ROOT = Path.home() / ".agent_go" / "packs"

# schema 必需键（缺任一即 fail-closed）
REQUIRED_KEYS = ("name", "version")

_VALID_GATE_VALUE_TYPES = (str, int, float, bool)


class PackError(Exception):
    """场景包加载/校验/合并失败（fail-closed）。错误信息面向用户，含可执行修复提示。"""


# ─── 内部工具 ──────────────────────────────────────────────────────────────


def _pack_file(root: Path, name: str) -> Path:
    return Path(root) / name / "pack.json"


def _read_pack_json(path: Path, source: str) -> dict:
    """读取并解析 pack.json；文件缺失/非法 JSON/顶层非对象 → PackError。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as e:
        raise PackError(f"读取{source}包定义失败 ({path}): {e}。请检查文件权限或删除损坏的包目录。") from e
    try:
        pack = json.loads(raw)
    except json.JSONDecodeError as e:
        raise PackError(f"{source}包 pack.json 非法 JSON ({path}): {e}。请修复 JSON 语法后重试。") from e
    if not isinstance(pack, dict):
        raise PackError(f"{source}包 pack.json 顶层应为 JSON 对象 ({path})，实际为 {type(pack).__name__}。")
    return pack


def _check_required_keys(pack: dict, path: Path) -> None:
    missing = [k for k in REQUIRED_KEYS if k not in pack]
    if missing:
        raise PackError(
            f"包定义缺少必需键 {missing} ({path})。必需键: {list(REQUIRED_KEYS)}；"
            f"可参考内置示例包 example-minimal 的 pack.json 结构。"
        )


def _find_pack_sources(name: str) -> list[tuple[str, Path]]:
    """返回 (source, path) 候选：用户包优先，其次内置包。"""
    candidates: list[tuple[str, Path]] = []
    for source, root in (("user", USER_PACKS_ROOT), ("builtin", BUILTIN_PACKS_ROOT)):
        path = _pack_file(root, name)
        if path.is_file():
            candidates.append((source, path))
    return candidates


def _deep_merge(base: dict, overlay: dict) -> dict:
    """递归深合并：嵌套 dict 合并，标量/列表整体覆盖。不改入参，返回新 dict。"""
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


# ─── 公开接口 ──────────────────────────────────────────────────────────────


def list_packs() -> list[dict]:
    """列出全部可用场景包：[{name, version, source}]。

    source ∈ {builtin, user}；同名时用户包覆盖内置包（只列一条，source=user）。
    本函数是发现接口，做宽松解析：pack.json 损坏的包仍列出（version=None），
    便于用户发现并修复；严格校验在 load_pack/validate_pack。
    """
    entries: dict[str, dict] = {}
    for source, root in (("user", USER_PACKS_ROOT), ("builtin", BUILTIN_PACKS_ROOT)):
        if not Path(root).is_dir():
            continue
        for pack_dir in sorted(Path(root).iterdir()):
            pack_file = pack_dir / "pack.json"
            if not pack_dir.is_dir() or not pack_file.is_file():
                continue
            name = pack_dir.name
            if name in entries:
                continue  # 用户包已覆盖同名内置包
            version: Optional[str] = None
            try:
                pack = _read_pack_json(pack_file, source)
                if isinstance(pack.get("version"), str):
                    version = pack["version"]
            except PackError:
                version = None
            entries[name] = {"name": name, "version": version, "source": source}
    return [entries[name] for name in sorted(entries)]


def load_pack(name: str) -> tuple[dict, Path]:
    """按名加载场景包，返回 (pack, pack_dir)。

    用户包覆盖同名内置包。包缺失 / 非法 JSON / 顶层非对象 / 缺必需键 → PackError
    （fail-closed）。类型与安全校验由 validate_pack 负责，调用序 load → validate。
    """
    if not isinstance(name, str) or not name.strip():
        raise PackError("包名必须是非空字符串。用法：--pack <name>（先 agent_go 侧 list_packs 查看可用包）。")
    name = name.strip()
    candidates = _find_pack_sources(name)
    if not candidates:
        raise PackError(
            f"场景包 '{name}' 不存在。已查找: {_pack_file(USER_PACKS_ROOT, name)}、"
            f"{_pack_file(BUILTIN_PACKS_ROOT, name)}。"
            f"可将包目录放到 ~/.agent_go/packs/{name}/pack.json（用户包）或参考内置示例包 example-minimal。"
        )
    source, path = candidates[0]
    pack = _read_pack_json(path, "用户" if source == "user" else "内置")
    _check_required_keys(pack, path)
    return pack, path.parent


def validate_pack(pack: Any) -> None:
    """校验包定义，失败抛 PackError（聚合全部问题，验证命令逐条列出拒绝原因）。

    校验项：必需键、name/version 类型、spec_template 路径安全（禁绝对路径与 .. 逃逸）、
    config_overlay 必须是 dict、verification_commands 必须是字符串数组且逐条通过
    utils._is_safe_verification_command、gate 必须是标量值字典。
    """
    if not isinstance(pack, dict):
        raise PackError(f"包定义顶层必须是 JSON 对象，实际为 {type(pack).__name__}。")
    problems: list[str] = []
    _check_required_keys(pack, Path("<pack>"))

    name = pack.get("name")
    if not isinstance(name, str) or not name.strip():
        problems.append(f"name 必须是非空字符串，实际为 {name!r}")
    version = pack.get("version")
    if not isinstance(version, str) or not version.strip():
        problems.append(f"version 必须是非空字符串，实际为 {version!r}")

    spec_template = pack.get("spec_template")
    if spec_template is not None:
        if not isinstance(spec_template, str) or not spec_template.strip():
            problems.append(f"spec_template 必须是相对路径字符串或 null，实际为 {spec_template!r}")
        else:
            p = Path(spec_template)
            if p.is_absolute() or ".." in p.parts:
                problems.append(f"spec_template 禁止绝对路径与 .. 路径逃逸，实际为 {spec_template!r}")

    overlay = pack.get("config_overlay")
    if overlay is not None and not isinstance(overlay, dict):
        problems.append(f"config_overlay 必须是对象（深合并进运行配置），实际为 {type(overlay).__name__}")

    commands = pack.get("verification_commands")
    if commands is not None:
        if not isinstance(commands, list) or not all(isinstance(c, str) for c in commands):
            problems.append("verification_commands 必须是字符串数组")
        else:
            unsafe: list[str] = []
            for cmd in commands:
                if not cmd.strip():
                    unsafe.append(f"{cmd!r} — 空命令")
                    continue
                ok, reason = _is_safe_verification_command(cmd)
                if not ok:
                    unsafe.append(f"{cmd!r} — {reason}")
            if unsafe:
                raise PackError(
                    "verification_commands 含不安全命令，已拒绝（fail-closed）：\n"
                    + "\n".join(f"  - {u}" for u in unsafe)
                    + "\n请改用白名单前缀内的验证命令（如 pytest / ruff / mypy）。"
                )

    gate = pack.get("gate")
    if gate is not None:
        if not isinstance(gate, dict):
            problems.append(f"gate 必须是对象（max_retries / 预算阈值等），实际为 {type(gate).__name__}")
        else:
            for gk, gv in gate.items():
                if not isinstance(gk, str) or not isinstance(gv, _VALID_GATE_VALUE_TYPES):
                    problems.append(f"gate.{gk!r} 值必须是标量（str/int/float/bool），实际为 {gv!r}")

    if problems:
        raise PackError("包定义校验失败：\n" + "\n".join(f"  - {p}" for p in problems))


def apply_pack(name: str, config: dict) -> dict:
    """加载并校验包，将其 config_overlay 深合并进 config，返回新 dict（不改入参）。

    合并语义：嵌套 dict 递归合并；标量/列表整体覆盖。任何包错误 fail-closed 抛 PackError。
    """
    if not isinstance(config, dict):
        raise PackError(f"待合并的运行配置顶层必须是 dict，实际为 {type(config).__name__}。")
    pack, _pack_dir = load_pack(name)
    validate_pack(pack)
    overlay = pack.get("config_overlay") or {}
    if not isinstance(overlay, dict):  # 防御：validate 已拦截，这里保底
        raise PackError(f"包 '{name}' 的 config_overlay 必须是对象。")
    return _deep_merge(copy.deepcopy(config), overlay)


def resolve_spec(pack: dict, pack_dir: Any) -> Optional[str]:
    """解析包的 spec_template 为绝对路径字符串；未声明（null/缺失）返回 None。

    spec_template 声明了但文件不存在 / 路径逃逸 → PackError（fail-closed）。
    """
    spec_template = pack.get("spec_template")
    if spec_template is None or (isinstance(spec_template, str) and not spec_template.strip()):
        return None
    if not isinstance(spec_template, str):
        raise PackError(f"spec_template 必须是相对路径字符串或 null，实际为 {spec_template!r}。")
    p = Path(spec_template)
    if p.is_absolute() or ".." in p.parts:
        raise PackError(f"spec_template 禁止绝对路径与 .. 路径逃逸，实际为 {spec_template!r}。")
    base = Path(pack_dir)
    spec_path = base / p
    if not spec_path.is_file():
        raise PackError(
            f"spec_template 指向的文件不存在: {spec_path}。请在包目录 {base} 下创建该文件，或将 spec_template 置为 null。"
        )
    return str(spec_path.resolve())
