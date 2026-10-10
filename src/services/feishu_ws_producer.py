"""
feishu-ws 生产者服务
仅负责飞书 WebSocket 长连接，接收事件后放入 Redis 消息队列。
不包含任何业务处理逻辑，更新业务代码时不影响消息接收。
"""

import asyncio
import json
import logging
import os
import signal
import sys
from datetime import datetime, timezone
from typing import Optional

import redis as redis_lib

from lark_oapi.channel import FeishuChannel, Events

from src.config import BotConfig
from src.feishu_channel import FormAwareFeishuChannel, card_action_arguments
from src.message_queue import push_event

logger = logging.getLogger(__name__)

# 非文本消息类型 → 中文描述（content_text 为空时的占位，避免消息被静默丢弃）
_MSG_TYPE_LABELS = {
    "image": "图片",
    "audio": "语音",
    "media": "视频",
    "video": "视频",
    "file": "文件",
    "sticker": "表情",
    "emoji": "表情",
    "location": "位置",
    "vote": "投票",
    "todo": "待办",
    "calendar": "日程",
    "share_chat": "群聊分享",
    "share_user": "用户分享",
    "merge_forward": "合并转发",
    "system": "系统",
    "interactive": "卡片",
}


def _extract_post_text(content) -> str:
    """从 post（富文本）消息的 content 中提取纯文本。

    飞书 post 消息有两种结构：
    - 带 locale：{"zh_cn": {"title": ..., "content": [[...]]}}
    - 不带 locale：{"title": ..., "content": [[...]]}
    lark-oapi 1.6.1 只解析带 locale 的结构，这里兜底处理两种。
    按段落换行拼接，保留用户输入的多行结构。
    """
    try:
        data = json.loads(content) if isinstance(content, str) else content
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    # 先找带 "content" 键的子文档（locale 包装），否则用顶层
    doc = None
    for v in data.values():
        if isinstance(v, dict) and "content" in v:
            doc = v
            break
    if doc is None and isinstance(data.get("content"), list):
        doc = data
    if not doc:
        return ""
    lines = []
    for para in doc.get("content") or []:
        chunks = []
        for el in para or []:
            if not isinstance(el, dict):
                continue
            tag = el.get("tag")
            if tag == "text":
                chunks.append(el.get("text") or "")
            elif tag == "a":
                chunks.append(" ".join(filter(None, [el.get("text"), el.get("href")])))
            elif tag == "at":
                nm = el.get("user_name") or el.get("user_id") or ""
                chunks.append(f"@{nm}" if nm else "@")
            elif tag == "img":
                chunks.append("[图片]")
            elif tag == "media":
                chunks.append("[视频]")
            elif tag == "emotion":
                chunks.append(f":{el.get('emoji_type') or '表情'}:")
        lines.append("".join(chunks))
    return "\n".join(lines)


def _extract_content_text(msg) -> str:
    """提取消息纯文本：SDK content_text 为空时兜底解析 post 富文本。"""
    content_text = getattr(msg, "content_text", "") or ""
    if content_text:
        return content_text
    raw = getattr(msg, "raw", {}) or {}
    if raw.get("message_type") != "post":
        return ""
    return _extract_post_text(raw.get("content") or "")


class FeishuWsProducer:
    """飞书 WS 连接生产者"""

    def __init__(self, config: BotConfig):
        self._config = config
        self._redis: Optional[redis_lib.Redis] = None
        self._channel: Optional[FeishuChannel] = None
        self._health_server: Optional = None
        self._setup_logging()
        # WS 连接状态
        self._ws_connected = False
        self._start_time = datetime.now(timezone.utc)

    def _setup_logging(self):
        logging.basicConfig(
            level=getattr(
                logging, self._config.log_level.upper(), logging.INFO
            ),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )

    def _init_redis(self) -> redis_lib.Redis:
        """初始化 Redis 连接 + 实例锁"""
        client = redis_lib.from_url(
            self._config.redis_url,
            decode_responses=False,
        )
        client.ping()
        logger.info("Redis connected: %s", self._config.redis_url)
        return client

    # ── 事件处理：仅负责序列化并推入队列 ──

    def _on_message(self, msg):
        """处理收到的消息事件 → 推入队列"""
        try:
            chat_id = getattr(msg, 'chat_id', '')
            chat_type = getattr(msg, 'chat_type', '') or ''
            # SDK 展平失败（如无 locale 包装的 post 富文本）时兜底提取
            content_text = _extract_content_text(msg)
            if not content_text:
                # 非文本消息（图片/文件/语音等）→ 占位描述，保证消息不被静默丢弃
                raw = getattr(msg, 'raw', {}) or {}
                msg_type = raw.get("message_type") or ""
                label = _MSG_TYPE_LABELS.get(msg_type, msg_type or "未知")
                content_text = f"[{label}消息]"
            sender = getattr(msg, 'sender', None)
            sender_open_id = getattr(sender, 'open_id', '') if sender else ''
            raw = getattr(msg, 'raw', {}) or {}
            raw_mentions = raw.get("mentions") or []
            message_id = getattr(msg, 'message_id', '')

            event_data = {
                "chat_id": chat_id,
                "chat_type": chat_type,
                "content_text": content_text,
                "sender_open_id": sender_open_id,
                "raw_mentions": self._serialize_mentions(raw_mentions),
                "message_id": message_id,
            }
            if push_event(self._redis, "message", event_data):
                logger.info(
                    "Queued message from %s in %s",
                    sender_open_id, chat_id,
                )
        except Exception as e:
            logger.error("Failed to queue message: %s", e, exc_info=True)

    def _on_card_action(self, event):
        """处理卡片按钮点击事件 → 推入队列"""
        try:
            event_data = card_action_arguments(event)
            if push_event(self._redis, "card_action", event_data):
                logger.info(
                    "Queued card action %s from %s",
                    event_data["action_value"].get("type", "?"),
                    event_data["operator_open_id"],
                )
        except Exception as e:
            logger.error(
                "Failed to queue card action: %s", e, exc_info=True,
            )

    def _on_bot_added(self, event):
        """处理机器人被添加事件 → 推入队列"""
        try:
            chat_id = getattr(event, 'chat_id', '')
            operator = getattr(event, 'operator', None)
            operator_open_id = (
                getattr(operator, 'open_id', '') if operator else ''
            )
            event_data = {
                "chat_id": chat_id,
                "operator_open_id": operator_open_id,
            }
            push_event(self._redis, "bot_added", event_data)
            logger.info("Queued bot_added for chat %s", chat_id)
        except Exception as e:
            logger.error(
                "Failed to queue bot_added: %s", e, exc_info=True,
            )

    def _on_bot_menu(self, data):
        """处理 bot 菜单点击事件 → 推入队列"""
        try:
            event_data_inner = {}
            if hasattr(data, 'event'):
                event_data_inner = data.event or {}
            elif isinstance(data, dict):
                event_data_inner = data.get('event', {}) or {}
            else:
                event_data_inner = getattr(data, 'event', {}) or {}

            event_key = ''
            if isinstance(event_data_inner, dict):
                event_key = event_data_inner.get('event_key', '') or ''
                operator = event_data_inner.get('operator', {}) or {}
                operator_id = operator.get('operator_id', {}) or {}
                open_id = operator_id.get('open_id', '') or ''

            event_data = {
                "event_key": event_key,
                "open_id": open_id,
            }
            if event_key:
                push_event(self._redis, "bot_menu", event_data)
                logger.info(
                    "Queued bot menu %s for %s", event_key, open_id,
                )
        except Exception as e:
            logger.error(
                "Failed to queue bot menu: %s", e, exc_info=True,
            )

    @staticmethod
    def _serialize_mentions(mentions) -> list:
        """将 mentions SDK 对象序列化为 dict 列表"""
        result = []
        for m in mentions:
            if isinstance(m, dict):
                result.append(m)
            else:
                # SDK MentionEvent 对象
                m_id = getattr(m, 'id', None) or getattr(m, 'key', None)
                m_key = getattr(m, 'key', None)
                serialized = {"key": m_key}
                if m_id:
                    if hasattr(m_id, 'open_id'):
                        serialized["id"] = {
                            "open_id": getattr(m_id, 'open_id', ''),
                        }
                    else:
                        serialized["id"] = m_id
                result.append(serialized)
        return result

    # ── 健康检查 ──

    async def _start_health_server(self):
        """启动轻量健康检查"""
        try:
            from aiohttp import web

            app = web.Application()
            app.router.add_get("/health", self._handle_health)
            app.router.add_get("/ready", self._handle_ready)

            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "0.0.0.0", self._config.health_port)
            await site.start()
            logger.info(
                "Health server started on 0.0.0.0:%s",
                self._config.health_port,
            )
            self._health_runner = runner
        except Exception as e:
            logger.warning("Health server failed to start: %s", e)

    async def _handle_health(self, request):
        """存活检查"""
        from aiohttp import web
        return web.json_response({
            "status": "ok",
            "ws_connected": self._ws_connected,
            "uptime": round(
                (datetime.now(timezone.utc) - self._start_time).total_seconds(),
                1,
            ),
        })

    async def _handle_ready(self, request):
        """就绪检查"""
        from aiohttp import web
        if not self._ws_connected:
            return web.json_response(
                {"status": "not_ready", "reason": "ws_not_connected"},
                status=503,
            )
        return web.json_response({"status": "ready", "ws_connected": True})

    async def _stop_health_server(self):
        """停止健康检查"""
        if hasattr(self, '_health_runner') and self._health_runner:
            await self._health_runner.cleanup()
            logger.info("Health server stopped")

    # ── 构建和运行 ──

    async def _build_app(self):
        """构建 producer 组件"""
        # Redis
        self._redis = self._init_redis()

        # 健康检查
        await self._start_health_server()

        # Channel - Feishu WebSocket
        LarkFeishuChannel = FormAwareFeishuChannel

        self._channel = LarkFeishuChannel(
            app_id=self._config.feishu_app_id,
            app_secret=self._config.feishu_app_secret,
            encrypt_key=self._config.feishu_encrypt_key or None,
            verification_token=self._config.feishu_verification_token or None,
        )

        # 注册事件 → 全部推入队列
        self._channel.on(Events.MESSAGE, self._on_message)
        self._channel.on(Events.CARD_ACTION, self._on_card_action)
        self._channel.on(Events.BOT_ADDED, self._on_bot_added)

        # 连接状态事件
        self._channel.on(
            Events.RECONNECTING,
            lambda: logger.warning("WS reconnecting..."),
        )
        self._channel.on(
            Events.RECONNECTED,
            lambda: [
                logger.info("WS reconnected!"),
                setattr(self, '_ws_connected', True),
            ],
        )
        self._channel.on(
            Events.REJECT,
            lambda err: logger.error("WS connection rejected: %s", err),
        )
        self._channel.on(
            Events.ERROR,
            lambda err: logger.error("Channel error: %s", err),
        )

        # 注册 bot 菜单点击事件（通过 patch _build_dispatcher）
        try:
            from lark_oapi.event.dispatcher_handler import (
                CustomizedEventProcessor,
            )

            _orig_build = LarkFeishuChannel._build_dispatcher

            def _patched_build(self_ch):
                b = _orig_build(self_ch)
                try:
                    pm = getattr(b, '_processorMap', None)
                    if (
                        pm is not None
                        and "p2.application.bot.menu_v6" not in pm
                    ):
                        pm["p2.application.bot.menu_v6"] = (
                            CustomizedEventProcessor(
                                lambda data: self._on_bot_menu(data),
                            )
                        )
                        logger.info("Menu event processor registered")
                except Exception as e:
                    logger.warning("Menu inject failed: %s", e)
                return b

            LarkFeishuChannel._build_dispatcher = _patched_build
            logger.info("Menu patch applied to _build_dispatcher")
        except Exception as e:
            logger.warning("Failed to patch _build_dispatcher: %s", e)

        logger.info("FeishuWsProducer initialized")

    async def run(self):
        """运行 producer"""
        await self._build_app()

        # 信号处理
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(
                sig,
                lambda: asyncio.create_task(self._shutdown(sig)),
            )

        self._ws_connected = True
        logger.info("Connecting to Feishu WebSocket...")
        try:
            await self._channel.connect()
        except Exception as e:
            logger.error("WebSocket connection error: %s", e)
        finally:
            self._ws_connected = False
            await self._shutdown(signal.SIGTERM)

    async def _shutdown(self, sig=None):
        """优雅关闭"""
        sig_name = signal.Signals(sig).name if sig else "USER"
        logger.info("Received %s, shutting down WS producer...", sig_name)

        if self._channel:
            try:
                await self._channel.disconnect()
                self._ws_connected = False
                logger.info("WebSocket disconnected")
            except Exception as e:
                logger.debug("Disconnect error: %s", e)

        await self._stop_health_server()

        if self._redis:
            self._redis.close()

        logger.info("WS producer shutdown complete")
        sys.exit(0)


def main():
    """启动入口"""
    config = BotConfig.from_env()
    errors = config.validate()
    if errors:
        logger = logging.getLogger(__name__)
        logger.fatal(
            "Missing required configuration: %s", ", ".join(errors),
        )
        sys.exit(1)

    app = FeishuWsProducer(config)
    asyncio.run(app.run())


if __name__ == "__main__":
    main()
