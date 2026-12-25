"""Deterministic coverage for the owner-scoped desk capsule service."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from data.plugins.astrbot_plugin_cat_companion import desk_capsules
from data.plugins.astrbot_plugin_cat_companion.desk_capsules import DeskCapsuleService

OWNER = "owner-a"
PERSONA = "cat"
# Sunday and Monday separated by one second in Shanghai, still Sunday in UTC.
SUNDAY = datetime(2026, 12, 13, 15, 59, 59, tzinfo=timezone.utc).timestamp()
MONDAY = SUNDAY + 1
REFLECTION = "The desk held a drawing and a little music."
NOT_FOUND = (404, {"ok": False, "error": "not_found"})
WEEKLY_CAP = (429, {"ok": False, "error": "weekly_cap_reached", "local_week_key": "2026-W50"})


@pytest.fixture
def service(tmp_path):
    return DeskCapsuleService(tmp_path / "capsules #1" / "desk_capsules.db")


def fact(source_id="drawing-1", kind="drawing_done", label="Finished a drawing"):
    return {
        "source_kind": "life_fact",
        "source_id": source_id,
        "source_local_date": "2026-12-12",
        "fact_kind": kind,
        "label": label,
    }


async def seal(service, request_id="request-1", *, facts=None, generate=None, now=SUNDAY, owner=OWNER):
    return await service.seal_capsule(
        owner, PERSONA, request_id, eligible_facts=[fact()] if facts is None else facts,
        generate_fn=generate, now_ts=now,
    )


@pytest.mark.asyncio
async def test_list_is_read_only_and_envelopes_conceal_contents(service, monkeypatch):
    empty = {"v": 1, "sealed_count": 0, "envelopes": [], "current_seal_request": None}
    assert service.list_capsules(OWNER, PERSONA) == empty
    assert not service.db_path.parent.exists()

    status, result = await seal(service, generate=AsyncMock(return_value=REFLECTION))
    assert status == 200
    capsule_id = result["capsule_id"]
    connect = sqlite3.connect
    calls = []

    def connect_observer(*args, **kwargs):
        calls.append((args, kwargs))
        return connect(*args, **kwargs)

    with closing(connect(service.db_path)) as observer:
        before = list(observer.iterdump())
        version = observer.execute("PRAGMA data_version").fetchone()
        monkeypatch.setattr(desk_capsules.sqlite3, "connect", connect_observer)
        assert service.list_capsules(OWNER, PERSONA) == {
            "v": 1,
            "sealed_count": 1,
            "envelopes": [{
                "capsule_id": capsule_id, "state": "sealed", "date_bucket": "2026-12-13",
                "opened_at": None,
            }],
            "current_seal_request": {
                **result, "client_request_id": "request-1", "local_week_key": "2026-W50",
            },
        }
        expected_connection = ((service.db_path.resolve().as_uri() + "?mode=ro",), {
            "uri": True, "timeout": 5.0,
        })
        assert calls == [expected_connection]
        limited = service.list_capsules(OWNER, PERSONA, limit=0)
        assert limited["envelopes"] == []
        assert limited["sealed_count"] == 1
        assert service.list_capsules("other-owner", PERSONA) == empty
        assert service.list_capsules(OWNER, "other-persona") == empty
        assert list(observer.iterdump()) == before
        assert observer.execute("PRAGMA data_version").fetchone() == version


@pytest.mark.asyncio
async def test_seal_replay_conflict_and_local_monday_reset(service):
    generate = AsyncMock(return_value=REFLECTION)
    selected = [fact(), fact("music-1", "music_played", "Played a song"), fact("note-1", "desk_note")]
    facts = [fact("dream", "dream_saved"), fact("", "life_activity"), *selected[:1],
             fact(), *selected[1:], fact("overflow", "desk_ritual")]
    status, outcome = await seal(service, facts=facts, generate=generate)
    assert status == 200
    assert outcome == {
        "ok": True, "state": "sealed", "capsule_id": outcome["capsule_id"], "date_bucket": "2026-12-13",
    }
    generate.assert_awaited_once_with(selected)
    assert await seal(service, facts=selected[::-1], generate=generate) == (200, outcome)
    assert await seal(service, facts=[fact("different-drawing")], generate=generate) == (
        409, {"ok": False, "error": "request_conflict"},
    )
    assert await seal(service, "request-2", generate=generate) == WEEKLY_CAP
    assert await seal(service, facts=facts, generate=generate, now=MONDAY) == (200, outcome)
    generate.assert_awaited_once()

    status, next_outcome = await seal(service, "request-2", generate=generate, now=MONDAY)
    assert status == 200
    assert next_outcome["state"] == "sealed"
    assert next_outcome["capsule_id"] != outcome["capsule_id"]
    assert next_outcome["date_bucket"] == "2026-12-14"
    assert generate.await_count == 2
    with closing(sqlite3.connect(service.db_path)) as conn:
        assert conn.execute(
            "SELECT local_week_key FROM desk_capsule_seal_requests ORDER BY created_at"
        ).fetchall() == [("2026-W50",), ("2026-W51",)]
        assert conn.execute(
            "SELECT source_id FROM desk_capsule_sources WHERE capsule_id = ? ORDER BY rowid",
            (outcome["capsule_id"],),
        ).fetchall() == [(entry["source_id"],) for entry in selected]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", ["", " ", "x" * 65, "line\nbreak", "../path", None])
async def test_invalid_request_ids_do_not_reserve(service, request_id):
    generate = AsyncMock()
    assert (await seal(service, request_id, generate=generate))[0] == 400
    generate.assert_not_called()
    assert not service.db_path.exists()


@pytest.mark.asyncio
async def test_no_eligible_facts_replays_without_using_weekly_slot(service):
    generate = AsyncMock(return_value=REFLECTION)
    no_facts = [None, {}, fact("dream", "dream_saved"), fact("unknown", "invented"),
                {**fact(), "committed": False}, {**fact(), "source_local_date": "2026-02-30"},
                {**fact(), "owner_scope": "other-owner"}]
    unavailable = (200, {"ok": True, "state": "unavailable", "reason_code": "no_eligible_facts"})
    assert await seal(service, facts=no_facts, generate=generate) == unavailable
    assert await seal(service, "empty", facts=[], generate=generate) == unavailable
    assert service.list_capsules(OWNER, PERSONA)["current_seal_request"] is None
    generate.assert_not_called()

    assert (await seal(service, "eligible", generate=generate))[1]["state"] == "sealed"
    assert await seal(service, facts=[], generate=generate) == unavailable
    assert await seal(service, "empty-after-cap", facts=[], generate=generate) == unavailable
    assert (await seal(service, generate=generate))[0] == 409
    generate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["absent", "exception", "timeout", "empty", "oversized", "non_string"])
async def test_generation_failure_is_persisted_without_a_capsule(service, monkeypatch, failure):
    generate = None
    if failure == "timeout":
        generate = AsyncMock(return_value=REFLECTION)
        monkeypatch.setattr(desk_capsules, "_GENERATION_TIMEOUT", 0.0)
    elif failure == "exception":
        generate = AsyncMock(side_effect=RuntimeError("provider offline"))
    elif failure != "absent":
        generate = AsyncMock(return_value={"empty": " \n", "oversized": "x" * 241, "non_string": {}}[failure])

    expected = (200, {"ok": True, "state": "unavailable", "reason_code": "generation_unavailable"})
    assert await seal(service, generate=generate) == expected
    retry = AsyncMock(return_value=REFLECTION)
    assert await seal(service, generate=retry) == expected
    assert await seal(service, "another-request", generate=retry) == WEEKLY_CAP
    retry.assert_not_called()
    if generate is not None:
        generate.assert_called_once()
    with closing(sqlite3.connect(service.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM desk_time_capsules").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM desk_capsule_sources").fetchone() == (0,)
        assert conn.execute(
            "SELECT state, capsule_id, reason_code FROM desk_capsule_seal_requests"
        ).fetchall() == [("unavailable", None, "generation_unavailable")]


@pytest.mark.asyncio
async def test_running_request_is_committed_before_provider_and_blocks_other_attempts(service):
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def generate(selected):
        assert selected == [fact()]
        entered.set()
        await finish.wait()
        return REFLECTION

    pending = asyncio.create_task(seal(service, generate=generate))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        other_service = DeskCapsuleService(str(service.db_path))
        with closing(sqlite3.connect(service.db_path, timeout=0)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            assert conn.execute("SELECT state FROM desk_capsule_seal_requests").fetchone() == ("running",)
        assert other_service.list_capsules(OWNER, PERSONA)["current_seal_request"]["state"] == "running"
        retry = AsyncMock(return_value=REFLECTION)
        assert await seal(other_service, generate=retry) == (200, {"ok": True, "state": "running"})
        assert await seal(other_service, "concurrent", generate=retry) == WEEKLY_CAP
        retry.assert_not_called()
    finally:
        finish.set()
        status, result = await pending
    assert status == 200
    assert result["state"] == "sealed"


@pytest.mark.asyncio
async def test_open_and_archive_are_scoped_and_preserve_first_transition_times(service):
    assert service.open_capsule(OWNER, PERSONA, "missing", now_ts=SUNDAY) == NOT_FOUND
    _, result = await seal(service, generate=AsyncMock(return_value=REFLECTION))
    capsule_id = result["capsule_id"]
    assert service.open_capsule("other-owner", PERSONA, capsule_id, now_ts=SUNDAY) == NOT_FOUND
    assert service.open_capsule(OWNER, "other-persona", capsule_id, now_ts=SUNDAY) == NOT_FOUND
    assert service.archive_capsule("other-owner", PERSONA, capsule_id, now_ts=SUNDAY) == NOT_FOUND
    assert service.list_capsules(OWNER, PERSONA)["sealed_count"] == 1

    opened = service.open_capsule(OWNER, PERSONA, capsule_id, now_ts=MONDAY)
    assert opened == (200, {
        "ok": True, "capsule_id": capsule_id, "state": "opened", "date_bucket": "2026-12-13",
        "opened_at": MONDAY, "reflection_text": REFLECTION,
        "provenance": [{"date_bucket": "2026-12-12", "fact_kind": "drawing_done", "label": "Finished a drawing"}],
    })
    assert service.open_capsule(OWNER, PERSONA, capsule_id, now_ts=MONDAY + 1) == opened
    assert service.list_capsules(OWNER, PERSONA)["sealed_count"] == 0
    archived = (200, {"ok": True, "capsule_id": capsule_id, "state": "archived"})
    assert service.archive_capsule(OWNER, PERSONA, capsule_id, now_ts=MONDAY + 2) == archived
    assert service.archive_capsule(OWNER, PERSONA, capsule_id, now_ts=MONDAY + 3) == archived
    assert service.open_capsule(OWNER, PERSONA, capsule_id, now_ts=MONDAY + 4) == NOT_FOUND
    assert service.list_capsules(OWNER, PERSONA)["envelopes"] == []
    assert await seal(service, now=MONDAY + 4) == (200, result)
    with closing(sqlite3.connect(service.db_path)) as conn:
        assert conn.execute(
            "SELECT status, opened_at, archived_at, reflection_text FROM desk_time_capsules"
        ).fetchall() == [("archived", MONDAY, MONDAY + 2, "")]
        assert conn.execute("SELECT COUNT(*) FROM desk_capsule_sources").fetchone() == (0,)


@pytest.mark.asyncio
async def test_owners_can_reuse_the_same_persona_and_request_id(service):
    generate = AsyncMock(side_effect=["First owner's reflection", "Second owner's reflection"])
    status_a, a = await seal(service, generate=generate)
    status_b, b = await seal(service, facts=[fact("different-drawing")], generate=generate, owner="owner-b")
    assert status_a == status_b == 200
    assert a["capsule_id"] != b["capsule_id"]
    assert service.open_capsule(OWNER, PERSONA, b["capsule_id"]) == NOT_FOUND
    assert service.open_capsule("owner-b", PERSONA, a["capsule_id"]) == NOT_FOUND
    assert service.archive_capsule("owner-b", PERSONA, b["capsule_id"], now_ts=MONDAY)[0] == 200
    assert service.open_capsule(OWNER, PERSONA, a["capsule_id"], now_ts=MONDAY)[1]["reflection_text"] == "First owner's reflection"
    assert generate.await_count == 2
