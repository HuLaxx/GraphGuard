"""Tests for ml/serving/rate_limiter.py (token bucket + FastAPI middleware)."""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("structlog")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from ml.serving import rate_limiter as rl  # noqa: E402

VALID_KEY = "valid-key-0123456789abcdef0123"


def _app(limiter, **kwargs) -> FastAPI:
    app = FastAPI()
    app.add_middleware(rl.RateLimitMiddleware, limiter=limiter, **kwargs)

    @app.post("/score")
    def score():
        return {"ok": True}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app


def test_token_bucket_allows_burst_then_blocks_with_retry_after():
    limiter = rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=3)

    async def run():
        return [await limiter.is_allowed("client") for _ in range(4)]

    results = asyncio.run(run())
    assert [allowed for allowed, _ in results] == [True, True, True, False]
    blocked_headers = results[-1][1]
    assert blocked_headers["X-RateLimit-Remaining"] == "0"
    assert int(blocked_headers["Retry-After"]) >= 1
    assert "Retry-After" not in results[0][1]


def test_token_bucket_refills_over_time(monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr(rl.time, "time", lambda: clock["now"])
    limiter = rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=1)  # 1 token / second

    async def run():
        first = await limiter.is_allowed("c")
        second = await limiter.is_allowed("c")
        clock["now"] += 1.01
        third = await limiter.is_allowed("c")
        return first[0], second[0], third[0]

    assert asyncio.run(run()) == (True, False, True)


def test_buckets_are_independent_per_client():
    limiter = rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=1)

    async def run():
        return (await limiter.is_allowed("a"))[0], (await limiter.is_allowed("b"))[0]

    assert asyncio.run(run()) == (True, True)


def test_middleware_returns_429_and_exempts_health():
    client = TestClient(_app(rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=2)))
    codes = [client.post("/score", headers={"X-API-Key": VALID_KEY}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    blocked = client.post("/score", headers={"X-API-Key": VALID_KEY})
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"]
    assert blocked.json()["detail"].startswith("Rate limit exceeded")
    # Health and metrics are never throttled.
    assert all(client.get("/health").status_code == 200 for _ in range(5))


def test_raw_api_key_never_becomes_the_bucket_id():
    seen = []

    class Recorder(rl.InMemoryRateLimiter):
        async def is_allowed(self, client_key):
            seen.append(client_key)
            return await super().is_allowed(client_key)

    client = TestClient(_app(Recorder(requests_per_minute=600, burst_size=10)))
    client.post("/score", headers={"X-API-Key": VALID_KEY})
    assert seen and seen[0].startswith("api:")
    assert VALID_KEY[:8] not in seen[0]


def test_invalid_keys_share_the_ip_bucket_so_rotation_buys_nothing():
    app = _app(rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=2),
               api_key_validator=lambda key: key == VALID_KEY)
    client = TestClient(app)
    codes = [client.post("/score", headers={"X-API-Key": f"made-up-{i}"}).status_code for i in range(4)]
    assert codes == [200, 200, 429, 429]
    # A valid key has its own bucket and is unaffected by the junk traffic.
    assert client.post("/score", headers={"X-API-Key": VALID_KEY}).status_code == 200


def test_forwarded_for_is_ignored_unless_trusted():
    untrusted = TestClient(_app(rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=1),
                                trust_forwarded_for=False))
    first = untrusted.post("/score", headers={"X-Forwarded-For": "203.0.113.1"}).status_code
    second = untrusted.post("/score", headers={"X-Forwarded-For": "203.0.113.2"}).status_code
    assert (first, second) == (200, 429)

    trusted = TestClient(_app(rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=1),
                              trust_forwarded_for=True))
    first = trusted.post("/score", headers={"X-Forwarded-For": "203.0.113.1"}).status_code
    second = trusted.post("/score", headers={"X-Forwarded-For": "203.0.113.2"}).status_code
    assert (first, second) == (200, 200)


def test_redis_limiter_sliding_window_and_fail_open():
    class FakePipe:
        def __init__(self, store, key):
            self.store, self.key, self.ops = store, key, []

        def zremrangebyscore(self, key, lo, hi):
            self.store[key] = [t for t in self.store.get(key, []) if not lo <= t <= hi]

        def zcard(self, key):
            self.ops.append(len(self.store.get(key, [])))

        def zadd(self, key, mapping):
            self.store.setdefault(key, []).extend(mapping.values())

        def expire(self, key, ttl):
            pass

        def execute(self):
            return [None, self.ops[0], None, None]

    class FakeRedis:
        def __init__(self):
            self.store = {}

        def pipeline(self):
            return FakePipe(self.store, None)

    limiter = rl.RedisRateLimiter(FakeRedis(), requests_per_minute=2)

    async def run():
        return [await limiter.is_allowed("k") for _ in range(3)]

    results = asyncio.run(run())
    assert [a for a, _ in results] == [True, True, False]
    assert results[-1][1]["Retry-After"] == str(limiter.window_seconds)

    class BrokenRedis:
        def pipeline(self):
            raise ConnectionError("redis down")

    allowed, headers = asyncio.run(rl.RedisRateLimiter(BrokenRedis()).is_allowed("k"))
    assert allowed is True and headers == {}  # documented fail-open behaviour


def test_new_client_first_request_allowed_with_burst_of_one(monkeypatch):
    """Regression: a defaultdict bucket stamped after `now` denied the first request."""
    limiter = rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=1)
    assert asyncio.run(limiter.is_allowed("fresh"))[0] is True
    # A clock stepping backwards must not drain the bucket below zero refill.
    clock = {"now": 5_000.0}
    monkeypatch.setattr(rl.time, "time", lambda: clock["now"])
    stepped = rl.InMemoryRateLimiter(requests_per_minute=60, burst_size=2)
    asyncio.run(stepped.is_allowed("c"))
    clock["now"] -= 30
    allowed, headers = asyncio.run(stepped.is_allowed("c"))
    assert allowed is True and headers["X-RateLimit-Remaining"] == "0"
