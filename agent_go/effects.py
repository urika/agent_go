"""持久副作用队列（P0，ADR-023）：先落库，后执行。

对照 dsh-superagent 的 Effects/Outbox（见 docs/design/adr/ADR-023）：
外部动作（通知、推送、PR、webhook）在事务/调用点 **入队**，执行成功才删除；
崩溃后由下一次 `drain()`（run/resume 启动或 `agent_go effects drain`）续跑。

设计约束（与仓库纪律一致）：
  - stdlib only（sqlite3），零第三方依赖；
  - **默认关**（config.effects.enabled=false）：关闭时 notify 等调用方走原内联路径，
    行为逐字不变；
  - `(kind, key)` 唯一：同一 key 重复入队只更新 payload（generation+1）并保留队列位置，
    因此"入队成功但进程被杀"不会造成同一消息发送两次；
  - 失败指数退避，`max_attempts` 用尽后置 dead（保留记录供排障，不再重试）；
  - `ordered=True` 的 kind 严格按 seq 顺序执行，失败即停（后续行等下一次 drain），
    用于"同一会话的消息必须保序"这类语义；
  - fail-open：drain 内部任何异常只记日志，绝不向调用方抛。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .config import AGENT_GO_DIR, load_config

logger = logging.getLogger(__name__)

DB_FILENAME = "effects.sqlite3"
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BASE_BACKOFF_SECONDS = 2.0
DEFAULT_MAX_BACKOFF_SECONDS = 300.0

Handler = Callable[[Dict[str, Any], Dict[str, Any]], None]

_handlers: Dict[str, Dict[str, Any]] = {}
_handlers_lock = threading.Lock()
_drain_lock = threading.Lock()


# ── 配置与路径 ───────────────────────────────────────────────


def db_path() -> Path:
    """队列数据库路径（AGENT_GO_DIR 可被测试 monkeypatch）。"""
    return AGENT_GO_DIR / DB_FILENAME


def config_section(config: Optional[dict] = None) -> dict:
    """读取 `effects` 配置段；缺省/非法一律返回默认（默认关）。"""
    cfg = config if isinstance(config, dict) else load_config()
    section = cfg.get("effects") if isinstance(cfg, dict) else None
    if not isinstance(section, dict):
        section = {}
    return {
        "enabled": bool(section.get("enabled", False)),
        "max_attempts": _positive_int(section.get("max_attempts"), DEFAULT_MAX_ATTEMPTS),
        "base_backoff_seconds": _positive_float(
            section.get("base_backoff_seconds"), DEFAULT_BASE_BACKOFF_SECONDS),
        "max_backoff_seconds": _positive_float(
            section.get("max_backoff_seconds"), DEFAULT_MAX_BACKOFF_SECONDS),
        "db_path": str(section.get("db_path") or ""),
    }


def _positive_int(value: Any, fallback: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return fallback
    return n if n > 0 else fallback


def _positive_float(value: Any, fallback: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return fallback
    return n if n > 0 else fallback


def enabled(config: Optional[dict] = None) -> bool:
    """总开关；默认 False（不在配置中显式开启即保持原内联行为）。"""
    return config_section(config)["enabled"]


def _path_from(cfg: dict) -> Path:
    raw = cfg.get("db_path") or ""
    return Path(raw).expanduser() if raw else db_path()


# ── 存储层 ───────────────────────────────────────────────────


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS effect (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            key TEXT NOT NULL,
            payload TEXT NOT NULL,
            seq INTEGER NOT NULL,
            generation INTEGER NOT NULL DEFAULT 1,
            attempts INTEGER NOT NULL DEFAULT 0,
            due REAL NOT NULL,
            last_error TEXT,
            created REAL NOT NULL,
            dead INTEGER NOT NULL DEFAULT 0,
            UNIQUE(kind, key)
        )
        """
    )
    return conn


def enqueue(kind: str, key: str, payload: dict, *, config: Optional[dict] = None,
            now: Optional[float] = None) -> None:
    """入队一条副作用（幂等 upsert）。

    同一 `(kind, key)` 已存在时：更新 payload、generation+1、due=now、dead=0，
    **保留原 seq 与 attempts**（队列位置不变；新 payload 立即到期）。
    """
    if not kind or not key:
        raise ValueError("effect kind/key 不能为空")
    cfg = config_section(config)
    ts = time.time() if now is None else now
    body = json.dumps(payload, ensure_ascii=False, default=str)
    path = _path_from(cfg)
    with closing(_connect(path)) as conn, conn:
        row = conn.execute(
            "SELECT id FROM effect WHERE kind=? AND key=?", (kind, key)).fetchone()
        if row is None:
            seq = int(conn.execute(
                "SELECT IFNULL(MAX(seq), 0) FROM effect").fetchone()[0]) + 1
            conn.execute(
                "INSERT INTO effect (kind, key, payload, seq, generation, attempts, due, created)"
                " VALUES (?, ?, ?, ?, 1, 0, ?, ?)",
                (kind, key, body, seq, ts, ts))
        else:
            conn.execute(
                "UPDATE effect SET payload=?, generation=generation+1, due=?, dead=0,"
                " last_error=NULL WHERE kind=? AND key=?",
                (body, ts, kind, key))


def retry(ids: List[Any], *, config: Optional[dict] = None,
          now: Optional[float] = None) -> Dict[str, List[dict]]:
    """人工显式救济：重放 dead 行（`agent_go effects retry <id>...`）。

    仅对数据库中 dead=1 的行生效：generation+1、dead=0、due=now、**attempts 归零**
    （与 enqueue 幂等 upsert 保留 attempts 的语义不同——retry 是人工救济，
    须重新给满退避预算）。非 dead 行（不存在或已 queued）计入 rejected，不抛异常。
    沿用 enqueue 同款事务纪律（事务包裹、线程安全）。
    """
    cfg = config_section(config)
    retried: List[dict] = []
    rejected: List[dict] = []
    if not cfg["enabled"]:
        return {
            "retried": [],
            "rejected": [{"id": i, "reason": "disabled"} for i in ids],
        }
    ts = time.time() if now is None else now
    path = _path_from(cfg)
    with closing(_connect(path)) as conn, conn:
        for raw_id in ids:
            try:
                row_id = int(raw_id)
            except (TypeError, ValueError):
                rejected.append({"id": raw_id, "reason": "invalid_id"})
                continue
            row = conn.execute(
                "SELECT id, dead FROM effect WHERE id=?", (row_id,)).fetchone()
            if row is None:
                rejected.append({"id": raw_id, "reason": "not_found"})
                continue
            if not int(row[1]):
                rejected.append({"id": raw_id, "reason": "not_dead"})
                continue
            conn.execute(
                "UPDATE effect SET generation=generation+1, dead=0, due=?, attempts=0,"
                " last_error=NULL WHERE id=?",
                (ts, row_id))
            retried.append({"id": raw_id})
    return {"retried": retried, "rejected": rejected}


def register(kind: str, handler: Handler, *, max_attempts: Optional[int] = None,
             base_backoff_seconds: Optional[float] = None,
             max_backoff_seconds: Optional[float] = None,
             ordered: bool = False) -> None:
    """注册某类 effect 的处理器；重复注册覆盖旧配置（后注册者生效）。"""
    if not kind:
        raise ValueError("effect kind 不能为空")
    with _handlers_lock:
        _handlers[kind] = {
            "handler": handler,
            "max_attempts": _positive_int(max_attempts, DEFAULT_MAX_ATTEMPTS),
            "base": _positive_float(base_backoff_seconds, DEFAULT_BASE_BACKOFF_SECONDS),
            "max": _positive_float(max_backoff_seconds, DEFAULT_MAX_BACKOFF_SECONDS),
            "ordered": bool(ordered),
        }


def _handler_for(kind: str) -> Optional[Dict[str, Any]]:
    with _handlers_lock:
        spec = _handlers.get(kind)
    if spec is None and kind in ("notify", "orca"):
        # 懒加载：显式取处理器并注册（即使 notify 已在 sys.modules 中、导入副作用不再执行）。
        # 通知与 Orca 投影（ADR-027）两个处理器一起注册，Web 台与 `effects drain` 不必先 import notify。
        try:
            from .notify import register_effects
            register_effects()
        except Exception:  # pragma: no cover — 导入失败视为无处理器
            pass
        with _handlers_lock:
            spec = _handlers.get(kind)
    return spec


# ── 执行 ─────────────────────────────────────────────────────


class Discard(Exception):
    """处理器抛出它表示「这一条不要再重试」：drain 把该行标为 dead 并保留记录。

    用于开关关闭后的滞留行（如 Orca 投影）：既不重试，也不悄悄删掉。
    """


def _rows(conn: sqlite3.Connection, kind: Optional[str], now: float,
          include_dead: bool) -> List[dict]:
    sql = "SELECT kind, key, payload, seq, generation, attempts, due, last_error, dead" \
          " FROM effect WHERE due<=?" + ("" if include_dead else " AND dead=0")
    args: list = [now]
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY seq, id"
    out = []
    for row in conn.execute(sql, args):
        out.append({
            "kind": row[0], "key": row[1], "payload": row[2], "seq": row[3],
            "generation": row[4], "attempts": row[5], "due": row[6],
            "last_error": row[7], "dead": bool(row[8]),
        })
    return out


def drain(*, config: Optional[dict] = None, now: Optional[float] = None,
          max_items: Optional[int] = None) -> dict:
    """执行所有到期 effect（按 kind 的 ordered 语义），返回统计。

    fail-open：单条失败只退避并记录，不打断其他 kind；任何异常都不外抛。
    """
    cfg = config_section(config)
    # 处理器拿完整配置，不是归一化后的 effects 段：通知处理器要读 behavior／notify，
    # Orca 投影要读 orca 段。此前这里传的是 effects 段，开启队列后通知只剩桌面通道
    # （用户配的 webhook／command 不投，notify_on_complete=false 也不被尊重）。2026-12-13 修。
    handler_cfg: dict = config if isinstance(config, dict) else load_config()
    ts = time.time() if now is None else now
    stats = {"processed": 0, "succeeded": 0, "failed": 0, "dead": 0, "skipped": 0}
    blocked: set = set()
    path = _path_from(cfg)
    with _drain_lock:
        try:
            with closing(_connect(path)) as conn:
                rows = _rows(conn, None, ts, include_dead=False)
                for row in rows:
                    if row["kind"] in blocked:
                        continue
                    if max_items is not None and stats["processed"] >= max_items:
                        break
                    stats["processed"] += 1
                    spec = _handler_for(row["kind"])
                    if spec is None:
                        _mark_dead(conn, row, "no handler registered")
                        stats["failed"] += 1
                        stats["dead"] += 1
                        continue
                    try:
                        payload = json.loads(row["payload"])
                    except ValueError:
                        payload = {}
                    try:
                        spec["handler"](payload if isinstance(payload, dict) else {}, handler_cfg)
                        with conn:
                            conn.execute("DELETE FROM effect WHERE kind=? AND key=?",
                                         (row["kind"], row["key"]))
                        stats["succeeded"] += 1
                    except Exception as exc:  # noqa: BLE001 — fail-open
                        attempts = int(row["attempts"]) + 1
                        message = f"{type(exc).__name__}: {exc}"[:500]
                        if isinstance(exc, Discard):
                            _mark_dead(conn, row, message, attempts)
                            stats["failed"] += 1
                            stats["dead"] += 1
                            continue
                        if attempts >= int(spec["max_attempts"]):
                            _mark_dead(conn, row, message, attempts)
                            stats["failed"] += 1
                            stats["dead"] += 1
                        else:
                            delay = min(float(spec["base"]) * (2 ** (attempts - 1)),
                                        float(spec["max"]))
                            with conn:
                                conn.execute(
                                    "UPDATE effect SET attempts=?, due=?, last_error=?"
                                    " WHERE kind=? AND key=?",
                                    (attempts, ts + delay, message, row["kind"], row["key"]))
                            stats["failed"] += 1
                            if spec["ordered"]:
                                # 同 kind 后续行必须等下一次 drain（保序语义）
                                blocked.add(row["kind"])
                                stats["skipped"] += 1
        except Exception as exc:  # noqa: BLE001 — 存储层异常也不阻断调用方
            logger.warning("[effects] drain 失败（忽略）: %s", exc)
    return stats


def _mark_dead(conn: sqlite3.Connection, row: dict, error: str,
               attempts: Optional[int] = None) -> None:
    with conn:
        conn.execute(
            "UPDATE effect SET dead=1, attempts=?, last_error=? WHERE kind=? AND key=?",
            (int(row["attempts"]) + 1 if attempts is None else attempts,
             error[:500], row["kind"], row["key"]))


def pending(*, config: Optional[dict] = None, include_dead: bool = False) -> List[dict]:
    """读取队列（CLI/测试用）；坏行跳过，存储异常返回 []。"""
    cfg = config_section(config)
    try:
        with closing(_connect(_path_from(cfg))) as conn:
            return _rows(conn, None, float("inf"), include_dead=include_dead)
    except Exception as exc:  # noqa: BLE001 — fail-open
        logger.warning("[effects] 读取队列失败（忽略）: %s", exc)
        return []


def recover(config: Optional[dict] = None) -> None:
    """启动时补投（run/resume 调用）；关闭或异常一律静默。"""
    if not enabled(config):
        return
    try:
        stats = drain(config=config)
        if stats["processed"]:
            logger.info("[effects] 启动补投: %s", stats)
    except Exception as exc:  # noqa: BLE001 — fail-open
        logger.debug("[effects] 启动补投失败（忽略）: %s", exc)
