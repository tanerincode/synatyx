from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from qdrant_client.models import Direction, FieldCondition, MatchValue, OrderBy
from starlette.requests import Request
from starlette.responses import JSONResponse

from src.transports.mcp.dashboard.common import (
    _COLLECTION_PREFIX,
    PARTIAL_TTL,
    _cache,
    _index_collection_names,
    _storages,
    _valid_index_collection,
)

logger = logging.getLogger(__name__)

INDEXES_TTL = 60.0
INDEXES_KEY = "indexes"
CATALOGUE_TTL = 60.0
_PARALLEL = 16
_PAGE = 2000
_FILE_CAP = 20_000      # files scanned for index_graph / the /indexes scroll fallback
_NODE_CAP = 400         # file nodes drawn by index_graph
_FACET_LIMIT = 1000
_FILE_FIELDS = ["path", "language", "chunk_total", "indexed_at"]
_CATALOGUE_FIELDS = [
    "path", "symbol", "chunk_index", "chunk_total", "kind",
    "language", "line_start", "line_end", "indexed_at",
]
_FIRST_CHUNK = FieldCondition(key="chunk_index", match=MatchValue(value=0))


def _project_of(name: str) -> str:
    from src.core.project import INDEX_SUFFIX

    return name.removeprefix(_COLLECTION_PREFIX).removesuffix(INDEX_SUFFIX)


async def _scroll_payloads(
    scoped: Any, conditions: list[Any], selector: list[str], cap: int
) -> tuple[list[dict[str, Any]], bool]:
    """Page through the matching points with a payload SELECTOR (never content),
    up to `cap` records. Returns ({_id, ...selected fields} list, hit_cap)."""
    out: list[dict[str, Any]] = []
    offset = None
    while len(out) < cap:
        records, offset = await scoped.scroll_by_conditions(
            conditions, limit=min(_PAGE, cap - len(out)), offset=offset, with_payload=selector
        )
        out.extend({**(r.payload or {}), "_id": str(r.id)} for r in records)
        if offset is None:
            return out, False
    return out, True


# ── /indexes ─────────────────────────────────────────────────────────────────

def _stamp(raw: str) -> datetime:
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


async def _index_stats(scoped: Any) -> dict[str, Any] | None:
    """Stats of one index collection from counts and facets, not a scan.
    None when the collection is empty (one cheap call)."""
    chunks = await scoped.points_count()
    if chunks == 0:
        return None
    files = await scoped.count_matching([_FIRST_CHUNK])

    approximate = False
    try:
        by_language = await scoped.facet_counts("language", [_FIRST_CHUNK])
        users = await scoped.facet_counts("user_id", [_FIRST_CHUNK], limit=_FACET_LIMIT)
    except Exception:
        # no payload index for the facet on this (old) collection: a bounded
        # scroll of the first chunk of each file, language and user_id only
        logger.info("facet unavailable on %s; bounded scroll instead", scoped.collection_name)
        recs, approximate = await _scroll_payloads(
            scoped, [_FIRST_CHUNK], ["language", "user_id", "chunk_index"], _FILE_CAP
        )
        by_language = {}
        user_set: dict[str, int] = {}
        for p in recs:
            lang = p.get("language") or "unknown"
            by_language[lang] = by_language.get(lang, 0) + 1
            if p.get("user_id"):
                user_set[p["user_id"]] = 1
        users = user_set

    last: str | None = None
    try:
        records, _ = await scoped.scroll_by_conditions(
            [], limit=1, with_payload=["indexed_at"],
            order_by=OrderBy(key="indexed_at", direction=Direction.DESC),
        )
        if records:
            last = (records[0].payload or {}).get("indexed_at")
    except Exception:
        # no datetime index on indexed_at (an old collection): the newest value of
        # a bounded scroll of the first chunk of each file instead
        logger.info("order_by indexed_at unavailable on %s; bounded scroll", scoped.collection_name)
        recs, capped = await _scroll_payloads(scoped, [_FIRST_CHUNK], ["indexed_at"], _FILE_CAP)
        stamps = [p["indexed_at"] for p in recs if isinstance(p.get("indexed_at"), str)]
        last = max(stamps, key=_stamp, default=None)
        approximate = approximate or capped

    out: dict[str, Any] = {
        "files": files,
        "chunks": chunks,
        "by_language": dict(
            sorted(((k or "unknown", v) for k, v in by_language.items()), key=lambda kv: -kv[1])
        ),
        "last_indexed_at": last,
        "users": sorted(users),
    }
    if approximate:
        out["approximate"] = True
    return out


async def _build_indexes(qdrant: Any, names: list[str]) -> dict[str, Any]:
    sem = asyncio.Semaphore(_PARALLEL)

    async def one(name: str) -> tuple[str, dict[str, Any] | None, bool]:
        async with sem:
            try:
                return name, await _index_stats(qdrant.scoped(name)), False
            except Exception:
                logger.exception("index stats failed for %s", name)
                return name, None, True

    indexes: list[dict[str, Any]] = []
    failed: list[str] = []
    empty = 0
    for name, stats, error in await asyncio.gather(*(one(n) for n in names)):
        if error:
            failed.append(name)
            indexes.append({"collection": name, "project": _project_of(name), "error": True})
        elif stats is None:
            empty += 1
        else:
            indexes.append({"collection": name, "project": _project_of(name), **stats})
    return {
        "count": len(indexes) - len(failed),
        "indexes": indexes,
        "empty_count": empty,
        "failed_collections": failed,
    }


async def api_indexes(request: Request) -> JSONResponse:
    """Per-project code/doc index stats (ctx_<slug>__index collections):
    file/chunk counts, language breakdown, last index time, users. Empty index
    collections are left out and counted in `empty_count`. Cached 60s; a result
    with a failed collection is partial and cached only PARTIAL_TTL."""
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, _ = storages

    async def compute() -> dict[str, Any]:
        names = sorted(await _index_collection_names(request, qdrant))
        return await _build_indexes(qdrant, names)

    def ttl(result: dict[str, Any]) -> float:
        return PARTIAL_TTL if result["failed_collections"] else INDEXES_TTL

    return JSONResponse(await _cache(request).get_or_compute(INDEXES_KEY, ttl, compute))


# ── /index_graph ─────────────────────────────────────────────────────────────

async def api_index_graph(request: Request) -> JSONResponse:
    """File/directory tree of one code index as graph data: file nodes sized
    by chunk count, directory hub nodes, edges up the directory chain.
    Reads only each file's first chunk, never content; cached 60s per
    collection and point count (a re-index changes the key)."""
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, _ = storages

    collection = request.query_params.get("collection", "")
    if not await _valid_index_collection(request, collection, qdrant):
        return JSONResponse({"error": f"unknown index collection {collection!r}"}, status_code=400)

    scoped = qdrant.scoped(collection)
    key = f"index_graph:{collection}:{await scoped.points_count()}"

    async def compute() -> dict[str, Any]:
        files, capped = await _scroll_payloads(scoped, [_FIRST_CHUNK], _FILE_FIELDS, _FILE_CAP)
        return _graph_body(collection, files, capped)

    return JSONResponse(await _cache(request).get_or_compute(key, CATALOGUE_TTL, compute))


def _graph_body(collection: str, files: list[dict[str, Any]], capped: bool) -> dict[str, Any]:
    files.sort(key=lambda p: p.get("path") or "")
    truncated = capped or len(files) > _NODE_CAP
    files = files[:_NODE_CAP]

    nodes: list[dict[str, Any]] = [{
        "id": "root", "label": _project_of(collection), "kind": "project",
        "language": None, "chunks": 0, "importance": 1.0,
    }]
    edges: list[dict[str, Any]] = []
    dirs: set[str] = set()

    def ensure_dir(dir_path: str) -> str:
        """Create the directory chain up to root; return this dir's node id."""
        if not dir_path:
            return "root"
        if dir_path not in dirs:
            dirs.add(dir_path)
            parent = dir_path.rsplit("/", 1)[0] if "/" in dir_path else ""
            nodes.append({
                "id": f"d:{dir_path}", "label": dir_path, "kind": "dir",
                "language": None, "chunks": 0, "importance": 0.3,
            })
            edges.append({"source": f"d:{dir_path}", "target": ensure_dir(parent), "type": "in"})
        return f"d:{dir_path}"

    for p in files:
        path = p.get("path") or "?"
        chunks = p.get("chunk_total") or 1
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        nodes.append({
            "id": f"f:{path}", "label": path, "kind": "file",
            "language": p.get("language") or "unknown",
            "chunks": chunks,
            "importance": min(1.0, 0.25 + chunks / 12),
            "indexed_at": p.get("indexed_at"),
        })
        edges.append({"source": f"f:{path}", "target": ensure_dir(parent), "type": "in"})

    return {"collection": collection, "nodes": nodes, "edges": edges, "truncated": truncated}


# ── /index_chunks ────────────────────────────────────────────────────────────

def _chunk_sort_key(p: dict[str, Any]) -> tuple[str, int]:
    return (p.get("path") or "", p.get("chunk_index") or 0)


def _filter_catalogue(catalogue: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    if query:
        catalogue = [
            p for p in catalogue
            if query in str(p.get("path", "")).lower()
            or query in str(p.get("symbol") or "").lower()
        ]
    return sorted(catalogue, key=_chunk_sort_key)


async def api_index_chunks(request: Request) -> JSONResponse:
    """Chunk-level detail of one code index, ordered by path + chunk_index.

    `path=` is an exact match on a file's path; `q` is a substring over path or
    symbol. Both are answered from a content-free catalogue (cached 60s per
    collection and point count); content previews are then fetched for only the
    returned chunk ids, in one retrieve."""
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, _ = storages

    collection = request.query_params.get("collection", "")
    if not await _valid_index_collection(request, collection, qdrant):
        return JSONResponse({"error": f"unknown index collection {collection!r}"}, status_code=400)

    path = request.query_params.get("path") or ""
    query = (request.query_params.get("q") or "").strip().lower()
    try:
        limit = min(int(request.query_params.get("limit", "100")), 500)
    except ValueError:
        return JSONResponse({"error": "invalid limit"}, status_code=400)

    scoped = qdrant.scoped(collection)
    if path:
        # one file: its own chunks only, no catalogue needed
        exact = FieldCondition(key="path", match=MatchValue(value=path))
        matches, _ = await _scroll_payloads(scoped, [exact], _CATALOGUE_FIELDS, _FILE_CAP)
        matches.sort(key=_chunk_sort_key)
    else:
        key = f"index_catalogue:{collection}:{await scoped.points_count()}"

        async def build() -> list[dict[str, Any]]:
            records, _capped = await _scroll_payloads(scoped, [], _CATALOGUE_FIELDS, 10**9)
            return records

        catalogue = await _cache(request).get_or_compute(key, CATALOGUE_TTL, build)
        matches = await asyncio.to_thread(_filter_catalogue, catalogue, query)

    page = matches[:limit]
    previews: dict[str, str] = {}
    for record in await scoped.retrieve_points([p["_id"] for p in page], with_payload=["content"]):
        previews[str(record.id)] = str((record.payload or {}).get("content") or "")[:220]

    chunks = [{
        "path": p.get("path"),
        "chunk_index": p.get("chunk_index"),
        "chunk_total": p.get("chunk_total"),
        "symbol": p.get("symbol"),
        "kind": p.get("kind"),
        "language": p.get("language"),
        "line_start": p.get("line_start"),
        "line_end": p.get("line_end"),
        "preview": previews.get(p["_id"], ""),
        "indexed_at": p.get("indexed_at"),
    } for p in page]

    return JSONResponse({
        "collection": collection,
        "total": len(matches),
        "count": len(chunks),
        "chunks": chunks,
    })
