# GraphGuard skills evidence

This page maps each skill to the code that implements it and the CI evidence behind it. Everything here
is a personal portfolio project built on **synthetic data**. None of it describes employer systems.

Status values:
- **verified**: a green CI run on the linked code demonstrates it.
- **implemented**: the code exists but has no CI proof yet.
- **planned**: not built.

Updated: 2026-12-14 ([PR #24](https://github.com/HuLaxx/GraphGuard/pull/24)). Open PRs #21 (Kubernetes/Helm on kind,
containerised scoring) and #23 (legacy API rate limiting and load test) add their own verified rows. Merge them so that every row is kept.

| Skill | Where in the code | Evidence | Status |
| --- | --- | --- | --- |
| MLflow model registry and CI evaluation gate | [release_gate.py](../ml/registry/release_gate.py), [policy](../ml/registry/release_policy.json) | Job "MLflow model registry and release gate" on `main` (#17): the clean candidate is promoted, and a sabotaged model is rejected without moving `@champion` | verified |
| Serving the registry `@champion` model (MLOps) | [champion.py](../ml/registry/champion.py), [champion_service.py](../ml/serving/champion_service.py), [workflow](../.github/workflows/champion-serving.yml) | [Run 49388990052](https://github.com/HuLaxx/GraphGuard/actions/runs/49388990052): HTTP scores equal the registered model on 144 rows (max abs diff 0.0). The gate-rejected v2 is never served. Promoted v3 is hot-swapped under 6,145 live requests with 0 failed. Forcing the alias onto v2 gets a 409. Rollback is tested in pytest | verified |
| Model artifact integrity (supply chain) | [champion.py `artifact_tree_sha256`](../ml/registry/champion.py) | Same run: one byte appended to the champion's `model.xgb` makes the service refuse to start with `Artifact SHA-256 mismatch` | verified |
| API latency (p50/p95/p99) | [champion_e2e.py](../ml/serving/champion_e2e.py) | Same run, real uvicorn on loopback: p95 1.67 / 7.53 / 26.68 ms at concurrency 1 / 4 / 16, 0 errors in 3,100 requests | verified (synthetic, shared runner, not an SLA) |
| API security (auth, validation) | [champion_service.py](../ml/serving/champion_service.py), [tests](../tests/unit/test_champion_serving.py) | Same run, 36 pytest passed: 401 on a missing or wrong key, a separate admin key for reload, weak or reused keys refuse to start, 422 on missing/extra/label/identity/negative/string/bool/null/NaN/Inf inputs, 413 over 256 KiB, input values never echoed | verified |
| Observability (Prometheus) | [champion_service.py](../ml/serving/champion_service.py) | Same run: request, latency, score, rejection-reason and reload-outcome series, plus `model_info{version}` flipping 1/0 on swap and rollback, asserted in tests | verified |
| Test coverage | [workflow](../.github/workflows/champion-serving.yml) | Same run: 88% line coverage for `ml.registry` + `champion_service` | verified |
| Dependency security (npm advisory gate) | [ci.yml `npm-audit-inventory`](../.github/workflows/ci.yml), [package-lock.json](../frontend/package-lock.json) | Transitive `cross-spawn` 7.1.2 (critical GHSA-ghv9-86vm-4v8m) and `minimatch` 11.0.11, the same lines as #21 and #23. See the CI run on this PR | verified on this PR head (see the PR checks) |
| Kafka + Avro + Schema Registry → Neo4j | [graph builder](../data-eng/consumers/graph_builder.py), [integration tests](../tests/integration/test_ingest_kafka_neo4j.py) | Job "Real Kafka / Neo4j ingestion integration" on `main` | verified |
| Point-in-time features (leakage-safe) | [point_in_time_features.py](../data-eng/consumers/point_in_time_features.py), [pit_baselines.py](../ml/training/pit_baselines.py) | Job "Synthetic point-in-time ML baselines" on `main` | verified |
| Calibration and drift (PSI) monitoring | [synthetic_calibration_drift.py](../ml/monitoring/synthetic_calibration_drift.py) | [Run 45093440305](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440305), offline report | verified (offline report, not live monitoring) |
| Explainability (native SHAP) and its latency | [verified_shap.py](../ml/explainability/verified_shap.py), [benchmark_local.py](../ml/review/benchmark_local.py) | Job "Reproducible signed local case and SHAP p50/p95" on `main` | verified |
| End-to-end browser acceptance | [browser_acceptance.py](../ml/review/browser_acceptance.py) | Jobs "Real signed Chromium analyst case review" and "Same Kafka event through signed real Chromium" on `main` | verified |
| Terraform (AWS S3/Glue/Athena research root) | [terraform/research](../infrastructure/terraform/research) | [Run 45093440263](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440263): fmt/init/validate offline only | verified (validate only, no apply) |
| Kubernetes and Helm (kind in CI) | PR #21 | See PR #21 | verified on PR #21 (not yet on `main`) |
| RAG with embeddings and retrieval evaluation (recall@k) | [ml/serving/rag](../ml/serving/rag) | Unit tests in `tests/unit/test_rag.py`; no recall@k evaluation on Qdrant yet | implemented |
| Live drift monitoring on served scores | `graphguard_champion_score` histogram only | none | planned |
| AWS services via LocalStack (S3/Kinesis/Lambda) | none | none | planned |
| Spark Structured Streaming / Flink (watermarks, late data) | [data-eng/flink](../data-eng/flink) (not exercised in CI) | none | implemented (unverified) |
| dbt / Snowflake and data quality tests | none | none | planned |
