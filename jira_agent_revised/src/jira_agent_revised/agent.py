from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import ModelRequest, dynamic_prompt
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.messages import HumanMessage, SystemMessage

from .config import Settings
from .context_builder import build_aggregates
from .knowledge import HierarchicalKnowledgeStore, QueryMemoryCondenser
from .memory import MemoryBundle, build_context_middleware
from .models import (
    build_agent_model,
    build_embeddings,
    build_judge_model,
    build_memory_model,
)
from .planner import QueryPlanner
from .prompts import build_final_system_prompt
from .repository import JiraRepository
from .retrieval import HybridRetrievalService
from .schemas import AppContext, RuntimeWorkspace, VerificationMode
from .search_service import JiraSearchService
from .tools import build_tools
from .verifier import AdaptiveBoundaryEstimator, LLMVerifier


def _message_text(message: Any) -> str:
    """Extract plain text from a LangChain message or message chunk."""
    content = getattr(message, 'content', '')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        pieces: list[str] = []
        for block in content:
            if isinstance(block, str):
                pieces.append(block)
            elif isinstance(block, dict) and block.get('type') == 'text':
                pieces.append(str(block.get('text', '')))
        return ''.join(pieces)
    return ''


def _last_ai_text(messages: list[Any]) -> str:
    """Return the latest non-empty AI message text."""
    for message in reversed(messages):
        if not isinstance(message, AIMessage):
            continue
        text = _message_text(message).strip()
        if text:
            return text
    return ''


def _runtime_search_context(context: AppContext) -> str:
    loaded = list(context.workspace.loaded_searches.values())
    if len(loaded) <= 1:
        current = context.workspace.current_search
        return current.context_text if current is not None else ''

    combined = sum(item.working_set_count for item in loaded)
    unique_keys = {
        issue_key
        for item in loaded
        for issue_key in item.issue_keys
        if issue_key
    }
    summary = json.dumps(
        {
            'loadedSearchContextCount': len(loaded),
            'combinedRecordCountNotDeduplicated': combined,
            'uniqueIssueCountAcrossLoadedSearches': len(unique_keys),
            'searches': [
                {
                    'searchId': item.search_id,
                    'query': item.user_query,
                    'workingSetCount': item.working_set_count,
                    'selectionSemantics': item.selection_semantics,
                    'verificationMethod': item.verification_method,
                    'verificationComplete': item.verification_complete,
                }
                for item in loaded
            ],
        },
        ensure_ascii=False,
    )
    bodies = '\n\n'.join(
        f'--- SEARCH CONTEXT {item.search_id} ---\n{item.context_text}'
        for item in loaded
    )
    return f'MULTI_SEARCH_CONTEXT_SUMMARY\n{summary}\n\n{bodies}'


def build_runtime_prompt_middleware():
    """Inject structured state, memories, and ephemeral Jira contexts."""

    @dynamic_prompt
    def runtime_prompt(request: ModelRequest) -> str:
        context: AppContext = request.runtime.context
        current_text = _runtime_search_context(context)
        supplemental_text = '\n'.join(
            item.context_text
            for item in context.workspace.supplemental_contexts
            if item.context_text
        )
        session_text = context.session_state.model_dump_json()

        analytical = context.analytical_memory_text
        if len(context.workspace.loaded_searches) >= 2:
            analytical = (
                '（当前同时加载多个完整 search context；为避免旧分析污染，本轮不注入历史分析 memory。）'
            )

        return build_final_system_prompt(
            deterministic_memory_text=context.deterministic_memory_text,
            analytical_memory_text=analytical,
            session_state_text=session_text,
            current_search_context=current_text,
            supplemental_context=supplemental_text,
        )

    return runtime_prompt


class JiraAgentApp:
    """Composition root for Jira retrieval, tools, Runtime context, and memory."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings()
        self.settings.ensure_runtime_dirs()

        self.repository = JiraRepository(self.settings.jira_json_path)
        self.agent_model = build_agent_model(self.settings)
        self.judge_model = build_judge_model(self.settings)
        self.memory_model = build_memory_model(self.settings)
        self.embeddings = build_embeddings(self.settings)

        self.knowledge_store = HierarchicalKnowledgeStore(
            self.settings.knowledge_dir,
            history_limit=self.settings.search_history_limit,
        )
        self.memory_condenser = QueryMemoryCondenser(
            self.settings,
            self.memory_model,
        )
        self.planner = QueryPlanner(self.settings, self.agent_model)
        self.retrieval = HybridRetrievalService(
            self.settings,
            self.repository,
            self.embeddings,
        )
        self.verifier = LLMVerifier(self.settings, self.judge_model)
        self.boundary = AdaptiveBoundaryEstimator(self.settings, self.verifier)
        self.search_service = JiraSearchService(
            settings=self.settings,
            repository=self.repository,
            planner=self.planner,
            retrieval=self.retrieval,
            verifier=self.verifier,
            boundary=self.boundary,
            store=self.knowledge_store,
        )

        self.memory = MemoryBundle(self.settings)
        tools = build_tools(
            self.settings,
            self.search_service,
            self.repository,
            self.knowledge_store,
        )
        middleware = [
            build_runtime_prompt_middleware(),
            *build_context_middleware(self.settings, self.memory_model),
        ]
        self.agent = create_agent(
            model=self.agent_model,
            tools=tools,
            middleware=middleware,
            checkpointer=self.memory.checkpointer,
            context_schema=AppContext,
        )

    def _runtime_context(
        self,
        *,
        thread_id: str,
        verification_mode: VerificationMode,
        debug: bool,
    ) -> AppContext:
        """Create one invocation-local Runtime context with persistent structured state."""
        return AppContext(
            thread_id=thread_id,
            verification_mode=verification_mode,
            debug=debug,
            deterministic_memory_text=self.knowledge_store.build_deterministic_context(
                thread_id,
                self.settings.recent_query_memories,
            ),
            analytical_memory_text=self.knowledge_store.build_analytical_context(
                thread_id,
                self.settings.recent_query_memories,
            ),
            session_state=self.knowledge_store.load_session_state(thread_id),
            workspace=RuntimeWorkspace(),
        )

    def _persist_search_memory(
        self,
        *,
        context: AppContext,
        final_answer: str,
    ) -> Iterator[dict[str, Any]]:
        """Persist analytical memory only for the final result-changing search this turn."""
        dirty = list(dict.fromkeys(context.workspace.memory_dirty_search_ids))
        if not dirty:
            return
        search_id = dirty[-1]
        record = self.knowledge_store.load_search(context.thread_id, search_id)
        if record is None:
            return

        if context.debug:
            yield {
                'type': 'debug',
                'event': {
                    'type': 'jira_stage',
                    'stage': 'memory_summary',
                    'payload': {
                        'searchId': search_id,
                        'scopeType': record.scope_type,
                        'sourceSearchId': record.source_search_id,
                        'selectionSemantics': record.stats.selection_semantics,
                        'verificationMethod': record.stats.verification_method,
                        'verificationComplete': record.stats.verification_complete,
                        'rawJiraProvidedToMemoryModel': False,
                        'finalAnswerChars': len(final_answer),
                        'manifestItems': len(record.candidates),
                    },
                },
            }

        path = self.persist_verified_memory(record=record, final_answer=final_answer)
        if context.debug:
            yield {
                'type': 'debug',
                'event': {
                    'type': 'jira_stage',
                    'stage': 'memory_persist',
                    'payload': {
                        'searchId': search_id,
                        'memoryPath': str(path),
                        'memoryType': 'historical_model_analysis',
                    },
                },
            }

    def persist_verified_memory(
        self,
        *,
        record: Any,
        final_answer: str,
    ) -> Path:
        """Persist one compact analytical memory for a completed verified search."""
        limitations: list[str] = []
        if record.stats.selection_semantics == 'adaptive_working_set':
            limitations.append(
                'Adaptive working set: only boundary probe windows were judged; '
                'membership does not prove semantic relevance.'
            )
        if record.stats.verification_method == 'llm_full_pass':
            limitations.append(
                'Full verification is LLM judgement over the current working set, '
                'not external human ground truth.'
            )
        if record.scope_type == 'historical_subset':
            limitations.append(
                f'This search is scoped to parent {record.source_search_id}; '
                'its counts are not automatically whole-corpus counts.'
            )

        manifest = [
            {
                'issueKey': candidate.issue_key,
                'rank': candidate.rank,
                'summary': candidate.summary,
            }
            for candidate in record.candidates
        ]
        memory = self.memory_condenser.summarize(
            record=record,
            final_answer=final_answer,
            manifest=manifest,
            limitations=limitations,
        )
        path = self.knowledge_store.save_memory(
            thread_id=record.thread_id,
            search_id=record.search_id,
            query=record.user_query,
            memory=memory,
        )
        return path

    def stream(
        self,
        user_input: str,
        *,
        thread_id: str,
        verification_mode: VerificationMode = 'adaptive',
        debug: bool = False,
    ) -> Iterator[dict[str, Any]]:
        """Stream assistant tokens and persist compact analytical memory afterward."""
        context = self._runtime_context(
            thread_id=thread_id,
            verification_mode=verification_mode,
            debug=debug,
        )
        config = {'configurable': {'thread_id': thread_id}}

        for chunk in self.agent.stream(
            {'messages': [{'role': 'user', 'content': user_input}]},
            config=config,
            context=context,
            stream_mode=['messages', 'updates', 'custom'],
            version='v2',
        ):
            chunk_type = chunk.get('type')
            if chunk_type == 'messages':
                data = chunk.get('data')
                if not isinstance(data, tuple) or len(data) != 2:
                    continue
                token, metadata = data
                if not isinstance(token, AIMessageChunk):
                    continue
                text = _message_text(token)
                if text:
                    yield {'type': 'token', 'text': text, 'metadata': metadata}
            elif chunk_type == 'custom' and debug:
                yield {'type': 'debug', 'event': chunk.get('data')}
            elif chunk_type == 'updates' and debug:
                yield {'type': 'update', 'event': chunk.get('data')}

        state = self.agent.get_state(config)
        messages = list(state.values.get('messages', []))
        final_answer = _last_ai_text(messages)
        yield from self._persist_search_memory(
            context=context,
            final_answer=final_answer,
        )

    def invoke(
        self,
        user_input: str,
        *,
        thread_id: str,
        verification_mode: VerificationMode = 'adaptive',
        debug: bool = False,
    ) -> str:
        """Run one request and return concatenated assistant text."""
        pieces: list[str] = []
        for event in self.stream(
            user_input,
            thread_id=thread_id,
            verification_mode=verification_mode,
            debug=debug,
        ):
            if event.get('type') == 'token':
                pieces.append(str(event.get('text', '')))
        return ''.join(pieces)

    def run_verified_query(
        self,
        user_query: str,
        *,
        thread_id: str,
        source_search_id: str | None = None,
    ) -> tuple[str, Any]:
        """Deterministically search, verify, then produce this Agent's final answer.

        The model cannot choose another retrieval tool here. Only a bounded sample
        of relevant issues is sent for narrative analysis; exact counts come from
        the complete verified set, which remains available through the API.
        """
        prior_session = self.knowledge_store.load_session_state(thread_id)
        prior_deterministic_memory = self.knowledge_store.build_deterministic_context(
            thread_id,
            self.settings.recent_query_memories,
        )
        prior_analytical_memory = self.knowledge_store.build_analytical_context(
            thread_id,
            self.settings.recent_query_memories,
        )
        execution = self.search_service.search(
            user_query=user_query,
            thread_id=thread_id,
            source_search_id=source_search_id,
            verification_mode='adaptive_verified',
        )
        record = execution.record
        documents = execution.selected_documents
        current_session = self.knowledge_store.update_session_after_search(
            thread_id=thread_id,
            state=prior_session,
            record=record,
        )
        aggregates = build_aggregates(self.repository, documents)
        sample = []
        for document in documents[:16]:
            issue = self.repository.raw_issue_for_document(document)
            basic = issue.get('basicDetails') or {}
            sample.append(
                {
                    'issueKey': issue.get('issueKey'),
                    'summary': basic.get('summary'),
                    'status': basic.get('status'),
                    'priority': basic.get('priority'),
                    'testSite': basic.get('testSite'),
                    'deviceModel': basic.get('deviceModel'),
                    'descriptionExcerpt': str(issue.get('description') or '')[:1200],
                }
            )
        evidence = {
            'searchId': record.search_id,
            'sourceSearchId': source_search_id,
            'query': user_query,
            'retrieval': record.stats.retrieval.model_dump(mode='json'),
            'verification': {
                'method': record.stats.verification_method,
                'complete': record.stats.verification_complete,
                'inputCount': record.stats.verification_input_count,
                'relevantCount': record.stats.verified_relevant_count,
                'uncertainCount': record.stats.verified_uncertain_count,
                'irrelevantCount': record.stats.verified_irrelevant_count,
                'estimatedBoundaryRank': record.stats.estimated_boundary_rank,
            },
            'aggregatesForAllRetainedIssues': aggregates,
            'sampleSize': len(sample),
            'sampleIssues': sample,
            'historicalContext': {
                'sessionState': current_session.model_dump(mode='json'),
                'deterministicSearchMemory': prior_deterministic_memory,
                'analyticalLongTermMemory': prior_analytical_memory,
            },
        }
        response = self.agent_model.invoke(
            [
                SystemMessage(
                    content=(
                        '你是 Jira 历史检索分析助手。检索和逐条验证已由程序完成，'
                        '不要重新检索。直接基于提供的验证结果回答用户。'
                        '精确数量只能取 verification 和 aggregates；'
                        '样本 issue 只能用于举例，不能据此推断全体根因或比例。'
                        '只给必要的代表性 issueKey。若 verification.method 为 '
                        'llm_full_pass，说明这是候选边界内的 LLM 判定，'
                        '不是全库人工精确总数；uncertain 单独说明。'
                        '若为 structured_exact，则说明是结构化字段精确过滤，'
                        '不要声称运行过逐条语义判定。'
                        '若无 relevant，明确说未找到已确认相关的候选。'
                        'historicalContext 仅用于保持会话连续性：其中 sessionState '
                        '和 deterministicSearchMemory 是程序状态，'
                        'analyticalLongTermMemory 是历史模型分析、属于低优先级提示；'
                        '不得让历史分析覆盖本轮 verification、aggregates 或样本证据，'
                        '也不得把历史分析当成本轮精确事实。'
                    )
                ),
                HumanMessage(content=json.dumps(evidence, ensure_ascii=False)),
            ]
        )
        answer = _message_text(response).strip()
        if not answer:
            raise RuntimeError('Jira Agent returned an empty analysis')
        return answer, record

    def close(self) -> None:
        """Release the SQLite checkpointer connection."""
        self.memory.close()
