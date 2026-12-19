"""HTTP scoring service: auth, validation, fail-closed pinning, metrics, parity.

CPU-only and synthetic: the model is trained in-process from the deterministic
in-repo generator. No network, cloud, or real transactions.
"""
import hashlib
from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

from ml.serving.scoring_service import (
    MAX_BODY_BYTES, PitFeatures, create_app, create_app_from_env,
)
from ml.serving.scoring_smoke import synthetic_features, percentile
from ml.serving.verified_pit_scorer import (
    RESEARCH_STATUS, ScoringContractError, VerifiedSyntheticScorer,
)
from ml.training.pit_baselines import FEATURE_COLUMNS, run_experiment

CONSUMERS = Path(__file__).resolve().parents[2] / "data-eng" / "consumers"
sys.path.insert(0, str(CONSUMERS))
from point_in_time_features import PointInTimeFeatureStore  # noqa: E402
from transaction_ledger import TransactionLedger  # noqa: E402

API_KEY = "synthetic-test-key-" + "k" * 24


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def artifacts(tmp_path_factory):
    folder = tmp_path_factory.mktemp("approved-model")
    manifest = run_experiment(folder, count=240, seed=42)
    return folder, _sha(folder / "manifest.json"), manifest


@pytest.fixture
def client(artifacts):
    folder, digest, _ = artifacts
    app = create_app(model_dir=folder, manifest_sha256=digest, api_key=API_KEY, served_by="pod-a")
    with TestClient(app) as test_client:
        yield test_client


def _body(seed: int = 7, **overrides):
    import random
    features = synthetic_features(random.Random(seed))
    features.update(overrides)
    return {"transaction_id": "synthetic-unit-001", "features": features}


def test_http_schema_matches_trained_feature_contract():
    assert set(PitFeatures.model_fields) == set(FEATURE_COLUMNS)


def test_health_and_ready_report_pinned_model(client, artifacts):
    _, digest, manifest = artifacts
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz")
    assert ready.status_code == 200
    body = ready.json()
    assert body["manifest_sha256"] == digest
    assert body["model_name"] == manifest["selected_by_validation_pr_auc"]
    assert body["scope"].startswith("SYNTHETIC ONLY")
    assert ready.headers["X-Served-By"] == "pod-a"


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong-" + "x" * 30}, {"X-API-Key": ""}])
def test_score_requires_correct_api_key(client, headers):
    response = client.post("/v1/score", json=_body(), headers=headers)
    assert response.status_code == 401
    assert "score" not in response.text


def test_unauthenticated_invalid_body_gets_401_not_schema_details(client):
    response = client.post("/v1/score", json={"nope": 1})
    assert response.status_code == 401


@pytest.mark.parametrize("mutate", [
    lambda b: b["features"].update(current_amount=-1.0),
    lambda b: b["features"].update(current_amount=0),
    lambda b: b["features"].update(user_txn_count_24h=-3),
    lambda b: b["features"].update(user_txn_count_24h=2.5),
    lambda b: b["features"].update(device_txn_count_7d="many"),
    lambda b: b["features"].update(is_fraud=1),
    lambda b: b["features"].pop("merchant_txn_count_24h"),
    lambda b: b.update(transaction_id=""),
    lambda b: b.update(transaction_id="drop table;" * 2),
    lambda b: b.update(extra_top_level=True),
])
def test_invalid_payloads_are_rejected(client, mutate):
    body = _body()
    mutate(body)
    response = client.post("/v1/score", json=body, headers={"X-API-Key": API_KEY})
    assert response.status_code == 422


def test_non_finite_values_rejected(client):
    raw = '{"transaction_id":"synthetic-nan","features":' + \
        '{' + ",".join(f'"{name}":1' for name in FEATURE_COLUMNS if name != "current_amount") + \
        ',"current_amount":NaN}}'
    response = client.post(
        "/v1/score", content=raw,
        headers={"X-API-Key": API_KEY, "Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert "NaN" not in response.text  # input is not reflected back


def test_oversized_body_rejected_before_parsing(client):
    response = client.post(
        "/v1/score", content=b"{" + b" " * (MAX_BODY_BYTES + 1) + b"}",
        headers={"X-API-Key": API_KEY, "Content-Type": "application/json"},
    )
    assert response.status_code == 413


def test_valid_score_is_research_only_deterministic_and_hash_linked(client, artifacts):
    _, digest, manifest = artifacts
    first = client.post("/v1/score", json=_body(), headers={"X-API-Key": API_KEY})
    assert first.status_code == 200, first.text
    result = first.json()
    assert 0.0 <= result["score"] <= 1.0
    assert result["status"] == RESEARCH_STATUS
    assert result["score_type"] == "UNCALIBRATED_SYNTHETIC_MODEL_PROBABILITY"
    assert result["manifest_sha256"] == digest
    selected = manifest["selected_by_validation_pr_auc"]
    filename = "xgboost_baseline.json" if selected == "xgboost" else "logistic_baseline.json"
    assert result["model_sha256"] == manifest["artifacts_sha256"][filename]
    again = client.post("/v1/score", json=_body(), headers={"X-API-Key": API_KEY}).json()
    assert again["score"] == result["score"]


def test_http_score_matches_ledger_point_in_time_score(artifacts, tmp_path):
    """The stateless path must give the same probability as the audited ledger path."""
    folder, digest, _ = artifacts
    scorer = VerifiedSyntheticScorer(folder, expected_manifest_sha256=digest)
    ledger = TransactionLedger(str(tmp_path / "ledger.sqlite3"))
    try:
        event = {
            "transaction_id": "synthetic-parity-001", "user_id": "synthetic-user",
            "merchant_id": "synthetic-merchant", "device_id": "synthetic-device",
            "amount": 73.5, "currency": "GBP", "timestamp": 1_790_000_000_000,
            "schema_version": 1, "idempotency_key": "b" * 64,
        }
        assert ledger.record(event, topic="synthetic.avro", partition=0, offset=0).status == "new"
        snapshot = PointInTimeFeatureStore(ledger.connection).snapshot_for(event["transaction_id"])
        ledger_result = scorer.score(ledger.connection, event["transaction_id"])
    finally:
        ledger.close()
    features = dict(snapshot["features"])
    features["current_amount"] = event["amount"]
    app = create_app(model_dir=folder, manifest_sha256=digest, api_key=API_KEY)
    with TestClient(app) as test_client:
        response = test_client.post(
            "/v1/score", json={"transaction_id": event["transaction_id"], "features": features},
            headers={"X-API-Key": API_KEY},
        )
    assert response.status_code == 200, response.text
    assert response.json()["score"] == pytest.approx(ledger_result["score"], abs=1e-12)


def test_metrics_expose_route_status_latency_and_model(client, artifacts):
    from prometheus_client.parser import text_string_to_metric_families

    _, digest, _ = artifacts
    client.post("/v1/score", json=_body(), headers={"X-API-Key": API_KEY})
    client.post("/v1/score", json=_body())
    client.post("/v1/score", json={"transaction_id": "x", "features": {}}, headers={"X-API-Key": API_KEY})
    samples = [
        sample
        for family in text_string_to_metric_families(client.get("/metrics").text)
        for sample in family.samples
    ]

    def value(name, **labels):
        return sum(s.value for s in samples if s.name == name and all(s.labels.get(k) == v for k, v in labels.items()))

    assert value("graphguard_scoring_requests_total", route="/v1/score", method="POST", status="200") == 1
    assert value("graphguard_scoring_requests_total", route="/v1/score", method="POST", status="401") == 1
    assert value("graphguard_scoring_requests_total", route="/v1/score", method="POST", status="422") == 1
    assert value("graphguard_scoring_request_duration_seconds_count", route="/v1/score", method="POST") == 3
    assert value("graphguard_scoring_rejections_total", reason="unauthorized") == 1
    assert value("graphguard_scoring_rejections_total", reason="validation") == 1
    assert value("graphguard_scoring_score_count") == 1
    assert value("graphguard_scoring_model_info", manifest_sha256=digest) == 1


def test_wrong_manifest_pin_fails_closed(artifacts):
    folder, digest, _ = artifacts
    wrong = ("0" if digest[0] != "0" else "1") + digest[1:]
    with pytest.raises(ScoringContractError):
        create_app(model_dir=folder, manifest_sha256=wrong, api_key=API_KEY)


def test_tampered_model_file_fails_closed(artifacts, tmp_path):
    folder, digest, manifest = artifacts
    copy = tmp_path / "tampered"
    copy.mkdir()
    for item in folder.iterdir():
        (copy / item.name).write_bytes(item.read_bytes())
    selected = manifest["selected_by_validation_pr_auc"]
    target = copy / ("xgboost_baseline.json" if selected == "xgboost" else "logistic_baseline.json")
    target.write_bytes(target.read_bytes().replace(b"}", b" }", 1))
    with pytest.raises(ScoringContractError):
        create_app(model_dir=copy, manifest_sha256=digest, api_key=API_KEY)


@pytest.mark.parametrize("env", [
    {},
    {"GRAPHGUARD_MODEL_MANIFEST_SHA256": "a" * 64},
    {"GRAPHGUARD_API_KEY": API_KEY},
])
def test_env_configuration_is_required(env):
    with pytest.raises(ValueError):
        create_app_from_env(env)


def test_short_api_key_refused(artifacts):
    folder, digest, _ = artifacts
    with pytest.raises(ValueError):
        create_app(model_dir=folder, manifest_sha256=digest, api_key="short")


def test_score_features_rejects_partial_or_non_finite_vectors(artifacts):
    folder, digest, _ = artifacts
    scorer = VerifiedSyntheticScorer(folder, expected_manifest_sha256=digest)
    good = {name: 1 for name in FEATURE_COLUMNS}
    assert 0.0 <= scorer.score_features(good)["score"] <= 1.0
    partial = dict(good)
    partial.pop("current_amount")
    for bad in (partial, {**good, "current_amount": float("inf")}, {**good, "user_txn_count_24h": True}):
        with pytest.raises(ScoringContractError):
            scorer.score_features(bad)


def test_nearest_rank_percentile():
    values = [float(v) for v in range(1, 101)]
    assert percentile(values, 50) == 50.0
    assert percentile(values, 95) == 95.0
    assert percentile(values, 99) == 99.0
    assert percentile([4.0], 99) == 4.0
