"""ensure_payload_indexes against a real Qdrant: the dry run, apply, re-run,
repair, empty-skip, conflict and the created_at formats the datetime index must
cope with.

Opt-in like test_qdrant_facet.py: runs only when SYNATYX_IT_QDRANT_URL points at
a disposable Qdrant (e.g. a throwaway qdrant/qdrant:v1.17.1).
"""
from __future__ import annotations

import importlib.util
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    DatetimeRange,
    Direction,
    Distance,
    FieldCondition,
    Filter,
    OrderBy,
    PointStruct,
    VectorParams,
)

from src.core.index import INDEX_PAYLOAD_SCHEMA
from src.storage.qdrant import MEMORY_PAYLOAD_SCHEMA, QdrantStorage, schema_type

URL_ENV = "SYNATYX_IT_QDRANT_URL"
MEMORY_FIELDS = set(MEMORY_PAYLOAD_SCHEMA)


@pytest.fixture
async def env() -> AsyncIterator[tuple[AsyncQdrantClient, str, list[str]]]:
    raw = os.environ.get(URL_ENV)
    if not raw:
        pytest.skip(f"{URL_ENV} not set (these tests create and delete collections)")
    url = urlparse(raw)
    client = AsyncQdrantClient(host=url.hostname or "localhost", port=url.port or 6333)
    try:
        await client.get_collections()
    except Exception as exc:
        await client.close()
        pytest.skip(f"Qdrant not reachable via {URL_ENV} ({exc.__class__.__name__})")
    created: list[str] = []
    yield client, raw, created
    for name in created:
        if await client.collection_exists(name):
            await client.delete_collection(name)
    await client.close()


def _script() -> Any:
    path = Path(__file__).resolve().parents[2] / "scripts" / "ensure_payload_indexes.py"
    spec = importlib.util.spec_from_file_location("ensure_payload_indexes_it", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _make(
    client: AsyncQdrantClient, created: list[str], suffix: str, points: int = 3,
    indexes: dict[str, Any] | None = None,
) -> str:
    name = f"ctx_w2idx_{uuid.uuid4().hex[:8]}{suffix}"
    created.append(name)
    await client.create_collection(
        name, vectors_config=VectorParams(size=4, distance=Distance.COSINE)
    )
    for f, s in (indexes or {}).items():
        await client.create_payload_index(name, f, s, wait=True)
    if points:
        await client.upsert(
            name,
            points=[
                PointStruct(
                    id=i + 1, vector=[0.1] * 4, payload={"user_id": "u", "content": "hello world"}
                )
                for i in range(points)
            ],
            wait=True,
        )
    return name


async def _have(client: AsyncQdrantClient, name: str) -> dict[str, str]:
    info = await client.get_collection(name)
    return {f: str(i.data_type.value) for f, i in info.payload_schema.items()}


async def _run(raw: str, name: str, *flags: str) -> tuple[int, str]:
    mod = _script()
    args = mod._parse(["--qdrant-url", raw, "--only", name, "--pause", "0", *flags])
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = await mod.run(args)
    return int(code), buf.getvalue()


async def test_dry_run_creates_nothing_and_says_what_it_would_do(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw, created = env
    name = await _make(client, created, "")
    code, out = await _run(raw, name)
    assert code == 0 and await _have(client, name) == {}
    print(out)
    assert f"{name}: 3 points" in out and "would create" in out and "DRY RUN" in out


async def test_apply_creates_exactly_the_missing_and_a_rerun_is_a_noop(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw, created = env
    name = await _make(client, created, "", indexes={"user_id": "keyword", "project": "keyword"})
    code, out = await _run(raw, name, "--apply")
    assert code == 0
    assert f"DONE: {len(MEMORY_FIELDS) - 2} index(es) created" in out
    have = await _have(client, name)
    assert set(have) == MEMORY_FIELDS
    assert (have["created_at"], have["importance"], have["is_pinned"]) == (
        "datetime", "float", "bool",
    )
    assert have["metadata.origin"] == "keyword"

    code, out = await _run(raw, name, "--apply")
    assert code == 0 and "DONE: 0 index(es)" in out and await _have(client, name) == have


async def test_a_collection_with_no_indexes_is_repaired_and_empty_ones_are_skipped(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw, created = env
    bare = await _make(client, created, "")
    empty = await _make(client, created, "", points=0)
    for name in (bare, empty):
        code, _ = await _run(raw, name, "--apply")
        assert code == 0
    assert set(await _have(client, bare)) == MEMORY_FIELDS
    assert await _have(client, empty) == {}  # skipped: indexed on its first write instead


async def test_a_conflicting_index_is_reported_and_never_altered(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw, created = env
    name = await _make(client, created, "", indexes={"created_at": "keyword"})
    code, out = await _run(raw, name)
    assert code == 2 and "CONFLICT created_at: indexed as keyword, schema wants datetime" in out
    code, out = await _run(raw, name, "--apply")
    have = await _have(client, name)
    assert code == 2 and "CONFLICTS left untouched (1)" in out
    assert have["created_at"] == "keyword"  # untouched
    assert set(have) == MEMORY_FIELDS  # everything else was still created


async def test_index_collections_are_repaired_with_their_own_schema_and_content_text_is_opt_in(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw, created = env
    idx = await _make(client, created, "__index")
    mem = await _make(client, created, "")
    code, _ = await _run(raw, idx, "--apply")
    assert code == 0
    have = await _have(client, idx)
    # including the text index on content
    assert have == {f: schema_type(s) for f, s in INDEX_PAYLOAD_SCHEMA.items()}

    await _run(raw, mem, "--apply")
    assert "content" not in await _have(client, mem)
    await _run(raw, mem, "--apply", "--with-content-text")
    assert (await _have(client, mem))["content"] == "text"


async def test_the_app_helper_skips_existing_indexes_and_never_retypes_one(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw, created = env
    name = await _make(client, created, "", indexes={"user_id": "integer"})
    url = urlparse(raw)
    storage = QdrantStorage(
        host=url.hostname or "localhost", port=url.port or 6333, collection_name=name
    )
    assert await storage.ensure_payload_indexes(MEMORY_PAYLOAD_SCHEMA, wait=True) == []
    have = await _have(client, name)
    assert have["user_id"] == "integer" and set(have) == MEMORY_FIELDS
    await storage.close()


async def test_the_request_path_returns_at_once_and_qdrant_builds_the_indexes_anyway(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    import asyncio

    client, raw, created = env
    name = await _make(client, created, "", points=50)
    url = urlparse(raw)
    storage = QdrantStorage(
        host=url.hostname or "localhost", port=url.port or 6333, collection_name=name
    )
    assert await storage.ensure_payload_indexes(MEMORY_PAYLOAD_SCHEMA) == []  # wait=False
    for _ in range(100):  # the build finishes in the background
        if set(await _have(client, name)) == MEMORY_FIELDS:
            break
        await asyncio.sleep(0.1)
    assert set(await _have(client, name)) == MEMORY_FIELDS
    await storage.close()


async def test_created_at_naive_and_offset_values_share_one_datetime_index(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw, created = env
    name = await _make(client, created, "", points=0, indexes={"created_at": "datetime"})
    values = [  # isoformat() of aware and (legacy) naive datetimes, as the app writes them
        "2026-01-01T10:00:00",              # naive
        "2026-01-01T09:00:00+00:00",
        "2026-01-02T00:00:00.123456",       # naive, microseconds
        "2025-12-31T23:00:00+00:00",
        "2026-01-01T12:00:00+02:00",        # = 10:00 UTC
    ]
    await client.upsert(
        name,
        points=[PointStruct(id=i + 1, vector=[0.1] * 4, payload={"created_at": v, "v": v})
                for i, v in enumerate(values)],
        wait=True,
    )
    info = await client.get_collection(name)
    assert info.payload_schema["created_at"].points == 5  # every value was indexed

    desc, _ = await client.scroll(
        name, limit=10, with_payload=["v"],
        order_by=OrderBy(key="created_at", direction=Direction.DESC),
    )
    order = [p.payload["v"] for p in desc if p.payload]
    # naive values are read as UTC: 10:00 naive sorts level with 12:00+02:00 (10:00Z)
    assert order[0] == "2026-01-02T00:00:00.123456"
    assert order[-2:] == ["2026-01-01T09:00:00+00:00", "2025-12-31T23:00:00+00:00"]
    assert set(order[1:3]) == {"2026-01-01T10:00:00", "2026-01-01T12:00:00+02:00"}

    ranged, _ = await client.scroll(
        name, limit=10, with_payload=["v"],
        scroll_filter=Filter(must=[FieldCondition(
            key="created_at", range=DatetimeRange(gte=datetime(2026, 1, 1, 9, 30, tzinfo=UTC)),
        )]),
    )
    assert sorted(p.payload["v"] for p in ranged if p.payload) == sorted(
        ["2026-01-01T10:00:00", "2026-01-01T12:00:00+02:00", "2026-01-02T00:00:00.123456"]
    )
