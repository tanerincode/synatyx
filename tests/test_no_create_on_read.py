"""Routing rules: only writes create a collection; reads of a missing one are empty."""
from __future__ import annotations

import types
import uuid
from typing import Any

import pytest
from qdrant_client.http.exceptions import UnexpectedResponse

from src.core.project import ProjectManager
from src.models.context import ContextItem
from src.models.memory_layer import MemoryLayer
from src.storage.qdrant import MEMORY_PAYLOAD_SCHEMA, QdrantStorage, is_missing_collection
from src.transports.mcp.server import SynatyxMCPServer

NO_COLLECTION = (
    b'{"status":{"error":"Not found: Collection `ctx_x` doesn\'t exist!"},"time":0.0}'
)
NO_POINT = b'{"status":{"error":"Not found: No point with id abc found"},"time":0.0}'


def _http(status: int, body: bytes) -> UnexpectedResponse:
    return UnexpectedResponse(status, "x", body, {})  # type: ignore[arg-type]


class FakeClient:
    """Stands in for AsyncQdrantClient. `exists` models the server's state."""

    def __init__(self, exists: bool = False) -> None:
        self.exists = exists
        self.calls: list[str] = []
        self.created = 0
        self.indexes = 0
        self.fail_with: Exception | None = None

    def _need(self, op: str) -> None:
        self.calls.append(op)
        if self.fail_with is not None:
            raise self.fail_with
        if not self.exists:
            raise _http(404, NO_COLLECTION)

    async def get_collection(self, name: str) -> Any:
        self._need("get_collection")
        return types.SimpleNamespace(points_count=0)

    async def collection_exists(self, name: str) -> bool:
        return self.exists

    async def create_collection(self, **kw: Any) -> None:
        self.calls.append("create_collection")
        self.created += 1
        self.exists = True

    async def create_payload_index(self, **kw: Any) -> None:
        self.indexes += 1

    async def upsert(self, **kw: Any) -> None:
        self._need("upsert")

    async def set_payload(self, **kw: Any) -> None:
        self._need("set_payload")

    async def delete_payload(self, **kw: Any) -> None:
        self._need("delete_payload")

    async def delete(self, **kw: Any) -> None:
        self._need("delete")

    async def retrieve(self, **kw: Any) -> list[Any]:
        self._need("retrieve")
        return []

    async def count(self, **kw: Any) -> Any:
        self._need("count")
        return types.SimpleNamespace(count=0)

    async def scroll(self, **kw: Any) -> Any:
        self._need("scroll")
        return [], None

    async def query_points(self, **kw: Any) -> Any:
        self._need("query_points")
        return types.SimpleNamespace(points=[])


def _storage(client: FakeClient, name: str = "ctx_x") -> QdrantStorage:
    s = QdrantStorage(collection_name=name)
    s._client = client  # type: ignore[assignment]
    return s


def _item() -> ContextItem:
    return ContextItem(
        user_id="u", content="c", memory_layer=MemoryLayer.L3, embedding=[0.1] * 1536
    )


# -- matching is narrow ------------------------------------------------------

def test_missing_collection_match_is_narrow() -> None:
    assert is_missing_collection(_http(404, NO_COLLECTION))
    assert not is_missing_collection(_http(404, NO_POINT))
    assert not is_missing_collection(_http(400, NO_COLLECTION))
    assert not is_missing_collection(_http(500, b"collection not found"))
    assert not is_missing_collection(ConnectionRefusedError("refused"))
    assert not is_missing_collection(ValueError("Collection x not found"))


# -- reads of a missing collection are empty, and never create ---------------

async def test_reads_on_missing_collection_are_empty() -> None:
    client = FakeClient(exists=False)
    s = _storage(client)
    assert await s.search([0.1] * 1536, "u") == []
    assert await s.list_items("u") == []
    assert await s.count_items("u") == 0
    assert await s.get_by_id(str(uuid.uuid4())) is None
    assert await s.get_item(str(uuid.uuid4())) is None
    assert await s.scan_all_items() == ([], None)
    assert await s.scroll_by_conditions([]) == ([], None)
    assert await s.query_dense([0.1], [], 5) == []
    assert (await s.collection_stats())["total"] == 0
    assert client.created == 0


@pytest.mark.parametrize(
    "exc",
    [ConnectionRefusedError("refused"), _http(400, b"bad request"), _http(500, b"boom"),
     _http(404, NO_POINT)],
)
async def test_other_errors_on_reads_still_raise(exc: Exception) -> None:
    client = FakeClient(exists=True)
    client.fail_with = exc
    s = _storage(client)
    with pytest.raises(type(exc)):
        await s.list_items("u")
    with pytest.raises(type(exc)):
        await s.count_items("u")
    with pytest.raises(type(exc)):
        await s.search([0.1] * 1536, "u")


# -- limit 1: only inserting points recreates --------------------------------

async def test_upsert_recreates_a_deleted_collection_and_retries() -> None:
    client = FakeClient(exists=False)
    s = _storage(client)
    await s.upsert(_item())
    assert client.created == 1
    # memory payload indexes installed on recreate
    assert client.indexes == len(MEMORY_PAYLOAD_SCHEMA)
    assert client.calls.count("upsert") == 2  # 404, then the retry


async def test_skill_upsert_and_upsert_points_recreate() -> None:
    client = FakeClient(exists=False)
    s = _storage(client)
    await s.skill_upsert(str(uuid.uuid4()), "n", "n", [0.1] * 1536, "u")
    assert client.created == 1
    client.exists = False
    await s.upsert_points([object()])  # type: ignore[list-item]
    assert client.created == 2


async def test_upsert_other_errors_raise_without_creating() -> None:
    for exc in (ConnectionRefusedError("x"), _http(500, b"boom"), _http(400, b"bad")):
        client = FakeClient(exists=True)
        client.fail_with = exc
        with pytest.raises(type(exc)):
            await _storage(client).upsert(_item())
        assert client.created == 0


async def test_mutators_on_missing_collection_never_create() -> None:
    client = FakeClient(exists=False)
    s = _storage(client)
    pid = str(uuid.uuid4())
    await s.deprecate(pid, reason="r")
    await s.undeprecate(pid)
    await s.set_pinned(pid, True)
    await s.touch([pid])
    await s.delete(pid)
    await s.hard_delete(pid)
    await s.delete_by_user("u")
    await s.delete_by_conditions([])
    await s.set_payload({"a": 1}, [pid])
    assert client.created == 0
    assert "upsert" not in client.calls


async def test_index_collection_recreate_installs_index_schema() -> None:
    from src.core.index import INDEX_PAYLOAD_SCHEMA

    client = FakeClient(exists=False)
    s = _storage(client, "ctx_x__index")
    await s.upsert_points([object()])  # type: ignore[list-item]
    assert client.indexes == len(INDEX_PAYLOAD_SCHEMA)


# -- ProjectManager routing --------------------------------------------------

class FakeRedis:
    def __init__(self) -> None:
        self.pointer: str | None = "proj"

    async def project_get(self, user_id: str) -> str | None:
        return self.pointer

    async def project_set(self, user_id: str, slug: str) -> None:
        self.pointer = slug


def _patch_client(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> None:
    orig = QdrantStorage.__init__

    def init(self: QdrantStorage, *a: Any, **kw: Any) -> None:
        orig(self, *a, **kw)
        self._client = client  # type: ignore[assignment]

    monkeypatch.setattr(QdrantStorage, "__init__", init)


async def test_routing_never_creates(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(exists=False)
    _patch_client(monkeypatch, client)
    pm = ProjectManager(FakeRedis(), QdrantStorage())  # type: ignore[arg-type]
    await pm.get_storage_for("Brand New")
    await pm.get_storage("u")
    await pm.get_l4_storage()
    await pm.get_index_storage("brand_new")
    assert client.created == 0 and client.indexes == 0


async def test_routing_existing_collection_gets_no_indexes_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeClient(exists=True)
    _patch_client(monkeypatch, client)
    pm = ProjectManager(FakeRedis(), QdrantStorage())  # type: ignore[arg-type]
    first = await pm.get_storage_for("old")
    assert client.indexes == 0 and client.created == 0
    assert await pm.get_storage_for("old") is first


async def test_routing_existing_collection_gets_indexes_once_when_the_gate_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.config import settings

    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", True)
    client = FakeClient(exists=True)
    _patch_client(monkeypatch, client)
    pm = ProjectManager(FakeRedis(), QdrantStorage())  # type: ignore[arg-type]
    first = await pm.get_storage_for("old")
    assert client.indexes == len(MEMORY_PAYLOAD_SCHEMA) and client.created == 0
    assert await pm.get_storage_for("old") is first
    assert client.indexes == len(MEMORY_PAYLOAD_SCHEMA)  # cached: no second pass


async def test_set_project_is_a_write_and_creates(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(exists=False)
    _patch_client(monkeypatch, client)
    redis = FakeRedis()
    pm = ProjectManager(redis, QdrantStorage())  # type: ignore[arg-type]
    slug, _ = await pm.set_project("u", "My Proj")
    assert slug == "my_proj" and redis.pointer == "my_proj"
    assert client.created == 1 and client.indexes == len(MEMORY_PAYLOAD_SCHEMA)


# -- dispatch: Postgres-only tools skip Qdrant routing -----------------------

class Boom:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"Qdrant routing touched: {name}")


async def test_postgres_only_tools_do_not_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # SkillService builds an embedder when it is constructed; keep the test hermetic
    # (no OpenAI client, no key needed, whatever openai version is installed).
    monkeypatch.setattr("src.core.skill.get_embedder", lambda: object())
    srv = SynatyxMCPServer.__new__(SynatyxMCPServer)
    srv._project_manager = Boom()  # type: ignore[assignment]
    srv._default_qdrant = Boom()  # type: ignore[assignment]

    async def no_services(*a: Any, **kw: Any) -> Any:
        raise AssertionError("_get_services called")

    srv._get_services = no_services  # type: ignore[method-assign]

    class PG:
        async def task_list(self, **kw: Any) -> list[Any]:
            return []

        async def skill_list(self, *a: Any, **kw: Any) -> list[Any]:
            return []

        async def skill_get_by_name(self, *a: Any, **kw: Any) -> None:
            return None

    srv._postgres = PG()  # type: ignore[assignment]
    out = await srv._dispatch("context_task_list", {"user_id": "u", "project": "Some Proj"})
    assert out["count"] == 0
    out = await srv._dispatch("context_skill_list", {"user_id": "u", "project": "Some Proj"})
    assert out["count"] == 0
    out = await srv._dispatch("context_skill_get", {"user_id": "u", "name": "x", "project": "p"})
    assert "not found" in out["error"]
