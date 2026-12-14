"""Black-box end-to-end check of a running champion scoring service.

Run against a real uvicorn process (see .github/workflows/champion-serving.yml):

    python -m ml.serving.champion_e2e --workspace .local/registry \\
        --base-url http://127.0.0.1:8090 --report .local/champion-e2e.json

Phases, all over real HTTP:
1. readiness and model card (champion version 1 from the release gate),
2. parity: every synthetic test row scored over HTTP equals the registry model,
3. latency at rising concurrency, nearest-rank p50/p95/p99 and throughput,
4. registry lifecycle under live traffic: a sabotaged candidate is rejected by
   the gate and a reload keeps v1; a clean candidate becomes champion v3 and a
   reload swaps it in without restarting and without failing a request; then
   champion is forced onto the rejected v2 and the reload must be refused.

SYNTHETIC ONLY. Latency comes from a shared CI runner and is not an SLA.
"""
from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from ml.training.pit_baselines import (
    FEATURE_COLUMNS, chronological_split, make_synthetic_dataset, to_xy,
)

NAME = "graphguard-fraud-xgboost-synthetic"


class Http:
    """Tiny keep-alive JSON client (stdlib only), one per thread."""

    def __init__(self, base_url: str, headers: dict | None = None, timeout: float = 10.0):
        parsed = urlparse(base_url)
        self.host, self.port = parsed.hostname, parsed.port or 80
        self.headers = {"content-type": "application/json", **(headers or {})}
        self.timeout = timeout
        self.conn = None

    def request(self, method: str, path: str, body=None) -> tuple[int, dict]:
        payload = None if body is None else json.dumps(body).encode()
        for attempt in (1, 2):
            if self.conn is None:
                self.conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
            try:
                self.conn.request(method, path, body=payload, headers=self.headers)
                response = self.conn.getresponse()
                raw = response.read()
                return response.status, (json.loads(raw) if raw else {})
            except (http.client.HTTPException, ConnectionError, OSError):
                self.conn.close()
                self.conn = None
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")


def nearest_rank(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def test_rows():
    return chronological_split(make_synthetic_dataset(count=720, seed=42))["test"]


def payload(row) -> dict:
    return {"features": {name: float(row["features"][name]) for name in FEATURE_COLUMNS}}


def check(condition: bool, message: str, failures: list[str]):
    print(("PASS " if condition else "FAIL ") + message, flush=True)
    if not condition:
        failures.append(message)


def reference_scores(tracking_uri: str, version: str):
    import mlflow.xgboost
    from mlflow.tracking import MlflowClient

    client = MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri)
    model = mlflow.xgboost.load_model(client.get_model_version_download_uri(NAME, version))
    x, _ = to_xy(test_rows())
    return model.predict_proba(x)[:, 1]


def latency_stage(base_url: str, key: str, concurrency: int, per_worker: int) -> dict:
    rows = test_rows()
    latencies: list[float] = []
    statuses: dict[str, int] = {}
    lock = threading.Lock()

    def worker(offset: int):
        client = Http(base_url, {"X-API-Key": key})
        local, local_status = [], {}
        for i in range(per_worker):
            body = payload(rows[(offset + i) % len(rows)])
            started = time.perf_counter()
            try:
                status, _ = client.request("POST", "/score", body)
            except Exception:  # noqa: BLE001 - counted as an error, never hidden
                status = 0
            local.append((time.perf_counter() - started) * 1000)
            local_status[str(status)] = local_status.get(str(status), 0) + 1
        with lock:
            latencies.extend(local)
            for k, v in local_status.items():
                statuses[k] = statuses.get(k, 0) + v

    # Warm-up connection and model (not measured).
    Http(base_url, {"X-API-Key": key}).request("POST", "/score", payload(rows[0]))
    threads = [threading.Thread(target=worker, args=(i * 7,)) for i in range(concurrency)]
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - started
    total = len(latencies)
    return {
        "concurrency": concurrency,
        "requests": total,
        "errors": total - statuses.get("200", 0),
        "status_counts": statuses,
        "throughput_rps": round(total / wall, 1),
        "p50_ms": round(nearest_rank(latencies, 0.50), 2),
        "p95_ms": round(nearest_rank(latencies, 0.95), 2),
        "p99_ms": round(nearest_rank(latencies, 0.99), 2),
        "max_ms": round(max(latencies), 2),
    }


class Traffic:
    """Background /score traffic that records each response's model version."""

    def __init__(self, base_url: str, key: str, workers: int = 4):
        self.base_url, self.key, self.workers = base_url, key, workers
        self.stop = threading.Event()
        self.records: list[tuple[float, float, int, str | None]] = []  # start, end, status, version
        self.lock = threading.Lock()
        self.threads = [threading.Thread(target=self._run, args=(i,)) for i in range(workers)]

    def _run(self, index: int):
        rows = test_rows()
        client = Http(self.base_url, {"X-API-Key": self.key})
        i = index
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                status, body = client.request("POST", "/score", payload(rows[i % len(rows)]))
                version = body.get("model", {}).get("version")
            except Exception:  # noqa: BLE001
                status, version = 0, None
            with self.lock:
                self.records.append((started, time.monotonic(), status, version))
            i += self.workers

    def __enter__(self):
        for t in self.threads:
            t.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        for t in self.threads:
            t.join()


def gate(workspace: Path, *extra: str) -> int:
    command = [sys.executable, "-m", "ml.registry.release_gate", "--workspace", str(workspace),
               "--count", "720", "--seed", "42", *extra]
    return subprocess.run(command, check=False, stdout=subprocess.DEVNULL).returncode


def run(workspace: Path, base_url: str) -> tuple[dict, list[str]]:
    from mlflow.tracking import MlflowClient
    import numpy as np

    key = os.environ["GRAPHGUARD_API_KEY"]
    admin = Http(base_url, {"X-Admin-Key": os.environ["GRAPHGUARD_ADMIN_API_KEY"]})
    scorer = Http(base_url, {"X-API-Key": key})
    anonymous = Http(base_url)
    tracking_uri = f"sqlite:///{(workspace / 'mlflow.db').resolve()}"
    failures: list[str] = []
    report: dict = {"scope": "SYNTHETIC ONLY; shared CI runner; not an SLA", "base_url": base_url}

    # 1. readiness and model card
    status, card = anonymous.request("GET", "/model")
    check(status == 200 and card.get("version") == "1" and card.get("release_gate") == "passed",
          f"model card serves champion v1 (got {card.get('version')})", failures)
    report["initial_model"] = {k: card.get(k) for k in ("uri", "version", "artifact_sha256", "validation_threshold")}
    status, _ = anonymous.request("POST", "/score", payload(test_rows()[0]))
    check(status == 401, "scoring without an API key is 401", failures)

    # 2. parity over the full synthetic test split
    rows = test_rows()
    status, batch = scorer.request("POST", "/score/batch", {"items": [payload(r)["features"] for r in rows]})
    reference = reference_scores(tracking_uri, "1")
    served = np.asarray(batch.get("scores", []), dtype=float)
    max_diff = float(np.max(np.abs(served - reference))) if served.shape == reference.shape else float("inf")
    report["parity"] = {"rows": len(rows), "max_abs_diff": max_diff}
    check(status == 200 and max_diff <= 1e-9, f"HTTP batch == registry model on {len(rows)} rows (max |diff| {max_diff:.2e})", failures)

    # 3. latency at rising concurrency
    report["latency"] = [latency_stage(base_url, key, c, n) for c, n in ((1, 500), (4, 250), (16, 100))]
    for stage in report["latency"]:
        print(json.dumps(stage), flush=True)
        check(stage["errors"] == 0, f"0 errors at concurrency {stage['concurrency']}", failures)
    check(report["latency"][0]["p95_ms"] < 50.0, f"p95 at concurrency 1 < 50 ms ({report['latency'][0]['p95_ms']} ms)", failures)

    # 4. registry lifecycle under live traffic
    lifecycle: dict = {}
    with Traffic(base_url, key) as traffic:
        time.sleep(0.5)
        lifecycle["sabotage_gate_exit"] = gate(workspace, "--sabotage", "shuffled-train-labels", "--expect-reject")
        check(lifecycle["sabotage_gate_exit"] == 0, "sabotaged candidate v2 rejected by the release gate", failures)
        status, body = admin.request("POST", "/admin/reload")
        lifecycle["reload_after_rejected"] = body.get("outcome")
        check(status == 200 and body.get("outcome") == "unchanged", "reload after rejected candidate keeps v1", failures)

        lifecycle["clean_gate_exit"] = gate(workspace)
        check(lifecycle["clean_gate_exit"] == 0, "clean candidate v3 promoted to champion", failures)
        status, body = admin.request("POST", "/admin/reload")
        swapped_at = time.monotonic()
        lifecycle["reload_after_promotion"] = {k: body.get(k) for k in ("outcome", "previous_version", "serving_version")}
        check(status == 200 and body.get("outcome") == "swapped" and body.get("serving_version") == "3",
              "hot reload swaps champion v1 -> v3 without restart", failures)
        time.sleep(1.0)

        client = MlflowClient(tracking_uri=tracking_uri, registry_uri=tracking_uri)
        client.set_registered_model_alias(NAME, "champion", "2")
        status, body = admin.request("POST", "/admin/reload")
        lifecycle["reload_with_alias_on_rejected_version"] = {"status": status, "outcome": body.get("outcome"),
                                                               "serving_version": body.get("serving_version")}
        check(status == 409 and body.get("serving_version") == "3",
              "alias forced onto gate-rejected v2: reload refused (409), still serving v3", failures)
        client.set_registered_model_alias(NAME, "champion", "3")
        time.sleep(0.5)

    records = traffic.records
    after_swap = [r for r in records if r[0] > swapped_at]
    versions = sorted({r[3] for r in records if r[3]})
    lifecycle["traffic"] = {
        "requests": len(records),
        "failed": sum(1 for r in records if r[2] != 200),
        "versions_seen": versions,
        "started_after_swap": len(after_swap),
        "v1_after_swap": sum(1 for r in after_swap if r[3] == "1"),
    }
    report["lifecycle"] = lifecycle
    print(json.dumps(lifecycle["traffic"]), flush=True)
    check(lifecycle["traffic"]["failed"] == 0, f"0 failed requests during the lifecycle ({len(records)} requests)", failures)
    check(versions == ["1", "3"], f"traffic saw exactly v1 then v3 (saw {versions})", failures)
    check(lifecycle["traffic"]["v1_after_swap"] == 0 and len(after_swap) > 0,
          "every request started after the swap was served by v3", failures)

    status, body = scorer.request("GET", "/model")
    check(body.get("version") == "3", "model card now reports v3", failures)
    report["final_model"] = {k: body.get(k) for k in ("uri", "version", "artifact_sha256")}
    report["failures"] = failures
    report["passed"] = not failures
    return report, failures


def markdown(report: dict) -> str:
    lines = [
        "| Concurrency | Requests | Errors | p50 ms | p95 ms | p99 ms | req/s |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for s in report.get("latency", []):
        lines.append(f"| {s['concurrency']} | {s['requests']} | {s['errors']} | {s['p50_ms']} | "
                     f"{s['p95_ms']} | {s['p99_ms']} | {s['throughput_rps']} |")
    life = report.get("lifecycle", {})
    traffic = life.get("traffic", {})
    lines += [
        "",
        f"- Parity: {report.get('parity', {}).get('rows')} synthetic test rows, max |HTTP - registry| = "
        f"{report.get('parity', {}).get('max_abs_diff', float('nan')):.2e}",
        f"- Rejected candidate v2 -> reload `{life.get('reload_after_rejected')}`",
        f"- Promoted v3 -> reload `{life.get('reload_after_promotion')}`",
        f"- Alias forced onto rejected v2 -> `{life.get('reload_with_alias_on_rejected_version')}`",
        f"- Live traffic during lifecycle: {traffic.get('requests')} requests, {traffic.get('failed')} failed, "
        f"versions {traffic.get('versions_seen')}, {traffic.get('v1_after_swap')} served by v1 after the swap",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8090")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv)
    report, failures = run(args.workspace, args.base_url)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, sort_keys=True))
    args.report.with_suffix(".md").write_text(markdown(report))
    print(markdown(report))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
