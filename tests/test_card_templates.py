"""测试卡片模板模块"""

import json

import pytest
from src.card_templates import (
    _get_status_template,
    _format_priority,
    _format_datetime,
    _truncate,
    _extract_text_from_jira_doc,
    _build_issue_markdown,
    build_issue_card,
    build_issue_list_card,
    build_my_issues_card,
    issue_browse_url,
    build_status_transition_card,
    build_notification_card,
    build_daily_summary_card,
)


class TestUtilityFunctions:
    """测试工具函数"""

    def test_get_status_template(self):
        assert _get_status_template("待办") == "grey"
        assert _get_status_template("进行中") == "blue"
        assert _get_status_template("已完成") == "green"
        assert _get_status_template("已解决") == "green"
        assert _get_status_template("未知状态") == "blue"

    def test_format_priority(self):
        assert "P0" in _format_priority("Highest")
        assert "P1" in _format_priority("High")
        assert "P2" in _format_priority("Medium")
        assert _format_priority(None) == ""
        assert _format_priority("") == ""

    def test_format_datetime(self):
        assert _format_datetime(None) == "未知"
        assert _format_datetime("") == "未知"
        assert "2026" in _format_datetime("2026-07-10T12:00:00.000+0800")
        assert _format_datetime("not-a-date") == "not-a-date"

    def test_truncate(self):
        assert _truncate(None) == ""
        assert _truncate("") == ""
        assert _truncate("short") == "short"
        text = "a" * 300
        result = _truncate(text, max_len=200)
        assert len(result) == 203
        assert result.endswith("...")
        assert _truncate("exact200" + "x" * 192, 200) == "exact200" + "x" * 192

    def test_extract_text_from_jira_doc(self):
        # 纯字符串
        assert _extract_text_from_jira_doc("hello") == "hello"
        # ADF 格式
        doc = {
            "content": [
                {"type": "text", "text": "Hello "},
                {"type": "text", "text": "World"},
            ]
        }
        # ADF 格式（每段间会加空格）
        assert _extract_text_from_jira_doc(doc) == "Hello  World"
        # 嵌套内容
        doc_nested = {
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "Nested text"}
                    ]
                }
            ]
        }
        assert "Nested text" in _extract_text_from_jira_doc(doc_nested)
        # 空内容
        assert _extract_text_from_jira_doc({}) == ""
        # 其他类型
        assert _extract_text_from_jira_doc(123) == "123"


class TestBuildIssueMarkdown:
    """测试事项 Markdown 生成"""

    def test_basic_issue(self):
        issue = {
            "key": "PROJ-1",
            "fields": {
                "summary": "Test issue",
                "status": {"name": "进行中"},
                "priority": {"name": "High"},
                "assignee": {"displayName": "张三"},
            }
        }
        md = _build_issue_markdown(issue)
        assert "PROJ-1" in md
        assert "Test issue" in md
        assert "进行中" in md
        assert "P1" in md
        assert "张三" in md

    def test_no_assignee(self):
        issue = {
            "key": "PROJ-2",
            "fields": {
                "summary": "No assignee",
                "status": {"name": "待办"},
                "priority": {},
            }
        }
        md = _build_issue_markdown(issue)
        assert "未分配" in md

    def test_with_description(self):
        issue = {
            "key": "PROJ-3",
            "fields": {
                "summary": "With desc",
                "status": {"name": "开放"},
                "priority": {"name": "Medium"},
                "assignee": {"displayName": "李四"},
                "description": {
                    "content": [
                        {"type": "text", "text": "This is a description"}
                    ]
                },
            }
        }
        md = _build_issue_markdown(issue)
        assert "This is a description" in md


class TestBuildIssueCard:
    """测试构建事项卡片"""

    def _make_issue(self, **overrides) -> dict:
        issue = {
            "key": "TEST-1",
            "self": "https://jira.example.com/rest/api/2/issue/TEST-1",
            "fields": {
                "summary": "Test issue",
                "status": {"name": "开放"},
                "priority": {"name": "Medium"},
                "assignee": {"displayName": "测试用户"},
                "created": "2026-07-10T10:00:00.000+0800",
                "updated": "2026-07-10T12:00:00.000+0800",
            }
        }
        # 允许覆盖
        for k, v in overrides.items():
            if k in issue:
                issue[k] = v
            else:
                issue["fields"][k] = v
        return issue

    def test_basic_card(self):
        issue = self._make_issue()
        card = build_issue_card(issue)
        assert isinstance(card, dict)
        assert "config" in card or "header" in card or "elements" in card

    def test_card_with_site_name(self):
        issue = self._make_issue()
        card = build_issue_card(issue, site_name="北京现场")
        assert isinstance(card, dict)

    def test_card_with_comments(self):
        issue = self._make_issue()
        comments = [
            {
                "author": {"displayName": "用户A"},
                "body": {"content": [{"type": "text", "text": "评论1"}]},
                "created": "2026-07-10T11:00:00.000+0800",
            }
        ]
        card = build_issue_card(issue, comments=comments)
        assert isinstance(card, dict)

    def test_card_with_img_keys(self):
        issue = self._make_issue()
        card = build_issue_card(issue, img_keys=["img_key_1"])
        assert isinstance(card, dict)


class TestBuildIssueListCard:
    """测试构建事项列表卡片"""

    def test_empty_list(self):
        card = build_issue_list_card([])
        assert isinstance(card, dict)

    def test_with_issues(self):
        issues = [
            {
                "key": f"TEST-{i}",
                "fields": {
                    "summary": f"Issue {i}",
                    "status": {"name": "开放" if i % 2 == 0 else "进行中"},
                    "priority": {"name": "Medium"},
                    "assignee": {"displayName": "用户"},
                    "updated": "2026-07-10T12:00:00.000+0800",
                }
            }
            for i in range(1, 4)
        ]
        card = build_issue_list_card(issues)
        assert isinstance(card, dict)

    def test_with_site_name(self):
        issues = [
            {
                "key": "TEST-1",
                "fields": {
                    "summary": "Test",
                    "status": {"name": "开放"},
                    "priority": {"name": "Low"},
                    "assignee": {"displayName": "用户"},
                    "updated": "2026-07-10T12:00:00.000+0800",
                }
            }
        ]
        card = build_issue_list_card(issues, site_name="上海现场", title="我的事项")
        assert isinstance(card, dict)

    def test_large_list(self):
        issues = [
            {
                "key": f"TEST-{i}",
                "fields": {
                    "summary": f"Issue {i}",
                    "status": {"name": "开放"},
                    "priority": {"name": "P2"},
                    "assignee": {"displayName": "用户"},
                    "updated": "2026-07-10T12:00:00.000+0800",
                }
            }
            for i in range(1, 25)
        ]
        card = build_issue_list_card(issues)
        assert isinstance(card, dict)


class TestMyIssuesCard:
    @staticmethod
    def result(issues=None, total=0):
        return {
            "issues": issues or [], "total": total, "view": "unresolved",
            "jira_url": "https://jira.test.com/jira",
            "jql_url": "https://jira.test.com/jira/issues/?jql=unresolved",
            "unresolved_url": "https://jira.test.com/jira/issues/?jql=unresolved",
            "resolved_url": "https://jira.test.com/jira/issues/?jql=resolved",
        }

    def test_key_link_and_existing_details_action(self):
        issue = {"key": "TEST-1", "fields": {"summary": "测试"}}
        card = json.dumps(build_my_issues_card(self.result([issue], 1)), ensure_ascii=False)
        assert "[TEST-1](https://jira.test.com/jira/browse/TEST-1)" in card
        assert '"type": "view_issue"' in card
        assert '"issue_key": "TEST-1"' in card
        assert "我的事项 · 未解决" in card

    def test_empty_unresolved_list_keeps_resolved_link(self):
        card = json.dumps(build_my_issues_card(self.result()), ensure_ascii=False)
        assert "暂无匹配的事项" in card
        assert "查看已解决" in card
        assert "https://jira.test.com/jira/issues/?jql=resolved" in card
        assert "共 0 项，展示 0 项" in card

    def test_count_uses_server_total_not_page_size(self):
        issues = [{"key": f"TEST-{index}", "fields": {}} for index in range(1, 26)]
        card = json.dumps(build_my_issues_card(self.result(issues, 200)), ensure_ascii=False)
        assert "共 200 项，展示 20 项" in card
        assert "还有 180 项" in card
        assert "[TEST-20]" in card
        assert "TEST-21" not in card

    @pytest.mark.parametrize("url,key", [
        ("javascript:alert(1)", "TEST-1"), ("https://jira.test.com", "TEST-1](bad)"),
        ("https://user:password@jira.test.com", "TEST-1"),
        ("https://[invalid", "TEST-1"), ("https://jira.test.com", None),
    ])
    def test_invalid_link_is_not_rendered(self, url, key):
        assert issue_browse_url(url, key) == ""


class TestBuildStatusTransitionCard:
    """测试构建状态流转选择卡片"""

    def test_no_transitions(self):
        card = build_status_transition_card(
            issue_key="TEST-1",
            current_status="开放",
            summary="Test",
            transitions=[],
        )
        assert isinstance(card, dict)

    def test_with_transitions(self):
        transitions = [
            {"id": 11, "name": "InProgress", "to": "处理中"},
            {"id": 21, "name": "Done", "to": "已完成"},
            {"id": 31, "name": "Reopen", "to": "重新打开"},
        ]
        card = build_status_transition_card(
            issue_key="TEST-1",
            current_status="开放",
            summary="Test issue",
            transitions=transitions,
        )
        assert isinstance(card, dict)

    def test_multiple_transitions(self):
        transitions = [
            {"id": i, "name": f"Status{i}", "to": f"状态{i}"}
            for i in range(1, 10)
        ]
        card = build_status_transition_card(
            issue_key="TEST-1",
            current_status="待办",
            summary="Multi",
            transitions=transitions,
        )
        assert isinstance(card, dict)


class TestBuildNotificationCard:
    """测试构建通知卡片"""

    def _make_issue(self, **overrides) -> dict:
        issue = {
            "key": "TEST-1",
            "fields": {
                "summary": "Test notification",
                "status": {"name": "开放"},
                "reporter": {"displayName": "报告人"},
            }
        }
        issue["fields"].update(overrides)
        return issue

    def test_issue_created(self):
        issue = self._make_issue()
        card = build_notification_card("jira:issue_created", issue)
        assert isinstance(card, dict)

    def test_issue_updated_with_changelog(self):
        issue = self._make_issue()
        changelog = {
            "items": [
                {
                    "field": "status",
                    "fromString": "待办",
                    "toString": "进行中",
                }
            ]
        }
        card = build_notification_card("jira:issue_updated", issue, changelog=changelog)
        assert isinstance(card, dict)

    def test_comment_created(self):
        issue = self._make_issue()
        comment = {
            "author": {"displayName": "评论者"},
            "body": {"content": [{"type": "text", "text": "这是一条评论"}]},
            "created": "2026-07-10T12:00:00.000+0800",
        }
        card = build_notification_card("jira:comment_created", issue, comment=comment)
        assert isinstance(card, dict)

    def test_with_site_name(self):
        issue = self._make_issue()
        card = build_notification_card("jira:issue_created", issue, site_name="北京现场")
        assert isinstance(card, dict)


class TestBuildDailySummaryCard:
    """测试构建日报卡片"""

    def test_daily_summary_basic(self):
        issues = [
            {
                "key": "TEST-1",
                "fields": {
                    "summary": "Issue 1",
                    "status": {"name": "开放"},
                    "priority": {"name": "High"},
                    "assignee": {"displayName": "张三"},
                    "updated": "2026-07-10T12:00:00.000+0800",
                }
            },
            {
                "key": "TEST-2",
                "fields": {
                    "summary": "Issue 2",
                    "status": {"name": "进行中"},
                    "priority": {"name": "Medium"},
                    "assignee": {"displayName": "李四"},
                    "updated": "2026-07-10T12:00:00.000+0800",
                }
            }
        ]
        from src.card_templates import build_daily_summary_card
        card = build_daily_summary_card(
            report_name="北京现场日报",
            site_name="北京现场",
            issues=issues,
            date_str="2026-07-10",
        )
        assert isinstance(card, dict)

    def test_daily_summary_with_site(self):
        issues = [
            {
                "key": "TEST-1",
                "fields": {
                    "summary": "Test",
                    "status": {"name": "开放"},
                    "priority": {"name": "Lowest"},
                    "assignee": {"displayName": "王五"},
                    "updated": "2026-07-10T12:00:00.000+0800",
                }
            }
        ]
        from src.card_templates import build_daily_summary_card
        card = build_daily_summary_card(
            report_name="日报",
            issues=issues,
            date_str="2026-07-10",
            site_name="上海现场",
        )
        assert isinstance(card, dict)

    def test_daily_summary_empty(self):
        from src.card_templates import build_daily_summary_card
        card = build_daily_summary_card(
            report_name="日报",
            site_name=None,
            issues=[],
            date_str="2026-07-10",
        )
        assert isinstance(card, dict)

    def test_daily_summary_many_issues(self):
        issues = [
            {
                "key": f"TEST-{i}",
                "fields": {
                    "summary": f"Issue {i}",
                    "status": {"name": "开放" if i % 2 == 0 else "进行中"},
                    "priority": {"name": "Medium"},
                    "assignee": {"displayName": "用户"},
                    "updated": "2026-07-10T12:00:00.000+0800",
                }
            }
            for i in range(1, 30)
        ]
        from src.card_templates import build_daily_summary_card
        card = build_daily_summary_card(
            report_name="日报",
            site_name=None,
            issues=issues,
            date_str="2026-07-10",
        )
        assert isinstance(card, dict)


class TestBuildNotificationCardAdvanced:
    """测试通知卡片高级场景"""

    def test_changelog_multiple_fields(self):
        issue = {
            "key": "TEST-1",
            "fields": {
                "summary": "Test",
                "status": {"name": "开放"},
                "reporter": {"displayName": "报告人"},
            }
        }
        changelog = {
            "items": [
                {"field": "status", "fromString": "待办", "toString": "进行中"},
                {"field": "assignee", "fromString": "用户A", "toString": "用户B"},
                {"field": "priority", "fromString": "High", "toString": "Medium"},
                {"field": "description", "fromString": "", "toString": "新描述"},
            ]
        }
        from src.card_templates import build_notification_card
        card = build_notification_card("jira:issue_updated", issue, changelog=changelog)
        assert isinstance(card, dict)

    def test_comment_with_long_body(self):
        issue = {
            "key": "TEST-1",
            "fields": {
                "summary": "Test",
                "status": {"name": "开放"},
                "reporter": {"displayName": "报告人"},
            }
        }
        comment = {
            "author": {"displayName": "评论者"},
            "body": "这是一条很长的纯文本评论" * 50,
            "created": "2026-07-10T12:00:00.000+0800",
        }
        from src.card_templates import build_notification_card
        card = build_notification_card("jira:comment_created", issue, comment=comment)
        assert isinstance(card, dict)

    def test_unknown_event_type(self):
        issue = {
            "key": "TEST-1",
            "fields": {
                "summary": "Test",
                "status": {"name": "开放"},
                "reporter": {"displayName": "报告人"},
            }
        }
        from src.card_templates import build_notification_card
        card = build_notification_card("jira:unknown_event", issue)
        assert isinstance(card, dict)
