# GraphGuard - Infrastructure

Infrastructure as Code and local observability configs.

## Structure

```
infrastructure/
├── helm/graphguard-scoring/  # Helm chart for the synthetic scoring service (verified on kind in CI)
├── kind/             # kind cluster config used by .github/workflows/k8s-kind.yml
├── scoring-service/  # Multi-stage Dockerfile: trains the synthetic baseline, non-root runtime
├── terraform/        # AWS resources (template)
│   └── main.tf
├── prometheus/       # Prometheus config
│   └── prometheus.yml
├── neo4j/            # Index scripts
│   └── indexes.cypher
└── backup/           # Backup scripts
    └── backup_strategy.py
```

## Kubernetes (verified on kind only)

`helm/graphguard-scoring` deploys the hash-pinned synthetic scoring service. CI builds the image,
creates a kind cluster, installs the chart, runs `helm test`, measures synthetic p50/p95/p99, and
checks that a rolling restart under traffic drops no requests and that a wrong model pin never
becomes Ready. See the [chart README](helm/graphguard-scoring/README.md). No managed cluster is used.

## Cloud Resources (Template)
- VPC + Subnets
- EKS Kubernetes Cluster
- RDS Aurora PostgreSQL
- MSK (Managed Kafka)
- ElastiCache Redis
- S3 Buckets (data lake, models, logs)

## Reference
See `terraform/main.tf` for the current template.
