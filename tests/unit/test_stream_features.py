"""Spark Structured Streaming velocity features: semantics, exactly-once sink and replay safety.

Pure-Python tests always run. Spark tests need Java and pyspark; sink tests also need Postgres through
GRAPHGUARD_FEATURES_PG_DSN. Avro tests need the spark-avro package (GRAPHGUARD_SPARK_PACKAGES), which CI
provides. Every expected value comes from stream_features.oracle, which shares no code with the Spark job.
SYNTHETIC DATA ONLY.
"""
from __future__ import annotations

import io
import json
import os
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from stream_features import harness, oracle, synthetic
from stream_features.oracle import RawRecord
from stream_features.policy import duration_ms, load_policy

POLICY = load_policy()
DSN = os.environ.get("GRAPHGUARD_FEATURES_PG_DSN")
PACKAGES = os.environ.get("GRAPHGUARD_SPARK_PACKAGES", "")
# CI sets this so that a missing dependency fails loudly instead of skipping the Spark tests.
REQUIRED = {part for part in os.environ.get("GRAPHGUARD_STREAM_FEATURES_REQUIRE", "").split(",") if part}


def _have_spark() -> bool:
    try:
        import pyspark  # noqa: F401
    except ImportError:
        return False
    return shutil.which("java") is not None


needs_spark = pytest.mark.skipif(not _have_spark(), reason="needs pyspark and Java")
needs_pg = pytest.mark.skipif(not DSN, reason="set GRAPHGUARD_FEATURES_PG_DSN to a disposable Postgres")
needs_avro = pytest.mark.skipif("spark-avro" not in PACKAGES, reason="needs spark-avro in GRAPHGUARD_SPARK_PACKAGES")


def test_required_runtime_is_present():
    if "spark" in REQUIRED:
        assert _have_spark(), "pyspark and Java are required here"
    if "postgres" in REQUIRED:
        assert DSN, "GRAPHGUARD_FEATURES_PG_DSN is required here"
    if "avro" in REQUIRED:
        assert "spark-avro" in PACKAGES, "spark-avro is required here"


# --------------------------------------------------------------------------- policy

def test_policy_loads_and_parses_durations():
    assert POLICY.watermark_ms == 600_000
    assert POLICY.feature("user_velocity_5m").window_ms == 300_000
    assert POLICY.feature("user_velocity_5m").has_amount
    assert not POLICY.feature("device_sharing_15m").has_amount
    assert duration_ms("30 seconds") == 30_000 and duration_ms("1 hour") == 3_600_000


@pytest.mark.parametrize("change, message", [
    ({"event_time_watermark": "10 mins"}, "unsupported duration"),
    ({"event_time_watermark": "0 minutes"}, "positive"),
    ({"dedupe_key": "idempotency_key"}, "dedupe_key"),
    ({"version": 2}, "policy version"),
    ({"features": {"x_bad": {"keys": ["ip_address"], "window": "5 minutes"}}}, "keys must"),
    ({"features": {"long_window": {"keys": ["user_id"], "window": "3 hours"}}}, "too long"),
    ({"max_amount": 0}, "max_amount"),
])
def test_policy_rejects_unsafe_configuration(tmp_path, change, message):
    raw = json.loads(Path("stream_features/policy.json").read_text())
    raw.update(change)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match=message):
        load_policy(path)


def test_policy_overrides_are_validated():
    fast = POLICY.with_overrides(watermark="5 seconds", windows={"user_velocity_5m": "10 seconds",
                                                                 "device_sharing_15m": "30 seconds"})
    assert fast.watermark_ms == 5_000 and fast.feature("user_velocity_5m").window_ms == 10_000
    with pytest.raises(ValueError, match="too long"):
        POLICY.with_overrides(watermark="1 seconds")


# --------------------------------------------------------------------------- oracle and scenario

def _raw(event: dict | None, kafka_ms: int = synthetic.BASE_MS, raw: bytes | None = None) -> RawRecord:
    value = raw if raw is not None else json.dumps(event).encode()
    return RawRecord("t", 0, 0, kafka_ms, value)


def _good(**changes) -> dict:
    event = {"transaction_id": "tx-1", "user_id": "u", "merchant_id": "m", "amount": 10.005, "currency": "GBP",
             "timestamp": synthetic.BASE_MS - 1_000, "device_id": "d", "ip_address": "203.0.113.9",
             "card_last4": "0000", "idempotency_key": "k", "schema_version": 1}
    event.update(changes)
    return event


@pytest.mark.parametrize("record, reason", [
    (_raw(None, raw=b"{oops"), "malformed_payload"),
    (_raw(None, raw=b"[1, 2]"), "malformed_payload"),
    (_raw(_good(schema_version=3)), "unsupported_schema_version"),
    (_raw(_good(user_id=" ")), "missing_field"),
    (_raw({k: v for k, v in _good().items() if k != "merchant_id"}), "missing_field"),
    (_raw(_good(currency="GB")), "bad_currency"),
    (_raw(_good(amount=float("nan"))), "bad_amount"),
    (_raw(_good(amount=2_000_000)), "bad_amount"),
    (_raw(_good(amount=True)), "bad_amount"),
    (_raw(_good(timestamp=0)), "bad_timestamp"),
    (_raw(_good(timestamp=synthetic.BASE_MS + 301_000)), "future_event_time"),
])
def test_oracle_quarantine_rules(record, reason):
    assert oracle.classify(record, POLICY) == (None, reason)


def test_oracle_accepts_skew_inside_tolerance_and_rounds_half_up():
    event, reason = oracle.classify(_raw(_good(timestamp=synthetic.BASE_MS + 300_000)), POLICY)
    assert reason is None and event["amount"] == Decimal("10.01")


def test_oracle_watermark_late_duplicate_and_window_semantics():
    minute = synthetic.MINUTE
    t0 = synthetic.BASE_MS

    def rec(tx, minutes, user="u"):
        return _raw(_good(transaction_id=tx, user_id=user, timestamp=t0 + int(minutes * minute)),
                    kafka_ms=t0 + 200 * minute)

    batches = [
        [rec("a", 1), rec("b", 4), rec("a", 1), rec("c", 22)],   # duplicate in batch; watermark -> minute 12
        [rec("late", 12), rec("edge", 12.001), rec("b", 4), rec("d", 40)],  # 12 is late (<=), 12.001 is not
    ]
    exp = oracle.expected(batches, POLICY)
    assert exp.watermarks_ms == [0, t0 + 12 * minute, t0 + 30 * minute]
    assert (exp.late_rows, exp.duplicate_rows, exp.accepted_rows) == (2, 1, 5)
    closed = {k[2]: v["txn_count"] for k, v in exp.windows.items() if k[0] == "user_velocity_5m"}
    assert closed == {t0: 2, t0 + 10 * minute: 1, t0 + 20 * minute: 1}  # [40,45) is still open
    assert ("user_velocity_5m", "u|GBP", t0 + 40 * minute) in exp.open_windows


def test_scenario_is_deterministic_and_covers_every_edge_case():
    a, b = synthetic.scenario(seed=11), synthetic.scenario(seed=11)
    assert repr(a) == repr(b) and repr(synthetic.scenario(seed=12)) != repr(a)  # repr: NaN != NaN
    kinds = synthetic.counts_by_kind(a)
    for kind in ("on_time", "retry", "late", "out_of_order", "advance", "invalid:future_event_time",
                 "invalid:bad_amount", "invalid:missing_field", "invalid:unsupported_schema_version"):
        assert kinds.get(kind, 0) > 0, kind
    exp = oracle.expected(harness.assign_offsets(a), POLICY)
    assert exp.late_rows == kinds["late"] + 10          # late events plus retries of already-closed events
    assert exp.duplicate_rows == kinds["retry"] - 10
    assert exp.windows and exp.open_windows
    assert all(r.event["ip_address"].startswith("203.0.113.") for p in a for r in p if r.event)


# --------------------------------------------------------------------------- Spark fixtures

@pytest.fixture(scope="module")
def spark():
    if not _have_spark():
        pytest.skip("needs pyspark and Java")
    from stream_features.job import build_spark

    session = build_spark(app_name="graphguard-stream-features-tests", packages=PACKAGES)
    yield session
    session.stop()


@pytest.fixture()
def pg():
    from stream_features import sink

    sink.reset(DSN)
    return DSN


def _phases(seed=7):
    phases = synthetic.scenario(seed=seed, n_users=24, events_per_phase=300)
    phases[0] += synthetic.json_broken_records(phases[0][-1].kafka_ms)
    return harness.assign_offsets(phases)


def _run(spark, root: Path, sink_factory, features=None, include_quality=True):
    from stream_features.job import SourceConfig, run_pipeline

    return run_pipeline(spark, SourceConfig("files", path=str(root / "src")), POLICY, sink_factory, root / "ck",
                        features=features, include_quality=include_quality)


def _exactly_once(dsn):
    from stream_features.sink import PostgresFeatureSink

    return lambda name, cid: PostgresFeatureSink(dsn, name, cid)


def _deliver_all(spark, root, raws, sink_factory, **kwargs):
    reports = []
    for raw in raws:
        harness.write_parquet_phase(spark, str(root / "src"), raw)
        reports.append(_run(spark, root, sink_factory, **kwargs))
    return reports


def _quality_totals(dsn) -> dict[str, int]:
    from stream_features.sink import connect

    with connect(dsn) as conn:
        return dict(conn.execute("SELECT outcome, sum(row_count)::int FROM stream_quality_counts "
                                 "GROUP BY outcome").fetchall())


def _scalar(dsn, sql):
    from stream_features.sink import connect

    with connect(dsn) as conn:
        return conn.execute(sql).fetchone()[0]


# --------------------------------------------------------------------------- Spark + Postgres

@needs_spark
@needs_pg
def test_streaming_features_match_the_oracle_across_batches(spark, pg, tmp_path):
    from stream_features.sink import connect, read_features

    raws = _phases()
    exp = oracle.expected(raws, POLICY)
    reports = _deliver_all(spark, tmp_path, raws, _exactly_once(pg))

    assert read_features(pg) == exp.windows
    assert not set(read_features(pg)) & set(exp.open_windows), "partial windows must not be written"
    for spec in POLICY.features:
        assert sum(r[f"features_{spec.name}"].late_rows for r in reports) == exp.late_rows
    # The watermark Spark reports for the first batch of each delivery equals the oracle's.
    first_wm = [r["features_user_velocity_5m"].batches[0]["watermark"] for r in reports]
    from datetime import datetime, timezone
    oracle_wm = [datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                 for ms in exp.watermarks_ms[:3]]
    assert first_wm == oracle_wm
    # Quarantine and reconciliation: every input row is accounted for exactly once.
    with connect(pg) as conn:
        quarantine = {(t, p, o): reason for t, p, o, reason in
                      conn.execute("SELECT topic, kafka_partition, kafka_offset, reason FROM stream_quarantine")}
    assert quarantine == exp.quarantine
    assert _quality_totals(pg) == exp.outcomes
    assert exp.outcomes["valid"] == exp.late_rows + exp.duplicate_rows + exp.accepted_rows
    closed = sum(v["txn_count"] for k, v in exp.windows.items() if k[0] == "user_velocity_5m")
    still_open = sum(v["txn_count"] for k, v in exp.open_windows.items() if k[0] == "user_velocity_5m")
    assert closed + still_open == exp.accepted_rows
    # The shared-device signal is present in the output, not only in the generator.
    shared = [v for k, v in read_features(pg, "device_sharing_15m").items() if "device-shared" in k[1]]
    assert shared and max(v["distinct_users"] for v in shared) >= 2


@needs_spark
@needs_pg
def test_replayed_batch_is_skipped_by_the_ledger_but_doubles_a_naive_sink(spark, pg, tmp_path):
    from stream_features.sink import NaiveAppendSink, read_features

    raws = _phases(seed=8)
    exp = oracle.expected(raws, POLICY)
    _deliver_all(spark, tmp_path / "eo", raws, _exactly_once(pg))
    naive_root = tmp_path / "naive"
    _deliver_all(spark, naive_root, raws, lambda n, c: NaiveAppendSink(pg, n, c),
                 features=["user_velocity_5m"], include_quality=False)
    naive_before = _scalar(pg, "SELECT sum(txn_count) FROM naive_window_features")
    quality_before = _quality_totals(pg)
    assert read_features(pg) == exp.windows

    # Simulate a driver crash after the sink committed but before Spark wrote its commit log entry:
    # remove the newest commit file, so Spark re-runs that batch id on restart.
    replayed = {}
    for root, names in ((tmp_path / "eo", ("quality", "features_user_velocity_5m", "features_device_sharing_15m")),
                        (naive_root, ("features_user_velocity_5m",))):
        for name in names:
            commits = sorted((root / "ck" / name / "commits").glob("[0-9]*"), key=lambda p: int(p.name))
            commits[-1].unlink()
            (commits[-1].parent / f".{commits[-1].name}.crc").unlink(missing_ok=True)  # Hadoop checksum
            replayed[(root.name, name)] = int(commits[-1].name)
    # The quality query's newest batch has data; make every feature replay re-emit closed windows too.
    _run(spark, tmp_path / "eo", _exactly_once(pg))
    _run(spark, naive_root, lambda n, c: NaiveAppendSink(pg, n, c), features=["user_velocity_5m"],
         include_quality=False)

    assert read_features(pg) == exp.windows
    assert _quality_totals(pg) == quality_before
    skipped = _scalar(pg, "SELECT count(*) FROM stream_replayed_batches")
    assert skipped == 3, "each exactly-once query must detect its replayed batch"
    naive_after = _scalar(pg, "SELECT sum(txn_count) FROM naive_window_features")
    replay_rows = _scalar(pg, "SELECT sum(txn_count) FROM naive_window_features WHERE batch_id = "
                              f"{replayed[('naive', 'features_user_velocity_5m')]}")
    assert naive_after > naive_before, "negative control: the naive sink double counts the replayed batch"
    assert naive_after - naive_before == replay_rows // 2


@needs_spark
@needs_pg
def test_crash_inside_the_sink_transaction_leaves_nothing_and_recovers(spark, pg, tmp_path):
    from stream_features.sink import PostgresFeatureSink, read_features

    raws = _phases(seed=9)
    exp = oracle.expected(raws, POLICY)
    harness.write_parquet_phase(spark, str(tmp_path / "src"), raws[0])
    _run(spark, tmp_path, _exactly_once(pg))
    harness.write_parquet_phase(spark, str(tmp_path / "src"), raws[1])

    class Crash(RuntimeError):
        pass

    def crashing(name, cid):
        def boom(batch_id, rows):
            if rows:  # crash on the batch that writes closed windows, after the upserts ran
                raise Crash(f"simulated crash in {name} batch {batch_id}")
        return PostgresFeatureSink(pg, name, cid, before_commit=boom)

    before = read_features(pg)
    with pytest.raises(Exception, match="simulated crash"):
        _run(spark, tmp_path, crashing, features=["user_velocity_5m"], include_quality=False)
    assert read_features(pg) == before, "a failed transaction must not leave partial windows"
    assert _scalar(pg, "SELECT max(batch_id) FROM stream_batch_commits "
                       "WHERE query_name = 'features_user_velocity_5m'") == 2, "the crashed batch was not claimed"
    # Restart with a healthy sink; then deliver the last phase. The result is exactly the oracle's.
    _run(spark, tmp_path, _exactly_once(pg))
    harness.write_parquet_phase(spark, str(tmp_path / "src"), raws[2])
    _run(spark, tmp_path, _exactly_once(pg))
    assert read_features(pg) == exp.windows
    assert _quality_totals(pg) == exp.outcomes


@needs_spark
@needs_pg
def test_lost_checkpoint_rebuild_converges_without_ledger_confusion(spark, pg, tmp_path):
    from stream_features.sink import read_features

    raws = _phases(seed=10)
    for raw in raws:
        harness.write_parquet_phase(spark, str(tmp_path / "src"), raw)
    # Everything arrives in one batch on a fresh checkpoint: no row is late, so the expected output is the
    # single-batch oracle, and the trailing batch closes windows up to the final watermark.
    exp_single = oracle.expected([[r for raw in raws for r in raw]], POLICY)
    _run(spark, tmp_path, _exactly_once(pg))
    assert read_features(pg) == exp_single.windows
    shutil.rmtree(tmp_path / "ck")  # checkpoint lost: batch ids restart at 0 under a new checkpoint id
    _run(spark, tmp_path, _exactly_once(pg))
    assert read_features(pg) == exp_single.windows
    assert _scalar(pg, "SELECT count(DISTINCT checkpoint_id) FROM stream_batch_commits "
                       "WHERE query_name = 'quality'") == 2
    assert _scalar(pg, "SELECT count(*) FROM stream_replayed_batches") == 0


# --------------------------------------------------------------------------- Avro (CI: spark-avro)

def _confluent(schema_id: int, event: dict) -> bytes:
    import fastavro

    schema = fastavro.parse_schema(json.loads(Path("data-eng/schemas/transaction_event.avsc").read_text()))
    buf = io.BytesIO()
    fastavro.schemaless_writer(buf, schema, event)
    return b"\x00" + schema_id.to_bytes(4, "big") + buf.getvalue()


@needs_spark
@needs_avro
def test_confluent_avro_frames_decode_or_quarantine(spark):
    from pyspark.sql import functions as F

    from stream_features.job import classify, decode, kafka_like_schema

    good = _good(amount=42.5)
    values = {
        "good": _confluent(7, good),
        "bad_magic": b"\x01" + _confluent(7, good)[1:],
        "unknown_id": _confluent(99, good),
        "truncated": b"\x00\x00\x00",
        "garbage": b"\x00\x00\x00\x00\x07" + b"\xff" * 9,  # an unterminated varint
        "future": _confluent(7, _good(timestamp=synthetic.BASE_MS + 3_600_000)),
    }
    from datetime import datetime, timezone
    rows = [("t", 0, i, datetime.fromtimestamp(synthetic.BASE_MS / 1000, tz=timezone.utc), v)
            for i, v in enumerate(values.values())]
    frame = spark.createDataFrame(rows, kafka_like_schema())
    out = classify(decode(frame, "confluent-avro", frozenset({7})), POLICY).orderBy("offset").collect()
    reasons = dict(zip(values, (r["reject_reason"] for r in out)))
    decoder = oracle.make_avro_decoder(Path("data-eng/schemas/transaction_event.avsc").read_text(), frozenset({7}))
    expected = {k: oracle.classify(RawRecord("t", 0, 0, synthetic.BASE_MS, v), POLICY, decoder)[1]
                for k, v in values.items()}
    assert reasons == expected
    assert reasons["good"] is None and reasons["bad_magic"] == "bad_confluent_frame"
    assert reasons["unknown_id"] == "unknown_schema_id" and reasons["truncated"] == "bad_confluent_frame"
    assert reasons["future"] == "future_event_time"
    assert out[0]["event_ms"] == good["timestamp"] and out[0]["amount"] == Decimal("42.50")
    assert frame.select(F.count("*")).first()[0] == len(values)


def test_avro_decoding_refuses_to_start_without_registry_ids():
    if not _have_spark():
        pytest.skip("needs pyspark and Java")
    from stream_features.job import decode

    with pytest.raises(ValueError, match="fail closed"):
        decode(None, "confluent-avro", frozenset())
    with pytest.raises(ValueError, match="value_format"):
        decode(None, "protobuf")
