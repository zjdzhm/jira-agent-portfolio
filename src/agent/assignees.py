"""将姓名和近似输入匹配到真实 Jira 用户；近似结果只作为候选。"""

from difflib import SequenceMatcher


def _identity(user: dict) -> tuple[str, str, str]:
    return tuple(str(user.get(field) or "").strip().casefold()
                 for field in ("name", "displayName", "emailAddress"))


def _score(query: str, user: dict) -> float:
    values = _identity(user)
    return max(max(SequenceMatcher(None, query, value).ratio(),
                   0.8 if query in value else 0) for value in values)


def _active_users(users: list) -> dict:
    if not isinstance(users, list):
        raise ValueError("Jira 人员查询返回格式异常")
    return {user["name"]: user for user in users
            if isinstance(user, dict) and user.get("active") is True
            and isinstance(user.get("name"), str) and user["name"].strip()}


def find_assignee(jira_client, query: str) -> dict:
    if not isinstance(query, str) or not query.strip() or len(query) > 80:
        raise ValueError("请提供不超过 80 字的经办人姓名、账号或邮箱")
    if any(ord(char) < 32 for char in query):
        raise ValueError("经办人包含无效字符")
    query = query.strip().casefold()
    users = _active_users(jira_client.find_user(query))
    exact = [user for user in users.values() if query in _identity(user)]
    # 优先采用精确账号/邮箱，显示名相同的用户必须交由用户选择。
    accounts = [user for user in exact if query in (_identity(user)[0], _identity(user)[2])]
    exact = accounts or exact
    if exact:
        return _result(exact, exact=True)
    # 有限次扩大查询，再用姓名/账号相似度排序；不把猜测直接提交给 Jira。
    fragments = {query[:1] if any('\u4e00' <= char <= '\u9fff' for char in query) else query[:3], query[-2:]}
    for fragment in sorted(fragments - {query}):
        users.update(_active_users(jira_client.find_user(fragment)))
    candidates = [user for user in users.values() if _score(query, user) >= 0.6]
    candidates.sort(key=lambda user: (-_score(query, user), user["name"]))
    return _result(candidates, exact=False)


def _result(users: list[dict], *, exact: bool) -> dict:
    resolved = users[0]["name"] if exact and len(users) == 1 else ""
    return {
        "assignee": resolved,
        "candidates": [{"name": user["name"], "displayName": user.get("displayName") or user["name"]}
                       for user in users[:5]],
        "needs_selection": not bool(resolved),
        "more_candidates": len(users) > 5,
    }


def validate_assignee(jira_client, project_key: str, query: str) -> dict:
    result = find_assignee(jira_client, query)
    if not result["assignee"]:
        return {**result, "error": "经办人尚未唯一匹配，本次未创建。请选择候选账号或补充姓名/邮箱，保留其他已填内容。"}
    if not jira_client.is_assignable_user(project_key, result["assignee"]):
        return {"error": "该经办人不能被指派到当前项目，本次未创建，请选择其他经办人，保留其他已填内容。"}
    return result
