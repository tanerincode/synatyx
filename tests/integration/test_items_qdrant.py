"""The dashboard item list against a real Qdrant: filters, order_by paging on tied
data, items missing the sort field, and the q substring fallback / text index.

Opt-in like test_qdrant_facet.py: runs only when SYNATYX_IT_QDRANT_URL is set to a
disposable Qdrant (e.g. a throwaway qdrant/qdrant:v1.17.1).
"""
from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import PointStruct
from starlette.applications import Starlette
from starlette.testclient import TestClient

from src.storage.qdrant import CONTENT_TEXT_INDEX, VECTOR_SIZE, QdrantStorage
from src.transports.mcp.dashboard import DASHBOARD_ROUTES

URL_ENV = "SYNATYX_IT_QDRANT_URL"
BASE = datetime(2026, 3, 1, tzinfo=UTC)


class _Qdrant:
    """The slice of the app's storage the list endpoint touches, on a real Qdrant."""

    def __init__(self, raw_url: str, name: str) -> None:
        url = urlparse(raw_url)
        self.store = QdrantStorage(
            host=url.hostname or "localhost", port=url.port or 6333, collection_name=name
        )
        self.name = name

    async def get_all_collections(self) -> list[str]:
        return [self.name]

    def scoped(self, name: str) -> QdrantStorage:
        return self.store


class _Postgres:
    async def task_count(self, *_: Any, **__: Any) -> int:
        return 0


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
    for _ in range(100):
        info = await client.get_collection(name)
        if fields <= set(info.payload_schema):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{name}: payload indexes {fields} not built in 10s")


def _payload(n: int, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "user_id": "u1", "content": f"memory number {n}", "memory_layer": "L3",
        "importance": (n % 4) / 10,  # 4 distinct values over many points: heavy ties
        "is_pinned": False, "is_deprecated": False, "project": "p", "metadata": {},
        "created_at": (BASE + timedelta(hours=n % 5)).isoformat(),  # ties here too
    }
    base.update(kw)
    return base


async def _setup(
    env: tuple[AsyncQdrantClient, str, list[str]], points: dict[int, dict[str, Any]],
    *, text_index: bool = False,
) -> tuple[TestClient, str, _Qdrant]:
    client, raw_url, created = env
    name = f"ctx_w2items_{uuid.uuid4().hex[:8]}"
    created.append(name)
    q = _Qdrant(raw_url, name)
    await q.store.init_collection()
    wanted = {"created_at", "importance", "metadata.origin", "metadata.type", "is_pinned"}
    await _wait_indexed(client, name, wanted)
    if text_index:
        await q.store.ensure_payload_indexes({"content": CONTENT_TEXT_INDEX}, wait=True)
        await _wait_indexed(client, name, {"content"})
    await client.upsert(
        name,
        points=[
            PointStruct(id=str(uuid.UUID(int=n)), vector=[0.1] * VECTOR_SIZE, payload=p)
            for n, p in points.items()
        ],
        wait=True,
    )
    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = q
    app.state.postgres = _Postgres()
    return TestClient(app), name, q


def _get(tc: TestClient, name: str, **params: Any) -> dict[str, Any]:
    res = tc.get("/dashboard/api/items", params={"collection": name, **params})
    assert res.status_code == 200, res.text
    return res.json()


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def test_page_5_of_15_matches_a_python_sort_on_tied_data(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    points = {n: _payload(n) for n in range(1, 91)}  # 6 pages of 15
    tc, name, _ = await _setup(env, points)
    ids = {str(uuid.UUID(int=n)): p for n, p in points.items()}
    for sort, key, desc in (
        ("-importance", lambda i: ids[i]["importance"], True),
        ("importance", lambda i: ids[i]["importance"], False),
        ("-created_at", lambda i: _ts(ids[i]["created_at"]), True),
        ("created_at", lambda i: _ts(ids[i]["created_at"]), False),
    ):
        seen: list[str] = []
        for offset in range(0, 90, 15):
            res = _get(tc, name, sort=sort, limit=15, offset=offset)
            assert res["total"] == 90 and res["capped"] is False
            seen += [i["id"] for i in res["items"]]
        assert len(seen) == 90 and len(set(seen)) == 90, sort  # stable: no dup, no gap
        keys = [key(i) for i in seen]
        assert keys == sorted(keys, reverse=desc), sort
        page5 = _get(tc, name, sort=sort, limit=15, offset=60)
        assert [i["id"] for i in page5["items"]] == seen[60:75], sort


async def test_filters_are_pushed_down(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    points = {
        1: _payload(1, metadata={"origin": "user-stated", "type": "decision"}),
        2: _payload(2, metadata={"origin": "agent-inferred"}, user_id="u2"),
        3: _payload(3, memory_layer="L2"),
        4: _payload(4, is_deprecated=True),
        5: _payload(5, type="decision"),  # type at the top level
    }
    tc, name, _ = await _setup(env, points)
    u = lambda n: str(uuid.UUID(int=n))  # noqa: E731
    assert {i["id"] for i in _get(tc, name)["items"]} == {u(1), u(2), u(3), u(5)}
    assert {i["id"] for i in _get(tc, name, type="decision")["items"]} == {u(1), u(5)}
    assert [i["id"] for i in _get(tc, name, origin="user-stated")["items"]] == [u(1)]
    assert [i["id"] for i in _get(tc, name, layer="L2")["items"]] == [u(3)]
    assert [i["id"] for i in _get(tc, name, user="u2")["items"]] == [u(2)]
    assert _get(tc, name, include_deprecated="true")["total"] == 5
    # created_at hour offsets are n % 5: items 2 and 7 sit at +2h; only 2 is in the set
    day = (BASE + timedelta(hours=2)).isoformat()
    assert [i["id"] for i in _get(tc, name, **{"from": day, "to": day})["items"]] == [u(2)]


async def test_items_missing_the_sort_field_come_last_in_id_order(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    points = {n: _payload(n) for n in range(1, 21)}
    for n in (3, 7, 11):
        del points[n]["importance"]
    tc, name, _ = await _setup(env, points)
    missing = [str(uuid.UUID(int=n)) for n in (3, 7, 11)]
    for sort in ("importance", "-importance"):
        everything = [i["id"] for i in _get(tc, name, sort=sort, limit=200)["items"]]
        assert len(everything) == 20 and everything[-3:] == missing
        paged: list[str] = []
        for offset in range(0, 20, 6):  # 6,6,6,2: the 3rd page straddles the boundary
            res = _get(tc, name, sort=sort, limit=6, offset=offset)
            assert res["total"] == 20
            paged += [i["id"] for i in res["items"]]
        # no row twice or lost across pages (order inside a page of tied rows is free)
        assert len(set(paged)) == 20 and set(paged) == set(everything), sort
        assert paged[-3:] == missing, sort


async def test_q_substring_fallback_and_text_index_mode(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    points = {
        1: _payload(1, content="Alpha fact about Redis"),
        2: _payload(2, content="Beta note on postgres"),
        3: _payload(3, content="Gamma ALPHA again", memory_layer="L2"),
    }
    tc, name, _ = await _setup(env, points)
    res = _get(tc, name, q="alpha")
    assert res["q_mode"] == "substring" and res["total"] == 2
    assert _get(tc, name, q="lpha ag")["total"] == 1  # a fragment of two words
    assert _get(tc, name, q="alpha", layer="L2")["total"] == 1

    indexed, iname, _ = await _setup(env, points, text_index=True)
    res = _get(indexed, iname, q="alpha")
    assert res["q_mode"] == "text-index" and res["total"] == 2
    assert _get(indexed, iname, q="alph")["total"] == 0  # tokens, not substrings
