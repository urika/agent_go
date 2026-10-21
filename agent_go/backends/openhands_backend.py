"""OpenHands Backend — 通过自托管 OpenHands 实例的 HTTP API 执行子任务。

U1（Worker 锦标赛，REQ-002）：自托管臂（openhands）适配。本模块为
**最小实现**——只覆盖"创建会话 → 轮询状态 → 取回输出"三段最小 HTTP
协议（stdlib urllib，零新依赖），协议字段做宽容解析（同一语义接受多种
命名/嵌套形态）；响应里取不到预期字段即判执行失败并保留响应尾部 500
字符，**不做假成功**：无法确认完成（含超时、字段缺失、服务端报错终态）
一律失败归因。**真机协议联调未做**——自托管实例依赖 Docker 与模型端点，
owner 环境未就绪（spec §7 已知风险），真机冒烟留待运行手册阶段。

使用边界：**仅限自托管实例**（数据不出机）——任务文本与仓库路径会
POST 给端点，该臂只在 owner 本机/内网部署时启用；未配置端点时 run()
fail-fast 返回带归因的失败结果（infrastructure_failure 语义，AC-003），
不抛未捕获异常。

协议假设（宽容解析，见 _extract_id/_extract_status/_extract_output）：
- POST {base_url}/conversations  body {"initial_user_msg": <task_md+仓库上下文>}
  → 会话 id：conversation_id / session_id / id / sessionId（允许嵌套一层
    conversation / session / data / result）；
- GET {base_url}/conversations/{id} → 状态：status / state（允许嵌套一层、
  值可为 {"status": ...} 对象）；finished/completed/done/success 视为完成，
  error/failed/... 视为失败终态，其余（running/paused/awaiting_input/...）
  保守地继续轮询直到超时（宁超时不假成功）；
- GET {base_url}/conversations/{id}/messages → 最终执行输出：顶层
  final_message/output/... 直取，或 messages 列表末条 assistant 消息文本。

端点配置：ctx.config.backends.openhands.base_url 或环境变量 OPENHANDS_URL；
鉴权 token **仅从环境变量 OPENHANDS_API_KEY 读**（Bearer 头）——绝不写入
config 默认值、绝不落盘、绝不进日志/错误信息。

轮询：间隔 2s；预算 = ctx.hard_timeout（>0 时为硬上限），默认上限 600s；
每次 HTTP 调用独立 try——网络异常转为失败结果而非崩溃。

仅支持 headless：resolve_backend_name 保证交互模式不路由到 openhands。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from .base import BackendContext, BaseBackend, SubtaskResult
from .registry import BackendRegistry
from ..config import CONFIG_PATH
from ..console import _LazyConsole

_console = _LazyConsole()

# 轮询间隔与预算（秒）：ctx.hard_timeout>0 时以其为硬上限，否则用默认上限。
POLL_INTERVAL = 2.0
DEFAULT_BUDGET = 600.0
# 单次 HTTP 请求超时（秒）；实际取 min(REQUEST_TIMEOUT, 剩余预算)。
REQUEST_TIMEOUT = 30.0
# 协议解析失败时保留的响应尾部长度（字符）。
_TAIL = 500

# 会话完成终态（明确确认完成才可能成功）。
_TERMINAL_OK = {"finished", "completed", "done", "success"}
# 失败终态（服务端自己报错：立即失败归因，不必等超时）。
_TERMINAL_ERR = {"error", "failed", "failure", "aborted", "cancelled", "canceled"}
# 允许嵌套一层的容器键（宽容解析用）。
_NESTED = ("conversation", "session", "data", "result")


class _OHFailure(Exception):
    """内部失败信号（kind: timeout / network / protocol / agent）。

    run() 统一转换为带归因的失败 SubtaskResult；message 只含 URL/状态/响应
    尾部，绝不包含鉴权 token（token 仅存在于请求头）。
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _base_url(config: Optional[dict]) -> str:
    """读取端点：config.backends.openhands.base_url 优先，回退 OPENHANDS_URL。"""
    backends_cfg = ((config or {}).get("backends") or {})
    oh_cfg = backends_cfg.get("openhands") or {}
    url = str(oh_cfg.get("base_url") or "").strip()
    if not url:
        url = os.environ.get("OPENHANDS_URL", "").strip()
    return url.rstrip("/")


def _tail(payload: Any) -> str:
    """序列化响应并保留尾部（用于失败归因时排查协议漂移）。"""
    try:
        text = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(payload)
    text = text or ""
    return text[-_TAIL:]


def _extract_id(payload: Any) -> str:
    """宽容提取会话 id：多键名 + 允许嵌套一层容器。"""
    if not isinstance(payload, dict):
        return ""
    for key in ("conversation_id", "session_id", "sessionId", "id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for key in _NESTED:
        sub = payload.get(key)
        if isinstance(sub, dict):
            got = _extract_id(sub)
            if got:
                return got
    return ""


def _extract_status(payload: Any) -> str:
    """宽容提取状态字符串：status/state 键，值可为 {"status": ...} 对象，允许嵌套一层。"""
    if not isinstance(payload, dict):
        return ""
    for key in ("status", "state"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
        if isinstance(val, dict):
            inner = val.get("status") or val.get("state")
            if isinstance(inner, str) and inner.strip():
                return inner.strip().lower()
    for key in _NESTED:
        sub = payload.get(key)
        if isinstance(sub, dict):
            got = _extract_status(sub)
            if got:
                return got
    return ""


def _extract_output(payload: Any) -> str:
    """宽容提取最终执行输出：顶层文本字段直取，否则取 messages 末条 assistant 文本。"""
    if isinstance(payload, list):
        messages: Any = payload
    elif isinstance(payload, dict):
        for key in ("final_message", "finalMessage", "output", "last_message", "lastMessage"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        messages = payload.get("messages")
        if not isinstance(messages, list):
            messages = ""
            for key in _NESTED:
                sub = payload.get(key)
                if isinstance(sub, dict) and isinstance(sub.get("messages"), list):
                    messages = sub["messages"]
                    break
    else:
        return ""
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or msg.get("sender") or msg.get("source") or "").lower()
        if role and role not in ("assistant", "agent", "openhands"):
            continue
        text = msg.get("content")
        if isinstance(text, list):
            # content 为分块列表（[{"type": "text", "text": ...}] 形态）时拼接
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        if isinstance(text, str) and text.strip():
            return text.strip()
    return ""


def _request_json(url: str, api_key: str, method: str = "GET",
                  body: Optional[dict] = None,
                  timeout: float = REQUEST_TIMEOUT) -> Any:
    """最小 HTTP JSON 调用；网络/解析失败抛 _OHFailure（网络异常不得逃逸为崩溃）。"""
    data = None
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")[:_TAIL]
        except Exception:  # HTTPError body 读取失败仅损失上下文，不影响归因
            detail = ""
        raise _OHFailure("network", f"HTTP {exc.code} on {method} {url}: {detail}") from exc
    except Exception as exc:  # URLError / socket.timeout / ConnectionError 等网络异常
        # 异常消息仅含 URL 与原因，不含鉴权头（token 绝不回显）
        raise _OHFailure("network", f"{type(exc).__name__}: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _OHFailure(
            "protocol", f"non-JSON response on {method} {url}: {raw[-_TAIL:]!r}"
        ) from exc
    if not isinstance(payload, (dict, list)):
        raise _OHFailure(
            "protocol",
            f"unexpected JSON payload type {type(payload).__name__} on {method} {url}: {_tail(payload)}",
        )
    return payload


@BackendRegistry.register
class OpenHandsBackend(BaseBackend):
    """通过自托管 OpenHands 实例 HTTP API 执行子任务（U1 自托管臂）。

    - 端点：ctx.config.backends.openhands.base_url 或 OPENHANDS_URL；
      token 仅从 OPENHANDS_API_KEY 读（Bearer），不落盘不进日志；
    - 未配置端点 → fail-fast 占位（rc=127，infrastructure_failure 语义）；
    - 协议为最小实现 + 宽容解析：取不到预期字段 = 执行失败并保留响应尾部；
    - 不支持 fork-retry（HTTP 无会话续跑语义，冷启动行为不变）。
    """

    name = "openhands"
    # ADR-010 fork-retry：不参与（无 load_resume_session / resume_session 消费）。
    supports_fork_retry = False

    @classmethod
    def available(cls, config: Optional[dict] = None) -> bool:
        """端点已配置（base_url 非空）即 True——不强求实例可达（真机冒烟留待运行手册阶段）。

        config 显式传入时读 backends.openhands.base_url；无参调用（promo 路由等）
        回退环境变量 OPENHANDS_URL 与 ~/.agent_go/config.json（只读原文件，
        不经 load_config 以避免其写默认文件/告警副作用）。
        """
        if config is not None:
            return bool(_base_url(config))
        if os.environ.get("OPENHANDS_URL", "").strip():
            return True
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return bool(_base_url(raw))

    def run(self, ctx: BackendContext) -> SubtaskResult:
        start = time.monotonic()
        base = _base_url(ctx.config)
        if not base:
            err = (
                "openhands endpoint not configured: 未配置 backends.openhands.base_url "
                "/ OPENHANDS_URL（U1 REQ-002 降级占位，fail-fast 而非崩溃）"
            )
            ctx.logger.error(f"[OpenHandsBackend] {ctx.sub_id} {err}")
            return SubtaskResult(returncode=127, stderr=err, sandbox_type="openhands",
                                 backend_time=time.monotonic() - start)

        hard = int(ctx.hard_timeout or 0)
        budget = float(hard) if hard > 0 else DEFAULT_BUDGET
        # 鉴权 token 仅从环境变量读；只进请求头，绝不写日志/错误信息/结果对象。
        api_key = os.environ.get("OPENHANDS_API_KEY", "").strip()
        ctx.logger.info(
            f"[OpenHandsBackend] {ctx.sub_id} 启动 openhands 会话 "
            f"(endpoint={base}, budget={budget:.0f}s, model=实例侧配置)"
        )

        try:
            conv_id = self._create(ctx, base, api_key, budget, start)
            self._poll(base, api_key, conv_id, budget, start)
            output = self._fetch_output(base, api_key, conv_id, budget, start)
        except _OHFailure as exc:
            elapsed = time.monotonic() - start
            kill = None
            if exc.kind == "timeout":
                kill = "hard_timeout" if hard > 0 else "timeout"
            ctx.logger.error(f"[OpenHandsBackend] {ctx.sub_id} 失败 ({exc.kind}): {exc}")
            return SubtaskResult(
                returncode=1, stderr=f"openhands {exc.kind} error: {exc}",
                sandbox_type="openhands", backend_time=elapsed, kill_reason=kill,
            )
        except Exception as exc:  # 防御性兜底：任何意外都不抛出（fail-fast 语义）
            elapsed = time.monotonic() - start
            ctx.logger.error(f"[OpenHandsBackend] {ctx.sub_id} 意外失败: {type(exc).__name__}: {exc}")
            return SubtaskResult(
                returncode=1,
                stderr=f"openhands unexpected error: {type(exc).__name__}: {exc}",
                sandbox_type="openhands", backend_time=elapsed,
            )

        elapsed = time.monotonic() - start
        ctx.logger.info(f"[OpenHandsBackend] {ctx.sub_id} 结束: rc=0, {elapsed:.1f}s")
        if ctx.progress:
            _console.print(f"  ➜ {ctx.sub_id}: ✓ openhands backend {elapsed:.0f}s")
        return SubtaskResult(returncode=0, stdout=output, sandbox_type="openhands",
                             backend_time=elapsed)

    # ── 三段最小协议（每段独立 try：网络/协议异常转 _OHFailure，不崩溃）──

    def _req_timeout(self, budget: float, start: float) -> float:
        """单次请求超时 = min(REQUEST_TIMEOUT, 剩余预算)，下限 1s。"""
        remaining = budget - (time.monotonic() - start)
        return max(1.0, min(REQUEST_TIMEOUT, remaining))

    def _create(self, ctx: BackendContext, base: str, api_key: str,
                budget: float, start: float) -> str:
        """POST 创建会话；body 含 task_md 与仓库上下文说明。"""
        prompt = (
            f"{ctx.task_md}\n\n---\n\n"
            f"仓库上下文：请在仓库工作目录 {ctx.worktree} 中完成上述任务"
            f"（git worktree；task={ctx.task_id or '-'}，subtask={ctx.sub_id or '-'}）。"
        )
        payload = _request_json(
            f"{base}/conversations", api_key, method="POST",
            body={"initial_user_msg": prompt}, timeout=self._req_timeout(budget, start),
        )
        conv_id = _extract_id(payload)
        if not conv_id:
            raise _OHFailure(
                "protocol",
                f"create response missing conversation id; response tail: {_tail(payload)}",
            )
        ctx.logger.info(f"[OpenHandsBackend] {ctx.sub_id} 会话已创建: {conv_id}")
        return conv_id

    def _poll(self, base: str, api_key: str, conv_id: str,
              budget: float, start: float) -> None:
        """轮询状态直到完成；未识别终态保守继续轮询，超时/失败终态抛 _OHFailure。"""
        while True:
            payload = _request_json(
                f"{base}/conversations/{conv_id}", api_key,
                timeout=self._req_timeout(budget, start),
            )
            status = _extract_status(payload)
            if not status:
                raise _OHFailure(
                    "protocol",
                    f"status response missing status field; response tail: {_tail(payload)}",
                )
            if status in _TERMINAL_OK:
                return
            if status in _TERMINAL_ERR:
                raise _OHFailure(
                    "agent",
                    f"session ended in error status={status!r}; response tail: {_tail(payload)}",
                )
            elapsed = time.monotonic() - start
            # 预算判定放在 sleep 前：剩余时间不足一个轮询间隔即判超时（不吃满预算）
            if elapsed >= budget or elapsed + POLL_INTERVAL > budget:
                raise _OHFailure(
                    "timeout",
                    f"timeout after {elapsed:.1f}s (budget {budget:.0f}s), last status={status!r}",
                )
            time.sleep(POLL_INTERVAL)

    def _fetch_output(self, base: str, api_key: str, conv_id: str,
                      budget: float, start: float) -> str:
        """取回最终执行输出；无法提取（含空输出）即失败——不做假成功。"""
        payload = _request_json(
            f"{base}/conversations/{conv_id}/messages", api_key,
            timeout=self._req_timeout(budget, start),
        )
        output = _extract_output(payload)
        if not output:
            raise _OHFailure(
                "protocol",
                f"cannot extract final output; response tail: {_tail(payload)}",
            )
        return output
