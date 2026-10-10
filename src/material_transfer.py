"""将飞书大文件材料可靠地后台转存到 Nextcloud。"""

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid

from src.nextcloud_client import NextcloudMaterialNotFound

logger = logging.getLogger(__name__)

_PENDING_KEY = "material_transfer:pending"
_PROCESSING_KEY = "material_transfer:processing"
_STATE_PREFIX = "material_transfer:state:"
_STATE_TTL_SECONDS = 7 * 24 * 60 * 60
_CHUNK_BYTES = 32 * 1024 * 1024
_MAX_ATTEMPTS = 3
_JOB_RETRY_DELAYS = (15, 60)
_ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")


def read_material_issue(jira_client, issue_key: str, user_name: str) -> dict:
    """服务账号只代办有编辑权限的用户，读取权限不能代替写入授权。"""
    if not user_name or not _ISSUE_KEY.fullmatch(issue_key):
        raise ValueError("请提供有效工单编号，并先完成 Jira 用户映射")
    jira_client.get_issue(issue_key, user_name=user_name)
    users = jira_client.client.get("rest/api/2/user/permission/search", params={
        "username": user_name, "issueKey": issue_key,
        "permissions": "EDIT_ISSUE", "maxResults": 50,
    })
    if not isinstance(users, list) or not any(
        isinstance(user, dict) and user.get("name") == user_name
        and user.get("active") is True for user in users
    ):
        raise ValueError("无法确认你对该工单的编辑权限，本次未提交材料")
    return jira_client.get_issue_fields(issue_key)


class MaterialTransferQueue:
    """使用 Redis 保存待处理列表、处理中列表和传输检查点。"""

    def __init__(self, redis_client):
        self._redis = redis_client

    @staticmethod
    def _preview_key(open_id: str, chat_id: str) -> str:
        if not open_id or not chat_id:
            raise ValueError("缺少补充材料的用户或群信息")
        identity = json.dumps([open_id, chat_id], ensure_ascii=False)
        return "material_transfer:preview:" + hashlib.sha256(identity.encode()).hexdigest()

    def get_preview(self, open_id: str, chat_id: str) -> dict:
        raw = self._redis.get(self._preview_key(open_id, chat_id))
        return self._decode(raw) if raw else {}

    def clear_preview(self, open_id: str, chat_id: str) -> None:
        self._redis.delete(self._preview_key(open_id, chat_id))

    def cancel_preview(self, open_id: str, chat_id: str, preview_id: str) -> bool:
        """只取消指定的未提交预览，避免与并发确认相互覆盖。"""
        key = self._preview_key(open_id, chat_id)
        with self._redis.pipeline() as pipe:
            pipe.watch(key)
            raw = pipe.get(key)
            preview = self._decode(raw) if raw else {}
            if preview.get("preview_id") != preview_id:
                raise ValueError("材料预览已变化，请重新查看后操作")
            if preview.get("submitted"):
                return False
            pipe.multi()
            pipe.delete(key)
            pipe.execute()
        return True

    def save_preview(self, preview: dict) -> str:
        preview_id = uuid.uuid4().hex
        record = {**preview, "preview_id": preview_id, "shown": False}
        key = self._preview_key(record["open_id"], record["chat_id"])
        self._redis.set(key, self._encode(record), ex=1800)
        return preview_id

    def mark_preview_shown(self, open_id: str, chat_id: str, preview_id: str) -> None:
        key = self._preview_key(open_id, chat_id)
        with self._redis.pipeline() as pipe:
            pipe.watch(key)
            raw = pipe.get(key)
            preview = self._decode(raw) if raw else {}
            if preview.get("preview_id") != preview_id:
                raise ValueError("材料预览已失效，请重新预览")
            pipe.multi()
            pipe.set(key, self._encode({**preview, "shown": True}), ex=1800)
            pipe.execute()

    def confirm_preview(self, open_id: str, chat_id: str, preview_id: str) -> str:
        """确认状态和入队在同一事务提交，重复确认只返回原任务编号。"""
        key = self._preview_key(open_id, chat_id)
        with self._redis.pipeline() as pipe:
            pipe.watch(key)
            raw = pipe.get(key)
            preview = self._decode(raw) if raw else {}
            if preview.get("preview_id") != preview_id or not preview.get("shown"):
                raise ValueError("请先查看本次材料预览，再确认上传材料")
            if preview.get("submitted"):
                return preview_id
            payload = self._append_payload(preview)
            pipe.multi()
            pipe.set(key, self._encode({**preview, "submitted": True}), ex=_STATE_TTL_SECONDS)
            pipe.set(self._state_key(preview_id), self._encode({
                "status": "queued", "progress_bytes": 0, "files": {},
            }), ex=_STATE_TTL_SECONDS)
            pipe.lpush(_PENDING_KEY, self._encode(payload))
            pipe.execute()
        return preview_id

    def _append_payload(self, preview: dict) -> dict:
        target = preview.get("target")
        if not target:
            raise ValueError("请先选择材料目录，再确认上传")
        payload = {key: preview[key] for key in (
            "issue_key", "open_id", "chat_id", "user_name", "sources", "expected_links",
        )}
        payload.update({
            "kind": "append_material", "job_id": preview["preview_id"], "attempt": 0,
            "customer_path": target["customer_path"], "target": target,
        })
        return self._validated_job(payload)

    def enqueue(self, job: dict) -> str:
        payload = self._validated_job(job)
        job_id = uuid.uuid4().hex
        payload.update({"job_id": job_id, "attempt": 0})
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        state = {"status": "queued", "progress_bytes": 0, "files": {}}
        pipe = self._redis.pipeline(transaction=True)
        pipe.set(self._state_key(job_id), self._encode(state), ex=_STATE_TTL_SECONDS)
        pipe.lpush(_PENDING_KEY, raw)
        pipe.execute()
        return job_id

    def claim(self, timeout: int = 1) -> tuple[bytes, dict] | None:
        raw = self._redis.brpoplpush(_PENDING_KEY, _PROCESSING_KEY, timeout=timeout)
        if not raw:
            return None
        return raw, self._decode(raw)

    def acknowledge(self, raw: bytes) -> None:
        self._redis.lrem(_PROCESSING_KEY, 1, raw)

    def requeue(self, raw: bytes, job: dict, error: str) -> None:
        retried = {**job, "attempt": int(job.get("attempt", 0)) + 1}
        encoded = json.dumps(retried, ensure_ascii=False, separators=(",", ":"))
        pipe = self._redis.pipeline(transaction=True)
        pipe.lrem(_PROCESSING_KEY, 1, raw)
        pipe.lpush(_PENDING_KEY, encoded)
        pipe.execute()
        self.update_state(job["job_id"], status="retrying", error=error)

    def mark_failed(self, raw: bytes, job_id: str, error: str) -> None:
        state = self.get_state(job_id)
        state.update({
            "status": "failed", "error": error, "updated_at": int(time.time()),
        })
        pipe = self._redis.pipeline(transaction=True)
        pipe.set(self._state_key(job_id), self._encode(state), ex=_STATE_TTL_SECONDS)
        pipe.lrem(_PROCESSING_KEY, 1, raw)
        pipe.execute()

    def recover_interrupted(self) -> int:
        recovered = 0
        while self._redis.rpoplpush(_PROCESSING_KEY, _PENDING_KEY):
            recovered += 1
        return recovered

    def get_state(self, job_id: str) -> dict:
        raw = self._redis.get(self._state_key(job_id))
        return self._decode(raw) if raw else {}

    def update_state(self, job_id: str, **changes) -> dict:
        state = self.get_state(job_id)
        state.update(changes)
        state["updated_at"] = int(time.time())
        self._redis.set(
            self._state_key(job_id), self._encode(state), ex=_STATE_TTL_SECONDS,
        )
        return state

    @staticmethod
    def _validated_job(job: dict) -> dict:
        required = ("issue_key", "customer_path", "chat_id", "open_id")
        if not isinstance(job, dict) or any(not str(job.get(key) or "") for key in required):
            raise ValueError("大附件转存任务缺少必要信息")
        if not _ISSUE_KEY.fullmatch(str(job["issue_key"])):
            raise ValueError("大附件转存任务的 Jira 编号无效")
        if len(str(job.get("description") or "")) > 100_000:
            raise ValueError("大附件转存任务的 Jira 描述过长")
        if len(str(job["chat_id"])) > 512 or len(str(job["open_id"])) > 512:
            raise ValueError("大附件转存任务的飞书身份信息无效")
        sources = job.get("sources")
        if not isinstance(sources, list) or not sources or len(sources) > 100:
            raise ValueError("大附件转存任务的资源列表无效")
        return {**job, "sources": sources}

    @staticmethod
    def _state_key(job_id: str) -> str:
        return f"{_STATE_PREFIX}{job_id}"

    @staticmethod
    def _encode(value: dict) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _decode(raw) -> dict:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return json.loads(raw)


class MaterialTransferRunner:
    """消费后台转存任务，不阻塞正常的飞书消息处理。"""

    def __init__(self, queue, feishu_client, jira_client, nextcloud_client):
        self._queue = queue
        self._feishu = feishu_client
        self._jira = jira_client
        self._nextcloud = nextcloud_client
        self._stopping = False

    async def run(self) -> None:
        recovered = await self._recover_interrupted()
        if recovered:
            logger.warning("Recovered %d interrupted material transfer job(s)", recovered)
        while not self._stopping:
            try:
                claimed = await asyncio.to_thread(self._queue.claim, 1)
                if claimed:
                    await self._handle_claimed(*claimed)
            except Exception:
                logger.exception("Material transfer consumer loop failed")
                await asyncio.sleep(2)
                await self._recover_interrupted()

    async def _recover_interrupted(self) -> int:
        while not self._stopping:
            try:
                return await asyncio.to_thread(self._queue.recover_interrupted)
            except Exception:
                logger.exception("Recover material transfer queue failed")
                await asyncio.sleep(2)
        return 0

    def stop(self) -> None:
        self._stopping = True

    async def _handle_claimed(self, raw: bytes, job: dict) -> None:
        started = time.monotonic()
        try:
            result = await asyncio.to_thread(self._process_job, job)
        except Exception as exc:
            await self._handle_failure(raw, job, exc, started)
            return
        await asyncio.to_thread(self._queue.acknowledge, raw)
        elapsed = max(0.001, time.monotonic() - started)
        logger.info(
            "Material transfer complete: issue=%s files=%d elapsed=%.1fs",
            job["issue_key"], len(result["files"]), elapsed,
        )
        try:
            await asyncio.to_thread(self._notify_success, job, result, elapsed)
        except Exception as exc:
            logger.warning("Material completion notification failed: %s", exc)

    async def _handle_failure(
        self, raw: bytes, job: dict, exc: Exception, started: float,
    ) -> None:
        error = str(exc)[:500] or exc.__class__.__name__
        attempt = int(job.get("attempt", 0)) + 1
        logger.warning(
            "Material transfer failed: issue=%s attempt=%d/%d elapsed=%.1fs error=%s",
            job.get("issue_key"), attempt, _MAX_ATTEMPTS,
            time.monotonic() - started, error,
        )
        if attempt < _MAX_ATTEMPTS:
            await asyncio.to_thread(self._queue.requeue, raw, job, error)
            delay = _JOB_RETRY_DELAYS[attempt - 1]
            logger.info(
                "Material transfer retry scheduled: issue=%s delay=%ds",
                job.get("issue_key"), delay,
            )
            await asyncio.sleep(delay)
            return
        await asyncio.to_thread(
            self._queue.mark_failed, raw, job["job_id"], error,
        )
        fallback_url = await asyncio.to_thread(
            self._prepare_fallback_link, job,
        )
        message = (
            f"{job['issue_key']} 的材料自动转存失败，系统已重试 {_MAX_ATTEMPTS} 次。"
            "任务记录已保留，请管理员根据任务编号排查：" + job["job_id"]
        )
        if fallback_url:
            message += f"\n可通过内部材料链接补充上传：{fallback_url}"
        try:
            await asyncio.to_thread(
                self._send_text_with_retry, job["chat_id"], message,
            )
        except Exception as notify_error:
            logger.warning("Material failure notification failed: %s", notify_error)

    def _prepare_fallback_link(self, job: dict) -> str:
        if job.get("kind") == "append_material":
            return self._queue.get_state(job["job_id"]).get("material_url", "")
        try:
            material = self._nextcloud.create_issue_material(
                job["customer_path"], job["issue_key"],
            )
            url = str(material.internal_url or "").strip()
            if url:
                self._queue.update_state(job["job_id"], material_url=url)
            return url
        except Exception as exc:
            logger.warning(
                "Prepare fallback material link failed: issue=%s error=%s",
                job.get("issue_key"), exc,
            )
            return ""

    def _process_job(self, job: dict) -> dict:
        if job.get("kind") == "append_material":
            return self._process_append(job)
        job_id = job["job_id"]
        self._queue.update_state(job_id, status="running", error="")
        material = self._nextcloud.create_issue_material(
            job["customer_path"], job["issue_key"],
        )
        uploaded = self._transfer_sources(job, material.folder_path)
        description = self._append_material_url(
            job["description"], material.internal_url,
        )
        self._jira.update_issue_description(job["issue_key"], description)
        self._queue.update_state(
            job_id, status="completed", files=uploaded,
            material_url=material.internal_url, completed_at=int(time.time()),
        )
        return {
            "files": list(uploaded.values()),
            "material_url": material.internal_url,
        }

    def _process_append(self, job: dict) -> dict:
        fields = read_material_issue(self._jira, job["issue_key"], job["user_name"])
        self._queue.update_state(job["job_id"], status="running", error="")
        material = self._append_target(job, fields.get("description") or "")
        material_error = self._write_append_link(job, material)
        uploaded = self._transfer_sources(job, material.folder_path)
        self._queue.update_state(
            job["job_id"], status="completed", files=uploaded,
            material_url=material.internal_url, material_error=material_error,
            completed_at=int(time.time()),
        )
        return {"files": list(uploaded.values()), "material_url": material.internal_url,
                "material_error": material_error}

    def _append_target(self, job: dict, description: str):
        target = job["target"]
        state = self._queue.get_state(job["job_id"])
        links = set(self._nextcloud.material_links(description))
        expected = set(job["expected_links"])
        known_urls = set(state.get("material_urls") or [])
        if state.get("material_url"):
            known_urls.add(state["material_url"])
        if not expected <= links <= expected | known_urls:
            raise ValueError("工单材料链接已变化，请重新预览确认")
        url = state.get("material_url") or target.get("material_url")
        try:
            material = (self._nextcloud.resolve_material_link(url) if url else
                        self._nextcloud.create_issue_material(job["customer_path"], job["issue_key"]))
        except NextcloudMaterialNotFound:
            material = self._nextcloud.create_issue_material(job["customer_path"], job["issue_key"])
        if material.folder_path != target["folder_path"]:
            raise ValueError("材料目录位置已变化，请重新预览确认")
        # 新 fileid 代表新目录，旧目录的完成检查点不能用于跳过文件。
        reset = {"files": {}, "progress_bytes": 0} if url and url != material.internal_url else {}
        self._queue.update_state(job["job_id"], material_url=material.internal_url,
                                 material_urls=sorted(known_urls | {material.internal_url}), **reset)
        return material

    def _write_append_link(self, job: dict, material) -> str:
        if job["target"].get("material_url") == material.internal_url:
            return ""
        try:
            fields = read_material_issue(self._jira, job["issue_key"], job["user_name"])
            description = str(fields.get("description") or "")
            if material.internal_url not in self._nextcloud.material_links(description):
                self._jira.update_issue_description(
                    job["issue_key"], self._append_material_url(description, material.internal_url),
                )
            return ""
        except Exception:
            logger.exception("Append material link failed for %s", job["issue_key"])
            return "材料目录已创建，但工单链接回写失败，请手动补充链接，不要重复上传"

    def _transfer_sources(self, job: dict, folder_path: str) -> dict[str, dict]:
        state = self._queue.get_state(job["job_id"])
        files = dict(state.get("files") or {})
        directories, sources = self._expand_sources(job)
        target_folders = {"": folder_path}
        for relative_directory in directories:
            target_folders[relative_directory] = self._nextcloud.ensure_material_folder(
                folder_path, relative_directory,
            )
        for source, owner_verified in sources:
            source_id = self._source_id(source)
            checkpoint = dict(files.get(source_id) or {})
            if checkpoint.get("status") == "completed":
                continue
            target_folder = target_folders.get(
                str(source.get("relative_directory") or ""), folder_path,
            )
            files[source_id] = self._transfer_source(
                job, target_folder, source, source_id, checkpoint, files,
                owner_verified=owner_verified,
            )
        return files

    def _expand_sources(self, job: dict) -> tuple[list[str], list[tuple[dict, bool]]]:
        """把文件夹源展开为目录列表和可下载的叶子文件。"""
        directories, expanded = set(), []
        for source in job["sources"]:
            if source.get("source_type") != "message_folder":
                expanded.append((source, False))
                continue
            self._validate_owner(job, source)
            tree = self._feishu.expand_message_folder(
                source["message_id"], source["file_key"], source.get("filename") or "",
            )
            directories.update(tree["directories"])
            expanded.extend((item, True) for item in tree["files"])
        ordered = sorted(directories, key=lambda value: (value.count("/"), value))
        return ordered, expanded

    def _transfer_source(
        self, job: dict, folder_path: str, source: dict, source_id: str,
        checkpoint: dict, files: dict, owner_verified: bool = False,
    ) -> dict:
        if not owner_verified:
            self._validate_owner(job, source)
        upload_id = hashlib.sha256(
            f"{job['job_id']}:{source_id}".encode("utf-8")
        ).hexdigest()[:32]
        progress = int(checkpoint.get("uploaded_bytes") or 0)
        expected_total = int(checkpoint.get("total_size") or 0)
        expected_etag = str(checkpoint.get("etag") or "")
        filename = str(checkpoint.get("filename") or source.get("filename") or "")
        completed = self._resume_completed_upload(
            job, folder_path, filename, expected_total, progress,
            expected_etag, upload_id, source_id, files,
        )
        if completed is not None:
            if completed:
                return completed
            progress, expected_total, expected_etag = 0, 0, ""
        chunks = self._feishu.iter_material_ranges(
            source, start_offset=progress, chunk_bytes=_CHUNK_BYTES,
            expected_total=expected_total, expected_etag=expected_etag,
        )
        session_started = False
        for chunk in chunks:
            filename = filename or chunk.filename
            if not session_started:
                if job.get("kind") == "append_material" and not checkpoint:
                    filename = self._nextcloud.material_upload_name(folder_path, filename, upload_id[:16])
                    files[source_id] = {"filename": filename, "uploaded_bytes": 0,
                                        "total_size": chunk.total_size, "status": "uploading"}
                    self._queue.update_state(job["job_id"], files=files)
                if (job.get("kind") != "append_material" and self._nextcloud.uploaded_file_matches(
                    folder_path, filename, chunk.total_size,
                )):
                    record = {
                        "filename": filename, "uploaded_bytes": chunk.total_size,
                        "total_size": chunk.total_size, "etag": chunk.etag,
                        "status": "completed",
                    }
                    files[source_id] = record
                    self._queue.update_state(job["job_id"], files=files)
                    return record
                created = self._nextcloud.start_resumable_upload(
                    folder_path, filename, chunk.total_size, upload_id,
                )
                session_started = True
                if created and progress:
                    return self._transfer_source(
                        job, folder_path, source, source_id, {}, files,
                        owner_verified=owner_verified,
                    )
            number = progress // _CHUNK_BYTES + 1
            self._nextcloud.put_resumable_chunk(
                folder_path, filename, upload_id,
                number, chunk.data, chunk.total_size,
            )
            progress = chunk.end + 1
            record = {
                "filename": filename, "uploaded_bytes": progress,
                "total_size": chunk.total_size, "etag": chunk.etag,
                "status": "uploading",
            }
            files[source_id] = record
            self._save_progress(job["job_id"], files, record)
        if not expected_total and not files.get(source_id):
            raise RuntimeError("飞书未返回任何文件分片")
        record = files[source_id]
        self._nextcloud.finish_resumable_upload(
            folder_path, record["filename"], record["total_size"], upload_id,
        )
        record["status"] = "completed"
        self._queue.update_state(job["job_id"], files=files)
        return record

    def _resume_completed_upload(
        self, job: dict, folder_path: str, filename: str, total_size: int,
        progress: int, etag: str, upload_id: str, source_id: str, files: dict,
    ) -> dict | None:
        if not filename or not total_size or progress < total_size:
            return None
        if not self._nextcloud.uploaded_file_matches(
            folder_path, filename, total_size,
        ):
            created = self._nextcloud.start_resumable_upload(
                folder_path, filename, total_size, upload_id,
            )
            if created:
                files.pop(source_id, None)
                self._queue.update_state(job["job_id"], files=files)
                return {}
            self._nextcloud.finish_resumable_upload(
                folder_path, filename, total_size, upload_id,
            )
        record = {
            "filename": filename, "uploaded_bytes": total_size,
            "total_size": total_size, "etag": etag, "status": "completed",
        }
        files[source_id] = record
        self._queue.update_state(job["job_id"], files=files)
        return record

    def _save_progress(self, job_id: str, files: dict, record: dict) -> None:
        total = max(1, int(record["total_size"]))
        percent = record["uploaded_bytes"] * 100 / total
        self._queue.update_state(
            job_id, files=files, progress_bytes=record["uploaded_bytes"],
        )
        logger.info(
            "Material transfer progress: job=%s file=%s %.1f%% (%d/%d bytes)",
            job_id, record["filename"], percent,
            record["uploaded_bytes"], total,
        )

    def _validate_owner(self, job: dict, source: dict) -> None:
        if source.get("source_type") == "drive_file":
            self._feishu.validate_drive_file_owner(
                source["message_id"], source["file_token"],
                job["chat_id"], job["open_id"],
            )
            return
        if source.get("source_type") == "message_folder":
            self._feishu.validate_message_folder_owner(
                source["message_id"], source["file_key"],
                job["chat_id"], job["open_id"],
            )
            return
        self._feishu.validate_message_resource_owner(
            source["message_id"], source["file_key"], source["type"],
            job["chat_id"], job["open_id"],
        )

    def _notify_success(self, job: dict, result: dict, elapsed: float) -> None:
        names = "、".join(item["filename"] for item in result["files"])
        names = names or "文件夹结构（无叶子文件）"
        warning = f"\n注意：{result['material_error']}" if result.get("material_error") else ""
        self._send_text_with_retry(
            job["chat_id"],
            f"{job['issue_key']} 的材料已自动转存完成：{names}\n"
            f"耗时：{elapsed:.1f} 秒\n内部材料链接：{result['material_url']}{warning}",
        )

    def _send_text_with_retry(self, chat_id: str, message: str) -> None:
        for attempt in range(3):
            try:
                self._feishu.send_text(chat_id, message)
                return
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(0.5 * (2 ** attempt))

    @staticmethod
    def _source_id(source: dict) -> str:
        token = source.get("file_key") or source.get("file_token") or ""
        origin = source.get("origin_folder_key") or ""
        relative = source.get("relative_directory") or ""
        identity = (
            f"{source.get('source_type')}:{origin}:{relative}:{token}"
            if origin else f"{source.get('source_type')}:{token}"
        )
        return hashlib.sha256(
            identity.encode("utf-8")
        ).hexdigest()[:24]

    @staticmethod
    def _append_material_url(description: str, material_url: str) -> str:
        links = {url.rstrip("，。；,;)") for url in re.findall(r'https?://[^\s<>"\[\]|]+', description)}
        if not material_url or material_url in links:
            return description
        prefix = f"{description.rstrip()}\n\n" if description.strip() else ""
        return f"{prefix}数据所在网盘位置：{material_url}"
