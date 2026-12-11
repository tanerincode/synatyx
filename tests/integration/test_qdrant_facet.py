"""collection_stats against a real Qdrant: the facet path and its fallback.

Opt-in like test_qdrant_no_create.py: runs only when SYNATYX_IT_QDRANT_URL is
set to a disposable Qdrant (e.g. a throwaway qdrant/qdrant:v1.17.1).
"""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from urllib.parse import urlparse

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from src.models.memory_layer import MemoryLayer
from src.storage.qdrant import VECTOR_SIZE, QdrantStorage

URL_ENV = "SYNATYX_IT_QDRANT_URL"


@pytest.fixture
async def env() -> AsyncIterator[tuple[AsyncQdrantClient, str, list[str]]]:
    raw_url = os.environ.get(URL_ENV)
    if not raw_url:
        pytest.skip(f"{URL_ENV} not set (these tests create and delete collections)")
    url = urlparse(raw_url)
    client = AsyncQdrantClient(host=url.hostname or "localhost", port=url.port or 6333)
    try:
        await client.get_collections()
    except Exception as exc:
        await client.close()
        pytest.skip(f"Qdrant not reachable via {URL_ENV} ({exc.__class__.__name__})")
    created: list[str] = []
    yield client, raw_url, created
    for name in created:
        if await client.collection_exists(name):
            await client.delete_collection(name)
    await client.close()


async def _wait_indexed(client: AsyncQdrantClient, name: str, fields: set[str]) -> None:
    """Payload indexes are built in the background (the request path does not wait),
    so poll the collection's payload_schema until `fields` are all there."""
    import asyncio

    for _ in range(100):
        info = await client.get_collection(name)
        if fields <= set(info.payload_schema):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{name}: payload indexes {fields} not built in 10s")


def _points() -> list[PointStruct]:
    spec = [  # (layer, deprecated, pinned)
        ("L2", False, False), ("L2", True, False), ("L3", False, True), ("L3", False, False),
        ("L3", True, True), ("L4", False, True), ("L4", False, False), ("L1", False, False),
    ]
    return [
        PointStruct(
            id=str(uuid.uuid4()), vector=[0.1] * VECTOR_SIZE,
            payload={"memory_layer": layer, "is_deprecated": dep, "is_pinned": pin,
                     "user_id": "u"},
        )
        for layer, dep, pin in spec
    ]


EXPECTED = {
    "total": 8, "active": 6, "deprecated": 2, "pinned": 2,
    "by_layer": {"L1": 1, "L2": 1, "L3": 2, "L4": 2},
}


def _storage(raw_url: str, name: str) -> QdrantStorage:
    url = urlparse(raw_url)
    return QdrantStorage(
        host=url.hostname or "localhost", port=url.port or 6333, collection_name=name
    )


async def test_stats_via_facet_on_an_indexed_collection(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw_url, created = env
    name = f"ctx_w3facet_{uuid.uuid4().hex[:8]}"
    created.append(name)
    storage = _storage(raw_url, name)
    await storage.init_collection()  # creates the payload indexes
    await _wait_indexed(client, name, {"memory_layer", "is_deprecated", "user_id"})
    await client.upsert(name, points=_points())

    facet = await storage.facet_counts("memory_layer")
    assert sum(facet.values()) == 8  # the facet itself works on 1.17.1

    stats = await storage.collection_stats()
    assert {k: stats[k] for k in ("total", "active", "deprecated", "pinned")} == {
        k: EXPECTED[k] for k in ("total", "active", "deprecated", "pinned")  # type: ignore[index]
    }
    assert stats["by_layer"] == EXPECTED["by_layer"]
    assert set(stats["by_layer"]) == {ly.value for ly in MemoryLayer}


async def test_stats_fall_back_on_a_collection_without_payload_indexes(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw_url, created = env
    name = f"ctx_w3nofacet_{uuid.uuid4().hex[:8]}"
    created.append(name)
    await client.create_collection(
        name, vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    await client.upsert(name, points=_points())
    storage = _storage(raw_url, name)

    with pytest.raises(Exception):  # noqa: B017 - the facet really does fail without an index
        await storage.facet_counts("memory_layer")

    stats = await storage.collection_stats()
    assert stats["total"] == 8 and stats["active"] == 6 and stats["pinned"] == 2
    assert stats["by_layer"] == EXPECTED["by_layer"]


async def test_stats_of_empty_and_missing_collections_are_zeros(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw_url, created = env
    empty = f"ctx_w3empty_{uuid.uuid4().hex[:8]}"
    created.append(empty)
    await client.create_collection(
        empty, vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    for name in (empty, f"ctx_w3missing_{uuid.uuid4().hex[:8]}"):
        stats = await _storage(raw_url, name).collection_stats()
        assert (stats["total"], stats["active"], stats["deprecated"], stats["pinned"]) == (
            0, 0, 0, 0,
        )
    assert not await client.collection_exists(name)  # the read did not create it


# ── code-index stats (dashboard /indexes) ────────────────────────────────────

def _index_points() -> list[PointStruct]:
    spec = [  # (path, chunk_index, chunk_total, language, user, indexed_at)
        ("a.py", 0, 2, "python", "u1", "2026-08-03T10:00:00+00:00"),
        ("a.py", 1, 2, "python", "u1", "2026-08-03T10:00:00+00:00"),
        ("b.py", 0, 1, "python", "u2", "2026-08-04T09:30:00+00:00"),
        ("README.md", 0, 1, "markdown", "u1", "2026-08-02T08:00:00+00:00"),
    ]
    return [
        PointStruct(
            id=str(uuid.uuid4()), vector=[0.1] * VECTOR_SIZE,
            payload={"path": p, "chunk_index": i, "chunk_total": t, "language": lang,
                     "user_id": u, "indexed_at": ts, "content": f"body of {p}#{i}"},
        )
        for p, i, t, lang, u, ts in spec
    ]


EXPECTED_INDEX = {
    "files": 3, "chunks": 4, "by_language": {"python": 2, "markdown": 1}, "users": ["u1", "u2"],
}


async def test_index_stats_use_facets_and_order_by_on_an_indexed_collection(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    from qdrant_client.models import FieldCondition, MatchValue

    from src.transports.mcp.dashboard.indexes import _index_stats

    client, raw_url, created = env
    name = f"ctx_w3ix_{uuid.uuid4().hex[:8]}__index"
    created.append(name)
    storage = _storage(raw_url, name)
    await storage.init_collection()  # index payload schema, incl. indexed_at as datetime
    await _wait_indexed(client, name, {"language", "user_id", "chunk_index", "indexed_at"})
    await client.upsert(name, points=_index_points())

    first = [FieldCondition(key="chunk_index", match=MatchValue(value=0))]
    assert await storage.facet_counts("language", first) == {"python": 2, "markdown": 1}
    assert await storage.facet_counts("user_id", first) == {"u1": 2, "u2": 1}

    stats = await _index_stats(storage)
    assert stats is not None
    assert {k: stats[k] for k in EXPECTED_INDEX} == EXPECTED_INDEX
    assert stats["last_indexed_at"] == "2026-08-04T09:30:00+00:00"
    assert "approximate" not in stats


async def test_index_stats_without_payload_indexes_fall_back_to_a_scroll_for_last(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    from qdrant_client.models import Direction, OrderBy

    from src.transports.mcp.dashboard.indexes import _index_stats

    client, raw_url, created = env
    name = f"ctx_w3ixraw_{uuid.uuid4().hex[:8]}__index"
    created.append(name)
    await client.create_collection(
        name, vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    await client.upsert(name, points=_index_points())
    storage = _storage(raw_url, name)

    with pytest.raises(Exception):  # noqa: B017 - no index: the facet fails
        await storage.facet_counts("language")
    with pytest.raises(Exception):  # noqa: B017 - no datetime index: order_by fails
        await storage.scroll_by_conditions(
            [], limit=1, with_payload=["indexed_at"],
            order_by=OrderBy(key="indexed_at", direction=Direction.DESC),
        )

    stats = await _index_stats(storage)  # no exception reaches the caller
    assert stats is not None
    assert {k: stats[k] for k in EXPECTED_INDEX} == EXPECTED_INDEX
    assert stats["last_indexed_at"] == "2026-08-04T09:30:00+00:00"  # newest, by a bounded scroll


async def test_index_stats_of_an_empty_index_is_none(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    from src.transports.mcp.dashboard.indexes import _index_stats

    client, raw_url, created = env
    name = f"ctx_w3ixempty_{uuid.uuid4().hex[:8]}__index"
    created.append(name)
    await _storage(raw_url, name).init_collection()
    assert await _index_stats(_storage(raw_url, name)) is None
