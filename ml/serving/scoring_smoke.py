"""Stdlib-only smoke, latency and rollout-availability client for the scoring service.

Used three ways:
  * `helm test` runs it inside the cluster against the ClusterIP Service;
  * the kind CI job runs it from the runner against the NodePort;
  * `--soak-seconds` keeps traffic flowing during `kubectl rollout restart`
    and counts every failed request, to show the rollout drops none.

The API key is read from an environment variable (never argv, never logged).
All request payloads are SYNTHETIC feature vectors generated from a fixed seed.
Latency numbers are for the environment they ran in (e.g. a kind cluster on a
shared GitHub runner); they are not production capacity claims.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
from pathlib import Path
import random
import sys
import threading
import time
import urllib.error
import urllib.request

RESEARCH_STATUS = "RESEARCH_SCORE_ONLY_NO_AUTOMATED_DECISION"
COUNT_FIELDS = (
    "user_txn_count_24h", "user_same_currency_txn_count_24h", "merchant_txn_count_24h",
    "device_txn_count_7d", "device_distinct_users_7d", "device_other_users_7d",
    "merchant_distinct_users_7d", "user_merchant_txn_count_30d", "user_distinct_devices_30d",
)


class SmokeFailure(AssertionError):
    pass


def synthetic_features(rng: random.Random) -> dict:
    features = {name: rng.randint(0, 12) for name in COUNT_FIELDS}
    features["device_other_users_7d"] = max(0, features["device_distinct_users_7d"] - 1)
    total = round(rng.uniform(0, 900), 2)
    count = features["user_same_currency_txn_count_24h"]
    features["user_same_currency_amount_sum_24h"] = total if count else 0.0
    features["user_same_currency_amount_avg_24h"] = round(total / count, 4) if count else 0.0
    features["current_amount"] = round(rng.uniform(1, 2_500), 2)
    return features


def request(base_url: str, method: str, path: str, *, body=None, api_key=None, timeout=10.0):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(base_url.rstrip("/") + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if api_key is not None:
        req.add_header("X-API-Key", api_key)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read()
            status, headers = response.status, response.headers
    except urllib.error.HTTPError as error:
        payload, status, headers = error.read(), error.code, error.headers
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return status, payload, headers, elapsed_ms


def _json(payload: bytes):
    try:
        return json.loads(payload)
    except ValueError:
        return None


def expect(condition: bool, message: str):
    if not condition:
        raise SmokeFailure(message)


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile (no interpolation), matching the existing benchmark."""
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return round(ordered[rank - 1], 3)


def wait_until_ready(base_url: str, seconds: float):
    deadline = time.monotonic() + seconds
    last = "no response"
    while time.monotonic() < deadline:
        try:
            status, payload, _, _ = request(base_url, "GET", "/readyz", timeout=3)
            if status == 200:
                return _json(payload)
            last = f"HTTP {status}"
        except (urllib.error.URLError, OSError) as error:
            last = type(error).__name__
        time.sleep(1)
    raise SmokeFailure(f"service not ready after {seconds}s ({last})")


def functional_checks(base_url: str, api_key: str, expected_manifest: str | None) -> dict:
    checks = []

    def passed(name):
        checks.append(name)

    status, payload, _, _ = request(base_url, "GET", "/healthz")
    expect(status == 200 and _json(payload) == {"status": "ok"}, f"/healthz returned {status}")
    passed("healthz")

    status, payload, _, _ = request(base_url, "GET", "/readyz")
    ready = _json(payload) or {}
    expect(status == 200 and ready.get("status") == "ready", f"/readyz returned {status}")
    expect("SYNTHETIC" in ready.get("scope", ""), "readyz scope is not marked synthetic")
    if expected_manifest:
        expect(ready.get("manifest_sha256") == expected_manifest, "served manifest SHA differs from pin")
    passed("readyz_pinned_manifest")

    body = {"transaction_id": "synthetic-smoke-001", "features": synthetic_features(random.Random(7))}
    status, _, _, _ = request(base_url, "POST", "/v1/score", body=body)
    expect(status == 401, f"missing API key returned {status}, expected 401")
    status, _, _, _ = request(base_url, "POST", "/v1/score", body=body, api_key="x" * 40)
    expect(status == 401, f"wrong API key returned {status}, expected 401")
    passed("auth_rejects_missing_and_wrong_key")

    bad = json.loads(json.dumps(body))
    bad["features"]["current_amount"] = -5
    status, _, _, _ = request(base_url, "POST", "/v1/score", body=bad, api_key=api_key)
    expect(status == 422, f"negative amount returned {status}, expected 422")
    extra = json.loads(json.dumps(body))
    extra["features"]["is_fraud"] = 1
    status, _, _, _ = request(base_url, "POST", "/v1/score", body=extra, api_key=api_key)
    expect(status == 422, f"label-leaking extra field returned {status}, expected 422")
    missing = json.loads(json.dumps(body))
    missing["features"].pop("device_txn_count_7d")
    status, _, _, _ = request(base_url, "POST", "/v1/score", body=missing, api_key=api_key)
    expect(status == 422, f"missing feature returned {status}, expected 422")
    passed("validation_rejects_bad_extra_missing")

    status, payload, _, _ = request(base_url, "POST", "/v1/score", body=body, api_key=api_key)
    first = _json(payload) or {}
    expect(status == 200, f"valid score returned {status}")
    expect(isinstance(first.get("score"), float) and 0.0 <= first["score"] <= 1.0, "score outside [0, 1]")
    expect(first.get("status") == RESEARCH_STATUS, "score is not marked research-only")
    expect(first.get("manifest_sha256") == ready.get("manifest_sha256"), "score manifest differs from readyz")
    status, payload, _, _ = request(base_url, "POST", "/v1/score", body=body, api_key=api_key)
    expect(status == 200 and (_json(payload) or {}).get("score") == first["score"], "score is not deterministic")
    passed("valid_score_deterministic_and_hash_linked")

    status, payload, _, _ = request(base_url, "GET", "/metrics")
    text = payload.decode("utf-8", "replace")
    expect(status == 200, f"/metrics returned {status}")
    for series in ("graphguard_scoring_requests_total", "graphguard_scoring_request_duration_seconds_bucket",
                   "graphguard_scoring_model_info"):
        expect(series in text, f"/metrics is missing {series}")
    passed("prometheus_metrics")
    return {"checks_passed": checks, "model_name": ready.get("model_name"),
            "manifest_sha256": ready.get("manifest_sha256"), "example_score": first["score"]}


def latency_run(base_url: str, api_key: str, total: int, concurrency: int, seed: int = 42) -> dict:
    rng = random.Random(seed)
    bodies = [
        {"transaction_id": f"synthetic-latency-{i:05d}", "features": synthetic_features(rng)}
        for i in range(total)
    ]
    durations: list[float] = []
    failures = 0
    served_by: dict[str, int] = {}
    lock = threading.Lock()

    def one(body):
        nonlocal failures
        try:
            status, _, headers, elapsed = request(base_url, "POST", "/v1/score", body=body, api_key=api_key)
        except (urllib.error.URLError, OSError):
            with lock:
                failures += 1
            return
        with lock:
            if status == 200:
                durations.append(elapsed)
                pod = headers.get("X-Served-By")
                if pod:
                    served_by[pod] = served_by.get(pod, 0) + 1
            else:
                failures += 1

    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(one, bodies))
    wall = time.perf_counter() - started
    result = {"planned": total, "succeeded": len(durations), "failed": failures,
              "concurrency": concurrency, "wall_seconds": round(wall, 3),
              "throughput_rps": round(len(durations) / wall, 2) if wall > 0 else None,
              "served_by_pod_counts": served_by}
    if durations:
        result.update({"p50_ms": percentile(durations, 50), "p95_ms": percentile(durations, 95),
                       "p99_ms": percentile(durations, 99), "max_ms": round(max(durations), 3)})
    return result


def soak(base_url: str, api_key: str, seconds: float, concurrency: int) -> dict:
    stop = time.monotonic() + seconds
    lock = threading.Lock()
    totals = {"succeeded": 0, "failed": 0}
    errors: dict[str, int] = {}
    pods: set[str] = set()

    def worker(index: int):
        rng = random.Random(1000 + index)
        n = 0
        while time.monotonic() < stop:
            body = {"transaction_id": f"synthetic-soak-{index}-{n}", "features": synthetic_features(rng)}
            n += 1
            try:
                status, _, headers, _ = request(base_url, "POST", "/v1/score", body=body,
                                                api_key=api_key, timeout=5)
                key = None if status == 200 else f"HTTP {status}"
            except (urllib.error.URLError, OSError) as error:
                key, headers = type(error).__name__, {}
            with lock:
                if key is None:
                    totals["succeeded"] += 1
                    if headers.get("X-Served-By"):
                        pods.add(headers["X-Served-By"])
                else:
                    totals["failed"] += 1
                    errors[key] = errors.get(key, 0) + 1
            time.sleep(0.02)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(concurrency)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {**totals, "seconds": seconds, "concurrency": concurrency,
            "errors": errors, "distinct_pods": sorted(pods)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key-env", default="GRAPHGUARD_API_KEY")
    parser.add_argument("--expect-manifest-sha256")
    parser.add_argument("--wait-seconds", type=float, default=60)
    parser.add_argument("--latency-requests", type=int, default=0)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--soak-seconds", type=float, default=0)
    parser.add_argument("--skip-functional", action="store_true")
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)

    api_key = os.environ.get(args.api_key_env, "")
    if not api_key:
        print(f"FAIL: environment variable {args.api_key_env} is empty", file=sys.stderr)
        return 2
    report = {"scope": "SYNTHETIC_FEATURES_NOT_PRODUCTION_LOAD", "base_url": args.base_url}
    try:
        wait_until_ready(args.base_url, args.wait_seconds)
        if not args.skip_functional:
            report["functional"] = functional_checks(args.base_url, api_key, args.expect_manifest_sha256)
        if args.latency_requests > 0:
            latency = latency_run(args.base_url, api_key, args.latency_requests, args.concurrency)
            report["latency"] = latency
            expect(latency["failed"] == 0, f"{latency['failed']} latency requests failed")
        if args.soak_seconds > 0:
            report["soak"] = soak(args.base_url, api_key, args.soak_seconds, args.concurrency)
            expect(report["soak"]["failed"] == 0,
                   f"{report['soak']['failed']} requests failed during soak: {report['soak']['errors']}")
        report["result"] = "PASS"
    except SmokeFailure as error:
        report["result"] = "FAIL"
        report["error"] = str(error)
    if args.evidence:
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
