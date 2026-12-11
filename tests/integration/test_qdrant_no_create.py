"""Against a real Qdrant: only writes create a collection.

These tests create and delete collections, so they run ONLY when
SYNATYX_IT_QDRANT_URL is set explicitly to a disposable Qdrant (for example
http://localhost:26333). Unset, or unreachable -> every test here is skipped;
nothing ever defaults to localhost:6333, which may be someone else's Qdrant.
Each test uses a unique project slug and deletes whatever it created.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlparse

import pytest
from qdrant_client import AsyncQdrantClient

from src.core.project import collection_for, index_collection_for
from src.storage.qdrant import MEMORY_PAYLOAD_SCHEMA, QdrantStorage
from src.transports.mcp.server import SynatyxMCPServer

QDRANT_URL_ENV = "SYNATYX_IT_QDRANT_URL"
USER = "it-user"


class FakeEmbedder:
    async def embed(self, text: str) -> list[float]:
        seed = hashlib.sha256(text.encode()).digest()
        return [(seed[i % 32] + 1) / 256 for i in range(1536)]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [await self.embed(t) for t in texts]


class Permissive:
    """Redis/Postgres stand-in: every method is an async no-op returning []."""

    def __init__(self, **explicit: Any) -> None:
        self._explicit = explicit

    def __getattr__(self, name: str) -> Any:
        if name in self._explicit:
            return self._explicit[name]
        return AsyncMock(return_value=[])


@pytest.fixture
async def raw() -> AsyncIterator[AsyncQdrantClient]:
    raw_url = os.environ.get(QDRANT_URL_ENV)
    if not raw_url:
        pytest.skip(f"{QDRANT_URL_ENV} not set (these tests create and delete collections)")
    url = urlparse(raw_url)
    client = AsyncQdrantClient(host=url.hostname or "localhost", port=url.port or 6333)
    try:
        await client.get_collections()
    except Exception as exc:
        await client.close()
        pytest.skip(f"Qdrant not reachable via {QDRANT_URL_ENV} ({exc.__class__.__name__})")
    yield client
    await client.close()


@pytest.fixture
def slug() -> str:
    return f"w3it_{uuid.uuid4().hex[:10]}"


@pytest.fixture
async def server(
    raw: AsyncQdrantClient, slug: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SynatyxMCPServer]:
    for mod in ("store", "retrieve", "skill", "pack", "index", "alternatives"):
        monkeypatch.setattr(f"src.core.{mod}.get_embedder", lambda: FakeEmbedder())
    url = urlparse(os.environ[QDRANT_URL_ENV])  # `raw` has already skipped if unset
    default = QdrantStorage(host=url.hostname or "localhost", port=url.port or 6333)
    redis = Permissive(project_get=AsyncMock(return_value=None))
    postgres = Permissive(usage_totals=AsyncMock(return_value={"embedding_tokens": 0}))
    srv = SynatyxMCPServer(default, redis, postgres)  # type: ignore[arg-type]
    yield srv
    for name in (collection_for(slug), index_collection_for(slug)):
        if await raw.collection_exists(name):
            await raw.delete_collection(name)


async def _names(raw: AsyncQdrantClient) -> set[str]:
    return {c.name for c in (await raw.get_collections()).collections}


async def _indexed_fields(raw: AsyncQdrantClient, name: str) -> set[str]:
    info = await raw.get_collection(name)
    return set(info.payload_schema)


async def _wait_indexed(client: AsyncQdrantClient, name: str, fields: set[str]) -> None:
    """Payload indexes are built in the background (the request path does not wait),
    so poll the collection's payload_schema until `fields` are all there."""

    for _ in range(100):
        info = await client.get_collection(name)
        if fields <= set(info.payload_schema):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{name}: payload indexes {fields} not built in 10s")


READS: list[tuple[str, dict[str, Any]]] = [
    ("context_retrieve", {"query": "anything"}),
    ("context_retrieve", {"query": "anything", "memory_layers": ["L2", "L3", "L4"]}),
    ("context_list", {}),
    ("context_list", {"memory_layer": "L4"}),
    ("context_brief", {}),
    ("context_pack", {"query": "anything"}),
    ("context_get", {"item_id": str(uuid.uuid4())}),
    ("context_related", {"item_id": str(uuid.uuid4())}),
    ("context_visualize", {}),
    ("context_alternatives", {"query": "anything"}),
    ("context_gc_stats", {}),
    ("context_index_search", {"query": "anything"}),
    ("context_index_status", {}),
    ("context_skill_find", {"query": "anything"}),
]


@pytest.mark.parametrize(
    ("tool", "args"), READS, ids=[f"{t}-{i}" for i, (t, _) in enumerate(READS)]
)
async def test_read_with_project_creates_no_collection(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str, tool: str, args: dict[str, Any]
) -> None:
    before = await _names(raw)
    result = await server._dispatch(tool, {"user_id": USER, "project": slug, **args})
    assert await _names(raw) == before
    if tool == "context_retrieve":
        assert result["context_items"] == []
        assert f"no collection for project {slug}" in result["diagnostics"]["reason"]
    if tool == "context_list":
        assert result["items"] == [] and result["count"] == 0
    if tool == "context_gc_stats":
        assert result["total_items"] == 0


async def test_index_status_reports_not_indexed_and_creates_no_twin(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str
) -> None:
    result = await server._dispatch("context_index_status", {"user_id": USER, "project": slug})
    assert result["files"] == 0 and result["chunks"] == 0
    assert result["last_indexed_at"] is None and result["stale_files"] == []
    assert index_collection_for(slug) not in await _names(raw)
    hits = await server._dispatch(
        "context_index_search", {"user_id": USER, "project": slug, "query": "x"}
    )
    assert hits["hits"] == [] and hits["count"] == 0
    assert index_collection_for(slug) not in await _names(raw)


async def test_store_creates_collection_with_payload_indexes(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str
) -> None:
    assert collection_for(slug) not in await _names(raw)
    res = await server._dispatch(
        "context_store",
        {"user_id": USER, "project": slug, "content": "a fact", "memory_layer": "L3"},
    )
    assert res["embedded"] is True
    assert collection_for(slug) in await _names(raw)
    await _wait_indexed(raw, collection_for(slug), set(MEMORY_PAYLOAD_SCHEMA))


async def test_store_after_collection_deleted_under_running_server_recreates(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str
) -> None:
    args = {"user_id": USER, "project": slug, "content": "first", "memory_layer": "L3"}
    await server._dispatch("context_store", args)  # caches the storage
    await raw.delete_collection(collection_for(slug))
    assert collection_for(slug) not in await _names(raw)

    res = await server._dispatch("context_store", {**args, "content": "second"})

    assert res["embedded"] is True
    assert collection_for(slug) in await _names(raw)
    await _wait_indexed(raw, collection_for(slug), set(MEMORY_PAYLOAD_SCHEMA))
    listed = await server._dispatch("context_list", {"user_id": USER, "project": slug})
    assert [i["content"] for i in listed["items"]] == ["second"]


async def test_index_push_creates_index_collection_with_index_schema(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str
) -> None:
    from src.core.index import INDEX_PAYLOAD_SCHEMA

    res = await server._dispatch(
        "context_index_push",
        {
            "user_id": USER,
            "project": slug,
            "files": [{"path": "a.py", "content": "def hello():\n    return 1\n"}],
        },
    )
    assert "error" not in res
    assert index_collection_for(slug) in await _names(raw)
    await _wait_indexed(raw, index_collection_for(slug), set(INDEX_PAYLOAD_SCHEMA))


async def test_set_project_creates_collection(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str
) -> None:
    await server._dispatch("context_set_project", {"user_id": USER, "project": slug})
    assert collection_for(slug) in await _names(raw)
    await _wait_indexed(raw, collection_for(slug), set(MEMORY_PAYLOAD_SCHEMA))


async def test_existing_collection_gets_no_payload_indexes_on_first_touch_by_default(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qdrant_client.models import Distance, VectorParams

    from src.config import settings

    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", False)
    await raw.create_collection(
        collection_for(slug), vectors_config=VectorParams(size=1536, distance=Distance.COSINE)
    )
    await server._dispatch("context_list", {"user_id": USER, "project": slug})
    await asyncio.sleep(1.0)  # a wrongly started background build would show by now
    assert await _indexed_fields(raw, collection_for(slug)) == set()


async def test_existing_collection_gets_payload_indexes_on_first_touch_when_the_gate_is_on(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qdrant_client.models import Distance, VectorParams

    from src.config import settings

    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", True)
    await raw.create_collection(
        collection_for(slug), vectors_config=VectorParams(size=1536, distance=Distance.COSINE)
    )
    assert await _indexed_fields(raw, collection_for(slug)) == set()
    await server._dispatch("context_list", {"user_id": USER, "project": slug})
    await _wait_indexed(raw, collection_for(slug), set(MEMORY_PAYLOAD_SCHEMA))


async def test_postgres_only_tool_with_project_creates_nothing(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str
) -> None:
    before = await _names(raw)
    await server._dispatch("context_task_list", {"user_id": USER, "project": slug})
    await server._dispatch("context_skill_list", {"user_id": USER, "project": slug})
    await server._dispatch("context_usage", {"user_id": USER, "project": slug})
    assert await _names(raw) == before


async def test_modifying_a_missing_item_in_a_missing_collection_is_not_found_and_creates_nothing(
    server: SynatyxMCPServer, raw: AsyncQdrantClient, slug: str
) -> None:
    before = await _names(raw)
    with pytest.raises(ValueError, match="not found"):
        await server._dispatch(
            "context_deprecate", {"user_id": USER, "project": slug, "item_id": str(uuid.uuid4())}
        )
    assert await _names(raw) == before
