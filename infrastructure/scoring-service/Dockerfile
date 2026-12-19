# syntax=docker/dockerfile:1
# GraphGuard synthetic scoring service image.
# Build from the repository root:
#   docker build -f infrastructure/scoring-service/Dockerfile -t graphguard-scoring:dev .
#
# Stage 1 trains the deterministic, synthetic-only pit-v1 baseline (seed 42)
# so the image is self-contained and needs no model download at runtime.
# The manifest SHA-256 is NOT trusted from inside the image: the deployer
# pins it out-of-band (Helm value model.manifestSha256) and the service
# refuses to start on a mismatch.

FROM python:3.11-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY infrastructure/scoring-service/requirements.txt /tmp/requirements.txt
RUN python -m pip install -r /tmp/requirements.txt
COPY data-eng/consumers/transaction_ledger.py data-eng/consumers/point_in_time_features.py data-eng/consumers/
COPY ml/training/__init__.py ml/training/pit_baselines.py ml/training/
COPY ml/serving/__init__.py ml/serving/verified_pit_scorer.py ml/serving/scoring_service.py ml/serving/scoring_smoke.py ml/serving/

FROM base AS trainer
RUN python -m ml.training.pit_baselines --count 720 --seed 42 --output-dir /model \
    && rm /model/synthetic_records.jsonl

FROM base AS runtime
ARG GIT_SHA=unknown
LABEL org.opencontainers.image.title="graphguard-scoring" \
      org.opencontainers.image.description="Synthetic-only, hash-pinned GraphGuard research scoring service" \
      org.opencontainers.image.source="https://github.com/HuLaxx/GraphGuard" \
      org.opencontainers.image.revision="${GIT_SHA}"
COPY --from=trainer /model /opt/graphguard/model
RUN groupadd --system --gid 10001 graphguard \
    && useradd --system --uid 10001 --gid graphguard --no-create-home graphguard \
    && chmod -R a-w /opt/graphguard/model /app
ENV GRAPHGUARD_MODEL_DIR=/opt/graphguard/model \
    PORT=8080
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["python", "-m", "ml.serving.scoring_service"]
