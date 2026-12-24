"""Build the champion reference profile, emit scored traffic, and run the detection gate.

    python -m ml.drift.pipeline build    --workspace .local/drift
    python -m ml.drift.pipeline traffic  --workspace .local/drift --segments stable:600,fraud_surge:900 --seed 5 --out x.jsonl
    python -m ml.drift.pipeline evaluate --workspace .local/drift --report .local/drift/evaluation.json

The model is the release-gate champion recipe (ml.training.pit_baselines XGBoost,
720 synthetic events, seed 42). The reference profile is built from a separate,
post-warm-up stream of stable traffic scored by that model, so it describes
steady-state served traffic rather than the training rows.

SYNTHETIC ONLY. Detection delays and false-alarm counts describe this
generator and these scenarios; they are not production alerting guarantees.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

from ml.drift.monitor import DriftMonitor
from ml.drift.profile import (
    build_profile, canonical, load_profile, save_profile, sha256_bytes, with_calibration,
)
from ml.drift.traffic import SCENARIOS, feature_matrix, generate_stream, score_events
from ml.training.pit_baselines import (
    FEATURE_COLUMNS, SEED, chronological_split, fit_baselines, make_synthetic_dataset,
    to_xy, validation_threshold,
)

POLICY_PATH = Path(__file__).with_name("drift_policy.json")
MODEL_FILE = "champion_xgboost.json"
PROFILE_FILE = "reference_profile.json"


def load_policy(path: Path = POLICY_PATH) -> dict:
    policy = json.loads(Path(path).read_text())
    for key in ("monitor", "reference", "calibration", "evaluation", "gate"):
        if key not in policy:
            raise ValueError(f"drift policy missing {key!r}")
    return policy


def monitor_from_profile(profile: dict, policy: dict) -> DriftMonitor:
    return DriftMonitor(profile, dedupe_capacity=policy["monitor"]["dedupe_capacity"])


def calibrate_thresholds(profile: dict, model, model_sha: str, policy: dict) -> tuple[dict, dict]:
    """Per-signal thresholds from the null (stable-traffic) PSI distribution.

    Stable streams on calibration seeds, disjoint from every evaluation seed,
    are replayed through a monitor with the serving window. For each signal:
        warning  = max(base warning,  warning_margin  x max stable PSI)
        critical = max(base critical, critical_margin x max stable PSI)
    The base values are the usual PSI rules of thumb (0.1 / 0.25). Rolling
    30-day count features are strongly autocorrelated, so a 500-event window
    of stable traffic can show a PSI above 0.25 on them; a single global
    threshold would page on noise.
    """
    m, cal = policy["monitor"], policy["calibration"]
    # Measurement only: thresholds no PSI can reach, so every checkpoint is recorded as "ok".
    never = {s["name"]: {"warning": 1e9, "critical": 2e9} for s in profile["signals"]}
    null_max = {s["name"]: 0.0 for s in profile["signals"]}
    checkpoints = 0
    for seed in cal["seeds"]:
        events = score_events(model, generate_stream([("stable", cal["events"])], seed=seed), model_sha)
        monitor = DriftMonitor(profile, window_size=m["window_size"], min_events=m["min_events"], thresholds=never)
        for _, report in replay(monitor, events, step=policy["evaluation"]["checkpoint_every"]):
            if report["status"] != "ready":
                continue
            checkpoints += 1
            for name, value in report["signals"].items():
                null_max[name] = max(null_max[name], value["psi"])
    thresholds = {
        name: {
            "warning": round(max(m["base_warning_psi"], cal["warning_margin"] * peak), 6),
            "critical": round(max(m["base_critical_psi"], cal["critical_margin"] * peak), 6),
        }
        for name, peak in null_max.items()
    }
    summary = {"seeds": cal["seeds"], "events_per_seed": cal["events"], "checkpoints": checkpoints,
               "warning_margin": cal["warning_margin"], "critical_margin": cal["critical_margin"],
               "null_max_psi": {k: round(v, 6) for k, v in null_max.items()}}
    return thresholds, summary


def train_champion(workspace: Path, *, count: int = 720, seed: int = SEED):
    """Train the champion recipe; return (model, model_sha256, threshold)."""
    from xgboost import XGBClassifier

    rows = make_synthetic_dataset(count=count, seed=seed)
    splits = chronological_split(rows)
    trained = fit_baselines(splits, seed=seed)
    model = trained["models"]["xgboost"]
    x_val, y_val = to_xy(splits["validation"])
    threshold = validation_threshold(y_val, model.predict_proba(x_val)[:, 1])
    workspace.mkdir(parents=True, exist_ok=True)
    path = workspace / MODEL_FILE
    model.save_model(path)
    reloaded = XGBClassifier()
    reloaded.load_model(path)  # score with exactly what is on disk
    return reloaded, sha256_bytes(path.read_bytes()), float(threshold)


def load_champion(workspace: Path):
    from xgboost import XGBClassifier

    path = workspace / MODEL_FILE
    model = XGBClassifier()
    model.load_model(path)
    return model, sha256_bytes(path.read_bytes())


def build(workspace: Path, policy: dict) -> dict:
    ref = policy["reference"]
    model, model_sha, threshold = train_champion(workspace)
    rows = generate_stream([("stable", ref["events"])], seed=ref["seed"])
    scores = model.predict_proba(feature_matrix(rows))[:, 1]
    base = build_profile(
        scores, feature_matrix(rows), FEATURE_COLUMNS, model_sha256=model_sha, bins=ref["bins"],
        metadata={
            "model_recipe": "ml.training.pit_baselines xgboost, 720 events, seed 42 (release-gate champion recipe)",
            "reference_stream": f"stable scenario, seed {ref['seed']}, {ref['events']} events after a 720-event warm-up",
            "validation_threshold": threshold,
        },
    )
    thresholds, calibration = calibrate_thresholds(base, model, model_sha, policy)
    window = {"window_size": policy["monitor"]["window_size"], "min_events": policy["monitor"]["min_events"]}
    profile = with_calibration(base, monitor=window, thresholds=thresholds, calibration=calibration)
    file_sha = save_profile(profile, workspace / PROFILE_FILE)
    summary = {"model_sha256": model_sha, "profile_content_sha256": profile["content_sha256"],
               "profile_file_sha256": file_sha, "reference_events": profile["reference_events"],
               "validation_threshold": threshold}
    (workspace / "build.json").write_bytes(canonical(summary) + b"\n")
    return summary


def parse_segments(text: str) -> list[tuple[str, int]]:
    segments = []
    for part in text.split(","):
        name, _, count = part.partition(":")
        if name not in SCENARIOS:
            raise ValueError(f"unknown scenario {name!r}")
        segments.append((name, int(count)))
    return segments


def write_traffic(workspace: Path, segments, seed: int, out: Path) -> int:
    model, model_sha = load_champion(workspace)
    events = score_events(model, generate_stream(segments, seed=seed), model_sha)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"".join(canonical(e) + b"\n" for e in events))
    return len(events)


def replay(monitor: DriftMonitor, events: list[dict], *, step: int, start_checking_at: int = 0):
    """Feed events in batches of `step`; yield (events_seen, report) after each batch."""
    for start in range(0, len(events), step):
        monitor.ingest(events[start:start + step])
        seen = start + len(events[start:start + step])
        if seen >= start_checking_at:
            yield seen, monitor.report()


def _first_level(checkpoints, level: str, *, key: str):
    order = {"ok": 0, "warning": 1, "critical": 2}
    for seen, report in checkpoints:
        value = report[key]
        if value is not None and order[value] >= order[level]:
            return seen
    return None


def evaluate(workspace: Path, policy: dict) -> dict:
    profile = load_profile(workspace / PROFILE_FILE)
    model, model_sha = load_champion(workspace)
    if model_sha != profile["model_sha256"]:
        raise RuntimeError("workspace model does not match the reference profile")
    ev = policy["evaluation"]
    step = ev["checkpoint_every"]
    threshold = profile["metadata"]["validation_threshold"]
    started = time.perf_counter()

    stable_runs = []
    for seed in ev["stable_seeds"]:
        events = score_events(model, generate_stream([("stable", ev["stable_events"])], seed=seed), model_sha)
        monitor = monitor_from_profile(profile, policy)
        checkpoints = [(n, r) for n, r in replay(monitor, events, step=step) if r["status"] == "ready"]
        stable_runs.append({
            "seed": seed,
            "checkpoints": len(checkpoints),
            "warning_checkpoints_score": sum(r["score_level"] != "ok" for _, r in checkpoints),
            "critical_checkpoints_score": sum(r["score_level"] == "critical" for _, r in checkpoints),
            "warning_checkpoints_any": sum(r["overall_level"] != "ok" for _, r in checkpoints),
            "critical_checkpoints_any": sum(r["overall_level"] == "critical" for _, r in checkpoints),
            "max_score_psi": max(r["score_psi"] for _, r in checkpoints),
            "max_feature_psi": max(r["top_feature_psi"] for _, r in checkpoints),
        })
    total_checkpoints = sum(r["checkpoints"] for r in stable_runs)

    shift_results = {}
    lead = ev["stable_lead_events"]
    for scenario in ev["shift_scenarios"]:
        runs = []
        for seed in ev["shift_seeds"]:
            rows = generate_stream([("stable", lead), (scenario, ev["shift_events"])], seed=seed)
            events = score_events(model, rows, model_sha)
            monitor = monitor_from_profile(profile, policy)
            checkpoints = list(replay(monitor, events, step=step))
            before = [(n, r) for n, r in checkpoints if n <= lead and r["status"] == "ready"]
            after = [(n - lead, r) for n, r in checkpoints if n > lead]
            score_delay = _first_level(after, "critical", key="score_level")
            any_delay = _first_level(after, "critical", key="overall_level")
            final = checkpoints[-1][1]
            shifted = [row for row in rows[lead:]]
            y = np.asarray([row["synthetic_label"] for row in shifted])
            p = model.predict_proba(feature_matrix(shifted))[:, 1]
            positives = y == 1
            runs.append({
                "seed": seed,
                "pre_shift_critical_checkpoints": sum(r["overall_level"] == "critical" for _, r in before),
                "score_critical_after_events": score_delay,
                "any_signal_critical_after_events": any_delay,
                "final_score_psi": final["score_psi"],
                "final_top_feature": final["top_feature"],
                "final_top_feature_psi": final["top_feature_psi"],
                "shifted_alert_rate": float((p > threshold).mean()),
                "shifted_recall_at_threshold": float((p[positives] > threshold).mean()) if positives.any() else None,
            })
        delays = [r["any_signal_critical_after_events"] for r in runs]
        detected = [d for d in delays if d is not None]
        shift_results[scenario] = {
            "runs": runs,
            "detected_runs": len(detected),
            "median_any_signal_delay_events": statistics.median(detected) if detected else None,
            "max_any_signal_delay_events": max(detected) if detected else None,
            "top_features": sorted({r["final_top_feature"] for r in runs}),
        }

    # Reference behaviour of the same model on stable traffic, for the concept-drift comparison.
    stable_rows = generate_stream([("stable", ev["shift_events"])], seed=ev["shift_seeds"][0])
    y = np.asarray([row["synthetic_label"] for row in stable_rows])
    p = model.predict_proba(feature_matrix(stable_rows))[:, 1]
    stable_recall = float((p[y == 1] > threshold).mean())

    report = {
        "scope": "SYNTHETIC ONLY: seeded generator and scenarios, not production alerting guarantees",
        "model_sha256": model_sha,
        "profile_content_sha256": profile["content_sha256"],
        "monitor": profile["monitor"],
        "thresholds": profile["thresholds"],
        "evaluation": ev,
        "stable": {
            "runs": stable_runs,
            "total_checkpoints": total_checkpoints,
            "critical_checkpoints_any": sum(r["critical_checkpoints_any"] for r in stable_runs),
            "warning_checkpoints_any": sum(r["warning_checkpoints_any"] for r in stable_runs),
            "warning_rate_any": sum(r["warning_checkpoints_any"] for r in stable_runs) / total_checkpoints,
            "max_score_psi": max(r["max_score_psi"] for r in stable_runs),
            "max_feature_psi": max(r["max_feature_psi"] for r in stable_runs),
            "stable_recall_at_threshold": stable_recall,
        },
        "shifts": shift_results,
        "elapsed_seconds": round(time.perf_counter() - started, 2),
    }
    report["gate"] = check_gate(report, policy)
    return report


def check_gate(report: dict, policy: dict) -> dict:
    gate = policy["gate"]
    checks = []

    def add(name, value, rule, limit, passed):
        checks.append({"check": name, "value": value, "rule": rule, "limit": limit, "passed": bool(passed)})

    stable = report["stable"]
    add("stable critical checkpoints (any signal)", stable["critical_checkpoints_any"], "<=",
        gate["max_stable_critical_checkpoints"],
        stable["critical_checkpoints_any"] <= gate["max_stable_critical_checkpoints"])
    add("stable warning rate (any signal)", round(stable["warning_rate_any"], 4), "<=",
        gate["max_stable_warning_rate"], stable["warning_rate_any"] <= gate["max_stable_warning_rate"])
    limit = int(gate["max_detection_delay_windows"] * report["monitor"]["window_size"])
    for scenario in gate["must_detect"]:
        result = report["shifts"][scenario]
        n = len(result["runs"])
        worst = result["max_any_signal_delay_events"]
        ok = result["detected_runs"] == n and worst is not None and worst <= limit
        add(f"{scenario}: critical in every seed, worst delay (events)", worst, "<=", limit, ok)
    for scenario in gate.get("documented_blind_spots", []):
        result = report["shifts"][scenario]
        ok = result["detected_runs"] == 0
        add(f"{scenario}: label-only drift stays invisible to PSI (documented blind spot)",
            result["detected_runs"], "==", 0, ok)
    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def markdown(report: dict) -> str:
    gate = report["gate"]
    lines = [f"### Drift detection gate: {'PASSED' if gate['passed'] else 'FAILED'}", "",
             "| Check | Value | Rule | Limit | Result |", "| --- | --- | --- | --- | --- |"]
    for c in gate["checks"]:
        lines.append(f"| {c['check']} | {c['value']} | {c['rule']} | {c['limit']} | {'pass' if c['passed'] else 'FAIL'} |")
    s = report["stable"]
    lines += ["", f"Stable traffic: {s['total_checkpoints']} checkpoints over {len(s['runs'])} seeds, "
              f"max score PSI {s['max_score_psi']:.4f}, max feature PSI {s['max_feature_psi']:.4f}, "
              f"warning rate {s['warning_rate_any']:.4f}.", "",
              "| Scenario | Detected seeds | Median / max delay (events) | Top feature(s) | Recall at threshold |",
              "| --- | --- | --- | --- | --- |"]
    for name, r in report["shifts"].items():
        recalls = [x["shifted_recall_at_threshold"] for x in r["runs"] if x["shifted_recall_at_threshold"] is not None]
        lines.append(f"| {name} | {r['detected_runs']}/{len(r['runs'])} | {r['median_any_signal_delay_events']} / "
                     f"{r['max_any_signal_delay_events']} | {', '.join(r['top_features'])} | "
                     f"{statistics.mean(recalls):.3f} |")
    lines.append(f"\nStable recall at the same threshold: {s['stable_recall_at_threshold']:.3f}. Synthetic data only.")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "traffic", "evaluate"):
        p = sub.add_parser(name)
        p.add_argument("--workspace", type=Path, default=Path(".local/drift"))
        p.add_argument("--policy", type=Path, default=POLICY_PATH)
        if name == "traffic":
            p.add_argument("--segments", required=True)
            p.add_argument("--seed", type=int, required=True)
            p.add_argument("--out", type=Path, required=True)
        if name == "evaluate":
            p.add_argument("--report", type=Path, required=True)
            p.add_argument("--markdown", type=Path)
    args = parser.parse_args(argv)
    policy = load_policy(args.policy)
    if args.command == "build":
        print(json.dumps(build(args.workspace, policy), indent=2, sort_keys=True))
        return 0
    if args.command == "traffic":
        n = write_traffic(args.workspace, parse_segments(args.segments), args.seed, args.out)
        print(json.dumps({"events": n, "out": str(args.out)}))
        return 0
    report = evaluate(args.workspace, policy)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    text = markdown(report)
    if args.markdown:
        args.markdown.write_text(text)
    print(text)
    return 0 if report["gate"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
