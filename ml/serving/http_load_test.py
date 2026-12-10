"""Closed-loop HTTP load test with rising concurrency for the GraphGuard scoring APIs.

Each stage runs ``concurrency`` workers that send requests back-to-back until the
stage's request budget is spent, then reports p50/p95/p99/max latency (nearest-
rank), throughput, error rate and a status-code histogram. Payloads are
SYNTHETIC transactions from a seeded generator.

    API_KEY=... python -m ml.serving.http_load_test \\
        --base-url http://127.0.0.1:8000 --path /score \\
        --stages 1:300,4:600,16:1200,32:1200 --max-p95-ms 250 \\
        --json-out reports/load.json --md-out reports/load.md

Exit status is non-zero when any 5xx/transport error occurs, when the error
rate (non-2xx, excluding --allowed-status codes) exceeds --max-error-rate, or
when a stage's p95 exceeds --max-p95-ms. Numbers measure the machine the test
runs on (a shared CI runner in this repo); they are not a production SLA.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

SCOPE = "SYNTHETIC_LOAD_TEST_NOT_A_PRODUCTION_SLA"


@dataclass(frozen=True)
class Stage:
    concurrency: int
    requests: int


@dataclass
class StageResult:
    concurrency: int
    requests: int
    duration_s: float
    latencies_ms: List[float] = field(default_factory=list)
    statuses: Counter = field(default_factory=Counter)

    def summary(self, allowed_statuses: Iterable[int] = ()) -> Dict[str, object]:
        allowed = set(allowed_statuses)
        ok = sum(n for code, n in self.statuses.items() if isinstance(code, int) and 200 <= code < 300)
        server_errors = sum(
            n for code, n in self.statuses.items()
            if not isinstance(code, int) or code >= 500
        )
        errors = sum(
            n for code, n in self.statuses.items()
            if not (isinstance(code, int) and (200 <= code < 300 or code in allowed))
        )
        total = sum(self.statuses.values())
        return {
            "concurrency": self.concurrency,
            "requests": total,
            "ok_2xx": ok,
            "errors": errors,
            "server_or_transport_errors": server_errors,
            "error_rate": round(errors / total, 6) if total else 0.0,
            "statuses": {str(code): n for code, n in sorted(self.statuses.items(), key=lambda kv: str(kv[0]))},
            "p50_ms": percentile(self.latencies_ms, 50),
            "p95_ms": percentile(self.latencies_ms, 95),
            "p99_ms": percentile(self.latencies_ms, 99),
            "max_ms": round(max(self.latencies_ms), 3) if self.latencies_ms else None,
            "duration_s": round(self.duration_s, 3),
            "throughput_rps": round(total / self.duration_s, 1) if self.duration_s > 0 else None,
        }


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Nearest-rank percentile (no interpolation), rounded to microseconds."""
    if not values:
        return None
    if not 0 < pct <= 100:
        raise ValueError("percentile must be in (0, 100]")
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return round(ordered[rank - 1], 3)


def parse_stages(spec: str) -> List[Stage]:
    stages = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        concurrency, _, requests = part.partition(":")
        stage = Stage(int(concurrency), int(requests))
        if stage.concurrency < 1 or stage.requests < stage.concurrency:
            raise ValueError(f"invalid stage {part!r}: need concurrency >= 1 and requests >= concurrency")
        stages.append(stage)
    if not stages:
        raise ValueError("at least one stage is required")
    return stages


def legacy_transaction_payloads(seed: int = 7) -> Callable[[int], dict]:
    """Synthetic payloads for the legacy ``POST /score`` contract (unique transaction ids)."""
    rng = random.Random(seed)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def make(index: int) -> dict:
        return {
            "transaction_id": f"synthetic-load-{seed}-{index:07d}",
            "user_id": f"synthetic-user-{rng.randrange(500):04d}",
            "merchant_id": f"synthetic-merchant-{rng.randrange(80):03d}",
            "amount": round(rng.lognormvariate(4.0, 1.0), 2),
            "currency": "GBP",
            "device_id": f"synthetic-device-{rng.randrange(700):04d}",
            "ip_address": f"10.0.{rng.randrange(256)}.{rng.randrange(1, 255)}",
            "timestamp": (base + timedelta(minutes=rng.randrange(60 * 24 * 30))).isoformat(),
        }

    return make


async def run_stage(client, path: str, stage: Stage, payload_for: Callable[[int], dict],
                    start_index: int = 0) -> StageResult:
    result = StageResult(stage.concurrency, stage.requests, 0.0)
    next_index = 0

    async def worker() -> None:
        nonlocal next_index
        while next_index < stage.requests:
            index = next_index
            next_index += 1
            body = payload_for(start_index + index)
            started = time.perf_counter()
            try:
                response = await client.post(path, json=body)
                status = response.status_code
            except Exception as error:  # transport errors count as failures, never as latency
                result.statuses[f"transport:{type(error).__name__}"] += 1
                continue
            result.latencies_ms.append((time.perf_counter() - started) * 1000.0)
            result.statuses[status] += 1

    began = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(stage.concurrency)))
    result.duration_s = time.perf_counter() - began
    return result


async def run_load_test(*, base_url: str, path: str, stages: Sequence[Stage], headers: Dict[str, str],
                        payload_for: Callable[[int], dict], warmup: int = 20, timeout_s: float = 10.0,
                        transport=None) -> List[StageResult]:
    import httpx

    max_conn = max(stage.concurrency for stage in stages)
    limits = httpx.Limits(max_connections=max_conn, max_keepalive_connections=max_conn)
    async with httpx.AsyncClient(base_url=base_url, headers=headers, timeout=timeout_s,
                                 limits=limits, transport=transport) as client:
        for i in range(warmup):  # JIT/connection warm-up, not measured
            await client.post(path, json=payload_for(10_000_000 + i))
        results = []
        offset = 0
        for stage in stages:
            results.append(await run_stage(client, path, stage, payload_for, start_index=offset))
            offset += stage.requests
        return results


def evaluate(summaries: List[Dict[str, object]], *, max_error_rate: float,
             max_p95_ms: Optional[float], p95_gate_max_concurrency: Optional[int] = None) -> List[str]:
    """Return gate failures. Errors are gated at every stage; p95 only up to
    ``p95_gate_max_concurrency`` (beyond it a closed-loop test measures queueing
    on a saturated worker, which is reported but not gated)."""
    failures = []
    for s in summaries:
        label = f"concurrency {s['concurrency']}"
        if s["server_or_transport_errors"]:
            failures.append(f"{label}: {s['server_or_transport_errors']} server/transport errors")
        if s["error_rate"] > max_error_rate:
            failures.append(f"{label}: error rate {s['error_rate']} > {max_error_rate}")
        gated = p95_gate_max_concurrency is None or s["concurrency"] <= p95_gate_max_concurrency
        if gated and max_p95_ms is not None and s["p95_ms"] is not None and s["p95_ms"] > max_p95_ms:
            failures.append(f"{label}: p95 {s['p95_ms']} ms > {max_p95_ms} ms")
    return failures


def markdown_table(summaries: List[Dict[str, object]]) -> str:
    rows = [
        "| concurrency | requests | 2xx | errors | p50 ms | p95 ms | p99 ms | max ms | req/s | statuses |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in summaries:
        rows.append(
            f"| {s['concurrency']} | {s['requests']} | {s['ok_2xx']} | {s['errors']} | {s['p50_ms']} | "
            f"{s['p95_ms']} | {s['p99_ms']} | {s['max_ms']} | {s['throughput_rps']} | "
            f"`{json.dumps(s['statuses'])}` |"
        )
    return "\n".join(rows)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Rising-concurrency HTTP load test (synthetic payloads)")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--path", default="/score")
    parser.add_argument("--stages", default="1:300,4:600,16:1200,32:1200")
    parser.add_argument("--api-key-env", default="API_KEY", help="env var holding the X-API-Key value")
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--allowed-status", type=int, action="append", default=[],
                        help="non-2xx status that does not count as an error (e.g. 429 for a rate-limit run)")
    parser.add_argument("--max-error-rate", type=float, default=0.0)
    parser.add_argument("--max-p95-ms", type=float, default=None)
    parser.add_argument("--p95-gate-max-concurrency", type=int, default=None,
                        help="apply --max-p95-ms only to stages at or below this concurrency")
    parser.add_argument("--label", default="legacy POST /score")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--md-out", type=Path)
    args = parser.parse_args(argv)

    headers = {}
    if os.environ.get(args.api_key_env):
        headers["X-API-Key"] = os.environ[args.api_key_env]
    stages = parse_stages(args.stages)
    results = asyncio.run(run_load_test(
        base_url=args.base_url, path=args.path, stages=stages, headers=headers,
        payload_for=legacy_transaction_payloads(args.seed), warmup=args.warmup, timeout_s=args.timeout,
    ))
    summaries = [r.summary(args.allowed_status) for r in results]
    failures = evaluate(summaries, max_error_rate=args.max_error_rate, max_p95_ms=args.max_p95_ms,
                        p95_gate_max_concurrency=args.p95_gate_max_concurrency)
    report = {
        "scope": SCOPE,
        "label": args.label,
        "target": f"{args.base_url}{args.path}",
        "stages": summaries,
        "gates": {"max_error_rate": args.max_error_rate, "max_p95_ms": args.max_p95_ms,
                  "p95_gate_max_concurrency": args.p95_gate_max_concurrency,
                  "allowed_statuses": args.allowed_status},
        "passed": not failures,
        "failures": failures,
    }
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2))
    table = markdown_table(summaries)
    if args.md_out:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(table + "\n")
    print(table)
    for failure in failures:
        print(f"GATE FAILED: {failure}", file=sys.stderr)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
