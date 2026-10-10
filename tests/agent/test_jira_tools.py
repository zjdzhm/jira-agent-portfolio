"""测试 Jira 工具函数"""

import json
from unittest.mock import MagicMock

import pytest

from src.agent.tools import jira_tools as tools
from src.config import BotConfig
from src.feishu_client import FeishuResourceTooLarge
from src.jira_client import JiraAttachmentTooLarge
from src.plugin_client import PluginJiraClientError
from tests.agent.test_create_flow import _manager
from tests.agent.helpers import create_metadata


def make_jira():
    """构造带标准返回值的 mock JiraClient"""
    j = MagicMock()
    j.get_create_metadata = MagicMock(wraps=create_metadata)
    j.find_user.side_effect = lambda query: [{"name": query, "displayName": query, "active": True}]
    j.is_assignable_user.return_value = True
    j.jql.return_value = {
        "issues": [
            {
                "key": "PROJ-1",
                "fields": {
                    "summary": "登录失败",
                    "status": {"name": "进行中"},
                    "priority": {"name": "高"},
                    "assignee": {"displayName": "张三"},
                },
            }
        ],
        "total": 1,
    }
    j.get_my_issues.return_value = {
        **j.jql.return_value, "view": "unresolved", "jira_url": "https://jira.test.com",
        "jql_url": "https://jira.test.com/issues/?jql=unresolved",
        "unresolved_url": "https://jira.test.com/issues/?jql=unresolved",
        "resolved_url": "https://jira.test.com/issues/?jql=resolved",
    }
    # get_issue_fields 返回的就是 fields 字典本身（无外层 envelope）
    j.get_issue_fields.return_value = {
        "summary": "登录失败",
        "status": {"name": "进行中"},
        "priority": {"name": "高"},
        "assignee": {"displayName": "张三"},
        "reporter": {"displayName": "李四"},
        "description": "详细描述",
        "comment": {
            "comments": [
                {"author": {"displayName": "王五"}, "body": "已修复"},
            ]
        },
    }
    j.get_comments.return_value = [
        {"author": {"displayName": "王五"}, "created": "2026-08-01", "body": "已修复"},
    ]
    j.get_transitions.return_value = [
        {"id": "11", "name": "重新打开", "to": "待处理"},
        {"id": "21", "name": "开始处理", "to": "进行中"},
    ]
    return j


def ctx(jira, user_name="wukangle"):
    return {
        "jira_client": jira,
        "user_name": user_name,
        "open_id": "ou_1",
        "chat_id": "oc_1",
        "create_flow_manager": _manager(),
    }


@pytest.mark.asyncio
class TestSearchIssues:
    async def test_keyword_converted_to_jql(self):
        jira = make_jira()
        result = await tools.search_issues("登录", limit=5, **ctx(jira))
        assert result["total"] == 1
        assert result["issues"][0]["key"] == "PROJ-1"
        # 非 JQL → 转 summary 模糊搜索
        call_kwargs = jira.jql.call_args
        assert call_kwargs.args[0] == 'summary ~ "登录" ORDER BY updated DESC'
        assert call_kwargs.kwargs["limit"] == 5
        assert call_kwargs.kwargs["user_name"] == "wukangle"

    async def test_jql_passthrough(self):
        jira = make_jira()
        await tools.search_issues("project = PROJ AND assignee = currentUser()", **ctx(jira))
        query = jira.jql.call_args.args[0]
        assert query == "project = PROJ AND assignee = currentUser()"

    async def test_limit_capped(self):
        jira = make_jira()
        await tools.search_issues("x", limit=999, **ctx(jira))
        assert jira.jql.call_args.kwargs["limit"] == 50

    async def test_error(self):
        jira = make_jira()
        jira.jql.side_effect = Exception("jira down")
        result = await tools.search_issues("x", **ctx(jira))
        assert "error" in result


@pytest.mark.asyncio
class TestGetIssue:
    async def test_success(self):
        jira = make_jira()
        result = await tools.get_issue("PROJ-1", **ctx(jira))
        assert result["key"] == "PROJ-1"
        assert result["summary"] == "登录失败"
        assert result["status"] == "进行中"
        assert len(result["comments"]) == 1
        assert result["comments"][0]["author"] == "王五"
        # 用标准 REST（get_issue_fields），不用插件 get_issue
        jira.get_issue_fields.assert_called_once()
        assert not jira.get_issue.called

    async def test_error(self):
        jira = make_jira()
        jira.get_issue_fields.side_effect = Exception("nope")
        result = await tools.get_issue("PROJ-1", **ctx(jira))
        assert "error" in result


@pytest.mark.asyncio
class TestGetIssueStatus:
    async def test_success(self):
        jira = make_jira()
        result = await tools.get_issue_status("PROJ-1", **ctx(jira))
        assert result["status"] == "进行中"

    async def test_error(self):
        jira = make_jira()
        jira.get_issue_fields.side_effect = Exception("nope")
        result = await tools.get_issue_status("PROJ-1", **ctx(jira))
        assert "error" in result


@pytest.mark.asyncio
class TestGetMyIssues:
    async def test_success(self):
        jira = make_jira()
        result = await tools.get_my_issues(**ctx(jira))
        assert result["total"] == 1
        jira.get_my_issues.assert_called_once_with(
            user_name="wukangle", limit=20, view="unresolved", project_keys="",
        )
        assert result["issues"][0]["url"] == "https://jira.test.com/browse/PROJ-1"
        assert result["card_sent"] is False

    async def test_resolved_view_sends_card_with_bound_project_scope(self):
        jira, feishu, sites = make_jira(), MagicMock(), MagicMock()
        jira.get_my_issues.return_value["view"] = "resolved"
        sites.get_site_by_chat.return_value = {"jira_project_keys": "PROJ", "name": "测试现场"}
        result = await tools.get_my_issues(
            view="resolved", **ctx(jira), feishu_client=feishu, site_config=sites,
        )
        jira.get_my_issues.assert_called_once_with(
            user_name="wukangle", limit=20, view="resolved", project_keys="PROJ",
        )
        assert result["card_sent"] is True
        assert feishu.send_card.call_args.args[0] == "oc_1"
        assert feishu.send_card.call_args.kwargs == {"receive_id_type": "chat_id"}
        assert "我的事项 · 已解决" in json.dumps(feishu.send_card.call_args.args[1], ensure_ascii=False)

    async def test_card_failure_preserves_query_results(self):
        jira, feishu = make_jira(), MagicMock()
        feishu.send_card.side_effect = RuntimeError("send failed")
        result = await tools.get_my_issues(**ctx(jira), feishu_client=feishu)
        assert result["total"] == 1
        assert result["issues"][0]["key"] == "PROJ-1"
        assert result["card_sent"] is False
        assert "card_error" in result

    async def test_query_failure_does_not_send_success_card(self):
        jira, feishu = make_jira(), MagicMock()
        jira.get_my_issues.side_effect = RuntimeError("query failed")
        result = await tools.get_my_issues(**ctx(jira), feishu_client=feishu)
        assert "error" in result
        feishu.send_card.assert_not_called()

    async def test_no_username(self):
        result = await tools.get_my_issues(**ctx(make_jira(), user_name=None))
        assert "error" in result


@pytest.mark.asyncio
class TestGetIssueComments:
    async def test_success(self):
        jira = make_jira()
        result = await tools.get_issue_comments("PROJ-1", **ctx(jira))
        assert result["total"] == 1
        assert result["comments"][0]["body"] == "已修复"

    async def test_error(self):
        jira = make_jira()
        jira.get_comments.side_effect = Exception("nope")
        result = await tools.get_issue_comments("PROJ-1", **ctx(jira))
        assert "error" in result


@pytest.mark.asyncio
class TestAddComment:
    async def test_success(self):
        jira = make_jira()
        result = await tools.add_comment("PROJ-1", "请补充细节", **ctx(jira))
        assert "已向 PROJ-1 添加评论" in result["result"]
        jira.add_comment.assert_called_once_with("PROJ-1", "请补充细节", user_name="wukangle")

    async def test_no_username(self):
        result = await tools.add_comment("PROJ-1", "hi", **ctx(make_jira(), user_name=None))
        assert "error" in result

    async def test_error(self):
        jira = make_jira()
        jira.add_comment.side_effect = Exception("nope")
        result = await tools.add_comment("PROJ-1", "hi", **ctx(jira))
        assert "error" in result


@pytest.mark.asyncio
class TestGetTransitions:
    async def test_resolution_options_reach_model(self):
        jira = make_jira()
        jira.get_transitions.return_value = [{
            "id": "191", "name": "Closed", "to": "Closed",
            "resolution_required": True,
            "resolution_error": "",
            "resolutions": [{"id": "10302", "name": "符合预期"}],
        }]
        result = await tools.get_transitions("PROJ-1", **ctx(jira))
        assert result["transitions"][0] == jira.get_transitions.return_value[0]

    async def test_resolution_lookup_error_is_exposed_without_hiding_transitions(self):
        jira = make_jira()
        jira.get_transitions.return_value.append({
            "id": "191", "name": "Closed", "to": "Closed",
            "resolution_required": True, "resolutions": [],
            "resolution_error": "解决结果选项查询失败",
        })
        result = await tools.get_transitions("PROJ-1", **ctx(jira))
        assert len(result["transitions"]) == 3
        assert result["transitions"][0]["resolution_error"] == ""
        assert result["transitions"][2]["resolution_error"] == "解决结果选项查询失败"

    async def test_success(self):
        jira = make_jira()
        result = await tools.get_transitions("PROJ-1", **ctx(jira))
        assert len(result["transitions"]) == 2
        assert result["transitions"][0]["name"] == "重新打开"

    async def test_error(self):
        jira = make_jira()
        jira.get_transitions.side_effect = Exception("nope")
        result = await tools.get_transitions("PROJ-1", **ctx(jira))
        assert "error" in result


@pytest.mark.asyncio
class TestTransitionIssue:
    async def test_success(self):
        jira = make_jira()
        result = await tools.transition_issue("PROJ-1", "开始处理", **ctx(jira))
        assert "已流转" in result["result"]
        # 按名称匹配到 id=21 再执行
        jira.transition_issue.assert_called_once_with(
            "PROJ-1", "21", user_name="wukangle", resolution="",
        )

    async def test_resolution_is_forwarded(self):
        jira = make_jira()
        await tools.transition_issue("PROJ-1", "开始处理", resolution="10302", **ctx(jira))
        jira.transition_issue.assert_called_once_with(
            "PROJ-1", "21", user_name="wukangle", resolution="10302",
        )

    async def test_unknown_transition(self):
        jira = make_jira()
        result = await tools.transition_issue("PROJ-1", "不存在", **ctx(jira))
        assert "error" in result
        assert "当前可用流转" in result["error"]
        jira.transition_issue.assert_not_called()

    async def test_no_username(self):
        result = await tools.transition_issue("PROJ-1", "开始处理", **ctx(make_jira(), user_name=None))
        assert "error" in result

    async def test_error(self):
        jira = make_jira()
        jira.transition_issue.side_effect = Exception("nope")
        result = await tools.transition_issue("PROJ-1", "开始处理", **ctx(jira))
        assert "error" in result


@pytest.mark.asyncio
class TestListProjects:
    async def test_success(self):
        jira = make_jira()
        jira.list_projects.return_value = [
            {"key": "SMTAOITS", "name": "SMTAOITS"},
            {"key": "TEST", "name": "Test Project"},
        ]
        result = await tools.list_projects(**ctx(jira))
        assert len(result["projects"]) == 2
        assert result["projects"][0]["key"] == "SMTAOITS"

    async def test_error(self):
        jira = make_jira()
        jira.list_projects.side_effect = Exception("nope")
        result = await tools.list_projects(**ctx(jira))
        assert "error" in result


@pytest.mark.asyncio
class TestGetCreateMetadata:
    @pytest.mark.parametrize("project_key", ["SMTAOITS", "INSPREQ"])
    async def test_history_link_does_not_override_requested_project(self, project_key):
        jira = make_jira()
        jira.get_create_metadata.return_value = {"project_key": project_key, "issuetypes": []}
        result = await tools.get_create_metadata(
            project_key, **{**ctx(jira), "document_urls": ["https://example.feishu.cn/docx/doccn1234567890"]},
        )
        jira.get_create_metadata.assert_called_once_with(project_key)
        assert result["project_key"] == project_key

    async def test_success(self):
        jira = make_jira()
        jira.get_create_metadata.return_value = {
            "project_key": "SMTAOITS",
            "issuetypes": [{"id": "10102", "name": "故障报告", "fields": []}],
        }
        result = await tools.get_create_metadata("SMTAOITS", **ctx(jira))
        assert result["project_key"] == "SMTAOITS"
        assert result["issuetypes"][0]["name"] == "故障报告"
        jira.get_create_metadata.assert_called_once_with("SMTAOITS")

    async def test_error(self):
        jira = make_jira()
        jira.get_create_metadata.side_effect = Exception("nope")
        result = await tools.get_create_metadata("SMTAOITS", **ctx(jira))
        assert "error" in result

    def _site_config(self, bound_site=None):
        """构造 mock SiteConfig：bound_site 为站点 dict 或 None"""
        sc = MagicMock()
        sc.get_site_by_chat.return_value = bound_site
        return sc

    async def test_recommended_site_from_binding(self):
        """当前群在 Redis 站点配置中绑定了现场 → meta 附加 recommended_site"""
        jira = make_jira()
        jira.get_create_metadata.return_value = {
            "project_key": "SMTAOITS",
            "issuetypes": [],
        }
        sc = self._site_config(
            {"name": "北京", "jira_field_value": "B北京市 / S识渊群助手工具"}
        )
        result = await tools.get_create_metadata(
            "SMTAOITS", **{**ctx(jira), "chat_id": "oc_123", "site_config": sc},
        )
        assert result["recommended_site"] == "B北京市 / S识渊群助手工具"
        sc.get_site_by_chat.assert_called_once_with("oc_123")

    async def test_no_recommended_site_unbound_chat(self):
        """当前群未绑定站点 → 无 recommended_site"""
        jira = make_jira()
        jira.get_create_metadata.return_value = {
            "project_key": "SMTAOITS",
            "issuetypes": [],
        }
        sc = self._site_config(None)
        result = await tools.get_create_metadata(
            "SMTAOITS", **{**ctx(jira), "chat_id": "oc_other", "site_config": sc},
        )
        assert "recommended_site" not in result

    async def test_no_recommended_site_without_site_config(self):
        """context 无 site_config/chat_id → 不报错、无 recommended_site"""
        jira = make_jira()
        jira.get_create_metadata.return_value = {
            "project_key": "SMTAOITS",
            "issuetypes": [],
        }
        result = await tools.get_create_metadata("SMTAOITS", **ctx(jira))
        assert "recommended_site" not in result
        assert result["project_key"] == "SMTAOITS"

    async def test_site_config_error_does_not_break(self):
        """站点查询异常 → 不阻断元数据返回，仅无推荐"""
        jira = make_jira()
        jira.get_create_metadata.return_value = {
            "project_key": "SMTAOITS",
            "issuetypes": [],
        }
        sc = MagicMock()
        sc.get_site_by_chat.side_effect = Exception("redis down")
        result = await tools.get_create_metadata(
            "SMTAOITS", **{**ctx(jira), "chat_id": "oc_123", "site_config": sc},
        )
        assert "recommended_site" not in result
        assert result["project_key"] == "SMTAOITS"


@pytest.fixture
def creation_card_context():
    """模拟实际建单结果与当前会话，绑定群故意设为其他群。"""
    jira = make_jira()
    jira.create_issue.return_value = {"key": "PROJ-43"}
    jira.get_issue.return_value = {
        "key": "PROJ-43", "fields": {
            "summary": "实际工单标题", "status": {"name": "待处理"},
            "priority": {"name": "High"}, "assignee": {"displayName": "当前用户"},
        },
    }
    site_config = MagicMock()
    site_config.get_site_by_chat.return_value = {"name": "测试现场", "feishu_chat_ids": ["oc_other"]}
    return {
        **ctx(jira), "feishu_client": MagicMock(), "site_config": site_config,
        "config": BotConfig(jira_url="https://jira.example.com/jira/"),
    }


async def _create_with_candidates(*args, attachments, **context):
    """上传回归用例先保存原始附件，再通过真实引用解析路径建单。"""
    manager = _manager()
    manifest = manager.save_attachment_candidates(context["open_id"], context["chat_id"], attachments)
    return await tools.create_issue(
        *args, attachments=[{"ref": item["ref"]} for item in manifest],
        **{**context, "create_flow_manager": manager},
    )


@pytest.mark.asyncio
class TestCreateIssue:
    @pytest.mark.parametrize("chat_id", ["oc_group", "oc_private"])
    async def test_creation_sends_existing_detail_card_to_current_chat(self, creation_card_context, chat_id):
        context = {**creation_card_context, "chat_id": chat_id}
        result = await tools.create_issue("PROJ", "预览标题", "任务", **context)

        assert result["key"] == "PROJ-43"
        context["jira_client"].get_issue.assert_called_once_with("PROJ-43", user_name="wukangle")
        context["site_config"].get_site_by_chat.assert_called_once_with(chat_id)
        context["feishu_client"].send_card.assert_called_once()
        destination, card = context["feishu_client"].send_card.call_args.args
        assert destination == chat_id
        rendered = json.dumps(card, ensure_ascii=False)
        for expected in (
            "PROJ-43", "实际工单标题", "待处理", "当前用户", "测试现场", "P1",
            "https://jira.example.com/jira/browse/PROJ-43", "在 Jira 中打开", "变更状态",
        ):
            assert expected in rendered
        assert "预览标题" not in rendered
        context["jira_client"].create_issue.assert_called_once()

    @pytest.mark.parametrize("client_name, method_name", [
        ("jira_client", "get_issue"), ("feishu_client", "send_card"),
    ])
    async def test_card_failure_preserves_creation_success(self, creation_card_context, client_name, method_name, caplog):
        context = creation_card_context
        getattr(context[client_name], method_name).side_effect = RuntimeError("private response details")

        result = await tools.create_issue("PROJ", "标题", "任务", **context)

        assert result["key"] == "PROJ-43" and "error" not in result
        assert "工单卡片发送失败，请使用编号 PROJ-43 查询，不要重复创建" in result["result"]
        assert "private response details" not in result["result"]
        context["jira_client"].create_issue.assert_called_once()
        assert "PROJ-43" in caplog.text
        assert "private response details" not in caplog.text

    @pytest.mark.parametrize("model_url", [
        "https://example.feishu.cn/docx/doccn1234567890",
        "https://example.feishu.cn/docx/doccn1234567891",
        "",
    ], ids=["original", "model_typo", "omitted"])
    async def test_prd_created_with_source_and_backlink_uses_real_key(self, model_url):
        url = "https://example.feishu.cn/docx/doccn1234567890"
        jira, feishu, manager = make_jira(), MagicMock(), MagicMock()
        manager.resolve_attachment_refs.return_value = []
        jira.create_issue.return_value = {"key": "INSPREQ-43"}
        feishu.get_document_info.return_value = {"url": url, "document_id": "doccn1234567890"}
        context = {**ctx(jira), "feishu_client": feishu, "document_urls": [url], "create_flow_manager": manager}

        def write_back(*args):
            manager.complete.assert_called_once_with("ou_1", "oc_1", issue_key="INSPREQ-43")
            return "block-link"

        feishu.write_document_issue_link.side_effect = write_back
        result = await tools.create_issue("INSPREQ", "PRD 标题", "产品规划", description="需求描述", prd_url=model_url, **context)
        assert jira.create_issue.call_args.args[1] == "INSPREQ"
        assert jira.create_issue.call_args.kwargs["description"] == "需求描述\n\n原 PRD：" + url
        assert jira.create_issue.call_args.args[0] == context["user_name"]
        feishu.write_document_issue_link.assert_called_once_with(url, "doccn1234567890", "INSPREQ-43")
        assert result["key"] == "INSPREQ-43" and result["prd_written"]
        assert "已在 INSPREQ 创建" in result["result"]

    async def test_prd_description_corrects_model_copied_source_link(self):
        url = "https://example.feishu.cn/docx/doccn1234567890"
        wrong_url = "https://example.feishu.cn/docx/doccn1234567891"
        jira, feishu = make_jira(), MagicMock()
        jira.create_issue.return_value = {"key": "INSPREQ-44"}
        feishu.get_document_info.return_value = {"url": url, "document_id": "doccn1234567890"}
        result = await tools.create_issue(
            "INSPREQ", "PRD 标题", "产品规划", prd_url=wrong_url,
            description="优化路径规划，减少拍摄时间。\n\n原 PRD：" + wrong_url,
            **{**ctx(jira), "feishu_client": feishu, "document_urls": [url]},
        )
        assert jira.create_issue.call_args.kwargs["description"] == "优化路径规划，减少拍摄时间。\n\n原 PRD：" + url
        assert result["key"] == "INSPREQ-44"

    @pytest.mark.parametrize("model_url", ["", "https://example.feishu.cn/docx/otherdoc1234567890"])
    async def test_multiple_prd_links_require_an_exact_source(self, model_url):
        jira, feishu = make_jira(), MagicMock()
        result = await tools.create_issue(
            "INSPREQ", "需求", "产品规划", prd_url=model_url,
            **{**ctx(jira), "feishu_client": feishu, "document_urls": [
                "https://example.feishu.cn/docx/doccn1234567890",
                "https://example.feishu.cn/docx/doccn1234567891",
            ]},
        )
        assert "error" in result
        jira.create_issue.assert_not_called()
        feishu.get_document_info.assert_not_called()

    async def test_multiple_prd_links_use_the_selected_original(self):
        urls = ["https://example.feishu.cn/docx/doccn1234567890", "https://example.feishu.cn/docx/doccn1234567891"]
        jira, feishu = make_jira(), MagicMock()
        jira.create_issue.return_value = {"key": "INSPREQ-45"}
        feishu.get_document_info.return_value = {"url": urls[1], "document_id": "doccn1234567891"}
        await tools.create_issue("INSPREQ", "需求", "产品规划", prd_url=urls[1],
                                 **{**ctx(jira), "feishu_client": feishu, "document_urls": urls})
        feishu.get_document_info.assert_called_once_with(urls[1])
        feishu.write_document_issue_link.assert_called_once_with(urls[1], "doccn1234567891", "INSPREQ-45")

    @pytest.mark.parametrize("history_link_count", [0, 1, 2])
    @pytest.mark.parametrize("model_url", ["", "https://example.feishu.cn/docx/doccn1234567890"])
    @pytest.mark.parametrize("project_key", ["SMTAOITS", "CUSTOM"])
    async def test_normal_creation_does_not_switch_to_prd_project(self, history_link_count, model_url, project_key):
        jira, feishu = make_jira(), MagicMock()
        jira.create_issue.return_value = {"key": f"{project_key}-1"}
        urls = [f"https://example.feishu.cn/docx/doccn123456789{index}" for index in range(history_link_count)]
        result = await tools.create_issue(
            project_key, "普通标题", "外部需求", description="普通需求", prd_url=model_url,
            **{**ctx(jira), "feishu_client": feishu, "document_urls": urls},
        )
        if model_url:
            assert "INSPREQ" in result["error"]
            jira.create_issue.assert_not_called()
        else:
            assert jira.create_issue.call_args.args[1] == project_key
            assert jira.create_issue.call_args.kwargs["description"] == "普通需求"
            assert result["key"] == f"{project_key}-1" and "prd_url" not in result
        feishu.get_document_info.assert_not_called()
        feishu.write_document_issue_link.assert_not_called()

    async def test_prd_creation_error_does_not_fall_back_to_other_project(self):
        url = "https://example.feishu.cn/docx/doccn1234567890"
        jira, feishu = make_jira(), MagicMock()
        feishu.get_document_info.return_value = {"url": url, "document_id": "doccn1234567890"}
        jira.create_issue.side_effect = PermissionError("无权创建检测产品工单")
        result = await tools.create_issue(
            "INSPREQ", "PRD 标题", "产品规划",
            **{**ctx(jira), "feishu_client": feishu, "document_urls": [url]},
        )
        assert "error" in result
        assert jira.create_issue.call_count == 1
        assert jira.create_issue.call_args.args[1] == "INSPREQ"
        feishu.write_document_issue_link.assert_not_called()
        feishu.send_card.assert_not_called()
        jira.get_issue.assert_not_called()

    async def test_prd_backlink_failure_does_not_fail_or_repeat_jira_creation(self):
        url = "https://example.feishu.cn/docx/doccn1234567890"
        jira, feishu = make_jira(), MagicMock()
        jira.create_issue.return_value = {"key": "INSPREQ-43"}
        jira.get_issue.return_value = {"key": "INSPREQ-43", "fields": jira.get_issue_fields.return_value}
        feishu.get_document_info.return_value = {"url": url, "document_id": "doccn1234567890"}
        feishu.write_document_issue_link.side_effect = TimeoutError("网络故障")
        result = await tools.create_issue("INSPREQ", "PRD 标题", "产品规划", prd_url=url,
                                         **{**ctx(jira), "feishu_client": feishu, "document_urls": [url],
                                            "config": BotConfig(jira_url="https://jira.example.com")})
        assert result["key"] == "INSPREQ-43" and not result["prd_written"]
        assert "error" not in result and "回写失败" in result["prd_error"]
        assert jira.create_issue.call_count == 1
        feishu.send_card.assert_called_once()
        assert feishu.send_card.call_args.args[0] == "oc_1"

    @pytest.mark.parametrize("create_response", [None, {"key": "invalid"}])
    async def test_missing_real_key_never_writes_prd(self, create_response):
        url = "https://example.feishu.cn/docx/doccn1234567890"
        jira, feishu = make_jira(), MagicMock()
        jira.create_issue.return_value = create_response
        feishu.get_document_info.return_value = {"url": url, "document_id": "doccn1234567890"}
        result = await tools.create_issue("INSPREQ", "PRD 标题", "产品规划", prd_url=url,
                                         **{**ctx(jira), "feishu_client": feishu, "document_urls": [url]})
        assert "error" in result
        feishu.write_document_issue_link.assert_not_called()
        feishu.send_card.assert_not_called()
        jira.get_issue.assert_not_called()

    async def test_prd_url_must_belong_to_current_users_conversation(self):
        jira, feishu = make_jira(), MagicMock()
        result = await tools.create_issue("INSPREQ", "PRD 标题", "产品规划",
                                         prd_url="https://example.feishu.cn/docx/doccn1234567890",
                                         **{**ctx(jira), "feishu_client": feishu, "document_urls": []})
        assert "error" in result
        jira.create_issue.assert_not_called()
        feishu.get_document_info.assert_not_called()

    @pytest.mark.parametrize("changed_identity", ["open_id", "chat_id", "document_urls"])
    async def test_prd_backlink_cannot_change_sender_session_or_source(self, changed_identity):
        url = "https://example.feishu.cn/docx/doccn1234567890"
        feishu, manager = MagicMock(), MagicMock()
        feishu.get_document_info.return_value = {"url": url, "document_id": "doccn1234567890"}
        context = {**ctx(make_jira()), "feishu_client": feishu, "document_urls": [url], "create_flow_manager": manager}
        prd = tools._prepare_prd_link(url, context)
        context[changed_identity] = [] if changed_identity == "document_urls" else "another_identity"
        result = await tools._write_prd_link(prd, "INSPREQ-43", context)
        assert not result["prd_written"]
        feishu.write_document_issue_link.assert_not_called()
        manager.complete.assert_not_called()

    @pytest.mark.parametrize("missing_identity", ["open_id", "chat_id"])
    async def test_prd_creation_requires_sender_session(self, missing_identity):
        url = "https://example.feishu.cn/docx/doccn1234567890"
        jira, feishu = make_jira(), MagicMock()
        context = {**ctx(jira), "feishu_client": feishu, "document_urls": [url]}
        context[missing_identity] = ""
        result = await tools.create_issue("INSPREQ", "需求", "产品规划", prd_url=url, **context)
        assert "error" in result
        jira.create_issue.assert_not_called()
        feishu.get_document_info.assert_not_called()

    async def test_attachment_schema_accepts_only_server_refs(self):
        definitions = tools.registry.get_tool_definitions()
        definition = next(
            item for item in definitions
            if item["function"]["name"] == "create_issue"
        )
        properties = definition["function"]["parameters"]["properties"]
        attachment_properties = properties["attachments"]["items"]["properties"]

        assert set(attachment_properties) == {"ref"}
        assert properties["attachments"]["items"]["required"] == ["ref"]
        assert properties["attachments"]["items"]["additionalProperties"] is False

    async def test_missing_issue_key_stops_attachment_processing(self):
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {}
        feishu = MagicMock()
        feishu.download_message_resource_to_temp.return_value = (
            "C:/temp/log", "现场日志.txt", 10,
        )

        result = await _create_with_candidates(
            "SMTAOITS", "标题", "任务",
            attachments=[{
                "type": "file", "message_id": "om_1", "file_key": "file_v2",
                "filename": "现场日志.txt", "size": 10,
            }],
            **{
                **ctx(jira),
                "feishu_client": feishu,
                "config": SimpleNamespace(jira_attachment_max_mb=10),
            },
        )

        assert "不要直接重试" in result["error"]
        jira.add_attachment_file.assert_not_called()

    async def test_success(self):
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6000", "id": "123"}
        result = await tools.create_issue(
            "SMTAOITS", "AOI 检测图像异常", "故障报告",
            description="1.4.8 版本出现横纹",
            priority_name="P1 - 重大故障/高优",
            extra_fields={"customfield_10403": "SI-1020D"},
            **ctx(jira),
        )
        assert "SMTAOITS-6000" in result["result"]
        assert result["key"] == "SMTAOITS-6000"
        jira.create_issue.assert_called_once_with(
            "wukangle", "SMTAOITS", "AOI 检测图像异常", "故障报告",
            description="1.4.8 版本出现横纹",
            priority_name="P1 - 重大故障/高优",
            assignee="wukangle",
            extra_fields={"customfield_10403": "SI-1020D"},
        )

    async def test_minimal(self):
        """只传必填字段 → 经办人默认提交人自己"""
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6001"}
        result = await tools.create_issue("SMTAOITS", "标题", "故障报告", **ctx(jira))
        assert "SMTAOITS-6001" in result["result"]
        jira.create_issue.assert_called_once_with(
            "wukangle", "SMTAOITS", "标题", "故障报告",
            description="", priority_name="", assignee="wukangle",
            extra_fields=None,
        )

    async def test_product_planning_does_not_require_or_invent_components(self):
        """产品规划未填写模块时，创建请求不能补造模块占位值。"""
        jira = make_jira()
        jira.create_issue.return_value = {"key": "INSPREQ-12"}

        result = await tools.create_issue(
            "INSPREQ", "路径规划", "产品规划",
            extra_fields={"customfield_10100": "SMT-AOI"}, **ctx(jira),
        )

        assert result["key"] == "INSPREQ-12"
        assert jira.create_issue.call_args.kwargs["extra_fields"] == {"customfield_10100": "SMT-AOI"}

    async def test_formats_only_present_product_acceptance_fields(self):
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6001"}
        await tools.create_issue(
            "SMTAOITS", "原始标题", "故障报告",
            description="现场稳定复现",
            version="1.5.3", problem_summary="整板复制结果异常",
            **ctx(jira),
        )
        call = jira.create_issue.call_args
        assert call.args[2] == "1.5.3+整板复制结果异常"
        assert call.kwargs["description"] == (
            "产品验收信息：\n"
            "版本号：1.5.3\n"
            "问题简述：整板复制结果异常\n\n"
            "问题描述：\n现场稳定复现"
        )
        assert "客户简称" not in call.kwargs["description"]
        assert "设备编号" not in call.kwargs["description"]

    async def test_missing_product_fields_keep_original_content(self):
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6001"}
        await tools.create_issue(
            "SMTAOITS", "原始标题", "故障报告",
            description="原始描述", **ctx(jira),
        )
        call = jira.create_issue.call_args
        assert call.args[2] == "原始标题"
        assert call.kwargs["description"] == "原始描述"

    async def test_explicit_assignee(self):
        """指定经办人时使用用户提供的经办人"""
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6002"}
        result = await tools.create_issue(
            "SMTAOITS", "标题", "故障报告",
            assignee="zhangsan", **ctx(jira),
        )
        assert "SMTAOITS-6002" in result["result"]
        jira.create_issue.assert_called_once_with(
            "wukangle", "SMTAOITS", "标题", "故障报告",
            description="", priority_name="", assignee="zhangsan",
            extra_fields=None,
        )

    async def test_with_attachments(self):
        """群消息附件随事项创建上传"""
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6003"}
        feishu = MagicMock()
        feishu.download_message_resource_to_temp.side_effect = [
            ("C:/temp/image", "feishu_image_1.jpg", 8),
            ("C:/temp/report", "report.pdf", 7),
        ]
        ctx_full = {**ctx(jira), "feishu_client": feishu}
        result = await _create_with_candidates(
            "SMTAOITS", "AOI 图像异常", "故障报告",
            attachments=[
                {"type": "image", "message_id": "om_1", "file_key": "img_v2_a",
                 "size": 8},
                {"type": "file", "message_id": "om_2", "file_key": "file_v2_b",
                 "filename": "原始报告.pdf", "size": 7},
            ],
            **ctx_full,
        )
        assert result["key"] == "SMTAOITS-6003"
        assert result["attachments_uploaded"] == ["feishu_image_1.jpg", "report.pdf"]
        assert result["attachments_failed"] == []
        feishu.download_message_resource_to_temp.assert_any_call(
            "om_1", "img_v2_a", "image", filename_hint="", max_bytes=10 * 1024 * 1024,
        )
        feishu.download_message_resource_to_temp.assert_any_call(
            "om_2", "file_v2_b", "file", filename_hint="原始报告.pdf",
            max_bytes=10 * 1024 * 1024,
        )
        jira.add_attachment_file.assert_any_call(
            "SMTAOITS-6003", "feishu_image_1.jpg", "C:/temp/image",
        )
        jira.add_attachment_file.assert_any_call(
            "SMTAOITS-6003", "report.pdf", "C:/temp/report",
        )

    async def test_attachment_failure(self):
        """附件上传失败不影响事项创建，失败数记录在结果"""
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6004"}
        feishu = MagicMock()
        feishu.download_message_resource_to_temp.side_effect = Exception("download denied")
        result = await _create_with_candidates(
            "SMTAOITS", "标题", "故障报告",
            attachments=[{
                "type": "image", "message_id": "om_1",
                "file_key": "img_v2_x", "size": 1,
            }],
            **{**ctx(jira), "feishu_client": feishu},
        )
        assert result["key"] == "SMTAOITS-6004"
        assert result["attachments_uploaded"] == []
        assert len(result["attachments_failed"]) == 1
        assert "download denied" in result["attachments_failed"][0]

    async def test_attachment_dedup_by_file_key(self):
        """同一 file_key（同一文件被引用多次）只下载/上传一次"""
        from types import SimpleNamespace
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6005"}
        feishu = MagicMock()
        feishu.download_message_resource_to_temp.side_effect = [
            ("C:/temp/photo", "photo.jpg", 8),
        ]
        config = SimpleNamespace(
            jira_attachment_max_mb=10,
        )
        result = await _create_with_candidates(
            "SMTAOITS", "标题", "故障报告",
            attachments=[
                {"type": "image", "message_id": "om_1",
                 "file_key": "img_v2_same", "size": 8},
                {"type": "image", "message_id": "om_2",
                 "file_key": "img_v2_same", "size": 8},
            ],
            **{**ctx(jira), "feishu_client": feishu, "config": config},
        )
        # 相同 file_key 只下载一次
        assert feishu.download_message_resource_to_temp.call_count == 1
        assert feishu.download_message_resource_to_temp.call_args.args[:3] == (
            "om_1", "img_v2_same", "image",
        )
        assert result["attachments_uploaded"] == ["photo.jpg"]
        assert jira.add_attachment_file.call_count == 1

    async def test_attachment_below_10mb_goes_directly_to_jira(self):
        """小于 10MB 的附件直接上传 Jira，不额外写评论。"""
        from types import SimpleNamespace
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6006"}
        feishu = MagicMock()
        feishu.download_message_resource_to_temp.side_effect = [
            ("C:/temp/log", "现场日志.zip", 9 * 1024 * 1024),
        ]
        config = SimpleNamespace(jira_attachment_max_mb=10)
        result = await _create_with_candidates(
            "SMTAOITS", "标题", "故障报告",
            attachments=[
                {"type": "file", "message_id": "om_1", "file_key": "file_v2",
                 "filename": "现场日志.zip", "size": 9 * 1024 * 1024},
            ],
            **{**ctx(jira), "feishu_client": feishu, "config": config},
        )
        assert result["attachments_uploaded"] == ["现场日志.zip"]
        jira.add_attachment_file.assert_called_once_with(
            "SMTAOITS-6006", "现场日志.zip", "C:/temp/log",
        )
        jira.add_comment.assert_not_called()

    async def test_jira_size_rejection_at_limit_creates_nextcloud_folder(self, tmp_path):
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6006"}
        jira.add_attachment_file.side_effect = JiraAttachmentTooLarge("too large")
        transfer_queue = MagicMock()
        transfer_queue.enqueue.return_value = "job-6006"
        feishu = MagicMock()
        feishu.get_user_department_names.return_value = ["华北交付"]
        local_file = tmp_path / "log.zip"
        local_file.write_bytes(b"large")
        feishu.download_message_resource_to_temp.return_value = (
            str(local_file), "现场日志.zip", 10 * 1024 * 1024,
        )
        nextcloud = MagicMock(enabled=True)
        nextcloud.create_issue_material.return_value = SimpleNamespace(
            folder_path="华北地区/现场jira问题上传数据文件/北京识渊科技/jira-6006",
            internal_url="https://cloud.example.com/index.php/f/6006",
        )
        nextcloud.upload_file_in_chunks.return_value = "现场日志.zip"
        site_config = MagicMock()
        site_config.get_site_by_chat.return_value = {
            "name": "北京识渊科技",
        }
        user_mapper = MagicMock()
        user_mapper.get_feishu_user_by_open_id.return_value = {
            "enterprise_email": "zhangbozhe@sailyond.com",
        }

        result = await _create_with_candidates(
            "SMTAOITS", "标题", "故障报告",
            attachments=[{
                "type": "file", "message_id": "om_1", "file_key": "file_v2",
                "filename": "现场日志.zip", "size": 1,
            }],
            **{
                **ctx(jira),
                "feishu_client": feishu,
                "config": SimpleNamespace(jira_attachment_max_mb=10),
                "nextcloud_client": nextcloud,
                "site_config": site_config,
                "user_mapper": user_mapper,
                "chat_id": "oc_1",
                "open_id": "ou_1",
                "material_transfer_queue": transfer_queue,
            },
        )

        assert result["attachments_large"] == ["现场日志.zip"]
        assert result["attachments_queued"] == ["现场日志.zip"]
        assert result["material_job_id"] == "job-6006"
        assert result["material_url"] == ""
        nextcloud.create_issue_material.assert_not_called()

    async def test_generic_jira_failure_below_10mb_does_not_create_nextcloud(self):
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6013"}
        jira.add_attachment_file.side_effect = RuntimeError("permission denied")
        feishu = MagicMock()
        feishu.download_message_resource_to_temp.return_value = (
            "C:/temp/log", "现场日志.zip", 9 * 1024 * 1024,
        )
        nextcloud = MagicMock(enabled=True)

        result = await _create_with_candidates(
            "SMTAOITS", "标题", "故障报告",
            attachments=[{
                "type": "file", "message_id": "om_1", "file_key": "file_v2",
                "filename": "现场日志.zip", "size": 9 * 1024 * 1024,
            }],
            **{
                **ctx(jira),
                "feishu_client": feishu,
                "config": SimpleNamespace(jira_attachment_max_mb=10),
                "nextcloud_client": nextcloud,
            },
        )

        assert "permission denied" in result["attachments_failed"][0]
        assert result["attachments_large"] == []
        nextcloud.create_issue_material.assert_not_called()

    async def test_10mb_attachment_creates_nextcloud_issue_folder(self, tmp_path):
        """>=10MB 不下载；创建事项后在绑定客户目录准备上传位置。"""
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6007"}
        transfer_queue = MagicMock()
        transfer_queue.enqueue.return_value = "job-6007"
        feishu = MagicMock()
        feishu.get_user_department_names.return_value = ["华北交付"]
        config = SimpleNamespace(jira_attachment_max_mb=10)
        nextcloud = MagicMock(enabled=True)
        nextcloud.create_issue_material.return_value = SimpleNamespace(
            folder_path="华北地区/现场jira问题上传数据文件/北京电通/jira-6007",
            internal_url="https://cloud.example.com/index.php/f/6007",
        )
        local_file = tmp_path / "video.mp4"
        local_file.write_bytes(b"large")
        feishu.download_message_resource_by_ranges_to_temp.return_value = (
            str(local_file), "现场视频.mp4", 10 * 1024 * 1024,
        )
        nextcloud.upload_file_in_chunks.return_value = "现场视频.mp4"
        site_config = MagicMock()
        site_config.get_site_by_chat.return_value = {
            "name": "北京电通",
        }
        user_mapper = MagicMock()
        user_mapper.get_feishu_user_by_open_id.return_value = {
            "enterprise_email": "zhangbozhe@sailyond.com",
        }
        attachments = [{
            "type": "file", "message_id": "om_1", "file_key": "file_v2",
            "filename": "现场视频.mp4", "size": 10 * 1024 * 1024,
        }]
        result = await _create_with_candidates(
            "SMTAOITS", "AOI误报", "故障报告",
            attachments=attachments,
            **{
                **ctx(jira),
                "feishu_client": feishu,
                "config": config,
                "nextcloud_client": nextcloud,
                "site_config": site_config,
                "user_mapper": user_mapper,
                "chat_id": "oc_1",
                "open_id": "ou_1",
                "material_transfer_queue": transfer_queue,
            },
        )
        assert result["key"] == "SMTAOITS-6007"
        assert result["material_url"] == ""
        assert result["material_pending"] is True
        assert result["attachments_queued"] == ["现场视频.mp4"]
        assert "material_editor_sent" not in result
        assert result["material_error"] == ""
        feishu.download_message_resource_by_ranges_to_temp.assert_not_called()
        feishu.send_text.assert_not_called()
        nextcloud.create_issue_material.assert_not_called()

    async def test_internal_link_is_returned_without_private_message(self, tmp_path):
        """内部链接直接返回当前会话，不再发送单独的私信入口。"""
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6012"}
        transfer_queue = MagicMock()
        transfer_queue.enqueue.return_value = "job-6012"
        feishu = MagicMock()
        feishu.get_user_department_names.return_value = ["华北交付"]
        nextcloud = MagicMock(enabled=True)
        nextcloud.create_issue_material.return_value = SimpleNamespace(
            folder_path="华北地区/现场jira问题上传数据文件/北京电通/jira-6012",
            internal_url="https://cloud.example.com/index.php/f/6012",
        )
        local_file = tmp_path / "video.mp4"
        local_file.write_bytes(b"large")
        feishu.download_message_resource_by_ranges_to_temp.return_value = (
            str(local_file), "现场视频.mp4", 10 * 1024 * 1024,
        )
        nextcloud.upload_file_in_chunks.return_value = "现场视频.mp4"
        site_config = MagicMock()
        site_config.get_site_by_chat.return_value = {
            "name": "北京电通",
        }
        user_mapper = MagicMock()
        user_mapper.get_feishu_user_by_open_id.return_value = {
            "enterprise_email": "zhangbozhe@sailyond.com",
        }
        result = await _create_with_candidates(
            "SMTAOITS", "AOI误报", "故障报告",
            attachments=[{
                "type": "file", "message_id": "om_1", "file_key": "file_v2",
                "filename": "现场视频.mp4", "size": 10 * 1024 * 1024,
            }],
            **{
                **ctx(jira),
                "feishu_client": feishu,
                "config": SimpleNamespace(jira_attachment_max_mb=10),
                "nextcloud_client": nextcloud,
                "site_config": site_config,
                "user_mapper": user_mapper,
                "chat_id": "oc_1",
                "open_id": "ou_1",
                "material_transfer_queue": transfer_queue,
            },
        )

        assert result["key"] == "SMTAOITS-6012"
        assert result["material_url"] == ""
        assert result["material_job_id"] == "job-6012"
        assert result["material_error"] == ""
        feishu.send_text.assert_not_called()

    async def test_drive_file_is_downloaded_and_transferred_to_nextcloud(self, tmp_path):
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6014"}
        transfer_queue = MagicMock()
        transfer_queue.enqueue.return_value = "job-6014"
        feishu = MagicMock()
        feishu.get_user_department_names.return_value = ["华北交付"]
        local_file = tmp_path / "material.zip"
        local_file.write_bytes(b"drive material")
        feishu.download_drive_file_by_ranges_to_temp.return_value = (
            str(local_file), "现场资料.zip", len(b"drive material"),
        )
        nextcloud = MagicMock(enabled=True)
        nextcloud.create_issue_material.return_value = SimpleNamespace(
            folder_path="华北地区/现场jira问题上传数据文件/北京电通/jira-6014",
            internal_url="https://cloud.example.com/index.php/f/6014",
        )
        nextcloud.upload_file_in_chunks.return_value = "现场资料.zip"
        site_config = MagicMock()
        site_config.get_site_by_chat.return_value = {"name": "北京电通"}
        user_mapper = MagicMock()
        user_mapper.get_feishu_user_by_open_id.return_value = {
            "enterprise_email": "zhangbozhe@sailyond.com",
        }

        result = await _create_with_candidates(
            "SMTAOITS", "AOI误报", "故障报告",
            attachments=[{
                "source_type": "drive_file", "type": "file",
                "message_id": "om_drive", "file_token": "boxcn1234567890abc",
            }],
            **{
                **ctx(jira), "feishu_client": feishu,
                "config": SimpleNamespace(jira_attachment_max_mb=10),
                "nextcloud_client": nextcloud, "site_config": site_config,
                "user_mapper": user_mapper, "chat_id": "oc_1", "open_id": "ou_1",
                "material_transfer_queue": transfer_queue,
            },
        )

        assert result["attachments_transferred"] == []
        assert result["attachments_queued"] == ["飞书云盘文件"]
        assert result["material_job_id"] == "job-6014"
        assert result["material_url"] == ""
        feishu.download_drive_file_by_ranges_to_temp.assert_not_called()
        feishu.download_message_resource_by_ranges_to_temp.assert_not_called()

    async def test_large_attachment_nextcloud_failure_does_not_block_creation(self):
        """发起人部门未映射时仍创建 Jira，并明确返回材料错误。"""
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6008"}
        transfer_queue = MagicMock()
        feishu = MagicMock()
        feishu.get_user_department_names.return_value = ["研发中心"]
        nextcloud = MagicMock(enabled=True)
        site_config = MagicMock()
        site_config.get_site_by_chat.return_value = {"name": "北京识渊科技"}
        user_mapper = MagicMock()
        user_mapper.get_feishu_user_by_open_id.return_value = {
            "enterprise_email": "zhangbozhe@sailyond.com",
        }
        result = await _create_with_candidates(
            "SMTAOITS", "AOI误报", "故障报告",
            attachments=[{
                "type": "file", "message_id": "om_1", "file_key": "file_v2",
                "filename": "现场视频.mp4", "size": 10 * 1024 * 1024,
            }],
            **{
                **ctx(jira),
                "feishu_client": feishu,
                "config": SimpleNamespace(jira_attachment_max_mb=10),
                "nextcloud_client": nextcloud,
                "site_config": site_config,
                "user_mapper": user_mapper,
                "chat_id": "oc_1",
                "open_id": "ou_1",
                "material_transfer_queue": transfer_queue,
            },
        )
        assert result["key"] == "SMTAOITS-6008"
        assert result["material_url"] == ""
        assert "部门名称未包含华北、华东或华南" in result["material_error"]
        nextcloud.create_issue_material.assert_not_called()
        feishu.download_message_resource_to_temp.assert_not_called()

    async def test_manual_material_url_still_appends_before_creation(self):
        """用户明确提供已有材料链接时不自动创建 Nextcloud 目录。"""
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6009"}
        feishu = MagicMock()
        result = await _create_with_candidates(
            "SMTAOITS", "AOI误报", "故障报告",
            attachments=[{
                "type": "file", "message_id": "om_1", "file_key": "file_v2",
                "filename": "现场视频.mp4", "size": 10 * 1024 * 1024,
            }],
            material_url="https://cloud.example.com/s/large",
            **{
                **ctx(jira),
                "feishu_client": feishu,
                "config": SimpleNamespace(jira_attachment_max_mb=10),
            },
        )
        assert result["attachments_uploaded"] == []
        assert result["attachments_large"] == ["现场视频.mp4"]
        assert result["material_url"] == "https://cloud.example.com/s/large"
        feishu.download_message_resource_to_temp.assert_not_called()
        assert "https://cloud.example.com/s/large" in (
            jira.create_issue.call_args.kwargs["description"]
        )
        jira.add_comment.assert_not_called()

    async def test_missing_size_uses_bounded_download(self):
        from types import SimpleNamespace

        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6007"}
        feishu = MagicMock()
        feishu.download_message_resource_to_temp.side_effect = (
            FeishuResourceTooLarge("10G录像.mp4", 10)
        )
        config = SimpleNamespace(jira_attachment_max_mb=10)
        result = await _create_with_candidates(
            "SMTAOITS", "录像异常", "故障报告",
            attachments=[{
                "type": "file", "message_id": "om_1", "file_key": "file_v2",
                "filename": "10G录像.mp4",
            }],
            material_url="https://cloud.example.com/s/read",
            **{**ctx(jira), "feishu_client": feishu, "config": config},
        )
        assert result["attachments_large"] == ["10G录像.mp4"]
        assert result["material_url"] == "https://cloud.example.com/s/read"
        assert "https://cloud.example.com/s/read" in (
            jira.create_issue.call_args.kwargs["description"]
        )
        feishu.download_message_resource_to_temp.assert_called_once_with(
            "om_1", "file_v2", "file",
            filename_hint="10G录像.mp4",
            max_bytes=10 * 1024 * 1024,
        )

    async def test_invalid_attachment_selection_blocks_issue_creation(self):
        jira = make_jira()
        jira.create_issue.return_value = {"key": "SMTAOITS-6011"}
        result = await tools.create_issue(
            "SMTAOITS", "AOI误报", "故障报告",
            attachments=["not-an-attachment"],
            **ctx(jira),
        )
        assert "error" in result
        jira.create_issue.assert_not_called()

    @pytest.mark.parametrize("selection", [None, [{"ref": "invented:1"}],
        [{"message_id": "71150", "file_key": "71150_2"}], [{"ref": [], "filename": "测试文档.doc"}]])
    async def test_bad_selection_is_rejected_before_jira_and_download(self, selection):
        manager, jira, feishu = _manager(), make_jira(), MagicMock()
        manager.save_attachment_candidates("ou_1", "oc_1", [{"message_id": "om_real", "file_key": "real"}])
        result = await tools.create_issue(
            "JIR", "需求", "任务", attachments=selection,
            **{**ctx(jira), "create_flow_manager": manager, "feishu_client": feishu},
        )
        assert "error" in result
        jira.create_issue.assert_not_called()
        feishu.validate_message_resource_owner.assert_not_called()
        feishu.download_message_resource_to_temp.assert_not_called()

    async def test_explicit_no_attachments_does_not_auto_attach_candidates(self):
        manager, jira, feishu = _manager(), make_jira(), MagicMock()
        manager.save_attachment_candidates("ou_1", "oc_1", [{"message_id": "om_real", "file_key": "real"}])
        jira.create_issue.return_value = {"key": "JIR-8"}
        result = await tools.create_issue(
            "JIR", "需求", "任务", attachments=[],
            **{**ctx(jira), "create_flow_manager": manager, "feishu_client": feishu},
        )
        assert result["key"] == "JIR-8"
        feishu.download_message_resource_to_temp.assert_not_called()

    async def test_storage_failure_does_not_create_without_expected_attachments(self):
        manager, jira = _manager(MagicMock()), make_jira()
        manager._redis.get.side_effect = RuntimeError("Redis unavailable")
        result = await tools.create_issue("JIR", "需求", "任务", **{**ctx(jira), "create_flow_manager": manager})
        assert "本次未创建工单" in result["error"]
        jira.create_issue.assert_not_called()

    async def test_no_username(self):
        result = await tools.create_issue(
            "SMTAOITS", "标题", "故障报告",
            **ctx(make_jira(), user_name=None),
        )
        assert "error" in result

    async def test_error(self):
        jira = make_jira()
        jira.create_issue.side_effect = PluginJiraClientError("REQUIRED_FIELD_MISSING: 设备型号")
        result = await tools.create_issue(
            "SMTAOITS", "标题", "故障报告", **ctx(jira),
        )
        assert "error" in result
        assert "REQUIRED_FIELD_MISSING" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError("response lost"), {"id": "123"}, None])
async def test_unknown_creation_blocks_retries_after_clear_and_restart(creation_card_context, failure):
    from src.agent.session import CreateFlowManager

    context = creation_card_context
    jira, manager = context["jira_client"], context["create_flow_manager"]
    jira.create_issue.side_effect = [failure, {"key": "PROJ-44"}] if isinstance(failure, Exception) else None
    if not isinstance(failure, Exception):
        jira.create_issue.return_value = failure
    first = await tools.create_issue("PROJ", "原始标题", "故障报告", **context)
    assert first["outcome_unknown"]
    manager.clear("ou_1", "oc_1")
    restarted = CreateFlowManager("redis://unused", redis_client=manager._redis)
    restarted.start("ou_1", "oc_1", "PROJ")
    second = await tools.create_issue("PROJ", "模型修改了标题", "故障报告", **{**context, "create_flow_manager": restarted})
    assert second["outcome_unknown"]
    jira.create_issue.assert_called_once()
    assert restarted.get_submission("ou_1", "oc_1") is not None
    cancelled = await tools.cancel_issue_creation(**{**context, "create_flow_manager": restarted})
    assert cancelled["cancelled"]
    assert "核对 Jira" in cancelled["result"]
    assert restarted.get("ou_1", "oc_1") is None
    assert restarted.get_submission("ou_1", "oc_1") is not None


@pytest.mark.asyncio
async def test_rejected_creation_can_retry_and_success_releases_guard(creation_card_context):
    context = creation_card_context
    jira, manager = context["jira_client"], context["create_flow_manager"]
    jira.create_issue.side_effect = [PluginJiraClientError("必填字段缺失"), {"key": "PROJ-43"}]
    rejected = await tools.create_issue("PROJ", "原始标题", "故障报告", **context)
    assert "必填字段缺失" in rejected["error"]
    assert manager.get_submission("ou_1", "oc_1") is None
    result = await tools.create_issue("PROJ", "修正后的标题", "故障报告", **context)
    assert result["key"] == "PROJ-43"
    assert jira.create_issue.call_count == 2
    assert manager.get("ou_1", "oc_1")["issue_key"] == "PROJ-43"
    assert manager.get_submission("ou_1", "oc_1") is None


@pytest.mark.asyncio
async def test_unavailable_submission_storage_prevents_request(creation_card_context, monkeypatch):
    context = creation_card_context
    monkeypatch.setattr(context["create_flow_manager"]._redis, "set", MagicMock(side_effect=ConnectionError()))
    result = await tools.create_issue("PROJ", "标题", "故障报告", **context)
    assert "本次未提交" in result["error"]
    context["jira_client"].create_issue.assert_not_called()


@pytest.mark.asyncio
async def test_explicit_upload_uses_latest_issue_without_nextcloud_user_mapping():
    from types import SimpleNamespace

    jira = make_jira()
    jira.get_issue.return_value = {"fields": {"description": "现场问题"}}
    feishu = MagicMock()
    feishu.get_user_department_names.return_value = ["华北交付"]
    nextcloud = MagicMock(enabled=True)
    nextcloud.create_issue_material.return_value = SimpleNamespace(
        internal_url="https://cloud.example.com/index.php/f/7001",
    )
    site_config = MagicMock()
    site_config.get_site_by_chat.return_value = {
        "name": "北京识渊科技",
    }
    create_flow = MagicMock()
    create_flow.get.return_value = {"issue_key": "SMTAOITS-7001"}

    result = await tools.prepare_issue_material_upload(
        **{
            **ctx(jira),
            "feishu_client": feishu,
            "nextcloud_client": nextcloud,
            "site_config": site_config,
            "create_flow_manager": create_flow,
            "chat_id": "oc_1",
            "open_id": "ou_1",
        }
    )

    assert result["issue_key"] == "SMTAOITS-7001"
    jira.get_issue.assert_called_once_with(
        "SMTAOITS-7001", fields="description", user_name="wukangle",
    )
    assert result["material_url"] == "https://cloud.example.com/index.php/f/7001"
    nextcloud.create_issue_material.assert_called_once_with(
        "华北地区/现场jira问题上传数据文件/北京识渊科技", "SMTAOITS-7001",
    )
    feishu.send_text.assert_not_called()
