"""搜索表单从 SDK 回调到 Jira 查询的回归测试。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from lark_oapi.channel import Events
from lark_oapi.channel.safety import SafetyPipeline
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

from src.card_templates import build_issue_list_card, build_search_card
from src.feishu_channel import FormAwareFeishuChannel, card_action_arguments
from src.handlers import BotHandlers, _build_jira_search_query
from src.services.feishu_bot_main import FeishuBotApp
from src.services.feishu_worker import FeishuWorker
from src.services.feishu_ws_producer import FeishuWsProducer


@pytest.fixture
def search_handlers():
    config = MagicMock(jira_url="https://jira.example.test", agent_enabled=False)
    handlers = BotHandlers(config, MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock())
    handlers._resolve_jira_username = MagicMock(return_value="alice")
    handlers._save_sender_mapping = MagicMock()
    handlers._user_mapper.list_feishu_open_ids.return_value = ["ou_alice", "ou_bob"]
    handlers._jira.jql.return_value = {"issues": [], "total": 0}
    handlers._jira.get_my_issues.return_value = {
        "issues": [], "total": 0, "jira_url": config.jira_url,
        "jql_url": config.jira_url + "/issues/?jql=test",
    }
    return handlers


def issue(key="TEST-123", summary="设备虚焊"):
    return {"key": key, "fields": {"summary": summary, "status": {"name": "处理中"}}}


def card_callback(query, event_id="event-1", action_value=None):
    return P2CardActionTrigger({
        "header": {"event_id": event_id},
        "event": {
            "operator": {"open_id": "ou_alice"}, "token": "callback-token",
            "context": {"open_chat_id": "oc_private", "open_message_id": "om_search"},
            "action": {
                "tag": "button", "value": action_value or {"type": "search_jira"},
                "form_value": {"query": query},
            },
        },
    })


def test_search_menu_sends_submittable_form(search_handlers):
    search_handlers.handle_bot_menu("SearchJira", "ou_alice")
    sent = search_handlers._feishu.send_card.call_args
    assert sent.args[0] == "ou_alice"
    assert sent.kwargs == {"receive_id_type": "open_id"}
    form = sent.args[1]["body"]["elements"][0]
    assert form["tag"] == "form"
    fields = {element["name"]: element for element in form["elements"]}
    field, button = fields["query"], fields["search_submit"]
    assert field["required"] is False
    assert field["max_length"] == 200
    assert button["form_action_type"] == "submit"
    assert button["behaviors"][0]["value"] == {"type": "search_jira"}
    assert fields["assignee"]["initial_option"] == "ou_alice"
    assert fields["assignee"]["tag"] == "select_person"
    assert fields["assignee"]["options"] == [{"value": "ou_alice"}, {"value": "ou_bob"}]
    assert set(fields) == {"query", "assignee", "view", "search_submit"}
    assert fields["view"]["initial_option"] == "unresolved"


@pytest.mark.parametrize("query", ["smtaoits-4894", " SMTAOITS-4894 ", "SmTaOiTs-4894"])
@pytest.mark.asyncio
async def test_key_lookup_uses_operator_identity(search_handlers, query):
    search_handlers._jira.get_my_issues.return_value.update(issues=[issue("SMTAOITS-4894")], total=1)
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private", form_value={"query": query},
    )
    call = search_handlers._jira.get_my_issues.call_args
    assert call.args == ("alice",)
    assert call.kwargs == {"query_filter": 'key = "SMTAOITS-4894"', "limit": 20, "assignee": "alice", "view": "unresolved"}
    card = json.dumps(search_handlers._feishu.send_card.call_args.args[1], ensure_ascii=False)
    assert "SMTAOITS-4894" in card and '"type": "related_issues"' in card


@pytest.mark.parametrize("query", ['虚焊 报警', 'OR', 'a" OR project = SECRET', r'型号A/B+C\\D', '故障(启动)'])
def test_title_terms_are_literal_jql_strings(query):
    label, jql = _build_jira_search_query(query)
    assert label == query
    remaining = jql.removesuffix(" ORDER BY updated DESC")
    decoded_terms = []
    decoder = json.JSONDecoder()
    while remaining:
        assert remaining.startswith("summary ~ ")
        term, offset = decoder.raw_decode(remaining[len("summary ~ "):])
        decoded_terms.append(term)
        remaining = remaining[len("summary ~ ") + offset:]
        assert not remaining or remaining.startswith(" AND ")
        remaining = remaining.removeprefix(" AND ")
    assert len(decoded_terms) == len(query.split())
    assert all(term.startswith('"') and term.endswith('"') for term in decoded_terms)


@pytest.mark.parametrize("query", [None, {}, [], "*?", "x" * 201, "虚焊\n报警"])
@pytest.mark.asyncio
async def test_invalid_input_does_not_query(search_handlers, query):
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private", form_value={"query": query},
    )
    search_handlers._jira.jql.assert_not_called()
    search_handlers._jira.get_my_issues.assert_not_called()
    search_handlers._feishu.send_text.assert_called_once()


@pytest.mark.asyncio
async def test_no_results_does_not_fall_back_to_site_issues(search_handlers):
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private", form_value={"query": "虚焊"},
    )
    search_handlers._jira.get_my_issues.assert_called_once()
    search_handlers._site_config.get_site_by_chat.assert_not_called()
    card = json.dumps(search_handlers._feishu.send_card.call_args.args[1], ensure_ascii=False)
    assert "暂无匹配" in card and "共 0 项" in card
    assert "在 Jira 中查看全部" in card


@pytest.mark.asyncio
async def test_search_error_can_be_retried_without_leaking_details(search_handlers):
    search_handlers._jira.get_my_issues.side_effect = RuntimeError("internal endpoint details")
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private", form_value={"query": "虚焊"},
    )
    search_handlers._feishu.send_card.assert_not_called()
    text = search_handlers._feishu.send_text.call_args.args[1]
    assert "重试" in text and "internal" not in text


@pytest.mark.parametrize("action", [{"type": "search_jira"}, {"type": "related_issues", "issue_key": "TEST-123"}])
@pytest.mark.asyncio
async def test_missing_identity_cannot_search(search_handlers, action):
    search_handlers._resolve_jira_username.return_value = None
    await search_handlers.on_card_action(action, "ou_unknown", "oc_private", form_value={"query": "虚焊"})
    search_handlers._jira.jql.assert_not_called()
    search_handlers._jira.get_my_issues.assert_not_called()


@pytest.mark.asyncio
async def test_related_query_checks_source_and_preserves_identity(search_handlers):
    search_handlers._jira.jql.side_effect = [
        {"issues": [issue()]}, {"issues": [issue("TEST-456")], "total": 25},
    ]
    await search_handlers.on_card_action(
        {"type": "related_issues", "issue_key": "TEST-123"}, "ou_alice", "oc_private",
    )
    calls = search_handlers._jira.jql.call_args_list
    assert calls[0].args == ('key = "TEST-123"',)
    assert calls[1].args == ('issue in linkedIssues("TEST-123") ORDER BY updated DESC',)
    assert all(call.kwargs["user_name"] == "alice" for call in calls)
    card = json.dumps(search_handlers._feishu.send_card.call_args.args[1], ensure_ascii=False)
    assert "TEST-123 的关联事项" in card and "TEST-456" in card
    assert "共 25 项" in card and "在 Jira 中查看全部" in card


@pytest.mark.asyncio
async def test_hidden_source_cannot_be_used_to_probe_links(search_handlers):
    await search_handlers.on_card_action(
        {"type": "related_issues", "issue_key": "TEST-123"}, "ou_alice", "oc_private",
    )
    search_handlers._jira.jql.assert_called_once()
    search_handlers._feishu.send_card.assert_not_called()
    assert "不存在或" in search_handlers._feishu.send_text.call_args.args[1]


@pytest.mark.parametrize("key", ['TEST-123") OR key != "TEST-1', "test-123", {}, ""])
@pytest.mark.asyncio
async def test_invalid_related_key_cannot_reach_jira(search_handlers, key):
    await search_handlers.on_card_action(
        {"type": "related_issues", "issue_key": key}, "ou_alice", "oc_private",
    )
    search_handlers._jira.jql.assert_not_called()


def test_existing_lists_keep_their_buttons_by_default():
    card = json.dumps(build_issue_list_card([issue()]))
    assert '"type": "view_issue"' in card
    assert "related_issues" not in card


def test_legacy_menu_uses_shared_search_handler(search_handlers):
    app = object.__new__(FeishuBotApp)
    event = SimpleNamespace(event={
        "event_key": "SearchJira", "operator": {"operator_id": {"open_id": "ou_alice"}},
    })
    app._handle_bot_menu(event, search_handlers._feishu, search_handlers)
    assert search_handlers._feishu.send_card.call_args.args[1] == build_search_card(
        filters={"assignee": "ou_alice"}, assignees=["ou_alice", "ou_bob"],
    )


@pytest.mark.asyncio
async def test_sdk_queue_worker_preserves_changed_input_and_deduplicates_redelivery(search_handlers):
    channel = FormAwareFeishuChannel(app_id="test-app", app_secret="test-secret")
    channel._safety = SafetyPipeline(loop=asyncio.get_running_loop(), on_message=AsyncMock())
    producer = object.__new__(FeishuWsProducer)
    producer._redis = object()
    channel.on(Events.CARD_ACTION, producer._on_card_action)
    with patch("src.services.feishu_ws_producer.push_event", return_value=True) as push:
        try:
            for query, event_id in [("虚焊", "1"), ("虚焊", "1"), ("报警", "2"), ("报警", "3")]:
                await channel._handle_interaction_event(card_callback(query, event_id))
        finally:
            await channel._safety.dispose()
    assert push.call_count == 3
    worker = object.__new__(FeishuWorker)
    worker._handlers = search_handlers
    for call in push.call_args_list:
        assert call.args[1] == "card_action"
        payload = call.args[2]
        assert payload["action_value"] == {"type": "search_jira"}
        assert await worker._process_event({"type": "card_action", "data": payload})
    calls = search_handlers._jira.get_my_issues.call_args_list
    assert ["虚焊" in call.kwargs["query_filter"] for call in calls] == [True, False, False]
    assert all(call.args == ("alice",) for call in calls)
    assert search_handlers._feishu.update_message.call_count == 3
    search_handlers._feishu.send_card.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_card_callback_passes_form_values(search_handlers):
    search_handlers._resolve_jira_username.side_effect = ["alice", "bob"]
    channel = FormAwareFeishuChannel(app_id="test-app", app_secret="test-secret")
    channel.on(Events.CARD_ACTION, lambda event: search_handlers.on_card_action(**card_action_arguments(event)))
    callback = card_callback("TEST-123")
    callback.event.action.form_value.update(assignee="ou_bob", view="resolved")
    await channel._handle_interaction_event(callback)
    search_handlers._jira.get_my_issues.assert_called_once_with(
        "alice", limit=20, assignee="bob", view="resolved", query_filter='key = "TEST-123"',
    )
    assert search_handlers._feishu.update_message.call_args.args[0] == "om_search"


@pytest.mark.asyncio
async def test_related_button_without_form_can_retry_using_callback_token():
    channel = FormAwareFeishuChannel(app_id="test-app", app_secret="test-secret")
    channel._safety = SafetyPipeline(loop=asyncio.get_running_loop(), on_message=AsyncMock())
    received = []
    channel.on(Events.CARD_ACTION, lambda event: received.append(card_action_arguments(event)))
    try:
        for token in ("click-1", "click-1", "click-2"):
            callback = card_callback(None, None, {"type": "related_issues", "issue_key": "TEST-123"})
            callback.event.action.form_value = None
            callback.event.token = token
            await channel._handle_interaction_event(callback)
    finally:
        await channel._safety.dispose()
    assert len(received) == 2
    assert all(event["form_value"] == {} for event in received)
    assert all(event["action_value"] == {"type": "related_issues", "issue_key": "TEST-123"} for event in received)


@pytest.mark.asyncio
async def test_existing_write_action_keeps_sdk_dedup_identity():
    channel = FormAwareFeishuChannel(app_id="test-app", app_secret="test-secret")
    action = {"type": "transition_issue", "issue_key": "TEST-123", "transition_id": "21"}
    received = []
    channel.on(Events.CARD_ACTION, lambda event: received.append(event.action.value))
    await channel._handle_interaction_event(card_callback(None, action_value=action))
    assert received == [action]


@pytest.mark.asyncio
async def test_blank_query_lists_my_unresolved_issues(search_handlers):
    await search_handlers.on_card_action({"type": "search_jira"}, "ou_alice", "oc_private")
    search_handlers._jira.get_my_issues.assert_called_once_with(
        "alice", limit=20, assignee="alice", view="unresolved", query_filter="",
    )


@pytest.mark.parametrize("view", ["unresolved", "resolved", "all"])
@pytest.mark.asyncio
async def test_filters_update_original_card_and_keep_operator_permissions(search_handlers, view):
    search_handlers._resolve_jira_username.side_effect = lambda open_id: {"ou_alice": "alice", "ou_bob": "bob"}[open_id]
    form = {"query": "虚焊", "assignee": "ou_bob", "view": view}
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private", message_id="om_search", form_value=form,
    )
    call = search_handlers._jira.get_my_issues.call_args
    assert call.args == ("alice",) and call.kwargs["assignee"] == "bob"
    assert call.kwargs["view"] == view and "虚焊" in call.kwargs["query_filter"]
    message_id, card = search_handlers._feishu.update_message.call_args.args
    assert message_id == "om_search"
    fields = {element["name"]: element for element in card["body"]["elements"][0]["elements"]}
    assert fields["assignee"]["initial_option"] == "ou_bob"
    assert fields["view"]["initial_option"] == view
    assert fields["query"]["default_value"] == "虚焊"
    search_handlers._feishu.send_card.assert_not_called()


@pytest.mark.asyncio
async def test_missing_selected_person_mapping_never_falls_back_to_self(search_handlers):
    search_handlers._resolve_jira_username.side_effect = ["alice", None]
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private",
        message_id="om_search", form_value={"assignee": "ou_bob"},
    )
    search_handlers._jira.get_my_issues.assert_not_called()
    search_handlers._feishu.update_message.assert_not_called()
    assert "所选人员未匹配到 Jira 账号" in search_handlers._feishu.send_text.call_args.args[1]


def test_my_jira_menu_opens_filtered_results(search_handlers):
    search_handlers.handle_bot_menu("MyJira", "ou_alice")
    search_handlers._jira.get_my_issues.assert_called_once_with(
        "alice", limit=20, assignee="alice", view="unresolved", query_filter="",
    )
    assert search_handlers._feishu.send_card.call_args.kwargs == {"receive_id_type": "open_id"}


@pytest.mark.parametrize("form", [
    {"assignee": {}}, {"assignee": "bob"}, {"assignee_query": "x" * 81},
    {"assignee_query": "bob\n"}, {"view": "unknown"}, {"view": []}, [],
])
@pytest.mark.asyncio
async def test_invalid_filters_never_query(search_handlers, form):
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private", form_value=form,
    )
    search_handlers._jira.get_my_issues.assert_not_called()
    search_handlers._jira.find_user.assert_not_called()
    search_handlers._feishu.update_message.assert_not_called()


@pytest.mark.asyncio
async def test_card_update_failure_is_not_reported_as_jira_query_failure(search_handlers):
    search_handlers._feishu.update_message.side_effect = RuntimeError("11310 element exceeds the limit")
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private", message_id="om_search",
    )
    assert "更新卡片失败" in search_handlers._feishu.send_text.call_args.args[1]
    assert "11310" not in search_handlers._feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_oversize_card_keeps_original_card_and_does_not_drop_people_or_results(search_handlers):
    search_handlers._user_mapper.list_feishu_open_ids.return_value = [f"ou_{index:032d}" for index in range(400)]
    search_handlers._jira.get_my_issues.return_value.update(
        issues=[issue(f"TEST-{index}", "标题很长的现场问题" * 10) for index in range(20)], total=800,
    )
    await search_handlers.on_card_action(
        {"type": "search_jira"}, "ou_alice", "oc_private", message_id="om_search",
    )
    search_handlers._feishu.update_message.assert_not_called()
    search_handlers._feishu.send_card.assert_not_called()
    assert "搜索卡片内容过多" in search_handlers._feishu.send_text.call_args.args[1]


def test_search_card_with_full_results_and_directory_stays_under_element_limit():
    def tagged_elements(node):
        if isinstance(node, list):
            return sum(tagged_elements(item) for item in node)
        if isinstance(node, dict):
            return int("tag" in node) + sum(tagged_elements(value) for value in node.values())
        return 0

    card = build_search_card(
        {"issues": [issue(f"TEST-{index}", "标题很长的现场问题" * 10) for index in range(25)], "total": 801,
         "jira_url": "https://jira.test", "jql_url": "https://jira.test/issues/?jql=test"},
        {"assignee": "ou_alice"}, [f"ou_{index:032d}" for index in range(260)],
    )
    assert tagged_elements(card) < 200
    text = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
    assert len(text.encode("utf-8")) < 30 * 1024
    assert "共 801 项，展示 20 项" in text
    assert "还有 781 项" in text and "在 Jira 中查看全部" in text
    assert "TEST-19" in text and "TEST-20" not in text


def test_search_card_preserves_global_priority_order_across_statuses():
    issues = [issue(f"TEST-{index}") for index in range(3)]
    for index, status in enumerate(("处理中", "待处理", "处理中")):
        issues[index]["fields"].update(status={"name": status}, priority={"name": f"P{index}"})
    card = build_search_card(
        {"issues": issues, "total": 3, "jira_url": "https://jira.test", "jql_url": ""},
        {"assignee": "ou_alice"}, ["ou_alice"],
    )
    text = json.dumps(card, ensure_ascii=False)
    assert text.index("[TEST-0]") < text.index("[TEST-1]") < text.index("[TEST-2]")
    assert "分组数量" not in text
    buttons = [element for row in card["body"]["elements"] if row["tag"] == "column_set"
               for column in row["columns"] for element in column["elements"] if "value" in element]
    assert [button["value"] for button in buttons] == [
        {"type": action, "issue_key": f"TEST-{index}"}
        for index in range(3) for action in ("view_issue", "related_issues")
    ]
