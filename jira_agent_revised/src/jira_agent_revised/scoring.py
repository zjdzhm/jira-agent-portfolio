from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChannelHit:
    document_id: str
    raw_score: float
    rank: int


def normalize_score_map(raw_scores: dict[str, float]) -> dict[str, float]:
    """Min-max normalize one retrieval channel to [0, 1]."""
    if not raw_scores:
        return {}

    values = list(raw_scores.values())
    minimum = min(values)
    maximum = max(values)

    if maximum == minimum:
        return {document_id: 1.0 for document_id in raw_scores}

    denominator = maximum - minimum
    return {
        document_id: (score - minimum) / denominator
        for document_id, score in raw_scores.items()
    }


def normalized_weights(
    bm25_weight: float,
    vector_weight: float,
) -> tuple[float, float]:
    total = float(bm25_weight) + float(vector_weight)
    if total <= 0.0:
        raise ValueError("BM25_WEIGHT and VECTOR_WEIGHT cannot both be zero")

    return (
        float(bm25_weight) / total,
        float(vector_weight) / total,
    )


def fuse_weighted(
    bm25_hits: list[ChannelHit],
    vector_hits: list[ChannelHit],
    *,
    bm25_weight: float,
    vector_weight: float,
    rrf_k: int = 60,
) -> list[dict[str, float | int | str | None]]:
    """Fuse independent BM25 and dense channels using normalized weighted score."""
    weight_bm25, weight_vector = normalized_weights(
        bm25_weight,
        vector_weight,
    )

    bm25_raw = {hit.document_id: hit.raw_score for hit in bm25_hits}
    vector_raw = {hit.document_id: hit.raw_score for hit in vector_hits}
    bm25_norm = normalize_score_map(bm25_raw)
    vector_norm = normalize_score_map(vector_raw)
    bm25_rank = {hit.document_id: hit.rank for hit in bm25_hits}
    vector_rank = {hit.document_id: hit.rank for hit in vector_hits}

    rows: list[dict[str, float | int | str | None]] = []
    for document_id in set(bm25_raw) | set(vector_raw):
        weighted_score = (
            weight_bm25 * bm25_norm.get(document_id, 0.0)
            + weight_vector * vector_norm.get(document_id, 0.0)
        )

        rrf_score = 0.0
        if document_id in bm25_rank:
            rrf_score += weight_bm25 / (rrf_k + bm25_rank[document_id])
        if document_id in vector_rank:
            rrf_score += weight_vector / (rrf_k + vector_rank[document_id])

        candidate_ranks = [
            rank
            for rank in (
                bm25_rank.get(document_id),
                vector_rank.get(document_id),
            )
            if rank is not None
        ]

        rows.append(
            {
                "document_id": document_id,
                "bm25_raw": bm25_raw.get(document_id),
                "bm25_normalized": bm25_norm.get(document_id),
                "bm25_rank": bm25_rank.get(document_id),
                "vector_raw": vector_raw.get(document_id),
                "vector_normalized": vector_norm.get(document_id),
                "vector_rank": vector_rank.get(document_id),
                "weighted_score": weighted_score,
                "rrf_score": rrf_score,
                "best_channel_rank": (
                    min(candidate_ranks)
                    if candidate_ranks
                    else 10**9
                ),
            }
        )

    rows.sort(
        key=lambda row: (
            -float(row["weighted_score"]),
            -float(row["rrf_score"]),
            int(row["best_channel_rank"]),
            str(row["document_id"]),
        )
    )
    return rows
