# Only writes create a Qdrant collection

Branch `fix/no-create-on-read`. Production had 673 collections, 370 of them empty
(`ctx_tmp*`, `*_fl3_<role>`, `rv*`, `smoke*`, empty `*__index` twins), because every
MCP call carrying `project` created its collection first, reads included.

## The rules now

1. **Routing never creates.** `ProjectManager` (`get_storage`, `get_storage_for`,
   `get_l4_storage`, `get_index_storage`) returns a `QdrantStorage` for the slug. On a
   cache miss it checks `collection_exists`: if the collection exists and
   `QDRANT_BUILD_INDEXES_ON_EXISTING=true`, its payload indexes are ensured (idempotent,
   `wait=false`); by default (the setting off) nothing is created on an existing
   collection, indexes included; if the collection does not exist, it returns an
   un-created view.
2. **Reads of a missing collection are empty.** `QdrantStorage` read methods (`search`,
   `query_dense`, `list_items`, `count_items`, `collection_stats`, `get_by_id`,
   `get_item`, `get_vector`, `retrieve_points`, `scroll_by_conditions`, `text_search`,
   `scan_all_items`) catch Qdrant's collection-not-found 404 and return empty / zero /
   `None`. The match is narrow (`is_missing_collection`): status 404 AND a body naming a
   collection that doesn't exist. A 404 for a missing point, a 400, a 500 or a
   connection error still raises.
3. **Inserting points creates.** `upsert`, `upsert_points` and `skill_upsert` run
   through `_write`: on collection-not-found they call `init_collection()` (a NEW collection
   with its payload indexes; the index twin `ctx_<slug>__index` gets the index schema) and retry
   once. This also recreates a collection deleted under a running server.
4. **Everything else never creates.** `set_payload`, `deprecate`, `undeprecate`,
   `set_pinned`, `touch`, `delete`, `hard_delete`, `delete_by_user`,
   `delete_by_conditions` against a missing collection are a no-op. The service layer
   already looks the item up first (`get_by_id` -> `None`), so callers see the same
   "not found" as for a missing item.
5. **Postgres-only tools skip Qdrant routing entirely** (`_dispatch_no_qdrant`, answered
   before `_get_services`): `context_task_*`, `context_usage`, `context_score`,
   `context_skill_get`, `context_skill_list` (and, as before, `context_get_project`,
   `context_handoff_*`, `context_message_*`).
6. `context_set_project` is an explicit write: it calls `init_collection()`.
7. `docker-compose.yml` and `docker-compose.local.yml` pin `qdrant/qdrant:v1.17.1`.

Left as is: `main.py` / `http_server.py` startup still `init_collection()` the one
default collection `ctx_default` (once per process, not per request). It creates the
collection, with its payload indexes, only if it does not exist; an existing
`ctx_default` gets no index unless `QDRANT_BUILD_INDEXES_ON_EXISTING=true` (see
`payload-index-backfill.md`).

## What a caller sees when the collection is missing: before and after

"Before" = the call first **created** the collection (and its payload indexes), then ran
against the now-empty collection. So the *response* was the empty-collection response and
a collection was left behind. "After" = the same response, nothing created. Where the
response changes, it is stated.

### MCP tools

| Tool | Before (missing collection) | After |
|---|---|---|
| `context_brief` | Created `ctx_<slug>`; empty brief | Same brief, nothing created |
| `context_pack` | Created `ctx_<slug>`; empty pack | Same, nothing created. Index hits only if `__index` exists (it never created it) |
| `context_retrieve` | Created collection; `context_items: []` + `diagnostics` (hint "no memories ... store facts first") | Same, nothing created. `diagnostics.reason` added: `no collection for project X; nothing stored yet` |
| `context_list` | Created; `items: [], count: 0` | Same, nothing created |
| `context_get` | Created; `{error: "Item '<id>' not found"}` | Same error, nothing created |
| `context_related` | Created; `relations: [], items: {}, count: 0` | Same, nothing created |
| `context_visualize` | Created; empty graph | Same, nothing created |
| `context_alternatives` | Created; `groups: [], count: 0` | Same, nothing created |
| `context_gc_stats` | Created; all counts 0 | Same, nothing created |
| `context_index_search` | Created `ctx_<slug>` AND `ctx_<slug>__index`; `hits: [], count: 0` | Same response, nothing created |
| `context_index_status` | Created both collections; `files: 0, chunks: 0, last_indexed_at: null, stale_files: [], missing_files: []` ("not indexed") | Same response, nothing created |
| `context_consolidate` | Created; stats with 0 clusters | Same, nothing created |
| `context_skill_find` | Created; `skills: [], count: 0` | Same, nothing created |
| `context_skill_get` | Created `ctx_<slug>`; Postgres lookup (`{error: "Skill ... not found"}` or the skill) | Postgres lookup only; same output; no Qdrant |
| `context_skill_list` | Created; Postgres list | Postgres list only; same output; no Qdrant |
| `context_skill_delete` | Created; `{error: "Skill ... not found"}` or deleted | Same output. Deleting a skill whose collection is gone no longer fails or recreates: the embedding deprecate is a no-op |
| `context_task_add` / `_list` / `_update` | Created `ctx_<slug>` when `project` given; Postgres result | Postgres only; same result; no Qdrant |
| `context_usage` | Created `ctx_<slug>` when `project` given; Postgres stats | Postgres only; same result |
| `context_score` | Created collection for the routed project; pure compute | No Qdrant; same result |
| `context_deprecate` | Created; `ValueError` "Item '<id>' not found for user ..." | Same error, nothing created |
| `context_relate` | Created; same endpoint-not-found error as for a missing item | Same error, nothing created |
| `context_unrelate` | Created; `{deleted: false}` (relations live in Postgres) | Same, nothing created |
| `context_store` L2/L3 | Created on call, stored | Created on the first point (with payload indexes); same result |
| `context_store` L4 | Created `ctx_<slug>` AND `ctx_users`; stored in `ctx_users` | Creates `ctx_users` only (on first L4 point); project collection not created |
| `context_store` L1 | Created `ctx_<slug>` although L1 lives in Redis | Nothing created (Redis only) |
| `context_checkpoint` | Created; stored | Created on the first point, same result |
| `context_ingest` | Created; stored | Created on the first chunk, same result |
| `context_summarize` | Created; scheduled; the summary is an L2 store | Collection created when the summary point is written, same result |
| `context_set_project` | Created; returns slug + collection | Unchanged: creates (explicit write) |
| `context_get_project` | No Qdrant | Unchanged |
| `context_index` | Created `ctx_<slug>` and `ctx_<slug>__index`; indexed | `__index` created with the index payload schema when the first chunk is written. `ctx_<slug>` not created. An index run that finds no files now leaves no collection (was: an empty one) |
| `context_index_push` | As `context_index` | Same as above |
| `context_index_remove` | Created both; `chunks_deleted: 0` | Same response, nothing created |
| `context_handoff_*`, `context_message_*` | No Qdrant | Unchanged |

If the collection was deleted **while the server runs** (cached storage): before, the
next `context_store`/`checkpoint`/`ingest`/`index_push` failed with Qdrant's 404 until a
restart, and reads failed too. After, writes recreate it and succeed; reads return empty.

### MCP resources and prompts

| Surface | Before | After |
|---|---|---|
| `context://brief`, prompt `session-start` | Routed -> created `ctx_<slug>`; empty brief | Same brief, nothing created |
| prompt `pack-context` | Created `ctx_<slug>`; empty pack | Same, nothing created |
| `context://projects` | Lists existing collections (never created) | Unchanged |

### HTTP routes (`/capture`, `/index/*`) and REST `/v1`

| Route | Before (missing collection) | After |
|---|---|---|
| `POST /capture` | Created; stored | Created on the first point (L2/L3/L4 as for `context_store`); same JSON. L1 captures create nothing |
| `POST /index/diff` | Created `__index` twin; `{changed: <all>, removed: [], unchanged: 0}` | Same JSON, nothing created. (This one is a read, so it is not in the write list.) |
| `POST /index/files` | Created twin; indexed | Twin created on first chunk, with the index schema; same JSON. `prune` only: nothing created, `chunks_pruned: 0` |
| `GET /index/script`, `/index/install`, `/health` | No Qdrant | Unchanged |
| `POST /v1/ingest` | Created; stored | Created on the first chunk; same JSON |
| `POST /v1/retrieve`, `/v1/memory/retrieve` | Created; empty result | Same result, nothing created |
| `POST /v1/memory/store` | Created; stored | Created on the first point; same JSON |
| `POST /v1/memory/summarize` | Created; summary stored | Created when the summary point is written |
| `POST /v1/sources/deprecate` | Created; `deprecated: 0` | Same, nothing created |
| `POST` / `DELETE /v1/projects/{slug}/index` | Created twin (+ `ctx_<slug>`) | Push creates the twin on the first chunk; remove creates nothing |
| `DELETE /v1/users/{user_id}` | Created `ctx_users` first (via `get_l4_storage`) | Nothing created; erasure sweeps existing collections as before |
| `/v1/handoffs*`, `/v1/health` | No Qdrant | Unchanged |

## Not touched

`src/transports/mcp/dashboard/`, `src/storage/postgres.py`, `web/`, `scripts/`. The GC,
consolidation and observer daemons list the collections that exist and work on each with
`scoped()`; a collection deleted mid-sweep now reads as empty instead of raising.
