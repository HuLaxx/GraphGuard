"""Stateless, hash-pinned HTTP scoring service for the synthetic pit-v1 model.

This is the service packaged by `infrastructure/scoring-service/Dockerfile`
and deployed by the Helm chart in `infrastructure/helm/graphguard-scoring`.
It wraps `VerifiedSyntheticScorer`, so it inherits the same fail-closed
contract: the model manifest SHA-256 must be pinned out-of-band, and a
mismatched manifest, model file or feature contract stops the process
before it binds a port (Kubernetes then never marks the pod Ready).

Scope: SYNTHETIC ONLY. Scores are uncalibrated research probabilities for
investigator evaluation, never automated decisions. The legacy
`ml/serving/api.py` remains a separate, unverified path.

Run locally (after training artifacts with `python -m ml.training.pit_baselines`):

    GRAPHGUARD_MODEL_DIR=.local/ml-baselines \
    GRAPHGUARD_MODEL_MANIFEST_SHA256=$(sha256sum .local/ml-baselines/manifest.json | cut -d' ' -f1) \
    GRAPHGUARD_API_KEY=$(python -c 'import secrets; print(secrets.token_urlsafe(32))') \
    python -m ml.serving.scoring_service
"""
from __future__ import annotations

import hmac
import logging
import os
from pathlib import Path
import time

from fastapi import FastAPI, HTTPException, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import APIKeyHeader
from prometheus_client import (
    CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest,
)
from pydantic import BaseModel, ConfigDict, Field

from ml.serving.verified_pit_scorer import (
    SYNTHETIC_SCOPE, ScoringContractError, VerifiedSyntheticScorer,
)
from ml.training.pit_baselines import FEATURE_COLUMNS

LOGGER = logging.getLogger("graphguard.scoring_service")
MIN_API_KEY_LENGTH = 24
MAX_BODY_BYTES = 16 * 1024
SERVICE_VERSION = "1.0.0"
LATENCY_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)
SCORE_BUCKETS = (0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95)

_COUNT = Field(ge=0, le=10_000_000)
_AMOUNT = Field(ge=0, le=1_000_000_000)


class PitFeatures(BaseModel):
    """Exact `pit-v1+current-amount-v1` allowlist; extra or missing fields are rejected."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    user_txn_count_24h: int = _COUNT
    user_same_currency_txn_count_24h: int = _COUNT
    user_same_currency_amount_sum_24h: float = _AMOUNT
    user_same_currency_amount_avg_24h: float = _AMOUNT
    merchant_txn_count_24h: int = _COUNT
    device_txn_count_7d: int = _COUNT
    device_distinct_users_7d: int = _COUNT
    device_other_users_7d: int = _COUNT
    merchant_distinct_users_7d: int = _COUNT
    user_merchant_txn_count_30d: int = _COUNT
    user_distinct_devices_30d: int = _COUNT
    current_amount: float = Field(gt=0, le=1_000_000_000)


if set(PitFeatures.model_fields) != set(FEATURE_COLUMNS):  # pragma: no cover - import-time guard
    raise RuntimeError("HTTP feature schema drifted from the trained model's FEATURE_COLUMNS")


class ScoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    transaction_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    features: PitFeatures


class ScoreResponse(BaseModel):
    transaction_id: str
    score: float
    score_type: str
    status: str
    model_name: str
    model_input_version: str
    feature_version: str
    manifest_sha256: str
    model_sha256: str
    scope: str


class _Metrics:
    """Per-app registry so tests can build several isolated apps in one process."""

    def __init__(self):
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "graphguard_scoring_requests_total", "HTTP requests by route and status code",
            ("route", "method", "status"), registry=self.registry,
        )
        self.latency = Histogram(
            "graphguard_scoring_request_duration_seconds", "HTTP request latency in seconds",
            ("route", "method"), buckets=LATENCY_BUCKETS, registry=self.registry,
        )
        self.scores = Histogram(
            "graphguard_scoring_score", "Distribution of returned synthetic research scores",
            buckets=SCORE_BUCKETS, registry=self.registry,
        )
        self.rejections = Counter(
            "graphguard_scoring_rejections_total", "Rejected scoring requests by reason",
            ("reason",), registry=self.registry,
        )
        self.model_info = Gauge(
            "graphguard_scoring_model_info", "Loaded hash-pinned model (value is always 1)",
            ("model_name", "manifest_sha256", "model_sha256"), registry=self.registry,
        )


def create_app(
    *, model_dir: Path, manifest_sha256: str, api_key: str, served_by: str | None = None,
) -> FastAPI:
    """Build the app. Raises before serving if the pin or API key is not acceptable."""
    if not isinstance(api_key, str) or len(api_key) < MIN_API_KEY_LENGTH:
        raise ValueError(f"API key must be configured with at least {MIN_API_KEY_LENGTH} characters")
    scorer = VerifiedSyntheticScorer(Path(model_dir), expected_manifest_sha256=manifest_sha256)
    expected_key = api_key.encode("utf-8")
    metrics = _Metrics()
    metrics.model_info.labels(scorer.model_name, scorer.manifest_sha256, scorer.model_sha256).set(1)

    app = FastAPI(
        title="GraphGuard synthetic scoring service",
        version=SERVICE_VERSION,
        description=f"{SYNTHETIC_SCOPE}. Research probabilities only; no automated decisions.",
        docs_url=None, redoc_url=None, openapi_url="/openapi.json",
    )
    app.state.scorer = scorer
    app.state.metrics = metrics
    header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def require_api_key(supplied: str | None = Security(header)) -> None:
        if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected_key):
            metrics.rejections.labels("unauthorized").inc()
            raise HTTPException(status_code=401, detail="Unauthorized")

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
        # Never echo the submitted input back: it can contain NaN/inf (which
        # FastAPI's default handler cannot even serialise, turning a bad request
        # into a 500) or values the caller should not see reflected in logs.
        metrics.rejections.labels("validation").inc()
        detail = [
            {"loc": list(item.get("loc", ())), "msg": item.get("msg", ""), "type": item.get("type", "")}
            for item in error.errors()
        ]
        return JSONResponse({"detail": detail}, status_code=422)

    @app.middleware("http")
    async def observe(request: Request, call_next):
        started = time.perf_counter()
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
            metrics.rejections.labels("body_too_large").inc()
            response = JSONResponse({"detail": "Request body too large"}, status_code=413)
        else:
            response = await call_next(request)
        route = request.scope.get("route")
        label = getattr(route, "path", "unmatched")
        metrics.requests.labels(label, request.method, str(response.status_code)).inc()
        metrics.latency.labels(label, request.method).observe(time.perf_counter() - started)
        if served_by:
            response.headers["X-Served-By"] = served_by
        return response

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict:
        return {
            "status": "ready",
            "scope": SYNTHETIC_SCOPE,
            "model_name": scorer.model_name,
            "manifest_sha256": scorer.manifest_sha256,
            "model_sha256": scorer.model_sha256,
            "model_input_version": scorer.input_version,
            "service_version": SERVICE_VERSION,
        }

    @app.get("/metrics")
    def prometheus_metrics() -> Response:
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/v1/score", response_model=ScoreResponse)
    def score(payload: ScoreRequest, _: None = Security(require_api_key)) -> ScoreResponse:
        try:
            result = scorer.score_features(payload.features.model_dump())
        except ScoringContractError as error:
            metrics.rejections.labels("contract").inc()
            raise HTTPException(status_code=422, detail=str(error)) from error
        metrics.scores.observe(result["score"])
        return ScoreResponse(transaction_id=payload.transaction_id, scope=SYNTHETIC_SCOPE, **result)

    return app


def create_app_from_env(environ=None) -> FastAPI:
    env = os.environ if environ is None else environ
    missing = [
        name for name in ("GRAPHGUARD_MODEL_MANIFEST_SHA256", "GRAPHGUARD_API_KEY")
        if not env.get(name)
    ]
    if missing:
        raise ValueError(f"Missing required configuration: {', '.join(missing)}")
    return create_app(
        model_dir=Path(env.get("GRAPHGUARD_MODEL_DIR", "/opt/graphguard/model")),
        manifest_sha256=env["GRAPHGUARD_MODEL_MANIFEST_SHA256"].strip(),
        api_key=env["GRAPHGUARD_API_KEY"].strip(),
        served_by=env.get("GRAPHGUARD_SERVED_BY") or None,
    )


def main() -> None:
    import uvicorn

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper())
    app = create_app_from_env()  # Fail closed before binding the port.
    LOGGER.info(
        "loaded model=%s manifest_sha256=%s", app.state.scorer.model_name,
        app.state.scorer.manifest_sha256,
    )
    uvicorn.run(
        app,
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8080")),
        timeout_graceful_shutdown=20,
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    main()
