"""SiteConfig tests for explicit group-to-site bindings."""

from unittest.mock import MagicMock

import pytest
from redis.exceptions import WatchError

from src.agent.tools.jira_tools import _check_append_site
from src.site_config import SiteConfig


def _site_config():
    redis_client = MagicMock()
    redis_client.hgetall.return_value = {}
    redis_client.scan.return_value = (0, [])
    return SiteConfig(MagicMock(), redis_client), redis_client


def test_set_site_does_not_derive_nextcloud_path_from_jira_field():
    site_config, redis_client = _site_config()

    result = site_config.set_site("beijing_shiyuan", {
        "name": "北京识渊科技",
        "jira_field_value": "B北京市 - S识渊科技",
        "feishu_chat_ids": ["oc_test"],
    })

    assert result["name"] == "北京识渊科技"
    stored = redis_client.hset.call_args.kwargs["mapping"]
    assert "region" not in stored
    assert "nextcloud_customer_path" not in stored


def test_set_site_accepts_value_without_location_inference():
    site_config, _ = _site_config()

    result = site_config.set_site("site", {
        "name": "明确现场名称",
        "jira_field_value": "任意明确绑定值",
        "feishu_chat_ids": ["oc_test"],
    })

    assert result["jira_field_value"] == "任意明确绑定值"


def test_existing_chat_binding_returns_canonical_id_without_changing_directory_fields():
    site_config, redis_client = _site_config()
    redis_client.get.return_value = b"beijing_shiyuan"
    redis_client.hgetall.return_value = {
        b"name": "北京识渊科技".encode(),
        b"jira_field_value": "B北京市 - S识渊科技".encode(),
        b"feishu_chat_ids": b'["oc_test"]',
    }

    site = site_config.get_site_by_chat("oc_test")

    assert site == {
        "id": "beijing_shiyuan",
        "name": "北京识渊科技",
        "jira_field_value": "B北京市 - S识渊科技",
        "feishu_chat_ids": ["oc_test"],
    }


@pytest.fixture
def bound_site():
    site_config, redis_client = _site_config()
    redis_client.get.return_value = b"beijing_jingyi"
    redis_client.scan.return_value = (0, [b"site:beijing_jingyi"])
    redis_client.hgetall.return_value = {
        b"name": "B北京市 - J京仪".encode(),
        b"jira_field_value": "B北京市 - J京仪".encode(),
        b"feishu_chat_ids": b'["oc_test"]',
    }
    return site_config, redis_client


@pytest.mark.parametrize("stored_id", [None, b"old_id"])
def test_all_site_lookups_return_identity_from_redis_key(bound_site, stored_id):
    site_config, redis_client = bound_site
    if stored_id:
        redis_client.hgetall.return_value[b"id"] = stored_id
    results = [site_config.get_site("beijing_jingyi"), site_config.get_site_by_chat("oc_test"),
               site_config.get_site_by_jira_field("B北京市 - J京仪"), site_config.list_sites()[0]]
    assert all(site["id"] == "beijing_jingyi" for site in results)
    redis_client.hset.assert_not_called()


@pytest.mark.parametrize("parent,child,allowed", [
    ("B北京市", "J京仪", True),
    ("G广东省深圳市", "F飞腾云", False),
])
def test_material_append_compares_real_site_config_results(bound_site, parent, child, allowed):
    site_config, _ = bound_site
    fields = {"customfield_10703": {"value": parent, "child": {"value": child}}}
    context = {"site_config": site_config, "chat_id": "oc_test", "config": MagicMock()}
    if allowed:
        assert _check_append_site(fields, context) == "B北京市 - J京仪"
    else:
        with pytest.raises(ValueError, match="工单现场与当前群绑定不一致"):
            _check_append_site(fields, context)


@pytest.mark.parametrize("current_owner,delete_index", [
    (b"beijing_jingyi", True), (b"new_site", False), (None, False),
])
def test_deleting_site_only_removes_its_own_chat_index(bound_site, current_owner, delete_index):
    site_config, redis_client = bound_site
    pipe = redis_client.pipeline.return_value.__enter__.return_value
    pipe.get.return_value = current_owner
    assert site_config.delete_site("beijing_jingyi") is True
    pipe.watch.assert_called_once_with("chat_site:oc_test")
    if delete_index:
        pipe.delete.assert_called_once_with("chat_site:oc_test")
        pipe.execute.assert_called_once()
    else:
        pipe.delete.assert_not_called()
        pipe.execute.assert_not_called()
    assert [call.args[0] for call in redis_client.delete.call_args_list] == [
        "site:beijing_jingyi", "site:beijing_jingyi:notification_events",
    ]


def test_rebinding_during_index_deletion_keeps_new_binding(bound_site):
    site_config, redis_client = bound_site
    pipe = redis_client.pipeline.return_value.__enter__.return_value
    pipe.get.return_value = b"beijing_jingyi"
    pipe.execute.side_effect = WatchError("chat rebound before execute")
    assert site_config.delete_site("beijing_jingyi") is True
    assert all(call.args[0] != "chat_site:oc_test" for call in redis_client.delete.call_args_list)
    redis_client.pipeline.return_value.__exit__.assert_called_once()


def test_bot_removal_does_not_delete_chat_index_rebound_to_another_site(bound_site):
    site_config, redis_client = bound_site
    pipe = redis_client.pipeline.return_value.__enter__.return_value
    pipe.get.return_value = b"new_site"
    site_config.delete_site_by_chat("oc_test")
    pipe.delete.assert_not_called()
    assert all(call.args[0] != "chat_site:oc_test" for call in redis_client.delete.call_args_list)
