"""Track B Impulse leasing, daily budget, recovery, and owner-only selection."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from threading import Barrier
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.proactive_schedule import select_owner_share_impulse
from astrbot.core.companion.soul.sleep_memory import SleepMemoryEngine
from astrbot.core.companion.soul.store import SoulStateStore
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


@pytest.fixture
def store(tmp_path):
    return VitalityEventStore(tmp_path / "soul.db")


def enqueue(store, event_id="first", kind="drawing_done", now_ts=NOW):
    assert store.enqueue_impulse(
        Impulse(event_id, PERSONA, kind, "私人正文，不应出现在分享上下文", now_ts),
        now_ts=now_ts,
    )


def row(store, event_id):
    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM vitality_impulses WHERE persona_id=? AND impulse_id=?",
            (PERSONA, event_id),
        ).fetchone()


def begin(store, lease, local_date=DAY, now_ts=NOW):
    return store.begin_attempt(
        lease.persona_id, lease.impulse_id, lease.lease_token,
        f"attempt:{lease.impulse_id}", local_date, now_ts,
    )


def select(store, **gates):
    return select_owner_share_impulse(
        PERSONA, local_date=DAY, now_ts=NOW, event_store=store, **gates,
    )


def test_concurrent_owner_claims_lease_only_one_of_two_pending_impulses(store):
    enqueue(store)
    enqueue(store, "second", "dream_saved")
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=5)
        return select(
            VitalityEventStore(store.db_path), enabled=True, target_is_verified_owner_dm=True,
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(claim) for _ in range(2)]
        claims = [future.result(timeout=15) for future in futures]
    assert claims.count(None) == 1
    assert next(lease for lease in claims if lease is not None).impulse_id == "first"
    assert row(store, "second")["state"] == "pending"


def test_delivered_attempt_uses_daily_budget_and_persists_acceptance(store):
    enqueue(store)
    enqueue(store, "second", "dream_saved")
    first = store.claim_next_impulse(PERSONA, now_ts=NOW)
    assert first is not None and first.state == "leased"
    assert not store.mark_delivered(first, now_ts=NOW)
    assert not store.mark_uncertain(first)
    assert begin(store, first)
    assert not begin(store, first)
    attempting = row(store, "first")
    assert (attempting["state"], attempting["attempt_id"], attempting["local_date"]) == (
        "attempting", "attempt:first", DAY,
    )
    assert store.mark_delivered(first, now_ts=NOW + 1)
    delivered = row(store, "first")
    assert (delivered["state"], delivered["local_date"], delivered["delivered_at"]) == (
        "delivered", DAY, NOW + 1,
    )
    assert select(store, enabled=True, target_is_verified_owner_dm=True) is None
    assert row(store, "second")["state"] == "pending"
    second = store.claim_next_impulse(PERSONA, now_ts=NOW + 2)
    assert second is not None
    assert not begin(store, second, now_ts=NOW + 2)
    assert row(store, "second")["state"] == "leased"
    assert begin(store, second, NEXT_DAY, NOW + 600)


def test_concurrent_attempts_on_distinct_leases_charge_the_budget_once(store):
    enqueue(store)
    enqueue(store, "second", "dream_saved")
    first = store.claim_next_impulse(PERSONA, now_ts=NOW)
    second = store.claim_next_impulse(PERSONA, now_ts=NOW)
    assert first is not None and second is not None
    barrier = Barrier(2)

    def attempt(lease):
        barrier.wait(timeout=5)
        return begin(VitalityEventStore(store.db_path), lease)

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(attempt, lease) for lease in (first, second)]
        assert sorted(future.result(timeout=15) for future in futures) == [False, True]
    assert {row(store, event_id)["state"] for event_id in ("first", "second")} == {
        "leased", "attempting",
    }


def test_recovery_preserves_uncertain_attempt_budget_and_expires_old_lease(store):
    enqueue(store, "old", "desk_note", NOW - IMPULSE_TTL + 1)
    old = store.claim_next_impulse(PERSONA, now_ts=NOW)
    assert old is not None
    enqueue(store)
    enqueue(store, "second", "dream_saved")
    first = store.claim_next_impulse(PERSONA, now_ts=NOW)
    assert first is not None and begin(store, first)

    recovered = VitalityEventStore(store.db_path)
    assert recovered.recover_interrupted_attempts(PERSONA, NOW + 2) == 1
    assert recovered.recover_interrupted_attempts(PERSONA, NOW + 3) == 0
    uncertain = row(recovered, "first")
    assert (uncertain["state"], uncertain["local_date"], uncertain["delivered_at"]) == (
        "uncertain", DAY, None,
    )
    assert row(recovered, "old")["state"] == "expired"
    assert not recovered.mark_delivered(first, now_ts=NOW + 3)
    second = recovered.claim_next_impulse(PERSONA, now_ts=NOW + 3)
    assert second is not None and second.impulse_id == "second"
    assert not begin(recovered, second, now_ts=NOW + 3)
    assert begin(recovered, second, NEXT_DAY, NOW + 600)


@pytest.mark.parametrize("gates", [
    {"target_is_verified_owner_dm": True},
    {"enabled": True, "quiet_active": True, "target_is_verified_owner_dm": True},
    {"enabled": True, "active_owner_turn": True, "target_is_verified_owner_dm": True},
    {"enabled": True, "target_is_verified_owner_dm": False},
])
def test_owner_share_gates_return_before_opening_store(store, gates):
    assert select(store, **gates) is None
    assert not store.db_path.exists()


def test_enabled_verified_owner_dm_claims_with_a_fixed_safe_label(store):
    enqueue(store, kind="dream_saved")
    lease = select(store, enabled=True, target_is_verified_owner_dm=True)
    assert lease is not None and lease.state == "leased"
    assert lease.lease_token and lease.safe_label == FACT_LABELS["dream_saved"]
    assert row(store, "first")["state"] == "leased"
    assert row(store, "first")["attempt_id"] is None


def test_legacy_impulse_schema_is_upgraded_without_losing_events(store):
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("""CREATE TABLE vitality_impulses (
            impulse_id TEXT NOT NULL, persona_id TEXT NOT NULL,
            kind TEXT NOT NULL, safe_label TEXT NOT NULL, created_at REAL NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('pending','leased','delivered','uncertain')),
            lease_token TEXT NOT NULL, PRIMARY KEY(persona_id, impulse_id)
        )""")
        conn.execute("""CREATE INDEX idx_vitality_impulses_queue
            ON vitality_impulses (persona_id, created_at, impulse_id)""")
        conn.executemany("INSERT INTO vitality_impulses VALUES (?,?,?,?,?,?,?)", [
            ("first", PERSONA, "drawing_done", "画完了", NOW, "pending", ""),
            ("legacy", PERSONA, "dream_saved", "记下梦了", NOW, "delivered", "old-token"),
        ])
    lease = store.claim_next_impulse(PERSONA, now_ts=NOW)
    assert lease is not None and lease.impulse_id == "first"
    assert begin(store, lease)
    assert store.mark_delivered(lease, now_ts=NOW)
    assert row(store, "legacy")["state"] == "delivered"
    assert row(store, "legacy")["local_date"] is None


@pytest.mark.asyncio
async def test_saved_dream_produces_a_stable_impulse_with_only_the_fixed_label(store):
    soul = SoulStateStore(store.db_path)
    engine = SleepMemoryEngine(soul)
    try:
        dream = await engine.dream_now(
            persona_id=PERSONA, now_ts=NOW,
            records=[{"memory_id": "m1", "summary": "窗边的纸船"}],
            dream_generator=AsyncMock(return_value={
                "title": "秘密纸船", "narrative": "夜里我看见纸船漂过月光。" * 6,
                "atmosphere_tags": ["安静", "月色"],
            }),
        )
        assert dream is not None
        event_id = f"dream:{dream['dream_id']}"
        await engine._record_dream_fact(dream)
        facts = store.list_day_facts(PERSONA, NOW, NOW + 1)
        assert [fact.event_id for fact in facts] == [event_id]
        impulse = row(store, event_id)
        assert impulse["kind"] == "dream_saved"
        assert impulse["safe_label"] == FACT_LABELS["dream_saved"]
        assert impulse["state"] == "pending"
    finally:
        soul.close()
