"""持久副作用队列单测（agent_go/effects.py，P0/ADR-023）。

覆盖：默认关零行为、幂等 upsert（seq 保持 / generation+1）、成功出队、
失败指数退避与 dead 化、ordered 保序阻塞、无处理器 dead、notify 接线（开关两态）、
config.example.json 漂移。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import agent_go.effects as effects
import agent_go.notify as notify


@pytest.fixture
def fx(tmp_path: Path, monkeypatch):
    """隔离队列目录，并在用例结束后恢复全局 handler 注册（notify 在导入时注册）。"""
    monkeypatch.setattr(effects, "AGENT_GO_DIR", tmp_path)
    saved = dict(effects._handlers)
    effects._handlers.clear()
    yield tmp_path
    effects._handlers.clear()
    effects._handlers.update(saved)


def _cfg(**overrides) -> dict:
    base = {"enabled": True, "max_attempts": 3, "base_backoff_seconds": 2,
            "max_backoff_seconds": 60, "db_path": ""}
    base.update(overrides)
    return {"effects": base}


class TestConfig:
    def test_default_disabled(self):
        assert effects.enabled({"effects": {}}) is False
        assert effects.enabled({}) is False

    def test_invalid_values_fall_back(self):
        cfg = effects.config_section({"effects": {"enabled": 1, "max_attempts": 0,
                                                  "base_backoff_seconds": -1}})
        assert cfg["enabled"] is True
        assert cfg["max_attempts"] == effects.DEFAULT_MAX_ATTEMPTS
        assert cfg["base_backoff_seconds"] == effects.DEFAULT_BASE_BACKOFF_SECONDS

    def test_example_json_sync(self):
        example = json.loads(
            (Path(__file__).resolve().parent.parent / "config.example.json").read_text(
                encoding="utf-8"))
        section = example.get("effects")
        assert isinstance(section, dict), "config.example.json 缺 effects 段"
        from agent_go.config import DEFAULT_CONFIG
        for key, value in DEFAULT_CONFIG["effects"].items():
            assert section.get(key) == value, f"example.json 的 {key} 与 DEFAULT_CONFIG 漂移"


class TestQueue:
    def test_enqueue_and_drain_success(self, fx):
        effects.register("demo", lambda payload, cfg: None)
        effects.enqueue("demo", "k1", {"v": 1}, config=_cfg(), now=100.0)
        rows = effects.pending(config=_cfg())
        assert len(rows) == 1 and rows[0]["key"] == "k1" and rows[0]["attempts"] == 0
        stats = effects.drain(config=_cfg(), now=100.0)
        assert stats["succeeded"] == 1
        assert effects.pending(config=_cfg()) == []

    def test_upsert_keeps_seq_and_bumps_generation(self, fx):
        effects.enqueue("demo", "a", {"v": 1}, config=_cfg(), now=1.0)
        effects.enqueue("demo", "b", {"v": 2}, config=_cfg(), now=1.0)
        first = {r["key"]: r for r in effects.pending(config=_cfg())}
        effects.enqueue("demo", "a", {"v": 9}, config=_cfg(), now=2.0)
        second = {r["key"]: r for r in effects.pending(config=_cfg())}
        assert second["a"]["seq"] == first["a"]["seq"] < second["b"]["seq"]
        assert second["a"]["generation"] == 2

    def test_failure_backoff_then_dead(self, fx):
        calls = {"n": 0}

        def boom(payload, cfg):
            calls["n"] += 1
            raise RuntimeError("network down")

        effects.register("demo", boom, max_attempts=2, base_backoff_seconds=2)
        effects.enqueue("demo", "k", {"v": 1}, config=_cfg(), now=10.0)
        stats = effects.drain(config=_cfg(), now=10.0)
        assert stats["failed"] == 1 and stats["dead"] == 0
        row = effects.pending(config=_cfg())[0]
        assert row["attempts"] == 1 and abs(row["due"] - 12.0) < 0.01
        # 退避未到：不处理
        assert effects.drain(config=_cfg(), now=11.0)["processed"] == 0
        # 到点重试并达到 max_attempts → dead
        stats = effects.drain(config=_cfg(), now=12.0)
        assert stats["dead"] == 1
        dead = effects.pending(config=_cfg(), include_dead=True)
        assert dead and dead[0]["dead"] is True
        assert "network down" in dead[0]["last_error"]
        assert calls["n"] == 2

    def test_ordered_blocks_same_kind_only(self, fx):
        seen = []

        def fail_first(payload, cfg):
            seen.append(payload["n"])
            if payload["n"] == 1:
                raise RuntimeError("blocked")

        effects.register("ordered", fail_first, ordered=True, base_backoff_seconds=60)
        effects.register("other", lambda payload, cfg: seen.append("other"))
        effects.enqueue("ordered", "a", {"n": 1}, config=_cfg(), now=1.0)
        effects.enqueue("ordered", "b", {"n": 2}, config=_cfg(), now=1.0)
        effects.enqueue("other", "c", {}, config=_cfg(), now=1.0)
        stats = effects.drain(config=_cfg(), now=1.0)
        assert seen == [1, "other"]  # 同 kind 第二行被阻塞，其他 kind 照常
        assert stats["skipped"] == 1
        assert len([r for r in effects.pending(config=_cfg()) if r["kind"] == "ordered"]) == 2

    def test_missing_handler_marks_dead(self, fx):
        effects.enqueue("nobody", "k", {}, config=_cfg(), now=1.0)
        stats = effects.drain(config=_cfg(), now=1.0)
        assert stats["dead"] == 1
        row = effects.pending(config=_cfg(), include_dead=True)[0]
        assert "no handler" in row["last_error"]

    def test_queue_persists_across_calls(self, fx):
        effects.enqueue("demo", "k", {"v": 1}, config=_cfg(), now=1.0)
        # 模拟重启：新连接重新读同一文件
        assert effects.pending(config=_cfg())[0]["payload"] == '{"v": 1}'


class TestNotifyIntegration:
    def test_disabled_uses_inline_path(self, fx, monkeypatch):
        sent = []
        monkeypatch.setattr(notify, "_deliver_event",
                            lambda event, context, config: sent.append((event, context)))
        notify.notify_event("task_complete", {"task_id": "t1"}, {"effects": {"enabled": False}})
        assert sent == [("task_complete", {"task_id": "t1"})]
        assert effects.pending(config=_cfg()) == []

    def test_enabled_enqueues_then_delivers(self, fx, monkeypatch):
        sent = []
        monkeypatch.setattr(notify, "_deliver_event",
                            lambda event, context, config: sent.append((event, context)))
        cfg = _cfg()
        notify.notify_event("task_complete", {"task_id": "t1"}, cfg)
        assert sent == [("task_complete", {"task_id": "t1"})]
        assert effects.pending(config=cfg) == []  # 成功即出队

    def test_enqueue_failure_falls_back_inline(self, fx, monkeypatch):
        sent = []
        monkeypatch.setattr(notify, "_deliver_event",
                            lambda event, context, config: sent.append(event))
        monkeypatch.setattr(effects, "enqueue",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
        notify.notify_event("task_complete", {"task_id": "t1"}, _cfg())
        assert sent == ["task_complete"]


class TestRecover:
    def test_disabled_no_drain(self, fx, monkeypatch):
        effects.register("demo", lambda payload, cfg: None)
        effects.enqueue("demo", "k", {}, config=_cfg(), now=1.0)
        effects.recover({"effects": {"enabled": False}})
        assert len(effects.pending(config=_cfg())) == 1

    def test_enabled_drains(self, fx):
        effects.register("demo", lambda payload, cfg: None)
        effects.enqueue("demo", "k", {}, config=_cfg(), now=1.0)
        effects.recover(_cfg())
        assert effects.pending(config=_cfg()) == []
