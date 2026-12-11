#!/usr/bin/env bash
# Production-image smoke. Usage: bash scripts/verify/smoke.sh <image-tag>
# Run from the repo root. Needs the stack from README.md (network syn-verify-net with
# qdrant, postgres, redis aliases). Fails closed: a missing container or an unusable
# image is an error, nothing is skipped.
# Embeddings: a local stub answers /v1/embeddings; no real key is used.
set -uo pipefail

IMG="${1:?usage: smoke.sh <image-tag>}"
NET="${NET:-syn-verify-net}"
KEY="${SMOKE_ADMIN_KEY:-smoke-admin-key}"        # throwaway, only for this run
EMB_KEY="${EMBEDDING_OPENAI_API_KEY:-dummy-local}"
HERE="$(cd "$(dirname "$0")" && pwd)"
APP=syn-verify-app-run
STUB=syn-verify-stub
PROJ="smoke_${IMG//[^a-z0-9]/_}"
OUT="$(mktemp -d)"

fail() { echo "FAIL: $*" >&2; cleanup; exit 1; }
cleanup() { docker rm -f "$APP" "$STUB" >/dev/null 2>&1; rm -rf "$OUT"; }

docker image inspect "$IMG" >/dev/null 2>&1 || fail "image $IMG not found (build it first, see README)"
docker network inspect "$NET" >/dev/null 2>&1 || fail "network $NET missing (see README)"
for c in syn-verify-qdrant syn-verify-pg syn-verify-redis; do
  [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = true ] || fail "container $c is not running (see README)"
done
[ -f uv.lock ] && [ -f pyproject.toml ] || fail "run from the repo root (uv.lock / pyproject.toml not found)"

PGENV=(-e POSTGRES_HOST=postgres -e POSTGRES_PORT=5432 -e POSTGRES_DB=context_engine
  -e POSTGRES_USER=context_engine -e POSTGRES_PASSWORD=context_engine
  -e POSTGRES_DSN=postgresql+asyncpg://context_engine:context_engine@postgres:5432/context_engine)
APPENV=("${PGENV[@]}" -e QDRANT_HOST=qdrant -e QDRANT_PORT=6333 -e REDIS_URL=redis://redis:6379/0
  -e AUTH_ADMIN_KEY="$KEY" -e EMBEDDING_OPENAI_API_KEY="$EMB_KEY" -e OPENAI_BASE_URL=http://embstub:8080/v1)
PY=(docker run --rm --network "$NET" --entrypoint python "$IMG")

docker rm -f "$APP" "$STUB" >/dev/null 2>&1
docker run -d --name "$STUB" --network "$NET" --network-alias embstub \
  -v "$HERE/stub.py:/stub.py:ro" python:3.12-slim python -u /stub.py >/dev/null || fail "stub did not start"

echo "== installed deps vs uv.lock"
docker run --rm --entrypoint python "$IMG" -m pip list --format=freeze > "$OUT/freeze.txt" || fail "pip list"
python3 "$HERE/depdiff.py" "$OUT/freeze.txt" || fail "direct dependency major differs from uv.lock, or image has packages the lock lacks"

echo "== migrate"
docker run --rm --network "$NET" "${PGENV[@]}" --entrypoint alembic "$IMG" upgrade head || fail "alembic upgrade head"

docker run -d --name "$APP" --network "$NET" "${APPENV[@]}" -e RUN_MODE=mcp-http -e PORT=9000 "$IMG" >/dev/null || fail "app did not start"
up=0
for _ in $(seq 60); do
  "${PY[@]}" -c "import urllib.request as u;u.urlopen('http://$APP:9000/health')" >/dev/null 2>&1 && { up=1; break; }
  sleep 1
done
[ "$up" = 1 ] || { docker logs "$APP" 2>&1 | tail -20; fail "app never answered /health"; }

echo "== /health"
"${PY[@]}" -c "import urllib.request as u;r=u.urlopen('http://$APP:9000/health');print(r.status,r.read()[:200])" || fail "/health"

echo "== overview without a key must be 401"
"${PY[@]}" -c "
import urllib.request as u, urllib.error as e, sys
try: u.urlopen('http://$APP:9000/dashboard/api/overview')
except e.HTTPError as x: print(x); sys.exit(0 if x.code == 401 else 1)
sys.exit(1)" || fail "overview without key was not 401"

echo "== overview with the admin key"
"${PY[@]}" -c "import urllib.request as u;q=u.Request('http://$APP:9000/dashboard/api/overview',headers={'X-Auth-Key':'$KEY'});r=u.urlopen(q);print(r.status,r.read()[:300])" || fail "overview with key"

echo "== MCP store + retrieve"
docker run --rm --network "$NET" -v "$HERE/client.py:/c.py:ro" --entrypoint python "$IMG" /c.py "http://$APP:9000/mcp" "$KEY" "$PROJ" || fail "MCP store/retrieve"

echo "== jwt must not load, cryptography only as redis's bare availability probe (in-process app, real authenticated traffic)"
docker run --rm --network "$NET" "${APPENV[@]}" -e PYTHONPATH=/app -v "$HERE:/verify:ro" --entrypoint python "$IMG" \
  /verify/inproc_modules.py "$KEY" "${PROJ}_inproc" || fail "cryptography/jwt loaded, or the in-process check failed"

echo "== payload index backfill, dry run (in the app container)"
docker exec "$APP" python scripts/ensure_payload_indexes.py || fail "ensure_payload_indexes dry run"

echo "== embedding stub was used (OPENAI_BASE_URL honoured)"
hits=$(docker logs "$STUB" 2>&1 | grep -c '/v1/embeddings')
[ "$hits" -gt 0 ] || fail "stub saw no embedding calls"
echo "stub embedding calls: $hits"

echo "== httpx/httpcore in the image"
docker exec "$APP" python -c "import httpx,httpcore,h11,anyio;print(httpx.__version__,httpcore.__version__,h11.__version__,anyio.__file__)" || fail "http stack import"

cleanup
echo "SMOKE OK ($IMG)"
