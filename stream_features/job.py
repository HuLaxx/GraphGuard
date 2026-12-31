"""Spark Structured Streaming: Kafka transactions -> event-time velocity features in Postgres.

Pipeline (one Spark application, one stateless and N stateful queries on the same source):

    Kafka (Confluent-framed Avro, or JSON fixtures)
      -> decode + validate ------------------------> quality query: quarantine + per-batch counts
      -> valid rows
         -> withWatermark(event_time) -> dropDuplicatesWithinWatermark(transaction_id)
         -> tumbling event-time window per feature (append mode: each window is written once, when final)
         -> foreachBatch -> Postgres, exactly-once through a (query, checkpoint, batch_id) ledger

Semantics, all asserted by tests against an independent oracle (stream_features/oracle.py):
- an event is *late* when its event time <= the watermark of the micro-batch it arrives in
  (watermark = max accepted event time seen in earlier batches - policy delay); late rows are dropped
  and counted by Spark's numRowsDroppedByWatermark on the dedupe operator;
- invalid rows never reach the watermark, so a poisoned future timestamp cannot close open windows;
- duplicates (producer retries) are removed while their key is inside the watermark;
- a replayed micro-batch (crash after the sink commit, before Spark's commit log) is skipped by the ledger.

SYNTHETIC DATA ONLY in this repository; no production claim.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from stream_features.policy import FeatureSpec, Policy, load_policy

AVRO_SCHEMA_PATH = Path(__file__).resolve().parents[1] / "data-eng" / "schemas" / "transaction_event.avsc"
STRING_FIELDS = ("transaction_id", "user_id", "merchant_id", "currency", "device_id")
QUALITY_QUERY = "quality"
CHECKPOINT_ID_FILE = "graphguard_checkpoint_id"
SPARK_VERSION = "3.5.3"
DEFAULT_PACKAGES = (
    f"org.apache.spark:spark-sql-kafka-0-10_2.12:{SPARK_VERSION},"
    f"org.apache.spark:spark-avro_2.12:{SPARK_VERSION}"
)


def build_spark(app_name: str = "graphguard-stream-features", packages: str | None = None,
                shuffle_partitions: int = 4, master: str | None = None):
    """Local Spark session with the RocksDB state store and UTC session time."""
    from pyspark.sql import SparkSession

    builder = (
        SparkSession.builder.appName(app_name)
        .master(master or os.environ.get("GRAPHGUARD_SPARK_MASTER", "local[2]"))
        .config("spark.sql.session.timeZone", "UTC")
        .config("spark.sql.shuffle.partitions", str(shuffle_partitions))
        .config("spark.ui.enabled", "false")
        .config("spark.ui.showConsoleProgress", "false")
        .config("spark.sql.streaming.stateStore.providerClass",
                "org.apache.spark.sql.execution.streaming.state.RocksDBStateStoreProvider")
        # Fail rather than silently re-reading or skipping offsets.
        .config("spark.sql.streaming.forceDeleteTempCheckpointLocation", "false")
    )
    memory = os.environ.get("GRAPHGUARD_SPARK_DRIVER_MEMORY")
    if memory:
        builder = builder.config("spark.driver.memory", memory)
    packages = packages if packages is not None else os.environ.get("GRAPHGUARD_SPARK_PACKAGES", "")
    if packages:
        builder = builder.config("spark.jars.packages", packages)
    spark = builder.getOrCreate()
    spark.sparkContext.setLogLevel(os.environ.get("GRAPHGUARD_SPARK_LOG_LEVEL", "WARN"))
    return spark


# --------------------------------------------------------------------------- sources

@dataclass(frozen=True)
class SourceConfig:
    """`kafka` for real brokers; `files` reads Parquet with Kafka's column layout (tests, replays)."""
    kind: str
    path: str = ""
    bootstrap_servers: str = ""
    topic: str = ""
    max_offsets_per_trigger: int | None = None

    def __post_init__(self):
        if self.kind not in ("kafka", "files"):
            raise ValueError("source kind must be kafka or files")
        if self.kind == "kafka" and not (self.bootstrap_servers and self.topic):
            raise ValueError("kafka source needs bootstrap_servers and topic")
        if self.kind == "files" and not self.path:
            raise ValueError("files source needs a path")


def kafka_like_schema():
    from pyspark.sql import types as T

    return T.StructType([
        T.StructField("topic", T.StringType()),
        T.StructField("partition", T.IntegerType()),
        T.StructField("offset", T.LongType()),
        T.StructField("timestamp", T.TimestampType()),
        T.StructField("value", T.BinaryType()),
    ])


def read_source(spark, source: SourceConfig):
    if source.kind == "kafka":
        reader = (
            spark.readStream.format("kafka")
            .option("kafka.bootstrap.servers", source.bootstrap_servers)
            .option("subscribe", source.topic)
            .option("startingOffsets", "earliest")
            .option("failOnDataLoss", "true")
        )
        if source.max_offsets_per_trigger:
            reader = reader.option("maxOffsetsPerTrigger", str(source.max_offsets_per_trigger))
        raw = reader.load()
    else:
        reader = spark.readStream.schema(kafka_like_schema())
        if source.max_offsets_per_trigger:
            reader = reader.option("maxFilesPerTrigger", "1")
        raw = reader.parquet(source.path)
    return raw.select("topic", "partition", "offset", "timestamp", "value")


# --------------------------------------------------------------------------- decode + validate

def _event_struct():
    from pyspark.sql import types as T

    return T.StructType([
        *(T.StructField(name, T.StringType()) for name in STRING_FIELDS[:3]),
        T.StructField("amount", T.DoubleType()),
        T.StructField("currency", T.StringType()),
        T.StructField("timestamp", T.LongType()),
        T.StructField("device_id", T.StringType()),
        T.StructField("ip_address", T.StringType()),
        T.StructField("card_last4", T.StringType()),
        T.StructField("idempotency_key", T.StringType()),
        T.StructField("schema_version", T.IntegerType()),
    ])


def decode(raw, value_format: str, allowed_schema_ids: frozenset[int] = frozenset()):
    """Add `e` (the decoded event struct, null when undecodable), `event_ms` and `decode_error`."""
    from pyspark.sql import functions as F

    if value_format == "json":
        from pyspark.sql import types as T

        # PERMISSIVE from_json yields an all-null struct for broken JSON, not null; the corrupt-record
        # column is what tells "malformed" apart from "valid JSON with missing fields".
        schema = T.StructType([*_event_struct().fields, T.StructField("_corrupt", T.StringType())])
        e = F.from_json(F.col("value").cast("string"), schema,
                        {"mode": "PERMISSIVE", "allowNonNumericNumbers": "true",
                         "columnNameOfCorruptRecord": "_corrupt"})
        decoded = raw.withColumn("e", e).withColumn(
            "decode_error", F.when(F.col("e").isNull() | F.col("e._corrupt").isNotNull(), F.lit("malformed_payload")))
        return decoded.withColumn("event_ms", F.col("e.timestamp"))
    if value_format != "confluent-avro":
        raise ValueError("value_format must be json or confluent-avro")
    if not allowed_schema_ids:
        raise ValueError("confluent-avro needs the registry schema ids this job may decode (fail closed)")
    from pyspark.sql.avro.functions import from_avro

    schema_json = AVRO_SCHEMA_PATH.read_text()
    length = F.length("value")
    magic = F.hex(F.substring("value", 1, 1))
    schema_id = F.conv(F.hex(F.substring("value", 2, 4)), 16, 10).cast("long")
    payload = F.expr("substring(value, 6, length(value) - 5)")
    framed = raw.withColumn("schema_id", F.when(length >= 6, schema_id))
    framed = framed.withColumn(
        "frame_error",
        F.when(F.col("value").isNull() | (length < 6) | (magic != F.lit("00")), F.lit("bad_confluent_frame"))
        .when(~F.col("schema_id").isin(*sorted(allowed_schema_ids)), F.lit("unknown_schema_id")),
    )
    avro = from_avro(F.when(F.col("frame_error").isNull(), payload), schema_json, {"mode": "PERMISSIVE"})
    # PERMISSIVE from_avro returns an all-null record for an undecodable payload (found by the oracle test).
    # Every field of schema v1 is non-nullable, so any null field means the payload did not decode.
    required = [f["name"] for f in json.loads(schema_json)["fields"] if "null" not in json.dumps(f["type"])]
    undecoded = F.col("e").isNull()
    for name in required:
        undecoded = undecoded | F.col(f"e.{name}").isNull()
    decoded = framed.withColumn("e", avro).withColumn(
        "decode_error",
        F.coalesce(F.col("frame_error"), F.when(undecoded, F.lit("malformed_payload"))),
    )
    # Avro's timestamp-millis logical type decodes to a Spark timestamp.
    return decoded.withColumn("event_ms", F.unix_millis(F.col("e.timestamp"))).drop("frame_error", "schema_id")


def classify(decoded, policy: Policy):
    """Normalised columns plus `reject_reason` (null for valid rows). First failing rule wins."""
    from pyspark.sql import functions as F

    amount = F.col("e.amount")
    kafka_ms = F.unix_millis(F.col("timestamp"))
    blank = None
    for name in STRING_FIELDS:
        test = F.col(f"e.{name}").isNull() | (F.trim(F.col(f"e.{name}")) == "")
        blank = test if blank is None else (blank | test)
    reason = (
        F.when(F.col("decode_error").isNotNull(), F.col("decode_error"))
        .when(~F.coalesce(F.col("e.schema_version"), F.lit(1)).isin(*policy.supported_schema_versions),
              F.lit("unsupported_schema_version"))
        .when(blank, F.lit("missing_field"))
        .when(~F.col("e.currency").rlike("^[A-Z]{3}$"), F.lit("bad_currency"))
        .when(amount.isNull() | F.isnan(amount) | (amount <= 0) | (amount > F.lit(policy.max_amount)),
              F.lit("bad_amount"))
        .when(F.col("event_ms").isNull() | (F.col("event_ms") <= 0), F.lit("bad_timestamp"))
        .when(F.col("event_ms") > kafka_ms + F.lit(policy.max_future_skew_seconds * 1000),
              F.lit("future_event_time"))
    )
    return decoded.select(
        "topic", "partition", "offset", F.col("timestamp").alias("kafka_ts"), kafka_ms.alias("kafka_ms"),
        F.sha2(F.col("value"), 256).alias("payload_sha256"),
        *(F.col(f"e.{name}").alias(name) for name in STRING_FIELDS),
        F.when(reason.isNull(), amount.cast("decimal(18,2)")).alias("amount"),
        "event_ms",
        F.when(reason.isNull(), F.timestamp_millis(F.col("event_ms"))).alias("event_time"),
        reason.alias("reject_reason"),
    )


def window_features(classified, spec: FeatureSpec, policy: Policy):
    """Deduplicated, watermarked tumbling-window aggregate for one feature (append output mode)."""
    from pyspark.sql import functions as F

    valid = classified.where(F.col("reject_reason").isNull())
    deduped = (
        valid.withWatermark("event_time", policy.event_time_watermark)
        .dropDuplicatesWithinWatermark([policy.dedupe_key])
    )
    metrics = [
        F.count(F.lit(1)).alias("txn_count"),
        F.size(F.collect_set("user_id")).alias("distinct_users"),
        F.size(F.collect_set("device_id")).alias("distinct_devices"),
        F.size(F.collect_set("merchant_id")).alias("distinct_merchants"),
        F.min("event_ms").alias("first_event_ms"),
        F.max("event_ms").alias("last_event_ms"),
        F.max("kafka_ms").alias("last_ingested_ms"),
    ]
    if spec.has_amount:
        metrics += [F.sum("amount").alias("amount_sum"), F.max("amount").alias("amount_max")]
    grouped = deduped.groupBy(F.window("event_time", spec.window).alias("w"), *spec.keys).agg(*metrics)
    if not spec.has_amount:
        grouped = grouped.withColumn("amount_sum", F.lit(None).cast("decimal(28,2)")) \
                         .withColumn("amount_max", F.lit(None).cast("decimal(18,2)"))
    return grouped.select(
        F.lit(spec.name).alias("feature_name"),
        F.concat_ws("|", *spec.keys).alias("entity_key"),
        F.unix_millis(F.col("w.start")).alias("window_start_ms"),
        F.unix_millis(F.col("w.end")).alias("window_end_ms"),
        "txn_count", F.col("amount_sum").cast("decimal(28,2)").alias("amount_sum"),
        F.col("amount_max").cast("decimal(18,2)").alias("amount_max"),
        "distinct_users", "distinct_devices", "distinct_merchants",
        "first_event_ms", "last_event_ms", "last_ingested_ms",
    )


# --------------------------------------------------------------------------- running

def checkpoint_id(directory: Path) -> str:
    """Stable id for one checkpoint lineage; a fresh checkpoint gets a fresh id (see sink ledger)."""
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / CHECKPOINT_ID_FILE
    if not marker.exists():
        marker.write_text(uuid.uuid4().hex)
    return marker.read_text().strip()


@dataclass
class QueryReport:
    name: str
    checkpoint_id: str
    batches: list[dict] = field(default_factory=list)

    @property
    def late_rows(self) -> int:
        return sum(b["late_rows"] for b in self.batches)

    @property
    def input_rows(self) -> int:
        return sum(b["input_rows"] for b in self.batches)


def _progress_summary(progress: dict) -> dict:
    late = sum(op.get("numRowsDroppedByWatermark", 0) for op in progress.get("stateOperators", [])
               if op.get("operatorName") == "dedupeWithinWatermark")
    state_rows = sum(op.get("numRowsTotal", 0) for op in progress.get("stateOperators", []))
    state_bytes = sum(op.get("memoryUsedBytes", 0) for op in progress.get("stateOperators", []))
    return {
        "batch_id": progress["batchId"],
        "input_rows": progress.get("numInputRows", 0),
        "late_rows": late,
        "watermark": progress.get("eventTime", {}).get("watermark"),
        "trigger_ms": progress.get("durationMs", {}).get("triggerExecution", 0),
        "add_batch_ms": progress.get("durationMs", {}).get("addBatch", 0),
        "processed_rows_per_second": progress.get("processedRowsPerSecond", 0.0),
        "state_rows": state_rows,
        "state_memory_bytes": state_bytes,
        "timestamp": progress.get("timestamp"),
    }


def run_pipeline(spark, source: SourceConfig, policy: Policy, sink_factory, checkpoint_root: Path,
                 value_format: str = "json", allowed_schema_ids: frozenset[int] = frozenset(),
                 features: list[str] | None = None, include_quality: bool = True,
                 trigger: str = "availableNow", run_seconds: float | None = None) -> dict[str, QueryReport]:
    """Start the quality query and one query per feature; wait for availableNow or `run_seconds`.

    sink_factory(query_name, checkpoint_id) returns an object with write_quality / write_features.
    """
    checkpoint_root = Path(checkpoint_root)
    classified = classify(decode(read_source(spark, source), value_format, allowed_schema_ids), policy)
    names = features or [spec.name for spec in policy.features]
    plan = [(QUALITY_QUERY, classified, "write_quality")] if include_quality else []
    plan += [(f"features_{n}", window_features(classified, policy.feature(n), policy), "write_features")
             for n in names]
    queries, reports = [], {}
    for name, frame, method in plan:
        directory = checkpoint_root / name
        cid = checkpoint_id(directory)
        sink = sink_factory(name, cid)
        writer = (frame.writeStream.queryName(name).outputMode("append")
                  .option("checkpointLocation", str(directory)).foreachBatch(getattr(sink, method)))
        writer = writer.trigger(availableNow=True) if trigger == "availableNow" else \
            writer.trigger(processingTime=trigger)
        queries.append(writer.start())
        reports[name] = QueryReport(name, cid)
    try:
        if trigger == "availableNow":
            for query in queries:
                query.awaitTermination()
        else:
            deadline = time.monotonic() + (run_seconds or 30)
            while time.monotonic() < deadline and all(q.isActive for q in queries):
                time.sleep(0.5)
    finally:
        for query in queries:
            if query.isActive:
                query.stop()
    for query in queries:
        if query.exception() is not None:
            raise RuntimeError(f"query {query.name} failed: {query.exception()}")
        reports[query.name].batches = [_progress_summary(p) for p in query.recentProgress]
    return reports


def registry_schema_ids(registry_url: str, subject: str) -> frozenset[int]:
    """All schema ids registered under the subject. Unreachable registry -> exception (fail closed)."""
    from confluent_kafka.schema_registry import SchemaRegistryClient

    client = SchemaRegistryClient({"url": registry_url})
    ids = {client.get_version(subject, v).schema_id for v in client.get_versions(subject)}
    if not ids:
        raise RuntimeError(f"no schema registered under {subject}")
    return frozenset(ids)


def main(argv: list[str] | None = None) -> int:
    from stream_features.sink import PostgresFeatureSink

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bootstrap-servers", default="127.0.0.1:9092")
    parser.add_argument("--topic", required=True)
    parser.add_argument("--format", choices=("confluent-avro", "json"), default="confluent-avro")
    parser.add_argument("--registry-url", default="http://127.0.0.1:8082")
    parser.add_argument("--subject", help="defaults to <topic>-value")
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--trigger", default="availableNow", help="availableNow or e.g. '5 seconds'")
    parser.add_argument("--run-seconds", type=float)
    parser.add_argument("--max-offsets-per-trigger", type=int)
    args = parser.parse_args(argv)
    dsn = os.environ["GRAPHGUARD_FEATURES_PG_DSN"]
    policy = load_policy()
    ids = registry_schema_ids(args.registry_url, args.subject or f"{args.topic}-value") \
        if args.format == "confluent-avro" else frozenset()
    spark = build_spark(packages=os.environ.get("GRAPHGUARD_SPARK_PACKAGES", DEFAULT_PACKAGES))
    PostgresFeatureSink.ensure_schema(dsn)
    reports = run_pipeline(
        spark, SourceConfig("kafka", bootstrap_servers=args.bootstrap_servers, topic=args.topic,
                            max_offsets_per_trigger=args.max_offsets_per_trigger),
        policy, lambda name, cid: PostgresFeatureSink(dsn, name, cid), Path(args.checkpoint),
        value_format=args.format, allowed_schema_ids=ids, trigger=args.trigger, run_seconds=args.run_seconds,
    )
    print(json.dumps({name: r.batches for name, r in reports.items()}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
