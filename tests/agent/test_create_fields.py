"""必填检查、可选字段透传与跨轮元数据保留。"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agent.agent import _create_metadata_from_history
from src.agent.tools import jira_tools
from tests.agent.helpers import create_metadata
from tests.agent.test_agent import make_agent, tool_call_message
from tests.agent.test_jira_tools import ctx, make_jira


def metadata(fields, project="SMTAOITS", issue_type="故障报告"):
    return {"project_key": project, "issuetypes": [{
        "name": issue_type, "fields": [
            {"id": "summary", "name": "概要", "required": True}, *fields,
        ],
    }]}


@pytest.fixture
def creation_context(monkeypatch):
    jira = make_jira()
    jira.create_issue.return_value = {"key": "SMTAOITS-1"}
    prepare = AsyncMock(wraps=jira_tools.prepare_attachments)
    monkeypatch.setattr(jira_tools, "prepare_attachments", prepare)
    return {**ctx(jira), "feishu_client": MagicMock()}, prepare


@pytest.mark.asyncio
async def test_all_missing_required_fields_are_reported_before_download(creation_context):
    context, prepare = creation_context
    context["create_metadata"] = metadata([
        {"id": "duedate", "name": "到期日", "required": True},
        {"id": "versions", "name": "影响版本", "required": True, "allowedValues": ["v1.6.1"]},
        {"id": "components", "name": "模块", "required": False},
    ])

    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告", attachments=[], **context)

    assert [field["id"] for field in result["field_errors"]] == ["duedate", "versions"]
    assert result["field_errors"][1]["allowedValues"] == ["v1.6.1"]
    prepare.assert_not_awaited()
    context["jira_client"].create_issue.assert_not_called()
    context["jira_client"].get_create_metadata.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied", [{}, {"components": "用户指定值"}, {"components": " "}])
async def test_optional_fields_do_not_block_creation_or_change_supplied_values(creation_context, supplied):
    context, _ = creation_context
    context["create_metadata"] = metadata([
        {"id": "components", "required": False, "allowedValues": ["复判站软件"]},
        {"id": "description", "required": False, "defaultValue": "设备SN：\n不良图片："},
    ])

    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告", extra_fields=supplied, **context)

    assert result["key"] == "SMTAOITS-1"
    submitted = context["jira_client"].create_issue.call_args.kwargs
    expected = supplied if supplied.get("components", "").strip() else {}
    assert submitted["extra_fields"] == expected
    assert submitted["description"] == ""


@pytest.mark.asyncio
async def test_optional_option_lookup_failure_does_not_block_creation(creation_context):
    context, _ = creation_context
    context["create_metadata"] = metadata([
        {"id": "components", "required": False, "allowedValuesError": "查询失败"},
    ])
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告", **context)
    assert result["key"] == "SMTAOITS-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["不存在的模块", ["复判站软件", "不存在的模块"]])
async def test_invalid_required_options_stop_before_download(creation_context, value):
    context, prepare = creation_context
    context["create_metadata"] = metadata([
        {"id": "components", "name": "模块", "type": "array", "required": True,
         "allowedValues": ["复判站软件"]},
    ])
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告",
                                          extra_fields={"components": value}, **context)
    assert result["field_errors"][0]["id"] == "components"
    prepare.assert_not_awaited()
    context["jira_client"].create_issue.assert_not_called()


@pytest.mark.asyncio
async def test_required_defaults_are_actually_submitted(creation_context):
    context, _ = creation_context
    context["create_metadata"] = metadata([
        {"id": "priority", "required": True, "allowedValues": ["Medium"],
         "defaultValue": {"id": "3", "name": "Medium"}},
        {"id": "customfield_1", "required": True, "allowedValues": ["DIP"],
         "defaultValue": {"value": "DIP"}},
    ])
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告", **context)
    assert result["key"] == "SMTAOITS-1"
    submitted = context["jira_client"].create_issue.call_args.kwargs
    assert submitted["priority_name"] == "Medium"
    assert submitted["extra_fields"] == {"customfield_1": "DIP"}


@pytest.mark.asyncio
@pytest.mark.parametrize("values", ["v1.6.1，v1.6.2", ["v1.6.1", "v1.6.2"]])
async def test_required_version_alias_accepts_multiple_real_options(creation_context, values):
    context, _ = creation_context
    context["create_metadata"] = metadata([
        {"id": "versions", "type": "array", "required": True,
         "allowedValues": ["v1.6.1", "v1.6.2"]},
    ])
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告",
                                          extra_fields={"affectedVersions": values}, **context)
    assert result["key"] == "SMTAOITS-1"
    assert context["jira_client"].create_issue.call_args.kwargs["extra_fields"] == {
        "affectedVersions": values,
    }


@pytest.mark.asyncio
async def test_required_cascade_default_is_submitted_in_plugin_format(creation_context):
    context, _ = creation_context
    context["create_metadata"] = metadata([
        {"id": "customfield_10703", "required": True, "allowedValues": ["北京 / 测试现场"],
         "defaultValue": {"value": "北京", "child": {"value": "测试现场"}}},
    ])
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告", **context)
    assert result["key"] == "SMTAOITS-1"
    assert context["jira_client"].create_issue.call_args.kwargs["extra_fields"] == {
        "customfield_10703": "北京 / 测试现场",
    }


@pytest.mark.asyncio
async def test_required_option_lookup_failure_is_not_treated_as_empty_choices(creation_context):
    context, prepare = creation_context
    context["create_metadata"] = metadata([
        {"id": "components", "required": True, "allowedValuesError": "模块查询失败"},
    ])
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告",
                                          extra_fields={"components": "复判站软件"}, **context)
    assert result["field_errors"][0]["reason"] == "模块查询失败"
    assert "allowedValues" not in result["field_errors"][0]
    prepare.assert_not_awaited()
    context["jira_client"].create_issue.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_project,old_type", [("INSPREQ", "故障报告"), ("SMTAOITS", "外部需求")])
async def test_wrong_project_or_type_metadata_is_refreshed(creation_context, old_project, old_type):
    context, prepare = creation_context
    context["create_metadata"] = metadata([], old_project, old_type)
    context["jira_client"].get_create_metadata.return_value = metadata([
        {"id": "duedate", "required": True},
    ])
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告", **context)
    assert result["field_errors"][0]["id"] == "duedate"
    context["jira_client"].get_create_metadata.assert_called_once_with("SMTAOITS")
    prepare.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [RuntimeError("503"), {"project_key": "SMTAOITS", "issuetypes": []}])
async def test_unavailable_metadata_never_bypasses_required_checks(creation_context, response):
    context, prepare = creation_context
    context["jira_client"].get_create_metadata.side_effect = [response]
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告", **context)
    assert "error" in result and "key" not in result
    prepare.assert_not_awaited()
    context["jira_client"].create_issue.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_field_id_is_rejected_before_download(creation_context):
    context, prepare = creation_context
    context["create_metadata"] = metadata([{"id": "duedate", "required": False}])
    result = await jira_tools.create_issue("SMTAOITS", "测试", "故障报告",
                                          extra_fields={"due date": "2026-10-01"}, **context)
    assert result["field_errors"][0]["id"] == "due date"
    prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_metadata_and_choices_survive_confirmation_without_refetching():
    agent, llm, _, session = make_agent([
        tool_call_message("get_create_metadata", {"project_key": "SMTAOITS"}, "metadata-1"),
        {"role": "assistant", "content": "模块为复判站软件，请确认"},
    ])
    agent._registry.register("get_create_metadata", "字段")(jira_tools.get_create_metadata)
    agent._registry.register("create_issue", "创建")(jira_tools.create_issue)
    agent._jira.get_create_metadata.return_value = metadata([
        {"id": "components", "required": True, "allowedValues": ["复判站软件"]},
    ])
    agent._jira.create_issue.return_value = {"key": "SMTAOITS-1"}
    await agent.run("创建工单", "ou_1", "oc_1")
    saved = session._redis.setex.call_args.args[2]
    session._redis.get.return_value = saved
    captured = []

    async def confirm(messages, **kwargs):
        captured.extend(json.loads(json.dumps(messages)))
        return tool_call_message("create_issue", {"project_key": "SMTAOITS", "summary": "测试",
            "issuetype_name": "故障报告", "extra_fields": {"components": "复判站软件"}})

    llm.chat.side_effect = confirm
    await agent.run("可以，按这个建", "ou_1", "oc_1")
    assert _create_metadata_from_history(captured) == agent._jira.get_create_metadata.return_value
    agent._jira.get_create_metadata.assert_called_once_with("SMTAOITS")
    agent._jira.create_issue.assert_called_once()


def test_failed_metadata_refresh_does_not_reuse_old_result():
    history = []
    for result in [{"result": create_metadata("SMTAOITS")}, {"error": "查询失败"}]:
        history += [tool_call_message("get_create_metadata", {"project_key": "SMTAOITS"}),
                    {"role": "tool", "tool_call_id": "call_1", "content": json.dumps(result)}]
    assert _create_metadata_from_history(history) == {}
