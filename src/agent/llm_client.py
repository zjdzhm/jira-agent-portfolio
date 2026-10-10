"""
LLM 客户端
通过 aiohttp 调用内网 OpenAI-compatible API（/v1/chat/completions）。
异步非阻塞，避免阻塞 feishu-worker 的事件循环。
"""

import asyncio
import json
import logging
from typing import Optional

import aiohttp

from src.config import AgentConfig

logger = logging.getLogger(__name__)
MAX_RESPONSE_RETRIES = 2


class LLMClientError(Exception):
    """LLM API 调用异常"""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class LLMClient:
    """OpenAI-compatible 异步 LLM 客户端"""

    def __init__(self, config: AgentConfig):
        self._api_url = config.llm_api_url
        self._api_key = config.llm_api_key
        self._model = config.llm_model
        self._timeout = config.llm_timeout
        self._max_tokens = config.llm_max_tokens
        self._session: Optional[aiohttp.ClientSession] = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout)
            )
        return self._session

    async def close(self):
        """关闭底层连接（进程退出时调用）"""
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def chat(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        tool_choice: Optional[str] = None,
    ) -> dict:
        """临时故障、空响应和截断共用两次重试；不重新执行业务工具。"""
        for attempt in range(MAX_RESPONSE_RETRIES + 1):
            try:
                message = await self._chat_once(messages, tools, tool_choice)
                content = message.get("content")
                if message.get("tool_calls") or (isinstance(content, str) and content.strip()):
                    return message
                raise LLMClientError("模型返回空响应", retryable=True)
            except (LLMClientError, asyncio.TimeoutError,
                    aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as exc:
                if isinstance(exc, LLMClientError) and not exc.retryable:
                    raise
                if attempt == MAX_RESPONSE_RETRIES:
                    if isinstance(exc, (LLMClientError, asyncio.TimeoutError)):
                        raise
                    raise LLMClientError("模型连接失败，重试次数已耗尽") from exc
                logger.warning("LLM request retry %d/%d in %ds: %s",
                               attempt + 1, MAX_RESPONSE_RETRIES, attempt + 1,
                               type(exc).__name__)
            await asyncio.sleep(attempt + 1)

    async def _chat_once(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        tool_choice: Optional[str] = None,
    ) -> dict:
        """调用 chat/completions，返回 choices[0].message

        Args:
            messages: OpenAI 格式消息列表
            tools: OpenAI function-calling 工具定义
            tool_choice: "auto" / "none" / 具体函数名

        Returns:
            choices[0].message dict（含 content / tool_calls / role）

        Raises:
            LLMClientError: 4xx/5xx 或响应解析失败
            asyncio.TimeoutError: 请求超时
        """
        if not self._api_url:
            raise LLMClientError("LLM_API_URL 未配置")

        payload = {
            "model": self._model,
            "messages": messages,
            "max_tokens": self._max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        elif tool_choice == "none":
            payload["tool_choice"] = "none"

        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        logger.info(
            "LLM request: model=%s messages=%d tools=%d",
            self._model, len(messages), len(tools or []),
        )

        session = self._get_session()
        async with session.post(
            self._api_url, json=payload, headers=headers
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                logger.error(
                    "LLM API error: status=%d body=%s", resp.status, body[:500],
                )
                raise LLMClientError(
                    f"LLM API returned status {resp.status}",
                    retryable=resp.status in {500, 502, 503, 504},
                )
            try:
                data = await resp.json()
            except (json.JSONDecodeError, aiohttp.ContentTypeError) as exc:
                raise LLMClientError("模型返回空或无效响应", retryable=True) from exc

        if not isinstance(data, dict):
            raise LLMClientError("模型响应结构无效", retryable=True)
        choices = data.get("choices") or []
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            logger.error("LLM API returned no valid choices")
            raise LLMClientError("LLM API returned no choices", retryable=True)

        usage = data.get("usage") or {}
        if not isinstance(usage, dict):
            usage = {}
        choice = choices[0]
        message = choice.get("message") or {}
        if not isinstance(message, dict) or not isinstance(message.get("content") or "", str):
            raise LLMClientError("模型消息结构无效", retryable=True)
        logger.info(
            "LLM response: prompt_tokens=%s completion_tokens=%s finish_reason=%s content_length=%d",
            usage.get("prompt_tokens"), usage.get("completion_tokens"),
            choice.get("finish_reason"), len(message.get("content") or ""),
        )
        if choice.get("finish_reason") == "length":
            raise LLMClientError("模型输出被截断", retryable=True)
        return message
