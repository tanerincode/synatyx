# Payload index backfill (runbook)

Why: the dashboard and the memory tools filter and sort on payload fields. A
filter on a field with no payload index is a full scan, and a `facet` on it
fails outright. New collections get their indexes when they are created; this
runbook brings the **existing** collections up to the same set, including the
ones that have no indexes at all.

What gets created (only what is missing, never altering an existing index):

| Collection | Schema | Fields |
|---|---|---|
| memory (`ctx_<slug>`, `ctx_users`) | `MEMORY_PAYLOAD_SCHEMA` | `user_id`, `memory_layer`, `project`, `session_id`, `type`, `metadata.origin`, `metadata.type` (keyword); `is_deprecated`, `is_pinned` (bool); `created_at` (datetime); `importance` (float) |
| code/doc index (`ctx_<slug>__index`) | `INDEX_PAYLOAD_SCHEMA` | `user_id`, `path`, `symbol`, `language` (keyword), `chunk_index` (integer), `content` (full-text) |

A full-text index on memory `content` is **opt-in** (`--with-content-text`, or
`QDRANT_CONTENT_TEXT_INDEX=true` for newly created collections).

Empty collections are skipped; they get the indexes on their first write.

## 0. Before you start

When to run it: **before or after the deploy**. By default (`QDRANT_BUILD_INDEXES_ON_EXISTING`
unset or `false`) the app builds **no** payload index on a collection that already
exists, not on startup, not on the first request that touches it, not on a write:
an index build on a big collection is heavy and maps memory, so it is left to this
script, run on purpose. Only a collection the app itself creates (a new project, or
one re-created after it was deleted) gets the full schema, with `wait=false`. The
app logs which mode is active once at startup (`payload indexes on EXISTING
collections: OFF/ON`). Setting `QDRANT_BUILD_INDEXES_ON_EXISTING=true` restores the
old behaviour (ensure the full schema, `wait=false`, the first time an existing
collection is touched); leave it off while the old collections are being backfilled.
Until a collection is backfilled the dashboard still answers on it, only slower
(`/items` reports `order_mode: "scan"`). This script ignores the setting: it is the
deliberate path, and it waits for each build (`wait=true`) and verifies it.

1. **Take a snapshot** (Qdrant keeps working while it runs). In production Qdrant is
   **not published on the host** (`docker-compose.yml` gives the `qdrant` service no
   `ports`), so `curl http://localhost:6333` does not work there. Run the call from
   inside the compose network, through the app container:
   ```bash
   # one collection
   docker compose exec -T synatyx-mcp python -c "import httpx; print(httpx.post('http://qdrant:6333/collections/ctx_synatyx/snapshots', timeout=None).json())"
   # or all of them at once: a full storage snapshot
   docker compose exec -T synatyx-mcp python -c "import httpx; print(httpx.post('http://qdrant:6333/snapshots', timeout=None).json())"
   ```
   Snapshots are written inside the Qdrant container's `/qdrant/snapshots`, which is
   **not in a volume** (only `/qdrant/storage` is). Any container recreate discards
   them, including the `docker compose up -d` that applies the `qdrant/qdrant:v1.17.1`
   pin. **Copy them off the container before any recreate:**
   ```bash
   docker cp context_engine_qdrant:/qdrant/snapshots /root/qdrant-snapshots-$(date +%Y%m%d)
   ```
2. Pick a quiet moment. Index builds run in the background of the Qdrant
   process and compete with searches for CPU and disk.

## 1. Dry run (changes nothing)

```bash
docker compose exec -T synatyx-mcp python scripts/ensure_payload_indexes.py
```

For every collection it prints the point count, the indexes present, how many
are missing and what it **would** create, then totals:

```
ctx_demo_half: 3 points | present: user_id | missing: 9
    would create: memory_layer:keyword, is_deprecated:bool, ...
    CONFLICT created_at: indexed as keyword, schema wants datetime (left untouched)
ctx_demo_empty: 0 points, skipped (indexes are created on its first write)

4 collections: 3 with points, 1 empty (skipped), 3 need indexes (26 to create), 1 conflicts
DRY RUN: nothing changed. 26 index(es) would be created; re-run with --apply.
```

Exit codes (the same for the dry run and `--apply`):

| Code | Meaning |
|---|---|
| `0` | fine / nothing to do / everything created |
| `1` | stopped on an error (could not connect, or an index failed to create or verify) |
| `2` | **conflicts** were found: the rest is still created under `--apply`, but the conflicting indexes are left untouched and listed in a closing `CONFLICTS left untouched` summary |

A **CONFLICT** means a field is already indexed with a different type than the
schema wants (for example `created_at` as `keyword`). The script never changes
an existing index: Qdrant would silently replace it, and a different index type
changes what filters on that field can do. Decide per case; the fix is to drop
that one index by hand (`DELETE /collections/<name>/index/<field>`) and re-run.

Options: `--only <collection>` (repeatable) to limit the run, `--qdrant-url`
(default is the app's `QDRANT_HOST`/`QDRANT_PORT`), `--with-content-text`,
`--limit N` (see section 2).

## 2. Apply

Try one small collection first:

```bash
docker compose exec -T synatyx-mcp python scripts/ensure_payload_indexes.py --apply --only ctx_synatyx
```

Then work through the rest **in batches**, not all at once:

```bash
docker compose exec -T synatyx-mcp python scripts/ensure_payload_indexes.py --apply --limit 50
```

`--limit N` processes at most N collections that still need work, in sorted name
order; collections that are already complete (or only have conflicts, or are empty)
are skipped and do not count. After each collection it prints
`[k/N] <name>: created C, verified (remaining R)`, and the run ends with
`done X, remaining Y`. Run the same command again for the next N until it says
`remaining 0`. Without `--limit` it does everything in one go.

**Between batches, check Qdrant's memory maps** (index builds map memory; the kernel
limit is `vm.max_map_count`). Measured cost: about **35 maps per index** and about
**178 per memory collection**, so a batch of 50 adds roughly **9k maps**. On the host:

```bash
sysctl vm.max_map_count          # the limit
CID=$(docker compose ps -q qdrant); for p in $(docker top $CID -o pid | tail -n +2); do echo "$p $(cat /proc/$p/comm) $(wc -l < /proc/$p/maps)"; done
```

The loop prints `pid command maps` for each process in the Qdrant container. Take a
reading before the first batch and after every batch. **Stop** if a batch added more
than about **18k** maps (twice the expectation), or if the total passes **70%** of
`vm.max_map_count`: wait for it to settle (or raise the limit deliberately) before the
next batch; do not keep going.

- One collection at a time, one field at a time, each waiting until Qdrant
  reports the index built (`wait=true`).
- `--pause 2` (default): seconds to wait between collections that needed work.
  Raise it on a busy server (`--pause 10`).
- After each collection it re-reads `payload_schema` and checks every created
  field is there with the right type.
- It **stops at the first error** and says where: collection, field, the error,
  how many collections / indexes were done, and `done X, remaining Y`. Nothing is rolled back (indexes
  already created are valid). Fix the cause and run the same command again: it
  only creates what is still missing.
- `--timeout 600` is the per-call limit in seconds.
- Exit codes as in the table above. With conflicts it still creates everything
  else, ends with a `CONFLICTS left untouched (N)` list and exits `2`, so a
  conflict cannot be missed.

## 3. What to watch

- `docker stats` on the Qdrant container: CPU and memory while it runs.
- `docker compose logs -f qdrant`: errors during index builds.
- The script's own `[n/total] <collection>: created k, verified` lines.
- The dashboard stays usable; filters on a field get faster as soon as that
  field's index exists.

## 4. Verify afterwards

Re-run the dry run; it should report nothing missing (and `0` conflicts):

```bash
docker compose exec -T synatyx-mcp python scripts/ensure_payload_indexes.py
# ... 0 need indexes (0 to create), 0 conflicts
```

Or check one collection's schema directly, the same data the script reads:

```bash
docker compose exec -T synatyx-mcp python -c "import httpx; print(sorted(httpx.get('http://qdrant:6333/collections/ctx_synatyx').json()['result']['payload_schema']))"
```

Every field in the table above should be listed with a `points` count that
matches the collection's points (for `created_at`, `importance`, `is_pinned`
points without that field are simply not counted).

## 5. Cost

Scalar indexes (`keyword`, `bool`, `integer`, `float`, `datetime`) on about 50k
points are small: tens of MB at most per collection in total, and a few seconds
to build each. They are the point of this change.

The **full-text index on `content`** is a different order of magnitude: it
stores every token of every memory. It is bigger in RAM/disk and slower to
build, and the dashboard does not need it today, which is why it is opt-in
(`--with-content-text`). Add it deliberately, one collection first
(`--only`), and watch memory.

## Notes

- `created_at` is stored as `datetime.isoformat()`. Older points may carry **no
  UTC offset** (naive). Checked on Qdrant 1.17.1: the datetime index accepts both
  forms and reads a naive value as **UTC**, so sorting (`order_by created_at`) and
  range filters treat the two forms consistently.
- If an index fails to create while the app is running (`init_collection`, or the
  first use of a collection), the app logs it at ERROR with the collection,
  field and schema, and keeps running without that index. This script is the
  repair.
