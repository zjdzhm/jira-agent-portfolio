"""
站点→群映射管理模块
管理 Jira "现场" 字段值与飞书群聊的映射关系，存储在 Redis 中（AOF 持久化）。

Redis 数据模型:
    site:{site_id} → Hash (站点配置)
  chat_site:{chat_id} → String (群→站点反向索引)
"""

import json
import logging
from typing import Any, Optional

import redis as redis_lib

from src.config import BotConfig

logger = logging.getLogger(__name__)

# Redis 键前缀
_SITE_PREFIX = "site:"
_CHAT_SITE_PREFIX = "chat_site:"


class SiteConfigError(Exception):
    """站点配置异常"""
    pass


class SiteConfig:
    """站点→群映射管理器"""

    def __init__(self, config: BotConfig, redis_client: redis_lib.Redis):
        self._config = config
        self._redis = redis_client

    # ── 查询方法 ──

    def get_site(self, site_id: str) -> Optional[dict]:
        """获取站点配置"""
        raw = self._redis.hgetall(f"{_SITE_PREFIX}{site_id}")
        if not raw:
            return None
        return {**self._decode_site(raw), "id": site_id}

    def get_site_by_chat(self, chat_id: str) -> Optional[dict]:
        """根据群聊 ID 反查站点"""
        site_id = self._redis.get(f"{_CHAT_SITE_PREFIX}{chat_id}")
        if not site_id:
            return None
        return self.get_site(site_id.decode())

    def get_site_by_jira_field(self, field_value: str) -> Optional[dict]:
        """根据 Jira 字段值查找站点"""
        field_value = field_value.strip()
        # 遍历所有站点匹配
        for site_id in self._scan_site_keys():
            site = self.get_site(site_id)
            if site and site.get("jira_field_value") == field_value:
                return site
        return None

    def list_sites(self) -> list[dict]:
        """列出所有站点"""
        sites = []
        for site_id in self._scan_site_keys():
            site = self.get_site(site_id)
            if site:
                sites.append(site)
        return sites

    def get_target_chats(self, site_id: str) -> list[str]:
        """获取站点关联的所有飞书群 ID"""
        site = self.get_site(site_id)
        if not site:
            return []
        return site.get("feishu_chat_ids", [])

    # ── 写方法 ──

    def set_site(self, site_id: str, config: dict) -> dict:
        """创建/更新站点配置"""
        # 校验必填字段
        if not config.get("jira_field_value"):
            raise SiteConfigError("jira_field_value is required")
        if not config.get("feishu_chat_ids"):
            raise SiteConfigError("feishu_chat_ids is required")

        # 校验 jira_field_value 唯一性
        existing = self.get_site_by_jira_field(config["jira_field_value"])
        if existing and existing.get("id") != site_id:
            raise SiteConfigError(
                f"jira_field_value '{config['jira_field_value']}' "
                f"already used by site '{existing.get('id')}'"
            )

        # 存储站点配置
        data = self._encode_site(config)
        self._redis.hset(f"{_SITE_PREFIX}{site_id}", mapping=data)

        # 更新反向索引
        for chat_id in config.get("feishu_chat_ids", []):
            self._redis.set(f"{_CHAT_SITE_PREFIX}{chat_id}", site_id)

        return self.get_site(site_id) or config

    def delete_site(self, site_id: str) -> bool:
        """删除站点配置"""
        site = self.get_site(site_id)
        if not site:
            return False

        # 群可能已绑定新站点，删除旧站点不能清掉新绑定。
        for chat_id in site.get("feishu_chat_ids", []):
            self._delete_chat_index(chat_id, site_id)

        # 删除站点
        self._redis.delete(f"{_SITE_PREFIX}{site_id}")
        # 清理站点级通知事件配置
        self._redis.delete(f"{_SITE_PREFIX}{site_id}:notification_events")
        logger.info("Deleted site: %s (%s)", site_id, site.get("name"))
        return True

    def delete_site_by_chat(self, chat_id: str):
        """根据群聊 ID 清除站点中的关联（Bot 被移出群时调用）"""
        # 查找关联的站点
        site_id = self._redis.get(f"{_CHAT_SITE_PREFIX}{chat_id}")
        if site_id:
            site_id = site_id.decode()
            site = self.get_site(site_id)
            if site:
                # 从站点的 feishu_chat_ids 中移除该群
                chat_ids = site.get("feishu_chat_ids", [])
                if chat_id in chat_ids:
                    chat_ids.remove(chat_id)
                    if chat_ids:
                        site["feishu_chat_ids"] = chat_ids
                        self.set_site(site_id, site)
                    else:
                        self.delete_site(site_id)

            # 清除反向索引
            self._delete_chat_index(chat_id, site_id)
            logger.info(
                "Removed chat %s from site %s", chat_id, site_id
            )

    # ── 内部方法 ──

    def _delete_chat_index(self, chat_id: str, site_id: str):
        """仅删除仍属于该站点的索引；并发重新绑定时保留新值。"""
        key = f"{_CHAT_SITE_PREFIX}{chat_id}"
        with self._redis.pipeline() as pipe:
            pipe.watch(key)
            if pipe.get(key) != site_id.encode("utf-8"):
                return
            pipe.multi()
            pipe.delete(key)
            try:
                pipe.execute()
            except redis_lib.WatchError:
                logger.info("Preserved concurrently changed site binding for chat %s", chat_id)

    def _scan_site_keys(self) -> list[str]:
        """扫描所有站点 key（使用 SCAN 避免阻塞）"""
        site_ids = []
        cursor = 0
        while True:
            cursor, keys = self._redis.scan(
                cursor=cursor, match=f"{_SITE_PREFIX}*", count=100,
            )
            for k in keys:
                sid = k.decode().replace(_SITE_PREFIX, "")
                if not sid.endswith(":notification_events"):
                    site_ids.append(sid)
            if cursor == 0:
                break
        return site_ids

    def _encode_site(self, config: dict) -> dict:
        """将站点配置编码为 Redis Hash"""
        encoded = {}
        for key, value in config.items():
            if isinstance(value, (list, dict)):
                encoded[key] = json.dumps(value, ensure_ascii=False)
            else:
                encoded[key] = str(value) if value is not None else ""
        return encoded

    def _decode_site(self, raw: dict) -> dict:
        """将 Redis Hash 解码为站点配置字典"""
        decoded = {}
        for key_bytes, value_bytes in raw.items():
            key = key_bytes.decode()
            value = value_bytes.decode()
            # 尝试解析 JSON
            try:
                decoded[key] = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                decoded[key] = value
        return decoded
