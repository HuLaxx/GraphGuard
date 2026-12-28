"""Real-HTTP check of the performance monitor: contract, parity, idempotency, latency.

  python -m ml.performance.http_check --workspace .local/performance --base-url http://127.0.0.1:8821 \
         --report .local/performance/http.json --markdown .local/performance/http.md

Replays one held-out stream (scenario benign_lookalike) into a running server, with its
timestamps rebased so that "now" is 20 days after the change: by then the precision
window is fully post-change and the monitor must report CRITICAL. The same rebased data
goes through the in-process evaluator, and the counts must match exactly.

Latency is measured from a single client against one uvicorn worker on a shared CI
runner. SYNTHETIC data; it is not an SLA.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx
from prometheus_client.parser import text_string_to_metric_families

from .monitor import DAY_MS, evaluate, load_policy
from .pipeline import load_streams
from .simulate import label_events, scenario_labels, served
from .store import PerformanceStore

SCENARIO = "benign_lookalike"
NOW_AFTER_CHANGE_DAYS = 20


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q / 100 * (len(ordered) - 1))))]


def latency(values: list[float]) -> dict:
    return {"n": len(values), "p50_ms": pct(values, 50), "p95_ms": pct(values, 95), "p99_ms": pct(values, 99),
            "mean_ms": statistics.fmean(values)}


def wait_ready(client: httpx.Client, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if client.get("/healthz").status_code == 200:
                return
        except httpx.TransportError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError("server did not become healthy")
        time.sleep(0.25)


def run(workspace: Path, base_url: str, api_key: str) -> dict:
    policy = load_policy()
    reference = json.loads((workspace / "reference.json").read_text())
    champion = json.loads((workspace / "champion.json").read_text())
    sim = policy["simulation"]
    seed = sim["evaluation_seeds"][0]
    stream = load_streams(workspace, champion, [seed], sim["stream_events"], jobs=1)[seed]
    change_ms = stream[sim["change_at_event"]]["scored_at_ms"]
    truth = scenario_labels(stream, policy["scenarios"][SCENARIO], seed=seed, name=SCENARIO,
                            change_at=sim["change_at_event"])
    now = int(time.time() * 1000)
    shift = now - (change_ms + NOW_AFTER_CHANGE_DAYS * DAY_MS)
    scores = [dict(e, scored_at_ms=e["scored_at_ms"] + shift) for e in served(stream, sim, reference["model_sha256"])]
    scores = [e for e in scores if e["scored_at_ms"] <= now]
    labels = [dict(lab, labelled_at_ms=lab["labelled_at_ms"] + shift) for lab in label_events(stream, truth, sim, seed=seed)]
    labels = [lab for lab in labels if lab["labelled_at_ms"] <= now]

    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "passed": bool(ok), "detail": detail})
        print(("PASS " if ok else "FAIL ") + name + (f": {detail}" if detail else ""), flush=True)

    key = {"X-API-Key": api_key}
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        wait_ready(client)
        # -- contract: auth and validation without echo ------------------------------
        sample = scores[0]
        check("no key -> 401", client.post("/v1/scores", json={"events": [sample]}).status_code == 401)
        check("wrong key -> 401", client.post("/v1/scores", json={"events": [sample]},
                                              headers={"X-API-Key": "x" * 32}).status_code == 401)
        check("report needs key -> 401", client.get("/v1/performance").status_code == 401)
        marker = "ECHO-MARKER-7f3a"
        bad_cases = {
            "score > 1": [dict(sample, score=1.5)],
            "score as bool": [dict(sample, score=True)],
            "unknown field": [dict(sample, secret=marker)],
            "bad event_id": [dict(sample, event_id=marker + " <script>")],
            "future scored_at": [dict(sample, scored_at_ms=now + 3_600_000)],
        }
        for name, events in bad_cases.items():
            r = client.post("/v1/scores", json={"events": events}, headers=key)
            check(f"{name} -> 422 without echo", r.status_code == 422 and marker not in r.text, f"HTTP {r.status_code}")
        r = client.post("/v1/scores", content=b'{"events":[{"score": NaN}]}',
                        headers={**key, "content-type": "application/json"})
        check("NaN -> 422", r.status_code == 422, f"HTTP {r.status_code}")
        r = client.post("/v1/scores", json={"events": [sample] * 1001}, headers=key)
        check("1001 events -> 422", r.status_code == 422, f"HTTP {r.status_code}")
        r = client.post("/v1/labels", json={"labels": [dict(labels[0], source="twitter")]}, headers=key)
        check("unknown label source -> 422", r.status_code == 422, f"HTTP {r.status_code}")

        # -- ingest the replay (timed) ---------------------------------------------
        ingest_ms, t0 = [], time.perf_counter()
        for i in range(0, len(scores), 500):
            s = time.perf_counter()
            r = client.post("/v1/scores", json={"events": scores[i:i + 500]}, headers=key)
            ingest_ms.append((time.perf_counter() - s) * 1000)
            r.raise_for_status()
        for i in range(0, len(labels), 500):
            r = client.post("/v1/labels", json={"labels": labels[i:i + 500]}, headers=key)
            r.raise_for_status()
        replay_s = time.perf_counter() - t0
        report = client.get("/v1/performance", headers=key).json()
        check("ingest counts", report["ingest"]["scores"] == len(scores)
              and report["ingest"]["labels_analyst"] + report["ingest"]["labels_chargeback"] == len(labels),
              f"{report['ingest']}")

        # -- idempotency: the same batches again change nothing ----------------------
        r1 = client.post("/v1/scores", json={"events": scores[:500]}, headers=key).json()
        r2 = client.post("/v1/labels", json={"labels": labels[:500]}, headers=key).json()
        again = client.get("/v1/performance", params={"as_of_ms": report["as_of_ms"]}, headers=key).json()
        check("redelivered scores are duplicates", r1["duplicate"] == len(scores[:500]) and r1["new"] == 0, json.dumps(r1))
        check("redelivered labels are duplicates", r2["duplicate"] == len(labels[:500]) and r2["new"] == 0, json.dumps(r2))
        check("report unchanged by redelivery", again["metrics"] == report["metrics"])

        # -- parity with the in-process evaluator on the same data --------------------
        local = PerformanceStore()
        local.add_scores(scores)
        local.add_labels(labels)
        expected = evaluate(local, as_of_ms=report["as_of_ms"], reference=reference, policy=policy)
        local.close()
        same = all(expected["metrics"][m][k] == report["metrics"][m][k]
                   for m in ("precision", "recall") for k in ("successes", "n", "status"))
        check("HTTP report equals in-process evaluation", same,
              ", ".join(f"{m} {report['metrics'][m]['successes']}/{report['metrics'][m]['n']} "
                        f"{report['metrics'][m]['status']}" for m in ("precision", "recall")))
        check(f"precision CRITICAL {NOW_AFTER_CHANGE_DAYS} days after a precision collapse",
              report["metrics"]["precision"]["status"] == "critical", report["metrics"]["precision"]["reason"])
        check("analyst feed not stale", not report["label_feeds"]["analyst"]["stale"])

        # -- /metrics agrees with the report -------------------------------------------
        text = client.get("/metrics").text
        families = {f.name: f for f in text_string_to_metric_families(text)}
        status = {s.labels["metric"]: s.value for s in families["graphguard_perf_metric_status"].samples}
        values = {s.labels["metric"]: s.value for s in families["graphguard_perf_metric_value"].samples}
        check("/metrics status matches report", status.get("precision") == 2.0, f"{status}")
        check("/metrics value matches report",
              abs(values["precision"] - report["metrics"]["precision"]["value"]) < 1e-12,
              f"{values['precision']:.6f}")

        # -- latency: fresh events outside every window, so the report is not disturbed --
        old = now - 400 * DAY_MS
        post_scores, post_labels, get_report, get_metrics = [], [], [], []
        for i in range(300):
            batch = [{"event_id": f"bench-{i}-{j}", "scored_at_ms": old + i * 1000 + j, "score": 0.5,
                      "flagged": j % 2 == 0, "model_sha256": reference["model_sha256"]} for j in range(100)]
            s = time.perf_counter()
            client.post("/v1/scores", json={"events": batch}, headers=key).raise_for_status()
            post_scores.append((time.perf_counter() - s) * 1000)
            lab = [{"event_id": f"bench-{i}-{j}", "source": "analyst", "label": j % 2,
                    "labelled_at_ms": old + i * 1000 + j + 60_000} for j in range(100)]
            s = time.perf_counter()
            client.post("/v1/labels", json={"labels": lab}, headers=key).raise_for_status()
            post_labels.append((time.perf_counter() - s) * 1000)
            s = time.perf_counter()
            client.get("/v1/performance", headers=key).raise_for_status()
            get_report.append((time.perf_counter() - s) * 1000)
            if i % 3 == 0:
                s = time.perf_counter()
                client.get("/metrics").raise_for_status()
                get_metrics.append((time.perf_counter() - s) * 1000)
        after = client.get("/v1/performance", params={"as_of_ms": report["as_of_ms"]}, headers=key).json()
        check("benchmark traffic outside the windows leaves the report unchanged",
              after["metrics"] == report["metrics"])

    return {
        "scenario": SCENARIO, "seed": seed, "now_after_change_days": NOW_AFTER_CHANGE_DAYS,
        "replayed_scores": len(scores), "replayed_labels": len(labels),
        "replay_seconds": replay_s, "replay_events_per_second": (len(scores) + len(labels)) / replay_s,
        "report": {m: {k: report["metrics"][m][k] for k in ("status", "value", "successes", "n", "upper_critical", "floor")}
                   for m in ("precision", "recall")},
        "latency": {"POST /v1/scores (100 events)": latency(post_scores),
                    "POST /v1/labels (100 labels)": latency(post_labels),
                    "GET /v1/performance": latency(get_report),
                    "GET /metrics": latency(get_metrics),
                    "POST /v1/scores (500 events, replay)": latency(ingest_ms)},
        "checks": checks, "passed": all(c["passed"] for c in checks),
    }


def markdown(result: dict) -> str:
    p = result["report"]["precision"]
    lines = [f"### Real HTTP check: {'PASSED' if result['passed'] else 'FAILED'}", "",
             f"Replayed {result['replayed_scores']} scores and {result['replayed_labels']} labels "
             f"(seed {result['seed']}, `{result['scenario']}`, now = change + {result['now_after_change_days']} days) "
             f"at {result['replay_events_per_second']:,.0f} events/s. Precision "
             f"**{p['status'].upper()}**: {p['successes']}/{p['n']} = {p['value']:.3f}, 99.5% upper bound "
             f"{p['upper_critical']:.3f} < floor {p['floor']:.3f}. "
             f"**{sum(c['passed'] for c in result['checks'])}/{len(result['checks'])}** contract checks passed.", "",
             "| Endpoint (1 uvicorn worker, shared runner, not an SLA) | n | p50 ms | p95 ms | p99 ms |",
             "| --- | --- | --- | --- | --- |"]
    for name, lat in result["latency"].items():
        lines.append(f"| {name} | {lat['n']} | {lat['p50_ms']:.2f} | {lat['p95_ms']:.2f} | {lat['p99_ms']:.2f} |")
    failed = [c for c in result["checks"] if not c["passed"]]
    if failed:
        lines += ["", "Failed checks:"] + [f"- {c['check']}: {c['detail']}" for c in failed]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--markdown", type=Path)
    args = parser.parse_args(argv)
    key = os.environ.get("GRAPHGUARD_PERF_API_KEY", "")
    result = run(args.workspace, args.base_url, key)
    text = markdown(result)
    print(text)
    if args.report:
        args.report.write_text(json.dumps(result, indent=2) + "\n")
    if args.markdown:
        args.markdown.write_text(text)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
