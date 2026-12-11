"""Payload index creation: the storage helper, the backfill plan/apply logic and
the admin script's exit codes, all against a fake Qdrant client."""
from __future__ import annotations

import importlib.util
import logging
import types
from pathlib import Path
from typing import Any

import pytest

from src.config import settings
from src.core.index import INDEX_PAYLOAD_SCHEMA
from src.storage import payload_indexes as pi
from src.storage.qdrant import (
    CONTENT_TEXT_INDEX,
    MEMORY_PAYLOAD_SCHEMA,
    QdrantStorage,
    schema_type,
)

MEM_TYPES = {f: schema_type(s) for f, s in MEMORY_PAYLOAD_SCHEMA.items()}


class FakeClient:
    """Just the AsyncQdrantClient calls the index code makes."""

    def __init__(self, collections: dict[str, tuple[int, dict[str, str]]]) -> None:
        self.cols = {n: {"points": p, "schema": dict(s)} for n, (p, s) in collections.items()}
        self.fail: set[tuple[str, str]] = set()  # (collection, field) that raise
        self.noop: set[tuple[str, str]] = set()  # accepted but never appears in the schema
        self.created: list[tuple[str, str, bool | None]] = []
        self.fail_read = False
        self.closed = False

    async def get_collections(self) -> Any:
        return types.SimpleNamespace(collections=[types.SimpleNamespace(name=n) for n in self.cols])

    async def get_collection(self, name: str) -> Any:
        if self.fail_read:
            raise RuntimeError("read failed")
        c = self.cols[name]
        return types.SimpleNamespace(
            points_count=c["points"],
            payload_schema={
                f: types.SimpleNamespace(data_type=types.SimpleNamespace(value=t))
                for f, t in c["schema"].items()
            },
        )

    async def create_payload_index(
        self, collection_name: str, field_name: str, field_schema: Any, wait: bool | None = None
    ) -> None:
        if (collection_name, field_name) in self.fail:
            raise RuntimeError(f"boom on {field_name}")
        self.created.append((collection_name, field_name, wait))
        if (collection_name, field_name) not in self.noop:
            self.cols[collection_name]["schema"][field_name] = schema_type(field_schema)

    async def close(self) -> None:
        self.closed = True


def _storage(client: FakeClient, name: str = "ctx_p") -> QdrantStorage:
    s = QdrantStorage(collection_name=name)
    s._client = client  # type: ignore[assignment]
    return s


# ── ensure_payload_indexes ──────────────────────────────────────────────────

async def test_a_failing_field_is_logged_at_error_and_returned_and_the_rest_are_created(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeClient({"ctx_p": (5, {})})
    client.fail.add(("ctx_p", "importance"))
    with caplog.at_level(logging.WARNING):
        failures = await _storage(client).ensure_payload_indexes(MEMORY_PAYLOAD_SCHEMA)
    assert [(f.collection, f.field, f.schema) for f in failures] == [
        ("ctx_p", "importance", "float")
    ]
    assert "boom on importance" in failures[0].error
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    msg = errors[0].getMessage()
    assert "ctx_p" in msg and "importance" in msg and "float" in msg
    done = {f for _, f, _ in client.created}
    assert done == set(MEMORY_PAYLOAD_SCHEMA) - {"importance"}


async def test_existing_indexes_are_skipped_and_a_type_mismatch_is_left_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Qdrant would silently REPLACE the user_id index if asked for another type.
    client = FakeClient({"ctx_p": (5, {"user_id": "integer", "project": "keyword"})})
    with caplog.at_level(logging.WARNING):
        failures = await _storage(client).ensure_payload_indexes(MEMORY_PAYLOAD_SCHEMA)
    assert failures == []
    done = {f for _, f, _ in client.created}
    assert "user_id" not in done and "project" not in done
    assert client.cols["ctx_p"]["schema"]["user_id"] == "integer"
    assert any("user_id" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


async def test_unreadable_schema_falls_back_to_creating_everything() -> None:
    client = FakeClient({"ctx_p": (5, {})})
    client.fail_read = True
    assert await _storage(client).ensure_payload_indexes(MEMORY_PAYLOAD_SCHEMA) == []
    assert {f for _, f, _ in client.created} == set(MEMORY_PAYLOAD_SCHEMA)


async def test_init_collection_logs_a_summary_and_does_not_crash(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", True)
    client = FakeClient({"ctx_p": (0, {})})
    client.fail |= {("ctx_p", "created_at"), ("ctx_p", "is_pinned")}

    async def exists(_: str) -> bool:
        return True

    client.collection_exists = exists  # type: ignore[attr-defined]
    with caplog.at_level(logging.ERROR):
        await _storage(client).init_collection()
    summary = [r.getMessage() for r in caplog.records if "2 payload index" in r.getMessage()]
    assert len(summary) == 1 and "created_at" in summary[0] and "is_pinned" in summary[0]


async def test_the_request_path_does_not_wait_for_index_builds() -> None:
    client = FakeClient({"ctx_p": (5, {})})
    await _storage(client).ensure_payload_indexes(MEMORY_PAYLOAD_SCHEMA)
    assert client.created and all(w is False for _, _, w in client.created)


async def test_init_collection_on_a_write_does_not_wait_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", True)
    client = FakeClient({"ctx_p": (0, {})})

    async def exists(_: str) -> bool:
        return True

    client.collection_exists = exists  # type: ignore[attr-defined]
    await _storage(client).init_collection()
    assert client.created and all(w is False for _, _, w in client.created)


async def test_first_touch_of_an_old_collection_does_not_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.core.project import ProjectManager

    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", True)
    client = FakeClient({"ctx_old": (5, {})})

    async def exists(_: str) -> bool:
        return True

    client.collection_exists = exists  # type: ignore[attr-defined]
    monkeypatch.setattr("src.storage.qdrant.AsyncQdrantClient", lambda **_: client)
    pm = ProjectManager(types.SimpleNamespace(), QdrantStorage())  # type: ignore[arg-type]
    await pm.get_storage_for("old")
    assert client.created and all(w is False for _, _, w in client.created)


async def test_the_admin_script_path_waits_for_every_index() -> None:
    client = FakeClient({"ctx_p": (5, {})})
    plans = await pi.plan_all(client)  # type: ignore[arg-type]
    await pi.apply_plans(client, plans, pause=0)  # type: ignore[arg-type]
    assert client.created and all(w is True for _, _, w in client.created)
    # and the storage helper waits when asked to
    other = FakeClient({"ctx_q": (5, {})})
    await _storage(other, "ctx_q").ensure_payload_indexes(MEMORY_PAYLOAD_SCHEMA, wait=True)
    assert all(w is True for _, _, w in other.created)


def test_the_memory_schema_has_the_new_indexes() -> None:
    assert MEM_TYPES["created_at"] == "datetime" and MEM_TYPES["importance"] == "float"
    assert MEM_TYPES["is_pinned"] == "bool"
    assert MEM_TYPES["metadata.origin"] == "keyword" and MEM_TYPES["metadata.type"] == "keyword"
    assert "content" not in MEMORY_PAYLOAD_SCHEMA


def test_the_content_text_index_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    mem = QdrantStorage(collection_name="ctx_p")
    assert "content" not in mem.payload_schema()
    monkeypatch.setattr(settings.qdrant, "content_text_index", True)
    assert schema_type(mem.payload_schema()["content"]) == "text"
    # the code index keeps its own schema either way
    assert QdrantStorage(collection_name="ctx_p__index").payload_schema() == INDEX_PAYLOAD_SCHEMA
    assert "created_at" not in QdrantStorage(collection_name="ctx_p__index").payload_schema()


def test_schema_type_reads_strings_enums_params_and_dicts() -> None:
    assert schema_type("keyword") == "keyword"
    assert schema_type(CONTENT_TEXT_INDEX) == "text"
    assert schema_type({"type": "text", "tokenizer": "word"}) == "text"
    assert schema_type(types.SimpleNamespace(value="bool")) == "bool"


# ── plan ────────────────────────────────────────────────────────────────────

async def test_plan_finds_missing_present_conflicts_and_skips_empty_and_foreign() -> None:
    client = FakeClient({
        "ctx_none": (10, {}),
        "ctx_part": (10, {"user_id": "keyword", "is_deprecated": "bool"}),
        "ctx_full": (10, dict(MEM_TYPES)),
        "ctx_conf": (10, {"created_at": "keyword"}),
        "ctx_empty": (0, {}),
        "ctx_code__index": (10, {"user_id": "keyword"}),
        "other_thing": (10, {}),
    })
    plans = {p.name: p for p in await pi.plan_all(client)}  # type: ignore[arg-type]
    assert "other_thing" not in plans
    assert set(plans["ctx_none"].missing) == set(MEMORY_PAYLOAD_SCHEMA)
    assert set(plans["ctx_part"].present) == {"user_id", "is_deprecated"}
    assert "user_id" not in plans["ctx_part"].missing
    assert plans["ctx_full"].done and plans["ctx_full"].missing == {}
    c = plans["ctx_conf"].conflicts[0]
    assert (c.field, c.have, c.want) == ("created_at", "keyword", "datetime")
    assert "created_at" not in plans["ctx_conf"].missing
    assert plans["ctx_empty"].skipped_empty and plans["ctx_empty"].missing == {}
    assert set(plans["ctx_code__index"].missing) == set(INDEX_PAYLOAD_SCHEMA) - {"user_id"}


async def test_plan_only_and_content_text() -> None:
    client = FakeClient({"ctx_a": (3, {}), "ctx_b": (3, {})})
    plans = await pi.plan_all(client, only=["ctx_b"], with_content_text=True)  # type: ignore[arg-type]
    assert [p.name for p in plans] == ["ctx_b"]
    assert schema_type(plans[0].missing["content"]) == "text"
    plain = await pi.plan_all(client, only=["ctx_b"])  # type: ignore[arg-type]
    assert "content" not in plain[0].missing


# ── apply ───────────────────────────────────────────────────────────────────

async def test_apply_creates_exactly_the_missing_waits_and_a_rerun_is_a_noop() -> None:
    client = FakeClient({"ctx_a": (5, {"user_id": "keyword"}), "ctx_b": (5, {})})
    sleeps: list[float] = []

    async def sleep(s: float) -> None:
        sleeps.append(s)

    plans = await pi.plan_all(client)  # type: ignore[arg-type]
    total = await pi.apply_plans(client, plans, pause=3.0, sleep=sleep)  # type: ignore[arg-type]
    assert total == (len(MEMORY_PAYLOAD_SCHEMA) - 1) + len(MEMORY_PAYLOAD_SCHEMA)
    assert all(w is True for _, _, w in client.created)
    assert ("ctx_a", "user_id", True) not in client.created
    assert sleeps == [3.0]  # between the two collections, not before the first
    again = await pi.plan_all(client)  # type: ignore[arg-type]
    n = len(client.created)
    assert await pi.apply_plans(client, again, pause=3.0, sleep=sleep) == 0  # type: ignore[arg-type]
    assert len(client.created) == n and sleeps == [3.0]


async def test_apply_stops_at_the_first_error_and_names_where() -> None:
    client = FakeClient({"ctx_a": (5, {}), "ctx_b": (5, {}), "ctx_c": (5, {})})
    client.fail.add(("ctx_b", "importance"))
    plans = await pi.plan_all(client)  # type: ignore[arg-type]
    with pytest.raises(pi.ApplyError) as e:
        await pi.apply_plans(client, plans, pause=0)  # type: ignore[arg-type]
    err = e.value
    assert (err.collection, err.field) == ("ctx_b", "importance") and "boom" in err.error
    assert err.created > len(MEMORY_PAYLOAD_SCHEMA)  # all of ctx_a plus part of ctx_b
    assert client.cols["ctx_c"]["schema"] == {}  # never reached


async def test_apply_verifies_against_the_re_read_schema() -> None:
    client = FakeClient({"ctx_a": (5, {})})
    client.noop.add(("ctx_a", "created_at"))
    plans = await pi.plan_all(client)  # type: ignore[arg-type]
    with pytest.raises(pi.ApplyError, match="not in payload_schema"):
        await pi.apply_plans(client, plans, pause=0)  # type: ignore[arg-type]


async def test_apply_never_touches_a_conflicting_index() -> None:
    client = FakeClient({"ctx_a": (5, {"created_at": "keyword"})})
    plans = await pi.plan_all(client)  # type: ignore[arg-type]
    await pi.apply_plans(client, plans, pause=0)  # type: ignore[arg-type]
    assert client.cols["ctx_a"]["schema"]["created_at"] == "keyword"
    assert all(f != "created_at" for _, f, _ in client.created)


# ── the script ──────────────────────────────────────────────────────────────

def _script() -> Any:
    path = Path(__file__).resolve().parents[1] / "scripts" / "ensure_payload_indexes.py"
    spec = importlib.util.spec_from_file_location("ensure_payload_indexes", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(monkeypatch: pytest.MonkeyPatch, client: FakeClient, *argv: str) -> int:
    mod = _script()
    monkeypatch.setattr(mod, "_client", lambda _args: client)
    return int(mod.main(["--pause", "0", *argv]))


def test_dry_run_changes_nothing_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient({"ctx_a": (7, {}), "ctx_empty": (0, {})})
    assert _run(monkeypatch, client) == 0
    out = capsys.readouterr().out
    assert client.created == [] and client.closed
    assert "ctx_a: 7 points" in out and "would create" in out and "DRY RUN" in out
    assert "ctx_empty: 0 points, skipped" in out and "1 empty (skipped)" in out


def test_dry_run_with_a_conflict_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient({"ctx_a": (7, {"created_at": "keyword"})})
    assert _run(monkeypatch, client) == 2
    assert "CONFLICT created_at" in capsys.readouterr().out
    assert client.created == []


def test_apply_exits_0_creates_and_a_second_run_has_nothing_to_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient({"ctx_a": (7, {}), "ctx_b": (7, dict(MEM_TYPES)), "ctx_e": (0, {})})
    assert _run(monkeypatch, client, "--apply") == 0
    out = capsys.readouterr().out
    assert f"DONE: {len(MEMORY_PAYLOAD_SCHEMA)} index(es) created across 1 collection(s)" in out
    assert {c for c, _, _ in client.created} == {"ctx_a"}
    n = len(client.created)
    assert _run(monkeypatch, client, "--apply") == 0
    assert len(client.created) == n
    assert "DONE: 0 index(es)" in capsys.readouterr().out


def test_apply_exits_1_on_an_error_and_says_where(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient({"ctx_a": (7, {}), "ctx_b": (7, {})})
    client.fail.add(("ctx_b", "is_pinned"))
    assert _run(monkeypatch, client, "--apply") == 1
    err = capsys.readouterr().err
    assert "STOPPED at ctx_b.is_pinned" in err and "boom on is_pinned" in err
    assert "1 of 2 collection(s) finished" in err


def test_apply_with_a_conflict_creates_the_rest_lists_it_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient({"ctx_a": (7, {"created_at": "keyword"}), "ctx_b": (7, {})})
    assert _run(monkeypatch, client, "--apply") == 2
    out = capsys.readouterr().out
    assert client.cols["ctx_a"]["schema"]["created_at"] == "keyword"  # untouched
    assert set(client.cols["ctx_b"]["schema"]) == set(MEMORY_PAYLOAD_SCHEMA)  # rest created
    tail = out.strip().splitlines()
    assert "CONFLICTS left untouched (1)" in out
    assert tail[-1].strip() == "ctx_a.created_at: indexed as keyword, schema wants datetime"


def test_a_conflict_with_nothing_else_to_create_still_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient({"ctx_a": (7, {**MEM_TYPES, "created_at": "keyword"})})
    assert _run(monkeypatch, client, "--apply") == 2
    assert "CONFLICTS left untouched (1)" in capsys.readouterr().out


def test_a_connection_error_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Down(FakeClient):
        async def get_collections(self) -> Any:
            raise ConnectionError("refused")

    assert _run(monkeypatch, Down({})) == 1
    assert "ConnectionError" in capsys.readouterr().err


def test_only_and_with_content_text(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient({"ctx_a": (7, {}), "ctx_b": (7, {})})
    assert _run(monkeypatch, client, "--apply", "--only", "ctx_b", "--with-content-text") == 0
    assert {c for c, _, _ in client.created} == {"ctx_b"}
    assert client.cols["ctx_b"]["schema"]["content"] == "text"


# ── --limit: backfill in batches ─────────────────────────────────────────────

def _needy(n: int) -> dict[str, tuple[int, dict[str, str]]]:
    return {f"ctx_n{i}": (7, {}) for i in range(1, n + 1)}


CONFLICT_EXIT = 2  # the one standing conflict keeps the exit code at 2


def test_limit_processes_n_needy_collections_then_the_next_n(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cols = {
        "ctx_a_complete": (7, dict(MEM_TYPES)),     # sorts first, already complete: not counted
        "ctx_b_conflict": (7, {**MEM_TYPES, "created_at": "keyword"}),  # nothing missing
        "ctx_c_empty": (0, {}),
        **_needy(5),
    }
    client = FakeClient(cols)
    assert _run(monkeypatch, client, "--apply", "--limit", "2") == CONFLICT_EXIT
    out = capsys.readouterr().out
    assert {c for c, _, _ in client.created} == {"ctx_n1", "ctx_n2"}
    assert "[1/2] ctx_n1" in out and "(remaining 4)" in out
    assert "[2/2] ctx_n2" in out and "(remaining 3)" in out
    assert "done 2, remaining 3" in out
    first = len(client.created)

    assert _run(monkeypatch, client, "--apply", "--limit", "2") == CONFLICT_EXIT
    out = capsys.readouterr().out
    assert {c for c, _, _ in client.created[first:]} == {"ctx_n3", "ctx_n4"}
    assert "done 2, remaining 1" in out

    assert _run(monkeypatch, client, "--apply", "--limit", "2") == CONFLICT_EXIT
    out = capsys.readouterr().out
    assert {c for c, _, _ in client.created[first:]} == {"ctx_n3", "ctx_n4", "ctx_n5"}
    assert "done 1, remaining 0" in out
    n = len(client.created)
    assert _run(monkeypatch, client, "--apply", "--limit", "2") == CONFLICT_EXIT
    assert len(client.created) == n and "done 0, remaining 0" in capsys.readouterr().out


def test_without_limit_everything_runs_and_reports_remaining_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient(_needy(3))
    assert _run(monkeypatch, client, "--apply") == 0
    assert {c for c, _, _ in client.created} == {"ctx_n1", "ctx_n2", "ctx_n3"}
    assert "done 3, remaining 0" in capsys.readouterr().out


def test_limit_larger_than_the_work_is_fine(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient(_needy(2))
    assert _run(monkeypatch, client, "--apply", "--limit", "50") == 0
    assert "done 2, remaining 0" in capsys.readouterr().out


def test_limit_must_be_positive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for bad in ("0", "-1", "x"):
        with pytest.raises(SystemExit) as exc:
            _run(monkeypatch, FakeClient(_needy(1)), "--apply", "--limit", bad)
        assert exc.value.code == 2
    assert "must be at least 1" in capsys.readouterr().err


def test_a_dry_run_with_limit_changes_nothing_and_says_what_apply_would_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient(_needy(5))
    assert _run(monkeypatch, client, "--limit", "2") == 0
    assert client.created == []
    assert "would process the first 2 of 5" in capsys.readouterr().out


def test_apply_with_limit_stops_at_the_first_failure_and_names_the_collection(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient(_needy(5))
    client.fail.add(("ctx_n2", "is_pinned"))
    assert _run(monkeypatch, client, "--apply", "--limit", "3") == 1
    captured = capsys.readouterr()
    assert "STOPPED at ctx_n2.is_pinned" in captured.err
    assert "done 1, remaining 4" in captured.err  # ctx_n1 finished; n2..n5 still need work
    touched = {c for c, _, _ in client.created}
    assert "ctx_n3" not in touched and "ctx_n4" not in touched  # nothing after the failure


def test_the_script_ignores_the_runtime_gate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings.qdrant, "build_indexes_on_existing", False)
    client = FakeClient(_needy(1))
    assert _run(monkeypatch, client, "--apply") == 0
    assert {c for c, _, _ in client.created} == {"ctx_n1"}
