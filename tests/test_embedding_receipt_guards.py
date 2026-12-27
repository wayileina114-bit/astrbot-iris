"""Reject malformed persisted embedding results without submitting new work."""

import json
import sqlite3
from unittest.mock import AsyncMock

import pytest

from scripts import compact_db_media_and_revisions as compact
from tests.test_r2_backup_binary_and_compaction import _create_stage_b_db
from tests.test_vector_reads_pruned_receipt import (
    QUERY,
    SIGNATURE,
    _insert_job,
    _make_event,
    _make_logical,
    _make_prepared,
    _make_provider,
    _make_request,
    setup_reads,  # noqa: F401
)

BAD = [
    None,
    [],
    "wrong",
    {"state": "unknown", "values": [1.0]},
    {"state": "requested", "pruned": True, "dim": 4},
    {"state": "acknowledged", "values": [1.0], "values_f32": "AAAA"},
    {"state": "acknowledged", "values": [1.0], "pruned": True},
    {"state": "acknowledged", "values_f32": "AAAA", "pruned": True},
    {"state": "acknowledged", "pruned": True, "dim": False},
    {"state": "acknowledged", "values": []},
    {"state": "acknowledged", "values": [0.0]},
    {"state": "acknowledged", "values": [True]},
    {"state": "acknowledged", "values": [float("inf")]},
    {"state": "acknowledged", "values": [10**500]},
]


def test_stage_b_never_rewrites_ambiguous_receipts(tmp_path):
    db = tmp_path / "bad.db"
    _create_stage_b_db(db, "{}")
    conn = sqlite3.connect(db)
    try:
        for obj in BAD:
            raw = json.dumps(obj)
            conn.execute(
                "UPDATE external_action_jobs SET receipt=? WHERE job_id='compact'",
                (raw,),
            )
            conn.commit()
            for apply in (False, True):
                report = compact._run_stage_b(conn, numeric_keep_hours=1, apply=apply)
                assert report.candidates <= 1
                assert report.skipped_invalid_json == 2
                assert (
                    conn.execute(
                        "SELECT receipt FROM external_action_jobs WHERE job_id='compact'"
                    ).fetchone()[0]
                    == raw
                )
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", BAD)
async def test_invalid_receipt_never_recomputes(setup_reads, bad):  # noqa: F811
    db, actions, reads = setup_reads
    await _insert_job(
        db, job_id="bad", request=_make_request(_make_logical()), receipt=bad
    )
    actions.authority.sources.read_many_in_session = AsyncMock(
        return_value={("msg-1", "rev-1"): {"state": "available"}}
    )
    actions.run = AsyncMock(side_effect=AssertionError("must not submit"))
    compute = AsyncMock(side_effect=AssertionError("must not recompute"))
    route = (_make_provider(dim=4), SIGNATURE, 5.0)
    with pytest.raises(ValueError):
        await reads._prepared_perform(
            _make_event(),
            "embedding",
            route,
            QUERY,
            compute=compute,
            authorize=AsyncMock(return_value=True),
            consumer_current=lambda: True,
            consumer_waiting=lambda: True,
            route_reader=lambda: route,
            prepared=_make_prepared(),
        )
    async with db.get_db() as session:
        result = await actions._status_in_session(session, _make_event(), "bad")
        assert result == {"state": "unknown", "retry_allowed": False}
    actions.run.assert_not_awaited()
    compute.assert_not_awaited()


def test_stage_b_rolls_back_when_a_selected_receipt_changes(tmp_path):
    db = tmp_path / "racing.db"
    _create_stage_b_db(db, '{"state":"acknowledged","values":[1.0]}')
    conn = sqlite3.connect(db)
    try:
        conn.execute("""CREATE TRIGGER change_during_prune AFTER UPDATE ON external_action_jobs
            WHEN NEW.job_id='legacy' BEGIN
                UPDATE external_action_jobs SET receipt='{}' WHERE job_id='compact';
            END""")
        conn.commit()
        before = conn.execute(
            "SELECT job_id,receipt FROM external_action_jobs ORDER BY job_id"
        ).fetchall()
        with pytest.raises(RuntimeError, match="changed"):
            compact._run_stage_b(conn, numeric_keep_hours=1, apply=True)
        assert (
            conn.execute(
                "SELECT job_id,receipt FROM external_action_jobs ORDER BY job_id"
            ).fetchall()
            == before
        )
    finally:
        conn.close()
