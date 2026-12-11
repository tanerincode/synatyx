"""The user switcher's data: one cached all-collections list, exact per-collection stats."""
from __future__ import annotations

import asyncio
import types
from typing import Any

from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import FieldCondition, Filter
from starlette.applications import Starlette
from starlette.testclient import TestClient

from src.storage.qdrant import QdrantStorage
from src.transports.mcp.dashboard import DASHBOARD_ROUTES


def _matches(payload: dict[str, Any], f: Filter | None) -> bool:
    for c in (f.must or []) if f else []:
        assert isinstance(c, FieldCondition)
        if payload.get(c.key) != c.match.value:  # type: ignore[union-attr]
            return False
    return True


class MemClient:
    """AsyncQdrantClient subset over dicts; records every call."""

    def __init__(self, data: dict[str, list[dict[str, Any]]], no_facet: set[str]) -> None:
        self.data = data
        self.no_facet = no_facet
        self.no_facet_keys: set[str] = set()  # facet keys without a payload index
        self.calls: list[tuple[str, str]] = []
        self.fail: set[str] = set()  # collections whose info call raises (server disconnected)
        self.scrolls: list[dict[str, Any]] = []
        self.active = 0
        self.peak = 0

    async def get_collections(self) -> Any:
        self.calls.append(("get_collections", ""))
        return types.SimpleNamespace(
            collections=[types.SimpleNamespace(name=n) for n in self.data]
            + [types.SimpleNamespace(name="not_ctx")]
        )

    async def get_collection(self, name: str) -> Any:
        self.calls.append(("get_collection", name))
        if name in self.fail:
            raise ConnectionError("Server disconnected without sending a response")
        return types.SimpleNamespace(points_count=len(self.data[name]))

    async def facet(self, collection_name: str, key: str, facet_filter: Filter | None = None,
                    limit: int = 10, exact: bool = False) -> Any:
        self.calls.append(("facet", collection_name))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0.001)
            if collection_name in self.no_facet or key in self.no_facet_keys:
                raise UnexpectedResponse(400, "Bad Request", b"Index required", {})  # type: ignore[arg-type]
            counts: dict[str, int] = {}
            for p in self.data[collection_name]:
                if _matches(p, facet_filter):
                    counts[p[key]] = counts.get(p[key], 0) + 1
            hits = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
            return types.SimpleNamespace(
                hits=[types.SimpleNamespace(value=v, count=c) for v, c in hits]
            )
        finally:
            self.active -= 1

    async def scroll(self, collection_name: str, scroll_filter: Filter | None = None,
                     limit: int = 10, offset: Any = None, with_payload: Any = True,
                     **_: Any) -> Any:
        self.calls.append(("scroll", collection_name))
        self.scrolls.append({"collection": collection_name, "with_payload": with_payload,
                             "limit": limit})
        start = offset or 0
        rows = self.data[collection_name][start : start + limit]
        nxt = start + limit if start + limit < len(self.data[collection_name]) else None
        pts = [
            types.SimpleNamespace(
                payload={k: v for k, v in r.items() if with_payload is True or k in with_payload}
            )
            for r in rows
        ]
        return pts, nxt


def _pts(users: dict[str, int], *, deprecated: int = 0, pinned: int = 0) -> list[dict[str, Any]]:
    out = []
    layers = ["L2", "L3", "L4"]
    for uid, n in users.items():
        for i in range(n):
            out.append({
                "user_id": uid, "memory_layer": layers[i % 3],
                "is_deprecated": i < deprecated,
                "is_pinned": deprecated <= i < deprecated + pinned,
                "content": "SECRET CONTENT",
            })
    return out


def _app(
    data: dict[str, list[dict[str, Any]]], no_facet: set[str] | None = None
) -> tuple[TestClient, MemClient, Starlette]:
    client = MemClient(data, no_facet or set())
    base = QdrantStorage()
    base._client = client  # type: ignore[assignment]
    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = base
    app.state.postgres = object()
    return TestClient(app), client, app


# ── all collections ─────────────────────────────────────────────────────────

def test_all_collections_skips_empties_and_facets_each_non_empty_once() -> None:
    data = {
        "ctx_empty": [], "ctx_empty2": [],
        "ctx_a": _pts({"tanertombas": 5, "sude": 2}),
        "ctx_b": _pts({"tombastaner": 3, "tanertombas": 1}),
        "ctx_users": _pts({"sude": 1}),
        "ctx_a__index": _pts({"x": 9}),
    }
    client, mem, _ = _app(data)
    res = client.get("/dashboard/api/users")
    assert res.status_code == 200
    body = res.json()
    # exactly as stored: aliases are separate rows, sorted by total descending
    assert body["users"] == [
        {"user_id": "tanertombas", "total": 6, "collections": 2},
        {"user_id": "sude", "total": 3, "collections": 2},
        {"user_id": "tombastaner", "total": 3, "collections": 1},
    ]
    assert body["count"] == 3 and body["approximate_collections"] == []
    facets = [c for k, c in mem.calls if k == "facet"]
    assert sorted(facets) == ["ctx_a", "ctx_b", "ctx_users"]  # once each; empties skipped
    assert not mem.scrolls


def test_scope_all_is_the_same_as_no_collection() -> None:
    client, _, _ = _app({"ctx_a": _pts({"u": 2})})
    body = client.get("/dashboard/api/users", params={"scope": "all"}).json()
    assert body["users"][0]["total"] == 2


def test_facet_failure_falls_back_to_a_user_id_only_scroll() -> None:
    data = {"ctx_ok": _pts({"u1": 3}), "ctx_bare": _pts({"u1": 2, "u2": 4})}
    client, mem, _ = _app(data, no_facet={"ctx_bare"})
    body = client.get("/dashboard/api/users").json()
    assert {u["user_id"]: u["total"] for u in body["users"]} == {"u1": 5, "u2": 4}
    assert [s["with_payload"] for s in mem.scrolls] == [["user_id"]]  # no content fetched
    assert body["approximate_collections"] == []  # not capped: the scroll saw every point
    assert not any(u.get("approximate") for u in body["users"])


def test_a_capped_fallback_scroll_is_flagged_approximate() -> None:
    data = {"ctx_big": [{"user_id": "u1"}] * 5200, "ctx_ok": _pts({"u2": 1})}
    client, mem, _ = _app(data, no_facet={"ctx_big"})
    body = client.get("/dashboard/api/users").json()
    users = {u["user_id"]: u for u in body["users"]}
    assert users["u1"]["total"] == 5000 and users["u1"]["approximate"] is True
    assert "approximate" not in users["u2"]
    assert body["approximate_collections"] == ["ctx_big"]
    assert sum(s["limit"] for s in mem.scrolls) == 5000


def test_the_result_is_cached_and_an_item_action_invalidation_clears_it() -> None:
    client, mem, app = _app({"ctx_a": _pts({"u": 2}), "ctx_b": []})
    client.get("/dashboard/api/users")
    n = len(mem.calls)
    client.get("/dashboard/api/users")
    assert len(mem.calls) == n  # served from the 60s cache
    app.state.dashboard_cache.invalidate("overview")  # what items.py does after pin/deprecate
    client.get("/dashboard/api/users")
    assert len(mem.calls) > n


def test_collections_are_queried_at_most_16_at_a_time() -> None:
    data = {f"ctx_c{i}": _pts({"u": 1}) for i in range(60)}
    client, mem, _ = _app(data)
    assert client.get("/dashboard/api/users").json()["users"][0]["total"] == 60
    assert 1 < mem.peak <= 16


# ── one collection ──────────────────────────────────────────────────────────

def test_one_collection_is_exact_past_1000_points() -> None:
    data = {"ctx_big": _pts({"u1": 2500, "u2": 1200}, deprecated=100, pinned=7)}
    client, mem, _ = _app(data)
    body = client.get("/dashboard/api/users", params={"collection": "ctx_big"}).json()
    u1, u2 = body["users"]
    got = (u1["user_id"], u1["total"], u1["active"], u1["deprecated"], u1["pinned"])
    assert got == ("u1", 2500, 2400, 100, 7)
    assert (u2["total"], u2["active"], u2["pinned"]) == (1200, 1100, 7)
    assert sum(u1["by_layer"].values()) == 2400
    assert body["by_layer_omitted"] is False and body["count"] == 2
    assert not mem.scrolls  # facets, not a scroll


def test_by_layer_is_omitted_past_20_users() -> None:
    data = {"ctx_many": _pts({f"u{i:02d}": 2 for i in range(21)})}
    client, mem, _ = _app(data)
    body = client.get("/dashboard/api/users", params={"collection": "ctx_many"}).json()
    assert body["by_layer_omitted"] is True and body["count"] == 21
    assert all("by_layer" not in u and u["total"] == 2 for u in body["users"])
    facets = [k for k, _ in mem.calls if k == "facet"]
    assert len(facets) == 3  # totals, active, pinned; no per-user layer facets


def test_one_collection_without_a_facet_index_uses_a_bounded_scroll() -> None:
    client, mem, _ = _app({"ctx_bare": _pts({"u1": 3}, deprecated=1, pinned=1)}, {"ctx_bare"})
    body = client.get("/dashboard/api/users", params={"collection": "ctx_bare"}).json()
    u = body["users"][0]
    assert (u["total"], u["active"], u["deprecated"], u["pinned"]) == (3, 2, 1, 1)
    assert body["approximate"] is False
    assert all("content" not in s["with_payload"] for s in mem.scrolls)


def test_user_id_indexed_but_memory_layer_not_keeps_exact_totals_and_omits_by_layer() -> None:
    # a partly backfilled collection: the user_id facet works, the memory_layer one is a 400
    client, mem, _ = _app({"ctx_part": _pts({"u1": 6, "u2": 3}, deprecated=1, pinned=2)})
    mem.no_facet_keys = {"memory_layer"}
    res = client.get("/dashboard/api/users", params={"collection": "ctx_part"})
    assert res.status_code == 200
    body = res.json()
    assert body["by_layer_omitted"] is True
    got = {
        u["user_id"]: (u["total"], u["active"], u["deprecated"], u["pinned"])
        for u in body["users"]
    }
    assert got == {"u1": (6, 5, 1, 2), "u2": (3, 2, 1, 2)}
    assert all("by_layer" not in u for u in body["users"]) and not mem.scrolls


def test_unknown_collection_is_400() -> None:
    client, _, _ = _app({"ctx_a": _pts({"u": 1})})
    assert client.get("/dashboard/api/users", params={"collection": "ctx_nope"}).status_code == 400


# ── a brand-new collection is not a 400 ─────────────────────────────────────

def test_a_collection_created_after_the_list_was_cached_is_accepted_at_once() -> None:
    data: dict[str, list[dict[str, Any]]] = {"ctx_a": _pts({"u": 1})}
    client, mem, _ = _app(data)
    assert client.get("/dashboard/api/users", params={"collection": "ctx_a"}).status_code == 200
    data["ctx_new"] = _pts({"u": 2})  # created within the 30 s the list is cached
    res = client.get("/dashboard/api/users", params={"collection": "ctx_new"})
    assert res.status_code == 200 and res.json()["users"][0]["total"] == 2


def test_an_unknown_name_gets_one_refresh_then_400() -> None:
    client, mem, _ = _app({"ctx_a": _pts({"u": 1})})
    client.get("/dashboard/api/users", params={"collection": "ctx_a"})
    listed = lambda: sum(1 for k, _ in mem.calls if k == "get_collections")  # noqa: E731
    assert listed() == 1
    assert client.get("/dashboard/api/users", params={"collection": "ctx_nope"}).status_code == 400
    assert listed() == 2  # exactly one extra listing for the miss
    # a valid name afterwards is served from the freshly cached list
    assert client.get("/dashboard/api/users", params={"collection": "ctx_a"}).status_code == 200
    assert listed() == 2


def test_all_collections_lists_a_failing_collection_and_returns_the_rest() -> None:
    client, mem, _ = _app({"ctx_a": _pts({"u1": 4}), "ctx_bad": _pts({"u1": 9, "u2": 1})})
    mem.fail = {"ctx_bad"}
    res = client.get("/dashboard/api/users")
    assert res.status_code == 200
    body = res.json()
    assert body["failed_collections"] == ["ctx_bad"]
    assert body["users"] == [{"user_id": "u1", "total": 4, "collections": 1}]


def test_a_partial_users_list_is_cached_5s_not_60s() -> None:
    from src.transports.mcp.dashboard.cache import TTLCache

    client, mem, app = _app({"ctx_a": _pts({"u1": 4}), "ctx_bad": _pts({"u2": 2})})
    now = [1000.0]
    app.state.dashboard_cache = TTLCache(lambda: now[0])
    mem.fail = {"ctx_bad"}
    client.get("/dashboard/api/users")
    n = len(mem.calls)
    now[0] += 4.9
    client.get("/dashboard/api/users")
    assert len(mem.calls) == n  # within 5s: cached
    now[0] += 0.2
    client.get("/dashboard/api/users")
    assert len(mem.calls) > n  # past 5s: recomputed, not held for 60s

    mem.fail = set()
    now[0] += 5.1
    body = client.get("/dashboard/api/users").json()
    assert body["failed_collections"] == []
    assert {u["user_id"] for u in body["users"]} == {"u1", "u2"}
    n = len(mem.calls)
    now[0] += 30
    client.get("/dashboard/api/users")
    assert len(mem.calls) == n  # complete: the 60s TTL
