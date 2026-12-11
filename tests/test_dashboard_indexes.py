"""Code-index dashboard endpoints: counts and facets instead of content scrolls."""
from __future__ import annotations

import types
import uuid
from typing import Any

from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import FieldCondition, Filter
from starlette.applications import Starlette
from starlette.testclient import TestClient

from src.storage.qdrant import QdrantStorage
from src.transports.mcp.dashboard import DASHBOARD_ROUTES
from src.transports.mcp.dashboard.cache import TTLCache


def _matches(payload: dict[str, Any], f: Filter | None) -> bool:
    for c in (f.must or []) if f else []:
        assert isinstance(c, FieldCondition)
        if payload.get(c.key) != c.match.value:  # type: ignore[union-attr]
            return False
    return True


def _pid(n: int) -> str:
    return str(uuid.UUID(int=n))


class MemClient:
    """AsyncQdrantClient subset over dicts. Records every payload selector, so a
    test can prove that no request ever asks for `content` outside a retrieve."""

    def __init__(self, data: dict[str, list[dict[str, Any]]]) -> None:
        self.data = data
        self.no_facet: set[str] = set()
        self.no_order_by: set[str] = set()
        self.fail: set[str] = set()
        self.calls: list[tuple[str, str]] = []
        self.scrolls: list[dict[str, Any]] = []
        self.retrieves: list[dict[str, Any]] = []

    def _rows(self, name: str) -> list[tuple[str, dict[str, Any]]]:
        return [(_pid(i + 1), p) for i, p in enumerate(self.data[name])]

    async def get_collections(self) -> Any:
        return types.SimpleNamespace(
            collections=[types.SimpleNamespace(name=n) for n in self.data]
        )

    async def get_collection(self, name: str) -> Any:
        self.calls.append(("get_collection", name))
        if name in self.fail:
            raise ConnectionError("Server disconnected without sending a response")
        return types.SimpleNamespace(points_count=len(self.data[name]))

    async def count(self, collection_name: str, count_filter: Filter | None = None,
                    exact: bool = True) -> Any:
        self.calls.append(("count", collection_name))
        n = sum(1 for _, p in self._rows(collection_name) if _matches(p, count_filter))
        return types.SimpleNamespace(count=n)

    async def facet(self, collection_name: str, key: str, facet_filter: Filter | None = None,
                    limit: int = 10, exact: bool = False) -> Any:
        self.calls.append(("facet", collection_name))
        if collection_name in self.no_facet:
            raise UnexpectedResponse(  # type: ignore[arg-type]
                400, "Bad Request", b"Index required", {}
            )
        counts: dict[str, int] = {}
        for _, p in self._rows(collection_name):
            if _matches(p, facet_filter) and p.get(key) is not None:
                counts[p[key]] = counts.get(p[key], 0) + 1
        hits = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
        return types.SimpleNamespace(
            hits=[types.SimpleNamespace(value=v, count=c) for v, c in hits]
        )

    async def scroll(self, collection_name: str, scroll_filter: Filter | None = None,
                     limit: int = 10, offset: Any = None, with_payload: Any = True,
                     order_by: Any = None, **_: Any) -> Any:
        self.calls.append(("scroll", collection_name))
        self.scrolls.append({"collection": collection_name, "with_payload": with_payload,
                             "order_by": order_by, "limit": limit})
        rows = [(i, p) for i, p in self._rows(collection_name) if _matches(p, scroll_filter)]
        if order_by is not None:
            if collection_name in self.no_order_by:
                raise UnexpectedResponse(  # type: ignore[arg-type]
                    400, "Bad Request", b"No index for indexed_at", {}
                )
            rows.sort(key=lambda r: r[1].get(order_by.key) or "", reverse=True)
        start = offset or 0
        page = rows[start : start + limit]
        nxt = start + limit if start + limit < len(rows) else None

        def pick(p: dict[str, Any]) -> dict[str, Any]:
            if with_payload is True:
                return dict(p)
            return {k: v for k, v in p.items() if k in with_payload}

        return [types.SimpleNamespace(id=i, payload=pick(p)) for i, p in page], nxt

    async def retrieve(self, collection_name: str, ids: list[str], with_payload: Any = True,
                       with_vectors: bool = False) -> Any:
        self.calls.append(("retrieve", collection_name))
        self.retrieves.append({"collection": collection_name, "ids": list(ids),
                               "with_payload": with_payload})
        rows = dict(self._rows(collection_name))
        return [
            types.SimpleNamespace(
                id=i,
                payload={k: v for k, v in rows[i].items()
                         if with_payload is True or k in with_payload},
            )
            for i in ids if i in rows
        ]


def _chunk(path: str, idx: int, total: int, lang: str = "python", user: str = "u1",
           symbol: str | None = None, ts: str = "2026-08-03T10:00:00+00:00") -> dict[str, Any]:
    return {
        "user_id": user, "path": path, "chunk_index": idx, "chunk_total": total,
        "language": lang, "symbol": symbol, "kind": "function", "line_start": idx * 10,
        "line_end": idx * 10 + 9, "content": f"SECRET BODY of {path}#{idx}", "indexed_at": ts,
    }


def _app(data: dict[str, list[dict[str, Any]]]) -> tuple[TestClient, MemClient, Starlette]:
    mem = MemClient(data)
    base = QdrantStorage()
    base._client = mem  # type: ignore[assignment]
    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = base
    app.state.postgres = object()
    return TestClient(app), mem, app


def _fixture() -> dict[str, list[dict[str, Any]]]:
    return {
        "ctx_myapp__index": [
            _chunk("src/core/a.py", 0, 2, symbol="AThing"),
            _chunk("src/core/a.py", 1, 2, symbol="AThing.run"),
            _chunk("README.md", 0, 1, "markdown", symbol="Intro", ts="2026-08-03T11:00:00+00:00"),
            _chunk("src/b.py", 0, 3, user="u2", symbol="beta"),
            _chunk("src/b.py", 1, 3, user="u2", symbol="beta.x"),
            _chunk("src/b.py", 2, 3, user="u2", symbol="beta.y"),
        ],
        "ctx_empty__index": [],
        "ctx_empty2__index": [],
        "ctx_memory": [{"user_id": "u"}],   # a memory collection: not an index
    }


def _old_stats(points: list[dict[str, Any]]) -> dict[str, Any]:
    """The previous computation: scan everything, aggregate the first chunks."""
    first = [p for p in points if p["chunk_index"] == 0]
    by_lang: dict[str, int] = {}
    for p in first:
        by_lang[p["language"]] = by_lang.get(p["language"], 0) + 1
    return {
        "files": len(first),
        "chunks": sum(p["chunk_total"] for p in first),
        "by_language": dict(sorted(by_lang.items(), key=lambda kv: -kv[1])),
        "last_indexed_at": max(p["indexed_at"] for p in first),
        "users": sorted({p["user_id"] for p in first}),
    }


def _content_requested(selector: Any) -> bool:
    return selector is True or (isinstance(selector, list) and "content" in selector)


# ── /indexes ─────────────────────────────────────────────────────────────────

def test_indexes_match_the_old_computation_and_exclude_empties() -> None:
    data = _fixture()
    client, mem, _ = _app(data)
    body = client.get("/dashboard/api/indexes").json()

    assert body["empty_count"] == 2 and body["failed_collections"] == []
    assert body["count"] == 1
    ix = body["indexes"][0]
    assert ix["collection"] == "ctx_myapp__index" and ix["project"] == "myapp"
    want = _old_stats(data["ctx_myapp__index"])
    assert {k: ix[k] for k in want} == want
    assert not any(i["collection"].startswith("ctx_memory") for i in body["indexes"])


def test_indexes_never_request_content_and_empties_cost_one_call() -> None:
    client, mem, _ = _app(_fixture())
    client.get("/dashboard/api/indexes")
    assert not any(_content_requested(s["with_payload"]) for s in mem.scrolls)
    assert mem.retrieves == []
    for empty in ("ctx_empty__index", "ctx_empty2__index"):
        assert [c for c, n in mem.calls if n == empty] == ["get_collection"]
    # the last-indexed time is one ordered, one-record scroll with a field selector
    ordered = [s for s in mem.scrolls if s["order_by"] is not None]
    assert len(ordered) == 1 and ordered[0]["limit"] == 1
    assert ordered[0]["with_payload"] == ["indexed_at"]
    # and there was no scan of the whole collection
    assert len(mem.scrolls) == 1


def test_facet_failure_falls_back_to_a_selector_scroll_without_content() -> None:
    data = _fixture()
    client, mem, _ = _app(data)
    mem.no_facet = {"ctx_myapp__index"}
    ix = client.get("/dashboard/api/indexes").json()["indexes"][0]
    want = _old_stats(data["ctx_myapp__index"])
    assert {k: ix[k] for k in want} == want
    fallback = [s for s in mem.scrolls if s["order_by"] is None]
    assert fallback and all(
        sorted(s["with_payload"]) == ["chunk_index", "language", "user_id"] for s in fallback
    )


def test_order_by_failure_falls_back_to_the_newest_indexed_at_of_a_bounded_scroll() -> None:
    data = _fixture()
    client, mem, _ = _app(data)
    mem.no_order_by = {"ctx_myapp__index"}
    body = client.get("/dashboard/api/indexes").json()
    assert body["failed_collections"] == []
    ix = body["indexes"][0]
    assert ix["last_indexed_at"] == _old_stats(data["ctx_myapp__index"])["last_indexed_at"]
    assert ix["files"] == 3 and "approximate" not in ix
    # the fallback reads the field only, never content
    assert not any(_content_requested(s["with_payload"]) for s in mem.scrolls)


def test_order_by_failure_on_points_without_indexed_at_is_null_not_an_error() -> None:
    data = _fixture()
    for p in data["ctx_myapp__index"]:
        del p["indexed_at"]  # an index written before indexed_at existed
    client, mem, _ = _app(data)
    mem.no_order_by = {"ctx_myapp__index"}
    body = client.get("/dashboard/api/indexes").json()
    assert body["failed_collections"] == []
    assert body["indexes"][0]["last_indexed_at"] is None


def test_a_failed_collection_is_reported_and_cached_5s_not_60s() -> None:
    client, mem, app = _app(_fixture())
    now = [1000.0]
    app.state.dashboard_cache = TTLCache(lambda: now[0])
    mem.fail = {"ctx_myapp__index"}
    body = client.get("/dashboard/api/indexes").json()
    assert body["failed_collections"] == ["ctx_myapp__index"]
    assert body["indexes"] == [
        {"collection": "ctx_myapp__index", "project": "myapp", "error": True}
    ]
    assert body["count"] == 0 and body["empty_count"] == 2
    n = len(mem.calls)
    now[0] += 4.9
    client.get("/dashboard/api/indexes")
    assert len(mem.calls) == n
    now[0] += 0.2
    mem.fail = set()
    ok = client.get("/dashboard/api/indexes").json()
    assert ok["failed_collections"] == [] and ok["count"] == 1
    n = len(mem.calls)
    now[0] += 30
    client.get("/dashboard/api/indexes")
    assert len(mem.calls) == n  # complete: 60s


# ── /index_graph ─────────────────────────────────────────────────────────────

def test_index_graph_files_and_dirs_without_content() -> None:
    client, mem, _ = _app(_fixture())
    res = client.get("/dashboard/api/index_graph?collection=ctx_myapp__index")
    assert res.status_code == 200
    data = res.json()
    ids = {n["id"] for n in data["nodes"]}
    assert {"root", "f:src/core/a.py", "f:README.md", "f:src/b.py", "d:src", "d:src/core"} <= ids
    pairs = {(e["source"], e["target"]) for e in data["edges"]}
    assert {("f:src/core/a.py", "d:src/core"), ("d:src/core", "d:src"), ("d:src", "root"),
            ("f:README.md", "root")} <= pairs
    node = next(n for n in data["nodes"] if n["id"] == "f:src/core/a.py")
    assert node["chunks"] == 2 and node["language"] == "python"
    assert data["truncated"] is False
    assert mem.scrolls and all(
        s["with_payload"] == ["path", "language", "chunk_total", "indexed_at"] for s in mem.scrolls
    )
    assert not any(_content_requested(s["with_payload"]) for s in mem.scrolls)


def test_index_graph_node_cap_and_truncated() -> None:
    files = [_chunk(f"f{i:04d}.py", 0, 1) for i in range(450)]
    client, _, _ = _app({"ctx_big__index": files})
    data = client.get("/dashboard/api/index_graph?collection=ctx_big__index").json()
    file_nodes = [n for n in data["nodes"] if n["kind"] == "file"]
    assert len(file_nodes) == 400 and data["truncated"] is True
    assert file_nodes[0]["label"] == "f0000.py"  # path order kept


def test_index_graph_is_cached_per_point_count() -> None:
    data = _fixture()
    client, mem, _ = _app(data)
    url = "/dashboard/api/index_graph?collection=ctx_myapp__index"
    client.get(url)
    n = len(mem.scrolls)
    client.get(url)
    assert len(mem.scrolls) == n  # same point count: cached
    data["ctx_myapp__index"].append(_chunk("new.py", 0, 1))  # a re-index changes the count
    again = client.get(url).json()
    assert len(mem.scrolls) > n
    assert "f:new.py" in {x["id"] for x in again["nodes"]}


# ── /index_chunks ────────────────────────────────────────────────────────────

def test_chunks_without_filters_are_ordered_and_total_exact() -> None:
    client, mem, _ = _app(_fixture())
    body = client.get("/dashboard/api/index_chunks?collection=ctx_myapp__index").json()
    assert body["total"] == 6
    assert [(c["path"], c["chunk_index"]) for c in body["chunks"]] == [
        ("README.md", 0), ("src/b.py", 0), ("src/b.py", 1), ("src/b.py", 2),
        ("src/core/a.py", 0), ("src/core/a.py", 1),
    ]
    assert body["chunks"][0]["preview"] == "SECRET BODY of README.md#0"


def test_q_matches_the_old_substring_semantics() -> None:
    client, _, _ = _app(_fixture())
    url = "/dashboard/api/index_chunks?collection=ctx_myapp__index"
    by_symbol = client.get(url + "&q=athing").json()  # case-insensitive, symbol
    assert by_symbol["total"] == 2 and all("AThing" in c["symbol"] for c in by_symbol["chunks"])
    by_path = client.get(url + "&q=SRC/B").json()      # path substring
    assert by_path["total"] == 3 and {c["path"] for c in by_path["chunks"]} == {"src/b.py"}
    assert client.get(url + "&q=nothing-like-this").json()["total"] == 0


def test_content_is_fetched_only_for_the_returned_ids() -> None:
    client, mem, _ = _app(_fixture())
    url = "/dashboard/api/index_chunks?collection=ctx_myapp__index"
    body = client.get(url + "&q=src&limit=2").json()
    assert body["total"] == 5 and body["count"] == 2
    assert not any(_content_requested(s["with_payload"]) for s in mem.scrolls)
    assert len(mem.retrieves) == 1
    r = mem.retrieves[0]
    assert r["with_payload"] == ["content"] and len(r["ids"]) == 2


def test_path_is_an_exact_match_ordered_by_chunk_index() -> None:
    data = _fixture()
    data["ctx_myapp__index"].append(_chunk("src/b.py.bak", 0, 1))  # must not match path=src/b.py
    client, mem, _ = _app(data)
    body = client.get(
        "/dashboard/api/index_chunks?collection=ctx_myapp__index&path=src/b.py"
    ).json()
    assert [(c["path"], c["chunk_index"]) for c in body["chunks"]] == [
        ("src/b.py", 0), ("src/b.py", 1), ("src/b.py", 2)
    ]
    assert body["total"] == 3
    assert not any(_content_requested(s["with_payload"]) for s in mem.scrolls)
    assert [r["with_payload"] for r in mem.retrieves] == [["content"]]
    # an unknown path is simply empty
    none = client.get("/dashboard/api/index_chunks?collection=ctx_myapp__index&path=nope.py").json()
    assert none["total"] == 0 and none["chunks"] == []


def test_the_catalogue_is_cached_per_point_count_and_q_never_rescrolls() -> None:
    data = _fixture()
    client, mem, _ = _app(data)
    url = "/dashboard/api/index_chunks?collection=ctx_myapp__index"
    client.get(url + "&q=a")
    n = len(mem.scrolls)
    client.get(url + "&q=b")
    client.get(url)
    assert len(mem.scrolls) == n  # filtered in memory from the cached catalogue
    data["ctx_myapp__index"].append(_chunk("zzz.py", 0, 1))
    assert client.get(url + "&q=zzz").json()["total"] == 1  # new count -> new key
    assert len(mem.scrolls) > n


def test_chunk_and_graph_reject_unknown_or_memory_collections() -> None:
    client, _, _ = _app(_fixture())
    for ep in ("index_chunks", "index_graph"):
        assert client.get(f"/dashboard/api/{ep}?collection=ctx_memory").status_code == 400
        assert client.get(f"/dashboard/api/{ep}?collection=ctx_nope__index").status_code == 400
        assert client.get(f"/dashboard/api/{ep}").status_code == 400
    bad_limit = client.get("/dashboard/api/index_chunks?collection=ctx_myapp__index&limit=x")
    assert bad_limit.status_code == 400


def test_index_collection_list_is_cached_across_endpoints() -> None:
    client, mem, _ = _app(_fixture())
    listed = 0
    orig = mem.get_collections

    async def counting() -> Any:
        nonlocal listed
        listed += 1
        return await orig()

    mem.get_collections = counting  # type: ignore[method-assign]
    client.get("/dashboard/api/indexes")
    client.get("/dashboard/api/index_graph?collection=ctx_myapp__index")
    client.get("/dashboard/api/index_chunks?collection=ctx_myapp__index")
    assert listed == 1
