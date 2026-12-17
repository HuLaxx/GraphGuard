# GraphGuard skills evidence

This page maps each skill to the code that implements it and the CI evidence behind it. Everything here
is a personal portfolio project built on **synthetic data**. None of it describes employer systems.

Status values:
- **verified**: a green CI run on the linked code demonstrates it.
- **implemented**: the code exists but has no CI proof yet.
- **planned**: not built.

Updated: 2026-12-17 ([PR #25](https://github.com/HuLaxx/GraphGuard/pull/25)). Open PRs #21, #23 and #24 add their own verified rows.
Merge them so that every row is kept.

| Skill | Where in the code | Evidence | Status |
| --- | --- | --- | --- |
| Failure handling across the stack (outage, stale data, recovery) | [store.py](../backend/graphql/store.py), [panel-state.ts](../frontend/src/lib/panel-state.ts), [analyst-states.spec.ts](../frontend/e2e/analyst-states.spec.ts) | [Run 50159762746](https://github.com/HuLaxx/GraphGuard/actions/runs/50159762746): a real Neo4j container is stopped under an open page. Old cases stay, marked as last known; a decision is reported as not saved; the page recovers without a reload, within its 10 s retry interval | verified |
| Graph data modelling and Cypher (Neo4j) | [store.py](../backend/graphql/store.py), [test_graphql_neo4j.py](../tests/integration/test_graphql_neo4j.py) | Same run, 7 tests on Neo4j 5.13: transactions written with the Kafka consumer's Cypher, shared-device ring found at two hops, metrics counted from the graph | verified |
| GraphQL API design (Strawberry, FastAPI) | [resolvers.py](../backend/graphql/resolvers.py), [schema.graphql](../backend/graphql/schema.graphql) | Same run, 26 contract tests, 92% coverage: stable error codes, nullable unmeasured values, bounded page size and hops, key-protected mutations. Frontend queries are validated against the generated schema | verified |
| Accessibility (WCAG 2.2 AA, automated part) | [analyst-a11y.spec.ts](../frontend/e2e/analyst-a11y.spec.ts), [panel-status.tsx](../frontend/src/components/ui/panel-status.tsx) | Same run: axe over 20 page states with 0 violations, plus keyboard, focus, title and reduced-motion tests. No screen-reader or user testing | verified (automated checks only) |
| End-to-end browser testing (Playwright) | [playwright.analyst.config.ts](../frontend/playwright.analyst.config.ts), [browser_acceptance.py](../ml/review/browser_acceptance.py) | Same run: 26 passed with retries off. Jobs "Real signed Chromium analyst case review" and "Same Kafka event through signed real Chromium" cover the signed desk | verified |
| React and TypeScript (Next.js, react-query, D3) | [demo page](../frontend/src/app/demo/page.tsx), [use-analyst-data.ts](../frontend/src/hooks/use-analyst-data.ts), [network-graph.tsx](../frontend/src/components/dashboard/network-graph.tsx) | Same run: 49 unit tests, type-check and production build | verified |
| MLflow model registry and CI evaluation gate | [release_gate.py](../ml/registry/release_gate.py), [policy](../ml/registry/release_policy.json) | Job "MLflow model registry and release gate" on `main` (#17): the clean candidate is promoted, and a sabotaged model is rejected without moving `@champion` | verified |
| Honest model reporting | [model-evidence.ts](../frontend/src/lib/model-evidence.ts), [MODEL_CARD.md](MODEL_CARD.md) | `/analytics` shows the card's synthetic holdout: PR-AUC 0.7650, false positive rate 9.375% against a 5% target. A test ties each value to the card | verified (synthetic) |
| Kafka + Avro + Schema Registry → Neo4j | [graph builder](../data-eng/consumers/graph_builder.py), [integration tests](../tests/integration/test_ingest_kafka_neo4j.py) | Job "Real Kafka / Neo4j ingestion integration" on `main` | verified |
| Point-in-time features (leakage-safe) | [point_in_time_features.py](../data-eng/consumers/point_in_time_features.py), [pit_baselines.py](../ml/training/pit_baselines.py) | Job "Synthetic point-in-time ML baselines" on `main` | verified |
| Calibration and drift (PSI) monitoring | [synthetic_calibration_drift.py](../ml/monitoring/synthetic_calibration_drift.py) | [Run 45093440305](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440305), offline report | verified (offline report, not live monitoring) |
| Explainability (native SHAP) and its latency | [verified_shap.py](../ml/explainability/verified_shap.py), [benchmark_local.py](../ml/review/benchmark_local.py) | Job "Reproducible signed local case and SHAP p50/p95" on `main` | verified |
| Dependency security (npm advisory gate) | [ci.yml `npm-audit-inventory`](../.github/workflows/ci.yml), [package-lock.json](../frontend/package-lock.json) | Green on this PR with the `cross-spawn` 7.1.2 and `minimatch` 11.0.11 fix shared with #21, #23 and #24; red on `main` without it | verified on this PR head |
| Terraform (AWS S3/Glue/Athena research root) | [terraform/research](../infrastructure/terraform/research) | [Run 45093440263](https://github.com/HuLaxx/GraphGuard/actions/runs/45093440263): fmt/init/validate offline only | verified (validate only, no apply) |
| Kubernetes and Helm (kind in CI) | PR #21 | See PR #21 | verified on PR #21 (not yet on `main`) |
| API rate limiting and load testing | PR #23 | See PR #23 | verified on PR #23 (not yet on `main`) |
| Serving the registry `@champion` model, API p95 | PR #24 | See PR #24 | verified on PR #24 (not yet on `main`) |
| RAG with embeddings and retrieval evaluation (recall@k) | [ml/serving/rag](../ml/serving/rag) | Unit tests in `tests/unit/test_rag.py`; no recall@k evaluation on Qdrant yet | implemented |
| Live drift monitoring on served scores | none | none | planned |
| AWS services via LocalStack (S3/Kinesis/Lambda) | none | none | planned |
| Spark Structured Streaming / Flink (watermarks, late data) | [data-eng/flink](../data-eng/flink) (not exercised in CI) | none | implemented (unverified) |
| dbt / Snowflake and data quality tests | none | none | planned |
