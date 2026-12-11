"""Every Qdrant-backed dashboard endpoint on collections in the states production has.

Qdrant's `order_by` needs a range index, a facet a keyword index, MatchText a text
index; plain filters and counts need none. Production holds collections with NO
payload indexes, collections with only the OLD index set, and (after the backfill)
the full current schema. Each state is built for real on Qdrant 1.17.1 and every
endpoint is hit on it: 200, and the answers equal a plain-Python computation over the
same points. /items is paged across all pages in all four sort directions.

Opt-in like the other Qdrant integration tests (SYNATYX_IT_QDRANT_URL), and it needs
the scratch Postgres (SYNATYX_IT_DATABASE_URL) the dashboard's relation lookups use.
Postgres-only endpoints (tasks, usage, briefs, skills) read no Qdrant index and are
out of scope here.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    PointStruct,
    TextIndexParams,
    TextIndexType,
    TokenizerType,
    VectorParams,
)
from starlette.applications import Starlette

from src.storage.postgres import PostgresStorage
from src.storage.qdrant import VECTOR_SIZE, QdrantStorage
from src.transports.mcp.dashboard import DASHBOARD_ROUTES

URL_ENV = "SYNATYX_IT_QDRANT_URL"
BASE = datetime(2026, 3, 1, tzinfo=UTC)

# The payload indexes a collection had at 4b0c927 (origin/main), read with
#   git show 4b0c927:src/storage/qdrant.py     (init_collection)
#   git show 4b0c927:src/core/index.py         (INDEX_PAYLOAD_SCHEMA)
# Memory collection: no created_at, importance, is_pinned, metadata.* index.
OLD_MEMORY_INDEXES: dict[str, str] = {
    "user_id": "keyword",
    "memory_layer": "keyword",
    "is_deprecated": "bool",
    "project": "keyword",
    "session_id": "keyword",
    "type": "keyword",
}
# Code index collection: no indexed_at index (the content text index did exist).
OLD_CODE_INDEXES: dict[str, Any] = {
    "user_id": "keyword",
    "path": "keyword",
    "symbol": "keyword",
    "language": "keyword",
    "chunk_index": "integer",
    "content": TextIndexParams(
        type=TextIndexType.TEXT, tokenizer=TokenizerType.WORD, lowercase=True, min_token_len=2
    ),
}
STATES = ("none", "old", "full")


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
async def qdrant() -> AsyncIterator[tuple[AsyncQdrantClient, QdrantStorage, list[str]]]:
    raw = os.environ.get(URL_ENV)
    if not raw:
        pytest.skip(f"{URL_ENV} not set (these tests create and delete collections)")
    url = urlparse(raw)
    host, port = url.hostname or "localhost", url.port or 6333
    client = AsyncQdrantClient(host=host, port=port)
    try:
        await client.get_collections()
    except Exception as exc:
        await client.close()
        pytest.skip(f"Qdrant not reachable via {URL_ENV} ({exc.__class__.__name__})")
    base = QdrantStorage(host=host, port=port)
    created: list[str] = []
    yield client, base, created
    for name in created:
        if await client.collection_exists(name):
            await client.delete_collection(name)
    await client.close()
    await base.close()


class _Qdrant:
    """The app's storage, limited to this test's collections (the server may hold others)."""

    def __init__(self, base: QdrantStorage, names: list[str]) -> None:
        self.base, self.names = base, names

    async def get_all_collections(self) -> list[str]:
        return list(self.names)

    def scoped(self, name: str) -> QdrantStorage:
        return self.base.scoped(name)


async def _build(
    client: AsyncQdrantClient, base: QdrantStorage, name: str, state: str, *, code: bool,
    points: list[PointStruct],
) -> None:
    """Create `name` in the given index state and load `points`."""
    await client.create_collection(
        name, vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    wanted: set[str] = set()
    if state == "old":
        old = OLD_CODE_INDEXES if code else OLD_MEMORY_INDEXES
        for field, schema in old.items():
            await client.create_payload_index(name, field, schema, wait=True)
        wanted = set(old)
    elif state == "full":
        # the current schema, as a fresh install has it (init_collection leaves an
        # already existing collection alone, so ask for the indexes directly)
        failures = await base.scoped(name).ensure_payload_indexes(
            base.scoped(name).payload_schema(), wait=True
        )
        assert failures == []
        wanted = set(base.scoped(name).payload_schema())
        wanted.discard("content")  # the memory text index is opt-in, the code one is built
        if code:
            wanted.add("content")
    for _ in range(100):  # index builds are asynchronous
        if wanted <= set((await client.get_collection(name)).payload_schema):
            break
        await asyncio.sleep(0.1)
    else:
        raise AssertionError(f"{name}: indexes {wanted} not built in 10s")
    for i in range(0, len(points), 100):
        await client.upsert(name, points=points[i : i + 100], wait=True)
    have = (await client.get_collection(name)).payload_schema
    if state == "none":
        assert not have, have
    elif state == "old":
        assert set(have) == wanted and "created_at" not in have, have


def _uid(n: int) -> str:
    return str(uuid.UUID(int=n))


def _memory_payloads() -> dict[int, dict[str, Any]]:
    """60 memories with every awkward shape: tied sort keys, a missing importance, a
    missing created_at, deprecated and pinned items, two users, three layers."""
    out: dict[int, dict[str, Any]] = {}
    for n in range(1, 61):
        p: dict[str, Any] = {
            "user_id": "u2" if n % 3 == 0 else "u1",
            "content": f"memory number {n}" + (" about zebras" if n % 9 == 0 else ""),
            "memory_layer": ("L2", "L3", "L4")[n % 3],
            "importance": (n % 4) / 10,
            "is_pinned": n % 7 == 0,
            "is_deprecated": n % 10 == 0,
            "project": "p",
            "session_id": "s1",
            "created_at": (BASE + timedelta(hours=n % 5)).isoformat(),
            "metadata": {},
        }
        if n % 6 == 0:
            p["metadata"] = {"origin": "user-stated"}
        if n % 8 == 0:
            p["metadata"] = {**p["metadata"], "type": "decision"}
        if n in (7, 19, 33):
            del p["importance"]
        if n in (4, 20, 34):
            del p["created_at"]
        out[n] = p
    return out


def _vec(n: int) -> list[float]:
    v = [0.0] * VECTOR_SIZE
    v[n % VECTOR_SIZE] = 1.0
    return v


def _memory_points(payloads: dict[int, dict[str, Any]]) -> list[PointStruct]:
    return [PointStruct(id=_uid(n), vector=_vec(n), payload=p) for n, p in payloads.items()]


def _code_points() -> list[PointStruct]:
    spec = [  # (path, chunk_index, chunk_total, language, user, indexed_at, symbol)
        ("src/a.py", 0, 2, "python", "u1", "2026-08-03T10:00:00+00:00", "A"),
        ("src/a.py", 1, 2, "python", "u1", "2026-08-03T10:00:00+00:00", "A.run"),
        ("src/b.py", 0, 1, "python", "u2", "2026-08-04T09:30:00+00:00", "b"),
        ("README.md", 0, 1, "markdown", "u1", "2026-08-02T08:00:00+00:00", "Intro"),
    ]
    return [
        PointStruct(
            id=_uid(1000 + i), vector=_vec(i + 1),
            payload={"path": p, "chunk_index": ci, "chunk_total": ct, "language": lang,
                     "user_id": u, "indexed_at": ts, "symbol": sym, "kind": "function",
                     "line_start": ci * 10, "line_end": ci * 10 + 9,
                     "content": f"body of {p}#{ci}"},
        )
        for i, (p, ci, ct, lang, u, ts, sym) in enumerate(spec)
    ]


# ── expectations, computed in plain Python ───────────────────────────────────

def _live(payloads: dict[int, dict[str, Any]], *, deprecated: bool = False) -> dict[str, Any]:
    return {_uid(n): p for n, p in payloads.items() if deprecated or not p["is_deprecated"]}


def _key(field: str, p: dict[str, Any]) -> Any:
    v = p.get(field)
    if v is None:
        return None
    return datetime.fromisoformat(v) if field == "created_at" else v


def _ordered(points: dict[str, Any], field: str, descending: bool) -> list[str]:
    have = sorted(((i, p) for i, p in points.items() if _key(field, p) is not None))
    have.sort(key=lambda r: _key(field, r[1]), reverse=descending)
    return [i for i, _ in have] + sorted(i for i, p in points.items() if _key(field, p) is None)


class _Dash:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def get(self, endpoint: str, /, **params: Any) -> Any:
        res = await self.http.get(f"/dashboard/api/{endpoint}", params=params)
        assert res.status_code == 200, f"{endpoint} {params}: {res.status_code} {res.text[:300]}"
        return res.json()

    async def post(self, endpoint: str, /, **params: Any) -> Any:
        res = await self.http.post(f"/dashboard/api/{endpoint}", params=params)
        assert res.status_code == 200, f"{endpoint}: {res.status_code} {res.text[:300]}"
        return res.json()

    async def pages(self, collection: str, **params: Any) -> tuple[list[dict[str, Any]], dict]:
        """Every page of /items, in order, plus the last response."""
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            res = await self.get(
                "items", collection=collection, limit=15, offset=offset, **params
            )
            rows += res["items"]
            offset += 15
            if offset >= res["total"]:
                return rows, res


# ── the tests ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("state", STATES)
async def test_every_endpoint_serves_a_collection_in_this_index_state(
    qdrant: tuple[AsyncQdrantClient, QdrantStorage, list[str]],
    storage: PostgresStorage,
    state: str,
) -> None:
    client, base, created = qdrant
    tag = uuid.uuid4().hex[:8]
    mem, code = f"ctx_w3dash{state}{tag}", f"ctx_w3dash{state}{tag}__index"
    created += [mem, code]
    payloads = _memory_payloads()
    await _build(client, base, mem, state, code=False, points=_memory_points(payloads))
    await _build(client, base, code, state, code=True, points=_code_points())

    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = _Qdrant(base, [mem, code])
    app.state.postgres = storage
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as http:
        d = _Dash(http)
        live = _live(payloads)
        scan = state != "full"

        # /items: every page of every sort direction equals the documented order
        for sort, field, desc in (
            ("-created_at", "created_at", True), ("created_at", "created_at", False),
            ("-importance", "importance", True), ("importance", "importance", False),
        ):
            rows, last = await d.pages(mem, sort=sort)
            ids = [r["id"] for r in rows]
            assert last["total"] == len(live) and last["capped"] is False, (state, sort)
            assert last["order_mode"] == ("scan" if scan else "index"), (state, sort)
            assert len(ids) == len(set(ids)) == len(live), (state, sort)  # no dup, no gap
            want = _ordered(live, field, desc)
            if scan:
                assert ids == want, (state, sort)  # the scan is exact, ties in id order
            else:
                have = [i for i in ids if _key(field, live[i]) is not None]
                keys = [_key(field, live[i]) for i in have]
                assert keys == sorted(keys, reverse=desc), (state, sort)
                assert ids[len(have):] == want[len(have):], (state, sort)  # missing last, by id

        # /items: the pushed-down filters and the substring q (no text index on memories)
        async def ids_of(**params: Any) -> set[str]:
            rows, _ = await d.pages(mem, **params)
            return {r["id"] for r in rows}

        assert await ids_of(layer="L2") == {i for i, p in live.items() if p["memory_layer"] == "L2"}
        assert await ids_of(user="u2") == {i for i, p in live.items() if p["user_id"] == "u2"}
        assert await ids_of(origin="user-stated") == {
            i for i, p in live.items() if p["metadata"].get("origin") == "user-stated"
        }
        assert await ids_of(type="decision") == {
            i for i, p in live.items() if p["metadata"].get("type") == "decision"
        }
        assert await ids_of(include_deprecated="true") == set(_live(payloads, deprecated=True))
        assert await ids_of(q="ZEBRAS") == {i for i, p in live.items() if "zebras" in p["content"]}
        day = (BASE + timedelta(hours=2)).isoformat()
        at_2h = BASE + timedelta(hours=2)
        assert await ids_of(**{"from": day, "to": day}) == {
            i for i, p in live.items()
            if "created_at" in p and datetime.fromisoformat(p["created_at"]) == at_2h
        }
        qres = await d.get("items", collection=mem, q="zebras", sort="-importance")
        assert qres["q_mode"] == "substring" and qres["order_mode"] == "scan"

        # /overview: exact counts
        ov = await d.get("overview")
        row = next(c for c in ov["collections"] if c["collection"] == mem)
        every = _live(payloads, deprecated=True)
        assert row["total"] == len(every) and row["active"] == len(live)
        assert row["deprecated"] == len(every) - len(live)
        assert row["pinned"] == sum(1 for p in live.values() if p["is_pinned"])
        assert row["by_layer"] == {
            layer: sum(1 for p in live.values() if p["memory_layer"] == layer)
            for layer in ("L1", "L2", "L3", "L4")
        }
        assert ov["failed_collections"] == []

        # /users: one collection and all collections, exact
        u1 = await d.get("users", collection=mem)
        for user in u1["users"]:
            mine = [p for p in every.values() if p["user_id"] == user["user_id"]]
            assert user["total"] == len(mine)
            assert user["active"] == sum(1 for p in mine if not p["is_deprecated"])
            assert user["pinned"] == sum(
                1 for p in mine if p["is_pinned"] and not p["is_deprecated"]
            )
        assert {u["user_id"] for u in u1["users"]} == {"u1", "u2"}
        allu = await d.get("users")
        assert {u["user_id"]: u["total"] for u in allu["users"]} == {
            "u1": sum(1 for p in every.values() if p["user_id"] == "u1"),
            "u2": sum(1 for p in every.values() if p["user_id"] == "u2"),
        }
        assert allu["failed_collections"] == []

        # item detail and actions
        first = next(iter(live))
        detail = await d.get(f"items/{first}", collection=mem)
        assert detail["id"] == first and detail["content"] == live[first]["content"]
        pinned = await d.post(f"items/{first}/pin", collection=mem)
        assert pinned["is_pinned"] is True
        assert (await d.post(f"items/{first}/unpin", collection=mem))["is_pinned"] is False

        # /graph and /hygiene read the collection with filters only
        g = await d.get("graph", collection=mem)
        assert len(g["nodes"]) >= 1
        h = await d.get("hygiene", collection=mem)
        assert h["collection"] == mem and "duplicates" in h and "stale" in h

        # code index: /indexes, /index_graph, /index_chunks
        idx = await d.get("indexes")
        assert idx["failed_collections"] == [] and idx["count"] == 1
        ix = idx["indexes"][0]
        assert ix["collection"] == code
        assert (ix["files"], ix["chunks"]) == (3, 4)
        assert ix["by_language"] == {"python": 2, "markdown": 1}
        assert ix["users"] == ["u1", "u2"]
        assert ix["last_indexed_at"] == "2026-08-04T09:30:00+00:00", state
        assert "approximate" not in ix
        ig = await d.get("index_graph", collection=code)
        assert {n["label"] for n in ig["nodes"] if n["kind"] == "file"} == {
            "src/a.py", "src/b.py", "README.md",
        }
        ch = await d.get("index_chunks", collection=code)
        assert ch["total"] == 4 and [(c["path"], c["chunk_index"]) for c in ch["chunks"]] == [
            ("README.md", 0), ("src/a.py", 0), ("src/a.py", 1), ("src/b.py", 0),
        ]
        one = await d.get("index_chunks", collection=code, path="src/a.py")
        assert one["total"] == 2
        sym = await d.get("index_chunks", collection=code, q="run")
        assert [c["symbol"] for c in sym["chunks"]] == ["A.run"]


async def test_an_index_dropped_after_it_was_checked_still_serves_items(
    qdrant: tuple[AsyncQdrantClient, QdrantStorage, list[str]],
    storage: PostgresStorage,
) -> None:
    """Real Qdrant error path: the cached schema says the range index exists, the
    index is deleted, order_by raises 'No range index': the page still comes back."""
    client, base, created = qdrant
    mem = f"ctx_w3dashdrop{uuid.uuid4().hex[:8]}"
    created.append(mem)
    payloads = _memory_payloads()
    await _build(client, base, mem, "full", code=False, points=_memory_points(payloads))
    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = _Qdrant(base, [mem])
    app.state.postgres = storage
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as http:
        d = _Dash(http)
        first = await d.get("items", collection=mem, sort="-created_at", limit=5)
        assert first["order_mode"] == "index"  # the schema check is now cached as "yes"
        await client.delete_payload_index(mem, "created_at", wait=True)
        res = await d.get("items", collection=mem, sort="-created_at", limit=200)
        assert res["order_mode"] == "scan"
        assert [i["id"] for i in res["items"]] == _ordered(_live(payloads), "created_at", True)
        again = await d.get("items", collection=mem, sort="-created_at", limit=5, offset=5)
        assert again["order_mode"] == "scan"
