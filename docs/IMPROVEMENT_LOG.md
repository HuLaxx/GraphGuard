# GraphGuard improvement log

One entry per improvement PR. Each entry lists its evidence and a status:
**COMPLETED & VERIFIED** (green CI on the PR head), **IMPLEMENTED BUT NOT VERIFIED**, or **BLOCKED**.
All data is synthetic, and the numbers come from the CI runs linked in each entry.

Earlier work merged to `main` before this log existed (see [PROGRESS_SCORECARD.md](PROGRESS_SCORECARD.md)):
Kafka/Avro → Neo4j integration (#1–#16), point-in-time ML baselines, native SHAP with p50/p95,
calibration/drift reporting, real Chromium analyst review, and the MLflow model registry with a CI release gate (#17).
Open PRs #21 (Kubernetes/Helm on kind) and #23 (legacy API hardening) add their own entries to this file.
Whichever merges later needs a doc-only conflict resolution that keeps every entry.

---

## 2026-12-14: Serve the MLflow registry champion ([PR #24](https://github.com/HuLaxx/GraphGuard/pull/24))

**Status: COMPLETED & VERIFIED.** On PR head `50910fc`, [champion-serving run 49388990052](https://github.com/HuLaxx/GraphGuard/actions/runs/49388990052) passed every step. The final head is re-verified in the PR comment.

### What changed

- `ml/registry/champion.py` resolves `models:/graphguard-fraud-xgboost-synthetic@champion` and loads the
  version only if all of these hold:
  - the version is tagged `gate=passed`,
  - its run is tagged `scope=synthetic-only` and built with the current `FEATURE_VERSION`,
  - the downloaded artifact tree hashes to the `artifact_sha256` tag written at registration,
  - the MLflow signature equals the 12 `FEATURE_COLUMNS`, in order.

  The model is loaded from the exact bytes that were hashed.
- `ml/registry/release_gate.py` now logs a named-column signature and tags every registered version with its
  artifact SHA-256. The existing gate tests and the "MLflow model registry and release gate" CI job are unchanged and still green.
- `ml/serving/champion_service.py` is a FastAPI service that serves the champion.
  - `X-API-Key` and a separate `X-Admin-Key`, both compared in constant time. Keys must be at least 16 characters and different from each other.
  - A strict schema: finite, non-negative JSON numbers only, no extra fields. Bodies over 256 KiB get a 413.
  - Batch scoring of up to 256 rows.
  - Prometheus metrics, including `model_info{version}` and reloads by outcome.
  - `POST /admin/reload` re-resolves the alias and swaps atomically. If the new version fails verification, it answers 409 and **keeps serving** the current one.
  - The process refuses to start on a missing, gate-rejected or tampered champion.
- `ml/serving/champion_e2e.py` is a black-box HTTP check: parity, nearest-rank p50/p95/p99 at concurrency 1/4/16,
  and the registry lifecycle under live traffic.
- `.github/workflows/champion-serving.yml` runs the following against a real uvicorn process and posts the results to the PR, with log tails on failure:
  pytest with coverage, the release gate, the service, the e2e check, and a tampered-artifact start that must fail.
- `frontend/package-lock.json`: the same 6-line transitive bump as #21 and #23 (`cross-spawn` 7.1.2, `minimatch` 11.0.11).
  It fixes the `npm full / production advisory inventory` check, which is red on `main`. The lines are identical, so the three PRs merge cleanly in any order.
- Docs: [CHAMPION_SERVING.md](CHAMPION_SERVING.md), README, `ml/README.md`, this log and [SKILLS_EVIDENCE.md](SKILLS_EVIDENCE.md).

### Evidence (run 49388990052, synthetic data, shared GitHub runner, 1 uvicorn worker, not an SLA)

| Check | Result |
| --- | --- |
| pytest (`test_champion_serving.py` + `test_release_gate.py`) | **36 passed** |
| Coverage, `ml.registry` + `champion_service` | **88%** |
| Parity: HTTP batch vs `mlflow.xgboost.load_model` of the registered version | 144 test rows, max abs diff **0.0** |
| Latency at concurrency 1 (500 req) | p50 1.48 / p95 **1.67** / p99 1.75 ms, 0 errors, 660 req/s |
| Latency at concurrency 4 (1,000 req) | p50 5.80 / p95 **7.53** / p99 8.25 ms, 0 errors, 689 req/s |
| Latency at concurrency 16 (1,600 req) | p50 21.34 / p95 **26.68** / p99 32.01 ms, 0 errors, 713 req/s |
| Sabotaged candidate v2 rejected by the gate, then reload | `unchanged`, still v1 |
| Clean candidate v3 promoted, then reload | `swapped` 1 → 3, no restart |
| Alias forced onto gate-rejected v2, then reload | **409**, still serving v3 |
| Live traffic during the lifecycle | **6,145 requests, 0 failed**, 0 served by v1 after the swap |
| One byte appended to the champion's `model.xgb` | the process refuses to start: `Artifact SHA-256 mismatch for version 3` |
| Rollback (pytest) | alias moved back to v1, then reload swaps 3 → 1 |

A local sandbox run (Python 3.13) gave the same pass/fail results. Its p95 was 2.49 / 10.25 / 25.13 ms at concurrency 1/4/16, with 11,581 lifecycle requests and 0 failed.

### Limits

Local SQLite registry and file artifacts, with no MLflow server or object store. One worker on loopback.
Reload is operator-triggered and does not poll the registry. The Helm chart in #21 deploys the separate
hash-pinned service, so wiring this loader into it is follow-up work. Synthetic data only, with no real-world accuracy claim.
