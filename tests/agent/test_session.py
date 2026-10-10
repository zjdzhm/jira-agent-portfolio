"""测试会话管理模块"""

import json

import pytest
from unittest.mock import MagicMock

from src.agent.session import MAX_MESSAGES, SessionManager, prepare_history


def tool_exchange(identifiers=("meta-1",)):
    return [{"role": "assistant", "content": None, "tool_calls": [
        {"id": identifier, "type": "function", "function": {
            "name": "get_create_metadata", "arguments": '{"project_key":"SMTAOITS"}',
        }} for identifier in identifiers
    ]}, *[{
        "role": "tool", "tool_call_id": identifier, "content": '{"result":{"project_key":"SMTAOITS"}}',
    } for identifier in identifiers]]


@pytest.mark.parametrize("identifiers", [("meta-1",), ("meta-1", "meta-2")])
def test_complete_tool_exchanges_are_kept(identifiers):
    history = [{"role": "user", "content": "创建工单"}, *tool_exchange(identifiers),
               {"role": "assistant", "content": "请确认"}]
    assert prepare_history(history) == history


@pytest.mark.parametrize("fault", ["missing", "duplicate", "orphan", "malformed"])
def test_invalid_tool_exchanges_are_removed_as_a_group(fault):
    group = tool_exchange(("meta-1", "meta-2"))
    if fault == "missing":
        group.pop()
    elif fault == "duplicate":
        group[-1]["tool_call_id"] = "meta-1"
    elif fault == "orphan":
        group[-1]["tool_call_id"] = "orphan"
    else:
        group[0]["tool_calls"][0]["function"] = None
    history = [{"role": "user", "content": "创建工单"}, *group,
               {"role": "assistant", "content": "请确认"}]
    assert prepare_history(history) == [history[0], history[-1]]


@pytest.mark.parametrize("limit,keep_tools", [(3, False), (4, True)])
def test_history_limit_never_splits_a_tool_exchange(limit, keep_tools):
    history = [{"role": "user", "content": "创建工单"}, *tool_exchange(("meta-1", "meta-2")),
               {"role": "assistant", "content": "请确认"}]
    saved = prepare_history(history, limit=limit)
    expected = history[1:] if keep_tools else [history[-1]]
    assert saved == expected


def test_redis_replacement_preserves_pairing_at_cutoff():
    session = SessionManager("redis://unused", redis_client=MagicMock())
    history = [*tool_exchange(), *[
        {"role": "user", "content": str(index)} for index in range(MAX_MESSAGES - 1)
    ]]
    session.replace_history("ou_1", "oc_1", history)
    saved = json.loads(session._redis.setex.call_args.args[2])
    assert saved == history[2:]


class TestSessionManager:
    def test_key_format(self):
        sm = SessionManager("redis://localhost:6379/0")
        assert sm._key("ou_1", "oc_1") == "agent:session:ou_1:oc_1"

    def test_get_history_empty(self):
        sm = SessionManager("redis://localhost:6379/0")
        mock_redis = MagicMock()
        mock_redis.get.return_value = None
        sm._redis = mock_redis
        assert sm.get_history("ou_1", "oc_1") == []

    def test_get_history_existing(self):
        sm = SessionManager("redis://localhost:6379/0")
        mock_redis = MagicMock()
        history = [{"role": "user", "content": "hi"}]
        mock_redis.get.return_value = json.dumps(history, ensure_ascii=False)
        sm._redis = mock_redis
        assert sm.get_history("ou_1", "oc_1") == history

    def test_get_history_invalid_json(self):
        sm = SessionManager("redis://localhost:6379/0")
        mock_redis = MagicMock()
        mock_redis.get.return_value = "{invalid"
        sm._redis = mock_redis
        assert sm.get_history("ou_1", "oc_1") == []

    def test_get_history_redis_error(self):
        sm = SessionManager("redis://localhost:6379/0")
        mock_redis = MagicMock()
        mock_redis.get.side_effect = Exception("conn refused")
        sm._redis = mock_redis
        assert sm.get_history("ou_1", "oc_1") == []

    def test_add_message_appends(self):
        sm = SessionManager("redis://localhost:6379/0")
        mock_redis = MagicMock()
        mock_redis.get.return_value = None
        sm._redis = mock_redis
        sm.add_message("ou_1", "oc_1", {"role": "user", "content": "hi"})
        key = "agent:session:ou_1:oc_1"
        # setex 被调用，内容为单条消息 JSON
        saved = mock_redis.setex.call_args[0]
        assert saved[0] == key
        assert json.loads(saved[2]) == [{"role": "user", "content": "hi"}]

    def test_add_message_truncates(self):
        sm = SessionManager("redis://localhost:6379/0")
        mock_redis = MagicMock()
        # 已有 MAX_MESSAGES 条
        old = [{"role": "user", "content": f"m{i}"} for i in range(MAX_MESSAGES)]
        mock_redis.get.return_value = json.dumps(old, ensure_ascii=False)
        sm._redis = mock_redis
        sm.add_message("ou_1", "oc_1", {"role": "user", "content": "new"})
        saved = json.loads(mock_redis.setex.call_args[0][2])
        assert len(saved) == MAX_MESSAGES
        # 最早一条被裁掉，最新一条保留
        assert saved[-1] == {"role": "user", "content": "new"}
        assert all(m["content"] != "m0" for m in saved)

    def test_replace_history_sets_ttl(self):
        sm = SessionManager("redis://localhost:6379/0", ttl=777)
        mock_redis = MagicMock()
        sm._redis = mock_redis
        msgs = [{"role": "assistant", "content": "ok"}]
        sm.replace_history("ou_1", "oc_1", msgs)
        args = mock_redis.setex.call_args[0]
        assert args[0] == "agent:session:ou_1:oc_1"
        assert args[1] == 777
        assert json.loads(args[2]) == msgs

    def test_clear_session(self):
        sm = SessionManager("redis://localhost:6379/0")
        mock_redis = MagicMock()
        sm._redis = mock_redis
        sm.clear_session("ou_1", "oc_1")
        mock_redis.delete.assert_called_once_with("agent:session:ou_1:oc_1")
