"""Jira 小附件的规划、下载与上传。"""

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from src.feishu_client import FeishuResourceTooLarge
from src.jira_client import JiraAttachmentTooLarge

logger = logging.getLogger(__name__)

BYTES_PER_MB = 1024 * 1024
JIRA_SIZE_FALLBACK_MIN_BYTES = 10 * BYTES_PER_MB


@dataclass
class AttachmentPlan:
    """创建事项前得到的附件处理计划。"""

    small: list[dict] = field(default_factory=list)
    large: list[str] = field(default_factory=list)
    large_sources: list[dict] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _attachment_max_bytes(config) -> int:
    try:
        limit_mb = float(getattr(config, "jira_attachment_max_mb", 10))
    except (TypeError, ValueError):
        limit_mb = 10.0
    if limit_mb <= 0:
        limit_mb = 10.0
    return int(limit_mb * BYTES_PER_MB)


def _declared_size(attachment: dict) -> Optional[int]:
    try:
        size = int(attachment.get("size"))
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None


def _validate_message_source(attachment: dict) -> dict:
    message_id = str(attachment.get("message_id") or "").strip()
    file_key = str(attachment.get("file_key") or "").strip()
    resource_type = str(attachment.get("type") or "image").strip()
    filename = str(attachment.get("filename") or "").strip()
    message_type = str(attachment.get("message_type") or resource_type).strip()
    if not message_id or not file_key or len(message_id) > 512 or len(file_key) > 512:
        raise ValueError("附件缺少有效的 message_id 或 file_key")
    if resource_type not in {"image", "file"}:
        raise ValueError("附件类型必须是 image 或 file")
    source = {
        "source_type": "message_resource", "message_id": message_id,
        "file_key": file_key, "type": resource_type, "filename": filename,
    }
    if attachment.get("message_type"):
        source["message_type"] = message_type
    return source


def _validate_drive_source(attachment: dict) -> dict:
    message_id = str(attachment.get("message_id") or "").strip()
    file_token = str(attachment.get("file_token") or "").strip()
    if not message_id or len(message_id) > 512:
        raise ValueError("云盘材料缺少有效的 message_id")
    if not file_token or len(file_token) > 128:
        raise ValueError("云盘材料缺少有效的 file_token")
    return {
        "source_type": "drive_file", "message_id": message_id,
        "file_token": file_token, "type": "file",
        "filename": str(attachment.get("filename") or "").strip(),
    }


def _validate_folder_source(attachment: dict) -> dict:
    message_id = str(attachment.get("message_id") or "").strip()
    folder_key = str(attachment.get("file_key") or "").strip()
    if not message_id or not folder_key:
        raise ValueError("文件夹缺少访问所需的 message_id 或 file_key")
    if len(message_id) > 512 or len(folder_key) > 512:
        raise ValueError("文件夹访问标识超过接口允许长度")
    return {
        "source_type": "message_folder", "message_type": "folder",
        "message_id": message_id, "file_key": folder_key, "type": "folder",
        "filename": str(attachment.get("filename") or "").strip(),
    }


def _is_message_folder(attachment: dict) -> bool:
    """兼容历史会话中把飞书文件夹标记为普通消息资源的参数。"""
    return (
        attachment.get("source_type") == "message_folder"
        or attachment.get("message_type") == "folder"
        or attachment.get("type") == "folder"
    )


def _validate_attachment(attachment: dict) -> dict:
    if not isinstance(attachment, dict):
        raise ValueError("附件信息格式无效")
    if attachment.get("source_type") == "drive_file":
        return _validate_drive_source(attachment)
    if _is_message_folder(attachment):
        return _validate_folder_source(attachment)
    return _validate_message_source(attachment)


async def _download_small_attachment(
    source: dict, feishu_client, max_bytes: int,
) -> dict:
    path, resolved_name, size = await asyncio.to_thread(
        feishu_client.download_message_resource_to_temp,
        source["message_id"],
        source["file_key"],
        source["type"],
        filename_hint=source["filename"],
        max_bytes=max_bytes,
    )
    return {**source, "path": path, "filename": resolved_name, "size": size}


def _attachment_source(attachment: dict) -> dict:
    source = _validate_attachment(attachment)
    size = _declared_size(attachment)
    if size is not None:
        source["size"] = size
    return source


def _mark_large(plan: AttachmentPlan, source: dict, display_name: str) -> None:
    plan.large.append(display_name)
    plan.large_sources.append(source)


async def _verify_attachment_owner(
    source: dict, feishu_client, chat_id: str, open_id: str,
) -> None:
    if source["source_type"] == "drive_file":
        await asyncio.to_thread(
            feishu_client.validate_drive_file_owner,
            source["message_id"], source["file_token"], chat_id, open_id,
        )
        return
    if source["source_type"] == "message_folder":
        await asyncio.to_thread(
            feishu_client.validate_message_folder_owner,
            source["message_id"], source["file_key"], chat_id, open_id,
        )
        return
    await asyncio.to_thread(
        feishu_client.validate_message_resource_owner,
        source["message_id"], source["file_key"], source["type"], chat_id, open_id,
    )


async def _plan_attachment(
    attachment: dict, plan: AttachmentPlan, seen_keys: set[str],
    feishu_client, max_bytes: int, chat_id: str, open_id: str,
) -> None:
    source = _attachment_source(attachment)
    source_key = (
        f"{source['source_type']}:"
        f"{source.get('file_key') or source.get('file_token') or ''}"
    )
    if source_key in seen_keys:
        return
    seen_keys.add(source_key)
    if not feishu_client:
        raise RuntimeError("缺少飞书客户端")
    if not chat_id or not open_id:
        raise RuntimeError("缺少飞书附件归属信息")
    await _verify_attachment_owner(source, feishu_client, chat_id, open_id)
    if source["source_type"] in {"drive_file", "message_folder"}:
        fallback_name = (
            "飞书云盘文件" if source["source_type"] == "drive_file" else "飞书文件夹"
        )
        _mark_large(plan, source, source["filename"] or fallback_name)
        return
    display_name = source["filename"] or f"飞书{source['type']}附件"
    declared_size = source.get("size")
    if declared_size is not None and declared_size >= max_bytes:
        _mark_large(plan, source, display_name)
        return
    try:
        plan.small.append(
            await _download_small_attachment(source, feishu_client, max_bytes)
        )
    except FeishuResourceTooLarge as exc:
        source["filename"] = exc.filename
        _mark_large(plan, source, exc.filename)


async def prepare_attachments(attachments: list, context: dict) -> AttachmentPlan:
    """按声明大小规划附件；大小未知时执行有上限的流式下载。"""
    max_bytes = _attachment_max_bytes(context.get("config"))
    plan = AttachmentPlan()
    if not isinstance(attachments, list):
        plan.failed.append("附件列表格式无效")
        return plan
    seen_keys: set[str] = set()
    for attachment in attachments:
        try:
            await _plan_attachment(
                attachment, plan, seen_keys,
                context.get("feishu_client"), max_bytes,
                str(context.get("chat_id") or ""),
                str(context.get("open_id") or ""),
            )
        except Exception as exc:
            logger.warning("Prepare Feishu attachment failed: %s", exc)
            plan.failed.append(str(exc))
    return plan


def cleanup_attachments(attachments: list[dict]) -> None:
    for attachment in attachments:
        path = str(attachment.get("path") or "")
        try:
            if path and os.path.isfile(path):
                os.unlink(path)
        except OSError as exc:
            logger.warning("Remove temporary attachment failed: %s", exc)


async def upload_small_attachments(
    issue_key: str, attachments: list[dict], jira_client,
) -> tuple[list[str], list[str], list[dict]]:
    """上传 Jira 附件，并单独返回符合网盘降级条件的大小拒绝项。"""
    uploaded, failed, size_rejected = [], [], []
    for attachment in attachments:
        keep_for_nextcloud = False
        try:
            await asyncio.to_thread(
                jira_client.add_attachment_file,
                issue_key,
                attachment["filename"],
                attachment["path"],
            )
            uploaded.append(attachment["filename"])
        except JiraAttachmentTooLarge as exc:
            if attachment.get("size", 0) >= JIRA_SIZE_FALLBACK_MIN_BYTES:
                keep_for_nextcloud = True
                size_rejected.append(attachment)
            else:
                failed.append(str(exc))
        except Exception as exc:
            logger.warning("Upload attachment to %s failed: %s", issue_key, exc)
            failed.append(str(exc))
        finally:
            if not keep_for_nextcloud:
                cleanup_attachments([attachment])
    return uploaded, failed, size_rejected
