"""Async token-bucket rate limiting and retry/backoff helpers."""

from __future__ import annotations

import asyncio
import email.utils
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, TypeVar

T = TypeVar("T")


class TokenBucket:
    """A classic token bucket with an injectable clock and sleeper."""

    def __init__(
        self,
        rate: float,
        burst: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        if burst < 1:
            raise ValueError("burst must be at least 1")
        self.rate = rate
        self.burst = burst
        self._clock = clock
        self._sleep = sleep
        self._tokens = float(burst)
        self._updated = clock()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: float = 1.0) -> float:
        """Wait until `tokens` are available and consume them.

        Returns the total time spent waiting, which makes timing testable.
        """
        if tokens > self.burst:
            raise ValueError("cannot acquire more than the burst size")
        waited = 0.0
        async with self._lock:
            while True:
                now = self._clock()
                elapsed = max(0.0, now - self._updated)
                self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
                self._updated = now
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                deficit = tokens - self._tokens
                delay = deficit / self.rate
                waited += delay
                await self._sleep(delay)


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    if not value:
        return None
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    reference = now or datetime.now(timezone.utc)
    return max(0.0, (parsed - reference).total_seconds())


def backoff_delay(
    attempt: int,
    *,
    base: float = 5.0,
    factor: float = 2.0,
    maximum: float = 300.0,
    retry_after: float | None = None,
) -> float:
    exponential = min(maximum, base * (factor**attempt))
    if retry_after is not None:
        return min(maximum, max(exponential, retry_after))
    return exponential


@dataclass
class RateLimiter:
    """Two independent lanes, matching the intent's Bandcamp/Songkick split."""

    bandcamp: TokenBucket
    songkick: TokenBucket

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> "RateLimiter":
        return cls(
            bandcamp=TokenBucket(
                config.bandcamp_rps,
                config.bandcamp_burst,
                clock=clock,
                sleep=sleep,
            ),
            songkick=TokenBucket(
                config.songkick_rps,
                config.songkick_burst,
                clock=clock,
                sleep=sleep,
            ),
        )


@dataclass
class RetryPolicy:
    base: float = 5.0
    factor: float = 2.0
    maximum: float = 300.0
    max_retries: int = 5
    sleeps: list[float] = field(default_factory=list)

    def delay(self, attempt: int, retry_after: float | None) -> float:
        value = backoff_delay(
            attempt,
            base=self.base,
            factor=self.factor,
            maximum=self.maximum,
            retry_after=retry_after,
        )
        self.sleeps.append(value)
        return value
