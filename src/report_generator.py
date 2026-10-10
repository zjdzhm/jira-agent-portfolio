"""
报告生成器模块
执行 JQL 查询、生成统计卡片、发送到指定接收人。
"""

import json
import logging
from datetime import datetime
from typing import Any, Optional

from src.config import BotConfig
from src.feishu_client import FeishuClient
from src.jira_client import JiraClient
from src.card_templates import build_daily_summary_card
from src.report_config import ReportConfig

logger = logging.getLogger(__name__)


class ReportGenerator:
    """报告生成器"""

    def __init__(
        self,
        config: BotConfig,
        jira_client: JiraClient,
        feishu_client: FeishuClient,
        report_config: ReportConfig,
    ):
        self._config = config
        self._jira = jira_client
        self._feishu = feishu_client
        self._report_config = report_config

    async def generate_and_send(self, report_id: str) -> bool:
        """
        生成并发送报告

        返回:
            True 表示成功，False 表示失败
        """
        report = self._report_config.get_report(report_id)
        if not report:
            logger.error("Report not found: %s", report_id)
            return False

        # 检查是否已经发送过（幂等）
        today = self._report_config.get_today_str()
        if self._report_config.was_sent(report_id, today):
            logger.info(
                "Report %s already sent today (%s), skipping",
                report_id, today,
            )
            return True

        try:
            logger.info(
                "Generating report %s: %s", report_id, report.get("name")
            )

            # 1. 执行 JQL
            jql = report.get("jql", "")
            limit = int(report.get("max_results", 100))
            result = self._jira.jql(jql, limit=limit)

            issues = result.get("issues", [])
            logger.info(
                "JQL returned %d issues for report %s",
                len(issues), report_id,
            )

            # 2. 生成卡片
            site_name = report.get("site_name")
            if not site_name and report.get("site_id"):
                # 从站点配置获取名称
                site_config = self._get_site_config(report["site_id"])
                if site_config:
                    site_name = site_config.get("name")

            card = build_daily_summary_card(
                report_name=report.get("name", ""),
                site_name=site_name,
                issues=issues,
                date_str=today,
            )

            # 3. 发送到所有接收人
            recipients = report.get("recipients", {})
            send_ok = 0
            send_fail = 0
            failed_recipients = []

            # 发送到群聊
            for chat_id in recipients.get("chats", []):
                try:
                    self._feishu.send_card(chat_id, card)
                    send_ok += 1
                    logger.info(
                        "Report %s sent to chat %s", report_id, chat_id
                    )
                except Exception as e:
                    send_fail += 1
                    failed_recipients.append(f"chat:{chat_id}")
                    logger.error(
                        "Failed to send report %s to chat %s: %s",
                        report_id, chat_id, e,
                    )

            # 发送到个人
            for user_id in recipients.get("users", []):
                try:
                    self._feishu.send_card(
                        user_id, card,
                        receive_id_type=(
                            "open_id" if user_id.startswith("ou_")
                            else "user_id"
                        ),
                    )
                    send_ok += 1
                    logger.info(
                        "Report %s sent to user %s", report_id, user_id
                    )
                except Exception as e:
                    send_fail += 1
                    failed_recipients.append(f"user:{user_id}")
                    logger.error(
                        "Failed to send report %s to user %s: %s",
                        report_id, user_id, e,
                    )

            if send_ok > 0:
                # 只要有部分成功就标记已发送，避免成功接收方收到重复报告
                self._report_config.mark_sent(report_id, today)
                logger.info(
                    "Report %s completed: %d issues, %d succeeded, %d failed",
                    report_id, len(issues), send_ok, send_fail,
                )
                if send_fail > 0:
                    logger.warning(
                        "Report %s partial failure: %d/%d recipients failed: %s",
                        report_id, send_fail, send_ok + send_fail,
                        ", ".join(failed_recipients),
                    )
                return True
            else:
                logger.warning(
                    "Report %s generated but all %d recipients failed: %s",
                    report_id, send_fail,
                    ", ".join(failed_recipients),
                )
                return False

        except Exception as e:
            logger.error(
                "Failed to generate report %s: %s", report_id, e,
                exc_info=True,
            )
            return False

    def _get_site_config(self, site_id: str) -> Optional[dict]:
        """获取站点配置（延迟导入避免循环依赖）"""
        try:
            from src.site_config import SiteConfig
            import redis as redis_lib

            redis_client = redis_lib.from_url(self._config.redis_url)
            site_config = SiteConfig(self._config, redis_client)
            return site_config.get_site(site_id)
        except Exception as e:
            logger.debug("Failed to get site config: %s", e)
            return None
