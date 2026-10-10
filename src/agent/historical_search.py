# === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED FILE ===
# 此文件仅负责把飞书中的只读历史检索请求转发给 jira_agent_revised。
"""Read-only bridge from Feishu search requests to jira_agent_revised.

The API job lives in the revised service; Redis only tracks where to deliver it.
No Jira write operation or existing Jira tool is changed here.
"""

import asyncio
import hashlib
import logging
import re
from collections.abc import Awaitable, Callable

import aiohttp


logger = logging.getLogger(__name__)
_ISSUE_KEY = re.compile(r"\b[A-Z][A-Z0-9_]*-\d+\b", re.I)
_SEARCH_WORDS = re.compile(r"搜索|检索|查找|查询|查下|查一下|搜|找出|找一下|找下|筛|过滤|统计")
_DEFECT_WORDS = re.compile(r"虚焊|漏检|未检出|误检|错检|缺陷|焊盘|焊点|封装|器件识别")
_JQL_FIELD = re.compile(
    r"\b(?:project|summary|status|assignee|issuetype|created|updated|priority)\s*(?:=|~|IN\b)",
    re.I,
)
_OTHER_INTENT = re.compile(
    r"创建|新建|建单|提交|添加|流转|修改|更新|关闭|删除|上传|转存|"
    r"取消|确认|预览|我的事项|我的任务|最近更新|帮助|help|"
    r"群聊|群里|文档|项目列表|权限|分配",
    re.I,
)
_SEARCH_TTL = 7 * 24 * 3600
_CSV_MAX_BYTES = 25 * 1024 * 1024


def is_historical_search_request(message: str, *, creation_active: bool = False) -> bool:
    """Conservative routing: uncertain or write-related messages stay on old paths."""
    text = (message or '').strip()
    if not text or creation_active or len(text) > 4000:
        return False
    if _OTHER_INTENT.search(text) or _ISSUE_KEY.search(text) or '://' in text:
        return False
    if _JQL_FIELD.search(text) or re.match(r'^(?:查询|查一下|查下)状态\b', text):
        return False
    if any(token in text.upper() for token in ('ORDER BY', ' AND ', ' OR ', 'JQL')):
        return False
    return bool(_SEARCH_WORDS.search(text) or _DEFECT_WORDS.search(text))


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode('utf-8')
    return str(value or '')


class HistoricalSearchError(RuntimeError):
    def __init__(self, message: str, *, terminal: bool = False):
        super().__init__(message)
        self.terminal = terminal


class HistoricalSearchClient:
    """Small authenticated client; never falls back to live Jira search."""

    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key

    async def _request(self, method: str, path: str, *, payload=None,
                       csv: bool = False):
        timeout = aiohttp.ClientTimeout(total=40)
        headers = {'X-API-Key': self.api_key}
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(method, self.base_url + path,
                                       headers=headers, json=payload) as response:
                if response.status == 401:
                    raise HistoricalSearchError('历史检索接口密钥无效', terminal=True)
                if response.status == 404:
                    raise HistoricalSearchError('历史检索任务不存在', terminal=True)
                if response.status >= 400:
                    raise HistoricalSearchError(f'历史检索接口返回 HTTP {response.status}')
                if csv:
                    length = int(response.headers.get('Content-Length', '0') or 0)
                    if length > _CSV_MAX_BYTES:
                        raise HistoricalSearchError('CSV 超过飞书文件发送上限')
                    data = await response.read()
                    if len(data) > _CSV_MAX_BYTES:
                        raise HistoricalSearchError('CSV 超过飞书文件发送上限')
                    return data
                return await response.json()

    async def submit(self, thread_id: str, query: str,
                     source_search_id: str | None = None) -> str:
        data = await self._request('POST', '/api/v1/query-jobs', payload={
            'thread_id': thread_id,
            'query': query,
            'source_search_id': source_search_id,
        })
        job_id = str(data.get('job_id') or '')
        if not re.fullmatch(r'[a-f0-9]{32}', job_id):
            raise HistoricalSearchError('历史检索接口未返回有效任务编号')
        return job_id

    async def status(self, job_id: str) -> dict:
        return await self._request('GET', f'/api/v1/query-jobs/{job_id}')

    async def issue_count(self, job_id: str) -> int:
        data = await self._request(
            'GET', f'/api/v1/query-jobs/{job_id}/issues?offset=0&limit=1'
        )
        return int(data.get('total') or 0)

    async def csv(self, job_id: str) -> bytes:
        return await self._request('GET',
                                   f'/api/v1/query-jobs/{job_id}/export.csv', csv=True)


class HistoricalSearchDispatcher:
    """Redis-backed delivery loop, separate from the sequential Feishu event loop."""

    def __init__(self, *, config, redis_client, feishu_client):
        agent_config = config.agent_config
        self.client = HistoricalSearchClient(
            agent_config.historical_search_url,
            agent_config.historical_search_api_key,
        )
        self.redis = redis_client
        self.feishu = feishu_client
        self.app_id = config.feishu_app_id
        self.csv_threshold = agent_config.historical_search_csv_threshold
        self.pending_key = f'historical_search:pending:{self.app_id}'
        self.task = None
        self._scope_resolver: Callable[[list[dict], str, str], Awaitable[str]] | None = None
        self._session_manager = None

    def set_scope_resolver(
        self,
        resolver: Callable[[list[dict], str, str], Awaitable[str]],
    ) -> None:
        """Use the outer Agent's LLM to understand search follow-ups semantically."""
        self._scope_resolver = resolver

    def set_session_manager(self, session_manager) -> None:
        """Share the original Agent's short-term conversation store."""
        self._session_manager = session_manager

    def _thread_id(self, sender_open_id: str, chat_id: str) -> str:
        raw = f'{self.app_id}:{chat_id}:{sender_open_id}'.encode('utf-8')
        return 'feishu-' + hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _job_key(job_id: str) -> str:
        return f'historical_search:job:{job_id}'

    @staticmethod
    def _last_key(thread_id: str) -> str:
        return f'historical_search:last:{thread_id}'

    @staticmethod
    def _last_query_key(thread_id: str) -> str:
        return f'historical_search:last_query:{thread_id}'

    @staticmethod
    def _active_key(thread_id: str) -> str:
        return f'historical_search:active:{thread_id}'

    def _history(self, sender_open_id: str, chat_id: str) -> list[dict]:
        if self._session_manager is None:
            return []
        return self._session_manager.get_history(sender_open_id, chat_id)

    def _record_message_once(
        self,
        sender_open_id: str,
        chat_id: str,
        *,
        role: str,
        content: str,
        event_id: str,
    ) -> None:
        """Append a historical-search turn to the original Agent session once."""
        if self._session_manager is None or not sender_open_id or not content:
            return
        history = self._session_manager.get_history(sender_open_id, chat_id)
        if any(
            isinstance(item, dict)
            and item.get('_historical_event_id') == event_id
            for item in history
        ):
            return
        self._session_manager.add_message(
            sender_open_id,
            chat_id,
            {
                'role': role,
                'content': content,
                '_historical_event_id': event_id,
            },
        )

    def _clear_active_job(self, thread_id: str, job_id: str) -> None:
        key = self._active_key(thread_id)
        if _text(self.redis.get(key)) == job_id:
            self.redis.delete(key)

    async def route_and_submit(
        self,
        query: str,
        sender_open_id: str,
        chat_id: str,
        *,
        creation_active: bool = False,
    ) -> bool:
        """Route with semantic session scope instead of phrase enumeration.

        Without a completed historical search the conservative read-only gate is
        retained. Once a prior result exists, the outer Agent's LLM decides
        whether the message refines that result, starts a new historical search,
        or belongs to the original Jira Agent.
        """
        if creation_active:
            return False

        text = (query or '').strip()
        if not text:
            return False

        thread_id = self._thread_id(sender_open_id, chat_id)
        history = self._history(sender_open_id, chat_id)
        active_job_id = _text(
            self.redis.get(self._active_key(thread_id))
        ) or None
        if active_job_id:
            active_record = {
                _text(key): _text(value)
                for key, value in self.redis.hgetall(
                    self._job_key(active_job_id)
                ).items()
            }
            active_query = active_record.get('query', '')
            if self._scope_resolver is None:
                raise HistoricalSearchError(
                    '上一轮历史 Jira 检索仍在进行，请等待完成。',
                    terminal=True,
                )
            active_decision = await self._scope_resolver(
                history, active_query, text
            )
            if active_decision == 'other':
                return False
            raise HistoricalSearchError(
                '上一轮历史 Jira 检索仍在进行，请等待结果返回后再继续筛选或发起新检索。',
                terminal=True,
            )

        previous_search_id = _text(
            self.redis.get(self._last_key(thread_id))
        ) or None

        if not previous_search_id:
            # Only the first historical request uses the conservative trigger;
            # all later messages are understood semantically with prior context.
            if not is_historical_search_request(text):
                return False
            await self.submit(
                text, sender_open_id, chat_id, source_search_id=None,
            )
            return True

        if self._scope_resolver is None:
            raise HistoricalSearchError(
                '历史检索上下文判断器未初始化，本次未发起检索。',
                terminal=True,
            )

        previous_query = _text(
            self.redis.get(self._last_query_key(thread_id))
        )
        decision = await self._scope_resolver(history, previous_query, text)
        if decision == 'other':
            return False
        if decision == 'previous_result':
            source_search_id = previous_search_id
        elif decision == 'new_historical_search':
            source_search_id = None
        else:
            raise HistoricalSearchError(
                '无法确定本次问题是继续筛选还是新检索，'
                '本次未发起检索。请说明“在上一轮结果中”或“重新查询全库”。',
                terminal=True,
            )

        await self.submit(
            text,
            sender_open_id,
            chat_id,
            source_search_id=source_search_id,
        )
        return True

    async def submit(
        self,
        query: str,
        sender_open_id: str,
        chat_id: str,
        *,
        source_search_id: str | None = None,
    ) -> str:
        thread_id = self._thread_id(sender_open_id, chat_id)
        job_id = await self.client.submit(thread_id, query, source_search_id)
        self.redis.hset(self._job_key(job_id), mapping={
            'chat_id': chat_id,
            'sender_open_id': sender_open_id,
            'thread_id': thread_id,
            'query': query,
            'source_search_id': source_search_id or '',
            'stage': 'pending',
        })
        self.redis.expire(self._job_key(job_id), _SEARCH_TTL)
        self.redis.sadd(self.pending_key, job_id)
        self.redis.setex(self._active_key(thread_id), _SEARCH_TTL, job_id)
        self._record_message_once(
            sender_open_id,
            chat_id,
            role='user',
            content=query,
            event_id=f'{job_id}:user',
        )
        self.feishu.send_text(chat_id, f'历史 Jira 检索已开始（任务 {job_id[:8]}）。完成后会自动回复。')
        return job_id

    def clear_session(self, sender_open_id: str, chat_id: str) -> None:
        thread_id = self._thread_id(sender_open_id, chat_id)
        self.redis.delete(self._last_key(thread_id))
        self.redis.delete(self._last_query_key(thread_id))
        self.redis.delete(self._active_key(thread_id))
        for raw_id in self.redis.smembers(self.pending_key):
            job_id = _text(raw_id)
            record = {_text(k): _text(v) for k, v in
                      self.redis.hgetall(self._job_key(job_id)).items()}
            if record.get('thread_id') == thread_id:
                self.redis.srem(self.pending_key, job_id)
                self.redis.delete(self._job_key(job_id))

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None

    async def run(self) -> None:
        while True:
            try:
                for raw_id in self.redis.smembers(self.pending_key):
                    job_id = _text(raw_id)
                    try:
                        await self._poll_one(job_id)
                    except Exception:
                        logger.exception('Historical search delivery failed for %s', job_id)
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('Historical search polling loop failed')
                await asyncio.sleep(5)

    async def _poll_one(self, job_id: str) -> None:
        key = self._job_key(job_id)
        record = {_text(k): _text(v) for k, v in self.redis.hgetall(key).items()}
        if not record:
            self.redis.srem(self.pending_key, job_id)
            return
        try:
            status = await self.client.status(job_id)
        except HistoricalSearchError as exc:
            if not exc.terminal:
                raise
            failure_text = (
                f'{exc}，请检查检索服务配置后重试；'
                '本次没有改用实时 Jira 查询。'
            )
            await asyncio.to_thread(
                self.feishu.send_text, record['chat_id'],
                failure_text,
            )
            self._record_message_once(
                record.get('sender_open_id', ''),
                record['chat_id'],
                role='assistant',
                content=failure_text,
                event_id=f'{job_id}:assistant',
            )
            self._clear_active_job(record['thread_id'], job_id)
            self.redis.srem(self.pending_key, job_id)
            self.redis.delete(key)
            return
        state = status.get('status')
        if state in ('queued', 'running'):
            return
        chat_id = record['chat_id']
        if state == 'failed':
            if status.get('error_code') == 'source_search_expired':
                self.redis.delete(self._last_key(record['thread_id']))
                self.redis.delete(self._last_query_key(record['thread_id']))
                failure_text = (
                    '上一轮历史检索结果已按周期清理，无法继续筛选。'
                    '请重新描述完整检索条件。'
                )
            else:
                failure_text = (
                    '历史 Jira 检索失败，请检查检索服务日志后重试；'
                    '本次没有改用实时 Jira 查询。'
                )
            await asyncio.to_thread(
                self.feishu.send_text, chat_id,
                failure_text,
            )
            self._record_message_once(
                record.get('sender_open_id', ''),
                chat_id,
                role='assistant',
                content=failure_text,
                event_id=f'{job_id}:assistant',
            )
            self._clear_active_job(record['thread_id'], job_id)
            self.redis.srem(self.pending_key, job_id)
            self.redis.delete(key)
            return
        if state != 'completed':
            raise HistoricalSearchError(f'未知任务状态: {state}')

        result = status.get('result') or {}
        search_id = str(result.get('search_id') or '')
        answer = str(result.get('answer') or '').strip()
        if not search_id or not answer:
            raise HistoricalSearchError('检索任务完成但缺少结果')
        stage = record.get('stage', 'pending')
        if stage == 'pending':
            await asyncio.to_thread(self.feishu.send_text, chat_id, answer)
            self._record_message_once(
                record.get('sender_open_id', ''),
                chat_id,
                role='assistant',
                content=answer,
                event_id=f'{job_id}:assistant',
            )
            self.redis.hset(key, 'stage', 'text_sent')
            stage = 'text_sent'
        if stage == 'text_sent':
            total = await self.client.issue_count(job_id)
            if total >= self.csv_threshold:
                try:
                    data = await self.client.csv(job_id)
                    await asyncio.to_thread(
                        self.feishu.send_file_bytes, chat_id, data,
                        f'jira-{search_id}.csv',
                    )
                except Exception:
                    logger.exception('Historical search CSV delivery failed for %s', job_id)
                    await asyncio.to_thread(
                        self.feishu.send_text, chat_id,
                        '检索分析已送达，但 CSV 发送失败；请联系管理员查看该任务。',
                    )
            self.redis.hset(key, 'stage', 'delivered')
        self.redis.setex(self._last_key(record['thread_id']), _SEARCH_TTL, search_id)
        self.redis.setex(
            self._last_query_key(record['thread_id']),
            _SEARCH_TTL,
            record.get('query', ''),
        )
        self._clear_active_job(record['thread_id'], job_id)
        self.redis.srem(self.pending_key, job_id)
        self.redis.delete(key)

# === HISTORICAL_SEARCH_INTEGRATION: END ADDED FILE ===
