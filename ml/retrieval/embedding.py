"""Case embedders: a persisted linear map followed by L2 normalisation.

Two embedders are compared on the same held-out rings:

- ``standardized-cosine``: z-score every feature (fit on training cases) and use
  cosine similarity. Every feature counts equally.
- ``ring-discriminant``: a metric *learned* on training rings with shrinkage
  LDA (ring id as the class). It projects onto directions that separate rings
  relative to within-ring spread, so features with no ring signal are
  down-weighted. Evaluation rings are disjoint from training rings, so any lift
  is generalisation to unseen rings, not memorisation.

An embedder is plain data (mean, scale, centre, projection) saved as canonical
JSON with a SHA-256. The index stores that SHA in every point and the service
refuses to start if its embedder does not match the collection, which guards
against train/serve skew.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

import numpy as np
from sklearn.discriminant_analysis import LinearDiscriminantAnalysis

from ml.retrieval.synthetic_cases import CASE_FEATURES, FEATURE_VERSION, Case, feature_matrix

EMBEDDER_FORMAT = "graphguard-linear-case-embedder-v1"


class EmbedderIntegrityError(RuntimeError):
    pass


@dataclass(frozen=True)
class LinearCaseEmbedder:
    name: str
    feature_names: tuple[str, ...]
    mean: np.ndarray
    scale: np.ndarray
    center: np.ndarray
    projection: np.ndarray
    feature_version: str = FEATURE_VERSION

    @property
    def dim(self) -> int:
        return int(self.projection.shape[1])

    def embed(self, features) -> np.ndarray:
        x = np.atleast_2d(np.asarray(features, dtype=np.float64))
        if x.shape[1] != len(self.feature_names):
            raise ValueError(f"expected {len(self.feature_names)} features, got {x.shape[1]}")
        if not np.all(np.isfinite(x)):
            raise ValueError("features must be finite")
        z = ((x - self.mean) / self.scale - self.center) @ self.projection
        norms = np.linalg.norm(z, axis=1, keepdims=True)
        return z / np.where(norms > 1e-12, norms, 1.0)

    def embed_cases(self, cases) -> np.ndarray:
        return self.embed(feature_matrix(cases))

    def to_dict(self) -> dict:
        return {
            "format": EMBEDDER_FORMAT,
            "name": self.name,
            "feature_version": self.feature_version,
            "feature_names": list(self.feature_names),
            "mean": [float(v) for v in self.mean],
            "scale": [float(v) for v in self.scale],
            "center": [float(v) for v in self.center],
            "projection": [[float(v) for v in row] for row in self.projection],
            "synthetic_only": True,
        }

    def canonical_bytes(self) -> bytes:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()

    def save(self, path: str | Path) -> str:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.canonical_bytes())
        return self.sha256

    @classmethod
    def from_dict(cls, data: dict) -> "LinearCaseEmbedder":
        if data.get("format") != EMBEDDER_FORMAT:
            raise EmbedderIntegrityError(f"unsupported embedder format {data.get('format')!r}")
        names = tuple(data["feature_names"])
        if names != CASE_FEATURES:
            raise EmbedderIntegrityError("embedder feature contract differs from CASE_FEATURES")
        if data.get("feature_version") != FEATURE_VERSION:
            raise EmbedderIntegrityError(f"embedder feature_version {data.get('feature_version')!r} "
                                         f"!= {FEATURE_VERSION!r}")
        emb = cls(
            name=str(data["name"]),
            feature_names=names,
            mean=np.asarray(data["mean"], dtype=np.float64),
            scale=np.asarray(data["scale"], dtype=np.float64),
            center=np.asarray(data["center"], dtype=np.float64),
            projection=np.asarray(data["projection"], dtype=np.float64),
            feature_version=data["feature_version"],
        )
        n = len(names)
        if emb.mean.shape != (n,) or emb.scale.shape != (n,) or emb.center.shape != (n,) \
                or emb.projection.ndim != 2 or emb.projection.shape[0] != n:
            raise EmbedderIntegrityError("embedder arrays have inconsistent shapes")
        if np.any(emb.scale <= 0) or not all(np.all(np.isfinite(a)) for a in
                                             (emb.mean, emb.scale, emb.center, emb.projection)):
            raise EmbedderIntegrityError("embedder arrays must be finite with positive scale")
        return emb

    @classmethod
    def load(cls, path: str | Path, expected_sha256: str | None = None) -> "LinearCaseEmbedder":
        raw = Path(path).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if expected_sha256 and digest != expected_sha256:
            raise EmbedderIntegrityError(f"embedder SHA-256 mismatch: {digest} != {expected_sha256}")
        emb = cls.from_dict(json.loads(raw))
        if emb.sha256 != digest:
            raise EmbedderIntegrityError("embedder file is not in canonical form")
        return emb


def _standardizer(cases: list[Case]) -> tuple[np.ndarray, np.ndarray]:
    x = feature_matrix(cases)
    mean = x.mean(axis=0)
    scale = x.std(axis=0)
    scale = np.where(scale > 1e-9, scale, 1.0)
    return mean, scale


def fit_standardized(train: list[Case]) -> LinearCaseEmbedder:
    mean, scale = _standardizer(train)
    n = len(CASE_FEATURES)
    return LinearCaseEmbedder("standardized-cosine", CASE_FEATURES, mean, scale,
                              np.zeros(n), np.eye(n))


def fit_ring_discriminant(train: list[Case], n_components: int | None = None) -> LinearCaseEmbedder:
    """Shrinkage LDA on training rings (singletons excluded: one-member classes)."""
    ring_cases = [c for c in train if c.ring_id]
    if len({c.ring_id for c in ring_cases}) < 3:
        raise ValueError("need at least 3 training rings")
    mean, scale = _standardizer(train)
    z = (feature_matrix(ring_cases) - mean) / scale
    labels = [c.ring_id for c in ring_cases]
    lda = LinearDiscriminantAnalysis(solver="eigen", shrinkage="auto")
    lda.fit(z, labels)
    max_components = min(len(CASE_FEATURES), len(set(labels)) - 1)
    k = max_components if n_components is None else min(n_components, max_components)
    # Centre on the training-ring mean so cosine compares directions around the
    # population of fraud cases, not around the origin of the feature space.
    return LinearCaseEmbedder("ring-discriminant", CASE_FEATURES, mean, scale,
                              z.mean(axis=0),
                              np.asarray(lda.scalings_[:, :k], dtype=np.float64))


def random_projection(dim: int = 16, seed: int = 0) -> LinearCaseEmbedder:
    """A deliberately useless embedder, used to prove the release gate rejects it."""
    rng = np.random.default_rng(seed)
    n = len(CASE_FEATURES)
    return LinearCaseEmbedder("random-projection", CASE_FEATURES, np.zeros(n), np.ones(n),
                              rng.normal(0, 50, n), rng.normal(0, 1, (n, dim)))
