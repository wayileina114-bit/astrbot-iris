"""Cross the real QQ, desk, diary, REM and private planning boundaries offline."""

import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from astrbot.core.companion.diary import build_vitality_day_context
from astrbot.core.companion.life import load_life_wake_inputs
from astrbot.core.companion.soul.vitality_events import VitalityEventStore
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.source_manager import SourceObservation
from astrbot.core.star.context import Context
from tests.iris_stage2 import test_autonomy_pipeline as transport
from tests.iris_stage2.test_companion_scenarios_iii import (
    _make_private_event,
    _run_group_turn,
    _run_private_turn,
)
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_interest_path import (
    PRIVATE,
    RECIPE,
    TOPIC,
    WEB,
    act,
    browse,
)
from tests.iris_stage2.test_private_plan_lifecycle import NAME, records
from tests.iris_stage2.test_qq_desk_restart import (
    DERIVED,
    INDEPENDENT,
    NOTE,
    ORIGINAL,
    REPLY,
    _turn,
)
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue
from tests.iris_stage2.test_qq_turn import (
    FRIEND_SAME_NAME_ID,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", ["desk", "qq"])
async def test_r12_album_withdrawal(tmp_path, monkeypatch, withdraw):
    """Require positive, dependent and independent observations on the same host."""
    now = datetime.now(transport._EVENING.tzinfo).replace(
        hour=14, minute=0, second=0, microsecond=0
    )
    monkeypatch.setattr(transport, "_EVENING", now - timedelta(seconds=7822))
    monkeypatch.setattr(time, "time", lambda: now.timestamp())
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _,
    ):
        companion = host.ctx.companion
        soul = host.ctx.companion_soul
        soul.context = host.ctx
        page = host.page
        image = tmp_path / "album.png"
        Image.new("RGB", (8, 9), "gold").save(image)
        provider.provider_config["modalities"] = ["text", "image"]
        root, request = await _turn(
            host,
            scheduler,
            provider,
            7821,
            ORIGINAL,
            REPLY,
            [{"type": "image", "data": {"file": str(image), "url": image.as_uri()}}],
        )
        assert "data:image/" in request
        (receipt,) = root.get_extra("_host_reply_text_ids")
        code, choices = await call_real_page(page.page_desk_qq_references)
        assert code == 200
        selected = {row["source_id"]: row for row in choices["messages"]}
        assert selected[receipt]["text"] == REPLY
        refs = [
            {
                "namespace": "qq",
                **{k: selected[mid][k] for k in ("source_id", "revision", "role")},
            }
            for mid in ("7821", receipt)
        ]
        refs[0]["part_index"] = next(
            p["position"] for p in selected["7821"]["parts"] if p["kind"] == "image"
        )
        code, created = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "text": NOTE,
                "source_refs": refs,
                "qq_session": choices["qq_session"],
            },
        )
        assert code == 201
        note_id = created["item"]["id"]
        derived, seen = await _turn(
            host, scheduler, provider, 7822, "后来我把画册改成了哪种？", DERIVED
        )
        assert all(value in seen for value in (ORIGINAL, REPLY, NOTE))
        (derived_id,) = derived.get_extra("_host_reply_text_ids")
        (memory,) = await companion.remember(
            root,
            await companion.prepare(root),
            [
                {
                    "type": "event",
                    "key": "album",
                    "content": ORIGINAL,
                    "source_ids": ["7821"],
                }
            ],
            automatic=False,
        )
        start = now.replace(hour=0).timestamp()
        async with host.db.get_db() as session:
            day = await build_vitality_day_context(
                PERSONA,
                start,
                start + 86400,
                event_store=VitalityEventStore(soul.store.db_path),
                soul_store=soul.store,
                session=session,
                domain=OWNER_DM,
                authority=companion,
                event=root,
            )
        note_key = f"desk_note:{note_id}"
        assert note_key in {f.event_id for f in day["facts"]}
        assert day["vitality_source_refs"]
        date = now.date().isoformat()
        entry = "画册扉页的雾蓝纸样已改好。"
        diary = await companion.journal.write_quiet_day_diary(
            root,
            {"day": date, "domain": OWNER_DM, **day},
            generate=AsyncMock(return_value={"title": "纸样小记", "content": entry}),
        )
        assert diary["state"] == "completed" and diary["diary"]
        assert entry in str(await companion.read_diary(root, day=date))
        dream = {
            "title": "银杏纸船的渡口",
            "narrative": "我梦见画册里的叶子变成了一艘纸船，漂过铺满金色玻璃的窗台。我捧着小灯跑到桥边，船上的纸页忽然长出翅膀，飞进了一片雾蓝色的海。岸上的猫还在向我挥手。",
            "atmosphere_tags": ["画册", "渡口"],
        }
        endpoint = AsyncMock(return_value=dream)
        with monkeypatch.context() as patch:
            patch.setattr(
                host.ctx,
                "get_using_provider_async",
                AsyncMock(return_value=SimpleNamespace(text_chat=endpoint)),
            )
            cycle = await soul.maybe_run_sleep_cycle(
                persona_id=PERSONA, domain=OWNER_DM, now_ts=now.timestamp()
            )
        assert cycle["state"] == "built" and cycle["dream"]
        assert {note_key, memory["memory_id"]} <= set(
            cycle["dream"]["source_memory_ids"]
        )
        status, mri = await call_real_page(page.page_mri_snapshot)
        assert status == 200 and dream["title"] in str(mri["dream_cards"])
        assert dream["title"] in str(mri["nodes"])
        independent, before = await _turn(host, scheduler, provider, 7823, INDEPENDENT)
        assert DERIVED in before
        if withdraw == "desk":
            status, _ = await call_real_page(
                page.page_desk_item_action, body={"action": "dismiss", "id": note_id}
            )
            assert status == 200
        else:
            await host.sources.record(
                SourceObservation(host.sources._scope(root), "7821", "revoke")
            )
        assert not await companion.read_diary(root, day=date)
        status, mri = await call_real_page(page.page_mri_snapshot)
        assert status == 200 and dream["title"] not in str(mri)
        status, desk = await call_real_page(page.page_desk_state)
        assert status == 200 and NOTE not in str(desk)
        count = len(host.generations)
        status, stale = await call_real_page(
            page.page_desk_cat_reply, body={"note_id": note_id}
        )
        assert status == 409 and stale["error"] == "desk_note_revoked"
        assert NOTE not in str(stale) and len(host.generations) == count
        assert (await host.sources.read(independent, derived_id))[
            "state"
        ] != "available"
        follow, after = await _turn(host, scheduler, provider, 7824, "印章定了什么色？")
        assert (await host.sources.read(follow, "7823"))["text"] == INDEPENDENT
        assert INDEPENDENT in after
        assert all(
            value not in after for value in (NOTE, DERIVED, entry, dream["title"])
        )
        assert (ORIGINAL in after) == (withdraw == "desk")
        assert len(host.bot.sends) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["complete", "drop", "changed_mind", "unused"])
async def test_r13_private_choices_across_days(tmp_path, monkeypatch, choice):
    """Check the plan at each consumer, including the option to ignore the tool."""
    from astrbot.core.companion import life

    # The dialogue writer reads datetime.now(UTC); the planner reads time.time().
    # Keep them on one clock even if a test crosses midnight or 22:20.
    evening = (
        datetime.now().astimezone().replace(hour=22, minute=0, second=0, microsecond=0)
    )
    morning = evening + timedelta(hours=10)
    clock = evening

    class LifeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock.timestamp(), tz)

    monkeypatch.setattr(life, "datetime", LifeClock)
    monkeypatch.setattr(time, "time", lambda: clock.timestamp())
    plan = TOPIC + "，明天试试加入丁香"
    revision = TOPIC + "，还是改用薄荷叶"
    note = "窗边那两个杯子留给我们，等你有空再一起喝。"
    scene = "把肉桂棒和杯碟摆到窗边"
    private_prompts = []

    def deliveries(bot):
        return [action for action, _ in bot.sends if action.startswith("send_")]

    async def decide(host, provider, actions):
        nonlocal clock
        ctx = host.ctx
        bot = transport.OfflineOneBot(tmp_path)
        planner = bot.attach(ctx.companion, time.time, sharing=False)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(planner, "_quiet_end", lambda *a: clock.timestamp() + 600)
                patch.setattr(planner, "_llm_call", None)
                patch.setattr(
                    ctx,
                    "provider_manager",
                    SimpleNamespace(
                        get_provider_by_id=AsyncMock(return_value=provider)
                    ),
                )

                async def endpoint(**kwargs):
                    assert kwargs["func_tool"].get_tool(NAME)
                    prompt = json.loads(kwargs["prompt"])
                    private_prompts.append(prompt)
                    if action == "unused":
                        return LLMResponse(
                            role="assistant", completion_text='{"action":"stay_silent"}'
                        )
                    args = {"action": action}
                    if action == "create":
                        args["text"] = plan
                    else:
                        (shown,) = prompt["personal_thread_details"]
                        args.update(
                            identity=shown["identity"], revision=shown["revision"]
                        )
                        if action == "update":
                            args["text"] = revision
                        elif action == "stale":
                            args.update(
                                action="update",
                                revision=shown["revision"] - 1,
                                text="错误的过期改动",
                            )
                    return LLMResponse(
                        role="assistant",
                        tools_call_name=[NAME],
                        tools_call_args=[args],
                        tools_call_ids=[f"choice-{len(private_prompts)}"],
                    )

                patch.setattr(provider, "text_chat", endpoint)
                for action in actions:
                    clock += timedelta(minutes=10)
                    before = len(private_prompts)
                    result = await planner.run_once(force=True)
                    assert len(private_prompts) == before + 1, result
                    assert deliveries(bot) == ["send_private_msg"]
        finally:
            await planner.close()

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _,
    ):
        ctx = host.ctx
        await browse(ctx, evening - timedelta(minutes=35), True)
        await act(ctx, evening - timedelta(minutes=18), "开始洗水果，还没有煮" + RECIPE)
        shared, _ = await _run_private_turn(
            host,
            scheduler,
            provider,
            mid=9111,
            text="睡前一起坐坐吧。",
            ts=int(clock.timestamp()),
            reply="今晚我先去准备" + RECIPE,
            private={"life": {"current_activity": scene}},
        )
        assert shared.get_extra("_host_conversation_reply_accepted")
        _, before_reply = await life.shared_chat_scenes(
            ctx, evening - timedelta(seconds=1)
        )
        assert not before_reply
        status, dropped = await call_real_page(
            host.page.page_desk_drop,
            body={"kind": "note", "text": note},
        )
        assert status == 201 and dropped["item"]["sender"] == "owner"
        clock += timedelta(minutes=15)
        await act(ctx, clock, RECIPE + PRIVATE, True)
        clock += timedelta(minutes=5)
        await act(ctx, clock, "煮好" + RECIPE + "，放在茶几上")
        public, local = await load_life_wake_inputs(ctx, now=clock)
        assert PRIVATE not in str(public) and scene not in str(public)
        assert scene in str(local["_shared_scenes"])
        shared_ids = {s["entry_id"] for s in local["_shared_scenes"]}
        assert all(
            s["grounding"] == "confirmed_qq_reply" for s in local["_shared_scenes"]
        )
        (interest,) = public["active_obsessions"]
        assert interest["topic"] == TOPIC and WEB not in str(interest)
        (arc,) = await ctx.companion_soul.store.list_active_obsessions(
            PERSONA, now=clock.timestamp()
        )
        assert arc["notes"] == [
            "查到了" + RECIPE + "的做法",
            "开始洗水果，还没有煮" + RECIPE,
            "煮好" + RECIPE + "，放在茶几上",
        ]
        await decide(host, provider, ["unused" if choice == "unused" else "create"])
        assert scene in str(private_prompts[-1])
        rows = await records(host)
        if choice == "unused":
            assert not rows
        else:
            (created,) = rows
            payload = json.loads(created.payload)
            assert created.domain == OWNER_DM and created.revision == 1
            assert payload["origin_kind"] == "self_originated"
            assert payload["owner_id"] == OWNER_ID and payload["text"] == plan
            assert not json.loads(created.source_refs)

    clock = morning
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False, resume=True) as (
        host,
        scheduler,
        provider,
        _,
    ):
        tm = host.ctx.get_llm_tool_manager()
        public, local = await load_life_wake_inputs(host.ctx, now=clock)
        assert PRIVATE not in str(public) and scene not in str(public)
        assert shared_ids <= {s["entry_id"] for s in local["_shared_scenes"]}
        assert any(row["topic"] == TOPIC for row in public["active_obsessions"])
        Context.add_llm_tools(
            SimpleNamespace(provider_manager=SimpleNamespace(llm_tools=tm)),
            *host.plugin.tools,
        )
        calls = []
        cue = "昨晚咱俩坐下以后，你还打算往里面加点什么？"

        async def list_then_wait(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1 and choice != "unused":
                return LLMResponse(
                    role="assistant",
                    tools_call_name=[NAME],
                    tools_call_args=[{"action": "list"}],
                    tools_call_ids=["next-day"],
                )
            return LLMResponse(
                role="assistant",
                completion_text='{"choice":"wait","delivery":"text","reply":"","private":{}}',
            )

        with monkeypatch.context() as patch:
            patch.setattr(provider, "text_chat", list_then_wait)
            question = await _make_private_event(
                host, 9112, cue, ts=int(clock.timestamp())
            )
            await scheduler.execute(question)
        assert len(calls) == (1 if choice == "unused" else 2)
        assert calls[0]["func_tool"].get_tool(NAME)
        assert note in str(calls[0]["contexts"]) and RECIPE in str(calls[0]["contexts"])
        assert plan not in str(calls[0]["contexts"])
        if choice != "unused":
            assert plan in str(calls[-1]["contexts"])
            assert created.entry_id in str(calls[-1]["contexts"])
        assert not question.get_extra("_host_conversation_reply_accepted")
        _, group = await _run_group_turn(
            host,
            scheduler,
            provider,
            group_id=300,
            mid=9113,
            sender_id=int(FRIEND_SAME_NAME_ID),
            nickname="owner",
            text=cue,
            ts=int(clock.timestamp()),
        )
        assert cue in group and all(
            s not in group for s in (PRIVATE, note, scene, plan)
        )
        assert not host.generations[-1]["func_tool"].get_tool(NAME)
        assert deliveries(host.bot) == ["send_private_msg"]
        if choice == "unused":
            assert not await records(host)
            return
        await decide(
            host, provider, ["pause", "resume", "stale", "update", choice, "unused"]
        )
        paused, resumed, stale, updated, closed, final = private_prompts[-6:]
        assert paused["personal_threads"][0]["text"] == plan
        assert any(
            link["related_entry_ids"] and link["related_plan_detail_indexes"] == [0]
            for link in paused["interest_links"]
        )
        assert "personal_threads" not in resumed
        assert resumed["personal_thread_details"][0]["state"] == "paused"
        assert stale["personal_thread_details"] == updated["personal_thread_details"]
        assert updated["personal_threads"][0]["text"] == plan
        assert closed["personal_threads"][0]["text"] == revision
        assert "personal_thread_details" not in final
        rows = await records(host)
        assert {r.entry_id for r in rows} == {created.entry_id}
        assert [r.revision for r in rows] == [1, 2, 3, 4, 5]
        assert [json.loads(r.payload)["state"] for r in rows] == [
            "active",
            "paused",
            "active",
            "active",
            {
                "complete": "completed",
                "drop": "dropped",
                "changed_mind": "changed_mind",
            }[choice],
        ]
        assert not await host.ctx.companion.intentions.planning_threads(
            OWNER_DM, now=clock.timestamp()
        )
