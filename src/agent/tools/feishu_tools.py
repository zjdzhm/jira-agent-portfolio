"""
飞书工具集：群历史消息（讨论汇总）
通过 @registry.register 注册为 Agent 工具。
每个工具从 **context 接收注入依赖：feishu_client, chat_id 等。
"""

import asyncio
import datetime
import json
import logging
import time

from src.agent.tool_registry import registry
from src.feishu_client import extract_drive_file_tokens, parse_document_url

logger = logging.getLogger(__name__)

MAX_MESSAGES = 50       # 讨论文字取最近 50 条，附件消息不受此截断限制
MAX_CONTENT_LEN = 300   # 单条消息内容截断长度

# 需要解析内容的消息类型
_TEXT_TYPES = ("text", "post", "rich_text")
# 跳过：系统消息（入群/退群等）
_SKIP_TYPES = ("system",)

# 飞书消息资源接口只接受 image/file；音频和视频消息也使用 file_key，
# 因此在工具边界统一成下游已支持的两种资源类型。
_ATTACHMENT_SPECS = {
    "image": ("image_key", "image"),
    "file": ("file_key", "file"),
    "folder": ("file_key", "folder"),
    "audio": ("file_key", "file"),
    "media": ("file_key", "file"),
}


def _fmt_time(ts_str: str) -> str:
    """毫秒时间戳字符串 → HH:MM"""
    try:
        ts = int(ts_str) / 1000
        return datetime.datetime.fromtimestamp(ts).strftime("%H:%M")
    except (ValueError, OSError, OverflowError):
        return ""


def _extract_content(item: dict) -> str:
    """把消息 content（JSON 字符串）解析为可读纯文本"""
    msg_type = item.get("msg_type", "")
    raw = item.get("content") or ""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return f"[无法解析的消息: {msg_type}]"
    if msg_type == "text":
        return str(data.get("text", ""))
    if msg_type == "post":
        # post 有两种结构：{title, content} 或 {zh_cn: {...}}
        post = data.get("zh_cn", data) or {}
        title = str(post.get("title", ""))
        parts = []
        for row in post.get("content", []):
            for seg in row:
                if isinstance(seg, dict) and seg.get("tag") == "text":
                    parts.append(seg.get("text", ""))
        body = " ".join(parts).strip()
        return f"{title}\n{body}".strip()
    if msg_type == "rich_text":
        parts = []
        for seg in data.get("richText", []):
            if isinstance(seg, dict) and seg.get("tag") == "text":
                parts.append(seg.get("text", ""))
        return " ".join(parts).strip()
    if msg_type in ("image", "file", "folder", "audio", "media", "sticker"):
        return f"[{msg_type}]"
    return f"[{msg_type} 消息]"


def _message_resource_attachment(item: dict, data: dict) -> dict | None:
    msg_type = item.get("msg_type", "")
    attachment_spec = _ATTACHMENT_SPECS.get(msg_type)
    if not attachment_spec or not isinstance(data, dict):
        return None
    key_field, resource_type = attachment_spec
    key = str(data.get(key_field, ""))
    if not key:
        return None
    attachment = {
        "source_type": (
            "message_folder" if msg_type == "folder" else "message_resource"
        ),
        "message_type": msg_type,
        "type": resource_type, "message_id": item.get("message_id", ""),
        "file_key": key,
    }
    filename = str(data.get("file_name") or data.get("name") or "").strip()
    if filename:
        attachment["filename"] = filename
    try:
        size = int(data.get("file_size") or data.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size > 0:
        attachment["size"] = size
    return attachment


def _post_file_attachments(item: dict, data: dict) -> list[dict]:
    """提取富文本消息附件区中的文件和文件夹。"""
    files = data.get("files")
    if not isinstance(files, list):
        return []
    attachments = []
    for entry in files:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("file_key") or entry.get("key") or "").strip()
        if not key:
            continue
        is_folder = bool(entry.get("is_folder"))
        attachments.append({
            "source_type": "message_folder" if is_folder else "message_resource",
            "message_type": "folder" if is_folder else "file",
            "type": "folder" if is_folder else "file",
            "message_id": item.get("message_id", ""),
            "file_key": key,
            "filename": str(entry.get("file_name") or entry.get("name") or "").strip(),
        })
    return attachments


def _embedded_image_attachments(item: dict, value) -> list[dict]:
    """提取富文本内容中嵌入的图片节点。"""
    attachments = []
    if isinstance(value, dict):
        image_key = str(value.get("image_key") or "").strip()
        if image_key and value.get("tag") in {"img", "image"}:
            attachments.append({
                "source_type": "message_resource", "message_type": "image",
                "type": "image", "message_id": item.get("message_id", ""),
                "file_key": image_key,
            })
        for nested in value.values():
            attachments.extend(_embedded_image_attachments(item, nested))
    elif isinstance(value, list):
        for nested in value:
            attachments.extend(_embedded_image_attachments(item, nested))
    return attachments


def _drive_file_attachments(item: dict, data) -> list[dict]:
    return [{
        "source_type": "drive_file", "type": "file",
        "message_id": item.get("message_id", ""), "file_token": token,
    } for token in extract_drive_file_tokens(data)]


def _extract_attachments(item: dict) -> list[dict]:
    """提取消息资源和飞书云盘文件链接。"""
    raw = item.get("content") or ""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return []
    message_resource = _message_resource_attachment(item, data)
    attachments = [message_resource] if message_resource else []
    if isinstance(data, dict) and item.get("msg_type") in {"post", "rich_text"}:
        attachments.extend(_post_file_attachments(item, data))
        attachments.extend(_embedded_image_attachments(item, data))
    attachments.extend(_drive_file_attachments(item, data))
    unique = {}
    for attachment in attachments:
        key = attachment.get("file_key") or attachment.get("file_token")
        unique[(attachment.get("source_type"), key)] = attachment
    return list(unique.values())


def parse_message(item: dict) -> dict | None:
    """原始消息 item → LLM 易读格式。

    系统消息、机器人/应用消息（通知卡片等）不属于群成员讨论，返回 None。
    图片/文件消息内容为占位符，附件信息在 attachments 字段（可上传 Jira）。
    """
    msg_type = item.get("msg_type", "")
    if msg_type in _SKIP_TYPES:
        return None
    sender = item.get("sender") or {}
    if sender.get("sender_type", "user") != "user":
        return None
    content = _extract_content(item)[:MAX_CONTENT_LEN]
    return {
        "time": _fmt_time(item.get("create_time", "")),
        "sender": (sender.get("sender_id") or {}).get("open_id", ""),
        "type": msg_type,
        "content": content,
        "attachments": _extract_attachments(item),
    }


def _cache_attachment_refs(messages: list[dict], context: dict) -> None:
    """把当前群所有成员的附件保存到发起人会话，模型仅接收引用和展示名。"""
    attachments = [item for message in messages for item in message["attachments"]]
    manager = context.get("create_flow_manager")
    open_id = context.get("open_id")
    if not manager or not open_id:
        if attachments:
            raise ValueError("附件清单存储未配置")
        return
    manifest = iter(manager.save_attachment_candidates(
        open_id, context["chat_id"], attachments,
    ))
    for message in messages:
        message["attachments"] = [next(manifest) for _ in message["attachments"]]


@registry.register(
    name="get_chat_history",
    description=(
        "获取当前群最近一段时间的讨论消息（text/富文本/post，已解析为纯文本）。"
        "用户要求汇总群里的讨论、或需要依据群消息创建事项时调用。"
        "参数 minutes 为回溯分钟数，默认 60（最近 1 小时）。"
        "返回按时间倒序的消息列表，sender 为 open_id；图片、文件、文件夹、音频和视频附件"
        "以及飞书云盘文件链接收集当前群该时间范围内所有成员发送的材料，不限发起人。"
        "文件扩展名不受限制，讨论文字最多保留最近 50 条，附件消息不按此条数截断。"
        "附件只返回 ref 和展示名；每次读取会更新候选批次，须重新预览后等待用户确认。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "minutes": {
                "type": "integer",
                "description": "回溯分钟数，默认 60（最近 1 小时）",
            },
        },
        "required": [],
    },
)
async def get_chat_history(minutes: int = 60, **context) -> dict:
    """获取当前群最近 N 分钟的成员讨论消息"""
    feishu = context.get("feishu_client")
    chat_id = context.get("chat_id")
    if not feishu or not chat_id:
        return {"error": "当前会话缺少飞书客户端或群信息"}
    try:
        minutes = max(1, int(minutes))
    except (TypeError, ValueError):
        minutes = 60
    end_ts = int(time.time())
    start_ts = end_ts - minutes * 60
    try:
        items = await asyncio.to_thread(feishu.list_chat_messages, chat_id, start_ts, end_ts)
    except Exception as e:
        logger.warning("get_chat_history failed: %s", e)
        return {"error": f"获取群消息失败: {e}"}
    parsed = [m for m in (parse_message(it) for it in items) if m]
    try:
        _cache_attachment_refs(parsed, context)
    except Exception as exc:
        logger.warning("Save attachment candidates failed: %s", type(exc).__name__)
        return {"error": "附件清单保存失败，请稍后重新读取群消息；不要使用旧清单创建"}
    visible = [message for index, message in enumerate(parsed)
               if index < MAX_MESSAGES or message["attachments"]]
    return {
        "chat_id": chat_id,
        "minutes": minutes,
        "total": len(visible),
        "truncated": len(visible) < len(parsed),
        "messages": visible,
    }


@registry.register(
    "read_feishu_document",
    "按用户请求读取当前发起人在本会话提供的飞书文档（Docx 或知识库中的 Docx），返回标题、正文与版本；访问权限由飞书校验。"
    "读取文档不代表建单；仅在用户明确要求基于文档创建工单时继续 PRD 建单流程，分享链接或开通权限不算建单请求或创建确认。",
)
async def read_feishu_document(url: str, **context) -> dict:
    """读取原 PRD；草稿预览和确认继续由现有对话入口承接。

    :param url: 当前用户消息中的飞书文档原链接
    """
    if not context.get("open_id") or not context.get("chat_id"):
        return {"error": "无法识别当前发起人会话"}
    canonical_url = parse_document_url(url)[2]
    if canonical_url not in context.get("document_urls", []):
        return {"error": "请先在当前对话中提供要读取的 PRD 链接"}
    client = context["feishu_client"]
    return await asyncio.to_thread(client.read_document, canonical_url)
