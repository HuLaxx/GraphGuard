"""Tests for the rising-concurrency load-test harness (ml/serving/http_load_test.py)."""
from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from ml.serving import http_load_test as lt


def test_nearest_rank_percentiles():
    values = [float(v) for v in range(1, 101)]
    assert lt.percentile(values, 50) == 50.0
    assert lt.percentile(values, 95) == 95.0
    assert lt.percentile(values, 99) == 99.0
    assert lt.percentile(values, 100) == 100.0
    assert lt.percentile([7.0], 99) == 7.0
    assert lt.percentile([], 95) is None
    assert lt.percentile([3.0, 1.0, 2.0], 50) == 2.0  # order independent
    with pytest.raises(ValueError):
        lt.percentile(values, 0)


def test_parse_stages():
    assert lt.parse_stages("1:10, 4:40") == [lt.Stage(1, 10), lt.Stage(4, 40)]
    for bad in ["", "0:10", "8:4", "x:1"]:
        with pytest.raises(ValueError):
            lt.parse_stages(bad)


def test_summary_counts_errors_and_allowed_statuses():
    result = lt.StageResult(concurrency=4, requests=6, duration_s=0.5,
                            latencies_ms=[1.0, 2.0, 3.0, 4.0, 5.0],
                            statuses=Counter({200: 3, 429: 2, "transport:ConnectError": 1}))
    plain = result.summary()
    assert plain["requests"] == 6 and plain["ok_2xx"] == 3
    assert plain["errors"] == 3 and plain["server_or_transport_errors"] == 1
    assert plain["error_rate"] == pytest.approx(0.5)
    assert plain["throughput_rps"] == 12.0
    assert plain["p95_ms"] == 5.0 and plain["max_ms"] == 5.0
    allowed = result.summary(allowed_statuses=[429])
    assert allowed["errors"] == 1  # only the transport error remains an error


def test_evaluate_gates():
    ok = {"concurrency": 1, "server_or_transport_errors": 0, "error_rate": 0.0, "p95_ms": 10.0}
    assert lt.evaluate([ok], max_error_rate=0.0, max_p95_ms=50) == []
    slow = {**ok, "p95_ms": 80.0}
    assert "p95" in lt.evaluate([slow], max_error_rate=0.0, max_p95_ms=50)[0]
    saturated = {**ok, "concurrency": 32, "p95_ms": 240.0}
    assert lt.evaluate([ok, saturated], max_error_rate=0.0, max_p95_ms=50, p95_gate_max_concurrency=4) == []
    assert lt.evaluate([ok, saturated], max_error_rate=0.0, max_p95_ms=50) != []
    broken = {**ok, "server_or_transport_errors": 2, "error_rate": 0.1}
    failures = lt.evaluate([broken], max_error_rate=0.5, max_p95_ms=None)
    assert len(failures) == 1 and "server/transport" in failures[0]


def test_payloads_are_synthetic_unique_and_valid_shape():
    make = lt.legacy_transaction_payloads(seed=3)
    payloads = [make(i) for i in range(50)]
    assert len({p["transaction_id"] for p in payloads}) == 50
    assert all(p["transaction_id"].startswith("synthetic-load-") for p in payloads)
    assert all(p["amount"] > 0 for p in payloads)
    assert lt.legacy_transaction_payloads(seed=3)(0) == payloads[0]  # reproducible


def test_end_to_end_against_in_process_asgi_app():
    httpx = pytest.importorskip("httpx")
    starlette = pytest.importorskip("starlette.applications")
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    calls = Counter()

    async def score(request):
        body = await request.json()
        calls["n"] += 1
        if request.headers.get("x-api-key") != "k":
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        if body["transaction_id"].endswith("0013"):
            return JSONResponse({"detail": "boom"}, status_code=500)
        return JSONResponse({"fraud_score": 0.1})

    app = starlette.Starlette(routes=[Route("/score", score, methods=["POST"])])
    stages = [lt.Stage(1, 10), lt.Stage(4, 20)]
    results = asyncio.run(lt.run_load_test(
        base_url="http://test", path="/score", stages=stages, headers={"X-API-Key": "k"},
        payload_for=lt.legacy_transaction_payloads(1), warmup=2,
        transport=httpx.ASGITransport(app=app),
    ))
    summaries = [r.summary() for r in results]
    assert [s["requests"] for s in summaries] == [10, 20]
    assert calls["n"] == 32  # 2 warm-up + 30 measured
    assert summaries[0]["ok_2xx"] == 10
    # transaction index 13 falls in the second stage (offset 10 + index 3)
    assert summaries[1]["statuses"] == {"200": 19, "500": 1}
    failures = lt.evaluate(summaries, max_error_rate=0.0, max_p95_ms=None)
    assert failures and "concurrency 4" in failures[0]
