"""Real-broker acceptance and benchmark for the streaming feature job (CI; SYNTHETIC DATA ONLY).

Stages, each writing to the JSON report:
  1. parity   - the edge-case scenario is produced to a 3-partition topic as Confluent-framed Avro through
                the real Schema Registry (plus broken frames), consumed by Spark's Kafka source one batch
                per phase; Postgres must equal the oracle (features, quarantine, outcomes, late rows).
  2. replay   - the newest Spark commit of every query is removed (crash after the sink commit); the
                restart must be skipped by the ledger and change nothing.
  3. throughput - N valid Avro events are pre-loaded; the job drains them with maxOffsetsPerTrigger;
                per-query rows/s and batch durations come from Spark's own progress reports.
  4. freshness - a producer thread emits live events at a fixed rate while the job runs with a
                processing-time trigger and a short watermark; freshness = Postgres write time minus
                window end, and every closed window's count must equal what was produced (no loss).

Numbers come from a shared GitHub runner and a single-node local Spark; they are not an SLA.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import threading
import time
from pathlib import Path

from stream_features import oracle, synthetic
from stream_features.job import (AVRO_SCHEMA_PATH, DEFAULT_PACKAGES, QUALITY_QUERY, SourceConfig, build_spark,
                                 registry_schema_ids, run_pipeline)
from stream_features.oracle import RawRecord
from stream_features.policy import load_policy
from stream_features.sink import PostgresFeatureSink, connect, read_features, reset


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return round(ordered[index], 2)


class AvroTopic:
    def __init__(self, bootstrap: str, registry_url: str, topic: str, partitions: int = 3):
        from confluent_kafka import Producer
        from confluent_kafka.admin import AdminClient, NewTopic
        from confluent_kafka.schema_registry import SchemaRegistryClient
        from confluent_kafka.schema_registry.avro import AvroSerializer

        admin = AdminClient({"bootstrap.servers": bootstrap})
        # Synthetic event times are weeks old; time-based retention must not delete them mid-test.
        future = admin.create_topics([NewTopic(topic, num_partitions=partitions, replication_factor=1,
                                               config={"retention.ms": "-1"})])[topic]
        future.result(timeout=30)
        self.topic = topic
        self.registry = SchemaRegistryClient({"url": registry_url})
        self.serializer = AvroSerializer(self.registry, AVRO_SCHEMA_PATH.read_text(),
                                         conf={"auto.register.schemas": True})
        self.producer = Producer({"bootstrap.servers": bootstrap, "enable.idempotence": True, "acks": "all",
                                  "linger.ms": 20, "batch.num.messages": 10000, "compression.type": "lz4"})
        self.delivered: list[RawRecord] = []
        self.errors: list[str] = []

    def encode(self, record: synthetic.SyntheticRecord) -> bytes:
        from confluent_kafka.serialization import MessageField, SerializationContext

        if record.raw is not None:
            return record.raw
        return self.serializer(record.event, SerializationContext(self.topic, MessageField.VALUE))

    def produce(self, records, encoded: list[bytes] | None = None) -> list[RawRecord]:
        start = len(self.delivered)
        values = encoded or [self.encode(r) for r in records]

        def report(err, msg):
            if err is not None:
                self.errors.append(str(err))
            else:
                self.delivered.append(RawRecord(msg.topic(), msg.partition(), msg.offset(), msg.timestamp()[1],
                                                msg.value()))

        for record, value in zip(records, values):
            while True:
                try:
                    self.producer.produce(self.topic, key=record.key.encode(), value=value,
                                          timestamp=record.kafka_ms, on_delivery=report)
                    break
                except BufferError:
                    self.producer.poll(0.05)
            self.producer.poll(0)
        self.producer.flush(60)
        if self.errors:
            raise RuntimeError(f"delivery failed: {self.errors[:3]}")
        return self.delivered[start:]

    def schema_id(self) -> int:
        return self.registry.get_latest_version(f"{self.topic}-value").schema_id


def broken_frames(schema_id: int, now_ms: int) -> list[synthetic.SyntheticRecord]:
    good = synthetic.SyntheticRecord  # alias for brevity
    return [
        good("bad", None, now_ms, "invalid:bad_confluent_frame", raw=b"\x01" + schema_id.to_bytes(4, "big") + b"\x02"),
        good("bad", None, now_ms, "invalid:bad_confluent_frame", raw=b"\x00\x00"),
        good("bad", None, now_ms, "invalid:unknown_schema_id", raw=b"\x00" + (schema_id + 900).to_bytes(4, "big") + b"\x02"),
        good("bad", None, now_ms, "invalid:malformed_payload", raw=b"\x00" + schema_id.to_bytes(4, "big") + b"\xff" * 9),
    ]


def _sink(dsn):
    return lambda name, cid: PostgresFeatureSink(dsn, name, cid)


def _quality(dsn) -> dict[str, int]:
    with connect(dsn) as conn:
        return dict(conn.execute("SELECT outcome, sum(row_count)::int FROM stream_quality_counts GROUP BY 1"))


def run_parity(spark, args, policy, dsn, work: Path) -> dict:
    """Produce each phase, then run the job on it, so every phase is exactly one micro-batch."""
    reset(dsn)
    topic = AvroTopic(args.bootstrap_servers, args.registry_url, f"{args.topic_prefix}.parity")
    phases = synthetic.scenario(seed=args.seed, n_users=30, events_per_phase=400)
    checkpoint = work / "parity-ck"
    shutil.rmtree(checkpoint, ignore_errors=True)
    source = SourceConfig("kafka", bootstrap_servers=args.bootstrap_servers, topic=topic.topic)
    delivered_phases, reports, ids = [], [], None
    for index, phase in enumerate(phases):
        if index == 0:
            delivered = topic.produce(phase[:1])            # registers the schema
            sid = topic.schema_id()
            delivered += topic.produce(phase[1:] + broken_frames(sid, phase[-1].kafka_ms))
            ids = registry_schema_ids(args.registry_url, f"{topic.topic}-value")
        else:
            delivered = topic.produce(phase)
        delivered_phases.append(delivered)
        reports.append(run_pipeline(spark, source, policy, _sink(dsn), checkpoint,
                                    value_format="confluent-avro", allowed_schema_ids=ids))
    decoder = oracle.make_avro_decoder(AVRO_SCHEMA_PATH.read_text(), ids)
    exp = oracle.expected(delivered_phases, policy, decoder)
    got = read_features(dsn)
    with connect(dsn) as conn:
        quarantine = {(t, p, o): r for t, p, o, r in
                      conn.execute("SELECT topic, kafka_partition, kafka_offset, reason FROM stream_quarantine")}
    late = {name: sum(r[name].late_rows for r in reports) for name in reports[0] if name != QUALITY_QUERY}
    data_batches = {name: [b["input_rows"] for r in reports for b in r[name].batches if b["input_rows"]]
                    for name in reports[0]}
    checks = {
        "features_equal_oracle": got == exp.windows,
        "no_open_window_written": not (set(got) & set(exp.open_windows)),
        "quarantine_equals_oracle": quarantine == exp.quarantine,
        "outcomes_equal_oracle": _quality(dsn) == exp.outcomes,
        "late_rows_equal_oracle": all(v == exp.late_rows for v in late.values()),
        "one_data_batch_per_phase": all(len(v) == len(phases) for v in data_batches.values()),
        "reconciles": exp.outcomes["valid"] == exp.late_rows + exp.duplicate_rows + exp.accepted_rows,
    }
    replay = run_replay(spark, policy, dsn, checkpoint, source, ids, got)
    return {
        "topic": topic.topic, "partitions": 3, "schema_ids": sorted(ids),
        "records_produced": sum(len(p) for p in delivered_phases), "outcomes": exp.outcomes,
        "late_rows": exp.late_rows, "duplicate_rows": exp.duplicate_rows, "accepted_rows": exp.accepted_rows,
        "closed_windows": len(exp.windows), "open_windows": len(exp.open_windows),
        "spark_late_rows": late, "checks": checks, "replay": replay,
        "passed": all(checks.values()) and replay["passed"],
    }


def run_replay(spark, policy, dsn, checkpoint: Path, source, ids, before) -> dict:
    removed = {}
    for query_dir in sorted(p for p in checkpoint.iterdir() if p.is_dir()):
        commits = sorted((query_dir / "commits").glob("[0-9]*"), key=lambda p: int(p.name))
        commits[-1].unlink()
        (commits[-1].parent / f".{commits[-1].name}.crc").unlink(missing_ok=True)
        removed[query_dir.name] = int(commits[-1].name)
    quality_before = _quality(dsn)
    run_pipeline(spark, source, policy, _sink(dsn), checkpoint, value_format="confluent-avro", allowed_schema_ids=ids)
    with connect(dsn) as conn:
        skipped = conn.execute("SELECT count(*) FROM stream_replayed_batches").fetchone()[0]
    checks = {"features_unchanged": read_features(dsn) == before, "quality_unchanged": _quality(dsn) == quality_before,
              "every_replay_skipped": skipped == len(removed)}
    return {"replayed_batches": removed, "skipped_by_ledger": skipped, "checks": checks,
            "passed": all(checks.values())}


def run_throughput(spark, args, policy, dsn, work: Path) -> dict:
    reset(dsn)
    topic = AvroTopic(args.bootstrap_servers, args.registry_url, f"{args.topic_prefix}.bench")
    # 50 events per second of event time: 200k events span ~67 minutes, so windows close as the job drains.
    records = synthetic.bulk_events(seed=args.seed, n=args.bench_events, rate_per_s=50.0)
    started = time.perf_counter()
    encoded = [topic.encode(r) for r in records]
    encode_s = time.perf_counter() - started
    started = time.perf_counter()
    topic.produce(records, encoded)
    produce_s = time.perf_counter() - started
    ids = registry_schema_ids(args.registry_url, f"{topic.topic}-value")
    source = SourceConfig("kafka", bootstrap_servers=args.bootstrap_servers, topic=topic.topic,
                          max_offsets_per_trigger=args.max_offsets_per_trigger)
    checkpoint = work / "bench-ck"
    shutil.rmtree(checkpoint, ignore_errors=True)
    started = time.perf_counter()
    reports = run_pipeline(spark, source, policy, _sink(dsn), checkpoint, value_format="confluent-avro",
                           allowed_schema_ids=ids)
    wall_s = time.perf_counter() - started
    queries = {}
    for name, report in reports.items():
        data = [b for b in report.batches if b["input_rows"]]
        busy_ms = sum(b["trigger_ms"] for b in data)
        queries[name] = {
            "input_rows": report.input_rows, "data_batches": len(data),
            "rows_per_second_busy": round(report.input_rows / (busy_ms / 1000), 1) if busy_ms else None,
            "batch_ms_p50": _pct([b["trigger_ms"] for b in data], 0.5),
            "batch_ms_p95": _pct([b["trigger_ms"] for b in data], 0.95),
            "max_state_rows": max((b["state_rows"] for b in report.batches), default=0),
            "late_rows": report.late_rows,
        }
    got = read_features(dsn, "user_velocity_5m")
    checks = {
        "every_query_read_every_event": all(q["input_rows"] == len(records) for q in queries.values()),
        # Event time is ordered per key and partitions advance together, so nothing should be late.
        "no_late_rows_in_ordered_load": all(q["late_rows"] == 0 for q in queries.values()),
        "closed_window_counts_not_above_input": sum(v["txn_count"] for v in got.values()) <= len(records),
    }
    return {
        "events": len(records), "partitions": 3, "max_offsets_per_trigger": args.max_offsets_per_trigger,
        "spark_master": os.environ.get("GRAPHGUARD_SPARK_MASTER", "local[2]"),
        "avro_encode_events_per_second": round(len(records) / encode_s, 1),
        "produce_events_per_second": round(len(records) / produce_s, 1),
        "job_wall_seconds": round(wall_s, 2),
        "events_per_second_wall_all_queries": round(len(records) / wall_s, 1),
        "queries": queries, "checks": checks, "passed": all(checks.values()),
    }


def run_freshness(spark, args, policy, dsn, work: Path) -> dict:
    reset(dsn)
    fast = policy.with_overrides(watermark="5 seconds", windows={"user_velocity_5m": "10 seconds",
                                                                  "device_sharing_15m": "30 seconds"})
    topic = AvroTopic(args.bootstrap_servers, args.registry_url, f"{args.topic_prefix}.live")
    first_ms = int(time.time() * 1000)
    seed_event = synthetic.bulk_events(seed=args.seed + 1, n=1, n_users=50)[0]
    template = synthetic.SyntheticRecord(seed_event.key, dict(seed_event.event, timestamp=first_ms), first_ms, "on_time")
    topic.produce([template])  # registers the schema; this first event is part of the stream
    ids = registry_schema_ids(args.registry_url, f"{topic.topic}-value")
    source = SourceConfig("kafka", bootstrap_servers=args.bootstrap_servers, topic=topic.topic)
    produced: list[int] = [template.event["timestamp"]]
    stop = threading.Event()
    live_start: list[int] = []
    pool = synthetic.bulk_events(seed=args.seed + 2, n=args.live_rate * args.live_seconds + 10, n_users=200)

    def produce_live():
        # Start only once the streaming query is running, so start-up time is not measured as freshness.
        deadline = time.monotonic() + 120
        while not spark.streams.active and time.monotonic() < deadline:
            time.sleep(0.2)
        time.sleep(3)
        live_start.append(int(time.time() * 1000))
        threading.Timer(args.live_seconds, stop.set).start()
        interval = 1.0 / args.live_rate
        next_at = time.perf_counter()
        for record in pool:
            if stop.is_set():
                break
            now = int(time.time() * 1000)
            event = dict(record.event, timestamp=now)
            live = synthetic.SyntheticRecord(record.key, event, now, "on_time")
            topic.producer.produce(topic.topic, key=live.key.encode(), value=topic.encode(live), timestamp=now)
            topic.producer.poll(0)
            produced.append(now)
            next_at += interval
            time.sleep(max(0.0, next_at - time.perf_counter()))
        topic.producer.flush(30)

    checkpoint = work / "live-ck"
    shutil.rmtree(checkpoint, ignore_errors=True)
    producer = threading.Thread(target=produce_live, daemon=True)
    producer.start()
    reports = run_pipeline(spark, source, fast, _sink(dsn), checkpoint, value_format="confluent-avro",
                           allowed_schema_ids=ids, features=["user_velocity_5m"], include_quality=False,
                           trigger=args.live_trigger, run_seconds=args.live_seconds + 35)
    stop.set()
    producer.join(30)
    with connect(dsn) as conn:
        rows = conn.execute(
            "SELECT extract(epoch FROM written_at - window_end) * 1000, "
            "(extract(epoch FROM window_start) * 1000)::bigint, (extract(epoch FROM window_end) * 1000)::bigint, "
            "txn_count FROM stream_window_features WHERE feature_name = 'user_velocity_5m'").fetchall()
    start_ms = live_start[0] if live_start else 0
    freshness = [float(r[0]) for r in rows if int(r[1]) >= start_ms]  # windows fully inside the live period
    windows = {(int(r[1]), int(r[2])) for r in rows}
    written = sum(r[3] for r in rows)
    expected_in_closed = sum(1 for ts in produced if any(s <= ts < e for s, e in windows))
    late = reports["features_user_velocity_5m"].late_rows
    checks = {"windows_written": len(freshness) > 0, "no_late_rows": late == 0,
              "closed_windows_complete": written == expected_in_closed}
    return {
        "rate_events_per_second": args.live_rate, "produce_seconds": args.live_seconds,
        "events_produced": len(produced), "trigger": args.live_trigger, "watermark": fast.event_time_watermark,
        "window": fast.feature("user_velocity_5m").window, "windows_written": len(rows),
        "windows_measured_for_freshness": len(freshness),
        "events_in_closed_windows": expected_in_closed, "events_counted": written, "late_rows": late,
        "freshness_ms_p50": _pct(freshness, 0.5), "freshness_ms_p95": _pct(freshness, 0.95),
        "freshness_ms_p99": _pct(freshness, 0.99), "freshness_ms_max": round(max(freshness), 2) if freshness else None,
        "checks": checks, "passed": all(checks.values()),
    }


def markdown(report: dict) -> str:
    p, t, f = report.get("parity", {}), report.get("throughput", {}), report.get("freshness", {})
    lines = []
    if p:
        lines += ["#### Parity with the oracle (real Kafka + Schema Registry + Avro, 3 partitions)", "",
                  f"{p['records_produced']} records; outcomes `{json.dumps(p['outcomes'], sort_keys=True)}`; "
                  f"late {p['late_rows']}, duplicates {p['duplicate_rows']}, accepted {p['accepted_rows']}; "
                  f"{p['closed_windows']} closed windows written, {p['open_windows']} open windows held in state.", "",
                  "| Check | Result |", "| --- | --- |"]
        lines += [f"| {k} | {'pass' if v else 'FAIL'} |" for k, v in {**p["checks"], **{
            f"replay: {k}": v for k, v in p["replay"]["checks"].items()}}.items()]
        lines += ["", f"Replay: removed commits {p['replay']['replayed_batches']}; "
                      f"{p['replay']['skipped_by_ledger']} batches skipped by the ledger.", ""]
    if t:
        lines += [f"#### Throughput ({t['events']} synthetic Avro events, {t['partitions']} partitions, "
                  f"maxOffsetsPerTrigger {t['max_offsets_per_trigger']}, {t['spark_master']})", "",
                  f"Job wall time {t['job_wall_seconds']} s for 3 concurrent queries "
                  f"({t['events_per_second_wall_all_queries']} events/s through all of them). "
                  f"Producer: {t['produce_events_per_second']} events/s; Avro encode "
                  f"{t['avro_encode_events_per_second']} events/s.", "",
                  "| Query | Rows | Data batches | Rows/s while busy | Batch p50 ms | Batch p95 ms | Max state rows |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        lines += [f"| {n} | {q['input_rows']} | {q['data_batches']} | {q['rows_per_second_busy']} | "
                  f"{q['batch_ms_p50']} | {q['batch_ms_p95']} | {q['max_state_rows']} |" for n, q in t["queries"].items()]
        lines.append("")
    if f:
        lines += [f"#### Freshness (live producer, {f['rate_events_per_second']} events/s for {f['produce_seconds']} s, "
                  f"trigger {f['trigger']}, watermark {f['watermark']}, window {f['window']})", "",
                  f"{f['windows_written']} windows written; window end -> Postgres row: p50 **{f['freshness_ms_p50']} ms**, "
                  f"p95 **{f['freshness_ms_p95']} ms**, p99 {f['freshness_ms_p99']} ms (includes the watermark delay). "
                  f"Completeness: {f['events_counted']}/{f['events_in_closed_windows']} events in closed windows "
                  f"counted, late rows {f['late_rows']}.", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Real-broker acceptance and benchmark (synthetic)")
    parser.add_argument("--bootstrap-servers", default="127.0.0.1:9092")
    parser.add_argument("--registry-url", default="http://127.0.0.1:8082")
    parser.add_argument("--topic-prefix", default=f"graphguard.features.{int(time.time())}")
    parser.add_argument("--work", default=".local/stream-features")
    parser.add_argument("--seed", type=int, default=21)
    parser.add_argument("--bench-events", type=int, default=200_000)
    parser.add_argument("--max-offsets-per-trigger", type=int, default=50_000)
    parser.add_argument("--live-rate", type=int, default=500)
    parser.add_argument("--live-seconds", type=int, default=40)
    parser.add_argument("--live-trigger", default="2 seconds")
    parser.add_argument("--stages", default="parity,throughput,freshness")
    parser.add_argument("--report", default=".local/stream-features/acceptance.json")
    parser.add_argument("--markdown", default=".local/stream-features/acceptance.md")
    args = parser.parse_args(argv)
    dsn = os.environ["GRAPHGUARD_FEATURES_PG_DSN"]
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    policy = load_policy()
    spark = build_spark(packages=os.environ.get("GRAPHGUARD_SPARK_PACKAGES") or DEFAULT_PACKAGES,
                        master=os.environ.get("GRAPHGUARD_SPARK_MASTER"))
    report: dict = {"synthetic": True, "spark": spark.version}
    stages = {"parity": run_parity, "throughput": run_throughput, "freshness": run_freshness}
    failed = []
    try:
        for name in args.stages.split(","):
            started = time.perf_counter()
            try:
                report[name] = stages[name](spark, args, policy, dsn, work)
            except Exception as exc:  # noqa: BLE001 - record and continue so the report shows every stage
                report[name] = {"passed": False, "error": f"{type(exc).__name__}: {exc}"}
            report[name]["stage_seconds"] = round(time.perf_counter() - started, 1)
            print(f"[{name}] passed={report[name]['passed']} in {report[name]['stage_seconds']} s", flush=True)
            if not report[name]["passed"]:
                failed.append(name)
    finally:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, indent=2, default=str))
        Path(args.markdown).write_text(markdown({k: v for k, v in report.items()
                                                 if isinstance(v, dict) and "error" not in v}))
        print(json.dumps(report, indent=2, default=str))
        spark.stop()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
