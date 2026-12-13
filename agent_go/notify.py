"""M1 通知通道配置化 — 多通道事件通知（desktop / webhook / command）。

设计稿: docs/design/notification-webhook-spec.md

铁律：
- secret 只允许 ${ENV_VAR} 插值，不写 config 明文；插值失败跳过该通道
- payload 白名单制，不含任何密钥
- webhook 必须 https（localhost/127.0.0.1 例外）
- 通知任何失败不得影响管线，全部 catch 后留痕
"""

import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from . import effects
from .config import log_event
from .metrics import aggregate_metering

logger = logging.getLogger(__name__)

__all__ = ["notify_event", "build_payload"]

EVENTS = ("on_complete", "on_failed", "on_blocked", "subtask_failed")

_FAILURE_REASON_MAX = 500   # IM 消息上限保护，超出截断并标注 truncated
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DEFAULT_TIMEOUT = 5
_DEFAULT_RETRY = 1
SCHEMA_PROJECTION = "projection/v1"   # 出站信封（需求文档 §10.2）


# ═══════════════════════════════════════════════════════════════
# 配置解析（含 behavior.notify_* 兼容层）
# ═══════════════════════════════════════════════════════════════

def _resolve_notify_config(config: dict[str, Any]) -> Optional[dict[str, Any]]:
    """解析通知配置。返回 None 表示通知整体关闭。

    兼容策略（设计稿 §3）：
    - 无 notify 块 → 走 behavior.notify_on_complete / notify_command 旧配置
    - 有 notify 块 → 以 notify 为准；若 behavior.notify_command 非空则 warning 提示迁移
    """
    behavior = config.get("behavior", {})
    notify = config.get("notify")

    if notify is None:
        if not behavior.get("notify_on_complete", True):
            return None
        channels: list[dict[str, Any]] = [{"type": "desktop"}]
        if behavior.get("notify_command"):
            channels.append({"type": "command", "command": behavior["notify_command"]})
        return {"enabled": True, "timeout_sec": _DEFAULT_TIMEOUT,
                "retry": _DEFAULT_RETRY, "channels": channels}

    if not notify.get("enabled", True):
        return None
    if behavior.get("notify_command"):
        logger.warning("已配置 notify 块，behavior.notify_command 将被忽略，请迁移到 notify.channels")
    return {
        "enabled": True,
        "timeout_sec": notify.get("timeout_sec", _DEFAULT_TIMEOUT),
        "retry": notify.get("retry", _DEFAULT_RETRY),
        "channels": notify.get("channels", []),
    }


# ═══════════════════════════════════════════════════════════════
# Payload 组装（全部为已有数据源：M2 failure_reason / S1 metering / .preserved）
# ═══════════════════════════════════════════════════════════════

def _parse_created(created: str) -> Optional[float]:
    """meta.created 格式为 20260725-030125-545（带毫秒后缀），剥离后解析。"""
    try:
        clean = created.rsplit("-", 1)[0] if created.count("-") == 2 else created
        return datetime.strptime(clean, "%Y%m%d-%H%M%S").timestamp()
    except (ValueError, TypeError):
        return None


def _gate_payload(context: dict[str, Any]) -> dict[str, Any]:
    """on_gate 的 payload（ADR-027 D2）：与任务级事件同构，门的信息收在 gate 段。

    上下文是扁平字段——停靠发生时任务还没有 meta.json，拿不到完整 meta。
    """
    gate = {
        "kind": str(context.get("gate_kind") or ""),
        "phase": str(context.get("phase") or ""),
        "seq": int(context.get("gate_seq") or 0),
        "decision": str(context.get("decision") or ""),
        "since": str(context.get("since") or ""),
        "deep_link": str(context.get("deep_link") or ""),
    }
    return {
        "event": "on_gate",
        "task_id": str(context.get("task_id") or ""),
        "task": str(context.get("task") or ""),
        "repo": str(context.get("repo") or ""),
        "status": "",
        "subtask_id": str(context.get("subtask_id") or ""),
        "subtasks": {"total": int(context.get("total") or 0),
                     "completed": int(context.get("done") or 0), "failed": 0, "blocked": 0},
        "gate": gate,
        "duration_sec": 0,
        "failures": [],
        "preserved_worktrees": [],
        "cost": {"total_usd": 0.0, "by_role": {}},
        "task_dir": str(context.get("task_dir") or ""),
        "ts": datetime.now().isoformat(timespec="seconds"),
    }


def build_payload(event: str, context: dict[str, Any]) -> dict[str, Any]:
    """组装通用 payload（字段白名单制，不接受 config 扩展字段）。"""
    meta = context.get("meta", {})

    # ADR-027 D2：人工门事件
    if event == "on_gate":
        return _gate_payload(context)

    # S6: subtask_failed 事件走独立路径（无完整 results_map）
    if event == "subtask_failed":
        subtask = context.get("subtask", {})
        result = context.get("result", {})
        task_dir = Path(context.get("task_dir", "."))
        task_id = meta.get("task_id", "")
        reason = result.get("failure_reason", "") or "未知错误"
        title = subtask.get("title", "")
        return {
            "event": event,
            "task_id": task_id,
            "task": meta.get("task", ""),
            "repo": meta.get("repo", ""),
            "subtask_id": subtask.get("id", ""),
            "subtask_title": title,
            "failure_reason": reason,
            "status": result.get("status", "failed"),
            "duration_sec": result.get("duration_sec", 0),
            "task_dir": str(task_dir),
            "ts": datetime.now().isoformat(timespec="seconds"),
        }

    results_map = context.get("results_map", {})
    task_dir = Path(context.get("task_dir", "."))
    task_id = meta.get("task_id", "")
    results = [r for r in results_map.values() if isinstance(r, dict)]

    titles = {s.get("id"): s.get("title", "") for s in meta.get("subtasks", [])}

    counts = {"total": len(meta.get("subtasks", [])) or len(results),
              "completed": 0, "failed": 0, "blocked": 0}
    failures = []
    truncated = False
    for r in results:
        status = r.get("status", "")
        if status in ("completed", "no_changes", "degraded"):
            counts["completed"] += 1
        elif status == "failed":
            counts["failed"] += 1
        elif status == "blocked":
            counts["blocked"] += 1
        if status in ("failed", "blocked") and r.get("failure_reason"):
            reason = r["failure_reason"]
            if len(reason) > _FAILURE_REASON_MAX:
                reason = reason[:_FAILURE_REASON_MAX] + "…"
                truncated = True
            failures.append({
                "subtask_id": r.get("subtask_id", ""),
                "title": titles.get(r.get("subtask_id", ""), ""),
                "failure_reason": reason,
            })

    # 保留 worktree：读 .preserved 标记（worktree 清理之后调用，标记为最终态）
    preserved = []
    for marker in sorted(task_dir.glob("*/.preserved")):
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            preserved.append({
                "subtask_id": data.get("subtask_id", marker.parent.name),
                "path": str(marker.parent / "work"),
                "branch": data.get("branch", ""),
            })
        except (json.JSONDecodeError, OSError):
            continue

    # 成本：复用 S1 计量聚合
    totals = aggregate_metering(task_dir / "metering.jsonl")
    cost = {
        "total_usd": totals["cost_usd"],
        "by_role": {r: v["cost_usd"] for r, v in totals["by_role"].items()},
    }

    duration_sec = context.get("duration_sec")
    if duration_sec is None:
        created_ts = _parse_created(meta.get("created", ""))
        duration_sec = round(time.time() - created_ts) if created_ts else 0

    payload = {
        "event": event,
        "task_id": task_id,
        "task": meta.get("task", ""),
        "repo": meta.get("repo", ""),
        "status": meta.get("status", ""),
        "subtasks": counts,
        "duration_sec": duration_sec,
        "failures": failures,
        "preserved_worktrees": preserved,
        "cost": cost,
        "task_dir": str(task_dir),
        "ts": datetime.now().isoformat(timespec="seconds"),
    }
    if truncated:
        payload["truncated"] = True
    return payload


def projection_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """出站信封 ``projection/v1``（需求文档 §10.2）：由 notify payload 与 stage 派生，``schema_version`` 必带。

    给配方命令的 ``{payload_file}`` 用。它只是 payload 的另一种排列：字段更少更稳，
    不含 payload 与任务 meta 之外的信息。``gate`` 只在人工门事件里有，其余为 null。
    """
    gate = payload.get("gate")
    if not isinstance(gate, dict):
        gate = {}
    task_dir = Path(str(payload.get("task_dir") or "."))
    origin = None
    try:
        origin = json.loads((task_dir / "meta.json").read_text(encoding="utf-8")).get("origin")
    except (OSError, ValueError, AttributeError):
        pass
    try:
        seq = sum(1 for line in (task_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        seq = 0
    return {
        "schema_version": SCHEMA_PROJECTION,
        "event": payload.get("event", ""),
        "task_id": payload.get("task_id", ""),
        "status": payload.get("status", ""),
        "subtasks": dict(payload.get("subtasks") or {}),
        "gate": ({"kind": gate.get("kind", ""), "since": gate.get("since", ""),
                 "deep_link": gate.get("deep_link", "")} if gate else None),
        "duration_sec": payload.get("duration_sec", 0),
        "cost_usd": (payload.get("cost") or {}).get("total_usd", 0.0),
        "preserved_worktrees": [{"subtask_id": p.get("subtask_id", ""), "branch": p.get("branch", "")}
                                for p in payload.get("preserved_worktrees") or []],
        "origin": origin,
        "seq": seq,
        "ts": payload.get("ts", ""),
    }


def _write_payload_file(envelope: dict[str, Any]) -> str:
    """把出站信封写进只有本用户可读的临时文件（ADR-027 D1：payload 走临时文件）。写不了返回空串。"""
    try:
        fd, path = tempfile.mkstemp(prefix="agent_go_payload_", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(envelope, handle, ensure_ascii=False)
        return path
    except OSError as exc:
        logger.warning(f"通知 payload 临时文件写入失败: {exc}")
        return ""


def _summary_line(payload: dict[str, Any]) -> str:
    c = payload["subtasks"]
    event = payload["event"]
    if event == "subtask_failed":
        return (f"❌ agent_go {payload['task_id']}: 子任务「{payload.get('subtask_title', '')}」失败"
                f" — {payload.get('failure_reason', '')[:120]}")

    if event == "on_gate":
        gate = payload.get("gate") or {}
        phase = str(gate.get("phase") or "")
        state = {"raised": "待处理", "cleared": "已继续", "timeout": "已超时取消"}.get(phase, phase)
        return (f"🔔 agent_go {payload['task_id']}: {state}（{gate.get('kind', '')}） "
                f"{c['completed']}/{c['total']} {gate.get('deep_link') or ''}").strip()

    icon = {"on_complete": "🎉", "on_failed": "❌", "on_blocked": "🔗"}.get(event, "🤖")
    parts = [f"{icon} agent_go {payload['task_id']}: {payload['status']} "
             f"({c['completed']}/{c['total']} 完成"]
    if c["failed"]:
        parts.append(f", {c['failed']} 失败")
    if c["blocked"]:
        parts.append(f", {c['blocked']} 阻断")
    parts.append(f", {payload['duration_sec']}s")
    cost = payload.get("cost", {}).get("total_usd", 0)
    if cost:
        parts.append(f", ${cost:.4f}")
    parts.append(")")
    return "".join(parts)


# ═══════════════════════════════════════════════════════════════
# Webhook 适配器（纯渲染函数）
# ═══════════════════════════════════════════════════════════════

def _render_webhook_body(fmt: str, payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    """按 format 渲染 (body, extra_headers)。"""
    summary = _summary_line(payload)
    failure_lines = "\n".join(
        f"• {f['subtask_id']} {f['title']}: {f['failure_reason']}"
        for f in payload["failures"]
    )

    if fmt == "slack":
        text = summary + (f"\n{failure_lines}" if failure_lines else "")
        body = {"text": text}
        return json.dumps(body, ensure_ascii=False).encode("utf-8"), {}

    if fmt in ("dingtalk", "wecom"):
        md = f"### {summary}"
        if failure_lines:
            md += f"\n\n{failure_lines}"
        if payload["preserved_worktrees"]:
            md += "\n\n保留现场: " + ", ".join(p["subtask_id"] for p in payload["preserved_worktrees"])
        body_md: dict[str, Any] = {"msgtype": "markdown", "markdown": {"title": summary[:80], "text": md}}
        return json.dumps(body_md, ensure_ascii=False).encode("utf-8"), {}

    if fmt == "ntfy":
        text = summary + (f"\n{failure_lines}" if failure_lines else "")
        return text.encode("utf-8"), {"X-Title": f"agent_go {payload['status']}"}

    # generic：通用 payload 原样 POST
    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), {}


# ═══════════════════════════════════════════════════════════════
# 通道发送
# ═══════════════════════════════════════════════════════════════

def _interpolate(text: str) -> Optional[str]:
    """${VAR} 环境变量插值。任一变量未设置 → 返回 None（调用方跳过该通道）。"""
    missing = [m for m in _ENV_PATTERN.findall(text) if m not in os.environ]
    if missing:
        logger.warning(f"通知通道跳过：环境变量未设置 {missing}")
        return None
    return _ENV_PATTERN.sub(lambda m: os.environ[m.group(1)], text)


def _is_allowed_url(url: str) -> bool:
    """webhook 必须 https；localhost/127.0.0.1 例外（自建 ntfy 等内网服务）。"""
    if url.startswith("https://"):
        return True
    if url.startswith("http://"):
        host = url[len("http://"):].split("/")[0].split(":")[0]
        return host in ("localhost", "127.0.0.1")
    return False


def _send_desktop(payload: dict[str, Any], timeout: int) -> None:
    """macOS 桌面通知（迁移自原 _notify_complete）。"""
    msg = _summary_line(payload)
    title = f"🤖 agent_go: {payload['task_id']}"
    # 双引号转义防 AppleScript 注入
    script = 'display notification "{}" with title "{}"'.format(
        msg.replace('"', '\\"'), title.replace('"', '\\"'))
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=timeout)
    except FileNotFoundError:
        pass  # 非 macOS 环境
    except subprocess.TimeoutExpired:
        logger.debug("桌面通知超时")


def _send_webhook(payload: dict[str, Any], channel: dict[str, Any],
                  timeout: int, retry: int) -> None:
    url = _interpolate(channel.get("url", ""))
    if not url:
        return
    if not _is_allowed_url(url):
        logger.warning(f"webhook URL 必须是 https（localhost 例外），已跳过: {url[:60]}")
        return

    headers = {"Content-Type": "application/json"}
    for k, v in channel.get("headers", {}).items():
        iv = _interpolate(str(v))
        if iv is None:
            return  # header 插值失败 → 跳过该通道
        headers[k] = iv

    body, extra = _render_webhook_body(channel.get("format", "generic"), payload)
    headers.update(extra)

    attempts = 1 + max(0, retry)
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                logger.info(f"webhook 通知已发送 ({channel.get('name', url[:40])}): HTTP {resp.status}")
            return
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                logger.warning(f"webhook 4xx 不重试 ({e.code}): {url[:60]}")
                return
            logger.debug(f"webhook 5xx ({e.code})，第 {attempt + 1}/{attempts} 次")
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            logger.debug(f"webhook 网络错误，第 {attempt + 1}/{attempts} 次: {e}")
    logger.warning(f"webhook 通知失败（{attempts} 次尝试）: {url[:60]}")


def _send_command(payload: dict[str, Any], channel: dict[str, Any], timeout: int) -> None:
    """自定义命令通道。模板变量只暴露系统生成的安全标量
    （不含 failure_reason——LLM 输出属不可信输入，防 shell 注入）。"""
    cmd_tpl = _interpolate(channel.get("command", ""))
    if not cmd_tpl:
        return
    c = payload["subtasks"]
    gate = payload.get("gate")
    if not isinstance(gate, dict):
        gate = {}
    safe_vars = {
        "event": payload["event"],
        "task_id": payload["task_id"],
        "status": payload["status"],
        "completed": c["completed"],
        "total": c["total"],
        "failed": c["failed"],
        "blocked": c["blocked"],
        "duration_sec": payload["duration_sec"],
        "cost_usd": payload["cost"]["total_usd"],
        "message": _summary_line(payload),
        # 人工门（ADR-027）：种类与阶段是固定枚举，深链是系统生成的地址
        "gate_kind": str(gate.get("kind") or ""),
        "gate_phase": str(gate.get("phase") or ""),
        "deep_link": str(gate.get("deep_link") or ""),
    }
    # payload 走临时文件（ADR-027 D1）：配方从文件读完整信封，内容不拼进命令行
    payload_path = _write_payload_file(projection_envelope(payload)) if "{payload_file}" in cmd_tpl else ""
    safe_vars["payload_file"] = payload_path
    try:
        formatted = cmd_tpl.format(**safe_vars)
        if payload_path:
            logger.info(f"通知 payload 已写入临时文件: {payload_path}")
        subprocess.run(shlex.split(formatted), capture_output=True, timeout=timeout)
    except (KeyError, IndexError, ValueError) as e:
        logger.warning(f"通知命令模板变量错误: {e}")
    except Exception as e:
        logger.debug(f"自定义通知命令失败: {e}")
    finally:
        if payload_path:
            try:
                os.unlink(payload_path)
            except OSError:
                pass


# ═══════════════════════════════════════════════════════════════
# 入口
# ═══════════════════════════════════════════════════════════════

def _notify_key(event: str, context: dict[str, Any]) -> str:
    """内容幂等键：同一事件+同一上下文在崩溃窗口内只投一次。"""
    body = json.dumps({"event": event, "context": context}, ensure_ascii=False,
                      sort_keys=True, default=str)
    return f"{event}:{hashlib.sha1(body.encode('utf-8')).hexdigest()[:16]}"


def _handle_notify_effect(payload: dict[str, Any], config: dict[str, Any]) -> None:
    """effect 处理器：payload 里是原始 event/context，重放走同一条内联投递路径。"""
    event = str(payload.get("event") or "")
    context = payload.get("context")
    if not event or not isinstance(context, dict):
        return
    _deliver_event(event, context, config)


def _orca_active(event: str, config: dict[str, Any]) -> bool:
    """这条事件要不要投影到 Orca（ADR-027 D1）。整合关闭时恒为 False。"""
    from . import orca_bridge
    return event in orca_bridge.projection_events(config)


def _enqueue_orca(event: str, context: dict[str, Any], config: dict[str, Any]) -> None:
    """投影单独成一个 effect kind：投影失败重试时不重发其他通道，其他通道失败也不拖住投影。"""
    from . import orca_bridge
    event_ts = context.get("event_ts")
    try:
        effects.enqueue("orca", orca_bridge.effect_key(event, context),
                        {"event": event, "context": context,
                         "event_ts": int(event_ts) if event_ts else int(time.time() * 1000)},
                        config=config)
    except Exception as exc:  # noqa: BLE001 — 入队失败只告警：不让已入队的通知退回内联而重发
        logger.warning("Orca 投影入队失败（忽略）: %s", exc)


def notify_event(event: str, context: dict[str, Any], config: dict[str, Any]) -> None:
    """派发通知事件。任何通道失败都不影响调用方。

    P0（ADR-023）：`effects.enabled=true` 时先入持久队列再投；投递成功才出队，
    崩溃后由 run/resume 或 `agent_go effects drain` 补投。关闭时走原内联路径。

    ADR-027：Orca 投影与通知是否开启无关，经持久队列时单独入一行（kind=orca）。
    """
    if effects.enabled(config):
        try:
            effects.enqueue("notify", _notify_key(event, context),
                            {"event": event, "context": context}, config=config)
        except Exception as exc:  # noqa: BLE001 — 入队失败退回内联，绝不丢通知
            logger.warning("通知入队失败，退回内联投递: %s", exc)
        else:
            if _orca_active(event, config):
                _enqueue_orca(event, context, config)
            effects.drain(config=config)
            return
    _deliver_event(event, context, config)
    _deliver_orca(event, context, config)


def _deliver_orca(event: str, context: dict[str, Any], config: dict[str, Any]) -> None:
    """内联路径的 Orca 投影：失败只告警。经持久队列的投递由 _handle_orca_effect 负责重试。"""
    from . import orca_bridge
    try:
        orca_bridge.project_event(event, context, config)
    except Exception as e:  # noqa: BLE001 — 故障隔离：投影失败绝不阻断管线
        log_event(logger, "notify_error", {"type": "orca", "error": str(e)[:200]})


def _handle_orca_effect(payload: dict[str, Any], config: dict[str, Any]) -> None:
    """effect 处理器：投影到 Orca 卡片。失败上抛，由 effects 退避重试（ADR-027 D1）。"""
    from . import orca_bridge
    event = str(payload.get("event") or "")
    context = payload.get("context")
    if not event or not isinstance(context, dict):
        return
    if not orca_bridge.projection_events(config):
        # 出站开关关了：滞留的投影行既不重试也不悄悄删掉，标为 dead 留档（ADR-027 D9）
        raise effects.Discard("orca.enabled=false")
    orca_bridge.project_event(event, context, config)


def _deliver_event(event: str, context: dict[str, Any], config: dict[str, Any]) -> None:
    """内联投递（原 notify_event 主体；effect 处理器复用此函数）。"""
    if event not in EVENTS and event != "on_gate":
        logger.debug(f"未知通知事件: {event}")
        return
    cfg = _resolve_notify_config(config)
    if cfg is None:
        return

    payload = build_payload(event, context)
    log_event(logger, "notify_event", {
        "event": event, "task_id": payload["task_id"],
        "channels": len(cfg["channels"]),
    })

    timeout = cfg["timeout_sec"]
    for channel in cfg["channels"]:
        try:
            ctype = channel.get("type", "")
            if ctype == "orca":
                continue  # orca 通道由 _deliver_orca 统一投影，不走逐通道循环
            subscribed = channel.get("events", EVENTS)
            if event == "on_gate":
                # 人工门事件只投给显式声明了它的通道：默认通道集不变，现状不受影响
                if "on_gate" not in (subscribed or []):
                    continue
            elif event not in subscribed:
                continue
            if ctype == "desktop":
                _send_desktop(payload, timeout)
            elif ctype == "webhook":
                _send_webhook(payload, channel, timeout, cfg["retry"])
            elif ctype == "command":
                _send_command(payload, channel, timeout)
            else:
                logger.warning(f"未知通知通道类型: {ctype}")
        except Exception as e:
            # 故障隔离：通知失败绝不阻断管线
            log_event(logger, "notify_error", {"type": channel.get("type", "?"), "error": str(e)[:200]})


def register_effects() -> None:
    """向 effects 注册通知与 Orca 投影两个处理器（重复注册覆盖旧配置，后注册者生效）。

    导入本模块即注册；effects.drain 遇到未注册的 notify／orca 行时也会调它——
    Web 台与 `agent_go effects drain` 不必先 import notify。
    """
    effects.register("notify", _handle_notify_effect)
    # Orca 投影（ADR-027 D1）：单次命令超时 15 秒，失败指数退避重试。
    effects.register("orca", _handle_orca_effect, max_attempts=5, base_backoff_seconds=5,
                     max_backoff_seconds=300)


register_effects()
