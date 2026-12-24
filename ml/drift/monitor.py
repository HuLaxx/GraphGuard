"""Thread-safe sliding-window drift monitor.

Each accepted event is binned once on arrival with the profile's edges, and the
window keeps per-signal bin counts that are updated incrementally on append
and eviction. A drift report is therefore O(signals x bins), independent of the
window size.

Events are de-duplicated by event_id over a bounded recent-id set, so an
at-least-once producer (an HTTP retry, a Kafka redelivery) does not count the
same decision twice.
"""
from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict, deque

import numpy as np

from ml.drift.profile import bin_indices, n_bins, psi_from_counts

LEVELS = ("ok", "warning", "critical")


class EventRejected(ValueError):
    """An event the monitor will not count. `reason` is a fixed, non-echoing code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class DriftMonitor:
    """Window and thresholds come from the (hash-verified) profile by default.

    Overrides exist only for calibration, which measures stable-traffic PSI
    before any threshold exists.
    """

    def __init__(self, profile: dict, *, window_size: int | None = None, min_events: int | None = None,
                 thresholds: dict | None = None, dedupe_capacity: int = 50_000, clock=time.time):
        monitor = profile.get("monitor") or {}
        window_size = window_size if window_size is not None else monitor.get("window_size")
        min_events = min_events if min_events is not None else monitor.get("min_events")
        thresholds = thresholds if thresholds is not None else profile.get("thresholds")
        if type(window_size) is not int or type(min_events) is not int or not 0 < min_events <= window_size:
            raise ValueError("need 0 < min_events <= window_size")
        names = [s["name"] for s in profile["signals"]]
        if not thresholds or set(thresholds) != set(names):
            raise ValueError("need a warning/critical threshold for every signal")
        for name in names:
            if not 0 < thresholds[name]["warning"] < thresholds[name]["critical"]:
                raise ValueError(f"signal {name}: need 0 < warning < critical")
        if dedupe_capacity < window_size:
            raise ValueError("dedupe_capacity must cover at least one window")
        self.profile = profile
        self.signals = profile["signals"]
        self.feature_columns = profile["feature_columns"]
        self.model_sha256 = profile["model_sha256"]
        self.window_size = window_size
        self.min_events = min_events
        self.thresholds = {name: dict(thresholds[name]) for name in names}
        self.dedupe_capacity = dedupe_capacity
        self._clock = clock
        self._lock = threading.Lock()
        self._window: deque = deque()
        self._counts = [np.zeros(n_bins(s), dtype=np.int64) for s in self.signals]
        self._recent_ids: OrderedDict = OrderedDict()
        self.totals = {"accepted": 0, "duplicate": 0, "rejected": 0, "model_mismatch": 0}
        self.last_event_wall_time = 0.0

    def _validate(self, event: dict) -> np.ndarray:
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or not 0 < len(event_id) <= 128:
            raise EventRejected("invalid_event_id")
        if event.get("model_sha256") != self.model_sha256:
            raise EventRejected("model_mismatch")
        score = event.get("score")
        if type(score) not in (int, float) or not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise EventRejected("invalid_score")
        features = event.get("features")
        if not isinstance(features, dict) or set(features) != set(self.feature_columns):
            raise EventRejected("feature_contract")
        values = [score]
        for name in self.feature_columns:
            value = features[name]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise EventRejected("invalid_feature")
            values.append(float(value))
        return np.asarray(values, dtype=np.float64)

    def ingest(self, events) -> dict:
        """Count a batch. Returns per-outcome counts for this batch."""
        batch = {"accepted": 0, "duplicate": 0, "rejected": 0, "model_mismatch": 0}
        prepared = []
        for event in events:
            try:
                values = self._validate(event)
                prepared.append((event["event_id"], values))
            except EventRejected as exc:
                batch["model_mismatch" if exc.reason == "model_mismatch" else "rejected"] += 1
        if prepared:
            matrix = np.vstack([values for _, values in prepared])
            binned = np.column_stack([bin_indices(s, matrix[:, j]) for j, s in enumerate(self.signals)])
        with self._lock:
            for (event_id, _), bins in zip(prepared, binned if prepared else ()):
                if event_id in self._recent_ids:
                    batch["duplicate"] += 1
                    continue
                self._recent_ids[event_id] = None
                if len(self._recent_ids) > self.dedupe_capacity:
                    self._recent_ids.popitem(last=False)
                for j, b in enumerate(bins):
                    self._counts[j][b] += 1
                self._window.append(bins)
                if len(self._window) > self.window_size:
                    old = self._window.popleft()
                    for j, b in enumerate(old):
                        self._counts[j][b] -= 1
                batch["accepted"] += 1
            for key, value in batch.items():
                self.totals[key] += value
            if batch["accepted"]:
                self.last_event_wall_time = self._clock()
        return batch

    def level(self, signal: str, psi: float | None) -> str | None:
        if psi is None:
            return None
        if psi >= self.thresholds[signal]["critical"]:
            return "critical"
        if psi >= self.thresholds[signal]["warning"]:
            return "warning"
        return "ok"

    def report(self) -> dict:
        with self._lock:
            filled = len(self._window)
            counts = [c.copy() for c in self._counts]
            totals = dict(self.totals)
            last = self.last_event_wall_time
        ready = filled >= self.min_events
        signals = {}
        for signal, live in zip(self.signals, counts):
            psi = psi_from_counts(signal["reference_counts"], live) if ready else None
            name = signal["name"]
            signals[name] = {"psi": psi, "level": self.level(name, psi), **self.thresholds[name]}
        feature_psi = {k: v["psi"] for k, v in signals.items() if k != "score"}
        # Rank features by how close they are to their own critical threshold, not by raw PSI:
        # slow rolling-window features are noisier, so their thresholds are higher.
        top_feature = (max(feature_psi, key=lambda k: (feature_psi[k] / self.thresholds[k]["critical"], k))
                       if ready else None)
        overall = None
        if ready:
            overall = max((v["level"] for v in signals.values()), key=LEVELS.index)
        return {
            "status": "ready" if ready else "insufficient_data",
            "window_events": filled,
            "window_size": self.window_size,
            "min_events": self.min_events,
            "score_psi": signals["score"]["psi"],
            "score_level": signals["score"]["level"],
            "overall_level": overall,
            "top_feature": top_feature,
            "top_feature_psi": feature_psi[top_feature] if top_feature else None,
            "signals": signals,
            "totals": totals,
            "last_event_wall_time": last,
            "model_sha256": self.model_sha256,
            "profile_sha256": self.profile["content_sha256"],
        }
