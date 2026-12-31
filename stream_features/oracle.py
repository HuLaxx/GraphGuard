"""Independent pure-Python model of the streaming job's output, used as the test oracle.

It re-implements decoding, validation, the per-batch watermark, within-watermark deduplication and
tumbling windows from the documented semantics, with no Spark code, so a Spark result that matches it
is evidence that the job does what the docs say.
"""
from __future__ import annotations

import io
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from stream_features.policy import Policy

_CURRENCY = re.compile(r"^[A-Z]{3}$")
STRING_FIELDS = ("transaction_id", "user_id", "merchant_id", "currency", "device_id")


@dataclass(frozen=True)
class RawRecord:
    topic: str
    partition: int
    offset: int
    kafka_ms: int
    value: bytes


@dataclass
class Expected:
    windows: dict[tuple[str, str, int], dict] = field(default_factory=dict)
    open_windows: dict[tuple[str, str, int], dict] = field(default_factory=dict)
    quarantine: dict[tuple[str, int, int], str] = field(default_factory=dict)
    outcomes: dict[str, int] = field(default_factory=dict)
    late_rows: int = 0
    duplicate_rows: int = 0
    accepted_rows: int = 0
    watermarks_ms: list[int] = field(default_factory=list)


def _decode_json(value: bytes):
    try:
        event = json.loads(value.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "malformed_payload"
    if not isinstance(event, dict):
        return None, "malformed_payload"
    return event, None


def make_avro_decoder(schema_json: str, allowed_ids: frozenset[int]):
    import fastavro

    parsed = fastavro.parse_schema(json.loads(schema_json))

    def decode(value: bytes):
        if value is None or len(value) < 6 or value[0] != 0:
            return None, "bad_confluent_frame"
        if int.from_bytes(value[1:5], "big") not in allowed_ids:
            return None, "unknown_schema_id"
        try:
            event = fastavro.schemaless_reader(io.BytesIO(value[5:]), parsed)
        except Exception:  # noqa: BLE001 - any decode failure is a malformed payload
            return None, "malformed_payload"
        if hasattr(event.get("timestamp"), "timestamp"):
            event["timestamp"] = round(event["timestamp"].timestamp() * 1000)
        return event, None

    return decode


def classify(record: RawRecord, policy: Policy, decoder=_decode_json):
    """Return (event, None) or (None, reason) with the same rule order as job.classify."""
    event, error = decoder(record.value)
    if error:
        return None, error
    version = event.get("schema_version", 1)
    if version not in policy.supported_schema_versions:
        return None, "unsupported_schema_version"
    for name in STRING_FIELDS:
        value = event.get(name)
        if not isinstance(value, str) or not value.strip():
            return None, "missing_field"
    if not _CURRENCY.match(event["currency"]):
        return None, "bad_currency"
    amount = event.get("amount")
    if not isinstance(amount, (int, float)) or isinstance(amount, bool) or math.isnan(amount) \
            or amount <= 0 or amount > policy.max_amount:
        return None, "bad_amount"
    ts = event.get("timestamp")
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        return None, "bad_timestamp"
    if ts > record.kafka_ms + policy.max_future_skew_seconds * 1000:
        return None, "future_event_time"
    normal = {name: event[name] for name in STRING_FIELDS}
    normal["amount"] = Decimal(repr(float(amount))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    normal["event_ms"] = ts
    normal["kafka_ms"] = record.kafka_ms
    return normal, None


def expected(batches: list[list[RawRecord]], policy: Policy, decoder=_decode_json) -> Expected:
    """Model one micro-batch per list entry, then the trailing no-data batch that closes windows.

    Spark's watermark for batch k is max(accepted-or-late valid event time in batches < k) - delay,
    starting at 0, and never decreases. A valid row is late when event_ms <= that watermark.
    """
    out = Expected()
    delay = policy.watermark_ms
    watermark = 0
    seen_ids: set[str] = set()
    accepted: list[dict] = []
    for batch in batches:
        out.watermarks_ms.append(watermark)
        batch_max = None
        for record in batch:
            event, reason = classify(record, policy, decoder)
            outcome = reason or "valid"
            out.outcomes[outcome] = out.outcomes.get(outcome, 0) + 1
            if reason:
                out.quarantine[(record.topic, record.partition, record.offset)] = reason
                continue
            batch_max = event["event_ms"] if batch_max is None else max(batch_max, event["event_ms"])
            if event["event_ms"] <= watermark:
                out.late_rows += 1
                continue
            if event["transaction_id"] in seen_ids:
                out.duplicate_rows += 1
                continue
            seen_ids.add(event["transaction_id"])
            accepted.append(event)
        if batch_max is not None:
            watermark = max(watermark, batch_max - delay)
    out.watermarks_ms.append(watermark)
    out.accepted_rows = len(accepted)

    for spec in policy.features:
        size = spec.window_ms
        groups: dict[tuple[str, int], list[dict]] = defaultdict(list)
        for event in accepted:
            start = event["event_ms"] // size * size
            groups[("|".join(event[k] for k in spec.keys), start)].append(event)
        for (entity, start), events in groups.items():
            row = {
                "window_end_ms": start + size,
                "txn_count": len(events),
                "amount_sum": sum((e["amount"] for e in events), Decimal("0.00")) if spec.has_amount else None,
                "amount_max": max(e["amount"] for e in events) if spec.has_amount else None,
                "distinct_users": len({e["user_id"] for e in events}),
                "distinct_devices": len({e["device_id"] for e in events}),
                "distinct_merchants": len({e["merchant_id"] for e in events}),
                "first_event_ms": min(e["event_ms"] for e in events),
                "last_event_ms": max(e["event_ms"] for e in events),
            }
            # Append mode emits a window once the final watermark has passed its end.
            target = out.windows if start + size <= watermark else out.open_windows
            target[(spec.name, entity, start)] = row
    return out
