# Similar-case retrieval on Qdrant

**Status: verified in CI on synthetic data** ([PR #27](https://github.com/HuLaxx/GraphGuard/pull/27),
[run 50895484912](https://github.com/HuLaxx/GraphGuard/actions/runs/50895484912)). Nothing here is evidence about real fraud.

An analyst looking at a flagged case wants to know: *have we seen this pattern before, and how did those cases end?*
This module answers that with vector search. It returns closed historical cases whose behaviour is closest to the
case under review. It only uses cases that were **closed before the review time**, so it cannot surface outcomes
the analyst could not have known at that point.

This is the retrieval half of a RAG pipeline: the neighbours it returns are the context an analyst, or a later
LLM summary step, would read. No LLM is involved here, and no text is generated.

## How it works

```
synthetic closed cases ──► fit embedder on TRAINING rings ──► embed HELD-OUT cases ──► Qdrant (HNSW, cosine)
                                (shrinkage LDA, ring = class)                          payload: closed_at_ms (indexed int),
                                                                                        typology (indexed keyword), embedder SHA
case under review ──► same embedder ──► Qdrant search with filter closed_at_ms < as_of, not self ──► top-k neighbours
```

| Piece | File | What it does |
| --- | --- | --- |
| Synthetic case history | [synthetic_cases.py](../ml/retrieval/synthetic_cases.py) | 150 rings across 5 typologies (mule ring, account takeover, card testing, synthetic identity, first-party bust-out) plus 400 one-off cases. Each case is a 16-feature behaviour vector taken when the case opened. Ring ids are ground truth only: they are never stored in Qdrant or used at query time. |
| Split and queries | same file | Rings are split, never members: no ring appears on both sides. Every held-out ring member with at least 2 same-ring cases closed before it opened becomes a query, with `as_of` set to its open time. Its relevant set is exactly those earlier cases. |
| Embedders | [embedding.py](../ml/retrieval/embedding.py) | `standardized-cosine` (z-score, every feature weighted equally) vs `ring-discriminant` (a shrinkage LDA metric learned on training rings, which down-weights features with no ring signal). Both are stored as a linear map in canonical JSON with a SHA-256. |
| Index | [store.py](../ml/retrieval/store.py) | Qdrant named vector `behaviour` (cosine, HNSW m=16, ef_construct=128) with payload indexes on `closed_at_ms` and `typology`. Point ids are UUIDv5 of the case id, so re-ingesting is an idempotent upsert. `ExactCaseIndex` is a numpy brute-force reference with the same filter semantics. |
| Evaluation and gate | [evaluate.py](../ml/retrieval/evaluate.py), [policy](../ml/retrieval/retrieval_policy.json) | recall@5, recall@10, MRR, nDCG@10, typology precision@10, ANN-vs-exact overlap@10, point-in-time violations, and the share of future cases a search *without* the filter would return. Exit code 1 if the learned embedder misses the policy. |
| Service | [service.py](../ml/retrieval/service.py) | FastAPI `POST /v1/similar-cases` with an `X-API-Key` compared in constant time. The schema is strict: exactly the 16 finite numeric features, no extra fields, no bools or strings, `k` from 1 to 50. Error responses never echo submitted values. Also serves `/health`, `/ready` and Prometheus `/metrics`. If Qdrant fails, the service answers 503 without exposing internals. |
| HTTP check | [http_check.py](../ml/retrieval/http_check.py) | A black-box check against real uvicorn. It covers the 401/422 contract, parity with a direct Qdrant search for every query, point-in-time violations over HTTP, and nearest-rank p50/p95/p99 at concurrency 1 and 8. |

### Startup refusals (fail closed)

The service will not start if:
- the API key is shorter than 16 characters;
- the embedder file has a bad format or a different feature contract, or does not match a `GRAPHGUARD_CASE_EMBEDDER_SHA256` pin;
- the collection is missing or empty;
- the collection was built with a **different embedder**. Every point stores the SHA-256 of the embedder that produced it,
  which guards against train/serve skew. CI proves this guard by starting the service with the baseline embedder against the
  learned collection, and checking that it refuses.

## Evidence

All numbers below come from [run 50895484912](https://github.com/HuLaxx/GraphGuard/actions/runs/50895484912) on commit `211060c`.
Conditions: a `qdrant/qdrant:v1.12.5` service container, `qdrant-client` 1.12, Python 3.11, and one uvicorn worker on a shared
GitHub runner. The data is synthetic (`synthetic-cases-v1`, seed 42).
- Data: 693 indexed cases (62 held-out rings + 203 singletons), 261 point-in-time queries, embedders fitted on 88 disjoint training rings.
- Tests: **32 pytest passed**, 79% line coverage of `ml/retrieval`. The HTTP checker is counted in that figure, but it only runs in the HTTP step.

| Embedder | recall@5 | recall@10 | MRR | nDCG@10 | typology P@10 | ANN overlap@10 | PIT violations |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `standardized-cosine` (baseline) | 0.465 | 0.621 | 0.682 | 0.555 | 0.633 | 0.998 | 0 |
| `ring-discriminant` (learned, gated) | **0.786** | **0.895** | **0.920** | **0.859** | 0.737 | **1.000** | **0** |

- **Release gate: passed.** It requires recall@10 ≥ 0.80, MRR ≥ 0.85, nDCG@10 ≥ 0.78, ANN overlap ≥ 0.95, zero point-in-time
  violations, a recall@10 lift of at least +0.10 over the baseline, and idempotent re-ingest. The learned metric lifts
  recall@10 by **+0.274** on rings it never saw. Unit tests prove that the gate rejects a random-projection embedder,
  point-in-time leakage, low ANN overlap, no lift, and non-idempotent ingest.
- **Why the filter matters:** with the point-in-time filter switched off, **50.3%** of the learned top-10 would be cases
  closed *after* the review time. Later members of the same ring are among the cases eligible to leak, and they are
  exactly the kind of leakage that would inflate offline recall. With the filter on, no neighbour returned for any of the
  261 queries violates it.
- **Idempotent ingest:** upserting the same 693 cases twice leaves 693 points.
- **Qdrant query latency** (Python client to a local container, 261 queries): p50 1.93 / p95 **2.14** / p99 2.49 ms.
- **HTTP** (uvicorn, 1 worker, 1,044 requests per level, 0 errors):

  | Concurrency | p50 ms | p95 ms | p99 ms | req/s |
  | --- | --- | --- | --- | --- |
  | 1 | 5.36 | **6.65** | 7.42 | 187 |
  | 8 | 26.47 | **34.91** | 39.88 | 293 |

  All 261 HTTP results were identical to a direct Qdrant search, with 0 point-in-time violations over HTTP.
  All 401/422 contract checks passed, with no value echoed in any error.
- **Skew guard:** `embedder mismatch: collection built with 4bac875aa605, service has 7ecb3d90b2d0`, and the process exits.

### How to read these numbers

- The generator is built so that 6 of the 16 features carry no ring signal. That is what the learned metric exploits.
  The lift shows that the method works under that stated design. It does not predict what the method would achieve on real case data.
- At this size, Qdrant's HNSW is close to exact. The 0.998 overlap for the baseline shows the search really is approximate,
  not a full scan, but the comparison would matter more on a much larger collection.
- Latency comes from a shared runner over loopback. It is a measurement, not an SLA.

## Run it

```bash
python -m pip install -r requirements-retrieval-ci.txt
python -m pytest tests/unit/test_case_retrieval.py -v          # local-mode Qdrant, no server needed

docker run -d -p 6333:6333 qdrant/qdrant:v1.12.5
python -m ml.retrieval.evaluate --qdrant-url http://127.0.0.1:6333 \
  --report-dir .local/retrieval --embedder-out .local/retrieval/embedder.json

export GRAPHGUARD_RETRIEVAL_API_KEY=$(python -c "import secrets; print(secrets.token_urlsafe(24))")
QDRANT_URL=http://127.0.0.1:6333 GRAPHGUARD_CASE_EMBEDDER=.local/retrieval/embedder.json \
  uvicorn ml.retrieval.service:create_app --factory --port 8095
```

## Not done yet

- The retriever is not wired into the analyst desk UI or the champion scoring path. Neighbours are available over the API only.
- There is no text or narrative embedding, and no LLM summary over the retrieved cases.
- The service has no rate limiting. It is meant to sit behind the same gateway as the scoring API.
- Qdrant runs as a single node with no snapshots or backups configured.
