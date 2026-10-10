"""测试 Agent 在 on_message 中的路由逻辑"""

import pytest
from unittest.mock import AsyncMock, MagicMock

from src.handlers import BotHandlers


@pytest.fixture
def handlers():
    config = MagicMock(redis_url="redis://localhost:6379/0")
    config.agent_config.agent_enabled = True
    config.agent_config.llm_api_url = "https://llm.example.com/v1"
    feishu = MagicMock()
    jira = MagicMock()
    site_config = MagicMock()
    user_mapper = MagicMock()
    health_status = MagicMock()
    return BotHandlers(config, feishu, jira, site_config, user_mapper, health_status)


def setup_routing(handlers, mention_bot=True):
    """屏蔽与 Agent 路由无关的外部调用"""
    handlers._get_bot_open_id = MagicMock(return_value="ou_bot")
    handlers._get_bot_name = MagicMock(return_value="机器人")
    handlers._save_sender_mapping = MagicMock()
    handlers._handle_pending_comment = MagicMock(return_value=False)
    handlers._resolve_jira_username = MagicMock(return_value=None)
    handlers._handle_agent = AsyncMock()


@pytest.mark.asyncio
class TestAgentRouting:
    async def test_mention_triggers_agent(self, handlers):
        """@机器人 → 进入 Agent 模式，内容剥离 @提及"""
        setup_routing(handlers)
        await handlers.on_message(
            chat_id="oc_1",
            content_text="@机器人 查下 PROJ-1",
            sender_open_id="ou_1",
            raw_mentions=[{"id": {"open_id": "ou_bot"}}],
            message_id="om_1",
            chat_type="group",
        )
        handlers._handle_agent.assert_awaited_once()
        content, sender, chat = handlers._handle_agent.await_args.args
        assert content == "查下 PROJ-1"
        assert sender == "ou_1"
        assert chat == "oc_1"

    async def test_no_mention_falls_through_to_keywords(self, handlers):
        """群聊未 @机器人 → 走原有关键词匹配，不触发 Agent"""
        setup_routing(handlers)
        await handlers.on_message(
            chat_id="oc_1",
            content_text="帮助",
            sender_open_id="ou_1",
            raw_mentions=[],
            message_id="om_1",
            chat_type="group",
        )
        handlers._handle_agent.assert_not_awaited()
        # 原有帮助流程照常执行
        assert handlers._feishu.send_text.called

    async def test_private_chat_triggers_agent(self, handlers):
        """p2p 私聊 → 进入 Agent 模式（无需 @）"""
        setup_routing(handlers)
        await handlers.on_message(
            chat_id="oc_p2p",
            content_text="帮我查下我的事项",
            sender_open_id="ou_1",
            raw_mentions=[],
            message_id="om_1",
            chat_type="p2p",
        )
        handlers._handle_agent.assert_awaited_once()

    async def test_open_id_as_chat_id_private(self, handlers):
        """chat_id 直接是 open_id（无 chat_type）→ 视为私聊"""
        setup_routing(handlers)
        await handlers.on_message(
            chat_id="ou_1",
            content_text="你好",
            sender_open_id="ou_1",
            raw_mentions=[],
            message_id="om_1",
        )
        handlers._handle_agent.assert_awaited_once()

    async def test_agent_disabled(self, handlers):
        """AGENT_ENABLED=false → @机器人也不进 Agent，走关键词"""
        handlers._agent_enabled = False
        setup_routing(handlers)
        await handlers.on_message(
            chat_id="oc_1",
            content_text="@机器人 帮助",
            sender_open_id="ou_1",
            raw_mentions=[{"id": {"open_id": "ou_bot"}}],
            message_id="om_1",
            chat_type="group",
        )
        handlers._handle_agent.assert_not_awaited()
        assert handlers._feishu.send_text.called

    async def test_no_llm_url_disables_agent(self):
        """未配置 LLM_API_URL → 即使 AGENT_ENABLED=true 也自动禁用 Agent"""
        config = MagicMock(redis_url="redis://localhost:6379/0")
        config.agent_config.agent_enabled = True
        config.agent_config.llm_api_url = ""
        h = BotHandlers(
            config, MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(),
        )
        assert h._agent_enabled is False

    async def test_pending_comment_priority(self, handlers):
        """待处理评论流程优先于 Agent（避免私聊评论被劫持）"""
        setup_routing(handlers)
        handlers._handle_pending_comment = MagicMock(return_value=True)
        await handlers.on_message(
            chat_id="ou_1",
            content_text="这是一条评论",
            sender_open_id="ou_1",
            raw_mentions=[],
            message_id="om_1",
            chat_type="p2p",
        )
        handlers._handle_agent.assert_not_awaited()

    async def test_private_chat_no_mention_in_group(self, handlers):
        """群聊未 @ → 即便私聊检测为假也走关键词"""
        setup_routing(handlers)
        await handlers.on_message(
            chat_id="oc_1",
            content_text="帮助",
            sender_open_id="ou_1",
            raw_mentions=[],
            message_id="om_1",
            chat_type="group",
        )
        handlers._handle_agent.assert_not_awaited()

    async def test_issue_key_mention_returns_card(self, handlers):
        """@机器人 发纯 Jira KEY → 直接卡片查询，不经过 LLM"""
        setup_routing(handlers)
        handlers._handle_issue_query = MagicMock()
        await handlers.on_message(
            chat_id="oc_1",
            content_text="@机器人 PROJ-1",
            sender_open_id="ou_1",
            raw_mentions=[{"id": {"open_id": "ou_bot"}}],
            message_id="om_1",
            chat_type="group",
        )
        handlers._handle_agent.assert_not_awaited()
        handlers._handle_issue_query.assert_called_once()
        args = handlers._handle_issue_query.call_args.args
        assert args[1] == "PROJ-1"  # @提及已剥离，KEY 保留

    async def test_issue_key_private_returns_card(self, handlers):
        """私聊发纯 Jira KEY → 直接卡片查询，不经过 LLM"""
        setup_routing(handlers)
        handlers._handle_issue_query = MagicMock()
        await handlers.on_message(
            chat_id="ou_1",
            content_text="SMTAOITS-5580",
            sender_open_id="ou_1",
            raw_mentions=[],
            message_id="om_1",
            chat_type="p2p",
        )
        handlers._handle_agent.assert_not_awaited()
        handlers._handle_issue_query.assert_called_once()

    async def test_issue_key_with_text_goes_to_agent(self, handlers):
        """KEY 带其他文字（如'查下 PROJ-1'）→ 仍走 Agent"""
        setup_routing(handlers)
        await handlers.on_message(
            chat_id="oc_1",
            content_text="@机器人 查下 PROJ-1",
            sender_open_id="ou_1",
            raw_mentions=[{"id": {"open_id": "ou_bot"}}],
            message_id="om_1",
            chat_type="group",
        )
        handlers._handle_agent.assert_awaited_once()


@pytest.mark.asyncio
class TestHandleAgent:
    async def test_thinking_indicator_sent(self, handlers):
        """进入 Agent 前发送'正在思考...'占位"""
        handlers._feishu.send_text = MagicMock()
        fake_agent = MagicMock()
        fake_agent.run = AsyncMock()
        handlers._agent = fake_agent
        await handlers._handle_agent("查下 PROJ-1", "ou_1", "oc_1")
        first_call = handlers._feishu.send_text.call_args_list[0]
        assert first_call.args[0] == "oc_1"
        assert "思考" in first_call.args[1]

    async def test_agent_error_sends_fallback(self, handlers):
        """Agent 异常 → 发送兜底错误提示"""
        handlers._feishu.send_text = MagicMock()
        fake_agent = MagicMock()
        fake_agent.run = AsyncMock(side_effect=Exception("boom"))
        handlers._agent = fake_agent
        await handlers._handle_agent("查下 PROJ-1", "ou_1", "oc_1")
        sent = [c.args[1] for c in handlers._feishu.send_text.call_args_list]
        assert any("出现错误" in s for s in sent)

    async def test_agent_timeout_sends_fallback(self, handlers):
        """Agent 超时 → 发送超时提示"""
        import asyncio
        handlers._feishu.send_text = MagicMock()
        fake_agent = MagicMock()
        fake_agent.run = AsyncMock(side_effect=asyncio.TimeoutError())
        handlers._agent = fake_agent
        await handlers._handle_agent("查下 PROJ-1", "ou_1", "oc_1")
        sent = [c.args[1] for c in handlers._feishu.send_text.call_args_list]
        assert any("超时" in s for s in sent)

    async def test_lazy_init_creates_agent(self, handlers):
        """首次调用懒加载创建 Agent 实例"""
        import src.agent.agent as agent_mod
        handlers._feishu.send_text = MagicMock()

        with pytest.MonkeyPatch.context() as mp:
            fake_agent_cls = MagicMock()
            fake_instance = MagicMock()
            fake_instance.run = AsyncMock()
            fake_agent_cls.return_value = fake_instance
            mp.setattr(agent_mod, "Agent", fake_agent_cls)

            await handlers._handle_agent("查下 PROJ-1", "ou_1", "oc_1")

        # Agent 实例被创建并缓存
        assert handlers._agent is not None
        fake_agent_cls.assert_called_once()
        fake_instance.run.assert_awaited_once_with(
            user_message="查下 PROJ-1",
            sender_open_id="ou_1",
            chat_id="oc_1",
        )
