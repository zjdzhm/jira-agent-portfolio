"""
飞书消息/卡片回调事件处理器
处理用户消息、卡片按钮点击、Bot 生命周期事件。
支持从 WS 直接调用，也支持从消息队列消费调用。
"""

import asyncio
import json
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import quote

from src.config import BotConfig
from src.feishu_client import FeishuClient
from src.jira_client import JiraClient
from src.nextcloud_client import NextcloudClient
from src.site_config import SiteConfig
from src.user_mapper import UserMapper
from src.card_templates import (
    build_issue_card,
    build_issue_list_card,
    build_my_issues_card,
    build_search_card,
    build_status_transition_card,
)

logger = logging.getLogger(__name__)


_ISSUE_KEY_PATTERN = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", re.ASCII)


def _build_jira_search_query(query: str) -> tuple[str, str]:
    if not isinstance(query, str) or not 1 <= len(query) <= 200:
        raise ValueError("请输入 1～200 个字符的 Jira 编号或标题关键词。")
    query = query.strip()
    if not query or not any(character.isalnum() for character in query):
        raise ValueError("请输入 Jira 编号或有效的标题关键词。")
    if any(ord(character) < 32 for character in query):
        raise ValueError("请在一行内输入 Jira 编号或标题关键词。")
    if _ISSUE_KEY_PATTERN.fullmatch(query.upper()):
        issue_key = query.upper()
        return issue_key, f'key = "{issue_key}"'
    # 每个空白分隔的词作为 Lucene 字面短语，再转义外层 JQL 字符串。
    clauses = []
    for term in query.split():
        escaped = re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", term)
        phrase = json.dumps(f'"{escaped}"', ensure_ascii=False)
        clauses.append(f"summary ~ {phrase}")
    return query, " AND ".join(clauses) + " ORDER BY updated DESC"


class BotHandlers:
    """Bot 事件处理器"""

    def __init__(
        self,
        config: BotConfig,
        feishu_client: FeishuClient,
        jira_client: JiraClient,
        site_config: SiteConfig,
        user_mapper: UserMapper,
        health_status: Any,  # BotStatus from health_server
        material_transfer_queue=None,
        # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED DEPENDENCY ===
        historical_search_dispatcher=None,
        # === HISTORICAL_SEARCH_INTEGRATION: END ADDED DEPENDENCY ===
    ):
        self._config = config
        self._feishu = feishu_client
        self._jira = jira_client
        self._site_config = site_config
        self._user_mapper = user_mapper
        self._nextcloud = NextcloudClient(config)
        self._material_transfer_queue = material_transfer_queue
        # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED DEPENDENCY ===
        self._historical_search_dispatcher = historical_search_dispatcher
        # === HISTORICAL_SEARCH_INTEGRATION: END ADDED DEPENDENCY ===
        self._health_status = health_status
        self._ready_time = time.time()
        self._bot_name: Optional[str] = None
        self._bot_open_id: Optional[str] = None
        # LLM Agent（懒加载）
        # 未配置 LLM_API_URL 时自动禁用，保持原有关键词匹配行为
        self._agent_enabled = (
            config.agent_config.agent_enabled
            and bool(config.agent_config.llm_api_url)
        )
        self._agent: Optional[Any] = None
        self._create_flow: Optional[Any] = None

    def _fetch_bot_info(self) -> dict:
        """从 Feishu API 获取 bot 信息并缓存"""
        if self._bot_name is None or self._bot_open_id is None:
            try:
                import httpx
                resp = httpx.post(
                    "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                    json={"app_id": self._config.feishu_app_id, "app_secret": self._config.feishu_app_secret},
                    timeout=30,
                )
                token = resp.json()["tenant_access_token"]
                r = httpx.get(
                    "https://open.feishu.cn/open-apis/bot/v3/info",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=10,
                )
                data = r.json()
                bot = data.get("bot", {})
                self._bot_name = bot.get("app_name", "") or ""
                self._bot_open_id = bot.get("open_id", "") or ""
            except Exception as e:
                logger.error("Failed to fetch bot info: %s", e)
                self._bot_name = self._bot_name or ""
                self._bot_open_id = self._bot_open_id or ""
        return {"name": self._bot_name, "open_id": self._bot_open_id}

    def _get_bot_name(self) -> Optional[str]:
        return self._fetch_bot_info()["name"]

    def _get_bot_open_id(self) -> Optional[str]:
        return self._fetch_bot_info()["open_id"]

    # ── 消息处理 ──

    def reset_ready(self):
        """重置就绪时间（WS 重连时调用）"""
        self._ready_time = time.time()
        logger.info("Bot handler ready time reset")

    async def on_message(
        self,
        chat_id: str,
        content_text: str,
        sender_open_id: str,
        raw_mentions: Optional[list] = None,
        message_id: Optional[str] = None,
        chat_type: str = "",
    ):
        """处理收到的消息

        Args:
            chat_id: 群聊 ID
            content_text: 消息文本内容
            sender_open_id: 发送者的 open_id
            raw_mentions: 原始 mentions 列表（每个元素为 dict）
            message_id: 消息 ID
            chat_type: 会话类型（"p2p" 私聊 / "group" 群聊）
        """
        logger.info(
            "on_message called: elapsed=%.1fs chat=%s",
            time.time() - self._ready_time,
            chat_id,
        )

        self._health_status.messages_processed += 1
        content = (content_text or "").strip()

        if not content:
            return

        # content_text 包含 @机器人名称，需要剥离
        import re as _re
        # 从 mentions 中检测是否有提及 bot
        raw_mentions = raw_mentions or []
        bot_open_id = self._get_bot_open_id()
        has_bot_mention = False
        for m in raw_mentions:
            if isinstance(m, dict):
                mid = m.get("id") or m.get("key") or {}
                if isinstance(mid, dict) and mid.get("open_id") == bot_open_id:
                    has_bot_mention = True
                    break
                if mid == bot_open_id:
                    has_bot_mention = True
                    break
            else:
                # SDK 对象兜底
                uid = getattr(m, 'id', None) or getattr(m, 'key', None)
                if uid and getattr(uid, 'open_id', None) == bot_open_id:
                    has_bot_mention = True
                    break
        if has_bot_mention:
            bot_name = self._get_bot_name()
            if bot_name:
                pattern = _re.escape(f'@{bot_name}')
                content = _re.sub(pattern, '', content)
                content = _re.sub(r'\s{2,}', ' ', content).strip()
                logger.info("Stripped bot mention, content now: %s", content)

        logger.info(
            "Message from %s (%s): %s",
            sender_open_id, chat_id, content,
        )

        # 保存发送者用户映射
        self._save_sender_mapping(sender_open_id)

        # 先检查是否有待处理的评论（优先级高于 Agent，避免私聊时评论流程被劫持）
        if self._handle_pending_comment(sender_open_id, content, chat_id):
            return

        # LLM Agent 模式：@机器人 或私聊时进入多轮对话
        if self._agent_enabled and (
            has_bot_mention or self._is_private_chat(chat_id, chat_type)
        ):
            upper = content.upper().strip()
            if _re.match(r'^[A-Z]+-\d+$', upper):
                # 纯 Jira KEY → 直接返回卡片，不经过 LLM
                site = self._site_config.get_site_by_chat(chat_id)
                site_name = site.get("name") if site else None
                jira_user = self._resolve_jira_username(sender_open_id)
                self._handle_issue_query(
                    chat_id, upper, site_name, user_name=jira_user,
                )
                return
            await self._handle_agent(content, sender_open_id, chat_id)
            return

        # 确定站点上下文
        site = self._site_config.get_site_by_chat(chat_id)
        site_name = site.get("name") if site else None

        # 解析发送者的 Jira 用户名（用于插件 API 调用）
        jira_user = self._resolve_jira_username(sender_open_id)

        try:
            # 解析消息并响应
            upper = content.upper().strip()
            if _re.match(r'^[A-Z]+-\d+$', upper):
                self._handle_issue_query(
                    chat_id, upper, site_name, user_name=jira_user,
                )
            elif "我的事项" in content or "我的任务" in content:
                self._handle_my_issues(
                    chat_id, sender_open_id, site,
                )
            elif "最近更新" in content or "最新" in content:
                self._handle_recent_updates(
                    chat_id, site, user_name=jira_user,
                )
            elif "帮助" in content or "help" in content.lower():
                self._send_help(chat_id, site_name)
            else:
                self._handle_keyword_search(
                    chat_id, content.strip(), site, user_name=jira_user,
                )
        except Exception as e:
            logger.error("Error handling message: %s", e, exc_info=True)
            self._feishu.send_text(
                chat_id,
                f"抱歉，处理消息时出现错误：{e}",
            )

    def _is_private_chat(self, chat_id: str, chat_type: str = "") -> bool:
        """判断是否私聊会话（p2p 私聊 或 chat_id 直接是 open_id）"""
        if chat_type == "p2p":
            return True
        return chat_id.startswith("ou_")

    async def _handle_agent(self, content, sender_open_id, chat_id):
        """将消息路由给 LLM Agent 进行多轮对话处理"""
        import asyncio as _asyncio

        # 发送"正在思考..."占位提示
        try:
            self._feishu.send_text(chat_id, "正在思考... 🤔")
        except Exception as e:
            logger.warning("Failed to send thinking indicator: %s", e)

        # 懒加载 Agent 实例（首次使用时 import，避免启动失败）
        if self._agent is None:
            from src.agent.agent import Agent
            from src.agent.llm_client import LLMClient
            from src.agent.session import SessionManager
            from src.agent.tool_registry import registry
            from src.agent.tools import feishu_tools, jira_tools  # noqa: F401 触发工具注册

            llm_client = LLMClient(self._config.agent_config)
            session_mgr = SessionManager(
                self._config.redis_url,
                ttl=self._config.agent_config.agent_session_ttl,
            )
            create_flow_mgr = self._get_create_flow_manager()
            self._agent = Agent(
                config=self._config,
                llm_client=llm_client,
                tool_registry=registry,
                session_manager=session_mgr,
                feishu_client=self._feishu,
                jira_client=self._jira,
                site_config=self._site_config,
                user_mapper=self._user_mapper,
                nextcloud_client=self._nextcloud,
                material_transfer_queue=self._material_transfer_queue,
                create_flow_manager=create_flow_mgr,
                # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED AGENT INJECTION ===
                historical_search_dispatcher=self._historical_search_dispatcher,
                # === HISTORICAL_SEARCH_INTEGRATION: END ADDED AGENT INJECTION ===
                resolve_jira_username=self._resolve_jira_username,
            )

        try:
            await self._agent.run(
                user_message=content,
                sender_open_id=sender_open_id,
                chat_id=chat_id,
            )
        except _asyncio.TimeoutError:
            logger.warning("Agent timeout for %s", sender_open_id)
            self._feishu.send_text(chat_id, "处理超时，请稍后重试。")
        except Exception as e:
            logger.error(
                "Agent error for %s in %s: %s",
                sender_open_id, chat_id, e, exc_info=True,
            )
            self._feishu.send_text(chat_id, "抱歉，处理请求时出现错误，请稍后重试。")

    def _get_create_flow_manager(self):
        if self._create_flow is None:
            from src.agent.session import CreateFlowManager

            self._create_flow = CreateFlowManager(
                self._config.redis_url,
                ttl=self._config.agent_config.agent_session_ttl,
            )
        return self._create_flow

    def _resolve_jira_username(self, open_id: str) -> Optional[str]:
        """根据飞书 open_id 查找 Jira 用户名"""
        return self._user_mapper.get_jira_username_by_open_id(open_id)

    def _save_sender_mapping(self, open_id: str):
        """保存消息发送者的用户映射到 Redis（即使用户没有邮箱也保存）"""
        import redis as redis_lib
        r = redis_lib.from_url(self._config.redis_url)
        # 已有缓存则跳过
        if r.exists(f"user:{open_id}"):
            return
        logger.info("Fetching user info for open_id=%s", open_id)
        try:
            user_info = self._feishu.get_user_by_open_id(open_id)
            if not user_info:
                logger.warning(
                    "No user info for open_id=%s", open_id,
                )
                return

            logger.info(
                "User API: name=%(name)s email=%(email)s", user_info,
            )

            # 读取已有数据，只覆盖非空字段（避免 API 返回空值清空原有数据）
            existing = r.hgetall(f"user:{open_id}")
            if existing:
                existing_decoded = {k.decode(): v.decode() for k, v in existing.items()}
            else:
                existing_decoded = {}

            # 保留已有数据，只覆盖 API 返回的非空字段
            mapping = dict(existing_decoded)
            mapping["open_id"] = open_id
            for field in ("name", "email", "enterprise_email", "user_id", "employee_no"):
                if user_info.get(field):
                    mapping[field] = user_info[field]

            # 主 key: open_id
            r.hset(f"user:{open_id}", mapping=mapping)

            # 副 key: email（如果有）
            user_email = mapping.get("email") or mapping.get("enterprise_email") or ""
            if user_email:
                r.hset(f"user:{user_email}", mapping=mapping)

            logger.info(
                "Saved mapping: %s (name=%s, email=%s)",
                open_id, user_info.get("name"),
                user_info.get("email", "(无邮箱)"),
            )
        except Exception as e:
            logger.error(
                "Failed to save mapping: %s", e, exc_info=True,
            )

    def _handle_issue_query(
        self, chat_id: str, issue_key: str, site_name: Optional[str],
        user_name: Optional[str] = None,
    ):
        """查询并展示 Jira 事项"""
        try:
            fields = "summary,status,assignee,priority,created,updated,description,customfield_10402,customfield_10703"
            issue = self._jira.get_issue(issue_key, fields=fields, user_name=user_name)
            issue.setdefault("self", f"{self._config.jira_url}/rest/api/2/issue/{issue_key}")
            comments = self._jira.get_comments(issue_key)
            # 最新评论放最前面
            comments.reverse()
            card = build_issue_card(issue, site_name, comments)
            self._feishu.send_card(chat_id, card)
        except Exception as e:
            logger.error("Issue query failed: %s", e)
            self._feishu.send_text(
                chat_id,
                f"未找到事项 {issue_key}，请检查 Key 是否正确。\n"
                f"错误：{e}",
            )

    def _handle_view_issue(self, chat_id: str, issue_key: str,
                            user_name: Optional[str] = None):
        """从列表卡片点击查看，发送详细卡片"""
        try:
            fields = "summary,status,assignee,priority,created,updated,description,customfield_10402,customfield_10703"
            issue = self._jira.get_issue(issue_key, fields=fields, user_name=user_name)
            issue.setdefault("self", f"{self._config.jira_url}/rest/api/2/issue/{issue_key}")
            comments = self._jira.get_comments(issue_key)
            comments.reverse()
            site = self._site_config.get_site_by_chat(chat_id)
            site_name = site.get("name") if site else None
            card = build_issue_card(issue, site_name, comments)
            self._feishu.send_card(chat_id, card)
        except Exception as e:
            logger.error("View issue failed: %s", e)
            self._feishu.send_text(
                chat_id,
                f"未找到事项 {issue_key}，请检查 Key 是否正确。\n"
                f"错误：{e}",
            )

    def _handle_my_issues(
        self, chat_id: str, open_id: str, site: Optional[dict],
        receive_id_type: str = "chat_id",
    ):
        """查询用户的未完成事项"""
        self._feishu.send_text(chat_id, "正在查询您的事项...", receive_id_type=receive_id_type)

        try:
            jira_username = self._resolve_jira_username(open_id)
            if not jira_username:
                self._feishu.send_text(chat_id, "❌ 未找到您的邮箱信息，无法关联 Jira 账号。请联系管理员在飞书后台设置邮箱。", receive_id_type=receive_id_type)
                return

            result = self._jira.get_my_issues(
                user_name=jira_username, project_keys=(site or {}).get("jira_project_keys", ""),
            )
            site_name = site.get("name") if site else None
            card = build_my_issues_card(result, site_name=site_name)
            self._feishu.send_card(chat_id, card, receive_id_type=receive_id_type)

        except Exception as e:
            logger.error("Failed to query my issues: %s", e, exc_info=True)
            self._feishu.send_text(chat_id, f"❌ 查询失败：{e}", receive_id_type=receive_id_type)

    def _handle_keyword_search(
        self, chat_id: str, keyword: str, site: Optional[dict],
        user_name: Optional[str] = None,
    ):
        """按关键字搜索事项标题，无结果时降级显示站点列表"""
        self._feishu.send_text(chat_id, f"正在搜索「{keyword}」...")
        site_name = site.get("name") if site else None
        try:
            project_jql = f"AND project IN ({site.get('jira_project_keys', '*')})" if site else ""
            jql = f"summary ~ \"{keyword}\" {project_jql} ORDER BY updated DESC".strip()
            result = self._jira.jql(jql, fields="summary,status,priority,assignee,updated",
                                     limit=10, user_name=user_name)
            issues = result.get("issues", [])
            if issues:
                import urllib.parse as _urlparse
                search_jql = f"summary ~ \"{keyword}\" {project_jql} ORDER BY updated DESC".strip()
                search_url = f"{self._config.jira_url}/issues/?jql={_urlparse.quote(search_jql)}"
                card = build_issue_list_card(issues, site_name=site_name,
                                              title=f"搜索: {keyword}", jql_url=search_url)
                self._feishu.send_card(chat_id, card)
                return
        except Exception as e:
            logger.error("Keyword search failed: %s", e)

        # 搜不到或报错 → 展示绑定站点的最近更新列表
        if not site:
            logger.debug("No site bound for chat %s", chat_id)
            self._feishu.send_text(chat_id, "未找到相关内容，请先绑定站点以查看关联事项。")
            return
        project_keys = site.get('jira_project_keys', '').strip()
        logger.info("Fallback for chat %s: site=%s keys=%s", chat_id, site.get("name"), project_keys)
        if not project_keys:
            self._feishu.send_text(chat_id, "未找到相关内容，当前站点未配置项目 Key，无法列出关联事项。")
            return
        self._feishu.send_text(chat_id, f"未找到「{keyword}」相关内容，以下是该站点最近更新的事项：")
        try:
            # 按级联字段过滤（与 jira_worker._get_site_for_issue 逻辑一致）
            site_val = site.get("jira_field_value", "").strip()
            site_filter = ""
            if site_val:
                parts = site_val.split(" - ", 1)
                if len(parts) > 1:
                    site_filter = f'AND "测试现场" in cascadeOption("{parts[0]}", "{parts[1]}")'
                else:
                    site_filter = f'AND "测试现场" in cascadeOption("{parts[0]}")'
            recent_jql = f"project IN ({project_keys}) {site_filter} ORDER BY updated DESC".strip()
            recent = self._jira.jql(recent_jql, fields="summary,status,updated",
                                     limit=10, user_name=user_name)
            recent_issues = recent.get("issues", [])
            if recent_issues:
                import urllib.parse as _urlparse
                jql_url = f"{self._config.jira_url}/issues/?jql={_urlparse.quote(recent_jql)}"
                card = build_issue_list_card(recent_issues, site_name=site_name,
                                              title="最近更新", jql_url=jql_url)
                self._feishu.send_card(chat_id, card)
        except Exception as e:
            logger.error("Fallback query failed: %s", e)
            self._feishu.send_text(chat_id, f"❌ 查询失败：{e}")
        return

    def _handle_recent_updates(
        self, chat_id: str, site: Optional[dict],
        user_name: Optional[str] = None,
    ):
        """查询最近更新的事项"""
        if site:
            jql = (
                f"project IN ({site.get('jira_project_keys', '*')}) "
                f"AND updated >= -2d ORDER BY updated DESC"
            )
        else:
            jql = "updated >= -2d ORDER BY updated DESC"

        try:
            result = self._jira.jql(jql, fields="summary,status,updated", limit=10,
                                    user_name=user_name)
            issues = result.get("issues", [])
            site_name = site.get("name") if site else None
            import urllib.parse as _urlparse
            jql_url = f"{self._config.jira_url}/issues/?jql={_urlparse.quote(jql)}" if issues else None
            card = build_issue_list_card(
                issues, site_name, "最近更新的事项", jql_url=jql_url,
            )
            self._feishu.send_card(chat_id, card)
        except Exception as e:
            logger.error("Recent updates query failed: %s", e)
            self._feishu.send_text(chat_id, f"查询失败：{e}")

    def _send_help(self, chat_id: str, site_name: Optional[str]):
        """发送帮助信息"""
        site_hint = (
            f"当前群绑定站点：**{site_name}**\n\n" if site_name else ""
        )
        help_text = (
            f"{site_hint}"
            "**Jira Agent 使用帮助**\n\n"
            "**查询事项**\n"
            "发送 Issue Key，如：`PROJ-123`\n\n"
            "**其他命令**\n"
            "• `我的事项` - 查看我的未完成任务\n"
            "• `最近更新` - 最近更新的事项\n"
            "• `帮助` - 显示此帮助\n\n"
            "**卡片按钮**\n"
            "• 查看详情 - 在 Jira 中打开\n"
            "• 添加评论 - 直接添加评论\n"
            "• 刷新 - 获取最新状态"
        )
        self._feishu.send_text(chat_id, help_text)

    # ── 卡片回调处理 ──

    async def on_card_action(
        self,
        action_value: dict,
        operator_open_id: str,
        chat_id: str,
        message_id: Optional[str] = None,
        form_value: Optional[dict] = None,
    ):
        """处理卡片按钮点击

        Args:
            action_value: 按钮 action value 字典
            operator_open_id: 操作者的 open_id
            chat_id: 群聊 ID
            message_id: 消息 ID（用于更新卡片）
            form_value: 表单输入，独立于按钮携带的固定参数
        """
        action_type = action_value.get("type", "")
        issue_key = action_value.get("issue_key", "")

        logger.info(
            "Card action: %s from %s (issue: %s)",
            action_type, operator_open_id, issue_key,
        )

        # 解析操作者的 Jira 用户名
        jira_user = self._resolve_jira_username(operator_open_id)
        if not jira_user:
            self._feishu.send_text(
                chat_id,
                "❌ 未找到您的邮箱信息，无法关联 Jira 账号。请联系管理员在飞书后台设置邮箱。",
            )
            return

        if action_type == "search_jira":
            await asyncio.to_thread(
                self._handle_jira_search, chat_id, form_value, jira_user, message_id,
                operator_open_id=operator_open_id,
            )
        elif action_type == "related_issues":
            await asyncio.to_thread(self._handle_related_issues, chat_id, issue_key, jira_user)
        elif action_type == "refresh_issue" and issue_key:
            self._handle_refresh(chat_id, message_id, issue_key, user_name=jira_user)
        elif action_type == "add_comment_prompt" and issue_key:
            self._handle_add_comment_prompt(operator_open_id, chat_id, issue_key)
        elif action_type == "quick_reply" and issue_key:
            self._handle_quick_reply(operator_open_id, chat_id, message_id, issue_key)
        elif action_type == "view_issue":
            self._handle_view_issue(chat_id, issue_key, user_name=jira_user)
        elif action_type == "change_status" and issue_key:
            self._handle_change_status(chat_id, issue_key, user_name=jira_user)
        elif action_type == "transition_issue" and issue_key:
            transition_id = action_value.get("transition_id", "")
            self._handle_transition_issue(
                chat_id, message_id, issue_key, transition_id, user_name=jira_user,
                resolution=action_value.get("resolution"),
            )
        else:
            logger.warning("Unknown card action: %s", action_type)

    def _search_filters(self, form_value: Optional[dict], operator_open_id: str) -> tuple[dict, str]:
        if form_value is not None and not isinstance(form_value, dict):
            raise ValueError("筛选条件无效，请重新打开搜索卡片。")
        form_value = form_value or {}
        if "assignee_query" in form_value:
            raise ValueError("请重新点击「搜索Jira」或「我的Jira」，使用新版人员下拉卡片。")
        filters = {"query": "", "assignee": operator_open_id, "view": "unresolved"}
        for name, limit in (("query", 200), ("assignee", 67), ("view", 10)):
            value = form_value.get(name, filters[name])
            if not isinstance(value, str) or len(value) > limit or any(ord(char) < 32 for char in value):
                raise ValueError("筛选条件无效或过长，请重新输入。")
            filters[name] = value.strip()
        if filters["view"] not in {"unresolved", "resolved", "all"}:
            raise ValueError("请选择未解决、已解决或全部状态。")
        if not re.fullmatch(r"ou_[A-Za-z0-9_-]{1,64}", filters["assignee"]):
            raise ValueError("请从下拉列表选择经办人。")
        query_filter = ""
        if filters["query"]:
            _, query_filter = _build_jira_search_query(filters["query"])
        return filters, query_filter.removesuffix(" ORDER BY updated DESC")

    def _handle_jira_search(self, chat_id: str, form_value: Optional[dict], user_name: str,
                           message_id: Optional[str] = None, *, operator_open_id: str,
                           receive_id_type="chat_id", load_results=True):
        try:
            filters, query_filter = self._search_filters(form_value, operator_open_id)
        except ValueError as error:
            self._feishu.send_text(chat_id, str(error), receive_id_type=receive_id_type)
            return
        stage = "加载人员列表"
        try:
            assignees = self._user_mapper.list_feishu_open_ids()
            assignee = user_name if filters["assignee"] == operator_open_id else self._resolve_jira_username(filters["assignee"])
            if not assignee:
                self._feishu.send_text(chat_id, "所选人员未匹配到 Jira 账号，请联系管理员核对邮箱映射。", receive_id_type=receive_id_type)
                return
            stage = "查询工单"
            result = self._jira.get_my_issues(
                user_name, limit=20, assignee=assignee, view=filters["view"], query_filter=query_filter,
            ) if load_results else None
            stage = "生成卡片"
            card = build_search_card(result, filters, assignees)
            if len(json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 30 * 1024:
                self._feishu.send_text(chat_id, "搜索卡片内容过多，请缩小关键词或状态范围后重试。", receive_id_type=receive_id_type)
                return
            stage = "更新卡片" if message_id else "发送卡片"
            if message_id:
                self._feishu.update_message(message_id, card)
            else:
                self._feishu.send_card(chat_id, card, receive_id_type=receive_id_type)
        except Exception:
            logger.exception("Jira menu search failed at %s", stage)
            self._feishu.send_text(chat_id, f"{stage}失败，请稍后重试。", receive_id_type=receive_id_type)

    def _handle_related_issues(self, chat_id: str, issue_key: str, user_name: str):
        if (not isinstance(issue_key, str) or len(issue_key) > 200
                or not _ISSUE_KEY_PATTERN.fullmatch(issue_key)):
            self._feishu.send_text(chat_id, "事项编号无效，请重新搜索。")
            return
        try:
            # 先校验主事项可见，避免通过隐藏事项的编号探测其关联关系。
            source = self._jira.jql(f'key = "{issue_key}"', limit=1, user_name=user_name)
        except Exception:
            logger.exception("Related search source lookup failed for %s", issue_key)
            self._feishu.send_text(chat_id, "关联事项查询失败，请稍后重试。")
            return
        if not source.get("issues"):
            self._feishu.send_text(chat_id, "事项不存在或您没有查看权限。")
            return
        jql = f'issue in linkedIssues("{issue_key}") ORDER BY updated DESC'
        self._send_search_results(chat_id, jql, f"{issue_key} 的关联事项", user_name)

    def _send_search_results(self, chat_id: str, jql: str, title: str, user_name: str):
        try:
            result = self._jira.jql(
                jql, fields="summary,status,priority,assignee,updated",
                limit=20, user_name=user_name,
            )
            search_url = f"{self._config.jira_url}/issues/?jql={quote(jql, safe='')}"
            card = build_issue_list_card(
                result.get("issues") or [], title=title, jql_url=search_url,
                jira_url=self._config.jira_url, total=result.get("total"), show_related=True,
                group_by_status=True,
            )
            self._feishu.send_card(chat_id, card)
        except Exception:
            logger.exception("Jira menu search failed")
            self._feishu.send_text(chat_id, "查询失败，请稍后重试。可在原输入框重新点击确认查询。")

    def _handle_refresh(self, chat_id: str, message_id: str, issue_key: str,
                         user_name: Optional[str] = None):
        """刷新事项卡片（原地更新，不产生新消息）"""
        if not message_id:
            logger.warning("Refresh skipped: no message_id")
            return
        try:
            fields = "summary,status,assignee,priority,created,updated,description,customfield_10402,customfield_10703"
            issue = self._jira.get_issue(issue_key, fields=fields, user_name=user_name)
            issue.setdefault("self", f"{self._config.jira_url}/rest/api/2/issue/{issue_key}")
            comments = self._jira.get_comments(issue_key)
            comments.reverse()  # 最新评论放最前面，与 _handle_view_issue 保持一致
            site = self._site_config.get_site_by_chat(chat_id)
            site_name = site.get("name") if site else None
            card = build_issue_card(issue, site_name, comments)
            self._feishu.update_message(message_id, card)
        except Exception as e:
            logger.error("Refresh failed: %s", e)

    def _handle_add_comment_prompt(
        self, operator_open_id: str, chat_id: str, issue_key: str,
    ):
        """提示用户输入评论内容，并将用户会话标记为等待评论输入"""
        import redis as redis_lib
        r = redis_lib.from_url(self._config.redis_url)
        # 存储用户的待评论状态（expire 5 分钟）
        state_key = f"pending_comment:{operator_open_id}"
        r.setex(state_key, 300, issue_key)
        self._feishu.send_text(
            chat_id,
            f"请直接输入您要添加到 {issue_key} 的评论内容：\n"
            f"（5 分钟内有效）",
        )

    def _handle_pending_comment(self, open_id: str, text: str, chat_id: str,
                                user_name: Optional[str] = None):
        """处理用户回复的评论内容"""
        import redis as redis_lib
        r = redis_lib.from_url(self._config.redis_url)
        state_key = f"pending_comment:{open_id}"
        issue_key = r.get(state_key)
        if not issue_key:
            return False  # 没有待处理的评论
        issue_key = issue_key.decode()
        r.delete(state_key)

        try:
            # 解析操作者的 Jira 用户名
            if not user_name:
                user_name = self._resolve_jira_username(open_id)
            if not user_name:
                self._feishu.send_text(
                    chat_id,
                    "❌ 未找到您的邮箱信息，无法关联 Jira 账号。请联系管理员在飞书后台设置邮箱。",
                )
                return True
            # 添加评论到 Jira
            self._jira.add_comment(issue_key, text, user_name=user_name)
            self._feishu.send_text(
                chat_id,
                f"✅ 已成功为 {issue_key} 添加评论。",
            )
            return True
        except Exception as e:
            logger.error("Failed to add comment: %s", e)
            self._feishu.send_text(
                chat_id,
                f"❌ 添加评论失败：{e}",
            )
            return True  # 已处理（失败也算处理）

    def _handle_quick_reply(
        self, operator_open_id: str, chat_id: str,
        message_id: Optional[str], issue_key: str,
    ):
        """处理快速回复（预留，暂未实现）"""
        logger.info(
            "Quick reply not implemented: issue=%s user=%s",
            issue_key, operator_open_id,
        )
        self._feishu.send_text(
            chat_id,
            f"快速回复功能开发中，请使用「添加评论」按钮。",
        )

    # ── 状态流转 ──

    def _handle_change_status(self, chat_id: str, issue_key: str,
                               user_name: Optional[str] = None):
        """查询可用流转并展示流转选择卡片"""
        try:
            # 获取事项信息和可用流转
            fields = "summary,status"
            issue = self._jira.get_issue(issue_key, fields=fields, user_name=user_name)
            fields_data = issue.get("fields", {})
            current_status = fields_data.get("status", {}).get("name", "未知")
            summary = fields_data.get("summary", "")

            transitions = self._jira.get_transitions(issue_key, user_name=user_name)

            card = build_status_transition_card(
                issue_key=issue_key,
                current_status=current_status,
                summary=summary,
                transitions=transitions,
            )
            self._feishu.send_card(chat_id, card)
        except Exception as e:
            logger.error("Failed to show transitions for %s: %s", issue_key, e)
            self._feishu.send_text(
                chat_id,
                f"❌ 查询状态流转失败：{e}",
            )

    def _handle_transition_issue(
        self, chat_id: str, message_id: Optional[str],
        issue_key: str, transition_id: str,
        user_name: Optional[str] = None,
        resolution: Optional[str] = None,
    ):
        """执行状态流转并发送新卡片"""
        try:
            # 记录流转前的状态
            before = self._jira.get_issue(issue_key, fields="status", user_name=user_name)
            before_status = before.get("fields", {}).get("status", {}).get("name", "未知")

            self._jira.transition_issue(
                issue_key, transition_id, user_name=user_name, resolution=resolution,
            )
            logger.info(
                "Transitioned %s with id=%s (before: %s)",
                issue_key, transition_id, before_status,
            )

            # 重新获取完整事项信息并发送新卡片
            fields = "summary,status,assignee,priority,created,updated,description,customfield_10402,customfield_10703"
            issue = self._jira.get_issue(issue_key, fields=fields, user_name=user_name)
            after_status = issue.get("fields", {}).get("status", {}).get("name", "未知")

            issue.setdefault("self", f"{self._config.jira_url}/rest/api/2/issue/{issue_key}")
            comments = self._jira.get_comments(issue_key)
            comments.reverse()
            site = self._site_config.get_site_by_chat(chat_id)
            site_name = site.get("name") if site else None
            card = build_issue_card(issue, site_name, comments)
            self._feishu.send_card(chat_id, card)

            if after_status == before_status:
                logger.warning(
                    "Status unchanged after transition %s id=%s (%s)",
                    issue_key, transition_id, after_status,
                )
                self._feishu.send_text(
                    chat_id,
                    f"⚠️ {issue_key} 状态未发生变化（当前：{after_status}），"
                    f"可能是流转卡片已过期，请重新点击「变更状态」查看最新可用选项。",
                )
        except Exception as e:
            logger.error(
                "Failed to transition %s: %s", issue_key, e,
            )
            self._feishu.send_text(
                chat_id,
                f"❌ 状态变更失败：{e}",
            )

    # ── Bot 生命周期 ──

    def on_bot_added(self, chat_id: str, operator_open_id: str):
        """机器人被加入群聊"""
        logger.info(
            "Bot added to chat: %s by %s",
            chat_id, operator_open_id,
        )
        self._feishu.send_text(
            chat_id,
            "大家好！我是 **Jira Agent** 🤖\n\n"
            "我会在此群推送相关 Jira 事项的通知。\n"
            "管理员请使用管理 API 绑定此群到对应站点。\n\n"
            "发送 `帮助` 查看使用说明。",
        )

    def on_bot_leave(self, chat_id: str):
        """机器人被移出群聊"""
        logger.info("Bot removed from chat: %s", chat_id)
        try:
            self._site_config.delete_site_by_chat(chat_id)
        except Exception as e:
            logger.debug("Cleanup chat site index error: %s", e)

    # ── Bot 菜单处理（从消息队列消费） ──

    def handle_bot_menu(self, event_key: str, open_id: str):
        """处理 bot 菜单点击事件"""
        # 确保用户信息已保存到 Redis
        self._save_sender_mapping(open_id)
        try:
            if event_key in {'SearchJira', 'MyJira'}:
                jira_user = self._resolve_jira_username(open_id)
                if not jira_user:
                    self._feishu.send_text(open_id, "未找到您的 Jira 账号，请联系管理员核对邮箱。", receive_id_type="open_id")
                    return
                self._handle_jira_search(open_id, {}, jira_user, operator_open_id=open_id,
                                         receive_id_type="open_id", load_results=event_key == 'MyJira')
            elif event_key == 'CreateJiraDraft':
                self._feishu.send_text(
                    open_id,
                    "📝 创建 Jira Issue 功能开发中，敬请期待...",
                    receive_id_type="open_id",
                )
        except Exception as e:
            logger.error("Failed to handle bot menu: %s", e, exc_info=True)
