"""Orca 交互面整合的 agent_go 侧实现（ADR-027）。

Orca 只做交互面：agent_go 把状态**单向投影**到 Orca 的仓库卡片（评论、看板状态、未读），
不读 Orca 的状态来决定自己的行为，也不向 Orca 的编排发消息。状态权威是 meta.json、
stage 与停靠文件。

三个互相独立的开关（ADR-027 D9），默认全关，等于整合前的行为：

- ``orca.enabled``：出站。门事件留痕、投影、重放、链接回投、停靠时的 Web 台探测。
  关闭时本模块不调用 orca 命令，也不写任何留痕。
- ``orca.inbound_enabled``：入站。关闭时来源为 Orca 的运行一律被拒绝。
- ``AGENT_GO_MCP_EXPOSURE``：MCP 实例的暴露面，见 mcp_server.py。

投影写的是卡片的三个字段，一条命令完成：
``orca worktree set --worktree id:<仓库编号>::<绝对路径> --comment … --workspace-status … --unread|--read``。
每次调用显式带 ``--environment local``，不依赖缺省环境，状态不会投到配对的远程环境。
payload 走 argv 数组，不过 shell。

卡片上写什么只由一个函数决定（``card_fields``）：逐事件投影与重放（``orca project``）
都从它取值，所以两者结果一致。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import effects, events
from .config import AGENT_GO_DIR
from .exit_codes import EX_ERROR, EX_USAGE

logger = logging.getLogger(__name__)

ENV_ORIGIN = "AGENT_GO_ORIGIN"
ENV_MCP_EXPOSURE = "AGENT_GO_MCP_EXPOSURE"
ORIGIN_PREFIX = "orca"
ORIGIN_AUTO_PREFIX = ORIGIN_PREFIX + ":auto"   # 无人值守来源：automation 直接拉起
ORIGIN_SUBMIT = ORIGIN_PREFIX + ":submit"    # 经 `orca submit` 建卡、由人派发
ROUTE_HEADER = "X-Proxy-Route-To: local"      # 强制本地路由：逐字小写，写错会被当成没带头

DEFAULT_GATE_TIMEOUT_SEC = 1800        # 与 web_confirm.DEFAULT_TIMEOUT_SEC 相同：保持现状
ORCA_ORIGIN_GATE_TIMEOUT_SEC = 28800   # 来源为 Orca 的运行：8 小时
COMMAND_TIMEOUT_SEC = 15               # 单次 orca 命令超时
DRAIN_INTERVAL_SEC = 60                # Web 台定时补投（D12）
MIN_CLI_VERSION = (1, 4, 308)          # 最低可用版本（2026-12-13 实测）；不钉版本，配命令面冒烟

COMMENT_MAX = 200                      # 评论限长是 agent_go 的责任；Orca 自己的上限是 65,536
NAME_MAX = 16                          # 评论里的任务短名
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 8091

STATUS_IN_PROGRESS = "in-progress"
STATUS_IN_REVIEW = "in-review"
STATUS_COMPLETED = "completed"

PARK_KINDS = ("plan", "subtasks")
GATE_KINDS = ("plan", "subtasks", "review", "failed", "blocked")
GATE_PHASES = ("raised", "cleared", "timeout")
GATE_LABELS = {"plan": "Plan 确认", "subtasks": "子任务确认", "review": "评审",
               "failed": "失败", "blocked": "阻断"}
# 审查待审、失败、阻断三道门的进入由任务级事件触发（ADR-027 D2 的表）。Orca 投影由这个
# 伴随事件承担，on_gate 自己的那份不重复投：两个事件写的是同一张卡的同一个状态。
COMPANION_EVENTS = {"review": "on_complete", "failed": "on_failed", "blocked": "on_blocked"}
PROJECTED_EVENTS = ("on_complete", "on_failed", "on_blocked", "subtask_failed", "on_gate")
_DONE_STATUSES = ("completed", "no_changes", "degraded")
_ORIGIN_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")

GateHook = Callable[..., None]

_CARD_IDS: dict = {}                   # 进程内缓存：路径 → 卡片编号（只缓存解析成功的）


class OrcaError(RuntimeError):
    """orca 命令失败。``code`` 是 Orca 返回的错误码（如 selector_not_found），没有则为空。"""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


# ── 开关与配置 ──────────────────────────────────────────────────────────


def _dict(value: Any) -> dict:
    """取出字典，不是字典（含 None）就给空字典。"""
    return value if isinstance(value, dict) else {}


def section(config: Optional[dict]) -> dict:
    value = config.get("orca") if isinstance(config, dict) else None
    return value if isinstance(value, dict) else {}


def enabled(config: Optional[dict]) -> bool:
    """出站总开关（D9）。关闭时本模块不调用 orca 命令，也不写留痕。"""
    return bool(section(config).get("enabled"))


def inbound_enabled(config: Optional[dict]) -> bool:
    return bool(section(config).get("inbound_enabled"))


def integration_enabled(config: Optional[dict]) -> bool:
    """出站或入站任一开启。Web 台的写操作鉴权以此为条件（D4 第三道闸）。"""
    return enabled(config) or inbound_enabled(config)


def projection_events(config: Optional[dict]) -> frozenset:
    """出站投影覆盖哪些事件。总开关关闭时是空集。

    notify.channels 里的 orca 通道只用来挑事件（events）；没配就全投。
    """
    if not enabled(config):
        return frozenset()
    notify_cfg = config.get("notify") if isinstance(config, dict) else None
    channels = notify_cfg.get("channels") if isinstance(notify_cfg, dict) else None
    for channel in channels or []:
        if isinstance(channel, dict) and channel.get("type") == "orca":
            picked = channel.get("events")
            if isinstance(picked, (list, tuple)) and picked:
                return frozenset(str(name) for name in picked if name in PROJECTED_EVENTS)
    return frozenset(PROJECTED_EVENTS)


def config_problem(config: Optional[dict]) -> Optional[str]:
    """配置自检（D12）：投影已启用时，持久队列必须是开着的。

    停靠中的任务不会再触发 run 或 resume；没有持久队列，首次投递失败的提醒不会再送。
    返回问题描述；没有问题返回 None。整合关闭时恒为 None。
    """
    if projection_events(config) and not effects.enabled(config):
        return ("orca 投影已启用，但 effects.enabled 不是 true：停靠中的任务没有补投触发点，"
                "投递失败的提醒不会再送。把 effects.enabled 设为 true，或关闭 orca.enabled。")
    return None


# ── 来源标记（D5）与准入（D4、D6、D9）────────────────────────────────────


def origin(env: Optional[dict] = None) -> str:
    """进程环境里的来源标记 ``AGENT_GO_ORIGIN``；未设置时为空串。"""
    source = os.environ if env is None else env
    return str(source.get(ENV_ORIGIN) or "").strip()


def is_orca_origin(value: str) -> bool:
    return value.startswith(ORIGIN_PREFIX)


def parse_origin(value: str) -> Optional[dict]:
    """来源标记 → ``meta.origin``（需求文档 §10.2）。

    取值三种：``orca:auto:<run_id>``、``orca:submit``、``orca:mcp``。不超过 128 字符，
    字符集 ``[A-Za-z0-9._:-]``；不合法返回 None，调用方不写这个键并记警告。
    """
    text = str(value or "").strip()
    if not _ORIGIN_RE.match(text):
        return None
    mode, _, run_id = text[len(ORIGIN_PREFIX) + 1:].partition(":")
    if mode not in ("auto", "submit", "mcp"):
        return None
    if (mode == "auto") != bool(run_id):
        return None
    return {
        "system": "orca",
        "mode": mode,
        "run_id": run_id or None,
        "initiator": text,
        "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def origin_block(env: Optional[dict] = None) -> tuple:
    """``run`` 启动时取来源：(写入 meta 的对象或 None, 非法标记的警告或 None)。"""
    value = origin(env)
    if not is_orca_origin(value):
        return None, None
    block = parse_origin(value)
    if block is None:
        return None, f"AGENT_GO_ORIGIN={value!r} 不是合法的来源标记，meta.origin 不写。"
    return block, None


class Refusal(str):
    """准入拒绝的理由，带着 ``run`` 该用的退出码。

    是 str 的子类：调用方按字符串打印，既有的「理由里含某句话」判断照常成立。
    """

    exit_code: int

    def __new__(cls, text: str, exit_code: int = EX_USAGE) -> "Refusal":
        self = super().__new__(cls, text)
        self.exit_code = int(exit_code)
        return self


def task_origin(task_dir: Path) -> Optional[dict]:
    """任务 ``meta.json`` 里的来源；不是 Orca 来源、或读不到时返回 None。"""
    block = _dict(_load_meta(Path(task_dir)).get("origin"))
    return block if block.get("system") == "orca" else None


def run_refusal(config: Optional[dict], flags: Iterable[str] = (), *, dirty: bool = False,
                origin_value: Optional[str] = None, pack: str = "") -> Optional[str]:
    """``run`` 的准入（ADR-027 D6、D9）：来源为 Orca 的运行被拒绝的原因；不拒绝返回 None。

    - 入站开关关闭：来源为 Orca 的运行一律拒绝。
    - ``--force``、``--allow-dirty``、``--baseline`` 由 run 强制拒绝，不靠提示词。
      主工作区有未提交改动时同样拒绝：交互式的「先 commit 为基线」与 ``--baseline`` 等效。
    - 无人值守通道（``orca:auto``）只对场景包开放，且 ``run`` 自己再跑一次预检：Orca 界面的
      Run now 与 ``orca automations run`` 都会绕过 ``--precheck``。判冻结则拒绝，退出码 ``EX_ERROR``。
    - ``orca:submit`` 在 ``run`` 内不预检：预检在 ``submit`` 建卡时做过，人是刚亲手派发的。
    来源不是 Orca 时恒为 None，既有行为不变。
    """
    value = origin() if origin_value is None else origin_value
    if not is_orca_origin(value):
        return None
    if not inbound_enabled(config):
        return Refusal(f"来源为 Orca（AGENT_GO_ORIGIN={value}）的运行需要先开启入站："
                       "把 orca.inbound_enabled 设为 true，或去掉来源标记。")
    used = [flag for flag in flags if flag]
    if used:
        return Refusal(f"来源为 Orca 的运行不接受 {' '.join(used)}：这些旗标会绕过人工门，"
                       "或替人处理目标仓库里未提交的改动。去掉后重试。")
    if dirty:
        return Refusal("主工作区有未提交改动，而本次运行的来源是 Orca：agent_go 不替人决定怎么处理这些改动。"
                       "请人先提交或收起它们。")
    if value.startswith(ORIGIN_AUTO_PREFIX):
        if not str(pack or "").strip():
            return Refusal("无人值守通道（orca:auto）只对场景包开放：运行必须带 --pack <名称>。"
                           "半无人值守请走 `agent_go orca submit`。")
        from .orca_inbound import precheck
        report = precheck(config, require_web=True)
        if not report["ok"]:
            return Refusal("预检未通过，本次运行不启动（没有建任务目录）：" + "；".join(report["reasons"]),
                           EX_ERROR)
    return None


def approval_refused(action: str, origin_value: Optional[str] = None) -> Optional[str]:
    """批准守卫的 CLI 闸（D4）：带 Orca 来源标记的进程不能批准。返回拒绝理由，放行返回 None。"""
    value = origin() if origin_value is None else origin_value
    if not is_orca_origin(value):
        return None
    return (f"{action} 在带 Orca 来源标记的进程里被拒绝（AGENT_GO_ORIGIN={value}）。"
            "批准须由人在 Web 台，或在没有来源标记的终端里完成。")


def mcp_exposure(env: Optional[dict] = None) -> str:
    """MCP 实例的暴露面（D4）：``readonly`` 或 ``full``。取值不合法时按 ``full``，等于现状。"""
    source = os.environ if env is None else env
    value = str(source.get(ENV_MCP_EXPOSURE) or "").strip().lower()
    return value if value in ("full", "readonly") else "full"


# ── 停靠超时（D3）与 Web 台地址 ──────────────────────────────────────────


def _int(value: Any, fallback: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return number if number > 0 else fallback


def resolve_gate_timeout(config: Optional[dict], origin_value: Optional[str] = None) -> int:
    """人工门的停靠上限（秒）。

    默认 1800，保持现状。来源为 Orca 的运行默认 28800（8 小时）：触发了门却保不住，
    比等得久更糟。两档各有配置键：``behavior.web_confirm_timeout_sec`` 与 ``orca.gate_timeout_sec``。
    """
    value = origin() if origin_value is None else origin_value
    if is_orca_origin(value):
        return _int(section(config).get("gate_timeout_sec"), ORCA_ORIGIN_GATE_TIMEOUT_SEC)
    behavior = config.get("behavior") if isinstance(config, dict) else None
    configured = behavior.get("web_confirm_timeout_sec") if isinstance(behavior, dict) else None
    return _int(configured, DEFAULT_GATE_TIMEOUT_SEC)


def web_base_url(config: Optional[dict]) -> str:
    cfg = section(config)
    host = str(cfg.get("web_host") or DEFAULT_WEB_HOST)
    return f"http://{host}:{_int(cfg.get('web_port'), DEFAULT_WEB_PORT)}"


def deep_link(config: Optional[dict], task_id: Any) -> str:
    """Web 台的任务深链：落到任务视图并按任务号过滤。"""
    return f"{web_base_url(config)}/#task={task_id}"


def probe_web(config: Optional[dict], timeout: float = 1.5) -> bool:
    """Web 台是否在运行。有任何 HTTP 响应都算在（鉴权失败也算），只有连不上才算不在。

    回环地址直连，不走环境里配置的代理。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open(web_base_url(config) + "/", timeout=timeout)
    except urllib.error.HTTPError:
        return True
    except Exception:  # noqa: BLE001 — 连接层任何错误都只是「不在」
        return False
    return True


def _web_hint(config: Optional[dict]) -> str:
    return (f"⚠️ Web 台不可达（{web_base_url(config)}）。任务已停靠在人工门，但这个地址上没有处理入口。"
            f"启动命令：agent_go web --port {_int(section(config).get('web_port'), DEFAULT_WEB_PORT)}")


# ── 门事件（D2）：留痕，再投递 on_gate ───────────────────────────────────


def _gate_rows(task_dir: Path, kind: Optional[str] = None) -> list:
    """events.jsonl 里的门事件，按写入顺序：[(阶段, 门种类, 序号, ts 毫秒, data)]。"""
    out = []
    for event in events.read_events(str(task_dir)):
        etype = str(event.get("type") or "")
        if not etype.startswith("gate_"):
            continue
        data = _dict(event.get("data"))
        if kind is not None and data.get("gate_kind") != kind:
            continue
        out.append((etype[len("gate_"):], str(data.get("gate_kind") or ""),
                    int(data.get("gate_seq") or 0), int(event.get("ts") or 0), data))
    return out


def _trace(task_dir: Path, task_id: str, kind: str, phase: str, *, sub_id: str = "",
           done: int = 0, total: int = 0, link: str = "") -> int:
    """写一行门事件并返回它的序号。

    ``gate_seq`` 是任务内每个门种类的递增序号：停靠时加一，解除与超时沿用最近一次的序号。
    载荷是白名单：不带任务文本，不带评论内容。
    """
    raised = sum(1 for row in _gate_rows(task_dir, kind) if row[0] == "raised")
    seq = raised + 1 if phase == "raised" else max(raised, 1)
    events.emit_event(str(task_dir), f"gate_{phase}", gate_kind=kind, event=phase, gate_seq=seq,
                      task_id=task_id, sub_id=sub_id, done=done, total=total, deep_link=link)
    return seq


def _since(task_dir: Path, kind: str) -> str:
    """这道门最近一次停靠的时间（ISO），给出站信封的 gate.since 用。"""
    stamps = [row[3] for row in _gate_rows(task_dir, kind) if row[0] == "raised"]
    moment = stamps[-1] / 1000.0 if stamps else time.time()
    return datetime.fromtimestamp(moment, tz=timezone.utc).isoformat(timespec="milliseconds")


def gate_event(task_dir: Path, task_id: str, kind: str, phase: str, config: Optional[dict],
               *, done: int = 0, total: int = 0, sub_id: str = "", repo: str = "",
               task: str = "", decision: str = "", log: Optional[logging.Logger] = None) -> None:
    """一次门变化：留痕，再投递 ``on_gate``。任何失败只告警，不影响确认流程与管线。"""
    if kind not in GATE_KINDS or phase not in GATE_PHASES:
        raise ValueError(f"未知的门或变化: {kind}/{phase}")
    out = log or logger
    try:
        if phase == "raised" and kind in PARK_KINDS and not probe_web(config):
            out.warning(_web_hint(config))
        link = deep_link(config, task_id)
        seq = _trace(task_dir, task_id, kind, phase, sub_id=sub_id, done=done, total=total, link=link)
        context = {
            "task_id": task_id, "task": task, "repo": repo, "task_dir": str(task_dir),
            "subtask_id": sub_id, "gate_kind": kind, "phase": phase, "gate_seq": seq,
            "decision": decision, "done": done, "total": total, "deep_link": link,
            "since": _since(task_dir, kind), "event_ts": int(time.time() * 1000),
        }
        from .notify import notify_event
        notify_event("on_gate", context, config or {})
    except Exception as exc:  # noqa: BLE001 — 门事件绝不影响主流程
        out.warning("[orca] 门事件处理失败（忽略）: %s", exc)


def park_hook(task_dir: Path, config: Optional[dict], *, kind: str, total: int = 0,
              task: str = "", repo: str = "", log: Optional[logging.Logger] = None) -> Optional[GateHook]:
    """挂到 web_confirm 上的停靠回调。整合关闭时返回 None，调用方与整合前完全一致。"""
    if not enabled(config):
        return None
    if kind not in PARK_KINDS:
        raise ValueError(f"停靠门只有 {PARK_KINDS}，收到 {kind}")

    def hook(phase: str, decision: str = "") -> None:
        gate_event(task_dir, task_dir.name, kind, phase, config, total=total, task=task, repo=repo,
                   decision=decision, log=log)

    return hook


def park_context(config: Optional[dict], *, task: str = "", repo: str = "") -> Optional[dict]:
    """随停靠文件落盘的附加字段：重放靠它们认出「仍在停靠的任务」。

    Plan 门停靠时任务还没有 meta.json，仓库与任务短名只在这里有。整合关闭时返回 None，
    停靠文件与整合前逐字一致。
    """
    if not enabled(config):
        return None
    return {"repo": str(repo or ""), "task": str(task or "")}


def park_kwargs(task_dir: Path, config: Optional[dict], *, kind: str, total: int = 0,
                task: str = "", repo: str = "", log: Optional[logging.Logger] = None) -> dict:
    """``web_confirm`` 的整合附加参数。整合关闭时是空字典，调用形态与整合前完全一致。"""
    extra: dict = {}
    hook = park_hook(task_dir, config, kind=kind, total=total, task=task, repo=repo, log=log)
    context = park_context(config, task=task, repo=repo)
    if hook is not None:
        extra["on_gate"] = hook
    if context is not None:
        extra["park_context"] = context
    return extra


def effect_key(event: str, context: dict) -> str:
    """幂等键：人工门用 ``<task_id>:<gate_kind>:<gate_seq>``（ADR-027 D2），其余沿用通知的内容键。"""
    if event == "on_gate":
        return f"{context.get('task_id', '')}:{context.get('gate_kind', '')}:{context.get('gate_seq', '')}"
    from .notify import _notify_key
    return _notify_key(event, context) + ":orca"


def _load_meta(task_dir: Path) -> dict:
    try:
        meta = json.loads((Path(task_dir) / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def task_counts(meta: dict) -> dict:
    """(已完成, 总数)，口径与任务级通知一致：completed、no_changes、degraded 都算完成。"""
    results = [r for r in (meta.get("results") or []) if isinstance(r, dict)]
    done = sum(1 for r in results if r.get("status") in _DONE_STATUSES)
    return {"completed": done, "total": len(meta.get("subtasks") or []) or len(results)}


def _stage_of(meta: dict) -> dict:
    """``compute_stage`` 的结果；meta 为空或派生失败时是空字典（不制造「等人」假象）。"""
    if not meta:
        return {}
    try:
        from .stage import compute_stage
        info = compute_stage(meta)
    except Exception:  # noqa: BLE001
        return {}
    return info if isinstance(info, dict) else {}


def _emit_kinds(task_dir: Path, task_id: str, kinds: list, phase: str, config: Optional[dict],
                meta: dict, *, decision: str = "") -> None:
    """同一时刻有多道门时都留痕，但只投一次 on_gate：它们写的是同一张卡。"""
    counts = task_counts(meta)
    for index, kind in enumerate(kinds):
        if index == 0:
            gate_event(task_dir, task_id, kind, phase, config, decision=decision,
                       done=counts["completed"], total=counts["total"],
                       repo=str(meta.get("repo") or ""), task=str(meta.get("task") or ""))
        else:
            _trace(task_dir, task_id, kind, phase, done=counts["completed"],
                   total=counts["total"], link=deep_link(config, task_id))


def on_pipeline_end(task_dir: Path, meta: dict, event: str, results: Iterable, config: Optional[dict]) -> None:
    """管线结束即人工门的进入：审查待审，或失败待人、阻断（ADR-027 D2）。

    只留痕并投 on_gate。Orca 投影由同一时刻的任务级事件承担（见 COMPANION_EVENTS）。
    """
    if not enabled(config):
        return
    rows = [r for r in results if isinstance(r, dict)]
    if event == "on_complete" and str(_stage_of(meta).get("label") or "") == "person/review":
        kinds = ["review"]
    elif event in ("on_failed", "on_blocked"):
        kinds = [kind for kind, status in (("failed", "failed"), ("blocked", "blocked"))
                 if any(r.get("status") == status for r in rows)] or [event[len("on_"):]]
    else:
        return
    _emit_kinds(task_dir, str(meta.get("task_id") or Path(task_dir).name), kinds, "raised", config, meta)


def on_review_decision(task_dir: Path, task_id: str, decision: str, config: Optional[dict]) -> None:
    """审查决策落盘即评审门的解除（ADR-027 D2、D8）。Web 与 CLI 共用，MCP 另接。"""
    if not enabled(config):
        return
    _emit_kinds(task_dir, task_id, ["review"], "cleared", config, _load_meta(task_dir),
                decision=decision)


def on_resume(task_dir: Path, task_id: str, config: Optional[dict]) -> None:
    """resume 启动即「失败待人」「阻断」两道门的解除：清未读（ADR-027 D2）。"""
    if not enabled(config):
        return
    meta = _load_meta(task_dir)
    statuses = {r.get("status") for r in (meta.get("results") or []) if isinstance(r, dict)}
    kinds = [kind for kind in ("failed", "blocked") if kind in statuses]
    if kinds:
        _emit_kinds(task_dir, task_id, kinds, "cleared", config, meta)


# ── orca 命令面 ──────────────────────────────────────────────────────────


def _run(args: list, timeout: float) -> dict:
    """跑一条 orca 命令，返回它的 JSON。失败抛 OrcaError。

    argv 数组拼装，不过 shell；显式 ``--environment local`` 与 ``--json``。
    """
    command = ["orca", *args, "--environment", "local", "--json"]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise OrcaError("orca 命令不可用", "cli_missing") from exc
    except subprocess.TimeoutExpired as exc:
        raise OrcaError(f"orca 命令超时（{int(timeout)}s）", "timeout") from exc
    stdout = (proc.stdout or "").strip()
    try:
        data = json.loads(stdout) if stdout else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    error = data.get("error")
    if proc.returncode != 0 or data.get("ok") is False:
        if isinstance(error, dict):
            code = str(error.get("code") or "")
            message = str(error.get("message") or "")[:200]
        else:
            code = ""
            message = (proc.stderr or stdout)[:200]
        raise OrcaError(message or f"orca 命令失败（exit {proc.returncode}）",
                        code or f"exit_{proc.returncode}")
    return data


def cli_version(timeout: float = COMMAND_TIMEOUT_SEC) -> tuple:
    """orca 命令的版本号 (主, 次, 修订)；取不到返回 ()。"""
    try:
        proc = subprocess.run(["orca", "--version"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ()
    found = _VERSION_RE.search(proc.stdout or proc.stderr or "")
    return tuple(int(part) for part in found.groups()) if found else ()


def card_id_for(path: str, config: Optional[dict]) -> Optional[str]:
    """路径对应的卡片编号（``<仓库编号>::<绝对路径>``）。

    仓库没有登记进 Orca，或外部 worktree 不可见时返回 None，不抛错：这时不该重试。
    """
    cached = _CARD_IDS.get(path)
    if cached:
        return cached
    try:
        data = _run(["worktree", "show", "--worktree", f"path:{path}"], COMMAND_TIMEOUT_SEC)
    except OrcaError as exc:
        if exc.code == "selector_not_found":
            return None
        raise
    result = data.get("result")
    worktree = result.get("worktree") if isinstance(result, dict) else None
    card_id = str((worktree or {}).get("id") or "")
    if card_id:
        _CARD_IDS[path] = card_id
    return card_id or None


def set_card(card_id: str, *, comment: str, status: str, unread: bool) -> None:
    """覆盖卡片的三个字段。选择器用 ``id:<编号>``，对每个 worktree 唯一。"""
    args = ["worktree", "set", "--worktree", f"id:{card_id}",
            "--comment", " ".join(comment.split())[:COMMENT_MAX],
            "--workspace-status", status, "--unread" if unread else "--read"]
    _run(args, COMMAND_TIMEOUT_SEC)


def add_reference(url: str, card_id: str) -> None:
    """把 PR 或 issue 链接挂到卡片（FR-A25）。"""
    _run(["reference", "add", url, "--worktree", f"id:{card_id}"], COMMAND_TIMEOUT_SEC)


# ── 卡片字段：投影的唯一取值处 ───────────────────────────────────────────


def _progress(counts: dict) -> str:
    return f"{int(counts.get('completed') or 0)}/{int(counts.get('total') or 0)}"


def status_for_label(label: str) -> str:
    if label == "ended":
        return STATUS_COMPLETED
    if label == "person/review":
        return STATUS_IN_REVIEW
    return STATUS_IN_PROGRESS


_PERSON_TEXT = {"person/review": "评审", "person/blocked": "阻断", "person/failed": "失败",
                "person/answer": "待回答", "person/delivery": "交付失败"}


def stage_fields(label: str, counts: dict, accepted: bool = False) -> tuple:
    """需求文档 §10.2 的映射表：stage → (看板状态, 是否未读, 评论正文)。"""
    progress = _progress(counts)
    if label == "ended":
        return STATUS_COMPLETED, False, (f"已交付 {progress}" if accepted else f"已取消 {progress}")
    if label == "person/review":
        return STATUS_IN_REVIEW, True, f"待评审 {progress}"
    if label.startswith("person/"):
        return STATUS_IN_PROGRESS, True, f"待处理：{_PERSON_TEXT.get(label, label)} {progress}"
    if label == "idle":
        return STATUS_IN_PROGRESS, False, f"已暂停 {progress}"
    return STATUS_IN_PROGRESS, False, f"执行中 {progress}"


def card_fields(*, kind: str = "", phase: str = "", decision: str = "", label: str = "",
                counts: Optional[dict] = None, accepted: bool = False) -> tuple:
    """门种类、阶段、决策、stage 标签与计数 → (看板状态, 是否未读, 评论正文)。

    投影是这几项的函数。逐事件投影与重放都从这里取值，所以结果一致。
    没有门（kind 为空）时按 stage 标签走 §10.2 的映射表。
    """
    counts = counts or {}
    progress = _progress(counts)
    if phase == "timeout":
        return STATUS_IN_PROGRESS, True, f"已超时取消 {progress}"
    if kind in PARK_KINDS:
        if phase == "raised":
            return STATUS_IN_PROGRESS, True, f"待处理：{GATE_LABELS[kind]} {progress}"
        if decision == "N":
            return STATUS_IN_PROGRESS, False, f"已取消 {progress}"
        return STATUS_IN_PROGRESS, False, f"已继续 {progress}"
    if kind == "review":
        if phase == "cleared" and decision == "approved":
            return status_for_label(label), False, f"已批准 {progress}"
        if phase == "cleared" and decision == "changes-requested":
            return STATUS_IN_REVIEW, True, f"已驳回，待返工 {progress}"
        if phase == "cleared" and decision == "rejected":
            return STATUS_IN_REVIEW, True, f"已拒绝，待返工 {progress}"
        return STATUS_IN_REVIEW, True, f"待评审 {progress}"
    if kind in ("failed", "blocked"):
        if phase == "raised":
            return STATUS_IN_PROGRESS, True, f"待处理：{GATE_LABELS[kind]} {progress}"
        return STATUS_IN_PROGRESS, False, f"已继续 {progress}"
    return stage_fields(label, counts, accepted)


def short_name(task: Any, task_id: Any = "") -> str:
    """评论里的任务短名：任务文本压成一行后的前 16 个字符；没有任务文本时用任务编号。"""
    text = " ".join(str(task or "").split())
    return text[:NAME_MAX] if text else str(task_id or "")


def comment(name: str, body: str, *, link: str = "") -> str:
    """卡片评论：一行，``agent_go <短名>: <正文>``，需要人处理的状态另加深链。

    限长 200。超长时先截短名，深链留在末尾不被截断。
    """
    tail = f" {link}" if link else ""
    shown = " ".join(str(name or "").split())
    budget = COMMENT_MAX - len("agent_go : ") - len(body) - len(tail)
    if budget < 1:
        return " ".join(f"agent_go {shown}: {body}{tail}".split())[:COMMENT_MAX]
    return f"agent_go {shown[:min(NAME_MAX, budget)]}: {body}{tail}"


# ── 投影（D1）────────────────────────────────────────────────────────────


def _under_fixture(path: str) -> bool:
    """目标路径是否落在评测 fixture 下（ADR-027 D10）。"""
    normalized = "/" + str(path or "").replace("\\", "/").lower()
    marker = "/eval_suite/fixtures"
    return marker + "/" in normalized or normalized.rstrip("/").endswith(marker)


def under_fixture(path: str) -> bool:
    """同 ``_under_fixture``，给入站与接管用（D10 机器面第 1 处）。"""
    return _under_fixture(path)


def _targets(event: str, context: dict, payload: dict) -> list:
    """投影目标，每个是 {path, subtask, title, status}。

    子任务级事件投到该子任务的 worktree 卡片，其余投到仓库的主检出卡片。
    任务级失败与阻断两张都投：主检出卡片给总数，失败或阻断的子任务卡片标个体。
    """
    task_dir = str(payload.get("task_dir") or "")
    meta = _dict(context.get("meta"))
    if event == "subtask_failed":
        sub_id = str(payload.get("subtask_id") or "")
        if not task_dir or not sub_id:
            return []
        return [{"path": str(Path(task_dir) / sub_id / "work"), "subtask": True,
                 "title": str(payload.get("subtask_title") or ""), "status": "failed"}]
    out = [{"path": str(payload.get("repo") or meta.get("repo") or ""), "subtask": False,
            "title": "", "status": ""}]
    if event in ("on_failed", "on_blocked"):
        titles = {s.get("id"): s.get("title", "") for s in (meta.get("subtasks") or [])
                  if isinstance(s, dict)}
        for result in (context.get("results_map") or {}).values():
            if not isinstance(result, dict) or result.get("status") not in ("failed", "blocked"):
                continue
            sub_id = str(result.get("subtask_id") or "")
            if sub_id and task_dir:
                out.append({"path": str(Path(task_dir) / sub_id / "work"), "subtask": True,
                            "title": str(titles.get(sub_id) or ""), "status": str(result["status"])})
    return out


def _state(event: str, context: dict, payload: dict) -> dict:
    """事件 → card_fields 的入参。人工门看 gate 段，任务级事件看 stage。"""
    raw_counts = payload.get("subtasks")
    counts: dict = raw_counts if isinstance(raw_counts, dict) else {}
    if event == "on_gate":
        gate = _dict(payload.get("gate"))
        state = {"kind": str(gate.get("kind") or ""), "phase": str(gate.get("phase") or ""),
                 "decision": str(gate.get("decision") or ""), "counts": counts}
        if state["kind"] == "review":
            # 评审门解除后看板状态按 stage 重算：批准之后任务可能仍是 person/review，也可能已结束
            state["label"] = str(_stage_of(_load_meta(Path(str(payload.get("task_dir") or "")))).get("label") or "")
        return state
    meta = _dict(context.get("meta"))
    info = _stage_of(meta)
    return {"label": str(info.get("label") or ""),
            "accepted": str(info.get("outcome") or "") == "ACCEPTED_DELIVERY", "counts": counts}


def _log_projection(task_dir: str, event: str, ok: bool, event_ts: int, error: str = "") -> None:
    """投递结果留痕：成功率与投影延迟由这一行派生，不另存。延迟 = 投影完成时间 − 事件时间。"""
    events.emit_event(task_dir, "orca_projection", event=event, ok=ok,
                      latency_ms=max(0, int(time.time() * 1000) - int(event_ts)), error=error)


def project_event(event: str, context: dict, config: Optional[dict],
                  event_ts: Optional[int] = None) -> None:
    """把一条通知事件投影到 Orca 卡片（effects 的 orca 处理器，也用于内联投递）。

    失败抛 OrcaError，交给 effects 退避重试。第一个目标失败就停，不接着试后面的目标：
    整条事件稍后重放，run 进程最坏也只阻塞一次命令超时。
    仓库未登记、外部 worktree 不可见、目标落在评测 fixture 下：只告警，不重试。
    """
    picked = projection_events(config)
    if event not in picked:
        return
    from .notify import build_payload
    payload = build_payload(event, context)
    raw = payload.get("gate")
    gate: dict = raw if isinstance(raw, dict) else {}
    companion = COMPANION_EVENTS.get(str(gate.get("kind") or ""))
    if event == "on_gate" and gate.get("phase") == "raised" and companion in picked:
        return      # 伴随事件已经把同一个状态投出去了
    task_dir = str(payload.get("task_dir") or "")
    name = short_name(payload.get("task"), payload.get("task_id"))
    # 需要人处理的状态都带深链：人工门事件自带；任务级事件（待评审、待处理）按任务号生成
    link = str(gate.get("deep_link") or deep_link(config, payload.get("task_id") or ""))
    started = int(event_ts or context.get("event_ts") or time.time() * 1000)
    try:
        for target in _targets(event, context, payload):
            path = target["path"]
            if not path:
                continue
            if _under_fixture(path):
                logger.warning("[orca] 目标在评测 fixture 下，不投影（ADR-027 D10）：%s", path)
                continue
            card_id = card_id_for(path, config)
            if card_id is None:
                logger.warning("[orca] 仓库未登记进 Orca 或外部 worktree 不可见，不投影：%s", path)
                continue
            if target["subtask"]:
                status, unread, body = STATUS_IN_PROGRESS, True, GATE_LABELS[target["status"]]
                text = comment(short_name(target["title"]), body, link=link)
            else:
                status, unread, body = card_fields(**_state(event, context, payload))
                text = comment(name, body, link=link if unread else "")
            try:
                set_card(card_id, comment=text, status=status, unread=unread)
            except OrcaError as exc:
                if exc.code == "selector_not_found":
                    _CARD_IDS.pop(path, None)   # Orca 侧数据变了：下次重新解析
                raise
    except OrcaError as exc:
        _log_projection(task_dir, event, False, started, str(exc))
        raise
    _log_projection(task_dir, event, True, started)
    if event == "on_gate" and gate.get("phase") == "cleared" and gate.get("kind") in PARK_KINDS:
        _refresh_parked(str(payload.get("repo") or ""), str(payload.get("task_id") or ""), config)


def _refresh_parked(repo: str, skip_task_id: str, config: Optional[dict]) -> None:
    """门解除后的重放：同一仓库还有别的任务停在人工门时，主检出卡片改显示那个任务。

    主检出卡片只有一个评论字段，多个任务先后停靠时后写覆盖先写。
    """
    from .web_confirm import read_pending
    parked = []
    for task_dir in sorted(AGENT_GO_DIR.glob("task-*")):
        if task_dir.name == skip_task_id:
            continue
        pending = read_pending(task_dir)
        if not pending:
            continue
        owner = pending.get("repo") or _load_meta(task_dir).get("repo")
        if owner == repo:
            parked.append((str(pending.get("ts") or ""), task_dir))
    if not parked:
        return
    replay_task(max(parked)[1], config)


# ── 重放（FR-A24）与链接回投（FR-A25）────────────────────────────────────


_DECISION_NAMES = {"approve": "approved", "approved": "approved",
                  "changes_requested": "changes-requested", "changes-requested": "changes-requested",
                  "reject": "rejected", "rejected": "rejected"}


def _review_decision(task_dir: Path) -> str:
    """最近一次审查决策。CLI 写 review.json，MCP 写 review_decision.json，两个都认。"""
    for name in ("review_decision.json", "review.json"):
        try:
            record = json.loads((task_dir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        decision = _DECISION_NAMES.get(str(record.get("decision") or "")) if isinstance(record, dict) else None
        if decision:
            return str(decision)
    return ""


def replay_state(task_dir: Path) -> dict:
    """任务此刻的卡片状态，按优先级取第一个有信息的：停靠中 → 有 meta 按 stage → 只剩门事件。

    Plan 门阶段没有 meta.json，停靠与超时的状态只能从停靠文件和门事件读。
    返回的是 card_fields 的关键字参数。
    """
    from .web_confirm import read_pending
    rows = _gate_rows(task_dir)
    last = rows[-1] if rows else None
    # 没有 meta.json 的任务（Plan 门阶段），进度只能取最近一条门事件里的计数
    trace_counts: dict = ({"completed": int(last[4].get("done") or 0), "total": int(last[4].get("total") or 0)}
                          if last else {})
    pending = read_pending(task_dir)
    stage = str((pending or {}).get("stage") or "")
    if stage in PARK_KINDS:
        return {"kind": stage, "phase": "raised", "counts": trace_counts}
    meta = _load_meta(task_dir)
    if meta:
        info = _stage_of(meta)
        if info.get("label") == "person/review" and _review_decision(task_dir) in ("changes-requested", "rejected"):
            return {"kind": "review", "phase": "cleared", "decision": _review_decision(task_dir),
                    "label": "person/review"}
        return {"label": str(info.get("label") or ""),
                "accepted": str(info.get("outcome") or "") == "ACCEPTED_DELIVERY"}
    if last is None:
        return {}
    phase, kind, _seq, _ts, _data = last
    if phase == "cleared":
        # 没有 meta 说明任务没有开工：停靠解除后运行就结束了，即人取消了它
        return {"kind": kind, "phase": "cleared", "decision": "N", "counts": trace_counts}
    return {"kind": kind, "phase": phase, "counts": trace_counts}


def _pending_field(task_dir: Path, key: str) -> str:
    """停靠文件里的附加字段（ADR-027：repo、task）。Plan 门阶段没有 meta.json，只在这里有。"""
    from .web_confirm import read_pending
    pending = read_pending(task_dir)
    return str((pending or {}).get(key) or "") if isinstance(pending, dict) else ""


def replay_task(task_dir: Path, config: Optional[dict], *, dry_run: bool = False) -> dict:
    """按 stage 与计数重算一个任务的卡片字段。用于乱序校正、门解除后刷新、Orca 元数据丢失后重建。

    ``dry_run`` 只算不写，也不调用 orca。
    """
    task_dir = Path(task_dir)
    state = dict(replay_state(task_dir))
    if not state:
        return {"ok": False, "reason": "no_state", "task_id": task_dir.name}
    meta = _load_meta(task_dir)
    repo = str(meta.get("repo") or _pending_field(task_dir, "repo"))
    state["counts"] = state.get("counts") or task_counts(meta)
    status, unread, body = card_fields(**state)
    result = {
        "ok": True, "task_id": task_dir.name, "repo": repo,
        "status": status, "unread": unread,
        "comment": comment(short_name(meta.get("task") or _pending_field(task_dir, "task"), task_dir.name), body,
                           link=deep_link(config, task_dir.name) if unread else ""),
    }
    if dry_run:
        return result
    if not repo:
        return dict(result, ok=False, reason="no_repo")
    card_id = card_id_for(repo, config)
    if card_id is None:
        return dict(result, ok=False, reason="repo_not_registered")
    set_card(card_id, comment=result["comment"], status=status, unread=unread)
    return result


def _posted_links(task_dir: Path) -> set:
    out = set()
    for event in events.read_events(str(task_dir)):
        if event.get("type") == "orca_reference":
            data = _dict(event.get("data"))
            if data.get("url"):
                out.add(str(data["url"]))
    return out


def back_post_links(task_dir: Path, config: Optional[dict]) -> dict:
    """PR 建好之后，把链接挂到仓库的主检出卡片。没有链接或仓库未登记时什么都不做。

    同一条链接只挂一次：挂过的记在 events.jsonl 的 orca_reference 行里。
    """
    if not enabled(config):
        return {"ok": False, "reason": "disabled"}
    meta = _load_meta(task_dir)
    links = [str(meta.get(key) or "").strip() for key in ("pr_url", "issue_url")]
    links = [link for link in links if link.startswith(("http://", "https://"))]
    repo = str(meta.get("repo") or "")
    if not links or not repo:
        return {"ok": False, "reason": "no_links"}
    card_id = card_id_for(repo, config)
    if card_id is None:
        return {"ok": False, "reason": "repo_not_registered", "repo": repo}
    posted = _posted_links(task_dir)
    fresh = []
    for link in links:
        if link in posted:
            continue
        add_reference(link, card_id)
        events.emit_event(str(task_dir), "orca_reference", url=link)
        fresh.append(link)
    return {"ok": True, "links": fresh}


# ── 命令面冒烟（G-10）────────────────────────────────────────────────────


def _help_text(args: list) -> str:
    try:
        proc = subprocess.run(["orca", *args, "--help"], capture_output=True, text=True,
                              timeout=COMMAND_TIMEOUT_SEC)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout or ""


def smoke(repo: str = "") -> dict:
    """命令面冒烟：只读，只打本机 Orca，不发请求到任何远端环境。

    Orca 客户端自动升级，命令面可能漂移。这里核对 agent_go 依赖的那几个面：
    命令可用、版本不低于实测的最低可用版本、``worktree set`` 仍有三个字段对应的旗标、
    全局仍有 ``--environment``、给定仓库能解析出卡片编号。
    """
    checks: dict = {}

    def put(name: str, ok: bool, detail: str) -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}

    version = cli_version()
    put("cli_present", bool(version), ".".join(str(part) for part in version) if version else "orca 命令不可用")
    put("version_ok", bool(version) and version >= MIN_CLI_VERSION,
        "最低可用 " + ".".join(str(part) for part in MIN_CLI_VERSION))
    if not version:
        return {"ok": False, "checks": checks}
    missing = [flag for flag in ("--worktree", "--comment", "--workspace-status", "--unread", "--read")
               if flag not in _help_text(["worktree", "set"])]
    put("set_flags", not missing, "缺少 " + " ".join(missing) if missing else "评论／看板状态／未读 旗标齐全")
    put("environment_flag", "--environment" in _help_text([]), "全局 --environment <selector>")
    if repo:
        card_id, failure = None, ""
        try:
            card_id = card_id_for(str(repo), None)
        except OrcaError as exc:
            failure = str(exc)
        put("repo_resolves", card_id is not None, card_id or failure or "selector_not_found：仓库未登记进 Orca")
    return {"ok": all(check["ok"] for check in checks.values()), "checks": checks}


# ── 度量（D12）：三项单列，不与 Accepted Delivery 混比 ───────────────────


def gate_metrics(task_dirs: Iterable) -> dict:
    """人工介入时长、超时取消数、投递成功率与投影延迟，全部由 events.jsonl 派生。"""
    minutes = 0.0
    pairs = timeouts = projected = succeeded = 0
    latencies: list = []
    for task_dir in task_dirs:
        raised: dict = {}
        for event in events.read_events(str(task_dir)):
            data = _dict(event.get("data"))
            etype = event.get("type")
            stamp = int(event.get("ts") or 0)
            key = (data.get("gate_kind"), data.get("gate_seq"))
            if etype == "gate_raised":
                raised[key] = stamp
            elif etype == "gate_cleared":
                start = raised.pop(key, None)
                if start is not None:
                    minutes += max(0.0, (stamp - start) / 60000.0)
                    pairs += 1
            elif etype == "gate_timeout":
                raised.pop(key, None)
                timeouts += 1          # 超时取消的不计入人工介入时长
            elif etype == "orca_projection":
                projected += 1
                if data.get("ok"):
                    succeeded += 1
                if data.get("latency_ms") is not None:
                    latencies.append(float(data["latency_ms"]))
    return {
        "gates_cleared": pairs,
        "human_intervention_minutes": round(minutes, 2),
        "gate_timeouts": timeouts,
        "projection_total": projected,
        "projection_succeeded": succeeded,
        "projection_success_rate": round(succeeded / projected, 4) if projected else None,
        "projection_latency_ms": ({"mean": round(sum(latencies) / len(latencies), 1),
                                   "max": max(latencies)} if latencies else None),
    }
