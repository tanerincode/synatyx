"""A tiny Qdrant filter evaluator and the query methods the dashboard list uses
(count_matching, query_ordered, scroll_by_conditions, has_text_index), for fakes.

query_ordered shuffles equal keys differently for every (offset, limit), like a
filtered Qdrant order_by, so tests catch code that relies on tie order.
"""
from __future__ import annotations

import types
from datetime import UTC, datetime
from typing import Any

from qdrant_client.models import DatetimeRange, Filter, IsEmptyCondition, MatchText


def _get(payload: dict[str, Any], key: str) -> Any:
    cur: Any = payload
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _ts(value: Any) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _matches(payload: dict[str, Any], cond: Any) -> bool:
    """Evaluate a qdrant Filter / condition against a payload (the subset the
    dashboard uses: must, must_not, should, match, MatchText, datetime range, is_empty)."""
    if isinstance(cond, Filter):
        must = getattr(cond, "must", None) or []
        should = getattr(cond, "should", None) or []
        must_not = getattr(cond, "must_not", None) or []
        return (
            all(_matches(payload, c) for c in must)
            and (not should or any(_matches(payload, c) for c in should))
            and not any(_matches(payload, c) for c in must_not)
        )
    if isinstance(cond, IsEmptyCondition):
        value = _get(payload, cond.is_empty.key)
        return value is None or value == [] or value == ""
    value = _get(payload, cond.key)
    if cond.match is not None:
        if isinstance(cond.match, MatchText):  # indexed MatchText: whole-word, case-insensitive
            return cond.match.text.lower() in str(value or "").lower().split()
        return bool(value == cond.match.value)
    rng = cond.range
    if value is None:
        return False
    v = _ts(value) if isinstance(rng, DatetimeRange) else value
    conv = _ts if isinstance(rng, DatetimeRange) else (lambda x: x)
    return all(
        bound is None or test(v, conv(bound))
        for bound, test in (
            (rng.gt, lambda a, b: a > b), (rng.gte, lambda a, b: a >= b),
            (rng.lt, lambda a, b: a < b), (rng.lte, lambda a, b: a <= b),
        )
    )


class QdrantQueryFake:
    """Mixin: a class provides `_rows()` -> [(point id, payload)] in any order."""

    text_index = False
    # What payload_index_types() reports; None = the full current schema.
    index_types: dict[str, str] | None = None
    ops: list[str]

    def _rows(self) -> list[tuple[str, dict[str, Any]]]:
        raise NotImplementedError

    def _match(self, conditions: list[Any]) -> list[tuple[str, dict[str, Any]]]:
        return sorted(
            ((i, p) for i, p in self._rows() if all(_matches(p, c) for c in conditions)),
            key=lambda row: row[0],
        )

    async def count_matching(self, conditions: list[Any]) -> int:
        ranged = any(
            getattr(c, "range", None) is not None for c in conditions
        )  # the tie-boundary counts carry a range on the sort key
        self.ops.append("tiecount" if ranged else "count")
        return len(self._match(conditions))

    async def payload_index_types(self) -> dict[str, str]:
        self.ops.append("sortschema")
        if self.index_types is not None:
            return self.index_types
        return {"created_at": "datetime", "importance": "float"}

    async def has_text_index(self, field: str = "content") -> bool:
        self.ops.append("schema")
        return self.text_index

    async def query_ordered(
        self, conditions: list[Any], key: str, descending: bool, offset: int, limit: int,
        with_payload: Any = True,
    ) -> list[Any]:
        self.ops.append("query")
        rows = [(i, p) for i, p in self._match(conditions) if _get(p, key) is not None]
        rows.sort(key=lambda r: (_get(r[1], key), hash((r[0], offset, limit))), reverse=descending)
        return [
            types.SimpleNamespace(id=i, payload=dict(p)) for i, p in rows[offset : offset + limit]
        ]

    async def scroll_by_conditions(
        self, conditions: list[Any], limit: int = 1000, offset: Any = None,
        with_payload: Any = True, order_by: Any = None,
    ) -> tuple[list[Any], Any]:
        self.ops.append("scroll")
        rows = self._match(conditions)
        start = int(offset or 0)
        page = rows[start : start + limit]
        nxt = start + limit if start + limit < len(rows) else None

        def shape(p: dict[str, Any]) -> dict[str, Any] | None:
            if with_payload is False:
                return None
            if isinstance(with_payload, list):
                return {k: p[k] for k in with_payload if k in p}
            return dict(p)

        return [types.SimpleNamespace(id=i, payload=shape(p)) for i, p in page], nxt
