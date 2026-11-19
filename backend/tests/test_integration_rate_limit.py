"""Rate limiting against a real Redis: the abuse protection a public demo relies on."""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.integration


@pytest.fixture
def limiter(monkeypatch):
    from redis.exceptions import RedisError

    from app.core import rate_limit
    from app.core.config import settings

    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    # The client is cached per process and bound to the loop that created it;
    # each test runs on a fresh loop.
    monkeypatch.setattr(rate_limit, "_redis", None)
    try:
        import redis

        redis.Redis.from_url(str(settings.REDIS_URL), socket_connect_timeout=1).ping()
    except (RedisError, OSError):
        pytest.skip("no Redis reachable")
    return rate_limit


async def test_requests_over_the_limit_get_429_with_retry_after(limiter):
    key = f"test:{uuid.uuid4()}"
    for _ in range(3):
        await limiter.enforce_rate_limit(key, 3)

    with pytest.raises(HTTPException) as exc:
        await limiter.enforce_rate_limit(key, 3)
    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == "60"


async def test_limits_are_per_key(limiter):
    a, b = f"test:{uuid.uuid4()}", f"test:{uuid.uuid4()}"
    for _ in range(2):
        await limiter.enforce_rate_limit(a, 2)
    await limiter.enforce_rate_limit(b, 2)  # another user is unaffected


async def test_a_redis_outage_fails_open(limiter, monkeypatch):
    class DownRedis:
        async def incr(self, key):
            raise OSError("connection refused")

    monkeypatch.setattr(limiter, "get_redis", lambda: DownRedis())
    await limiter.enforce_rate_limit(f"test:{uuid.uuid4()}", 1)  # no exception


async def test_the_login_endpoint_is_limited_per_ip(limiter, client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "RATE_LIMIT_LOGIN_PER_MINUTE", 3)
    email = f"nobody-{uuid.uuid4().hex[:8]}@example.com"
    codes = [
        (
            await client.post("/api/v1/auth/login", data={"username": email, "password": "wrong"})
        ).status_code
        for _ in range(4)
    ]
    assert 429 not in codes[:3]
    assert codes[3] == 429
