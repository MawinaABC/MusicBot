"""Bounded TTL LRU cache and async single-flight request deduplication."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Generic, Hashable, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


class TTLCache(Generic[K, V]):
    """In-memory bounded LRU cache with per-entry TTL (safe for Render 512 MB RAM)."""

    def __init__(self, max_entries: int = 256, ttl_sec: float = 600.0) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl_sec = max(1.0, float(ttl_sec))
        self._data: OrderedDict[K, tuple[V, float]] = OrderedDict()

    def get(self, key: K) -> tuple[bool, V | None]:
        entry = self._data.get(key)
        if entry is None:
            return False, None
        value, expires_at = entry
        if time.monotonic() >= expires_at:
            self._data.pop(key, None)
            return False, None
        self._data.move_to_end(key)
        return True, value

    def set(self, key: K, value: V, ttl_sec: float | None = None) -> None:
        now = time.monotonic()
        ttl = self.ttl_sec if ttl_sec is None else max(1.0, float(ttl_sec))
        if key in self._data:
            self._data.move_to_end(key)
        else:
            while len(self._data) >= self.max_entries:
                self._data.popitem(last=False)
        self._data[key] = (value, now + ttl)

    def invalidate(self, key: K) -> None:
        self._data.pop(key, None)

    def clear(self) -> None:
        self._data.clear()

    def prune(self) -> int:
        now = time.monotonic()
        expired = [k for k, (_v, exp) in self._data.items() if now >= exp]
        for k in expired:
            self._data.pop(k, None)
        return len(expired)

    def __len__(self) -> int:
        return len(self._data)


class SingleFlight(Generic[K, V]):
    """Coalesce concurrent identical async operations into a single execution."""

    def __init__(self) -> None:
        self._inflight: dict[K, asyncio.Future[V]] = {}

    async def do(self, key: K, fn: Callable[[], Awaitable[V]]) -> V:
        existing = self._inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[V] = loop.create_future()
        self._inflight[key] = fut
        try:
            result = await fn()
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        else:
            if not fut.done():
                fut.set_result(result)
            return result
        finally:
            self._inflight.pop(key, None)
