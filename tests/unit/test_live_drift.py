"""Live drift monitor: profile, PSI, traffic generator, sliding window, HTTP service, rules contract.

SYNTHETIC ONLY. Run: python -m pytest tests/unit/test_live_drift.py -v
"""
from __future__ import annotations

import copy
import json
import math
import random
import re
from pathlib import Path

import numpy as np
import pytest

from ml.drift import profile as prof
from ml.drift.monitor import DriftMonitor
from ml.drift.traffic import SCENARIOS, feature_matrix, generate_stream
from ml.training.pit_baselines import FEATURE_COLUMNS, make_synthetic_dataset

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "infrastructure" / "prometheus" / "rules" / "graphguard-drift.rules.yml"
POLICY = ROOT / "ml" / "drift" / "drift_policy.json"
FAKE_MODEL_SHA = "ab" * 32
API_KEY = "unit-test-drift-key-0123456789"


def toy_score(matrix: np.ndarray) -> np.ndarray:
    """A deterministic stand-in for the champion, so most tests need no xgboost."""
    z = 0.01 * matrix[:, FEATURE_COLUMNS.index("current_amount")] + 0.4 * matrix[:, FEATURE_COLUMNS.index("device_other_users_7d")] - 2.5
    return 1.0 / (1.0 + np.exp(-z))


def to_events(rows, sha=FAKE_MODEL_SHA):
    scores = toy_score(feature_matrix(rows))
    return [{"event_id": r["event_id"], "event_time_ms": r["event_time_ms"], "model_sha256": sha,
             "score": float(s), "features": {c: float(r["features"][c]) for c in FEATURE_COLUMNS}}
            for r, s in zip(rows, scores)]


@pytest.fixture(scope="module")
def reference_rows():
    return generate_stream([("stable", 1500)], seed=11)


@pytest.fixture(scope="module")
def servable_profile(reference_rows):
    matrix = feature_matrix(reference_rows)
    base = prof.build_profile(toy_score(matrix), matrix, FEATURE_COLUMNS, model_sha256=FAKE_MODEL_SHA)
    thresholds = {s["name"]: {"warning": 0.1, "critical": 0.25} for s in base["signals"]}
    thresholds["user_distinct_devices_30d"] = {"warning": 0.4, "critical": 0.6}
    return prof.with_calibration(base, monitor={"window_size": 300, "min_events": 150},
                                 thresholds=thresholds, calibration={"note": "unit test"})


@pytest.fixture()
def profile_file(tmp_path, servable_profile):
    path = tmp_path / "profile.json"
    sha = prof.save_profile(servable_profile, path)
    return path, sha


# ---------------------------------------------------------------- profile and PSI

def test_quantile_bins_cover_reference_and_keep_underflow_empty():
    values = np.arange(1000, dtype=float)
    signal = prof.build_signal("x", values, bins=10)
    assert len(signal["edges"]) == 9
    assert signal["reference_counts"][0] == 0
    assert sum(signal["reference_counts"]) == 1000
    assert max(signal["reference_counts"][1:]) - min(signal["reference_counts"][1:]) <= 2


def test_bin_semantics_underflow_edges_and_overflow():
    signal = {"minimum": 0.0, "edges": [1.0, 2.0]}
    got = prof.bin_indices(signal, [-0.5, 0.0, 1.0, 1.5, 2.0, 99.0]).tolist()
    assert got == [0, 1, 1, 2, 2, 3]


def test_heavily_tied_discrete_signal_still_separates_values():
    values = [0] * 900 + [1] * 100
    signal = prof.build_signal("flag", values)
    assert signal["edges"] == [0.0]
    assert signal["reference_counts"] == [0, 900, 100]
    assert prof.bin_counts(signal, [1] * 50).tolist() == [0, 0, 50]


def test_constant_reference_detects_movement_in_either_direction():
    signal = prof.build_signal("const", [3.0] * 500)
    assert prof.psi_from_counts(signal["reference_counts"], prof.bin_counts(signal, [3.0] * 200)) < 0.01
    assert prof.psi_from_counts(signal["reference_counts"], prof.bin_counts(signal, [2.0] * 200)) > 1.0
    assert prof.psi_from_counts(signal["reference_counts"], prof.bin_counts(signal, [4.0] * 200)) > 1.0


def test_psi_is_zero_for_identical_distributions_and_grows_with_shift():
    rng = np.random.default_rng(0)
    reference = rng.normal(size=5000)
    signal = prof.build_signal("x", reference)
    same = prof.psi_from_counts(signal["reference_counts"], prof.bin_counts(signal, reference))
    small = prof.psi_from_counts(signal["reference_counts"], prof.bin_counts(signal, rng.normal(0.2, 1, 5000)))
    large = prof.psi_from_counts(signal["reference_counts"], prof.bin_counts(signal, rng.normal(1.0, 1, 5000)))
    assert same < 1e-6 < small < 0.1 < large


@pytest.mark.parametrize("ref,cur", [([1, 2], [1, 2, 3]), ([0, 0], [1, 1]), ([1, 1], [0, 0])])
def test_psi_rejects_mismatched_or_empty_counts(ref, cur):
    with pytest.raises(ValueError):
        prof.psi_from_counts(ref, cur)


def test_build_signal_rejects_nonfinite_and_empty():
    with pytest.raises(ValueError):
        prof.build_signal("x", [1.0, math.nan])
    with pytest.raises(ValueError):
        prof.build_signal("x", [])
    with pytest.raises(ValueError):
        prof.build_signal("x", [1.0, 2.0], bins=1)


def test_build_profile_validates_inputs(reference_rows):
    matrix = feature_matrix(reference_rows)
    scores = toy_score(matrix)
    with pytest.raises(ValueError):
        prof.build_profile(scores * 2, matrix, FEATURE_COLUMNS, model_sha256=FAKE_MODEL_SHA)
    with pytest.raises(ValueError):
        prof.build_profile(scores, matrix[:, :3], FEATURE_COLUMNS, model_sha256=FAKE_MODEL_SHA)
    with pytest.raises(ValueError):
        prof.build_profile(scores, matrix, FEATURE_COLUMNS, model_sha256="short")


def test_profile_round_trip_and_tamper_detection(tmp_path, servable_profile, profile_file):
    path, sha = profile_file
    loaded = prof.load_profile(path, expected_file_sha256=sha)
    assert loaded["content_sha256"] == servable_profile["content_sha256"]
    with pytest.raises(ValueError, match="pinned"):
        prof.load_profile(path, expected_file_sha256="0" * 64)
    tampered = copy.deepcopy(servable_profile)
    tampered["thresholds"]["score"]["critical"] = 9.0  # quietly disable the score alert
    bad = tmp_path / "tampered.json"
    bad.write_text(json.dumps(tampered))
    with pytest.raises(ValueError, match="hash"):
        prof.load_profile(bad)


def test_uncalibrated_profile_is_not_servable(reference_rows, tmp_path):
    matrix = feature_matrix(reference_rows)
    base = prof.build_profile(toy_score(matrix), matrix, FEATURE_COLUMNS, model_sha256=FAKE_MODEL_SHA)
    path = tmp_path / "base.json"
    path.write_bytes(prof.canonical(base))
    assert prof.load_profile(path, servable=False)["thresholds"] is None
    with pytest.raises(ValueError, match="window"):
        prof.load_profile(path)


def test_servable_profile_rejects_inverted_thresholds(servable_profile):
    thresholds = copy.deepcopy(servable_profile["thresholds"])
    thresholds["score"] = {"warning": 0.3, "critical": 0.2}
    broken = prof.with_calibration(servable_profile, monitor=servable_profile["monitor"],
                                   thresholds=thresholds, calibration={})
    with pytest.raises(ValueError, match="warning < critical"):
        prof.verify_servable(broken)


# ---------------------------------------------------------------- traffic generator

def test_stable_stream_reproduces_the_training_generator_draw_for_draw():
    """The O(n) trailing-window path must equal the ledger feature store's full scan."""
    expected = make_synthetic_dataset(count=200, seed=7)
    got = generate_stream([("stable", 200)], seed=7, warmup=0)
    assert [r["features"] for r in got] == [r["features"] for r in expected]
    assert [r["synthetic_label"] for r in got] == [r["synthetic_label"] for r in expected]


def test_label_only_concept_drift_leaves_every_feature_identical():
    stable = generate_stream([("stable", 400)], seed=3, warmup=100)
    concept = generate_stream([("label_only_concept", 400)], seed=3, warmup=100)
    assert [r["features"] for r in stable] == [r["features"] for r in concept]
    assert [r["synthetic_label"] for r in stable] != [r["synthetic_label"] for r in concept]


def test_shift_scenarios_move_the_intended_inputs():
    def mean(rows, name, label=None):
        vals = [r["features"][name] for r in rows if label is None or r["synthetic_label"] == label]
        return sum(vals) / len(vals)

    stable = generate_stream([("stable", 800)], seed=5, warmup=200)
    inflated = generate_stream([("amount_inflation", 800)], seed=5, warmup=200)
    farm = generate_stream([("device_farm", 800)], seed=5, warmup=200)
    surge = generate_stream([("fraud_surge", 800)], seed=5, warmup=200)
    assert mean(inflated, "current_amount", 0) > 1.4 * mean(stable, "current_amount", 0)
    assert mean(farm, "device_other_users_7d") > 1.5 * mean(stable, "device_other_users_7d")
    assert sum(r["synthetic_label"] for r in surge) > 2 * sum(r["synthetic_label"] for r in stable)


def test_generator_rejects_unknown_scenarios():
    with pytest.raises(ValueError):
        generate_stream([("meteor_strike", 10)], seed=1)
    assert set(SCENARIOS) == {"stable", "amount_inflation", "device_farm", "fraud_surge", "label_only_concept"}


# ---------------------------------------------------------------- sliding-window monitor

def test_window_needs_min_events_before_reporting(servable_profile, reference_rows):
    monitor = DriftMonitor(servable_profile)
    monitor.ingest(to_events(reference_rows[:149]))
    report = monitor.report()
    assert report["status"] == "insufficient_data" and report["score_psi"] is None and report["overall_level"] is None
    monitor.ingest(to_events(reference_rows[149:150]))
    assert monitor.report()["status"] == "ready"


def test_incremental_counts_equal_a_full_recount(servable_profile):
    rows = generate_stream([("stable", 900)], seed=21)
    events = to_events(rows)
    monitor = DriftMonitor(servable_profile)
    rng = random.Random(0)
    i = 0
    while i < len(events):
        step = rng.randint(1, 120)
        monitor.ingest(events[i:i + step])
        i += step
    window = events[-servable_profile["monitor"]["window_size"]:]
    for j, signal in enumerate(servable_profile["signals"]):
        values = [e["score"] for e in window] if j == 0 else [e["features"][signal["name"]] for e in window]
        assert monitor._counts[j].tolist() == prof.bin_counts(signal, values).tolist()
    assert monitor.report()["window_events"] == 300


def test_stable_traffic_stays_ok_and_shift_goes_critical(servable_profile):
    rows = generate_stream([("stable", 400), ("amount_inflation", 400)], seed=31)
    events = to_events(rows)
    monitor = DriftMonitor(servable_profile)
    monitor.ingest(events[:400])
    calm = monitor.report()
    assert calm["score_level"] == "ok", calm["score_psi"]
    monitor.ingest(events[400:])
    shifted = monitor.report()
    assert shifted["overall_level"] == "critical"
    assert shifted["signals"]["current_amount"]["level"] == "critical"
    assert shifted["top_feature"] == "current_amount"


def test_per_signal_thresholds_decide_the_level(servable_profile):
    monitor = DriftMonitor(servable_profile)
    assert monitor.level("user_distinct_devices_30d", 0.5) == "warning"
    assert monitor.level("current_amount", 0.5) == "critical"
    assert monitor.level("score", 0.05) == "ok" and monitor.level("score", None) is None


def test_duplicates_are_ignored_within_and_across_batches(servable_profile, reference_rows):
    events = to_events(reference_rows[:200])
    monitor = DriftMonitor(servable_profile)
    first = monitor.ingest(events[:100] + events[:10])
    assert first == {"accepted": 100, "duplicate": 10, "rejected": 0, "model_mismatch": 0}
    before = monitor.report()
    again = monitor.ingest(events[:100])
    assert again["duplicate"] == 100 and again["accepted"] == 0
    assert monitor.report()["window_events"] == before["window_events"]


def test_invalid_and_foreign_events_are_counted_not_windowed(servable_profile, reference_rows):
    good = to_events(reference_rows[:1])[0]
    bad = [
        dict(good, event_id="a", model_sha256="cd" * 32),
        dict(good, event_id="b", score=1.5),
        dict(good, event_id="c", score=math.nan),
        dict(good, event_id="d", score=True),
        dict(good, event_id="e", features={k: v for k, v in good["features"].items() if k != "current_amount"}),
        dict(good, event_id="f", features=dict(good["features"], current_amount=math.inf)),
        dict(good, event_id="g", features=dict(good["features"], current_amount="12")),
        dict(good, event_id=""),
        {k: v for k, v in good.items() if k != "event_id"},
    ]
    monitor = DriftMonitor(servable_profile)
    result = monitor.ingest(bad)
    assert result == {"accepted": 0, "duplicate": 0, "rejected": 8, "model_mismatch": 1}
    assert monitor.report()["window_events"] == 0
    assert monitor.last_event_wall_time == 0.0


def test_monitor_construction_guards(servable_profile):
    with pytest.raises(ValueError):
        DriftMonitor(servable_profile, window_size=10, min_events=20)
    with pytest.raises(ValueError):
        DriftMonitor(servable_profile, thresholds={"score": {"warning": 0.1, "critical": 0.2}})
    with pytest.raises(ValueError):
        DriftMonitor(servable_profile, dedupe_capacity=10)
    flipped = {k: {"warning": 0.3, "critical": 0.1} for k in servable_profile["thresholds"]}
    with pytest.raises(ValueError):
        DriftMonitor(servable_profile, thresholds=flipped)


def test_dedupe_memory_is_bounded(servable_profile):
    rows = generate_stream([("stable", 700)], seed=41, warmup=0)
    monitor = DriftMonitor(servable_profile, dedupe_capacity=300)
    monitor.ingest(to_events(rows))
    assert len(monitor._recent_ids) == 300


# ---------------------------------------------------------------- HTTP service

@pytest.fixture()
def client(profile_file):
    from fastapi.testclient import TestClient
    from ml.drift.service import create_app

    path, sha = profile_file
    return TestClient(create_app(path, API_KEY, expected_profile_sha256=sha))


def auth():
    return {"X-API-Key": API_KEY}


def test_service_refuses_weak_key_and_tampered_or_unpinned_profile(profile_file, tmp_path):
    from ml.drift.service import app_from_env, create_app

    path, _ = profile_file
    with pytest.raises(RuntimeError):
        create_app(path, "short")
    with pytest.raises(ValueError):
        create_app(path, API_KEY, expected_profile_sha256="1" * 64)
    with pytest.raises(RuntimeError):
        app_from_env()


def test_service_from_env(profile_file, monkeypatch):
    from fastapi.testclient import TestClient
    from ml.drift.service import app_from_env

    path, sha = profile_file
    monkeypatch.setenv("GRAPHGUARD_DRIFT_PROFILE", str(path))
    monkeypatch.setenv("GRAPHGUARD_DRIFT_PROFILE_SHA256", sha)
    monkeypatch.setenv("GRAPHGUARD_DRIFT_API_KEY", API_KEY)
    assert TestClient(app_from_env()).get("/healthz").json()["status"] == "ok"


def test_auth_is_required_for_ingest_and_report(client, reference_rows):
    body = {"events": to_events(reference_rows[:1])}
    assert client.post("/v1/score-events", json=body).status_code == 401
    assert client.post("/v1/score-events", json=body, headers={"X-API-Key": "wrong" * 6}).status_code == 401
    assert client.get("/v1/drift").status_code == 401
    assert client.get("/healthz").status_code == 200
    assert client.get("/metrics").status_code == 200


@pytest.mark.parametrize("mutate", [
    lambda e: e.update(extra_field=1),
    lambda e: e.update(score="0.3"),
    lambda e: e.update(score=True),
    lambda e: e.update(score=-0.1),
    lambda e: e.update(model_sha256="NOT-A-HASH"),
    lambda e: e.update(event_id="spaces are not allowed"),
    lambda e: e.update(event_time_ms=0),
    lambda e: e.pop("features"),
])
def test_strict_validation_without_echoing_values(client, reference_rows, mutate):
    event = to_events(reference_rows[:1])[0]
    event["event_id"] = "secret-looking-id-123"
    mutate(event)
    response = client.post("/v1/score-events", json={"events": [event]}, headers=auth())
    assert response.status_code == 422
    assert "secret-looking-id-123" not in response.text and "NOT-A-HASH" not in response.text
    assert response.json()["detail"] == "invalid request"


def test_nan_and_oversized_batches_are_rejected(client, reference_rows):
    event = to_events(reference_rows[:1])[0]
    raw = json.dumps({"events": [event]}).replace(f'"score": {event["score"]}', '"score": NaN')
    assert "NaN" in raw
    response = client.post("/v1/score-events", content=raw, headers={**auth(), "content-type": "application/json"})
    assert response.status_code == 422
    too_many = {"events": [dict(event, event_id=f"e{i}") for i in range(1001)]}
    assert client.post("/v1/score-events", json=too_many, headers=auth()).status_code == 422
    assert client.post("/v1/score-events", json={"events": []}, headers=auth()).status_code == 422


def test_ingest_report_and_metrics_exposition(client, reference_rows):
    metrics = client.get("/metrics").text
    assert 'graphguard_drift_psi{signal="score"} NaN' in metrics
    events = to_events(reference_rows[:400])
    for i in range(0, 400, 100):
        assert client.post("/v1/score-events", json={"events": events[i:i + 100]}, headers=auth()).json()["accepted"] == 100
    report = client.get("/v1/drift", headers=auth()).json()
    assert report["status"] == "ready" and report["window_events"] == 300
    metrics = client.get("/metrics").text
    value = float(re.search(r'^graphguard_drift_psi\{signal="score"\} (\S+)$', metrics, re.M).group(1))
    assert value == pytest.approx(report["score_psi"], abs=1e-12)
    assert 'graphguard_drift_psi_critical_threshold{signal="user_distinct_devices_30d"} 0.6' in metrics
    assert 'graphguard_drift_events_total{outcome="accepted"} 400.0' in metrics
    assert "graphguard_drift_window_events 300.0" in metrics
    assert re.search(r"^graphguard_drift_ingest_seconds_count 4.0$", metrics, re.M)
    assert 'graphguard_drift_http_requests_total{route="/v1/score-events",status="200"} 4.0' in metrics


def test_feature_contract_violations_are_counted_as_rejected(client, reference_rows):
    event = to_events(reference_rows[:1])[0]
    event["features"].pop("current_amount")
    result = client.post("/v1/score-events", json={"events": [event]}, headers=auth()).json()
    assert result == {"accepted": 0, "duplicate": 0, "rejected": 1, "model_mismatch": 0}


def test_every_metric_the_rules_use_is_exported(client, reference_rows):
    yaml = pytest.importorskip("yaml")
    client.post("/v1/score-events", json={"events": to_events(reference_rows[:200])}, headers=auth())
    exported = set(re.findall(r"^(graphguard_[a-z0-9_]+)", client.get("/metrics").text, re.M))
    doc = yaml.safe_load(RULES.read_text())
    used = {name for g in doc["groups"] for r in g["rules"] for name in re.findall(r"graphguard_[a-z0-9_]+", r["expr"])}
    assert used and used <= exported, used - exported
    alerts = {r["alert"] for g in doc["groups"] for r in g["rules"]}
    assert {"GraphGuardScoreDriftCritical", "GraphGuardFeatureDriftCritical", "GraphGuardDriftMonitorDown"} <= alerts
    for group in doc["groups"]:
        for rule in group["rules"]:
            assert rule["labels"]["severity"] in {"info", "warning", "critical"}
            assert rule["annotations"]["runbook"].startswith("docs/LIVE_DRIFT_MONITORING.md")
            # Drift thresholds come from the exported per-signal gauges, never from literals in the rule.
            if "graphguard_drift_psi{" in rule["expr"]:
                assert "_threshold" in rule["expr"] and not re.search(r">\s*0\.\d", rule["expr"])


# ---------------------------------------------------------------- policy and gate

def test_calibration_seeds_are_disjoint_from_evaluation_seeds():
    policy = json.loads(POLICY.read_text())
    calibration = set(policy["calibration"]["seeds"]) | {policy["reference"]["seed"]}
    evaluation = set(policy["evaluation"]["stable_seeds"]) | set(policy["evaluation"]["shift_seeds"])
    assert calibration.isdisjoint(evaluation)
    assert set(policy["gate"]["must_detect"]) | set(policy["gate"]["documented_blind_spots"]) == set(
        policy["evaluation"]["shift_scenarios"])


def _report(*, stable_critical=0, warning_rate=0.0, delays=None, blind_detected=0):
    delays = delays or {"amount_inflation": [300], "device_farm": [300], "fraud_surge": [300]}
    shifts = {name: {"runs": [{} for _ in d], "detected_runs": sum(x is not None for x in d),
                     "max_any_signal_delay_events": max((x for x in d if x is not None), default=None)}
              for name, d in delays.items()}
    shifts["label_only_concept"] = {"runs": [{}], "detected_runs": blind_detected, "max_any_signal_delay_events": None}
    return {"monitor": {"window_size": 500},
            "stable": {"critical_checkpoints_any": stable_critical, "warning_rate_any": warning_rate}, "shifts": shifts}


def test_gate_passes_a_healthy_report_and_rejects_each_failure_mode():
    from ml.drift.pipeline import check_gate, load_policy

    policy = load_policy()
    assert check_gate(_report(), policy)["passed"]
    assert not check_gate(_report(stable_critical=1), policy)["passed"]
    assert not check_gate(_report(warning_rate=0.05), policy)["passed"]
    assert not check_gate(_report(delays={"amount_inflation": [300, None], "device_farm": [300],
                                          "fraud_surge": [300]}), policy)["passed"]
    assert not check_gate(_report(delays={"amount_inflation": [300], "device_farm": [800],
                                          "fraud_surge": [300]}), policy)["passed"]
    # A monitor that "detects" label-only drift is measuring something it cannot see: fail loudly.
    assert not check_gate(_report(blind_detected=1), policy)["passed"]


def test_segments_parser():
    from ml.drift.pipeline import parse_segments

    assert parse_segments("stable:600,fraud_surge:900") == [("stable", 600), ("fraud_surge", 900)]
    with pytest.raises(ValueError):
        parse_segments("stable:10,unknown:5")


# ---------------------------------------------------------------- champion pipeline (xgboost)

@pytest.fixture(scope="module")
def small_workspace(tmp_path_factory):
    pytest.importorskip("xgboost")
    from ml.drift.pipeline import build, load_policy

    policy = load_policy()
    policy["reference"]["events"] = 1200
    policy["calibration"].update(seeds=[5001, 5002], events=900)
    policy["evaluation"].update(stable_seeds=[2001], stable_events=700, shift_seeds=[3001],
                                stable_lead_events=500, shift_events=700)
    workspace = tmp_path_factory.mktemp("drift")
    summary = build(workspace, policy)
    return workspace, policy, summary


def test_build_trains_the_champion_recipe_and_calibrates(small_workspace):
    workspace, policy, summary = small_workspace
    profile = prof.load_profile(workspace / "reference_profile.json", expected_file_sha256=summary["profile_file_sha256"])
    assert profile["model_sha256"] == summary["model_sha256"]
    assert profile["monitor"] == {"window_size": 500, "min_events": 250}
    assert profile["calibration"]["checkpoints"] > 0
    for name, pair in profile["thresholds"].items():
        assert pair["warning"] >= 0.1 and pair["critical"] >= 0.25
        assert pair["critical"] >= 2.0 * profile["calibration"]["null_max_psi"][name] - 1e-6


def test_evaluate_produces_a_gate_report(small_workspace):
    from ml.drift.pipeline import evaluate, markdown

    workspace, policy, _ = small_workspace
    report = evaluate(workspace, policy)
    assert report["stable"]["total_checkpoints"] > 0
    assert report["shifts"]["amount_inflation"]["detected_runs"] == 1
    assert report["shifts"]["label_only_concept"]["detected_runs"] == 0
    assert "Drift detection gate" in markdown(report)


def test_traffic_cli_emits_the_wire_format(small_workspace, tmp_path):
    from ml.drift.pipeline import main

    workspace, _, summary = small_workspace
    out = tmp_path / "t.jsonl"
    assert main(["traffic", "--workspace", str(workspace), "--segments", "stable:30", "--seed", "9", "--out", str(out)]) == 0
    events = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(events) == 30
    assert set(events[0]) == {"event_id", "event_time_ms", "model_sha256", "score", "features"}
    assert events[0]["model_sha256"] == summary["model_sha256"]
    assert "synthetic_label" not in out.read_text()
