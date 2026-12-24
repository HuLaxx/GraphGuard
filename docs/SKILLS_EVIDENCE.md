# GraphGuard skills evidence

This page maps each skill to the code that implements it and the CI evidence behind it. Everything here
is a personal portfolio project built on **synthetic data**. None of it describes employer systems.

Status values:
- **verified**: a green CI run on the linked code demonstrates it.
- **implemented**: the code exists but has no CI proof yet.
- **planned**: not built.

Updated: 2026-12-24 ([PR #28](https://github.com/HuLaxx/GraphGuard/pull/28)). The open PRs #21, #23, #24, #25 and #27
each carry their own version of this table with verified rows. Merge them so that every row is kept.

| Skill | Where in the code | Evidence | Status |
| --- | --- | --- | --- |
| Live drift monitoring on served scores (PSI, sliding window) | [monitor.py](../ml/drift/monitor.py), [profile.py](../ml/drift/profile.py), [LIVE_DRIFT_MONITORING.md](LIVE_DRIFT_MONITORING.md) | [Run 51665695002](https://github.com/HuLaxx/GraphGuard/actions/runs/51665695002): 0 critical checkpoints in 510 on stable traffic (10 held-out seeds). amount_inflation, device_farm and fraud_surge were each detected 5/5, with a worst delay of 300 / 375 / 700 events | verified (synthetic) |
| Null-calibrated alert thresholds | [pipeline.py `calibrate_thresholds`](../ml/drift/pipeline.py), [drift_policy.json](../ml/drift/drift_policy.json) | Same run: per-signal thresholds come from stable PSI on 10 calibration seeds that are disjoint from the evaluation seeds (a test asserts this). The stable warning rate is 0.59%; with a single global threshold it was 33% in a local run | verified (synthetic) |
| Drift detection gate in CI, including a documented blind spot | [check_gate](../ml/drift/pipeline.py), [tests](../tests/unit/test_live_drift.py) | Same run: the gate passed. Tests prove it fails on a stable-traffic critical alert, a high warning rate, a missed or late shift, and on any detection of label-only drift. That last scenario has identical features while recall falls from 0.767 to 0.180 | verified (synthetic) |
| Prometheus alerting (rules, promtool unit tests) | [graphguard-drift.rules.yml](../infrastructure/prometheus/rules/graphguard-drift.rules.yml), [rule tests](../infrastructure/prometheus/rules/graphguard-drift.rules.test.yml) | Same run: 7 rules, `promtool test rules` SUCCESS, and a mutated feature rule is caught. End to end on Prometheus v2.55.1: score and feature critical alerts, model mismatch and monitor down fired; no drift alert fired on stable traffic | verified |
| Observability (Prometheus metrics) | [service.py](../ml/drift/service.py) | Same run: the PSI Prometheus scraped equals the monitor's report. A unit test checks that every metric the rules use is exported | verified |
| API security and idempotent ingest | [service.py](../ml/drift/service.py), [monitor.py](../ml/drift/monitor.py) | Same run, 46 pytest passed: 401 without the key; 422 on extra, string, bool, NaN, out-of-range and oversized inputs, with no value echoed; redelivered events are counted as duplicates; a tampered or wrongly pinned profile is refused | verified |
| API latency (p50/p95/p99) and throughput | [e2e.py](../ml/drift/e2e.py) | Same run, 1 uvicorn worker: `POST` of 100 events p95 **3.96 ms**, `GET /v1/drift` p95 **1.32 ms**, 29,340 events/s ingest | verified (synthetic, shared runner, not an SLA) |
| Containerised service | [Dockerfile](../infrastructure/drift-monitor/Dockerfile), [docker-compose.yml](../docker-compose.yml) | Same run: the image builds (72.9 MB) and runs as uid 10001 on a read-only rootfs; it ingests events and serves metrics; a wrong profile pin stops it at startup | verified |
| MLflow model registry and CI evaluation gate | [release_gate.py](../ml/registry/release_gate.py), [policy](../ml/registry/release_policy.json) | Job "MLflow model registry and release gate" on `main` (#17): the clean candidate is promoted, and a sabotaged model is rejected without moving `@champion` | verified |
| Serving the registry `@champion` model | PR #24 | See PR #24 | verified on PR #24 (not yet on `main`) |
| Vector search on Qdrant and recall@k evaluation | PR #27 | See PR #27 | verified on PR #27 (not yet on `main`) |
| Kafka + Avro + Schema Registry → Neo4j | [graph builder](../data-eng/consumers/graph_builder.py), [integration tests](../tests/integration/test_ingest_kafka_neo4j.py) | Job "Real Kafka / Neo4j ingestion integration" on `main` | verified |
| Point-in-time features (leakage-safe) | [point_in_time_features.py](../data-eng/consumers/point_in_time_features.py), [pit_baselines.py](../ml/training/pit_baselines.py) | Job "Synthetic point-in-time ML baselines" on `main`. The drift traffic generator reproduces these features draw for draw (a unit test asserts it) | verified |
| Calibration and drift (offline report) | [synthetic_calibration_drift.py](../ml/monitoring/synthetic_calibration_drift.py) | [Run 45093440305](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440305), offline report | verified (offline report) |
| Explainability (native SHAP) and its latency | [verified_shap.py](../ml/explainability/verified_shap.py), [benchmark_local.py](../ml/review/benchmark_local.py) | Job "Reproducible signed local case and SHAP p50/p95" on `main` | verified |
| End-to-end browser acceptance | [browser_acceptance.py](../ml/review/browser_acceptance.py) | Jobs "Real signed Chromium analyst case review" and "Same Kafka event through signed real Chromium" on `main` | verified |
| RAG project guide (cited answers) | [project-guide](../frontend/project-guide) | Job "Unit tests, index freshness and retrieval eval" on `main` (#22) | verified |
| Terraform (AWS S3/Glue/Athena research root) | [terraform/research](../infrastructure/terraform/research) | [Run 45093440263](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440263): fmt/init/validate offline only | verified (validate only, no apply) |
| Kubernetes and Helm (kind in CI) | PR #21 | See PR #21 | verified on PR #21 (not yet on `main`) |
| Dependency security (npm advisory gate) | [ci.yml `npm-audit-inventory`](../.github/workflows/ci.yml), [package-lock.json](../frontend/package-lock.json) | Red on `main`. Green on this PR head, and on #21/#23/#24/#27, with the same lockfile lines | verified on PR heads (not yet on `main`) |
| Delayed-label performance monitoring (precision/recall from verdicts) | none | none | planned |
| AWS services via LocalStack (S3/Kinesis/Lambda) | none | none | planned |
| Spark Structured Streaming / Flink (watermarks, late data) | [data-eng/flink](../data-eng/flink) (not exercised in CI) | none | implemented (unverified) |
| dbt / Snowflake and data quality tests | none | none | planned |
