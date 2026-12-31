"""Deterministic SYNTHETIC transaction streams that exercise every streaming edge case.

A scenario is a list of phases. Each phase is delivered to the job and processed as one micro-batch
(availableNow), so the oracle can reproduce the watermark exactly. The phases contain:
- on-time events in mild disorder (local shuffle of up to ~3 minutes);
- producer retries (byte-identical duplicates), inside one batch and across batches;
- late events behind the watermark of the batch they arrive in;
- events that are out of order but still ahead of the watermark (must be counted);
- invalid records for every quarantine reason, including a far-future timestamp that would close every
  open window if it were allowed to reach the watermark;
- a final phase that advances event time so most windows close, leaving the newest windows open.

No real customer, card or IP data: identifiers are generated, IPs come from TEST-NET-3 (203.0.113.0/24).
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass

BASE_MS = 1_793_610_000_000  # 2026-11-02T09:00:00Z, far from epoch so the initial watermark is irrelevant
MINUTE = 60_000


@dataclass(frozen=True)
class SyntheticRecord:
    key: str
    event: dict | None   # None when `raw` carries deliberately broken bytes
    kafka_ms: int
    kind: str            # on_time | out_of_order | retry | late | invalid:<reason> | advance
    raw: bytes | None = None


def _event(rng: random.Random, n: int, ts: int, users, devices_of, merchants, prefix: str) -> dict:
    user = rng.choice(users)
    return {
        "transaction_id": f"{prefix}-{n:06d}",
        "user_id": user,
        "merchant_id": rng.choice(merchants),
        "amount": rng.randint(150, 250_000) / 100,
        "currency": rng.choice(("GBP", "GBP", "GBP", "EUR", "USD")),
        "timestamp": ts,
        "device_id": rng.choice(devices_of[user]),
        "ip_address": f"203.0.113.{rng.randint(1, 254)}",
        "card_last4": f"{rng.randint(0, 9999):04d}",
        "idempotency_key": f"idem-{prefix}-{n:06d}",
        "schema_version": 1,
    }


def _population(rng: random.Random, n_users: int):
    users = [f"user-{i:04d}" for i in range(n_users)]
    merchants = [f"merchant-{i:03d}" for i in range(max(5, n_users // 3))]
    devices_of = {u: [f"device-{u[5:]}-{k}" for k in range(rng.choice((1, 1, 2)))] for u in users}
    # A few shared ("mule") devices used by several users: the device-sharing feature should light up.
    for shared in range(max(1, n_users // 15)):
        for user in rng.sample(users, k=min(6, n_users)):
            devices_of[user].append(f"device-shared-{shared:02d}")
    return users, merchants, devices_of


def _shuffle_locally(rng: random.Random, records: list[SyntheticRecord], span: int = 12) -> list[SyntheticRecord]:
    out = list(records)
    for start in range(0, len(out), span):
        chunk = out[start:start + span]
        rng.shuffle(chunk)
        out[start:start + span] = chunk
    return out


def scenario(seed: int = 7, n_users: int = 30, events_per_phase: int = 400) -> list[list[SyntheticRecord]]:
    rng = random.Random(seed)
    users, merchants, devices_of = _population(rng, n_users)
    counter = iter(range(10**9))

    def make(ts: int, kind: str, lag_ms: int | None = None) -> SyntheticRecord:
        e = _event(rng, next(counter), ts, users, devices_of, merchants, f"s{seed}")
        return SyntheticRecord(e["user_id"], e, ts + (rng.randint(0, 20_000) if lag_ms is None else lag_ms), kind)

    def retry(r: SyntheticRecord, extra_ms: int) -> SyntheticRecord:
        return SyntheticRecord(r.key, dict(r.event), r.kafka_ms + extra_ms, "retry")

    # Phase 1: minutes 0-30.
    span1 = 30 * MINUTE
    p1 = [make(BASE_MS + sorted_ts, "on_time")
          for sorted_ts in sorted(rng.randrange(span1) for _ in range(events_per_phase))]
    p1 = _shuffle_locally(rng, p1)
    p1 += [retry(r, rng.randint(500, 4_000)) for r in rng.sample(p1, k=events_per_phase // 20)]
    now1 = max(r.kafka_ms for r in p1)
    p1 += invalid_records(rng, now1, users, devices_of, merchants, seed, "p1")
    max1 = max(r.event["timestamp"] for r in p1 if r.kind in ("on_time", "retry"))

    # Phase 2: minutes 30-50, plus late, out-of-order-but-on-time and cross-batch retries.
    wm1 = max1 - 10 * MINUTE
    later = 5 * MINUTE
    p2 = [make(BASE_MS + span1 + ts, "on_time")
          for ts in sorted(rng.randrange(20 * MINUTE) for _ in range(events_per_phase // 2))]
    p2 = _shuffle_locally(rng, p2)
    p2 += [make(wm1 - rng.randint(1, 15 * MINUTE), "late", lag_ms=later + 20 * MINUTE) for _ in range(25)]
    p2 += [make(wm1 + rng.randint(1_000, 8 * MINUTE), "out_of_order", lag_ms=later + 14 * MINUTE)
           for _ in range(25)]
    ahead = [r for r in p1 if r.kind == "on_time" and r.event["timestamp"] > wm1 + 1_000]
    behind = [r for r in p1 if r.kind == "on_time" and r.event["timestamp"] <= wm1]
    p2 += [retry(r, 15 * MINUTE) for r in rng.sample(ahead, k=min(15, len(ahead)))]   # deduplicated by state
    p2 += [retry(r, 25 * MINUTE) for r in rng.sample(behind, k=min(10, len(behind)))]  # late retries
    p2 += invalid_records(rng, max(r.kafka_ms for r in p2), users, devices_of, merchants, seed, "p2")

    # Phase 3: advance event time to minute 72; windows ending after minute 62 stay open.
    p3 = [make(BASE_MS + 50 * MINUTE + rng.randrange(22 * MINUTE), "on_time") for _ in range(60)]
    p3.append(make(BASE_MS + 72 * MINUTE, "advance"))
    return [p1, p2, p3]


def invalid_records(rng, now_ms, users, devices_of, merchants, seed, tag) -> list[SyntheticRecord]:
    """One record per quarantine reason that a JSON or Avro producer can actually emit."""
    def base(**changes):
        e = _event(rng, rng.randrange(10**6), now_ms - 60_000, users, devices_of, merchants, f"bad{seed}{tag}")
        e.update(changes)
        return e

    out = [
        SyntheticRecord("bad", base(user_id=""), now_ms, "invalid:missing_field"),
        SyntheticRecord("bad", base(device_id="   "), now_ms, "invalid:missing_field"),
        SyntheticRecord("bad", base(currency="gbp"), now_ms, "invalid:bad_currency"),
        SyntheticRecord("bad", base(amount=0.0), now_ms, "invalid:bad_amount"),
        SyntheticRecord("bad", base(amount=-12.5), now_ms, "invalid:bad_amount"),
        SyntheticRecord("bad", base(amount=float("nan")), now_ms, "invalid:bad_amount"),
        SyntheticRecord("bad", base(amount=5_000_000.0), now_ms, "invalid:bad_amount"),
        SyntheticRecord("bad", base(timestamp=-5), now_ms, "invalid:bad_timestamp"),
        # Two days ahead of its own ingestion time: if this reached the watermark every window would close.
        SyntheticRecord("bad", base(timestamp=now_ms + 2 * 24 * 60 * MINUTE), now_ms, "invalid:future_event_time"),
        SyntheticRecord("bad", base(schema_version=2), now_ms, "invalid:unsupported_schema_version"),
    ]
    return out


def json_bytes(record: SyntheticRecord, rng: random.Random | None = None) -> bytes:
    if record.raw is not None:
        return record.raw
    return json.dumps(record.event).encode()


def json_broken_records(now_ms: int) -> list[SyntheticRecord]:
    return [
        SyntheticRecord("bad", None, now_ms, "invalid:malformed_payload", raw=b"{not json"),
        SyntheticRecord("bad", None, now_ms, "invalid:malformed_payload", raw=b"\xff\xfe\x00binary"),
    ]


def counts_by_kind(phases: list[list[SyntheticRecord]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for phase in phases:
        for r in phase:
            out[r.kind] = out.get(r.kind, 0) + 1
    return out


def bulk_events(seed: int, n: int, n_users: int = 2_000, start_ms: int = BASE_MS,
                rate_per_s: float = 2_000.0) -> list[SyntheticRecord]:
    """Valid, nearly ordered events for throughput benchmarks (rate sets the event-time spacing)."""
    rng = random.Random(seed)
    users, merchants, devices_of = _population(rng, n_users)
    step = 1_000 / rate_per_s
    out = []
    for i in range(n):
        ts = start_ms + int(i * step)
        e = _event(rng, i, ts, users, devices_of, merchants, f"bulk{seed}")
        out.append(SyntheticRecord(e["user_id"], e, ts + rng.randint(0, 2_000), "on_time"))
    return out
