"""Retrieval metrics (binary relevance) and nearest-rank percentiles."""
from __future__ import annotations

import math


def recall_at_k(retrieved: list[str], relevant: frozenset[str] | set[str], k: int) -> float:
    if not relevant:
        raise ValueError("a query needs at least one relevant item")
    return len(set(retrieved[:k]) & set(relevant)) / len(relevant)


def precision_at_k(retrieved: list[str], relevant, k: int) -> float:
    return len(set(retrieved[:k]) & set(relevant)) / k


def reciprocal_rank(retrieved: list[str], relevant) -> float:
    for rank, item in enumerate(retrieved, start=1):
        if item in relevant:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(retrieved: list[str], relevant, k: int) -> float:
    dcg = sum(1.0 / math.log2(i + 2) for i, item in enumerate(retrieved[:k]) if item in relevant)
    ideal = sum(1.0 / math.log2(i + 2) for i in range(min(k, len(relevant))))
    return dcg / ideal if ideal else 0.0


def overlap_at_k(a: list[str], b: list[str], k: int) -> float:
    """|top-k(a) ∩ top-k(b)| / k' where k' is the shorter list (ANN vs exact)."""
    denominator = min(k, len(a), len(b))
    if denominator == 0:
        return 1.0 if len(a) == len(b) else 0.0
    return len(set(a[:k]) & set(b[:k])) / denominator


def nearest_rank(values: list[float], q: float) -> float:
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100.0 * len(ordered)))
    return ordered[rank - 1]


def latency_summary(ms: list[float]) -> dict:
    return {
        "n": len(ms),
        "p50_ms": round(nearest_rank(ms, 50), 3),
        "p95_ms": round(nearest_rank(ms, 95), 3),
        "p99_ms": round(nearest_rank(ms, 99), 3),
        "max_ms": round(max(ms), 3),
    }
