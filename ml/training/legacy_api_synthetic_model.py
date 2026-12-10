"""Train a small SYNTHETIC XGBoost artifact for the legacy scoring API.

Purpose: give ``ml/serving/api.py`` a real model file so its serving path
(feature assembly, model loading, SHA-256 pin, 503/401/422 handling, latency)
can be tested in CI. It is a serving fixture, not a fraud model: the data is
generated here from a known rule plus noise, so its metrics only show that the
pipeline wiring works. Use ``ml/training/pit_baselines.py`` for the leakage-safe
point-in-time research baseline.

    python -m ml.training.legacy_api_synthetic_model --out .local/legacy-api/model.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from ml.serving.legacy_features import DEFAULT_FEATURE_ORDER

# The API adds the request amount at runtime, and scores with the model's own
# feature_names_in_, so the artifact can use it as an extra column.
MODEL_FEATURES = list(DEFAULT_FEATURE_ORDER) + ["amount"]
SCOPE = "SYNTHETIC_SERVING_FIXTURE_NOT_A_FRAUD_MODEL"


def synthetic_frame(n_rows: int, seed: int):
    """Return (X, y) with a known, partly graph-shaped fraud rule plus label noise."""
    import pandas as pd

    rng = np.random.default_rng(seed)
    data = {name: np.zeros(n_rows) for name in MODEL_FEATURES}
    data["txn_count_1h"] = rng.poisson(1.5, n_rows).astype(float)
    data["txn_count_24h"] = data["txn_count_1h"] + rng.poisson(6, n_rows)
    data["txn_count_7d"] = data["txn_count_24h"] + rng.poisson(30, n_rows)
    data["amount"] = np.round(rng.lognormal(4.0, 1.0, n_rows), 2)
    data["amount_mean_7d"] = np.round(rng.lognormal(4.0, 0.6, n_rows), 2)
    data["amount_std_7d"] = np.round(data["amount_mean_7d"] * rng.uniform(0.2, 0.8, n_rows), 2)
    data["amount_zscore"] = (data["amount"] - data["amount_mean_7d"]) / data["amount_std_7d"]
    data["hour_of_day"] = rng.integers(0, 24, n_rows).astype(float)
    data["day_of_week"] = rng.integers(1, 8, n_rows).astype(float)
    data["device_age_days"] = rng.exponential(60, n_rows)
    data["is_new_device"] = (data["device_age_days"] < 1).astype(float)
    data["device_user_count"] = 1 + rng.poisson(0.3, n_rows)
    data["is_shared_device"] = (data["device_user_count"] > 2).astype(float)
    data["merchant_avg_amount"] = np.round(rng.lognormal(4.0, 0.5, n_rows), 2)
    data["amount_vs_merchant_avg"] = data["amount"] / data["merchant_avg_amount"]
    data["pagerank"] = rng.gamma(1.0, 0.001, n_rows)
    data["degree"] = rng.poisson(4, n_rows).astype(float)

    logit = (
        -4.0
        + 0.45 * data["txn_count_1h"]
        + 0.6 * np.clip(data["amount_zscore"], -3, 6)
        + 1.4 * data["is_new_device"]
        + 0.9 * data["is_shared_device"]
        + 0.5 * ((data["hour_of_day"] < 6) | (data["hour_of_day"] >= 23))
        + 0.25 * np.log1p(data["amount"]) - 1.0
    )
    probability = 1.0 / (1.0 + np.exp(-logit))
    y = (rng.uniform(size=n_rows) < probability).astype(int)
    return pd.DataFrame(data, columns=MODEL_FEATURES), y


def train(out: Path, n_rows: int = 6000, seed: int = 42) -> dict:
    import xgboost as xgb
    from sklearn.metrics import average_precision_score, roc_auc_score

    X, y = synthetic_frame(n_rows, seed)
    split = int(n_rows * 0.8)
    model = xgb.XGBClassifier(
        n_estimators=80, max_depth=4, learning_rate=0.1, subsample=1.0,
        tree_method="hist", random_state=seed, n_jobs=1, eval_metric="aucpr",
    )
    model.fit(X.iloc[:split], y[:split])
    holdout = model.predict_proba(X.iloc[split:])[:, 1]

    out.parent.mkdir(parents=True, exist_ok=True)
    model.save_model(str(out))
    sha256 = hashlib.sha256(out.read_bytes()).hexdigest()
    report = {
        "scope": SCOPE,
        "model_path": str(out),
        "sha256": sha256,
        "rows": n_rows,
        "seed": seed,
        "positive_rate": round(float(y.mean()), 4),
        "features": len(MODEL_FEATURES),
        "holdout_roc_auc_synthetic": round(float(roc_auc_score(y[split:], holdout)), 4),
        "holdout_pr_auc_synthetic": round(float(average_precision_score(y[split:], holdout)), 4),
    }
    out.with_suffix(".report.json").write_text(json.dumps(report, indent=2))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path(".local/legacy-api/model.json"))
    parser.add_argument("--rows", type=int, default=6000)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    print(json.dumps(train(args.out, args.rows, args.seed), indent=2))


if __name__ == "__main__":
    main()
