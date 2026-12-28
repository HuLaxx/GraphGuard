"""Synthetic served-score streams and a delayed label process for the performance gate.

1. ``train_champion`` fits the exact registry recipe (``make_synthetic_dataset(720, 42)``,
   chronological split, XGBoost, validation-FPR threshold) and saves the model JSON.
2. ``score_stream`` generates a longer stream for another seed with the same generator
   and point-in-time features, and scores it with that model. Events before
   ``deploy_after_event`` are the feature warm-up and are never sent to the monitor.
3. ``scenario_labels`` changes ONLY the ground truth after ``change_at_event``. Features
   and scores are byte-identical across scenarios, so feature/score drift detectors
   (PSI) cannot see these changes by construction; only labels can.
4. ``label_events`` turns ground truth into what a fraud team actually receives:
   analyst verdicts on flagged (held) transactions within hours, chargebacks on
   approved fraud weeks later, nothing at all for approved legitimate transactions.
   The label-process random draws are identical across scenarios (paired comparison).

SYNTHETIC ONLY. The delays and coverage rates are assumptions stated in the policy file,
not measurements of any real issuer or fraud operation.
"""
from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path

from .monitor import DAY_MS, HOUR_MS

CHAMPION_SEED = 42
CHAMPION_COUNT = 720


def train_champion(workspace: Path) -> dict:
    from ml.training.pit_baselines import chronological_split, fit_baselines, make_synthetic_dataset

    workspace.mkdir(parents=True, exist_ok=True)
    rows = make_synthetic_dataset(count=CHAMPION_COUNT, seed=CHAMPION_SEED)
    trained = fit_baselines(chronological_split(rows), seed=CHAMPION_SEED)
    path = workspace / "champion_xgboost.json"
    trained["models"]["xgboost"].save_model(path)
    test = trained["results"]["xgboost"]["test"]
    info = {
        "recipe": f"ml.training.pit_baselines: make_synthetic_dataset({CHAMPION_COUNT}, seed={CHAMPION_SEED}), "
                  "chronological split, XGBoost, validation-FPR threshold (same as ml/registry/release_gate.py)",
        "model_path": str(path),
        "model_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "threshold": float(test["threshold_selected_on_validation"]),
        "offline_test": {k: test[k] for k in ("n", "positives", "average_precision_pr_auc",
                                               "recall_at_validation_fpr_threshold", "realized_fpr")},
    }
    (workspace / "champion.json").write_text(json.dumps(info, indent=2) + "\n")
    return info


def score_stream(seed: int, model_path: str, threshold: float, events: int) -> list[dict]:
    """Generate and score one seeded stream. Runs in a worker process (the generator is O(n^2))."""
    from xgboost import XGBClassifier

    from ml.training.pit_baselines import make_synthetic_dataset, to_xy

    rows = make_synthetic_dataset(count=events, seed=seed)
    x, y = to_xy(rows)
    model = XGBClassifier()
    model.load_model(model_path)
    proba = model.predict_proba(x)[:, 1]
    return [{
        "event_id": f"seed{seed}-{row['transaction_id']}",
        "scored_at_ms": int(row["timestamp_ms"]),
        "score": float(p),
        "flagged": bool(p > threshold),  # served decision: strictly above the validation threshold
        "label": int(label),             # synthetic ground truth; never sent to the monitor
    } for row, p, label in zip(rows, proba, y, strict=True)]


def scenario_labels(stream: list[dict], scenario: dict, *, seed: int, name: str, change_at: int) -> list[int]:
    """Ground truth for one scenario. Only events at index >= change_at can change."""
    rng = random.Random(f"{seed}:{name}:truth")
    kind, rate = scenario["kind"], scenario.get("rate", 0.0)
    truth = []
    for i, event in enumerate(stream):
        y = event["label"]
        draw = rng.random()
        if i >= change_at:
            if kind == "legit_to_fraud" and y == 0 and draw < rate:
                y = 1
            elif kind == "fraud_to_legit" and y == 1 and draw < rate:
                y = 0
        truth.append(y)
    return truth


def label_events(stream: list[dict], truth: list[int], sim: dict, *, seed: int,
                 outage_from_ms: int | None = None) -> list[dict]:
    """What the monitor receives. Draws are made for every event so scenarios stay paired."""
    rng = random.Random(f"{seed}:label-process")
    lo_h, hi_h = sim["analyst_delay_hours"]
    lo_d, hi_d = sim["chargeback_delay_days"]
    out = []
    for i, event in enumerate(stream):
        review, review_delay = rng.random(), rng.uniform(lo_h, hi_h)
        charge, charge_delay = rng.random(), rng.uniform(lo_d, hi_d)
        if i < sim["deploy_after_event"]:
            continue
        if event["flagged"]:
            if review < sim["analyst_review_probability"]:
                at = event["scored_at_ms"] + int(review_delay * HOUR_MS)
                if outage_from_ms is None or at < outage_from_ms:
                    out.append({"event_id": event["event_id"], "source": "analyst",
                                "label": truth[i], "labelled_at_ms": at})
        elif truth[i] == 1 and charge < sim["chargeback_probability"]:
            out.append({"event_id": event["event_id"], "source": "chargeback", "label": 1,
                        "labelled_at_ms": event["scored_at_ms"] + int(charge_delay * DAY_MS)})
    return out


def served(stream: list[dict], sim: dict, model_sha256: str) -> list[dict]:
    """Score events as the serving layer emits them (no ground truth)."""
    return [{"event_id": e["event_id"], "scored_at_ms": e["scored_at_ms"], "score": e["score"],
             "flagged": e["flagged"], "model_sha256": model_sha256}
            for e in stream[sim["deploy_after_event"]:]]


def oracle_metrics(stream: list[dict], truth: list[int], lo: int, hi: int) -> dict:
    """Fully-labelled precision/recall on events [lo, hi): what the monitor is trying to estimate."""
    tp = sum(1 for e, y in zip(stream[lo:hi], truth[lo:hi], strict=True) if e["flagged"] and y == 1)
    fp = sum(1 for e, y in zip(stream[lo:hi], truth[lo:hi], strict=True) if e["flagged"] and y == 0)
    fn = sum(1 for e, y in zip(stream[lo:hi], truth[lo:hi], strict=True) if not e["flagged"] and y == 1)
    return {"precision": tp / (tp + fp) if tp + fp else None, "recall": tp / (tp + fn) if tp + fn else None,
            "true_positive": tp, "false_positive": fp, "false_negative": fn}
