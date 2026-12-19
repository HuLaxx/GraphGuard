# GraphGuard skills evidence

This page maps each skill to the code that implements it and the CI evidence behind it. Everything here
is a personal portfolio project built on **synthetic data**. None of it describes employer systems.

Status values:
- **verified**: a green CI run on the linked code demonstrates it.
- **implemented**: the code exists but has no CI proof yet.
- **planned**: not built.

Updated: 2026-12-07 ([PR #21](https://github.com/HuLaxx/GraphGuard/pull/21), re-verified after merging `main` on head `a60f1c1`).

| Skill | Where in the code | Evidence | Status |
| --- | --- | --- | --- |
| Kubernetes and Helm | [Helm chart](../infrastructure/helm/graphguard-scoring), [kind config](../infrastructure/kind/kind-config.yaml), [workflow](../.github/workflows/k8s-kind.yml) | [Run 47740335449](https://github.com/HuLaxx/GraphGuard/actions/runs/47740335449): `helm install --wait` on kind, `helm test` passed, kubeconform 14/14 valid, rolling restart under traffic with 7,506 requests and 0 failed. Re-run after merging `main` ([47914361219](https://github.com/HuLaxx/GraphGuard/actions/runs/47914361219)): 7,783 requests, 0 failed | verified (kind only, no managed cluster) |
| Containerised model serving | [Dockerfile](../infrastructure/scoring-service/Dockerfile), [scoring_service.py](../ml/serving/scoring_service.py) | Same run: multi-stage build trains a deterministic synthetic model; non-root, read-only root FS; wrong model pin never becomes Ready | verified |
| API latency (p50/p95/p99) | [scoring_smoke.py](../ml/serving/scoring_smoke.py) | Same run: 500 synthetic requests at concurrency 4 through NodePort on a kind cluster on a shared runner, p50 4.73 / p95 7.13 / p99 8.18 ms, 0 errors | verified (synthetic, not a production SLA) |
| API security (auth, validation) | [scoring_service.py](../ml/serving/scoring_service.py), [tests](../tests/unit/test_scoring_service.py) | 47 pytest passed in the same run: 401 on missing/wrong key; 422 on extra, missing, negative, NaN and label-like fields; 413 on oversized bodies; input not echoed | verified |
| Observability (Prometheus) | [scoring_service.py](../ml/serving/scoring_service.py) | `/metrics` request, latency, score-distribution and model-info series, asserted in unit tests and in the in-cluster smoke | verified |
| Dependency security (npm advisory gate) | [ci.yml `npm-audit-inventory`](../.github/workflows/ci.yml), [print-npm-audit.mjs](../scripts/print-npm-audit.mjs), [package-lock.json](../frontend/package-lock.json) | [CI run 47914361076](https://github.com/HuLaxx/GraphGuard/actions/runs/47914361076): full-tree and production `npm audit` both 0 findings after bumping transitive `cross-spawn` to 7.1.2 (critical GHSA-ghv9-86vm-4v8m) and `minimatch` to 11.0.11 | verified |
| Kafka + Avro + Schema Registry → Neo4j | [graph builder](../data-eng/consumers/graph_builder.py), [integration tests](../tests/integration/test_ingest_kafka_neo4j.py) | [CI run 45239008187 (main)](https://github.com/HuLaxx/GraphGuard/actions/runs/45239008187), job "Real Kafka / Neo4j ingestion integration" | verified |
| Point-in-time features (leakage-safe) | [point_in_time_features.py](../data-eng/consumers/point_in_time_features.py), [pit_baselines.py](../ml/training/pit_baselines.py) | Same main run, job "Synthetic point-in-time ML baselines" | verified |
| MLflow model registry and CI evaluation gate | [release_gate.py](../ml/registry/release_gate.py), [policy](../ml/registry/release_policy.json) | Same main run, job "MLflow model registry and release gate": the clean candidate is promoted and a sabotaged model is rejected | verified |
| Calibration and drift (PSI) monitoring | [synthetic_calibration_drift.py](../ml/monitoring/synthetic_calibration_drift.py) | [Run 45093440305](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440305), offline report | verified (offline report, not live monitoring) |
| Explainability (native SHAP) and its latency | [verified_shap.py](../ml/explainability/verified_shap.py), [benchmark_local.py](../ml/review/benchmark_local.py) | Same main run, job "Reproducible signed local case and SHAP p50/p95" | verified |
| End-to-end browser acceptance | [browser_acceptance.py](../ml/review/browser_acceptance.py) | Same main run, jobs "Real signed Chromium analyst case review" and "Same Kafka event through signed real Chromium" | verified |
| Terraform (AWS S3/Glue/Athena research root) | [terraform/research](../infrastructure/terraform/research) | [Run 45093440263](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440263): fmt/init/validate offline only | verified (validate only, no apply) |
| RAG with embeddings and retrieval evaluation (recall@k) | [ml/serving/rag](../ml/serving/rag) | Unit tests in `tests/unit/test_rag.py`; no recall@k evaluation on Qdrant yet | implemented |
| Rate limiting and load test under rising concurrency | [rate_limiter.py](../ml/serving/rate_limiter.py) (legacy API only) | none yet | planned |
| Serving the registry `@champion` model | none | none yet | planned |
| AWS services via LocalStack (S3/Kinesis/Lambda) | none | none yet | planned |
| Spark Structured Streaming / Flink (watermarks, late data) | [data-eng/flink](../data-eng/flink) (not exercised in CI) | none | implemented (unverified) |
| dbt / Snowflake and data quality tests | none | none | planned |
