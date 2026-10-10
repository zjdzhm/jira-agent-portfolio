"""
消息队列模块
使用 Redis List 实现生产者-消费者模式。
生产者（feishu-ws / jira-webhook）将事件推入队列，
消费者（feishu-worker / jira-worker）从队列取出并处理。
提供同步和异步两种接口。
"""

import asyncio
import json
import logging
from typing import Any, Optional

import redis as redis_lib

logger = logging.getLogger(__name__)

# Redis 队列 Key
EVENT_QUEUE_KEY = "feishu:event_queue"
JIRA_EVENT_QUEUE_KEY = "jira:event_queue"


def push_event(
    redis_client: redis_lib.Redis,
    event_type: str,
    event_data: dict,
) -> bool:
    """将事件推入飞书 Redis 队列（同步，非阻塞）

    Args:
        redis_client: Redis 客户端
        event_type: 事件类型 (message, card_action, bot_added, bot_menu)
        event_data: 事件数据字典

    Returns:
        是否成功
    """
    return _push_to_queue(redis_client, EVENT_QUEUE_KEY, event_type, event_data)


def push_jira_event(
    redis_client: redis_lib.Redis,
    event_type: str,
    event_data: dict,
) -> bool:
    """将 Jira Webhook 事件推入队列（同步，非阻塞）

    Args:
        redis_client: Redis 客户端
        event_type: 事件类型 (jira:issue_created, jira:issue_updated, jira:comment_created)
        event_data: 事件数据字典

    Returns:
        是否成功
    """
    return _push_to_queue(redis_client, JIRA_EVENT_QUEUE_KEY, event_type, event_data)


def _push_to_queue(
    redis_client: redis_lib.Redis,
    queue_key: str,
    event_type: str,
    event_data: dict,
) -> bool:
    """通用：将事件推入指定 Redis 队列"""
    try:
        payload = json.dumps(
            {"type": event_type, "data": event_data},
            ensure_ascii=False,
        )
        redis_client.rpush(queue_key, payload)
        return True
    except Exception as e:
        logger.error("Failed to push event to queue %s: %s", queue_key, e)
        return False


async def pop_event_async(
    redis_client: redis_lib.Redis,
    timeout: int = 1,
) -> Optional[dict]:
    """从飞书 Redis 队列取出事件（异步，不阻塞事件循环）

    使用 asyncio.to_thread 将同步的 blpop 放到线程池中执行，
    避免阻塞 asyncio 事件循环（从而影响健康检查和调度器）。

    Args:
        redis_client: Redis 客户端
        timeout: 阻塞超时秒数

    Returns:
        事件字典 {"type": ..., "data": ...}，超时返回 None
    """
    return await _pop_from_queue_async(redis_client, EVENT_QUEUE_KEY, timeout)


async def pop_jira_event_async(
    redis_client: redis_lib.Redis,
    timeout: int = 1,
) -> Optional[dict]:
    """从 Jira Redis 队列取出事件（异步，不阻塞事件循环）"""
    return await _pop_from_queue_async(redis_client, JIRA_EVENT_QUEUE_KEY, timeout)


async def _pop_from_queue_async(
    redis_client: redis_lib.Redis,
    queue_key: str,
    timeout: int = 1,
) -> Optional[dict]:
    """通用：从指定 Redis 队列取出事件"""
    try:
        result = await asyncio.to_thread(
            redis_client.blpop, queue_key, timeout,
        )
        if result is None:
            return None
        _, payload = result
        return json.loads(payload)
    except Exception as e:
        logger.error("Failed to pop event from queue %s: %s", queue_key, e)
        return None
