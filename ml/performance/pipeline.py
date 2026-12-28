"""Calibrate and gate delayed-label performance monitoring on synthetic streams.

  python -m ml.performance.pipeline build    --workspace .local/performance --jobs 4
  python -m ml.performance.pipeline evaluate --workspace .local/performance \
         --report .local/performance/evaluation.json --markdown .local/performance/evaluation.md

build:    trains the champion recipe, scores the calibration and evaluation streams, measures
          the reference precision/recall as the pooled window statistic on STABLE traffic of
          the calibration seeds only, then replays those seeds and refuses to write a reference
          if the fixed policy would raise a critical alert or too many warnings on them.
evaluate: replays every scenario on the held-out evaluation seeds through the real store
          and evaluator and applies the gate in performance_policy.json. Exit code 1 if it fails.

SYNTHETIC ONLY: numbers describe this repo's generator and an assumed label process.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from .monitor import DAY_MS, HOUR_MS, canonical_sha256, evaluate, load_policy, validate_reference
from .simulate import label_events, oracle_metrics, scenario_labels, score_stream, served, train_champion
from .store import PerformanceStore

METRICS = ("precision", "recall")


# -- streams --------------------------------------------------------------------
def load_streams(workspace: Path, champion: dict, seeds: list[int], events: int, jobs: int) -> dict[int, list[dict]]:
    cache = workspace / "streams"
    cache.mkdir(parents=True, exist_ok=True)
    out, missing = {}, []
    for seed in seeds:
        path = cache / f"seed{seed}-{events}-{champion['model_sha256'][:12]}.json"
        if path.exists():
            out[seed] = json.loads(path.read_text())
        else:
            missing.append(seed)
    if missing:
        # spawn, not fork: the parent has already initialised XGBoost/OpenMP, and forking
        # an initialised OpenMP runtime deadlocks the workers.
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=max(1, jobs), mp_context=context) as pool:
            futures = {seed: pool.submit(score_stream, seed, champion["model_path"], champion["threshold"], events)
                       for seed in missing}
            for seed, future in futures.items():
                out[seed] = future.result()
                path = cache / f"seed{seed}-{events}-{champion['model_sha256'][:12]}.json"
                path.write_text(json.dumps(out[seed]))
    return out


# -- replay ---------------------------------------------------------------------
def replay(stream: list[dict], scenario_name: str, *, seed: int, policy: dict, reference: dict) -> dict:
    """Feed one scenario through the real store and evaluate it at every checkpoint."""
    sim = policy["simulation"]
    scenario = policy["scenarios"][scenario_name]
    change_ms = stream[sim["change_at_event"]]["scored_at_ms"]
    truth = scenario_labels(stream, scenario, seed=seed, name=scenario_name, change_at=sim["change_at_event"])
    labels = label_events(stream, truth, sim, seed=seed,
                          outage_from_ms=change_ms if scenario["kind"] == "analyst_feed_down" else None)
    store = PerformanceStore()
    try:
        store.add_scores(served(stream, sim, reference["model_sha256"]))
        store.add_labels(labels)
        start = stream[sim["deploy_after_event"]]["scored_at_ms"]
        last_ms = stream[-1]["scored_at_ms"]
        end = stream[-1]["scored_at_ms"] + int(policy["metrics"]["recall"]["maturity_days"] * DAY_MS)
        step = int(sim["checkpoint_hours"] * HOUR_MS)
        checkpoints = []
        t = start + step
        while t <= end:
            r = evaluate(store, as_of_ms=t, reference=reference, policy=policy)
            checkpoints.append({
                "as_of_ms": t,
                "days_after_change": (t - change_ms) / DAY_MS,
                **{f"{m}_status": r["metrics"][m]["status"] for m in METRICS},
                **{f"{m}_successes": r["metrics"][m]["successes"] for m in METRICS},
                **{f"{m}_n": r["metrics"][m]["n"] for m in METRICS},
                **{f"{m}_value": r["metrics"][m]["value"] for m in METRICS},
                # After the last event the simulated feed goes quiet by construction; only
                # checkpoints with live traffic can show a genuinely stale label feed.
                "traffic_live": t <= last_ms,
                "analyst_stale": r["label_feeds"]["analyst"]["stale"] and t <= last_ms,
                "analyst_staleness_hours": (None if r["label_feeds"]["analyst"]["staleness_seconds"] is None
                                            else r["label_feeds"]["analyst"]["staleness_seconds"] / 3600),
            })
            t += step
    finally:
        store.close()
    c = sim["change_at_event"]
    d = sim["deploy_after_event"]
    return {"seed": seed, "scenario": scenario_name, "change_ms": change_ms, "labels": len(labels),
            "oracle_before": oracle_metrics(stream, truth, d, c),
            "oracle_after": oracle_metrics(stream, truth, c, len(stream)),
            "checkpoints": checkpoints}


def summarise(run: dict) -> dict:
    cps = run["checkpoints"]
    out = {"seed": run["seed"], "scenario": run["scenario"], "checkpoints": len(cps),
           "oracle_before": run["oracle_before"], "oracle_after": run["oracle_after"]}
    for m in METRICS:
        statuses = [cp[f"{m}_status"] for cp in cps]
        out[f"{m}_critical"] = statuses.count("critical")
        out[f"{m}_warning"] = statuses.count("warning")
        out[f"{m}_measured"] = sum(s != "insufficient" for s in statuses)
        after = [cp for cp in cps if cp["days_after_change"] >= 0]
        first = next((cp for cp in after if cp[f"{m}_status"] == "critical"), None)
        out[f"{m}_detected_after_days"] = None if first is None else first["days_after_change"]
        first_insufficient = next((cp for cp in after if cp[f"{m}_status"] == "insufficient"), None)
        out[f"{m}_insufficient_after_days"] = (None if first_insufficient is None
                                               else first_insufficient["days_after_change"])
        out[f"{m}_critical_before_change"] = sum(
            1 for cp in cps if cp["days_after_change"] < 0 and cp[f"{m}_status"] == "critical")
    out["stale"] = sum(cp["analyst_stale"] for cp in cps)
    stale_after = next((cp for cp in cps if cp["days_after_change"] >= 0 and cp["analyst_stale"]), None)
    out["stale_after_hours"] = None if stale_after is None else stale_after["days_after_change"] * 24
    hours = [cp["analyst_staleness_hours"] for cp in cps
             if cp["traffic_live"] and cp["analyst_staleness_hours"] is not None]
    out["max_staleness_hours"] = max(hours) if hours else None
    return out


# -- gate -----------------------------------------------------------------------
def detection_bound_days(policy: dict, metric: str) -> float:
    spec = policy["metrics"][metric]
    return float(spec["maturity_days"] + spec["window_days"])


def check_gate(summaries: list[dict], policy: dict) -> dict:
    """Pure gate over per-seed summaries. Returns {"passed", "failures", "checks"}."""
    gate, failures, checks = policy["gate"], [], []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"check": name, "passed": bool(ok), "detail": detail})
        if not ok:
            failures.append(f"{name}: {detail}")

    by = {}
    for s in summaries:
        by.setdefault(s["scenario"], []).append(s)
    for name, spec in policy["scenarios"].items():
        if spec["gated"] and not by.get(name):
            check(f"{name} present", False, "no runs for a gated scenario")

    stable = by.get("stable", [])
    if stable:
        crit = sum(s[f"{m}_critical"] for s in stable for m in METRICS)
        warn = sum(s[f"{m}_warning"] for s in stable for m in METRICS)
        measured = sum(s[f"{m}_measured"] for s in stable for m in METRICS)
        rate = warn / measured if measured else 1.0
        stale = sum(s["stale"] for s in stable)
        check("stable: no critical", crit <= gate["stable_max_critical"], f"{crit} critical metric-checkpoints")
        check("stable: warning rate", rate <= gate["stable_max_warning_rate"],
              f"{warn}/{measured} = {rate:.4f} (limit {gate['stable_max_warning_rate']})")
        check("stable: label feed never stale", stale <= gate["stable_max_stale"], f"{stale} stale checkpoints")
        check("stable: metrics were actually measured", measured > 0, f"{measured} measured metric-checkpoints")

    targets = {"fraud_to_legit": "precision", "legit_to_fraud": "recall"}
    for name, spec in policy["scenarios"].items():
        if not spec["gated"] or spec["kind"] not in targets:
            continue
        metric = targets[spec["kind"]]
        bound = detection_bound_days(policy, metric)
        runs = by.get(name, [])
        delays = [s[f"{metric}_detected_after_days"] for s in runs]
        detected = [d for d in delays if d is not None]
        early = sum(s[f"{metric}_critical_before_change"] for s in runs)
        check(f"{name}: {metric} detected on every seed", runs and len(detected) == len(runs),
              f"{len(detected)}/{len(runs)} seeds")
        check(f"{name}: within {bound:g} days", bool(detected) and max(detected) <= bound,
              f"worst {max(detected):.0f} days" if detected else "never detected")
        check(f"{name}: no {metric} critical before the change", early == 0, f"{early} early criticals")

    for name, spec in policy["scenarios"].items():
        if not spec["gated"] or spec["kind"] != "analyst_feed_down":
            continue
        runs = by.get(name, [])
        crit = sum(s[f"{m}_critical"] for s in runs for m in METRICS)
        stale = [s["stale_after_hours"] for s in runs]
        bound_h = gate["outage_stale_bound_hours"]
        unmeasurable = [s["precision_insufficient_after_days"] for s in runs]
        p_bound = detection_bound_days(policy, "precision")
        check(f"{name}: no false performance alert", crit == 0, f"{crit} critical metric-checkpoints")
        check(f"{name}: stale feed detected on every seed within {bound_h} h",
              bool(runs) and all(h is not None and h <= bound_h for h in stale),
              ", ".join("never" if h is None else f"{h:.0f} h" for h in stale) or "no runs")
        check(f"{name}: precision reported unmeasurable within {p_bound:g} days",
              bool(runs) and all(d is not None and d <= p_bound for d in unmeasurable),
              ", ".join("never" if d is None else f"{d:.0f} d" for d in unmeasurable) or "no runs")
    return {"passed": not failures, "failures": failures, "checks": checks}


# -- commands -------------------------------------------------------------------
def build(workspace: Path, policy: dict, jobs: int) -> dict:
    sim = policy["simulation"]
    if set(sim["calibration_seeds"]) & set(sim["evaluation_seeds"]):
        raise ValueError("calibration and evaluation seeds must be disjoint")
    champion = train_champion(workspace)
    print(f"champion {champion['model_sha256'][:12]} threshold {champion['threshold']:.4f}", flush=True)
    streams = load_streams(workspace, champion, sim["calibration_seeds"] + sim["evaluation_seeds"],
                           sim["stream_events"], jobs)
    placeholder = {"model_sha256": champion["model_sha256"], "precision": 1.0, "recall": 1.0}
    pooled = {m: [0, 0] for m in METRICS}
    for seed in sim["calibration_seeds"]:
        run = replay(streams[seed], "stable", seed=seed, policy=policy, reference=placeholder)
        for cp in run["checkpoints"]:
            for m in METRICS:
                if cp[f"{m}_status"] != "insufficient":  # same eligibility rule as live alerting
                    pooled[m][0] += cp[f"{m}_successes"]
                    pooled[m][1] += cp[f"{m}_n"]
    if not all(n for _, n in pooled.values()):
        raise RuntimeError("calibration produced no measurable windows")
    reference = {
        "scope": "SYNTHETIC ONLY: pooled window statistic on stable calibration traffic",
        "model_sha256": champion["model_sha256"],
        "threshold": champion["threshold"],
        "policy_sha256": canonical_sha256(policy),
        "calibration_seeds": sim["calibration_seeds"],
        "precision": pooled["precision"][0] / pooled["precision"][1],
        "recall": pooled["recall"][0] / pooled["recall"][1],
        "pooled_counts": {m: {"successes": k, "n": n} for m, (k, n) in pooled.items()},
    }
    reference["content_sha256"] = canonical_sha256(reference)
    validate_reference(reference, policy)

    # The fixed policy must be quiet on the traffic it was calibrated on.
    cal = [summarise(replay(streams[s], "stable", seed=s, policy=policy, reference=reference))
           for s in sim["calibration_seeds"]]
    crit = sum(s[f"{m}_critical"] for s in cal for m in METRICS)
    warn = sum(s[f"{m}_warning"] for s in cal for m in METRICS)
    measured = sum(s[f"{m}_measured"] for s in cal for m in METRICS)
    stale = sum(s["stale"] for s in cal)
    calibration = {"critical": crit, "warning": warn, "measured": measured, "stale": stale,
                   "warning_rate": warn / measured if measured else None,
                   "max_staleness_hours": max(s["max_staleness_hours"] or 0 for s in cal)}
    # Design-time check of the whole gate (quietness AND power) on calibration seeds only.
    # The evaluation seeds are then a confirmation, never a tuning set.
    design = cal + [summarise(replay(streams[s], name, seed=s, policy=policy, reference=reference))
                    for s in sim["calibration_seeds"] for name in policy["scenarios"] if name != "stable"]
    design_gate = check_gate(design, policy)
    build_report = {"champion": champion, "reference": reference, "calibration_check": calibration,
                    "calibration_gate": design_gate}
    (workspace / "build.json").write_text(json.dumps(build_report, indent=2) + "\n")
    print(json.dumps({"reference_precision": reference["precision"], "reference_recall": reference["recall"],
                      **calibration, "calibration_gate_passed": design_gate["passed"],
                      "calibration_gate_failures": design_gate["failures"]}, indent=2), flush=True)
    if crit or stale or calibration["warning_rate"] > policy["gate"]["stable_max_warning_rate"]:
        raise SystemExit("policy is not quiet on stable calibration traffic; revise the policy, "
                         "not the evaluation seeds")
    if not design_gate["passed"]:
        raise SystemExit("policy fails the gate on calibration seeds; revise the policy before evaluating")
    (workspace / "reference.json").write_text(json.dumps(reference, indent=2) + "\n")
    return build_report


def run_evaluation(workspace: Path, policy: dict, jobs: int) -> dict:
    reference = json.loads((workspace / "reference.json").read_text())
    validate_reference(reference, policy)
    champion = json.loads((workspace / "champion.json").read_text())
    if champion["model_sha256"] != reference["model_sha256"]:
        raise ValueError("reference was calibrated for a different champion model")
    sim = policy["simulation"]
    streams = load_streams(workspace, champion, sim["evaluation_seeds"], sim["stream_events"], jobs)
    summaries = []
    for seed in sim["evaluation_seeds"]:
        for name in policy["scenarios"]:
            summaries.append(summarise(replay(streams[seed], name, seed=seed, policy=policy, reference=reference)))
    gate = check_gate(summaries, policy)
    return {"reference": {k: reference[k] for k in ("precision", "recall", "model_sha256", "content_sha256")},
            "evaluation_seeds": sim["evaluation_seeds"], "summaries": summaries, "gate": gate}


def _fmt(v, spec=".3f"):
    return "n/a" if v is None else format(v, spec)


def markdown(result: dict, policy: dict) -> str:
    ref = result["reference"]
    gate = result["gate"]
    lines = [f"### Delayed-label performance gate: {'PASSED' if gate['passed'] else 'FAILED'}", "",
             f"Reference (stable calibration seeds, disjoint from these): precision **{ref['precision']:.3f}**, "
             f"recall **{ref['recall']:.3f}**. Held-out seeds {result['evaluation_seeds']}. Synthetic data only.", "",
             "| Scenario | True precision before → after | True recall before → after | Precision alert (days after change) "
             "| Recall alert (days after change) | Criticals before change | Stale feed (h after change) |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    by = {}
    for s in result["summaries"]:
        by.setdefault(s["scenario"], []).append(s)
    for name, runs in by.items():
        def pooled(key, metric, runs=runs):
            tp = sum(r[key]["true_positive"] for r in runs)
            other = sum(r[key]["false_positive" if metric == "precision" else "false_negative"] for r in runs)
            return tp / (tp + other) if tp + other else None

        def delays(metric, runs=runs):
            d = [r[f"{metric}_detected_after_days"] for r in runs]
            hit = [x for x in d if x is not None]
            return f"{len(hit)}/{len(d)}" + (f", worst {max(hit):.0f}" if hit else "")

        early = sum(r["precision_critical_before_change"] + r["recall_critical_before_change"] for r in runs)
        stale = [r["stale_after_hours"] for r in runs]
        stale_txt = ("none" if all(h is None for h in stale)
                     else ", ".join("never" if h is None else f"{h:.0f}" for h in stale))
        gated = "" if policy["scenarios"][name]["gated"] else " (not gated)"
        lines.append(
            f"| {name}{gated} | {_fmt(pooled('oracle_before', 'precision'))} → {_fmt(pooled('oracle_after', 'precision'))} "
            f"| {_fmt(pooled('oracle_before', 'recall'))} → {_fmt(pooled('oracle_after', 'recall'))} "
            f"| {delays('precision')} | {delays('recall')} | {early} | {stale_txt} |")
    stable = by.get("stable", [])
    if stable:
        measured = sum(r["precision_measured"] + r["recall_measured"] for r in stable)
        warn = sum(r["precision_warning"] + r["recall_warning"] for r in stable)
        crit = sum(r["precision_critical"] + r["recall_critical"] for r in stable)
        lines += ["", f"Stable traffic: **{crit}** critical and **{warn}** warning in **{measured}** measured "
                      f"metric-checkpoints ({_fmt(warn / measured if measured else None, '.2%')} warning rate)."]
    lines += ["", "<details><summary>Gate checks</summary>", "", "| Check | Result | Detail |", "| --- | --- | --- |"]
    lines += [f"| {c['check']} | {'pass' if c['passed'] else 'FAIL'} | {c['detail']} |" for c in gate["checks"]]
    lines += ["", "</details>"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "evaluate"):
        p = sub.add_parser(name)
        p.add_argument("--workspace", type=Path, required=True)
        p.add_argument("--jobs", type=int, default=4)
        p.add_argument("--policy", type=Path, default=None)
        if name == "evaluate":
            p.add_argument("--report", type=Path)
            p.add_argument("--markdown", type=Path)
    args = parser.parse_args(argv)
    policy = load_policy(args.policy) if args.policy else load_policy()
    if args.command == "build":
        build(args.workspace, policy, args.jobs)
        return 0
    result = run_evaluation(args.workspace, policy, args.jobs)
    text = markdown(result, policy)
    print(text, flush=True)
    if args.report:
        args.report.write_text(json.dumps(result, indent=2) + "\n")
    if args.markdown:
        args.markdown.write_text(text)
    for failure in result["gate"]["failures"]:
        print(f"GATE FAILURE: {failure}", file=sys.stderr)
    return 0 if result["gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
