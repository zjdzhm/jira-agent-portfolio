from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.feishu_client import FeishuRangeChunk
from src.material_transfer import MaterialTransferQueue, MaterialTransferRunner
from src.nextcloud_client import NextcloudClient, NextcloudMaterial
from src.agent.tools.jira_tools import _append_material_targets
from src.config import BotConfig
from tests.test_nextcloud_client import make_config


class MemoryStateQueue:
    def __init__(self):
        self.state = {"files": {}}

    def get_state(self, _job_id):
        return dict(self.state)

    def update_state(self, _job_id, **changes):
        self.state.update(changes)
        return dict(self.state)


def _job():
    return {
        "job_id": "a" * 32,
        "issue_key": "SMTAOITS-40",
        "description": "问题描述",
        "customer_path": "华北地区/现场jira问题上传数据文件/北京识渊",
        "chat_id": "oc_1",
        "open_id": "ou_1",
        "attempt": 0,
        "sources": [{
            "source_type": "message_resource",
            "message_id": "om_1",
            "file_key": "file_1",
            "type": "file",
            "filename": "录像.zip",
        }],
    }


def test_queue_enqueues_state_and_payload_atomically():
    redis = MagicMock()
    pipe = redis.pipeline.return_value
    queue = MaterialTransferQueue(redis)

    job_id = queue.enqueue(_job())

    assert len(job_id) == 32
    pipe.set.assert_called_once()
    pipe.lpush.assert_called_once()
    pipe.execute.assert_called_once()


def test_queue_claims_and_decodes_job():
    redis = MagicMock()
    redis.brpoplpush.return_value = (
        b'{"job_id":"abc","issue_key":"SMTAOITS-40"}'
    )
    queue = MaterialTransferQueue(redis)

    raw, job = queue.claim()

    assert raw.startswith(b"{")
    assert job["issue_key"] == "SMTAOITS-40"


def test_runner_relays_chunks_and_writes_link(monkeypatch):
    monkeypatch.setattr("src.material_transfer._CHUNK_BYTES", 4)
    queue = MemoryStateQueue()
    feishu = MagicMock()
    feishu.iter_material_ranges.return_value = iter([
        FeishuRangeChunk(b"abcd", 0, 3, 6, "录像.zip", '"v1"'),
        FeishuRangeChunk(b"ef", 4, 5, 6, "录像.zip", '"v1"'),
    ])
    nextcloud = MagicMock()
    nextcloud.create_issue_material.return_value = SimpleNamespace(
        folder_path="华北地区/现场jira问题上传数据文件/北京识渊/jira-40",
        internal_url="https://cloud.example.com/index.php/f/40",
    )
    nextcloud.uploaded_file_matches.return_value = False
    nextcloud.start_resumable_upload.return_value = True
    jira = MagicMock()
    runner = MaterialTransferRunner(queue, feishu, jira, nextcloud)

    result = runner._process_job(_job())

    assert [call.args[3] for call in nextcloud.put_resumable_chunk.call_args_list] == [1, 2]
    nextcloud.finish_resumable_upload.assert_called_once()
    jira.update_issue_description.assert_called_once()
    assert "https://cloud.example.com/index.php/f/40" in (
        jira.update_issue_description.call_args.args[1]
    )
    assert result["files"][0]["status"] == "completed"
    assert queue.state["status"] == "completed"


def test_append_external_disk_link_creates_directory_and_preserves_original_description():
    description = "问题描述\n数据所在网盘位置：https://pan.quark.cn/list#/list/all"
    jira, feishu, site = MagicMock(), MagicMock(), MagicMock()
    jira.get_issue_fields.return_value = {"description": description}
    jira.client.get.return_value = [{"name": "reporter", "active": True}]
    site.get_site_by_chat.return_value = {"name": "北京识渊"}
    feishu.get_user_department_names.return_value = ["华北交付"]
    cloud = NextcloudClient(make_config(), session=MagicMock())
    links, targets = _append_material_targets({"description": description}, "SMTAOITS-40", {
        "nextcloud_client": cloud, "site_config": site, "feishu_client": feishu,
        "chat_id": "oc_1", "open_id": "ou_1", "config": BotConfig(),
    })
    assert links == [] and len(targets) == 1 and targets[0]["material_url"] == ""
    cloud._session.request.assert_not_called()
    material = NextcloudMaterial(targets[0]["folder_path"], "https://nextcloud.example.com/index.php/f/40")
    cloud.create_issue_material = MagicMock(return_value=material)
    runner = MaterialTransferRunner(MemoryStateQueue(), feishu, jira, cloud)
    runner._transfer_sources = MagicMock(return_value={})
    result = runner._process_append({**_job(), "kind": "append_material", "user_name": "reporter",
                                     "target": targets[0], "expected_links": links})
    cloud.create_issue_material.assert_called_once_with(_job()["customer_path"], "SMTAOITS-40")
    jira.update_issue_description.assert_called_once_with(
        "SMTAOITS-40", description + "\n\n数据所在网盘位置：" + material.internal_url,
    )
    runner._transfer_sources.assert_called_once()
    assert result["material_url"] == material.internal_url


def test_runner_expands_nested_folder_and_preserves_hierarchy(monkeypatch):
    monkeypatch.setattr("src.material_transfer._CHUNK_BYTES", 4)
    queue = MemoryStateQueue()
    feishu = MagicMock()
    feishu.expand_message_folder.return_value = {
        "directories": ["现场资料", "现场资料/日志"],
        "files": [{
            "source_type": "message_resource", "message_id": "om_folder",
            "file_key": "child_1", "type": "file", "filename": "trace.xyz",
            "origin_folder_key": "folder_1",
            "relative_directory": "现场资料/日志",
        }],
    }
    feishu.iter_material_ranges.return_value = iter([
        FeishuRangeChunk(b"data", 0, 3, 4, "trace.xyz", '"v1"'),
    ])
    nextcloud = MagicMock()
    root = "华北地区/现场jira问题上传数据文件/北京识渊/jira-40"
    nextcloud.create_issue_material.return_value = SimpleNamespace(
        folder_path=root, internal_url="https://cloud.example.com/index.php/f/40",
    )
    nextcloud.ensure_material_folder.side_effect = (
        lambda issue_folder, relative: f"{issue_folder}/{relative}"
    )
    nextcloud.uploaded_file_matches.return_value = False
    nextcloud.start_resumable_upload.return_value = True
    runner = MaterialTransferRunner(queue, feishu, MagicMock(), nextcloud)
    job = {
        **_job(),
        "sources": [{
            "source_type": "message_folder", "message_id": "om_folder",
            "file_key": "folder_1", "type": "folder", "filename": "现场资料",
        }],
    }

    result = runner._process_job(job)

    feishu.validate_message_folder_owner.assert_called_once_with(
        "om_folder", "folder_1", "oc_1", "ou_1",
    )
    feishu.validate_message_resource_owner.assert_not_called()
    assert nextcloud.start_resumable_upload.call_args.args[0] == (
        f"{root}/现场资料/日志"
    )
    assert result["files"][0]["filename"] == "trace.xyz"


def test_runner_preserves_empty_folder_without_download():
    queue = MemoryStateQueue()
    feishu = MagicMock()
    feishu.expand_message_folder.return_value = {
        "directories": ["空资料夹"], "files": [],
    }
    nextcloud = MagicMock()
    root = "华北地区/现场jira问题上传数据文件/北京识渊/jira-40"
    nextcloud.create_issue_material.return_value = SimpleNamespace(
        folder_path=root, internal_url="https://cloud.example.com/index.php/f/40",
    )
    nextcloud.ensure_material_folder.return_value = f"{root}/空资料夹"
    runner = MaterialTransferRunner(queue, feishu, MagicMock(), nextcloud)
    job = {
        **_job(),
        "sources": [{
            "source_type": "message_folder", "message_id": "om_folder",
            "file_key": "folder_empty", "type": "folder", "filename": "空资料夹",
        }],
    }

    result = runner._process_job(job)

    nextcloud.ensure_material_folder.assert_called_once_with(root, "空资料夹")
    feishu.iter_material_ranges.assert_not_called()
    assert result["files"] == []


@pytest.mark.asyncio
async def test_final_failure_only_records_and_notifies():
    queue = MagicMock()
    feishu = MagicMock()
    nextcloud = MagicMock()
    nextcloud.create_issue_material.return_value = SimpleNamespace(
        internal_url="https://cloud.example.com/index.php/f/40",
    )
    runner = MaterialTransferRunner(queue, feishu, MagicMock(), nextcloud)
    job = {**_job(), "attempt": 2}

    await runner._handle_failure(b"raw", job, RuntimeError("network"), 0.0)

    queue.acknowledge.assert_not_called()
    queue.requeue.assert_not_called()
    queue.mark_failed.assert_called_once_with(b"raw", job["job_id"], "network")
    feishu.send_text.assert_called_once()
    assert "https://cloud.example.com/index.php/f/40" in feishu.send_text.call_args.args[1]
    queue.update_state.assert_called_once_with(
        job["job_id"], material_url="https://cloud.example.com/index.php/f/40",
    )


@pytest.mark.asyncio
async def test_final_failure_still_notifies_when_fallback_link_fails():
    queue = MagicMock()
    feishu = MagicMock()
    nextcloud = MagicMock()
    nextcloud.create_issue_material.side_effect = RuntimeError("nextcloud denied")
    runner = MaterialTransferRunner(queue, feishu, MagicMock(), nextcloud)
    job = {**_job(), "attempt": 2}

    await runner._handle_failure(b"raw", job, RuntimeError("network"), 0.0)

    queue.mark_failed.assert_called_once()
    feishu.send_text.assert_called_once()
    assert "内部材料链接" not in feishu.send_text.call_args.args[1]


@pytest.mark.asyncio
async def test_transient_failure_is_requeued_without_notification(monkeypatch):
    queue = MagicMock()
    feishu = MagicMock()
    runner = MaterialTransferRunner(queue, feishu, MagicMock(), MagicMock())
    asyncio_sleep = AsyncMock()
    monkeypatch.setattr("src.material_transfer.asyncio.sleep", asyncio_sleep)
    job = _job()

    await runner._handle_failure(b"raw", job, RuntimeError("timeout"), 0.0)

    queue.requeue.assert_called_once_with(b"raw", job, "timeout")
    queue.mark_failed.assert_not_called()
    feishu.send_text.assert_not_called()
    asyncio_sleep.assert_awaited_once_with(15)
