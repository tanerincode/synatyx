"""QDRANT_BUILD_INDEXES_ON_EXISTING and ensure_payload_indexes --limit on a real Qdrant.

With the gate off (the default), an existing collection is never given a payload
index by a request-path trigger, the old set included; a collection created by the
process gets the full schema. The script's --apply --limit N works through the
collections that need work N at a time and stops at the first failure.

Opt-in like the other Qdrant integration tests (SYNATYX_IT_QDRANT_URL).
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from src.config import settings
from src.core.project import ProjectManager
from src.storage.qdrant import MEMORY_PAYLOAD_SCHEMA, VECTOR_SIZE, QdrantStorage

URL_ENV = "SYNATYX_IT_QDRANT_URL"
FULL = set(MEMORY_PAYLOAD_SCHEMA)
# The memory-collection index set at 4b0c927 (origin/main): `git show
# 4b0c927:src/storage/qdrant.py`, init_collection. The names are the point of the test.
OLD_SET = {
    "user_id": "keyword",
    "memory_layer": "keyword",
    "is_deprecated": "bool",
    "project": "keyword",
    "session_id": "keyword",
    "type": "keyword",
}


@pytest.fixture
async def env() -> AsyncIterator[tuple[AsyncQdrantClient, str, QdrantStorage, list[str]]]:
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
    yield client, raw, base, created
    for name in created:
        if await client.collection_exists(name):
            await client.delete_collection(name)
    await client.close()
    await base.close()


class _Redis:
    async def project_set(self, user: str, slug: str) -> None:
        return None


async def _schema(client: AsyncQdrantClient, name: str) -> dict[str, str]:
    info = await client.get_collection(name)
    return {f: str(i.data_type.value) for f, i in info.payload_schema.items()}


async def _wait_for(client: AsyncQdrantClient, name: str, fields: set[str]) -> None:
    for _ in range(100):
        if fields <= set(await _schema(client, name)):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{name}: {fields - set(await _schema(client, name))} not built in 10s")


async def _old_collection(client: AsyncQdrantClient, created: list[str], tag: str) -> str:
    """A production-shaped collection: the old index set, with points."""
    name = f"ctx_w3gate{tag}"
    created.append(name)
    await client.create_collection(
        name, vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    for field, schema in OLD_SET.items():
        await client.create_payload_index(name, field, schema, wait=True)
    await client.upsert(
        name,
        points=[
            PointStruct(
                id=str(uuid.UUID(int=i)), vector=[0.1] * VECTOR_SIZE,
                payload={
                    "user_id": "u", "content": f"memory {i}", "importance": 0.5,
                    "created_at": "2026-03-01T00:00:00+00:00",
                    "is_deprecated": False, "is_pinned": False,
                },
            )
            for i in range(1, 4)
        ],
        wait=True,
    )
    assert await _schema(client, name) == OLD_SET
    return name


def _manager(base: QdrantStorage) -> ProjectManager:
    return ProjectManager(_Redis(), base)  # type: ignore[arg-type]


# ── the gate ─────────────────────────────────────────────────────────────────

async def test_with_the_gate_off_an_existing_old_collection_is_never_indexed(
    env: tuple[AsyncQdrantClient, str, QdrantStorage, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, base, created = env
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", False)
    name = await _old_collection(client, created, uuid.uuid4().hex[:8])
    slug = name.removeprefix("ctx_")
    pm = _manager(base)

    store = await pm.get_storage_for(slug)  # trigger: ProjectManager._storage_for_slug
    assert store.collection_name == name
    await store.init_collection()  # trigger: startup / set_project on an existing collection
    await pm.set_project("u", slug)
    await store.upsert_points(  # trigger: the write path on an existing collection
        [PointStruct(id=str(uuid.UUID(int=99)), vector=[0.1] * VECTOR_SIZE,
                     payload={"user_id": "u", "created_at": "2026-03-02T00:00:00+00:00"})]
    )
    await asyncio.sleep(1.0)  # builds are asynchronous: give a wrongly started one time to show
    assert await _schema(client, name) == OLD_SET  # unchanged: not one index added


async def test_with_the_gate_on_an_existing_collection_gets_the_full_schema(
    env: tuple[AsyncQdrantClient, str, QdrantStorage, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, base, created = env
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", True)
    name = await _old_collection(client, created, uuid.uuid4().hex[:8])
    await _manager(base).get_storage_for(name.removeprefix("ctx_"))
    await _wait_for(client, name, FULL)  # today's behaviour, built in the background


@pytest.mark.parametrize("gate", [False, True])
async def test_a_brand_new_collection_gets_the_full_schema_either_way(
    env: tuple[AsyncQdrantClient, str, QdrantStorage, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    gate: bool,
) -> None:
    client, _, base, created = env
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", gate)
    slug = f"w3gatenew{uuid.uuid4().hex[:8]}"
    name = f"ctx_{slug}"
    created.append(name)
    assert not await client.collection_exists(name)
    await _manager(base).set_project("u", slug)  # a write: creates it
    await _wait_for(client, name, FULL)


@pytest.mark.parametrize("gate", [False, True])
async def test_a_write_to_a_deleted_collection_recreates_it_with_the_full_schema(
    env: tuple[AsyncQdrantClient, str, QdrantStorage, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    gate: bool,
) -> None:
    client, _, base, created = env
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", gate)
    name = await _old_collection(client, created, uuid.uuid4().hex[:8])
    store = base.scoped(name)
    await client.delete_collection(name)  # deleted under a running server
    await store.upsert_points(
        [PointStruct(id=str(uuid.UUID(int=1)), vector=[0.1] * VECTOR_SIZE,
                     payload={"user_id": "u", "created_at": "2026-03-02T00:00:00+00:00"})]
    )
    assert await client.collection_exists(name)  # recreated: a NEW collection
    await _wait_for(client, name, FULL)


# ── --limit ──────────────────────────────────────────────────────────────────

def _script() -> Any:
    path = Path(__file__).resolve().parents[2] / "scripts" / "ensure_payload_indexes.py"
    spec = importlib.util.spec_from_file_location("ensure_payload_indexes_gate_it", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _needy(client: AsyncQdrantClient, created: list[str], tag: str, n: int) -> list[str]:
    names = []
    for i in range(n):
        name = f"ctx_w3lim{tag}_{i}"  # sorted order == creation order
        created.append(name)
        await client.create_collection(
            name, vectors_config=VectorParams(size=4, distance=Distance.COSINE)
        )
        await client.upsert(
            name,
            points=[PointStruct(id=1, vector=[0.1] * 4, payload={"user_id": "u"})],
            wait=True,
        )
        names.append(name)
    return names


async def _apply(
    raw: str, names: list[str], *flags: str, client_cls: Any = None
) -> tuple[int, str, str]:
    mod = _script()
    if client_cls is not None:
        url = urlparse(raw)
        mod._client = lambda _a: client_cls(host=url.hostname, port=url.port)
    args = mod._parse(
        ["--qdrant-url", raw, "--pause", "0", "--apply", *flags,
         *[x for n in names for x in ("--only", n)]]
    )
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = await mod.run(args)
    return int(code), out.getvalue(), err.getvalue()


async def test_limit_2_over_5_needy_collections_does_2_then_the_next_2(
    env: tuple[AsyncQdrantClient, str, QdrantStorage, list[str]],
) -> None:
    client, raw, _, created = env
    tag = uuid.uuid4().hex[:8]
    needy = await _needy(client, created, tag, 5)
    done = f"ctx_w3lim{tag}_done"  # already complete: sorts after the others, never counted
    created.append(done)
    await client.create_collection(
        done, vectors_config=VectorParams(size=4, distance=Distance.COSINE)
    )
    await client.upsert(
        done, points=[PointStruct(id=1, vector=[0.1] * 4, payload={"user_id": "u"})], wait=True
    )
    complete = QdrantStorage(
        host=urlparse(raw).hostname or "localhost", port=urlparse(raw).port or 6333,
        collection_name=done,
    )
    assert await complete.ensure_payload_indexes(complete.payload_schema(), wait=True) == []
    await _wait_for(client, done, FULL)
    scope = [*needy, done]

    code, out, _ = await _apply(raw, scope, "--limit", "2")
    assert code == 0 and "done 2, remaining 3" in out
    schemas = [set(await _schema(client, n)) for n in needy]
    assert [s >= FULL for s in schemas] == [True, True, False, False, False]
    assert all(not s for s in schemas[2:])

    code, out, _ = await _apply(raw, scope, "--limit", "2")
    assert code == 0 and "done 2, remaining 1" in out
    schemas = [set(await _schema(client, n)) for n in needy]
    assert [s >= FULL for s in schemas] == [True, True, True, True, False]

    code, out, _ = await _apply(raw, scope, "--limit", "2")
    assert code == 0 and "done 1, remaining 0" in out
    code, out, _ = await _apply(raw, scope, "--limit", "2")
    assert code == 0 and "done 0, remaining 0" in out


async def test_apply_stops_at_the_first_failure_and_leaves_the_rest_alone(
    env: tuple[AsyncQdrantClient, str, QdrantStorage, list[str]],
) -> None:
    client, raw, _, created = env
    needy = await _needy(client, created, uuid.uuid4().hex[:8], 4)

    class Flaky(AsyncQdrantClient):
        async def create_payload_index(self, collection_name: str, *a: Any, **kw: Any) -> Any:
            if collection_name == needy[1]:
                raise RuntimeError("index build refused")
            return await super().create_payload_index(collection_name, *a, **kw)

    code, out, err = await _apply(raw, needy, "--limit", "3", client_cls=Flaky)
    assert code == 1
    assert f"STOPPED at {needy[1]}." in err and "index build refused" in err
    assert "done 1, remaining 3" in err
    assert set(await _schema(client, needy[0])) >= FULL  # finished before the failure
    assert not await _schema(client, needy[2]) and not await _schema(client, needy[3])
