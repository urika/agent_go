"""Agent 多轮对话循环 — 直接 API + 工具执行。

用于方案 C 混合策略的"简单任务"路径：
1. 通过 resolve_provider() 获取路由配置
2. 直接调用 LLM API（支持 tools 参数）
3. 解析响应中的 tool_calls
4. 通过 ToolRegistry 执行工具
5. 重复直到任务完成或达到最大轮数
6. 返回 subprocess.CompletedProcess（兼容现有接口）

不依赖 call_with_role()（因其不支持 tools），但复用路由配置解析。
"""

import json
import random
import re
import time
import subprocess
import logging
import urllib.request
import urllib.error
from collections import deque
from pathlib import Path
from typing import Any, Optional

from .tool_executor import ToolRegistry
from .config import meter_event
from .metrics import estimate_cost

_logger = logging.getLogger(__name__)

# 可重试的 HTTP 状态：限流/超时/冲突/服务端错误。4xx 其余（401/403/404/422…）
# 属配置或形态错误——盲目重试只是烧时间，应立刻失败并给出明确归因
_RETRYABLE_HTTP = frozenset({408, 409, 425, 429})


def _retryable_http(code: int) -> bool:
    return code in _RETRYABLE_HTTP or code >= 500


def _retry_wait(attempt: int, *, base: float = 2.0, max_wait: float = 30.0,
                retry_after: Optional[str] = None, jitter: float = 0.25) -> float:
    """指数退避 + 抖动，并尊重服务端 ``Retry-After``（秒），统一封顶 ``max_wait``。

    ``attempt`` 从 1 起：base^attempt → 2s／4s／8s…，再上浮至 (1+jitter) 倍以内。
    """
    wait = min(max_wait, base ** attempt)
    if retry_after:
        try:
            wait = min(max_wait, max(wait, float(str(retry_after).strip())))
        except (TypeError, ValueError):
            pass
    return wait + random.uniform(0.0, wait * jitter) if wait > 0 else 0.0


# 归因用：只读/写工具分类（与 ToolRegistry 工具面保持一致的最小集合）
_READ_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "Bash", "WebFetch", "mcp__proxy"})
_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})


def _normalize_args(args: Any) -> str:
    """参数规范化摘要：稳定序列化（键排序），保证相同调用产生相同摘要。"""
    try:
        return json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)[:200]
    except (TypeError, ValueError):
        return repr(args)[:200]


def _extract_files(seq: list) -> list:
    """从 (tool, 规范化参数摘要) 序列中提取涉及文件路径（去重保序）。"""
    files = []
    for _, digest in seq:
        try:
            args = json.loads(digest)
        except (TypeError, ValueError):
            continue
        if not isinstance(args, dict):
            continue
        for key in ("file_path", "path", "notebook_path", "command"):
            val = args.get(key)
            if isinstance(val, str) and val and val not in files:
                files.append(val)
                break
    return files


def attribute_stuck(seq: list) -> dict:
    """从最近调用序列提取最小重复 n-gram 并生成归因（先试 n=2，覆盖不了再 n=3）。

    Returns:
        {'pattern': 'Read→Edit→Edit', 'files': [...], 'advice': ...}；
        序列为空或找不到重复片段时 pattern 为空串、advice 为通用建议。
    """
    tools = [t for t, _ in seq]
    n = len(tools)
    pattern: list = []
    if n >= 2:
        for size in (2, 3):
            if size > n:
                break
            # 在序列尾部找周期 size 的最小重复片段（末尾片段自重复 ≥2 次）
            tail = tools[n - size:]
            if tail == tools[n - 2 * size:n - size]:
                pattern = tail
                break
        if not pattern:
            pattern = tools[-2:] if n >= 2 else tools[-1:]
    pattern_str = "→".join(pattern)

    files = _extract_files(seq)
    # 读/写分类看整个最近窗口（读-写循环的判定基于近期行为，而非仅重复片段）
    seq_tools = set(tools)
    has_read = bool(seq_tools & _READ_TOOLS)
    has_write = bool(seq_tools & _WRITE_TOOLS)
    if has_read and has_write:
        advice = "检测到读-写循环：建议先运行验证/测试再继续写，而不是反复读改同一文件。"
    elif has_read and not has_write:
        advice = "纯读循环无进展：建议放宽检索关键词/换检索词，或改用其他检索方式。"
    else:
        advice = "重复执行相同命令无进展：建议调整参数或改用其他工具。"
    return {"pattern": pattern_str, "files": files, "advice": advice}


def _anthropic_messages(messages: list) -> list:
    """将内部消息格式转换为 Anthropic 格式。"""
    result = []
    for msg in messages:
        role = msg["role"]
        content = msg["content"]
        if role == "tool":
            result.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": msg.get("tool_call_id", ""),
                    "content": content,
                }],
            })
        else:
            result.append({"role": role, "content": content})
    return result


def _openai_messages(messages: list) -> list:
    """将内部消息格式转换为 OpenAI 兼容格式。"""
    result = []
    for msg in messages:
        role = msg["role"]
        content = msg["content"]
        if role == "tool":
            result.append({
                "role": "tool",
                "tool_call_id": msg.get("tool_call_id", ""),
                "content": content,
            })
        else:
            result.append({"role": role, "content": content})
    return result


def _parse_tool_calls(response_data: dict, provider: str) -> list[dict]:
    """从 API 响应中提取 tool_calls。

    Returns:
        list[dict]: 每个元素有 name, input, id 字段。空列表表示无工具调用。
    """
    tool_calls = []
    if provider == "anthropic":
        content_blocks = response_data.get("content", [])
        for block in content_blocks:
            if block.get("type") == "tool_use":
                tool_calls.append({
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "input": block.get("input", {}),
                })
    else:
        choices = response_data.get("choices", [])
        if choices:
            msg = choices[0].get("message", {})
            raw_calls = msg.get("tool_calls", [])
            for tc in raw_calls:
                try:
                    arguments = json.loads(tc.get("function", {}).get("arguments", "{}"))
                except (json.JSONDecodeError, TypeError):
                    arguments = {}
                tool_calls.append({
                    "id": tc.get("id", ""),
                    "name": tc.get("function", {}).get("name", ""),
                    "input": arguments,
                })
    return tool_calls


def _assistant_message(tool_calls: list[dict], text: str, provider: str) -> dict:
    """构建 assistant 角色消息，包含工具调用信息。"""
    if provider == "anthropic":
        content_blocks = []
        if text:
            content_blocks.append({"type": "text", "text": text})
        for tc in tool_calls:
            content_blocks.append({
                "type": "tool_use",
                "id": tc["id"],
                "name": tc["name"],
                "input": tc["input"],
            })
        return {"role": "assistant", "content": content_blocks}
    else:
        msg: dict[str, Any] = {"role": "assistant", "content": text or None}
        if tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": json.dumps(tc["input"], ensure_ascii=False),
                    },
                }
                for tc in tool_calls
            ]
        return msg


def _error_summary(e: Exception) -> str:
    """简洁的错误摘要（用于日志和异常消息）。"""
    msg = str(e)[:100]
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code} {e.reason}"
    if isinstance(e, urllib.error.URLError):
        return f"URL 错误: {e.reason}"
    return msg


class AgentLoop:
    """多轮 Agent 对话循环 — 直接 API + 工具执行。"""

    def __init__(self, logger: logging.Logger = _logger):
        self.logger = logger

    def run(
        self,
        prompt: str,
        worktree: Path,
        pc: Any,
        api_key: str,
        config: dict,
        tag_name: str = "",
        sub_id: str = "",
        task_id: str = "",
        readonly: bool = False,
        scope_hint: str = "",
    ) -> subprocess.CompletedProcess:
        """执行多轮 Agent 对话。

        Args:
            prompt: 初始 prompt（TASK.md 内容）
            worktree: worktree 路径
            pc: ProviderConfig 或 RoleRoute（由调用方传入）
            api_key: API 密钥
            config: 完整配置
            tag_name: git tag 名称（由 executor 生成）
            sub_id: 子任务 ID
            task_id: 任务 ID
            readonly: explore 只读模式（只暴露只读工具，屏蔽 Write/Edit）
            scope_hint: 子任务声明的 files_hint（逗号/空白分隔），写工具越界时
                在工具结果中追加 advisory 警告（不硬阻断）

        Returns:
            subprocess.CompletedProcess（兼容现有接口）
        """
        # 兼容 RoleRoute 和 ProviderConfig 两种入参
        if hasattr(pc, 'primary'):
            pc = pc.primary
        provider = pc.provider
        base_url = pc.base_url
        model = pc.model

        agent_loop_cfg = config.get("agent_loop", {})
        max_turns = agent_loop_cfg.get("max_turns", 20)
        max_duration = agent_loop_cfg.get("max_duration", 600)  # 全局超时（秒）
        api_timeout = agent_loop_cfg.get("api_timeout", 120)     # 单次 API 调用超时（秒）
        # 网络抖动鲁棒性（B2 复测前置①）：尝试次数与单次退避上限可调
        api_max_retries = int(agent_loop_cfg.get("api_max_retries", 3))
        api_retry_max_wait = float(agent_loop_cfg.get("api_retry_max_wait", 30))
        metering_path = config.get("_metering_path", "")

        tools = ToolRegistry.definitions(readonly=readonly)
        # S9-A: 合并外部 MCP 工具（如有连接池透传）
        _mcp_pool = config.get("_mcp_pool") if config else None
        if _mcp_pool is not None:
            try:
                # T08 代理工具模式（默认）：单代理工具动态发现；tool_mode=full 回退全量注入
                _mcp_mode = (config.get("mcp_client", {}) or {}).get("tool_mode", "proxy")
                _mcp_tools = _mcp_pool.tool_definitions() if _mcp_mode == "full" \
                    else _mcp_pool.proxy_definitions()
                if _mcp_tools:
                    tools = tools + _mcp_tools
            except Exception:
                pass  # MCP 工具获取失败，只用原生工具

        messages = [{"role": "user", "content": prompt}]

        exit_code = 0
        total_cost = 0.0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_tool_calls = 0
        tool_stats: dict[str, int] = {}
        loop_start = time.time()

        # B2 stuck/no-progress/scope 检测（均可经 agent_loop.* 配置调整）
        _stuck_threshold = agent_loop_cfg.get("stuck_repeat_threshold", 3)
        _no_progress_turns = agent_loop_cfg.get("no_progress_turns", 8)
        _scope_hints = [t for t in re.split(r"[,\s]+", scope_hint or "") if t]
        _last_sig = None
        _repeat_count = 0
        # stuck 归因（B2 扩展）：滚动记录最近 8 次 (tool, 规范化参数摘要)，
        # 触发提醒时提取最小重复 n-gram 生成归因文本（触发/终止逻辑不变）
        _call_history: "deque[tuple[str, str]]" = deque(maxlen=8)
        _stuck_attribution = None
        _stuck_nudged = False
        stuck_detected = False
        no_progress = False
        _turns_since_write = 0

        for turn in range(max_turns):
            # 全局超时检查
            elapsed = time.time() - loop_start
            if elapsed > max_duration:
                self.logger.warning(
                    f"[AgentLoop] 全局超时 ({elapsed:.0f}s > {max_duration}s)，强制结束"
                )
                exit_code = 1
                break

            self.logger.info(f"[AgentLoop] turn={turn+1}/{max_turns} (elapsed={elapsed:.0f}s)")

            content, tool_calls, cost, pt, ct = self._call_api(
                provider, base_url, model, api_key, messages, tools,
                metering_path, task_id, sub_id, timeout=api_timeout,
                max_retries=api_max_retries, retry_max_wait=api_retry_max_wait,
            )
            total_cost += cost
            total_prompt_tokens += pt
            total_completion_tokens += ct

            # 记录每个工具调用次数
            for tc in tool_calls:
                total_tool_calls += 1
                tool_stats[tc["name"]] = tool_stats.get(tc["name"], 0) + 1

            if not tool_calls:
                self.logger.info(
                    f"[AgentLoop] 无工具调用，任务完成 (total_cost=${total_cost:.4f})"
                )
                break

            messages.append(_assistant_message(tool_calls, content, provider))

            _wrote_this_turn = False
            for tc in tool_calls:
                self.logger.info(f"[AgentLoop] 执行 {tc['name']}(...)")
                # stuck 检测：连续相同（工具+参数）签名计数
                _sig = (tc["name"], json.dumps(tc["input"], ensure_ascii=False, sort_keys=True))
                _call_history.append((tc["name"], _normalize_args(tc["input"])))
                if _sig == _last_sig:
                    _repeat_count += 1
                else:
                    _repeat_count = 1
                    _last_sig = _sig
                # S9-A: MCP 工具按 mcp__ 前缀路由到连接池，原生工具走 ToolRegistry
                if tc["name"].startswith("mcp__"):
                    _mcp_pool = config.get("_mcp_pool") if config else None
                    result = _mcp_pool.dispatch(tc["name"], tc["input"]) if _mcp_pool is not None \
                        else {"success": False, "error": "MCP 池不可用"}
                else:
                    result = ToolRegistry.execute(tc["name"], tc["input"], worktree, readonly=readonly)
                # scope advisory：写工具落在 files_hint 声明范围外时追加提示（不阻断）
                if _scope_hints and tc["name"] in ("Write", "Edit") and result.get("success"):
                    _fp = str(tc["input"].get("file_path", ""))
                    if _fp and not any(h in _fp for h in _scope_hints):
                        result["output"] = (result.get("output", "")
                                            + f"\n⚠️ scope 提示：{_fp} 不在本子任务声明的 files_hint"
                                              f"（{scope_hint}）范围内，请确认是否越界。")
                        self.logger.warning(f"[AgentLoop] scope 越界写入: {_fp}（files_hint={scope_hint}）")
                if tc["name"] in ("Write", "Edit") and result.get("success"):
                    _wrote_this_turn = True
                result_str = result.get("output", "") or result.get("error", "")
                self.logger.debug(f"[AgentLoop] {tc['name']} 结果: {result_str[:200]}")
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(result, ensure_ascii=False)[:4000],
                })

            # stuck 处置：首次达阈值注入提醒；提醒后仍重复则判定卡死，终止循环
            if _repeat_count > _stuck_threshold and _stuck_nudged:
                self.logger.warning(
                    f"[AgentLoop] stuck 检测：提醒后仍重复相同工具调用（{tc['name']}），强制结束"
                )
                stuck_detected = True
                exit_code = 1
                break
            if _repeat_count >= _stuck_threshold and not _stuck_nudged:
                _stuck_nudged = True
                self.logger.warning(f"[AgentLoop] stuck 检测：连续 {_repeat_count} 次重复相同工具调用")
                _stuck_attribution = attribute_stuck(list(_call_history))
                _attr_text = (
                    f"【stuck 归因】重复模式：{_stuck_attribution['pattern']}；"
                    f"涉及文件：{', '.join(_stuck_attribution['files']) or '（无）'}；"
                    f"建议：{_stuck_attribution['advice']}"
                )
                self.logger.info(f"[AgentLoop] {_attr_text}")
                messages.append({
                    "role": "user",
                    "content": "系统提示：你已连续多次重复完全相同的工具调用且没有进展。"
                               "请换一种方式：检查之前的工具结果、调整参数或改用其他工具。\n"
                               + _attr_text,
                })

            # no-progress 信号：连续多轮无成功写入（只记信号，不终止——终态判定归 wrapper 验证）
            _turns_since_write = 0 if _wrote_this_turn else _turns_since_write + 1
            if not no_progress and _turns_since_write >= _no_progress_turns:
                no_progress = True
                self.logger.warning(
                    f"[AgentLoop] no-progress：连续 {_turns_since_write} 轮无成功 Write/Edit"
                )

            # 窗口管理：超过 40 条消息时丢弃早期历史
            if len(messages) > 40:
                keep = [messages[0]] + messages[-30:]
                self.logger.info(f"[AgentLoop] 消息窗口压缩: {len(messages)} → {len(keep)}")
                messages = keep
        else:
            self.logger.warning(f"[AgentLoop] 达到最大轮数 ({max_turns})，强制结束")
            exit_code = 1

        total_duration = round(time.time() - loop_start, 2)
        self.logger.info(
            f"[AgentLoop] 汇总: {turn+1} 轮, {total_tool_calls} 工具调用, "
            f"${total_cost:.4f}, {total_duration}s"
            f"{' [stuck]' if stuck_detected else ''}{' [no-progress]' if no_progress else ''}"
        )

        # 写入汇总计量事件
        _meter = {
            "role": "worker",
            "virtual_model": "agentgo-worker",
            "actual_provider": provider,
            "actual_model": model,
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
            "cost_usd": round(total_cost, 6),
            "result": "success" if exit_code == 0 else "failed",
            "loop_turns": turn + 1,
            "total_tool_calls": total_tool_calls,
            "tool_stats": tool_stats,
            "duration_sec": total_duration,
            "stuck_detected": stuck_detected,
            "no_progress": no_progress,
            "task_id": task_id,
            "subtask_id": sub_id,
        }
        # stuck 归因：仅在触发过时新增嵌套键（未触发则不出现，向后兼容）
        if _stuck_attribution is not None:
            _meter["stuck_attribution"] = _stuck_attribution
        meter_event(metering_path, _meter)

        # Git add + commit + tag
        if tag_name:
            try:
                subprocess.run(
                    ["git", "add", "-A"],
                    cwd=str(worktree), capture_output=True, timeout=30,
                )
                diff = subprocess.run(
                    ["git", "diff", "--cached", "--stat"],
                    cwd=str(worktree), capture_output=True, text=True, timeout=10,
                )
                if diff.stdout.strip():
                    subprocess.run(
                        ["git", "commit", "-m", f"{sub_id}: 直接 API 执行"],
                        cwd=str(worktree), capture_output=True, timeout=30,
                    )
                subprocess.run(
                    ["git", "tag", "-f", tag_name],
                    cwd=str(worktree), capture_output=True, timeout=10,
                )
            except Exception as e:
                self.logger.warning(f"[AgentLoop] git 操作失败: {e}")

        return subprocess.CompletedProcess([], exit_code, stdout="")

    def _call_api(
        self,
        provider: str,
        base_url: str,
        model: str,
        api_key: str,
        messages: list,
        tools: list,
        metering_path: str,
        task_id: str,
        sub_id: str,
        timeout: int = 120,
        max_retries: int = 3,
        retry_max_wait: float = 30.0,
    ) -> tuple[str, list[dict], float, int, int]:
        """调用 LLM API 并解析响应。

        Args:
            timeout: 单次 API 调用超时（秒）
            max_retries: 网络/限流类错误的最大尝试次数（含首次）
            retry_max_wait: 单次退避上限（秒）；服务端 Retry-After 也受此封顶

        Returns:
            (text_content, tool_calls, cost_usd, prompt_tokens, completion_tokens)
        """
        headers = {"Content-Type": "application/json"}
        if provider == "anthropic":
            headers["x-api-key"] = api_key
            headers["anthropic-version"] = "2023-06-01"
            payload_messages = _anthropic_messages(messages)
            payload = {
                "model": model,
                "max_tokens": 4096,
                "temperature": 0.2,
                "messages": payload_messages,
                "tools": tools,
            }
        else:
            headers["Authorization"] = f"Bearer {api_key}"
            payload_messages = _openai_messages(messages)
            payload = {
                "model": model,
                "max_tokens": 4096,
                "messages": payload_messages,
                "tools": tools,
            }

        start = time.time()
        req = urllib.request.Request(
            base_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        # API 重试：网络/限流类错误指数退避（含抖动与 Retry-After）；配置类 4xx 不重试
        max_retries = max(1, int(max_retries))
        last_error: Optional[Exception] = None
        response_data = None
        for attempt in range(1, max_retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    response_data = json.loads(resp.read())
                last_error = None
                break
            except urllib.error.HTTPError as e:
                last_error = e
                if not _retryable_http(e.code):
                    self.logger.error(
                        f"[AgentLoop] API 返回 HTTP {e.code}（不可重试，检查配置/密钥/模型名）："
                        f"{_error_summary(e)}"
                    )
                    raise RuntimeError(
                        f"API 调用失败（HTTP {e.code}，不重试）: {_error_summary(e)}"
                    ) from e
                retry_after = e.headers.get("Retry-After") if e.headers else None
                if attempt < max_retries:
                    wait = _retry_wait(attempt, max_wait=retry_max_wait, retry_after=retry_after)
                    self.logger.warning(
                        f"[AgentLoop] API 调用失败 (attempt={attempt}/{max_retries}): "
                        f"{_error_summary(e)}，{wait:.1f}s 后重试"
                    )
                    time.sleep(wait)
                else:
                    self.logger.error(
                        f"[AgentLoop] API 调用 {max_retries} 次均失败，放弃: {_error_summary(e)}"
                    )
                    raise RuntimeError(
                        f"API 调用失败（已重试 {max_retries} 次）: {_error_summary(e)}"
                    ) from e
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last_error = e
                if attempt < max_retries:
                    wait = _retry_wait(attempt, max_wait=retry_max_wait)
                    self.logger.warning(
                        f"[AgentLoop] API 调用失败 (attempt={attempt}/{max_retries}): "
                        f"{_error_summary(e)}，{wait:.1f}s 后重试"
                    )
                    time.sleep(wait)
                else:
                    self.logger.error(
                        f"[AgentLoop] API 调用 {max_retries} 次均失败，放弃: {_error_summary(e)}"
                    )
                    raise RuntimeError(
                        f"API 调用失败（已重试 {max_retries} 次）: {_error_summary(e)}"
                    ) from e
        if response_data is None:
            raise RuntimeError(f"API 调用失败: {last_error}") from last_error
        data = response_data

        latency_ms = round((time.time() - start) * 1000, 2)

        usage = data.get("usage", {})
        pt = usage.get("input_tokens") or usage.get("prompt_tokens", 0)
        ct = usage.get("output_tokens") or usage.get("completion_tokens", 0)
        cost = estimate_cost(provider, model, pt, ct)

        text = ""
        tool_calls = _parse_tool_calls(data, provider)

        if provider == "anthropic":
            for block in data.get("content", []):
                if block.get("type") == "text":
                    text = block.get("text", "")
                    break
        else:
            choices = data.get("choices", [])
            if choices:
                text = choices[0].get("message", {}).get("content", "") or ""

        meter_event(metering_path, {
            "role": "worker",
            "virtual_model": "agentgo-worker-loop",
            "actual_provider": provider,
            "actual_model": model,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "cost_usd": round(cost, 6),
            "latency_ms": latency_ms,
            "result": "success",
            "fallback_reason": "",
            "task_id": task_id,
            "subtask_id": sub_id,
        })

        self.logger.info(
            f"[AgentLoop] API 响应: {pt}+{ct} tokens, ${cost:.4f}, "
            f"{len(tool_calls)} tool_calls"
        )

        return text, tool_calls, cost, pt, ct
