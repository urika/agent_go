"""tests for tools/l2_gate_report.py（U6 L2 放行门读数器；全本地 fixture，零真实 LLM/bench）。

覆盖：
- 四指标计算：AD rate（含 0.95 边界与 (task_id,repeat) 去重）、P0（代理口径 infra+system_error、
  能力侧失败不计、无字段→unknown）、HI（bench 口径恒 unknown 不虚构）、
  false-success（消费 agent_go.dual_verify.summarize 口径：分母=主验证判过数；缺输入/分母 0→unknown）
- unknown 语义：缺输入或分母为 0 一律 UNKNOWN 不计 0；总判规则（任一 FAIL⇒FAIL，全 PASS⇒PASS，否则 UNKNOWN）
- 多批输入：逐批读数 + 池化汇总（跨文件不去重）
- CLI：markdown / --json / --output / 缺文件与损坏行的 fail-closed 退出码
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

TOOLS_PATH = Path(__file__).resolve().parent.parent / "tools" / "l2_gate_report.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("l2_gate_report", TOOLS_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load_tool()

# 能力侧失败类别（failure.py FAILURE_CLASSES 中不属 P0 代理口径的部分）
CAPABILITY_SIDE_CLASSES = ("model_failure", "verification_failure", "timeout",
                           "budget_abort", "delivery_failure", "user_cancelled")


def bench_rec(task_id, repeat=1, accepted=True, failure_class="__unset__"):
    """合成 bench results 记录；failure_class='__unset__' 表示整个字段缺失（旧 schema）。"""
    rec = {"task_id": task_id, "repeat": repeat, "accepted_delivery": accepted}
    if failure_class != "__unset__":
        rec["failure_class"] = failure_class
    return rec


def dual_rec(task_id, verdict, main_verified=True):
    """合成 run_dual_verify 报告行（字段语义见 agent_go/dual_verify.py 模块头）。"""
    return {
        "task_id": task_id,
        "verdict": verdict,
        "main_verified": main_verified,
        "oracle_present": verdict != "oracle_absent",
    }


def write_jsonl(path: Path, records) -> Path:
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
    return path


def make_bench(tmp_path, name, records) -> Path:
    return write_jsonl(tmp_path / f"{name}.jsonl", records)


class TestGateConstants:
    """门限常量须与 L2 需求文档 §6 一致（防止常量漂移）。"""

    def test_thresholds_match_l2_doc(self):
        assert tool.GATE_AD_MIN == 0.95
        assert tool.GATE_P0_MAX == 0
        assert tool.GATE_HI_MAX == 0.5
        assert tool.GATE_FALSE_SUCCESS_MAX == 0.02

    def test_gate_doc_reference(self):
        assert "l2-bounded-unattended-requirements-20261015" in tool.GATE_DOC
        assert "§6" in tool.GATE_SECTION

    def test_p0_proxy_classes_only_incident_side(self):
        assert set(tool.P0_FAILURE_CLASSES) == {"infrastructure_failure", "system_error"}
        for cls in CAPABILITY_SIDE_CLASSES:
            assert cls not in tool.P0_FAILURE_CLASSES


class TestADRate:
    def test_ad_boundary_95_percent_pass(self):
        # 19/20 = 0.95 恰好压线 → PASS（门槛为 ≥）
        recs = [bench_rec(f"t{i}", accepted=(i < 19)) for i in range(20)]
        m = tool.ad_rate_metric(recs)
        assert m["value"] == 0.95 and m["verdict"] == tool.PASS
        assert (m["numerator"], m["denominator"]) == (19, 20)

    def test_ad_below_threshold_fail(self):
        recs = [bench_rec(f"t{i}", accepted=(i < 18)) for i in range(20)]
        assert tool.ad_rate_metric(recs)["verdict"] == tool.FAIL

    def test_ad_zero_records_unknown(self):
        m = tool.ad_rate_metric([])
        assert m["value"] is None and m["verdict"] == tool.UNKNOWN
        assert "unknown" in m["reading"]

    def test_ad_dedupe_task_id_repeat_last_wins(self):
        # 断点续跑追加：同 (task_id, repeat) 去重取最后一条
        recs = [bench_rec("t1", accepted=False), bench_rec("t1", accepted=True), bench_rec("t2")]
        batch, kept = tool.build_bench_batch(Path("results_x.jsonl"), recs)
        assert len(kept) == 2
        assert batch["metrics"]["ad_rate"]["value"] == 1.0

    def test_ad_missing_accepted_field_counts_as_not_accepted(self):
        recs = [{"task_id": "t1", "repeat": 1, "failure_class": None}, bench_rec("t2")]
        m = tool.ad_rate_metric(tool.dedupe_bench_records(recs))
        assert (m["numerator"], m["denominator"]) == (1, 2)


class TestP0Count:
    def test_p0_counts_infra_and_system_error(self):
        recs = [bench_rec("t1", accepted=False, failure_class="infrastructure_failure"),
                bench_rec("t2", accepted=False, failure_class="system_error"),
                bench_rec("t3", accepted=True, failure_class="verification_failure")]
        m = tool.p0_count_metric(recs)
        assert m["value"] == 2 and m["verdict"] == tool.FAIL
        assert m["counts"] == {"infrastructure_failure": 1, "system_error": 1}

    def test_p0_capability_side_failures_not_counted(self):
        recs = [bench_rec(f"t{i}", accepted=False, failure_class=cls)
                for i, cls in enumerate(CAPABILITY_SIDE_CLASSES)]
        m = tool.p0_count_metric(recs)
        assert m["value"] == 0 and m["verdict"] == tool.PASS

    def test_p0_null_failure_class_pass(self):
        m = tool.p0_count_metric([bench_rec("t1", failure_class=None)])
        assert m["value"] == 0 and m["verdict"] == tool.PASS

    def test_p0_field_absent_everywhere_unknown(self):
        # 旧 schema 无 failure_class 字段 → 不虚构 0
        recs = [{"task_id": "t1", "repeat": 1, "accepted_delivery": True}]
        m = tool.p0_count_metric(recs)
        assert m["value"] is None and m["verdict"] == tool.UNKNOWN
        assert "failure_class" in m["reading"]


class TestHI:
    def test_hi_always_unknown_in_bench(self):
        # bench 口径无 HI 采集：不因「恒 0 ≤ 0.5」判 PASS（同 worker_tournament 口径声明 2）
        for recs in ([bench_rec("t1")], []):
            m = tool.hi_metric()
            assert m["value"] is None and m["verdict"] == tool.UNKNOWN
            assert "不虚构" in m["reading"]


class TestFalseSuccess:
    def test_missing_dual_input_unknown_not_zero(self):
        m = tool.false_success_metric(None)
        assert m["value"] is None and m["verdict"] == tool.UNKNOWN
        assert "缺 dual_verify 输入" in m["reading"]

    def test_zero_denominator_unknown_not_zero(self):
        # 全部 blocked / oracle_absent → 主验证判过 0 条 → 分母 0 → unknown
        recs = [dual_rec("t1", "blocked", main_verified=None), dual_rec("t2", "oracle_absent")]
        m = tool.false_success_metric(recs)
        assert m["value"] is None and m["verdict"] == tool.UNKNOWN
        assert m["denominator"] == 0

    def test_false_success_rate_fail(self):
        # disagree_pass=1 / 主验证判过(agree_pass3+disagree_pass1)=4 → 0.25 FAIL
        recs = [dual_rec(f"t{i}", "agree_pass") for i in range(3)] + [dual_rec("t4", "disagree_pass")]
        m = tool.false_success_metric(recs)
        assert m["value"] == 0.25 and m["verdict"] == tool.FAIL
        assert (m["numerator"], m["denominator"]) == (1, 4)

    def test_false_success_zero_pass(self):
        recs = [dual_rec(f"t{i}", "agree_pass") for i in range(4)]
        m = tool.false_success_metric(recs)
        assert m["value"] == 0.0 and m["verdict"] == tool.PASS

    def test_false_success_boundary_2_percent_pass(self):
        # 1/50 = 2% 恰好压线 → PASS（门槛为 ≤）；2/50 = 4% FAIL
        recs = [dual_rec("t0", "disagree_pass")] + [dual_rec(f"t{i}", "agree_pass") for i in range(1, 50)]
        assert tool.false_success_metric(recs)["verdict"] == tool.PASS
        recs.append(dual_rec("t50", "disagree_pass"))
        m = tool.false_success_metric(recs)  # 2/51 ≈ 3.9% FAIL
        assert m["value"] == round(2 / 51, 4) and m["verdict"] == tool.FAIL

    def test_false_success_consumes_dual_verify_summarize(self):
        # 口径一致性：读数必须等于 agent_go.dual_verify.summarize 的 false_success_rate
        from agent_go import dual_verify

        recs = [dual_rec(f"t{i}", "agree_pass") for i in range(3)] + [dual_rec("t3", "disagree_pass")]
        m = tool.false_success_metric(recs)
        assert m["value"] == dual_verify.summarize(recs)["false_success_rate"]
        assert m["dual_summary"]["comparable"] == 4

    def test_dual_reports_dedupe_by_task_id_last_wins(self):
        recs = [dual_rec("t1", "agree_pass"), dual_rec("t1", "disagree_pass"), dual_rec("t2", "agree_pass")]
        kept = tool.dedupe_dual_reports(recs)
        assert len(kept) == 2
        m = tool.false_success_metric(kept)
        assert m["value"] == 0.5  # 1 disagree_pass / 2 主验证判过

    def test_dual_reports_without_task_id_kept(self):
        kept = tool.dedupe_dual_reports([{"verdict": "agree_pass"}, {"verdict": "agree_pass"}])
        assert len(kept) == 2


class TestOverallVerdict:
    def test_any_fail_is_fail(self):
        metrics = {"ad": {"verdict": tool.PASS}, "p0": {"verdict": tool.FAIL},
                   "hi": {"verdict": tool.UNKNOWN}, "fs": {"verdict": tool.UNKNOWN}}
        assert tool._overall(metrics) == tool.FAIL

    def test_all_pass_required_for_pass(self):
        metrics = {"ad": {"verdict": tool.PASS}, "p0": {"verdict": tool.PASS},
                   "hi": {"verdict": tool.PASS}, "fs": {"verdict": tool.PASS}}
        assert tool._overall(metrics) == tool.PASS

    def test_missing_reading_is_unknown(self):
        metrics = {"ad": {"verdict": tool.PASS}, "p0": {"verdict": tool.PASS},
                   "hi": {"verdict": tool.UNKNOWN}, "fs": {"verdict": tool.UNKNOWN}}
        assert tool._overall(metrics) == tool.UNKNOWN


class TestCli:
    def test_multi_batch_markdown_per_batch_and_aggregate(self, tmp_path, capsys):
        a = make_bench(tmp_path, "arm_a", [bench_rec(f"t{i}", accepted=(i < 19)) for i in range(20)])
        b = make_bench(tmp_path, "arm_b", [bench_rec("t1", accepted=False, failure_class="system_error"),
                                           bench_rec("t2", accepted=False)])
        rc = tool.main(["--results", str(a), str(b)])
        assert rc == tool.EXIT_OK
        out = capsys.readouterr().out
        assert "## 批次：arm_a" in out and "## 批次：arm_b" in out
        assert "## 汇总（全部批次池化）" in out
        assert "19/20" in out and "0.0% (0/2)" in out and "19/22" in out  # 池化 = 逐批记录直接合并
        assert out.count("不虚构") >= 3  # 批次×2 + 汇总 的 HI unknown 行
        assert "口径注记" in out

    def test_aggregate_no_cross_file_dedupe(self, tmp_path, capsys):
        # 同一 (task_id, repeat) 出现在两份文件 = 两次独立试验，汇总不去重
        a = make_bench(tmp_path, "a1", [bench_rec("t1", accepted=True)])
        b = make_bench(tmp_path, "a2", [bench_rec("t1", accepted=True)])
        rc = tool.main(["--results", str(a), str(b), "--json"])
        assert rc == tool.EXIT_OK
        doc = json.loads(capsys.readouterr().out)
        assert doc["aggregate"]["metrics"]["ad_rate"]["denominator"] == 2

    def test_json_output_structure(self, tmp_path, capsys):
        bench = make_bench(tmp_path, "arm", [bench_rec("t1", accepted=True, failure_class=None),
                                             bench_rec("t2", accepted=True, failure_class=None)])
        dual = write_jsonl(tmp_path / "dual.jsonl", [dual_rec("t1", "agree_pass"),
                                                     dual_rec("t2", "disagree_pass")])
        rc = tool.main(["--results", str(bench), "--dual-verify", str(dual), "--json"])
        assert rc == tool.EXIT_OK
        doc = json.loads(capsys.readouterr().out)
        assert doc["tool"] == "l2_gate_report" and doc["schema"] == 1
        assert doc["gates"] == {"ad_min": 0.95, "p0_max": 0, "hi_max": 0.5,
                                "false_success_max": 0.02,
                                "p0_failure_classes": ["infrastructure_failure", "system_error"]}
        kinds = {b["kind"] for b in doc["batches"]}
        assert kinds == {"bench", "dual_verify"}
        agg = doc["aggregate"]["metrics"]
        assert agg["ad_rate"]["value"] == 1.0 and agg["ad_rate"]["verdict"] == tool.PASS
        assert agg["p0_count"]["value"] == 0 and agg["p0_count"]["verdict"] == tool.PASS
        assert agg["hi"]["verdict"] == tool.UNKNOWN
        assert agg["false_success_rate"]["value"] == 0.5
        assert agg["false_success_rate"]["verdict"] == tool.FAIL
        # HI 恒 unknown：任何批次都不冒充 HI 读数
        assert all(b["metrics"]["hi"]["verdict"] == tool.UNKNOWN for b in doc["batches"])
        assert len(doc["declarations"]) >= 3

    def test_dual_batch_ad_p0_not_applicable(self, tmp_path, capsys):
        bench = make_bench(tmp_path, "arm", [bench_rec("t1")])
        dual = write_jsonl(tmp_path / "dual.jsonl", [dual_rec("t1", "agree_pass")])
        tool.main(["--results", str(bench), "--dual-verify", str(dual), "--json"])
        doc = json.loads(capsys.readouterr().out)
        dual_batch = next(b for b in doc["batches"] if b["kind"] == "dual_verify")
        assert dual_batch["metrics"]["ad_rate"]["verdict"] == tool.UNKNOWN
        assert dual_batch["metrics"]["false_success_rate"]["value"] == 0.0

    def test_output_flag_writes_file(self, tmp_path, capsys):
        bench = make_bench(tmp_path, "arm", [bench_rec("t1")])
        out_file = tmp_path / "gate.md"
        rc = tool.main(["--results", str(bench), "--output", str(out_file)])
        assert rc == tool.EXIT_OK
        capsys.readouterr()
        assert out_file.is_file()
        assert "L2 放行门读数" in out_file.read_text(encoding="utf-8")

    def test_missing_input_file_fail_closed(self, tmp_path, capsys):
        rc = tool.main(["--results", str(tmp_path / "nope.jsonl")])
        assert rc == tool.EXIT_FAIL
        assert "不存在" in capsys.readouterr().err

    def test_corrupt_jsonl_fail_closed(self, tmp_path, capsys):
        bad = tmp_path / "bad.jsonl"
        bad.write_text('{"task_id": "t1"\nnot-json\n', encoding="utf-8")
        assert tool.main(["--results", str(bad)]) == tool.EXIT_FAIL
        assert "损坏" in capsys.readouterr().err

    def test_results_flag_required(self):
        with pytest.raises(SystemExit) as exc:
            tool.main(["--json"])
        assert exc.value.code == 2

    def test_empty_bench_file_all_unknown(self, tmp_path, capsys):
        empty = make_bench(tmp_path, "empty", [])
        tool.main(["--results", str(empty), "--json"])
        doc = json.loads(capsys.readouterr().out)
        metrics = doc["batches"][0]["metrics"]
        assert metrics["ad_rate"]["verdict"] == tool.UNKNOWN
        assert metrics["p0_count"]["verdict"] == tool.UNKNOWN
        assert doc["batches"][0]["overall"] == tool.UNKNOWN
