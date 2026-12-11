from __future__ import annotations

from datetime import datetime
from typing import Any

from starlette.requests import Request

from src.transports.mcp.dashboard.cache import TTLCache

# Collections that hold memories. ctx_users is the shared L4 collection; every
# other ctx_* collection is one project.
_COLLECTION_PREFIX = "ctx_"


def _is_memory_collection(name: str) -> bool:
    """Memory collections only — code/doc index collections (ctx_<slug>__index)
    are not projects and would show up as phantom entries."""
    from src.core.project import is_index_collection
    return name.startswith(_COLLECTION_PREFIX) and not is_index_collection(name)


def _storages(request: Request) -> tuple[Any, Any] | None:
    qdrant = getattr(request.app.state, "qdrant", None)
    postgres = getattr(request.app.state, "postgres", None)
    if qdrant is None or postgres is None:
        return None
    return qdrant, postgres


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts else None


COLLECTIONS_TTL = 30.0
# A partial result (a collection failed) is cached briefly: still marked partial and
# retried soon, but a persistently failing collection does not make every load
# recompute every collection.
PARTIAL_TTL = 5.0
_COLLECTIONS_KEY = "collections"
_INDEX_COLLECTIONS_KEY = "index_collections"


def _cache(request: Request) -> TTLCache:
    """The app's dashboard cache (created on first use, one per app)."""
    state = request.app.state
    cache = getattr(state, "dashboard_cache", None)
    if cache is None:
        cache = state.dashboard_cache = TTLCache()
    return cache


async def _memory_collection_names(request: Request, qdrant: Any = None) -> set[str]:
    """Names of the memory collections, cached 30s and shared by every handler
    (single-flight, so a burst of requests lists collections once)."""
    qdrant = qdrant if qdrant is not None else request.app.state.qdrant

    async def load() -> set[str]:
        return {n for n in await qdrant.get_all_collections() if _is_memory_collection(n)}

    result: set[str] = await _cache(request).get_or_compute(
        _COLLECTIONS_KEY, COLLECTIONS_TTL, load
    )
    return result


async def _valid_collection(request: Request, collection: str, qdrant: Any = None) -> bool:
    """Is `collection` a memory collection? On a miss the cached list is dropped
    and read once more, so a collection created in the last 30s is not a 400.
    One refresh per miss; the cache's single-flight shares it between callers
    that miss at the same moment."""
    if collection in await _memory_collection_names(request, qdrant):
        return True
    _cache(request).invalidate(_COLLECTIONS_KEY)
    return collection in await _memory_collection_names(request, qdrant)


def _uuid_ids(ids: list[str]) -> list[str]:
    """Canonical, de-duplicated point ids; anything that is not a UUID is
    dropped (such an id can never be a stored point)."""
    import uuid

    out: dict[str, None] = {}
    for raw in ids:
        try:
            out[str(uuid.UUID(raw))] = None
        except ValueError:
            continue
    return list(out)


def _is_index_collection_name(name: str) -> bool:
    from src.core.project import is_index_collection

    return name.startswith(_COLLECTION_PREFIX) and is_index_collection(name)


async def _index_collection_names(request: Request, qdrant: Any = None) -> set[str]:
    """Names of the code/doc index collections (ctx_<slug>__index), cached 30s
    like the memory collection list, single-flight."""
    qdrant = qdrant if qdrant is not None else request.app.state.qdrant

    async def load() -> set[str]:
        return {n for n in await qdrant.get_all_collections() if _is_index_collection_name(n)}

    result: set[str] = await _cache(request).get_or_compute(
        _INDEX_COLLECTIONS_KEY, COLLECTIONS_TTL, load
    )
    return result


async def _valid_index_collection(request: Request, collection: str, qdrant: Any = None) -> bool:
    """Is `collection` an index collection? One refresh of the cached list on a miss."""
    if collection in await _index_collection_names(request, qdrant):
        return True
    _cache(request).invalidate(_INDEX_COLLECTIONS_KEY)
    return collection in await _index_collection_names(request, qdrant)
