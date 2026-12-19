"""任务租约与 stale 检测/安全回收（ISSUE-71）。

问题：并发会话遗留的 ~/.agent_go/task-* 任务目录长期停留在 EXECUTING
（宿主进程已死、无租约无回收），污染 trust 统计与 doctor 巡检读数。

机制：
- 租约文件 {task_dir}/lease.json：任务启动时写入（pid + started_at + heartbeat），
  pipeline 运行期由心跳线程周期刷新（与 heartbeat 文件同周期）；进程异常退出
  （SIGKILL）后租约遗留为过期租约——这正是 stale 检测的证据。
- stale 判据（list 标注 / trust 排除，ISSUE 验收口径「或」）：
    记录的进程已不存在（pid 消失）或 心跳时间超期（阈值可配置，默认 30 分钟）。
- 安全清理判据（clean --stale，比标注更严格，取「且」）：进程已死 **且** 心跳超期
    才标记为 stale_aborted（归档语义：只标记不删除，保留账本与现场）；活进程
    （pid 存活或持有 .task.lock）绝不误判；.preserved/.adopted 现场一律跳过。

约束：
- 零新增第三方依赖（os.kill(pid,0) 探活、fcntl 试锁均为 stdlib）。
- recover 既有语义不变：本模块只读判活 + 标记状态，不动 worktree / results。
- meta.json 是唯一事实源：清理 = 原子改写 meta.status → stale_aborted，
  与 cli._cleanup_stale_tasks 的既有标记约定一致（bench/resume 已识别该状态）。

配置：lease.stale_minutes（默认 30）——list/doctor/trust/clean 共用同一阈值。
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from . import config as _config
from . import status as _status

logger = logging.getLogger(__name__)

LEASE_FILE = "lease.json"
DEFAULT_STALE_MINUTES = 30

__all__ = [
    "LEASE_FILE", "DEFAULT_STALE_MINUTES",
    "write_lease", "touch_lease", "read_lease", "remove_lease",
    "pid_alive", "liveness_timestamp", "stale_threshold_minutes",
    "stale_info", "is_stale_task_dir", "scan_stale_tasks",
    "exclude_stale_task_dirs", "cleanup_stale_tasks",
]


# ── 租约读写 ─────────────────────────────────────────────────


def _lease_path(task_dir: Path) -> Path:
    return Path(task_dir) / LEASE_FILE


def _save_atomic(path: Path, data: dict[str, Any]) -> None:
    """原子写 JSON：先写 .tmp 再 rename（POSIX 原子性，与 meta.json 同款）。"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def write_lease(task_dir: Path, pid: Optional[int] = None) -> dict[str, Any]:
    """写/接管任务租约：run 建目录后首次写入，resume/pipeline 入口用新 pid 覆盖。

    进程异常退出后本文件遗留（心跳字段冻结），成为 stale 检测的过期租约证据。
    """
    now = time.time()
    lease = {
        "pid": int(pid if pid is not None else os.getpid()),
        "started_at": datetime.now().isoformat(),
        "heartbeat": now,
    }
    _save_atomic(_lease_path(task_dir), lease)
    return lease


def touch_lease(task_dir: Path) -> bool:
    """刷新租约心跳（心跳线程周期调用）。无租约时不补写（归属 run/pipeline 入口）。"""
    path = _lease_path(task_dir)
    try:
        lease = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(lease, dict):
            return False
        lease["heartbeat"] = time.time()
        _save_atomic(path, lease)
        return True
    except (OSError, ValueError):
        return False


def read_lease(task_dir: Path) -> Optional[dict[str, Any]]:
    """读租约；不存在或非法返回 None。"""
    try:
        lease = json.loads(_lease_path(task_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return lease if isinstance(lease, dict) else None


def remove_lease(task_dir: Path) -> None:
    """正常/中断退出路径移除租约（SIGKILL 后自然遗留为过期租约）。"""
    try:
        _lease_path(task_dir).unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.debug("[lease] 移除失败（忽略）: %s", e)


# ── 判活原语 ─────────────────────────────────────────────────


def pid_alive(pid: Any) -> Optional[bool]:
    """探活：True=存活 / False=已死 / None=无法判定（非法 pid 或非 POSIX 平台）。

    os.kill(pid, 0) 只检查信号可达性不杀进程；EPERM（他人进程）视为存活。
    非 POSIX 平台回退心跳判活（项目运行时为 POSIX，Windows 仅尽力而为）。
    """
    if os.name != "posix":
        return None
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def liveness_timestamp(task_dir: Path) -> float:
    """判活时间戳：租约心跳字段 → 租约 mtime → heartbeat 文件 mtime → meta.json mtime。

    与 cli._stale_liveness_ts 同口径并向前兼容：无租约的旧任务目录回退既有文件判活。
    """
    task_dir = Path(task_dir)
    lease = read_lease(task_dir)
    if lease:
        hb = lease.get("heartbeat")
        if isinstance(hb, (int, float)) and hb > 0:
            return float(hb)
        try:
            return _lease_path(task_dir).stat().st_mtime
        except OSError:
            pass
    hb_path = task_dir / "heartbeat"
    if hb_path.exists():
        try:
            return hb_path.stat().st_mtime
        except OSError:
            pass
    meta_path = task_dir / "meta.json"
    try:
        return meta_path.stat().st_mtime
    except OSError:
        return 0.0


def _task_lock_held(task_dir: Path) -> bool:
    """试锁 .task.lock：加不上 = 有活进程正持有（run/resume/recover 互斥锁）→ 拒绝清理。"""
    lock_path = Path(task_dir) / ".task.lock"
    try:
        import fcntl
    except ImportError:  # pragma: no cover - POSIX 是受支持运行时
        return False
    try:
        f = lock_path.open("a+", encoding="utf-8")
    except OSError:
        return False
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        f.close()
        return True
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    f.close()
    return False


def stale_threshold_minutes(config: Optional[dict[str, Any]] = None) -> int:
    """stale 心跳超期阈值（分钟）：config["lease"]["stale_minutes"]，默认 30。"""
    try:
        cfg = config if isinstance(config, dict) else _config.load_config()
        lease_cfg = cfg.get("lease") or {}
        if not isinstance(lease_cfg, dict):
            return DEFAULT_STALE_MINUTES
        raw = lease_cfg.get("stale_minutes")
        if not isinstance(raw, (int, str)) or isinstance(raw, bool):
            return DEFAULT_STALE_MINUTES
        minutes = int(raw)
    except (OSError, ValueError, TypeError, AttributeError):
        return DEFAULT_STALE_MINUTES
    return minutes if minutes > 0 else DEFAULT_STALE_MINUTES


# ── stale 判定 ───────────────────────────────────────────────


def _is_active_candidate(meta: dict[str, Any]) -> bool:
    """stale 候选：meta 状态为「运行中」口径。

    - canonical EXECUTING（含 legacy running/executing/interrupted 归一）
    - raw stale_aborted 已是既有 stale 标记 → 不再重复判定（幂等）
    - PAUSED 是用户主动暂停，不算僵尸
    """
    raw = str(meta.get("status") or "").strip()
    if raw == "stale_aborted" or meta.get("stale_aborted_at"):
        return False
    if _status.normalize_task_status(raw, meta) == "EXECUTING":
        return True
    # 无 schema_version 的旧目录 normalize 走 LEGACY_STATUS_MAP，已覆盖；
    # 真正无法识别的 raw（unknown/空）不判候选，避免误伤。
    return False


def stale_info(task_dir: Path, threshold_minutes: Optional[int] = None,
               now: Optional[float] = None) -> dict[str, Any]:
    """单任务 stale 判定（只读，不改状态）。

    判据（ISSUE-71「或」口径）：记录的进程已不存在 **或** 心跳超期。
    返回 {"stale": bool, "candidate": bool, "reasons": [str],
          "pid_alive": bool|None, "heartbeat_age_min": float|None,
          "has_lease": bool, "threshold_minutes": int}
    """
    task_dir = Path(task_dir)
    if threshold_minutes is None:
        threshold_minutes = stale_threshold_minutes()
    now = now if now is not None else time.time()

    info: dict[str, Any] = {
        "stale": False, "candidate": False, "reasons": [],
        "pid_alive": None, "heartbeat_age_min": None,
        "has_lease": False, "threshold_minutes": threshold_minutes,
    }
    meta_path = task_dir / "meta.json"
    if not meta_path.exists():
        return info
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return info
    if not isinstance(meta, dict) or not _is_active_candidate(meta):
        return info
    info["candidate"] = True

    lease = read_lease(task_dir)
    info["has_lease"] = lease is not None
    if lease and "pid" in lease:
        alive = pid_alive(lease.get("pid"))
        info["pid_alive"] = alive
        if alive is False:
            info["reasons"].append("进程已不存在(pid=%s)" % lease.get("pid"))

    hb_ts = liveness_timestamp(task_dir)
    if hb_ts > 0:
        age_min = max(0.0, (now - hb_ts) / 60.0)
        info["heartbeat_age_min"] = round(age_min, 1)
        if age_min > threshold_minutes:
            info["reasons"].append("心跳超期 %.0f 分钟 > 阈值 %d 分钟" % (age_min, threshold_minutes))

    info["stale"] = bool(info["reasons"])
    return info


def is_stale_task_dir(task_dir: Path, threshold_minutes: Optional[int] = None,
                      now: Optional[float] = None) -> bool:
    """trust/list 口径的 stale 判断（含已标记 stale_aborted 的任务）。"""
    task_dir = Path(task_dir)
    meta_path = task_dir / "meta.json"
    if not meta_path.exists():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    if str(meta.get("status") or "").strip() == "stale_aborted" or meta.get("stale_aborted_at"):
        return True
    info = stale_info(task_dir, threshold_minutes, now)
    return bool(info["candidate"] and info["stale"])


# ── 扫描与安全清理 ───────────────────────────────────────────


def scan_stale_tasks(agent_go_dir: Optional[Path] = None,
                     threshold_minutes: Optional[int] = None) -> list[dict[str, Any]]:
    """扫描 task-* 目录，返回 stale 任务清单 [{"task_id", "task_dir", **stale_info}]。"""
    base = Path(agent_go_dir) if agent_go_dir else _config.AGENT_GO_DIR
    out: list[dict[str, Any]] = []
    if not base.exists():
        return out
    for task_dir in sorted(base.glob("task-*")):
        if not task_dir.is_dir():
            continue
        info = stale_info(task_dir, threshold_minutes)
        if info["candidate"] and info["stale"]:
            out.append({"task_id": task_dir.name, "task_dir": str(task_dir), **info})
    return out


def exclude_stale_task_dirs(task_dirs: list[Path],
                            threshold_minutes: Optional[int] = None,
                            ) -> tuple[list[Path], list[Path]]:
    """从任务目录列表里剔除 stale 任务（trust 统计防僵尸污染）。

    返回 (kept, excluded_stale)。
    """
    if threshold_minutes is None:
        threshold_minutes = stale_threshold_minutes()
    kept, excluded = [], []
    for td in task_dirs:
        if is_stale_task_dir(td, threshold_minutes):
            excluded.append(td)
        else:
            kept.append(td)
    return kept, excluded


def _has_scene_markers(task_dir: Path) -> bool:
    """任务是否带保留现场标记（.preserved / .adopted）——清理一律跳过。"""
    task_dir = Path(task_dir)
    return any(task_dir.glob("*/.preserved")) or any(task_dir.glob("*/.adopted"))


def _cleanup_safe(task_dir: Path, info: dict[str, Any]) -> tuple[bool, str]:
    """安全清理判据（比标注更严格的「且」口径）。

    info 为 stale_info() 的判定结果。任一存活信号命中即拒绝：
    - 记录的 pid 仍存活（活进程绝不误判）
    - 心跳未超期（含无租约时回退 meta mtime 的口径）
    - .task.lock 被活进程持有（覆盖无租约旧任务 + 规划期窗口）
    - .preserved / .adopted 保留现场
    """
    if not info["candidate"]:
        return False, "not_candidate"
    if info["pid_alive"] is True:
        return False, "pid_alive"
    if info["heartbeat_age_min"] is None or info["heartbeat_age_min"] <= info["threshold_minutes"]:
        return False, "heartbeat_fresh"
    if _task_lock_held(task_dir):
        return False, "task_lock_held"
    if _has_scene_markers(task_dir):
        return False, "preserved_or_adopted"
    return True, "dead_process_and_expired_heartbeat"


def cleanup_stale_tasks(agent_go_dir: Optional[Path] = None,
                        threshold_minutes: Optional[int] = None,
                        ) -> dict[str, Any]:
    """安全清理路径（ISSUE-71 ④）：仅处置 进程已死 且 心跳超期 的任务。

    处置 = 归档标记（meta.status → stale_aborted + 原因留档），**不删除目录**：
    - 账本一致：status 收敛为既有终态（bench/resume/list 已识别 stale_aborted）
    - 绝不误删活任务：pid 存活 / .task.lock 持有 / 心跳新鲜 → 一律跳过
    - 跳过 .preserved / .adopted 现场（inspect/orca adopt 的人工现场）
    - 幂等：已标记 stale_aborted 的任务不再重复处置
    - recover 语义不变：results/worktree 不动，resume 仍可接管 stale_aborted 任务

    返回 {"marked": [...], "skipped_preserved": [...], "skipped_live": n,
          "already_marked": n, "scanned": n, "threshold_minutes": n}
    """
    base = Path(agent_go_dir) if agent_go_dir else _config.AGENT_GO_DIR
    if threshold_minutes is None:
        threshold_minutes = stale_threshold_minutes()
    now = time.time()
    result: dict[str, Any] = {
        "marked": [], "skipped_preserved": [], "skipped_live": 0,
        "already_marked": 0, "scanned": 0, "threshold_minutes": threshold_minutes,
    }
    if not base.exists():
        return result
    for task_dir in sorted(base.glob("task-*")):
        if not task_dir.is_dir():
            continue
        meta_path = task_dir / "meta.json"
        if not meta_path.exists():
            continue
        result["scanned"] += 1
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        raw = str(meta.get("status") or "").strip()
        if raw == "stale_aborted" or meta.get("stale_aborted_at"):
            result["already_marked"] += 1
            continue
        info = stale_info(task_dir, threshold_minutes, now)
        # 现场标记优先于一切：哪怕判据全中也不碰（与 clean_task_dirs 同口径）
        if _has_scene_markers(task_dir):
            if info["candidate"] and info["stale"]:
                result["skipped_preserved"].append(task_dir.name)
            continue
        safe, _reason = _cleanup_safe(task_dir, info)
        if not safe:
            if info["candidate"]:
                result["skipped_live"] += 1
            continue
        meta["status"] = "stale_aborted"
        meta["stale_aborted_at"] = now
        meta["stale_reasons"] = info["reasons"]
        try:
            _save_atomic(meta_path, meta)
        except OSError as e:
            logger.warning("[lease] 标记 stale 失败 %s: %s", task_dir.name, e)
            continue
        result["marked"].append(task_dir.name)
        logger.info("[lease] stale 任务已标记: %s（reasons=%s）",
                    task_dir.name, "; ".join(meta["stale_reasons"]))
    return result
