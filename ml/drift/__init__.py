"""Live drift monitoring for served GraphGuard fraud scores.

A reference profile (binned score and feature distributions of the champion
model on held-out stable traffic) is compared with a sliding window of score
events using the population stability index (PSI). Results are exported as
Prometheus metrics, and alert rules live in infrastructure/prometheus/rules.

SYNTHETIC ONLY: every profile, stream and number here comes from the repo's
seeded generator. PSI is label-free; it detects distribution shift, not a drop
in fraud-detection quality on its own.
"""
