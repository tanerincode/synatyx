"""Plan and apply payload indexes across Qdrant collections (the logic behind
scripts/ensure_payload_indexes.py).

Read-only planning first (`plan_collection`), then `apply_plan`. It only ever
creates indexes that are missing: an existing index is never altered or dropped,
and one with a different type than the schema is reported as a conflict.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from qdrant_client import AsyncQdrantClient

from src.core.index import INDEX_PAYLOAD_SCHEMA
from src.storage.qdrant import CONTENT_TEXT_INDEX, MEMORY_PAYLOAD_SCHEMA, schema_type

PREFIX = "ctx_"
INDEX_SUFFIX = "__index"


def schema_for(name: str, with_content_text: bool = False) -> dict[str, Any] | None:
    """The payload schema a collection should have; None for collections that
    are not Synatyx's (no ctx_ prefix)."""
    if not name.startswith(PREFIX):
        return None
    if name.endswith(INDEX_SUFFIX):
        return dict(INDEX_PAYLOAD_SCHEMA)
    schema = dict(MEMORY_PAYLOAD_SCHEMA)
    if with_content_text:
        schema["content"] = CONTENT_TEXT_INDEX
    return schema


@dataclass
class Conflict:
    field: str
    have: str
    want: str


@dataclass
class CollectionPlan:
    name: str
    points: int
    present: dict[str, str] = field(default_factory=dict)  # field -> type, already indexed
    missing: dict[str, Any] = field(default_factory=dict)  # field -> schema to create
    conflicts: list[Conflict] = field(default_factory=list)
    skipped_empty: bool = False

    @property
    def done(self) -> bool:
        return not self.missing


async def plan_collection(
    client: AsyncQdrantClient, name: str, schema: dict[str, Any]
) -> CollectionPlan:
    """What `schema` still needs on `name` (reads the collection, changes nothing).
    Empty collections are skipped: they get their indexes on their first write."""
    info = await client.get_collection(name)
    points = int(info.points_count or 0)
    if points == 0:
        return CollectionPlan(name, 0, skipped_empty=True)
    have = {
        f: str(getattr(i.data_type, "value", i.data_type))
        for f, i in (info.payload_schema or {}).items()
    }
    plan = CollectionPlan(name, points)
    for f, fs in schema.items():
        want = schema_type(fs)
        if f not in have:
            plan.missing[f] = fs
        elif have[f] == want:
            plan.present[f] = want
        else:
            plan.conflicts.append(Conflict(f, have[f], want))
    return plan


async def plan_all(
    client: AsyncQdrantClient,
    only: list[str] | None = None,
    with_content_text: bool = False,
) -> list[CollectionPlan]:
    names = sorted(c.name for c in (await client.get_collections()).collections)
    if only:
        names = [n for n in names if n in only]
    plans = []
    for name in names:
        schema = schema_for(name, with_content_text)
        if schema is not None:
            plans.append(await plan_collection(client, name, schema))
    return plans


class ApplyError(Exception):
    """An index could not be created or did not verify. `created` is how many
    indexes were created before this one, across the whole run."""

    def __init__(self, collection: str, field: str, error: str, created: int) -> None:
        super().__init__(f"{collection}.{field}: {error}")
        self.collection = collection
        self.field = field
        self.error = error
        self.created = created


async def apply_collection(client: AsyncQdrantClient, plan: CollectionPlan, created: int) -> int:
    """Create the plan's missing indexes one field at a time (wait=True), then
    re-read payload_schema and check each one is there with the right type.
    Returns how many were created; raises ApplyError at the first failure."""
    done = 0
    for f, fs in plan.missing.items():
        try:
            await client.create_payload_index(
                collection_name=plan.name, field_name=f, field_schema=fs, wait=True
            )
        except Exception as exc:
            raise ApplyError(plan.name, f, str(exc) or repr(exc), created + done) from exc
        done += 1
    info = await client.get_collection(plan.name)
    have = {
        f: str(getattr(i.data_type, "value", i.data_type))
        for f, i in (info.payload_schema or {}).items()
    }
    for f, fs in plan.missing.items():
        if have.get(f) != schema_type(fs):
            raise ApplyError(
                plan.name, f, f"not in payload_schema after creation (found {have.get(f)!r})",
                created + done,
            )
    return done


async def apply_plans(
    client: AsyncQdrantClient,
    plans: list[CollectionPlan],
    pause: float = 2.0,
    on_progress: Callable[[CollectionPlan, int], None] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    """Apply every plan with something missing, one collection at a time, pausing
    between collections that needed work. Returns the total indexes created."""
    created = 0
    todo = [p for p in plans if p.missing]
    for n, plan in enumerate(todo):
        if n and pause > 0:
            await sleep(pause)
        done = await apply_collection(client, plan, created)
        created += done
        if on_progress:
            on_progress(plan, done)
    return created
