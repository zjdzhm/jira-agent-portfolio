"""测试飞书工具（群历史消息 / get_chat_history）"""

import json
import time
from unittest.mock import MagicMock

import pytest

from src.agent.tools import feishu_tools
from tests.agent.test_create_flow import _manager


def msg(message_id, msg_type, content, create_time="1755000000000",
        sender_type="user", open_id="ou_1"):
    return {
        "message_id": message_id,
        "msg_type": msg_type,
        "content": content,
        "create_time": create_time,
        "sender": {"sender_type": sender_type, "sender_id": {"open_id": open_id}},
    }


class TestParseMessage:
    def test_text(self):
        m = feishu_tools.parse_message(
            msg("1", "text", json.dumps({"text": "你好，检测有问题"})))
        assert m["content"] == "你好，检测有问题"
        assert m["sender"] == "ou_1"
        assert len(m["time"]) == 5 and ":" in m["time"]

    def test_post(self):
        content = json.dumps({
            "zh_cn": {
                "title": "标题A",
                "content": [[{"tag": "text", "text": "内容1"}, {"tag": "text", "text": "内容2"}]],
            }
        })
        m = feishu_tools.parse_message(msg("2", "post", content))
        assert m["content"] == "标题A\n内容1 内容2"

    def test_post_flat(self):
        """post 无 zh_cn 包装（简化结构）"""
        content = json.dumps({
            "title": "T",
            "content": [[{"tag": "text", "text": "正文"}]],
        })
        m = feishu_tools.parse_message(msg("3", "post", content))
        assert m["content"] == "T\n正文"

    def test_rich_text(self):
        content = json.dumps({
            "richText": [{"tag": "text", "text": "富文本"}, {"tag": "text", "text": "内容"}],
        })
        m = feishu_tools.parse_message(msg("4", "rich_text", content))
        assert m["content"] == "富文本 内容"

    def test_image_marked(self):
        m = feishu_tools.parse_message(
            msg("5", "image", '{"image_key":"img_v2_abc"}', open_id="ou_1"))
        assert m["content"] == "[image]"
        assert m["attachments"] == [{
            "source_type": "message_resource", "message_type": "image",
            "type": "image", "message_id": "5", "file_key": "img_v2_abc",
        }]

    def test_file_attachments(self):
        m = feishu_tools.parse_message(
            msg(
                "9", "file",
                '{"file_key":"file_v2_xyz","file_name":"现场日志.zip",'
                '"file_size":12582912}',
            ))
        assert m["content"] == "[file]"
        assert m["attachments"] == [{
            "source_type": "message_resource", "message_type": "file",
            "type": "file", "message_id": "9", "file_key": "file_v2_xyz",
            "filename": "现场日志.zip", "size": 12582912,
        }]

    @pytest.mark.parametrize("msg_type", ["audio", "media"])
    def test_audio_and_media_are_downloadable_files(self, msg_type):
        m = feishu_tools.parse_message(msg(
            "10", msg_type,
            '{"file_key":"file_v3_media","file_name":"sample.mp4"}',
        ))

        assert m["attachments"] == [{
            "source_type": "message_resource", "message_type": msg_type,
            "type": "file", "message_id": "10", "file_key": "file_v3_media",
            "filename": "sample.mp4",
        }]

    def test_gif_image_is_not_filtered_by_extension(self):
        m = feishu_tools.parse_message(
            msg("11", "file", '{"file_key":"gif_file","file_name":"trace.gif"}'))

        assert m["attachments"][0]["filename"] == "trace.gif"

    def test_folder_is_exposed_as_expandable_resource(self):
        parsed = feishu_tools.parse_message(msg(
            "folder_message", "folder",
            json.dumps({"file_key": "folder_key", "file_name": "现场资料"}),
        ))

        assert parsed["content"] == "[folder]"
        assert parsed["attachments"] == [{
            "source_type": "message_folder", "message_type": "folder",
            "type": "folder", "message_id": "folder_message",
            "file_key": "folder_key", "filename": "现场资料",
        }]

    def test_post_attachment_zone_includes_files_folders_and_images(self):
        parsed = feishu_tools.parse_message(msg(
            "post_message", "post",
            json.dumps({
                "zh_cn": {
                    "title": "材料",
                    "content": [[{"tag": "img", "image_key": "img_1"}]],
                },
                "files": [
                    {"file_key": "file_1", "file_name": "报告.any"},
                    {
                        "file_key": "folder_1", "file_name": "资料目录",
                        "is_folder": True,
                    },
                ],
            }),
        ))

        assert [(item["source_type"], item["file_key"]) for item in parsed["attachments"]] == [
            ("message_resource", "file_1"),
            ("message_folder", "folder_1"),
            ("message_resource", "img_1"),
        ]

    def test_drive_file_link_is_exposed_as_nextcloud_material(self):
        parsed = feishu_tools.parse_message(msg(
            "drive_message", "text",
            json.dumps({
                "text": "材料 https://example.feishu.cn/file/boxcn1234567890abc",
            }),
        ))

        assert parsed["attachments"] == [{
            "source_type": "drive_file", "type": "file",
            "message_id": "drive_message", "file_token": "boxcn1234567890abc",
        }]

    def test_text_no_attachments(self):
        m = feishu_tools.parse_message(msg("1", "text", json.dumps({"text": "hi"})))
        assert m["attachments"] == []

    def test_bad_content_no_attachments(self):
        m = feishu_tools.parse_message(msg("8", "image", "not-json"))
        assert m["content"].startswith("[无法解析")
        assert m["attachments"] == []

    def test_system_message_skipped(self):
        assert feishu_tools.parse_message(msg("6", "system", "{}", sender_type="system")) is None

    def test_bot_message_skipped(self):
        """机器人的通知卡片不属于群成员讨论"""
        assert feishu_tools.parse_message(msg("7", "text", '{"text":"卡片"}', sender_type="app")) is None

    def test_bad_content(self):
        m = feishu_tools.parse_message(msg("8", "text", "not-json"))
        assert m["content"].startswith("[无法解析")


class TestGetChatHistory:
    @pytest.mark.asyncio
    async def test_success(self):
        fc = MagicMock()
        fc.list_chat_messages.return_value = [
            msg("1", "text", json.dumps({"text": "检测横纹"})),
            msg("2", "system", "{}", sender_type="system"),
            msg("3", "image", '{"image_key":"k"}'),
            msg("4", "text", json.dumps({"text": "复现了"}), sender_type="app"),
        ]
        result = await feishu_tools.get_chat_history(
            30, feishu_client=fc, chat_id="oc_123", open_id="ou_1", create_flow_manager=_manager())
        assert result["chat_id"] == "oc_123"
        assert result["minutes"] == 30
        assert result["total"] == 2  # 过滤掉系统消息和机器人消息
        contents = [m["content"] for m in result["messages"]]
        assert "检测横纹" in contents and "[image]" in contents
        # 时间窗口：30 分钟前 → 现在
        args = fc.list_chat_messages.call_args.args
        assert args[0] == "oc_123"
        assert args[2] - args[1] == 30 * 60
        assert abs(args[2] - int(time.time())) <= 5

    @pytest.mark.asyncio
    @pytest.mark.parametrize("msg_type", ["file", "folder", "audio", "media"])
    async def test_all_members_attachments_are_saved_for_requester(self, msg_type):
        fc = MagicMock()
        fc.list_chat_messages.return_value = [
            msg("1", msg_type, '{"file_key":"own","file_name":"现场日志.zip"}',
                open_id="ou_requester"),
            msg("2", msg_type, '{"file_key":"other","file_name":"培训资料.pdf"}',
                open_id="ou_other"),
            msg("3", "text", json.dumps({"text": "其他人的问题描述"}),
                open_id="ou_other"),
        ]

        manager = _manager()
        result = await feishu_tools.get_chat_history(
            10, feishu_client=fc, chat_id="oc_123", open_id="ou_requester", create_flow_manager=manager)

        messages = result["messages"]
        assert len(messages) == 3
        attachments = [message["attachments"][0] for message in messages[:2]]
        assert all(set(item) == {"ref", "filename"} for item in attachments)
        selection = [{"ref": item["ref"]} for item in attachments]
        originals = manager.resolve_attachment_refs("ou_requester", "oc_123", selection)
        assert [item["file_key"] for item in originals] == ["own", "other"]
        assert messages[1]["sender"] == "ou_other"
        assert messages[2]["content"] == "其他人的问题描述"
        with pytest.raises(ValueError, match="不属于当前会话"):
            manager.resolve_attachment_refs("ou_other", "oc_123", selection)

    @pytest.mark.asyncio
    async def test_missing_requester_cannot_save_attachment_candidates(self):
        fc = MagicMock()
        fc.list_chat_messages.return_value = [
            msg("1", "image", '{"image_key":"img_1"}', open_id="ou_1"),
            msg("2", "text", json.dumps({"text": "保留讨论内容"}), open_id="ou_1"),
        ]

        result = await feishu_tools.get_chat_history(
            10, feishu_client=fc, chat_id="oc_123")

        assert "保存失败" in result["error"]
        assert "messages" not in result

    @pytest.mark.asyncio
    async def test_other_users_drive_links_are_available_as_materials(self):
        fc = MagicMock()
        fc.list_chat_messages.return_value = [
            msg(
                "1", "text",
                json.dumps({
                    "text": "https://example.feishu.cn/file/boxcn1234567890abc",
                }),
                open_id="ou_other",
            ),
            msg("2", "text", json.dumps({"text": "保留讨论"}), open_id="ou_other"),
        ]

        manager = _manager()
        result = await feishu_tools.get_chat_history(
            10, feishu_client=fc, chat_id="oc_123", open_id="ou_requester",
            create_flow_manager=manager,
        )

        assert len(result["messages"]) == 2
        attachment = result["messages"][0]["attachments"][0]
        original = manager.resolve_attachment_refs("ou_requester", "oc_123", [{"ref": attachment["ref"]}])[0]
        assert original["file_token"] == "boxcn1234567890abc"
        assert original["message_id"] == "1"

    @pytest.mark.asyncio
    async def test_default_minutes(self):
        fc = MagicMock()
        fc.list_chat_messages.return_value = []
        result = await feishu_tools.get_chat_history(
            feishu_client=fc, chat_id="oc_123")
        assert result["minutes"] == 60
        args = fc.list_chat_messages.call_args.args
        assert args[2] - args[1] == 60 * 60

    @pytest.mark.asyncio
    async def test_max_messages_truncated(self):
        fc = MagicMock()
        fc.list_chat_messages.return_value = [
            msg(str(i), "text", json.dumps({"text": f"消息{i}"}))
            for i in range(feishu_tools.MAX_MESSAGES + 10)
        ]
        result = await feishu_tools.get_chat_history(
            feishu_client=fc, chat_id="oc_123")
        assert result["total"] == feishu_tools.MAX_MESSAGES
        assert result["truncated"] is True

    @pytest.mark.asyncio
    async def test_older_files_and_images_are_not_lost_to_text_limit(self):
        client, manager = MagicMock(), _manager()
        client.list_chat_messages.return_value = [
            msg(str(index), "text", '{"text":"讨论"}') for index in range(60)
        ] + [
            msg("om_file", "file", '{"file_key":"shared_file"}', open_id="ou_other"),
            msg("om_image", "image", '{"image_key":"shared_image"}', open_id="ou_another"),
        ]
        result = await feishu_tools.get_chat_history(
            feishu_client=client, open_id="ou_1", chat_id="oc_1", create_flow_manager=manager,
        )
        manifest = manager.get_attachment_manifest("ou_1", "oc_1")
        assert result["total"] == 52 and result["truncated"]
        assert [message["type"] for message in result["messages"][-2:]] == ["file", "image"]
        originals = manager.resolve_attachment_refs("ou_1", "oc_1", [{"ref": item["ref"]} for item in manifest])
        assert [item["message_id"] for item in originals] == ["om_file", "om_image"]

    @pytest.mark.asyncio
    async def test_more_than_50_attachments_are_all_returned(self):
        client, manager = MagicMock(), _manager()
        client.list_chat_messages.return_value = [
            msg(str(index), "file", json.dumps({"file_key": f"file_{index}"}), open_id="ou_other")
            for index in range(60)
        ]
        result = await feishu_tools.get_chat_history(
            feishu_client=client, open_id="ou_1", chat_id="oc_1", create_flow_manager=manager,
        )
        assert result["total"] == 60 and not result["truncated"]
        assert len(manager.get_attachment_manifest("ou_1", "oc_1")) == 60

    @pytest.mark.asyncio
    async def test_incomplete_history_does_not_publish_partial_candidates(self):
        from src.feishu_client import FeishuClientError

        client, manager = MagicMock(), _manager()
        client.list_chat_messages.side_effect = FeishuClientError("材料尚未读完整")
        result = await feishu_tools.get_chat_history(
            feishu_client=client, open_id="ou_1", chat_id="oc_1", create_flow_manager=manager,
        )
        assert "材料尚未读完整" in result["error"]
        assert manager.get_attachment_manifest("ou_1", "oc_1") == []

    @pytest.mark.asyncio
    async def test_missing_context(self):
        result = await feishu_tools.get_chat_history(feishu_client=None, chat_id=None)
        assert "error" in result

    @pytest.mark.asyncio
    async def test_failure(self):
        fc = MagicMock()
        fc.list_chat_messages.side_effect = Exception("no permission")
        result = await feishu_tools.get_chat_history(
            30, feishu_client=fc, chat_id="oc_123")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_store_failure_returns_no_unusable_refs(self):
        client, manager = MagicMock(), _manager(MagicMock())
        manager._redis.get.return_value = None
        manager._redis.setex.side_effect = RuntimeError("Redis unavailable")
        client.list_chat_messages.return_value = [msg("om_1", "file", '{"file_key":"key"}')]
        result = await feishu_tools.get_chat_history(
            feishu_client=client, open_id="ou_1", chat_id="oc_1", create_flow_manager=manager,
        )
        assert "保存失败" in result["error"]
        assert "messages" not in result

    @pytest.mark.asyncio
    async def test_successful_empty_read_invalidates_previous_batch(self):
        manager, client = _manager(), MagicMock()
        manager.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "old"}])
        client.list_chat_messages.return_value = []
        result = await feishu_tools.get_chat_history(
            feishu_client=client, open_id="ou_1", chat_id="oc_1", create_flow_manager=manager,
        )
        assert result["messages"] == []
        assert manager.get_attachment_manifest("ou_1", "oc_1") == []


@pytest.mark.asyncio
async def test_read_prd_reuses_tool_context_without_separate_flow():
    url = "https://example.feishu.cn/docx/doccn1234567890"
    client = MagicMock()
    client.read_document.return_value = {"url": url, "title": "登录需求", "content": "支持扫码登录"}
    result = await feishu_tools.read_feishu_document(
        url, feishu_client=client, document_urls=[url], open_id="ou_1", chat_id="oc_1",
    )
    assert result["content"] == "支持扫码登录"
    assert "warnings" not in result
    client.read_document.assert_called_once_with(url)


@pytest.mark.asyncio
async def test_read_prd_cannot_use_model_invented_link():
    client = MagicMock()
    result = await feishu_tools.read_feishu_document(
        "https://example.feishu.cn/docx/doccn1234567890", feishu_client=client, document_urls=[],
        open_id="ou_1", chat_id="oc_1",
    )
    assert "error" in result
    client.read_document.assert_not_called()


@pytest.mark.asyncio
async def test_read_prd_feishu_permission_error_is_not_bypassed():
    url = "https://example.feishu.cn/docx/doccn1234567890"
    client = MagicMock()
    client.read_document.side_effect = ValueError("飞书拒绝文档操作")
    with pytest.raises(ValueError, match="飞书拒绝"):
        await feishu_tools.read_feishu_document(
            url, feishu_client=client, document_urls=[url], open_id="ou_1", chat_id="oc_1",
        )
    client.read_document.assert_called_once_with(url)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_identity", ["open_id", "chat_id"])
async def test_read_prd_requires_sender_session(missing_identity):
    url = "https://example.feishu.cn/docx/doccn1234567890"
    client = MagicMock()
    context = {"feishu_client": client, "document_urls": [url], "open_id": "ou_1", "chat_id": "oc_1"}
    context[missing_identity] = ""
    result = await feishu_tools.read_feishu_document(url, **context)
    assert "error" in result
    client.read_document.assert_not_called()
