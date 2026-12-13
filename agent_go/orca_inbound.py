"""Orca 入站与接管（ADR-027 D6、D7、D10）。

`orca_bridge` 管出站：把状态投影到 Orca 卡片。本模块管进来的几条路：

- ``precheck``：发射前的冻结预检。swe-eval 在批跑、引擎有流量、评测 fixture 不干净，任一成立就不放行。
- ``submit``：通道一（半无人值守）。再跑一次预检，经看板建卡，由人在 Web 台派发。
- ``adopt``／``release``：把失败子任务的现场交给人在 Orca 里修。
- ``template``／``selfcheck``：通道二（无人值守）的环境模板与启动自检。

与出站同一套边界：agent_go 不代人在 Orca 里登记仓库；除「这个 worktree 认不认得」「清理规则
会不会删它」两问之外不读 Orca 的状态；不替人拉起会话，只打印启动命令。

默认全关：``orca.inbound_enabled`` 不是 true 时，``submit`` 与来源为 Orca 的运行都被拒绝。
命令行都是 argv 数组，不过 shell。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import events, orca_bridge
from .config import AGENT_GO_DIR
from .exit_codes import EX_ERROR, EX_USAGE
from .orca_bridge import OrcaError

logger = logging.getLogger(__name__)

CLEAR = "clear"          # 判据不成立
FROZEN = "frozen"        # 判据成立：批在跑或引擎有流量
UNKNOWN = "unknown"      # 读不到，无法确认——与冻结同样不放行

ENGINE_LOG_WINDOW_SEC = 600        # 引擎日志看最近 10 分钟
SESSION_IDLE_MIN_MAX = 15          # swe 会话空闲不到这个分钟数即视为批在跑
COMMAND_TIMEOUT_SEC = 15
PROBE_TIMEOUT_SEC = 5
LOG_TAIL_BYTES = 262144

ROUTE_HEADER = orca_bridge.ROUTE_HEADER
ROUTE_TARGET_HEADER = "X-Proxy-Route-Target"
ROUTE_FORCED = "local_forced"
ADOPTED_FILE = ".adopted"
AGENT_ID = "claude"                 # 请求头配方只对 Claude Code 成立
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_LOG_STAMP_RE = re.compile(r"^\s*(\d{1,2}):(\d{2}):(\d{2})")
_CLAIMS_RE = re.compile(r"活占位\s+(\d+)\s*个")


class InboundError(Exception):
    """入站与接管的拒绝。``exit_code`` 是命令该用的退出码。"""

    def __init__(self, message: str, exit_code: int = EX_USAGE) -> None:
        super().__init__(message)
        self.exit_code = int(exit_code)


# ── 外部位置：都从配置读，不把某台机器的目录写死在代码里 ─────────────────────


def proxy_url(config: Optional[dict]) -> str:
    """代理地址。``orca.proxy_url`` 优先，其次沿用 ``local_model_manager.proxy_url``。"""
    cfg = orca_bridge.section(config)
    value = str(cfg.get("proxy_url") or "").strip()
    if value:
        return value.rstrip("/")
    local = config.get("local_model_manager") if isinstance(config, dict) else None
    return str(local.get("proxy_url") or "").rstrip("/") if isinstance(local, dict) else ""


def engine_log_path(config: Optional[dict]) -> Optional[Path]:
    raw = str(orca_bridge.section(config).get("engine_log") or "").strip()
    return Path(raw).expanduser() if raw else None


def swe_eval_dir(config: Optional[dict]) -> Optional[Path]:
    raw = str(orca_bridge.section(config).get("swe_eval_dir") or "").strip()
    return Path(raw).expanduser() if raw else None


def fixtures_dir(config: Optional[dict]) -> Path:
    """评测 fixture 的根目录（ADR-027 D10）。默认取本仓的 eval_suite/fixtures。"""
    raw = str(orca_bridge.section(config).get("fixtures_dir") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parent.parent / "eval_suite" / "fixtures"


# ── 预检（D6）─────────────────────────────────────────────────────────────


def _row(check_id: str, label: str, state: str, detail: str) -> dict:
    return {"id": check_id, "label": label, "state": state, "detail": detail}


def _pid_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, TypeError, ValueError):
        return False
    except PermissionError:
        return True       # 进程在，只是不归当前用户
    return True


def _get_json(url: str, timeout: float) -> tuple:
    """回环地址直连的 GET。返回 (数据, 错误种类, 说明)；错误种类为空表示成功。

    错误种类：``refused``（没有进程在监听）、``http``、``network``。
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace")), "", ""
    except urllib.error.HTTPError as exc:
        return None, "http", f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        refused = isinstance(exc.reason, ConnectionRefusedError)
        return None, "refused" if refused else "network", str(exc.reason)[:120]
    except (OSError, ValueError) as exc:
        return None, "network", str(exc)[:120]


def _check_proc() -> dict:
    """判据 1：``run_agent.py`` 进程在跑。"""
    try:
        proc = subprocess.run(["pgrep", "-f", "run_agent.py"], capture_output=True, text=True,
                              timeout=COMMAND_TIMEOUT_SEC)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _row("proc", "run_agent 进程", UNKNOWN, f"无法执行 pgrep：{exc}")
    pids = proc.stdout.split()
    if proc.returncode == 0 and pids:
        return _row("proc", "run_agent 进程", FROZEN, f"swe-eval 批进程在跑（pid {', '.join(pids[:5])}）")
    if proc.returncode == 1:
        return _row("proc", "run_agent 进程", CLEAR, "没有 run_agent.py 进程")
    return _row("proc", "run_agent 进程", UNKNOWN, f"pgrep 退出码 {proc.returncode}")


def _check_sessions(config: Optional[dict]) -> dict:
    """判据 2：代理的会话账本里有空闲不到 15 分钟的 ``swe`` 会话。覆盖批内空档。"""
    url = proxy_url(config)
    if not url:
        return _row("sessions", "swe 会话", UNKNOWN, "没有代理地址：设 orca.proxy_url")
    data, error, detail = _get_json(f"{url}/api/sessions", PROBE_TIMEOUT_SEC)
    if error == "refused":
        return _row("sessions", "swe 会话", CLEAR, "代理没有在监听，没有批会经过它")
    if error:
        return _row("sessions", "swe 会话", UNKNOWN, f"读不到代理会话账本（{detail}）")
    rows = data.get("sessions") if isinstance(data, dict) else data
    rows = rows if isinstance(rows, list) else []
    active = 0
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("key") or "").startswith("swe"):
            continue
        raw_idle = row.get("idle_min")
        try:
            idle = 0.0 if raw_idle is None else float(raw_idle)
        except (TypeError, ValueError):
            idle = 0.0          # 读不到空闲时长时从严：按活跃算
        if idle < SESSION_IDLE_MIN_MAX:
            active += 1
    if active:
        return _row("sessions", "swe 会话", FROZEN, f"{active} 个 swe 会话空闲不到 {SESSION_IDLE_MIN_MAX} 分钟")
    return _row("sessions", "swe 会话", CLEAR, f"在册 {len(rows)} 个会话，没有活跃的 swe 会话")


def _check_engine_log(config: Optional[dict]) -> dict:
    """判据 3：引擎日志最近 10 分钟有 ``Started · request``。覆盖一切流量，含不经代理的直连。"""
    path = engine_log_path(config)
    if path is None:
        return _row("engine_log", "引擎日志", UNKNOWN, "没有引擎日志路径：设 orca.engine_log")
    try:
        stat = path.stat()
    except OSError as exc:
        return _row("engine_log", "引擎日志", UNKNOWN, f"读不到引擎日志（{exc}）")
    if time.time() - stat.st_mtime > ENGINE_LOG_WINDOW_SEC:
        return _row("engine_log", "引擎日志", CLEAR, f"日志 {ENGINE_LOG_WINDOW_SEC // 60} 分钟内没有新行")
    with path.open("rb") as handle:
        handle.seek(max(0, stat.st_size - LOG_TAIL_BYTES))
        tail = handle.read().decode("utf-8", "replace")
    now = datetime.now()
    now_sec = now.hour * 3600 + now.minute * 60 + now.second
    for line in reversed(tail.splitlines()):
        if "Started · request" not in line:
            continue
        found = _LOG_STAMP_RE.match(line)
        if not found:
            return _row("engine_log", "引擎日志", UNKNOWN, "引擎日志的请求行没有可识别的时间戳")
        stamp = int(found.group(1)) * 3600 + int(found.group(2)) * 60 + int(found.group(3))
        age = (now_sec - stamp) % 86400       # 行里只有时刻，跨午夜按取模处理
        if age <= ENGINE_LOG_WINDOW_SEC:
            return _row("engine_log", "引擎日志", FROZEN, f"引擎 {age // 60} 分钟前还在处理请求")
        return _row("engine_log", "引擎日志", CLEAR, "最近一条请求在 10 分钟之前")
    return _row("engine_log", "引擎日志", CLEAR, "日志尾部没有请求行")


def _swe_root(config: Optional[dict]) -> tuple:
    root = swe_eval_dir(config)
    if root is None:
        return Path(), "没有 swe-eval 目录：设 orca.swe_eval_dir"
    if not root.is_dir():
        return root, f"swe-eval 目录不存在：{root}"
    return root, ""


def _check_batch_state(config: Optional[dict]) -> dict:
    """判据 4（swe-eval 的 A）：``state == running`` 且 ``pid`` 存活。``state`` 不能单用，有陈旧记录。"""
    root, problem = _swe_root(config)
    if problem:
        return _row("batch_state", "swe-eval 批状态", UNKNOWN, problem)
    running = []
    for path in sorted((root / "results" / "experiments").glob("*/batch.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("state") == "running" and _pid_alive(data.get("pid")):
            running.append(path.parent.name)
    if running:
        return _row("batch_state", "swe-eval 批状态", FROZEN, "批在跑：" + "、".join(running[:3]))
    return _row("batch_state", "swe-eval 批状态", CLEAR, "没有 state=running 且进程存活的批")


def _check_batch_lock(config: Optional[dict]) -> dict:
    """判据 5（swe-eval 的 B）：批锁存在且持有者存活。锁随每个 run_agent 进程创建和删除，有空档，不能单用。"""
    root, problem = _swe_root(config)
    if problem:
        return _row("batch_lock", "swe-eval 批锁", UNKNOWN, problem)
    lock = root / "results" / ".batch.lock"
    if not lock.exists():
        return _row("batch_lock", "swe-eval 批锁", CLEAR, "没有批锁")
    try:
        data = json.loads(lock.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    pid = data.get("pid") if isinstance(data, dict) else None
    if pid is None:
        return _row("batch_lock", "swe-eval 批锁", UNKNOWN, "批锁存在，但读不出持有者 pid")
    if _pid_alive(pid):
        return _row("batch_lock", "swe-eval 批锁", FROZEN, f"批锁被 pid {pid} 持有")
    return _row("batch_lock", "swe-eval 批锁", CLEAR, f"批锁的持有者 pid {pid} 已不在（陈旧锁）")


def _check_probe_claims(config: Optional[dict]) -> dict:
    """判据 6（swe-eval 的 C）：世代门取样前落的占位还活着。覆盖取样窗。"""
    root, problem = _swe_root(config)
    if problem:
        return _row("probe_claims", "swe-eval 取样占位", UNKNOWN, problem)
    script = root / "scripts" / "probe_claim.py"
    if not script.is_file():
        return _row("probe_claims", "swe-eval 取样占位", UNKNOWN, f"没有 {script}")
    try:
        proc = subprocess.run([sys.executable, str(script), "list"], cwd=str(root), capture_output=True,
                              text=True, timeout=COMMAND_TIMEOUT_SEC)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _row("probe_claims", "swe-eval 取样占位", UNKNOWN, f"probe_claim.py list 没跑成（{exc}）")
    found = _CLAIMS_RE.search(proc.stdout + "\n" + proc.stderr)
    if proc.returncode != 0 or not found:
        return _row("probe_claims", "swe-eval 取样占位", UNKNOWN, "probe_claim.py list 的输出无法识别")
    count = int(found.group(1))
    if count:
        return _row("probe_claims", "swe-eval 取样占位", FROZEN, f"{count} 个取样占位在活")
    return _row("probe_claims", "swe-eval 取样占位", CLEAR, "没有活的取样占位")


def check_fixtures(config: Optional[dict]) -> dict:
    """评测 fixture 是否与各自基线一致（ADR-027 D10 机器面第 3 处）。

    任一 fixture 的 ``git status --porcelain`` 非空即不干净。
    """
    root = fixtures_dir(config)
    dirty = []
    total = 0
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if not (child / ".git").exists():
                continue
            total += 1
            try:
                proc = subprocess.run(["git", "-C", str(child), "status", "--porcelain"],
                                      capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SEC)
            except (OSError, subprocess.TimeoutExpired) as exc:
                dirty.append(f"{child.name}（无法读取：{exc}）")
                continue
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            if proc.returncode != 0:
                dirty.append(f"{child.name}（git status 退出码 {proc.returncode}）")
            elif lines:
                dirty.append(f"{child.name}（{len(lines)} 处未提交改动，如 {lines[0].strip()[:40]}）")
    return {"clean": not dirty, "checked": total, "dirty": dirty,
            "detail": "；".join(dirty) if dirty else f"{total} 个 fixture 都干净"}


def _guarded(check: Callable[[], dict]) -> dict:
    """跑一个判据。判据自己出错也算「无法确认」，不让预检因内部错误而放行或崩溃。"""
    try:
        return check()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[orca] 预检的一项判据出错（按无法确认处理）: %s", exc)
        return _row("error", "预检自身", UNKNOWN, f"预检的一项判据出错：{str(exc)[:160]}")


def precheck(config: Optional[dict], *, require_web: bool = False) -> dict:
    """冻结预检（ADR-027 D6）。永远返回报告，不抛错——预检自身出错也算「无法确认」，不放行。

    通过的条件：六个「批跑进行中」判据都不成立，评测 fixture 干净。
    ``require_web``（来源为 ``orca:auto`` 的运行）另加一条：Web 台可达。任务会停在人工门，
    没有处理入口的停靠等于丢任务。
    """
    checks = [_guarded(lambda: _check_proc()), _guarded(lambda: _check_sessions(config)),
              _guarded(lambda: _check_engine_log(config)), _guarded(lambda: _check_batch_state(config)),
              _guarded(lambda: _check_batch_lock(config)), _guarded(lambda: _check_probe_claims(config))]
    fixtures = _guarded(lambda: check_fixtures(config))
    if "clean" not in fixtures:
        fixtures = {"clean": False, "checked": 0, "dirty": [], "detail": fixtures["detail"]}
    web_ok = orca_bridge.probe_web(config)
    reasons = [f"{row['label']}：{row['detail']}" for row in checks if row["state"] != CLEAR]
    if not fixtures["clean"]:
        reasons.append(f"评测 fixture 不干净：{fixtures['detail']}")
    if require_web and not web_ok:
        reasons.append(f"Web 台不可达（{orca_bridge.web_base_url(config)}）")
    return {
        "ok": not reasons,
        "frozen": any(row["state"] == FROZEN for row in checks),
        "reasons": reasons,
        "checks": checks,
        "fixtures": fixtures,
        "web_ok": web_ok,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# ── 通道一：submit 建卡 ────────────────────────────────────────────────────


def _resolve_repo(repo: str) -> Path:
    path = Path(str(repo or "").strip()).expanduser()
    if not str(repo or "").strip() or not path.is_dir():
        raise InboundError(f"仓库路径不存在或不是目录：{repo or '(空)'}")
    return path.resolve()


def _refuse_fixture(path: Path, what: str) -> None:
    if orca_bridge.under_fixture(str(path)):
        raise InboundError(f"{what}在评测 fixture 下，不能作为 agent 的工作区（ADR-027 D10）：{path}")


def load_pack_info(name: str) -> dict:
    """场景包的名称、版本与标题；包不可用时抛 InboundError。"""
    from .packs import PackError, load_pack, validate_pack
    try:
        pack, _pack_dir = load_pack(name)
        validate_pack(pack)
    except PackError as exc:
        raise InboundError(f"场景包不可用：{exc}") from exc
    title = str(pack.get("title") or pack.get("summary") or pack.get("description") or "").strip()
    return {"name": str(pack.get("name")), "version": str(pack.get("version") or ""),
            "title": title[:120], "description": str(pack.get("description") or "").strip()[:500]}


def submit(pack: str, repo: str, config: Optional[dict], *, dry_run: bool = False) -> dict:
    """通道一（ADR-027 D6）：再跑一次预检，经看板建一张 ``automation=manual`` 的卡，带 ``origin``。

    人在 Web 台看板里派发；``manual`` 的卡片派发时强制 ``confirm_mode=web``（既有行为），于是停在 Plan 门。
    """
    if not orca_bridge.inbound_enabled(config):
        raise InboundError("入站未开启：把 orca.inbound_enabled 设为 true 后再建卡（ADR-027 D9）。")
    _refuse_fixture(Path(str(repo or "")), "目标仓库")     # 先于存在性检查：路径落在 fixture 下就是不行
    repo_path = _resolve_repo(repo)
    info = load_pack_info(pack)
    report = precheck(config)
    if not report["ok"]:
        raise InboundError("预检未通过，不建卡：" + "；".join(report["reasons"]), EX_ERROR)
    title = f"[场景包 {info['name']}] {info['title'] or '（无标题）'}"
    card_view = {"title": title, "type": "implementation", "stage": "implementation",
                 "repo": str(repo_path), "automation": "manual",
                 "origin": orca_bridge.ORIGIN_SUBMIT, "pack": info["name"]}
    if dry_run:
        return {"ok": True, "dry_run": True, "card": card_view, "precheck": report}
    from . import kanban
    card = kanban.create_card(title=title, type="implementation", stage="implementation",
                              repo=str(repo_path), description=info["description"],
                              automation="manual", origin=orca_bridge.ORIGIN_SUBMIT, pack=info["name"])
    return {"ok": True, "dry_run": False, "card_id": str(card.get("id") or ""), "card": card_view,
            "precheck": report}


# ── 接管与释放（D7）───────────────────────────────────────────────────────


def _task_running(task_dir: Path) -> bool:
    """任务锁是否被占用（run 与 resume 持有 ``.task.lock``）。锁文件不存在即没有持有者。"""
    import fcntl
    lock_path = task_dir / ".task.lock"
    if not lock_path.exists():
        return False
    with lock_path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return False


def _preserved(task_dir: Path) -> dict:
    """带 ``.preserved``（终态现场）的子任务：{子任务编号: 现场记录}。"""
    out = {}
    for marker in sorted(task_dir.glob("*/.preserved")):
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        out[marker.parent.name] = data if isinstance(data, dict) else {}
    return out


def adopted_markers(task_dir: Path) -> list:
    """任务里所有 ``.adopted`` 标记的路径。"""
    return sorted(task_dir.glob(f"*/{ADOPTED_FILE}"))


def default_prompt(task_id: str, sub_id: str, preserved: dict) -> str:
    reason = " ".join(str(preserved.get("failure_reason") or "").split())[:160]
    return (f"修复 agent_go 子任务 {sub_id} 的失败，并把修复提交到当前分支。失败原因：{reason or '（未记录）'}。"
            f"不要合并；修完由人运行 agent_go resume {task_id} 续跑。")


def launch_command(worktree: str, prompt: str) -> str:
    """接管的启动命令（ADR-027 D7）。用 ``path:`` 不用 ``branch:``；按 shell 规则转义。"""
    return " ".join(shlex.quote(part) for part in (
        "orca", "agent", "launch", "--agent", AGENT_ID, "--worktree", f"path:{worktree}", "--prompt", prompt))


def cleanup_verdict(worktree: str) -> dict:
    """Orca 清理规则对这个 worktree 的评估：{action, cause}。预览里没有它时返回空字典。"""
    data = orca_bridge._run(["workspace", "cleanup", "preview"], COMMAND_TIMEOUT_SEC)
    result = data.get("result")
    for row in (result.get("rows") if isinstance(result, dict) else []) or []:
        if isinstance(row, dict) and str(row.get("path") or "") == worktree:
            verdict = row.get("evaluation")
            return dict(verdict) if isinstance(verdict, dict) else {}
    return {}


def adopt(task_id: str, config: Optional[dict], *, sub: str = "", prompt: str = "") -> dict:
    """把失败子任务的现场交给人在 Orca 里修：写 ``.adopted``，输出启动命令。

    只对带 ``.preserved`` 的 worktree；在跑的任务不可被采用。不替人拉起会话。
    """
    task_dir = AGENT_GO_DIR / str(task_id)
    if not (task_dir / "meta.json").is_file():
        raise InboundError(f"任务不存在或没有 meta.json：{task_id}")
    if _task_running(task_dir):
        raise InboundError(f"任务 {task_id} 正在运行，不能采用（ADR-027 D7）。等它结束，或先取消。")
    preserved = _preserved(task_dir)
    if sub and sub not in preserved:
        raise InboundError(f"子任务 {sub} 没有保留的现场（.preserved），不能采用。")
    chosen = {sub: preserved[sub]} if sub else preserved
    if not chosen:
        raise InboundError("这个任务没有任何子任务保留了现场（.preserved），不能采用。")
    repo = str(orca_bridge._load_meta(task_dir).get("repo") or "")
    results = []
    for sub_id in sorted(chosen):
        worktree = task_dir / sub_id / "work"
        _refuse_fixture(worktree, "现场 worktree")
        try:
            card_id = orca_bridge.card_id_for(str(worktree), config)
        except OrcaError as exc:
            raise InboundError(f"问 Orca 时出错（{exc}）。采用中止，没有写任何标记。", EX_ERROR) from exc
        if card_id is None:
            # 先判登记：仓库没登记时不必再问清理规则（也就不会在没装 orca 的环境里误报成查询失败）
            raise InboundError(
                "任务所属的仓库没有登记进 Orca，或这个 worktree 不可见。先由人登记："
                f"orca repo add --path {repo or '<仓库路径>'}（登记不可撤销，agent_go 不代劳）。", EX_ERROR)
        try:
            verdict = cleanup_verdict(str(worktree))
        except OrcaError as exc:
            raise InboundError(f"问 Orca 时出错（{exc}）。采用中止，没有写任何标记。", EX_ERROR) from exc
        if verdict.get("action") != "keep":
            raise InboundError(
                f"Orca 的清理规则不会保留这个 worktree（{verdict.get('action') or '未评估'}："
                f"{verdict.get('cause') or ''}）。采用中止：先在 Orca 的设置里调整清理规则。", EX_ERROR)
        command = launch_command(str(worktree), prompt or default_prompt(task_id, sub_id, chosen[sub_id]))
        marker = task_dir / sub_id / ADOPTED_FILE
        marker.write_text(json.dumps({
            "adopted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "task_id": str(task_id), "sub_id": sub_id, "worktree": str(worktree),
            "branch": str(chosen[sub_id].get("branch") or ""), "command": command,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        events.emit_event(str(task_dir), "orca_adopt", sub_id=sub_id, worktree=str(worktree))
        results.append({"sub_id": sub_id, "worktree": str(worktree), "command": command,
                        "status": str(chosen[sub_id].get("status") or ""),
                        "failure_reason": str(chosen[sub_id].get("failure_reason") or "")[:160]})
    return {"ok": True, "task_id": str(task_id), "adopted": results, "notes": [
        "拉起的会话用的是你自己的 Claude Code 配置（端点、模型、权限模式），与 agent_go 的 worker 路由无关。",
        f"修复提交留在子任务分支上之后，运行 agent_go resume {task_id} 续跑：worker 是在修复之上重跑，"
        "然后验证，下游子任务随之解锁——这不是「只验收修复」，worker 可能改动修复内容。",
        "现场标了 .adopted：clean 会跳过这个任务，直到你运行 agent_go orca release --task "
        f"{task_id}。",
    ]}


def release(task_id: str, *, sub: str = "") -> dict:
    """删除 ``.adopted`` 标记（ADR-027 D7）。之后 clean 才会清这个任务。"""
    task_dir = AGENT_GO_DIR / str(task_id)
    if not task_dir.is_dir():
        raise InboundError(f"任务不存在：{task_id}")
    markers = [task_dir / sub / ADOPTED_FILE] if sub else adopted_markers(task_dir)
    released = []
    for marker in markers:
        if not marker.is_file():
            continue
        marker.unlink()
        events.emit_event(str(task_dir), "orca_release", sub_id=marker.parent.name)
        released.append(marker.parent.name)
    if not released:
        raise InboundError(f"任务 {task_id} 没有 .adopted 标记" + (f"（子任务 {sub}）" if sub else "") + "。")
    return {"ok": True, "task_id": str(task_id), "released": released}


# ── 通道二：模板与启动自检（D6）────────────────────────────────────────────


def template(pack: str, repo: str, config: Optional[dict], *, run_id: str = "", task: str = "") -> dict:
    """通道二的环境模板：settings 的 env 块、提示词、预检与自检命令。

    每次渲染都新生成 ``run_id`` 与会话键：键以 ``orc`` 加 5 位十六进制开头，前 8 位即唯一段
    （代理日志只留前 8 位）。渲染结果由人写进 automation。
    """
    info = load_pack_info(pack)
    _refuse_fixture(Path(str(repo or "")), "目标仓库")
    repo_path = _resolve_repo(repo)
    base = proxy_url(config)
    if not base:
        raise InboundError("没有代理地址：设 orca.proxy_url（模板要把 ANTHROPIC_BASE_URL 指向代理）。")
    rid = str(run_id or "").strip() or (
        datetime.now(timezone.utc).strftime("orc-%Y%m%dT%H%M%SZ-")
        + hashlib.md5(os.urandom(16)).hexdigest()[:4])      # 带随机尾：同一秒渲染两次也不撞号
    if not RUN_ID_RE.match(rid):
        raise InboundError("run_id 只能用字母、数字、连字符、下划线，不超过 40 个字符。")
    session_key = f"orc{hashlib.md5(rid.encode('utf-8')).hexdigest()[:5]}-{rid}"
    # run 的仓库与任务都是位置参数（`--repo` 不存在，2026-12-13 端到端验证抓到）
    task_text = str(task or "").strip() or f"按场景包 {info['name']} 的规格执行任务"
    run_command = " ".join(shlex.quote(part) for part in (
        "agent_go", "run", str(repo_path), task_text, "--yes", "--pack", info["name"]))
    prompt = f"只执行下面这一条命令，然后原样报告它的输出，不要做别的：\n{run_command}"
    automation = " ".join(shlex.quote(part) for part in (
        "orca", "automations", "create", "--name", f"agent-go-{info['name']}", "--provider", AGENT_ID,
        "--workspace", f"path:{repo_path}", "--prompt", prompt,
        "--precheck", "agent_go orca precheck"))
    return {
        "run_id": rid,
        "session_key": session_key,
        "settings_env": {
            "ANTHROPIC_BASE_URL": base,
            "ANTHROPIC_CUSTOM_HEADERS": f"X-Claude-Code-Session-Id: {session_key}\n{ROUTE_HEADER}",
            "AGENT_GO_ORIGIN": f"{orca_bridge.ORIGIN_AUTO_PREFIX}:{rid}",
        },
        "prompt": prompt,
        "run_command": run_command,
        "precheck_command": "agent_go orca precheck",
        "selfcheck_command": "agent_go orca selfcheck",
        "automation_command": automation,
        "notes": [
            "settings 的 env 块要逐字写入。不带 X-Proxy-Route-To 时，Orca 拉起的 Claude 走你自己的端点，请求会上云。",
            "Orca 的 automation 没有逐次运行注入环境变量的入口（2026-12-13 核对 orca automations create --help）："
            "同一个 automation 的多次运行共用这里的会话键与 run_id。",
            "Run now 与 orca automations run 会绕过 --precheck；run 自己还会再预检一次，判冻结则拒绝启动。",
            "交付分支从仓库主检出的当前分支切出；--repo 指向主检出，不指向 automation 新建的 worktree。",
            "通道二随 ENT-7 的进度开放：真实业务场景包落地之前，只用示例包验证链路。",
        ],
    }


def selfcheck(env: Optional[dict] = None, *, model: str = "", timeout: float = 30.0) -> dict:
    """启动自检：带模板给的头发一次最小请求，核对响应头 ``X-Proxy-Route-Target: local_forced``。

    成本是一次请求。请求没发到代理、或响应头不是 local_forced，都不算通过——这时会话的请求
    可能被送云，不该继续。
    """
    source = os.environ if env is None else env
    base = str(source.get("ANTHROPIC_BASE_URL") or "").strip().rstrip("/")
    custom = str(source.get("ANTHROPIC_CUSTOM_HEADERS") or "")
    if not base:
        return {"ok": False, "reason": "环境里没有 ANTHROPIC_BASE_URL：模板的 env 块没有生效。"}
    if ROUTE_HEADER not in custom:
        return {"ok": False, "reason": f"ANTHROPIC_CUSTOM_HEADERS 里没有「{ROUTE_HEADER}」。"}
    headers: dict = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
    for line in custom.splitlines():
        name, sep, value = line.partition(":")
        if sep and name.strip():
            headers[name.strip()] = value.strip()
    if source.get("ANTHROPIC_API_KEY"):
        headers["x-api-key"] = str(source["ANTHROPIC_API_KEY"])
    elif source.get("ANTHROPIC_AUTH_TOKEN"):
        headers["Authorization"] = f"Bearer {source['ANTHROPIC_AUTH_TOKEN']}"
    body = json.dumps({"model": model or str(source.get("ANTHROPIC_MODEL") or "default"), "max_tokens": 1,
                       "messages": [{"role": "user", "content": "ping"}]}).encode("utf-8")
    request = urllib.request.Request(f"{base}/v1/messages", data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    response: Any = None
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc          # 4xx/5xx 也带响应头，路由头照样要核对
    except Exception as exc:  # noqa: BLE001 — 连接层任何失败都只是「没发到」
        return {"ok": False, "reason": f"请求没有发到代理（{str(exc)[:160]}）：本地链路不通时不该继续。"}
    target = ""
    raw_headers = getattr(response, "headers", None)
    if raw_headers is not None:
        target = str(raw_headers.get(ROUTE_TARGET_HEADER) or "")
    try:
        response.close()
    except Exception:  # noqa: BLE001
        pass
    if target == ROUTE_FORCED:
        return {"ok": True, "route_target": target}
    return {"ok": False, "route_target": target,
            "reason": f"响应头 {ROUTE_TARGET_HEADER}={target or '（没有）'}，不是 {ROUTE_FORCED}："
                      "这个会话的请求没有被强制走本地。"}
