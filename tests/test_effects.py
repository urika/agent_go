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


class TestHandlerConfig:
    """处理器拿到的必须是完整配置（2026-12-13 回归）。

    此前 drain 把归一化后的 effects 段传给处理器：开启队列后通知处理器读不到
    behavior／notify，通知只剩桌面通道——用户配的 webhook／command 不投，
    notify_on_complete=false 也不被尊重。内联路径是对的，所以只在开关打开时出错。
    """

    def test_handler_receives_full_config(self, fx):
        seen = []
        effects.register("probe", lambda payload, config: seen.append(config))
        config = {"effects": {"enabled": True}, "behavior": {"notify_on_complete": False},
                  "notify": {"channels": [{"type": "command", "command": "echo hi"}]}}
        effects.enqueue("probe", "k1", {}, config=config)
        effects.drain(config=config)
        assert seen == [config]

    def test_handler_gets_loaded_config_when_none_passed(self, fx, monkeypatch):
        loaded = {"effects": {"enabled": True}, "marker": "from-disk"}
        monkeypatch.setattr(effects, "load_config", lambda: loaded)
        seen = []
        effects.register("probe", lambda payload, config: seen.append(config))
        effects.enqueue("probe", "k1", {}, config=loaded)
        effects.drain()
        assert seen == [loaded]

    def test_queued_delivery_matches_inline(self, fx, monkeypatch):
        """同一份配置，经队列与内联投递到同样的通道。"""
        delivered = []
        monkeypatch.setattr(notify, "_send_command",
                            lambda payload, channel, timeout: delivered.append(channel["command"]))
        monkeypatch.setattr(notify, "_send_desktop",
                            lambda payload, timeout: delivered.append("desktop"))
        monkeypatch.setattr(notify, "_send_webhook",
                            lambda payload, channel, timeout, retry: delivered.append("webhook"))
        context = {"meta": {"task_id": "t1", "task": "x", "subtasks": []},
                   "results_map": {}, "task_dir": str(fx)}
        notify.notify_event("on_complete", context, {
            "effects": {"enabled": True}, "behavior": {"notify_on_complete": False},
            "notify": {"channels": [{"type": "command", "command": "echo via-queue"}]}})
        assert delivered == ["echo via-queue"]
        notify.notify_event("on_complete", context, {
            "effects": {"enabled": False}, "behavior": {"notify_on_complete": False},
            "notify": {"channels": [{"type": "command", "command": "echo inline"}]}})
        assert delivered == ["echo via-queue", "echo inline"]


class TestDiscard:
    def test_discard_retires_row_without_retry(self, fx):
        def handler(payload, config):
            raise effects.Discard("switch off")

        effects.register("probe", handler)
        config = _cfg(max_attempts=5)
        effects.enqueue("probe", "k", {}, config=config)
        stats = effects.drain(config=config)
        assert (stats["succeeded"], stats["dead"], stats["failed"]) == (0, 1, 1)
        rows = effects.pending(config=config, include_dead=True)
        assert len(rows) == 1 and rows[0]["dead"] is True
        assert "switch off" in rows[0]["last_error"]
        assert effects.drain(config=config)["processed"] == 0   # 不再重试

    def test_discard_revives_if_re_enqueued(self, fx):
        effects.register("probe", lambda payload, config: (_ for _ in ()).throw(effects.Discard("off")))
        config = _cfg()
        effects.enqueue("probe", "k", {}, config=config)
        effects.drain(config=config)
        effects.enqueue("probe", "k", {"again": True}, config=config)   # 开关重新打开后再次入队
        effects.register("probe", lambda payload, config: None)
        assert effects.drain(config=config)["succeeded"] == 1
        assert effects.pending(config=config, include_dead=True) == []


class TestLazyRegistration:
    def test_orca_rows_get_handler_without_prior_import(self, fx, monkeypatch):
        """Web 台与 `effects drain` 不 import notify：orca 行不能被当成「无处理器」标为 dead。"""
        from agent_go import orca_bridge
        seen = []
        monkeypatch.setattr(orca_bridge, "project_event",
                            lambda event, context, config, event_ts=None: seen.append(event))
        config = {"effects": {"enabled": True}, "orca": {"enabled": True}}
        effects._handlers.clear()
        effects.enqueue("orca", "t:plan:1", {"event": "on_gate", "context": {}}, config=config)
        stats = effects.drain(config=config)
        assert stats["dead"] == 0 and stats["succeeded"] == 1
        assert seen == ["on_gate"]
        assert "orca" in effects._handlers and "notify" in effects._handlers

    def test_leftover_orca_row_is_retired_when_disabled(self, fx):
        """出站开关关了：滞留的投影行标为 dead 留档，不重试，也不悄悄删掉（ADR-027 D9）。"""
        effects._handlers.clear()
        config = {"effects": {"enabled": True}}
        effects.enqueue("orca", "t:plan:1", {"event": "on_gate", "context": {}}, config=config)
        stats = effects.drain(config=config)
        assert stats["dead"] == 1 and stats["succeeded"] == 0
        rows = effects.pending(config=config, include_dead=True)
        assert len(rows) == 1 and rows[0]["dead"] is True
        assert "orca.enabled=false" in rows[0]["last_error"]
