"""事件触发器内核（T-C1）：issue/定时/文件事件自动建看板卡片入队（无人值守前提），默认关。

设计要点：
  - 规则文件 ~/.agent_go/triggers.json 默认不存在 → 功能整体关闭，check_once 直接返回零动作
    （无人值守默认安全；写规则文件即显式开启）。
  - 三类触发器（type）：
      github_issue  match {repo, label?}：gh issue list --json number,title,labels 拉取 open issue，
                    按 issue number 去重（gh 失败不回写 seen，防恢复后重复建卡）；
      interval      match {every_minutes}：距上次触发 ≥ every_minutes 分钟才触发；
                    无上次记录（首次观察）视为到期，触发后回写时间戳；
      file_watch    match {dir, glob?}：首次观察仅记基线不触发（防已有文件卡片风暴），
                    之后新出现文件才触发，按文件路径去重。
  - 去重状态持久化 ~/.agent_go/triggers_state.json（tmp + os.replace 原子写）；
    仅在某规则本轮全部建卡成功（或完成基线记录）后才回写该规则状态——建卡失败保留旧状态
    以便下轮重试（代价：部分建卡成功后异常时，同轮已建卡片可能下轮重复，见 fail-open 取舍）。
  - 卡片创建走 kanban 公开 API（create_card + update_card），不直写 kanban.json；
    automation 默认 "manual"（人工确认计划——沿用看板 W1 纪律）。
  - 放权三档（P1/ADR-023，对齐 dsh-superagent 的 accept mode）：
      auto（默认，向后兼容）＝建卡并派发；
      observe＝评估并写决策日志 ~/.agent_go/triggers_decisions.jsonl（would_accept +
              拟建卡片），**不建卡、不派发**；状态照常推进（切换 auto 后不补做历史事件）；
      off＝跳过该规则（不评估、不记日志、不推进状态）。
    非法取值 fail-safe 落 observe + warning（最安全：只记录不动作）。
  - fail-open：任何单条规则异常只 warning 不中断其余规则（与其他增强模块同级容错）。

规则 schema（triggers.json）：
  {"triggers": [{
      "name": "weekly-report",             # 唯一标识（去重状态键；重名规则互相覆盖状态）
      "type": "github_issue|interval|file_watch",
      "enabled": true,                     # false 跳过（缺省视为启用）
      "accept_mode": "auto|observe|off",   # 默认 auto；observe 只记决策日志不建卡
      "match": {...按类型...},             # github_issue: {repo, label?} / interval: {every_minutes}
                                           # file_watch: {dir, glob?}
      "kanban_column": "brainstorm",       # kanban STAGES 之一，默认 brainstorm
      "card": {"title_prefix": "",         # 卡片标题前缀（拼在建卡标题前）
               "card_type": "discussion",  # kanban 卡片类型（implementation/periodic 须配 card.repo）
               "automation": "manual",     # 默认 manual（W1：人工确认，不自动派发）
               "repo": ""}}]               # 可选目标仓库路径（implementation/periodic 卡片必填）
  }
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, List, Optional, Tuple

from . import kanban
from .config import AGENT_GO_DIR

logger = logging.getLogger(__name__)

DEFAULT_COLUMN = "brainstorm"
DEFAULT_CARD_TYPE = "discussion"
DEFAULT_AUTOMATION = "manual"  # W1 纪律：触发器建卡默认人工确认，不自动派发
DEFAULT_ACCEPT_MODE = "auto"   # P1：默认保持既有行为（建卡+派发）
ACCEPT_MODES = ("auto", "observe", "off")

_GH_TIMEOUT = 30        # gh issue list 超时（秒）
_ISSUE_LIMIT = 100      # 单轮最多拉取的 issue 数
_MAX_SEEN = 500         # 每触发器去重记录上限（防状态文件无限膨胀）

# 事件元组：(dedup_key, 建卡基础标题, 卡片描述)
Event = Tuple[str, str, str]
# 状态回写元组：(状态分类键, 触发器名, 值)
StateUpdate = Tuple[str, str, Any]


# ── 路径与规则/状态读写 ───────────────────────────────────────


def rules_path() -> Path:
    """规则文件路径。运行时读模块级 AGENT_GO_DIR（测试可 monkeypatch）。"""
    return AGENT_GO_DIR / "triggers.json"


def state_path() -> Path:
    """去重状态文件路径。"""
    return AGENT_GO_DIR / "triggers_state.json"


def decisions_path() -> Path:
    """决策日志路径（P1）：每轮每个事件的 accept/observe 判定，append-only。"""
    return AGENT_GO_DIR / "triggers_decisions.jsonl"


def _record_decision(record: dict) -> None:
    """追加一条决策记录（fail-open：写失败只 warning，不影响触发器）。"""
    try:
        path = decisions_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": int(datetime.now().timestamp() * 1000), **record}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except OSError as e:
        logger.warning("triggers_decisions.jsonl 写入失败（忽略）: %s", e)


def _accept_mode(rule: dict) -> str:
    """解析规则放权档位；非法值 fail-safe 落 observe（只记录不动作）。"""
    raw = str(rule.get("accept_mode") or DEFAULT_ACCEPT_MODE).strip().lower()
    if raw in ACCEPT_MODES:
        return raw
    logger.warning("触发器 %r 的 accept_mode 非法（%r），按 observe 处理",
                   rule.get("name"), raw)
    return "observe"


def load_rules() -> List[dict]:
    """读规则列表；文件不存在 → []（功能整体关闭）；损坏/结构非法 → warning + []（fail-open）。"""
    path = rules_path()
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("triggers.json 读取失败，触发器功能关闭: %s", e)
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("triggers"), list):
        logger.warning("triggers.json 结构非法（缺 triggers 列表），触发器功能关闭")
        return []
    return [t for t in raw["triggers"] if isinstance(t, dict)]


def load_state() -> dict:
    """读去重状态；文件不存在/损坏 → {}（fail-open，重新基线/重新触发由用户重置规则名承担）。"""
    path = state_path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("triggers_state.json 读取失败，按空状态处理: %s", e)
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_state(state: dict) -> None:
    """原子写状态（tmp + os.replace）。"""
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ── 建卡（走 kanban 公开 API）─────────────────────────────────


def _create_card(rule: dict, title: str, description: str) -> dict:
    """经 kanban 公开 API 建卡（不直写 kanban.json），automation 按配置覆盖（默认 manual）。

    ``card.origin`` 可选：规则配置的固定来源标记（ADR-027 §12.5），建卡时写入；
    空＝不写（卡片与以前一致）。非法值由 create_card 校验拒绝。
    """
    cfg = rule.get("card")
    if not isinstance(cfg, dict):
        cfg = {}
    origin = str(cfg.get("origin") or "").strip()
    card = kanban.create_card(
        title=f"{cfg.get('title_prefix') or ''}{title}",
        type=str(cfg.get("card_type") or DEFAULT_CARD_TYPE),
        stage=str(rule.get("kanban_column") or DEFAULT_COLUMN),
        repo=str(cfg.get("repo") or ""),
        description=description,
        origin=origin,
    )
    automation = str(cfg.get("automation") or DEFAULT_AUTOMATION)
    if automation != card.get("automation"):
        card = kanban.update_card(card["id"], automation=automation)
    return card


def _proposal(rule: dict, title: str, description: str) -> dict:
    """observe 模式拟建卡片（与 _create_card 同参数，但不落库）——供人审阅。"""
    cfg = rule.get("card")
    if not isinstance(cfg, dict):
        cfg = {}
    return {
        "title": f"{cfg.get('title_prefix') or ''}{title}",
        "type": str(cfg.get("card_type") or DEFAULT_CARD_TYPE),
        "stage": str(rule.get("kanban_column") or DEFAULT_COLUMN),
        "repo": str(cfg.get("repo") or ""),
        "automation": str(cfg.get("automation") or DEFAULT_AUTOMATION),
        "origin": str(cfg.get("origin") or ""),
        "description": description,
    }


# ── 各类型评估器：返回 (事件列表, 状态回写)；状态回写由 check_once 在建卡成功后落盘 ──


def _fetch_issues(repo: str, label: str) -> Optional[List[dict]]:
    """gh issue list 拉取 open issue（subprocess 仅调 gh，capture_output=True）。

    成功返回 issue 列表（可为空）；任何失败（gh 缺失/超时/非零退出/非法 JSON）返回 None。
    """
    args = ["issue", "list", "--repo", repo, "--state", "open",
            "--json", "number,title,labels", "--limit", str(_ISSUE_LIMIT)]
    if label:
        args += ["--label", label]
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=_GH_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("gh issue list 执行失败（repo=%s）: %s", repo, e)
        return None
    if proc.returncode != 0:
        logger.warning("gh issue list 非零退出（repo=%s）: %s", repo, (proc.stderr or "").strip()[:200])
        return None
    try:
        data = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as e:
        logger.warning("gh issue list 输出非法 JSON（repo=%s）: %s", repo, e)
        return None
    return data if isinstance(data, list) else None


def _eval_github_issue(rule: dict, match: dict, state: dict,
                       now: datetime) -> Tuple[List[Event], Optional[StateUpdate]]:
    """拉取 open issue，按 issue number 去重生成事件。gh 失败 → 无事件且不回写 seen。"""
    name = rule["name"]
    repo = str(match.get("repo") or "").strip()
    if not repo:
        raise ValueError("github_issue 触发器缺 match.repo")
    issues = _fetch_issues(repo, str(match.get("label") or "").strip())
    if issues is None:
        return [], None
    seen = set((state.get("github_issue") or {}).get(name) or [])
    events: List[Event] = []
    numbers: List[int] = []
    for item in issues:
        if not isinstance(item, dict):
            continue
        raw_number = item.get("number")
        if raw_number is None:
            continue
        try:
            number = int(raw_number)
        except (TypeError, ValueError):
            continue
        numbers.append(number)
        if number in seen:
            continue
        title = str(item.get("title") or "").strip() or f"issue #{number}"
        events.append((f"{name}:issue:{number}", title, f"GitHub issue #{number}（{repo}）：{title}"))
    # seen 用本轮全量替换：已关闭 issue 落出列表后自然清除；gh 失败轮不走这里（seen 不动）
    return events, ("github_issue", name, numbers[-_MAX_SEEN:])


def _eval_interval(rule: dict, match: dict, state: dict,
                   now: datetime) -> Tuple[List[Event], Optional[StateUpdate]]:
    """距上次触发 ≥ every_minutes 分钟才触发；无上次记录（首次观察）视为到期。"""
    name = rule["name"]
    raw_every = match.get("every_minutes")
    if raw_every is None:
        raise ValueError(f"interval 触发器 every_minutes 非法: {raw_every!r}")
    try:
        every = float(raw_every)
    except (TypeError, ValueError):
        raise ValueError(f"interval 触发器 every_minutes 非法: {raw_every!r}")
    if every <= 0:
        raise ValueError(f"interval 触发器 every_minutes 须 > 0: {every}")
    last_iso = (state.get("interval") or {}).get(name)
    due = True
    if last_iso:
        try:
            due = (now - datetime.fromisoformat(str(last_iso))).total_seconds() >= every * 60
        except (TypeError, ValueError):
            due = True  # 状态损坏视为到期（fail-open）
    if not due:
        return [], None
    fired_iso = now.isoformat(timespec="seconds")
    events: List[Event] = [(f"{name}:interval:{fired_iso}", "定时触发",
                            f"interval 触发器 {name} 到点（每 {every:g} 分钟）@ {fired_iso.replace('T', ' ')}")]
    return events, ("interval", name, fired_iso)


def _eval_file_watch(rule: dict, match: dict, state: dict,
                     now: datetime) -> Tuple[List[Event], Optional[StateUpdate]]:
    """首次观察仅记基线不触发；之后新出现文件按路径去重触发。"""
    name = rule["name"]
    dir_raw = str(match.get("dir") or "").strip()
    if not dir_raw:
        raise ValueError("file_watch 触发器缺 match.dir")
    dir_path = Path(dir_raw).expanduser()
    if not dir_path.is_dir():
        raise ValueError(f"file_watch 目录不存在: {dir_raw}")
    pattern = str(match.get("glob") or "*")
    current = sorted(str(p) for p in dir_path.glob(pattern) if p.is_file())
    recorded = (state.get("file_watch") or {}).get(name)
    if recorded is None:
        # 首次观察：仅记基线，不触发（防已有文件建卡风暴）
        return [], ("file_watch", name, current[-_MAX_SEEN:])
    seen = set(recorded)
    events = [(f"{name}:file:{p}", Path(p).name, f"file_watch 触发：{p}")
              for p in current if p not in seen]
    return events, ("file_watch", name, current[-_MAX_SEEN:])


_EVALUATORS = {
    "github_issue": _eval_github_issue,
    "interval": _eval_interval,
    "file_watch": _eval_file_watch,
}


# ── 主入口 ───────────────────────────────────────────────────


def check_once(now: Optional[datetime] = None) -> List[dict]:
    """单次检查全部启用的触发器，按 accept_mode 建卡或只记决策。

    返回动作列表：auto 为 {"trigger", "dedup_key", "accept_mode", "kanban_card"}；
    observe 为 {"trigger", "dedup_key", "accept_mode", "would_accept"}。
    规则文件不存在 → []（功能整体关闭，无人值守默认安全）。
    单条规则异常只 warning 不中断其余规则（fail-open）；该规则状态不回写，下轮可重试。
    """
    rules = load_rules()
    if not rules:
        return []
    now = now or datetime.now()
    state = load_state()
    actions: List[dict] = []
    for rule in rules:
        name = str(rule.get("name") or "").strip()
        try:
            if not name:
                raise ValueError("触发器缺 name")
            if rule.get("enabled") is False:
                continue
            mode = _accept_mode(rule)
            if mode == "off":
                continue
            evaluator = _EVALUATORS.get(str(rule.get("type") or ""))
            if evaluator is None:
                raise ValueError(f"未知触发器类型: {rule.get('type')!r}")
            events, state_update = evaluator(rule, rule.get("match") or {}, state, now)
            for dedup_key, title, description in events:
                if mode == "observe":
                    proposal = _proposal(rule, title, description)
                    _record_decision({"trigger": name, "dedup_key": dedup_key,
                                      "mode": "observe", "outcome": "would_accept",
                                      "card": proposal})
                    actions.append({"trigger": name, "dedup_key": dedup_key,
                                    "accept_mode": "observe", "would_accept": proposal})
                    continue
                card = _create_card(rule, title, description)
                _record_decision({"trigger": name, "dedup_key": dedup_key,
                                  "mode": "auto", "outcome": "accepted",
                                  "kanban_card": card.get("id")})
                actions.append({"trigger": name, "dedup_key": dedup_key,
                                "accept_mode": "auto", "kanban_card": card})
            if state_update is not None:
                category, key, value = state_update
                state.setdefault(category, {})[key] = value
                _save_state(state)  # 建卡/记录全部成功才落盘（异常走 except 不落盘）
        except Exception as e:  # noqa: BLE001 — fail-open：单条规则异常只告警
            logger.warning("触发器 %r 检查失败（跳过）: %s", name or rule.get("type"), e)
    return actions
