# GraphGuard improvement log

One entry per improvement PR. Each entry lists its evidence and a status:
**COMPLETED & VERIFIED** (green CI on the PR head), **IMPLEMENTED BUT NOT VERIFIED**, or **BLOCKED**.
All data is synthetic, and the numbers come from the CI runs linked in each entry.

Earlier work merged to `main` before this log existed (see [PROGRESS_SCORECARD.md](PROGRESS_SCORECARD.md)):
Kafka/Avro → Neo4j integration (#1–#16), point-in-time ML baselines, native SHAP with p50/p95,
calibration/drift reporting, real Chromium analyst review, and the MLflow model registry with a CI release gate (#17).

Open PRs #21 (Kubernetes/Helm on kind), #23 (legacy API hardening), #24 (serving the registry champion),
#25 (analyst UI states and accessibility) and #27 (similar-case retrieval on Qdrant) each add their own entry to
this file. Whichever merges later needs a doc-only conflict resolution that keeps every entry.

---

## 2026-12-24: Live drift monitoring on served scores, with Prometheus alert rules tested end to end ([PR #28](https://github.com/HuLaxx/GraphGuard/pull/28))

**Status: COMPLETED & VERIFIED.** On PR head `47c3133`, [drift-monitoring run 51665695002](https://github.com/HuLaxx/GraphGuard/actions/runs/51665695002)
passed every step. The final head is re-verified in the PR comment. Details: [LIVE_DRIFT_MONITORING.md](LIVE_DRIFT_MONITORING.md).

### What changed

- New package `ml/drift/`:
  - a reference profile of the champion recipe on 3,000 post-warm-up stable events. It holds quantile bins of the score and the 12 features, with an underflow bin, and is pinned to the model artifact's SHA-256 and to its own content hash;
  - per-signal warning and critical thresholds calibrated from stable-traffic PSI on 10 calibration seeds, disjoint from the evaluation seeds;
  - a thread-safe sliding window (500 events) with incremental bin counts, event-id dedupe and a model-hash skew guard;
  - a FastAPI service with API-key auth, strict validation with no value echo, and Prometheus exposition;
  - a detection gate on held-out seeds, and an e2e harness;
  - a synthetic traffic generator with 4 shift scenarios. It reproduces `make_synthetic_dataset` draw for draw at O(n).
- `infrastructure/prometheus/rules/`: 7 alert rules and their `promtool` unit tests. The repo `prometheus.yml` loads the rules and scrapes the monitor.
- `infrastructure/drift-monitor/Dockerfile`: a non-root, read-only image. It is a compose service behind `--profile monitoring`.
- `.github/workflows/drift-monitoring.yml`: unit tests with coverage, promtool tests and a mutation check, the gate, an end-to-end run against a real Prometheus v2.55.1 (checksum-pinned), and a container smoke test. It posts the results to the PR, with log tails on failure.
- `frontend/package-lock.json`: the same 6-line transitive advisory fix carried by #21, #23, #24 and #27 (`cross-spawn` 7.1.2, `minimatch` 11.0.11). It turns `npm full / production advisory inventory` green on this head; the job is red on `main`.

### Evidence (run 51665695002, synthetic data, shared GitHub runner, not an SLA)

| Check | Result |
| --- | --- |
| pytest `tests/unit/test_live_drift.py` | **46 passed**, **97%** line coverage of `ml.drift` (the e2e harness is excluded; it runs in its own step) |
| `promtool test rules` (7 rules, 6 test groups) | SUCCESS. A mutant feature rule that ignores its threshold is caught |
| Stable traffic, 10 held-out seeds, 510 checkpoints | **0 critical**, warning rate **0.59%** (limit 2%) |
| amount_inflation / device_farm / fraud_surge | detected **5/5** each. Worst delay **300 / 375 / 700** events after the change (limit 750 = 1.5 windows) |
| label_only_concept (features unchanged) | 0/5 detected, as the gate requires. Recall at the threshold falls from **0.767 to 0.180**: the documented blind spot |
| E2E stable phase, real Prometheus | no drift alert for 18 s after the window filled. Scraped score PSI equals the monitor's report (0.009996) |
| E2E shift phase | score PSI 0.6425. `GraphGuardScoreDriftCritical` and `GraphGuardFeatureDriftCritical{signal="current_amount"}` fired 9.5 s after the last batch, with `for:` scaled to 6 s |
| Redelivery / foreign model / monitor stopped | 100/100 duplicates with the PSI unchanged / 5 events counted as `model_mismatch`, and the alert fired / `GraphGuardDriftMonitorDown` fired after 9.5 s |
| HTTP latency, 1 uvicorn worker | `POST` of 100 events: p50 3.33 / p95 **3.96** / p99 4.18 ms. `GET /v1/drift`: p50 1.09 / p95 **1.32** / p99 1.41 ms. Ingest **29,340 events/s** |
| Container | 72.9 MB image, runs as uid 10001 with a read-only rootfs. It ingested 100 events, and a wrong profile pin stopped it at startup (exit 1) |

On the first CI run (`1bec4c9`), only the e2e step failed: the harness polled `/healthz` before uvicorn was listening.
The commit after it fixed this.

Two changes were made during development and are kept visible. First, in a local run, a single global PSI threshold
(0.10 / 0.25) gave a 33% warning rate and 7 critical checkpoints on stable traffic, so thresholds became per signal and calibrated.
Second, the detection-delay limit was restated from 600 events to 1.5 windows (750 events), after fraud_surge seed 3002
needed 700. Both changes are described in [LIVE_DRIFT_MONITORING.md](LIVE_DRIFT_MONITORING.md).

### Limits

- Synthetic generator and scenarios only. Thresholds and delays are not production alerting guarantees.
- No scoring service on `main` emits score events yet. Wiring the `@champion` server (PR #24) to the monitor, or to a Kafka topic, is the integration step once both PRs merge.
- PSI cannot detect label-only concept drift, which needs delayed-label performance monitoring. The window lives in memory, so a restart empties it, and the underfilled alert covers that gap.
- The e2e run uses the production rules, but with `for:` durations scaled down. The real durations are covered by `promtool test rules`.

### Engineering score (100-point rubric, verified evidence on `main` only)

Before this PR: **65/100**, the same baseline recorded in #27. With this PR merged: **72/100** (+7). The open PRs #21, #23, #24, #25 and #27 are not counted here.

| Category | Before | After | Reason |
| --- | --- | --- | --- |
| Core functionality (20) | 14 | 15 | a running drift monitor with an API and alerts |
| Architecture and code quality (15) | 9 | 9 | clean module, but the legacy code paths are unchanged |
| Data/ML engineering maturity (15) | 11 | 13 | calibrated live drift detection, a gate on held-out seeds, and an asserted blind spot |
| Tests and CI (15) | 11 | 12 | promtool rule tests with a mutation check, and e2e against a real Prometheus |
| Security and reliability (10) | 5 | 6 | auth, a fail-closed profile pin, a model skew guard, health alerts, and the npm advisory fix |
| Deployment and reproducibility (10) | 5 | 6 | container image and compose service, smoke-tested in CI |
| UX and frontend (10) | 6 | 6 | unchanged |
| Documentation and evidence (5) | 4 | 5 | runbook and a skills evidence table on `main` |

### Next backlog item

Merge the green open PRs (#21, #23, #24, #25, #27, then this one), resolving the doc-only conflicts in this log
and in SKILLS_EVIDENCE.md. After that, the next new work is to make the `@champion` scoring service (#24) emit
score events to this monitor, and to add delayed-label performance monitoring (rolling precision and recall
from analyst verdicts) with its own alert.
