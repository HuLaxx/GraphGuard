"""The analyst GraphQL API on a real, disposable Neo4j seeded through the ingestion Cypher.

Run with GRAPHGUARD_GRAPHQL_INTEGRATION=1 and NEO4J_URI / NEO4J_PASSWORD set. Synthetic data only.
"""
import os

import pytest

if os.getenv("GRAPHGUARD_GRAPHQL_INTEGRATION") != "1":
    pytest.skip("Set GRAPHGUARD_GRAPHQL_INTEGRATION=1 with a disposable Neo4j", allow_module_level=True)

from fastapi.testclient import TestClient
from neo4j import GraphDatabase

from backend.graphql.seed_synthetic import seed
from backend.graphql.server import create_app
from backend.graphql.store import Neo4jCaseStore, set_store

KEY = "integration-only-key"
QUEUE = """query($status: FraudStatus) { fraudQueue(status: $status) {
  totalCount items { id userId merchantName amountVal currencyCode fraudScore priority status createdAt } } }"""
METRICS = "{ dashboardMetrics { totalTransactions fraudRate autoApproved autoDeclined pendingReview p99LatencyMs } }"
GRAPH = """query($id: ID!, $hops: Int!) { suspiciousSubgraph(userId: $id, hops: $hops) {
  nodes { id type riskScore isFlagged } edges { source target type amount } nodeCount edgeCount } }"""
LABEL = "mutation($id: ID!, $label: FraudLabel!) { labelCase(id: $id, label: $label) { id status } }"


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("API_KEY", KEY)
    auth = (os.getenv("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"])
    with GraphDatabase.driver(os.environ["NEO4J_URI"], auth=auth) as driver:
        assert seed(driver) == 7
        yield TestClient(create_app(Neo4jCaseStore(driver)), headers={"X-API-Key": KEY})
        seed(driver, clear_only=True)
    set_store(None)


def ask(api, query, **variables):
    body = api.post("/graphql", json={"query": query, "variables": variables}).json()
    assert "errors" not in body, body
    return body["data"]


def test_ingested_transactions_appear_in_the_queue(api):
    queue = ask(api, QUEUE, status="PENDING")["fraudQueue"]
    assert queue["totalCount"] == 4
    assert [item["id"] for item in queue["items"]] == ["syn-txn-001", "syn-txn-002", "syn-txn-003", "syn-txn-004"]
    first = queue["items"][0]
    assert (first["amountVal"], first["currencyCode"], first["priority"]) == (1840.0, "GBP", "CRITICAL")
    assert first["merchantName"] == "syn-merchant-electronics"
    assert first["createdAt"].startswith("2026-09-21T")


def test_metrics_are_counted_from_the_graph(api):
    metrics = ask(api, METRICS)["dashboardMetrics"]
    assert metrics == {"totalTransactions": 7, "fraudRate": pytest.approx(4 / 7), "autoApproved": 2,
                       "autoDeclined": 4, "pendingReview": 4, "p99LatencyMs": None}


def test_two_hops_reveal_the_shared_device_ring(api):
    one = ask(api, GRAPH, id="syn-user-01", hops=1)["suspiciousSubgraph"]
    two = ask(api, GRAPH, id="syn-user-01", hops=2)["suspiciousSubgraph"]
    users = lambda graph: sorted(n["id"] for n in graph["nodes"] if n["type"] == "USER")  # noqa: E731
    assert users(one) == ["user:syn-user-01"]
    assert users(two) == ["user:syn-user-01", "user:syn-user-02", "user:syn-user-03"]
    ids = {n["id"] for n in two["nodes"]}
    assert all(e["source"] in ids and e["target"] in ids for e in two["edges"])
    device = [e for e in two["edges"] if e["target"] == "device:syn-device-ring"]
    assert {e["source"]: e["amount"] for e in device}["user:syn-user-01"] == pytest.approx(1840.00 + 455.25)


def test_a_user_with_no_transactions_has_an_empty_graph(api):
    assert ask(api, GRAPH, id="nobody", hops=2)["suspiciousSubgraph"]["nodeCount"] == 0


def test_labelled_case_leaves_the_pending_queue_and_is_persisted(api):
    assert ask(api, LABEL, id="syn-txn-002", label="LEGITIMATE")["labelCase"]["status"] == "RESOLVED_LEGITIMATE"
    pending = ask(api, QUEUE, status="PENDING")["fraudQueue"]
    assert "syn-txn-002" not in [item["id"] for item in pending["items"]]
    assert ask(api, QUEUE, status="RESOLVED_LEGITIMATE")["fraudQueue"]["totalCount"] == 1
    assert ask(api, METRICS)["dashboardMetrics"]["pendingReview"] == 3


def test_unknown_case_is_not_found(api):
    body = api.post("/graphql", json={"query": LABEL, "variables": {"id": "nope", "label": "FRAUD"}}).json()
    assert body["errors"][0]["extensions"]["code"] == "NOT_FOUND"


def test_unreachable_database_fails_fast_with_a_stable_code(monkeypatch):
    monkeypatch.setenv("NEO4J_URI", "bolt://127.0.0.1:1")
    client = TestClient(create_app(Neo4jCaseStore.from_env()))
    try:
        body = client.post("/graphql", json={"query": METRICS}).json()
        assert body["data"] == {"dashboardMetrics": None}
        assert body["errors"][0]["extensions"]["code"] == "STORE_UNAVAILABLE"
        assert client.get("/health").status_code == 503
    finally:
        set_store(None)
