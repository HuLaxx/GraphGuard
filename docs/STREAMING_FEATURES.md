# Streaming velocity features (Spark Structured Streaming → Postgres, exactly once)

**Scope:** synthetic transactions on a local Kafka broker, read with Confluent-framed Avro through Schema Registry,
processed by a single-node local Spark 3.5, and written to a disposable Postgres. It is not a cluster deployment, and
it is not connected to the scoring service yet. Every number below comes from CI on a shared GitHub runner, so none
of it is an SLA.

## What it computes

| Feature | Key | Window | Columns |
| --- | --- | --- | --- |
| `user_velocity_5m` | `user_id`, `currency` | 5-minute tumbling, event time | `txn_count`, same-currency `amount_sum` / `amount_max`, `distinct_devices`, `distinct_merchants`, first / last event time |
| `device_sharing_15m` | `device_id` | 15-minute tumbling, event time | `txn_count`, `distinct_users` (many users on one device is a mule / account-takeover signal), `distinct_merchants` |

The definitions live in [`stream_features/policy.json`](../stream_features/policy.json). `load_policy` refuses:

- unknown keys;
- a dedupe key other than `transaction_id`;
- malformed durations;
- a window longer than 12× the watermark, which would leave state unbounded.

## Pipeline and semantics

```text
Kafka topic (3 partitions; Confluent Avro: magic byte 0 + 4-byte schema id + payload)
  └─ decode: frame check → schema id must be registered under <topic>-value → from_avro (PERMISSIVE)
     └─ classify: first failing rule → reject_reason
        ├─ quality query (stateless) ─────────► stream_quarantine (keyed by topic/partition/offset)
        │                                       stream_quality_counts (per batch, per outcome)
        └─ valid rows only
           └─ withWatermark(event_time, 10 min)
              └─ dropDuplicatesWithinWatermark(transaction_id)        ← producer retries
                 └─ window(event_time, 5 min | 15 min) per key, append mode, RocksDB state store
                    └─ foreachBatch ─► Postgres: ledger row + upserts in ONE transaction
```

- **Late data.** An event is late when its event time is ≤ the watermark of the micro-batch it arrives in. The
  watermark is the maximum valid event time seen in earlier batches minus 10 minutes, and it never decreases. Late
  rows are dropped and counted, through `numRowsDroppedByWatermark` on the dedupe operator.
  - *Why dedupe comes first:* a windowed aggregation on its own judges lateness by **window end**. It would count a
    late event whenever that event's window is still open, which is a different and less obvious contract.
- **Out of order but on time.** An event behind others but ahead of the watermark is counted. The scenario includes
  25 of these per run.
- **Poisoned timestamps.** Invalid rows are filtered *before* `withWatermark`. A record that claims to be 2 days ahead
  of its own Kafka timestamp is quarantined as `future_event_time`, and it cannot advance the watermark and close
  every open window.
- **Duplicates.** Byte-identical producer retries are removed while their key is inside the watermark. A retry that
  arrives after the watermark has passed its event time is late, not double counted.
- **Partial windows.** Append mode writes a window once, when the watermark passes its end. Windows that are still
  open stay in state and are never written half-finished. The tests assert this.
- **Exactly-once effects.** Spark delivers to `foreachBatch` at least once: a crash after the sink commits but before
  `commits/<batch_id>` is written replays the batch. The ledger key is `(query_name, checkpoint_id, batch_id)`, and it
  is inserted in the same Postgres transaction as the batch's rows, so a replay finds it, skips the batch and logs it
  in `stream_replayed_batches`.
  - `checkpoint_id` names one checkpoint lineage. A brand-new checkpoint restarts batch ids at 0, and it must not be
    mistaken for a replay.
  - Feature rows are also upserted on `(feature, entity, window_start)`, so a rebuild after a lost checkpoint
    converges to the same values.
- **Quarantine reasons:**
  - `bad_confluent_frame`, `unknown_schema_id`, `malformed_payload`;
  - `unsupported_schema_version`, `missing_field` (null or blank), `bad_currency` (not `^[A-Z]{3}$`);
  - `bad_amount` (≤ 0, NaN or above `max_amount`), `bad_timestamp`, `future_event_time` (more than 300 s after the
    Kafka timestamp).

  Raw payloads are not stored: only the SHA-256 and the Kafka coordinates are.

Batch output is collected on the driver. That is bounded here, because a feature batch holds only the windows that
just closed. A higher-volume deployment would write per partition, with the ledger keyed by `(batch_id, partition)`.

## How it is verified

[`stream_features/oracle.py`](../stream_features/oracle.py) re-implements the semantics above in plain Python, with
no Spark code. [`stream_features/synthetic.py`](../stream_features/synthetic.py) builds a deterministic three-batch
scenario, with these per-batch contents:

1. Batch 1: 400 events over 30 minutes, locally shuffled, with 20 retries in the same batch.
2. Batch 2:
   - 200 more events;
   - 25 late events;
   - 25 events that are out of order but on time;
   - 15 retries that the state removes;
   - 10 late retries.
3. Batch 3: events that advance time to minute 72, leaving the newest windows open.

Each batch also carries every invalid reason.

| Test ([`test_stream_features.py`](../tests/unit/test_stream_features.py)) | What must hold |
| --- | --- |
| `test_streaming_features_match_the_oracle_across_batches` | Postgres features equal the oracle exactly. Open windows are absent. Late rows per query and per-batch watermarks equal the oracle's. Quarantine (by Kafka coordinates) and per-reason counts equal the oracle's. `valid = late + duplicates + accepted` |
| `test_replayed_batch_is_skipped_by_the_ledger_but_doubles_a_naive_sink` | With the newest Spark commit removed from all 3 queries, the restart is skipped 3 times and nothing changes. The naive append sink double counts the same replay |
| `test_crash_inside_the_sink_transaction_leaves_nothing_and_recovers` | An exception after the upserts, inside the transaction, leaves no rows and no ledger claim. The restart, plus the last batch, equals the oracle |
| `test_lost_checkpoint_rebuild_converges_without_ledger_confusion` | After the checkpoint is deleted, the full re-read gives identical features, two checkpoint lineages are in the ledger, and 0 batches are falsely treated as replays |
| `test_confluent_avro_frames_decode_or_quarantine` (CI, spark-avro) | Good, bad-magic, unknown-id, truncated, malformed and future-time frames match the oracle's Avro decoder |
| policy and oracle unit tests | Every validation rule, the `<=` lateness boundary, the watermark sequence, and the policy refusals |

In CI, `GRAPHGUARD_STREAM_FEATURES_REQUIRE=spark,postgres,avro` makes a missing dependency fail the run instead of
skipping a test. [`stream_features/kafka_acceptance.py`](../stream_features/kafka_acceptance.py) then repeats the
parity and replay checks on the real broker, measures throughput, and runs a live freshness test.

## CI evidence

Run [53038115005](https://github.com/HuLaxx/GraphGuard/actions/runs/53038115005) on `5345b8d`, job "Spark streaming
features". The data is synthetic. The runner is ubuntu-latest with `local[4]` Spark 3.5.3, the RocksDB state store,
Java 17 and Postgres 16. Kafka and Schema Registry are cp 7.5.0.

| Check | Result |
| --- | --- |
| pytest `tests/unit/test_stream_features.py` | **30 passed, 0 skipped** (skips are a CI failure). **90%** line coverage of `stream_features` (the broker harness runs in its own step) |
| Real-broker parity (3 partitions, Schema Registry Avro, one micro-batch per phase) | 780 records. Outcomes: 756 valid, 8 `bad_amount`, 4 `missing_field`, 2 each of `bad_confluent_frame` / `bad_currency` / `bad_timestamp` / `future_event_time` / `unsupported_schema_version`, 1 `unknown_schema_id`, 1 `malformed_payload`. **Features, quarantine, outcomes and late rows all equal the oracle**: 584 closed windows written, 61 open windows held in state, 35 late, 35 duplicates, 686 accepted |
| Real-broker replay | The newest commit was removed for all 3 queries (feature batches 5 and 5, quality batch 2). **3/3 replays skipped by the ledger**; features and quality counts were unchanged |
| Throughput: 200,000 Avro events, `maxOffsetsPerTrigger` 50,000 (5 data batches) | Job wall time **32.4 s** for 3 concurrent queries reading the same events. While busy: `user_velocity_5m` **6,363 rows/s** (batch p50 6.9 s, p95 7.9 s, up to 140,276 state rows); `device_sharing_15m` **7,355 rows/s** (p50 5.6 s, p95 8.0 s); quality **9,946 rows/s**. 0 late rows. Producer: 244,792 events/s; Avro encode: 116,643 events/s |
| Freshness (live producer at 500 events/s for 40 s; 2 s trigger; 5 s watermark; 10 s windows) | Window end → Postgres row: p50 **8.95 s**, p95 **9.00 s**, p99 9.00 s, over 1,764 window rows. This is dominated by the 5 s watermark plus the trigger cadence. **Completeness 12,580/12,580** events in closed windows; 0 late rows |

Two Spark behaviours were found by the oracle, and both are fixed and covered:

1. `from_json` in PERMISSIVE mode returns an **all-null struct** for malformed JSON, not null. The job now uses the
   corrupt-record column.
2. `from_avro` in PERMISSIVE mode does the same for an undecodable Avro payload. CI run
   [53037014356](https://github.com/HuLaxx/GraphGuard/actions/runs/53037014356) failed on it: a corrupt frame was
   quarantined as `missing_field`. Schema v1 has no nullable fields, so any null field now means
   `malformed_payload`.

## Run it locally

```bash
python -m pip install -r requirements-stream-features-ci.txt        # Java 17 must be on PATH
export GRAPHGUARD_FEATURES_PG_DSN=postgresql://user:pass@127.0.0.1:5432/features   # a disposable database
pytest tests/unit/test_stream_features.py -v                       # JSON fixtures; the Avro test needs:
export GRAPHGUARD_SPARK_PACKAGES=org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.3,org.apache.spark:spark-avro_2.12:3.5.3
docker compose -f docker-compose.ingestion.yml up -d --wait zookeeper kafka schema-registry
python -m stream_features.kafka_acceptance                         # parity, replay, throughput, freshness
python -m stream_features.job --topic <topic> --checkpoint .local/ck --trigger "10 seconds" --run-seconds 120
```

`reset()` in `sink.py` drops the job's tables, so point the DSN only at a throwaway database.

## Limits

- Single-node local Spark. There is no cluster, autoscaling or shuffle across machines, so the throughput figures
  describe this runner only.
- Events of one key can only be deduplicated if their retries carry the same `transaction_id`. Conflicting content
  under one id keeps the first copy here. The Neo4j ledger path (`data-eng/consumers`) is the one that quarantines
  conflicting rewrites.
- Spark does not commit consumer offsets to Kafka; the checkpoint is the source of truth. If the checkpoint is lost,
  the job re-reads from `earliest`, and the upserts make that converge, as `test_lost_checkpoint_rebuild...` shows.
- The quality counts of an abandoned checkpoint lineage stay in `stream_quality_counts`. Reconcile per
  `checkpoint_id`.
- The features are not yet read by the scoring service. That is the next step after #24 merges.
- The older `data-eng/spark/feature_engineering.py` and `data-eng/flink/` remain unverified code written to the spec.
  This job is the verified streaming path.
