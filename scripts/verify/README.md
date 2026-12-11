# Verification scripts

Repeatable checks behind the "full verification" and "production-image smoke" reports.
Everything runs against **throwaway** containers named `syn-verify-*` on their own
network and ports, so it never touches a real Qdrant/Postgres. No secrets: the admin key
is a throwaway default and the embeddings key is `dummy-local` (a local stub answers
`/v1/embeddings`; no real OpenAI key is used or needed).

| file | what it does |
| --- | --- |
| `verify.sh` | Detached worktree at `REF`, own Qdrant + Postgres, `make install`, `make check` with the integration tests, integration alone, Playwright e2e. Tears itself down. |
| `smoke.sh` | Production-image smoke: installed deps vs `uv.lock`, migrate, start the image, `/health`, dashboard overview (401 without a key, 200 with), `context_store` + `context_retrieve` over `/mcp`, `inproc_modules.py` (see below), `ensure_payload_indexes.py` dry run. |
| `depdiff.py` | Compares an image's `pip list --format=freeze` with `uv.lock` + `pyproject.toml` (used by `smoke.sh`). |
| `stub.py` | Fake `POST /v1/embeddings` (deterministic 1536-dim vectors; plain floats or base64). |
| `inproc_modules.py` | Runs the real ASGI app in-process, drives it with `client.py` in a separate process, then asserts `jwt` is not in `sys.modules` and `cryptography` is only the bare package imported by `redis.utils` (its availability probe; no hazmat/x509/fernet). Positive controls guard against a vacuous pass. |
| `client.py` | MCP client used by `smoke.sh` (runs inside the image). |

`verify.sh` installs from the lock; the Docker image installs **unlocked**, so the image
smoke is what proves the shipped dependency set.

## Full verification

```sh
REF=update/dashboard bash scripts/verify/verify.sh      # from the repo root
```
Needs docker, uv, node. Installs from `uv.lock` (`uv sync --locked --extra dev`, Python `PYV`, default 3.12 like the image) and prints the key dependency versions; any skipped pytest test fails the run. Ports (override with `QPORT`, `PPORT`, `E2E_PORT`): 36333, 35432, 34173.
Containers `syn-verify-qdrant` and `syn-verify-pg` are removed on exit.

## Image smoke

Run from the repo root of the tree you want to test.

```sh
# 1. build the image from this tree (throwaway tag)
docker build -t syn-verify-app:test --build-arg GIT_COMMIT=$(git rev-parse --short HEAD) .

# 2. network + services (aliases are what the app and smoke.sh expect)
docker network create syn-verify-net
docker run -d --name syn-verify-qdrant --network syn-verify-net --network-alias qdrant qdrant/qdrant:v1.17.1
docker run -d --name syn-verify-pg --network syn-verify-net --network-alias postgres \
  -e POSTGRES_DB=context_engine -e POSTGRES_USER=context_engine -e POSTGRES_PASSWORD=context_engine postgres:16-alpine
docker run -d --name syn-verify-redis --network syn-verify-net --network-alias redis redis:7-alpine
until docker exec syn-verify-pg pg_isready -U context_engine -d context_engine; do sleep 1; done

# 3. smoke (prints SMOKE OK, exits non-zero on the first failure)
bash scripts/verify/smoke.sh syn-verify-app:test
```
`smoke.sh` fails closed: a missing image, network, container or `uv.lock`, a direct
dependency whose major differs from the lock, a non-401 on the keyless overview, a failed
store/retrieve, or an embeddings stub that saw no calls are all errors.

## Teardown (by name)

```sh
docker rm -f syn-verify-qdrant syn-verify-pg syn-verify-redis syn-verify-app-run syn-verify-stub
docker network rm syn-verify-net
docker rmi syn-verify-app:test
```
`smoke.sh` removes its own `syn-verify-app-run` and `syn-verify-stub` at the end.

## Lint

`ruff check scripts/verify` covers the Python files (the repo's `make lint` runs ruff on
the whole tree). `make typecheck` runs mypy on `src` only, so these scripts are not
type-checked.
