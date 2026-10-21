"""tests for tools/worker_tournament.py（全 mock，零真实 bench/LLM 调用）。

覆盖 spec AC-004（配置校验/幂等跳过/结果文件名）、AC-005（report 指标与口径）、
AC-006（dry_run 端到端：mock bench 子进程写合成 jsonl → run → report 全链）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOLS_PATH = Path(__file__).resolve().parent.parent / "tools" / "worker_tournament.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("worker_tournament", TOOLS_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load_tool()


class FakeBench:
    """mock `agent_go eval bench` 子进程：按命令行参数写合成 JSONL 到 --output 路径。"""

    def __init__(self, task_ids=("t1", "t2")):
        self.task_ids = list(task_ids)
        self.calls = []

    def __call__(self, cmd, **_kwargs):  # 与 subprocess.run(cmd, **kwargs) 签名对齐
        self.calls.append(list(cmd))

        def opt(flag):
            return cmd[cmd.index(flag) + 1]

        output = Path(opt("--output"))
        repeat = int(opt("--repeat"))
        # 与 bench 同语义：--suite 缺省时记录 suite=canonical
        suite = opt("--suite") if "--suite" in cmd else "canonical"
        lines = []
        for task_id in self.task_ids:
            for rep in range(1, repeat + 1):
                lines.append(json.dumps({
                    "task_id": task_id, "repeat": rep, "suite": suite,
                    "source_batch": opt("--source-batch"),
                    "model": opt("--candidate-models"),
                    "worker_backend": opt("--worker-backend"),
                    "accepted_delivery": True, "binary_pass": True, "pass_rate": 1.0,
                    "failure_class": None, "kill_reason": "none",
                    "failed": 0, "total_subtasks": 1,
                    "total_cost_usd": 0.01, "dollar_per_pass": 0.01,
                    "subprocess_exit": 0, "elapsed_sec": 1.0,
                }, ensure_ascii=False))
        output.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return SimpleNamespace(returncode=0)


def make_tasks_dir(base: Path, names, catalog=None) -> Path:
    tasks = base / "tasks_root"
    (tasks / "tasks").mkdir(parents=True, exist_ok=True)
    for i, name in enumerate(names, start=1):
        (tasks / "tasks" / f"{i:02d}-{name}.yaml").write_text(f"id: {name}\n", encoding="utf-8")
    if catalog is not None:
        (tasks / "task_catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    return tasks


def base_cfg(tasks_dir: Path, **overrides):
    cfg = {
        "name": "mini",
        "suite": "golden",
        "repeat": 1,
        "bench_parallel": 1,
        "with_delivery": False,
        "source_batch_prefix": "workerT",
        "tasks": str(tasks_dir),
        "arms": [
            {"name": "claude", "backend": "claude", "model": "opus-5.5"},
            {"name": "codex", "backend": "codex", "model": "gpt-6-astra"},
        ],
    }
    cfg.update(overrides)
    return cfg


def write_cfg(base: Path, cfg) -> Path:
    path = base / "tournament.json"
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


GOLDEN_CATALOG = {"t1": {"suites": ["golden"]}, "t2": {"suites": ["golden"]}}


# ---------------------------------------------------------------------------
# 配置校验（fail-closed，exit 2）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("desc,mutate", [
    ("arms_lt_2", lambda c: c.update(arms=[c["arms"][0]])),
    ("dup_arm_name", lambda c: c["arms"][1].update(name=c["arms"][0]["name"])),
    ("missing_backend", lambda c: c["arms"][1].pop("backend")),
    ("missing_model", lambda c: c["arms"][0].pop("model")),
    ("repeat_zero", lambda c: c.update(repeat=0)),
    ("missing_name", lambda c: c.pop("name")),
])
def test_config_validation_fail_closed(tmp_path, desc, mutate):
    cfg = base_cfg(make_tasks_dir(tmp_path, ["t1", "t2"], GOLDEN_CATALOG))
    mutate(cfg)
    cfg_path = write_cfg(tmp_path, cfg)
    rc = tool.main(["run", "--config", str(cfg_path), "--outdir", str(tmp_path / "out")])
    assert rc != 0, f"{desc} 应非 0 退出"


def test_run_rejects_missing_tasks_dir(tmp_path):
    cfg = base_cfg(tmp_path / "nope")
    cfg_path = write_cfg(tmp_path, cfg)
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(tmp_path / "out")]) == 2


def test_run_rejects_empty_suite_match(tmp_path, capsys):
    tasks = make_tasks_dir(tmp_path, ["t1", "t2"], GOLDEN_CATALOG)
    cfg_path = write_cfg(tmp_path, base_cfg(tasks, suite="smoke"))
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(tmp_path / "out")]) == 2
    assert "任务集为空" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# bench 命令构造 + 快照写入
# ---------------------------------------------------------------------------

def test_build_bench_command_flags():
    cfg = {"repeat": 2, "bench_parallel": 3, "source_batch_prefix": "wt",
           "suite": "decision", "with_delivery": True}
    arm = {"name": "codex", "backend": "codex", "model": "gpt-6"}
    cmd = tool.build_bench_command(cfg, arm, Path("/tmp/out.jsonl"), Path("/tmp/tasks"))
    assert cmd[0] == sys.executable
    assert cmd[1:5] == ["-m", "agent_go", "eval", "bench"]
    for flag, value in [("--tasks", "/tmp/tasks"), ("--candidate-models", "gpt-6"),
                        ("--repeat", "2"), ("--bench-parallel", "3"),
                        ("--output", "/tmp/out.jsonl"), ("--source-batch", "wt-codex"),
                        ("--worker-backend", "codex"), ("--suite", "decision")]:
        assert cmd[cmd.index(flag) + 1] == value
    assert "--yes" in cmd and "--with-delivery" in cmd


def test_run_writes_snapshot_and_results(tmp_path, monkeypatch, capsys):
    tasks = make_tasks_dir(tmp_path, ["t1", "t2"], GOLDEN_CATALOG)
    out = tmp_path / "out"
    cfg_path = write_cfg(tmp_path, base_cfg(tasks))
    fake = FakeBench()
    monkeypatch.setattr(tool.subprocess, "run", fake)

    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 0

    # 臂间串行：2 臂各一次子进程调用，命令逐臂带 --worker-backend/--source-batch
    assert len(fake.calls) == 2
    first, second = fake.calls
    assert first[first.index("--worker-backend") + 1] == "claude"
    assert first[first.index("--source-batch") + 1] == "workerT-claude"
    assert str(tasks) in first
    assert second[second.index("--worker-backend") + 1] == "codex"
    assert "--suite" in first and first[first.index("--suite") + 1] == "golden"
    assert "--with-delivery" not in first and "--yes" in first

    snap_path = out / "workerT-mini-snapshot.json"
    assert snap_path.is_file()
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert len(snap["fingerprint"]) == 64
    assert snap["task_files"] == ["01-t1.yaml", "02-t2.yaml"]
    assert len(snap["arms"]) == 2
    for arm in snap["arms"]:
        assert arm["done"] is True and arm["records"] == 2
        assert arm["output_file"].startswith(f"results_workerT_{arm['name']}-")
        assert arm["output_file"].endswith(".jsonl")
        assert (out / arm["output_file"]).is_file()
    # 进度行：臂名 / 命令 / 退出码 / 耗时
    progress = capsys.readouterr().out
    assert "臂 claude 开始" in progress and "退出码 0" in progress and "耗时" in progress


# ---------------------------------------------------------------------------
# 幂等 / 臂级跳过
# ---------------------------------------------------------------------------

def test_run_skips_completed_arms(tmp_path, monkeypatch, capsys):
    tasks = make_tasks_dir(tmp_path, ["t1", "t2"], GOLDEN_CATALOG)
    out = tmp_path / "out"
    cfg = base_cfg(tasks)
    cfg_path = write_cfg(tmp_path, cfg)
    fake1 = FakeBench()
    monkeypatch.setattr(tool.subprocess, "run", fake1)
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 0

    fake2 = FakeBench()
    monkeypatch.setattr(tool.subprocess, "run", fake2)
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 0
    assert fake2.calls == [], "已完成臂应被跳过，不再起 bench 子进程"
    assert "跳过" in capsys.readouterr().out

    # backend/model 变化的臂即使 done 也要重跑（结果口径变了不能复用）
    cfg["arms"][1]["model"] = "gpt-6-b"
    cfg_path = write_cfg(tmp_path, cfg)
    fake3 = FakeBench()
    monkeypatch.setattr(tool.subprocess, "run", fake3)
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 0
    assert len(fake3.calls) == 1
    assert fake3.calls[0][fake3.calls[0].index("--candidate-models") + 1] == "gpt-6-b"


# ---------------------------------------------------------------------------
# 指纹漂移（run 与 report 双向拒绝）
# ---------------------------------------------------------------------------

def test_run_rejects_fingerprint_drift(tmp_path, monkeypatch, capsys):
    tasks = make_tasks_dir(tmp_path, ["t1", "t2"])  # suite 空 = 全部 canonical 任务
    out = tmp_path / "out"
    cfg_path = write_cfg(tmp_path, base_cfg(tasks, suite=""))
    monkeypatch.setattr(tool.subprocess, "run", FakeBench())
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 0

    (tasks / "tasks" / "03-t3.yaml").write_text("id: t3\n", encoding="utf-8")
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 2
    assert "漂移" in capsys.readouterr().err


def test_report_rejects_fingerprint_drift(tmp_path, monkeypatch, capsys):
    tasks = make_tasks_dir(tmp_path, ["t1", "t2"])
    out = tmp_path / "out"
    cfg_path = write_cfg(tmp_path, base_cfg(tasks, suite=""))
    monkeypatch.setattr(tool.subprocess, "run", FakeBench())
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 0

    (tasks / "tasks" / "03-t3.yaml").write_text("id: t3\n", encoding="utf-8")
    assert tool.main(["report", "--name", "mini", "--outdir", str(out)]) == 1
    combined = capsys.readouterr()
    assert "指纹不一致" in combined.out + combined.err


# ---------------------------------------------------------------------------
# report：臂间一致性拒绝（任务集合 / suite 口径）
# ---------------------------------------------------------------------------

def _run_once(tmp_path, monkeypatch):
    tasks = make_tasks_dir(tmp_path, ["t1", "t2"], GOLDEN_CATALOG)
    out = tmp_path / "out"
    cfg_path = write_cfg(tmp_path, base_cfg(tasks))
    monkeypatch.setattr(tool.subprocess, "run", FakeBench())
    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 0
    return out


def test_report_rejects_task_set_mismatch(tmp_path, monkeypatch, capsys):
    out = _run_once(tmp_path, monkeypatch)
    snap = json.loads((out / "workerT-mini-snapshot.json").read_text(encoding="utf-8"))
    codex_file = out / next(a["output_file"] for a in snap["arms"] if a["name"] == "codex")
    records = [json.loads(line) for line in codex_file.read_text(encoding="utf-8").splitlines() if line]
    records[0]["task_id"] = "tX"  # 臂间任务集合漂移
    codex_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    assert tool.main(["report", "--name", "mini", "--outdir", str(out)]) == 1
    combined = capsys.readouterr()
    assert "臂间任务集合不一致" in combined.out + combined.err


def test_report_rejects_suite_drift(tmp_path, monkeypatch, capsys):
    out = _run_once(tmp_path, monkeypatch)
    snap = json.loads((out / "workerT-mini-snapshot.json").read_text(encoding="utf-8"))
    claude_file = out / next(a["output_file"] for a in snap["arms"] if a["name"] == "claude")
    records = [json.loads(line) for line in claude_file.read_text(encoding="utf-8").splitlines() if line]
    records[0]["suite"] = "core"
    claude_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    assert tool.main(["report", "--name", "mini", "--outdir", str(out)]) == 1
    combined = capsys.readouterr()
    assert "suite" in combined.out + combined.err


def test_report_requires_snapshot(tmp_path, capsys):
    assert tool.main(["report", "--name", "ghost", "--outdir", str(tmp_path)]) == 1
    assert "快照不存在" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# report 指标（合成 fixture：每臂 4 条，accepted/failed/成本缺失混合）
# ---------------------------------------------------------------------------

def _metric_record(task_id, **over):
    # 最小基线：只含必填/常在字段；binary_pass/pass_rate/failed/total_subtasks/成本
    # 等可选字段按需补——armB 特意缺省以覆盖 "n/a"/"unknown" 口径
    rec = {"task_id": task_id, "repeat": 1, "suite": "golden", "model": "m",
           "source_batch": "wt-x", "accepted_delivery": False,
           "failure_class": None, "kill_reason": "none",
           "subprocess_exit": 0, "elapsed_sec": 1.0}
    rec.update(over)
    return rec


ARM_A = [
    _metric_record("t1", accepted_delivery=True, binary_pass=True, pass_rate=1.0,
                   failed=0, total_subtasks=1, total_cost_usd=0.010, dollar_per_pass=0.010),
    _metric_record("t2", binary_pass=False, pass_rate=0.0, failure_class="verification_fail",
                   failed=1, total_subtasks=2, total_cost_usd=0.020, subprocess_exit=1),
    _metric_record("t3", accepted_delivery=True, binary_pass=True, pass_rate=1.0,
                   failed=0, total_subtasks=1),  # 成本字段缺失
    _metric_record("t4", binary_pass=False, pass_rate=0.0, failure_class="timeout",
                   kill_reason="hard_timeout", failed=1, total_subtasks=1,
                   total_cost_usd=0.0, subprocess_exit=-9),
]

ARM_B = [  # 计费全缺（codex 未入 pricing.py 场景）且缺 binary/pass_rate/子任务字段
    _metric_record("t1", accepted_delivery=True),
    _metric_record("t2", accepted_delivery=True),
    _metric_record("t3", failure_class="infra"),
    _metric_record("t4", failure_class="infra"),
]


def test_report_metrics_and_declarations(tmp_path, capsys):
    out = tmp_path / "out"
    out.mkdir()
    for name, records in (("armA", ARM_A), ("armB", ARM_B)):
        (out / f"results_workerT_{name}-20261021.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    snapshot = {
        "schema": 1, "tournament": "metrics", "created_at": "t", "updated_at": "t",
        "suite": "golden", "repeat": 1, "bench_parallel": 1, "with_delivery": False,
        "source_batch_prefix": "wt",
        "tasks_dir": str(tmp_path / "nope"),  # 不在盘上 → 指纹复算跳过（仅 warn）
        "task_files": ["01-t1.yaml"], "fingerprint": "0" * 64,
        "arms": [
            {"name": "armA", "backend": "codex", "model": "gpt-6", "source_batch": "wt-armA",
             "output_file": "results_workerT_armA-20261021.jsonl", "done": True, "records": 4},
            {"name": "armB", "backend": "openhands", "model": "oh-m", "source_batch": "wt-armB",
             "output_file": "results_workerT_armB-20261021.jsonl", "done": True, "records": 4},
        ],
    }
    (out / "workerT-metrics-snapshot.json").write_text(
        json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

    assert tool.main(["report", "--name", "metrics", "--outdir", str(out)]) == 0
    stdout = capsys.readouterr().out

    # armA：AD/binary/pass_rate/子任务失败率/Cost/AD/$pass/超时率/failure_class 分布
    assert "50.0% (2/4)" in stdout          # AD 与 binary_pass
    assert "0.500" in stdout                # pass_rate 均值
    assert "2/5=40.0%" in stdout            # 子任务失败率 (0+1+0+1)/(1+2+1+1)
    assert "$0.0150" in stdout              # Cost/AD = (0.010+0.020+0.0)/2
    assert "$0.0100" in stdout              # $/pass 中位数（唯一非缺失值）
    assert "25.0% (1/4)" in stdout          # 超时率（exit=-9 / hard_timeout / timeout 类）
    assert "verification_fail:1" in stdout

    # armB：计费缺失 → unknown（缺失≠0）；无 binary/pass_rate/子任务字段 → n/a
    assert "unknown" in stdout
    assert "n/a" in stdout

    # 两条固定口径声明（Metric Freeze Gate / HI 恒为 0 留 S0 影子阶段 / 计费缺失 unknown）
    assert "Metric Freeze Gate" in stdout
    assert "臂间内部对比" in stdout
    assert "恒为 0" in stdout and "S0 影子阶段" in stdout

    reports = list(out.glob("report-worker-tournament-metrics-*.md"))
    assert len(reports) == 1
    text = reports[0].read_text(encoding="utf-8")
    assert "Metric Freeze Gate" in text and "恒为 0" in text and "S0 影子阶段" in text
    assert "unknown" in text and "$0.0150" in text and "50.0% (2/4)" in text


# ---------------------------------------------------------------------------
# dry_run 端到端（AC-006：mock bench 子进程，2 臂 × 2 任务 → run → report 全链）
# ---------------------------------------------------------------------------

def test_dry_run_end_to_end(tmp_path, monkeypatch, capsys):
    tasks = make_tasks_dir(tmp_path, ["t1", "t2"], GOLDEN_CATALOG)
    out = tmp_path / "out"
    cfg = base_cfg(tasks, name="dryrun")
    cfg_path = write_cfg(tmp_path, cfg)
    monkeypatch.setattr(tool.subprocess, "run", FakeBench())

    assert tool.main(["run", "--config", str(cfg_path), "--outdir", str(out)]) == 0
    capsys.readouterr()
    assert tool.main(["report", "--name", "dryrun", "--outdir", str(out)]) == 0

    snap = json.loads((out / "workerT-dryrun-snapshot.json").read_text(encoding="utf-8"))
    assert len(snap["arms"]) == 2
    for arm in snap["arms"]:
        path = out / arm["output_file"]
        assert path.is_file(), "各臂结果文件应齐全"
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
        assert len(records) == 2  # 2 任务 × repeat 1

    reports = list(out.glob("report-worker-tournament-dryrun-*.md"))
    assert len(reports) == 1
    stdout = capsys.readouterr().out
    assert "claude" in stdout and "codex" in stdout
    assert "Metric Freeze Gate" in stdout


class TestConfigFilePassthrough:
    def test_command_contains_config_file(self, tmp_path):
        cfg = base_cfg(tmp_path, config_file=str(tmp_path / "direct.json"))
        (tmp_path / "direct.json").write_text("{}", encoding="utf-8")
        cmd = tool.build_bench_command(cfg, cfg["arms"][0], tmp_path / "out.jsonl", tmp_path)
        assert "--config-file" in cmd
        assert cmd[cmd.index("--config-file") + 1] == str(tmp_path / "direct.json")

    def test_missing_config_file_rejected(self, tmp_path):
        cfg = base_cfg(tmp_path, config_file=str(tmp_path / "nope.json"))
        problems = tool.validate_config(cfg)
        assert any("config_file" in p for p in problems)
