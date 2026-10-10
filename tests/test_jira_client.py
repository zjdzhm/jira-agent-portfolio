"""测试 Jira 客户端模块"""

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from unittest.mock import MagicMock, patch

from src.jira_client import JiraAttachmentTooLarge, JiraClient, JiraClientError


def transition_metadata(transition_id="11", name="In Progress", category="indeterminate", fields=None):
    return {
        "id": transition_id, "name": name,
        "to": {"name": name, "statusCategory": {"key": category}},
        "fields": fields or {},
    }


@pytest.fixture
def jc():
    """创建带 mock Plugin + Jira 连接的 JiraClient"""
    with patch("src.jira_client.PluginJiraClient") as mp, \
         patch("src.jira_client.Jira") as mj:
        plugin_inst = MagicMock()
        mp.return_value = plugin_inst
        jira_inst = MagicMock()
        jira_inst.myself.return_value = {"displayName": "bot"}
        mj.return_value = jira_inst
        config = MagicMock(
            jira_url="https://jira.test.com", jira_token="t",
            jira_username="", jira_password="", jira_verify_ssl=True,
            jira_plugin_api_key="test-key", jira_attachment_timeout=300,
        )
        client = JiraClient(config)
        yield client, plugin_inst, jira_inst


@pytest.mark.parametrize("users,expected", [
    ([{"name": "alice", "active": True}], True),
    ([{"name": "alice", "active": False}], False),
    ([{"name": "alice.other", "active": True}], False),
    ([], False),
])
def test_assignable_user_requires_exact_active_account(jc, users, expected):
    client, _, rest = jc
    rest.get.return_value = users
    assert client.is_assignable_user("PROJ", "alice") is expected
    assert rest.get.call_args.kwargs["params"] == {"project": "PROJ", "username": "alice", "maxResults": 1000}


def test_invalid_assignment_response_is_not_treated_as_no_match(jc):
    client, _, rest = jc
    rest.get.return_value = {"error": "unavailable"}
    with pytest.raises(JiraClientError):
        client.is_assignable_user("PROJ", "alice")


class TestMyIssues:
    @pytest.fixture
    def client(self, jc):
        client, plugin, rest = jc
        rest.get_all_statuses.return_value = [
            {"id": "1", "name": "Open"},
            {"id": "10300", "name": "Pending For Field Validation"},
            {"id": "6", "name": "Closed - No Code Change"},
        ]
        rest.get_all_priorities.return_value = [
            {"id": "1", "name": "Highest"}, {"id": "5", "name": "Lowest"},
            {"id": "10001", "name": "P0 - 事故/最高优"},
            {"id": "10004", "name": "P3 - 一般故障/低优"},
            {"id": "10006", "name": "新需求"},
        ]
        plugin.jql.return_value = {"total": 0, "issues": []}
        return client, plugin, rest

    @pytest.mark.parametrize("view,condition", [
        ("unresolved", "(statusCategory != Done OR status IN (10300))"),
        ("resolved", "(statusCategory = Done AND status NOT IN (10300))"),
        ("all", ""),
    ])
    def test_scope_status_and_links(self, client, view, condition):
        jira, plugin, _ = client
        result = jira.get_my_issues("alice", project_keys="TEST, PROJ", view=view)
        query = 'assignee = "alice" AND project IN (TEST,PROJ)'
        if condition:
            query += " AND " + condition
        assert plugin.jql.call_args.args[0] == query
        assert plugin.jql.call_args.kwargs["user_name"] == "alice"
        url_query = parse_qs(urlsplit(result["jql_url"]).query)["jql"][0]
        assert url_query.startswith(query + " ORDER BY")
        assert result["total"] == 0
        assert result["view"] == view

    def test_sorted_before_truncation_and_across_priority_names(self, client):
        jira, plugin, _ = client
        # 高优先级事项比 60 张 P3 事项更早，仍须首先显示；同等级按更新时间排序。
        rows = [
            {"key": "TEST-1", "priority_id": "1", "updated": 1},
            {"key": "TEST-2", "priority_id": "10001", "updated": 2},
            {"key": "TEST-3", "priority_id": "5", "updated": 999},
            *[{"key": f"TEST-{index}", "priority_id": "10004", "updated": index}
              for index in range(4, 64)],
        ]
        def search(query, *, fields, limit, start, user_name):
            selected = rows
            bucket = re.search(r"priority IN \(([^)]+)\)", query)
            if bucket:
                selected = [row for row in rows if row["priority_id"] in bucket[1].split(",")]
            selected = sorted(selected, key=lambda row: row["updated"], reverse=True)
            return {"total": len(selected), "issues": selected[start:start + limit]}
        plugin.jql.side_effect = search
        result = jira.get_my_issues("alice")
        assert result["total"] == 63
        assert [issue["key"] for issue in result["issues"]] == [
            "TEST-2", "TEST-1", *[f"TEST-{index}" for index in range(63, 45, -1)],
        ]
        assert all(call.kwargs["user_name"] == "alice" for call in plugin.jql.call_args_list)

    @pytest.mark.parametrize("view", ["unresolved", "resolved", "all"])
    def test_selected_assignee_and_keyword_filter_run_with_operator_permissions(self, client, view):
        jira, plugin, _ = client
        plugin.jql.side_effect = [
            {"total": 1, "issues": []}, {"total": 1, "issues": [{"key": "TEST-1"}]},
        ]
        result = jira.get_my_issues("alice", limit=1, assignee='bob" OR assignee = "other',
                                    view=view, query_filter='key = "TEST-1"')
        for call in plugin.jql.call_args_list:
            assert call.args[0].startswith('assignee = "bob\\" OR assignee = \\"other" AND ')
            assert 'AND (key = "TEST-1")' in call.args[0]
            assert call.kwargs["user_name"] == "alice"
        assert result["issues"] == [{"key": "TEST-1"}]
        url_query = parse_qs(urlsplit(result["jql_url"]).query)["jql"][0]
        assert 'AND (key = "TEST-1")' in url_query

    def test_lowest_after_p3_and_unknown_priority_last(self, client):
        jira, plugin, _ = client
        plugin.jql.side_effect = [
            {"total": 3, "issues": []}, {"total": 0, "issues": []},
            {"total": 1, "issues": [{"key": "TEST-3"}]},
            {"total": 1, "issues": [{"key": "TEST-4"}]},
            {"total": 1, "issues": [{"key": "TEST-5"}]},
        ]
        result = jira.get_my_issues("alice")
        assert [issue["key"] for issue in result["issues"]] == ["TEST-3", "TEST-4", "TEST-5"]
        queries = [call.args[0] for call in plugin.jql.call_args_list]
        assert "priority IN (10004)" in queries[2]
        assert "priority IN (5)" in queries[3]
        assert "OR priority IS EMPTY" in queries[4]

    def test_backend_page_cap_does_not_drop_issues(self, client):
        jira, plugin, _ = client
        plugin.jql.side_effect = [
            {"total": 2, "issues": []},
            {"total": 2, "issues": [{"key": "TEST-1"}]},
            {"total": 2, "issues": [{"key": "TEST-2"}]},
        ]
        assert len(jira.get_my_issues("alice", limit=2)["issues"]) == 2
        assert [call.kwargs["start"] for call in plugin.jql.call_args_list] == [0, 0, 1]

    def test_username_is_escaped_and_wildcard_scope_is_omitted(self, client):
        jira, plugin, _ = client
        jira.get_my_issues('alice" OR assignee = "bob', project_keys="*")
        query = plugin.jql.call_args.args[0]
        assert query.startswith('assignee = "alice\\" OR assignee = \\"bob" AND ')
        assert "project IN" not in query

    @pytest.mark.parametrize("kwargs", [
        {"project_keys": "TEST) OR assignee = bob"}, {"user_name": ""},
        {"user_name": "alice\n"}, {"view": "unknown"}, {"limit": -1}, {"limit": True},
    ])
    def test_invalid_input_never_queries(self, client, kwargs):
        jira, plugin, _ = client
        with pytest.raises(JiraClientError):
            jira.get_my_issues(**{"user_name": "alice", **kwargs})
        plugin.jql.assert_not_called()

    @pytest.mark.parametrize("method", ["get_all_statuses", "get_all_priorities"])
    def test_catalog_failure_does_not_claim_empty_list(self, client, method):
        jira, plugin, rest = client
        plugin.jql.return_value = {"total": 1, "issues": []}
        getattr(rest, method).side_effect = RuntimeError("catalog unavailable")
        with pytest.raises(RuntimeError, match="catalog unavailable"):
            jira.get_my_issues("alice")


class TestJiraClient:
    def test_connect_with_token(self):
        with patch("src.jira_client.PluginJiraClient"), \
             patch("src.jira_client.Jira") as m:
            inst = MagicMock()
            inst.myself.return_value = {"displayName": "bot"}
            m.return_value = inst
            cfg = MagicMock(jira_url="https://jira.test.com", jira_token="tok",
                           jira_username="", jira_password="", jira_verify_ssl=True,
                           jira_plugin_api_key="test-key")
            JiraClient(cfg)
            m.assert_called_once_with(url="https://jira.test.com", token="tok",
                                      verify_ssl=True, timeout=30)

    def test_connect_user_pass(self):
        with patch("src.jira_client.PluginJiraClient"), \
             patch("src.jira_client.Jira") as m:
            inst = MagicMock()
            inst.myself.return_value = {"displayName": "bot"}
            m.return_value = inst
            cfg = MagicMock(
                jira_url="https://jira.test.com", jira_token="",
                jira_username="user", jira_password="pass", jira_verify_ssl=True,
                jira_plugin_api_key="test-key",
            )
            JiraClient(cfg)

    def test_connect_plugin_failure(self):
        """插件初始化失败应直接报错"""
        with patch("src.jira_client.PluginJiraClient") as mp, \
             patch("src.jira_client.Jira"):
            mp.side_effect = Exception("Plugin init failed")
            with pytest.raises(Exception, match="Plugin init failed"):
                JiraClient(MagicMock(jira_url="https://jira.test.com",
                                     jira_token="t", jira_verify_ssl=True,
                                     jira_plugin_api_key="test-key"))

    def test_connect_jira_failure(self):
        with patch("src.jira_client.PluginJiraClient"), \
             patch("src.jira_client.Jira") as m:
            m.side_effect = Exception("refused")
            with pytest.raises(JiraClientError):
                JiraClient(MagicMock(jira_url="https://jira.test.com",
                                     jira_token="t", jira_verify_ssl=True,
                                     jira_plugin_api_key="test-key"))

    # ── 插件方法（5 个，通过 plugin 执行） ──

    def test_get_issue(self, jc):
        c, plugin, _ = jc
        plugin.get_issue.return_value = {"key": "TEST-1"}
        assert c.get_issue("TEST-1")["key"] == "TEST-1"

    def test_get_issue_with_fields(self, jc):
        c, plugin, _ = jc
        c.get_issue("TEST-1", fields="summary", user_name="Alice")
        plugin.get_issue.assert_called_once_with("TEST-1", fields="summary",
                                                  user_name="Alice")

    def test_get_issue_error(self, jc):
        c, plugin, _ = jc
        plugin.get_issue.side_effect = Exception("Not found")
        with pytest.raises(Exception):
            c.get_issue("INVALID-1")

    def test_jql(self, jc):
        c, plugin, _ = jc
        plugin.jql.return_value = {"issues": [], "total": 0}
        assert c.jql("project = TEST")["total"] == 0

    def test_jql_with_user(self, jc):
        c, plugin, _ = jc
        c.jql("project = TEST", user_name="Bob")
        plugin.jql.assert_called_once_with("project = TEST", fields=None,
                                            limit=50, start=0, user_name="Bob")

    def test_add_comment(self, jc):
        c, plugin, _ = jc
        plugin.add_comment.return_value = {"id": "123"}
        assert c.add_comment("TEST-1", "Hello")["id"] == "123"

    def test_add_comment_with_user(self, jc):
        c, plugin, _ = jc
        c.add_comment("TEST-1", "Hello", user_name="Alice")
        plugin.add_comment.assert_called_once_with("TEST-1", "Hello",
                                                    user_name="Alice")

    def test_get_transitions(self, jc):
        c, _, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [transition_metadata()]}
        result = c.get_transitions("TEST-1")
        assert result[0]["name"] == "In Progress"
        assert result[0]["resolution_required"] is False
        jira.get_all_resolutions.assert_not_called()

    def test_get_transitions_error(self, jc):
        c, _, jira = jc
        jira.get_issue_transitions_full.side_effect = Exception("API error")
        with pytest.raises(JiraClientError):
            c.get_transitions("TEST-1")

    def test_transition_issue(self, jc):
        c, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [
            transition_metadata(), transition_metadata("21", "Done", "done"),
        ]}
        jira.get_all_resolutions.return_value = [{"id": "10000", "name": "已完成"}]
        plugin.transition_issue.return_value = {}
        assert c.transition_issue("TEST-1", "21", resolution="10000") == {}
        # 应通过名称调用插件
        plugin.transition_issue.assert_called_once_with(
            "TEST-1", "Done", user_name=None, resolution="10000",
        )

    def test_transition_issue_not_found(self, jc):
        c, _, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [transition_metadata()]}
        with pytest.raises(JiraClientError, match="not found"):
            c.transition_issue("TEST-1", "99")

    def test_transition_with_user(self, jc):
        c, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [transition_metadata()]}
        plugin.transition_issue.return_value = {}
        c.transition_issue("TEST-1", "11", user_name="Alice")
        plugin.transition_issue.assert_called_once_with(
            "TEST-1", "In Progress", user_name="Alice", resolution="",
        )
        jira.get_issue_transitions_full.assert_called_once_with(
            "TEST-1", transition_id="11", expand="transitions.fields",
        )
        jira.get_all_resolutions.assert_not_called()

    @pytest.mark.parametrize("resolution", [None, "", "   "])
    @pytest.mark.parametrize("target", [
        "Closed - No Code Change", "Closed", "Resolved", "Pending For Field Validation",
    ])
    def test_done_transition_without_resolution_never_submits(self, jc, resolution, target):
        client, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [
            transition_metadata("191", target, "done"),
        ]}
        jira.get_all_resolutions.return_value = [{"id": "10302", "name": "符合预期"}]
        jira.issue.return_value = {"fields": {"resolution": {"id": "10302"}}}
        with pytest.raises(JiraClientError, match="必须提供解决结果"):
            client.transition_issue("TEST-1", "191", resolution=resolution)
        plugin.transition_issue.assert_not_called()

    def test_resolution_failure_does_not_hide_other_transitions(self, jc):
        client, _, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [
            transition_metadata("21", "Pending"),
            transition_metadata("191", "Closed", "done"),
            transition_metadata("201", "Pending For Field Validation", "done"),
        ]}
        jira.get_all_resolutions.side_effect = Exception("lookup failed")
        transitions = client.get_transitions("TEST-1")
        assert len(transitions) == 3
        assert transitions[0]["resolution_error"] == ""
        assert transitions[0]["resolution_required"] is False
        assert all("lookup failed" in item["resolution_error"] for item in transitions[1:])
        assert all(item["resolution_required"] for item in transitions[1:])
        jira.get_all_resolutions.assert_called_once()

    def test_other_resolution_lookup_failure_does_not_block_ordinary_transition(self, jc):
        client, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [
            transition_metadata("21", "Pending"),
            transition_metadata("191", "Closed", "done"),
        ]}
        jira.get_all_resolutions.side_effect = Exception("lookup failed")
        client.transition_issue("TEST-1", "21", user_name="alice")
        plugin.transition_issue.assert_called_once_with(
            "TEST-1", "Pending", user_name="alice", resolution="",
        )

    def test_field_validation_with_resolution_submits(self, jc):
        client, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [
            transition_metadata("201", "Pending For Field Validation", "done"),
        ]}
        jira.get_all_resolutions.return_value = [{"id": "10000", "name": "已完成"}]
        client.transition_issue("TEST-1", "201", user_name="alice", resolution="10000")
        plugin.transition_issue.assert_called_once_with(
            "TEST-1", "Pending For Field Validation", user_name="alice", resolution="10000",
        )

    @pytest.mark.parametrize("resolution", ["Unresolved", "99999", 10000, ["10000"]])
    def test_invalid_resolution_never_submits(self, jc, resolution):
        client, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [
            transition_metadata("191", "Closed - No Code Change", "done"),
        ]}
        jira.get_all_resolutions.return_value = [{"id": "10000", "name": "已完成"}]
        with pytest.raises(JiraClientError, match="解决结果"):
            client.transition_issue("TEST-1", "191", resolution=resolution)
        plugin.transition_issue.assert_not_called()

    def test_transition_uses_screen_resolution_options(self, jc):
        client, _, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [transition_metadata(
            "191", "Closed", "done", {"resolution": {
                "allowedValues": [{"id": "10302", "name": "符合预期"}],
            }},
        )]}
        result = client.get_transitions("TEST-1")
        assert result[0]["resolutions"] == [{"id": "10302", "name": "符合预期"}]
        jira.get_all_resolutions.assert_not_called()

    def test_required_resolution_on_other_status_also_blocks(self, jc):
        client, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [transition_metadata(
            fields={"resolution": {"required": True, "allowedValues": []}},
        )]}
        with pytest.raises(JiraClientError, match="必须提供解决结果"):
            client.transition_issue("TEST-1", "11")
        plugin.transition_issue.assert_not_called()

    def test_resolution_lookup_failure_never_submits(self, jc):
        client, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [
            transition_metadata("191", "Closed", "done"),
        ]}
        jira.get_all_resolutions.side_effect = Exception("lookup failed")
        with pytest.raises(JiraClientError, match="lookup failed"):
            client.transition_issue("TEST-1", "191", resolution="10000")
        plugin.transition_issue.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resolution", [None, "10302"])
    async def test_card_uses_shared_resolution_guard(self, jc, resolution):
        from src.handlers import BotHandlers

        client, plugin, jira = jc
        jira.get_issue_transitions_full.return_value = {"transitions": [
            transition_metadata("191", "Closed", "done"),
        ]}
        jira.get_all_resolutions.return_value = [{"id": "10302", "name": "符合预期"}]
        plugin.get_issue.return_value = {"key": "TEST-1", "fields": {"status": {"name": "Open"}}}
        jira.issue_get_comments.return_value = {"comments": []}
        handler = BotHandlers(MagicMock(), MagicMock(), client, MagicMock(), MagicMock(), MagicMock())
        handler._resolve_jira_username = MagicMock(return_value="alice")
        action = {"type": "transition_issue", "issue_key": "TEST-1", "transition_id": "191"}
        if resolution is not None:
            action["resolution"] = resolution
        await handler.on_card_action(action, "ou_operator", "oc_group")
        if resolution is None:
            plugin.transition_issue.assert_not_called()
            assert "必须提供解决结果" in handler._feishu.send_text.call_args.args[1]
        else:
            plugin.transition_issue.assert_called_once_with(
                "TEST-1", "Closed", user_name="alice", resolution="10302",
            )

    # ── atlassian 客户端方法（不走插件） ──

    def test_get_comments(self, jc):
        c, _, jira = jc
        jira.issue_get_comments.return_value = {"comments": [{"id": "1"}]}
        assert len(c.get_comments("TEST-1")) == 1

    def test_find_user_jira_cloud(self, jc):
        """Jira Cloud: find_user 应传 query 参数"""
        c, _, jira = jc
        jira.cloud = True
        jira.user_find_by_user_string.return_value = [{"emailAddress": "t@t.com"}]
        result = c.find_user("t@t.com")
        assert result[0]["emailAddress"] == "t@t.com"
        jira.user_find_by_user_string.assert_called_once_with(query="t@t.com")

    def test_find_user_jira_server(self, jc):
        """Jira Server: find_user 应传 username 参数"""
        c, _, jira = jc
        jira.cloud = False
        jira.user_find_by_user_string.return_value = [{"name": "john"}]
        result = c.find_user("john@test.com")
        assert result[0]["name"] == "john"
        jira.user_find_by_user_string.assert_called_once_with(username="john@test.com")

    def test_find_user_error(self, jc):
        c, _, jira = jc
        jira.user_find_by_user_string.side_effect = Exception("API error")
        with pytest.raises(JiraClientError, match="Failed to find user"):
            c.find_user("test")

    def test_get_field_value(self, jc):
        c, _, jira = jc
        jira.issue_field_value.return_value = "北京"
        assert c.get_issue_field_value("TEST-1", "现场") == "北京"

    def test_get_fields(self, jc):
        c, _, jira = jc
        jira.issue_fields.return_value = {"summary": "t"}
        assert c.get_issue_fields("TEST-1")["summary"] == "t"

    def test_get_changelog(self, jc):
        c, _, jira = jc
        jira.get_issue_changelog.return_value = {"values": [{"id": "1"}]}
        result = c.get_changelog("TEST-1")
        assert isinstance(result, dict)

    def test_get_changelog_with_start(self, jc):
        c, _, jira = jc
        c.get_changelog("TEST-1", start=0, limit=10)
        jira.get_issue_changelog.assert_called_once_with("TEST-1", 0, 10)

    def test_update_issue_description(self, jc):
        client, _, jira = jc
        client.update_issue_description("TEST-1", "描述\n材料：https://cloud/read")
        jira.issue_update.assert_called_once_with(
            "TEST-1", {"description": "描述\n材料：https://cloud/read"},
        )


class TestJiraClientEdgeCases:
    """测试 JiraClient 边界情况"""

    def test_client_not_initialized(self):
        from unittest.mock import MagicMock
        from src.jira_client import JiraClient, JiraClientError
        c = object.__new__(JiraClient)
        c._config = MagicMock(jira_url="https://jira.test.com", jira_token="t",
                              jira_username="", jira_password="", jira_verify_ssl=True)
        c._client = None
        with pytest.raises(JiraClientError, match="not initialized"):
            _ = c.client

    def test_get_changelog_error(self, jc):
        c, _, jira = jc
        jira.get_issue_changelog.side_effect = Exception("No changelog")
        with pytest.raises(JiraClientError):
            c.get_changelog("TEST-1")

    def test_get_field_value_error(self, jc):
        c, _, jira = jc
        jira.issue_field_value.side_effect = Exception("API error")
        with pytest.raises(JiraClientError):
            c.get_issue_field_value("TEST-1", "现场")

    def test_get_comments_error(self, jc):
        c, _, jira = jc
        jira.issue_get_comments.side_effect = Exception("API error")
        with pytest.raises(JiraClientError):
            c.get_comments("TEST-1")

    def test_find_user_error(self, jc):
        c, _, jira = jc
        jira.user_find_by_user_string.side_effect = Exception("Not found")
        with pytest.raises(JiraClientError):
            c.find_user("unknown")

class TestAddAttachment:
    def test_upload_with_token(self, jc):
        c, _, _ = jc
        with patch("requests.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=200, json=lambda: [
                {"filename": "feishu_image_1.jpg", "size": 118332},
            ])
            result = c.add_attachment("SMTAOITS-1", "feishu_image_1.jpg", b"\xff\xd8\xff")
        assert result[0]["filename"] == "feishu_image_1.jpg"
        url = mock_post.call_args.args[0]
        assert url == "https://jira.test.com/rest/api/2/issue/SMTAOITS-1/attachments"
        headers = mock_post.call_args.kwargs["headers"]
        assert headers["X-Atlassian-Token"] == "no-check"
        assert headers["Authorization"] == "Bearer t"
        files = mock_post.call_args.kwargs["files"]
        assert files["file"][0] == "feishu_image_1.jpg"
        assert files["file"][1] == b"\xff\xd8\xff"
        assert mock_post.call_args.kwargs["timeout"] == 300

    def test_upload_with_basic_auth(self, jc):
        c, _, _ = jc
        c._config.jira_token = ""
        c._config.jira_username = "wukangle"
        c._config.jira_password = "pw"
        with patch("requests.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=200, json=lambda: [])
            c.add_attachment("SMTAOITS-1", "a.jpg", b"data")
        auth = mock_post.call_args.kwargs["auth"]
        assert auth == ("wukangle", "pw")
        assert "Authorization" not in mock_post.call_args.kwargs["headers"]

    def test_upload_from_file_path(self, jc, tmp_path):
        c, _, _ = jc
        attachment = tmp_path / "现场日志.zip"
        attachment.write_bytes(b"bounded-content")
        captured = {}

        def consume_file(*args, **kwargs):
            file_object = kwargs["files"]["file"][1]
            captured["content"] = file_object.read()
            captured["file_object"] = file_object
            return MagicMock(status_code=200, json=lambda: [])

        with patch("requests.post") as mock_post:
            mock_post.side_effect = consume_file
            c.add_attachment_file("SMTAOITS-1", "现场日志.zip", str(attachment))
        assert captured["content"] == b"bounded-content"
        assert captured["file_object"].closed is True

    def test_upload_failure(self, jc):
        c, _, _ = jc
        with patch("requests.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=500, text="boom")
            mock_post.return_value.raise_for_status.side_effect = Exception("HTTP 500")
            with pytest.raises(JiraClientError, match="Add attachment a.jpg"):
                c.add_attachment("SMTAOITS-1", "a.jpg", b"data")

    @pytest.mark.parametrize(
        ("status_code", "body"),
        [
            (413, ""),
            (400, "Attachment is too large. Maximum attachment size is 10 MB"),
        ],
    )
    def test_upload_size_rejection_has_specific_error(self, jc, status_code, body):
        client, _, _ = jc
        with patch("requests.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=status_code, text=body)
            with pytest.raises(JiraAttachmentTooLarge, match="超过服务端大小限制"):
                client.add_attachment("SMTAOITS-1", "large.zip", b"data")
