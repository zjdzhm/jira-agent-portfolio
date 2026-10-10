from pathlib import Path
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.documents import Document
from langchain_core.messages import AIMessage

from jira_agent_revised.agent import JiraAgentApp
from jira_agent_revised.knowledge import HierarchicalKnowledgeStore
from jira_agent_revised.schemas import (
    BoundaryEstimate,
    CandidateRef,
    DocumentJudgement,
    QueryMemory,
    QueryPlan,
    RetrievalStats,
    SearchRecord,
    SearchStats,
    SessionState,
)
from jira_agent_revised.search_service import JiraSearchService


def test_adaptive_verified_judges_only_boundary_candidates_once():
    documents = [
        Document(id=str(i), page_content=f'issue {i}',
                 metadata={'issueKey': f'J-{i}', 'documentId': str(i),
                           'summary': f'issue {i}', 'hybridRank': i})
        for i in range(1, 5)
    ]

    class Repository:
        def resolve_site_filter_value(self, _query):
            return None

        def filter_documents(self, _filters, *, source_documents):
            return source_documents

    Repository.documents = documents

    class Retrieval:
        calls = 0

        def rank(self, query, candidates):
            self.calls += 1
            assert query == '虚焊未检出'
            return SimpleNamespace(
                ranked_documents=candidates,
                stats=RetrievalStats(retrieval_applied=True, bm25_applied=True,
                                     vector_applied=True, union_count=4),
            )

    class Verifier:
        calls = 0

        def judge_many(self, _query, candidates):
            self.calls += 1
            assert [doc.metadata['issueKey'] for doc in candidates] == ['J-1', 'J-2', 'J-3']
            return [
                DocumentJudgement(issue_key='J-1', label='relevant', score=90),
                DocumentJudgement(issue_key='J-2', label='uncertain', score=50),
                DocumentJudgement(issue_key='J-3', label='irrelevant', score=10),
            ]

        def classify_label(self, item):
            return item.label

    class Store:
        saved = None

        def save_search(self, record):
            self.saved = record
            return Path('search.json')

    retrieval, verifier, store = Retrieval(), Verifier(), Store()
    service = JiraSearchService(
        settings=SimpleNamespace(judge_batch_size=24),
        repository=Repository(),
        planner=SimpleNamespace(plan=lambda _query: QueryPlan(semantic_query='虚焊未检出')),
        retrieval=retrieval,
        verifier=verifier,
        boundary=SimpleNamespace(estimate=lambda _query, _ranked: BoundaryEstimate(
            estimated_boundary_rank=2, guard_count=1, selected_upto_rank=3,
            verifier_issue_evaluations=4,
        )),
        store=store,
    )
    result = service.search(user_query='虚焊未检出', thread_id='test',
                            verification_mode='adaptive_verified')

    assert retrieval.calls == 1
    assert verifier.calls == 1
    assert [row.issue_key for row in result.record.candidates] == ['J-1']
    assert [row.strict_label for row in result.record.reviewed_candidates] == [
        'relevant', 'uncertain', 'irrelevant'
    ]
    assert result.record.stats.verification_input_count == 3
    assert result.record.stats.verified_relevant_count == 1
    assert result.record.stats.verified_uncertain_count == 1
    assert result.record.stats.verified_irrelevant_count == 1
    assert result.record.stats.verifier_issue_evaluations == 7
    assert store.saved is result.record


def test_direct_analysis_uses_verified_result_without_second_search():
    record = SearchRecord(
        search_id='search-one', thread_id='chat-one', user_query='虚焊未检出',
        plan=QueryPlan(semantic_query='虚焊未检出'),
        stats=SearchStats(verification_mode='adaptive_verified',
                          verification_method='llm_full_pass',
                          verification_complete=True,
                          verified_relevant_count=1),
        candidates=[],
    )
    doc = Document(id='1', page_content='test',
                   metadata={'issueKey': 'J-1', 'documentId': '1'})
    calls = {'search': 0, 'model': 0}

    def search(**kwargs):
        calls['search'] += 1
        assert kwargs['verification_mode'] == 'adaptive_verified'
        return SimpleNamespace(record=record, selected_documents=[doc])

    def invoke(messages):
        calls['model'] += 1
        assert 'J-1' in messages[1].content
        assert 'previous deterministic' in messages[1].content
        assert 'previous analytical memory' in messages[1].content
        return AIMessage(content='已验证 1 条相关工单。')

    app = object.__new__(JiraAgentApp)
    app.settings = SimpleNamespace(recent_query_memories=6)
    app.search_service = SimpleNamespace(search=search)
    app.knowledge_store = SimpleNamespace(
        load_session_state=lambda _thread_id: SessionState(),
        build_deterministic_context=lambda _thread_id, _limit: 'previous deterministic',
        build_analytical_context=lambda _thread_id, _limit: 'previous analytical memory',
        update_session_after_search=lambda **kwargs: kwargs['state'],
    )
    app.repository = SimpleNamespace(raw_issue_for_document=lambda _doc: {
        'issueKey': 'J-1', 'basicDetails': {'summary': '虚焊未检出'},
        'description': '测试描述',
    })
    app.agent_model = SimpleNamespace(invoke=invoke)

    with patch('jira_agent_revised.agent.build_aggregates',
               return_value={'recordCount': 1}):
        answer, returned_record = app.run_verified_query(
            '虚焊未检出', thread_id='chat-one'
        )
    assert answer == '已验证 1 条相关工单。'
    assert returned_record is record
    assert calls == {'search': 1, 'model': 1}


def test_completed_verified_search_persists_compact_memory(tmp_path):
    record = SearchRecord(
        search_id='search-memory', thread_id='chat-memory', user_query='虚焊未检出',
        plan=QueryPlan(semantic_query='虚焊未检出'),
        stats=SearchStats(
            verification_mode='adaptive_verified',
            selection_semantics='llm_verified_set',
            verification_method='llm_full_pass',
            verification_complete=True,
        ),
        candidates=[CandidateRef(
            issue_key='J-1', document_id='1', rank=1, summary='虚焊未检出',
            strict_label='relevant',
        )],
    )
    store = HierarchicalKnowledgeStore(tmp_path)
    store.save_search(record)
    captured = {}

    def summarize(**kwargs):
        captured.update(kwargs)
        return QueryMemory(
            query=record.user_query,
            query_topic='虚焊未检出',
            concise_summary='找到一条相关事项。',
        )

    app = object.__new__(JiraAgentApp)
    app.knowledge_store = store
    app.memory_condenser = SimpleNamespace(summarize=summarize)
    path = app.persist_verified_memory(record=record, final_answer='分析结果')

    assert path.name == 'memory.json'
    assert path.exists()
    assert captured['final_answer'] == '分析结果'
    assert captured['manifest'][0]['issueKey'] == 'J-1'
    assert store.get_memory('chat-memory', 'search-memory').concise_summary == '找到一条相关事项。'
    index = json.loads((tmp_path / 'threads' / 'chat-memory' / 'index.json').read_text('utf-8'))
    assert index['searches'][0]['memoryReady'] is True
