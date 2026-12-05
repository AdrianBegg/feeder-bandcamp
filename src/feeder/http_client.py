"""Async adapter around :mod:`requests` for Bandcamp.

Bandcamp's edge currently challenges the TLS/HTTP fingerprint used by
httpx/httpcore with an HTML page, while it serves the same API to
requests/urllib3. Requests is synchronous, so calls are moved to a worker
thread and serialized; the gateway already has a token-bucket rate limiter.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)


class AsyncRequestsSession:
    def __init__(
        self,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.session = requests.Session()
        self.session.headers.update(headers or {})
        self.timeout = timeout
        self._lock = asyncio.Lock()

    @property
    def cookies(self):
        return self.session.cookies

    async def request(self, method: str, url: str, **kwargs: Any):
        async with self._lock:
            logger.debug("upstream %s %s", method, url)
            try:
                return await asyncio.to_thread(self._request, method, url, kwargs)
            except Exception as error:
                logger.warning("upstream %s %s failed: %r", method, url, error)
                raise

    def _request(self, method: str, url: str, kwargs: dict[str, Any]):
        return self.session.request(method, url, timeout=self.timeout, **kwargs)

    async def aclose(self) -> None:
        await asyncio.to_thread(self.session.close)
