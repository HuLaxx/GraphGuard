<div align="center">

<img src="docs/assets/evidence-graph-hero.svg" width="100%" alt="A transaction linked to accounts, devices and merchants" />

# GraphGuard

Fraud investigation on a transaction graph: stream events in, link them in Neo4j, score them, explain the score, and hand the case to an analyst.

[Live demo](https://graph-guard-frontend.vercel.app) · [Run it locally](#run-it-locally) · [Model card](docs/MODEL_CARD.md) · [Architecture](docs/VERIFIED_ARCHITECTURE.md)

</div>

## Why I built it

A single card payment rarely looks suspicious on its own. It starts to look suspicious when the same device shows up on five accounts that all buy from the same two merchants. I wanted a project that treats fraud as a relationship problem, and that keeps a person in the loop: the model ranks cases, an analyst decides.

All data in this repo is synthetic. The model has never seen real transactions, and the numbers below describe how it does on a generated dataset, not on real fraud.

## How it works

<img src="docs/assets/investigation-trail.svg" width="100%" alt="Event intake, graph construction, risk scoring, explanations, case review" />

1. **Ingest.** A producer publishes transactions to Kafka as Avro, validated against Schema Registry ([schema](data-eng/schemas/transaction_event.avsc), [producer](data-eng/producers/transaction_ingester.py)).
2. **Link.** A consumer writes accounts, devices, merchants and transactions into Neo4j, with at-least-once recovery if the consumer dies mid-batch ([graph builder](data-eng/consumers/graph_builder.py), [Cypher](data-eng/neo4j/graph_algorithms.cypher)).
3. **Build features.** Point-in-time user, device and merchant aggregates use only what was known when the event arrived, so nothing leaks from the future ([details](docs/POINT_IN_TIME_FEATURES.md)).
4. **Score.** Logistic regression and XGBoost baselines, trained on a chronological split. XGBoost wins on validation and is what gets served ([training](ml/training/pit_baselines.py), [scorer](ml/serving/verified_pit_scorer.py)).
5. **Explain.** Native TreeSHAP attributions for every score, shown as a chart on the case ([SHAP](ml/explainability/verified_shap.py)).
6. **Review.** A FastAPI review service and a Next.js case desk. Analysts can escalate, only an admin can close, and every action goes into a tamper-evident audit log ([review API](ml/review/app.py), [case desk](frontend/src/app/cases/page.tsx)).

## Results on the synthetic holdout

720 generated transactions, split 65/15/20 by time. The threshold was picked on validation to keep false positives at 5%.

| | Logistic regression | XGBoost |
|---|---:|---:|
| PR-AUC | 0.689 | 0.765 |
| ROC-AUC | 0.907 | 0.941 |
| Recall at threshold | 0.75 | 0.81 |
| False positive rate on test | 6.3% | 9.4% |

The test false positive rate came in above the 5% target, which is the main thing I'd fix next. The [model card](docs/MODEL_CARD.md) covers the data, the limits and what the model shouldn't be used for.

## What's in the repo

| Folder | What's there |
|---|---|
| `data-eng/` | Kafka producer and consumer, Avro schemas, Neo4j queries, Flink pattern jobs, Spark and Feast feature work, Airflow DAGs |
| `ml/` | Training, the served scorer, SHAP, the review service, the MLflow registry and drift monitoring |
| `backend/` | GraphQL API used by the hosted demo |
| `frontend/` | Next.js app: case desk, network graph, analytics and a project assistant |
| `infrastructure/` | Terraform, MLflow, Neo4j and Prometheus config |
| `tests/` | Unit, integration and load tests |

CI runs lint, type checks, the frontend build and tests, pytest and a dependency scan. It also starts real Kafka and Neo4j and pushes an event all the way through to a reviewed case, trains both models and runs them through an MLflow release gate (a deliberately broken model has to be rejected), and drives the case desk in Chromium.

## Run it locally

You need Python 3.11+, Node 20+ and Docker.

The quickest way to see the case desk:

```bash
python -m pip install -r requirements-review-ci.txt
npm --prefix frontend ci
python -m ml.review.run_local_demo
```

Then open http://127.0.0.1:3000/cases and sign in with the reviewer token written to `.local/graphguard-review/reviewer_tokens.json`. Don't commit that file. More in [LOCAL_REVIEW_DASHBOARD.md](docs/LOCAL_REVIEW_DASHBOARD.md).

For the full stack (Kafka, Neo4j, Postgres, monitoring):

```bash
cp .env.example .env        # set POSTGRES_PASSWORD, NEO4J_AUTH, GRAFANA_ADMIN_PASSWORD
docker compose up -d

python -m venv .venv && source .venv/bin/activate
pip install -e "./ml[dev]"
uvicorn ml.serving.api:app --reload --port 8000

npm --prefix frontend install
npm --prefix frontend run dev
```

API docs are at http://127.0.0.1:8000/docs and the frontend at http://localhost:3000.

Tests:

```bash
python -m pytest tests/ -q
npm --prefix frontend run test
```

## The hosted demo

The site at [graph-guard-frontend.vercel.app](https://graph-guard-frontend.vercel.app) is the frontend with the GraphQL demo API and sample data. The review service and the trained model only run locally.

## What's next

- Bring the test false positive rate down to target, and test on users and merchants the model hasn't seen.
- Real labelled data, if I can get a licensed dataset.
- Proper sign-in for analysts instead of local demo tokens.
- The graph attention model (`ml/training`) is still experimental and isn't used for scoring.

---

Built by [Rahul Khanke](https://portfolio.hulax.uk/) · [GitHub](https://github.com/HuLaxx) · [LinkedIn](https://www.linkedin.com/in/rahulkhanke/)
