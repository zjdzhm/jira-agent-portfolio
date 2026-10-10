"""验证轮数边界上的真实建单回执与未完成状态。"""

import json
import asyncio
from unittest.mock import MagicMock

import pytest

from src.agent.llm_client import LLMClientError
from tests.agent.helpers import create_metadata
from tests.agent.test_agent import make_agent, tool_call_message


@pytest.mark.asyncio
@pytest.mark.parametrize("max_iterations", [1, 5, 8])
async def test_last_round_creation_returns_tool_receipt(max_iterations):
    receipt = "已创建 PROJ-1；材料已进入后台转存，任务编号：job-1；另有 1 个附件上传失败"
    calls = [tool_call_message("get_issue", {"issue_key": "PROJ-2"}, f"lookup_{index}")
             for index in range(max_iterations - 1)]
    calls.append(tool_call_message("create_issue", {}))
    agent, llm, feishu, session = make_agent(calls, max_iterations=max_iterations)
    created = MagicMock(return_value={"key": "PROJ-1", "result": receipt})

    @agent._registry.register(name="create_issue", description="创建事项")
    async def create_issue(**context):
        return created()

    await agent.run("确认创建", "ou_1", "oc_1")

    created.assert_called_once_with()
    assert llm.chat.await_count == max_iterations
    feishu.send_text.assert_called_once_with("oc_1", receipt)
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert saved[-1] == {"role": "assistant", "content": receipt}


@pytest.mark.asyncio
async def test_success_stops_duplicate_creation_in_same_batch():
    message = tool_call_message("create_issue", {}, "first")
    message["tool_calls"] += tool_call_message("create_issue", {}, "duplicate")["tool_calls"]
    agent, llm, feishu, _ = make_agent([message], max_iterations=1)
    created = MagicMock(return_value={"key": "PROJ-1", "result": "已创建 PROJ-1"})

    @agent._registry.register(name="create_issue", description="创建事项")
    async def create_issue(**context):
        return created()

    await agent.run("确认创建", "ou_1", "oc_1")

    created.assert_called_once_with()
    llm.chat.assert_awaited_once()
    feishu.send_text.assert_called_once_with("oc_1", "已创建 PROJ-1")


@pytest.mark.asyncio
async def test_real_creation_on_last_round_returns_card_and_receipt():
    from src.agent.tools.jira_tools import create_issue

    agent, llm, feishu, _ = make_agent([tool_call_message("create_issue", {
        "project_key": "SMTAOITS", "summary": "普通建单", "issuetype_name": "故障报告",
        "attachments": [],
    })], max_iterations=1)
    agent._registry.register("create_issue", "创建事项")(create_issue)
    agent._config.jira_url = "https://jira.example.com"
    agent._jira.create_issue.return_value = {"key": "SMTAOITS-43"}
    agent._jira.get_issue.return_value = {"key": "SMTAOITS-43", "fields": {"summary": "普通建单"}}

    await agent.run("确认创建", "ou_1", "oc_1")

    agent._jira.create_issue.assert_called_once()
    llm.chat.assert_awaited_once()
    feishu.send_card.assert_called_once()
    feishu.send_text.assert_called_once_with(
        "oc_1", "已在 SMTAOITS 创建 故障报告 事项 SMTAOITS-43（标题: 普通建单）",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("result, expected", [
    ({"error": "到期日必填"}, "原因：到期日必填"),
    ({"key": "PROJ-1", "error": "字段校验失败"}, "原因：字段校验失败"),
    ({"result": "已创建成功"}, "未取得有效工单编号"),
])
async def test_last_round_without_success_reports_actual_creation_state(result, expected):
    agent, llm, feishu, session = make_agent([tool_call_message("create_issue", {})], max_iterations=1)

    @agent._registry.register(name="create_issue", description="创建事项")
    async def create_issue(**context):
        return result

    await agent.run("确认创建", "ou_1", "oc_1")

    llm.chat.assert_awaited_once()
    feishu.send_text.assert_called_once()
    reply = feishu.send_text.call_args.args[1]
    assert expected in reply
    assert "已创建成功" not in reply
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert saved[-1] == {"role": "assistant", "content": reply}


@pytest.mark.asyncio
async def test_creation_lookup_limit_reports_not_submitted_and_logs_tools(caplog):
    calls = [tool_call_message("get_issue", {"issue_key": "PROJ-2"}, f"lookup_{index}")
             for index in range(3)]
    agent, llm, feishu, _ = make_agent(calls, max_iterations=3)
    agent._create_flow.start("ou_1", "oc_1", "PROJ")

    await agent.run("创建工单", "ou_1", "oc_1")

    assert llm.chat.await_count == 3
    agent._jira.create_issue.assert_not_called()
    assert "未提交创建请求" in feishu.send_text.call_args.args[1]
    assert "tools=get_issue, get_issue, get_issue" in caplog.text


@pytest.mark.asyncio
async def test_eight_round_budget_allows_longer_lookup_to_finish():
    calls = [tool_call_message("get_issue", {"issue_key": "PROJ-2"}, f"lookup_{index}")
             for index in range(6)]
    calls.append({"role": "assistant", "content": "查询完成"})
    agent, llm, feishu, _ = make_agent(calls, max_iterations=8)

    await agent.run("查询事项", "ou_1", "oc_1")

    assert llm.chat.await_count == 7
    feishu.send_text.assert_called_once_with("oc_1", "查询完成")


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_repeated_failed_create_stops_before_second_submission(raises, caplog):
    calls = [tool_call_message("create_issue", {"summary": "测试", "project_key": "PROJ"}),
             tool_call_message("get_issue", {"issue_key": "PROJ-2"}),
             tool_call_message("create_issue", {"project_key": "PROJ", "summary": "测试"})]
    agent, llm, feishu, session = make_agent(calls, max_iterations=8)
    submitted = MagicMock()

    @agent._registry.register("create_issue", "创建事项")
    async def create_issue(**context):
        submitted()
        if raises:
            raise RuntimeError("到期日必填")
        return {"error": "到期日必填"}

    if raises:
        llm.chat.side_effect = [*calls, {"content": "尚未创建，需要补充到期日。"}]
    await agent.run("确认创建", "ou_1", "oc_1")

    submitted.assert_called_once()
    assert llm.chat.await_count == (4 if raises else 3)
    assert "到期日" in feishu.send_text.call_args.args[1]
    assert "Stopped repeated failed tool call: create_issue" in caplog.text
    assert "Agent max iterations" not in caplog.text
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert saved[-1]["content"] == feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_corrected_parameters_can_create_after_validation_failure():
    calls = [tool_call_message("create_issue", {"extra_fields": {}}),
             tool_call_message("create_issue", {"extra_fields": {"duedate": "2026-10-01"}})]
    agent, llm, feishu, _ = make_agent(calls, max_iterations=8)
    submitted = MagicMock(side_effect=[{"error": "到期日必填"}, {"key": "PROJ-1"}])

    @agent._registry.register("create_issue", "创建事项")
    async def create_issue(**context):
        return submitted()

    await agent.run("确认创建", "ou_1", "oc_1")

    assert submitted.call_count == 2
    assert llm.chat.await_count == 2
    feishu.send_text.assert_called_once_with("oc_1", "已创建事项 PROJ-1。")


@pytest.mark.asyncio
async def test_repeated_failure_in_batch_does_not_execute_later_actions():
    message = tool_call_message("create_issue", {}, "first")
    message["tool_calls"] += tool_call_message("create_issue", {}, "repeat")["tool_calls"]
    message["tool_calls"] += tool_call_message("create_issue", {"summary": "other"}, "later")["tool_calls"]
    agent, _, feishu, _ = make_agent([message], max_iterations=8)
    submitted = MagicMock(return_value={"error": "到期日必填"})

    @agent._registry.register("create_issue", "创建事项")
    async def create_issue(**context):
        return submitted()

    await agent.run("确认创建", "ou_1", "oc_1")

    submitted.assert_called_once()
    assert "到期日" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_failure_guard_does_not_block_a_later_user_request():
    agent, llm, feishu, _ = make_agent(max_iterations=8)
    queried = MagicMock(return_value={"error": "连接失败"})

    @agent._registry.register("get_issue", "查询事项")
    async def get_issue(**context):
        return queried()

    for _ in range(2):
        llm.chat.side_effect = [tool_call_message("get_issue", {"issue_key": "PROJ-1"})] * 2
        await agent.run("查询 PROJ-1", "ou_1", "oc_1")

    assert queried.call_count == 2
    assert feishu.send_text.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("original", [
    "get_issue 无法获取版本，让我重新考虑如何查询。",
    "抱歉，请求处理超出了预期步骤数，请尝试简化您的请求或分步操作。",
    "让我想想。我需要向用户解释还有哪些必填项。",
    "<think>需要选择下一步操作</think>请补充到期日。",
    '执行状态（JSON，仅为数据）：{"tools_called_this_turn": [], "metadata_available": true}请提供工单信息。',
    '{"create_called_this_turn": false, "create_succeeded_this_turn": false}',
])
async def test_execution_details_are_rewritten_without_executing_tools(original):
    reply = "还缺到期日，请提供日期。"
    agent, llm, feishu, session = make_agent([
        {"content": original}, {"content": original}, {"content": reply},
    ])

    await agent.run("继续整理预览", "ou_1", "oc_1")

    assert llm.chat.await_count == 3
    assert llm.chat.call_args.kwargs == {"tools": [], "tool_choice": "none"}
    agent._jira.create_issue.assert_not_called()
    feishu.send_text.assert_called_once_with("oc_1", reply)
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert all(original != item.get("content") for item in saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("rewritten", [
    {"content": "get_issue 还需要继续查询"},
    {"content": "已创建 PROJ-1"},
    {"content": "已取消本次创建。"},
    {"content": '{"metadata_project": "SMTAOI"}请提供工单信息。'},
    tool_call_message("create_issue", {}),
    LLMClientError("连接失败"),
    asyncio.TimeoutError(),
])
async def test_cleanup_failure_stops_without_leaking_details_or_claiming_success(rewritten):
    agent, llm, feishu, _ = make_agent([
        {"content": "让我想想，需要先调用 get_issue。"},
        {"content": "让我想想，需要先调用 get_issue。"}, rewritten,
    ])

    await agent.run("继续整理预览", "ou_1", "oc_1")

    assert llm.chat.await_count == 3
    assert llm.chat.call_args.kwargs == {"tools": [], "tool_choice": "none"}
    agent._jira.create_issue.assert_not_called()
    reply = feishu.send_text.call_args.args[1]
    assert "未能整理" in reply
    assert "get_issue" not in reply and "已创建" not in reply


@pytest.mark.asyncio
async def test_normal_reply_preserves_identifiers_files_and_links_without_rewrite():
    reply = "PROJ-1 的附件 get_issue.log，请查看 https://example.com/get_issue"
    agent, llm, feishu, _ = make_agent([{"content": reply}] * 2)

    await agent.run("查看附件", "ou_1", "oc_1")

    assert llm.chat.await_count == 2
    assert all(call.kwargs.get("tool_choice") != "none" for call in llm.chat.call_args_list)
    feishu.send_text.assert_called_once_with("oc_1", reply)


@pytest.mark.asyncio
async def test_existing_issue_query_can_report_it_was_created():
    reply = "PROJ-1 已创建，目前进行中。"
    agent, _, feishu, _ = make_agent([
        tool_call_message("get_issue", {"issue_key": "PROJ-1"}), {"content": reply},
    ])
    await agent.run("PROJ-1 是否已经创建？", "ou_1", "oc_1")
    feishu.send_text.assert_called_once_with("oc_1", reply)


@pytest.mark.asyncio
async def test_normal_creation_does_not_accept_a_success_claim_without_a_result():
    agent, llm, feishu, _ = make_agent([{"content": "已创建 PROJ-1"}] * 2)

    await agent.run("创建工单", "ou_1", "oc_1")

    agent._jira.create_issue.assert_not_called()
    assert llm.chat.await_count == 2
    assert "未提交创建请求" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_unverified_preview_can_fetch_real_metadata_before_reply():
    from src.agent.tools.jira_tools import get_create_metadata

    candidate = "已查询字段，预览：现场使用当前群绑定现场。"
    preview = "创建预览：现场为江苏 / 测试现场。请确认。"
    agent, llm, feishu, session = make_agent([
        {"content": candidate},
        tool_call_message("get_create_metadata", {"project_key": "SMTAOITS"}),
        {"role": "assistant", "content": preview},
    ])
    agent._registry.register("get_create_metadata", "查询字段")(get_create_metadata)
    agent._site_config = MagicMock()
    agent._site_config.get_site_by_chat.return_value = {"jira_field_value": "江苏 / 测试现场"}

    await agent.run("帮我登记一个故障，先给我看预览", "ou_1", "oc_1")

    agent._jira.get_create_metadata.assert_called_once_with("SMTAOITS")
    agent._jira.create_issue.assert_not_called()
    assert llm.chat.await_count == 3
    assert '"metadata_available": false' in llm.chat.call_args_list[1].args[0][-1]["content"]
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert not any(item.get("content") == candidate for item in saved)
    result = next(json.loads(item["content"])["result"] for item in saved if item["role"] == "tool")
    assert result["recommended_site"] == "江苏 / 测试现场"
    feishu.send_text.assert_called_once_with("oc_1", preview)


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmation", ["确定", "可以，就按刚才那份提交", "确认创建"])
async def test_review_can_create_from_confirmed_draft_using_cached_metadata(confirmation):
    from src.agent.tools.jira_tools import create_issue

    agent, llm, feishu, session = make_agent([
        {"content": "好的，我会提交这张工单。"},
        tool_call_message("create_issue", {
            "project_key": "SMTAOITS", "summary": "模拟故障", "issuetype_name": "故障报告", "attachments": [],
        }),
    ], max_iterations=1)
    agent._registry.register("create_issue", "创建事项")(create_issue)
    agent._config.jira_url = "https://jira.example.com"
    agent._jira.create_issue.return_value = {"key": "SMTAOITS-43"}
    agent._jira.get_issue.return_value = {"key": "SMTAOITS-43", "fields": {"summary": "模拟故障"}}
    session._redis.get.return_value = json.dumps([
        {"role": "user", "content": "创建故障报告，无附件"},
        tool_call_message("get_create_metadata", {"project_key": "SMTAOITS"}),
        {"role": "tool", "tool_call_id": "call_1", "content": json.dumps({"result": create_metadata("SMTAOITS")})},
        {"role": "assistant", "content": "预览：SMTAOITS 故障报告，标题：模拟故障，无附件。是否创建？"},
    ])

    await agent.run(confirmation, "ou_1", "oc_1")

    assert llm.chat.await_count == 2
    assert '"metadata_project": "SMTAOITS"' in llm.chat.call_args.args[0][-1]["content"]
    agent._jira.get_create_metadata.assert_not_called()
    agent._jira.create_issue.assert_called_once()
    feishu.send_card.assert_called_once()
    assert "SMTAOITS-43" in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate", [
    "项目：SMTAOITS\n问题类型：内部需求\n概要：测试\n描述：测试用例\n产品：SMT-AOI\n请确认是否创建。",
    "我需要等待用户对预览的确认。当前我已展示预览并请用户确认，用户尚未回复。",
])
async def test_unsent_draft_is_not_presented_as_assistant_history(candidate):
    preview = "项目：SMTAOITS\n问题类型：内部需求\n概要：测试\n描述：测试用例\n产品：SMT-AOI\n请确认是否创建。"
    agent, llm, feishu, session = make_agent([
        {"content": candidate}, {"role": "assistant", "content": preview},
    ])
    history = [
        {"role": "user", "content": "创建内部需求，概要测试"},
        {"role": "assistant", "content": "请补充产品和描述。"},
    ]
    session._redis.get.return_value = json.dumps(history)

    await agent.run("SMT-AOI，描述测试用例，优先级默认", "ou_1", "oc_1")

    reviewed_history = [item for item in llm.chat.call_args.args[0] if item["role"] == "assistant"]
    assert reviewed_history == [history[1]]
    assert llm.chat.await_count == 2
    agent._jira.create_issue.assert_not_called()
    feishu.send_text.assert_called_once_with("oc_1", preview)
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert saved[-1] == {"role": "assistant", "content": preview}
    assert sum(item.get("content") == preview for item in saved) == 1


@pytest.mark.asyncio
async def test_draft_edits_are_sent_before_confirmed_fields_are_created():
    from src.agent.tools.jira_tools import create_issue

    agent, llm, feishu, session = make_agent()
    agent._config.jira_url = "https://jira.example.com"
    session._redis = agent._create_flow._redis
    agent._registry.register("create_issue", "创建事项")(create_issue)
    agent._jira.create_issue.return_value = {"key": "SMTAOITS-43"}
    agent._jira.get_issue.return_value = {"key": "SMTAOITS-43", "fields": {"summary": "保存后丢失结果"}}
    previews = []
    for request, title, priority in [
        ("创建故障报告，标题测试，无附件", "测试", "P3"),
        ("标题换成保存后丢失结果", "保存后丢失结果", "P3"),
        ("优先级调成P2，其他不变", "保存后丢失结果", "P2"),
    ]:
        preview = f"项目：SMTAOITS\n问题类型：故障报告\n概要：{title}\n优先级：{priority}\n经办人：我自己\n附件：无\n请确认是否创建。"
        previews.append(preview)
        llm.chat.side_effect = [{"role": "assistant", "content": preview}] * 2
        await agent.run(request, "ou_1", "oc_1")
        feishu.send_text.assert_called_with("oc_1", preview)
        agent._jira.create_issue.assert_not_called()
    llm.chat.side_effect = [tool_call_message("create_issue", {
        "project_key": "SMTAOITS", "summary": "保存后丢失结果", "issuetype_name": "故障报告",
        "priority_name": "P2", "attachments": [],
    })]
    await agent.run("这版没问题，可以提交了", "ou_1", "oc_1")
    assert [call.args[1] for call in feishu.send_text.call_args_list[:-1]] == previews
    agent._jira.create_issue.assert_called_once_with(
        "wukangle", "SMTAOITS", "保存后丢失结果", "故障报告",
        description="", priority_name="P2", assignee="wukangle", extra_fields=None,
    )
    feishu.send_card.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("user_message, reply", [
    ("确定", "还缺必填的到期日，请提供日期。"),
    ("先不要提交", "好的，暂不提交。"),
    ("先把标题改成测试", "预览标题已改为：测试。请确认是否创建。"),
    ("确定创建是什么意思？", "表示同意按已展示的预览创建工单。"),
])
async def test_review_preserves_clarification_or_nonconfirmation_without_forcing_tools(user_message, reply):
    from src.agent.tools.jira_tools import create_issue

    agent, llm, feishu, session = make_agent([{"role": "assistant", "content": reply}] * 2)
    agent._registry.register("create_issue", "创建事项")(create_issue)
    session._redis.get.return_value = json.dumps([
        {"role": "user", "content": "创建故障报告"},
        {"role": "assistant", "content": "当前草稿标题为模拟故障，还缺到期日。"},
    ])

    await agent.run(user_message, "ou_1", "oc_1")

    assert llm.chat.await_count == 2
    assert all(call.kwargs.get("tool_choice", "auto") == "auto" for call in llm.chat.call_args_list)
    agent._jira.create_issue.assert_not_called()
    feishu.send_text.assert_called_once_with("oc_1", reply)
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert saved[-1]["content"] == reply
    assert not any(item["role"] == "system" for item in saved)


@pytest.mark.asyncio
async def test_prd_false_success_after_read_still_uses_one_review():
    reply = "已读取事项，尚未创建新工单。"
    agent, llm, feishu, _ = make_agent([
        tool_call_message("get_issue", {"issue_key": "PROJ-1"}),
        {"content": "已创建新工单 PROJ-2"},
        {"content": reply},
    ])

    await agent.run("先阅读 https://example.feishu.cn/docx/doccn1234567890", "ou_1", "oc_1")

    assert llm.chat.await_count == 3
    assert '"tools_called_this_turn": ["get_issue"]' in llm.chat.call_args.args[0][-1]["content"]
    agent._jira.create_issue.assert_not_called()
    feishu.send_text.assert_called_once_with("oc_1", reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [LLMClientError("连接失败"), asyncio.TimeoutError()])
async def test_review_failure_does_not_execute_or_send_candidate(error):
    candidate = "已经帮您提交创建。"
    agent, llm, feishu, _ = make_agent([{"content": candidate}, error])

    await agent.run("按刚才的内容提交", "ou_1", "oc_1")

    assert llm.chat.await_count == 2
    agent._jira.create_issue.assert_not_called()
    feishu.send_text.assert_called_once()
    assert candidate not in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_ambiguous_create_result_does_not_start_another_review(caplog):
    reply = "创建结果暂时无法确认，请先核对 Jira。"
    agent, llm, feishu, _ = make_agent([
        tool_call_message("create_issue", {}), {"role": "assistant", "content": reply},
    ])
    submitted = MagicMock(side_effect=asyncio.TimeoutError())

    @agent._registry.register("create_issue", "创建事项")
    async def create_issue(**context):
        return submitted()

    await agent.run("可以，就按刚才那份提交", "ou_1", "oc_1")

    submitted.assert_called_once()
    assert llm.chat.await_count == 2
    assert "Reviewing unexecuted reply" not in caplog.text
    feishu.send_text.assert_called_once_with("oc_1", reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("model_reply", [
    "之前已创建 SMTAOITS-6935；当前新草稿尚未提交。",
    "已创建 SMTAOITS-99999。",
])
async def test_missing_current_creation_result_reports_verified_previous_issue(model_reply):
    agent, llm, feishu, _ = make_agent([{"role": "assistant", "content": model_reply}] * 2)
    agent._create_flow.complete("ou_1", "oc_1", "SMTAOITS-6935")

    await agent.run("已经创建了？", "ou_1", "oc_1")

    reply = feishu.send_text.call_args.args[1]
    assert "此前" in reply and "SMTAOITS-6935" in reply
    assert "本轮未提交新的创建请求" in reply
    assert "稍后重试" not in reply and "SMTAOITS-99999" not in reply
    agent._jira.create_issue.assert_not_called()
    assert llm.chat.await_count == 2
