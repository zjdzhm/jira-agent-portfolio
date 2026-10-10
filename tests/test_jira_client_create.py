"""测试 JiraClient 创建事项相关方法（list_projects / get_create_metadata / create_issue）"""

import pytest
from unittest.mock import MagicMock, call, patch

from src.jira_client import JiraClient, JiraClientError


@pytest.fixture
def client():
    """构造不触发真实连接的 JiraClient"""
    config = MagicMock(
        jira_url="https://jira.test.com",
        jira_verify_ssl=True,
        jira_plugin_api_key="test-key",
        jira_token="",
        jira_username="admin",
        jira_password="admin",
    )
    with patch.object(JiraClient, "_connect", return_value=None):
        c = JiraClient(config)
        # 模拟底层 atlassian SDK
        c._client = MagicMock()
        c._plugin = MagicMock()
        return c


class TestListProjects:
    def test_success(self, client):
        client._client.projects.return_value = [
            {"key": "SMTAOITS", "name": "SMTAOITS"},
            {"key": "TEST", "name": "Test Project"},
            {"name": "NoKeyProject"},  # 无 key 的应被过滤
        ]
        result = client.list_projects()
        assert result == [
            {"key": "SMTAOITS", "name": "SMTAOITS"},
            {"key": "TEST", "name": "Test Project"},
        ]

    def test_error(self, client):
        client._client.projects.side_effect = Exception("jira down")
        with pytest.raises(JiraClientError, match="Failed to list projects"):
            client.list_projects()


class TestFlattenAllowedValues:
    def test_plain_options(self, client):
        field = {
            "schema": {"type": "option"},
            "allowedValues": [{"value": "SI-1020"}, {"value": "SI-1020D"}],
        }
        assert client._flatten_allowed_values(field) == ["SI-1020", "SI-1020D"]

    def test_cascading_options(self, client):
        """级联字段展平为 '父级 / 子级'"""
        field = {
            "schema": {"type": "option-with-child"},
            "allowedValues": [
                {
                    "value": "广东省深圳市",
                    "children": [
                        {"value": "R日上光电"},
                        {"value": "L立讯精密"},
                    ],
                },
                {
                    "value": "J江苏省苏州市常熟市",
                    "children": [{"value": "T天银机电"}],
                },
            ],
        }
        result = client._flatten_allowed_values(field)
        assert result == [
            "广东省深圳市 / R日上光电",
            "广东省深圳市 / L立讯精密",
            "J江苏省苏州市常熟市 / T天银机电",
        ]

    def test_cascading_no_children(self, client):
        """父级无子级 → 直接用父级值"""
        field = {
            "schema": {"type": "option-with-child"},
            "allowedValues": [{"value": "无子级项"}],
        }
        assert client._flatten_allowed_values(field) == ["无子级项"]

    def test_string_values(self, client):
        """allowedValues 本身就是字符串列表"""
        field = {"schema": {"type": "option"}, "allowedValues": ["A", "B"]}
        assert client._flatten_allowed_values(field) == ["A", "B"]

    def test_no_allowed_values(self, client):
        """string 类型无 allowedValues → 返回空列表"""
        assert client._flatten_allowed_values({"schema": {"type": "string"}}) == []

    def test_name_fallback(self, client):
        """值为 name 键时取 name"""
        field = {"schema": {"type": "priority"}, "allowedValues": [{"name": "P1 - 重大故障/高优"}]}
        assert client._flatten_allowed_values(field) == ["P1 - 重大故障/高优"]


class TestGetCreateMetadata:
    def _setup_sdk(self, client):
        """构造两个 issue type、多个字段的 SDK 返回"""
        client._client.issue_createmeta_issuetypes.return_value = {
            "values": [
                {"id": "10102", "name": "故障报告"},
                {"id": "10103", "name": "外部需求"},
            ]
        }

        def fieldtypes(project, issue_type_id):
            if issue_type_id == "10102":
                return {"values": [
                    {"fieldId": "summary", "name": "概要", "required": True,
                     "schema": {"type": "string"}},
                    {"fieldId": "project", "name": "项目", "required": True,
                     "schema": {"type": "project"}},
                    {"fieldId": "issuetype", "name": "问题类型", "required": True,
                     "schema": {"type": "issuetype"}},
                    {"fieldId": "priority", "name": "优先级", "required": True,
                     "schema": {"type": "priority"},
                     "allowedValues": [{"name": "P0 - 事故/最高优"}, {"name": "P1 - 重大故障/高优"}]},
                    {"fieldId": "customfield_10403", "name": "设备型号", "required": True,
                     "schema": {"type": "option"},
                     "allowedValues": [{"value": "SI-1020"}, {"value": "SI-1020D"}]},
                    {"fieldId": "customfield_10703", "name": "测试现场", "required": True,
                     "schema": {"type": "option-with-child"},
                     "allowedValues": [
                         {"value": "广东省深圳市", "children": [{"value": "R日上光电"}]},
                     ]},
                    {"fieldId": "customfield_10903", "name": "描述", "required": False,
                     "schema": {"type": "string"}},
                    {"fieldId": "components", "name": "模块", "required": False,
                     "schema": {"type": "array"},
                     "allowedValues": [{"name": "3D成像"}, {"name": "SPC"}]},
                ]}
            return {"values": [
                {"fieldId": "summary", "name": "概要", "required": True,
                 "schema": {"type": "string"}},
                {"fieldId": "description", "name": "描述", "required": True,
                 "schema": {"type": "string"},
                 "hasDefaultValue": True,
                 "defaultValue": "h1. 【需求模板】请按以下结构填写\nh2. 1. 需求提出人\n - 姓名："},
            ]}

        client._client.issue_createmeta_fieldtypes.side_effect = fieldtypes

    def test_success(self, client):
        self._setup_sdk(client)
        result = client.get_create_metadata("SMTAOITS")
        assert result["project_key"] == "SMTAOITS"
        assert len(result["issuetypes"]) == 2
        assert result["issuetypes"][0]["name"] == "故障报告"

        fields = result["issuetypes"][0]["fields"]
        ids = [f["id"] for f in fields]
        # project / issuetype 被过滤
        assert "project" not in ids
        assert "issuetype" not in ids
        assert ids == ["summary", "priority", "customfield_10403", "customfield_10703", "customfield_10903", "components"]

        by_id = {f["id"]: f for f in fields}
        # string 字段无 allowedValues
        assert "allowedValues" not in by_id["summary"]
        # 优先级带 allowedValues
        assert by_id["priority"]["allowedValues"] == ["P0 - 事故/最高优", "P1 - 重大故障/高优"]
        assert by_id["priority"]["required"] is True
        # 级联展平
        assert by_id["customfield_10703"]["allowedValues"] == ["广东省深圳市 / R日上光电"]
        # 类型标注
        assert by_id["customfield_10403"]["type"] == "option"
        # 模块必填性必须遵循 Jira 元数据，不能按字段名强制覆盖。
        assert by_id["components"]["required"] is False
        assert by_id["components"]["allowedValues"] == ["3D成像", "SPC"]

        # 每个 issue type 独立查询字段元数据
        assert client._client.issue_createmeta_fieldtypes.call_count == 2
        client._client.get_project_components.assert_not_called()

    def test_description_default_value_template(self, client):
        """description 字段带默认值（网页预填模板）时透出 defaultValue"""
        self._setup_sdk(client)
        result = client.get_create_metadata("SMTAOITS")
        # 外部需求（10103）的 description 带模板
        ext = {t["name"]: t for t in result["issuetypes"]}["外部需求"]
        desc = {f["id"]: f for f in ext["fields"]}["description"]
        assert desc["defaultValue"] == "h1. 【需求模板】请按以下结构填写\nh2. 1. 需求提出人\n - 姓名："
        # 故障报告（10102）无默认值 → 不出现 defaultValue
        bug = {t["name"]: t for t in result["issuetypes"]}["故障报告"]
        for f in bug["fields"]:
            assert "defaultValue" not in f

    @pytest.mark.parametrize("issuetype_name", ["产品规划", "内部需求", "外部需求", "故障报告"])
    @pytest.mark.parametrize("required", [False, True])
    def test_components_follow_jira_required_flag(self, client, issuetype_name, required):
        """所有事项类型都使用 Jira 返回的模块必填标记。"""
        client._client.issue_createmeta_issuetypes.return_value = {
            "values": [{"id": "10104", "name": issuetype_name}],
        }
        client._client.issue_createmeta_fieldtypes.return_value = {
            "values": [{"fieldId": "components", "name": "模块", "required": required,
                        "schema": {"type": "array"}, "allowedValues": [{"name": "路径规划"}]}],
        }

        result = client.get_create_metadata("INSPREQ")

        components = result["issuetypes"][0]["fields"][0]
        assert components["required"] is required
        assert components["allowedValues"] == ["路径规划"]

    @pytest.mark.parametrize("required", [False, True])
    @pytest.mark.parametrize("default_value", [None, "默认内容"])
    def test_default_value_does_not_determine_required_flag(self, client, required, default_value):
        """默认值为空或有值都不能改变 Jira 的必填标记。"""
        client._client.issue_createmeta_issuetypes.return_value = {
            "values": [{"id": "10104", "name": "产品规划"}],
        }
        client._client.issue_createmeta_fieldtypes.return_value = {
            "values": [{"fieldId": "description", "name": "描述", "required": required,
                        "schema": {"type": "string"}, "hasDefaultValue": True,
                        "defaultValue": default_value}],
        }

        result = client.get_create_metadata("INSPREQ")

        assert result["issuetypes"][0]["fields"][0]["required"] is required

    @pytest.mark.parametrize("required_metadata", [{}, {"required": None}, {"required": False}],
                             ids=["missing", "null", "optional"])
    def test_empty_required_flag_keeps_field_as_optional(self, client, required_metadata):
        """未标记必填的空字段仍应保留，供用户按需填写。"""
        client._client.issue_createmeta_issuetypes.return_value = {
            "values": [{"id": "10104", "name": "产品规划"}],
        }
        client._client.issue_createmeta_fieldtypes.return_value = {
            "values": [{"fieldId": "components", "name": "模块", **required_metadata,
                        "schema": {"type": "array"}, "defaultValue": None, "allowedValues": []}],
        }
        client._client.get_project_components.return_value = []

        result = client.get_create_metadata("INSPREQ")

        assert result["issuetypes"][0]["fields"] == [
            {"id": "components", "name": "模块", "required": False,
             "type": "array", "allowedValues": []},
        ]

    def test_no_issuetypes(self, client):
        client._client.issue_createmeta_issuetypes.return_value = {"values": []}
        result = client.get_create_metadata("EMPTY")
        assert result["issuetypes"] == []
        client._client.get_project_components.assert_not_called()

    def test_error(self, client):
        client._client.issue_createmeta_issuetypes.side_effect = Exception("jira down")
        with pytest.raises(JiraClientError, match="Failed to get create metadata"):
            client.get_create_metadata("SMTAOITS")


class TestCreateMetadataCompleteness:
    def test_reads_all_issue_type_pages(self, client):
        client._client.issue_createmeta_issuetypes.side_effect = [
            {"start": 0, "last": False, "total": 2,
             "values": [{"id": "10102", "name": "故障报告"}]},
            {"start": 1, "last": True, "total": 2,
             "values": [{"id": "10103", "name": "外部需求"}]},
        ]
        client._client.issue_createmeta_fieldtypes.return_value = {"values": []}

        result = client.get_create_metadata("SMTAOITS")

        assert [item["name"] for item in result["issuetypes"]] == ["故障报告", "外部需求"]
        assert client._client.issue_createmeta_issuetypes.call_args_list == [
            call(project="SMTAOITS"), call(project="SMTAOITS", start=1),
        ]
        assert client._client.issue_createmeta_fieldtypes.call_args_list == [
            call(project="SMTAOITS", issue_type_id="10102"),
            call(project="SMTAOITS", issue_type_id="10103"),
        ]
        client._client.get_project_components.assert_not_called()

    @pytest.mark.parametrize("page_headers", [
        [{"start": 0, "last": False}, {"start": 1, "last": True}],
        [{"start": 0, "total": 2}, {"start": 1, "total": 2}],
    ], ids=["last", "total"])
    def test_reads_components_from_later_field_page(self, client, page_headers):
        client._client.issue_createmeta_issuetypes.return_value = {
            "values": [{"id": "10102", "name": "故障报告"}],
        }
        client._client.issue_createmeta_fieldtypes.side_effect = [
            {**page_headers[0], "values": [{"fieldId": "summary", "required": True}]},
            {**page_headers[1], "values": [{"fieldId": "components", "required": True,
                "allowedValues": [{"id": "10001", "name": "复判站软件"}]}]},
        ]

        result = client.get_create_metadata("SMTAOITS")

        fields = result["issuetypes"][0]["fields"]
        assert [field["id"] for field in fields] == ["summary", "components"]
        assert fields[1]["allowedValues"] == ["复判站软件"]
        assert fields[1]["required"] is True
        assert client._client.issue_createmeta_fieldtypes.call_args_list == [
            call(project="SMTAOITS", issue_type_id="10102"),
            call(project="SMTAOITS", issue_type_id="10102", start=1),
        ]
        client._client.get_project_components.assert_not_called()

    @pytest.mark.parametrize("second_page", [
        {"start": 0, "last": False, "values": [{"fieldId": "summary"}]},
        {"start": 1, "last": False, "values": []},
        {"values": "invalid"},
        {"values": ["invalid"]},
        {"total": "2", "values": []},
        RuntimeError("Jira timeout"),
    ], ids=["repeated", "empty", "bad_values", "bad_field", "bad_total", "timeout"])
    def test_incomplete_metadata_is_not_returned_as_success(self, client, second_page):
        client._client.issue_createmeta_issuetypes.return_value = {
            "values": [{"id": "10102", "name": "故障报告"}],
        }
        client._client.issue_createmeta_fieldtypes.side_effect = [
            {"start": 0, "last": False, "values": [{"fieldId": "summary"}]},
            second_page,
        ]

        with pytest.raises(JiraClientError, match="Failed to get create metadata"):
            client.get_create_metadata("SMTAOITS")

        assert client._client.issue_createmeta_fieldtypes.call_count == 2
        client._client.get_project_components.assert_not_called()

    def test_nonterminating_pagination_has_a_bound(self, client, monkeypatch):
        monkeypatch.setattr("src.jira_client._CREATE_METADATA_MAX_PAGES", 2)
        client._client.issue_createmeta_issuetypes.return_value = {
            "last": False, "values": [{"id": "10102", "name": "故障报告"}],
        }

        with pytest.raises(JiraClientError, match="分页超出上限"):
            client.get_create_metadata("SMTAOITS")

        assert client._client.issue_createmeta_issuetypes.call_count == 2
        client._client.issue_createmeta_fieldtypes.assert_not_called()

    @pytest.mark.parametrize("allowed_metadata", [{}, {"allowedValues": []}])
    @pytest.mark.parametrize("required", [True, False])
    def test_missing_options_are_filled_once_without_changing_required(
        self, client, allowed_metadata, required,
    ):
        client._client.issue_createmeta_issuetypes.return_value = {"values": [
            {"id": "10102", "name": "故障报告"}, {"id": "10103", "name": "外部需求"},
        ]}
        field = {"fieldId": "components", "required": required, **allowed_metadata}
        client._client.issue_createmeta_fieldtypes.return_value = {"values": [field]}
        client._client.get_project_components.return_value = [
            {"id": "10001", "name": "复判站软件"}, {"id": "10002", "name": "3D成像"},
        ]

        result = client.get_create_metadata("SMTAOITS")

        for issue_type in result["issuetypes"]:
            component = issue_type["fields"][0]
            assert component["allowedValues"] == ["复判站软件", "3D成像"]
            assert component["required"] is required
            assert "allowedValuesError" not in component
        assert field == {"fieldId": "components", "required": required, **allowed_metadata}
        client._client.get_project_components.assert_called_once_with("SMTAOITS")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("component_response", [
        RuntimeError("403 Forbidden"), {"error": "not a list"}, [{"id": "10001"}],
    ], ids=["permission", "bad_response", "missing_name"])
    async def test_failed_component_lookup_reaches_model_without_hiding_other_fields(
        self, client, component_response,
    ):
        from src.agent.tools.jira_tools import registry

        client._client.issue_createmeta_issuetypes.return_value = {"values": [
            {"id": "10102", "name": "故障报告"}, {"id": "10103", "name": "外部需求"},
        ]}
        client._client.issue_createmeta_fieldtypes.side_effect = [
            {"values": [{"fieldId": "components", "required": True}]},
            {"values": [{"fieldId": "components", "allowedValues": [{"name": "3D成像"}]}]},
        ]
        client._client.get_project_components.side_effect = [component_response]

        result = await registry.execute("get_create_metadata", {"project_key": "SMTAOITS"},
                                        {"jira_client": client})

        types = result["result"]["issuetypes"]
        unavailable = types[0]["fields"][0]
        assert unavailable["required"] is True
        assert "allowedValues" not in unavailable
        assert "未获取到项目模块选项" in unavailable["allowedValuesError"]
        assert types[1]["fields"][0]["allowedValues"] == ["3D成像"]
        assert "allowedValuesError" not in types[1]["fields"][0]
        client._client.get_project_components.assert_called_once_with("SMTAOITS")


class TestCreateIssue:
    def test_metadata_version_name_reaches_plugin_name_resolver(self, client):
        from src.plugin_client import PluginJiraClient

        client._client.issue_createmeta_issuetypes.return_value = {
            "values": [{"id": "10102", "name": "故障报告"}],
        }
        client._client.issue_createmeta_fieldtypes.return_value = {"values": [{
            "fieldId": "versions", "name": "影响版本", "required": True,
            "schema": {"type": "array", "items": "version"},
            "allowedValues": [{"id": "12345", "name": "v1.6.1"}],
        }]}
        metadata = client.get_create_metadata("SMTAOITS")
        version_field = metadata["issuetypes"][0]["fields"][0]
        client._plugin = PluginJiraClient(client._config)
        with patch.object(client._plugin, "_request", return_value={"key": "SMTAOITS-1"}) as request:
            result = client.create_issue("alice", "SMTAOITS", "标题", "故障报告", extra_fields={
                version_field["id"]: version_field["allowedValues"][0],
            })

        assert result["key"] == "SMTAOITS-1"
        assert request.call_args.args[2]["extraFields"] == {"affectedVersions": "v1.6.1"}
        request.assert_called_once()

    def test_delegates_to_plugin(self, client):
        """create_issue 委托给插件并透传 user_name"""
        client._plugin.create_issue.return_value = {"key": "SMTAOITS-6000", "id": "123"}
        result = client.create_issue(
            "alice", "SMTAOITS", "标题", "故障报告",
            description="描述", priority_name="P1 - 重大故障/高优",
            assignee="bob", extra_fields={"customfield_10403": "SI-1020D"},
        )
        assert result["key"] == "SMTAOITS-6000"
        client._plugin.create_issue.assert_called_once_with(
            "alice", "SMTAOITS", "标题", "故障报告",
            description="描述", priority_name="P1 - 重大故障/高优",
            assignee="bob", extra_fields={"customfield_10403": "SI-1020D"},
        )

    def test_assignee_empty_not_passed(self, client):
        """assignee 为空时不传给插件（Plugin 不设置经办人）"""
        client._plugin.create_issue.return_value = {"key": "SMTAOITS-6001"}
        client.create_issue(
            "alice", "SMTAOITS", "标题", "故障报告",
            description="", priority_name="", assignee=None,
            extra_fields=None,
        )
        client._plugin.create_issue.assert_called_once_with(
            "alice", "SMTAOITS", "标题", "故障报告",
            description="", priority_name="", assignee=None,
            extra_fields=None,
        )
