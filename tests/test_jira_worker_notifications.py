"""Jira 群通知仅针对完成/拒绝状态变更，且只发送到绑定群。"""

from unittest.mock import MagicMock, call

import pytest

from src.config import BotConfig
from src.services.jira_worker import JiraWorker


@pytest.fixture
def worker():
    instance = JiraWorker(BotConfig(default_notify_chat_id="oc_default"))
    instance._feishu = MagicMock()
    instance._redis = MagicMock()
    instance._get_site_for_issue = MagicMock(return_value={
        "id": "test_site", "name": "测试现场",
        "feishu_chat_ids": ["oc_bound_1", "oc_bound_2"],
    })
    instance._is_notification_enabled = MagicMock(return_value=True)
    instance._notify_assignee = MagicMock()
    instance._notify_mentioned_users = MagicMock()
    instance._maybe_handle_confirm_group = MagicMock()
    return instance


@pytest.fixture
def issue():
    return {"key": "TEST-123", "fields": {
        "summary": "测试通知", "status": {"name": "完成"},
    }}


def _status_change(target, previous="处理中", **extra):
    return {"field": "status", "fromString": previous, "toString": target, **extra}


@pytest.mark.parametrize("target", ["完成", "拒绝"])
def test_terminal_transition_notifies_bound_chats(worker, issue, target):
    changelog = {"items": [_status_change(target, **{"from": "1", "to": "2"})]}

    worker._handle_issue_updated(issue, changelog)

    assert [entry.args[0] for entry in worker._feishu.send_card.call_args_list] == [
        "oc_bound_1", "oc_bound_2",
    ]
    worker._is_notification_enabled.assert_called_once_with(
        "jira:issue_updated_status", worker._get_site_for_issue.return_value,
    )


@pytest.mark.parametrize("target", ["完成", "拒绝"])
def test_terminal_transition_without_status_ids_uses_names(worker, issue, target):
    worker._handle_issue_updated(issue, {"items": [_status_change(target)]})

    assert worker._feishu.send_card.call_count == 2


@pytest.mark.parametrize("changelog", [
    None,
    {},
    {"items": []},
    {"items": [{"field": "description", "toString": "完成"}]},
    {"items": [{"field": "resolution", "toString": "拒绝"}]},
    {"items": [_status_change("处理中", "待处理")]},
    {"items": [_status_change("重新打开", "完成")]},
    {"items": [_status_change("待确认")]},
    {"items": [_status_change("Done")]},
    {"items": [_status_change("完成", "完成")]},
    {"items": [_status_change("拒绝", "拒绝")]},
    {"items": [_status_change("完成", **{"from": "2", "to": "2"})]},
    {"items": [{"field": "status", "toString": "完成"}]},
])
def test_non_terminal_or_unchanged_event_does_not_notify(worker, issue, changelog):
    worker._handle_issue_updated(issue, changelog)

    worker._feishu.send_card.assert_not_called()


def test_disabled_status_notification_still_suppresses_terminal_event(worker, issue):
    worker._is_notification_enabled.return_value = False

    worker._handle_issue_updated(issue, {"items": [_status_change("完成")]})

    worker._feishu.send_card.assert_not_called()


@pytest.mark.parametrize("site", [None, {}, {"id": "empty", "feishu_chat_ids": []}])
def test_terminal_event_without_bound_chats_never_uses_default(worker, issue, site):
    worker._get_site_for_issue.return_value = site

    worker._handle_issue_updated(issue, {"items": [_status_change("完成")]})

    worker._feishu.send_card.assert_not_called()


def test_comment_keeps_mentions_and_coordination_without_group_notification(worker, issue):
    comment = {"body": "@fae 信息待确认"}

    worker._handle_comment_created(issue, comment)

    worker._feishu.send_card.assert_not_called()
    worker._notify_mentioned_users.assert_called_once_with(
        "TEST-123", comment["body"], comment,
    )
    worker._maybe_handle_confirm_group.assert_called_once_with(issue, comment)


def test_comment_update_keeps_coordination_without_group_notification(worker, issue):
    comment = {"body": "信息待确认"}

    worker._handle_issue_updated(issue, None, "issue_commented", comment)

    worker._feishu.send_card.assert_not_called()
    worker._maybe_handle_confirm_group.assert_called_once_with(issue, comment)


def test_assignee_update_keeps_private_notification(worker, issue):
    changelog = {"items": [{"field": "assignee", "toString": "new_assignee"}]}

    worker._handle_issue_updated(issue, changelog)

    worker._feishu.send_card.assert_not_called()
    worker._notify_assignee.assert_called_once_with("TEST-123", "new_assignee")


def test_terminal_event_with_comment_notifies_only_once_per_chat(worker, issue):
    comment = {"body": "信息待确认"}

    worker._handle_issue_updated(
        issue, {"items": [_status_change("拒绝")]}, "issue_commented", comment,
    )

    assert worker._feishu.send_card.call_count == 2
    worker._maybe_handle_confirm_group.assert_called_once_with(issue, comment)


def test_chat_send_failure_does_not_use_default_or_skip_other_bound_chats(worker):
    worker._feishu.send_card.side_effect = [RuntimeError("send failed"), None]
    site = worker._get_site_for_issue.return_value
    card = {"test": "notification"}

    worker._send_to_site_chats(site, card)

    assert worker._feishu.send_card.call_args_list == [
        call("oc_bound_1", card), call("oc_bound_2", card),
    ]


@pytest.mark.asyncio
async def test_webhook_events_only_notify_on_terminal_transition(worker, issue):
    changes = [
        {"type": "jira:issue_created", "data": {"issue": issue}},
        {"type": "jira:comment_created", "data": {
            "issue": issue, "comment": {"id": "10", "body": "补充材料"},
        }},
        {"type": "jira:issue_updated", "data": {
            "issue": issue, "changelog": {"items": [_status_change("处理中", "待处理")]},
        }},
        {"type": "jira:issue_updated", "data": {
            "issue": issue, "changelog": {"items": [_status_change("完成")]},
        }},
    ]

    for event in changes:
        assert await worker._process_event(event) is True

    assert worker._feishu.send_card.call_count == 2
