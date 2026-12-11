#!/usr/bin/env bash
# Full verification of a ref (default: update/dashboard), integration included.
# Self-contained: own worktree, own Qdrant + Postgres containers, own ports.
# Usage (repo root):  REF=update/dashboard bash scripts/verify/verify.sh
# Installs from uv.lock (`uv sync --locked`, dev extra only), so the run is repeatable.
# The Docker image installs unlocked; smoke.sh is what proves the shipped dependency set.
# Fails closed: any skipped pytest test fails the run.
set -euo pipefail

REPO="${REPO:-$(git rev-parse --show-toplevel)}"   # a checkout that has REF
REF="${REF:-update/dashboard}"
WT="${WT:-/tmp/syn-verify-wt}"                   # fresh detached worktree
QPORT="${QPORT:-36333}"                          # throwaway Qdrant (HTTP)
PPORT="${PPORT:-35432}"                          # throwaway Postgres
E2E_PORT="${E2E_PORT:-34173}"                    # Playwright's vite preview
PYV="${PYV:-3.12}"                               # same Python as the Docker image
SECONDS=0
LOG_DIR="$(mktemp -d)"

teardown() {
  echo "== teardown =="
  docker stop syn-verify-qdrant syn-verify-pg >/dev/null 2>&1 || true
  docker rm   syn-verify-qdrant syn-verify-pg >/dev/null 2>&1 || true
  git -C "$REPO" worktree remove --force "$WT" >/dev/null 2>&1 || true
  rm -rf "$LOG_DIR"
  echo "elapsed: $((SECONDS / 60))m$((SECONDS % 60))s"
}
trap teardown EXIT

echo "== worktree at $REF =="
git -C "$REPO" worktree add --detach "$WT" "$REF"
SHA="$(git -C "$WT" rev-parse --short HEAD)"
echo "REF=$REF sha=$SHA"
git -C "$WT" log --oneline -1

# Fail the run if a pytest summary line reports skipped tests.
no_skips() {
  if grep -E '^SKIPPED|[0-9]+ skipped.* in [0-9.]+s' "$1"; then
    echo "FAIL: pytest skipped tests (see -rs lines above); a verification run must skip nothing" >&2
    exit 1
  fi
}

echo "== throwaway services =="
docker run -d --name syn-verify-qdrant -p 127.0.0.1:${QPORT}:6333 qdrant/qdrant:v1.17.1
docker run -d --name syn-verify-pg -p 127.0.0.1:${PPORT}:5432 \
  -e POSTGRES_DB=context_engine -e POSTGRES_USER=context_engine -e POSTGRES_PASSWORD=context_engine \
  postgres:16-alpine
until curl -sf "http://localhost:${QPORT}/readyz" >/dev/null; do sleep 1; done
until docker exec syn-verify-pg pg_isready -U context_engine -d context_engine >/dev/null 2>&1; do sleep 1; done

echo "== install (from uv.lock, dev extra only) =="
cd "$WT"
uv sync --locked --extra dev --python "$PYV"    # NOT --all-extras: that pulls torch
.venv/bin/python3 - <<'PY'
import importlib.metadata as m
for p in ("qdrant-client", "redis", "openai", "sqlalchemy", "httpx", "httpcore"):
    print(f"  {p}=={m.version(p)}")
PY

echo "== make check (lint, mypy, pytest incl. integration, web typecheck/lint/vitest/build) =="
export SYNATYX_IT_QDRANT_URL="http://localhost:${QPORT}"
export SYNATYX_IT_DATABASE_URL="postgresql://context_engine:context_engine@localhost:${PPORT}/context_engine"
PYTEST_ADDOPTS="-rs" make check 2>&1 | tee "$LOG_DIR/check.log"
no_skips "$LOG_DIR/check.log"

echo "== integration tests alone =="
.venv/bin/python3 -m pytest tests/integration -q -rs 2>&1 | tee "$LOG_DIR/integration.log"
no_skips "$LOG_DIR/integration.log"

echo "== web e2e (Playwright) =="
cd web
npx playwright install chromium                  # no-op when already installed
E2E_PORT="$E2E_PORT" npx playwright test
echo "== ALL GREEN ($REF @ $SHA) =="
