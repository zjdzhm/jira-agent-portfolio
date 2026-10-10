"""
feishu-worker 消费者服务
从 Redis 消息队列读取事件并进行业务处理。
包含报告调度器、Jira 查询等业务逻辑。
可以独立重启而不丢失消息（消息在队列中暂存）。
"""

import asyncio
import logging
import os
import signal
import sys
from datetime import datetime, timezone
from typing import Optional

import redis as redis_lib

from src.config import BotConfig
from src.feishu_client import FeishuClient
from src.jira_client import JiraClient, JiraClientError
from src.nextcloud_client import NextcloudClient
from src.site_config import SiteConfig
from src.user_mapper import UserMapper
from src.report_config import ReportConfig
from src.report_generator import ReportGenerator
from src.handlers import BotHandlers
from src.health_server import HealthServer
from src.message_queue import EVENT_QUEUE_KEY, pop_event_async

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

            # 定时同步配置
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

            try:
                self._scheduler.remove_job(job_id)
            except Exception:
                pass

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

        field_names = ["minute", "hour", "day", "month", "day_of_week"]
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
        """注册每晚扫描「未完成创建」的 cron job。

        仅当 Agent 创建提醒开启且有状态管理器时注册。
        """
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
        """扫描所有「未完成创建」会话，私信提醒发起用户。

        通过 Redis 每日锁保证多 worker 下只有一个实例执行，
        避免重复提醒；已提醒过的不会重复（mark_reminded）。
        """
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
            # 只提醒一次：当天已提醒过则跳过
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


class FeishuWorker:
    """飞书 Worker 消费者
    从 Redis 队列读取事件并调用 BotHandlers 进行处理。
    """

    def __init__(self, config: BotConfig):
        self._config = config
        self._redis: Optional[redis_lib.Redis] = None
        self._handlers: Optional[BotHandlers] = None
        self._health_server: Optional[HealthServer] = None
        self._scheduler: Optional[ReportScheduler] = None
        self._material_runner = None
        self._material_task: Optional[asyncio.Task] = None
        # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED WORKER STATE ===
        self._historical_search_dispatcher = None
        # === HISTORICAL_SEARCH_INTEGRATION: END ADDED WORKER STATE ===
        self._running = False
        self._setup_logging()

    def _setup_logging(self):
        logging.basicConfig(
            level=getattr(
                logging, self._config.log_level.upper(), logging.INFO
            ),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )

    async def _build_app(self):
        """构建 worker 组件"""
        # Redis
        self._redis = redis_lib.from_url(
            self._config.redis_url,
            decode_responses=False,
        )
        self._redis.ping()
        logger.info("Redis connected: %s", self._config.redis_url)

        # 检查队列是否存在，不存在则创建（空列表占位）
        if not self._redis.exists(EVENT_QUEUE_KEY):
            logger.info(
                "Event queue '%s' is empty, waiting for events...",
                EVENT_QUEUE_KEY,
            )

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
        from src.material_transfer import MaterialTransferQueue, MaterialTransferRunner

        material_queue = MaterialTransferQueue(self._redis)
        self._material_runner = MaterialTransferRunner(
            material_queue, feishu_client, jira_client,
            NextcloudClient(self._config),
        )
        self._material_task = asyncio.create_task(self._material_runner.run())

        # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED WORKER STARTUP ===
        # 独立轮询长耗时检索任务，避免阻塞飞书事件消费；未配置时完全不启用。
        agent_config = self._config.agent_config
        if agent_config.historical_search_url and agent_config.historical_search_api_key:
            from src.agent.historical_search import HistoricalSearchDispatcher
            self._historical_search_dispatcher = HistoricalSearchDispatcher(
                config=self._config,
                redis_client=self._redis,
                feishu_client=feishu_client,
            )
            self._historical_search_dispatcher.start()
        # === HISTORICAL_SEARCH_INTEGRATION: END ADDED WORKER STARTUP ===

        # 健康检查服务
        self._health_server = HealthServer(
            host="0.0.0.0",
            port=self._config.health_port,
        )
        await self._health_server.start()

        # Worker 标记为就绪（它使用队列消费而非 WS 连接）
        self._health_server.status.ws_connected = True

        # 业务处理器
        self._handlers = BotHandlers(
            self._config, feishu_client, jira_client,
            site_config, user_mapper,
            self._health_server.status,
            material_transfer_queue=material_queue,
            # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED HANDLER INJECTION ===
            historical_search_dispatcher=self._historical_search_dispatcher,
            # === HISTORICAL_SEARCH_INTEGRATION: END ADDED HANDLER INJECTION ===
        )

        # 报告调度器
        report_config = ReportConfig(self._config, self._redis)
        report_generator = ReportGenerator(
            self._config, jira_client, feishu_client, report_config,
        )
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

        logger.info("FeishuWorker initialized, waiting for events...")

    async def _process_event(self, event: dict) -> bool:
        """处理单个事件

        Args:
            event: {"type": ..., "data": ...}

        Returns:
            是否成功处理
        """
        event_type = event.get("type", "")
        event_data = event.get("data", {})
        handler = self._handlers
        if not handler:
            logger.error("Handler not initialized")
            return False

        try:
            if event_type == "message":
                await handler.on_message(
                    chat_id=event_data.get("chat_id", ""),
                    content_text=event_data.get("content_text", ""),
                    sender_open_id=event_data.get("sender_open_id", ""),
                    raw_mentions=event_data.get("raw_mentions", []),
                    message_id=event_data.get("message_id"),
                    chat_type=event_data.get("chat_type", ""),
                )

            elif event_type == "card_action":
                await handler.on_card_action(
                    action_value=event_data.get("action_value", {}),
                    form_value=event_data.get("form_value", {}),
                    operator_open_id=event_data.get("operator_open_id", ""),
                    chat_id=event_data.get("chat_id", ""),
                    message_id=event_data.get("message_id"),
                )

            elif event_type == "bot_added":
                handler.on_bot_added(
                    chat_id=event_data.get("chat_id", ""),
                    operator_open_id=event_data.get("operator_open_id", ""),
                )

            elif event_type == "bot_menu":
                handler.handle_bot_menu(
                    event_key=event_data.get("event_key", ""),
                    open_id=event_data.get("open_id", ""),
                )

            else:
                logger.warning("Unknown event type: %s", event_type)
                return False

            return True

        except Exception as e:
            logger.error(
                "Failed to process %s event: %s",
                event_type, e, exc_info=True,
            )
            return False

    async def _consume_loop(self):
        """消费循环：持续从 Redis 读取并处理事件"""
        self._running = True
        empty_polls = 0

        while self._running:
            event = await pop_event_async(self._redis, timeout=1)
            if event is None:
                empty_polls += 1
                if empty_polls % 60 == 1 and empty_polls > 0:
                    logger.debug(
                        "Queue empty, waiting... (%d polls)",
                        empty_polls,
                    )
                continue

            empty_polls = 0
            logger.debug("Processing %s event", event.get("type"))
            await self._process_event(event)

        logger.info("Consumer loop ended")

    async def run(self):
        """运行 worker"""
        await self._build_app()

        # 信号处理
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(
                sig,
                lambda: asyncio.create_task(self._shutdown(sig)),
            )

        logger.info("Starting event consumer loop...")
        await self._consume_loop()

    async def _shutdown(self, sig=None):
        """优雅关闭"""
        sig_name = signal.Signals(sig).name if sig else "USER"
        logger.info("Received %s, shutting down worker...", sig_name)
        self._running = False

        if self._material_runner:
            self._material_runner.stop()
        if self._material_task:
            try:
                await asyncio.wait_for(self._material_task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._material_task.cancel()

        # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED WORKER SHUTDOWN ===
        if self._historical_search_dispatcher:
            await self._historical_search_dispatcher.stop()
        # === HISTORICAL_SEARCH_INTEGRATION: END ADDED WORKER SHUTDOWN ===

        # 1. 停止调度器
        if self._scheduler:
            await self._scheduler.stop()
            if self._health_server:
                self._health_server.status.scheduler_active = False

        # 2. 停止健康检查
        if self._health_server:
            await self._health_server.stop()

        # 3. 关闭 Redis
        if self._redis:
            self._redis.close()

        logger.info("Worker shutdown complete")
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

    worker = FeishuWorker(config)
    asyncio.run(worker.run())


if __name__ == "__main__":
    main()
