"""Neo4j reads and writes behind the analyst GraphQL API.

Queries match the graph that `data-eng/consumers/graph_builder.py` writes:
(User)-[:PERFORMED]->(Transaction)-[:PAID_TO]->(Merchant) and
(Transaction)-[:USED_DEVICE]->(Device), with epoch-millisecond timestamps.

Failures are raised, never turned into empty results: an analyst must be able to
tell "nothing to review" from "the database is down".
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

import structlog

logger = structlog.get_logger(__name__)

#: Transactions at or above this score become analyst cases (the AUTO_DECLINE band in ml/serving/api.py).
CASE_SCORE = 0.7
#: Below this score the scoring API auto-approves.
APPROVE_SCORE = 0.3


class StoreUnavailable(Exception):
    """The graph database could not answer."""


class CaseNotFound(Exception):
    """The addressed node does not exist."""


class CaseStore(Protocol):
    def ping(self) -> None: ...
    def fraud_queue(self, status: Optional[str], limit: int, offset: int) -> tuple[list[dict], int]: ...
    def case(self, case_id: str) -> Optional[dict]: ...
    def update_case(self, case_id: str, **fields: Optional[str]) -> dict: ...
    def block_user(self, user_id: str, reason: str) -> dict: ...
    def metrics(self) -> dict[str, int]: ...
    def subgraph(self, user_id: str, hops: int) -> dict[str, list[dict]]: ...


def parse_timestamp(raw: Any) -> Optional[datetime]:
    """Epoch milliseconds, ISO text or a Neo4j DateTime to aware UTC; None when unreadable."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        if isinstance(raw, (int, float)):
            return datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
        value = raw.to_native() if hasattr(raw, "to_native") else datetime.fromisoformat(str(raw))
    except (ValueError, OverflowError, OSError):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


_CASE_FIELDS = """
  t.id AS id, coalesce(t.fraud_score, 0.0) AS fraud_score, coalesce(t.status, 'PENDING') AS status,
  t.amount AS amount, t.currency AS currency, t.timestamp AS timestamp, t.assigned_to AS assigned_to,
  t.ip_address AS ip_address, u.id AS user_id, m.id AS merchant_id, m.name AS merchant_name, d.id AS device_id
"""
_CASE_JOINS = """
OPTIONAL MATCH (u:User)-[:PERFORMED]->(t)
OPTIONAL MATCH (t)-[:PAID_TO]->(m:Merchant)
OPTIONAL MATCH (t)-[:USED_DEVICE]->(d:Device)
"""
_QUEUE_FILTER = """
MATCH (t:Transaction)
WHERE t.fraud_score >= $case_score AND ($status IS NULL OR coalesce(t.status, 'PENDING') = $status)
"""

QUEUE = _QUEUE_FILTER + """
WITH t ORDER BY t.timestamp DESC, t.id SKIP $offset LIMIT $limit
""" + _CASE_JOINS + "RETURN " + _CASE_FIELDS + " ORDER BY t.timestamp DESC, t.id"
QUEUE_COUNT = _QUEUE_FILTER + "RETURN count(t) AS total"
CASE = "MATCH (t:Transaction {id: $id})" + _CASE_JOINS + "RETURN " + _CASE_FIELDS + " LIMIT 1"

# Fixed property names: callers choose values, never Cypher.
UPDATE_CASE = """
MATCH (t:Transaction {id: $id})
SET t.status = coalesce($status, t.status),
    t.fraud_label = coalesce($label, t.fraud_label),
    t.notes = coalesce($notes, t.notes),
    t.assigned_to = coalesce($assigned_to, t.assigned_to),
    t.escalation_reason = coalesce($escalation_reason, t.escalation_reason),
    t.updated_at = timestamp()
WITH t
""" + _CASE_JOINS + "RETURN " + _CASE_FIELDS + " LIMIT 1"

BLOCK_USER = """
MATCH (u:User {id: $id})
SET u.is_blocked = true, u.blocked_reason = $reason, u.blocked_at = timestamp()
RETURN u.id AS id, u.created_at AS created_at, u.is_blocked AS is_blocked
"""

# Ingestion writes fraud_score = 0.0 until a transaction is scored, so 0 is "not scored", not "approved".
METRICS = """
MATCH (t:Transaction)
RETURN count(t) AS total,
  count(CASE WHEN t.fraud_score >= $case_score THEN 1 END) AS flagged,
  count(CASE WHEN t.fraud_score > 0 AND t.fraud_score < $approve_score THEN 1 END) AS auto_approved,
  count(CASE WHEN t.fraud_score >= $case_score THEN 1 END) AS auto_declined,
  count(CASE WHEN t.fraud_score >= $case_score AND coalesce(t.status, 'PENDING') = 'PENDING' THEN 1 END)
    AS pending_review
"""

# One row per transaction of the focus user and, for hops = 2, of users who share one of their devices.
SUBGRAPH = """
MATCH (focus:User {id: $user_id})-[:PERFORMED]->(own:Transaction)
OPTIONAL MATCH (own)-[:USED_DEVICE]->(shared:Device)
WITH focus, collect(DISTINCT shared) AS devices
CALL {
  WITH focus, devices
  UNWIND CASE WHEN $hops >= 2 THEN devices ELSE [] END AS device
  MATCH (device)<-[:USED_DEVICE]-(:Transaction)<-[:PERFORMED]-(peer:User)
  WHERE peer <> focus
  RETURN collect(DISTINCT peer)[..$max_peers] AS peers
}
UNWIND [focus] + peers AS u
MATCH (u)-[:PERFORMED]->(t:Transaction)
OPTIONAL MATCH (t)-[:PAID_TO]->(m:Merchant)
OPTIONAL MATCH (t)-[:USED_DEVICE]->(d:Device)
RETURN u.id AS user_id, m.id AS merchant_id, coalesce(m.name, m.id) AS merchant_name, d.id AS device_id,
  coalesce(t.amount, 0.0) AS amount, coalesce(t.fraud_score, 0.0) AS fraud_score
ORDER BY u = focus DESC, t.timestamp DESC
LIMIT $max_rows
"""


def build_subgraph(rows: list[dict]) -> dict[str, list[dict]]:
    """Collapse transaction rows into user, merchant and device nodes with summed edges.

    A node's risk is the highest score among its transactions, so it is derived from
    stored scores rather than assigned.
    """
    nodes: dict[tuple[str, str], dict] = {}
    edges: dict[tuple[str, str, str], dict] = {}

    def touch(kind: str, node_id: str, label: str, score: float) -> str:
        key = f"{kind.lower()}:{node_id}"
        node = nodes.setdefault((kind, node_id), {"id": key, "type": kind, "label": label, "risk_score": 0.0})
        node["risk_score"] = max(node["risk_score"], score)
        return key

    for row in rows:
        score = float(row["fraud_score"])
        user = touch("USER", row["user_id"], row["user_id"], score)
        for kind, prefix, edge_type in (("MERCHANT", "merchant", "PAID_TO"), ("DEVICE", "device", "USED_DEVICE")):
            node_id = row.get(f"{prefix}_id")
            if node_id is None:
                continue
            target = touch(kind, node_id, row.get(f"{prefix}_name") or node_id, score)
            edge = edges.setdefault((user, target, edge_type),
                                    {"source": user, "target": target, "type": edge_type, "amount": 0.0})
            edge["amount"] += float(row["amount"])

    for node in nodes.values():
        node["is_flagged"] = node["risk_score"] >= CASE_SCORE
    return {"nodes": list(nodes.values()), "edges": list(edges.values())}


class Neo4jCaseStore:
    """Synchronous driver with short timeouts; resolvers call it from a worker thread."""

    MAX_PEERS = 10
    MAX_ROWS = 200

    def __init__(self, driver: Any):
        self._driver = driver

    @classmethod
    def from_env(cls) -> "Neo4jCaseStore":
        from neo4j import GraphDatabase

        return cls(GraphDatabase.driver(
            os.getenv("NEO4J_URI", "bolt://localhost:7687"),
            auth=(os.getenv("NEO4J_USER", "neo4j"), os.getenv("NEO4J_PASSWORD", "graphguard_dev")),
            connection_timeout=2.0,
            connection_acquisition_timeout=3.0,
            max_transaction_retry_time=2.0,
        ))

    def _run(self, cypher: str, *, write: bool = False, **params: Any) -> list[dict]:
        from neo4j.exceptions import DriverError, Neo4jError

        def work(tx):
            return [record.data() for record in tx.run(cypher, params)]

        try:
            with self._driver.session() as session:
                return (session.execute_write if write else session.execute_read)(work)
        except (DriverError, Neo4jError, OSError) as error:
            logger.error("Graph store query failed", error_type=type(error).__name__, error=str(error))
            raise StoreUnavailable(type(error).__name__) from error

    def ping(self) -> None:
        self._run("RETURN 1 AS ok")

    def fraud_queue(self, status: Optional[str], limit: int, offset: int) -> tuple[list[dict], int]:
        rows = self._run(QUEUE, status=status, limit=limit, offset=offset, case_score=CASE_SCORE)
        total = self._run(QUEUE_COUNT, status=status, case_score=CASE_SCORE)[0]["total"]
        return rows, total

    def case(self, case_id: str) -> Optional[dict]:
        rows = self._run(CASE, id=case_id)
        return rows[0] if rows else None

    def update_case(self, case_id: str, **fields: Optional[str]) -> dict:
        params: dict[str, Optional[str]] = dict.fromkeys(
            ("status", "label", "notes", "assigned_to", "escalation_reason"))
        unknown = fields.keys() - params.keys()
        if unknown:
            raise TypeError(f"Unsupported case fields: {sorted(unknown)}")
        rows = self._run(UPDATE_CASE, write=True, id=case_id, **{**params, **fields})
        if not rows:
            raise CaseNotFound(case_id)
        return rows[0]

    def block_user(self, user_id: str, reason: str) -> dict:
        rows = self._run(BLOCK_USER, write=True, id=user_id, reason=reason)
        if not rows:
            raise CaseNotFound(user_id)
        return rows[0]

    def metrics(self) -> dict[str, int]:
        return self._run(METRICS, case_score=CASE_SCORE, approve_score=APPROVE_SCORE)[0]

    def subgraph(self, user_id: str, hops: int) -> dict[str, list[dict]]:
        return build_subgraph(self._run(
            SUBGRAPH, user_id=user_id, hops=hops, max_peers=self.MAX_PEERS, max_rows=self.MAX_ROWS))


_store: Optional[CaseStore] = None
_lock = threading.Lock()


def set_store(store: Optional[CaseStore]) -> None:
    """Install a store (tests, standalone server); None returns to the environment default."""
    global _store
    _store = store


def get_store() -> CaseStore:
    global _store
    with _lock:
        if _store is None:
            _store = Neo4jCaseStore.from_env()
        return _store
