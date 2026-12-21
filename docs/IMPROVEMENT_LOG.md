# GraphGuard improvement log

One entry per improvement PR. Each entry lists its evidence and a status:
**COMPLETED & VERIFIED** (green CI on the PR head), **IMPLEMENTED BUT NOT VERIFIED**, or **BLOCKED**.
All data is synthetic, and the numbers come from the CI runs linked in each entry.

Earlier work merged to `main` before this log existed (see [PROGRESS_SCORECARD.md](PROGRESS_SCORECARD.md)):
Kafka/Avro → Neo4j integration (#1–#16), point-in-time ML baselines, native SHAP with p50/p95,
calibration/drift reporting, real Chromium analyst review, and the MLflow model registry with a CI release gate (#17).

Open PRs #21 (Kubernetes/Helm on kind), #23 (legacy API hardening), #24 (serving the registry champion) and
#25 (analyst UI states and accessibility) each add their own entry to this file. Whichever merges later needs a
doc-only conflict resolution that keeps every entry.

---

## 2026-12-21: Similar-case retrieval on Qdrant with a recall@k release gate ([PR #27](https://github.com/HuLaxx/GraphGuard/pull/27))

**Status: COMPLETED & VERIFIED.** On PR head `211060c`, [case-retrieval run 50895484912](https://github.com/HuLaxx/GraphGuard/actions/runs/50895484912)
passed every step. The final head is re-verified in the PR comment. Details: [CASE_RETRIEVAL.md](CASE_RETRIEVAL.md).

### What changed

- New package `ml/retrieval/`:
  - a deterministic synthetic case history (150 rings × 5 typologies + 400 singletons) with ring-disjoint train/eval splits and point-in-time queries;
  - a case embedder learned on training rings (shrinkage LDA), compared against an unweighted z-score cosine baseline. Both are persisted as canonical JSON with a SHA-256;
  - a Qdrant store: named cosine vector, HNSW, payload indexes on `closed_at_ms`/`typology`, a point-in-time range filter inside the search, and idempotent UUIDv5 upserts. A numpy exact index is kept for ANN-overlap measurement;
  - a release gate (`retrieval_policy.json`): recall@10, MRR, nDCG@10, ANN overlap, zero PIT violations, a minimum lift over the baseline, and idempotent ingest;
  - a FastAPI service `POST /v1/similar-cases` with API-key auth, strict validation with no value echo, Prometheus metrics, 503 on store failure, and a startup refusal on an embedder/collection mismatch;
  - a black-box HTTP checker for parity, the PIT contract and p50/p95/p99 latency.
- `.github/workflows/case-retrieval.yml` runs everything against a **real `qdrant/qdrant:v1.12.5` service container** and a real uvicorn process.
  It posts the results to the PR, with log tails on failure.
- `frontend/package-lock.json`: the same 6-line transitive bump carried by #21, #23 and #24 (`cross-spawn` 7.1.2, `minimatch` 11.0.11).
  It fixes `npm full / production advisory inventory`, which is red on `main`. The lines are identical, so these PRs merge cleanly in any order.
- Docs: [CASE_RETRIEVAL.md](CASE_RETRIEVAL.md), this log, [SKILLS_EVIDENCE.md](SKILLS_EVIDENCE.md), the README and `ml/README.md`.

### Evidence (run 50895484912, synthetic data, shared GitHub runner, not an SLA)

| Check | Result |
| --- | --- |
| pytest `tests/unit/test_case_retrieval.py` | **32 passed**, 79% line coverage of `ml/retrieval` |
| recall@10 on 261 PIT queries, 62 held-out rings | learned **0.895** vs baseline 0.621 (**+0.274**) |
| MRR / nDCG@10 (learned) | **0.920** / **0.859** |
| ANN (Qdrant HNSW) vs exact overlap@10 | 1.000 learned, 0.998 baseline |
| Point-in-time violations (Qdrant, and over HTTP) | **0** and **0** |
| Future share of top-10 if the PIT filter is removed | 50.3%: the leakage the filter prevents |
| Idempotent re-upsert | 693 → 693 points |
| Qdrant query latency (client → container) | p50 1.93 / p95 **2.14** / p99 2.49 ms |
| HTTP latency, concurrency 1 (1,044 req) | p50 5.36 / p95 **6.65** / p99 7.42 ms, 0 errors, 187 req/s |
| HTTP latency, concurrency 8 (1,044 req) | p50 26.47 / p95 **34.91** / p99 39.88 ms, 0 errors, 293 req/s |
| HTTP vs direct Qdrant parity | 261/261 identical |
| Baseline embedder started against the learned collection | refused: `embedder mismatch` |

The first CI run failed: Qdrant 1.12.5 rejects `full_scan_threshold` below 10 KB. That failure came from a real server, which
the in-process local mode cannot catch. It was fixed in the next commit.

### Limits

- The synthetic generator deliberately includes 6 features that carry no ring signal. The lift demonstrates the method under that design,
  not real-world performance.
- The retriever is not yet wired into the analyst desk or the scoring path. There is no narrative/text embedding and no LLM summary.

### Engineering score (100-point rubric, verified evidence on `main` only)

Before this PR: **65/100**. With this PR merged: **72/100** (+7).

| Category | Before | After | Reason |
| --- | --- | --- | --- |
| Core functionality (20) | 14 | 15 | similar-case retrieval API |
| Architecture and code quality (15) | 9 | 10 | typed, tested module with a skew guard |
| Data/ML engineering maturity (15) | 11 | 13 | learned embedding on disjoint rings, PIT-safe retrieval, recall@k gate |
| Tests and CI (15) | 11 | 12 | gated Qdrant workflow, npm audit green on this head |
| Security and reliability (10) | 5 | 6 | auth, strict validation, fail-closed start, npm advisory fix |
| Deployment and reproducibility (10) | 5 | 5 | pinned Qdrant container in CI only, no deployment |
| UX and frontend (10) | 6 | 6 | unchanged |
| Documentation and evidence (5) | 4 | 5 | skills evidence table on `main` |

The open PRs #21, #23, #24 and #25 are green but unmerged. They are not counted here.

### Next backlog item

Merge the green open PRs (#21, #23, #24, #25, then this one) and resolve the doc-only conflicts in this log and in SKILLS_EVIDENCE.md.
The next new work is live drift monitoring on served scores: PSI over the champion's score histogram, with an alert rule.
After that, wire the similar-case neighbours into the analyst case view.
