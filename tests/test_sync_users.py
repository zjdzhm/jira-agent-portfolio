"""通讯录同步保留两类邮箱，供经办人精确映射。"""

from unittest.mock import MagicMock, patch

from src.scripts.sync_users import _list_users_in_department, _save_user


def test_all_pages_preserve_personal_and_enterprise_email():
    users = [
        {"open_id": "ou_one", "user_id": "one", "name": "同名",
         "email": "personal@example.test", "enterprise_email": "one@example.test"},
        {"open_id": "ou_two", "user_id": "two", "name": "同名",
         "enterprise_email": "two@example.test"},
    ]
    pages = [MagicMock(), MagicMock()]
    for index, page in enumerate(pages):
        page.json.return_value = {"code": 0, "data": {
            "items": [users[index]], "has_more": index == 0, "page_token": "next",
        }}
    with patch("src.scripts.sync_users.httpx.get", side_effect=pages) as request:
        result = _list_users_in_department("test-token", "department")
    assert request.call_args_list[1].kwargs["params"]["page_token"] == "next"
    assert len(result) == 2
    cache = MagicMock()
    for index, user in enumerate(result):
        _save_user(cache, user)
        saved = cache.hset.call_args_list[index * 2].kwargs["mapping"]
        assert saved["enterprise_email"] == users[index]["enterprise_email"]
        assert saved["email"] == users[index].get("email", users[index]["enterprise_email"])
