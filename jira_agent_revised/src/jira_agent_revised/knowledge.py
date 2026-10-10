from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel

from .config import Settings
from .prompts import MEMORY_PROMPT
from .schemas import (
    MemoryFinding,
    MemoryScope,
    QueryMemory,
    SearchRecord,
    SessionState,
)


def _safe_component(value: str, fallback: str = 'item') -> str:
    clean = re.sub(r'[^A-Za-z0-9._-]+', '_', value.strip())
    return clean[:120] or fallback


def _query_key(query: str) -> str:
    normalized = ' '.join(query.casefold().split())
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:16]


def _atomic_json_write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(payload, encoding='utf-8')
    os.replace(temporary, path)


class HierarchicalKnowledgeStore:
    """Persist compact search facts, session routing state, and analytical memory."""

    def __init__(self, root: Path, history_limit: int = 100) -> None:
        self.root = root
        self.history_limit = history_limit
        self._index_lock = threading.RLock()
        self.root.mkdir(parents=True, exist_ok=True)

    def _thread_dir(self, thread_id: str) -> Path:
        return self.root / 'threads' / _safe_component(thread_id, 'thread')

    def _search_dir(self, thread_id: str, query: str, search_id: str) -> Path:
        return (
            self._thread_dir(thread_id)
            / 'queries'
            / _query_key(query)
            / _safe_component(search_id, 'search')
        )

    def _index_path(self, thread_id: str) -> Path:
        return self._thread_dir(thread_id) / 'index.json'

    def _session_state_path(self, thread_id: str) -> Path:
        return self._thread_dir(thread_id) / 'session_state.json'

    def _read_index(self, thread_id: str) -> dict[str, Any]:
        path = self._index_path(thread_id)
        if not path.exists():
            return {'threadId': thread_id, 'searches': []}
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except Exception:
            return {'threadId': thread_id, 'searches': []}

    def _write_index(self, thread_id: str, index: dict[str, Any]) -> None:
        _atomic_json_write(
            self._index_path(thread_id),
            json.dumps(index, ensure_ascii=False, indent=2),
        )

    def save_search(self, record: SearchRecord) -> Path:
        """Persist one compact SearchRecord; existing search_id is updated in place."""
        search_dir = self._search_dir(record.thread_id, record.user_query, record.search_id)
        path = search_dir / 'search.json'
        _atomic_json_write(path, record.model_dump_json(indent=2))

        with self._index_lock:
            index = self._read_index(record.thread_id)
            existing = next(
                (
                    item
                    for item in index.get('searches', [])
                    if item.get('searchId') == record.search_id
                ),
                None,
            )
            row = {
                'searchId': record.search_id,
                'query': record.user_query,
                'queryKey': _query_key(record.user_query),
                'createdAt': record.created_at.isoformat(),
                'updatedAt': record.updated_at.isoformat(),
                'path': str(path.relative_to(self._thread_dir(record.thread_id))),
                'workingSetCount': record.stats.working_set_count,
                'selectedCount': record.stats.selected_count,
                'selectionSemantics': record.stats.selection_semantics,
                'verificationMethod': record.stats.verification_method,
                'verificationComplete': record.stats.verification_complete,
                'semanticConditionsVerified': record.stats.semantic_conditions_verified,
                'verificationMode': record.stats.verification_mode,
                'sourceSearchId': record.source_search_id,
                'scopeType': record.scope_type,
                'memoryReady': bool(existing and existing.get('memoryReady')),
            }
            if existing and existing.get('memoryPath'):
                row['memoryPath'] = existing['memoryPath']

            searches = [
                item
                for item in index.get('searches', [])
                if item.get('searchId') != record.search_id
            ]
            searches.append(row)
            index['searches'] = searches[-self.history_limit :]
            index['updatedAt'] = datetime.now(timezone.utc).isoformat()
            self._write_index(record.thread_id, index)
        return path

    def load_search(self, thread_id: str, search_id: str) -> SearchRecord | None:
        index = self._read_index(thread_id)
        for item in reversed(index.get('searches', [])):
            if item.get('searchId') != search_id:
                continue
            path = self._thread_dir(thread_id) / item['path']
            if not path.exists():
                return None
            return SearchRecord.model_validate_json(path.read_text(encoding='utf-8'))
        return None

    def save_session_state(self, thread_id: str, state: SessionState) -> Path:
        state.updated_at = datetime.now(timezone.utc)
        path = self._session_state_path(thread_id)
        _atomic_json_write(path, state.model_dump_json(indent=2))
        return path

    def load_session_state(self, thread_id: str) -> SessionState:
        path = self._session_state_path(thread_id)
        if not path.exists():
            return SessionState()
        try:
            return SessionState.model_validate_json(path.read_text(encoding='utf-8'))
        except Exception:
            return SessionState()

    def update_session_after_search(
        self,
        *,
        thread_id: str,
        state: SessionState,
        record: SearchRecord,
    ) -> SessionState:
        state.last_search_id = state.active_search_id
        state.active_search_id = record.search_id
        state.active_source_search_id = record.source_search_id
        state.active_query = record.user_query
        state.active_selection_semantics = record.stats.selection_semantics
        state.recent_search_ids = [
            item
            for item in [record.search_id, *state.recent_search_ids]
            if item
        ][:20]

        populated: list[tuple[str, str]] = []
        for name, value in record.plan.filters.model_dump().items():
            if isinstance(value, list) and len(value) == 1:
                populated.append((name, str(value[0])))
            elif value not in (None, '', [], {}):
                populated.append((name, str(value)))
        if len(populated) == 1 and not record.plan.semantic_query:
            state.last_filter_dimension = populated[0][0]
            state.last_filter_value = populated[0][1]
        elif record.plan.semantic_query:
            state.last_filter_dimension = None
            state.last_filter_value = None

        self.save_session_state(thread_id, state)
        return state

    def save_memory(
        self,
        *,
        thread_id: str,
        search_id: str,
        query: str,
        memory: QueryMemory,
    ) -> Path:
        path = self._search_dir(thread_id, query, search_id) / 'memory.json'
        _atomic_json_write(path, memory.model_dump_json(indent=2))

        with self._index_lock:
            index = self._read_index(thread_id)
            for item in index.get('searches', []):
                if item.get('searchId') != search_id:
                    continue
                item['memoryReady'] = True
                item['memoryPath'] = str(path.relative_to(self._thread_dir(thread_id)))
                break
            index['updatedAt'] = datetime.now(timezone.utc).isoformat()
            self._write_index(thread_id, index)
        return path

    def get_memory(self, thread_id: str, search_id: str) -> QueryMemory | None:
        index = self._read_index(thread_id)
        for item in reversed(index.get('searches', [])):
            if item.get('searchId') != search_id or not item.get('memoryPath'):
                continue
            path = self._thread_dir(thread_id) / item['memoryPath']
            if not path.exists():
                return None
            memory = QueryMemory.model_validate_json(path.read_text(encoding='utf-8'))
            if memory.scope is None:
                record = self.load_search(thread_id, search_id)
                if record is not None:
                    memory.scope = self._memory_scope(record)
            return memory
        return None

    @staticmethod
    def _memory_scope(record: SearchRecord) -> MemoryScope:
        return MemoryScope(
            search_id=record.search_id,
            source_search_id=record.source_search_id,
            scope_type=record.scope_type,
            working_set_count=record.stats.working_set_count,
            selection_semantics=record.stats.selection_semantics,
            verification_method=record.stats.verification_method,
            verification_complete=record.stats.verification_complete,
        )

    def recent_memories(
        self,
        thread_id: str,
        limit: int,
    ) -> list[tuple[str, QueryMemory]]:
        if limit <= 0:
            return []
        result: list[tuple[str, QueryMemory]] = []
        for item in reversed(self._read_index(thread_id).get('searches', [])):
            search_id = str(item.get('searchId', ''))
            memory = self.get_memory(thread_id, search_id)
            if memory is not None:
                result.append((search_id, memory))
            if len(result) >= limit:
                break
        return result

    def build_analytical_context(self, thread_id: str, limit: int) -> str:
        blocks: list[str] = []
        for search_id, memory in self.recent_memories(thread_id, limit):
            blocks.append(
                json.dumps(
                    {
                        'searchId': search_id,
                        'memoryType': 'historical_model_analysis',
                        **memory.model_dump(mode='json'),
                    },
                    ensure_ascii=False,
                )
            )
        return '\n'.join(blocks)

    def build_deterministic_context(self, thread_id: str, limit: int) -> str:
        """Render recent program-generated search facts for history routing."""
        items = list(reversed(self._read_index(thread_id).get('searches', [])))[:limit]
        rows = []
        for item in items:
            rows.append(
                {
                    key: item.get(key)
                    for key in (
                        'searchId',
                        'query',
                        'createdAt',
                        'updatedAt',
                        'workingSetCount',
                        'selectionSemantics',
                        'verificationMethod',
                        'verificationComplete',
                        'semanticConditionsVerified',
                        'sourceSearchId',
                        'scopeType',
                    )
                }
            )
        return '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows)

    def find_search_history(
        self,
        thread_id: str,
        *,
        query_hint: str = '',
        order: str = 'recent',
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        hint = ' '.join(query_hint.casefold().split())
        items = list(self._read_index(thread_id).get('searches', []))
        if order != 'oldest':
            items = list(reversed(items))

        result: list[dict[str, Any]] = []
        for item in items:
            if hint and hint not in str(item.get('query', '')).casefold():
                memory = self.get_memory(thread_id, str(item.get('searchId', '')))
                haystack = ''
                if memory is not None:
                    haystack = ' '.join(
                        [
                            memory.query_topic,
                            memory.concise_summary,
                            *memory.categories,
                            *[finding.claim for finding in memory.key_findings],
                        ]
                    ).casefold()
                if hint not in haystack:
                    continue

            result.append(
                {
                    key: item.get(key)
                    for key in (
                        'searchId',
                        'query',
                        'createdAt',
                        'workingSetCount',
                        'selectionSemantics',
                        'verificationMethod',
                        'verificationComplete',
                        'sourceSearchId',
                        'scopeType',
                        'memoryReady',
                    )
                }
            )
            if len(result) >= limit:
                break
        return result


class QueryMemoryCondenser:
    """Summarize one search as low-authority analytical memory, never raw Jira."""

    def __init__(self, settings: Settings, model: BaseChatModel) -> None:
        self.settings = settings
        structured = model.with_structured_output(
            QueryMemory,
            method=settings.structured_output_method,
            extra_body={'enable_thinking': False},
        )
        self.chain = MEMORY_PROMPT | structured

    def summarize(
        self,
        *,
        record: SearchRecord,
        final_answer: str,
        manifest: list[dict[str, Any]],
        limitations: list[str],
    ) -> QueryMemory:
        safe_answer = final_answer[: self.settings.memory_answer_max_chars]
        safe_manifest = manifest[: self.settings.memory_manifest_max_items]
        scope = HierarchicalKnowledgeStore._memory_scope(record)
        payload = {
            'selectedIssues': safe_manifest,
            'limitations': limitations,
            'manifestTruncated': len(manifest) > len(safe_manifest),
            'totalSelected': len(manifest),
        }

        try:
            memory: QueryMemory = self.chain.invoke(
                {
                    'query': record.user_query,
                    'scope_json': scope.model_dump_json(),
                    'final_answer': safe_answer,
                    'manifest_json': json.dumps(payload, ensure_ascii=False),
                }
            )
            memory.query = record.user_query
            memory.scope = scope
            for finding in memory.key_findings:
                if finding.evidence_type == 'program_fact':
                    continue
                finding.evidence_type = 'historical_model_analysis'
                finding.requires_rehydrate_for_verification = True
            return memory
        except Exception:
            keys = [
                str(item.get('issueKey', ''))
                for item in safe_manifest[:20]
                if item.get('issueKey')
            ]
            return QueryMemory(
                query=record.user_query,
                query_topic=record.user_query[:120],
                concise_summary=(
                    safe_answer[:4000]
                    or 'Memory summarizer failed; rehydrate this search to verify.'
                ),
                scope=scope,
                categories=[],
                key_findings=[
                    MemoryFinding(
                        claim=(
                            'Memory model failed; only deterministic scope and '
                            'representative keys were stored.'
                        ),
                        evidence_type='program_fact',
                        confidence='high',
                        representative_issue_keys=keys,
                        requires_rehydrate_for_verification=False,
                    )
                ],
                representative_issue_keys=keys,
                limitations=[*limitations, 'Memory model failed; deterministic fallback used.'],
                follow_up_hints=[],
            )
