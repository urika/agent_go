"""Web 看板（Kanban）数据层：单文件 ~/.agent_go/kanban.json，纯函数 + mtime 缓存。

设计要点（docs/design/kanban-board.md）：
  - 看板 stage 是需求管理层，与 status.py 的执行状态机正交；
    卡片通过 task_ids[] 软链接执行任务，执行状态实时从 meta.json 派生，不冗余在卡片上。
  - 5 阶段列：brainstorm → requirements → design → implementation → operations
  - 3 类卡片：discussion（人+AI 讨论）/ implementation（AI 落地实施）/ periodic（周期任务）
  - 周期任务 = 外部触发：卡片只存 cron 表达式（展示用），系统 crontab 定时调 dispatch API。

卡片模型（dict）：
  {
    "id": "card-<12位小写字母数字>",
    "title": str,
    "stage": "brainstorm",            # STAGES 之一
    "type": "discussion|implementation|periodic",
    "repo": str,                      # 目标仓库路径（implementation/periodic 必填）
    "description": str,               # markdown，沉淀人+AI 讨论内容
    "spec_path": str,                 # 可选，关联 Task Spec 文件
    "cron": str,                      # periodic 专用，展示用 cron 表达式
    "task_ids": [str],                # 软链接 agent_go 执行任务
    "archived": False,
    "created": iso, "updated": iso,
    "history": [{"ts", "action", "from"?, "to"?, "note"?}]
  }
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import string
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .config import AGENT_GO_DIR

logger = logging.getLogger(__name__)

# 阶段定义（顺序即列顺序）
STAGES = [
    ("brainstorm", "💡 头脑风暴"),
    ("requirements", "📝 需求生成"),
    ("design", "🎨 设计方案讨论"),
    ("implementation", "🔨 落地实现"),
    ("operations", "📈 运营优化"),
]
STAGE_KEYS = {k for k, _ in STAGES}

CARD_TYPES = {"discussion": "💬 讨论", "implementation": "🤖 实施", "periodic": "🔁 周期"}

# 必须填 repo 的卡片类型（可派发执行的前提）
_REPO_REQUIRED_TYPES = {"implementation", "periodic"}

# card_id 合法格式（防路径穿越/注入，与 web 层 _TASK_ID_RE 同思路）
_CARD_ID_RE = re.compile(r"^card-[A-Za-z0-9-]+$")

_CARD_ID_ALPHABET = string.ascii_lowercase + string.digits

# update_card 允许修改的字段白名单。origin 与 pack 不在其中：它们是建卡时的事实（见 create_card）。
_UPDATABLE_FIELDS = ("title", "description", "repo", "cron", "spec_path", "automation", "approval",
                     "spec_status", "depends_on")

_AUTOMATION_VALUES = ("auto", "manual", "review", "pending")
_CARD_ORIGIN_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CARD_PACK_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# ADR-026 §3.1.2：Spec 质量分级。**仅为展示/筛选缓存**，不作任何判定输入
# （派发与批跑一律用当前文件重算 L1）。
SPEC_STATUSES = ("pass", "warn", "fail", "generated_failed")

# ADR-026 §3.1.1：两阶段建卡写入依赖。建卡时依赖未就绪的卡片带此标记，
# 由编排跳过直到人工补齐（单卡派发不受影响——单卡本就不保证顺序）。
DEPEND_PENDING = "depend_on_pending"

# 自动化分类信号（W1：复用 e2e 判定框架的架构级特征信号）
# 含这些信号 → manual（系统架构/跨文件/并发，需人工+云端）；否则按 spec 明确度
_ARCH_SIGNALS = (
    "refactor", "重构", "并发", "race condition", "race", "架构", "architecture",
    "端到端", "end-to-end", "e2e", "performance", "性能优化", "跨文件", "cross-file",
    "atomic", "原子写", "并发安全", "thread-safe", "threading", "multi-process",
)


def classify_automation(title: str = "", description: str = "", spec_path: str = "") -> str:
    """看板任务自动化分类（W1）：判定卡片可自动化程度。

    返回 "auto"（明确 spec 模块，本地后台队列可完成）/ "manual"（系统架构/困难，
    需人工+云端）/ "pending"（信号不明确，默认偏人工保守）。

    规则（与 e2e 判定框架一致 + spec 明确度）：
    - 含架构级信号（refactor/并发/架构/跨文件…）→ manual
    - spec_path 非空（有明确 Spec 文档）→ auto
    - 其他 → pending（保守偏人工，人工可覆盖）
    """
    text = (f"{title} {description}").lower()
    for sig in _ARCH_SIGNALS:
        if sig in text:
            return "manual"
    if (spec_path or "").strip():
        return "auto"
    return "pending"

BOARD_VERSION = 1


class KanbanError(Exception):
    """看板业务异常（与 ProfileError/TaskRunnerError 同级，web 层映射 422）。"""


def board_path() -> Path:
    """看板数据文件路径。运行时读模块级 AGENT_GO_DIR（测试可 monkeypatch）。"""
    return AGENT_GO_DIR / "kanban.json"


# ── 加载 / 保存（mtime 缓存 + 原子写）────────────────────────

_board_cache: Optional[dict] = None
_board_mtime: float = 0.0
_lock = threading.Lock()  # web 是 ThreadingHTTPServer，读写改需串行化


@contextmanager
def _interprocess_lock():
    """跨进程 RMW 文件锁（kanban.lock，flock LOCK_EX）。

    进程内线程串行仍由模块级 _lock 保证；该锁防止多实例（如双 `agent_go web`）
    并发读-改-写同一 kanban.json 时互相覆盖（共享 tmp 文件被 clobber / 丢更新）。
    非 Unix 平台（无 fcntl）降级为 no-op —— 仅进程内锁。
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - 非 Unix 平台
        yield
        return
    path = board_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path.with_suffix(".lock"), "w")
    fcntl.flock(fh, fcntl.LOCK_EX)
    try:
        yield
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def _empty_board() -> dict:
    return {"version": BOARD_VERSION, "cards": []}


def load_board(force: bool = False) -> dict:
    """加载看板（mtime 缓存，仿 models_registry.load_registry）。

    文件不存在/损坏 → 空看板（fallback，不阻断 web）。
    """
    global _board_cache, _board_mtime
    path = board_path()
    if not path.exists():
        _board_cache = _empty_board()
        _board_mtime = 0.0
        return _board_cache
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _board_cache or _empty_board()
    if not force and _board_cache is not None and mtime == _board_mtime:
        return _board_cache
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("kanban.json 读取失败（%s），回退空看板: %s", path, e)
        _board_cache = _empty_board()
        _board_mtime = 0.0
        return _board_cache
    if not isinstance(raw, dict) or not isinstance(raw.get("cards"), list):
        logger.warning("kanban.json 结构非法（缺 cards 列表），回退空看板")
        _board_cache = _empty_board()
        _board_mtime = 0.0
        return _board_cache
    _board_cache = raw
    _board_mtime = mtime
    return _board_cache


def _save_board(board: dict) -> None:
    """原子写看板（tmp + os.replace）+ 清缓存。调用方须持 _lock。"""
    global _board_cache, _board_mtime
    path = board_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    _board_cache = None
    _board_mtime = 0.0


# ── 校验与查找 ───────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _new_card_id() -> str:
    return "card-" + "".join(secrets.choice(_CARD_ID_ALPHABET) for _ in range(12))


def _validate_card_id(card_id: str) -> None:
    if not _CARD_ID_RE.match(card_id or ""):
        raise KanbanError(f"非法 card_id: {card_id!r}")


def _validate_stage(stage: str) -> None:
    if stage not in STAGE_KEYS:
        raise KanbanError(f"非法 stage: {stage!r}（须为 {'/'.join(k for k, _ in STAGES)}）")


def _validate_type(card_type: str) -> None:
    if card_type not in CARD_TYPES:
        raise KanbanError(f"非法 type: {card_type!r}（须为 {'/'.join(CARD_TYPES)}）")


def _validate_repo(card_type: str, repo: str) -> None:
    if card_type in _REPO_REQUIRED_TYPES and not repo.strip():
        raise KanbanError(f"type={card_type} 的卡片必须填写 repo（目标仓库路径）")


def _find_card(board: dict, card_id: str) -> Optional[dict]:
    for card in board.get("cards", []):
        if isinstance(card, dict) and card.get("id") == card_id:
            return card
    return None


def get_card(card_id: str) -> Optional[dict]:
    """按 id 查卡片。id 格式非法抛 KanbanError；不存在返回 None（web 层映射 404）。"""
    _validate_card_id(card_id)
    return _find_card(load_board(), card_id)


def find_card_by_task(task_id: str) -> Optional[dict]:
    """按关联 task_id 查卡片（task_ids 含该任务）。不存在返回 None。

    board["cards"] 存储结构是扁平 list（全部卡片），非按 stage 分组的 dict。
    """
    if not task_id:
        return None
    board = load_board()
    cards = board.get("cards", [])
    if isinstance(cards, dict):  # 兼容历史 dict(stage→list) 结构
        cards = [c for stage_cards in cards.values() for c in stage_cards]
    for card in cards:
        if isinstance(card, dict) and task_id in (card.get("task_ids") or []):
            return card
    return None


def _require_card(board: dict, card_id: str) -> dict:
    card = _find_card(board, card_id)
    if card is None:
        raise KanbanError(f"卡片不存在: {card_id}")
    return card


def _append_history(card: dict, action: str, **extra: str) -> None:
    entry: dict = {"ts": _now_iso(), "action": action}
    entry.update({k: v for k, v in extra.items() if v})
    card.setdefault("history", []).append(entry)


def append_history(card_id: str, action: str, **extra: str) -> dict:
    """公开薄包装：按 card_id 追加一条 history 并落盘（卡片不存在抛 KanbanError）。"""
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        _append_history(card, action, **extra)
        _save_board(board)
    return card


# ── 依赖图（ADR-026 §3.1.1）──────────────────────────────────


def _normalize_depends_on(value: Any) -> list[str]:
    """把 `depends_on` 归一化成去重保序的 card_id 列表（缺失/非法 → []）。"""
    if not value:
        return []
    if isinstance(value, str):
        raw: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        return []
    out: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _dependency_graph(cards: list[dict]) -> dict[str, list[str]]:
    """从卡片列表构建 {card_id: [依赖 id]}，忽略归档卡片（归档即退出编排）。"""
    graph: dict[str, list[str]] = {}
    for card in cards:
        if not isinstance(card, dict) or card.get("archived"):
            continue
        card_id = str(card.get("id") or "")
        if card_id:
            graph[card_id] = _normalize_depends_on(card.get("depends_on"))
    return graph


def _find_cycle(graph: dict[str, list[str]]) -> list[str]:
    """返回环上的卡片 id（按环序）；无环返回 []。

    只沿图内节点遍历——指向不存在卡片的边属悬空依赖，不参与环检测（由编排报
    `dangling_dependency`）。自依赖算长度为 1 的环。
    """
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {node: WHITE for node in graph}
    stack: list[str] = []

    def _visit(node: str) -> list[str]:
        color[node] = GRAY
        stack.append(node)
        for dep in graph.get(node) or []:
            if dep not in graph:
                continue
            if color[dep] == GRAY:
                start = stack.index(dep)
                return stack[start:] + [dep]
            if color[dep] == WHITE:
                found = _visit(dep)
                if found:
                    return found
        stack.pop()
        color[node] = BLACK
        return []

    for node in graph:
        if color[node] == WHITE:
            found = _visit(node)
            if found:
                return found
    return []


def validate_depends_on(
    card_id: str, depends_on: Any, board: Optional[dict] = None,
) -> list[str]:
    """校验一张卡的依赖声明，返回归一化后的列表；非法抛 KanbanError（ADR-026 §3.1.1）。

    校验项（全部确定性）：
      1. 每个 id 必须是合法卡片 id 格式；
      2. 不得包含自身；
      3. 依赖的卡片必须存在于同一看板（悬空 → 拒绝写入，而不是留到编排期）；
      4. 加入该边后整图无环。
    """
    deps = _normalize_depends_on(depends_on)
    for dep in deps:
        _validate_card_id(dep)
        if dep == card_id:
            raise KanbanError(f"卡片不能依赖自身: {card_id}")
    if not deps:
        return []

    board = board if board is not None else load_board()
    cards = board.get("cards") or []
    existing = {str(c.get("id")) for c in cards if isinstance(c, dict)}
    missing = [dep for dep in deps if dep not in existing]
    if missing:
        raise KanbanError(f"依赖的卡片不存在: {', '.join(missing)}")

    graph = _dependency_graph(cards)
    graph[card_id] = deps
    cycle = _find_cycle(graph)
    if cycle:
        raise KanbanError(f"依赖成环，拒绝写入: {' -> '.join(cycle)}")
    return deps


def set_depends_on(card_id: str, depends_on: Any) -> dict:
    """设置卡片依赖（校验 + 落盘 + history）。返回更新后的卡片。"""
    _validate_card_id(card_id)
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        deps = validate_depends_on(card_id, depends_on, board)
        card["depends_on"] = deps
        # 依赖写成功即清除两阶段建卡的待定标记。
        card.pop(DEPEND_PENDING, None)
        card["updated"] = _now_iso()
        _append_history(card, "depends", note=f"依赖: {', '.join(deps) or '(清空)'}")
        _save_board(board)
    return card


def create_cards_with_dependencies(specs: list[dict]) -> dict:
    """两阶段批量建卡（ADR-026 §3.1.1 / RI-REQ-019）。

    阶段 1：逐条建卡（依赖暂不写入）。卡片键为调用方给的 `key`，供阶段 2 引用。
    阶段 2：把 `depends_on`（元素是 key）解析成真实 card_id 后统一写入并做环检测。

    失败语义：任一卡片依赖写入失败 → 该卡标 `DEPEND_PENDING`，**已建卡片不回滚**
    （保留人已审内容），其余卡片照常完成。返回已建/失败明细供调用方展示。

    specs 每项：{key, title, type, stage?, repo?, description?, spec_path?,
                depends_on?: [key], spec_status?}
    """
    created: dict[str, dict] = {}
    key_to_id: dict[str, str] = {}
    errors: list[dict] = []

    for spec in specs:
        key = str(spec.get("key") or "").strip()
        if not key:
            errors.append({"key": "", "error": "缺少 key，无法建立依赖引用"})
            continue
        try:
            card = create_card(
                title=str(spec.get("title") or ""),
                type=str(spec.get("type") or "implementation"),
                stage=str(spec.get("stage") or "brainstorm"),
                repo=str(spec.get("repo") or ""),
                description=str(spec.get("description") or ""),
                spec_path=str(spec.get("spec_path") or ""),
                dirty_handling=str(spec.get("dirty_handling") or ""),
            )
        except KanbanError as exc:
            errors.append({"key": key, "error": str(exc)})
            continue
        if spec.get("spec_status"):
            try:
                update_card(card["id"], spec_status=str(spec["spec_status"]))
            except KanbanError:
                pass  # 展示字段写失败不影响建卡
        created[key] = card
        key_to_id[key] = card["id"]

    for spec in specs:
        key = str(spec.get("key") or "").strip()
        if key not in created:
            continue
        raw_deps = _normalize_depends_on(spec.get("depends_on"))
        if not raw_deps:
            continue
        unknown = [dep for dep in raw_deps if dep not in key_to_id]
        if unknown:
            # 引用了未建成的卡片 → 标待定，不视为致命（人补齐后再 set_depends_on）
            _mark_depend_pending(created[key]["id"], unknown, errors)
            continue
        try:
            set_depends_on(created[key]["id"], [key_to_id[dep] for dep in raw_deps])
        except KanbanError as exc:
            _mark_depend_pending(created[key]["id"], [str(exc)], errors)
            created[key] = get_card(created[key]["id"]) or created[key]

    return {
        "cards": list(created.values()),
        "key_to_id": key_to_id,
        "errors": errors,
    }


def _mark_depend_pending(card_id: str, reasons: list[str], errors: list[dict]) -> None:
    """标 `depend_on_pending`（不回滚已建卡）；history 留痕并记入 errors。"""
    try:
        with _lock, _interprocess_lock():
            board = load_board()
            card = _require_card(board, card_id)
            card[DEPEND_PENDING] = list(reasons)
            card["updated"] = _now_iso()
            _append_history(card, "depends_pending", note=f"待补齐: {', '.join(reasons)}")
            _save_board(board)
    except KanbanError as exc:
        errors.append({"key": card_id, "error": str(exc)})
        return
    errors.append({"key": card_id, "error": f"依赖待补齐: {', '.join(reasons)}"})


def card_dependency_state(cards: Optional[list[dict]] = None) -> dict:
    """看板依赖图概览（编排前预检与 UI 展示用）。

    返回 {cycle, dangling, pending}：
      - cycle:      环上的 card_id 列表（空 = 无环）
      - dangling:   [(card_id, missing_dep)] —— 依赖指向不存在/已删除的卡片
      - pending:    [card_id] —— 带 `depend_on_pending` 标记、待人工补齐的卡片
    """
    if cards is None:
        cards = [c for c in (load_board().get("cards") or []) if isinstance(c, dict)]
    graph = _dependency_graph(cards)
    pending = [
        str(c.get("id")) for c in cards
        if isinstance(c, dict) and not c.get("archived") and c.get(DEPEND_PENDING)
    ]
    dangling = [
        (card_id, dep)
        for card_id, deps in graph.items()
        for dep in deps
        if dep not in graph
    ]
    return {"cycle": _find_cycle(graph), "dangling": dangling, "pending": pending}


def topological_waves(cards: Optional[list[dict]] = None) -> list[list[str]]:
    """按 `depends_on` 把未归档卡片分成拓扑波次（同波内无相互依赖）。

    与 `pipeline._estimate_wave_count` 同一语义：每轮取出「依赖已全部在前序波次」的卡。
    存在环或有卡无法排入时，剩余卡片**不返回**（调用方应先查 `card_dependency_state`
    的 cycle/dangling 并整批拒绝）。
    """
    if cards is None:
        cards = [c for c in (load_board().get("cards") or []) if isinstance(c, dict)]
    graph = _dependency_graph(cards)
    remaining = dict(graph)
    done: set[str] = set()
    waves: list[list[str]] = []
    while remaining:
        wave = [
            card_id for card_id, deps in remaining.items()
            if all(dep in done or dep not in graph for dep in deps)
        ]
        if not wave:
            break  # 环或不可满足
        waves.append(sorted(wave))
        done.update(wave)
        for card_id in wave:
            remaining.pop(card_id, None)
    return waves


# ── 卡片操作（读-改-写在锁内完成）────────────────────────────


def create_card(title: str, type: str, stage: str = "brainstorm", repo: str = "",
                description: str = "", cron: str = "", spec_path: str = "",
                depends_on: Optional[list[str]] = None,
                spec_status: str = "",
                automation: str = "", origin: str = "", pack: str = "",
                dirty_handling: str = "") -> dict:
    """新建卡片。type/stage/repo/依赖/spec_status 校验失败抛 KanbanError。

    `depends_on` 只允许引用**已存在**的卡片（ADR-026 §3.1.1）；需要引用同批尚未创建的
    卡片时用 `create_cards_with_dependencies`（两阶段建卡）。
    `spec_status` 是展示用缓存，不作判定输入。
    `automation` 非空时覆盖分类结果（`orca submit` 建的卡固定为 manual）。
    `origin` 与 `pack` 是卡片契约的新增可选字段（ADR-026 的变更规则；ADR-027 D6）：只在这里写，
    不进 update_card 的白名单——来源是建档事实，不是可改的设置。旧卡片没有这两个键，不回填。
    派发时 `origin` 进子进程环境，`pack` 变成 `--pack`。
    `dirty_handling` 是脏工作区处置字段（ISSUE-72）：""=默认 fail-safe（脏树中止）、
    "allow_dirty"＝派生 run 加 --allow-dirty、"baseline"＝加 --baseline。只在这里写不进
    update 白名单——编排/批量派生时透传给 run，是建档时的处置决策。旧卡无此键＝默认。
    """
    title = (title or "").strip()
    if not title:
        raise KanbanError("title 不能为空")
    _validate_type(type)
    _validate_stage(stage)
    repo = (repo or "").strip()
    _validate_repo(type, repo)
    if spec_status and spec_status not in SPEC_STATUSES:
        raise KanbanError(f"非法 spec_status: {spec_status!r}（须为 {'/'.join(SPEC_STATUSES)}）")
    automation = (automation or "").strip()
    if automation and automation not in _AUTOMATION_VALUES:
        raise KanbanError(f"非法 automation: {automation!r}（须为 {'/'.join(_AUTOMATION_VALUES)}）")
    origin = (origin or "").strip()
    pack = (pack or "").strip()
    if origin and not _CARD_ORIGIN_RE.match(origin):
        raise KanbanError(f"非法 origin: {origin!r}（不超过 128 字符，字符集 [A-Za-z0-9._:-]）")
    if pack and not _CARD_PACK_RE.match(pack):
        raise KanbanError(f"非法 pack: {pack!r}（场景包名：字母、数字、. _ -）")
    with _lock, _interprocess_lock():
        board = load_board()
        now = _now_iso()
        card = {
            "id": _new_card_id(),
            "title": title,
            "stage": stage,
            "type": type,
            "repo": repo,
            "description": description or "",
            "spec_path": spec_path or "",
            "cron": (cron or "").strip(),
            "automation": automation or classify_automation(title, description, spec_path),
            "task_ids": [],
            "archived": False,
            "created": now,
            "updated": now,
            "history": [],
        }
        if depends_on:
            card["depends_on"] = validate_depends_on(str(card["id"]), depends_on, board)
        if spec_status:
            card["spec_status"] = spec_status
        if origin:
            card["origin"] = origin
        if pack:
            card["pack"] = pack
        if dirty_handling:
            if dirty_handling not in ("allow_dirty", "baseline"):
                raise KanbanError(
                    f"非法 dirty_handling: {dirty_handling!r}（须为 allow_dirty/baseline 或空）")
            card["dirty_handling"] = dirty_handling
        _append_history(card, "create", note=f"创建于 {stage}" + (f"（来源 {origin}）" if origin else ""))
        board["cards"].append(card)
        _save_board(board)
    return card


def review_card(card_id: str, decision: str, comment: str = "") -> dict:
    """operations 列审批（W3.3）：approve→approved（最终确认）；reject/changes-requested→rejected + 回退 implementation。

    decision 必须是 approve/reject/changes-requested。仅 operations 列卡片可审批。
    回退时卡片 stage → implementation（重做）。
    """
    if decision not in ("approve", "reject", "changes-requested"):
        raise KanbanError(f"decision 必须是 approve/reject/changes-requested: {decision}")
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        if card["stage"] != "operations":
            raise KanbanError(f"仅 operations 列卡片可审批（当前 {card['stage']}）")
        card["approval"] = "approved" if decision == "approve" else "rejected"
        card["history"].append({"action": "review", "decision": decision,
                                "comment": comment, "ts": _now_iso()})
        if decision != "approve":
            card["stage"] = "implementation"
            card["history"].append({"action": "move", "from": "operations",
                                    "to": "implementation", "ts": _now_iso()})
        _save_board(board)
        return card


def update_card(card_id: str, **fields: str) -> dict:
    """更新卡片字段（白名单：title/description/repo/cron/spec_path/automation/approval/
    spec_status/depends_on）。

    `depends_on` 走 `validate_depends_on`（存在性/自依赖/环），`spec_status` 只做取值校验
    ——两者都不是普通字符串赋值。
    """
    _validate_card_id(card_id)
    bad = [k for k in fields if k not in _UPDATABLE_FIELDS]
    if bad:
        raise KanbanError(f"不可更新字段: {', '.join(sorted(bad))}")
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        for k, v in fields.items():
            if k == "depends_on":
                card[k] = validate_depends_on(card_id, v, board)
                card.pop(DEPEND_PENDING, None)
            elif k == "spec_status":
                if v and str(v) not in SPEC_STATUSES:
                    raise KanbanError(
                        f"非法 spec_status: {v!r}（须为 {'/'.join(SPEC_STATUSES)}）")
                card[k] = str(v or "")
            else:
                card[k] = v
        if not (card.get("title") or "").strip():
            raise KanbanError("title 不能为空")
        _validate_repo(card.get("type", ""), card.get("repo") or "")
        card["updated"] = _now_iso()
        _append_history(card, "update", note=f"更新字段: {', '.join(sorted(fields))}")
        _save_board(board)
    return card


def move_card(card_id: str, to_stage: str, note: str = "") -> dict:
    """阶段流转（MVP 允许任意方向流转，PM 灵活性优先，history 留痕）。"""
    _validate_card_id(card_id)
    _validate_stage(to_stage)
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        from_stage = card.get("stage", "")
        card["stage"] = to_stage
        card["updated"] = _now_iso()
        _append_history(card, "move", **{"from": from_stage, "to": to_stage, "note": note})
        _save_board(board)
    return card


def archive_card(card_id: str, archived: bool = True) -> dict:
    """归档/取消归档（归档卡片默认不在看板展示）。"""
    _validate_card_id(card_id)
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        card["archived"] = bool(archived)
        card["updated"] = _now_iso()
        _append_history(card, "archive" if archived else "unarchive")
        _save_board(board)
    return card


def link_task(card_id: str, task_id: str) -> dict:
    """软链接执行任务（去重追加 task_ids，history 记 link）。"""
    _validate_card_id(card_id)
    if not task_id:
        raise KanbanError("task_id 不能为空")
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        if task_id not in card.setdefault("task_ids", []):
            card["task_ids"].append(task_id)
        card["updated"] = _now_iso()
        _append_history(card, "link", note=task_id)
        _save_board(board)
    return card


def dispatch_card(card_id: str, task_id: str, to_stage: str = "implementation",
                  note: str = "") -> dict:
    """派发执行（原子）：单锁内完成 link_task + move_card 的读-改-写。

    web 层 dispatch 端点用此替代分步 link+move，避免"任务已启动但卡片写入
    部分失败"的中间态（链接了没流转 / 只成功一半）。history 记 link + move 两条。
    """
    _validate_card_id(card_id)
    _validate_stage(to_stage)
    if not task_id:
        raise KanbanError("task_id 不能为空")
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        if task_id not in card.setdefault("task_ids", []):
            card["task_ids"].append(task_id)
        from_stage = card.get("stage", "")
        card["stage"] = to_stage
        card["updated"] = _now_iso()
        _append_history(card, "link", note=task_id)
        _append_history(card, "move", **{"from": from_stage, "to": to_stage, "note": note})
        _save_board(board)
    return card


def delete_card(card_id: str) -> None:
    """物理删除卡片。已派发过任务（task_ids 非空）的卡片拒绝删除（防御数据堆积，
    保留追溯链；不要了请归档）。"""
    _validate_card_id(card_id)
    with _lock, _interprocess_lock():
        board = load_board()
        card = _require_card(board, card_id)
        if card.get("task_ids"):
            raise KanbanError("卡片已派发过任务（存在关联 task_id），不可删除；可改归档")
        board["cards"] = [c for c in board["cards"] if c.get("id") != card_id]
        _save_board(board)


def classification_stats() -> dict:
    """分类器自学习统计（W4.1）：按 automation 分类的执行结果分布与完成率。

    统计 automation（auto/manual/pending）× 卡片阶段（operations 完成 /
    其他进行中）的分布，计算各分类的完成率，用于反馈优化分类规则
    （auto 判定通过率低 → 规则需更保守）。
    """
    board = load_board()
    cards = [c for c in board.get("cards", []) if not c.get("archived")]
    total = len(cards)
    by_auto: dict[str, dict[str, Any]] = {}
    for c in cards:
        auto = c.get("automation", "pending")
        slot = by_auto.setdefault(auto, {"total": 0, "completed": 0, "in_progress": 0})
        slot["total"] += 1
        if c.get("stage") == "operations":
            slot["completed"] += 1
        else:
            slot["in_progress"] += 1
    for slot in by_auto.values():
        slot["pass_rate"] = round(slot["completed"] / slot["total"], 3) if slot["total"] else None
    return {"total_cards": total, "by_automation": by_auto}


def cost_quality_analysis() -> dict:
    """成本-质量自适应分析（W4.2）：本地队列 vs 云端的成本-通过率权衡。

    遍历卡片的 task_ids，读 task metering（worker 成本 + is_local/route_target），
    按执行方式（local/cloud）分组统计完成任务数/总成本/完成率，输出权衡对比
    与阈值建议（本地队列 $/pass 显著优 → 倾向本地；反之倾向云端）。
    """
    from .config import AGENT_GO_DIR
    import json as _json

    board = load_board()
    cards = [c for c in board.get("cards", []) if not c.get("archived")]
    groups: dict[str, dict] = {"local": {"tasks": 0, "completed": 0, "cost": 0.0},
                               "cloud": {"tasks": 0, "completed": 0, "cost": 0.0},
                               "unknown": {"tasks": 0, "completed": 0, "cost": 0.0}}
    for c in cards:
        done = c.get("stage") == "operations"
        mode = "unknown"
        cost = 0.0
        saw_metering = False
        for tid in c.get("task_ids", []):
            mf = (AGENT_GO_DIR / tid / "metering.jsonl")
            if not mf.exists():
                continue
            try:
                with mf.open(encoding="utf-8") as f:
                    for line in f:
                        try:
                            r = _json.loads(line)
                        except _json.JSONDecodeError:
                            continue
                        if r.get("role") != "worker":
                            continue
                        saw_metering = True
                        cost += float(r.get("cost_usd") or 0.0)
                        if r.get("route_target") == "cloud" or r.get("is_local") is False:
                            mode = "cloud"
                        elif mode != "cloud":
                            mode = "local"
            except OSError:
                continue
        if not saw_metering:
            continue  # 无 metering（未执行/失败）不计入成本统计
        g = groups[mode]
        g["tasks"] += 1
        g["cost"] = round(g["cost"] + cost, 4)
        if done:
            g["completed"] += 1
    for mode, g in groups.items():
        g["pass_rate"] = round(g["completed"] / g["tasks"], 3) if g["tasks"] else None
        g["cost_per_pass"] = round(g["cost"] / g["completed"], 4) if g["completed"] else None
    # 权衡建议：本地 $/pass < 云端 $/pass 的 50% 且通过率 ≥ 云端 - 0.1 → 倾向本地
    suggestion = ""
    lg, cg = groups["local"], groups["cloud"]
    if lg["completed"] and cg["completed"]:
        if (lg["cost_per_pass"] or 9e9) < (cg["cost_per_pass"] or 9e9) * 0.5 and (lg["pass_rate"] or 0) >= (cg["pass_rate"] or 0) - 0.1:
            suggestion = "本地队列 $/pass 显著优且通过率可接受 → 倾向本地（auto 判定可放宽）"
        else:
            suggestion = "云端 $/pass 或通过率更优 → 倾向云端（manual/cloud 路由）"
    return {"groups": groups, "suggestion": suggestion}


# 终态状态集（meta.json status.py 归一化后的 8 态）
_TERMINAL_STATUSES = ("DELIVERY_READY", "ACCEPTED_DELIVERY")
_FAILED_STATUSES = ("FAILED", "BLOCKED", "VERIFICATION_FAILED", "CANCELLED")


def reconcile_cards(status_resolver) -> list[dict]:
    """惰性状态回流：遍历卡片 task_ids，读 meta.json 终态 → 自动流转卡片。

    修复边界缺陷（状态回流此前只绑定 task_runner on_exit 托管子进程）：
    覆盖 CLI resume/run、web 重启孤儿进程、非 dispatch 入口等所有完成路径。
    在 GET /api/kanban 时调用（看板打开即修正）。

    status_resolver: (task_id) -> str，返回归一化任务状态（web_server._task_status_of）
    返回 [{card_id, from_stage, to_stage, task_id, status}] 流转记录（无流转则空列表）。
    """
    moved = []
    board = load_board()
    for card in board.get("cards", []):
        if card.get("archived") or card.get("stage") == "operations":
            continue
        task_ids = card.get("task_ids") or []
        if not task_ids:
            continue
        # 取最新任务状态（task_ids 按派发顺序追加，最后一个为最新）
        latest_tid = task_ids[-1]
        try:
            status = status_resolver(latest_tid) or ""
        except Exception:
            continue
        if not status or status in ("EXECUTING", "PLANNING", "PAUSED"):
            continue  # 运行中/暂停，不流转
        if status in _TERMINAL_STATUSES:
            try:
                move_card(card["id"], "operations", note=f"惰性回流：任务 {latest_tid} {status}")
                moved.append({"card_id": card["id"], "from_stage": card.get("stage"),
                              "to_stage": "operations", "task_id": latest_tid, "status": status})
            except KanbanError:
                continue
        # 失败态停留 implementation 列（看板无 blocked 列），不流转——与 on_exit 回流语义一致
    return moved
