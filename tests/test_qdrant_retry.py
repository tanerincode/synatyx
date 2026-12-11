"""One retry for transient connection errors on reads and by-id upserts; never
for timeouts, 4xx/5xx other than 408, or any delete / payload mutation."""
from __future__ import annotations

import logging
import types
from collections.abc import Awaitable, Callable
from typing import Any

import httpcore
import httpx
import pytest
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from src.storage import qdrant as qmod
from src.storage.qdrant import QdrantStorage, is_transient_error, transient_error_name

ITEM = "00000000-0000-0000-0000-000000000001"
GONE = "Server disconnected without sending a response."


def wrap(inner: Exception) -> ResponseHandlingException:
    """What qdrant_client raises: the httpx error wrapped, raised inside its except block."""
    try:
        try:
            raise inner
        except Exception as e:
            raise ResponseHandlingException(e)  # noqa: B904 - this is exactly how it is raised
    except ResponseHandlingException as w:
        return w


def disconnect() -> Exception:
    return wrap(httpx.RemoteProtocolError(GONE))


def status(code: int) -> UnexpectedResponse:
    return UnexpectedResponse(code, "x", b"", {})  # type: ignore[arg-type]


def missing_collection() -> UnexpectedResponse:
    return UnexpectedResponse(404, "Not Found", b"Collection `x` doesn't exist!", {})  # type: ignore[arg-type]


class FakeClient:
    """Each client method pops the next scripted outcome (an exception to raise or a value)."""

    def __init__(self) -> None:
        self.script: dict[str, list[Any]] = {}
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        async def call(*_a: Any, **_k: Any) -> Any:
            self.calls.append(name)
            queue = self.script.get(name) or [self.default(name)]
            out = queue.pop(0) if len(queue) > 1 or name in self.script else queue[0]
            if isinstance(out, BaseException):
                raise out
            return out

        return call

    @staticmethod
    def default(name: str) -> Any:
        return {
            "scroll": ([], None),
            "count": types.SimpleNamespace(count=0),
            "get_collection": types.SimpleNamespace(points_count=3, payload_schema={}),
            "get_collections": types.SimpleNamespace(
                collections=[types.SimpleNamespace(name="ctx_a")]
            ),
            "collection_exists": True,
            "facet": types.SimpleNamespace(hits=[]),
            "query_points": types.SimpleNamespace(points=[]),
            "retrieve": [],
        }.get(name)


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> tuple[QdrantStorage, FakeClient, list[float]]:
    pauses: list[float] = []

    async def fake_sleep(s: float) -> None:
        pauses.append(s)

    monkeypatch.setattr(qmod.asyncio, "sleep", fake_sleep)
    client = FakeClient()
    storage = QdrantStorage(collection_name="ctx_x")
    storage._client = client  # type: ignore[assignment]
    return storage, client, pauses


# ── reads ───────────────────────────────────────────────────────────────────

async def test_a_read_that_loses_its_connection_succeeds_on_the_one_retry_and_logs(
    setup: tuple[QdrantStorage, FakeClient, list[float]], caplog: pytest.LogCaptureFixture
) -> None:
    storage, client, pauses = setup
    client.script["count"] = [disconnect(), types.SimpleNamespace(count=7)]
    with caplog.at_level(logging.INFO, logger="src.storage.qdrant"):
        assert await storage._count(None) == 7
    assert client.calls == ["count", "count"]
    assert len(pauses) == 1 and 0.05 <= pauses[0] <= 0.2
    lines = [(r.levelno, r.getMessage()) for r in caplog.records]
    warn = "qdrant transient retry: collection=ctx_x op=count error=RemoteProtocolError"
    assert (logging.WARNING, warn) in lines
    assert (logging.INFO, "qdrant transient retry succeeded: collection=ctx_x op=count") in lines


async def test_two_failures_in_a_row_fail_after_exactly_one_retry(
    setup: tuple[QdrantStorage, FakeClient, list[float]], caplog: pytest.LogCaptureFixture
) -> None:
    storage, client, _ = setup
    client.script["count"] = [disconnect(), disconnect(), types.SimpleNamespace(count=1)]
    with caplog.at_level(logging.INFO, logger="src.storage.qdrant"), pytest.raises(
        ResponseHandlingException
    ):
        await storage._count(None)
    assert client.calls == ["count", "count"]  # never a third
    failed = [
        r for r in caplog.records if r.getMessage().startswith("qdrant transient retry failed")
    ]
    assert len(failed) == 1 and failed[0].levelno == logging.WARNING


@pytest.mark.parametrize(
    "error",
    [
        wrap(httpx.ReadTimeout("slow")),
        wrap(httpx.WriteTimeout("slow")),
        wrap(httpx.ConnectTimeout("slow")),
        wrap(httpx.PoolTimeout("busy")),
        httpx.ReadTimeout("bare"),
        status(500), status(502), status(503), status(400), status(404), status(429),
        ValueError("nope"),
    ],
)
async def test_non_transient_errors_are_never_retried_on_a_read(
    setup: tuple[QdrantStorage, FakeClient, list[float]], error: Exception
) -> None:
    storage, client, pauses = setup
    client.script["count"] = [error, types.SimpleNamespace(count=1)]
    with pytest.raises(type(error)):
        await storage._count(None)
    assert client.calls == ["count"] and pauses == []


async def test_a_timeout_hiding_next_to_a_disconnect_still_wins() -> None:
    err = wrap(httpx.RemoteProtocolError(GONE))
    err.__context__ = httpx.ReadTimeout("x")  # a ReadTimeout anywhere in the chain vetoes
    assert not is_transient_error(err)


@pytest.mark.parametrize("error", [status(408), wrap(httpx.ConnectError("refused")), disconnect()])
async def test_408_connect_error_and_disconnect_are_retried(
    setup: tuple[QdrantStorage, FakeClient, list[float]], error: Exception
) -> None:
    storage, client, _ = setup
    client.script["count"] = [error, types.SimpleNamespace(count=2)]
    assert await storage._count(None) == 2
    assert client.calls == ["count", "count"]


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s._count(None),
        lambda s: s.points_count(),
        lambda s: s.facet_counts("user_id"),
        lambda s: s.retrieve_points([ITEM]),
        lambda s: s.scroll_by_conditions([]),
        lambda s: s.collection_exists(),
        lambda s: s.get_all_collections(),
    ],
)
async def test_every_read_path_retries_including_the_ones_that_bypassed_read(
    setup: tuple[QdrantStorage, FakeClient, list[float]], call: Callable[[QdrantStorage], Any]
) -> None:
    storage, client, _ = setup
    for method in ("count", "get_collection", "facet", "retrieve", "scroll",
                   "collection_exists", "get_collections"):
        client.script[method] = [disconnect(), client.default(method)]
    await call(storage)
    assert len(client.calls) == 2 and client.calls[0] == client.calls[1]


# ── writes ──────────────────────────────────────────────────────────────────

async def test_by_id_upserts_are_retried_once(
    setup: tuple[QdrantStorage, FakeClient, list[float]],
) -> None:
    from qdrant_client.models import PointStruct

    storage, client, _ = setup
    client.script["upsert"] = [disconnect(), None]
    await storage.upsert_points([PointStruct(id=ITEM, vector=[0.1], payload={})])
    assert client.calls == ["upsert", "upsert"]

    client.calls.clear()
    client.script["upsert"] = [disconnect(), None]
    await storage.skill_upsert(ITEM, "n", "n", [0.1], "u")
    assert client.calls == ["upsert", "upsert"]

    from src.models.context import ContextItem
    from src.models.memory_layer import MemoryLayer

    client.calls.clear()
    client.script["upsert"] = [disconnect(), None]
    await storage.upsert(ContextItem(
            id=ITEM, user_id="u", content="c", memory_layer=MemoryLayer.L3, embedding=[0.1]
        ))
    assert client.calls == ["upsert", "upsert"]


async def test_an_upsert_is_not_retried_after_a_timeout_or_a_500(
    setup: tuple[QdrantStorage, FakeClient, list[float]],
) -> None:
    from qdrant_client.models import PointStruct

    storage, client, _ = setup
    for err in (wrap(httpx.ReadTimeout("x")), wrap(httpx.WriteTimeout("x")), status(500)):
        client.calls.clear()
        client.script["upsert"] = [err, None]
        with pytest.raises(type(err)):
            await storage.upsert_points([PointStruct(id=ITEM, vector=[0.1], payload={})])
        assert client.calls == ["upsert"]


async def test_an_upsert_into_a_deleted_collection_still_recreates_it(
    setup: tuple[QdrantStorage, FakeClient, list[float]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qdrant_client.models import PointStruct

    storage, client, _ = setup
    recreated: list[bool] = []

    async def init() -> None:
        recreated.append(True)

    monkeypatch.setattr(storage, "init_collection", init)
    client.script["upsert"] = [missing_collection(), None]
    await storage.upsert_points([PointStruct(id=ITEM, vector=[0.1], payload={})])
    assert recreated == [True] and client.calls == ["upsert", "upsert"]


MUTATORS: list[tuple[str, str, Callable[[QdrantStorage], Awaitable[Any]]]] = [
    ("set_payload", "set_payload", lambda s: s.set_payload({"a": 1}, [ITEM])),
    ("delete_by_conditions", "delete", lambda s: s.delete_by_conditions([])),
    ("delete", "delete", lambda s: s.delete(ITEM)),
    ("delete_by_user", "delete", lambda s: s.delete_by_user("u")),
    ("hard_delete", "delete", lambda s: s.hard_delete(ITEM)),
    ("deprecate", "set_payload", lambda s: s.deprecate(ITEM, "why")),
    ("set_pinned", "set_payload", lambda s: s.set_pinned(ITEM, True)),
    ("undeprecate", "set_payload", lambda s: s.undeprecate(ITEM)),
]


@pytest.mark.parametrize(("name", "method", "call"), MUTATORS, ids=[m[0] for m in MUTATORS])
async def test_a_mutator_is_never_retried_even_on_a_disconnect(
    setup: tuple[QdrantStorage, FakeClient, list[float]],
    name: str, method: str, call: Callable[[QdrantStorage], Awaitable[Any]],
) -> None:
    storage, client, pauses = setup
    for err in (disconnect(), status(408), wrap(httpx.ConnectError("x"))):
        client.calls.clear()
        client.script[method] = [err, None]
        with pytest.raises(type(err)):
            await call(storage)
        assert client.calls == [method], name
    assert pauses == []


@pytest.mark.parametrize(("name", "method", "call"), MUTATORS, ids=[m[0] for m in MUTATORS])
async def test_a_mutator_on_a_missing_collection_is_still_a_no_op(
    setup: tuple[QdrantStorage, FakeClient, list[float]],
    name: str, method: str, call: Callable[[QdrantStorage], Awaitable[Any]],
) -> None:
    storage, client, _ = setup
    client.script[method] = [missing_collection()] * 3
    assert await call(storage) is None
    assert client.calls[0] == method


async def test_index_creation_and_touch_are_never_retried(
    setup: tuple[QdrantStorage, FakeClient, list[float]],
) -> None:
    storage, client, _ = setup
    client.script["create_payload_index"] = [disconnect(), None]
    failures = await storage.ensure_payload_indexes({"user_id": "keyword"})
    assert len(failures) == 1 and client.calls.count("create_payload_index") == 1
    client.calls.clear()
    client.script["set_payload"] = [disconnect(), None]
    await storage.touch([ITEM])  # swallows its own errors, but must not retry
    assert client.calls == ["set_payload"]


# ── detection ───────────────────────────────────────────────────────────────

def test_the_error_is_found_anywhere_in_a_wrapped_chain() -> None:
    assert transient_error_name(disconnect()) == "RemoteProtocolError"
    # only via .source (ResponseHandlingException built but not raised from an except block)
    assert is_transient_error(ResponseHandlingException(httpx.RemoteProtocolError(GONE)))
    # via __cause__ two levels down, and the httpcore original
    inner = httpcore.RemoteProtocolError(GONE)
    mid = httpx.RemoteProtocolError(GONE)
    mid.__cause__ = inner
    outer = RuntimeError("outer")
    outer.__cause__ = ResponseHandlingException(mid)
    assert is_transient_error(outer)
    assert is_transient_error(httpcore.ConnectError("no route"))
    assert transient_error_name(status(408)) == "HTTP408"
    assert transient_error_name(wrap(status(408))) == "HTTP408"
    assert not is_transient_error(RuntimeError("plain"))
    assert not is_transient_error(wrap(httpx.ReadError("reset")))  # not a listed cause


def test_idle_connections_expire_before_the_far_end_drops_them() -> None:
    remote = QdrantStorage(host="qdrant")._client._client._rest_args["limits"]
    assert remote.keepalive_expiry == 4.0 and remote.max_keepalive_connections == 20
    local = QdrantStorage(host="localhost")._client._client._rest_args["limits"]
    assert local.max_keepalive_connections == 0  # qdrant_client's own localhost default, untouched
