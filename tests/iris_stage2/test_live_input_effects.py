"""Check delayed callbacks and authenticated historical reads against durable side effects."""

import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from astrbot.api.event import MessageChain
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_continuity_history import revise
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_input_batch import LookupWire, _adapter, _convert, _raw
from tests.iris_stage2.test_qq_turn import PERSONA


def _private(mid, body, reply=None):
    raw = _raw(mid, body, time.time(), reply=reply)
    raw.pop("group_id")
    raw.update(message_type="private", sub_type="friend")
    return raw


async def _prepare(c, event):
    request = ProviderRequest(
        conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
    )
    await c.hooks.prepare(event, request)
    assert event.get_extra("_companion_prepared") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected", [False, True])
async def test_old_stream_cannot_revise_after_explicit_owner_correction(
    channels, tmp_path, corrected
):
    """#14. Preserve the acknowledged first segment across a late stale final callback."""
    c = channels
    wire = LookupWire(tmp_path)
    adapter = _adapter(c.ctx, wire)
    now = time.time()
    _, base = await revise(c, "900", "说好在车站见", "车站见", now - 300)
    stale = await _convert(adapter, _private(901, "改到公园见吧"))
    async with c.source.bind(stale):
        await _prepare(c, stale)
        await stale.send(MessageChain().message("听到了"))
        assert len(wire.sends) == 1 and "听到了" in str(wire.sends)
        if corrected:
            correction, new = await revise(
                c, "902", "改口了，还是在书店见面", "在书店见面", now + 1, base
            )
        else:
            correction, new = stale, base
        stale.set_extra(
            "companion_feedback",
            {
                "memory": [
                    {
                        "operation": "revise",
                        "expected_revision": base["revision"],
                        "memory_id": base["memory_id"],
                        "type": "fact",
                        "key": "arrival",
                        "content": "在公园见面",
                        "source_ids": ["901"],
                    }
                ]
            },
        )
        c.hooks.completed(
            stale, LLMResponse(role="assistant", completion_text="听到了，公园见")
        )
        await stale.get_extra("_companion_commit_task")
        assert (
            stale.get_extra("companion_feedback_receipt")["state"] == "committed"
        ) == (not corrected)
        audit = await c.companion.memory.read_revision_history(
            correction, new["memory_id"]
        )
        assert ("在书店见面" in str(audit)) == corrected
        assert ("在公园见面" in str(audit)) != corrected
        assert (await c.source.read(stale, "8101"))["text"] == "听到了"
        assert len(wire.sends) == 1


@pytest.mark.asyncio
async def test_qq_affect_and_authenticated_lookup_then_desk_read(channels, tmp_path):
    """#32. Check the effect table and mood history independently of API counters."""
    c = channels
    wire = LookupWire(tmp_path)
    adapter = _adapter(c.ctx, wire)
    wire.history[801] = _private(801, "今天收到好消息，好开心")
    first = await _convert(adapter, wire.history[801])
    async with c.source.bind(first):
        await _prepare(c, first)
        feedback = {"affect": [{"source_id": "801", "mood": {"warmth": 0.8}}]}
        first.set_extra("companion_feedback", feedback)
        c.hooks.completed(first, LLMResponse(role="assistant", completion_text=""))
        await first.get_extra("_companion_commit_task")
        assert first.get_extra("companion_feedback_receipt")["state"] == "committed"
        state = await c.soul.store.get_mood_state(PERSONA)
        assert state is not None
        history = await c.soul.store.get_mood_history(PERSONA)
        assert history
        # Repeating the same late callback must not apply the same QQ event twice.
        await c.hooks._commit(first, feedback)
        assert (
            first.get_extra("companion_feedback_receipt")["affect"][0]["state"]
            == "duplicate"
        )
    second = await _convert(adapter, _private(802, "说的是这个", reply=801))
    async with c.source.bind(second):
        assert await c.source.wait_for_source(second, "802")
        quote = await c.source.read(second, "801")
        assert quote["text"] == "今天收到好消息，好开心"
        assert wire.lookups == [801]
    for _ in range(2):
        status, desk = await call_real_page(c.page.page_desk_state)
        assert status == 200
        assert desk["mood"]["warmth"] == pytest.approx(state["warmth"], abs=0.001)
        status, snapshot = await call_real_page(c.page.page_mri_snapshot)
        assert status == 200
        assert snapshot["mood_vector"]["warmth"] == pytest.approx(
            state["warmth"], abs=0.001
        )
    assert await c.soul.store.get_mood_history(PERSONA) == history
    assert await c.soul.store.get_mood_state(PERSONA) == state
    with closing(sqlite3.connect(c.soul.store.db_path)) as db:
        assert db.execute(
            "SELECT event_id FROM vitality_event_dedupe WHERE kind='chat_affect' AND persona_id=?",
            (PERSONA,),
        ).fetchall() == [("chat_affect:801",)]
    assert not wire.sends


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        {"source_id": "777_missing"},
        {"source_id": "801", "actor_id": "wrong"},
        {"source_id": "801", "target_id": "wrong"},
        {"source_id": "801", "revision": 0},
        # GAP-06.4a: malformed schema-less / unsourced structured objects MUST NOT bypass validation
        {"unknown_field": 1},
        {"actor_id": "200"},
        {"revision": 0},
    ],
)
async def test_unverified_affect_never_reaches_living_state(channels, tmp_path, invalid):
    c = channels
    wire = LookupWire(tmp_path)
    adapter = _adapter(c.ctx, wire)
    first = await _convert(adapter, _private(801, "今天收到好消息，好开心"))
    async with c.source.bind(first):
        await _prepare(c, first)
        before = await c.soul.store.get_mood_history(PERSONA)
        await c.hooks._commit(first, {"affect": [{**invalid, "mood": {"warmth": 0.8}}]})
        assert first.get_extra("companion_feedback_receipt")["state"] == "unavailable"
        assert before == await c.soul.store.get_mood_history(PERSONA)
        await c.hooks._commit(first, {"affect": [{"source_id": "801", "mood": {"warmth": 0.8}}]})
        assert len(await c.soul.store.get_mood_history(PERSONA)) == len(before) + 1


@pytest.mark.asyncio
async def test_legacy_unsourced_affect_compat_and_crash_recovery_reconciler(
    channels, tmp_path, monkeypatch
):
    """GAP-06.4a & GAP-06.4b: Legitimate legacy mood map without source_id remains supported,
    malformed unsourced objects are rejected, and a crash between observe_affect and
    _mirror_chat_affect_to_soul heals idempotently once on reopen (never replaying revoked sources)."""
    from astrbot.core.companion_hooks import CompanionHooks

    c = channels
    wire = LookupWire(tmp_path)
    adapter = _adapter(c.ctx, wire)

    # 1. Malformed unsourced dict MUST NOT mutate Soul
    ev_bad = await _convert(adapter, _private(810, "今天好开心"))
    async with c.source.bind(ev_bad):
        await _prepare(c, ev_bad)
        before_bad = await c.soul.store.get_mood_history(PERSONA)
        await c.hooks._commit(ev_bad, {"affect": {"bogus": 123, "mood": {"warmth": 0.9}}})
        assert await c.soul.store.get_mood_history(PERSONA) == before_bad

    # 2. Legitimate legacy mood-only dict without source_id still mirrors cleanly
    ev_legacy = await _convert(adapter, _private(811, "今天超级开心"))
    async with c.source.bind(ev_legacy):
        await _prepare(c, ev_legacy)
        before_leg = await c.soul.store.get_mood_history(PERSONA)
        await c.hooks._commit(ev_legacy, {"affect": {"mood": {"warmth": 0.8}}})
        assert len(await c.soul.store.get_mood_history(PERSONA)) == len(before_leg) + 1

    # 3. Crash BETWEEN observe_affect commit and _mirror_chat_affect_to_soul -> heals ONCE on reopen
    ev_crash = await _convert(adapter, _private(812, "收到好消息啦"))
    async with c.source.bind(ev_crash):
        await _prepare(c, ev_crash)
        before_crash = await c.soul.store.get_mood_history(PERSONA)

        async def _boom(*args, **kwargs):
            raise RuntimeError("simulated_crash_before_soul_mirror")

        monkeypatch.setattr(c.hooks, "_mirror_chat_affect_to_soul", _boom)
        await c.hooks._commit(
            ev_crash,
            {"affect": [{"source_id": "812", "mood": {"warmth": 0.9}}]},
        )
        # Authority committed in CompanionRevision, but Soul mirror did NOT run due to crash
        assert await c.soul.store.get_mood_history(PERSONA) == before_crash

    # Also commit a second affect (813) that crashed before mirror, then REVOKE source 813 before reopen
    from astrbot.core.source_manager import SourceObservation

    ev_revoked = await _convert(adapter, _private(813, "这条马上撤回"))
    async with c.source.bind(ev_revoked):
        await _prepare(c, ev_revoked)
        await c.hooks._commit(
            ev_revoked,
            {"affect": [{"source_id": "813", "mood": {"pout_level": 0.9}}]},
        )
        rec = await c.source.record(
            SourceObservation(c.source._scope(ev_revoked), "813", "revoke")
        )
        assert rec["state"] == "revoked"

    # Reopen fresh CompanionHooks -> verify 812 is NOT in dedupe yet before reopen
    with closing(sqlite3.connect(c.soul.store.db_path)) as db:
        pre_ids = {
            row[0]
            for row in db.execute(
                "SELECT event_id FROM vitality_event_dedupe WHERE kind='chat_affect' AND persona_id=?",
                (PERSONA,),
            ).fetchall()
        }
    assert "chat_affect:812" not in pre_ids
    assert "chat_affect:813" not in pre_ids

    reopened = CompanionHooks(c.ctx)
    c.ctx.companion_hooks = reopened
    try:
        ev_next = await _convert(adapter, _private(814, "重启回来啦"))
        async with c.source.bind(ev_next):
            req_next = ProviderRequest(
                conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
            )
            await reopened.prepare(ev_next, req_next)
            with closing(sqlite3.connect(c.soul.store.db_path)) as db:
                ids = {
                    row[0]
                    for row in db.execute(
                        "SELECT event_id FROM vitality_event_dedupe WHERE kind='chat_affect' AND persona_id=?",
                        (PERSONA,),
                    ).fetchall()
                }
            assert "chat_affect:812" in ids
            assert "chat_affect:813" not in ids
            # Repeat explicit reconciliation MUST be idempotent (0 new mirrors, unchanged mood state)
            after_heal = await c.soul.store.get_mood_history(PERSONA)
            assert await reopened.reconcile_unmirrored_chat_affect(ev_next) == 0
            assert await c.soul.store.get_mood_history(PERSONA) == after_heal
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("realm", ["private", "group"])
@pytest.mark.parametrize("current", [False, True])
async def test_unscoped_turn_telemetry_cannot_overwrite_desk_or_mri(
    channels, monkeypatch, tmp_path, realm, current
):
    from astrbot.core.companion.telemetry import MindTelemetryObserver

    observer = MindTelemetryObserver(jsonl_path=str(tmp_path / "counter.jsonl"))
    monkeypatch.setattr(channels.ctx.companion, "_telemetry_owner", observer)
    try:
        observer.record_turn(
            {
                "realm_kind": realm,
                "assembly_ms": 43,
                "ts": time.time(),
                "mood_vector": {"warmth": 0.123, "energy": 0.24, "curiosity": 0.456},
            }
        )
        assert observer.recent(1)[0]["mood_vector"]["warmth"] == 0.123
        if current:
            await channels.soul.store.save_mood_state(
                {
                    "persona_id": PERSONA,
                    "warmth": 0.85,
                    "energy": 0.29,
                    "curiosity": 0.59,
                    "pout_level": 0.04,
                    "owner_fatigue_est": 0.2,
                    "restraint_mode": "normal",
                    "last_updated_ts": time.time(),
                    "last_owner_msg_ts": time.time(),
                }
            )
        code, snapshot = await call_real_page(channels.page.page_mri_snapshot)
        assert code == 200
        status, desk = await call_real_page(channels.page.page_desk_state)
        assert status == 200 and snapshot["latency"][-1] == 43
        if current:
            for axis in ("warmth", "energy", "curiosity"):
                assert snapshot["mood_vector"][axis] == pytest.approx(
                    desk["mood"][axis], abs=0.001
                )
        else:
            assert snapshot["mood_vector"] == {}
            assert snapshot["mood_curve"] == []
            assert snapshot["state_meta"]["status"] == "unavailable"
        assert "mood_vector" not in desk["telemetry"]
        assert "mood_history" not in desk["telemetry"]
    finally:
        await observer.flush_and_close()
