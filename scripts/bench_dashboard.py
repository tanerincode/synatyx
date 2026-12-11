#!/usr/bin/env python3
"""Time every GET /dashboard/api/* endpoint of a LOCALLY running Synatyx server.

Run after bench_seed.py, with the server started against the same local stack:

    BENCH_ADMIN_KEY=bench-key python scripts/bench_dashboard.py \
        --base-url http://127.0.0.1:19000 --runs 10 --json bench-baseline.json

Prints p50/p95 latency and response size per endpoint, and writes the same data as
JSON with --json. Refuses any --base-url that is not localhost/127.0.0.1.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_common import NotLocalError, require_local  # noqa: E402

API = "/dashboard/api"


@dataclass(frozen=True)
class Probe:
    name: str
    path: str
    params: dict[str, Any] = field(default_factory=dict)
    # Several requests fired together and timed as ONE row (e.g. the Topbar users fan-out)
    fanout: tuple[tuple[str, dict[str, Any]], ...] = ()


@dataclass
class Result:
    name: str
    path: str
    params: dict[str, Any]
    runs: int
    errors: int
    status: int
    p50_ms: float | None
    p95_ms: float | None
    min_ms: float | None
    max_ms: float | None
    bytes: int
    retries: int = 0  # failed attempts retried before a successful one (see _until_ok)
    order_mode: str | None = None  # /items: "index" (Qdrant order_by) or "scan" (fallback)


def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolated percentile (pct in 0..100) of a non-empty list."""
    if not values:
        raise ValueError("percentile of empty list")
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    rank = (len(xs) - 1) * pct / 100
    lo = int(rank)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (rank - lo)


# The browser allows ~6 parallel connections per host; Shell.tsx fires its fan-out at once.
BROWSER_CONNECTIONS = 6


def build_plan(*, collection: str, index_collection: str | None, user: str | None,
               item_id: str | None, q: str, chunk_q: str, large_offset: int,
               mid_collection: str | None = None, all_collections: tuple[str, ...] = ()
               ) -> list[Probe]:
    """The probe list for the discovered collections. Pure, so it can be unit tested."""
    plan = [
        Probe("overview (warm, cached)", f"{API}/overview"),
        Probe("items default", f"{API}/items", {"collection": collection, "limit": 15}),
        Probe("items sorted importance", f"{API}/items",
              {"collection": collection, "sort": "-importance", "limit": 50}),
        Probe("items filtered", f"{API}/items",
              {"collection": collection, "layer": "L3", "origin": "user-stated",
               "include_deprecated": "true", "limit": 50, **({"user": user} if user else {})}),
        Probe("items q-search", f"{API}/items", {"collection": collection, "q": q, "limit": 15}),
        Probe("items deep offset", f"{API}/items",
              {"collection": collection, "offset": large_offset, "limit": 50}),
    ]
    if item_id:
        plan.append(Probe("item detail", f"{API}/items/{item_id}", {"collection": collection}))
    plan += [
        Probe("users (largest)", f"{API}/users", {"collection": collection}),
        Probe("graph", f"{API}/graph", {"collection": collection, "limit": 300}),
        Probe("hygiene", f"{API}/hygiene", {"collection": collection}),
        Probe("indexes (warm, cached)", f"{API}/indexes"),
    ]
    if mid_collection:
        # a collection that never got the newer payload indexes (only ctx_bench_0 does after
        # the backfill step): /items must still answer, with order_mode "scan"
        plan.append(Probe("items (collection without new indexes)", f"{API}/items",
                          {"collection": mid_collection, "limit": 15}))
        plan.append(Probe("users (mid collection)", f"{API}/users", {"collection": mid_collection}))
    plan.append(Probe("users single call (warm, cached)", f"{API}/users"))
    if index_collection:
        plan += [
            Probe("index_graph (warm, cached)", f"{API}/index_graph",
                  {"collection": index_collection}),
            Probe("index_chunks (warm, cached)", f"{API}/index_chunks",
                  {"collection": index_collection, "limit": 100}),
            Probe("index_chunks q (warm, cached)", f"{API}/index_chunks",
                  {"collection": index_collection, "q": chunk_q, "limit": 100}),
        ]
    plan += [
        Probe("tasks", f"{API}/tasks", {"status": "all"}),
        Probe("usage", f"{API}/usage", {"days": 30}),
        Probe("briefs", f"{API}/briefs"),
        Probe("skills", f"{API}/skills"),
    ]
    if all_collections:
        # Last, because it is the heaviest burst. Shell.tsx:119 (before the single call) -
        # Topbar user switcher: GET /users for every collection at once
        plan.append(Probe(
            f"users fan-out x{len(all_collections)} (Topbar)", f"{API}/users",
            {"collections": len(all_collections)},
            fanout=tuple((f"{API}/users", {"collection": c}) for c in all_collections),
        ))
    return plan


MAX_ATTEMPTS = 500


def _until_ok(fire: Callable[[], tuple[int, int]]) -> tuple[int, int, float, int]:
    """Call `fire() -> (status, bytes)` until it returns 200: (status, bytes, ms, retries).

    A burst endpoint (overview, the users fan-out) leaves the server's Qdrant connection pool
    holding connections Qdrant has already closed; the next requests to ANY endpoint then fail
    with 500 / a dropped connection until the pool drains (measured: ~40 failures after one
    overview call). Only the successful attempt is timed, and the failed ones are counted as
    `retries` and reported, not hidden. A 4xx is a real error and is not retried.
    """
    retries = 0
    while True:
        t0 = time.perf_counter()
        status, size = fire()
        ms = (time.perf_counter() - t0) * 1000
        if status == 200 or 400 <= status < 500 or retries >= MAX_ATTEMPTS:
            return status, size, ms, retries
        retries += 1


def _fanout_fire(client: Any, probe: Probe) -> Callable[[], tuple[int, int]]:
    """One fan-out with browser-like parallelism: (200 only if every request was 200, bytes)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(req: tuple[str, dict[str, Any]]) -> tuple[int, int]:
        try:
            r = client.get(req[0], params=req[1])
            return r.status_code, len(r.content)
        except Exception:  # noqa: BLE001
            return 0, 0

    def fire() -> tuple[int, int]:
        with ThreadPoolExecutor(max_workers=BROWSER_CONNECTIONS) as pool:
            out = list(pool.map(one, probe.fanout))
        bad = [code for code, _ in out if code != 200]
        return (200 if not bad else bad[0] or 500), sum(n for _, n in out)

    return fire


def _single_fire(client: Any, probe: Probe, seen: dict[str, Any] | None = None
                 ) -> Callable[[], tuple[int, int]]:
    def fire() -> tuple[int, int]:
        try:
            r = client.get(probe.path, params=probe.params)
            if seen is not None and r.status_code == 200 and probe.path.endswith("/items"):
                try:
                    seen["order_mode"] = r.json().get("order_mode")
                except Exception:  # noqa: BLE001 - not JSON: nothing to record
                    pass
            return r.status_code, len(r.content)
        except Exception:  # noqa: BLE001 - refused/reset/timeout
            return 0, 0

    return fire


def time_probe(client: Any, probe: Probe, runs: int, warmup: int,
               drain: Probe | None = None) -> Result:
    """Time `probe` `runs` times. When `drain` is given, that cheap probe is retried until it
    succeeds before every attempt, so stale pooled connections left by the previous (burst)
    request are used up outside the timed region; those failures count as `retries`."""
    seen: dict[str, Any] = {}
    fire = _fanout_fire(client, probe) if probe.fanout else _single_fire(client, probe, seen)
    drain_fire = _single_fire(client, drain) if drain else None

    def settle() -> int:
        return _until_ok(drain_fire)[3] if drain_fire else 0

    retried = 0
    for _ in range(warmup):
        retried += settle() + _until_ok(fire)[3]
    times: list[float] = []
    errors = 0
    status = 200
    size = 0
    for _ in range(runs):
        retried += settle()
        status, nbytes, ms, retries = _until_ok(fire)
        retried += retries
        if status == 200:
            times.append(ms)
            size = nbytes
        else:
            errors += 1
    return Result(
        probe.name, probe.path, probe.params, runs, errors, status,
        round(percentile(times, 50), 1) if times else None,
        round(percentile(times, 95), 1) if times else None,
        round(min(times), 1) if times else None,
        round(max(times), 1) if times else None,
        size, retried, seen.get("order_mode"),
    )


def cold_probes(*, collection: str) -> list[Probe]:
    """The requests whose cost on a cold server cache is the number that matters (the dashboard
    caches them for 30-60 s): overview, the indexes list, the one-call users list and the first
    /items page of a collection (its total count is cached)."""
    return [
        Probe("users single call (cold)", f"{API}/users"),
        Probe("indexes (cold)", f"{API}/indexes"),
        Probe("overview (cold)", f"{API}/overview"),
        Probe("items first page (cold)", f"{API}/items", {"collection": collection, "limit": 15}),
    ]


def run_cold(client: Any, probes: list[Probe], rounds: int, sleep_s: float,
             sleeper: Callable[[float], None] = time.sleep) -> list[Result]:
    """Genuinely cold samples: before every round sleep past the longest server cache TTL (60 s),
    then fire each probe once, in order, with no warmup and no draining request in between
    (a drain would warm a cache). `rounds` samples per probe. A failed attempt is retried and
    counted, as in time_probe, but only the successful attempt is timed."""
    samples: dict[str, list[float]] = {p.name: [] for p in probes}
    meta: dict[str, dict[str, Any]] = {p.name: {"errors": 0, "retries": 0, "bytes": 0,
                                                "status": 200, "mode": None} for p in probes}
    for _ in range(rounds):
        sleeper(sleep_s)
        for probe in probes:
            seen: dict[str, Any] = {}
            status, nbytes, ms, retries = _until_ok(_single_fire(client, probe, seen))
            m = meta[probe.name]
            m["retries"] += retries
            m["status"] = status
            if status == 200:
                samples[probe.name].append(ms)
                m["bytes"] = nbytes
                m["mode"] = seen.get("order_mode") or m["mode"]
            else:
                m["errors"] += 1
    out = []
    for probe in probes:
        xs, m = samples[probe.name], meta[probe.name]
        out.append(Result(
            probe.name, probe.path, probe.params, rounds, m["errors"], m["status"],
            round(percentile(xs, 50), 1) if xs else None,
            round(percentile(xs, 95), 1) if xs else None,
            round(min(xs), 1) if xs else None, round(max(xs), 1) if xs else None,
            m["bytes"], m["retries"], m["mode"],
        ))
    return out


def render_table(results: list[Result]) -> str:
    rows = [("endpoint", "p50 ms", "p95 ms", "max ms", "bytes", "err")]
    for r in results:
        rows.append((
            r.name + (f" [{r.order_mode}]" if r.order_mode else ""),
            "-" if r.p50_ms is None else f"{r.p50_ms:.1f}",
            "-" if r.p95_ms is None else f"{r.p95_ms:.1f}",
            "-" if r.max_ms is None else f"{r.max_ms:.1f}",
            f"{r.bytes:,}",
            str(r.errors) if r.errors else "",
        ))
    w = [max(len(row[i]) for row in rows) for i in range(6)]
    lines = []
    for n, row in enumerate(rows):
        cells = (c.ljust(w[0]) if i == 0 else c.rjust(w[i]) for i, c in enumerate(row))
        lines.append("  ".join(cells))
        if n == 0:
            lines.append("  ".join("-" * x for x in w))
    return "\n".join(lines)


def discover(client: Any) -> dict[str, Any]:
    """Find the benchmark collections, a user, an item id and a chunk symbol."""
    def get(path: str, **params: Any) -> Any:
        """GET JSON, retrying through stale-connection failures (see _until_ok)."""
        holder: dict[str, Any] = {}

        def fire() -> tuple[int, int]:
            try:
                r = client.get(path, params=params)
            except Exception:  # noqa: BLE001
                return 0, 0
            holder["r"] = r
            return r.status_code, len(r.content)

        status, _, _, _ = _until_ok(fire)
        if status != 200:
            sys.exit(f"discovery failed: GET {path} -> {status}")
        return holder["r"].json()

    ov = get(f"{API}/overview")
    cols = [c for c in ov.get("collections", [])
            if c["collection"].startswith("ctx_bench_") and not c.get("is_user_global")]
    if not cols:
        sys.exit("no ctx_bench_* collections found: run scripts/bench_seed.py first "
                 "against the same Qdrant the server uses")
    ranked = sorted((c for c in cols if c.get("total", 0) > 0), key=lambda c: c["total"])
    collection = (ranked or cols)[-1]["collection"]
    mid_collection = ranked[len(ranked) // 2]["collection"] if ranked else None
    first = get(f"{API}/items", collection=collection, limit=1)
    item = (first.get("items") or [{}])[0]
    idx = get(f"{API}/indexes").get("indexes", [])
    index_collection = max(idx, key=lambda i: i.get("chunks", 0))["collection"] if idx else None
    chunk_q = "def"
    if index_collection:
        ch = get(f"{API}/index_chunks", collection=index_collection, limit=1)
        sym = ((ch.get("chunks") or [{}])[0]).get("symbol")
        chunk_q = sym or chunk_q
    return {"collection": collection, "index_collection": index_collection,
            "mid_collection": mid_collection,
            "all_collections": tuple(c["collection"] for c in cols),
            "user": item.get("user_id"), "item_id": item.get("id"), "chunk_q": chunk_q}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--base-url", default=os.environ.get("BENCH_BASE_URL", "http://127.0.0.1:9000"),
                   help="local server URL (env BENCH_BASE_URL, default %(default)s)")
    p.add_argument("--key-env", default="BENCH_ADMIN_KEY",
                   help="name of the env var holding the admin key (default %(default)s)")
    p.add_argument("--runs", type=int, default=10)
    p.add_argument("--warmup", type=int, default=1)
    p.add_argument("--q", default="latency", help="word for the items q-search probe")
    p.add_argument("--deep-offset", type=int, default=3000,
                   help="offset of the 'items deep offset' probe; keep it below the active "
                        "items of the largest collection (3,326 in the default seed)")
    p.add_argument("--cold", type=int, default=0, metavar="N",
                   help="also take N genuinely cold samples of overview, indexes, the one-call "
                        "users list and the first /items page (see --cold-sleep)")
    p.add_argument("--cold-sleep", type=float, default=65.0,
                   help="seconds to sleep before every cold round: longer than the dashboard's "
                        "longest cache TTL (60 s), so every cache has expired "
                        "(default %(default)s)")
    p.add_argument("--only", default="",
                   help="comma-separated substrings; time only probes whose name contains one")
    p.add_argument("--timeout", type=float, default=120.0)
    p.add_argument("--json", dest="json_path", help="also write results to this file")
    a = p.parse_args(argv)
    require_local(a.base_url, "--base-url")
    return a


def main() -> None:
    import httpx

    try:
        args = parse_args()
    except NotLocalError as exc:
        sys.exit(f"error: {exc}")
    key = os.environ.get(args.key_env, "")
    headers = {"X-Auth-Key": key} if key else {}
    with httpx.Client(base_url=args.base_url, headers=headers, timeout=args.timeout) as client:
        found = discover(client)
        plan = build_plan(q=args.q, large_offset=args.deep_offset, **found)
        drain = next((p for p in plan if p.name == "users (mid collection)"), None)
        if args.only:
            wanted = [w.strip() for w in args.only.split(",") if w.strip()]
            plan = [p for p in plan if any(w in p.name for w in wanted)]
        cold: list[Result] = []
        if args.cold:  # first: right after the sleep the caches are empty, before any warmup
            cold = run_cold(client, cold_probes(collection=found["collection"]),
                            args.cold, args.cold_sleep)
        results = cold + [time_probe(client, pr, args.runs, args.warmup, drain) for pr in plan]
    found_short = {k: v for k, v in found.items() if k != "all_collections"}
    found_short["collections"] = len(found["all_collections"])
    print(f"server {args.base_url}  runs {args.runs} (+{args.warmup} warmup)\n"
          f"{json.dumps(found_short)}\n")
    print(render_table(results))
    retried = sum(r.retries for r in results)
    if retried:
        print(f"\nnote: {retried} failed attempts were retried before a successful timed run "
              "(stale Qdrant connections after a burst endpoint); per-endpoint counts are "
              "`retries` in the JSON")
    if args.json_path:
        p50s = [r.p50_ms for r in results if r.p50_ms is not None] or [0]
        out = {"base_url": args.base_url, "runs": args.runs, "discovered": found_short,
               "median_of_p50_ms": round(statistics.median(p50s), 1),
               "results": [asdict(r) for r in results]}
        Path(args.json_path).write_text(json.dumps(out, indent=2))
        print(f"\nwrote {args.json_path}")


if __name__ == "__main__":
    main()
