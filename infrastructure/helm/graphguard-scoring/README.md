# graphguard-scoring Helm chart

Deploys the **synthetic-only**, hash-pinned GraphGuard research scoring service
([`ml/serving/scoring_service.py`](../../../ml/serving/scoring_service.py)) to Kubernetes.
Scores are uncalibrated research probabilities for investigator evaluation, **never automated
fraud decisions**. The model is the deterministic in-repo `pit-v1` baseline (seed 42), trained in
a build stage of [`infrastructure/scoring-service/Dockerfile`](../../scoring-service/Dockerfile).

Verified only on a throwaway **kind** cluster in GitHub Actions
([`.github/workflows/k8s-kind.yml`](../../../.github/workflows/k8s-kind.yml)). Not deployed to
any managed or production cluster.

## What the chart does

| Concern | Implementation |
| --- | --- |
| Model integrity | `model.manifestSha256` is **required** and schema-validated (`^[0-9a-f]{64}$`). The process refuses to start on a mismatched manifest or model file, so a bad pin never becomes Ready. |
| Auth | `X-API-Key` on `POST /v1/score`, compared in constant time. Key comes from a Secret (`auth.existingSecret`, recommended) or a chart-generated random key kept across upgrades (`lookup` + `helm.sh/resource-policy: keep`). Never a plain env value. |
| Availability | 2 replicas, `maxUnavailable: 0`, PodDisruptionBudget `minAvailable: 1`, preferred pod anti-affinity, startup/readiness/liveness probes, `preStop` sleep so endpoints drain before SIGTERM. |
| Hardening | non-root UID 10001, read-only root FS (`/tmp` emptyDir), all capabilities dropped, no privilege escalation, `RuntimeDefault` seccomp, no service-account token. Optional deny-all-egress NetworkPolicy. |
| Observability | Prometheus `/metrics`: request count by route/method/status, latency histogram, score distribution histogram, rejection reasons, loaded-model info gauge. |
| Scaling | Optional HPA (`autoscaling.enabled`, needs metrics-server). |

## Install (local kind)

```bash
docker build -f infrastructure/scoring-service/Dockerfile -t graphguard-scoring:dev .
PIN=$(docker run --rm --entrypoint sha256sum graphguard-scoring:dev /opt/graphguard/model/manifest.json | cut -d' ' -f1)
kind create cluster --name graphguard --config infrastructure/kind/kind-config.yaml
kind load docker-image graphguard-scoring:dev --name graphguard
kubectl create namespace graphguard
kubectl -n graphguard create secret generic scoring-api-key \
  --from-literal=api-key="$(python -c 'import secrets; print(secrets.token_urlsafe(36))')"
helm upgrade --install gg infrastructure/helm/graphguard-scoring -n graphguard --wait \
  --set image.repository=graphguard-scoring --set image.tag=dev --set image.pullPolicy=Never \
  --set model.manifestSha256="$PIN" --set auth.existingSecret=scoring-api-key \
  --set service.type=NodePort --set service.nodePort=30080
helm test gg -n graphguard --logs
```

Then score a synthetic feature vector:

```bash
export GRAPHGUARD_API_KEY=$(kubectl -n graphguard get secret scoring-api-key -o jsonpath='{.data.api-key}' | base64 -d)
python -m ml.serving.scoring_smoke --base-url http://127.0.0.1:30080 --expect-manifest-sha256 "$PIN" --latency-requests 200
```

## API

| Route | Auth | Purpose |
| --- | --- | --- |
| `GET /healthz` | none | liveness |
| `GET /readyz` | none | readiness; returns the loaded model name and manifest/model SHA-256 |
| `GET /metrics` | none (restrict with NetworkPolicy) | Prometheus exposition |
| `POST /v1/score` | `X-API-Key` | body `{"transaction_id": "...", "features": {12 pit-v1 features}}`; extra, missing, negative, non-finite or label-like fields are rejected with 422; bodies over 16 KiB with 413 |

## Not covered yet

Rate limiting, serving the MLflow-registered `@champion` alias, ingress/TLS, and any managed
cluster (EKS/AKS) are not part of this chart. See [docs/IMPROVEMENT_LOG.md](../../../docs/IMPROVEMENT_LOG.md).
