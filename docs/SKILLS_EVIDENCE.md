# GraphGuard skills evidence

This page maps each skill to the code that implements it and the CI evidence behind it. Everything here
is a personal portfolio project built on **synthetic data**. None of it describes employer systems.

Status values:
- **verified**: a green CI run on the linked code demonstrates it.
- **implemented**: the code exists but has no CI proof yet.
- **planned**: not built.

Updated: 2026-12-21 ([PR #27](https://github.com/HuLaxx/GraphGuard/pull/27)). The open PRs #21, #23, #24 and #25 each carry
their own version of this table with verified rows. Merge them so that every row is kept.

| Skill | Where in the code | Evidence | Status |
| --- | --- | --- | --- |
| Vector search on Qdrant (HNSW, payload-indexed filters) | [store.py](../ml/retrieval/store.py), [workflow](../.github/workflows/case-retrieval.yml) | [Run 50895484912](https://github.com/HuLaxx/GraphGuard/actions/runs/50895484912) against a real `qdrant/qdrant:v1.12.5` container: 693 points, HNSW built, ANN-vs-exact overlap@10 1.000 (learned) / 0.998 (baseline), query p50/p95/p99 1.93/2.14/2.49 ms | verified (synthetic) |
| Embeddings and retrieval evaluation (recall@k, MRR, nDCG) | [embedding.py](../ml/retrieval/embedding.py), [evaluate.py](../ml/retrieval/evaluate.py), [CASE_RETRIEVAL.md](CASE_RETRIEVAL.md) | Same run, 261 point-in-time queries on 62 held-out rings: a learned ring metric reaches recall@10 **0.895** vs 0.621 for an unweighted baseline, with MRR 0.920 and nDCG@10 0.859 | verified (synthetic) |
| Retrieval quality gate in CI | [retrieval_policy.json](../ml/retrieval/retrieval_policy.json), [check_gate](../ml/retrieval/evaluate.py) | Same run: the gate passed. Tests prove it rejects a random-projection embedder, PIT leakage, low ANN overlap, no lift over the baseline, and non-idempotent ingest | verified |
| Point-in-time (leakage-safe) retrieval | [store.py `build_filter`](../ml/retrieval/store.py) | Same run: 0 PIT violations over Qdrant and over HTTP. Without the filter, 50.3% of the top-10 would be future cases | verified (synthetic) |
| Idempotent ingestion (vector store) | [store.py `point_id`](../ml/retrieval/store.py) | Same run: re-upserting 693 cases leaves 693 points (UUIDv5 ids) | verified |
| Train/serve skew guard | [service.py](../ml/retrieval/service.py), [embedding.py](../ml/retrieval/embedding.py) | Same run: the service refuses to start with the baseline embedder against the learned collection (`embedder mismatch`). A hash-pinned embedder load is tested in pytest | verified |
| API security (auth, strict validation) | [service.py](../ml/retrieval/service.py), [tests](../tests/unit/test_case_retrieval.py) | Same run, 32 pytest passed: 401 on a missing or wrong key; 422 on extra, missing, string, bool, NaN/Inf, out-of-range and malformed inputs, with no value echoed; 503 without internals when the store fails | verified |
| API latency (p50/p95/p99) | [http_check.py](../ml/retrieval/http_check.py) | Same run, real uvicorn with 1 worker: p95 **6.65 ms** at concurrency 1 and **34.91 ms** at concurrency 8, 0 errors in 2,088 requests, 261/261 results identical to a direct Qdrant search | verified (synthetic, shared runner, not an SLA) |
| Observability (Prometheus) | [service.py](../ml/retrieval/service.py) | Same run: request-outcome, latency and top-score series, asserted in tests and scraped from the live process | verified |
| MLflow model registry and CI evaluation gate | [release_gate.py](../ml/registry/release_gate.py), [policy](../ml/registry/release_policy.json) | Job "MLflow model registry and release gate" on `main` (#17): the clean candidate is promoted, and a sabotaged model is rejected without moving `@champion` | verified |
| Serving the registry `@champion` model | PR #24 | See PR #24 | verified on PR #24 (not yet on `main`) |
| Kafka + Avro + Schema Registry → Neo4j | [graph builder](../data-eng/consumers/graph_builder.py), [integration tests](../tests/integration/test_ingest_kafka_neo4j.py) | Job "Real Kafka / Neo4j ingestion integration" on `main` | verified |
| Point-in-time features (leakage-safe) | [point_in_time_features.py](../data-eng/consumers/point_in_time_features.py), [pit_baselines.py](../ml/training/pit_baselines.py) | Job "Synthetic point-in-time ML baselines" on `main` | verified |
| Calibration and drift (PSI) monitoring | [synthetic_calibration_drift.py](../ml/monitoring/synthetic_calibration_drift.py) | [Run 45093440305](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440305), offline report | verified (offline report, not live monitoring) |
| Explainability (native SHAP) and its latency | [verified_shap.py](../ml/explainability/verified_shap.py), [benchmark_local.py](../ml/review/benchmark_local.py) | Job "Reproducible signed local case and SHAP p50/p95" on `main` | verified |
| End-to-end browser acceptance | [browser_acceptance.py](../ml/review/browser_acceptance.py) | Jobs "Real signed Chromium analyst case review" and "Same Kafka event through signed real Chromium" on `main` | verified |
| RAG project guide (cited answers) | [project-guide](../frontend/project-guide) | Job "Unit tests, index freshness and retrieval eval" on `main` (#22) | verified |
| Terraform (AWS S3/Glue/Athena research root) | [terraform/research](../infrastructure/terraform/research) | [Run 45093440263](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440263): fmt/init/validate offline only | verified (validate only, no apply) |
| Kubernetes and Helm (kind in CI) | PR #21 | See PR #21 | verified on PR #21 (not yet on `main`) |
| Dependency security (npm advisory gate) | [ci.yml `npm-audit-inventory`](../.github/workflows/ci.yml), [package-lock.json](../frontend/package-lock.json) | Red on `main`. Green on this PR head, and on #21/#23/#24, with the same lockfile lines | verified on PR heads (not yet on `main`) |
| Live drift monitoring on served scores | none | none | planned |
| AWS services via LocalStack (S3/Kinesis/Lambda) | none | none | planned |
| Spark Structured Streaming / Flink (watermarks, late data) | [data-eng/flink](../data-eng/flink) (not exercised in CI) | none | implemented (unverified) |
| dbt / Snowflake and data quality tests | none | none | planned |
