"""飞书 Docx/Wiki 的地址、权限、纯文本读取及回写测试。"""

from unittest.mock import MagicMock, patch

import httpx
import pytest

from src.config import BotConfig
from src.feishu_client import (
    FeishuClient, FeishuClientError,
    extract_document_urls, parse_document_url,
)

TOKEN = "doccn1234567890"
URL = "https://example.feishu.cn/docx/" + TOKEN
DOCUMENT = {"document_id": TOKEN, "revision_id": 5, "title": "PRD", "content": "测试需求"}


@pytest.fixture
def client():
    config = BotConfig(feishu_app_id="test", feishu_app_secret="test", jira_url="https://jira.example.com")
    with patch("src.feishu_client.lark.Client.builder"):
        return FeishuClient(config)


@pytest.mark.parametrize("url", [
    "http://example.feishu.cn/docx/" + TOKEN,
    "https://example.feishu.cn.evil.com/docx/" + TOKEN,
    "https://user:password@example.feishu.cn/docx/" + TOKEN,
    "https://127.0.0.1/docx/" + TOKEN,
    "https://example.feishu.cn:8443/docx/" + TOKEN,
    URL + "/../other", URL + "%2fsecret", "https://example.feishu.cn/sheets/" + TOKEN,
])
def test_rejects_untrusted_document_urls(url):
    with pytest.raises(ValueError):
        parse_document_url(url)


def test_url_canonicalization_and_extraction():
    assert parse_document_url(URL + "?from=copy#title") == ("docx", TOKEN, URL)
    assert extract_document_urls("根据此文档建单：" + URL + "?from=copy") == [URL]


@pytest.mark.parametrize("suffix", ["/other", "%2fother", ".html", "a" * 129])
def test_extraction_does_not_treat_invalid_url_prefix_as_document(suffix):
    assert extract_document_urls(URL + suffix) == []


@pytest.mark.asyncio
async def test_read_tool_uses_feishu_permissions_without_document_whitelist(client):
    from src.agent.tools.feishu_tools import read_feishu_document

    client._document_request = MagicMock(side_effect=[
        {"document": DOCUMENT}, {"content": "内部共享需求"},
    ])
    result = await read_feishu_document(
        URL, feishu_client=client, open_id="ou_alice", chat_id="oc_group", document_urls=[URL],
    )
    assert result["content"] == "内部共享需求"
    assert client._document_request.call_count == 2


def test_wiki_resolves_to_docx_and_rejects_other_types(client):
    client._document_request = MagicMock(side_effect=[
        {"node": {"obj_type": "docx", "obj_token": TOKEN}}, {"document": DOCUMENT},
    ])
    wiki_url = "https://example.feishu.cn/wiki/wikcn1234567890"
    assert client.get_document_info(wiki_url)["document_id"] == TOKEN
    assert client._document_request.call_args_list[0].kwargs["params"] == {"token": "wikcn1234567890"}
    client._document_request.side_effect = [{"node": {"obj_type": "sheet", "obj_token": TOKEN}}]
    with pytest.raises(FeishuClientError, match="不是"):
        client.get_document_info(wiki_url)


def test_reads_official_plain_text_without_extra_reminders(client):
    client._document_request = MagicMock(side_effect=[
        {"document": DOCUMENT}, {"content": "需求\n功能\n验收标准"},
    ])
    result = client.read_document(URL)
    assert result["content"] == "需求\n功能\n验收标准"
    assert "warnings" not in result
    assert result["url"] == URL
    assert client._document_request.call_args.args == ("GET", f"/docx/v1/documents/{TOKEN}/raw_content")


@pytest.mark.parametrize("content", [None, "", "字" * 24001], ids=["missing", "empty", "oversized"])
def test_unreadable_or_oversized_text_returns_actual_error(client, content):
    client.get_document_info = MagicMock(return_value=DOCUMENT)
    client._document_request = MagicMock(return_value={"content": content})
    with pytest.raises(FeishuClientError):
        client.read_document(URL)


@pytest.mark.parametrize("jira_url", ["https://jira.example.com", "https://jira.example.com/jira/"])
def test_writeback_uses_root_index_and_stable_request_id(client, jira_url):
    client._config.jira_url = jira_url
    client.read_document = MagicMock(return_value=DOCUMENT)
    client._document_request = MagicMock(return_value={"children": [{"block_id": "new-block"}]})
    assert client.write_document_issue_link(URL, TOKEN, "PROJ-43") == "new-block"
    first = client._document_request.call_args
    assert first.args == ("POST", f"/docx/v1/documents/{TOKEN}/blocks/{TOKEN}/children")
    assert first.kwargs["body"]["index"] == 0
    issue_url = jira_url.rstrip("/") + "/browse/PROJ-43"
    elements = first.kwargs["body"]["children"][0]["text"]["elements"]
    assert elements == [
        {"text_run": {"content": "jira："}},
        {"text_run": {"content": issue_url, "text_element_style": {"link": {"url": issue_url}}}},
    ]
    assert first.kwargs["params"]["document_revision_id"] == DOCUMENT["revision_id"]
    client.write_document_issue_link(URL, TOKEN, "PROJ-43")
    assert first.kwargs["params"]["client_token"] == client._document_request.call_args.kwargs["params"]["client_token"]


def test_existing_backlink_is_not_inserted_twice_or_confused_with_prefix(client):
    issue_url = "https://jira.example.com/browse/PROJ-43"
    client.read_document = MagicMock(return_value={**DOCUMENT, "content": issue_url})
    client._document_request = MagicMock(return_value={"children": [{"block_id": "new-block"}]})
    assert client.write_document_issue_link(URL, TOKEN, "PROJ-43") == issue_url
    client._document_request.assert_not_called()
    assert client.write_document_issue_link(URL, TOKEN, "PROJ-4") == "new-block"


def test_changed_wiki_target_is_never_written(client):
    client.read_document = MagicMock(return_value={**DOCUMENT, "document_id": "otherdoc123456789"})
    client._document_request = MagicMock()
    with pytest.raises(FeishuClientError, match="指向已变化"):
        client.write_document_issue_link(URL, TOKEN, "PROJ-43")
    client._document_request.assert_not_called()


def test_api_request_is_fixed_host_bounded_and_handles_business_error(client):
    client._tenant_token = MagicMock(return_value="fake-token")
    response = httpx.Response(200, json={"code": 999, "msg": "private document details"})
    with patch("httpx.stream") as stream:
        stream.return_value.__enter__.return_value = response
        with pytest.raises(FeishuClientError) as error:
            client._document_request("GET", f"/docx/v1/documents/{TOKEN}")
    assert "private document details" not in str(error.value)
    assert stream.call_args.args[1].startswith("https://open.feishu.cn/open-apis/")
    assert stream.call_args.kwargs["timeout"] == 30
    assert stream.call_args.kwargs["follow_redirects"] is False


@pytest.mark.parametrize("source_url", [URL, "https://example.feishu.cn/wiki/wikcn1234567890"])
def test_document_read_and_write_use_robot_identity_without_user_authorization(client, source_url):
    client._tenant_token = MagicMock(return_value="application-token")
    responses = [{"document": DOCUMENT}, {"content": "需求原文"}, {"children": [{"block_id": "new-link"}]}]
    if "/wiki/" in source_url:
        responses.insert(0, {"node": {"obj_type": "docx", "obj_token": TOKEN}})
    with patch("httpx.stream") as stream:
        stream.return_value.__enter__.side_effect = [
            httpx.Response(200, json={"code": 0, "data": item}) for item in responses
        ]
        assert client.write_document_issue_link(source_url, TOKEN, "PROJ-43") == "new-link"
    assert stream.call_count == len(responses)
    assert all(call.kwargs["headers"] == {"Authorization": "Bearer application-token"}
               for call in stream.call_args_list)
    assert stream.call_args.args[0] == "POST"
    assert stream.call_args.kwargs["json"]["index"] == 0


def test_robot_write_permission_denied_is_not_reported_as_success(client):
    client._tenant_token = MagicMock(return_value="application-token")
    client.read_document = MagicMock(return_value=DOCUMENT)
    with patch("httpx.stream") as stream:
        stream.return_value.__enter__.return_value = httpx.Response(403)
        with pytest.raises(FeishuClientError, match="HTTP 403"):
            client.write_document_issue_link(URL, TOKEN, "PROJ-43")
    stream.assert_called_once()
    assert stream.call_args.kwargs["headers"] == {"Authorization": "Bearer application-token"}
