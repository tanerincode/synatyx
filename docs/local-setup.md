# Running Synatyx Locally

## Prerequisites

| Tool | Version | Notes |
|---|---|---|
| Docker | 24+ | With Docker Compose v2 |
| Python | 3.12+ | |
| uv | latest | `pip install uv` |
| Dev environment | locked | Set it up with `uv sync --all-extras --frozen` so ruff, mypy and redis match `uv.lock` |
| OpenAI API Key | — | For embeddings + LLM summarization |

---

## 1. Clone & configure

```bash
git clone https://github.com/tanerincode/synatyx.git
cd synatyx
cp .env.example .env
```

Open `.env` and set at minimum:

```env
EMBEDDING_OPENAI_API_KEY=sk-...
RUN_MODE=mcp
```

> **Embedding model** is configured via `EMBEDDING_MODEL` (provider-agnostic).
> Default: `text-embedding-3-small` (OpenAI). For local/free: set `EMBEDDING_PROVIDER=sentence-transformers` and `EMBEDDING_MODEL=all-MiniLM-L6-v2`.

---

## 2. Start everything (recommended)

```bash
make
```

This starts all services (Qdrant, Redis, Postgres, runs migrations, starts Synatyx) and tails the logs. That's it.

---

## 2a. Manual / local dev

Start infrastructure only:

```bash
make up
```

---

## 5. Connect your IDE

> **Auth:** If `AUTH_ADMIN_KEY` is set in `.env`, every client must send that key
> in the `X-Auth-Key` header (configurable via `AUTH_HEADER_NAME`) or as
> `Authorization: Bearer <key>`. Leave `AUTH_ADMIN_KEY` empty to disable auth.
> `/health` is always public.

> **Transports:** the modern **streamable-HTTP** endpoint is `/mcp` — stateless,
> so deploy restarts never strand a client on a dead session. The legacy SSE
> endpoint `/mcp/sse` is still served for older clients but is deprecated.

### Augment Code

Add to your Augment MCP settings:

```json
{
  "mcpServers": {
    "synatyx": {
      "url": "http://localhost:9000/mcp",
      "headers": { "X-Auth-Key": "your-admin-key" }
    }
  }
}
```

### Cursor

Add to `.cursor/mcp.json` in your project root:

```json
{
  "mcpServers": {
    "synatyx": {
      "url": "http://localhost:9000/mcp",
      "headers": { "X-Auth-Key": "your-admin-key" }
    }
  }
}
```

### Claude Desktop

Add to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "synatyx": {
      "url": "http://localhost:9000/mcp"
    }
  }
}
```

> Older clients that only speak SSE can keep using
> `"url": "http://localhost:9000/mcp/sse"` with `"type": "sse"`.

---

## 6. Available MCP tools

→ **[Full MCP Tools Reference](mcp-tools.md)**

| Category | Tool | What it does |
|---|---|---|
| **Project** | `context_set_project` | Activate a project — all ops scoped to `ctx_<slug>` |
| | `context_get_project` | Get active project or detect from workspace folder |
| **Memory** | `context_store` | Save a fact, decision, or note to memory |
| | `context_retrieve` | Hybrid semantic search across all memory layers |
| | `context_summarize` | Compress L1 working memory → L2 episodic vector |
| | `context_score` | Re-rank a list of items by relevance to a query |
| **Knowledge** | `context_checkpoint` | Save a named, pinned snapshot (importance = 1.0) |
| | `context_deprecate` | Mark an item as superseded (never deleted) |
| | `context_list` | Browse stored items without vector search |
| | `context_ingest` | Parse any file or URL and store as chunks |
| **Tasks** | `context_task_add` | Add a task to remember for later |
| | `context_task_list` | List tasks by status, priority, project |
| | `context_task_update` | Update status, priority, or description |
| **Handoffs** | `context_handoff_create` | Create a versioned brief for another agent or session |
| | `context_handoff_get` | Fetch a handoff with its body and latest reports |
| | `context_handoff_list` | List handoffs by project, assignee, status (no body) |
| | `context_handoff_update` | Edit body, title, status or assignee |
| | `context_handoff_report` | Append a progress report, optionally moving status |
| | `context_handoff_mine` | List your open handoffs |
| **Messages** | `context_message_send` | Leave a message for another person's Kai (delivered in their next brief) |
| | `context_message_reply` | Reply to a message; one level of threading |
| | `context_message_list` | Re-read your inbox or sent messages |
| **Skills** | `context_skill_store` | Save an agent skill definition (PG + Qdrant L3) |
| | `context_skill_find` | RAG search for the best matching skill |
| | `context_skill_get` | Fetch a skill by name or slug |
| | `context_skill_list` | List all stored skills |
| | `context_skill_delete` | Remove a skill + deprecate its embedding |

---

## 7. Verify everything works

```bash
python - <<'EOF'
import asyncio
from src.config import settings
from src.storage.qdrant import QdrantStorage
from src.storage.redis import RedisStorage

async def check():
    r = RedisStorage(url=settings.redis.url)
    print("Redis:", await r.ping())
    q = QdrantStorage(host=settings.qdrant.host, port=settings.qdrant.port, collection_name=settings.qdrant.collection_name)
    print("Qdrant:", await q.ping())

asyncio.run(check())
EOF
```

Expected output:
```
Redis: True
Qdrant: True
```

---

## 8. Makefile reference

| Command | What it does |
|---|---|
| `make` / `make run` | Start all services + tail synatyx logs |
| `make up` | Start all services detached |
| `make down` | Stop and remove containers |
| `make restart` | Down then up |
| `make logs` | Tail synatyx logs |
| `make migrate` | Run Alembic migrations inside Docker |
| `make build` | Rebuild Docker images |
| `make install` | Create venv + install deps |
| `make mcp` | Run MCP stdio server locally |
| `make dev` | Run GraphQL server locally |
| `make lint` | Run ruff linter |
| `make format` | Run ruff formatter |
| `make typecheck` | Run mypy |
| `make test` | Run pytest (integration tests skip when Postgres is unreachable) |
| `make test-integration` | Run only `tests/integration` against a real Postgres |
| `make check` | lint + typecheck + test |

**Integration tests.** `tests/integration` runs the handoff and message storage and the Alembic
migrations against a real Postgres. It creates a scratch database `synatyx_it_<pid>_*` on
the server named by `SYNATYX_IT_DATABASE_URL` (default
`postgresql://context_engine:context_engine@localhost:5432/context_engine`, the
`docker-compose.local.yml` Postgres) and drops it afterwards; your own data is untouched.
If the server is unreachable every test skips.

`tests/integration/test_qdrant_no_create.py` checks the collection-creation rules against a real
Qdrant. It creates and deletes `ctx_w3it_*` collections, so it runs only when
`SYNATYX_IT_QDRANT_URL` is set explicitly (e.g. `http://localhost:26333`, a throwaway container);
unset, it skips, so it never touches a Qdrant someone else is using.

---

## Dashboard benchmark

`scripts/bench_seed.py` and `scripts/bench_dashboard.py` give the dashboard API a
repeatable, production-shaped load so a change can show its before/after numbers. Both
scripts refuse any host that is not `localhost`/`127.0.0.1`, and `--reset` only touches
`ctx_bench_*` collections and its own tagged Postgres rows.

Shape of the default seed (production has many collections, mostly empty; the cost is their
count, not their size): 673 collections, 370 of them empty. 336 memory collections
`ctx_bench_<n>` plus `ctx_bench_users` (largest 3,800 points, five of 900-2,500, the rest
under 300; ten created without payload indexes), 336 `__index` twins (largest 39k chunks of
1-2 KB, four of 5k-13k, mostly empty), ~870 tasks, ~2,800 `memory_relations`, a few briefs.
Vectors are random 1536-dim (no embedder or OpenAI calls); `created_at` is spread over a
year and unrelated to point id order. `--seed` makes it deterministic, size flags
(`--collections`, `--large`, `--empty-frac`, `--index-sizes`, ...) reshape it.

```bash
# 1. a throwaway stack on its own ports (use this if 6333/5432/6379 are taken)
docker compose -p synatyx-bench -f scripts/bench/docker-compose.bench.yml up -d
export QDRANT_PORT=16333 POSTGRES_PORT=15432 REDIS_URL=redis://localhost:16379
.venv/bin/alembic upgrade head

# 2. seed (about 150k vectors; allow several minutes)
.venv/bin/python scripts/bench_seed.py --reset --qdrant-port 16333 --pg-port 15432

# 3. run the server against that stack (any code you want to measure)
RUN_MODE=mcp-http HOST=127.0.0.1 PORT=19000 AUTH_ADMIN_KEY=bench-key .venv/bin/python main.py

# 4. time it: p50/p95 ms and response bytes per GET /dashboard/api/* endpoint
BENCH_ADMIN_KEY=bench-key .venv/bin/python scripts/bench_dashboard.py \
    --base-url http://127.0.0.1:19000 --runs 10 --json bench-before.json

# 5. clean up (stops only this compose project)
docker compose -p synatyx-bench -f scripts/bench/docker-compose.bench.yml down -v
```

`make bench BENCH_QDRANT_PORT=16333 BENCH_PG_PORT=15432 BENCH_URL=http://127.0.0.1:19000`
runs steps 2 and 4 (set `BENCH_ADMIN_KEY` in the environment). The table includes the
Topbar user-switcher fan-out (`GET /users` for every collection at once, as `Shell.tsx`
does). Compare two runs by diffing the `--json` files.

Everything is configurable without editing the scripts: `--qdrant-host/--qdrant-port`,
`--pg-*` and `--base-url` flags, or the env vars `BENCH_QDRANT_PORT`/`QDRANT_PORT`,
`BENCH_PG_PORT`/`POSTGRES_PORT`, `BENCH_BASE_URL`; the admin key is read from
`BENCH_ADMIN_KEY` (`--key-env` renames it).

Qdrant is pinned to `qdrant/qdrant:v1.17.1`, production's version. Numbers quoted in the PR
description for this benchmark were taken on `:latest`, which on that machine was v1.19.1, so
only compare numbers taken on the same Qdrant version and machine.

**mmap limit.** Qdrant maps about 35 files per payload index, so one collection with all 11
payload indexes costs ~430 `vm.max_map_count` entries, an empty one with the 6 old indexes
~250. The default seed (673 collections) therefore needs `vm.max_map_count` of at least ~300,000
on the machine running Qdrant; Docker Desktop's VM default is 262,144, at which Qdrant aborts
("failed to allocate an alternative stack") while loading or while
`scripts/ensure_payload_indexes.py --apply` adds indexes. A 673-collection seed with the full index set needs about 290k maps; Docker Desktop's VM
default is 262,144. Use fewer collections on such a machine (`--collections N` is the number of
numbered memory collections, default 336, each with an `__index` twin, plus `ctx_bench_users`:
total = 2N+1, so the default is 673 like production and `--collections 224` gives 449), or
raise the sysctl on a host you own. The rows `overview`, `users` and `indexes` scale with the
number of non-empty collections, so quote the collection count next to any number.
Check with `docker exec <qdrant> sh -c 'wc -l < /proc/<qdrant pid>/maps'`.

Reading the numbers: each endpoint is timed `--runs` times after `--warmup` calls; `err` is
the number of timed runs that never got a 200. The server's Qdrant client keeps pooled
connections that Qdrant has already closed, so after a burst endpoint (`overview`, `indexes`,
the users fan-out) the next requests can fail with 500 until the pool drains. The bench
settles that outside the timed region with a cheap request before every run and retries the
rest; the failed attempts are reported as `retries` in the JSON and in the note under the
table, and are a finding in themselves.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `Redis ping failed` | `docker compose up -d redis` |
| `Qdrant collection not found` | It auto-creates on first store — check `QDRANT_HOST` in `.env` |
| `alembic.ini not found` | Run from the project root directory |
| `EMBEDDING_OPENAI_API_KEY not set` | Add it to `.env` — required for OpenAI embeddings and summarization |
| `alembic can't connect to postgres` | Run `make migrate` — migrations run inside Docker where postgres is reachable |

