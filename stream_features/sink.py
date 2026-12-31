"""Exactly-once foreachBatch sinks for the streaming feature job (Postgres).

Spark gives at-least-once delivery to foreachBatch: if the driver dies after the sink commits but before
Spark writes `commits/<batch_id>`, the same batch id is replayed with the same data on restart. The
ledger row (query_name, checkpoint_id, batch_id) is inserted in the same Postgres transaction as the
batch's effects, so a replay finds it and the whole batch is skipped (and logged in
stream_replayed_batches). checkpoint_id identifies one checkpoint lineage: a brand-new checkpoint restarts
batch ids at 0 and must not be mistaken for a replay. Feature rows are additionally upserted on their
natural key, so even a full re-read from a new checkpoint converges to the same values.

Each micro-batch's output is collected on the driver. That is bounded here: a feature batch holds only
windows that just closed, and a quality batch only holds rejected rows plus a handful of counts. A higher
volume deployment would write per partition with the same ledger keyed by (batch_id, partition).
"""
from __future__ import annotations

import time
from decimal import Decimal

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS stream_batch_commits (
    query_name     TEXT        NOT NULL,
    checkpoint_id  TEXT        NOT NULL,
    batch_id       BIGINT      NOT NULL,
    rows_written   INTEGER     NOT NULL,
    committed_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (query_name, checkpoint_id, batch_id)
);
CREATE TABLE IF NOT EXISTS stream_replayed_batches (
    query_name     TEXT        NOT NULL,
    checkpoint_id  TEXT        NOT NULL,
    batch_id       BIGINT      NOT NULL,
    seen_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS stream_window_features (
    feature_name       TEXT          NOT NULL,
    entity_key         TEXT          NOT NULL,
    window_start       TIMESTAMPTZ   NOT NULL,
    window_end         TIMESTAMPTZ   NOT NULL,
    txn_count          INTEGER       NOT NULL CHECK (txn_count > 0),
    amount_sum         NUMERIC(28,2),
    amount_max         NUMERIC(18,2),
    distinct_users     INTEGER       NOT NULL,
    distinct_devices   INTEGER       NOT NULL,
    distinct_merchants INTEGER       NOT NULL,
    first_event_at     TIMESTAMPTZ   NOT NULL,
    last_event_at      TIMESTAMPTZ   NOT NULL,
    last_ingested_at   TIMESTAMPTZ   NOT NULL,
    checkpoint_id      TEXT          NOT NULL,
    written_batch_id   BIGINT        NOT NULL,
    written_at         TIMESTAMPTZ   NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (feature_name, entity_key, window_start),
    CHECK (window_end > window_start)
);
CREATE TABLE IF NOT EXISTS stream_quarantine (
    topic          TEXT        NOT NULL,
    kafka_partition INTEGER    NOT NULL,
    kafka_offset   BIGINT      NOT NULL,
    reason         TEXT        NOT NULL,
    payload_sha256 TEXT,
    kafka_ts       TIMESTAMPTZ,
    checkpoint_id  TEXT        NOT NULL,
    batch_id       BIGINT      NOT NULL,
    PRIMARY KEY (topic, kafka_partition, kafka_offset)
);
CREATE TABLE IF NOT EXISTS stream_quality_counts (
    query_name     TEXT        NOT NULL,
    checkpoint_id  TEXT        NOT NULL,
    batch_id       BIGINT      NOT NULL,
    outcome        TEXT        NOT NULL,
    row_count      BIGINT      NOT NULL,
    PRIMARY KEY (query_name, checkpoint_id, batch_id, outcome)
);
CREATE TABLE IF NOT EXISTS naive_window_features (
    feature_name TEXT NOT NULL, entity_key TEXT NOT NULL, window_start TIMESTAMPTZ NOT NULL,
    txn_count INTEGER NOT NULL, batch_id BIGINT NOT NULL
);
"""

FEATURE_COLUMNS = ("feature_name", "entity_key", "window_start_ms", "window_end_ms", "txn_count", "amount_sum",
                   "amount_max", "distinct_users", "distinct_devices", "distinct_merchants", "first_event_ms",
                   "last_event_ms", "last_ingested_ms")

UPSERT_FEATURES = """
INSERT INTO stream_window_features (feature_name, entity_key, window_start, window_end, txn_count, amount_sum,
    amount_max, distinct_users, distinct_devices, distinct_merchants, first_event_at, last_event_at,
    last_ingested_at, checkpoint_id, written_batch_id)
VALUES (%s, %s, to_timestamp(%s / 1000.0), to_timestamp(%s / 1000.0), %s, %s, %s, %s, %s, %s,
        to_timestamp(%s / 1000.0), to_timestamp(%s / 1000.0), to_timestamp(%s / 1000.0), %s, %s)
ON CONFLICT (feature_name, entity_key, window_start) DO UPDATE SET
    window_end = EXCLUDED.window_end, txn_count = EXCLUDED.txn_count, amount_sum = EXCLUDED.amount_sum,
    amount_max = EXCLUDED.amount_max, distinct_users = EXCLUDED.distinct_users,
    distinct_devices = EXCLUDED.distinct_devices, distinct_merchants = EXCLUDED.distinct_merchants,
    first_event_at = EXCLUDED.first_event_at, last_event_at = EXCLUDED.last_event_at,
    last_ingested_at = EXCLUDED.last_ingested_at, checkpoint_id = EXCLUDED.checkpoint_id,
    written_batch_id = EXCLUDED.written_batch_id, written_at = clock_timestamp()
"""


def connect(dsn: str):
    import psycopg

    return psycopg.connect(dsn, connect_timeout=10)


class PostgresFeatureSink:
    """foreachBatch target with a transactional batch ledger. One instance per streaming query."""

    def __init__(self, dsn: str, query_name: str, checkpoint_id: str, before_commit=None):
        self.dsn, self.query_name, self.checkpoint_id = dsn, query_name, checkpoint_id
        self.before_commit = before_commit  # test hook: raise here to simulate a crash inside the transaction
        self.applied: list[int] = []
        self.skipped: list[int] = []
        self.write_seconds: list[float] = []

    @staticmethod
    def ensure_schema(dsn: str) -> None:
        with connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)

    def _claim(self, cur, batch_id: int, rows: int) -> bool:
        cur.execute(
            "INSERT INTO stream_batch_commits (query_name, checkpoint_id, batch_id, rows_written) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING batch_id",
            (self.query_name, self.checkpoint_id, batch_id, rows),
        )
        return cur.fetchone() is not None

    def _replayed(self, batch_id: int) -> None:
        with connect(self.dsn) as conn:
            conn.execute("INSERT INTO stream_replayed_batches (query_name, checkpoint_id, batch_id) "
                         "VALUES (%s, %s, %s)", (self.query_name, self.checkpoint_id, batch_id))
        self.skipped.append(batch_id)

    def write_features(self, batch_df, batch_id: int) -> None:
        rows = [tuple(r[c] for c in FEATURE_COLUMNS) for r in batch_df.collect()]
        started = time.perf_counter()
        with connect(self.dsn) as conn, conn.cursor() as cur:
            if not self._claim(cur, batch_id, len(rows)):
                conn.rollback()
                self._replayed(batch_id)
                return
            if rows:
                cur.executemany(UPSERT_FEATURES, [(*row, self.checkpoint_id, batch_id) for row in rows])
            if self.before_commit:
                self.before_commit(batch_id, len(rows))
        self.applied.append(batch_id)
        self.write_seconds.append(time.perf_counter() - started)

    def write_quality(self, batch_df, batch_id: int) -> None:
        from pyspark.sql import functions as F

        batch_df = batch_df.persist()
        try:
            counts = {r["outcome"]: r["n"] for r in batch_df.groupBy(
                F.coalesce("reject_reason", F.lit("valid")).alias("outcome")).agg(F.count("*").alias("n")).collect()}
            rejected = batch_df.where(F.col("reject_reason").isNotNull()).select(
                "topic", "partition", "offset", "reject_reason", "payload_sha256", "kafka_ms").collect()
        finally:
            batch_df.unpersist()
        with connect(self.dsn) as conn, conn.cursor() as cur:
            if not self._claim(cur, batch_id, len(rejected)):
                conn.rollback()
                self._replayed(batch_id)
                return
            if rejected:
                cur.executemany(
                    "INSERT INTO stream_quarantine (topic, kafka_partition, kafka_offset, reason, payload_sha256, "
                    "kafka_ts, checkpoint_id, batch_id) VALUES (%s, %s, %s, %s, %s, to_timestamp(%s / 1000.0), %s, %s) "
                    "ON CONFLICT (topic, kafka_partition, kafka_offset) DO NOTHING",
                    [(r["topic"], r["partition"], r["offset"], r["reject_reason"], r["payload_sha256"], r["kafka_ms"],
                      self.checkpoint_id, batch_id) for r in rejected],
                )
            if counts:
                cur.executemany(
                    "INSERT INTO stream_quality_counts (query_name, checkpoint_id, batch_id, outcome, row_count) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [(self.query_name, self.checkpoint_id, batch_id, k, v) for k, v in counts.items()],
                )
            if self.before_commit:
                self.before_commit(batch_id, len(rejected))
        self.applied.append(batch_id)


class NaiveAppendSink:
    """Negative control: plain appends, no ledger. A replayed batch is written twice."""

    def __init__(self, dsn: str, query_name: str, checkpoint_id: str):
        self.dsn = dsn

    def write_features(self, batch_df, batch_id: int) -> None:
        rows = [(r["feature_name"], r["entity_key"], r["window_start_ms"], r["txn_count"], batch_id)
                for r in batch_df.collect()]
        if rows:
            with connect(self.dsn) as conn:
                conn.cursor().executemany(
                    "INSERT INTO naive_window_features VALUES (%s, %s, to_timestamp(%s / 1000.0), %s, %s)", rows)

    def write_quality(self, batch_df, batch_id: int) -> None:  # pragma: no cover - unused
        batch_df.count()


def read_features(dsn: str, feature_name: str | None = None) -> dict[tuple[str, str, int], dict]:
    """Feature rows keyed by (feature_name, entity_key, window_start_ms), values as plain Python types."""
    sql = ("SELECT feature_name, entity_key, (extract(epoch FROM window_start) * 1000)::bigint, "
           "(extract(epoch FROM window_end) * 1000)::bigint, txn_count, amount_sum, amount_max, distinct_users, "
           "distinct_devices, distinct_merchants, (extract(epoch FROM first_event_at) * 1000)::bigint, "
           "(extract(epoch FROM last_event_at) * 1000)::bigint FROM stream_window_features")
    params: tuple = ()
    if feature_name:
        sql += " WHERE feature_name = %s"
        params = (feature_name,)
    out = {}
    with connect(dsn) as conn:
        for row in conn.execute(sql, params):
            out[(row[0], row[1], int(row[2]))] = {
                "window_end_ms": int(row[3]), "txn_count": row[4],
                "amount_sum": Decimal(row[5]) if row[5] is not None else None,
                "amount_max": Decimal(row[6]) if row[6] is not None else None,
                "distinct_users": row[7], "distinct_devices": row[8], "distinct_merchants": row[9],
                "first_event_ms": int(row[10]), "last_event_ms": int(row[11]),
            }
    return out


def reset(dsn: str) -> None:
    """Drop and recreate every table this job owns (tests and CI only)."""
    with connect(dsn) as conn:
        conn.execute("DROP TABLE IF EXISTS stream_batch_commits, stream_replayed_batches, stream_window_features, "
                     "stream_quarantine, stream_quality_counts, naive_window_features")
        conn.execute(SCHEMA_SQL)
