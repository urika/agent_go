"""退出码契约守卫测试（sub-3）。

断言冻结契约文件与 ``agent_go.exit_codes`` 常量保持同步：
常量改动后未重新导出落盘 → test_contract_in_sync 变红。
"""

import json
from pathlib import Path

import pytest

from agent_go.exit_code_contracts import export_exit_codes

CONTRACT_PATH = Path(__file__).resolve().parents[1] / "eval_suite" / "contracts" / "exit-codes.json"


@pytest.fixture(scope="module")
def frozen_contract():
    if not CONTRACT_PATH.exists():
        pytest.skip("契约文件未落盘（skip-if-missing 守卫）")
    with open(CONTRACT_PATH, encoding="utf-8") as f:
        return json.load(f)


def test_contract_in_sync(frozen_contract):
    """冻结 JSON 与 export_exit_codes() 输出逐一比对；常量改动未重导出时失败。"""
    exported = export_exit_codes()
    assert frozen_contract["version"] == exported["version"]
    frozen = frozen_contract["exit_codes"]
    live = exported["exit_codes"]
    assert len(frozen) == len(live), "契约条目数与常量不一致，需重新导出"
    frozen_by_name = {e["name"]: e for e in frozen}
    for entry in live:
        assert entry["name"] in frozen_by_name, f"契约缺少 {entry['name']}"
        assert frozen_by_name[entry["name"]] == entry, (
            f"{entry['name']} 与冻结契约不一致（常量已改？请重新导出落盘）"
        )


def test_values_non_negative(frozen_contract):
    """所有退出码 value 必须非负。"""
    for entry in frozen_contract["exit_codes"]:
        assert entry["value"] >= 0, f"{entry['name']} 的 value 为负数"


def test_bad_json_tolerant(tmp_path):
    """坏 JSON 走预期异常路径（json.JSONDecodeError），不触碰真实冻结文件。"""
    bad = tmp_path / "exit-codes.json"
    bad.write_text("{oops", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        with open(bad, encoding="utf-8") as f:
            json.load(f)