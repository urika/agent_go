import os
import subprocess
import re
import sys
import time
import shlex
import shutil
import logging
import json
import threading
from dataclasses import replace as _ctx_replace
from pathlib import Path
from typing import Any, Optional, Union

from .console import _LazyConsole
from .config import log_event, safe_input, meter_event, write_censored_event
from .utils import _format_commit, _is_safe_verification_command, _log_rejected_command, _safe_optional_call, classify_verification_scope
from .subtask import _git_merge_upstream
from .agents import load_agent_type, get_agent_env
from .backends import BackendContext, BackendRegistry, resolve_backend_name, repair_timeout, run_repair
from .git_utils import _worktree_create, init_git_repo
from .metrics import collect_timing, collect_change_stats, collect_merge_result
from .artifacts import ARTIFACT_DIR_NAME
from .events import emit_event
from .responsibility_registry import build_registry_entry, log_registry_event
from . import diag
from . import watchdog_v2
# 解耦原则：evaluator 是可选增强，不静态 import（避免核心模块强绑增强模块的传递依赖）。
# 改为调用点（_verify_changes 内 evaluator_enabled 守卫后）动态 import。

console = _LazyConsole()
# 中断状态由 pipeline 按 subtask 传入；不在模块级共享，避免并发任务互相影响。
__all__ = ["run_subtask"]


def _resolve_env_value(value: str) -> str:
    """解析 config 字符串中的 ${VAR} 占位符为环境变量值。

    用例：config.json 中写 "api_key": "${DEEPSEEK_API_KEY}" 时，
    这个函数会从 os.environ 读取 DEEPSEEK_API_KEY 的真实值并返回。
    未匹配到 ${VAR} 占位符则原样返回。
    """
    if not isinstance(value, str) or "${" not in value:
        return value
    import re as _re
    pattern = _re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
    def _replace(match):
        var_name = match.group(1)
        return os.environ.get(var_name, match.group(0))  # 未设置时保留原样
    return pattern.sub(_replace, value)


def _fallback_model_for_retry(config: dict, difficulty: str, retry_count: int,
                              current_model: str = "") -> str:
    """Return the configured model for a verification retry.

    P0 uses a list as an ordered upgrade chain; the legacy single-value mapping
    remains a fallback for existing configurations. Empty entries and repeating
    the current model are ignored by the caller.
    """
    chains = config.get("worker_models_fallback_chain", {}) or {}
    chain = chains.get(difficulty, []) if isinstance(chains, dict) else []
    if isinstance(chain, str):
        chain = [chain] if chain else []
    if isinstance(chain, list):
        index = retry_count - 1
        if 0 <= index < len(chain) and chain[index]:
            return str(chain[index])
    legacy = config.get("worker_models_fallback", {}) or {}
    if isinstance(legacy, dict):
        value = legacy.get(difficulty, "")
        if value and value != current_model:
            return str(value)
    return ""


# 本地后端真实模型名探测缓存：{(base_url, host, port): model_name}
_local_model_probe_cache: dict = {}


def _probe_local_model(base_url: str, timeout: float = 2.0) -> str:
    """探测本地代理后端的真实模型名。

    本地代理（如 llama.cpp anthropic_proxy）通过 SIGHUP 切换模型时，
    /v1/models 只暴露固定 claude 别名，但状态接口暴露当前 MODEL_NAME
    （如 mlx-community/Qwen3.6-27B-4bit）。探测顺序（A-2 契约迁移）：
      1. 结构化接口 GET /api/status（契约 api_version≥2，R1）的 backend.model_name；
      2. 旧代理回退：解析 /status HTML 页面的第一个 "Model" 字段
         （脆契约兼容路径，保留一个版本周期后移除）。

    Args:
        base_url: 本地后端 base URL（如 http://127.0.0.1:4000）
        timeout: HTTP 超时秒数

    Returns:
        真实模型名；探测失败时返回空字符串。
    """
    if not base_url:
        return ""
    key = base_url.rstrip("/")
    _hit = _probe_lookup(_local_model_probe_cache, "model", key)
    if _hit is not None:
        return str(_hit)
    model = ""
    # 1. 结构化路径：/api/status JSON → backend.model_name（fail-open）
    _status = diag.fetch_json(key, "/api/status", timeout)
    if isinstance(_status, dict):
        _backend = _status.get("backend")
        if isinstance(_backend, dict) and _backend.get("model_name"):
            model = str(_backend["model_name"]).strip()
    # 2. 兼容路径：/status HTML 解析（旧代理无 /api/status 时）
    if not model:
        try:
            import urllib.request as _urlreq
            status_url = key + "/status"
            req = _urlreq.Request(status_url, headers={"User-Agent": "agent_go-probe/1.0"})
            with _urlreq.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            # 解析 "Model" 字段（本地后端真实模型名）。兼容多种结构：
            #   1. <span class="label">Model</span><span class="value">...（llama.cpp 原生 / 自定义代理）
            #   2. <th>Model</th><td>...（表格结构）
            #   3. 纯文本 "Model: xxx" / "Model xxx"（fallback）
            # 仅缓存成功结果——失败不缓存，代理 SIGHUP 切换/短暂不可达恢复后能重新探测。
            m = re.search(r'<span class="label">Model</span><span class="value">([^<]+)</span>', body)
            if not m:
                m = re.search(r'<th[^>]*>Model</th>\s*<td[^>]*>([^<]+)</td>', body)
            if not m:
                m = re.search(r'Model[:：]\s*([^\s<]+)', body)
            if not m:
                m = re.search(r'MODEL_NAME["\s:：=]+([\w./\-]+)', body, re.I)
            if m:
                model = m.group(1).strip()
        except Exception:
            model = ""
    # 成功长 TTL（SIGHUP 切换后窗口自愈）；失败也写（短 TTL 退避，防 /status 重发洪泛）
    _probe_store(_local_model_probe_cache, "model", key, model, bool(model))
    return model


# 本地后端验证缓存：base_url → (is_really_local, actual_model)。
# 探测调用有真实 API 成本，缓存避免每子任务重复探测。
_local_verify_cache: dict[str, tuple[bool, str]] = {}

# R8 路由归因探测缓存：base_url+routed_model → (route_target, route_actual_model, reason)。
_route_attr_cache: dict[str, tuple[str, str, str]] = {}

# ── 探测 TTL 缓存（2026-09-06 probe 洪泛修复）──────────────────────────────
# 原机制「进程内 dict + 仅成功缓存」有两个洪泛放大器（实测 1525 次/小时，每 ~3.5s 一发）：
#   ① 失败不缓存 → 代理忙（大请求占满 --max-num-seqs 1 的唯一 slot）时探测失败/超时，
#      下一次调用立即重发 POST——洪泛与被测对象（rep1 实验）互相踩踏，甚至挤死并行任务；
#   ② 进程内缓存对多进程无效 → web 派发/批跑每个任务一个新进程，各自冷启动探测。
# 修复：双层 TTL——内存 dict（进程内快路径）+ 文件（跨进程共享 ~/.agent_go/probe_cache.json）。
# 成功长 TTL（代理 SIGHUP 热切换后最多 TTL 窗口自愈），失败短 TTL（退避，消灭重发洪泛）。
_PROBE_TTL_OK_SEC = 300.0
_PROBE_TTL_FAIL_SEC = 60.0
_PROBE_CACHE_PATH = Path.home() / ".agent_go" / "probe_cache.json"
_probe_cache_lock = threading.Lock()


def _probe_cache_file_get(kind: str, key: str) -> Optional[tuple]:
    """文件层读取。命中返回 (value, ok, ts)；无/过期/损坏返回 None（fail-open）。

    值的形态随 kind：model 是 str（模型名），其余是 tuple（落盘为 list）。
    2026-12-13 之前 str 被拆成单字符 list 落盘，别的进程读回的是垃圾；那种 model 条目按未命中处理。
    """
    try:
        raw = json.loads(_PROBE_CACHE_PATH.read_text())
        entry = (raw.get("entries") or {}).get(f"{kind}|{key}")
        if not isinstance(entry, dict):
            return None
        v = entry.get("v")
        value: Union[tuple, str]
        if isinstance(v, str) and kind == "model":
            value = v
        elif isinstance(v, list) and kind != "model":
            value = tuple(v)
        else:
            return None
        ttl = _PROBE_TTL_OK_SEC if entry.get("ok") else _PROBE_TTL_FAIL_SEC
        if time.time() - float(entry.get("ts") or 0) >= ttl:
            return None
        return (value, bool(entry.get("ok")), float(entry.get("ts") or 0))
    except Exception:
        return None


def _probe_cache_file_put(kind: str, key: str, value: Union[tuple, str], ok: bool) -> None:
    """文件层写入（per-pid 临时文件 + 原子替换；跨进程并发 last-writer-wins 可接受）。"""
    try:
        with _probe_cache_lock:
            path = _PROBE_CACHE_PATH
            try:
                raw = json.loads(path.read_text()) if path.exists() else {}
            except Exception:
                raw = {}
            entries: dict = {}
            if isinstance(raw, dict) and isinstance(raw.get("entries"), dict):
                entries = raw["entries"]
            entries[f"{kind}|{key}"] = {"v": value if isinstance(value, str) else list(value),
                                      "ok": bool(ok), "ts": time.time()}
            if len(entries) > 512:  # 体积护栏：探测键空间小，正常到不了；超限丢最旧一半
                entries = dict(sorted(
                    entries.items(),
                    key=lambda kv: float((kv[1] or {}).get("ts") or 0) if isinstance(kv[1], dict) else 0.0,
                )[-256:])
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"schema": 1, "entries": entries}))
            os.replace(tmp, path)
    except Exception:
        pass  # 缓存写失败不影响探测主路径


def _probe_lookup(cache: dict, kind: str, key: str) -> Optional[Any]:
    """双层缓存读取：内存 → 文件（命中回填内存）。未命中/过期返回 None。

    返回写入时的值本身：route/verify 是 tuple，model 是 str（模型名）。

    内存条目两种形态：(value, ok, ts)（_probe_store 写入）或裸 value tuple
    （测试播种/旧形态）——裸形态视为有效命中（不判 TTL），播种语义不变。
    """
    entry = cache.get(key)
    if entry is not None:
        if (isinstance(entry, tuple) and len(entry) == 3
                and isinstance(entry[1], bool) and isinstance(entry[2], (int, float))):
            _val, ok, ts = entry
            if time.time() - ts < (_PROBE_TTL_OK_SEC if ok else _PROBE_TTL_FAIL_SEC):
                return entry[0]
            cache.pop(key, None)  # 过期淘汰，走文件层/重探
        else:
            return entry
    fentry = _probe_cache_file_get(kind, key)
    if fentry is not None:
        cache[key] = fentry
        return fentry[0]
    return None


def _probe_store(cache: dict, kind: str, key: str, value: Union[tuple, str], ok: bool) -> None:
    """双层写入：内存 + 文件。失败结果也写（短 TTL 退避）——这是洪泛修复的核心。"""
    entry = (value, ok, time.time())
    cache[key] = entry
    _probe_cache_file_put(kind, key, value, ok)


def _start_diag_watchdog(config, env, task_id, sub_id, logger):
    """C4 轮级看门狗（v1：检测+上报，不杀进程）。

    子任务执行期间轮询代理 session ledger（R14），发现重复轮（dup_queries 中
    count≥阈值且 last_turn 贴近当前轮数）时记 diag_loop_detected 日志事件 +
    worker_diag metering（loop_detected=true）。干预走既有 verify/retry 通道，
    不由看门狗杀进程（kill_on_loop 为 v2 预留位，当前未实现）。
    fail-open：无会话 key / 代理不可达 / 端点缺失 → 不启动或静默跳过。

    返回 (stop_fn, state)；state["loop_detected"] 供 subtask result advisory。
    """
    state: dict = {"loop_detected": False}
    sess_key = env.get("AGENT_GO_SESSION_KEY", "")
    proxy_url = (env.get("ANTHROPIC_BASE_URL", "") or "").rstrip("/")
    if not sess_key or not proxy_url or not diag.LOCAL_URL_RE.search(proxy_url):
        return (lambda: None), state
    wd_cfg = (_effective_config(config) or {}).get("diag_watchdog", {}) or {}
    interval = max(5, int(wd_cfg.get("poll_interval_sec", 30) or 30))
    dup_threshold = max(2, int(wd_cfg.get("dup_threshold", 3) or 3))
    metering_path = env.get("AGENT_GO_METERING_PATH", "")
    key8 = diag.session_key8(sess_key)
    stop_event = threading.Event()
    max_polls = max(1, 7200 // interval)  # 自限：最多轮询 2h，防异常路径泄漏空转

    def _loop():
        for _ in range(max_polls):
            if stop_event.wait(interval):
                return
            try:
                ledger = diag.get_session_ledger(proxy_url, key8)
                if not ledger:
                    continue  # 会话未建立/代理过旧/404 → fail-open
                turns_seen = int(ledger.get("turns_seen") or 0)
                for q in ledger.get("dup_queries") or []:
                    try:
                        cnt = int(q.get("count") or 0)
                        last_turn = int(q.get("last_turn") or 0)
                    except (TypeError, ValueError):
                        continue
                    if cnt >= dup_threshold and turns_seen - last_turn <= 2:
                        state["loop_detected"] = True
                        detail = {"task_id": task_id, "subtask_id": sub_id,
                                  "session_key": sess_key,
                                  "dup_target": str(q.get("target", ""))[:120],
                                  "dup_count": cnt, "last_dup_turn": last_turn,
                                  "turns_seen": turns_seen}
                        log_event(logger, "diag_loop_detected", detail)
                        if metering_path:
                            meter_event(metering_path, {"role": "worker_diag",
                                                        "loop_detected": True, **detail})
                        return  # 报一次即可
            except Exception:
                continue  # 看门狗自身绝不抛出

    t = threading.Thread(target=_loop, daemon=True, name=f"diag-watchdog-{sub_id}")
    t.start()

    def _stop():
        stop_event.set()
        t.join(timeout=2)

    return _stop, state


def _probe_route_attribution(base_url: str, routed_model: str = "",
                             timeout: float = 8.0) -> tuple[str, str, str]:
    """R8 路由归因探测（llama.cpp R8）：POST /v1/messages 读 X-Proxy-Route-* 响应头。

    按 URL（localhost）判 is_local 会在 force_fallback 时误判（opus-4-7 云端失败回退
    本地，或 URL 本地但路由到云端）。R8 响应头直接给出代理的真实路由决策
    （route_target=cloud/local + route_actual_model=真实后端模型），是 is_local 判定的
    最准数据源。比 claude 探测（subprocess，慢且拿不到响应头）更快更准。

    返回 (route_target, route_actual_model, reason)；无 R8（旧代理/失败）→ ("", "", "")。
    """
    if not base_url:
        return ("", "", "")
    key = base_url.rstrip("/") + "|" + (routed_model or "")
    _hit = _probe_lookup(_route_attr_cache, "route", key)
    if _hit is not None:
        return _hit
    target = actual = reason = ""
    try:
        import urllib.request as _urlreq
        url = base_url.rstrip("/") + "/v1/messages"
        body = json.dumps({
            "model": routed_model or "claude-sonnet-4-6",
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode("utf-8")
        req = _urlreq.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "User-Agent": "agent_go-route-probe/1.0",
            # C1 会话头（R14 key 契约）：探测流量也显式归会话，避免落 fallback 按天合并
            diag.SESSION_HEADER: diag.session_key(os.environ.get("AGENT_GO_TASK_ID", "") or "probe", "probe"),
        })
        with _urlreq.urlopen(req, timeout=timeout) as resp:
            target = resp.headers.get("X-Proxy-Route-Target", "") or ""
            actual = resp.headers.get("X-Proxy-Route-Actual-Model", "") or ""
            reason = resp.headers.get("X-Proxy-Route-Reason", "") or ""
            # 读取少量 body 避免连接占用（响应头已够，body 可弃）
            resp.read(256)
    except Exception:
        pass
    # 失败/无 R8 头也按短 TTL 缓存（退避）：代理忙时不再每调用一发 POST（洪泛修复核心）。
    # 旧代理无 R8 → 60s 后重试而非每次调用重试，兼容路径仍可恢复。
    _probe_store(_route_attr_cache, "route", key, (target, actual, reason), bool(target))
    return (target, actual, reason)


def _verify_local_backend(base_url: str, timeout: float = 15.0,
                          routed_model: str = "") -> tuple[bool, str]:
    """验证"指向本机的后端"是否真的返回本地模型。

    背景：本地代理（4000 端口）可能实际转发到云（如 glm-4.7），此时若按
    URL 判定本地并清零成本，$/pass 会严重失真。

    判定策略（2026-08-12 重设计）：
      1. 首选：/status 声明本地模型 + local_models 静态配置命中 → 直接判本地。
         不依赖 claude 探测调用（本地推理慢，探测可能 15-60s 超时，且
         route:auto 可能把 claude 模型名路由到云）。
      2. 深度校验（可选）：claude 探测成功且响应 model == /status 声明 →
         确认本地。探测失败/超时 → 退回策略 1 的判定（不清零的保守逻辑仅
         在 /status 也失败时触发）。

    Returns:
        (is_really_local, actual_model)：actual_model 为真实模型名；
        判定失败时 (False, "")。
    """
    if not base_url:
        return (False, "")
    key = base_url.rstrip("/")
    _hit = _probe_lookup(_local_verify_cache, "verify", key)
    if _hit is not None:
        return _hit

    # R8 路由归因优先（llama.cpp R8）：force_fallback 模型（opus-4-7 等）按 URL/status
    # 会误判 local（/status 声明本地模型但实际走云端）。route_target 是代理真实路由
    # 决策，最准——有 R8 直接用它判定，无 R8（旧代理）再走 /status + claude 探测。
    _rt, _ra, _rr = _probe_route_attribution(base_url, routed_model)
    if _rt:
        _is_local_r8 = (_rt == "local")
        _result_r8 = (_is_local_r8, _ra or _probe_local_model(base_url, timeout=3.0))
        # R8 应答 = 确定性归因（含判云结果）→ 长 TTL；与 route 层缓存口径一致
        _probe_store(_local_verify_cache, "verify", key, _result_r8, True)
        return _result_r8

    # 1. /status 声明（可靠，HTTP 快速）
    _local_declared = _probe_local_model(base_url, timeout=3.0)
    _actual = _local_declared
    _is_local = False

    # 静态配置命中 → 直接判本地（local_models 由用户在 config 显式声明）
    if _local_declared:
        _is_local = True

    # 2. 深度校验：claude 探测（缩短超时，仅作确认；失败不清零仅当 /status 也失败）
    if _local_declared:
        try:
            import subprocess as _sp
            _cmd = ["claude", "-p", "hi",
                    "--permission-mode", "bypassPermissions",
                    "--no-session-persistence",
                    "--output-format", "stream-json",
                    "--verbose",
                    "--include-partial-messages"]
            if routed_model:
                _cmd += ["--model", routed_model]
            _env = dict(os.environ)
            _env["ANTHROPIC_BASE_URL"] = key
            _env.pop("ANTHROPIC_AUTH_TOKEN", None)
            _probe_timeout = min(timeout, 10.0)
            _cp = _sp.run(_cmd, capture_output=True, text=True, timeout=_probe_timeout,
                          env=_env, cwd=str(Path(__file__).resolve().parent.parent))
            for _line in (_cp.stdout or "").splitlines():
                try:
                    _ev = json.loads(_line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(_ev, dict):
                    _msg_model = _ev.get("message", {}).get("model", "")
                    if not _msg_model:
                        _inner = _ev.get("event", {}) if _ev.get("type") == "stream_event" else {}
                        _msg_model = _inner.get("message", {}).get("model", "")
                    if _msg_model:
                        _actual = str(_msg_model).strip()
                        # 探测确认：响应与 /status 声明一致 → 强本地；不一致（如转发云）→ 判云
                        _is_local = (_actual == _local_declared)
                        break
        except Exception:
            pass  # 探测失败 → 维持 /status 判定

    _result = (_is_local, _actual)
    # 拿到真实模型名（无论判本地还是判云）= 成功判定 → 长 TTL；
    # (False, "") 判定失败 → 短 TTL 退避，防失败重发洪泛
    _probe_store(_local_verify_cache, "verify", key, _result, bool(_actual))
    return _result


def worker_routes_local(subtask: dict, config: Optional[dict]) -> bool:
    """判定子任务 worker 是否路由到「已验证的本地后端」（T09 pipeline 本地限流的判定口径）。

    口径与 run_subtask 的 worker 路由块（AGENT_GO_IS_LOCAL 注入判定链）保持一致：
      1. routed_model 解析：cognitive（worker_models_by_cognitive）> task_type
         （worker_models_by_type）> degrade（config["_degraded"] 降档）> difficulty→worker_models；
      2. 后端 URL 解析：worker_backends[routed_model]（deprecated 兼容）→ plan_api.worker_base_url；
      3. URL 指向本机（127.0.0.1/localhost/0.0.0.0/[::1]）；
      4. _verify_local_backend 深度验证为真本地（R8 路由归因 → /status 声明 → claude 探测；
         结果按 base_url 缓存——pipeline 调度前预判定后，run_subtask 内部命中同一缓存，
         不会重复探测）。
    任一步不成立 → False（按云端调度）。本函数无副作用（不写 env、不记日志），
    供 pipeline 在提交 worker 前做串行化预分类。
    注意：与 run_subtask 不同，本函数对空 config 不回退 load_config() 读磁盘——
    调度侧预判定必须是纯函数（空 config = 无本地 URL = 云端），避免测试/边缘调用
    触发真实磁盘读取与 localhost 探测；生产路径 cli 传入的合并 config 恒为真值，
    两种口径在真实输入下完全一致。
    ⚠️ 若修改 run_subtask 的路由/本地判定块，必须同步本函数（反之亦然）。
    """
    cfg: dict = config if isinstance(config, dict) and config else {}
    difficulty = subtask.get("difficulty", "medium")
    if difficulty not in ("easy", "medium", "hard"):
        difficulty = "medium"
    worker_models = cfg.get("worker_models", {})
    routed_model = worker_models.get(difficulty, "")

    # 认知模式路由（优先级最高，与 run_subtask 同序）
    _cog_models = cfg.get("worker_models_by_cognitive", {}) or {}
    _cog_model = _cog_models.get(_infer_cognitive_mode(subtask), "") if isinstance(_cog_models, dict) else ""
    if _cog_model:
        routed_model = _cog_model
    # task_type 路由（优先于 difficulty）
    _task_type = subtask.get("task_type")
    if _task_type:
        _by_type = cfg.get("worker_models_by_type", {}) or {}
        _type_model = _by_type.get(_task_type, "") if isinstance(_by_type, dict) else ""
        if _type_model:
            routed_model = _type_model
    # degrade 降档（budget_mode=degrade 生效中）
    if config and config.get("_degraded"):
        _degrades_cfg = cfg.get("worker_models_degrades", {}) or {}
        if _degrades_cfg and isinstance(_degrades_cfg, dict):
            _deg_target = _degrades_cfg.get(difficulty, "")
        else:
            _downgrade_chain = ["hard", "medium", "easy", ""]
            try:
                _di = _downgrade_chain.index(difficulty)
            except ValueError:
                _di = 1
            _deg_target = _downgrade_chain[_di + 1] if _di < len(_downgrade_chain) - 1 else ""
        _deg_model = worker_models.get(_deg_target, "") if _deg_target else ""
        if _deg_model:
            routed_model = _deg_model

    # 后端 URL：worker_backends（deprecated 兼容）优先，否则 worker_base_url
    _worker_backends = cfg.get("worker_backends", {}) or {}
    _backend_url = ""
    if routed_model and routed_model in _worker_backends:
        _backend_url = _resolve_env_value(_worker_backends[routed_model])
    _worker_url_src = _backend_url or _resolve_env_value((cfg.get("plan_api", {}) or {}).get("worker_base_url", ""))
    if not _worker_url_src or not re.search(r"(127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])", _worker_url_src):
        return False
    _really_local, _ = _verify_local_backend(_worker_url_src, routed_model=routed_model)
    return bool(_really_local)


# 模块级常量：路径替换时的边界字符集（在 _build_task_md 和 run_subtask 中共享）
_BOUNDARY_CHARS = r'\s"\'\(\):/：，。、'
_BOUNDARY_BEFORE = rf'(?<![^{_BOUNDARY_CHARS}])'
_BOUNDARY_AFTER = rf'(?![^{_BOUNDARY_CHARS}])'

_mod_logger = logging.getLogger(__name__)

# P2：worker_backends 废弃提示一次性 flag（模块级，避免每子任务重复 warning）
_WORKER_BACKENDS_DEPRECATED_WARNED = False


def _effective_config(config: Optional[dict]) -> dict:
    """优先使用调用方传入的运行时 config（含 CLI 覆盖，如 --max-retries/--no-goal），
    否则回退磁盘配置。此前各函数一律 load_config() 读磁盘，导致 CLI 覆盖不生效。"""
    if config:
        return config
    try:
        from .config import load_config
        return load_config()
    except Exception:
        return {}


def _apply_orca_route_header(env: Optional[dict], task_dir, backend_name: str) -> bool:
    """FR-A21 限定版（ADR-027 D6）：来源为 Orca 的运行，claude CLI 的 worker 追加一行强制本地路由头。

    只对 claude CLI 生效——其余 backend 不经这个头。代价是超过阈值的请求得到 413/503 而不是
    送云：任务失败，数据不出站。对所有本地路由任务生效的全量版仍待裁决。
    就地改 ``env``，返回是否追加了。
    """
    from . import orca_bridge
    if backend_name != "claude" or env is None or not orca_bridge.task_origin(task_dir):
        return False
    existing = str(env.get("ANTHROPIC_CUSTOM_HEADERS") or "").rstrip("\n")
    env["ANTHROPIC_CUSTOM_HEADERS"] = (f"{existing}\n{orca_bridge.ROUTE_HEADER}" if existing
                                       else orca_bridge.ROUTE_HEADER)
    return True


def _backend_env(env: Optional[dict], worktree) -> dict:
    """构造 worker backend 子进程环境（ISSUE-58）。

    父进程（bench/CLI）的 cwd 通常是被测主仓库，``PWD`` 环境变量会原样泄漏进
    backend 子进程——opencode 等 CLI 会把 ``PWD`` 当作项目根上下文暴露给模型，
    弱模型实测据此用绝对路径把文件写进主仓库，绕过 worktree 隔离（2026-09-06
    opencode/Zen 臂批量污染 fixture 与主仓库根 src/，轨迹 tool/call 事件可复现）。
    统一将 ``PWD`` 改写为 worktree 路径；不改动调用方的 env 字典（副本返回）。
    """
    be = dict(env) if env else dict(os.environ)
    be["PWD"] = str(worktree)
    return be


def _harvest_and_store(task_dir, sub_id: str, backend_ctx, result, sandbox_type: str,
                       logger, attempt: int) -> None:
    """ADR-010：采集本次 attempt 的轨迹并落盘 trajectory/<sub_id>.attempt-N.jsonl。

    兼容：attempt=1 时同时写一份 <sub_id>.jsonl（旧消费端——排障页 api_trajectory、
    既有任务目录——读无后缀文件）；fail-open，任何失败仅 warning。
    """
    try:
        trajectory = BackendRegistry.get(sandbox_type)().harvest_trajectory(backend_ctx, result)
        if not trajectory:
            return
        traj_dir = Path(task_dir) / "trajectory"
        traj_dir.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in trajectory)
        target = traj_dir / f"{sub_id}.attempt-{attempt}.jsonl"
        while target.exists():  # 同一轮多个修复动作（reload/replan/fix）不互相覆盖
            attempt += 1
            target = traj_dir / f"{sub_id}.attempt-{attempt}.jsonl"
        target.write_text(text, encoding="utf-8")
        if attempt == 1:
            (traj_dir / f"{sub_id}.jsonl").write_text(text, encoding="utf-8")
        logger.info(f"[trajectory] {sub_id} attempt-{attempt} 已落盘 {len(trajectory)} 条轨迹事件 → {target}")
    except Exception as exc:
        logger.warning(f"[trajectory] {sub_id} attempt-{attempt} 轨迹采集/落盘失败（忽略，不影响任务）: {exc}")


def _git_head_sha(worktree: Path) -> Optional[str]:
    """读取执行当时的 HEAD（ADR-025 §2.5：不得事后从交付集合挑 commit）。"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(worktree),
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            return sha or None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return None


def _run_verification_cmd(vcmd: str, worktree: Path, attempt: int, env: dict, logger: logging.Logger,
                          task_id: str = "", sub_id: str = "") -> dict:
    """执行单条验证命令，返回结果 dict。避免 shlex.split 和安全门禁逻辑重复。"""
    # 剥离冗余的 cd <dir> && / cd <dir>; 前缀（agent_go 已用 cwd=worktree 执行）
    import re as _re
    vcmd = _re.sub(r'^cd\s+\S+\s*(&&|;|&)\s*', '', vcmd.strip()).strip()

    result_entry = {
        "command": vcmd[:200],
        "exit_code": -1,
        "duration_ms": 0,
        "attempt": attempt,
        # ADR-025 §2.5：每条验证结果都有稳定 ID，供 AC 证据引用
        "verification_result_id": "vr-" + os.urandom(8).hex(),
    }

    # ── 安全门禁 ──
    safe, reason = _is_safe_verification_command(vcmd)
    if not safe:
        _log_rejected_command(vcmd, reason, logger, task_id, sub_id)
        result_entry["rejected"] = True
        result_entry["reject_reason"] = reason
        return result_entry

    # ── pytest -k nodeid 诊断（M3 发现：planner 可能生成 -k "Class::method"，
    # pytest -k 不认 nodeid 语法会导致排除静默失效，引发假失败重试）──
    if " -k " in vcmd and "::" in vcmd:
        logger.warning(
            f"[verify] {sub_id} 验证命令 -k 参数含 '::' nodeid 语法（pytest -k 不支持，"
            f"排除将静默失效）: {vcmd[:120]}。建议改用测试函数名关键字。")
        try:
            from .config import log_event
            log_event(logger, "verify_k_nodeid_warning", {
                "sub_id": sub_id, "command": vcmd[:200], "task_id": task_id,
            })
        except Exception:
            pass

    # ── 执行命令 ──
    # ADR-025 §2.5：记录执行当时的 HEAD（不是事后从交付集合挑一个 commit）。
    result_entry["commit_hash"] = _git_head_sha(worktree)
    try:
        v_start = time.time()
        # 支持 && 链：拆分为多个子命令逐个执行（与 _is_safe_verification_command 的
        # && 拆分校验一致）。LLM 常生成 "cmd1 && cmd2" 格式验证命令；若整条 shlex.split
        # 后直接执行，&& 会变成前一个命令的普通参数（如 ruff 报 unexpected argument），
        # 导致合法命令误判失败。短路语义：任一子命令非 0 则整体失败。
        _parts = [p.strip() for p in vcmd.split("&&")]
        _exit_code = 0
        _out = ""
        _err = ""
        for _part in _parts:
            if not _part:
                continue
            vr = subprocess.run(shlex.split(_part), cwd=str(worktree),
                                capture_output=True, text=True, timeout=120,
                                preexec_fn=_apply_resource_limits,
                                env=_build_sandbox_env())
            _exit_code = vr.returncode
            _out += vr.stdout or ""
            _err += vr.stderr or ""
            if _exit_code != 0:
                break  # && 短路：前一个失败则整体失败
        result_entry["exit_code"] = _exit_code
        result_entry["duration_ms"] = round((time.time() - v_start) * 1000)
        # S2 全量失败反馈：保留输出尾部供修复 prompt 注入
        result_entry["stdout_tail"] = _out[-3000:]
        result_entry["stderr_tail"] = _err[-3000:]
    except (FileNotFoundError, OSError, ValueError):
        logger.warning(f"验证命令无法解析为 argv (跳过): {vcmd[:100]}")
        # 不降级到 shell=True（安全策略）
    except subprocess.TimeoutExpired:
        logger.warning(f"验证命令超时 (120s): {vcmd[:100]}")
        result_entry["exit_code"] = -1

    return result_entry


# ── Spec-Anchored 命令类证据（ADR-025 §2.5 / §2.9） ──────────────────

def _load_anchor_bindings(task_dir) -> Optional[dict]:
    """读取锚定任务的 AC 命令绑定；非锚定或不可用时返回 None（不阻断执行）。"""
    if not task_dir:
        return None
    try:
        from .spec import load_spec_snapshot, parse_ac_declarations
        task_root = Path(task_dir)
        meta = json.loads((task_root / "meta.json").read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or str(meta.get("spec_mode") or "off") != "anchored":
            return None
        snapshot = load_spec_snapshot(task_root, meta)
        if not snapshot.get("ok") or snapshot.get("data") is None:
            return None
        declarations, _ = parse_ac_declarations(
            snapshot["data"].decode("utf-8", errors="replace"))
        by_command: dict[str, list[str]] = {}
        for declaration in declarations:
            if declaration.get("method") != "command":
                continue
            command = str(declaration.get("command") or "")
            if command:
                by_command.setdefault(command, []).append(str(declaration.get("ac_id")))
        return {"spec_hash": str(meta.get("spec_hash") or ""), "by_command": by_command}
    except Exception:  # noqa: BLE001 - 证据写入失败不得阻断执行
        return None


def _append_ac_evidence(task_dir, sub_id: str, records: list, logger: logging.Logger) -> None:
    """追加命令类证据到 ac_evidence/<sub-id>.jsonl（单行写 + fsync）。"""
    if not records:
        return
    safe_sub = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(sub_id or "unknown"))
    directory = Path(task_dir) / "ac_evidence"
    target = directory / f"sub-{safe_sub}.jsonl"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            for record in records:
                payload = json.dumps(record, ensure_ascii=False)
                if len(payload.encode("utf-8")) > 64 * 1024:
                    logger.warning(f"[spec_anchor] 证据过大跳过（>64KiB）: {record.get('ac_id')}")
                    continue
                fh.write(payload + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        logger.warning(f"[spec_anchor] 证据追加失败（忽略，不影响验证）: {exc}")


def _write_ac_evidence_for_command(task_dir, sub_id: str, bindings: Optional[dict],
                                   command: str, vr_entry: dict,
                                   logger: logging.Logger) -> list:
    """命令命中 AC 绑定时追加证据；返回写入的记录（供测试断言）。"""
    if not bindings or vr_entry.get("rejected"):
        return []
    ac_ids = (bindings.get("by_command") or {}).get(command) or []
    if not ac_ids:
        return []
    result = "passed" if vr_entry.get("exit_code") == 0 else "failed"
    records = [{
        "evidence_id": "ev-" + os.urandom(8).hex(),
        "ac_id": ac_id,
        "spec_hash": bindings.get("spec_hash") or "",
        "method": "command",
        "command": command,
        "result": result,
        "attempt": vr_entry.get("attempt"),
        "verification_result_id": vr_entry.get("verification_result_id"),
        "commit_hash": vr_entry.get("commit_hash"),
        "actor": None,
        "at": None,
        "note": None,
    } for ac_id in ac_ids]
    _append_ac_evidence(task_dir, sub_id, records, logger)
    return records


def _apply_resource_limits():
    """子进程 preexec_fn: 设置 ulimit 资源限制，防止验证命令滥用系统资源。

    RLIMIT_NPROC 不设置（ISSUE-31）：macOS 上 RLIMIT_NPROC 是 per-user 语义，
    限制的是"该用户所有进程总数"，而非验证命令的子进程树。当前用户已有大量
    进程（agent_go 多任务 + 后台进程累积，实测 455+）时，任何 fork 都会触发
    BlockingIOError[Errno 35]，使正确代码被误判失败。fork 炸弹防护交给
    RLIMIT_CPU（CPU 时间耗尽即杀），而非不精确的 NPROC。
    """
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (60, 60))                      # CPU 60s
        resource.setrlimit(resource.RLIMIT_FSIZE, (50 * 1024 * 1024,) * 2)     # 文件 50MB
        resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))                  # fd 256
    except (ValueError, OSError, ImportError):
        pass  # 限制设置失败（或不支持 resource 模块）不阻塞执行


def _build_sandbox_env():
    """构建验证命令的沙箱环境，移除敏感环境变量（保留 AGENT_GO_ 前缀变量）。"""
    env = os.environ.copy()
    _sensitive_keywords = ["API_KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "PRIVATE_KEY"]
    sensitive_keys = [k for k in env if any(s in k.upper() for s in _sensitive_keywords)
                      and not k.upper().startswith("AGENT_GO_")]
    for k in sensitive_keys:
        env.pop(k, None)
    # AGENT_GO_API_KEY 例外剔除：验证命令会执行 worktree 中 LLM 生成的代码，不得接触密钥
    env.pop("AGENT_GO_API_KEY", None)
    return env


def _copy_tree_skip_special(src: Path, dst: Path) -> None:
    """复制目录树，跳过 socket/FIFO/设备及不可读条目（防崩溃）。

    背景：repo 若为系统临时目录（如 /private/tmp）含 UNIX socket、tmux
    等其他进程的 socket 文件，shutil.copytree 默认会尝试复制并抛出
    `[Errno 102] Operation not supported on socket`，任务 0 秒失败。
    还有跨用户目录场景：他人拥有的只读文件/目录（如并发 eval 在 /private/tmp
    下的 goal_e2e_repo）stat() 成功但 open 时 `[Errno 13] Permission denied`。
    这类无法复制的内容进不了 worktree 也无意义，跳过即可。
    """
    import stat as _stat

    def _filter(src_dir: str, names: list[str]) -> list[str]:
        skip = []
        for n in names:
            p = Path(src_dir) / n
            try:
                st = p.stat()
            except OSError:
                skip.append(n)
                continue
            if not (_stat.S_ISREG(st.st_mode) or _stat.S_ISDIR(st.st_mode)):
                skip.append(n)
                continue
            # 不可读条目（他人只读文件 / 只读目录）跳过，copytree 会 Errno 13
            if not os.access(p, os.R_OK):
                skip.append(n)
                continue
            if _stat.S_ISDIR(st.st_mode) and not os.access(p, os.X_OK):
                skip.append(n)
        return skip

    shutil.copytree(str(src), str(dst), dirs_exist_ok=True,
                    ignore=_filter, ignore_dangling_symlinks=True)


def _create_worktree(task_id, sub_id, repo, task_dir, logger):
    """Create worktree for a subtask. Returns (worktree_path, create_time_ms)."""
    sub_dir = task_dir / sub_id
    sub_dir.mkdir(parents=True, exist_ok=True)
    worktree = sub_dir / "work"

    worktree_create_ms = 0
    if (worktree / ".git").exists():
        logger.info("worktree 已存在，跳过创建")
    elif (repo / ".git").exists():
        branch = f"agent_go/{task_id}/{sub_id}"
        wt_start = time.time()
        ok, err_msg = _worktree_create(repo, branch, worktree)
        worktree_create_ms = (time.time() - wt_start) * 1000
        if ok:
            logger.info(f"worktree 创建: 分支={branch}")
        else:
            logger.warning(f"worktree add 失败 ({err_msg})，回退到 git clone")
            worktree.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", str(repo), str(worktree)], capture_output=True, check=True)
            checkout_result = subprocess.run(["git", "checkout", "-b", branch], cwd=str(worktree), capture_output=True)
            if checkout_result.returncode != 0:
                logger.warning(f"分支创建失败: {checkout_result.stderr.strip()}")
    else:
        worktree.mkdir(parents=True, exist_ok=True)
        # 非 git 目标：若 worktree 已存在但非 git worktree（前次失败留下的
        # 部分拷贝），cherry 合并会尝试覆盖只读目标文件 → Errno 13。
        # 直接清空重建，避免把上次失败的残留拷贝进本次工作区。
        if any(worktree.iterdir()):
            logger.info("worktree 存在但非 git worktree（上次失败残留），清空重建")
            for _p in list(worktree.iterdir()):
                if _p.name == ".git":
                    continue
                if _p.is_dir() and not _p.is_symlink():
                    shutil.rmtree(_p, ignore_errors=True)
                else:
                    try:
                        _p.unlink()
                    except OSError:
                        pass
        _copy_tree_skip_special(repo, worktree)
        # 非 git 目标 → worktree 副本本地 git init + 首次 commit，
        # 保证完成边界（commit+tag）与下游 merge 可用（等价于源侧 --auto-init）。
        if not (worktree / ".git").exists():
            ok_init, init_msg = init_git_repo(worktree)
            if not ok_init:
                logger.warning(f"worktree git init 失败（完成边界不可用）: {init_msg}")

    return worktree, worktree_create_ms


def _infer_cognitive_mode(subtask: dict) -> str:
    """推断子任务的认知模式（异构模型路由维度）。

    优先级：subtask.cognitive_mode（planner 可标注）> 按 agent_type 推断。
    agent_type → 模式：architect→explore, reviewer→review, 其余→implement。
    """
    explicit = subtask.get("cognitive_mode", "")
    if explicit in ("explore", "implement", "review"):
        return explicit
    agent_type = subtask.get("agent_type", "developer")
    return {
        "architect": "explore",
        "reviewer": "review",
    }.get(agent_type, "implement")


def _build_architecture_context(subtask, task_dir):
    """构建架构上下文段落（SDD 设计意图传递）。

    从 subtask 元数据生成以下信息：
    - 子任务 ID
    - 上游依赖（含 context.md 摘要）
    - 文件修改范围约束（基于 files_hint）

    返回 Markdown 字符串；无有效上下文时返回空字符串。
    """
    parts: list[str] = []

    # 子任务标识
    sub_id = subtask.get("id", "?")
    parts.append(f"- **子任务**: {sub_id}")

    # 上游依赖摘要
    upstream_ids = subtask.get("depends_on", [])
    if upstream_ids:
        upstream_summaries = []
        for up_id in upstream_ids:
            ctx_file = task_dir / up_id / "context.md"
            if ctx_file.exists():
                ctx = ctx_file.read_text(encoding="utf-8").strip()
                if ctx:
                    # 取 context.md 的第一行作为摘要（通常是标题）
                    first_line = ctx.split("\n")[0].lstrip("#").strip()
                    upstream_summaries.append(f"{up_id}（已完成 — {first_line}）")
                else:
                    upstream_summaries.append(f"{up_id}（已完成）")
            else:
                upstream_summaries.append(f"{up_id}")
        parts.append(f"- **依赖的上游**: {', '.join(upstream_summaries)}")

    # 文件范围约束
    files_hint = subtask.get("files_hint", "")
    if files_hint and files_hint.strip() != "*":
        scope_files = [f.strip() for f in files_hint.split(",") if f.strip()]
        if scope_files:
            parts.append("- **范围约束**: 你只能修改以下文件：")
            for sf in scope_files:
                parts.append(f"  - `{sf}`")

    # 禁止修改约束（SDD 边界传递，防止越界改动导致交叉污染）
    do_not_touch = subtask.get("do_not_touch", []) or []
    if do_not_touch:
        parts.append("- **禁止修改（do_not_touch）**: 以下文件/模块不属于本子任务，绝对不要改动：")
        for f in do_not_touch:
            parts.append(f"  - `{f}`")
        parts.append("  若你发现需要修改这些文件才能完成任务，请停止并说明原因（可能存在拆分或依赖设计问题）。")

    # scope_boundary 语义边界（Planner 标注的职责边界）
    scope_boundary = subtask.get("scope_boundary", "")
    if scope_boundary and scope_boundary.strip():
        parts.append(f"- **职责边界**: {scope_boundary.strip()}")

    if len(parts) <= 1:
        # 只有子任务 ID，没有有效上下文
        return ""

    return "## 架构上下文\n\n" + "\n".join(parts) + "\n"


def _build_task_md(subtask, repo, task_dir, worktree, logger, headless, merge_conflicts=None, config=None, skill_inject_mode="full"):
    """Build TASK.md content. Returns (task_md, verification, skill_names, unresolved_skills)."""
    task_md_parts = [f"# 子任务: {subtask['title']}", ""]

    # 注入 git merge 冲突信息（如有）
    if merge_conflicts:
        task_md_parts.extend([
            "## ⚠️ 上游合并冲突（需手动解决）",
            "以下文件在合并上游代码时产生了冲突，请先解决这些冲突再进行修改：",
        ])
        for up_id, info in merge_conflicts.items():
            task_md_parts.append(f"来源: {up_id}")
            task_md_parts.append(info)
        task_md_parts.extend([
            "",
            "解决冲突后请执行: `git add . && git commit -m 'resolve merge conflicts'`",
            "",
        ])

    # ── SDD 设计意图传递：架构上下文（子任务位置、上游、范围约束）──
    arch_ctx = _build_architecture_context(subtask, task_dir)
    if arch_ctx:
        task_md_parts.append(arch_ctx)

    # ── spec 闭环后段注入：Task Spec §3 范围 + §5 验收标准（观测提示，不阻断）──
    _spec_cfg = _effective_config(config)
    _spec_acceptance = (_spec_cfg.get("_spec_acceptance") or "").strip()
    _spec_scope = (_spec_cfg.get("_spec_scope") or "").strip()
    if _spec_acceptance or _spec_scope:
        task_md_parts.append("## Spec 约束（来自 Task Spec）")
        if _spec_scope:
            task_md_parts.append(f"### 范围\n{_spec_scope}")
        if _spec_acceptance:
            task_md_parts.append(f"### 验收标准（最终交付须全部满足）\n{_spec_acceptance}")
        task_md_parts.append("")

    # ── FR-A11（I-4 instance_event/v1）：同实例跨批评测档案 → 历史卡注入 ──
    # 绑定优先级：runtime `_instance_id` > task_dir/meta.json（resume 生效）；
    # fail-open：任何缺位/异常 → 无此段，绝不阻断任务。
    try:
        from . import instance_history as _instance_history
        _ih_card = _instance_history.build_history_card(
            _spec_cfg, logger=logger, task_dir=task_dir)
    except Exception as _ih_exc:  # noqa: BLE001 — 历史卡绝不阻断任务
        logger.debug(f"[instance_history] 历史卡构建失败（忽略）: {_ih_exc}")
        _ih_card = None
    if _ih_card:
        task_md_parts.append(_ih_card)

    # ── I-7（asset-supply/v1）：跨仓资产供给（分型/模式/知识卡）→ 供给参考注入 ──
    # 只读 swe-eval 投影件；三过滤在 supply_consumer 内；fail-open 同 I-4。
    try:
        from . import supply_consumer as _supply_consumer
        _supply_section = _supply_consumer.build_supply_section(
            _spec_cfg, logger=logger, task_dir=task_dir)
    except Exception as _sc_exc:  # noqa: BLE001 — 供给段绝不阻断任务
        logger.debug(f"[asset_supply] 供给段构建失败（忽略）: {_sc_exc}")
        _supply_section = None
    if _supply_section:
        task_md_parts.append(_supply_section)

    # ── B 段（arch_contract/v1）：架构契约只读约束 → worker 上下文 ──
    try:
        from . import architecture_contract as _arch_contract
        _arch_section = _arch_contract.build_context(
            _spec_cfg, task_dir=task_dir, section="plan",
            task_text="%s %s" % (subtask.get("title", ""), subtask.get("description", "")),
            subtasks=[subtask])
    except Exception as _ac_exc:  # noqa: BLE001 — 架构契约绝不阻断任务
        logger.debug(f"[architecture_contract] worker 架构约束构建失败（忽略）: {_ac_exc}")
        _arch_section = ""
    if _arch_section:
        task_md_parts.append(_arch_section)

    # 注入直接上游子任务的共享上下文（仅依赖图中的直接上游）
    upstream_ids = subtask.get("depends_on", [])
    if upstream_ids:
        ctx_parts = []
        for up_id in upstream_ids:
            ctx_file = task_dir / up_id / "context.md"
            if ctx_file.exists():
                ctx = ctx_file.read_text(encoding="utf-8")
                if ctx.strip():
                    ctx_parts.append(ctx)
        if ctx_parts:
            task_md_parts.extend([
                "## 上游子任务上下文（仅直接依赖）",
                "以下是直接上游子任务的关键信息：",
                "\n".join(ctx_parts),
                "",
            ])

    task_md_parts.append(f"## 描述\n{subtask['description']}")
    if subtask.get("agent_prompt"):
        task_md_parts.extend(["", "## 执行指令（Agent Prompt）", subtask["agent_prompt"]])

    # 验证要求
    verification = subtask.get("verification", "")
    # ── 改进 D：引用 TASK_BASE.md（共享基座），不重复注入通用执行要求 ──
    # 共享基座不复制进 worktree（避免进入子任务 git 变更范围污染 diff），
    # 而是用绝对路径引用 task_dir/TASK_BASE.md，claude 可跨目录读取。
    base_md_path = task_dir / "TASK_BASE.md"
    if base_md_path.exists():
        task_md_parts.extend([
            "",
            "## 执行要求",
            f"> 通用执行要求详见共享文件 `{base_md_path}`（所有子任务共用，位于 worktree 之外，"
            "不需要、也不应修改它）。",
            "",
        ])
    else:
        # 兜底：基座文件不存在时回退到内联（兼容旧任务 resume）
        task_md_parts.extend([
            "",
            "## 执行要求",
            "- 在此隔离 worktree 中完成修改",
            "- 变更保留在此目录",
            "- **你必须生成实际的代码变更。仅分析/阅读代码而不做修改将被视为任务失败。**",
            "- **不要仅输出想法或计划 — 直接修改代码文件。**",
            "- **不要自行 git commit** — 修改文件后保留为未提交状态，编排层会在验证通过后统一提交（commit 是完成边界）。你只需确保验证通过。",
        ])
    step_requirements = []
    if verification:
        step_requirements.append(f"- **必须执行验证**: `{verification}`，确保通过后再完成")
        step_requirements.append("- 如验证失败，请修复问题后重新验证，直到通过")
    if not headless:
        step_requirements.append("- 完成后退出 Claude Code（/exit 或 Ctrl+D）")
    if step_requirements:
        task_md_parts.extend(step_requirements)

    # spec-to-test（ADR-012）：冻结验收测试 = worker 只读契约
    # （先于 worker 启动已注入 worktree 并提交进 base；verify 前会剥除 worker 改动）
    if config is not None and task_dir is not None:
        try:
            from . import spec_test as _spec_test_mod
            _acc_manifest_md = _spec_test_mod.runtime_manifest(task_dir, config)
            if _acc_manifest_md:
                _acc_dir = str(_acc_manifest_md.get("frozen_dir") or "")
                _acc_cmds_md = "; ".join(f"`{c}`" for c in (_acc_manifest_md.get("commands") or []))
                task_md_parts.extend([
                    "",
                    "## 验收测试（冻结·只读契约）",
                    f"- 验收测试已冻结在 `{_acc_dir}/`（随 base 提交，属于本子任务的验收契约）。",
                    "- **只读**：不得修改/删除/重命名这些测试文件——改动会在验证前被自动恢复。",
                    f"- 验收命令（必须通过）: {_acc_cmds_md}",
                    "- 以测试为准完成实现；不得为了让测试通过而改动测试本身。",
                ])
        except Exception as _acc_md_err:
            logger.debug(f"[spec_test] TASK.md 注入跳过: {_acc_md_err}")

    # S9-B 产物导出约定：--artifact-dir 开启时注入 __artifacts__/ 目录约定
    # 声明制——只有写入 __artifacts__/ 的文件才视为交付物，随 worktree 清理不丢失
    if _effective_config(config).get("artifact_dir"):
        task_md_parts.extend([
            "",
            "## 产物输出",
            f"如需生成文档/表格/演示文稿等非代码交付物，写入 `{ARTIFACT_DIR_NAME}/` 目录。",
            "该目录下的文件将在任务完成后导出到指定位置（--artifact-dir），不会随 worktree 清理丢失。",
        ])

    # Phase 2: GoalInjector — 注入目标导向指令（默认关闭，--goal 开启）
    goal_enabled = _effective_config(config).get("goal", {}).get("enabled", False)
    if verification and goal_enabled:
        # 原生 /goal 指令：放在 task_md 开头，让 Claude CLI 识别为 slash command
        try:
            from .goal_injector import GoalInjector as _GI
            _vcmds = [verification] if isinstance(verification, str) else verification
            _condition = _GI.build_goal_condition(_vcmds)
            task_md_parts = [f'/goal "{_condition}"', ""] + task_md_parts
        except Exception as _goal_err:
            _mod_logger.warning(f"goal_injector 加载/调用失败，跳过 /goal 注入（不中断任务）: {_goal_err}")
        task_md_parts.extend([
            "",
            "## 目标执行指引（Goal Context）",
            "",
            "你必须在退出前确保以下验证命令全部通过。",
            "",
            "**验证命令:**",
            f"```bash\n{verification}\n```",
            "",
            "**执行规则:**",
            "1. 完成代码修改后，运行上述验证命令",
            "2. 如果验证失败，仔细阅读错误输出，分析根本原因",
            "3. 修复代码中的问题，再次运行验证",
            "4. 重复直到所有验证命令通过",
            "5. 全部通过后才能退出（/exit 或 Ctrl+D）",
            "",
            "**注意:**",
            "- 不要跳过验证直接退出",
            "- 每次修复后必须重新运行全部验证命令",
            "- 如果连续 3 次修复仍失败，请在输出中说明原因后退出",
        ])

    # ── Skill 知识注入 ──
    skill_names = subtask.get("skills", [])
    unresolved_skills = []
    if skill_names:
        # 解耦：动态 import + try/except——Skills 是可选增强，加载失败不中断。
        # 关键修复（ISSUE #6）：每个 skill 独立 try/except，单点失败不吞后续 skill。
        installed_names: list[str] = []
        try:
            from .skills import load_skill, render_skill_for_execution, list_skills as _list_skills
            installed_names = [s["name"] for s in _list_skills(repo)]
            task_md_parts.append("")
            for sn in skill_names:
                # 单 skill try/except：单点失败仅记警告 + 标 unresolved，不影响其他 skill
                try:
                    sk = load_skill(sn, repo)
                    if sk:
                        task_md_parts.append(render_skill_for_execution(sk, mode=skill_inject_mode))
                        task_md_parts.append("")
                        logger.info(f"Skill 注入: {sn} → TASK.md (mode={skill_inject_mode})")
                    else:
                        unresolved_skills.append(sn)
                except Exception as _one_skill_err:
                    logger.warning(f"Skill 加载失败（已跳过该 skill）: {sn} — {_one_skill_err}")
                    unresolved_skills.append(sn)
        except Exception as _skill_err:
            _mod_logger.warning(f"Skills 模块加载/调用失败，跳过知识注入（不中断任务）: {_skill_err}")
        # 未解析的 skill 警告（与 try/except 平级，不在 except 块内）
        for sn in unresolved_skills:
            logger.warning(f"Skill 未找到: \"{sn}\"，已跳过。已安装: {installed_names[:10]}")

    # 将 Agent Prompt 中的源项目路径替换为 worktree 路径，确保隔离
    # Goal 长度门禁：Claude CLI 会把 /goal 之后的整个 prompt 当作 goal condition
    # （上限 4000 字符，按字符数而非字节）。超长时 CLI 静默拒绝并以 exit 0 零产出
    # 退出（实测复现：json force 6553 字节 ≈4423 字符 → 无文件变更假失败）。
    # 超长时降级为纯文本 Goal Context（移除 /goal slash 前缀），保证任务指令完整传递。
    if task_md_parts and str(task_md_parts[0]).startswith('/goal "'):
        _goal_preview = "\n".join(task_md_parts)
        if len(_goal_preview) > 3800:
            task_md_parts = task_md_parts[2:]
            logger.warning(
                f"[goal] TASK.md {len(_goal_preview)} 字符超过 Claude /goal 4000 字符上限，"
                f"降级为纯文本 Goal Context（原生 slash command 未启用）")
    task_md_text = "\n".join(task_md_parts)
    task_md = re.sub(
        rf'{_BOUNDARY_BEFORE}{re.escape(str(repo))}{_BOUNDARY_AFTER}',
        str(worktree),
        task_md_text
    )

    return task_md, verification, skill_names, unresolved_skills


def _build_repair_prompt(
    task_md: str,
    failed_cmds: list[str],
    failed_outputs: list[str],
    git_diff: str,
    attempt: int,
    max_retries: int,
    history: list[dict],
    semantic_feedback: Optional[dict] = None,
    scope_violation: Optional[dict] = None,
    readonly_review: Optional[dict] = None,
    knowledge_context: Optional[dict] = None,
    no_progress_feedback: str = "",
) -> str:
    """构建增强的修复提示词，注入完整失败上下文（Phase 1 验证循环）。

    包含：
    - 历史经验（C4 KnowledgeStore：跨任务失败记忆，可开关，A/B 实验臂）——
      紧随 TASK.md，与快照冻结配合构成逐轮字节一致的稳定前缀（保 KV-cache）
    - 无进展警示（U3 watchdog v2：连续 N 轮无 diff 变化的合成负反馈，
      no_progress_confirmed 时由 watchdog_v2.build_no_progress_feedback 生成）
    - 范围偏差（L1 Scope Compliance）：越界改动 / 遗漏改动的文件级对比
    - 失败命令及其 stdout/stderr 输出
    - 当前 git diff（让 Claude 看到自己改了什么）
    - 历史修复尝试摘要（避免重复同样错误）
    - LLM 语义评估反馈（Phase 3）
    - 独立只读审查意见（两阶段审查：独立模型黑盒分析失败根因）
    - 剩余机会提示
    """
    parts = [task_md, "", "---", ""]

    # C4 KnowledgeStore 历史经验（可开关；A/B 实验臂，knowledge.enabled=true 时注入）。
    # 置于失败头之前：TASK.md + 知识块在 knowledge.snapshot 冻结下逐轮不变，
    # 本地模型前缀缓存得以复用；逐轮变化段全部排在其后。
    if knowledge_context and knowledge_context.get("text"):
        parts.append(knowledge_context["text"])
        parts.append("")

    # 失败标题
    if attempt >= max_retries:
        parts.append(f"## ⚠️ 验证失败 - 第 {attempt}/{max_retries} 次修复重试（最后一次）")
    else:
        parts.append(f"## ⚠️ 验证失败 - 第 {attempt}/{max_retries} 次修复重试")
    parts.append("")

    # U3 watchdog v2：无进展合成负反馈（连续 N 轮无 diff 变化时注入，
    # 置于失败头之后——策略级元指令，先于失败细节，保证显著性）
    if no_progress_feedback.strip():
        parts.append(no_progress_feedback.strip())
        parts.append("")

    # ── L1 范围合规：文件级偏差（SDD 设计意图验证）──
    if scope_violation and not scope_violation.get("compliant", True):
        parts.append("### ⚠️ 范围偏差")
        parts.append("")
        expected_files = scope_violation.get("expected", [])
        if expected_files:
            parts.append("你的任务范围只包含以下文件：")
            for ef in expected_files:
                parts.append(f"- `{ef}`")
            parts.append("")
        out_of_scope = scope_violation.get("out_of_scope", [])
        if out_of_scope:
            parts.append("**越界改动（请撤销这些文件的修改）：**")
            for oos in out_of_scope:
                parts.append(f"- `{oos}`")
            parts.append("")
        missing = scope_violation.get("missing", [])
        if missing:
            parts.append("**遗漏改动（这些文件在范围内但未被修改，请补上）：**")
            for ms in missing:
                parts.append(f"- `{ms}`")
            parts.append("")
        if out_of_scope or missing:
            parts.append("**先撤销越界改动，再补上遗漏改动，最后重新运行验证。**")
            parts.append("")

    # LLM 语义评估反馈（Phase 3）
    if semantic_feedback and not semantic_feedback.get("passed", True):
        parts.append("### LLM 语义评估反馈")
        parts.append("**评估结果:** 未通过")
        if semantic_feedback.get("reason"):
            parts.append(f"**原因:** {semantic_feedback['reason']}")
        if semantic_feedback.get("suggestions"):
            parts.append(f"**修复建议:** {semantic_feedback['suggestions']}")
        parts.append("")

    # 独立只读审查意见（两阶段审查：独立模型黑盒分析，消除实现者盲区）
    if readonly_review:
        parts.append("### 独立只读审查意见（不参与实现的黑盒分析）")
        if readonly_review.get("root_cause"):
            parts.append(f"**失败根因判断:** {readonly_review['root_cause']}")
        if readonly_review.get("blind_spot"):
            parts.append(f"**可能被忽视的盲区:** {readonly_review['blind_spot']}")
        if readonly_review.get("suggestions"):
            parts.append("**独立审查建议的修复方向:**")
            for _sug_line in str(readonly_review["suggestions"]).split("\n"):
                if _sug_line.strip():
                    parts.append(f"- {_sug_line.strip()}")
        parts.append("")

    # 失败命令及输出
    parts.append("### 失败命令及输出")
    for cmd, output in zip(failed_cmds, failed_outputs):
        parts.append("```")
        parts.append(f"$ {cmd}")
        if output:
            # 截断过长输出
            output_trimmed = output[:2000] + "\n... (输出过长，已截断)" if len(output) > 2000 else output
            parts.append(output_trimmed)
        parts.append("```")
    parts.append("")

    # 当前变更
    if git_diff.strip():
        diff_trimmed = git_diff[:3000] + "\n... (diff 过长，已截断)" if len(git_diff) > 3000 else git_diff
        parts.append("### 当前变更")
        parts.append("```diff")
        parts.append(diff_trimmed)
        parts.append("```")
        parts.append("")

    # 历史修复尝试
    if history:
        parts.append("### 历史修复尝试")
        for h in history:
            parts.append(f"- 第 {h['attempt']} 次: {h.get('fix_summary', '未知')} → 验证仍失败: {h.get('failure_summary', '未知')}")
        parts.append("")

    # 修复指令
    parts.append("### 修复指令")
    parts.append("请仔细分析上述失败原因（特别是 stdout/stderr 输出），修复代码确保所有验证命令通过。")
    parts.append("直接修改文件，不要询问。")
    if attempt >= max_retries:
        parts.append("**这是最后一次修复机会。** 如果仍失败，此子任务将被标记为失败。")

    return "\n".join(parts)


def _assess_verification_confidence(verification: str, has_changes: bool) -> dict:
    """评估验证命令的可信度（M5）— 区分确定性测试 vs 启发式检查。

    返回 confidence dict:
    - level: "deterministic" | "heuristic" | "manual" | "none"
    - anchoring: "function" | "file" | "suite" | "static" | "none"（A2 函数级验收契约）
    - reason: 人类可读的评估理由
    - warning: 如果置信度低，给出警告信息

    分类逻辑：
    - deterministic: 包含测试框架关键字（test, pytest, spec, cover, assert, unittest, prove, verify）
    - heuristic: 仅包含 lint/check/format/build/compile 等静态检查
    - manual: 无验证命令，依赖用户手动确认
    - none: 无变更，无需验证

    A2 附加：即使 deterministic，若验证未锚定到具体函数/文件（suite 级整仓测试），
    也会给出弱锚定 warning——整仓测试通过可能只是既有测试基线通过，未覆盖本次改动的函数。
    """
    if not has_changes:
        return {"level": "none", "anchoring": "none", "reason": "无变更，无需验证", "warning": ""}

    # verification 兼容数组（e2e 端到端模式任务级多命令）与字符串：归一化为字符串
    if isinstance(verification, (list, tuple)):
        verification = " && ".join(str(c) for c in verification if c)

    if not verification or not verification.strip():
        return {
            "level": "manual",
            "anchoring": "none",
            "reason": "未配置验证命令",
            "warning": "⚠️ 无验证命令 — 结果仅经人工确认，可能存在假阳性",
        }

    v_lower = verification.lower()
    anchoring = classify_verification_scope(verification)

    # 确定性测试关键字
    DETERMINISTIC_KEYWORDS = [
        "test", "pytest", "unittest", "spec", "assert",
        "cover", "coverage", "prove", "verify", "mocha",
        "jest", "rspec", "junit", "benchmark",
    ]
    # 启发式检查关键字
    HEURISTIC_KEYWORDS = [
        "lint", "check", "fmt", "format", "build", "compile",
        "typecheck", "analyze", "audit", "style",
    ]

    # 词边界匹配：避免子串误判（如 "echo latest" 含 "test"）
    is_deterministic = any(
        re.search(r"\b" + re.escape(kw) + r"\b", v_lower)
        for kw in DETERMINISTIC_KEYWORDS)
    is_heuristic = any(
        re.search(r"\b" + re.escape(kw) + r"\b", v_lower)
        for kw in HEURISTIC_KEYWORDS)

    if is_deterministic:
        warning = ""
        if anchoring == "suite":
            warning = "⚠️ 整仓/整目录测试未锚定到具体函数/文件 — 通过可能只是既有测试基线通过，未覆盖本次改动的函数"
        return {
            "level": "deterministic",
            "anchoring": anchoring,
            "reason": f"验证命令包含测试/断言关键字: {verification[:80]}",
            "warning": warning,
        }

    if is_heuristic:
        return {
            "level": "heuristic",
            "anchoring": anchoring,
            "reason": f"验证命令仅做静态检查: {verification[:80]}",
            "warning": "⚠️ 仅静态检查 — 未运行测试，可能存在功能假阳性",
        }

    # 有命令但无法归类
    return {
        "level": "heuristic",
        "anchoring": anchoring,
        "reason": f"验证命令无法归类: {verification[:80]}",
        "warning": "⚠️ 验证命令类型未知 — 建议使用测试框架（pytest/jest 等）",
    }


def _verify_state_path(task_dir: Path, sub_id: str) -> Path:
    """返回 verify_state.json 路径。"""
    return task_dir / sub_id / "verify_state.json"


def _load_verify_state(task_dir: Path, sub_id: str) -> Optional[dict]:
    """读取已有的验证状态（用于 resume）。"""
    path = _verify_state_path(task_dir, sub_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        # 简单校验字段
        if isinstance(data, dict) and data.get("subtask_id") == sub_id:
            return data
    except (json.JSONDecodeError, OSError) as e:
        _mod_logger.debug(f"读取 verify_state.json 失败: {e}")
    return None


# verify_state.json 稳定契约版本（B5=b 收口：前向兼容 KnowledgeStore）。
# v2：+ schema_version / reflexion_triggered（B5 Reflexion 阈值化后明确根因来源）。
# v3：+ streak / tool_history（U3 watchdog v2 无进展加固：轮级 no-progress 计数
#     打标 + 工具历史 pin，见 agent_go/watchdog_v2.py；字段只增不改，旧读取方
#     用 .get 访问不受影响）。
VERIFY_STATE_SCHEMA_VERSION = 3


def _persist_verify_state(
    task_dir: Path,
    sub_id: str,
    verification: str,
    retry_count: int,
    max_retries: int,
    history: list[dict],
    results: list[dict],
    *,
    failure_analysis: str = "",
    effective_strategy: str = "",
    reflexion_triggered: bool = False,
    streak: Optional[dict] = None,
    tool_history: Optional[list] = None,
) -> None:
    """持久化验证状态到 verify_state.json（稳定契约，schema_version 版本化）。

    M2.2 + B5=b 收口：
      - failure_analysis（根因分析）与 effective_strategy（生效策略）作为
        有界 Reflexion 的产物写入，供下游 KnowledgeStore 消费。
      - schema_version 固定契约；reflexion_triggered 标记根因是否来自
        readonly_review（阈值化 Reflexion），供 KnowledgeStore 判断来源可信度。
    U3 watchdog v2（v3 契约）：
      - streak 传入时写入；tool_history 非空时写入（旧调用方/无信号轮不产生新键）。
    """
    from datetime import datetime
    path = _verify_state_path(task_dir, sub_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "schema_version": VERIFY_STATE_SCHEMA_VERSION,
        "subtask_id": sub_id,
        "verification": verification,
        "attempts": retry_count + 1,
        "max_retries": max_retries,
        "history": history,
        "verification_results": results,
        "failure_analysis": failure_analysis,
        "effective_strategy": effective_strategy,
        "reflexion_triggered": reflexion_triggered,
        "last_updated": datetime.now().isoformat(),
    }
    if streak is not None:
        state["streak"] = streak
    if tool_history:
        state["tool_history"] = tool_history
    try:
        path.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        _mod_logger.debug(f"写入 verify_state.json 失败: {e}")


def _meter_cost_for_sub(metering_path: str, sub_id: str) -> float:
    """聚合 metering.jsonl 中某子任务（sub_id）的累计成本。

    用于成本控制 L2：重试循环每次修复前读取该子任务已花费，
    超预算则停止修复。metering 事件挂靠 role=worker/evaluator 且带 sub_id。
    """
    if not metering_path:
        return 0.0
    total = 0.0
    try:
        with open(metering_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("sub_id") == sub_id and ev.get("event") != "cost_censored":
                    total += ev.get("cost_usd", 0.0) or 0.0
    except OSError:
        return 0.0
    return total


def _metering_available(metering_path: str) -> bool:
    """计量文件是否可用。

    语义（成本控制冷启动修复）：文件**不存在**视为可用——任务刚启动时
    metering.jsonl 尚未创建（第一个 worker 写入成本时才生成），此时预算
    尚未消耗，应放行首个 wave，而不是中止任务。仅当文件**存在但读取失败**
    （权限/磁盘错误）才算不可用。
    """
    if not metering_path:
        return True
    try:
        with open(metering_path, encoding="utf-8"):
            return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _check_scope_compliance(worktree, files_hint):
    """L1 范围合规检查：比对实际改动文件 vs files_hint 预期范围（确定性，零 LLM 成本）。

    files_hint 为 "*" 或空时跳过检查（全文件范围或无约束）。
    返回 {"compliant": bool, "out_of_scope": [str], "missing": [str], "expected": [str], "actual": [str]}
    """
    # 跳过：无范围约束
    if not files_hint or files_hint.strip() == "*":
        return {"compliant": True, "out_of_scope": [], "missing": [], "expected": [], "actual": []}

    # 解析预期文件范围
    expected = {f.strip() for f in files_hint.split(",") if f.strip()}
    if not expected:
        return {"compliant": True, "out_of_scope": [], "missing": [], "expected": [], "actual": []}

    # 获取实际改动文件：先查未提交变更，再查已提交变更
    actual_files: set[str] = set()
    try:
        # 未提交变更（初始执行后、commit 前）
        r = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"], cwd=str(worktree),
            capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            actual_files.update(f.strip() for f in r.stdout.strip().split("\n") if f.strip())
        # 已暂存变更（git add 后、commit 前）
        r2 = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "HEAD"], cwd=str(worktree),
            capture_output=True, text=True, timeout=10)
        if r2.returncode == 0 and r2.stdout.strip():
            actual_files.update(f.strip() for f in r2.stdout.strip().split("\n") if f.strip())
        # 已提交变更（commit 后、验证循环中）
        if not actual_files:
            r3 = subprocess.run(
                ["git", "show", "--name-only", "--format=", "HEAD"], cwd=str(worktree),
                capture_output=True, text=True, timeout=10)
            if r3.returncode == 0 and r3.stdout.strip():
                actual_files.update(f.strip() for f in r3.stdout.strip().split("\n") if f.strip())
    except Exception:
        return {"compliant": True, "out_of_scope": [], "missing": [],
                "expected": sorted(expected), "actual": []}

    out_of_scope = sorted(actual_files - expected)
    missing = sorted(expected - actual_files)

    return {
        "compliant": len(out_of_scope) == 0 and len(missing) == 0,
        "out_of_scope": out_of_scope,
        "missing": missing,
        "expected": sorted(expected),
        "actual": sorted(actual_files),
    }


def _defect_fingerprint(reason: str) -> str:
    """从语义评估失败 reason 提取缺陷指纹。

    打地鼠检测用：指纹应捕获「指出的缺陷是什么」，而非文本差异。策略：
    1. 去除非中英文字符、空白、标点
    2. 提取高频主题词（中文 bigram + 英文单词）
    指纹为排序后的主题词集合字符串；不同缺陷 → 主题词集差异大。
    """
    import re as _re
    text = _re.sub(r"[^\w\u4e00-\u9fff]+", "", (reason or "").lower())
    if len(text) < 4:
        return ""
    tokens: set[str] = set()
    # 英文单词（≥3 字符）与英文标识符（如 AttributeError、NoneType）
    tokens.update(_re.findall(r"[a-z][a-z0-9_]{2,}", text))
    # 中文 bigram（相邻两字，捕获中文缺陷描述）
    cjk = _re.findall(r"[\u4e00-\u9fff]", text)
    tokens.update("".join(cjk[i:i + 2]) for i in range(len(cjk) - 1))
    # 去掉过于常见的噪声词（多为表述性动词/副词，不具判别力）
    noise = {"the", "and", "that", "with", "this", "have", "from", "code", "test",
             "代码", "实现", "问题", "需要", "应该", "当前", "没有", "存在", "进行",
             "以及", "由于", "仍然", "还是", "导致", "造成", "出现", "仍然", "缺少",
             "加载", "数据", "函数", "方法", "调用", "返回", "之后", "已经", "是否",
             "无法", "不能", "没有", "报错", "失败", "异常", "错误", "还有", "并且",
             "继续", "再次", "重新", "测试", "检查", "修复", "修改", "添加", "删除"}
    tokens = {t for t in tokens if t not in noise}
    if not tokens:
        return ""
    return " ".join(sorted(tokens))


def _defect_similarity(fp_a: str, fp_b: str) -> float:
    """计算两个缺陷指纹的相似度（Jaccard）。"""
    set_a = set(fp_a.split())
    set_b = set(fp_b.split())
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def _diff_stat_hash(worktree: Path, base_ref: str = "HEAD") -> Optional[str]:
    """计算 worktree 相对基准的 diff stat 哈希（确定性，零误报）。

    回退/振荡检测用：修复重试后若 worktree 的**累积变更**回到之前见过的状态
    （agent 撤销了自己的修复，或修复无实际效果），则 hash 重现。

    基准选择：
    - base_ref="HEAD" → 未提交变更（首跑验证用）
    - base_ref=<subtask base commit> → 从子任务基座起的累积 diff（修复重试用，
      因为每次 fix 都会 commit，工作区恒净，必须比累计变更才能检测回退）

    与 _defect_fingerprint（语义，易受表述影响）互补——这是纯文件系统的
    O(1) 确定性信号：同一变更内容 → 同一 hash。

    Args:
        worktree: worktree 路径
        base_ref: 对比基线（commit 或 "HEAD"）

    Returns:
        规范化 diff --stat 的 sha1 hex（16 字符）；
        "clean" = 无未提交变更（固定哨兵）；
        None = git 失败或异常（调用方静默跳过回退检测）。
    """
    import hashlib as _hashlib
    try:
        r = subprocess.run(
            ["git", "diff", "--stat", base_ref], cwd=str(worktree),
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return None
        stat = r.stdout.strip()
        if not stat:
            return "clean"
        # 归一化：仅规范化 | 前面的空白填充（不同 git 版本/终端宽度差异），
        # 保留 | 后面的变更计数（+/-），确保不同修改量的相同文件集不产生相同 hash。
        lines = [re.sub(r'\s+\|', '|', ln).strip() for ln in stat.splitlines()]
        return _hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()[:16]
    except Exception:
        return None


def _verify_changes(task_id, sub_id, subtask, worktree, headless, task_md, env, tag_name,
                    active_pids, active_pids_lock, logger, issue_ref="", allowed_tools=None,
                    task_dir=None, config=None, interrupt_event=None, initial_kill_reason=None,
                    pre_work_head="", backend_ctx=None, acceptance_commit=""):
    """Verify changes, commit if needed, run verification commands. Returns verification dict.

    pre_work_head: 上游 merge 完成后、claude 启动前的 HEAD（ISSUE-51），作为语义评估
    累积 diff 的 base——避免任务级 base_commit 把上游子任务的改动算进当前子任务。
    backend_ctx: 初始执行的 BackendContext（run_subtask 传入），修复执行（fix/replan/
    reload）以其为模板经 dataclasses.replace 派生；为 None 时按本函数参数重建等价上下文。"""
    # S12-P0 G1：追踪本子任务最后一次执行的 kill_reason（运行时 kill 分类）。
    # initial_kill_reason 来自首次 backend 执行的 result（claude 在 subprocess 内运行）。
    _latest_kill_reason = [initial_kill_reason]

    # Phase 1: 从运行时 config 读取 max_retries（默认 3，CLI --max-retries 可覆盖）
    _cfg = _effective_config(config)
    max_retries = _cfg.get("verification", {}).get("max_retries", 3)

    # B2：修复类执行（fix/replan/reload）统一走 BackendRegistry 分发（backends.dispatch）。
    # _is_simple 与初始执行同一判定函数；backend_ctx 缺省时按本函数参数重建
    # （直接调用方/测试场景；agent 缺失时 allowed_tools 退化为不限制，与
    # allowed_tools=None 的旧语义等价）。
    _is_simple = _is_simple_task(subtask)
    if backend_ctx is None:
        backend_ctx = BackendContext(
            task_md=task_md, worktree=worktree, env=env, headless=headless,
            agent_type=subtask.get("agent_type", "developer"),
            sub_id=sub_id, task_id=task_id, tag_name="",
            difficulty=subtask.get("difficulty", "medium"),
            active_pids=active_pids, active_pids_lock=active_pids_lock,
            logger=logger, config=_cfg,
        )

    # 中断事件由 pipeline 创建；直接调用时使用独立事件，绝不跨 subtask 共享。
    interrupt_event = interrupt_event or threading.Event()

    git_ok = True

    # spec-to-test（ADR-012）：冻结验收测试运行时接入（未启用时全程零开销 no-op）
    try:
        from . import spec_test as _spec_test
    except Exception:  # noqa: BLE001 - 可选能力，导入失败即禁用
        _spec_test = None
    _acceptance_manifest = None
    if _spec_test and task_dir:
        try:
            _acceptance_manifest = _spec_test.runtime_manifest(task_dir, config)
            if _acceptance_manifest:
                # 护栏①（提交前重放）：剥除 worker 对冻结测试的改动，保证完成边界提交的是冻结版
                _restore_pre = _spec_test.restore_for_verify(worktree, task_dir, config, logger)
                if _restore_pre.get("restored"):
                    logger.warning(
                        f"[spec_test] worker 改动了冻结验收测试，提交前已恢复 "
                        f"{len(_restore_pre['restored'])} 个文件")
        except Exception as _acc_err:  # noqa: BLE001 - fail-open
            logger.debug(f"[spec_test] 运行时接入跳过: {_acc_err}")
            _acceptance_manifest = None

    # 按 difficulty 缩减重试预算：easy → 2, medium → 3, hard → 5
    difficulty = subtask.get("difficulty", "medium")
    _difficulty_caps = {"easy": 2, "medium": 3, "hard": 5}
    max_retries = min(max_retries, _difficulty_caps.get(difficulty, 3))
    # S12-P1 G4：budget_mode=degrade 时，降档模型子任务 max_retries 降为 1，
    # 避免在便宜模型上无限烧钱（"延长死亡时间"而非保产出）。
    if (config or {}).get("_degraded"):
        _cap_deg = max_retries
        max_retries = min(max_retries, 1)
        if max_retries != _cap_deg:
            logger.warning(f"[degrade] {sub_id} max_retries {_cap_deg}→{max_retries}（降级模式）")

    # 记录变更摘要（使用 git status --porcelain 检测所有变更，包括新文件）
    status_result = subprocess.run(["git", "status", "--porcelain"], cwd=str(worktree), capture_output=True, text=True)
    has_changes = bool(status_result.stdout.strip())
    _self_committed = False  # worker 自行提交标记：True 时跳过重复 commit，只打 tag
    # 稳健性：worker 可能自行 commit，此时工作区干净但已有变更。
    # 优先基于本次运行记录的 base_commit 判断，避免把近期人工提交误认成 worker 产出。
    if not has_changes:
        try:
            _head_hash = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=str(worktree),
                capture_output=True, text=True, timeout=10).stdout.strip()
            _head_msg = subprocess.run(
                ["git", "log", "-1", "--format=%s", "HEAD"], cwd=str(worktree),
                capture_output=True, text=True, timeout=10).stdout.strip()
            _base_commit = (_cfg.get("_base_commit", "") if isinstance(_cfg, dict) else "")
            if _base_commit:
                _ancestor = subprocess.run(
                    ["git", "merge-base", "--is-ancestor", _base_commit, _head_hash],
                    cwd=str(worktree), capture_output=True, timeout=10)
                _parents = subprocess.run(
                    ["git", "show", "-s", "--format=%P", "HEAD"], cwd=str(worktree),
                    capture_output=True, text=True, timeout=10).stdout.split()
                _is_worker_commit = (_ancestor.returncode == 0 and _head_hash != _base_commit
                                     and len(_parents) == 1)
            else:
                # 兼容旧任务：没有 base_commit 时保守保留旧时间窗口逻辑。
                _head_date = subprocess.run(
                    ["git", "log", "-1", "--format=%at", "HEAD"], cwd=str(worktree),
                    capture_output=True, text=True, timeout=10).stdout.strip()
                _is_worker_commit = bool(_head_date and _head_date.isdigit()
                                         and time.time() - int(_head_date) < 600)
            # spec-to-test：冻结件注入提交不是 worker 产出（两条分支统一排除，防空转误判 completed）
            if _is_worker_commit and acceptance_commit and _head_hash == acceptance_commit:
                _is_worker_commit = False
            if _is_worker_commit:
                _self_commit_stat = subprocess.run(
                    ["git", "show", "--stat", "--format=", "HEAD"], cwd=str(worktree),
                    capture_output=True, text=True, timeout=10).stdout.strip()
                has_changes = True
                _self_committed = True  # worker 已自行提交，跳过重复 commit，只打 tag
                summary = f"worker 自行提交: {_head_msg}\n{_self_commit_stat}" if _self_commit_stat else f"worker 自行提交: {_head_msg}"
                logger.info(f"[self_commit] {subtask['id']}: 识别到 base_commit 之后的 worker commit ({_head_hash[:8]})")
        except Exception as _sc_err:
            logger.debug(f"[self_commit] 检查失败（忽略）: {_sc_err}")
    if has_changes:
        diff_result = subprocess.run(["git", "diff", "--stat", "HEAD"], cwd=str(worktree), capture_output=True, text=True)
        tracked = diff_result.stdout.strip()
        new_files = [line[3:] for line in status_result.stdout.strip().split("\n") if line.startswith("??")]
        if tracked and new_files:
            summary = f"{tracked}\n 新增: {', '.join(new_files)}"
        elif tracked:
            summary = tracked
        elif new_files:
            summary = f"新增: {', '.join(new_files)}"
        else:
            summary = f"变更: {len(status_result.stdout.strip().split(chr(10)))} 个文件"
    else:
        summary = "无文件变更"

    # 采集结构化变更统计（在 git commit 之前）
    metrics_changes = collect_change_stats(worktree) if has_changes else {
        "files_changed": 0, "insertions": 0, "deletions": 0,
        "new_files": 0, "modified_files": 0, "actual_files": [],
    }

    # Git 提交 + tag（Conventional Commits 格式），供下游子任务 merge
    # Tag 包含 task_id 前缀，避免跨任务冲突
    git_start = time.time()
    if _self_committed:
        # worker 已自行提交：工作区干净，跳过重复 commit（否则 nothing-to-commit 非零误判失败），只打 tag
        logger.info(f"[self_commit] {sub_id}: 跳过重复 commit，直接打 tag")
    elif has_changes:
        commit_msg = _format_commit(subtask['title'], issue_ref, subtask["id"])
        add_result = subprocess.run(["git", "add", "-A"], cwd=str(worktree), capture_output=True)
        if add_result.returncode != 0:
            git_ok = False
            logger.warning(f"git add 失败: {add_result.stderr.strip()}")
        if git_ok:
            commit_result = subprocess.run(["git", "commit", "-m", commit_msg],
                                           cwd=str(worktree), capture_output=True)
            if commit_result.returncode != 0:
                git_ok = False
                logger.warning(f"git commit 失败: {commit_result.stderr.strip()[:200]}")
    if git_ok:
        tag_result = subprocess.run(["git", "tag", "-f", tag_name], cwd=str(worktree), capture_output=True)
        if tag_result.returncode != 0:
            git_ok = False
            logger.warning(f"git tag 失败: {tag_result.stderr.strip()[:200]}")
    if git_ok and has_changes:
        logger.info(f"已提交并打 tag: {tag_name}")
    elif git_ok and _self_committed:
        logger.info(f"已打 tag (worker 自行提交): {tag_name}")
    elif git_ok:
        logger.info(f"已打 tag (无新增变更): {tag_name}")
    else:
        logger.warning(f"Git 完成边界失败，禁止将 {sub_id} 作为成功结果传递")
    emit_event(str(task_dir) if task_dir else None, "commit", sub_id=sub_id,
               tag=tag_name if git_ok else "", has_changes=bool(has_changes),
               ok=bool(git_ok))

    git_commit_ms = (time.time() - git_start) * 1000
    # 完成边界（ISSUE-73②）：无新增变更时不取 HEAD——此时 HEAD 即 base（或 base＋上游
    # 合并），把它记成 commit_hash 会让 pipeline 的 empty_delivery_no_commits 守卫
    # （1807208）误判「有 commit」，零内容交付（空 diff DELIVERY_READY 分支）由此绕过
    # 兜底。实测两例：task-20261218-200935（第六单）、task-20261218-230214。commit 是
    # 唯一完成边界：没有 worker 提交就没有 commit_hash。
    commit_hash = ""
    if git_ok and has_changes:
        _hash_result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(worktree),
            capture_output=True, text=True,
        )
        if _hash_result.returncode == 0:
            commit_hash = _hash_result.stdout.strip()
    if has_changes:
        console.emit("subtask_activity", {"sub_id": sub_id, "activity": "Committing changes"})

    # Phase 1 验证循环：可配置的多轮修复重试
    verification = subtask.get("verification", "")
    # 有验证命令但无变更：不再直接判失败，而是进入验证循环执行验证——
    # 若验证通过则算成功（no_changes），失败才算失败。这修复「任务已满足、
    # 无需变更但被误判失败」的场景（如函数已存在、claude 确认验证通过）。
    verify_ok = True
    retry_count = 0
    verification_results = []
    verification_ms = 0
    verification_history: list[dict] = []
    # C4 KnowledgeStore KV-cache 稳定快照：首次构建的非空知识块跨重试冻结复用
    _knowledge_snapshot: Optional[dict] = None

    # Phase 3: 读取 LLM 语义评估配置（运行时 config 优先，CLI --semantic-eval 可覆盖）
    _full_cfg: dict = _effective_config(config)
    evaluator_cfg = _full_cfg.get("evaluator", {})
    evaluator_enabled = bool(evaluator_cfg.get("enabled", False))

    # ISSUE-51：语义评估用浅拷贝注入子任务级 diff base（pre_work_head）。
    # 不改共享 config——并发 subtask 各自的 pre_work_head 不同，直接写会串扰。
    _eval_cfg: dict = {**_full_cfg, "_pre_work_head": pre_work_head} if pre_work_head else _full_cfg

    # L1: 自动启用语义评估 — 对 heuristic/manual 验证即使未配置也强制开启
    auto_triggered = False
    _l1_confidence_dict: Optional[dict] = None
    if not evaluator_enabled and headless and has_changes and verification:
        _l1_confidence_dict = _assess_verification_confidence(verification, True)
        if _l1_confidence_dict.get("level") in ("heuristic", "manual"):
            evaluator_enabled = True
            auto_triggered = True
            logger.info(f"L1 auto: 验证置信度={_l1_confidence_dict['level']}，自动启用语义评估")

    semantic_feedback: Optional[dict] = None
    # 打地鼠检测（改进方向 4）：记录每次语义评估失败指出的缺陷指纹。
    # 若连续两次语义评估指出的缺陷类型显著不同（相似度 < 阈值）→ agent 在
    # 「修 A 漏 B」打地鼠而非收敛 → 提前终止重试，避免浪费 token。
    _semantic_fail_fingerprints: list[str] = []
    # 回退/振荡检测（workflow-vs-subagent 改进 B-回退）：记录每次验证失败时
    # worktree 的 diff stat hash。若某次失败时 hash 重现 → agent 撤销了修复
    # 或修复无实际效果，回到之前见过的状态 → 循环振荡，立即终止。
    _diff_stat_hashes: list[str] = []
    _diff_stat_revert_threshold = int(_cfg.get("verification", {}).get(
        "revert_threshold", 2))

    # U3 watchdog v2（无进展加固，默认开）：轮级 no-progress 计数阈值
    # verification.no_progress_streak（默认 3）。仅在 diff_stat_hash 可得
    # （子任务有 base_commit）时激活；只打标 + 注入负反馈，不终止不阻断。
    _no_progress_streak_threshold = int(
        (_cfg.get("verification", {}) or {}).get(
            "no_progress_streak", watchdog_v2.DEFAULT_NO_PROGRESS_STREAK)
        or watchdog_v2.DEFAULT_NO_PROGRESS_STREAK)
    _wd_streak: Optional[dict] = None
    _wd_tool_history: list = []
    _wd_command_names: dict = {}
    _wd_feedback = ""

    # C3 局部重规划（PRD F-VERIFY-6 受控策略升级）：无进展信号（verify_revert /
    # verify_divergence / 失败模式重复）时生成一次 Plan 拆分建议并受控执行。
    # 契约：最多一次、继承父预算（同一 sub_id 计量，L2 上限继续约束）、记录
    # replan_triggered/replan_succeeded、默认人工确认、不递归扩大任务图
    # （拆分步只注入修复 prompt，不创建新子任务节点）。
    _replan_cfg = (_cfg.get("verification", {}) or {}).get("replan", {}) or {}
    _replan_enabled = bool(_replan_cfg.get("enabled", True))
    _replan_state: dict = {
        "triggered": False, "executed": False, "reason": "",
        "steps": [], "status": "",
    }
    # AG-3：确定性决策层熔断器（重试循环级作用域，非 JSON 序列化状态）
    _replan_breaker = [None]

    def _attempt_local_replan(trigger_reason: str, failed_cmds: list[str],
                              failed_outputs: list[str]) -> bool:
        """无进展触发点调用。返回 True = 已执行一次拆分修复（循环应 continue 重新验证）。

        fail-open：任何异常都只记录日志并返回 False（按原流程终止/重试），
        绝不阻断验证循环。
        """
        if _replan_state["triggered"] or not _replan_enabled:
            return False
        _replan_state["triggered"] = True
        _replan_state["reason"] = trigger_reason
        try:
            from .replan import (TaskCircuitBreaker, build_decomposition,
                                 build_reload_context, confirm_replan,
                                 decide_escalation, render_replan_guidance)
            # AG-3：确定性决策层先行——熔断/幂等闸拦截时不进入拆分修复
            if _replan_breaker[0] is None:
                _replan_breaker[0] = TaskCircuitBreaker()
            decision = decide_escalation(
                subtask_id=sub_id, reason=trigger_reason,
                attempt=retry_count, max_retries=max_retries,
                breaker=_replan_breaker[0], failure_class=trigger_reason,
                config=_full_cfg)
            _replan_state["decision"] = dict(decision)
            log_event(logger, "escalation_decision", {
                "sub_id": sub_id, "action": decision["action"],
                "reason": decision["reason"], "attempt": retry_count,
            })

            # AG-4/5：reload 动作——带恢复上下文重试
            if decision["action"] == "reload":
                _reload_ctx = build_reload_context(
                    subtask, env.get("AGENT_GO_SESSION_KEY", ""), _full_cfg, logger)
                _replan_state["reload_context"] = {
                    "fetched": _reload_ctx.get("task_context_fetched"),
                    "error": _reload_ctx.get("task_context_error", ""),
                    "pin_anchors": _reload_ctx.get("pin_anchors", []),
                }
                if _reload_ctx.get("context_bundle"):
                    _pin_anchors = _reload_ctx.get("pin_anchors") or []
                    if _pin_anchors:
                        env["AGENT_GO_PIN_CONTEXT"] = "\n".join(str(a) for a in _pin_anchors)
                    _replan_state["executed"] = True
                    _replan_state["status"] = "reload_executed"
                    logger.info("[局部重规划] 执行 reload（带 task-context + pin）")
                    log_event(logger, "replan_reload_executed", {
                        "sub_id": sub_id, "reason": trigger_reason,
                        "pin_anchors": len(_pin_anchors),
                    })
                    _reload_timeout = repair_timeout(_cfg, subtask.get("difficulty", "medium"), env)
                    _latest_kill_reason[0] = None
                    _reload_prompt = task_md
                    # B2：修复执行走 BackendRegistry 分发（与初始执行同一解析策略）。
                    # progress=False 保持控制台安静；tag_name="" 由 run_repair 强制，
                    # commit 完成边界仍由下方 executor 逻辑独占。
                    _reload_bctx = _ctx_replace(
                        backend_ctx, task_md=_reload_prompt, sub_id=sub_id,
                        headless=True, progress=False, tag_name="",
                        hard_timeout=_reload_timeout)
                    _reload_result = run_repair(_reload_bctx, _is_simple)
                    emit_event(str(task_dir), "retry", sub_id=sub_id,
                               attempt=retry_count + 1, max_retries=max_retries,
                               kind="reload", reason=trigger_reason)
                    emit_event(str(task_dir), "model_attempt", sub_id=sub_id,
                               attempt=retry_count + 1, backend=_reload_result.sandbox_type,
                               model=_reload_bctx.routed_model or "",
                               returncode=_reload_result.returncode,
                               kill_reason=getattr(_reload_result, "kill_reason", None) or "",
                               elapsed_sec=round(getattr(_reload_result, "backend_time", 0.0), 2))
                    _harvest_and_store(task_dir, sub_id, _reload_bctx, _reload_result,
                                       _reload_result.sandbox_type, logger,
                                       attempt=retry_count + 1)
                    _reload_kr = getattr(_reload_result, "kill_reason", None)
                    if isinstance(_reload_kr, str) and _reload_kr:
                        _latest_kill_reason[0] = _reload_kr
                    subprocess.run(["git", "add", "-A"], cwd=str(worktree), capture_output=True)
                    subprocess.run(
                        ["git", "commit", "-m", f"replan({sub_id}): reload with task-context"],
                        cwd=str(worktree), capture_output=True)
                    return True
                # task-context 拿不到 → 降级为 split
                logger.info("[局部重规划] reload 无可用 context_bundle，降级为 split")
                decision["action"] = "split"
                decision["reason"] = f"{trigger_reason}_reload_fallback_to_split"
                _replan_state["decision"] = dict(decision)

            if decision["action"] != "split":
                _replan_state["status"] = f"skipped_{decision['action']}"
                logger.info(f"[局部重规划] 决策层拦截（{decision['action']}: "
                            f"{decision['reason']}），不执行拆分修复")
                return False
            _max_children = int(_replan_cfg.get("max_children", 4) or 4)
            steps = build_decomposition(
                subtask,
                {"reason": trigger_reason,
                 "failed_output": (failed_outputs[-1] if failed_outputs else "")},
                config=_full_cfg, logger=logger, max_children=_max_children)
            _replan_state["steps"] = steps
            log_event(logger, "replan_triggered", {
                "sub_id": sub_id, "reason": trigger_reason,
                "steps": len(steps), "attempt": retry_count,
            })
            console.force(
                f"  🧩 [局部重规划] {sub_id} 触发({trigger_reason})，"
                f"生成 {len(steps)} 步拆分建议")

            # 默认人工确认：交互模式弹确认；headless/--yes 需显式 auto_apply
            if not headless and sys.stdin.isatty():
                approved = confirm_replan(trigger_reason, steps)
            else:
                approved = bool(_replan_cfg.get("auto_apply", False))
            if not approved:
                _replan_state["status"] = "suggested"
                logger.info("[局部重规划] 建议已记录，等待人工确认（未自动执行）")
                return False

            # 预算继承预检：父任务 L2 上限已耗尽时不执行（不新增预算条目）
            _cc_replan = _cfg.get("cost_control") or {}
            if _cc_replan.get("enabled"):
                _meter_path_r = _full_cfg.get("_metering_path", "")
                _budgets_r = _cc_replan.get("per_subtask_budget_usd", {}) or {}
                _sub_budget_r = (_budgets_r.get(subtask.get("difficulty", "medium"),
                                                _budgets_r.get("medium", 0.0))
                                 if isinstance(_budgets_r, dict) else _budgets_r)
                _sub_limit_r = float(_sub_budget_r or 0) * _cc_replan.get("subtask_multiplier", 2.5)
                if _sub_limit_r > 0 and _meter_path_r:
                    if not _metering_available(_meter_path_r):
                        _replan_state["status"] = "budget_exhausted"
                        logger.warning("[局部重规划] 成本计量不可用，不执行拆分修复")
                        return False
                    _spent_r = _meter_cost_for_sub(_meter_path_r, sub_id)
                    if _spent_r >= _sub_limit_r:
                        _replan_state["status"] = "budget_exhausted"
                        logger.warning(
                            f"[局部重规划] 父任务 L2 预算已耗尽 "
                            f"(${_spent_r:.4f} ≥ ${_sub_limit_r:.4f})，不执行拆分修复")
                        return False

            # 执行一次拆分引导的修复尝试（不消耗 retry_count，不递归扩大任务图）
            guidance = render_replan_guidance(steps, trigger_reason)
            replan_prompt = _build_repair_prompt(
                task_md, failed_cmds, failed_outputs,
                summary, retry_count, max_retries, verification_history,
                semantic_feedback=semantic_feedback) + "\n" + guidance
            _replan_timeout = repair_timeout(_cfg, subtask.get("difficulty", "medium"), env)
            _replan_state["executed"] = True
            _replan_state["status"] = "executed"
            _latest_kill_reason[0] = None  # 不再终止，清除终止信号
            logger.info(f"[局部重规划] 执行拆分修复（{len(steps)} 步，timeout={_replan_timeout}s）")
            log_event(logger, "replan_executed", {
                "sub_id": sub_id, "reason": trigger_reason, "steps": len(steps),
            })
            # B2：修复执行走 BackendRegistry 分发（同 reload 分支的 ctx 约定）。
            _replan_bctx = _ctx_replace(
                backend_ctx, task_md=replan_prompt, sub_id=f"{subtask['id']}-replan",
                headless=True, progress=False, tag_name="",
                hard_timeout=_replan_timeout)
            _replan_result = run_repair(_replan_bctx, _is_simple)
            emit_event(str(task_dir), "retry", sub_id=sub_id,
                       attempt=retry_count + 1, max_retries=max_retries,
                       kind="replan", reason=trigger_reason)
            emit_event(str(task_dir), "model_attempt", sub_id=sub_id,
                       attempt=retry_count + 1, backend=_replan_result.sandbox_type,
                       model=_replan_bctx.routed_model or "",
                       returncode=_replan_result.returncode,
                       kill_reason=getattr(_replan_result, "kill_reason", None) or "",
                       elapsed_sec=round(getattr(_replan_result, "backend_time", 0.0), 2))
            _harvest_and_store(task_dir, sub_id, _replan_bctx, _replan_result,
                               _replan_result.sandbox_type, logger,
                               attempt=retry_count + 1)
            _replan_kr = getattr(_replan_result, "kill_reason", None)
            if isinstance(_replan_kr, str) and _replan_kr:
                _latest_kill_reason[0] = _replan_kr
            # commit 是完成边界：与 fix 重试一致，nothing to commit 属合法状态
            subprocess.run(["git", "add", "-A"], cwd=str(worktree), capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", f"replan({sub_id}): 局部重规划拆分修复"],
                cwd=str(worktree), capture_output=True)
            return True
        except Exception as _replan_err:
            logger.warning(f"[局部重规划] 执行异常（按原流程继续）: {_replan_err}")
            _replan_state["status"] = "error"
            return False

    # spec-to-test 护栏②（ADR-012）：验收命令随冻结件一次性预生成，作为验收 oracle 进入验证链
    _acceptance_cmds = list((_acceptance_manifest or {}).get("commands") or [])
    _acceptance_cmd_set = set(_acceptance_cmds)
    if verification or _acceptance_cmds:
        cmds = []
        if verification:
            cmds.extend([verification] if isinstance(verification, str) else list(verification))
        for _acc_cmd in _acceptance_cmds:
            if _acc_cmd not in cmds:
                cmds.append(_acc_cmd)

        # Phase 4: 恢复已有验证状态（resume 场景）
        if task_dir:
            saved_state = _load_verify_state(task_dir, sub_id)
            if saved_state:
                saved_attempts = saved_state.get("attempts", 1)
                saved_history = saved_state.get("history", [])
                saved_results = saved_state.get("verification_results", [])
                retry_count = min(saved_attempts - 1, max_retries)
                verification_history = saved_history[-max(0, retry_count):]
                # 截断 verification_results：只保留低于当前 attempt 的 shell 结果，
                # 丢弃语义评估结果（循环中会重新评估）。当前 attempt 的 cmd 结果
                # 可能是中断时部分执行的，需丢弃让循环重新生成——避免 resume 时重复累积。
                _cur_attempt = retry_count + 1
                verification_results = [
                    r for r in saved_results
                    if r.get("type") != "semantic"
                    and r.get("attempt", 0) and r.get("attempt", 0) < _cur_attempt
                ]
                logger.info(f"从 verify_state.json 恢复: 已尝试 {saved_attempts} 次, "
                            f"截断 verification_results: {len(saved_results)}→{len(verification_results)}")
                # U3 watchdog v2：恢复 streak/tool_history（旧格式 verify_state 无
                # 这些键 → 中性默认值，不报错）；command_names 从持久化的
                # verification_results 尽力重建（负反馈点名用，fail-open）。
                _wd_streak, _wd_tool_history, _wd_command_names = \
                    watchdog_v2.restore_watchdog_state(saved_state)

        console.emit("subtask_activity", {"sub_id": sub_id, "activity": "Verifying changes"})

        _verify_loop_start = time.time()
        # ADR-025 §2.5：锚定任务的 AC 命令绑定（非锚定任务为 None，零行为变化）
        _anchor_bindings = _load_anchor_bindings(task_dir)

        while retry_count <= max_retries:
            # P2 Layer 3b: 中断信号→退出验证循环（由 _install_subtask_sigterm_handler 设置）
            if interrupt_event.is_set():
                logger.warning("收到 SIGTERM 信号，退出验证循环")
                break
            # 1. 执行所有验证命令
            all_pass = True
            # spec-to-test 护栏①（ADR-012）：本轮重放前恢复冻结版（覆盖上轮修复对测试文件的改动）
            if _acceptance_manifest and _spec_test:
                try:
                    _restore_round = _spec_test.restore_for_verify(worktree, task_dir, config, logger)
                    if _restore_round.get("restored"):
                        verification_results.append({
                            "type": "acceptance_restore",
                            "attempt": retry_count + 1,
                            "restored": _restore_round["restored"],
                        })
                except Exception as _acc_r_err:  # noqa: BLE001 - fail-open
                    logger.debug(f"[spec_test] 轮内恢复跳过: {_acc_r_err}")
            failed_cmds: list[str] = []
            failed_outputs: list[str] = []
            # 安全门禁拒绝的验证命令 (command, reason)：触发 G8 短路，跳过修复重试
            _rejected_cmd = None
            attempt_label = retry_count + 1
            if retry_count > 0:
                console.emit("subtask_activity", {"sub_id": sub_id,
                    "activity": f"Retrying verification ({attempt_label}/{max_retries + 1})"})

            for vcmd in cmds:
                logger.info(f"执行验证 [{attempt_label}/{max_retries + 1}]: {vcmd}")
                vr_entry = _run_verification_cmd(
                    vcmd, worktree, attempt_label, env, logger, task_id, sub_id)
                if vcmd in _acceptance_cmd_set:
                    vr_entry["type"] = "acceptance"
                verification_results.append(vr_entry)
                # ADR-025 §2.5：命中 AC 绑定时由验证循环追加命令类证据
                _write_ac_evidence_for_command(
                    task_dir, sub_id, _anchor_bindings, vcmd, vr_entry, logger)
                verification_ms += vr_entry.get("duration_ms", 0)

                if vr_entry.get("rejected"):
                    # S12-P1 G8 模式：安全门禁拒绝的命令无法通过修复重试解决
                    # （修复只改代码，不会让该命令变得可执行），记录后短路退出。
                    all_pass = False
                    failed_cmds.append(vcmd)
                    failed_outputs.append(f"[拒绝] {vr_entry.get('reject_reason', '')}")
                    _rejected_cmd = (vcmd, vr_entry.get("reject_reason", ""))
                    break

                if vr_entry["exit_code"] not in (0, 127):
                    all_pass = False
                    failed_cmds.append(vcmd)
                    # S2 全量失败反馈：exit code + stdout/stderr 尾部注入修复 prompt
                    out_parts = [f"exit_code={vr_entry['exit_code']}"]
                    if vr_entry.get("stdout_tail"):
                        out_parts.append(f"stdout:\n{vr_entry['stdout_tail']}")
                    if vr_entry.get("stderr_tail"):
                        out_parts.append(f"stderr:\n{vr_entry['stderr_tail']}")
                    failed_outputs.append("\n".join(out_parts))

            # Phase 4: 持久化验证状态
            if task_dir:
                _persist_verify_state(
                    task_dir, sub_id, verification,
                    retry_count, max_retries,
                    verification_history, verification_results,
                    streak=_wd_streak, tool_history=_wd_tool_history)

            # S12-P1 G8 模式：验证命令被安全门禁拒绝 → 直接判定失败并短路，
            # 跳过修复重试（不调用修复逻辑、不增加 retry_count；resume 亦不重复修复）。
            if _rejected_cmd is not None:
                verify_ok = False
                logger.warning(
                    f"[G8] {sub_id} 验证命令被安全门禁拒绝: {_rejected_cmd[0][:100]} — "
                    f"原因: {_rejected_cmd[1]}，跳过修复重试")
                break

            # 2. shell 验证全部通过 → 可选 LLM 语义评估（Phase 3）
            if all_pass and evaluator_enabled and headless:
                logger.info("shell 验证通过，执行 LLM 语义评估...")
                # 解耦：使用 _safe_optional_call helper 统一封装动态 import + try/except。
                # 评估加载/调用异常绝不中断核心流程（降级为"评估跳过"，按架构原则 fail-open）。
                semantic_feedback = _safe_optional_call(
                    ".evaluator", "evaluate_semantic", logger,
                    subtask, worktree, verification,
                    verification_history, _eval_cfg, logger,
                    fallback={
                        "passed": True,
                        "confidence": 0.5,
                        "reason": "语义评估失败（已跳过）",
                        "cost_usd": 0.0,
                        "latency_ms": 0.0,
                    },
                    label="evaluator.evaluate_semantic",
                    assessment_path=str(task_dir) if task_dir else "",
                    verification_confidence=_l1_confidence_dict if auto_triggered else None,
                )
                # 截断兜底：若 evaluator 因 diff 截断导致无法判断（reason 含关键词，
                # 或置信度极低），用完整 diff 无截断重跑一次 evaluator，避免浪费修复重试。
                # H1 谦逊层：inconclusive 持久化进 verification_results，供交付盲区清单消费。
                _reason = semantic_feedback.get("reason", "") or ""
                _conf = semantic_feedback.get("confidence", 1.0)
                _inconclusive = any(kw in _reason for kw in ["截断", "无法确认", "inconclusive"])
                _low_confidence = _conf is not None and _conf <= 0.3
                verification_results.append({
                    "type": "semantic",
                    "passed": semantic_feedback.get("passed", True),
                    "reason": semantic_feedback.get("reason", "")[:200],
                    "cost_usd": semantic_feedback.get("cost_usd", 0.0),
                    "latency_ms": semantic_feedback.get("latency_ms", 0.0),
                    "inconclusive": bool(_inconclusive or _low_confidence),
                })
                if (_inconclusive or _low_confidence) and not semantic_feedback.get("passed", True):
                    logger.warning(
                        f"语义评估可能因信息不足误判: confidence={_conf} inconclusive={_inconclusive}，"
                        f"用完整 diff 重试 evaluator"
                    )
                    try:
                        _retry_cfg = dict(_eval_cfg)
                        _retry_cfg["_no_diff_truncation"] = True  # evaluator 内部禁用 diff 截断
                        _retry_feedback = _safe_optional_call(
                            ".evaluator", "evaluate_semantic", logger,
                            subtask, worktree, verification,
                            verification_history, _retry_cfg, logger,
                            fallback=semantic_feedback,
                            label="evaluator.evaluate_semantic_retry",
                            assessment_path=str(task_dir) if task_dir else "",
                            verification_confidence=_l1_confidence_dict if auto_triggered else None,
                        )
                        if _retry_feedback is not semantic_feedback:
                            # 替换 verification_results 中上次的记录
                            _rr = _retry_feedback.get("reason", "") or ""
                            _rc = _retry_feedback.get("confidence", 1.0)
                            verification_results[-1] = {
                                "type": "semantic",
                                "passed": _retry_feedback.get("passed", True),
                                "reason": _retry_feedback.get("reason", "")[:200],
                                "cost_usd": _retry_feedback.get("cost_usd", 0.0),
                                "latency_ms": _retry_feedback.get("latency_ms", 0.0),
                                "inconclusive": bool(
                                    any(kw in _rr for kw in ["截断", "无法确认", "inconclusive"])
                                    or (_rc is not None and _rc <= 0.3)),
                            }
                            semantic_feedback = _retry_feedback
                            logger.info(f"重试 evaluator 完成: passed={semantic_feedback.get('passed')} conf={semantic_feedback.get('confidence')}")
                    except Exception as _retry_err:
                        logger.debug(f"语义评估截断重试失败（已忽略）: {_retry_err}")
                if semantic_feedback.get("evaluator_skipped"):
                    logger.warning("语义评估 API 调用失败（已跳过，结果视为通过）")
                    if _cfg.get("evaluator", {}).get("fail_closed", False):
                        logger.warning("fail_closed=True，标记为失败")
                        all_pass = False
                        failed_cmds = ["<semantic_eval>"]
                        failed_outputs = [f"语义评估 API 调用失败（fail_closed）: {semantic_feedback.get('reason', '')}"]
                elif not semantic_feedback.get("passed", True):
                    _acc_entries_round = [
                        r for r in verification_results
                        if r.get("type") == "acceptance" and r.get("attempt") == attempt_label
                    ]
                    _acceptance_pass = bool(_acc_entries_round) and all(
                        r.get("exit_code") in (0, 127) for r in _acc_entries_round)
                    _oracle_priority = bool(
                        _spec_test and _spec_test.cfg(config).get("oracle_priority", True))
                    if _acceptance_pass and _oracle_priority:
                        # spec-to-test 护栏③（ADR-012）：可执行冻结 oracle 已通过 ⇒
                        # 语义评估降级为补充（advisory，不阻断；覆盖不可执行面）。
                        logger.warning(
                            "[spec_test] 冻结 oracle 已通过，语义评估未通过降级为 advisory（不阻断）: "
                            f"{semantic_feedback.get('reason', '')[:100]}"
                        )
                        verification_results.append({
                            "type": "semantic_advisory",
                            "passed": False,
                            "reason": semantic_feedback.get("reason", "")[:200],
                        })
                    else:
                        logger.warning(f"LLM 语义评估未通过: {semantic_feedback.get('reason', '')[:100]}")
                        all_pass = False
                        failed_cmds = ["<semantic_eval>"]
                        failed_outputs = [f"LLM 语义评估未通过: {semantic_feedback.get('reason', '')}"]
                        # 打地鼠检测：记录本次缺陷指纹
                        _reason = str(semantic_feedback.get("reason", "") or "")
                        _fp = _defect_fingerprint(_reason)
                        if _fp:
                            _semantic_fail_fingerprints.append(_fp)

                # Phase 4: 持久化语义评估后的状态
                if task_dir:
                    _persist_verify_state(
                        task_dir, sub_id, verification,
                        retry_count, max_retries,
                        verification_history, verification_results,
                        streak=_wd_streak, tool_history=_wd_tool_history)

            # 3. 全部通过 → 退出（ISSUE-32：验证通过但存在超范围改动时记录审计）
            if all_pass:
                verify_ok = True
                logger.info(f"验证全部通过 (attempt={attempt_label})")
                try:
                    _scope_check = _check_scope_compliance(worktree, subtask.get("files_hint", ""))
                    if _scope_check and not _scope_check.get("compliant", True):
                        _oos = _scope_check.get("out_of_scope", [])
                        _miss = _scope_check.get("missing", [])
                        logger.warning(
                            f"[L1] {sub_id} 验证通过但范围偏差: "
                            f"out_of_scope={_oos[:5]} missing={_miss[:5]}"
                        )
                        verification_results.append({
                            "type": "scope_compliance",
                            "passed": False,
                            "out_of_scope": _oos[:10],
                            "missing": _miss[:10],
                            "reason": "验证通过但存在超范围改动（审计记录）",
                        })
                except Exception:
                    # scope 检查失败（worktree 异常等）不阻断通过
                    pass
                break

            # S12-P1 G8：验证循环 kill_reason 感知（不重试预算熔断）
            # over_budget_l2/l3 → 直接 Failed，不进重试（再花更多钱在已超预算任务上违背约束）
            # stuck/hard_timeout/goal_* → 正常 verify 但重试预算已受限
            # （CR-L1：cleanup_race 仅在 bench 度量层合成，运行时不写入子任务 kill_reason，
            #  此分支为防御性保留——若未来运行时引入该信号可直接视为通过，语义无害）
            _kill_reason_now = _latest_kill_reason[0] or ""
            if isinstance(_kill_reason_now, str) and _kill_reason_now.startswith("over_budget"):
                verify_ok = False
                logger.warning(
                    f"[G8] {sub_id} kill_reason={_kill_reason_now}：预算熔断，跳过修复重试")
                break
            if _kill_reason_now == "cleanup_race":
                verify_ok = True
                logger.info(
                    f"[G8] {sub_id} kill_reason=cleanup_race：任务实际已完成，视为通过")
                break

            # 4. 验证失败展示：交互卡片 / --yes 自动重试倒计时 / headless 静默重试
            _elapsed_sec = int(time.time() - _verify_loop_start)
            _ins = metrics_changes.get("insertions", 0)
            _del = metrics_changes.get("deletions", 0)
            _change_summary = f"+{_ins}/-{_del}" if _ins or _del else summary[:60]

            if not headless:
                # ── 交互模式：结构化验证卡片 ──
                _card_width = 62
                console.force("")
                console.force("┌─ " + f"❌ {sub_id} 验证失败".ljust(_card_width - 4, "─") + "┐")
                console.force(f"│ 重试: {retry_count}/{max_retries}   耗时: {_elapsed_sec}s   变更: {_change_summary}".ljust(_card_width) + "│")
                console.force("├─" + "─" * (_card_width - 2) + "┤")
                for _i, _cmd in enumerate(failed_cmds):
                    console.force(f"│ 📋 验证命令: {_cmd[:60]}".ljust(_card_width) + "│")
                if failed_outputs:
                    _tail = failed_outputs[-1].split("\n")[-8:]
                    console.force(f"│ ⚠️  失败输出（尾部 {len(_tail)} 行）".ljust(_card_width) + "│")
                    for _l in _tail:
                        for _line in _l.split("\n"):
                            _trunc = _line[:60]
                            console.force(f"│   {_trunc}".ljust(_card_width) + "│")
                if summary:
                    console.force("│ 📁 文件变更".ljust(_card_width) + "│")
                    for _s in summary.split("\n")[:3]:
                        console.force(f"│   {_s[:60]}".ljust(_card_width) + "│")
                console.force("├─" + "─" * (_card_width - 2) + "┤")
                console.force("│ [R] 重试  [C] 跳过  [A] 中止".ljust(_card_width) + "│")
                console.force("└" + "─" * (_card_width - 2) + "┘")
                _user_skip = False
                while True:
                    _c = safe_input("\n> ").strip().upper()
                    if _c in ("R", "RETRY"):
                        _user_skip = False
                        break
                    elif _c in ("C", "CONTINUE"):
                        _user_skip = True
                        break
                    elif _c in ("A", "ABORT"):
                        console.error("任务已中止")
                        sys.exit(0)
                    console.force("无效输入（R=重试, C=跳过, A=中止）")
                if _user_skip:
                    verify_ok = False
                    break  # break retry loop, go to result
                # else fall through to retry logic at #6

            elif sys.stdin.isatty():
                # ── --yes + TTY 模式：自动重试倒计时（允许 Ctrl+C 中止）──
                console.force(f"\r  [R] 自动重试中... (第 {retry_count + 1}/{max_retries + 1} 次)  按 Ctrl+C 中止")
                try:
                    for _i in range(5, 0, -1):
                        console.force(f"\r  [R] 自动重试中... {_i}s  ", end="")
                        time.sleep(1)
                except KeyboardInterrupt:
                    console.force("\n⏸ 用户中断，跳过重试")
                    verify_ok = False
                    break

            # 5. 已达最大重试次数 → 退出
            if retry_count >= max_retries:
                verify_ok = False
                logger.warning(f"验证失败，已达最大重试次数 ({max_retries})")
                break

            # 改进方向 4：打地鼠检测——连续两次语义评估指出不同缺陷 → 提前终止
            # （agent 在「修 A 漏 B」打地鼠而非收敛，继续重试只是浪费 token）
            _fp_len = len(_semantic_fail_fingerprints)
            if _fp_len >= 2:
                _sim = _defect_similarity(
                    _semantic_fail_fingerprints[-2], _semantic_fail_fingerprints[-1])
                _diverge_threshold = float(_cfg.get("verification", {}).get(
                    "diverge_similarity_threshold", 0.3))
                if _sim < _diverge_threshold:
                    # C3 局部重规划：终止前给一次拆分修复机会（最多一次，受控）
                    if _attempt_local_replan("verify_divergence", failed_cmds, failed_outputs):
                        continue
                    verify_ok = False
                    logger.warning(
                        f"[打地鼠检测] 连续两次语义评估指出不同缺陷 "
                        f"(similarity={_sim:.2f} < {_diverge_threshold})，提前终止重试")
                    log_event(logger, "verify_divergence", {
                        "sub_id": sub_id, "attempt": retry_count,
                        "similarity": round(_sim, 4), "max_retries": max_retries,
                        "reasons": _semantic_fail_fingerprints[-2:],
                    })
                    verification_results.append({
                        "type": "divergence",
                        "passed": False,
                        "similarity": round(_sim, 4),
                        "reason": "连续两次语义评估指出不同缺陷（打地鼠），提前终止",
                    })
                    _latest_kill_reason[0] = "verify_divergence"
                    break
                # C3 触发条件之「失败模式重复」：连续两次语义评估指出同一缺陷
                # （高相似度）→ 修复方向正确但能力/复杂度不足，整体推进无法收敛。
                # 与打地鼠对称：不终止（保持现状继续重试），仅尝试一次局部重规划；
                # 未执行（拒绝/仅建议）时按原流程走，行为与此前完全一致。
                _repeat_threshold = float(_replan_cfg.get("repeat_similarity_threshold", 0.8))
                if _sim >= _repeat_threshold:
                    if _attempt_local_replan("failure_pattern_repeat", failed_cmds, failed_outputs):
                        continue

            # 回退/振荡检测（workflow-vs-subagent 改进 B-回退）+ U3 watchdog v2
            # 共用信号：验证失败时计算 worktree 的**累积** diff stat hash（相对
            # 子任务基座）。确定性信号（纯 git diff --stat），零误报。
            # 仅当 _base_commit 已知时启用（真实 pipeline 注入；单元测试/直接调用
            # 无基座时跳过，避免误判——累积 diff 对比只在有明确基座时才有意义）。
            _revert_base = _cfg.get("_base_commit", "") if isinstance(_cfg, dict) else ""
            _cur_stat_hash = ""
            if _revert_base:
                _cur_stat_hash = _diff_stat_hash(worktree, _revert_base)

            # U3 watchdog v2（无进展加固，默认开）：轮级 no-progress 计数 +
            # dup≥3 合成负反馈 + 工具历史 pin。连续 no_progress_streak 轮（默认 3）
            # diff_stat_hash 不变且 failure_pattern 相同 → no_progress_confirmed，
            # 下一轮修复 prompt 注入负反馈（watchdog_v2.build_no_progress_feedback）。
            # 与既有 verify/retry 通道正交（F-VERIFY-4/5 语义）：不杀进程、不阻断、
            # 不改状态机——只打标（verify_state streak/tool_history）+ 注入负反馈。
            # 置于回退检测终止判定**之前**：默认 revert_threshold=2 与 streak=3 在
            # 同一轮命中时，先打标/持久化再让回退检测终止（保证标记落盘）。
            # 仅在 _cur_stat_hash 可得（有 base_commit）时激活；旧格式
            # verify_state 无这些键时 restore 已回中性默认值。
            if _cur_stat_hash:
                _wd_pattern = watchdog_v2.derive_failure_pattern(failed_cmds)
                _wd_streak = watchdog_v2.update_no_progress_streak(
                    _wd_streak, _cur_stat_hash, _wd_pattern,
                    threshold=_no_progress_streak_threshold)
                _wd_tool_history = watchdog_v2.record_tool_round(_wd_tool_history, cmds)
                for _wd_cmd in cmds:
                    _wd_command_names[watchdog_v2.command_hash(_wd_cmd)] = _wd_cmd
                _wd_repeated_cmds = [
                    {"command": _wd_command_names.get(it["hash"], f"#{it['hash']}"),
                     "count": it["count"]}
                    for it in watchdog_v2.detect_repeated_tools(_wd_tool_history)
                ]
                _wd_feedback = watchdog_v2.build_no_progress_feedback(
                    _wd_streak, _wd_repeated_cmds)
                if _wd_streak.get("no_progress_confirmed"):
                    logger.warning(
                        f"[watchdog_v2] {sub_id} 连续 {_wd_streak['count']} 轮无进展"
                        f"（diff_stat_hash={_cur_stat_hash} 不变），"
                        f"下一轮修复注入合成负反馈")
                    log_event(logger, "no_progress_confirmed", {
                        "sub_id": sub_id, "attempt": retry_count,
                        "streak": _wd_streak["count"],
                        "diff_stat_hash": _cur_stat_hash,
                        "repeated_tools": len(_wd_repeated_cmds),
                        "max_retries": max_retries,
                    })
                if task_dir:
                    _persist_verify_state(
                        task_dir, sub_id, verification,
                        retry_count, max_retries,
                        verification_history, verification_results,
                        streak=_wd_streak, tool_history=_wd_tool_history)
            else:
                _wd_feedback = ""

            # 回退/振荡检测：若同一 hash 已出现 ≥ revert_threshold 次（即本次是
            # 第 threshold+1 次见到），说明 agent 撤回修复或修复无实际效果
            # （循环振荡）→ 立即终止，不浪费剩余重试预算（hash 已在上方计算）。
            if _revert_base and _cur_stat_hash:
                if _diff_stat_hashes.count(_cur_stat_hash) >= _diff_stat_revert_threshold:
                    # C3 局部重规划：终止前给一次拆分修复机会（最多一次，受控）
                    if _attempt_local_replan("verify_revert", failed_cmds, failed_outputs):
                        continue
                    verify_ok = False
                    _latest_kill_reason[0] = "verify_revert"
                    logger.warning(
                        f"[回退检测] 验证失败时 worktree 累积变更第 "
                        f"{_diff_stat_hashes.count(_cur_stat_hash) + 1} 次出现 "
                        f"(diff_stat_hash={_cur_stat_hash})——agent 修复被撤销或无效，"
                        f"判定循环振荡，提前终止重试")
                    log_event(logger, "verify_revert", {
                        "sub_id": sub_id, "attempt": retry_count,
                        "diff_stat_hash": _cur_stat_hash, "max_retries": max_retries,
                    })
                    verification_results.append({
                        "type": "revert",
                        "passed": False,
                        "diff_stat_hash": _cur_stat_hash,
                        "reason": "worktree 状态重复出现（循环振荡），提前终止",
                    })
                    break
                _diff_stat_hashes.append(_cur_stat_hash)

            # S10 成本控制 L2：子任务累计成本上限（跨重试，防修复循环烧钱）。
            # 每次修复前读取 metering.jsonl 中该子任务累计 cost，超 per_subtask_budget×系数则
            # 停止修复（final fail）。默认关闭（cost_control.enabled=False 不检查）。
            _cc_cfg = _cfg.get("cost_control") or {}
            if _cc_cfg.get("enabled"):
                _meter_path = (_effective_config(config) or {}).get("_metering_path", "")
                if _meter_path and not _metering_available(_meter_path):
                    verify_ok = False
                    _latest_kill_reason[0] = "metering_unavailable"
                    logger.error("成本计量不可用，停止验证修复重试")
                    break
                _budgets = _cc_cfg.get("per_subtask_budget_usd", {}) or {}
                _sub_budget = (_budgets.get(difficulty, _budgets.get("medium", 0.0))
                               if isinstance(_budgets, dict) else _budgets)
                _sub_mult = _cc_cfg.get("subtask_multiplier", 2.5)
                _sub_limit = float(_sub_budget or 0) * _sub_mult
                if _sub_limit > 0 and _meter_path:
                    _sub_cost = _meter_cost_for_sub(_meter_path, sub_id)
                    if _sub_cost >= _sub_limit:
                        verify_ok = False
                        _latest_kill_reason[0] = "over_budget_l2"
                        logger.warning(
                            f"[cost_control L2] 子任务 {sub_id} 累计成本 ${_sub_cost:.4f} "
                            f"≥ 上限 ${_sub_limit:.4f}（{_sub_budget}×{_sub_mult}），停止修复重试")
                        write_censored_event(_meter_path, level="L2", sub_id=sub_id,
                                             spent=_sub_cost, budget=_sub_limit,
                                             reason=f"子任务累计成本 ${_sub_cost:.4f} ≥ 上限 ${_sub_limit:.4f}")
                        break

            # 6. 构建修复 prompt 并执行修复
            if interrupt_event.is_set():
                logger.warning(f"收到 SIGTERM，跳过第 {retry_count + 1} 次修复")
                break
            retry_count += 1
            # retry 时升级模型：优先使用 P0 多级 fallback chain，兼容旧单级配置。
            _sub_diff = subtask.get("difficulty", "medium")
            _fallback_model = _fallback_model_for_retry(
                _cfg, _sub_diff, retry_count, env.get("AGENT_GO_CLAUDE_MODEL", ""))
            if _fallback_model and env.get("AGENT_GO_CLAUDE_MODEL", "") != _fallback_model:
                env["AGENT_GO_CLAUDE_MODEL"] = _fallback_model
                logger.info(f"[model_upgrade] retry={retry_count} difficulty={_sub_diff} → {_fallback_model}")
                log_event(logger, "model_upgrade", {"sub_id": sub_id, "retry": retry_count,
                          "difficulty": difficulty, "model": _fallback_model})
            logger.info(f"验证失败，第 {retry_count}/{max_retries} 次修复重试")
            # S2 可观测性：每次修复重试落结构化事件，供 eval 分析
            log_event(logger, "verify_retry", {
                "sub_id": sub_id, "attempt": retry_count, "max_retries": max_retries,
                "failed_cmds": [c[:100] for c in failed_cmds],
                "exit_codes": [vr.get("exit_code") for vr in verification_results[-len(cmds):]],
                "duration_ms": round(verification_ms),
            })
            # 同时写入 metering.jsonl（统一计量审计），挂靠 role=worker
            _cfg_for_meter = _effective_config(config)
            meter_event(_cfg_for_meter.get("_metering_path", "") if _cfg_for_meter else "", {
                "role": "worker",
                "virtual_model": "agentgo-worker",
                "actual_provider": "verification",
                "actual_model": "verify_retry",
                "event": "verify_retry",
                "sub_id": sub_id,
                "attempt": retry_count,
                "max_retries": max_retries,
                "failed_cmds": [c[:100] for c in failed_cmds],
                "exit_codes": [vr.get("exit_code") for vr in verification_results[-len(cmds):]],
                "duration_ms": round(verification_ms),
                "result": "retry",
                "cost_usd": 0.0,
                "task_id": _cfg_for_meter.get("_task_id", "") if _cfg_for_meter else "",
            })

            # diff --stat 在 commit 前已计算（summary）；commit 后工作区干净，git diff 必为空
            git_diff = summary

            # ── L1 范围合规检查：比对实际改动文件 vs files_hint 预期范围 ──
            scope_violation = _check_scope_compliance(worktree, subtask.get("files_hint", ""))

            # M3 发现的确定性保护：越界改动自动撤销。
            # 场景：hard 任务 agent 可能在 fix 阶段越界改无关文件（如 frontend/），
            # 既浪费 turn 又可能撞 hard_timeout。验证失败触发 retry 时，先撤销
            # out_of_scope 文件的改动（git checkout），让 agent 的修复聚焦在范围内。
            # 仅撤销未提交的越界改动；已 commit 的越界改动保留（commit 是边界，不回退）。
            _oos_files = scope_violation.get("out_of_scope", []) if scope_violation else []
            if _oos_files:
                try:
                    _checkout_result = subprocess.run(
                        ["git", "checkout", "--"] + _oos_files[:20],
                        cwd=str(worktree), capture_output=True, text=True, timeout=15)
                    if _checkout_result.returncode == 0:
                        logger.warning(
                            f"[scope] {sub_id} retry 前撤销 {_oos_files.__len__()} 个越界文件改动: "
                            f"{', '.join(_oos_files[:5])}{'...' if len(_oos_files) > 5 else ''}")
                        log_event(logger, "scope_out_of_scope_reverted", {
                            "sub_id": sub_id, "attempt": retry_count,
                            "files": _oos_files[:20], "task_id": task_id,
                        })
                        # 撤销后重新计算 scope_violation（repair prompt 用更新后的状态）
                        scope_violation = _check_scope_compliance(
                            worktree, subtask.get("files_hint", ""))
                except Exception as _scope_e:
                    logger.debug(f"越界文件撤销失败（非关键）: {_scope_e}")

            # 两阶段审查（改进方向 2）：独立只读审查 subagent——不参与实现、
            # 只做黑盒分析失败根因，消除「实现者盲区」。默认关闭（readonly_review.enabled）。
            # B5 循环智能 b：Reflexion 阈值化——retry_count ≥ threshold（默认 2）才触发，
            # 首次失败先给修复一个机会，避免每次都调独立模型烧钱/延迟（M2.2 ⚠️ 收敛）。
            # 审查意见注入修复 prompt；失败时 fail-open（返回 None，不阻断验证循环）。
            readonly_review = None
            _rr_cfg = _cfg.get("verification", {}).get("readonly_review", {}) or {}
            _rr_threshold = int(_rr_cfg.get("threshold", 2) or 2)
            if _rr_cfg.get("enabled", False):
                if retry_count >= _rr_threshold:
                    readonly_review = _safe_optional_call(
                        ".review_agent", "run_readonly_review", logger,
                        subtask, worktree, verification, failed_cmds, failed_outputs,
                        git_diff, _cfg, logger,
                        metering_path=_cfg_for_meter.get("_metering_path", "") if _cfg_for_meter else "",
                        task_dir=task_dir,
                        fallback=None,
                        label="review_agent.run_readonly_review",
                    )
                    if readonly_review:
                        log_event(logger, "readonly_review", {
                            "sub_id": sub_id, "attempt": retry_count,
                            "root_cause": (readonly_review.get("root_cause") or "")[:120],
                        })
                    # M2.2 有界 Reflexion 持久化：根因分析 + 生效策略写入 verify_state.json，
                    # 供 KnowledgeStore 消费；只影响下次 repair，不改变任务状态。
                    # B5=b 收口：reflexion_triggered=True 标记根因来自阈值化 Reflexion。
                    if task_dir:
                        _persist_verify_state(
                            task_dir, sub_id, verification,
                            retry_count, max_retries,
                            verification_history, verification_results,
                            failure_analysis=readonly_review.get("root_cause", ""),
                            effective_strategy=readonly_review.get("suggestions", ""),
                            reflexion_triggered=True,
                            streak=_wd_streak, tool_history=_wd_tool_history)

            # C4 KnowledgeStore 历史经验注入（可开关，A/B 实验臂；默认关闭）。
            # 从 Problem/deviation/verify_state 提取跨任务失败记忆，fail-open。
            # 每次注入落 knowledge_injected 事件（来源 id 可审计、可淘汰）。
            # KV-cache 稳定快照（knowledge.snapshot 默认开）：首次构建的非空知识块
            # 跨重试冻结复用，逐轮重建会打爆本地模型前缀缓存（C4 前置修订）。
            knowledge_context = None
            if (_cfg.get("knowledge", {}) or {}).get("enabled", False):
                _kn_hint = ""
                if semantic_feedback and not semantic_feedback.get("passed", True):
                    _kn_hint = str(semantic_feedback.get("reason", "") or "")
                if not _kn_hint and failed_cmds:
                    _kn_hint = failed_cmds[0]
                _kn_res = _safe_optional_call(
                    ".knowledge", "resolve_repair_knowledge", logger,
                    subtask, _kn_hint, task_dir, _full_cfg, logger,
                    _knowledge_snapshot,
                    fallback=None, label="knowledge.resolve_repair_knowledge",
                )
                if _kn_res:
                    knowledge_context, _kn_fresh, _knowledge_snapshot = _kn_res
                else:
                    knowledge_context, _kn_fresh = None, False
                if knowledge_context and knowledge_context.get("sources"):
                    log_event(logger, "knowledge_injected", {
                        "sub_id": sub_id, "attempt": retry_count,
                        "sources": knowledge_context["sources"],
                        "snapshot": not _kn_fresh,
                    })

            fix_prompt = _build_repair_prompt(
                task_md, failed_cmds, failed_outputs,
                git_diff, retry_count, max_retries, verification_history,
                semantic_feedback=semantic_feedback,
                scope_violation=scope_violation,
                readonly_review=readonly_review,
                knowledge_context=knowledge_context,
                no_progress_feedback=_wd_feedback)

            # 修复执行带硬超时（verification.retry_timeout，按 difficulty 弹性缩放）：
            # 倍数/封顶/本地模型 ×2 规则统一收口在 backends.dispatch.repair_timeout。
            _difficulty = subtask.get("difficulty", "medium")
            retry_timeout = repair_timeout(_cfg, _difficulty, env)
            logger.info(f"[retry_timeout] difficulty={_difficulty} → timeout={retry_timeout}s")
            # B2：修复执行走 BackendRegistry 分发（与初始执行同一解析策略）。
            # progress=False 保持控制台安静；tag_name="" 由 run_repair 强制——
            # AgentLoop 拿到非空 tag_name 会自行 commit/tag，修复路径必须留空，
            # 让下方 git add/commit/tag 逻辑继续独占完成边界。
            _fix_bctx = _ctx_replace(
                backend_ctx, task_md=fix_prompt, sub_id=f"{subtask['id']}-fix-{retry_count}",
                headless=True, progress=False, tag_name="",
                hard_timeout=retry_timeout)
            # ENT-2 责任注册表批次 2（ADR-017 决策 5）：verify 修复重试 spawn 同步登记。
            # 事件量控制：retry_count 每轮循环恰好自增一次 → 同一 attempt 恰好一条
            # （sub_id 带 #repair-{attempt} 后缀）；同 attempt 内最多一次的 reload/
            # replan 局部重规划修复共享本条登记的责任头，不单独登记。权限依据 =
            # 验证命令白名单（utils._is_safe_verification_command，只引用不复述），
            # 责任链终点 = 失败审查例外点。backend 与 run_repair 内部同一解析器
            # （resolve_backend_name 纯函数）保持一致。fail-open：登记失败仅
            # warning（log_registry_event 内），不阻断修复执行。
            _repair_backend = resolve_backend_name(
                _fix_bctx.config,
                {"agent_type": _fix_bctx.agent_type, "difficulty": _fix_bctx.difficulty},
                _fix_bctx.headless, _is_simple)
            log_registry_event(logger, task_dir, build_registry_entry(
                task_id=task_id, subtask_id=f"{sub_id}#repair-{retry_count}",
                initiator=str(_full_cfg.get("_initiator") or "cli"),
                domain=task_id,
                permission_ref="verify:allowlist",
                escalation_path="failure_review",
                backend=_repair_backend, model=_fix_bctx.routed_model or "",
            ))
            emit_event(str(task_dir), "retry", sub_id=subtask["id"],
                       attempt=retry_count + 1, max_retries=max_retries, kind="fix",
                       reason="verification_failed")
            _fix_result = run_repair(_fix_bctx, _is_simple)
            emit_event(str(task_dir), "model_attempt", sub_id=subtask["id"],
                       attempt=retry_count + 1, backend=_fix_result.sandbox_type,
                       model=_fix_bctx.routed_model or "",
                       returncode=_fix_result.returncode,
                       kill_reason=getattr(_fix_result, "kill_reason", None) or "",
                       elapsed_sec=round(getattr(_fix_result, "backend_time", 0.0), 2))
            _harvest_and_store(task_dir, subtask["id"], _fix_bctx, _fix_result,
                               _fix_result.sandbox_type, logger, attempt=retry_count + 1)
            # S12-P0 G1：捕获 fix 重试的 kill_reason（修复超时等）
            # 仅接受真实字符串值（防御 MagicMock 等测试替身对象）
            _fix_kr = getattr(_fix_result, "kill_reason", None)
            if isinstance(_fix_kr, str) and _fix_kr:
                _latest_kill_reason[0] = _fix_kr

            # git add + commit + tag
            # 2026-08-12 改进：fix 重试中 agent 判定"无需改动"时，git commit 报
            # "nothing to commit"（rc=1）是合法状态，不应视为提交失败硬停重试。
            # 场景：语义评估是唯一失败原因且 agent 认为实现已正确（如本地模型
            # 按常识重写映射被 evaluator 质疑）——此时无改动是合理结论，应允许
            # 回到验证循环重新验证，而非误判"Git 提交失败"。
            # spec-to-test 护栏①（ADR-012）：修复提交前恢复冻结版，避免把测试改动带进历史
            if _acceptance_manifest and _spec_test:
                try:
                    _spec_test.restore_for_verify(worktree, task_dir, config, logger)
                except Exception as _acc_fx_err:  # noqa: BLE001 - fail-open
                    logger.debug(f"[spec_test] 修复提交前恢复跳过: {_acc_fx_err}")
            fix_add = subprocess.run(["git", "add", "-A"], cwd=str(worktree), capture_output=True)
            fix_commit = subprocess.run(["git", "commit", "-m",
                                         f"{subtask['id']} (fix-{retry_count}): 验证修复"],
                                        cwd=str(worktree), capture_output=True) if fix_add.returncode == 0 else None
            # "nothing to commit" 检测：无改动是合法状态（agent 判定无需修复）
            _nothing_to_commit = (
                fix_commit is not None and fix_commit.returncode != 0
                and "nothing to commit" in (fix_commit.stderr or "")
            )
            if fix_add.returncode != 0 or fix_commit is None:
                # add 失败 / 无 commit 对象：真错误，硬停
                git_ok = False
                verify_ok = False
                logger.warning("验证修复后的 Git add/commit 失败，停止重试")
                break
            if _nothing_to_commit:
                # 无改动 → 仍打 tag（指向当前 HEAD，保证下游 merge 有合法引用），
                # 然后回到验证循环顶部重新验证（retry_count 已递增）。
                fix_tag = subprocess.run(["git", "tag", "-f", tag_name, "HEAD"],
                                         cwd=str(worktree), capture_output=True)
                if fix_tag.returncode != 0:
                    git_ok = False
                    verify_ok = False
                    logger.warning("验证修复后 tag 失败，停止重试")
                    break
                logger.info(
                    f"[fix] {sub_id} fix-{retry_count} 无改动（nothing to commit，"
                    f"agent 判定无需修复），tag 指向 HEAD 并重新验证")
            else:
                fix_tag = subprocess.run(["git", "tag", "-f", tag_name],
                                         cwd=str(worktree), capture_output=True) \
                    if fix_commit.returncode == 0 else None
                if fix_tag is None or fix_tag.returncode != 0:
                    git_ok = False
                    verify_ok = False
                    logger.warning("验证修复后的 Git 提交/tag 失败，停止重试")
                    break

            # 记录历史
            failed_summary = "; ".join(f"{cmd[:60]}" for cmd in failed_cmds)
            verification_history.append({
                "attempt": retry_count,
                "failed_cmds": failed_cmds,
                "failure_summary": failed_summary,
                "fix_summary": "已执行修复并重新验证",
            })

            # 重置语义反馈，下次重新评估
            semantic_feedback = None

        # 更新 summary（如有修复）
        if retry_count > 0 and has_changes:
            diff2 = subprocess.run(
                ["git", "diff", "--stat", f"HEAD~{retry_count}"],
                cwd=str(worktree), capture_output=True, text=True)
            if diff2.stdout.strip():
                summary = diff2.stdout.strip()
            # fix 重试后重新采集变更统计，反映修复合计的变更
            metrics_changes = collect_change_stats(worktree)

    # 构建验证状态摘要
    verification_state = {
        "attempts": retry_count + 1,
        "max_retries": max_retries,
        "final_pass": verify_ok,
        "history": verification_history,
    }

    # M5: 评估验证质量（区分确定性测试 vs 启发式检查）
    verification_confidence = _assess_verification_confidence(verification, has_changes)

    # C3 局部重规划可审计记录（PRD F-VERIFY-6）：replan_triggered / replan_succeeded
    _replan_record = None
    if _replan_state["triggered"]:
        _replan_record = {
            "replan_triggered": True,
            "replan_reason": _replan_state["reason"],
            "replan_steps": _replan_state["steps"],
            "replan_executed": _replan_state["executed"],
            "replan_status": _replan_state["status"],
            # 只有真正执行过才判定 succeeded；仅建议未执行为 None（等待人工）
            "replan_succeeded": (bool(verify_ok) if _replan_state["executed"] else None),
            # 预算继承：复用父任务 sub_id 计量，未新增预算条目
            "replan_budget_inherited": True,
            # AG-3：确定性决策层的 EscalationDecision（契约输出，可审计）
            "escalation_decision": _replan_state.get("decision"),
        }
        log_event(logger, "replan_result", {
            "sub_id": sub_id, "reason": _replan_state["reason"],
            "executed": _replan_state["executed"],
            "succeeded": _replan_record["replan_succeeded"],
            "status": _replan_state["status"],
        })

    return {
        "has_changes": has_changes,
        "summary": summary,
        "metrics_changes": metrics_changes,
        "git_commit_ms": git_commit_ms,
        "verification_ms": verification_ms,
        "verification": verification,
        "verify_ok": verify_ok,
        "git_ok": git_ok,
        "commit_hash": commit_hash,
        "retry_count": retry_count,
        "verification_results": verification_results,
        "verification_confidence": verification_confidence,
        "verification_state": verification_state,
        # S12-P0 G1：子任务级 kill_reason（运行时 kill 分类，供度量侧归因）
        "kill_reason": _latest_kill_reason[0] or ("none" if verify_ok else None),
        # C3 局部重规划记录（F-VERIFY-6；未触发为 None）
        "replan": _replan_record,
    }




def _extract_files_changed(summary: str) -> list[str]:
    """从 diff summary 中提取修改的文件列表（正则，零 LLM 成本）。

    summary 格式例：'src/blog/views.py | 33 +++++++++++\n src/blog/models.py | 7 +++++++'
    返回：['src/blog/views.py', 'src/blog/models.py']
    """
    if not summary:
        return []
    files: list[str] = []
    for line in summary.split("\n"):
        line = line.strip()
        if not line:
            continue
        m = re.match(r'^(\S+?)\s+\|', line)
        if m:
            fpath = m.group(1).strip()
            if fpath and not fpath.startswith("("):
                files.append(fpath)
    return files


def _build_task_base_md(config=None) -> str:
    """构建 TASK_BASE.md —— 所有子任务共享的执行要求基座。

    写入一次到 task_dir / "TASK_BASE.md"，各子任务 TASK.md 引用之，
    避免 N 份重复的通用执行要求造成 token 线性膨胀。

    返回 Markdown 字符串。
    """
    cfg = config or {}
    parts: list[str] = [
        "# 通用执行要求（所有子任务共享）",
        "",
        "以下要求适用于本任务的每一个子任务：",
        "",
        "- 在此隔离 worktree 中完成修改",
        "- 变更保留在此目录",
        "- **你必须生成实际的代码变更。仅分析/阅读代码而不做修改将被视为任务失败。**",
        "- **不要仅输出想法或计划 — 直接修改代码文件。**",
        "- **不要自行 git commit** — 修改文件后保留为未提交状态，编排层会在验证通过后统一提交（commit 是完成边界）。你只需确保验证通过。",
        "- 如验证失败，请修复问题后重新验证，直到通过",
    ]

    # 产物输出约定（条件注入，与 _build_task_md 保持一致）
    if cfg.get("artifact_dir"):
        from .artifacts import ARTIFACT_DIR_NAME
        parts.extend([
            "",
            "## 产物输出",
            f"如需生成文档/表格/演示文稿等非代码交付物，写入 `{ARTIFACT_DIR_NAME}/` 目录。",
            "该目录下的文件将在任务完成后导出到指定位置（--artifact-dir），不会随 worktree 清理丢失。",
        ])

    return "\n".join(parts) + "\n"


def _generate_context(subtask, task_dir, sub_id, logger, headless, result, verify_ok, summary, verification, retry_count=0, verification_state=None):
    """Generate shared context file for downstream subtasks. Writes to context.md.

    改进 D：上下文增强——包含修改文件列表，减少下游信息盲区（Telephone Game）。
    """
    ctx_parts = [
        f"### {sub_id}: {subtask['title']}",
        f"- 状态: {'✅ 通过' if verify_ok else '❌ 需关注'}",
        f"- 变更摘要: {summary}",
    ]
    # ── 改进 D：修改文件列表提取（正则，零 LLM 成本）──
    files_changed = _extract_files_changed(summary)
    if files_changed:
        ctx_parts.append(f"- 修改的文件: {', '.join(files_changed)}")
    if retry_count > 0:
        attempts = (verification_state or {}).get("attempts", retry_count + 1)
        ctx_parts.append(f"- 修复重试: {retry_count}/{max(0, attempts - 1)} 次")
    if verification:
        ctx_parts.append(f"- 验证: `{verification}` — {'✅' if verify_ok else '❌'}")
    if subtask.get("risks"):
        ctx_parts.append(f"- 风险: {'; '.join(subtask['risks'])}")
    # 尝试从 Claude 输出中提取关键决策
    if headless and hasattr(result, 'stdout') and result.stdout:
        decisions = re.findall(r'(?:决策|选择|采用|改[用为]|降级|fallback)\S*[：:]\s*(.+)',
                               result.stdout, re.IGNORECASE)
        if decisions:
            ctx_parts.append(f"- 关键决策: {'; '.join(decisions[:3])}")
    ctx_parts.append("")
    # 写入独立上下文文件（仅被直接下游子任务读取）
    ctx_file = task_dir / sub_id / "context.md"
    ctx_file.write_text("\n".join(ctx_parts) + "\n", encoding="utf-8")
    line_count = len("\n".join(ctx_parts).splitlines())
    logger.info(f"上下文已写入: {line_count} 行（含 {len(files_changed)} 个修改文件）")


def _is_simple_task(subtask: dict) -> bool:
    """判断子任务是否适合直接 API 执行（vs claude -p）。

    判定策略：
    1. architect/reviewer agent_type → 复杂（探索性任务）
    2. 关键词检测（仅保留高频误伤低的词）
    3. files_hint 通配符过多 → 涉及文件多 → 复杂
    4. 上游依赖 > 2 → 复杂
    """
    # 1. Agent type
    agent_type = subtask.get("agent_type", "developer")
    if agent_type in ("architect", "reviewer"):
        return False

    # 2. 关键词检测（谨慎选择，避免误伤）
    desc = ((subtask.get("description", "") or "") + " " +
            (subtask.get("agent_prompt", "") or "")).lower()
    exploration_keywords = [
        "探索", "调研", "重构", "迁移",
        "refactor", "migrate", "explore",
    ]
    for kw in exploration_keywords:
        if kw in desc:
            return False

    # 3. files_hint 包含大量通配符 → 涉及文件多
    files_hint = subtask.get("files_hint", "") or ""
    if files_hint.count("**") > 1:
        return False

    # 4. 依赖过多
    depends = subtask.get("depends_on", [])
    if len(depends) > 2:
        return False

    return True


def run_subtask(task_id, subtask, repo, task_dir, logger, upstream_worktrees=None, headless=False, issue_ref="", active_pids=None, active_pids_lock=None, metering_path="", config=None, interrupt_event=None):
    sub_id = subtask["id"]
    sub_dir = task_dir / sub_id
    sub_dir.mkdir(parents=True, exist_ok=True)
    interrupt_event = interrupt_event or threading.Event()

    logger.info(f"─── {sub_id} START: {subtask['title']} ───")
    log_event(logger, "subtask_start", {"id": sub_id, "title": subtask["title"],
                "depends_on": subtask.get("depends_on", []), "headless": headless, "issue": issue_ref})
    # ADR-010 阶段 3 三层关联：平台事件带 join 键（确定性 key，与 worker 请求头
    # X-Claude-Code-Session-Id / metering.session_key / 代理台账 key8 同一身份）。
    from . import diag as _diag
    _sess_key = _diag.session_key(task_id, sub_id)
    emit_event(str(task_dir), "subtask_start", sub_id=sub_id, title=subtask["title"],
               difficulty=subtask.get("difficulty", ""),
               depends_on=subtask.get("depends_on", []),
               session_key=_sess_key)

    clone_start = time.time()

    # 1. Create worktree
    worktree, worktree_create_ms = _create_worktree(task_id, sub_id, repo, task_dir, logger)
    console.emit("subtask_activity", {"sub_id": sub_id, "activity": "Creating worktree"})

    # 2. Upstream merge (artifact passing)
    merge_conflicts = {}
    merge_results = []
    merge_upstream_ms = 0
    if upstream_worktrees:
        for up_id, up_path in upstream_worktrees.items():
            if up_path.exists():
                upstream_tag = f"{task_id}/{up_id}"
                logger.info(f"产物传递 (git merge): {up_id} → {sub_id} (tag={upstream_tag})")
                m_start = time.time()
                _git_merge_upstream(up_path, worktree, upstream_tag, logger, headless=headless)
                merge_upstream_ms += (time.time() - m_start) * 1000
                # 检测上游 merge 是否产生冲突
                conflict_file = worktree / ".MERGE_CONFLICT"
                has_conflict = conflict_file.exists()
                if has_conflict:
                    merge_conflicts[up_id] = conflict_file.read_text(encoding="utf-8")
                    conflict_file.unlink()
                merge_results.append(collect_merge_result(up_id, not has_conflict,
                    merge_conflicts.get(up_id, "").split("\n") if has_conflict else None))
    console.emit("subtask_activity", {"sub_id": sub_id, "activity": "Merging upstream"})
    clone_time = time.time() - clone_start

    # spec-to-test 护栏①（ADR-012）：冻结验收测试先于 worker 启动注入并先行提交进 base
    # （worker 只读契约；必须先于 pre_work_head 捕获，使冻结件不属于本子任务 diff）
    _acceptance_injection = {}
    try:
        from . import spec_test as _spec_test_rt
        _acc_manifest_rt = _spec_test_rt.runtime_manifest(task_dir, config)
        if _acc_manifest_rt:
            _acceptance_injection = _spec_test_rt.inject_into_worktree(
                worktree, _acc_manifest_rt, task_dir, logger, config)
            if _acceptance_injection.get("injected"):
                logger.info(
                    f"[spec_test] 冻结验收测试先于 worker 注入完成: "
                    f"{len(_acceptance_injection['injected'])} 文件（commit={_acceptance_injection.get('commit', '')[:12]}）")
            elif _acceptance_injection.get("error"):
                logger.warning(f"[spec_test] 注入未完成（该子任务无冻结 oracle）: {_acceptance_injection['error']}")
    except Exception as _acc_inj_err:  # noqa: BLE001 - fail-open
        logger.warning(f"[spec_test] 注入异常（降级为无冻结 oracle）: {_acc_inj_err}")

    # ISSUE-51：记录上游 merge 完成后、claude 启动前的 HEAD 作为语义评估 diff 的 base。
    # 任务级 base_commit 会把上游子任务 merge 进来的改动算进当前子任务的累积 diff，
    # judge 会拿上游改动误判当前子任务的文件约束（「不得修改 X」）违规。
    # 首个子任务（无上游）时 pre_work_head == 任务 base_commit，口径不变。
    pre_work_head = ""
    try:
        _pwh = subprocess.run(["git", "rev-parse", "HEAD"],
                              cwd=str(worktree), capture_output=True, text=True)
        if _pwh.returncode == 0:
            pre_work_head = _pwh.stdout.strip()
    except Exception as _pwh_err:
        logger.debug(f"[eval-base] pre_work_head 捕获失败（回退任务级 base_commit）: {_pwh_err}")

    # P4-2: 检查点快照 — 在 Claude 执行前保存 worktree 文件快照
    # （catch 所有异常，不影响主线流程）
    try:
        from .checkpoint import take_snapshot as _take_snapshot
        _take_snapshot(task_dir, sub_id, worktree, subtask.get("files_hint", ""))
    except Exception as _cp_err:
        logger.warning(f"[checkpoint] snapshot 失败（非关键）: {sub_id}: {_cp_err}")

    # 3. Build TASK.md
    # ── 改进 D：TASK_BASE.md 共享基座（写入一次，所有子任务引用，避免 N 份重复）──
    # 注意：不复制进 worktree——共享基座若进入子任务 git 变更范围，会污染验证 diff
    # （claude 会把它当越界产物处理，且首次验证 git diff 显示基座文件而非实际变更）。
    # 由 _build_task_md 用绝对路径引用 task_dir/TASK_BASE.md。
    base_md_path = task_dir / "TASK_BASE.md"
    if not base_md_path.exists():
        base_md_path.write_text(_build_task_base_md(config), encoding="utf-8")
        logger.info("TASK_BASE.md 共享基座已写入")
    # Skill 注入模式决策（见 docs/design/skill-injection-strategy.md）：
    # - claude worker（claude -p / headless / greywall）→ "guide"：只给 name + 绝对路径，
    #   让 claude 自主读取 ~/.claude/skills/<name>/SKILL.md（claude 原生 skill 机制，语义判断更强）。
    # - agent_loop（无 claude 机制）→ "full"：编排层必须注入完整 body。
    _ag_loop_enabled = _effective_config(config).get("agent_loop", {}).get("enabled", False)
    _is_simple = _is_simple_task(subtask)
    _skill_inject_mode = "full" if (_ag_loop_enabled and _is_simple and headless) else "guide"
    task_md, verification, skill_names, unresolved_skills = _build_task_md(
        subtask, repo, task_dir, worktree, logger, headless,
        merge_conflicts=merge_conflicts, config=config,
        skill_inject_mode=_skill_inject_mode,
    )

    # Write TASK.md to disk
    (sub_dir / "TASK.md").write_text(task_md, encoding="utf-8")
    console.emit("subtask_activity", {"sub_id": sub_id, "activity": "TASK.md ready"})

    # Save original verification before path rewriting (for context.md)
    original_verification = verification
    # Rewrite verification command paths
    if verification and str(repo) in verification:
        verification = re.sub(
            rf'{_BOUNDARY_BEFORE}{re.escape(str(repo))}{_BOUNDARY_AFTER}',
            str(worktree),
            verification
        )

    console.print(f"\n🚀 {sub_id}: {subtask['title']}")
    console.emit("subtask_start", {
        "sub_id": sub_id,
        "title": subtask["title"],
        "depends_on": subtask.get("depends_on", []),
        "files_hint": subtask.get("files_hint", ""),
    })
    # Phase 2: Stop Hook 注入（goal.enable_goal_hook，默认关；--goal-hook 开启）
    if verification and _effective_config(config).get("goal", {}).get("enable_goal_hook", False):
        # 解耦：动态 import + try/except——Stop Hook 是可选增强，加载失败不中断。
        try:
            from .goal_injector import GoalInjector
            _vcmds = [verification] if isinstance(verification, str) else verification
            GoalInjector.inject(worktree, _vcmds)
        except Exception as _hook_err:
            logger.warning(f"GoalInjector Stop Hook 注入失败，跳过（不中断任务）: {_hook_err}")

    env = os.environ.copy()
    loaded_skill_names = [sn for sn in skill_names if sn not in unresolved_skills]
    env.update({"AGENT_GO_TASK_ID": task_id, "AGENT_GO_SUBTASK_ID": sub_id, "AGENT_GO_WORKTREE": str(worktree), "AGENT_GO_SKILLS": ",".join(loaded_skill_names)})
    # Phase 1 配套：把计量路径经 env 传给 worker 执行（_run_headless），让它记录 Claude 执行成本。
    # 注意：_metering_path 是 cmd_run/cmd_resume 运行时注入 config 的，磁盘上的
    # config.json 没有此键，必须用参数传入，不能 load_config() 重读。
    if metering_path:
        env["AGENT_GO_METERING_PATH"] = str(metering_path)
    # 运行时 config 的 goal 设置经 env 传给 subtask.py 的 watchdog（CLI --no-goal 等覆盖才能生效）
    if config:
        goal_cfg = config.get("goal", {})
        env["AGENT_GO_GOAL_ENABLED"] = "1" if goal_cfg.get("enabled", True) else "0"
        env["AGENT_GO_GOAL_MAX_TURNS"] = str(goal_cfg.get("max_turns", 20))
        env["AGENT_GO_GOAL_TIMEOUT"] = str(goal_cfg.get("timeout_seconds", 600))
        # B（2026-08-23）：验证命令文本（path 已重写）传给 watchdog 做「验证轮」判定，
        # 使 goal turn 只在 Bash 执行验证命令时计数，而非所有工具调用。
        if verification:
            _vhint = verification if isinstance(verification, str) else " && ".join(str(v) for v in verification)
            env["AGENT_GO_VERIFY_HINT"] = _vhint[:200]

        # 关键修复（用户需求）：把 plan_api 的 API 信息通过环境变量传给 claude 子进程。
        # 这样配置 plan_api=deepseek 后，claude -p 会用 deepseek 的 base_url + api_key（只要该端点是 Anthropic 兼容的，如 kimi-coding / 自建网关）。
        # 注意：deepseek 官方 API 是 OpenAI 格式，与 Anthropic 不兼容，无法通过此方式直接使用；
        #       但支持任意 ${VAR} 占位符（resolve_env_value 做 env 变量展开）。
        #       另外可用 worker_base_url 单独指定 worker 的 ANTHROPIC_BASE_URL（proxy/网关场景必用）。
        _plan_api = config.get("plan_api", {})
        _base_url = _resolve_env_value(_plan_api.get("base_url", ""))
        _api_key = _resolve_env_value(_plan_api.get("api_key", ""))
        if _api_key:
            env["ANTHROPIC_API_KEY"] = _api_key
        # worker_base_url：显式设置时传给 ANTHROPIC_BASE_URL（Claude Code 追加 /v1/messages）。
        # 仅适用于 Anthropic 兼容的 proxy/网关（如 LiteLLM）。空值 = 不覆盖，Claude Code 用默认
        # Anthropic API endpoint（api.anthropic.com），与 DeepSeek 原生 API 无关。
        _worker_url = _resolve_env_value(_plan_api.get("worker_base_url", ""))
        if _worker_url:
            env["ANTHROPIC_BASE_URL"] = _worker_url
        # Worker max_tokens 透传到 claude -p 子进程（Claude Code 用 CLAUDE_CODE_MAX_OUTPUT_TOKENS）
        # opus-4-7 上限 128K，256K 会被 API 自动截断
        _worker_max_tokens = _plan_api.get("worker_max_tokens", "")
        if _worker_max_tokens:
            env["AGENT_GO_MAX_TOKENS"] = str(_worker_max_tokens)
        # local_models：经过 proxy 路由到本地模型（cost=0）的模型名列表
        _local_models = _plan_api.get("local_models", [])
        if _local_models:
            env["AGENT_GO_LOCAL_MODELS"] = ",".join(str(m) for m in _local_models)

    # 4. Agent type configuration
    agent_type_name = subtask.get("agent_type", "developer")
    agent = load_agent_type(agent_type_name, repo)
    if agent:
        # 工具/权限最小化（改进方向 3）：subtask 级声明可覆盖 agent 默认配置。
        # 支持字段：allowed_tools（工具白名单，如 ["Read","Grep","Glob"] 只读审查）
        #          permission_mode（bypassPermissions/acceptEdits/default）。
        # planner/角色映射可借此做权限隔离（对应 opencode Explore deny-edit 能力）。
        _sub_allowed = subtask.get("allowed_tools")
        _sub_perm = subtask.get("permission_mode")
        if _sub_allowed is not None or _sub_perm:
            _cc = dict(agent.claude_config or {})
            if _sub_allowed is not None:
                _cc["allowed_tools"] = list(_sub_allowed)
                logger.info(f"[permission] {sub_id} 工具白名单覆盖: {', '.join(_cc['allowed_tools'])}")
            if _sub_perm:
                _cc["permission_mode"] = _sub_perm
                logger.info(f"[permission] {sub_id} 权限模式覆盖: {_sub_perm}")
            agent.claude_config = _cc
        env.update(get_agent_env(agent))
        logger.info(f"Agent: {agent.type_name}")
    else:
        from .agents import list_agent_types
        available = [a["type"] for a in list_agent_types()]
        logger.warning(f"Agent 类型 \"{agent_type_name}\" 未注册，降级为 developer。可用: {available}")

    # S4 复杂度双通道：按 difficulty 路由 claude 模型（空值 = CLI 默认模型）
    # S12-P1 G4 + S12-P2：budget_mode=degrade 时，剩余子任务按对称降级表
    # worker_models_degrades（config）降档模型（如 hard→medium），并标 degraded=True，
    # 让最终验收人知道这部分由便宜模型产出。
    difficulty = subtask.get("difficulty", "medium")
    if difficulty not in ("easy", "medium", "hard"):
        difficulty = "medium"
    worker_models = _effective_config(config).get("worker_models", {})
    routed_model = worker_models.get(difficulty, "")

    # 异构模型路由（认知模式）：explore/implement/review → 独立模型。
    # 认知模式来源：subtask.cognitive_mode（planner 可标注）优先，
    # 否则按 agent_type 推断（architect→explore, reviewer→review, 其余→implement）。
    # 优先级最高：配置了 cognitive 映射则覆盖 task_type / difficulty 路由（实现者用强模型、
    # 探索用便宜模型、审查用独立模型），未配置回退既有逻辑。
    _cognitive_mode = _infer_cognitive_mode(subtask)
    _cog_models = _effective_config(config).get("worker_models_by_cognitive", {}) or {}
    _cog_model = _cog_models.get(_cognitive_mode, "") if isinstance(_cog_models, dict) else ""
    if _cog_model:
        routed_model = _cog_model
        logger.info(f"[cognitive] {sub_id} cognitive_mode={_cognitive_mode} → model={_cog_model}（覆盖 task_type/difficulty 路由）")
        log_event(logger, "model_routing", {"sub_id": sub_id, "cognitive_mode": _cognitive_mode,
                                             "difficulty": difficulty, "model": routed_model})
    env["AGENT_GO_COGNITIVE_MODE"] = _cognitive_mode
    # CR-G3：task_type 路由（优先于 difficulty）。task_type 由 Spec `task_type:` 字段或
    # role_skill_map 关键词检测得出（plan_to_subtasks 写入子任务）；配了
    # worker_models_by_type[type] 则覆盖难度路由，未配回退难度（degrade/fallback 仍在其后生效）。
    _task_type = subtask.get("task_type")
    if _task_type:
        _by_type = _effective_config(config).get("worker_models_by_type", {}) or {}
        _type_model = _by_type.get(_task_type, "")
        if _type_model:
            routed_model = _type_model
            logger.info(f"[G3] {sub_id} task_type={_task_type} → model={_type_model}（覆盖 difficulty={difficulty}）")
    env["AGENT_GO_DIFFICULTY"] = difficulty
    _is_degraded = bool(config and config.get("_degraded"))
    if _is_degraded:
        _degrades_cfg = _effective_config(config).get("worker_models_degrades", {}) or {}
        # 兼容旧式数组降档链（worker_models_degrades 未配置时回退到 builtin）
        if _degrades_cfg and isinstance(_degrades_cfg, dict):
            _deg_target = _degrades_cfg.get(difficulty, "")
        else:
            _downgrade_chain = ["hard", "medium", "easy", ""]
            try:
                _di = _downgrade_chain.index(difficulty)
            except ValueError:
                _di = 1
            _deg_target = _downgrade_chain[_di + 1] if _di < len(_downgrade_chain) - 1 else ""
        _deg_model = worker_models.get(_deg_target, "") if _deg_target else ""
        if _deg_model:
            routed_model = _deg_model
            logger.warning(f"[degrade] {sub_id} difficulty={difficulty} → 降档模型 {_deg_target}={_deg_model}")
    if routed_model:
        env["AGENT_GO_CLAUDE_MODEL"] = routed_model
        logger.info(f"[S4] {sub_id} difficulty={difficulty} → model={routed_model}")
        log_event(logger, "model_routing", {"sub_id": sub_id, "difficulty": difficulty,
                                             "task_type": _task_type, "model": routed_model})
    # worker_backends：按模型名映射 ANTHROPIC_BASE_URL（覆盖 worker_base_url 的统一值）
    # DEPRECATED（模型实体三层设计 P2）：worker_backends 是③部署拓扑放错层（与代理路由
    # 重复，漂移源）。推荐收敛为单值 worker_base_url，模型→后端细粒度路由留代理侧。
    # 本块保留兼容（有 worker_backends 优先，无则 worker_base_url fallback），首次使用
    # 时 warning 提示迁移；新配置请只用 worker_base_url。
    global _WORKER_BACKENDS_DEPRECATED_WARNED
    _worker_backends = _effective_config(config).get("worker_backends", {})
    _backend_url = ""
    if routed_model and _worker_backends and routed_model in _worker_backends:
        _backend_url = _resolve_env_value(_worker_backends[routed_model])
        if _backend_url:
            env["ANTHROPIC_BASE_URL"] = _backend_url
            logger.info(f"[worker_backend] {routed_model} → {_backend_url}")
            if not _WORKER_BACKENDS_DEPRECATED_WARNED:
                _WORKER_BACKENDS_DEPRECATED_WARNED = True
                logger.warning(
                    "[deprecated] worker_backends 已废弃（部署拓扑放错层，与代理路由重复）。"
                    "建议收敛为单值 worker_base_url，模型→后端路由留代理侧。"
                )
    # 本地后端检测：worker_backends / worker_base_url 指向本机（127.0.0.1/localhost）
    # 时，标记为本地模型（成本清零），并把真实后端模型名透传给 subtask
    # （claude 会把 claude-haiku-4-5 等路由名硬编码映射成 deepseek-v4-flash
    # 之类的内部名，无法反映真实本地后端）。
    # 真实模型名解析优先级：
    #   1. 探测本地代理 /status（支持模型热切换，如 SIGHUP 后从
    #      Qwen3.6-27B-4bit 切到别的模型也能自动识别）
    #   2. local_model_names 静态映射（routed_model → 真实名）
    #   3. 回退 routed_model 本身
    _plan_api_cfg = config.get("plan_api", {}) if config else {}
    _worker_url_src = _backend_url or _resolve_env_value(_plan_api_cfg.get("worker_base_url", ""))
    _is_local_url = bool(_worker_url_src) and re.search(r"(127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])", _worker_url_src)
    if _is_local_url:
        # S12 本地判定加固：URL 指向本机 ≠ 一定走本地模型——4000 代理可能实际转发到云
        # （如 glm-4.7）。做一次轻量探测调用验证响应 model：
        #   响应 == /status 声明本地模型 → 真本地（AGENT_GO_IS_LOCAL=1，成本清零）
        #   响应是云模型             → 实际走云（不清零，按实际模型计价）
        #   探测失败                 → 保守不清零（宁多算不乱清）
        _really_local, _actual_model = _verify_local_backend(_worker_url_src, routed_model=routed_model)
        # R8 路由归因透传到 worker metering（命中缓存，无重复探测）：
        # route_target/route_reason 注入 env，subtask meter_event 记录真实路由决策
        _rt, _ra, _rr = _probe_route_attribution(_worker_url_src, routed_model)
        if _rt:
            env["AGENT_GO_ROUTE_TARGET"] = _rt
            env["AGENT_GO_ROUTE_REASON"] = _rr or ""
        # C1 会话头（R14 key 契约）：worker 经 ANTHROPIC_CUSTOM_HEADERS 让 claude CLI
        # 把 X-Claude-Code-Session-Id 带给本地代理；不发头时代理按 md5(ip:ua:date)
        # 按天合并会话，台账/档案全被污染。key 同时透传给 subtask metering。
        _session_key = diag.session_key(task_id, sub_id)
        env["AGENT_GO_SESSION_KEY"] = _session_key
        _custom_header = f"{diag.SESSION_HEADER}: {_session_key}"
        if env.get("ANTHROPIC_CUSTOM_HEADERS"):
            env["ANTHROPIC_CUSTOM_HEADERS"] = env["ANTHROPIC_CUSTOM_HEADERS"].rstrip("\n") + "\n" + _custom_header
        else:
            env["ANTHROPIC_CUSTOM_HEADERS"] = _custom_header
        if _really_local:
            env["AGENT_GO_IS_LOCAL"] = "1"
            _local_model_name = _actual_model or _probe_local_model(_worker_url_src)
            if not _local_model_name:
                _local_names_cfg = _effective_config(config).get("local_model_names", {})
                if isinstance(_local_names_cfg, dict) and routed_model in _local_names_cfg:
                    _local_model_name = str(_local_names_cfg[routed_model])
            if not _local_model_name:
                _local_model_name = routed_model
            if _local_model_name:
                env["AGENT_GO_LOCAL_MODEL"] = _local_model_name
            logger.info(f"[worker_local] {routed_model} → 本地后端 {_worker_url_src} (model={_local_model_name})")
        else:
            # 实际走云：不强设 AGENT_GO_IS_LOCAL，按响应模型计价（若可解析）
            env.pop("AGENT_GO_IS_LOCAL", None)
            if _actual_model:
                # 透传实际响应模型给 subtask 成本重算（覆盖 claude 报告价）
                env["AGENT_GO_ACTUAL_MODEL"] = _actual_model
            logger.warning(
                f"[worker_local] {routed_model} → {_worker_url_src} 验证为云后端"
                f"(响应 model={_actual_model or '未知'})，成本按实际模型计价（不清零）")

    # 5. Run Claude（含混合策略分支：简单任务 → 直接 API）
    # 首跑硬超时（verification.run_timeout × 难度系数）：父进程存活但子进程失控时的兜底。
    # 与 stuck 检测（事件/文件/CPU 全静默）互补——即使持续活动但永不完成（如死循环），
    # 到点即 kill，kill_reason=hard_timeout。0=禁用。
    _initial_timeout = 0
    _run_tcfg = _effective_config(config).get("verification", {}) or {}
    _run_base = _run_tcfg.get("run_timeout", 0) or 0
    if _run_base > 0:
        _run_mult = {"easy": 1, "medium": 1.5, "hard": 2.5}.get(difficulty, 1.5)
        _initial_timeout = min(int(_run_base * _run_mult), 7200)
        # 本地模型超时放宽（2026-08-12 改进 2）：本地推理（mlx/Qwen 等）单请求可达
        # ~23s，云端基准的 run_timeout 会误杀。env AGENT_GO_IS_LOCAL=1 时自动 ×2。
        if env.get("AGENT_GO_IS_LOCAL", "") == "1":
            _initial_timeout = min(_initial_timeout * 2, 14400)
            logger.info(f"[run_timeout] 本地模型检测，超时放宽 ×2 → {_initial_timeout}s")
        logger.info(f"[run_timeout] {sub_id} difficulty={difficulty} base={_run_base}s mult={_run_mult} → timeout={_initial_timeout}s")
    _is_simple = _is_simple_task(subtask)
    # C4 轮级看门狗：claude 执行期间轮询代理台账检测重复轮（检测+上报，不杀进程）
    _wd_stop, _wd_state = _start_diag_watchdog(config, env, task_id, sub_id, logger)

    # B1：通过 BackendRegistry 分发到具体 Worker Backend。
    _eff_cfg = _effective_config(config)
    # FR-A21 限定版（ADR-027 D6）：来源为 Orca 的运行，claude CLI 的 worker 带上强制本地路由头
    _apply_orca_route_header(env, task_dir,
                             resolve_backend_name(_eff_cfg, subtask, headless, _is_simple))
    _backend_ctx = BackendContext(
        task_md=task_md,
        worktree=worktree,
        env=_backend_env(env, worktree),
        headless=headless,
        agent=agent,
        agent_type=subtask.get("agent_type", "developer"),
        sub_id=sub_id,
        task_id=task_id,
        tag_name=f"{task_id}/{sub_id}",
        difficulty=difficulty,
        routed_model=routed_model,
        active_pids=active_pids,
        active_pids_lock=active_pids_lock,
        logger=logger,
        config=_eff_cfg,
        hard_timeout=_initial_timeout,
        # B2：AgentLoop 增强能力的透传通道（explore 只读模式 / scope advisory）。
        extra={"files_hint": subtask.get("files_hint", ""),
               "readonly": bool(subtask.get("readonly", False))},
    )

    def _run_with_backend(backend_name: str):
        backend_cls = BackendRegistry.get(backend_name)
        return backend_cls().run(_backend_ctx)

    _backend_name = resolve_backend_name(_eff_cfg, subtask, headless, _is_simple)

    # ENT-2 责任注册表首切片（ADR-017，Proposed）：spawn 同步登记——先于 worker 进程
    # 启动把四元组（谁/在哪/凭什么/失控找谁）落进 events 流。permission_ref 引用
    # worker 路由摘要（backend + difficulty/cognitive 两轴模型）；escalation_path 默认
    # 终点到失败审查例外点。首切片 fail-open：登记失败仅 warning + 结果标
    # registry_missing，不阻断 spawn；ADR Accepted 后按决策 2 切 fail-closed。
    _registry_entry = build_registry_entry(
        task_id=task_id, subtask_id=sub_id,
        initiator=str(_eff_cfg.get("_initiator") or "cli"),
        domain=task_id,
        permission_ref=(f"backend:{_backend_name}|difficulty:{difficulty}"
                        f"|cognitive:{_cognitive_mode}|model:{routed_model or '-'}"),
        escalation_path="failure_review",
        backend=_backend_name, model=routed_model or "",
    )
    _registry_ok = log_registry_event(logger, task_dir, _registry_entry)

    if _backend_name == "agent_loop":
        # 解耦：AgentLoop 是可选增强（方案 C 混合策略），
        # 模块加载或执行失败时回退到传统 claude -p 路径，不中断任务。
        try:
            result = _run_with_backend("agent_loop")
        except Exception as _loop_err:
            logger.warning(f"AgentLoop 加载/执行失败，回退到 claude -p（不中断任务）: {_loop_err}")
            # 关键修复（ISSUE #2）：AgentLoop 可能已部分修改 worktree（未 commit），
            # 必须先 git reset 清空，避免 claude -p 看到/继续 AgentLoop 的脏状态造成假阳性验证。
            try:
                import subprocess as _sp
                _sp.run(["git", "checkout", "--", "."], cwd=worktree, capture_output=True, timeout=10)
                _sp.run(["git", "clean", "-fd"], cwd=worktree, capture_output=True, timeout=10)
                logger.info(f"AgentLoop fallback: 已清空 worktree 残留改动 ({worktree})")
            except Exception as _reset_err:
                logger.warning(f"AgentLoop fallback: worktree reset 失败 ({_reset_err})，继续 fallback（claude -p 可能在脏状态上运行）")
            result = _run_with_backend("claude")
    elif _backend_name != "claude":
        # B3：显式声明的第三方 backend（如 pi）。加载/执行抛异常时回退 claude；
        # 注意 backend 返回非零退出码是正常结果（验证失败走 retry），不触发回退。
        try:
            result = _run_with_backend(_backend_name)
        except Exception as _be_err:
            logger.warning(f"Backend {_backend_name} 加载/执行失败，回退到 claude -p（不中断任务）: {_be_err}")
            result = _run_with_backend("claude")
    else:
        result = _run_with_backend("claude")
    sandbox_type = result.sandbox_type
    claude_time = result.backend_time

    emit_event(str(task_dir), "model_attempt", sub_id=sub_id, attempt=1,
               backend=sandbox_type, model=routed_model or "",
               returncode=result.returncode, kill_reason=result.kill_reason or "",
               elapsed_sec=round(claude_time, 2))

    # ADR-010 阶段 1/2：轨迹采集（只采集不消费，fail-open），按 attempt 命名——
    # 重试会重跑 backend，同名覆盖会丢失失败 attempt 的轨迹（最有价值的部分）。
    # 按 result.sandbox_type 取实际执行的 backend（含异常回退 claude 的情形），
    # 默认实现返回 []，无轨迹源的 backend 不产生文件。
    _harvest_and_store(task_dir, sub_id, _backend_ctx, result, sandbox_type, logger, attempt=1)

    _wd_stop()
    if _wd_state.get("loop_detected"):
        logger.warning(
            f"[diag_watchdog] {sub_id} 检测到重复轮（rabbit hole 征兆），"
            f"详见 metering worker_diag 事件；干预走既有 verify/retry 通道")

    # Goal Hook 生命周期：Claude 进程结束后立即清理注入文件，避免进入 commit / scope 检查。
    # retry 路径每次 re-run 前会重新 inject（GoalInjector.inject 在 _build_task_md 阶段调用），
    # 因此 cleanup 放在这里不会影响修复重试中的 Stop Hook 重新注入。
    if _effective_config(config).get("goal", {}).get("enable_goal_hook", False):
        try:
            from .goal_injector import GoalInjector
            GoalInjector.cleanup(worktree)
        except Exception as _ghc_err:
            logger.debug(f"[goal] Hook cleanup 失败（忽略）: {_ghc_err}")

    # 6. Verify changes
    tag_name = f"{task_id}/{sub_id}"
    verify_results = _verify_changes(
        task_id, sub_id, subtask, worktree, headless, task_md, env, tag_name,
        active_pids, active_pids_lock, logger, issue_ref=issue_ref,
        allowed_tools=agent.claude_config.get("allowed_tools", []) if agent else None,
        task_dir=task_dir, config=config, interrupt_event=interrupt_event,
        initial_kill_reason=getattr(result, "kill_reason", None),
        pre_work_head=pre_work_head, backend_ctx=_backend_ctx,
        acceptance_commit=str(_acceptance_injection.get("commit") or ""),
    )
    summary = verify_results["summary"]
    metrics_changes = verify_results["metrics_changes"]
    git_commit_ms = verify_results["git_commit_ms"]
    verification_ms = verify_results["verification_ms"]
    verify_ok = verify_results["verify_ok"]
    retry_count = verify_results["retry_count"]
    verification_results = verify_results["verification_results"]

    emit_event(str(task_dir), "verify", sub_id=sub_id, ok=bool(verify_ok),
               retries=retry_count,
               failed_commands=[vr.get("command", "")[:120] for vr in verification_results
                                if vr.get("exit_code", 0) not in (0, -1) and not vr.get("rejected")],
               rejected_commands=[vr.get("command", "")[:120] for vr in verification_results
                                  if vr.get("rejected")],
               semantic_fail=any(vr.get("type") == "semantic" and not vr.get("passed", True)
                                 for vr in verification_results))

    # 7. Generate context (use original verification, not path-rewritten)
    _generate_context(subtask, task_dir, sub_id, logger, headless, result, verify_ok, summary,
                      original_verification, retry_count=retry_count,
                      verification_state=verify_results.get("verification_state"))

    # 状态判定: completed(产出验证通过) / no_changes / failed(产出无效或任务未完成)
    # CR-失败修复：verify_ok（产出有效性）是主信号；claude 进程崩溃(returncode≠0)但**产生了可验证
    # 变更** → 仍计完成（交付有效），仅记 infra 异常标记。rc≠0 且无变更（如 agent_loop 撞
    # max_turns 未产出）→ 仍 failed（任务未完成），不因 verify_ok 空真而误判成功。
    _has_changes = summary != "无文件变更"
    if verify_ok and verify_results.get("git_ok", True) and (result.returncode == 0 or _has_changes):
        status = "no_changes" if not _has_changes else "completed"
        failure_reason = ""
        if result.returncode != 0:
            logger.warning(
                f"[executor] {sub_id} claude 进程异常退出 (rc={result.returncode}) 但产出验证通过，"
                f"按完成计（infra 异常，非能力失败）")
            verify_results["crash_but_verified"] = True
    else:
        status = "failed"
        # 收集失败原因
        reasons = []
        if result.returncode != 0:
            if sandbox_type == "headless":
                reasons.append("Claude 进程异常退出（headless 模式）")
            else:
                reasons.append("Claude 交互未正常完成")
        if not verify_ok:
            failed_cmds = [vr.get("command", "") for vr in verification_results
                           if vr.get("exit_code", 0) not in (0, -1) and not vr.get("rejected")]
            if failed_cmds:
                reasons.append(f"验证失败: {failed_cmds[0][:80]}")
            rejected_cmds = [vr.get("command", "") for vr in verification_results if vr.get("rejected")]
            if rejected_cmds:
                reasons.append(f"验证命令被拒绝: {rejected_cmds[0][:80]}")
            # 语义评估记录无 command/exit_code 字段，单独收集
            semantic_fails = [vr for vr in verification_results
                              if vr.get("type") == "semantic" and not vr.get("passed", True)]
            if semantic_fails:
                reasons.append(f"LLM 语义评估未通过: {semantic_fails[-1].get('reason', '')[:80]}")
            if not failed_cmds and not rejected_cmds and not semantic_fails:
                reasons.append("验证未通过（无变更或未知原因）")
        if not verify_results.get("git_ok", True):
            reasons.append("Git 提交或 tag 失败")
        if merge_conflicts:
            conflicts = list(merge_conflicts.keys())
            reasons.append(f"上游合并冲突: {', '.join(conflicts)}")
        failure_reason = "; ".join(reasons) if reasons else "未知错误"
    logger.info(f"─── {sub_id} DONE: {subtask['title']} [{status}] ───")
    log_event(logger, "subtask_complete", {
        "id": sub_id, "status": status, "sandbox_type": sandbox_type,
        "clone_sec": round(clone_time, 2), "claude_sec": round(claude_time, 2),
        "summary": summary, "verify_ok": verify_ok,
    })

    metrics_timing = collect_timing(worktree_create_ms, merge_upstream_ms,
                                     round(claude_time * 1000), verification_ms, git_commit_ms)

    verification_confidence = verify_results.get("verification_confidence", {})
    change_stats = verify_results.get("change_stats", {})
    from .failure import classify_failure
    failure_class = classify_failure({
        "status": status,
        "verify_ok": verify_ok,
        "exit_code": result.returncode,
        "kill_reason": verify_results.get("kill_reason"),
        "crash_but_verified": verify_results.get("crash_but_verified", False),
        "verification_results": verification_results,
    })
    # ADR-010 阶段 3：轨迹驱动归因信号（只读消费 trajectory/ 全部 attempt，fail-open）。
    # 信号是归因注解，不改 pass/fail 判定；path_violations + no_changes = ISSUE-58
    # 疑似「空通过」（写动作全打在 worktree 外，worktree diff 观测不到），记 warning。
    _traj_signals = None
    try:
        from .trajectory_signals import collect_subtask_signals
        _traj_signals = collect_subtask_signals(task_dir, sub_id, str(worktree))
    except Exception:
        _traj_signals = None
    if _traj_signals and _traj_signals.get("path_violations"):
        logger.warning(
            f"[trajectory] {sub_id} 检测到 worktree 外写入 "
            f"{len(_traj_signals['path_violations'])} 处"
            f"（{_traj_signals['path_violations'][0][:80]} 等），worktree 隔离被绕过"
            f"（ISSUE-58 模式）"
            + ("；status=no_changes 疑似空通过" if status == "no_changes" else ""))

    emit_event(str(task_dir), "subtask_end", sub_id=sub_id, status=status,
               failure_class=failure_class or "", retries=retry_count,
               traj_tool_calls=(_traj_signals or {}).get("tool_calls", 0),
               traj_mutations=(_traj_signals or {}).get("mutations", 0),
               traj_path_violations=len((_traj_signals or {}).get("path_violations") or []),
               failure_reason=failure_reason[:200])
    # H2 谦逊层：子任务级层间归因（确定性，fail-open）
    try:
        from .failure import attribute_layer
        layer_attribution = attribute_layer(
            failure_class,
            result={
                "status": status,
                "merge_conflicts": merge_conflicts,
                "failure_reason": failure_reason,
            },
        )
    except Exception:
        layer_attribution = None

    # M2.5 偏差反馈：失败子任务生成 DeviationEvent 持久化到 deviation.jsonl。
    # 只记录能力相关失败（不记录 blocked/no_changes），供 CLI/MCP 查询与聚合。
    # M5/H3 问题跟踪：失败同时录制进全局 Problem 实体（复发计数/历史关联，#50）。
    problem_id = ""
    if status == "failed" and verify_ok is False and task_dir:
        try:
            from .deviation import classify_deviation, write as write_deviation
            _dev_evt = classify_deviation(
                task_id=task_id, subtask_id=sub_id,
                result={
                    "failure_class": failure_class,
                    "verification_results": verification_results,
                    "failed_cmds": [vr.get("command", "") for vr in verification_results
                                    if vr.get("exit_code", 0) not in (0, -1) and not vr.get("rejected")],
                    "kill_reason": verify_results.get("kill_reason"),
                },
            )
            write_deviation(task_dir / "deviation.jsonl", _dev_evt)
            # 失败录制进全局 Problem（去重键 = failure_pattern，含兜底派生）
            try:
                from .problems import record as record_problem
                from .config import AGENT_GO_DIR
                _pattern = _dev_evt.failure_pattern
                if not _pattern:
                    _kr = verify_results.get("kill_reason") or ""
                    _pattern = _kr if _kr and _kr != "none" else ""
                if not _pattern:
                    _first_fail = next(
                        (vr.get("command", "")[:60] for vr in verification_results
                         if isinstance(vr, dict) and vr.get("exit_code", 0) not in (0, -1)),
                        "")
                    _pattern = (f"{failure_class or 'unknown'}:{_first_fail}"
                                if _first_fail else (failure_class or "unknown"))
                _prob = record_problem(
                    AGENT_GO_DIR / "problems.jsonl",
                    failure_pattern=_pattern,
                    failure_class=failure_class or "",
                    task_id=task_id,
                    subtask_id=sub_id,
                    summary=_dev_evt.summary,
                    evidence=_dev_evt.evidence,
                    root_cause_category=_dev_evt.root_cause_category,
                )
                if _prob:
                    problem_id = _prob.id
            except Exception:
                logger.debug("Problem 录制失败（非关键）", exc_info=True)
        except Exception:
            logger.debug("deviation 事件写入失败（非关键）", exc_info=True)

    # C4 葬礼回写：重试后最终成功 → 「失败模式 + 如何被修」回写全局 Problem。
    # 动机：record 只在最终失败时写，知识库攒不下 resolution_summary，
    # KnowledgeStore 注入臂只有「模式」没有「解法」。此处补写葬礼数据（fail-open）。
    resolution_problem_id = ""
    if status == "completed" and retry_count > 0 and task_dir:
        try:
            from .problems import derive_retry_pattern, record_resolution
            from .config import AGENT_GO_DIR
            _rp = derive_retry_pattern(verification_results,
                                       verify_results.get("kill_reason") or "")
            if _rp:
                # 根因级解法总结（C4 回写质量升级，fail-open；
                # knowledge.resolution_llm=false 关闭，LLM 失败降级 diffstat 级）
                _llm_sum = None
                try:
                    from .problems import summarize_resolution
                    _first_fail_out = next(
                        (vr.get("stdout_tail", "") for vr in verification_results
                         if isinstance(vr, dict) and vr.get("exit_code", 0) not in (0, -1)
                         and not vr.get("rejected")), "")
                    _llm_sum = summarize_resolution(
                        _rp, _first_fail_out,
                        f"{summary[:150]}（子任务: {subtask.get('title', '')[:80]}）",
                        config=_effective_config(config), logger=logger)
                except Exception:
                    logger.debug("resolution LLM 总结失败（非关键）", exc_info=True)
                if _llm_sum:
                    _rsum = (f"验证失败后经 {retry_count} 次重试通过。"
                             f"根因: {_llm_sum['root_cause']}。解法: {_llm_sum['fix_approach']}。"
                             f"（失败模式: {_rp[:80]}；修复涉及: {summary[:100]}）")
                else:
                    _rsum = (f"验证失败后经 {retry_count} 次重试通过。"
                             f"失败模式: {_rp[:100]}。修复涉及: {summary[:150]}")
                _prob_r = record_resolution(
                    AGENT_GO_DIR / "problems.jsonl",
                    failure_pattern=_rp,
                    failure_class="retry_recovered",
                    task_id=task_id,
                    subtask_id=sub_id,
                    resolution_summary=_rsum,
                    root_cause=(_llm_sum or {}).get("root_cause", ""),
                )
                if _prob_r:
                    resolution_problem_id = _prob_r.id
                    log_event(logger, "problem_resolution_written", {
                        "sub_id": sub_id, "problem_id": _prob_r.id,
                        "pattern": _rp[:80], "retry_count": retry_count,
                    })
        except Exception:
            logger.debug("Problem 葬礼回写失败（非关键）", exc_info=True)

    console.emit("subtask_complete", {
        "sub_id": sub_id,
        "status": status,
        "duration_sec": round(claude_time, 2),
        "verify_ok": verify_ok,
        "retry_count": retry_count,
        "summary": summary[:120],
        "files_changed": change_stats.get("files_changed", 0) if change_stats else 0,
        "insertions": change_stats.get("insertions", 0) if change_stats else 0,
        "deletions": change_stats.get("deletions", 0) if change_stats else 0,
    })

    return {"subtask_id": sub_id, "status": status, "exit_code": result.returncode,
            "summary": summary, "failure_reason": failure_reason,
            "worktree": str(worktree), "sandbox_type": sandbox_type,
             "verify_ok": verify_ok, "duration_sec": round(claude_time, 2),
             "commit_hash": verify_results.get("commit_hash", ""),
             "failure_class": failure_class,
             "layer_attribution": layer_attribution,
             # ADR-010 阶段 3：轨迹归因信号（无轨迹源的 backend 为 None）；
             # path_violations 非空 = 疑似 ISSUE-58 隔离绕过，复核时优先看
             "trajectory_signals": _traj_signals,
             "problem_id": problem_id,
             # C4 葬礼回写：重试后成功时回写的 Problem id（未回写为空）
             "resolution_problem_id": resolution_problem_id,
            "agent_type_source": subtask.get("_agent_type_source", "default"),
            "skills_unresolved": unresolved_skills,
            "retry_count": retry_count,
            "verification_confidence": verification_confidence,
            "timing": metrics_timing,
            "change_stats": metrics_changes,
            "merge_results": merge_results,
            "verification_results": verification_results,
            # S12-P0 G1：子任务级 kill_reason（none/stuck/hard_timeout/over_budget_l2/...）
            "kill_reason": verify_results.get("kill_reason") if isinstance(verify_results, dict) else None,
            # infra 异常但产出验证通过（claude rc≠0 如 SIGTERM/kill）：落盘保留审计 + failure_class 不被清理
            "crash_but_verified": verify_results.get("crash_but_verified", False) if isinstance(verify_results, dict) else False,
            # C3 局部重规划记录（F-VERIFY-6；未触发为 None）
            "replan": verify_results.get("replan") if isinstance(verify_results, dict) else None,
            # S12-P1 G4：budget_mode=degrade 降档模型产出标记
            "degraded": bool(_is_degraded),
            # ENT-2 首切片（ADR-017）：spawn 责任登记未落盘（fail-open 标记，
            # 不阻断执行；ADR Accepted 后该路径改 fail-closed）
            "registry_missing": not _registry_ok,
            # C4：轮级看门狗 advisory（重复轮检测，仅供参考不干预）
            "loop_detected": bool(_wd_state.get("loop_detected")),
            # spec-to-test（ADR-012）：冻结验收测试注入事实（未启用为 None）
            "acceptance": (_acceptance_injection or None)}
