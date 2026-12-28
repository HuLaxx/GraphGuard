# GraphGuard improvement log

There is one entry per improvement PR. Each entry lists its evidence and a status:
**COMPLETED & VERIFIED** (green CI on the PR head), **IMPLEMENTED BUT NOT VERIFIED**, or **BLOCKED**.
All data is synthetic, and the numbers come from the CI runs linked in each entry.

This log did not exist when the earlier work merged to `main` (see [PROGRESS_SCORECARD.md](PROGRESS_SCORECARD.md)). That work covers:

- Kafka/Avro → Neo4j integration (#1–#16);
- point-in-time ML baselines;
- native SHAP with p50/p95;
- calibration and drift reporting;
- real Chromium analyst review;
- the MLflow model registry with a CI release gate (#17).

The open PRs #21 (Kubernetes/Helm on kind), #23 (legacy API hardening), #24 (serving the registry champion),
#25 (analyst UI states and accessibility), #27 (similar-case retrieval on Qdrant) and #28 (live drift monitoring)
each add their own entry to this file. Whichever PR merges later needs a doc-only conflict resolution that keeps
every entry.

---

## 2026-12-28: Delayed-label performance monitoring: precision and recall from verdicts and chargebacks ([PR #29](https://github.com/HuLaxx/GraphGuard/pull/29))

**Status: COMPLETED & VERIFIED.** On PR head `a30bb05`, the job "Performance gate (delayed labels), alert rules,
real HTTP check" passed every step in [run 52385180645](https://github.com/HuLaxx/GraphGuard/actions/runs/52385180645).
All other CI jobs were green on the same head, including `npm full / production advisory inventory`, which is red on
`main`. Details: [MODEL_PERFORMANCE_MONITORING.md](MODEL_PERFORMANCE_MONITORING.md).

### Why

The model registry gate (#17) checks a model once, before release. Drift monitoring (#28) watches inputs and scores,
and its own gate shows that label-only concept drift is invisible to it. Nothing on `main` measured whether the
champion is still *right* once labels arrive, and labels arrive late and partially. Analysts see only flagged
transactions; missed fraud shows up only as a chargeback weeks later.

### What changed

- New package `ml/performance/`:
  - **`store.py`**: a SQLite join of served scores and delayed labels.
    - Labels are append-only with their business time, so a report for any past time is exactly replayable
      (point in time), and ingest order does not matter.
    - It is idempotent on redelivery; conflicting rewrites are counted, and the first write wins.
    - A chargeback overrides an analyst verdict.
  - **`monitor.py`**: precision is read on a 14-day window 3 days late; recall on a 21-day window 45 days late.
    - Each metric uses one-sided Wilson bounds against a reference: critical at 99.5%, warning at 95%, margin 0.05.
    - A metric is INSUFFICIENT when it has fewer than 20 labelled cases, or when fewer than 80% of flagged cases
      have a verdict.
    - It reports analyst-feed staleness.
    - The policy and the reference are hash-checked.
  - **`simulate.py` and `pipeline.py`**:
    - the exact registry champion recipe scores 3,000-event streams on 10 seeds;
    - four label-only scenarios plus `stable` change the ground truth, while features and scores stay identical;
    - the label process is paired across scenarios;
    - the reference is calibrated on 5 seeds, and the **whole gate must pass on those seeds first**;
    - the 5 held-out seeds only confirm.
  - **`service.py`**: FastAPI with API-key auth, strict validation with no value echo, body and batch limits,
    future-timestamp rejection, a reference SHA-256 pin, and `/metrics` evaluated at scrape time.
  - **`http_check.py`**: a real uvicorn replay that checks the contract, idempotency, parity with the in-process
    evaluator and agreement of `/metrics`, and measures p50/p95/p99.
- `infrastructure/prometheus/rules/graphguard-performance.rules.yml`: 7 alert rules, with `promtool` tests that check
  both the quiet and the firing side, and [`scripts/check_performance_rule_mutants.sh`](../scripts/check_performance_rule_mutants.sh)
  (3 mutants).
- `.github/workflows/performance-monitoring.yml`: posts the results to the PR, with log tails on failure.
- `frontend/package-lock.json`: the same 6-line transitive advisory fix carried by #21, #23, #24, #27 and #28.

### Evidence (run 52385180645, synthetic data, shared GitHub runner, not an SLA)

| Check | Result |
| --- | --- |
| pytest `tests/unit/test_performance_monitoring.py` | **29 passed**, **97%** line coverage of `ml.performance` (the HTTP harness is excluded; it runs in its own step) |
| `promtool check` / `test rules` | 7 rules, SUCCESS. **3/3 mutants killed**: recall-critical firing on a warning status, a stale rule without its threshold, precision-critical without `for:` |
| Reference (calibration seeds 7101–7105, stable) | precision **0.570**, recall **0.784**. On those seeds: 0 critical, 4/927 warning, 0 stale. The full gate also passed there |
| Stable, held-out seeds 7201–7205 | **0 critical**, 1 warning in 919 measured metric-checkpoints (**0.11%**, limit 3%), the feed was never stale |
| benign_lookalike (true precision 0.589 → 0.215) | precision CRITICAL **5/5**, worst **15 days** after the change (bound 3 + 14 = 17), none before the change |
| camouflaged_fraud (true recall 0.804 → 0.489) | recall CRITICAL **5/5**, worst **65 days** (bound 45 + 21 = 66), none before the change |
| camouflaged_fraud_subtle (recall 0.804 → 0.652, not gated) | recall CRITICAL 4/5, worst 78 days: the power limit, reported not gated |
| label_outage (the analyst feed stops) | **0** false precision/recall alerts. Stale feed flagged at **72 h** on 5/5 seeds. Precision INSUFFICIENT after 4–6 days |
| Real HTTP, 1 uvicorn worker, SQLite file store | **21/21** contract checks: 401s, 422s without echo, NaN, oversize, duplicates on redelivery, report equals in-process evaluation, `/metrics` equals report. Replay at 61,449 events/s |
| Latency (300 requests each) | `POST /v1/scores` of 100 events: p50 3.05 / p95 **3.31** / p99 5.36 ms. `POST /v1/labels` of 100 labels: p95 **3.49** ms. `GET /v1/performance`: p50 4.70 / p95 **6.71** / p99 6.94 ms. `GET /metrics`: p95 2.24 ms |
| Startup pin | a wrong reference SHA-256 refuses to start (exit 1) |

Two changes were made during development and are kept visible:

1. **The first gate run failed.** Recall maturity was 30 days, while chargebacks were assumed to take up to 45 days.
   The recall collapse was caught 5/5, but 57 days after the change, against a 51-day bound. The root cause: windows
   were read before their labels could arrive.
   - Maturity became 45 days.
   - `load_policy` now refuses a maturity shorter than the label delay, and a unit test covers this.
   - `build` checks detection power on the calibration seeds before the held-out seeds are touched.
2. **A toy test stream produced 1 false critical in 920 checkpoints.** The test now asserts that `build` refuses to
   write a reference in that case.

The worst recall delay in CI (65 days) is 1 day inside its design bound. The champion bytes differ between CI and a
local Python 3.13 run (`87e40983` versus `4ee00506`), because library versions differ. That is why the reference is
rebuilt in CI rather than committed. The gate passed in both environments.

### Limits

- The data, label delays, coverage rates and scenarios are synthetic assumptions. The thresholds are not production
  alerting guarantees.
- Recall treats approved transactions without a chargeback as legitimate, so its absolute value is optimistic. The
  reference shares that bias, so the comparison is consistent.
- Recall alerts arrive at least 45 days after a change. That is the latency of chargeback-based recall. Precision
  and the label-feed health checks are the fast signals.
- The rules are not yet referenced from `infrastructure/prometheus/prometheus.yml`, because #28 edits that file.
  There is no container image, and no serving path on `main` emits score events yet.

### Engineering score (100-point rubric, verified evidence on `main` only)

Before this PR: **65/100**, the `main` baseline recorded in #27 and #28. With this PR merged: **71/100** (+6).
The open PRs #21, #23–#25, #27 and #28 are not counted here.

| Category | Before | After | Reason |
| --- | --- | --- | --- |
| Core functionality (20) | 14 | 15 | a running performance monitor with an API, a persistent store and alerts |
| Architecture and code quality (15) | 9 | 9 | clean module, but the legacy code paths are unchanged |
| Data/ML engineering maturity (15) | 11 | 13 | a point-in-time label join, matured windows, Wilson-bound decisions, and a calibration/held-out protocol with an asserted power limit |
| Tests and CI (15) | 11 | 12 | a gate on held-out seeds, promtool rule tests with mutation checks, a real HTTP check, 97% coverage |
| Security and reliability (10) | 5 | 6 | auth, no-echo validation, a reference pin, a coverage guard against biased metrics, and the npm advisory fix |
| Deployment and reproducibility (10) | 5 | 5 | reproducible in CI from seeds; no image or deployment |
| UX and frontend (10) | 6 | 6 | unchanged |
| Documentation and evidence (5) | 4 | 5 | runbook, and a skills evidence table on `main` |

### Next backlog item

First, merge the green open PRs (#21, #23, #24, #25, #27, #28, then this one), resolving the doc-only conflicts in
this log, in SKILLS_EVIDENCE.md and in the READMEs, and adding the `rule_files` and scrape job to `prometheus.yml`.

The next new work is to make the `@champion` scoring service (#24) emit score events to both monitors (drift and
performance), through a Kafka topic with an idempotent consumer. One replayed stream would then drive feature drift,
score drift and delayed-label performance end to end, from a single source.
