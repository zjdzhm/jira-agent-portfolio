"""测试 Agent 编排器多轮对话循环"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.agent.agent import Agent, SYSTEM_PROMPT
from src.agent.llm_client import LLMClient, LLMClientError
from src.agent.session import SessionManager
from src.agent.tool_registry import ToolRegistry
from src.config import AgentConfig
from tests.agent.helpers import create_metadata
from tests.agent.test_create_flow import _manager


def test_creation_confirmation_policy_warns_once_and_keeps_user_choice():
    from src.agent.tools.jira_tools import registry

    assert "同一次建单的同一重复事项只提醒一次" in SYSTEM_PROMPT
    assert "字段修改、元数据复查或再次命中同一事项，都不重复该提醒" in SYSTEM_PROMPT
    assert "本轮直接调用 create_issue" in SYSTEM_PROMPT
    assert "用户取消、不建、否定或仅提问不算确认" in SYSTEM_PROMPT
    assert "本次已创建成功则报告真实编号，不重复调用 create_issue" in SYSTEM_PROMPT
    definition = next(item["function"] for item in registry.get_tool_definitions()
                      if item["function"]["name"] == "create_issue")
    assert "“确定创建”与“确认创建”等明确同义表达均有效" in definition["description"]
    assert "不重复预览或再次确认" in definition["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "确定创建", "可以，就按刚才那份提交", "先不要提交", "确定创建是什么意思？", "先改优先级再给预览",
])
async def test_user_words_are_preserved_for_model_and_history(message):
    reply = {"role": "assistant", "content": "请补充到期日。"}
    agent, llm, _, session = make_agent([reply, reply])

    await agent.run(message, "ou_1", "oc_1")

    for request in llm.chat.call_args_list:
        user_messages = [item for item in request.args[0] if item["role"] == "user"]
        assert user_messages[-1]["content"] == message
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert saved[0] == {"role": "user", "content": message}


class FakeConfig:
    def __init__(self, max_iterations=5):
        self.agent_config = AgentConfig(
            llm_api_url="https://llm.example.com/v1",
            llm_api_key="k",
            llm_model="m",
            agent_max_iterations=max_iterations,
        )


def make_registry():
    r = ToolRegistry()

    @r.register(
        name="get_issue",
        description="获取事项",
        parameters={
            "type": "object",
            "properties": {"issue_key": {"type": "string"}},
            "required": ["issue_key"],
        },
    )
    async def get_issue(issue_key: str, **context):
        return {"key": issue_key, "summary": "测试事项"}

    @r.register(
        name="prepare_issue_material_upload",
        description="准备上传目录",
        parameters={
            "type": "object",
            "properties": {"issue_key": {"type": "string"}},
        },
    )
    async def prepare_issue_material_upload(issue_key: str = "", **context):
        return {"result": f"{issue_key} 的上传目录已准备完成"}

    return r


def make_agent(llm_sequence=None, max_iterations=5):
    """构造 Agent + 全套 mock"""
    llm = AsyncMock()
    if llm_sequence:
        llm.chat.side_effect = llm_sequence

    session = SessionManager("redis://localhost:6379/0")
    session._redis = MagicMock()
    session._redis.get.return_value = None

    feishu = MagicMock()
    feishu.send_text = MagicMock()

    agent = Agent(
        config=FakeConfig(max_iterations=max_iterations),
        llm_client=llm,
        tool_registry=make_registry(),
        session_manager=session,
        feishu_client=feishu,
        jira_client=MagicMock(),
        create_flow_manager=_manager(),
        resolve_jira_username=lambda oid: "wukangle",
    )
    agent._jira.get_create_metadata = MagicMock(wraps=create_metadata)
    return agent, llm, feishu, session


def tool_call_message(tool_name, arguments, call_id="call_1"):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(arguments)},
            }
        ],
    }


@pytest.mark.asyncio
class TestAgentRun:
    async def test_prd_reading_uses_existing_plain_text_preview(self):
        from src.agent.tools.feishu_tools import read_feishu_document

        url = "https://example.feishu.cn/docx/doccn1234567890"
        agent, llm, feishu, session = make_agent([
            tool_call_message("read_feishu_document", {"url": url}),
            {"role": "assistant", "content": "创建预览：支持扫码登录。请确认是否创建。"},
        ])
        agent._registry.register("read_feishu_document", "读取文档")(read_feishu_document)
        feishu.read_document.return_value = {"url": url, "title": "登录需求", "content": "支持扫码登录"}
        await agent.run("根据文档创建工单 " + url, "ou_1", "oc_1")
        feishu.read_document.assert_called_once_with(url)
        agent._jira.create_issue.assert_not_called()
        feishu.send_text.assert_called_once_with("oc_1", "创建预览：支持扫码登录。请确认是否创建。")
        saved = json.loads(session._redis.setex.call_args.args[2])
        assert saved[-1]["content"] == "创建预览：支持扫码登录。请确认是否创建。"
        assert all("preview_prd_issue" != tool["function"]["name"] for tool in llm.chat.call_args.kwargs["tools"])

    @pytest.mark.parametrize("confirmation", ["确认创建", "确定创建", "仍然新建", "按这个创建"])
    async def test_prd_confirmation_reuses_user_link_after_model_typo(self, confirmation):
        from src.agent.tools.jira_tools import create_issue

        url = "https://example.feishu.cn/wiki/wikcn123W4567890"
        wrong_url = url.replace("123W", "123U")
        summary = "优化路径规划，减少拍摄时间。"
        agent, llm, feishu, session = make_agent([
            tool_call_message("create_issue", {
                "project_key": "INSPREQ", "summary": "路径规划", "issuetype_name": "产品规划",
                "description": summary, "prd_url": wrong_url,
            }),
        ])
        agent._registry.register("create_issue", "创建事项")(create_issue)
        agent._jira.create_issue.return_value = {"key": "INSPREQ-43"}
        agent._config.jira_url = "https://jira.example.com"
        agent._jira.get_issue.return_value = {"key": "INSPREQ-43", "fields": {"summary": "路径规划"}}
        feishu.get_document_info.return_value = {"url": url, "document_id": "doccn1234567890"}
        session._redis.get.return_value = json.dumps([
            {"role": "user", "content": "根据 PRD 建单 " + url},
            {"role": "assistant", "content": "预览：" + summary + " 原 PRD：" + wrong_url
             + "。已有相同需求 INSPREQ-4，继续创建会重复，请确认是否仍要新建。"},
        ])
        await agent.run(confirmation, "ou_1", "oc_1")
        assert agent._jira.create_issue.call_count == 1
        assert agent._jira.create_issue.call_args.kwargs["description"] == summary + "\n\n原 PRD：" + url
        feishu.get_document_info.assert_called_once_with(url)
        feishu.write_document_issue_link.assert_called_once_with(url, "doccn1234567890", "INSPREQ-43")
        feishu.send_card.assert_called_once()
        assert feishu.send_card.call_args.args[0] == "oc_1"
        receipt = "已在 INSPREQ 创建 产品规划 事项 INSPREQ-43（标题: 路径规划）；Jira 链接已写回原 PRD"
        feishu.send_text.assert_called_once_with("oc_1", receipt)
        llm.chat.assert_awaited_once()
        saved = json.loads(session._redis.setex.call_args.args[2])
        assert saved[-1] == {"role": "assistant", "content": receipt}

    async def test_document_urls_only_come_from_user_history(self):
        from src.agent.tools.feishu_tools import read_feishu_document

        url = "https://example.feishu.cn/docx/doccn1234567890"
        invented = "https://example.feishu.cn/docx/otherdoc1234567890"
        agent, _, feishu, session = make_agent([
            tool_call_message("read_feishu_document", {"url": invented}),
            {"role": "assistant", "content": "请提供原文档链接"},
        ])
        agent._registry.register("read_feishu_document", "读取文档")(read_feishu_document)
        session._redis.get.return_value = json.dumps([
            {"role": "user", "content": "阅读 " + url}, {"role": "assistant", "content": invented},
        ])
        await agent.run("继续", "ou_1", "oc_1")
        feishu.read_document.assert_not_called()

    @pytest.mark.parametrize("sender,chat,can_read", [
        ("ou_owner", "oc_group", True),
        ("ou_other", "oc_group", False),
        ("ou_owner", "oc_other", False),
    ])
    async def test_prd_history_is_isolated_by_sender_and_chat(self, sender, chat, can_read):
        from src.agent.tools.feishu_tools import read_feishu_document

        url = "https://example.feishu.cn/docx/doccn1234567890"
        agent, _, feishu, session = make_agent([
            tool_call_message("read_feishu_document", {"url": url}),
            {"role": "assistant", "content": "请核对当前草稿"},
        ])
        agent._registry.register("read_feishu_document", "读取文档")(read_feishu_document)
        saved = {"agent:session:ou_owner:oc_group": json.dumps([
            {"role": "user", "content": "根据 PRD 建单 " + url},
        ])}
        session._redis.get.side_effect = saved.get
        feishu.read_document.return_value = {"url": url, "content": "内部需求"}
        await agent.run("继续生成草稿", sender, chat)
        assert feishu.read_document.call_count == int(can_read)
        agent._jira.create_issue.assert_not_called()
        feishu.write_document_issue_link.assert_not_called()

    @pytest.mark.parametrize("next_response", [
        pytest.param({"role": "assistant", "content": "PROJ-1 已创建"}, id="text"),
        pytest.param({}, id="empty"),
        pytest.param(LLMClientError("模型连接失败"), id="error"),
    ])
    async def test_successful_creation_does_not_request_another_model_reply(self, next_response):
        agent, _, feishu, session = make_agent()
        created = MagicMock(return_value={"key": "PROJ-1"})

        @agent._registry.register(name="create_issue", description="创建事项")
        async def create_issue(**context):
            return created()

        client = LLMClient(FakeConfig().agent_config)
        client._chat_once = AsyncMock(side_effect=[
            tool_call_message("create_issue", {}),
            next_response,
        ])
        agent._llm = client
        with patch("src.agent.llm_client.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await agent.run("确认创建", "ou_1", "oc_1")

        created.assert_called_once_with()
        assert client._chat_once.await_count == 1
        sleep.assert_not_awaited()
        expected_reply = "已创建事项 PROJ-1。"
        feishu.send_text.assert_called_once_with("oc_1", expected_reply)
        saved = json.loads(session._redis.setex.call_args.args[2])
        tool_results = [json.loads(item["content"]) for item in saved if item["role"] == "tool"]
        assert tool_results == [{"result": {"key": "PROJ-1"}}]
        assert saved[-1] == {"role": "assistant", "content": expected_reply}

    async def test_single_turn_answer(self):
        """LLM 直接给出回答 → 发送该内容并持久化"""
        agent, llm, feishu, session = make_agent([
            {"role": "assistant", "content": "你好！有什么可以帮你？"},
        ] * 2)
        await agent.run("你好", "ou_1", "oc_1")

        feishu.send_text.assert_called_once_with("oc_1", "你好！有什么可以帮你？")
        # system prompt 前置 + 用户消息 + 助手回复
        saved = json.loads(session._redis.setex.call_args[0][2])
        assert saved[0] == {"role": "user", "content": "你好"}
        assert saved[1]["content"] == "你好！有什么可以帮你？"
        # system prompt 不持久化
        assert not any(m.get("role") == "system" for m in saved)
        # 首次调用带 system prompt
        first_messages = llm.chat.call_args.args[0]
        assert first_messages[0]["role"] == "system"
        assert SYSTEM_PROMPT in first_messages[0]["content"]

    async def test_multi_turn_with_tool_call(self):
        """LLM 先调工具，拿到结果后再回答"""
        agent, llm, feishu, session = make_agent([
            tool_call_message("get_issue", {"issue_key": "PROJ-1"}),
            {"role": "assistant", "content": "PROJ-1 的标题是：测试事项"},
        ])
        await agent.run("查一下 PROJ-1", "ou_1", "oc_1")

        # 最终回答发送
        feishu.send_text.assert_called_once_with(
            "oc_1", "PROJ-1 的标题是：测试事项"
        )
        # 第二次 LLM 调用收到工具结果
        second_messages = llm.chat.call_args_list[1].args[0]
        tool_msgs = [m for m in second_messages if m["role"] == "tool"]
        assert len(tool_msgs) == 1
        content = json.loads(tool_msgs[0]["content"])
        assert content["result"]["summary"] == "测试事项"
        # 历史持久化包含 assistant tool_calls + tool 结果
        saved = json.loads(session._redis.setex.call_args[0][2])
        roles = [m["role"] for m in saved]
        assert roles == ["user", "assistant", "tool", "assistant"]

    async def test_tool_error_fed_back(self):
        """工具执行失败 → error 结果回传 LLM 自适应"""
        agent, llm, feishu, session = make_agent([
            tool_call_message("get_issue", {"issue_key": "BAD"}),
            {"role": "assistant", "content": "抱歉，获取失败"},
        ])
        # 让工具抛错：registry 里没有 BAD 校验，用不存在的工具名
        bad_tool_call = tool_call_message("no_such_tool", {})
        llm.chat.side_effect = [bad_tool_call, {"role": "assistant", "content": "抱歉，该工具不可用"}]
        await agent.run("查一下", "ou_1", "oc_1")

        second_messages = llm.chat.call_args_list[1].args[0]
        tool_msgs = [m for m in second_messages if m["role"] == "tool"]
        assert "error" in json.loads(tool_msgs[0]["content"])

    async def test_max_iterations(self):
        """LLM 一直返回工具调用 → 达到上限后发提示"""
        agent, llm, feishu, session = make_agent(max_iterations=3)
        llm.chat.side_effect = [tool_call_message("get_issue", {"issue_key": "X"})] * 10
        await agent.run("查一下", "ou_1", "oc_1")

        assert llm.chat.call_count == 3
        expected = "本次处理尚未完成，已有信息已保留，可以继续处理。"
        feishu.send_text.assert_called_once_with("oc_1", expected)
        saved = json.loads(session._redis.setex.call_args.args[2])
        assert saved[-1] == {"role": "assistant", "content": expected}

    async def test_timeout(self):
        """LLM 超时 → 发超时提示，不持久化"""
        agent, llm, feishu, session = make_agent()
        llm.chat.side_effect = asyncio.TimeoutError()
        await agent.run("查一下", "ou_1", "oc_1")

        sent = [c.args[1] for c in feishu.send_text.call_args_list]
        assert any("超时" in s for s in sent)
        session._redis.setex.assert_not_called()

    async def test_llm_error(self):
        """LLM API 错误 → 发错误提示，不持久化"""
        agent, llm, feishu, session = make_agent()
        llm.chat.side_effect = LLMClientError("500")
        await agent.run("查一下", "ou_1", "oc_1")

        sent = [c.args[1] for c in feishu.send_text.call_args_list]
        assert any("出现错误" in s for s in sent)
        session._redis.setex.assert_not_called()

    async def test_empty_response(self):
        """LLM 返回空内容 → 发空响应提示"""
        agent, llm, feishu, session = make_agent([
            {"role": "assistant", "content": None},
        ] * 2)
        await agent.run("你好", "ou_1", "oc_1")
        sent = [c.args[1] for c in feishu.send_text.call_args_list]
        assert any("空响应" in s for s in sent)

    async def test_clear_command(self):
        """用户发 /clear → 清会话，不调 LLM"""
        agent, llm, feishu, session = make_agent()
        session._redis.delete = MagicMock()
        await agent.run("/clear", "ou_1", "oc_1")

        session._redis.delete.assert_called_once_with("agent:session:ou_1:oc_1")
        llm.chat.assert_not_called()
        sent = [c.args[1] for c in feishu.send_text.call_args_list]
        assert any("新" in s for s in sent)

    async def test_upload_file_request_is_interpreted_by_llm(self):
        agent, llm, feishu, _ = make_agent([{"content": "请说明要补充的材料范围。"}] * 2)

        await agent.run("上传文件 SMTAOITS-123", "ou_1", "oc_1")

        assert llm.chat.await_count == 2
        assert llm.chat.call_args_list[0].args[0][1]["content"] == "上传文件 SMTAOITS-123"
        feishu.send_text.assert_called_once_with("oc_1", "请说明要补充的材料范围。")

    async def test_malformed_tool_arguments(self):
        """LLM 返回非法 JSON 参数 → 错误回传，不崩溃"""
        bad_call = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "get_issue", "arguments": "{not json"},
                }
            ],
        }
        agent, llm, feishu, session = make_agent([
            bad_call,
            {"role": "assistant", "content": "参数有误，请重试"},
        ])
        await agent.run("查一下", "ou_1", "oc_1")

        second_messages = llm.chat.call_args_list[1].args[0]
        tool_msgs = [m for m in second_messages if m["role"] == "tool"]
        assert "error" in json.loads(tool_msgs[0]["content"])

    async def test_history_loaded_for_second_turn(self):
        """第二轮对话应带上历史（会话记忆）"""
        agent, llm, feishu, session = make_agent([
            {"role": "assistant", "content": "第一轮回答"},
        ] * 2)
        await agent.run("第一轮", "ou_1", "oc_1")

        # 模拟第二轮：历史已存在
        history = json.loads(session._redis.setex.call_args[0][2])
        session._redis.get.return_value = json.dumps(history, ensure_ascii=False)
        captured = []

        def chat_side_effect(messages, tools=None):
            captured.append(list(messages))
            return {"role": "assistant", "content": "第二轮回答"}

        llm.chat.side_effect = chat_side_effect
        await agent.run("第二轮", "ou_1", "oc_1")

        # 调用时消息列表快照：历史 + 当前消息
        assert captured[0][1] == {"role": "user", "content": "第一轮"}
        assert captured[0][-1] == {"role": "user", "content": "第二轮"}

    async def test_only_invalid_history_is_removed_before_llm_request(self):
        """清理孤立工具消息和空文本，但保留合法工具调用与结果。"""
        agent, llm, _, session = make_agent([
            {"role": "assistant", "content": "可以继续处理"},
        ] * 2)
        history = [
            {"role": "tool", "tool_call_id": "orphan", "content": "{}"},
            {"role": "assistant", "content": "孤立的历史回答"},
            {"role": "user", "content": ""},
            {"role": "user", "content": "上一轮问题"},
            tool_call_message("get_issue", {"issue_key": "PROJ-1"}),
            {"role": "tool", "tool_call_id": "call_1", "content": "{}"},
            {"role": "assistant", "content": "上一轮回答"},
        ]
        session._redis.get.return_value = json.dumps(history, ensure_ascii=False)

        await agent.run("继续", "ou_1", "oc_1")

        sent_messages = llm.chat.call_args.args[0]
        assert {"role": "user", "content": ""} not in sent_messages
        assert history[4] in sent_messages and history[5] in sent_messages
        assert history[0] not in sent_messages
        assert history[3] in sent_messages and history[6] in sent_messages
        saved = json.loads(session._redis.setex.call_args[0][2])
        assert {"role": "user", "content": ""} not in saved
