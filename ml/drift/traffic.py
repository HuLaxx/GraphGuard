"""Synthetic scored traffic for drift monitoring, with named shift scenarios.

The "stable" scenario reproduces ml.training.pit_baselines.make_synthetic_dataset
draw for draw (same RNG call order, same point-in-time features), which a unit
test asserts. Features are computed with the same pure function the ledger
feature store uses (derive_graph_context), over the trailing 30 days of events:
every pit-v1 window is at most 30 days, so the result is identical to scanning
the full ledger, at O(n) instead of O(n^2).

Scenarios (all synthetic):
    stable                  the training-time generator
    amount_inflation        legitimate amounts x1.6 (pricing or currency-mix change)
    device_farm             legitimate shared-device rate 8% -> 35% (for example kiosks)
    fraud_surge             fraud prior 12% -> 35% (an attack wave)
    label_only_concept      features exactly as "stable", but labels are redrawn
                            independently of behaviour: the model is now wrong,
                            yet no input distribution moves. PSI cannot see this.
"""
from __future__ import annotations

import hashlib
import random
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
CONSUMERS = ROOT / "data-eng" / "consumers"
if str(CONSUMERS) not in sys.path:
    sys.path.insert(0, str(CONSUMERS))

from point_in_time_features import derive_graph_context  # noqa: E402

from ml.training.pit_baselines import BASE_MS, FEATURE_COLUMNS, HOUR_MS  # noqa: E402

HISTORY_EVENTS = 30 * 24  # events are one hour apart; 30 days is the longest pit-v1 window
WARMUP_EVENTS = HISTORY_EVENTS


@dataclass(frozen=True)
class Scenario:
    fraud_rate: float = 0.12
    shared_fraud: float = 0.70
    shared_legit: float = 0.08
    risk_merchant_fraud: float = 0.66
    risk_merchant_legit: float = 0.21
    legit_amount_scale: float = 1.0
    labels_independent: bool = False


SCENARIOS = {
    "stable": Scenario(),
    "amount_inflation": Scenario(legit_amount_scale=1.6),
    "device_farm": Scenario(shared_legit=0.35),
    "fraud_surge": Scenario(fraud_rate=0.35),
    "label_only_concept": Scenario(labels_independent=True),
}


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def generate_stream(segments, *, seed: int, warmup: int = WARMUP_EVENTS, id_prefix: str = "synthetic-drift") -> list[dict]:
    """Return post-warm-up events for consecutive (scenario, count) segments.

    One continuous history runs across segments, so a shift builds up through
    the rolling feature windows the way it would in a real stream.
    """
    plan = [("stable", warmup)] + [(name, int(count)) for name, count in segments] if warmup else list(segments)
    for name, count in plan:
        if name not in SCENARIOS or count < 0:
            raise ValueError(f"unknown scenario or negative count: {name!r}")
    rng = random.Random(seed)
    label_rng = random.Random(seed + 7_919)
    history: deque = deque(maxlen=HISTORY_EVENTS)
    rows: list[dict] = []
    i = 0
    for segment_index, (name, count) in enumerate(plan):
        sc = SCENARIOS[name]
        for _ in range(count):
            label = int(rng.random() < sc.fraud_rate)
            user = rng.randrange(32)
            shared = rng.random() < (sc.shared_fraud if label else sc.shared_legit)
            device = f"synthetic-shared-{rng.randrange(4)}" if shared else f"synthetic-device-{user % 27}"
            merchant = (f"synthetic-risk-merchant-{rng.randrange(3)}"
                        if rng.random() < (sc.risk_merchant_fraud if label else sc.risk_merchant_legit)
                        else f"synthetic-merchant-{rng.randrange(15)}")
            if label:
                amount = round(rng.uniform(40, 460), 2)
            else:
                amount = round(rng.uniform(8 * sc.legit_amount_scale, 280 * sc.legit_amount_scale), 2)
            if sc.labels_independent:
                label = int(label_rng.random() < sc.fraud_rate)
            event_id = f"{id_prefix}-{seed}-{i:07d}"
            event = {
                "transaction_id": event_id,
                "user_id": f"synthetic-user-{user:03d}",
                "merchant_id": merchant,
                "device_id": device,
                "amount": amount,
                "currency": "GBP",
                "timestamp": BASE_MS + i * HOUR_MS,
            }
            features = derive_graph_context(event, list(history))
            features["current_amount"] = amount
            history.append(event)
            if not (warmup and segment_index == 0):
                rows.append({
                    "event_id": event_id,
                    "event_time_ms": event["timestamp"],
                    "scenario": name,
                    "features": features,
                    "synthetic_label": label,  # evaluation only; never sent to the monitor
                })
            i += 1
    return rows


def feature_matrix(rows: list[dict]) -> np.ndarray:
    return np.asarray([[row["features"][c] for c in FEATURE_COLUMNS] for row in rows], dtype=np.float64)


def score_events(model, rows: list[dict], model_sha256: str) -> list[dict]:
    """Attach champion scores. The output is the monitor's wire format, without labels."""
    scores = model.predict_proba(feature_matrix(rows))[:, 1]
    return [{
        "event_id": row["event_id"],
        "event_time_ms": row["event_time_ms"],
        "model_sha256": model_sha256,
        "score": float(score),
        "features": {c: float(row["features"][c]) for c in FEATURE_COLUMNS},
    } for row, score in zip(rows, scores)]
