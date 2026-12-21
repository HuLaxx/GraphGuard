"""Qdrant-backed case index with point-in-time filtering, plus an exact reference.

Point-in-time rule: a search made "as of" time T may only return cases whose
``closed_at_ms < T``. The rule is a Qdrant payload filter (range on an indexed
integer field), so it is enforced inside the vector search, not after it.

Point ids are UUIDv5 of the case id, so re-ingesting the same cases is an
idempotent upsert. ``ExactCaseIndex`` is a brute-force numpy implementation of
the same contract, used to measure how far the approximate HNSW search drifts
from exact search.
"""
from __future__ import annotations

from dataclasses import dataclass
import time
import uuid

import numpy as np
from qdrant_client import QdrantClient, models

from ml.retrieval.synthetic_cases import FEATURE_VERSION, GENERATOR_VERSION, Case

VECTOR_NAME = "behaviour"
_NAMESPACE = uuid.UUID("5f0d8a8e-3c1b-5b7e-9a51-6f1c2a9d0b11")


def point_id(case_id: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, case_id))


@dataclass(frozen=True)
class Neighbour:
    case_id: str
    score: float
    typology: str
    closed_at_ms: int


class QdrantCaseStore:
    def __init__(self, client: QdrantClient, collection: str):
        self.client = client
        self.collection = collection

    def recreate(self, dim: int, *, hnsw_m: int = 16, ef_construct: int = 128) -> None:
        if self.client.collection_exists(self.collection):
            self.client.delete_collection(self.collection)
        self.client.create_collection(
            collection_name=self.collection,
            vectors_config={VECTOR_NAME: models.VectorParams(size=dim, distance=models.Distance.COSINE)},
            # Build the HNSW graph even for a small collection and let the query
            # planner use it for filtered searches (both thresholds are in KB;
            # 10 is the server's minimum full-scan threshold), so most searches
            # are genuinely approximate and the exact comparison below means
            # something. The defaults would full-scan a collection this small.
            hnsw_config=models.HnswConfigDiff(m=hnsw_m, ef_construct=ef_construct,
                                              full_scan_threshold=10),
            optimizers_config=models.OptimizersConfigDiff(indexing_threshold=1),
        )
        self.client.create_payload_index(self.collection, "closed_at_ms",
                                         field_schema=models.PayloadSchemaType.INTEGER)
        self.client.create_payload_index(self.collection, "typology",
                                         field_schema=models.PayloadSchemaType.KEYWORD)

    def upsert(self, cases: list[Case], vectors: np.ndarray, *, embedder_sha256: str,
               batch_size: int = 256) -> dict:
        if len(cases) != len(vectors):
            raise ValueError("cases and vectors differ in length")
        started = time.perf_counter()
        for start in range(0, len(cases), batch_size):
            batch = cases[start:start + batch_size]
            self.client.upsert(
                collection_name=self.collection,
                points=[
                    models.PointStruct(
                        id=point_id(c.case_id),
                        vector={VECTOR_NAME: [float(v) for v in vec]},
                        payload={
                            "case_id": c.case_id,
                            "typology": c.typology,
                            "opened_at_ms": c.opened_at_ms,
                            "closed_at_ms": c.closed_at_ms,
                            "embedder_sha256": embedder_sha256,
                            "feature_version": FEATURE_VERSION,
                            "generator_version": GENERATOR_VERSION,
                            "synthetic": True,
                            # ring_id is ground truth and deliberately NOT stored.
                        },
                    )
                    for c, vec in zip(batch, vectors[start:start + batch_size])
                ],
                wait=True,
            )
        seconds = time.perf_counter() - started
        return {"points": len(cases), "seconds": round(seconds, 4),
                "points_per_second": round(len(cases) / seconds, 1) if seconds > 0 else None}

    def count(self) -> int:
        return int(self.client.count(self.collection, exact=True).count)

    def wait_until_indexed(self, timeout_s: float = 60.0) -> dict:
        deadline = time.monotonic() + timeout_s
        info = self.client.get_collection(self.collection)
        while time.monotonic() < deadline:
            info = self.client.get_collection(self.collection)
            status = getattr(info.status, "value", str(info.status))
            if status == "green":
                break
            time.sleep(0.2)
        return {
            "status": getattr(info.status, "value", str(info.status)),
            "points": info.points_count,
            "indexed_vectors": getattr(info, "indexed_vectors_count", None),
        }

    def embedder_sha256(self) -> str | None:
        points, _ = self.client.scroll(self.collection, limit=1, with_payload=True, with_vectors=False)
        return points[0].payload.get("embedder_sha256") if points else None

    @staticmethod
    def build_filter(*, as_of_ms: int | None, exclude_case_id: str | None,
                     typology: str | None) -> models.Filter | None:
        must, must_not = [], []
        if as_of_ms is not None:
            must.append(models.FieldCondition(key="closed_at_ms", range=models.Range(lt=as_of_ms)))
        if typology is not None:
            must.append(models.FieldCondition(key="typology", match=models.MatchValue(value=typology)))
        if exclude_case_id is not None:
            must_not.append(models.HasIdCondition(has_id=[point_id(exclude_case_id)]))
        if not must and not must_not:
            return None
        return models.Filter(must=must or None, must_not=must_not or None)

    def search(self, vector, *, as_of_ms: int | None, k: int = 10, exclude_case_id: str | None = None,
               typology: str | None = None, exact: bool = False, hnsw_ef: int = 128) -> list[Neighbour]:
        """``as_of_ms=None`` disables the point-in-time filter (evaluation only)."""
        result = self.client.query_points(
            collection_name=self.collection,
            query=[float(v) for v in np.asarray(vector).ravel()],
            using=VECTOR_NAME,
            query_filter=self.build_filter(as_of_ms=as_of_ms, exclude_case_id=exclude_case_id,
                                           typology=typology),
            limit=k,
            with_payload=["case_id", "typology", "closed_at_ms"],
            search_params=models.SearchParams(hnsw_ef=hnsw_ef, exact=exact),
        )
        return [
            Neighbour(p.payload["case_id"], float(p.score), p.payload["typology"],
                      int(p.payload["closed_at_ms"]))
            for p in result.points
        ]


class ExactCaseIndex:
    """Brute-force cosine search with the same filter semantics as Qdrant."""

    def __init__(self, cases: list[Case], vectors: np.ndarray):
        self.cases = list(cases)
        self.vectors = np.asarray(vectors, dtype=np.float64)
        self.closed = np.asarray([c.closed_at_ms for c in self.cases])
        self.ids = np.asarray([c.case_id for c in self.cases])
        self.typology = np.asarray([c.typology for c in self.cases])

    def search(self, vector, *, as_of_ms: int | None, k: int = 10, exclude_case_id: str | None = None,
               typology: str | None = None) -> list[Neighbour]:
        scores = self.vectors @ np.asarray(vector, dtype=np.float64).ravel()
        mask = np.ones(len(self.cases), dtype=bool)
        if as_of_ms is not None:
            mask &= self.closed < as_of_ms
        if exclude_case_id is not None:
            mask &= self.ids != exclude_case_id
        if typology is not None:
            mask &= self.typology == typology
        candidates = np.flatnonzero(mask)
        order = candidates[np.lexsort((self.ids[candidates], -scores[candidates]))][:k]
        return [Neighbour(self.cases[i].case_id, float(scores[i]), self.cases[i].typology,
                          int(self.cases[i].closed_at_ms)) for i in order]
