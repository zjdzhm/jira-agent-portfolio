"""经办人纠错只推荐真实候选，明确匹配后才提交；失败不锁死草稿。"""

from unittest.mock import MagicMock

import pytest

from src.agent.assignees import find_assignee
from src.agent.tools import jira_tools
from tests.agent.test_jira_tools import ctx, make_jira


def person(name="zhangxiaojian", display="张晓健", active=True):
    return {"name": name, "displayName": display, "emailAddress": name + "@example.test", "active": active}


@pytest.mark.parametrize("query", ["张晓健", "zhangxiaojian", " ZHANGXIAOJIAN ", "zhangxiaojian@example.test"])
def test_exact_identity_uses_real_account(query):
    jira = MagicMock()
    jira.find_user.return_value = [person()]
    result = find_assignee(jira, query)
    assert result["assignee"] == "zhangxiaojian"
    assert not result["needs_selection"]
    jira.find_user.assert_called_once()


@pytest.mark.parametrize("query,fragment", [("张潇健", "张"), ("章晓健", "晓健"), ("zhangxiaojain", "zha")])
def test_typo_suggests_verified_candidates_without_automatic_selection(query, fragment):
    jira = MagicMock()
    jira.find_user.side_effect = lambda text: [person()] if text == fragment else []
    result = find_assignee(jira, query)
    assert result["assignee"] == ""
    assert result["candidates"] == [{"name": "zhangxiaojian", "displayName": "张晓健"}]
    assert jira.find_user.call_count <= 3


def test_duplicate_names_and_inactive_accounts_are_not_automatically_assigned():
    jira = MagicMock()
    jira.find_user.return_value = [person(), person("another"), person("inactive", active=False)]
    result = find_assignee(jira, "张晓健")
    assert result["needs_selection"]
    assert {candidate["name"] for candidate in result["candidates"]} == {"another", "zhangxiaojian"}


@pytest.mark.parametrize("query", [None, [], "", "x" * 81, "bad\nname"])
def test_invalid_query_does_not_call_jira(query):
    jira = MagicMock()
    with pytest.raises(ValueError):
        find_assignee(jira, query)
    jira.find_user.assert_not_called()


@pytest.mark.asyncio
async def test_failed_name_can_be_corrected_without_losing_other_fields():
    jira = make_jira()
    jira.find_user.side_effect = lambda query: [person()] if query in {"张", "zhangxiaojian"} else []
    jira.create_issue.return_value = {"key": "SMTAOITS-42"}
    context = ctx(jira)
    arguments = dict(description="保留故障详情", components="主程序软件", attachments=[])
    first = await jira_tools.create_issue("SMTAOITS", "故障标题", "故障报告", assignee="张潇健", **arguments, **context)
    assert first["needs_selection"]
    assert context["create_flow_manager"].get_submission("ou_1", "oc_1") is None
    jira.create_issue.assert_not_called()
    result = await jira_tools.create_issue("SMTAOITS", "故障标题", "故障报告", assignee="zhangxiaojian", **arguments, **context)
    assert result["key"] == "SMTAOITS-42"
    assert jira.create_issue.call_args.kwargs["extra_fields"] == {"components": "主程序软件"}
    assert jira.create_issue.call_args.kwargs["description"] == "保留故障详情"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, RuntimeError("lookup unavailable")])
async def test_assignment_check_failure_never_submits_or_acquires_guard(failure):
    jira = make_jira()
    if isinstance(failure, Exception):
        jira.is_assignable_user.side_effect = failure
    else:
        jira.is_assignable_user.return_value = failure
    context = ctx(jira)
    result = await jira_tools.create_issue("SMTAOITS", "故障", "故障报告", assignee="someone", **context)
    assert "error" in result
    assert context["create_flow_manager"].get_submission("ou_1", "oc_1") is None
    jira.create_issue.assert_not_called()


@pytest.mark.asyncio
async def test_conflicting_module_values_are_not_silently_overwritten():
    jira = make_jira()
    result = await jira_tools.create_issue("SMTAOITS", "故障", "故障报告", components="主程序软件",
                                         extra_fields={"components": "复判软件"}, **ctx(jira))
    assert "不一致" in result["error"]
    jira.create_issue.assert_not_called()


@pytest.mark.asyncio
async def test_person_lookup_and_module_validation_still_work_during_pending_submission():
    jira = make_jira()
    jira.find_user.side_effect = None
    jira.find_user.return_value = [person()]
    context = ctx(jira)
    manager = context["create_flow_manager"]
    manager.begin_submission("ou_1", "oc_1", "SMTAOITS", "原始标题")
    before = manager.get_submission("ou_1", "oc_1")
    result = await jira_tools.resolve_assignee("张晓健", **context)
    assert result["assignee"] == "zhangxiaojian"
    submitted = await jira_tools.create_issue("SMTAOITS", "修改后的标题", "故障报告",
                                             assignee=result["assignee"], components="主程序软件", **context)
    assert submitted["outcome_unknown"]
    assert "可以继续修改草稿" in submitted["error"]
    jira.create_issue.assert_not_called()
    assert manager.get_submission("ou_1", "oc_1") == before


@pytest.mark.asyncio
@pytest.mark.parametrize("top_level", ["", "different_person"])
async def test_extra_assignee_cannot_bypass_validation_or_override_selection(top_level):
    jira = make_jira()
    jira.is_assignable_user.return_value = False
    context = ctx(jira)
    result = await jira_tools.create_issue("SMTAOITS", "标题", "故障报告", assignee=top_level,
                                         extra_fields={"assignee": "unassignable"}, **context)
    assert "error" in result
    jira.create_issue.assert_not_called()
    assert context["create_flow_manager"].get_submission("ou_1", "oc_1") is None


@pytest.mark.asyncio
async def test_extra_assignee_is_normalized_to_checked_account():
    jira = make_jira()
    jira.find_user.side_effect = None
    jira.find_user.return_value = [person()]
    jira.create_issue.return_value = {"key": "SMTAOITS-42"}
    result = await jira_tools.create_issue("SMTAOITS", "标题", "故障报告",
                                         extra_fields={"assignee": "张晓健"}, **ctx(jira))
    assert result["key"] == "SMTAOITS-42"
    assert jira.create_issue.call_args.kwargs["assignee"] == "zhangxiaojian"
    assert jira.create_issue.call_args.kwargs["extra_fields"] == {}
