# GraphGuard skills evidence

This page maps each skill to the code that implements it and the CI evidence behind it. Everything here
is a personal portfolio project built on **synthetic data**. None of it describes employer systems.

Status values:
- **verified**: a green CI run on the linked code demonstrates it.
- **implemented**: the code exists but has no CI proof yet.
- **planned**: not built.

Updated: 2026-12-31 ([PR #30](https://github.com/HuLaxx/GraphGuard/pull/30)). The open PRs #21, #23, #24, #25, #27,
#28 and #29 each carry their own version of this table with verified rows. Merge them so that every row is kept.

| Skill | Where in the code | Evidence | Status |
| --- | --- | --- | --- |
| Spark Structured Streaming (event-time watermarks, late data, stateful windows) | [job.py](../stream_features/job.py), [policy.json](../stream_features/policy.json), [STREAMING_FEATURES.md](STREAMING_FEATURES.md) | [Run 53038115005](https://github.com/HuLaxx/GraphGuard/actions/runs/53038115005): on a real 3-partition Kafka topic, 584 closed windows, 35 late rows and 35 duplicates **equal an independent oracle**; 61 open windows never written | verified (synthetic) |
| Exactly-once / idempotent streaming sink | [sink.py](../stream_features/sink.py) | Same run: a replay of the newest batch of 3 queries is skipped 3/3 by the transactional ledger; a naive sink double counts the same replay (unit test); a crash inside the transaction leaves nothing; a lost-checkpoint rebuild converges | verified |
| Kafka + Avro + Schema Registry with Spark (fail-closed schema ids) | [job.py `decode`](../stream_features/job.py), [kafka_acceptance.py](../stream_features/kafka_acceptance.py) | Same run: Confluent-framed Avro decoded by `from_avro`; bad frames, unknown schema ids and corrupt payloads are quarantined exactly as the oracle's fastavro decoder predicts | verified |
| Data quality: quarantine, reconciliation, poisoned-timestamp guard | [job.py `classify`](../stream_features/job.py), [oracle.py](../stream_features/oracle.py) | Same run: 9 reasons, quarantine keyed by Kafka coordinates equals the oracle, `valid = late + duplicates + accepted` holds; a timestamp 2 days ahead is quarantined before it can advance the watermark | verified (synthetic) |
| Streaming throughput and data freshness | [kafka_acceptance.py](../stream_features/kafka_acceptance.py) | Same run, `local[4]`: 200k Avro events, `user_velocity_5m` 6,363 rows/s while busy (batch p95 7.9 s); live freshness from window end to Postgres row p50 8.95 s / p95 9.00 s with a 5 s watermark; 12,580/12,580 events in closed windows counted | verified (synthetic, shared runner, not an SLA) |
| Postgres (transactional upserts, ledger design) | [sink.py `SCHEMA_SQL`](../stream_features/sink.py) | Same run: Postgres 16 service container; constraint-checked tables, `ON CONFLICT` upserts and ledger claim in one transaction | verified |
| Delayed-label model performance monitoring (Wilson-bound alerting, label joins, Prometheus rules) | PR #29 | See PR #29 | verified on PR #29 (not yet on `main`) |
| MLflow model registry and CI evaluation gate | [release_gate.py](../ml/registry/release_gate.py), [policy](../ml/registry/release_policy.json) | Job "MLflow model registry and release gate" on `main` (#17): the clean candidate is promoted, and a sabotaged model is rejected without moving `@champion` | verified |
| Live score/feature drift monitoring (PSI) | PR #28 | See PR #28 | verified on PR #28 (not yet on `main`) |
| Serving the registry `@champion` model | PR #24 | See PR #24 | verified on PR #24 (not yet on `main`) |
| Vector search on Qdrant and recall@k evaluation | PR #27 | See PR #27 | verified on PR #27 (not yet on `main`) |
| Kubernetes and Helm (kind in CI) | PR #21 | See PR #21 | verified on PR #21 (not yet on `main`) |
| Hardened legacy scoring API and load test | PR #23 | See PR #23 | verified on PR #23 (not yet on `main`) |
| Accessible analyst UI states | PR #25 | See PR #25 | verified on PR #25 (not yet on `main`) |
| Kafka + Avro + Schema Registry → Neo4j | [graph builder](../data-eng/consumers/graph_builder.py), [integration tests](../tests/integration/test_ingest_kafka_neo4j.py) | Job "Real Kafka / Neo4j ingestion integration" on `main` | verified |
| Point-in-time features (leakage-safe) | [point_in_time_features.py](../data-eng/consumers/point_in_time_features.py), [pit_baselines.py](../ml/training/pit_baselines.py) | Job "Synthetic point-in-time ML baselines" on `main` | verified |
| Calibration and drift (offline report) | [synthetic_calibration_drift.py](../ml/monitoring/synthetic_calibration_drift.py) | [Run 45093440305](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440305), offline report | verified (offline report) |
| Explainability (native SHAP) and its latency | [verified_shap.py](../ml/explainability/verified_shap.py), [benchmark_local.py](../ml/review/benchmark_local.py) | Job "Reproducible signed local case and SHAP p50/p95" on `main` | verified |
| End-to-end browser acceptance | [browser_acceptance.py](../ml/review/browser_acceptance.py) | Jobs "Real signed Chromium analyst case review" and "Same Kafka event through signed real Chromium" on `main` | verified |
| RAG project guide (cited answers) | [project-guide](../frontend/project-guide) | Job "Unit tests, index freshness and retrieval eval" on `main` (#22) | verified |
| Terraform (AWS S3/Glue/Athena research root) | [terraform/research](../infrastructure/terraform/research) | [Run 45093440263](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440263): fmt/init/validate offline only | verified (validate only, no apply) |
| Dependency security (npm advisory gate) | [ci.yml `npm-audit-inventory`](../.github/workflows/ci.yml), [package-lock.json](../frontend/package-lock.json) | Red on `main` and on every open PR head since a new js-yaml high advisory (GHSA-2xrw-5p2q-h55j) appeared. The 6-line fix carried by #21–#30 cleared the earlier advisories ([CI run 52385180672](https://github.com/HuLaxx/GraphGuard/actions/runs/52385180672)) | not currently green |
| AWS services via LocalStack (S3/Kinesis/Lambda) | none | none | planned |
| Flink CEP jobs | [data-eng/flink](../data-eng/flink) (not exercised in CI) | none | implemented (unverified) |
| dbt / Snowflake and data quality tests | none | none | planned |
