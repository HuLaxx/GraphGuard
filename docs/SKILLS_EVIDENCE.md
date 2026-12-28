# GraphGuard skills evidence

This page maps each skill to the code that implements it and the CI evidence behind it. Everything here
is a personal portfolio project built on **synthetic data**. None of it describes employer systems.

Status values:
- **verified**: a green CI run on the linked code demonstrates it.
- **implemented**: the code exists but has no CI proof yet.
- **planned**: not built.

Updated: 2026-12-28 ([PR #29](https://github.com/HuLaxx/GraphGuard/pull/29)). The open PRs #21, #23, #24, #25, #27
and #28 each carry their own version of this table with verified rows. Merge them so that every row is kept.

| Skill | Where in the code | Evidence | Status |
| --- | --- | --- | --- |
| Delayed-label model performance monitoring (precision from verdicts, recall from chargebacks) | [monitor.py](../ml/performance/monitor.py), [store.py](../ml/performance/store.py), [MODEL_PERFORMANCE_MONITORING.md](MODEL_PERFORMANCE_MONITORING.md) | [Run 52385180645](https://github.com/HuLaxx/GraphGuard/actions/runs/52385180645), held-out seeds: precision collapse (0.589 → 0.215) caught 5/5 within 15 days; recall collapse (0.804 → 0.489) caught 5/5 within 65 days; 0 critical in 919 stable checkpoints | verified (synthetic) |
| Statistically sound alerting on small samples (Wilson bounds) | [`classify`](../ml/performance/monitor.py), [performance_policy.json](../ml/performance/performance_policy.json) | Same run: 0.11% stable warning rate. Unit tests pin Wilson values and each status boundary | verified (synthetic) |
| Evaluation gate in CI with a calibration/held-out protocol | [pipeline.py `check_gate`, `build`](../ml/performance/pipeline.py), [tests](../tests/unit/test_performance_monitoring.py) | Same run: the reference comes from calibration seeds 7101–7105, the gate passed there first, then on held-out seeds 7201–7205. Tests prove the gate fails on 12 separate failure modes | verified (synthetic) |
| Point-in-time label joins, idempotent and out-of-order ingest | [store.py](../ml/performance/store.py) | Same run: tests show that shuffled or reversed ingest gives an identical report, a later revision is invisible to an earlier evaluation, and over HTTP 500 redelivered events count as duplicates and leave the report unchanged | verified |
| Data quality guards (refuse to report a biased metric) | [monitor.py](../ml/performance/monitor.py) | Same run: in a label-feed outage there were 0 false alerts, the stale feed was flagged at 72 h on 5/5 seeds, and precision was reported unmeasurable within 4–6 days | verified (synthetic) |
| Prometheus alerting (rules, promtool unit tests, mutation testing) | [graphguard-performance.rules.yml](../infrastructure/prometheus/rules/graphguard-performance.rules.yml), [rule tests](../infrastructure/prometheus/rules/graphguard-performance.rules.test.yml), [mutants](../scripts/check_performance_rule_mutants.sh) | Same run: 7 rules, `promtool test rules` SUCCESS, 3/3 mutants killed. A unit test checks that every metric the rules use is exported | verified |
| API security (auth, validation without echo, limits, integrity pins) | [service.py](../ml/performance/service.py) | Same run: 21/21 HTTP contract checks; a wrong reference pin refuses to start (exit 1) | verified |
| API latency (p50/p95/p99) and throughput | [http_check.py](../ml/performance/http_check.py) | Same run, 1 uvicorn worker: `POST /v1/scores` of 100 events p95 **3.31 ms**, `GET /v1/performance` p95 **6.71 ms**, replay at 61,449 events/s | verified (synthetic, shared runner, not an SLA) |
| MLflow model registry and CI evaluation gate | [release_gate.py](../ml/registry/release_gate.py), [policy](../ml/registry/release_policy.json) | Job "MLflow model registry and release gate" on `main` (#17): the clean candidate is promoted, and a sabotaged model is rejected without moving `@champion` | verified |
| Live score/feature drift monitoring (PSI) | PR #28 | See PR #28 | verified on PR #28 (not yet on `main`) |
| Serving the registry `@champion` model | PR #24 | See PR #24 | verified on PR #24 (not yet on `main`) |
| Vector search on Qdrant and recall@k evaluation | PR #27 | See PR #27 | verified on PR #27 (not yet on `main`) |
| Kubernetes and Helm (kind in CI) | PR #21 | See PR #21 | verified on PR #21 (not yet on `main`) |
| Hardened legacy scoring API and load test | PR #23 | See PR #23 | verified on PR #23 (not yet on `main`) |
| Accessible analyst UI states | PR #25 | See PR #25 | verified on PR #25 (not yet on `main`) |
| Kafka + Avro + Schema Registry → Neo4j | [graph builder](../data-eng/consumers/graph_builder.py), [integration tests](../tests/integration/test_ingest_kafka_neo4j.py) | Job "Real Kafka / Neo4j ingestion integration" on `main` | verified |
| Point-in-time features (leakage-safe) | [point_in_time_features.py](../data-eng/consumers/point_in_time_features.py), [pit_baselines.py](../ml/training/pit_baselines.py) | Job "Synthetic point-in-time ML baselines" on `main`. The performance gate scores streams with these exact features | verified |
| Calibration and drift (offline report) | [synthetic_calibration_drift.py](../ml/monitoring/synthetic_calibration_drift.py) | [Run 45093440305](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440305), offline report | verified (offline report) |
| Explainability (native SHAP) and its latency | [verified_shap.py](../ml/explainability/verified_shap.py), [benchmark_local.py](../ml/review/benchmark_local.py) | Job "Reproducible signed local case and SHAP p50/p95" on `main` | verified |
| End-to-end browser acceptance | [browser_acceptance.py](../ml/review/browser_acceptance.py) | Jobs "Real signed Chromium analyst case review" and "Same Kafka event through signed real Chromium" on `main` | verified |
| RAG project guide (cited answers) | [project-guide](../frontend/project-guide) | Job "Unit tests, index freshness and retrieval eval" on `main` (#22) | verified |
| Terraform (AWS S3/Glue/Athena research root) | [terraform/research](../infrastructure/terraform/research) | [Run 45093440263](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440263): fmt/init/validate offline only | verified (validate only, no apply) |
| Dependency security (npm advisory gate) | [ci.yml `npm-audit-inventory`](../.github/workflows/ci.yml), [package-lock.json](../frontend/package-lock.json) | Red on `main`. Green on this PR head ([CI run 52385180672](https://github.com/HuLaxx/GraphGuard/actions/runs/52385180672)), and on #21/#23/#24/#27/#28, with the same lockfile lines | verified on PR heads (not yet on `main`) |
| AWS services via LocalStack (S3/Kinesis/Lambda) | none | none | planned |
| Spark Structured Streaming / Flink (watermarks, late data) | [data-eng/flink](../data-eng/flink) (not exercised in CI) | none | implemented (unverified) |
| dbt / Snowflake and data quality tests | none | none | planned |
