"""Black-box end-to-end check: real monitor process, real Prometheus, real alert rules.

    python -m ml.drift.e2e prepare --rules infrastructure/prometheus/rules/graphguard-drift.rules.yml \
        --out .local/prom --target 127.0.0.1:8811 --for-seconds 6
    prometheus --config.file=.local/prom/prometheus.yml ...
    python -m ml.drift.e2e run --monitor http://127.0.0.1:8811 --prometheus http://127.0.0.1:9090 \
        --traffic .local/drift/e2e.jsonl --stable-events 1000 --monitor-pid 1234 --report e2e.json

`prepare` writes a Prometheus config and a copy of the production rules in
which every `for:` duration is scaled down to --for-seconds, so the run takes
minutes instead of hours. Expressions, labels and thresholds are unchanged;
the unscaled durations are covered by `promtool test rules`.

`run` phases:
  1. stable traffic: the window fills and no drift alert is pending or firing
  2. parity: the PSI Prometheus scraped equals the monitor's own report
  3. shifted traffic: the expected critical alerts fire; time-to-fire is measured
  4. redelivery: replaying a batch is counted as duplicates and moves nothing
  5. an event from another model fires GraphGuardDriftModelMismatch
  6. the monitor process is stopped and GraphGuardDriftMonitorDown fires
HTTP ingest and read latency (p50/p95/p99) are measured along the way.
SYNTHETIC ONLY, on a shared CI runner: latency numbers are not an SLA.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import sys
import time
from pathlib import Path

import httpx
import yaml

DRIFT_ALERTS = {"GraphGuardScoreDriftCritical", "GraphGuardScoreDriftWarning", "GraphGuardFeatureDriftCritical"}


def prepare(rules: Path, out: Path, target: str, for_seconds: int, interval_seconds: int) -> None:
    out.mkdir(parents=True, exist_ok=True)
    doc = yaml.safe_load(rules.read_text())
    for group in doc["groups"]:
        for rule in group["rules"]:
            if "for" in rule:
                rule["for"] = f"{for_seconds}s"
    (out / "graphguard-drift.rules.yml").write_text(yaml.safe_dump(doc, sort_keys=False))
    config = {
        "global": {"scrape_interval": f"{interval_seconds}s", "evaluation_interval": f"{interval_seconds}s"},
        "rule_files": ["graphguard-drift.rules.yml"],
        "scrape_configs": [{"job_name": "graphguard-drift-monitor", "metrics_path": "/metrics",
                            "static_configs": [{"targets": [target]}]}],
    }
    (out / "prometheus.yml").write_text(yaml.safe_dump(config, sort_keys=False))


def percentiles(samples_ms: list[float]) -> dict:
    ordered = sorted(samples_ms)

    def q(p):
        return round(ordered[min(len(ordered) - 1, max(0, math.ceil(p * len(ordered)) - 1))], 3)

    return {"n": len(ordered), "p50_ms": q(0.50), "p95_ms": q(0.95), "p99_ms": q(0.99), "max_ms": round(ordered[-1], 3)}


class Harness:
    def __init__(self, monitor: str, prometheus: str, api_key: str, *, timeout: float):
        self.monitor = httpx.Client(base_url=monitor, headers={"X-API-Key": api_key}, timeout=10)
        self.prom = httpx.Client(base_url=prometheus, timeout=10)
        self.timeout = timeout
        self.post_ms: list[float] = []
        self.log: list[str] = []

    def say(self, text: str) -> None:
        print(text, flush=True)
        self.log.append(text)

    def post(self, events: list[dict]) -> dict:
        started = time.perf_counter()
        response = self.monitor.post("/v1/score-events", json={"events": events})
        self.post_ms.append((time.perf_counter() - started) * 1000)
        response.raise_for_status()
        return response.json()

    def send(self, events: list[dict], batch: int) -> dict:
        totals = {"accepted": 0, "duplicate": 0, "rejected": 0, "model_mismatch": 0}
        for i in range(0, len(events), batch):
            for key, value in self.post(events[i:i + batch]).items():
                totals[key] += value
        return totals

    def alerts(self) -> list[dict]:
        response = self.prom.get("/api/v1/alerts")
        response.raise_for_status()
        return response.json()["data"]["alerts"]

    def query(self, expr: str) -> list[dict]:
        response = self.prom.get("/api/v1/query", params={"query": expr})
        response.raise_for_status()
        return response.json()["data"]["result"]

    def wait_for(self, description: str, predicate, *, timeout: float | None = None):
        deadline = time.monotonic() + (timeout or self.timeout)
        started = time.monotonic()
        while time.monotonic() < deadline:
            try:
                value = predicate()
            except httpx.TransportError:
                value = None  # the process may still be starting: keep polling until the deadline
            if value:
                elapsed = round(time.monotonic() - started, 2)
                self.say(f"ok: {description} after {elapsed}s")
                return value, elapsed
            time.sleep(0.5)
        raise AssertionError(f"timed out waiting for: {description}; alerts now: {json.dumps(self.alerts())[:2000]}")

    def firing(self, name: str, **labels) -> list[dict]:
        return [a for a in self.alerts() if a["labels"].get("alertname") == name and a["state"] == "firing"
                and all(a["labels"].get(k) == v for k, v in labels.items())]


def run(args) -> dict:
    events = [json.loads(line) for line in args.traffic.read_text().splitlines() if line.strip()]
    stable, shifted = events[:args.stable_events], events[args.stable_events:]
    h = Harness(args.monitor, args.prometheus, args.api_key, timeout=args.timeout)
    result: dict = {"scope": "SYNTHETIC ONLY; shared CI runner; scaled for: durations (see prepare)",
                    "for_seconds": args.for_seconds, "events": len(events)}

    h.wait_for("monitor healthy", lambda: h.monitor.get("/healthz").status_code == 200)
    h.wait_for("Prometheus scraping the monitor", lambda: any(
        r["value"][1] == "1" for r in h.query('up{job="graphguard-drift-monitor"}')))
    unauth = httpx.post(f"{args.monitor}/v1/score-events", json={"events": stable[:1]}, timeout=10)
    assert unauth.status_code == 401, unauth.status_code
    result["unauthenticated_post_status"] = unauth.status_code

    # 1. Stable traffic: the window fills, nothing drifts.
    started = time.perf_counter()
    totals = h.send(stable, args.batch)
    stable_seconds = time.perf_counter() - started
    assert totals["accepted"] == len(stable), totals
    report = h.monitor.get("/v1/drift").json()
    assert report["status"] == "ready", report["status"]
    h.say(f"stable phase: {totals}, score PSI {report['score_psi']:.4f}, overall {report['overall_level']}")
    quiet_for = args.for_seconds * 2 + args.interval * 3
    time.sleep(quiet_for)
    noisy = [a for a in h.alerts() if a["labels"]["alertname"] in DRIFT_ALERTS]
    assert not noisy, f"drift alerts on stable traffic: {noisy}"
    h.say(f"ok: no drift alert pending or firing {quiet_for}s after the stable window filled")
    result["stable"] = {"events": len(stable), "score_psi": report["score_psi"], "overall_level": report["overall_level"],
                        "top_feature": report["top_feature"], "top_feature_psi": report["top_feature_psi"],
                        "quiet_seconds": quiet_for, "ingest_events_per_second": round(len(stable) / stable_seconds, 1)}

    # 2. Parity: what Prometheus scraped is what the monitor computed.
    def scraped_score_psi():
        rows = h.query('graphguard_drift_psi{signal="score"}')
        return rows and float(rows[0]["value"][1])

    time.sleep(args.interval * 2)
    scraped = scraped_score_psi()
    assert abs(scraped - report["score_psi"]) < 1e-9, (scraped, report["score_psi"])
    result["parity"] = {"monitor_score_psi": report["score_psi"], "prometheus_score_psi": scraped}
    h.say("ok: Prometheus score PSI equals the monitor report")

    # 3. Shifted traffic: expected critical alerts fire.
    started = time.perf_counter()
    totals = h.send(shifted, args.batch)
    shifted_seconds = time.perf_counter() - started
    sent_at = time.monotonic()
    report = h.monitor.get("/v1/drift").json()
    h.say(f"shift phase: {totals}, score PSI {report['score_psi']:.4f}, top feature {report['top_feature']} "
          f"{report['top_feature_psi']:.4f}, overall {report['overall_level']}")
    fired = {}
    for expectation in args.expect:
        name, _, signal_name = expectation.partition(":")
        labels = {"signal": signal_name} if signal_name else {}
        alerts, _ = h.wait_for(f"{expectation} firing", lambda: h.firing(name, **labels))
        fired[expectation] = {"seconds_after_last_batch": round(time.monotonic() - sent_at, 2),
                              "value": alerts[0].get("value"), "labels": alerts[0]["labels"]}
    result["shift"] = {"events": len(shifted), "score_psi": report["score_psi"], "top_feature": report["top_feature"],
                       "top_feature_psi": report["top_feature_psi"], "overall_level": report["overall_level"],
                       "fired": fired, "ingest_events_per_second": round(len(shifted) / shifted_seconds, 1),
                       "firing_drift_alerts": sorted({f"{a['labels']['alertname']}:{a['labels'].get('signal', '')}"
                                                      for a in h.alerts() if a["state"] == "firing"
                                                      and a["labels"]["alertname"] in DRIFT_ALERTS})}

    # 4. Redelivery is idempotent.
    before = h.monitor.get("/v1/drift").json()
    again = h.post(shifted[-args.batch:])
    after = h.monitor.get("/v1/drift").json()
    assert again["duplicate"] == len(shifted[-args.batch:]) and again["accepted"] == 0, again
    assert after["score_psi"] == before["score_psi"] and after["window_events"] == before["window_events"]
    result["redelivery"] = again
    h.say(f"ok: redelivered batch counted as duplicates {again}")

    # 5. Events from another model are excluded and alert.
    foreign = [dict(e, event_id=f"foreign-{i}", model_sha256="0" * 64) for i, e in enumerate(shifted[:5])]
    mismatch = h.post(foreign)
    assert mismatch["model_mismatch"] == 5, mismatch
    h.wait_for("GraphGuardDriftModelMismatch firing", lambda: h.firing("GraphGuardDriftModelMismatch"))
    result["model_mismatch"] = mismatch

    # Read latency, measured before the monitor is stopped.
    read_ms = []
    for _ in range(args.read_requests):
        t0 = time.perf_counter()
        assert h.monitor.get("/v1/drift").status_code == 200
        read_ms.append((time.perf_counter() - t0) * 1000)
    result["latency"] = {"post_batch": percentiles(h.post_ms), "post_batch_size": args.batch,
                         "get_drift": percentiles(read_ms)}

    # 6. Monitor down.
    if args.monitor_pid:
        os.kill(args.monitor_pid, signal.SIGTERM)
        _, elapsed = h.wait_for("GraphGuardDriftMonitorDown firing", lambda: h.firing("GraphGuardDriftMonitorDown"))
        result["monitor_down"] = {"seconds_to_fire": elapsed}
    result["log"] = h.log
    return result


def markdown(result: dict) -> str:
    lat = result["latency"]
    lines = [
        "### Drift monitor end to end (real Prometheus, production rules with scaled `for:`)", "",
        f"- Stable: {result['stable']['events']} events, score PSI {result['stable']['score_psi']:.4f}, "
        f"no drift alert for {result['stable']['quiet_seconds']}s after the window filled.",
        f"- Prometheus scraped score PSI = monitor report ({result['parity']['prometheus_score_psi']:.6f}).",
        f"- Shift: {result['shift']['events']} events, score PSI {result['shift']['score_psi']:.4f}, "
        f"top feature `{result['shift']['top_feature']}` ({result['shift']['top_feature_psi']:.4f}).",
    ]
    for name, fired in result["shift"]["fired"].items():
        lines.append(f"  - `{name}` firing {fired['seconds_after_last_batch']}s after the last batch")
    lines += [
        f"- Firing drift alerts: {', '.join(result['shift']['firing_drift_alerts'])}",
        f"- Redelivered batch: {result['redelivery']}",
        f"- Foreign-model events: {result['model_mismatch']} and `GraphGuardDriftModelMismatch` fired",
    ]
    if "monitor_down" in result:
        lines.append(f"- Monitor stopped: `GraphGuardDriftMonitorDown` fired after {result['monitor_down']['seconds_to_fire']}s")
    lines += ["", "| HTTP | n | p50 ms | p95 ms | p99 ms |", "| --- | --- | --- | --- | --- |",
              f"| POST /v1/score-events ({lat['post_batch_size']} events) | {lat['post_batch']['n']} | "
              f"{lat['post_batch']['p50_ms']} | {lat['post_batch']['p95_ms']} | {lat['post_batch']['p99_ms']} |",
              f"| GET /v1/drift | {lat['get_drift']['n']} | {lat['get_drift']['p50_ms']} | "
              f"{lat['get_drift']['p95_ms']} | {lat['get_drift']['p99_ms']} |",
              "", f"Ingest throughput over HTTP: {result['stable']['ingest_events_per_second']} events/s (stable phase). "
              "Synthetic data, shared runner, one uvicorn worker: not an SLA."]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Drift monitor end-to-end check")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--rules", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--for-seconds", type=int, default=6)
    p.add_argument("--interval", type=int, default=2)
    r = sub.add_parser("run")
    r.add_argument("--monitor", required=True)
    r.add_argument("--prometheus", required=True)
    r.add_argument("--traffic", type=Path, required=True)
    r.add_argument("--stable-events", type=int, required=True)
    r.add_argument("--expect", action="append", required=True,
                   help="alertname or alertname:signal that must fire on the shifted traffic")
    r.add_argument("--batch", type=int, default=100)
    r.add_argument("--for-seconds", type=int, default=6)
    r.add_argument("--interval", type=int, default=2)
    r.add_argument("--read-requests", type=int, default=300)
    r.add_argument("--timeout", type=float, default=90)
    r.add_argument("--monitor-pid", type=int)
    r.add_argument("--report", type=Path, required=True)
    r.add_argument("--markdown", type=Path)
    args = parser.parse_args(argv)
    if args.command == "prepare":
        prepare(args.rules, args.out, args.target, args.for_seconds, args.interval)
        return 0
    args.api_key = os.environ.get("GRAPHGUARD_DRIFT_API_KEY", "")
    if not re.fullmatch(r".{24,}", args.api_key):
        print("GRAPHGUARD_DRIFT_API_KEY must be set", file=sys.stderr)
        return 2
    result = run(args)
    args.report.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    text = markdown(result)
    if args.markdown:
        args.markdown.write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
