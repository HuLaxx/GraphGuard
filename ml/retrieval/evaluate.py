"""Evaluate similar-case retrieval on Qdrant and enforce the release gate.

    python -m ml.retrieval.evaluate --qdrant-url http://127.0.0.1:6333 \
        --report-dir .local/retrieval --embedder-out .local/retrieval/embedder.json

Without ``--qdrant-url`` an in-process Qdrant (local mode, exact search only) is
used, which is enough for unit tests but says nothing about HNSW.

For each embedder (unweighted baseline and the learned ring metric) it:
1. fits on training rings only, embeds the held-out cases, and upserts them
   twice (the second upsert must not change the point count: idempotency);
2. runs every point-in-time query through Qdrant (approximate, HNSW) and
   through an exact numpy index with the same filter;
3. reports recall@5/@k, MRR, nDCG@k, typology precision@k, ANN-vs-exact
   overlap@k, point-in-time violations, and Qdrant query latency;
4. re-runs the queries with the point-in-time filter switched off, to show
   how many future cases a naive search would leak.

The learned embedder must pass ``retrieval_policy.json``; exit code 1 otherwise.
SYNTHETIC data only: none of these numbers describe real fraud.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import platform
import sys
import time

import numpy as np
from qdrant_client import QdrantClient

from ml.retrieval import metrics as M
from ml.retrieval.embedding import LinearCaseEmbedder, fit_ring_discriminant, fit_standardized
from ml.retrieval.store import ExactCaseIndex, QdrantCaseStore
from ml.retrieval.synthetic_cases import (
    CaseSplit, GENERATOR_VERSION, dataset_fingerprint, generate_cases, split_cases,
)

POLICY_PATH = Path(__file__).with_name("retrieval_policy.json")
DEFAULT_PREFIX = "graphguard-cases"


def load_policy(path: str | Path = POLICY_PATH) -> dict:
    return json.loads(Path(path).read_text())


def build_split(seed: int = 42) -> tuple[list, CaseSplit]:
    cases = generate_cases(seed=seed)
    return cases, split_cases(cases, seed=seed)


def evaluate_embedder(client: QdrantClient, embedder: LinearCaseEmbedder, split: CaseSplit, *,
                      collection: str, k: int, hnsw_ef: int = 128) -> dict:
    index_cases = list(split.index)
    vectors = embedder.embed_cases(index_cases)
    store = QdrantCaseStore(client, collection)
    store.recreate(embedder.dim)
    first = store.upsert(index_cases, vectors, embedder_sha256=embedder.sha256)
    count_after_first = store.count()
    store.upsert(index_cases, vectors, embedder_sha256=embedder.sha256)
    count_after_second = store.count()
    index_state = store.wait_until_indexed()
    exact = ExactCaseIndex(index_cases, vectors)
    query_vectors = embedder.embed_cases([q.case for q in split.queries])

    per_query = {"recall@5": [], f"recall@{k}": [], "mrr": [], f"ndcg@{k}": [],
                 f"typology_precision@{k}": [], f"ann_overlap@{k}": [], "exact_recall@k": []}
    latencies, violations, leaked_without_pit, leaked_relevant_rank1 = [], 0, [], 0
    for query, vec in zip(split.queries, query_vectors):
        started = time.perf_counter()
        hits = store.search(vec, as_of_ms=query.as_of_ms, k=k, exclude_case_id=query.case.case_id,
                            hnsw_ef=hnsw_ef)
        latencies.append((time.perf_counter() - started) * 1000.0)
        ids = [h.case_id for h in hits]
        violations += sum(1 for h in hits if h.closed_at_ms >= query.as_of_ms)
        violations += sum(1 for h in hits if h.case_id == query.case.case_id)
        reference = [h.case_id for h in exact.search(vec, as_of_ms=query.as_of_ms, k=k,
                                                     exclude_case_id=query.case.case_id)]
        per_query["recall@5"].append(M.recall_at_k(ids, query.relevant, 5))
        per_query[f"recall@{k}"].append(M.recall_at_k(ids, query.relevant, k))
        per_query["mrr"].append(M.reciprocal_rank(ids, query.relevant))
        per_query[f"ndcg@{k}"].append(M.ndcg_at_k(ids, query.relevant, k))
        per_query[f"typology_precision@{k}"].append(
            sum(1 for h in hits if h.typology == query.case.typology) / k)
        per_query[f"ann_overlap@{k}"].append(M.overlap_at_k(ids, reference, k))
        per_query["exact_recall@k"].append(M.recall_at_k(reference, query.relevant, k))

        naive = store.search(vec, as_of_ms=None, k=k, exclude_case_id=query.case.case_id,
                             hnsw_ef=hnsw_ef)
        leaked_without_pit.append(sum(1 for h in naive if h.closed_at_ms >= query.as_of_ms) / k)

    summary = {name: round(float(np.mean(values)), 4) for name, values in per_query.items()}
    return {
        "embedder": embedder.name,
        "embedder_sha256": embedder.sha256,
        "dimensions": embedder.dim,
        "collection": collection,
        "queries": len(split.queries),
        "metrics": summary,
        "point_in_time_violations": violations,
        "future_share_of_top_k_without_pit_filter": round(float(np.mean(leaked_without_pit)), 4),
        "ingest": {**first, "count_after_first_upsert": count_after_first,
                   "count_after_second_upsert": count_after_second,
                   "idempotent": count_after_first == count_after_second == len(index_cases),
                   "index": index_state},
        "qdrant_query_latency": M.latency_summary(latencies),
    }


def check_gate(learned: dict, baseline: dict, policy: dict) -> tuple[bool, list[str]]:
    k = policy["k"]
    m = learned["metrics"]
    reasons = []
    checks = [
        (f"recall@{k}", m[f"recall@{k}"], ">=", policy["min_recall_at_k"]),
        ("mrr", m["mrr"], ">=", policy["min_mrr"]),
        (f"ndcg@{k}", m[f"ndcg@{k}"], ">=", policy["min_ndcg_at_k"]),
        (f"ann_overlap@{k}", m[f"ann_overlap@{k}"], ">=", policy["min_ann_overlap_at_k"]),
        ("point_in_time_violations", learned["point_in_time_violations"], "<=",
         policy["max_point_in_time_violations"]),
        (f"recall@{k} lift over {baseline['embedder']}",
         round(m[f"recall@{k}"] - baseline["metrics"][f"recall@{k}"], 4), ">=",
         policy["min_recall_lift_over_baseline"]),
    ]
    for name, value, op, threshold in checks:
        ok = value >= threshold if op == ">=" else value <= threshold
        if not ok:
            reasons.append(f"{name} = {value} (required {op} {threshold})")
    if not learned["ingest"]["idempotent"]:
        reasons.append("re-upserting the same cases changed the point count")
    return (not reasons), reasons


def render_markdown(report: dict) -> str:
    k = report["policy"]["k"]
    rows = report["results"]
    lines = [
        f"Synthetic data (`{report['dataset']['generator_version']}`, seed {report['dataset']['seed']}): "
        f"{report['split']['queries']} point-in-time queries over {report['split']['index_cases']} indexed cases "
        f"from {report['split']['index_rings']} held-out rings + {report['split']['index_singletons']} singletons. "
        f"Embedders fitted on {report['split']['train_rings']} disjoint training rings. Backend: {report['backend']}.",
        "",
        f"| Embedder | recall@5 | recall@{k} | MRR | nDCG@{k} | typology P@{k} | ANN overlap@{k} | PIT violations | future share of top-{k} without PIT filter |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        m = r["metrics"]
        lines.append(
            f"| `{r['embedder']}` | {m['recall@5']:.3f} | **{m[f'recall@{k}']:.3f}** | {m['mrr']:.3f} | "
            f"{m[f'ndcg@{k}']:.3f} | {m[f'typology_precision@{k}']:.3f} | {m[f'ann_overlap@{k}']:.3f} | "
            f"{r['point_in_time_violations']} | {r['future_share_of_top_k_without_pit_filter']:.3f} |")
    lines += ["", "| Embedder | upsert points/s | idempotent re-upsert | indexed vectors | Qdrant query p50 / p95 / p99 ms |",
              "| --- | --- | --- | --- | --- |"]
    for r in rows:
        lat, ing = r["qdrant_query_latency"], r["ingest"]
        lines.append(
            f"| `{r['embedder']}` | {ing['points_per_second']} | {ing['idempotent']} "
            f"({ing['count_after_first_upsert']} → {ing['count_after_second_upsert']}) | "
            f"{ing['index'].get('indexed_vectors')} | {lat['p50_ms']} / {lat['p95_ms']} / {lat['p99_ms']} |")
    gate = report["gate"]
    lines += ["", f"**Release gate ({rows[-1]['embedder']}): {'PASSED' if gate['passed'] else 'FAILED'}**"]
    lines += [f"- {reason}" for reason in gate["reasons"]]
    return "\n".join(lines) + "\n"


def run(client: QdrantClient, *, backend: str, seed: int = 42, policy: dict | None = None,
        prefix: str = DEFAULT_PREFIX, embedders: list[LinearCaseEmbedder] | None = None) -> dict:
    policy = policy or load_policy()
    k = int(policy["k"])
    cases, split = build_split(seed)
    train = list(split.train)
    if embedders is None:
        embedders = [fit_standardized(train), fit_ring_discriminant(train)]
    results = [evaluate_embedder(client, e, split, collection=f"{prefix}-{e.name}", k=k)
               for e in embedders]
    passed, reasons = check_gate(results[-1], results[0], policy)
    return {
        "synthetic_only": True,
        "backend": backend,
        "python": platform.python_version(),
        "dataset": {"generator_version": GENERATOR_VERSION, "seed": seed, "cases": len(cases),
                    "sha256": dataset_fingerprint(cases)},
        "split": split.summary(),
        "policy": policy,
        "results": results,
        "gate": {"embedder": results[-1]["embedder"], "passed": passed, "reasons": reasons},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--qdrant-url", default=None)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--policy", default=str(POLICY_PATH))
    parser.add_argument("--prefix", default=DEFAULT_PREFIX)
    parser.add_argument("--report-dir", default=".local/retrieval")
    parser.add_argument("--embedder-out", default=None,
                        help="write the learned embedder JSON here (served by ml.retrieval.service)")
    args = parser.parse_args(argv)

    client = QdrantClient(url=args.qdrant_url, timeout=30) if args.qdrant_url else QdrantClient(":memory:")
    backend = f"Qdrant server {args.qdrant_url}" if args.qdrant_url else "Qdrant local mode (in-process, exact)"
    report = run(client, backend=backend, seed=args.seed, policy=load_policy(args.policy), prefix=args.prefix)

    out = Path(args.report_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "retrieval-eval.json").write_text(json.dumps(report, indent=2) + "\n")
    markdown = render_markdown(report)
    (out / "retrieval-eval.md").write_text(markdown)
    if args.embedder_out:
        cases, split = build_split(args.seed)
        learned = fit_ring_discriminant(list(split.train))
        sha = learned.save(args.embedder_out)
        if sha != report["results"][-1]["embedder_sha256"]:
            print("embedder refit is not deterministic", file=sys.stderr)
            return 1
        print(f"learned embedder written to {args.embedder_out} sha256={sha}")
    print(markdown)
    return 0 if report["gate"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
