from __future__ import annotations

import asyncio
import logging
from typing import Any

from qdrant_client.models import FieldCondition, MatchValue
from starlette.requests import Request
from starlette.responses import JSONResponse

from src.models.memory_layer import MemoryLayer
from src.transports.mcp.dashboard.common import (
    PARTIAL_TTL,
    _cache,
    _memory_collection_names,
    _storages,
    _valid_collection,
)

logger = logging.getLogger(__name__)

# The all-collections list is cached under an "overview"-prefixed key, so the
# item-action invalidation (items.py clears the "overview" prefix) drops it too.
USERS_ALL_KEY = "overview:users"
USERS_ALL_TTL = 60.0
_PARALLEL = 16  # collections queried at once
_FACET_LIMIT = 1000  # distinct users read per facet
_SCROLL_PAGE = 1000
_SCROLL_CAP = 5000  # fallback: at most this many points per collection
_BY_LAYER_MAX_USERS = 20  # per-user by_layer costs one facet per user
_UNKNOWN = "(unknown)"

_NOT_DEPRECATED = FieldCondition(key="is_deprecated", match=MatchValue(value=False))
_PINNED = FieldCondition(key="is_pinned", match=MatchValue(value=True))


async def _scroll_payloads(store: Any, fields: list[str]) -> tuple[list[dict[str, Any]], bool]:
    """Bounded scroll for a collection where facet is unavailable (no payload
    index on user_id). Fetches only `fields` (never content), at most
    _SCROLL_CAP points. Returns (payloads, capped): capped means more points
    remained, so counts built from it are approximate."""
    out: list[dict[str, Any]] = []
    offset: Any = None
    while len(out) < _SCROLL_CAP:
        points, offset = await store.scroll_by_conditions(
            [], limit=min(_SCROLL_PAGE, _SCROLL_CAP - len(out)), offset=offset,
            with_payload=fields,  # a field selector; the helper types it as bool
        )
        out.extend(dict(p.payload or {}) for p in points)
        if offset is None:
            return out, False
    return out, offset is not None


async def _collection_user_totals(store: Any) -> tuple[dict[str, int], bool]:
    """{user_id: points} for one collection and whether it is approximate.
    One cheap call for an empty collection; one facet otherwise."""
    if await store.points_count() == 0:
        return {}, False
    try:
        return await store.facet_counts("user_id", limit=_FACET_LIMIT), False
    except Exception:
        logger.info("facet unavailable on user_id; bounded scroll instead")
    payloads, capped = await _scroll_payloads(store, ["user_id"])
    totals: dict[str, int] = {}
    for p in payloads:
        uid = p.get("user_id") or _UNKNOWN
        totals[uid] = totals.get(uid, 0) + 1
    return totals, capped


async def _all_users(qdrant: Any, names: list[str]) -> dict[str, Any]:
    sem = asyncio.Semaphore(_PARALLEL)

    async def one(name: str) -> tuple[str, dict[str, int], bool] | None:
        async with sem:
            try:
                totals, approx = await _collection_user_totals(qdrant.scoped(name))
            except Exception:
                logger.exception("user totals failed for %s", name)
                return None
            return name, totals, approx

    users: dict[str, dict[str, Any]] = {}
    approximate: list[str] = []
    failed: list[str] = []
    for name, result in zip(names, await asyncio.gather(*(one(n) for n in names)), strict=True):
        if result is None:
            failed.append(name)
            continue
        _, totals, approx = result
        if approx:
            approximate.append(name)
        for uid, n in totals.items():
            u = users.setdefault(uid, {"user_id": uid, "total": 0, "collections": 0})
            u["total"] += n
            u["collections"] += 1
            if approx:
                u["approximate"] = True
    ranked = sorted(users.values(), key=lambda u: (-u["total"], u["user_id"]))
    return {
        "count": len(ranked),
        "users": ranked,
        "approximate_collections": sorted(approximate),
        "failed_collections": sorted(failed),
    }


async def _one_collection(store: Any) -> dict[str, Any]:
    """Exact per-user counts for one collection from a few facets (not a scroll)."""
    try:
        totals = await store.facet_counts("user_id", limit=_FACET_LIMIT)
        active = await store.facet_counts("user_id", [_NOT_DEPRECATED], limit=_FACET_LIMIT)
        pinned = await store.facet_counts("user_id", [_NOT_DEPRECATED, _PINNED], limit=_FACET_LIMIT)
    except Exception:
        logger.info("facet unavailable on user_id; bounded scroll instead")
        return await _one_collection_scrolled(store)

    by_layer: dict[str, dict[str, int]] | None = None
    if len(totals) <= _BY_LAYER_MAX_USERS:
        by_layer = {}
        try:
            for uid in totals:
                cond = FieldCondition(key="user_id", match=MatchValue(value=uid))
                facet = await store.facet_counts("memory_layer", [_NOT_DEPRECATED, cond])
                by_layer[uid] = {layer.value: facet.get(layer.value, 0) for layer in MemoryLayer}
        except Exception:
            # user_id is indexed but memory_layer is not (a partly backfilled
            # collection): the exact totals stand, the per-layer split is omitted
            logger.info("facet unavailable on memory_layer; by_layer omitted")
            by_layer = None

    users = [
        {
            "user_id": uid,
            "total": total,
            "active": active.get(uid, 0),
            "deprecated": total - active.get(uid, 0),
            "pinned": pinned.get(uid, 0),
            # created_at has no payload index yet (PR3 adds it), so the newest
            # timestamp can't be read cheaply; null until then. No page uses it.
            "last_created_at": None,
            **({"by_layer": by_layer[uid]} if by_layer is not None else {}),
        }
        for uid, total in totals.items()
    ]
    users.sort(key=lambda u: (-u["total"], u["user_id"]))
    return {"count": len(users), "users": users, "by_layer_omitted": by_layer is None}


async def _one_collection_scrolled(store: Any) -> dict[str, Any]:
    """Fallback without a user_id index: aggregate a bounded scroll of the few
    fields needed. Counts are exact only when the scroll was not capped."""
    payloads, capped = await _scroll_payloads(
        store, ["user_id", "is_deprecated", "is_pinned", "memory_layer"]
    )
    users: dict[str, dict[str, Any]] = {}
    for p in payloads:
        uid = p.get("user_id") or _UNKNOWN
        u = users.setdefault(
            uid,
            {
                "user_id": uid, "total": 0, "active": 0, "deprecated": 0, "pinned": 0,
                "by_layer": {layer.value: 0 for layer in MemoryLayer}, "last_created_at": None,
            },
        )
        u["total"] += 1
        if p.get("is_deprecated"):
            u["deprecated"] += 1
            continue
        u["active"] += 1
        if p.get("memory_layer") in u["by_layer"]:
            u["by_layer"][p["memory_layer"]] += 1
        if p.get("is_pinned"):
            u["pinned"] += 1
    ranked = sorted(users.values(), key=lambda u: (-u["total"], u["user_id"]))
    return {"count": len(ranked), "users": ranked, "by_layer_omitted": False, "approximate": capped}


async def api_users(request: Request) -> JSONResponse:
    """Users with memory counts.

    Without `collection` (or with scope=all): users across every non-empty
    memory collection, {user_id, total, collections}, cached 60s. With
    `collection`: exact per-user stats for that one collection. User ids are
    shown as stored; aliases are not merged.
    """
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, _ = storages

    collection = request.query_params.get("collection")
    if not collection or request.query_params.get("scope") == "all":

        async def compute() -> dict[str, Any]:
            return await _all_users(qdrant, sorted(await _memory_collection_names(request, qdrant)))

        def ttl(result: dict[str, Any]) -> float:
            # partial (a collection failed): cached only briefly, then retried
            return PARTIAL_TTL if result["failed_collections"] else USERS_ALL_TTL

        cache = _cache(request)
        return JSONResponse(await cache.get_or_compute(USERS_ALL_KEY, ttl, compute))

    if not await _valid_collection(request, collection, qdrant):
        return JSONResponse({"error": f"unknown collection {collection!r}"}, status_code=400)
    body = await _one_collection(qdrant.scoped(collection))
    return JSONResponse({"collection": collection, **body})
