"""Keep stale scheduled wakes off the QQ wire after a real intention claim."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.api.event import MessageChain
from astrbot.core.companion.intents import IntentionFeedbackRejected
from astrbot.core.companion.scheduler import IntentionScheduler
from astrbot.core.companion.wake_target import resolve_wake_target
from astrbot.core.cron.manager import CronJobManager
from astrbot.core.db.po import CompanionHead, CompanionRevision
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)
from astrbot.core.provider.entities import ProviderRequest
from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot
from tests.iris_stage2.test_live_autonomy_recovery import owner_runtime, seed_owner
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    seed_real_source,
)


class LoginWire(OfflineOneBot):
    async def call_action(self, action, **payload):
        if action == "get_login_info":
            return {"user_id": int(SELF_ID)}
        return await super().call_action(action, **payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["keep", "cancel", "replace", "late"])
async def test_claimed_reminder_rechecks_before_onebot(
    tmp_path, monkeypatch, operation
):
    """Use the original scheduler, owned grant, live hooks and native QQ transport."""
    async with owner_runtime(tmp_path, monkeypatch, bot_class=LoginWire) as (
        planner,
        wire,
        now,
        _store,
    ):
        ctx = planner.context
        companion = ctx.companion
        await seed_owner(planner, now[0])
        ctx.platform_state = None
        ctx.cron_manager = cron = CronJobManager(companion.database)
        adapter = AiocqhttpAdapter(
            {"id": "default", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 0},
            {},
            asyncio.Queue(),
        )
        adapter.bot = wire
        ctx.platform_manager.platform_insts = [adapter]
        ctx.get_platform_inst = lambda key: adapter if key == "default" else None
        ctx.persona_manager.resolve_selected_persona = AsyncMock(
            return_value=(PERSONA, None, False, None)
        )
        clock = [time.time() + 1800]
        reached = asyncio.Event()
        resume = asyncio.Event()
        attempts = []

        async def target(context, definition):
            event = await resolve_wake_target(context, definition)
            if operation == "late":

                async def wait_for_platform():
                    reached.set()
                    await resume.wait()

                event.set_extra("_platform_send_guard", wait_for_platform)
            return event

        async def execute(event, grant):
            attempts.append(grant.intent_id)
            await ctx.companion_hooks.prepare(
                event,
                ProviderRequest(
                    conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
                ),
            )
            if operation != "late":
                reached.set()
                await resume.wait()
            await event.send(MessageChain().message(grant.reason))
            return "completed"

        bridge = IntentionScheduler(
            ctx, execute=execute, resolve_target=target, clock=lambda: clock[0]
        )

        async def save(mid, text, proposals):
            event = _make_qq_event(
                ctx, OWNER_DM, message_id=mid, sender_id=OWNER_ID, text=text
            )
            await seed_real_source(
                companion.database,
                ctx.sources,
                event,
                mid,
                sender_id=OWNER_ID,
                text=text,
                occurred_at=clock[0] - 2000,
            )
            result = await companion.schedule_intents(
                event,
                await companion.prepare(event),
                [dict(p, source_ids=[mid], wake_on_message=False) for p in proposals],
            )
            jobs = [await bridge.arm(event, row["intent_id"]) for row in result]
            return event, jobs

        running = None
        try:
            event, (job,) = await save(
                "open",
                "提醒",
                [
                    {
                        "operation": "schedule",
                        "key": "old",
                        "due_at": clock[0],
                        "reason": "ORIGINAL",
                    }
                ],
            )
            running = asyncio.create_task(cron._run_job(job.job_id))
            await asyncio.wait_for(reached.wait(), timeout=5)
            (original,) = await companion.list_intents(event)
            assert original["state"] == "running"
            assert attempts == [original["intent_id"]]
            assert wire.sends == []
            updated = None
            if operation != "keep":
                proposals = [
                    {
                        "operation": "cancel",
                        "key": "old",
                        "reason": "cancelled",
                        "expected_revision": original["revision"],
                        "intent_id": original["intent_id"],
                    }
                ]
                if operation == "replace":
                    # The existing protocol permits running reminders to be
                    # cancelled and replaced atomically, never rewritten in place.
                    proposals.append(
                        {
                            "operation": "schedule",
                            "key": "later",
                            "reason": "REPLACEMENT",
                            "due_at": clock[0] + 900,
                        }
                    )
                _, arms = await save(
                    "later", "改期" if len(proposals) > 1 else "取消", proposals
                )
                if operation == "replace":
                    updated = arms[1]
            resume.set()
            await running
            assert len(wire.sends) == int(operation == "keep")
            await cron._run_job(job.job_id)
            assert len(wire.sends) == int(operation == "keep")
            if updated is not None:
                clock[0] += 901
                await cron._run_job(updated.job_id)
                await cron._run_job(updated.job_id)
                assert len(wire.sends) == 1
                assert "REPLACEMENT" in str(wire.sends)
                assert "ORIGINAL" not in str(wire.sends)
            assert await companion.list_intents(event) == []
        finally:
            resume.set()
            if running:
                await asyncio.gather(running, return_exceptions=True)
            await bridge.close()
            await cron.shutdown()


@pytest.mark.asyncio
async def test_leased_reminder_cancel_replace_across_reopen_and_revise_vs_cancel_schedule(
    tmp_path, monkeypatch
):
    """#43. In-place revise works only while pending; leased cancel+replace survives reopen."""
    clock = [time.time() + 1800]

    def _wire_transport(ctx, wire):
        ctx.platform_state = None
        ctx.cron_manager = cron = CronJobManager(ctx.companion.database)
        adapter = AiocqhttpAdapter(
            {"id": "default", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 0},
            {},
            asyncio.Queue(),
        )
        adapter.bot = wire
        ctx.platform_manager.platform_insts = [adapter]
        ctx.get_platform_inst = lambda key: adapter if key == "default" else None
        ctx.persona_manager.resolve_selected_persona = AsyncMock(
            return_value=(PERSONA, None, False, None)
        )
        return cron

    async def _save(ctx, bridge, mid, text, proposals):
        event = _make_qq_event(
            ctx, OWNER_DM, message_id=mid, sender_id=OWNER_ID, text=text
        )
        await seed_real_source(
            ctx.companion.database,
            ctx.sources,
            event,
            mid,
            sender_id=OWNER_ID,
            text=text,
            occurred_at=clock[0] - 2000,
        )
        result = await ctx.companion.schedule_intents(
            event,
            await ctx.companion.prepare(event),
            [dict(p, source_ids=[mid], wake_on_message=False) for p in proposals],
        )
        jobs = [await bridge.arm(event, row["intent_id"]) for row in result]
        return event, result, jobs

    old_job_id = None
    old_intent_id = None
    replacement_job_id = None
    replacement_intent_id = None
    domain = None

    # --- Session 1: in-place revise (pending) + leased cancel & replace ---
    async with owner_runtime(tmp_path, monkeypatch, bot_class=LoginWire) as (
        planner,
        wire,
        now,
        _store,
    ):
        ctx = planner.context
        companion = ctx.companion
        await seed_owner(planner, now[0])
        cron = _wire_transport(ctx, wire)
        reached = asyncio.Event()
        resume = asyncio.Event()
        hold_running = False

        async def execute_s1(event, grant):
            await ctx.companion_hooks.prepare(
                event,
                ProviderRequest(
                    conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
                ),
            )
            if hold_running and grant.reason == "LEASED-OLD":
                reached.set()
                await resume.wait()
            await event.send(MessageChain().message(grant.reason))
            return "completed"

        bridge = IntentionScheduler(
            ctx, execute=execute_s1, resolve_target=resolve_wake_target, clock=lambda: clock[0]
        )
        running = None
        try:
            # 1) Pending reminder allows in-place revise (same intent_id, bumped definition_revision).
            ev_p, res_p, (pend_job,) = await _save(
                ctx,
                bridge,
                "p1",
                "待会提醒我喝水",
                [
                    {
                        "operation": "schedule",
                        "key": "water",
                        "due_at": clock[0] + 300,
                        "reason": "PENDING-V1",
                    }
                ],
            )
            domain = companion.domain(ev_p)
            (pend_row,) = await companion.list_intents(ev_p)
            assert pend_row["state"] == "pending"
            assert pend_row["definition_revision"] == 1

            _, res_rev, (revised_job,) = await _save(
                ctx,
                bridge,
                "p2",
                "改成提醒我吃药",
                [
                    {
                        "operation": "revise",
                        "key": "water",
                        "intent_id": pend_row["intent_id"],
                        "expected_revision": pend_row["revision"],
                        "due_at": clock[0] + 600,
                        "reason": "PENDING-V2",
                    }
                ],
            )
            assert res_rev[0]["intent_id"] == pend_row["intent_id"]
            assert revised_job.job_id == pend_job.job_id
            (revised_row,) = await companion.list_intents(ev_p)
            assert revised_row["definition_revision"] == 2
            assert revised_row["reason"] == "PENDING-V2"

            # Stale definition_revision=1 cannot dispatch or send.
            stale_outcome = await bridge.dispatch(
                domain=domain,
                intent_id=pend_row["intent_id"],
                definition_revision=1,
            )
            assert stale_outcome.state == "completed"
            assert wire.sends == []

            # Advancing past revised due_at fires PENDING-V2 exactly once.
            clock[0] += 601
            await cron._run_job(revised_job.job_id)
            await cron._run_job(revised_job.job_id)
            assert len(wire.sends) == 1
            assert "PENDING-V2" in str(wire.sends)
            assert "PENDING-V1" not in str(wire.sends)

            # 2) Leased (running) reminder rejects in-place revise, requires cancel+schedule.
            hold_running = True
            ev_old, _, (old_job,) = await _save(
                ctx,
                bridge,
                "l1",
                "提醒我开会",
                [
                    {
                        "operation": "schedule",
                        "key": "meeting",
                        "due_at": clock[0],
                        "reason": "LEASED-OLD",
                    }
                ],
            )
            old_job_id = old_job.job_id
            running = asyncio.create_task(cron._run_job(old_job_id))
            await asyncio.wait_for(reached.wait(), timeout=5)
            (leased_row,) = await companion.list_intents(ev_old)
            assert leased_row["state"] == "running"
            old_intent_id = leased_row["intent_id"]

            # In-place revise while running must be rejected.
            ev_bad = _make_qq_event(
                ctx, OWNER_DM, message_id="l2-bad", sender_id=OWNER_ID, text="原地修改"
            )
            await seed_real_source(
                companion.database,
                ctx.sources,
                ev_bad,
                "l2-bad",
                sender_id=OWNER_ID,
                text="原地修改",
                occurred_at=clock[0] - 10,
            )
            with pytest.raises(IntentionFeedbackRejected) as exc_info:
                await companion.schedule_intents(
                    ev_bad,
                    await companion.prepare(ev_bad),
                    [
                        {
                            "operation": "revise",
                            "key": "meeting",
                            "intent_id": old_intent_id,
                            "expected_revision": leased_row["revision"],
                            "due_at": clock[0] + 900,
                            "reason": "ILLEGAL-INPLACE",
                            "source_ids": ["l2-bad"],
                            "wake_on_message": False,
                        }
                    ],
                )
            assert exc_info.value.reason == "operation_not_allowed"

            # Atomic cancel + schedule replacement while old reminder is leased.
            _, res_rep, arms = await _save(
                ctx,
                bridge,
                "l2-replace",
                "取消旧的并改到十五分钟后",
                [
                    {
                        "operation": "cancel",
                        "key": "meeting",
                        "intent_id": old_intent_id,
                        "expected_revision": leased_row["revision"],
                        "reason": "cancelled",
                    },
                    {
                        "operation": "schedule",
                        "key": "meeting_v2",
                        "due_at": clock[0] + 900,
                        "reason": "LEASED-REPLACEMENT",
                    },
                ],
            )
            replacement_intent_id = res_rep[1]["intent_id"]
            assert replacement_intent_id != old_intent_id
            assert arms[0] is None
            assert arms[1] is not None
            replacement_job_id = arms[1].job_id

            # Release leased execution; pre-send guard must abort sending LEASED-OLD.
            resume.set()
            await running
            assert len(wire.sends) == 1
            assert "LEASED-OLD" not in str(wire.sends)
            assert "ILLEGAL-INPLACE" not in str(wire.sends)
        finally:
            resume.set()
            if running:
                await asyncio.gather(running, return_exceptions=True)
            await bridge.close()
            await cron.shutdown()

    # --- Session 2: full reopen / restart & bridge.restore() ---
    async with owner_runtime(tmp_path, monkeypatch, bot_class=LoginWire) as (
        planner,
        wire,
        _now,
        _store,
    ):
        ctx = planner.context
        companion = ctx.companion
        cron = _wire_transport(ctx, wire)
        s2_attempts = []

        async def execute_s2(event, grant):
            s2_attempts.append((grant.intent_id, grant.reason))
            await ctx.companion_hooks.prepare(
                event,
                ProviderRequest(
                    conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
                ),
            )
            await event.send(MessageChain().message(grant.reason))
            return "completed"

        bridge = IntentionScheduler(
            ctx, execute=execute_s2, resolve_target=resolve_wake_target, clock=lambda: clock[0]
        )
        try:
            restored = await bridge.restore()
            assert restored == 1

            # Old leased version must never send after reopen, even if dispatched directly.
            old_dispatch = await bridge.dispatch(
                domain=domain, intent_id=old_intent_id, definition_revision=1
            )
            assert old_dispatch.state == "completed"
            assert await cron.db.get_cron_job(old_job_id) is None
            assert s2_attempts == []

            # Replacement fires exactly ONCE when due, with an independent receipt.
            clock[0] += 901
            await cron._run_job(replacement_job_id)
            await cron._run_job(replacement_job_id)
            assert s2_attempts == [(replacement_intent_id, "LEASED-REPLACEMENT")]
            assert len(wire.sends) == 2  # PENDING-V2 from session 1 + LEASED-REPLACEMENT
            assert "LEASED-REPLACEMENT" in str(wire.sends[-1])
            assert "LEASED-OLD" not in str(wire.sends)

            async with companion.database.get_db() as session:
                old_head = await session.get(
                    CompanionHead, (domain, "intention", old_intent_id)
                )
                old_rev = await session.get(
                    CompanionRevision,
                    (domain, "intention", old_intent_id, old_head.revision),
                )
                rep_head = await session.get(
                    CompanionHead, (domain, "intention", replacement_intent_id)
                )
                rep_rev = await session.get(
                    CompanionRevision,
                    (domain, "intention", replacement_intent_id, rep_head.revision),
                )
                assert json.loads(old_rev.payload)["state"] == "cancelled"
                assert json.loads(rep_rev.payload)["state"] == "completed"
                assert json.loads(rep_rev.payload)["reason"] == "LEASED-REPLACEMENT"
        finally:
            await bridge.close()
            await cron.shutdown()
