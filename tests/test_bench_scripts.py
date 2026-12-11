"""Pure-logic tests for scripts/bench_seed.py and scripts/bench_dashboard.py.

No Qdrant/Postgres/server is needed: payload generation, the localhost guard,
percentiles and the probe plan are all I/O-free.
"""
from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

_SCRIPTS = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))


def _load(name: str):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[name] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


bench_common = _load("bench_common")
bench_seed = _load("bench_seed")
bench_dashboard = _load("bench_dashboard")

CFG = bench_seed.SeedConfig(seed=7)


# ── payload generator ────────────────────────────────────────────────────────


async def _upsert_payload_keys() -> set[str]:
    """Keys that the real QdrantStorage.upsert writes (client call captured)."""
    from src.models.context import ContextItem
    from src.models.memory_layer import MemoryLayer
    from src.storage.qdrant import QdrantStorage

    storage = QdrantStorage(collection_name="ctx_bench_0")
    storage._client.upsert = AsyncMock()  # type: ignore[method-assign]
    item = ContextItem(
        user_id="u", content="x", memory_layer=MemoryLayer.L3, embedding=[0.0] * 4,
    )
    await storage.upsert(item)
    point = storage._client.upsert.call_args.kwargs["points"][0]
    return set(point.payload)


async def test_item_payload_has_exactly_the_keys_upsert_writes() -> None:
    expected = await _upsert_payload_keys()
    for i in range(300):
        _, payload = bench_seed.make_item(CFG, 0, i)
        extra = set(payload) - expected
        # deprecate() adds these two on top of upsert's payload
        assert extra <= {"deprecated_at", "deprecated_reason"}
        assert expected <= set(payload)
        assert payload["is_deprecated"] == bool(extra)


def test_item_payload_values_are_well_formed() -> None:
    for i in range(300):
        pid, p = bench_seed.make_item(CFG, 3, i)
        uuid.UUID(pid)
        assert p["project"] == "bench_3"
        assert p["memory_layer"] in {"L2", "L3"}
        assert 0.0 <= p["importance"] <= 1.0
        assert p["metadata"]["origin"]
        datetime.fromisoformat(p["created_at"])
        if "file_hashes" in p["metadata"]:
            assert set(p["metadata"]["file_hashes"]) == set(p["metadata"]["files"])


def test_generation_is_deterministic_and_seed_dependent() -> None:
    a = [bench_seed.make_item(CFG, 1, i) for i in range(50)]
    b = [bench_seed.make_item(CFG, 1, i) for i in range(50)]
    other = [bench_seed.make_item(bench_seed.SeedConfig(seed=8), 1, i) for i in range(50)]
    assert a == b
    assert a != other


def test_mix_covers_layers_users_pinned_deprecated_and_types() -> None:
    items = [bench_seed.make_item(CFG, 2, i)[1] for i in range(1500)]
    assert {p["memory_layer"] for p in items} == {"L2", "L3"}
    assert len({p["user_id"] for p in items}) >= 3
    assert any(p["is_pinned"] for p in items)
    assert any(p["is_deprecated"] for p in items)
    assert any(p["metadata"].get("file_hashes") for p in items)
    assert {p["metadata"].get("type") for p in items} >= {None, "decision", "attempt"}


def test_created_at_is_not_monotonic_in_id_order() -> None:
    """Qdrant scrolls in point-id order; the dates must not follow it."""
    items = sorted(bench_seed.make_item(CFG, 0, i) for i in range(500))
    dates = [p["created_at"] for _, p in items]
    assert dates != sorted(dates)
    assert dates != sorted(dates, reverse=True)
    # spread over about a year
    span = datetime.fromisoformat(max(dates)) - datetime.fromisoformat(min(dates))
    assert span.days > 300


def test_default_plan_mirrors_production_shape() -> None:
    cfg = bench_seed.SeedConfig()
    sizes = bench_seed.plan_sizes(cfg)
    isizes = bench_seed.plan_index_sizes(cfg)
    assert len(sizes) == len(isizes) == 336
    # 673 collections (336 memory + 336 index + users), 370 (55%) empty
    total = len(sizes) + len(isizes) + 1
    empty = sum(1 for x in sizes + isizes if x == 0)
    assert total == 673 and empty == 370
    # memory: largest ~3,800, a handful 900-2,500, the rest under 300
    assert sizes[0] == 3800
    nonzero = sorted(x for x in sizes[1:] if x)
    assert sum(1 for x in nonzero if x >= 900) == 5
    assert all(900 <= x <= 2500 or x < 300 for x in nonzero)
    # index twins: most empty, largest ~39k, four of 5k-13k
    assert isizes[0] == 39_000
    assert sum(1 for x in isizes if x == 0) > len(isizes) // 2
    assert sum(1 for x in isizes if 5_000 <= x <= 13_000) == 4
    assert sizes == bench_seed.plan_sizes(cfg) and isizes == bench_seed.plan_index_sizes(cfg)


def test_old_one_big_collection_shape_still_possible() -> None:
    cfg, _ = bench_seed.parse_args([
        "--collections", "20", "--large", "50000", "--medium-min", "10000",
        "--medium-max", "10000", "--medium-count", "3", "--small-max", "2500",
        "--memory-empty-frac", "0", "--index-sizes", "2000,8000,20000",
    ])
    sizes = bench_seed.plan_sizes(cfg)
    assert len(sizes) == 20 and sizes[0] == 50_000
    assert sorted(sizes, reverse=True)[1:4] == [10_000] * 3
    assert all(x > 0 for x in sizes)
    assert bench_seed.plan_index_sizes(cfg) == [2000, 8000, 20000]


def test_unindexed_are_nonempty_and_exact_count() -> None:
    cfg = bench_seed.SeedConfig()
    sizes = bench_seed.plan_sizes(cfg)
    un = bench_seed.plan_unindexed(cfg, sizes)
    assert len(un) == 10 and 0 not in un
    assert all(sizes[n] > 0 for n in un)


def test_relation_and_task_counts_scale_to_config() -> None:
    cfg = bench_seed.SeedConfig()
    counts = bench_seed.plan_relations(cfg, bench_seed.plan_sizes(cfg))
    assert abs(sum(counts) - cfg.relations) < 120  # rounding across ~270 collections
    projects = ["bench_0", "bench_1"]
    t = bench_seed.make_task(cfg, 5, projects)
    assert t == bench_seed.make_task(cfg, 5, projects)
    assert t["title"].startswith(bench_seed.TASK_PREFIX) and t["project"] in projects
    b = bench_seed.make_brief(cfg, 2, projects)
    assert b["slug"].startswith(bench_seed.BRIEF_SLUG_PREFIX)


def test_users_collection_items_are_l4_without_project() -> None:
    _, p = bench_seed.make_item(CFG, bench_seed.USERS_COLL, 0)
    assert p["memory_layer"] == "L4" and p["project"] is None
    assert bench_seed.collection_for(bench_seed.USERS_COLL) == "ctx_bench_users"
    assert bench_seed.BENCH_NAME_RE.match("ctx_bench_users")


def test_chunk_payload_matches_indexer_shape() -> None:
    files = bench_seed.plan_files(CFG, 0, 40)
    assert sum(total for _, _, total in files) == 40
    pids = set()
    for i in range(40):
        pid, p = bench_seed.make_chunk(CFG, 0, i, files)
        pids.add(pid)
        assert set(p) == {
            "user_id", "project", "path", "abs_path", "file_hash", "content_hash", "content",
            "symbol", "kind", "language", "line_start", "line_end", "chunk_index",
            "chunk_total", "indexed_at", "type",
        }
        assert 1000 <= len(p["content"]) <= 2200
        assert 0 <= p["chunk_index"] < p["chunk_total"]
        assert p["type"] == "code-index"
    assert len(pids) == 40


def test_relations_use_given_endpoints_and_include_alternative_to() -> None:
    ids = [(str(uuid.UUID(int=i + 1)), "kai") for i in range(100)]
    rels = bench_seed.make_relations(CFG, 0, ids, 400)
    known = {i for i, _ in ids}
    assert len(rels) == 400
    assert all(r["source_item_id"] in known and r["target_item_id"] in known for r in rels)
    assert all(r["source_item_id"] != r["target_item_id"] for r in rels)
    assert any(r["relation_type"] == "alternative_to" for r in rels)
    assert all(r["metadata_"] == {"bench": True} for r in rels)
    assert rels == bench_seed.make_relations(CFG, 0, ids, 400)


# ── localhost guard ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("host", [
    "localhost", "127.0.0.1", "::1", "http://localhost:9000", "http://127.0.0.1:19000/x",
    "LOCALHOST", "127.0.0.1:6333", "http://[::1]:9000",
])
def test_guard_accepts_local(host: str) -> None:
    assert bench_common.require_local(host)


@pytest.mark.parametrize("host", [
    "context.angeneral.com", "https://context.angeneral.com", "10.0.0.5", "0.0.0.0",
    "example.com:6333", "localhost.evil.com", "http://127.0.0.1.evil.com", "", "192.168.1.2:9000",
])
def test_guard_rejects_remote(host: str) -> None:
    with pytest.raises(bench_common.NotLocalError):
        bench_common.require_local(host)


def test_fanout_probe_and_mid_users_in_plan() -> None:
    cols = tuple(f"ctx_bench_{i}" for i in range(5))
    plan = bench_dashboard.build_plan(
        collection="ctx_bench_0", index_collection=None, user=None, item_id=None, q="x",
        chunk_q="x", large_offset=10, mid_collection="ctx_bench_3", all_collections=cols,
    )
    fan = next(p for p in plan if p.fanout)
    assert len(fan.fanout) == 5 and "Topbar" in fan.name
    assert any(p.name == "users (mid collection)" for p in plan)
    res = bench_dashboard.time_probe(_Client([200]), fan, runs=2, warmup=0)
    assert res.errors == 0 and res.bytes == 123 * 5


def test_seed_cli_refuses_remote_hosts() -> None:
    with pytest.raises(bench_common.NotLocalError):
        bench_seed.parse_args(["--qdrant-host", "qdrant.prod.example.com"])
    with pytest.raises(bench_common.NotLocalError):
        bench_seed.parse_args(["--pg-host", "db.example.com"])
    cfg, args = bench_seed.parse_args(["--qdrant-host", "127.0.0.1", "--collections", "2"])
    assert cfg.collections == 2 and args.qdrant_host == "127.0.0.1"


def test_bench_cli_refuses_remote_base_url() -> None:
    with pytest.raises(bench_common.NotLocalError):
        bench_dashboard.parse_args(["--base-url", "https://context.angeneral.com"])
    args = bench_dashboard.parse_args(["--base-url", "http://localhost:9000", "--only", "items"])
    assert args.runs == 10 and args.only == "items" and args.deep_offset == 3000


def test_reset_only_matches_bench_collections() -> None:
    m = bench_seed.BENCH_NAME_RE
    assert m.match("ctx_bench_0") and m.match("ctx_bench_12__index")
    for name in ("ctx_users", "ctx_default", "ctx_bench", "ctx_bench_x", "ctx_benchmarks_1",
                 "ctx_myproj", "ctx_bench_1__index2"):
        assert not m.match(name)


# ── timing helpers ───────────────────────────────────────────────────────────


def test_percentile() -> None:
    xs = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert bench_dashboard.percentile(xs, 50) == 30.0
    assert bench_dashboard.percentile(xs, 0) == 10.0
    assert bench_dashboard.percentile(xs, 100) == 50.0
    assert bench_dashboard.percentile(xs, 95) == pytest.approx(48.0)
    assert bench_dashboard.percentile([7.0], 95) == 7.0
    with pytest.raises(ValueError):
        bench_dashboard.percentile([], 50)


def test_plan_covers_every_dashboard_get_endpoint() -> None:
    plan = bench_dashboard.build_plan(
        collection="ctx_bench_0", index_collection="ctx_bench_0__index", user="kai",
        item_id="abc", q="latency", chunk_q="x", large_offset=4900,
    )
    paths = {p.path.removeprefix("/dashboard/api/") for p in plan}
    assert {"overview", "items", "items/abc", "users", "graph", "hygiene", "indexes",
            "index_graph", "index_chunks"} <= paths
    names = {p.name for p in plan}
    assert {"items default", "items sorted importance", "items filtered", "items q-search",
            "items deep offset", "index_chunks (warm, cached)",
            "index_chunks q (warm, cached)"} <= names
    deep = next(p for p in plan if p.name == "items deep offset")
    assert deep.params["offset"] == 4900


class _Resp:
    def __init__(self, code: int, body: bytes) -> None:
        self.status_code = code
        self.content = body


class _Client:
    def __init__(self, codes: list[int]) -> None:
        self.codes = codes
        self.calls = 0

    def get(self, path: str, params: dict | None = None) -> _Resp:
        code = self.codes[min(self.calls, len(self.codes) - 1)]
        self.calls += 1
        return _Resp(code, b"x" * 123)


def test_time_probe_counts_errors_and_bytes() -> None:
    probe = bench_dashboard.Probe("p", "/dashboard/api/overview")
    ok = bench_dashboard.time_probe(_Client([200]), probe, runs=5, warmup=1)
    assert ok.errors == 0 and ok.bytes == 123 and ok.p50_ms is not None
    bad = bench_dashboard.time_probe(_Client([500]), probe, runs=3, warmup=0)
    assert bad.errors == 3 and bad.p50_ms is None and bad.status == 500
    table = bench_dashboard.render_table([ok, bad])
    assert "p50 ms" in table and "123" in table


def test_stale_connection_failures_are_retried_and_reported() -> None:
    seq = iter([(500, 0), (0, 0), (200, 10)])
    status, size, _ms, retries = bench_dashboard._until_ok(lambda: next(seq))
    assert (status, size, retries) == (200, 10, 2)
    # a 4xx is a real error: no retry
    assert bench_dashboard._until_ok(lambda: (400, 5))[3] == 0
    probe = bench_dashboard.Probe("p", "/dashboard/api/overview")
    r = bench_dashboard.time_probe(_Client([500, 500, 200]), probe, runs=3, warmup=1)
    assert r.retries == 2 and r.errors == 0 and r.p50_ms is not None


def test_items_order_mode_is_recorded_and_shown() -> None:
    class Items(_Client):
        def get(self, path: str, params: dict | None = None):  # type: ignore[override]
            r = super().get(path, params)
            r.json = lambda: {"order_mode": "scan"}  # type: ignore[attr-defined]
            return r

    probe = bench_dashboard.Probe("items default", "/dashboard/api/items", {"collection": "c"})
    res = bench_dashboard.time_probe(Items([200]), probe, runs=2, warmup=0)
    assert res.order_mode == "scan"
    assert "items default [scan]" in bench_dashboard.render_table([res])


def test_cold_rounds_sleep_before_each_round_and_time_each_probe_once() -> None:
    slept: list[float] = []
    probes = bench_dashboard.cold_probes(collection="ctx_bench_0")
    assert [p.name for p in probes] == [
        "users single call (cold)", "indexes (cold)", "overview (cold)",
        "items first page (cold)",
    ]
    client = _Client([200])
    res = bench_dashboard.run_cold(client, probes, rounds=3, sleep_s=65, sleeper=slept.append)
    assert slept == [65, 65, 65]
    assert client.calls == 3 * len(probes)  # no warmup, no drain request in between
    assert all(r.runs == 3 and r.p50_ms is not None and r.max_ms is not None for r in res)
    assert bench_dashboard.parse_args(["--cold", "5"]).cold_sleep == 65.0
