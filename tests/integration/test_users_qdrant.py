"""The user switcher endpoints against a real Qdrant (facet on user_id, the
payload-selector scroll fallback, counts past 1000 points).

Opt-in like test_qdrant_facet.py: runs only when SYNATYX_IT_QDRANT_URL points at
a disposable Qdrant (e.g. a throwaway qdrant/qdrant:v1.17.1).
"""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from starlette.applications import Starlette

from src.storage.qdrant import VECTOR_SIZE, QdrantStorage
from src.transports.mcp.dashboard import DASHBOARD_ROUTES

URL_ENV = "SYNATYX_IT_QDRANT_URL"


@pytest.fixture
async def env() -> AsyncIterator[tuple[AsyncQdrantClient, QdrantStorage, list[str]]]:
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


def _points(user: str, n: int, *, deprecated: int = 0, pinned: int = 0) -> list[PointStruct]:
    layers = ["L2", "L3", "L4"]
    return [
        PointStruct(
            id=str(uuid.uuid4()), vector=[0.1] * VECTOR_SIZE,
            payload={"user_id": user, "memory_layer": layers[i % 3], "content": "x" * 50,
                     "is_deprecated": i < deprecated,
                     "is_pinned": deprecated <= i < deprecated + pinned},
        )
        for i in range(n)
    ]


async def _upsert(client: AsyncQdrantClient, name: str, pts: list[PointStruct]) -> None:
    for i in range(0, len(pts), 500):
        await client.upsert(name, points=pts[i : i + 500], wait=True)


def _http(base: QdrantStorage) -> httpx.AsyncClient:
    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = base
    app.state.postgres = object()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_one_collection_is_exact_past_1000_points_and_all_collections_sums_them(
    env: tuple[AsyncQdrantClient, QdrantStorage, list[str]],
) -> None:
    client, base, created = env
    tag = uuid.uuid4().hex[:8]
    a, b = f"ctx_w2users_{tag}a", f"ctx_w2users_{tag}b"
    u1, u2 = f"it-{tag}-u1", f"it-{tag}-u2"
    for name in (a, b):
        created.append(name)
        await QdrantStorage(host=base.host, port=base.port, collection_name=name).init_collection()
    await _upsert(client, a, _points(u1, 1300, deprecated=100, pinned=7) + _points(u2, 300))
    await _upsert(client, b, _points(u1, 50))

    async with _http(base) as http:
        one = (await http.get("/dashboard/api/users", params={"collection": a})).json()
        row = {u["user_id"]: u for u in one["users"]}
        assert row[u1]["total"] == 1300 and row[u1]["active"] == 1200
        assert row[u1]["deprecated"] == 100 and row[u1]["pinned"] == 7
        assert sum(row[u1]["by_layer"].values()) == 1200
        assert row[u2]["total"] == 300 and one["by_layer_omitted"] is False

        every = (await http.get("/dashboard/api/users")).json()
        agg = {u["user_id"]: u for u in every["users"]}
        assert agg[u1]["total"] == 1350 and agg[u1]["collections"] == 2
        assert agg[u2]["total"] == 300 and agg[u2]["collections"] == 1
        assert "approximate" not in agg[u1]


async def test_a_collection_without_payload_indexes_falls_back_to_the_scroll(
    env: tuple[AsyncQdrantClient, QdrantStorage, list[str]],
) -> None:
    client, base, created = env
    tag = uuid.uuid4().hex[:8]
    name = f"ctx_w2bare_{tag}"
    created.append(name)
    await client.create_collection(
        name, vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    user = f"it-{tag}-bare"
    await _upsert(client, name, _points(user, 120, deprecated=20, pinned=5))
    with pytest.raises(Exception):  # noqa: B017 - the facet really fails without an index
        await base.scoped(name).facet_counts("user_id")

    async with _http(base) as http:
        every = (await http.get("/dashboard/api/users")).json()
        row = next(u for u in every["users"] if u["user_id"] == user)
        assert row["total"] == 120 and "approximate" not in row  # under the cap: exact
        assert name not in every["approximate_collections"]
        res = await http.get("/dashboard/api/users", params={"collection": name})
        one: dict[str, Any] = res.json()
        u = one["users"][0]
        assert (u["total"], u["active"], u["deprecated"], u["pinned"]) == (120, 100, 20, 5)
        assert one["approximate"] is False
