# GraphGuard frontend: signed local review and GraphQL dashboard

The Next.js application has **two distinct paths**. The `/cases` signed local synthetic analyst desk uses the actual hash-pinned Python review API and displays real native SHAP values. The `/demo` dashboard reads a local Neo4j graph through GraphQL. It has no fallback data: with no API it shows setup steps, and with the database down it says so. Neither path is a live bank system.

## Reproduce the signed synthetic review desk

From the **repository root** with Python 3.11 and Node.js 20:

```bash
python -m pip install -r requirements-review-ci.txt
npm --prefix frontend ci
python -m ml.review.run_local_demo
```

Open `http://127.0.0.1:3000/cases`. The runner creates a deterministic synthetic ledger/model and a pre-opened real review case. It generates **separate private reviewer and audit keys**, plus short-lived analyst/admin tokens in `.local/graphguard-review/reviewer_tokens.json` (Git-ignored; mode 0600; never share). Paste the analyst token into the in-memory password field to inspect and escalate. Reconnect with the admin token to close an escalated case.

The signed review HTTP API is bound to `127.0.0.1:8765`. The Next.js same-origin proxy is deliberately restricted to `NODE_ENV=development` and an exact allowlist, so a Vercel production build **cannot proxy a remote signed-review service**. There is no fake case or risk-score fallback on `/cases`.

Use [the full local desk runbook](../docs/LOCAL_REVIEW_DASHBOARD.md) for security caveats, trusted SHA setup and test commands. Local quickstart directly seeds ledger fixtures; the full Kafka/Avro/Neo4j→model→SHAP→case path is verified separately in CI.

## Run the GraphQL dashboard

From the repository root, with Docker, Python 3.11 and Node.js 22:

```bash
docker compose -f docker-compose.ingestion.yml up -d --wait neo4j
export NEO4J_PASSWORD=graphguard-integration-only API_KEY=local-demo-key
python -m pip install -r requirements-graphql-ci.txt
python -m backend.graphql.seed_synthetic
python -m uvicorn backend.graphql.server:app --port 8000
# in a second terminal
NEXT_PUBLIC_API_KEY=local-demo-key npm --prefix frontend run dev
```

`NEXT_PUBLIC_API_KEY` ships in the browser bundle. Use a throwaway value, and only locally.

The browser suite in `e2e/analyst-*.spec.ts` covers every state on `/demo` and runs axe on each page.
[analyst-ui.yml](../.github/workflows/analyst-ui.yml) shows how CI starts, stops and seeds the database for it.

## Frontend checks

```bash
npm --prefix frontend run lint
npm --prefix frontend run type-check
npm --prefix frontend run test
npm --prefix frontend run build
```

The RAG copilot on `/demo` is optional and has no browser test with a live service. None of this is real fraud detection. Signed SHAP values are model attributions in log odds, **not proof of actual fraud or causality**.
