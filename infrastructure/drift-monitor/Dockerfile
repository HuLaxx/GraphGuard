# GraphGuard drift monitor: build from the repository root.
#   docker build -f infrastructure/drift-monitor/Dockerfile -t graphguard-drift-monitor .
# The calibrated reference profile is mounted read-only at runtime, never baked in:
# a new champion means a new profile, not a new image.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN useradd --system --uid 10001 --no-create-home drift
WORKDIR /app
COPY requirements-drift-serve.txt .
RUN pip install -r requirements-drift-serve.txt
COPY ml/drift/__init__.py ml/drift/monitor.py ml/drift/profile.py ml/drift/service.py ml/drift/

USER 10001
EXPOSE 8811
ENV GRAPHGUARD_DRIFT_PROFILE=/profile/reference_profile.json
HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8811/healthz', timeout=2)"
CMD ["uvicorn", "--factory", "ml.drift.service:app_from_env", "--host", "0.0.0.0", "--port", "8811", "--log-level", "warning"]
