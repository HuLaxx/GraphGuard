"""Similar-case retrieval for fraud analysts on Qdrant (SYNTHETIC data only).

Given a case under review, find closed historical cases with similar behaviour,
using only cases that were closed *before* the review time (point-in-time safe).
Quality is measured with recall@k / MRR / nDCG on held-out synthetic fraud rings
and enforced by a release gate in CI. Nothing here is evidence about real fraud.
"""
