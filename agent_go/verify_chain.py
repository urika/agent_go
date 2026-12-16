"""verify_chain.py — 验证机械前置层（AG-2，吸收 llama-defender verification_chain L1）。

来源：llama-defender `verification_chain.py` 的 L1 MechanicalHandler（职责链 +
确定性检查），按双端评审（docs/in/protocol-layer-ownership-review-feedback-20260902.md
§三 AG-2）适配 agent_go 语境后吸收：

- 空 diff / 畸形 diff → 零成本直接判失败，不进入 LLM 语义评估；
- topic_relevance 只做**建议性**检查（中文描述按 \\W+ 分词易误判，只记日志不拦截）；
- 通过闸后委托默认 LLM 语义策略。

与上游的差异（适配说明）：
- 无 citation 概念（agent_go 的 Patch 无引用锚），citation_existence 不吸收；
- 无 L3 台账验证（台账数据在代理侧，待 R17 signals 端点落地后再评估）；
- "编译错/测试红"不重复实现——agent_go 的 shell 验证命令在语义评估之前执行，
  已覆盖该类拦截；本层补的是 shell 验证**空转通过**（heuristic/manual 验证）
  时的确定性兜底。

用法（opt-in）：config.json 中 `evaluator.strategy = "chain"`。

企业扫描器质量通道（T-C3 / ENT-4）：`verification.scanners` 配置外部扫描器
（bandit / pip-audit 等企业安全与质量扫描），在语义评估前执行；blocking
扫描未通过 → 零 LLM 成本短路判失败（L2 门 false-success 遏制）。默认空
列表 = 功能关。
"""
import logging
import re
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from .utils import _is_safe_verification_command

# ═══════════════════════════════════════════════════════════════
# 机械闸（吸收自 MechanicalHandler，适配 agent_go）
# ═══════════════════════════════════════════════════════════════

class MechanicalGate:
    """机械验证闸——确定性规则，零成本，永远先于 LLM 评估执行。

    检查项（blocking = 拦截进入 LLM 评估）：
    - non_empty_diff（blocking）：变更内容为空 = 失败（空补丁无评估价值）
    - diff_well_formed（blocking）：diff 结构宽松合法性（与上游同规则）
    - topic_relevance（advisory）：任务关键词覆盖，只记日志不拦截
    """

    def verify(self, diff: str, task_description: str = "",
               logger: Optional[logging.Logger] = None) -> dict:
        """返回 {"passed": bool, "checks": [CheckResult...]}。"""
        checks: List[dict] = []

        # 1. 空 diff（blocking）
        empty = not diff or not diff.strip()
        checks.append({
            "rule_name": "non_empty_diff",
            "passed": not empty,
            "detail": "" if not empty else "empty diff (no changes to evaluate)",
        })

        # 2. diff 结构合法性（blocking，宽松——与上游 _diff_well_formed 同规则）
        if not empty:
            ok = self._diff_well_formed(diff)
            checks.append({
                "rule_name": "diff_well_formed",
                "passed": ok,
                "detail": "" if ok else "malformed diff (missing ---/+++ headers or hunk structure)",
            })

        # 3. 任务关键词覆盖（advisory——中文描述易误判，只记录不拦截）
        desc = (task_description or "").lower()
        if desc and not empty:
            keywords = [w for w in re.split(r"\W+", desc) if len(w) >= 4][:20]
            if keywords and not any(w in diff.lower() for w in keywords):
                checks.append({
                    "rule_name": "topic_relevance",
                    "passed": True,  # advisory：永不拦截
                    "detail": "advisory: diff shows no overlap with task description keywords",
                })
                if logger is not None:
                    logger.info("[verify_chain] advisory: diff 与任务描述关键词无重叠"
                                "（不拦截，供语义评估参考）")

        passed = all(c["passed"] for c in checks)
        return {"passed": passed, "checks": checks}

    @staticmethod
    def _diff_well_formed(diff: str) -> bool:
        """宽松检查——空 diff 或带 ---/+++ 头的 unified diff 片段视为合法。"""
        if not diff or not diff.strip():
            return False
        if diff.startswith("---") or "\n---" in diff:
            return True
        # 非 diff 类输出（text 任务）只要有内容即合法
        return True

    @staticmethod
    def first_failure(verdict: dict) -> str:
        """取第一条失败检查的 detail（供 reason/suggestions 使用）。"""
        for c in verdict.get("checks", []):
            if not c.get("passed", True):
                return c.get("detail") or c.get("rule_name", "mechanical_check_failed")
        return "mechanical_check_failed"


# ═══════════════════════════════════════════════════════════════
# 企业扫描器质量通道（T-C3 / ENT-4）
# ═══════════════════════════════════════════════════════════════

_STDERR_TAIL_LIMIT = 500


def _scanner_entries(config: dict) -> List[dict]:
    """读取 verification.scanners 配置（容错：缺键/类型错 → 空列表 = 功能关）。"""
    section = config.get("verification") if isinstance(config, dict) else None
    entries = section.get("scanners") if isinstance(section, dict) else None
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict)]


def run_external_scanners(config: dict, workdir, timeout: int = 120) -> Dict[str, Any]:
    """ENT-4 企业扫描器质量通道：在语义评估前执行外部安全/质量扫描器。

    配置（config.json `verification.scanners`，默认空列表 = 功能关）::

        "verification": {
          "scanners": [
            {"name": "bandit",    "command": "python3 -m bandit -r agent_go", "blocking": false},
            {"name": "pip-audit", "command": "python3 -m pip_audit",           "blocking": false}
          ]
        }

    语义：
    - 每条 command 逐条过 ``utils._is_safe_verification_command`` 白名单；
      不安全 → 该扫描器 status="rejected"（记录 reason），**不执行**；
    - subprocess 执行（capture_output/text/timeout，不降级 shell=True，
      与 executor 验证命令同一执行口径；timeout 为单条子命令超时，
      entry 自带 ``timeout`` 字段优先，否则沿用全局 timeout）；
      超时 → status="timeout"，异常 → status="error"，**不抛出**
      （扫描器故障不打断验证链）；
    - 多扫描器经 ThreadPoolExecutor 并行执行（max_workers=min(4, N)），
      单个扫描器超时/异常只影响自身结果，不影响其他扫描器；
    - passed = (status == "executed" and exit_code == 0)；
    - all_passed：全部扫描器 passed（空列表 → True，功能关 = 零影响）；
    - blocking_failed：任一 blocking 扫描器未通过（fail/error/rejected 均
      fail-closed——显式配置的阻断门无法运行时不得静默变为通过）。

    返回::

        {"results": [{"name", "command", "exit_code", "passed", "blocking",
                      "duration_sec", "stderr_tail"(≤500字), "status",
                      "reason"(仅 rejected)}],
         "all_passed": bool, "blocking_failed": bool}

    建议调用点（executor 侧接线由主会话负责）：shell 验证命令通过后、
    ``evaluator.evaluate`` 语义评估之前，直接调用本函数（ChainEvalStrategy
    内部已内置同一顺序：机械闸 → 扫描器 → LLM 语义评估）。
    """
    entries = _scanner_entries(config)
    if not entries:
        # 功能关：零线程池、零子进程，直接返回同形空聚合
        return {"results": [], "all_passed": True, "blocking_failed": False}

    # 并行提交：每个 entry 一个 worker，结果按 entry 顺序回填（与串行版同序）
    results: List[Optional[dict]] = [None] * len(entries)
    with ThreadPoolExecutor(max_workers=min(4, len(entries))) as pool:
        futures = {pool.submit(_run_scanner_entry, e, i, workdir, timeout): i
                   for i, e in enumerate(entries, start=1)}
        for fut, i in futures.items():
            try:
                results[i - 1] = fut.result()
            except Exception as exc:  # worker 内部已隔离；此处兜底池级故障
                results[i - 1] = _scanner_fallback_entry(entries[i - 1], i, exc)

    # 兜底保证：池级故障行已被 fallback 覆盖，此处结果行均非 None（mypy narrows 不了，显式收窄）
    final: List[dict] = [r if r is not None else _scanner_fallback_entry(entries[i], i + 1, RuntimeError("no result")) for i, r in enumerate(results)]
    return {
        "results": final,
        "all_passed": all(r["passed"] for r in final),
        "blocking_failed": any(r["blocking"] and not r["passed"] for r in final),
    }


def _scanner_fallback_entry(entry: dict, idx: int, exc: Exception) -> dict:
    """池级故障兜底结果（worker 正常路径不会走到这里），键集与正常条目一致。"""
    return {
        "name": str(entry.get("name") or f"scanner-{idx}"),
        "command": str(entry.get("command") or "").strip(),
        "exit_code": None,
        "passed": False,
        "blocking": bool(entry.get("blocking", False)),
        "duration_sec": 0.0,
        "stderr_tail": f"{type(exc).__name__}: {exc}"[:_STDERR_TAIL_LIMIT],
        "status": "error",
    }


def _run_scanner_entry(entry: dict, idx: int, workdir, timeout: int) -> dict:
    """执行单个扫描器条目（线程池 worker）：超时/异常在本条目内隔离。

    超时取 entry 自带 ``timeout`` 字段优先（正数才生效），否则沿用全局
    timeout；子进程调用经 ``_run_scanner_command``（capture_output 安全形态）。
    """
    name = str(entry.get("name") or f"scanner-{idx}")
    command = str(entry.get("command") or "").strip()
    blocking = bool(entry.get("blocking", False))
    entry_timeout = entry.get("timeout")
    if not isinstance(entry_timeout, (int, float)) or isinstance(entry_timeout, bool) \
            or entry_timeout <= 0:
        entry_timeout = timeout

    item: Dict[str, Any] = {
        "name": name,
        "command": command,
        "exit_code": None,
        "passed": False,
        "blocking": blocking,
        "duration_sec": 0.0,
        "stderr_tail": "",
        "status": "executed",
    }

    # ── 安全门禁：逐条过白名单，不安全 → rejected，不执行 ──
    safe, reason = _is_safe_verification_command(command)
    if not safe:
        item["status"] = "rejected"
        item["reason"] = reason
        return item

    # ── 执行（&& 链拆分逐条执行，与 executor 验证命令口径一致）──
    start = time.time()
    try:
        exit_code, err = _run_scanner_command(command, str(workdir), int(entry_timeout))
        item["exit_code"] = exit_code
        item["passed"] = exit_code == 0
        item["stderr_tail"] = (err or "")[-_STDERR_TAIL_LIMIT:]
    except subprocess.TimeoutExpired:
        item["status"] = "timeout"
        item["stderr_tail"] = f"timeout after {entry_timeout}s"
    except Exception as exc:  # 扫描器异常不允许打断验证链
        item["status"] = "error"
        item["stderr_tail"] = f"{type(exc).__name__}: {exc}"[:_STDERR_TAIL_LIMIT]
    item["duration_sec"] = round(time.time() - start, 3)
    return item


def _run_scanner_command(command: str, cwd: str, timeout: int):
    """执行单条扫描命令（支持 && 链短路），返回 (exit_code, stderr 拼接)。"""
    exit_code, err = 0, ""
    for part in (p.strip() for p in command.split("&&")):
        if not part:
            continue
        proc = subprocess.run(shlex.split(part), cwd=cwd,
                              capture_output=True, text=True, timeout=timeout)
        exit_code = proc.returncode
        err += proc.stderr or ""
        if exit_code != 0:
            break  # && 短路：前一条失败则整体失败
    return exit_code, err


def scanner_verdict(result: dict) -> str:
    """纯函数：单条扫描器结果 → "pass" | "fail" | "skipped"（供验证链消费）。

    - executed 且 exit_code==0 → "pass"；exit_code!=0 → "fail"；
    - rejected（安全门禁拒绝，未执行）→ "skipped"；
    - error（超时/异常）：blocking → "fail"（fail-closed），非 blocking →
      "skipped"（咨询性扫描器的基础设施故障 ≠ 质量失败）。
    """
    status = result.get("status", "executed")
    if status == "rejected":
        return "skipped"
    if status in ("error", "timeout"):
        return "fail" if result.get("blocking") else "skipped"
    return "pass" if result.get("exit_code") == 0 else "fail"


# ═══════════════════════════════════════════════════════════════
# EvalStrategy：机械前置 + 委托 LLM 语义评估
# ═══════════════════════════════════════════════════════════════

class ChainEvalStrategy:
    """链式评估策略——机械闸先行，通过后委托默认 LLM 语义策略。

    机械闸失败时零成本短路（cost_usd=0，不发起 LLM 调用）；
    通过时行为与 default 策略完全一致。

    T-C3/ENT-4 扫描器步骤（内置于本策略，`verification.scanners` 为空时
    零执行、行为不变）：机械闸通过后、LLM 语义评估前执行企业扫描器；
    blocking 扫描未通过 → 同样零成本短路判失败，扫描结果随 verdict 附上
    （`scanner_results`，审计用）。executor 侧若需独立调用，建议调用点为
    shell 验证命令通过后、evaluate() 之前，直接调
    ``verify_chain.run_external_scanners(config, worktree)``。
    """
    name = "chain"
    description = "机械前置层 + LLM 语义评估（AG-2，吸收 verification_chain L1）"

    def __call__(self, subtask: dict, worktree: Path, verification: str,
                 previous_attempts: list, config: dict, logger: logging.Logger) -> dict:
        start = time.time()
        # 延迟 import：避免 evaluator ↔ verify_chain 模块级循环依赖
        from .evaluator import _default_semantic_eval, _get_worktree_diff

        diff_base = config.get("_pre_work_head") or config.get("_base_commit", "")
        diff = _get_worktree_diff(worktree, base_commit=diff_base)

        description = f"{subtask.get('title', '')} {subtask.get('description', '')}"
        verdict = MechanicalGate().verify(diff, description, logger)

        if not verdict["passed"]:
            reason = MechanicalGate.first_failure(verdict)
            logger.info(f"[verify_chain] 机械闸拦截（零成本短路）: {reason}")
            return {
                "passed": False,
                "confidence": 1.0,
                "reason": f"[mechanical] {reason}",
                "suggestions": "子任务未产生可评估的有效变更；请确认执行是否真正修改了文件。",
                "cost_usd": 0.0,
                "latency_ms": (time.time() - start) * 1000,
            }

        # ── ENT-4 企业扫描器质量通道（T-C3）──
        # scanners 为空 = 功能关（零执行零开销）；blocking 扫描未通过 →
        # 零 LLM 成本短路判失败（L2 门 false-success 遏制）；非阻塞扫描
        # 结果只随结果附上（审计），不改变语义评估结论。
        scan = run_external_scanners(config, worktree)
        if scan["blocking_failed"]:
            culprit = next(r for r in scan["results"] if r["blocking"] and not r["passed"])
            detail = (culprit.get("stderr_tail") or culprit.get("reason") or "")[:200]
            logger.info(f"[verify_chain] 企业扫描器拦截（零成本短路）: "
                        f"{culprit['name']} status={culprit['status']} {detail}")
            return {
                "passed": False,
                "confidence": 1.0,
                "reason": f"[scanners] {culprit['name']}: exit={culprit['exit_code']} {detail}".strip(),
                "suggestions": (f"企业扫描器 {culprit['name']}（blocking）未通过，"
                                f"请修复扫描发现的问题后重试。扫描输出尾部: {detail}"),
                "cost_usd": 0.0,
                "latency_ms": (time.time() - start) * 1000,
                "scanner_results": scan["results"],
            }

        result = _default_semantic_eval(subtask, worktree, verification,
                                        previous_attempts, config, logger)
        # 保留机械检查痕迹（审计用），不改变语义评估结论
        result.setdefault("mechanical_checks", [
            {"rule_name": c["rule_name"], "passed": c["passed"]}
            for c in verdict["checks"]])
        # 扫描器结果同样随附（空列表 = 功能关），供 meta/审计消费
        result.setdefault("scanner_results", scan["results"])
        return result


__all__ = ["MechanicalGate", "ChainEvalStrategy", "run_external_scanners", "scanner_verdict"]
