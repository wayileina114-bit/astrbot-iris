"""Read-only preview, protocol receipts, and the durable owner-share boundary."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from threading import Barrier
from unittest.mock import AsyncMock, patch

import pytest

from astrbot.core.companion.proactive_schedule import (
    ShareTransportReceipt,
    execute_owner_share_handoff,
    parse_onebot_private_receipt,
    preview_owner_share,
)
from astrbot.core.companion.soul.vitality_events import (
    FACT_LABELS,
    IMPULSE_TTL,
    Impulse,
    VitalityEventStore,
)

PERSONA = "cat"
DAY = "2030-01-15"
NEXT_DAY = "2030-01-16"
NOW = datetime(2030, 1, 15, 23, 55, tzinfo=UTC).timestamp()
OPEN_GATES = {
    "enabled": True,
    "quiet_active": False,
    "active_owner_turn": False,
    "target_is_verified_owner_dm": True,
    "adapter_supports_receipt": True,
}
ROUTE = "verified-owner-route"
ACCEPTED = parse_onebot_private_receipt({"message_id": 9981}, verified_route=ROUTE)


@pytest.fixture
def store(tmp_path):
    return VitalityEventStore(tmp_path / "soul.db")


def enqueue(store, impulse_id="first", kind="drawing_done", created_at=NOW):
    assert store.enqueue_impulse(
        Impulse(impulse_id, PERSONA, kind, "私人正文 https://example.org", created_at),
        now_ts=created_at,
    )


def read_queue(store):
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return {
            row["impulse_id"]: dict(row)
            for row in conn.execute("SELECT * FROM vitality_impulses")
        }


def preview(store, *, local_date=DAY, now_ts=NOW, gates=OPEN_GATES):
    return preview_owner_share(
        PERSONA, local_date=local_date, now_ts=now_ts, event_store=store, **gates
    )


async def handoff(
    store,
    generate,
    transport,
    *,
    local_date=DAY,
    now_ts=NOW,
    gates=OPEN_GATES,
    **options,
):
    return await execute_owner_share_handoff(
        PERSONA,
        local_date=local_date,
        now_ts=now_ts,
        event_store=store,
        generate_fn=generate,
        transport_fn=transport,
        **(gates | options),
    )


def test_preview_opens_read_only_and_exposes_only_fixed_metadata(store, monkeypatch):
    enqueue(store, "expired", "desk_note", NOW - IMPULSE_TTL)
    enqueue(store, created_at=NOW - 3600)
    enqueue(store, "future", "dream_saved", NOW + 1)
    before = read_queue(store)
    real_connect = sqlite3.connect
    seen = []

    def checked_connect(database, *args, **kwargs):
        assert kwargs.get("uri") is True and database.endswith("?mode=ro")
        conn = real_connect(database, *args, **kwargs)

        def authorize(action, *_):
            seen.append(action)
            return (
                sqlite3.SQLITE_OK
                if action
                in {
                    sqlite3.SQLITE_PRAGMA,
                    sqlite3.SQLITE_READ,
                    sqlite3.SQLITE_SELECT,
                    sqlite3.SQLITE_TRANSACTION,
                    sqlite3.SQLITE_FUNCTION,
                }
                else sqlite3.SQLITE_DENY
            )

        conn.set_authorizer(authorize)
        return conn

    with (
        monkeypatch.context() as mp,
        patch.object(store, "claim_next_impulse") as claim,
        patch.object(store, "begin_attempt") as begin,
        patch(
            "astrbot.core.companion.soul.share_seam.execute_owner_share_handoff",
            new_callable=AsyncMock,
        ) as execute,
    ):
        mp.setattr(sqlite3, "connect", checked_connect)
        result = preview(store)
        claim.assert_not_called()
        begin.assert_not_called()
        execute.assert_not_called()

    assert sqlite3.SQLITE_SELECT in seen
    assert result == {
        "v": 1,
        "eligible": True,
        "enabled": True,
        "reason_codes": [],
        "candidate": {
            "kind": "drawing_done",
            "age_bucket": "1h_to_6h",
            "label": FACT_LABELS["drawing_done"],
        },
        "daily_attempts_used": 0,
        "daily_attempt_cap": 1,
    }
    assert read_queue(store) == before


def test_preview_defaults_off_without_creating_a_database(store):
    result = preview(store, gates={})
    assert result["eligible"] is result["enabled"] is False
    assert "disabled" in result["reason_codes"]
    assert result["candidate"] is None
    assert result["daily_attempts_used"] == 0
    assert not store.db_path.exists()


@pytest.mark.parametrize(
    "raw",
    [
        True,
        False,
        None,
        {},
        {"message_id": True},
        {"message_id": "  "},
        {"message_id": 1.5},
        {"data": {"message_id": 9981}},
        {"status": "failed", "message_id": 9981},
        {"status": "ok", "retcode": 100, "data": {"message_id": 9981}},
    ],
)
def test_receipt_rejects_ambiguous_or_failed_protocol_results(raw):
    receipt = parse_onebot_private_receipt(raw, verified_route=ROUTE)
    assert receipt.status in {"unknown", "not_sent"}
    assert receipt.protocol_message_id == ""


@pytest.mark.parametrize(
    "raw",
    [
        {"message_id": 9981},
        {"status": "ok", "retcode": 0, "data": {"message_id": "9981"}},
    ],
)
def test_receipt_accepts_a_real_message_id(raw):
    assert parse_onebot_private_receipt(
        raw, verified_route=ROUTE
    ) == ShareTransportReceipt("accepted", "9981", ROUTE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gate", "value", "reason"),
    [
        ("enabled", False, "disabled"),
        ("quiet_active", True, "quiet_active"),
        ("active_owner_turn", True, "active_owner_turn"),
        ("target_is_verified_owner_dm", False, "unverified_owner_dm"),
        ("adapter_supports_receipt", False, "adapter_no_receipt"),
    ],
)
async def test_initial_gate_failures_do_not_open_the_database(
    store, gate, value, reason
):
    generate, transport = AsyncMock(), AsyncMock()
    assert await handoff(
        store, generate, transport, gates=OPEN_GATES | {gate: value}
    ) == {
        "status": "blocked",
        "reason": reason,
    }
    assert not store.db_path.exists()
    generate.assert_not_called()
    transport.assert_not_called()


def test_concurrent_workers_cannot_spend_the_same_daily_budget(store):
    enqueue(store)
    enqueue(store, "second", "dream_saved")
    ready = Barrier(2)

    async def transport(impulse, text):
        row = read_queue(store)[impulse.impulse_id]
        assert row["state"] == "attempting"
        assert row["attempt_id"] and row["local_date"] == DAY
        assert text == "Provider-generated share"
        return ACCEPTED

    def worker():
        generate = AsyncMock(return_value="Provider-generated share")
        sender = AsyncMock(side_effect=transport)
        ready.wait(timeout=5)
        result = asyncio.run(
            handoff(VitalityEventStore(store.db_path), generate, sender)
        )
        return result["status"], generate.await_count, sender.await_count

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(worker) for _ in range(2)]
        assert sorted(future.result(timeout=15) for future in futures) == [
            ("delivered", 1, 1),
            ("skipped", 0, 0),
        ]
    rows = read_queue(store)
    assert rows["first"]["state"] == "delivered"
    assert rows["second"]["state"] == "pending"
    assert preview(store)["daily_attempts_used"] == 1


@pytest.mark.asyncio
async def test_interrupted_handoff_remains_terminal_after_recovery(store):
    enqueue(store)
    enqueue(store, "second", "dream_saved")
    started = asyncio.Event()

    async def interrupted(impulse, _text):
        assert read_queue(store)[impulse.impulse_id]["state"] == "attempting"
        started.set()
        await asyncio.Event().wait()

    generate = AsyncMock(return_value="Provider-generated share")
    task = asyncio.create_task(handoff(store, generate, interrupted))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert read_queue(store)["first"]["state"] == "attempting"
    assert preview(store)["daily_attempts_used"] == 1

    restarted = VitalityEventStore(store.db_path)
    assert restarted.recover_interrupted_attempts(PERSONA, NOW + 1) == 1
    assert restarted.recover_interrupted_attempts(PERSONA, NOW + 2) == 0
    generate.reset_mock()
    sender = AsyncMock(return_value=ACCEPTED)
    assert (await handoff(restarted, generate, sender, now_ts=NOW + 2))[
        "status"
    ] == "skipped"
    generate.assert_not_called()
    sender.assert_not_called()
    assert read_queue(store)["first"]["state"] == "uncertain"

    assert (
        await handoff(
            restarted, generate, sender, local_date=NEXT_DAY, now_ts=NOW + 300
        )
    )["status"] == "delivered"
    assert [call.args[0].impulse_id for call in sender.await_args_list] == ["second"]
    assert read_queue(store)["first"]["state"] == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gate", "value", "reason"),
    [
        ("enabled", False, "disabled"),
        ("quiet_active", True, "quiet_active"),
        ("target_is_verified_owner_dm", False, "unverified_owner_dm"),
    ],
)
async def test_live_gate_changes_release_the_unspent_lease(store, gate, value, reason):
    enqueue(store)
    live = dict(OPEN_GATES)

    async def generate(impulse):
        assert impulse.safe_label == FACT_LABELS["drawing_done"]
        live[gate] = value
        return "Provider-generated share"

    sender = AsyncMock()
    with patch.object(store, "begin_attempt", wraps=store.begin_attempt) as begin:
        result = await handoff(store, generate, sender, recheck_gates=live.copy)
        begin.assert_not_called()
    assert result == {"status": "blocked", "reason": reason}
    sender.assert_not_called()
    assert_unspent(store)


def assert_unspent(store):
    row = read_queue(store)["first"]
    assert (row["state"], row["lease_token"], row["attempt_id"], row["local_date"]) == (
        "pending",
        "",
        None,
        None,
    )
    assert preview(store)["daily_attempts_used"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("error", "generation_failed"),
        ("timeout", "generation_timeout"),
        ("none", "empty_generation"),
        ("blank", "empty_generation"),
    ],
)
async def test_provider_failure_releases_without_sending_a_template(
    store, failure, reason
):
    enqueue(store)

    async def generate(_impulse):
        if failure == "error":
            raise RuntimeError("provider offline")
        if failure == "timeout":
            await asyncio.Event().wait()
        return "   " if failure == "blank" else None

    sender = AsyncMock()
    assert await handoff(store, generate, sender, generation_timeout_seconds=0) == {
        "status": "skipped",
        "reason": reason,
    }
    sender.assert_not_called()
    assert_unspent(store)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["not_sent", "unknown", "error", "timeout", "bare_true"]
)
async def test_unconfirmed_transport_spends_the_budget_and_is_terminal(store, outcome):
    enqueue(store)
    enqueue(store, "second", "dream_saved")
    generate = AsyncMock(return_value="Provider-generated share")

    async def transport(_impulse, _text):
        if outcome == "error":
            raise OSError("disconnected")
        if outcome == "timeout":
            await asyncio.Event().wait()
        if outcome == "bare_true":
            return True
        return ShareTransportReceipt(outcome)

    sender = AsyncMock(side_effect=transport)
    assert await handoff(store, generate, sender, transport_timeout_seconds=0) == {
        "status": "uncertain"
    }
    assert read_queue(store)["first"]["state"] == "uncertain"
    assert (await handoff(store, generate, sender))["status"] == "skipped"
    sender.assert_awaited_once()
    assert preview(store)["daily_attempts_used"] == 1


@pytest.mark.asyncio
async def test_midnight_grants_a_fresh_budget_for_a_different_impulse(store):
    enqueue(store)
    enqueue(store, "second", "dream_saved")
    generate = AsyncMock(return_value="Provider-generated share")
    sender = AsyncMock(return_value=ACCEPTED)
    assert await handoff(store, generate, sender) == {"status": "delivered"}
    assert "daily_attempt_cap_reached" in preview(store)["reason_codes"]
    assert (await handoff(store, generate, sender, now_ts=NOW + 299))[
        "status"
    ] == "skipped"

    new_day = preview(store, local_date=NEXT_DAY, now_ts=NOW + 300)
    assert new_day["eligible"] and new_day["daily_attempts_used"] == 0
    assert await handoff(
        store, generate, sender, local_date=NEXT_DAY, now_ts=NOW + 300
    ) == {"status": "delivered"}
    assert [call.args[0].impulse_id for call in sender.await_args_list] == [
        "first",
        "second",
    ]
    rows = read_queue(store)
    assert (rows["first"]["local_date"], rows["second"]["local_date"]) == (
        DAY,
        NEXT_DAY,
    )
