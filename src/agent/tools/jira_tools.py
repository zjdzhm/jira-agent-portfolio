"""
Jira 工具集
通过 @registry.register 注册为 Agent 工具。
每个工具从 **context 接收注入依赖：jira_client, user_name 等。
返回精简结构化数据，供 LLM 直接消费。
"""

import asyncio
import logging
import re
from typing import Optional
from urllib.parse import urlsplit

from src.agent.attachments import (
    AttachmentPlan,
    cleanup_attachments,
    prepare_attachments,
    upload_small_attachments,
)
from src.agent.assignees import find_assignee, validate_assignee
from src.agent.tool_registry import registry
from src.card_templates import build_issue_card, build_my_issues_card, issue_browse_url
from src.feishu_client import parse_document_url
from src.nextcloud_client import NextcloudClientError, NextcloudMaterialNotFound
from src.plugin_client import PluginJiraClientError
from src.site_directory import SiteDirectoryError, build_material_customer_path
from src.material_transfer import read_material_issue

logger = logging.getLogger(__name__)
PRD_PROJECT_KEY = "INSPREQ"
_PENDING_CREATION_TEXT = "上次建单提交结果仍待核对，本次未再次提交。可以继续修改草稿；请管理员核对 Jira 后恢复提交。"

# 查询列表类工具默认/最大返回条数
DEFAULT_LIMIT = 10
MAX_LIMIT = 50

# 列表展示字段
_LIST_FIELDS = "summary,status,priority,assignee,updated"


def _issue_summary(issue: dict) -> dict:
    """从 Jira issue dict 提取精简信息"""
    fields = issue.get("fields") or {}
    assignee = fields.get("assignee") or {}
    return {
        "key": issue.get("key", ""),
        "summary": fields.get("summary", ""),
        "status": (fields.get("status") or {}).get("name", ""),
        "priority": (fields.get("priority") or {}).get("name", ""),
        "assignee": assignee.get("displayName", "未分配"),
    }


def _clean_acceptance_value(value, max_length: int = 200) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:max_length]


def _format_acceptance(
    summary: str, description: str, version: str, customer_abbr: str,
    problem_summary: str, device_no: str,
) -> tuple[str, str]:
    values = [
        ("版本号", _clean_acceptance_value(version)),
        ("客户简称", _clean_acceptance_value(customer_abbr)),
        ("问题简述", _clean_acceptance_value(problem_summary, 500)),
        ("设备编号", _clean_acceptance_value(device_no)),
    ]
    present = [(label, value) for label, value in values if value]
    if not present:
        return summary, description
    formatted_summary = "+".join(value for _, value in present)
    acceptance = "\n".join(f"{label}：{value}" for label, value in present)
    body = f"产品验收信息：\n{acceptance}"
    if description.strip():
        body = f"{body}\n\n问题描述：\n{description.strip()}"
    return formatted_summary, body


@registry.register(
    name="search_issues",
    description=(
        "按 JQL 或自然语言关键词搜索 Jira 事项。"
        "返回匹配事项列表（编号、标题、状态、经办人）。"
        "例：'summary ~ \"登录\" ORDER BY updated DESC'，或直接传关键词'登录'。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "JQL 查询语句，或自然语言关键词（会自动转为 summary 模糊搜索）",
            },
            "limit": {
                "type": "integer",
                "description": "最大返回条数（默认 10，最大 50）",
                "default": 10,
            },
        },
        "required": ["query"],
    },
)
async def search_issues(query: str, limit: int = DEFAULT_LIMIT, **context) -> dict:
    """搜索事项

    :param query: JQL 查询语句或关键词
    :param limit: 最大返回条数
    """
    jira_client = context["jira_client"]
    user_name = context.get("user_name")

    # 非 JQL（无 =、~、AND、OR、ORDER 等操作符）→ 转 summary 模糊搜索
    upper = query.upper()
    if not any(op in upper for op in ("=", "~", "AND", "OR", "ORDER", "IS")):
        query = f'summary ~ "{query}" ORDER BY updated DESC'

    try:
        result = jira_client.jql(
            query,
            fields=_LIST_FIELDS,
            limit=min(limit or DEFAULT_LIMIT, MAX_LIMIT),
            user_name=user_name,
        )
    except Exception as e:
        logger.error("search_issues failed: %s", e)
        return {"error": f"搜索失败: {e}"}

    issues = result.get("issues") or []
    return {
        "total": result.get("total", len(issues)),
        "issues": [_issue_summary(i) for i in issues],
    }


@registry.register(
    name="get_issue",
    description=(
        "获取事项详情（编号、标题、状态、经办人、优先级、描述、最近评论）。"
        "事项编号形如 PROJ-123。"
    ),
)
async def get_issue(issue_key: str, **context) -> dict:
    """获取事项详情

    :param issue_key: 事项编号，如 PROJ-123
    """
    jira_client = context["jira_client"]
    try:
        issue = jira_client.get_issue_fields(issue_key)
    except Exception as e:
        logger.error("get_issue failed for %s: %s", issue_key, e)
        return {"error": f"获取事项 {issue_key} 失败: {e}"}

    # get_issue_fields 返回的就是 fields 字典本身（无外层 envelope）
    fields = issue or {}
    assignee = fields.get("assignee") or {}
    comments = fields.get("comment") or {}
    comment_items = comments.get("comments") or []

    return {
        "key": issue_key,
        "summary": fields.get("summary", ""),
        "status": (fields.get("status") or {}).get("name", ""),
        "priority": (fields.get("priority") or {}).get("name", ""),
        "assignee": assignee.get("displayName", "未分配"),
        "reporter": (fields.get("reporter") or {}).get("displayName", ""),
        "description": (fields.get("description") or "")[:500],
        "comments": [
            {
                "author": (c.get("author") or {}).get("displayName", ""),
                "body": (c.get("body") or "")[:200],
            }
            for c in comment_items[-3:]  # 最近 3 条
        ],
    }


@registry.register(
    name="get_issue_status",
    description="快速查询事项的当前状态。事项编号形如 PROJ-123。",
)
async def get_issue_status(issue_key: str, **context) -> dict:
    """查询事项状态

    :param issue_key: 事项编号，如 PROJ-123
    """
    jira_client = context["jira_client"]
    try:
        issue = jira_client.get_issue_fields(issue_key)
    except Exception as e:
        logger.error("get_issue_status failed for %s: %s", issue_key, e)
        return {"error": f"获取事项 {issue_key} 状态失败: {e}"}

    # get_issue_fields 返回的就是 fields 字典本身（无外层 envelope）
    fields = issue or {}
    return {
        "key": issue_key,
        "summary": fields.get("summary", ""),
        "status": (fields.get("status") or {}).get("name", ""),
    }


async def _send_my_issues_card(result: dict, site: Optional[dict], context: dict) -> dict:
    feishu, chat_id = context.get("feishu_client"), context.get("chat_id")
    if not feishu or not chat_id:
        return {"card_sent": False}
    try:
        card = build_my_issues_card(result, site_name=(site or {}).get("name"))
        await asyncio.to_thread(
            feishu.send_card, chat_id, card,
            receive_id_type="open_id" if chat_id.startswith("ou_") else "chat_id",
        )
        return {"card_sent": True}
    except Exception as exc:
        logger.warning("My issues card delivery failed: %s", exc)
        return {"card_sent": False, "card_error": "卡片发送失败，请根据查询结果和链接回复用户"}


@registry.register(
    name="get_my_issues",
    description=(
        "查询当前用户的 Jira 事项并发送带链接的列表卡片。默认未解决（含待现场验证），"
        "按 P0 至 P4、同优先级更新时间倒序。用户询问自己的事项或任务时使用；"
        "指定已解决或全部时设置 view。card_sent=true 表示卡片已发送，只需简短说明，勿重复列出。"
    ),
)
async def get_my_issues(limit: int = 20, view: str = "unresolved", **context) -> dict:
    """查询我的事项

    :param limit: 最大返回条数
    :param view: unresolved 未解决（默认），resolved 已解决，all 全部
    """
    jira_client = context["jira_client"]
    user_name = context.get("user_name")
    if not user_name:
        return {"error": "无法识别当前用户的 Jira 账号，请先通过邮箱完成映射"}

    try:
        site_config, chat_id = context.get("site_config"), context.get("chat_id")
        site = site_config.get_site_by_chat(chat_id) if site_config and chat_id else None
        result = await asyncio.to_thread(
            jira_client.get_my_issues, user_name=user_name, limit=limit, view=view,
            project_keys=(site or {}).get("jira_project_keys", ""),
        )
    except Exception as e:
        logger.error("get_my_issues failed: %s", e)
        return {"error": f"查询我的事项失败: {e}"}

    delivery = await _send_my_issues_card(result, site, context)
    issues = [{**_issue_summary(issue), "url": issue_browse_url(result["jira_url"], issue["key"])}
              for issue in result["issues"]]
    return {**result, "issues": issues, **delivery}


@registry.register(
    name="get_issue_comments",
    description="获取事项的评论列表。事项编号形如 PROJ-123。",
)
async def get_issue_comments(issue_key: str, **context) -> dict:
    """获取事项评论

    :param issue_key: 事项编号，如 PROJ-123
    """
    jira_client = context["jira_client"]
    try:
        comments = jira_client.get_comments(issue_key)
    except Exception as e:
        logger.error("get_issue_comments failed for %s: %s", issue_key, e)
        return {"error": f"获取事项 {issue_key} 评论失败: {e}"}

    return {
        "key": issue_key,
        "total": len(comments),
        "comments": [
            {
                "author": (c.get("author") or {}).get("displayName", ""),
                "created": c.get("created", ""),
                "body": (c.get("body") or "")[:300],
            }
            for c in comments
        ],
    }


@registry.register(
    name="add_comment",
    description=(
        "向事项添加评论，以当前用户身份发布。事项编号形如 PROJ-123。"
        "添加前必须向用户确认评论内容。"
    ),
)
async def add_comment(issue_key: str, comment: str, **context) -> dict:
    """添加评论

    :param issue_key: 事项编号，如 PROJ-123
    :param comment: 评论内容
    """
    jira_client = context["jira_client"]
    user_name = context.get("user_name")
    if not user_name:
        return {"error": "无法识别当前用户的 Jira 账号，请先通过邮箱完成映射"}

    try:
        jira_client.add_comment(issue_key, comment, user_name=user_name)
    except Exception as e:
        logger.error("add_comment failed for %s: %s", issue_key, e)
        return {"error": f"添加评论失败: {e}"}

    return {"result": f"已向 {issue_key} 添加评论"}


@registry.register(
    name="get_transitions",
    description=(
        "查询事项当前状态下可执行的状态流转列表及解决结果选项。"
        "所有 done 状态（含待现场验证）及字段配置要求必填的流转，resolution_required 为 true，"
        "须由用户选择解决结果，不能自行猜测。"
        "resolution_error 表示该流转的解决结果选项查询失败，不影响其他不需要解决结果的流转。"
        "执行流转前先调用本工具。事项编号形如 PROJ-123。"
    ),
)
async def get_transitions(issue_key: str, **context) -> dict:
    """查询可用状态流转

    :param issue_key: 事项编号，如 PROJ-123
    """
    jira_client = context["jira_client"]
    user_name = context.get("user_name")
    try:
        transitions = jira_client.get_transitions(
            issue_key, user_name=user_name,
        )
    except Exception as e:
        logger.error("get_transitions failed for %s: %s", issue_key, e)
        return {"error": f"获取 {issue_key} 状态流转失败: {e}"}

    return {
        "key": issue_key,
        "transitions": [
            {
                "id": t.get("id", ""),
                "name": t.get("name", ""),
                "to": t.get("to", t.get("toStatusName", "")),
                "resolution_required": t.get("resolution_required", False),
                "resolution_error": t.get("resolution_error", ""),
                "resolutions": t.get("resolutions", []),
            }
            for t in transitions
        ],
    }


@registry.register(
    name="transition_issue",
    description=(
        "执行事项状态流转。先调用 get_transitions 确认可用的流转名称，"
        "并向用户确认后再执行。事项编号形如 PROJ-123。"
        "目标属于 done（包括待现场验证）或 resolution_required 为 true 时必须传 resolution，"
        "使用用户选择的解决结果 ID。"
    ),
)
async def transition_issue(issue_key: str, transition_name: str,
                           resolution: str = "", **context) -> dict:
    """执行状态流转

    :param issue_key: 事项编号，如 PROJ-123
    :param transition_name: 流转名称（来自 get_transitions）
    :param resolution: 解决结果 ID，来自 get_transitions 的 resolutions；目标为 done（含待现场验证）或标记必填时必须填写
    """
    jira_client = context["jira_client"]
    user_name = context.get("user_name")
    if not user_name:
        return {"error": "无法识别当前用户的 Jira 账号，请先通过邮箱完成映射"}

    # 按名称查流转 ID
    try:
        transitions = jira_client.get_transitions(
            issue_key, user_name=user_name,
        )
    except Exception as e:
        logger.error("transition lookup failed for %s: %s", issue_key, e)
        return {"error": f"获取 {issue_key} 状态流转失败: {e}"}

    wanted = (transition_name or "").strip().lower()
    matched = None
    for t in transitions:
        if (t.get("name") or "").strip().lower() == wanted:
            matched = t
            break
    if matched is None:
        available = "、".join(
            t.get("name", "") for t in transitions
        ) or "无"
        return {
            "error": (
                f"流转 '{transition_name}' 不存在，当前可用流转: {available}"
            ),
        }

    try:
        jira_client.transition_issue(
            issue_key, matched.get("id"), user_name=user_name,
            resolution=resolution,
        )
    except Exception as e:
        logger.error("transition_issue failed for %s: %s", issue_key, e)
        return {"error": f"执行流转失败: {e}"}

    return {"result": f"{issue_key} 已流转为: {matched.get('to') or transition_name}"}


@registry.register(
    name="list_projects",
    description=(
        "列出 Jira 中用户可访问的项目（编号、名称）。"
        "用户要求查看或改选项目时调用；普通建单未指定项目时默认 SMTAOITS，后续可改选其他项目；PRD 建单固定 INSPREQ。"
    ),
)
async def list_projects(**context) -> dict:
    """列出项目"""
    jira_client = context["jira_client"]
    try:
        projects = jira_client.list_projects()
    except Exception as e:
        logger.error("list_projects failed: %s", e)
        return {"error": f"获取项目列表失败: {e}"}
    return {"projects": projects}


@registry.register(
    name="get_create_metadata",
    description=(
        "获取项目创建事项的完整字段元数据：每个问题类型的必填和可选字段、"
        "字段类型以及枚举字段的合法选项值（含级联字段，格式'父级 / 子级'）。"
        "是否必填以当前问题类型的 required 为准，不能由默认值是否为空推断。"
        "字段带 allowedValuesError 表示选项查询失败，不能据此声称选项不存在或让必填字段留空。"
        "只追问缺失或无效的必填项；可选项未提供就略过，已提供则提交，不额外确认。"
        "description 的 defaultValue 仅为排版模板，不将模板条目作为必填项逐项追问。"
        "每次开始另一张工单都先调用本工具，重新进入当前建单流程，不能只沿用上一张工单的历史元数据。"
        "同一份草稿的后续补充和修改可复用已取得的字段。"
        "参数 project_key 形如 SMTAOITS。"
        "普通建单按用户最新选择的项目查询，未指定时默认 SMTAOITS；PRD 建单固定 INSPREQ。不能因历史文档链接改项目。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "project_key": {
                "type": "string",
                "description": "项目 Key，如 SMTAOITS",
            },
        },
        "required": ["project_key"],
    },
)
async def get_create_metadata(project_key: str, **context) -> dict:
    """获取创建元数据

    :param project_key: 项目 Key，如 SMTAOITS
    """
    jira_client = context["jira_client"]
    try:
        meta = jira_client.get_create_metadata(project_key)
    except Exception as e:
        logger.error("get_create_metadata failed for %s: %s", project_key, e)
        return {"error": f"获取项目 {project_key} 创建元数据失败: {e}"}

    # 绑定群推荐现场：当前群绑定到某个站点（现场）时，附加 recommended_site，
    # 引导用户填写测试现场时默认推荐该值（用户可更改）
    # 数据源：Redis 中的站点配置（SiteConfig，管理后台维护）
    site_config = context.get("site_config")
    chat_id = context.get("chat_id")
    if site_config and chat_id:
        try:
            site = site_config.get_site_by_chat(chat_id)
        except Exception as e:
            logger.warning("get_site_by_chat(%s) failed: %s", chat_id, e)
        else:
            if site and site.get("jira_field_value"):
                meta["recommended_site"] = site.get("jira_field_value")
    return meta


@registry.register(
    name="cancel_issue_creation",
    description=(
        "放弃整次建单并清除当前会话的建单状态及候选附件，仅在用户本轮明确要求放弃整个草稿时执行。"
        "这不是问答或编辑工具：询问如何取消只回答方法；撤销标题等字段修改只调整字段；"
        "排除附件保留建单；否定取消不执行。上述情况和对象不明确时都禁止调用本工具。"
        "按上下文语义识别意图，支持错字、拼音，不要求固定话术或额外确认。"
        "不删除已创建工单、不停止已入队材料任务；本轮不要同时调用其他操作。"
    ),
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
)
async def cancel_issue_creation(**context) -> dict:
    """复用本会话状态清理；取消结果不能由模型的文字回复代替。"""
    manager = context.get("create_flow_manager")
    open_id, chat_id = context.get("open_id"), context.get("chat_id")
    if manager is None or not open_id or not chat_id:
        return {"error": "无法读取当前建单会话，本次未执行取消。"}
    try:
        pending = await asyncio.to_thread(manager.get_submission, open_id, chat_id)
    except Exception:
        return {"error": "无法核对建单提交状态，本次未执行取消。"}
    record = await asyncio.to_thread(manager.get, open_id, chat_id) or {}
    if record.get("status") == "created":
        # 历史成功记录不是当前草稿；保留编号供后续查询和补材料。
        try:
            await asyncio.to_thread(manager.save_attachment_candidates, open_id, chat_id, [])
        except Exception:
            return {"error": "创建状态清理失败，请稍后重试取消。"}
        previous_issue = record.get("issue_key") or "历史已创建工单"
        notice = "上次提交仍需核对 Jira；取消草稿不会撤回已发出的请求。" if pending else ""
        return {"cancelled": True, "result": f"已取消当前未提交的建单。{previous_issue} 不受影响。{notice}"}
    if await asyncio.to_thread(manager.clear, open_id, chat_id) is not True:
        return {"error": "创建状态清理失败，请稍后重试取消。"}
    if pending:
        return {"cancelled": True, "result": "已放弃当前草稿并停止未完成提醒。上次提交仍需核对 Jira；取消草稿不会撤回已发出的请求。"}
    return {"cancelled": True, "result": "已取消本次创建。"}


_MAX_MATERIAL_URL_LENGTH = 2048


def _creation_fields(metadata: dict, project_key: str, issue_type: str) -> list[dict] | None:
    if not isinstance(metadata, dict) or metadata.get("project_key") != project_key:
        return None
    types = metadata.get("issuetypes")
    if not isinstance(types, list):
        return None
    selected = next((item for item in types if isinstance(item, dict)
                     and item.get("name") == issue_type), None)
    fields = selected.get("fields") if selected else None
    if not isinstance(fields, list) or not fields or any(
        not isinstance(field, dict) or not isinstance(field.get("id"), str)
        or not field["id"] for field in fields
    ):
        return None
    return fields


def _has_field_value(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None and value != [] and value != {}


def _field_default(value):
    """只采用可转换成现有插件入参的默认值，不猜测只有 ID 的选项。"""
    if isinstance(value, dict):
        name = value.get("value") or value.get("name")
        child = value.get("child")
        if child:
            child_name = _field_default(child)
            return f"{name} / {child_name}" if name and child_name else None
        return name
    if isinstance(value, list):
        defaults = [_field_default(item) for item in value]
        return defaults if all(_has_field_value(item) for item in defaults) else None
    return value


def _required_field_error(field: dict, value) -> str:
    if not _has_field_value(value):
        return "必填字段未提供"
    if field.get("allowedValuesError"):
        return field["allowedValuesError"]
    allowed = field.get("allowedValues")
    if allowed is None:
        return ""
    choices = value if isinstance(value, list) else [value]
    if field.get("type") == "array" and isinstance(value, str):
        choices = re.split(r"[,，]", value)
    if any(not isinstance(choice, str) or choice.strip() not in allowed for choice in choices):
        return "值不在当前问题类型的可选范围内，请使用实际选项"
    return ""


def _validate_create_fields(fields: list[dict], primary: dict, extra: dict) -> list[dict]:
    """可选值原样提交；必填默认值补入请求，所有必填错误一次返回。"""
    by_id = {field["id"]: field for field in fields}
    aliases = {"affectedVersions": "versions"}
    errors = [{"id": key, "reason": "未知字段 ID，请按当前创建元数据传参"}
              for key in extra if aliases.get(key, key) not in by_id]
    for field in fields:
        if field.get("required") is not True:
            continue
        field_id = field["id"]
        target = primary if field_id in primary else extra
        value = target.get(field_id)
        if field_id == "versions" and not _has_field_value(value):
            value = extra.get("affectedVersions")
        if not _has_field_value(value):
            value = _field_default(field.get("defaultValue"))
            if _has_field_value(value):
                target[field_id] = value
        reason = _required_field_error(field, value)
        if reason:
            error = {"id": field_id, "name": field.get("name", field_id), "reason": reason}
            if "allowedValues" in field:
                error["allowedValues"] = field["allowedValues"]
            errors.append(error)
    return errors


async def _check_create_fields(project_key: str, issue_type: str, primary: dict,
                               extra: dict, context: dict) -> dict:
    metadata = context.get("create_metadata")
    fields = _creation_fields(metadata, project_key, issue_type)
    if fields is None:
        try:
            metadata = await asyncio.to_thread(context["jira_client"].get_create_metadata, project_key)
        except Exception as exc:
            logger.warning("Create metadata lookup failed for %s: %s", project_key, exc)
            return {"error": "创建字段暂时无法读取，本次未创建工单，请稍后重试"}
        fields = _creation_fields(metadata, project_key, issue_type)
    if fields is None:
        return {"error": f"未取得项目 {project_key} 的 {issue_type} 创建字段，请重新查询项目和问题类型"}
    errors = _validate_create_fields(fields, primary, extra)
    if not errors:
        return {}
    details = "；".join(f"{item.get('name', item['id'])}：{item['reason']}" for item in errors)
    return {"error": f"本次未创建工单，请一次修正以下字段：{details}", "field_errors": errors}


def _normalize_material_url(material_url: str) -> tuple[str, str]:
    """规范用户提供的材料链接；不访问链接，也不限制所属域名。"""
    url = str(material_url or "").strip()
    if not url:
        return "", ""
    if len(url) > _MAX_MATERIAL_URL_LENGTH:
        return "", "材料链接过长"
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return "", "材料链接必须是有效的 HTTP/HTTPS 地址"
    except ValueError:
        return "", "材料链接格式无效"
    return url, ""


def _append_material_url(description: str, material_url: str) -> str:
    if not material_url or material_url in description:
        return description
    prefix = f"{description.rstrip()}\n\n" if description.strip() else ""
    return f"{prefix}数据所在网盘位置：{material_url}"


def _resolve_material_context(context: dict) -> tuple[object, str, str]:
    client = context.get("nextcloud_client")
    if not client or not client.enabled:
        return None, "", "Nextcloud 服务账号未配置完整"
    site_config = context.get("site_config")
    chat_id = context.get("chat_id")
    site = site_config.get_site_by_chat(chat_id) if site_config and chat_id else None
    site_name = str((site or {}).get("name") or "").strip()
    if not site_name:
        return None, "", "当前飞书群未绑定有效站点"
    feishu_client = context.get("feishu_client")
    open_id = str(context.get("open_id") or "").strip()
    if not feishu_client or not open_id:
        return None, "", "缺少飞书发起人信息"
    department_names = feishu_client.get_user_department_names(open_id)
    try:
        customer_path = build_material_customer_path(department_names, site_name)
    except SiteDirectoryError as exc:
        return None, "", str(exc)
    return client, customer_path, ""


async def _provision_large_material(
    issue_key: str, description: str, context: dict,
) -> tuple[str, str]:
    try:
        client, customer_path, error = _resolve_material_context(context)
    except Exception as exc:
        logger.warning("Resolve Nextcloud material context failed: %s", exc)
        return "", "读取站点或用户映射失败"
    if error:
        return "", error
    try:
        material = await asyncio.to_thread(
            client.create_issue_material, customer_path, issue_key,
        )
    except NextcloudClientError as exc:
        logger.warning("Provision Nextcloud material for %s failed: %s", issue_key, exc)
        return "", str(exc)
    updated_description = _append_material_url(description, material.internal_url)
    errors = []
    try:
        await asyncio.to_thread(
            context["jira_client"].update_issue_description,
            issue_key,
            updated_description,
        )
    except Exception as exc:
        logger.warning("Write material link for %s failed: %s", issue_key, exc)
        errors.append("Nextcloud 目录已创建，但 Jira 描述链接回写失败")
    return material.internal_url, "；".join(errors)


async def _enqueue_large_materials(
    issue_key: str, description: str, sources: list[dict], context: dict,
) -> tuple[str, str]:
    queue = context.get("material_transfer_queue")
    if queue is None:
        cleanup_attachments(sources)
        return "", "大附件后台转存服务未初始化"
    try:
        _, customer_path, error = await asyncio.to_thread(
            _resolve_material_context, context,
        )
        if error:
            raise NextcloudClientError(error)
        job_id = await asyncio.to_thread(queue.enqueue, {
            "issue_key": issue_key,
            "description": description,
            "customer_path": customer_path,
            "chat_id": str(context.get("chat_id") or ""),
            "open_id": str(context.get("open_id") or ""),
            "sources": [{key: value for key, value in source.items() if key != "path"}
                        for source in sources],
        })
        return job_id, ""
    except Exception as exc:
        logger.warning("Queue Nextcloud transfer for %s failed: %s", issue_key, exc)
        return "", str(exc)
    finally:
        cleanup_attachments(sources)


def _create_result_text(
    project_key: str, issuetype_name: str, issue_key: str, summary: str,
    uploaded: list[str], transferred: list[str], failed: list[str], skipped: list[str],
    material_url: str, material_error: str,
    queued: list[str], material_job_id: str,
) -> str:
    text = f"已在 {project_key} 创建 {issuetype_name} 事项 {issue_key}（标题: {summary}）"
    if uploaded:
        text += f"，已上传附件 {len(uploaded)} 个（{', '.join(uploaded)}）"
    if transferred:
        text += f"，已转存 Nextcloud {len(transferred)} 个（{', '.join(transferred)}）"
    if queued:
        text += f"，{len(queued)} 个大附件已进入后台自动转存"
        if material_job_id:
            text += f"（任务编号: {material_job_id}）"
    if skipped:
        text += f"，{len(skipped)} 个大附件由用户手动上传：{'、'.join(skipped)}"
    if failed:
        text += f"，但 {len(failed)} 个附件上传失败"
    if material_url:
        label = "材料内部链接" if "回写失败" in material_error else "材料链接已写入描述"
        text += f"，{label}：{material_url}"
    if material_error:
        text += f"，材料处理提示：{material_error}"
    return text


def _build_create_result(
    project_key: str, issuetype_name: str, issue_key: str, summary: str,
    attachment_plan: AttachmentPlan, uploaded: list[str],
    upload_failed: list[str], transferred: list[str], transfer_failed: list[str],
    skipped: list[str], material_url: str,
    material_error: str = "", queued: Optional[list[str]] = None,
    material_job_id: str = "",
) -> dict:
    queued = queued or []
    failed = [*attachment_plan.failed, *upload_failed, *transfer_failed]
    text = _create_result_text(
        project_key, issuetype_name, issue_key, summary,
        uploaded, transferred, failed, skipped, material_url,
        material_error, queued, material_job_id,
    )
    return {
        "result": text,
        "key": issue_key,
        "attachments_uploaded": uploaded,
        "attachments_transferred": transferred,
        "attachments_failed": failed,
        "attachments_skipped": skipped,
        "attachments_large": attachment_plan.large,
        "material_url": material_url,
        "material_error": material_error,
        "attachments_queued": queued,
        "material_job_id": material_job_id,
        "material_pending": bool(material_job_id),
    }


_ISSUE_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")


def _resolve_material_issue_key(issue_key: str, context: dict) -> str:
    key = str(issue_key or "").strip().upper()
    if not key:
        create_flow = context.get("create_flow_manager")
        if create_flow:
            record = create_flow.get(context.get("open_id"), context.get("chat_id")) or {}
            key = str(record.get("issue_key") or "").strip().upper()
    return key if _ISSUE_KEY_PATTERN.fullmatch(key) else ""


@registry.register(
    name="prepare_issue_material_upload",
    description=(
        "用户明确要求为已有 Jira 事项上传文件时，创建或准备该事项的 Nextcloud "
        "上传目录，把需要登录 Nextcloud 的内部链接写入 Jira 描述并返回。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "issue_key": {
                "type": "string",
                "description": "Jira 事项编号；未提供时使用当前会话最近创建的事项",
            },
        },
    },
)
async def prepare_issue_material_upload(issue_key: str = "", **context) -> dict:
    """为明确的“上传文件”请求准备 Nextcloud 入口。"""
    user_name = context.get("user_name")
    if not user_name:
        return {"error": "无法识别当前用户的 Jira 账号，请先通过邮箱完成映射"}
    key = _resolve_material_issue_key(issue_key, context)
    if not key:
        return {"error": "请提供 Jira 事项编号，例如 SMTAOITS-1234"}
    try:
        issue = await asyncio.to_thread(
            context["jira_client"].get_issue,
            key,
            fields="description",
            user_name=user_name,
        )
    except Exception as exc:
        logger.warning("Read issue %s before material provisioning failed: %s", key, exc)
        return {"error": f"无法读取 Jira 事项 {key}"}
    description = str(((issue or {}).get("fields") or {}).get("description") or "")
    internal_url, error = await _provision_large_material(
        key, description, context,
    )
    if not internal_url:
        return {"error": error or "Nextcloud 上传目录创建失败", "issue_key": key}
    return {
        "result": f"{key} 的材料目录已准备完成，内部链接：{internal_url}",
        "issue_key": key,
        "material_url": internal_url,
        "material_error": error,
    }


@registry.register(
    name="resolve_assignee",
    description=(
        "建单预览前查询经办人的真实 Jira 账号，支持姓名、账号、邮箱；query 只传人员称呼。"
        "姓名有错字、简称时返回真实近似候选；可结合语义改用拼音或部分姓名再次查询，不能编造账号。"
        "assignee 有值表示唯一精确匹配；否则请用户选择候选，保留其他草稿字段。"
        "预览展示姓名（账号），用户确认后 create_issue 使用该账号。"
    ),
)
async def resolve_assignee(query: str, **context) -> dict:
    """:param query: 经办人姓名、Jira 账号或邮箱"""
    if isinstance(query, str) and query.strip() in {"我", "自己", "我自己"}:
        query = context.get("user_name") or ""
    try:
        return await asyncio.to_thread(find_assignee, context["jira_client"], query)
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception:
        return {"error": "经办人查询暂时失败，请稍后重试，保留已填工单内容。"}


def _merge_components(extra_fields: Optional[dict], components: Optional[str]) -> dict:
    if extra_fields is not None and not isinstance(extra_fields, dict):
        raise ValueError("extra_fields 必须为字段 ID 到值的对象")
    fields = dict(extra_fields or {})
    # 兼容旧对话把模块放在顶层的工具调用，避免被 **context 静默吞掉。
    if components is not None:
        if not isinstance(components, str):
            raise ValueError("模块必须为名称字符串，多个名称用逗号分隔")
        if _has_field_value(fields.get("components")) and fields["components"] != components:
            raise ValueError("模块字段重复且值不一致，请保留一个已确认的模块选择")
        fields["components"] = components
    return {key: value for key, value in fields.items() if _has_field_value(value)}


@registry.register(
    name="create_issue",
    description=(
        "创建 Jira 事项，以当前用户身份创建。"
        "工具调用必须传 project_key、summary、issuetype_name；"
        "project_key 与最新元数据和确认预览一致；普通建单允许用户改选项目，PRD 建单固定 INSPREQ。"
        "实际业务字段是否必填以 get_create_metadata 返回的当前类型 required 为准。"
        "description、priority_name（来自元数据的合法值）、"
        "extra_fields（dict，key 为字段 id 如 customfield_10403，value 为字符串，"
        "级联字段用'父级 / 子级'格式）。"
        "模块必须传 extra_fields.components，值为模块名（多个用逗号分隔，如\"3D成像,SPC\"），"
        "必填模块值来自元数据 allowedValues；可选字段未提供就不传，已提供则提交，不额外追问或确认。"
        "影响版本传 extra_fields.versions，修复版本传 extra_fields.fixVersions，值用元数据中的版本名称，多个用逗号分隔。"
        "系统自动解析版本 ID，不需要查询其他工单或要求用户提供 ID；字段校验失败时先修正或询问，不用相同参数反复创建。"
        "assignee 使用 resolve_assignee 查询并在预览中确认的真实账号；不指定时默认为提交人自己。"
        "attachments 只传已预览确认的候选附件引用，如 [{\"ref\":\"批次:1\"}]，"
        "ref 来自 get_chat_history 或当前候选清单，原始文件信息由服务端获取。"
        "有候选附件时不能省略 attachments；用户明确不要附件或 PRD 建单本次未要求附件时传 []。"
        "PRD 建单未要求附件时不额外询问是否无附件，不自动携带旧候选清单；已要求附件时仍传已确认引用。"
        "达到附件上限的文件会在事项创建后进入后台任务；独立消息文件超过 100MB 时分片下载。"
        "文件夹整体进入 Nextcloud，内部文件直接下载且不按大小分别选择上传位置；转存到当前群绑定的 "
        "Nextcloud 客户目录 jira-{编号} 下；成功后把内部链接回写到 Jira 描述并通知当前群。"
        "访问和上传权限沿用 Nextcloud 目录现有配置，不额外授权。"
        "version、customer_abbr、problem_summary、device_no 为产品验收选填字段；"
        "只传对话中明确出现的字段，缺失字段直接跳过且不影响创建。"
        "创建前必须展示完整预览并得到确认；“确定创建”与“确认创建”等明确同义表达均有效。"
        "已提醒重复且用户仍确认时直接调用本工具，不重复预览或再次确认；草稿修改或字段校验需修正时才重新确认。"
        "基于 PRD 创建时固定使用检测产品（INSPREQ）项目，description 只写 1～3 句需求摘要，原链接由程序追加。"
        "PRD 最新草稿已展示且必填字段齐全时，按上下文理解用户的确定、确认、可以；同意且未修改就调用本工具，不重复询问。"
        "prd_url 原样使用用户提供的文档链接；仅有一个原链接时自动复用，成功后在标题下回写 jira：完整工单链接。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "project_key": {
                "type": "string",
                "description": "项目 Key，如 SMTAOITS",
            },
            "summary": {
                "type": "string",
                "description": "事项标题",
            },
            "issuetype_name": {
                "type": "string",
                "description": "问题类型名称，如'故障报告'（来自 get_create_metadata）",
            },
            "description": {
                "type": "string",
                "description": "事项描述（纯文本）；PRD 建单仅写 1～3 句简要说明，不展开章节、不填写链接",
            },
            "priority_name": {
                "type": "string",
                "description": "优先级名称，如'P1 - 重大故障/高优'（来自元数据的 allowedValues）",
            },
            "assignee": {
                "type": "string",
                "description": "resolve_assignee 查得并经预览确认的 Jira 用户名；不填默认提交人自己",
            },
            "extra_fields": {
                "type": "object",
                "description": "额外字段值，key 为元数据字段 id，value 为字符串；模块传 components，影响版本传 versions，修复版本传 fixVersions，均使用元数据中的名称。必填枚举来自 allowedValues，可选字段只提交用户已提供的值",
            },
            "attachments": {
                "type": "array",
                "description": "已确认的附件引用列表，仅传 ref；明确不上传附件或 PRD 建单本次未要求附件时传 []",
                "items": {
                    "type": "object",
                    "properties": {
                        "ref": {
                            "type": "string",
                            "maxLength": 64,
                            "description": "当前候选清单中的附件引用，不要自行生成",
                        },
                    },
                    "required": ["ref"],
                    "additionalProperties": False,
                },
            },
            "material_url": {
                "type": "string",
                "description": "用户已提供的 HTTP/HTTPS 材料链接（可选）",
            },
            "prd_url": {"type": "string", "description": "原 PRD 链接（选填），来自 read_feishu_document 的 url"},
            "version": {"type": "string", "description": "产品验收版本号（选填）；Jira 影响版本请传 extra_fields.versions"},
            "customer_abbr": {"type": "string", "description": "客户简称（选填）"},
            "problem_summary": {"type": "string", "description": "问题简述（选填）"},
            "device_no": {"type": "string", "description": "设备编号（选填）"},
        },
        "required": ["project_key", "summary", "issuetype_name"],
    },
)
async def create_issue(project_key: str, summary: str, issuetype_name: str,
                       description: str = "", priority_name: str = "",
                       assignee: str = "", extra_fields: Optional[dict] = None,
                       attachments: Optional[list] = None,
                       material_url: str = "",
                       version: str = "", customer_abbr: str = "",
                       problem_summary: str = "", device_no: str = "",
                       prd_url: str = "",
                       components: Optional[str] = None,
                       **context) -> dict:
    """创建事项

    :param project_key: 项目 Key，如 SMTAOITS
    :param summary: 事项标题
    :param issuetype_name: 问题类型名称，如'故障报告'
    :param description: 事项描述
    :param priority_name: 优先级名称
    :param assignee: 经办人用户名；未指定时默认提交人自己
    :param extra_fields: 自定义字段 {fieldId: 字符串值}
    :param attachments: 已确认的附件引用 [{ref}]；明确不上传时传 []
    :param material_url: 用户手动上传大附件后提供的 HTTP/HTTPS 链接
    :param version: 产品验收版本号（选填）
    :param customer_abbr: 产品验收客户简称（选填）
    :param problem_summary: 产品验收问题简述（选填）
    :param device_no: 产品验收设备编号（选填）
    :param prd_url: 本次 PRD 原链接（选填），创建成功后自动回写工单链接
    :param components: 兼容旧工具调用中的顶层模块名称，统一转入 extra_fields
    """
    jira_client = context["jira_client"]
    user_name = context.get("user_name")
    if not user_name:
        return {"error": "无法识别当前用户的 Jira 账号，请先通过邮箱完成映射"}
    try:
        original_attachments = _resolve_attachment_selection(attachments, context)
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception as exc:
        logger.warning("Read attachment candidates failed: %s", type(exc).__name__)
        return {"error": "附件清单暂时无法读取，本次未创建工单，请稍后重试"}

    # 不静默改项目，避免把其他项目的字段直接提交到检测产品项目。
    if prd_url and project_key != PRD_PROJECT_KEY:
        return {"error": "飞书文档建单必须使用 INSPREQ，请获取该项目字段并更新预览后确认创建"}
    summary, description = _format_acceptance(
        summary, description, version, customer_abbr, problem_summary, device_no,
    )
    prd = None
    # 历史文档只供 PRD 回写使用，不能把普通建单改成检测产品建单。
    if project_key == PRD_PROJECT_KEY and (prd_url or context.get("document_urls")):
        try:
            prd = await asyncio.to_thread(_prepare_prd_link, prd_url, context)
        except Exception as exc:
            return {"error": str(exc)}
        if prd_url:
            description = description.replace(prd_url, prd["url"])
        source = f"原 PRD：{prd['url']}"
        if source not in description:
            description = (description + "\n\n" + source).strip()
    try:
        submitted_fields = _merge_components(extra_fields, components)
    except ValueError as exc:
        return {"error": str(exc)}
    extra_assignee = submitted_fields.pop("assignee", "")
    if extra_assignee:
        if assignee and assignee != extra_assignee:
            return {"error": "经办人字段重复且值不一致，请保留一个已确认的经办人选择"}
        assignee = extra_assignee
    if isinstance(assignee, str) and assignee.strip() in {"我", "自己", "我自己"}:
        assignee = user_name
    if assignee and assignee != user_name:
        try:
            resolved = await asyncio.to_thread(validate_assignee, jira_client, project_key, assignee)
        except Exception:
            return {"error": "经办人暂时无法校验，本次未创建，请稍后重试，保留已填工单内容。"}
        if resolved.get("error"):
            return resolved
        assignee = resolved["assignee"]
    primary = {
        "project": project_key, "issuetype": issuetype_name, "summary": summary,
        "description": description, "priority": priority_name, "assignee": assignee or user_name,
        "reporter": user_name, "attachment": original_attachments,
    }
    field_error = await _check_create_fields(project_key, issuetype_name, primary, submitted_fields, context)
    if field_error:
        return field_error
    summary, description = primary["summary"], primary["description"]
    priority_name, assignee = primary["priority"], primary["assignee"]
    extra_fields = submitted_fields if submitted_fields or extra_fields is not None else None
    attachment_plan = await prepare_attachments(original_attachments, context)
    material_url, material_error = _normalize_material_url(material_url)
    if material_error:
        cleanup_attachments(attachment_plan.small)
        return {"error": material_error}
    description = _append_material_url(description, material_url)
    assignee = assignee or user_name

    manager = context.get("create_flow_manager")
    open_id, chat_id = context.get("open_id"), context.get("chat_id")
    try:
        if manager is None:
            raise ValueError("缺少建单状态存储")
        acquired = manager.begin_submission(open_id, chat_id, project_key, summary)
    except Exception:
        cleanup_attachments([*attachment_plan.small, *attachment_plan.large_sources])
        return {"error": "无法保存建单提交状态，本次未提交，请稍后重试。"}
    if not acquired:
        cleanup_attachments([*attachment_plan.small, *attachment_plan.large_sources])
        return {"error": _PENDING_CREATION_TEXT, "outcome_unknown": True}
    try:
        result = jira_client.create_issue(
            user_name, project_key, summary, issuetype_name,
            description=description, priority_name=priority_name,
            assignee=assignee, extra_fields=extra_fields,
        )
    except Exception as exc:
        cleanup_attachments([*attachment_plan.small, *attachment_plan.large_sources])
        logger.error("create_issue failed in %s: %s", project_key, exc)
        return _creation_failure(exc, context)

    key = str(result.get("key") or "").strip().upper() if isinstance(result, dict) else ""
    if not _ISSUE_KEY_PATTERN.fullmatch(key):
        cleanup_attachments([
            *attachment_plan.small, *attachment_plan.large_sources,
        ])
        logger.error("Jira create response did not include a valid issue key")
        return {
            "error": "Jira 返回结果缺少有效事项编号；请先到 Jira 核对是否已创建，不要直接重试",
            "outcome_unknown": True,
        }
    # 先记录已创建，卡片、附件和回写失败不能使提交重新进入未知状态。
    recorded = manager.complete(open_id, chat_id, issue_key=key)
    card_sent = await asyncio.to_thread(_send_created_issue_card, key, context)
    if not card_sent:
        logger.warning("Retrying detail card for created issue %s", key)
        await asyncio.sleep(1)
        card_sent = await asyncio.to_thread(_send_created_issue_card, key, context)
    prd_result = await _write_prd_link(prd, key, context) if prd else {}
    uploaded, upload_failed, size_rejected = await upload_small_attachments(
        key, attachment_plan.small, jira_client,
    )
    attachment_plan.large.extend(item["filename"] for item in size_rejected)
    attachment_plan.large_sources.extend(size_rejected)
    transferred, transfer_failed, skipped, queued = [], [], [], []
    transfer_error = ""
    material_job_id = ""
    if attachment_plan.large_sources and not material_url:
        material_job_id, transfer_error = await _enqueue_large_materials(
            key, description, attachment_plan.large_sources, context,
        )
        if material_job_id:
            queued = list(attachment_plan.large)
        else:
            transfer_failed = [
                f"{name}（后台转存入队失败）" for name in attachment_plan.large
            ]
    elif attachment_plan.large:
        cleanup_attachments(attachment_plan.large_sources)
        skipped = [f"{name}(手动上传)" for name in attachment_plan.large]
    if attachment_plan.failed or upload_failed or attachment_plan.large:
        logger.warning(
            "Issue %s created; attachments: %d Jira, %d Nextcloud, %d failed",
            key,
            len(uploaded),
            len(transferred),
            len(attachment_plan.failed) + len(upload_failed) + len(transfer_failed),
        )
    created = _build_create_result(
        project_key, issuetype_name, key, summary,
        attachment_plan, uploaded, upload_failed,
        transferred, transfer_failed, skipped, material_url, transfer_error,
        queued, material_job_id,
    )
    created.update(prd_result)
    if prd_result:
        created["result"] += "；Jira 链接已写回原 PRD" if prd_result["prd_written"] else "；工单已创建，但 PRD 回写失败"
    if not card_sent:
        created["result"] += f"；工单卡片发送失败，请使用编号 {key} 查询，不要重复创建"
    if recorded:
        try:
            manager.finish_submission(open_id, chat_id)
        except Exception:
            logger.warning("Could not release submission guard for %s", key)
    return created


def _creation_failure(exc: Exception, context: dict) -> dict:
    """只有插件明确拒绝才允许修正重试；传输失败保留跨轮提交保护。"""
    if isinstance(exc, PluginJiraClientError) and not exc.outcome_unknown:
        try:
            context["create_flow_manager"].finish_submission(context["open_id"], context["chat_id"])
        except Exception:
            logger.warning("Could not release rejected creation submission")
        else:
            return {"error": f"创建事项失败: {exc}"}
    return {"error": _PENDING_CREATION_TEXT, "outcome_unknown": True}


def _resolve_attachment_selection(attachments: Optional[list], context: dict) -> list[dict]:
    """建单前恢复真实附件，拒绝编造标识及未经确认的重新读取。"""
    manager = context.get("create_flow_manager")
    if not manager:
        if attachments is None or attachments == []:
            return []
        raise ValueError("附件清单存储未配置，无法创建带附件的工单")
    originals = manager.resolve_attachment_refs(
        context.get("open_id"), context.get("chat_id"), attachments,
    )
    previewed = context.get("previewed_attachment_refs")
    if previewed is not None and any(item["ref"] not in previewed for item in attachments or []):
        raise ValueError("本轮重新读取过附件，请确认读取成功并展示清单，等待用户确认后再创建")
    return originals


def _send_created_issue_card(issue_key: str, context: dict) -> bool:
    """按发起人权限查询详情，只回复当前会话；发卡失败不影响已创建的工单。"""
    try:
        chat_id = context["chat_id"]
        issue = context["jira_client"].get_issue(issue_key, user_name=context["user_name"])
        issue.setdefault("self", context["config"].jira_url.rstrip("/") + "/rest/api/2/issue/" + issue_key)
        site_config = context.get("site_config")
        site = site_config.get_site_by_chat(chat_id) if site_config else None
        card = build_issue_card(issue, site.get("name") if site else None)
        context["feishu_client"].send_card(chat_id, card)
        return True
    except Exception as exc:
        logger.warning(
            "Created issue %s, but sending detail card failed: %s",
            issue_key, type(exc).__name__,
        )
        return False


def _prepare_prd_link(url: str, context: dict) -> dict:
    """单文档直接复用用户原链接，避免模型抄错；多文档仍须准确选择。"""
    if not context.get("open_id") or not context.get("chat_id"):
        raise ValueError("无法识别当前发起人会话")
    document_urls = context.get("document_urls", [])
    if len(document_urls) == 1:
        url = document_urls[0]
    elif not url:
        raise ValueError("当前有多个 PRD 链接，请明确本次建单使用的原文档")
    canonical_url = parse_document_url(url)[2]
    if canonical_url not in document_urls:
        raise ValueError("本次选择的 PRD 链接与用户原链接不一致，请使用用户发送的原链接")
    client = context["feishu_client"]
    return {
        **client.get_document_info(canonical_url),
        "sender_open_id": context["open_id"], "chat_id": context["chat_id"],
    }


def _existing_material_directories(client, links: list[str]) -> list:
    materials = []
    for url in links:
        try:
            materials.append(client.resolve_material_link(url))
        except NextcloudMaterialNotFound:
            continue
    return materials


def _append_material_targets(fields: dict, issue_key: str, context: dict) -> tuple[list, list]:
    client = context.get("nextcloud_client")
    if not client or not client.enabled:
        raise ValueError("Nextcloud 服务账号未配置完整")
    site_name = _check_append_site(fields, context)
    links = client.material_links(fields.get("description") or "")
    materials = _existing_material_directories(client, links)
    if materials:
        expected = [site_name, client._issue_folder_name(issue_key)]
        if any(item.folder_path.split("/")[-2:] != expected for item in materials):
            raise ValueError("材料链接不属于当前现场和工单目录，请核对工单中的链接")
        return links, [{"folder_path": item.folder_path, "material_url": item.internal_url,
                        "customer_path": item.folder_path.rsplit("/", 1)[0]} for item in materials]
    _, customer_path, error = _resolve_material_context(context)
    if error:
        raise ValueError(error)
    return links, [{"customer_path": customer_path, "material_url": "",
                 "folder_path": customer_path + "/" + client._issue_folder_name(issue_key)}]


def _check_append_site(fields: dict, context: dict) -> str:
    """沿用群绑定路径，不能把当前群材料转入其他现场的工单目录。"""
    site_config = context["site_config"]
    site = site_config.get_site_by_chat(context["chat_id"])
    if not site or not site.get("name"):
        raise ValueError("请在已绑定现场的群内补充材料")
    config = context["config"]
    raw = (fields.get("customfield_10703") or fields.get(config.jira_site_field_id)
           or fields.get(config.jira_site_field_name))
    if isinstance(raw, dict):
        child = raw.get("child") or {}
        value = raw.get("value", "")
        raw = f"{value} - {child['value']}" if child.get("value") else value
    if raw:
        issue_site = site_config.get_site_by_jira_field(str(raw))
        if not issue_site or issue_site.get("id") != site.get("id"):
            raise ValueError("工单现场与当前群绑定不一致，请在对应现场群补充材料")
    return str(site["name"]).strip()


async def _append_material_candidates(minutes: int, context: dict) -> dict:
    from src.agent.tools.feishu_tools import get_chat_history

    # 复用候选清单机制，但不替换该用户尚未完成建单的附件引用。
    cache_open_id = "material_append:" + context["open_id"]
    history = await get_chat_history(minutes=minutes, **{**context, "open_id": cache_open_id})
    if history.get("error"):
        raise ValueError(history["error"])
    manifest = [item for message in history["messages"] for item in message["attachments"]]
    if not manifest:
        raise ValueError("指定时间范围内没有可上传的群附件")
    if len(manifest) > 100:
        raise ValueError("本次附件超过100个，请分批选择更小的时间范围")
    manager = context["create_flow_manager"]
    refs = list(dict.fromkeys(item["ref"] for item in manifest))
    sources = manager.resolve_attachment_refs(
        cache_open_id, context["chat_id"], [{"ref": ref} for ref in refs],
    )
    return dict(zip(refs, sources))


def _select_append_materials(preview: dict, material_choice: int, attachment_refs) -> None:
    targets = preview["targets"]
    if material_choice:
        if isinstance(material_choice, bool) or not isinstance(material_choice, int) or not 1 <= material_choice <= len(targets):
            raise ValueError("请按预览中的编号选择材料目录")
        preview["target"] = targets[material_choice - 1]
    elif len(targets) == 1:
        preview["target"] = targets[0]
    candidates = preview["candidates"]
    if attachment_refs is not None:
        if not isinstance(attachment_refs, list) or not attachment_refs:
            raise ValueError("请至少选择一个附件，或回复取消上传材料")
        if any(not isinstance(ref, str) or ref not in candidates for ref in attachment_refs):
            raise ValueError("附件引用不属于当前预览，请重新选择")
        preview["selected_refs"] = list(dict.fromkeys(attachment_refs))
    preview.setdefault("selected_refs", list(candidates))
    preview["sources"] = [candidates[ref] for ref in preview["selected_refs"]]


def _append_preview_text(preview: dict) -> str:
    lines = [f"补充材料到：{preview['issue_key']}（{preview['summary']}）",
             f"附件范围：读取时最近{preview['minutes']}分钟的群历史材料"]
    if preview.get("target"):
        target = preview["target"]
        label = "目标目录" if target["material_url"] else "确认后创建目录"
        if not target["material_url"] and preview["expected_links"]:
            label = "原链接未找到目录，确认后重新创建"
        lines.append(f"{label}：{target['folder_path']}")
    else:
        lines.append("发现多个材料目录，请先回复选择第几个目录：")
        lines.extend(f"{index}. {target['folder_path']}\n{target['material_url']}"
                     for index, target in enumerate(preview["targets"], 1))
    lines.append("附件：")
    lines.extend(f"{index}. {source.get('filename') or '附件' + str(index)}"
                 for index, source in enumerate(preview["sources"], 1))
    lines.append("全部上传 Nextcloud。请确认是否上传，也可以说明要排除的附件或取消本次上传。")
    return "\n".join(lines)


@registry.register(
    "prepare_issue_material_append",
    "为已有工单补充群历史材料，结合对话理解意图并选择 action，不要求用户使用固定话术。"
    "prepare 准备或修改预览，confirm 确认入队，cancel 取消未提交预览，status 查询真实任务状态。"
    "confirm/cancel/status 必须原样携带当前会话预览的 issue_key 和 preview_id，不能借用其他任务。"
    "用户修改清单或含义不明确时不能 confirm；必须先 prepare 并等待确认。"
    "prepare 首次 minutes 未指定默认60；"
    "选择目录或排除文件时省略 minutes 以复用冻结清单；重新读取时才传 minutes。"
    "多个目录须让用户选 material_choice（从1开始），不可代选。"
    "attachment_refs 只在排除文件时传剩余 ref。工具返回的预览由程序直接发送，等待用户确认。",
    parameters={"type": "object", "properties": {
        "issue_key": {"type": "string"}, "minutes": {"type": "integer"},
        "material_choice": {"type": "integer"},
        "attachment_refs": {"type": "array", "items": {"type": "string"}},
        "action": {"type": "string", "enum": ["prepare", "confirm", "cancel", "status"]},
        "preview_id": {"type": "string", "description": "当前会话的真实预览编号；prepare 时不传。"},
    }, "required": ["issue_key", "action"]},
)
async def prepare_issue_material_append(issue_key: str, minutes: Optional[int] = None,
                                        material_choice: int = 0,
                                        attachment_refs: Optional[list] = None,
                                        action: str = "prepare", preview_id: str = "", **context) -> dict:
    queue = context.get("material_transfer_queue")
    if queue is None:
        return {"error": "材料后台转存服务未初始化"}
    try:
        if action != "prepare":
            if minutes is not None or material_choice or attachment_refs is not None:
                raise ValueError("清单变更需要先准备新预览，再确认上传")
            return await _execute_material_action(action, issue_key, preview_id, context)
        previous = queue.get_preview(context["open_id"], context["chat_id"])
        queue.clear_preview(context["open_id"], context["chat_id"])
        preview = await _prepare_append_preview(issue_key, minutes, previous, context)
        _select_append_materials(preview, material_choice, attachment_refs)
        preview_id = queue.save_preview(preview)
        return {"result": _append_preview_text(preview), "preview_id": preview_id}
    except Exception as exc:
        logger.warning("Material action %s failed: %s", action, type(exc).__name__)
        return {"error": str(exc)}


async def _execute_material_action(action: str, issue_key: str, preview_id: str, context: dict) -> dict:
    if action not in {"confirm", "cancel", "status"}:
        raise ValueError("不支持的材料操作")
    queue = context["material_transfer_queue"]
    preview = queue.get_preview(context["open_id"], context["chat_id"])
    if (not preview_id or preview.get("preview_id") != preview_id
            or preview.get("issue_key") != str(issue_key).strip().upper()):
        raise ValueError("没有匹配的有效材料预览，请重新说明工单和材料范围")
    if preview.get("user_name") != context.get("user_name"):
        raise ValueError("用户映射已变化，请重新预览确认")
    if action == "confirm":
        reply = await confirm_issue_material_append(context, preview)
    elif action == "cancel":
        cancelled = queue.cancel_preview(context["open_id"], context["chat_id"], preview_id)
        reply = "已取消本次材料补充。" if cancelled else "材料任务已经入队，本次未取消，也未停止后台传输。"
    else:
        reply = _material_status_text(preview, queue.get_state(preview_id))
    return {"result": reply}


def _material_status_text(preview: dict, state: dict) -> str:
    prefix = f"{preview['issue_key']} 的材料"
    if not preview.get("submitted"):
        return prefix + "尚未提交后台转存，请确认当前预览或说明需要调整的内容。"
    labels = {"queued": "排队中", "running": "处理中", "retrying": "正在重试",
              "completed": "转存完成", "failed": "转存失败"}
    lines = [prefix + "任务状态：" + labels.get(state.get("status"), "暂无法确认"),
             "任务编号：" + preview["preview_id"]]
    for record in (state.get("files") or {}).values():
        label = "已完成" if record.get("status") == "completed" else "处理中"
        lines.append(f"{record.get('filename', '附件')}：{label}")
    if state.get("material_url"):
        lines.append("材料目录：" + state["material_url"])
    if state.get("error") or state.get("material_error"):
        lines.append("处理提示：" + str(state.get("error") or state.get("material_error")))
    return "\n".join(lines)


async def _prepare_append_preview(issue_key: str, minutes, previous: dict, context: dict) -> dict:
    key = str(issue_key or "").strip().upper()
    fields = await asyncio.to_thread(read_material_issue, context["jira_client"], key, context.get("user_name"))
    links, targets = await asyncio.to_thread(_append_material_targets, fields, key, context)
    if previous.get("issue_key") == key and not previous.get("submitted") and minutes is None:
        if previous["expected_links"] != links or previous["targets"] != targets:
            raise ValueError("工单材料目录已变化，请明确时间范围重新预览")
        return previous
    minutes = 60 if minutes is None else minutes
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 1:
        raise ValueError("请提供正整数的回溯分钟数")
    candidates = await _append_material_candidates(minutes, context)
    return {"issue_key": key, "summary": str(fields.get("summary") or "")[:200],
            "minutes": minutes, "candidates": candidates, "targets": targets,
            "expected_links": links, "open_id": context["open_id"],
            "chat_id": context["chat_id"], "user_name": context["user_name"]}


async def confirm_issue_material_append(context: dict, preview: Optional[dict] = None) -> str:
    """提交已经展示并确认的冻结清单，重复提交由队列原子去重。"""
    queue = context["material_transfer_queue"]
    if preview is None:
        preview = queue.get_preview(context["open_id"], context["chat_id"])
    if not preview:
        raise ValueError("没有待确认的材料预览，请先说明工单编号和群历史时间范围")
    if not preview.get("shown") or not preview.get("target"):
        raise ValueError("请先完成材料目录选择并查看预览，再确认上传材料")
    if preview.get("user_name") != context.get("user_name"):
        raise ValueError("用户映射已变化，请重新预览确认")
    if not preview.get("submitted"):
        fields = await asyncio.to_thread(read_material_issue, context["jira_client"], preview["issue_key"], context["user_name"])
        links, targets = await asyncio.to_thread(_append_material_targets, fields, preview["issue_key"], context)
        if links != preview["expected_links"] or preview["target"] not in targets:
            if not queue.cancel_preview(context["open_id"], context["chat_id"], preview["preview_id"]):
                return "材料任务已提交，目录状态可能变化，请查询转存状态。"
            raise ValueError("工单材料目录已变化，请重新预览确认")
    job_id = queue.confirm_preview(context["open_id"], context["chat_id"], preview["preview_id"])
    return f"{preview['issue_key']} 的补充材料已提交后台转存，任务编号：{job_id}。完成后将在本群通知。"


async def _write_prd_link(prd: dict, issue_key: str, context: dict) -> dict:
    """回写真实工单编号；失败只影响文档回写，不重新建单。"""
    try:
        if (not context.get("open_id") or not context.get("chat_id")
                or prd.get("sender_open_id") != context["open_id"]
                or prd.get("chat_id") != context["chat_id"]
                or prd.get("url") not in context.get("document_urls", [])):
            raise ValueError("只能由本次 PRD 的发起人在原会话中触发回写")
        client = context["feishu_client"]
        await asyncio.to_thread(client.write_document_issue_link, prd["url"], prd["document_id"], issue_key)
        return {"prd_url": prd["url"], "prd_written": True}
    except Exception:
        logger.warning("PRD backlink failed for issue %s", issue_key)
        return {"prd_url": prd["url"], "prd_written": False,
                "prd_error": "工单已创建，但 PRD 回写失败，请检查机器人的文档写入权限及原 PRD 编辑权，或手动补写；不要重新创建工单"}
