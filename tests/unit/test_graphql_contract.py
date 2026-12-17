"""GraphQL contract for the analyst dashboard.

The property under test: the API never reports an outage, a missing case or an
unmeasured number as if it were data. The store is an in-memory stand-in here;
tests/integration/test_graphql_neo4j.py runs the same resolvers on real Neo4j.
"""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("strawberry")

from backend.graphql.resolvers import schema  # noqa: E402
from backend.graphql.store import CaseNotFound, StoreUnavailable, parse_timestamp, set_store  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
EPOCH_MS = 1_765_000_000_000


class MemoryStore:
    """Minimal in-memory store. `down=True` makes every call fail like a dead database."""

    def __init__(self, rows=None, down=False):
        self.rows = {row["id"]: dict(row) for row in rows or []}
        self.down = down
        self.writes = []

    def _check(self):
        if self.down:
            raise StoreUnavailable("bolt://secret-host:7687 refused")

    def fraud_queue(self, status, limit, offset):
        self._check()
        rows = [r for r in self.rows.values() if status in (None, r["status"])]
        return rows[offset:offset + limit], len(rows)

    def case(self, case_id):
        self._check()
        return self.rows.get(case_id)

    def update_case(self, case_id, **fields):
        self._check()
        if case_id not in self.rows:
            raise CaseNotFound(case_id)
        self.writes.append((case_id, fields))
        self.rows[case_id].update({k: v for k, v in fields.items() if v is not None})
        return self.rows[case_id]

    def block_user(self, user_id, reason):
        self._check()
        raise CaseNotFound(user_id)

    def metrics(self):
        self._check()
        return {"total": len(self.rows), "flagged": len(self.rows), "auto_approved": 0,
                "auto_declined": 0, "pending_review": len(self.rows)}

    def subgraph(self, user_id, hops):
        self._check()
        return {"nodes": [], "edges": []}


def row(case_id="txn-1", **over):
    return {"id": case_id, "fraud_score": 0.93, "status": "PENDING", "amount": 1250.5, "currency": "GBP",
            "timestamp": EPOCH_MS, "user_id": "user-1", "merchant_id": "merchant-1", **over}


@pytest.fixture
def use_store():
    yield set_store
    set_store(None)


def run(query, variables=None, key=None):
    headers = {"X-API-Key": key} if key else {}
    ctx = {"request": SimpleNamespace(headers=headers)}
    return asyncio.run(schema.execute(query, variable_values=variables, context_value=ctx))


DASHBOARD = """query {
  dashboardMetrics { totalTransactions fraudRate avgLatencyMs p99LatencyMs modelAccuracy }
  fraudQueue(limit: 20, status: PENDING) { items { id currencyCode amountVal createdAt priority } totalCount }
}"""
LABEL = """mutation($id: ID!, $label: FraudLabel!) { labelCase(id: $id, label: $label) { id status } }"""


def test_epoch_millis_written_by_ingestion_reach_the_queue(use_store):
    use_store(MemoryStore([row()]))
    result = run(DASHBOARD)
    assert result.errors is None
    item = result.data["fraudQueue"]["items"][0]
    assert item["createdAt"] == datetime.fromtimestamp(EPOCH_MS / 1000, tz=timezone.utc).isoformat()


def test_stored_currency_is_reported_not_a_hardcoded_usd(use_store):
    use_store(MemoryStore([row(currency="GBP")]))
    assert run(DASHBOARD).data["fraudQueue"]["items"][0]["currencyCode"] == "GBP"


def test_unmeasured_numbers_are_null_not_invented(use_store):
    use_store(MemoryStore([row()]))
    metrics = run(DASHBOARD).data["dashboardMetrics"]
    assert metrics["totalTransactions"] == 1
    assert (metrics["avgLatencyMs"], metrics["p99LatencyMs"], metrics["modelAccuracy"]) == (None, None, None)


def test_outage_is_an_error_not_an_empty_queue(use_store):
    use_store(MemoryStore(down=True))
    result = run(DASHBOARD)
    assert result.data == {"dashboardMetrics": None, "fraudQueue": None}
    assert {e.extensions["code"] for e in result.errors} == {"STORE_UNAVAILABLE"}
    assert "secret-host" not in " ".join(e.message for e in result.errors)


def test_empty_store_is_data_with_no_errors(use_store):
    use_store(MemoryStore([]))
    result = run(DASHBOARD)
    assert result.errors is None
    assert result.data["fraudQueue"] == {"items": [], "totalCount": 0}


def test_label_failure_is_reported_instead_of_an_optimistic_success(use_store, monkeypatch):
    monkeypatch.setenv("API_KEY", "k" * 20)
    use_store(MemoryStore(down=True))
    result = run(LABEL, {"id": "txn-1", "label": "LEGITIMATE"}, key="k" * 20)
    assert result.errors[0].extensions["code"] == "STORE_UNAVAILABLE"


def test_labelling_an_unknown_case_is_not_found(use_store, monkeypatch):
    monkeypatch.setenv("API_KEY", "k" * 20)
    use_store(MemoryStore([]))
    result = run(LABEL, {"id": "nope", "label": "FRAUD"}, key="k" * 20)
    assert result.errors[0].extensions["code"] == "NOT_FOUND"


@pytest.mark.parametrize("label,status", [
    ("FRAUD", "RESOLVED_FRAUD"), ("LEGITIMATE", "RESOLVED_LEGITIMATE"), ("NEEDS_MORE_INFO", "IN_REVIEW"),
])
def test_label_maps_to_status_and_leaves_the_pending_queue(use_store, monkeypatch, label, status):
    monkeypatch.setenv("API_KEY", "k" * 20)
    store = MemoryStore([row("txn-1"), row("txn-2")])
    use_store(store)
    result = run(LABEL, {"id": "txn-1", "label": label}, key="k" * 20)
    assert result.errors is None
    assert result.data["labelCase"] == {"id": "txn-1", "status": status}
    assert [i["id"] for i in run(DASHBOARD).data["fraudQueue"]["items"]] == ["txn-2"]


@pytest.mark.parametrize("key", [None, "wrong"])
def test_mutations_require_the_key_and_write_nothing_without_it(use_store, monkeypatch, key):
    monkeypatch.setenv("API_KEY", "k" * 20)
    store = MemoryStore([row()])
    use_store(store)
    result = run(LABEL, {"id": "txn-1", "label": "FRAUD"}, key=key)
    assert result.errors[0].extensions["code"] == "UNAUTHENTICATED"
    assert store.writes == []


def test_escalate_and_assign_persist(use_store, monkeypatch):
    monkeypatch.setenv("API_KEY", "k" * 20)
    store = MemoryStore([row()])
    use_store(store)
    run('mutation { escalateCase(id: "txn-1", reason: "ring") { id status } }', key="k" * 20)
    assert store.rows["txn-1"]["status"] == "ESCALATED"
    run('mutation { assignCase(caseId: "txn-1", investigatorId: "inv-9") { id status } }', key="k" * 20)
    assert store.rows["txn-1"]["status"] == "IN_REVIEW"
    assert store.rows["txn-1"]["assigned_to"] == "inv-9"


def test_rule_based_explanation_says_it_is_not_shap(use_store):
    use_store(MemoryStore([row()]))
    query = """query($id: ID!) { shapExplanation(transactionId: $id) {
      method predictionValue plainEnglish features { name shapValue } } }"""
    found = run(query, {"id": "txn-1"}).data["shapExplanation"]
    assert found["method"] == "heuristic-rules"
    assert found["predictionValue"] == 0.93
    assert "Model Confidence" not in [f["name"] for f in found["features"]]
    assert run(query, {"id": "missing"}).data["shapExplanation"] is None


def test_query_limits_are_bounded(use_store):
    seen = {}

    class Spy(MemoryStore):
        def fraud_queue(self, status, limit, offset):
            seen.update(limit=limit, offset=offset)
            return super().fraud_queue(status, limit, offset)

        def subgraph(self, user_id, hops):
            seen["hops"] = hops
            return super().subgraph(user_id, hops)

    use_store(Spy([row()]))
    run("query { fraudQueue(limit: 100000, offset: -5) { totalCount } }")
    run('query { suspiciousSubgraph(userId: "u", hops: 50) { nodeCount } }')
    assert seen == {"limit": 100, "offset": 0, "hops": 2}


@pytest.mark.parametrize("raw,expected", [
    (EPOCH_MS, datetime.fromtimestamp(EPOCH_MS / 1000, tz=timezone.utc)),
    ("2026-12-17T10:00:00+00:00", datetime(2026, 12, 17, 10, tzinfo=timezone.utc)),
    ("2026-12-17T10:00:00", datetime(2026, 12, 17, 10, tzinfo=timezone.utc)),
    (None, None), ("not a date", None), (True, None), (10 ** 30, None),
])
def test_parse_timestamp(raw, expected):
    assert parse_timestamp(raw) == expected


def test_committed_sdl_matches_the_resolvers():
    committed = (ROOT / "backend/graphql/schema.graphql").read_text(encoding="utf-8")
    assert committed.strip() == schema.as_str().strip(), (
        "Run: strawberry export-schema backend.graphql.resolvers:schema > backend/graphql/schema.graphql")


def test_health_reports_the_store_state(use_store):
    from fastapi.testclient import TestClient

    from backend.graphql.server import create_app

    class Pingable(MemoryStore):
        def ping(self):
            self._check()

    store = Pingable([row()])
    client = TestClient(create_app(store))
    assert client.get("/health").json() == {"status": "healthy", "store": "up"}
    store.down = True
    response = client.get("/health")
    assert (response.status_code, response.json()) == (503, {"status": "degraded", "store": "down"})


def test_subgraph_derives_risk_and_sums_edges_from_rows():
    from backend.graphql.store import build_subgraph

    def tx(user, device, amount, score):
        return {"user_id": user, "merchant_id": "m", "merchant_name": "Shop", "device_id": device,
                "amount": amount, "fraud_score": score}

    graph = build_subgraph([tx("a", "d", 10.0, 0.95), tx("a", "d", 5.0, 0.1), tx("b", "d", 1.0, 0.2)])
    risk = {n["id"]: (n["risk_score"], n["is_flagged"]) for n in graph["nodes"]}
    assert risk == {"user:a": (0.95, True), "user:b": (0.2, False), "merchant:m": (0.95, True), "device:d": (0.95, True)}
    amounts = {(e["source"], e["target"]): e["amount"] for e in graph["edges"]}
    assert amounts == {("user:a", "merchant:m"): 15.0, ("user:a", "device:d"): 15.0,
                       ("user:b", "merchant:m"): 1.0, ("user:b", "device:d"): 1.0}


def test_seed_uses_the_consumers_own_write_query():
    from backend.graphql.seed_synthetic import ingestion_cypher, synthetic_transactions

    cypher = ingestion_cypher()
    assert "PERFORMED" in cypher and "USED_DEVICE" in cypher and "PAID_TO" in cypher
    rows = synthetic_transactions()
    assert all(row["transaction_id"].startswith("syn-") and row["user_id"].startswith("syn-") for row in rows)
