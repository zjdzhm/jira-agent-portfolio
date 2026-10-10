"""测试 BotHandlers 中的辅助方法"""

import json

import pytest
from unittest.mock import MagicMock

from src.handlers import BotHandlers
from src.user_mapper import UserMapper


@pytest.fixture
def handlers():
    """BotHandlers fixture"""
    config = MagicMock(redis_url="redis://localhost:6379/0")
    feishu = MagicMock()
    jira = MagicMock()
    site_config = MagicMock()
    user_mapper = MagicMock()
    health_status = MagicMock()
    return BotHandlers(config, feishu, jira, site_config, user_mapper, health_status)


class TestMyIssues:
    @pytest.mark.parametrize("chat_id,receive_type,site", [
        ("ou_1", "open_id", None),
        ("oc_1", "chat_id", {"name": "测试现场", "jira_project_keys": "TEST"}),
    ])
    def test_empty_list_keeps_navigation_and_user_scope(self, handlers, chat_id, receive_type, site):
        handlers._resolve_jira_username = MagicMock(return_value="alice")
        handlers._jira.get_my_issues.return_value = {
            "issues": [], "total": 0, "view": "unresolved", "jira_url": "https://jira.test.com",
            "jql_url": "https://jira.test.com/issues/?jql=unresolved",
            "unresolved_url": "https://jira.test.com/issues/?jql=unresolved",
            "resolved_url": "https://jira.test.com/issues/?jql=resolved",
        }
        handlers._handle_my_issues(chat_id, "ou_1", site, receive_id_type=receive_type)
        handlers._jira.get_my_issues.assert_called_once_with(
            user_name="alice", project_keys=(site or {}).get("jira_project_keys", ""),
        )
        sent = handlers._feishu.send_card.call_args
        assert sent.args[0] == chat_id
        assert sent.kwargs == {"receive_id_type": receive_type}
        assert "查看已解决" in json.dumps(sent.args[1], ensure_ascii=False)

    def test_missing_identity_cannot_query(self, handlers):
        handlers._resolve_jira_username = MagicMock(return_value=None)
        handlers._handle_my_issues("oc_1", "ou_1", None)
        handlers._jira.get_my_issues.assert_not_called()
        handlers._feishu.send_card.assert_not_called()


@pytest.mark.parametrize("email_field", ["email", "enterprise_email"])
def test_handler_resolves_selected_user_with_shared_mapper(handlers, email_field):
    redis_client = MagicMock()
    redis_client.hgetall.return_value = {
        b"open_id": b"ou_person", email_field.encode(): b"person@example.test",
    }
    handlers._user_mapper = UserMapper(
        handlers._config, handlers._feishu, handlers._jira, redis_client,
    )
    handlers._jira.find_user.return_value = [
        {"name": "wrong", "emailAddress": "other@example.test", "active": True},
        {"name": "engineer", "emailAddress": "person@example.test", "active": True},
    ]
    assert handlers._resolve_jira_username("ou_person") == "engineer"
    handlers._feishu.get_user_by_open_id.assert_not_called()
