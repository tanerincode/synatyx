from __future__ import annotations

import re
from pathlib import Path

from src.storage.qdrant import QdrantStorage, build_indexes_on_existing
from src.storage.redis import RedisStorage

COLLECTION_PREFIX = "ctx_"

# L4 (procedural / user preferences) lives in one shared collection — it's about
# the user, not the codebase, so it must not be fragmented across projects.
L4_COLLECTION_SLUG = "users"


def slugify(name: str) -> str:
    """Convert a project name to a safe Qdrant collection slug.

    Examples:
        "taty-v2"   → "taty_v2"
        "My Project" → "my_project"
        "synatyx"   → "synatyx"
    """
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9]+", "_", slug)
    slug = slug.strip("_")
    return slug or "default"


def collection_for(slug: str) -> str:
    """Return the Qdrant collection name for a given project slug."""
    return f"{COLLECTION_PREFIX}{slug}"


# The persistent code/doc index lives in a sibling collection per project.
# Keeping it out of ctx_<slug> means memory paths (brief scans, GC decay,
# consolidation clustering, visualize) can never leak code chunks by
# construction — no type-exclusion filters to forget.
INDEX_SUFFIX = "__index"


def index_collection_for(slug: str) -> str:
    """Return the code/doc index collection name for a project slug."""
    return f"{COLLECTION_PREFIX}{slug}{INDEX_SUFFIX}"


def is_index_collection(name: str) -> bool:
    return name.endswith(INDEX_SUFFIX)


class ProjectManager:
    """Routes calls to per-project Qdrant collections, backed by Redis for state persistence.

    - Project slugs are stored in Redis so the active project survives MCP server restarts.
    - QdrantStorage instances are cached in-process per slug (one client per collection).
    - When no project is set, falls back to the default storage and surfaces a CWD-based suggestion.

    Routing never creates a collection. A collection comes into existence only
    on a write: `set_project`, or the first point inserted through
    QdrantStorage (which recreates a collection deleted under a running
    server, too). On a cache miss an existing collection gets its payload
    indexes ensured (idempotent); a missing one is returned as an un-created
    view that reads as empty.
    """

    def __init__(self, redis: RedisStorage, default_storage: QdrantStorage) -> None:
        self._redis = redis
        self._default = default_storage
        self._cache: dict[str, QdrantStorage] = {}

    async def set_project(self, user_id: str, project_name: str) -> tuple[str, QdrantStorage]:
        """Set the active project for a user. Creates the collection if needed
        (this is a write: the caller is declaring the project exists).

        Returns:
            (slug, storage) — the canonical slug and the ready QdrantStorage.
        """
        slug = slugify(project_name)
        storage = await self._storage_for_slug(slug)
        await storage.init_collection()
        await self._redis.project_set(user_id, slug)
        return slug, storage

    async def get_project(self, user_id: str) -> str | None:
        """Return the active project slug for a user, or None if not set."""
        return await self._redis.project_get(user_id)

    async def get_storage(
        self, user_id: str
    ) -> tuple[QdrantStorage, str | None]:
        """Return the QdrantStorage for the user's active project (no creation).

        Returns:
            (storage, cwd_suggestion) — if no project is set, storage is the
            default and cwd_suggestion is the detected workspace folder name
            so the caller can prompt the user to confirm.
        """
        slug = await self._redis.project_get(user_id)
        if not slug:
            suggestion = _detect_cwd_name()
            return self._default, suggestion
        storage = await self._storage_for_slug(slug)
        return storage, None

    async def get_storage_for(self, project_name: str) -> QdrantStorage:
        """Return the QdrantStorage for an explicitly named project (no creation).

        Does NOT touch the user's active-project pointer. This is the routing
        path for calls that carry an explicit `project` argument — concurrent
        sessions in different workspaces would otherwise race on the single
        per-user pointer and store/read in each other's collections.
        """
        return await self._storage_for_slug(slugify(project_name))

    async def get_l4_storage(self) -> QdrantStorage:
        """Return the single shared QdrantStorage for L4 (user-global preferences).

        L4 is about the user, not the project — always routed to ctx_users regardless
        of which project is currently active.
        """
        return await self._storage_for_slug(L4_COLLECTION_SLUG)

    async def get_index_storage(self, project_slug: str) -> QdrantStorage:
        """Return storage for a project's code/doc index collection
        (ctx_<slug>__index). Not created here: the first indexed chunk creates
        it, with the index payload indexes."""
        return await self._storage_for_slug(project_slug, index=True)

    async def _storage_for_slug(self, slug: str, index: bool = False) -> QdrantStorage:
        """Return a cached QdrantStorage for the slug, never creating its collection.

        On a cache miss, an existing collection gets its payload indexes ensured
        (idempotent, wait=false) ONLY when QDRANT_BUILD_INDEXES_ON_EXISTING is on;
        by default nothing is created on an existing collection.
        """
        cache_key = f"{slug}{INDEX_SUFFIX}" if index else slug
        if cache_key not in self._cache:
            storage = QdrantStorage(
                host=self._default.host,
                port=self._default.port,
                collection_name=index_collection_for(slug) if index else collection_for(slug),
            )
            if build_indexes_on_existing() and await storage.collection_exists():
                await storage.ensure_payload_indexes(storage.payload_schema())
            self._cache[cache_key] = storage
        return self._cache[cache_key]


def _detect_cwd_name() -> str:
    """Return the name of the current working directory."""
    return Path.cwd().name
