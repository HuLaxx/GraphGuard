"""Delayed-label performance monitoring: store, evaluator, simulator, gate and service.

Fast tests on hand-built data. The full synthetic gate runs in its own CI step
(.github/workflows/performance-monitoring.yml).
"""
from __future__ import annotations

import copy
import hashlib
import json
import random
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ml.performance import monitor, pipeline, service, simulate
from ml.performance.monitor import (
    DAY_MS,
    HOUR_MS,
    canonical_sha256,
    classify,
    evaluate,
    load_policy,
    validate_reference,
    wilson_interval,
)
from ml.performance.store import PerformanceStore

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "infrastructure" / "prometheus" / "rules" / "graphguard-performance.rules.yml"
MODEL = "a" * 64
OTHER = "b" * 64
T0 = 1_767_225_600_000  # 2026-01-01T00:00:00Z
KEY = "unit-test-key-0123456789"


@pytest.fixture()
def policy() -> dict:
    return load_policy()


def make_reference(policy: dict, precision: float = 0.6, recall: float = 0.8, model: str = MODEL) -> dict:
    ref = {"model_sha256": model, "policy_sha256": canonical_sha256(policy), "precision": precision,
           "recall": recall, "threshold": 0.5}
    ref["content_sha256"] = canonical_sha256(ref)
    return ref


def score(i: int, t: int, flagged: bool, model: str = MODEL, value: float | None = None) -> dict:
    return {"event_id": f"e{i}", "scored_at_ms": t, "score": value if value is not None else (0.9 if flagged else 0.1),
            "flagged": flagged, "model_sha256": model}


# -- Wilson and classification ---------------------------------------------------------------
def test_wilson_known_values_and_edges():
    lo, hi = wilson_interval(5, 10, 1.96)
    assert lo == pytest.approx(0.2366, abs=1e-4) and hi == pytest.approx(0.7634, abs=1e-4)
    assert wilson_interval(0, 0, 1.96) == (0.0, 1.0)
    lo, hi = wilson_interval(0, 50, 2.576)
    assert lo == 0.0 and 0 < hi < 0.15
    lo, hi = wilson_interval(50, 50, 2.576)
    assert hi == 1.0 and lo > 0.85
    with pytest.raises(ValueError):
        wilson_interval(11, 10, 1.96)


@pytest.mark.parametrize("k,n,coverage,expected", [
    (5, 10, 1.0, "insufficient"),    # too few labelled cases
    (30, 50, 0.5, "insufficient"),   # too many flagged cases without a verdict
    (30, 50, None, "insufficient"),  # no flagged cases at all
    (30, 50, 1.0, "ok"),
    (20, 50, 1.0, "warning"),        # 95% bound 0.516 < floor 0.55 <= 99.5% bound 0.580
    (17, 50, 1.0, "critical"),       # 99.5% bound 0.522 < floor 0.55
])
def test_classify_statuses(policy, k, n, coverage, expected):
    result = classify(k, n, 0.6, policy, min_labelled=20, coverage=coverage)
    assert result["status"] == expected
    assert result["status_code"] == monitor.STATUS_CODE[expected]
    assert result["floor"] == pytest.approx(0.6 - policy["margin"])
    assert result["upper_critical"] >= result["upper_warning"]


# -- store: idempotency, point in time, ordering ---------------------------------------------
def test_scores_are_idempotent_and_first_write_wins():
    store = PerformanceStore()
    assert store.add_scores([score(1, T0, True)]) == {"new": 1, "duplicate": 0, "conflict": 0}
    assert store.add_scores([score(1, T0, True)]) == {"new": 0, "duplicate": 1, "conflict": 0}
    assert store.add_scores([score(1, T0, False)]) == {"new": 0, "duplicate": 0, "conflict": 1}
    w = store.window(lo_ms=T0 - 1, hi_ms=T0, as_of_ms=T0, model_sha256=MODEL)
    assert w.flagged == 1  # the served decision is the one measured


def test_labels_append_revisions_and_detect_conflicts():
    store = PerformanceStore()
    base = {"event_id": "e1", "source": "analyst", "label": 1, "labelled_at_ms": T0}
    assert store.add_labels([base])["new"] == 1
    assert store.add_labels([base])["duplicate"] == 1
    assert store.add_labels([dict(base, label=0)])["conflict"] == 1
    assert store.add_labels([dict(base, label=0, labelled_at_ms=T0 + HOUR_MS)])["revision"] == 1
    assert store.counts(MODEL)["labels_analyst"] == 2


def test_bad_label_batch_is_rolled_back():
    store = PerformanceStore()
    good = {"event_id": "e1", "source": "analyst", "label": 1, "labelled_at_ms": T0}
    with pytest.raises(ValueError):
        store.add_labels([good, dict(good, event_id="e2", source="twitter")])
    assert store.counts(MODEL)["labels_analyst"] == 0


def test_point_in_time_labels_and_chargeback_precedence():
    store = PerformanceStore()
    store.add_scores([score(1, T0, True), score(2, T0, False)])
    store.add_labels([
        {"event_id": "e1", "source": "analyst", "label": 1, "labelled_at_ms": T0 + 2 * HOUR_MS},
        {"event_id": "e1", "source": "analyst", "label": 0, "labelled_at_ms": T0 + 10 * DAY_MS},  # revision
        {"event_id": "e2", "source": "analyst", "label": 0, "labelled_at_ms": T0 + HOUR_MS},
        {"event_id": "e2", "source": "chargeback", "label": 1, "labelled_at_ms": T0 + 20 * DAY_MS},
    ])
    early = store.window(lo_ms=T0 - 1, hi_ms=T0, as_of_ms=T0 + 5 * DAY_MS, model_sha256=MODEL)
    assert (early.true_positive, early.false_positive, early.false_negative) == (1, 0, 0)
    late = store.window(lo_ms=T0 - 1, hi_ms=T0, as_of_ms=T0 + 30 * DAY_MS, model_sha256=MODEL)
    assert (late.true_positive, late.false_positive, late.false_negative) == (0, 1, 1)
    with pytest.raises(ValueError):
        store.window(lo_ms=T0 - 1, hi_ms=T0 + DAY_MS, as_of_ms=T0, model_sha256=MODEL)


def test_ingest_order_does_not_change_results(policy):
    rng = random.Random(3)
    scores = [score(i, T0 + i * HOUR_MS, rng.random() < 0.3) for i in range(400)]
    labels = [{"event_id": s["event_id"], "source": "analyst" if s["flagged"] else "chargeback",
               "label": int(rng.random() < 0.5) if s["flagged"] else 1,
               "labelled_at_ms": s["scored_at_ms"] + rng.randrange(1, 40) * DAY_MS // 4}
              for s in scores if s["flagged"] or rng.random() < 0.1]
    ref = make_reference(policy)
    as_of = T0 + 80 * DAY_MS
    a = PerformanceStore()
    a.add_scores(scores)
    a.add_labels(labels)
    b = PerformanceStore()
    shuffled = labels[:]
    rng.shuffle(shuffled)
    b.add_labels(shuffled)  # labels before their scores: joined once the scores arrive
    b.add_scores(list(reversed(scores)))
    assert evaluate(a, as_of_ms=as_of, reference=ref, policy=policy) == evaluate(b, as_of_ms=as_of, reference=ref, policy=policy)


def test_persistent_store_survives_reopen(tmp_path):
    path = str(tmp_path / "perf.sqlite3")
    store = PerformanceStore(path)
    store.add_scores([score(1, T0, True)])
    store.close()
    again = PerformanceStore(path)
    assert again.counts(MODEL)["scores"] == 1


# -- evaluator ---------------------------------------------------------------------------------
def _populate(store: PerformanceStore, *, days: int, fraud_flag_rate: float, seed: int = 1, model: str = MODEL):
    """Hourly traffic: 15% fraud; analysts label every flag within 6h; chargebacks after 10 days."""
    rng = random.Random(seed)
    scores, labels = [], []
    for i in range(days * 24):
        t = T0 + i * HOUR_MS
        fraud = rng.random() < 0.15
        flagged = rng.random() < (fraud_flag_rate if fraud else 0.05)
        scores.append(score(i, t, flagged, model=model))
        if flagged:
            labels.append({"event_id": f"e{i}", "source": "analyst", "label": int(fraud), "labelled_at_ms": t + 6 * HOUR_MS})
        elif fraud:
            labels.append({"event_id": f"e{i}", "source": "chargeback", "label": 1, "labelled_at_ms": t + 10 * DAY_MS})
    store.add_scores(scores)
    store.add_labels(labels)


def test_evaluate_ok_and_critical(policy):
    healthy = PerformanceStore()
    _populate(healthy, days=120, fraud_flag_rate=0.8)
    ref = make_reference(policy, precision=0.7, recall=0.8)
    report = evaluate(healthy, as_of_ms=T0 + 120 * DAY_MS, reference=ref, policy=policy)
    assert report["metrics"]["precision"]["status"] == "ok"
    assert report["metrics"]["recall"]["status"] == "ok"
    assert report["overall"] == "ok"
    assert report["label_feeds"]["analyst"]["stale"] is False

    broken = PerformanceStore()
    _populate(broken, days=120, fraud_flag_rate=0.2)
    report = evaluate(broken, as_of_ms=T0 + 120 * DAY_MS, reference=ref, policy=policy)
    assert report["metrics"]["recall"]["status"] == "critical"
    assert report["overall"] == "critical"


def test_scores_from_another_model_are_excluded(policy):
    store = PerformanceStore()
    _populate(store, days=120, fraud_flag_rate=0.8, model=OTHER)
    report = evaluate(store, as_of_ms=T0 + 120 * DAY_MS, reference=make_reference(policy), policy=policy)
    assert report["windows"]["precision"]["events"] == 0
    assert report["overall"] == "insufficient"
    assert store.counts(MODEL)["scores_other_model"] == 120 * 24


def test_label_staleness(policy):
    store = PerformanceStore()
    ref = make_reference(policy)
    assert evaluate(store, as_of_ms=T0, reference=ref, policy=policy)["label_feeds"]["analyst"]["staleness_seconds"] is None
    store.add_labels([{"event_id": "x", "source": "analyst", "label": 1, "labelled_at_ms": T0}])
    feed = evaluate(store, as_of_ms=T0 + 71 * HOUR_MS, reference=ref, policy=policy)["label_feeds"]["analyst"]
    assert feed["stale"] is False and feed["staleness_seconds"] == 71 * 3600
    assert evaluate(store, as_of_ms=T0 + 73 * HOUR_MS, reference=ref, policy=policy)["label_feeds"]["analyst"]["stale"]


# -- policy and reference guards ---------------------------------------------------------------
def test_policy_guards(policy, tmp_path):
    def broken(mutate):
        p = copy.deepcopy(policy)
        mutate(p)
        path = tmp_path / "p.json"
        path.write_text(json.dumps(p))
        with pytest.raises(ValueError):
            load_policy(path)

    broken(lambda p: p.pop("margin"))
    broken(lambda p: p.update(z_warning=3.0))
    broken(lambda p: p["metrics"]["precision"].update(window_days=0))
    # The lesson from the first gate run: windows must outlast the label delays.
    broken(lambda p: p["metrics"]["recall"].update(maturity_days=30))
    broken(lambda p: p["metrics"]["precision"].update(maturity_days=1))


def test_reference_guards(policy):
    ref = make_reference(policy)
    validate_reference(ref, policy)
    tampered = dict(ref, precision=0.1)
    with pytest.raises(ValueError, match="edited"):
        validate_reference(tampered, policy)
    other_policy = dict(policy, margin=0.2)
    with pytest.raises(ValueError, match="different performance policy"):
        validate_reference(ref, other_policy)
    for bad in (make_reference(policy, precision=0.0), make_reference(policy, model="abc")):
        with pytest.raises(ValueError):
            validate_reference(bad, policy)


# -- simulator ---------------------------------------------------------------------------------
def synthetic_stream(seed: int, n: int = 3000) -> list[dict]:
    """Stand-in for score_stream with no generator: 12% fraud, about 80% recall at about 7% FPR."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        fraud = int(rng.random() < 0.12)
        p = rng.uniform(0.5, 1.0) if rng.random() < (0.8 if fraud else 0.07) else rng.uniform(0.0, 0.5)
        out.append({"event_id": f"seed{seed}-{i:06d}", "scored_at_ms": T0 + i * HOUR_MS, "score": p,
                    "flagged": p > 0.5, "label": fraud})
    return out


def test_scenarios_only_change_labels_after_the_change(policy):
    stream = synthetic_stream(1)
    c = policy["simulation"]["change_at_event"]
    for name, spec in policy["scenarios"].items():
        truth = simulate.scenario_labels(stream, spec, seed=1, name=name, change_at=c)
        assert truth[:c] == [e["label"] for e in stream[:c]]
    up = simulate.scenario_labels(stream, policy["scenarios"]["camouflaged_fraud"], seed=1, name="x", change_at=c)
    down = simulate.scenario_labels(stream, policy["scenarios"]["benign_lookalike"], seed=1, name="y", change_at=c)
    assert sum(up[c:]) > sum(e["label"] for e in stream[c:]) > sum(down[c:])


def test_label_process_matches_its_assumptions(policy):
    sim = policy["simulation"]
    stream = synthetic_stream(2)
    truth = [e["label"] for e in stream]
    labels = simulate.label_events(stream, truth, sim, seed=2)
    by_id = {e["event_id"]: (i, e) for i, e in enumerate(stream)}
    for item in labels:
        i, event = by_id[item["event_id"]]
        assert i >= sim["deploy_after_event"]
        delay = item["labelled_at_ms"] - event["scored_at_ms"]
        if item["source"] == "analyst":
            assert event["flagged"] and item["label"] == truth[i]
            assert sim["analyst_delay_hours"][0] * HOUR_MS <= delay <= sim["analyst_delay_hours"][1] * HOUR_MS
        else:  # declined (flagged) payments are never charged back; legitimate approvals never are
            assert not event["flagged"] and truth[i] == 1 and item["label"] == 1
            assert sim["chargeback_delay_days"][0] * DAY_MS <= delay <= sim["chargeback_delay_days"][1] * DAY_MS
    outage_ms = stream[sim["change_at_event"]]["scored_at_ms"]
    outage = simulate.label_events(stream, truth, sim, seed=2, outage_from_ms=outage_ms)
    assert all(lab["labelled_at_ms"] < outage_ms for lab in outage if lab["source"] == "analyst")
    # Paired draws: before the outage, both label sets are identical.
    before = [lab for lab in labels if lab["labelled_at_ms"] < outage_ms]
    assert before == [lab for lab in outage if lab["labelled_at_ms"] < outage_ms]
    served = simulate.served(stream, sim, MODEL)
    assert len(served) == len(stream) - sim["deploy_after_event"] and "label" not in served[0]
    oracle = simulate.oracle_metrics(stream, truth, 0, len(stream))
    assert 0.7 < oracle["recall"] < 0.9


def test_champion_recipe_scores_a_stream(tmp_path):
    info = simulate.train_champion(tmp_path)
    assert info["model_sha256"] == hashlib.sha256(Path(info["model_path"]).read_bytes()).hexdigest()
    events = simulate.score_stream(9001, info["model_path"], info["threshold"], 150)
    assert len(events) == 150
    assert all(e["flagged"] == (e["score"] > info["threshold"]) for e in events)
    assert {e["label"] for e in events} == {0, 1}


# -- gate --------------------------------------------------------------------------------------
def summary(scenario: str, **overrides) -> dict:
    base = {"seed": 1, "scenario": scenario, "checkpoints": 100,
            "precision_critical": 0, "precision_warning": 0, "precision_measured": 80,
            "recall_critical": 0, "recall_warning": 0, "recall_measured": 60,
            "precision_detected_after_days": None, "recall_detected_after_days": None,
            "precision_insufficient_after_days": None, "recall_insufficient_after_days": None,
            "precision_critical_before_change": 0, "recall_critical_before_change": 0,
            "stale": 0, "stale_after_hours": None, "max_staleness_hours": 30.0}
    base.update(overrides)
    return base


def passing(policy) -> list[dict]:
    return [summary("stable"),
            summary("benign_lookalike", precision_detected_after_days=10, precision_critical=20),
            summary("camouflaged_fraud", recall_detected_after_days=60, recall_critical=20),
            summary("camouflaged_fraud_subtle"),
            summary("label_outage", stale=50, stale_after_hours=72, precision_insufficient_after_days=6)]


def test_gate_passes_and_each_failure_mode_fails(policy):
    assert pipeline.check_gate(passing(policy), policy)["passed"]
    breakages = {
        "stable critical": ("stable", {"recall_critical": 1}),
        "stable warnings": ("stable", {"precision_warning": 10}),
        "stable stale": ("stable", {"stale": 1}),
        "nothing measured": ("stable", {"precision_measured": 0, "recall_measured": 0}),
        "missed precision collapse": ("benign_lookalike", {"precision_detected_after_days": None}),
        "late precision alert": ("benign_lookalike", {"precision_detected_after_days": 18}),
        "alert before the change": ("camouflaged_fraud", {"recall_critical_before_change": 1}),
        "late recall alert": ("camouflaged_fraud", {"recall_detected_after_days": 67}),
        "false alert during outage": ("label_outage", {"precision_critical": 1}),
        "outage not noticed": ("label_outage", {"stale_after_hours": None}),
        "outage noticed late": ("label_outage", {"stale_after_hours": 120}),
        "biased number during outage": ("label_outage", {"precision_insufficient_after_days": None}),
    }
    for name, (scenario, change) in breakages.items():
        runs = [dict(s, **change) if s["scenario"] == scenario else s for s in passing(policy)]
        assert not pipeline.check_gate(runs, policy)["passed"], name
    missing = [s for s in passing(policy) if s["scenario"] != "label_outage"]
    assert not pipeline.check_gate(missing, policy)["passed"]
    # The ungated scenario never fails the gate.
    assert pipeline.check_gate(passing(policy), policy)["passed"]


def test_build_and_evaluate_end_to_end_on_synthetic_streams(policy, tmp_path, monkeypatch):
    """build -> reference -> evaluate -> markdown through the real replay code, minus the slow generator."""
    model_path = tmp_path / "champion_xgboost.json"
    model_path.write_text("{}")

    def fake_champion(workspace):
        info = {"model_path": str(model_path), "model_sha256": hashlib.sha256(b"{}").hexdigest(), "threshold": 0.5}
        (workspace / "champion.json").write_text(json.dumps(info))
        return info

    monkeypatch.setattr(pipeline, "train_champion", fake_champion)
    monkeypatch.setattr(pipeline, "load_streams",
                        lambda workspace, champion, seeds, events, jobs: {s: synthetic_stream(s, events) for s in seeds})
    # Safety guard: on this toy stream the shipped policy raises 1 false critical in 920
    # stable checkpoints, so build must refuse to write a reference at all.
    refused = tmp_path / "refused"
    refused.mkdir()
    with pytest.raises(SystemExit, match="not quiet"):
        pipeline.main(["build", "--workspace", str(refused), "--jobs", "1"])
    assert not (refused / "reference.json").exists()

    # Plumbing: a stricter critical z passes build, then evaluate, under its own policy hash.
    strict = dict(policy, z_critical=3.29)
    policy_path = tmp_path / "strict_policy.json"
    policy_path.write_text(json.dumps(strict))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert pipeline.main(["build", "--workspace", str(workspace), "--jobs", "1", "--policy", str(policy_path)]) == 0
    reference = json.loads((workspace / "reference.json").read_text())
    validate_reference(reference, strict)
    with pytest.raises(ValueError, match="different performance policy"):
        validate_reference(reference, policy)
    report, md = workspace / "evaluation.json", workspace / "evaluation.md"
    code = pipeline.main(["evaluate", "--workspace", str(workspace), "--report", str(report), "--markdown", str(md),
                          "--policy", str(policy_path)])
    result = json.loads(report.read_text())
    assert code == (0 if result["gate"]["passed"] else 1)
    assert result["gate"]["passed"], result["gate"]["failures"]
    text = md.read_text()
    assert "Delayed-label performance gate: PASSED" in text and "label_outage" in text
    # A reference for another champion is refused.
    (workspace / "champion.json").write_text(json.dumps({"model_sha256": OTHER, "model_path": "", "threshold": 0.5}))
    with pytest.raises(ValueError, match="different champion"):
        pipeline.run_evaluation(workspace, strict, 1)


def test_load_streams_reads_its_cache(tmp_path):
    champion = {"model_sha256": "c" * 64, "model_path": "unused", "threshold": 0.5}
    cache = tmp_path / "streams"
    cache.mkdir()
    (cache / f"seed5-10-{'c' * 12}.json").write_text(json.dumps([{"event_id": "x"}]))
    assert pipeline.load_streams(tmp_path, champion, [5], 10, 1) == {5: [{"event_id": "x"}]}


# -- service -----------------------------------------------------------------------------------
@pytest.fixture()
def client(policy):
    now = {"ms": T0 + 120 * DAY_MS}
    app = service.create_app(store=PerformanceStore(), reference=make_reference(policy, 0.7, 0.8), policy=policy,
                             api_key=KEY, clock=lambda: now["ms"])
    with TestClient(app) as c:
        c.now = now
        yield c


def test_service_requires_a_strong_key(policy):
    with pytest.raises(ValueError):
        service.create_app(store=PerformanceStore(), reference=make_reference(policy), policy=policy, api_key="short")


def test_service_auth_and_validation_without_echo(client):
    event = score(1, T0, True)
    assert client.post("/v1/scores", json={"events": [event]}).status_code == 401
    assert client.post("/v1/scores", json={"events": [event]}, headers={"X-API-Key": "x" * 30}).status_code == 401
    assert client.get("/v1/performance").status_code == 401
    assert client.get("/healthz").json()["status"] == "ok"
    h = {"X-API-Key": KEY}
    marker = "ECHO-MARKER-91"
    for bad in (dict(event, score=1.5), dict(event, score=True), dict(event, flagged="yes"),
                dict(event, extra=marker), dict(event, event_id=marker + "!"), dict(event, model_sha256=marker),
                dict(event, scored_at_ms=client.now["ms"] + DAY_MS)):
        r = client.post("/v1/scores", json={"events": [bad]}, headers=h)
        assert r.status_code == 422 and marker not in r.text
    assert client.post("/v1/scores", json={"events": []}, headers=h).status_code == 422
    assert client.post("/v1/scores", json={"events": [event] * 1001}, headers=h).status_code == 422
    label = {"event_id": "e1", "source": "analyst", "label": 1, "labelled_at_ms": T0}
    for bad in (dict(label, label=2), dict(label, label=True), dict(label, source="x"),
                dict(label, labelled_at_ms=client.now["ms"] + DAY_MS)):
        assert client.post("/v1/labels", json={"labels": [bad]}, headers=h).status_code == 422
    big = b'{"events": [' + b" " * (service.MAX_BODY_BYTES + 10) + b"]}"
    r = client.post("/v1/scores", content=big, headers={**h, "content-type": "application/json"})
    assert r.status_code == 413
    assert client.get("/v1/performance", params={"as_of_ms": client.now["ms"] + DAY_MS}, headers=h).status_code == 422


def test_service_ingest_report_and_metrics(client, policy):
    h = {"X-API-Key": KEY}
    store = PerformanceStore()
    _populate(store, days=120, fraud_flag_rate=0.2)  # recall collapse
    rows = store._db.execute("SELECT event_id, scored_at_ms, score, flagged, model_sha256 FROM scores").fetchall()
    events = [{"event_id": r[0], "scored_at_ms": r[1], "score": r[2], "flagged": bool(r[3]), "model_sha256": r[4]}
              for r in rows]
    labels = [{"event_id": r[0], "source": r[1], "labelled_at_ms": r[2], "label": r[3]}
              for r in store._db.execute("SELECT event_id, source, labelled_at_ms, label FROM label_events")]
    labels = [lab for lab in labels if lab["labelled_at_ms"] <= client.now["ms"]]
    for i in range(0, len(events), 1000):
        assert client.post("/v1/scores", json={"events": events[i:i + 1000]}, headers=h).json()["new"] == len(events[i:i + 1000])
    for i in range(0, len(labels), 1000):
        client.post("/v1/labels", json={"labels": labels[i:i + 1000]}, headers=h).raise_for_status()
    dup = client.post("/v1/scores", json={"events": events[:10]}, headers=h).json()
    assert dup["duplicate"] == 10
    foreign = client.post("/v1/scores", json={"events": [score(999_999, T0, True, model=OTHER)]}, headers=h).json()
    assert foreign["other_model"] == 1
    report = client.get("/v1/performance", headers=h).json()
    assert report["metrics"]["recall"]["status"] == "critical"
    assert report["ingest"]["scores_other_model"] == 1
    earlier = client.get("/v1/performance", params={"as_of_ms": T0 + 60 * DAY_MS}, headers=h).json()
    assert earlier["as_of_ms"] == T0 + 60 * DAY_MS

    text = client.get("/metrics").text
    assert 'graphguard_perf_metric_status{metric="recall"} 2.0' in text
    assert 'graphguard_perf_scores_ingested_total{outcome="other_model"} 1.0' in text
    assert 'graphguard_perf_scores_ingested_total{outcome="duplicate"} 10.0' in text
    exported = set(re.findall(r"^(graphguard_perf_[a-z_]+?)(?:\{| )", text, re.M))
    used = set(re.findall(r"graphguard_perf_[a-z_]+", RULES.read_text()))
    missing = {m for m in used if m not in exported}
    assert not missing, f"alert rules use metrics the service does not export: {missing}"


def test_metrics_report_infinite_staleness_before_any_label(client):
    text = client.get("/metrics").text
    assert 'graphguard_perf_label_staleness_seconds{source="analyst"} +Inf' in text
    assert 'graphguard_perf_metric_status{metric="precision"} -1.0' in text


def test_app_from_env_pins_the_reference(policy, tmp_path, monkeypatch):
    path = tmp_path / "reference.json"
    raw = json.dumps(make_reference(policy)).encode()
    path.write_bytes(raw)
    monkeypatch.setenv("GRAPHGUARD_PERF_REFERENCE", str(path))
    monkeypatch.setenv("GRAPHGUARD_PERF_API_KEY", KEY)
    monkeypatch.setenv("GRAPHGUARD_PERF_REFERENCE_SHA256", hashlib.sha256(raw).hexdigest())
    assert service.app_from_env().title.startswith("GraphGuard")
    monkeypatch.setenv("GRAPHGUARD_PERF_REFERENCE_SHA256", "0" * 64)
    with pytest.raises(RuntimeError, match="does not match"):
        service.app_from_env()
    monkeypatch.delenv("GRAPHGUARD_PERF_REFERENCE_SHA256")
    monkeypatch.setenv("GRAPHGUARD_PERF_API_KEY", "")
    with pytest.raises(ValueError):
        service.app_from_env()
