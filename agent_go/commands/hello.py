"""演示插件：验证注册器模式全链路（发现→注册→分发→执行）。"""


def register(subparsers, dispatch_map):
    parser = subparsers.add_parser("hello", help="Registry pattern demo: say hello")
    parser.add_argument("--name", default="agent_go", help="Name to greet")
    dispatch_map["hello"] = cmd_hello


def cmd_hello(args):
    from agent_go.console import _LazyConsole
    _LazyConsole().force(f"Hello, {args.name}! (from commands/hello.py plugin)")
