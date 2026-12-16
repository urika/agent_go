# -*- coding: utf-8 -*-
"""closure/v1 闭环摘要 schema 校验核心（纯标准库，Python 3.9 兼容）。

约定：每单 dogfood 运行后落 `~/.agent_go/<task>/closure.json`（见 docs/roadmap.md）。
本模块提供三个公开函数：
  - load_closure(task_dir): 读取任务目录下 closure.json；不存在→None；解析失败→{'error': ...}；不抛异常。
  - validate_closure(data): 校验必填 goal(str)/commits(list)，可选字段出现时校验类型；
    返回 (is_valid, errors_list)；data 非 dict 时返回含 'not a dict' 的错误清单。
  - export_schema(): 返回可机读 schema 描述 dict（version/required/optional）。
统计口径（供 scan 使用）：合法数/损坏数（validate 失败）/缺失数（load 返回 None）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CLOSURE_VERSION = "closure/v1"
CLOSURE_FILENAME = "closure.json"

# 必填字段：键 → 类型名（用于错误信息与 schema 导出）
REQUIRED_FIELDS: Dict[str, str] = {
    "goal": "str",
    "commits": "list",
}

# 可选字段：出现时校验类型，未出现不报错
OPTIONAL_FIELDS: Dict[str, str] = {
    "schema": "str",
    "task_id": "str",
    "commit": "dict",
    "gates": "dict",
    "side_effects": "list",
    "root_cause": "str",
    "root_causes": "list",
    "unfinished": "list",
    "review_decision": "str",
    "recorded_at": "str",
}

_TYPE_MAP = {
    "str": str,
    "list": list,
    "dict": dict,
    "int": int,
    "float": float,
    "bool": bool,
}


def load_closure(task_dir) -> Optional[Any]:
    """读取 task_dir 下的 closure.json。

    - 文件不存在 → None（缺失）
    - JSON 解析失败 / 读取异常 → {'error': '<原因>'}（损坏，不抛异常）
    - 正常 → 解析后的对象（可能是 dict，也可能是其他合法 JSON 值）
    """
    try:
        path = Path(task_dir) / CLOSURE_FILENAME
        if not path.is_file():
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError, ValueError) as exc:
        return {"error": "closure.json parse failed: %s" % exc}


def _check_type(key: str, value: Any, type_name: str, errors: List[str]) -> None:
    """类型容错：类型不符记为错误项，不抛异常。"""
    expected = _TYPE_MAP.get(type_name)
    if expected is None:  # pragma: no cover - 内部常量表不会走到
        return
    # bool 是 int 的子类，单独排除避免误判
    if type_name == "int" and isinstance(value, bool):
        errors.append("field '%s' expected %s, got %s" % (key, type_name, type(value).__name__))
        return
    if not isinstance(value, expected):
        errors.append("field '%s' expected %s, got %s" % (key, type_name, type(value).__name__))


def validate_closure(data: Any) -> Tuple[bool, List[str]]:
    """校验 closure 数据。

    返回 (is_valid, errors_list)：
    - data 非 dict → (False, ['closure data is not a dict: <type>'])
    - 必填 goal(str)/commits(list) 缺失或类型不符 → 错误项
    - 可选字段出现时校验类型；未知键容忍（不报错）
    """
    if not isinstance(data, dict):
        return False, ["closure data is not a dict: %s" % type(data).__name__]

    errors: List[str] = []
    for key, type_name in REQUIRED_FIELDS.items():
        if key not in data:
            errors.append("missing required field '%s'" % key)
        else:
            _check_type(key, data[key], type_name, errors)
    for key, type_name in OPTIONAL_FIELDS.items():
        if key in data:
            _check_type(key, data[key], type_name, errors)
    # 未知键容忍：不报错、不校验。
    return (len(errors) == 0), errors


def export_schema() -> Dict[str, Any]:
    """返回可机读的 closure/v1 schema 描述。"""
    return {
        "version": CLOSURE_VERSION,
        "filename": CLOSURE_FILENAME,
        "required": {k: {"type": v} for k, v in REQUIRED_FIELDS.items()},
        "optional": {k: {"type": v} for k, v in OPTIONAL_FIELDS.items()},
        "notes": "unknown keys are tolerated; type mismatches are reported as errors, not exceptions",
    }
