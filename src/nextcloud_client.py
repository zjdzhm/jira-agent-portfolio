"""为 Jira 大附件创建 Nextcloud 材料目录并上传文件。"""

from dataclasses import dataclass
import os
import re
import time
from urllib.parse import quote, unquote, urlsplit
import uuid
from xml.etree import ElementTree

import requests


_ALLOWED_REGIONS = {"华北地区", "华东地区", "华南地区"}
_MATERIAL_ROOT = "现场jira问题上传数据文件"
_ISSUE_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*-(\d+)$")
_ISSUE_FOLDER_PATTERN = re.compile(r"^jira-\d+$")
_UPLOAD_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")
_INVALID_FILENAME = re.compile(r"[/\\\x00-\x1f\x7f]")
_UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
_MAX_UPLOAD_CHUNKS = 10_000
_MAX_MATERIAL_FOLDER_DEPTH = 32
_TRANSIENT_HTTP_STATUS = {408, 425, 429, 500, 502, 503, 504}
_FILE_ID_PROPERTY = """<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop><oc:fileid /></d:prop>
</d:propfind>
"""
class NextcloudClientError(RuntimeError):
    """Nextcloud 材料目录创建或文件上传失败。"""


class NextcloudMaterialNotFound(NextcloudClientError):
    """目录查询成功，但旧 fileid 已无法找到。"""


@dataclass(frozen=True)
class NextcloudMaterial:
    folder_path: str
    internal_url: str


class NextcloudClient:
    """创建 Jira 事项目录并返回需登录访问的内部链接。"""

    def __init__(self, config, session=None):
        self._base_url = str(config.nextcloud_url or "").rstrip("/")
        self._username = str(config.nextcloud_username or "").strip()
        self._password = str(config.nextcloud_app_password or "")
        self._verify_ssl = bool(config.nextcloud_verify_ssl)
        self._timeout = max(1, int(config.nextcloud_timeout))
        self._session = session or requests.Session()

    @property
    def enabled(self) -> bool:
        return bool(self._base_url and self._username and self._password)

    def create_issue_material(
        self, customer_path: str, issue_key: str,
    ) -> NextcloudMaterial:
        self._validate_configuration()
        parent_path = self.validate_customer_path(customer_path)
        issue_folder = self._issue_folder_name(issue_key)
        folder_path = f"{parent_path}/{issue_folder}"

        self._create_folder(parent_path)
        self._create_folder(folder_path)
        internal_url = self._internal_link(folder_path)
        return NextcloudMaterial(
            folder_path=folder_path,
            internal_url=internal_url,
        )

    def material_links(self, description: str) -> list[str]:
        """只提取配置内的 Nextcloud 链接，其他网盘链接保留在原描述中。"""
        links = []
        for line in str(description or "").splitlines():
            for url in re.findall(r'https?://[^\s<>"\[\]|]+', line):
                url = url.rstrip("，。；,;)")
                parsed = urlsplit(url)
                if parsed.hostname != urlsplit(self._base_url).hostname:
                    continue
                canonical, _ = self._material_link_id(url)
                if canonical not in links:
                    links.append(canonical)
        if len(links) > 10:
            raise NextcloudClientError("工单材料链接过多，请先整理到10个以内")
        return links

    def _material_link_id(self, url: str) -> tuple[str, str]:
        self._validate_configuration()
        parsed, base = urlsplit(url), urlsplit(self._base_url)
        prefix = re.escape(base.path.rstrip("/"))
        match = re.fullmatch(prefix + r"/(?:index\.php/)?f/([0-9]{1,20})/?", parsed.path)
        if (len(url) > 2048 or parsed.scheme != base.scheme
                or parsed.netloc != base.netloc or parsed.username or parsed.password
                or parsed.query or parsed.fragment or not match):
            raise NextcloudClientError("材料链接必须是已配置 Nextcloud 的内部目录链接")
        file_id = match.group(1)
        return f"{self._base_url}/index.php/f/{file_id}", file_id

    def resolve_material_link(self, url: str) -> NextcloudMaterial:
        """通过固定 DAV 端点按 fileid 查找，绝不请求描述中任意 URL。"""
        canonical, file_id = self._material_link_id(url)
        response = self._request(
            "SEARCH", self._base_url + "/remote.php/dav/",
            headers={"Content-Type": "application/xml"},
            data=self._file_id_search(file_id), stream=True,
        )
        try:
            if response.status_code != 207:
                raise NextcloudClientError("无法读取材料目录，请检查链接与服务账号权限")
            content = bytearray()
            for chunk in response.iter_content(65536):
                content.extend(chunk)
                if len(content) > 1024 * 1024:
                    raise NextcloudClientError("材料目录查询响应超过上限")
            folder = self._search_result_folder(bytes(content), file_id)
        finally:
            response.close()
        return NextcloudMaterial(folder_path=folder, internal_url=canonical)

    def _file_id_search(self, file_id: str) -> bytes:
        root = ElementTree.Element("{DAV:}searchrequest")
        search = ElementTree.SubElement(root, "{DAV:}basicsearch")
        select = ElementTree.SubElement(search, "{DAV:}select")
        prop = ElementTree.SubElement(select, "{DAV:}prop")
        ElementTree.SubElement(prop, "{http://owncloud.org/ns}fileid")
        ElementTree.SubElement(prop, "{DAV:}resourcetype")
        scope = ElementTree.SubElement(ElementTree.SubElement(search, "{DAV:}from"), "{DAV:}scope")
        ElementTree.SubElement(scope, "{DAV:}href").text = "/files/" + quote(self._username, safe="")
        ElementTree.SubElement(scope, "{DAV:}depth").text = "infinity"
        equal = ElementTree.SubElement(ElementTree.SubElement(search, "{DAV:}where"), "{DAV:}eq")
        ElementTree.SubElement(ElementTree.SubElement(equal, "{DAV:}prop"), "{http://owncloud.org/ns}fileid")
        ElementTree.SubElement(equal, "{DAV:}literal").text = file_id
        limit = ElementTree.SubElement(search, "{DAV:}limit")
        ElementTree.SubElement(limit, "{DAV:}nresults").text = "2"
        return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)

    def _search_result_folder(self, content: bytes, file_id: str) -> str:
        try:
            root = ElementTree.fromstring(content)
        except ElementTree.ParseError as exc:
            raise NextcloudClientError("材料目录查询返回无效 XML") from exc
        if root.tag != "{DAV:}multistatus":
            raise NextcloudClientError("材料目录查询返回未知响应")
        responses = root.findall("{DAV:}response")
        if not responses:
            raise NextcloudMaterialNotFound("材料目录不存在")
        if len(responses) != 1:
            raise NextcloudClientError("材料目录无法唯一定位")
        entry = responses[0]
        props = [item.find("{DAV:}prop") for item in entry.findall("{DAV:}propstat")
                 if " 200 " in (item.findtext("{DAV:}status") or "")]
        if not any(prop is not None
                   and prop.findtext("{http://owncloud.org/ns}fileid") == file_id
                   and prop.find("{DAV:}resourcetype/{DAV:}collection") is not None
                   for prop in props):
            raise NextcloudClientError("材料链接未指向可访问的文件夹")
        href = urlsplit(entry.findtext("{DAV:}href") or "")
        base = urlsplit(self._base_url)
        if href.netloc and (href.netloc != base.netloc or href.scheme != base.scheme):
            raise NextcloudClientError("材料目录响应来源无效")
        prefix = unquote(urlsplit(self._dav_url("")).path)
        path = unquote(href.path, errors="strict")
        if not path.startswith(prefix):
            raise NextcloudClientError("材料目录不属于配置的服务账号")
        return self._validate_issue_folder(path[len(prefix):].rstrip("/"))

    def material_upload_name(self, folder: str, filename: str, suffix: str) -> str:
        """补充材料同名时保留原文件，任务重试由检查点复用已选定名称。"""
        folder = self._validate_material_folder(folder)
        filename = self._validate_filename(filename)
        if not re.fullmatch(r"[a-f0-9]{16}", suffix):
            raise NextcloudClientError("材料文件后缀无效")
        response = self._request("HEAD", self._dav_url(f"{folder}/{filename}"))
        try:
            if response.status_code == 404:
                return filename
            if response.status_code != 200:
                raise NextcloudClientError("无法检查材料目录中的同名文件")
        finally:
            response.close()
        stem, extension = os.path.splitext(filename)
        return self._validate_filename(f"{stem[:120]}-{suffix}{extension[:30]}")

    def upload_file_in_chunks(
        self, folder_path: str, local_path: str, filename: str,
    ) -> str:
        """使用 Nextcloud WebDAV v2 分片协议上传一个本地文件。"""
        self._validate_configuration()
        folder_path = self._validate_material_folder(folder_path)
        filename = self._validate_filename(filename)
        if not os.path.isfile(local_path):
            raise NextcloudClientError("待上传的临时文件不存在")
        file_size = os.path.getsize(local_path)
        if file_size <= 0 or file_size > _UPLOAD_CHUNK_BYTES * _MAX_UPLOAD_CHUNKS:
            raise NextcloudClientError("待上传文件大小无效")
        destination = self._dav_url(f"{folder_path}/{filename}")
        upload_url = self._upload_url(uuid.uuid4().hex)
        try:
            self._start_chunk_upload(upload_url, destination)
            self._put_chunks(upload_url, destination, local_path, file_size)
            self._finish_chunk_upload(upload_url, destination, file_size)
            return filename
        except Exception:
            self._abort_chunk_upload(upload_url)
            raise

    def start_resumable_upload(
        self, folder_path: str, filename: str, file_size: int, upload_id: str,
    ) -> bool:
        """创建确定性的分片会话；新建成功时返回 True。"""
        self._validate_configuration()
        folder_path = self._validate_material_folder(folder_path)
        filename = self._validate_filename(filename)
        self._validate_upload(file_size, upload_id)
        destination = self._dav_url(f"{folder_path}/{filename}")
        return self._start_chunk_upload(self._upload_url(upload_id), destination)

    def uploaded_file_matches(
        self, folder_path: str, filename: str, file_size: int,
    ) -> bool:
        """判断已完成的目标文件大小是否符合预期。"""
        folder_path = self._validate_material_folder(folder_path)
        filename = self._validate_filename(filename)
        destination = self._dav_url(f"{folder_path}/{filename}")
        response = self._request("HEAD", destination, attempts=3)
        if response.status_code == 404:
            return False
        if response.status_code != 200:
            raise NextcloudClientError(
                f"检查 Nextcloud 目标文件失败（HTTP {response.status_code}）"
            )
        return str(response.headers.get("Content-Length", "")) == str(file_size)

    def put_resumable_chunk(
        self, folder_path: str, filename: str, upload_id: str,
        chunk_number: int, data: bytes, file_size: int,
    ) -> None:
        """向现有会话上传一个可安全重试的分片。"""
        folder_path = self._validate_material_folder(folder_path)
        filename = self._validate_filename(filename)
        self._validate_upload(file_size, upload_id)
        if not 1 <= chunk_number <= _MAX_UPLOAD_CHUNKS or not data:
            raise NextcloudClientError("Nextcloud 上传分片参数无效")
        destination = self._dav_url(f"{folder_path}/{filename}")
        response = self._request(
            "PUT", f"{self._upload_url(upload_id)}/{chunk_number:05d}",
            headers={
                "Destination": destination,
                "OC-Total-Length": str(file_size),
            },
            data=data, attempts=3, timeout=max(self._timeout, 300),
        )
        if response.status_code not in {200, 201, 204}:
            raise NextcloudClientError(
                f"上传 Nextcloud 分片失败（HTTP {response.status_code}）"
            )

    def finish_resumable_upload(
        self, folder_path: str, filename: str, file_size: int, upload_id: str,
    ) -> None:
        """合并断点续传分片并校验目标文件大小。"""
        folder_path = self._validate_material_folder(folder_path)
        filename = self._validate_filename(filename)
        self._validate_upload(file_size, upload_id)
        destination = self._dav_url(f"{folder_path}/{filename}")
        self._finish_chunk_upload(
            self._upload_url(upload_id), destination, file_size,
        )

    @staticmethod
    def _validate_upload(file_size: int, upload_id: str) -> None:
        if file_size <= 0 or file_size > 5 * 1024**4:
            raise NextcloudClientError("Nextcloud 待上传文件大小无效")
        if not _UPLOAD_ID_PATTERN.fullmatch(str(upload_id or "")):
            raise NextcloudClientError("Nextcloud 分片会话 ID 无效")

    @staticmethod
    def validate_customer_path(customer_path: str) -> str:
        normalized = str(customer_path or "").strip().strip("/")
        if "\\" in normalized or len(normalized) > 500:
            raise NextcloudClientError("Nextcloud 客户目录格式无效")
        parts = [part.strip() for part in normalized.split("/")]
        if len(parts) != 3 or any(part in {"", ".", ".."} for part in parts):
            raise NextcloudClientError("Nextcloud 客户目录必须是地区/固定目录/客户")
        if parts[0] not in _ALLOWED_REGIONS or parts[1] != _MATERIAL_ROOT:
            raise NextcloudClientError("Nextcloud 客户目录不在允许的数据目录中")
        return "/".join(parts)

    @classmethod
    def _validate_issue_folder(cls, folder_path: str) -> str:
        normalized = str(folder_path or "").strip().strip("/")
        parts = normalized.split("/")
        if len(parts) != 4 or not _ISSUE_FOLDER_PATTERN.fullmatch(parts[-1]):
            raise NextcloudClientError("Nextcloud 事项目录格式无效")
        cls.validate_customer_path("/".join(parts[:3]))
        return normalized

    @classmethod
    def _validate_material_folder(cls, folder_path: str) -> str:
        """校验 Jira 事项目录及其下方的材料子目录。"""
        normalized = str(folder_path or "").strip().strip("/")
        parts = normalized.split("/")
        if not 4 <= len(parts) <= 4 + _MAX_MATERIAL_FOLDER_DEPTH:
            raise NextcloudClientError("Nextcloud 材料目录层级无效")
        cls._validate_issue_folder("/".join(parts[:4]))
        for part in parts[4:]:
            cls._validate_filename(part)
        return normalized

    def ensure_material_folder(
        self, issue_folder: str, relative_directory: str,
    ) -> str:
        """在 Jira 事项目录下创建经过校验的材料子目录层级。"""
        self._validate_configuration()
        current = self._validate_issue_folder(issue_folder)
        relative = str(relative_directory or "").strip().strip("/")
        if not relative:
            return current
        if "\\" in relative or len(relative) > 1000:
            raise NextcloudClientError("Nextcloud 相对材料目录格式无效")
        parts = relative.split("/")
        if len(parts) > _MAX_MATERIAL_FOLDER_DEPTH:
            raise NextcloudClientError("Nextcloud 材料目录层级无效")
        for part in parts:
            current = f"{current}/{self._validate_filename(part)}"
            self._create_folder(current)
        return current

    @staticmethod
    def _validate_filename(filename: str) -> str:
        normalized = str(filename or "").strip().strip(".")
        if not normalized or len(normalized) > 180 or _INVALID_FILENAME.search(normalized):
            raise NextcloudClientError("Nextcloud 上传文件名无效")
        return normalized

    def _validate_configuration(self):
        if not self.enabled:
            raise NextcloudClientError("Nextcloud 服务账号未配置完整")
        parsed = urlsplit(self._base_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise NextcloudClientError("Nextcloud 地址必须是有效的 HTTPS 地址")

    @staticmethod
    def _issue_folder_name(issue_key: str) -> str:
        match = _ISSUE_KEY_PATTERN.fullmatch(str(issue_key or "").strip())
        if not match:
            raise NextcloudClientError("Jira 事项编号格式无效")
        return f"jira-{match.group(1)}"

    def _create_folder(self, folder_path: str):
        response = self._request("MKCOL", self._dav_url(folder_path))
        if response.status_code == 201:
            return
        if response.status_code == 405 and self._folder_exists(folder_path):
            return
        raise NextcloudClientError(
            f"创建 Nextcloud 事项目录失败（HTTP {response.status_code}）"
        )

    def _folder_exists(self, folder_path: str) -> bool:
        response = self._request(
            "PROPFIND", self._dav_url(folder_path), headers={"Depth": "0"},
        )
        return response.status_code == 207

    def _internal_link(self, folder_path: str) -> str:
        response = self._request(
            "PROPFIND", self._dav_url(folder_path),
            headers={
                "Depth": "0",
                "Content-Type": "application/xml",
                "Accept": "application/xml",
            },
            data=_FILE_ID_PROPERTY,
        )
        if response.status_code != 207:
            raise NextcloudClientError(
                f"读取 Nextcloud 内部链接失败（HTTP {response.status_code}）"
            )
        file_id = self._parse_file_id(response.content)
        return f"{self._base_url}/index.php/f/{file_id}"

    def _start_chunk_upload(self, upload_url: str, destination: str) -> bool:
        response = self._request(
            "MKCOL", upload_url, headers={"Destination": destination},
        )
        if response.status_code == 201:
            return True
        if response.status_code == 405 and self._upload_exists(upload_url):
            return False
        raise NextcloudClientError(
            f"创建 Nextcloud 分片会话失败（HTTP {response.status_code}）"
        )

    def _upload_exists(self, upload_url: str) -> bool:
        response = self._request(
            "PROPFIND", upload_url, headers={"Depth": "0"},
        )
        return response.status_code == 207

    def _put_chunks(
        self, upload_url: str, destination: str,
        local_path: str, file_size: int,
    ) -> None:
        headers = {"Destination": destination, "OC-Total-Length": str(file_size)}
        chunk_count = (file_size + _UPLOAD_CHUNK_BYTES - 1) // _UPLOAD_CHUNK_BYTES
        with open(local_path, "rb") as source:
            for number in range(1, chunk_count + 1):
                chunk = source.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    raise NextcloudClientError("读取待上传临时文件失败")
                response = self._request(
                    "PUT", f"{upload_url}/{number:05d}",
                    headers=headers, data=chunk, attempts=3,
                )
                if response.status_code not in {200, 201, 204}:
                    raise NextcloudClientError(
                        f"上传 Nextcloud 分片失败（HTTP {response.status_code}）"
                    )
            if source.read(1):
                raise NextcloudClientError("待上传文件大小在传输期间发生变化")

    def _finish_chunk_upload(
        self, upload_url: str, destination: str, file_size: int,
    ) -> None:
        response = self._request(
            "MOVE", f"{upload_url}/.file",
            headers={
                "Destination": destination,
                "OC-Total-Length": str(file_size),
                "Overwrite": "F",
            },
            timeout=max(self._timeout, 300),
        )
        if response.status_code not in {201, 204}:
            raise NextcloudClientError(
                f"合并 Nextcloud 分片失败（HTTP {response.status_code}）"
            )
        verification = self._request("HEAD", destination, attempts=3)
        actual_size = str(verification.headers.get("Content-Length", ""))
        if verification.status_code != 200 or actual_size != str(file_size):
            raise NextcloudClientError("Nextcloud 文件大小校验失败")

    def _abort_chunk_upload(self, upload_url: str) -> None:
        try:
            self._request("DELETE", upload_url)
        except NextcloudClientError:
            pass

    @staticmethod
    def _parse_file_id(content: bytes) -> str:
        try:
            root = ElementTree.fromstring(content)
            element = root.find(".//{http://owncloud.org/ns}fileid")
            file_id = str(element.text if element is not None else "").strip()
        except (ElementTree.ParseError, TypeError, ValueError) as exc:
            raise NextcloudClientError("Nextcloud 返回了无效的文件信息") from exc
        if not file_id.isdecimal():
            raise NextcloudClientError("Nextcloud 响应缺少有效 fileid")
        return file_id

    def _request(self, method: str, url: str, attempts: int = 1, **kwargs):
        headers = dict(kwargs.pop("headers", {}))
        timeout = kwargs.pop("timeout", self._timeout)
        for attempt in range(max(1, attempts)):
            try:
                response = self._session.request(
                    method, url, auth=(self._username, self._password),
                    headers=headers, verify=self._verify_ssl,
                    timeout=timeout, allow_redirects=False, **kwargs,
                )
            except requests.RequestException as exc:
                if attempt + 1 >= attempts:
                    raise NextcloudClientError("Nextcloud 网络请求失败") from exc
            else:
                if response.status_code not in _TRANSIENT_HTTP_STATUS:
                    return response
                if attempt + 1 >= attempts:
                    return response
                response.close()
            time.sleep(0.25 * (2 ** attempt))
        raise NextcloudClientError("Nextcloud 网络请求失败")

    def _dav_url(self, path: str) -> str:
        encoded_user = quote(self._username, safe="")
        encoded_path = "/".join(quote(part, safe="") for part in path.split("/"))
        return f"{self._base_url}/remote.php/dav/files/{encoded_user}/{encoded_path}"

    def _upload_url(self, upload_id: str) -> str:
        encoded_user = quote(self._username, safe="")
        return f"{self._base_url}/remote.php/dav/uploads/{encoded_user}/{upload_id}"
