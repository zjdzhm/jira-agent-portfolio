"""测试 Jira Feishu Plugin 客户端模块"""

import pytest
from unittest.mock import patch, MagicMock
import httpx

from src.plugin_client import PluginJiraClient, PluginJiraClientError


@pytest.fixture
def client():
    """PluginJiraClient fixture"""
    config = MagicMock(
        jira_url="https://jira.test.com",
        jira_verify_ssl=True,
        jira_plugin_api_key="test-key",
    )
    return PluginJiraClient(config)


class TestInit:
    def test_init_sets_base_url_and_headers(self):
        config = MagicMock(
            jira_url="https://jira.test.com",
            jira_verify_ssl=True,
            jira_plugin_api_key="my-key",
        )
        c = PluginJiraClient(config)
        assert c._base_url == "https://jira.test.com/rest/jirafeishu/1.0"
        assert c._headers["X-Feishu-Bot-Key"] == "my-key"
        assert c._headers["Content-Type"] == "application/json"


class TestRequest:
    """测试 _request 方法"""

    @pytest.mark.parametrize("status,code,unknown", [
        (400, "REQUIRED_FIELD_MISSING", False), (403, "PERMISSION_DENIED", False),
        (400, "UNKNOWN_ERROR", True), (408, "TIMEOUT", True), (500, "CREATE_FAILED", True),
        (502, "BAD_GATEWAY", True), (200, "CREATE_FAILED", True), (200, "INVALID_FIELD_VALUE", False),
        (500, "REQUIRED_FIELD_MISSING", False), (500, "INVALID_FIELD_VALUE", False),
    ])
    def test_creation_error_preserves_ambiguous_outcome(self, client, status, code, unknown):
        response = httpx.Response(status, json={"success": False, "error": {"code": code, "message": "error"}})
        with patch("src.plugin_client.httpx.request", return_value=response):
            with pytest.raises(PluginJiraClientError) as error:
                client.create_issue("alice", "PROJ", "标题", "Bug")
        assert error.value.outcome_unknown is unknown

    def test_creation_read_timeout_is_not_a_definite_rejection(self, client):
        with patch("src.plugin_client.httpx.request", side_effect=httpx.ReadTimeout("response lost")):
            with pytest.raises(PluginJiraClientError) as error:
                client.create_issue("alice", "PROJ", "标题", "Bug")
        assert error.value.outcome_unknown

    def test_generic_creation_failure_with_required_text_still_needs_review(self, client):
        response = httpx.Response(500, json={"success": False, "error": {
            "code": "CREATE_FAILED", "message": "创建失败: 模块 is required.",
        }})
        with patch("src.plugin_client.httpx.request", return_value=response):
            with pytest.raises(PluginJiraClientError) as error:
                client.create_issue("alice", "PROJ", "标题", "Bug")
        assert error.value.outcome_unknown

    def test_unstructured_http_400_is_not_a_definite_rejection(self, client):
        with patch("src.plugin_client.httpx.request", return_value=httpx.Response(400, text="error")):
            with pytest.raises(PluginJiraClientError) as error:
                client.create_issue("alice", "PROJ", "标题", "Bug")
        assert error.value.outcome_unknown

    def test_post_success(self, client):
        with patch("src.plugin_client.httpx.request") as m:
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"success": True, "data": {"id": "123"}}
            m.return_value = resp
            result = client._request("POST", "/view", {"key": "TEST-1"})
            assert result == {"id": "123"}
            m.assert_called_once()
            call_kwargs = m.call_args[1]
            assert call_kwargs["json"] == {"key": "TEST-1"}

    def test_get_with_params(self, client):
        with patch("src.plugin_client.httpx.request") as m:
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"success": True, "data": []}
            m.return_value = resp
            client._request("GET", "/transitions/TEST-1", params={"userName": "alice"})
            call_kwargs = m.call_args[1]
            assert call_kwargs["params"] == {"userName": "alice"}

    def test_http_error(self, client):
        with patch("src.plugin_client.httpx.request") as m:
            resp = MagicMock()
            resp.status_code = 403
            resp.text = '{"error": "forbidden"}'
            resp.json.return_value = {"success": False, "error": {"code": "FORBIDDEN", "message": "access denied"}}
            m.return_value = resp
            with pytest.raises(PluginJiraClientError, match="403"):
                client._request("POST", "/view", {})

    def test_api_error(self, client):
        with patch("src.plugin_client.httpx.request") as m:
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"success": False, "error": {"code": "USER_NOT_FOUND", "message": "not found"}}
            m.return_value = resp
            with pytest.raises(PluginJiraClientError, match="USER_NOT_FOUND"):
                client._request("POST", "/view", {})

    def test_network_error(self, client):
        with patch("src.plugin_client.httpx.request") as m:
            m.side_effect = httpx.RequestError("connection refused")
            with pytest.raises(httpx.RequestError):
                client._request("GET", "/health")


class TestIssueInfoConversion:
    """测试 _issue_info_to_atlassian"""

    def test_basic_conversion(self, client):
        info = {
            "key": "TEST-1",
            "summary": "Test issue",
            "status": "In Progress",
            "priority": "P1",
            "assignee": "Alice",
            "reporter": "Bob",
            "issueType": "Bug",
            "projectKey": "TEST",
            "projectName": "Test Project",
            "created": "2024-01-01",
            "updated": "2024-01-02",
        }
        result = client._issue_info_to_atlassian(info)
        assert result["key"] == "TEST-1"
        assert result["fields"]["summary"] == "Test issue"
        assert result["fields"]["status"]["name"] == "In Progress"
        assert result["fields"]["priority"]["name"] == "P1"
        assert result["fields"]["assignee"]["displayName"] == "Alice"
        assert result["fields"]["project"]["key"] == "TEST"

    def test_minimal_info(self, client):
        info = {"key": "TEST-1"}
        result = client._issue_info_to_atlassian(info)
        assert result["key"] == "TEST-1"
        assert result["fields"]["status"]["name"] == "未知"
        assert result["fields"]["summary"] == ""


class TestGetIssue:
    def test_get_issue_success(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = {"key": "TEST-1", "summary": "Hello", "status": "Open"}
            result = client.get_issue("TEST-1", user_name="alice")
            assert result["key"] == "TEST-1"
            m.assert_called_once_with("POST", "/view", {
                "userName": "alice", "issueKey": "TEST-1",
            })

    def test_get_issue_without_user(self, client):
        """user_name=None 时 userName 传 None"""
        with patch.object(client, "_request") as m:
            m.return_value = {"key": "TEST-1", "summary": "Hello", "status": "Open"}
            client.get_issue("TEST-1")
            m.assert_called_once_with("POST", "/view", {
                "userName": None, "issueKey": "TEST-1",
            })

    def test_get_issue_api_error(self, client):
        with patch.object(client, "_request") as m:
            m.side_effect = PluginJiraClientError("API error")
            with pytest.raises(PluginJiraClientError):
                client.get_issue("TEST-1")

    def test_get_issue_unexpected_error(self, client):
        with patch.object(client, "_request") as m:
            m.side_effect = ValueError("unexpected")
            with pytest.raises(PluginJiraClientError, match="Failed to get issue"):
                client.get_issue("TEST-1")


class TestJql:
    def test_jql_with_user(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = {
                "issues": [{"key": "TEST-1", "summary": "Hi", "status": "Open"}],
                "total": 1, "start": 0, "maxResults": 50,
            }
            result = client.jql("project = TEST", user_name="bob")
            assert result["total"] == 1
            assert len(result["issues"]) == 1
            m.assert_called_once_with("POST", "/search", {
                "userName": "bob", "jql": "project = TEST",
                "maxResults": 50, "start": 0,
            })

    def test_jql_empty_result(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = {"issues": [], "total": 0}
            result = client.jql("project = NONE", user_name="alice")
            assert result["total"] == 0
            assert result["issues"] == []

    def test_jql_without_user(self, client):
        """user_name=None 时 userName 传 None"""
        with patch.object(client, "_request") as m:
            m.return_value = {"issues": [], "total": 0}
            client.jql("project = TEST")
            m.assert_called_once_with("POST", "/search", {
                "userName": None, "jql": "project = TEST",
                "maxResults": 50, "start": 0,
            })


class TestAddComment:
    def test_add_comment_with_user(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = {"id": "456"}
            result = client.add_comment("TEST-1", "Nice work!", user_name="alice")
            assert result["id"] == "456"
            m.assert_called_once_with("POST", "/comment", {
                "userName": "alice", "issueKey": "TEST-1", "text": "Nice work!",
            })

    def test_add_comment_without_user(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = {}
            client.add_comment("TEST-1", "comment")
            m.assert_called_once_with("POST", "/comment", {
                "userName": None, "issueKey": "TEST-1", "text": "comment",
            })

    def test_add_comment_error(self, client):
        with patch.object(client, "_request") as m:
            m.side_effect = Exception("write failed")
            with pytest.raises(PluginJiraClientError, match="Failed to add comment"):
                client.add_comment("TEST-1", "text")


class TestGetTransitions:
    def test_get_transitions_list_response(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = [
                {"id": 11, "name": "In Progress", "toStatusName": "In Progress"},
                {"id": 21, "name": "Done", "toStatusName": "Done"},
            ]
            result = client.get_transitions("TEST-1", user_name="alice")
            assert len(result) == 2
            assert result[0]["name"] == "In Progress"
            m.assert_called_once_with("GET", "/transitions/TEST-1",
                                       params={"userName": "alice"})

    def test_get_transitions_dict_response(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = {"data": [{"id": 11, "name": "In Progress"}]}
            result = client.get_transitions("TEST-1", user_name="alice")
            assert len(result) == 1

    def test_get_transitions_empty(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = []
            result = client.get_transitions("TEST-1")
            assert result == []

    def test_get_transitions_error(self, client):
        with patch.object(client, "_request") as m:
            m.side_effect = PluginJiraClientError("API error")
            with pytest.raises(PluginJiraClientError):
                client.get_transitions("TEST-1")


class TestTransitionIssue:
    def test_resolution_is_sent_as_top_level_plugin_field(self, client):
        with patch.object(client, "_request") as request:
            client.transition_issue("TEST-1", "Closed", user_name="alice", resolution="10302")
            request.assert_called_once_with("POST", "/transition", {
                "userName": "alice", "issueKey": "TEST-1",
                "transitionName": "Closed", "resolution": "10302",
            })

    def test_transition_by_name(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = None
            result = client.transition_issue("TEST-1", "Done", user_name="alice")
            assert result == {}
            m.assert_called_once_with("POST", "/transition", {
                "userName": "alice", "issueKey": "TEST-1", "transitionName": "Done",
            })

    def test_transition_without_user(self, client):
        with patch.object(client, "_request") as m:
            m.return_value = None
            client.transition_issue("TEST-1", "In Progress")
            m.assert_called_once_with("POST", "/transition", {
                "userName": None, "issueKey": "TEST-1", "transitionName": "In Progress",
            })

    def test_transition_error(self, client):
        with patch.object(client, "_request") as m:
            m.side_effect = Exception("transition failed")
            with pytest.raises(PluginJiraClientError, match="Failed to transition"):
                client.transition_issue("TEST-1", "Done")


class TestCreateIssue:
    @pytest.mark.parametrize("versions", ["v1.6.1", "v1.6.1, v1.6.2", ["v1.6.1", "v1.6.2"]])
    def test_version_names_use_plugin_name_resolver_without_mutating_input(self, client, versions):
        fields = {"versions": versions, "fixVersions": "v1.6.3", "components": "主程序",
                  "customfield_10403": "SI-1020D"}
        original = fields.copy()
        with patch.object(client, "_request", return_value={"key": "SMTAOITS-1"}) as request:
            client.create_issue("alice", "SMTAOITS", "标题", "故障报告", extra_fields=fields)

        assert fields == original
        assert request.call_args.args[2]["extraFields"] == {
            "affectedVersions": versions, "fixVersions": "v1.6.3", "components": "主程序",
            "customfield_10403": "SI-1020D",
        }
        assert request.call_count == 1

    @pytest.mark.parametrize("fields", [
        {"affectedVersions": "v1.6.1"},
        {"versions": "v1.6.1", "affectedVersions": "v1.6.1"},
    ])
    def test_existing_version_alias_is_compatible(self, client, fields):
        with patch.object(client, "_request", return_value={"key": "SMTAOITS-1"}) as request:
            client.create_issue("alice", "SMTAOITS", "标题", "故障报告", extra_fields=fields)

        assert request.call_args.args[2]["extraFields"] == {"affectedVersions": "v1.6.1"}

    def test_conflicting_version_aliases_do_not_send_create_request(self, client):
        with patch.object(client, "_request") as request:
            with pytest.raises(PluginJiraClientError, match="影响版本.*不一致"):
                client.create_issue("alice", "SMTAOITS", "标题", "故障报告", extra_fields={
                    "versions": "v1.6.1", "affectedVersions": "v1.6.2",
                })
        request.assert_not_called()

    def test_minimal_payload(self, client):
        """只传必填字段"""
        with patch.object(client, "_request") as m:
            m.return_value = {"key": "SMTAOITS-6000", "id": "12345"}
            result = client.create_issue(
                "alice", "SMTAOITS", "AOI 检测图像异常", "故障报告",
            )
            assert result["key"] == "SMTAOITS-6000"
            m.assert_called_once_with("POST", "/create", {
                "userName": "alice",
                "projectKey": "SMTAOITS",
                "summary": "AOI 检测图像异常",
                "issuetypeName": "故障报告",
            })

    def test_full_payload(self, client):
        """含描述、优先级、自定义字段（含级联'父级 / 子级'）"""
        with patch.object(client, "_request") as m:
            m.return_value = {"key": "SMTAOITS-6001"}
            client.create_issue(
                "alice", "SMTAOITS", "标题", "外部需求",
                description="详细描述",
                priority_name="P1 - 重大故障/高优",
                extra_fields={
                    "customfield_10403": "SI-1020D",
                    "customfield_10703": "广东省深圳市 / R日上光电",
                },
            )
            m.assert_called_once_with("POST", "/create", {
                "userName": "alice",
                "projectKey": "SMTAOITS",
                "summary": "标题",
                "issuetypeName": "外部需求",
                "description": "详细描述",
                "priorityName": "P1 - 重大故障/高优",
                "extraFields": {
                    "customfield_10403": "SI-1020D",
                    "customfield_10703": "广东省深圳市 / R日上光电",
                },
            })

    def test_empty_optional_fields_omitted(self, client):
        """空字符串/None 的可选字段不进入 payload"""
        with patch.object(client, "_request") as m:
            m.return_value = {"key": "TEST-100"}
            client.create_issue(
                "alice", "TEST", "标题", "Task",
                description="", priority_name="", assignee=None,
                extra_fields=None,
            )
            payload = m.call_args.args[1]
            assert "description" not in payload
            assert "priorityName" not in payload
            assert "assignee" not in payload
            assert "extraFields" not in payload

    def test_assignee_in_payload(self, client):
        """指定经办人时进入 payload"""
        with patch.object(client, "_request") as m:
            m.return_value = {"key": "TEST-101"}
            client.create_issue(
                "alice", "TEST", "标题", "Task",
                assignee="bob",
            )
            m.assert_called_once_with("POST", "/create", {
                "userName": "alice",
                "projectKey": "TEST",
                "summary": "标题",
                "issuetypeName": "Task",
                "assignee": "bob",
            })

    def test_error(self, client):
        with patch.object(client, "_request") as m:
            m.side_effect = PluginJiraClientError("REQUIRED_FIELD_MISSING: 必填字段缺失")
            with pytest.raises(PluginJiraClientError, match="REQUIRED_FIELD_MISSING"):
                client.create_issue("alice", "SMTAOITS", "标题", "故障报告")

    def test_unexpected_error(self, client):
        with patch.object(client, "_request") as m:
            m.side_effect = Exception("boom")
            with pytest.raises(PluginJiraClientError, match="Failed to create issue"):
                client.create_issue("alice", "SMTAOITS", "标题", "故障报告")
