from __future__ import annotations

import json
from collections import Counter
from typing import Any

from langchain_core.documents import Document

from .config import Settings
from .repository import JiraRepository
from .schemas import SearchRecord


def _truncate(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = int(max_chars * 0.8)
    return text[:head] + '\n...[truncated]...'


def _value(value: Any, empty: str = '（空）') -> str:
    if value is None:
        return empty
    text = str(value).strip()
    return text or empty


def _site_label(repository: JiraRepository, document: Document) -> str:
    site = repository.normalized_site_for_document(document)
    if site.city and site.customer:
        return f"{site.city.removesuffix('市')}{site.customer}"
    return _value(site.customer or site.raw)


def build_aggregates(
    repository: JiraRepository,
    documents: list[Document],
) -> dict[str, Any]:
    """Compute deterministic counts for the currently loaded working set."""
    priority = Counter()
    status = Counter()
    device = Counter()
    issue_type = Counter()
    resolution = Counter()
    site = Counter()
    created_values: list[str] = []

    for document in documents:
        issue = repository.raw_issue_for_document(document)
        basic = issue.get('basicDetails') if isinstance(issue.get('basicDetails'), dict) else {}
        tracking = issue.get('timeTracking') if isinstance(issue.get('timeTracking'), dict) else {}
        priority[_value(basic.get('priority'))] += 1
        status[_value(basic.get('status'))] += 1
        device[_value(basic.get('deviceModel'))] += 1
        issue_type[_value(basic.get('issueType'))] += 1
        resolution[_value(basic.get('resolution'))] += 1
        site[_site_label(repository, document)] += 1
        created = str(tracking.get('created') or '').strip()
        if created:
            created_values.append(created)

    return {
        'recordCount': len(documents),
        'uniqueIssueCount': len(
            {
                str(doc.metadata.get('issueKey', ''))
                for doc in documents
                if str(doc.metadata.get('issueKey', ''))
            }
        ),
        'priorityCounts': dict(priority.most_common()),
        'statusCounts': dict(status.most_common()),
        'deviceModelCounts': dict(device.most_common()),
        'issueTypeCounts': dict(issue_type.most_common()),
        'resolutionCounts': dict(resolution.most_common()),
        'testSiteCounts': dict(site.most_common()),
        'createdRange': {
            'min': min(created_values) if created_values else None,
            'max': max(created_values) if created_values else None,
        },
    }


def build_ephemeral_search_context(
    *,
    repository: JiraRepository,
    documents: list[Document],
    record: SearchRecord,
    settings: Settings,
    source: str,
) -> str:
    """Build Runtime-only full Jira context plus deterministic aggregates."""
    rows: list[dict[str, Any]] = []
    for document in documents:
        rows.append(
            {
                'searchMetadata': {
                    'rank': document.metadata.get('hybridRank'),
                    'strictLabel': document.metadata.get('strictLabel'),
                    'strictScore': document.metadata.get('strictScore'),
                },
                'normalizedSite': repository.normalized_site_for_document(document).__dict__,
                'issue': repository.raw_issue_for_document(document),
            }
        )

    payload = {
        'searchId': record.search_id,
        'source': source,
        'sourceSearchId': record.source_search_id,
        'query': record.user_query,
        'semanticConditions': record.semantic_conditions,
        'workingSetCount': len(rows),
        'selectionSemantics': record.stats.selection_semantics,
        'verificationMethod': record.stats.verification_method,
        'verificationComplete': record.stats.verification_complete,
        'semanticConditionsVerified': record.stats.semantic_conditions_verified,
        'verificationInputCount': record.stats.verification_input_count,
        'verifiedRelevantCount': record.stats.verified_relevant_count,
        'verifiedUncertainCount': record.stats.verified_uncertain_count,
        'verifiedIrrelevantCount': record.stats.verified_irrelevant_count,
        'workingSetMeaning': (
            'This is an adaptive/unverified candidate working set; membership does not prove relevance.'
            if not record.stats.semantic_conditions_verified
            else 'This retained set has passed the recorded selection/verification strategy.'
        ),
        'aggregates': build_aggregates(repository, documents),
        'issues': rows,
    }
    return _truncate(
        json.dumps(payload, ensure_ascii=False, default=str),
        settings.current_issue_max_chars,
    )


def build_supplemental_context(
    kind: str,
    payload: dict[str, Any],
    settings: Settings,
) -> str:
    return _truncate(
        json.dumps(
            {'kind': kind, **payload},
            ensure_ascii=False,
            default=str,
        ),
        settings.supplemental_context_max_chars,
    )
