"""agent_go 子命令插件目录（注册器模式）。

新增子命令不需要修改 cli.py——在本目录创建 .py 文件并实现：

    def register(subparsers, dispatch_map):
        parser = subparsers.add_parser("my-command", help="...")
        parser.add_argument("--input", required=True)
        dispatch_map["my-command"] = cmd_my_command

    def cmd_my_command(args):
        ...

cli.py 的 _discover_subcommands() 会自动发现并注册。
这消除了自引用开发的"接线缺口"（cli.py 核心保护不再阻塞新子命令接入）。
"""
