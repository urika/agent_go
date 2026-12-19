"""Codex Backend — 通过 Codex CLI 非交互模式（codex exec）执行子任务。

阶段十五 U1（worker 锦标赛基建，REQ-001）：第七种 worker backend，
封装 Codex CLI 的 headless 执行。真机冒烟未做（spec §7 已知风险：CLI
安装形态/输出格式未在本仓实测，2 任务冒烟通过才进锦标赛），因此：

- 输出解析保持宽容：stdout 纯文本直取；JSON/NDJSON 形态尽力提取文本
  字段，提取不到退回原文，解析器永不抛异常；rc=0 且提取结果为空才判
  零产出失败（同 dsh 零产出语义）；stderr 只保留尾部（末 _STDERR_TAIL
  字符）防巨量事件流撑爆结果对象；
- 未实测的 CLI 标志（沙箱/审批档位等）不硬编码，真机联调经
  config backends.codex.exec_args（list，默认空）注入；
- 无计量写入：GPT-6 Astra 计费未入 pricing.py（spec §3 不动区域），
  成本读数缺失由锦标赛报告器显式标 unknown；
- CLI 缺失 fail-fast：returncode=127 + 明确归因 stderr，不抛异常
  （infrastructure_failure 语义，镜像 dsh 对 npx 缺失的处理）。

仅支持 headless：resolve_backend_name 保证交互模式不路由到 codex，
backend 内亦防御性拒绝（镜像 dsh）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Optional

from .base import BackendContext, BaseBackend, SubtaskResult
from .registry import BackendRegistry
from ..console import _LazyConsole
from ..utils import worker_extra_cli_args

_console = _LazyConsole()

# stderr 尾部保留长度：codex exec 可能把事件/思考流打到 stderr，
# 只保留末尾进 SubtaskResult，防止巨量日志撑爆 meta.json。
_STDERR_TAIL = 2000
# JSON 形态 stdout 的候选文本键（按序探测；纯文本输出不走此路径）。
_TEXT_KEYS = ("response", "text", "message", "output")


def _tail(text: str, limit: int = _STDERR_TAIL) -> str:
    """保留文本尾部（超长时截去头部），None 安全。"""
    text = text or ""
    return text if len(text) <= limit else text[-limit:]


def _text_from_json(raw: str) -> Optional[str]:
    """把单段文本按 JSON 对象解析并提取文本字段；非 JSON/无文本返回 None。"""
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    for key in _TEXT_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    # codex exec --json 事件流形态：{"type": "item.completed", "item": {..., "text": ...}}
    item = obj.get("item")
    if isinstance(item, dict):
        val = item.get("text")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_final_text(stdout: str) -> str:
    """宽容提取 codex exec 的最终内容（fail-open，永不抛异常）。

    优先级：整体单 JSON 对象 → NDJSON 事件流（取最后一条可提取文本的
    事件）→ stdout 原文（strip 后）。解析器不确定的形态不制造失败；
    零内容判定（rc=0 且提取结果为空）由 run() 按零产出语义处理。
    """
    text = (stdout or "").strip()
    if not text:
        return ""
    single = _text_from_json(text)
    if single is not None:
        return single
    if text.lstrip().startswith("{"):
        extracted = []
        for line in text.splitlines():
            piece = _text_from_json(line.strip())
            if piece:
                extracted.append(piece)
        if extracted:
            return extracted[-1]
    return text


@BackendRegistry.register
class CodexBackend(BaseBackend):
    """通过 Codex CLI 非交互模式（codex exec）执行子任务（阶段十五 U1）。

    - 命令：codex exec [--model <m>] [<exec_args...>] <task_md>，
      cwd=worktree、stdin 关闭（DEVNULL）防交互挂起，任务文本走 argv
      positional（同 dsh/pi 形态）；
    - 模型优先级：ctx.routed_model → backends.codex.model → CLI 默认（记日志）；
    - CLI 缺失 fail-fast（rc=127 + 明确归因）；挂起由 ctx.hard_timeout
      兜底（kill_reason=hard_timeout）；
    - 输出宽容解析见 _extract_final_text；stderr 只保留尾部。
    """

    name = "codex"
    # codex exec 无已验证的会话续跑形态，fork-retry 不声明支持（冷启动）。
    supports_fork_retry = False

    @classmethod
    def available(cls) -> bool:
        """codex CLI 已安装（PATH 可见）即视为可用。"""
        return bool(shutil.which("codex"))

    def run(self, ctx: BackendContext) -> SubtaskResult:
        start = time.time()
        if not ctx.headless:
            err = "codex backend 仅支持 headless 模式"
            ctx.logger.error(f"[CodexBackend] {err}")
            return SubtaskResult(returncode=2, stderr=err, sandbox_type="codex",
                                 backend_time=time.time() - start)
        codex_path = shutil.which("codex")
        if not codex_path:
            err = "codex CLI not found in PATH（worker_backend=codex 需要先安装 Codex CLI）"
            ctx.logger.error(f"[CodexBackend] {err}")
            return SubtaskResult(returncode=127, stderr=err, sandbox_type="codex",
                                 backend_time=time.time() - start)

        cfg = self._codex_cfg(ctx)
        model = (ctx.routed_model or "").strip() or self._default_model(ctx, cfg)
        exec_args = self._exec_args(ctx, cfg)

        cmd = [codex_path, "exec"]
        if model:
            cmd += ["--model", model]
        cmd += exec_args
        # P-5（EXP-ORC）：worker_extra_args["codex"]（与 backends.codex.exec_args 叠加，均为追加语义）
        cmd += worker_extra_cli_args(ctx.config, "codex", ctx.logger)
        cmd.append(ctx.task_md)
        ctx.logger.info(
            f"[CodexBackend] {ctx.sub_id} 启动 codex exec "
            f"(model={model or 'CLI默认'}, extra_args={len(exec_args)})"
        )

        env = dict(ctx.env) if ctx.env else dict(os.environ)
        proc = subprocess.Popen(
            cmd,
            cwd=str(ctx.worktree),
            env=env,
            stdin=subprocess.DEVNULL,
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
            ctx.logger.error(f"[CodexBackend] {ctx.sub_id} 硬超时 ({ctx.hard_timeout}s)，强制终止")
            proc.kill()
            stdout, stderr = proc.communicate()
            kill_reason = "hard_timeout"
        finally:
            if ctx.active_pids_lock:
                with ctx.active_pids_lock:
                    ctx.active_pids.discard(proc.pid)
            else:
                ctx.active_pids.discard(proc.pid)

        elapsed = time.time() - start
        final_text = _extract_final_text(stdout or "")

        # 零产出（rc=0 但提取不到内容）显式映射为失败（同 dsh 语义）——
        # codex exec 对部分错误也可能退出 0，以 stdout 有无内容为准。
        zero_work = proc.returncode == 0 and not final_text
        if zero_work:
            stderr = (stderr or "") + "\ncodex error: zero output (empty stdout)"

        ctx.logger.info(f"[CodexBackend] {ctx.sub_id} 结束: rc={proc.returncode}, {elapsed:.0f}s")

        if ctx.progress:
            _console.print(f"  ➜ {ctx.sub_id}: ✓ codex backend {elapsed:.0f}s")

        returncode = proc.returncode if proc.returncode is not None else 1
        if zero_work and returncode == 0:
            returncode = 1
        return SubtaskResult(
            returncode=returncode,
            stdout=final_text,
            stderr=_tail(stderr),
            sandbox_type="codex",
            backend_time=elapsed,
            kill_reason=kill_reason,
        )

    @staticmethod
    def _codex_cfg(ctx: BackendContext) -> dict:
        """读 config 的 backends.codex 配置段（缺失/类型异常回退空 dict）。"""
        backends = (ctx.config or {}).get("backends")
        if not isinstance(backends, dict):
            return {}
        cfg = backends.get("codex")
        return cfg if isinstance(cfg, dict) else {}

    @staticmethod
    def _default_model(ctx: BackendContext, cfg: dict) -> str:
        """config 段默认模型；两处均空时用 CLI 默认并记日志。"""
        model = str(cfg.get("model", "") or "").strip()
        if not model:
            ctx.logger.info(
                "[CodexBackend] 未指定模型（routed_model / backends.codex.model 均空），"
                "使用 codex CLI 默认模型"
            )
        return model

    @staticmethod
    def _exec_args(ctx: BackendContext, cfg: dict) -> list:
        """额外 CLI 参数（backends.codex.exec_args，list[str]）；类型异常忽略并告警。"""
        args = cfg.get("exec_args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            ctx.logger.warning(f"[CodexBackend] backends.codex.exec_args 非字符串列表，忽略: {args!r}")
            return []
        return list(args)
