"""End-to-end tests: release gate -> MLflow registry -> champion scoring API.

Each registry here is a throwaway local MLflow store (SQLite + file artifacts)
built by the real ``ml.registry.release_gate.run``. No server, no cloud.
SYNTHETIC ONLY: the model is trained on the repo's seeded generator.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("mlflow")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from mlflow.tracking import MlflowClient  # noqa: E402

from ml.registry import release_gate  # noqa: E402
from ml.registry.champion import (  # noqa: E402
    ChampionLoadError, artifact_tree_sha256, load_champion,
)
from ml.serving.champion_service import Settings, create_app  # noqa: E402
from ml.training.pit_baselines import (  # noqa: E402
    FEATURE_COLUMNS, chronological_split, make_synthetic_dataset, to_xy,
)

NAME = "graphguard-fraud-xgboost-synthetic"
API_KEY = "test-scoring-key-0123456789"
ADMIN_KEY = "test-admin-key-9876543210"


def _registry(workspace: Path) -> str:
    report = release_gate.run(workspace, count=720, seed=42, sabotage=None)
    assert report["gate"]["passed"], report
    return report["tracking_uri"]


def _client(uri: str) -> MlflowClient:
    return MlflowClient(tracking_uri=uri, registry_uri=uri)


def _settings(uri: str, admin: str | None = ADMIN_KEY) -> Settings:
    return Settings(tracking_uri=uri, api_key=API_KEY, admin_api_key=admin)


def _app(uri: str, **kwargs):
    return create_app(_settings(uri, **kwargs), client=_client(uri))


def _test_rows():
    splits = chronological_split(make_synthetic_dataset(count=720, seed=42))
    return splits["test"]


def _payload(row) -> dict:
    return {name: float(row["features"][name]) for name in FEATURE_COLUMNS}


@pytest.fixture(scope="module")
def registry(tmp_path_factory):
    return _registry(tmp_path_factory.mktemp("champion-registry"))


@pytest.fixture(scope="module")
def http(registry):
    return TestClient(_app(registry))


AUTH = {"X-API-Key": API_KEY}


# --------------------------------------------------------------------- serving

def test_model_card_reports_verified_champion(http):
    body = http.get("/model").json()
    assert body["name"] == NAME and body["alias"] == "champion" and body["version"] == "1"
    assert body["uri"] == f"models:/{NAME}@champion"
    assert body["release_gate"] == "passed"
    assert body["feature_columns"] == list(FEATURE_COLUMNS)
    assert len(body["artifact_sha256"]) == 64
    assert 0.0 < body["validation_threshold"] < 1.0
    assert body["test_metrics_synthetic"]["roc_auc"] >= 0.90
    assert "SYNTHETIC" in body["scope"]
    assert http.get("/health").json() == {"status": "ok"}
    assert http.get("/ready").json()["model"]["version"] == "1"


def test_single_score_matches_registered_model(http, registry):
    rows = _test_rows()
    champion = load_champion(_client(registry), NAME)
    x, _ = to_xy(rows[:5])
    expected = champion.predict(x)
    for row, want in zip(rows[:5], expected):
        response = http.post("/score", json={"features": _payload(row)}, headers=AUTH)
        assert response.status_code == 200, response.text
        body = response.json()
        assert math.isclose(body["score"], float(want), rel_tol=0, abs_tol=1e-9)
        assert body["above_validation_threshold"] == (body["score"] > body["validation_threshold"])
        assert body["status"] == "RESEARCH_SCORE_ONLY_NO_AUTOMATED_DECISION"
        assert body["model"]["version"] == "1"


def test_batch_parity_with_registry_reload_on_full_test_split(http, registry):
    """Every synthetic test row: HTTP score == mlflow.xgboost.load_model(models:/...@champion)."""
    import mlflow.xgboost

    rows = _test_rows()
    x, _ = to_xy(rows)
    reference = mlflow.xgboost.load_model(
        _client(registry).get_model_version_download_uri(NAME, "1")
    ).predict_proba(x)[:, 1]
    response = http.post("/score/batch", json={"items": [_payload(r) for r in rows]}, headers=AUTH)
    assert response.status_code == 200, response.text
    served = np.asarray(response.json()["scores"])
    assert served.shape == (len(rows),) == (144,)
    assert np.max(np.abs(served - reference)) <= 1e-9


# ------------------------------------------------------------ auth and schema

@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong-key-wrong-key"}, {"X-API-Key": API_KEY[:-1]}])
def test_scoring_requires_the_api_key(http, headers):
    row = _test_rows()[0]
    assert http.post("/score", json={"features": _payload(row)}, headers=headers).status_code == 401


def _mutated(**changes):
    payload = _payload(_test_rows()[0])
    for key, value in changes.items():
        if value is ...:
            payload.pop(key)
        else:
            payload[key] = value
    return payload


@pytest.mark.parametrize("features", [
    _mutated(current_amount=...),                       # missing feature
    _mutated(synthetic_label=1),                        # label leakage attempt
    _mutated(user_id=7),                                # identity field
    _mutated(current_amount=-1.0),                      # negative
    _mutated(current_amount="12.5"),                    # string coerced? no
    _mutated(user_txn_count_24h=True),                  # boolean
    _mutated(current_amount=None),                      # null
])
def test_invalid_feature_vectors_are_422(http, features):
    response = http.post("/score", json={"features": features}, headers=AUTH)
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_non_finite_json_is_rejected(http, value):
    import json

    body = json.dumps({"features": _mutated(current_amount=value)})  # emits NaN / Infinity
    response = http.post("/score", content=body, headers={**AUTH, "content-type": "application/json"})
    assert response.status_code == 422


def test_extra_top_level_field_and_batch_limits(http):
    row = _payload(_test_rows()[0])
    assert http.post("/score", json={"features": row, "label": 1}, headers=AUTH).status_code == 422
    assert http.post("/score/batch", json={"items": []}, headers=AUTH).status_code == 422
    assert http.post("/score/batch", json={"items": [row] * 257}, headers=AUTH).status_code == 422


def test_oversized_body_is_413(http):
    response = http.post(
        "/score", content=b"{" + b" " * (300 * 1024) + b"}",
        headers={**AUTH, "content-type": "application/json"},
    )
    assert response.status_code == 413


def test_prometheus_metrics_expose_model_and_traffic(http):
    http.post("/score", json={"features": _payload(_test_rows()[0])}, headers=AUTH)
    text = http.get("/metrics").text
    assert 'graphguard_champion_model_info{artifact_sha12=' in text
    assert f'name="{NAME}",version="1"' in text
    assert 'graphguard_champion_requests_total{route="/score",status="200"}' in text
    assert "graphguard_champion_request_seconds_bucket" in text
    assert 'graphguard_champion_rejections_total{reason="auth"}' in text
    assert 'graphguard_champion_rejections_total{reason="validation"}' in text


def test_reload_requires_admin_key_and_is_disabled_without_one(http, registry):
    assert http.post("/admin/reload").status_code == 401
    assert http.post("/admin/reload", headers={"X-Admin-Key": API_KEY}).status_code == 401
    unchanged = http.post("/admin/reload", headers={"X-Admin-Key": ADMIN_KEY})
    assert unchanged.status_code == 200 and unchanged.json()["outcome"] == "unchanged"
    no_admin = TestClient(_app(registry, admin=None))
    assert no_admin.post("/admin/reload", headers={"X-Admin-Key": ADMIN_KEY}).status_code == 403


# -------------------------------------------------------------- fail closed

@pytest.mark.parametrize("settings", [
    Settings(tracking_uri="sqlite:///x.db", api_key="short"),
    Settings(tracking_uri="sqlite:///x.db", api_key=API_KEY, admin_api_key=API_KEY),
    Settings(tracking_uri="sqlite:///x.db", api_key=API_KEY, admin_api_key="tiny"),
])
def test_weak_or_reused_keys_refuse_to_start(settings):
    with pytest.raises(ChampionLoadError):
        create_app(settings, client=object())


def test_missing_tracking_uri_refuses_to_start():
    with pytest.raises(ChampionLoadError, match="MLFLOW_TRACKING_URI"):
        Settings.from_env({"GRAPHGUARD_API_KEY": API_KEY})


def test_empty_registry_refuses_to_start(tmp_path):
    uri = f"sqlite:///{(tmp_path / 'empty.db').resolve()}"
    with pytest.raises(ChampionLoadError, match="No model version"):
        _app(uri)


def test_tampered_artifact_refuses_to_start(tmp_path):
    uri = _registry(tmp_path / "tamper")
    client = _client(uri)
    source = client.get_model_version_download_uri(NAME, "1")
    model_dir = Path(source.removeprefix("file://"))
    weights = next(p for p in model_dir.iterdir() if p.name.startswith("model."))
    weights.write_bytes(weights.read_bytes() + b" ")
    with pytest.raises(ChampionLoadError, match="SHA-256 mismatch"):
        _app(uri)


def test_artifact_hash_ignores_registry_bookkeeping_only(tmp_path):
    (tmp_path / "model.xgb").write_bytes(b"weights")
    before = artifact_tree_sha256(tmp_path)
    (tmp_path / "registered_model_meta").write_text("model_name: x")
    assert artifact_tree_sha256(tmp_path) == before
    (tmp_path / "MLmodel").write_text("flavors: {}")
    assert artifact_tree_sha256(tmp_path) != before


# ------------------------------------------------------- registry lifecycle

def test_alias_lifecycle_hot_reload(tmp_path):
    """clean v1 -> sabotaged v2 rejected -> clean v3 promoted -> forced bad alias."""
    workspace = tmp_path / "lifecycle"
    uri = _registry(workspace)
    http = TestClient(_app(uri))
    admin = {"X-Admin-Key": ADMIN_KEY}
    row = {"features": _payload(_test_rows()[0])}
    assert http.post("/score", json=row, headers=AUTH).json()["model"]["version"] == "1"

    rejected = release_gate.run(workspace, count=720, seed=42, sabotage="shuffled-train-labels")
    assert not rejected["gate"]["passed"] and rejected["model_version"] == "2"
    assert http.post("/admin/reload", headers=admin).json()["outcome"] == "unchanged"

    promoted = release_gate.run(workspace, count=720, seed=42, sabotage=None)
    assert promoted["gate"]["passed"] and promoted["model_version"] == "3"
    swap = http.post("/admin/reload", headers=admin)
    assert swap.status_code == 200
    assert swap.json() | {"model": None} == {
        "outcome": "swapped", "previous_version": "1", "serving_version": "3", "model": None,
    }
    assert http.post("/score", json=row, headers=AUTH).json()["model"]["version"] == "3"

    # An operator (or attacker) points champion at the gate-rejected version.
    client = _client(uri)
    client.set_registered_model_alias(NAME, "champion", "2")
    refused = http.post("/admin/reload", headers=admin)
    assert refused.status_code == 409
    assert refused.json()["outcome"] == "rejected"
    assert "did not pass the release gate" in refused.json()["reason"]
    assert refused.json()["serving_version"] == "3"
    assert http.post("/score", json=row, headers=AUTH).json()["model"]["version"] == "3"
    # And a fresh process would refuse to start on that alias at all.
    with pytest.raises(ChampionLoadError, match="did not pass the release gate"):
        _app(uri)

    metrics = http.get("/metrics").text
    for outcome in ("unchanged", "swapped", "rejected"):
        assert f'graphguard_champion_reloads_total{{outcome="{outcome}"}} 1.0' in metrics
    assert f'name="{NAME}",version="3"}} 1.0' in metrics
    assert f'name="{NAME}",version="1"}} 0.0' in metrics

    # Rollback is an alias move back to an earlier gate-passed version + reload.
    client.set_registered_model_alias(NAME, "champion", "1")
    rollback = http.post("/admin/reload", headers=admin).json()
    assert (rollback["outcome"], rollback["previous_version"], rollback["serving_version"]) == ("swapped", "3", "1")
    assert http.post("/score", json=row, headers=AUTH).json()["model"]["version"] == "1"
    metrics = http.get("/metrics").text
    assert f'name="{NAME}",version="1"}} 1.0' in metrics
    assert f'name="{NAME}",version="3"}} 0.0' in metrics
