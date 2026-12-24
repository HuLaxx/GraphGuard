# Live drift monitoring on served scores

**Scope: SYNTHETIC ONLY.** Every profile, stream, threshold and delay on this page comes from the repo's
seeded generator. It shows that the monitoring method and its alerting work end to end. It is not a
claim about production fraud traffic or a production alerting guarantee.

The offline report in [P2_CALIBRATION_DRIFT.md](P2_CALIBRATION_DRIFT.md) compares one train and test split once.
This monitor runs continuously. It watches the scores the champion model is serving, raises Prometheus alerts
when those scores or their inputs stop looking like the reference, and is verified against a real Prometheus in CI
([drift-monitoring.yml](../.github/workflows/drift-monitoring.yml)).

## How it works

```
scoring service --(score event: id, model hash, score, 12 features)--> POST /v1/score-events
                                                                           |
                       reference profile (hash-pinned, calibrated) ---> sliding window (500 events)
                                                                           |  PSI per signal
                                       Prometheus <-- GET /metrics <-------+
                                           |
                                 graphguard-drift.rules.yml --> alerts (score, feature, health)
```

| Piece | Code | What it does |
| --- | --- | --- |
| Reference profile | [profile.py](../ml/drift/profile.py), [pipeline.py `build`](../ml/drift/pipeline.py) | Quantile bins (10 requested, `inverted_cdf`, so each edge is an observed value) of the score and of each feature. The source is 3,000 post-warm-up stable events scored by the champion recipe. An underflow bin catches values below anything in the reference. The profile pins the model artifact's SHA-256 and carries its own content hash. A tampered or uncalibrated profile is refused. |
| Threshold calibration | [pipeline.py `calibrate_thresholds`](../ml/drift/pipeline.py) | Per signal: `warning = max(0.10, 1.25 × stable max PSI)` and `critical = max(0.25, 2 × stable max PSI)`. The stable max comes from 10 calibration seeds × 2,000 events, replayed through the serving window. These seeds are disjoint from every evaluation seed (a unit test enforces this). |
| Monitor | [monitor.py](../ml/drift/monitor.py) | Bins each event once on arrival and keeps per-signal counts that are updated on append and eviction. A report therefore costs O(signals × bins), whatever the window size. Duplicate event ids are dropped, from a bounded set of recent ids. Events from another model hash are counted as `model_mismatch` and excluded. |
| Service | [service.py](../ml/drift/service.py) | FastAPI. `POST /v1/score-events` (1–1,000 events) and `GET /v1/drift` need `X-API-Key`; the key must be at least 24 characters, or the service refuses to start. Validation is strict and the 422 body names fields, never values. `/metrics` and `/healthz` are unauthenticated, for the scraper and the probe. Labels and identities are never sent to the monitor. |
| Alert rules | [graphguard-drift.rules.yml](../infrastructure/prometheus/rules/graphguard-drift.rules.yml), [tests](../infrastructure/prometheus/rules/graphguard-drift.rules.test.yml) | The rules compare PSI with the exported per-signal threshold gauges, never with literals. A rebuilt profile for a new champion therefore needs no rule change. |
| Traffic and scenarios | [traffic.py](../ml/drift/traffic.py) | Reproduces `make_synthetic_dataset` draw for draw (a test asserts this) over the trailing 30 days of events: O(n) instead of the ledger's O(n²). Shift scenarios are applied after a warm-up, in one continuous history. |
| Detection gate | [drift_policy.json](../ml/drift/drift_policy.json), [pipeline.py `check_gate`](../ml/drift/pipeline.py) | Runs on held-out seeds. See the gate results below. |
| End to end | [e2e.py](../ml/drift/e2e.py) | Drives a real uvicorn monitor and a real Prometheus. See below. |
| Container | [Dockerfile](../infrastructure/drift-monitor/Dockerfile), [docker-compose.yml](../docker-compose.yml) (`--profile monitoring`) | Runs as non-root (uid 10001) on a read-only filesystem, with the profile mounted read-only. It contains no training stack. |

### Why the thresholds are per signal

The first version used the usual global rule of thumb: warning at 0.10, critical at 0.25. On stable traffic it put
33% of checkpoints at warning and 7 at critical. The cause is the rolling-window features.
`user_distinct_devices_30d` and `merchant_distinct_users_7d` change slowly over time, so 500 consecutive events
(about 21 days) are not an independent sample, and their stable-traffic PSI reaches about 0.3. Raising the window
to 1,500 events cut that feature's stable maximum from 0.41 to 0.13 in an exploratory run. But a window three
times longer takes three times as many events to turn over after a shift. Calibrating each signal on its own stable
distribution keeps the 500-event window and its delay, and stops alerts on noise. The table of calibrated
thresholds is in each CI results comment.

## Gate results

`python -m ml.drift.pipeline evaluate`. The numbers below come from
[CI run 51665695002](https://github.com/HuLaxx/GraphGuard/actions/runs/51665695002). Stable traffic covers 10 seeds × 1,500 events, with a checkpoint every
25 events once the window holds 250. Each shift run is 600 stable events followed by 1,200 shifted events, over
5 seeds.

| Scenario | What changes | Detected | Worst delay (events after the change) | Top signals |
| --- | --- | --- | --- | --- |
| stable | nothing | 0 critical checkpoints in 510; warning rate 0.59% | n/a | n/a |
| amount_inflation | legitimate amounts ×1.6 | 5/5 | 300 | `current_amount`, score |
| device_farm | legitimate shared-device rate 8% → 35% | 5/5 | 375 | `device_distinct_users_7d`, `user_distinct_devices_30d` |
| fraud_surge | fraud prior 12% → 35% | 5/5 | 700 | device-sharing features (score PSI alone is slower) |
| label_only_concept | labels redrawn, features unchanged | 0/5, **by design** | n/a | n/a |

**The blind spot is asserted, not hidden.** In `label_only_concept` every feature is byte-for-byte identical to
`stable` (a test asserts this), and the gate requires that no PSI alert fires. Yet recall at the validation
threshold falls from **0.767 to 0.180**. A label-free monitor cannot see concept drift. Catching it needs delayed
labels (analyst verdicts and chargebacks) joined back to scores. That is the next step, and nothing here claims
to cover it.

**One limit was revised after the first run, and this records it.** The first draft allowed 600 events of
detection delay. fraud_surge seed 3002 needed 700. A sliding-window PSI only fully reflects a shift once the window
has turned over, so the limit is now stated in windows: 1.5 × 500 = 750 events. Nothing else was changed to make
the gate pass.

## End-to-end check in CI

[e2e.py](../ml/drift/e2e.py) runs against a real uvicorn process and Prometheus v2.55.1 (release tarball, SHA-256
pinned). Prometheus scrapes every 2 s and uses the production rules file. Only its `for:` durations are scaled
down to 6 s; the unscaled durations are covered by `promtool test rules`. The phases:

1. 1,000 stable events: the window fills, and no drift alert is pending or firing 18 s later.
2. The score PSI that Prometheus scraped equals the monitor's own report.
3. 800 `amount_inflation` events: `GraphGuardScoreDriftCritical` and
   `GraphGuardFeatureDriftCritical{signal="current_amount"}` must fire.
4. Replaying the last batch counts 100 duplicates and leaves the PSI unchanged.
5. Events carrying another model's hash fire `GraphGuardDriftModelMismatch`.
6. The monitor process is stopped, and `GraphGuardDriftMonitorDown` fires.

The run also measures HTTP latency (p50/p95/p99) for 100-event ingest batches and for `GET /v1/drift`, and the
ingest throughput. These come from one worker on a shared runner, with synthetic data: they are not an SLA.

The container smoke test builds the image and runs it read-only as uid 10001. It ingests 100 events and reads the
metrics, then checks that a wrong `GRAPHGUARD_DRIFT_PROFILE_SHA256` pin stops the container at startup.

## Run it locally

```bash
pip install -r requirements-drift-ci.txt
python -m ml.drift.pipeline build --workspace .local/drift          # champion + calibrated profile
python -m ml.drift.pipeline evaluate --workspace .local/drift --report .local/drift/evaluation.json
export GRAPHGUARD_DRIFT_PROFILE=.local/drift/reference_profile.json
export GRAPHGUARD_DRIFT_API_KEY=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
uvicorn --factory ml.drift.service:app_from_env --port 8811
python -m ml.drift.pipeline traffic --workspace .local/drift --segments stable:600,device_farm:900 --seed 7 --out x.jsonl
promtool test rules infrastructure/prometheus/rules/graphguard-drift.rules.test.yml
```

With Docker: `docker compose --profile monitoring up drift-monitor prometheus`. Set `GRAPHGUARD_DRIFT_API_KEY` in
`.env` and build the profile first.

## Runbook

| Alert | Meaning | First checks |
| --- | --- | --- |
| `GraphGuardScoreDriftCritical` / `Warning` | The score distribution is unlike the reference. Thresholds and analyst queue sizes tuned on the reference may no longer hold. | In `GET /v1/drift`, find the `top_feature`, then look for upstream changes: a new merchant mix, pricing, a device SDK, an attack wave. Compare the analyst alert rate with normal. Do not retrain on the drifted window until labels confirm what changed. |
| `GraphGuardFeatureDriftCritical{signal=…}` | One input moved beyond its calibrated critical PSI. This often comes before score drift. | Check whether the feature pipeline changed (feature version, units, a missing join) before treating it as a change in behaviour. |
| `GraphGuardDriftModelMismatch` | Events carry a model hash the profile does not describe. These events are excluded from PSI. | A new champion was probably promoted without `pipeline build`. Rebuild the profile for the new model and roll it out with the model. |
| `GraphGuardDriftWindowUnderfilled` | Fewer than `min_events` events are in the window, so drift is not being measured. | Expected for a while after a restart, because the window is in memory. Otherwise check the scoring service's event emitter. |
| `GraphGuardDriftEventsStale` | Events had been flowing, and none have arrived for 15 minutes. | Check the emitter and the network path. The PSI on display is computed on old traffic. |
| `GraphGuardDriftMonitorDown` | Prometheus cannot scrape the monitor. | Check the pod or container, its logs, and whether a wrong profile pin stopped it at startup. |

## Limits and next steps

- The window lives in memory: a restart empties it, and the underfilled alert covers the gap. Persisting the bin
  counts would close it.
- Events arrive over HTTP. The scoring service that serves `@champion` (PR #24) is the producer, and wiring it to
  emit score events, or to publish them to a Kafka topic, is the integration step after both PRs merge.
- PSI is label-free (see the blind spot above). The next step is delayed-label performance monitoring: rolling
  precision and recall from analyst verdicts, with its own alert.
- There is one reference per model. Seasonality or a planned mix change would need a reference that is refreshed
  on a schedule, with its own gate.
