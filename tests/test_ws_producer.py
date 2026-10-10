"""测试 feishu-ws producer 的消息内容提取与占位兜底"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from src.services.feishu_ws_producer import (
    FeishuWsProducer,
    _extract_content_text,
    _extract_post_text,
)


def make_msg(content_text="", raw=None, chat_id="oc_1"):
    """构造 InboundMessage 形状的 mock"""
    raw = raw or {}
    return SimpleNamespace(
        chat_id=chat_id,
        chat_type="group",
        content_text=content_text,
        raw=raw,
        sender=SimpleNamespace(open_id="ou_1"),
        message_id="om_1",
    )


def make_producer():
    config = SimpleNamespace(
        redis_url="redis://localhost:6379/0",
        log_level="INFO",
        feishu_app_id="app_id",
        feishu_app_secret="secret",
        feishu_encrypt_key=None,
        feishu_verification_token=None,
        health_port=8090,
    )
    p = FeishuWsProducer(config)
    p._redis = object()
    return p


def pushed_payload(mock):
    """从 push_event mock 调用中取 event_data（push_event(redis, type, data)）"""
    return mock.call_args.args[2]


class TestExtractPostText:
    def test_prd_hyperlink_is_preserved_without_locale(self):
        url = "https://example.feishu.cn/docx/doccn1234567890"
        content = json.dumps({"content": [[{"tag": "text", "text": "根据文档建单 "},
                                          {"tag": "a", "text": "PRD", "href": url}]]})
        assert _extract_post_text(content) == "根据文档建单 PRD " + url

    def test_no_locale(self):
        """不带 locale 包装（用户实际遇到的场景）"""
        content = json.dumps({
            "title": "",
            "content": [
                [{"tag": "text", "text": "1. "}, {"tag": "text", "text": "故障报告"}],
                [{"tag": "text", "text": "2. "}, {"tag": "text", "text": "机器人测试"}],
            ],
        })
        assert _extract_post_text(content) == "1. 故障报告\n2. 机器人测试"

    def test_with_locale(self):
        """带 locale 包装"""
        content = json.dumps({
            "zh_cn": {
                "title": "",
                "content": [[{"tag": "text", "text": "故障报告"}]],
            },
        })
        assert _extract_post_text(content) == "故障报告"

    def test_with_at_and_media(self):
        """包含 @提及 和 图片/表情 元素"""
        content = json.dumps({
            "content": [
                [
                    {"tag": "at", "user_name": "张三"},
                    {"tag": "text", "text": "请查收"},
                    {"tag": "img"},
                    {"tag": "emotion", "emoji_type": "smile"},
                ],
            ],
        })
        assert _extract_post_text(content) == "@张三请查收[图片]:smile:"

    def test_invalid_json(self):
        assert _extract_post_text("not-json") == ""
        assert _extract_post_text("") == ""
        assert _extract_post_text(None) == ""
        assert _extract_post_text("[]") == ""

    def test_empty_content(self):
        assert _extract_post_text(json.dumps({"title": ""})) == ""
        assert _extract_post_text(json.dumps({"content": []})) == ""


class TestExtractContentText:
    def test_sdk_content_text_preferred(self):
        """SDK 已提供文本 → 直接使用，不解析 raw"""
        msg = make_msg(content_text="正常文本", raw={"message_type": "post"})
        assert _extract_content_text(msg) == "正常文本"

    def test_post_fallback(self):
        """SDK 展平为空 + post 消息 → 兜底提取"""
        msg = make_msg(raw={
            "message_type": "post",
            "content": json.dumps({
                "content": [[{"tag": "text", "text": "故障报告"}]],
            }),
        })
        assert _extract_content_text(msg) == "故障报告"

    def test_non_post_returns_empty(self):
        """非 post 且 SDK 为空 → 返回空（由调用方给占位）"""
        msg = make_msg(raw={"message_type": "image", "content": "{}"})
        assert _extract_content_text(msg) == ""


class TestOnMessage:
    def test_post_message_extracted(self):
        """post 富文本 → 提取文本后入队"""
        producer = make_producer()
        msg = make_msg(raw={
            "message_type": "post",
            "content": json.dumps({
                "content": [[{"tag": "text", "text": "1. 故障报告"}, {"tag": "text", "text": "2. 机器人测试"}]],
            }),
            "mentions": [],
        })
        with patch("src.services.feishu_ws_producer.push_event") as m:
            m.return_value = True
            producer._on_message(msg)
        payload = pushed_payload(m)
        assert payload["content_text"] == "1. 故障报告2. 机器人测试"

    def test_image_message_placeholder(self):
        """图片消息 → 占位 '[图片消息]' 入队，不静默丢弃"""
        producer = make_producer()
        msg = make_msg(raw={"message_type": "image", "content": "{}", "mentions": []})
        with patch("src.services.feishu_ws_producer.push_event") as m:
            m.return_value = True
            producer._on_message(msg)
        payload = pushed_payload(m)
        assert payload["content_text"] == "[图片消息]"

    def test_file_message_placeholder(self):
        msg = make_msg(raw={"message_type": "file", "content": "{}", "mentions": []})
        producer = make_producer()
        with patch("src.services.feishu_ws_producer.push_event") as m:
            m.return_value = True
            producer._on_message(msg)
        assert pushed_payload(m)["content_text"] == "[文件消息]"

    def test_text_message_passthrough(self):
        """普通文本消息原样入队"""
        producer = make_producer()
        msg = make_msg(content_text="帮我创建一个Jira", raw={"mentions": []})
        with patch("src.services.feishu_ws_producer.push_event") as m:
            m.return_value = True
            producer._on_message(msg)
        assert pushed_payload(m)["content_text"] == "帮我创建一个Jira"

    def test_exception_logged(self):
        """异常时记录日志，不影响连接"""
        producer = make_producer()
        with patch("src.services.feishu_ws_producer.push_event") as m:
            m.side_effect = Exception("redis down")
            with patch("src.services.feishu_ws_producer.logger") as logger:
                producer._on_message(make_msg(raw={"mentions": []}))
        logger.error.assert_called_once()
