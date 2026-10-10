from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

VerificationMode = Literal['adaptive', 'adaptive_verified', 'strict', 'none']
JudgementLabel = Literal['relevant', 'irrelevant', 'uncertain']
SearchScopeType = Literal['full_jira_search', 'historical_subset']
SelectionSemantics = Literal[
    'adaptive_working_set',
    'unverified_working_set',
    'structured_exact_filter',
    'llm_verified_set',
]
VerificationMethod = Literal['none', 'adaptive_probe', 'llm_full_pass', 'structured_exact']
EvidenceType = Literal[
    'program_fact',
    'full_issue_context',
    'compact_manifest',
    'historical_model_analysis',
]
DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"

class StructuredFilters(BaseModel):
    issueKey: list[str] = Field(default_factory=list)
    issueType: list[str] = Field(default_factory=list)
    status: list[str] = Field(default_factory=list)
    priority: list[str] = Field(default_factory=list)
    resolution: list[str] = Field(default_factory=list)
    products: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    fixVersions: list[str] = Field(default_factory=list)
    testSite: list[str] = Field(default_factory=list)
    deviceModel: list[str] = Field(default_factory=list)
    assignee: list[str] = Field(default_factory=list)
    reporter: list[str] = Field(default_factory=list)
    creator: list[str] = Field(default_factory=list)
    createdFrom: str | None = Field(
        default=None,
        pattern=DATE_PATTERN,
        description=(
            "Jira 创建时间下界。只能使用绝对日期 YYYY-MM-DD，"
            "例如 2026-05-18。禁止 now-3M、today、三个月前等相对表达。"
        ),
    )
    createdTo: str | None = Field(
        default=None,
        pattern=DATE_PATTERN,
        description=(
            "Jira 创建时间上界。只能使用绝对日期 YYYY-MM-DD，"
            "例如 2026-08-18。"
        ),
    )
    updatedFrom: str | None = Field(
        default=None,
        pattern=DATE_PATTERN,
        description="Jira 更新时间下界，只允许 YYYY-MM-DD。",
    )
    updatedTo: str | None = Field(
        default=None,
        pattern=DATE_PATTERN,
        description="Jira 更新时间上界，只允许 YYYY-MM-DD。",
    )
    lastViewedFrom: str | None = Field(
        default=None,
        pattern=DATE_PATTERN,
        description="Jira 最后查看时间下界，只允许 YYYY-MM-DD。",
    )
    lastViewedTo: str | None = Field(
        default=None,
        pattern=DATE_PATTERN,
        description="Jira 最后查看时间上界，只允许 YYYY-MM-DD。",
    )
    comments: str | None = None
    model_config = ConfigDict(extra='forbid')


class QueryPlan(BaseModel):
    semantic_query: str = ''
    filters: StructuredFilters = Field(default_factory=StructuredFilters)
    explanation: str = ''
    model_config = ConfigDict(extra='forbid')


class DocumentJudgement(BaseModel):
    issue_key: str
    label: JudgementLabel
    score: int = Field(ge=0, le=100)
    evidence: str = ''
    reason: str = ''

class BatchJudgement(BaseModel):
    judgements: list[DocumentJudgement]


class BoundaryProbe(BaseModel):
    step: int
    midpoint_rank: int
    start_rank: int
    end_rank: int
    relevant_count: int
    uncertain_count: int
    irrelevant_count: int
    region_considered_relevant: bool


class BoundaryEstimate(BaseModel):
    estimated_boundary_rank: int = 0
    guard_count: int = 0
    selected_upto_rank: int = 0
    verifier_issue_evaluations: int = 0
    probes: list[BoundaryProbe] = Field(default_factory=list)
    reason: str = ''


class RetrievalStats(BaseModel):
    structured_candidate_count: int = 0
    retrieval_applied: bool = False
    retrieval_skip_reason: str | None = None
    query: str = ''

    @model_validator(mode='before')
    @classmethod
    def _upgrade_legacy_query_fields(cls, value):
        if isinstance(value, dict) and not value.get('query'):
            legacy_query = value.get('raw_query') or value.get('dense_query')
            if legacy_query:
                value = dict(value)
                value['query'] = legacy_query
        return value
    bm25_applied: bool = False
    bm25_threshold: float = 0.0
    bm25_passed_count: int | None = None
    bm25_returned_count: int | None = None
    vector_applied: bool = False
    vector_threshold: float = 0.0
    vector_passed_count: int | None = None
    vector_returned_count: int | None = None
    union_count: int = 0
    bm25_weight: float = 0.4
    vector_weight: float = 0.6
    fusion_method: Literal['weighted'] = 'weighted'


class CandidateRef(BaseModel):
    issue_key: str
    document_id: str
    rank: int
    summary: str = ''
    bm25_raw_score: float | None = None
    bm25_normalized_score: float | None = None
    bm25_rank: int | None = None
    vector_raw_score: float | None = None
    vector_normalized_score: float | None = None
    vector_rank: int | None = None
    weighted_score: float = 0.0
    rrf_score: float = 0.0
    strict_label: JudgementLabel | None = None
    strict_score: int | None = None
    strict_evidence: str = ''
    strict_reason: str = ''###########################临时调试


class SearchStats(BaseModel):
    verification_mode: VerificationMode = 'adaptive'
    source_issue_count: int = 0
    structured_candidate_count: int = 0
    retrieval: RetrievalStats = Field(default_factory=RetrievalStats)
    ranked_count: int = 0
    working_set_count: int = 0
    selected_count: int = 0
    selection_semantics: SelectionSemantics = 'unverified_working_set'
    verification_method: VerificationMethod = 'none'
    verification_complete: bool = False
    semantic_conditions_verified: bool = False
    verification_input_count: int | None = None
    verified_relevant_count: int | None = None
    verified_uncertain_count: int | None = None
    verified_irrelevant_count: int | None = None
    estimated_boundary_rank: int | None = None
    guard_count: int = 0
    verifier_issue_evaluations: int = 0


class SearchRecord(BaseModel):
    search_id: str
    thread_id: str
    user_query: str
    source_search_id: str | None = None
    scope_type: SearchScopeType = 'full_jira_search'
    plan: QueryPlan
    semantic_conditions: list[str] = Field(default_factory=list)
    stats: SearchStats
    candidates: list[CandidateRef]
    # All boundary-selected candidates, including uncertain/irrelevant, for audit.
    # ``candidates`` remains the relevant-only result set consumed by the Agent.
    reviewed_candidates: list[CandidateRef] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class MemoryScope(BaseModel):
    search_id: str
    source_search_id: str | None = None
    scope_type: SearchScopeType
    working_set_count: int | None = None
    selection_semantics: SelectionSemantics | None = None
    verification_method: VerificationMethod | None = None
    verification_complete: bool = False


class MemoryFinding(BaseModel):
    claim: str
    evidence_type: EvidenceType = 'historical_model_analysis'
    confidence: Literal['high', 'medium', 'low'] = 'medium'
    representative_issue_keys: list[str] = Field(default_factory=list)
    requires_rehydrate_for_verification: bool = True


class QueryMemory(BaseModel):
    query: str
    query_topic: str = Field(max_length=300)
    concise_summary: str = Field(max_length=5000)
    scope: MemoryScope | None = None
    categories: list[str] = Field(default_factory=list)
    key_findings: list[MemoryFinding] = Field(default_factory=list)
    representative_issue_keys: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    follow_up_hints: list[str] = Field(default_factory=list)

    @field_validator('key_findings', mode='before')
    @classmethod
    def _upgrade_legacy_findings(cls, value):
        if value is None:
            return []
        upgraded = []
        for item in value:
            if isinstance(item, str):
                upgraded.append(
                    {
                        'claim': item,
                        'evidence_type': 'historical_model_analysis',
                        'confidence': 'medium',
                        'representative_issue_keys': [],
                        'requires_rehydrate_for_verification': True,
                    }
                )
            else:
                upgraded.append(item)
        return upgraded


class SessionState(BaseModel):
    active_search_id: str | None = None
    active_source_search_id: str | None = None
    active_query: str | None = None
    active_selection_semantics: SelectionSemantics | None = None
    last_search_id: str | None = None
    last_filter_dimension: str | None = None
    last_filter_value: str | None = None
    recent_search_ids: list[str] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class CurrentSearchPayload:
    search_id: str
    user_query: str
    verification_mode: VerificationMode
    context_text: str
    working_set_count: int
    selection_semantics: SelectionSemantics
    verification_method: VerificationMethod
    verification_complete: bool
    semantic_conditions_verified: bool
    source: Literal['new_search', 'scoped_search', 'rehydrated', 'verified'] = 'new_search'
    source_search_id: str | None = None
    issue_keys: list[str] = field(default_factory=list)


@dataclass
class SupplementalContextPayload:
    kind: Literal['manifest', 'issue_detail']
    context_text: str
    label: str = ''


@dataclass
class RuntimeWorkspace:
    current_search: CurrentSearchPayload | None = None
    loaded_searches: dict[str, CurrentSearchPayload] = field(default_factory=dict)
    supplemental_contexts: list[SupplementalContextPayload] = field(default_factory=list)
    searches_used_this_turn: list[str] = field(default_factory=list)
    result_search_ids_this_turn: list[str] = field(default_factory=list)
    memory_dirty_search_ids: list[str] = field(default_factory=list)


@dataclass
class AppContext:
    thread_id: str
    verification_mode: VerificationMode
    debug: bool = False
    deterministic_memory_text: str = ''
    analytical_memory_text: str = ''
    session_state: SessionState = field(default_factory=SessionState)
    workspace: RuntimeWorkspace = field(default_factory=RuntimeWorkspace)


class SearchToolInput(BaseModel):
    user_query: str = Field(
        description=(
            '当前 Jira 检索条件。尽量忠实保留用户原始业务表达，不要主动把漏报/漏检/未检出改写成 '
            'MISS，也不要为了同义词召回把用户条件改成关键词堆叠。'
        )
    )
    source_search_id: str | None = Field(
        default=None,
        description=(
            '若本次是在某次历史搜索结果集合内部继续过滤/缩小范围，传该 search_id；'
            '为空表示从全部 Jira 搜索。'
        ),
    )


class VerifySearchInput(BaseModel):
    search_id: str = Field(
        description=(
            '需要逐条精确语义验证的历史 search_id。该工具不创建新的业务检索条件，'
            '只对已有工作集做 LLM Judge 全量分类。'
        )
    )


class IssueDetailsInput(BaseModel):
    issue_key: str
    include_comments: bool = False


class SearchManifestInput(BaseModel):
    search_id: str
    offset: int = 0
    limit: int = Field(default=20, ge=1, le=30)


class SearchMemoryInput(BaseModel):
    search_id: str


class RehydrateSearchInput(BaseModel):
    search_id: str


class SearchHistoryInput(BaseModel):
    query_hint: str = ''
    order: Literal['recent', 'oldest'] = 'recent'
    limit: int = Field(default=20, ge=1, le=100)


class SearchToolReceipt(BaseModel):
    search_id: str
    source_search_id: str | None = None
    scope_type: SearchScopeType
    verification_mode: VerificationMode
    working_set_count: int
    selection_semantics: SelectionSemantics
    semantic_conditions_verified: bool
    verification_method: VerificationMethod
    verification_complete: bool
    bm25_applied: bool
    vector_applied: bool
    bm25_count: int | None = None
    vector_count: int | None = None
    union_count: int
    estimated_boundary_rank: int | None = None
    guard_count: int = 0
    note: str


class VerifySearchReceipt(BaseModel):
    search_id: str
    verification_input_count: int
    verified_relevant_count: int
    verified_uncertain_count: int
    verified_irrelevant_count: int
    retained_count: int
    verification_method: VerificationMethod = 'llm_full_pass'
    verification_complete: bool = True
    note: str


class RehydrateReceipt(BaseModel):
    search_id: str
    loaded_count: int
    original_query: str
    selection_semantics: SelectionSemantics
    verification_method: VerificationMethod
    verification_complete: bool
    loaded_search_contexts: int
    combined_loaded_issue_count: int
    unique_loaded_issue_count: int
    note: str


class ContextReceipt(BaseModel):
    loaded: bool
    kind: Literal['manifest', 'issue_detail']
    search_id: str | None = None
    issue_key: str | None = None
    returned_count: int | None = None
    total: int | None = None
    note: str
