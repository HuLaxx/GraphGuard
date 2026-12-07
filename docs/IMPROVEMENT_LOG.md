# GraphGuard improvement log

One entry per improvement PR. Each entry lists its evidence and a status:
**COMPLETED & VERIFIED** (green CI on the PR head), **IMPLEMENTED BUT NOT VERIFIED**, or **BLOCKED**.
All data is synthetic, and the numbers come from the CI runs linked in each entry.

Earlier work merged to `main` before this log existed (see [PROGRESS_SCORECARD.md](PROGRESS_SCORECARD.md)):
Kafka/Avro → Neo4j integration (#1–#16), point-in-time ML baselines, native SHAP with p50/p95,
calibration/drift reporting, real Chromium analyst review, and the MLflow model registry with a CI release gate (#17).

---

## 2026-12-07: Kubernetes: Helm chart for the scoring service, deployed to kind in CI ([PR #21](https://github.com/HuLaxx/GraphGuard/pull/21))

**Status: COMPLETED & VERIFIED** on PR head `2731403` ([k8s workflow run 47740335449](https://github.com/HuLaxx/GraphGuard/actions/runs/47740335449)), and again after merging `main` on head `a60f1c1` ([k8s run 47914361219](https://github.com/HuLaxx/GraphGuard/actions/runs/47914361219), [CI run 47914361076](https://github.com/HuLaxx/GraphGuard/actions/runs/47914361076)): all 17 checks green.

### What changed

- `ml/serving/scoring_service.py`: a new stateless FastAPI service that wraps the existing hash-pinned
  `VerifiedSyntheticScorer`.
  - `X-API-Key` auth with a constant-time compare.
  - A strict `pit-v1` request schema: extra, missing, negative, non-finite and label-like fields get a 422.
  - A 16 KiB body limit (413) and 422 responses that never echo the input back.
  - Prometheus metrics: requests by route/method/status, a latency histogram, a score histogram,
    rejection reasons and a loaded-model info gauge.
  - It **exits before binding the port** if the model manifest pin or model hash is wrong.
- `VerifiedSyntheticScorer.score_features()` scores an explicit feature vector. A parity test shows it
  returns the same probability as the audited ledger/point-in-time path.
- `infrastructure/scoring-service/Dockerfile` is a multi-stage build: the build stage trains the
  deterministic synthetic baseline (seed 42), and the runtime stage runs as non-root UID 10001 with the
  CPU-only XGBoost wheel.
- `infrastructure/helm/graphguard-scoring` is the Helm chart:
  - 2 replicas, `maxUnavailable: 0`, a PodDisruptionBudget, startup/readiness/liveness probes and a `preStop` drain.
  - Read-only root FS, all capabilities dropped, `RuntimeDefault` seccomp and no service-account token.
  - The API key comes from a Secret, and a values schema makes the manifest pin mandatory.
  - Optional HPA and a deny-egress NetworkPolicy.
  - A `helm test` pod that runs the in-image stdlib smoke client.
- `.github/workflows/k8s-kind.yml` runs unit and chart-policy tests, `helm lint --strict` and kubeconform. It then:
  1. builds the image and creates a kind cluster;
  2. runs `helm upgrade --install --wait` and `helm test`;
  3. runs a NodePort smoke test with latency;
  4. does a rolling restart under live traffic;
  5. installs a wrong-pin release that must never become Ready.

  The results are posted as one PR comment, which includes log tails when a step fails.

### Evidence (CI, synthetic data, GitHub-hosted `ubuntu-24.04` runner)

| Check | Result |
| --- | --- |
| pytest: service, scorer parity, chart render policy | **47 passed**, 0 failed, 0 skipped |
| `helm lint --strict` | 1 chart linted, 0 failed |
| kubeconform `-strict` (K8s 1.30 schemas, default + HPA/NetworkPolicy/NodePort renders) | **14/14 resources valid** |
| `helm upgrade --install --wait` on kind (2 replicas) | Ready in 5 s (image built and loaded beforehand) |
| `helm test` (in-cluster, ClusterIP, 50 sequential requests) | Passed; p50 2.26 ms, p95 2.89 ms, p99 3.29 ms |
| NodePort functional checks (health, pinned manifest, 401 ×2, 422 ×3, determinism, metrics) | **6/6 groups passed** |
| NodePort latency, `POST /v1/score`, 500 requests, concurrency 4 | 500/500 OK; **p50 4.73 ms, p95 7.13 ms, p99 8.18 ms**, max 11.78 ms, 832 req/s; both replicas served traffic (267/233) |
| `kubectl rollout restart` under 90 s of live traffic (concurrency 2) | **7,506 requests, 0 failed**, 4 distinct pods served traffic |
| Release with a wrong manifest pin | Never Ready (`readyReplicas=0`); pod log: `Untrusted manifest SHA-256; refusing inference` |
| Image | 433 MB; the selected model in the image is `xgboost` (by validation PR-AUC) |

Two later runs on doc-only heads were also green: [47741182261](https://github.com/HuLaxx/GraphGuard/actions/runs/47741182261) (`7c1843c`) and [47741915569](https://github.com/HuLaxx/GraphGuard/actions/runs/47741915569) (`5ae1ac7`).
Across the three runs, NodePort latency varied with the shared runner:

- p50 4.2–6.7 ms
- p95 6.3–10.6 ms
- p99 7.1–12.1 ms

Every run had 0 failed requests. The rolling restarts served 7,152–7,978 requests, all with 0 failures.

Latency was measured on a throwaway kind cluster on a shared CI runner, through kube-proxy, with
synthetic feature vectors. It is **not** a production capacity or SLA claim.

### Not done / caveats

- The `npm full / production advisory inventory` failure that also broke `main` is fixed in this PR
  (see the follow-up below).
- Not covered: rate limiting, serving the MLflow `@champion` alias, ingress/TLS, registry push,
  managed clusters (EKS/AKS) and metrics-server/HPA under load.
- The legacy `ml/serving/api.py` is unchanged and still unverified.

### Follow-up on the same PR (2026-12-07, second run)

The PR was still open with one failing check, so this run finished it instead of starting new work.

- Merged the latest `main` (#22, cited RAG project guide) into the branch. The merge was clean.
- Fixed the `npm full / production advisory inventory` job, which was red on both this PR and `main`:
  - `cross-spawn` 7.0.6 → **7.1.2** (critical: GHSA-ghv9-86vm-4v8m, plus GHSA-m6qr-m48x-3xhh and
    GHSA-w3gc-668g-rf8f; Windows-only command/argument injection).
  - `minimatch` 11.0.9 → **11.0.11** under `@typescript-eslint/typescript-estree` (low: GHSA-3924-r96c-gp9w).
  - Both are transitive dev dependencies, and both new versions fall inside the existing semver ranges, so
    `package.json` is unchanged. The sandbox has no npm registry access, so a temporary workflow ran
    `npm audit fix --package-lock-only --ignore-scripts` in CI and printed the changed lockfile entries.
    The versions, resolved URLs and integrity hashes were copied from that output into the lockfile, which
    keeps the diff to 6 lines and avoids reformatting. The temporary workflow is removed again in this PR.

| Check on head `a60f1c1` | Result |
| --- | --- |
| `npm audit` full tree and production-only | **0** critical/high/moderate/low (it was 1 critical + 1 low) |
| `ci.yml` (15 jobs incl. Kafka/Neo4j, MLflow gate, Chromium review) | all green ([run 47914361076](https://github.com/HuLaxx/GraphGuard/actions/runs/47914361076)) |
| k8s-kind: pytest | 47 passed |
| k8s-kind: kubeconform | 14/14 valid |
| k8s-kind: NodePort latency, 500 req, concurrency 4 | 500/500 OK; p50 4.34, p95 6.85, p99 7.49 ms, 794 req/s |
| k8s-kind: rolling restart under traffic | 7,783 requests, **0 failed**, 4 pods |
| k8s-kind: wrong manifest pin | never Ready |

Across the four green kind runs, p95 stayed between 6.3 and 10.6 ms (synthetic, shared runner, not an SLA).

### Next backlog item

Harden and load-test the scoring path. Add per-key rate limiting to the new service, then a k6/Locust
load test in CI that reports p50/p95/p99 and error rate under rising concurrency. After that, serve
`models:/graphguard-fraud-xgboost-synthetic@champion`.
