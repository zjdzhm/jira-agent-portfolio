"""
健康检查 HTTP 服务
轻量级 asyncio HTTP server，供 K8s liveness/readiness probe 使用。
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from aiohttp import web

logger = logging.getLogger(__name__)


@dataclass
class BotStatus:
    """机器人运行状态"""
    ws_connected: bool = False
    scheduler_active: bool = False
    reports_scheduled: int = 0
    messages_processed: int = 0
    uptime_seconds: float = 0.0
    start_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class HealthServer:
    """健康检查 HTTP 服务器"""

    def __init__(self, host: str = "0.0.0.0", port: int = 8080):
        self._host = host
        self._port = port
        self._status = BotStatus()
        self._app = web.Application()
        self._runner: web.AppRunner = None  # type: ignore
        self._setup_routes()

    def _setup_routes(self):
        self._app.router.add_get("/health", self._handle_health)
        self._app.router.add_get("/ready", self._handle_ready)

    async def _handle_health(self, request: web.Request) -> web.Response:
        """存活检查 - 只要进程活着就返回 200"""
        return web.json_response({
            "status": "ok",
            "ws_connected": self._status.ws_connected,
            "scheduler_active": self._status.scheduler_active,
            "uptime": round(self._status.uptime_seconds, 1),
        })

    async def _handle_ready(self, request: web.Request) -> web.Response:
        """就绪检查 - WS 连接和调度器都就绪时才返回 200"""
        self._status.uptime_seconds = (
            datetime.now(timezone.utc) - self._status.start_time
        ).total_seconds()

        if not self._status.ws_connected:
            return web.json_response(
                {"status": "not_ready", "reason": "ws_not_connected"},
                status=503,
            )

        return web.json_response({
            "status": "ready",
            "ws_connected": True,
            "scheduler_active": self._status.scheduler_active,
            "reports_scheduled": self._status.reports_scheduled,
            "messages_processed": self._status.messages_processed,
            "uptime": round(self._status.uptime_seconds, 1),
        })

    async def start(self):
        """启动 HTTP 服务"""
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._host, self._port)
        await site.start()
        logger.info(
            "Health server started on %s:%s", self._host, self._port
        )

    async def stop(self):
        """停止 HTTP 服务"""
        if self._runner:
            await self._runner.cleanup()
            logger.info("Health server stopped")

    @property
    def status(self) -> BotStatus:
        return self._status
