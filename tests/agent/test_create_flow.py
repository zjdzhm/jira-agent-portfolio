"""CreateFlowManager（未完成创建状态）单元测试"""

import json
from unittest.mock import MagicMock

import pytest
from redis.exceptions import WatchError

from src.agent.session import (
    CreateFlowManager,
    CREATE_FLOW_STATUS_IN_PROGRESS,
    CREATE_FLOW_STATUS_CREATED,
)


class FakeRedis:
    """模拟 redis 客户端（存储字符串值；键与值按 str 处理，自动兼容 bytes）"""
    def __init__(self):
        self.store = {}
        self.ttls = {}

    @staticmethod
    def _k(key):
        return key.decode() if isinstance(key, bytes) else key

    def get(self, key):
        v = self.store.get(self._k(key))
        return v.encode() if isinstance(v, str) else v

    def setex(self, key, ttl, value):
        val = value.decode() if isinstance(value, bytes) else value
        self.store[self._k(key)] = val
        self.ttls[self._k(key)] = ttl

    def set(self, key, value, **kwargs):
        nx = kwargs.get("nx", False)
        k = self._k(key)
        if nx and k in self.store:
            return False
        if kwargs.get("xx") and k not in self.store:
            return False
        self.store[k] = value.decode() if isinstance(value, bytes) else value
        if not kwargs.get("keepttl"):
            self.ttls.pop(k, None)
        return True

    def delete(self, key):
        self.store.pop(self._k(key), None)
        self.ttls.pop(self._k(key), None)
        return 1

    def pipeline(self):
        pipe = MagicMock()
        pipe.__enter__.return_value = pipe
        pipe.get.side_effect = self.get
        pipe.execute.side_effect = lambda: [
            self.set(*call.args, **call.kwargs) for call in pipe.set.call_args_list
        ] + [self.delete(*call.args) for call in pipe.delete.call_args_list]
        return pipe

    def scan_iter(self, match=None, **kwargs):
        prefix = match.rstrip("*") if match and match.endswith("*") else match or ""
        for k in self.store.keys():
            if k.startswith(prefix):
                yield k.encode()


def _manager(redis=None):
    mgr = CreateFlowManager("redis://localhost:6379/0", ttl=100)
    mgr._redis = redis or FakeRedis()
    return mgr


class TestCreateFlowStart:
    def test_start_writes_pending_record(self):
        r = FakeRedis()
        mgr = _manager(r)
        mgr.start("ou_1", "oc_1", project_key="SMTAOITS")
        rec = json.loads(r.get("create_flow:ou_1:oc_1"))
        assert rec["status"] == CREATE_FLOW_STATUS_IN_PROGRESS
        assert rec["open_id"] == "ou_1"
        assert rec["chat_id"] == "oc_1"
        assert rec["project_key"] == "SMTAOITS"
        assert "reminded_date" not in rec

    def test_restart_clears_reminded_flag(self):
        r = FakeRedis()
        mgr = _manager(r)
        mgr.start("ou_1", "oc_1")
        mgr.mark_reminded(mgr.get("ou_1", "oc_1"), "2026-08-13")
        assert mgr.get("ou_1", "oc_1")["reminded_date"] == "2026-08-13"
        # 用户有新进展重新进入创建流程 → 清除提醒标记
        mgr.start("ou_1", "oc_1")
        assert "reminded_date" not in mgr.get("ou_1", "oc_1")


class TestCreateFlowComplete:
    def test_complete_marks_created(self):
        r = FakeRedis()
        mgr = _manager(r)
        mgr.start("ou_1", "oc_1")
        mgr.complete("ou_1", "oc_1", issue_key="SMTAOITS-123")
        rec = mgr.get("ou_1", "oc_1")
        assert rec["status"] == CREATE_FLOW_STATUS_CREATED
        assert rec["issue_key"] == "SMTAOITS-123"

    def test_clear_removes_record(self):
        r = FakeRedis()
        mgr = _manager(r)
        mgr.start("ou_1", "oc_1")
        mgr.clear("ou_1", "oc_1")
        assert mgr.get("ou_1", "oc_1") is None


def test_submission_guard_is_exclusive_and_scoped_to_user_and_chat():
    manager = _manager()
    assert manager.begin_submission("ou_1", "oc_1", "PROJ", "标题")
    assert not manager.begin_submission("ou_1", "oc_1", "OTHER", "改标题也不能重发")
    assert manager.begin_submission("ou_2", "oc_1", "PROJ", "其他用户")
    assert manager.begin_submission("ou_1", "oc_2", "PROJ", "其他会话")
    manager.finish_submission("ou_1", "oc_1")
    assert manager.begin_submission("ou_1", "oc_1", "PROJ", "新工单")

class TestListPending:
    def test_only_in_progress_is_listed(self):
        r = FakeRedis()
        mgr = _manager(r)
        mgr.start("ou_1", "oc_1")          # in_progress
        mgr.start("ou_2", "oc_2")
        mgr.complete("ou_2", "oc_2")        # created → 不应列出
        pending = mgr.list_pending()
        ids = {(p["open_id"], p["chat_id"]) for p in pending}
        assert ids == {("ou_1", "oc_1")}


class TestReminderFlag:
    def test_mark_reminded_preserves_remaining_ttl(self):
        r = FakeRedis()
        mgr = _manager(r)
        mgr.start("ou_1", "oc_1")
        r.ttls["create_flow:ou_1:oc_1"] = 2
        assert mgr.mark_reminded(mgr.get("ou_1", "oc_1"), "2026-08-13")
        assert mgr.get("ou_1", "oc_1")["reminded_date"] == "2026-08-13"
        assert r.ttls["create_flow:ou_1:oc_1"] == 2

    @pytest.mark.parametrize("operation", ["cancel", "complete", "restart"])
    def test_stale_scan_cannot_restore_or_mark_changed_creation(self, operation, monkeypatch):
        mgr = _manager()
        mgr.start("ou_1", "oc_1")
        snapshot = mgr.get("ou_1", "oc_1")
        if operation == "cancel":
            mgr.clear("ou_1", "oc_1")
        elif operation == "complete":
            mgr.complete("ou_1", "oc_1", "TEST-1")
        else:
            monkeypatch.setattr("src.agent.session.time.time", lambda: snapshot["started_at"] + 1)
            mgr.start("ou_1", "oc_1")
        current = mgr.get("ou_1", "oc_1")

        assert mgr.mark_reminded(snapshot, "2026-08-13") is False
        assert mgr.get("ou_1", "oc_1") == current

    def test_cancel_during_reminder_write_does_not_restore_record(self, monkeypatch):
        mgr = _manager()
        mgr.start("ou_1", "oc_1")
        snapshot = mgr.get("ou_1", "oc_1")
        pipe = mgr._redis.pipeline()

        def cancel_before_commit():
            mgr.clear("ou_1", "oc_1")
            raise WatchError("creation cancelled during reminder")

        pipe.execute.side_effect = cancel_before_commit
        monkeypatch.setattr(mgr._redis, "pipeline", lambda: pipe)
        assert mgr.mark_reminded(snapshot, "2026-08-13") is False
        assert mgr.get("ou_1", "oc_1") is None
        pipe.watch.assert_called_once_with("create_flow:ou_1:oc_1")

    def test_reminder_storage_failure_keeps_pending_record(self, monkeypatch):
        mgr = _manager()
        mgr.start("ou_1", "oc_1")
        snapshot = mgr.get("ou_1", "oc_1")
        monkeypatch.setattr(mgr._redis, "pipeline", MagicMock(side_effect=RuntimeError("unavailable")))
        assert mgr.mark_reminded(snapshot, "2026-08-13") is False
        assert mgr.get("ou_1", "oc_1") == snapshot

class TestScanLock:
    def test_lock_is_exclusive_until_released_or_ttl(self):
        r = FakeRedis()
        mgr = _manager(r)
        assert mgr.acquire_scan_lock("2026-08-13") is True
        # 同一天第二次获取失败
        assert mgr.acquire_scan_lock("2026-08-13") is False
        # 另一天可再次获取
        assert mgr.acquire_scan_lock("2026-08-14") is True


class TestAttachmentCandidates:
    def test_originals_survive_metadata_and_only_manifest_is_exposed(self):
        manager = _manager()
        originals = [{"message_id": "om_original", "file_key": "file_original",
                      "type": "image", "size": 123}]
        manifest = manager.save_attachment_candidates("ou_1", "oc_1", originals)
        assert manifest == [{"ref": manifest[0]["ref"], "filename": "图片1"}]
        assert manager.list_pending() == []
        manager.start("ou_1", "oc_1", "SMTAOITS")
        selection = [{"ref": manifest[0]["ref"]}]
        assert manager.resolve_attachment_refs("ou_1", "oc_1", selection) == originals
        assert "filename" not in manager.resolve_attachment_refs("ou_1", "oc_1", selection)[0]

    def test_same_names_have_distinct_refs_and_exclusion_keeps_original_order(self):
        manager = _manager()
        originals = [{"filename": "同名.doc", "file_key": f"key_{index}"} for index in range(3)]
        manifest = manager.save_attachment_candidates("ou_1", "oc_1", originals)
        assert len({item["ref"] for item in manifest}) == 3
        selection = [{"ref": manifest[index]["ref"]} for index in [2, 0, 2]]
        assert manager.resolve_attachment_refs("ou_1", "oc_1", selection) == [originals[2], originals[0]]

    @pytest.mark.parametrize("open_id,chat_id", [("ou_2", "oc_1"), ("ou_1", "oc_2")])
    def test_candidates_are_scoped_to_sender_and_chat(self, open_id, chat_id):
        manager = _manager()
        manifest = manager.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "key"}])
        manager.save_attachment_candidates(open_id, chat_id, [{"file_key": "other"}])
        with pytest.raises(ValueError, match="不属于当前会话"):
            manager.resolve_attachment_refs(open_id, chat_id, [{"ref": manifest[0]["ref"]}])

    @pytest.mark.parametrize("action", ["refresh", "empty", "complete", "clear", "expire"])
    def test_old_refs_cannot_be_reused(self, action):
        manager = _manager()
        manifest = manager.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "key"}])
        if action in {"refresh", "empty"}:
            manager.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "key"}] if action == "refresh" else [])
        elif action == "complete":
            manager.complete("ou_1", "oc_1", "JIR-7")
            assert manager.get("ou_1", "oc_1")["issue_key"] == "JIR-7"
        elif action == "clear":
            manager.clear("ou_1", "oc_1")
        else:
            manager._redis.delete(manager._key("ou_1", "oc_1"))
        with pytest.raises(ValueError, match="引用已失效"):
            manager.resolve_attachment_refs("ou_1", "oc_1", [{"ref": manifest[0]["ref"]}])

    def test_none_requires_selection_but_empty_list_explicitly_excludes_all(self):
        manager = _manager()
        assert manager.resolve_attachment_refs("ou_1", "oc_1", None) == []
        manager.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "key"}])
        with pytest.raises(ValueError, match="已确认的附件清单"):
            manager.resolve_attachment_refs("ou_1", "oc_1", None)
        assert manager.resolve_attachment_refs("ou_1", "oc_1", []) == []

    @pytest.mark.parametrize("selection", ["bad", {}, ["bad"], [{}], [{"ref": []}],
                                               [{"message_id": "71150", "file_key": "71150_2"}]])
    def test_model_supplied_metadata_and_malformed_refs_are_rejected(self, selection):
        with pytest.raises(ValueError):
            _manager().resolve_attachment_refs("ou_1", "oc_1", selection)

    def test_storage_errors_do_not_masquerade_as_empty_candidates(self):
        redis = MagicMock()
        redis.get.side_effect = RuntimeError("Redis unavailable")
        manager = _manager(redis)
        with pytest.raises(RuntimeError):
            manager.resolve_attachment_refs("ou_1", "oc_1", None)
        with pytest.raises(RuntimeError):
            manager.save_attachment_candidates("ou_1", "oc_1", [])
        manager.start("ou_1", "oc_1")
        redis.setex.assert_not_called()

    def test_cache_uses_existing_ttl_and_limits_only_display_name(self):
        redis = MagicMock()
        redis.get.return_value = None
        manager = _manager(redis)
        name = "图" * 500 + ".png"
        manifest = manager.save_attachment_candidates("ou_1", "oc_1", [{"filename": name}])
        key, ttl, raw = redis.setex.call_args.args
        assert key == "create_flow:ou_1:oc_1" and ttl == 100
        assert len(manifest[0]["filename"]) == 300
        assert json.loads(raw)["attachment_candidates"][manifest[0]["ref"]]["filename"] == name
