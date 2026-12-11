#!/usr/bin/env python3
"""Seed a LOCAL Qdrant + Postgres with a production-shaped dataset for benchmarking the
dashboard API.

Production measured: the dashboard's cost is the NUMBER of collections, not their size.
The default therefore mirrors that shape (every name starts with ctx_bench_, so --reset
only ever touches this data):

  * 673 collections in total, 370 (55%) of them empty, as measured in production:
  * 336 memory collections ctx_bench_<n> + ctx_bench_users (L4, ~400 points). Largest
    ~3,800 points, five of 900-2,500, the rest < 300. 10 of the non-empty ones are created
    WITHOUT payload indexes (raw client, bypassing init_collection); all others go through
    init_collection like prod.
  * 336 code-index twins ctx_bench_<n>__index, most empty: largest ~39k chunks, four of
    5k-13k, ~30 small ones; chunk content is 1-2 KB like real code.
  * Postgres: ~870 tasks, ~2,800 memory_relations (all types incl. alternative_to),
    a few briefs (handoffs). All tagged so --reset removes only them.

Random 1536-dim vectors (no embedder, no OpenAI). created_at is spread over a year and
independent of the point id, so id order is NOT date order (Qdrant scrolls in id order).
Deterministic for a given --seed, idempotent (ids derive from the seed). Collections are
created concurrently under a semaphore. Refuses any Qdrant/Postgres host that is not
localhost/127.0.0.1.

    python scripts/bench_seed.py --qdrant-port 16333 --pg-port 15432 [--reset]

The old "one big collection" shape is still available through the size flags:
    --collections 20 --large 50000 --medium-min 10000 --medium-max 10000 --medium-count 3 \\
    --small-max 2500 --memory-empty-frac 0 --index-sizes 2000,8000,20000 --unindexed 0 \\
    --no-users-collection --tasks 0 --relations 400 --briefs 0
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import random
import re
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent))

from bench_common import NotLocalError, require_local  # noqa: E402

PREFIX = "ctx_bench_"
BENCH_NAME_RE = re.compile(r"^ctx_bench_(\d+|users)(__index)?$")
USERS_COLL = -1  # coll id of ctx_bench_users (the L4 collection)
VECTOR_SIZE = 1536
TASK_PREFIX = "[bench] "
BRIEF_SLUG_PREFIX = "bench-brief-"

USERS = ["taner", "kai", "synatyx-lead", "synatyx-w1", "synatyx-w2", "alice", "bob", "ci-bot"]
LAYERS = [("L3", 0.62), ("L2", 0.38)]  # L1 is Redis-only, L4 lives in ctx_users
ORIGINS = [
    ("agent-inferred", 0.55), ("user-stated", 0.2), ("ingested-from-file", 0.1),
    ("ingested-from-web", 0.08), ("web-search", 0.07),
]
TYPES = [(None, 0.62), ("decision", 0.14), ("attempt", 0.1), ("checkpoint", 0.08), ("skill", 0.06)]
RELATION_TYPES = [
    ("related_to", 0.3), ("supersedes", 0.15), ("part_of", 0.15), ("depends_on", 0.12),
    ("alternative_to", 0.12), ("caused_by", 0.08), ("used_for", 0.08),
]
TASK_STATUSES = [("pending", 0.45), ("in_progress", 0.15), ("done", 0.35), ("cancelled", 0.05)]
BRIEF_STATUSES = ["draft", "assigned", "in_progress", "blocked", "done", "cancelled"]
WORDS = (
    "qdrant postgres redis embedding vector collection payload index dashboard memory "
    "context handoff brief task skill graph relation project user session layer token "
    "latency cursor offset pagination scan filter sort cache retrieve upsert deprecate "
    "checkpoint decision attempt stale hygiene usage budget summary consolidate observer "
    "migration alembic docker compose server client request response timeout retry error "
    "config secret auth admin header cookie oauth schema model service worker agent"
).split()
LANGS = [("python", 0.5), ("typescript", 0.3), ("markdown", 0.1), ("yaml", 0.1)]
EXT = {"python": "py", "typescript": "ts", "markdown": "md", "yaml": "yml"}


def _env(*names_and_default: str) -> str:
    """First set env var among the leading names, else the last argument (the default)."""
    *names, default = names_and_default
    return next((os.environ[n] for n in names if os.environ.get(n)), default)


def _pick(rng: random.Random, table: list[tuple[Any, float]]) -> Any:
    return rng.choices([v for v, _ in table], weights=[w for _, w in table])[0]


# ── plan ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SeedConfig:
    seed: int = 42
    collections: int = 336            # numbered memory collections (each gets an index twin)
    large: int = 3_800
    medium_count: int = 5
    medium_min: int = 900
    medium_max: int = 2_500
    small_max: int = 299
    # Share of ALL collections (memory + users + index twins) that are empty. When
    # memory_empty_frac is None the memory collections get whatever empties are left
    # after the (mostly empty) index twins, so the overall share hits this number.
    empty_frac: float = 0.55
    memory_empty_frac: float | None = None
    users_collection: bool = True
    users_size: int = 400
    unindexed: int = 10               # non-empty collections created without payload indexes
    index_sizes: tuple[int, ...] | None = None  # explicit twin sizes; None = prod-like plan
    index_large: int = 39_000
    index_medium_count: int = 4
    index_medium_min: int = 5_000
    index_medium_max: int = 13_000
    index_small_count: int = 30
    index_small_max: int = 2_000
    tasks: int = 870
    relations: int = 2_800            # total across collections
    briefs: int = 6
    now: datetime = datetime(2026, 1, 1, tzinfo=UTC)  # fixed so payloads are reproducible


def plan_sizes(cfg: SeedConfig) -> list[int]:
    """Memory collection sizes (index = n): the large one first, then a deterministic
    shuffle of the medium, small and empty ones so they are scattered like real projects."""
    n = cfg.collections
    if n <= 0:
        return []
    rng = random.Random(f"{cfg.seed}:sizes")
    n_medium = min(cfg.medium_count, n - 1)
    if cfg.memory_empty_frac is not None:
        n_empty = round(cfg.memory_empty_frac * n)
    else:
        total = 2 * n + (1 if cfg.users_collection else 0)
        index_empty = sum(1 for x in plan_index_sizes(cfg) if x == 0)
        n_empty = round(cfg.empty_frac * total) - index_empty
    n_empty = max(0, min(n_empty, n - 1 - n_medium))
    n_small = n - 1 - n_medium - n_empty
    rest = [rng.randint(cfg.medium_min, cfg.medium_max) for _ in range(n_medium)]
    rest += [rng.randint(1, cfg.small_max) for _ in range(n_small)]
    rest += [0] * n_empty
    rng.shuffle(rest)
    return [cfg.large, *rest]


def plan_index_sizes(cfg: SeedConfig) -> list[int]:
    """Chunk counts of the __index twins (index = n). Most are empty."""
    n = cfg.collections
    if cfg.index_sizes is not None:
        return list(cfg.index_sizes)[:n]
    if n <= 0:
        return []
    rng = random.Random(f"{cfg.seed}:index-sizes")
    n_medium = min(cfg.index_medium_count, n - 1)
    n_small = min(cfg.index_small_count, n - 1 - n_medium)
    rest = [rng.randint(cfg.index_medium_min, cfg.index_medium_max) for _ in range(n_medium)]
    rest += [rng.randint(50, cfg.index_small_max) for _ in range(n_small)]
    rest += [0] * (n - 1 - len(rest))
    rng.shuffle(rest)
    return [cfg.index_large, *rest]


def plan_unindexed(cfg: SeedConfig, sizes: list[int]) -> set[int]:
    """Which non-empty memory collections are created without payload indexes."""
    rng = random.Random(f"{cfg.seed}:unindexed")
    candidates = [n for n, s in enumerate(sizes) if s > 0 and n != 0]
    rng.shuffle(candidates)
    return set(candidates[: cfg.unindexed])


def slug_for(n: int) -> str:
    return "bench_users" if n == USERS_COLL else f"bench_{n}"


def collection_for(n: int) -> str:
    return f"{PREFIX}users" if n == USERS_COLL else f"{PREFIX}{n}"


# ── payload generators (pure, no I/O) ────────────────────────────────────────


def make_item(cfg: SeedConfig, coll: int, i: int) -> tuple[str, dict[str, Any]]:
    """One memory point: (point_id, payload) with the keys QdrantStorage.upsert writes.

    The id is random (so Qdrant's id-ordered scroll is unrelated to created_at) and
    created_at is spread uniformly over the year before cfg.now. coll=USERS_COLL builds an
    L4 item for ctx_bench_users (project None, like ctx_users).
    """
    rng = random.Random(f"{cfg.seed}:item:{coll}:{i}")
    point_id = str(uuid.UUID(int=rng.getrandbits(128), version=4))
    is_users = coll == USERS_COLL
    n_users = 2 + coll % 4 if not is_users else 3  # several user_ids per collection
    user = USERS[(coll + rng.randrange(n_users)) % len(USERS)]
    created = cfg.now - timedelta(seconds=rng.randrange(365 * 24 * 3600))
    content = " ".join(rng.choices(WORDS, k=rng.randint(8, 70))).capitalize() + "."

    metadata: dict[str, Any] = {"confidence": round(rng.uniform(0.5, 1.0), 2),
                                "origin": _pick(rng, ORIGINS)}
    mtype = _pick(rng, TYPES)
    if mtype:
        metadata["type"] = mtype
    if mtype == "checkpoint":
        metadata["checkpoint_name"] = f"milestone-{rng.randrange(1000)}"
    if rng.random() < 0.08:
        files = rng.sample(["pyproject.toml", "README.md", "src/config.py", "Makefile"], 2)
        metadata["files"] = files
        # Real hash for pyproject.toml (stays fresh when run from the repo root),
        # wrong hashes for the rest (flagged possibly_stale by the server).
        metadata["file_hashes"] = {
            f: (_hash_file(f) if f == "pyproject.toml" and rng.random() < 0.5
                else f"{rng.getrandbits(64):016x}")
            for f in files
        }

    deprecated = rng.random() < 0.12
    payload: dict[str, Any] = {
        "user_id": user,
        "session_id": f"sess-{rng.randrange(200)}",
        "project": None if is_users else slug_for(coll),
        "content": content,
        "memory_layer": "L4" if is_users else _pick(rng, LAYERS),
        "importance": round(rng.random(), 2),
        "is_pinned": rng.random() < 0.04,
        "is_deprecated": deprecated,
        "metadata": metadata,
        "created_at": created.isoformat(),
    }
    if deprecated:  # added by QdrantStorage.deprecate
        payload["deprecated_at"] = (created + timedelta(days=rng.randint(1, 30))).isoformat()
        payload["deprecated_reason"] = "superseded"
    return point_id, payload


def _hash_file(path: str) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
    except OSError:
        return "0" * 16


def iter_items(cfg: SeedConfig, coll: int, size: int) -> Iterator[tuple[str, dict[str, Any]]]:
    for i in range(size):
        yield make_item(cfg, coll, i)


def make_chunk(cfg: SeedConfig, coll: int, i: int, files: list[tuple[str, str, int]]
               ) -> tuple[str, dict[str, Any]]:
    """One code-index point shaped like the indexer's payload, with 1-2 KB of content.
    `files` is the file layout from plan_files."""
    from src.core.index import chunk_point_id

    rng = random.Random(f"{cfg.seed}:chunk:{coll}:{i}")
    path, language, total, idx = _locate(files, i)
    slug = slug_for(coll)
    symbol = f"{rng.choice(WORDS)}_{rng.choice(WORDS)}"
    lines = [f"def {symbol}(self, request):"]
    target = rng.randint(1000, 2000)
    while sum(len(x) + 1 for x in lines) < target:
        a, b, c = rng.choice(WORDS), rng.choice(WORDS), rng.choice(WORDS)
        lines.append(f"    {a}_{rng.randrange(100)} = self.{b}.{c}(request, {rng.randrange(1000)})")
    content = "\n".join(lines) + "\n"
    start = idx * 40 + 1
    now = (cfg.now - timedelta(hours=rng.randrange(24 * 30))).isoformat()
    return chunk_point_id(slug, path, idx), {
        "user_id": USERS[coll % len(USERS)],
        "project": slug,
        "path": path,
        "abs_path": None,
        "file_hash": hashlib.sha256(path.encode()).hexdigest()[:16],
        "content_hash": hashlib.sha256(content.encode()).hexdigest()[:16],
        "content": content,
        "symbol": symbol,
        "kind": "chunk",
        "language": language,
        "line_start": start,
        "line_end": start + 39,
        "chunk_index": idx,
        "chunk_total": total,
        "indexed_at": now,
        "type": "code-index",
    }


def plan_files(cfg: SeedConfig, coll: int, n_chunks: int) -> list[tuple[str, str, int]]:
    """Split n_chunks into files of 1-12 chunks: [(path, language, chunk_total), ...]."""
    rng = random.Random(f"{cfg.seed}:files:{coll}")
    files: list[tuple[str, str, int]] = []
    left = n_chunks
    while left > 0:
        total = min(left, rng.randint(1, 12))
        lang = _pick(rng, LANGS)
        path = (f"{rng.choice(['src', 'tests', 'web/src', 'docs'])}/"
                f"{rng.choice(WORDS)}_{rng.randrange(40)}/{rng.choice(WORDS)}_{len(files)}."
                f"{EXT[lang]}")
        files.append((path, lang, total))
        left -= total
    return files


def _locate(files: list[tuple[str, str, int]], i: int) -> tuple[str, str, int, int]:
    for path, lang, total in files:
        if i < total:
            return path, lang, total, i
        i -= total
    raise IndexError(i)


def plan_relations(cfg: SeedConfig, sizes: list[int]) -> list[int]:
    """Relation rows per memory collection, proportional to size, summing to ~cfg.relations."""
    total = sum(sizes)
    if total == 0 or cfg.relations <= 0:
        return [0] * len(sizes)
    return [round(cfg.relations * s / total) if s >= 2 else 0 for s in sizes]


def make_relations(cfg: SeedConfig, coll: int, ids_users: list[tuple[str, str]], count: int
                   ) -> list[dict[str, Any]]:
    """`count` relation rows between items of one collection. Endpoints come from `ids_users`
    (the smallest point ids, i.e. the ones a dashboard id-ordered scan reaches)."""
    rng = random.Random(f"{cfg.seed}:rel:{coll}")
    out: list[dict[str, Any]] = []
    if len(ids_users) < 2:
        return out
    for _ in range(count):
        a, b = rng.sample(ids_users, 2)
        out.append({
            "id": str(uuid.UUID(int=rng.getrandbits(128), version=4)),
            "user_id": a[1],
            "source_item_id": a[0],
            "target_item_id": b[0],
            "relation_type": _pick(rng, RELATION_TYPES),
            "project": slug_for(coll),
            "metadata_": {"bench": True},
        })
    return out


def make_task(cfg: SeedConfig, i: int, projects: list[str]) -> dict[str, Any]:
    rng = random.Random(f"{cfg.seed}:task:{i}")
    created = cfg.now - timedelta(seconds=rng.randrange(365 * 24 * 3600))
    return {
        "id": str(uuid.UUID(int=rng.getrandbits(128), version=4)),
        "user_id": rng.choice(USERS),
        "title": f"{TASK_PREFIX}{' '.join(rng.choices(WORDS, k=rng.randint(3, 8))).capitalize()}",
        "description": " ".join(rng.choices(WORDS, k=rng.randint(10, 60))),
        "status": _pick(rng, TASK_STATUSES),
        "priority": rng.choice(["low", "medium", "high"]),
        "project": rng.choice(projects) if projects else None,
        "assignee": rng.choice([None, *USERS[2:5]]),
        "created_at": created,
        "updated_at": created + timedelta(hours=rng.randint(0, 24 * 20)),
    }


def make_brief(cfg: SeedConfig, i: int, projects: list[str]) -> dict[str, Any]:
    rng = random.Random(f"{cfg.seed}:brief:{i}")
    body = "\n".join(
        "- " + " ".join(rng.choices(WORDS, k=rng.randint(6, 16)))
        for _ in range(rng.randint(15, 30))
    )
    return {
        "id": str(uuid.UUID(int=rng.getrandbits(128), version=4)),
        "user_id": rng.choice(USERS[:3]),
        "project": rng.choice(projects) if projects else "bench_0",
        "slug": f"{BRIEF_SLUG_PREFIX}{i}",
        "title": f"{TASK_PREFIX}Brief {i}: {' '.join(rng.choices(WORDS, k=3))}",
        "assignee": rng.choice([None, *USERS[3:5]]),
        "status": BRIEF_STATUSES[i % len(BRIEF_STATUSES)],
        "body": body,
        "created_by": "bench",
    }


# ── I/O ──────────────────────────────────────────────────────────────────────


def _vectors(cfg: SeedConfig, coll: int, start: int, n: int, tag: str) -> Any:
    import numpy as np

    rng = np.random.default_rng([cfg.seed, coll + 1, start, 1 if tag == "idx" else 0])
    return rng.standard_normal((n, VECTOR_SIZE), dtype=np.float32)


async def _reset(client: Any, pg: Any) -> None:
    from sqlalchemy import text

    cols = [c.name for c in (await client.get_collections()).collections]
    dropped = [c for c in cols if BENCH_NAME_RE.match(c)]
    sem = asyncio.Semaphore(16)

    async def drop(name: str) -> None:
        async with sem:
            await client.delete_collection(name)

    await asyncio.gather(*(drop(c) for c in dropped))
    async with pg._session_factory() as session:  # noqa: SLF001
        rels = await session.execute(
            text("DELETE FROM memory_relations WHERE metadata @> CAST(:m AS jsonb)"),
            {"m": '{"bench": true}'},
        )
        tasks = await session.execute(
            text("DELETE FROM tasks WHERE title LIKE :p"), {"p": f"{TASK_PREFIX}%"}
        )
        briefs = await session.execute(
            text("DELETE FROM handoffs WHERE slug LIKE :p"), {"p": f"{BRIEF_SLUG_PREFIX}%"}
        )
        await session.commit()
    print(f"reset: dropped {len(dropped)} collections, {rels.rowcount} relation rows, "
          f"{tasks.rowcount} tasks, {briefs.rowcount} briefs")


async def _upload(storage: Any, points: list[Any], batch: int, workers: int = 2) -> None:
    sem = asyncio.Semaphore(workers)

    async def one(chunk: list[Any]) -> None:
        async with sem:
            await storage.upsert_points(chunk)

    await asyncio.gather(*(one(points[s:s + batch]) for s in range(0, len(points), batch)))


async def _create_without_payload_indexes(storage: Any) -> None:
    """Create a memory collection the way an old/unmigrated one looks: vectors only."""
    from qdrant_client.models import Distance, VectorParams

    names = [c.name for c in (await storage.client.get_collections()).collections]
    if storage.collection_name not in names:
        await storage.client.create_collection(
            collection_name=storage.collection_name,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
        )


async def _seed_memory(base: Any, cfg: SeedConfig, args: argparse.Namespace, n: int, size: int,
                       unindexed: bool) -> list[tuple[str, str]]:
    """Create + fill one memory collection; return (id, user) of its smallest ids."""
    from qdrant_client.models import PointStruct

    storage = base.scoped(collection_for(n))
    if unindexed:
        await _create_without_payload_indexes(storage)
    else:
        await storage.init_collection()  # same call prod uses: vectors + payload indexes
    for start in range(0, size, args.chunk):
        m = min(args.chunk, size - start)
        vecs = _vectors(cfg, n, start, m, "mem")
        points = []
        for k in range(m):
            pid, payload = make_item(cfg, n, start + k)
            points.append(PointStruct(id=pid, vector=vecs[k].tolist(), payload=payload))
        await _upload(storage, points, args.batch)
    ids = sorted((pid, p["user_id"]) for pid, p in iter_items(cfg, n, size))
    return ids[:800]


async def _seed_index(base: Any, cfg: SeedConfig, args: argparse.Namespace, n: int, size: int
                      ) -> None:
    from qdrant_client.models import PointStruct

    from src.core.index import INDEX_PAYLOAD_SCHEMA

    storage = base.scoped(f"{collection_for(n)}__index")
    await storage.init_collection()
    await storage.ensure_payload_indexes(INDEX_PAYLOAD_SCHEMA)
    files = plan_files(cfg, n, size)
    for start in range(0, size, args.chunk):
        m = min(args.chunk, size - start)
        vecs = _vectors(cfg, n, start, m, "idx")
        pts = []
        for j in range(m):
            pid, payload = make_chunk(cfg, n, start + j, files)
            pts.append(PointStruct(id=pid, vector=vecs[j].tolist(), payload=payload))
        await _upload(storage, pts, args.batch)


async def _seed_postgres(pg: Any, cfg: SeedConfig, rels: list[dict[str, Any]],
                         projects: list[str]) -> tuple[int, int]:
    from sqlalchemy.dialects.postgresql import insert

    from src.models.handoff import Handoff
    from src.storage.postgres import MemoryRelationRow, TaskRow

    tasks = [make_task(cfg, i, projects) for i in range(cfg.tasks)]
    async with pg._session_factory() as session:  # noqa: SLF001
        for lo in range(0, len(rels), 1000):
            await session.execute(
                insert(MemoryRelationRow).values(rels[lo:lo + 1000]).on_conflict_do_nothing()
            )
        for lo in range(0, len(tasks), 1000):
            await session.execute(
                insert(TaskRow).values(tasks[lo:lo + 1000]).on_conflict_do_nothing()
            )
        await session.commit()
    made = 0
    for i in range(cfg.briefs):
        try:
            await pg.handoff_create(Handoff(**make_brief(cfg, i, projects)))
            made += 1
        except ValueError:  # already seeded (idempotent re-run)
            pass
    return len(rels), len(tasks)


async def seed(cfg: SeedConfig, args: argparse.Namespace) -> None:
    from qdrant_client import AsyncQdrantClient

    from src.storage.postgres import PostgresStorage
    from src.storage.qdrant import QdrantStorage

    base = QdrantStorage(host=args.qdrant_host, port=args.qdrant_port)
    # QdrantStorage's default 5 s client timeout is too short for 250 x 1536-float batches
    # under concurrency; scoped() views share this client.
    await base.client.close()
    base._client = AsyncQdrantClient(  # noqa: SLF001
        host=args.qdrant_host, port=args.qdrant_port, timeout=args.timeout)
    pg = PostgresStorage(
        dsn=(f"postgresql+asyncpg://{args.pg_user}:{args.pg_password}@{args.pg_host}:"
             f"{args.pg_port}/{args.pg_db}")
    )
    t0 = time.monotonic()
    try:
        await pg.connect()
        if args.reset:
            await _reset(base.client, pg)
        sizes = plan_sizes(cfg)
        isizes = plan_index_sizes(cfg)
        unindexed = plan_unindexed(cfg, sizes)
        jobs: list[tuple[str, int, int]] = [("mem", n, s) for n, s in enumerate(sizes)]
        if cfg.users_collection:
            jobs.append(("mem", USERS_COLL, cfg.users_size))
        jobs += [("idx", n, s) for n, s in enumerate(isizes)]
        print(f"seeding {sum(1 for j in jobs if j[0] == 'mem')} memory collections "
              f"({sum(sizes) + (cfg.users_size if cfg.users_collection else 0)} points, "
              f"{sum(1 for s in sizes if s == 0)} empty, {len(unindexed)} without payload "
              f"indexes) + {len(isizes)} index twins ({sum(isizes)} chunks), seed={cfg.seed}, "
              f"concurrency={args.concurrency}", flush=True)

        sem = asyncio.Semaphore(args.concurrency)
        done = 0
        smallest_ids: dict[int, list[tuple[str, str]]] = {}

        async def run(kind: str, n: int, size: int) -> None:
            nonlocal done
            async with sem:
                if kind == "mem":
                    smallest_ids[n] = await _seed_memory(base, cfg, args, n, size, n in unindexed)
                else:
                    await _seed_index(base, cfg, args, n, size)
            done += 1
            if size >= 1000 or done % 50 == 0 or done == len(jobs):
                print(f"  [{time.monotonic() - t0:5.0f}s] {done}/{len(jobs)} "
                      f"{collection_for(n)}{'__index' if kind == 'idx' else ''} ({size})",
                      flush=True)

        # largest first so the long uploads overlap with the swarm of tiny collections
        order = sorted(jobs, key=lambda j: -j[2])
        await asyncio.gather(*(run(*j) for j in order))

        counts = plan_relations(cfg, sizes)
        rels: list[dict[str, Any]] = []
        for n, count in enumerate(counts):
            rels += make_relations(cfg, n, smallest_ids.get(n, []), count)
        projects = [slug_for(n) for n, s in enumerate(sizes) if s > 0]
        n_rel, n_task = await _seed_postgres(pg, cfg, rels, projects)
        print(f"postgres: {n_rel} relations, {n_task} tasks, {cfg.briefs} briefs")
    finally:
        await base.close()
        await pg.close()
    print(f"done in {time.monotonic() - t0:.0f}s")


def parse_args(argv: list[str] | None = None) -> tuple[SeedConfig, argparse.Namespace]:
    d = SeedConfig()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--seed", type=int, default=d.seed)
    p.add_argument("--collections", type=int, default=d.collections,
                   help="numbered memory collections (each also gets an __index twin)")
    p.add_argument("--large", type=int, default=d.large, help="size of the one large collection")
    p.add_argument("--medium-count", type=int, default=d.medium_count)
    p.add_argument("--medium-min", type=int, default=d.medium_min)
    p.add_argument("--medium-max", type=int, default=d.medium_max)
    p.add_argument("--small-max", type=int, default=d.small_max)
    p.add_argument("--empty-frac", type=float, default=d.empty_frac,
                   help="share of ALL collections (memory + index twins) that have 0 points")
    p.add_argument("--memory-empty-frac", type=float, default=None,
                   help="share of the memory collections that are empty (overrides the "
                        "empty-frac derivation)")
    p.add_argument("--users-collection", action=argparse.BooleanOptionalAction,
                   default=d.users_collection, help="also create ctx_bench_users (L4)")
    p.add_argument("--users-size", type=int, default=d.users_size)
    p.add_argument("--unindexed", type=int, default=d.unindexed,
                   help="non-empty collections created without payload indexes")
    p.add_argument("--index-sizes", default=None,
                   help="comma-separated chunk counts, one index twin each (overrides the plan)")
    p.add_argument("--index-large", type=int, default=d.index_large)
    p.add_argument("--index-medium-count", type=int, default=d.index_medium_count)
    p.add_argument("--index-small-count", type=int, default=d.index_small_count)
    p.add_argument("--tasks", type=int, default=d.tasks)
    p.add_argument("--relations", type=int, default=d.relations, help="relation rows in total")
    p.add_argument("--briefs", type=int, default=d.briefs)
    p.add_argument("--reset", action="store_true",
                   help="first drop ctx_bench_* collections and the bench Postgres rows")
    # Connection flags default from the environment (BENCH_* first, then the server's own
    # QDRANT_*/POSTGRES_* variables), so every developer points them at their own stack.
    p.add_argument("--qdrant-host", default=_env("BENCH_QDRANT_HOST", "QDRANT_HOST", "localhost"))
    p.add_argument("--qdrant-port", type=int,
                   default=int(_env("BENCH_QDRANT_PORT", "QDRANT_PORT", "6333")))
    p.add_argument("--pg-host", default=_env("BENCH_PG_HOST", "POSTGRES_HOST", "localhost"))
    p.add_argument("--pg-port", type=int,
                   default=int(_env("BENCH_PG_PORT", "POSTGRES_PORT", "5432")))
    p.add_argument("--pg-db", default=_env("BENCH_PG_DB", "POSTGRES_DB", "context_engine"))
    p.add_argument("--pg-user", default=_env("BENCH_PG_USER", "POSTGRES_USER", "context_engine"))
    p.add_argument("--pg-password",
                   default=_env("BENCH_PG_PASSWORD", "POSTGRES_PASSWORD", "context_engine"))
    p.add_argument("--concurrency", type=int, default=6, help="collections seeded at once")
    p.add_argument("--timeout", type=float, default=300.0, help="Qdrant request timeout (s)")
    p.add_argument("--chunk", type=int, default=2000, help="points generated per round")
    p.add_argument("--batch", type=int, default=250, help="points per upsert request")
    a = p.parse_args(argv)
    a.qdrant_host = require_local(a.qdrant_host, "--qdrant-host")
    a.pg_host = require_local(a.pg_host, "--pg-host")
    cfg = replace(
        d, seed=a.seed, collections=a.collections, large=a.large, medium_count=a.medium_count,
        medium_min=a.medium_min, medium_max=a.medium_max, small_max=a.small_max,
        empty_frac=a.empty_frac, memory_empty_frac=a.memory_empty_frac,
        users_collection=a.users_collection, users_size=a.users_size,
        unindexed=a.unindexed,
        index_sizes=(tuple(int(x) for x in a.index_sizes.split(",") if x)
                     if a.index_sizes is not None else None),
        index_large=a.index_large, index_medium_count=a.index_medium_count,
        index_small_count=a.index_small_count, tasks=a.tasks, relations=a.relations,
        briefs=a.briefs,
    )
    return cfg, a


def main() -> None:
    try:
        cfg, args = parse_args()
    except NotLocalError as exc:
        sys.exit(f"error: {exc}")
    asyncio.run(seed(cfg, args))


if __name__ == "__main__":
    main()
