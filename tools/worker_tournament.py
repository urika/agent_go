#!/usr/bin/env python3
"""Worker 锦标赛编排器与报告器（包外 dev 工具，stdlib only）。

spec：docs/tasks/task-worker-tournament-harness-20261021.md（REQ-003/004，AC-004/005/006）。
同一批任务、同一门禁下**串行**跑多个 worker backend 臂：逐臂以子进程调用既有
`agent_go eval bench` CLI（不 import agent_go 包、零 runtime 侵入），再对全部臂结果做
臂间内部对比报告。

backend 按次指定机制：eval bench 自带 `--worker-backend <name>` CLI flag
（agent_go/cli.py B3/B5：注入临时 config 的 worker_backend，留空=默认 claude/agent_loop
解析），本工具逐臂直传该 flag + `--candidate-models <model>`，无需临时 config 覆盖文件
或环境变量机制。

用法：
  python3 tools/worker_tournament.py run --config tournament.json [--outdir eval_suite]
  python3 tools/worker_tournament.py report --name <tournament> [--outdir eval_suite]

断点续跑粒度：**臂级**（非（臂,任务）级）。原因：bench 无按任务过滤的 CLI 入参（任务集只能
由 --tasks 目录 + --suite 套件整体选定），亦无内置断点续跑；故跳过条件为「快照中该臂
done=true 且 backend/model 与本次配置一致，且输出文件存在、行数 ≥ 完成时记录数、每行可
解析为含 task_id/repeat 的 JSON」。臂中途失败重跑时 bench 会向同一输出文件追加（可能产生
(task_id, repeat) 重复记录），report 侧按 (task_id, repeat) 去重取最后一条。快照指纹
（suite+repeat+任务集文件清单的 sha256）漂移时 run/report 均拒绝（fail-closed，§7 风险：
两臂任务集漂移）。

口径声明（同时写入每份报告，不得删改）：
  1) Metric Freeze Gate：仅做本次锦标赛臂间内部对比，禁止与任何历史基线批次或外部榜单混比；
  2) HI（人工介入）在 bench 口径下恒为 0，真实 HI 数据留 S0 影子阶段采集，不虚构；
  3) 计费字段缺失的指标一律标 unknown，不计为 0。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2

ROOT = Path(__file__).resolve().parent.parent

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

COLUMNS: Tuple[str, ...] = ("arm", "backend", "model", "n", "AD", "binary_pass", "pass_rate",
                            "subtask_fail", "Cost/AD", "$/pass", "timeout_rate", "failure_class")

DECLARATIONS: Tuple[str, ...] = (
    "1) Metric Freeze Gate：本报告仅做本次锦标赛臂间内部对比，禁止与任何历史基线批次或外部榜单分数混比。",
    "2) HI（人工介入）在 bench 口径下恒为 0；真实 HI 数据留 S0 影子阶段采集，本报告不含、不虚构 HI 读数。",
    "3) 计费字段缺失的指标一律标注 unknown，不计为 0（缺失≠免费）。",
)


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def resolve_repo_path(raw: str) -> Path:
    """相对路径按仓库根（tools/..）解析，与 bench 的 workspace 解析口径一致。"""
    path = Path(raw).expanduser()
    return path if path.is_absolute() else ROOT / path


# ---------------------------------------------------------------------------
# 配置校验（fail-closed）
# ---------------------------------------------------------------------------

def validate_config(cfg: Any) -> List[str]:
    problems: List[str] = []
    if not isinstance(cfg, dict):
        return ["配置必须是 JSON 对象"]
    for key in ("name", "suite", "repeat", "source_batch_prefix", "arms"):
        if key not in cfg:
            problems.append(f"缺少必填键 {key}")
    if problems:
        return problems
    name = cfg["name"]
    if not isinstance(name, str) or not name or not NAME_RE.match(name):
        problems.append("name 必须为非空字符串且仅含 [A-Za-z0-9._-]（用于文件名）")
    if not isinstance(cfg["suite"], str):
        problems.append("suite 必须为字符串（空串=全部 canonical 任务；合法值见 cli.py eval --suite）")
    repeat = cfg["repeat"]
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 1:
        problems.append("repeat 必须为 ≥1 的整数")
    cf = cfg.get("config_file")
    if cf is not None and (not isinstance(cf, str) or not Path(cf).expanduser().is_file()):
        problems.append(f"config_file 不存在：{cf!r}")
    parallel = cfg.get("bench_parallel", 2)
    if isinstance(parallel, bool) or not isinstance(parallel, int) or parallel < 1:
        problems.append("bench_parallel 必须为 ≥1 的整数")
    if not isinstance(cfg.get("with_delivery", False), bool):
        problems.append("with_delivery 必须为布尔值")
    prefix = cfg["source_batch_prefix"]
    if not isinstance(prefix, str) or not prefix.strip():
        problems.append("source_batch_prefix 必须为非空字符串")
    arms = cfg["arms"]
    if not isinstance(arms, list) or len(arms) < 2:
        problems.append("arms 必须为列表且臂数 ≥2（锦标赛至少两臂对比）")
        return problems
    seen: Set[str] = set()
    for idx, arm in enumerate(arms):
        if not isinstance(arm, dict):
            problems.append(f"arms[{idx}] 必须为对象")
            continue
        for key in ("name", "backend", "model"):
            value = arm.get(key)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"arms[{idx}].{key} 必须为非空字符串")
        arm_name = arm.get("name")
        if isinstance(arm_name, str) and arm_name:
            if not NAME_RE.match(arm_name):
                problems.append(f"arms[{idx}].name={arm_name!r} 含文件名不安全字符（仅 [A-Za-z0-9._-]）")
            if arm_name in seen:
                problems.append(f"臂名重复：{arm_name}")
            seen.add(arm_name)
    return problems


# ---------------------------------------------------------------------------
# 一致性快照（指纹 = suite + repeat + 任务集文件清单）
# ---------------------------------------------------------------------------

def task_file_identity(tasks_dir: Path, suite: str) -> List[str]:
    """任务集标识：tasks/*.yaml 文件名清单（排序）。suite 非空时按 task_catalog.json 的
    suites 过滤（与 bench 的套件筛选同源；bench 另有按 YAML id 的兜底分支，本工具无
    pyyaml 依赖、不解析 YAML，属文档化近似——指纹只用于漂移检测，不决定执行集）。"""
    files = sorted(p.name for p in tasks_dir.glob("tasks/*.yaml"))
    if not suite:
        return files
    catalog: Dict[str, Any] = {}
    catalog_path = tasks_dir / "task_catalog.json"
    if catalog_path.is_file():
        try:
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            catalog = {}
    kept: List[str] = []
    for fname in files:
        stem = fname[: -len(".yaml")]
        key = stem.split("-", 1)[-1]
        suites = (catalog.get(key) or {}).get("suites") or []
        if suite in suites:
            kept.append(fname)
    return kept


def compute_fingerprint(suite: str, repeat: int, task_files: Sequence[str]) -> str:
    payload = {"suite": suite or "canonical", "repeat": repeat, "task_files": list(task_files)}
    return sha256_text(canonical_json(payload))


def scan_output_file(path: Path) -> Tuple[int, bool]:
    """返回（记录行数, 全部行可解析为含 task_id/repeat 的 JSON）。空文件视为不完整。"""
    if not path.is_file():
        return 0, False
    count = 0
    ok = True
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        count += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            ok = False
            continue
        if not isinstance(rec, dict) or "task_id" not in rec or "repeat" not in rec:
            ok = False
    return count, ok


def unique_output_path(outdir: Path, base: str) -> Path:
    """无快照引用时若同名文件已存在（孤儿文件），换名避免与历史批次混写一个文件。"""
    candidate = outdir / base
    if not candidate.exists():
        return candidate
    stem = base[: -len(".jsonl")]
    n = 2
    while True:
        candidate = outdir / f"{stem}-r{n}.jsonl"
        if not candidate.exists():
            return candidate
        n += 1


# ---------------------------------------------------------------------------
# run：串行逐臂调用 agent_go eval bench CLI
# ---------------------------------------------------------------------------

def build_bench_command(cfg: Dict[str, Any], arm: Dict[str, Any],
                        output_path: Path, tasks_dir: Path) -> List[str]:
    cmd: List[str] = [
        sys.executable, "-m", "agent_go", "eval", "bench",
        "--tasks", str(tasks_dir),
        "--candidate-models", arm["model"],
        "--repeat", str(cfg["repeat"]),
        "--bench-parallel", str(int(cfg.get("bench_parallel", 2))),
        "--output", str(output_path),
        "--source-batch", f"{cfg['source_batch_prefix']}-{arm['name']}",
        # backend 按次指定：eval bench 原生 CLI flag（cli.py B3/B5），非 config 覆盖
        "--worker-backend", arm["backend"],
        "--yes",
    ]
    if cfg.get("suite"):
        cmd += ["--suite", str(cfg["suite"])]
    if cfg.get("with_delivery"):
        cmd.append("--with-delivery")
    # 按次 config 覆盖（典型用法：清空 plan_api.worker_base_url/worker_backends，
    # 防 agent_go 把非 claude 模型判本地并注入代理 URL——见 spec §8 重跑记录）
    if cfg.get("config_file"):
        cmd += ["--config-file", str(cfg["config_file"])]
    return cmd


def cmd_run(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).expanduser()
    if not cfg_path.is_file():
        print(f"[run] 配置文件不存在：{cfg_path}", file=sys.stderr)
        return EXIT_USAGE
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[run] 配置解析失败：{exc}", file=sys.stderr)
        return EXIT_USAGE
    problems = validate_config(cfg)
    if problems:
        for problem in problems:
            print(f"[run][配置无效] {problem}", file=sys.stderr)
        return EXIT_USAGE

    outdir = resolve_repo_path(args.outdir)
    tasks_dir = resolve_repo_path(str(cfg.get("tasks", "eval_suite")))
    suite = cfg["suite"]
    repeat = cfg["repeat"]
    if not tasks_dir.is_dir():
        print(f"[run] 任务集目录不存在：{tasks_dir}（配置 tasks 字段或默认 eval_suite/）", file=sys.stderr)
        return EXIT_USAGE
    task_files = task_file_identity(tasks_dir, suite)
    if not task_files:
        print(f"[run] 任务集为空：suite={suite!r} 在 {tasks_dir}/tasks 下无匹配 *.yaml", file=sys.stderr)
        return EXIT_USAGE
    fingerprint = compute_fingerprint(suite, repeat, task_files)

    snap_path = outdir / f"workerT-{cfg['name']}-snapshot.json"
    outdir.mkdir(parents=True, exist_ok=True)
    prev: Optional[Dict[str, Any]] = None
    if snap_path.is_file():
        try:
            prev = json.loads(snap_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[run] 快照解析失败（确认废弃请手动删除后重跑）：{exc}", file=sys.stderr)
            return EXIT_USAGE
        if not isinstance(prev, dict):
            prev = None
    if prev and prev.get("fingerprint") != fingerprint:
        print(f"[run] 任务集口径漂移：快照指纹 {prev.get('fingerprint')} ≠ 本次 {fingerprint}——"
              f"拒绝续跑（历史臂结果与新任务集不可混比；请更换 name 或删除旧快照重开一轮）",
              file=sys.stderr)
        return EXIT_USAGE

    date = time.strftime("%Y%m%d")
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    prev_arms = {a.get("name"): a for a in (prev or {}).get("arms", []) if isinstance(a, dict)}
    arm_entries: List[Dict[str, Any]] = []
    all_done = True
    for arm in cfg["arms"]:
        name, backend, model = arm["name"], arm["backend"], arm["model"]
        source_batch = f"{cfg['source_batch_prefix']}-{name}"
        prev_entry = prev_arms.get(name) or {}
        # 臂级断点续跑（粒度说明见模块 docstring）：仅当快照标记完成、backend/model 未变、
        # 且输出文件行数 ≥ 完成时记录数且结构校验通过时跳过
        if (prev_entry.get("done") and prev_entry.get("backend") == backend
                and prev_entry.get("model") == model):
            path = outdir / str(prev_entry["output_file"])
            expected = int(prev_entry.get("records") or 0)
            count, ok = scan_output_file(path)
            if count >= max(expected, 1) and ok:
                print(f"[run] 臂 {name} 已完成（快照 done，输出 {count} ≥ {expected} 条，结构校验通过）→ 跳过")
                entry = dict(prev_entry)
                entry.update({"name": name, "backend": backend, "model": model,
                              "source_batch": source_batch})
                arm_entries.append(entry)
                continue
        output_file = prev_entry.get("output_file")
        out_path = outdir / str(output_file) if output_file else unique_output_path(
            outdir, f"results_workerT_{name}-{date}.jsonl")
        cmd = build_bench_command(cfg, arm, out_path, tasks_dir)
        print(f"[run] 臂 {name} 开始：{' '.join(cmd)}")
        started = time.time()
        proc = subprocess.run(cmd, cwd=str(ROOT))
        elapsed = time.time() - started
        count, ok = scan_output_file(out_path)
        done = proc.returncode == EXIT_OK and count >= 1 and ok
        if not done:
            all_done = False
        print(f"[run] 臂 {name} 结束：退出码 {proc.returncode}，耗时 {elapsed:.1f}s，"
              f"记录 {count} 条（{'完成' if done else '未完成——重跑本命令可续（臂级跳过）'}）")
        arm_entries.append({
            "name": name, "backend": backend, "model": model,
            "source_batch": source_batch,
            "output_file": out_path.name,
            "done": done, "records": count,
            "exit_code": proc.returncode,
            "completed_at": now if done else "",
        })

    snapshot = {
        "schema": 1,
        "tournament": cfg["name"],
        "created_at": (prev or {}).get("created_at", now),
        "updated_at": now,
        "suite": suite,
        "repeat": repeat,
        "bench_parallel": int(cfg.get("bench_parallel", 2)),
        "with_delivery": bool(cfg.get("with_delivery", False)),
        "source_batch_prefix": cfg["source_batch_prefix"],
        "tasks_dir": str(tasks_dir),
        "task_files": task_files,
        "fingerprint": fingerprint,
        "arms": arm_entries,
    }
    snap_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[run] 快照已写：{snap_path}")
    if not all_done:
        print("[run] 存在未完成臂——report 将因臂间任务集不一致而拒绝；重跑本命令可续", file=sys.stderr)
        return EXIT_FAIL
    print(f"[run] 全部 {len(arm_entries)} 臂完成；出报告："
          f"python3 tools/worker_tournament.py report --name {cfg['name']} --outdir {args.outdir}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# report：臂间一致性校验 + 指标表
# ---------------------------------------------------------------------------

def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if isinstance(rec, dict):
            records.append(rec)
    return records


def dedupe_records(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按 (task_id, repeat) 去重取最后一条（断点重跑时 bench 向同一文件追加）。"""
    by_key: Dict[Tuple[Any, Any], Dict[str, Any]] = {}
    for rec in records:
        by_key[(rec.get("task_id"), rec.get("repeat"))] = rec
    return list(by_key.values())


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _fmt_pct(numerator: int, denominator: int) -> str:
    return f"{100.0 * numerator / denominator:.1f}% ({numerator}/{denominator})"


def is_timeout_record(rec: Dict[str, Any]) -> bool:
    """超时信号：subprocess_exit<0（被杀），或 kill_reason/failure_class 含 timeout 子串。"""
    exit_code = _int(rec.get("subprocess_exit"))
    if exit_code is not None and exit_code < 0:
        return True
    for key in ("kill_reason", "failure_class"):
        value = rec.get(key)
        if isinstance(value, str) and "timeout" in value.lower():
            return True
    return False


def compute_arm_metrics(arm: Dict[str, Any], records: List[Dict[str, Any]]) -> Dict[str, str]:
    n = len(records)
    accepted = sum(1 for r in records if r.get("accepted_delivery"))
    binary_values = [r["binary_pass"] for r in records if isinstance(r.get("binary_pass"), bool)]
    pass_values = [_num(r.get("pass_rate")) for r in records]
    pass_values = [v for v in pass_values if v is not None]
    failed_values = [_int(r.get("failed")) for r in records]
    failed_sum = sum(v for v in failed_values if v is not None)
    sub_values = [_int(r.get("total_subtasks")) for r in records]
    sub_sum = sum(v for v in sub_values if v is not None)
    cost_values = [_num(r.get("total_cost_usd")) for r in records]
    cost_values = [v for v in cost_values if v is not None]
    dpp_values = [_num(r.get("dollar_per_pass")) for r in records]
    dpp_values = [v for v in dpp_values if v is not None]
    timeouts = sum(1 for r in records if is_timeout_record(r))

    if any("failure_class" in r for r in records):
        counts: Dict[str, int] = {}
        for rec in records:
            key = "null" if rec.get("failure_class") is None else str(rec.get("failure_class"))
            counts[key] = counts.get(key, 0) + 1
        failure_classes = ", ".join(f"{k}:{v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    else:
        failure_classes = "n/a"

    return {
        "arm": str(arm.get("name", "")),
        "backend": str(arm.get("backend", "")),
        "model": str(arm.get("model", "")),
        "n": str(n),
        # AD = Accepted Delivery Rate（bench 口径主判据）
        "AD": _fmt_pct(accepted, n),
        "binary_pass": _fmt_pct(sum(1 for v in binary_values if v), len(binary_values)) if binary_values else "n/a",
        "pass_rate": f"{sum(pass_values) / len(pass_values):.3f}" if pass_values else "n/a",
        "subtask_fail": f"{failed_sum}/{sub_sum}={100.0 * failed_sum / sub_sum:.1f}%" if sub_sum else "n/a",
        # 计费缺失 → unknown（缺失≠0）：accepted=0 或全部记录无 total_cost_usd → unknown
        "Cost/AD": "unknown" if (accepted == 0 or not cost_values) else f"${sum(cost_values) / accepted:.4f}",
        "$/pass": f"${statistics.median(dpp_values):.4f}" if dpp_values else "unknown",
        "timeout_rate": _fmt_pct(timeouts, n),
        "failure_class": failure_classes,
    }


def render_text_table(columns: Sequence[str], rows: Sequence[Dict[str, str]]) -> str:
    widths = [len(c) for c in columns]
    for row in rows:
        for i, col in enumerate(columns):
            widths[i] = max(widths[i], len(row[col]))

    def fmt(cells: Sequence[str]) -> str:
        return " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells))

    lines = [fmt(columns), "-+-".join("-" * w for w in widths)]
    lines.extend(fmt([row[col] for col in columns]) for row in rows)
    return "\n".join(lines)


def render_markdown_table(columns: Sequence[str], rows: Sequence[Dict[str, str]]) -> str:
    lines = ["| " + " | ".join(columns) + " |", "|" + "|".join("---" for _ in columns) + "|"]
    lines.extend("| " + " | ".join(row[col] for col in columns) + " |" for row in rows)
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    outdir = resolve_repo_path(args.outdir)
    snap_path = outdir / f"workerT-{args.name}-snapshot.json"
    if not snap_path.is_file():
        print(f"[report] 快照不存在：{snap_path}（先 run）", file=sys.stderr)
        return EXIT_FAIL
    try:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[report] 快照解析失败：{exc}", file=sys.stderr)
        return EXIT_FAIL
    arms = [a for a in snap.get("arms", []) if isinstance(a, dict)]
    if len(arms) < 2:
        print(f"[report] 快照臂数 {len(arms)} < 2，无法对比", file=sys.stderr)
        return EXIT_FAIL

    # 指纹门：tasks_dir 仍在盘上时复算指纹，漂移即拒绝（§7：任务集/fixture 漂移不可混比）
    tasks_dir = Path(str(snap.get("tasks_dir") or ""))
    if tasks_dir.is_dir():
        suite = str(snap.get("suite") or "")
        current = task_file_identity(tasks_dir, suite)
        current_fp = compute_fingerprint(suite, int(snap.get("repeat") or 0), current)
        if current_fp != snap.get("fingerprint"):
            print(f"[report] 快照指纹不一致：当前任务集指纹 {current_fp} ≠ 快照 {snap.get('fingerprint')}"
                  f"——任务集在 run 之后发生漂移，拒绝出报告")
            print(f"  快照任务文件：{snap.get('task_files')}")
            print(f"  当前任务文件：{current}")
            return EXIT_FAIL
    else:
        print(f"[report][warn] 快照 tasks_dir 不存在（{tasks_dir}），跳过指纹复算")

    records_by_arm: Dict[str, List[Dict[str, Any]]] = {}
    for arm in arms:
        path = outdir / str(arm.get("output_file") or "")
        if not path.is_file():
            print(f"[report] 臂 {arm.get('name')} 结果文件缺失：{path}", file=sys.stderr)
            return EXIT_FAIL
        try:
            raw = load_jsonl(path)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[report] 臂 {arm.get('name')} 结果文件损坏：{exc}", file=sys.stderr)
            return EXIT_FAIL
        records_by_arm[str(arm.get("name"))] = dedupe_records(raw)

    # 口径 spot check：记录 suite/repeat 不得超出快照口径
    expected_suite = str(snap.get("suite") or "") or "canonical"
    max_repeat = int(snap.get("repeat") or 0)
    for arm_name, recs in records_by_arm.items():
        for rec in recs:
            rec_suite = rec.get("suite")
            if isinstance(rec_suite, str) and rec_suite != expected_suite:
                print(f"[report] 臂 {arm_name} 记录 suite={rec_suite!r} ≠ 快照口径 {expected_suite!r} → 拒绝",
                      file=sys.stderr)
                return EXIT_FAIL
            rec_repeat = _int(rec.get("repeat"))
            if rec_repeat is not None and not (1 <= rec_repeat <= max_repeat):
                print(f"[report] 臂 {arm_name} 记录 repeat={rec.get('repeat')} 超出快照 repeat={max_repeat} → 拒绝",
                      file=sys.stderr)
                return EXIT_FAIL

    # 臂间任务集合一致性：各臂 (task_id, repeat) 键集必须完全一致
    arm_keys: Dict[str, Set[Tuple[Any, Any]]] = {}
    union_keys: Set[Tuple[Any, Any]] = set()
    for arm_name, recs in records_by_arm.items():
        keys = {(r.get("task_id"), r.get("repeat")) for r in recs}
        arm_keys[arm_name] = keys
        union_keys |= keys
    if not union_keys:
        print("[report] 各臂记录均为空，拒绝出报告", file=sys.stderr)
        return EXIT_FAIL
    if any(keys != union_keys for keys in arm_keys.values()):
        print("[report] 臂间任务集合不一致 → 拒绝出报告（差异如下）")
        for arm_name, keys in arm_keys.items():
            others: Set[Tuple[Any, Any]] = set()
            for other_name, other_keys in arm_keys.items():
                if other_name != arm_name:
                    others |= other_keys
            missing = sorted(str(k) for k in union_keys - keys)
            extra = sorted(str(k) for k in keys - others)
            print(f"  - {arm_name}: n={len(keys)}；缺 {missing}；独有 {extra}")
        return EXIT_FAIL

    rows = [compute_arm_metrics(arm, records_by_arm[str(arm.get("name"))]) for arm in arms]
    date = time.strftime("%Y%m%d")
    report_path = outdir / f"report-worker-tournament-{args.name}-{date}.md"
    arm_lines = "\n".join(
        f"- {a.get('name')}（backend={a.get('backend')}，model={a.get('model')}，"
        f"batch={a.get('source_batch')}）→ {a.get('output_file')}" for a in arms)
    markdown = "\n".join([
        f"# Worker 锦标赛报告：{args.name}",
        "",
        f"- 生成时间：{time.strftime('%Y-%m-%dT%H:%M:%S')}",
        f"- 口径：suite={snap.get('suite') or 'canonical'}；repeat={snap.get('repeat')}；"
        f"指纹 `{snap.get('fingerprint')}`",
        "- 数据：各臂结果按 (task_id, repeat) 去重取最后一条；臂间任务集合一致性校验通过",
        f"- 快照：{snap_path.name}",
        arm_lines,
        "",
        render_markdown_table(COLUMNS, rows),
        "",
        "## 口径声明（固定，不得删改）",
        "",
    ] + [f"> {d}" for d in DECLARATIONS]) + "\n"
    report_path.write_text(markdown, encoding="utf-8")

    print(f"[report] 臂间一致性校验通过（{len(arms)} 臂，共 {len(union_keys)} 个 (task_id, repeat) 键）")
    print(render_text_table(COLUMNS, rows))
    for decl in DECLARATIONS:
        print(f"[声明] {decl}")
    print(f"[report] 报告已写：{report_path}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Worker 锦标赛编排与报告（包外 dev 工具；臂间串行调用 agent_go eval bench CLI 子进程）")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="按锦标赛配置串行跑各臂（agent_go eval bench 子进程）")
    run_p.add_argument("--config", required=True, help="锦标赛配置 JSON 路径")
    run_p.add_argument("--outdir", default="eval_suite",
                       help="结果/快照输出目录（缺省 eval_suite；相对路径按仓库根解析）")
    rep_p = sub.add_parser("report", help="汇总各臂结果并出对比报告（臂间一致性校验）")
    rep_p.add_argument("--name", required=True, help="锦标赛名（= run 配置的 name）")
    rep_p.add_argument("--outdir", default="eval_suite", help="快照/结果所在目录")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return cmd_run(args)
    return cmd_report(args)


if __name__ == "__main__":
    sys.exit(main())
