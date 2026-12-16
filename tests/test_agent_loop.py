"""测试 agent_loop — AgentLoop 多轮对话循环

通过 mock urllib.request.urlopen 避免真实网络请求；
git commit/tag 流程使用 tmp_path 下的真实 git 仓库验证。
"""

import io
import json
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_go.agent_loop import (
    AgentLoop,
    _anthropic_messages,
    _openai_messages,
    _parse_tool_calls,
    _assistant_message,
    attribute_stuck,
)
from agent_go.config import DEFAULT_CONFIG
from agent_go.router import ProviderConfig, RoleRoute


class MockResponse:
    """模拟 urllib.request.urlopen 返回值的上下文管理器"""

    def __init__(self, json_data, status=200):
        self._json_data = json_data
        self.status = status

    def __enter__(self):
        self.body = io.BytesIO()
        return self

    def __exit__(self, *args):
        pass

    def read(self):
        return json.dumps(self._json_data).encode("utf-8")


def make_config(**overrides):
    """DEFAULT_CONFIG 深拷贝后改字段"""
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    for key, value in overrides.items():
        config[key] = value
    return config


def make_route(provider="anthropic"):
    primary = ProviderConfig(
        provider=provider,
        base_url="https://api.test/v1/messages",
        model="test-model",
    )
    return RoleRoute(role="worker", primary=primary)


def anthropic_response(text="", tool_calls=None, usage=None):
    """构造 Anthropic 格式响应"""
    content = []
    if text:
        content.append({"type": "text", "text": text})
    for tc in tool_calls or []:
        content.append({
            "type": "tool_use",
            "id": tc["id"],
            "name": tc["name"],
            "input": tc["input"],
        })
    return {
        "content": content,
        "usage": usage or {"input_tokens": 10, "output_tokens": 5},
    }


def openai_response(text="", tool_calls=None, usage=None):
    """构造 OpenAI 兼容格式响应"""
    message = {"content": text or None}
    if tool_calls:
        message["tool_calls"] = [
            {
                "id": tc["id"],
                "type": "function",
                "function": {
                    "name": tc["name"],
                    "arguments": json.dumps(tc["input"], ensure_ascii=False),
                },
            }
            for tc in tool_calls
        ]
    return {
        "choices": [{"message": message}],
        "usage": usage or {"prompt_tokens": 10, "completion_tokens": 5},
    }


def init_git_repo(path: Path):
    """在 path 下初始化一个带首次提交的 git 仓库"""
    (path / "init.txt").write_text("init\n", encoding="utf-8")
    for cmd in [
        ["git", "init"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "test"],
        ["git", "add", "-A"],
        ["git", "commit", "-m", "init"],
    ]:
        subprocess.run(cmd, cwd=str(path), check=True, capture_output=True)


class TestMessageConversion:
    """内部消息格式 → 各 provider 格式"""

    def test_anthropic_messages_tool_role(self):
        """tool 角色转换为 user + tool_result 块"""
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "tool", "tool_call_id": "t1", "content": "result"},
        ]
        result = _anthropic_messages(messages)
        assert result[0] == {"role": "user", "content": "hi"}
        assert result[1]["role"] == "user"
        assert result[1]["content"] == [{
            "type": "tool_result",
            "tool_use_id": "t1",
            "content": "result",
        }]

    def test_openai_messages_tool_role(self):
        """tool 角色保持 tool 并携带 tool_call_id"""
        messages = [{"role": "tool", "tool_call_id": "t1", "content": "result"}]
        result = _openai_messages(messages)
        assert result == [{
            "role": "tool",
            "tool_call_id": "t1",
            "content": "result",
        }]

    def test_messages_passthrough_other_roles(self):
        """user/assistant 角色原样传递"""
        messages = [
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
        ]
        assert _anthropic_messages(messages) == messages
        assert _openai_messages(messages) == messages


class TestParseToolCalls:
    """API 响应 → tool_calls 提取"""

    def test_anthropic_tool_use(self):
        """只提取 tool_use 块，忽略 text 块"""
        data = {"content": [
            {"type": "text", "text": "thinking"},
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a"}},
        ]}
        calls = _parse_tool_calls(data, "anthropic")
        assert calls == [{"id": "t1", "name": "Read", "input": {"file_path": "a"}}]

    def test_anthropic_no_tool_calls(self):
        data = {"content": [{"type": "text", "text": "done"}]}
        assert _parse_tool_calls(data, "anthropic") == []

    def test_openai_tool_calls(self):
        data = {"choices": [{"message": {"tool_calls": [{
            "id": "c1",
            "type": "function",
            "function": {"name": "Bash", "arguments": '{"command": "ls"}'},
        }]}}]}
        calls = _parse_tool_calls(data, "openai")
        assert calls == [{"id": "c1", "name": "Bash", "input": {"command": "ls"}}]

    def test_openai_invalid_arguments_json(self):
        """arguments 非法 JSON 时降级为空 dict"""
        data = {"choices": [{"message": {"tool_calls": [{
            "id": "c1",
            "function": {"name": "Bash", "arguments": "{not json"},
        }]}}]}
        calls = _parse_tool_calls(data, "openai")
        assert calls[0]["input"] == {}

    def test_openai_empty_response(self):
        assert _parse_tool_calls({"choices": []}, "openai") == []
        assert _parse_tool_calls({}, "openai") == []


class TestAssistantMessage:
    """assistant 消息构建"""

    def test_anthropic_with_text_and_tool_calls(self):
        tcs = [{"id": "t1", "name": "Read", "input": {"file_path": "a"}}]
        msg = _assistant_message(tcs, "让我读一下", "anthropic")
        assert msg["role"] == "assistant"
        assert msg["content"][0] == {"type": "text", "text": "让我读一下"}
        assert msg["content"][1]["type"] == "tool_use"
        assert msg["content"][1]["id"] == "t1"

    def test_anthropic_tool_calls_only(self):
        """无文本时不生成 text 块"""
        tcs = [{"id": "t1", "name": "Read", "input": {}}]
        msg = _assistant_message(tcs, "", "anthropic")
        assert all(b["type"] == "tool_use" for b in msg["content"])

    def test_openai_with_tool_calls(self):
        tcs = [{"id": "c1", "name": "Write", "input": {"file_path": "a", "content": "x"}}]
        msg = _assistant_message(tcs, "", "openai")
        assert msg["content"] is None
        assert msg["tool_calls"][0]["id"] == "c1"
        args = json.loads(msg["tool_calls"][0]["function"]["arguments"])
        assert args == {"file_path": "a", "content": "x"}

    def test_openai_without_tool_calls(self):
        msg = _assistant_message([], "完成", "openai")
        assert msg == {"role": "assistant", "content": "完成"}
        assert "tool_calls" not in msg


class TestCallApi:
    """AgentLoop._call_api 请求构造与响应解析"""

    @patch("urllib.request.urlopen")
    def test_anthropic_request(self, mock_urlopen, logger):
        """Anthropic 请求头与 payload"""
        mock_urlopen.return_value = MockResponse(anthropic_response(text="ok"))
        loop = AgentLoop(logger)
        text, tool_calls, cost, pt, ct = loop._call_api(
            "anthropic", "https://api.test/v1/messages", "test-model",
            "sk-ant-key", [{"role": "user", "content": "hi"}], [{"name": "Read"}],
            "", "t1", "s1",
        )
        assert text == "ok"
        assert tool_calls == []

        req = mock_urlopen.call_args[0][0]
        assert req.headers["X-api-key"] == "sk-ant-key"
        assert req.headers["Anthropic-version"] == "2023-06-01"
        payload = json.loads(req.data)
        assert payload["model"] == "test-model"
        assert payload["messages"] == [{"role": "user", "content": "hi"}]
        assert payload["tools"] == [{"name": "Read"}]

    @patch("urllib.request.urlopen")
    def test_openai_request(self, mock_urlopen, logger):
        """OpenAI 兼容请求头与响应解析"""
        mock_urlopen.return_value = MockResponse(openai_response(
            tool_calls=[{"id": "c1", "name": "Bash", "input": {"command": "ls"}}],
        ))
        loop = AgentLoop(logger)
        text, tool_calls, cost, pt, ct = loop._call_api(
            "openai", "https://api.test/v1/chat/completions", "test-model",
            "sk-key", [{"role": "user", "content": "hi"}], [], "", "t1", "s1",
        )
        assert len(tool_calls) == 1
        assert tool_calls[0]["name"] == "Bash"

        req = mock_urlopen.call_args[0][0]
        assert req.headers["Authorization"] == "Bearer sk-key"

    @patch("urllib.request.urlopen")
    def test_metering_written(self, mock_urlopen, logger, temp_dir):
        """metering_path 非空时写入计量事件"""
        metering = temp_dir / "metering.jsonl"
        mock_urlopen.return_value = MockResponse(anthropic_response(
            usage={"input_tokens": 100, "output_tokens": 50},
        ))
        loop = AgentLoop(logger)
        loop._call_api(
            "anthropic", "https://api.test/v1/messages", "test-model",
            "key", [{"role": "user", "content": "hi"}], [], str(metering), "t1", "s1",
        )
        event = json.loads(metering.read_text(encoding="utf-8").strip())
        assert event["role"] == "worker"
        assert event["actual_provider"] == "anthropic"
        assert event["prompt_tokens"] == 100
        assert event["completion_tokens"] == 50
        assert event["task_id"] == "t1"
        assert event["result"] == "success"

    @patch("urllib.request.urlopen")
    def test_no_metering_when_path_empty(self, mock_urlopen, logger, temp_dir):
        """metering_path 为空时不写文件、不报错"""
        mock_urlopen.return_value = MockResponse(anthropic_response())
        loop = AgentLoop(logger)
        text, _, _, _, _ = loop._call_api(
            "anthropic", "https://api.test/v1/messages", "m",
            "key", [{"role": "user", "content": "hi"}], [], "", "t", "s",
        )
        assert list(temp_dir.iterdir()) == []


class TestApiRetryPolicy:
    """B2 复测前置①：网络/限流重试策略（可重试判定、退避、Retry-After、4xx 不重试）"""

    def _loop(self, logger):
        return AgentLoop(logger)

    @patch("urllib.request.urlopen")
    def test_retries_transient_then_succeeds(self, mock_urlopen, logger):
        """瞬时网络错误重试后成功——总调用 3 次、退避被 sleep 记录。"""
        import urllib.error
        err = urllib.error.URLError("temporary failure in name resolution")
        mock_urlopen.side_effect = [err, err, MockResponse(anthropic_response(text="ok"))]
        with patch("agent_go.agent_loop.time.sleep") as mock_sleep, \
                patch("agent_go.agent_loop.random.uniform", return_value=0.0):
            text, _, _, _, _ = self._loop(logger)._call_api(
                "anthropic", "https://api.test/v1/messages", "m", "key",
                [{"role": "user", "content": "hi"}], [], "", "t", "s", max_retries=3,
            )
        assert text == "ok"
        assert mock_urlopen.call_count == 3
        assert [c.args[0] for c in mock_sleep.call_args_list] == [2.0, 4.0]  # 指数退避 2s, 4s

    @patch("urllib.request.urlopen")
    def test_non_retryable_4xx_fails_fast(self, mock_urlopen, logger):
        """401/404 等配置类错误立刻失败——不浪费重试。"""
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://api.test", 401, "Unauthorized", {}, None)
        with pytest.raises(RuntimeError) as exc, patch("agent_go.agent_loop.time.sleep") as mock_sleep:
            self._loop(logger)._call_api(
                "anthropic", "https://api.test/v1/messages", "m", "key",
                [{"role": "user", "content": "hi"}], [], "", "t", "s", max_retries=3,
            )
        assert "401" in str(exc.value) and "不重试" in str(exc.value)
        assert mock_urlopen.call_count == 1 and mock_sleep.call_count == 0

    @patch("urllib.request.urlopen")
    def test_rate_limit_retries_and_honors_retry_after(self, mock_urlopen, logger):
        """429 可重试，且 Retry-After 抬高退避（仍受 max_wait 封顶）。"""
        import urllib.error
        headers = {"Retry-After": "12"}
        mock_urlopen.side_effect = [
            urllib.error.HTTPError("https://api.test", 429, "Too Many Requests", headers, None),
            MockResponse(anthropic_response(text="ok")),
        ]
        with patch("agent_go.agent_loop.time.sleep") as mock_sleep, \
                patch("agent_go.agent_loop.random.uniform", return_value=0.0):
            text, _, _, _, _ = self._loop(logger)._call_api(
                "anthropic", "https://api.test/v1/messages", "m", "key",
                [{"role": "user", "content": "hi"}], [], "", "t", "s", max_retries=3,
            )
        assert text == "ok"
        assert mock_sleep.call_args_list[0].args[0] == 12.0  # max(2^1, Retry-After=12)

    def test_retry_wait_bounds_and_jitter(self):
        from agent_go.agent_loop import _retry_wait, _retryable_http
        assert _retry_wait(3, max_wait=30) == pytest.approx(8.0, abs=2.0)          # 2^3=8 + 抖动 ≤25%
        assert _retry_wait(9, max_wait=30) == pytest.approx(30.0, abs=7.5)         # 封顶 30
        assert _retry_wait(1, retry_after="999", max_wait=30) == pytest.approx(30.0, abs=7.5)
        assert _retry_wait(1, retry_after="not-a-number", max_wait=30) == pytest.approx(2.0, abs=0.6)
        assert _retryable_http(429) and _retryable_http(503) and _retryable_http(500)
        assert not _retryable_http(401) and not _retryable_http(404) and not _retryable_http(422)


class TestAgentLoopRun:
    """AgentLoop.run 多轮循环"""

    @patch("urllib.request.urlopen")
    def test_completes_without_tool_calls(self, mock_urlopen, logger, temp_dir):
        """首轮即无工具调用 → 正常结束 exit 0"""
        mock_urlopen.return_value = MockResponse(anthropic_response(text="完成"))
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", make_config())
        assert result.returncode == 0
        assert mock_urlopen.call_count == 1

    @patch("urllib.request.urlopen")
    def test_executes_tool_then_completes(self, mock_urlopen, logger, temp_dir):
        """工具调用被真实执行后再结束"""
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Write",
                "input": {"file_path": "out.txt", "content": "agent 产出"},
            }])),
            MockResponse(anthropic_response(text="完成")),
        ]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", make_config())
        assert result.returncode == 0
        assert mock_urlopen.call_count == 2
        # Write 工具真实写入了 worktree
        assert (temp_dir / "out.txt").read_text(encoding="utf-8") == "agent 产出"

    @patch("urllib.request.urlopen")
    def test_tool_result_fed_back(self, mock_urlopen, logger, temp_dir):
        """工具执行结果以 tool 角色消息回传给下一轮 API"""
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Read", "input": {"file_path": "missing.txt"},
            }])),
            MockResponse(anthropic_response(text="完成")),
        ]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", make_config())
        assert result.returncode == 0

        # 第二轮请求中应包含 tool_result（文件不存在的错误）
        second_req = mock_urlopen.call_args_list[1][0][0]
        payload = json.loads(second_req.data)
        tool_results = [
            block for m in payload["messages"] if m["role"] == "user"
            for block in (m["content"] if isinstance(m["content"], list) else [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        assert len(tool_results) == 1
        assert tool_results[0]["tool_use_id"] == "t1"
        assert "文件不存在" in tool_results[0]["content"]

    @patch("urllib.request.urlopen")
    def test_max_turns_forces_exit_1(self, mock_urlopen, logger, temp_dir):
        """持续返回工具调用，达到 max_turns 强制结束"""
        config = make_config(agent_loop={"max_turns": 3})
        mock_urlopen.return_value = MockResponse(anthropic_response(tool_calls=[{
            "id": "t1", "name": "Bash", "input": {"command": "ls"},
        }]))
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", config)
        assert result.returncode == 1
        assert mock_urlopen.call_count == 3

    @patch("urllib.request.urlopen")
    def test_message_window_compression(self, mock_urlopen, logger, temp_dir):
        """消息超过 40 条时压缩窗口（保留首条 + 最近 30 条）"""
        records = []

        class ListHandler(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger.addHandler(ListHandler())

        # 每轮 1 个工具调用 = +2 条消息，第 20 轮后 41 条触发压缩
        # stuck_repeat_threshold 抬高：本测试刻意重复相同调用以堆积消息，
        # 不应被 B2 stuck 检测提前终止（stuck 行为由 TestAgentLoopB2Hardening 覆盖）
        tool_resp = anthropic_response(tool_calls=[{
            "id": "t1", "name": "Bash", "input": {"command": "ls"},
        }])
        config = make_config(agent_loop={"max_turns": 25, "stuck_repeat_threshold": 999})
        mock_urlopen.side_effect = (
            [MockResponse(tool_resp) for _ in range(20)]
            + [MockResponse(anthropic_response(text="完成"))]
        )
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", config)
        assert result.returncode == 0
        assert mock_urlopen.call_count == 21
        assert any("消息窗口压缩" in r and "41 → 31" in r for r in records)

    @patch("urllib.request.urlopen")
    def test_openai_provider_loop(self, mock_urlopen, logger, temp_dir):
        """OpenAI 兼容 provider 也能完成完整循环"""
        mock_urlopen.side_effect = [
            MockResponse(openai_response(tool_calls=[{
                "id": "c1", "name": "Write",
                "input": {"file_path": "o.txt", "content": "openai"},
            }])),
            MockResponse(openai_response(text="done")),
        ]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route("openai"), "key", make_config())
        assert result.returncode == 0
        assert (temp_dir / "o.txt").read_text(encoding="utf-8") == "openai"

        # 第二轮请求包含 tool 角色回传消息
        second_req = mock_urlopen.call_args_list[1][0][0]
        payload = json.loads(second_req.data)
        roles = [m["role"] for m in payload["messages"]]
        assert "tool" in roles

    @patch("urllib.request.urlopen")
    def test_git_commit_and_tag(self, mock_urlopen, logger, temp_dir):
        """tag_name 非空时自动 add/commit/tag"""
        worktree = temp_dir / "repo"
        worktree.mkdir()
        init_git_repo(worktree)

        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Write",
                "input": {"file_path": "new.txt", "content": "新增文件"},
            }])),
            MockResponse(anthropic_response(text="完成")),
        ]
        loop = AgentLoop(logger)
        result = loop.run(
            "任务", worktree, make_route(), "key", make_config(),
            tag_name="task1/sub1", sub_id="sub1", task_id="task1",
        )
        assert result.returncode == 0

        tags = subprocess.run(
            ["git", "tag", "-l"], cwd=str(worktree),
            capture_output=True, text=True, check=True,
        ).stdout
        assert "task1/sub1" in tags

        # 新文件已提交，工作区干净
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=str(worktree),
            capture_output=True, text=True, check=True,
        ).stdout
        assert status.strip() == ""

    @patch("urllib.request.urlopen")
    def test_no_git_when_no_changes(self, mock_urlopen, logger, temp_dir):
        """无文件变更时不产生新 commit，但 tag 仍创建"""
        worktree = temp_dir / "repo"
        worktree.mkdir()
        init_git_repo(worktree)
        before = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(worktree),
            capture_output=True, text=True, check=True,
        ).stdout.strip()

        mock_urlopen.return_value = MockResponse(anthropic_response(text="完成"))
        loop = AgentLoop(logger)
        result = loop.run(
            "任务", worktree, make_route(), "key", make_config(),
            tag_name="task1/sub1", sub_id="sub1", task_id="task1",
        )
        assert result.returncode == 0

        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(worktree),
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert head == before  # 无新 commit

        tags = subprocess.run(
            ["git", "tag", "-l"], cwd=str(worktree),
            capture_output=True, text=True, check=True,
        ).stdout
        assert "task1/sub1" in tags

    @patch("urllib.request.urlopen")
    def test_run_writes_metering(self, mock_urlopen, logger, temp_dir):
        """run 全程将每次 API 调用写入 metering.jsonl"""
        metering = temp_dir / "metering.jsonl"
        config = make_config(_metering_path=str(metering))
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Bash", "input": {"command": "ls"},
            }])),
            MockResponse(anthropic_response(text="完成")),
        ]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", config,
                          task_id="t1", sub_id="s1")
        assert result.returncode == 0

        lines = metering.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 3  # 2 API calls + 1 summary event
        for line in lines:
            event = json.loads(line)
            assert event["task_id"] == "t1"
            assert event["subtask_id"] == "s1"


class TestAgentLoopB2Hardening:
    """B2（阶段十三）：stuck 检测 / no-progress 信号 / explore 只读 / scope advisory"""

    @patch("urllib.request.urlopen")
    def test_stuck_detection_breaks_loop(self, mock_urlopen, logger, temp_dir):
        """连续重复相同工具调用：达阈值先注入提醒，提醒后仍重复 → 强制结束 exit 1"""
        # 默认阈值 3：turn1 count=1, turn2 count=2, turn3 count=3（注入提醒）,
        # turn4 count=4 > 3 且已提醒 → break
        mock_urlopen.return_value = MockResponse(anthropic_response(tool_calls=[{
            "id": "t1", "name": "Read", "input": {"file_path": "same.txt"},
        }]))
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key",
                          make_config(agent_loop={"max_turns": 20}))
        assert result.returncode == 1
        assert mock_urlopen.call_count == 4  # 第 4 轮判定卡死，不再继续

        # 提醒消息在第 4 轮请求中可见
        fourth_req = mock_urlopen.call_args_list[3][0][0]
        payload = json.loads(fourth_req.data)
        user_texts = [m["content"] for m in payload["messages"]
                      if m["role"] == "user" and isinstance(m["content"], str)]
        assert any("重复" in t for t in user_texts)

    @patch("urllib.request.urlopen")
    def test_stuck_threshold_configurable(self, mock_urlopen, logger, temp_dir):
        """stuck_repeat_threshold=5 时第 4 次重复不触发"""
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Read", "input": {"file_path": "same.txt"},
            }])) for _ in range(4)
        ] + [MockResponse(anthropic_response(text="完成"))]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key",
                          make_config(agent_loop={"stuck_repeat_threshold": 5}))
        assert result.returncode == 0
        assert mock_urlopen.call_count == 5

    @patch("urllib.request.urlopen")
    def test_readonly_mode_blocks_write(self, mock_urlopen, logger, temp_dir):
        """readonly=True：tools 列表不含 Write/Edit，LLM 强行调用也被拦截"""
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Write",
                "input": {"file_path": "x.txt", "content": "y"},
            }])),
            MockResponse(anthropic_response(text="完成")),
        ]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key",
                          make_config(), readonly=True)
        assert result.returncode == 0
        assert not (temp_dir / "x.txt").exists()

        # 首轮请求的 tools 不含写工具
        first_req = mock_urlopen.call_args_list[0][0][0]
        tool_names = [t["name"] for t in json.loads(first_req.data)["tools"]]
        assert "Write" not in tool_names and "Edit" not in tool_names
        assert "Read" in tool_names and "Grep" in tool_names

        # 第二轮请求中 Write 的 tool_result 是只读模式拒绝
        second_req = mock_urlopen.call_args_list[1][0][0]
        payload = json.loads(second_req.data)
        tool_results = [
            block for m in payload["messages"] if m["role"] == "user"
            for block in (m["content"] if isinstance(m["content"], list) else [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        assert "只读模式" in tool_results[0]["content"]

    @patch("urllib.request.urlopen")
    def test_scope_hint_advisory_on_out_of_scope_write(self, mock_urlopen, logger, temp_dir):
        """files_hint 声明范围外的成功写入 → 工具结果追加 scope advisory（不阻断）"""
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Write",
                "input": {"file_path": "other/x.txt", "content": "y"},
            }])),
            MockResponse(anthropic_response(text="完成")),
        ]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key",
                          make_config(), scope_hint="src/main.py, src/util.py")
        assert result.returncode == 0
        assert (temp_dir / "other" / "x.txt").exists()  # advisory 不阻断写入

        second_req = mock_urlopen.call_args_list[1][0][0]
        payload = json.loads(second_req.data)
        tool_results = [
            block for m in payload["messages"] if m["role"] == "user"
            for block in (m["content"] if isinstance(m["content"], list) else [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        assert "scope 提示" in tool_results[0]["content"]

    @patch("urllib.request.urlopen")
    def test_scope_hint_in_scope_no_advisory(self, mock_urlopen, logger, temp_dir):
        """范围内的写入不追加 advisory"""
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Write",
                "input": {"file_path": "src/main.py", "content": "y"},
            }])),
            MockResponse(anthropic_response(text="完成")),
        ]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key",
                          make_config(), scope_hint="src/main.py")
        assert result.returncode == 0
        second_req = mock_urlopen.call_args_list[1][0][0]
        payload = json.loads(second_req.data)
        assert "scope 提示" not in payload["messages"][-1]["content"][0]["content"]

    @patch("urllib.request.urlopen")
    def test_no_progress_signal_logged(self, mock_urlopen, logger, temp_dir, caplog):
        """连续 no_progress_turns 轮无成功写入 → 记 no-progress 警告，但不终止循环"""
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": f"t{i}", "name": "Read", "input": {"file_path": f"f{i}.txt"},
            }])) for i in range(3)
        ] + [MockResponse(anthropic_response(text="完成"))]
        loop = AgentLoop(logger)
        with caplog.at_level(logging.WARNING):
            result = loop.run("任务", temp_dir, make_route(), "key",
                              make_config(agent_loop={"no_progress_turns": 2}))
        assert result.returncode == 0  # 信号不终止
        assert any("no-progress" in r.message for r in caplog.records)


class _FakeMCPPool:
    """模拟 MCPClientPool：记录 dispatch 调用，proxy/full 两种注入各返回固定定义。"""

    def __init__(self):
        self.dispatched = []

    def proxy_definitions(self):
        return [{"name": "mcp__proxy", "description": "代理工具",
                 "inputSchema": {"type": "object"}}]

    def tool_definitions(self):
        return [{"name": "mcp__excel__read_sheet", "description": "读表",
                 "inputSchema": {"type": "object"}}]

    def dispatch(self, full_name, arguments):
        self.dispatched.append((full_name, arguments))
        return {"success": True, "output": "ok"}


class TestAgentLoopMCPProxy:
    """T08 代理工具模式：agent_loop 注入模式选择 + mcp__proxy 路由"""

    @patch("urllib.request.urlopen")
    def test_default_proxy_mode_injects_single_proxy_tool(self, mock_urlopen, logger, temp_dir):
        """默认（mcp_client.tool_mode=proxy）：tools 含 mcp__proxy 而非全量 schema"""
        mock_urlopen.return_value = MockResponse(anthropic_response(text="完成"))
        pool = _FakeMCPPool()
        config = make_config()
        config["_mcp_pool"] = pool

        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", config)
        assert result.returncode == 0

        tool_names = [t["name"] for t in json.loads(mock_urlopen.call_args_list[0][0][0].data)["tools"]]
        assert "mcp__proxy" in tool_names
        assert "mcp__excel__read_sheet" not in tool_names

    @patch("urllib.request.urlopen")
    def test_full_mode_falls_back_to_full_injection(self, mock_urlopen, logger, temp_dir):
        """tool_mode=full：回退为全量 schema 注入（T08 前行为）"""
        mock_urlopen.return_value = MockResponse(anthropic_response(text="完成"))
        pool = _FakeMCPPool()
        config = make_config(mcp_client={"tool_mode": "full"})
        config["_mcp_pool"] = pool

        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", config)
        assert result.returncode == 0

        tool_names = [t["name"] for t in json.loads(mock_urlopen.call_args_list[0][0][0].data)["tools"]]
        assert "mcp__excel__read_sheet" in tool_names
        assert "mcp__proxy" not in tool_names

    @patch("urllib.request.urlopen")
    def test_proxy_tool_call_dispatched_to_pool(self, mock_urlopen, logger, temp_dir):
        """模型调用 mcp__proxy → 经 dispatch 路由到连接池（op 分发在池内完成）"""
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "mcp__proxy", "input": {"op": "list"},
            }])),
            MockResponse(anthropic_response(text="完成")),
        ]
        pool = _FakeMCPPool()
        config = make_config()
        config["_mcp_pool"] = pool

        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", config)
        assert result.returncode == 0
        assert pool.dispatched == [("mcp__proxy", {"op": "list"})]

    @patch("urllib.request.urlopen")
    def test_broken_pool_degrades_to_native_tools(self, mock_urlopen, logger, temp_dir):
        """池获取工具定义抛异常 → 只用原生工具（降级语义保持）"""
        mock_urlopen.return_value = MockResponse(anthropic_response(text="完成"))

        class _BrokenPool:
            def proxy_definitions(self):
                raise RuntimeError("池故障")

            def tool_definitions(self):
                raise RuntimeError("池故障")

        config = make_config()
        config["_mcp_pool"] = _BrokenPool()

        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", config)
        assert result.returncode == 0

        tool_names = [t["name"] for t in json.loads(mock_urlopen.call_args_list[0][0][0].data)["tools"]]
        assert "Read" in tool_names
        assert not any(n.startswith("mcp__") for n in tool_names)


class TestStuckAttribution:
    """stuck 归因：最小 n-gram 模式 + 涉及文件 + 建议策略（触发逻辑不变）"""

    @patch("urllib.request.urlopen")
    def test_read_write_loop_attribution(self, mock_urlopen, logger, temp_dir):
        """Read→Edit→Edit 读-写循环触发 stuck → 归因含工具对与文件名，建议先跑验证"""
        mock_urlopen.side_effect = [
            # turn1: Read a.py
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Read", "input": {"file_path": "a.py"},
            }])),
            # turn2: Edit a.py (repeat=1)
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t2", "name": "Edit",
                "input": {"file_path": "a.py", "old_string": "x", "new_string": "y"},
            }])),
            # turn3: Edit a.py 同参数 (repeat=2)
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t3", "name": "Edit",
                "input": {"file_path": "a.py", "old_string": "x", "new_string": "y"},
            }])),
            # turn4: Read a.py（repeat 重置）
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t4", "name": "Read", "input": {"file_path": "a.py"},
            }])),
            # turn5: Edit a.py (repeat=1)
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t5", "name": "Edit",
                "input": {"file_path": "a.py", "old_string": "x", "new_string": "y"},
            }])),
            # turn6: Edit a.py (repeat=2)
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t6", "name": "Edit",
                "input": {"file_path": "a.py", "old_string": "x", "new_string": "y"},
            }])),
            # turn7: Edit a.py (repeat=3 ≥ 阈值 → 注入带归因的提醒)
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t7", "name": "Edit",
                "input": {"file_path": "a.py", "old_string": "x", "new_string": "y"},
            }])),
            # turn8: 仍重复 (repeat=4 > 阈值 → 判定卡死)
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t8", "name": "Edit",
                "input": {"file_path": "a.py", "old_string": "x", "new_string": "y"},
            }])),
        ]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", make_config())
        assert result.returncode == 1

        # 归因注入提醒消息（第 7 轮注入，第 8 轮请求中可见）
        eighth_req = mock_urlopen.call_args_list[7][0][0]
        payload = json.loads(eighth_req.data)
        user_texts = [m["content"] for m in payload["messages"]
                      if m["role"] == "user" and isinstance(m["content"], str)]
        nudge = next(t for t in user_texts if "stuck 归因" in t)
        assert "Edit→Edit" in nudge         # 最小 n-gram 重复片段（工具序列模式）
        assert "a.py" in nudge                # 涉及文件
        assert "先运行验证/测试" in nudge      # 读-写循环建议

    @patch("urllib.request.urlopen")
    def test_pure_read_loop_advice(self, mock_urlopen, logger, temp_dir):
        """纯读循环 → 建议放宽检索关键词/换检索词"""
        mock_urlopen.return_value = MockResponse(anthropic_response(tool_calls=[{
            "id": "t1", "name": "Read", "input": {"file_path": "same.txt"},
        }]))
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", make_config())
        assert result.returncode == 1

        # 提醒消息含归因：建议为放宽检索
        last_req = mock_urlopen.call_args_list[-1][0][0]
        payload = json.loads(last_req.data)
        user_texts = [m["content"] for m in payload["messages"]
                      if m["role"] == "user" and isinstance(m["content"], str)]
        nudge = next(t for t in user_texts if "stuck 归因" in t)
        assert "放宽检索关键词" in nudge
        assert "same.txt" in nudge

        # loop result（metering 汇总事件）新增嵌套键，既有键语义不变
        summary = json.loads((temp_dir / "metering.jsonl").read_text(
            encoding="utf-8").strip().splitlines()[-1]) \
            if (temp_dir / "metering.jsonl").exists() else None
        assert summary is None  # 未配置 metering_path 时不写文件（既有行为）

    @patch("urllib.request.urlopen")
    def test_below_threshold_no_attribution(self, mock_urlopen, logger, temp_dir):
        """未达 stuck 阈值 → result（metering 汇总）中无归因字段"""
        metering = temp_dir / "metering.jsonl"
        config = make_config(_metering_path=str(metering),
                             agent_loop={"stuck_repeat_threshold": 5})
        mock_urlopen.side_effect = [
            MockResponse(anthropic_response(tool_calls=[{
                "id": "t1", "name": "Read", "input": {"file_path": "same.txt"},
            }])) for _ in range(4)
        ] + [MockResponse(anthropic_response(text="完成"))]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", config)
        assert result.returncode == 0

        summary = json.loads(metering.read_text(encoding="utf-8").strip().splitlines()[-1])
        assert "stuck_attribution" not in summary
        assert summary["stuck_detected"] is False

    @patch("urllib.request.urlopen")
    def test_short_history_no_false_positive(self, mock_urlopen, logger, temp_dir):
        """调用序列不足 8 次（滚动窗口未满）→ 不误报归因"""
        mock_urlopen.side_effect = [
            # 5 次互不相同的调用（窗口未满 8）+ 完成
            MockResponse(anthropic_response(tool_calls=[{
                "id": f"t{i}", "name": "Read", "input": {"file_path": f"f{i}.txt"},
            }])) for i in range(5)
        ] + [MockResponse(anthropic_response(text="完成"))]
        loop = AgentLoop(logger)
        result = loop.run("任务", temp_dir, make_route(), "key", make_config())
        assert result.returncode == 0

        # 全程无 stuck 提醒注入（请求中不出现归因文本）
        for call in mock_urlopen.call_args_list:
            payload = json.loads(call[0][0].data)
            texts = [m["content"] for m in payload["messages"]
                     if m["role"] == "user" and isinstance(m["content"], str)]
            assert not any("stuck 归因" in t for t in texts)

        # 纯函数层面：短序列不误报，长序列正常提取模式
        assert attribute_stuck([])["pattern"] == ""
        assert attribute_stuck([("Read", "{}")])["pattern"] == ""  # 不足 n-gram 不提取
        assert attribute_stuck([("Read", "{}"), ("Edit", "{}")])["pattern"] == "Read→Edit"
        assert attribute_stuck([("Read", "{}"), ("Edit", "{}"), ("Edit", "{}")])["pattern"] \
            == "Edit→Edit"
