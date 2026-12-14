"""Resolve, verify and load the registered GraphGuard champion model.

The release gate (``ml.registry.release_gate``) registers every trained
candidate and moves the ``champion`` alias only when the candidate clears
``release_policy.json``. This module is the serving side of that contract:

    models:/graphguard-fraud-xgboost-synthetic@champion

is resolved through the MLflow registry and loaded only if

1. the alias exists,
2. the model version carries the gate tag ``gate=passed``,
3. its training run is tagged ``scope=synthetic-only`` and was built with the
   feature version this code computes,
4. the downloaded artifact tree hashes to the ``artifact_sha256`` tag the
   release gate wrote when it registered the version (tamper evidence),
5. the logged MLflow signature lists exactly ``FEATURE_COLUMNS`` in order, and
6. the loaded booster expects that many features.

Any failure raises :class:`ChampionLoadError`. Callers decide what that means:
the scoring service refuses to start, and a hot reload keeps the model it
already serves.

SYNTHETIC ONLY: the registered model is trained on this repo's seeded
generator. Its scores are research probabilities, not fraud decisions.
"""
from __future__ import annotations

import hashlib
import hmac
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from ml.training.pit_baselines import FEATURE_COLUMNS, FEATURE_VERSION

DEFAULT_ALIAS = "champion"
GATE_TAG = "gate"
SHA_TAG = "artifact_sha256"
SCOPE_TAG_VALUE = "synthetic-only"
THRESHOLD_METRIC = "xgboost.validation.threshold_selected_on_validation"
TEST_METRIC_PREFIX = "xgboost.test."
# Written by MLflow into the run's model folder when a version is registered.
# It is registry bookkeeping, not model content, so it is not part of the hash.
IGNORED_FILES = frozenset({"registered_model_meta"})


class ChampionLoadError(RuntimeError):
    """The registered champion is missing, unapproved, tampered or incompatible."""


def artifact_tree_sha256(root: Path) -> str:
    """Deterministic SHA-256 over every file (relative path + content hash).

    Path order is sorted, so the digest does not depend on file-system order.
    """
    root = Path(root)
    files = sorted(
        p for p in root.rglob("*")
        if p.is_file() and p.name not in IGNORED_FILES
    )
    if not files:
        raise ChampionLoadError(f"No model files under {root}")
    outer = hashlib.sha256()
    for path in files:
        rel = path.relative_to(root).as_posix()
        outer.update(rel.encode("utf-8"))
        outer.update(b"\0")
        outer.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii"))
        outer.update(b"\n")
    return outer.hexdigest()


def _is_sha256(value) -> bool:
    return (
        isinstance(value, str) and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


@dataclass(frozen=True)
class LoadedChampion:
    """An immutable, verified model plus the registry facts it was loaded from."""

    name: str
    alias: str
    version: str
    run_id: str
    artifact_sha256: str
    validation_threshold: float
    test_metrics: dict
    model: object = field(repr=False, compare=False)
    loaded_at_unix: float = field(default_factory=time.time, compare=False)

    def describe(self) -> dict:
        return {
            "name": self.name,
            "alias": self.alias,
            "version": self.version,
            "run_id": self.run_id,
            "artifact_sha256": self.artifact_sha256,
            "uri": f"models:/{self.name}@{self.alias}",
        }

    def predict(self, matrix):
        """Positive-class probabilities for an ``(n, len(FEATURE_COLUMNS))`` array."""
        return self.model.predict_proba(matrix)[:, 1]


def download_version(client, name: str, version, dst: Path) -> Path:
    """Download one registered version's artifact tree through *this* client.

    Uses the version's storage URI rather than ``models:/``, which would go
    through the process-global registry URI instead of the client passed in.
    """
    import mlflow.artifacts

    source = client.get_model_version_download_uri(name, str(version))
    return Path(mlflow.artifacts.download_artifacts(artifact_uri=source, dst_path=str(dst)))


def resolve_version(client, name: str, alias: str = DEFAULT_ALIAS):
    """Return the ``ModelVersion`` the alias points at, or raise ChampionLoadError."""
    from mlflow.exceptions import MlflowException

    try:
        return client.get_model_version_by_alias(name, alias)
    except MlflowException as error:
        raise ChampionLoadError(f"No model version behind models:/{name}@{alias}") from error


def load_champion(
    client,
    name: str,
    alias: str = DEFAULT_ALIAS,
    *,
    expected_version: str | None = None,
) -> LoadedChampion:
    """Resolve the alias and return a verified :class:`LoadedChampion`.

    ``expected_version`` pins the version (used by reload to avoid racing a
    second alias move between resolve and load).
    """
    import mlflow.xgboost
    from mlflow.models import Model

    version = resolve_version(client, name, alias)
    if expected_version is not None and str(version.version) != str(expected_version):
        raise ChampionLoadError(
            f"Alias moved to version {version.version} while loading {expected_version}"
        )
    tags = version.tags or {}
    if tags.get(GATE_TAG) != "passed":
        raise ChampionLoadError(
            f"Version {version.version} did not pass the release gate "
            f"(gate={tags.get(GATE_TAG)!r}); refusing to serve it"
        )
    expected_sha = tags.get(SHA_TAG)
    if not _is_sha256(expected_sha):
        raise ChampionLoadError(f"Version {version.version} has no artifact_sha256 tag")

    run = client.get_run(version.run_id)
    if run.data.tags.get("scope") != SCOPE_TAG_VALUE:
        raise ChampionLoadError("Training run is not tagged scope=synthetic-only")
    if run.data.params.get("feature_version") != FEATURE_VERSION:
        raise ChampionLoadError(
            f"Model was trained on feature version {run.data.params.get('feature_version')!r}, "
            f"this service computes {FEATURE_VERSION!r}"
        )
    threshold = run.data.metrics.get(THRESHOLD_METRIC)
    if threshold is None or not 0.0 <= float(threshold) <= 1.0:
        raise ChampionLoadError("Training run has no valid validation threshold")
    test_metrics = {
        key[len(TEST_METRIC_PREFIX):]: float(value)
        for key, value in run.data.metrics.items()
        if key.startswith(TEST_METRIC_PREFIX)
    }

    with tempfile.TemporaryDirectory(prefix="graphguard-champion-") as tmp:
        local = download_version(client, name, version.version, Path(tmp))
        actual_sha = artifact_tree_sha256(local)
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise ChampionLoadError(
                f"Artifact SHA-256 mismatch for version {version.version}: "
                f"registry says {expected_sha[:12]}, downloaded {actual_sha[:12]}"
            )
        signature = Model.load(str(local / "MLmodel")).signature
        if signature is None:
            raise ChampionLoadError("Registered model has no MLflow signature")
        names = signature.inputs.input_names()
        if list(names) != list(FEATURE_COLUMNS):
            raise ChampionLoadError("Model signature does not match FEATURE_COLUMNS")
        # Load from the exact bytes that were hashed (no second download).
        model = mlflow.xgboost.load_model(str(local))

    if getattr(model, "n_features_in_", None) != len(FEATURE_COLUMNS):
        raise ChampionLoadError("Loaded booster feature count does not match FEATURE_COLUMNS")
    if not hasattr(model, "predict_proba"):
        raise ChampionLoadError("Registered model is not a probabilistic classifier")

    return LoadedChampion(
        name=name,
        alias=alias,
        version=str(version.version),
        run_id=version.run_id,
        artifact_sha256=expected_sha,
        validation_threshold=float(threshold),
        test_metrics=test_metrics,
        model=model,
    )
