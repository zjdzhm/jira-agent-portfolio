import time
import threading

from fastapi.testclient import TestClient

from jira_agent_revised.integration_api import IntegrationJobs, QueryJobRequest, create_app
from jira_agent_revised.schemas import CandidateRef, QueryPlan, SearchRecord, SearchStats


def test_index_warmup_keeps_health_alive_and_blocks_queries_until_ready(tmp_path, monkeypatch):
    monkeypatch.setenv('JIRA_REVISED_RUNTIME_DIR', str(tmp_path))
    started, release = threading.Event(), threading.Event()

    def warmup(_jobs):
        started.set()
        release.wait(5)

    monkeypatch.setattr(IntegrationJobs, 'warmup', warmup)
    with TestClient(create_app(api_key='0123456789abcdef')) as client:
        try:
            assert started.wait(2)
            assert client.get('/health').status_code == 200
            assert client.get('/ready').status_code == 503
            response = client.post('/api/v1/query-jobs', headers={'X-API-Key': '0123456789abcdef'},
                                   json={'thread_id': 'chat-one', 'query': 'search'})
            assert response.status_code == 503
            assert response.json()['detail'] == 'warming_up'
            for suffix in ('issues', 'reviewed', 'export.csv'):
                assert client.get(f'/api/v1/query-jobs/previous/{suffix}',
                                  headers={'X-API-Key': '0123456789abcdef'}).status_code == 503
            release.set()
            for _ in range(100):
                if client.get('/ready').status_code == 200:
                    break
                time.sleep(0.01)
            assert client.get('/ready').status_code == 200
        finally:
            release.set()


def test_initialization_failure_is_unhealthy_without_exposing_error(tmp_path, monkeypatch):
    monkeypatch.setenv('JIRA_REVISED_RUNTIME_DIR', str(tmp_path))

    def warmup(_jobs):
        raise RuntimeError('private initialization details')

    monkeypatch.setattr(IntegrationJobs, 'warmup', warmup)
    with TestClient(create_app(api_key='0123456789abcdef')) as client:
        for _ in range(100):
            if client.get('/health').status_code == 503:
                break
            time.sleep(0.01)
        assert client.get('/health').status_code == 503
        assert client.get('/ready').json()['detail'] == 'initialization_failed'


def test_private_job_api_auth_pagination_audit_and_csv(tmp_path):
    record = SearchRecord(
        search_id='search-one', thread_id='chat-one', user_query='虚焊未检出',
        plan=QueryPlan(semantic_query='虚焊未检出'),
        stats=SearchStats(verification_mode='adaptive_verified',
                          selection_semantics='llm_verified_set',
                          verification_method='llm_full_pass',
                          verification_complete=True, semantic_conditions_verified=True,
                          verification_input_count=2, verified_relevant_count=1,
                          verified_uncertain_count=1, verified_irrelevant_count=0),
        candidates=[CandidateRef(issue_key='J-1', document_id='1', rank=1,
                                 summary='=SUM(1,2)', strict_label='relevant',
                                 strict_reason='matched original description')],
        reviewed_candidates=[
            CandidateRef(issue_key='J-1', document_id='1', rank=1,
                         summary='=SUM(1,2)', strict_label='relevant',
                         strict_reason='matched original description'),
            CandidateRef(issue_key='J-2', document_id='2', rank=2,
                         summary='maybe', strict_label='uncertain'),
        ],
    )

    class Runner:
        knowledge_store = type('Store', (), {'load_search':
            lambda self, thread_id, search_id: record})()
        repository = type('Repository', (), {'issue_for_key':
            lambda self, key: {
                'issueKey': key,
                'basicDetails': {
                    'summary': '=SUM(1,2)', 'issueType': 'Bug',
                    'status': 'To Do', 'priority': 'High',
                    'products': ['AOI'], 'labels': ['miss'],
                    'fixVersions': ['1.0'], 'testSite': '北京测试',
                    'deviceModel': 'M1',
                },
                'personnel': {
                    'assignee': 'alice', 'reporter': 'bob', 'creator': 'bob',
                },
                'timeTracking': {
                    'created': '2026-01-01', 'updated': '2026-01-02',
                    'lastViewed': '2026-01-03',
                },
                'description': '原始描述',
                'comments': [{'body': '原始评论'}],
            }})()

        def __init__(self):
            self.memory_calls = []

        def run_verified_query(self, query, *, thread_id, source_search_id=None):
            assert query == '虚焊未检出'
            assert thread_id == 'chat-one'
            return '检索分析结果', record

        def persist_verified_memory(self, *, record, final_answer):
            self.memory_calls.append((record.search_id, final_answer))
            return 'memory.json'

    runner = Runner()
    jobs = IntegrationJobs(tmp_path / 'jobs.sqlite3', runner=runner)
    app = create_app(api_key='0123456789abcdef', jobs=jobs)
    try:
        with TestClient(app) as client:
            assert client.post('/api/v1/query-jobs', json={
                'thread_id': 'chat-one', 'query': '虚焊未检出'
            }).status_code == 401
            headers = {'X-API-Key': '0123456789abcdef'}
            created = client.post('/api/v1/query-jobs', headers=headers, json={
                'thread_id': 'chat-one', 'query': '虚焊未检出'
            })
            assert created.status_code == 202
            job_id = created.json()['job_id']
            for _ in range(100):
                job = client.get(f'/api/v1/query-jobs/{job_id}', headers=headers).json()
                if job['status'] == 'completed':
                    break
                time.sleep(0.01)
            assert job['status'] == 'completed'
            assert job['result']['answer'] == '检索分析结果'
            issues = client.get(f'/api/v1/query-jobs/{job_id}/issues',
                                headers=headers).json()
            assert issues['total'] == 1
            assert issues['items'][0]['issue_key'] == 'J-1'
            assert issues['items'][0]['description'] == '原始描述'
            assert issues['items'][0]['comments'] == [{'body': '原始评论'}]
            assert issues['items'][0]['reason'] == 'matched original description'
            assert 'rank' not in issues['items'][0]
            assert 'label' not in issues['items'][0]
            assert 'score' not in issues['items'][0]
            assert 'evidence' not in issues['items'][0]
            reviewed = client.get(f'/api/v1/query-jobs/{job_id}/reviewed',
                                  headers=headers).json()
            assert reviewed['total'] == 2
            assert 'label' not in reviewed['items'][1]
            exported = client.get(f'/api/v1/query-jobs/{job_id}/export.csv',
                                  headers=headers)
            assert exported.status_code == 200
            assert "'=SUM(1,2)" in exported.text
            assert '原始描述' in exported.text
            assert '原始评论' in exported.text
            assert 'matched original description' in exported.text
            header_columns = exported.text.splitlines()[0].lower().split(',')
            assert 'rank' not in header_columns
            assert 'label' not in header_columns
            assert 'labels' in header_columns
            assert 'score' not in header_columns
            assert 'evidence' not in header_columns
            for _ in range(100):
                if runner.memory_calls:
                    break
                time.sleep(0.01)
            assert runner.memory_calls == [('search-one', '检索分析结果')]
    finally:
        jobs.close()


def test_missing_source_search_returns_stable_expired_error(tmp_path):
    class Store:
        def load_search(self, _thread_id, _search_id):
            return None

    class Runner:
        knowledge_store = Store()

        def run_verified_query(self, *_args, **_kwargs):
            raise AssertionError('expired source must be rejected before inference')

    jobs = IntegrationJobs(tmp_path / 'jobs.sqlite3', runner=Runner())
    try:
        job_id = jobs.create(QueryJobRequest(
            thread_id='chat-one', query='continue filtering',
            source_search_id='expired-search',
        ))
        for _ in range(100):
            job = jobs.get(job_id)
            if job['status'] == 'failed':
                break
            time.sleep(0.01)
        assert job['status'] == 'failed'
        assert job['error_code'] == 'source_search_expired'
    finally:
        jobs.close()
