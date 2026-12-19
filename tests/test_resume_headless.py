"""ISSUE-73① 回归测试：run 落盘的 headless/worker_backend 语义在 resume 中正确恢复。

覆盖三条回归：
1. pi headless 任务 run 后，不带旗标 resume → 恢复 headless=True 与 worker_backend=pi
   （不再静默回退交互 claude / 丢失 backend）；
2. 显式 --headless 的 resume 语义不变：旗标优先于 meta 记录与缺省；
3. 旧任务（meta 无 headless/worker_backend 记录）resume 行为与修复前现行逻辑一致
   （headless = auto_yes or "--headless" in sys.argv，backend 不注入）。

不真起 worker：_run_pipeline 被 mock，断言传入 pipeline 的 headless 与 config 解析结果。
"""
import json
import logging
import sys
from argparse import Namespace

import pytest

import agent_go.effects as effects_mod
import agent_go.orca_bridge as orca_mod
from agent_go import cli


def _quiet_logger(task_id):
    """静默 logger：resume 过程的 info 日志不刷屏测试输出。"""
    lg = logging.getLogger("agent_go.test.resume.%s" % task_id)
    lg.propagate = False
    if not lg.handlers:
        lg.addHandler(logging.NullHandler())
    return lg


def _make_task(agent_go_dir, task_id, extra_meta):
    """构造一个可恢复（interrupted）的任务目录与 meta.json。

    默认字段按旧式 meta（无 status_schema_version，task_status 原样读 raw）；
    extra_meta 用于注入 headless / worker_backend 等被测字段。
    """
    task_dir = agent_go_dir / task_id
    task_dir.mkdir(parents=True)
    meta = {
        "task_id": task_id,
        "status": "interrupted",
        "repo": str(agent_go_dir.parent / "repo"),
        "subtasks": [{"id": "s1", "title": "t", "difficulty": "medium"}],
        "results": [],
    }
    meta.update(extra_meta)
    (task_dir / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return task_dir


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    """隔离 AGENT_GO_DIR/config/logger/side-effect 模块，并捕获 _run_pipeline 入参。"""
    agent_go_dir = tmp_path / ".agent_go"
    agent_go_dir.mkdir()
    monkeypatch.setattr(cli, "AGENT_GO_DIR", agent_go_dir)
    # 每次调用返回全新 config：resume 会就地修改 config（注入 backend 等）
    monkeypatch.setattr(cli, "load_config", lambda: {"behavior": {}})
    monkeypatch.setattr(cli, "setup_logger",
                        lambda task_id, task_dir: _quiet_logger(task_id))
    monkeypatch.setattr(effects_mod, "recover", lambda *a, **kw: None)
    monkeypatch.setattr(orca_mod, "on_resume", lambda *a, **kw: None)

    captured = {}

    def fake_pipeline(confirmed, repo, task_dir, logger, config, headless, parallel,
                      issue_ref, meta, worktree_map, results_map, completed_ids,
                      remote_url="", preserve_worktrees=None, step_confirm=False):
        captured["headless"] = headless
        captured["config"] = config
        captured["meta"] = meta
        captured["remote_url"] = remote_url

    monkeypatch.setattr(cli, "_run_pipeline", fake_pipeline)
    return agent_go_dir, captured


def _resume(monkeypatch, task_id, flags=()):
    """args 模式调用 cmd_resume；sys.argv 按 flags 构造（旗标判定链实际读 sys.argv）。"""
    monkeypatch.setattr(sys, "argv", ["agent_go", "resume", task_id] + list(flags))
    args = Namespace(task_id=task_id, yes=False, parallel=1, remote="",
                     preserve_worktrees=None, no_preserve=False, budget=None,
                     max_cost=None, budget_mode=None, max_retries=None,
                     accept_tests=False, no_accept_tests=False,
                     no_verify_block=False, artifact_dir=None, step_confirm=False)
    cli.cmd_resume(args)


def test_resume_no_flags_restores_headless_and_backend(isolated_env, monkeypatch):
    """回归1：run 后不带旗标 resume → headless/worker_backend 从 meta 恢复。"""
    agent_go_dir, captured = isolated_env
    _make_task(agent_go_dir, "task-pi", {"headless": True, "worker_backend": "pi"})

    _resume(monkeypatch, "task-pi")

    # pipeline 收到的执行语义 = 原任务语义（pi headless 不再回退交互 claude）
    assert captured["headless"] is True
    assert captured["config"]["worker_backend"] == "pi"
    # resume 已把任务置回 running 并回写 meta（恢复记录仍在）
    meta_after = json.loads(
        (agent_go_dir / "task-pi" / "meta.json").read_text(encoding="utf-8"))
    assert meta_after["status"] == "running"
    assert meta_after["headless"] is True
    assert meta_after["worker_backend"] == "pi"


def test_resume_explicit_headless_flag_wins(isolated_env, monkeypatch):
    """回归2：显式 --headless 语义不变——旗标优先于 meta 记录/缺省。"""
    agent_go_dir, captured = isolated_env

    # 场景A：旧任务 meta 缺 headless 记录，显式 --headless → True（覆盖缺省）
    _make_task(agent_go_dir, "task-old-a", {"worker_backend": ""})
    _resume(monkeypatch, "task-old-a", flags=["--headless"])
    assert captured["headless"] is True
    # 空记录 = 原任务无显式声明，resume 不注入 backend（保持按当前 config 解析）
    assert "worker_backend" not in captured["config"]

    # 场景B：meta 记录 headless=False，显式旗标仍优先于 meta 记录
    _make_task(agent_go_dir, "task-old-b", {"headless": False})
    _resume(monkeypatch, "task-old-b", flags=["--headless"])
    assert captured["headless"] is True


def test_resume_legacy_meta_keeps_pre_fix_default(isolated_env, monkeypatch):
    """回归3：旧任务（无记录）resume 与修复前现行逻辑一致，backend 不注入。"""
    agent_go_dir, captured = isolated_env

    # 场景A：meta 无 headless/worker_backend 记录 → 现行缺省（旗标派生）生效
    _make_task(agent_go_dir, "task-legacy", {})
    _resume(monkeypatch, "task-legacy")
    assert captured["headless"] is False
    assert "worker_backend" not in captured["config"]

    # 场景B：worker_backend 为空记录（原任务无显式声明）→ 不注入，保持按 config 解析
    _make_task(agent_go_dir, "task-legacy2", {"worker_backend": ""})
    _resume(monkeypatch, "task-legacy2")
    assert captured["headless"] is False
    assert "worker_backend" not in captured["config"]
