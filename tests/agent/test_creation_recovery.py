"""核对后只恢复指定提交，不能用旧记录解除新请求的保护。"""

import json
from unittest.mock import patch

import pytest
from redis.exceptions import WatchError

from src.agent.reconcile_creation import main, recover, review_token
from tests.agent.test_create_flow import _manager


def pending():
    manager = _manager()
    manager.start("ou_1", "oc_1", "PROJ")
    manager.save_attachment_candidates("ou_1", "oc_1", [{"file_key": "kept", "message_id": "om_1", "type": "file"}])
    manager.begin_submission("ou_1", "oc_1", "PROJ", "标题")
    return manager


def test_recovery_preserves_draft_and_attachments():
    manager = pending()
    draft = manager.get("ou_1", "oc_1")
    token = review_token(manager.get_submission("ou_1", "oc_1"))
    recover(manager, "ou_1", "oc_1", token, "管理员核对 Jira 和请求日志确认未创建")
    assert manager.get_submission("ou_1", "oc_1") is None
    assert manager.get("ou_1", "oc_1") == draft
    assert manager.begin_submission("ou_1", "oc_1", "PROJ", "修正后的标题")


@pytest.mark.parametrize("wrong_token,reason", [(True, "已核对"), (False, ""), (False, "日志\n注入")])
def test_missing_review_evidence_does_not_release(wrong_token, reason):
    manager = pending()
    before = manager.get_submission("ou_1", "oc_1")
    token = "stale" if wrong_token else review_token(before)
    with pytest.raises(ValueError):
        recover(manager, "ou_1", "oc_1", token, reason)
    assert manager.get_submission("ou_1", "oc_1") == before


def test_stale_review_cannot_release_new_submission_even_in_same_second():
    manager = pending()
    old = manager.get_submission("ou_1", "oc_1")
    manager.finish_submission("ou_1", "oc_1")
    manager.begin_submission("ou_1", "oc_1", "PROJ", "标题")
    with pytest.raises(ValueError):
        manager.release_reviewed_submission("ou_1", "oc_1", old)
    assert manager.get_submission("ou_1", "oc_1") is not None


def test_concurrent_change_aborts_recovery():
    manager = pending()
    expected = manager.get_submission("ou_1", "oc_1")
    pipe = manager._redis.pipeline()
    pipe.execute.side_effect = WatchError()
    with patch.object(manager._redis, "pipeline", return_value=pipe):
        with pytest.raises(WatchError):
            manager.release_reviewed_submission("ou_1", "oc_1", expected)
    assert manager.get_submission("ou_1", "oc_1") == expected


def test_cli_default_is_read_only(capsys):
    manager = pending()
    with patch("sys.argv", ["reconcile_creation", "--open-id", "ou_1", "--chat-id", "oc_1"]), patch(
        "src.agent.reconcile_creation.CreateFlowManager", return_value=manager,
    ):
        main()
    assert "review_token" in capsys.readouterr().out
    assert manager.get_submission("ou_1", "oc_1") is not None


def test_legacy_pending_record_can_be_reviewed_without_submission_id():
    manager = _manager()
    record = {"project_key": "PROJ", "summary": "旧草稿", "started_at": 12345}
    manager._redis.set("create_submission:ou_1:oc_1", json.dumps(record))
    recover(manager, "ou_1", "oc_1", review_token(record), "核对旧请求未创建")
    assert manager.get_submission("ou_1", "oc_1") is None
