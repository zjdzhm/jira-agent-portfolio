"""测试飞书客户端模块"""

import json
import pytest
from unittest.mock import MagicMock, patch, PropertyMock

from src.feishu_client import FeishuClient, FeishuClientError


@pytest.fixture
def mock_client():
    """创建 FeishuClient 并 mock 底层 lark Client"""
    with patch("src.feishu_client.lark.Client.builder") as builder:
        builder_instance = MagicMock()
        builder.return_value = builder_instance
        client_obj = MagicMock()
        builder_instance.build.return_value = client_obj
        config = MagicMock(feishu_app_id="cli_test", feishu_app_secret="secret", log_level="INFO")
        fc = FeishuClient(config)
        fc._client = client_obj
        yield fc, client_obj


class TestFeishuClient:
    def test_send_text(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        client.im.v1.message.create.return_value = resp
        fc.send_text("oc_123", "Hello")

    def test_send_text_failure(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=999, msg="error")
        client.im.v1.message.create.return_value = resp
        with pytest.raises(FeishuClientError):
            fc.send_text("oc_123", "Hello")

    @pytest.mark.parametrize("sender_id", ["ou_1", "ou_other"])
    def test_validates_resource_belongs_to_current_chat(self, mock_client, sender_id):
        fc, client = mock_client
        message = MagicMock(
            chat_id="oc_1",
            sender=MagicMock(sender_type="user", id=sender_id),
            body=MagicMock(content='{"file_key":"file_v2_a"}'),
        )
        client.im.v1.message.get.return_value = MagicMock(
            code=0, data=MagicMock(items=[message]),
        )

        fc.validate_message_resource_owner(
            "om_1", "file_v2_a", "file", "oc_1", "ou_1",
        )

        request = client.im.v1.message.get.call_args.args[0]
        assert request.message_id == "om_1"
        assert request.user_id_type == "open_id"

    @pytest.mark.parametrize(
        ("chat_id", "sender_id", "content"),
        [
            ("oc_other", "ou_1", '{"file_key":"file_v2_a"}'),
            ("oc_1", "", '{"file_key":"file_v2_a"}'),
            ("oc_1", "ou_1", '{"file_key":"file_v2_other"}'),
        ],
    )
    def test_rejects_resource_outside_request_scope(
        self, mock_client, chat_id, sender_id, content,
    ):
        fc, client = mock_client
        message = MagicMock(
            chat_id=chat_id,
            sender=MagicMock(sender_type="user", id=sender_id),
            body=MagicMock(content=content),
        )
        client.im.v1.message.get.return_value = MagicMock(
            code=0, data=MagicMock(items=[message]),
        )

        with pytest.raises(FeishuClientError, match="附件"):
            fc.validate_message_resource_owner(
                "om_1", "file_v2_a", "file", "oc_1", "ou_1",
            )

    @pytest.mark.parametrize("sender_id", ["ou_1", "ou_other"])
    def test_validates_drive_link_belongs_to_current_chat(self, mock_client, sender_id):
        fc, client = mock_client
        message = MagicMock(
            chat_id="oc_1",
            sender=MagicMock(sender_type="user", id=sender_id),
            body=MagicMock(content=(
                '{"text":"https://example.feishu.cn/file/boxcn1234567890abc"}'
            )),
        )
        client.im.v1.message.get.return_value = MagicMock(
            code=0, data=MagicMock(items=[message]),
        )

        fc.validate_drive_file_owner(
            "om_1", "boxcn1234567890abc", "oc_1", "ou_1",
        )

    @pytest.mark.parametrize("content", [
        '{"file_key":"folder_1","file_name":"现场资料"}',
        '{"files":[{"file_key":"folder_1","is_folder":true}]}',
    ])
    @pytest.mark.parametrize("sender_id", ["ou_1", "ou_other"])
    def test_validates_message_folder_owner(self, mock_client, content, sender_id):
        fc, client = mock_client
        message = MagicMock(
            chat_id="oc_1",
            sender=MagicMock(sender_type="user", id=sender_id),
            body=MagicMock(content=content),
        )
        client.im.v1.message.get.return_value = MagicMock(
            code=0, data=MagicMock(items=[message]),
        )

        fc.validate_message_folder_owner(
            "om_1", "folder_1", "oc_1", "ou_1",
        )

    def test_rejects_drive_token_not_present_in_requester_message(self, mock_client):
        fc, client = mock_client
        message = MagicMock(
            chat_id="oc_1",
            sender=MagicMock(sender_type="user", id="ou_1"),
            body=MagicMock(content=(
                '{"text":"https://example.feishu.cn/file/boxcn1234567890abc"}'
            )),
        )
        client.im.v1.message.get.return_value = MagicMock(
            code=0, data=MagicMock(items=[message]),
        )

        with pytest.raises(FeishuClientError, match="云盘文件"):
            fc.validate_drive_file_owner(
                "om_1", "boxcn0000000000bad", "oc_1", "ou_1",
            )

    @pytest.mark.parametrize("message_id,chat_id,requester", [
        ("", "oc_1", "ou_1"), ("om_1", "", "ou_1"), ("om_1", "oc_1", ""),
    ])
    def test_material_validation_requires_request_context(self, mock_client, message_id, chat_id, requester):
        feishu, client = mock_client
        with pytest.raises(FeishuClientError, match="缺少"):
            feishu.validate_message_resource_owner(message_id, "file_1", "file", chat_id, requester)
        client.im.v1.message.get.assert_not_called()

    @pytest.mark.parametrize("sender_type", ["app", "system"])
    def test_materials_must_come_from_member_messages(self, mock_client, sender_type):
        feishu, client = mock_client
        client.im.v1.message.get.return_value = MagicMock(code=0, data=MagicMock(items=[MagicMock(
            chat_id="oc_1", sender=MagicMock(sender_type=sender_type, id="sender"),
        )]))
        with pytest.raises(FeishuClientError, match="当前群的成员消息"):
            feishu.validate_message_folder_owner("om_1", "folder_1", "oc_1", "ou_1")

    def test_send_card(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        client.im.v1.message.create.return_value = resp
        fc.send_card("oc_123", {"header": {"title": "t"}})

    def test_reply_text(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        client.im.v1.message.create.return_value = resp
        fc.reply_text("om_123", "Reply")

    def test_reply_card(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        client.im.v1.message.create.return_value = resp
        fc.reply_card("om_123", {"header": {"title": "t"}})

    def test_update_message(self, mock_client):
        fc, client = mock_client
        with patch("httpx.post") as tok, patch("httpx.patch") as upd:
            tok.return_value.json.return_value = {"tenant_access_token": "t"}
            upd.return_value.json.return_value = {"code": 0, "data": {}}
            fc.update_message("om_123", {"header": {"title": "t"}})

    def test_create_chat(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        resp.data.chat_id = "oc_new"
        client.im.v1.chat.create.return_value = resp
        assert fc.create_chat("测试群", ["ou_1"]) == "oc_new"

    def test_create_chat_empty_id(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        resp.data.chat_id = ""
        client.im.v1.chat.create.return_value = resp
        with pytest.raises(FeishuClientError):
            fc.create_chat("测试群", ["ou_1"])

    def test_delete_chat(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        client.im.v1.chat.delete.return_value = resp
        assert fc.delete_chat("oc_1") is True

    def test_delete_chat_failure(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=999, msg="err")
        client.im.v1.chat.delete.return_value = resp
        with pytest.raises(FeishuClientError):
            fc.delete_chat("oc_1")

    def test_add_chat_members(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        client.im.v1.chat_members.create.return_value = resp
        assert fc.add_chat_members("oc_1", ["ou_a", "ou_b"]) == []
        client.im.v1.chat_members.create.assert_called_once()
        req = client.im.v1.chat_members.create.call_args.args[0]
        # 请求应带 chat_id 和成员列表
        assert req.chat_id == "oc_1"
        assert req.request_body.id_list == ["ou_a", "ou_b"]

    def test_add_chat_members_empty(self, mock_client):
        fc, client = mock_client
        assert fc.add_chat_members("oc_1", []) == []
        client.im.v1.chat_members.create.assert_not_called()

    def test_add_chat_members_partial_failure(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        resp.data.invalid_id_list = ["ou_a"]
        resp.data.not_existed_id_list = []
        resp.data.pending_approval_id_list = ["ou_b"]
        client.im.v1.chat_members.create.return_value = resp
        failed = fc.add_chat_members("oc_1", ["ou_a", "ou_b"])
        # 无效/不存在/待审批的用户都应返回给调用方
        assert sorted(failed) == ["ou_a", "ou_b"]

    def test_add_chat_members_failure(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=999, msg="err")
        client.im.v1.chat_members.create.return_value = resp
        with pytest.raises(FeishuClientError):
            fc.add_chat_members("oc_1", ["ou_a"])

    def test_remove_chat_members(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        client.im.v1.chat_members.delete.return_value = resp
        assert fc.remove_chat_members("oc_1", ["ou_a"]) == []
        req = client.im.v1.chat_members.delete.call_args.args[0]
        assert req.chat_id == "oc_1"
        assert req.request_body.id_list == ["ou_a"]

    def test_remove_chat_members_failure(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=999, msg="err")
        client.im.v1.chat_members.delete.return_value = resp
        with pytest.raises(FeishuClientError):
            fc.remove_chat_members("oc_1", ["ou_a"])

    def test_get_user_by_email(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        info = MagicMock()
        info.email = "hejie@sailyond.com"
        info.user_id = "ou_hejie"
        resp.data.user_list = [info]
        client.contact.v3.user.batch_get_id.return_value = resp
        r = fc.get_user_by_email("hejie@sailyond.com")
        assert r["open_id"] == "ou_hejie"
        assert r["email"] == "hejie@sailyond.com"

    def test_get_user_by_email_not_found(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        resp.data.user_list = []
        client.contact.v3.user.batch_get_id.return_value = resp
        r = fc.get_user_by_email("nobody@sailyond.com")
        assert r is None


    def test_get_user_by_open_id(self, mock_client):
        fc, client = mock_client
        resp = MagicMock(code=0)
        resp.data.user.open_id = "ou_1"
        resp.data.user.name = "张三"
        resp.data.user.email = ""
        resp.data.user.user_id = "uid"
        type(resp.data.user).employee_no = PropertyMock(return_value="EMP001")
        type(resp.data.user).enterprise_email = PropertyMock(return_value="z@c.com")
        client.contact.v3.user.get.return_value = resp
        r = fc.get_user_by_open_id("ou_1")
        assert r["employee_no"] == "EMP001"
        assert r["enterprise_email"] == "z@c.com"

    def test_get_user_by_open_id_not_found(self, mock_client):
        fc, client = mock_client
        client.contact.v3.user.get.return_value = MagicMock(code=999)
        assert fc.get_user_by_open_id("ou_x") is None

    def test_get_user_department_names(self, mock_client):
        fc, client = mock_client
        user_response = MagicMock(code=0)
        user_response.data.user.department_ids = ["od_delivery", "od_other"]
        client.contact.v3.user.get.return_value = user_response
        north = MagicMock(code=0)
        north.data.department.name = "华北交付"
        other = MagicMock(code=0)
        other.data.department.name = "技术中心"
        client.contact.v3.department.get.side_effect = [north, other]

        assert fc.get_user_department_names("ou_1") == ["华北交付", "技术中心"]
        user_request = client.contact.v3.user.get.call_args.args[0]
        assert user_request.user_id == "ou_1"
        assert user_request.department_id_type == "open_department_id"

    def test_get_user_department_names_returns_empty_on_user_error(self, mock_client):
        fc, client = mock_client
        client.contact.v3.user.get.return_value = MagicMock(
            code=999, msg="forbidden", data=None,
        )

        assert fc.get_user_department_names("ou_1") == []
        client.contact.v3.department.get.assert_not_called()


class TestDownloadMessageResource:
    @staticmethod
    def _stream_response(status_code=200, chunks=None, headers=None, body=b""):
        response = MagicMock(status_code=status_code, headers=headers or {})
        response.iter_bytes.return_value = chunks or []
        response.iter_raw.return_value = chunks or []
        response.read.return_value = body
        stream = MagicMock()
        stream.__enter__.return_value = response
        stream.__exit__.return_value = False
        return stream

    def test_download_image(self, mock_client):
        fc, _ = mock_client
        stream = self._stream_response(
            chunks=[b"\xff\xd8\xff..."], headers={"X-Tt-FileName": ""},
        )
        with patch("httpx.stream", return_value=stream) as mock_stream, \
                patch.object(fc, "_tenant_token", return_value="tok"):
            content, fname = fc.download_message_resource("om_1", "img_v2_a", "image")
        assert content == b"\xff\xd8\xff..."
        assert fname.endswith(".jpg")  # magic bytes 探测
        mock_stream.assert_called_once()
        assert mock_stream.call_args.args[1].startswith(
            "https://open.feishu.cn/open-apis/im/v1/messages/om_1/resources/img_v2_a"
        )
        assert mock_stream.call_args.kwargs["params"] == {"type": "image"}

    def test_download_with_server_filename(self, mock_client):
        fc, _ = mock_client
        stream = self._stream_response(
            chunks=[b"data"],
            headers={"X-Tt-FileName": "%E6%B5%8B%E8%AF%95%E6%8A%A5%E5%91%8A.pdf"},
        )
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            content, fname = fc.download_message_resource("om_1", "file_v2_b", "file")
        assert fname == "测试报告.pdf"  # URL 解码

    def test_download_uses_filename_hint_when_header_missing(self, mock_client):
        fc, _ = mock_client
        stream = self._stream_response(chunks=[b"unknown"])
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            _, fname = fc.download_message_resource(
                "om_1", "file_v2_b", "file", filename_hint="现场日志.txt",
            )
        assert fname == "现场日志.txt"

    def test_download_sanitizes_filename_hint(self, mock_client):
        fc, _ = mock_client
        stream = self._stream_response(chunks=[b"unknown"])
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            _, fname = fc.download_message_resource(
                "om_1", "file_v2_b", "file",
                filename_hint="../../目录/现场[日志].txt",
            )
        assert fname == "现场_日志_.txt"

    def test_download_parses_content_disposition_filename(self, mock_client):
        fc, _ = mock_client
        stream = self._stream_response(
            chunks=[b"unknown"],
            headers={
                "Content-Disposition":
                    "attachment; filename*=UTF-8''%E6%B5%8B%E8%AF%95%E8%A7%86%E9%A2%91.mp4"
            },
        )
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            _, fname = fc.download_message_resource("om_1", "file_v2_b", "file")
        assert fname == "测试视频.mp4"

    def test_download_stops_when_content_length_exceeds_limit(self, mock_client):
        from src.feishu_client import FeishuResourceTooLarge

        fc, _ = mock_client
        stream = self._stream_response(
            chunks=[b"should-not-read"], headers={"Content-Length": "101"},
        )
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            with pytest.raises(FeishuResourceTooLarge):
                fc.download_message_resource(
                    "om_1", "file_v2_b", "file",
                    filename_hint="大视频.mp4", max_bytes=100,
                )
        stream.__enter__.return_value.iter_bytes.assert_not_called()

    def test_exact_limit_is_routed_to_large_attachment_flow(self, mock_client):
        from src.feishu_client import FeishuResourceTooLarge

        fc, _ = mock_client
        stream = self._stream_response(
            chunks=[b"should-not-read"], headers={"Content-Length": "100"},
        )
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            with pytest.raises(FeishuResourceTooLarge):
                fc.download_message_resource(
                    "om_1", "file_v2_b", "file", max_bytes=100,
                )

    def test_download_to_temp_preserves_name_and_size(self, mock_client):
        import os

        fc, _ = mock_client
        stream = self._stream_response(
            status_code=200,
            chunks=[b"hello", b" world"],
            headers={"X-Tt-FileName": "现场日志.txt"},
        )
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            path, filename, size = fc.download_message_resource_to_temp(
                "om_1", "file_v2_b", "file", max_bytes=100,
            )
        try:
            assert filename == "现场日志.txt"
            assert size == 11
            with open(path, "rb") as downloaded:
                assert downloaded.read() == b"hello world"
        finally:
            os.unlink(path)

    def test_download_to_temp_checks_range_total_before_body(self, mock_client):
        from src.feishu_client import FeishuResourceTooLarge

        fc, _ = mock_client
        stream = self._stream_response(
            status_code=200, chunks=[b"should-not-read"],
            headers={"Content-Length": "100"},
        )
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            with pytest.raises(FeishuResourceTooLarge):
                fc.download_message_resource_to_temp(
                    "om_1", "file_v2_b", "file",
                    filename_hint="2G录像.zip", max_bytes=100,
                )
        stream.__enter__.return_value.iter_bytes.assert_not_called()

    def test_download_to_temp_uses_normal_stream_without_range(self, mock_client):
        import os

        fc, _ = mock_client
        stream = self._stream_response(
            status_code=200, chunks=[b"ok"],
        )
        with patch("httpx.stream", return_value=stream) as http_stream, \
                patch.object(fc, "_tenant_token", return_value="tok"):
            path, _, _ = fc.download_message_resource_to_temp(
                "om_1", "file_v2_b", "file",
                filename_hint="small.bin", max_bytes=100,
        )
        try:
            headers = http_stream.call_args.kwargs["headers"]
            assert "Range" not in headers
            assert headers["Accept-Encoding"] == "identity"
        finally:
            os.unlink(path)

    @pytest.mark.parametrize("total_count, child_count", [(7, 4), (999, 99), (None, None)])
    def test_expands_nested_message_folder(self, mock_client, total_count, child_count):
        fc, _ = mock_client
        payload = {
            "code": 0,
            "data": {
                "all_count": total_count,
                "items": [
                    {"file_key": "f1", "name": "说明.txt", "size": "4", "is_folder": False},
                    {
                        "file_key": "sub1", "name": "日志", "is_folder": True,
                        "children_count": child_count,
                        "children": [{
                            "file_key": f"child_{index}", "name": f"trace{index}.unknown",
                            "size": "8", "is_folder": False,
                        } for index in range(4)],
                    },
                ],
            },
        }
        stream = self._stream_response(
            status_code=200, chunks=[json.dumps(payload).encode()],
        )
        http_client = MagicMock()
        http_client.stream.return_value = stream
        manager = MagicMock()
        manager.__enter__.return_value = http_client
        manager.__exit__.return_value = False

        with patch("httpx.Client", return_value=manager), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            tree = fc.expand_message_folder("om_1", "folder_1", "现场资料")

        assert tree["directories"] == ["现场资料", "现场资料/日志"]
        assert [item["filename"] for item in tree["files"]] == [
            "说明.txt", "trace0.unknown", "trace1.unknown", "trace2.unknown", "trace3.unknown",
        ]
        assert tree["files"][1]["relative_directory"] == "现场资料/日志"
        request = http_client.stream.call_args
        assert request.kwargs["params"] == {
            "srctype": "message", "srcid": "om_1", "recursive": "true",
        }

    def test_folder_without_embedded_children_is_fetched(self, mock_client):
        fc, _ = mock_client
        root = {"code": 0, "data": {"items": [{
            "file_key": "sub", "name": "子目录", "is_folder": True,
            "children_count": 0,
        }]}}
        child = {"code": 0, "data": {"items": [{
            "file_key": "file", "name": "材料.xyz", "is_folder": False,
        }]}}
        with patch.object(fc, "_fetch_message_folder_tree", side_effect=[root, child]) as fetch:
            tree = fc.expand_message_folder("om_1", "root", "现场资料")

        assert [call.args for call in fetch.call_args_list] == [
            ("om_1", "root"), ("om_1", "sub"),
        ]
        assert tree["directories"] == ["现场资料", "现场资料/子目录"]
        assert tree["files"][0]["relative_directory"] == "现场资料/子目录"
        assert tree["files"][0]["filename"] == "材料.xyz"

    def test_empty_message_folder_is_preserved(self, mock_client):
        fc, _ = mock_client
        payload = {"code": 0, "data": {"all_count": 1, "items": []}}
        with patch.object(fc, "_fetch_message_folder_tree", return_value=payload):
            tree = fc.expand_message_folder("om_1", "root", "空目录")
        assert tree == {"directories": ["空目录"], "files": []}

    def test_range_download_writes_all_chunks(self, mock_client):
        import os

        fc, _ = mock_client
        first = self._stream_response(
            status_code=206,
            chunks=[b"abcd"],
            headers={"Content-Range": "bytes 0-3/6", "ETag": '"v1"'},
        )
        second = self._stream_response(
            status_code=206,
            chunks=[b"ef"],
            headers={"Content-Range": "bytes 4-5/6", "ETag": '"v1"'},
        )
        http_client = MagicMock()
        http_client.stream.side_effect = [first, second]
        manager = MagicMock()
        manager.__enter__.return_value = http_client
        manager.__exit__.return_value = False

        with patch("httpx.Client", return_value=manager), \
                patch.object(fc, "_tenant_token", return_value="tok"), \
                patch("src.feishu_client._TRANSFER_CHUNK_BYTES", 4), \
                patch("src.feishu_client.shutil.disk_usage") as disk_usage:
            disk_usage.return_value.free = 1024 * 1024 * 1024
            path, filename, size = fc.download_message_resource_by_ranges_to_temp(
                "om_1", "file_v2_b", "file", filename_hint="large.bin",
            )

        try:
            assert filename == "large.bin"
            assert size == 6
            with open(path, "rb") as downloaded:
                assert downloaded.read() == b"abcdef"
            assert http_client.stream.call_args_list[0].kwargs["headers"]["Range"] == "bytes=0-3"
            assert http_client.stream.call_args_list[1].kwargs["headers"]["Range"] == "bytes=4-7"
        finally:
            os.unlink(path)

    def test_iter_material_ranges_yields_without_temp_file(self, mock_client):
        fc, _ = mock_client
        chunk_size = 1024 * 1024
        stream = self._stream_response(
            status_code=200, chunks=[b"a" * chunk_size, b"b"],
            headers={
                "Content-Length": str(chunk_size + 1),
                "ETag": '"v1"',
            },
        )

        with patch("httpx.stream", return_value=stream) as http_stream, \
                patch.object(fc, "_tenant_token", return_value="tok"):
            chunks = list(fc.iter_material_ranges({
                "source_type": "message_resource", "message_id": "om_1",
                "file_key": "file_1", "type": "file", "filename": "log.zip",
            }, chunk_bytes=chunk_size))

        assert [item.end for item in chunks] == [chunk_size - 1, chunk_size]
        assert chunks[-1].total_size == chunk_size + 1
        assert chunks[-1].etag == '"v1"'
        assert "Range" not in http_stream.call_args.kwargs["headers"]

    def test_message_material_resume_skips_uploaded_prefix(self, mock_client):
        fc, _ = mock_client
        chunk_size = 1024 * 1024
        stream = self._stream_response(
            status_code=200,
            chunks=[b"a" * chunk_size, b"b" * chunk_size],
            headers={"Content-Length": str(chunk_size * 2), "ETag": '"v1"'},
        )

        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            chunks = list(fc.iter_material_ranges({
                "source_type": "message_resource", "message_id": "om_1",
                "file_key": "file_1", "type": "file", "filename": "log.zip",
            }, start_offset=chunk_size, chunk_bytes=chunk_size,
                expected_total=chunk_size * 2, expected_etag='"v1"'))

        assert len(chunks) == 1
        assert chunks[0].start == chunk_size
        assert chunks[0].data == b"b" * chunk_size

    @pytest.mark.parametrize("declared_size, body, uses_ranges", [
        (4, b"data", False), (5, b"hello", True),
        (None, b"data", False), (None, b"hello", True), (1, b"hello", True),
    ])
    def test_message_download_chooses_mode_by_size(
        self, mock_client, declared_size, body, uses_ranges,
    ):
        fc, _ = mock_client
        plain = self._stream_response(
            chunks=[body], headers={"Content-Length": str(len(body))},
        )
        partial = self._stream_response(
            status_code=206, chunks=[body],
            headers={"Content-Range": f"bytes 0-{len(body) - 1}/{len(body)}"},
        )
        with patch("src.feishu_client._MESSAGE_DIRECT_DOWNLOAD_BYTES", 4), \
                patch("httpx.stream", return_value=plain) as direct_request, \
                patch("httpx.Client") as manager, \
                patch.object(fc, "_tenant_token", return_value="tok"):
            range_request = manager.return_value.__enter__.return_value.stream
            range_request.return_value = partial
            chunks = list(fc.iter_material_ranges({
                "source_type": "message_resource", "message_id": "om_1",
                "file_key": "file_1", "type": "file", "filename": "材料.bin",
                "size": declared_size,
            }))
        assert b"".join(chunk.data for chunk in chunks) == body
        assert range_request.called is uses_ranges
        if direct_request.called:
            assert "Range" not in direct_request.call_args.kwargs["headers"]

    def test_folder_file_download_ignores_individual_size_threshold(self, mock_client):
        fc, _ = mock_client
        plain = self._stream_response(
            chunks=[b"hello"], headers={"Content-Length": "5"},
        )
        with patch("src.feishu_client._MESSAGE_DIRECT_DOWNLOAD_BYTES", 4), \
                patch("httpx.stream", return_value=plain) as direct_request, \
                patch("httpx.Client") as manager, \
                patch.object(fc, "_tenant_token", return_value="tok"):
            chunks = list(fc.iter_material_ranges({
                "source_type": "message_resource", "message_id": "om_1",
                "file_key": "file_1", "type": "file", "filename": "材料.bin",
                "origin_folder_key": "folder_1", "size": 5,
            }))
        assert b"".join(chunk.data for chunk in chunks) == b"hello"
        assert "Range" not in direct_request.call_args.kwargs["headers"]
        manager.assert_not_called()

    @pytest.mark.parametrize("origin_folder_key", ["", "folder_1"])
    def test_message_size_limit_switches_to_range_download(self, mock_client, origin_folder_key):
        fc, _ = mock_client
        rejected = self._stream_response(
            status_code=400, body=b'{"code":234037,"msg":"file size exceeds limit"}',
        )
        partial = self._stream_response(
            status_code=206, chunks=[b"data"], headers={"Content-Range": "bytes 0-3/4"},
        )
        with patch("httpx.stream", return_value=rejected), \
                patch("httpx.Client") as manager, \
                patch.object(fc, "_tenant_token", return_value="tok"):
            manager.return_value.__enter__.return_value.stream.return_value = partial
            chunks = list(fc.iter_material_ranges({
                "source_type": "message_resource", "message_id": "om_1",
                "file_key": "file_1", "type": "file", "filename": "材料.bin",
                "origin_folder_key": origin_folder_key,
            }))
        assert b"".join(chunk.data for chunk in chunks) == b"data"

    def test_generic_download_error_does_not_switch_to_ranges(self, mock_client):
        fc, _ = mock_client
        failed = self._stream_response(status_code=500, body=b"unavailable")
        with patch("httpx.stream", return_value=failed), \
                patch("httpx.Client") as manager, \
                patch.object(fc, "_tenant_token", return_value="tok"):
            with pytest.raises(FeishuClientError, match="HTTP 500"):
                list(fc.iter_material_ranges({
                    "source_type": "message_resource", "message_id": "om_1",
                    "file_key": "file_1", "type": "file",
                }))
        manager.assert_not_called()

    def test_material_range_final_request_stops_at_file_end(self, mock_client):
        fc, _ = mock_client
        http_client = MagicMock()
        http_client.stream.side_effect = [
            self._stream_response(
                status_code=206, chunks=[b"abcd"],
                headers={"Content-Range": "bytes 0-3/6"},
            ),
            self._stream_response(
                status_code=206, chunks=[b"ef"],
                headers={"Content-Range": "bytes 4-5/6"},
            ),
        ]
        chunks = list(fc._iter_ranges(
            http_client, "https://example.invalid/file", {}, "file", "token",
            "材料.bin", 0, 4, 0, "",
        ))
        assert b"".join(chunk.data for chunk in chunks) == b"abcdef"
        assert http_client.stream.call_args.kwargs["headers"]["Range"] == "bytes=4-5"

    def test_range_retry_honors_retry_after_and_reports_status(self, mock_client):
        fc, _ = mock_client
        unavailable = self._stream_response(
            status_code=503, headers={"Retry-After": "7"},
        )
        success = self._stream_response(
            status_code=206, chunks=[b"data"],
            headers={"Content-Range": "bytes 0-3/4"},
        )
        http_client = MagicMock()
        http_client.stream.side_effect = [unavailable, success]

        with patch("src.feishu_client.time.sleep") as sleep:
            data, _, range_end, total_size = fc._download_one_range(
                http_client, "https://example.invalid/resource", {},
                0, 3, "", "token",
            )

        assert data == b"data"
        assert (range_end, total_size) == (3, 4)
        sleep.assert_called_once_with(7.0)

    def test_range_retry_final_error_keeps_http_status(self, mock_client):
        fc, _ = mock_client
        http_client = MagicMock()
        http_client.stream.side_effect = [
            self._stream_response(status_code=500) for _ in range(3)
        ]

        with patch("src.feishu_client.time.sleep") as sleep, \
                pytest.raises(FeishuClientError, match="HTTP 500"):
            fc._download_one_range(
                http_client, "https://example.invalid/resource", {},
                0, 3, "", "token",
            )

        assert [call.args[0] for call in sleep.call_args_list] == [2.0, 5.0]

    def test_drive_range_download_uses_drive_endpoint(self, mock_client):
        import os

        fc, _ = mock_client
        response = self._stream_response(
            status_code=206,
            chunks=[b"data"],
            headers={"Content-Range": "bytes 0-3/4"},
        )
        http_client = MagicMock()
        http_client.stream.return_value = response
        manager = MagicMock()
        manager.__enter__.return_value = http_client
        manager.__exit__.return_value = False

        with patch("httpx.Client", return_value=manager), \
                patch.object(fc, "_tenant_token", return_value="tok"), \
                patch("src.feishu_client._TRANSFER_CHUNK_BYTES", 4), \
                patch("src.feishu_client.shutil.disk_usage") as disk_usage:
            disk_usage.return_value.free = 1024 * 1024 * 1024
            path, filename, size = fc.download_drive_file_by_ranges_to_temp(
                "boxcn1234567890abc", filename_hint="video.mp4",
            )

        try:
            assert filename == "video.mp4"
            assert size == 4
            request = http_client.stream.call_args
            assert request.args[1].endswith(
                "/drive/v1/files/boxcn1234567890abc/download"
            )
            assert request.kwargs["params"] == {}
        finally:
            os.unlink(path)

    def test_drive_range_download_guesses_name_when_headers_omit_it(self, mock_client):
        import os

        fc, _ = mock_client
        response = self._stream_response(
            status_code=206,
            chunks=[b"PK\x03\x04"],
            headers={"Content-Range": "bytes 0-3/4"},
        )
        http_client = MagicMock()
        http_client.stream.return_value = response
        manager = MagicMock()
        manager.__enter__.return_value = http_client
        manager.__exit__.return_value = False

        with patch("httpx.Client", return_value=manager), \
                patch.object(fc, "_tenant_token", return_value="tok"), \
                patch("src.feishu_client._TRANSFER_CHUNK_BYTES", 4), \
                patch("src.feishu_client.shutil.disk_usage") as disk_usage:
            disk_usage.return_value.free = 1024 * 1024 * 1024
            path, filename, _ = fc.download_drive_file_by_ranges_to_temp(
                "boxcn1234567890abc",
            )

        try:
            assert filename.endswith(".zip")
        finally:
            os.unlink(path)

    def test_download_failure(self, mock_client):
        fc, _ = mock_client
        stream = self._stream_response(status_code=400, body=b"bad request")
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            with pytest.raises(FeishuClientError, match="下载消息"):
                fc.download_message_resource("om_1", "img_v2_a", "image")

    def test_feishu_size_limit_is_classified(self, mock_client):
        from src.feishu_client import FeishuResourceTooLarge

        fc, _ = mock_client
        stream = self._stream_response(
            status_code=400,
            body=b'{"code":234037,"msg":"Downloaded file size exceeds limit"}',
        )
        with patch("httpx.stream", return_value=stream), \
                patch.object(fc, "_tenant_token", return_value="tok"):
            with pytest.raises(FeishuResourceTooLarge):
                fc.download_message_resource(
                    "om_1", "file_v2_b", "file", filename_hint="10G视频.mp4",
                )


class TestListChatMessages:
    @staticmethod
    def _msg(message_id, content='{"text":"hi"}'):
        """构造真实 lark-oapi Message 对象（message.list 返回的就是这种对象）"""
        from lark_oapi.api.im.v1 import Message
        return Message({
            "message_id": message_id,
            "msg_type": "text",
            "create_time": 1755000000000,
            "sender": {"id": "ou_1", "id_type": "open_id", "sender_type": "user"},
            "body": {"content": content},
        })

    def test_list_with_pagination(self, mock_client):
        fc, client = mock_client
        page1 = MagicMock(
            items=[self._msg("om_2"), self._msg("om_1")],
            has_more=True, page_token="tok2",
        )
        page2 = MagicMock(items=[self._msg("om_0")], has_more=False, page_token=None)
        client.im.v1.message.list.side_effect = [
            MagicMock(code=0, data=page1),
            MagicMock(code=0, data=page2),
        ]
        items = fc.list_chat_messages("oc_123", 1000, 2000)
        assert [i["message_id"] for i in items] == ["om_2", "om_1", "om_0"]
        req1, req2 = client.im.v1.message.list.call_args_list
        r = req1.args[0]
        assert r.container_id == "oc_123"
        assert r.start_time == "1000"
        assert r.end_time == "2000"
        assert r.sort_type == "ByCreateTimeDesc"
        assert r.page_size == 50  # im/v1/messages 的 page_size 上限为 50
        assert req2.args[0].page_token == "tok2"

    def test_single_page_no_more(self, mock_client):
        fc, client = mock_client
        client.im.v1.message.list.return_value = MagicMock(
            code=0, data=MagicMock(items=[self._msg("om_1")], has_more=False, page_token=None),
        )
        items = fc.list_chat_messages("oc_123", 0, 100)
        assert len(items) == 1
        assert client.im.v1.message.list.call_count == 1

    def test_reads_past_five_pages_without_dropping_older_materials(self, mock_client):
        feishu, client = mock_client
        client.im.v1.message.list.side_effect = [MagicMock(code=0, data=MagicMock(
            items=[self._msg(f"om_{index}")], has_more=index < 6, page_token=f"page_{index + 1}",
        )) for index in range(7)]
        result = feishu.list_chat_messages("oc_123", 1000, 2000)
        assert len(result) == 7
        assert result[-1]["message_id"] == "om_6"
        assert client.im.v1.message.list.call_count == 7

    def test_page_limit_raises_instead_of_returning_partial_materials(self, mock_client):
        feishu, client = mock_client
        client.im.v1.message.list.return_value = MagicMock(code=0, data=MagicMock(
            items=[self._msg("om_1")], has_more=True, page_token="next_page",
        ))
        with pytest.raises(FeishuClientError, match="材料尚未读完整"):
            feishu.list_chat_messages("oc_123", 0, 100, max_pages=1)

    @pytest.mark.parametrize("tokens", [[""], ["next", "next"]])
    def test_invalid_pagination_is_not_treated_as_complete(self, mock_client, tokens):
        feishu, client = mock_client
        client.im.v1.message.list.side_effect = [MagicMock(code=0, data=MagicMock(
            items=[self._msg("om_1")], has_more=True, page_token=token,
        )) for token in tokens]
        with pytest.raises(FeishuClientError, match="分页异常"):
            feishu.list_chat_messages("oc_123", 0, 100)
        assert client.im.v1.message.list.call_count == len(tokens)

    def test_history_timeout_does_not_return_partial_materials(self, mock_client):
        feishu, client = mock_client
        client.im.v1.message.list.return_value = MagicMock(code=0, data=MagicMock(
            items=[self._msg("om_1")], has_more=True, page_token="next",
        ))
        with patch("src.feishu_client.time.monotonic", side_effect=[0, 0, 61]):
            with pytest.raises(FeishuClientError, match="读取超时"):
                feishu.list_chat_messages("oc_123", 0, 100)
        assert client.im.v1.message.list.call_count == 1

    def test_message_object_converted_to_dict(self, mock_client):
        """lark Message 模型对象应转成 REST JSON 结构的 dict"""
        client = mock_client[1]
        client.im.v1.message.list.return_value = MagicMock(
            code=0, data=MagicMock(items=[self._msg("om_9")], has_more=False, page_token=None),
        )
        items = mock_client[0].list_chat_messages("oc_123", 0, 100)
        assert items[0]["message_id"] == "om_9"
        assert items[0]["msg_type"] == "text"
        assert items[0]["create_time"] == "1755000000000"  # int → 毫秒字符串
        assert items[0]["content"] == '{"text":"hi"}'      # 来自 body.content
        assert items[0]["sender"]["sender_type"] == "user"
        assert items[0]["sender"]["sender_id"]["open_id"] == "ou_1"

    def test_failure(self, mock_client):
        fc, client = mock_client
        client.im.v1.message.list.return_value = MagicMock(code=999, msg="no permission")
        with pytest.raises(FeishuClientError, match="List messages of chat"):
            fc.list_chat_messages("oc_123", 0, 100)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [
    {"source_type": "message_resource", "type": "image", "file_key": "shared_image", "size": 1},
    {"source_type": "message_resource", "type": "file", "file_key": "shared_file", "size": 1},
    {"source_type": "message_resource", "type": "file", "file_key": "shared_video", "size": 10 * 1024 * 1024},
    {"source_type": "message_folder", "type": "folder", "file_key": "shared_folder"},
    {"source_type": "drive_file", "type": "file", "file_token": "boxcn1234567890abc"},
])
@pytest.mark.parametrize("source_chat", ["oc_1", "oc_other"])
async def test_shared_materials_use_same_scope_in_planning_and_background(mock_client, source, source_chat):
    """同群他人材料可处理；前台下载和后台转存都必须拒绝跨群来源。"""
    from src.agent.attachments import prepare_attachments
    from src.material_transfer import MaterialTransferRunner

    feishu, api = mock_client
    source = {**source, "message_id": "om_shared", "filename": "共享材料"}
    token = source.get("file_key") or source.get("file_token")
    field = "image_key" if source["type"] == "image" else "file_key"
    body = {"text": f"https://example.feishu.cn/file/{token}"} if "file_token" in source else {field: token}
    api.im.v1.message.get.return_value = MagicMock(code=0, data=MagicMock(items=[MagicMock(
        chat_id=source_chat, sender=MagicMock(sender_type="user", id="ou_other"),
        body=MagicMock(content=json.dumps(body)),
    )]))
    feishu.download_message_resource_to_temp = MagicMock(return_value=("", "共享材料", 1))
    plan = await prepare_attachments([source], {"feishu_client": feishu, "chat_id": "oc_1", "open_id": "ou_1"})
    runner = MaterialTransferRunner(MagicMock(), feishu, MagicMock(), MagicMock())
    if source_chat != "oc_1":
        assert plan.failed and not plan.small and not plan.large_sources
        feishu.download_message_resource_to_temp.assert_not_called()
        with pytest.raises(FeishuClientError, match="当前群"):
            runner._validate_owner({"chat_id": "oc_1", "open_id": "ou_1"}, source)
        return
    assert not plan.failed and len(plan.small + plan.large_sources) == 1
    runner._validate_owner({"chat_id": "oc_1", "open_id": "ou_1"}, source)
    assert api.im.v1.message.get.call_count == 2
