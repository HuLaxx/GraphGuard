"""Delayed-label performance evaluation: precision and recall on mature windows.

Why two windows: analyst verdicts on flagged transactions arrive within hours, so
precision is measurable after a few days. Missed fraud is only discovered through
chargebacks, weeks later, so recall can only be measured on transactions old enough
for most chargebacks to have arrived. Each metric therefore looks at its own window
ending ``maturity_days`` before the evaluation time.

Why Wilson bounds: windows hold tens of cases, not thousands. Alerting on the point
estimate would page on noise. The decision is a one-sided test: is the window's
upper confidence bound below the reference minus a tolerance margin?

Known limits (documented, asserted in tests where possible):
- unlabelled approved transactions are treated as legitimate, so recall is biased up
  by missed chargebacks; the reference is measured through the same label process,
  so the comparison is consistent, but the absolute value is optimistic;
- flagged transactions without a verdict are left out of both metrics; when too many
  are missing the metric is INSUFFICIENT rather than silently biased.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from .store import PerformanceStore, WindowCounts

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
POLICY_PATH = Path(__file__).with_name("performance_policy.json")
STATUS_CODE = {"insufficient": -1, "ok": 0, "warning": 1, "critical": 2}


def load_policy(path: Path = POLICY_PATH) -> dict:
    policy = json.loads(Path(path).read_text())
    for key in ("metrics", "min_flagged_label_coverage", "z_warning", "z_critical", "margin",
                "label_staleness_hours", "simulation", "scenarios", "gate"):
        if key not in policy:
            raise ValueError(f"performance policy missing {key!r}")
    if not 0 < policy["z_warning"] < policy["z_critical"]:
        raise ValueError("z_warning must be positive and below z_critical")
    for name in ("precision", "recall"):
        spec = policy["metrics"][name]
        if spec["window_days"] <= 0 or spec["maturity_days"] < 0 or spec["min_labelled"] < 1:
            raise ValueError(f"invalid window for {name}")
    # A window read before its labels can arrive measures the label delay, not the model.
    # (The first gate run used a 30-day recall maturity against chargebacks of up to 45 days
    # and detected a recall collapse late; see docs/MODEL_PERFORMANCE_MONITORING.md.)
    sim = policy["simulation"]
    if policy["metrics"]["recall"]["maturity_days"] < sim["chargeback_delay_days"][1]:
        raise ValueError("recall maturity_days must cover the longest assumed chargeback delay")
    if policy["metrics"]["precision"]["maturity_days"] * 24 < sim["analyst_delay_hours"][1]:
        raise ValueError("precision maturity_days must cover the longest assumed analyst delay")
    return policy


def canonical_sha256(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def wilson_interval(successes: int, n: int, z: float) -> tuple[float, float]:
    """Wilson score interval; (0, 1) when there is no data."""
    if n <= 0:
        return 0.0, 1.0
    if not 0 <= successes <= n:
        raise ValueError("successes must be within [0, n]")
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    # The exact bounds at the edges are 0 and 1; avoid 0.9999999999999999 from rounding.
    lower = 0.0 if successes == 0 else max(0.0, centre - half)
    upper = 1.0 if successes == n else min(1.0, centre + half)
    return lower, upper


def classify(successes: int, n: int, reference: float, policy: dict, *, min_labelled: int,
             coverage: float | None) -> dict:
    """Status of one metric window against its reference value."""
    floor = reference - policy["margin"]
    value = successes / n if n else None
    _, upper_warning = wilson_interval(successes, n, policy["z_warning"])
    _, upper_critical = wilson_interval(successes, n, policy["z_critical"])
    if n < min_labelled:
        status, reason = "insufficient", f"{n} labelled cases < {min_labelled}"
    elif coverage is None or coverage < policy["min_flagged_label_coverage"]:
        shown = "no flagged cases" if coverage is None else f"{coverage:.2f}"
        status, reason = "insufficient", f"flagged-label coverage {shown} < {policy['min_flagged_label_coverage']}"
    elif upper_critical < floor:
        status, reason = "critical", f"99.5% upper bound {upper_critical:.3f} < floor {floor:.3f}"
    elif upper_warning < floor:
        status, reason = "warning", f"95% upper bound {upper_warning:.3f} < floor {floor:.3f}"
    else:
        status, reason = "ok", f"95% upper bound {upper_warning:.3f} >= floor {floor:.3f}"
    return {"status": status, "status_code": STATUS_CODE[status], "reason": reason, "value": value,
            "successes": successes, "n": n, "reference": reference, "floor": floor,
            "upper_warning": upper_warning, "upper_critical": upper_critical}


def window_bounds(as_of_ms: int, spec: dict) -> tuple[int, int]:
    hi = as_of_ms - int(spec["maturity_days"] * DAY_MS)
    return hi - int(spec["window_days"] * DAY_MS), hi


def evaluate(store: PerformanceStore, *, as_of_ms: int, reference: dict, policy: dict) -> dict:
    """Full performance report as of ``as_of_ms``. Pure function of the stored history."""
    model = reference["model_sha256"]
    report: dict = {"as_of_ms": as_of_ms, "model_sha256": model, "metrics": {}, "windows": {}}

    lo, hi = window_bounds(as_of_ms, policy["metrics"]["precision"])
    pw = store.window(lo_ms=lo, hi_ms=hi, as_of_ms=as_of_ms, model_sha256=model)
    report["windows"]["precision"] = _window_dict(pw, lo, hi)
    report["metrics"]["precision"] = classify(
        pw.true_positive, pw.true_positive + pw.false_positive, reference["precision"], policy,
        min_labelled=policy["metrics"]["precision"]["min_labelled"], coverage=pw.flagged_label_coverage)

    lo, hi = window_bounds(as_of_ms, policy["metrics"]["recall"])
    rw = store.window(lo_ms=lo, hi_ms=hi, as_of_ms=as_of_ms, model_sha256=model)
    report["windows"]["recall"] = _window_dict(rw, lo, hi)
    report["metrics"]["recall"] = classify(
        rw.true_positive, rw.true_positive + rw.false_negative, reference["recall"], policy,
        min_labelled=policy["metrics"]["recall"]["min_labelled"], coverage=rw.flagged_label_coverage)

    report["label_feeds"] = {}
    for source, hours in policy["label_staleness_hours"].items():
        last = store.last_label_ms(source, as_of_ms)
        staleness = None if last is None else (as_of_ms - last) / 1000.0
        report["label_feeds"][source] = {
            "last_labelled_at_ms": last, "staleness_seconds": staleness,
            "threshold_seconds": hours * 3600.0,
            "stale": staleness is not None and staleness > hours * 3600.0,
        }
    statuses = [m["status"] for m in report["metrics"].values()]
    report["overall"] = max(statuses, key=lambda s: STATUS_CODE[s])
    return report


def _window_dict(w: WindowCounts, lo: int, hi: int) -> dict:
    return {"from_ms": lo, "to_ms": hi, "events": w.events, "flagged": w.flagged,
            "flagged_labelled": w.flagged_labelled, "flagged_label_coverage": w.flagged_label_coverage,
            "true_positive": w.true_positive, "false_positive": w.false_positive,
            "false_negative": w.false_negative}


def validate_reference(reference: dict, policy: dict) -> None:
    """Refuse a reference that was edited, or calibrated under a different policy."""
    body = {k: v for k, v in reference.items() if k != "content_sha256"}
    if reference.get("content_sha256") != canonical_sha256(body):
        raise ValueError("reference content hash mismatch: the file was edited after calibration")
    if reference.get("policy_sha256") != canonical_sha256(policy):
        raise ValueError("reference was calibrated under a different performance policy")
    for key in ("precision", "recall"):
        if not 0 < float(reference[key]) <= 1:
            raise ValueError(f"reference {key} must be in (0, 1]")
    if len(reference.get("model_sha256", "")) != 64:
        raise ValueError("reference model_sha256 must be a SHA-256 hex digest")
