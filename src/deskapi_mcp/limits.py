"""In-memory per-user state: the real-refund rate limit and the `/me` cache.

Both are keyed by a caller-chosen hashable. With stdio there is one process and one DeskAPI
user; the HTTP transport (C6) keys them by the mapped DeskAPI user, so each user has their
own window and their own cached identity. Nothing here is persisted: a restart resets the
window (documented in PLAN §6).
"""

import threading
import time
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import Any

Clock = Callable[[], float]


@dataclass(eq=False)
class Slot:
    """One reserved real refund. Identity-compared, so `release` removes exactly this one."""

    key: Hashable
    at: float
    released: bool = field(default=False)


class RefundRateLimiter:
    """At most `limit` real refunds per key in a rolling `window_seconds`.

    `try_acquire` reserves a slot *before* the real call, atomically (a plain lock: no
    awaits inside, so it is safe across asyncio tasks and threads). The caller releases the
    slot when no refund happened (preview mismatch, replay, a definite refusal by DeskAPI)
    and keeps it when one happened or may have happened (timeout).
    """

    def __init__(self, limit: int, window_seconds: float = 600.0, clock: Clock = time.monotonic):
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self.limit = limit
        self.window = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._slots: dict[Hashable, list[Slot]] = {}

    def _live(self, key: Hashable, now: float) -> list[Slot]:
        slots = [s for s in self._slots.get(key, []) if now - s.at < self.window]
        if slots:
            self._slots[key] = slots
        else:
            self._slots.pop(key, None)
        return slots

    def try_acquire(self, key: Hashable) -> tuple[Slot | None, int]:
        """`(slot, 0)` when allowed; `(None, seconds until the oldest slot expires)` if not."""
        with self._lock:
            now = self._clock()
            slots = self._live(key, now)
            if len(slots) >= self.limit:
                oldest = min(s.at for s in slots)
                return None, max(1, int(oldest + self.window - now + 0.999))
            slot = Slot(key, now)
            self._slots.setdefault(key, []).append(slot)
            return slot, 0

    def release(self, slot: Slot) -> None:
        with self._lock:
            if slot.released:
                return
            slot.released = True
            slots = self._slots.get(slot.key, [])
            self._slots[slot.key] = [s for s in slots if s is not slot]

    def used(self, key: Hashable) -> int:
        with self._lock:
            return len(self._live(key, self._clock()))


class MeCache:
    """`GET /me` per key, for `ttl` seconds. Failures are not cached."""

    def __init__(self, ttl: float = 60.0, clock: Clock = time.monotonic):
        self.ttl = ttl
        self._clock = clock
        self._entries: dict[Hashable, tuple[float, Any]] = {}

    async def get(self, key: Hashable, fetch: Callable[[], Awaitable[Any]]) -> Any:
        entry = self._entries.get(key)
        if entry is not None and self._clock() < entry[0]:
            return entry[1]
        value = await fetch()
        self._entries[key] = (self._clock() + self.ttl, value)
        return value

    def invalidate(self, key: Hashable | None = None) -> None:
        if key is None:
            self._entries.clear()
        else:
            self._entries.pop(key, None)
