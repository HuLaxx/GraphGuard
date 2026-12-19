"""FastAPI scoring service that serves the MLflow registry champion.

    MLFLOW_TRACKING_URI=sqlite:///.local/registry/mlflow.db \\
    GRAPHGUARD_API_KEY=... GRAPHGUARD_ADMIN_API_KEY=... \\
    uvicorn ml.serving.champion_service:create_app --factory --port 8090

The model is ``models:/graphguard-fraud-xgboost-synthetic@champion`` and is
verified by :func:`ml.registry.champion.load_champion` before the port binds.
If the alias is missing, points at a version that did not pass the release
gate, or the downloaded artifact does not match its registered SHA-256, the
process refuses to start.

``POST /admin/reload`` re-resolves the alias at runtime. A verified new
champion is swapped in atomically; in-flight requests finish on the model
they started with. A reload that fails verification keeps the current model
and answers 409, so a bad alias move can never take the service down or put
an unapproved model behind the API.

Endpoints: ``GET /health``, ``GET /ready``, ``GET /model``, ``GET /metrics``,
``POST /score``, ``POST /score/batch``, ``POST /admin/reload``.

SYNTHETIC ONLY. Scores are uncalibrated research probabilities from a model
trained on this repo's seeded generator. They are not fraud decisions.
"""
from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Annotated

import numpy as np
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest,
)
from pydantic import BaseModel, ConfigDict, Field, create_model

from ml.registry.champion import (
    DEFAULT_ALIAS, ChampionLoadError, LoadedChampion, load_champion, resolve_version,
)
from ml.training.pit_baselines import FEATURE_COLUMNS, FEATURE_VERSION

log = logging.getLogger("graphguard.champion")

SCOPE = "SYNTHETIC ONLY - not real bank fraud detection"
SCORE_TYPE = "UNCALIBRATED_SYNTHETIC_MODEL_PROBABILITY"
STATUS = "RESEARCH_SCORE_ONLY_NO_AUTOMATED_DECISION"
DEFAULT_MODEL_NAME = "graphguard-fraud-xgboost-synthetic"
MAX_BODY_BYTES = 256 * 1024
MIN_KEY_LENGTH = 16

# One strict, finite, non-negative number per trained feature, no extras.
# strict=True rejects strings and booleans instead of coercing them.
_FeatureValue = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]
Features = create_model(
    "Features",
    __config__=ConfigDict(extra="forbid"),
    **{name: (_FeatureValue, ...) for name in FEATURE_COLUMNS},
)


class ScoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    features: Features  # type: ignore[valid-type]


class BatchScoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Features] = Field(min_length=1, max_length=256)  # type: ignore[valid-type]


@dataclass(frozen=True)
class Settings:
    tracking_uri: str
    api_key: str
    admin_api_key: str | None = None
    registry_uri: str | None = None
    model_name: str = DEFAULT_MODEL_NAME
    alias: str = DEFAULT_ALIAS

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        env = os.environ if env is None else env
        tracking = env.get("MLFLOW_TRACKING_URI", "").strip()
        if not tracking:
            raise ChampionLoadError("MLFLOW_TRACKING_URI is required")
        return cls(
            tracking_uri=tracking,
            registry_uri=env.get("MLFLOW_REGISTRY_URI") or None,
            api_key=env.get("GRAPHGUARD_API_KEY", ""),
            admin_api_key=env.get("GRAPHGUARD_ADMIN_API_KEY") or None,
            model_name=env.get("GRAPHGUARD_MODEL_NAME", DEFAULT_MODEL_NAME),
            alias=env.get("GRAPHGUARD_MODEL_ALIAS", DEFAULT_ALIAS),
        )

    def validate(self) -> None:
        if len(self.api_key) < MIN_KEY_LENGTH:
            raise ChampionLoadError(f"GRAPHGUARD_API_KEY must be at least {MIN_KEY_LENGTH} characters")
        if self.admin_api_key is not None:
            if len(self.admin_api_key) < MIN_KEY_LENGTH:
                raise ChampionLoadError(f"GRAPHGUARD_ADMIN_API_KEY must be at least {MIN_KEY_LENGTH} characters")
            if hmac.compare_digest(self.admin_api_key, self.api_key):
                raise ChampionLoadError("Admin key must differ from the scoring key")


class _Metrics:
    """Per-app registry, so several apps (tests) never collide on metric names."""

    def __init__(self):
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "graphguard_champion_requests_total", "HTTP requests by route and status",
            ["route", "status"], registry=self.registry,
        )
        self.latency = Histogram(
            "graphguard_champion_request_seconds", "Request latency by route", ["route"],
            buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
            registry=self.registry,
        )
        self.scores = Histogram(
            "graphguard_champion_score", "Distribution of served probabilities",
            buckets=tuple(i / 10 for i in range(1, 11)), registry=self.registry,
        )
        self.rejections = Counter(
            "graphguard_champion_rejections_total", "Rejected requests by reason",
            ["reason"], registry=self.registry,
        )
        self.reloads = Counter(
            "graphguard_champion_reloads_total", "Hot reload attempts by outcome",
            ["outcome"], registry=self.registry,
        )
        self.model_info = Gauge(
            "graphguard_champion_model_info", "1 for the model version currently served",
            ["name", "version", "artifact_sha12"], registry=self.registry,
        )

    def set_model(self, champion: LoadedChampion, previous: LoadedChampion | None = None):
        if previous is not None:
            self.model_info.labels(previous.name, previous.version, previous.artifact_sha256[:12]).set(0)
        self.model_info.labels(champion.name, champion.version, champion.artifact_sha256[:12]).set(1)


class ChampionHolder:
    """Holds the current verified champion; swaps are atomic reference writes."""

    def __init__(self, settings: Settings, client):
        self.settings = settings
        self.client = client
        self._lock = threading.Lock()
        self.current: LoadedChampion = load_champion(client, settings.model_name, settings.alias)

    def reload(self) -> tuple[str, LoadedChampion, LoadedChampion, str | None]:
        """Return (outcome, before, after, reason). outcome: swapped | unchanged | rejected."""
        with self._lock:
            before = self.current
            try:
                target = resolve_version(self.client, self.settings.model_name, self.settings.alias)
                if str(target.version) == before.version:
                    return "unchanged", before, before, None
                candidate = load_champion(
                    self.client, self.settings.model_name, self.settings.alias,
                    expected_version=str(target.version),
                )
            except ChampionLoadError as error:
                log.warning("champion reload rejected: %s", error)
                return "rejected", before, before, str(error)
            self.current = candidate
            return "swapped", before, candidate, None


def _client(settings: Settings):
    import mlflow
    from mlflow.tracking import MlflowClient

    mlflow.set_tracking_uri(settings.tracking_uri)
    registry = settings.registry_uri or settings.tracking_uri
    mlflow.set_registry_uri(registry)
    return MlflowClient(tracking_uri=settings.tracking_uri, registry_uri=registry)


def _matrix(items) -> np.ndarray:
    matrix = np.asarray(
        [[getattr(item, name) for name in FEATURE_COLUMNS] for item in items], dtype=np.float64,
    )
    if not np.isfinite(matrix).all():  # Defence in depth; the schema already forbids it.
        raise HTTPException(status_code=422, detail="Non-finite feature value")
    return matrix


def create_app(settings: Settings | None = None, *, client=None) -> FastAPI:
    """Build the app. Raises ChampionLoadError (and so never binds) if unverifiable."""
    settings = settings or Settings.from_env()
    settings.validate()
    client = client or _client(settings)
    holder = ChampionHolder(settings, client)
    metrics = _Metrics()
    metrics.set_model(holder.current)
    log.info("serving %s", holder.current.describe())

    app = FastAPI(
        title="GraphGuard champion scoring (synthetic)",
        version="1.0.0",
        description=__doc__,
    )
    app.state.holder = holder
    app.state.metrics = metrics

    @app.middleware("http")
    async def observe(request: Request, call_next):
        route = request.url.path
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
            metrics.rejections.labels("too_large").inc()
            metrics.requests.labels(route, "413").inc()
            return JSONResponse({"detail": "Request body too large"}, status_code=413)
        started = time.perf_counter()
        response = await call_next(request)
        if route != "/metrics":
            metrics.latency.labels(route).observe(time.perf_counter() - started)
        metrics.requests.labels(route, str(response.status_code)).inc()
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, error: RequestValidationError):
        metrics.rejections.labels("validation").inc()
        # Echo where and why, never the submitted values.
        detail = [
            {"loc": list(e.get("loc", ())), "type": e.get("type"), "msg": e.get("msg")}
            for e in error.errors()
        ]
        return JSONResponse({"detail": detail}, status_code=422)

    def require_key(x_api_key: str | None = Header(default=None)):
        if x_api_key is None or not hmac.compare_digest(x_api_key, settings.api_key):
            metrics.rejections.labels("auth").inc()
            raise HTTPException(status_code=401, detail="Invalid or missing API key")

    def require_admin(x_admin_key: str | None = Header(default=None)):
        if settings.admin_api_key is None:
            raise HTTPException(status_code=403, detail="Hot reload is disabled (no admin key configured)")
        if x_admin_key is None or not hmac.compare_digest(x_admin_key, settings.admin_api_key):
            metrics.rejections.labels("admin_auth").inc()
            raise HTTPException(status_code=401, detail="Invalid or missing admin key")

    def envelope(champion: LoadedChampion) -> dict:
        return {
            "score_type": SCORE_TYPE,
            "status": STATUS,
            "scope": SCOPE,
            "feature_version": FEATURE_VERSION,
            "validation_threshold": champion.validation_threshold,
            "model": champion.describe(),
        }

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/ready")
    def ready():
        champion = holder.current
        return {"status": "ready", "model": champion.describe()}

    @app.get("/model")
    def model_card():
        champion = holder.current
        return {
            **champion.describe(),
            "scope": SCOPE,
            "feature_version": FEATURE_VERSION,
            "feature_columns": list(FEATURE_COLUMNS),
            "validation_threshold": champion.validation_threshold,
            "release_gate": "passed",
            "test_metrics_synthetic": champion.test_metrics,
            "loaded_at_unix": champion.loaded_at_unix,
        }

    @app.get("/metrics")
    def prometheus_metrics():
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/score", dependencies=[Depends(require_key)])
    def score(body: ScoreRequest):
        champion = holder.current  # One reference for the whole request.
        probability = float(champion.predict(_matrix([body.features]))[0])
        metrics.scores.observe(probability)
        return {
            "score": probability,
            "above_validation_threshold": probability > champion.validation_threshold,
            **envelope(champion),
        }

    @app.post("/score/batch", dependencies=[Depends(require_key)])
    def score_batch(body: BatchScoreRequest):
        champion = holder.current
        probabilities = champion.predict(_matrix(body.items))
        for value in probabilities:
            metrics.scores.observe(float(value))
        return {
            "scores": [float(v) for v in probabilities],
            "above_validation_threshold": [bool(v > champion.validation_threshold) for v in probabilities],
            **envelope(champion),
        }

    @app.post("/admin/reload", dependencies=[Depends(require_admin)])
    def reload():
        outcome, before, after, reason = holder.reload()
        metrics.reloads.labels(outcome).inc()
        body = {
            "outcome": outcome,
            "previous_version": before.version,
            "serving_version": after.version,
            "model": after.describe(),
        }
        if outcome == "swapped":
            metrics.set_model(after, previous=before)
        if outcome == "rejected":
            body["reason"] = reason
            return JSONResponse(body, status_code=409)
        return body

    return app
