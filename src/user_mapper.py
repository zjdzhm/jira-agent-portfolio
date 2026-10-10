"""
用户映射模块
通过邮箱匹配实现 Jira 用户 ↔ 飞书用户的映射。
使用 Redis 缓存减少 API 调用。
"""

import json
import logging
import re
from typing import Optional

import redis as redis_lib

from src.config import BotConfig
from src.feishu_client import FeishuClient
from src.jira_client import JiraClient

logger = logging.getLogger(__name__)

# Redis 键前缀
_USER_CACHE_PREFIX = "user:"
_USER_CACHE_TTL = 86400  # 24 小时


class UserMapper:
    """用户映射器：通过邮箱在 Jira 和飞书之间建立映射"""

    def __init__(
        self,
        config: BotConfig,
        feishu_client: FeishuClient,
        jira_client: JiraClient,
        redis_client: Optional[redis_lib.Redis] = None,
    ):
        self._config = config
        self._feishu = feishu_client
        self._jira = jira_client
        self._redis = redis_client

    # ── 飞书 open_id ← Jira 邮箱 ──

    def get_feishu_open_id(self, jira_email: str) -> Optional[str]:
        """根据 Jira 邮箱获取飞书 open_id"""
        if not jira_email:
            return None

        # 优先查 Redis 中已有的生产映射（open_id-keyed / email-keyed hash）
        redis_user = self._get_redis_user(jira_email)
        if redis_user and redis_user.get("open_id"):
            return redis_user["open_id"]

        # 查旧式缓存（get_user_by_email 写入的 JSON 字符串）
        cached = self._get_cache(jira_email)
        if cached and cached.get("open_id"):
            return cached["open_id"]

        # 调飞书 API 查
        user_info = self._feishu.get_user_by_email(jira_email)
        if user_info and user_info.get("open_id"):
            self._set_cache(jira_email, user_info)
            return user_info["open_id"]

        logger.warning("No Feishu user found for email: %s", jira_email)
        return None

    def get_feishu_user(self, jira_email: str) -> Optional[dict]:
        """获取完整的飞书用户信息"""
        if not jira_email:
            return None

        # 优先查 Redis 中已有的生产映射
        redis_user = self._get_redis_user(jira_email)
        if redis_user:
            self._set_cache(jira_email, redis_user)
            return redis_user

        cached = self._get_cache(jira_email)
        if cached and cached.get("open_id"):
            return cached

        user_info = self._feishu.get_user_by_email(jira_email)
        if user_info and user_info.get("open_id"):
            self._set_cache(jira_email, user_info)
        return user_info

    def get_feishu_user_by_open_id(self, open_id: str) -> Optional[dict]:
        """获取发起飞书的用户信息，包括对应的电子邮件地址."""
        normalized = str(open_id or "").strip()
        if not normalized:
            return None
        redis_user = self._get_redis_user_by_open_id(normalized)
        if redis_user:
            return redis_user
        try:
            user_info = self._feishu.get_user_by_open_id(normalized)
        except Exception as exc:
            logger.warning("Failed to fetch Feishu user %s: %s", normalized, exc)
            return None
        email = (user_info or {}).get("email") or (
            (user_info or {}).get("enterprise_email")
        )
        if user_info and email:
            self._set_cache(email, user_info)
        return user_info

    def _get_redis_user_by_open_id(self, open_id: str) -> Optional[dict]:
        if not self._redis:
            return None
        try:
            raw = self._redis.hgetall(f"user:{open_id}")
        except Exception as exc:
            logger.debug("Redis open_id lookup error: %s", exc)
            return None
        data = {
            self._as_text(key): self._as_text(value)
            for key, value in (raw or {}).items()
        }
        return data if data.get("open_id") else None

    @staticmethod
    def _as_text(value) -> str:
        return value.decode("utf-8") if isinstance(value, bytes) else str(value)

    def list_feishu_open_ids(self) -> list[str]:
        """复用已同步的通讯录，供卡片原生人员选择器展示姓名和搜索。"""
        if self._redis is None:
            raise RuntimeError("用户映射缓存不可用")
        people = set()
        for key in self._redis.scan_iter(match="user:ou_*", count=500):
            open_id = self._as_text(key).removeprefix("user:")
            if re.fullmatch(r"ou_[A-Za-z0-9_-]{1,64}", open_id):
                people.add(open_id)
            if len(people) > 400:
                raise ValueError("人员候选超过卡片容量，请联系管理员配置可选人员范围。")
        return sorted(people)

    def _get_redis_user(self, jira_email: str) -> Optional[dict]:
        """从 Redis 读取已存在的飞书用户映射。

        生产环境由 _save_sender_mapping 维护两类键：
          - user:{open_id}        hash，含 open_id/email/name 等
          - user:{email}          hash，含 open_id/email 等（部分用户）
        这里优先按 email 键直接读，再退回扫描 open_id 键匹配 email。
        """
        if not self._redis:
            return None
        email = (jira_email or "").lower()
        if not email:
            return None
        try:
            # 1) email-keyed hash
            for probe in ("user:%s" % email, "user:%s" % jira_email):
                try:
                    if self._redis.type(probe) in ("hash", b"hash"):
                        raw = self._redis.hgetall(probe)
                        if raw:
                            data = {k.decode(): v.decode() for k, v in raw.items()}
                            if data.get("open_id"):
                                return data
                except Exception:
                    pass

            # 2) 扫描 open_id-keyed hash 匹配 email
            for key in self._redis.scan_iter(match="user:ou_*", count=500):
                if self._redis.type(key) not in ("hash", b"hash"):
                    continue
                try:
                    em = self._redis.hget(key, "email")
                    ent = self._redis.hget(key, "enterprise_email")
                except Exception:
                    continue
                if em and em.decode().lower() == email or (
                    ent and ent.decode().lower() == email
                ):
                    try:
                        raw = self._redis.hgetall(key)
                        return {
                            k.decode(): v.decode() for k, v in raw.items()
                        }
                    except Exception:
                        return None
        except Exception as e:
            logger.debug("Redis user lookup error: %s", e)
        return None

    # ── Jira 用户 ← 飞书邮箱 ──

    def get_jira_username_by_open_id(self, open_id: str) -> Optional[str]:
        """用两类邮箱精确匹配；缓存失效时再查飞书，歧义账号不自动选择。"""
        if not isinstance(open_id, str) or not re.fullmatch(r"ou_[A-Za-z0-9_-]{1,64}", open_id):
            return None
        try:
            for lookup in (self._get_redis_user_by_open_id, self._feishu.get_user_by_open_id):
                user = lookup(open_id)
                if not isinstance(user, dict) or user.get("open_id") != open_id:
                    continue
                emails = {
                    email.strip().casefold() for email in
                    (user.get("email"), user.get("enterprise_email"))
                    if isinstance(email, str) and email.strip()
                }
                matches = [self.get_jira_user_by_email(email) for email in sorted(emails)]
                usernames = {match["name"] for match in matches if match}
                if usernames:
                    return next(iter(usernames)) if len(usernames) == 1 else None
        except Exception:
            logger.exception("Failed to resolve Jira username for %s", open_id)
        return None

    def get_jira_user_by_email(self, email: str) -> Optional[dict]:
        """只接受邮箱完全一致的有效账号，避免相似邮箱或重名造成误匹配。"""
        email = email.strip().casefold()
        if not email:
            return None
        matches = {
            user["name"]: user for user in (self._jira.find_user(email) or [])
            if isinstance(user, dict) and isinstance(user.get("name"), str)
            and user["name"].strip() and user.get("active") is True
            and isinstance(user.get("emailAddress"), str)
            and user["emailAddress"].strip().casefold() == email
        }
        if len(matches) > 1:
            raise ValueError("同一邮箱匹配到多个 Jira 账号")
        return next(iter(matches.values()), None)

    # ── 缓存操作 ──

    def _cache_key(self, email: str) -> str:
        return f"{_USER_CACHE_PREFIX}{email.lower()}"

    def _get_cache(self, email: str) -> Optional[dict]:
        if not self._redis:
            return None
        try:
            raw = self._redis.get(self._cache_key(email))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.debug("Redis get error: %s", e)
        return None

    def _set_cache(self, email: str, data: dict):
        if not self._redis:
            return
        try:
            self._redis.setex(
                self._cache_key(email),
                _USER_CACHE_TTL,
                json.dumps(data, ensure_ascii=False),
            )
        except Exception as e:
            logger.debug("Redis set error: %s", e)

    def clear_cache(self, email: str):
        """清除指定用户的缓存"""
        if self._redis:
            try:
                self._redis.delete(self._cache_key(email))
            except Exception as e:
                logger.debug("Redis delete error: %s", e)
