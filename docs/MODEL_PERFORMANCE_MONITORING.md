# Delayed-label model performance monitoring

Is the champion still **right**? This monitor answers that from the labels a fraud team actually receives,
when it receives them. It complements score/feature drift monitoring (PSI, PR #28), which cannot see a change
in *what fraud is* while the transactions themselves look the same.

> **Synthetic only.** The streams come from this repo's seeded generator, and the label delays and coverage
> rates are assumptions written in [`performance_policy.json`](../ml/performance/performance_policy.json).
> Nothing here describes a real issuer, fraud operation or employer system. Latency comes from a shared CI runner
> and is not an SLA.

## How labels arrive (the assumption the design is built on)

| Transaction | Label source | When | Coverage (assumed) |
| --- | --- | --- | --- |
| Flagged (held or declined) | Analyst verdict, fraud or legitimate | 1–48 h | 95% reviewed |
| Approved, actually fraud | Issuer chargeback (overrides an analyst verdict) | 2–45 days | 90% charged back |
| Approved, legitimate | Nothing | never | none |

Two consequences shape everything below:

- **Precision is fast.** Analyst verdicts on flags arrive within hours.
- **Recall is slow.** Missed fraud only becomes visible through chargebacks, weeks later. A flagged transaction is
  never charged back, so its analyst verdict is the only evidence that it was caught.

## What is measured

| Metric | Definition | Window | Read after (maturity) | Minimum labelled cases |
| --- | --- | --- | --- | --- |
| Precision | analyst-confirmed fraud / labelled flags | 14 days | 3 days | 20 |
| Recall | flagged confirmed fraud / (flagged confirmed fraud + charged-back approved fraud) | 21 days | 45 days | 20 |

At evaluation time *t*, each window covers the scored transactions in `(t − maturity − window, t − maturity]`.
A label counts only if it was made at or before *t*. Labels are stored **append-only with their business time**,
so the report for any past *t* can be reproduced exactly: a later revision never leaks backwards
(this is the same point-in-time discipline as the feature store).

**Decision rule.** The window value is compared with a calibrated reference. The test is one-sided Wilson:

- **CRITICAL** when the 99.5% upper bound is below *reference − 0.05*;
- **WARNING** when the 95% upper bound is below it;
- **INSUFFICIENT** when there are fewer than 20 labelled cases, or fewer than 80% of the flagged transactions in the
  window have a verdict. Without that coverage guard, an analyst outage would remove true positives and look like
  a recall collapse.

The windows hold tens of cases, not thousands, so alerting on the point estimate would page on noise.

**Label feed.** If the newest analyst verdict is more than 72 h old, the feed is stale. At that point the monitor
is blind, which is an alert in its own right.

## Calibration and the gate

`python -m ml.performance.pipeline build` runs these steps:

1. It trains the **exact registry champion recipe**: `make_synthetic_dataset(720, seed=42)`, a chronological split,
   XGBoost and the validation-FPR threshold, as in `ml/registry/release_gate.py`.
2. It scores 3,000-event streams for 10 seeds with the same generator and point-in-time features. The first 720
   events (30 days) are the feature warm-up and are never sent to the monitor.
3. It sets the **reference** to the pooled window statistic on *stable* traffic of the 5 **calibration** seeds
   (7101–7105). This means the reference includes the same label-process biases as the live windows.
4. It replays those calibration seeds under **every** scenario and requires the **whole gate** to pass there. It also
   refuses to write a reference if the policy would fire on stable calibration traffic. The held-out seeds are never
   used for tuning.

`python -m ml.performance.pipeline evaluate` then replays every scenario on the 5 **held-out** seeds (7201–7205),
evaluating daily through the real store and evaluator. The change happens at event 1,440 (day 60).

| Scenario | What changes (labels only) | Gate |
| --- | --- | --- |
| `stable` | nothing | 0 critical, warning rate ≤ 3%, feed never stale |
| `benign_lookalike` | 60% of fraud becomes legitimate: flags turn into false positives | precision CRITICAL on 5/5 seeds within 3 + 14 = 17 days, none before the change |
| `camouflaged_fraud` | 10% of legitimate traffic becomes fraud that looks normal: it is approved | recall CRITICAL on 5/5 seeds within 45 + 21 = 66 days, none before the change |
| `camouflaged_fraud_subtle` | the same at 3% | reported, not gated: shows the detector's power limit |
| `label_outage` | the analyst feed stops at the change | no precision/recall alert, stale feed within 96 h, precision INSUFFICIENT within 17 days |

The scenarios change only the ground truth. Features and scores are byte-identical across them, so a feature or score
drift detector cannot see any of them by construction.

## Results

The numbers live in [IMPROVEMENT_LOG.md](IMPROVEMENT_LOG.md) with the CI run that produced them, and in the PR comment
posted by `.github/workflows/performance-monitoring.yml`.

### Kept visible: the first gate run failed

On the first local run, recall maturity was **30 days**, while chargebacks were assumed to take up to **45 days**.
The recall collapse was still caught on 5/5 held-out seeds, but the worst case came **57 days** after the change,
against a 51-day bound. About a third of the missed fraud had not yet been charged back when its window was read,
which diluted the drop.

The fix comes from the assumption, not from the evaluation numbers:

- maturity must cover the label delay, so it is now 45 days, and `load_policy` refuses a recall maturity shorter than
  the longest chargeback delay (a unit test covers this);
- `build` now checks detection power on the calibration seeds before anything runs on the held-out seeds.

The cost is real: recall alerts arrive at least 45 days after a change. That is the honest latency of
chargeback-based recall, and the reason precision and label-feed health are monitored separately.

## Service

```bash
export GRAPHGUARD_PERF_API_KEY=...                       # required, >= 16 characters
export GRAPHGUARD_PERF_REFERENCE=.local/performance/reference.json
export GRAPHGUARD_PERF_REFERENCE_SHA256=$(sha256sum "$GRAPHGUARD_PERF_REFERENCE" | cut -d' ' -f1)  # optional pin
export GRAPHGUARD_PERF_DB=.local/performance/monitor.sqlite3                                       # default: in memory
uvicorn --factory ml.performance.service:app_from_env --port 8821
```

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `POST /v1/scores` | key | served decisions (`event_id`, `scored_at_ms`, `score`, `flagged`, `model_sha256`), ≤ 1,000 per request |
| `POST /v1/labels` | key | `analyst` / `chargeback` verdicts (`label` 0/1, `labelled_at_ms`), ≤ 1,000 per request |
| `GET /v1/performance[?as_of_ms=]` | key | full report: windows, counts, bounds, status, feed staleness |
| `GET /metrics` | none | Prometheus exposition, evaluated at scrape time; no event data |
| `GET /healthz` | none | liveness and monitored model hash |

Safeguards:

- validation is strict, with unknown fields rejected and no booleans accepted as numbers;
- validation errors never echo submitted values;
- bodies are limited to 1 MiB and 1,000 items;
- timestamps more than 5 minutes in the future are rejected;
- a reference that was edited after calibration, or calibrated under a different policy, is refused at startup;
- scores from another model hash are stored but excluded, and counted as `other_model`.

## Alerts

The rules are in [graphguard-performance.rules.yml](../infrastructure/prometheus/rules/graphguard-performance.rules.yml)
and are tested with `promtool test rules`. Each case asserts both the quiet side and the firing side. CI also runs
[a mutation check](../scripts/check_performance_rule_mutants.sh): the tests must fail when recall-critical fires on a
warning status, when the stale-feed rule ignores its threshold, and when precision-critical loses its persistence.

They are not yet referenced from `infrastructure/prometheus/prometheus.yml`, because PR #28 edits that file. After
both merge, add `rules/graphguard-performance.rules.yml` to `rule_files` and a scrape job named
`graphguard-performance-monitor`.

## Runbook

| Alert | First check | Typical action |
| --- | --- | --- |
| `GraphGuardModelPrecisionCritical` | which merchants or segments dominate the new false positives (analyst notes) | raise the threshold for the segment, or roll back to the previous `@champion`; retrain once the labels have matured |
| `GraphGuardModelRecallCritical` | chargeback reason codes on approved fraud; the window is 45+ days old, so the shift started weeks ago | retrain on recent matured labels; add features for the new pattern; consider a temporary rule |
| `GraphGuardModelPerformanceWarning` | the same as the critical alerts, with less evidence | watch; do not act on a single warning |
| `GraphGuardModelPerformanceUnmeasurable` | analyst coverage of flags in the window | fix the review backlog or the label export; silence is not health |
| `GraphGuardLabelFeedStale` | case-management export job and its schedule | restore the feed; precision and recall alerts cannot fire while it is down |
| `GraphGuardScoresFromUnexpectedModel` | was a new champion promoted without a new reference? | run `pipeline build` for the new champion and redeploy the monitor with its reference |
| `GraphGuardPerformanceMonitorDown` | process, container and scrape target | restart; the SQLite file store keeps the history |

## Limits

- The data, the delays, the coverage and the scenarios are all synthetic. The thresholds are not production guarantees.
- Recall treats approved transactions without a chargeback as legitimate, so it is biased upwards by chargebacks that
  never happen. The reference goes through the same label process, so the comparison is consistent, but the
  absolute value is optimistic.
- 0 false criticals on the held-out stable seeds is an observation on 5 seeds, not a guarantee. A unit test shows that
  on a different toy stream the same policy produces 1 false critical in 920 checkpoints, and `build` then refuses to
  write a reference. In production, the `for:` durations and the runbook absorb single blips.
- The monitor is one process with one SQLite connection. Horizontal scale would need a shared store (Postgres) or
  a stream processor computing the same windows.
- No serving path on `main` emits score events to this monitor yet. Wiring the `@champion` server (#24) is the
  integration step.
