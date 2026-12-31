"""Load and validate the streaming feature policy (stream_features/policy.json)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

POLICY_PATH = Path(__file__).with_name("policy.json")
_DURATION = re.compile(r"^(\d+) (second|minute|hour)s?$")
_UNIT_MS = {"second": 1_000, "minute": 60_000, "hour": 3_600_000}
EVENT_KEY_COLUMNS = {"user_id", "merchant_id", "device_id", "currency"}


def duration_ms(text: str) -> int:
    """Parse the Spark interval strings this policy allows ("10 minutes", "30 seconds")."""
    match = _DURATION.match(text.strip())
    if not match:
        raise ValueError(f"unsupported duration {text!r}: use '<n> seconds|minutes|hours'")
    value = int(match.group(1))
    if value <= 0:
        raise ValueError(f"duration must be positive: {text!r}")
    return value * _UNIT_MS[match.group(2)]


@dataclass(frozen=True)
class FeatureSpec:
    name: str
    keys: tuple[str, ...]
    window: str

    @property
    def window_ms(self) -> int:
        return duration_ms(self.window)

    @property
    def has_amount(self) -> bool:
        # Amounts are only summed within one currency; no invented FX conversion.
        return "currency" in self.keys


@dataclass(frozen=True)
class Policy:
    event_time_watermark: str
    max_future_skew_seconds: int
    max_amount: float
    dedupe_key: str
    supported_schema_versions: tuple[int, ...]
    features: tuple[FeatureSpec, ...]

    @property
    def watermark_ms(self) -> int:
        return duration_ms(self.event_time_watermark)

    def feature(self, name: str) -> FeatureSpec:
        for spec in self.features:
            if spec.name == name:
                return spec
        raise KeyError(name)

    def with_overrides(self, watermark: str | None = None, windows: dict[str, str] | None = None) -> "Policy":
        """Return a copy with a different watermark or window sizes (used by the freshness benchmark)."""
        features = tuple(
            FeatureSpec(f.name, f.keys, (windows or {}).get(f.name, f.window)) for f in self.features
        )
        policy = Policy(watermark or self.event_time_watermark, self.max_future_skew_seconds, self.max_amount,
                        self.dedupe_key, self.supported_schema_versions, features)
        _check(policy)
        return policy


def _check(policy: Policy) -> None:
    if policy.dedupe_key != "transaction_id":
        raise ValueError("dedupe_key must be transaction_id (the producer's retry-stable identifier)")
    if policy.max_future_skew_seconds < 0:
        raise ValueError("max_future_skew_seconds must be >= 0")
    if not 0 < policy.max_amount < 1e16:
        raise ValueError("max_amount must be positive and fit decimal(18,2)")
    if not policy.supported_schema_versions:
        raise ValueError("at least one supported schema version is required")
    if not policy.features:
        raise ValueError("at least one feature is required")
    names = [f.name for f in policy.features]
    if len(set(names)) != len(names):
        raise ValueError("feature names must be unique")
    for spec in policy.features:
        if not re.fullmatch(r"[a-z][a-z0-9_]{2,62}", spec.name):
            raise ValueError(f"bad feature name {spec.name!r}")
        if not spec.keys or not set(spec.keys) <= EVENT_KEY_COLUMNS or len(set(spec.keys)) != len(spec.keys):
            raise ValueError(f"{spec.name}: keys must be unique and drawn from {sorted(EVENT_KEY_COLUMNS)}")
        if spec.window_ms > policy.watermark_ms * 12:
            raise ValueError(f"{spec.name}: window is too long for the watermark; state would grow unbounded")
    policy.watermark_ms  # parses


def load_policy(path: Path = POLICY_PATH) -> Policy:
    raw = json.loads(Path(path).read_text())
    if raw.get("version") != 1:
        raise ValueError("unsupported policy version")
    for key in ("event_time_watermark", "max_future_skew_seconds", "max_amount", "dedupe_key",
                "supported_schema_versions", "features"):
        if key not in raw:
            raise ValueError(f"policy missing {key!r}")
    features = tuple(
        FeatureSpec(name, tuple(spec["keys"]), spec["window"]) for name, spec in raw["features"].items()
    )
    policy = Policy(raw["event_time_watermark"], int(raw["max_future_skew_seconds"]), float(raw["max_amount"]),
                    raw["dedupe_key"], tuple(int(v) for v in raw["supported_schema_versions"]), features)
    _check(policy)
    return policy
