from __future__ import annotations

import asyncio
import logging
import random
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC
from typing import Any, NamedTuple, TypeVar

import httpcore
import httpx
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.exceptions import UnexpectedResponse
from qdrant_client.models import (
    Direction,
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    OrderBy,
    OrderByQuery,
    PointStruct,
    TextIndexParams,
    TextIndexType,
    TokenizerType,
    VectorParams,
)

from src.models.context import ContextItem, ScoredContextItem, created_at_utc
from src.models.memory_layer import MemoryLayer

DEFAULT_COLLECTION = "ctx_default"
VECTOR_SIZE = 1536  # OpenAI ada-002 / sentence-transformers default

T = TypeVar("T")

logger = logging.getLogger(__name__)

# A pooled keep-alive connection the far end already closed fails the next
# request without it ever reaching Qdrant. Idempotent calls get ONE retry
# after a short jittered pause; see QdrantStorage._retrying.
_RETRY_PAUSE_S = (0.05, 0.2)
# httpx keeps idle connections 5 s by default, which is about when servers and
# proxies drop them; expire ours first.
_KEEPALIVE_EXPIRY_S = 4.0
_LOCAL_HOSTS = ("localhost", "127.0.0.1")  # qdrant_client already disables keep-alive for these

# Payload indexes on every memory collection (ctx_<slug>, ctx_users): the
# fields every hot filter uses.
MEMORY_PAYLOAD_SCHEMA: dict[str, Any] = {
    "user_id": "keyword",
    "memory_layer": "keyword",
    "is_deprecated": "bool",
    "project": "keyword",
    "session_id": "keyword",
    "type": "keyword",
    # Sorting/ranges (created_at: stored as datetime.isoformat(); naive legacy
    # values are read by Qdrant as UTC), importance sort, pinned filters, and
    # the origin/type filters of the dashboard (stored under metadata).
    "created_at": "datetime",
    "importance": "float",
    "is_pinned": "bool",
    "metadata.origin": "keyword",
    "metadata.type": "keyword",
}

# Opt-in (QDRANT_CONTENT_TEXT_INDEX / scripts/ensure_payload_indexes.py
# --with-content-text): same tokenizer settings as the code index's content index.
CONTENT_TEXT_INDEX = TextIndexParams(
    type=TextIndexType.TEXT, tokenizer=TokenizerType.WORD, lowercase=True, min_token_len=2
)


def build_indexes_on_existing() -> bool:
    """QDRANT_BUILD_INDEXES_ON_EXISTING: may a request-path trigger create payload
    indexes on a collection that already existed? Read per call (tests flip it)."""
    from src.config import settings

    return bool(settings.qdrant.build_indexes_on_existing)


def log_index_build_mode() -> None:
    """Log, once at startup, whether existing collections get indexes built."""
    if build_indexes_on_existing():
        logger.info(
            "payload indexes on EXISTING collections: ON (QDRANT_BUILD_INDEXES_ON_EXISTING=true); "
            "the first touch of an existing collection ensures the full schema, wait=false"
        )
    else:
        logger.info(
            "payload indexes on EXISTING collections: OFF (QDRANT_BUILD_INDEXES_ON_EXISTING "
            "unset/false); only collections created by this process get indexes; backfill "
            "the rest with scripts/ensure_payload_indexes.py --apply"
        )


class IndexFailure(NamedTuple):
    """A payload index that could not be created."""

    collection: str
    field: str
    schema: str
    error: str


def schema_type(field_schema: Any) -> str:
    """The Qdrant type name of a field-schema value: "keyword" for "keyword" or
    PayloadSchemaType.KEYWORD, "text" for TextIndexParams or {"type": "text"}."""
    if isinstance(field_schema, dict):
        field_schema = field_schema.get("type", "")
    elif hasattr(field_schema, "type") and not hasattr(field_schema, "value"):
        field_schema = field_schema.type
    return str(getattr(field_schema, "value", field_schema))


def is_missing_collection(exc: BaseException) -> bool:
    """True when Qdrant rejected a call because the *collection* does not exist.

    A 404 for a missing point ("No point with id ...") is a different thing and
    must keep propagating, so the body has to name the collection.
    """
    if not isinstance(exc, UnexpectedResponse) or exc.status_code != 404:
        return False
    body = exc.content.decode("utf-8", "replace") if isinstance(exc.content, bytes) else ""
    body = body.lower()
    return "collection" in body and ("doesn't exist" in body or "not found" in body)


def _error_chain(exc: BaseException) -> Iterator[BaseException]:
    """exc and everything under it: __cause__, __context__ and the `source` that
    qdrant_client's ResponseHandlingException keeps (it wraps httpx errors)."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        e = stack.pop()
        if id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        for nxt in (e.__cause__, e.__context__, getattr(e, "source", None)):
            if isinstance(nxt, BaseException):
                stack.append(nxt)


def transient_error_name(exc: BaseException) -> str | None:
    """Name of the transient cause inside `exc`, or None if it must not be retried.

    Retryable: the connection was dropped before any response (RemoteProtocolError),
    the request never left (ConnectError), or an HTTP 408. Never retryable, whatever
    else is in the chain: any timeout (a Read/WriteTimeout request may have been
    processed), any other 4xx, any 5xx.
    """
    chain = list(_error_chain(exc))
    if any(isinstance(e, httpx.TimeoutException | httpcore.TimeoutException) for e in chain):
        return None
    for e in chain:
        if isinstance(
            e,
            httpx.RemoteProtocolError | httpx.ConnectError
            | httpcore.RemoteProtocolError | httpcore.ConnectError,
        ):
            return type(e).__name__
        if isinstance(e, UnexpectedResponse) and e.status_code == 408:
            return "HTTP408"
    return None


def is_transient_error(exc: BaseException) -> bool:
    return transient_error_name(exc) is not None


def _op_name(depth: int = 2) -> str:
    """Name of the QdrantStorage method that called a wrapper, for log lines."""
    return sys._getframe(depth).f_code.co_name.lstrip("_")


class QdrantStorage:
    def __init__(
        self,
        host: str = "localhost",
        port: int = 6333,
        collection_name: str = DEFAULT_COLLECTION,
    ) -> None:
        self._host = host
        self._port = port
        self._collection_name = collection_name
        # Off localhost the default pool is httpx's (100 connections, 20 kept alive);
        # keep that, but expire idle connections before the far end drops them.
        limits = (
            None if host in _LOCAL_HOSTS
            else httpx.Limits(
                max_connections=100, max_keepalive_connections=20,
                keepalive_expiry=_KEEPALIVE_EXPIRY_S,
            )
        )
        self._client = AsyncQdrantClient(host=host, port=port, limits=limits)
        self._payload_schema: dict[str, Any] | None = None

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    @property
    def collection_name(self) -> str:
        return self._collection_name

    @property
    def project_slug(self) -> str | None:
        """Project slug implied by the collection name (ctx_<slug>).

        None for the shared/default collections (ctx_users, ctx_default) where
        a project scope is meaningless — their points must not match any
        project filter.
        """
        prefix = "ctx_"
        if not self._collection_name.startswith(prefix):
            return None
        slug = self._collection_name[len(prefix):]
        return None if slug in ("users", "default") else slug

    def scoped(self, collection_name: str) -> QdrantStorage:
        """Return a view of this storage bound to another collection.

        Shares the underlying client — do not call close() on the returned
        instance. Used by GC to iterate collections without mutating the
        shared storage's collection scope.
        """
        clone = object.__new__(QdrantStorage)
        clone._host = self._host
        clone._port = self._port
        clone._collection_name = collection_name
        clone._client = self._client
        clone._payload_schema = None
        return clone

    @property
    def client(self) -> AsyncQdrantClient:
        return self._client

    def payload_schema(self) -> dict[str, Any]:
        """Payload indexes this collection gets when it is created: the code/doc
        index collections (ctx_<slug>__index) use their own schema."""
        if self._payload_schema is not None:
            return self._payload_schema
        if self._collection_name.endswith("__index"):
            from src.core.index import INDEX_PAYLOAD_SCHEMA
            return dict(INDEX_PAYLOAD_SCHEMA)
        schema = dict(MEMORY_PAYLOAD_SCHEMA)
        from src.config import settings
        if settings.qdrant.content_text_index:
            schema["content"] = CONTENT_TEXT_INDEX
        return schema

    async def collection_exists(self) -> bool:
        """Read-only existence check (never creates)."""
        return bool(
            await self._retrying(
                lambda: self._client.collection_exists(self._collection_name), "collection_exists"
            )
        )

    async def init_collection(self) -> None:
        """Create the collection if it doesn't exist, with keyword indexes on
        the fields every hot filter uses. Idempotent. Only a collection whose
        create_collection call succeeded here gets the full schema; an existing one
        (or a lost creation race) gets none unless QDRANT_BUILD_INDEXES_ON_EXISTING
        is on. This is the ONLY place a
        collection is created: writers reach it explicitly (set_project, the
        startup default) or through `_write`'s recreate-on-404."""
        created = False
        if not await self.collection_exists():
            try:
                await self._client.create_collection(
                    collection_name=self._collection_name,
                    vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
                )
                created = True
            except UnexpectedResponse as exc:
                # Two writers raced to create it: the loser's 409 is success, but
                # the collection is the winner's (it builds the indexes).
                if exc.status_code != 409:
                    raise
        if not created and not build_indexes_on_existing():
            return  # an existing collection: no index build without the opt-in
        failures = await self.ensure_payload_indexes(self.payload_schema())
        if failures:
            logger.error(
                "%s: %d payload index(es) could not be created (%s); the collection "
                "works but those filters are unindexed. Re-run "
                "scripts/ensure_payload_indexes.py once the cause is fixed.",
                self._collection_name, len(failures), ", ".join(f.field for f in failures),
            )

    async def _retrying(self, op: Callable[[], Awaitable[T]], name: str) -> T:
        """Run `op`; on a transient connection error (see transient_error_name)
        pause 50-200 ms and run it ONCE more. Never loops. Only for calls that
        are safe to repeat: reads and by-id upserts."""
        try:
            return await op()
        except Exception as exc:
            cause = transient_error_name(exc)
            if cause is None:
                raise
        logger.warning(
            "qdrant transient retry: collection=%s op=%s error=%s",
            self._collection_name, name, cause,
        )
        await asyncio.sleep(random.uniform(*_RETRY_PAUSE_S))
        try:
            result = await op()
        except Exception as exc:
            logger.warning(
                "qdrant transient retry failed: collection=%s op=%s error=%s",
                self._collection_name, name, transient_error_name(exc) or type(exc).__name__,
            )
            raise
        logger.info(
            "qdrant transient retry succeeded: collection=%s op=%s", self._collection_name, name
        )
        return result

    async def _write(self, op: Callable[[], Awaitable[T]]) -> T:
        """Run an idempotent by-id write (one transient retry); if the collection
        was deleted under a running server, recreate it (with its payload
        indexes) and run it again."""
        name = _op_name()
        try:
            return await self._retrying(op, name)
        except Exception as exc:
            if not is_missing_collection(exc):
                raise
            await self.init_collection()
            return await self._retrying(op, name)

    async def _scroll(self, **kwargs: Any) -> tuple[list[Any], Any]:
        """One scroll page; a missing collection scrolls as empty."""
        page = await self._read(
            lambda: self._client.scroll(collection_name=self._collection_name, **kwargs),
            None,
        )
        return ([], None) if page is None else (list(page[0]), page[1])

    async def _read(self, op: Callable[[], Awaitable[T]], empty: T) -> T:
        """Run a read (one transient retry); a missing collection reads as empty.
        Never creates."""
        try:
            return await self._retrying(op, _op_name())
        except Exception as exc:
            if is_missing_collection(exc):
                return empty
            raise

    async def _mutate(self, op: Callable[[], Awaitable[T]], empty: T) -> T:
        """Run a delete or payload mutation: a missing collection is a no-op, and
        a failure is NEVER retried (a repeated mutation is not known to be safe)."""
        try:
            return await op()
        except Exception as exc:
            if is_missing_collection(exc):
                return empty
            raise

    async def ensure_payload_indexes(
        self, schema: dict[str, Any], wait: bool = False
    ) -> list[IndexFailure]:
        """Create the payload indexes `schema` asks for that are missing.

        Values are a Qdrant field-schema string ("keyword", "integer", "bool",
        "datetime", "float") or a params object (e.g. TextIndexParams).

        Qdrant 1.17 accepts create_payload_index for a field that is already
        indexed with the same type (a no-op) but silently REPLACES the index when
        the type differs, so the collection's current payload_schema is read first:
        fields already indexed with the right type are skipped, and a field indexed
        with another type is left alone with a warning. Anything else that raises
        is a real failure: it is logged at ERROR (collection, field, schema) and
        returned, and the remaining fields are still attempted. Never raises.

        `wait=False` (the default, used on the request path: first touch of an old
        collection, init_collection on a write) returns as soon as Qdrant accepts
        the request and builds the index in the background, so a request never
        waits for a build. The admin script (src/storage/payload_indexes.py) waits.
        """
        have: dict[str, str] = {}
        try:
            info = await self._client.get_collection(self._collection_name)
            have = {
                f: str(getattr(i.data_type, "value", i.data_type))
                for f, i in (info.payload_schema or {}).items()
            }
        except Exception as exc:
            logger.warning(
                "%s: could not read payload_schema (%s); creating every index",
                self._collection_name, exc,
            )
        failures: list[IndexFailure] = []
        for field, field_schema in schema.items():
            want = schema_type(field_schema)
            if field in have:
                if have[field] != want:
                    logger.warning(
                        "%s.%s is indexed as %s, schema wants %s; left unchanged",
                        self._collection_name, field, have[field], want,
                    )
                continue
            try:
                await self._client.create_payload_index(
                    collection_name=self._collection_name,
                    field_name=field,
                    field_schema=field_schema,
                    wait=wait,
                )
            except Exception as exc:
                failure = IndexFailure(self._collection_name, field, want, str(exc) or repr(exc))
                logger.error(
                    "Payload index %s.%s (%s) could not be created: %s",
                    failure.collection, failure.field, failure.schema, failure.error,
                )
                failures.append(failure)
        return failures

    # ------------------------------------------------------------------
    # Point-level helpers for the code/doc index (deterministic ids,
    # condition-based sweeps, full-text lookups)
    # ------------------------------------------------------------------

    async def upsert_points(self, points: list[PointStruct]) -> None:
        if points:
            await self._write(
                lambda: self._client.upsert(collection_name=self._collection_name, points=points)
            )

    async def retrieve_points(
        self,
        ids: list[str],
        with_payload: bool | list[str] = True,
        with_vectors: bool = False,
    ) -> list[Any]:
        if not ids:
            return []
        return await self._read(
            lambda: self._client.retrieve(
                collection_name=self._collection_name,
                ids=ids,
                with_payload=with_payload,
                with_vectors=with_vectors,
            ),
            [],
        )

    async def set_payload(self, payload: dict[str, Any], ids: list[str]) -> None:
        """Merge payload keys into existing points by id (no vector change)."""
        if ids:
            await self._mutate(
                lambda: self._client.set_payload(
                    collection_name=self._collection_name,
                    payload=payload,
                    points=ids,  # type: ignore[arg-type]  # list[str] is a valid id list; list is invariant
                ),
                None,
            )

    async def delete_by_conditions(self, conditions: list[Any]) -> None:
        await self._mutate(
            lambda: self._client.delete(
                collection_name=self._collection_name,
                points_selector=Filter(must=conditions),
            ),
            None,
        )

    async def scroll_by_conditions(
        self,
        conditions: list[Any],
        limit: int = 1000,
        offset: Any = None,
        with_payload: bool | list[str] = True,
        order_by: Any = None,
    ) -> tuple[list[Any], Any]:
        """One scroll page. `with_payload` may be a list of field names (a
        payload selector: only those fields come back, e.g. never `content`);
        `order_by` is a qdrant OrderBy (needs a payload index on its key)."""
        extra: dict[str, Any] = {"order_by": order_by} if order_by is not None else {}
        return await self._scroll(
            scroll_filter=Filter(must=conditions) if conditions else None,
            limit=limit,
            offset=offset,
            with_payload=with_payload,
            with_vectors=False,
            **extra,
        )

    async def query_ordered(
        self,
        conditions: list[Any],
        key: str,
        descending: bool,
        offset: int,
        limit: int,
        with_payload: bool | list[str] = True,
    ) -> list[Any]:
        """One page of the points matching `conditions`, ordered by payload field
        `key` (needs a payload index on it), skipping `offset` rows (an int: scroll
        can't combine order_by with an offset, query_points can). Points WITHOUT
        `key` are not returned at all: add a has-key condition and list those
        separately. Equal keys come back in a stable order. Cost grows with
        offset + limit."""
        response = await self._read(
            lambda: self._client.query_points(
                collection_name=self._collection_name,
                query=OrderByQuery(
                    order_by=OrderBy(
                        key=key, direction=Direction.DESC if descending else Direction.ASC
                    )
                ),
                query_filter=Filter(must=conditions) if conditions else None,
                limit=limit,
                offset=offset,
                with_payload=with_payload,
                with_vectors=False,
            ),
            None,
        )
        return [] if response is None else list(response.points)

    async def payload_index_types(self) -> dict[str, str]:
        """{field: Qdrant index type name} for the payload indexes the collection
        has right now ({} if it has none or does not exist). Indexes still being
        built count as present."""
        info = await self._read(
            lambda: self._client.get_collection(self._collection_name), None
        )
        schema = getattr(info, "payload_schema", None) or {}
        return {f: schema_type(getattr(i, "data_type", i)) for f, i in schema.items()}

    async def has_text_index(self, field: str = "content") -> bool:
        """True when `field` has a full-text payload index (the opt-in content index)."""
        info = await self._read(
            lambda: self._client.get_collection(self._collection_name), None
        )
        item = (getattr(info, "payload_schema", None) or {}).get(field)
        return item is not None and schema_type(getattr(item, "data_type", item)) == "text"

    async def count_matching(self, conditions: list[Any]) -> int:
        """Exact count of points matching all `conditions` (0 if the collection
        does not exist)."""
        return await self._count(Filter(must=conditions) if conditions else None)

    async def text_search(self, conditions: list[Any], limit: int = 20) -> list[Any]:
        """Keyword lookup via a scroll with MatchText/MatchValue conditions —
        finds exact identifiers dense search can miss."""
        records, _ = await self.scroll_by_conditions(conditions, limit=limit)
        return records

    async def upsert(self, item: ContextItem) -> str:
        """Insert or update a ContextItem in the vector store."""
        if item.embedding is None:
            raise ValueError(f"ContextItem {item.id} has no embedding — cannot upsert to Qdrant")

        point = PointStruct(
            id=str(uuid.UUID(item.id)),
            vector=item.embedding,
            payload={
                "user_id": item.user_id,
                "session_id": item.session_id,
                # Every point carries its project scope so project filters can
                # match; the collection itself is per-project, so the slug is
                # authoritative when the caller didn't set metadata.project.
                "project": item.metadata.get("project") or self.project_slug,
                "content": item.content,
                "memory_layer": item.memory_layer.value,
                "importance": item.importance,
                "is_pinned": item.is_pinned,
                "is_deprecated": item.is_deprecated,
                "metadata": item.metadata,
                "created_at": item.created_at.isoformat(),
            },
        )
        await self._write(
            lambda: self._client.upsert(collection_name=self._collection_name, points=[point])
        )
        return item.id

    async def skill_upsert(
        self,
        skill_id: str,
        name: str,
        slug: str,
        vector: list[float],
        user_id: str,
        project: str | None = None,
    ) -> None:
        """Store a skill description embedding into L3 with type='skill' payload."""
        point = PointStruct(
            id=str(uuid.UUID(skill_id)),
            vector=vector,
            payload={
                "user_id": user_id,
                "session_id": None,
                "project": project or self.project_slug,
                "content": name,
                "memory_layer": MemoryLayer.L3.value,
                "importance": 0.8,
                "is_pinned": False,
                "is_deprecated": False,
                "type": "skill",
                "metadata": {
                    "skill_id": skill_id,
                    "name": name,
                    "slug": slug,
                    "project": project,
                    "type": "skill",
                },
            },
        )
        await self._write(
            lambda: self._client.upsert(collection_name=self._collection_name, points=[point])
        )

    async def query_dense(
        self, vector: list[float], conditions: list[Any], limit: int
    ) -> list[Any]:
        """Dense query with must-conditions, returning raw points (empty when
        the collection does not exist)."""
        response = await self._read(
            lambda: self._client.query_points(
                collection_name=self._collection_name,
                query=vector,
                query_filter=Filter(must=list(conditions)),
                limit=limit,
                with_payload=True,
            ),
            None,
        )
        return [] if response is None else list(response.points)

    async def search(
        self,
        query_vector: list[float],
        user_id: str,
        top_k: int = 10,
        memory_layer: MemoryLayer | None = None,
        score_threshold: float = 0.0,
        session_id: str | None = None,
        project: str | None = None,
        type_filter: str | None = None,
        pinned_only: bool = False,
    ) -> list[ScoredContextItem]:
        """Similarity search filtered by user_id and optionally memory_layer or session_id."""
        conditions: list[Any] = [
            FieldCondition(key="user_id", match=MatchValue(value=user_id)),
            FieldCondition(key="is_deprecated", match=MatchValue(value=False)),
        ]
        if pinned_only:
            conditions.append(
                FieldCondition(key="is_pinned", match=MatchValue(value=True))
            )
        if memory_layer:
            conditions.append(
                FieldCondition(key="memory_layer", match=MatchValue(value=memory_layer.value))
            )
        if session_id:
            conditions.append(
                FieldCondition(key="session_id", match=MatchValue(value=session_id))
            )
        if project:
            conditions.append(
                FieldCondition(key="project", match=MatchValue(value=project))
            )
        if type_filter:
            conditions.append(
                FieldCondition(key="type", match=MatchValue(value=type_filter))
            )

        response = await self._read(
            lambda: self._client.query_points(
                collection_name=self._collection_name,
                query=query_vector,
                query_filter=Filter(must=conditions),
                limit=top_k,
                score_threshold=score_threshold,
                with_payload=True,
            ),
            None,
        )
        results = [] if response is None else response.points

        items = []
        for r in results:
            p = r.payload or {}
            kwargs: dict[str, Any] = {
                "id": str(r.id),
                "user_id": p.get("user_id", ""),
                "session_id": p.get("session_id"),
                "content": p.get("content", ""),
                "memory_layer": MemoryLayer(p.get("memory_layer", "L3")),
                "importance": p.get("importance", 0.5),
                "is_pinned": p.get("is_pinned", False),
                "is_deprecated": p.get("is_deprecated", False),
                "metadata": p.get("metadata", {}),
                "score": r.score,
                "semantic_score": r.score,
            }
            # Restore the stored timestamp — defaulting to "now" would make
            # every hit look brand new to the recency signal.
            created_raw = p.get("created_at")
            if created_raw:
                from datetime import datetime
                kwargs["created_at"] = datetime.fromisoformat(created_raw)
            items.append(ScoredContextItem(**kwargs))
        return items

    @staticmethod
    def _payload_to_item(point_id: Any, payload: dict[str, Any]) -> ContextItem:
        """Rebuild a ContextItem from a Qdrant point payload, preserving created_at."""
        from datetime import datetime
        kwargs: dict[str, Any] = {
            "id": str(point_id),
            "user_id": payload.get("user_id", ""),
            "session_id": payload.get("session_id"),
            "content": payload.get("content", ""),
            "memory_layer": MemoryLayer(payload.get("memory_layer", "L3")),
            "importance": payload.get("importance", 0.5),
            "is_pinned": payload.get("is_pinned", False),
            "is_deprecated": payload.get("is_deprecated", False),
            "metadata": payload.get("metadata", {}),
        }
        created_raw = payload.get("created_at")
        if created_raw:
            kwargs["created_at"] = datetime.fromisoformat(created_raw)
        return ContextItem(**kwargs)

    async def get_by_id(self, item_id: str) -> ContextItem | None:
        """Fetch a single point by ID — no scan, no user filter (caller must
        enforce ownership on the returned item)."""
        records = await self.retrieve_points([str(uuid.UUID(item_id))])
        if not records:
            return None
        r = records[0]
        return self._payload_to_item(r.id, r.payload or {})

    async def get_vector(self, item_id: str) -> list[float] | None:
        """Fetch a point's stored embedding by ID (None if the point is missing)."""
        records = await self.retrieve_points(
            [str(uuid.UUID(item_id))], with_payload=False, with_vectors=True
        )
        if not records or records[0].vector is None:
            return None
        vector = records[0].vector
        return list(vector) if isinstance(vector, list) else None  # dense vector is list[float]

    async def delete(self, item_id: str) -> None:
        """Delete a single point by ID."""
        await self._mutate(
            lambda: self._client.delete(
                collection_name=self._collection_name,
                points_selector=[str(uuid.UUID(item_id))],
            ),
            None,
        )

    async def delete_by_user(self, user_id: str) -> None:
        """Delete all points belonging to a user."""
        await self._mutate(
            lambda: self._client.delete(
                collection_name=self._collection_name,
                points_selector=Filter(
                    must=[FieldCondition(key="user_id", match=MatchValue(value=user_id))]
                ),
            ),
            None,
        )

    async def touch(self, item_ids: list[str]) -> None:
        """Update last_accessed_at for retrieved items — used by access tracking."""
        from datetime import datetime
        if not item_ids:
            return
        now = datetime.now(UTC).isoformat()
        try:
            await self._client.set_payload(
                collection_name=self._collection_name,
                payload={"last_accessed_at": now},
                points=[str(uuid.UUID(item_id)) for item_id in item_ids],
            )
        except Exception:
            pass  # never block retrieval on touch failures

    async def deprecate(self, item_id: str, reason: str | None = None) -> None:
        """Mark a point as deprecated by updating its payload in-place."""
        from datetime import datetime
        payload: dict[str, Any] = {
            "is_deprecated": True,
            "deprecated_at": datetime.now(UTC).isoformat(),
        }
        if reason:
            payload["deprecated_reason"] = reason
        await self._mutate(
            lambda: self._client.set_payload(
                collection_name=self._collection_name,
                payload=payload,
                points=[str(uuid.UUID(item_id))],
            ),
            None,
        )

    async def get_item(self, item_id: str) -> dict[str, Any] | None:
        """Raw payload of one point (plus "_id"), or None if it does not exist.

        No user filter — dashboard/admin use.
        """
        try:
            point_id = str(uuid.UUID(item_id))
        except ValueError:
            return None
        records = await self.retrieve_points([point_id])
        if not records:
            return None
        payload = dict(records[0].payload or {})
        payload["_id"] = str(records[0].id)
        return payload

    async def set_pinned(self, item_id: str, pinned: bool) -> None:
        """Pin or unpin a point by updating its payload in place."""
        await self._mutate(
            lambda: self._client.set_payload(
                collection_name=self._collection_name,
                payload={"is_pinned": pinned},
                points=[str(uuid.UUID(item_id))],
            ),
            None,
        )

    async def undeprecate(self, item_id: str) -> None:
        """Clear deprecation: is_deprecated false, deprecated_at/reason removed."""
        point: list[Any] = [str(uuid.UUID(item_id))]
        await self._mutate(
            lambda: self._client.set_payload(
                collection_name=self._collection_name,
                payload={"is_deprecated": False},
                points=point,
            ),
            None,
        )
        await self._mutate(
            lambda: self._client.delete_payload(
                collection_name=self._collection_name,
                keys=["deprecated_at", "deprecated_reason"],
                points=point,
            ),
            None,
        )

    async def scan_all_items(
        self,
        memory_layer: MemoryLayer | None = None,
        include_deprecated: bool = False,
        limit: int = 1000,
        offset: str | None = None,
        with_vectors: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Scroll ALL items in the collection without user_id filter.

        For GC/consolidation use only.

        Returns (items_payload_list, next_offset) for pagination. With
        with_vectors=True each payload dict also carries its embedding under
        "_vector".
        """
        conditions: list[Any] = []
        if not include_deprecated:
            conditions.append(
                FieldCondition(key="is_deprecated", match=MatchValue(value=False))
            )
        if memory_layer:
            conditions.append(
                FieldCondition(key="memory_layer", match=MatchValue(value=memory_layer.value))
            )

        scroll_filter = Filter(must=conditions) if conditions else None

        results, next_page = await self._scroll(
            scroll_filter=scroll_filter,
            limit=limit,
            offset=offset,
            with_payload=True,
            with_vectors=with_vectors,
        )

        items = []
        for r in results:
            p = r.payload or {}
            p["_id"] = str(r.id)
            if with_vectors and isinstance(r.vector, list):
                p["_vector"] = r.vector
            items.append(p)

        next_offset = str(next_page) if next_page else None
        return items, next_offset

    async def hard_delete(self, item_id: str) -> None:
        """Permanently remove a point from the collection."""
        await self._mutate(
            lambda: self._client.delete(
                collection_name=self._collection_name,
                points_selector=[str(uuid.UUID(item_id))],
            ),
            None,
        )

    async def get_all_collections(self) -> list[str]:
        """Return all collection names — used by GC to iterate over all projects."""
        collections = await self._retrying(
            lambda: self._client.get_collections(), "get_all_collections"
        )
        return [c.name for c in collections.collections]

    async def list_items(
        self,
        user_id: str,
        memory_layer: MemoryLayer | None = None,
        checkpoints_only: bool = False,
        include_deprecated: bool = False,
        project: str | None = None,
        limit: int = 50,
        page_size: int = 256,
    ) -> list[ContextItem]:
        """List items without vector search, newest first.

        Scroll returns points in id order, one page at a time, so a single call
        sees an arbitrary slice. Page through every match, sort by created_at,
        then apply `limit` — otherwise the newest items can fall off the end.
        """
        conditions: list[Any] = [
            FieldCondition(key="user_id", match=MatchValue(value=user_id)),
        ]
        if not include_deprecated:
            conditions.append(
                FieldCondition(key="is_deprecated", match=MatchValue(value=False))
            )
        if memory_layer:
            conditions.append(
                FieldCondition(key="memory_layer", match=MatchValue(value=memory_layer.value))
            )
        if project:
            conditions.append(
                FieldCondition(key="project", match=MatchValue(value=project))
            )

        items: list[ContextItem] = []
        offset: Any = None
        while True:
            results, offset = await self._scroll(
                scroll_filter=Filter(must=conditions),
                limit=page_size,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for r in results:
                p = r.payload or {}
                # filter checkpoints in Python (no top-level field for checkpoint_name)
                if checkpoints_only and "checkpoint_name" not in p.get("metadata", {}):
                    continue
                items.append(self._payload_to_item(r.id, p))
            if offset is None:
                break
        items.sort(key=created_at_utc, reverse=True)
        return items[:limit]

    async def count_items(
        self,
        user_id: str,
        memory_layer: MemoryLayer | None = None,
        project: str | None = None,
        session_id: str | None = None,
        include_deprecated: bool = False,
    ) -> int:
        """Exact count of a user's items — used for brief stats and retrieval diagnostics."""
        conditions: list[Any] = [
            FieldCondition(key="user_id", match=MatchValue(value=user_id)),
        ]
        if not include_deprecated:
            conditions.append(
                FieldCondition(key="is_deprecated", match=MatchValue(value=False))
            )
        if memory_layer:
            conditions.append(
                FieldCondition(key="memory_layer", match=MatchValue(value=memory_layer.value))
            )
        if project:
            conditions.append(
                FieldCondition(key="project", match=MatchValue(value=project))
            )
        if session_id:
            conditions.append(
                FieldCondition(key="session_id", match=MatchValue(value=session_id))
            )

        return await self._count(Filter(must=conditions))

    async def _count(self, count_filter: Filter | None) -> int:
        """Exact point count; a missing collection counts as 0."""
        result = await self._read(
            lambda: self._client.count(
                collection_name=self._collection_name,
                count_filter=count_filter,
                exact=True,
            ),
            None,
        )
        return 0 if result is None else int(result.count)

    async def points_count(self) -> int:
        """Cheap point count from collection info (no scan); 0 if the
        collection does not exist."""
        info = await self._read(
            lambda: self._client.get_collection(self._collection_name), None
        )
        return int(info.points_count or 0) if info is not None else 0

    async def facet_counts(
        self, key: str, conditions: list[Any] | None = None, limit: int = 64
    ) -> dict[str, int]:
        """Exact per-value counts of a payload field in ONE call. Needs a
        payload index on `key`: on a collection without one Qdrant raises (a
        400), which propagates so the caller can fall back to counts."""
        response = await self._read(
            lambda: self._client.facet(
                collection_name=self._collection_name,
                key=key,
                facet_filter=Filter(must=conditions) if conditions else None,
                limit=limit,
                exact=True,
            ),
            None,
        )
        if response is None:
            return {}
        return {str(h.value): int(h.count) for h in response.hits}

    async def collection_stats(self) -> dict[str, Any]:
        """Aggregate counts for the whole collection, no user filter — dashboard use.

        Returns totals plus active-item counts per memory layer. An empty (or
        missing) collection costs one cheap call. A non-empty one costs three:
        the exact total, ONE facet on memory_layer over non-deprecated points
        (active = its sum), and the pinned count. If the facet fails (no
        payload index on memory_layer) only this collection falls back to
        per-layer counts.
        """
        if await self.points_count() == 0:
            return {
                "total": 0, "active": 0, "deprecated": 0, "pinned": 0,
                "by_layer": {layer.value: 0 for layer in MemoryLayer},
            }

        not_deprecated = FieldCondition(key="is_deprecated", match=MatchValue(value=False))
        total = await self._count(None)
        pinned = await self._count(
            Filter(
                must=[
                    not_deprecated,
                    FieldCondition(key="is_pinned", match=MatchValue(value=True)),
                ]
            )
        )
        by_layer: dict[str, int]
        try:
            facet = await self.facet_counts("memory_layer", [not_deprecated])
            by_layer = {layer.value: facet.get(layer.value, 0) for layer in MemoryLayer}
            active = sum(facet.values())
        except Exception:
            import logging
            logging.getLogger(__name__).info(
                "facet unavailable on %s; falling back to per-layer counts",
                self._collection_name,
            )
            active = await self._count(Filter(must=[not_deprecated]))
            by_layer = {}
            for layer in MemoryLayer:
                by_layer[layer.value] = await self._count(
                    Filter(
                        must=[
                            not_deprecated,
                            FieldCondition(
                                key="memory_layer", match=MatchValue(value=layer.value)
                            ),
                        ]
                    )
                )

        return {
            "total": total,
            "active": active,
            "deprecated": total - active,
            "pinned": pinned,
            "by_layer": by_layer,
        }

    async def ping(self) -> bool:
        try:
            await self._client.get_collections()
            return True
        except Exception:
            return False

    async def close(self) -> None:
        await self._client.close()

