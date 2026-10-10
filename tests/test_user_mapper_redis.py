"""UserMapper 的 Redis 生产映射读取测试"""

import pytest
from unittest.mock import MagicMock

from src.user_mapper import UserMapper


class FakeRedis:
    """模拟 redis 客户端（decode_responses=False）"""
    def __init__(self, store=None):
        self.store = {}
        if store:
            self.store.update({
                k.encode(): {f.encode(): v.encode() for f, v in fields.items()}
                for k, fields in store.items()
            })

    def type(self, key):
        v = self.store.get(key if isinstance(key, bytes) else key.encode())
        if v is None:
            return b"none"
        return b"hash" if isinstance(v, dict) else b"string"

    def hgetall(self, key):
        v = self.store.get(key if isinstance(key, bytes) else key.encode())
        return dict(v) if isinstance(v, dict) else {}

    def hget(self, key, field):
        v = self.store.get(key if isinstance(key, bytes) else key.encode())
        if isinstance(v, dict):
            return v.get(field if isinstance(field, bytes) else field.encode())
        return None

    def scan_iter(self, match=None, **kwargs):
        prefix = match.rstrip("*") if match and match.endswith("*") else match
        for k in self.store.keys():
            if isinstance(k, bytes) and k.decode().startswith(prefix or ""):
                yield k

    def get(self, key):
        v = self.store.get(key if isinstance(key, bytes) else key.encode())
        return v if isinstance(v, (bytes, str)) else None

    def setex(self, key, ttl, value):
        self.store[key if isinstance(key, bytes) else key.encode()] = (
            value if isinstance(value, bytes) else value.encode()
        )


class FakeFeishu:
    def __init__(self):
        self.get_user_by_email = lambda e: None
        self.get_user_by_open_id = lambda open_id: None


class FakeJira:
    def find_user(self, email):
        return []


class FakeConfig:
    redis_url = "redis://localhost:6379/0"


def _mapper(store=None):
    return UserMapper(
        FakeConfig(), FakeFeishu(), FakeJira(), FakeRedis(store),
    )


def test_get_feishu_open_id_from_email_keyed_hash():
    mapper = _mapper({"user:duankaili@sailyond.com": {
        "open_id": "ou_ext_biz",
        "name": "段凯丽",
        "email": "duankaili@sailyond.com",
    }})
    assert mapper.get_feishu_open_id("duankaili@sailyond.com") == "ou_ext_biz"


def test_get_feishu_open_id_from_openid_keyed_hash():
    mapper = _mapper({"user:ou_abc123": {
        "open_id": "ou_abc123",
        "name": "吴康乐",
        "email": "wukangle@sailyond.com",
    }})
    assert mapper.get_feishu_open_id("wukangle@sailyond.com") == "ou_abc123"


def test_get_feishu_open_id_from_enterprise_email_hash():
    mapper = _mapper({"user:ou_xyz": {
        "open_id": "ou_xyz",
        "email": "",
        "enterprise_email": "liuxining@sailyond.com",
    }})
    assert mapper.get_feishu_open_id("liuxining@sailyond.com") == "ou_xyz"


def test_get_feishu_open_id_missing():
    mapper = _mapper()
    assert mapper.get_feishu_open_id("nobody@sailyond.com") is None


def test_get_feishu_open_id_case_insensitive():
    mapper = _mapper({"user:ou_abc": {
        "open_id": "ou_abc",
        "email": "Wukangle@sailyond.com",
    }})
    assert mapper.get_feishu_open_id("wukangle@sailyond.com") == "ou_abc"


def test_get_feishu_user_by_open_id_includes_email():
    mapper = _mapper({"user:ou_owner": {
        "open_id": "ou_owner",
        "name": "现场工程师",
        "email": "fae@sailyond.com",
    }})
    user = mapper.get_feishu_user_by_open_id("ou_owner")
    assert user["email"] == "fae@sailyond.com"


def test_person_picker_reads_synced_ids_without_duplicate_email_entries():
    mapper = _mapper({
        "user:ou_alice": {"open_id": "ou_alice", "name": "同名"},
        "user:ou_bob": {"open_id": "ou_bob", "name": "同名"},
        "user:bob@example.test": {"open_id": "ou_bob"},
        "user:ou_invalid\n": {"open_id": "ou_invalid\n"},
    })
    assert mapper.list_feishu_open_ids() == ["ou_alice", "ou_bob"]


def test_person_picker_accepts_synced_directory_larger_than_old_candidate_limit():
    mapper = _mapper({f"user:ou_{index:032d}": {} for index in range(260)})
    assert len(mapper.list_feishu_open_ids()) == 260


def test_person_picker_does_not_silently_drop_users_over_capacity():
    mapper = _mapper({f"user:ou_{index:032d}": {} for index in range(401)})
    with pytest.raises(ValueError, match="候选超过卡片容量"):
        mapper.list_feishu_open_ids()


def test_person_picker_reports_unavailable_directory():
    mapper = _mapper()
    mapper._redis = None
    with pytest.raises(RuntimeError, match="缓存不可用"):
        mapper.list_feishu_open_ids()


@pytest.mark.parametrize("name", ["贺杰", "王小明", "李工程师", "Alex"])
def test_resolve_any_person_by_enterprise_email_when_personal_email_does_not_match(name):
    mapper = _mapper({"user:ou_person": {
        "open_id": "ou_person", "name": name,
        "email": "personal@example.test", "enterprise_email": " Work@Example.test ",
    }})
    mapper._jira.find_user = MagicMock(side_effect=lambda email: [
        {"name": "wrong", "emailAddress": "other@example.test", "active": True},
        {"name": "engineer", "emailAddress": "work@example.test", "active": True},
    ] if email == "work@example.test" else [])
    mapper._feishu.get_user_by_open_id = MagicMock()
    assert mapper.get_jira_username_by_open_id("ou_person") == "engineer"
    assert {call.args[0] for call in mapper._jira.find_user.call_args_list} == {
        "personal@example.test", "work@example.test",
    }
    mapper._feishu.get_user_by_open_id.assert_not_called()


@pytest.mark.parametrize("cached_email", [None, "old@example.test", ""])
def test_missing_or_stale_mapping_retries_current_feishu_profile(cached_email):
    store = {} if cached_email is None else {"user:ou_person": {
        "open_id": "ou_person", "email": cached_email,
    }}
    mapper = _mapper(store)
    mapper._feishu.get_user_by_open_id = MagicMock(return_value={
        "open_id": "ou_person", "enterprise_email": "new@example.test",
    })
    mapper._jira.find_user = MagicMock(side_effect=lambda email: [
        {"name": "engineer", "emailAddress": "new@example.test", "active": True},
    ] if email == "new@example.test" else [])
    assert mapper.get_jira_username_by_open_id("ou_person") == "engineer"
    mapper._feishu.get_user_by_open_id.assert_called_once_with("ou_person")


@pytest.mark.parametrize("users", [
    ["engineer"],
    [{"name": "engineer", "active": True}],
    [{"name": "engineer", "emailAddress": "user@example.test", "active": False}],
    [{"name": "", "emailAddress": "user@example.test", "active": True}],
    [{"name": "similar", "emailAddress": "other-user@example.test", "active": True}],
    [{"name": name, "emailAddress": "user@example.test", "active": True} for name in ("one", "two")],
])
def test_unverifiable_inactive_or_ambiguous_accounts_are_not_selected(users):
    mapper = _mapper({"user:ou_person": {"open_id": "ou_person", "email": "user@example.test"}})
    mapper._jira.find_user = MagicMock(return_value=users)
    assert mapper.get_jira_username_by_open_id("ou_person") is None


def test_two_emails_pointing_to_different_accounts_do_not_choose_either():
    mapper = _mapper({"user:ou_person": {
        "open_id": "ou_person", "email": "one@example.test", "enterprise_email": "two@example.test",
    }})
    mapper._jira.find_user = MagicMock(side_effect=lambda email: [
        {"name": email.split("@")[0], "emailAddress": email, "active": True},
    ])
    assert mapper.get_jira_username_by_open_id("ou_person") is None


def test_duplicate_email_is_queried_once_and_redis_error_can_use_live_profile():
    mapper = _mapper()
    mapper._redis.hgetall = MagicMock(side_effect=RuntimeError("Redis unavailable"))
    mapper._feishu.get_user_by_open_id = MagicMock(return_value={
        "open_id": "ou_person", "email": "user@example.test", "enterprise_email": "USER@EXAMPLE.TEST",
    })
    mapper._jira.find_user = MagicMock(return_value=[
        {"name": "engineer", "emailAddress": " User@Example.Test ", "active": True},
    ])
    assert mapper.get_jira_username_by_open_id("ou_person") == "engineer"
    mapper._jira.find_user.assert_called_once_with("user@example.test")


def test_jira_failure_never_uses_an_unverified_identity():
    mapper = _mapper({"user:ou_person": {"open_id": "ou_person", "email": "user@example.test"}})
    mapper._jira.find_user = MagicMock(side_effect=RuntimeError("Jira unavailable"))
    assert mapper.get_jira_username_by_open_id("ou_person") is None


@pytest.mark.parametrize("open_id", [None, [], "", "someone", "ou_user\n"])
def test_invalid_person_id_never_queries_directory(open_id):
    mapper = _mapper()
    mapper._feishu.get_user_by_open_id = MagicMock()
    assert mapper.get_jira_username_by_open_id(open_id) is None
    mapper._feishu.get_user_by_open_id.assert_not_called()
