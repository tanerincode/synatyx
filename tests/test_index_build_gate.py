"""QDRANT_BUILD_INDEXES_ON_EXISTING: no request-path trigger builds a payload index on
a collection that already existed (default), and only a collection whose
create_collection call succeeded in this process gets the full schema."""
from __future__ import annotations

import logging
import types
from typing import Any

import pytest
from qdrant_client.http.exceptions import UnexpectedResponse

from src.config import QdrantSettings, settings
from src.core.project import ProjectManager
from src.storage.qdrant import (
    MEMORY_PAYLOAD_SCHEMA,
    QdrantStorage,
    log_index_build_mode,
    schema_type,
)

NO_COLLECTION = (
    b'{"status":{"error":"Not found: Collection `ctx_x` doesn\'t exist!"},"time":0.0}'
)
FULL = len(MEMORY_PAYLOAD_SCHEMA)


class FakeClient:
    """A Qdrant with one collection whose existence and schema the test controls."""

    def __init__(self, exists: bool, schema: dict[str, str] | None = None) -> None:
        self.exists = exists
        self.schema = dict(schema or {})
        self.created = 0
        self.lose_race = False  # create_collection answers 409: someone else created it
        self.indexed: list[tuple[str, bool | None]] = []
        self.upserts = 0

    async def collection_exists(self, name: str) -> bool:
        return self.exists

    async def create_collection(self, **_: Any) -> None:
        if self.lose_race:
            self.exists = True
            raise UnexpectedResponse(409, "Conflict", b"already exists", {})  # type: ignore[arg-type]
        self.created += 1
        self.exists = True

    async def get_collection(self, name: str) -> Any:
        return types.SimpleNamespace(
            points_count=0,
            payload_schema={
                f: types.SimpleNamespace(data_type=types.SimpleNamespace(value=t))
                for f, t in self.schema.items()
            },
        )

    async def create_payload_index(
        self, collection_name: str, field_name: str, field_schema: Any, wait: bool | None = None
    ) -> None:
        self.indexed.append((field_name, wait))
        self.schema[field_name] = schema_type(field_schema)

    async def close(self) -> None:
        return None

    async def upsert(self, **_: Any) -> None:
        self.upserts += 1
        if not self.exists:
            raise UnexpectedResponse(404, "Not Found", NO_COLLECTION, {})  # type: ignore[arg-type]


def _storage(client: FakeClient, name: str = "ctx_x") -> QdrantStorage:
    s = QdrantStorage(collection_name=name)
    s._client = client  # type: ignore[assignment]
    return s


@pytest.fixture(params=[False, True], ids=["gate-off", "gate-on"])
def gate(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", request.param)
    return bool(request.param)


# ── the setting ──────────────────────────────────────────────────────────────

def test_the_gate_is_off_by_default_and_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("QDRANT_BUILD_INDEXES_ON_EXISTING", raising=False)
    assert QdrantSettings(_env_file=None).build_indexes_on_existing is False  # type: ignore[call-arg]
    monkeypatch.setenv("QDRANT_BUILD_INDEXES_ON_EXISTING", "true")
    assert QdrantSettings(_env_file=None).build_indexes_on_existing is True  # type: ignore[call-arg]


@pytest.mark.parametrize("on", [False, True])
def test_the_active_mode_is_logged_once_at_startup(
    on: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", on)
    with caplog.at_level(logging.INFO, logger="src.storage.qdrant"):
        log_index_build_mode()
    msgs = [r.getMessage() for r in caplog.records if "EXISTING collections" in r.getMessage()]
    assert len(msgs) == 1
    assert (": ON (" in msgs[0]) == on and (": OFF (" in msgs[0]) == (not on)


# ── trigger 1: init_collection (the startup default collection, set_project) ──

async def test_init_collection_on_an_existing_collection(gate: bool) -> None:
    client = FakeClient(exists=True, schema={"user_id": "keyword"})  # an old, partial set
    await _storage(client).init_collection()
    assert client.created == 0
    if gate:
        assert {f for f, _ in client.indexed} == set(MEMORY_PAYLOAD_SCHEMA) - {"user_id"}
        assert all(w is False for _, w in client.indexed)  # never waits on a request
    else:
        assert client.indexed == [] and client.schema == {"user_id": "keyword"}


async def test_init_collection_on_a_brand_new_collection_gets_the_full_schema(gate: bool) -> None:
    client = FakeClient(exists=False)
    await _storage(client).init_collection()
    assert client.created == 1
    assert {f for f, _ in client.indexed} == set(MEMORY_PAYLOAD_SCHEMA)  # in either mode
    assert all(w is False for _, w in client.indexed)


async def test_losing_a_creation_race_counts_as_existing(gate: bool) -> None:
    client = FakeClient(exists=False)
    client.lose_race = True  # another process created it between the check and our create
    await _storage(client).init_collection()
    assert client.created == 0
    assert bool(client.indexed) is gate  # the winner builds the indexes; we only do on opt-in


async def test_init_collection_on_an_existing_empty_collection_is_untouched_when_off(
    gate: bool,
) -> None:
    client = FakeClient(exists=True)  # no indexes at all
    await _storage(client).init_collection()
    assert bool(client.indexed) is gate


async def test_a_creation_failure_still_propagates(gate: bool) -> None:
    client = FakeClient(exists=False)

    async def boom(**_: Any) -> None:
        raise UnexpectedResponse(500, "Server Error", b"disk full", {})  # type: ignore[arg-type]

    client.create_collection = boom  # type: ignore[method-assign]
    with pytest.raises(UnexpectedResponse):
        await _storage(client).init_collection()
    assert client.indexed == []


# ── trigger 2: ProjectManager._storage_for_slug ──────────────────────────────

class _Redis:
    pass


def _manager(monkeypatch: pytest.MonkeyPatch, client: FakeClient) -> ProjectManager:
    monkeypatch.setattr("src.storage.qdrant.AsyncQdrantClient", lambda **_: client)
    return ProjectManager(_Redis(), QdrantStorage())  # type: ignore[arg-type]


async def test_routing_an_existing_collection(gate: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(exists=True, schema={"user_id": "keyword", "project": "keyword"})
    pm = _manager(monkeypatch, client)
    await pm.get_storage_for("old")
    await pm.get_l4_storage()
    await pm.get_index_storage("old")
    assert client.created == 0
    if gate:
        assert client.indexed  # today's behaviour, wait=false
        assert all(w is False for _, w in client.indexed)
    else:
        assert client.indexed == []
        assert client.schema == {"user_id": "keyword", "project": "keyword"}


async def test_routing_never_creates_or_indexes_a_missing_collection(
    gate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(exists=False)
    pm = _manager(monkeypatch, client)
    await pm.get_storage_for("ghost")
    assert client.created == 0 and client.indexed == []


async def test_set_project_on_a_new_project_creates_with_the_full_schema(
    gate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(exists=False)
    redis = types.SimpleNamespace()

    async def project_set(user: str, slug: str) -> None:
        return None

    redis.project_set = project_set
    monkeypatch.setattr("src.storage.qdrant.AsyncQdrantClient", lambda **_: client)
    pm = ProjectManager(redis, QdrantStorage())  # type: ignore[arg-type]
    await pm.set_project("u", "brand new")
    assert client.created == 1 and {f for f, _ in client.indexed} == set(MEMORY_PAYLOAD_SCHEMA)


async def test_set_project_on_an_existing_project_builds_nothing_when_off(
    gate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(exists=True, schema={"user_id": "keyword"})
    redis = types.SimpleNamespace()

    async def project_set(user: str, slug: str) -> None:
        return None

    redis.project_set = project_set
    monkeypatch.setattr("src.storage.qdrant.AsyncQdrantClient", lambda **_: client)
    pm = ProjectManager(redis, QdrantStorage())  # type: ignore[arg-type]
    await pm.set_project("u", "old")
    assert client.created == 0
    assert bool(client.indexed) is gate


# ── trigger 3: the write path that recreates a deleted collection ────────────

async def test_a_write_to_a_deleted_collection_recreates_it_with_the_full_schema(
    gate: bool,
) -> None:
    client = FakeClient(exists=False)  # deleted under a running server
    store = _storage(client)
    await store._write(lambda: client.upsert())
    assert client.created == 1 and client.upserts == 2  # 404, recreate, retry
    assert {f for f, _ in client.indexed} == set(MEMORY_PAYLOAD_SCHEMA)  # a NEW collection


async def test_a_write_that_loses_the_recreate_race_builds_no_indexes_when_off(
    gate: bool,
) -> None:
    client = FakeClient(exists=False)
    client.lose_race = True
    store = _storage(client)
    await store._write(lambda: client.upsert())
    assert client.created == 0 and client.upserts == 2
    assert bool(client.indexed) is gate


async def test_a_write_to_an_existing_collection_never_builds_indexes(gate: bool) -> None:
    client = FakeClient(exists=True)
    await _storage(client)._write(lambda: client.upsert())
    assert client.indexed == [] and client.created == 0


# ── the startup default collection ───────────────────────────────────────────

async def test_startup_default_collection_existing_is_left_alone_when_off(gate: bool) -> None:
    client = FakeClient(exists=True, schema={"user_id": "keyword"})
    default = _storage(client, settings.qdrant.collection_name)  # what the lifespan builds
    await default.init_collection()
    assert bool(client.indexed) is gate


# ── the index watcher (main._index_watch_loop, every INDEX_WATCH interval) ───

class _Stop(Exception):
    pass


async def _watcher_pass(
    monkeypatch: pytest.MonkeyPatch, client: FakeClient, slug: str = "proj"
) -> None:
    """Run exactly one pass of the watcher loop against `client`."""
    import main

    monkeypatch.setattr("src.storage.qdrant.AsyncQdrantClient", lambda **_: client)
    monkeypatch.setattr(
        "src.core.index.discover_projects", lambda root: [(slug, "/tmp/does-not-matter")]
    )

    class _Svc:
        def __init__(self, storage: Any, slug: str) -> None:
            pass

        async def index(self, *_: Any, **__: Any) -> Any:
            return types.SimpleNamespace(
                files_indexed=0, files_unchanged=0, chunks_deleted=0
            )

    monkeypatch.setattr("src.core.index.IndexService", _Svc)

    async def stop(_: float) -> None:
        raise _Stop

    monkeypatch.setattr(main.asyncio, "sleep", stop)
    cfg = types.SimpleNamespace(
        default_user_id="u",
        qdrant=types.SimpleNamespace(host="localhost", port=6333),
        index=types.SimpleNamespace(
            roots=["/r"], watch_user_id="u", max_files_per_project=10, run_interval_hours=1
        ),
    )
    with pytest.raises(_Stop):
        await main._index_watch_loop(cfg)


async def test_the_watcher_pass_on_an_existing_index_collection_builds_nothing_when_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", False)
    client = FakeClient(exists=True, schema={"user_id": "keyword", "path": "keyword"})
    await _watcher_pass(monkeypatch, client)
    assert client.created == 0 and client.indexed == []
    assert client.schema == {"user_id": "keyword", "path": "keyword"}


async def test_the_watcher_pass_on_an_existing_index_collection_ensures_the_schema_when_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.core.index import INDEX_PAYLOAD_SCHEMA

    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", True)
    client = FakeClient(exists=True, schema={"user_id": "keyword"})
    await _watcher_pass(monkeypatch, client)
    assert {f for f, _ in client.indexed} == set(INDEX_PAYLOAD_SCHEMA) - {"user_id"}
    assert all(w is False for _, w in client.indexed)


@pytest.mark.parametrize("on", [False, True])
async def test_the_watcher_pass_creates_a_new_index_collection_with_its_own_schema(
    on: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.core.index import INDEX_PAYLOAD_SCHEMA

    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", on)
    client = FakeClient(exists=False)
    await _watcher_pass(monkeypatch, client)
    assert client.created == 1
    assert {f for f, _ in client.indexed} == set(INDEX_PAYLOAD_SCHEMA)  # not the memory schema
