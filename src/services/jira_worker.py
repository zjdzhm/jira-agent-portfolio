"""
jira-worker 消费者服务
从 Redis 消息队列读取 Jira Webhook 事件并进行业务处理（发送飞书通知等）。
与 jira-webhook（仅推队列）解耦，可独立重启不丢失消息。
"""

import asyncio
import json
import logging
import re
import signal
import sys
from datetime import datetime, timezone
from typing import Any, Optional

import redis as redis_lib

from src.config import BotConfig
from src.feishu_client import FeishuClient
from src.jira_client import JiraClient, JiraClientError
from src.site_config import SiteConfig
from src.user_mapper import UserMapper
from src.card_templates import build_notification_card
from src.health_server import HealthServer
from src.message_queue import JIRA_EVENT_QUEUE_KEY, pop_jira_event_async

logger = logging.getLogger(__name__)

_TERMINAL_NOTIFICATION_STATUSES = frozenset({"完成", "拒绝"})


def _is_terminal_status_change(changelog: Optional[dict]) -> bool:
    """只接受明确进入指定终态的变更，不能用事项当前状态推断。"""
    if not isinstance(changelog, dict):
        return False
    items = changelog.get("items")
    if not isinstance(items, list):
        return False
    for item in items:
        if not isinstance(item, dict) or item.get("field") != "status":
            continue
        target_name = str(item.get("toString") or "").strip()
        if target_name not in _TERMINAL_NOTIFICATION_STATUSES:
            continue
        previous = str(item.get("from") or "").strip()
        target = str(item.get("to") or "").strip()
        if not previous or not target:
            previous = str(item.get("fromString") or "").strip()
            target = target_name
        if previous and previous != target:
            return True
    return False


class JiraWorker:
    """Jira Worker 消费者
    从 Redis 队列读取 Jira Webhook 事件并处理业务逻辑（发送通知等）。
    """

    def __init__(self, config: BotConfig):
        self._config = config
        self._redis: Optional[redis_lib.Redis] = None
        self._feishu: Optional[FeishuClient] = None
        self._jira: Optional[JiraClient] = None
        self._site_config: Optional[SiteConfig] = None
        self._user_mapper: Optional[UserMapper] = None
        self._health_server: Optional[HealthServer] = None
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

        # 检查队列是否存在
        if not self._redis.exists(JIRA_EVENT_QUEUE_KEY):
            logger.info(
                "Jira event queue '%s' is empty, waiting for events...",
                JIRA_EVENT_QUEUE_KEY,
            )

        # 初始化通知事件配置默认值（仅首次）
        if not self._redis.exists("config:notification_events"):
            self._redis.hset("config:notification_events", mapping={
                "jira:issue_created": "true",
                "jira:issue_updated_status": "true",
                "jira:issue_updated_comment": "true",
                "jira:comment_created": "true",
            })

        # 共享服务
        self._feishu = FeishuClient(self._config)
        try:
            self._jira = JiraClient(self._config)
        except JiraClientError as e:
            logger.fatal("Jira connection failed: %s", e)
            sys.exit(1)

        self._site_config = SiteConfig(self._config, self._redis)
        self._user_mapper = UserMapper(
            self._config, self._feishu, self._jira, self._redis,
        )

        # 健康检查服务
        self._health_server = HealthServer(
            host="0.0.0.0",
            port=self._config.health_port,
        )
        await self._health_server.start()
        # Worker 通过队列消费，标记 WS 为就绪（避免 health check 报错）
        self._health_server.status.ws_connected = True

        logger.info("JiraWorker initialized, waiting for events...")

    # ── 业务处理：站点匹配 ──

    def _get_site_for_issue(self, issue: dict) -> Optional[dict]:
        """获取 Jira 事项关联的站点（优先从层级字段取城市-客户组合值）"""
        fields = issue.get("fields", {})
        site_value = None

        # 1. 优先读取层级字段 customfield_10703（测试现场）：城市-客户组合
        try:
            raw = fields.get("customfield_10703")
            if isinstance(raw, dict):
                addr = raw.get("value", "")
                child = raw.get("child") or {}
                factory = child.get("value", "") if isinstance(child, dict) else ""
                if addr and factory:
                    site_value = f"{addr} - {factory}"
                elif addr:
                    site_value = addr
        except Exception:
            pass

        # 2. 兜底：用字段 ID customfield_10402（现场）或字段名
        if not site_value:
            try:
                raw = fields.get(self._config.jira_site_field_id)
                if isinstance(raw, dict):
                    site_value = raw.get("value", "")
                elif isinstance(raw, str):
                    site_value = raw
            except Exception:
                pass

        if not site_value:
            try:
                site_value = fields.get(self._config.jira_site_field_name)
                if isinstance(site_value, dict):
                    site_value = site_value.get("value")
            except Exception:
                pass

        if site_value:
            site = self._site_config.get_site_by_jira_field(str(site_value))
            if site:
                return site

        return None

    # ── 业务处理：发送通知 ──

    def _send_to_site_chats(self, site: Optional[dict], card: dict):
        """只向站点绑定群发送卡片，未绑定时跳过。"""
        chat_ids = (site or {}).get("feishu_chat_ids") or []
        if not chat_ids:
            logger.info("Skipping Jira group notification: no bound site chats")
            return
        for chat_id in chat_ids:
            try:
                self._feishu.send_card(chat_id, card)
                logger.info("Notification sent to chat %s", chat_id)
            except Exception as e:
                logger.error("Failed to send to chat %s: %s", chat_id, e)

    # ── 业务处理：缓存 ──

    _notification_cache: dict = {}
    _notification_cache_time: float = 0

    def _get_notification_config(self, key: str) -> dict:
        """获取通知配置（带 5 秒本地缓存，减少 Redis 查询）"""
        import time
        now = time.time()
        if now - self._notification_cache_time > 5:
            raw = self._redis.hgetall(key)
            self._notification_cache = {
                k.decode(): v.decode() for k, v in raw.items()
            }
            self._notification_cache_time = now
        return self._notification_cache

    # ── 业务处理：事件处理 ──

    def _is_notification_enabled(self, event_key: str,
                                  site: Optional[dict] = None) -> bool:
        """检查通知事件是否开启（优先使用站点配置，无则取全局）"""
        try:
            # 优先查站点级配置（_override=true 时才使用）
            if site:
                site_id = site.get("id") or site.get("site_id", "")
                if site_id:
                    site_key = f"site:{site_id}:notification_events"
                    config = self._get_notification_config(site_key)
                    if config.get("_override") == "true":
                        return config.get(event_key) == "true"
            # 兜底全局配置
            config = self._get_notification_config("config:notification_events")
            val = config.get(event_key)
            # 默认开启：配置不存在时视为 true
            if val is None:
                return True
            return val == "true"
        except Exception:
            return True  # 异常时默认开启

    def _is_duplicate_event(self, event_type: str, issue_key: str,
                              event_data: Optional[dict] = None) -> bool:
        """检查事件是否重复（基于事件内容 hash，避免误拦截不同变更）

        去重策略按事件类型区分：
        - issue_created: 按 issue key 去重（事项只创建一次）
        - issue_updated: 按 changelog items 的 hash 去重（相同变更才算重复）
        - comment_created: 按 comment id 去重（同一条评论只通知一次）

        TTL 设为 60 秒，足以拦截 HTTP 重试导致的重复，
        又不至于错过短时间内同一事项的不同变更。
        """
        if not issue_key or not event_type:
            return False

        import hashlib
        import json

        # 根据事件类型构建精确的 dedup key
        if event_type == "jira:issue_created":
            # 事项创建：按 issue key 去重即可
            suffix = issue_key
        elif event_type == "jira:issue_updated" and event_data:
            # 事项更新：按 changelog 的内容 hash 去重
            changelog = event_data.get("changelog", {})
            items = changelog.get("items", [])
            # 提取每次变更的关键信息：field + fromString + toString
            changes = [
                f"{i.get('field','')}|{i.get('fromString','')}|{i.get('toString','')}"
                for i in items
            ]
            content_hash = hashlib.md5(
                json.dumps(changes, sort_keys=True).encode()
            ).hexdigest()[:12]
            suffix = f"{issue_key}:{content_hash}"
        elif event_type == "jira:comment_created" and event_data:
            # 评论创建：按 comment id 去重
            comment = event_data.get("comment", {})
            comment_id = comment.get("id", "")
            if comment_id:
                suffix = f"{issue_key}:comment:{comment_id}"
            else:
                # 没有 comment id 时退化为内容 hash
                body = comment.get("body", "")
                if isinstance(body, dict):
                    body = json.dumps(body, sort_keys=True)
                content_hash = hashlib.md5(str(body).encode()).hexdigest()[:12]
                suffix = f"{issue_key}:{content_hash}"
        else:
            # 兜底：按 event_type + issue_key 去重
            suffix = issue_key

        dedup_key = f"dedup:jira:{event_type}:{suffix}"
        try:
            # SET NX 仅当 key 不存在时设置成功，存在即为重复
            ok = self._redis.set(
                dedup_key, "1", nx=True,
                ex=min(self._config.redis_dedup_ttl, 60),  # 上限 60 秒
            )
            return not ok
        except Exception as e:
            logger.debug("Dedup check failed: %s", e)
            return False

    def _handle_issue_created(self, issue: dict):
        """创建事件不发绑定群，只保留新经办人的私信通知。"""
        self._notify_assignee_on_create(issue)

    def _notify_assignee_on_create(self, issue: dict):
        """新任务创建时私信经办人（经办人不是报告人时）"""
        try:
            fields = issue.get("fields", {})
            assignee = fields.get("assignee") or {}
            if isinstance(assignee, dict):
                assignee_name = assignee.get("name", "")
            else:
                assignee_name = str(assignee) if assignee else ""
            reporter = fields.get("reporter") or {}
            if isinstance(reporter, dict):
                reporter_name = reporter.get("name", "")
            else:
                reporter_name = str(reporter) if reporter else ""
            issue_key = issue.get("key", "")

            if not assignee_name or not issue_key:
                return
            # 默认经办人=提交人自己时，不再重复私信
            if assignee_name == reporter_name:
                return
            self._notify_assignee(issue_key, assignee_name)
        except Exception as e:
            logger.warning(
                "Failed to notify assignee on create %s: %s",
                issue.get("key", ""), e,
            )

    def _handle_issue_updated(self, issue: dict, changelog: Optional[dict],
                               issue_event_type: Optional[str] = None,
                               comment: Optional[dict] = None):
        """处理事项更新事件"""
        site = self._get_site_for_issue(issue)
        site_name = site.get("name") if site else None

        issue_key = issue.get("key", "")

        is_comment_update = False
        # 通过 issue_event_type_name 判断是否为评论相关的更新
        if issue_event_type and "comment" in issue_event_type.lower():
            is_comment_update = True

        if _is_terminal_status_change(changelog) and self._is_notification_enabled(
            "jira:issue_updated_status", site,
        ):
            card = build_notification_card(
                "jira:issue_updated", issue, site_name,
                changelog=changelog, comment=comment,
            )
            self._send_to_site_chats(site, card)

        # 如果指派人变更，私信通知新经办人（无论是否发群通知）
        if changelog:
            for item in changelog.get("items", []):
                if item.get("field") == "assignee":
                    new_assignee = item.get("toString", "")
                    if new_assignee:
                        self._notify_assignee(issue_key, new_assignee)

        # 「信息待确认」评论自动拉群：评论变更事件带完整 issue + comment
        if is_comment_update and comment:
            try:
                self._maybe_handle_confirm_group(issue, comment)
            except Exception as e:
                logger.error(
                    "Failed to handle confirm group for %s: %s",
                    issue_key, e, exc_info=True,
                )

    def _handle_comment_created(self, issue: dict, comment: dict):
        """评论不发绑定群，保留 @ 私信与信息待确认协调。"""
        site = self._get_site_for_issue(issue)
        issue_key = issue.get("key", "")

        if not self._is_notification_enabled("jira:comment_created", site):
            return

        # 如果评论中 @ 了人，尝试私信通知
        body = comment.get("body", "")
        if isinstance(body, str) and "@" in body:
            self._notify_mentioned_users(issue_key, body, comment)

        # 新增：「信息待确认」评论自动拉群协调
        try:
            self._maybe_handle_confirm_group(issue, comment)
        except Exception as e:
            logger.error(
                "Failed to handle confirm group for %s: %s",
                issue.get("key", ""), e, exc_info=True,
            )

    # ── 「信息待确认」自动拉群协调 ──

    def _maybe_handle_confirm_group(self, issue: dict, comment: dict):
        """评论含「信息待确认」时，把相关人员拉群协调

        成员来源：商务(customfield_10704)、外部商务(customfield_10706)、
        经办人(assignee)、报告人(reporter)、评论人、评论中 @ 的人。
        同 Issue 只建一个群，后续触发把新出现的人补拉进已有群。
        """
        if not self._config.confirm_group_enabled:
            return

        comment = comment or {}
        issue_key = issue.get("key", "") or ""
        if not issue_key:
            return

        # 1) 评论内容含触发词？
        body = comment.get("body", "") or ""
        if not isinstance(body, str) or self._config.confirm_group_keyword not in body:
            return

        # 2) 只处理指定 Issue 类型
        issue_type = self._get_issue_type(issue)
        logger.info(
            "Confirm group trigger: %s type=%s", issue_key, issue_type,
        )
        if issue_type != self._config.confirm_group_issuetype:
            logger.info(
                "Skip confirm group: %s type=%s != %s",
                issue_key, issue_type, self._config.confirm_group_issuetype,
            )
            return

        # 3) 解析成员（open_id 列表 + 缺失名单）
        open_ids, missing = self._collect_confirm_members(issue, comment)

        # 4) 同 Issue 去重：查已有群记录
        record_key = f"confirm.group:{issue_key}"
        record = None
        if self._redis:
            try:
                raw = self._redis.get(record_key)
                if raw:
                    record = json.loads(raw)
            except Exception as e:
                logger.warning("Read confirm group record failed: %s", e)

        summary = issue.get("fields", {}).get("summary", "") or issue_key

        if record and record.get("chat_id"):
            # 已有群：补拉新成员 + 转发新评论到群
            chat_id = record.get("chat_id")
            # 以实际群成员为准：用户退群/被移除后 record 会过期，
            # 每次触发核验真实成员，退群的人重新拉回
            try:
                actual_members = self._feishu.get_chat_members(chat_id)
            except Exception as e:
                logger.warning(
                    "Failed to get members of %s, fallback to record: %s",
                    chat_id, e,
                )
                actual_members = record.get("members", [])
            new_ids = [
                oid for oid in open_ids
                if oid not in actual_members
            ]
            added = list(new_ids)
            if new_ids:
                try:
                    failed = self._feishu.add_chat_members(chat_id, new_ids)
                except Exception as e:
                    # 批量添加全或无失败（如列表含应用不可见用户时 232024）：
                    # 逐个重试，避免连累本可拉回的人
                    logger.warning(
                        "Batch add to %s failed (%s), retry one by one",
                        chat_id, e,
                    )
                    failed = []
                    for oid in new_ids:
                        try:
                            per_failed = self._feishu.add_chat_members(
                                chat_id, [oid],
                            )
                            if per_failed:
                                failed.append(oid)
                        except Exception as e2:
                            logger.warning(
                                "Add member %s to %s failed: %s",
                                oid, chat_id, e2,
                            )
                            failed.append(oid)
                # 只记录真正进群的成员，拉不进的记入缺失名单提示人工
                if failed:
                    logger.warning(
                        "Members failed to add to chat %s: %s",
                        chat_id, failed,
                    )
                    for oid in failed:
                        missing.append(f"成员({self._open_id_label(oid)})")
                added = [oid for oid in new_ids if oid not in failed]
                # record 与实际群成员对齐（含被拉回的退群成员）
                record["members"] = actual_members + added
                if self._redis:
                    self._redis.setex(
                        record_key,
                        self._config.confirm_group_record_ttl,
                        json.dumps(record, ensure_ascii=False),
                    )
            # 无论有无新成员，都把新评论同步到群
            self._send_confirm_comment_update(
                chat_id, issue_key, summary, comment,
                added=added, missing=missing,
            )
            return

        # 5) 无记录：创建群
        if not open_ids:
            logger.warning(
                "Confirm group: no resolvable members for %s, skip create",
                issue_key,
            )
            return

        name = f"{self._config.confirm_group_name_prefix}{issue_key} {summary}"
        # 飞书群名长度限制（截断）
        if len(name) > 80:
            name = name[:80]

        member_ids = list(open_ids)
        try:
            chat_id = self._feishu.create_chat(name=name, user_ids=member_ids)
        except Exception as e:
            # 飞书 232043：请求含「应用不可见」的用户，整个建群失败；
            # 剔除这些用户后重建，被剔除者记入缺失名单提示人工
            unusable = self._extract_invisible_ids(e)
            if not unusable:
                logger.error(
                    "Failed to create confirm group for %s: %s",
                    issue_key, e,
                )
                return
            logger.warning(
                "Invisible users excluded from %s: %s", issue_key, unusable,
            )
            member_ids = [oid for oid in member_ids if oid not in unusable]
            if not member_ids:
                logger.error(
                    "All members invisible for %s, skip create", issue_key,
                )
                return
            for oid in unusable:
                missing.append(f"成员({self._open_id_label(oid)})")
            try:
                chat_id = self._feishu.create_chat(
                    name=name, user_ids=member_ids,
                )
            except Exception as e2:
                logger.error(
                    "Failed to create confirm group for %s: %s", issue_key, e2,
                )
                return

        # 建群后以实际群成员为准：确认谁真的在群里，
        # 实际不在的记入缺失名单（record 只记录实际成员）
        actual = list(member_ids)
        try:
            actual = self._feishu.get_chat_members(chat_id)
        except Exception as e:
            logger.warning(
                "Failed to verify members of chat %s: %s", chat_id, e,
            )
        not_in = [oid for oid in member_ids if oid not in actual]
        if not_in:
            logger.warning(
                "Users not actually in chat %s: %s", chat_id, not_in,
            )
            for oid in not_in:
                missing.append(f"成员({self._open_id_label(oid)})")

        # 记录群信息（去重 + 后续补拉）
        record = {
            "chat_id": chat_id,
            "members": actual,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if self._redis:
            try:
                self._redis.setex(
                    record_key,
                    self._config.confirm_group_record_ttl,
                    json.dumps(record, ensure_ascii=False),
                )
            except Exception as e:
                logger.warning("Save confirm group record failed: %s", e)

        # 建群后发说明消息
        self._send_confirm_group_brief(
            chat_id, issue_key, summary, body, missing,
        )

    def _get_issue_type(self, issue: dict) -> str:
        """获取 Issue 类型名。事件字段缺失时用 REST 兜底"""
        it = issue.get("fields", {}).get("issuetype")
        if isinstance(it, dict):
            name = it.get("name")
            if name:
                return name
        elif isinstance(it, str):
            return it
        # 兜底：事件缺字段时走 REST
        try:
            fields = self._jira.get_issue_fields(issue.get("key", ""))
            it = fields.get("issuetype")
            if isinstance(it, dict):
                return it.get("name", "")
            return str(it) if it else ""
        except Exception as e:
            logger.debug("Failed to get issue type (REST) for %s: %s",
                         issue.get("key", ""), e)
            return ""

    def _collect_confirm_members(
        self, issue: dict, comment: dict,
    ) -> tuple[list[str], list[str]]:
        """收集拉群成员，返回 (open_id 列表去重, 缺失名单)"""
        open_ids: list[str] = []
        missing: list[str] = []
        seen: set[str] = set()

        def _add_email(email: str, label: str):
            """按邮箱解析飞书 open_id；失败记入缺失名单"""
            if not email:
                missing.append(label)
                return
            oid = self._user_mapper.get_feishu_open_id(email)
            if oid:
                if oid not in seen:
                    seen.add(oid)
                    open_ids.append(oid)
            else:
                missing.append(f"{label}({email})")

        # 事件 issue 字段；缺失的自定义字段走 REST 兜底
        fields = issue.get("fields", {})
        issue_key = issue.get("key", "")

        # 读取可能缺失的自定义字段（10704/10706）
        business_buf = fields.get(self._config.confirm_group_business_field)
        ext_business_buf = fields.get(
            self._config.confirm_group_ext_business_field,
        )
        assignee_buf = fields.get("assignee")
        reporter_buf = fields.get("reporter")

        need_rest = not (
            self._is_user_obj(business_buf)
            and self._is_user_obj(ext_business_buf)
            and self._is_user_obj(assignee_buf)
            and self._is_user_obj(reporter_buf)
        )
        if need_rest:
            try:
                rf = self._jira.get_issue_fields(issue_key)
                business_buf = business_buf or rf.get(
                    self._config.confirm_group_business_field,
                )
                ext_business_buf = ext_business_buf or rf.get(
                    self._config.confirm_group_ext_business_field,
                )
                assignee_buf = assignee_buf or rf.get("assignee")
                reporter_buf = reporter_buf or rf.get("reporter")
            except Exception as e:
                logger.warning(
                    "Failed to fetch fields (REST) for %s: %s", issue_key, e,
                )

        # 商务（user 对象）
        if self._is_user_obj(business_buf):
            _add_email(business_buf.get("emailAddress", ""), "商务")
        else:
            missing.append("商务")

        # 外部商务：邮箱前缀用户名（如 duankaili → duankaili@sailyond.com）
        ext_val = ext_business_buf
        if isinstance(ext_val, str) and ext_val.strip():
            ext_email = self._email_prefix_to_email(ext_val.strip())
            _add_email(ext_email, f"外部商务({ext_val.strip()})")
        else:
            missing.append("外部商务")

        # 经办人
        if self._is_user_obj(assignee_buf):
            _add_email(assignee_buf.get("emailAddress", ""), "经办人")
        else:
            missing.append("经办人")

        # 报告人
        if self._is_user_obj(reporter_buf):
            _add_email(reporter_buf.get("emailAddress", ""), "报告人")
        else:
            missing.append("报告人")

        # 评论人
        author = comment.get("author", {})
        _add_email(author.get("emailAddress", ""), "评论人")

        # 评论中 @ 的人（Jira 存储格式为 [~username]，也兼容 @username）
        body = comment.get("body", "") or ""
        for match in re.findall(r'\[~([^\]]+)\]|@(\S+)', body):
            mention_name = next((m for m in match if m), "")
            mention_name = mention_name.strip()
            if not mention_name:
                continue
            try:
                users = self._jira.find_user(mention_name)
                if users:
                    email = users[0].get("emailAddress", "")
                    if email:
                        _add_email(email, f"@{mention_name}")
                    else:
                        missing.append(f"@{mention_name}")
                else:
                    missing.append(f"@{mention_name}")
            except Exception as e:
                logger.debug("Find user for @%s failed: %s", mention_name, e)
                missing.append(f"@{mention_name}")

        return open_ids, missing

    @staticmethod
    def _is_user_obj(v) -> bool:
        """是否为标准 user 对象（含 emailAddress）"""
        return isinstance(v, dict) and bool(v.get("emailAddress"))

    @staticmethod
    def _email_prefix_to_email(prefix: str) -> str:
        """邮箱前缀用户名 → 完整邮箱（如 duankaili → duankaili@sailyond.com）"""
        prefix = prefix.strip()
        if "@" in prefix:
            return prefix
        return f"{prefix}@sailyond.com"

    def _open_id_label(self, open_id: str) -> str:
        """把 open_id 转成可读的 姓名(邮箱) 标签，用于缺失提示

        Redis 的 user:{open_id} 映射优先，飞书 API 兜底，最后回退 open_id。
        """
        if self._redis:
            try:
                raw = self._redis.hgetall(f"user:{open_id}")
                if raw:
                    data = {k.decode(): v.decode() for k, v in raw.items()}
                    name = data.get("name", "")
                    email = data.get("email") or data.get("enterprise_email", "")
                    if name and email:
                        return f"{name}({email})"
                    if name:
                        return name
                    if email:
                        return email
            except Exception as e:
                logger.debug("Redis label lookup for %s failed: %s", open_id, e)
        try:
            u = self._feishu.get_user_by_open_id(open_id)
            if u:
                name = u.get("name", "")
                email = u.get("enterprise_email") or u.get("email", "")
                if name and email:
                    return f"{name}({email})"
                if name:
                    return name
                if email:
                    return email
        except Exception as e:
            logger.debug("API label lookup for %s failed: %s", open_id, e)
        return open_id

    @staticmethod
    def _extract_invisible_ids(e: Exception) -> list[str]:
        """从 create_chat 异常消息中提取「应用不可见」的用户 ID

        飞书 232043 错误格式：
          Your request contains unavailable ids,
          ext=bot is invisible to user ids: [ou_xxx, ou_yyy]
        解析失败返回空列表（此时按普通建群失败处理）。
        """
        msg = str(e)
        m = re.search(r"invisible to user ids:\s*\[([^\]]*)\]", msg)
        if not m:
            return []
        return [i.strip() for i in m.group(1).split(",") if i.strip()]

    def _send_confirm_group_brief(
        self, chat_id: str, issue_key: str, summary: str,
        body: str, missing: list[str],
    ):
        """建群后向群内发送说明卡片（含缺失成员提示）"""
        from src.card_templates import _build_issue_markdown
        url = f"{self._config.jira_url}/browse/{issue_key}"
        md = (
            f"🔔 **「{self._config.confirm_group_keyword}」需要协调**\n\n"
            f"**{issue_key}** · {summary}\n\n"
            f"[在 Jira 中打开]({url})\n\n"
            f"**触发评论：**\n{self._escape_md(body[:300])}"
        )
        if missing:
            md += (
                f"\n\n⚠️ **以下成员未能自动加入，请相关同事协助拉入：**\n"
                + "\n".join(f"- {m}" for m in missing)
            )
        try:
            from lark_oapi.channel.card import new_card
            card = (
                new_card()
                .header(title=f"🤝 {issue_key} 信息待确认", template="orange")
                .markdown(md)
                .build()
            )
            self._feishu.send_card(chat_id, card.data)
        except Exception as e:
            logger.warning(
                "Failed to send confirm group brief to %s: %s", chat_id, e,
            )

    def _send_confirm_comment_update(
        self, chat_id: str, issue_key: str, summary: str,
        comment: dict, added: list[str], missing: list[str],
    ):
        """已有群时，把新的「信息待确认」评论同步到群

        用卡片消息发送（飞书卡片 Markdown 会被渲染），
        含：评论人、评论内容、Jira 链接；新增成员/缺失成员提示。
        """
        author = comment.get("author", {})
        author_name = author.get("displayName") or author.get("name") or "未知"
        body = (comment.get("body", "") or "").strip()[:300]
        url = f"{self._config.jira_url}/browse/{issue_key}"

        md = (
            f"🔄 **{issue_key}** 有新的「{self._config.confirm_group_keyword}」评论\n\n"
            f"**{summary}**\n\n"
            f"**评论人：** {author_name}"
        )
        if body:
            md += f"\n\n**评论内容：**\n{self._escape_md(body)}"
        md += f"\n\n[在 Jira 中打开]({url})"
        if added:
            md += f"\n\n➕ **本次新增成员 {len(added)} 人**"
        if missing:
            md += (
                f"\n\n⚠️ **以下成员未能自动加入，请相关同事协助拉入：**\n"
                + "\n".join(f"- {m}" for m in missing)
            )
        try:
            from lark_oapi.channel.card import new_card
            card = (
                new_card()
                .header(title=f"🔄 {issue_key} 信息待确认", template="blue")
                .markdown(md)
                .build()
            )
            self._feishu.send_card(chat_id, card.data)
        except Exception as e:
            logger.warning(
                "Failed to send comment update to %s: %s", chat_id, e,
            )

    @staticmethod
    def _escape_md(text: str) -> str:
        """转义飞书卡片 Markdown 特殊字符，防止用户内容破坏排版"""
        return (
            text.replace("|", "\\|")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    def _notify_assignee(self, issue_key: str, assignee_name: str):
        """私信通知经办人（使用卡片，与群通知格式统一）"""
        try:
            users = self._jira.find_user(assignee_name)
            if users:
                email = users[0].get("emailAddress", "")
                open_id = self._user_mapper.get_feishu_open_id(email)
                if open_id:
                    summary = ""
                    try:
                        # 插件 get_issue 需要 userName 且 summary 恒为空，
                        # 改用标准 REST issue_fields（不需要 userName）
                        fields = self._jira.get_issue_fields(issue_key)
                        summary = fields.get("summary", "")
                        issue = {
                            "key": issue_key,
                            "fields": fields,
                            # 补上 self，供 build_notification_card 推导 browse URL
                            "self": (
                                f"{self._config.jira_url.rstrip('/')}"
                                f"/rest/api/2/issue/{issue_key}"
                            ),
                        }
                        card = build_notification_card(
                            "jira:issue_updated", issue, None,
                            changelog={"items": [{
                                "field": "经办人",
                                "fromString": "",
                                "toString": assignee_name,
                            }]},
                        )
                        self._feishu.send_card(
                            open_id, card,
                            receive_id_type="open_id",
                        )
                    except Exception as e:
                        # 兜底：主卡片构建/发送失败时，降级为简单卡片
                        # （Markdown 渲染，issue_key - title 链接到 Jira）
                        logger.warning(
                            "Assignee notification card failed (%s), "
                            "fallback to simple card", e,
                        )
                        url = f"{self._config.jira_url}/browse/{issue_key}"
                        link_text = (
                            f"{issue_key} - {self._escape_md(summary[:80])}"
                            if summary else issue_key
                        )
                        md = (
                            f"🔔 您被指认为 **[{link_text}]({url})** "
                            f"的新经办人，请及时处理。\n\n"
                            f"经办人：{assignee_name}"
                        )
                        try:
                            from lark_oapi.channel.card import new_card
                            simple = (
                                new_card()
                                .header(
                                    title=f"🔔 {issue_key} 经办人变更",
                                    template="blue",
                                )
                                .markdown(md)
                                .build()
                            )
                            self._feishu.send_card(
                                open_id, simple.data,
                                receive_id_type="open_id",
                            )
                        except Exception as e2:
                            logger.warning(
                                "Failed to send simple assignee card: %s", e2,
                            )
        except Exception as e:
            logger.debug("Failed to notify assignee: %s", e)

    def _notify_mentioned_users(
        self, issue_key: str, body: str, comment: dict,
    ):
        """通知被 @mention 的用户（使用卡片，与群通知格式统一）"""
        mentions = re.findall(r'@(\S+)', body)
        for name in mentions:
            try:
                users = self._jira.find_user(name)
                if users:
                    email = users[0].get("emailAddress", "")
                    open_id = self._user_mapper.get_feishu_open_id(email)
                    if open_id:
                        author = comment.get("author", {}).get(
                            "displayName", "某人"
                        )
                        # 构建简单卡片通知
                        from lark_oapi.channel.card import new_card
                        body_preview = body[:200] + ("..." if len(body) > 200 else "")
                        card = (
                            new_card()
                            .header(title=f"💬 有人提到了您 · {issue_key}", template="blue")
                            .markdown(
                                f"**{author}** 在 **{issue_key}** 的评论中提到了您\n\n"
                                f"{body_preview}"
                            )
                            .build()
                        )
                        self._feishu.send_card(
                            open_id, card.data,
                            receive_id_type="open_id",
                        )
            except Exception as e:
                logger.debug("Failed to notify mentioned user: %s", e)

    # ── 事件消费与分发 ──

    async def _process_event(self, event: dict) -> bool:
        """处理单个 Jira Webhook 事件

        Args:
            event: {"type": "jira:issue_created", "data": {原始 webhook 数据}}

        Returns:
            是否成功处理
        """
        event_type = event.get("type", "")
        event_data = event.get("data", {})

        issue = event_data.get("issue", {})
        issue_key = issue.get("key", "")

        logger.info(
            "Processing Jira event: type=%s issue=%s",
            event_type, issue_key,
        )

        # 去重检查：基于事件内容 hash，相同内容才算重复
        if self._is_duplicate_event(event_type, issue_key, event_data):
            logger.info(
                "Duplicate event suppressed: type=%s issue=%s",
                event_type, issue_key,
            )
            return True

        try:
            if event_type == "jira:issue_created":
                self._handle_issue_created(issue)
            elif event_type == "jira:issue_updated":
                changelog = event_data.get("changelog")
                issue_event_type = event_data.get("issue_event_type_name", "")
                # 更精确判断：从 changelog 或 issue_event_type_name 判断是否为评论变更
                comment = None
                has_comment_change = False
                if changelog:
                    for item in changelog.get("items", []):
                        if item.get("field") == "comment":
                            has_comment_change = True
                            break
                if has_comment_change or "comment" in issue_event_type.lower():
                    comment = event_data.get("comment")
                self._handle_issue_updated(issue, changelog, issue_event_type, comment)
            elif event_type == "jira:comment_created":
                comment = event_data.get("comment", {})
                self._handle_comment_created(issue, comment)
            else:
                logger.debug("Unhandled Jira event type: %s", event_type)
                return False

            return True

        except Exception as e:
            logger.error(
                "Failed to process %s event: %s",
                event_type, e, exc_info=True,
            )
            return False

    async def _consume_loop(self):
        """消费循环：持续从 Redis 读取并处理 Jira 事件"""
        self._running = True
        empty_polls = 0

        while self._running:
            event = await pop_jira_event_async(self._redis, timeout=1)
            if event is None:
                empty_polls += 1
                if empty_polls % 60 == 1 and empty_polls > 0:
                    logger.debug(
                        "Jira queue empty, waiting... (%d polls)",
                        empty_polls,
                    )
                continue

            empty_polls = 0
            logger.debug(
                "Processing Jira %s event", event.get("type"),
            )
            await self._process_event(event)

        logger.info("Jira consumer loop ended")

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

        logger.info("Starting Jira event consumer loop...")
        await self._consume_loop()

    async def _shutdown(self, sig=None):
        """优雅关闭"""
        sig_name = signal.Signals(sig).name if sig else "USER"
        logger.info("Received %s, shutting down jira-worker...", sig_name)
        self._running = False

        # 1. 停止健康检查
        if self._health_server:
            await self._health_server.stop()

        # 2. 关闭 Redis
        if self._redis:
            self._redis.close()

        logger.info("Jira-worker shutdown complete")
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

    worker = JiraWorker(config)
    asyncio.run(worker.run())


if __name__ == "__main__":
    main()
