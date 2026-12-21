"""Black-box HTTP check of the retrieval service (run against real uvicorn).

    python -m ml.retrieval.http_check --base-url http://127.0.0.1:8095 \
        --qdrant-url http://127.0.0.1:6333 --embedder .local/retrieval/embedder.json

1. Contract: 401 without / with a wrong key, 422 on an extra field, a string
   feature, a non-finite JSON number and k out of range, with no value echoed.
2. Parity: for every evaluation query, the HTTP neighbours equal a direct Qdrant
   search with the same vector and filter (ids in the same order).
3. Point-in-time: no neighbour returned over HTTP closed at or after ``as_of_ms``.
4. Latency: nearest-rank p50/p95/p99 at concurrency 1 and 8 (synthetic,
   shared runner, one uvicorn worker: a measurement, not an SLA).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import time

import httpx
from qdrant_client import QdrantClient

from ml.retrieval import metrics as M
from ml.retrieval.embedding import LinearCaseEmbedder
from ml.retrieval.evaluate import build_split
from ml.retrieval.service import DEFAULT_COLLECTION
from ml.retrieval.store import QdrantCaseStore


def body_for(query, k: int = 10) -> dict:
    return {"features": query.case.feature_dict(), "as_of_ms": query.as_of_ms, "k": k,
            "exclude_case_id": query.case.case_id}


def contract_checks(client: httpx.Client, key: str, sample: dict) -> list[str]:
    failures = []
    url = "/v1/similar-cases"
    if client.post(url, json=sample).status_code != 401:
        failures.append("missing key was not 401")
    if client.post(url, json=sample, headers={"X-API-Key": "wrong-key-wrong-key"}).status_code != 401:
        failures.append("wrong key was not 401")
    marker = "SECRET-MARKER-1234"
    bad_bodies = {
        "extra field": {**sample, "ring_id": marker},
        "string feature": {**sample, "features": {**sample["features"], "log_amount_sum_24h": marker}},
        "k too large": {**sample, "k": 51},
        "missing feature": {**sample, "features": {k: v for k, v in list(sample["features"].items())[1:]}},
    }
    for name, bad in bad_bodies.items():
        r = client.post(url, json=bad, headers={"X-API-Key": key})
        if r.status_code != 422:
            failures.append(f"{name}: expected 422, got {r.status_code}")
        elif marker in r.text:
            failures.append(f"{name}: response echoed the submitted value")
    raw = json.dumps(sample).replace(str(sample["features"]["log_amount_sum_24h"]), "NaN", 1)
    r = client.post(url, content=raw, headers={"X-API-Key": key, "Content-Type": "application/json"})
    if r.status_code != 422:
        failures.append(f"NaN feature: expected 422, got {r.status_code}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--qdrant-url", required=True)
    parser.add_argument("--embedder", required=True)
    parser.add_argument("--collection", default=DEFAULT_COLLECTION)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--rounds", type=int, default=4, help="passes over the query set per concurrency level")
    parser.add_argument("--report", default=".local/retrieval/http-check.json")
    args = parser.parse_args(argv)

    key = os.environ["GRAPHGUARD_RETRIEVAL_API_KEY"]
    embedder = LinearCaseEmbedder.load(args.embedder)
    store = QdrantCaseStore(QdrantClient(url=args.qdrant_url, timeout=30), args.collection)
    _, split = build_split(args.seed)
    queries = list(split.queries)
    headers = {"X-API-Key": key}
    failures: list[str] = []

    with httpx.Client(base_url=args.base_url, timeout=10) as client:
        contract = contract_checks(client, key, body_for(queries[0]))
        failures += contract

        parity_mismatch, pit_violations = 0, 0
        for q in queries:
            r = client.post("/v1/similar-cases", json=body_for(q), headers=headers)
            if r.status_code != 200:
                failures.append(f"query {q.case.case_id}: HTTP {r.status_code}")
                continue
            got = r.json()["neighbours"]
            pit_violations += sum(1 for n in got if n["closed_at_ms"] >= q.as_of_ms)
            direct = store.search(embedder.embed(q.case.features)[0], as_of_ms=q.as_of_ms, k=10,
                                  exclude_case_id=q.case.case_id)
            if [n["case_id"] for n in got] != [h.case_id for h in direct]:
                parity_mismatch += 1
        if parity_mismatch:
            failures.append(f"{parity_mismatch}/{len(queries)} queries differ from direct Qdrant search")
        if pit_violations:
            failures.append(f"{pit_violations} point-in-time violations over HTTP")

    def timed(q) -> tuple[float, int]:
        started = time.perf_counter()
        r = shared.post("/v1/similar-cases", json=body_for(q), headers=headers)
        return (time.perf_counter() - started) * 1000.0, r.status_code

    latency = {}
    for concurrency in (1, 8):
        work = queries * args.rounds
        with httpx.Client(base_url=args.base_url, timeout=10,
                          limits=httpx.Limits(max_connections=concurrency)) as shared:
            for q in queries[:20]:  # warm-up, not measured
                shared.post("/v1/similar-cases", json=body_for(q), headers=headers)
            started = time.perf_counter()
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                results = list(pool.map(timed, work))
            wall = time.perf_counter() - started
        errors = sum(1 for _, status in results if status != 200)
        latency[f"c{concurrency}"] = {**M.latency_summary([ms for ms, _ in results]), "errors": errors,
                                      "requests_per_second": round(len(results) / wall, 1)}
        if errors:
            failures.append(f"{errors} errors at concurrency {concurrency}")

    report = {"synthetic_only": True, "queries": len(queries), "parity_mismatches": parity_mismatch,
              "http_point_in_time_violations": pit_violations, "latency": latency, "failures": failures,
              "passed": not failures}
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(json.dumps(report, indent=2) + "\n")
    lines = [f"- Contract (401 / 422 / no echo): {'pass' if not contract else 'FAIL'}",
             f"- HTTP vs direct Qdrant parity: {len(queries) - parity_mismatch}/{len(queries)} queries identical",
             f"- Point-in-time violations over HTTP: {pit_violations}", "",
             "| Concurrency | requests | p50 ms | p95 ms | p99 ms | errors | req/s |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for name, s in latency.items():
        lines.append(f"| {name[1:]} | {s['n']} | {s['p50_ms']} | **{s['p95_ms']}** | {s['p99_ms']} | {s['errors']} | {s['requests_per_second']} |")
    lines += [f"- FAILURE: {f}" for f in failures]
    markdown = "\n".join(lines) + "\n"
    Path(args.report).with_suffix(".md").write_text(markdown)
    print(markdown)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
