"""
飞书 REST API 客户端封装
使用 lark_oapi.Client 通过 REST API 发送消息，不依赖 WebSocket 连接。
两个服务（feishu-bot + jira-webhook）共用此类发送消息。
"""

import json
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from email.message import Message
from typing import Any, Optional
from urllib.parse import quote, unquote, urlsplit
from uuid import NAMESPACE_URL, uuid5

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
)

from src.config import BotConfig

logger = logging.getLogger(__name__)

# 常用格式 magic bytes → 扩展名（下载资源无文件名时探测用）
_MAGIC_EXTS = [
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"RIFF", "webp"),
    (b"BM", "bmp"),
    (b"%PDF", "pdf"),
    (b"PK\x03\x04", "zip"),  # zip/xlsx/docx 共用
]
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f\[\]\^]')
_DRIVE_FILE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_DRIVE_FILE_LINK = re.compile(
    r"https://(?:[A-Za-z0-9-]+\.)+(?:feishu\.cn|larksuite\.com)/"
    r"(?:drive/)?file/([A-Za-z0-9_-]{10,128})",
    re.IGNORECASE,
)
_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$", re.IGNORECASE)
_TRANSFER_CHUNK_BYTES = 8 * 1024 * 1024
_MESSAGE_DIRECT_DOWNLOAD_BYTES = 100 * 1024 * 1024
_MAX_TRANSFER_CHUNKS = 10_000
_TEMP_FREE_RESERVE = 64 * 1024 * 1024
_TRANSIENT_HTTP_STATUS = {408, 425, 429, 500, 502, 503, 504}
_RANGE_RETRY_DELAYS = (2.0, 5.0)
_MAX_RETRY_AFTER_SECONDS = 60.0
_MAX_FOLDER_ENTRIES = 10_000
_MAX_FOLDER_DEPTH = 32
_MAX_FOLDER_RESPONSE_BYTES = 8 * 1024 * 1024
_DOCUMENT_LINK = re.compile(
    r"https://[A-Za-z0-9.-]+/(?:docx|wiki)/[A-Za-z0-9_-]{10,128}/?(?![A-Za-z0-9_/%.-])"
    r"(?:\?[^\s<>\u3000]*)?", re.IGNORECASE,
)


def parse_document_url(url: str) -> tuple[str, str, str]:
    """只解析飞书文档标识，后续请求固定发送到开放平台，不能抓取任意网址。"""
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError("PRD 链接格式无效")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    path = re.fullmatch(r"/(docx|wiki)/([A-Za-z0-9_-]{10,128})/?", parsed.path)
    valid_host = any(host.endswith("." + domain) for domain in ("feishu.cn", "larksuite.com"))
    if (parsed.scheme != "https" or not valid_host or not path
            or parsed.username or parsed.password or parsed.port not in (None, 443)):
        raise ValueError("仅支持飞书 Docx 文档或指向 Docx 的知识库链接")
    kind, token = path.groups()
    return kind, token, f"https://{host}/{kind}/{token}"


def extract_document_urls(text: str) -> list[str]:
    """提取用户实际发送的文档链接，避免模型自行指定其他文档。"""
    urls = []
    for match in _DOCUMENT_LINK.finditer(text):
        try:
            urls.append(parse_document_url(match.group())[2])
        except ValueError:
            continue
    return list(dict.fromkeys(urls))


def _iter_text_values(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for nested in value.values():
            yield from _iter_text_values(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _iter_text_values(nested)


def extract_drive_file_tokens(value) -> list[str]:
    """从已解码的消息内容中提取去重后的飞书云盘文件 token。"""
    tokens = []
    for text in _iter_text_values(value):
        for token in _DRIVE_FILE_LINK.findall(text):
            if token not in tokens:
                tokens.append(token)
    return tokens


def _guess_filename(resource_type: str, content: bytes) -> str:
    """按 magic bytes 探测扩展名生成文件名，未知格式兜底 .bin"""
    ext = "bin"
    for magic, e in _MAGIC_EXTS:
        if content.startswith(magic):
            ext = e
            break
    return f"feishu_{resource_type}_{int(time.time())}.{ext}"


def _safe_filename(value: str) -> str:
    """规范化外部文件名，同时保留可读的 Unicode 文本。"""
    name = unquote(str(value or "")).replace("\\", "/").rsplit("/", 1)[-1]
    name = _INVALID_FILENAME_CHARS.sub("_", name).strip(" .")
    return name[:180]


def _header_filename(headers) -> str:
    """读取飞书或 RFC Content-Disposition 文件名响应头。"""
    direct_name = headers.get("X-Tt-FileName", "")
    if direct_name:
        return _safe_filename(direct_name)
    disposition = headers.get("Content-Disposition", "")
    if not disposition:
        return ""
    message = Message()
    message["content-disposition"] = disposition
    return _safe_filename(message.get_filename() or "")


class FeishuClientError(Exception):
    """飞书操作异常基类"""
    pass


class FeishuResourceTooLarge(FeishuClientError):
    """消息资源超过配置的自动下载大小上限。"""

    def __init__(self, filename: str, limit_mb: float):
        self.filename = _safe_filename(filename) or "飞书大附件"
        self.limit_mb = float(limit_mb)
        super().__init__(f"{self.filename} 超过自动下载上限 {self.limit_mb:g}MB")


class _IncompleteRangeError(FeishuClientError):
    def __init__(self, message: str, retry_after: float = 0):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class FeishuRangeChunk:
    """飞书返回的一段已校验字节区间。"""

    data: bytes
    start: int
    end: int
    total_size: int
    filename: str
    etag: str


def _parse_content_range(value: str, start: int, requested_end: int) -> tuple[int, int]:
    match = _CONTENT_RANGE.fullmatch(str(value or "").strip())
    if not match:
        raise FeishuClientError("飞书分片响应缺少有效 Content-Range")
    actual_start, actual_end, total_size = map(int, match.groups())
    if total_size <= 0 or actual_start != start:
        raise FeishuClientError("飞书分片范围不连续")
    if actual_end != min(requested_end, total_size - 1):
        raise FeishuClientError("飞书分片范围不连续")
    return actual_end, total_size


def _read_exact_range(response, expected_size: int) -> bytes:
    chunks, received = [], 0
    for chunk in response.iter_raw():
        received += len(chunk)
        if received > expected_size:
            raise FeishuClientError("飞书分片响应超过声明范围")
        chunks.append(chunk)
    if received != expected_size:
        raise _IncompleteRangeError("飞书分片响应不完整")
    return b"".join(chunks)


def _range_retry_delay(headers, attempt: int) -> float:
    value = str(headers.get("Retry-After") or "").strip()
    try:
        retry_after = float(value)
    except (TypeError, ValueError):
        retry_after = 0
    if retry_after > 0:
        return min(retry_after, _MAX_RETRY_AFTER_SECONDS)
    return _RANGE_RETRY_DELAYS[min(attempt, len(_RANGE_RETRY_DELAYS) - 1)]


def _read_limited_content(response, max_bytes: Optional[int], filename: str) -> bytes:
    """读取流式响应，并严格执行配置的字节上限。"""
    declared_size = response.headers.get("Content-Length", "")
    if max_bytes and declared_size.isdigit() and int(declared_size) >= max_bytes:
        raise FeishuResourceTooLarge(filename, max_bytes / (1024 * 1024))
    chunks = []
    total_size = 0
    for chunk in response.iter_bytes():
        total_size += len(chunk)
        if max_bytes and total_size >= max_bytes:
            raise FeishuResourceTooLarge(filename, max_bytes / (1024 * 1024))
        chunks.append(chunk)
    return b"".join(chunks)


def _write_limited_content(response, target, max_bytes: int, filename: str) -> int:
    """在严格大小边界内将资源流式写入临时文件。"""
    declared_size = response.headers.get("Content-Length", "")
    if declared_size.isdigit() and int(declared_size) >= max_bytes:
        raise FeishuResourceTooLarge(filename, max_bytes / (1024 * 1024))
    total_size = 0
    for chunk in response.iter_bytes():
        total_size += len(chunk)
        if total_size >= max_bytes:
            raise FeishuResourceTooLarge(filename, max_bytes / (1024 * 1024))
        target.write(chunk)
    return total_size


def _read_bounded_body(response, max_bytes: int, error_message: str) -> bytes:
    """在固定内存上限内读取普通 HTTP 响应体。"""
    declared_size = str(response.headers.get("Content-Length") or "")
    if declared_size.isdigit() and int(declared_size) > max_bytes:
        raise FeishuClientError(error_message)
    chunks, total_size = [], 0
    for chunk in response.iter_bytes():
        total_size += len(chunk)
        if total_size > max_bytes:
            raise FeishuClientError(error_message)
        chunks.append(chunk)
    return b"".join(chunks)


def _is_feishu_size_limit_error(body: str) -> bool:
    normalized = body.lower()
    return "234037" in normalized or "file size exceeds limit" in normalized


def _iter_declared_file_entries(value):
    if isinstance(value, dict):
        files = value.get("files")
        if isinstance(files, list):
            yield from (entry for entry in files if isinstance(entry, dict))
        for key, nested in value.items():
            if key != "files":
                yield from _iter_declared_file_entries(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _iter_declared_file_entries(nested)


def _contains_field_value(value, field: str, expected: str) -> bool:
    if isinstance(value, dict):
        if str(value.get(field) or "") == expected:
            return True
        return any(_contains_field_value(item, field, expected) for item in value.values())
    if isinstance(value, list):
        return any(_contains_field_value(item, field, expected) for item in value)
    return False


def _positive_int(value) -> Optional[int]:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


class FeishuClient:
    """飞书 REST API 客户端封装"""

    def __init__(self, config: BotConfig):
        self._config = config
        self._client = self._build_client()

    def _build_client(self) -> lark.Client:
        """构建 REST API 客户端"""
        return (
            lark.Client.builder()
            .app_id(self._config.feishu_app_id)
            .app_secret(self._config.feishu_app_secret)
            .log_level(
                lark.LogLevel.DEBUG
                if self._config.log_level == "DEBUG"
                else lark.LogLevel.INFO
            )
            .timeout(30)  # HTTP 超时 30 秒
            .build()
        )

    def _handle_response(self, response, action_desc: str):
        """统一处理 API 响应"""
        if response.code != 0:
            raise FeishuClientError(
                f"{action_desc} failed: code={response.code} msg={response.msg}"
            )
        return response.data

    # ── 发送消息 ──

    def send_text(
        self, receive_id: str, text: str,
        receive_id_type: str = "chat_id",
    ) -> Any:
        """发送文本消息"""
        content = json.dumps({"text": text}, ensure_ascii=False)
        return self._send_message(receive_id, "text", content, receive_id_type)

    # === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED CSV DELIVERY ===
    def send_file_bytes(
        self, receive_id: str, content: bytes, filename: str,
        receive_id_type: str = "chat_id",
    ) -> Any:
        """上传历史检索 CSV 并作为飞书文件消息发送；不改变现有消息方法。"""
        import httpx

        if not content or len(content) > 25 * 1024 * 1024:
            raise FeishuClientError("CSV 文件为空或超过 25MB 上限")
        safe_name = _safe_filename(filename)
        if not safe_name.lower().endswith(".csv"):
            raise FeishuClientError("仅允许发送历史检索 CSV")
        response = httpx.post(
            "https://open.feishu.cn/open-apis/im/v1/files",
            headers={"Authorization": f"Bearer {self._tenant_token()}"},
            data={"file_type": "stream", "file_name": safe_name},
            files={"file": (safe_name, content, "text/csv")},
            timeout=60,
        )
        response.raise_for_status()
        payload = response.json()
        file_key = str((payload.get("data") or {}).get("file_key") or "")
        if payload.get("code") != 0 or not file_key:
            raise FeishuClientError("CSV 上传飞书失败")
        return self._send_message(
            receive_id, "file", json.dumps({"file_key": file_key}), receive_id_type,
        )
    # === HISTORICAL_SEARCH_INTEGRATION: END ADDED CSV DELIVERY ===

    def send_card(
        self, receive_id: str, card: dict,
        receive_id_type: str = "chat_id",
    ) -> Any:
        """发送卡片消息"""
        content = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
        return self._send_message(
            receive_id, "interactive", content, receive_id_type
        )

    def _send_message(
        self, receive_id: str, msg_type: str, content: str,
        receive_id_type: str,
    ) -> Any:
        """发送消息底层方法"""
        body = (
            CreateMessageRequestBody.builder()
            .receive_id(receive_id)
            .msg_type(msg_type)
            .content(content)
            .build()
        )
        request = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(body)
            .build()
        )
        resp = self._client.im.v1.message.create(request)
        return self._handle_response(resp, f"Send {msg_type} to {receive_id}")

    # ── 回复消息 ──

    # ── 消息拉取 ──

    @staticmethod
    def _message_to_dict(m) -> dict:
        """lark-oapi Message 模型对象 → REST 原始 JSON 结构 dict。

        lark-oapi 的 message.list() 返回的 items 是 Message 模型对象
        （内容在 body.content、发送者是 Sender 对象、create_time 是 int），
        转成与 REST JSON 一致的 dict 供上层按 dict.get() 使用。
        """
        sender = m.sender
        return {
            "message_id": m.message_id,
            "msg_type": m.msg_type,
            "create_time": str(m.create_time) if m.create_time is not None else "",
            "content": m.body.content if m.body else "",
            "sender": {
                "sender_type": sender.sender_type if sender else "",
                "sender_id": {"open_id": sender.id if sender else ""},
            },
        }

    def list_chat_messages(
        self,
        chat_id: str,
        start_ts: int,
        end_ts: int,
        max_pages: int = 100,
    ) -> list[dict]:
        """拉取群内指定时间范围的消息（im/v1/messages，按创建时间倒序分页）。

        参数：
            chat_id: 群聊 ID
            start_ts / end_ts: 秒级时间戳（含边界）
            max_pages: 最大翻页数（每页最多 50 条）；未读完则报错，不返回部分材料

        返回：
            item 列表，每条含 message_id / msg_type / create_time(毫秒字符串)
            / content(JSON 字符串) / sender(sender_id.open_id, sender_type)。

        异常：
            FeishuClientError: 请求失败、分页异常或达到读取上限
        """
        from lark_oapi.api.im.v1 import ListMessageRequest

        items = []
        page_token = ""
        seen_tokens = set()
        deadline = time.monotonic() + 60
        for _ in range(max_pages):
            if time.monotonic() >= deadline:
                raise FeishuClientError("群历史读取超时，材料尚未读完整，请缩小时间范围后重试")
            builder = (
                ListMessageRequest.builder()
                .container_id_type("chat")
                .container_id(chat_id)
                .start_time(str(int(start_ts)))
                .end_time(str(int(end_ts)))
                .sort_type("ByCreateTimeDesc")
                .page_size(50)  # im/v1/messages 的 page_size 上限为 50，传 100 会报 99992402
            )
            if page_token:
                builder.page_token(page_token)
            data = self._handle_response(
                self._client.im.v1.message.list(builder.build()),
                f"List messages of chat {chat_id}",
            )
            items.extend(self._message_to_dict(it) for it in (data.items or []))
            if not data.has_more:
                return items
            if not data.page_token or data.page_token in seen_tokens:
                raise FeishuClientError("群历史分页异常，材料尚未读完整，请稍后重试")
            seen_tokens.add(data.page_token)
            page_token = data.page_token
        raise FeishuClientError("群历史达到读取上限，材料尚未读完整，请缩小时间范围后重试")

    def validate_message_resource_owner(
        self, message_id: str, file_key: str, resource_type: str,
        chat_id: str, sender_open_id: str,
    ) -> None:
        """校验资源来自当前群的成员消息，且文件标识与消息内容匹配。"""
        content = self._get_owned_message_content(
            message_id, chat_id, sender_open_id,
        )
        if resource_type == "image":
            matched = _contains_field_value(content, "image_key", file_key)
        else:
            root_matched = str(content.get("file_key") or "") == file_key
            embedded = any(
                str(entry.get("file_key") or entry.get("key") or "") == file_key
                and not bool(entry.get("is_folder"))
                for entry in _iter_declared_file_entries(content)
            )
            matched = root_matched or embedded
        if not matched:
            raise FeishuClientError("附件资源与消息内容不匹配")

    def validate_message_folder_owner(
        self, message_id: str, folder_key: str,
        chat_id: str, sender_open_id: str,
    ) -> None:
        """校验文件夹来自当前群的成员消息，不限制材料发送人。"""
        content = self._get_owned_message_content(message_id, chat_id, sender_open_id)
        standalone = str(content.get("file_key") or "") == folder_key
        embedded = any(
            str(entry.get("file_key") or entry.get("key") or "") == folder_key
            and bool(entry.get("is_folder"))
            for entry in _iter_declared_file_entries(content)
        )
        if not (standalone or embedded):
            raise FeishuClientError("文件夹资源与消息内容不匹配")

    def validate_drive_file_owner(
        self, message_id: str, file_token: str,
        chat_id: str, sender_open_id: str,
    ) -> None:
        """校验云盘文件链接出现在当前群的成员消息中。"""
        content = self._get_owned_message_content(
            message_id, chat_id, sender_open_id,
        )
        if file_token not in extract_drive_file_tokens(content):
            raise FeishuClientError("飞书云盘文件与消息内容不匹配")

    def _get_owned_message_content(
        self, message_id: str, chat_id: str, sender_open_id: str,
    ) -> dict:
        """发起人标识仅用于确认会话上下文，材料允许来自同群其他成员。"""
        from lark_oapi.api.im.v1 import GetMessageRequest

        if not message_id or not chat_id or not sender_open_id:
            raise FeishuClientError("附件缺少消息、群聊或发起人信息")
        request = (
            GetMessageRequest.builder()
            .message_id(message_id)
            .user_id_type("open_id")
            .build()
        )
        data = self._handle_response(
            self._client.im.v1.message.get(request), "Get message resource owner",
        )
        items = list(data.items or [])
        message = items[0] if len(items) == 1 else None
        sender = message.sender if message else None
        if (
            not message
            or message.chat_id != chat_id
            or not sender
            or sender.sender_type != "user"
            or not sender.id
        ):
            raise FeishuClientError("附件不属于当前群的成员消息")
        try:
            content = json.loads(message.body.content or "{}") if message.body else {}
        except (TypeError, json.JSONDecodeError) as exc:
            raise FeishuClientError("飞书附件消息内容无效") from exc
        if not isinstance(content, dict):
            raise FeishuClientError("飞书附件消息内容无效")
        return content

    def expand_message_folder(
        self, message_id: str, folder_key: str, folder_name: str = "",
    ) -> dict:
        """递归展开飞书消息文件夹，返回安全的目录和叶子文件。"""
        items = self._fetch_message_folder_items(message_id, folder_key)
        root_name = _safe_filename(folder_name) or f"飞书文件夹-{folder_key[-8:]}"
        directories, files, seen = [root_name], [], {folder_key}
        self._flatten_folder_items(
            items, [root_name], message_id, folder_key,
            directories, files, seen, depth=1,
        )
        return {"directories": directories, "files": files}

    def _fetch_message_folder_items(self, message_id: str, folder_key: str) -> list:
        """按实际目录项遍历，不用统计字段阻止下载。"""
        data = self._fetch_message_folder_tree(message_id, folder_key).get("data")
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise FeishuClientError("飞书文件夹响应缺少目录列表")
        return data["items"]

    def _fetch_message_folder_tree(self, message_id: str, folder_key: str) -> dict:
        """调用飞书官方接口获取完整的递归目录树。"""
        if not message_id or not folder_key or len(message_id) > 512 or len(folder_key) > 512:
            raise FeishuClientError("飞书文件夹缺少可访问的消息 ID 或 file_key")
        import httpx
        url = (
            "https://open.feishu.cn/open-apis/im/v1/files/"
            f"{quote(folder_key, safe='')}/folder"
        )
        with httpx.Client(
            timeout=self._attachment_timeout(), follow_redirects=False,
        ) as client, client.stream(
            "GET", url,
            params={"srctype": "message", "srcid": message_id, "recursive": "true"},
            headers={"Authorization": f"Bearer {self._tenant_token()}"},
        ) as response:
            if response.status_code != 200:
                raise FeishuClientError(
                    f"获取飞书文件夹目录失败（HTTP {response.status_code}）"
                )
            body = _read_bounded_body(
                response, _MAX_FOLDER_RESPONSE_BYTES, "飞书文件夹目录树超过安全上限",
            )
        try:
            payload = json.loads(body)
        except (TypeError, json.JSONDecodeError) as exc:
            raise FeishuClientError("飞书文件夹返回了无效 JSON") from exc
        if not isinstance(payload, dict) or payload.get("code") != 0:
            code = payload.get("code") if isinstance(payload, dict) else "unknown"
            raise FeishuClientError(f"获取飞书文件夹目录失败（code={code}）")
        return payload

    def _flatten_folder_items(
        self, items: list, parent: list[str], message_id: str, root_key: str,
        directories: list[str], files: list[dict], seen: set[str], depth: int,
    ) -> None:
        """深度优先遍历目录树并收集目录及叶子文件。"""
        if depth > _MAX_FOLDER_DEPTH:
            raise FeishuClientError("飞书文件夹嵌套层级超过安全上限")
        for item in items:
            if len(directories) + len(files) >= _MAX_FOLDER_ENTRIES:
                raise FeishuClientError("飞书文件夹内容超过安全上限")
            if not isinstance(item, dict):
                raise FeishuClientError("飞书文件夹目录项格式无效")
            key = str(item.get("file_key") or "").strip()
            if not key or len(key) > 512:
                raise FeishuClientError("飞书文件夹目录项缺少可下载标识")
            name = _safe_filename(item.get("name") or "") or f"未命名-{key[-8:]}"
            if bool(item.get("is_folder")):
                if key in seen:
                    raise FeishuClientError("飞书文件夹目录树存在循环引用")
                seen.add(key)
                self._flatten_child_folder(
                    item, [*parent, name], message_id, root_key,
                    directories, files, seen, depth,
                )
            else:
                files.append(self._folder_file_source(
                    item, key, name, parent, message_id, root_key,
                ))

    @staticmethod
    def _folder_file_source(
        item: dict, key: str, name: str, parent: list[str],
        message_id: str, root_key: str,
    ) -> dict:
        """把目录树中的叶子节点转换为可下载的消息资源。"""
        source = {
            "source_type": "message_resource", "message_id": message_id,
            "file_key": key, "type": "file", "filename": name,
            "origin_folder_key": root_key,
            "relative_directory": "/".join(parent),
        }
        size = _positive_int(item.get("size"))
        if size:
            source["size"] = size
        return source

    def _flatten_child_folder(
        self, item: dict, path: list[str], message_id: str, root_key: str,
        directories: list[str], files: list[dict], seen: set[str], depth: int,
    ) -> None:
        """遍历子文件夹；未附带子项时直接请求该目录，避免漏下文件。"""
        children = item.get("children")
        if children is None:
            children = self._fetch_message_folder_items(message_id, item["file_key"])
        if not isinstance(children, list):
            raise FeishuClientError("飞书子文件夹响应缺少目录列表")
        directories.append("/".join(path))
        self._flatten_folder_items(
            children, path, message_id, root_key,
            directories, files, seen, depth + 1,
        )

    def download_message_resource(
        self,
        message_id: str,
        file_key: str,
        resource_type: str = "image",
        filename_hint: str = "",
        max_bytes: Optional[int] = None,
    ) -> tuple[bytes, str]:
        """下载消息中的图片/文件资源（im/v1/messages/{mid}/resources/{key}）

        参数：
            message_id: 消息 ID
            file_key: 资源 key（图片消息的 image_key / 文件消息的 file_key）
            resource_type: "image" / "file"
            filename_hint: 群消息中携带的原始文件名
            max_bytes: 最大读取字节数；超过时终止读取

        返回：
            (二进制内容, 建议文件名)。文件名优先级：
            群消息原始文件名 > 响应头文件名 > magic bytes 探测 > .bin。

        异常：
            FeishuClientError: 下载失败
        """
        import httpx
        token = self._tenant_token()
        url = (
            f"https://open.feishu.cn/open-apis/im/v1/messages/"
            f"{message_id}/resources/{file_key}"
        )
        timeout = max(1, int(getattr(self._config, "jira_attachment_timeout", 300)))
        with httpx.stream(
            "GET", url,
            params={"type": resource_type},
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        ) as response:
            filename = _safe_filename(filename_hint) or _header_filename(response.headers)
            if response.status_code != 200:
                body = response.read()[:200].decode("utf-8", errors="replace")
                if _is_feishu_size_limit_error(body):
                    raise FeishuResourceTooLarge(filename, 100)
                raise FeishuClientError(
                    f"下载消息 {message_id} 的资源 {file_key} 失败："
                    f"HTTP {response.status_code} {body}"
                )
            content = _read_limited_content(response, max_bytes, filename)
        return content, filename or _guess_filename(resource_type, content)

    def download_message_resource_to_temp(
        self, message_id: str, file_key: str, resource_type: str = "image",
        filename_hint: str = "", max_bytes: Optional[int] = None,
    ) -> tuple[str, str, int]:
        """在严格大小上限内，将小型消息资源流式写入临时文件。"""
        if not max_bytes or max_bytes <= 0:
            raise FeishuClientError("临时资源下载必须设置大小上限")
        if resource_type not in {"image", "file"}:
            raise FeishuClientError("飞书附件类型必须是 image 或 file")
        return self._stream_message_resource_to_temp(
            message_id, file_key, resource_type, filename_hint, int(max_bytes),
        )

    def _stream_message_resource_to_temp(
        self, message_id: str, file_key: str, resource_type: str,
        filename_hint: str, max_bytes: int,
    ) -> tuple[str, str, int]:
        """创建临时文件并在下载失败时可靠清理。"""
        target = tempfile.NamedTemporaryFile(prefix="jira-agent-", delete=False)
        try:
            return self._write_message_resource_temp(
                target, message_id, file_key, resource_type,
                filename_hint, max_bytes,
            )
        except Exception:
            target.close()
            if os.path.exists(target.name):
                os.unlink(target.name)
            raise

    def _write_message_resource_temp(
        self, target, message_id: str, file_key: str, resource_type: str,
        filename_hint: str, max_bytes: int,
    ) -> tuple[str, str, int]:
        """使用普通 HTTP 响应流写入有大小上限的临时文件。"""
        import httpx
        filename = _safe_filename(filename_hint)
        with target, httpx.stream(
            "GET", self._message_resource_url(message_id, file_key),
            params={"type": resource_type},
            headers={
                "Authorization": f"Bearer {self._tenant_token()}",
                "Accept-Encoding": "identity",
            },
            timeout=self._attachment_timeout(), follow_redirects=False,
        ) as response:
            filename = filename or _header_filename(response.headers)
            self._raise_resource_download_error(response, message_id, file_key, filename)
            size = _write_limited_content(response, target, max_bytes, filename)
            if not filename:
                target.flush()
                with open(target.name, "rb") as resource:
                    filename = _guess_filename(resource_type, resource.read(16))
        return target.name, filename, size

    def download_message_resource_by_ranges_to_temp(
        self, message_id: str, file_key: str, resource_type: str = "file",
        filename_hint: str = "",
    ) -> tuple[str, str, int]:
        """使用 8MB HTTP 分片把一个消息资源下载到临时文件。"""
        if resource_type not in {"image", "file"}:
            raise FeishuClientError("飞书附件类型必须是 image 或 file")
        return self._download_url_by_ranges_to_temp(
            self._message_resource_url(message_id, file_key),
            {"type": resource_type}, filename_hint, resource_type,
        )

    def download_drive_file_by_ranges_to_temp(
        self, file_token: str, filename_hint: str = "",
    ) -> tuple[str, str, int]:
        """使用 HTTP 分片把飞书云盘文件下载到临时文件。"""
        if not _DRIVE_FILE_TOKEN.fullmatch(str(file_token or "")):
            raise FeishuClientError("飞书云盘文件 token 无效")
        url = (
            "https://open.feishu.cn/open-apis/drive/v1/files/"
            f"{quote(file_token, safe='')}/download"
        )
        return self._download_url_by_ranges_to_temp(url, {}, filename_hint, "file")

    def iter_material_ranges(
        self, source: dict, start_offset: int = 0,
        chunk_bytes: int = 32 * 1024 * 1024,
        expected_total: int = 0, expected_etag: str = "",
    ):
        """目录内文件直接下载；独立消息文件超过 100MB 时使用 HTTP 分片。"""
        if start_offset < 0 or chunk_bytes < 1024 * 1024:
            raise FeishuClientError("飞书分片参数无效")
        known_size = expected_total or _positive_int(source.get("size")) or 0
        direct_limit = 0 if source.get("origin_folder_key") else _MESSAGE_DIRECT_DOWNLOAD_BYTES
        use_ranges = (
            source.get("source_type") == "drive_file"
            or (direct_limit > 0 and known_size > direct_limit)
        )
        if not use_ranges:
            try:
                yield from self._iter_message_material_stream(
                    source, start_offset, chunk_bytes, expected_total, expected_etag,
                    direct_limit,
                )
                return
            except FeishuResourceTooLarge:
                pass  # 大小未知或消息大小不准确时，按实际响应切换分片。
        yield from self._iter_material_http_ranges(
            source, start_offset, chunk_bytes, expected_total, expected_etag,
        )

    def _iter_material_http_ranges(
        self, source: dict, start: int, chunk_bytes: int,
        expected_total: int, expected_etag: str,
    ):
        """按连续字节范围下载，供大文件转存及断点续传使用。"""
        url, params, resource_type = self._material_download_request(source)
        token = self._tenant_token()
        filename = _safe_filename(source.get("filename") or "")
        entity_tag = expected_etag
        import httpx
        with httpx.Client(
            timeout=self._attachment_timeout(), follow_redirects=False,
        ) as client:
            yield from self._iter_ranges(
                client, url, params, resource_type, token, filename,
                start, chunk_bytes, expected_total, entity_tag,
            )

    def _iter_message_material_stream(
        self, source: dict, start: int, chunk_bytes: int,
        expected_total: int, expected_etag: str, direct_limit: int,
    ):
        """使用普通 200 响应流读取消息资源，并在内存中切成上传分片。"""
        url, params, resource_type = self._material_download_request(source)
        filename = _safe_filename(source.get("filename") or "")
        import httpx
        with httpx.stream(
            "GET", url, params=params,
            headers={
                "Authorization": f"Bearer {self._tenant_token()}",
                "Accept-Encoding": "identity",
            },
            timeout=self._attachment_timeout(), follow_redirects=False,
        ) as response:
            filename = filename or _header_filename(response.headers)
            self._raise_resource_download_error(
                response, source["message_id"], source["file_key"], filename,
            )
            total_size, entity_tag = self._message_stream_metadata(
                response.headers, start, chunk_bytes, expected_total, expected_etag,
            )
            if direct_limit > 0 and total_size > direct_limit:
                raise FeishuResourceTooLarge(filename, 100)
            yield from self._iter_stream_chunks(
                response, start, chunk_bytes, total_size,
                filename, resource_type, entity_tag,
            )

    @staticmethod
    def _message_stream_metadata(
        headers, start: int, chunk_bytes: int,
        expected_total: int, expected_etag: str,
    ) -> tuple[int, str]:
        """校验消息资源总大小、断点位置和版本标识。"""
        declared_size = str(headers.get("Content-Length") or "")
        if not declared_size.isdigit() or int(declared_size) <= 0:
            raise FeishuClientError("飞书消息资源缺少有效 Content-Length")
        total_size = int(declared_size)
        if start > total_size or (expected_total and total_size != expected_total):
            raise FeishuClientError("飞书消息资源总大小与检查点不一致")
        if total_size > chunk_bytes * _MAX_TRANSFER_CHUNKS:
            raise FeishuClientError("飞书文件超过分片上传上限")
        response_tag = str(headers.get("ETag") or "")
        response_tag = "" if response_tag.startswith("W/") else response_tag
        if expected_etag and response_tag and expected_etag != response_tag:
            raise FeishuClientError("飞书文件在转存期间发生变化")
        return total_size, expected_etag or response_tag

    @staticmethod
    def _iter_stream_chunks(
        response, start: int, chunk_bytes: int, total_size: int,
        filename: str, resource_type: str, entity_tag: str,
    ):
        """跳过已上传前缀，把普通响应流切成固定大小的连续分片。"""
        position, next_start, buffered = 0, start, bytearray()
        for raw in response.iter_raw():
            next_position = position + len(raw)
            if next_position > total_size:
                raise FeishuClientError("飞书消息资源响应超过声明大小")
            if next_position > start:
                buffered.extend(raw[max(0, start - position):])
            position = next_position
            while len(buffered) >= chunk_bytes:
                data = bytes(buffered[:chunk_bytes])
                del buffered[:chunk_bytes]
                resolved = filename or _guess_filename(resource_type, data[:16])
                yield FeishuRangeChunk(
                    data, next_start, next_start + len(data) - 1,
                    total_size, resolved, entity_tag,
                )
                next_start += len(data)
        if position != total_size:
            raise FeishuClientError("飞书消息资源响应大小与声明不一致")
        if buffered:
            data = bytes(buffered)
            resolved = filename or _guess_filename(resource_type, data[:16])
            yield FeishuRangeChunk(
                data, next_start, next_start + len(data) - 1,
                total_size, resolved, entity_tag,
            )

    def _iter_ranges(
        self, client, url: str, params: dict, resource_type: str, token: str,
        filename: str, start: int, chunk_bytes: int,
        expected_total: int, entity_tag: str,
    ):
        total_size = expected_total or 0
        for _ in range(_MAX_TRANSFER_CHUNKS):
            if total_size and start >= total_size:
                return
            requested_end = start + chunk_bytes - 1
            if total_size:
                requested_end = min(requested_end, total_size - 1)
            data, headers, range_end, reported_total = self._download_one_range(
                client, url, params, start, requested_end, entity_tag, token,
            )
            if total_size and reported_total != total_size:
                raise FeishuClientError("飞书分片返回的文件总大小不一致")
            total_size = total_size or reported_total
            if total_size > chunk_bytes * _MAX_TRANSFER_CHUNKS:
                raise FeishuClientError("飞书文件超过分片下载上限")
            response_tag = str(headers.get("ETag") or "")
            response_tag = "" if response_tag.startswith("W/") else response_tag
            if entity_tag and response_tag and entity_tag != response_tag:
                raise FeishuClientError("飞书文件在转存期间发生变化")
            entity_tag = entity_tag or response_tag
            filename = filename or _header_filename(headers)
            filename = filename or _guess_filename(resource_type, data[:16])
            yield FeishuRangeChunk(
                data, start, range_end, total_size, filename, entity_tag,
            )
            start = range_end + 1
            if start == total_size:
                return
        raise FeishuClientError("飞书文件超过分片下载上限")

    def _material_download_request(self, source: dict) -> tuple[str, dict, str]:
        if source.get("source_type") == "drive_file":
            token = str(source.get("file_token") or "")
            if not _DRIVE_FILE_TOKEN.fullmatch(token):
                raise FeishuClientError("飞书云盘文件 token 无效")
            url = (
                "https://open.feishu.cn/open-apis/drive/v1/files/"
                f"{quote(token, safe='')}/download"
            )
            return url, {}, "file"
        resource_type = str(source.get("type") or "")
        if resource_type not in {"image", "file"}:
            raise FeishuClientError("飞书附件类型必须是 image 或 file")
        message_id = str(source.get("message_id") or "")
        file_key = str(source.get("file_key") or "")
        if not message_id or not file_key:
            raise FeishuClientError("飞书附件缺少资源标识")
        return self._message_resource_url(message_id, file_key), {
            "type": resource_type,
        }, resource_type

    def _download_url_by_ranges_to_temp(
        self, url: str, params: dict, filename_hint: str, resource_type: str,
        max_bytes: int = 0,
    ) -> tuple[str, str, int]:
        import httpx

        token = self._tenant_token()
        target = tempfile.NamedTemporaryFile(prefix="jira-agent-large-", delete=False)
        filename = _safe_filename(filename_hint)
        try:
            with target, httpx.Client(
                timeout=self._attachment_timeout(), follow_redirects=False,
            ) as client:
                filename, size = self._download_ranges(
                    client, target, url, params, filename, resource_type, token,
                    max_bytes=max_bytes,
                )
            return target.name, filename, size
        except Exception:
            target.close()
            if os.path.exists(target.name):
                os.unlink(target.name)
            raise

    def _download_ranges(
        self, client, target, url: str, params: dict,
        filename: str, resource_type: str, token: str,
        max_bytes: int = 0,
    ) -> tuple[str, int]:
        start, total_size, entity_tag = 0, None, ""
        for _ in range(_MAX_TRANSFER_CHUNKS):
            requested_end = start + _TRANSFER_CHUNK_BYTES - 1
            data, headers, range_end, reported_total = self._download_one_range(
                client, url, params,
                start, requested_end, entity_tag, token,
                max_total_bytes=max_bytes, filename=filename,
            )
            if total_size is None:
                total_size = reported_total
                if total_size > _TRANSFER_CHUNK_BYTES * _MAX_TRANSFER_CHUNKS:
                    raise FeishuClientError("飞书文件超过分片下载上限")
                free_bytes = shutil.disk_usage(tempfile.gettempdir()).free
                if total_size + _TEMP_FREE_RESERVE > free_bytes:
                    raise FeishuClientError("临时磁盘空间不足，无法下载飞书大文件")
                filename = filename or _header_filename(headers)
                tag = str(headers.get("ETag") or "")
                entity_tag = "" if tag.startswith("W/") else tag
            elif reported_total != total_size:
                raise FeishuClientError("飞书分片返回的文件总大小不一致")
            target.write(data)
            start = range_end + 1
            if start == total_size:
                break
        if total_size is None or start != total_size:
            raise FeishuClientError("飞书文件超过分片下载上限")
        if not filename:
            target.flush()
            with open(target.name, "rb") as resource:
                filename = _guess_filename(resource_type, resource.read(16))
        return filename, total_size

    def _download_one_range(
        self, client, url: str, params: dict,
        start: int, requested_end: int, entity_tag: str, token: str,
        max_total_bytes: int = 0, filename: str = "",
    ) -> tuple[bytes, dict, int, int]:
        import httpx

        headers = {
            "Authorization": f"Bearer {token}",
            "Range": f"bytes={start}-{requested_end}",
            "Accept-Encoding": "identity",
        }
        if entity_tag:
            headers["If-Range"] = entity_tag
        for attempt in range(3):
            try:
                with client.stream(
                    "GET", url, params=params, headers=headers,
                ) as response:
                    if response.status_code in _TRANSIENT_HTTP_STATUS:
                        raise _IncompleteRangeError(
                            f"飞书分片服务返回 HTTP {response.status_code}",
                            _range_retry_delay(response.headers, attempt),
                        )
                    if response.status_code != 206:
                        body = response.read()[:200].decode("utf-8", errors="replace")
                        if _is_feishu_size_limit_error(body):
                            raise FeishuResourceTooLarge(
                                filename or _header_filename(response.headers), 100,
                            )
                        request_id = str(
                            response.headers.get("X-Tt-Logid")
                            or response.headers.get("X-Request-Id") or ""
                        ).strip()
                        detail = f"，request_id={request_id}" if request_id else ""
                        raise FeishuClientError(
                            f"飞书分片下载需要 HTTP 206，实际为 {response.status_code}"
                            f"{detail}，响应={body}"
                        )
                    range_end, total_size = _parse_content_range(
                        response.headers.get("Content-Range", ""),
                        start, requested_end,
                    )
                    if max_total_bytes and total_size >= max_total_bytes:
                        resolved_name = filename or _header_filename(response.headers)
                        raise FeishuResourceTooLarge(
                            resolved_name, max_total_bytes / (1024 * 1024),
                        )
                    data = _read_exact_range(response, range_end - start + 1)
                    return data, dict(response.headers), range_end, total_size
            except (httpx.HTTPError, _IncompleteRangeError) as exc:
                if attempt == 2:
                    raise FeishuClientError(str(exc)) from exc
                delay = getattr(exc, "retry_after", 0) or _RANGE_RETRY_DELAYS[attempt]
                logger.warning(
                    "Retry Feishu range %d-%d after %.1fs: attempt=%d/3 error=%s",
                    start, requested_end, delay, attempt + 1, exc,
                )
                time.sleep(delay)
        raise FeishuClientError("飞书分片下载失败")

    @staticmethod
    def _message_resource_url(message_id: str, file_key: str) -> str:
        return (
            "https://open.feishu.cn/open-apis/im/v1/messages/"
            f"{quote(str(message_id), safe='')}/resources/"
            f"{quote(str(file_key), safe='')}"
        )

    def _attachment_timeout(self) -> int:
        return max(1, int(getattr(self._config, "jira_attachment_timeout", 300)))

    @staticmethod
    def _raise_resource_download_error(
        response, message_id: str, file_key: str, filename: str,
    ) -> None:
        if response.status_code == 200:
            return
        body = response.read()[:200].decode("utf-8", errors="replace")
        if _is_feishu_size_limit_error(body):
            raise FeishuResourceTooLarge(filename, 100)
        raise FeishuClientError(
            f"下载消息 {message_id} 的资源 {file_key} 失败："
            f"HTTP {response.status_code} {body}"
        )

    def reply_message(
        self, message_id: str, msg_type: str, content: str,
    ) -> Any:
        """回复消息"""
        body = (
            CreateMessageRequestBody.builder()
            .msg_type(msg_type)
            .content(content)
            .build()
        )
        request = (
            CreateMessageRequest.builder()
            .receive_id_type("message_id")
            .request_body(body)
            .build()
        )
        resp = self._client.im.v1.message.create(request)
        return self._handle_response(resp, f"Reply to {message_id}")

    def reply_text(self, message_id: str, text: str) -> Any:
        """回复文本消息"""
        content = json.dumps({"text": text}, ensure_ascii=False)
        return self.reply_message(message_id, "text", content)

    def reply_card(self, message_id: str, card: dict) -> Any:
        """回复卡片消息"""
        content = json.dumps(card, ensure_ascii=False)
        return self.reply_message(message_id, "interactive", content)

    # ── PRD 文档读写 ──

    def _document_request(self, method: str, path: str, *, params=None, body=None) -> dict:
        """使用机器人应用凭证读写，限制请求资源且不在异常中暴露内容或凭据。"""
        import httpx
        try:
            with httpx.stream(
                method, "https://open.feishu.cn/open-apis" + path,
                headers={"Authorization": f"Bearer {self._tenant_token()}"},
                params=params, json=body, timeout=30, follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise FeishuClientError(f"飞书文档接口返回 HTTP {response.status_code}")
                payload = json.loads(_read_limited_content(response, 8 * 1024 * 1024, "PRD"))
        except (httpx.HTTPError, ValueError) as exc:
            raise FeishuClientError("飞书文档请求失败，请检查网络、应用权限和文档授权") from exc
        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise FeishuClientError("飞书拒绝文档操作，请检查应用权限、文档访问权和文档版本")
        return payload.get("data") or {}

    def get_document_info(self, url: str) -> dict:
        """知识库节点先解析到真实 Docx，保留原始链接用于追溯。"""
        kind, token, canonical_url = parse_document_url(url)
        if kind == "wiki":
            node = self._document_request(
                "GET", "/wiki/v2/spaces/get_node", params={"token": token},
            ).get("node", {})
            token = node.get("obj_token", "")
            if node.get("obj_type") != "docx" or not _DRIVE_FILE_TOKEN.fullmatch(token):
                raise FeishuClientError("当前知识库节点不是可读取的 Docx 文档")
        document = self._document_request("GET", f"/docx/v1/documents/{token}").get("document", {})
        if document.get("document_id") != token or not isinstance(document.get("revision_id"), int):
            raise FeishuClientError("飞书未返回有效文档版本")
        return {**document, "url": canonical_url}

    def read_document(self, url: str) -> dict:
        """直接读取飞书提供的纯文本，不自行遍历内容块或生成未解析项提醒。"""
        document = self.get_document_info(url)
        content = self._document_request(
            "GET", f"/docx/v1/documents/{document['document_id']}/raw_content",
        ).get("content")
        if not isinstance(content, str) or not content.strip():
            raise FeishuClientError("文档没有可读取的文本内容")
        if len(content) > 24000:
            raise FeishuClientError("文档内容过长，请分段提供")
        return {**document, "content": content}

    def write_document_issue_link(self, url: str, document_id: str, issue_key: str) -> str:
        """以机器人身份在标题下插入“jira：链接”；使用真实编号并避免重复回写。"""
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", issue_key):
            raise ValueError("Jira 返回的工单编号无效")
        document = self.read_document(url)
        if document["document_id"] != document_id:
            raise FeishuClientError("原知识库链接指向已变化，请人工核对，不会写入其他文档")
        issue_url = self._config.jira_url.rstrip("/") + "/browse/" + issue_key
        if re.search(re.escape(issue_url) + r"(?![A-Za-z0-9_-])", document["content"]):
            return issue_url
        elements = [
            {"text_run": {"content": "jira："}},
            {"text_run": {"content": issue_url, "text_element_style": {"link": {"url": issue_url}}}},
        ]
        result = self._document_request(
            "POST", f"/docx/v1/documents/{document_id}/blocks/{document_id}/children",
            params={"document_revision_id": document["revision_id"],
                    "client_token": str(uuid5(NAMESPACE_URL, document_id + ":" + issue_url))},
            body={"index": 0, "children": [{"block_type": 2, "text": {"elements": elements}}]},
        )
        children = result.get("children") or []
        if not children or not children[0].get("block_id"):
            raise FeishuClientError("回写结果尚未确认，请到原 PRD 核对")
        return children[0]["block_id"]

    # ── 更新消息（卡片） ──

    def _tenant_token(self) -> str:
        """获取 tenant_access_token（内部接口直调时用）"""
        import httpx
        resp = httpx.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={
                "app_id": self._config.feishu_app_id,
                "app_secret": self._config.feishu_app_secret,
            },
            timeout=30,
        )
        token = resp.json().get("tenant_access_token", "")
        if not token:
            raise FeishuClientError("Failed to get tenant_access_token")
        return token

    def update_message(self, message_id: str, card: dict) -> Any:
        """更新已发送的卡片消息（用 tenant token 直调 API）"""
        import httpx
        token = self._tenant_token()

        content = json.dumps(card, ensure_ascii=False, separators=(",", ":"))
        body = {
            "msg_type": "interactive",
            "content": content,
        }
        resp = httpx.patch(
            f"https://open.feishu.cn/open-apis/im/v1/messages/{message_id}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        result = resp.json()
        if result.get("code") != 0:
            logger.error(
                "Update message %s failed: %s", message_id, result,
            )
            raise FeishuClientError(
                f"Update message {message_id} failed: {result.get('msg')}"
            )
        logger.info("Message %s updated successfully", message_id)
        return result.get("data")

    # ── 图片上传 ──

    def upload_image(self, image_data: bytes, image_type: str = "message") -> Optional[str]:
        """上传图片到飞书（用 tenant token 直调 API），返回 img_key"""
        try:
            import httpx
            token = self._tenant_token()

            # 用 multipart 上传图片
            files = {
                "image": ("screenshot.png", image_data, "image/png"),
            }
            data = {"image_type": image_type}
            resp = httpx.post(
                "https://open.feishu.cn/open-apis/im/v1/images",
                data=data,
                files=files,
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
            result = resp.json()
            if result.get("code") == 0:
                img_key = result.get("data", {}).get("image_key", "")
                logger.info("Image uploaded: %s", img_key)
                return img_key
            else:
                logger.error(
                    "Image upload failed: %s", result,
                )
                return None
        except Exception as e:
            logger.error("Image upload error: %s", e)
            return None

    # ── 群聊管理 ──

    def create_chat(
        self,
        name: str,
        user_ids: Optional[list[str]] = None,
        description: str = "",
        owner_id: Optional[str] = None,
        user_id_type: str = "open_id",
    ) -> str:
        """创建群聊并将指定用户拉入群中

        参数：
            name: 群名称
            user_ids: 要拉入群的用户 ID 列表（默认 open_id）
            description: 群描述
            owner_id: 可选的群主 ID。设置后该用户成为群主；
                      如果该用户不在 user_ids 中，会自动加入。
                      不设置则机器人自动成为群管理员（set_bot_manager=True）。
            user_id_type: 用户 ID 类型 ("open_id" / "user_id")

        返回：
            创建成功的群聊 chat_id

        异常：
            FeishuClientError: 创建失败
        """
        from lark_oapi.api.im.v1 import (
            CreateChatRequest,
            CreateChatRequestBody,
        )

        # 处理成员列表
        final_user_ids = list(user_ids or [])

        # 如果指定了群主且不在成员列表中，自动加入
        if owner_id and owner_id not in final_user_ids:
            final_user_ids.append(owner_id)
            logger.info("Owner %s added to member list", owner_id)

        body_builder = (
            CreateChatRequestBody.builder()
            .name(name)
            .description(description)
            .chat_mode("group")
            .chat_type("private")
            .user_id_list(final_user_ids)
        )

        if owner_id:
            body_builder = body_builder.owner_id(owner_id)
            logger.info("Setting owner to %s", owner_id)

        body = body_builder.build()

        request_builder = (
            CreateChatRequest.builder()
            .user_id_type(user_id_type)
        )

        # 未指定群主时，设置机器人为群管理员
        if not owner_id:
            request_builder = request_builder.set_bot_manager(True)
            logger.info("No owner specified, bot will be set as group manager")

        request = request_builder.request_body(body).build()

        resp = self._client.im.v1.chat.create(request)
        data = self._handle_response(resp, f"Create chat '{name}'")
        chat_id = getattr(data, "chat_id", "")
        if not chat_id:
            raise FeishuClientError(
                f"Create chat '{name}' returned empty chat_id"
            )
        logger.info("Chat created: %s (chat_id=%s)", name, chat_id)
        return chat_id

    def delete_chat(self, chat_id: str) -> bool:
        """解散群聊

        参数：
            chat_id: 要解散的群聊 ID

        返回：
            是否成功

        异常：
            FeishuClientError: 解散失败
        """
        from lark_oapi.api.im.v1 import DeleteChatRequest

        request = (
            DeleteChatRequest.builder()
            .chat_id(chat_id)
            .build()
        )
        resp = self._client.im.v1.chat.delete(request)
        if resp.code != 0:
            raise FeishuClientError(
                f"Delete chat {chat_id} failed: code={resp.code} msg={resp.msg}"
            )
        logger.info("Chat deleted: %s", chat_id)
        return True

    def add_chat_members(
        self,
        chat_id: str,
        user_ids: list[str],
        user_id_type: str = "open_id",
    ) -> list[str]:
        """向已存在的群聊添加成员

        参数：
            chat_id: 目标群聊 ID
            user_ids: 要加入的用户 ID 列表（默认 open_id）
            user_id_type: 用户 ID 类型 ("open_id" / "user_id")

        返回：
            添加失败的用户 ID 列表（空列表 = 全部成功）。
            调用方应把失败的用户记入人工处理提示。

        异常：
            FeishuClientError: 整个请求被拒绝（如无协作权限），
                              此时所有 user_ids 均视为失败
        """
        if not user_ids:
            return []

        from lark_oapi.api.im.v1 import (
            CreateChatMembersRequest,
            CreateChatMembersRequestBody,
        )

        body = (
            CreateChatMembersRequestBody.builder()
            .id_list(user_ids)
            .build()
        )
        request = (
            CreateChatMembersRequest.builder()
            .chat_id(chat_id)
            .member_id_type(user_id_type)
            .request_body(body)
            .build()
        )
        resp = self._client.im.v1.chat_members.create(request)
        if resp.code != 0:
            raise FeishuClientError(
                f"Add members to chat {chat_id} failed: "
                f"code={resp.code} msg={resp.msg}"
            )
        failed = []
        if resp.data is not None:
            failed += list(resp.data.invalid_id_list or [])
            failed += list(resp.data.not_existed_id_list or [])
            failed += list(resp.data.pending_approval_id_list or [])
        if failed:
            logger.warning(
                "Members partially failed to add to chat %s: %s",
                chat_id, failed,
            )
        logger.info(
            "Members added to chat %s: %s", chat_id, user_ids,
        )
        return failed

    def get_chat_members(
        self,
        chat_id: str,
        user_id_type: str = "open_id",
    ) -> list[str]:
        """获取群成员 ID 列表（分页拉取，最多 500 人）

        参数：
            chat_id: 目标群聊 ID
            user_id_type: 成员 ID 类型 ("open_id" / "user_id")

        返回：
            群成员 ID 列表（不含机器人）

        异常：
            FeishuClientError: 查询失败
        """
        from lark_oapi.api.im.v1 import GetChatMembersRequest

        member_ids: list[str] = []
        page_token = ""
        while True:
            builder = (
                GetChatMembersRequest.builder()
                .chat_id(chat_id)
                .member_id_type(user_id_type)
                .page_size(100)
            )
            if page_token:
                builder = builder.page_token(page_token)
            request = builder.build()
            resp = self._client.im.v1.chat_members.get(request)
            if resp.code != 0:
                raise FeishuClientError(
                    f"Get members of chat {chat_id} failed: "
                    f"code={resp.code} msg={resp.msg}"
                )
            data = resp.data
            if data is None:
                break
            for item in (data.items or []):
                mid = getattr(item, "member_id", "")
                if mid:
                    member_ids.append(mid)
            if data.has_more:
                page_token = data.page_token or ""
            else:
                break
        logger.info("Members of chat %s: %s", chat_id, member_ids)
        return member_ids

    def remove_chat_members(
        self,
        chat_id: str,
        user_ids: list[str],
        user_id_type: str = "open_id",
    ) -> list[str]:
        """从已存在的群聊移除成员

        参数：
            chat_id: 目标群聊 ID
            user_ids: 要移除的用户 ID 列表（默认 open_id）
            user_id_type: 用户 ID 类型 ("open_id" / "user_id")

        返回：
            移除失败的用户 ID 列表（空列表 = 全部成功）。

        异常：
            FeishuClientError: 整个请求被拒绝，此时所有 user_ids 均视为失败
        """
        if not user_ids:
            return []

        from lark_oapi.api.im.v1 import (
            DeleteChatMembersRequest,
            DeleteChatMembersRequestBody,
        )

        body = (
            DeleteChatMembersRequestBody.builder()
            .id_list(user_ids)
            .build()
        )
        request = (
            DeleteChatMembersRequest.builder()
            .chat_id(chat_id)
            .member_id_type(user_id_type)
            .request_body(body)
            .build()
        )
        resp = self._client.im.v1.chat_members.delete(request)
        if resp.code != 0:
            raise FeishuClientError(
                f"Remove members from chat {chat_id} failed: "
                f"code={resp.code} msg={resp.msg}"
            )
        failed = []
        if resp.data is not None:
            failed += list(resp.data.invalid_id_list or [])
            failed += list(resp.data.not_existed_id_list or [])
        if failed:
            logger.warning(
                "Members partially failed to remove from chat %s: %s",
                chat_id, failed,
            )
        logger.info(
            "Members removed from chat %s: %s", chat_id, user_ids,
        )
        return failed

    # ── 联系人查询 ──

    def get_user_by_email(self, email: str) -> Optional[dict]:
        """通过邮箱批量查询飞书用户信息（batch_get_id）"""
        try:
            from lark_oapi.api.contact.v3 import (
                BatchGetIdUserRequest,
                BatchGetIdUserRequestBody,
            )

            request = (
                BatchGetIdUserRequest.builder()
                .user_id_type("open_id")
                .request_body(
                    BatchGetIdUserRequestBody.builder()
                    .emails([email])
                    .build()
                )
                .build()
            )
            resp = self._client.contact.v3.user.batch_get_id(request)
            if resp.code != 0:
                logger.warning(
                    "User not found by email %s: code=%s msg=%s",
                    email, resp.code, resp.msg,
                )
                return None
            users = (resp.data.user_list or []) if resp.data else []
            for u in users:
                if u.email and u.email.lower() == email.lower():
                    return {
                        "open_id": u.user_id,  # user_id_type=open_id 时该字段为 open_id
                        "user_id": u.user_id,
                        "email": u.email,
                    }
            # emails 里有但返回列表没匹配上，取第一个兜底
            if users:
                u = users[0]
                return {
                    "open_id": u.user_id,
                    "user_id": u.user_id,
                    "email": u.email,
                }
            logger.warning("User email %s not in batch_get_id result", email)
            return None
        except Exception as e:
            logger.error("Failed to get user by email %s: %s", email, e)
            return None

    def get_user_by_open_id(self, open_id: str) -> Optional[dict]:
        """通过 open_id 查询飞书用户信息"""
        try:
            from lark_oapi.api.contact.v3 import GetUserRequest

            request = (
                GetUserRequest.builder()
                .user_id(open_id)
                .user_id_type("open_id")
                .build()
            )
            resp = self._client.contact.v3.user.get(request)
            if resp.code == 0:
                return {
                    "open_id": resp.data.user.open_id,
                    "user_id": resp.data.user.user_id,
                    "name": resp.data.user.name,
                    "email": resp.data.user.email or "",
                    "enterprise_email": getattr(resp.data.user, "enterprise_email", "") or "",
                    "employee_no": getattr(resp.data.user, "employee_no", "") or "",
                }
            logger.warning(
                "User not found by open_id %s: code=%s msg=%s",
                open_id, resp.code, resp.msg,
            )
            return None
        except Exception as e:
            logger.error("Failed to get user by open_id %s: %s", open_id, e)
            return None

    def get_user_department_names(self, open_id: str) -> list[str]:
        """返回当前飞书用户所在部门的名称。"""
        if not str(open_id or "").strip():
            return []
        try:
            department_ids = self._get_user_department_ids(open_id)
            return self._get_department_names(department_ids)
        except Exception as exc:
            logger.error(
                "Failed to get departments for open_id %s: %s", open_id, exc,
            )
            return []

    def _get_user_department_ids(self, open_id: str) -> list[str]:
        from lark_oapi.api.contact.v3 import GetUserRequest

        request = (
            GetUserRequest.builder()
            .user_id(open_id)
            .user_id_type("open_id")
            .department_id_type("open_department_id")
            .build()
        )
        response = self._client.contact.v3.user.get(request)
        if response.code != 0 or not response.data or not response.data.user:
            logger.warning(
                "Cannot read departments for %s: code=%s msg=%s",
                open_id, response.code, response.msg,
            )
            return []
        department_ids = (
            str(value or "").strip()
            for value in (response.data.user.department_ids or [])
        )
        return [
            value for value in dict.fromkeys(department_ids)
            if value and len(value) <= 128
        ][:50]

    def _get_department_names(self, department_ids: list[str]) -> list[str]:
        from lark_oapi.api.contact.v3 import GetDepartmentRequest

        names = []
        for department_id in department_ids:
            request = (
                GetDepartmentRequest.builder()
                .department_id(department_id)
                .department_id_type("open_department_id")
                .build()
            )
            response = self._client.contact.v3.department.get(request)
            if response.code != 0:
                logger.warning(
                    "Cannot read department %s: code=%s msg=%s",
                    department_id, response.code, response.msg,
                )
                continue
            name = getattr(getattr(response, "data", None), "department", None)
            name = str(getattr(name, "name", "") or "").strip()
            if name and name not in names:
                names.append(name)
        return names
