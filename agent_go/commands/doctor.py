"""doctor 环境自检子命令（注册器模式 ADR-021，由 cli._discover_subcommands 自动发现）。

六项自检：
  ① config.json 结构与必填键 plan_api.base_url（硬项）
  ② git 可用 + 当前目录在 git 工作树内（硬项）
  ③ orca 可用性与版本（软项：unavailable 不影响退出码）
  ④ effects 队列 pending 计数（信息项，参照 commands/effects.py 的读取方式）
  ⑤ AGENT_GO_DIR 所在盘剩余空间 <2GB 告警（硬项：告警即失败）
  ⑥ stale 任务清点（ISSUE-71，软项：只列出不自动删，附安全处置指引）

退出码（agent_go.exit_codes 语义）：硬项全过 EX_OK=0；任一硬项失败 EX_ERROR=1。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from ..exit_codes import EX_ERROR, EX_OK

DISK_WARN_FREE_BYTES = 2 * 1024 ** 3  # 2GB
HARD_CHECKS = ("config", "git", "disk")


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "doctor", help="环境自检：config/git/orca/effects队列/磁盘水位")
    parser.add_argument("--json", dest="json_mode", action="store_true",
                        help="机器可读 JSON 输出")
    dispatch_map["doctor"] = cmd_doctor


def _run_cmd(argv, timeout=10):
    """跑一条外部命令，返回 (ok, detail)；异常/超时/非零退出均算失败。"""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)[:200]
    if proc.returncode != 0:
        out = (proc.stderr or proc.stdout or "").strip()
        return False, (out[:200] or "exit=%d" % proc.returncode)
    return True, (proc.stdout or proc.stderr or "").strip()[:200]


def _load_config(agent_go_dir):
    """返回 (status, detail, data)；data 仅在成功解析为 dict 时非空。"""
    path = Path(agent_go_dir) / "config.json"
    if not path.is_file():
        return "fail", "config.json 不存在: %s" % path, {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return "fail", "config.json 不可读: %s" % exc, {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return "fail", "config.json 不是合法 JSON: %s" % exc, {}
    if not isinstance(data, dict):
        return "fail", "config.json 顶层不是 JSON 对象", {}
    plan_api = data.get("plan_api")
    if not isinstance(plan_api, dict) or not plan_api.get("base_url"):
        return "fail", "缺少必填键 plan_api.base_url", {}
    return "pass", "config.json 可读且含 plan_api.base_url", data


def check_config(agent_go_dir):
    status, detail, _data = _load_config(agent_go_dir)
    return status, detail


def check_git():
    ok, detail = _run_cmd(["git", "--version"])
    if not ok:
        return "fail", "git 命令不可用: %s" % detail
    ok_tree, detail_tree = _run_cmd(["git", "rev-parse", "--is-inside-work-tree"])
    if not ok_tree or detail_tree.strip().lower() != "true":
        return "fail", "当前目录不在 git 工作树内"
    return "pass", detail


def check_orca():
    ok, detail = _run_cmd(["orca", "--version"])
    if not ok:
        return "unavailable", "orca 不可用（软项）: %s" % detail
    return "pass", detail


def check_effects(config_data):
    """参照 commands/effects.py：effects.pending(config=...) 读取，fail-open 计数。"""
    from .. import effects as effects_mod
    cfg = config_data if isinstance(config_data, dict) else {}
    try:
        rows = effects_mod.pending(config=cfg)
    except Exception as exc:  # noqa: BLE001 — 队列计数为信息项，不判硬失败
        return "warn", "effects 队列读取失败（忽略）: %s" % exc
    return "pass", "effects.pending=%d" % len(rows)


def check_disk(agent_go_dir):
    """磁盘水位：剩余 <2GB 告警；按硬项语义，告警即失败。"""
    try:
        usage = shutil.disk_usage(str(Path(agent_go_dir)))
    except OSError as exc:
        return "fail", "磁盘水位检测失败: %s" % exc
    free_gb = usage.free / 1024 ** 3
    if usage.free < DISK_WARN_FREE_BYTES:
        return "fail", "磁盘剩余 %.2fGB < 2GB，请清理后再运行" % free_gb
    return "pass", "磁盘剩余 %.2fGB" % free_gb


STALE_GUIDANCE = (
    "处置: agent_go clean --stale（仅标记 stale_aborted，不删目录；"
    "活任务与 .preserved/.adopted 现场自动跳过）"
)


def check_stale_tasks(agent_go_dir, config_data=None):
    """ISSUE-71：stale 任务清点（软项，只列出不自动删）。

    判据：记录的进程已不存在或心跳超期（阈值 config.lease.stale_minutes，默认 30）。
    发现 stale 时 status=warn（不影响退出码），detail 附安全处置指引。
    """
    from ..lease import scan_stale_tasks, stale_threshold_minutes
    cfg = config_data if isinstance(config_data, dict) else {}
    threshold = stale_threshold_minutes(cfg)
    try:
        rows = scan_stale_tasks(agent_go_dir, threshold)
    except Exception as exc:  # noqa: BLE001 — 巡检项不判硬失败
        return "warn", "stale 任务扫描失败（忽略）: %s" % exc
    if not rows:
        return "pass", "stale任务=0（阈值 %d 分钟）" % threshold
    ids = ", ".join(r["task_id"] for r in rows[:5])
    more = " …共%d个" % len(rows) if len(rows) > 5 else ""
    return "warn", "stale任务=%d: %s%s（阈值 %d 分钟；%s）" % (
        len(rows), ids, more, threshold, STALE_GUIDANCE)


def run_checks(agent_go_dir):
    """执行六项自检，返回 [{"check", "status", "detail"}, ...]（固定顺序）。"""
    results = []
    status, detail, data = _load_config(agent_go_dir)
    results.append({"check": "config", "status": status, "detail": detail})
    status, detail = check_git()
    results.append({"check": "git", "status": status, "detail": detail})
    status, detail = check_orca()
    results.append({"check": "orca", "status": status, "detail": detail})
    status, detail = check_effects(data)
    results.append({"check": "effects", "status": status, "detail": detail})
    status, detail = check_disk(agent_go_dir)
    results.append({"check": "disk", "status": status, "detail": detail})
    status, detail = check_stale_tasks(agent_go_dir, data)
    results.append({"check": "stale_tasks", "status": status, "detail": detail})
    return results


def all_hard_pass(results):
    """硬项（config/git/disk）全 pass 才算过；orca/effects 为软/信息项。"""
    return all(r["status"] == "pass"
               for r in results if r["check"] in HARD_CHECKS)


def cmd_doctor(args) -> None:
    import sys

    from ..config import AGENT_GO_DIR
    from ..console import _LazyConsole

    console = _LazyConsole()
    agent_go_dir = getattr(args, "agent_go_dir", None) or AGENT_GO_DIR
    results = run_checks(agent_go_dir)
    ok = all_hard_pass(results)

    if getattr(args, "json_mode", False):
        console.data({"ok": ok, "checks": results})
    else:
        icons = {"pass": "✓", "fail": "✗", "unavailable": "-", "warn": "!"}
        for r in results:
            console.print("[%s] %s: %s — %s" % (
                icons.get(r["status"], "?"), r["check"], r["status"], r["detail"]))
        console.print("doctor: %s" % ("全部硬项通过" if ok else "存在硬项失败"))

    sys.exit(EX_OK if ok else EX_ERROR)
