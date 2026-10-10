"""测试消息队列模块"""

import json
import pytest
from unittest.mock import MagicMock, patch

from src.message_queue import (
    push_event,
    push_jira_event,
    pop_event_async,
    pop_jira_event_async,
    EVENT_QUEUE_KEY,
    JIRA_EVENT_QUEUE_KEY,
)


class TestPushEvent:
    """测试推送事件"""

    def test_push_event_success(self):
        mock_redis = MagicMock()
        mock_redis.rpush.return_value = 1

        result = push_event(mock_redis, "message", {"chat_id": "oc_123"})
        assert result is True
        mock_redis.rpush.assert_called_once()
        args = mock_redis.rpush.call_args[0]
        assert args[0] == EVENT_QUEUE_KEY
        payload = json.loads(args[1])
        assert payload["type"] == "message"
        assert payload["data"]["chat_id"] == "oc_123"

    def test_push_event_redis_error(self):
        mock_redis = MagicMock()
        mock_redis.rpush.side_effect = Exception("Redis error")

        result = push_event(mock_redis, "message", {})
        assert result is False

    def test_push_jira_event(self):
        mock_redis = MagicMock()
        result = push_jira_event(mock_redis, "jira:issue_created", {"issue": {"key": "TEST-1"}})
        assert result is True
        args = mock_redis.rpush.call_args[0]
        assert args[0] == JIRA_EVENT_QUEUE_KEY


@pytest.mark.asyncio
class TestPopEventAsync:
    """测试异步弹出事件"""

    async def test_pop_event_success(self):
        mock_redis = MagicMock()
        payload = json.dumps({"type": "message", "data": {"chat_id": "oc_123"}})
        mock_redis.blpop.return_value = (EVENT_QUEUE_KEY, payload.encode())

        result = await pop_event_async(mock_redis)
        assert result is not None
        assert result["type"] == "message"
        assert result["data"]["chat_id"] == "oc_123"

    async def test_pop_event_timeout(self):
        mock_redis = MagicMock()
        mock_redis.blpop.return_value = None

        result = await pop_event_async(mock_redis, timeout=1)
        assert result is None

    async def test_pop_jira_event(self):
        mock_redis = MagicMock()
        mock_redis.blpop.return_value = None

        result = await pop_jira_event_async(mock_redis)
        assert result is None

    async def test_pop_event_error(self):
        mock_redis = MagicMock()
        mock_redis.blpop.side_effect = Exception("Connection lost")

        result = await pop_event_async(mock_redis)
        assert result is None
