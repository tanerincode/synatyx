"""In-memory stand-in for PostgresStorage's dashboard task queries.

It follows the SQL semantics (filters AND together, the unassigned sentinel is
NULL, counts ignore the status filter, newest first with an id tie-break) so the
endpoint tests exercise real paging and counting. The SQL itself is covered by
tests/integration/test_task_dashboard_storage.py.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from src.models.task import Task, TaskPriority, TaskStatus
from src.storage.postgres import TASK_UNASSIGNED


class TaskQueryFake:
    def _all_tasks(self) -> list[Task]:
        raise NotImplementedError

    def _scope(
        self,
        priority: TaskPriority | None,
        assignee: str | None,
        project: str | None,
        user_id: str | None,
    ) -> list[Task]:
        return [
            t
            for t in self._all_tasks()
            if (not priority or t.priority == priority)
            and (not project or t.project == project)
            and (not user_id or t.user_id == user_id)
            and (
                not assignee
                or (t.assignee is None if assignee == TASK_UNASSIGNED else t.assignee == assignee)
            )
        ]

    def _matching(self, statuses: list[TaskStatus] | None, **scope: Any) -> list[Task]:
        return [t for t in self._scope(**scope) if not statuses or t.status in statuses]

    async def task_query(
        self,
        statuses: list[TaskStatus] | None = None,
        priority: TaskPriority | None = None,
        assignee: str | None = None,
        project: str | None = None,
        user_id: str | None = None,
        sort: str = "-created_at",
        offset: int = 0,
        limit: int = 50,
    ) -> list[Task]:
        self.last_query = {"sort": sort, "offset": offset, "limit": limit}  # type: ignore[attr-defined]
        rows = self._matching(
            statuses, priority=priority, assignee=assignee, project=project, user_id=user_id
        )
        key = (lambda t: t.updated_at) if sort == "-updated_at" else (lambda t: t.created_at)
        rows.sort(key=lambda t: t.id)
        rows.sort(key=key, reverse=True)
        return rows[offset : offset + limit]

    async def task_count(
        self,
        statuses: list[TaskStatus] | None = None,
        priority: TaskPriority | None = None,
        assignee: str | None = None,
        project: str | None = None,
        user_id: str | None = None,
    ) -> int:
        return len(
            self._matching(
                statuses, priority=priority, assignee=assignee, project=project, user_id=user_id
            )
        )

    async def task_status_counts(
        self,
        priority: TaskPriority | None = None,
        assignee: str | None = None,
        project: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, int]:
        scope = self._scope(priority, assignee, project, user_id)
        return dict(Counter(t.status.value for t in scope))

    async def task_assignees(
        self, project: str | None = None, user_id: str | None = None, limit: int = 200
    ) -> list[str]:
        scope = self._scope(None, None, project, user_id)
        return sorted({t.assignee for t in scope if t.assignee})[:limit]
