"""
飞书卡片模板模块
使用 lark_oapi.channel.card.new_card 构建各类卡片。
所有卡片通过 REST API 发送，不依赖 WebSocket。
"""

import logging
import re
from datetime import datetime
from html import escape
from typing import Any, Optional
from urllib.parse import urlsplit

from lark_oapi.channel.card import new_card

logger = logging.getLogger(__name__)

# ── 工具函数 ──

_STATUS_TEMPLATE = {
    "待办": "grey",
    "进行中": "blue",
    "已完成": "green",
    "关闭": "grey",
    "已解决": "green",
    "重新打开": "red",
}

_PRIORITY_MAP = {
    "Highest": "🔥 P0",
    "High": "⚠️ P1",
    "Medium": "📌 P2",
    "Low": "📋 P3",
    "Lowest": "📋 P4",
}


def _get_status_template(status: str) -> str:
    return _STATUS_TEMPLATE.get(status, "blue")


def _format_priority(priority: Optional[str]) -> str:
    if not priority:
        return ""
    return _PRIORITY_MAP.get(priority, f"📋 {priority}")


def _format_datetime(dt_str: Optional[str]) -> str:
    if not dt_str:
        return "未知"
    try:
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except (ValueError, AttributeError):
        return dt_str


def _truncate(text: Optional[str], max_len: int = 200) -> str:
    if not text:
        return ""
    return text[:max_len] + "..." if len(text) > max_len else text


def _escape_card_markdown(text: str) -> str:
    return re.sub(r"([\\`*_\[\]()#!|])", r"\\\1", escape(text, quote=False))


def _build_issue_markdown(issue: dict) -> str:
    """生成事项描述 Markdown"""
    fields = issue.get("fields", {})
    key = issue.get("key", "")
    summary = fields.get("summary", "无标题")
    status = fields.get("status", {}).get("name", "未知")
    priority = fields.get("priority", {}) or {}
    priority_name = priority.get("name", "")
    assignee = fields.get("assignee") or {}
    assignee_name = assignee.get("displayName", "未分配")

    lines = [
        f"**{key}** {summary}",
        f"状态：**{status}** ｜ 优先级：{_format_priority(priority_name)}",
        f"经办人：{assignee_name}",
    ]

    description = fields.get("description")
    if description:
        # 尝试提取纯文本描述
        desc_text = _extract_text_from_jira_doc(description)
        lines.append(f"\n{_truncate(desc_text, 300)}")

    return "\n".join(lines)


def _extract_text_from_jira_doc(doc) -> str:
    """从 Jira 文档格式（ADF）提取纯文本"""
    if isinstance(doc, str):
        return doc
    if isinstance(doc, dict):
        texts = []
        content = doc.get("content", [])
        for node in content:
            if isinstance(node, dict):
                if node.get("type") == "text":
                    texts.append(node.get("text", ""))
                elif "content" in node:
                    texts.append(_extract_text_from_jira_doc(node))
        return " ".join(texts)
    return str(doc)


# ── 卡片构建方法 ──


def _search_select(name: str, label: str, options: dict, selected: str) -> dict:
    return {
        "tag": "select_static", "name": name, "required": True, "width": "fill",
        "placeholder": {"tag": "plain_text", "content": label},
        "initial_option": selected,
        "options": [{"text": {"tag": "plain_text", "content": text}, "value": value}
                    for value, text in options.items()],
    }


def build_search_card(result=None, filters=None, assignees=None) -> dict:
    filters = filters or {}
    assignee, view = filters.get("assignee", ""), filters.get("view", "unresolved")
    people = list(dict.fromkeys([assignee, *(assignees or [])]))
    card = new_card().header(title="🔍 搜索 Jira", template="blue")
    card.config(enable_forward=False, update_multi=True)
    card = card.raw({
        "tag": "form", "name": "jira_search_form",
        "elements": [
            {
                "tag": "input", "name": "query", "required": False,
                "input_type": "text", "max_length": 200, "width": "fill",
                "default_value": filters.get("query", ""),
                "placeholder": {"tag": "plain_text", "content": "Jira 编号或标题关键词，留空查所选经办人的事项"},
            },
            {"tag": "select_person", "name": "assignee", "required": True, "width": "fill",
             "placeholder": {"tag": "plain_text", "content": "经办人（默认本人，可搜索选择同事）"},
             "initial_option": assignee,
             "options": [{"value": open_id} for open_id in people if open_id]},
            _search_select("view", "状态", {"unresolved": "未解决", "resolved": "已解决", "all": "全部状态"}, view),
            {
                "tag": "button", "name": "search_submit", "type": "primary",
                "text": {"tag": "plain_text", "content": "查询 / 刷新"},
                "form_action_type": "submit",
                "behaviors": [{"type": "callback", "value": {"type": "search_jira"}}],
            },
        ],
    })
    card = card.build().data
    if result is not None:
        listing = build_issue_list_card(
            result["issues"][:20], jira_url=result["jira_url"], jql_url=result["jql_url"],
            total=result["total"], show_related=True, compact=True,
        )
        card["body"]["elements"].extend(listing["body"]["elements"])
    return card


def build_issue_card(
    issue: dict,
    site_name: Optional[str] = None,
    comments: Optional[list] = None,
    img_keys: Optional[list[str]] = None,
) -> dict:
    """
    构建 Jira 事项详情卡片

    参数:
        issue: Jira API 返回的事项数据
        site_name: 站点名称（可选）
        comments: 评论列表（可选）
        img_keys: 已上传到飞书的图片 key 列表（可选）
    """
    fields = issue.get("fields", {})
    key = issue.get("key", "")
    status = fields.get("status", {}).get("name", "未知")
    template = _get_status_template(status)

    header_title = f"{key}"
    if site_name:
        header_title = f"[{site_name}] {key}"

    card = (
        new_card()
        .header(title=header_title, template=template)
        .markdown(_build_issue_markdown(issue))
    )

    # 添加图片附件（如果有）
    if img_keys:
        for img_key in img_keys[:1]:  # 最多展示 1 张图
            card = card.image(img_key=img_key, alt="附件截图")

    # 添加更新时间和创建时间
    created = _format_datetime(fields.get("created"))
    updated = _format_datetime(fields.get("updated"))
    card = card.note([
        {"tag": "plain_text", "content": f"创建于 {created} ｜ 更新于 {updated}"}
    ])
    card = card.divider()

    # 添加评论（最新在前），分批避免 markdown 块超限
    if comments:
        max_comments = 8  # 最多显示 8 条
        batch = []
        batch_len = 0
        for idx, c in enumerate(comments[:max_comments]):
            author = c.get("author", {}).get("displayName", "未知")
            body = _extract_text_from_jira_doc(c.get("body", ""))
            created = _format_datetime(c.get("created", ""))
            has_img = "image" in str(c.get("body", "")).lower() or "attachment" in str(c.get("body", "")).lower()
            img_flag = " 📷" if has_img else ""
            line = f"**{idx+1}.** **{author}** ({created}){img_flag}:\n{_truncate(body, 500)}"
            # 每 3 条或达到 ~2000 字符分割一批
            if idx > 0 and (idx % 3 == 0 or batch_len + len(line) > 2000):
                card = card.markdown("\n".join(batch))
                batch = []
                batch_len = 0
            batch.append(line)
            batch_len += len(line)
        if batch:
            card = card.markdown("\n".join(batch))
        remaining = len(comments) - max_comments
        if remaining > 0:
            card = card.markdown(f"*还有 {remaining} 条评论，请在 Jira 中查看完整内容*")
        card = card.divider()

    # 操作按钮（self 可能在 issue 顶层或 fields 里）
    jira_url = fields.get("self", "") or issue.get("self", "")
    if jira_url:
        # 从 API URL 构造浏览器 URL
        browse_url = jira_url.replace(
            "/rest/api/", "/browse/"
        ).rsplit("/", 1)[0]
        # 更精确的构造
        if "/issue/" in jira_url:
            issue_id = jira_url.split("/issue/")[-1]
            base = jira_url.split("/rest/api/")[0]
            browse_url = f"{base}/browse/{key}"
        # 四个按钮水平均分布局（flex_mode flow 会自动换行）
        btn1 = new_card().button(label="在 Jira 中打开", url=browse_url, style="primary")
        btn2 = new_card().button(
            label="添加评论",
            action={"type": "add_comment_prompt", "issue_key": key},
        )
        btn3 = new_card().button(
            label="变更状态",
            action={"type": "change_status", "issue_key": key},
        )
        btn4 = new_card().button(
            label="刷新",
            action={"type": "refresh_issue", "issue_key": key},
        )
        card = card.raw({
            "tag": "column_set",
            "flex_mode": "flow",
            "columns": [
                {"tag": "column", "elements": btn1._body_elements},
                {"tag": "column", "elements": btn2._body_elements},
                {"tag": "column", "elements": btn3._body_elements},
                {"tag": "column", "elements": btn4._body_elements},
            ],
        })

    return card.build().data


def issue_browse_url(jira_url: str, issue_key: str) -> str:
    if not isinstance(jira_url, str) or not isinstance(issue_key, str):
        return ""
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", issue_key):
        return ""
    try:
        base = urlsplit(jira_url)
    except ValueError:
        return ""
    if base.scheme not in {"http", "https"} or not base.hostname or base.username or base.query or base.fragment:
        return ""
    return f"{jira_url.rstrip('/')}/browse/{issue_key}"


def build_my_issues_card(result: dict, site_name: Optional[str] = None) -> dict:
    view = result["view"]
    label = {"unresolved": "未解决", "resolved": "已解决", "all": "全部"}[view]
    links = {
        "查看未解决": result["unresolved_url"],
        "查看已解决": result["resolved_url"],
    }
    return build_issue_list_card(
        result["issues"], site_name=site_name, title=f"我的事项 · {label}",
        jira_url=result["jira_url"], total=result["total"],
        jql_url=result["jql_url"], view_links=links,
    )


def _issue_list_rows(issues: list[dict], group_by_status: bool):
    groups: dict[str, list[dict]] = {}
    for issue in issues:
        status = (issue.get("fields", {}).get("status") or {}).get("name") or "未知"
        groups.setdefault(status if group_by_status else "", []).append(issue)
    for status, group in groups.items():
        heading = f"**{_escape_card_markdown(status)}（{len(group)} 项）**\n\n" if group_by_status else ""
        for issue in group:
            yield heading, issue
            heading = ""


def _compact_issue_actions(actions: list[dict]) -> dict:
    buttons = new_card()
    for action in actions:
        buttons.button(label=action["label"], action=action["action"])
    return {"tag": "column_set", "columns": [{
        "tag": "column", "direction": "horizontal", "elements": buttons._body_elements,
    }]}


def build_issue_list_card(
    issues: list[dict],
    site_name: Optional[str] = None,
    title: str = "Jira 事项列表",
    jql_url: Optional[str] = None,
    jira_url: str = "",
    total: Optional[int] = None,
    view_links: Optional[dict[str, str]] = None,
    show_related: bool = False,
    group_by_status: bool = False,
    compact: bool = False,
) -> dict:
    """
    构建事项列表卡片

    参数:
        issues: Jira 事项列表
        site_name: 站点名称（可选）
        title: 卡片标题
        jql_url: Jira JQL 搜索链接（可选，会在底部添加按钮）
        jira_url: Jira 浏览器地址，提供时事项编号可点击
        total: 查询匹配总数，而非当前页条数
        view_links: 其他列表入口，按钮文字到 Jira 筛选链接
        show_related: 在搜索结果中提供真实关联事项查询入口
        group_by_status: 按实际状态归类本次展示的事项，保持各组首次出现及组内顺序
        compact: 搜索表单共用卡片时压缩标题及操作布局，保留全部事项和操作
    """
    header_title = f"[{site_name}] {title}" if site_name else title
    card = new_card().header(title=header_title, template="blue")

    if not issues:
        card = card.markdown("暂无匹配的事项。")
        if not jql_url and not view_links:
            return card.build().data

    max_show = 20
    for i, (heading, issue) in enumerate(_issue_list_rows(issues[:max_show], group_by_status), 1):
        fields = issue.get("fields", {})
        key = issue.get("key", "")
        summary = fields.get("summary") or "无标题"
        status = (fields.get("status") or {}).get("name") or "未知"
        priority = fields.get("priority", {}) or {}
        priority_name = priority.get("name", "")
        p_str = _format_priority(priority_name) or "未设置"
        browse_url = issue_browse_url(jira_url, key)
        key_text = f"[{key}]({browse_url})" if browse_url else f"**{key}**"
        text = (
            f"{heading}{i}. {key_text}\n"
            f"{_escape_card_markdown(_truncate(summary, 40 if compact else 80))}\n"
            f"状态：{_escape_card_markdown(status)} ｜ 优先级：{_escape_card_markdown(p_str)}"
        )
        card = card.markdown(text)
        actions = [{"label": "查看详情", "action": {"type": "view_issue", "issue_key": key}}]
        if show_related:
            actions.append({"label": "查看关联事项", "action": {"type": "related_issues", "issue_key": key}})
        if compact:
            card = card.raw(_compact_issue_actions(actions))
        else:
            card = card.buttons(actions).divider()

    explicit_total = total is not None
    total = len(issues) if total is None else total
    shown = min(len(issues), max_show)
    remaining = total - shown
    if remaining > 0:
        card = card.markdown(f"\n*还有 {remaining} 项，请在 Jira 中查看*")

    links = {"在 Jira 中查看全部": jql_url} if jql_url else {}
    links.update(view_links or {})
    if links:
        buttons = [new_card().button(label=label, url=url, style="primary" if url == jql_url else "default")
                   for label, url in links.items()]
        card = card.raw({
            "tag": "column_set",
            "flex_mode": "flow",
            "columns": [{"tag": "column", "elements": button._body_elements} for button in buttons],
        })

    hint = "点击编号打开 Jira，点击“查看详情”在飞书查看" if jira_url else "点击“查看详情”在飞书查看"
    count = f"共 {total} 项，展示 {shown} 项" if explicit_total else f"共 {total} 项"
    if group_by_status and shown:
        count += "，分组数量仅统计本次展示"
    card = card.note([
        {"tag": "plain_text", "content": f"{count} | {hint}"}
    ])

    return card.build().data


def build_status_transition_card(
    issue_key: str,
    current_status: str,
    summary: str,
    transitions: list[dict],
) -> dict:
    """构建状态流转选择卡片

    Args:
        issue_key: Jira 事项 Key
        current_status: 当前状态
        summary: 事项标题
        transitions: 可用的流转列表，每项包含 id 和 name

    Returns:
        飞书卡片数据
    """
    card = (
        new_card()
        .header(
            title=f"🔄 变更状态 · {issue_key}",
            template="blue",
        )
        .markdown(
            f"**{issue_key}** {summary}\n"
            f"当前状态：**{current_status}**\n\n"
            f"请选择目标状态："
        )
    )

    if not transitions:
        card = card.markdown("⚠️ 当前没有可用的状态流转。")
        return card.build().data

    # 每个流转作为一个按钮，一列一个
    buttons = []
    for t in transitions:
        tid = t.get("id", "")
        tname = t.get("name", "未知")
        btn = new_card().button(
            label=tname,
            action={"type": "transition_issue", "issue_key": issue_key, "transition_id": tid},
        )
        buttons.append({"tag": "column", "elements": btn._body_elements})

    card = card.raw({
        "tag": "column_set",
        "flex_mode": "flow",
        "columns": buttons,
    })

    card = card.note([
        {"tag": "plain_text", "content": "点击对应状态即可执行流转"}
    ])

    return card.build().data


def build_notification_card(
    event_type: str,
    issue: dict,
    site_name: Optional[str] = None,
    changelog: Optional[dict] = None,
    comment: Optional[dict] = None,
) -> dict:
    """
    构建 Jira 变更通知卡片
    """
    fields = issue.get("fields", {})
    key = issue.get("key", "")
    summary = fields.get("summary", "无标题")
    status = fields.get("status", {}).get("name", "未知")
    reporter = fields.get("reporter", {}).get("displayName", "未知")

    # 标题
    event_labels = {
        "jira:issue_created": "🆕 新事项",
        "jira:issue_updated": "🔄 事项更新",
        "jira:comment_created": "💬 新评论",
    }
    event_label = event_labels.get(event_type, "📋 事项通知")
    header_title = f"{event_label} · {key}"
    if site_name:
        header_title = f"[{site_name}] {header_title}"

    card = new_card().header(title=header_title, template="blue")

    # 基础信息
    card = card.markdown(
        f"**{key}** {summary}\n"
        f"状态：**{status}** ｜ 报告人：{reporter}"
    )

    # 变更详情（issue_updated 时）
    if changelog:
        items = changelog.get("items", [])
        if items:
            change_lines = ["**变更内容：**"]
            for item in items[:5]:
                field = item.get("field", "")
                from_str = item.get("fromString", "")
                to_str = item.get("toString", "")
                if from_str and to_str:
                    change_lines.append(
                        f"• **{field}**: ~~{from_str}~~ → **{to_str}**"
                    )
                elif to_str:
                    change_lines.append(f"• **{field}** → **{to_str}**")
            if len(items) > 5:
                change_lines.append(f"*...还有 {len(items) - 5} 项变更*")
            card = card.markdown("\n".join(change_lines))
            card = card.divider()

    # 评论内容（comment_created 时）
    if comment:
        author = comment.get("author", {}).get("displayName", "未知")
        body = _extract_text_from_jira_doc(comment.get("body", ""))
        card = card.markdown(
            f"**{author}** 评论：\n{_truncate(body, 500)}"
        )
        card = card.divider()

    # 按钮（self 在 issue 顶层，不在 fields 里）
    issue_self = issue.get("self", "") or fields.get("self", "")
    base_url = issue_self.split("/rest/api/")[0] if issue_self else ""
    browse_url = f"{base_url}/browse/{key}" if base_url else ""

    btn1 = new_card().button(
        label="查看详情",
        action={"type": "view_issue", "issue_key": key},
        style="primary",
    )
    btn2 = new_card().button(
        label="在 Jira 中打开",
        url=browse_url,
        style="default",
    )
    card = card.raw({
        "tag": "column_set",
        "flex_mode": "flow",
        "columns": [
            {"tag": "column", "elements": btn1._body_elements},
            {"tag": "column", "elements": btn2._body_elements},
        ],
    })

    return card.build().data


def build_daily_summary_card(
    report_name: str,
    site_name: Optional[str],
    issues: list[dict],
    date_str: str,
) -> dict:
    """
    构建每日汇总报告卡片

    按状态对事项分组，展示统计数字和列表。
    """
    header_title = f"📊 {report_name}"
    if site_name:
        header_title = f"[{site_name}] {header_title}"

    card = new_card().header(title=header_title, template="blue")
    card = card.markdown(f"**日期：**{date_str}")
    card = card.divider()

    # 按状态分组
    groups: dict[str, list[dict]] = {}
    for issue in issues:
        fields = issue.get("fields", {})
        status = fields.get("status", {}).get("name", "其他")
        if status not in groups:
            groups[status] = []
        groups[status].append(issue)

    # 统计概览
    total = len(issues)
    status_icons = {
        "待办": "🔴",
        "进行中": "🟡",
        "已完成": "✅",
        "关闭": "✅",
        "已解决": "✅",
    }
    summary_parts = [f"📈 **总览**（共 {total} 项）"]
    for status, items in sorted(groups.items()):
        icon = status_icons.get(status, "📋")
        summary_parts.append(f"  {icon} {status}：{len(items)} 项")

    card = card.markdown("\n".join(summary_parts))
    card = card.divider()

    # 按组展示事项
    status_order = ["待办", "进行中", "已完成", "已解决", "关闭", "其他"]
    for status in status_order:
        items = groups.get(status, [])
        if not items:
            continue
        icon = status_icons.get(status, "📋")
        lines = [f"**{icon} {status}**"]
        for item in items[:5]:  # 每组最多 5 条
            fields = item.get("fields", {})
            key = item.get("key", "")
            summary = fields.get("summary", "")
            assignee = fields.get("assignee") or {}
            assignee_name = assignee.get("displayName", "")
            priority = fields.get("priority", {}) or {}
            p_name = priority.get("name", "")
            p_str = _format_priority(p_name)

            line = f"  {key} {_truncate(summary, 60)}"
            if p_str:
                line += f" {p_str}"
            if assignee_name:
                line += f" {assignee_name}"
            lines.append(line)

        if len(items) > 5:
            lines.append(f"  *...还有 {len(items) - 5} 项*")

        card = card.markdown("\n".join(lines))

    # 按钮
    card = card.button(
        label="在 Jira 中查看全部",
        action={"type": "view_all", "report": report_name},
        style="primary",
    )

    card = card.note([
        {"tag": "plain_text",
         "content": f"Jira Agent · 自动报告 · {date_str}"}
    ])

    return card.build().data
