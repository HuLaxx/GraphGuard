"""Behavioural tests for the legacy scoring API (ml/serving/api.py).

Uses a real XGBoost artifact trained on SYNTHETIC data by
ml/training/legacy_api_synthetic_model.py, and FastAPI's TestClient. No Redis,
Feast or network services are needed: Redis is pointed at a closed port and
feature-store lookups are replaced by an in-process stub where a test needs them.
"""
from __future__ import annotations

import hashlib

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
pytest.importorskip("xgboost")
pytest.importorskip("structlog")
pytest.importorskip("prometheus_client")
pytest.importorskip("redis")

from fastapi.testclient import TestClient  # noqa: E402

API_KEY = "legacy-api-test-key-0123456789abcdef"

TRANSACTION = {
    "transaction_id": "synthetic-txn-0001",
    "user_id": "synthetic-user-1",
    "merchant_id": "synthetic-merchant-1",
    "amount": 120.50,
    "currency": "GBP",
    "device_id": "synthetic-device-1",
    "ip_address": "10.0.0.1",
    "timestamp": "2026-01-01T03:15:00+00:00",
}


@pytest.fixture(scope="session")
def synthetic_model(tmp_path_factory):
    from ml.training.legacy_api_synthetic_model import train

    out = tmp_path_factory.mktemp("legacy-model") / "model.json"
    report = train(out, n_rows=2000, seed=42)
    assert report["sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    return out, report


@pytest.fixture
def api(monkeypatch, synthetic_model):
    model_path, _ = synthetic_model
    monkeypatch.setenv("API_KEY", API_KEY)
    monkeypatch.setenv("XGB_MODEL_PATH", str(model_path))
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("REDIS_PORT", "1")  # closed port: Redis is treated as unavailable
    monkeypatch.setenv("FEAST_REPO_PATH", str(model_path.parent / "no-feast-repo"))
    monkeypatch.delenv("XGB_MODEL_SHA256", raising=False)
    monkeypatch.delenv("GRAPHGUARD_ENABLE_GAT", raising=False)
    import ml.serving.api as api_module

    monkeypatch.setattr(api_module, "model_ctx", api_module.ModelContext())
    return api_module


@pytest.fixture
def client(api):
    with TestClient(api.app) as test_client:
        test_client.headers.update({"X-API-Key": API_KEY})
        yield test_client


class StubFeatureCache:
    """Stands in for Redis/Feast: returns fixed feature values per user."""

    def __init__(self, by_user):
        self.by_user = by_user
        self.calls = []

    def get_features(self, user_id, feature_refs):
        self.calls.append((user_id, tuple(feature_refs)))
        return dict(self.by_user.get(user_id, {}))


class FakeRedis:
    def __init__(self):
        self.store = {}

    def ping(self):
        return True

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = value

    def set(self, key, value):
        self.store[key] = value

    def pipeline(self):
        redis = self

        class _Pipe:
            def incr(self, key):
                redis.store[key] = int(redis.store.get(key) or 0) + 1

            def set(self, key, value):
                redis.store[key] = value

            def execute(self):
                return []

        return _Pipe()


# --- health and the happy path --------------------------------------------

def test_health_reports_loaded_pinned_model(client, synthetic_model):
    body = client.get("/health").json()
    assert body["status"] == "healthy"
    assert body["model_loaded"] is True


def test_score_returns_real_model_probability_and_artifact_version(client, api, synthetic_model):
    _, report = synthetic_model
    response = client.post("/score", json=TRANSACTION)
    assert response.status_code == 200, response.text
    body = response.json()
    assert 0.0 <= body["fraud_score"] <= 1.0
    assert body["model_version"] == f"xgboost-{report['sha256'][:12]}"
    assert body["decision"] in {"AUTO_APPROVE", "REVIEW", "AUTO_DECLINE"}
    assert body["decision"] == api.make_decision(body["fraud_score"])
    assert body["explanation"]["method"] == "heuristic-rules"
    assert body["cached"] is False
    # The placeholder GAT/ensemble path is gone: nothing may claim to be an ensemble.
    assert "gat" not in body["model_version"].lower()
    assert "ensemble" not in body["model_version"].lower()


def test_score_matches_direct_model_inference(client, api):
    """The HTTP score equals predict_proba on the vector the API assembles."""
    import numpy as np

    body = client.post("/score", json=TRANSACTION).json()
    model = api.model_ctx.xgb_model
    order = list(model.feature_names_in_)
    # Without Feast the feature cache zero-fills; request-derived features come from the request.
    features = {name: 0.0 for name in order}
    features.update({"amount": TRANSACTION["amount"], "hour_of_day": 3.0, "day_of_week": 5.0})
    expected = float(model.predict_proba(np.array([[features[n] for n in order]]))[0, 1])
    assert body["fraud_score"] == pytest.approx(expected, abs=1e-6)


def test_scores_are_deterministic(client):
    first = client.post("/score", json=TRANSACTION).json()["fraud_score"]
    second = client.post("/score", json=TRANSACTION).json()["fraud_score"]
    assert first == second


def test_feature_store_values_change_the_score(client, api):
    risky = {"txn_count_1h": 12, "is_new_device": 1, "is_shared_device": 1, "device_user_count": 4,
             "amount_mean_7d": 20.0, "amount_std_7d": 5.0}
    calm = {"txn_count_1h": 0, "is_new_device": 0, "is_shared_device": 0, "device_user_count": 1,
            "amount_mean_7d": 120.0, "amount_std_7d": 60.0, "device_age_days": 400}
    stub = StubFeatureCache({"risky-user": risky, "calm-user": calm})
    api.model_ctx.feature_cache = stub
    risky_score = client.post("/score", json={**TRANSACTION, "user_id": "risky-user"}).json()["fraud_score"]
    calm_score = client.post("/score", json={**TRANSACTION, "user_id": "calm-user",
                                             "transaction_id": "synthetic-txn-0002"}).json()["fraud_score"]
    assert stub.calls and stub.calls[0][0] == "risky-user"
    assert risky_score > calm_score
    # Feature refs are namespaced for Feast: graph vs transaction feature views
    refs = stub.calls[0][1]
    assert "graph_features:pagerank" in refs and "transaction_features:txn_count_1h" in refs


def test_amount_zscore_is_derived_when_the_store_lacks_it(api):
    request = api.TransactionRequest(**TRANSACTION)
    features = api._apply_runtime_overrides({"amount_mean_7d": 100.0, "amount_std_7d": 10.0}, request)
    assert features["amount_zscore"] == pytest.approx(2.05)
    assert features["hour_of_day"] == 3


def test_request_derived_features_override_stale_store_values(api):
    request = api.TransactionRequest(**TRANSACTION)  # 2026-01-01 03:15 UTC, a Thursday
    stale = {"amount_mean_7d": 100.0, "amount_std_7d": 10.0, "amount_zscore": -9.0,
             "merchant_avg_amount": 50.0, "amount_vs_merchant_avg": 0.1,
             "hour_of_day": 0, "day_of_week": 0}
    features = api._apply_runtime_overrides(dict(stale), request)
    assert features["amount_zscore"] == pytest.approx(2.05)
    assert features["amount_vs_merchant_avg"] == pytest.approx(120.5 / 50.0)
    assert (features["hour_of_day"], features["day_of_week"]) == (3, 5)


def test_missing_merchant_average_defaults_ratio_to_one(api):
    request = api.TransactionRequest(**{**TRANSACTION, "timestamp": None})
    features = api._apply_runtime_overrides({}, request)
    assert features["amount_vs_merchant_avg"] == 1.0
    assert "hour_of_day" not in features


# --- fail-closed behaviour ---------------------------------------------------

def test_missing_model_returns_503_never_a_default_score(api, monkeypatch, tmp_path):
    monkeypatch.setenv("XGB_MODEL_PATH", str(tmp_path / "absent.json"))
    with TestClient(api.app) as test_client:
        health = test_client.get("/health").json()
        response = test_client.post("/score", json=TRANSACTION, headers={"X-API-Key": API_KEY})
    assert health["model_loaded"] is False and health["status"] == "degraded"
    assert response.status_code == 503
    assert "fraud_score" not in response.json()


def test_gat_flag_fails_closed_at_startup(api, monkeypatch):
    monkeypatch.setenv("GRAPHGUARD_ENABLE_GAT", "true")
    ctx = api.ModelContext()
    with pytest.raises(api.ServingConfigurationError, match="GAT scoring is not supported"):
        ctx.initialize()
    assert ctx.xgb_model is None and not ctx.is_ready


@pytest.mark.parametrize("value, expected", [("true", True), ("1", True), ("ON", True),
                                             ("false", False), ("", False), ("no", False)])
def test_gat_flag_parsing(api, value, expected):
    assert api.gat_requested({"GRAPHGUARD_ENABLE_GAT": value}) is expected
    assert api.gat_requested({}) is False


def test_correct_sha_pin_loads(api, monkeypatch, synthetic_model):
    _, report = synthetic_model
    monkeypatch.setenv("XGB_MODEL_SHA256", report["sha256"].upper())
    ctx = api.ModelContext()
    ctx.initialize()
    assert ctx.is_ready and ctx.model_sha256 == report["sha256"]


def test_wrong_sha_pin_refuses_to_serve(api, monkeypatch):
    monkeypatch.setenv("XGB_MODEL_SHA256", "0" * 64)
    ctx = api.ModelContext()
    with pytest.raises(api.ServingConfigurationError, match="SHA-256 mismatch"):
        ctx.initialize()
    assert ctx.xgb_model is None


def test_pin_without_model_file_refuses_to_start(api, monkeypatch, tmp_path):
    monkeypatch.setenv("XGB_MODEL_SHA256", "a" * 64)
    monkeypatch.setenv("XGB_MODEL_PATH", str(tmp_path / "absent.json"))
    with pytest.raises(api.ServingConfigurationError, match="no model exists"):
        api.ModelContext().initialize()


# --- auth and validation ------------------------------------------------------

def test_missing_and_wrong_api_key_are_rejected(client):
    assert client.post("/score", json=TRANSACTION, headers={"X-API-Key": ""}).status_code == 401
    assert client.post("/score", json=TRANSACTION, headers={"X-API-Key": API_KEY + "x"}).status_code == 401
    anonymous = TestClient(client.app)
    assert anonymous.post("/score", json=TRANSACTION).status_code == 401


def test_unconfigured_api_key_fails_closed(client, monkeypatch):
    monkeypatch.delenv("API_KEY")
    assert client.post("/score", json=TRANSACTION).status_code == 503


@pytest.mark.parametrize("patch", [{"amount": 0}, {"amount": -5}, {"amount": "lots"},
                                   {"user_id": None}, {"timestamp": "not-a-date"}])
def test_invalid_payloads_are_422(client, patch):
    assert client.post("/score", json={**TRANSACTION, **patch}).status_code == 422


def test_missing_required_field_is_422(client):
    body = {k: v for k, v in TRANSACTION.items() if k != "device_id"}
    assert client.post("/score", json=body).status_code == 422


# --- cache and metrics ----------------------------------------------------------

def test_cache_key_is_scoped_to_the_model_version(client, api):
    fake = FakeRedis()
    api.model_ctx.redis_client = fake
    first = client.post("/score", json=TRANSACTION).json()
    key = f"fraud_score:{api.model_ctx.model_version}:{TRANSACTION['user_id']}:{TRANSACTION['transaction_id']}"
    assert key in fake.store
    second = client.post("/score", json=TRANSACTION).json()
    assert second["cached"] is True
    assert second["fraud_score"] == pytest.approx(first["fraud_score"])
    assert second["model_version"] == api.model_ctx.model_version
    # A different model version must miss the cache.
    api.model_ctx.model_version = "xgboost-000000000000"
    third = client.post("/score", json=TRANSACTION).json()
    assert third["cached"] is False


def test_metrics_endpoint_exposes_prediction_series(client):
    client.post("/score", json=TRANSACTION)
    text = client.get("/metrics").text
    assert "fraud_predictions_total" in text
    assert "fraud_prediction_latency_seconds" in text
