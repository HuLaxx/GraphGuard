"""Deterministic SYNTHETIC closed-case history for similar-case retrieval.

Each case is a closed fraud investigation summarised by a 16-dimensional
behaviour vector taken at case-open time. Cases belong to *rings* (groups of
accounts run by the same actor), and rings belong to one of five typologies.

Ground truth for retrieval: for a case under review, the relevant historical
cases are the other members of the same ring that were **closed before** the
review time. Ring ids are ground truth only: they are never written to the
vector store and never used at query time.

Design, stated so the numbers are read correctly:
- The 10 behavioural dimensions carry typology and ring signal.
- The 6 context dimensions are drawn independently of the ring. They have real
  variance but no ring signal, the way time-of-day or account age often behave
  for a ring. An unweighted cosine metric gives them the same weight as the
  behavioural dimensions; a metric learned on training rings can down-weight them.
- Values are generated directly in their transformed (log1p / share / cyclic)
  space. The distributions are illustrative, not fitted to real data.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json

import numpy as np

GENERATOR_VERSION = "synthetic-cases-v1"
FEATURE_VERSION = "case-behaviour-v1"
DAY_MS = 86_400_000
BASE_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z. Never the CI clock.

TYPOLOGIES = (
    "mule_ring",
    "account_takeover",
    "card_testing",
    "synthetic_identity",
    "first_party_bust_out",
)

BEHAVIOUR_FEATURES = (
    "log_user_txn_count_24h",
    "log_amount_sum_24h",
    "log_avg_amount_24h",
    "log_merchant_txn_count_24h",
    "log_device_distinct_users_7d",
    "log_device_other_users_7d",
    "log_merchant_distinct_users_7d",
    "log_user_distinct_devices_30d",
    "share_new_payees_7d",
    "share_cross_border_7d",
)
CONTEXT_FEATURES = (
    "log_account_age_days",
    "hour_of_day_sin",
    "hour_of_day_cos",
    "log_customer_tenure_txns",
    "share_mobile_channel_30d",
    "log_balance_band",
)
CASE_FEATURES = BEHAVIOUR_FEATURES + CONTEXT_FEATURES


@dataclass(frozen=True)
class Case:
    case_id: str
    typology: str
    opened_at_ms: int
    closed_at_ms: int
    features: tuple[float, ...]
    ring_id: str | None = field(default=None, compare=False)  # ground truth only

    def feature_dict(self) -> dict[str, float]:
        return dict(zip(CASE_FEATURES, self.features))


@dataclass(frozen=True)
class Query:
    case: Case
    as_of_ms: int
    relevant: frozenset[str]


@dataclass(frozen=True)
class CaseSplit:
    train: tuple[Case, ...]
    index: tuple[Case, ...]
    queries: tuple[Query, ...]

    def summary(self) -> dict:
        return {
            "train_cases": len(self.train),
            "train_rings": len({c.ring_id for c in self.train if c.ring_id}),
            "index_cases": len(self.index),
            "index_rings": len({c.ring_id for c in self.index if c.ring_id}),
            "index_singletons": sum(1 for c in self.index if c.ring_id is None),
            "queries": len(self.queries),
            "mean_relevant_per_query": round(
                float(np.mean([len(q.relevant) for q in self.queries])) if self.queries else 0.0, 3),
        }


def generate_cases(
    *,
    seed: int = 42,
    rings_per_typology: int = 30,
    singletons: int = 400,
    min_members: int = 6,
    max_members: int = 10,
    typology_spread: float = 1.0,
    ring_spread: float = 0.9,
    member_noise: float = 0.45,
    context_scale: float = 1.6,
) -> list[Case]:
    """Return SYNTHETIC closed cases sorted by open time, with stable ids."""
    if rings_per_typology < 2 or min_members < 3 or max_members < min_members:
        raise ValueError("need >=2 rings per typology and >=3 members per ring")
    rng = np.random.default_rng(seed)
    n_b, n_c = len(BEHAVIOUR_FEATURES), len(CONTEXT_FEATURES)
    centroids = {t: rng.normal(0.0, typology_spread, n_b) for t in TYPOLOGIES}
    horizon_days = 360.0
    raw: list[tuple[int, int, str, str | None, np.ndarray]] = []

    def context() -> np.ndarray:
        return rng.normal(0.0, context_scale, n_c)

    for t_index, typology in enumerate(TYPOLOGIES):
        for r in range(rings_per_typology):
            ring_id = f"ring-{t_index}-{r:03d}"
            centre = centroids[typology] + rng.normal(0.0, ring_spread, n_b)
            members = int(rng.integers(min_members, max_members + 1))
            opened = rng.uniform(0.0, horizon_days - 60.0)
            for _ in range(members):
                opened += rng.exponential(2.0) + 0.05
                closed = opened + rng.uniform(1.0, 6.0)
                vec = np.concatenate([centre + rng.normal(0.0, member_noise, n_b), context()])
                raw.append((int(BASE_MS + opened * DAY_MS), int(BASE_MS + closed * DAY_MS),
                            typology, ring_id, vec))
    for s in range(singletons):
        typology = TYPOLOGIES[int(rng.integers(len(TYPOLOGIES)))]
        centre = centroids[typology] + rng.normal(0.0, ring_spread, n_b)
        opened = rng.uniform(0.0, horizon_days)
        closed = opened + rng.uniform(1.0, 6.0)
        vec = np.concatenate([centre + rng.normal(0.0, member_noise, n_b), context()])
        raw.append((int(BASE_MS + opened * DAY_MS), int(BASE_MS + closed * DAY_MS),
                    typology, None, vec))

    raw.sort(key=lambda item: (item[0], item[3] or "", item[1]))
    return [
        Case(
            case_id=f"synthetic-case-{i:05d}",
            typology=typology,
            opened_at_ms=opened_ms,
            closed_at_ms=closed_ms,
            features=tuple(round(float(v), 6) for v in vec),
            ring_id=ring_id,
        )
        for i, (opened_ms, closed_ms, typology, ring_id, vec) in enumerate(raw)
    ]


def _stable_unit(text: str, seed: int) -> float:
    digest = hashlib.sha256(f"{seed}:{text}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def split_cases(cases: list[Case], *, seed: int = 42, train_fraction: float = 0.5,
                min_relevant: int = 2) -> CaseSplit:
    """Split by ring (no ring appears on both sides), then build PIT queries.

    The embedder is fitted on train rings only. Every evaluation case is indexed.
    Each evaluation-ring member with at least ``min_relevant`` same-ring cases
    closed before it opened becomes a query, with ``as_of`` = its open time.
    """
    def is_train(case: Case) -> bool:
        key = case.ring_id or case.case_id
        return _stable_unit(key, seed) < train_fraction

    train = tuple(c for c in cases if is_train(c))
    index = tuple(c for c in cases if not is_train(c))
    by_ring: dict[str, list[Case]] = {}
    for c in index:
        if c.ring_id:
            by_ring.setdefault(c.ring_id, []).append(c)
    queries = []
    for ring_id in sorted(by_ring):
        members = by_ring[ring_id]
        for q in members:
            relevant = frozenset(
                m.case_id for m in members
                if m.case_id != q.case_id and m.closed_at_ms < q.opened_at_ms
            )
            if len(relevant) >= min_relevant:
                queries.append(Query(case=q, as_of_ms=q.opened_at_ms, relevant=relevant))
    queries.sort(key=lambda q: q.case.case_id)
    return CaseSplit(train=train, index=index, queries=tuple(queries))


def dataset_fingerprint(cases: list[Case]) -> str:
    payload = [[c.case_id, c.typology, c.opened_at_ms, c.closed_at_ms, list(c.features), c.ring_id]
               for c in cases]
    data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def feature_matrix(cases) -> np.ndarray:
    return np.asarray([c.features for c in cases], dtype=np.float64)
