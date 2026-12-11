from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from src.models.memory_layer import MemoryLayer
from src.models.task import TaskStatus
from src.transports.mcp.dashboard.common import (
    _COLLECTION_PREFIX,
    PARTIAL_TTL,
    _cache,
    _memory_collection_names,
    _storages,
)

logger = logging.getLogger(__name__)

OVERVIEW_TTL = 60.0
OVERVIEW_KEY = "overview"
_STATS_CONCURRENCY = 16


async def _build_overview(qdrant: Any, postgres: Any, names: list[str]) -> dict[str, Any]:
    sem = asyncio.Semaphore(_STATS_CONCURRENCY)

    async def one(name: str) -> dict[str, Any]:
        head = {
            "collection": name,
            "slug": name.removeprefix(_COLLECTION_PREFIX),
            "is_user_global": name == "ctx_users",
        }
        async with sem:
            try:
                stats = await qdrant.scoped(name).collection_stats()
            except Exception:
                logger.exception("collection_stats failed for %s", name)
                return {**head, "error": True}
        return {**head, **stats}

    rows = await asyncio.gather(*(one(n) for n in names))
    # A failed collection stays in the list (error: true, no counts) and is
    # named in failed_collections; the totals cover the readable ones only.
    failed = [c["collection"] for c in rows if c.get("error")]
    collections = [c for c in rows if not c.get("error")]
    open_tasks = await postgres.task_count(statuses=[TaskStatus.PENDING])

    totals = {
        "total": sum(c["total"] for c in collections),
        "active": sum(c["active"] for c in collections),
        "deprecated": sum(c["deprecated"] for c in collections),
        "pinned": sum(c["pinned"] for c in collections),
        "by_layer": {
            layer.value: sum(c["by_layer"].get(layer.value, 0) for c in collections)
            for layer in MemoryLayer
        },
        "collections": len(collections),
        "failed_collections": len(failed),
        "open_tasks": open_tasks,
    }

    from src.transports.mcp.http_server import server_info
    return {
        "totals": totals,
        "collections": rows,
        "failed_collections": failed,
        "server": server_info(),
    }


async def api_overview(request: Request) -> JSONResponse:
    """Per-collection memory counts plus open-task totals (cached 60s,
    single-flight; a dashboard item action invalidates it). A result with a
    failed collection is partial: it is cached for only PARTIAL_TTL (5s)."""
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, postgres = storages

    async def compute() -> dict[str, Any]:
        names = sorted(await _memory_collection_names(request, qdrant))
        return await _build_overview(qdrant, postgres, names)

    def ttl(result: dict[str, Any]) -> float:
        return PARTIAL_TTL if result["failed_collections"] else OVERVIEW_TTL

    return JSONResponse(await _cache(request).get_or_compute(OVERVIEW_KEY, ttl, compute))
