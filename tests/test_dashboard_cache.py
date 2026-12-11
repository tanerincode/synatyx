from __future__ import annotations

import asyncio

import pytest

from src.transports.mcp.dashboard.cache import TTLCache


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_value_cached_until_ttl_then_recomputed() -> None:
    clock = Clock()
    cache = TTLCache(clock)
    calls = 0

    async def compute() -> int:
        nonlocal calls
        calls += 1
        return calls

    assert await cache.get_or_compute("k", 10, compute) == 1
    clock.now = 9.9
    assert await cache.get_or_compute("k", 10, compute) == 1
    clock.now = 10.1
    assert await cache.get_or_compute("k", 10, compute) == 2
    assert calls == 2


async def test_keys_are_independent() -> None:
    cache = TTLCache(Clock())

    async def a() -> str:
        return "a"

    async def b() -> str:
        return "b"

    assert await cache.get_or_compute("a", 5, a) == "a"
    assert await cache.get_or_compute("b", 5, b) == "b"


async def test_single_flight_shares_one_computation() -> None:
    cache = TTLCache(Clock())
    calls = 0
    gate = asyncio.Event()

    async def compute() -> int:
        nonlocal calls
        calls += 1
        await gate.wait()
        return 42

    tasks = [asyncio.create_task(cache.get_or_compute("k", 5, compute)) for _ in range(5)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(*tasks) == [42] * 5
    assert calls == 1


async def test_failure_is_shared_but_not_cached() -> None:
    cache = TTLCache(Clock())
    calls = 0
    gate = asyncio.Event()

    async def boom() -> int:
        nonlocal calls
        calls += 1
        await gate.wait()
        raise RuntimeError("down")

    waiters = [asyncio.create_task(cache.get_or_compute("k", 5, boom)) for _ in range(3)]
    await asyncio.sleep(0)
    gate.set()
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(r, RuntimeError) for r in results) and calls == 1

    async def ok() -> int:
        return 7

    assert await cache.get_or_compute("k", 5, ok) == 7  # next call retries


async def test_invalidate_by_prefix() -> None:
    cache = TTLCache(Clock())
    n = {"x": 0, "y": 0}

    def make(key: str):
        async def compute() -> int:
            n[key] += 1
            return n[key]
        return compute

    await cache.get_or_compute("overview", 60, make("x"))
    await cache.get_or_compute("collections", 60, make("y"))
    cache.invalidate("over")
    assert await cache.get_or_compute("overview", 60, make("x")) == 2
    assert await cache.get_or_compute("collections", 60, make("y")) == 1  # untouched
    cache.invalidate()
    assert await cache.get_or_compute("collections", 60, make("y")) == 2


async def test_invalidate_during_flight_does_not_store_stale_value() -> None:
    cache = TTLCache(Clock())
    gate = asyncio.Event()
    n = 0

    async def compute() -> int:
        nonlocal n
        n += 1
        mine = n
        await gate.wait()
        return mine

    task = asyncio.create_task(cache.get_or_compute("k", 60, compute))
    await asyncio.sleep(0)
    cache.invalidate("k")
    gate.set()
    assert await task == 1  # the in-flight caller still gets its answer

    assert await cache.get_or_compute("k", 60, compute) == 2  # but it was not stored


async def test_cancelled_computation_propagates() -> None:
    cache = TTLCache(Clock())

    async def slow() -> int:
        await asyncio.sleep(10)
        return 1

    task = asyncio.create_task(cache.get_or_compute("k", 5, slow))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    async def ok() -> int:
        return 2

    assert await cache.get_or_compute("k", 5, ok) == 2
