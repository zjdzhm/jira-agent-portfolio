from __future__ import annotations

import json
import math
from typing import Iterable

from langchain_core.documents import Document
from langchain_core.language_models.chat_models import BaseChatModel

from .config import Settings
from .prompts import JUDGE_PROMPT
from .schemas import (
    BatchJudgement,
    BoundaryEstimate,
    BoundaryProbe,
    DocumentJudgement,
    JudgementLabel,
)


def _truncate_middle(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text

    head = int(max_chars * 0.72)
    tail = max_chars - head
    return text[:head] + "\n...[truncated]...\n" + text[-tail:]


class LLMVerifier:
    """Judge semantic relevance without allowing model-format failures to crash search."""

    def __init__(self, settings: Settings, model: BaseChatModel) -> None:
        self.settings = settings
        structured = model.with_structured_output(
            BatchJudgement,
            method=settings.structured_output_method,
            extra_body={"enable_thinking": False},
        )
        self.chain = JUDGE_PROMPT | structured

    def _payload(
        self,
        documents: Iterable[Document],
    ) -> list[dict[str, str]]:
        return [
            {
                "issue_key": str(doc.metadata.get("issueKey", "")),
                "summary": str(doc.metadata.get("summary", "")),
                "text": _truncate_middle(
                    doc.page_content,
                    self.settings.judge_max_chars_per_issue,
                ),
            }
            for doc in documents
        ]

    @staticmethod
    def _uncertain(
        documents: list[Document],
        reason: str,
    ) -> list[DocumentJudgement]:
        return [
            DocumentJudgement(
                issue_key=str(doc.metadata.get("issueKey", "")),
                label="uncertain",
                score=50,
                evidence="",
                reason=reason,
            )
            for doc in documents
        ]

    @staticmethod
    def _coerce_batch(value: object) -> BatchJudgement | None:
        if isinstance(value, BatchJudgement):
            return value
        if isinstance(value, dict):
            try:
                return BatchJudgement.model_validate(value)
            except Exception:
                return None
        return None

    @staticmethod
    def _align(
        documents: list[Document],
        judgements: list[DocumentJudgement],
    ) -> list[DocumentJudgement]:
        by_key = {item.issue_key: item for item in judgements}
        aligned: list[DocumentJudgement] = []

        for document in documents:
            issue_key = str(document.metadata.get("issueKey", ""))
            aligned.append(
                by_key.get(
                    issue_key,
                    DocumentJudgement(
                        issue_key=issue_key,
                        label="uncertain",
                        score=50,
                        evidence="",
                        reason="Model omitted this issue; retained as uncertain.",
                    ),
                )
            )
        return aligned

    def _invoke_with_retry(
        self,
        *,
        query: str,
        documents: list[Document],
    ) -> BatchJudgement | None:
        payload = {
            "query": query,
            "documents_json": json.dumps(
                self._payload(documents),
                ensure_ascii=False,
            ),
        }
        attempts = max(1, self.settings.model_max_retries + 1)
        for _ in range(attempts):
            try:
                parsed = self._coerce_batch(self.chain.invoke(payload))
            except Exception:
                parsed = None
            if parsed is not None:
                return parsed
        return None

    def judge(
        self,
        query: str,
        documents: list[Document],
    ) -> list[DocumentJudgement]:
        if not documents:
            return []

        raw = self._invoke_with_retry(query=query, documents=documents)
        if raw is None:
            return self._uncertain(
                documents,
                "Judge returned no valid structured output after retries; fail-open as uncertain.",
            )
        return self._align(documents, raw.judgements)

    def judge_many(
        self,
        query: str,
        documents: list[Document],
    ) -> list[DocumentJudgement]:
        if not documents:
            return []

        batches = [
            documents[index : index + self.settings.judge_batch_size]
            for index in range(0, len(documents), self.settings.judge_batch_size)
        ]
        inputs = [
            {
                "query": query,
                "documents_json": json.dumps(
                    self._payload(batch),
                    ensure_ascii=False,
                ),
            }
            for batch in batches
        ]

        try:
            outputs = self.chain.batch(
                inputs,
                config={"max_concurrency": self.settings.judge_max_concurrency},
            )
        except Exception:
            outputs = [None] * len(batches)

        merged: list[DocumentJudgement] = []
        for batch, output in zip(batches, outputs, strict=True):
            parsed = self._coerce_batch(output)
            if parsed is None:
                parsed = self._invoke_with_retry(query=query, documents=batch)
            if parsed is None:
                merged.extend(
                    self._uncertain(
                        batch,
                        "Judge batch returned no valid structured output after retries; "
                        "fail-open as uncertain.",
                    )
                )
                continue
            merged.extend(self._align(batch, parsed.judgements))
        return merged

    def classify_label(self, item: DocumentJudgement) -> JudgementLabel:
        if (
            item.label == "relevant"
            and item.score >= self.settings.judge_relevant_score
        ):
            return "relevant"
        if (
            item.label == "irrelevant"
            and item.score <= self.settings.judge_irrelevant_score
        ):
            return "irrelevant"
        return "uncertain"


class AdaptiveBoundaryEstimator:
    """Estimate an approximate relevance boundary using midpoint windows."""

    def __init__(
        self,
        settings: Settings,
        verifier: LLMVerifier,
    ) -> None:
        self.settings = settings
        self.verifier = verifier

    def estimate(
        self,
        query: str,
        ranked: list[Document],
    ) -> BoundaryEstimate:
        count = len(ranked)
        if count == 0:
            return BoundaryEstimate(reason="No ranked candidates.")

        if count <= self.settings.boundary_small_corpus:
            return BoundaryEstimate(
                estimated_boundary_rank=count,
                guard_count=0,
                selected_upto_rank=count,
                verifier_issue_evaluations=0,
                reason=(
                    "Candidate set is below BOUNDARY_SMALL_CORPUS; selected all "
                    "for final agent analysis."
                ),
            )

        window_size = min(self.settings.boundary_window_size, count)
        half_window = window_size // 2
        low = 0
        high = count
        probes: list[BoundaryProbe] = []
        evaluations = 0

        for step in range(1, self.settings.boundary_max_steps + 1):
            if high - low <= max(1, window_size):
                break

            midpoint = (low + high) // 2
            start = max(0, midpoint - half_window)
            end = min(count, start + window_size)
            start = max(0, end - window_size)
            window = ranked[start:end]

            judged = self.verifier.judge(query, window)
            evaluations += len(window)
            labels = [self.verifier.classify_label(item) for item in judged]
            relevant = labels.count("relevant")
            uncertain = labels.count("uncertain")
            irrelevant = labels.count("irrelevant")
            region_relevant = (
                relevant + 0.5 * uncertain
            ) >= 1.5

            probes.append(
                BoundaryProbe(
                    step=step,
                    midpoint_rank=midpoint + 1,
                    start_rank=start + 1,
                    end_rank=end,
                    relevant_count=relevant,
                    uncertain_count=uncertain,
                    irrelevant_count=irrelevant,
                    region_considered_relevant=region_relevant,
                )
            )

            if region_relevant:
                low = midpoint + 1
            else:
                high = midpoint

        estimated_boundary_rank = min(count, max(1, low))
        requested_guard = max(
            self.settings.boundary_guard_min,
            int(math.ceil(count * self.settings.boundary_guard_ratio)),
        )
        selected_upto = min(
            count,
            estimated_boundary_rank + requested_guard,
        )

        return BoundaryEstimate(
            estimated_boundary_rank=estimated_boundary_rank,
            guard_count=max(0, selected_upto - estimated_boundary_rank),
            selected_upto_rank=selected_upto,
            verifier_issue_evaluations=evaluations,
            probes=probes,
            reason=(
                "Adaptive verifier used midpoint windows only; selected prefix/guard "
                "were not individually verified and the tail was not audited. "
                "Invalid Judge structured output is retried and then treated as uncertain "
                "to keep the search fail-open rather than crash."
            ),
        )
