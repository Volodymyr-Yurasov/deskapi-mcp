"""`RefundRateLimiter` and `MeCache` (C4)."""

import threading

import pytest

from deskapi_mcp.limits import MeCache, RefundRateLimiter


class Clock:
    def __init__(self):
        self.now = 50.0

    def __call__(self):
        return self.now


def test_limiter_window_and_retry_after():
    clock = Clock()
    lim = RefundRateLimiter(limit=2, window_seconds=600, clock=clock)
    a, _ = lim.try_acquire("u")
    clock.now += 100
    b, _ = lim.try_acquire("u")
    assert a and b and lim.used("u") == 2
    slot, retry = lim.try_acquire("u")
    assert slot is None and retry == 500
    clock.now += 500  # first slot is exactly 600 s old: expired
    slot, _ = lim.try_acquire("u")
    assert slot is not None and lim.used("u") == 2


def test_limiter_release():
    lim = RefundRateLimiter(limit=1, window_seconds=600, clock=Clock())
    slot, _ = lim.try_acquire(1)
    lim.release(slot)
    lim.release(slot)  # twice is harmless
    assert lim.used(1) == 0
    assert lim.try_acquire(1)[0] is not None


def test_limiter_threads():
    lim = RefundRateLimiter(limit=5, window_seconds=600)
    got = []
    barrier = threading.Barrier(20)

    def worker():
        barrier.wait()
        slot, _ = lim.try_acquire("u")
        if slot is not None:
            got.append(slot)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 5


@pytest.mark.parametrize("limit", [0, -1])
def test_limiter_rejects_bad_limit(limit):
    with pytest.raises(ValueError):
        RefundRateLimiter(limit=limit)


async def test_me_cache_per_key_and_ttl():
    clock = Clock()
    cache = MeCache(ttl=60, clock=clock)
    calls = []

    def fetcher(value):
        async def fetch():
            calls.append(value)
            return {"id": value}

        return fetch

    assert await cache.get("a", fetcher(1)) == {"id": 1}
    assert await cache.get("a", fetcher(2)) == {"id": 1}
    assert await cache.get("b", fetcher(3)) == {"id": 3}
    clock.now += 61
    assert await cache.get("a", fetcher(4)) == {"id": 4}
    assert calls == [1, 3, 4]
    cache.invalidate("a")
    assert await cache.get("a", fetcher(5)) == {"id": 5}


async def test_me_cache_does_not_store_failures():
    cache = MeCache(ttl=60, clock=Clock())

    async def boom():
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        await cache.get("a", boom)

    async def ok():
        return {"id": 1}

    assert await cache.get("a", ok) == {"id": 1}
