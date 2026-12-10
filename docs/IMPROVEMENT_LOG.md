# GraphGuard improvement log

One entry per improvement PR. Each entry lists its evidence and a status:
**COMPLETED & VERIFIED** (green CI on the PR head), **IMPLEMENTED BUT NOT VERIFIED**, or **BLOCKED**.
All data is synthetic, and the numbers come from the CI runs linked in each entry.

Earlier work merged to `main` before this log existed (see [PROGRESS_SCORECARD.md](PROGRESS_SCORECARD.md)):
Kafka/Avro → Neo4j integration (#1–#16), point-in-time ML baselines, native SHAP with p50/p95,
calibration/drift reporting, real Chromium analyst review, and the MLflow model registry with a CI release gate (#17).

---

## 2026-12-10: Legacy scoring API: GAT placeholder removed, fail-closed serving, rate-limiter fixes, CI load test ([PR #23](https://github.com/HuLaxx/GraphGuard/pull/23))

**Status: COMPLETED & VERIFIED** on PR head `2da8f77` ([workflow run 48644053555](https://github.com/HuLaxx/GraphGuard/actions/runs/48644053555)): all 7 steps of the new workflow green.
It was re-verified on head `baa6af5` after the p95 gate change ([run 48644508469](https://github.com/HuLaxx/GraphGuard/actions/runs/48644508469)), again with all 7 steps green. The first run, on `178dc9d`, failed 2 rate-limiter tests; that exposed a real bug, which is fixed below.

This is backlog item 4 (replace or feature-flag the stubbed GAT path and remove dead code). It covers the legacy
`ml/serving/api.py` on `main`, which had no CI coverage before this PR. It is independent of the open
[PR #21](https://github.com/HuLaxx/GraphGuard/pull/21) and does not build on it.

### What changed

- **GAT placeholder removed.** `ml/serving/api.py` had a `gat_score = None` branch that would have blended
  0.6 × XGBoost + 0.4 × GAT as `ensemble_v2`, but no GAT model was ever loaded. That branch is gone.
  `GRAPHGUARD_ENABLE_GAT=true` now makes start-up fail with an explicit error, because no trained and
  benchmarked GAT artifact or per-transaction subgraph builder exists. `ml/training/gat_model.py` is labelled
  experimental training code.
- **No fabricated scores.** With no model loaded, `POST /score` used to return a default `0.5` with a
  decision. It now returns **503**.
- **Model pin.** Optional `XGB_MODEL_SHA256`: a mismatch, or a pin with no file, refuses to start.
  `model_version` is now `xgboost-<sha12>` of the artifact actually loaded.
- **Auth.** The API key is compared in constant time (`hmac.compare_digest`), and a server with no key configured
  returns 503 rather than 500.
- **Cache correctness.** Redis score-cache keys include the model version, so a model swap cannot serve stale scores.
- **Training/serving skew fix.** Without Feast, the feature cache zero-fills every feature. That zero
  `hour_of_day`/`day_of_week` silently overrode the request timestamp. Request-derived features
  (`amount_zscore`, `amount_vs_merchant_avg`, hour, weekday) are now always computed from the request when
  their inputs exist.
- **Honest explanations.** Rule-based explanations carry `method: "heuristic-rules"` and are no longer called SHAP.
- **Rate limiter** (`ml/serving/rate_limiter.py`):
  - Bucket ids are SHA-256 hashes. Before, the raw first 16 characters of the API key became the Redis key and appeared in logs.
  - Made-up keys share the caller's IP bucket, so rotating keys buys no quota.
  - `X-Forwarded-For` is honoured only behind a trusted proxy (`RATE_LIMIT_TRUST_FORWARDED_FOR`).
  - 429 responses carry `Retry-After`.
  - **Bug found by the new tests:** a new client's first request was denied when `burst_size=1`. The
    `defaultdict` stamped the bucket *after* `now` was read, so elapsed time was negative. Fixed and
    regression-tested.
- **Load-test harness** (`ml/serving/http_load_test.py`): a closed-loop HTTP load test with rising concurrency.
  It reports nearest-rank p50/p95/p99, max, throughput and a status histogram. Errors are gated at every stage;
  p95 is gated up to a chosen concurrency.
- **Synthetic serving fixture** (`ml/training/legacy_api_synthetic_model.py`): a small XGBoost model trained on a
  known synthetic rule plus noise, so the serving path can run against a real artifact.
- **Dead code removed:**
  - `ml/serving/model_router.py`: an A/B router for `models:/fraud_ensemble/...`, which never existed. The
    real registry path is `ml/registry` (#17).
  - `ml/training/ensemble_model.py`: fixed weights, never trained or benchmarked.
  - `api_production.py`: a second API with hard-coded mock features that allowed open access when no key was set.
  - `test_api_client.py`: its client script.
- **CI** (`.github/workflows/legacy-scoring-api.yml`):
  1. pytest with coverage. This includes the previously unrun `tests/integration/test_api.py` (its GraphQL
     tests excluded) and its fixture now trains the synthetic artifact.
  2. A real uvicorn server with the pinned artifact, plus HTTP functional checks.
  3. The load test.
  4. The server must refuse to start with the GAT flag or with a wrong pin.
  5. A rate-limit burst.

  Results are posted as one PR comment, which includes log tails on failure.

### Evidence (CI, synthetic data, GitHub-hosted `ubuntu-24.04` runner, Python 3.11)

Library versions: FastAPI 0.167.0, Starlette 1.10.0, uvicorn 0.56.0, XGBoost 3.2.0, pydantic 2.14.4.

| Check (run 48644053555, head `2da8f77`) | Result |
| --- | --- |
| pytest (legacy API, rate limiter, load harness, legacy integration test) | **55 passed**, 0 failed, 0 skipped |
| Line coverage of the changed modules | **82.9%** overall: `api.py` 85%, `rate_limiter.py` 88%, `http_load_test.py` 72%, `legacy_api_synthetic_model.py` 88% |
| HTTP functional checks on a live server | **11/11 passed**: pinned `model_version`, 401 ×2, 422 ×2, determinism, Prometheus histogram |
| Start with `GRAPHGUARD_ENABLE_GAT=true` | refused: uvicorn exit 3, `GAT scoring is not supported`; never served |
| Start with a wrong `XGB_MODEL_SHA256` | refused: uvicorn exit 3, `SHA-256 mismatch`; never served |
| Rate limit burst (600/min, burst 50, concurrency 8, 400 requests, one key) | **53 × 200, 347 × 429, 0 × 5xx** in 0.41 s. The 2xx count is within the token-bucket bound of 50 + 10/s × duration |
| Synthetic serving artifact | 6,000 rows, sha256 `6837725ec5ed…`; holdout PR-AUC 0.54 on its own synthetic rule. This is a wiring check, **not** model quality |

**Load test:** `POST /score` on one uvicorn worker, closed loop, synthetic payloads, with Redis and Feast absent so
features are zero-filled. These numbers are not a production SLA.

| concurrency | requests | errors | p50 ms | p95 ms | p99 ms | max ms | req/s |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 300 | 0 | 2.23 | 4.30 | 4.89 | 5.64 | 401.5 |
| 4 | 600 | 0 | 8.51 | 11.88 | 14.74 | 17.45 | 456.8 |
| 16 | 1,200 | 0 | 32.87 | 111.10 | 191.88 | 406.57 | 362.9 |
| 32 | 1,200 | 0 | 89.10 | 238.48 | 330.80 | 393.22 | 283.3 |

A second run on head `baa6af5` landed on a slower shared runner ([48644508469](https://github.com/HuLaxx/GraphGuard/actions/runs/48644508469)), with 0 errors at every stage:

- Concurrency 1: p50 3.6 / p95 6.0 / p99 7.1 ms.
- Concurrency 4: p50 13.7 / p95 20.3 / p99 26.3 ms, at 279 req/s.
- Concurrency 32: p95 385 ms.
- Rate-limit burst: 57 × 200, 343 × 429 and 0 × 5xx in 0.76 s, against a bound of 59.6.

Across the two runs, p95 at concurrency 4 was 11.9–20.3 ms and peak throughput was 279–457 req/s.

**What the numbers show:**

- One worker saturates at about **450 req/s** at concurrency 4.
- Past that point, latency is queueing: p95 grows roughly linearly with concurrency, and throughput *falls*
  because the event loop runs XGBoost inference inline.
- So the p95 gate (≤ 50 ms) applies only up to concurrency 4. A 250 ms gate at concurrency 32 would have failed the second run on runner noise alone. The saturated stages are reported but gated only
  on errors, of which there were none.
- Scaling out (more workers or replicas, as the #21 Helm chart does) or moving inference to a thread pool is the
  fix, and the next measurement to make.

### Not done / caveats

- `npm full / production advisory inventory` was red on `main` ([run 47844601009](https://github.com/HuLaxx/GraphGuard/actions/runs/47844601009)) and on this PR.
  The cause was a critical advisory in the transitive dev dependency `cross-spawn` 7.0.6, plus a low one in `minimatch` 11.0.9.
  This PR ports the same 6 lockfile lines as #21 (`a60f1c1`), so the two PRs merge cleanly in either order.
  With that change, head `fda20ef` is green on **all 15 checks**.
- The legacy API still uses its own feature namespace and does not load the `pit-v1` model or produce real SHAP;
  the hash-pinned pit-v1 path remains the verified research scorer.
- Not measured: Redis-backed rate limiting across several replicas, and Feast-backed feature latency.
- No GAT is trained or benchmarked. The flag only makes the unsupported state explicit.

### Next backlog item

Serve `models:/graphguard-fraud-xgboost-synthetic@champion` from the registry in the scoring service (item 3).
That item needs the #21 service on `main` first. After #21 merges, the next run should also add per-key rate
limiting to that service and reuse `http_load_test.py` against it on kind.
