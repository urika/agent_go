"""Agent 类型定义 — 不同角色的 Claude Code 配置。

Agent 配置文件：~/.agent_go/agents/<type>.json

结构：
{
  "type": "developer",
  "description": "开发者 — 实际编码实现",
  "claude_config": {
    "permission_mode": "default",
    "allowed_tools": ["Read", "Write", "Edit", "Bash"]
  },
  "preload_skills": ["security-review"]
}
"""

import json
import logging
from pathlib import Path
from typing import Any, Optional
from dataclasses import dataclass, field

__all__ = ["load_agent_type", "list_agent_types"]

logger = logging.getLogger(__name__)

AGENT_GO_AGENTS_DIR = Path.home() / ".agent_go" / "agents"

# 内置 Agent 类型（无需配置文件）
_BUILTIN_AGENTS: dict[str, dict[str, Any]] = {
    "developer": {
        "type": "developer",
        "description": "开发者 — 默认角色，拥有完整读写和执行权限",
        "claude_config": {
            "permission_mode": "default",
        },
        "preload_skills": [],
    },
    "architect": {
        "type": "architect",
        "description": "架构师 — 只读分析，不修改代码",
        "claude_config": {
            "permission_mode": "default",
            "allowed_tools": ["Read", "Grep", "Glob"],
        },
        "preload_skills": [],
    },
    "reviewer": {
        "type": "reviewer",
        "description": "审查者 — 只读审查，输出审查报告",
        "claude_config": {
            "permission_mode": "default",
            "allowed_tools": ["Read", "Grep", "Glob"],
            "extra_args": [],
        },
        "preload_skills": [],
    },
    "tester": {
        "type": "tester",
        "description": "测试工程师 — 编写和运行测试",
        "claude_config": {
            "permission_mode": "bypassPermissions",
            "allowed_tools": ["Read", "Write", "Bash"],
        },
        "preload_skills": [],
    },
}


@dataclass
class AgentType:
    type_name: str
    description: str = ""
    claude_config: dict = field(default_factory=dict)
    preload_skills: list[str] = field(default_factory=list)
    backend: str = "claude"
    config: dict = field(default_factory=dict)
    # 角色卡章程字段（可选）：用户卡用于版本治理；内置卡恒为空串
    version: str = ""
    updated: str = ""


def _charter_field(value: Any) -> str:
    """章程字段容错读取：缺失或非字符串（数字/None/列表等）一律归一为空串。"""
    return value if isinstance(value, str) else ""


def load_agent_type(name: str, project_root: Optional[Path] = None) -> Optional[AgentType]:
    """加载指定名称的 Agent 类型定义。"""
    # 优先加载用户定义
    candidates = [AGENT_GO_AGENTS_DIR / f"{name}.json"]
    if project_root:
        candidates.append(project_root / ".agent_go" / "agents" / f"{name}.json")

    for path in candidates:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return AgentType(
                    type_name=data.get("type", name),
                    description=data.get("description", ""),
                    claude_config=data.get("claude_config", {}),
                    preload_skills=data.get("preload_skills", []),
                    backend=data.get("backend", "claude"),
                    config=data.get("config", {}),
                    version=_charter_field(data.get("version")),
                    updated=_charter_field(data.get("updated")),
                )
            except (json.JSONDecodeError, OSError, KeyError) as e:
                logger.debug("Failed to load agent type from %s: %s", path, e)

    # 降级到内置类型
    builtin = _BUILTIN_AGENTS.get(name)
    if builtin:
        return AgentType(
            type_name=builtin["type"],
            description=builtin["description"],
            claude_config=builtin["claude_config"],
            preload_skills=builtin["preload_skills"],
            backend=builtin.get("backend", "claude"),
            config=builtin.get("config", {}),
        )

    return None


def list_agent_types() -> list[dict]:
    """列出所有可用的 Agent 类型（用户定义优先，与 load_agent_type 顺序一致）。"""
    result = []
    seen = set()

    # 用户定义类型（优先；同名覆盖内置时明确标注）
    if AGENT_GO_AGENTS_DIR.exists():
        for f in sorted(AGENT_GO_AGENTS_DIR.glob("*.json")):
            name = f.stem
            if name in seen:
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except json.JSONDecodeError as e:
                logger.debug("Invalid JSON in agent file %s: %s", f, e)
                continue
            overrides = name in _BUILTIN_AGENTS
            version = _charter_field(data.get("version"))
            result.append({
                "type": name,
                "description": data.get("description", ""),
                "source": "user (overrides builtin)" if overrides else "user",
                "version": version,
                "updated": _charter_field(data.get("updated")),
                # 章程标记（仅用户卡）：缺 version（空串）→ missing-version
                "charter": "ok" if version else "missing-version",
            })
            seen.add(name)

    # 内置类型
    for name, cfg in _BUILTIN_AGENTS.items():
        if name not in seen:
            result.append({
                "type": name,
                "description": cfg["description"],
                "source": "builtin",
                "version": "",
                "updated": "",
            })
            seen.add(name)

    return result


def get_claude_command(
    agent: AgentType,
    worktree: Path,
    headless: bool = False,
) -> list[str]:
    """根据 Agent 类型构建 claude CLI 参数列表。"""

    import shutil
    greywall = shutil.which("greywall")

    if headless:
        agent_mode = agent.claude_config.get("permission_mode", "")
        mode = agent_mode if agent_mode in ("bypassPermissions", "acceptEdits") else "bypassPermissions"
        cmd = [
            "claude", "-p", "",
            "--permission-mode", mode,
            "--no-session-persistence",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
        ]
        allowed = agent.claude_config.get("allowed_tools", [])
        if allowed:
            cmd.extend(["--allowedTools", ",".join(allowed)])
        return cmd

    # 观察期策略（2026-08-25 拍板，docs/design/sandbox-greywall.md）：
    # 交互式路径走 greywall --watch（全放行全记录），观察期结束后去掉 --watch 收紧。
    cmd = (["greywall", "--watch", "--"] if greywall else [])
    cmd.extend(["claude", str(worktree)])

    permission_mode = agent.claude_config.get("permission_mode", "default")
    if permission_mode == "bypassPermissions":
        cmd.extend(["--permission-mode", "bypassPermissions"])
    elif permission_mode == "acceptEdits":
        cmd.extend(["--permission-mode", "acceptEdits"])

    allowed = agent.claude_config.get("allowed_tools", [])
    if allowed:
        cmd.extend(["--allowedTools", ",".join(allowed)])

    return cmd


def get_agent_env(agent: AgentType) -> dict[str, str]:
    """根据 Agent 类型构建环境变量。"""
    env = {}
    if agent.type_name:
        env["AGENT_GO_AGENT_TYPE"] = agent.type_name
    return env
