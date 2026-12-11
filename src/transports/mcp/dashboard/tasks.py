from __future__ import annotations

import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from src.models.task import Task, TaskPriority, TaskStatus
from src.transports.mcp.dashboard.briefs import _json_body, _opt_str
from src.transports.mcp.dashboard.common import (
    _iso,
    _storages,
)

logger = logging.getLogger(__name__)


def _task_json(t: Task) -> dict[str, Any]:
    return {
        "id": t.id,
        "title": t.title,
        "description": t.description,
        "status": t.status.value,
        "priority": t.priority.value,
        "project": t.project,
        "assignee": t.assignee,
        "user_id": t.user_id,
        "created_at": _iso(t.created_at),
        "updated_at": _iso(t.updated_at),
    }


_SORTS = ("-created_at", "-updated_at")
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200
_MAX_ASSIGNEES = 200


def _int_param(request: Request, name: str, default: int) -> int | None:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return None


async def api_tasks(request: Request) -> JSONResponse:
    """Tasks across all users: filtered, sorted and paged in SQL.

    Query: status (comma list or "all"), priority, assignee ("__unassigned__" = none),
    project, user, sort (-created_at | -updated_at), offset, limit (<= 200).
    `total` counts the same filter; `counts.by_status` ignores the status filter.
    """
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    _, postgres = storages
    qp = request.query_params

    statuses: list[TaskStatus] | None = None
    status_raw = qp.get("status") or ""
    if status_raw and status_raw != "all":
        statuses = []
        for part in status_raw.split(","):
            try:
                statuses.append(TaskStatus(part.strip()))
            except ValueError:
                return JSONResponse({"error": f"invalid status {part!r}"}, status_code=400)
    priority: TaskPriority | None = None
    if qp.get("priority"):
        try:
            priority = TaskPriority(qp["priority"])
        except ValueError:
            return JSONResponse({"error": f"invalid priority {qp['priority']!r}"}, status_code=400)
    sort = qp.get("sort") or "-created_at"
    if sort not in _SORTS:
        return JSONResponse({"error": f"invalid sort {sort!r}"}, status_code=400)
    offset = _int_param(request, "offset", 0)
    limit = _int_param(request, "limit", _DEFAULT_LIMIT)
    if offset is None or limit is None:
        return JSONResponse({"error": "offset and limit must be integers"}, status_code=400)
    offset = max(0, offset)
    limit = min(max(1, limit), _MAX_LIMIT)

    scope = {
        "assignee": qp.get("assignee") or None,
        "project": qp.get("project") or None,
        "user_id": qp.get("user") or None,
    }
    tasks = await postgres.task_query(
        statuses=statuses, priority=priority, sort=sort, offset=offset, limit=limit, **scope
    )
    total = await postgres.task_count(statuses=statuses, priority=priority, **scope)
    by_status = await postgres.task_status_counts(priority=priority, **scope)
    assignees = await postgres.task_assignees(
        project=scope["project"], user_id=scope["user_id"], limit=_MAX_ASSIGNEES
    )
    return JSONResponse(
        {
            "count": len(tasks),
            "total": total,
            "offset": offset,
            "tasks": [_task_json(t) for t in tasks],
            "counts": {"by_status": by_status},
            "assignees": assignees,
        }
    )


async def api_task_update(request: Request) -> JSONResponse:
    """Edit one task. Every field is optional; the enums are validated first."""
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    _, postgres = storages

    body = await _json_body(request)
    if body is None:
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    # A task is only resolvable inside one user's scope (task_update checks the
    # owner), and the list route returns each task's user_id.
    user_id = _opt_str(body, "user") or request.query_params.get("user")
    if not user_id:
        return JSONResponse({"error": "user is required"}, status_code=400)

    fields: dict[str, Any] = {}
    for name, enum in (("status", TaskStatus), ("priority", TaskPriority)):
        if name in body:
            try:
                fields[name] = enum(body[name])
            except ValueError:
                return JSONResponse({"error": f"invalid {name} {body[name]!r}"}, status_code=400)
    for name in ("title", "description", "assignee"):
        if name in body:
            value = body[name]
            if not isinstance(value, str) or (name == "title" and not value.strip()):
                return JSONResponse({"error": f"invalid {name}"}, status_code=400)
            fields[name] = value

    updated = await postgres.task_update(request.path_params["id"], user_id, **fields)
    if updated is None:
        return JSONResponse({"error": "task not found"}, status_code=404)
    return JSONResponse(_task_json(updated))
