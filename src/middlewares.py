"""Aiogram middlewares (rate-limiting, RetryAfter/error guard) and pending-input state."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import CallbackQuery, Message, TelegramObject

if TYPE_CHECKING:
    from src.storage import Storage

LOGGER = logging.getLogger(__name__)


class UserTrackingMiddleware(BaseMiddleware):
    """Non-blocking RAM-debounced unique user tracker (0ms latency overhead)."""

    def __init__(
        self,
        storage: Storage,
        debounce_sec: float = 300.0,
        max_entries: int = 4096,
    ) -> None:
        self.storage = storage
        self.debounce_sec = max(1.0, float(debounce_sec))
        self.max_entries = max(64, int(max_entries))
        self._seen: OrderedDict[int, float] = OrderedDict()
        self._bg_tasks: set[asyncio.Task[None]] = set()

    async def _safe_touch(
        self, user_id: int, username: str | None, first_name: str | None
    ) -> None:
        try:
            await self.storage.touch_user(
                user_id=user_id,
                username=username,
                first_name=first_name,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("User tracking failed for %s: %s", user_id, exc)

    def _should_touch(self, user_id: int) -> bool:
        now = time.monotonic()
        last = self._seen.get(user_id)
        if last is not None and (now - last) < self.debounce_sec:
            self._seen.move_to_end(user_id)
            return False
        if len(self._seen) >= self.max_entries and user_id not in self._seen:
            self._seen.popitem(last=False)
        self._seen[user_id] = now
        self._seen.move_to_end(user_id)
        return True

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        from_user = getattr(event, "from_user", None)
        if from_user is not None and not getattr(from_user, "is_bot", False):
            uid = int(getattr(from_user, "id", 0) or 0)
            if uid and self._should_touch(uid):
                username = getattr(from_user, "username", None)
                first_name = getattr(from_user, "first_name", None)
                task = asyncio.create_task(
                    self._safe_touch(uid, username, first_name),
                    name=f"track_user_{uid}",
                )
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
        return await handler(event, data)


@dataclass(slots=True)
class PendingAction:
    kind: str  # "new_playlist" | "trim_range"
    payload: str = ""
    expires_at: float = 0.0


class PendingInputStore:
    """Lightweight bounded per-user pending input tracker (no heavy FSM backend needed)."""

    def __init__(self, ttl_sec: float = 300.0, max_entries: int = 512) -> None:
        self.ttl_sec = ttl_sec
        self.max_entries = max_entries
        self._items: OrderedDict[int, PendingAction] = OrderedDict()

    def set(self, user_id: int, kind: str, payload: str = "") -> None:
        if len(self._items) >= self.max_entries and user_id not in self._items:
            self._items.popitem(last=False)
        self._items[user_id] = PendingAction(
            kind=kind,
            payload=payload,
            expires_at=time.monotonic() + self.ttl_sec,
        )
        self._items.move_to_end(user_id)

    def peek(self, user_id: int) -> PendingAction | None:
        act = self._items.get(user_id)
        if act is None:
            return None
        if time.monotonic() >= act.expires_at:
            self._items.pop(user_id, None)
            return None
        return act

    def pop(self, user_id: int) -> PendingAction | None:
        act = self.peek(user_id)
        if act is not None:
            self._items.pop(user_id, None)
        return act

    def clear(self, user_id: int) -> None:
        self._items.pop(user_id, None)


class _TokenBucket:
    __slots__ = ("tokens", "last_refill")

    def __init__(self, capacity: float) -> None:
        self.tokens = capacity
        self.last_refill = time.monotonic()

    def consume(self, capacity: float, refill_per_sec: float) -> bool:
        now = time.monotonic()
        elapsed = max(0.0, now - self.last_refill)
        self.tokens = min(capacity, self.tokens + elapsed * refill_per_sec)
        self.last_refill = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


class RateLimitMiddleware(BaseMiddleware):
    """Per-user token-bucket anti-flood guard to protect Render 0.1 vCPU & Telegram quotas."""

    def __init__(
        self,
        msg_capacity: float = 4.0,
        msg_refill_per_sec: float = 1.0,
        cb_capacity: float = 10.0,
        cb_refill_per_sec: float = 4.0,
        max_users: int = 2048,
    ) -> None:
        self.msg_capacity = msg_capacity
        self.msg_refill = msg_refill_per_sec
        self.cb_capacity = cb_capacity
        self.cb_refill = cb_refill_per_sec
        self.max_users = max_users
        self._msg_buckets: OrderedDict[int, _TokenBucket] = OrderedDict()
        self._cb_buckets: OrderedDict[int, _TokenBucket] = OrderedDict()

    def _allow(
        self,
        buckets: OrderedDict[int, _TokenBucket],
        user_id: int,
        capacity: float,
        refill: float,
    ) -> bool:
        bucket = buckets.get(user_id)
        if bucket is None:
            if len(buckets) >= self.max_users:
                buckets.popitem(last=False)
            bucket = _TokenBucket(capacity)
            buckets[user_id] = bucket
        else:
            buckets.move_to_end(user_id)
        return bucket.consume(capacity, refill)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.from_user:
            uid = event.from_user.id
            if not self._allow(self._msg_buckets, uid, self.msg_capacity, self.msg_refill):
                try:
                    await event.answer("⏳ Слишком часто! Подождите секунду и попробуйте снова.")
                except Exception:  # noqa: BLE001
                    pass
                return None

        elif isinstance(event, CallbackQuery) and event.from_user:
            uid = event.from_user.id
            if not self._allow(self._cb_buckets, uid, self.cb_capacity, self.cb_refill):
                try:
                    await event.answer("⏳ Не так быстро!", show_alert=False)
                except Exception:  # noqa: BLE001
                    pass
                return None

        return await handler(event, data)


async def call_with_retry_after(
    factory: Callable[[], Awaitable[Any]],
    *,
    max_attempts: int = 3,
    extra_delay_sec: float = 0.5,
) -> Any:
    """Retry a single Telegram API call on TelegramRetryAfter, respecting full retry_after."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            return await factory()
        except TelegramRetryAfter as exc:
            if attempt + 1 >= attempts:
                raise
            wait = max(0.0, float(exc.retry_after)) + max(0.0, float(extra_delay_sec))
            LOGGER.warning(
                "Telegram flood limit hit (retry_after=%ss); waiting %.1fs before retry %d/%d",
                exc.retry_after,
                wait,
                attempt + 1,
                attempts - 1,
            )
            await asyncio.sleep(wait)
    return None


class ErrorGuardMiddleware(BaseMiddleware):
    """Handles Telegram errors gracefully without replaying handlers that may have side effects."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        try:
            return await handler(event, data)
        except TelegramRetryAfter as exc:
            retry_after = max(1, int(float(exc.retry_after)))
            LOGGER.warning(
                "Telegram flood limit hit (retry_after=%ss); skipping full handler replay.",
                exc.retry_after,
            )
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer(
                        f"⏳ Telegram временно ограничил запросы. Повторите через {retry_after} сек.",
                        show_alert=False,
                    )
                except Exception:  # noqa: BLE001
                    pass
            return None
        except TelegramBadRequest as exc:
            msg = str(exc).lower()
            if "message is not modified" in msg or "query is too old" in msg:
                return None
            LOGGER.warning("TelegramBadRequest in handler: %s", exc)
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer("⚠️ Не удалось обновить сообщение.", show_alert=False)
                except Exception:  # noqa: BLE001
                    pass
            return None
        except Exception:  # noqa: BLE001
            LOGGER.exception("Unhandled exception in Telegram update handler")
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer("❌ Внутренняя ошибка. Попробуйте ещё раз.", show_alert=True)
                except Exception:  # noqa: BLE001
                    pass
            return None
