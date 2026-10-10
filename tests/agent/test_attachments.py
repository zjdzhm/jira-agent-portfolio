from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.agent.attachments import prepare_attachments, upload_small_attachments
from src.agent.tools.feishu_tools import parse_message
from src.feishu_client import FeishuResourceTooLarge
from src.jira_client import JiraAttachmentTooLarge

pytestmark = pytest.mark.asyncio


async def test_folder_routes_to_material_transfer_without_direct_download():
    parsed = parse_message({
        "message_id": "folder_message", "msg_type": "folder",
        "content": {"file_key": "folder_key", "file_name": "现场资料"},
    })
    feishu = MagicMock()
    plan = await prepare_attachments(parsed["attachments"], {
        "feishu_client": feishu,
        "config": SimpleNamespace(jira_attachment_max_mb=10),
        "chat_id": "oc_1",
        "open_id": "ou_1",
    })

    assert plan.large == ["现场资料"]
    assert plan.small == []
    assert plan.failed == []
    assert plan.large_sources[0]["source_type"] == "message_folder"
    assert plan.large_sources[0]["message_type"] == "folder"
    feishu.validate_message_folder_owner.assert_called_once_with(
        "folder_message", "folder_key", "oc_1", "ou_1",
    )
    feishu.download_message_resource_to_temp.assert_not_called()


async def test_legacy_folder_payload_is_normalized_without_direct_download():
    feishu = MagicMock()
    legacy_attachment = {
        "source_type": "message_resource",
        "message_type": "folder",
        "type": "file",
        "message_id": "folder_message",
        "file_key": "folder_key",
        "filename": "整板异物",
    }

    plan = await prepare_attachments([legacy_attachment], {
        "feishu_client": feishu,
        "config": SimpleNamespace(jira_attachment_max_mb=10),
        "chat_id": "oc_1",
        "open_id": "ou_1",
    })

    assert plan.failed == []
    assert plan.small == []
    assert plan.large == ["整板异物"]
    assert plan.large_sources == [{
        "source_type": "message_folder",
        "message_type": "folder",
        "type": "folder",
        "message_id": "folder_message",
        "file_key": "folder_key",
        "filename": "整板异物",
    }]
    feishu.validate_message_folder_owner.assert_called_once_with(
        "folder_message", "folder_key", "oc_1", "ou_1",
    )
    feishu.download_message_resource_to_temp.assert_not_called()


async def test_download_guard_reclassifies_incorrect_small_size_as_large():
    feishu = MagicMock()
    feishu.download_message_resource_to_temp.side_effect = FeishuResourceTooLarge(
        "现场录像.mp4", 10,
    )
    plan = await prepare_attachments(
        [{
            "type": "file",
            "message_id": "om_1",
            "file_key": "file_v2_1",
            "filename": "现场录像.mp4",
            "size": 1,
        }],
        {
            "feishu_client": feishu,
            "config": SimpleNamespace(jira_attachment_max_mb=10),
            "chat_id": "oc_1",
            "open_id": "ou_1",
        },
    )

    assert plan.small == []
    assert plan.large == ["现场录像.mp4"]
    assert plan.failed == []


async def test_drive_file_is_verified_and_routed_to_nextcloud():
    feishu = MagicMock()
    attachment = {
        "source_type": "drive_file",
        "type": "file",
        "message_id": "om_drive",
        "file_token": "boxcn1234567890abc",
    }

    plan = await prepare_attachments([attachment], {
        "feishu_client": feishu,
        "config": SimpleNamespace(jira_attachment_max_mb=10),
        "chat_id": "oc_1",
        "open_id": "ou_1",
    })

    assert plan.large == ["飞书云盘文件"]
    assert plan.large_sources == [{
        **attachment, "filename": "",
    }]
    assert plan.small == []
    feishu.validate_drive_file_owner.assert_called_once_with(
        "om_drive", "boxcn1234567890abc", "oc_1", "ou_1",
    )
    feishu.download_message_resource_to_temp.assert_not_called()


async def test_jira_size_rejection_at_10mb_requests_nextcloud_fallback():
    jira = MagicMock()
    jira.add_attachment_file.side_effect = JiraAttachmentTooLarge("too large")

    uploaded, failed, size_rejected = await upload_small_attachments(
        "SMTAOITS-1",
        [{"path": "C:/temp/log", "filename": "现场日志.zip", "size": 10 * 1024 * 1024}],
        jira,
    )

    assert uploaded == []
    assert failed == []
    assert size_rejected == [
        {"path": "C:/temp/log", "filename": "现场日志.zip", "size": 10 * 1024 * 1024}
    ]


async def test_generic_jira_error_does_not_request_nextcloud_fallback():
    jira = MagicMock()
    jira.add_attachment_file.side_effect = RuntimeError("permission denied")

    uploaded, failed, size_rejected = await upload_small_attachments(
        "SMTAOITS-1",
        [{"path": "C:/temp/log", "filename": "现场日志.zip", "size": 20 * 1024 * 1024}],
        jira,
    )

    assert uploaded == []
    assert failed == ["permission denied"]
    assert size_rejected == []
