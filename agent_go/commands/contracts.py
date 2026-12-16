"""contracts 命令组（注册器模式 ADR-021，由 cli._discover_subcommands 自动发现）。

子命令::

    agent_go contracts export <events|exit-codes|pricing> [--json]

行为：
  - 默认：将对应契约落盘到 eval_suite/contracts/ 下既有约定的 *.json 路径。
  - --json：向 stdout 输出契约的 JSON 表示（机器可读，不落盘）。

导出逻辑严格复用三个契约模块的既有 export 函数（不复制导出逻辑）：
  events     → agent_go.event_contracts.export_event_vocabulary
  exit-codes → agent_go.exit_code_contracts.export_exit_codes
  pricing    → agent_go.pricing_contracts.export_pricing_snapshot

退出码（agent_go.exit_codes 语义）：成功 EX_OK=0；非法目标/缺子命令 EX_USAGE=2；
落盘失败 EX_ERROR=1。
"""

from __future__ import annotations

import json
from pathlib import Path

from ..exit_codes import EX_ERROR, EX_OK, EX_USAGE

# 仓库根（本文件位于 agent_go/commands/ 下）
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_CONTRACTS_DIR = _REPO_ROOT / "eval_suite" / "contracts"

# 合法目标 → 落盘文件名（events/exit-codes 无模块级路径常量，按既有约定命名）
_TARGET_FILES = {
    "events": "events-vocabulary.json",
    "exit-codes": "exit-codes.json",
}
TARGETS = ("events", "exit-codes", "pricing")


def register(subparsers, dispatch_map):
    """注册 contracts 命令组（含 export 子命令）。"""
    parser = subparsers.add_parser(
        "contracts", help="契约导出：events / exit-codes / pricing 冻结契约")
    group = parser.add_subparsers(dest="contracts_action", help="契约操作")
    export = group.add_parser(
        "export", help="导出对应契约（默认落盘 eval_suite/contracts/；--json 打到 stdout）")
    export.add_argument("target", choices=TARGETS, help="契约目标")
    export.add_argument("--json", dest="json_mode", action="store_true",
                        help="向 stdout 输出契约 JSON 表示（不落盘）")
    dispatch_map["contracts"] = cmd_contracts


def cmd_contracts(args):
    """contracts 命令入口：分发到 export 目标。"""
    action = getattr(args, "contracts_action", None)
    if action != "export":
        _err("contracts 缺少或不支持的子命令: %s（可用: export）" % action)
        return EX_USAGE
    return _export_target(getattr(args, "target", None),
                          json_mode=bool(getattr(args, "json_mode", False)))


def _export_target(target, json_mode=False):
    """按目标调用对应模块的 export 函数；--json 打印，否则落盘。"""
    if target not in TARGETS:
        _err("非法契约目标: %s（可选: %s）" % (target, " / ".join(TARGETS)))
        return EX_USAGE

    if target == "events":
        # 延迟 import：便于测试 monkeypatch 模块属性
        from agent_go import event_contracts
        contract = event_contracts.export_event_vocabulary()
        path = _CONTRACTS_DIR / _TARGET_FILES["events"]
    elif target == "exit-codes":
        from agent_go import exit_code_contracts
        contract = exit_code_contracts.export_exit_codes()
        path = _CONTRACTS_DIR / _TARGET_FILES["exit-codes"]
    else:  # pricing：路径复用模块自带的 CONTRACT_PATH 常量
        from agent_go import pricing_contracts
        contract = pricing_contracts.export_pricing_snapshot()
        path = pricing_contracts.CONTRACT_PATH

    text = json.dumps(contract, ensure_ascii=False, indent=2)

    if json_mode:
        print(text)
        return EX_OK

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        _err("契约文件写入失败 %s: %s" % (path, exc))
        return EX_ERROR
    _ok("已写入契约 %s → %s" % (target, path))
    return EX_OK


def _ok(msg):
    try:
        from agent_go.console import _LazyConsole
        _LazyConsole().force(msg)
    except Exception:  # 控制台不可用时退化为 print（仅诊断信息）
        print(msg)


def _err(msg):
    try:
        from agent_go.console import _LazyConsole
        _LazyConsole().error(msg)
    except Exception:
        print(msg)
