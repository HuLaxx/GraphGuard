"""HTTP drift monitor: ingest served score events, expose PSI to Prometheus.

    GRAPHGUARD_DRIFT_PROFILE=.local/drift/reference_profile.json \
    GRAPHGUARD_DRIFT_API_KEY=... \
    uvicorn --factory ml.drift.service:app_from_env --port 8811

Environment:
    GRAPHGUARD_DRIFT_PROFILE          path to a calibrated reference profile (required)
    GRAPHGUARD_DRIFT_PROFILE_SHA256   optional pin of the profile file's SHA-256
    GRAPHGUARD_DRIFT_API_KEY          shared key for /v1/* (required, >= 24 characters)

POST /v1/score-events and GET /v1/drift need the X-API-Key header.
GET /metrics and GET /healthz are unauthenticated, for a scraper and a probe
on the cluster network. The monitor never receives labels or identities: an
event is an opaque id, the model hash, the score and the 12 model features.
"""
from __future__ import annotations

import hmac
import math
import os
import time
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from pydantic import BaseModel, ConfigDict, Field

from ml.drift.monitor import DriftMonitor
from ml.drift.profile import load_profile

MAX_BATCH = 1000
MIN_KEY_LENGTH = 24


class ScoreEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")]
    event_time_ms: Annotated[int, Field(gt=0)]
    model_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    score: Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
    features: dict[str, Annotated[float, Field(allow_inf_nan=False)]]


class ScoreBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    events: Annotated[list[ScoreEvent], Field(min_length=1, max_length=MAX_BATCH)]


class _DriftCollector:
    """Read one consistent report per scrape."""

    def __init__(self, monitor: DriftMonitor):
        self.monitor = monitor

    def collect(self):
        report = self.monitor.report()
        psi = GaugeMetricFamily("graphguard_drift_psi",
                                "PSI of the live window vs the reference profile (NaN until the window has min_events)",
                                labels=["signal"])
        warn = GaugeMetricFamily("graphguard_drift_psi_warning_threshold", "Calibrated warning PSI per signal",
                                 labels=["signal"])
        crit = GaugeMetricFamily("graphguard_drift_psi_critical_threshold", "Calibrated critical PSI per signal",
                                 labels=["signal"])
        for name, signal in report["signals"].items():
            psi.add_metric([name], math.nan if signal["psi"] is None else signal["psi"])
            warn.add_metric([name], signal["warning"])
            crit.add_metric([name], signal["critical"])
        yield psi
        yield warn
        yield crit
        yield GaugeMetricFamily("graphguard_drift_window_events", "Events in the sliding window",
                                value=report["window_events"])
        yield GaugeMetricFamily("graphguard_drift_window_min_events", "Events needed before PSI is reported",
                                value=report["min_events"])
        yield GaugeMetricFamily("graphguard_drift_window_size", "Sliding window capacity in events",
                                value=report["window_size"])
        events = CounterMetricFamily("graphguard_drift_events", "Score events by ingest outcome", labels=["outcome"])
        for outcome, count in report["totals"].items():
            events.add_metric([outcome], count)
        yield events
        yield GaugeMetricFamily("graphguard_drift_last_event_timestamp_seconds",
                                "Wall-clock time of the last accepted event (0 if none)",
                                value=report["last_event_wall_time"])
        info = GaugeMetricFamily("graphguard_drift_reference_info", "Reference profile and model being monitored",
                                 labels=["model_sha256", "profile_sha256"])
        info.add_metric([report["model_sha256"], report["profile_sha256"]], 1)
        yield info


def create_app(profile_path: Path, api_key: str, *, expected_profile_sha256: str | None = None) -> FastAPI:
    if not isinstance(api_key, str) or len(api_key) < MIN_KEY_LENGTH:
        raise RuntimeError(f"GRAPHGUARD_DRIFT_API_KEY must be set (>= {MIN_KEY_LENGTH} characters)")
    profile = load_profile(profile_path, expected_file_sha256=expected_profile_sha256)
    monitor = DriftMonitor(profile)
    registry = CollectorRegistry()
    registry.register(_DriftCollector(monitor))
    requests = Counter("graphguard_drift_http_requests", "HTTP requests by route and status",
                       ["route", "status"], registry=registry)
    ingest_seconds = Histogram("graphguard_drift_ingest_seconds", "Time to validate and window one batch",
                               buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25),
                               registry=registry)
    expected_key = api_key.encode("utf-8")

    app = FastAPI(title="GraphGuard drift monitor", version="1.0.0", docs_url=None, redoc_url=None)
    app.state.monitor = monitor

    def require_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
        if x_api_key is None or not hmac.compare_digest(x_api_key.encode("utf-8"), expected_key):
            raise HTTPException(status_code=401, detail="missing or invalid API key")

    @app.middleware("http")
    async def count_requests(request: Request, call_next):
        response = await call_next(request)
        route = request.scope.get("route")
        requests.labels(route.path if route else "unmatched", str(response.status_code)).inc()
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError):
        # Report where and what kind of problem, never the submitted values.
        errors = [{"loc": [str(part) for part in e.get("loc", ())], "type": e.get("type")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": "invalid request", "errors": errors[:20]})

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "profile_sha256": profile["content_sha256"], "model_sha256": profile["model_sha256"]}

    @app.post("/v1/score-events", dependencies=[Depends(require_key)])
    def ingest(batch: ScoreBatch):
        started = time.perf_counter()
        result = monitor.ingest([event.model_dump() for event in batch.events])
        ingest_seconds.observe(time.perf_counter() - started)
        return result

    @app.get("/v1/drift", dependencies=[Depends(require_key)])
    def drift():
        return monitor.report()

    @app.get("/metrics")
    def metrics():
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app


def app_from_env() -> FastAPI:
    path = os.environ.get("GRAPHGUARD_DRIFT_PROFILE")
    if not path:
        raise RuntimeError("GRAPHGUARD_DRIFT_PROFILE must point to a calibrated reference profile")
    return create_app(Path(path), os.environ.get("GRAPHGUARD_DRIFT_API_KEY", ""),
                      expected_profile_sha256=os.environ.get("GRAPHGUARD_DRIFT_PROFILE_SHA256") or None)

