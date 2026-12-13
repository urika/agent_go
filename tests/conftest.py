"""pytest 共享 fixtures"""

import logging
import sys
import os
from pathlib import Path
from typing import Generator
import pytest

# 确保可以导入 agent_go 模块
sys.path.insert(0, str(Path(__file__).parent.parent))


@pytest.fixture(autouse=True)
def _isolate_probe_caches(tmp_path, monkeypatch):
    """探测 TTL 缓存隔离（2026-09-06 probe 洪泛修复配套）。

    executor 探测缓存新增文件层（~/.agent_go/probe_cache.json，跨进程共享）——
    测试必须与真实文件隔离，否则开发机上真实探测结果会让 mock 测试假通过/假失败。
    每个测试：文件层指向 tmp_path，内存层清空。
    """
    from agent_go import executor as _ex
    monkeypatch.setattr(_ex, "_PROBE_CACHE_PATH", tmp_path / "probe_cache.json")
    _ex._local_model_probe_cache.clear()
    _ex._route_attr_cache.clear()
    _ex._local_verify_cache.clear()


@pytest.fixture
def logger():
    """返回一个只写 DEBUG 级别的内存 logger，不产生文件输出。"""
    log = logging.getLogger("test_logger")
    log.setLevel(logging.DEBUG)
    # 清除已有 handler
    for h in list(log.handlers):
        log.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(logging.DEBUG)
    log.addHandler(handler)
    return log


@pytest.fixture
def temp_dir(tmp_path: Path) -> Generator[Path, None, None]:
    """返回一个临时目录，测试结束后自动清理。"""
    cwd = Path.cwd()
    os.chdir(tmp_path)
    yield tmp_path
    os.chdir(cwd)


@pytest.fixture
def unix_sock() -> Generator[str, None, None]:
    """一个已绑定的 AF_UNIX socket 文件路径，测试结束后清理。

    sun_path 有长度上限（macOS 约 104、Linux 108 字节），所以不放在 pytest 的 tmp_path 下，
    放系统临时目录里；目录本身太长时退回 /tmp。不写死 /private/tmp——那是 macOS 才有的目录。
    """
    import socket
    import tempfile
    import uuid

    name = "ag_sock_" + uuid.uuid4().hex[:8] + ".sock"
    path = os.path.join(tempfile.gettempdir(), name)
    if len(path.encode("utf-8")) > 90:
        path = os.path.join("/tmp", name)
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(path)
    sock.close()
    yield path
    try:
        os.unlink(path)
    except OSError:
        pass


@pytest.fixture
def sample_plan():
    """返回一个典型的 Plan JSON 结构。"""
    return {
        "overview": "实现用户认证功能",
        "steps": [
            {
                "id": 1,
                "title": "后端 JWT 认证",
                "description": "实现 JWT 令牌签发和验证",
                "files": ["src/auth/jwt.py", "src/auth/middleware.py"],
                "verification": "pytest tests/test_auth.py",
                "risks": ["密钥管理"],
                "agent_prompt": "请在后端实现 JWT 认证流程，包括签发和验证中间件。"
            },
            {
                "id": 2,
                "title": "前端登录页面",
                "description": "实现用户登录表单和 token 存储",
                "files": ["src/pages/login.tsx"],
                "verification": "npm run test:login",
                "risks": ["Token 安全存储"],
                "agent_prompt": "请实现登录页面组件。"
            }
        ],
        "dependencies": {
            "2": [1]
        },
        "estimated_effort": "3 天",
        "shared_resources": {
            "git_remote": "https://github.com/user/repo.git",
            "git_branch": "main",
            "directories": ["src", "tests"],
            "config_files": ["package.json"],
            "env_vars": ["JWT_SECRET", "API_URL"]
        }
    }


@pytest.fixture
def minimal_plan():
    """返回最小 Plan（无 dependencies、shared_resources）。"""
    return {
        "overview": "简单任务",
        "steps": [
            {
                "id": 1,
                "title": "单步任务",
                "description": "描述"
            }
        ],
        "estimated_effort": "1 小时"
    }


@pytest.fixture(autouse=True)
def _disable_backend_promo(request, monkeypatch):
    """测试套件默认禁用 backend_promo 促销窗口路由。

    背景（2026-09-05 B7）：executor._effective_config 在 config=None 时回退读取
    真实用户配置 ~/.agent_go/config.json；promo 窗口内 resolve_backend_name 会
    解析出 zcode 等真实 backend，而多数 executor 测试只 mock 了 claude 路径，
    导致测试真实拉起外部 CLI 进程（实测 test_executor.py 拉起 3 个 zcode-cli）。
    TestBackendPromo 自身需要 promo 逻辑，跳过 stub。
    """
    cls = getattr(request.node, "cls", None)
    if cls is not None and cls.__name__ == "TestBackendPromo":
        return
    monkeypatch.setattr(
        "agent_go.backends.registry._promo_backend", lambda config, headless: ""
    )
