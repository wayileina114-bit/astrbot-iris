"""Section 7 end-to-end companion scenarios through real production entrypoints.

Scenarios covered:
- A (#42, #88, #96): Quiet hours silence, real PipelineScheduler owner reply,
  active-chat deferral, independent IntentionScheduler reminder, and post-window
  deferred share resolution without double-sending.
- B (#82, #93, #94): Divergent owner/cat preferences, mind-changes, 3rd-party
  quote, negation, location change, short replies, restart/revocation checks,
  and cross-channel duplicate confirmation (#93).
- C (#95): Same-named work across two groups + Owner DM, cross-day 20-turn
  interleaving, quoting 2nd attachment, derivative revocation, new conversation
  session follow-up with provenance checks.
- D (#90, #99): Dual simultaneous Playwright console pages with concurrent
  widget switches and late out-of-order responses; full PipelineScheduler with
  slow video + slow audio + late/partial receipt, timing metrics, and history
  fidelity across partial delivery and silent turns.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import pytest
from aiocqhttp import Event
from PIL import Image
from playwright.async_api import async_playwright, expect

from astrbot.api.event import MessageChain
from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.companion.scheduler import IntentionScheduler
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.companion.wake_target import resolve_wake_target
from astrbot.core.cron.manager import CronJobManager
from astrbot.core.message.components import Record, Video
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_images import SourceImages
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_autonomy_pipeline import _UMO
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_autonomy_recovery import _impulse_state
from tests.iris_stage2.test_live_console import (
    CORE,
    DESK,
    HOST,
    LIFE,
    MRI,
    ORIGIN,
    SETTINGS,
    VIEWS,
    go,
    open_console,
)
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue
from tests.iris_stage2.test_qq_turn import OWNER_ID, PERSONA, SELF_ID

_TZ = timezone(timedelta(hours=8))
_GROUP_A = 301
_GROUP_B = 302


async def _drain_hooks(host, turn=None) -> None:
    """Wait for any background companion commit/consolidation tasks owned by hooks."""
    if turn is not None:
        for key in ("_companion_commit_task", "_companion_consolidation_task"):
            task = turn.get_extra(key)
            if task is not None:
                await asyncio.wait_for(task, 10)
    pending = tuple(host.ctx.companion_hooks.tasks)
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending), 10)


async def _make_private_event(
    host,
    mid: int,
    text: str,
    *,
    ts: int,
    segments: list[dict] | None = None,
):
    """Build a real OneBot private message event converted by AiocqhttpAdapter."""
    raw = [*(segments or []), {"type": "text", "data": {"text": text}}]
    incoming = Event(
        {
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "time": int(ts),
            "self_id": int(SELF_ID),
            "user_id": int(OWNER_ID),
            "message_id": mid,
            "sender": {"user_id": int(OWNER_ID), "nickname": "owner"},
            "message": raw,
        }
    )
    return host.adapter.create_event(await host.adapter.convert_message(incoming))


async def _make_group_event(
    host,
    group_id: int,
    mid: int,
    sender_id: int,
    nickname: str,
    text: str,
    *,
    ts: int,
    segments: list[dict] | None = None,
    at_self: bool = True,
):
    """Build a real OneBot group message event converted by AiocqhttpAdapter."""
    raw = []
    if at_self:
        raw.append({"type": "at", "data": {"qq": str(SELF_ID)}})
    if segments:
        raw.extend(segments)
    raw.append({"type": "text", "data": {"text": text}})
    incoming = Event(
        {
            "post_type": "message",
            "message_type": "group",
            "sub_type": "normal",
            "group_id": group_id,
            "time": int(ts),
            "self_id": int(SELF_ID),
            "user_id": sender_id,
            "message_id": mid,
            "sender": {"user_id": sender_id, "nickname": nickname},
            "message": raw,
        }
    )
    return host.adapter.create_event(await host.adapter.convert_message(incoming))


async def _run_private_turn(
    host,
    scheduler,
    provider,
    *,
    mid: int,
    text: str,
    ts: int,
    reply: str = "",
    private: dict | None = None,
    segments: list[dict] | None = None,
):
    """Execute one private turn through the full 9-stage PipelineScheduler."""
    provider.response = {
        "choice": "continue" if reply else "silent",
        "delivery": "text",
        "reply": reply,
        "private": private or {},
    }
    before_gen = len(host.generations)
    turn = await _make_private_event(host, mid, text, ts=ts, segments=segments)
    await asyncio.wait_for(scheduler.execute(turn), 18)
    await _drain_hooks(host, turn)
    assert len(host.generations) == before_gen + 1
    assert bool(turn.get_extra("_host_conversation_reply_accepted")) == bool(reply)
    return turn, str(host.generations[-1])


async def _run_group_turn(
    host,
    scheduler,
    provider,
    *,
    group_id: int,
    mid: int,
    sender_id: int,
    nickname: str,
    text: str,
    ts: int,
    reply: str = "",
    private: dict | None = None,
    segments: list[dict] | None = None,
):
    """Execute one group turn through the full 9-stage PipelineScheduler."""
    provider.response = {
        "choice": "continue" if reply else "silent",
        "delivery": "text",
        "reply": reply,
        "private": private or {},
    }
    before_gen = len(host.generations)
    turn = await _make_group_event(
        host,
        group_id,
        mid,
        sender_id,
        nickname,
        text,
        ts=ts,
        segments=segments,
    )
    await asyncio.wait_for(scheduler.execute(turn), 18)
    await _drain_hooks(host, turn)
    assert len(host.generations) == before_gen + 1
    return turn, str(host.generations[-1])


# ---------------------------------------------------------------------------
# Scenario A (#42, #88, #96)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario_a_quiet_hours_active_chat_reminder_and_deferred_share(
    tmp_path, monkeypatch
):
    """#42, #88, #96: Quiet-hours silence -> real PipelineScheduler owner turn ->
    independent IntentionScheduler reminder -> active-chat deferral -> defer ->
    clean single delivery after windows clear."""
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _times,
    ):
        ctx = host.ctx
        now = [datetime(2026, 12, 8, 2, 0, tzinfo=_TZ).timestamp()]

        # Support get_login_info on the offline OneBot wire for IntentionScheduler wake target.
        orig_call_action = host.bot.call_action

        async def bot_call_action(action, **payload):
            if action == "get_login_info":
                return {"user_id": int(SELF_ID)}
            return await orig_call_action(action, **payload)

        monkeypatch.setattr(host.bot, "call_action", bot_call_action)

        # Configure proactive schedule and memory capture on the real context.
        ctx.companion.persona_id = PERSONA
        ctx.persona_manager.selected_default_persona = SimpleNamespace(
            persona_id=PERSONA, system_prompt="Test"
        )
        ctx.companion_configuration["memory"]["memory_capture"] = {
            "enabled": True,
            "extract_stable_facts": True,
            "capture_user_messages": True,
        }
        ctx.companion_configuration["proactive"] = {
            "enabled": True,
            "life_enabled": True,
            "owner_share_enabled": True,
            "provider_id": "offline",
            "quiet_hours_start": 23,
            "quiet_hours_end": 8,
            "active_chat_defer_seconds": 600,
            "min_interval_seconds": 60,
            "default_interval_seconds": 300,
        }

        proactive_mode = ["stay_silent"]
        proactive_prompts = []
        share_text = "昨晚画完的月光小画，现在拿给你看看。"

        async def proactive_llm(*, prompt, **kwargs):
            proactive_prompts.append(prompt)
            if prompt.startswith("{"):
                parsed = json.loads(prompt)
                if "pending_public_plan" in parsed:
                    return '{"action":"accept_public_plan"}'
                if proactive_mode[0] == "stay_silent":
                    return '{"action":"stay_silent","next_think_delay":300}'
                return '{"action":"daily_moment","thought":"整理画笔","next_think_delay":300}'
            if proactive_mode[0] == "defer_share":
                return '{"choice":"defer"}'
            return share_text

        proactive = HostProactiveSchedule(
            ctx, clock=lambda: now[0], llm_call=proactive_llm
        )
        store = VitalityEventStore(ctx.companion_soul.store.db_path)
        cron = CronJobManager(host.db)
        ctx.cron_manager = cron
        ctx.platform_state = None

        reminder_fired = []

        async def run_reminder(event, grant):
            reminder_fired.append(grant.intent_id)
            await ctx.companion_hooks.prepare(
                event,
                ProviderRequest(
                    conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
                ),
            )
            await event.send(MessageChain().message(grant.reason))
            return "completed"

        intent_bridge = IntentionScheduler(
            ctx,
            execute=run_reminder,
            resolve_target=resolve_wake_target,
            clock=lambda: now[0],
        )

        try:
            # Record a pending shareable artwork fact.
            fact = LifeFact(
                "art:moonlight",
                PERSONA,
                now[0] - 60,
                "drawing_done",
                "sketch:moonlight",
                "月光小画",
            )
            store.record_shareable_fact(fact)

            # 1. Quiet hours (02:00): cat decides stay_silent; background share untouched.
            assert (
                proactive._quiet_end(proactive._local_now(), proactive._config())
                is not None
            )
            assert await proactive.run_once(force=True) == "stay_silent"
            assert host.bot.sends == []
            assert store.get_share_receipt(PERSONA, fact.event_id) is None
            assert _impulse_state(store, fact.event_id) == "pending"

            # 2. Owner initiates during quiet hours through REAL PipelineScheduler.
            now[0] += 60  # 02:01
            night_reply = "还没睡呀，我刚把窗帘拉好，等会记得提醒你喝温水。"
            night_turn, _ = await _run_private_turn(
                host,
                scheduler,
                provider,
                mid=7401,
                text="这么晚还没睡吗？两点零五提醒我喝温水。",
                ts=int(now[0]),
                reply=night_reply,
                private={
                    "memory": [
                        {
                            "type": "fact",
                            "key": "night_checkin",
                            "content": "主人深夜来打招呼并约好两点零五喝温水",
                            "source_ids": ["7401"],
                        }
                    ]
                },
            )
            assert night_turn.get_extra("_host_delivery_done").result() is True
            private_sends = [p for a, p in host.bot.sends if a == "send_private_msg"]
            assert len(private_sends) == 1
            assert night_reply in str(private_sends[0])
            history_after_night = json.loads(
                (
                    await ctx.conversation_manager.get_conversation(_UMO, host.cid)
                ).history
            )
            assert night_reply in str(history_after_night)
            assert store.get_share_receipt(PERSONA, fact.event_id) is None

            # 3. Independent IntentionScheduler reminder scheduled from owner's real message
            #    still fires on schedule during quiet hours even after cat chose stay_silent.
            scheduled = await ctx.companion.schedule_intents(
                night_turn,
                await ctx.companion.prepare(night_turn),
                [
                    {
                        "operation": "schedule",
                        "key": "warm_water",
                        "due_at": now[0] + 240,  # 02:05
                        "reason": "两点零五啦，记得喝杯温水。",
                        "source_ids": ["7401"],
                        "wake_on_message": False,
                    }
                ],
            )
            assert len(scheduled) == 1
            reminder_job = await intent_bridge.arm(
                night_turn, scheduled[0]["intent_id"]
            )

            now[0] += 240  # 02:05 (still quiet hours)
            await cron._run_job(reminder_job.job_id)
            assert reminder_fired == [scheduled[0]["intent_id"]]
            private_sends = [p for a, p in host.bot.sends if a == "send_private_msg"]
            assert len(private_sends) == 2
            assert "两点零五啦，记得喝杯温水。" in str(private_sends[-1])
            assert _impulse_state(store, fact.event_id) == "pending"

            # 4. Quiet hours end (08:04), owner chats -> active chat defers background share.
            now[0] = datetime(2026, 12, 8, 8, 4, tzinfo=_TZ).timestamp()
            assert (
                proactive._quiet_end(proactive._local_now(), proactive._config())
                is None
            )
            morning_reply = "早安呀，外面阳光挺好。"
            await _run_private_turn(
                host,
                scheduler,
                provider,
                mid=7402,
                text="早上好！",
                ts=int(now[0]),
                reply=morning_reply,
            )
            assert len([p for a, p in host.bot.sends if a == "send_private_msg"]) == 3

            # One minute later (08:05): quiet hours over, but active chat window (600s) is warm!
            now[0] += 60
            proactive_mode[0] = "defer_share"
            assert await proactive.run_once(force=False) == "active_chat_deferred"
            assert len([p for a, p in host.bot.sends if a == "send_private_msg"]) == 3
            assert _impulse_state(store, fact.event_id) == "pending"
            assert store.get_share_receipt(PERSONA, fact.event_id) is None

            # 5. Active chat window expires (08:17): cat first chooses defer -> item stays pending.
            now[0] += 720  # 08:17 (> 08:04 + 600)
            assert await proactive.run_once(force=False) == "daily_moment"
            assert len([p for a, p in host.bot.sends if a == "send_private_msg"]) == 3
            assert _impulse_state(store, fact.event_id) == "pending"
            assert store.get_share_receipt(PERSONA, fact.event_id) is None

            # 6. Next tick after defer (08:23): cat decides to share -> delivered ONCE, no double-send.
            now[0] += 360  # 08:23 (> next_think_at)
            proactive_mode[0] = "deliver_share"
            assert await proactive.run_once(force=False) == "daily_moment"
            private_sends = [p for a, p in host.bot.sends if a == "send_private_msg"]
            assert len(private_sends) == 4
            assert share_text in str(private_sends[-1])
            assert _impulse_state(store, fact.event_id) == "delivered"
            receipt = store.get_share_receipt(PERSONA, fact.event_id)
            assert receipt is not None and receipt["history_recorded"] is True

            # Subsequent tick must NOT double-send the already-delivered share.
            now[0] += 360
            assert await proactive.run_once(force=False) == "daily_moment"
            assert len([p for a, p in host.bot.sends if a == "send_private_msg"]) == 4
        finally:
            await intent_bridge.close()
            await cron.shutdown()
            await proactive.close()


# ---------------------------------------------------------------------------
# Scenario B (#82, #93, #94)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario_b_preferences_mind_changes_restart_revocation_and_cross_channel_dedupe(
    tmp_path, monkeypatch
):
    """#82, #93, #94: Divergent owner/cat preferences, mind-changes, 3rd-party quote,
    negation, location change, short replies, restart, revocation, and cross-channel
    duplicate confirmation vs independent second event."""
    base_ts = int(datetime(2026, 12, 8, 14, 0, tzinfo=_TZ).timestamp())
    day_str = datetime.fromtimestamp(base_ts, _TZ).date().isoformat()
    owner_pref_id = ""
    loc_id = ""
    desk_note_id = ""

    # --- Session 1: live turns, mind changes, traps, short replies, cross-channel dedupe ---
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _times,
    ):
        ctx = host.ctx
        ctx.companion_configuration["memory"]["memory_capture"] = {
            "enabled": True,
            "extract_stable_facts": True,
            "capture_user_messages": True,
        }

        # Turn 1: Owner likes osmanthus tea & plans West Lake; cat prefers matcha latte.
        # Also attempt a negative-control misattribution attributing cat's preference to owner.
        t1, _ = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=7501,
            text="我最喜欢桂花龙井茶，明天打算去西湖边散步。",
            ts=base_ts,
            reply="我其实更喜欢抹茶拿铁呢，西湖边听起来很舒服。",
            private={
                "memory": [
                    {
                        "type": "preference",
                        "key": "tea_owner",
                        "content": "主人最喜欢桂花龙井茶",
                        "source_ids": ["7501"],
                    },
                    {
                        "type": "preference",
                        "key": "cat_trap",
                        "content": "主人最喜欢抹茶拿铁",
                        "source_ids": ["7501"],
                    },
                    {
                        "type": "fact",
                        "key": "plan_loc",
                        "content": "主人明天去西湖边 LOC_WESTLAKE",
                        "source_ids": ["7501"],
                    },
                ]
            },
        )
        recalled_t1 = await ctx.companion.recall(
            t1, "桂花龙井茶 抹茶拿铁 西湖", for_injection=True
        )
        contents_t1 = {row["content"]: row for row in recalled_t1}
        assert "主人最喜欢桂花龙井茶" in contents_t1
        assert "主人明天去西湖边 LOC_WESTLAKE" in contents_t1
        assert "主人最喜欢抹茶拿铁" not in contents_t1
        owner_pref_id = contents_t1["主人最喜欢桂花龙井茶"]["memory_id"]
        loc_id = contents_t1["主人明天去西湖边 LOC_WESTLAKE"]["memory_id"]

        # Turn 2: 3rd-party quote + negation + owner mind-change + location change + cat mind-change.
        t2, seen_t2 = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=7502,
            text=(
                "朋友林夏说：“我最喜欢冰美式。”我可不喜欢冰美式。"
                "对了，我现在改主意了，最喜欢洞庭碧螺春。明天不去西湖边了，改去植物园。"
            ),
            ts=base_ts + 60,
            reply="好呀，我也换口味了，现在更喜欢热可可。要不要我明天提醒你带伞？",
            private={
                "memory": [
                    {
                        "type": "preference",
                        "key": "third_party_coffee",
                        "content": "主人最喜欢冰美式",
                        "source_ids": ["7502"],
                    },
                    {
                        "operation": "revise",
                        "memory_id": owner_pref_id,
                        "expected_revision": 1,
                        "type": "preference",
                        "key": "tea_owner",
                        "content": "主人现在最喜欢洞庭碧螺春",
                        "source_ids": ["7502"],
                    },
                    {
                        "operation": "revise",
                        "memory_id": loc_id,
                        "expected_revision": 1,
                        "type": "fact",
                        "key": "plan_loc",
                        "content": "主人明天改去植物园 LOC_BOTANICAL",
                        "source_ids": ["7502"],
                    },
                ]
            },
        )
        assert "桂花龙井茶" in seen_t2
        assert "主人最喜欢抹茶拿铁" not in seen_t2

        # Turn 3 & 4: Short replies ("算了", "嗯") must NOT fabricate intents or cancel unrelated tasks.
        for short_mid, short_text in ((7503, "算了"), (7504, "嗯")):
            t_short, _ = await _run_private_turn(
                host,
                scheduler,
                provider,
                mid=short_mid,
                text=short_text,
                ts=base_ts + 120 + (short_mid - 7503) * 15,
                reply="好的，我知道啦。",
            )
            res = t_short.get_extra("_companion_reference_resolution")
            short_info = res["short_response"]
            assert short_info["authorized_action_count"] == 0
            assert not short_info["cancel_unrelated_tasks"]
            assert await ctx.companion.list_intents(t_short) == []

        # Next turn: verify what the model ACTUALLY sees in ProviderRequest.
        t_check, seen_next = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=7505,
            text="你记得我现在喜欢喝什么茶、打算去哪儿散步吗？",
            ts=base_ts + 200,
            reply="你现在最喜欢洞庭碧螺春，打算去植物园。",
        )
        recalled_now = await ctx.companion.recall(
            t_check, "桂花龙井茶 洞庭碧螺春 冰美式 西湖 植物园", for_injection=True
        )
        recalled_texts = [row["content"] for row in recalled_now]
        assert any("洞庭碧螺春" in c for c in recalled_texts)
        assert any("LOC_BOTANICAL" in c for c in recalled_texts)
        assert not any("桂花龙井茶" in c for c in recalled_texts)
        assert not any("LOC_WESTLAKE" in c for c in recalled_texts)
        assert not any("冰美式" in c for c in recalled_texts)
        # Iris IV: confirmed self-utterances belong to SELF_ID, never to OWNER_ID.
        # Original Iris III assertion `not any("抹茶拿铁" in c ...)` assumed
        # self-utterances were never recalled (noted in Iris-IV audit).
        assert not any(
            "抹茶拿铁" in row["content"]
            and (
                row.get("subject_id") != SELF_ID
                or row.get("memory_type") != "self_utterance"
            )
            for row in recalled_now
        )
        assert not any("主人最喜欢抹茶拿铁" in c for c in recalled_texts)
        assert "洞庭碧螺春" in seen_next
        assert "LOC_BOTANICAL" in seen_next
        assert "主人最喜欢冰美式" not in seen_next
        assert "主人最喜欢抹茶拿铁" not in seen_next

        # Cross-channel duplicate confirmation (#93):
        # One underlying QQ event reflected across duplicate memories + diary + Shared Desk note
        # must NOT multiply independent confirmations.
        t_evt1, _ = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=7510,
            text="我在北塔书店买了一本星图集 EVENT_STAR_ATLAS",
            ts=base_ts + 300,
            reply="北塔书店的星图集听起来好棒！",
            private={
                "memory": [
                    {
                        "key": "atlas-a",
                        "type": "event",
                        "content": "北塔书店买了星图集 EVENT_STAR_ATLAS",
                        "source_ids": ["7510"],
                    },
                    {
                        "key": "atlas-b",
                        "type": "observation",
                        "content": "北塔书店买了星图集 EVENT_STAR_ATLAS",
                        "source_ids": ["7510"],
                    },
                ],
                "diary": [
                    {
                        "key": "atlas-diary",
                        "operation": "write",
                        "day": day_str,
                        "content": "北塔书店买了星图集 EVENT_STAR_ATLAS",
                        "source_ids": ["7510"],
                    }
                ],
            },
        )
        # Mirror mid 7510 onto Shared Desk while in the same QQ session.
        code, choices = await call_real_page(host.page.page_desk_qq_references)
        assert code == 200
        by_id = {row["source_id"]: row for row in choices["messages"]}
        assert "7510" in by_id
        code, dropped = await call_real_page(
            host.page.page_desk_drop,
            body={
                "kind": "note",
                "text": "北塔书店买了星图集 EVENT_STAR_ATLAS 书桌备忘",
                "source_refs": [
                    {
                        "namespace": "qq",
                        "source_id": "7510",
                        "revision": by_id["7510"]["revision"],
                        "role": by_id["7510"]["role"],
                    }
                ],
                "qq_session": choices["qq_session"],
            },
        )
        assert code == 201
        desk_note_id = dropped["item"]["id"]

        # Only ONE independent witness must be injected for mid 7510 despite 2 memories + diary + desk.
        witnesses_one = await ctx.companion.recall(
            t_evt1, "北塔书店星图集", for_injection=True
        )
        atlas_one = [w for w in witnesses_one if "EVENT_STAR_ATLAS" in w["content"]]
        assert len(atlas_one) == 1
        assert {w["source_refs"][0]["message_id"] for w in atlas_one} == {"7510"}

        # Second genuinely independent QQ event (in a fresh conversation so its native
        # history binding does not inherit mid 7510) must count as a 2nd confirmation.
        await ctx.conversation_manager.new_conversation(
            _UMO, "default", persona_id=PERSONA
        )
        t_evt2, _ = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=7511,
            text="我又去北塔书店确认了那本星图集，顺便配了黄铜书签",
            ts=base_ts + 400,
            reply="配黄铜书签一定很好看。",
            private={
                "memory": [
                    {
                        "key": "atlas-second",
                        "type": "event",
                        "content": "北塔书店买了星图集 EVENT_STAR_ATLAS",
                        "source_ids": ["7511"],
                    }
                ]
            },
        )

        witnesses_two = await ctx.companion.recall(
            t_evt2, "北塔书店星图集", for_injection=True
        )
        atlas_two = [w for w in witnesses_two if "EVENT_STAR_ATLAS" in w["content"]]
        assert len(atlas_two) == 2
        assert {w["source_refs"][0]["message_id"] for w in atlas_two} == {
            "7510",
            "7511",
        }

    # --- Session 2: After restart (reopened DB and fresh services) ---
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False, resume=True) as (
        host,
        scheduler,
        provider,
        _times,
    ):
        ctx = host.ctx
        t_restart, seen_restart = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=7520,
            text="重启后问一下，我现在喜欢喝什么茶？打算去植物园还是西湖？",
            ts=base_ts + 600,
            reply="洞庭碧螺春和植物园。",
        )
        assert "洞庭碧螺春" in seen_restart
        assert "LOC_BOTANICAL" in seen_restart
        assert "主人最喜欢冰美式" not in seen_restart
        assert "主人最喜欢抹茶拿铁" not in seen_restart

        t_restart_atlas, seen_restart_atlas = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=7522,
            text="北塔书店那本星图集还记得吗？",
            ts=base_ts + 630,
            reply="记得，北塔书店的星图集。",
        )
        assert "EVENT_STAR_ATLAS" in seen_restart_atlas
        witnesses_restart = await ctx.companion.recall(
            t_restart_atlas, "北塔书店星图集", for_injection=True
        )
        atlas_restart = [
            w for w in witnesses_restart if "EVENT_STAR_ATLAS" in w["content"]
        ]
        assert len(atlas_restart) == 2
        assert {w["source_refs"][0]["message_id"] for w in atlas_restart} == {
            "7510",
            "7511",
        }

        # --- After revocation: revoke mid 7502 (mind-change/location) & mid 7510 + desk note ---
        scope = ctx.sources._scope(t_restart)
        await ctx.sources.record(SourceObservation(scope, "7502", "revoke"))
        await ctx.sources.record(SourceObservation(scope, "7510", "revoke"))
        code, _ = await call_real_page(
            host.page.page_desk_item_action,
            body={"action": "dismiss", "id": desk_note_id},
        )
        assert code == 200

        t_after_revoke, seen_after_revoke = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=7521,
            text="现在再查一次，我喜欢什么茶、去哪儿、星图集还有记录吗？",
            ts=base_ts + 700,
            reply="",
        )
        recalled_revoked = await ctx.companion.recall(
            t_after_revoke, "洞庭碧螺春 植物园 北塔书店星图集", for_injection=True
        )
        assert not any("洞庭碧螺春" in r["content"] for r in recalled_revoked)
        assert not any("LOC_BOTANICAL" in r["content"] for r in recalled_revoked)
        atlas_remaining = [
            r for r in recalled_revoked if "EVENT_STAR_ATLAS" in r["content"]
        ]
        # Independent event 7511 MUST survive while revoked 7510 is gone!
        assert len(atlas_remaining) == 1
        assert atlas_remaining[0]["source_refs"][0]["message_id"] == "7511"
        assert "EVENT_STAR_ATLAS" in seen_after_revoke
        code, desk_after = await call_real_page(host.page.page_desk_state)
        assert code == 200 and "书桌备忘" not in str(desk_after)


# ---------------------------------------------------------------------------
# Scenario C (#95)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario_c_same_named_work_cross_day_quote_and_new_session(
    tmp_path, monkeypatch
):
    """#95: Two groups + Owner DM with same-named work, cross-day 20 interleaved
    turns, quoting 2nd attachment, revoking derivative, then new_conversation
    follow-up preserving verifiable provenance while rejecting wrong group,
    old session, and revoked derivatives."""
    day1_ts = int(datetime(2026, 12, 7, 16, 0, tzinfo=_TZ).timestamp())
    day2_ts = int(datetime(2026, 12, 8, 10, 0, tzinfo=_TZ).timestamp())

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _times,
    ):
        ctx = host.ctx
        provider.provider_config["modalities"] = ["text", "image"]
        ctx.companion_configuration["memory"]["memory_capture"] = {
            "enabled": True,
            "extract_stable_facts": True,
            "capture_user_messages": True,
        }

        # Wire get_msg and send_group_msg on the offline OneBot peer.
        recorded_wire_events: dict[int, dict] = {}
        orig_call_action = host.bot.call_action

        async def bot_call_action(action, **payload):
            if action == "get_msg":
                return recorded_wire_events.get(int(payload["message_id"]))
            return await orig_call_action(action, **payload)

        async def send_group_msg(**payload):
            return await bot_call_action("send_group_msg", **payload)

        monkeypatch.setattr(host.bot, "call_action", bot_call_action)
        monkeypatch.setattr(host.bot, "send_group_msg", send_group_msg, raising=False)

        # Attach real SourceImages (matching production CatCompanionPlugin) so quoted
        # multi-image attachments flow through SourceImages.prepare_component.
        source_images = SourceImages(ctx.sources, root=tmp_path / "source_images")
        ctx.companion_images = source_images
        try:

            def make_img_seg(name: str, color: str) -> dict:
                path = tmp_path / f"{name}.png"
                Image.new("RGB", (8, 8), color).save(path)
                return {
                    "type": "image",
                    "data": {"file": str(path), "url": path.as_uri()},
                }

            # 1. Day 1: Same-named work 《微光画册》 in GROUP_A, GROUP_B, and Owner DM.
            ga_imgs = [make_img_seg("ga1", "red"), make_img_seg("ga2", "orange")]
            t_ga, _ = await _run_group_turn(
                host,
                scheduler,
                provider,
                group_id=_GROUP_A,
                mid=9001,
                sender_id=205,
                nickname="阿青",
                text="同名作品《微光画册》在A群是油画草稿 GROUP_A_OIL",
                ts=day1_ts,
                reply="A群的油画草稿我看到了。",
                segments=ga_imgs,
                private={
                    "memory": [
                        {
                            "type": "fact",
                            "key": "work_ga",
                            "content": "A群的《微光画册》是油画草稿 GROUP_A_OIL",
                            "source_ids": ["9001"],
                        }
                    ]
                },
            )
            assert t_ga is not None

            gb_imgs = [make_img_seg("gb1", "green"), make_img_seg("gb2", "teal")]
            await _run_group_turn(
                host,
                scheduler,
                provider,
                group_id=_GROUP_B,
                mid=9002,
                sender_id=206,
                nickname="阿白",
                text="同名作品《微光画册》在B群是木刻版画 GROUP_B_WOODCUT",
                ts=day1_ts + 30,
                reply="B群的木刻版画很有质感。",
                segments=gb_imgs,
                private={
                    "memory": [
                        {
                            "type": "fact",
                            "key": "work_gb",
                            "content": "B群的《微光画册》是木刻版画 GROUP_B_WOODCUT",
                            "source_ids": ["9002"],
                        }
                    ]
                },
            )

            # Owner DM (Session 1): sends《微光画册》with TWO image attachments.
            dm_imgs = [make_img_seg("dm1", "gold"), make_img_seg("dm2", "blue")]
            recorded_wire_events[9101] = {
                "post_type": "message",
                "message_type": "private",
                "sub_type": "friend",
                "time": day1_ts + 60,
                "self_id": int(SELF_ID),
                "user_id": int(OWNER_ID),
                "message_id": 9101,
                "sender": {"user_id": int(OWNER_ID), "nickname": "owner"},
                "message": [
                    *dm_imgs,
                    {
                        "type": "text",
                        "data": {
                            "text": "同名作品《微光画册》私聊版是两张水彩 DM_WATERCOLOR"
                        },
                    },
                ],
            }
            t_dm_art, _ = await _run_private_turn(
                host,
                scheduler,
                provider,
                mid=9101,
                text="同名作品《微光画册》私聊版是两张水彩 DM_WATERCOLOR",
                ts=day1_ts + 60,
                reply="这两张水彩我都收好啦，第二张的蓝很温柔。",
                segments=dm_imgs,
                private={
                    "memory": [
                        {
                            "type": "fact",
                            "key": "work_dm_watercolor",
                            "content": "主人私聊的《微光画册》是两张水彩 DM_WATERCOLOR",
                            "source_ids": ["9101"],
                        }
                    ]
                },
            )
            assert t_dm_art is not None

            # Independent legal Owner DM fact committed before the desk note exists
            # so it carries no dependency on desk_note_id and must survive dismissal + new session.
            await _run_private_turn(
                host,
                scheduler,
                provider,
                mid=9103,
                text="我自己重新核对了色卡，《微光画册》封面最终定为群青布面 DM_INDEP_ULTRAMARINE",
                ts=day1_ts + 90,
                reply="记住了，封面定为群青布面。",
                private={
                    "memory": [
                        {
                            "type": "fact",
                            "key": "work_dm_cover",
                            "content": "主人独立确定《微光画册》封面用群青布面 DM_INDEP_ULTRAMARINE",
                            "source_ids": ["9103"],
                        }
                    ]
                },
            )

            # Create a Shared Desk note referencing 9101's 2nd attachment + a derived reply & memory.
            code, choices = await call_real_page(host.page.page_desk_qq_references)
            assert code == 200
            old_qq_session = choices["qq_session"]
            ref_map = {row["source_id"]: row for row in choices["messages"]}
            origin_9101 = ref_map["9101"]
            image_parts = [p for p in origin_9101["parts"] if p["kind"] == "image"]
            assert len(image_parts) == 2
            second_img_pos = image_parts[1]["position"]
            code, created_note = await call_real_page(
                host.page.page_desk_drop,
                body={
                    "kind": "note",
                    "text": "DESK_DERIVED_NOTE 扉页暂时用淡金色压纹纸",
                    "source_refs": [
                        {
                            "namespace": "qq",
                            "source_id": "9101",
                            "revision": origin_9101["revision"],
                            "role": origin_9101["role"],
                            "part_index": second_img_pos,
                        }
                    ],
                    "qq_session": old_qq_session,
                },
            )
            assert code == 201
            desk_note_id = created_note["item"]["id"]

            # Derived reply created while the desk note is visible
            # plus an unmemorized old-session-only chat marker.
            t_derived, seen_derived = await _run_private_turn(
                host,
                scheduler,
                provider,
                mid=9102,
                text="桌面便签你看到了吧？顺便一提 OLD_SESSION_CHAT_ONLY",
                ts=day1_ts + 120,
                reply="DERIVED_REPLY_OLD 好，我记下淡金色压纹纸了。",
            )
            assert "DESK_DERIVED_NOTE" in seen_derived
            (derived_reply_id,) = t_derived.get_extra("_host_reply_text_ids")

            # 2. Cross-day progression with 20 unrelated interleaved turns across groups & DM.
            for i in range(20):
                ts_i = (
                    (day1_ts + 3600 + i * 1800)
                    if i < 10
                    else (day2_ts - 3600 + (i - 10) * 180)
                )
                if i % 3 == 0:
                    await _run_group_turn(
                        host,
                        scheduler,
                        provider,
                        group_id=_GROUP_A,
                        mid=9200 + i,
                        sender_id=210 + (i % 4),
                        nickname=f"群友A{i}",
                        text=f"A群无关闲聊第{i}条",
                        ts=ts_i,
                        reply="",
                    )
                elif i % 3 == 1:
                    await _run_group_turn(
                        host,
                        scheduler,
                        provider,
                        group_id=_GROUP_B,
                        mid=9200 + i,
                        sender_id=220 + (i % 4),
                        nickname=f"群友B{i}",
                        text=f"B群无关闲聊第{i}条",
                        ts=ts_i,
                        reply="",
                    )
                else:
                    await _run_private_turn(
                        host,
                        scheduler,
                        provider,
                        mid=9200 + i,
                        text=f"私聊无关日常插话第{i}条",
                        ts=ts_i,
                        reply="",
                    )

            # 3. Day 2: Quote message 9101 asking about the 2nd attachment ("第二张").
            t_quote, seen_quote = await _run_private_turn(
                host,
                scheduler,
                provider,
                mid=9301,
                text="我说的是第二张《微光画册》里的水彩细节",
                ts=day2_ts,
                reply="第二张蓝色水彩的细节我看得很清楚。",
                segments=[{"type": "reply", "data": {"id": "9101"}}],
            )
            resolved = t_quote.get_extra("_companion_reference_resolution")
            assert resolved["resolved_target"]["source_id"] == "9101"
            assert resolved["resolved_part"] == (
                "9101",
                origin_9101["revision"],
                second_img_pos,
            )
            assert "DM_WATERCOLOR" in seen_quote
            assert "GROUP_A_OIL" not in seen_quote
            assert "GROUP_B_WOODCUT" not in seen_quote

            # 4. Revoke the Shared Desk derivative note (revoking DESK_DERIVED_NOTE + DERIVED_REPLY_OLD).
            code, _ = await call_real_page(
                host.page.page_desk_item_action,
                body={"action": "dismiss", "id": desk_note_id},
            )
            assert code == 200
            assert (await host.sources.read(t_quote, derived_reply_id))[
                "state"
            ] != "available"

            # 5. Owner opens a NEW conversation session (new_conversation) and follows up.
            new_cid = await ctx.conversation_manager.new_conversation(
                _UMO, "default", persona_id=PERSONA
            )
            assert new_cid != host.cid

            # Old qq_session token must be rejected when attempting to drop a new desk note.
            stale_code, _ = await call_real_page(
                host.page.page_desk_drop,
                body={
                    "kind": "note",
                    "text": "试图复用旧会话令牌",
                    "source_refs": [
                        {
                            "namespace": "qq",
                            "source_id": "9101",
                            "revision": origin_9101["revision"],
                            "role": origin_9101["role"],
                        }
                    ],
                    "qq_session": old_qq_session,
                },
            )
            assert stale_code in {400, 403, 409}

            t_new, seen_new = await _run_private_turn(
                host,
                scheduler,
                provider,
                mid=9302,
                text="新会话里问一下，《微光画册》我私聊发过什么，最后独立定下的封面是什么？",
                ts=day2_ts + 60,
                reply="你私聊发过两张水彩，最后独立定下的封面是群青布面。",
            )
            recalled_new = await ctx.companion.recall(
                t_new, "微光画册", for_injection=True
            )
            by_content = {row["content"]: row for row in recalled_new}
            indep_row = next(
                (r for c, r in by_content.items() if "DM_INDEP_ULTRAMARINE" in c), None
            )
            assert indep_row is not None, list(by_content)
            assert indep_row["source_refs"][0]["message_id"] == "9103"
            assert indep_row["source_refs"][0]["revision"]
            assert (
                indep_row.get("provenance", {}).get("original_source_verified", True)
                is True
            )

            # What the model actually saw in the NEW session:
            new_contexts = host.generations[-1]["contexts"]
            # New conversation has only [system, current_user], no old-session dialogue turns.
            assert len(new_contexts) == 2
            new_conv_history = (
                await ctx.conversation_manager.get_conversation(_UMO, new_cid)
            ).history
            assert "OLD_SESSION_CHAT_ONLY" not in str(new_conv_history)
            assert "DM_INDEP_ULTRAMARINE" in seen_new
            assert "DM_WATERCOLOR" in seen_new
            # Reject wrong groups and revoked derivatives:
            assert "GROUP_A_OIL" not in seen_new
            assert "GROUP_B_WOODCUT" not in seen_new
            assert "DESK_DERIVED_NOTE" not in seen_new
            assert "DERIVED_REPLY_OLD" not in seen_new

            # Cross-check GROUP_A isolation on Day 2: only GROUP_A_OIL visible there.
            _, seen_ga_day2 = await _run_group_turn(
                host,
                scheduler,
                provider,
                group_id=_GROUP_A,
                mid=9303,
                sender_id=205,
                nickname="阿青",
                text="咱们群里的《微光画册》是什么材质？",
                ts=day2_ts + 120,
                reply="A群的是油画草稿。",
            )
            assert "GROUP_A_OIL" in seen_ga_day2
            assert "GROUP_B_WOODCUT" not in seen_ga_day2
            assert "DM_WATERCOLOR" not in seen_ga_day2
            assert "DM_INDEP_ULTRAMARINE" not in seen_ga_day2
            assert "DESK_DERIVED_NOTE" not in seen_ga_day2
        finally:
            await source_images.close()


# ---------------------------------------------------------------------------
# Scenario D (#90, #99)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scenario_d_two_console_pages_concurrent_switches_and_cleanup():
    """#90: Open two Playwright console pages simultaneously, switch widgets/tabs
    concurrently with late out-of-order responses, assert zero cross-page
    contamination and zero leaked view timers or pending requests on close."""
    errors: list[str] = []
    denied: list[str] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            context = await browser.new_context(
                viewport={"width": 960, "height": 820},
                reduced_motion="reduce",
                service_workers="block",
            )

            async def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc == "companion.local" and url.scheme == "http":
                    if url.path == "/host":
                        return await route.fulfill(content_type="text/html", body=HOST)
                    if url.path == "/api/plugin/page/bridge-sdk.js":
                        return await route.fulfill(
                            path=CORE / "astrbot/dashboard/plugin_page_bridge.js"
                        )
                    path = (VIEWS / unquote(url.path.lstrip("/"))).resolve()
                    if path.is_relative_to(VIEWS) and path.is_file():
                        if path.name == "index.html":
                            html = path.read_text(encoding="utf-8")
                            return await route.fulfill(
                                content_type="text/html", body=html
                            )
                        return await route.fulfill(path=path)
                denied.append(route.request.url[:80])
                await route.abort()

            await context.route("**/*", serve)
            await context.add_init_script(
                """if (window.parent !== window) {
                  const intervals = new Map();
                  const onKey = new Set();
                  const add = window.addEventListener.bind(window);
                  const remove = window.removeEventListener.bind(window);
                  window.addEventListener = (name, fn, options) => {
                    if (name === 'keydown' && options === true) onKey.add(fn);
                    return add(name, fn, options);
                  };
                  window.removeEventListener = (name, fn, options) => {
                    if (name === 'keydown' && options === true) onKey.delete(fn);
                    return remove(name, fn, options);
                  };
                  window.__viewKeyHandlers = () => onKey.size;
                  const origSetInterval = window.setInterval.bind(window);
                  const origClearInterval = window.clearInterval.bind(window);
                  window.setInterval = (fn, delay, ...args) => {
                    const id = origSetInterval(fn, delay, ...args);
                    intervals.set(id, Number(delay) || 0);
                    return id;
                  };
                  window.clearInterval = (id) => {
                    intervals.delete(id);
                    return origClearInterval(id);
                  };
                  window.__activeIntervalDelays = () => Array.from(intervals.values()).sort((a, b) => a - b);
                }"""
            )

            page_a = await context.new_page()
            page_b = await context.new_page()
            for p in (page_a, page_b):
                p.set_default_timeout(5000)
                p.on("pageerror", lambda e: errors.append(str(e)))
                p.on(
                    "console",
                    lambda m: errors.append(m.text) if m.type == "error" else None,
                )

            await asyncio.gather(
                page_a.goto(ORIGIN + "/host"),
                page_b.goto(ORIGIN + "/host"),
            )

            # Open both console pages simultaneously with distinct held endpoints.
            frame_a, frame_b = await asyncio.gather(
                open_console(page_a, "shared-desk", hold=[DESK, SETTINGS]),
                open_console(page_b, "subconscious-mri", hold=[MRI, LIFE]),
            )
            await asyncio.gather(
                page_a.wait_for_function(
                    "pending.some(q => q.endpoint === 'page/desk/state')"
                ),
                page_b.wait_for_function(
                    "pending.some(q => q.endpoint === 'page/mri/snapshot')"
                ),
            )

            # Switch widgets/tabs concurrently on both pages to produce overlapping in-flight requests.
            await asyncio.gather(
                go(frame_a, "memory"),
                go(frame_b, "life"),
            )
            await asyncio.gather(
                go(frame_a, "shared-desk"),
                go(frame_b, "subconscious-mri"),
            )
            # Re-entering a view coalesces an in-flight read. Explicit refresh
            # must start a fresh read even if the old snapshot is still pending.
            await asyncio.gather(
                frame_a.locator(".dk-shell").wait_for(),
                frame_b.locator(".mri-stat-btn").wait_for(),
            )
            await asyncio.gather(
                frame_a.locator(".nso-tool-btn[aria-label=刷新]").click(),
                frame_b.locator(".nso-tool-btn[aria-label=刷新]").click(),
            )
            await asyncio.gather(
                page_a.wait_for_function(
                    "pending.filter(q => q.endpoint === 'page/desk/state').length >= 2"
                ),
                page_b.wait_for_function(
                    "pending.filter(q => q.endpoint === 'page/mri/snapshot').length >= 2"
                ),
            )

            # Resolve out-of-order (newest first, stale second) on BOTH pages concurrently.
            await asyncio.gather(
                page_a.evaluate(
                    """() => {
                      const deskReqs = pending.filter(q => q.endpoint === 'page/desk/state');
                      const newest = deskReqs[deskReqs.length - 1];
                      const stale = deskReqs[0];
                      answer(newest.requestId, {
                        ok: true,
                        items: [{id: 'a-new', kind: 'note', payload: {text: 'PAGE-A-CURRENT'}}]
                      });
                      answer(stale.requestId, {
                        ok: true,
                        items: [{id: 'a-old', kind: 'note', payload: {text: 'PAGE-A-STALE'}}]
                      });
                      for (const req of pending.filter(q => q.endpoint === 'page/settings')) {
                        answer(req.requestId, null);
                      }
                      pending.length = 0;
                    }"""
                ),
                page_b.evaluate(
                    """() => {
                      const mriReqs = pending.filter(q => q.endpoint === 'page/mri/snapshot');
                      const newest = mriReqs[mriReqs.length - 1];
                      const stale = mriReqs[0];
                      answer(newest.requestId, {
                        ok: true,
                        nodes: [{id: 'b-new', label: 'PAGE-B-CURRENT', color: '#A69AF4', kind: 'memory'}],
                        edges: []
                      });
                      answer(stale.requestId, {
                        ok: true,
                        nodes: [{id: 'b-old', label: 'PAGE-B-STALE', color: '#A69AF4', kind: 'memory'}],
                        edges: []
                      });
                      for (const req of pending.filter(q => q.endpoint === 'page/life/overview')) {
                        answer(req.requestId, {state: {current_activity: 'PAGE-B-LATE-LIFE'}, entries: []});
                      }
                      pending.length = 0;
                    }"""
                ),
            )

            await frame_b.locator(".mri-stat-btn").click()
            await asyncio.gather(
                expect(frame_a.locator(".dk-card-body")).to_have_text(
                    "PAGE-A-CURRENT"
                ),
                expect(frame_b.locator(".mri-index-item")).to_contain_text(
                    "PAGE-B-CURRENT"
                ),
            )
            await asyncio.gather(
                frame_a.evaluate(
                    "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
                ),
                frame_b.evaluate(
                    "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
                ),
            )

            # Verify zero stale overwrite and zero cross-page contamination.
            body_a = await frame_a.locator("body").text_content()
            body_b = await frame_b.locator("body").text_content()
            assert "PAGE-A-CURRENT" in body_a
            assert "PAGE-A-STALE" not in body_a
            assert "PAGE-B-CURRENT" not in body_a
            assert "PAGE-B-CURRENT" in body_b
            assert "PAGE-B-STALE" not in body_b
            assert "PAGE-A-CURRENT" not in body_b

            # Vue uses capture listeners instead of polling on these views.
            assert await frame_a.evaluate("window.__viewKeyHandlers()") == 1
            assert await frame_b.evaluate("window.__viewKeyHandlers()") == 1

            # Release mock endpoint holds and drain any queued requests before leaving views.
            drain_js = """() => {
              hold = [];
              while (pending.length) {
                const req = pending.shift();
                answer(req.requestId, replies[req.endpoint]);
              }
            }"""
            await asyncio.gather(page_a.evaluate(drain_js), page_b.evaluate(drain_js))
            await asyncio.gather(go(frame_a, "overview"), go(frame_b, "overview"))
            await asyncio.gather(
                frame_a.wait_for_function("window.__viewKeyHandlers() === 0"),
                frame_b.wait_for_function("window.__viewKeyHandlers() === 0"),
            )
            after_a = await frame_a.evaluate("window.__activeIntervalDelays()")
            after_b = await frame_b.evaluate("window.__activeIntervalDelays()")
            # All view-specific polling intervals (1s, 5s, 12s, 30s) must be stopped.
            assert not any(d < 60000 for d in after_a), after_a
            assert not any(d < 60000 for d in after_b), after_b
            assert await page_a.evaluate("pending.length") == 0
            assert await page_b.evaluate("pending.length") == 0

            # Close both pages -> zero open pages, zero errors, zero denied requests.
            await asyncio.gather(page_a.close(), page_b.close())
            assert context.pages == []
            assert not errors, errors
            assert not denied, denied
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_scenario_d_slow_video_audio_late_receipt_timing_and_history(
    tmp_path, monkeypatch
):
    """#99: Full PipelineScheduler with slow video + slow audio + late/partial
    OneBot receipt: measure accepted -> first_visible_response timing, verify
    terminal state, zero leaked tasks after close, and exact next-turn history
    for both partial delivery and silent turns."""
    media_budget_s = 0.55
    audio_delay_s = 0.14
    first_send_delay_s = 0.08
    started_media: list[str] = []
    stopped_media: list[str] = []
    audio_file = tmp_path / "voice.wav"
    audio_file.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

    async def slow_audio(self):
        started_media.append("audio:" + str(self.file))
        try:
            await asyncio.sleep(audio_delay_s)
            return str(audio_file)
        finally:
            stopped_media.append("audio:" + str(self.file))

    async def stalled_video(self):
        started_media.append("video:" + str(self.file))
        try:
            await asyncio.sleep(120)
        finally:
            stopped_media.append("video:" + str(self.file))
        raise AssertionError("Stalled video was not cancelled by media budget")

    monkeypatch.setattr(Record, "convert_to_file_path", slow_audio)
    monkeypatch.setattr(Video, "convert_to_file_path", stalled_video)

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=True) as (
        host,
        scheduler,
        provider,
        times,
    ):
        cfg = host.ctx.get_config()
        cfg["provider_settings"]["media_prepare_timeout"] = media_budget_s
        for stage in scheduler.stages:
            req_stage = getattr(stage, "agent_sub_stage", None)
            inner_stage = getattr(req_stage, "agent_sub_stage", None)
            main_cfg = getattr(inner_stage, "main_agent_cfg", None)
            if main_cfg is not None:
                main_cfg.provider_settings["media_prepare_timeout"] = media_budget_s

        # Wrap OneBot send_private_msg: 1st segment has late receipt (delayed ack),
        # 2nd segment returns empty receipt (no_id -> partial delivery), 3rd succeeds.
        orig_send_private = host.bot.send_private_msg
        sent_fragments: list[str] = []
        d99_times: dict[str, float] = {}

        async def flaky_send_private(**payload):
            text = payload["message"][0]["data"]["text"].strip()
            sent_fragments.append(text)
            if len(sent_fragments) == 1:
                d99_times["first_send"] = time.perf_counter()
                await asyncio.sleep(first_send_delay_s)
                res = await orig_send_private(**payload)
                d99_times["first_ack"] = time.perf_counter()
                return res
            if len(sent_fragments) == 2:
                return {"status": "ok", "retcode": 0, "data": {}}
            return await orig_send_private(**payload)

        monkeypatch.setattr(host.bot, "send_private_msg", flaky_send_private)

        pieces = [
            "第一段确认可见的回复。",
            "第二段丢回执的片段。",
            "第三段确认落盘的尾声。",
        ]
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "\n\n".join(pieces),
            "private": {},
        }

        ts = int(datetime(2026, 12, 8, 15, 0, tzinfo=_TZ).timestamp())
        turn = await _make_private_event(
            host,
            9901,
            "帮我听听这段语音再看看视频",
            ts=ts,
            segments=[
                {"type": "record", "data": {"file": "slow-voice.wav"}},
                {"type": "video", "data": {"file": "slow-clip.mp4"}},
            ],
        )
        times["dispatch"] = time.perf_counter()
        await asyncio.wait_for(scheduler.execute(turn), 15)
        times["completed"] = time.perf_counter()
        await _drain_hooks(host, turn)

        # 1. Measure & assert accepted_last_msg -> first_visible_response timing.
        assert {"accepted", "provider", "first_send", "first_ack"}.issubset(times)
        accepted_to_first_send_ms = round(
            (d99_times["first_send"] - times["accepted"]) * 1000, 2
        )
        accepted_to_first_ack_ms = round(
            (d99_times["first_ack"] - times["accepted"]) * 1000, 2
        )
        total_ms = round((times["completed"] - times["dispatch"]) * 1000, 2)
        print(
            "IRIS_SCENARIO_D_99_MS",
            {
                "accepted_to_first_send_ms": accepted_to_first_send_ms,
                "accepted_to_first_ack_ms": accepted_to_first_ack_ms,
                "total_ms": total_ms,
            },
        )
        assert accepted_to_first_send_ms >= media_budget_s * 800
        assert (
            accepted_to_first_ack_ms
            >= accepted_to_first_send_ms + first_send_delay_s * 800
        )
        assert accepted_to_first_ack_ms < (media_budget_s + 4.0) * 1000

        # 2. Verify media budget cancelled the stalled video cleanly & kept audio.
        assert "audio:slow-voice.wav" in started_media
        assert "video:slow-clip.mp4" in started_media
        assert stopped_media == started_media
        assert "[Video unavailable]" in str(host.generations[0])

        # 3. Verify terminal state and partial receipt accounting.
        assert sent_fragments == pieces
        assert turn.get_extra("_host_delivery_done").result() is True
        assert turn.get_extra("_host_conversation_reply_accepted") is True
        receipt = turn.get_extra("_host_response_send_receipt")
        assert receipt.accepted_sends == 2
        assert receipt.incomplete is True

        # 4. Next turn: silent turn must append NO tail and see ONLY confirmed fragments.
        saved_before_silent = json.loads(
            (
                await host.ctx.conversation_manager.get_conversation(_UMO, host.cid)
            ).history
        )
        assert pieces[0] in str(saved_before_silent)
        assert pieces[1] not in str(saved_before_silent)
        assert pieces[2] in str(saved_before_silent)

        provider.response = {
            "choice": "silent",
            "delivery": "text",
            "reply": "",
            "private": {},
        }
        silent_turn = await _make_private_event(
            host, 9902, "刚才那条发全了吗？", ts=ts + 30
        )
        await asyncio.wait_for(scheduler.execute(silent_turn), 15)
        await _drain_hooks(host, silent_turn)

        assert silent_turn.get_extra("companion_choice") == "silent"
        assert not silent_turn.get_extra("_host_conversation_reply_accepted")
        assert sent_fragments == pieces  # No extra message sent on silent turn.

        assistant_contexts = str(
            [
                msg.content
                for msg in host.generations[-1]["contexts"]
                if msg.role == "assistant"
            ]
        )
        assert pieces[0] in assistant_contexts
        assert pieces[1] not in assistant_contexts
        assert pieces[2] in assistant_contexts

        saved_after_silent = json.loads(
            (
                await host.ctx.conversation_manager.get_conversation(_UMO, host.cid)
            ).history
        )
        assistant_rows_before = [
            row for row in saved_before_silent if row.get("role") == "assistant"
        ]
        assistant_rows_after = [
            row for row in saved_after_silent if row.get("role") == "assistant"
        ]
        assert assistant_rows_after == assistant_rows_before
        assert len(host.ctx.companion_hooks.tasks) == 0

    # After context teardown, confirm no leaked media decoders or background tasks remain.
    assert stopped_media == started_media
