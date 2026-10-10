# === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED TEST FILE ===
"""Regression tests: historical search must not take over write workflows."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.agent.agent import Agent
from src.agent.historical_search import is_historical_search_request
from src.config import AgentConfig
from src.feishu_client import FeishuClient


def _agent(*, creation_active=False):
    llm = MagicMock()
    llm.chat = AsyncMock(return_value={'role': 'assistant', 'content': '原流程回复'})
    sessions = MagicMock()
    sessions.get_history.return_value = []
    registry = MagicMock()
    registry.get_tool_definitions.return_value = []
    create_flow = MagicMock()
    create_flow.get.return_value = (
        {'status': 'in_progress'} if creation_active else None
    )
    create_flow.get_attachment_manifest.return_value = []
    dispatcher = MagicMock()
    dispatcher.set_scope_resolver = MagicMock()
    dispatcher.set_session_manager = MagicMock()

    async def route(query, _sender_open_id, _chat_id, *, creation_active=False):
        return is_historical_search_request(
            query, creation_active=creation_active,
        )

    dispatcher.route_and_submit = AsyncMock(side_effect=route)
    feishu = MagicMock()
    config = SimpleNamespace(agent_config=AgentConfig())
    agent = Agent(
        config=config, llm_client=llm, tool_registry=registry,
        session_manager=sessions, feishu_client=feishu,
        jira_client=MagicMock(), create_flow_manager=create_flow,
        historical_search_dispatcher=dispatcher,
    )
    dispatcher.set_session_manager.assert_called_once_with(sessions)
    return agent, llm, dispatcher, feishu


def test_read_only_query_uses_revised_without_outer_llm():
    agent, llm, dispatcher, _ = _agent()
    asyncio.run(agent.run('搜虚焊未检出', 'ou_1', 'oc_1'))
    dispatcher.route_and_submit.assert_awaited_once_with(
        '搜虚焊未检出', 'ou_1', 'oc_1', creation_active=False,
    )
    llm.chat.assert_not_awaited()


def test_read_only_query_is_not_gated_by_user_or_chat_id():
    agent, llm, dispatcher, _ = _agent()
    asyncio.run(agent.run('搜虚焊未检出', 'ou_another', 'oc_another'))
    dispatcher.route_and_submit.assert_awaited_once_with(
        '搜虚焊未检出', 'ou_another', 'oc_another',
        creation_active=False,
    )
    llm.chat.assert_not_awaited()


def test_creation_flow_keeps_original_path():
    agent, llm, dispatcher, feishu = _agent(creation_active=True)
    asyncio.run(agent.run('搜虚焊未检出', 'ou_1', 'oc_1'))
    dispatcher.route_and_submit.assert_awaited_once_with(
        '搜虚焊未检出', 'ou_1', 'oc_1', creation_active=True,
    )
    # 原始 Agent 会继续执行其完整回复审查循环，调用次数不应由检索集成限定。
    assert llm.chat.await_count >= 1
    feishu.send_text.assert_called_with('oc_1', '原流程回复')


def test_write_confirmation_keeps_original_path():
    agent, llm, dispatcher, _ = _agent()
    asyncio.run(agent.run('确认创建', 'ou_1', 'oc_1'))
    dispatcher.route_and_submit.assert_awaited_once()
    # 原始 Agent 会继续执行其完整回复审查循环，调用次数不应由检索集成限定。
    assert llm.chat.await_count >= 1


def test_revised_failure_does_not_run_live_search():
    agent, llm, dispatcher, feishu = _agent()
    dispatcher.route_and_submit.side_effect = RuntimeError('connection error')
    asyncio.run(agent.run('检索虚焊', 'ou_1', 'oc_1'))
    llm.chat.assert_not_awaited()
    assert '没有改用实时 Jira 查询' in feishu.send_text.call_args.args[1]


def test_agent_llm_classifies_natural_followup_semantically():
    agent, llm, _, _ = _agent()
    llm.chat.return_value = {
        'role': 'assistant', 'content': 'previous_result',
    }
    decision = asyncio.run(agent._classify_historical_scope(
        [
            {'role': 'user', 'content': '检索引脚框未识别工单'},
            {'role': 'assistant', 'content': '找到 267 条工单'},
        ],
        '检索引脚框未识别工单',
        '在上述检索中过滤出广东省深圳市鹏炬现场工单',
    ))
    assert decision == 'previous_result'
    classifier_payload = llm.chat.call_args.args[0][1]['content']
    assert 'recent_conversation' in classifier_payload
    assert '找到 267 条工单' in classifier_payload


def test_file_delivery_uses_uploaded_file_key():
    client = object.__new__(FeishuClient)
    client._tenant_token = MagicMock(return_value='token')
    client._send_message = MagicMock(return_value='sent')
    response = MagicMock()
    response.json.return_value = {'code': 0, 'data': {'file_key': 'file_test'}}
    with patch('httpx.post', return_value=response) as post:
        assert client.send_file_bytes('oc_1', b'issue_key\nJ-1\n', 'jira.csv') == 'sent'
    assert post.call_args.kwargs['data']['file_type'] == 'stream'
    client._send_message.assert_called_once_with(
        'oc_1', 'file', '{"file_key": "file_test"}', 'chat_id'
    )

# === HISTORICAL_SEARCH_INTEGRATION: END ADDED TEST FILE ===
