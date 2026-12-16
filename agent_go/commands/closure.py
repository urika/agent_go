"""`agent_go closure` 子命令组：closure/v1 闭环摘要的校验与巡检。

注册器模式（ADR-021）：由 cli._discover_subcommands 自动发现，无需改 cli.py。
- validate <task-id>：加载 ~/.agent_go/<task-id>/closure.json 并校验，输出错误清单。
- scan：遍历 AGENT_GO_DIR 下全部 task-* 目录，统计缺失/损坏/合法三态；--json 机读。
- schema：输出 export_schema()；默认人可读，--json 机读。
坏 JSON、缺键、非 dict 均走 validate_closure 错误清单路径，不抛异常给用户。
"""

from __future__ import annotations

import sys

from ..console import _LazyConsole
from ..exit_codes import EX_ERROR, EX_OK, EX_USAGE

console = _LazyConsole()


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser(
        "closure", help="闭环摘要（closure/v1）校验与巡检：validate/scan/schema")
    group = parser.add_subparsers(dest="closure_action", help="操作")
    validate = group.add_parser("validate", help="校验一个任务的 closure.json")
    validate.add_argument("task_id", help="任务编号（~/.agent_go/<task-id>/closure.json）")
    validate.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    scan = group.add_parser("scan", help="遍历全部任务目录，统计缺失/损坏/合法")
    scan.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    schema = group.add_parser("schema", help="输出 closure/v1 schema 描述")
    schema.add_argument("--json", action="store_true", dest="json_mode", help="JSON 输出")
    dispatch_map["closure"] = cmd_closure


def cmd_closure(args):
    action = getattr(args, "closure_action", None)
    if not action:
        console.error("请指定子命令：validate <task-id> / scan / schema")
        sys.exit(EX_USAGE)
    from .. import closure as closure_mod

    if action == "schema":
        data = closure_mod.export_schema()
        if getattr(args, "json_mode", False):
            console.data(data)
        else:
            console.print(f"schema: {data['version']}（文件: {data['filename']}）")
            console.print("必填字段:")
            for key, spec in data["required"].items():
                console.print(f"  - {key}: {spec['type']}")
            console.print("可选字段:")
            for key, spec in data["optional"].items():
                console.print(f"  - {key}: {spec['type']}")
            console.print(f"备注: {data['notes']}")
        sys.exit(EX_OK)

    if action == "validate":
        from ..config import AGENT_GO_DIR
        task_dir = AGENT_GO_DIR / str(args.task_id)
        raw = closure_mod.load_closure(task_dir)
        as_json = getattr(args, "json_mode", False)
        if raw is None:
            result = {"task_id": str(args.task_id), "state": "missing",
                      "valid": False, "errors": ["closure.json 不存在"]}
            if as_json:
                console.data(result)
            else:
                console.error(f"缺失: {task_dir / closure_mod.CLOSURE_FILENAME} 不存在")
            sys.exit(EX_ERROR)
        if isinstance(raw, dict) and "error" in raw and len(raw) == 1:
            # load_closure 的损坏标记（解析失败）
            result = {"task_id": str(args.task_id), "state": "corrupt",
                      "valid": False, "errors": [raw["error"]]}
        else:
            valid, errors = closure_mod.validate_closure(raw)
            result = {"task_id": str(args.task_id),
                      "state": "valid" if valid else "invalid",
                      "valid": valid, "errors": errors}
        if as_json:
            console.data(result)
        elif result["valid"]:
            console.success(f"{args.task_id}: closure.json 校验通过")
        else:
            console.error(f"{args.task_id}: closure.json 校验失败（{result['state']}）")
            for err in result["errors"]:
                console.print(f"  - {err}")
        sys.exit(EX_OK if result["valid"] else EX_ERROR)

    if action == "scan":
        from ..config import AGENT_GO_DIR
        counts = {"valid": 0, "corrupt": 0, "missing": 0}
        details = []
        for task_dir in sorted(AGENT_GO_DIR.glob("task-*")):
            if not task_dir.is_dir():
                continue
            raw = closure_mod.load_closure(task_dir)
            if raw is None:
                state = "missing"
                errors = []
            elif isinstance(raw, dict) and "error" in raw and len(raw) == 1:
                state = "corrupt"
                errors = [raw["error"]]
            else:
                valid, errors = closure_mod.validate_closure(raw)
                state = "valid" if valid else "corrupt"
            counts[state] += 1
            details.append({"task_id": task_dir.name, "state": state, "errors": errors})
        result = {"agent_go_dir": str(AGENT_GO_DIR), "total": sum(counts.values()),
                  "counts": counts, "tasks": details}
        if getattr(args, "json_mode", False):
            console.data(result)
        else:
            console.print(f"扫描 {AGENT_GO_DIR}：共 {result['total']} 个任务目录")
            console.print(f"  合法: {counts['valid']}｜损坏: {counts['corrupt']}｜缺失: {counts['missing']}")
            for row in details:
                if row["state"] != "valid":
                    console.print(f"  [{row['state']}] {row['task_id']}: {'；'.join(row['errors'])}")
        sys.exit(EX_OK)

    console.error(f"未知操作: {action}")
    sys.exit(EX_USAGE)
