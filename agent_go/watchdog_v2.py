"""U3 watchdog v2：验证循环「无进展加固」纯函数层（最小有效切片）。

背景：验证循环（executor._verify_changes）已有三类无进展信号——打地鼠
（_defect_fingerprint 相似度）、回退/振荡（_diff_stat_hash 重现即终止）、
失败模式重复（触发局部重规划）。它们都在「终止 / 换通道」侧发力；watchdog v2
补的是「继续重试但修法不变」的场景：连续 N 轮 diff_stat_hash 不变且
failure_pattern 相同 → **不杀进程、不阻断、不改状态机**（与既有 verify/retry
通道正交，F-VERIFY-4/5 语义），只做两件事：

  1. verify_state.json 打标（streak.no_progress_confirmed=true + tool_history）；
  2. 下一轮 repair prompt 注入一段合成负反馈（说明已连续 N 轮无 diff 变化、
     列出上一轮 failure_pattern、点名重复 ≥3 次的命令、明确指示换策略或
     缩小改动范围）。

设计约束：
- 纯函数、零状态、零副作用、stdlib only；executor 只加调用点。
- 默认开（无独立开关），但仅在 diff_stat_hash 可得（子任务有 base_commit）
  时激活——executor 侧以 `if _cur_stat_hash:` 守卫。
- 向后兼容：旧格式 verify_state（无 streak/tool_history 键）经
  restore_watchdog_state 加载不报错，返回中性默认值（fail-open）。

verify_state.json 契约扩展（schema_version 3，v2 起字段只增不改）：
- ``streak``: {"count": int, "diff_stat_hash": str, "failure_pattern": str,
  "no_progress_confirmed": bool} —— 轮级 no-progress 计数。
- ``tool_history``: [[cmd_hash, ...], ...] —— 每轮验证命令 hash 列表
  （轮 = 一次验证尝试；同轮内或跨轮累积，同一命令出现 ≥3 次即重复动作）。
"""

from __future__ import annotations

import hashlib
import re
from typing import Optional

# 连续 N 轮（diff_stat_hash 不变且 failure_pattern 相同）→ no_progress_confirmed
DEFAULT_NO_PROGRESS_STREAK = 3
# 同一验证命令出现 ≥ 此次数 → 负反馈点名「已重复 N 次未改变结果」
DEFAULT_TOOL_REPEAT = 3

# streak 中持久化的键（restore 校验 / 测试契约用）
STREAK_KEYS = ("count", "diff_stat_hash", "failure_pattern", "no_progress_confirmed")


def _normalize_command(command: object) -> str:
    """规范化验证命令：转 str、去首尾空白、折叠连续空白（hash 稳定性）。"""
    text = command if isinstance(command, str) else str(command or "")
    return re.sub(r"\s+", " ", text).strip()


def command_hash(command: object) -> str:
    """验证命令 → 稳定短 hash（规范化后 sha1 前 16 位 hex）。

    用于 tool_history pin：同一命令文本（含排版差异）→ 同一 hash，
    便于跨轮去重统计而不在状态文件里堆积长命令明文。
    """
    return hashlib.sha1(_normalize_command(command).encode("utf-8")).hexdigest()[:16]


def derive_failure_pattern(failed_cmds: Optional[list]) -> str:
    """从本轮失败命令派生 failure_pattern（确定性，供 streak 相同性比较）。

    语义评估失败时 failed_cmds 为 ["<semantic_eval>"]，天然稳定。
    返回规范化命令以 "; " 连接，截断 200 字符；空列表 → ""。
    """
    if not failed_cmds:
        return ""
    parts = [_normalize_command(c) for c in failed_cmds if _normalize_command(c)]
    return "; ".join(parts)[:200]


def update_no_progress_streak(streak: Optional[dict], diff_stat_hash: str,
                              failure_pattern: str,
                              threshold: int = DEFAULT_NO_PROGRESS_STREAK) -> dict:
    """轮级 no-progress 计数更新（纯函数，返回新 streak dict）。

    语义：diff_stat_hash 与上一轮相同且 failure_pattern 相同 → count+1；
    任一变化（修复产生了新 diff / 失败面变了）→ 重置为 1。
    count ≥ threshold → no_progress_confirmed=True。

    Args:
      streak: 上一轮 streak dict；None / 旧格式缺键 / 非法类型 → 视为首轮。
      diff_stat_hash: 本轮 worktree 累积 diff stat hash；空值（无 base_commit /
        git 失败）= 无信号 → 返回中性状态（不计数、不确认）。
      failure_pattern: derive_failure_pattern 的产物。
      threshold: 确认阈值（verification.no_progress_streak，默认 3），<1 收敛到 1。
    """
    try:
        threshold = max(1, int(threshold))
    except (TypeError, ValueError):
        threshold = DEFAULT_NO_PROGRESS_STREAK
    neutral = {"count": 0, "diff_stat_hash": "", "failure_pattern": "",
               "no_progress_confirmed": False}
    if not diff_stat_hash:
        return neutral
    prev = streak if isinstance(streak, dict) else None
    same_state = bool(
        prev
        and prev.get("diff_stat_hash") == diff_stat_hash
        and prev.get("failure_pattern") == failure_pattern
    )
    try:
        prev_count = int(prev.get("count", 0) or 0) if prev else 0
    except (TypeError, ValueError):
        prev_count = 0
    count = prev_count + 1 if same_state else 1
    return {
        "count": count,
        "diff_stat_hash": diff_stat_hash,
        "failure_pattern": failure_pattern,
        "no_progress_confirmed": count >= threshold,
    }


def record_tool_round(tool_history: Optional[list], commands: Optional[list]) -> list:
    """tool_history 追加一轮：本轮执行的验证命令 hash 列表（去重保序）。

    tool_history 为 [[hash, ...], ...]（每轮一项）；旧格式 / 非法输入按空历史
    起算（不报错）。返回新列表，不修改入参。
    """
    history = [r for r in (tool_history or []) if isinstance(r, list)]
    seen: list = []
    for c in commands or []:
        if not isinstance(c, str) or not c.strip():
            continue
        h = command_hash(c)
        if h not in seen:
            seen.append(h)
    return history + [seen]


def detect_repeated_tools(tool_history: Optional[list],
                          min_repeat: int = DEFAULT_TOOL_REPEAT) -> list:
    """重复动作检测：tool_history 展平后同一命令 hash 出现 ≥ min_repeat 次。

    覆盖两种重复：同轮内同一命令多次出现、跨轮累积同一命令反复执行
    （结果始终未变）。返回 [{"hash": h, "count": n}]，按 count 降序、
    hash 升序（确定性）；无命中 → []。
    """
    try:
        min_repeat = max(1, int(min_repeat))
    except (TypeError, ValueError):
        min_repeat = DEFAULT_TOOL_REPEAT
    counts: dict = {}
    for round_hashes in tool_history or []:
        if not isinstance(round_hashes, list):
            continue
        for h in round_hashes:
            if isinstance(h, str) and h:
                counts[h] = counts.get(h, 0) + 1
    return [
        {"hash": h, "count": n}
        for h, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if n >= min_repeat
    ]


def build_no_progress_feedback(streak: Optional[dict],
                               repeated_commands: Optional[list] = None) -> str:
    """dup≥3 合成负反馈文本（纯函数）：no_progress_confirmed 时非空，否则 ""。

    文本契约（注入 repair prompt）：
    - 说明已连续 N 轮验证失败且 diff_stat_hash 无变化；
    - 列出上一轮 failure_pattern；
    - 点名重复 ≥3 次的命令（repeated_commands: [{"command": str, "count": int}]）；
    - 明确指示：不要重复相同修法，改用不同策略或缩小改动范围。
    """
    if not isinstance(streak, dict) or not streak.get("no_progress_confirmed"):
        return ""
    try:
        count = int(streak.get("count", 0) or 0)
    except (TypeError, ValueError):
        count = 0
    pattern = str(streak.get("failure_pattern", "") or "")
    stat_hash = str(streak.get("diff_stat_hash", "") or "")
    lines = [
        "### ⚠️ 无进展警示（连续多轮无 diff 变化）",
        "",
        f"- 已连续 **{count}** 轮验证失败，且 worktree 累积变更"
        f"（diff_stat_hash=`{stat_hash}`）没有任何变化——重复同样的修法不会改变结果。",
    ]
    if pattern:
        lines.append(f"- 上一轮失败模式: `{pattern}`")
    for it in repeated_commands or []:
        if not isinstance(it, dict):
            continue
        cmd = str(it.get("command", "") or "")
        try:
            n = int(it.get("count", 0) or 0)
        except (TypeError, ValueError):
            n = 0
        if cmd and n >= 1:
            lines.append(f"- 命令 `{cmd}` 已重复出现 {n} 次未改变结果，不要再原样重跑。")
    lines.append(
        "- **明确指示：不要重复相同的修法。** 请改用不同策略（换修复方向/换实现思路），"
        "或缩小改动范围（只改与失败直接相关的最小必要处）。")
    return "\n".join(lines)


def _sanitize_streak(value: object) -> Optional[dict]:
    """校验/修复持久化的 streak：非法类型或缺键 → None（按首轮起算）。"""
    if not isinstance(value, dict):
        return None
    if not all(k in value for k in STREAK_KEYS):
        return None
    return {
        "count": value.get("count", 0),
        "diff_stat_hash": value.get("diff_stat_hash", ""),
        "failure_pattern": value.get("failure_pattern", ""),
        "no_progress_confirmed": bool(value.get("no_progress_confirmed")),
    }


def restore_watchdog_state(saved_state: object) -> tuple:
    """resume 恢复：旧格式 verify_state → 中性默认值，绝不抛异常。

    返回 (streak, tool_history, command_names)：
    - streak: 校验通过的 streak dict 或 None；
    - tool_history: 每轮 sanitize 为 str hash 列表；
    - command_names: {hash: command}，从 verification_results 的 command 字段
      尽力重建（负反馈点名用；长命令被截断过时 hash 对不上 → 该项无名，fail-open）。
    """
    streak: Optional[dict] = None
    tool_history: list = []
    command_names: dict = {}
    if not isinstance(saved_state, dict):
        return streak, tool_history, command_names
    streak = _sanitize_streak(saved_state.get("streak"))
    raw_history = saved_state.get("tool_history")
    if isinstance(raw_history, list):
        for round_hashes in raw_history:
            if isinstance(round_hashes, list):
                tool_history.append([h for h in round_hashes if isinstance(h, str) and h])
    results = saved_state.get("verification_results")
    if isinstance(results, list):
        for entry in results:
            if not isinstance(entry, dict):
                continue
            cmd = entry.get("command")
            if isinstance(cmd, str) and cmd.strip():
                command_names[command_hash(cmd)] = cmd
    return streak, tool_history, command_names
