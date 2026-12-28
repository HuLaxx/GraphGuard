"""HTTP service for delayed-label performance monitoring.

  GRAPHGUARD_PERF_API_KEY=...            required, >= 16 characters (refuses to start otherwise)
  GRAPHGUARD_PERF_REFERENCE=path         reference.json written by `pipeline build`
  GRAPHGUARD_PERF_REFERENCE_SHA256=hex   optional pin of the reference file bytes
  GRAPHGUARD_PERF_DB=path                SQLite file (default: in-memory, lost on restart)

  uvicorn --factory ml.performance.service:app_from_env --port 8821

Endpoints (writes and the report need X-API-Key; /healthz and /metrics are for the
platform and expose no event data):
  POST /v1/scores        served decisions, <= 1000 per request, idempotent by event_id
  POST /v1/labels        analyst verdicts and chargebacks, <= 1000 per request, append-only
  GET  /v1/performance   precision/recall report as of now (or an earlier as_of_ms)
  GET  /metrics          Prometheus exposition, evaluated at scrape time
  GET  /healthz
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from pathlib import Path
from typing import Annotated, Callable, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .monitor import evaluate, load_policy, validate_reference
from .store import PerformanceStore

MIN_MS = 1_577_836_800_000  # 2020-01-01
MAX_MS = 4_102_444_800_000  # 2100-01-01
MAX_BODY_BYTES = 1_048_576
CLOCK_SKEW_MS = 300_000
EventId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
TimeMs = Annotated[int, Field(ge=MIN_MS, le=MAX_MS)]


class ScoreEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_id: EventId
    scored_at_ms: TimeMs
    score: Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
    flagged: bool
    model_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class LabelEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    event_id: EventId
    source: Literal["analyst", "chargeback"]
    label: Annotated[int, Field(ge=0, le=1)]
    labelled_at_ms: TimeMs


class ScoreBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    events: Annotated[list[ScoreEvent], Field(min_length=1, max_length=1000)]


class LabelBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    labels: Annotated[list[LabelEvent], Field(min_length=1, max_length=1000)]


def _now_ms() -> int:
    return int(time.time() * 1000)


class _Collector:
    """Evaluates the report at scrape time, so Prometheus always sees the current windows."""

    def __init__(self, app_state) -> None:
        self.state = app_state

    def collect(self):
        st = self.state
        report = evaluate(st.store, as_of_ms=st.clock(), reference=st.reference, policy=st.policy)
        value = GaugeMetricFamily("graphguard_perf_metric_value", "Window value of the metric", labels=["metric"])
        status = GaugeMetricFamily("graphguard_perf_metric_status",
                                   "-1 insufficient labels, 0 ok, 1 warning, 2 critical", labels=["metric"])
        upper = GaugeMetricFamily("graphguard_perf_metric_upper_bound", "One-sided Wilson upper bound",
                                  labels=["metric", "confidence"])
        ref = GaugeMetricFamily("graphguard_perf_metric_reference", "Calibrated reference value", labels=["metric"])
        floor = GaugeMetricFamily("graphguard_perf_metric_floor", "Reference minus margin", labels=["metric"])
        cases = GaugeMetricFamily("graphguard_perf_metric_labelled_cases", "Labelled cases in the window",
                                  labels=["metric"])
        coverage = GaugeMetricFamily("graphguard_perf_flagged_label_coverage",
                                     "Share of flagged events in the window with a verdict", labels=["metric"])
        for name, m in report["metrics"].items():
            if m["value"] is not None:
                value.add_metric([name], m["value"])
            status.add_metric([name], m["status_code"])
            upper.add_metric([name, "95"], m["upper_warning"])
            upper.add_metric([name, "99.5"], m["upper_critical"])
            ref.add_metric([name], m["reference"])
            floor.add_metric([name], m["floor"])
            cases.add_metric([name], m["n"])
            cov = report["windows"][name]["flagged_label_coverage"]
            if cov is not None:
                coverage.add_metric([name], cov)
        stale = GaugeMetricFamily("graphguard_perf_label_staleness_seconds",
                                  "Seconds since the newest label from the source (+Inf if none yet)",
                                  labels=["source"])
        stale_limit = GaugeMetricFamily("graphguard_perf_label_staleness_threshold_seconds",
                                        "Policy limit on label staleness", labels=["source"])
        for source, feed in report["label_feeds"].items():
            seconds = feed["staleness_seconds"]
            stale.add_metric([source], float("inf") if seconds is None else seconds)
            stale_limit.add_metric([source], feed["threshold_seconds"])
        scores = CounterMetricFamily("graphguard_perf_scores_ingested", "Score events by outcome",
                                     labels=["outcome"])
        labels = CounterMetricFamily("graphguard_perf_labels_ingested", "Label events by source and outcome",
                                     labels=["source", "outcome"])
        with st.counter_lock:
            for outcome, n in st.score_counts.items():
                scores.add_metric([outcome], n)
            for (source, outcome), n in st.label_counts.items():
                labels.add_metric([source, outcome], n)
        info = GaugeMetricFamily("graphguard_perf_reference_info", "Reference the monitor compares against",
                                 labels=["model_sha256", "reference_sha256"])
        info.add_metric([st.reference["model_sha256"], st.reference["content_sha256"]], 1)
        yield from (value, status, upper, ref, floor, cases, coverage, stale, stale_limit, scores, labels, info)


def create_app(*, store: PerformanceStore, reference: dict, policy: dict, api_key: str,
               clock: Callable[[], int] = _now_ms) -> FastAPI:
    if not api_key or len(api_key) < 16:
        raise ValueError("GRAPHGUARD_PERF_API_KEY must be set to at least 16 characters")
    validate_reference(reference, policy)
    app = FastAPI(title="GraphGuard delayed-label performance monitor", docs_url=None, redoc_url=None)
    st = app.state
    st.store, st.reference, st.policy, st.clock = store, reference, policy, clock
    st.counter_lock = threading.Lock()
    st.score_counts = {k: 0 for k in ("new", "duplicate", "conflict", "other_model")}
    st.label_counts = {(s, o): 0 for s in ("analyst", "chargeback")
                       for o in ("new", "revision", "duplicate", "conflict")}
    registry = CollectorRegistry(auto_describe=False)
    registry.register(_Collector(st))
    expected = api_key.encode()

    def require_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
        if x_api_key is None or not hmac.compare_digest(x_api_key.encode(), expected):
            raise HTTPException(status_code=401, detail="missing or invalid API key")

    @app.middleware("http")
    async def limit_body(request: Request, call_next):
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
            return JSONResponse(status_code=413, content={"detail": "request body too large"})
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def no_echo(_request: Request, exc: RequestValidationError):
        # Never reflect submitted values back: report where and why, not what.
        errors = [{"loc": list(e.get("loc", ())), "type": e.get("type"), "msg": e.get("msg")}
                  for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors[:20]})

    def reject_future(times: list[int], field: str) -> None:
        if max(times) > clock() + CLOCK_SKEW_MS:
            raise HTTPException(status_code=422, detail=f"{field} is in the future")

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok", "model_sha256": reference["model_sha256"]}

    @app.post("/v1/scores", dependencies=[Depends(require_key)])
    def post_scores(batch: ScoreBatch) -> dict:
        events = [e.model_dump() for e in batch.events]
        reject_future([e["scored_at_ms"] for e in events], "scored_at_ms")
        result = store.add_scores(events)
        new_ids = {e["event_id"] for e in events}
        other = sum(1 for e in events if e["model_sha256"] != reference["model_sha256"])
        with st.counter_lock:
            for k, v in result.items():
                st.score_counts[k] += v
            st.score_counts["other_model"] += other
        return {"accepted": len(events), "distinct_event_ids": len(new_ids), **result, "other_model": other}

    @app.post("/v1/labels", dependencies=[Depends(require_key)])
    def post_labels(batch: LabelBatch) -> dict:
        labels = [item.model_dump() for item in batch.labels]
        reject_future([item["labelled_at_ms"] for item in labels], "labelled_at_ms")
        totals = {"new": 0, "revision": 0, "duplicate": 0, "conflict": 0}
        for source in ("analyst", "chargeback"):
            subset = [item for item in labels if item["source"] == source]
            if not subset:
                continue
            result = store.add_labels(subset)
            with st.counter_lock:
                for k, v in result.items():
                    st.label_counts[(source, k)] += v
                    totals[k] += v
        return {"accepted": len(labels), **totals}

    @app.get("/v1/performance", dependencies=[Depends(require_key)])
    def performance(as_of_ms: Annotated[int | None, Query(ge=MIN_MS, le=MAX_MS)] = None) -> dict:
        now = clock()
        if as_of_ms is not None and as_of_ms > now:
            raise HTTPException(status_code=422, detail="as_of_ms is in the future")
        report = evaluate(store, as_of_ms=now if as_of_ms is None else as_of_ms, reference=reference, policy=policy)
        report["ingest"] = store.counts(reference["model_sha256"])
        return report

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app


def app_from_env() -> FastAPI:
    path = Path(os.environ.get("GRAPHGUARD_PERF_REFERENCE", ".local/performance/reference.json"))
    raw = path.read_bytes()
    pin = os.environ.get("GRAPHGUARD_PERF_REFERENCE_SHA256")
    if pin and hashlib.sha256(raw).hexdigest() != pin.lower():
        raise RuntimeError("reference file SHA-256 does not match the pinned value")
    return create_app(store=PerformanceStore(os.environ.get("GRAPHGUARD_PERF_DB", ":memory:")),
                      reference=json.loads(raw), policy=load_policy(),
                      api_key=os.environ.get("GRAPHGUARD_PERF_API_KEY", ""))
