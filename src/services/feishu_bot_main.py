"""
feishu-bot 服务入口
WebSocket 长连接 + APScheduler 报告调度器 + 健康检查 HTTP 服务
"""

import asyncio
import logging
import os
import signal
import sys
from datetime import datetime, timezone
from typing import Optional

import redis as redis_lib

from lark_oapi.channel import FeishuChannel, Events

from src.config import BotConfig
from src.feishu_client import FeishuClient
from src.feishu_channel import FormAwareFeishuChannel, card_action_arguments
from src.jira_client import JiraClient, JiraClientError
from src.site_config import SiteConfig
from src.user_mapper import UserMapper
from src.report_config import ReportConfig
from src.report_generator import ReportGenerator

from src.handlers import BotHandlers
from src.health_server import HealthServer

logger = logging.getLogger(__name__)


class ReportScheduler:
    """
    报告调度器
    使用 APScheduler 管理定时报告任务。
    """

    def __init__(
        self,
        config: BotConfig,
        redis_client: redis_lib.Redis,
        report_config: ReportConfig,
        report_generator: ReportGenerator,
        create_flow_manager=None,
        feishu_client=None,
    ):
        self._config = config
        self._redis = redis_client
        self._report_config = report_config
        self._report_generator = report_generator
        self._create_flow = create_flow_manager
        self._feishu = feishu_client
        self._scheduler = None
        self._sync_task: Optional[asyncio.Task] = None

    async def start(self):
        """启动调度器"""
        try:
            from apscheduler.schedulers.asyncio import AsyncIOScheduler

            # 报告配置保存在 Redis，启动时会重新注册。调度任务本身使用
            # 内存存储，避免序列化包含客户端锁的绑定异步方法。
            self._scheduler = AsyncIOScheduler(
                timezone=self._config.report_timezone,
            )

            # 加载现有报告
            await self._sync_reports()

            # 注册每晚「未完成创建」提醒扫描
            self._register_create_reminder()
            self._scheduler.start()
            logger.info("Report scheduler started")

            # 定时同步配置（每 N 秒检查 Redis 变更）
            self._sync_task = asyncio.create_task(
                self._sync_loop()
            )

        except ImportError:
            logger.warning(
                "APScheduler not installed, report scheduling disabled"
            )
        except Exception as e:
            logger.error("Failed to start scheduler: %s", e)

    async def stop(self):
        """停止调度器"""
        if self._sync_task:
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass

        if self._scheduler:
            # 等待正在执行的报告完成（最多 30 秒）
            self._scheduler.shutdown(wait=True)
            logger.info("Report scheduler stopped")

    async def _sync_reports(self):
        """从 Redis 加载所有启用的报告到调度器"""
        if not self._scheduler:
            return

        reports = self._report_config.list_enabled_reports()
        scheduled_count = 0

        for report in reports:
            report_id = report.get("id", "")
            cron = report.get("schedule", "")
            job_id = f"report_{report_id}"

            # 移除已有 job（更新场景）
            try:
                self._scheduler.remove_job(job_id)
            except Exception:
                pass

            # 添加 job
            try:
                self._scheduler.add_job(
                    self._execute_report,
                    trigger="cron",
                    id=job_id,
                    name=report.get("name", ""),
                    replace_existing=True,
                    **self._parse_cron(cron),
                    args=[report_id],
                )
                scheduled_count += 1
                logger.info(
                    "Scheduled report %s (%s) at %s",
                    report_id, report.get("name"), cron,
                )
            except Exception as e:
                logger.error(
                    "Failed to schedule report %s: %s", report_id, e,
                )

        logger.info(
            "Scheduler: %d/%d reports loaded",
            scheduled_count, len(reports),
        )

    def _parse_cron(self, cron_expr: str) -> dict:
        """解析 cron 表达式为 APScheduler 参数"""
        parts = cron_expr.strip().split()
        if len(parts) != 5:
            logger.warning("Invalid cron: %s", cron_expr)
            return {}

        field_names = [
            "minute", "hour", "day", "month", "day_of_week"
        ]
        result = {}
        for name, value in zip(field_names, parts):
            if value == "*":
                result[name] = "*"
            else:
                result[name] = value
        return result

    async def _sync_loop(self):
        """定时同步配置变更"""
        interval = max(60, self._config.scheduler_sync_interval)
        while True:
            await asyncio.sleep(interval)
            try:
                await self._sync_reports()
            except Exception as e:
                logger.error("Report sync failed: %s", e)

    async def _execute_report(self, report_id: str):
        """执行报告生成（由 APScheduler 触发）"""
        logger.info("Executing report: %s", report_id)
        try:
            success = await self._report_generator.generate_and_send(report_id)
            if success:
                logger.info("Report %s executed successfully", report_id)
            else:
                logger.warning("Report %s execution failed", report_id)
        except Exception as e:
            logger.error(
                "Report %s execution error: %s",
                report_id, e, exc_info=True,
            )

    # ── 「未完成创建」每晚提醒 ──

    def _register_create_reminder(self):
        """注册每晚扫描「未完成创建」的 cron job。"""
        if not self._config.agent_config.create_reminder_enabled:
            logger.info("Create reminder disabled, skip")
            return
        if not self._create_flow or not self._scheduler:
            return
        try:
            hh, mm = self._parse_time(self._config.agent_config.create_reminder_time)
            self._scheduler.add_job(
                self._scan_unfinished_creations,
                trigger="cron",
                id="create_reminder_scan",
                hour=hh,
                minute=mm,
                replace_existing=True,
                name="未完成创建提醒扫描",
            )
            logger.info(
                "Create reminder scan scheduled at %02d:%02d (%s)",
                hh, mm, self._config.report_timezone,
            )
        except Exception as e:
            logger.error("Failed to schedule create reminder scan: %s", e)

    @staticmethod
    def _parse_time(time_str: str) -> tuple[int, int]:
        """解析 "HH:MM" / "HH" 为 (hour, minute)，非法时回退 20:00"""
        default = (20, 0)
        try:
            s = str(time_str or "").strip()
            if ":" in s:
                parts = s.split(":")
                h = int(parts[0])
                m = int(parts[1])
            else:
                h = int(s)
                m = 0
            if not (0 <= h <= 23 and 0 <= m <= 59):
                return default
            return h, m
        except (ValueError, IndexError):
            return default

    async def _scan_unfinished_creations(self):
        """扫描所有「未完成创建」会话，私信提醒发起用户。"""
        from datetime import date

        cfg = self._config.agent_config
        if not cfg.create_reminder_enabled or not self._create_flow:
            return

        today = date.today().isoformat()
        if not self._create_flow.acquire_scan_lock(today):
            logger.info("Create reminder scan skipped: another instance holds lock")
            return

        pending = self._create_flow.list_pending()
        logger.info(
            "Create reminder scan: %d unfinished creation(s) found", len(pending),
        )
        if not pending:
            return

        feishu = self._feishu
        if feishu is None:
            logger.warning("Feishu client unavailable for create reminder")
            return

        for rec in pending:
            open_id = rec.get("open_id", "")
            chat_id = rec.get("chat_id", "")
            already = rec.get("reminded_date", "")
            if not open_id:
                continue
            if already == today:
                continue
            try:
                current = self._create_flow.get(open_id, chat_id) or {}
                if (current.get("status") != "in_progress"
                        or current.get("started_at") != rec.get("started_at")):
                    continue
                self._send_create_reminder(feishu, open_id, chat_id, rec)
                self._create_flow.mark_reminded(rec, today)
            except Exception as e:
                logger.error(
                    "Failed to send create reminder to %s: %s", open_id, e,
                )

    def _send_create_reminder(self, feishu, open_id: str, chat_id: str,
                             record: dict):
        """私信提醒用户完成尚未提交的 Jira 创建流程。"""
        project_key = record.get("project_key", "")
        msg = (
            "😊 提醒您有未完成的 Jira 创建\n\n"
            "您之前通过对话创建 Jira 事项，但还没有完成。"
        )
        if project_key:
            msg += f"\n当前选择的项目：{project_key}"
        msg += (
            "\n\n请回到发起建单的原对话继续补充信息；"
            "如已放弃，请在原对话发送 /新对话 清理本次草稿（群内需 @机器人）。"
            "在其他对话回复不会清理原对话的草稿。"
        )
        feishu.send_text(open_id, msg, receive_id_type="open_id")
        logger.info("Create reminder sent to %s (project=%s)", open_id, project_key)


class FeishuBotApp:
    """飞书 Bot 应用"""

    def __init__(self, config: BotConfig):
        self._config = config
        self._redis: Optional[redis_lib.Redis] = None
        self._channel: Optional[FeishuChannel] = None
        self._health_server: Optional[HealthServer] = None
        self._scheduler: Optional[ReportScheduler] = None
        self._setup_logging()

    def _setup_logging(self):
        logging.basicConfig(
            level=getattr(logging, self._config.log_level.upper(), logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )

    def _handle_bot_menu(self, data, feishu_client, bot_handlers=None):
        """处理 bot 菜单点击事件"""
        try:
            event_data = getattr(data, 'event', {}) or {}
            event_key = event_data.get('event_key', '') if isinstance(event_data, dict) else ''
            operator = event_data.get('operator', {}) if isinstance(event_data, dict) else {}
            open_id = ''
            if isinstance(operator, dict):
                oid = operator.get('operator_id', {})
                if isinstance(oid, dict):
                    open_id = oid.get('open_id', '')
            logger.info("Bot menu clicked: event_key=%s open_id=%s", event_key, open_id)

            if event_key in {'SearchJira', 'MyJira'}:
                if bot_handlers:
                    bot_handlers.handle_bot_menu(event_key, open_id)
                else:
                    feishu_client.send_text(open_id, "暂时无法查询，请稍后再试", receive_id_type="open_id")
            elif event_key == 'CreateJiraDraft':
                feishu_client.send_text(
                    open_id,
                    "📝 创建 Jira Issue 功能开发中，敬请期待...",
                    receive_id_type="open_id",
                )
        except Exception as e:
            logger.error("Failed to handle bot menu: %s", e, exc_info=True)

    def _init_redis(self) -> redis_lib.Redis:
        """初始化 Redis 连接 + 实例锁"""
        client = redis_lib.from_url(
            self._config.redis_url,
            decode_responses=False,
        )
        client.ping()
        logger.info("Redis connected: %s", self._config.redis_url)

        # 尝试获取分布式锁，防止同一 app_id 的多实例冲突
        lock_key = "feishu:bot:instance_lock"
        locked = client.setnx(lock_key, "1")
        if not locked:
            logger.warning(
                "Detected another bot instance already running "
                "(Redis lock '%s' exists). "
                "Feishu only allows ONE WebSocket connection per app_id.",
                lock_key,
            )
        else:
            # 设置锁过期时间（防止崩溃后锁残留）
            client.expire(lock_key, 120)
            logger.info("Instance lock acquired (expires in 120s)")

        return client

    async def _build_app(self):
        """构建应用组件"""
        # Redis
        self._redis = self._init_redis()

        # 共享服务
        feishu_client = FeishuClient(self._config)
        try:
            jira_client = JiraClient(self._config)
        except JiraClientError as e:
            logger.fatal("Jira connection failed: %s", e)
            sys.exit(1)

        site_config = SiteConfig(self._config, self._redis)
        user_mapper = UserMapper(
            self._config, feishu_client, jira_client, self._redis,
        )
        report_config = ReportConfig(self._config, self._redis)
        report_generator = ReportGenerator(
            self._config, jira_client, feishu_client, report_config,
        )

        # 健康检查服务
        self._health_server = HealthServer(
            host="0.0.0.0",
            port=self._config.health_port,
        )
        await self._health_server.start()

        # Channel - 注意: FeishuChannel 在 __init__ 中会触发 _build_dispatcher
        # 我们需要在注册 handler 之前构造它
        LarkFeishuChannel = FormAwareFeishuChannel

        # 创建 channel 实例，但先不连接
        self._channel = LarkFeishuChannel(
            app_id=self._config.feishu_app_id,
            app_secret=self._config.feishu_app_secret,
            encrypt_key=self._config.feishu_encrypt_key or None,
            verification_token=self._config.feishu_verification_token or None,
        )

        # 注册事件处理器
        bot_handlers = BotHandlers(
            self._config, feishu_client, jira_client,
            site_config, user_mapper,
            self._health_server.status,
        )

        self._channel.on(Events.MESSAGE, bot_handlers.on_message)
        self._channel.on(
            Events.CARD_ACTION,
            lambda event: bot_handlers.on_card_action(**card_action_arguments(event)),
        )
        self._channel.on(Events.BOT_ADDED, bot_handlers.on_bot_added)

        self._channel.on(Events.RECONNECTING, lambda: logger.warning("WS reconnecting..."))

        # 注册自定义事件：bot 菜单点击 (application.bot.menu_v6)
        # 重写 _build_dispatcher 方法注入菜单事件处理器
        # （start() 中会调用此方法，确保内部 dispatcher 包含我们的处理器）
        try:
            from lark_oapi.event.dispatcher_handler import CustomizedEventProcessor
            _orig_build = LarkFeishuChannel._build_dispatcher

            def _patched_build(self_ch):
                b = _orig_build(self_ch)
                # _orig_build 返回已 build() 的 EventDispatcherHandler
                # 直接往 _processorMap 注入菜单事件
                try:
                    pm = getattr(b, '_processorMap', None)
                    if pm is not None and "p2.application.bot.menu_v6" not in pm:
                        pm["p2.application.bot.menu_v6"] = CustomizedEventProcessor(
                            lambda data: self._handle_bot_menu(data, feishu_client, bot_handlers)
                        )
                        logger.info("Menu event processor registered")
                except Exception as e:
                    logger.warning("Menu inject failed: %s", e)
                return b

            LarkFeishuChannel._build_dispatcher = _patched_build
            logger.info("Menu patch applied to _build_dispatcher")
        except Exception as e:
            logger.warning("Failed to patch _build_dispatcher: %s", e)
        self._channel.on(Events.RECONNECTED, lambda: [
            logger.info("WS reconnected!"),
            setattr(self._health_server.status, 'ws_connected', True),
            bot_handlers.reset_ready(),
        ])
        def _on_reject(err):
            reason = getattr(err, 'reason', '')
            if reason == 'policy_no_mention':
                logger.info("群消息未 @机器人（忽略）: %s", err)
            else:
                logger.error("WS connection rejected (可能有另一个实例在运行): %s", err)
        self._channel.on(Events.REJECT, _on_reject)
        self._channel.on(Events.ERROR, lambda err: logger.error("Channel error: %s", err))

        # 报告调度器
        from src.agent.session import CreateFlowManager
        create_flow_mgr = CreateFlowManager(
            self._config.redis_url,
            ttl=self._config.agent_config.agent_session_ttl,
        )
        self._scheduler = ReportScheduler(
            self._config, self._redis,
            report_config, report_generator,
            create_flow_manager=create_flow_mgr,
            feishu_client=feishu_client,
        )
        await self._scheduler.start()
        self._health_server.status.scheduler_active = True

        logger.info("FeishuBotApp initialized")

    async def run(self):
        """运行应用"""
        await self._build_app()

        # 设置信号处理
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(
                sig,
                lambda: asyncio.create_task(self._shutdown(sig)),
            )

        # 更新 WS 连接状态
        self._health_server.status.ws_connected = True

        logger.info("Connecting to Feishu WebSocket...")
        try:
            # 连接 WS（阻塞直到断开）
            await self._channel.connect()
        except Exception as e:
            logger.error("WebSocket connection error: %s", e)
        finally:
            self._health_server.status.ws_connected = False
            await self._shutdown(signal.SIGTERM)

    async def _shutdown(self, sig=None):
        """优雅关闭"""
        sig_name = signal.Signals(sig).name if sig else "USER"
        logger.info("Received %s, shutting down gracefully...", sig_name)

        # 1. 停止调度器（等待进行中的报告完成）
        if self._scheduler:
            await self._scheduler.stop()
            self._health_server.status.scheduler_active = False

        # 2. 断开 WS 连接
        if self._channel:
            try:
                await self._channel.disconnect()
                self._health_server.status.ws_connected = False
                logger.info("WebSocket disconnected")
            except Exception as e:
                logger.debug("Disconnect error: %s", e)

        # 3. 停止健康检查
        if self._health_server:
            await self._health_server.stop()

        # 4. 释放实例锁
        if self._redis:
            self._redis.delete("feishu:bot:instance_lock")
            self._redis.close()

        logger.info("Shutdown complete")
        sys.exit(0)


def main():
    """启动入口"""
    config = BotConfig.from_env()
    errors = config.validate()
    if errors:
        logger = logging.getLogger(__name__)
        logger.fatal(
            "Missing required configuration: %s", ", ".join(errors)
        )
        sys.exit(1)

    app = FeishuBotApp(config)
    asyncio.run(app.run())


if __name__ == "__main__":
    main()
