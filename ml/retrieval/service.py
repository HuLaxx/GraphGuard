"""FastAPI similar-case retrieval service over Qdrant (SYNTHETIC data only).

    GRAPHGUARD_RETRIEVAL_API_KEY=... QDRANT_URL=http://127.0.0.1:6333 \
    GRAPHGUARD_CASE_EMBEDDER=.local/retrieval/embedder.json \
    uvicorn ml.retrieval.service:create_app --factory --port 8095

Startup refuses to serve (raises) when:
- the API key is missing or shorter than 16 characters;
- the embedder file fails its format/contract checks, or its SHA-256 differs
  from ``GRAPHGUARD_CASE_EMBEDDER_SHA256`` when that pin is set;
- the collection is missing or empty, or was built with a different embedder
  (train/serve skew guard: every point carries the embedder SHA-256).

Every search is point-in-time: only cases closed before ``as_of_ms`` are eligible.
The response returns case ids and similarity only, never ring ground truth, and
request values are never echoed back in errors.
"""
from __future__ import annotations

import hmac
import os
import time
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, Field, create_model
from qdrant_client import QdrantClient

from ml.retrieval.embedding import LinearCaseEmbedder
from ml.retrieval.store import QdrantCaseStore
from ml.retrieval.synthetic_cases import CASE_FEATURES, TYPOLOGIES

MIN_KEY_LENGTH = 16
MAX_AS_OF_MS = 4_102_444_800_000  # 2100-01-01
DEFAULT_COLLECTION = "graphguard-cases-ring-discriminant"


class ServiceConfigError(RuntimeError):
    pass


_STRICT = ConfigDict(extra="forbid", strict=True)
CaseFeatures = create_model(
    "CaseFeatures",
    __config__=_STRICT,
    **{name: (float, Field(allow_inf_nan=False)) for name in CASE_FEATURES},
)


class SimilarCasesRequest(BaseModel):
    model_config = _STRICT
    features: CaseFeatures  # type: ignore[valid-type]
    as_of_ms: int = Field(ge=0, le=MAX_AS_OF_MS)
    k: int = Field(default=10, ge=1, le=50)
    typology: Optional[Literal[TYPOLOGIES]] = None  # type: ignore[valid-type]
    exclude_case_id: Optional[str] = Field(default=None, pattern=r"^synthetic-case-\d{5}$")


class NeighbourOut(BaseModel):
    case_id: str
    score: float
    typology: str
    closed_at_ms: int


class SimilarCasesResponse(BaseModel):
    collection: str
    embedder_sha256: str
    as_of_ms: int
    k: int
    point_in_time: bool = True
    synthetic_only: bool = True
    neighbours: list[NeighbourOut]


def create_app(*, client: QdrantClient | None = None, embedder: LinearCaseEmbedder | None = None,
               collection: str | None = None, api_key: str | None = None) -> FastAPI:
    api_key = api_key if api_key is not None else os.environ.get("GRAPHGUARD_RETRIEVAL_API_KEY", "")
    if len(api_key) < MIN_KEY_LENGTH:
        raise ServiceConfigError(f"GRAPHGUARD_RETRIEVAL_API_KEY must be at least {MIN_KEY_LENGTH} characters")
    if embedder is None:
        path = os.environ.get("GRAPHGUARD_CASE_EMBEDDER")
        if not path:
            raise ServiceConfigError("GRAPHGUARD_CASE_EMBEDDER is not set")
        embedder = LinearCaseEmbedder.load(path, os.environ.get("GRAPHGUARD_CASE_EMBEDDER_SHA256") or None)
    if client is None:
        url = os.environ.get("QDRANT_URL")
        if not url:
            raise ServiceConfigError("QDRANT_URL is not set")
        client = QdrantClient(url=url, timeout=10)
    collection = collection or os.environ.get("GRAPHGUARD_CASES_COLLECTION", DEFAULT_COLLECTION)

    store = QdrantCaseStore(client, collection)
    if not client.collection_exists(collection):
        raise ServiceConfigError(f"collection {collection!r} does not exist")
    points = store.count()
    if points == 0:
        raise ServiceConfigError(f"collection {collection!r} is empty")
    indexed_with = store.embedder_sha256()
    if indexed_with != embedder.sha256:
        raise ServiceConfigError(
            f"embedder mismatch: collection built with {str(indexed_with)[:12]}, service has {embedder.sha256[:12]}")

    registry = CollectorRegistry()
    requests_total = Counter("graphguard_retrieval_requests_total", "Similar-case requests by outcome",
                             ["outcome"], registry=registry)
    latency = Histogram("graphguard_retrieval_latency_seconds", "Similar-case request latency",
                        buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
                        registry=registry)
    top_score = Histogram("graphguard_retrieval_top_score", "Cosine similarity of the best neighbour",
                          buckets=(0.0, 0.2, 0.4, 0.6, 0.7, 0.8, 0.9, 0.95, 1.0), registry=registry)

    app = FastAPI(title="GraphGuard similar-case retrieval (synthetic)", version="1.0.0",
                  docs_url=None, redoc_url=None)
    app.state.store = store
    app.state.embedder = embedder

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, exc: RequestValidationError):
        requests_total.labels("invalid").inc()
        # Location and error type only; never echo submitted values.
        detail = [{"loc": list(e.get("loc", ())), "type": e.get("type")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": detail})

    def require_key(x_api_key: str | None = Header(default=None)) -> None:
        if x_api_key is None or not hmac.compare_digest(x_api_key.encode(), api_key.encode()):
            requests_total.labels("unauthorised").inc()
            raise HTTPException(status_code=401, detail="missing or invalid API key")

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> dict:
        try:
            count = store.count()
        except Exception:  # noqa: BLE001 - report unavailability without internals
            raise HTTPException(status_code=503, detail="vector store unavailable")
        return {"status": "ready", "collection": collection, "points": count,
                "embedder": embedder.name, "embedder_sha256": embedder.sha256, "synthetic_only": True}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/v1/similar-cases", response_model=SimilarCasesResponse, dependencies=[Depends(require_key)])
    def similar_cases(body: SimilarCasesRequest) -> SimilarCasesResponse:
        started = time.perf_counter()
        values = [getattr(body.features, name) for name in CASE_FEATURES]
        vector = embedder.embed(values)[0]
        try:
            hits = store.search(vector, as_of_ms=body.as_of_ms, k=body.k,
                                exclude_case_id=body.exclude_case_id, typology=body.typology)
        except Exception:  # noqa: BLE001
            requests_total.labels("unavailable").inc()
            raise HTTPException(status_code=503, detail="vector store unavailable")
        latency.observe(time.perf_counter() - started)
        requests_total.labels("ok").inc()
        if hits:
            top_score.observe(max(0.0, hits[0].score))
        return SimilarCasesResponse(
            collection=collection, embedder_sha256=embedder.sha256, as_of_ms=body.as_of_ms, k=body.k,
            neighbours=[NeighbourOut(case_id=h.case_id, score=round(h.score, 6), typology=h.typology,
                                     closed_at_ms=h.closed_at_ms) for h in hits])

    return app
