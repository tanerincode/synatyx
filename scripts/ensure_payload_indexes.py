#!/usr/bin/env python3
"""Create the payload indexes Synatyx's collections should have (backfill).

DRY RUN by default: prints, per collection, its points, the indexes present, the
ones missing and what it WOULD create. Nothing changes until --apply.

    # inside the app container
    docker compose exec -T synatyx-mcp python scripts/ensure_payload_indexes.py
    docker compose exec -T synatyx-mcp python scripts/ensure_payload_indexes.py --apply

Only creates what is missing; safe to re-run. It never deletes or alters an
existing index: one whose type differs from the schema is reported as a CONFLICT
and left alone. Empty collections are skipped (they get their indexes on the first
write). Memory collections (ctx_<slug>, ctx_users) get MEMORY_PAYLOAD_SCHEMA;
ctx_<slug>__index collections get INDEX_PAYLOAD_SCHEMA.

--apply --limit N processes at most N collections that need work (sorted by name;
complete ones are skipped without counting) and ends with "done X, remaining Y": run it
again for the next N. This script is the deliberate path: it ignores
QDRANT_BUILD_INDEXES_ON_EXISTING.

Exit code: 0 done / nothing to do, 1 stopped on an error, 2 conflicts found (dry run or
--apply): the rest is still created, the conflicting indexes are left untouched.
Runbook: docs/notes/payload-index-backfill.md
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from urllib.parse import urlparse

# `python scripts/x.py` puts scripts/ on sys.path, not the repo root that holds src/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qdrant_client import AsyncQdrantClient  # noqa: E402

from src.config import settings  # noqa: E402
from src.storage.payload_indexes import (  # noqa: E402
    ApplyError,
    CollectionPlan,
    apply_plans,
    plan_all,
)
from src.storage.qdrant import schema_type  # noqa: E402


def _positive(raw: str) -> int:
    n = int(raw)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument(
        "--apply", action="store_true", help="create the missing indexes (default: dry run)"
    )
    p.add_argument(
        "--qdrant-url", help="e.g. http://localhost:6333 (default: QDRANT_HOST/QDRANT_PORT)"
    )
    p.add_argument("--pause", type=float, default=2.0, help="seconds between collections (2)")
    p.add_argument(
        "--only", action="append", default=[], metavar="NAME",
        help="limit to this collection (repeatable)",
    )
    p.add_argument(
        "--with-content-text", action="store_true",
        help="also create the full-text index on memory `content`",
    )
    p.add_argument(
        "--limit", type=_positive, metavar="N",
        help="with --apply: process at most N collections that need work, then stop "
        "(already-complete ones are skipped without counting); re-run for the next N",
    )
    p.add_argument("--timeout", type=float, default=600.0, help="seconds per Qdrant call (600)")
    return p.parse_args(argv)


def _client(args: argparse.Namespace) -> AsyncQdrantClient:
    if args.qdrant_url:
        u = urlparse(args.qdrant_url)
        host, port = u.hostname or "localhost", u.port or 6333
    else:
        host, port = settings.qdrant.host, settings.qdrant.port
    return AsyncQdrantClient(host=host, port=port, timeout=int(args.timeout))


def _print_plan(plans: list[CollectionPlan], apply: bool) -> None:
    for p in plans:
        if p.skipped_empty:
            print(f"{p.name}: 0 points, skipped (indexes are created on its first write)")
            continue
        verb = "creating" if apply else "would create"
        todo = ", ".join(f"{f}:{schema_type(s)}" for f, s in p.missing.items())
        present = ", ".join(sorted(p.present)) or "-"
        print(f"{p.name}: {p.points} points | present: {present} | missing: {len(p.missing)}")
        if p.missing:
            print(f"    {verb}: {todo}")
        for c in p.conflicts:
            print(
                f"    CONFLICT {c.field}: indexed as {c.have}, "
                f"schema wants {c.want} (left untouched)"
            )


def _totals(plans: list[CollectionPlan]) -> str:
    live = [p for p in plans if not p.skipped_empty]
    return (
        f"{len(plans)} collections: {len(live)} with points, "
        f"{len(plans) - len(live)} empty (skipped), "
        f"{sum(1 for p in live if p.missing)} need indexes "
        f"({sum(len(p.missing) for p in live)} to create), "
        f"{sum(len(p.conflicts) for p in live)} conflicts"
    )


async def run(args: argparse.Namespace) -> int:
    client = _client(args)
    try:
        plans = await plan_all(client, args.only or None, args.with_content_text)
        _print_plan(plans, args.apply)
        print(f"\n{_totals(plans)}")
        conflicts = sum(len(p.conflicts) for p in plans)
        if not args.apply:
            todo = sum(len(p.missing) for p in plans)
            print(
                f"DRY RUN: nothing changed. {todo} index(es) would be created; "
                "re-run with --apply."
            )
            if args.limit:
                needy = [p for p in plans if p.missing]
                print(
                    f"--limit {args.limit}: --apply would process the first "
                    f"{min(args.limit, len(needy))} of {len(needy)} collection(s) that need work."
                )
            return 2 if conflicts else 0

        needy = [p for p in plans if p.missing]  # sorted by name, complete ones excluded
        batch = needy[: args.limit] if args.limit else needy
        total = len(batch)
        state = {"n": 0}

        def progress(plan: CollectionPlan, done: int) -> None:
            state["n"] += 1
            print(
                f"[{state['n']}/{total}] {plan.name}: created {done}, verified "
                f"(remaining {len(needy) - state['n']})"
            )

        try:
            created = await apply_plans(client, batch, pause=args.pause, on_progress=progress)
        except ApplyError as exc:
            print(
                f"\nSTOPPED at {exc.collection}.{exc.field}: {exc.error}\n"
                f"Progress: {state['n']} of {total} collection(s) finished, "
                f"{exc.created} index(es) created before this one. Nothing else was changed; "
                "fix the cause and re-run (it only creates what is missing).\n"
                f"done {state['n']}, remaining {len(needy) - state['n']}",
                file=sys.stderr,
            )
            return 1
        print(f"\nDONE: {created} index(es) created across {total} collection(s).")
        print(f"done {total}, remaining {len(needy) - total}")
        if conflicts:
            print(f"CONFLICTS left untouched ({conflicts}): fix them by hand, then re-run:")
            for p in plans:
                for c in p.conflicts:
                    print(f"  {p.name}.{c.field}: indexed as {c.have}, schema wants {c.want}")
            return 2
        return 0
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    try:
        return asyncio.run(run(args))
    except Exception as exc:  # connection errors, unexpected API errors
        print(f"ERROR: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
