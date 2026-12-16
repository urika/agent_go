"""Exit-code contract export.

契约文件位于 ``eval_suite/contracts/exit-codes.json``：冻结后的退出码语义契约，
供评测/守卫消费端（如 skip-if-missing 守卫、契约校验测试）直接读取。

常量变更后须重新执行导出落盘冻结（python -m 或脚本方式）::

    python -c "import json; from agent_go.exit_code_contracts import export_exit_codes; \\
        open('eval_suite/contracts/exit-codes.json','w').write(json.dumps(export_exit_codes(), ensure_ascii=False, indent=2))"

本模块仅从 ``agent_go.exit_codes`` import 语义退出码常量复用，不修改原模块。
"""

from agent_go.exit_codes import EX_ERROR, EX_OK, EX_SYSTEM, EX_USAGE

CONTRACT_VERSION = "1.0"

# (常量名, 值, 语义说明) —— 语义与 agent_go/exit_codes.py docstring 保持一致
_EXIT_CODE_MEANINGS = (
    ("EX_OK", EX_OK, "成功"),
    ("EX_ERROR", EX_ERROR, "业务/任务错误（计划被拒、任务失败、验证失败）"),
    ("EX_USAGE", EX_USAGE, "参数/用法错误（无效参数、缺参、路径不存在）"),
    ("EX_SYSTEM", EX_SYSTEM, "系统/基础设施错误（git 失败、API 失败、磁盘满）"),
)


def export_exit_codes():
    """导出退出码契约结构（纯函数）。

    Returns:
        dict: ``{'version': '1.0', 'exit_codes': [{'name','value','meaning'}, ...]}``
    """
    return {
        "version": CONTRACT_VERSION,
        "exit_codes": [
            {"name": name, "value": value, "meaning": meaning}
            for name, value, meaning in _EXIT_CODE_MEANINGS
        ],
    }


if __name__ == "__main__":
    import json

    print(json.dumps(export_exit_codes(), ensure_ascii=False, indent=2))
