"""Regression tests for owner chat entering private autonomous life planning."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.companion import proactive_schedule as schedule_module
from astrbot.core.companion.life import (
    _life_thought,
    _load,
    _owner_private_context,
    _write,
    append_life_entry,
    build_group_judge_status,
    contains_planner_narration,
    execute_life_action,
    list_life_entries,
    load_chat_life_inputs,
    load_life_wake_inputs,
    read_day_life_for_diary,
    read_life_overview,
    read_life_state,
    read_owner_activity_card,
    save_life_state,
    search_life_entries,
    sync_life_from_chat,
)
from astrbot.core.companion.proactive_schedule import (
    HostProactiveSchedule,
    owner_chat_age_s,
)
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceHead,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.external_qzone.publication import HostQzonePublication

NOW = datetime(2030, 1, 15, 14, tzinfo=UTC)
OWNER_DOMAIN = '["onebot","bot","42","cat","FriendMessage","123"]'
OWNER_SCOPE = '["onebot","bot","42","FriendMessage","123"]'
GROUP_DOMAIN = '["onebot","bot","42","cat","GroupMessage","456"]'
PUBLIC_MOMENT = "The sourdough rose."


@pytest_asyncio.fixture
async def make_context(tmp_path, monkeypatch):
    databases = []
    monkeypatch.setattr(schedule_module, "load_life_persona", AsyncMock(return_value="Cat"))

    async def make(name, *, now=NOW, energy=0.5):
        database = SQLiteDatabase(str(tmp_path / f"{name}.db"))
        databases.append(database)
        await database.initialize()
        companion = SimpleNamespace(
            database=database,
            domain=lambda event: GROUP_DOMAIN,
            journal=SimpleNamespace(
                find_owner_diary_domains=AsyncMock(return_value=[OWNER_DOMAIN])
            ),
        )
        return SimpleNamespace(
            now=now,
            persona_id="cat",
            companion=companion,
            sources=SimpleNamespace(database=database),
            companion_configuration={
                "proactive": {
                    "enabled": True,
                    "life_enabled": True,
                    "life_provider_id": "test-provider",
                    "quiet_hours_start": 23,
                    "quiet_hours_end": 8,
                },
                "qzone": {"admin_uins": ["123"]},
            },
            get_config=lambda *_: {"timezone": "UTC"},
            companion_configured_actions=SimpleNamespace(
                resolve_account=AsyncMock(return_value=(object(), "42"))
            ),
            companion_soul=SimpleNamespace(
                maybe_run_sleep_cycle=AsyncMock(),
                store=SimpleNamespace(
                    list_active_obsessions=AsyncMock(return_value=[]),
                    get_mood_state=AsyncMock(return_value={"energy": energy}),
                ),
            ),
        )

    yield make
    for database in databases:
        await database.engine.dispose()


async def record_chat(context, when, *, owner=True):
    await sync_life_from_chat(
        context.companion.database,
        context.companion_configuration,
        domain=OWNER_DOMAIN if owner else GROUP_DOMAIN,
        is_owner_private=owner,
        now=when,
    )


async def store_messages(context, *messages):
    async with context.companion.database.get_db() as session:
        for index, (content, allowed, conflicted, sender) in enumerate(messages):
            identity = {"scope": OWNER_SCOPE, "source_id": str(index), "revision": "v1"}
            session.add(SourceRevision(**identity, content=json.dumps({
                "source_kind": "platform_message",
                "sender_id": sender,
                "occurred_at": context.now.timestamp() - 60 + index,
                "text": content,
            })))
            session.add(SourceHead(**identity, allowed=allowed, conflicted=conflicted))
        await session.commit()


def make_schedule(context, *decisions):
    model = AsyncMock(side_effect=[json.dumps(decision) for decision in decisions])
    schedule = HostProactiveSchedule(context, clock=context.now.timestamp, llm_call=model)
    schedule._permitted = AsyncMock(return_value=True)
    schedule._candidates = AsyncMock(return_value={
        ("group", "456"): {"target_type": "group", "target_id": "456"},
    })
    schedule._authorize_wake = AsyncMock(return_value=True)
    schedule._dispatch = AsyncMock(return_value="dispatched")
    return schedule, model


async def qzone_prompt(context):
    service = SimpleNamespace(
        context=context,
        sources=context.sources,
        images=None,
        list_local_own_posts=AsyncMock(return_value=[]),
    )
    publication = HostQzonePublication(SimpleNamespace(service=service, actions=object()))
    publication._can_generate = AsyncMock(return_value=True)
    publication._life_schedule = AsyncMock(return_value=None)
    publication.text = AsyncMock(return_value={"state": "skipped"})
    event = SimpleNamespace(unified_msg_origin="onebot:GroupMessage:456")
    life_context = await publication._life_context(event)
    await publication._draft_post(event, "post_text", "Write a public update.", life_context)
    publication.text.assert_awaited_once()
    return publication.text.call_args.args[2:], publication.text.call_args.kwargs


def test_contact_quota_is_not_a_lived_experience():
    mixed = "刚把晚饭盛进盘子。眼下主动发消息的每日配额已经用完。"
    assert contains_planner_narration({"thought": mixed})
    assert _life_thought(mixed) == "刚把晚饭盛进盘子。"
    assert not contains_planner_narration({"thought": "听说这家店的每日限购配额不多。"})


@pytest.mark.asyncio
async def test_web_reaction_and_configured_limit(make_context):
    fixture = await make_context("web-limit")

    context = SimpleNamespace(
        companion=SimpleNamespace(database=fixture.companion.database),
        companion_configuration={"proactive": {}},
        companion_search=SimpleNamespace(
            search_for_life=AsyncMock(
                return_value=[{"title": "A loaf", "url": "https://example.org/loaf"}]
            )
        ),
    )
    decision = {"action": "explore_web", "action_params": {"query": "bread"}}
    reaction = AsyncMock(
        return_value='{"thought":"I want to try scoring the dough.","things_to_share":[{"summary":"Bread scoring"}]}'
    )
    for _ in range(2):
        result = await execute_life_action(context, decision, now=NOW, react=reaction)
        assert result["entry"]["grounding"] == "real_action"
    assert result["state"]["daily_actions_count"] == 2
    assert result["entry"]["evidence"][0]["url"] == "https://example.org/loaf"
    assert "scoring" in result["entry"]["thought"]
    assert result["state"]["things_to_share"][0]["summary"] == "Bread scoring"
    context.companion_configuration["proactive"]["life_daily_action_limit"] = 2
    result = await execute_life_action(context, decision, now=NOW, react=reaction)
    assert result["outcome"] == "daily_limit"
    assert result["entry"]["kind"] == "explore_web"
    assert result["entry"]["outcome"] == "daily_limit"
    assert context.companion_search.search_for_life.await_count == 2


@pytest.mark.asyncio
async def test_activity_estimate_is_independent_of_wakes_and_chat_clock(make_context):
    context = await make_context("timed-stage")
    db, config = context.companion.database, context.companion_configuration
    context.companion_soul.store.get_mood_state.return_value = None
    decision = {
        "action": "live_activity",
        "action_params": {"activity": "setting up the canvas"},
        "next_think_delay": 3300,
        "life_state": {
            "current_activity": "mixing colors",
            "activity_progress": {
                "duration_seconds": 900, "completed_step": "canvas ready",
                "next_intent": "start painting",
            },
            "location": "studio", "scene_note": "fresh paint on the palette",
        },
    }
    schedule, _ = make_schedule(context, decision)
    assert await schedule.run_once(force=True) == "live_activity"
    due = (await schedule._state())["next_think_at"]
    assert due == NOW.timestamp() + 3300
    await record_chat(context, NOW + timedelta(minutes=6), owner=False)
    at = NOW + timedelta(minutes=10)
    prompt, snap = await load_chat_life_inputs(db, config, domain=GROUP_DOMAIN, now=at)
    assert snap["current_activity"] == "mixing colors"
    assert snap["activity_timing"]["elapsed_seconds"] == 600
    assert snap["activity_timing"]["remaining_seconds"] == 300
    assert "canvas ready" in prompt and "start painting（未确认）" in prompt
    assert "记录时的画面（时间词相对当时）：fresh paint on the palette" in prompt
    assert all("fresh paint" not in line for line in prompt.splitlines() if line.startswith("此刻："))
    assert "10 分钟" in await build_group_judge_status(db, config, domain=GROUP_DOMAIN, now=at)
    later = NOW + timedelta(minutes=15)
    view = await read_life_overview(db, now=later)
    assert view["entries"][0]["activity"] == "mixing colors"
    assert view["state"]["activity_timing"]["status"] == "needs_update"
    assert not view["state"]["current_activity"] and not view["state"]["scene_note"]
    assert "current_activity" not in await read_owner_activity_card(db, now=later)
    public, _ = await load_life_wake_inputs(context, now=later)
    assert public["life_state"]["activity_timing"]["last_activity"] == "mixing colors"
    assert not public["life_state"].get("current_activity")
    assert (await schedule._state())["next_think_at"] == due
    assert (await read_life_state(db))["current_activity"] == "mixing colors"
    assert len(await list_life_entries(db)) == 1


@pytest.mark.asyncio
async def test_private_stage_crosses_midnight_and_new_feedback_wins(make_context):
    start = NOW.replace(hour=23, minute=55)
    context = await make_context("midnight-stage")
    db, config = context.companion.database, context.companion_configuration
    owner = {"domain": OWNER_DOMAIN, "is_owner_private": True}
    await sync_life_from_chat(
        db, config, **owner, now=start,
        life_update={
            "current_activity": "private sketch", "scene_note": "at the window",
            "activity_progress": {"duration_seconds": 600, "next_intent": "private ink"},
        },
    )
    later = start + timedelta(minutes=12)
    prompt, snap = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, activity_in_brief=True, now=later,
    )
    assert "12 分钟" in prompt and "private sketch" in prompt
    assert "此刻：private sketch" not in prompt
    assert "private ink" not in repr(await load_chat_life_inputs(db, config, domain=GROUP_DOMAIN, now=later))
    public, _ = await load_life_wake_inputs(context, now=later)
    assert "private ink" not in repr(public)
    await sync_life_from_chat(
        db, config, **owner, now=later, planned_state=snap,
        life_update={"current_activity": "put the sketch away", "scene_note": "beside the door"},
    )
    await sync_life_from_chat(
        db, config, **owner, now=later + timedelta(seconds=3), planned_state=snap,
        life_update={"current_activity": "private ink", "location": "old room"},
    )
    view = (await read_life_overview(db, now=later + timedelta(minutes=1), include_owner_scene=True))["state"]
    assert view["current_activity"] == "put the sketch away"
    assert view["scene_note"] == "beside the door"
    assert view["activity_timing"] == {"elapsed_seconds": 60, "status": "observed"}


@pytest.mark.asyncio
async def test_legacy_outfit_and_short_activity_are_projected_without_rewriting(make_context):
    context = await make_context("legacy-stage")
    db, config = context.companion.database, context.companion_configuration
    key = ("__companion_life_owner_private__", "life_state", "current")
    outfit = "浅薰衣草紫法兰绒长袖睡衣裙（赤足窝在被窝里）"
    prior = NOW - timedelta(minutes=45)
    fields = {
        "current_activity": "在厨房烧水煮意面", "activity_started_at": prior.isoformat(),
        "outfit": outfit, "scene_note": "刚刚烧水",
    }
    async with db.get_db() as session:
        _write(session, key, None, {**fields, "field_stamps": dict.fromkeys(fields, prior.timestamp())}, prior.timestamp())
        await session.commit()
    prompt, view = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=NOW,
    )
    assert "窝在被窝里" not in prompt
    assert view["outfit"] == "浅薰衣草紫法兰绒长袖睡衣裙（赤足）"
    assert not view["current_activity"]
    assert "上次记录：在厨房烧水煮意面" in prompt
    async with db.get_db() as session:
        head, saved = await _load(session, key)
        assert head.revision == 1 and saved["outfit"] == outfit
    updated = await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True, now=NOW,
        life_update={"outfit": "针织衫，光脚坐在桌旁，披着开衫", "current_activity": "翻书"},
    )
    assert updated["outfit"] == "针织衫，光脚，披着开衫"


@pytest.mark.asyncio
async def test_progress_can_be_refined_without_restarting_or_leaking(make_context):
    context = await make_context("refine-stage")
    db, config = context.companion.database, context.companion_configuration
    start = NOW - timedelta(minutes=12)
    await execute_life_action(
        context, {"action": "live_activity", "life_state": {
            "current_activity": "reading", "location": "study",
            "activity_progress": {"duration_seconds": 1200},
        }}, now=start,
    )
    await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True, now=NOW - timedelta(minutes=2),
        life_update={"current_activity": "reading", "activity_progress": {
            "completed_step": "private chapter", "duration_seconds": 1800,
        }},
    )
    private = (await read_life_overview(db, now=NOW, include_owner_scene=True))["state"]
    timing = private["activity_timing"]
    assert timing["elapsed_seconds"] == 720
    assert timing["remaining_seconds"] == 1080
    assert timing["completed_step"] == "private chapter"
    public, planned = await load_life_wake_inputs(context, now=NOW)
    assert planned["_review_public_scene"]
    assert "private chapter" not in repr(public)
    assert public["life_state"]["activity_timing"]["remaining_seconds"] == 480
    await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True, now=NOW,
        life_update={"location": "outside"},
    )
    moved = (await read_life_overview(db, now=NOW, include_owner_scene=True))["state"]
    assert not moved["current_activity"] and "activity_timing" not in moved


@pytest.mark.asyncio
async def test_ready_is_not_still_preparing_or_already_finished(make_context):
    context = await make_context("at-table")
    db, config = context.companion.database, context.companion_configuration
    started = NOW - timedelta(minutes=26)
    await execute_life_action(
        context, {"action": "live_activity", "life_state": {
            "current_activity": "把意面拌入白酱，盛盘准备吃晚饭",
            "scene_note": "刚把热腾腾的意面盛好端上餐桌",
            "location": "餐桌旁", "outfit": "浅紫色睡衣裙（赤足窝在被窝里）",
        }}, now=started, private_plan=True,
    )
    owner = {"domain": OWNER_DOMAIN, "owner_private": True}
    prompt, view = await load_chat_life_inputs(db, config, now=NOW, **owner)
    assert not view["current_activity"] and not view["scene_note"]
    assert "26 分钟" in prompt and "吃晚饭（未确认）" in prompt
    assert "窝在被窝" not in prompt and "吃完" not in prompt
    schedule, model = make_schedule(context, {"action": "rest"}, {"action": "stay_silent"})
    assert await schedule.run_once(force=True) == "stay_silent"
    public, private = [json.loads(call.kwargs["prompt"]) for call in model.await_args_list]
    assert "意面" not in repr(public)
    timing = private["life_state"]["activity_timing"]
    assert timing["status"] == "transition" and timing["elapsed_seconds"] == 1560
    assert timing["next_intent"] == "吃晚饭"
    await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True,
        planned_state=view, now=NOW, life_update={"current_activity": "吃完饭了，在擦桌子"},
    )
    _, fresh = await load_chat_life_inputs(db, config, now=NOW + timedelta(minutes=1), **owner)
    assert fresh["current_activity"] == "吃完饭了，在擦桌子"
    assert not fresh["scene_note"] and not fresh["activity_timing"].get("next_intent")


@pytest.mark.asyncio
async def test_outfit_only_change_cannot_retimestamp_a_superseded_scene(make_context):
    context = await make_context("outfit-only")
    db, config = context.companion.database, context.companion_configuration
    await execute_life_action(
        context, {"action": "live_activity", "life_state": {
            "current_activity": "old work", "location": "old room",
        }}, now=NOW - timedelta(hours=1),
    )
    await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True, now=NOW - timedelta(minutes=20),
        life_update={"current_activity": "private walk", "location": "outside"},
    )
    await execute_life_action(
        context, {"action": "daily_moment", "life_state": {"outfit": "wool coat"}}, now=NOW,
    )
    owner = (await read_life_overview(db, now=NOW, include_owner_scene=True))["state"]
    assert owner["current_activity"] == "private walk" and owner["location"] == "outside"
    assert owner["outfit"] == "wool coat"
    _, public = await load_chat_life_inputs(db, config, domain=GROUP_DOMAIN, now=NOW)
    assert not public["current_activity"] and not public["location"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stay_silent", "daily_moment", "journal"])
async def test_private_planner_cannot_replace_lived_state_with_control_text(make_context, action):
    context = await make_context("invalid-life")
    db = context.companion.database
    await sync_life_from_chat(
        db, context.companion_configuration, domain=OWNER_DOMAIN, is_owner_private=True,
        now=NOW - timedelta(minutes=20),
        life_update={"current_activity": "boiling pasta", "location": "kitchen", "outfit": "apron"},
    )
    before = await read_life_overview(db, now=NOW, include_owner_scene=True)
    context.companion_soul.apply_vitality_event = AsyncMock()
    decision = {
        "action": action,
        "thought": "安静待着" if action == "stay_silent" else "我现在是一个人工智能助手，没有实体身体。",
        "life_state": {"current_activity": "waiting", "location": "digital room", "outfit": "none"},
    }
    schedule, model = make_schedule(context, {"action": "rest"}, decision)
    assert await schedule.run_once(force=True) == "stay_silent"
    assert model.await_count == 2
    private = model.await_args_list[-1].kwargs
    assert "remaining_daily_quota" not in json.loads(private["prompt"])
    assert private["system_prompt"].startswith("Cat")
    schedule._dispatch.assert_not_awaited()
    result = await execute_life_action(context, decision, private_plan=True, now=NOW)
    assert result["entry"] is None
    assert before == await read_life_overview(db, now=NOW, include_owner_scene=True)
    context.companion_soul.apply_vitality_event.assert_not_called()


@pytest.mark.asyncio
async def test_missing_life_persona_defers_before_generation(make_context, monkeypatch):
    context = await make_context("no-persona")
    monkeypatch.setattr(schedule_module, "load_life_persona", AsyncMock(return_value=""))
    schedule, model = make_schedule(context)
    assert await schedule.run_once(force=True) == "deferred"
    model.assert_not_awaited()
    schedule._dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_overview_and_dm_share_latest_scene_without_changing_qzone(make_context):
    context = await make_context("one-cat")
    database = context.companion.database
    config = context.companion_configuration
    config["identity"] = {"enabled": True, "owner_ids": ["123"]}
    await save_life_state(database, {
        "current_activity": "在沙发上发呆",
        "scene_note": "窝在沙发里",
        "mood": "放松",
        "updated_at": (NOW - timedelta(hours=1)).isoformat(),
    })
    public = await read_life_overview(database, now=NOW)
    assert public["state"]["current_activity"] == "在沙发上发呆"
    outward = await qzone_prompt(context)

    for domain, activity, stamp, owner in (
        ('["onebot","bot","43","cat","FriendMessage","123"]', "泡茶", NOW - timedelta(minutes=5), True),
        (OWNER_DOMAIN, "和主人吃番茄锅", NOW - timedelta(minutes=2), True),
        (GROUP_DOMAIN, "群里玩游戏", NOW - timedelta(minutes=1), False),
    ):
        await sync_life_from_chat(
            database, config, domain=domain, is_owner_private=owner, now=stamp,
            life_update={"current_activity": activity}, record_chat_timestamp=False,
        )

    state = (await read_life_overview(database, now=NOW, include_owner_scene=True))["state"]
    assert state["current_activity"] == "和主人吃番茄锅"
    assert state["scene_note"] == ""
    assert state["mood"] == "放松"
    card = await read_owner_activity_card(database, now=NOW)
    assert card["current_activity"] == state["current_activity"]
    event = SimpleNamespace(is_private_chat=lambda: True, get_sender_id=lambda: "123")
    _, dm_state = await load_chat_life_inputs(database, config, now=NOW, event=event, domain=OWNER_DOMAIN)
    assert dm_state["current_activity"] == state["current_activity"]
    assert await read_life_overview(database, now=NOW, include_owner_scene=False) == public
    assert await qzone_prompt(context) == outward


@pytest.mark.asyncio
async def test_legacy_private_snapshot_preserves_owner_dm_scene(make_context):
    now = NOW.replace(hour=20)
    global_at = now.replace(hour=18, minute=6)
    outfit_at = now.replace(hour=19, minute=25)
    scene_at = now.replace(hour=19, minute=36)
    legacy_at = now.replace(hour=19, minute=50)
    context = await make_context("legacy-private-scene", now=now)
    context.companion_soul.store.get_mood_state.return_value = None
    database = context.companion.database
    global_key = ("__companion_life__", "life_state", "current")
    owner_key = (OWNER_DOMAIN, "life_state", "current")
    private_key = ("__companion_life_owner_private__", "life_state", "current")
    global_scene = {"outfit": "睡裙", "current_activity": "吃番茄面"}
    dm_scene = {
        "outfit": "白色短款羽绒服",
        "scene_note": "吃完海底捞",
        "current_activity": "窝在主人怀里打盹",
    }
    dm_stamps = {
        "outfit": outfit_at.timestamp(),
        "scene_note": scene_at.timestamp(),
        "current_activity": scene_at.timestamp(),
    }
    async with database.get_db() as session:
        _write(session, global_key, None, {
            **global_scene,
            "updated_at": global_at.isoformat(),
            "autonomous_fields": dict.fromkeys(global_scene, global_at.timestamp()),
        }, global_at.timestamp())
        await session.commit()
    public = await read_life_overview(database, now=now, include_owner_scene=False)
    assert {key: public["state"][key] for key in global_scene} == global_scene
    outward = await qzone_prompt(context)

    async with database.get_db() as session:
        _write(session, owner_key, None, {
            "owner_private": True,
            "fields": {
                key: {"at": dm_stamps[key], "value": value}
                for key, value in dm_scene.items()
            },
        }, scene_at.timestamp())
        _write(session, private_key, None, {
            **global_scene,
            "updated_at": legacy_at.isoformat(),
        }, legacy_at.timestamp())
        await session.commit()

    owner = await read_life_overview(database, now=now, include_owner_scene=True)
    assert {key: owner["state"][key] for key in dm_scene} == dm_scene
    planner, snapshot = await load_life_wake_inputs(context, now=now)
    assert snapshot["recent_owner_cues"] == []
    assert {key: snapshot["private_life_state"][key] for key in dm_scene} == dm_scene
    assert planner["life_state"]["outfit"] == global_scene["outfit"]
    assert not planner["life_state"].get("current_activity")
    assert dm_scene["current_activity"] not in repr(planner)

    schedule, model = make_schedule(
        context,
        {"action": "rest"},
        {"action": "journal", "life_state": {"outfit": dm_scene["outfit"], "mood": "安心"}},
    )
    assert await schedule.run_once(force=True) == "journal"
    assert model.await_count == 2
    public_prompt, private_prompt = [
        json.loads(call.kwargs["prompt"]) for call in model.await_args_list
    ]
    assert public_prompt["life_state"] == planner["life_state"]
    assert {key: private_prompt["life_state"][key] for key in dm_scene} == dm_scene
    schedule._dispatch.assert_not_awaited()

    async with database.get_db() as session:
        _, written = await _load(session, private_key)
    assert written["mood"] == "安心"
    assert written["field_stamps"] == {**dm_stamps, "mood": now.timestamp()}
    owner = await read_life_overview(database, now=now, include_owner_scene=True)
    assert {key: owner["state"][key] for key in dm_scene} == dm_scene
    assert await read_life_overview(database, now=now, include_owner_scene=False) == public
    assert await qzone_prompt(context) == outward


@pytest.mark.asyncio
async def test_verified_owner_chat_reaches_only_the_private_local_planner(make_context):
    context = await make_context("reconnected")
    await sync_life_from_chat(
        context.companion.database, context.companion_configuration,
        domain=OWNER_DOMAIN, is_owner_private=True, now=NOW - timedelta(minutes=2),
        life_update={"current_activity": "和主人吃番茄锅", "mood": "开心"},
    )
    await store_messages(
        context,
        *((f"owner-cue-{i} " + "x" * 300, True, False, "123") for i in range(5)),
        ("revoked-secret", False, False, "123"),
        ("conflicted-secret", True, True, "123"),
        ("bot-echo", True, False, "42"),
    )
    private_thought = "Private journal thought"
    private_activity = "Private journal activity"
    schedule, model = make_schedule(
        context,
        {"action": "rest"},
        {
            "action": "journal",
            "thought": private_thought,
            "life_state": {"current_activity": private_activity},
        },
    )

    assert await schedule.run_once(force=True) == "journal"
    assert model.await_count == 2
    public, private = [call.kwargs for call in model.await_args_list]
    assert "owner-cue-" not in public["prompt"]
    private_input = json.loads(private["prompt"])
    cues = private_input["recent_owner_cues"]
    assert 0 < len(cues) <= 3
    assert all(cues)
    assert sum(map(len, cues)) <= 240
    assert "owner-cue-4" in " ".join(cues)
    assert all(cue.startswith("owner-cue-") for cue in cues)
    assert private_input["candidates"] == []
    schedule._dispatch.assert_not_awaited()
    planner, snapshot = await load_life_wake_inputs(context, now=NOW)
    assert snapshot["private_life_state"]["current_activity"] == private_activity
    assert private_activity not in repr(planner)
    database = context.companion.database
    assert private_thought not in repr(await list_life_entries(database))
    owner = await read_life_overview(database, now=NOW, include_owner_scene=True)
    assert owner["state"]["current_activity"] == private_activity
    assert owner["state"]["mood"] == "开心"
    assert owner["today_count"] == 1
    assert owner["counts_by_kind"] == {"journal": 1}
    assert owner["entries"][0]["thought"] == private_thought
    assert (await read_owner_activity_card(database, now=NOW))["current_activity"] == private_activity
    public = await read_life_overview(database, now=NOW)
    assert public["today_count"] == 0
    assert public["entries"] == []
    assert private_activity not in repr(public)
    assert private_activity not in repr(await qzone_prompt(context))
    assert not (await schedule._state()).get("history")


@pytest.mark.asyncio
async def test_local_life_keeps_the_exchange_and_unfinished_plans_private(make_context):
    context = await make_context("conversation")
    database = context.companion.database
    # Exercise the publication filter even when every referenced source is readable.
    context.companion._legacy_memory_available = lambda payload: True
    context.sources.read_many_in_session = AsyncMock(
        side_effect=lambda session, event, refs, **kwargs: {
            ref: {"state": "available"} for ref in refs
        }
    )
    context.companion_soul.store.get_mood_state.return_value = {
        "energy": 0.7,
        "warmth": 0.92,
        "last_owner_msg_ts": NOW.timestamp() - 60,
    }
    await store_messages(
        context,
        ("owner-request", True, False, "123"),
        ("retracted", False, False, "123"),
    )
    await sync_life_from_chat(
        database,
        context.companion_configuration,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=NOW - timedelta(minutes=1),
        life_update={"current_activity": "private-tea", "mood": "private-happy"},
    )
    async with database.get_db() as session:
        for index, (source, revision, text) in enumerate(
            (
                ("0", "v1", "self-promise"),
                ("0", "changed", "wrong-revision"),
                ("1", "v1", "reply-to-revoked"),
            )
        ):
            identity = {
                "scope": OWNER_SCOPE,
                "source_id": f"reply{index}",
                "revision": "r",
            }
            session.add(SourceHead(**identity))
            session.add(
                SourceRevision(
                    **identity,
                    content=json.dumps(
                        {
                            "source_kind": "protocol_accepted",
                            "sender_id": "42",
                            "delivery_kind": "text",
                            "text": text,
                            "occurred_at": None,
                            "origin_source": {
                                "message_id": source,
                                "revision": revision,
                            },
                        }
                    ),
                )
            )
        for index, (kind, payload, source) in enumerate(
            (
                ("reflection", {"text": "private-relief"}, "0"),
                ("memory", {"memory_type": "event", "content": "private-history"}, "0"),
                (
                    "memory",
                    {
                        "memory_type": "commitment",
                        "continuity_status": "open",
                        "content": "private-promise",
                    },
                    "0",
                ),
                (
                    "memory",
                    {
                        "memory_type": "open_task",
                        "continuity_status": "open",
                        "content": "done-task",
                        "_continuity_key": "done",
                    },
                    "0",
                ),
                (
                    "memory",
                    {
                        "memory_type": "open_task",
                        "continuity_status": "resolved",
                        "content": "done-task",
                        "_continuity_key": "done",
                    },
                    "0",
                ),
                (
                    "intention",
                    {
                        "state": "pending",
                        "reason": "private-notify",
                        "due_at": NOW.timestamp() + 900,
                    },
                    "0",
                ),
                ("intention", {"state": "pending", "reason": "revoked-notify"}, "1"),
                (
                    "reflection",
                    {"text": "restricted-note", "sensitivity": "restricted"},
                    "0",
                ),
            )
        ):
            identity = {
                "domain": OWNER_DOMAIN,
                "kind": kind,
                "entry_id": f"k{index}",
                "revision": 1,
            }
            session.add(CompanionHead(**identity))
            session.add(
                CompanionRevision(
                    **identity,
                    payload=json.dumps(payload),
                    source_refs=json.dumps([{"message_id": source, "revision": "v1"}]),
                    created_at=NOW.timestamp() - 30 + index,
                )
            )
        await session.commit()

    schedule, model = make_schedule(
        context,
        {"action": "rest"},
        {
            "action": "journal",
            "action_params": {
                "title": "private-title",
                "content": "private-journal",
                "reach_out": {"target_type": "group", "target_id": "456"},
                "save_note": True,
            },
        },
    )
    assert await schedule.run_once(force=True) == "journal"
    public, local = [
        json.loads(call.kwargs["prompt"]) for call in model.await_args_list
    ]
    assert "owner_private_context" not in public
    private = local["owner_private_context"]
    assert [(m["sender"], m["text"]) for m in private["recent_owner_messages"]] == [
        ("owner", "owner-request"),
        ("self", "self-promise"),
    ]
    assert private["open_followups"][0]["content"] == "private-promise"
    assert private["pending_intentions"][0]["reason"] == "private-notify"
    assert private["recent_chat_reflections"][0]["text"] == "private-relief"
    assert private["recent_memories"][0]["content"] == "private-history"
    assert local["life_state"]["mood"] == "private-happy"
    assert local["current_mood"]["warmth"] == 0.92
    assert "mode" not in local["current_mood"]
    assert "mood_activity_bias" not in local
    assert "mood_activity_instruction" not in local
    assert "current_mood" not in public
    assert local["candidates"] == []
    for marker in (
        "done-task",
        "revoked-notify",
        "restricted-note",
        "wrong-revision",
        "reply-to-revoked",
    ):
        assert marker not in repr(local)
    owner = await read_life_overview(database, now=NOW, include_owner_scene=True)
    assert owner["entries"][0]["title"] == "private-title"
    assert owner["entries"][0]["thought"] == "private-journal"
    assert owner["entries"][0]["artifacts"] == []
    outward = repr(
        (
            public,
            await list_life_entries(database),
            await schedule._state(),
            await qzone_prompt(context),
        )
    )
    for marker in ("owner-request", "self-promise", "private-"):
        assert marker not in outward
    schedule._dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_timeline_survives_midnight_and_keeps_private_shares_local(
    make_context,
):
    context = await make_context("same-life")
    database = context.companion.database
    config = context.companion_configuration
    yesterday = NOW - timedelta(days=1)
    await save_life_state(
        database,
        {
            "current_activity": "public-reading",
            "outfit": "blue",
            "updated_at": (yesterday - timedelta(hours=1)).isoformat(),
        },
    )
    await sync_life_from_chat(
        database,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=yesterday,
        life_update={"current_activity": "private-baking", "outfit": "apron"},
    )
    context.companion_soul.apply_vitality_event = AsyncMock()
    await execute_life_action(
        context,
        {
            "action": "journal",
            "action_params": {"title": "private-sourdough", "content": "private-bread"},
            "life_state": {
                "current_activity": "private-cooling",
                "things_to_share": [{"summary": "private-bread-ready"}],
            },
        },
        now=yesterday + timedelta(minutes=1),
        private_plan=True,
    )
    context.companion_soul.apply_vitality_event.assert_awaited_once()
    await execute_life_action(
        context,
        {
            "action": "stay_silent",
            "life_state": {"current_activity": "public-reading", "outfit": "blue"},
        },
        now=yesterday + timedelta(minutes=2),
    )
    await record_chat(context, NOW - timedelta(minutes=1))
    overview = await read_life_overview(database, now=NOW, include_owner_scene=True)
    assert overview["state"]["current_activity"] == "private-cooling"
    assert overview["state"]["outfit"] == "apron"
    assert overview["today_count"] == 0
    assert overview["entries"][0]["title"] == "private-sourdough"
    day = yesterday.date().isoformat()
    filtered = await list_life_entries(
        database,
        day=day,
        kinds="journal",
        include_owner_scene=True,
    )
    assert filtered[0]["title"] == "private-sourdough"
    diary = await read_day_life_for_diary(database, day, include_owner_scene=True)
    assert diary[0]["thought"] == "private-bread"
    assert not await read_day_life_for_diary(database, day)
    assert await search_life_entries(database, "sourdough", owner_private=True)
    assert not await search_life_entries(database, "sourdough")
    owner_prompt, _ = await load_chat_life_inputs(
        database,
        config,
        domain=OWNER_DOMAIN,
        owner_private=True,
        now=NOW,
    )
    assert "private-sourdough" in owner_prompt and "private-bread-ready" in owner_prompt
    group = await load_chat_life_inputs(
        database,
        config,
        domain=GROUP_DOMAIN,
        owner_private=False,
        now=NOW,
    )
    context.companion_soul.owner_private_living_brief = AsyncMock(
        return_value={
            "scope_tag": "owner_private",
            "desk_inbox": [{"title": "private-teacup"}],
        }
    )
    schedule, model = make_schedule(
        context, {"action": "rest"}, {"action": "stay_silent"}
    )
    assert await schedule.run_once(force=True) == "stay_silent"
    public, local = [
        json.loads(call.kwargs["prompt"]) for call in model.await_args_list
    ]
    assert local["yesterday_life"][0]["title"] == "private-sourdough"
    assert local["desk_inbox"][0]["title"] == "private-teacup"
    assert "private-" not in repr(
        (public, group, await read_life_state(database, now=NOW))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("private_first", [True, False])
async def test_daily_limit_shared_across_life_actions_without_exposing_private_notes(
    make_context, private_first,
):
    context = await make_context("quota")
    database = context.companion.database
    context.companion_configuration["proactive"]["life_daily_action_limit"] = 2
    for minute, private in enumerate((private_first, not private_first)):
        result = await execute_life_action(
            context,
            {
                "action": "journal",
                "action_params": {"content": "owner-only" if private else "public"},
            },
            now=NOW + timedelta(minutes=minute),
            private_plan=private,
        )
        assert result["entry"]["outcome"] == "completed"
    planner, snapshot = await load_life_wake_inputs(context, now=NOW + timedelta(minutes=2))
    assert planner["remaining_life_actions"] == 0
    assert snapshot["private_life_state"]["daily_actions_count"] == 2
    assert "owner-only" not in repr((planner, await list_life_entries(database)))
    await execute_life_action(
        context,
        {"action": "rest", "life_state": {"current_activity": "已经入睡"}},
        now=NOW + timedelta(minutes=2),
    )
    for private in (True, False):
        blocked = await execute_life_action(
            context, {"action": "journal"}, now=NOW + timedelta(minutes=3),
            private_plan=private,
        )
        assert blocked["outcome"] == "daily_limit"
        assert blocked["entry"]["kind"] == "journal"
        assert blocked["entry"]["outcome"] == "daily_limit"
        assert blocked["state"]["current_activity"] == "已经入睡"
        assert blocked["entry"]["activity"] == "已经入睡"
    tomorrow = NOW + timedelta(days=1)
    next_day = await execute_life_action(
        context, {"action": "journal"}, now=tomorrow, private_plan=private_first
    )
    assert next_day["entry"]["outcome"] == "completed"
    planner, snapshot = await load_life_wake_inputs(context, now=tomorrow)
    assert planner["remaining_life_actions"] == 1
    assert snapshot["private_life_state"]["daily_actions_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stay_silent", "publish_qzone"])
async def test_private_executor_no_op_preserves_activity(make_context, action):
    context = await make_context("private-no-op")
    db = context.companion.database
    await save_life_state(
        db, {"current_activity": "看书", "updated_at": NOW.isoformat()}
    )
    result = await execute_life_action(
        context,
        {"action": action, "life_state": {"current_activity": "睡觉"}},
        now=NOW,
        private_plan=True,
    )
    assert result["entry"] is None
    assert result["state"]["current_activity"] == "看书"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["speak", "daily_moment"])
async def test_dispatch_does_not_acknowledge_planned_shares(make_context, action):
    context = await make_context("scheduled-share")
    db = context.companion.database
    summary = "窗边的薄荷今天长出了新的小叶子"
    await save_life_state(
        db,
        {
            "things_to_share": [
                {
                    "source_entry_id": "mint",
                    "summary": summary,
                    "created_at": NOW.isoformat(),
                }
            ],
            "updated_at": NOW.isoformat(),
        },
    )
    target = {"target_type": "group", "target_id": "456", "impulse": summary}
    schedule, _ = make_schedule(
        context,
        {
            "action": action,
            "life_state": {"shared_entry_ids": ["mint"]},
            **(target if action == "speak" else {"reach_out": target}),
        },
    )
    await schedule.run_once(force=True)
    schedule._dispatch.assert_awaited_once()
    assert not (await read_life_state(db, now=NOW))["things_to_share"][0]["shared"]


@pytest.mark.asyncio
async def test_share_feedback_requires_accepted_reply_and_matching_audience(
    make_context,
):
    import asyncio

    from astrbot.core.companion_hooks import _share_reply_accepted

    context = await make_context("share-confirm")
    db, config = context.companion.database, context.companion_configuration
    summary = "窗边的薄荷今天长出了新的小叶子"
    await save_life_state(
        db,
        {
            "things_to_share": [
                {
                    "source_entry_id": key,
                    "summary": summary + key,
                    "target_hint": key,
                    "created_at": NOW.isoformat(),
                }
                for key in ("owner", "小明")
            ],
            "updated_at": NOW.isoformat(),
        },
    )
    done = asyncio.get_running_loop().create_future()
    receipt = {
        "state": "protocol_accepted",
        "message_id": "45",
        "delivery_kind": "parser",
    }
    extras = {"_host_delivery_done": done, "source_deliveries": [receipt]}
    event = SimpleNamespace(get_extra=extras.get)
    pending = asyncio.create_task(_share_reply_accepted(event, summary))
    await asyncio.sleep(0)
    assert not pending.done()
    done.set_result(True)
    assert not await pending
    receipt["delivery_kind"] = "text"
    assert not await _share_reply_accepted(event, summary)
    extras["_host_conversation_reply_accepted"] = True
    assert not await _share_reply_accepted(event, "")
    for failed in (1, 0):
        extras["_host_response_send_receipt"] = SimpleNamespace(failed_sends=failed)
        accepted = await _share_reply_accepted(event, summary)
        assert accepted == (not failed)
        await sync_life_from_chat(
            db,
            config,
            domain=OWNER_DOMAIN,
            now=NOW,
            is_owner_private=True,
            life_update={"shared_entry_ids": ["owner", "小明"]},
            reply_text=summary,
            acknowledge_shares=accepted,
        )
        state = await read_life_state(db, now=NOW)
        shared = {
            row["target_hint"] for row in state["things_to_share"] if row["shared"]
        }
        assert shared == ({"owner"} if accepted else set())


@pytest.mark.asyncio
async def test_chat_shares_keep_their_original_audience(make_context):
    context = await make_context("share-audience")
    db, config = context.companion.database, context.companion_configuration
    await save_life_state(
        db,
        {
            "things_to_share": [
                {
                    "source_entry_id": name,
                    "target_hint": hint,
                    "summary": name,
                    "created_at": NOW.isoformat(),
                }
                for name, hint in (
                    ("cloud", ""),
                    ("pudding", "owner"),
                    ("book", "小明"),
                )
            ],
            "updated_at": NOW.isoformat(),
        },
    )
    private, _ = await load_chat_life_inputs(db, config, now=NOW, owner_private=True)
    public, _ = await load_chat_life_inputs(db, config, now=NOW, owner_private=False)
    assert "最近想分享的小事：[cloud]" in private
    assert "想和主人分享：[pudding]" in private
    assert "分享对象提示（小明）：[book]" in private
    assert "[cloud]" in public and "[pudding]" not in public and "[book]" not in public


@pytest.mark.asyncio
async def test_public_planning_cannot_replay_private_art_or_journals(make_context):
    context = await make_context("share-boundaries")
    db = context.companion.database
    for i, kind in enumerate(("journal", "create_art", "create_art")):
        await append_life_entry(
            db,
            {
                "entry_id": f"protected-{i}",
                "occurred_at": (NOW - timedelta(hours=i * 10)).isoformat(),
                "kind": kind,
                "title": f"secret-title-{i}",
                "thought": f"secret-thought-{i}",
                "target_hint": "owner" if i == 2 else "",
            },
        )
    await save_life_state(db, {
        "things_to_share": [{
            "source_entry_id": "protected-1", "target_hint": "owner",
            "summary": "secret-share", "created_at": NOW.isoformat(),
        }],
        "updated_at": NOW.isoformat(),
    })
    public, local = await load_life_wake_inputs(context, now=NOW)
    assert "secret-" not in repr(public)
    assert "secret-title-0" in repr(local["private_timeline"])
    assert "secret-title-2" in repr(local["private_timeline"])
    assert not await search_life_entries(db, "secret")
    assert len(await search_life_entries(db, "secret", owner_private=True)) == 3


@pytest.mark.asyncio
async def test_owner_media_only_turns_keep_types_without_locations_or_hidden_text(
    make_context,
):
    context = await make_context("private-media")
    schedule, model = make_schedule(context, {"action": "rest"}, {"action": "rest"})
    async with context.companion.database.get_db() as session:

        def add(
            mid,
            kind,
            sender,
            media,
            *,
            body="",
            purpose=None,
            origin=None,
            allowed=True,
        ):
            identity = {"scope": OWNER_SCOPE, "source_id": mid, "revision": "v1"}
            data = {
                "source_kind": kind,
                "sender_id": sender,
                "occurred_at": NOW.timestamp() - 60 + int(mid),
                "assets": [
                    {"kind": media, "reference": "private-url", "name": "private-file"}
                ]
                if media
                else [],
                "text": body,
                "delivery_kind": purpose,
            }
            if origin:
                data["origin_source"] = {"message_id": origin, "revision": "v1"}
            session.add(SourceHead(**identity, allowed=allowed))
            session.add(SourceRevision(**identity, content=json.dumps(data)))

        add("0", "platform_message", "123", "Video", allowed=False)
        add("1", "platform_message", "123", "Record")
        add("2", "protocol_accepted", "42", None, body="my-answer", origin="1")
        add(
            "3",
            "protocol_accepted",
            "42",
            "Image",
            body="private-caption",
            purpose="image",
            origin="1",
        )
        add("4", "protocol_accepted", "42", "Image", purpose="image", origin="0")
        add(
            "5",
            "protocol_accepted",
            "42",
            "Image",
            purpose="generation_error",
            origin="1",
        )
        add("6", "platform_message", "123", "private-unknown")
        add("7", "platform_message", "123", "Image")
        add("8", "protocol_accepted", "42", "Image", purpose="image", origin="7")
        await session.commit()
    await schedule.run_once(force=True)
    public, private = [
        json.loads(call.kwargs["prompt"]) for call in model.await_args_list
    ]
    assert "media_types" not in repr(public)
    turns = private["owner_private_context"]["recent_owner_messages"]
    assert "private-" not in repr(turns)
    assert [(t["sender"], t["text"], t["media_types"]) for t in turns] == [
        ("owner", "", ["Record"]),
        ("self", "my-answer", ["Image"]),
        ("owner", "", ["Image"]),
        ("self", "", ["Image"]),
    ]
    assert not private.get("recent_owner_cues")
    schedule._dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [150, 800])
async def test_private_chat_keeps_late_corrections_after_merging_replies(
    make_context, length
):
    context = await make_context("split-reply")
    question = "first-plan " + "q" * length + " cancel-it"
    parts = ["initial-plan " + "a" * length, "b" * length, "confirmed-cancelled"]
    await store_messages(context, (question, True, False, "123"))
    async with context.companion.database.get_db() as session:
        for index, part in enumerate(parts):
            identity = {
                "scope": OWNER_SCOPE,
                "source_id": f"reply-{index}",
                "revision": "r",
            }
            session.add(SourceHead(**identity))
            session.add(
                SourceRevision(
                    **identity,
                    content=json.dumps(
                        {
                            "source_kind": "protocol_accepted",
                            "sender_id": "42",
                            "origin_source": {"message_id": "0", "revision": "v1"},
                            "text": part,
                            "occurred_at": NOW.timestamp() - 5 + index,
                        }
                    ),
                )
            )
        await session.commit()
    public, snapshot = await load_life_wake_inputs(context, now=NOW)
    owner, reply = snapshot["owner_private_context"]["recent_owner_messages"]
    assert owner["text"].startswith("first-plan") and owner["text"].endswith(
        "cancel-it"
    )
    assert reply["text"].startswith("initial-plan") and reply["text"].endswith(
        parts[-1]
    )
    if length == 150:
        assert reply["text"] == " ".join(parts)
    else:
        assert "省略" in owner["text"] and "省略" in reply["text"]
    assert len(owner["text"]) + len(reply["text"]) <= 6 * 260
    assert snapshot["recent_owner_cues"][-1].endswith("cancel-it")
    assert "cancel" not in repr(public)


@pytest.mark.asyncio
async def test_owner_life_orders_late_replies_and_keeps_only_current_plans(
    make_context,
):
    context = await make_context("corrections")
    await store_messages(
        context,
        ("first-question", True, False, "123"),
        ("next-question", True, False, "123"),
    )
    async with context.companion.database.get_db() as session:
        identity = {"scope": OWNER_SCOPE, "source_id": "reply", "revision": "r"}
        session.add(SourceHead(**identity))
        session.add(
            SourceRevision(
                **identity,
                content=json.dumps(
                    {
                        "source_kind": "protocol_accepted",
                        "sender_id": "42",
                        "origin_source": {"message_id": "0", "revision": "v1"},
                        "text": "answer-to-first",
                        "occurred_at": NOW.timestamp() - 3,
                    }
                ),
            )
        )
        for index, name in enumerate(("old", "current")):
            for kind in ("behavior", "commitment"):
                _write(
                    session,
                    (OWNER_DOMAIN, "memory", name + kind),
                    None,
                    {
                        "_legacy_import": {"source": "test"},
                        "memory_type": kind,
                        "content": name + kind,
                        **(
                            {"_behavior_key": "tea"}
                            if kind == "behavior"
                            else {"_continuity_key": "tea", "continuity_status": "open"}
                        ),
                    },
                    NOW.timestamp() - 30 + index,
                )
        await session.commit()
    args = context, NOW.date().isoformat(), "", NOW, {}
    local, _ = await _owner_private_context(*args)
    turns = local["recent_owner_messages"]
    assert [turn["text"] for turn in turns] == [
        "first-question",
        "next-question",
        "answer-to-first",
    ]
    assert turns[-1]["reply_to"] == "first-question"
    assert turns[-1]["time"] == (NOW - timedelta(seconds=3)).isoformat()
    assert [item["content"] for item in local["recent_memories"]] == ["currentbehavior"]
    assert [item["content"] for item in local["open_followups"]] == [
        "currentcommitment"
    ]
    rem, _ = await _owner_private_context(*args, rem_domain=OWNER_DOMAIN)
    assert {item["summary"] for item in rem["rem_records"]} == {
        "currentbehavior",
        "currentcommitment",
    }


@pytest.mark.asyncio
async def test_stale_feedback_cannot_splice_scenes_or_relabel_private_fields(
    make_context,
):
    context = await make_context("scene")
    db, config = context.companion.database, context.companion_configuration
    owner = {"domain": OWNER_DOMAIN, "is_owner_private": True}
    initial = await sync_life_from_chat(
        db,
        config,
        now=NOW,
        **owner,
        life_update={"current_activity": "reading", "location": "home"},
    )
    moved = await sync_life_from_chat(
        db,
        config,
        now=NOW + timedelta(seconds=1),
        **owner,
        life_update={"current_activity": "cycling", "mood": "private-mood"},
    )
    state = await sync_life_from_chat(
        db,
        config,
        now=NOW + timedelta(seconds=2),
        **owner,
        planned_state=initial,
        life_update={
            "location": "library",
            "scene_note": "old-book",
            "outfit": "old-coat",
        },
    )
    for key in (
        "current_activity",
        "location",
        "activity_started_at",
        "scene_note",
        "outfit",
    ):
        assert state[key] == moved[key]
    await sync_life_from_chat(
        db,
        config,
        now=NOW + timedelta(seconds=3),
        domain=OWNER_DOMAIN,
        is_owner_private=False,
        life_update={"location": "guest-room"},
    )
    guest = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=False
    )
    assert "private-mood" not in repr(guest)
    assert "cycling" not in repr(guest)
    _, private = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True
    )
    assert private["current_activity"] == "cycling"
    assert private["mood"] == "private-mood"


@pytest.mark.parametrize(
    ("activity", "sleeping"),
    [
        ("准备睡觉", False),
        ("还没有睡着，在看书", False),
        ("打算午睡", False),
        ("整理睡衣", False),
        ("刚才没睡着，现在已经入睡", True),
        ("正在午睡", True),
    ],
)
def test_pending_sleep_is_not_a_sleep_record(activity, sleeping):
    from astrbot.core.companion.life import _is_sleeping_text

    assert _is_sleeping_text(activity) is sleeping


@pytest.mark.asyncio
async def test_group_judge_does_not_invent_sleep_or_wakefulness(make_context):
    from astrbot.core.companion.participation import _is_cat_resting_for_group_poke

    context = await make_context("no-inferred-sleep")
    db, config = context.companion.database, context.companion_configuration
    status = await build_group_judge_status(db, config, domain=GROUP_DOMAIN, now=NOW)
    assert "醒着" not in status and "当前活动未确认" in status
    await sync_life_from_chat(
        db,
        config,
        domain=GROUP_DOMAIN,
        now=NOW,
        life_update={"current_activity": "正在整理睡衣", "mood": "困惑"},
    )
    status = await build_group_judge_status(
        db,
        config,
        domain=GROUP_DOMAIN,
        now=NOW,
        recent_cat_reply_seconds=10,
    )
    assert "正在整理睡衣" in status and "困惑" in status
    assert "困意" not in status and "醒着" not in status
    event = SimpleNamespace(
        get_extra=lambda key: "cat" if key == "_trace_persona_id" else None
    )
    assert not await _is_cat_resting_for_group_poke(
        context, context.sources, event, GROUP_DOMAIN.replace('"cat",', ""), "42", NOW
    )


@pytest.mark.asyncio
async def test_group_poke_and_judge_use_same_scene_and_only_recent_chat_counts(
    make_context,
):
    from astrbot.core.companion.participation import _is_cat_resting_for_group_poke

    context = await make_context("poke")
    db, config = context.companion.database, context.companion_configuration
    scope = '["onebot","bot","42","GroupMessage","456"]'
    event = SimpleNamespace(
        get_extra=lambda key: "cat" if key == "_trace_persona_id" else None
    )
    await sync_life_from_chat(
        db,
        config,
        domain=GROUP_DOMAIN,
        now=NOW,
        life_update={"current_activity": "正在午睡"},
    )
    status = await build_group_judge_status(db, config, domain=GROUP_DOMAIN, now=NOW)
    assert "正在睡觉/休息中" in status
    args = context, context.sources, event, scope, "42", NOW
    assert await _is_cat_resting_for_group_poke(*args)
    reply = {
        "sender_id": "42",
        "state": "available",
        "source_kind": "protocol_accepted",
        "occurred_at": NOW.timestamp() - 15,
        "delivery_kind": "parser_notice",
    }
    history = {("reply", "r"): reply}
    assert await _is_cat_resting_for_group_poke(*args, history)
    reply["delivery_kind"] = "text"
    assert not await _is_cat_resting_for_group_poke(*args, history)
    reply["occurred_at"] = NOW.timestamp() - 301
    assert await _is_cat_resting_for_group_poke(*args, history)


@pytest.mark.asyncio
async def test_disabled_recall_blocks_rem_and_obsolete_open_task_hints(make_context):

    context = await make_context("no-private-recall")
    context.companion_configuration["memory"] = {
        "scope_control": {"private_recall_enabled": False},
    }
    async with context.companion.database.get_db() as session:
        _write(session, (OWNER_DOMAIN, "memory", "old"), None, {
            "_legacy_import": {"source": "test"}, "memory_type": "commitment",
            "_continuity_key": "plans", "sensitivity": "ordinary",
            "continuity_status": "open", "content": "old-plan",
        }, NOW.timestamp() - 30)
        await session.commit()
    rem, _ = await _owner_private_context(
        context, NOW.date().isoformat(), "", NOW, {}, rem_domain=OWNER_DOMAIN,
    )
    assert not rem.get("rem_records")
    public, _ = await load_life_wake_inputs(context, now=NOW)
    assert not public.get("active_followups")
    context.companion_configuration["memory"] = {}
    async with context.companion.database.get_db() as session:
        _write(session, (OWNER_DOMAIN, "memory", "new"), None, {
            "_legacy_import": {"source": "test"}, "memory_type": "commitment",
            "_continuity_key": "plans", "sensitivity": "ordinary",
            "continuity_status": "resolved", "content": "resolved-plan",
        }, NOW.timestamp() - 10)
        await session.commit()
    public, private = await load_life_wake_inputs(context, now=NOW)
    assert not public.get("active_followups")
    assert not private["owner_private_context"].get("open_followups")


@pytest.mark.asyncio
async def test_planner_keeps_valid_action_after_metadata_and_bad_delay(make_context):
    context = await make_context("noisy-planner")
    context.companion_soul.store.get_mood_state.return_value = None
    schedule, model = make_schedule(context)
    model.side_effect = None
    model.return_value = (
        'metadata {"confidence":0.9}\n'
        '{"action":"live_activity","action_params":{"activity":"tea"},'
        '"next_think_delay":"++45"}'
    )
    assert await schedule.run_once(force=True) == "live_activity"
    assert (await read_life_state(context.companion.database))["current_activity"] == "tea"
    assert (await schedule._state())["next_think_at"] == (
        NOW.timestamp() + schedule._config()["default_interval_seconds"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["denied", "missing", "exception", "claimed"])
async def test_failed_proactive_wake_reconciles_charge_and_intent(make_context, failure):
    context = await make_context("failed-wake")
    schedule = HostProactiveSchedule(context, clock=NOW.timestamp)
    schedule._authorize_wake = AsyncMock(return_value=failure != "denied")
    platform = SimpleNamespace(meta=lambda: SimpleNamespace(id="bot"))
    event = SimpleNamespace(message_obj=SimpleNamespace(message_id="mid"), get_extra=lambda _: None)
    context.companion_configured_actions.prepare = AsyncMock(return_value=event)
    context.companion.schedule_intents = AsyncMock(side_effect=[
        [{"state": "committed", "intent_id": "intent_x", "revision": 1}],
        ValueError("stale") if failure == "claimed" else
        [{"state": "committed", "intent_id": "intent_x", "revision": 2}],
    ])
    context.companion_scheduler = SimpleNamespace(
        arm=AsyncMock(return_value=None, side_effect=(
            RuntimeError("no scheduler") if failure in {"exception", "claimed"} else None
        ))
    )
    previous = {"daily_count": 0, "day": NOW.date().isoformat()}
    state = dict(previous)
    result = schedule._dispatch(platform, "42", "friend", "123", {}, state)
    if failure in {"exception", "claimed"}:
        with pytest.raises(RuntimeError, match="no scheduler"):
            await result
    else:
        assert await result == ("target_unavailable" if failure == "denied" else "wake_unavailable")
    calls = context.companion.schedule_intents.await_args_list
    assert len(calls) == 2
    original, cancel = [call.args[2][0] for call in calls]
    assert cancel["operation"] == "cancel" and cancel["key"] == original["key"]
    assert cancel["intent_id"] == "intent_x" and cancel["expected_revision"] == 1
    if failure == "claimed":
        assert state["daily_count"] == 1
    else:
        assert state == previous
    if failure != "denied":
        assert await schedule._state() == state


@pytest.mark.asyncio
async def test_service_reaction_cannot_restart_superseded_activity(make_context, monkeypatch):
    context = await make_context("service-scene")
    context.companion_soul = None
    db = context.companion.database
    await execute_life_action(
        context, {"action": "daily_moment", "life_state": {"current_activity": "old task"}},
        now=NOW - timedelta(hours=2),
    )
    await sync_life_from_chat(
        db, context.companion_configuration, domain=OWNER_DOMAIN, is_owner_private=True,
        now=NOW - timedelta(hours=1), life_update={"current_activity": "private task finished"},
    )
    _, snapshot = await load_life_wake_inputs(context, now=NOW)
    monkeypatch.setattr(
        "astrbot.core.companion.life._run_digital",
        AsyncMock(return_value=("completed", [{"title": "art"}], [], "", [])),
    )
    react = AsyncMock(return_value=json.dumps({
        "thought": "nice colors", "life_state": {"current_activity": "old task again"},
    }))
    result = await execute_life_action(
        context, {"action": "explore_web", "life_state": {"current_activity": "reading"}},
        now=NOW, planned_state=snapshot, react=react,
    )
    react.assert_awaited_once()
    assert "old task" not in react.await_args.args[0]
    assert "private task" not in react.await_args.args[0]
    assert result["state"]["current_activity"] == "reading"
    assert result["entry"]["thought"] == "nice colors"


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [False, True])
async def test_scene_reply_survives_busy_chat_only_while_source_is_valid(make_context, moved):
    context = await make_context("earlier-reply")
    db = context.companion.database
    await sync_life_from_chat(
        db, context.companion_configuration, domain=OWNER_DOMAIN, is_owner_private=True,
        now=NOW - timedelta(minutes=100),
        life_update={"location": "sofa" if moved else "", "current_activity": "private snapshot"},
    )
    async with db.get_db() as session:
        for i in range(72):
            key = {"scope": OWNER_SCOPE, "source_id": str(i), "revision": "v1"}
            msg = {
                "source_kind": "platform_message", "sender_id": "123",
                "occurred_at": NOW.timestamp() - 6100 + i * 80, "text": "later chat",
            }
            if i == 1:
                msg.update(
                    source_kind="protocol_accepted", sender_id="42", text="dishes done",
                    occurred_at=NOW.timestamp() - 6001,
                    origin_source={"message_id": "0", "revision": "v1"},
                )
            session.add(SourceHead(**key))
            session.add(SourceRevision(**key, content=json.dumps(msg)))
        await session.commit()
    public, snapshot = await load_life_wake_inputs(context, now=NOW)
    assert "dishes done" not in repr(public)
    private = snapshot["owner_private_context"]
    assert private["earlier_self_replies"][0]["text"] == "dishes done"
    assert "dishes done" not in repr(private["recent_owner_messages"])
    async with db.get_db() as session:
        origin = await session.get(SourceHead, (OWNER_SCOPE, "0"))
        origin.allowed = False
        await session.commit()
    _, snapshot = await load_life_wake_inputs(context, now=NOW)
    assert "dishes done" not in repr(snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", [False, True])
async def test_owner_chat_alone_retires_public_scene_and_reviews_outreach(make_context, approve):
    context = await make_context("owner-finished")
    db, config = context.companion.database, context.companion_configuration
    await execute_life_action(
        context,
        {"action": "daily_moment", "life_state": {
            "current_activity": "preparing sauce", "location": "kitchen",
        }},
        now=NOW - timedelta(hours=2),
    )
    await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True,
        now=NOW - timedelta(minutes=100),
        life_update={"current_activity": "private dishes done", "location": "private sofa"},
    )
    prompt, view = await load_chat_life_inputs(db, config, domain=GROUP_DOMAIN, now=NOW)
    assert not view["current_activity"] and not view["location"]
    assert "private dishes" not in prompt
    overview = await read_life_overview(db, now=NOW, domain=GROUP_DOMAIN)
    assert not overview["state"]["current_activity"]
    assert not overview["state"]["location"]
    proposal = {
        "action": "speak", "target_type": "group", "target_id": "456",
        "impulse": "share a drawing" if approve else "still preparing sauce",
    }
    schedule, model = make_schedule(
        context, proposal,
        {"action": "accept_public_plan" if approve else "rest", "impulse": "private secret"},
    )
    result = await schedule.run_once(force=True)
    public, review = [json.loads(call.kwargs["prompt"]) for call in model.await_args_list]
    assert "private dishes" not in repr(public)
    assert review["pending_public_plan"] == proposal
    assert review["life_state"]["current_activity"] == "private dishes done"
    if approve:
        assert result == "dispatched"
        schedule._dispatch.assert_awaited_once()
        assert "private secret" not in repr(schedule._dispatch.await_args)
    else:
        schedule._dispatch.assert_not_awaited()
        assert result == "rest"


@pytest.mark.asyncio
async def test_daytime_public_scene_hides_superseded_task_until_a_fresh_update(
    make_context,
):
    now = NOW.replace(hour=14)
    context = await make_context("daytime-superseded", now=now)
    db, config = context.companion.database, context.companion_configuration
    for minutes, private, task in (
        (120, False, "preparing lunch"),
        (45, True, "private nap"),
    ):
        await execute_life_action(
            context,
            {
                "action": "daily_moment",
                "life_state": {"current_activity": task, "location": task + " room"},
            },
            now=now - timedelta(minutes=minutes),
            private_plan=private,
        )
    prompt, view = await load_chat_life_inputs(db, config, domain=GROUP_DOMAIN, now=now)
    assert not view["current_activity"] and not view["location"]
    assert "private nap" not in prompt
    assert "private nap" not in repr(view)
    await execute_life_action(
        context,
        {"action": "daily_moment", "life_state": {"current_activity": "drawing"}},
        now=now + timedelta(minutes=5),
    )
    _, view = await load_chat_life_inputs(
        db, config, domain=GROUP_DOMAIN, now=now + timedelta(minutes=6)
    )
    assert view["current_activity"] == "drawing"
    assert not view["location"]


@pytest.mark.asyncio
async def test_quiet_rest_replaces_stale_public_activity_without_private_details(
    make_context,
):
    now = NOW.replace(hour=2)
    context = await make_context("quiet-view", now=now)
    db, config = context.companion.database, context.companion_configuration
    await execute_life_action(
        context,
        {
            "action": "daily_moment",
            "life_state": {"current_activity": "old task", "location": "old room"},
        },
        now=now - timedelta(hours=5),
    )
    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "熟睡 private detail",
                "location": "secret room",
            },
        },
        now=now - timedelta(hours=1),
        private_plan=True,
    )
    prompt, view = await load_chat_life_inputs(db, config, domain=GROUP_DOMAIN, now=now)
    judge = await build_group_judge_status(db, config, domain=GROUP_DOMAIN, now=now)
    public, snapshot = await load_life_wake_inputs(context, now=now)
    assert "正在睡觉/休息中" in judge
    assert (
        view["current_activity"]
        == public["life_state"]["current_activity"]
        == "正在休息"
    )
    assert "此刻：正在休息" in prompt
    assert "private detail" in snapshot["private_life_state"]["current_activity"]
    _, next_night = await load_chat_life_inputs(
        db, config, domain=GROUP_DOMAIN, now=now + timedelta(hours=21)
    )
    assert next_night["current_activity"] != "正在休息"
    for detail in ("private detail", "secret room"):
        assert detail not in repr((prompt, view, judge, public))
    await sync_life_from_chat(
        db, config, domain=GROUP_DOMAIN, now=now, reply_text="hello", planned_state=view
    )
    _, awake = await load_chat_life_inputs(db, config, domain=GROUP_DOMAIN, now=now)
    assert awake["current_activity"] == "正在聊天"
    _, owner = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=now
    )
    public, snapshot = await load_life_wake_inputs(context, now=now)
    assert owner["current_activity"] == "正在聊天"
    assert owner["location"] == "secret room"
    assert owner["activity_timing"]["base_activity"] == "熟睡 private detail"
    assert snapshot["private_life_state"]["current_activity"] == "正在聊天"
    assert snapshot["private_life_state"]["location"] == "secret room"
    assert not public["life_state"].get("current_activity")
    assert "private detail" not in repr(public)
    _, owner_after_decay = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=now + timedelta(minutes=25)
    )
    assert owner_after_decay["current_activity"] == "熟睡 private detail"
    assert owner_after_decay["location"] == "secret room"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True, False])
async def test_public_plan_defers_when_reply_finishes_during_generation(make_context, owner):
    context = await make_context("late-chat")
    schedule, model = make_schedule(context)

    async def plan(**kwargs):
        await record_chat(context, NOW, owner=owner)
        return json.dumps({
            "action": "speak", "target_type": "group", "target_id": "456",
            "impulse": "obsolete proposal",
        })

    model.side_effect = plan
    assert await schedule.run_once(force=True) == "active_chat_deferred"
    schedule._dispatch.assert_not_awaited()
    assert not await list_life_entries(context.companion.database)


@pytest.mark.asyncio
@pytest.mark.parametrize("echo", ["", "猫猫正在熟睡"])
async def test_real_reply_overrides_stale_sleep_feedback(make_context, echo):
    context = await make_context("wake-feedback")
    db, config = context.companion.database, context.companion_configuration
    await execute_life_action(
        context,
        {"action": "rest", "life_state": {"current_activity": "猫猫正在熟睡"}},
        now=NOW,
        private_plan=True,
    )
    _, prior = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=NOW
    )
    result = await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=NOW + timedelta(minutes=5),
        reply_text="hello",
        life_update={"current_activity": echo},
        planned_state=prior,
    )
    assert result["current_activity"] == "正在和主人聊天"


@pytest.mark.asyncio
async def test_sleep_continues_across_midnight_until_a_real_wake(make_context):
    start = NOW.replace(hour=23, minute=25)
    context = await make_context("sleep-continuity", now=start)
    db = context.companion.database
    later = start + timedelta(minutes=91)
    for when, activity in (
        (start, "关灯入睡"),
        (later, "裹着被子熟睡"),
        (later + timedelta(minutes=5), ""),
    ):
        _, snapshot = await load_life_wake_inputs(context, now=when)
        result = await execute_life_action(
            context,
            {"action": "rest", "action_params": {"activity": activity}},
            now=when,
            private_plan=True,
            planned_state=snapshot,
        )
        assert (result["entry"] is not None) == (when == start)
    card = await read_owner_activity_card(
        db, now=later + timedelta(minutes=6), timestamps=True
    )
    assert card["current_activity"] == "裹着被子熟睡"
    assert card["activity_started_ts"] == start.timestamp()
    await sync_life_from_chat(
        db,
        context.companion_configuration,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        reply_text="awake",
        now=later + timedelta(minutes=7),
    )
    again = later + timedelta(minutes=15)
    _, snapshot = await load_life_wake_inputs(context, now=again)
    result = await execute_life_action(
        context,
        {"action": "rest", "action_params": {"activity": "再次入睡"}},
        now=again,
        private_plan=True,
        planned_state=snapshot,
    )
    assert result["entry"]
    assert (await read_owner_activity_card(db, now=again, timestamps=True))[
        "activity_started_ts"
    ] == again.timestamp()


@pytest.mark.asyncio
async def test_new_owner_turn_cancels_outdated_local_plan(make_context):
    context = await make_context("late-local-plan")
    database = context.companion.database
    await record_chat(context, NOW - timedelta(minutes=12))
    _, planned = await load_life_wake_inputs(context, now=NOW)
    await sync_life_from_chat(
        database,
        context.companion_configuration,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=NOW + timedelta(seconds=3),
        life_update={"current_activity": "new-conversation"},
    )
    context.companion_soul.apply_vitality_event = AsyncMock()
    result = await execute_life_action(
        context,
        {"action": "rest", "thought": "obsolete-plan"},
        planned_state=planned,
        now=NOW,
        private_plan=True,
    )
    assert result["entry"] is None
    assert result["state"]["current_activity"] == "new-conversation"
    assert not (await read_life_overview(database, now=NOW, include_owner_scene=True))[
        "entries"
    ]
    context.companion_soul.apply_vitality_event.assert_not_called()


@pytest.mark.asyncio
async def test_private_planner_respects_window_recall_settings(make_context):
    context = await make_context("recall-disabled")
    context.companion_configuration["memory"] = {
        "scope_control": {"private_recall_enabled": False},
    }
    await store_messages(context, ("disabled-text", True, False, "123"))
    planner, snapshot = await load_life_wake_inputs(context, now=NOW)
    assert "disabled-text" not in repr((planner, snapshot))


@pytest.mark.asyncio
async def test_group_planner_requires_selected_persona_and_current_recall_policy(
    make_context,
):
    context = await make_context("group-recall")
    database = context.companion.database
    async with database.get_db() as session:
        for index in range(42):
            domain = (
                GROUP_DOMAIN if index == 0 else GROUP_DOMAIN.replace('"cat"', '"old"')
            )
            _write(
                session,
                (domain, "reflection", str(index)),
                None,
                {"_legacy_import": {"source": "test"}, "text": f"story-{index}"},
                NOW.timestamp() - 60 + index,
            )
        await session.commit()
    public, _ = await load_life_wake_inputs(context, now=NOW)
    assert [r["text"] for r in public["recent_group_reflections"]] == ["story-0"]
    context.companion_configuration["memory"] = {
        "scope_control": {"group_recall_enabled": False}
    }
    public, _ = await load_life_wake_inputs(context, now=NOW)
    assert not public.get("recent_group_reflections")
    context.companion_configuration.pop("memory")
    await database.insert_preference_or_update(
        "global",
        "global",
        "companion_memory_access",
        {
            "val": {
                "policies": [
                    {
                        "window_scope": "group",
                        "window_id": "456",
                        "recall_enabled": False,
                    }
                ]
            }
        },
    )
    public, _ = await load_life_wake_inputs(context, now=NOW)
    assert not public.get("recent_group_reflections")


@pytest.mark.asyncio
async def test_private_life_remembers_its_own_outreach_and_batched_replies(
    make_context,
):
    context = await make_context("self-outreach")
    await store_messages(
        context, ("first", True, False, "123"), ("second", True, False, "123")
    )
    async with context.companion.database.get_db() as session:

        def add(mid, age, **fields):
            identity = {"scope": OWNER_SCOPE, "source_id": mid, "revision": "r"}
            payload = {"sender_id": "42", "source_kind": "protocol_accepted", **fields}
            if age is not None:
                payload["occurred_at"] = NOW.timestamp() - age
            session.add(SourceHead(**identity))
            session.add(SourceRevision(**identity, content=json.dumps(payload)))

        # Evidence cited by an ordinary reply may predate the 24-hour window.
        add(
            "older",
            90000,
            source_kind="platform_message",
            sender_id="123",
            text="old topic",
        )
        add(
            "cited",
            56,
            text="recalling the old topic",
            origin_source={"message_id": "0", "revision": "v1"},
            origin_sources=[{"message_id": "older", "revision": "r"}],
        )
        add(
            "combined",
            54,
            text="combined answer",
            origin_sources=[{"message_id": i, "revision": "v1"} for i in ("0", "1")],
        )
        for mid, target in (("wake", "123"), ("other", "999")):
            add(
                mid,
                31,
                source_kind="configured_intention",
                planned_target_id=target,
                configuration={"namespace": "proactive.thinking"},
                text="do not copy this trigger",
            )
        dependency = {
            "scope": OWNER_SCOPE,
            "namespace": "retained_soul_state",
            "source_id": "state",
            "revision": "v1",
        }
        session.add(ExternalSourceHead(**dependency))
        refs = [{"message_id": "wake", "revision": "r"}]
        add("old", None, origin_sources=refs, text="dinner?")
        add(
            "new",
            28,
            origin_sources=refs,
            text="how are you?",
            external_dependencies=[
                {k: v for k, v in dependency.items() if k != "scope"}
            ],
        )
        add(
            "wrong",
            25,
            origin_sources=[{"message_id": "other", "revision": "r"}],
            text="wrong target",
        )
        add("future", -5, origin_sources=refs, text="later")
        await session.commit()
    public, snapshot = await load_life_wake_inputs(context, now=NOW)
    local = snapshot["owner_private_context"]
    assert [turn["text"] for turn in local["recent_owner_messages"]] == [
        "first",
        "second",
        "recalling the old topic",
        "combined answer",
        "dinner? how are you?",
    ]
    assert local["recent_owner_messages"][-1]["sender"] == "self"
    assert local["recent_owner_messages"][-1]["proactive"] is True
    assert local["recent_owner_messages"][-1]["time_is_lower_bound"] is True
    assert local["last_owner_message_at"] == (NOW - timedelta(seconds=59)).isoformat()
    assert "how are you" not in repr(public)
    assert "dinner?" not in repr(snapshot["recent_owner_cues"])
    async with context.companion.database.get_db() as session:
        (
            await session.get(
                ExternalSourceHead, (OWNER_SCOPE, "retained_soul_state", "state")
            )
        ).allowed = False
        (await session.get(SourceHead, (OWNER_SCOPE, "0"))).allowed = False
        await session.commit()
    _, after = await load_life_wake_inputs(context, now=NOW)
    assert [
        x["text"] for x in after["owner_private_context"]["recent_owner_messages"]
    ] == ["second", "dinner?"]
    async with context.companion.database.get_db() as session:
        (await session.get(SourceHead, (OWNER_SCOPE, "wake"))).conflicted = True
        await session.commit()
    _, after = await load_life_wake_inputs(context, now=NOW)
    assert "dinner?" not in repr(after)


@pytest.mark.asyncio
async def test_quiet_planning_uses_recent_owner_input_before_chat_completion(
    make_context,
):
    now = NOW.replace(hour=2)
    context = await make_context("quiet-active-inbox", now=now)
    await record_chat(context, now - timedelta(hours=4))
    await store_messages(context, ("new question", True, False, "123"))
    schedule, model = make_schedule(context, {"action": "live_activity"})
    assert await schedule.run_once(force=True) == "live_activity"
    view = json.loads(model.call_args.kwargs["prompt"])
    assert "live_activity" in view["available_life_actions"]
    assert not view["candidates"]
    assert (await schedule._state())[
        "next_think_at"
    ] == now.timestamp() + schedule._config()["default_interval_seconds"]
    schedule._dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["later", "same_second", "withdrawn"])
async def test_owner_inbox_change_discards_private_thought_before_chat_completes(
    make_context, change
):
    now = NOW.replace(hour=2)
    context = await make_context("late-owner", now=now)
    await store_messages(context, ("old plan", True, False, "123"))
    schedule, model = make_schedule(context)

    async def plan(**kwargs):
        assert "old plan" in kwargs["prompt"]
        assert "_inbox" not in kwargs["prompt"]
        async with context.companion.database.get_db() as session:
            if change == "withdrawn":
                (await session.get(SourceHead, (OWNER_SCOPE, "0"))).allowed = False
            else:
                identity = {"scope": OWNER_SCOPE, "source_id": "new", "revision": "v1"}
                session.add(SourceHead(**identity))
                session.add(
                    SourceRevision(
                        **identity,
                        content=json.dumps(
                            {
                                "source_kind": "platform_message",
                                "sender_id": "123",
                                "occurred_at": now.timestamp()
                                - (60 if change == "same_second" else 0),
                                "text": "cancel that plan",
                            }
                        ),
                    )
                )
            await session.commit()
        return json.dumps({"action": "rest", "thought": "obsolete plan"})

    model.side_effect = plan
    assert await schedule.run_once(force=True) == "active_chat_deferred"
    overview = await read_life_overview(
        context.companion.database, now=now, include_owner_scene=True
    )
    assert not overview["entries"]
    schedule._dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["speak", "daily_moment"])
@pytest.mark.parametrize("sender", ["123", "999"])
async def test_private_outreach_rechecks_inbox_before_dispatch(
    make_context, action, sender
):
    context = await make_context("late-inbox")
    context.companion_configuration["identity"] = {"owner_ids": ["123"]}
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="bot"),
        bot=SimpleNamespace(call_action=AsyncMock(return_value=[{"user_id": 123}])),
    )
    context.companion_configuration["proactive"]["allow_groups"] = False
    context.companion_configured_actions.resolve_account.return_value = (platform, "42")
    target = {"target_type": "friend", "target_id": "123", "impulse": "ask again"}
    schedule, model = make_schedule(context)
    del schedule._candidates
    schedule._allow_target = AsyncMock(return_value=True)

    async def plan(**kwargs):
        assert json.loads(kwargs["prompt"])["candidates"][0]["last_received_at"] is None
        async with context.companion.database.get_db() as session:
            identity = {
                "scope": OWNER_SCOPE.replace("onebot", "aiocqhttp"),
                "source_id": "later",
                "revision": "v1",
            }
            session.add(SourceHead(**identity))
            session.add(
                SourceRevision(
                    **identity,
                    content=json.dumps(
                        {
                            "source_kind": "platform_message",
                            "sender_id": sender,
                            "occurred_at": NOW.timestamp(),
                            "text": "I already replied",
                        }
                    ),
                )
            )
            await session.commit()
        proposal = target if action == "speak" else {"reach_out": target}
        return json.dumps({"action": action, "thought": "before the reply", **proposal})

    model.side_effect = plan
    result = await schedule.run_once(force=True)
    state = await schedule._state()
    if sender == "123":
        schedule._dispatch.assert_not_awaited()
        assert state["daily_count"] == 0
        if action == "speak":
            assert result == "active_chat_deferred"
            assert "before the reply" not in repr(state.get("history"))
        else:
            assert state["history"][-1]["reachout_outcome"] == "active_chat_deferred"
    else:
        schedule._dispatch.assert_awaited_once()
        assert await schedule._active_chat_defer_until(NOW, schedule._config()) is None


@pytest.mark.asyncio
async def test_reachout_uses_the_recipient_clock_instead_of_an_earlier_wake(
    make_context,
):
    now = datetime.fromisoformat("2030-01-15T18:40:28+08:00")
    context = await make_context("recipient-clock", now=now)
    context.get_config = lambda *_: {"timezone": "Asia/Shanghai"}
    context.companion_configuration["identity"] = {"owner_ids": ["123"]}
    context.companion_configuration["proactive"]["allow_groups"] = False
    await record_chat(context, now.replace(hour=10, minute=59, second=33), owner=False)
    await record_chat(context, now.replace(hour=15, minute=25, second=0))
    domain = OWNER_DOMAIN.replace("onebot", "aiocqhttp")
    context.companion.journal.find_owner_diary_domains.return_value = [domain]
    async with context.companion.database.get_db() as session:
        for idx, (target, sender, age, allowed, conflicted) in enumerate(
            [
                ("123", "123", 600, True, False),
                ("123", "123", 10, False, False),
                ("123", "123", 9, True, True),
                ("123", "42", 8, True, False),
                ("123", "999", 7, True, False),
                ("123", "123", -300, True, False),
                ("456", "456", 120, True, False),
            ]
        ):
            identity = {
                "scope": OWNER_SCOPE.replace("onebot", "aiocqhttp").replace(
                    "123", target
                ),
                "source_id": str(idx),
                "revision": "v1",
            }
            session.add(SourceHead(**identity, allowed=allowed, conflicted=conflicted))
            session.add(
                SourceRevision(
                    **identity,
                    content=json.dumps(
                        {
                            "source_kind": "platform_message",
                            "sender_id": sender,
                            "occurred_at": now.timestamp() - age,
                            "text": "/private-command",
                        }
                    ),
                )
            )
        await session.commit()
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="bot"),
        bot=SimpleNamespace(
            call_action=AsyncMock(
                return_value=[{"user_id": 123}, {"user_id": 456}, {"user_id": 789}]
            )
        ),
    )
    context.companion_configured_actions.resolve_account.return_value = (platform, "42")
    schedule, model = make_schedule(
        context,
        {
            "action": "speak",
            "target_type": "friend",
            "target_id": "123",
            "impulse": "Ask about dinner.",
        },
    )
    del schedule._candidates
    schedule._allow_target = AsyncMock(return_value=True)
    assert await schedule.run_once(force=True) == "dispatched"
    model.assert_awaited_once()
    schedule._dispatch.assert_awaited_once()
    public = json.loads(model.call_args.kwargs["prompt"])
    people = {row["target_id"]: row for row in public["candidates"]}
    assert people["123"]["is_owner"]
    assert people["123"]["last_received_at"] == "2030-01-15T18:30:28+08:00"
    assert people["123"]["last_received_ago"] == "10分钟前"
    assert "_inbox" not in repr(public)
    assert people["456"]["last_received_ago"] == "2分钟前"
    assert people["789"]["last_received_at"] is None
    assert "last_received_ago" not in people["789"]
    assert "recent_chat_ago" not in public
    assert "7小时40分钟前" not in repr(public)
    assert "/private-command" not in repr(public)
    assert "last_owner_chat_at" not in repr(public)
    assert "last_received_ago" in model.call_args.kwargs["system_prompt"]
    _, snapshot = await load_life_wake_inputs(context, now=now)
    private = snapshot["owner_private_context"]
    assert private["last_owner_message_at"] == "2030-01-15T18:30:28+08:00"
    assert private["recent_owner_chat_ago"] == "0小时10分钟前"
    assert (
        owner_chat_age_s(snapshot["last_owner_chat_at"], now) == 3 * 3600 + 15 * 60 + 28
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["same_second", "withdrawn", "persona", "disabled", "other", "parser"]
)
async def test_autonomous_dm_rechecks_only_real_destination_sends(make_context, change):
    context = await make_context("late-outbox")
    context.companion_configuration["memory"] = {
        "visibility": {"allow_self_timeline_everywhere": True}
    }
    context.companion_configuration["proactive"]["allow_groups"] = False
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="bot"),
        bot=SimpleNamespace(call_action=AsyncMock(return_value=[{"user_id": 123}])),
    )
    context.companion_configured_actions.resolve_account.return_value = (platform, "42")
    schedule, model = make_schedule(context)
    del schedule._candidates
    schedule._allow_target = AsyncMock(return_value=True)
    database = context.companion.database
    scope = OWNER_SCOPE.replace("onebot", "aiocqhttp")

    async def record(key, *, window=scope, persona="cat", delivery="cross_session"):
        identity = {"scope": window, "source_id": key, "revision": "v1"}
        body = {
            "source_kind": "protocol_accepted",
            "sender_id": "42",
            "occurred_at": NOW.timestamp(),
            "persona_id": persona,
            "text": "private-outgoing-body",
            "delivery_kind": delivery,
        }
        async with database.get_db() as session:
            session.add(SourceHead(**identity))
            session.add(SourceRevision(**identity, content=json.dumps(body)))
            await session.commit()

    await record("first")

    async def plan(**kwargs):
        public = json.loads(kwargs["prompt"])
        row = public["candidates"][0]
        assert row["last_initiated_at"] == NOW.isoformat()
        assert row["last_received_at"] is None and "last_reply_at" not in row
        assert "_outbox" not in repr(public) and "private-outgoing-body" not in repr(
            public
        )
        if change == "withdrawn":
            async with database.get_db() as session:
                (await session.get(SourceHead, (scope, "first"))).allowed = False
                await session.commit()
        elif change == "persona":
            context.persona_id = "different"
        elif change == "disabled":
            context.companion_configuration["memory"]["scope_control"] = {
                "private_recall_enabled": False
            }
        elif change == "other":
            await record("elsewhere", window=scope.replace("123", "777"))
            await record("different", persona="dog")
        else:
            await record(
                "second", delivery="parser" if change == "parser" else "cross_session"
            )
        return json.dumps(
            {
                "action": "speak",
                "target_type": "friend",
                "target_id": "123",
                "impulse": "hello",
            }
        )

    model.side_effect = plan
    result = await schedule.run_once(force=True)
    model.assert_awaited_once()
    if change in ("other", "parser"):
        assert result == "dispatched"
        schedule._dispatch.assert_awaited_once()
    else:
        assert result == "active_chat_deferred"
        schedule._dispatch.assert_not_awaited()
        assert (await schedule._state())["daily_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,due", [("pending", None), ("pending", 3600), ("running", 0)]
)
async def test_managed_wake_is_not_a_request_to_contact_now(make_context, state, due):
    context = await make_context("managed-wake")
    database = context.companion.database
    domain = OWNER_DOMAIN.replace("onebot", "aiocqhttp")
    scope = OWNER_SCOPE.replace("onebot", "aiocqhttp")
    schedule = HostProactiveSchedule(context, clock=NOW.timestamp)
    schedule._allow_target = AsyncMock(return_value=True)
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="bot"),
        bot=SimpleNamespace(call_action=AsyncMock(return_value=[{"user_id": 123}])),
    )
    config = {**schedule._config(), "allow_friends": True, "allow_groups": False}

    async def flags():
        candidates = await schedule._candidates(platform, "42", {}, config, NOW)
        assert "private-task" not in repr(candidates)
        return {key for key in candidates[("friend", "123")] if key.startswith("has_")}

    async def add(kind, payload):
        key = {"domain": domain, "kind": kind, "entry_id": "test", "revision": 1}
        async with database.get_db() as s:
            s.add(CompanionHead(**key))
            s.add(
                CompanionRevision(
                    **key,
                    payload=json.dumps(payload),
                    source_refs=json.dumps([{"message_id": "0", "revision": "v1"}]),
                    created_at=NOW.timestamp(),
                )
            )
            await s.commit()

    async with database.get_db() as s:
        s.add(SourceHead(scope=scope, source_id="0", revision="v1"))
        await s.commit()
    await add(
        "intention",
        {
            "key": "later",
            "state": state,
            "due_at": NOW.timestamp() + due if due is not None else None,
            "reason": "private-task",
        },
    )
    assert await flags() == {"has_managed_followup"}
    await add(
        "memory",
        {
            "memory_type": "commitment",
            "continuity_status": "open",
            "content": "private-task",
        },
    )
    assert await flags() == {"has_managed_followup", "has_open_followup"}
    async with database.get_db() as s:
        (await s.get(SourceHead, (scope, "0"))).allowed = False
        await s.commit()
    assert not await flags()


@pytest.mark.asyncio
async def test_native_followup_flag_requires_a_current_source(make_context):
    context = await make_context("native-followup")
    database = context.companion.database
    domain = OWNER_DOMAIN.replace("onebot", "aiocqhttp")
    scope = OWNER_SCOPE.replace("onebot", "aiocqhttp")
    identity = {
        "domain": domain,
        "kind": "memory",
        "entry_id": "promise",
        "revision": 1,
    }
    async with database.get_db() as session:
        session.add(SourceHead(scope=scope, source_id="0", revision="v1"))
        session.add(CompanionHead(**identity))
        session.add(
            CompanionRevision(
                **identity,
                payload=json.dumps(
                    {
                        "memory_type": "commitment",
                        "content": "private-task",
                        "continuity_status": "open",
                    }
                ),
                source_refs=json.dumps([{"message_id": "0", "revision": "v1"}]),
                created_at=NOW.timestamp() - 60,
            )
        )
        await session.commit()
    schedule = HostProactiveSchedule(context, clock=NOW.timestamp)
    schedule._allow_target = AsyncMock(return_value=True)
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="bot"),
        bot=SimpleNamespace(call_action=AsyncMock(return_value=[{"user_id": 123}])),
    )
    config = {**schedule._config(), "allow_friends": True, "allow_groups": False}
    candidates = await schedule._candidates(platform, "42", {}, config, NOW)
    assert candidates[("friend", "123")]["has_open_followup"] is True
    assert "private-task" not in repr(candidates)
    context.persona_id = "different"
    switched = await schedule._candidates(platform, "42", {}, config, NOW)
    assert "has_open_followup" not in switched[("friend", "123")]
    context.persona_id = "cat"
    context.companion_configuration["memory"] = {
        "scope_control": {"private_recall_enabled": False}
    }
    restricted = await schedule._candidates(platform, "42", {}, config, NOW)
    assert "has_open_followup" not in restricted[("friend", "123")]
    context.companion_configuration.pop("memory")
    async with database.get_db() as session:
        head = await session.get(SourceHead, (scope, "0"))
        head.allowed = False
        await session.commit()
    candidates = await schedule._candidates(platform, "42", {}, config, NOW)
    assert "has_open_followup" not in candidates[("friend", "123")]


@pytest.mark.asyncio
async def test_private_chat_mood_and_recency_do_not_change_outward_prompts(make_context):
    async def capture(name, private_text, energy, owner_age):
        context = await make_context(name, energy=energy)
        await record_chat(context, NOW - timedelta(minutes=owner_age))
        # Hold the generic chat clock constant while varying the owner-only clock.
        await record_chat(context, NOW - timedelta(minutes=1), owner=False)
        if private_text:
            await store_messages(context, (private_text, True, False, "123"))
        await append_life_entry(context.companion.database, {
            "entry_id": "public-sourdough-moment",
            "kind": "live_activity",
            "title": PUBLIC_MOMENT,
            "thought": PUBLIC_MOMENT,
            "occurred_at": NOW.isoformat(),
        })
        planner_context, local_state = await load_life_wake_inputs(context, now=NOW)
        assert owner_chat_age_s(local_state["last_owner_chat_at"], NOW) == owner_age * 60
        schedule, model = make_schedule(context, {
            "action": "speak", "target_type": "group", "target_id": "456",
            "impulse": "Share the sourdough update.",
        })
        assert await schedule.run_once(force=True) == "dispatched"
        model.assert_awaited_once()
        schedule._dispatch.assert_awaited_once()
        state = await read_life_state(context.companion.database, now=NOW)
        assert owner_chat_age_s(state["last_owner_chat_at"], NOW) == owner_age * 60
        qzone = await qzone_prompt(context)
        assert PUBLIC_MOMENT in qzone[0][0]
        assert qzone[1] == {"include_private_continuity": False}
        return planner_context, model.call_args.kwargs, schedule._dispatch.call_args.args[4], qzone

    first = await capture("first", "private alpha", 0.1, 5)
    second = await capture("second", "private beta", 0.9, 120)
    without_cues = await capture("without-cues", "", 0.5, 10)

    assert first == second == without_cues
    outward = repr(first)
    for private_field in (
        "private alpha", "private beta", "last_owner_chat_at", "mood_activity_bias",
        "recent_owner_cues", "private_owner_cues", "owner_private_context",
    ):
        assert private_field not in outward


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("2030-01-15T13:59:30Z", 30, id="utc-z"),
        pytest.param("2030-01-15T21:59:30+08:00", 30, id="offset"),
        pytest.param(int(NOW.timestamp()) - 30, 30, id="epoch-int"),
        pytest.param(NOW.timestamp() - 0.5, 0.5, id="epoch-float"),
        pytest.param(NOW.timestamp(), 0, id="now"),
        pytest.param(None, None, id="missing"),
        pytest.param("", None, id="empty"),
        pytest.param("2030-01-15T13:59:30", None, id="naive"),
        pytest.param("yesterday", None, id="invalid"),
        pytest.param(True, None, id="bool"),
        pytest.param(float("nan"), None, id="nan"),
        pytest.param(float("inf"), None, id="infinity"),
        pytest.param(float("-inf"), None, id="negative-infinity"),
        pytest.param("2030-01-15T14:00:01Z", None, id="future-iso"),
        pytest.param(NOW.timestamp() + 1, None, id="future-epoch"),
    ],
)
def test_owner_chat_age_s(value, expected):
    assert owner_chat_age_s(value, NOW) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner_age", "action", "expected_action"),
    [
        (5, "live_activity", "live_activity"),
        (91, "live_activity", "live_activity"),
        (None, "live_activity", "live_activity"),
        (5, "speak", "stay_silent"),
        (5, "publish_qzone", "stay_silent"),
        (5, "draft_qzone", "stay_silent"),
    ],
)
async def test_quiet_hours_allow_recent_owner_local_activity_and_block_sends(
    make_context, monkeypatch, owner_age, action, expected_action,
):
    now = NOW.replace(hour=2)
    context = await make_context("quiet", now=now)
    if owner_age is not None:
        await record_chat(context, now - timedelta(minutes=owner_age))
    await record_chat(context, now - timedelta(minutes=1), owner=False)
    state = await read_life_state(context.companion.database, now=now)
    assert owner_chat_age_s(state["last_owner_chat_at"], now) == (
        None if owner_age is None else owner_age * 60
    )
    target = {"target_type": "group", "target_id": "456", "impulse": "outward bait"}
    schedule, model = make_schedule(context, {
        "action": action, **target, "reach_out": target, "action_params": {"reach_out": target},
    })
    execute = AsyncMock(wraps=schedule_module.execute_life_action)
    monkeypatch.setattr(schedule_module, "execute_life_action", execute)

    assert await schedule.run_once(force=True) == expected_action
    model.assert_awaited_once()
    prompt = json.loads(model.call_args.kwargs["prompt"])
    assert prompt["quiet_hours_active"] is True
    assert prompt["candidates"] == []
    assert set(prompt["available_life_actions"]) == {
        "rest", "live_activity", "daily_moment", "journal", "stay_silent"
    }
    if expected_action == "stay_silent":
        execute.assert_not_awaited()
    else:
        execute.assert_awaited_once()
        decision = execute.call_args.args[1]
        assert decision["action"] == expected_action
        assert not decision.keys() & {"reach_out", "action_params", *target}
    schedule._dispatch.assert_not_awaited()
    context.companion_configured_actions.resolve_account.assert_not_awaited()
    interval = schedule._config()["default_interval_seconds"]
    assert (await schedule._state())["next_think_at"] == now.timestamp() + interval
