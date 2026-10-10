from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from langchain_core.documents import Document
from langsmith import traceable

from .config import Settings
from .knowledge import HierarchicalKnowledgeStore
from .planner import QueryPlanner
from .repository import JiraRepository
from .retrieval import HybridRetrievalService
from .schemas import (
    CandidateRef,
    QueryPlan,
    SearchRecord,
    SearchStats,
    VerificationMode,
)
from .verifier import AdaptiveBoundaryEstimator, LLMVerifier


DebugEmitter = Callable[[str, dict[str, Any]], None]


@dataclass
class SearchExecution:
    """Result of one search pipeline execution."""

    record: SearchRecord
    selected_documents: list[Document]


@dataclass
class VerificationExecution:
    """Result of upgrading one existing working set with full LLM verification."""

    record: SearchRecord
    selected_documents: list[Document]
    verification_input_count: int
    relevant_count: int
    uncertain_count: int
    irrelevant_count: int


def _search_id() -> str:
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')
    return f"search-{stamp}-{uuid4().hex[:8]}"


def _candidate_ref(doc: Document, rank: int) -> CandidateRef:
    """Build the compact persisted representation of one selected document."""
    return CandidateRef(
        issue_key=str(doc.metadata.get('issueKey', '')),
        document_id=str(doc.metadata.get('documentId', doc.id or '')),
        rank=rank,
        summary=str(doc.metadata.get('summary', '')),
        bm25_raw_score=doc.metadata.get('bm25RawScore'),
        bm25_normalized_score=doc.metadata.get('bm25NormalizedScore'),
        bm25_rank=doc.metadata.get('bm25Rank'),
        vector_raw_score=doc.metadata.get('vectorRawScore'),
        vector_normalized_score=doc.metadata.get('vectorNormalizedScore'),
        vector_rank=doc.metadata.get('vectorRank'),
        weighted_score=float(doc.metadata.get('weightedScore', 0.0) or 0.0),
        rrf_score=float(doc.metadata.get('rrfScore', 0.0) or 0.0),
        strict_label=doc.metadata.get('strictLabel'),
        strict_score=doc.metadata.get('strictScore'),
        strict_evidence=str(doc.metadata.get('strictEvidence', '')),
        strict_reason=str(doc.metadata.get('strictReason', '')),############
    )


def _semantic_target(conditions: list[str]) -> str:
    clean = [item.strip() for item in conditions if item.strip()]
    if not clean:
        return ''
    if len(clean) == 1:
        return clean[0]
    bullets = '\n'.join(f'- {item}' for item in clean)
    return f'必须同时满足以下全部语义条件（AND）：\n{bullets}'


def _append_condition(existing: list[str], condition: str) -> list[str]:
    result = [item.strip() for item in existing if item.strip()]
    new_condition = condition.strip()
    if not new_condition:
        return result
    if new_condition.casefold() not in {item.casefold() for item in result}:
        result.append(new_condition)
    return result


class JiraSearchService:
    """Run Jira search and optional exact verification over persisted working sets."""

    def __init__(
        self,
        *,
        settings: Settings,
        repository: JiraRepository,
        planner: QueryPlanner,
        retrieval: HybridRetrievalService,
        verifier: LLMVerifier,
        boundary: AdaptiveBoundaryEstimator,
        store: HierarchicalKnowledgeStore,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.planner = planner
        self.retrieval = retrieval
        self.verifier = verifier
        self.boundary = boundary
        self.store = store

    def _source_documents(
        self,
        thread_id: str,
        source_search_id: str | None,
    ) -> tuple[list[Document], str, SearchRecord | None]:
        if not source_search_id:
            return (
                [doc.model_copy(deep=True) for doc in self.repository.documents],
                'full_jira_search',
                None,
            )

        parent = self.store.load_search(thread_id, source_search_id)
        if parent is None:
            raise KeyError(f'当前 thread 中不存在 source_search_id: {source_search_id}')
        return self.rehydrate_documents(parent), 'historical_subset', parent

    def _apply_deterministic_site_resolution(
        self,
        user_query: str,
        plan: QueryPlan,
    ) -> str | None:
        resolved = self.repository.resolve_site_filter_value(user_query)
        if not resolved:
            return None

        has_other_filters = any(
            bool(value)
            for name, value in plan.filters.model_dump().items()
            if name != 'testSite'
        )
        if has_other_filters:
            return None

        plan.filters.testSite = [resolved]
        plan.semantic_query = ''
        plan.explanation = (
            f'程序已将简单实体表达确定性解析为 testSite={resolved!r}；'
            '不再把该现场名作为语义检索条件。'
        )
        return resolved

    @traceable(name='jira.search_pipeline')
    def search(
        self,
        *,
        user_query: str,
        thread_id: str,
        verification_mode: VerificationMode,
        source_search_id: str | None = None,
        debug: DebugEmitter | None = None,
    ) -> SearchExecution:
        """Execute planning, deterministic filtering, hybrid retrieval, and adaptive selection."""
        emit = debug or (lambda _stage, _payload: None)
        source_documents, scope_type, parent = self._source_documents(
            thread_id,
            source_search_id,
        )
        emit(
            'query',
            {
                'userQuery': user_query,
                'verificationMode': verification_mode,
                'sourceSearchId': source_search_id,
                'scopeType': scope_type,
                'sourceIssueCount': len(source_documents),
            },
        )

        plan = self.planner.plan(user_query)
        site_resolution = self._apply_deterministic_site_resolution(user_query, plan)
        plan_payload = plan.model_dump(mode='json')
        plan_payload['deterministicSiteResolution'] = site_resolution
        emit('plan', plan_payload)

        structured = self.repository.filter_documents(
            plan.filters,
            source_documents=source_documents,
        )
        emit(
            'structured_filter',
            {
                'sourceIssueCount': len(source_documents),
                'candidateCount': len(structured),
                'filters': plan.filters.model_dump(mode='json'),
            },
        )

        inherited_conditions = parent.semantic_conditions if parent else []
        semantic_conditions = _append_condition(
            inherited_conditions,
            plan.semantic_query,
        )
        parent_verified = bool(parent and parent.stats.semantic_conditions_verified)
        parent_complete = bool(parent and parent.stats.verification_complete)

        retrieval = self.retrieval.rank(plan.semantic_query, structured)
        ranked = retrieval.ranked_documents
        retrieval_payload = retrieval.stats.model_dump(mode='json')
        retrieval_payload.update(
            {
                'semanticRetrievalApplied': retrieval.stats.retrieval_applied,
                'finalRanking': (
                    'weighted' if retrieval.stats.retrieval_applied else 'source-order'
                ),
                'searchMode': (
                    'discovery' if source_search_id is None else 'historical_refinement'
                ),
            }
        )
        emit('retrieval', retrieval_payload)

        selected: list[Document]
        estimated_boundary_rank: int | None = None
        guard_count = 0
        verifier_evaluations = 0
        relevant_count: int | None = None
        uncertain_count: int | None = None
        irrelevant_count: int | None = None

        if not plan.semantic_query:
            selected = [doc.model_copy(deep=True) for doc in ranked]
            semantics = 'structured_exact_filter'
            verification_method = 'structured_exact'
            if parent is None or not semantic_conditions:
                semantic_verified = True
                verification_complete = True
            else:
                semantic_verified = parent_verified
                verification_complete = parent_complete
            emit(
                'selection',
                {
                    'workingSetCount': len(selected),
                    'selectionSemantics': semantics,
                    'semanticConditions': semantic_conditions,
                    'semanticConditionsVerified': semantic_verified,
                    'verificationMethod': verification_method,
                    'verificationComplete': verification_complete,
                },
            )

        elif verification_mode == 'none':
            selected = [doc.model_copy(deep=True) for doc in ranked]
            semantics = 'unverified_working_set'
            verification_method = 'none'
            semantic_verified = False
            verification_complete = False
            emit(
                'selection',
                {
                    'workingSetCount': len(selected),
                    'selectionSemantics': semantics,
                    'semanticConditions': semantic_conditions,
                    'semanticConditionsVerified': False,
                    'verificationMethod': 'none',
                    'verificationComplete': False,
                },
            )

        elif verification_mode == 'strict':
            target = _semantic_target(semantic_conditions)
            judgements = self.verifier.judge_many(target, ranked)
            verifier_evaluations = len(ranked)
            selected = []
            counts = {'relevant': 0, 'uncertain': 0, 'irrelevant': 0}
            for doc, judgement in zip(ranked, judgements, strict=True):
                label = self.verifier.classify_label(judgement)
                counts[label] += 1
                if label != 'relevant':
                    continue
                copied = doc.model_copy(deep=True)
                copied.metadata.update(
                    {
                        'strictLabel': label,
                        'strictScore': judgement.score,
                        'strictEvidence': judgement.evidence,
                        'strictReason': judgement.reason,
                    }
                )
                selected.append(copied)
            relevant_count = counts['relevant']
            uncertain_count = counts['uncertain']
            irrelevant_count = counts['irrelevant']
            semantics = 'llm_verified_set'
            verification_method = 'llm_full_pass'
            semantic_verified = True
            verification_complete = True
            emit(
                'verification',
                {
                    'mode': 'strict',
                    'evaluatedCount': len(ranked),
                    'relevantCount': relevant_count,
                    'uncertainCount': uncertain_count,
                    'irrelevantCount': irrelevant_count,
                    'semanticTarget': target,
                },
            )

        else:
            target = _semantic_target(semantic_conditions)
            estimate = self.boundary.estimate(target, ranked)
            estimated_boundary_rank = estimate.estimated_boundary_rank
            guard_count = estimate.guard_count
            verifier_evaluations = estimate.verifier_issue_evaluations
            selected = [
                doc.model_copy(deep=True)
                for doc in ranked[: estimate.selected_upto_rank]
            ]
            semantics = 'adaptive_working_set'
            verification_method = 'adaptive_probe'
            semantic_verified = False
            verification_complete = False
            emit('boundary', estimate.model_dump(mode='json'))
            emit(
                'selection',
                {
                    'workingSetCount': len(selected),
                    'selectionSemantics': semantics,
                    'semanticConditions': semantic_conditions,
                    'semanticConditionsVerified': False,
                    'verificationMethod': verification_method,
                    'verificationComplete': False,
                    'estimatedBoundaryRank': estimated_boundary_rank,
                    'guardCount': guard_count,
                },
            )

            if verification_mode == 'adaptive_verified':
                # Verify exactly the boundary-selected working set. Do not rerun
                # retrieval or use all ranked hits as the verification input.
                review_input = selected
                judgements = self.verifier.judge_many(target, review_input)
                reviewed: list[Document] = []
                selected = []
                counts = {'relevant': 0, 'uncertain': 0, 'irrelevant': 0}
                for doc, judgement in zip(review_input, judgements, strict=True):
                    label = self.verifier.classify_label(judgement)
                    counts[label] += 1
                    copied = doc.model_copy(deep=True)
                    copied.metadata.update(
                        {
                            'strictLabel': label,
                            'strictScore': judgement.score,
                            'strictEvidence': judgement.evidence,
                            'strictReason': judgement.reason,
                        }
                    )
                    reviewed.append(copied)
                    if label == 'relevant':
                        selected.append(copied)
                relevant_count = counts['relevant']
                uncertain_count = counts['uncertain']
                irrelevant_count = counts['irrelevant']
                verifier_evaluations += len(review_input)
                semantics = 'llm_verified_set'
                verification_method = 'llm_full_pass'
                semantic_verified = True
                verification_complete = True
                emit(
                    'verification',
                    {
                        'mode': 'adaptive_verified',
                        'evaluatedCount': len(review_input),
                        'relevantCount': relevant_count,
                        'uncertainCount': uncertain_count,
                        'irrelevantCount': irrelevant_count,
                        'semanticTarget': target,
                    },
                )

        refs = [
            _candidate_ref(doc, int(doc.metadata.get('hybridRank', index)))
            for index, doc in enumerate(selected, start=1)
        ]
        stats = SearchStats(
            verification_mode=verification_mode,
            source_issue_count=len(source_documents),
            structured_candidate_count=len(structured),
            retrieval=retrieval.stats,
            ranked_count=len(ranked),
            working_set_count=len(selected),
            selected_count=len(selected),
            selection_semantics=semantics,
            verification_method=verification_method,
            verification_complete=verification_complete,
            semantic_conditions_verified=semantic_verified,
            verification_input_count=(
                len(review_input) if verification_mode == 'adaptive_verified' and plan.semantic_query
                else len(ranked) if verification_method == 'llm_full_pass'
                else None
            ),
            verified_relevant_count=relevant_count,
            verified_uncertain_count=uncertain_count,
            verified_irrelevant_count=irrelevant_count,
            estimated_boundary_rank=estimated_boundary_rank,
            guard_count=guard_count,
            verifier_issue_evaluations=verifier_evaluations,
        )
        now = datetime.now(timezone.utc)
        record = SearchRecord(
            search_id=_search_id(),
            thread_id=thread_id,
            user_query=user_query,
            source_search_id=source_search_id,
            scope_type=scope_type,
            plan=plan,
            semantic_conditions=semantic_conditions,
            stats=stats,
            candidates=refs,
            reviewed_candidates=(
                [
                    _candidate_ref(doc, int(doc.metadata.get('hybridRank', index)))
                    for index, doc in enumerate(reviewed, start=1)
                ]
                if verification_mode == 'adaptive_verified' and plan.semantic_query
                else []
            ),
            created_at=now,
            updated_at=now,
        )
        path = self.store.save_search(record)
        emit(
            'search_persist',
            {
                'searchId': record.search_id,
                'sourceSearchId': source_search_id,
                'scopeType': scope_type,
                'selectionSemantics': semantics,
                'semanticConditionsVerified': semantic_verified,
                'verificationMethod': verification_method,
                'verificationComplete': verification_complete,
                'path': str(path),
                'rawJiraPersisted': False,
            },
        )
        return SearchExecution(record=record, selected_documents=selected)

    @traceable(name='jira.verify_search_results')
    def verify_search(
        self,
        *,
        thread_id: str,
        search_id: str,
        debug: DebugEmitter | None = None,
    ) -> VerificationExecution:
        """Run full per-issue Judge verification over an existing working set in place."""
        emit = debug or (lambda _stage, _payload: None)
        record = self.store.load_search(thread_id, search_id)
        if record is None:
            raise KeyError(f'当前 thread 中不存在 search_id: {search_id}')

        documents = self.rehydrate_documents(record)
        if (
            record.stats.verification_method == 'llm_full_pass'
            and record.stats.verification_complete
            and record.stats.verified_relevant_count is not None
        ):
            return VerificationExecution(
                record=record,
                selected_documents=documents,
                verification_input_count=(
                    record.stats.verification_input_count or len(documents)
                ),
                relevant_count=record.stats.verified_relevant_count,
                uncertain_count=record.stats.verified_uncertain_count or 0,
                irrelevant_count=record.stats.verified_irrelevant_count or 0,
            )

        input_count = len(documents)
        target = _semantic_target(record.semantic_conditions)

        if not target:
            record.stats.selection_semantics = 'structured_exact_filter'
            record.stats.verification_method = 'structured_exact'
            record.stats.verification_complete = True
            record.stats.semantic_conditions_verified = True
            record.stats.verification_input_count = input_count
            record.stats.verified_relevant_count = input_count
            record.stats.verified_uncertain_count = 0
            record.stats.verified_irrelevant_count = 0
            record.updated_at = datetime.now(timezone.utc)
            self.store.save_search(record)
            return VerificationExecution(
                record=record,
                selected_documents=documents,
                verification_input_count=input_count,
                relevant_count=input_count,
                uncertain_count=0,
                irrelevant_count=0,
            )

        judgements = self.verifier.judge_many(target, documents)
        counts = {'relevant': 0, 'uncertain': 0, 'irrelevant': 0}
        selected: list[Document] = []
        for index, (doc, judgement) in enumerate(zip(documents, judgements, strict=True), start=1):
            label = self.verifier.classify_label(judgement)
            counts[label] += 1
            copied = doc.model_copy(deep=True)
            copied.metadata.update(
                {
                    'strictLabel': label,
                    'strictScore': judgement.score,
                    'strictEvidence': judgement.evidence,
                    'strictReason': judgement.reason,
                }
            )
            if label != 'relevant':
                continue
            selected.append(copied)

        record.candidates = [
            _candidate_ref(doc, int(doc.metadata.get('hybridRank', index)))
            for index, doc in enumerate(selected, start=1)
        ]
        record.stats.working_set_count = len(selected)
        record.stats.selected_count = len(selected)
        record.stats.selection_semantics = 'llm_verified_set'
        record.stats.verification_method = 'llm_full_pass'
        record.stats.verification_complete = True
        record.stats.semantic_conditions_verified = True
        record.stats.verification_input_count = input_count
        record.stats.verified_relevant_count = counts['relevant']
        record.stats.verified_uncertain_count = counts['uncertain']
        record.stats.verified_irrelevant_count = counts['irrelevant']
        record.stats.verifier_issue_evaluations += input_count
        record.updated_at = datetime.now(timezone.utc)
        path = self.store.save_search(record)

        emit(
            'verification',
            {
                'mode': 'explicit_full_pass',
                'searchId': search_id,
                'evaluatedCount': input_count,
                'relevantCount': counts['relevant'],
                'uncertainCount': counts['uncertain'],
                'irrelevantCount': counts['irrelevant'],
                'semanticTarget': target,
                'judgeBatchSize': self.settings.judge_batch_size,
                'judgeBatchCount': (
                    (input_count + self.settings.judge_batch_size - 1)
                    // self.settings.judge_batch_size
                ),
                'judgeMaxConcurrency': self.settings.judge_max_concurrency,
            },
        )
        emit(
            'search_update',
            {
                'searchId': search_id,
                'selectionSemantics': record.stats.selection_semantics,
                'verificationMethod': record.stats.verification_method,
                'verificationComplete': True,
                'retainedCount': len(selected),
                'path': str(path),
            },
        )
        return VerificationExecution(
            record=record,
            selected_documents=selected,
            verification_input_count=input_count,
            relevant_count=counts['relevant'],
            uncertain_count=counts['uncertain'],
            irrelevant_count=counts['irrelevant'],
        )

    def rehydrate_documents(self, record: SearchRecord) -> list[Document]:
        """Reconstruct current Jira documents for the exact persisted candidate keys."""
        documents: list[Document] = []
        for candidate in record.candidates:
            try:
                base = self.repository.document_for_key(candidate.issue_key)
            except KeyError:
                continue
            doc = base.model_copy(deep=True)
            doc.metadata.update(
                {
                    'hybridRank': candidate.rank,
                    'bm25RawScore': candidate.bm25_raw_score,
                    'bm25NormalizedScore': candidate.bm25_normalized_score,
                    'bm25Rank': candidate.bm25_rank,
                    'vectorRawScore': candidate.vector_raw_score,
                    'vectorNormalizedScore': candidate.vector_normalized_score,
                    'vectorRank': candidate.vector_rank,
                    'weightedScore': candidate.weighted_score,
                    'rrfScore': candidate.rrf_score,
                    'strictLabel': candidate.strict_label,
                    'strictScore': candidate.strict_score,
                }
            )
            documents.append(doc)
        return documents
