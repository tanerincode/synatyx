"""Idle keep-alive connections that the far end closed: reproduced with a real
Qdrant behind a TCP proxy that drops idle connections (what a load balancer or
the server's keep-alive timeout does), then read through QdrantStorage.

Opt-in like test_qdrant_facet.py: runs only when SYNATYX_IT_QDRANT_URL points at
a disposable Qdrant (e.g. a throwaway qdrant/qdrant:v1.17.1).
"""
from __future__ import annotations

import asyncio
import os
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import suppress
from urllib.parse import urlparse

import httpx
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, VectorParams

from src.storage.qdrant import QdrantStorage

URL_ENV = "SYNATYX_IT_QDRANT_URL"
IDLE_CLOSE_S = 0.5


class IdleDroppingProxy:
    """Forwards TCP to Qdrant. A connection that sat idle for IDLE_CLOSE_S is
    already dead as far as the proxy is concerned: when the next request arrives
    on it, the proxy closes it WITHOUT forwarding or answering. That is the race
    behind "Server disconnected without sending a response": the client reuses a
    keep-alive connection at the moment the far end drops it (a plain idle FIN
    would be noticed by httpx before reuse, so it is not what is simulated)."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            ur, uw = await asyncio.open_connection(*self._target)
        except OSError:
            w.close()
            return
        loop = asyncio.get_running_loop()
        last = {"t": loop.time()}

        async def upstream() -> None:  # client -> qdrant
            with suppress(Exception):
                while data := await r.read(65536):
                    if loop.time() - last["t"] > IDLE_CLOSE_S:
                        return  # dead connection: swallow the request, answer nothing
                    last["t"] = loop.time()
                    uw.write(data)
                    await uw.drain()

        async def downstream() -> None:  # qdrant -> client
            with suppress(Exception):
                while data := await ur.read(65536):
                    last["t"] = loop.time()
                    w.write(data)
                    await w.drain()

        done, pending = await asyncio.wait(
            {asyncio.ensure_future(upstream()), asyncio.ensure_future(downstream())},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
        for stream in (w, uw):
            with suppress(Exception):
                stream.close()


@pytest.fixture
async def env() -> AsyncIterator[tuple[str, int, str]]:
    raw = os.environ.get(URL_ENV)
    if not raw:
        pytest.skip(f"{URL_ENV} not set (these tests create and delete collections)")
    url = urlparse(raw)
    host, port = url.hostname or "localhost", url.port or 6333
    admin = AsyncQdrantClient(host=host, port=port)
    try:
        await admin.get_collections()
    except Exception as exc:
        await admin.close()
        pytest.skip(f"Qdrant not reachable via {URL_ENV} ({exc.__class__.__name__})")
    name = "ctx_w2retry_it"
    if await admin.collection_exists(name):
        await admin.delete_collection(name)
    await admin.create_collection(
        name, vectors_config=VectorParams(size=4, distance=Distance.COSINE)
    )
    yield host, port, name
    await admin.delete_collection(name)
    await admin.close()


def _storage(port: int, name: str) -> QdrantStorage:
    # "localhost." (not "localhost"): qdrant_client disables keep-alive for the latter
    s = QdrantStorage(host="localhost.", port=port, collection_name=name)
    s._client = AsyncQdrantClient(
        host="localhost.", port=port, timeout=30,
        limits=httpx.Limits(max_keepalive_connections=100, keepalive_expiry=60.0),
    )
    return s


async def _burst(s: QdrantStorage, n: int, wrapped: bool) -> Counter[str]:
    async def one() -> str:
        try:
            if wrapped:
                await s._count(None)
            else:
                await s._client.count(collection_name=s.collection_name, exact=True)
            return "ok"
        except Exception as exc:
            inner = getattr(exc, "source", None) or exc
            if hasattr(exc, "status_code"):
                return f"HTTP{exc.status_code}"
            return type(inner).__name__

    return Counter(await asyncio.gather(*(one() for _ in range(n))))


async def test_idle_connections_dropped_by_the_far_end_fail_raw_and_succeed_with_the_retry(
    env: tuple[str, int, str],
) -> None:
    host, port, name = env
    proxy = IdleDroppingProxy(host, port)
    await proxy.start()
    try:
        results: dict[str, Counter[str]] = {}
        for label, wrapped in (("raw", False), ("retry", True)):
            s = _storage(proxy.port, name)
            # fills the pool with live connections
            assert (await _burst(s, 40, wrapped))["ok"] == 40
            await asyncio.sleep(IDLE_CLOSE_S * 3)  # the proxy drops them all
            results[label] = await _burst(s, 40, wrapped)
            await s._client.close()
        print("raw:", dict(results["raw"]), "| retry:", dict(results["retry"]))
        raw_failed = 40 - results["raw"]["ok"]
        retry_failed = 40 - results["retry"]["ok"]
        assert raw_failed >= 10, "the stale-connection failure did not reproduce"
        assert set(results["raw"]) - {"ok"} <= {"RemoteProtocolError"}
        # ONE retry cannot save a request whose retry lands on a second dead
        # connection of an all-stale pool, so this is "far fewer", not "none".
        assert retry_failed < raw_failed / 2
    finally:
        await proxy.stop()


async def test_expiring_idle_connections_early_avoids_the_failure_altogether(
    env: tuple[str, int, str],
) -> None:
    host, port, name = env
    proxy = IdleDroppingProxy(host, port)
    await proxy.start()
    try:
        s = QdrantStorage(host="localhost.", port=proxy.port, collection_name=name)
        s._client = AsyncQdrantClient(
            host="localhost.", port=proxy.port, timeout=30,
            limits=httpx.Limits(max_keepalive_connections=100, keepalive_expiry=IDLE_CLOSE_S / 2),
        )
        assert (await _burst(s, 40, False))["ok"] == 40
        await asyncio.sleep(IDLE_CLOSE_S * 3)
        assert (await _burst(s, 40, False))["ok"] == 40  # raw calls: nothing stale was reused
        await s._client.close()
    finally:
        await proxy.stop()
