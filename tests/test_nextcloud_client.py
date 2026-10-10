"""Tests for the minimal Nextcloud issue-material client."""

from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
import requests

from src.nextcloud_client import NextcloudClient, NextcloudClientError


def make_config(**overrides):
    values = {
        "nextcloud_url": "https://nextcloud.example.com",
        "nextcloud_username": "jira-agent",
        "nextcloud_app_password": "app-password",
        "nextcloud_verify_ssl": True,
        "nextcloud_timeout": 30,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def response(status_code, content=b"", headers=None):
    return MagicMock(status_code=status_code, content=content, headers=headers or {})


def file_id_response(file_id="49441"):
    content = (
        '<?xml version="1.0"?>'
        '<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
        f"<d:response><d:propstat><d:prop><oc:fileid>{file_id}</oc:fileid>"
        "</d:prop></d:propstat></d:response></d:multistatus>"
    ).encode()
    return response(207, content)


class TestNextcloudClient:
    @pytest.mark.parametrize("nextcloud_links", [[], ["42"], ["42", "43"]])
    def test_material_links_ignore_other_disks_and_keep_all_nextcloud_targets(self, nextcloud_links):
        session = MagicMock()
        client = NextcloudClient(make_config(), session=session)
        description = "数据所在网盘位置：https://pan.quark.cn/list#/list/all\n"
        description += "\n".join(
            f"数据所在网盘位置：https://nextcloud.example.com/f/{file_id}"
            for file_id in nextcloud_links
        )

        assert client.material_links(description) == [
            f"https://nextcloud.example.com/index.php/f/{file_id}" for file_id in nextcloud_links
        ]
        session.request.assert_not_called()

    @pytest.mark.parametrize("url", [
        "http://nextcloud.example.com/f/42", "https://nextcloud.example.com:8443/f/42",
        "https://nextcloud.example.com/s/public-share", "https://nextcloud.example.com/f/42?bad=1",
    ])
    def test_material_links_still_validate_configured_nextcloud_urls(self, url):
        session = MagicMock()
        client = NextcloudClient(make_config(), session=session)
        with pytest.raises(NextcloudClientError, match="内部目录链接"):
            client.material_links("数据所在网盘位置：" + url)
        session.request.assert_not_called()

    def test_resumable_upload_reuses_session_and_verifies_file(self):
        session = MagicMock()
        session.request.side_effect = [
            response(201), response(201), response(201),
            response(200, headers={"Content-Length": "4"}),
        ]
        client = NextcloudClient(make_config(), session=session)
        folder = "华北地区/现场jira问题上传数据文件/北京识渊/jira-40"
        upload_id = "a" * 32

        assert client.start_resumable_upload(folder, "log.zip", 4, upload_id)
        client.put_resumable_chunk(folder, "log.zip", upload_id, 1, b"data", 4)
        client.finish_resumable_upload(folder, "log.zip", 4, upload_id)

        assert [call.args[0] for call in session.request.call_args_list] == [
            "MKCOL", "PUT", "MOVE", "HEAD",
        ]

    def test_resumable_upload_accepts_existing_session(self):
        session = MagicMock()
        session.request.side_effect = [response(405), response(207)]
        client = NextcloudClient(make_config(), session=session)

        created = client.start_resumable_upload(
            "华北地区/现场jira问题上传数据文件/北京识渊/jira-40",
            "log.zip", 10, "b" * 32,
        )

        assert created is False

    def test_completed_upload_is_detected_by_size(self):
        session = MagicMock()
        session.request.return_value = response(
            200, headers={"Content-Length": "42"},
        )
        client = NextcloudClient(make_config(), session=session)

        assert client.uploaded_file_matches(
            "华北地区/现场jira问题上传数据文件/北京识渊/jira-40",
            "log.zip", 42,
        )

    def test_creates_nested_material_folders(self):
        session = MagicMock()
        session.request.side_effect = [response(201), response(201)]
        client = NextcloudClient(make_config(), session=session)
        issue_folder = "华北地区/现场jira问题上传数据文件/北京识渊/jira-40"

        result = client.ensure_material_folder(issue_folder, "现场资料/日志")

        assert result == f"{issue_folder}/现场资料/日志"
        assert [call.args[0] for call in session.request.call_args_list] == [
            "MKCOL", "MKCOL",
        ]
        assert "%E7%8E%B0%E5%9C%BA%E8%B5%84%E6%96%99" in (
            session.request.call_args_list[0].args[1]
        )

    @pytest.mark.parametrize("relative", ["../日志", "目录\\日志", "a/./b"])
    def test_rejects_unsafe_nested_material_folder(self, relative):
        client = NextcloudClient(make_config(), session=MagicMock())
        with pytest.raises(NextcloudClientError):
            client.ensure_material_folder(
                "华北地区/现场jira问题上传数据文件/北京识渊/jira-40",
                relative,
            )

    def test_resumable_chunk_retries_transient_response(self, monkeypatch):
        monkeypatch.setattr("src.nextcloud_client.time.sleep", MagicMock())
        session = MagicMock()
        session.request.side_effect = [response(503), response(201)]
        client = NextcloudClient(make_config(), session=session)

        client.put_resumable_chunk(
            "华北地区/现场jira问题上传数据文件/北京识渊/jira-40",
            "log.zip", "c" * 32, 1, b"data", 4,
        )

        assert session.request.call_count == 2

    def test_uploads_file_with_webdav_chunks(self, tmp_path):
        chunk_size = 8 * 1024 * 1024
        local_file = tmp_path / "large.bin"
        local_file.write_bytes(b"a" * chunk_size + b"b")
        session = MagicMock()
        session.request.side_effect = [
            response(201), response(201), response(201), response(201),
            response(200, headers={"Content-Length": str(chunk_size + 1)}),
        ]
        client = NextcloudClient(make_config(), session=session)

        filename = client.upload_file_in_chunks(
            "华北地区/现场jira问题上传数据文件/北京识渊科技/jira-24",
            str(local_file), "large.bin",
        )

        assert filename == "large.bin"
        methods = [call.args[0] for call in session.request.call_args_list]
        assert methods == ["MKCOL", "PUT", "PUT", "MOVE", "HEAD"]
        assert session.request.call_args_list[1].args[1].endswith("/00001")
        assert session.request.call_args_list[2].args[1].endswith("/00002")
        assert len(session.request.call_args_list[1].kwargs["data"]) == chunk_size
        assert session.request.call_args_list[2].kwargs["data"] == b"b"

    def test_creates_folder_and_internal_link_without_changing_permissions(self):
        session = MagicMock()
        session.request.side_effect = [
            response(201), response(201), file_id_response(),
        ]
        client = NextcloudClient(make_config(), session=session)

        material = client.create_issue_material(
            "华北地区/现场jira问题上传数据文件/北京电通",
            "SMTAOITS-4169",
        )

        assert material.folder_path.endswith("/北京电通/jira-4169")
        assert material.internal_url == "https://nextcloud.example.com/index.php/f/49441"
        methods = [call.args[0] for call in session.request.call_args_list]
        assert methods == ["MKCOL", "MKCOL", "PROPFIND"]
        internal_link_call = session.request.call_args_list[-1]
        assert internal_link_call.kwargs["headers"]["Depth"] == "0"
        assert internal_link_call.kwargs["headers"]["Accept"] == "application/xml"

    def test_existing_folders_are_reused(self):
        session = MagicMock()
        session.request.side_effect = [
            response(405), response(207),
            response(405), response(207),
            file_id_response("22"),
        ]
        client = NextcloudClient(make_config(), session=session)

        material = client.create_issue_material(
            "华北地区/现场jira问题上传数据文件/北京识渊",
            "SMTAOITS-22",
        )

        assert material.internal_url == "https://nextcloud.example.com/index.php/f/22"
        methods = [call.args[0] for call in session.request.call_args_list]
        assert methods == [
            "MKCOL", "PROPFIND", "MKCOL", "PROPFIND", "PROPFIND",
        ]

    def test_requires_file_id_for_internal_link(self):
        session = MagicMock()
        session.request.side_effect = [
            response(201), response(201),
            response(207, b"<d:multistatus xmlns:d='DAV:' />"),
        ]
        client = NextcloudClient(make_config(), session=session)

        with pytest.raises(NextcloudClientError, match="有效 fileid"):
            client.create_issue_material(
                "华北地区/现场jira问题上传数据文件/北京识渊",
                "SMTAOITS-4169",
            )

    @pytest.mark.parametrize("denied_step", ["create_folder", "read_link"])
    def test_directory_access_denied_still_fails(self, denied_step):
        session = MagicMock()
        session.request.side_effect = (
            [response(403)] if denied_step == "create_folder"
            else [response(201), response(201), response(403)]
        )
        client = NextcloudClient(make_config(), session=session)

        with pytest.raises(NextcloudClientError, match="HTTP 403"):
            client.create_issue_material(
                "华北地区/现场jira问题上传数据文件/北京电通", "SMTAOITS-31",
            )

    @pytest.mark.parametrize(
        "path",
        [
            "华北地区/其他目录/北京电通",
            "华中地区/现场jira问题上传数据文件/客户",
            "华北地区/现场jira问题上传数据文件/../客户",
        ],
    )
    def test_rejects_unapproved_customer_path(self, path):
        with pytest.raises(NextcloudClientError):
            NextcloudClient.validate_customer_path(path)

    @pytest.mark.parametrize(
        "nextcloud_url",
        [
            "http://nextcloud.example.com",
            "https://user:password@nextcloud.example.com",
            "https://nextcloud.example.com?token=secret",
        ],
    )
    def test_rejects_unsafe_configuration(self, nextcloud_url):
        client = NextcloudClient(
            make_config(nextcloud_url=nextcloud_url), session=MagicMock(),
        )
        with pytest.raises(NextcloudClientError):
            client.create_issue_material(
                "华南地区/现场jira问题上传数据文件/客户",
                "SMTAOITS-1",
            )

    def test_network_failure_is_redacted(self):
        session = MagicMock()
        session.request.side_effect = requests.ConnectionError("secret host detail")
        client = NextcloudClient(make_config(), session=session)

        with pytest.raises(NextcloudClientError, match="网络请求失败") as exc:
            client.create_issue_material(
                "华东地区/现场jira问题上传数据文件/客户",
                "SMTAOITS-2",
            )
        assert "secret host detail" not in str(exc.value)
