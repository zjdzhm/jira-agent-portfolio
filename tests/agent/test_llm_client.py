"""测试 LLM 客户端模块"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from src.agent.llm_client import LLMClient, LLMClientError
from src.config import AgentConfig


def make_config(**overrides):
    kwargs = dict(
        llm_api_url="https://llm.example.com/v1/chat/completions",
        llm_api_key="test-key",
        llm_model="test-model",
        llm_timeout=60,
        llm_max_tokens=2048,
    )
    kwargs.update(overrides)
    return AgentConfig(**kwargs)


class FakeResponse:
    """模拟 aiohttp ClientResponse（支持 async with）"""

    def __init__(self, status=200, json_data=None, text="", exc=None):
        self.status = status
        self._json_data = json_data
        self._text = text
        self._exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def json(self):
        return self._json_data

    async def text(self):
        return self._text


class FakeSession:
    """模拟 aiohttp ClientSession

    真实 aiohttp 的 session.post() 返回支持 async with 的
    _RequestContextManager（且非协程），因此这里用普通方法模拟。
    """

    def __init__(self, response, close_calls=None):
        self._response = response
        self._close_calls = close_calls if close_calls is not None else []
        self.captured = {}

    def post(self, url, json=None, headers=None):
        self.captured["url"] = url
        self.captured["json"] = json
        self.captured["headers"] = headers
        if isinstance(self._response, Exception):
            raise self._response
        return self._response

    async def close(self):
        self._close_calls.append(True)


@pytest.mark.asyncio
class TestLLMClient:
    @pytest.mark.parametrize("empty", [{}, {"content": None}, {"content": ""}, {"content": " \n "}])
    async def test_empty_response_retries_then_returns_answer(self, empty):
        client = LLMClient(make_config())
        answer = {"role": "assistant", "content": "已处理"}
        client._chat_once = AsyncMock(side_effect=[empty, answer])
        messages = [{"role": "user", "content": "hi"}]
        with patch("src.agent.llm_client.asyncio.sleep", new_callable=AsyncMock) as sleep:
            assert await client.chat(messages) == answer
        assert client._chat_once.await_count == 2
        assert all(call.args[0] == messages for call in client._chat_once.await_args_list)
        sleep.assert_awaited_once_with(1)

    async def test_empty_response_raises_after_two_retries(self):
        client = LLMClient(make_config())
        client._chat_once = AsyncMock(return_value={"content": ""})
        with patch("src.agent.llm_client.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with pytest.raises(LLMClientError, match="模型返回空响应"):
                await client.chat([])
        assert client._chat_once.await_count == 3
        assert [call.args[0] for call in sleep.await_args_list] == [1, 2]

    async def test_tool_call_without_text_is_not_retried(self):
        client = LLMClient(make_config())
        message = {"content": None, "tool_calls": [{"id": "call_1"}]}
        client._chat_once = AsyncMock(return_value=message)
        with patch("src.agent.llm_client.asyncio.sleep", new_callable=AsyncMock) as sleep:
            assert await client.chat([]) == message
        client._chat_once.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_api_error_is_not_retried_as_empty_content(self):
        client = LLMClient(make_config())
        client._chat_once = AsyncMock(side_effect=LLMClientError("status 400"))
        with pytest.raises(LLMClientError):
            await client.chat([])
        client._chat_once.assert_awaited_once()

    async def test_chat_success(self):
        """正常响应：返回 choices[0].message"""
        client = LLMClient(make_config())
        client._session = FakeSession(FakeResponse(
            status=200,
            json_data={
                "choices": [{"message": {"role": "assistant", "content": "你好"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        ))
        msg = await client.chat([{"role": "user", "content": "hi"}])
        assert msg["content"] == "你好"

    async def test_chat_sends_tools_and_auth(self):
        """请求应带 tools/tool_choice/Authorization header"""
        session = FakeSession(FakeResponse(
            status=200,
            json_data={
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            },
        ))
        client = LLMClient(make_config())
        client._session = session

        tools = [{"type": "function", "function": {"name": "get_issue"}}]
        await client.chat([{"role": "user", "content": "hi"}], tools=tools)

        assert session.captured["url"] == "https://llm.example.com/v1/chat/completions"
        assert session.captured["headers"]["Authorization"] == "Bearer test-key"
        assert session.captured["json"]["model"] == "test-model"
        assert session.captured["json"]["tools"] == tools
        assert session.captured["json"]["tool_choice"] == "auto"

    async def test_chat_http_error(self):
        """4xx 应抛 LLMClientError"""
        client = LLMClient(make_config())
        client._session = FakeSession(FakeResponse(status=500, text="boom"))
        with pytest.raises(LLMClientError):
            await client.chat([{"role": "user", "content": "hi"}])

    async def test_chat_no_choices(self):
        """无 choices 应抛 LLMClientError"""
        client = LLMClient(make_config())
        client._session = FakeSession(FakeResponse(
            status=200, json_data={"choices": []},
        ))
        with pytest.raises(LLMClientError):
            await client.chat([{"role": "user", "content": "hi"}])

    async def test_chat_timeout(self):
        """超时应抛 asyncio.TimeoutError"""
        client = LLMClient(make_config())
        client._session = FakeSession(asyncio.TimeoutError())
        with pytest.raises(asyncio.TimeoutError):
            await client.chat([{"role": "user", "content": "hi"}])

    async def test_chat_no_url(self):
        """未配置 API URL 应报错"""
        client = LLMClient(make_config(llm_api_url=""))
        with pytest.raises(LLMClientError):
            await client.chat([{"role": "user", "content": "hi"}])

    async def test_close(self):
        client = LLMClient(make_config())
        close_calls = []
        client._session = FakeSession(FakeResponse(), close_calls=close_calls)
        await client.close()
        assert close_calls == [True]
        assert client._session is None
