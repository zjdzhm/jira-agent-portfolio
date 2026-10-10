from typing import Any

from langchain.tools import ToolRuntime, tool

from .config import Settings
from .context_builder import build_ephemeral_search_context, build_supplemental_context
from .knowledge import HierarchicalKnowledgeStore
from .repository import JiraRepository
from .schemas import (
    AppContext,
    ContextReceipt,
    CurrentSearchPayload,
    IssueDetailsInput,
    RehydrateReceipt,
    RehydrateSearchInput,
    SearchHistoryInput,
    SearchManifestInput,
    SearchMemoryInput,
    SearchToolInput,
    SearchToolReceipt,
    SupplementalContextPayload,
    VerifySearchInput,
    VerifySearchReceipt,
)
from .search_service import JiraSearchService


# IMPORTANT:
# Do not enable `from __future__ import annotations` in this file.
# ToolRuntime must remain directly inspectable for LangChain runtime injection.
def build_tools(
    settings: Settings,
    search_service: JiraSearchService,
    repository: JiraRepository,
    knowledge_store: HierarchicalKnowledgeStore,
):
    """Build all tools exposed to the main Jira agent."""

    def emit(
        runtime: ToolRuntime[AppContext],
        stage: str,
        payload: dict[str, Any],
    ) -> None:
        """Emit one debug event without ever breaking the business flow."""
        if not runtime.context.debug:
            return
        try:
            runtime.stream_writer(
                {
                    'type': 'jira_stage',
                    'stage': stage,
                    'payload': payload,
                }
            )
        except Exception:
            pass

    def current_payload(
        *,
        record,
        documents,
        source: str,
    ) -> CurrentSearchPayload:
        """Build a Runtime payload from a persisted SearchRecord and documents."""
        context_text = build_ephemeral_search_context(
            repository=repository,
            documents=documents,
            record=record,
            settings=settings,
            source=source,
        )
        return CurrentSearchPayload(
            search_id=record.search_id,
            user_query=record.user_query,
            verification_mode=record.stats.verification_mode,
            context_text=context_text,
            working_set_count=len(documents),
            selection_semantics=record.stats.selection_semantics,
            verification_method=record.stats.verification_method,
            verification_complete=record.stats.verification_complete,
            semantic_conditions_verified=record.stats.semantic_conditions_verified,
            source=source,
            source_search_id=record.source_search_id,
            issue_keys=[
                str(doc.metadata.get('issueKey', ''))
                for doc in documents
                if str(doc.metadata.get('issueKey', ''))
            ],
        )

    @tool(args_schema=SearchToolInput)
    def search_jira(
        user_query: str,
        runtime: ToolRuntime[AppContext],
        source_search_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or narrow a Jira working set using structured filters + hybrid retrieval.

        Keep the user's business query natural and concise. Do not rewrite phrases into
        artificial labels such as ``MISS``.
        """
        try:
            execution = search_service.search(
                user_query=user_query,
                thread_id=runtime.context.thread_id,
                verification_mode=runtime.context.verification_mode,
                source_search_id=source_search_id,
                debug=lambda stage, payload: emit(runtime, stage, payload),
            )
        except KeyError as exc:
            return {'error': str(exc)}

        source = 'scoped_search' if source_search_id else 'new_search'
        payload = current_payload(
            record=execution.record,
            documents=execution.selected_documents,
            source=source,
        )
        runtime.context.workspace.current_search = payload
        runtime.context.workspace.loaded_searches = {execution.record.search_id: payload}
        runtime.context.workspace.searches_used_this_turn.append(execution.record.search_id)
        runtime.context.workspace.result_search_ids_this_turn.append(execution.record.search_id)
        runtime.context.workspace.memory_dirty_search_ids.append(execution.record.search_id)

        runtime.context.session_state = knowledge_store.update_session_after_search(
            thread_id=runtime.context.thread_id,
            state=runtime.context.session_state,
            record=execution.record,
        )

        retrieval = execution.record.stats.retrieval
        receipt = SearchToolReceipt(
            search_id=execution.record.search_id,
            source_search_id=source_search_id,
            scope_type=execution.record.scope_type,
            verification_mode=execution.record.stats.verification_mode,
            working_set_count=execution.record.stats.working_set_count,
            selection_semantics=execution.record.stats.selection_semantics,
            semantic_conditions_verified=execution.record.stats.semantic_conditions_verified,
            verification_method=execution.record.stats.verification_method,
            verification_complete=execution.record.stats.verification_complete,
            bm25_applied=retrieval.bm25_applied,
            vector_applied=retrieval.vector_applied,
            bm25_count=retrieval.bm25_returned_count,
            vector_count=retrieval.vector_returned_count,
            union_count=retrieval.union_count,
            estimated_boundary_rank=execution.record.stats.estimated_boundary_rank,
            guard_count=execution.record.stats.guard_count,
            note=(
                '完整 Jira 已加载到当前 Runtime；ToolMessage 只保存 receipt。'
                'working_set_count 表示当前工作集数量，不是全库精确相关总数。'
            ),
        )
        return receipt.model_dump(mode='json')

    @tool(args_schema=VerifySearchInput)
    def verify_search_results(
        search_id: str,
        runtime: ToolRuntime[AppContext],
    ) -> dict[str, Any]:
        """Fully verify every Jira in an existing working set with the LLM Judge.

        Upgrade an unverified SearchRecord in place.
        """
        try:
            execution = search_service.verify_search(
                thread_id=runtime.context.thread_id,
                search_id=search_id,
                debug=lambda stage, payload: emit(runtime, stage, payload),
            )
        except KeyError as exc:
            return {'error': str(exc)}

        payload = current_payload(
            record=execution.record,
            documents=execution.selected_documents,
            source='verified',
        )
        runtime.context.workspace.current_search = payload
        runtime.context.workspace.loaded_searches = {search_id: payload}
        runtime.context.workspace.searches_used_this_turn.append(search_id)
        runtime.context.workspace.result_search_ids_this_turn.append(search_id)
        runtime.context.workspace.memory_dirty_search_ids.append(search_id)
        runtime.context.session_state.active_search_id = search_id
        runtime.context.session_state.active_query = execution.record.user_query
        runtime.context.session_state.active_source_search_id = execution.record.source_search_id
        runtime.context.session_state.active_selection_semantics = (
            execution.record.stats.selection_semantics
        )
        knowledge_store.save_session_state(
            runtime.context.thread_id,
            runtime.context.session_state,
        )

        return VerifySearchReceipt(
            search_id=search_id,
            verification_input_count=execution.verification_input_count,
            verified_relevant_count=execution.relevant_count,
            verified_uncertain_count=execution.uncertain_count,
            verified_irrelevant_count=execution.irrelevant_count,
            retained_count=len(execution.selected_documents),
            note=(
                '该 working set 已由 LLM Judge 全量逐条分类；当前结果只保留 relevant。'
                '这是模型判定结果，不等同于外部人工 ground truth。'
            ),
        ).model_dump(mode='json')

    @tool(args_schema=RehydrateSearchInput)
    def rehydrate_search_context(
        search_id: str,
        runtime: ToolRuntime[AppContext],
    ) -> dict[str, Any]:
        """Reload an unchanged historical result set into Runtime for re-analysis.

        Repeated calls in the same user turn append named search contexts rather than
        overwriting previous ones, which supports direct comparison of multiple sets.
        This tool does not create or change a Jira result set.
        """
        record = knowledge_store.load_search(runtime.context.thread_id, search_id)
        if record is None:
            return {'error': f'当前 thread 中不存在 search_id: {search_id}'}

        documents = search_service.rehydrate_documents(record)
        payload = current_payload(
            record=record,
            documents=documents,
            source='rehydrated',
        )
        runtime.context.workspace.loaded_searches[search_id] = payload
        if runtime.context.workspace.current_search is None:
            runtime.context.workspace.current_search = payload
        runtime.context.workspace.searches_used_this_turn.append(search_id)

        loaded = list(runtime.context.workspace.loaded_searches.values())
        combined = sum(item.working_set_count for item in loaded)
        unique_keys = {
            issue_key
            for item in loaded
            for issue_key in item.issue_keys
            if issue_key
        }
        return RehydrateReceipt(
            search_id=record.search_id,
            loaded_count=len(documents),
            original_query=record.user_query,
            selection_semantics=record.stats.selection_semantics,
            verification_method=record.stats.verification_method,
            verification_complete=record.stats.verification_complete,
            loaded_search_contexts=len(loaded),
            combined_loaded_issue_count=combined,
            unique_loaded_issue_count=len(unique_keys),
            note=(
                '完整 Jira 已作为命名 search context 加载到当前 Runtime，不进入 history。'
                '同一轮多次 rehydrate 不会互相覆盖。'
            ),
        ).model_dump(mode='json')

    @tool(args_schema=IssueDetailsInput)
    def get_issue_details(
        issue_key: str,
        runtime: ToolRuntime[AppContext],
        include_comments: bool = False,
    ) -> dict[str, Any]:
        """Load one Jira issue into temporary supplemental Runtime context."""
        try:
            detail = repository.compact_issue(
                issue_key,
                include_comments=include_comments,
            )
        except KeyError:
            return {'error': f'不存在 Jira issue_key: {issue_key}'}

        runtime.context.workspace.supplemental_contexts.append(
            SupplementalContextPayload(
                kind='issue_detail',
                label=issue_key,
                context_text=build_supplemental_context(
                    'issue_detail',
                    detail,
                    settings,
                ),
            )
        )
        return ContextReceipt(
            loaded=True,
            kind='issue_detail',
            issue_key=issue_key,
            note='完整 Jira 详情已放入当前临时 Supplemental Context；正文未写入 history。',
        ).model_dump(mode='json')

    @tool(args_schema=SearchManifestInput)
    def get_search_manifest(
        search_id: str,
        runtime: ToolRuntime[AppContext],
        offset: int = 0,
        limit: int = 20,
    ) -> dict[str, Any]:
        """NOT A SEARCH/FILTER TOOL. Browse issueKey/summary/rank metadata only.

        Never use this manifest page to infer that a site/device/semantic condition is
        absent from the full search, and never use it for root-cause analysis or full
        statistics. It is only a compact navigation/index view.
        """
        record = knowledge_store.load_search(runtime.context.thread_id, search_id)
        if record is None:
            return {'error': f'当前 thread 中不存在 search_id: {search_id}'}

        safe_limit = min(limit, 30)
        rows = record.candidates[offset : offset + safe_limit]
        compact = {
            'searchId': search_id,
            'query': record.user_query,
            'offset': offset,
            'limit': safe_limit,
            'total': len(record.candidates),
            'dataScope': 'candidate_metadata_only',
            'semanticEvidenceAvailable': False,
            'items': [
                {
                    'issueKey': row.issue_key,
                    'rank': row.rank,
                    'summary': row.summary,
                }
                for row in rows
            ],
        }
        runtime.context.workspace.supplemental_contexts.append(
            SupplementalContextPayload(
                kind='manifest',
                label=search_id,
                context_text=build_supplemental_context('manifest', compact, settings),
            )
        )
        return ContextReceipt(
            loaded=True,
            kind='manifest',
            search_id=search_id,
            returned_count=len(rows),
            total=len(record.candidates),
            note='仅加载紧凑目录；不能作为业务过滤或完整语义证据。',
        ).model_dump(mode='json')

    @tool(args_schema=SearchMemoryInput)
    def get_search_memory(
        search_id: str,
        runtime: ToolRuntime[AppContext],
    ) -> dict[str, Any]:
        """Read low-authority analytical memory associated with a historical search."""
        memory = knowledge_store.get_memory(runtime.context.thread_id, search_id)
        if memory is None:
            return {'found': False, 'searchId': search_id}
        return {
            'found': True,
            'searchId': search_id,
            'memoryType': 'historical_model_analysis',
            'memory': memory.model_dump(mode='json'),
        }

    @tool(args_schema=SearchHistoryInput)
    def find_search_history(
        runtime: ToolRuntime[AppContext],
        query_hint: str = '',
        order: str = 'recent',
        limit: int = 20,
    ) -> dict[str, Any]:
        """Locate historical search IDs using compact deterministic/history metadata."""
        return {
            'items': knowledge_store.find_search_history(
                runtime.context.thread_id,
                query_hint=query_hint,
                order=order,
                limit=limit,
            )
        }

    @tool
    def get_recent_search_memories(
        runtime: ToolRuntime[AppContext],
    ) -> dict[str, Any]:
        """Return recent low-authority analytical Jira search memories."""
        rows = knowledge_store.recent_memories(
            runtime.context.thread_id,
            settings.recent_query_memories,
        )
        return {
            'items': [
                {
                    'searchId': search_id,
                    'memoryType': 'historical_model_analysis',
                    **memory.model_dump(mode='json'),
                }
                for search_id, memory in rows
            ]
        }

    return [
        search_jira,
        verify_search_results,
        rehydrate_search_context,
        get_issue_details,
        get_search_manifest,
        get_search_memory,
        find_search_history,
        get_recent_search_memories,
    ]
