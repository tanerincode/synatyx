"""Overview: same numbers as the old 7-counts-per-collection computation, with
a call count proportional to the NON-EMPTY collections."""
from __future__ import annotations

import types
import uuid
from typing import Any

from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import FieldCondition, Filter
from starlette.applications import Starlette
from starlette.testclient import TestClient

from src.models.memory_layer import MemoryLayer
from src.storage.qdrant import QdrantStorage
from src.transports.mcp.dashboard import DASHBOARD_ROUTES


def _matches(payload: dict[str, Any], f: Filter | None) -> bool:
    if f is None:
        return True
    for c in f.must or []:
        assert isinstance(c, FieldCondition)
        if payload.get(c.key) != c.match.value:  # type: ignore[union-attr]
            return False
    return True


class MemClient:
    """In-memory AsyncQdrantClient subset that records every call."""

    def __init__(self, data: dict[str, list[dict[str, Any]]], no_facet: set[str]) -> None:
        self.data = data
        self.no_facet = no_facet
        self.calls: list[tuple[str, str]] = []
        self.fail: set[str] = set()  # collections whose info call raises (server disconnected)

    async def get_collections(self) -> Any:
        return types.SimpleNamespace(
            collections=[types.SimpleNamespace(name=n) for n in self.data]
            + [types.SimpleNamespace(name="not_ctx")]
        )

    async def get_collection(self, name: str) -> Any:
        self.calls.append(("get_collection", name))
        if name in self.fail:
            raise ConnectionError("Server disconnected without sending a response")
        return types.SimpleNamespace(points_count=len(self.data[name]))

    async def count(self, collection_name: str, count_filter: Filter | None = None,
                    exact: bool = True) -> Any:
        self.calls.append(("count", collection_name))
        n = sum(1 for p in self.data[collection_name] if _matches(p, count_filter))
        return types.SimpleNamespace(count=n)

    async def scroll(self, collection_name: str, **_: Any) -> Any:
        return [], None

    async def facet(self, collection_name: str, key: str, facet_filter: Filter | None = None,
                    limit: int = 10, exact: bool = False) -> Any:
        self.calls.append(("facet", collection_name))
        if collection_name in self.no_facet:
            raise UnexpectedResponse(400, "Bad Request", b"Index required but not found", {})  # type: ignore[arg-type]
        counts: dict[str, int] = {}
        for p in self.data[collection_name]:
            if _matches(p, facet_filter):
                counts[p[key]] = counts.get(p[key], 0) + 1
        return types.SimpleNamespace(
            hits=[types.SimpleNamespace(value=v, count=c) for v, c in counts.items()]
        )


def _pts(n: int, *, deprecated: int = 0, pinned: int = 0) -> list[dict[str, Any]]:
    layers = ["L2", "L3", "L4"]
    out = []
    for i in range(n):
        out.append({
            "memory_layer": layers[i % 3],
            "is_deprecated": i < deprecated,
            "is_pinned": (i >= deprecated and i < deprecated + pinned),
        })
    return out


def _old_stats(items: list[dict[str, Any]]) -> dict[str, Any]:
    active = [i for i in items if not i["is_deprecated"]]
    return {
        "total": len(items),
        "active": len(active),
        "deprecated": len(items) - len(active),
        "pinned": sum(1 for i in active if i["is_pinned"]),
        "by_layer": {
            ly.value: sum(1 for i in active if i["memory_layer"] == ly.value)
            for ly in MemoryLayer
        },
    }


class FakePG:
    def __init__(self, open_tasks: int) -> None:
        self.open_tasks = open_tasks
        self.statuses: Any = None

    async def task_count(self, statuses: Any = None, **_: Any) -> int:
        self.statuses = statuses
        return self.open_tasks


def _app(
    data: dict[str, list[dict[str, Any]]], no_facet: set[str] | None = None, open_tasks: int = 0
) -> tuple[TestClient, MemClient, FakePG]:
    client = MemClient(data, no_facet or set())
    base = QdrantStorage()
    base._client = client  # type: ignore[assignment]
    pg = FakePG(open_tasks)
    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = base
    app.state.postgres = pg
    return TestClient(app), client, pg


def test_overview_matches_old_computation_with_empty_nonempty_and_unindexed() -> None:
    data = {
        "ctx_empty_a": [],
        "ctx_empty_b": [],
        "ctx_busy": _pts(30, deprecated=4, pinned=3),
        "ctx_unindexed": _pts(9, deprecated=2, pinned=1),
        "ctx_users": _pts(6),
        "ctx_proj__index": _pts(5),  # index twin: not a memory collection
    }
    client, mem, _ = _app(data, no_facet={"ctx_unindexed"})
    body = client.get("/dashboard/api/overview").json()

    by_name = {c["collection"]: c for c in body["collections"]}
    assert set(by_name) == {"ctx_empty_a", "ctx_empty_b", "ctx_busy", "ctx_unindexed", "ctx_users"}
    for name, items in data.items():
        if name in by_name:
            want = _old_stats(items)
            got = {k: by_name[name][k] for k in want}
            assert got == want, name
    assert by_name["ctx_users"]["is_user_global"] is True
    assert by_name["ctx_busy"]["slug"] == "busy"

    assert body["totals"]["total"] == 30 + 9 + 6
    assert body["totals"]["collections"] == 5
    assert body["totals"]["by_layer"] == {
        ly.value: sum(by_name[n]["by_layer"][ly.value] for n in by_name) for ly in MemoryLayer
    }

    calls_per = {n: [c for c, cn in mem.calls if cn == n] for n in data}
    assert calls_per["ctx_empty_a"] == ["get_collection"]  # empty: one cheap call, no more
    assert calls_per["ctx_empty_b"] == ["get_collection"]
    assert calls_per["ctx_busy"].count("facet") == 1
    assert "facet" in calls_per["ctx_unindexed"]  # tried, then fell back for this one only
    assert calls_per["ctx_unindexed"].count("count") > calls_per["ctx_busy"].count("count")
    assert calls_per["ctx_proj__index"] == []


def test_call_count_is_proportional_to_non_empty_collections() -> None:
    data: dict[str, list[dict[str, Any]]] = {f"ctx_e{i}": [] for i in range(200)}
    data.update({f"ctx_n{i}": _pts(5, pinned=1) for i in range(5)})
    client, mem, _ = _app(data)
    client.get("/dashboard/api/overview")
    # old: 7 calls x 205 collections. New: 1 per empty + 4 per non-empty.
    assert len(mem.calls) == 200 * 1 + 5 * 4
    assert sum(1 for c, _ in mem.calls if c == "facet") == 5


def test_open_tasks_is_an_exact_count_not_capped_at_200() -> None:
    from src.models.task import TaskStatus

    client, _, pg = _app({"ctx_a": _pts(2)}, open_tasks=431)
    body = client.get("/dashboard/api/overview").json()
    assert body["totals"]["open_tasks"] == 431
    assert pg.statuses == [TaskStatus.PENDING]


def test_overview_is_cached_and_collections_listed_once() -> None:
    client, mem, _ = _app({"ctx_a": _pts(3), "ctx_b": []})
    client.get("/dashboard/api/overview")
    n = len(mem.calls)
    client.get("/dashboard/api/overview")
    assert len(mem.calls) == n  # second load: served from the 60s cache


def test_other_collection_checks_share_the_cached_collection_list() -> None:
    data = {"ctx_a": _pts(3)}
    client, mem, _ = _app(data)
    listed = 0
    orig = mem.get_collections

    async def counting() -> Any:
        nonlocal listed
        listed += 1
        return await orig()

    mem.get_collections = counting  # type: ignore[method-assign]
    for _ in range(3):
        assert client.get("/dashboard/api/users", params={"collection": "ctx_a"}).status_code == 200
        client.get("/dashboard/api/overview")
    assert listed == 1


def test_missing_ids_are_uuids() -> None:  # guards the helper graph/detail rely on
    from src.transports.mcp.dashboard.common import _uuid_ids

    a = str(uuid.uuid4())
    assert _uuid_ids([a, a, "not-a-uuid", a.upper()]) == [a]


# ── a failing collection must not look like a complete result ─────────────────

def _failing_app() -> tuple[TestClient, MemClient, Any]:
    data = {"ctx_ok": _pts(10, pinned=2), "ctx_bad": _pts(7), "ctx_users": _pts(3), "ctx_e": []}
    client, mem, pg = _app(data, open_tasks=5)
    mem.fail = {"ctx_bad"}
    return client, mem, pg


def test_failed_collection_is_reported_and_excluded_from_totals() -> None:
    client, _, _ = _failing_app()
    res = client.get("/dashboard/api/overview")
    assert res.status_code == 200
    body = res.json()
    assert body["failed_collections"] == ["ctx_bad"]
    assert body["totals"]["failed_collections"] == 1
    # still listed, flagged, no counts
    bad = next(c for c in body["collections"] if c["collection"] == "ctx_bad")
    assert bad == {"collection": "ctx_bad", "slug": "bad", "is_user_global": False, "error": True}
    # totals cover the readable collections only (10 + 3), and say how many that was
    assert body["totals"]["total"] == 13
    assert body["totals"]["collections"] == 3
    assert body["totals"]["open_tasks"] == 5


def test_partial_overview_is_cached_5s_then_recomputed_and_a_retry_recovers() -> None:
    from src.transports.mcp.dashboard.cache import TTLCache

    client, mem, _ = _failing_app()
    now = [1000.0]
    client.app.state.dashboard_cache = TTLCache(lambda: now[0])  # type: ignore[attr-defined]

    first = client.get("/dashboard/api/overview").json()
    assert first["failed_collections"] == ["ctx_bad"]
    n = len(mem.calls)
    now[0] += 4.9
    assert client.get("/dashboard/api/overview").json() == first
    assert len(mem.calls) == n  # within 5s: served from the cache, Qdrant is not hit again

    now[0] += 0.2  # 5.1s: expired, long before the 60s a complete result gets
    client.get("/dashboard/api/overview")
    assert len(mem.calls) > n

    mem.fail = set()  # Qdrant is back
    now[0] += 5.1
    recovered = client.get("/dashboard/api/overview").json()
    assert recovered["failed_collections"] == [] and recovered["totals"]["failed_collections"] == 0
    assert recovered["totals"]["total"] == 20
    assert all("error" not in c for c in recovered["collections"])
    n = len(mem.calls)
    now[0] += 30
    client.get("/dashboard/api/overview")
    assert len(mem.calls) == n  # complete again: the 60s TTL applies


def test_complete_overview_is_still_cached_and_has_empty_failed_list() -> None:
    client, mem, _ = _app({"ctx_a": _pts(3)})
    first = client.get("/dashboard/api/overview").json()
    assert first["failed_collections"] == [] and first["totals"]["failed_collections"] == 0
    n = len(mem.calls)
    client.get("/dashboard/api/overview")
    assert len(mem.calls) == n
