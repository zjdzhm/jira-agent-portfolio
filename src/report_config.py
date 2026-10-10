"""
报告配置管理模块
管理每日汇总报告的配置，存储在 Redis 中。

Redis 数据模型:
  report:{report_id} → Hash (报告配置)
  report_sent:{report_id}:{date} → String (发送记录，TTL 7天)
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import redis as redis_lib

from src.config import BotConfig

logger = logging.getLogger(__name__)

_REPORT_PREFIX = "report:"
_SENT_PREFIX = "report_sent:"
_SENT_TTL = 7 * 86400  # 7 天


class ReportConfigError(Exception):
    """报告配置异常"""
    pass


def _parse_cron_expression(cron: str) -> Optional[dict]:
    """
    解析 cron 表达式，验证格式。
    支持标准 5 位 cron: 分 时 日 月 周
    返回解析后的字段或 None（格式错误时）
    """
    parts = cron.strip().split()
    if len(parts) != 5:
        logger.warning("Invalid cron expression (need 5 fields): %s", cron)
        return None

    fields = ["minute", "hour", "day_of_month", "month", "day_of_week"]
    return dict(zip(fields, parts))


class ReportConfig:
    """报告配置管理器"""

    def __init__(self, config: BotConfig, redis_client: redis_lib.Redis):
        self._config = config
        self._redis = redis_client

    # ── 查询方法 ──

    def get_report(self, report_id: str) -> Optional[dict]:
        """获取报告配置"""
        raw = self._redis.hgetall(f"{_REPORT_PREFIX}{report_id}")
        if not raw:
            return None
        return self._decode_report(raw)

    def list_reports(self, site_id: Optional[str] = None) -> list[dict]:
        """列出所有报告配置，可按站点筛选"""
        reports = []
        for report_id in self._scan_report_keys():
            report = self.get_report(report_id)
            if report:
                report["id"] = report_id
                if site_id and report.get("site_id") != site_id:
                    continue
                reports.append(report)
        return reports

    def list_enabled_reports(self) -> list[dict]:
        """列出所有启用的报告"""
        reports = []
        for report_id in self._scan_report_keys():
            report = self.get_report(report_id)
            if report and report.get("enabled", False):
                report["id"] = report_id
                reports.append(report)
        return reports

    # ── 写方法 ──

    def set_report(self, report_id: str, config: dict) -> dict:
        """创建/更新报告配置"""
        # 校验必填字段
        if not config.get("name"):
            raise ReportConfigError("name is required")
        if not config.get("jql"):
            raise ReportConfigError("jql is required")
        if not config.get("schedule"):
            raise ReportConfigError("schedule is required")
        if not _parse_cron_expression(config["schedule"]):
            raise ReportConfigError(f"Invalid cron expression: {config['schedule']}")

        # 校验 recipients
        recipients = config.get("recipients", {})
        if not recipients.get("chats") and not recipients.get("users"):
            raise ReportConfigError(
                "At least one recipient (chats or users) is required"
            )

        # 设置默认值
        if "enabled" not in config:
            config["enabled"] = True
        if "timezone" not in config:
            config["timezone"] = self._config.report_timezone

        # 存储
        data = self._encode_report(config)
        self._redis.hset(f"{_REPORT_PREFIX}{report_id}", mapping=data)

        return self.get_report(report_id) or config

    def delete_report(self, report_id: str) -> bool:
        """删除报告配置"""
        exists = self._redis.exists(f"{_REPORT_PREFIX}{report_id}")
        if not exists:
            return False
        self._redis.delete(f"{_REPORT_PREFIX}{report_id}")
        logger.info("Deleted report: %s", report_id)
        return True

    # ── 发送状态管理 ──

    def mark_sent(self, report_id: str, date_str: str):
        """标记报告在指定日期已发送"""
        key = f"{_SENT_PREFIX}{report_id}:{date_str}"
        self._redis.setex(key, _SENT_TTL, "1")

    def was_sent(self, report_id: str, date_str: str) -> bool:
        """检查报告在指定日期是否已发送"""
        key = f"{_SENT_PREFIX}{report_id}:{date_str}"
        return bool(self._redis.exists(key))

    def get_today_str(self) -> str:
        """获取今天的日期字符串（YYYY-MM-DD）"""
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # ── 内部方法 ──

    def _scan_report_keys(self) -> list[str]:
        """扫描所有报告 key（使用 SCAN 避免阻塞）"""
        report_ids = []
        cursor = 0
        while True:
            cursor, keys = self._redis.scan(
                cursor=cursor, match=f"{_REPORT_PREFIX}*", count=100,
            )
            report_ids.extend(
                k.decode().replace(_REPORT_PREFIX, "") for k in keys
            )
            if cursor == 0:
                break
        return report_ids

    def _encode_report(self, config: dict) -> dict:
        """编码报告配置为 Redis Hash"""
        encoded = {}
        for key, value in config.items():
            if isinstance(value, (list, dict)):
                encoded[key] = json.dumps(value, ensure_ascii=False)
            else:
                encoded[key] = str(value) if value is not None else ""
        return encoded

    def _decode_report(self, raw: dict) -> dict:
        """解码 Redis Hash 为报告配置字典"""
        decoded = {}
        for key_bytes, value_bytes in raw.items():
            key = key_bytes.decode()
            value = value_bytes.decode()
            try:
                decoded[key] = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                if value.lower() in ("true", "false"):
                    decoded[key] = value.lower() == "true"
                else:
                    decoded[key] = value
        return decoded
