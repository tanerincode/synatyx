"""GET /dashboard/api/tasks: filtering, paging and counts happen on the server."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from starlette.applications import Starlette
from starlette.testclient import TestClient

from src.models.task import Task, TaskPriority, TaskStatus
from src.transports.mcp.dashboard import DASHBOARD_ROUTES
from tests.fake_tasks import TaskQueryFake

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakePostgres(TaskQueryFake):
    def __init__(self, tasks: list[Task]) -> None:
        self.tasks = tasks

    def _all_tasks(self) -> list[Task]:
        return self.tasks


def _seed(n: int = 260) -> list[Task]:
    """n tasks, newest last created; the old 100-row cap would hide most of them."""
    statuses = [TaskStatus.PENDING, TaskStatus.IN_PROGRESS, TaskStatus.DONE, TaskStatus.CANCELLED]
    out = []
    for i in range(n):
        out.append(
            Task(
                id=f"t{i:04d}",
                user_id="u1" if i % 4 else "u2",
                title=f"task {i}",
                status=statuses[i % 4],
                priority=[TaskPriority.LOW, TaskPriority.MEDIUM, TaskPriority.HIGH][i % 3],
                project="alpha" if i % 2 else "beta",
                assignee=None if i % 5 == 0 else ("w1" if i % 2 else "w2"),
                created_at=T0 + timedelta(minutes=i),
                updated_at=T0 + timedelta(minutes=(n - i)),
            )
        )
    return out


def _client(tasks: list[Task] | None = None) -> tuple[TestClient, FakePostgres]:
    pg = FakePostgres(_seed() if tasks is None else tasks)
    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = object()
    app.state.postgres = pg
    return TestClient(app), pg


def _get(client: TestClient, **params: Any) -> dict[str, Any]:
    res = client.get("/dashboard/api/tasks", params=params)
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


def test_default_page_is_50_newest_first_and_total_is_exact() -> None:
    client, _ = _client()
    body = _get(client)
    assert body["count"] == 50 and len(body["tasks"]) == 50
    assert body["total"] == 260 and body["offset"] == 0
    assert body["tasks"][0]["id"] == "t0259"
    created = [t["created_at"] for t in body["tasks"]]
    assert created == sorted(created, reverse=True)


def test_rows_past_the_old_100_cap_are_reachable() -> None:
    client, _ = _client()
    body = _get(client, offset=250, limit=50)
    assert body["count"] == 10 and body["total"] == 260
    assert body["tasks"][-1]["id"] == "t0000"


def test_paging_does_not_overlap_or_skip() -> None:
    client, _ = _client()
    seen: list[str] = []
    for offset in range(0, 260, 100):
        seen += [t["id"] for t in _get(client, offset=offset, limit=100)["tasks"]]
    assert len(seen) == 260 and len(set(seen)) == 260


def test_limit_is_clamped_to_200_and_floor_1_and_offset_to_0() -> None:
    client, pg = _client()
    assert _get(client, limit=9999)["count"] == 200
    assert pg.last_query["limit"] == 200  # type: ignore[attr-defined]
    assert _get(client, limit=0)["count"] == 1
    body = _get(client, offset=-5, limit=3)
    assert body["offset"] == 0 and body["count"] == 3


def test_status_comma_list_and_all() -> None:
    client, _ = _client()
    body = _get(client, status="pending,done", limit=200)
    assert {t["status"] for t in body["tasks"]} == {"pending", "done"}
    assert body["total"] == 130
    assert _get(client, status="all")["total"] == 260
    assert _get(client)["total"] == 260


def test_filters_by_priority_assignee_project_and_user() -> None:
    client, _ = _client()
    assert all(t["priority"] == "high" for t in _get(client, priority="high", limit=200)["tasks"])
    body = _get(client, assignee="w1", limit=200)
    assert body["total"] > 0 and all(t["assignee"] == "w1" for t in body["tasks"])
    body = _get(client, project="alpha", user="u1", limit=200)
    assert body["total"] > 0
    assert all(t["project"] == "alpha" and t["user_id"] == "u1" for t in body["tasks"])


def test_unassigned_sentinel_means_null() -> None:
    client, _ = _client()
    body = _get(client, assignee="__unassigned__", limit=200)
    assert body["total"] == 52  # every fifth of 260
    assert all(t["assignee"] is None for t in body["tasks"])


def test_counts_by_status_ignore_the_status_filter_but_keep_the_rest() -> None:
    client, _ = _client()
    body = _get(client, status="done", project="alpha")
    counts = body["counts"]["by_status"]
    assert sum(counts.values()) == 130  # all alpha tasks, whatever their status
    assert set(counts) == {"in_progress", "cancelled"}  # alpha = odd i: statuses 1 and 3
    assert body["total"] == 0
    body = _get(client, status="pending")
    assert body["counts"]["by_status"] == dict.fromkeys(
        ("pending", "in_progress", "done", "cancelled"), 65
    )
    assert body["total"] == 65
    body = _get(client, priority="high")
    assert sum(body["counts"]["by_status"].values()) == body["total"]


def test_assignees_are_distinct_non_null_and_scoped() -> None:
    client, _ = _client()
    assert _get(client)["assignees"] == ["w1", "w2"]
    tasks = _seed()
    for t in tasks:
        if t.project == "beta":
            t.assignee = "only-beta"
    client, _ = _client(tasks)
    assert _get(client, project="alpha")["assignees"] == ["w1"]
    assert _get(client, project="beta")["assignees"] == ["only-beta"]


def test_assignees_are_capped_at_200() -> None:
    tasks = [
        Task(id=f"x{i}", user_id="u", title="t", assignee=f"a{i:04d}", created_at=T0)
        for i in range(250)
    ]
    client, _ = _client(tasks)
    assert len(_get(client)["assignees"]) == 200


def test_sort_by_updated_at() -> None:
    client, pg = _client()
    body = _get(client, sort="-updated_at", limit=10)
    assert pg.last_query["sort"] == "-updated_at"  # type: ignore[attr-defined]
    assert body["tasks"][0]["id"] == "t0000"  # oldest created = most recently updated here
    updated = [t["updated_at"] for t in body["tasks"]]
    assert updated == sorted(updated, reverse=True)


def test_invalid_status_priority_sort_and_numbers_are_400() -> None:
    client, _ = _client()
    for params in (
        {"status": "bogus"},
        {"status": "pending,bogus"},
        {"priority": "urgent"},
        {"sort": "title"},
        {"sort": "created_at"},
        {"limit": "many"},
        {"offset": "1.5"},
    ):
        res = client.get("/dashboard/api/tasks", params=params)
        assert res.status_code == 400, params
        assert "error" in res.json()


def test_empty_table_still_answers() -> None:
    client, _ = _client([])
    body = _get(client)
    assert body == {
        "count": 0, "total": 0, "offset": 0, "tasks": [],
        "counts": {"by_status": {}}, "assignees": [],
    }


def test_storage_clauses_compile_to_the_expected_sql() -> None:
    """The real WHERE clauses; tests/integration runs them against Postgres."""
    from sqlalchemy import and_
    from sqlalchemy.dialects import postgresql

    from src.storage.postgres import TASK_UNASSIGNED, PostgresStorage

    def sql(**kw: Any) -> str:
        clauses = PostgresStorage._task_clauses(**kw)
        return str(and_(*clauses).compile(dialect=postgresql.dialect()))

    assert "tasks.assignee IS NULL" in sql(assignee=TASK_UNASSIGNED)
    assert "tasks.assignee = " in sql(assignee="w1")
    assert "tasks.status IN" in sql(statuses=[TaskStatus.PENDING, TaskStatus.DONE])
    assert "status" not in sql(project="alpha", user_id="u1", priority=TaskPriority.HIGH)
