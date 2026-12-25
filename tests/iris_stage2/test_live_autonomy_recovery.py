"""Exercise persisted delivery at actual process boundaries with an offline OneBot."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest

from astrbot.core.companion.life import read_life_overview
from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from tests.iris_stage2.test_autonomy_pipeline import (
    _EVENING,
    _SHARE,
    _UMO,
    OfflineOneBot,
)
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@asynccontextmanager
async def owner_runtime(tmp_path, monkeypatch, *, bot_class=OfflineOneBot):
    """Open one isolated owner domain, preserving history across separate processes."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    bot = bot_class(tmp_path)
    now = [_EVENING.timestamp()]
    scheduler = bot.attach(companion, lambda: now[0])
    try:
        yield scheduler, bot, now, VitalityEventStore(soul.store.db_path)
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


async def seed_owner(scheduler, now):
    """Create the initial DM through the same source and conversation services."""
    ctx = scheduler.context
    event = _make_qq_event(
        ctx, OWNER_DM, message_id="before", sender_id=OWNER_ID, text="画本"
    )
    await seed_real_source(
        ctx.companion.database,
        ctx.sources,
        event,
        "before",
        sender_id=OWNER_ID,
        text="画本",
        occurred_at=now - 3600,
    )
    await ctx.companion.remember(
        event,
        await ctx.companion.prepare(event),
        [{"type": "fact", "key": "shelf", "content": "画本", "source_ids": ["before"]}],
        automatic=False,
    )
    return await ctx.conversation_manager.new_conversation(
        _UMO, "default", persona_id=PERSONA
    )


def _impulse_state(store, key):
    with closing(sqlite3.connect(store.db_path)) as conn:
        return conn.execute(
            "SELECT state FROM vitality_impulses WHERE persona_id=? AND impulse_id=?",
            (PERSONA, key),
        ).fetchone()[0]


async def _worker(path: Path, stop: str):
    """Stop without teardown only inside the designated child at a real transition."""

    def terminate():
        (path / "cut").write_text(stop, encoding="ascii")
        os._exit(77)

    class Wire(OfflineOneBot):
        async def call_action(self, action, **payload):
            response = await super().call_action(action, **payload)
            if stop == "transport" and action == "send_private_msg":
                terminate()
            return response

    with pytest.MonkeyPatch.context() as patch:
        async with owner_runtime(path, patch, bot_class=Wire) as (
            scheduler,
            wire,
            now,
            store,
        ):
            cid = await seed_owner(scheduler, now[0])
            (path / "cid").write_text(cid, encoding="utf8")
            if stop in {"scene", "finite"}:
                activity = "整理画布" if stop == "scene" else "泡一杯热牛奶"
                wire.plan = json.dumps(
                    {
                        "action": "live_activity",
                        "life_state": {
                            "current_activity": activity,
                            "location": "画室",
                        },
                    }
                )
                assert await scheduler.run_once() == "live_activity"
                fresh = await read_life_overview(scheduler.database, now=_EVENING)
                assert fresh["state"]["current_activity"] == activity
                terminate()
            store.record_shareable_fact(
                LifeFact("paint:1", PERSONA, now[0] - 1, "drawing_done", "a", "月")
            )
            if stop == "leased":
                original = VitalityEventStore.claim_next_impulse
            elif stop == "receipt":
                original = VitalityEventStore.record_share_receipt
            elif stop == "settled":
                original = VitalityEventStore.mark_delivered
            elif stop == "history":
                append = (
                    scheduler.context.conversation_manager.append_conversation_messages
                )

                async def after_history(*args, **kwargs):
                    assert await append(*args, **kwargs)
                    terminate()

                patch.setattr(
                    scheduler.context.conversation_manager,
                    "append_conversation_messages",
                    after_history,
                )
            if stop in {"leased", "receipt", "settled"}:

                def after_commit(*args, **kwargs):
                    assert original(*args, **kwargs)
                    terminate()

                patch.setattr(VitalityEventStore, original.__name__, after_commit)
            await scheduler.run_once()
            raise AssertionError("The scheduled operation did not reach its cut point")


def interrupt(tmp_path, stop):
    """Run an isolated host and retain only its actual protocol and DB effects."""
    child_root = tmp_path / "child"
    child_root.mkdir()
    result = subprocess.run(
        [sys.executable, "-B", "-m", "tests.iris_stage2.test_live_autonomy_recovery"],
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "ASTRBOT_ROOT": str(child_root),
            "TESTING": "true",
            "ASTRBOT_TEST_MODE": "true",
            "IRIS_ISOLATED_CUT": stop,
            "IRIS_CHILD_TMP": str(tmp_path),
        },
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 77, result.stderr[-2000:]
    assert (tmp_path / "cut").read_text(encoding="ascii") == stop
    return (tmp_path / "cid").read_text(encoding="utf8")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop", ["leased", "transport", "receipt", "settled", "history"]
)
async def test_share_recovery_after_process_exit(tmp_path, monkeypatch, stop):
    """#41, #44, #69. Neither the transport stub nor the test reconciles anything."""
    cid = await asyncio.to_thread(interrupt, tmp_path, stop)
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, bot, now, store):
        manager = scheduler.context.conversation_manager
        other = await manager.new_conversation(_UMO, "default", persona_id=PERSONA)
        assert cid != other
        assert len(bot.sends) == int(stop != "leased")
        await scheduler.initialize()
        await scheduler.close()
        expected = {
            "leased": "pending",
            "transport": "uncertain",
        }.get(stop, "delivered")
        assert _impulse_state(store, "paint:1") == expected
        assert not store.list_unrecorded_share_receipts(PERSONA)
        original = await manager.get_conversation(_UMO, cid)
        rows = json.loads(original.history or "[]")
        known = stop not in {"leased", "transport"}
        assert len(rows) == int(known)
        if known:
            assert rows[0]["_delivery_intent_id"] == "paint:1"
            assert rows[0]["content"][0]["text"] == _SHARE
            assert rows[0]["_source_binding"]["source_refs"][0][0] == "8101"
        assert not json.loads(
            (await manager.get_conversation(_UMO, other)).history or "[]"
        )
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, bot, now, store):
        now[0] += 10.5 * 3600
        await scheduler.initialize()
        for _ in range(2):
            assert await scheduler.run_once(force=True) == "daily_moment"
        assert len(bot.sends) == 1
        assert _impulse_state(store, "paint:1") == (
            "uncertain" if stop == "transport" else "delivered"
        )
        original = await scheduler.context.conversation_manager.get_conversation(
            _UMO, cid
        )
        assert len(json.loads(original.history or "[]")) == int(known)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["scene", "finite"])
async def test_overnight_scene_read_after_process_exit(tmp_path, monkeypatch, stop):
    """#34. Query the first cold projection before allowing any new planner runs."""
    await asyncio.to_thread(interrupt, tmp_path, stop)
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, bot, now, store):
        before = now[0]
        now[0] += 6 * 3600
        view = await read_life_overview(scheduler.database, now=scheduler._local_now())
        timing = view["state"]["activity_timing"]
        assert timing["elapsed_seconds"] == 6 * 3600
        if stop == "finite":
            assert not view["state"]["current_activity"]
            assert timing["status"] == "needs_update"
            assert timing["last_activity"] == "泡一杯热牛奶"
        else:
            # No estimate was supplied for an open-ended activity. Preserve
            # the observed time instead of inventing an end or a successor.
            assert timing["status"] == "observed"
            assert view["state"]["current_activity"] == "整理画布"
        assert view["today_count"] == 0
        assert len(view["entries"]) == 1
        assert not store.list_day_facts(PERSONA, before + 1, now[0])
        assert not bot.sends


@pytest.mark.asyncio
async def test_same_owner_reload_and_stale_planner(tmp_path, monkeypatch):
    """#70. Delay one real planner callback across closing and replacing its owner."""
    async with owner_runtime(tmp_path, monkeypatch) as (old, bot, now, _):
        reached = asyncio.Event()
        resume = asyncio.Event()

        async def delayed(**kwargs):
            reached.set()
            await resume.wait()
            return '{"action":"daily_moment","thought":"late"}'

        old._llm_call = delayed
        await old.initialize()
        first_task = old._task
        await old.initialize()
        assert old._task is first_task
        replacement = HostProactiveSchedule(
            old.context, clock=lambda: now[0], llm_call=bot.model
        )
        with pytest.raises(ValueError):
            await replacement.initialize()
        pending = asyncio.create_task(old.run_once(force=True))
        try:
            await asyncio.wait_for(reached.wait(), timeout=5)
            await old.close()
            await replacement.initialize()
            await old.close()
            assert old.context.companion_proactive_schedule is replacement
            assert await replacement.run_once(force=True) == "daily_moment"
            saved = await replacement._state()
            resume.set()
            assert await pending == "disabled"
            assert await replacement._state() == saved
            assert len((await read_life_overview(replacement.database))["entries"]) == 1
            assert not bot.sends
        finally:
            resume.set()
            await asyncio.gather(pending, return_exceptions=True)
            await replacement.close()
            await replacement.close()
        assert old.context.companion_proactive_schedule is None
        assert first_task.done()


@pytest.mark.asyncio
async def test_recovery_does_not_cross_accounts(tmp_path, monkeypatch):
    """#41. Wait for the original verified account before repairing its history."""
    cid = await asyncio.to_thread(interrupt, tmp_path, "settled")
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, bot, _, store):
        manager = scheduler.context.conversation_manager
        original = bot._wsr_api_clients
        bot._wsr_api_clients = {"102": object()}
        await scheduler.initialize()
        assert len(store.list_unrecorded_share_receipts(PERSONA)) == 1
        assert not json.loads(
            (await manager.get_conversation(_UMO, cid)).history or "[]"
        )
        bot._wsr_api_clients = original
        await scheduler.run_once()
        assert not store.list_unrecorded_share_receipts(PERSONA)
        assert len(json.loads((await manager.get_conversation(_UMO, cid)).history)) == 1
        assert len(bot.sends) == 1


@pytest.mark.asyncio
async def test_recovery_cannot_restore_a_recalled_message(tmp_path, monkeypatch):
    """A real delivery receipt is not a new grant to show withdrawn text."""
    from astrbot.core.source_manager import SourceObservation

    cid = await asyncio.to_thread(interrupt, tmp_path, "settled")
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, bot, _, store):
        ctx = scheduler.context
        rec = store.get_share_receipt(PERSONA, "paint:1")
        assert rec and rec["protocol_message_id"] == "8101"
        await ctx.sources.record(SourceObservation(rec["dm_scope"], "8101", "revoke"))
        await scheduler.initialize()
        assert len(bot.sends) == 1
        original = await ctx.conversation_manager.get_conversation(_UMO, cid)
        assert not json.loads(original.history or "[]")
        assert _impulse_state(store, "paint:1") == "delivered"
        assert (
            store.get_share_receipt(PERSONA, "paint:1")["history_status"]
            == "source_revoked"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["receipt", "settled", "transport"])
async def test_repeated_restarts_preserve_single_delivery_and_history(
    tmp_path, monkeypatch, stop
):
    """#41. Multiple consecutive restarts never duplicate sends or history rows."""
    cid = await asyncio.to_thread(interrupt, tmp_path, stop)
    known = stop != "transport"
    other = None
    for cycle in range(3):
        async with owner_runtime(tmp_path, monkeypatch) as (scheduler, bot, now, store):
            manager = scheduler.context.conversation_manager
            if other is None:
                other = await manager.new_conversation(
                    _UMO, "default", persona_id=PERSONA
                )
            now[0] += (cycle + 1) * 4 * 3600
            await scheduler.initialize()
            assert await scheduler.run_once(force=True) == "daily_moment"
            assert len(bot.sends) == 1
            assert not store.list_unrecorded_share_receipts(PERSONA)
            assert _impulse_state(store, "paint:1") == (
                "delivered" if known else "uncertain"
            )
            orig_rows = json.loads(
                (await manager.get_conversation(_UMO, cid)).history or "[]"
            )
            assert len(orig_rows) == int(known)
            if known:
                assert orig_rows[0]["_delivery_intent_id"] == "paint:1"
                assert orig_rows[0]["content"][0]["text"] == _SHARE
            other_rows = json.loads(
                (await manager.get_conversation(_UMO, other)).history or "[]"
            )
            assert not other_rows


@pytest.mark.asyncio
async def test_recovery_without_target_conversation_never_leaks_to_new_chat(
    tmp_path, monkeypatch
):
    """#41. An accepted share without target_cid settles as no_target_conversation."""
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, bot, now, store):
        ctx = scheduler.context
        event = _make_qq_event(
            ctx, OWNER_DM, message_id="before", sender_id=OWNER_ID, text="画本"
        )
        await seed_real_source(
            ctx.companion.database,
            ctx.sources,
            event,
            "before",
            sender_id=OWNER_ID,
            text="画本",
            occurred_at=now[0] - 3600,
        )
        await ctx.companion.remember(
            event,
            await ctx.companion.prepare(event),
            [{"type": "fact", "key": "shelf", "content": "画本", "source_ids": ["before"]}],
            automatic=False,
        )
        dm_scope = ctx.sources._scope(event)
        assert store.record_share_receipt(
            PERSONA,
            "paint:unbound",
            dm_scope=dm_scope,
            protocol_message_id="8201",
            target_cid="",
            umo=_UMO,
            text_out=_SHARE,
            now_ts=now[0],
        )
    # Reopen across two restarts with a brand-new active conversation.
    new_cid = None
    for _ in range(2):
        async with owner_runtime(tmp_path, monkeypatch) as (scheduler, bot, now, store):
            manager = scheduler.context.conversation_manager
            if new_cid is None:
                new_cid = await manager.new_conversation(
                    _UMO, "default", persona_id=PERSONA
                )
            await scheduler.initialize()
            rec = store.get_share_receipt(PERSONA, "paint:unbound")
            assert rec is not None
            assert rec["history_recorded"] == 1
            assert rec["history_status"] == "no_target_conversation"
            assert not store.list_unrecorded_share_receipts(PERSONA)
            fresh_conv = await manager.get_conversation(_UMO, new_cid)
            assert not json.loads(fresh_conv.history or "[]")
            assert not bot.sends


if __name__ == "__main__" and "IRIS_ISOLATED_CUT" in os.environ:
    child_path = Path(os.environ["IRIS_CHILD_TMP"]).resolve()
    assert child_path / "child" == Path(os.environ["ASTRBOT_ROOT"]).resolve()
    asyncio.run(_worker(child_path, os.environ["IRIS_ISOLATED_CUT"]))
