from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

import jieba
from langchain_core.documents import Document
from langchain_core.vectorstores import InMemoryVectorStore
from rank_bm25 import BM25Okapi

from .config import Settings
from .repository import JiraRepository
from .schemas import RetrievalStats
from .scoring import ChannelHit, fuse_weighted


logger = logging.getLogger(__name__)


class RetrievalResult:
    """Ranked documents plus retrieval statistics."""

    def __init__(
        self,
        ranked_documents: list[Document],
        stats: RetrievalStats,
    ) -> None:
        self.ranked_documents = ranked_documents
        self.stats = stats


def _tokenize(text: str) -> list[str]:
    normalized = text.casefold().strip()
    if not normalized:
        return []

    tokens: list[str] = []
    for token in jieba.lcut(normalized, cut_all=False):
        token = token.strip()
        if not token:
            continue
        if re.fullmatch(r"[^\w\u4e00-\u9fff.-]+", token):
            continue
        tokens.append(token)
    return tokens


class HybridRetrievalService:
    """Run BM25 and dense retrieval with the exact same semantic query."""

    def __init__(
        self,
        settings: Settings,
        repository: JiraRepository,
        embeddings: Any,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.embeddings = embeddings
        self.vector_store = self._load_or_build_vector_store()

    def _dataset_signature(self) -> str:
        stat = self.repository.path.stat()
        raw = (
            f"{self.repository.path}|{stat.st_size}|{stat.st_mtime_ns}|"
            f"embedding_base_url={self.settings.openai_base_url}|"
            f"embedding_model={self.settings.embedding_model_name}|"
            f"query_instruction={self.settings.embedding_query_instruction.strip()}|"
            f"max_chars={self.settings.embedding_max_chars}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    def _index_paths(self) -> tuple[Path, Path]:
        signature = self._dataset_signature()
        return (
            self.settings.vector_index_dir / f"jira-{signature}.json",
            self.settings.vector_index_dir / f"jira-{signature}.meta.json",
        )

    def _vector_documents(self) -> list[Document]:
        """Create bounded copies for dense indexing without altering source data."""
        limit = self.settings.embedding_max_chars
        documents: list[Document] = []
        for source in self.repository.documents:
            document = source.model_copy(deep=True)
            if len(document.page_content) > limit:
                document.page_content = document.page_content[:limit]
                document.metadata["vectorTextTruncated"] = True
            documents.append(document)
        return documents

    def _load_or_build_vector_store(self) -> InMemoryVectorStore:
        index_path, meta_path = self._index_paths()

        if index_path.exists() and meta_path.exists():
            try:
                store = InMemoryVectorStore.load(
                    str(index_path),
                    embedding=self.embeddings,
                )
                logger.info("Loaded Jira vector index %s", index_path)
                return store
            except Exception:
                logger.exception("Failed to load Jira vector index %s; rebuilding", index_path)

        vector_documents = self._vector_documents()
        truncated = sum(
            bool(document.metadata.get("vectorTextTruncated"))
            for document in vector_documents
        )
        logger.info(
            "Building Jira vector index for %d documents (%d truncated to %d chars)",
            len(vector_documents), truncated, self.settings.embedding_max_chars,
        )
        store = InMemoryVectorStore(self.embeddings)
        store.add_documents(vector_documents)
        store.dump(str(index_path))

        meta_path.write_text(
            json.dumps(
                {
                    "signature": self._dataset_signature(),
                    "documents": len(self.repository.documents),
                    "embeddingMaxChars": self.settings.embedding_max_chars,
                    "truncatedDocuments": truncated,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        logger.info("Built Jira vector index %s", index_path)
        return store

    def _bm25_search(
        self,
        query: str,
        candidates: list[Document],
    ) -> tuple[list[ChannelHit], int]:
        if not query.strip() or not candidates:
            return [], 0

        query_tokens = _tokenize(query)
        if not query_tokens:
            return [], 0

        corpus_tokens = [_tokenize(doc.page_content) for doc in candidates]
        bm25 = BM25Okapi(corpus_tokens)
        scores = bm25.get_scores(query_tokens)

        eligible = [
            (float(score), index)
            for index, score in enumerate(scores)
            if float(score) > self.settings.bm25_score_threshold
        ]
        eligible.sort(key=lambda item: (-item[0], item[1]))
        returned = eligible[: min(self.settings.bm25_top_k, len(eligible))]

        hits = [
            ChannelHit(
                document_id=str(
                    candidates[index].metadata.get(
                        "documentId",
                        candidates[index].id or "",
                    )
                ),
                raw_score=score,
                rank=rank,
            )
            for rank, (score, index) in enumerate(returned, start=1)
        ]
        return hits, len(eligible)

    def _dense_search(
        self,
        query: str,
        candidates: list[Document],
    ) -> tuple[list[ChannelHit], int]:
        if not query.strip() or not candidates:
            return [], 0

        allowed = {
            str(doc.metadata.get("documentId", doc.id or ""))
            for doc in candidates
        }

        def allowed_filter(doc: Document) -> bool:
            document_id = str(doc.metadata.get("documentId", doc.id or ""))
            return document_id in allowed

        scored = self.vector_store.similarity_search_with_score(
            query,
            k=len(candidates),
            filter=allowed_filter,
        )
        eligible = [
            (doc, float(score))
            for doc, score in scored
            if float(score) > self.settings.vector_score_threshold
        ]
        eligible.sort(key=lambda item: -item[1])
        returned = eligible[: min(self.settings.vector_top_k, len(eligible))]

        hits = [
            ChannelHit(
                document_id=str(doc.metadata.get("documentId", doc.id or "")),
                raw_score=score,
                rank=rank,
            )
            for rank, (doc, score) in enumerate(returned, start=1)
        ]
        return hits, len(eligible)

    @staticmethod
    def _source_order_documents(candidates: list[Document]) -> list[Document]:
        documents = [doc.model_copy(deep=True) for doc in candidates]
        for rank, document in enumerate(documents, start=1):
            document.metadata["hybridRank"] = rank
            for key in (
                "bm25RawScore",
                "bm25NormalizedScore",
                "bm25Rank",
                "vectorRawScore",
                "vectorNormalizedScore",
                "vectorRank",
                "weightedScore",
                "rrfScore",
                "strictLabel",
                "strictScore",
            ):
                document.metadata.pop(key, None)
        return documents

    def rank(
        self,
        query: str,
        candidates: list[Document],
    ) -> RetrievalResult:
        """Rank candidates using the same Planner semantic query in both channels."""
        query = " ".join(query.split())
        if not candidates or not query:
            documents = self._source_order_documents(candidates)
            stats = RetrievalStats(
                structured_candidate_count=len(candidates),
                retrieval_applied=False,
                retrieval_skip_reason="empty_semantic_query",
                query=query,
                bm25_applied=False,
                bm25_threshold=self.settings.bm25_score_threshold,
                bm25_passed_count=None,
                bm25_returned_count=None,
                vector_applied=False,
                vector_threshold=self.settings.vector_score_threshold,
                vector_passed_count=None,
                vector_returned_count=None,
                union_count=len(documents),
                bm25_weight=self.settings.bm25_weight,
                vector_weight=self.settings.vector_weight,
            )
            return RetrievalResult(documents, stats)

        by_id = {
            str(doc.metadata.get("documentId", doc.id or "")): doc
            for doc in candidates
        }
        bm25_hits, bm25_passed = self._bm25_search(query, candidates)
        vector_hits, vector_passed = self._dense_search(query, candidates)

        fused = fuse_weighted(
            bm25_hits,
            vector_hits,
            bm25_weight=self.settings.bm25_weight,
            vector_weight=self.settings.vector_weight,
            rrf_k=self.settings.rrf_k,
        )

        ranked: list[Document] = []
        for rank, row in enumerate(fused, start=1):
            base = by_id.get(str(row["document_id"]))
            if base is None:
                continue

            document = base.model_copy(deep=True)
            document.metadata.update(
                {
                    "hybridRank": rank,
                    "bm25RawScore": row["bm25_raw"],
                    "bm25NormalizedScore": row["bm25_normalized"],
                    "bm25Rank": row["bm25_rank"],
                    "vectorRawScore": row["vector_raw"],
                    "vectorNormalizedScore": row["vector_normalized"],
                    "vectorRank": row["vector_rank"],
                    "weightedScore": row["weighted_score"],
                    "rrfScore": row["rrf_score"],
                }
            )
            ranked.append(document)

        stats = RetrievalStats(
            structured_candidate_count=len(candidates),
            retrieval_applied=True,
            retrieval_skip_reason=None,
            query=query,
            bm25_applied=True,
            bm25_threshold=self.settings.bm25_score_threshold,
            bm25_passed_count=bm25_passed,
            bm25_returned_count=len(bm25_hits),
            vector_applied=True,
            vector_threshold=self.settings.vector_score_threshold,
            vector_passed_count=vector_passed,
            vector_returned_count=len(vector_hits),
            union_count=len(ranked),
            bm25_weight=self.settings.bm25_weight,
            vector_weight=self.settings.vector_weight,
        )
        return RetrievalResult(ranked, stats)
