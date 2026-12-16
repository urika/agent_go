# -*- coding: utf-8 -*-
"""tests/_contract_loader.py 的最小单测。"""
import sys
from pathlib import Path

from tests._contract_loader import load_provider_module


def test_load_existing_file(tmp_path):
    src = tmp_path / "fake_provider.py"
    src.write_text("VALUE = 42\n\n\ndef helper():\n    return VALUE\n", encoding="utf-8")
    module = load_provider_module(src, "fake_provider_under_test")
    assert module is not None
    assert module.VALUE == 42
    assert module.helper() == 42
    # 不注册进 sys.modules，避免缓存污染
    assert "fake_provider_under_test" not in sys.modules


def test_missing_file_returns_none(tmp_path):
    assert load_provider_module(tmp_path / "no_such_file.py", "m1") is None


def test_directory_path_returns_none(tmp_path):
    assert load_provider_module(tmp_path, "m2") is None


def test_invalid_python_file_returns_none(tmp_path):
    src = tmp_path / "broken.py"
    src.write_text("def broken(:\n    pass\n", encoding="utf-8")
    assert load_provider_module(src, "broken_mod") is None
    assert "broken_mod" not in sys.modules


def test_empty_file_loads(tmp_path):
    src = tmp_path / "empty.py"
    src.write_text("", encoding="utf-8")
    module = load_provider_module(src, "empty_mod")
    # 空文件 spec 可创建且 exec 成功，返回模块对象而非 None
    assert module is not None