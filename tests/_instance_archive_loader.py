# -*- coding: utf-8 -*-
"""共享 loader：加载提供侧 instance_archive.py（skip-if-missing）。

活链加载统一委托 tests._contract_loader.load_provider_module（共享 helper，
sub-sub-1）；本模块仅保留路径解析、进程内缓存与 None-skip 语义。

用法：
    from tests._instance_archive_loader import load_provider_module
    mod = load_provider_module()
    if mod is None:
        pytest.skip("instance_archive.py 不存在")

路径可通过环境变量 AGENT_GO_INSTANCE_ARCHIVE 或常量 DEFAULT_PATH 覆盖；
加载后的模块对象可被 monkeypatch（同一进程内缓存复用）。
"""
from __future__ import annotations

import os
from pathlib import Path

from tests._contract_loader import load_provider_module as _load_shared

ENV_VAR = "AGENT_GO_INSTANCE_ARCHIVE"
DEFAULT_PATH = Path.home() / "APP" / "swe-eval" / "scripts" / "instance_archive.py"
_MODULE_NAME = "instance_archive_under_test"
_CACHE: dict[str, object] = {}


def provider_path() -> Path:
    """返回提供侧脚本路径：环境变量优先，否则默认路径。"""
    override = os.environ.get(ENV_VAR)
    return Path(override) if override else DEFAULT_PATH


def load_provider_module(path: "Path | str | None" = None, reload: bool = False):
    """委托 tests._contract_loader.load_provider_module 加载提供侧模块。

    - path 为 None 时取 provider_path()。
    - 文件不存在（或加载失败）返回 None，由调用方 pytest.skip。
    - 默认缓存模块对象（同进程复用，便于 monkeypatch）；reload=True 强制重载。
    """
    p = Path(path) if path is not None else provider_path()
    key = str(p.resolve()) if p.exists() else str(p)
    if not reload and key in _CACHE:
        return _CACHE[key]
    mod = _load_shared(p, _MODULE_NAME)
    if mod is not None:
        _CACHE[key] = mod
    return mod


# ---- 冒烟自测：保证本文件被 pytest 直接运行时退出码为 0 ----


def test_missing_provider_returns_none(tmp_path, monkeypatch):
    """提供侧缺席 → 返回 None（skip-if-missing 语义不变）。"""
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "no_such_instance_archive.py"))
    assert load_provider_module() is None


def test_loads_real_provider_file(tmp_path):
    """真实存在文件 → 返回模块对象（委托共享 helper 加载）。"""
    src = tmp_path / "fake_provider.py"
    src.write_text("VALUE = 42\n", encoding="utf-8")
    mod = load_provider_module(src)
    assert mod is not None
    assert mod.VALUE == 42
