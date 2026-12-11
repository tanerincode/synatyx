"""Shared helpers for the dashboard benchmark scripts (bench_seed, bench_dashboard)."""
from __future__ import annotations

from urllib.parse import urlparse

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class NotLocalError(ValueError):
    """Raised when a benchmark script is pointed at a non-local host."""


def require_local(host: str, what: str = "host") -> str:
    """Return the bare hostname if it is localhost/127.0.0.1/::1, else raise.

    Accepts a bare host, host:port or a full URL. The benchmark writes ~100k
    points and drops ctx_bench_* collections, so it must never run against a
    shared or production stack.
    """
    raw = (host or "").strip()
    if raw.lower() in LOCAL_HOSTS:  # bare "::1" does not survive URL parsing
        return raw.lower()
    parsed = urlparse(raw if "://" in raw else f"//{raw}")
    name = (parsed.hostname or "").lower()
    if name not in LOCAL_HOSTS:
        raise NotLocalError(
            f"refusing {what} {host!r}: the benchmark only talks to localhost/127.0.0.1"
        )
    return name
