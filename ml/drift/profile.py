"""Reference profiles and the population stability index (PSI).

A profile stores, for the model score and for each model feature, quantile bin
edges and the reference count in each bin. Live values are binned with the
same edges, so the reference data itself never has to be shipped to the
monitor.

Bins for one signal with interior edges e_0 < ... < e_{m-1}:

    bin 0      x < reference minimum      (underflow, always empty in the reference)
    bin 1      reference minimum <= x <= e_0
    bin j+1    e_{j-1} < x <= e_j
    bin m+1    x > e_{m-1}

The underflow bin exists so that values below anything seen in the reference
(for example a count feature that drops to zero) still move the PSI.
Proportions are smoothed with a 0.5 pseudocount per bin, as in the offline
report (ml/monitoring/synthetic_calibration_drift.py).
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np

PROFILE_VERSION = "live-drift-v1"
PSEUDOCOUNT = 0.5
DEFAULT_BINS = 10


def canonical(data) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _finite_1d(values) -> np.ndarray:
    array = np.asarray(values, dtype=np.float64)
    if array.ndim != 1 or len(array) == 0:
        raise ValueError("signal values must be a non-empty 1D array")
    if not np.isfinite(array).all():
        raise ValueError("signal values must be finite")
    return array


def build_signal(name: str, values, *, bins: int = DEFAULT_BINS) -> dict:
    """Quantile-binned reference for one signal."""
    if bins < 2:
        raise ValueError("bins must be >= 2")
    array = _finite_1d(values)
    # inverted_cdf keeps every edge an observed value, so discrete counts are not split mid-gap.
    interior = np.quantile(array, np.linspace(0.0, 1.0, bins + 1)[1:-1], method="inverted_cdf")
    edges = np.unique(interior)
    minimum = float(array.min())
    signal = {"name": name, "minimum": minimum, "edges": [float(e) for e in edges]}
    signal["reference_counts"] = bin_counts(signal, array).tolist()
    return signal


def bin_indices(signal: dict, values) -> np.ndarray:
    array = np.asarray(values, dtype=np.float64)
    edges = np.asarray(signal["edges"], dtype=np.float64)
    index = 1 + np.searchsorted(edges, array, side="left")
    return np.where(array < signal["minimum"], 0, index).astype(np.int64)


def n_bins(signal: dict) -> int:
    return len(signal["edges"]) + 2


def bin_counts(signal: dict, values) -> np.ndarray:
    return np.bincount(bin_indices(signal, values), minlength=n_bins(signal)).astype(np.int64)


def psi_from_counts(reference_counts, live_counts) -> float:
    ref = np.asarray(reference_counts, dtype=np.float64)
    cur = np.asarray(live_counts, dtype=np.float64)
    if ref.shape != cur.shape or ref.ndim != 1:
        raise ValueError("count vectors must have the same 1D shape")
    if ref.sum() <= 0 or cur.sum() <= 0:
        raise ValueError("both count vectors need at least one observation")
    k = len(ref)
    a = (ref + PSEUDOCOUNT) / (ref.sum() + PSEUDOCOUNT * k)
    b = (cur + PSEUDOCOUNT) / (cur.sum() + PSEUDOCOUNT * k)
    return float(np.sum((b - a) * np.log(b / a)))


def build_profile(scores, feature_matrix, feature_columns, *, model_sha256: str,
                  bins: int = DEFAULT_BINS, metadata: dict | None = None,
                  monitor: dict | None = None, thresholds: dict | None = None,
                  calibration: dict | None = None) -> dict:
    """Profile of reference traffic.

    `monitor` (window_size, min_events) and per-signal `thresholds`
    ({signal: {"warning": x, "critical": y}}) are part of the hashed content,
    because a threshold is only meaningful for the window it was calibrated on.
    A profile without them is a calibration input, not something to serve.
    """
    scores = _finite_1d(scores)
    if ((scores < 0) | (scores > 1)).any():
        raise ValueError("scores must be probabilities in [0, 1]")
    matrix = np.asarray(feature_matrix, dtype=np.float64)
    if matrix.shape != (len(scores), len(feature_columns)):
        raise ValueError("feature matrix must be (events, features)")
    if len(model_sha256) != 64:
        raise ValueError("model_sha256 must be a hex SHA-256")
    signals = [build_signal("score", scores, bins=bins)]
    signals += [build_signal(name, matrix[:, j], bins=bins) for j, name in enumerate(feature_columns)]
    body = {
        "profile_version": PROFILE_VERSION,
        "scope": "SYNTHETIC ONLY: reference traffic from the repo's seeded generator",
        "model_sha256": model_sha256,
        "feature_columns": list(feature_columns),
        "reference_events": int(len(scores)),
        "bins_requested": bins,
        "signals": signals,
        "metadata": metadata or {},
        "monitor": monitor,
        "thresholds": thresholds,
        "calibration": calibration,
    }
    return {**body, "content_sha256": sha256_bytes(canonical(body))}


def with_calibration(profile: dict, *, monitor: dict, thresholds: dict, calibration: dict) -> dict:
    body = {k: v for k, v in profile.items() if k != "content_sha256"}
    body.update(monitor=monitor, thresholds=thresholds, calibration=calibration)
    return {**body, "content_sha256": sha256_bytes(canonical(body))}


def verify_servable(profile: dict) -> dict:
    """A servable profile also carries its window and calibrated per-signal thresholds."""
    verify_profile(profile)
    monitor = profile.get("monitor") or {}
    window, minimum = monitor.get("window_size"), monitor.get("min_events")
    if type(window) is not int or type(minimum) is not int or not 0 < minimum <= window:
        raise ValueError("profile monitor window is missing or invalid")
    thresholds = profile.get("thresholds") or {}
    if set(thresholds) != {s["name"] for s in profile["signals"]}:
        raise ValueError("profile needs a threshold pair for every signal")
    for name, pair in thresholds.items():
        warning, critical = pair.get("warning"), pair.get("critical")
        if not all(type(v) is float and math.isfinite(v) for v in (warning, critical)) or not 0 < warning < critical:
            raise ValueError(f"signal {name}: thresholds must satisfy 0 < warning < critical")
    return profile


def verify_profile(profile: dict) -> dict:
    """Fail closed on a tampered or malformed profile."""
    body = {k: v for k, v in profile.items() if k != "content_sha256"}
    if profile.get("profile_version") != PROFILE_VERSION:
        raise ValueError("unsupported profile version")
    if sha256_bytes(canonical(body)) != profile.get("content_sha256"):
        raise ValueError("profile content hash mismatch")
    names = [s["name"] for s in profile["signals"]]
    if names != ["score", *profile["feature_columns"]]:
        raise ValueError("profile signals do not match its feature columns")
    for signal in profile["signals"]:
        edges = signal["edges"]
        if any(not math.isfinite(e) for e in edges) or edges != sorted(set(edges)):
            raise ValueError(f"signal {signal['name']}: edges must be finite and strictly increasing")
        counts = signal["reference_counts"]
        if len(counts) != n_bins(signal) or sum(counts) != profile["reference_events"] or counts[0] != 0:
            raise ValueError(f"signal {signal['name']}: reference counts are inconsistent")
    return profile


def save_profile(profile: dict, path: Path) -> str:
    data = canonical(verify_profile(profile)) + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return sha256_bytes(data)


def load_profile(path: Path, *, expected_file_sha256: str | None = None, servable: bool = True) -> dict:
    data = Path(path).read_bytes()
    if expected_file_sha256 and sha256_bytes(data) != expected_file_sha256:
        raise ValueError("profile file hash does not match the pinned value")
    profile = json.loads(data)
    return verify_servable(profile) if servable else verify_profile(profile)
