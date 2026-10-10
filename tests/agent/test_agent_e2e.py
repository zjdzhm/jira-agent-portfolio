"""端到端冒烟测试：真实 registry + 真实 Jira 工具 + Agent 循环组合"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent.agent import Agent
from src.agent.llm_client import LLMClient
from src.agent.session import SessionManager
from src.agent.tool_registry import registry
from src.agent.tools import jira_tools  # noqa: F401 注册真实工具
from src.config import AgentConfig


@pytest.mark.asyncio
class TestAgentEndToEnd:
    async def test_full_flow_with_real_tools(self):
        """@机器人问'我的事项' → 真实 search/get_my_issues 工具 → LLM 汇总回答"""
        # 1. 模拟共享查询返回，保留真实工具和卡片构建流程
        jira = MagicMock()
        jira.get_my_issues.return_value = {
            "issues": [
                {
                    "key": "PROJ-7",
                    "fields": {
                        "summary": "登录页面优化",
                        "status": {"name": "进行中"},
                        "priority": {"name": "高"},
                        "assignee": {"displayName": "吴康乐"},
                    },
                }
            ],
            "total": 1,
            "view": "unresolved", "jira_url": "https://jira.test.com",
            "jql_url": "https://jira.test.com/issues/?jql=unresolved",
            "unresolved_url": "https://jira.test.com/issues/?jql=unresolved",
            "resolved_url": "https://jira.test.com/issues/?jql=resolved",
        }

        # 2. LLM：先调工具，再回答
        tool_defs_seen = []
        call_count = 0

        async def fake_chat(messages, tools=None, tool_choice=None):
            nonlocal call_count
            call_count += 1
            tool_defs_seen.append(tools)
            if call_count == 1:
                # 第一轮：LLM 决定调用 get_my_issues
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "get_my_issues", "arguments": "{}"},
                        }
                    ],
                }
            # 第二轮：拿到工具结果后汇总回答
            return {"role": "assistant", "content": "你有 1 个进行中的事项：PROJ-7 登录页面优化"}

        llm = AsyncMock()
        llm.chat.side_effect = fake_chat

        # 3. 组装（与 handlers._handle_agent 相同的组合方式）
        session = SessionManager("redis://localhost:6379/0")
        session._redis = MagicMock()
        session._redis.get.return_value = None
        feishu = MagicMock()
        feishu.send_text = MagicMock()

        agent = Agent(
            config=type("Cfg", (), {
                "agent_config": AgentConfig(
                    llm_api_url="https://llm.example.com/v1",
                    llm_api_key="k",
                    llm_model="m",
                    agent_max_iterations=5,
                )
            })(),
            llm_client=llm,  # mock LLM；registry/工具/编排器均为真实实现
            tool_registry=registry,
            session_manager=session,
            feishu_client=feishu,
            jira_client=jira,
            resolve_jira_username=lambda oid: "wukangle",
        )

        # 4. 运行一轮对话
        await agent.run("查下我的事项", "ou_1", "oc_1")

        # 5. 验证
        jira.get_my_issues.assert_called_once_with(
            user_name="wukangle", limit=20, view="unresolved", project_keys="",
        )
        feishu.send_card.assert_called_once()
        assert "https://jira.test.com/browse/PROJ-7" in json.dumps(feishu.send_card.call_args.args[1])
        # LLM 收到过工具定义（真实 8 个工具）
        assert tool_defs_seen
        names = [d["function"]["name"] for d in tool_defs_seen[0]]
        assert "get_my_issues" in names
        assert "search_issues" in names
        assert "transition_issue" in names
        # 最终回答已发送
        feishu.send_text.assert_called_once_with(
            "oc_1", "你有 1 个进行中的事项：PROJ-7 登录页面优化"
        )
        # 会话已持久化（user + assistant tool_calls + tool 结果 + assistant）
        saved = json.loads(session._redis.setex.call_args[0][2])
        roles = [m["role"] for m in saved]
        assert roles == ["user", "assistant", "tool", "assistant"]
        # 工具结果内容为真实工具返回
        tool_result = json.loads(saved[2]["content"])
        assert tool_result["result"]["issues"][0]["key"] == "PROJ-7"
