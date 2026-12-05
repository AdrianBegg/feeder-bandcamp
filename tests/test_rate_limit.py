from __future__ import annotations

import pytest

from feeder.rate_limit import (
    RetryPolicy,
    TokenBucket,
    backoff_delay,
    parse_retry_after,
)


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self):
        return self.now

    async def sleep(self, seconds: float):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.mark.asyncio
async def test_token_bucket_allows_burst_then_waits():
    clock = FakeClock()
    bucket = TokenBucket(2.0, 3, clock=clock.time, sleep=clock.sleep)
    for _ in range(3):
        assert await bucket.acquire() == 0
    assert await bucket.acquire() == pytest.approx(0.5)
    assert clock.sleeps == [0.5]


@pytest.mark.asyncio
async def test_token_bucket_refills_over_time():
    clock = FakeClock()
    bucket = TokenBucket(2.0, 2, clock=clock.time, sleep=clock.sleep)
    await bucket.acquire()
    await bucket.acquire()
    clock.now += 1.0
    assert await bucket.acquire() == 0


def test_backoff_honours_retry_after_and_cap():
    assert backoff_delay(0, retry_after=30) == 30
    assert backoff_delay(2, base=5, factor=2) == 20
    assert backoff_delay(20, base=5, factor=2, maximum=300) == 300


def test_parse_retry_after_seconds_and_date():
    assert parse_retry_after("12") == 12
    assert parse_retry_after(None) is None
    assert parse_retry_after("not-a-date") is None


def test_retry_policy_records_delays():
    policy = RetryPolicy(base=5, factor=2, maximum=300)
    assert policy.delay(0, None) == 5
    assert policy.delay(1, 60) == 60
    assert policy.sleeps == [5, 60]
