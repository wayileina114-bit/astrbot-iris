"""Compare real life projections, scheduler outcomes and independent transport records."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.life import list_life_entries
from astrbot.core.companion.soul.vitality_events import LifeFact
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_autonomy_recovery import (
    _impulse_state,
    owner_runtime,
    seed_owner,
)
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    _request_evidence_text,
    seed_real_source,
)


async def _question(ctx, domain, mid, body, now):
    event = _make_qq_event(ctx, domain, message_id=mid, sender_id=OWNER_ID, text=body)
    await seed_real_source(
        ctx.companion.database,
        ctx.sources,
        event,
        mid,
        sender_id=OWNER_ID,
        text=body,
        occurred_at=now,
    )
    req = ProviderRequest(
        conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
    )
    await ctx.companion_hooks.prepare(event, req)
    return _request_evidence_text(req)


@pytest.mark.asyncio
async def test_dream_occurrence_crosses_desk_once_and_stays_a_dream(
    tmp_path, monkeypatch
):
    """#35 and #37. Use a real owner memory and a synthetic dream provider."""
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, wire, now, store):
        ctx = scheduler.context
        now[0] = time.time() - 2
        await seed_owner(scheduler, now[0])
        event = _make_qq_event(
            ctx, OWNER_DM, message_id="seed", sender_id=OWNER_ID, text="一起聊了星海"
        )
        await seed_real_source(
            ctx.companion.database,
            ctx.sources,
            event,
            "seed",
            sender_id=OWNER_ID,
            text="一起聊了星海",
            occurred_at=now[0],
        )
        await ctx.companion.remember(
            event,
            await ctx.companion.prepare(event),
            [
                {
                    "type": "event",
                    "key": "stars",
                    "content": "一起聊了星海",
                    "source_ids": ["seed"],
                }
            ],
            automatic=False,
        )
        now[0] = time.time()
        soul = ctx.companion_soul
        soul.context = ctx
        dream = {
            "title": "星海列车之旅",
            "narrative": "我和你乘上去星海的列车，玻璃窗外漂着好多闪闪发亮的月亮，车票上印着一片浅蓝色的海浪。我把票根夹进画本，转身看见你靠着车窗笑，脚下一下子变成了绒软的云朵。",
            "atmosphere_tags": ["星海", "梦境"],
        }
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=dream))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        args = {"persona_id": PERSONA, "domain": OWNER_DM, "now_ts": now[0]}
        manual, automatic = await asyncio.gather(
            soul.dream_now(**args), soul.maybe_run_sleep_cycle(**args)
        )
        assert manual and automatic.get("dream"), automatic
        ident = manual["dream_id"]
        assert ident == automatic["dream"]["dream_id"]
        assert provider.text_chat.await_count == 1
        await soul._auto_place_dream_on_desk(PERSONA, manual)
        await soul._auto_place_dream_on_desk(PERSONA, automatic["dream"])
        cards = desk_mri_api._shared_hub(tmp_path.resolve()).load()["items"]
        assert [
            c["payload"]["dream_id"] for c in cards if c["kind"] == "dream_card"
        ] == [ident]
        assert cards[0]["payload"]["is_dream"] is True
        assert cards[0]["payload"]["reality_level"] == "dream"
        assert len(await soul.store.list_dream_cards(PERSONA)) == 1
        inbox = await soul.store.list_desk_inbox(PERSONA)
        assert [r["item_id"] for r in inbox] == ["dream:" + ident]
        assert _impulse_state(store, "dream:" + ident) == "pending"
        # The first ordinary turn schedules the asynchronous private cache.
        await _question(ctx, OWNER_DM, "warm", "回来啦", now[0])
        await asyncio.gather(*tuple(ctx.companion_hooks.owner_living_cache._tasks))
        for mid, question in [
            ("dream", "我们之前做过关于星海的梦吗？"),
            ("real", "我们真的一起去过星海吗？"),
        ]:
            evidence = await _question(ctx, OWNER_DM, mid, question, now[0])
            related = [
                line
                for line in evidence.splitlines()
                if dream["title"] in line or "去星海的列车" in line
            ]
            assert related, evidence[:450]
            assert all("梦" in line for line in related)
        group = await _question(ctx, GROUP_WIN, "foreign", "我们去过星海吗？", now[0])
        assert dream["title"] not in group and "去星海的列车" not in group
        assert not wire.sends


@pytest.mark.asyncio
async def test_planner_double_failure_vs_chosen_silence(tmp_path, monkeypatch):
    """#39. Count all model attempts, committed activities and transport actions."""
    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, store):
        ctx = planner.context
        await seed_owner(planner, now[0])
        planner._llm_call = None
        ctx.get_config = lambda *args: {
            "timezone": "Asia/Shanghai",
            "agent_runner": {
                "config": {"model": {"fallback_provider_ids": ["other", "other"]}}
            },
        }
        ctx.get_provider_by_id = lambda key: (
            object() if key in {"offline", "other"} else None
        )
        providers = []

        class RateLimitError(Exception):
            pass

        async def fail(**kwargs):
            providers.append(kwargs["chat_provider_id"])
            if providers[-1] == "offline":
                raise RateLimitError("429")
            return SimpleNamespace(
                role="err", completion_text="", finish_reason="error"
            )

        ctx.llm_generate = fail
        assert await planner.run_once(force=True) == "error"
        assert providers == ["offline", "other"]
        assert not await list_life_entries(planner.database)
        assert not wire.sends
        ctx.llm_generate = AsyncMock(return_value='{"action":"stay_silent"}')
        assert await planner.run_once(force=True) == "stay_silent"
        # The optional private review may accept the public proposal. It
        # cannot turn a transport error into a retroactive choice to stay silent.
        prompts = [
            json.loads(call.kwargs["prompt"])
            for call in ctx.llm_generate.await_args_list
        ]
        assert len(prompts) == 2
        assert "pending_public_plan" not in prompts[0]
        assert prompts[1]["pending_public_plan"]["action"] == "stay_silent"
        assert not await list_life_entries(planner.database)
        assert not wire.sends


@pytest.mark.asyncio
async def test_seven_quiet_days_no_compulsory_activity(tmp_path, monkeypatch):
    """#74. Run daily maintenance and planner turns with an empty week of decisions."""
    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, store):
        ctx = planner.context
        cid = await seed_owner(planner, now[0])
        wire.plan = '{"action":"stay_silent"}'
        counts = []
        for _ in range(7):
            assert await planner.run_once() == "stay_silent"
            assert not wire.sends
            assert not await list_life_entries(planner.database)
            assert not (await planner._state()).get("history")
            conversation = await ctx.conversation_manager.get_conversation(
                f"default:FriendMessage:{OWNER_ID}", cid
            )
            assert not json.loads(conversation.history or "[]")
            with closing(sqlite3.connect(store.db_path)) as con:
                tables = con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
                counts.append(
                    {
                        name: con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[
                            0
                        ]
                        for (name,) in tables
                    }
                )
            now[0] += 86400
        assert (
            sum("pending_public_plan" not in json.loads(p) for p in wire.generations)
            == 7
        )
        for key in (
            "desk_inbox",
            "dream_cards",
            "vitality_impulses",
            "vitality_share_receipts",
        ):
            assert not any(row.get(key) for row in counts)


@pytest.mark.asyncio
async def test_simulation_vs_identical_real_activity(tmp_path, monkeypatch):
    """#36. Exercise the page and then compare actual life and delivery outcomes."""
    observations = []
    for simulate in (False, True):
        path = tmp_path / str(simulate)
        path.mkdir()
        async with owner_runtime(path, monkeypatch) as (planner, wire, now, store):
            ctx = planner.context
            await seed_owner(planner, now[0])
            monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: path / "desk")
            plugin = SimpleNamespace(
                context=ctx, services=SimpleNamespace(hooks=ctx.companion_hooks)
            )
            page = plugin.page_api = CompanionPageApi(plugin)
            body = "画完了那张星河"
            if simulate:
                status, response = await call_real_page(
                    page.page_mri_whatif,
                    body={
                        "nodes": ["mood-now", "memory-self"],
                        "scope": "owner_private",
                        "message": body,
                    },
                )
                assert status == 200 and response["persisted"] is False
                assert not wire.sends
                assert not await list_life_entries(planner.database)
                assert not store.list_day_facts(PERSONA, now[0] - 10, now[0] + 1)
            store.record_shareable_fact(
                LifeFact("real", PERSONA, now[0] - 1, "drawing_done", "art", body)
            )
            outcome = await planner.run_once()
            observations.append(
                (
                    outcome,
                    wire.sends,
                    _impulse_state(store, "real"),
                    [
                        (x["kind"], x["outcome"])
                        for x in await list_life_entries(planner.database)
                    ],
                    len(wire.generations),
                )
            )
    assert observations[0] == observations[1]
    assert len(observations[0][1]) == 1 and observations[0][2] == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("already_shared", [True, False])
async def test_new_owner_turn_during_private_handoff(
    tmp_path, monkeypatch, already_shared
):
    """#40, #84. Only a proven send of the same occurrence consumes its old lease."""
    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, store):
        ctx = planner.context
        from datetime import datetime, timedelta, timezone

        # Use the real intake and a resolvable memory, not a fabricated ID.
        local = datetime.fromtimestamp(time.time() + 120, timezone(timedelta(hours=8)))
        if local.hour >= 23:
            local += timedelta(days=1)
            local = local.replace(hour=10)
        now[0] = local.replace(hour=max(local.hour, 10)).timestamp()
        await seed_owner(planner, now[0])
        soul = ctx.companion_soul
        soul.context = ctx
        records = await soul._dream_records(now[0] - 20, OWNER_DM)
        assert records
        dream = await soul.sleep.dream_now(
            persona_id=PERSONA,
            domain=OWNER_DM,
            now_ts=now[0] - 20,
            records=records,
            dream_generator=AsyncMock(
                return_value={
                    "title": "星海飞船之旅",
                    "narrative": "我和你乘上去星海的飞船，玻璃窗外漂着好多闪闪发亮的月亮，车票上印着一片浅蓝色的海浪。我把票根夹进画本，转身看见你靠着船窗笑，脚下一下子变成了绒软的云朵。",
                    "atmosphere_tags": ["星海", "飞船"],
                }
            ),
        )
        assert dream
        key = "dream:" + dream["dream_id"]
        requests = []

        async def generate(**kwargs):
            if not kwargs["prompt"].startswith("{"):
                requests.append(kwargs["prompt"])
                assert _impulse_state(store, key) == "leased"
                body = "刚才那个梦已经讲过了" if already_shared else "刚把花浇完"
                await _question(ctx, OWNER_DM, "new-turn", body, now[0])
                if already_shared:
                    # Replay the same persisted transition used by an accepted
                    # conversational acknowledgement. Do not edit queue rows.
                    assert await soul.sleep.mark_dream_shared(
                        persona_id=PERSONA, dream_id=dream["dream_id"]
                    )
            return await wire.model(**kwargs)

        planner._llm_call = generate
        assert await planner.run_once() == "daily_moment"
        assert len(requests) == 1
        assert len(wire.sends) == int(not already_shared)
        assert _impulse_state(store, key) == ("void" if already_shared else "delivered")
        if already_shared:
            assert not store.get_share_receipt(PERSONA, key)
            with closing(sqlite3.connect(store.db_path)) as con:
                assert con.execute(
                    "SELECT attempt_id, local_date FROM vitality_impulses WHERE persona_id=? AND impulse_id=?",
                    (PERSONA, key),
                ).fetchone() == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["keep", "desk", "private", "later"])
async def test_same_artwork_distinct_real_consumers(tmp_path, monkeypatch, route):
    """#42 and #96. Keep the source constant across local, desk, DM and delayed paths."""
    from aiocqhttp import Event

    from astrbot.api.event import MessageChain
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )
    from tests.iris_stage2.test_qq_turn import SELF_ID

    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, store):
        ctx = planner.context
        await seed_owner(planner, now[0])
        if route == "later":
            now[0] += 4 * 3600
        fact = LifeFact(
            "art:ink", PERSONA, now[0] - 10, "drawing_done", "ink", "星海墨画"
        )
        if route in ("private", "later"):
            store.record_shareable_fact(fact)
        else:
            assert store.record_fact(fact)
        monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
        plugin = SimpleNamespace(
            context=ctx, services=SimpleNamespace(hooks=ctx.companion_hooks)
        )
        page = plugin.page_api = CompanionPageApi(plugin)
        if route == "desk":
            status, item = await call_real_page(
                page.page_desk_drop,
                body={
                    "kind": "note",
                    "experience_key": fact.event_id,
                    "text": fact.safe_label,
                },
            )
            assert status == 201
            status, detail = await call_real_page(
                page.page_experience_detail, query={"item_id": item["item"]["id"]}
            )
            assert status == 200 and fact.safe_label in str(detail)
        if route == "later":
            assert planner._quiet_end(planner._local_now(), planner._config())
            await planner.run_once(force=True)
            assert not wire.sends
            assert not store.get_share_receipt(PERSONA, fact.event_id)
            assert _impulse_state(store, fact.event_id) == "pending"
            from astrbot.core.star.star import StarMetadata, star_map
            from astrbot.core.star.star_handler import (
                EventType,
                StarHandlerMetadata,
                star_handlers_registry,
            )
            from data.plugins.astrbot_plugin_cat_companion.main import (
                CatCompanionPlugin,
            )

            live = CatCompanionPlugin(ctx, config=ctx.companion_configuration)
            live.services.hooks = ctx.companion_hooks
            module = type(live).__module__
            monkeypatch.setitem(
                star_map,
                module,
                StarMetadata(
                    name="astrbot_plugin_cat_companion",
                    star_cls=live,
                    module_path=module,
                ),
            )
            handler = StarHandlerMetadata(
                EventType.OnLLMRequestEvent,
                module + "_prepare_reply",
                "prepare_reply",
                module,
                live.prepare_reply,
                [],
            )
            monkeypatch.setattr(star_handlers_registry, "_handlers", [handler])
            adapter = AiocqhttpAdapter(
                {"id": "default", "ws_reverse_host": "127.0.0.1", "ws_reverse_port": 0},
                {},
                asyncio.Queue(),
            )
            adapter.bot = wire
            ctx.get_config = lambda umo=None: {"timezone": "Asia/Shanghai"}
            ctx.platform_manager.platform_insts = [adapter]
            incoming = Event(
                {
                    "post_type": "message",
                    "message_type": "private",
                    "sub_type": "friend",
                    "time": int(now[0]),
                    "self_id": int(SELF_ID),
                    "user_id": int(OWNER_ID),
                    "message_id": 901,
                    "sender": {"user_id": int(OWNER_ID), "nickname": "owner"},
                    "message": [{"type": "text", "data": {"text": "还没睡呢"}}],
                }
            )
            message = adapter.create_event(await adapter.convert_message(incoming))
            message.set_extra("_trace_persona_id", PERSONA)
            async with ctx.sources.bind(message):
                assert await ctx.companion_hooks.admit_direct(message)
                request = ProviderRequest(
                    conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
                )
                await ctx.companion_hooks.prepare(message, request)
                await message.send(MessageChain().message("NIGHT_REPLY"))
            assert len(wire.sends) == 1 and "NIGHT_REPLY" in str(wire.sends[0])
            assert not store.get_share_receipt(PERSONA, fact.event_id)
            await planner.run_once(force=True)
            assert len(wire.sends) == 1
            assert _impulse_state(store, fact.event_id) == "pending"
            now[0] += 7 * 3600
        await planner.run_once(force=True)
        receipt = store.get_share_receipt(PERSONA, fact.event_id)
        assert len(wire.sends) == {"private": 1, "later": 2}.get(route, 0)
        if route in ("private", "later"):
            assert receipt["history_recorded"] is True
            assert receipt["protocol_message_id"] == str(8100 + len(wire.sends))
            assert any(fact.safe_label in prompt for prompt in wire.generations)
        else:
            assert receipt is None
        assert fact in store.list_day_facts(
            PERSONA, fact.occurred_at_utc - 1, now[0] + 1
        )
        _, _, cache = page._hub_paths()
        assert len(
            [card for card in cache.load()["items"] if card["kind"] == "note"]
        ) == int(route == "desk")


@pytest.mark.asyncio
async def test_private_intent_at_public_scene_time_is_not_a_second_location(
    tmp_path, monkeypatch
):
    """#33. Commit an activity and a coexisting private intention through their writers."""
    from astrbot.core.companion.life import read_life_overview

    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, _):
        ctx = planner.context
        await seed_owner(planner, now[0])
        wire.plan = json.dumps(
            {
                "action": "live_activity",
                "life_state": {"current_activity": "在公园看云", "location": "公园"},
            }
        )
        assert await planner.run_once() == "live_activity"
        event = _make_qq_event(
            ctx, OWNER_DM, message_id="private", sender_id=OWNER_ID, text="去书房吗"
        )
        await seed_real_source(
            planner.database,
            ctx.sources,
            event,
            "private",
            sender_id=OWNER_ID,
            text="去书房吗",
            occurred_at=now[0],
        )
        await ctx.companion.schedule_intents(
            event,
            await ctx.companion.prepare(event),
            [
                {
                    "operation": "schedule",
                    "key": "location",
                    "due_at": now[0],
                    "reason": "去私人书房",
                    "source_ids": ["private"],
                    "wake_on_message": False,
                }
            ],
        )
        (plan,) = await ctx.companion.list_intents(event)
        assert plan["state"] == "pending" and "私人书房" in plan["reason"]
        for private in [True, False]:
            projection = await read_life_overview(
                planner.database, now=planner._local_now(), include_owner_scene=private
            )
            assert projection["state"]["location"] == "公园"
            assert "私人书房" not in str(projection)
            assert len(projection["entries"]) == 1
        assert not wire.sends


@pytest.mark.asyncio
async def test_parallel_interests_music_and_chat_projections_are_not_commands(
    tmp_path, monkeypatch
):
    """#32, #91. Repeat a real music callback while drawing and talking, then project subsets."""
    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, store):
        ctx = planner.context
        now[0] = time.time()
        await seed_owner(planner, now[0])
        soul = ctx.companion_soul
        monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
        track = {"track": "林中山谷", "uploader": "试音", "song_id": "901"}
        a, b, *_ = await asyncio.gather(
            soul.obsessions.on_project_start(
                persona_id=PERSONA,
                topic="画水彩",
                now_ts=now[0],
                scope_tag="public_life",
                initial_note="画布",
            ),
            soul.obsessions.on_project_start(
                persona_id=PERSONA,
                topic="耳机试听",
                now_ts=now[0],
                scope_tag="owner_private",
                initial_note="乐谱",
            ),
            _question(ctx, OWNER_DM, "listen", "画好了么", now[0]),
            *(desk_mri_api.append_desk_music_card(ctx, **track) for _ in range(3)),
        )
        cache = desk_mri_api._shared_hub(tmp_path / "desk")
        (card,) = [c for c in cache.load()["items"] if c["kind"] == "music_card"]
        assert (
            len(
                [
                    r
                    for r in store.list_day_facts(PERSONA, now[0] - 1, now[0] + 60)
                    if r.kind == "music_shared" and r.source_ref == card["id"]
                ]
            )
            == 1
        )
        owner = _make_qq_event(
            ctx, OWNER_DM, message_id="view", sender_id=OWNER_ID, text="看看"
        )
        group = _make_qq_event(
            ctx, GROUP_WIN, message_id="group", sender_id=OWNER_ID, text="看看"
        )
        snapshot = await soul.store.list_active_obsessions(PERSONA)
        for event, expected in [
            (owner, {a["arc_id"], b["arc_id"]}),
            (group, {a["arc_id"]}),
            (owner, {a["arc_id"], b["arc_id"]}),
        ]:
            full = await ctx.companion.read_turn_view(event)
            assert {r.activity_id for r in full.active_activities} == expected
            limited = await ctx.companion.read_turn_view(
                event, budget={"max_activities": 1}
            )
            assert len(limited.active_activities) == 1
        assert await soul.store.list_active_obsessions(PERSONA) == snapshot
        with closing(sqlite3.connect(store.db_path)) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM vitality_event_dedupe WHERE persona_id=? AND event_id=?",
                (PERSONA, "music:" + card["id"]),
            ).fetchone() == (1,)
        assert not wire.sends
