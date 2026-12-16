# -*- coding: utf-8 -*-
"""共享活链加载器 helper。

从外部 provider 路径动态加载 Python 模块（活链契约测试共用）。
加载结果不注册进 sys.modules，避免模块名冲突导致的缓存污染。
"""
import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Optional, Union


def load_provider_module(
    provider_path: Union[str, Path], module_name: str
) -> Optional[ModuleType]:
    """动态加载 provider 模块；任何失败场景返回 None。

    - 文件不存在或不是文件 → None
    - spec / spec.loader 为 None（空文件或非法 Python 文件）→ None
    - 加载成功 → 返回模块对象（不注册进 sys.modules）
    """
    path = Path(provider_path)
    if not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(module_name, str(path))
    except Exception:
        return None
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:
        return None
    return module