from __future__ import annotations

from datetime import UTC, datetime, timedelta

from src.models.task import Task, TaskPriority, TaskStatus
from src.storage.postgres import TASK_UNASSIGNED, PostgresStorage, TaskRow


async def _seed(pg: PostgresStorage, n: int = 130) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    async with pg._session_factory() as session:
        for i in range(n):
            session.add(
                TaskRow(
                    id=f"t{i:04d}",
                    user_id="u1" if i % 4 else "u2",
                    title=f"task {i}",
                    status=["pending", "in_progress", "done", "cancelled"][i % 4],
                    priority=["low", "medium", "high"][i % 3],
                    project="alpha" if i % 2 else "beta",
                    assignee=None if i % 5 == 0 else "w1",
                    created_at=base + timedelta(minutes=i),
                    updated_at=base + timedelta(minutes=n - i),
                )
            )
        await session.commit()


async def test_query_pages_in_sql_past_100_with_exact_totals(storage: PostgresStorage) -> None:
    await _seed(storage)
    page = await storage.task_query(offset=100, limit=50)
    assert [t.id for t in page][:2] == ["t0029", "t0028"]  # newest first; 130 rows, 100 skipped
    assert len(page) == 30
    assert await storage.task_count() == 130
    assert await storage.task_count(statuses=[TaskStatus.PENDING, TaskStatus.DONE]) == 65


async def test_filters_unassigned_and_counts_ignore_status(storage: PostgresStorage) -> None:
    await _seed(storage)
    none = await storage.task_query(assignee=TASK_UNASSIGNED, limit=200)
    assert len(none) == 26 and all(t.assignee is None for t in none)
    high = await storage.task_count(priority=TaskPriority.HIGH, project="alpha", user_id="u1")
    assert high == len(
        await storage.task_query(
            priority=TaskPriority.HIGH, project="alpha", user_id="u1", limit=200
        )
    )
    counts = await storage.task_status_counts(project="alpha")
    assert sum(counts.values()) == 65 and set(counts) == {"in_progress", "cancelled"}
    assert await storage.task_assignees() == ["w1"]


async def test_sort_by_updated_at_and_default_task_add(storage: PostgresStorage) -> None:
    await _seed(storage, 10)
    first = (await storage.task_query(sort="-updated_at", limit=1))[0]
    assert first.id == "t0000"
    added = await storage.task_add(Task(user_id="u9", title="fresh"))
    assert (await storage.task_query(limit=1))[0].id == added.id
