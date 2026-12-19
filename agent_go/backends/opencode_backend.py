"""OpenCode Backend — 通过 opencode CLI（opencode run --format json --auto）执行子任务。

B6（阶段十三）：继 pi 之后第四种 worker backend，契约调研见
docs/design/stage13-b6-opencode-assessment.md。

输出契约（opencode 1.18 实测）：
- stdout 为 NDJSON 事件流，每行一个 JSON 事件，顶层字段 type/sessionID/timestamp/part；
- ``step_finish`` 事件 part 携带 reason（stop=完成 / tool-calls=继续）、
  tokens{input,output,reasoning,cache{read,write}} 与 cost（美元，免费模型为 0）；
- ``tool_use`` 事件 part 携带 tool 工具名与 state.status（completed/error）；
- ``text`` 事件 part.text 为最终回复文本；
- 进程退出码 0 表示流程结束（不代表验证通过，验证仍归 executor）。

与 pi 的关键差异：
- **必须带 --auto**：否则 run 无限挂起等待权限批准（实测 5 分钟零输出零退出）；
- 额度耗尽（Go 套餐月限额）时 opencode 重试 3 次后静默挂起，不退出不报错——
  只能依赖 BackendContext.hard_timeout 兜底，务必配置；
- 事件流不携带 model/provider 信息，计量的 actual_model 取 ctx.routed_model；
- **snapshot 默认禁用**（OPENCODE_CONFIG 注入 {"snapshot": false}）：opencode 的
  影子仓库按 base commit 全局共享，agent_go worktree 场景会跨目录污染主仓库
  （2026-09-05 B6 批量实测，详见 stage13-b6 评估文档）。

轨迹采集（ADR-010 阶段 1 第二数据源）：opencode 的 NDJSON 事件流只在 run()
期间经 stdout 可见（executor 用全新实例调 harvest_trajectory，实例状态不可靠），
因此 run() 结束时把原始事件流落盘到 worktree 同级目录（opencode_events.ndjson），
harvest_trajectory 再读取并防腐翻译为平台事件。全程 fail-open。

仅支持 headless：resolve_backend_name 保证交互模式不路由到 opencode。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .base import BackendContext, BaseBackend, SubtaskResult
from .registry import BackendRegistry
from ..config import meter_event
from ..console import _LazyConsole
from ..utils import worker_extra_cli_args

_console = _LazyConsole()

# opencode 内置只读 agent（plan 禁用 edit/write/bash 变更类工具）。
OPENCODE_READONLY_AGENT = "plan"

# run() 落盘的原始事件流文件名（worktree 同级，即 subtask 目录下）。
EVENTS_FILENAME = "opencode_events.ndjson"

# fork-retry（ADR-010 阶段 3）：run() 每次执行后把事件流中的 sessionID 落盘到
# worktree 同级该文件，供修复重试续跑（opencode run --session <id>）。
SESSION_FILENAME = "opencode_session_id"


def _parse_events(lines: list) -> dict:
    """解析 opencode NDJSON 事件流，聚合最终结果与用量。

    对无法解析的行容错跳过（opencode 可能在 stdout 混入非 JSON 输出）。
    """
    final_text = ""
    prompt_tokens = 0
    completion_tokens = 0
    cost_usd = 0.0
    tool_calls = 0
    tool_errors = 0
    tool_stats: dict[str, int] = {}
    session_id = ""
    saw_error = False
    error_message = ""

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except (ValueError, TypeError):
            continue
        etype = event.get("type", "")
        part = event.get("part", {}) or {}

        if event.get("sessionID") and not session_id:
            session_id = event["sessionID"]

        if etype == "step_finish":
            tokens = part.get("tokens", {}) or {}
            cache = tokens.get("cache", {}) or {}
            prompt_tokens += tokens.get("input", 0) + cache.get("read", 0)
            completion_tokens += tokens.get("output", 0)
            cost_usd += part.get("cost", 0.0) or 0.0
        elif etype == "tool_use":
            name = part.get("tool", "")
            tool_calls += 1
            tool_stats[name] = tool_stats.get(name, 0) + 1
            if (part.get("state") or {}).get("status") == "error":
                tool_errors += 1
        elif etype == "text":
            text = part.get("text", "")
            if text:
                final_text = text
        elif etype == "error":
            # 防御性处理：当前实测未见 error 事件，若未来版本输出则捕获
            saw_error = True
            error_message = str(part.get("message") or event.get("message") or "error event")

    return {
        "final_text": final_text,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost_usd": round(cost_usd, 6),
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_stats": tool_stats,
        "session_id": session_id,
        "saw_error": saw_error,
        "error_message": error_message,
    }


def _truncate(text: object, limit: int = 300) -> str:
    """轨迹摘要截断（与 dsh harvester 同语义：长文本只留前缀）。"""
    s = str(text or "")
    return s if len(s) <= limit else s[:limit] + "..."


def _translate_events(lines: list, routed_model: str = "") -> list:
    """opencode NDJSON 事件流 → 平台轨迹事件（防腐翻译，不原样透传 opencode 格式）。

    保留词汇（与 dsh harvester 同一 schema，排障页直接可渲染）：
    turn/start|end（opencode 单次 run 即一个 turn，合成边界）、step/start|end、
    assistant/message（usage + model，来自 step_finish）、tool/call、tool/result、
    assistant/attempt（error 事件）。text 事件丢弃（最终文本已在 run stdout）。
    不认识的类型跳过；无法解析的行跳过。
    """
    out: list = []
    seq = 0
    step = 0

    def _emit(etype: str, data: dict, ts: object) -> None:
        nonlocal seq
        seq += 1
        out.append({"seq": seq, "time": ts, "type": etype, "data": data})

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except (ValueError, TypeError):
            continue
        etype = event.get("type", "")
        part = event.get("part", {}) or {}
        ts = event.get("timestamp")

        if not out:
            _emit("turn/start", {"turn": 1}, ts)  # 单次 run 合成 turn 边界
        if etype == "step_start":
            step += 1
            _emit("step/start", {"turn": 1, "step": step}, ts)
        elif etype == "tool_use":
            state = part.get("state", {}) or {}
            call_id = part.get("callID", "")
            name = part.get("tool", "")
            _emit("tool/call", {"turn": 1, "step": step, "call_id": call_id,
                                "name": name,
                                "arguments_summary": _truncate(json.dumps(
                                    state.get("input", {}), ensure_ascii=False))}, ts)
            status = state.get("status", "")
            _emit("tool/result", {"turn": 1, "step": step, "call_id": call_id,
                                  "is_error": status == "error",
                                  "result_summary": _truncate(
                                      state.get("output", "") or f"status={status}")}, ts)
        elif etype == "step_finish":
            tokens = part.get("tokens", {}) or {}
            cache = tokens.get("cache", {}) or {}
            _emit("assistant/message", {
                "turn": 1, "step": step,
                "usage": {"inputTokens": tokens.get("input", 0) + cache.get("read", 0),
                          "outputTokens": tokens.get("output", 0),
                          "cacheReadTokens": cache.get("read", 0)},
                "model": routed_model,
                "reason": part.get("reason", "")}, ts)
            _emit("step/end", {"turn": 1, "step": step, "reason": part.get("reason", "")}, ts)
        elif etype == "error":
            _emit("assistant/attempt", {"turn": 1, "step": step,
                                        "error": _truncate(part.get("message")
                                                           or event.get("message") or "error event")}, ts)
        # text 及其余类型丢弃

    if out:
        seq += 1
        out.append({"seq": seq, "time": out[-1]["time"], "type": "turn/end",
                    "data": {"turn": 1, "reason": out[-1]["data"].get("reason", "")}})
    return out


@BackendRegistry.register
class OpenCodeBackend(BaseBackend):
    """通过 opencode CLI 执行子任务（B6）。

    - 命令：opencode run --format json --auto --pure [-m provider/model] <task_md>
    - readonly 模式（ctx.extra.readonly）切换内置只读 agent（--agent plan）；
    - ctx.routed_model 透传 -m（Zen 免费模型形如 opencode/mimo-v2.5-free，
      Go 套餐形如 opencode-go/qwen3.8-flash）；
    - Go 额度耗尽静默挂起由 ctx.hard_timeout 兜底（kill_reason=hard_timeout）。
    """

    name = "opencode"
    supports_fork_retry = True

    def load_resume_session(self, ctx: BackendContext) -> str:
        """读取上次 run() 落盘的 sessionID（fail-open：缺文件/空文件 → ""）。"""
        try:
            path = Path(ctx.worktree).parent / SESSION_FILENAME
            return path.read_text(encoding="utf-8").strip() if path.exists() else ""
        except OSError:
            return ""

    @staticmethod
    def _env_with_snapshot_off(ctx: BackendContext) -> tuple:
        """构造注入 OPENCODE_CONFIG={"snapshot": false} 的环境，返回 (env, 临时配置路径)。

        若调用方已设置 OPENCODE_CONFIG，在其内容基础上合并 snapshot:false（读失败则
        仅用最小配置）。返回路径供运行结束后清理。
        """
        env = dict(ctx.env) if ctx.env else dict(os.environ)
        oc_cfg: dict = {}
        existing = env.get("OPENCODE_CONFIG", "")
        if existing:
            try:
                with open(existing, encoding="utf-8") as f:
                    oc_cfg = json.load(f)
            except (ValueError, OSError):
                oc_cfg = {}
        oc_cfg["snapshot"] = False
        tf = tempfile.NamedTemporaryFile(mode="w", suffix=".json",
                                         prefix="opencode-config-", delete=False)
        json.dump(oc_cfg, tf)
        tf.close()
        env["OPENCODE_CONFIG"] = tf.name
        return env, tf.name

    def run(self, ctx: BackendContext) -> SubtaskResult:
        start = time.time()
        oc_bin = shutil.which("opencode")
        if not oc_bin:
            ctx.logger.error("[OpenCodeBackend] opencode CLI 未安装（见 opencode.ai）")
            return SubtaskResult(
                returncode=127,
                stderr="opencode CLI not found on PATH",
                sandbox_type="opencode",
                backend_time=time.time() - start,
            )

        # --auto 必须：headless 下无交互批准权限的途径，不带会无限挂起。
        # --pure（禁外部插件）在 opencode v2.0.32 已移除——传了会打印 USAGE 后 exit 1
        # （2026-10-22 smoke-direct 锦标赛 opencode 臂全灭根因，见 spec §8 重跑 #3）。
        # 插件隔离改由 OPENCODE_CONFIG 承担（_env_with_snapshot_off 注入的临时 config）。
        cmd = [oc_bin, "run", "--format", "json", "--auto"]
        if ctx.extra.get("readonly"):
            cmd += ["--agent", OPENCODE_READONLY_AGENT]
        if ctx.routed_model:
            cmd += ["-m", ctx.routed_model]
        # fork-retry（ADR-010 阶段 3）：续跑上次会话——模型保留首次探索的上下文，
        # 修复指令（ctx.task_md 含验证失败详情）作为新消息追加，省冷启动重读 token。
        if ctx.resume_session:
            cmd += ["--session", ctx.resume_session]
        # P-5（EXP-ORC）：worker_extra_args["opencode"]
        cmd += worker_extra_cli_args(ctx.config, "opencode", ctx.logger)
        cmd.append(ctx.task_md)

        ctx.logger.info(
            f"[OpenCodeBackend] {ctx.sub_id} 启动 opencode (model={ctx.routed_model or 'default'}"
            f"{', resume=' + ctx.resume_session[:24] if ctx.resume_session else ''})")

        # 禁用 opencode snapshot：其影子仓库按 base commit 全局共享（~/.local/share/
        # opencode/snapshot/<commit>/），agent_go 每个 worktree 都从同一 base commit
        # 起建，影子仓库记录的是首次注册的目录——snapshot 写回会污染主仓库/其他目录
        # （2026-09-05 B6 批量污染根因：fixture 主仓库被写、后续任务 dirty-abort）。
        env, oc_config_path = self._env_with_snapshot_off(ctx)

        proc = subprocess.Popen(
            cmd,
            cwd=str(ctx.worktree),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if ctx.active_pids_lock:
            with ctx.active_pids_lock:
                ctx.active_pids.add(proc.pid)
        else:
            ctx.active_pids.add(proc.pid)

        kill_reason = None
        try:
            timeout = ctx.hard_timeout if ctx.hard_timeout > 0 else None
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Go 套餐额度耗尽等静默挂起场景走这里兜底
            ctx.logger.error(f"[OpenCodeBackend] {ctx.sub_id} 硬超时 ({ctx.hard_timeout}s)，强制终止")
            proc.kill()
            stdout, stderr = proc.communicate()
            kill_reason = "hard_timeout"
        finally:
            if ctx.active_pids_lock:
                with ctx.active_pids_lock:
                    ctx.active_pids.discard(proc.pid)
            else:
                ctx.active_pids.discard(proc.pid)
            if oc_config_path:
                try:
                    os.unlink(oc_config_path)
                except OSError:
                    pass

        elapsed = time.time() - start
        self._persist_events(ctx, stdout or "")
        self._persist_session_id(ctx, stdout or "")
        parsed = _parse_events((stdout or "").splitlines())

        # 零产出（无 tokens/工具调用/最终文本）的退出 0 必须显式映射为失败，
        # 否则 executor 会把「什么都没做」当成功结果进入验证循环，
        # failure_class 被误记为 verification_failure。（同 pi 的处理逻辑）
        zero_work = (
            parsed["prompt_tokens"] == 0
            and parsed["completion_tokens"] == 0
            and parsed["tool_calls"] == 0
            and not parsed["final_text"]
        )
        if zero_work and proc.returncode == 0:
            stderr = (stderr or "") + (
                f"\nopencode error: {parsed['error_message'] or 'zero output (no tokens/tools/text)'}"
            )

        ctx.logger.info(
            f"[OpenCodeBackend] {ctx.sub_id} 结束: rc={proc.returncode}, "
            f"{parsed['tool_calls']} tool_calls ({parsed['tool_errors']} errors), "
            f"{parsed['prompt_tokens']}+{parsed['completion_tokens']} tokens, "
            f"${parsed['cost_usd']:.4f}, {elapsed:.0f}s"
        )
        if parsed["saw_error"]:
            ctx.logger.warning(f"[OpenCodeBackend] {ctx.sub_id} 事件流中出现 error 事件: {parsed['error_message']}")

        self._meter(ctx, parsed, elapsed, proc.returncode, kill_reason)

        if ctx.progress:
            _console.print(f"  ➜ {ctx.sub_id}: ✓ opencode backend {elapsed:.0f}s")

        returncode = proc.returncode if proc.returncode is not None else 1
        if zero_work and returncode == 0:
            returncode = 1
        return SubtaskResult(
            returncode=returncode,
            stdout=parsed["final_text"] or (stdout or ""),
            stderr=stderr or "",
            sandbox_type="opencode",
            backend_time=elapsed,
            kill_reason=kill_reason,
        )

    def _meter(self, ctx: BackendContext, parsed: dict, elapsed: float,
               returncode: int, kill_reason) -> None:
        """写一条聚合计量事件（step_finish 报告了精确 cost，直接采用；免费模型为 0）。"""
        metering_path = (ctx.config or {}).get("_metering_path", "")
        if not metering_path:
            return
        meter_event(metering_path, {
            "role": "worker",
            "virtual_model": "agentgo-worker-opencode",
            "actual_provider": "",
            "actual_model": ctx.routed_model,
            "prompt_tokens": parsed["prompt_tokens"],
            "completion_tokens": parsed["completion_tokens"],
            "cost_usd": parsed["cost_usd"],
            "latency_ms": round(elapsed * 1000, 2),
            "result": "success" if (returncode == 0 and not kill_reason) else "failure",
            "fallback_reason": kill_reason or "",
            "task_id": ctx.task_id,
            "subtask_id": ctx.sub_id,
        })

    @staticmethod
    def _persist_events(ctx: BackendContext, stdout: str) -> None:
        """把原始 NDJSON 事件流落盘到 subtask 目录（worktree 同级），供
        harvest_trajectory 事后读取（executor 用全新实例调钩子，实例状态不可靠）。
        fail-open：写失败仅 warning。"""
        try:
            if not stdout.strip():
                return
            path = Path(ctx.worktree).parent / EVENTS_FILENAME
            path.write_text(stdout, encoding="utf-8")
        except Exception as exc:
            ctx.logger.warning(f"[OpenCodeBackend] {ctx.sub_id} 事件流落盘失败（忽略）: {exc}")

    @staticmethod
    def _persist_session_id(ctx: BackendContext, stdout: str) -> None:
        """从事件流提取 sessionID 落盘（worktree 同级），供 fork-retry 续跑。

        每条 opencode 事件都带 sessionID，取第一条即可；续跑（--session）产生的
        新事件流仍是同一会话，幂等覆盖。fail-open：提取/写失败仅 debug。
        """
        try:
            for line in stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except (ValueError, TypeError):
                    continue
                sid = event.get("sessionID", "")
                if sid:
                    path = Path(ctx.worktree).parent / SESSION_FILENAME
                    path.write_text(sid, encoding="utf-8")
                    return
        except Exception as exc:
            ctx.logger.debug(f"[OpenCodeBackend] {ctx.sub_id} sessionID 落盘失败（忽略）: {exc}")

    def harvest_trajectory(self, ctx: BackendContext, result: SubtaskResult) -> list:
        """ADR-010 阶段 1 第二数据源：读取 run() 落盘的 opencode 事件流，
        防腐翻译为平台事件；全程 fail-open（缺文件/格式漂移仅 warning + []）。"""
        try:
            path = Path(ctx.worktree).parent / EVENTS_FILENAME
            if not path.exists():
                ctx.logger.warning(f"[OpenCodeBackend] {ctx.sub_id} 未找到事件流文件，轨迹采集跳过")
                return []
            trajectory = _translate_events(
                path.read_text(encoding="utf-8").splitlines(), ctx.routed_model)
            if not trajectory:
                return []
            ctx.logger.info(
                f"[OpenCodeBackend] {ctx.sub_id} 轨迹采集: {len(trajectory)} 条平台轨迹")
            return trajectory
        except Exception as exc:  # 防腐边界兜底：任何意外都不影响任务结果
            ctx.logger.warning(f"[OpenCodeBackend] {ctx.sub_id} 轨迹采集失败（忽略）: {exc}")
            return []
