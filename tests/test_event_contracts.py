"""契约守卫测试：事件词汇契约（eval_suite/contracts/events-vocabulary.json）。

三类守卫：
① 契约文件与 export_event_vocabulary() 逐字段同步（词汇变更未重新导出 → 红）；
② load_event_contracts() 对坏 JSON / 缺失文件的容错（明确 ValueError 而非崩溃）；
③ 空词汇拒绝（load 校验与 export 场景均抛 ValueError）。

纯本地测试，无网络 / 异步 / 子进程依赖。
"""

import json
from pathlib import Path

import pytest

from agent_go import event_contracts
from agent_go.event_contracts import export_event_vocabulary, load_event_contracts

CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent
    / "eval_suite" / "contracts" / "events-vocabulary.json"
)


class TestContractInSync:
    """① 契约文件与事件词汇导出必须同步。"""

    def test_contract_in_sync_with_events(self):
        assert CONTRACT_PATH.is_file(), f"契约文件缺失，请先重新导出: {CONTRACT_PATH}"
        on_disk = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        exported = export_event_vocabulary()

        assert on_disk["version"] == exported["version"], (
            "契约版本与导出不一致，请重新导出: "
            f"落盘={on_disk['version']!r} 导出={exported['version']!r}"
        )
        disk_events = on_disk["events"]
        exp_events = exported["events"]
        assert len(disk_events) == len(exp_events), (
            f"事件数量不一致: 落盘={len(disk_events)} 导出={len(exp_events)}"
        )
        for i, (d, e) in enumerate(zip(disk_events, exp_events)):
            assert d["name"] == e["name"], (
                f"events[{i}].name 不一致: {d['name']!r} != {e['name']!r}"
            )
            assert d["description"] == e["description"], (
                f"events[{i}]({e['name']}).description 不一致，请重新导出契约"
            )

    def test_contract_vocabulary_non_empty_and_unique(self):
        exported = export_event_vocabulary()
        names = [e["name"] for e in exported["events"]]
        assert names, "导出词汇为空"
        assert len(names) == len(set(names)), f"事件名重复: {names}"


class TestBadJsonTolerated:
    """② 坏 JSON / 缺失文件：安全读取函数返回明确错误而非崩溃。"""

    def test_bad_json_tolerated(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{ this is not valid json !!!", encoding="utf-8")
        with pytest.raises(ValueError) as exc_info:
            load_event_contracts(bad)
        assert str(exc_info.value), "错误信息不应为空"

    def test_missing_file_tolerated(self, tmp_path):
        with pytest.raises(ValueError):
            load_event_contracts(tmp_path / "no-such-file.json")

    def test_valid_contract_loads(self):
        data = load_event_contracts(CONTRACT_PATH)
        assert data["version"] == event_contracts.CONTRACT_VERSION
        assert isinstance(data["events"], list) and data["events"]


class TestEmptyVocabularyRejected:
    """③ 空词汇必须被拒绝（load 校验与 export 两个场景）。"""

    def test_empty_events_in_file_rejected(self, tmp_path):
        empty = tmp_path / "empty.json"
        empty.write_text(json.dumps({"version": "1.0", "events": []}), encoding="utf-8")
        with pytest.raises(ValueError, match="empty|空"):
            load_event_contracts(empty)

    def test_missing_events_key_rejected(self, tmp_path):
        bad = tmp_path / "no-events.json"
        bad.write_text(json.dumps({"version": "1.0"}), encoding="utf-8")
        with pytest.raises(ValueError):
            load_event_contracts(bad)

    def test_empty_export_rejected(self, monkeypatch):
        monkeypatch.setattr(event_contracts, "_EVENT_VOCABULARY", [])
        with pytest.raises(ValueError):
            export_event_vocabulary()