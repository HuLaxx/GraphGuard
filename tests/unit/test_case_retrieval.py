"""Similar-case retrieval on Qdrant: data contract, embedders, PIT filter, gate, service.

Uses Qdrant's in-process local mode (exact search) so it needs no server; the
CI workflow repeats the evaluation against a real Qdrant container.
"""
import json
import math

import numpy as np
import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis

from ml.retrieval import metrics as M
from ml.retrieval.embedding import (
    EmbedderIntegrityError, LinearCaseEmbedder, fit_ring_discriminant, fit_standardized, random_projection,
)
from ml.retrieval.evaluate import check_gate, load_policy, main as evaluate_main, run
from ml.retrieval.service import ServiceConfigError, create_app
from ml.retrieval.store import ExactCaseIndex, QdrantCaseStore, point_id
from ml.retrieval.synthetic_cases import (
    CASE_FEATURES, dataset_fingerprint, feature_matrix, generate_cases, split_cases,
)

KEY = "test-retrieval-key-0123456789"


@pytest.fixture(scope="module")
def data():
    cases = generate_cases(seed=42)
    return cases, split_cases(cases, seed=42)


@pytest.fixture(scope="module")
def learned(data):
    return fit_ring_discriminant(list(data[1].train))


@pytest.fixture(scope="module")
def indexed(data, learned):
    client = QdrantClient(":memory:")
    store = QdrantCaseStore(client, "cases")
    store.recreate(learned.dim)
    index = list(data[1].index)
    vectors = learned.embed_cases(index)
    store.upsert(index, vectors, embedder_sha256=learned.sha256)
    return client, store, ExactCaseIndex(index, vectors)


# --- metrics -------------------------------------------------------------------------

def test_metrics_on_hand_computed_cases():
    retrieved = ["a", "x", "b", "y"]
    rel = frozenset({"a", "b", "c"})
    assert M.recall_at_k(retrieved, rel, 2) == pytest.approx(1 / 3)
    assert M.recall_at_k(retrieved, rel, 4) == pytest.approx(2 / 3)
    assert M.reciprocal_rank(["x", "b"], rel) == 0.5
    assert M.reciprocal_rank(["x"], rel) == 0.0
    ideal = 1 + 1 / math.log2(3) + 1 / math.log2(4)
    assert M.ndcg_at_k(retrieved, rel, 4) == pytest.approx((1 + 1 / math.log2(4)) / ideal)
    assert M.overlap_at_k(["a", "b"], ["b", "c"], 2) == 0.5
    assert M.nearest_rank([5, 1, 4, 2, 3], 50) == 3
    assert M.nearest_rank(list(range(1, 101)), 95) == 95
    with pytest.raises(ValueError):
        M.recall_at_k(["a"], frozenset(), 1)


# --- synthetic data contract -------------------------------------------------------------

def test_generator_is_deterministic_and_seed_sensitive():
    a, b = generate_cases(seed=7), generate_cases(seed=7)
    assert dataset_fingerprint(a) == dataset_fingerprint(b)
    assert dataset_fingerprint(a) != dataset_fingerprint(generate_cases(seed=8))
    assert all(len(c.features) == len(CASE_FEATURES) for c in a)
    assert all(c.closed_at_ms > c.opened_at_ms for c in a)
    assert len({c.case_id for c in a}) == len(a)


def test_split_is_by_ring_and_queries_are_point_in_time(data):
    cases, split = data
    train_rings = {c.ring_id for c in split.train if c.ring_id}
    index_rings = {c.ring_id for c in split.index if c.ring_id}
    assert train_rings and index_rings and not train_rings & index_rings
    by_id = {c.case_id: c for c in split.index}
    assert len(split.queries) > 150
    for q in split.queries:
        assert q.as_of_ms == q.case.opened_at_ms
        assert len(q.relevant) >= 2 and q.case.case_id not in q.relevant
        for rid in q.relevant:
            assert by_id[rid].ring_id == q.case.ring_id
            assert by_id[rid].closed_at_ms < q.as_of_ms
    # Some same-ring cases are in the future for some queries: the PIT filter has work to do.
    future_same_ring = sum(
        1 for q in split.queries for c in split.index
        if c.ring_id == q.case.ring_id and c.closed_at_ms >= q.as_of_ms and c.case_id != q.case.case_id)
    assert future_same_ring > 0


# --- embedders --------------------------------------------------------------------------

def test_embeddings_are_unit_norm_and_reject_bad_input(data, learned):
    vectors = learned.embed_cases(list(data[1].index)[:50])
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0)
    with pytest.raises(ValueError):
        learned.embed([[0.0] * (len(CASE_FEATURES) - 1)])
    bad = [0.0] * len(CASE_FEATURES)
    bad[3] = float("nan")
    with pytest.raises(ValueError):
        learned.embed([bad])


def test_ring_discriminant_matches_sklearn_lda_projection(data, learned):
    train = list(data[1].train)
    ring = [c for c in train if c.ring_id]
    z = (feature_matrix(ring) - learned.mean) / learned.scale
    lda = LinearDiscriminantAnalysis(solver="eigen", shrinkage="auto").fit(z, [c.ring_id for c in ring])
    expected = lda.transform(z)[:, :learned.dim] - (z.mean(axis=0) @ lda.scalings_[:, :learned.dim])
    expected /= np.linalg.norm(expected, axis=1, keepdims=True)
    assert np.allclose(learned.embed(feature_matrix(ring)), expected, atol=1e-9)


def test_embedder_round_trip_hash_pin_and_tamper(tmp_path, learned):
    path = tmp_path / "embedder.json"
    sha = learned.save(path)
    loaded = LinearCaseEmbedder.load(path, expected_sha256=sha)
    assert loaded.sha256 == sha
    x = np.random.default_rng(1).normal(size=(5, len(CASE_FEATURES)))
    assert np.array_equal(loaded.embed(x), learned.embed(x))
    with pytest.raises(EmbedderIntegrityError, match="SHA-256 mismatch"):
        LinearCaseEmbedder.load(path, expected_sha256="0" * 64)
    data = json.loads(path.read_text())
    data["feature_names"] = list(reversed(data["feature_names"]))
    path.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")))
    with pytest.raises(EmbedderIntegrityError, match="feature contract"):
        LinearCaseEmbedder.load(path)


def test_embedder_fit_is_deterministic(data):
    train = list(data[1].train)
    assert fit_ring_discriminant(train).sha256 == fit_ring_discriminant(train).sha256
    assert fit_standardized(train).sha256 == fit_standardized(train).sha256


# --- store ------------------------------------------------------------------------------

def test_upsert_is_idempotent_and_ring_truth_is_not_stored(data, learned):
    client = QdrantClient(":memory:")
    store = QdrantCaseStore(client, "idem")
    store.recreate(learned.dim)
    index = list(data[1].index)
    vectors = learned.embed_cases(index)
    store.upsert(index, vectors, embedder_sha256=learned.sha256, batch_size=100)
    store.upsert(index, vectors, embedder_sha256=learned.sha256, batch_size=37)
    assert store.count() == len(index)
    points, _ = client.scroll("idem", limit=5, with_payload=True)
    for p in points:
        assert "ring_id" not in p.payload and p.payload["synthetic"] is True
        assert p.id == point_id(p.payload["case_id"])
    assert store.embedder_sha256() == learned.sha256


def test_point_in_time_filter_excludes_future_cases_and_self(data, learned, indexed):
    _, store, exact = indexed
    split = data[1]
    leaked_without_filter = 0
    for q in split.queries[:80]:
        vec = learned.embed(q.case.features)[0]
        hits = store.search(vec, as_of_ms=q.as_of_ms, k=10, exclude_case_id=q.case.case_id)
        assert hits and all(h.closed_at_ms < q.as_of_ms for h in hits)
        assert q.case.case_id not in {h.case_id for h in hits}
        assert [h.case_id for h in hits] == [h.case_id for h in exact.search(
            vec, as_of_ms=q.as_of_ms, k=10, exclude_case_id=q.case.case_id)]
        naive = store.search(vec, as_of_ms=None, k=10, exclude_case_id=q.case.case_id)
        leaked_without_filter += sum(1 for h in naive if h.closed_at_ms >= q.as_of_ms)
    assert leaked_without_filter > 0  # the filter is doing real work


def test_typology_filter(data, learned, indexed):
    _, store, _ = indexed
    q = data[1].queries[0]
    hits = store.search(learned.embed(q.case.features)[0], as_of_ms=q.as_of_ms, k=10,
                        typology="card_testing")
    assert hits and all(h.typology == "card_testing" for h in hits)


# --- evaluation and release gate --------------------------------------------------------------

def test_learned_metric_beats_baseline_and_passes_gate():
    report = run(QdrantClient(":memory:"), backend="local", seed=42)
    baseline, learned = report["results"]
    k = report["policy"]["k"]
    assert learned["metrics"][f"recall@{k}"] > baseline["metrics"][f"recall@{k}"] + 0.10
    assert learned["point_in_time_violations"] == 0
    assert learned["metrics"][f"ann_overlap@{k}"] == 1.0  # local mode is exact
    assert learned["ingest"]["idempotent"]
    assert learned["future_share_of_top_k_without_pit_filter"] > 0.1
    assert report["gate"]["passed"], report["gate"]["reasons"]


def test_gate_rejects_a_useless_embedder(data):
    train = list(data[1].train)
    report = run(QdrantClient(":memory:"), backend="local", seed=42,
                 embedders=[fit_standardized(train), random_projection()])
    assert not report["gate"]["passed"]
    assert any(r.startswith("recall@10") for r in report["gate"]["reasons"])


def test_gate_rejects_point_in_time_leakage_and_low_overlap():
    policy = load_policy()
    good = {"embedder": "x", "metrics": {"recall@10": 0.9, "mrr": 0.9, "ndcg@10": 0.9, "ann_overlap@10": 1.0},
            "point_in_time_violations": 0, "ingest": {"idempotent": True}}
    base = {"embedder": "b", "metrics": {"recall@10": 0.6}}
    assert check_gate(good, base, policy) == (True, [])
    leaky = {**good, "point_in_time_violations": 3}
    ok, reasons = check_gate(leaky, base, policy)
    assert not ok and any("point_in_time" in r for r in reasons)
    approx = {**good, "metrics": {**good["metrics"], "ann_overlap@10": 0.8}}
    assert not check_gate(approx, base, policy)[0]
    no_lift = {**good, "metrics": {**good["metrics"], "recall@10": 0.65}}
    assert not check_gate(no_lift, base, policy)[0]
    not_idem = {**good, "ingest": {"idempotent": False}}
    assert not check_gate(not_idem, base, policy)[0]


def test_cli_writes_reports_and_embedder(tmp_path):
    code = evaluate_main(["--report-dir", str(tmp_path), "--embedder-out", str(tmp_path / "emb.json")])
    assert code == 0
    report = json.loads((tmp_path / "retrieval-eval.json").read_text())
    assert report["synthetic_only"] is True and report["gate"]["passed"]
    assert LinearCaseEmbedder.load(tmp_path / "emb.json").sha256 == report["results"][-1]["embedder_sha256"]
    assert "Release gate" in (tmp_path / "retrieval-eval.md").read_text()


# --- service ------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def api(indexed, learned):
    client, _, _ = indexed
    return TestClient(create_app(client=client, embedder=learned, collection="cases", api_key=KEY))


def _body(q, **extra):
    return {"features": q.case.feature_dict(), "as_of_ms": q.as_of_ms, "k": 10,
            "exclude_case_id": q.case.case_id, **extra}


def test_service_returns_point_in_time_neighbours_matching_store(api, data, learned, indexed):
    _, store, _ = indexed
    for q in data[1].queries[:25]:
        r = api.post("/v1/similar-cases", json=_body(q), headers={"X-API-Key": KEY})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["point_in_time"] and body["synthetic_only"] and body["embedder_sha256"] == learned.sha256
        got = [n["case_id"] for n in body["neighbours"]]
        direct = store.search(learned.embed(q.case.features)[0], as_of_ms=q.as_of_ms, k=10,
                              exclude_case_id=q.case.case_id)
        assert got == [h.case_id for h in direct]
        assert all(n["closed_at_ms"] < q.as_of_ms for n in body["neighbours"])
        assert all("ring_id" not in n for n in body["neighbours"])


def test_service_auth(api, data):
    body = _body(data[1].queries[0])
    assert api.post("/v1/similar-cases", json=body).status_code == 401
    assert api.post("/v1/similar-cases", json=body, headers={"X-API-Key": KEY + "x"}).status_code == 401
    assert api.get("/health").status_code == 200


@pytest.mark.parametrize("mutate", [
    lambda b: b.update(ring_id="SECRET-MARKER"),
    lambda b: b["features"].update(log_amount_sum_24h="SECRET-MARKER"),
    lambda b: b["features"].update(log_amount_sum_24h=True),
    lambda b: b["features"].pop("hour_of_day_sin"),
    lambda b: b["features"].update(extra_feature=1.0),
    lambda b: b.update(k=0),
    lambda b: b.update(k=51),
    lambda b: b.update(as_of_ms=-1),
    lambda b: b.update(as_of_ms="1767225600000"),
    lambda b: b.update(typology="SECRET-MARKER"),
    lambda b: b.update(exclude_case_id="SECRET-MARKER"),
])
def test_service_rejects_invalid_requests_without_echo(api, data, mutate):
    body = json.loads(json.dumps(_body(data[1].queries[0])))
    mutate(body)
    r = api.post("/v1/similar-cases", json=body, headers={"X-API-Key": KEY})
    assert r.status_code == 422
    assert "SECRET-MARKER" not in r.text


def test_service_rejects_non_finite_json(api, data):
    body = json.dumps(_body(data[1].queries[0]))
    q = data[1].queries[0]
    raw = body.replace(json.dumps(q.case.feature_dict()["log_amount_sum_24h"]), "Infinity", 1)
    r = api.post("/v1/similar-cases", content=raw, headers={"X-API-Key": KEY, "Content-Type": "application/json"})
    assert r.status_code == 422


def test_service_accepts_integer_features_and_typology_filter(api, data):
    q = data[1].queries[0]
    body = _body(q, typology="mule_ring")
    body["features"] = {k: int(round(v)) for k, v in body["features"].items()}
    r = api.post("/v1/similar-cases", json=body, headers={"X-API-Key": KEY})
    assert r.status_code == 200
    assert all(n["typology"] == "mule_ring" for n in r.json()["neighbours"])


def test_service_metrics_and_ready(api):
    ready = api.get("/ready").json()
    assert ready["status"] == "ready" and ready["points"] > 0
    text = api.get("/metrics").text
    assert 'graphguard_retrieval_requests_total{outcome="ok"}' in text
    assert 'graphguard_retrieval_requests_total{outcome="invalid"}' in text
    assert 'graphguard_retrieval_requests_total{outcome="unauthorised"}' in text
    assert "graphguard_retrieval_latency_seconds_bucket" in text


def test_service_refuses_to_start_on_bad_config(indexed, learned, data):
    client, _, _ = indexed
    with pytest.raises(ServiceConfigError, match="at least 16"):
        create_app(client=client, embedder=learned, collection="cases", api_key="short")
    with pytest.raises(ServiceConfigError, match="does not exist"):
        create_app(client=client, embedder=learned, collection="missing", api_key=KEY)
    other = fit_standardized(list(data[1].train))
    with pytest.raises(ServiceConfigError, match="embedder mismatch"):
        create_app(client=client, embedder=other, collection="cases", api_key=KEY)
    QdrantCaseStore(client, "empty").recreate(learned.dim)
    with pytest.raises(ServiceConfigError, match="empty"):
        create_app(client=client, embedder=learned, collection="empty", api_key=KEY)


def test_service_returns_503_when_store_fails(indexed, learned, data):
    client, _, _ = indexed
    app = create_app(client=client, embedder=learned, collection="cases", api_key=KEY)

    def broken(*args, **kwargs):
        raise ConnectionError("qdrant down at 10.0.0.1")

    app.state.store.search = broken
    r = TestClient(app).post("/v1/similar-cases", json=_body(data[1].queries[0]), headers={"X-API-Key": KEY})
    assert r.status_code == 503 and "10.0.0.1" not in r.text
