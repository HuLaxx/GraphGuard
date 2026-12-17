# GraphGuard improvement log

One entry per improvement PR. Each entry lists its evidence and a status:
**COMPLETED & VERIFIED** (green CI on the PR head), **IMPLEMENTED BUT NOT VERIFIED**, or **BLOCKED**.
All data is synthetic, and the numbers come from the CI runs linked in each entry.

Earlier work merged to `main` before this log existed (see [PROGRESS_SCORECARD.md](PROGRESS_SCORECARD.md)):
Kafka/Avro → Neo4j integration (#1–#16), point-in-time ML baselines, native SHAP with p50/p95,
calibration/drift reporting, real Chromium analyst review, and the MLflow model registry with a CI release gate (#17).
Open PRs #21 (Kubernetes/Helm on kind), #23 (legacy API hardening) and #24 (champion serving) add their own entries to
this file. Whichever merges later needs a doc-only conflict resolution that keeps every entry.

---

## 2026-12-17: Analyst UI states, accessibility, and a GraphQL API that reports outages ([PR #25](https://github.com/HuLaxx/GraphGuard/pull/25))

**Status: COMPLETED & VERIFIED** on PR head `0c0cb1b` ([analyst-ui run 50159762746](https://github.com/HuLaxx/GraphGuard/actions/runs/50159762746), [CI run 50159762908](https://github.com/HuLaxx/GraphGuard/actions/runs/50159762908)): all 15 checks green. Later commits on the PR change only documentation.

This is backlog item 5 (loading, empty and error states, and an accessibility pass). Items 1 to 4 are in the open PRs above.
The UI could not show true error states until the API stopped hiding failures, so the PR fixes both sides.

### Defects found and fixed in the GraphQL API (`backend/graphql/`)

| Before | Now |
| --- | --- |
| A Neo4j outage returned an empty queue and zero metrics, so it read as "no cases" | A GraphQL error with `extensions.code = STORE_UNAVAILABLE`. Root fields are nullable, so one failure does not hide the rest |
| Ingestion writes epoch-millisecond timestamps. The resolver called `datetime.fromisoformat` on them and swallowed the error, so **no ingested case could ever appear** | Timestamps are parsed, and a test writes cases with the consumer's own Cypher and reads them back |
| The network view queried `TRANSACTED_WITH` edges, which the consumer never writes | It reads `PERFORMED`, `PAID_TO` and `USED_DEVICE`, and at two hops finds users who share a device |
| `status: PENDING` was ignored, so a labelled case stayed in the queue | Filtered in Cypher, for both the rows and the count |
| `labelCase` returned a made-up `RESOLVED_FRAUD` case when the write failed. `escalateCase` and `assignCase` never wrote anything | Every mutation writes, or returns `STORE_UNAVAILABLE`, `NOT_FOUND` or `UNAUTHENTICATED` |
| `NEEDS_MORE_INFO` was saved as `RESOLVED_LEGITIMATE` | Saved as `IN_REVIEW` |
| Invented values: `model_accuracy = 0.95`, p99 = 2.5 × average, 45 ms average, every amount in USD | Unmeasured values are null, and currency comes from the transaction |
| Two hard-coded rules were presented as SHAP | Labelled `method: heuristic-rules`. Verified SHAP stays on `/cases` |

Also new: [`server.py`](../backend/graphql/server.py) runs the API without the model stack, [`seed_synthetic.py`](../backend/graphql/seed_synthetic.py)
seeds a small ring and accepts only loopback databases, and [`schema.graphql`](../backend/graphql/schema.graphql) is generated from the
resolvers. pytest checks that file is fresh, and vitest validates every frontend query against it.

### What changed in the frontend

- **States.** Each panel on `/demo` separates loading, empty, error and last-known data
  ([`panel-state.ts`](../frontend/src/lib/panel-state.ts)). Before, one failed 5-second poll replaced the whole page, loading looked
  like "0% fraud", and a failed decision was only written to the console.
- **Decisions.** A case leaves the queue only after the server confirms the write. A failure says "Decision not saved".
- **Accessibility.** Named controls, a keyboard path to every case, a skip link, focus return from the mobile menu, one live region
  for connection changes, contrast fixes, reduced motion, a title per route, and the network drawing also in words and as a table.
- **Honest pages.** `/analytics` showed made-up figures (precision 91%, accuracy 96.7%). It now shows the model card's measured results,
  including the false positive rate that misses its target, and a test ties each value to its row in the card.
- **Removed.** Public `/Dashboard` and `/CaseDetail` routes of invented cases, left over from a Vite version, with their components;
  `@apollo/client`, replaced by one request helper and the `react-query` already in use.
- `not-found.tsx` and `error.tsx` replace the framework defaults. `/cases` gains a loading state, a clear message for an expired token,
  and hashes that open by keyboard.
- `frontend/package-lock.json` carries the same `cross-spawn`/`minimatch` fix as #21, #23 and #24. The npm audit check is red on `main` without it.

### Evidence (run 50159762746, synthetic data, shared GitHub runner)

| Check | Result |
| --- | --- |
| GraphQL contract tests (in-memory store) | **26 passed** |
| The same resolvers on a real Neo4j 5.13 container | **7 passed** |
| Line coverage of `backend.graphql` | **92%** |
| Frontend unit tests (vitest) | **49 passed** (9 before) |
| Browser suite: production build, real API, real Neo4j | **26 passed**, retries off |
| axe, WCAG 2.2 AA and best practice, 20 page states | **0 violations** |
| Neo4j stopped under an open page | shown as down within 5.7 s of the stop command, including the container's shutdown |
| Neo4j healthy again | the page recovered without a reload, 0.0 s after the health check passed in this run and 8.9 s in [the run before](https://github.com/HuLaxx/GraphGuard/actions/runs/50158319119) (it retries every 10 s) |

The same axe rules on `main`, run locally over 7 routes at 2 screen sizes before this work, reported 37 rule failures on
368 elements, including an unnamed menu button on every mobile page that has the header. That scan did not flatten the page background as the CI one
does, so it undercounts contrast failures.

The first CI run failed 4 browser tests. The cause was the test setup: `docker kill` left a PID file that stopped the Neo4j container from
restarting. The suite now uses `docker compose stop`.

### Limits

- axe finds only part of what makes a page inaccessible. No screen-reader session or user test was done. axe could not compute contrast
  for 160 text nodes across the 20 scans, mostly over gradients.
- Seeded scores are fixed illustration values. No job writes model scores back to Neo4j yet, so a case from the live
  Kafka path stays at score 0 and out of the queue.
- A database that hangs instead of refusing connections was not tested. The page gives up after 15 s, but the API thread may wait longer.
- Queries are unauthenticated, and `NEXT_PUBLIC_API_KEY` is visible in the browser bundle. The GraphQL path is a local demo, not a hosted service.
- The signed case desk is checked against axe before sign-in only. Its signed flow is covered by the existing Chromium acceptance jobs.

### Next

Measure retrieval quality for the RAG path: embeddings in Qdrant with recall@k and MRR gated in CI. It is the largest
priority skill with no evidence yet. After that, write champion scores back to Neo4j so a Kafka event can reach this queue.
