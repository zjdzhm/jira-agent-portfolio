# === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED TEST FILE ===
"""Tests for the opt-in, read-only historical search route."""

import asyncio
from types import SimpleNamespace

from src.agent.historical_search import (
    HistoricalSearchDispatcher,
    HistoricalSearchError,
    is_historical_search_request,
)


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.hashes = {}
        self.sets = {}

    def get(self, key):
        return self.values.get(key)

    def setex(self, key, ttl, value):
        self.values[key] = value

    def delete(self, key):
        self.values.pop(key, None)
        self.hashes.pop(key, None)

    def hset(self, key, field=None, value=None, mapping=None):
        row = self.hashes.setdefault(key, {})
        if mapping:
            row.update(mapping)
        else:
            row[field] = value

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def expire(self, key, ttl):
        pass

    def sadd(self, key, member):
        self.sets.setdefault(key, set()).add(member)

    def srem(self, key, member):
        self.sets.setdefault(key, set()).discard(member)

    def smembers(self, key):
        return set(self.sets.get(key, set()))


class FakeClient:
    def __init__(self):
        self.submissions = []

    async def submit(self, thread_id, query, source_search_id=None):
        self.submissions.append((thread_id, query, source_search_id))
        return 'a' * 32

    async def status(self, job_id):
        return {'status': 'completed', 'result': {
            'answer': '检索系统自己的分析', 'search_id': 'search-one'
        }}

    async def issue_count(self, job_id):
        return 22

    async def csv(self, job_id):
        return b'issue_key\nJ-1\n'


class FakeFeishu:
    def __init__(self):
        self.texts = []
        self.files = []

    def send_text(self, chat_id, text):
        self.texts.append((chat_id, text))

    def send_file_bytes(self, chat_id, data, filename):
        self.files.append((chat_id, data, filename))


class FakeSessions:
    def __init__(self):
        self.histories = {}

    def get_history(self, open_id, chat_id):
        return list(self.histories.get((open_id, chat_id), []))

    def add_message(self, open_id, chat_id, message):
        self.histories.setdefault((open_id, chat_id), []).append(message)


def _dispatcher():
    config = SimpleNamespace(
        feishu_app_id='cli_test',
        agent_config=SimpleNamespace(
            historical_search_url='http://localhost:8765',
            historical_search_api_key='test-key',
            historical_search_csv_threshold=20,
        ),
    )
    redis, feishu, sessions = FakeRedis(), FakeFeishu(), FakeSessions()
    dispatcher = HistoricalSearchDispatcher(
        config=config, redis_client=redis, feishu_client=feishu,
    )
    dispatcher.client = FakeClient()
    dispatcher.set_session_manager(sessions)
    return dispatcher, redis, feishu, sessions


def test_only_read_only_historical_search_is_routed():
    assert is_historical_search_request('搜虚焊未检出')
    assert is_historical_search_request('虚焊未检出')
    assert is_historical_search_request('在刚才结果中再筛金博轩')
    assert not is_historical_search_request('确认创建')
    assert not is_historical_search_request('查询我的事项')
    assert not is_historical_search_request('查下 PROJ-1')
    assert not is_historical_search_request('检索虚焊并创建工单')
    assert not is_historical_search_request('检索 summary ~ "虚焊" ORDER BY updated DESC')
    assert not is_historical_search_request('搜虚焊', creation_active=True)


def test_async_delivery_sends_direct_answer_and_csv():
    dispatcher, redis, feishu, sessions = _dispatcher()

    async def run():
        handled = await dispatcher.route_and_submit(
            '搜虚焊未检出', 'ou_user', 'oc_chat'
        )
        assert handled is True
        job_id = next(iter(redis.smembers(dispatcher.pending_key)))
        await dispatcher._poll_one(job_id)
        return job_id

    job_id = asyncio.run(run())
    assert job_id not in redis.smembers(dispatcher.pending_key)
    assert len(feishu.texts) == 2  # ack and revised Agent's answer
    assert feishu.texts[-1] == ('oc_chat', '检索系统自己的分析')
    assert feishu.files[0][1] == b'issue_key\nJ-1\n'
    assert feishu.files[0][2] == 'jira-search-one.csv'
    assert dispatcher.client.submissions[0][2] is None
    history = sessions.get_history('ou_user', 'oc_chat')
    assert [(item['role'], item['content']) for item in history] == [
        ('user', '搜虚焊未检出'),
        ('assistant', '检索系统自己的分析'),
    ]
    thread_id = dispatcher._thread_id('ou_user', 'oc_chat')
    assert redis.get(dispatcher._active_key(thread_id)) is None


def test_semantic_followup_reuses_last_search_and_clear_removes_it():
    dispatcher, redis, _, sessions = _dispatcher()
    thread_id = dispatcher._thread_id('ou_user', 'oc_chat')
    redis.setex(dispatcher._last_key(thread_id), 100, 'search-parent')
    redis.setex(
        dispatcher._last_query_key(thread_id), 100, '检索引脚框未识别工单'
    )
    sessions.add_message(
        'ou_user', 'oc_chat',
        {'role': 'user', 'content': '检索引脚框未识别工单'},
    )
    sessions.add_message(
        'ou_user', 'oc_chat',
        {'role': 'assistant', 'content': '找到 267 条工单'},
    )
    calls = []

    async def resolve(history, previous_query, current_query):
        calls.append((history, previous_query, current_query))
        return 'previous_result'

    dispatcher.set_scope_resolver(resolve)
    handled = asyncio.run(dispatcher.route_and_submit(
        '在上述检索中过滤出广东省深圳市鹏炬现场工单',
        'ou_user',
        'oc_chat',
    ))
    assert handled is True
    assert dispatcher.client.submissions[0][2] == 'search-parent'
    assert calls[0][0][-1]['content'] == '找到 267 条工单'
    assert calls[0][1:] == (
        '检索引脚框未识别工单',
        '在上述检索中过滤出广东省深圳市鹏炬现场工单',
    )
    dispatcher.clear_session('ou_user', 'oc_chat')
    assert redis.get(dispatcher._last_key(thread_id)) is None
    assert redis.get(dispatcher._last_query_key(thread_id)) is None
    assert not redis.smembers(dispatcher.pending_key)


def test_semantic_router_can_start_new_search_or_return_to_original_agent():
    dispatcher, redis, _, _ = _dispatcher()
    thread_id = dispatcher._thread_id('ou_user', 'oc_chat')
    redis.setex(dispatcher._last_key(thread_id), 100, 'search-parent')
    redis.setex(dispatcher._last_query_key(thread_id), 100, '检索引脚框未识别工单')
    decisions = iter(('new_historical_search', 'other'))

    async def resolve(_history, _previous_query, _current_query):
        return next(decisions)

    dispatcher.set_scope_resolver(resolve)
    assert asyncio.run(dispatcher.route_and_submit(
        '重新检索全库虚焊未检出', 'ou_user', 'oc_chat'
    )) is True
    assert dispatcher.client.submissions[0][2] is None
    assert asyncio.run(dispatcher.route_and_submit(
        '你是谁', 'ou_user', 'oc_chat'
    )) is False
    assert len(dispatcher.client.submissions) == 1


def test_followup_waits_until_active_historical_search_finishes():
    dispatcher, redis, _, _ = _dispatcher()

    async def resolve(_history, _previous_query, _current_query):
        return 'previous_result'

    dispatcher.set_scope_resolver(resolve)

    async def run():
        await dispatcher.submit('检索引脚框未识别工单', 'ou_user', 'oc_chat')
        try:
            await dispatcher.route_and_submit(
                '在上述结果中过滤深圳鹏炬现场工单',
                'ou_user',
                'oc_chat',
            )
        except HistoricalSearchError as exc:
            return str(exc)
        raise AssertionError('active search follow-up should have been rejected')

    message = asyncio.run(run())
    assert '仍在进行' in message
    assert len(dispatcher.client.submissions) == 1
    assert redis.smembers(dispatcher.pending_key)


def test_terminal_api_failure_notifies_without_live_fallback():
    dispatcher, redis, feishu, sessions = _dispatcher()

    async def broken_status(_job_id):
        raise HistoricalSearchError('历史检索任务不存在', terminal=True)

    dispatcher.client.status = broken_status

    async def run():
        job_id = await dispatcher.submit('搜虚焊', 'ou_user', 'oc_chat')
        await dispatcher._poll_one(job_id)
        return job_id

    job_id = asyncio.run(run())
    assert job_id not in redis.smembers(dispatcher.pending_key)
    assert '没有改用实时 Jira 查询' in feishu.texts[-1][1]
    history = sessions.get_history('ou_user', 'oc_chat')
    assert [item['role'] for item in history] == ['user', 'assistant']
    thread_id = dispatcher._thread_id('ou_user', 'oc_chat')
    assert redis.get(dispatcher._active_key(thread_id)) is None


def test_expired_source_clears_stale_pointer_and_requests_full_query():
    dispatcher, redis, feishu, _ = _dispatcher()
    thread_id = dispatcher._thread_id('ou_user', 'oc_chat')
    redis.setex(dispatcher._last_key(thread_id), 100, 'expired-search')
    redis.setex(dispatcher._last_query_key(thread_id), 100, '旧检索条件')

    async def failed_status(_job_id):
        return {'status': 'failed', 'error_code': 'source_search_expired'}

    dispatcher.client.status = failed_status

    async def run():
        job_id = await dispatcher.submit(
            '继续筛选', 'ou_user', 'oc_chat', source_search_id='expired-search'
        )
        await dispatcher._poll_one(job_id)

    asyncio.run(run())
    assert redis.get(dispatcher._last_key(thread_id)) is None
    assert redis.get(dispatcher._last_query_key(thread_id)) is None
    assert '请重新描述完整检索条件' in feishu.texts[-1][1]

# === HISTORICAL_SEARCH_INTEGRATION: END ADDED TEST FILE ===
