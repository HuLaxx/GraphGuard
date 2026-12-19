"""Seed a small SYNTHETIC fraud ring into a local Neo4j for the analyst demo and CI.

    NEO4J_PASSWORD=... python -m backend.graphql.seed_synthetic [--clear-only]

Transactions are written with the exact Cypher the Kafka consumer uses, so the dashboard
is exercised against the pipeline's own graph shape. Scores are fixed illustration
values, not model output. Only loopback databases are accepted.
"""
import argparse
import ast
import hashlib
import os
from pathlib import Path
from urllib.parse import urlsplit

GRAPH_BUILDER = Path(__file__).resolve().parents[2] / "data-eng" / "consumers" / "graph_builder.py"
BASE_MS = 1_790_000_000_000
LOOPBACK = {"localhost", "127.0.0.1", "::1"}

# user, merchant, device, amount, score. The first three users share one device.
ROWS = [
    ("syn-user-01", "syn-merchant-electronics", "syn-device-ring", 1840.00, 0.96),
    ("syn-user-02", "syn-merchant-electronics", "syn-device-ring", 1210.50, 0.91),
    ("syn-user-03", "syn-merchant-giftcards", "syn-device-ring", 960.00, 0.84),
    ("syn-user-01", "syn-merchant-giftcards", "syn-device-ring", 455.25, 0.77),
    ("syn-user-04", "syn-merchant-grocer", "syn-device-04", 62.10, 0.08),
    ("syn-user-05", "syn-merchant-grocer", "syn-device-05", 41.75, 0.12),
    ("syn-user-06", "syn-merchant-travel", "syn-device-06", 705.00, 0.42),
]


def ingestion_cypher() -> str:
    """Read the consumer's write query without importing its Kafka dependencies."""
    for node in ast.parse(GRAPH_BUILDER.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "CREATE_TRANSACTION_EDGE_BATCH":
            return ast.literal_eval(node.value)
    raise RuntimeError("CREATE_TRANSACTION_EDGE_BATCH not found in graph_builder.py")


def synthetic_transactions() -> list[dict]:
    return [{
        "transaction_id": f"syn-txn-{index:03d}",
        "payload_sha256": hashlib.sha256(f"synthetic:{index}".encode()).hexdigest(),
        "user_id": user, "merchant_id": merchant, "device_id": device,
        "amount": amount, "currency": "GBP", "timestamp": BASE_MS - index * 3_600_000,
    } for index, (user, merchant, device, amount, _) in enumerate(ROWS, start=1)]


def seed(driver, *, clear_only: bool = False) -> int:
    """Replace only nodes whose id starts with `syn-`; nothing else is touched."""
    transactions = synthetic_transactions()
    scores = [{"id": txn["transaction_id"], "score": row[4]} for txn, row in zip(transactions, ROWS)]
    with driver.session() as session:
        session.run("MATCH (n) WHERE n.id STARTS WITH 'syn-' DETACH DELETE n").consume()
        if clear_only:
            return 0
        applied = session.run(ingestion_cypher(), transactions=transactions).single()["applied"]
        session.run("UNWIND $scores AS s MATCH (t:Transaction {id: s.id}) SET t.fraud_score = s.score",
                    scores=scores).consume()
    return applied


def main() -> None:
    from neo4j import GraphDatabase

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clear-only", action="store_true")
    args = parser.parse_args()
    uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
    if urlsplit(uri).hostname not in LOOPBACK:
        raise SystemExit("Refusing to seed synthetic data into a non-loopback database")
    auth = (os.getenv("NEO4J_USER", "neo4j"), os.environ["NEO4J_PASSWORD"])
    with GraphDatabase.driver(uri, auth=auth) as driver:
        print(f"Synthetic transactions written: {seed(driver, clear_only=args.clear_only)}")


if __name__ == "__main__":
    main()
