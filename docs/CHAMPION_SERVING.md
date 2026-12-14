# Serving the registry champion

**Scope: synthetic only.** The model is trained on this repo's seeded generator. Its scores are uncalibrated research probabilities, not fraud decisions. The latency figures come from a shared GitHub runner and are not an SLA.

## What it does

The release gate ([`ml/registry/release_gate.py`](../ml/registry/release_gate.py), PR #17) trains the point-in-time XGBoost baseline and registers every candidate in a local MLflow registry. It moves the `champion` alias only when the candidate clears [`release_policy.json`](../ml/registry/release_policy.json).

The champion service ([`ml/serving/champion_service.py`](../ml/serving/champion_service.py)) serves whatever version sits behind

```
models:/graphguard-fraud-xgboost-synthetic@champion
```

It does not hard-code a model file path.

```
release_gate ──register──► MLflow registry ──@champion──► champion.load_champion ──► FastAPI /score
     │  tags: gate=passed|rejected,                            │ verifies gate tag, run scope,
     │        artifact_sha256                                  │ feature version, artifact SHA-256,
     └─ signature: 12 named FEATURE_COLUMNS                    │ signature == FEATURE_COLUMNS
                                                               ▼
                                       POST /admin/reload: re-resolve, verify, atomic swap
```

## The serving contract (fail closed)

[`ml/registry/champion.py`](../ml/registry/champion.py) loads a version only if all of the following hold:

| Check | Failure mode it blocks |
| --- | --- |
| The `champion` alias exists | Serving "whatever is latest" |
| The version tag is `gate=passed` | An operator or script pointing the alias at a gate-rejected model |
| The run tag is `scope=synthetic-only` and `feature_version` equals the code's `FEATURE_VERSION` | Training/serving feature skew |
| The SHA-256 of the downloaded artifact tree equals the `artifact_sha256` tag the gate wrote at registration | Artifact tampering or corruption in the store |
| The MLflow signature inputs are exactly `FEATURE_COLUMNS`, in order | Column-order or schema drift |
| The booster's `n_features_in_` is 12 | Wrong model family or shape |

The model is loaded from the exact bytes that were hashed. There is no second download.

**At start-up**, any failure raises `ChampionLoadError` and the process exits before it binds the port. CI checks this by tampering with one byte of the champion's `model.xgb`.

**On `POST /admin/reload`**, a failed check returns `409` and the service **keeps serving the current version**. A bad alias move cannot take the API down or put an unapproved model behind it.

## Endpoints

| Method and path | Auth | Purpose |
| --- | --- | --- |
| `GET /health` | none | Liveness |
| `GET /ready` | none | The verified model is loaded |
| `GET /model` | none | Name, version, run id, artifact SHA-256, validation threshold, synthetic test metrics |
| `GET /metrics` | none | Prometheus: requests by route and status, latency histogram, score histogram, rejections by reason, reloads by outcome, `model_info{version,artifact_sha12}` |
| `POST /score` | `X-API-Key` | One strict feature vector. Returns the score, `above_validation_threshold` and the model identity |
| `POST /score/batch` | `X-API-Key` | 1 to 256 vectors |
| `POST /admin/reload` | `X-Admin-Key` | Re-resolve the alias. Returns `swapped`, `unchanged` or `rejected` (409). Returns 403 if no admin key is configured |

The request schema allows exactly the 12 trained features. Each must be a strict JSON number, finite and non-negative. Strings, booleans, nulls, NaN or Infinity, extra fields (for example `synthetic_label` or `user_id`), and bodies over 256 KiB are rejected. Validation errors report where and why, never the submitted values.

Keys must be at least 16 characters, and the admin key must differ from the scoring key. Comparisons are constant-time.

## Run it locally

```bash
python -m pip install -r requirements-champion-ci.txt
python -m ml.registry.release_gate --workspace .local/registry          # registers v1 as champion
export MLFLOW_TRACKING_URI="sqlite:///$PWD/.local/registry/mlflow.db"
export GRAPHGUARD_API_KEY=local-scoring-key-123456 GRAPHGUARD_ADMIN_API_KEY=local-admin-key-6543210
uvicorn ml.serving.champion_service:create_app --factory --port 8090
# In another shell: parity, latency and the rejected/promoted/forced-alias lifecycle under traffic
python -m ml.serving.champion_e2e --workspace .local/registry --report .local/champion-e2e.json
```

## Lifecycle that CI proves

[`.github/workflows/champion-serving.yml`](../.github/workflows/champion-serving.yml) runs the following against a real `uvicorn` process. Background `/score` traffic runs throughout.

1. The clean gate registers **v1** as champion. HTTP scores for all 144 synthetic test rows equal `mlflow.xgboost.load_model` of the registered version.
2. A sabotaged candidate (shuffled training labels) is registered as **v2** and **rejected** by the gate. Reload answers `unchanged`.
3. A clean candidate becomes **v3** champion. Reload swaps v1 to v3 **without a restart**. Every request that started after the swap is served by v3, and no request fails.
4. The alias is forced onto the gate-rejected v2. Reload is **refused (409)** and v3 keeps serving.
5. One byte of the champion artifact is tampered with. A new process **refuses to start** with `Artifact SHA-256 mismatch`.

The pytest lifecycle test also covers **rollback**: moving the alias back to v1 and reloading swaps v3 to v1. It also checks that a fresh process refuses to start while the alias points at v2.

## Not claimed

- One uvicorn worker on loopback, a local SQLite registry and file artifacts. There is no MLflow tracking server, no S3 or Blob artifact store and no multi-replica rollout of a reload. The Helm chart in #21 deploys a different, hash-pinned service. Wiring this registry-backed loader into that chart is future work.
- Reload is triggered by an operator call (`/admin/reload`). It does not poll the registry or receive registry webhooks.
- No real-data accuracy, calibration or fairness claim. See [MODEL_CARD.md](MODEL_CARD.md).
