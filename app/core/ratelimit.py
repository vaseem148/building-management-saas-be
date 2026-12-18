"""In-memory sliding-window rate limiter (per instance).

Good enough for brute-force protection on login and for capping AI calls. With several instances
each one enforces its own window; a shared store (Redis, or a Postgres UNLOGGED table) would make
the limit global.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Awaitable, Callable

from fastapi import Request

from app.core.errors import RateLimitedError


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: float = 60.0, max_keys: int = 50_000) -> None:
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._hits: dict[str, deque[float]] = {}

    def hit(self, key: str, now: float | None = None) -> bool:
        """Records a hit; returns False when the key is over its limit."""
        moment = time.monotonic() if now is None else now
        bucket = self._hits.get(key)
        if bucket is None:
            if len(self._hits) >= self.max_keys:
                self._hits.clear()  # crude memory cap; only matters under an attack
            bucket = self._hits[key] = deque()
        while bucket and bucket[0] <= moment - self.window:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return False
        bucket.append(moment)
        return True

    def reset(self) -> None:
        self._hits.clear()


def client_ip(request: Request) -> str:
    # uvicorn --proxy-headers already resolved X-Forwarded-For into request.client.
    return request.client.host if request.client else "unknown"


def rate_limit(limiter: SlidingWindowLimiter, scope: str) -> Callable[[Request], Awaitable[None]]:
    async def dependency(request: Request) -> None:
        if not limiter.hit(f"{scope}:{client_ip(request)}"):
            raise RateLimitedError("Too many requests, please slow down and try again in a minute")

    return dependency
