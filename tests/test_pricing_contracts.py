"""定价契约守卫测试：冻结快照与 pricing.py 价目表同步。

- test_contract_in_sync: 实时导出快照与冻结契约比对（剔除 generated_at），
  改价未重新导出 → 红。
- test_contract_has_min_models: 冻结契约至少 10 个模型。
- test_bad_json_tolerated: 损坏 JSON / 坏价目条目容错，明确报错而非崩溃。
"""

import json

import pytest

from agent_go import pricing_contracts
from agent_go.pricing_contracts import CONTRACT_PATH, export_pricing_snapshot


def _load_frozen_snapshot(path=CONTRACT_PATH):
    """加载冻结契约；损坏 JSON 时抛出带文件名的明确错误。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"冻结契约文件损坏或不可读: {path} ({exc})") from exc


def _stable_view(snapshot):
    """剔除非稳定字段 generated_at，返回可确定性比对的部分。"""
    return {
        "version": snapshot.get("version"),
        "models": snapshot.get("models"),
        "excluded": snapshot.get("excluded"),
    }


def test_contract_in_sync():
    """实时导出快照与冻结契约一致（改价未重导出会失败）。"""
    frozen = _load_frozen_snapshot()
    live = export_pricing_snapshot()
    assert _stable_view(live) == _stable_view(frozen), (
        "pricing.py 价目表与冻结契约不一致：请运行 "
        "`python -m agent_go.pricing_contracts` 重新导出并提交 "
        "eval_suite/contracts/pricing-snapshot.json"
    )


def test_contract_has_min_models():
    """冻结契约至少包含 10 个模型。"""
    frozen = _load_frozen_snapshot()
    assert len(frozen["models"]) >= 10


def test_bad_json_tolerated(tmp_path):
    """损坏 JSON 给出明确错误；坏价目条目容错进 excluded 而非崩溃。"""
    bad_file = tmp_path / "broken-snapshot.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="损坏或不可读"):
        _load_frozen_snapshot(bad_file)

    # 导出路径对坏价目条目的容错：非 dict / 缺字段 → excluded，不抛异常
    original = pricing_contracts.MODEL_PRICES
    try:
        pricing_contracts.MODEL_PRICES = {
            "good": {"prompt": 3.0, "completion": 15.0},
            "not-a-dict": [1, 2],
            "missing-fields": {"prompt": None},
        }
        snap = export_pricing_snapshot()
    finally:
        pricing_contracts.MODEL_PRICES = original
    assert snap["models"] == {"good": {"input_per_mtok": 3.0, "output_per_mtok": 15.0}}
    excluded_names = {e["model"] for e in snap["excluded"]}
    assert excluded_names == {"not-a-dict", "missing-fields"}