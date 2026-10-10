"""测试 Agent 工具循环对「未完成创建」状态的标记"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent.agent import Agent
from src.agent.session import (
    SessionManager,
    CreateFlowManager,
    CREATE_FLOW_STATUS_IN_PROGRESS,
    CREATE_FLOW_STATUS_CREATED,
)
from src.agent.tool_registry import ToolRegistry
from src.config import AgentConfig
from src.plugin_client import PluginJiraClientError
from tests.agent.helpers import create_metadata


class FakeConfig:
    def __init__(self):
        self.agent_config = AgentConfig(
            llm_api_url="https://llm.example.com/v1",
            llm_api_key="k",
            llm_model="m",
            agent_max_iterations=5,
        )


class FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        v = self.store.get(key)
        return v.encode() if isinstance(v, str) else v

    def setex(self, key, ttl, value):
        self.store[key] = value.encode()

    def set(self, key, value, **kwargs):
        if kwargs.get("nx") and key in self.store:
            return False
        self.store[key] = value
        return True

    def delete(self, key):
        self.store.pop(key, None)


def make_registry():
    from src.agent.tools.jira_tools import cancel_issue_creation

    r = ToolRegistry()
    r.register("cancel_issue_creation", "取消当前建单")(cancel_issue_creation)

    @r.register(name="get_create_metadata", description="元数据",
               parameters={"type": "object",
                         "properties": {"project_key": {"type": "string"}},
                         "required": ["project_key"]})
    async def get_create_metadata(project_key: str, **context):
        return {"project_key": project_key, "issuetypes": []}

    @r.register(name="create_issue", description="创建",
               parameters={"type": "object",
                         "properties": {"project_key": {"type": "string"},
                                       "summary": {"type": "string"}},
                         "required": ["project_key", "summary"]})
    async def create_issue(project_key: str, summary: str, **context):
        return {"key": "SMTAOITS-1", "project_key": project_key}

    return r


def make_agent(create_flow_redis=None, registry=None):
    llm = AsyncMock()
    session = SessionManager("redis://localhost:6379/0")
    session._redis = MagicMock()
    session._redis.get.return_value = None

    feishu = MagicMock()
    feishu.send_text = MagicMock()

    cfm = CreateFlowManager("redis://localhost:6379/0")
    cfm._redis = create_flow_redis or FakeRedis()

    agent = Agent(
        config=FakeConfig(),
        llm_client=llm,
        tool_registry=registry or make_registry(),
        session_manager=session,
        feishu_client=feishu,
        jira_client=MagicMock(),
        create_flow_manager=cfm,
        resolve_jira_username=lambda oid: "wukangle",
    )
    agent._jira.get_create_metadata = MagicMock(wraps=create_metadata)
    return agent, llm, cfm


def tool_call(tool_name, arguments, call_id="call_1"):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": tool_name,
            "arguments": json.dumps(arguments),
        },
    }


def test_get_create_metadata_marks_in_progress():
    agent, llm, cfm = make_agent()

    # 第一轮: 调 get_create_metadata，第二轮: 停机（无 tool_calls，给最终回复）
    llm.chat.side_effect = [
        {"content": "", "tool_calls": [
            tool_call("get_create_metadata", {"project_key": "SMTAOITS"}),
        ]},
        {"content": "请提供更多信息", "tool_calls": None},
    ]

    asyncio.run(agent.run("创建 Jira", "ou_1", "oc_1"))

    rec = cfm.get("ou_1", "oc_1")
    assert rec is not None
    assert rec["status"] == CREATE_FLOW_STATUS_IN_PROGRESS
    assert rec["project_key"] == "SMTAOITS"


def test_prd_metadata_tracks_actual_project_in_existing_create_flow():
    from src.agent.tools.jira_tools import get_create_metadata

    agent, llm, cfm = make_agent()
    agent._registry.register("get_create_metadata", "元数据")(get_create_metadata)
    agent._jira.get_create_metadata.return_value = {"project_key": "INSPREQ", "issuetypes": []}
    llm.chat.side_effect = [
        {"content": "", "tool_calls": [tool_call("get_create_metadata", {"project_key": "INSPREQ"})]},
        {"content": "检测产品（INSPREQ）创建预览，请确认", "tool_calls": None},
    ]
    asyncio.run(agent.run("根据 PRD 创建 https://example.feishu.cn/docx/doccn1234567890", "ou_1", "oc_1"))
    agent._jira.get_create_metadata.assert_called_once_with("INSPREQ")
    assert cfm.get("ou_1", "oc_1")["project_key"] == "INSPREQ"
    agent._jira.create_issue.assert_not_called()


def test_normal_creation_after_prd_keeps_project_through_confirmation():
    from src.agent.tools.jira_tools import create_issue, get_create_metadata

    agent, llm, cfm = make_agent()
    agent._registry.register("get_create_metadata", "元数据")(get_create_metadata)
    agent._registry.register("create_issue", "创建事项")(create_issue)
    agent._jira.get_create_metadata.return_value = create_metadata("SMTAOITS")
    agent._jira.create_issue.return_value = {"key": "SMTAOITS-63"}
    agent._sessions._redis.get.return_value = json.dumps([
        {"role": "user", "content": "https://example.feishu.cn/docx/doccn1234567890"},
        {"role": "assistant", "content": "INSPREQ-5 已创建"},
    ])
    cfm.start("ou_1", "oc_1", project_key="INSPREQ")
    cfm.complete("ou_1", "oc_1", issue_key="INSPREQ-5")
    llm.chat.side_effect = [
        {"tool_calls": [tool_call("get_create_metadata", {"project_key": "SMTAOITS"})]},
        {"role": "assistant", "content": "SMTAOITS / 外部需求，预览请确认"},
        {"tool_calls": [tool_call("create_issue", {
            "project_key": "SMTAOITS", "summary": "普通需求", "issuetype_name": "外部需求",
        })]},
        {"role": "assistant", "content": "SMTAOITS-63 已创建"},
    ]
    asyncio.run(agent.run("创建工单", "ou_1", "oc_1"))
    agent._jira.get_create_metadata.assert_called_once_with("SMTAOITS")
    assert cfm.get("ou_1", "oc_1")["project_key"] == "SMTAOITS"
    agent._sessions._redis.get.return_value = agent._sessions._redis.setex.call_args.args[2]
    asyncio.run(agent.run("确认创建", "ou_1", "oc_1"))
    assert agent._jira.create_issue.call_args.args[1] == "SMTAOITS"
    assert cfm.get("ou_1", "oc_1")["issue_key"] == "SMTAOITS-63"
    agent._feishu.get_document_info.assert_not_called()
    agent._feishu.write_document_issue_link.assert_not_called()


def test_create_issue_marks_completed():
    agent, llm, cfm = make_agent()

    # 第一轮: 直接调 create_issue（成功），第二轮: 最终回复
    llm.chat.side_effect = [
        {"content": "", "tool_calls": [
            tool_call("create_issue", {"project_key": "SMTAOITS", "summary": "x"}),
        ]},
        {"content": "已创建", "tool_calls": None},
    ]

    asyncio.run(agent.run("创建 Jira", "ou_1", "oc_1"))

    rec = cfm.get("ou_1", "oc_1")
    assert rec["status"] == CREATE_FLOW_STATUS_CREATED
    assert rec["issue_key"] == "SMTAOITS-1"


def test_create_issue_failure_stays_in_progress():
    class FailingRegistry(make_registry().__class__):
        pass

    # 构造一个 create_issue 返回 error 的注册表
    r = ToolRegistry()

    @r.register(name="get_create_metadata", description="元数据",
               parameters={"type": "object",
                         "properties": {"project_key": {"type": "string"}},
                         "required": ["project_key"]})
    async def get_create_metadata(project_key: str, **context):
        return {"project_key": project_key, "issuetypes": []}

    @r.register(name="create_issue", description="创建",
               parameters={"type": "object",
                         "properties": {"project_key": {"type": "string"},
                                       "summary": {"type": "string"}},
                         "required": ["project_key", "summary"]})
    async def create_issue(project_key: str, summary: str, **context):
        return {"error": "创建失败"}

    llm = AsyncMock()
    session = SessionManager("redis://localhost:6379/0")
    session._redis = MagicMock()
    session._redis.get.return_value = None
    feishu = MagicMock()
    cfm = CreateFlowManager("redis://localhost:6379/0")
    cfm._redis = FakeRedis()

    agent = Agent(
        config=FakeConfig(),
        llm_client=llm,
        tool_registry=r,
        session_manager=session,
        feishu_client=feishu,
        jira_client=MagicMock(),
        create_flow_manager=cfm,
        resolve_jira_username=lambda oid: "wukangle",
    )

    llm.chat.side_effect = [
        {"content": "", "tool_calls": [
            tool_call("create_issue", {"project_key": "SMTAOITS", "summary": "x"}),
        ]},
        {"content": "抱歉失败", "tool_calls": None},
    ]

    asyncio.run(agent.run("创建 Jira", "ou_1", "oc_1"))
    # 失败不应标记为完成，仍为 created(?) —— 代码只在 success 时 complete，
    # 因此 record 若非 in_progress 则是已 start 或不存在。这里没 start，应为 None。
    assert cfm.get("ou_1", "oc_1") is None or \
           cfm.get("ou_1", "oc_1")["status"] != CREATE_FLOW_STATUS_CREATED


def test_clear_command_clears_flow():
    agent, llm, cfm = make_agent()
    cfm.start("ou_1", "oc_1", project_key="SMTAOITS")
    assert cfm.get("ou_1", "oc_1") is not None

    asyncio.run(agent.run("/新对话", "ou_1", "oc_1"))
    assert cfm.get("ou_1", "oc_1") is None


def test_normal_creation_can_change_project_before_confirmation():
    from src.agent.tools.jira_tools import create_issue, get_create_metadata

    agent, llm, flow = make_agent()
    agent._registry.register("get_create_metadata", "元数据")(get_create_metadata)
    agent._registry.register("create_issue", "创建事项")(create_issue)
    flow.start("ou_1", "oc_1", project_key="SMTAOITS")
    agent._jira.get_create_metadata.return_value = create_metadata("CUSTOM")
    agent._jira.create_issue.return_value = {"key": "CUSTOM-1"}
    llm.chat.side_effect = [
        {"tool_calls": [tool_call("get_create_metadata", {"project_key": "CUSTOM"})]},
        {"role": "assistant", "content": "已改为 CUSTOM，请确认新预览"},
        {"tool_calls": [tool_call("create_issue", {
            "project_key": "CUSTOM", "summary": "普通需求", "issuetype_name": "任务",
        })]},
        {"role": "assistant", "content": "CUSTOM-1 已创建"},
    ]
    asyncio.run(agent.run("改为 CUSTOM 项目", "ou_1", "oc_1"))
    agent._jira.get_create_metadata.assert_called_once_with("CUSTOM")
    assert flow.get("ou_1", "oc_1")["project_key"] == "CUSTOM"
    agent._jira.create_issue.assert_not_called()
    agent._sessions._redis.get.return_value = agent._sessions._redis.setex.call_args.args[2]
    asyncio.run(agent.run("确认创建", "ou_1", "oc_1"))
    assert agent._jira.create_issue.call_args.args[1] == "CUSTOM"
    assert flow.get("ou_1", "oc_1")["issue_key"] == "CUSTOM-1"
    agent._feishu.get_document_info.assert_not_called()
    agent._feishu.write_document_issue_link.assert_not_called()


def _make_attachment_agent():
    """模拟真实消息入口与工具，仅替换外部飞书、Jira 和 Redis 服务。"""
    from src.agent.tools.feishu_tools import get_chat_history
    from src.agent.tools.jira_tools import create_issue

    agent, llm, flow = make_agent()
    agent._sessions._redis = FakeRedis()
    agent._registry.register("get_chat_history", "群消息")(get_chat_history)
    agent._registry.register("create_issue", "创建事项")(create_issue)
    agent._feishu.list_chat_messages.return_value = [{
        "message_id": f"om_original_{index}", "msg_type": message_type,
        "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_1"}},
        "content": json.dumps({"file_key": f"file_original_{index}", "file_name": filename}),
    } for index, (message_type, filename) in enumerate([
        ("folder", "images"), ("media", "sample-10s.mp4"), ("file", "测试文档.doc"),
    ])]
    agent._feishu.download_message_resource_to_temp.return_value = ("", "测试文档.doc", 3)
    agent._jira.create_issue.return_value = {"key": "JIR-8"}
    return agent, llm, flow


async def _preview_attachments(agent, llm, flow):
    """生成首轮预览，留下真实工具历史以复现下一轮历史清理。"""
    llm.chat.side_effect = [
        {"tool_calls": [tool_call("get_chat_history", {"minutes": 60})]},
        {"role": "assistant", "content": "创建预览：附件 images、sample-10s.mp4、测试文档.doc，请确认。"},
    ]
    await agent.run("根据群消息创建工单", "ou_1", "oc_1")
    return [{"ref": item["ref"]} for item in flow.get_attachment_manifest("ou_1", "oc_1")]


def _create_attachment_call(selection):
    """模型只回传附件引用，不接触原始消息标识。"""
    return {"tool_calls": [tool_call("create_issue", {
        "project_key": "JIR", "summary": "测试需求", "issuetype_name": "任务", "attachments": selection,
    })]}


@pytest.mark.asyncio
async def test_attachment_confirmation_restores_originals_after_history_cleanup(monkeypatch):
    from src.agent.tools import jira_tools

    agent, llm, flow = _make_attachment_agent()
    queued = AsyncMock(return_value=("job-8", ""))
    monkeypatch.setattr(jira_tools, "_enqueue_large_materials", queued)
    refs = await _preview_attachments(agent, llm, flow)
    before = agent._sessions.get_history("ou_1", "oc_1")
    assert any(message["role"] == "tool" for message in before)
    captured = []
    responses = iter([_create_attachment_call([refs[0], refs[2]]),
                      {"role": "assistant", "content": "JIR-8 已创建"}])

    async def reply(messages, **kwargs):
        captured.append(json.loads(json.dumps(messages)))
        return next(responses)

    llm.chat.side_effect = reply
    await agent.run("排除视频，其余按预览确认创建", "ou_1", "oc_1")
    assert any(message["role"] == "tool" for message in captured[0])
    assert refs[2]["ref"] in captured[0][0]["content"]
    assert "om_original_" not in json.dumps(captured)
    assert "file_original_" not in json.dumps(captured)
    agent._feishu.download_message_resource_to_temp.assert_called_once_with(
        "om_original_2", "file_original_2", "file", filename_hint="测试文档.doc", max_bytes=10 * 1024 * 1024,
    )
    source = queued.call_args.args[2][0]
    assert source["message_id"] == "om_original_0" and source["file_key"] == "file_original_0"
    agent._feishu.validate_message_folder_owner.assert_called_once_with(
        "om_original_0", "file_original_0", "oc_1", "ou_1",
    )
    assert flow.get_attachment_manifest("ou_1", "oc_1") == []
    assert flow.get("ou_1", "oc_1")["issue_key"] == "JIR-8"
    agent._jira.create_issue.assert_called_once()


@pytest.mark.asyncio
async def test_failed_creation_keeps_attachment_refs_for_retry():
    agent, llm, flow = _make_attachment_agent()
    refs = await _preview_attachments(agent, llm, flow)
    agent._jira.create_issue.side_effect = PluginJiraClientError("字段校验失败")
    llm.chat.side_effect = [_create_attachment_call([refs[2]]), {"role": "assistant", "content": "创建失败"}]
    await agent.run("确认创建", "ou_1", "oc_1")
    assert flow.resolve_attachment_refs("ou_1", "oc_1", [refs[2]])[0]["message_id"] == "om_original_2"
    agent._jira.create_issue.side_effect = None
    llm.chat.side_effect = [_create_attachment_call([refs[2]]), {"role": "assistant", "content": "创建成功"}]
    await agent.run("已补充字段，确认创建", "ou_1", "oc_1")
    assert flow.get_attachment_manifest("ou_1", "oc_1") == []
    assert flow.get("ou_1", "oc_1")["issue_key"] == "JIR-8"


@pytest.mark.asyncio
@pytest.mark.parametrize("read_fails", [False, True])
async def test_refresh_cannot_create_with_unconfirmed_new_batch(read_fails):
    agent, llm, flow = _make_attachment_agent()
    old_refs = await _preview_attachments(agent, llm, flow)
    if read_fails:
        agent._feishu.list_chat_messages.side_effect = RuntimeError("网络故障")
    captured = []

    async def reply(messages, **kwargs):
        captured.append(json.loads(json.dumps(messages)))
        if len(captured) == 1:
            return {"tool_calls": [tool_call("get_chat_history", {"minutes": 60})]}
        if len(captured) == 2:
            current = flow.get_attachment_manifest("ou_1", "oc_1")
            return _create_attachment_call([{"ref": current[2]["ref"]}])
        return {"role": "assistant", "content": "附件已更新，请确认新预览"}

    llm.chat.side_effect = reply
    await agent.run("确认创建", "ou_1", "oc_1")
    assert "等待用户确认" in captured[-1][-1]["content"]
    if not read_fails:
        with pytest.raises(ValueError, match="引用已失效"):
            flow.resolve_attachment_refs("ou_1", "oc_1", old_refs)
    agent._jira.create_issue.assert_not_called()
    agent._feishu.download_message_resource_to_temp.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/新对话", "/clear"])
async def test_clear_invalidate_attachment_batch_without_llm(command):
    agent, llm, flow = _make_attachment_agent()
    refs = flow.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "key"}])
    await agent.run(command, "ou_1", "oc_1")
    assert flow.get_attachment_manifest("ou_1", "oc_1") == []
    with pytest.raises(ValueError):
        flow.resolve_attachment_refs("ou_1", "oc_1", [{"ref": refs[0]["ref"]}])
    llm.chat.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/新对话", "/clear"])
async def test_clear_storage_failure_is_reported_instead_of_claiming_success(command):
    agent, llm, flow = _make_attachment_agent()
    flow._redis = MagicMock()
    flow._redis.delete.side_effect = RuntimeError("Redis unavailable")
    await agent.run(command, "ou_1", "oc_1")
    assert "清理失败" in agent._feishu.send_text.call_args.args[1]
    llm.chat.assert_not_called()


def _pending_cancellation():
    agent, llm, flow = _make_attachment_agent()
    flow.start("ou_1", "oc_1", "SMTAOITS")
    refs = flow.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "key"}])
    agent._sessions.add_message("ou_1", "oc_1", {"role": "user", "content": "创建故障报告"})
    agent._sessions.add_message("ou_1", "oc_1", {
        "role": "assistant", "content": "建单预览：模拟故障，附件图片1。请确认是否创建。",
    })
    llm.chat.side_effect = [{"tool_calls": [tool_call("cancel_issue_creation", {})]}]
    return agent, llm, flow, refs


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "取消", "取消创建", "取消建单！", "不创建", "不建了", "quxiao创建", "这个先不建了",
    "放弃", "已放弃", "好的已放弃",
])
async def test_cancellation_words_reach_model_and_tool_clears_current_flow(message):
    agent, llm, flow, refs = _pending_cancellation()
    flow.start("ou_2", "oc_1", "OTHER")
    flow.start("ou_1", "oc_2", "OTHER")

    await agent.run(message, "ou_1", "oc_1")

    assert llm.chat.await_count == 1
    users = [item for item in llm.chat.call_args.args[0] if item["role"] == "user"]
    assert users[-1]["content"] == message
    assert flow.get("ou_1", "oc_1") is None
    assert flow.get_attachment_manifest("ou_1", "oc_1") == []
    with pytest.raises(ValueError, match="引用已失效"):
        flow.resolve_attachment_refs("ou_1", "oc_1", [{"ref": refs[0]["ref"]}])
    assert flow.get("ou_2", "oc_1")["status"] == "in_progress"
    assert flow.get("ou_1", "oc_2")["status"] == "in_progress"
    saved = agent._sessions.get_history("ou_1", "oc_1")
    result = json.loads(next(item["content"] for item in saved if item["role"] == "tool"))
    assert result["result"]["cancelled"] is True
    assert saved[-1]["content"] == "已取消本次创建。"
    agent._feishu.send_text.assert_called_once_with("oc_1", saved[-1]["content"])
    agent._jira.create_issue.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "别取消，继续", "取消附件，工单继续建", "取消刚才的修改", "怎么取消创建？",
    "不放弃，继续创建", "放弃这个附件，工单继续建", "怎么放弃创建？",
])
async def test_non_cancellation_model_reply_keeps_creation_state(message):
    agent, llm, flow, refs = _pending_cancellation()
    before = flow.get("ou_1", "oc_1")
    llm.chat.side_effect = [{"role": "assistant", "content": "当前建单信息已保留。"}] * 2

    await agent.run(message, "ou_1", "oc_1")

    assert llm.chat.await_count == 2
    assert flow.get("ou_1", "oc_1") == before
    assert flow.get_attachment_manifest("ou_1", "oc_1") == refs
    agent._jira.create_issue.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [
    ["cancel_issue_creation", "cancel_issue_creation"],
])
async def test_cancellation_stops_other_calls_in_the_same_batch(names):
    agent, llm, flow, _ = _pending_cancellation()
    agent._registry.execute = AsyncMock(wraps=agent._registry.execute)
    llm.chat.side_effect = [{
        "content": "候选执行说明不能代替真实结果",
        "tool_calls": [tool_call(name, {}, f"call_{index}") for index, name in enumerate(names)],
    }]

    await agent.run("取消本次建单", "ou_1", "oc_1")

    assert agent._registry.execute.await_count == 1
    assert agent._registry.execute.call_args.args[0] == "cancel_issue_creation"
    assert flow.get("ou_1", "oc_1") is None
    saved = agent._sessions.get_history("ou_1", "oc_1")
    calls = [call for item in saved for call in item.get("tool_calls", [])]
    assert len(calls) == 1 and calls[0]["function"]["name"] == "cancel_issue_creation"
    assert not any(item.get("content") == "候选执行说明不能代替真实结果" for item in saved)
    assert llm.chat.await_count == 1
    agent._jira.create_issue.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_storage_failure_preserves_state_and_reports_failure(monkeypatch):
    agent, llm, flow, refs = _pending_cancellation()
    monkeypatch.setattr(flow._redis, "delete", MagicMock(side_effect=RuntimeError("Redis unavailable")))

    await agent.run("取消", "ou_1", "oc_1")

    assert llm.chat.await_count == 1
    assert flow.get("ou_1", "oc_1")["status"] == "in_progress"
    assert flow.get_attachment_manifest("ou_1", "oc_1") == refs
    reply = agent._feishu.send_text.call_args.args[1]
    assert "清理失败" in reply and "已取消" not in reply
    assert agent._sessions.get_history("ou_1", "oc_1")[-1]["content"] == reply


@pytest.mark.asyncio
async def test_existing_review_can_execute_cancellation_after_text_only_reply():
    agent, llm, flow, _ = _pending_cancellation()
    llm.chat.side_effect = [
        {"role": "assistant", "content": "好的，已取消本次建单。"},
        {"tool_calls": [tool_call("cancel_issue_creation", {})]},
    ]

    await agent.run("这个先不建了", "ou_1", "oc_1")

    assert llm.chat.await_count == 2
    assert flow.get("ou_1", "oc_1") is None
    agent._feishu.send_text.assert_called_once_with("oc_1", "已取消本次创建。")


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["取消", "取消创建了", "取消创建次工单", "确定"])
async def test_cancellation_preserves_created_issue_and_material_queue(message):
    agent, llm, flow, _ = _pending_cancellation()
    flow.complete("ou_1", "oc_1", "SMTAOITS-1")
    flow.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "new_draft_file"}])
    agent._sessions.add_message("ou_1", "oc_1", {
        "role": "assistant", "content": "新草稿：test，产品 DIP，描述 test--实验。请确认是否创建。",
    })
    agent._material_transfer_queue = MagicMock()
    agent._material_transfer_queue.get_preview.return_value = None

    await agent.run(message, "ou_1", "oc_1")

    assert llm.chat.await_count == 1
    assert flow.get("ou_1", "oc_1")["issue_key"] == "SMTAOITS-1"
    assert flow.get_attachment_manifest("ou_1", "oc_1") == []
    reply = agent._feishu.send_text.call_args.args[1]
    assert "已取消" in reply and "SMTAOITS-1" in reply and "不受影响" in reply
    assert "工单已创建，取消建单不会" not in reply
    assert [call[0] for call in agent._material_transfer_queue.mock_calls] == ["get_preview"]
    assert agent._jira.mock_calls == []


@pytest.mark.asyncio
async def test_new_draft_uses_existing_start_hook_after_previous_creation():
    agent, llm, flow, _ = _pending_cancellation()
    flow.complete("ou_1", "oc_1", "SMTAOITS-1")
    llm.chat.side_effect = [
        {"tool_calls": [tool_call("get_create_metadata", {"project_key": "SMTAOITS"})]},
        {"role": "assistant", "content": "新草稿：测试，产品 DIP。请确认。"},
    ]
    await agent.run("再建一张内部需求，产品DIP", "ou_1", "oc_1")
    assert flow.get("ou_1", "oc_1")["status"] == "in_progress"
    llm.chat.side_effect = [{"tool_calls": [tool_call("cancel_issue_creation", {})]}]
    await agent.run("这张先不建了", "ou_1", "oc_1")
    assert flow.get("ou_1", "oc_1") is None
    agent._feishu.send_text.assert_called_with("oc_1", "已取消本次创建。")
    agent._jira.create_issue.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_of_untracked_draft_can_end_creation():
    agent, llm, flow, _ = _pending_cancellation()
    flow.clear("ou_1", "oc_1")
    await agent.run("取消这份草稿", "ou_1", "oc_1")
    agent._feishu.send_text.assert_called_with("oc_1", "已取消本次创建。")
    agent._jira.create_issue.assert_not_called()
    assert flow.get("ou_1", "oc_1") is None


@pytest.mark.asyncio
async def test_stale_created_record_cancellation_failure_keeps_attachments(monkeypatch):
    agent, llm, flow, _ = _pending_cancellation()
    flow.complete("ou_1", "oc_1", "SMTAOITS-1")
    refs = flow.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "new_draft_file"}])
    monkeypatch.setattr(flow._redis, "setex", MagicMock(side_effect=RuntimeError("Redis unavailable")))
    await agent.run("取消新草稿", "ou_1", "oc_1")
    reply = agent._feishu.send_text.call_args.args[1]
    assert "清理失败" in reply and "已取消" not in reply
    assert flow.get("ou_1", "oc_1")["issue_key"] == "SMTAOITS-1"
    assert flow.get_attachment_manifest("ou_1", "oc_1") == refs


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["manager", "read_error"])
async def test_cancellation_without_readable_state_does_not_claim_success(unavailable, monkeypatch):
    agent, llm, flow, _ = _pending_cancellation()
    if unavailable == "manager":
        agent._create_flow = None
    else:
        monkeypatch.setattr(flow._redis, "get", MagicMock(side_effect=RuntimeError("Redis unavailable")))
    delete = MagicMock(wraps=flow._redis.delete)
    monkeypatch.setattr(flow._redis, "delete", delete)

    await agent.run("取消", "ou_1", "oc_1")

    assert llm.chat.await_count == 1
    reply = agent._feishu.send_text.call_args.args[1]
    assert "未执行取消" in reply and "已取消" not in reply
    delete.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_cannot_override_session_identity():
    agent, llm, flow, _ = _pending_cancellation()
    flow.start("ou_2", "oc_1", "OTHER")
    llm.chat.side_effect = [{"tool_calls": [tool_call("cancel_issue_creation", {"open_id": "ou_2"})]}]

    await agent.run("取消", "ou_1", "oc_1")

    assert flow.get("ou_1", "oc_1")["status"] == "in_progress"
    assert flow.get("ou_2", "oc_1")["status"] == "in_progress"
    reply = agent._feishu.send_text.call_args.args[1]
    assert "未确认取消" in reply and "已取消" not in reply


@pytest.mark.asyncio
async def test_cancellation_after_dispatched_create_does_not_claim_rollback():
    agent, llm, flow, _ = _pending_cancellation()
    agent._jira.create_issue.side_effect = RuntimeError("创建结果未知")
    llm.chat.side_effect = [
        _create_attachment_call([]),
        {"tool_calls": [tool_call("cancel_issue_creation", {}, "cancel_1")]},
    ]

    await agent.run("确认创建，不上传附件", "ou_1", "oc_1")

    agent._jira.create_issue.assert_called_once()
    assert flow.get("ou_1", "oc_1")["status"] == "in_progress"
    reply = agent._feishu.send_text.call_args.args[1]
    assert "待核对" in reply and "未再次提交" in reply and "已取消" not in reply
    assert llm.chat.await_count == 1
    assert flow.get_submission("ou_1", "oc_1") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [
    ["create_issue", "cancel_issue_creation"],
    ["cancel_issue_creation", "create_issue"],
    ["prepare_issue_material_append", "cancel_issue_creation"],
])
async def test_conflicting_cancellation_preserves_flow_and_executes_nothing(names):
    agent, llm, flow, refs = _pending_cancellation()
    agent._registry.execute = AsyncMock(wraps=agent._registry.execute)
    llm.chat.side_effect = [{"tool_calls": [tool_call(name, {}, str(index)) for index, name in enumerate(names)]}]

    await agent.run("确认创建", "ou_1", "oc_1")

    agent._registry.execute.assert_not_called()
    assert flow.get("ou_1", "oc_1")["status"] == "in_progress"
    assert flow.get_attachment_manifest("ou_1", "oc_1") == refs
    assert "未执行操作" in agent._feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    "好的，已取消本次创建。", "已取消", "取消成功。", "本次建单已取消。",
    "好的，已放弃。有其他需要请随时找我 👌",
    "当前候选附件：[]好的，已放弃。如有其他需要请随时告诉我。",
    "好的已放弃", "已放弃", "放弃成功。",
])
async def test_text_only_cancellation_cannot_claim_success(reply):
    agent, llm, flow, refs = _pending_cancellation()
    llm.chat.side_effect = [{"role": "assistant", "content": reply}] * 2

    await agent.run("quxiao创建", "ou_1", "oc_1")

    assert llm.chat.await_count == 2
    assert "未执行取消" in agent._feishu.send_text.call_args.args[1]
    assert flow.get("ou_1", "oc_1")["status"] == "in_progress"
    assert flow.get_attachment_manifest("ou_1", "oc_1") == refs


@pytest.mark.asyncio
async def test_abandoned_text_in_history_does_not_hide_live_pending_record():
    agent, llm, flow, _ = _pending_cancellation()
    agent._sessions.add_message("ou_1", "oc_1", {
        "role": "assistant", "content": "好的，已放弃。有其他需要请随时找我。",
    })

    await agent.run("好的已放弃", "ou_1", "oc_1")

    prompt = llm.chat.call_args.args[0][0]["content"]
    assert "当前会话仍有未完成的建单记录" in prompt
    assert flow.get("ou_1", "oc_1") is None
    agent._feishu.send_text.assert_called_once_with("oc_1", "已取消本次创建。")


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [{"error": "metadata unavailable"}, {"result": {"error": "metadata unavailable"}}])
async def test_failed_metadata_does_not_block_a_later_comment(result):
    agent, llm, flow = make_agent()
    agent._track_create_flow("get_create_metadata", {"project_key": "SMTAOITS"}, result, "ou_1", "oc_1")
    commented = MagicMock()

    @agent._registry.register("add_comment", "添加评论")
    async def add_comment(**context):
        commented()
        return {"result": "评论成功"}

    llm.chat.side_effect = [{"tool_calls": [tool_call("add_comment", {})]}, {"content": "评论成功"}]
    await agent.run("不要创建工单，确认给 SMTAOITS-1 加评论：测试", "ou_1", "oc_1")

    commented.assert_called_once()
    assert flow.get("ou_1", "oc_1") is None
    assert any(item["function"]["name"] == "add_comment" for item in llm.chat.call_args_list[0].kwargs["tools"])
