import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_iris_v_memory_h01_h02 import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    _seed_self_utt,
    seed_real_source,
)
from tests.iris_stage2.test_live_retrieval import _message, _project
from tests.iris_stage2.test_live_retrieval import retrieval_runtime as retrieval_runtime
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["match", "other", "withdrawn", "draft", "offline"])
async def test_semantic_origin(retrieval_runtime, mode):
    ctx, db, provider, _ = retrieval_runtime
    now = time.time() - 90 * 86400
    mid = "91230"
    body = "暮色中的海岸"
    event = _make_qq_event(ctx, OWNER_DM, message_id=mid, sender_id=OWNER_ID, text=body)
    rev = await seed_real_source(
        db, ctx.sources, event, mid, sender_id=OWNER_ID, text=body, occurred_at=now
    )
    await ctx.companion.remember(
        event,
        await ctx.companion.prepare(event),
        [{"key": "shore", "content": body, "type": "event", "source_ids": [mid]}],
    )
    await _seed_self_utt(
        db,
        ctx.sources,
        event,
        "91231",
        text="靛青色的灯塔 INDIGO_MARK",
        occurred_at=now + 1,
        persona_id="Other" if mode == "other" else PERSONA,
        origin_source={"message_id": mid, "revision": rev},
        allowed=mode != "withdrawn",
        source_kind="platform_message" if mode == "draft" else "protocol_accepted",
    )
    rows = await ctx.companion.recall(event, body, limit=10)
    key = next(x["memory_id"] for x in rows if x["memory_type"] == "event")
    ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
    idx = ctx.companion_vectors.indexer
    assert await idx.index(event, [key]) == [{"state": "complete"}]
    if mode == "match":
        for i in range(69):
            await _message(ctx, db, str(95000 + i), "周末电影", when=now + 100 + i)
        await db.engine.dispose()
    provider.stall = mode == "offline"
    q = "你上次说过归航时指路那座建筑是什么颜色？"
    ask = await _message(ctx, db, "91312", q)
    view = await _project(ctx, ask)
    assert ("INDIGO_MARK" in view) == (mode == "match"), "semantic reply attribution"
    if mode == "match":
        assert "自己曾说过" in view
    assert provider.calls.count(q) <= 1


@pytest.mark.asyncio
async def test_plan_private_threads(tmp_path, monkeypatch):
    import json

    from astrbot.core.source_manager import SourceObservation
    from tests.iris_stage2.test_autonomy_pipeline import (
        OfflineOneBot,
        dialogue_transport,
    )

    async with dialogue_transport(tmp_path, monkeypatch) as t:
        tool = next(x for x in t.plugin.tools if x.name == "memory_companion_thread")
        scope = []

        async def create(runner):
            ev = runner.run_context.context.event
            await tool.handler(ev, action="create", text="ROOTED_PLUM")
            await tool.handler(
                ev, action="create", text="PERSONAL_PEAR", origin_kind="self_originated"
            )
            scope.append(t.sources._scope(ev))

        await t.speak(644, "wait", "", on_tool=create)
        assert scope
        from tests.iris_stage2.test_live_autonomy_recovery import seed_owner

        bot = OfflineOneBot(tmp_path)
        now = [time.time() + 600]
        scheduler = bot.attach(t.ctx.companion, lambda: now[0])
        await seed_owner(scheduler, now[0])
        bot.plan = json.dumps(
            {
                "action": "live_activity",
                "life_state": {"current_activity": "画画", "location": "画室"},
            }
        )
        try:
            for phase in ("before", "revoked", "changed"):
                if phase == "revoked":
                    await t.sources.record(SourceObservation(scope[0], "644", "revoke"))
                if phase == "changed":
                    t.ctx.companion_configuration["identity"]["owner_ids"] = ["99999"]
                bot.generations.clear()
                now[0] += 600
                await scheduler.run_once(force=True)
                plans = [json.loads(x) for x in bot.generations if x.startswith("{")]
                print("PLAN_KEYS", [list(x) for x in plans])
                assert plans
                for plan in plans:
                    if "personal_threads" in plan:
                        assert (
                            not plan.get("candidates")
                            and "remaining_daily_quota" not in plan
                        ), "private plans reached public planning"
                threads = [
                    item for plan in plans for item in plan.get("personal_threads", [])
                ]
                assert ("ROOTED_PLUM" in str(threads)) == (phase == "before"), (
                    phase,
                    len(plans),
                    len(threads),
                )
                assert ("PERSONAL_PEAR" in str(threads)) == (phase != "changed")
                assert not bot.sends and not t.bot.sends
        finally:
            await scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choice,age",
    [
        ("desk", 30),
        ("desk", 90),
        ("desk", 179),
        ("keep", 90),
        ("defer", 90),
        ("desk", 181),
    ],
)
async def test_shared_story(tmp_path, monkeypatch, choice, age):
    from types import SimpleNamespace

    from astrbot.core.companion import desk_sources
    from tests.iris_stage2.test_owner_artwork_choice import _painting, _question

    async with _painting(tmp_path, monkeypatch, choice) as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        assert await planner.run_once(force=True) == "create_art"
        ctx = planner.context
        at = time.time() + age * 86400
        monkeypatch.setattr(desk_sources, "time", SimpleNamespace(time=lambda: at))

        async def ask(mid, q):
            return await _question(ctx, OWNER_DM, mid, q)

        assert "root_source_id" not in await ask(
            "8830", "紧急排障，桥下的月亮文件打不开"
        )
        first = await ask("8831", "桥下的月亮被船划开了")
        assert ("root_source_id" in first) == (choice == "desk" and age <= 180), (
            "shared art scope and age"
        )
        planner.context.companion_hooks.desk_sources._story_tracker = None
        assert "root_source_id" not in await ask("8832", "桥下的月亮被船划开了")


def test_epoch_without_interpreter_extensions():
    from astrbot.core.companion.participation import _policy_epoch, track_policy

    cfg = {"proactive": {"group_participation": {"enabled": True}}}
    track_policy(cfg)
    policy, version, _, values = _policy_epoch(cfg)
    policy.update(enabled=False)
    policy["enabled"] = True
    _, current, _, after = _policy_epoch(cfg)
    assert values == after and current > version, (
        "ABA must advance the policy generation"
    )


@pytest.mark.asyncio
async def test_ambient_paused_never_claims_playback(tmp_path):
    import json

    from tests.test_living_soul_synergy import (
        NOW,
        LivingSnapshot,
        OwnerScope,
        _make_soul,
        render_owner_synergy_brief,
    )

    soul = _make_soul(tmp_path)
    try:
        await soul.store.set_ambient_enabled(PERSONA, True, now=NOW - 60)
        await soul.store.record_ambient_signal(
            PERSONA,
            "media",
            {"title": "Blue Star", "playback_status": "paused"},
            now=NOW - 20,
            ttl=300,
        )
        view = await soul.owner_private_synergy_brief(PERSONA, now_ts=NOW)
        snapshot = LivingSnapshot(
            scope=OwnerScope(
                instance_id="test",
                adapter_id="qq",
                principal_id="1",
                config_generation=1,
                native_domain="dm",
            ),
            generation=1,
            synergy_brief=json.dumps(view),
            updated_at_ts=NOW,
        )
        text, _ = render_owner_synergy_brief(snapshot, now_ts=NOW)
        assert "暂停" in text and "在听" not in text and "听完" not in text, (
            "paused music claimed as playing"
        )
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_keep_absent_from_public_life(tmp_path, monkeypatch):
    from datetime import datetime

    from astrbot.core.companion.life import load_life_wake_inputs
    from tests.iris_stage2.test_owner_artwork_choice import _painting

    async with _painting(tmp_path, monkeypatch, "keep") as (
        planner,
        _,
        page,
        store,
        posts,
        now,
    ):
        assert await planner.run_once(force=True) == "create_art"
        public, state = await load_life_wake_inputs(
            planner.context, now=datetime.fromtimestamp(now[0] + 10).astimezone()
        )
        assert not any(
            row.get("kind") == "create_art" for row in public["life_entries"]
        ), "keep leaked into public planning"
        assert "kept_private" in str(state["private_timeline"])


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_music_confirmed_only(channels, monkeypatch, confirmed):
    from types import SimpleNamespace

    from astrbot.core.companion import desk_sources
    from data.plugins.astrbot_plugin_cat_companion import desk_mri_api

    c = channels
    monkeypatch.setattr(
        desk_mri_api, "_desk_directory", lambda: c.soul.store.db_path.parent
    )
    event, _ = await c.ask("mus-orig", text="给我分享一首")
    if confirmed:
        event.set_extra("_confirmed_media_delivery", "3987")
    await desk_mri_api.append_desk_music_card(
        c.ctx, track="天色微蓝", uploader="原唱", song_id="version", event=event
    )
    at = time.time() + 90 * 86400
    monkeypatch.setattr(desk_sources, "time", SimpleNamespace(time=lambda: at))
    _, view = await c.ask("mus-old", text="天色微蓝那首曲子")
    assert ("root_source_id" in str(view)) == confirmed, (
        "unconfirmed song or missing share"
    )
    assert "听完" not in str(view)


@pytest.mark.asyncio
async def test_natural_preferences(tmp_path, monkeypatch):
    examples = [
        "我一直喜欢桂花茶。",
        "难道我喜欢玫瑰茶吗？",
        "如果我喜欢绿茶就好了。",
        "歌词里唱的是我喜欢红茶。",
        "角色扮演：我喜欢奶茶。",
        "她说他告诉她我喜欢白茶。",
        "我不是不喜欢乌龙茶。",
    ]
    objects = ["桂花茶", "玫瑰茶", "绿茶", "红茶", "奶茶", "白茶", "乌龙茶"]
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        p.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "我在听。",
            "private": {},
        }

        async def turn(i, text):
            e = await h.incoming_event(55000 + i, text)
            await s.execute(e)
            task = e.get_extra("_companion_consolidation_task")
            if task:
                await task
            if h.ctx.companion_hooks.tasks:
                await asyncio.gather(*tuple(h.ctx.companion_hooks.tasks))
            return e

        for i, text in enumerate(examples):
            e = await turn(i, text)
        mem = [
            {
                "memory_type": "preference",
                "key": "tea" + str(i),
                "content": "主人喜欢" + obj,
                "source_ids": [str(55000 + i)],
            }
            for i, obj in enumerate(objects)
        ]
        batches = []

        async def model(system, prompt):
            ids = {row["message_id"] for row in json.loads(prompt)["batch"]}
            proposals = [row for row in mem if row["source_ids"][0] in ids]
            batches.append(len(proposals))
            return json.dumps({"memory_reviewed": True, "memories": proposals})

        c = h.ctx.companion
        results = [
            await c.consolidator.consolidate(e, llm_call=model) for _ in range(2)
        ]
        assert batches == [6, 1]
        assert [len(result["memories"]) for result in results] == [1, 0], results
        assert sum(result["reviewed_count"] for result in results) == 7
        assert all(not result["errors"] for result in results)
        await turn(9, "我喜欢什么茶，桂花茶吗？")
        view = str(h.generations[-1])
        assert "主人喜欢桂花茶" in view
        for obj in objects[1:]:
            assert "主人喜欢" + obj not in view, obj
        for i, obj in enumerate(objects):
            rows = await c.recall(e, "主人喜欢" + obj, limit=20)
            assert any(row["content"] == "主人喜欢" + obj for row in rows) == (
                i == 0
            ), obj


@pytest.mark.asyncio
async def test_natural_changes(tmp_path, monkeypatch):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        p.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "嗯。",
            "private": {},
        }

        async def turn(i, text):
            e = await h.incoming_event(56000 + i, text)
            await s.execute(e)
            task = e.get_extra("_companion_consolidation_task")
            if task:
                await task
            if h.ctx.companion_hooks.tasks:
                await asyncio.gather(*tuple(h.ctx.companion_hooks.tasks))
            return e

        async def review(e, mem):
            model = AsyncMock(
                return_value=json.dumps({"memory_reviewed": True, "memories": mem})
            )
            result = await h.ctx.companion.consolidator.consolidate(e, llm_call=model)
            assert len(result["memories"]) == len(mem), result
            return result["memories"]

        def item(i, text, **kw):
            return dict(
                memory_type="preference",
                subject="owner",
                epistemic_mode="preference",
                key=["snack", "drink"][i % 2],
                content=text,
                source_ids=[str(56000 + i)],
                **kw,
            )

        await turn(0, "我一直喜欢芋泥酥。")
        e = await turn(1, "我最喜欢喝山楂汁。")
        ids = await review(e, [item(0, "主人喜欢芋泥酥"), item(1, "主人喜欢山楂汁")])
        await turn(2, "刚打错了，我一开始喜欢的就是莲蓉酥。")
        e = await turn(3, "我改主意了，我现在更喜欢柠檬汁。")
        await review(
            e,
            [
                item(
                    2 + i,
                    text,
                    operation="revise",
                    memory_id=ids[i]["memory_id"],
                    expected_revision=ids[i]["revision"],
                    change_kind=kind,
                    former_claim=old,
                )
                for i, (text, kind, old) in enumerate(
                    [
                        ("一开始喜欢的就是莲蓉酥", "correction", "芋泥酥"),
                        ("现在更喜欢柠檬汁", "revision", "山楂汁"),
                    ]
                )
            ],
        )
        await turn(4, "关于莲蓉酥和柠檬汁，原本是什么情况？")
        view = str(h.generations[-1])
        assert "corrected=true" in view
        assert "changed_from=主人喜欢山楂汁" in view
        assert "changed_from=主人喜欢芋泥酥" not in view


@pytest.mark.asyncio
async def test_natural_levels(tmp_path, monkeypatch):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):
        p.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "好呀。",
            "private": {},
        }

        async def turn(i, text):
            e = await h.incoming_event(57000 + i, text)
            await s.execute(e)
            task = e.get_extra("_companion_consolidation_task")
            if task:
                await task
            if h.ctx.companion_hooks.tasks:
                await asyncio.gather(*tuple(h.ctx.companion_hooks.tasks))
            return e

        mem = []
        for i, (mode, text) in enumerate(
            [
                ("dream", "昨晚梦见我去了银杏湾。"),
                ("plan", "我计划明天去银杏湾。"),
                ("confirmed_fact", "今天我已经到了银杏湾。"),
            ]
        ):
            e = await turn(i, text)
            mem.append(
                {
                    "memory_type": "event",
                    "subject": "owner",
                    "epistemic_mode": mode,
                    "key": "bay" + str(i),
                    "content": "主人" + text,
                    "source_ids": [str(57000 + i)],
                }
            )
        model = AsyncMock(
            return_value=json.dumps({"memory_reviewed": True, "memories": mem})
        )
        r = await h.ctx.companion.consolidator.consolidate(e, llm_call=model)
        assert len(r["memories"]) == 3, r
        await turn(4, "银杏湾都发生过什么？")
        view = str(h.generations[-1])
        assert "reality=dream" in view and "reality=plan" in view
        assert "主人今天我已经到了银杏湾" in view
        rows = await h.ctx.companion.recall(e, "银杏湾", limit=20)
        assert (
            len({row["memory_id"] for row in rows if row["content"].startswith("主人")})
            == 3
        )


@pytest.mark.asyncio
async def test_natural_speakers(tmp_path, monkeypatch):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (h, s, p, _):

        async def turn(i, text, reply):
            p.response = {
                "choice": "continue",
                "delivery": "text",
                "reply": reply,
                "private": {},
            }
            e = await h.incoming_event(58000 + i, text)
            await s.execute(e)
            task = e.get_extra("_companion_consolidation_task")
            if task:
                await task
            if h.ctx.companion_hooks.tasks:
                await asyncio.gather(*tuple(h.ctx.companion_hooks.tasks))
            return e

        ids = []
        for i, (user, cat) in enumerate(
            [
                ("我喜欢南瓜饼。", "我喜欢山药糕。"),
                ("我现在更喜欢红豆饼。", "我现在更喜欢栗子糕。"),
            ]
        ):
            e = await turn(i, user, cat)
            mem = []
            for j, (actor, body, source) in enumerate(
                [
                    ("owner", user, str(58000 + i)),
                    ("self", cat, str(8100 + len(h.bot.sends))),
                ]
            ):
                change = (
                    {
                        "operation": "revise",
                        "memory_id": ids[j]["memory_id"],
                        "expected_revision": ids[j]["revision"],
                        "change_kind": "revision",
                    }
                    if i
                    else {}
                )
                mem.append(
                    dict(
                        memory_type="preference",
                        subject=actor,
                        epistemic_mode="preference",
                        key=actor + "snack",
                        content=["主人", "猫猫"][j] + body[1:],
                        source_ids=[source],
                        **change,
                    )
                )
            model = AsyncMock(
                return_value=json.dumps({"memory_reviewed": True, "memories": mem})
            )
            result = await h.ctx.companion.consolidator.consolidate(e, llm_call=model)
            ids = result["memories"]
            assert len(ids) == 2 and result["reviewed_count"] == 1, result
        await turn(2, "我和你以前喜欢的饼和糕，现在分别是什么？", "在想。")
        view = str(h.generations[-1])
        for value in [
            "主人现在更喜欢红豆饼",
            "猫猫现在更喜欢栗子糕",
            "changed_from=主人喜欢南瓜饼",
            "changed_from=猫猫喜欢山药糕",
        ]:
            assert value in view, value
