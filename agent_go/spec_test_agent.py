"""spec_test_agent — D1-C 生成会话工具桥（agentic 起草，roadmap §7.15 第②项）。

把 ``spec_test.draft_acceptance`` 的「一次 completion」升级为**有工具的 agent 会话**：

    读仓库（Read/Grep/Glob/View）→ 逐文件写测试草稿（WriteTest，仅新增测试文件）
    → 在 worktree 内自跑 pytest（RunTests）确认「未修复代码上跑红」
    → Submit（可选绿门探针）→ 清洗/静态自检 → 返回与 draft_acceptance 同形的 draft。

根因（swe-eval D1-C 桌面复算，REPORT-20261029.md）：单发生成器看不到仓库，
只能凭先验想象 API 签名/导入路径/断言目标；回喂通道虽已存在，但「看得见失败证据、
看不见代码」仍写不出可在参照修复上转绿的断言。本模块把仓库可见性与自验前移进生成会话。

泄漏边界（design §3.1，v0.2 已裁、§3.1 gold 边界仍待独立复核）：

* 默认 ``allow_green_probe=False``：会话只接触 base worktree（问题态），
  **完全看不到参照修复**——绿门由评测侧离线执行，失败证据经 ``feedback`` 回喂外层重生成。
* ``allow_green_probe=True`` 时才暴露 ``GreenCheck`` 工具，且仅返回
  「通过/失败 + 失败用例名」，**不返回参照补丁内容、不返回断言差异文本**；
  应用/回滚用 ``git apply`` / ``git apply -R``，起始 worktree 必须干净，否则拒绝执行。

设计约束（与 spec_test 一致）：公开函数 **fail-open**——任何异常/超限返回 None 并记日志，
绝不抛出到调用方（ADR-012「约束」节）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from . import spec_test as _st
from .tool_executor import ToolRegistry

#: 工具结果回填给模型的单条上限（体量控制）
_MAX_TOOL_OUTPUT = 6000
#: 一次 RunTests 的输出尾窗（避免把整段 pytest 日志灌进上下文）
_PYTEST_TAIL_LINES = 80

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
              ".mypy_cache", ".pytest_cache", ".ruff_cache"}

_SYSTEM_PROMPT = """\
你是验收测试起草器，工作在一个**真实的仓库 worktree**（未修复的问题态）中。
你拥有工具：Read / Grep / Glob / View 读仓库；WriteTest 新增测试文件；
RunTests 在 worktree 内跑 pytest；Submit 交付；Abort 放弃。

纪律（缺一即交付不合格）：
1. 先读代码再写断言。用 Grep/Read 确认被测 API 的**真实签名、导入路径、模块位置、
   既有测试范式与 fixture**——禁止凭记忆虚构符号或调用方式。
2. 测试必须「修复前失败、修复后通过」。写完先 RunTests：当前未修复代码上必须**跑红**；
   若直接跑绿，说明测试不充分（断言太弱），必须改写。
3. 只新增测试文件。不得修改生产代码、不得覆盖仓库中已存在的文件（含既有测试）。
4. 覆盖面：按需求中的行为逐条覆盖（每条行为 ≥1 用例），倾向拆成多个测试文件；
   断言针对需求声明的**外部可见行为**，禁止对实现细节（内部调用序列/私有结构）过度约束。
5. 测试文件必须可被 pytest 独立收集：文件基名不得与标准库/已安装模块同名。
6. 交付前至少成功 RunTests 一次；确认跑红后再 Submit。Submit 后可继续修正。
"""


# ── 工具 schema（Anthropic 形）───────────────────────────────────────────
_TOOL_READ = ToolRegistry.definitions(readonly=True)  # Read/Grep/Glob/View/Bash
# 生成沙箱不暴露通用 Bash（命令面太宽）；按名精确挑只读四件。
_KEEP = {"Read", "Grep", "Glob", "View"}

_TOOLS_BASE = [
    {
        "name": "WriteTest",
        "description": ("新增一个测试文件（仅测试路径；不得覆盖仓库已有文件）。"
                        "写完用 RunTests 自验跑红。"),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string",
                              "description": "相对 worktree 的测试文件路径（如 tests/test_x.py）"},
                "content": {"type": "string",
                            "description": "文件完整内容"},
            },
            "required": ["file_path", "content"],
        },
    },
    {
        "name": "RunTests",
        "description": ("在 worktree 内跑 pytest。paths 省略时跑已 WriteTest 的全部文件。"
                        "返回 rc/失败数/输出尾窗——用于确认「未修复代码上跑红」。"),
        "input_schema": {
            "type": "object",
            "properties": {
                "paths": {"type": "string",
                          "description": "空格分隔的测试路径（相对 worktree）；省略=已写文件"},
            },
        },
    },
    {
        "name": "Submit",
        "description": "提交当前全部已写测试文件（会做最终红门自验）。",
        "input_schema": {
            "type": "object",
            "properties": {
                "commands": {"type": "array", "items": {"type": "string"},
                             "description": "可选：验收命令列表（缺省自动生成 pytest 命令）"},
                "notes": {"type": "string", "description": "可选：草稿说明"},
            },
        },
    },
    {
        "name": "Abort",
        "description": "放弃本次生成（如仓库缺少必要信息）。",
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
        },
    },
]

_TOOL_GREEN = {
    "name": "GreenCheck",
    "description": ("充分性探针：在参照修复树上跑已写测试，仅返回通过/失败与失败用例名"
                    "（不返回参照补丁内容）。仅在起始 worktree 干净时可用。"),
    "input_schema": {"type": "object", "properties": {}},
}


def _tool_definitions(allow_green: bool) -> list[dict]:
    tools = [d for d in _TOOL_READ if d.get("name") in _KEEP] + list(_TOOLS_BASE)
    if allow_green:
        tools.append(_TOOL_GREEN)
    return tools


def _tools_for_provider(tools: list[dict], provider: str) -> list[dict]:
    """Anthropic 形 tool schema → OpenAI function 形（provider 非 anthropic 时）。"""
    if provider == "anthropic":
        return tools
    out = []
    for t in tools:
        out.append({
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {"type": "object", "properties": {}}),
            },
        })
    return out


class SandboxError(Exception):
    """沙箱拒绝（路径越界/写入禁止/命令非法）。"""


def _looks_like_test_path(path: str) -> bool:
    segs = path.replace("\\", "/").split("/")
    base = segs[-1]
    if not base.endswith(".py"):
        return False
    if base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py":
        return True
    return any(s in ("tests", "test", "testing") for s in segs[:-1])


class GenerationSandbox:
    """生成会话沙箱——worktree 读写守卫 + 自验执行器。

    只允许：worktree 内相对路径读取、新增测试文件、pytest 自验。
    禁止：VCS 元数据（.git）、参照修复路径、覆盖既有文件、修改生产代码、任意 shell。
    """

    def __init__(self, worktree: Path, logger: logging.Logger, *,
                 deny_paths: Sequence[str] = (), pytest_timeout: float = 180.0,
                 max_file_bytes: int = 20000, allow_green: bool = False,
                 reference_patch: Optional[str] = None):
        self.root = Path(worktree).resolve()
        self.logger = logger
        self.pytest_timeout = float(pytest_timeout)
        self.max_file_bytes = int(max_file_bytes)
        self.deny = [Path(str(p)).resolve() for p in deny_paths if p]
        self.allow_green = bool(allow_green)
        self.reference_patch = str(reference_patch) if reference_patch else ""
        self.written: dict[str, str] = {}
        self._created_dirs: list[Path] = []
        self.tool_stats: dict[str, int] = {}
        self.run_tests_calls = 0
        # 绿门探针要求起始 worktree 干净（否则 git apply -R 回滚边界不可控）
        self._clean_at_start = self._is_clean()

    # ---------------------------------------------------------------- 守卫 --
    def _is_clean(self) -> bool:
        try:
            r = subprocess.run(["git", "status", "--porcelain"], cwd=str(self.root),
                               capture_output=True, text=True, timeout=20)
            return r.returncode == 0 and not (r.stdout or "").strip()
        except Exception:
            return False

    def _rel(self, raw: Any) -> str:
        rel = _st._safe_rel_path(str(raw or ""))
        if not rel:
            raise SandboxError(f"路径非法（须为 worktree 内相对路径）: {raw!r}")
        segs = rel.split("/")
        if ".git" in segs:
            raise SandboxError("禁止访问 VCS 元数据（.git）")
        target = (self.root / rel)
        try:
            resolved = target.resolve()
        except OSError:
            raise SandboxError(f"路径不可解析: {rel}")
        if not (resolved == self.root or str(resolved).startswith(str(self.root) + os.sep)):
            raise SandboxError(f"路径越界 worktree: {rel}")
        for d in self.deny:
            if resolved == d:
                raise SandboxError("禁止访问参照修复路径")
        if self.reference_patch:
            try:
                if resolved == Path(self.reference_patch).resolve():
                    raise SandboxError("禁止访问参照修复路径")
            except OSError:
                pass
        return rel

    # ---------------------------------------------------------------- 只读 --
    def read(self, file_path: Any) -> dict:
        rel = self._rel(file_path)
        return ToolRegistry.execute("Read", {"file_path": rel}, self.root, readonly=True)

    def view(self, file_path: Any, offset: int = 1, limit: int = 0) -> dict:
        rel = self._rel(file_path)
        return ToolRegistry.execute(
            "View", {"file_path": rel, "offset": offset, "limit": limit},
            self.root, readonly=True)

    def grep(self, pattern: Any, path: Any = "", glob: Any = "") -> dict:
        rel_path = self._rel(path) if str(path or "").strip() else ""
        return ToolRegistry.execute(
            "Grep", {"pattern": str(pattern), "path": rel_path, "glob": str(glob or "")},
            self.root, readonly=True)

    def glob(self, pattern: Any) -> dict:
        pat = str(pattern or "")
        if ".git" in pat:
            raise SandboxError("禁止访问 VCS 元数据（.git）")
        return ToolRegistry.execute("Glob", {"pattern": pat}, self.root, readonly=True)

    # ---------------------------------------------------------------- 写入 --
    def write_test(self, file_path: Any, content: Any) -> dict:
        rel = self._rel(file_path)
        if not _looks_like_test_path(rel):
            raise SandboxError(
                f"只允许新增测试文件（test_*.py / *_test.py / tests 目录下）: {rel}")
        text = content if isinstance(content, str) else ""
        if not text.strip():
            raise SandboxError("内容为空")
        if len(text.encode("utf-8")) > self.max_file_bytes:
            raise SandboxError(f"超过单文件上限 {self.max_file_bytes} 字节")
        target = self.root / rel
        # 只允许覆盖本会话自己写的文件（迭代改写）；仓库既有文件一律拒绝
        if target.exists() and rel not in self.written:
            raise SandboxError(f"仓库已有同名文件，禁止覆盖: {rel}")
        import ast
        try:
            ast.parse(text)
        except SyntaxError as e:
            raise SandboxError(f"语法错误（不可收集）: {e.msg} (line {e.lineno})")
        parent = target.parent
        created = []
        while parent != self.root and not parent.exists():
            created.append(parent)
            parent = parent.parent
        target.parent.mkdir(parents=True, exist_ok=True)
        self._created_dirs.extend(reversed(created))
        target.write_text(text, encoding="utf-8")
        self.written[rel] = text
        return {"success": True, "output": f"已新增测试文件 {rel}（{len(text)} 字符）"}

    def _paths(self, raw: Any) -> list[str]:
        paths = [p for p in re.split(r"[\s,]+", str(raw or "").strip()) if p]
        if not paths:
            paths = sorted(self.written)
        if not paths:
            raise SandboxError("没有可跑的测试文件（先 WriteTest）")
        for p in paths:
            if any(ch in p for ch in "|;&><`$()"):
                raise SandboxError(f"路径含非法字符: {p}")
            self._rel(p)  # 守卫（存在性由 pytest 报）
        return paths

    # ---------------------------------------------------------------- 执行 --
    def _pytest_env(self) -> dict:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        parts = []
        for cand in ("lib", "test", "tests", "src"):
            d = self.root / cand
            if d.is_dir():
                parts.append(cand)
        if parts:
            env["PYTHONPATH"] = os.pathsep.join(parts)
        return env

    def _python_bin(self) -> str:
        """pytest 解释器：显式覆盖 > 仓库 .venv/venv > 当前解释器。"""
        override = os.environ.get("SPEC_TEST_PYTHON")
        if override:
            return override
        for venv in (".venv", "venv"):
            py = self.root / venv / "bin" / "python"
            if py.exists():
                return str(py)
        return sys.executable

    def _run_pytest(self, paths: list[str]) -> tuple[int, str]:
        cmd = [self._python_bin(), "-m", "pytest", *paths,
               "-q", "--tb=short", "-p", "no:cacheprovider"]
        r = subprocess.run(cmd, cwd=str(self.root), capture_output=True, text=True,
                           timeout=self.pytest_timeout, env=self._pytest_env())
        out = (r.stdout or "") + (r.stderr or "")
        lines = out.splitlines()
        if len(lines) > _PYTEST_TAIL_LINES:
            out = "\n".join(lines[-_PYTEST_TAIL_LINES:])
        return r.returncode, out

    def run_tests(self, raw_paths: Any = "") -> dict:
        self.run_tests_calls += 1
        paths = self._paths(raw_paths)
        try:
            rc, out = self._run_pytest(paths)
        except subprocess.TimeoutExpired:
            return {"success": False, "error": f"pytest 超时({self.pytest_timeout:.0f}s)",
                    "rc": None, "red": False}
        m_err = re.search(r"(\d+) error", out)
        m_fail = re.search(r"(\d+) failed", out)
        n_err = int(m_err.group(1)) if m_err else 0
        n_fail = int(m_fail.group(1)) if m_fail else 0
        # 与 swe-eval gate_red_first 同口径：收集错误≠真红；rc=0＝未跑红
        if n_err > 0 or rc not in (0, 1):
            verdict, red = "collection_error", False
        elif rc == 0:
            verdict, red = "green_on_base", False
        else:
            verdict, red = "red", True
        return {"success": True, "rc": rc, "n_failed": n_fail, "n_errors": n_err,
                "verdict": verdict, "red": red, "output": out}

    def green_check(self) -> dict:
        """充分性探针：参照修复树上跑已写测试（仅返回布尔与失败用例名）。"""
        if not (self.allow_green and self.reference_patch):
            return {"success": False, "error": "绿门探针未启用"}
        if not self._clean_at_start:
            return {"success": False,
                    "error": "起始 worktree 非干净，拒绝应用参照修复（回滚边界不可控）"}
        if not self.written:
            return {"success": False, "error": "没有可跑的测试文件（先 WriteTest）"}
        patch = self.reference_patch
        if not os.path.exists(patch):
            return {"success": False, "error": "参照修复不存在"}
        ap = subprocess.run(["git", "apply", "--whitespace=nowarn", patch],
                            cwd=str(self.root), capture_output=True, text=True)
        if ap.returncode != 0:
            return {"success": False, "error": "参照修复应用失败（与生成文件冲突？）"}
        try:
            rc, out = self._run_pytest(sorted(self.written))
        except subprocess.TimeoutExpired:
            return {"success": False, "error": "pytest 超时"}
        finally:
            subprocess.run(["git", "apply", "-R", "--whitespace=nowarn", patch],
                           cwd=str(self.root), capture_output=True, text=True)
        failed = re.findall(r"^FAILED\s+(\S+)", out, re.M)[:10]
        return {"success": True, "passed": rc == 0, "rc": rc,
                "failed_tests": failed}

    # ---------------------------------------------------------------- 清理 --
    def cleanup(self) -> None:
        for rel in list(self.written):
            try:
                (self.root / rel).unlink()
            except OSError:
                pass
        for d in sorted(self._created_dirs, key=lambda p: len(str(p)), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass
        self.written.clear()

    def snapshot(self) -> dict[str, str]:
        files: dict[str, str] = {}
        for rel in self.written:
            try:
                files[rel] = (self.root / rel).read_text(encoding="utf-8")
            except OSError:
                continue
        return files


# ── 会话主循环 ───────────────────────────────────────────────────────────

def _default_call_fn(config: dict[str, Any], logger: logging.Logger,
                     timeout: float, max_retries: int):
    """构造默认 LLM 调用（复用 AgentLoop 的重试/计量/双协议适配）。"""
    from .agent_loop import AgentLoop
    from .api import _resolve_planner_api_cfg
    from .config import get_api_key

    api_cfg = _resolve_planner_api_cfg(config)
    provider = str(api_cfg.get("provider") or "anthropic")
    base_url = str(api_cfg.get("base_url") or "")
    model = str(api_cfg.get("model") or "")
    # api_key 可能是 ${VAR} 模板（角色绑定常见形态）——交由 get_api_key 解析，
    # 避免把字面量模板当密钥发出（与 api.call_api 同口径）。
    _raw_key = str(api_cfg.get("api_key") or "")
    if _raw_key and "${" in _raw_key:
        api_key = get_api_key({**config,
                               "plan_api": {**(config.get("plan_api") or {}),
                                            "api_key": _raw_key}})
    else:
        api_key = _raw_key or get_api_key(config)
    if not base_url or not model:
        raise RuntimeError("生成会话缺少 planner API 配置（base_url/model）")
    if not api_key and not re.search(r"(127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])", base_url):
        raise RuntimeError("生成会话缺少 API Key（AGENT_GO_API_KEY）")
    loop = AgentLoop(logger)
    metering_path = str(config.get("_metering_path") or "")

    def call(messages: list, tools: list):
        return loop._call_api(
            provider, base_url, model, api_key, messages,
            _tools_for_provider(tools, provider), metering_path, "", "",
            timeout=int(timeout), max_retries=max_retries, retry_max_wait=30.0,
        )

    return call, provider, model


def _user_prompt(task: str, *, spec_context: str, docs_context: str,
                 repo_hint: str, feedback: str) -> str:
    parts = [f"## 任务需求\n{task}"]
    if spec_context:
        parts.append(f"## Task Spec（需求/验收标准）\n{spec_context}")
    if docs_context:
        parts.append(f"## 参考文档（节选）\n{docs_context}")
    if repo_hint:
        parts.append(f"## 仓库上下文\n{repo_hint}")
    if feedback:
        parts.append(
            "## 上一轮门失败证据（回喂——本轮必须针对性修正）\n"
            "上一轮锚点在外部门校验中失败。请先用 Read/Grep 核实真实行为，再修正断言；"
            "不要原样重复上一轮内容：\n" + feedback)
    parts.append("请先用工具读仓库，再写测试并 RunTests 自验跑红，最后 Submit。")
    return "\n\n".join(parts)


def draft_acceptance_agentic(
    task: str,
    config: dict[str, Any],
    logger: logging.Logger,
    *,
    worktree: Any,
    spec_context: str = "",
    docs_context: str = "",
    repo_hint: str = "",
    feedback: str = "",
    max_turns: Optional[int] = None,
    max_duration: Optional[float] = None,
    pytest_timeout: Optional[float] = None,
    allow_green_probe: bool = False,
    reference_patch: Optional[str] = None,
    deny_paths: Sequence[str] = (),
    call_fn: Optional[Callable[[list, list], tuple]] = None,
    provider: str = "anthropic",
    model: str = "",
) -> Optional[dict[str, Any]]:
    """生成会话工具桥：agentic 起草验收测试。失败/超限 → None（fail-open）。

    ``call_fn(messages, tools) -> (text, tool_calls, cost, prompt_tokens, completion_tokens)``
    可注入用于测试；缺省走 planner API。
    """
    root = Path(str(worktree or ""))
    if not str(worktree or "").strip() or not root.is_dir():
        logger.warning(f"[spec_test_agent] worktree 不存在: {worktree!r}（agentic 起草必须提供）")
        return None

    conf = _st.cfg(config)
    sec = ((config or {}).get("spec_test") or {}).get("agentic") or {}
    max_turns = int(max_turns if max_turns is not None else sec.get("max_turns", 12))
    max_duration = float(max_duration if max_duration is not None
                         else sec.get("max_duration", 1800.0))
    pytest_timeout = float(pytest_timeout if pytest_timeout is not None
                           else sec.get("pytest_timeout", 180.0))
    allow_green = bool(allow_green_probe or sec.get("allow_green_probe"))

    if isinstance(deny_paths, (str, bytes)):
        deny_paths = (deny_paths,)
    sandbox = GenerationSandbox(
        root, logger, deny_paths=tuple(deny_paths) + ((reference_patch,) if reference_patch else ()),
        pytest_timeout=pytest_timeout,
        max_file_bytes=int(conf.get("max_file_bytes", 20000)),
        allow_green=allow_green, reference_patch=reference_patch)

    if call_fn is None:
        try:
            call_fn, provider, model = _default_call_fn(
                config, logger, timeout=min(max_duration, 600.0),
                max_retries=int(sec.get("api_max_retries", 2)))
        except Exception as e:  # noqa: BLE001 - fail-open
            logger.warning(f"[spec_test_agent] 无法构造 LLM 调用: {e}")
            return None

    def _run(tool_name: str, args: dict) -> dict:
        sandbox.tool_stats[tool_name] = sandbox.tool_stats.get(tool_name, 0) + 1
        try:
            if tool_name == "Read":
                return sandbox.read(args.get("file_path"))
            if tool_name == "View":
                return sandbox.view(args.get("file_path"),
                                    int(args.get("offset") or 1),
                                    int(args.get("limit") or 0))
            if tool_name == "Grep":
                return sandbox.grep(args.get("pattern"), args.get("path", ""),
                                    args.get("glob", ""))
            if tool_name == "Glob":
                return sandbox.glob(args.get("pattern"))
            if tool_name == "WriteTest":
                return sandbox.write_test(args.get("file_path"), args.get("content"))
            if tool_name == "RunTests":
                return sandbox.run_tests(args.get("paths", ""))
            if tool_name == "GreenCheck":
                return sandbox.green_check()
            if tool_name == "Submit":
                return _finalize(args)
            if tool_name == "Abort":
                return {"success": False, "aborted": True,
                        "reason": str(args.get("reason") or "")[:300]}
            return {"success": False, "error": f"未知工具: {tool_name}"}
        except SandboxError as e:
            return {"success": False, "error": f"沙箱拒绝: {e}"}
        except Exception as e:  # noqa: BLE001 - 工具故障不炸会话
            return {"success": False, "error": f"{type(e).__name__}: {e}"}

    def _finalize(args: dict) -> dict:
        files = sandbox.snapshot()
        if not files:
            return {"success": False, "error": "没有已写的测试文件（先 WriteTest）"}
        paths = sorted(files)
        cmds = [c for c in (args.get("commands") or []) if isinstance(c, str)]
        default_cmd = "python3 -m pytest " + " ".join(paths) + " -q"
        if default_cmd not in cmds:
            cmds.append(default_cmd)
        # 终极红门自验（与 swe-eval 同口径）
        check = sandbox.run_tests(" ".join(paths))
        if not check.get("red"):
            return {"success": False, "error": (
                f"红门未过({check.get('verdict')})：测试在未修复代码上没有跑红——"
                "断言不充分或收集错误，请修正后再 Submit"),
                "detail": check.get("output", "")}
        raw = {"files": [{"path": p, "content": files[p]} for p in paths],
               "commands": cmds,
               "notes": str(args.get("notes") or "")[:2000]}
        draft = _st.sanitize_draft(raw, config, logger)
        if draft is None:
            return {"success": False, "error": "草稿清洗未通过（路径/命令安全门）"}
        clean, rejected = _st._self_check_files({f["path"]: f["content"] for f in draft["files"]})
        if rejected:
            return {"success": False, "error": "静态自检剔除: " + "; ".join(rejected)}
        if not clean:
            return {"success": False, "error": "静态自检后无剩余文件"}
        draft["files"] = [{"path": k, "content": v} for k, v in clean.items()]
        draft["self_check"] = {"rejected": rejected}
        draft["self_verify"] = {"red": check,
                               "green": sandbox.green_check() if allow_green else None,
                               "run_tests_calls": sandbox.run_tests_calls,
                               "tool_stats": dict(sandbox.tool_stats)}
        draft["agentic"] = True
        draft["model"] = model or draft.get("model")
        draft["feedback_sha256"] = (hashlib.sha256(feedback.encode("utf-8")).hexdigest()[:16]
                                    if feedback else None)
        return {"success": True, "submitted": True, "draft": draft}

    messages = [{"role": "user", "content":
                 _SYSTEM_PROMPT + "\n\n" + _user_prompt(
                     task, spec_context=spec_context, docs_context=docs_context,
                     repo_hint=repo_hint, feedback=feedback)}]
    tools = _tool_definitions(allow_green)

    t0 = time.time()
    total_cost = 0.0
    turns = 0
    result: Optional[dict] = None
    try:
        for turn in range(max_turns):
            turns = turn + 1
            elapsed = time.time() - t0
            if elapsed > max_duration:
                logger.warning(f"[spec_test_agent] 全局超时 ({elapsed:.0f}s > {max_duration:.0f}s)")
                break
            text, tool_calls, cost, _pt, _ct = call_fn(messages, tools)
            total_cost += float(cost or 0.0)
            if not tool_calls:
                messages.append({"role": "assistant", "content": text or ""})
                messages.append({"role": "user", "content":
                                 "请使用工具：读仓库 → WriteTest → RunTests 确认跑红 → Submit。"})
                continue
            from .agent_loop import _assistant_message
            messages.append(_assistant_message(tool_calls, text or "", provider))
            submitted = None
            aborted = None
            for tc in tool_calls:
                res = _run(tc.get("name", ""), tc.get("input") or {})
                if res.get("aborted"):
                    aborted = res
                if res.get("submitted"):
                    submitted = res
                messages.append({
                    "role": "tool", "tool_call_id": tc.get("id", ""),
                    "content": json.dumps(res, ensure_ascii=False)[:_MAX_TOOL_OUTPUT],
                })
            if aborted is not None:
                logger.info(f"[spec_test_agent] Abort: {aborted.get('reason')}")
                result = None
                break
            if submitted is not None:
                if submitted.get("success"):
                    draft = submitted["draft"]
                    draft["cost_usd"] = round(total_cost, 6)
                    draft["cost_source"] = "metering_delta"
                    draft["latency_ms"] = round((time.time() - t0) * 1000, 1)
                    draft["drafted_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                    draft["agentic_turns"] = turns
                    result = draft
                    break
                # Submit 失败：留在循环里，让模型带错误继续修正
                continue
        else:
            logger.warning(f"[spec_test_agent] 达到最大轮数 ({max_turns})，未交付")
    except Exception as e:  # noqa: BLE001 - fail-open（ADR-012 约束）
        logger.warning(f"[spec_test_agent] 会话异常，fail-open: {type(e).__name__}: {e}")
        result = None
    finally:
        sandbox.cleanup()

    if result is not None:
        logger.info(f"[spec_test_agent] 交付: {len(result.get('files') or [])} 文件 / "
                    f"{turns} 轮 / {len(sandbox.tool_stats)} 类工具 / "
                    f"${total_cost:.4f}")
    return result
