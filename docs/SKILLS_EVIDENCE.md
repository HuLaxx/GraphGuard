# GraphGuard skills evidence

This page maps each skill to the code that implements it and the CI evidence behind it. Everything here
is a personal portfolio project built on **synthetic data**. None of it describes employer systems.

Status values:
- **verified**: a green CI run on the linked code demonstrates it.
- **implemented**: the code exists but has no CI proof yet.
- **planned**: not built.

Updated: 2026-12-10 ([PR #23](https://github.com/HuLaxx/GraphGuard/pull/23): run 48644053555 on head `2da8f77`, re-run 48644508469 on head `baa6af5`).

| Skill | Where in the code | Evidence | Status |
| --- | --- | --- | --- |
| API load testing: p50/p95/p99 under rising concurrency | [http_load_test.py](../ml/serving/http_load_test.py), [workflow](../.github/workflows/legacy-scoring-api.yml) | [Run 48644053555](https://github.com/HuLaxx/GraphGuard/actions/runs/48644053555): legacy `POST /score` on 1 uvicorn worker, 0 errors at concurrency 1/4/16/32 (3,300 requests). At concurrency 4: p50 8.5 / p95 11.9 / p99 14.7 ms, 457 req/s. A re-run on a slower runner gave p95 20.3 ms at 279 req/s. The worker saturates beyond concurrency 4 (p95 238–385 ms at concurrency 32) | verified (synthetic, shared runner, not an SLA) |
| Rate limiting (token bucket, Redis sliding window) | [rate_limiter.py](../ml/serving/rate_limiter.py), [tests](../tests/unit/test_rate_limiter.py) | Same run: a burst of 400 requests gives 53 × 200, 347 × 429 and 0 × 5xx, inside the bucket bound. Unit tests cover hashed bucket ids, key rotation, untrusted `X-Forwarded-For`, `Retry-After` and Redis fail-open. The tests found and fixed a first-request denial bug | verified (in-memory live; Redis path unit-tested with a fake) |
| Fail-closed model serving (artifact pin, no fabricated scores) | [api.py](../ml/serving/api.py), [tests](../tests/unit/test_legacy_scoring_api.py) | Same run: a wrong `XGB_MODEL_SHA256` and `GRAPHGUARD_ENABLE_GAT=true` both stop uvicorn before it serves (exit 3); a missing model gives 503, not a default score | verified |
| API security (auth, validation) | [api.py](../ml/serving/api.py), [tests](../tests/unit/test_legacy_scoring_api.py) | Same run: 55 pytest passed and 11/11 live HTTP checks. These cover 401 on a missing or wrong key (constant-time compare), 503 with no key configured, and 422 on invalid or missing fields | verified |
| Observability (Prometheus) | [performance_monitoring.py](../ml/monitoring/performance_monitoring.py), [api.py `/metrics`](../ml/serving/api.py) | Same run: the prediction counter and latency histogram are asserted in unit tests and on the live server | verified |
| Test coverage reporting in CI | [workflow](../.github/workflows/legacy-scoring-api.yml) | Same run: 82.9% line coverage of the changed serving modules (`api.py` 85%, `rate_limiter.py` 88%) | verified |
| Kafka + Avro + Schema Registry → Neo4j | [graph builder](../data-eng/consumers/graph_builder.py), [integration tests](../tests/integration/test_ingest_kafka_neo4j.py) | [CI run 45239008187 (main)](https://github.com/HuLaxx/GraphGuard/actions/runs/45239008187), job "Real Kafka / Neo4j ingestion integration" | verified |
| Point-in-time features (leakage-safe) | [point_in_time_features.py](../data-eng/consumers/point_in_time_features.py), [pit_baselines.py](../ml/training/pit_baselines.py) | Same main run, job "Synthetic point-in-time ML baselines" | verified |
| MLflow model registry and CI evaluation gate | [release_gate.py](../ml/registry/release_gate.py), [policy](../ml/registry/release_policy.json) | Same main run, job "MLflow model registry and release gate": the clean candidate is promoted and a sabotaged model is rejected | verified |
| Calibration and drift (PSI) monitoring | [synthetic_calibration_drift.py](../ml/monitoring/synthetic_calibration_drift.py) | [Run 45093440305](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440305), offline report | verified (offline report, not live monitoring) |
| Explainability (native SHAP) and its latency | [verified_shap.py](../ml/explainability/verified_shap.py), [benchmark_local.py](../ml/review/benchmark_local.py) | Same main run, job "Reproducible signed local case and SHAP p50/p95" | verified |
| End-to-end browser acceptance | [browser_acceptance.py](../ml/review/browser_acceptance.py) | Same main run, jobs "Real signed Chromium analyst case review" and "Same Kafka event through signed real Chromium" | verified |
| Terraform (AWS S3/Glue/Athena research root) | [terraform/research](../infrastructure/terraform/research) | [Run 45093440263](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440263): fmt/init/validate offline only | verified (validate only, no apply) |
| Kubernetes and Helm (scoring service on kind) | [PR #21](https://github.com/HuLaxx/GraphGuard/pull/21) (not yet on `main`) | Green on the PR: [k8s run 47914361219](https://github.com/HuLaxx/GraphGuard/actions/runs/47914361219) | implemented (verified on its PR, awaiting merge) |
| Graph neural network (GAT) scoring | [gat_model.py](../ml/training/gat_model.py) (experimental) | Not served: the API refuses `GRAPHGUARD_ENABLE_GAT=true` (verified above). No training run or benchmark | planned |
| RAG with embeddings and retrieval evaluation (recall@k) | [ml/serving/rag](../ml/serving/rag) | Unit tests in `tests/unit/test_rag.py`; no recall@k evaluation on Qdrant yet | implemented |
| Serving the registry `@champion` model | none | none yet | planned |
| AWS services via LocalStack (S3/Kinesis/Lambda) | none | none yet | planned |
| Spark Structured Streaming / Flink (watermarks, late data) | [data-eng/flink](../data-eng/flink) (not exercised in CI) | none | implemented (unverified) |
| dbt / Snowflake and data quality tests | none | none | planned |
