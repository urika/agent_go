#!/usr/bin/env python3
"""U6「L2 白名单试点」放行门读数器（包外 dev 工具，stdlib only）。

对一份或多份 bench results jsonl（worker_tournament / agent_go eval bench 产出）与可选
dual_verify 报告 jsonl（每行一份 run_dual_verify 报告，U4 产物）计算 L2 放行门四指标读数，
并对照门槛给出 PASS/FAIL/UNKNOWN。门槛出处：
docs/design/l2-bounded-unattended-requirements-20261015.md §6（放行门）/ §2（术语定义）。

四指标口径（详注见文件头常量区与报告「口径注记」）：
  1. AD rate        = accepted_delivery 为真的记录数 / 批内去重记录数
                     （判定与去重复用 tools/worker_tournament.py report 同款口径）；
  2. P0 事故数      = failure_class ∈ P0_FAILURE_CLASSES 的记录数（代理映射，见常量注记）；
  3. HI（人工介入） = bench 口径无法采集 → 一律 UNKNOWN，不虚构（同 worker_tournament 口径声明 2）；
  4. false-success  = agent_go.dual_verify.summarize 的 false_success_rate
                     （disagree_pass / 主验证判过数）；缺输入或分母为 0 → UNKNOWN，不计 0。

用法：
  python3 tools/l2_gate_report.py --results a.jsonl [b.jsonl ...] \
      [--dual-verify dual.jsonl [dual2.jsonl ...]] [--json] [--output report.md]

多批输入：每份文件一个批次读数 + 全部池化汇总（池化口径见 DECLARATIONS 5）。
默认输出 markdown 到 stdout；--json 输出机器可读 JSON；--output 追加写文件。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# 放行门常量（集中文件头；出处：docs/design/l2-bounded-unattended-requirements-20261015.md）
# ---------------------------------------------------------------------------
GATE_DOC = "docs/design/l2-bounded-unattended-requirements-20261015.md"
GATE_SECTION = "§6 指标与放行门（L2 试点放行行）；P0/HI/false-success 术语定义见 §2"

#: §6：L2 试点放行「该类 AD ≥95%」
GATE_AD_MIN = 0.95
#: §6：L2 试点放行「零 P0」
GATE_P0_MAX = 0
#: §6：L2 试点放行「HI ≤0.5 次/任务」（§2：Plan 确认与 merge 决策为例外点，不计 HI 分子）
GATE_HI_MAX = 0.5
#: §6：L2 试点放行「false-success ≤2%」
GATE_FALSE_SUCCESS_MAX = 0.02

#: P0 类别代理映射：L2 §2 仅给出 P0 语义定义（错合并/数据丢失/密钥泄漏/生产事故），
#: 未枚举 bench failure_class → P0 的映射；bench 记录亦无直接 P0 标记字段。此处取
#: 「非能力侧事故类」的 infrastructure_failure + system_error（agent_go/failure.py
#: FAILURE_POLICY 中 capability_failure=False 的 harness/系统事故子集）作 P0 代理计数，
#: 报告输出中固定标注此口径；其余类别（verification_failure/timeout 等）不计入 P0。
P0_FAILURE_CLASSES: Tuple[str, ...] = ("infrastructure_failure", "system_error")

PASS = "PASS"
FAIL = "FAIL"
UNKNOWN = "UNKNOWN"

#: 浮点门槛比较容差（19/20==0.95 这类二进制不可精确表示的边界）
_EPS = 1e-9

#: 固定口径声明（写入每份报告，不得删改；1-3 与 worker_tournament DECLARATIONS 同源）
DECLARATIONS: Tuple[str, ...] = (
    "1) Metric Freeze Gate：本读数仅基于本次输入文件内部计算，门槛为 L2 需求文档 §6 固定常量，"
    "禁止与任何历史基线批次或外部榜单分数混比。",
    "2) HI（人工介入）在 bench 口径下无法采集（恒 0 只是口径假象）；真实 HI 数据留 S0 影子阶段"
    "采集，本报告不含、不虚构 HI 读数（同 tools/worker_tournament.py 口径声明 2）。",
    "3) 缺输入或分母为 0 的指标一律标注 UNKNOWN，不计为 0（缺失≠合格）。",
    "4) P0 为代理口径：L2 §2 未枚举 bench failure_class → P0 映射，此处取 "
    "infrastructure_failure+system_error 计数；verification_failure/timeout 等能力侧失败不计入 P0。",
    "5) AD 分母 = 批内去重后全部记录（含 budget_abort/user_cancelled 等非能力失败，未剔除），"
    "与 worker_tournament AD 口径一致；去重按 (task_id, repeat) 取最后一条（bench 断点续跑追加防重）；"
    "跨文件不去重（不同文件=独立批次/臂的独立试验）。任务类分组由输入文件承担，本工具不自动按类重分。",
    "6) §6 另有「Cost/AD 劣化 ≤10%」门，本读数器不覆盖（无基线对照输入，属基线对比工具职责）。",
)

# 指标展示顺序（markdown 表行序）
METRIC_ORDER: Tuple[str, ...] = ("ad_rate", "p0_count", "hi", "false_success_rate")

METRIC_LABELS: Dict[str, str] = {
    "ad_rate": "AD rate（accepted_delivery）",
    "p0_count": "P0 事故数",
    "hi": "HI（人工介入次数/任务）",
    "false_success_rate": "false-success rate",
}


# ---------------------------------------------------------------------------
# 输入装载与去重（与 tools/worker_tournament.py 同款语义）
# ---------------------------------------------------------------------------

def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    """读 jsonl，每行须为 JSON 对象；空行跳过；损坏行抛 JSONDecodeError（调用方 fail-closed）。"""
    records: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if isinstance(rec, dict):
            records.append(rec)
    return records


def dedupe_bench_records(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """bench 记录按 (task_id, repeat) 去重取最后一条（worker_tournament 同款：续跑追加防重）。"""
    by_key: Dict[Tuple[Any, Any], Dict[str, Any]] = {}
    for rec in records:
        by_key[(rec.get("task_id"), rec.get("repeat"))] = rec
    return list(by_key.values())


def dedupe_dual_reports(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """dual_verify 报告按 task_id 去重取最后一条；无 task_id 的报告各自保留（不静默丢弃）。"""
    by_key: Dict[Any, Dict[str, Any]] = {}
    kept: List[Dict[str, Any]] = []
    for idx, rec in enumerate(records):
        key = rec.get("task_id")
        if isinstance(key, str) and key:
            by_key[key] = rec
        else:
            kept.append(rec)
    return list(by_key.values()) + kept


def _dual_summarize(reports: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """复用 U4 agent_go.dual_verify.summarize 聚合口径（单一事实源，勿在此重造）。

    延迟 import：仅在实际消费 dual_verify 输入时引入 agent_go 包（bench-only 调用零包依赖）。
    """
    root = str(ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from agent_go.dual_verify import summarize  # noqa: E402  延迟导入（见上注）

    return summarize(list(reports))


# ---------------------------------------------------------------------------
# 四指标计算（每指标返回含 reading/value/gate/verdict 的 dict）
# ---------------------------------------------------------------------------

def _fmt_pct(numerator: int, denominator: int) -> str:
    return f"{100.0 * numerator / denominator:.1f}% ({numerator}/{denominator})"


def ad_rate_metric(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """AD = accepted_delivery 为真数 / 全部去重记录（worker_tournament compute_arm_metrics 同口径）。"""
    den = len(records)
    num = sum(1 for r in records if r.get("accepted_delivery"))
    value = round(num / den, 4) if den else None
    verdict = UNKNOWN if value is None else (PASS if value >= GATE_AD_MIN - _EPS else FAIL)
    return {
        "metric": "ad_rate",
        "value": value,
        "numerator": num,
        "denominator": den,
        "gate": f"≥ {GATE_AD_MIN:g}",
        "reading": _fmt_pct(num, den) if den else "unknown（0 条记录）",
        "verdict": verdict,
    }


def p0_count_metric(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """P0 = failure_class ∈ P0_FAILURE_CLASSES 的记录数（代理口径，见 P0_FAILURE_CLASSES 注记）。

    批内无任何 failure_class 字段（旧 schema）→ UNKNOWN 不计 0（不虚构）；
    字段存在但为 null = 无失败，自然不计入 P0。
    """
    if not any("failure_class" in r for r in records):
        return {
            "metric": "p0_count",
            "value": None,
            "counts": {},
            "gate": f"= {GATE_P0_MAX}",
            "reading": "unknown（记录无 failure_class 字段）",
            "verdict": UNKNOWN,
        }
    counts = {cls: 0 for cls in P0_FAILURE_CLASSES}
    for rec in records:
        cls = rec.get("failure_class")
        if cls in counts:
            counts[cls] += 1
    total = sum(counts.values())
    detail = "/".join(f"{cls}×{n}" for cls, n in counts.items())
    return {
        "metric": "p0_count",
        "value": total,
        "counts": counts,
        "gate": f"= {GATE_P0_MAX}",
        "reading": f"{total}（{detail}）",
        "verdict": PASS if total <= GATE_P0_MAX else FAIL,
    }


def hi_metric() -> Dict[str, Any]:
    """HI：bench 口径无法采集 → 恒 UNKNOWN（0≤0.5 是口径假象，不据此判 PASS；DECLARATIONS 2）。"""
    return {
        "metric": "hi",
        "value": None,
        "gate": f"≤ {GATE_HI_MAX:g} 次/任务",
        "reading": "unknown（bench 口径无 HI 采集，不虚构）",
        "verdict": UNKNOWN,
    }


def false_success_metric(reports: Optional[Sequence[Dict[str, Any]]]) -> Dict[str, Any]:
    """false-success = dual_verify.summarize 的 false_success_rate（分母=主验证判过的可比较任务数）。

    reports=None（缺 dual_verify 输入）或分母为 0 → UNKNOWN，不计 0（DECLARATIONS 3）。
    """
    gate = f"≤ {GATE_FALSE_SUCCESS_MAX:g}"
    if reports is None:
        return {
            "metric": "false_success_rate",
            "value": None,
            "gate": gate,
            "reading": "unknown（缺 dual_verify 输入，不计 0）",
            "verdict": UNKNOWN,
            "dual_summary": None,
        }
    summary = _dual_summarize(reports)
    vc = summary.get("verdict_counts") or {}
    # 分母推导：comparable 中主验证判过 = agree_pass + disagree_pass（dual_verify.summarize 口径）
    den = int(vc.get("agree_pass", 0)) + int(vc.get("disagree_pass", 0))
    value = summary.get("false_success_rate")
    if value is None:
        reading = f"unknown（分母 0：主验证判过 {den} 条，不冒充 0）"
        verdict = UNKNOWN
    else:
        reading = f"{value:.2%}（{summary.get('false_success', 0)}/{den}）"
        verdict = PASS if value <= GATE_FALSE_SUCCESS_MAX + _EPS else FAIL
    return {
        "metric": "false_success_rate",
        "value": value,
        "numerator": summary.get("false_success"),
        "denominator": den,
        "gate": gate,
        "reading": reading,
        "verdict": verdict,
        "dual_summary": summary,
    }


def _na_metric(metric: str, note: str) -> Dict[str, Any]:
    """该批输入不含此指标所需字段 → UNKNOWN（不冒充读数）。"""
    gate = {"ad_rate": f"≥ {GATE_AD_MIN:g}", "p0_count": f"= {GATE_P0_MAX}",
            "hi": f"≤ {GATE_HI_MAX:g} 次/任务"}.get(metric, "")
    return {"metric": metric, "value": None, "gate": gate, "reading": f"unknown（{note}）", "verdict": UNKNOWN}


def _overall(metrics: Dict[str, Dict[str, Any]]) -> str:
    """总判规则：任一 FAIL ⇒ FAIL；四项全 PASS ⇒ PASS；否则 UNKNOWN（缺读数不得判 PASS）。"""
    verdicts = {m.get("verdict") for m in metrics.values()}
    if FAIL in verdicts:
        return FAIL
    if verdicts == {PASS}:
        return PASS
    return UNKNOWN


# ---------------------------------------------------------------------------
# 批次与汇总
# ---------------------------------------------------------------------------

def build_bench_batch(path: Path, records: Sequence[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """构造 bench 批次读数；返回 (batch, 去重后记录)——后者供汇总池化复用。"""
    recs = dedupe_bench_records(records)
    metrics: Dict[str, Dict[str, Any]] = {
        "ad_rate": ad_rate_metric(recs),
        "p0_count": p0_count_metric(recs),
        "hi": hi_metric(),
        "false_success_rate": false_success_metric(None),
    }
    batch = {
        "batch": path.stem,
        "kind": "bench",
        "source": str(path),
        "records": len(recs),
        "metrics": metrics,
        "overall": _overall(metrics),
    }
    return batch, recs


def build_dual_batch(path: Path, records: Sequence[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """构造 dual_verify 批次读数（仅 false-success 可读；AD/P0 不属该输入口径）。"""
    recs = dedupe_dual_reports(records)
    metrics: Dict[str, Dict[str, Any]] = {
        "ad_rate": _na_metric("ad_rate", "dual_verify 报告不含 bench accepted_delivery 字段"),
        "p0_count": _na_metric("p0_count", "dual_verify 报告不含 bench failure_class 字段"),
        "hi": hi_metric(),
        "false_success_rate": false_success_metric(recs),
    }
    batch = {
        "batch": path.stem,
        "kind": "dual_verify",
        "source": str(path),
        "records": len(recs),
        "metrics": metrics,
        "overall": _overall(metrics),
    }
    return batch, recs


def build_aggregate(pooled_bench: Sequence[Dict[str, Any]],
                    pooled_dual: Optional[Sequence[Dict[str, Any]]]) -> Dict[str, Any]:
    """汇总：bench 记录跨批池化（不去重，DECLARATIONS 5）；dual 报告池化后整体 summarize。"""
    metrics: Dict[str, Dict[str, Any]] = {
        "ad_rate": ad_rate_metric(pooled_bench),
        "p0_count": p0_count_metric(pooled_bench),
        "hi": hi_metric(),
        "false_success_rate": false_success_metric(list(pooled_dual) if pooled_dual else None),
    }
    return {
        "batch": "汇总（全部批次池化）",
        "kind": "aggregate",
        "records": len(pooled_bench),
        "dual_reports": len(pooled_dual) if pooled_dual else 0,
        "metrics": metrics,
        "overall": _overall(metrics),
    }


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------

def render_metric_table(metrics: Dict[str, Dict[str, Any]]) -> str:
    lines = ["| 指标 | 读数 | 门槛 | 判定 |", "|---|---|---|---|"]
    for key in METRIC_ORDER:
        m = metrics[key]
        lines.append(f"| {METRIC_LABELS[key]} | {m['reading']} | {m['gate']} | {m['verdict']} |")
    return "\n".join(lines)


def build_json_doc(batches: Sequence[Dict[str, Any]], aggregate: Dict[str, Any],
                   bench_paths: Sequence[Path], dual_paths: Sequence[Path]) -> Dict[str, Any]:
    return {
        "schema": 1,
        "tool": "l2_gate_report",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "gate_source": f"{GATE_DOC} {GATE_SECTION}",
        "gates": {
            "ad_min": GATE_AD_MIN,
            "p0_max": GATE_P0_MAX,
            "hi_max": GATE_HI_MAX,
            "false_success_max": GATE_FALSE_SUCCESS_MAX,
            "p0_failure_classes": list(P0_FAILURE_CLASSES),
        },
        "inputs": {
            "bench": [str(p) for p in bench_paths],
            "dual_verify": [str(p) for p in dual_paths],
        },
        "batches": batches,
        "aggregate": aggregate,
        "declarations": list(DECLARATIONS),
    }


def render_markdown(doc: Dict[str, Any]) -> str:
    lines: List[str] = [
        "# L2 放行门读数（U6 白名单试点）",
        "",
        f"- 生成时间：{doc['generated_at']}",
        f"- 门槛出处：{GATE_DOC} {GATE_SECTION}",
        f"- 门限常量：AD≥{GATE_AD_MIN:g}、P0={GATE_P0_MAX}、HI≤{GATE_HI_MAX:g} 次/任务、"
        f"false-success≤{GATE_FALSE_SUCCESS_MAX:g}",
        f"- 输入 bench results：{len(doc['inputs']['bench'])} 份："
        + ("；".join(f"{Path(p).name}（{b['records']} 条）" for p, b in
                     zip(doc["inputs"]["bench"], [x for x in doc["batches"] if x["kind"] == "bench"]))
           if doc["inputs"]["bench"] else "（无）"),
        f"- 输入 dual_verify 报告：{len(doc['inputs']['dual_verify'])} 份："
        + ("；".join(f"{Path(p).name}（{b['records']} 份报告）" for p, b in
                     zip(doc["inputs"]["dual_verify"], [x for x in doc["batches"] if x["kind"] == "dual_verify"]))
           if doc["inputs"]["dual_verify"] else "（未提供——false-success 读 UNKNOWN）"),
        "- 总判规则：任一指标 FAIL ⇒ FAIL；四项全 PASS ⇒ PASS；否则 UNKNOWN（缺读数不得判 PASS）",
        "",
    ]
    for batch in doc["batches"]:
        lines.append(f"## 批次：{batch['batch']}（{batch['kind']}，{batch['records']} 条记录）")
        lines.append("")
        lines.append(render_metric_table(batch["metrics"]))
        lines.append("")
        lines.append(f"- 批次总判：**{batch['overall']}**")
        lines.append("")
    agg = doc["aggregate"]
    lines.append(f"## {agg['batch']}")
    lines.append("")
    lines.append(render_metric_table(agg["metrics"]))
    lines.append("")
    lines.append(f"- 汇总总判：**{agg['overall']}**")
    lines.append("")
    lines.append("## 口径注记（固定，不得删改）")
    lines.append("")
    lines.extend(f"> {d}" for d in DECLARATIONS)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _resolve_inputs(raw_args: Sequence[str], label: str) -> List[Path]:
    paths: List[Path] = []
    for raw in raw_args:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = ROOT / path
        if not path.is_file():
            raise FileNotFoundError(f"{label} 输入文件不存在：{path}")
        paths.append(path)
    return paths


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="U6 L2 白名单试点放行门读数器（AD/P0/HI/false-success 四指标 vs 门槛）")
    parser.add_argument("--results", nargs="+", required=True,
                        help="一份或多份 bench results jsonl（worker_tournament / eval bench 产出）")
    parser.add_argument("--dual-verify", nargs="+", default=None,
                        help="可选：一份或多份 dual_verify 报告 jsonl（每行一份 run_dual_verify 报告）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON（默认 markdown）")
    parser.add_argument("--output", default=None, help="把报告（markdown 或 --json 格式）另写一份到该文件")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        bench_paths = _resolve_inputs(args.results, "bench results")
        dual_paths = _resolve_inputs(args.dual_verify, "dual_verify") if args.dual_verify else []
    except FileNotFoundError as exc:
        print(f"[l2-gate] {exc}", file=sys.stderr)
        return EXIT_FAIL

    batches: List[Dict[str, Any]] = []
    pooled_bench: List[Dict[str, Any]] = []
    pooled_dual: List[Dict[str, Any]] = []
    # 先 bench 后 dual：batches 顺序 = bench 批次序 + dual 批次序（与 markdown 输入列表 zip 配对）
    for path in bench_paths:
        try:
            records = load_jsonl(path)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[l2-gate] 输入文件损坏：{path}（{exc}）", file=sys.stderr)
            return EXIT_FAIL
        batch, recs = build_bench_batch(path, records)
        pooled_bench.extend(recs)
        batches.append(batch)
    for path in dual_paths:
        try:
            records = load_jsonl(path)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[l2-gate] 输入文件损坏：{path}（{exc}）", file=sys.stderr)
            return EXIT_FAIL
        batch, recs = build_dual_batch(path, records)
        pooled_dual.extend(recs)
        batches.append(batch)

    aggregate = build_aggregate(pooled_bench, pooled_dual)
    doc = build_json_doc(batches, aggregate, bench_paths, dual_paths)
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n" if args.json else render_markdown(doc)

    print(text, end="")
    if args.output:
        out_path = Path(args.output).expanduser()
        if not out_path.is_absolute():
            out_path = ROOT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        print(f"[l2-gate] 报告已写：{out_path}", file=sys.stderr)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
