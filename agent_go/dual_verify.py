"""U4 双验证（dual verification）— 事后独立复核 harness（roadmap §7.16 U4；默认关，不进执行主链路）。

定位：对**已完成任务**用第二 oracle（ADR-012 spec-to-test 的冻结验收测试）做独立复核，
产出主验证 vs 独立复跑的一致/分歧报告。**不改变 run/resume/verify 主链路任何行为**——
它是观察面工具（供 CLI/web/eval 事后消费），主验证结论只读 meta.json，不 import
executor/pipeline（与 cross_judge.py 同款的「包外工具风格但放包内」）。

``judge != candidate`` 铁律（docs/roadmap.md §1.1a / P10：同源审查是「回响」，全自主
merge 前必须有不同源独立验证兜底）在本模块的落实：

1. **复核用原始冻结测试**：从 ``<task_dir>/acceptance/``（spec_test 冻结产物，canonical
   存储含 sha256 manifest）取测试文件与验收命令，stage 前校验 sha256——不消费 worker
   自报的验证输出，也不使用 worktree 里可能被 worker 改动过的测试副本（护栏①的复跑侧）。
2. **复核用干净环境**：独立临时目录（复制候选代码 + 覆盖回冻结版测试）+ 剥除敏感环境
   变量的沙箱 env + 资源上限（复用 tools/jev_triage.py --probe 与 executor 验证链的
   安全思路；因约束不 import executor，本模块内持等价实现）。
3. **命令安全门禁复用**：``utils._is_safe_verification_command``——不安全命令拒绝执行
   并记录（rejected + reject_reason），绝不降级 shell=True。

verdict 枚举语义（disagree_* 即「假成功/假失败」嫌疑，是 L2 门 false-success 的直接证据源）：

- ``agree_pass``      主验证过 ∧ 独立复跑过（一致通过）
- ``agree_fail``      主验证失败 ∧ 独立复跑失败（一致失败）
- ``disagree_pass``   主验证过 ∧ 独立复跑失败 = **假成功嫌疑**（U6 放行门 false-success 计数）
- ``disagree_fail``   主验证失败 ∧ 独立复跑通过 = **假失败嫌疑**（误杀正确产出）
- ``oracle_absent``   任务无冻结验收测试（spec_test 未启用/未冻结）——不算失败
- ``blocked``         oracle 在但无法完成独立复跑（meta 不可读/无候选代码/命令全被拒/
                       冻结件完整性不符/仅超时无确定性失败）——不可判，不冒充一致

聚合口径（``summarize``）：``false_success_rate = disagree_pass / 主验证判过的可比较任务数``
（分母为 0 时记 None，不冒充 0，与 draft_cost 的「不可得」口径一致）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .spec_test import FILES_DIRNAME, _safe_rel_path, acceptance_root, cfg as _spec_cfg, load_manifest
from .utils import _is_safe_verification_command

logger = logging.getLogger("agent_go.dual_verify")

#: verdict 全集（枚举顺序即语义分组：一致/分歧/无 oracle/不可判）
VERDICTS = ("agree_pass", "agree_fail", "disagree_pass", "disagree_fail", "oracle_absent", "blocked")

#: 可比较（主验证与独立复跑都拿到了确定性结论）的 verdict 子集
_COMPARABLE = ("agree_pass", "agree_fail", "disagree_pass", "disagree_fail")

#: 单条命令默认超时（秒）——与 tools/jev_triage.py --probe 的默认值对齐
DEFAULT_COMMAND_TIMEOUT = 300.0

# 剥离冗余 cd <dir> && 前缀（与 utils._is_safe_verification_command / executor._run_verification_cmd 一致）
_CD_PREFIX_RE = re.compile(r"^cd\s+\S+\s*(&&|;|&)\s*")

# 候选代码复制时排除的目录/文件（大体积缓存与 git 元数据不进沙箱；.git 在 worktree 中是文件，同样被匹配）
_CODE_IGNORE = shutil.ignore_patterns(
    ".git",
    "__pycache__",
    "*.pyc",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "venv",
    "node_modules",
)

# 沙箱 env 剥除的敏感关键词（与 executor._build_sandbox_env 同款：复跑命令会执行候选代码，不得接触密钥）
_SENSITIVE_ENV_KEYWORDS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "PRIVATE_KEY")


def _sandbox_env() -> dict[str, str]:
    """独立复跑用的沙箱环境变量：宿主 env 剥除敏感键（含 AGENT_GO_API_KEY 例外剔除）。"""
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(s in upper for s in _SENSITIVE_ENV_KEYWORDS):
            continue  # AGENT_GO_ 前缀也不豁免：候选代码不得接触任何密钥
        env[key] = value
    env.setdefault("PATH", os.defpath)
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # 不在沙箱留 __pycache__，保持环境干净
    return env


def _apply_resource_limits() -> None:  # pragma: no cover - 平台相关（POSIX）
    """子进程 preexec_fn：ulimit 资源上限（与 executor 验证链同参数；非 POSIX 平台静默跳过）。"""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (60, 60))  # CPU 60s
        resource.setrlimit(resource.RLIMIT_FSIZE, (50 * 1024 * 1024,) * 2)  # 文件 50MB
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))  # fd 256
    except (ValueError, OSError, ImportError):
        pass


def _read_meta(task_dir: Path) -> dict[str, Any]:
    """只读 meta.json（缺失/损坏 → 空 dict；绝不 import executor/pipeline）。"""
    try:
        data = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _main_verified_from_meta(meta: dict[str, Any]) -> Optional[bool]:
    """主验证结论：meta.json results 全部子任务 verify_ok=True（all-or-nothing，与 bench 交付口径一致）。

    无 results（meta 缺失/损坏/空）→ None（主验证结论不可读，不可比较）。
    """
    results = [r for r in (meta.get("results") or []) if isinstance(r, dict)]
    if not results:
        return None
    return all(r.get("verify_ok") is True for r in results)


def _resolve_code_dir(meta: dict[str, Any], explicit: Optional[str] = None) -> Optional[Path]:
    """解析候选代码目录：显式传入优先，否则取 meta results 里首个仍存在的 worktree。

    completed 的 worktree 通常已被清理（清理只保留失败/阻塞的），能取到哪个用哪个——
    复核对象是「该 worktree 里的候选实现」；全都不存在 → None（调用方按 blocked 处理）。
    """
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_dir() else None
    results = [r for r in (meta.get("results") or []) if isinstance(r, dict)]
    for want_completed in (True, False):
        for r in results:
            if bool(r.get("status") == "completed") != want_completed:
                continue
            wt = str(r.get("worktree") or "")
            if wt and Path(wt).is_dir():
                return Path(wt)
    return None


def _stage_frozen(
    sandbox: Path, task_dir: Path, manifest: dict[str, Any], config: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """把 canonical 冻结测试 stage 进沙箱（覆盖候选副本，即护栏①的复跑侧），并校验 sha256。

    返回 ``{frozen_dir, staged, integrity_errors}``；integrity_errors 非空 = 冻结存储被改动
    （复核对象不再是「原始冻结测试」）→ 调用方按 blocked 处理，不冒充独立复核。
    """
    frozen_dir = str(manifest.get("frozen_dir") or _spec_cfg(config).get("frozen_dir") or "").strip("/")
    files_root = acceptance_root(task_dir) / FILES_DIRNAME
    staged = 0
    integrity_errors: list[str] = []
    for item in manifest.get("files") or []:
        rel = _safe_rel_path(str(item.get("path") or ""))
        if not rel:
            continue
        src = files_root / rel
        try:
            data = src.read_bytes()
        except OSError:
            integrity_errors.append(f"{rel}: 冻结件文件缺失")
            continue
        expect_sha = str(item.get("sha256") or "")
        if expect_sha and hashlib.sha256(data).hexdigest() != expect_sha:
            integrity_errors.append(f"{rel}: sha256 与 manifest 不一致")
            continue
        dst = sandbox / frozen_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        staged += 1
    return {"frozen_dir": frozen_dir, "staged": staged, "integrity_errors": integrity_errors}


def _run_command(command: str, cwd: Path, timeout: float) -> dict[str, Any]:
    """在沙箱 cwd 执行单条冻结验收命令（shlex argv，不 shell=True；&& 链短路逐段执行）。

    返回 per-command 记录：安全拒绝 → ``rejected/reject_reason``；超时 → ``timed_out`` 且
    exit_code=None（不可判）；执行异常 → exit_code=None（环境级）。
    """
    cmd = _CD_PREFIX_RE.sub("", command.strip()).strip()
    record: dict[str, Any] = {
        "command": cmd[:200],
        "exit_code": None,
        "timed_out": False,
        "duration_ms": 0,
        "stdout_tail": "",
        "stderr_tail": "",
    }
    safe, reason = _is_safe_verification_command(cmd)
    if not safe:
        record["rejected"] = True
        record["reject_reason"] = reason
        logger.warning(f"[dual_verify] 拒绝不安全验收命令: {cmd[:120]}（{reason}）")
        return record

    started = time.time()
    exit_code = 0
    stdout_buf, stderr_buf = "", ""
    try:
        # && 链逐段执行 + 短路（与 utils._is_safe_verification_command 的拆分校验、
        # executor._run_verification_cmd 的执行语义一致）
        for part in [p.strip() for p in cmd.split("&&") if p.strip()]:
            proc = subprocess.run(
                shlex.split(part),
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_sandbox_env(),
                preexec_fn=_apply_resource_limits,
            )
            exit_code = proc.returncode
            stdout_buf += proc.stdout or ""
            stderr_buf += proc.stderr or ""
            if exit_code != 0:
                break
        record["exit_code"] = exit_code
    except subprocess.TimeoutExpired:
        record["timed_out"] = True
        record["exit_code"] = None
        logger.warning(f"[dual_verify] 验收命令复跑超时 ({timeout:.0f}s): {cmd[:120]}")
    except (FileNotFoundError, OSError, ValueError) as exc:
        record["exit_code"] = None
        record["error"] = f"{type(exc).__name__}: {exc}"
        logger.warning(f"[dual_verify] 验收命令无法执行: {cmd[:120]}（{type(exc).__name__}）")
    record["duration_ms"] = round((time.time() - started) * 1000)
    record["stdout_tail"] = stdout_buf[-600:]
    record["stderr_tail"] = stderr_buf[-600:]
    return record


def _decide_verdict(main_verified: bool, independent_pass: bool) -> str:
    """主验证 × 独立复跑 → verdict（分歧方向即嫌疑类型）。"""
    if main_verified and independent_pass:
        return "agree_pass"
    if main_verified:
        return "disagree_pass"  # 假成功嫌疑
    return "agree_fail" if not independent_pass else "disagree_fail"  # 假失败嫌疑


def run_dual_verify(
    task_dir: Path,
    config: Optional[dict[str, Any]] = None,
    *,
    code_dir: Optional[str] = None,
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
) -> dict[str, Any]:
    """对已完成任务做第二 oracle 独立复核（冻结验收测试在独立临时环境复跑）。

    Args:
        task_dir: 任务目录（含 meta.json 与 acceptance/ 冻结产物）
        config: 可选 config dict（仅用于 frozen_dir 兜底；复核不 gate 在 spec_test.enabled 上——
                事后视角只关心「oracle 是否存在」，与当下配置无关）
        code_dir: 显式候选代码目录（默认从 meta results 的 worktree 解析）
        timeout: 单条命令超时（秒）

    Returns:
        结构化报告 dict：``{oracle_present, tests_run, independent_pass, main_verified,
        verdict, command_results, ...}``（verdict 语义见模块头）。
    """
    task_dir = Path(task_dir)
    report: dict[str, Any] = {
        "task_dir": str(task_dir),
        "task_id": task_dir.name,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "oracle_present": False,
        "tests_run": 0,
        "independent_pass": None,
        "main_verified": None,
        "verdict": "blocked",
        "blocked_reason": "",
        "command_results": [],
    }

    if not task_dir.is_dir():
        report["blocked_reason"] = "任务目录不存在"
        return report

    # a. 找冻结验收测试（spec_test 产物）；无 → oracle absent（不算失败）
    manifest = load_manifest(task_dir)
    commands = [str(c) for c in (manifest.get("commands") or []) if str(c).strip()] if manifest else []
    meta = _read_meta(task_dir)
    report["main_verified"] = _main_verified_from_meta(meta)
    if not manifest or not commands:
        report["verdict"] = "oracle_absent"
        return report
    report["oracle_present"] = True
    report["oracle"] = {
        "source": str(manifest.get("source") or ""),
        "reviewed": bool(manifest.get("reviewed")),
        "frozen_at": str(manifest.get("frozen_at") or ""),
        "files": len(manifest.get("files") or []),
        "commands": len(commands),
    }

    # c 的左半边：主验证结论必须可读，否则无法比较
    if report["main_verified"] is None:
        report["blocked_reason"] = "meta.json 缺失/无 results，主验证结论不可读"
        return report

    # b-1. 安全门禁：不安全命令拒绝并记录（不执行）；全被拒 → 无可复跑命令
    runnable: list[str] = []
    for cmd in commands:
        safe, reason = _is_safe_verification_command(_CD_PREFIX_RE.sub("", cmd.strip()).strip())
        if safe:
            runnable.append(cmd)
        else:
            report["command_results"].append(
                {
                    "command": cmd[:200],
                    "exit_code": None,
                    "timed_out": False,
                    "rejected": True,
                    "reject_reason": reason,
                }
            )
            logger.warning(f"[dual_verify] 拒绝不安全验收命令: {cmd[:120]}（{reason}）")
    if not runnable:
        report["blocked_reason"] = "全部验收命令未过安全门禁，无可复跑命令"
        return report

    # b-2. 候选代码来源
    code_src = _resolve_code_dir(meta, code_dir)
    if code_src is None:
        report["blocked_reason"] = "无可用的候选代码目录（worktree 已清理且未显式提供 code_dir）"
        return report
    report["code_dir"] = str(code_src)

    # b-3. 独立临时环境：复制候选代码 → 覆盖回 canonical 冻结测试 → 复跑
    try:
        with tempfile.TemporaryDirectory(prefix="agent_go-dual-verify-") as tmp:
            sandbox = Path(tmp)
            shutil.copytree(code_src, sandbox, dirs_exist_ok=True, ignore=_CODE_IGNORE)
            staged = _stage_frozen(sandbox, task_dir, manifest, config)
            report["frozen_staged"] = staged
            if staged["integrity_errors"] or staged["staged"] == 0:
                report["blocked_reason"] = "冻结件完整性不符: " + "; ".join(
                    staged["integrity_errors"] or ["无文件可 stage"]
                )
                return report
            for cmd in runnable:
                report["command_results"].append(_run_command(cmd, sandbox, timeout))
    except (shutil.Error, OSError) as exc:
        report["blocked_reason"] = f"独立环境构建失败: {type(exc).__name__}: {exc}"[:200]
        return report

    # b-4/c/d. 汇总独立复跑结论并与主验证对比
    executed = [r for r in report["command_results"] if not r.get("rejected")]
    report["tests_run"] = len(executed)
    hard_fail = any(r.get("exit_code") not in (0, None) for r in executed)
    not_run = any(r.get("exit_code") is None and not r.get("timed_out") for r in executed)
    soft_timeout = (not hard_fail) and any(r.get("timed_out") for r in executed)
    if not executed or not_run:
        report["blocked_reason"] = "存在未能执行的命令（环境级错误），复跑不完整"
        return report
    if soft_timeout:
        # 与 jev_triage --probe 的判读一致：仅超时无确定性失败 → 不可判，不冒充分歧
        report["blocked_reason"] = "复跑仅超时、无确定性失败，不可判"
        return report
    report["independent_pass"] = not hard_fail
    report["verdict"] = _decide_verdict(bool(report["main_verified"]), bool(report["independent_pass"]))
    if report["verdict"].startswith("disagree"):
        logger.warning(
            f"[dual_verify] {report['task_id']}: {report['verdict']}"
            f"（主验证={'过' if report['main_verified'] else '失败'}, "
            f"独立复跑={'过' if report['independent_pass'] else '失败'}）"
        )
    return report


def summarize(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合多任务复核报告 → disagree 率与 false_success_rate（供 U6 放行门消费）。

    口径：``comparable`` = verdict 落在 agree_*/disagree_* 的任务（主验证与复跑都有结论）；
    ``false_success_rate`` = disagree_pass / comparable 中主验证判过的任务数（假成功占
    「已放行」的比例——U6 门 false-success≤2% 的直接分母）；分母为 0 记 None 不冒充 0。
    """
    reports = [r for r in (reports or []) if isinstance(r, dict)]
    counts = {v: 0 for v in VERDICTS}
    unknown = 0
    for r in reports:
        verdict = r.get("verdict")
        if verdict in counts:
            counts[verdict] += 1
        else:
            unknown += 1
    comparable = [r for r in reports if r.get("verdict") in _COMPARABLE]
    disagree = [r for r in comparable if str(r.get("verdict", "")).startswith("disagree")]
    main_pass = [r for r in comparable if r.get("main_verified")]
    main_fail = [r for r in comparable if not r.get("main_verified")]
    false_success, false_failure = counts["disagree_pass"], counts["disagree_fail"]

    def _rate(num: int, den: list[dict[str, Any]]) -> Optional[float]:
        return round(num / len(den), 4) if den else None

    return {
        "total": len(reports),
        "verdict_counts": counts,
        "unknown_verdicts": unknown,
        "oracle_present": sum(1 for r in reports if r.get("oracle_present")),
        "comparable": len(comparable),
        "disagree": len(disagree),
        "disagree_rate": _rate(len(disagree), comparable),
        "false_success": false_success,
        "false_success_rate": _rate(false_success, main_pass),
        "false_failure": false_failure,
        "false_failure_rate": _rate(false_failure, main_fail),
        # 分歧任务索引（事后复盘入口）
        "disagree_refs": [{"task_id": r.get("task_id", ""), "verdict": r.get("verdict", "")} for r in disagree],
    }


__all__ = [
    "DEFAULT_COMMAND_TIMEOUT",
    "VERDICTS",
    "run_dual_verify",
    "summarize",
]
