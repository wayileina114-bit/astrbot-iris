import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.life import (
    execute_life_action,
    load_life_wake_inputs,
    search_life_entries,
)
from astrbot.core.companion.soul.service import resolve_soul_persona_id
from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot, dialogue_transport
from tests.iris_stage2.test_live_autonomy_recovery import seed_owner

TOPIC = "冬日居家自制热饮"
RECIPE = "肉桂苹果热橙茶"
WEB = "冬天喝什么最暖？这4款养生热饮在家就能做"
PRIVATE = "分装到两个私人马克杯"


async def act(ctx, at, progress, private=False, topic=TOPIC):
    return await execute_life_action(
        ctx,
        {
            "action": "live_activity",
            "life_state": {
                "current_activity": progress,
                "active_interests": [{"topic": topic, "progress": progress}],
            },
        },
        now=at,
        private_plan=private,
    )


async def browse(ctx, at, chosen):
    ctx.companion_search = SimpleNamespace(
        search_for_life=AsyncMock(
            return_value=[{"title": WEB, "url": "https://example.org/a"}]
        )
    )
    reaction = {"thought": f"我相中了“{RECIPE}”"}
    if chosen:
        reaction["active_interests"] = [
            {"topic": TOPIC, "progress": "查到了" + RECIPE + "的做法"}
        ]
    r = await execute_life_action(
        ctx,
        {"action": "explore_web", "action_params": {"query": "热饮"}},
        now=at,
        react=AsyncMock(return_value=json.dumps(reaction, ensure_ascii=False)),
    )
    assert r["entry"]["outcome"] == "completed"
    return r


@pytest.mark.asyncio
@pytest.mark.parametrize("chosen", [False, True])
async def test_real_life_tea(tmp_path, monkeypatch, chosen):
    async with dialogue_transport(tmp_path, monkeypatch) as t:
        ctx = t.ctx
        at = datetime.now().astimezone() - timedelta(hours=2)
        persona = resolve_soul_persona_id(ctx)

        async def arcs():
            return await ctx.companion_soul.store.list_active_obsessions(persona)

        await browse(ctx, at, chosen)
        if not chosen:
            assert not await arcs()
            assert await search_life_entries(ctx.companion.database, "热饮")
            return
        (first,) = await arcs()
        assert first["topic"] == TOPIC
        await act(ctx, at + timedelta(minutes=7), "正在洗切水果准备煮" + RECIPE)
        (second,) = await arcs()
        assert second["stage"] == "tinkering" and second["arc_id"] == first["arc_id"]
        await act(ctx, at + timedelta(minutes=45), PRIVATE, True)
        assert await arcs() == [second]
        await act(ctx, at + timedelta(minutes=57), "煮好" + RECIPE + "，坐在沙发喝茶")
        (third,) = await arcs()
        assert len(third["notes"]) == 3 and third["notes"][-1].endswith("喝茶")
        assert PRIVATE not in str(third)
        await act(ctx, at + timedelta(minutes=60), third["notes"][-1])
        assert await arcs() == [third]
        payload, _ = await load_life_wake_inputs(ctx, now=at + timedelta(minutes=65))
        assert PRIVATE not in str(payload)
        assert payload["active_obsessions"][0]["topic"] == TOPIC
        assert (
            len(
                await search_life_entries(
                    ctx.companion.database, TOPIC, owner_private=True
                )
            )
            >= 3
        )
        await execute_life_action(
            ctx,
            {"action": "live_activity", "life_state": {"remove_interests": [TOPIC]}},
            now=at + timedelta(minutes=75),
        )
        assert not await arcs()
        await act(ctx, at + timedelta(minutes=80), "再试一次")
        (revived,) = await arcs()
        assert revived["arc_id"] != first["arc_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("choose", [True, False])
async def test_private_decision_boundary(tmp_path, monkeypatch, choose):
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.star.context import Context
    from tests.iris_stage2.test_private_plan_lifecycle import NAME, records

    async with dialogue_transport(tmp_path, monkeypatch) as t:
        now = (
            (datetime.now().astimezone() + timedelta(days=1))
            .replace(hour=0, minute=20, second=0, microsecond=0)
            .timestamp()
        )
        bot = OfflineOneBot(tmp_path)
        scheduler = bot.attach(t.ctx.companion, lambda: now)
        try:
            await seed_owner(scheduler, now)
            at = datetime.fromtimestamp(now - 7200).astimezone()
            await act(t.ctx, at, "准备" + RECIPE)
            await act(t.ctx, at + timedelta(minutes=1), PRIVATE, True)
            for i in range(22):
                await act(
                    t.ctx, at + timedelta(minutes=30 + i), f"绘图{i}", topic="水彩"
                )
            monkeypatch.setattr(scheduler, "_quiet_end", lambda *a: now + 600)
            provider = t.ctx.get_provider_by_id("offline")
            calls = []

            async def endpoint(**kw):
                assert kw["func_tool"].get_tool(NAME)
                calls.append(json.loads(kw["prompt"]))
                if not choose or len(calls) > 2:
                    return LLMResponse(
                        role="assistant", completion_text='{"action":"stay_silent"}'
                    )
                args = {"action": "create", "text": "下次继续" + TOPIC + "，试试少糖"}
                if len(calls) == 2:
                    detail = calls[-1]["personal_thread_details"][0]
                    args = {
                        "action": "pause",
                        "identity": detail["identity"],
                        "revision": detail["revision"],
                    }
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=[NAME],
                    tools_call_args=[args],
                    tools_call_ids=["test"],
                )

            async def lookup(pid):
                return provider

            provider.text_chat = endpoint
            scheduler._llm_call = None
            t.ctx.provider_manager = SimpleNamespace(get_provider_by_id=lookup)
            t.ctx.llm_generate = Context.llm_generate.__get__(t.ctx)
            await scheduler.run_once(force=True)
            assert len(calls) == 1
            assert PRIVATE in str(calls[0]["interest_history"])
            assert len(calls[0]["yesterday_life"]) == 3

            def tea_link(call):
                return next(
                    link
                    for link in call["interest_links"]
                    if call["life_state"]["active_interests"][link["interest_index"]][
                        "topic"
                    ]
                    == TOPIC
                )

            assert len(tea_link(calls[0])["related_entry_ids"]) == 2
            assert not bot.sends
            if not choose:
                assert not await records(t)
                return
            now += 300
            await scheduler.run_once(force=True)
            assert tea_link(calls[1])["related_plan_detail_indexes"] == [0]
            now += 300
            await scheduler.run_once(force=True)
            assert tea_link(calls[2])["related_plan_detail_indexes"] == []
            assert "personal_threads" not in calls[2]
            assert len(await records(t)) == 2 and not bot.sends
            public, _ = await load_life_wake_inputs(
                t.ctx, now=datetime.fromtimestamp(now).astimezone()
            )
            assert PRIVATE not in str(public) and "少糖" not in str(public)
        finally:
            await scheduler.close()


@pytest.mark.asyncio
async def test_qq_to_tea_to_owner_page(tmp_path, monkeypatch):
    import asyncio

    from astrbot.core.companion.interest_history import private_links
    from tests.iris_stage2.test_detail_contract import call_real_page
    from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        t,
        scheduler,
        provider,
        _,
    ):
        now = datetime.now().astimezone()
        await browse(t.ctx, now - timedelta(minutes=35), True)
        await act(t.ctx, now - timedelta(minutes=28), "洗切水果准备煮" + RECIPE)
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "那我去煮" + RECIPE + "啦",
            "private": {"life": {"current_activity": "收拾餐桌后在厨房煮" + RECIPE}},
        }
        e = await t.incoming_event(8141, "好~猫猫去吧")
        e.message_obj.timestamp = int(time.time())
        await scheduler.execute(e)
        if t.ctx.companion_hooks.tasks:
            await asyncio.gather(*tuple(t.ctx.companion_hooks.tasks))
        assert e.get_extra("_host_reply_text_ids")
        await act(t.ctx, now + timedelta(minutes=10), RECIPE + PRIVATE, True)
        await act(t.ctx, now + timedelta(minutes=22), "捧着" + RECIPE + "坐在沙发上喝")
        public, local = await load_life_wake_inputs(
            t.ctx, now=now + timedelta(minutes=24)
        )
        assert PRIVATE not in str(public)
        assert "收拾餐桌" not in str(public)
        scenes = local["_shared_scenes"]
        assert scenes and "收拾餐桌" in str(scenes)
        data = {
            **public,
            **local["private_timeline"],
            "life_state": local["private_life_state"],
        }
        links = private_links(data, [])
        assert scenes[0]["entry_id"] in links[0]["related_entry_ids"]
        status, view = await call_real_page(t.page.life_overview)
        assert status == 200
        path = view["active_obsessions"][0]
        assert path["title"] == TOPIC and PRIVATE in str(path["history"])
        assert "收拾餐桌" in str(path["history"])
        assert WEB not in str(view["active_obsessions"])
        assert "收拾餐桌" not in str(
            await t.ctx.companion_soul.store.list_active_obsessions(
                resolve_soul_persona_id(t.ctx)
            )
        )

        for i in range(9):
            await act(t.ctx, now + timedelta(minutes=30 + i), f"绘图{i}", topic="水彩")
        tomorrow = now + timedelta(hours=23, minutes=59, seconds=59)
        public, snapshot = await load_life_wake_inputs(t.ctx, now=tomorrow)
        payload = {
            **public,
            **snapshot["private_timeline"],
            "life_state": snapshot["private_life_state"],
        }
        assert PRIVATE not in str(public) and "收拾餐桌" not in str(public)
        assert "收拾餐桌" in str(payload)
        assert PRIVATE in str(payload["interest_history"])
        assert any(
            scenes[0]["entry_id"] in link["related_entry_ids"]
            for link in private_links(payload, [])
        )
        assert len(payload["yesterday_life"]) + len(payload["life_entries"]) >= 4
        from astrbot.core.source_manager import SourceObservation

        await t.ctx.sources.record(
            SourceObservation(t.ctx.sources._scope(e), "8141", "revoke")
        )
        _, view = await call_real_page(t.page.life_overview)
        assert "收拾餐桌" not in str(view)
        assert PRIVATE in str(view["active_obsessions"])
        _, revoked = await load_life_wake_inputs(t.ctx, now=tomorrow)
        assert "收拾餐桌" not in str(revoked["private_timeline"])


@pytest.mark.asyncio
async def test_legacy_browse_classification(tmp_path, monkeypatch):
    from astrbot.core.companion.interest_history import identify_browse_only
    from astrbot.core.companion.soul.obsession_arcs import _clean_obsession_topic

    async with dialogue_transport(tmp_path, monkeypatch) as t:
        now = datetime.now().astimezone() - timedelta(hours=1)
        ctx = t.ctx
        await browse(ctx, now, False)
        soul = ctx.companion_soul
        persona = resolve_soul_persona_id(ctx)
        old = await soul.obsessions.on_project_start(
            persona_id=persona,
            topic=_clean_obsession_topic(WEB),
            now_ts=now.timestamp(),
        )
        await soul.obsessions.on_project_start(
            persona_id=persona, topic="积木", now_ts=now.timestamp()
        )
        await identify_browse_only(ctx, soul.store)
        assert soul.store.browse_only_ids == {old["arc_id"]}
        assert [
            a["topic"] for a in await soul.store.list_active_obsessions(persona)
        ] == ["积木"]
        assert await search_life_entries(ctx.companion.database, "热饮")


def test_ambiguous_phrases_never_assign_private_plan():
    from astrbot.core.companion.interest_history import private_links

    topics = ["收集食谱", "冬季饮品"]
    rows = [
        {
            "entry_id": str(i),
            "interest_updates": [
                {"topic": t, "progress": RECIPE + str(i)} for t in topics
            ],
        }
        for i in range(2)
    ]
    rows.append(
        {"entry_id": "qq", "grounding": "confirmed_qq_reply", "summary": RECIPE}
    )
    data = {
        "life_state": {"active_interests": [{"topic": t} for t in topics]},
        "life_entries": rows,
    }
    items = [
        {"text": RECIPE, "_details": {"state": "active"}},
        {"text": topics[0], "_details": {"state": "paused"}},
    ]
    links = private_links(data, items)
    assert len(links) == 2
    assert all(
        "qq" not in link["related_entry_ids"]
        and not link["related_plan_detail_indexes"]
        for link in links
    )


@pytest.mark.asyncio
async def test_one_interest_does_not_renew_other_topics(tmp_path, monkeypatch):
    async with dialogue_transport(tmp_path, monkeypatch) as t:
        at = datetime.now().astimezone() - timedelta(days=3)
        r = await act(t.ctx, at, "第一杯")
        old = r["state"]["active_interests"][-1]
        r = await execute_life_action(
            t.ctx,
            {
                "action": "live_activity",
                "life_state": {
                    "active_interests": [
                        {"topic": TOPIC, "progress": "第一杯"},
                        {"topic": "微缩书立", "progress": "拼好窗户"},
                    ]
                },
            },
            now=at + timedelta(days=2),
        )
        assert r["state"]["active_interests"][0]["updated_at"] == old["updated_at"]
        assert [u["topic"] for u in r["entry"]["interest_updates"]] == ["微缩书立"]
        await act(t.ctx, at + timedelta(days=2, hours=1), "第二杯")
        first = await t.ctx.companion_soul.store.list_active_obsessions(
            resolve_soul_persona_id(t.ctx)
        )
        tea = next(a for a in first if a["topic"] == TOPIC)
        assert tea["expires_at"] > tea["started_at"] + 21 * 86400
        assert tea["notes"] == ["第一杯", "第二杯"]
