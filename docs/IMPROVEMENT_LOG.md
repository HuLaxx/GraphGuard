# GraphGuard improvement log

There is one entry per improvement PR. Each entry lists its evidence and a status:
**COMPLETED & VERIFIED** (green CI on the PR head), **IMPLEMENTED BUT NOT VERIFIED**, or **BLOCKED**.
All data is synthetic, and the numbers come from the CI runs linked in each entry.

This log did not exist when the earlier work merged to `main` (see [PROGRESS_SCORECARD.md](PROGRESS_SCORECARD.md)). That work covers:

- Kafka/Avro → Neo4j integration (#1–#16);
- point-in-time ML baselines;
- native SHAP with p50/p95;
- calibration and drift reporting;
- real Chromium analyst review;
- the MLflow model registry with a CI release gate (#17).

The open PRs #21 (Kubernetes/Helm on kind), #23 (legacy API hardening), #24 (serving the registry champion),
#25 (analyst UI states and accessibility), #27 (similar-case retrieval on Qdrant), #28 (live drift monitoring) and
#29 (delayed-label performance monitoring) each add their own entry to this file. Whichever PR merges later needs a
doc-only conflict resolution that keeps every entry.

---

## 2026-12-31: Spark Structured Streaming velocity features with an exactly-once Postgres sink ([PR #30](https://github.com/HuLaxx/GraphGuard/pull/30))

**Status: COMPLETED & VERIFIED.** On PR head `5345b8d`, the job "Spark streaming features" passed both verification
steps in [run 53038115005](https://github.com/HuLaxx/GraphGuard/actions/runs/53038115005). The other CI jobs were
green on the same head except `npm full / production advisory inventory`. That job is red on `main` too, from a new
high advisory in a transitive dev dependency (js-yaml, GHSA-2xrw-5p2q-h55j) that this PR does not touch; see Limits.
Details: [STREAMING_FEATURES.md](STREAMING_FEATURES.md).

### Why

`main` ingests Kafka/Avro into Neo4j, and it computes point-in-time features one event at a time from a SQLite
ledger. It had no stream processor. `data-eng/spark/feature_engineering.py` and `data-eng/flink/` were written to
the spec and never run. The skills table listed "Spark Structured Streaming / Flink (watermarks, late data)" as
*implemented (unverified)*. Watermarks, late data and idempotent sinks are what streaming data-engineering roles
actually test for.

### What changed

- New package `stream_features/`:
  - **`job.py`**:
    - **Decode:** Spark's Kafka source reads Confluent-framed Avro. The magic byte is checked, and only schema ids
      registered under `<topic>-value` are accepted (fail closed). JSON fixtures are also supported.
    - **Validate:** nine quarantine reasons. Invalid rows are removed *before* `withWatermark`, so a far-future
      timestamp cannot close open windows.
    - **Dedup and windows:** `dropDuplicatesWithinWatermark(transaction_id)`, then tumbling event-time windows in
      append mode, with the RocksDB state store.
    - **Queries:** a stateless quality query plus one query per feature.
  - **`sink.py`**: a `foreachBatch` sink to Postgres. The ledger row `(query, checkpoint_id, batch_id)` is written in
    the same transaction as the upserts, so a replayed batch is skipped and logged. `NaiveAppendSink` is the negative
    control.
  - **`oracle.py`**: an independent pure-Python model of validation, the per-batch watermark, dedup and windows.
  - **`synthetic.py`**: deterministic edge-case streams: disorder, retries in and across batches, late events and
    late retries, out-of-order events that are still on time, every invalid reason, and open windows at the end.
  - **`policy.json` and `policy.py`**: validated feature definitions.
  - **`kafka_acceptance.py`**: real-broker parity, replay, throughput and freshness.
- `tests/unit/test_stream_features.py`: 30 tests.
- `.github/workflows/stream-features.yml`: a Postgres service, Kafka and Schema Registry, and Java 17. Skips are
  forbidden in CI. Results are posted to the PR, with log tails on failure.
- `docs/STREAMING_FEATURES.md` is the runbook. `data-eng/spark/README.md` now marks the old batch file as unverified
  and points to this job.
- `frontend/package-lock.json`: the same 6-line transitive advisory fix carried by #21, #23–#25 and #27–#29.

### Evidence (run 53038115005, synthetic data, shared GitHub runner, local Spark, not an SLA)

| Check | Result |
| --- | --- |
| pytest `tests/unit/test_stream_features.py` | **30 passed, 0 skipped**, **90%** line coverage of `stream_features` (the broker harness runs in its own step) |
| Oracle parity, unit (file source, 3 micro-batches) | Features, quarantine by Kafka coordinates, per-reason counts, late rows per query and per-batch watermarks all equal the oracle. No open window was written. `valid = late + duplicates + accepted` |
| Replay, unit | The newest commit was removed for all 3 queries: **3/3 replays skipped**, nothing changed. The naive sink **double counts** the same replay |
| Crash inside the sink transaction | No rows and no ledger claim for the crashed batch. The restart is exact |
| Lost checkpoint | The rebuild gives identical features, two checkpoint lineages in the ledger, and 0 false replay skips |
| Real-broker parity (3 partitions, Schema Registry Avro) | 780 records: 756 valid, 24 quarantined across 9 reasons. **All 4 equality checks pass**: 584 closed windows written, 61 held open, 35 late, 35 duplicates, 686 accepted |
| Real-broker replay | **3/3 replays skipped by the ledger**; features and quality counts unchanged |
| Throughput (200,000 Avro events, `maxOffsetsPerTrigger` 50,000, `local[4]`) | Wall time 32.4 s for 3 concurrent queries. While busy: `user_velocity_5m` **6,363 rows/s** (batch p95 7.9 s, up to 140,276 state rows); `device_sharing_15m` **7,355 rows/s**; quality 9,946 rows/s. 0 late rows |
| Freshness (live producer at 500 events/s; 2 s trigger; 5 s watermark; 10 s windows) | Window end → Postgres row: p50 **8.95 s**, p95 **9.00 s**, over 1,764 window rows. **12,580/12,580** events in closed windows counted |

Two failures were found during development and are kept visible. Both are Spark PERMISSIVE-mode behaviours that the
oracle caught:

1. **Malformed JSON.** `from_json` returns an all-null struct, not null, so broken JSON was counted as
   `missing_field`. The first local test run failed on it. The job now uses the corrupt-record column.
2. **Undecodable Avro.** `from_avro` does the same for an undecodable payload. The first CI run
   ([53037014356](https://github.com/HuLaxx/GraphGuard/actions/runs/53037014356)) failed the unit Avro test and
   2 of the 7 real-broker parity checks. Schema v1 has no nullable fields, so any null field now means
   `malformed_payload`.

A design point also came out of the semantics check. A windowed aggregation on its own judges lateness by window
end, so it would silently count late events whose window is still open. Putting dedup first makes lateness
per-event (`event_time <= watermark`), which is what the job documents.

### Limits

- The data is synthetic, and Spark runs locally on a shared runner. Throughput describes this setup, not a cluster.
  The freshness figure is mostly the configured watermark plus the trigger.
- Batch output is collected on the driver. That is bounded by the windows that close per batch. Per-partition
  writes would be needed at higher volume.
- The features are not yet consumed by the scoring service. That needs #24, and this PR is not stacked on it.
- Progress metrics go to the PR report, not to Prometheus.
- The npm full-tree audit is red on `main` and on every PR head because of a new advisory (js-yaml < 4.3.3, high;
  minimatch < 11.0.25 and semver, moderate, all transitive dev dependencies). This PR keeps the lockfile identical
  to the other open PRs, so merges stay conflict-free. `npm --prefix frontend audit fix --package-lock-only` is the
  likely fix, in its own change.

### Engineering score (100-point rubric, verified evidence on `main` only)

Before this PR: **65/100**, the `main` baseline recorded in #27–#29. With this PR merged: **71/100** (+6). The open
PRs #21, #23–#25 and #27–#29 are not counted here.

| Category | Before | After | Reason |
| --- | --- | --- | --- |
| Core functionality (20) | 14 | 15 | a running stream processor that produces scoring features |
| Architecture and code quality (15) | 9 | 9 | clean module, but the legacy code paths are unchanged |
| Data/ML engineering maturity (15) | 11 | 13 | event-time watermarks, late-data accounting, dedup, stateful windows, exactly-once effects, schema-registry decode, quarantine with reconciliation |
| Tests and CI (15) | 11 | 12 | exact parity with an independent oracle on files and on a real broker, replay with a negative control, crash and lost-checkpoint tests, skips forbidden in CI |
| Security and reliability (10) | 5 | 6 | fail-closed schema ids, a poisoned-timestamp guard, a transactional ledger, crash recovery; raw payloads not stored |
| Deployment and reproducibility (10) | 5 | 5 | reproducible in CI from seeds; no image or deployment |
| UX and frontend (10) | 6 | 6 | unchanged |
| Documentation and evidence (5) | 4 | 5 | runbook, and a skills evidence table on `main` |

### Next backlog item

First, merge the green open PRs (#21, #23, #24, #25, #27, #28, #29, then this one), resolving the doc-only conflicts
in this log, in SKILLS_EVIDENCE.md and in the READMEs. Fix the new npm advisory in its own small change.

The next new work is to have the `@champion` scoring service (#24) read `user_velocity_5m` and `device_sharing_15m`
from Postgres at score time, with a point-in-time guard: only windows that closed before the event. Its score
events should go to the drift (#28) and performance (#29) monitors, so that one replayed Kafka stream drives
features, scoring and monitoring end to end.
