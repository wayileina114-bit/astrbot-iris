"""Regression tests for layered physical base state, temporary chat decay,
unified owner/planner live state, and silent stale-state refresh.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.companion import proactive_schedule as schedule_module
from astrbot.core.companion.life import (
    _write,
    execute_life_action,
    life_state_context,
    list_life_entries,
    load_chat_life_inputs,
    load_life_wake_inputs,
    read_life_overview,
    read_owner_activity_card,
    save_life_state,
    sync_life_from_chat,
)
from astrbot.core.companion.life_progress import (
    SYNTHETIC_CHAT_TTL_SECONDS,
    timed_scene,
    timing_context,
)
from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.db.sqlite import SQLiteDatabase

SHANGHAI = timezone(timedelta(hours=8))
OWNER_DOMAIN = '["onebot","bot","42","cat","FriendMessage","123"]'
GROUP_DOMAIN = '["onebot","bot","42","cat","GroupMessage","456"]'
OTHER_GROUP_DOMAIN = '["onebot","bot","42","cat","GroupMessage","789"]'
NIGHT_BASE = datetime(2026, 12, 23, 23, 4, tzinfo=SHANGHAI)


@pytest_asyncio.fixture
async def make_context(tmp_path, monkeypatch):
    databases = []
    monkeypatch.setattr(
        schedule_module, "load_life_persona", AsyncMock(return_value="Cat")
    )

    async def make(name, *, now=NIGHT_BASE, energy=0.5):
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
            get_config=lambda *_: {"timezone": "Asia/Shanghai"},
            companion_configured_actions=SimpleNamespace(
                resolve_account=AsyncMock(return_value=(object(), "42"))
            ),
            companion_soul=SimpleNamespace(
                apply_vitality_event=AsyncMock(),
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


def make_schedule(context, *decisions):
    model = AsyncMock(side_effect=[json.dumps(decision) for decision in decisions])
    schedule = HostProactiveSchedule(
        context, clock=context.now.timestamp, llm_call=model
    )
    schedule._permitted = AsyncMock(return_value=True)
    schedule._candidates = AsyncMock(
        return_value={("group", "456"): {"target_type": "group", "target_id": "456"}}
    )
    schedule._authorize_wake = AsyncMock(return_value=True)
    schedule._dispatch = AsyncMock(return_value="dispatched")
    return schedule, model


@pytest.mark.asyncio
async def test_owner_temp_chat_preserves_sleep_base_and_decays_after_inactivity(
    make_context,
):
    context = await make_context("sleep-base-decay", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
                "scene_note": "蜷成一团窝在被窝里",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )

    chat_at = NIGHT_BASE + timedelta(minutes=60)  # 00:04
    _, prior = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=chat_at
    )
    synced = await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=chat_at,
        reply_text="唔……陪你聊一会儿呀",
        planned_state=prior,
    )
    assert synced["current_activity"] == "正在和主人聊天"

    # During active window (+5 min): shows temporary chat while keeping bedroom & base sleep intact
    active_t = chat_at + timedelta(minutes=5)
    overview = await read_life_overview(db, now=active_t, include_owner_scene=True)
    card = await read_owner_activity_card(db, now=active_t, timestamps=True)
    prompt, dm_state = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=active_t
    )
    public, wake = await load_life_wake_inputs(context, now=active_t)

    for view in (overview["state"], dm_state):
        assert view["current_activity"] == "正在和主人聊天"
        assert view["location"] == "家里卧室"
        assert view["scene_note"] == "蜷成一团窝在被窝里"
        assert view["activity_timing"]["temporary_chat"] is True
        assert view["activity_timing"]["base_activity"] == "窝在主人怀里睡觉"
        assert view["activity_timing"]["base_started_at"] == NIGHT_BASE.isoformat()
    assert card["current_activity"] == "正在和主人聊天"
    assert card["activity_started_ts"] == chat_at.timestamp()
    assert "原本正在：窝在主人怀里睡觉" in prompt
    assert wake["private_life_state"]["current_activity"] == "正在和主人聊天"
    assert wake["private_life_state"]["location"] == "家里卧室"
    # Public projection strips private base details
    public_proj = life_state_context(
        wake["private_life_state"], include_private_timing=False, now=active_t
    )
    assert "base_activity" not in public_proj.get("activity_timing", {})
    assert "窝在主人怀里睡觉" not in repr(public)

    # After 25 min inactivity (> 20 min TTL): smoothly falls back to preserved sleep with original start!
    later_t = chat_at + timedelta(minutes=25)  # 00:29
    later_overview = await read_life_overview(db, now=later_t, include_owner_scene=True)
    later_card = await read_owner_activity_card(db, now=later_t, timestamps=True)
    _, later_dm = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=later_t
    )
    _, later_wake = await load_life_wake_inputs(context, now=later_t)

    for view in (later_overview["state"], later_dm, later_wake["private_life_state"]):
        assert view["current_activity"] == "窝在主人怀里睡觉"
        assert view["location"] == "家里卧室"
        assert view["scene_note"] == "蜷成一团窝在被窝里"
        assert view["activity_started_at"] == NIGHT_BASE.isoformat()
    assert later_card["current_activity"] == "窝在主人怀里睡觉"
    assert later_card["activity_started_ts"] == NIGHT_BASE.timestamp()


@pytest.mark.asyncio
async def test_continuous_chat_refreshes_inactivity_ttl_and_decays_after_last_turn(
    make_context,
):
    context = await make_context("continuous-chat", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )

    t1 = NIGHT_BASE + timedelta(minutes=30)
    t2 = t1 + timedelta(minutes=15)
    t3 = t1 + timedelta(minutes=28)  # 28m after start, only 13m after t2 -> still active!
    t4 = t2 + timedelta(minutes=25)  # 25m after last turn t2 -> expired!

    await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True, now=t1, reply_text="怎么还不睡"
    )
    await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True, now=t2, reply_text="陪你再聊会"
    )

    mid = (await read_life_overview(db, now=t3, include_owner_scene=True))["state"]
    assert mid["current_activity"] == "正在和主人聊天"
    assert mid["activity_started_at"] == t1.isoformat()
    assert mid["activity_timing"]["elapsed_seconds"] == 28 * 60
    assert mid["activity_timing"]["base_activity"] == "窝在主人怀里睡觉"

    ended = (await read_life_overview(db, now=t4, include_owner_scene=True))["state"]
    assert ended["current_activity"] == "窝在主人怀里睡觉"
    assert ended["activity_started_at"] == NIGHT_BASE.isoformat()


@pytest.mark.asyncio
async def test_legacy_persisted_synthetic_chat_decays_without_db_migration(make_context):
    """Reproduces the 02:28 screenshot bug: old overlay stored '正在和主人聊天' in fields."""
    context = await make_context("legacy-stuck-chat", now=NIGHT_BASE)
    db = context.companion.database
    screenshot_now = datetime(2026, 12, 24, 2, 28, tzinfo=SHANGHAI)

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
                "scene_note": "蜷成一团窝在被窝里",
            },
        },
        now=NIGHT_BASE - timedelta(minutes=10),
        private_plan=True,
    )

    # Simulate legacy persisted overlay written by old code at 23:04 (3h24m before 02:28)
    async with db.get_db() as session:
        _write(
            session,
            (OWNER_DOMAIN, "life_state", "current"),
            None,
            {
                "owner_private": True,
                "fields": {
                    "location": {"at": NIGHT_BASE.timestamp() - 600, "value": "家里卧室"},
                    "current_activity": {"at": NIGHT_BASE.timestamp(), "value": "正在和主人聊天"},
                    "activity_started_at": {
                        "at": NIGHT_BASE.timestamp(),
                        "value": NIGHT_BASE.isoformat(),
                    },
                    "scene_note": {"at": NIGHT_BASE.timestamp(), "value": ""},
                },
            },
            NIGHT_BASE.timestamp(),
        )
        await session.commit()

    # 3h24m later: must NOT stay stuck on "正在和主人聊天"
    overview = await read_life_overview(db, now=screenshot_now, include_owner_scene=True)
    card = await read_owner_activity_card(db, now=screenshot_now)
    assert overview["state"]["current_activity"] == "窝在主人怀里睡觉"
    assert overview["state"]["location"] == "家里卧室"
    assert overview["state"]["scene_note"] == "蜷成一团窝在被窝里"
    assert card["current_activity"] == "窝在主人怀里睡觉"

    # Also verify raw timed_scene retires standalone synthetic chat after TTL
    raw = timed_scene(
        {
            "current_activity": "正在和主人聊天",
            "activity_started_at": NIGHT_BASE.isoformat(),
        },
        NIGHT_BASE + timedelta(seconds=SYNTHETIC_CHAT_TTL_SECONDS + 1),
    )
    assert raw["current_activity"] == ""
    assert raw["activity_timing"]["status"] == "needs_update"


@pytest.mark.asyncio
async def test_genuine_physical_transition_advances_base_and_never_regresses_to_sleep(
    make_context,
):
    context = await make_context("genuine-transition", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
                "scene_note": "蜷成一团",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )

    t1 = NIGHT_BASE + timedelta(minutes=20)
    await sync_life_from_chat(
        db, config, domain=OWNER_DOMAIN, is_owner_private=True, now=t1, reply_text="醒了"
    )
    # Genuine transition during chat -> moves to living room
    t2 = t1 + timedelta(minutes=5)
    _, snap = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=t2
    )
    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=t2,
        reply_text="我起床去倒杯热水",
        life_update={"current_activity": "在客厅倒热水喝", "location": "客厅"},
        planned_state=snap,
    )

    # 40 min later: stays on new physical scene, NEVER regresses back to old sleep
    t3 = t2 + timedelta(minutes=40)
    overview = await read_life_overview(db, now=t3, include_owner_scene=True)
    assert overview["state"]["current_activity"] == "在客厅倒热水喝"
    assert overview["state"]["location"] == "客厅"
    assert overview["state"]["activity_started_at"] == t2.isoformat()


@pytest.mark.asyncio
async def test_explicit_synthetic_echo_in_life_update_still_decays_and_keeps_base(
    make_context,
):
    context = await make_context("explicit-synthetic-echo", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )

    t1 = NIGHT_BASE + timedelta(minutes=10)
    synced = await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=t1,
        reply_text="在呢",
        life_update={"current_activity": "正在和主人聊天"},
    )
    assert synced["current_activity"] == "正在和主人聊天"

    t_expired = t1 + timedelta(minutes=25)
    overview = await read_life_overview(db, now=t_expired, include_owner_scene=True)
    assert overview["state"]["current_activity"] == "窝在主人怀里睡觉"
    assert overview["state"]["activity_started_at"] == NIGHT_BASE.isoformat()


@pytest.mark.asyncio
async def test_overnight_sleep_woken_next_morning_does_not_regress_to_sleep(make_context):
    context = await make_context("morning-no-regress", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )

    morning_chat = datetime(2026, 12, 24, 9, 0, tzinfo=SHANGHAI)
    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=morning_chat,
        reply_text="早安主人",
    )
    assert (
        await read_life_overview(
            db, now=morning_chat + timedelta(minutes=5), include_owner_scene=True
        )
    )["state"]["current_activity"] == "正在和主人聊天"

    # After 25 min in the morning (10h+ since 23:04 sleep): must NOT regress back to last night's sleep!
    after = morning_chat + timedelta(minutes=25)
    overview = await read_life_overview(db, now=after, include_owner_scene=True)
    assert overview["state"]["current_activity"] == ""


@pytest.mark.asyncio
async def test_online_friend_wakes_sleeping_cat_unified_for_owner_isolated_for_groups(
    make_context,
):
    """Cat is in bed with owner, woken by an online group/friend message."""
    now = datetime(2026, 12, 24, 1, 30, tzinfo=SHANGHAI)
    sleep_start = datetime(2026, 12, 23, 23, 30, tzinfo=SHANGHAI)
    context = await make_context("online-wake-isolated", now=now)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里熟睡",
                "location": "家里卧室",
                "scene_note": "蜷在主人怀里盖着厚被子",
            },
        },
        now=sleep_start,
        private_plan=True,
    )

    _, group_view = await load_chat_life_inputs(
        db, config, domain=GROUP_DOMAIN, now=now
    )
    assert group_view["current_activity"] == "正在休息"

    # Group message wakes cat up at 01:30
    await sync_life_from_chat(
        db,
        config,
        domain=GROUP_DOMAIN,
        is_owner_private=False,
        now=now,
        reply_text="还没彻底睡死啦",
        planned_state=group_view,
    )

    t_active = now + timedelta(minutes=3)
    overview = await read_life_overview(db, now=t_active, include_owner_scene=True)
    card = await read_owner_activity_card(db, now=t_active)
    owner_prompt, owner_dm = await load_chat_life_inputs(
        db, config, domain=OWNER_DOMAIN, owner_private=True, now=t_active
    )
    public, wake = await load_life_wake_inputs(context, now=t_active)
    other_prompt, other_group = await load_chat_life_inputs(
        db, config, domain=OTHER_GROUP_DOMAIN, now=t_active
    )

    # Owner console card, activity card, DM, and private planner ALL agree ("同一只猫")
    assert overview["state"]["current_activity"] == "正在聊天"
    assert overview["state"]["location"] == "家里卧室"
    assert overview["state"]["scene_note"] == "蜷在主人怀里盖着厚被子"
    assert overview["state"]["activity_timing"]["base_activity"] == "窝在主人怀里熟睡"
    assert card["current_activity"] == "正在聊天"
    assert owner_dm["current_activity"] == "正在聊天"
    assert owner_dm["location"] == "家里卧室"
    assert "窝在主人怀里熟睡" in owner_prompt
    assert wake["private_life_state"]["current_activity"] == "正在聊天"
    assert wake["private_life_state"]["location"] == "家里卧室"

    # External group & public planner NEVER leak private bedroom/sleep details
    for leak in ("家里卧室", "窝在主人怀里", "厚被子"):
        assert leak not in repr((public, other_prompt, other_group))
    assert not public["life_state"].get("current_activity")
    assert not other_group["current_activity"]

    # Switching to owner DM within active window updates latest active chat to "正在和主人聊天"
    t_owner = now + timedelta(minutes=6)
    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=t_owner,
        reply_text="吵醒你了吗主人",
    )
    mid_overview = await read_life_overview(
        db, now=t_owner + timedelta(minutes=2), include_owner_scene=True
    )
    assert mid_overview["state"]["current_activity"] == "正在和主人聊天"
    assert mid_overview["state"]["location"] == "家里卧室"

    # 25 min after owner reply: both temp chats expired -> smoothly returns to original sleep base
    t_quiet = t_owner + timedelta(minutes=25)
    quiet_overview = await read_life_overview(db, now=t_quiet, include_owner_scene=True)
    assert quiet_overview["state"]["current_activity"] == "窝在主人怀里熟睡"
    assert quiet_overview["state"]["activity_started_at"] == sleep_start.isoformat()
    assert quiet_overview["state"]["location"] == "家里卧室"
    assert quiet_overview["state"]["scene_note"] == "蜷在主人怀里盖着厚被子"


@pytest.mark.asyncio
async def test_living_together_awake_activity_outweighs_online_group_reply(make_context):
    """Physical awake activity with owner must not be replaced by a passing group reply."""
    day_now = datetime(2026, 12, 24, 18, 30, tzinfo=SHANGHAI)
    context = await make_context("weight-awake-owner", now=day_now)
    db, config = context.companion.database, context.companion_configuration

    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=day_now - timedelta(minutes=5),
        life_update={"current_activity": "和主人吃番茄锅", "location": "餐厅"},
    )
    await sync_life_from_chat(
        db,
        config,
        domain=GROUP_DOMAIN,
        is_owner_private=False,
        now=day_now - timedelta(minutes=1),
        reply_text="群里哈哈哈哈",
        life_update={"current_activity": "在群里刷梗图"},
    )

    overview = await read_life_overview(db, now=day_now, include_owner_scene=True)
    assert overview["state"]["current_activity"] == "和主人吃番茄锅"
    assert overview["state"]["location"] == "餐厅"
    assert "刷梗图" not in repr(overview)


@pytest.mark.asyncio
async def test_stay_silent_refreshes_stale_state_without_spamming_entries(make_context):
    """Autonomous life on stay_silent refreshes stale/expired/synthetic state silently."""
    wake_now = datetime(2026, 12, 24, 2, 28, tzinfo=SHANGHAI)
    context = await make_context("silent-refresh", now=wake_now)
    db, config = context.companion.database, context.companion_configuration

    # Seed a stale/synthetic state (active temp_chat at 02:20 -> needs refresh when woken at 02:28)
    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )
    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=wake_now - timedelta(minutes=8),
        reply_text="晚安啦",
    )
    before_entries = await list_life_entries(db, include_owner_scene=True)
    assert len(before_entries) == 1

    # Quiet-hours schedule tick chooses stay_silent with refreshed life_state
    schedule, _ = make_schedule(
        context,
        {
            "action": "stay_silent",
            "next_think_delay": 3600,
            "life_state": {
                "current_activity": "在卧室蜷着继续熟睡",
                "location": "家里卧室",
                "mood": "安稳",
            },
        },
    )
    context.companion_soul.apply_vitality_event.reset_mock()
    assert await schedule.run_once(force=True) == "stay_silent"

    after_entries = await list_life_entries(db, include_owner_scene=True)
    assert len(after_entries) == 1  # NO new timeline entry spammed!
    context.companion_soul.apply_vitality_event.assert_not_called()

    overview = await read_life_overview(db, now=wake_now, include_owner_scene=True)
    assert overview["state"]["current_activity"] == "在卧室蜷着继续熟睡"
    assert overview["state"]["mood"] == "安稳"
    assert overview["state"]["activity_started_at"] == NIGHT_BASE.isoformat()
    assert overview["state"]["daily_actions_count"] == 0


@pytest.mark.asyncio
async def test_stay_silent_guards_fresh_state_presence_lock_synthetic_and_concurrent_owner(
    make_context,
):
    day_now = datetime(2026, 12, 24, 14, 0, tzinfo=SHANGHAI)
    context = await make_context("silent-guards", now=day_now)
    db = context.companion.database

    # 1. Fresh valid state: stay_silent must NOT overwrite it
    await save_life_state(
        db,
        {
            "current_activity": "在书桌前看书",
            "activity_started_at": (day_now - timedelta(minutes=10)).isoformat(),
            "location": "书房",
            "day": "2026-12-24",
            "updated_at": (day_now - timedelta(minutes=10)).isoformat(),
        },
    )
    res_fresh = await execute_life_action(
        context,
        {
            "action": "stay_silent",
            "life_state": {"current_activity": "去公园散步", "location": "公园"},
        },
        now=day_now,
        private_plan=False,
    )
    assert res_fresh["entry"] is None
    assert res_fresh["state"]["current_activity"] == "在书桌前看书"

    # 2. Presence-locked activity past duration: stay_silent must NOT overwrite it
    lock_ctx = await make_context("silent-guards-lock", now=day_now)
    lock_db, lock_cfg = lock_ctx.companion.database, lock_ctx.companion_configuration
    locked_start = day_now - timedelta(minutes=40)
    await sync_life_from_chat(
        lock_db,
        lock_cfg,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=locked_start,
        life_update={
            "current_activity": "在餐厅等主人回来吃饭",
            "location": "餐厅",
            "activity_progress": {
                "duration_seconds": 1200,
                "presence_mode": "awaiting_owner",
            },
        },
    )
    res_locked = await execute_life_action(
        lock_ctx,
        {
            "action": "stay_silent",
            "life_state": {"current_activity": "自己去客厅玩", "location": "客厅"},
        },
        now=day_now,
        private_plan=True,
    )
    assert res_locked["entry"] is None
    assert res_locked["state"]["current_activity"] == "在餐厅等主人回来吃饭"

    # 3. Expired short activity: stay_silent refreshes cleanly, rejects synthetic placeholders
    exp_ctx = await make_context("silent-guards-exp", now=day_now)
    exp_db = exp_ctx.companion.database
    expired_start = day_now - timedelta(minutes=50)
    await save_life_state(
        exp_db,
        {
            "current_activity": "煮面",
            "activity_started_at": expired_start.isoformat(),
            "location": "厨房",
            "day": "2026-12-24",
            "updated_at": expired_start.isoformat(),
        },
    )
    res_syn = await execute_life_action(
        exp_ctx,
        {
            "action": "stay_silent",
            "life_state": {"current_activity": "正在和主人聊天"},
        },
        now=day_now,
        private_plan=False,
    )
    assert res_syn["state"]["current_activity"] == "煮面"  # rejected synthetic write

    res_ok = await execute_life_action(
        exp_ctx,
        {
            "action": "stay_silent",
            "life_state": {"current_activity": "在客厅消食看窗外", "location": "客厅"},
        },
        now=day_now,
        private_plan=False,
    )
    assert res_ok["entry"] is None
    assert res_ok["state"]["current_activity"] == "在客厅消食看窗外"
    assert res_ok["state"]["location"] == "客厅"
    assert not await list_life_entries(exp_db)

    # 4. Concurrent owner turn arrived after planning: stay_silent refresh must abort
    conc_ctx = await make_context("silent-guards-concurrent", now=day_now)
    conc_db, conc_cfg = conc_ctx.companion.database, conc_ctx.companion_configuration
    await save_life_state(
        conc_db,
        {
            "current_activity": "煮面",
            "activity_started_at": expired_start.isoformat(),
            "location": "厨房",
            "day": "2026-12-24",
            "updated_at": expired_start.isoformat(),
        },
    )
    _, planned = await load_life_wake_inputs(conc_ctx, now=day_now)
    await sync_life_from_chat(
        conc_db,
        conc_cfg,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=day_now + timedelta(seconds=5),
        life_update={"current_activity": "和主人刚吃完面在聊天", "location": "客厅"},
    )
    res_stale = await execute_life_action(
        conc_ctx,
        {
            "action": "stay_silent",
            "life_state": {"current_activity": "过时的刷新", "location": "书房"},
        },
        now=day_now,
        planned_state=planned,
        private_plan=True,
    )
    assert res_stale["entry"] is None
    assert res_stale["state"]["current_activity"] == "和主人刚吃完面在聊天"


@pytest.mark.asyncio
async def test_genuine_update_accepted_across_temp_chat_expiry_boundary(make_context):
    """If temp_chat expires between prompt preparation and sync, genuine update still lands."""
    context = await make_context("boundary-decay", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )
    t_chat = NIGHT_BASE + timedelta(minutes=10)
    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=t_chat,
        reply_text="嗯？",
    )
    # Prepare prompt 10 seconds before the 20-min expiry boundary
    _, planned = await load_chat_life_inputs(
        db,
        config,
        domain=OWNER_DOMAIN,
        owner_private=True,
        now=t_chat + timedelta(seconds=SYNTHETIC_CHAT_TTL_SECONDS - 10),
    )
    assert planned["current_activity"] == "正在和主人聊天"

    # Reply finishes 10 seconds after the 20-min boundary with a genuine physical transition
    t_finish = t_chat + timedelta(seconds=SYNTHETIC_CHAT_TTL_SECONDS + 10)
    synced = await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=t_finish,
        reply_text="我去倒杯水",
        life_update={"current_activity": "去厨房倒温水", "location": "厨房"},
        planned_state=planned,
    )
    assert synced["current_activity"] == "去厨房倒温水"
    assert synced["location"] == "厨房"


def test_timing_context_renders_preserved_base_activity():
    start = datetime(2026, 12, 23, 23, 0, tzinfo=SHANGHAI)
    chat_at = datetime(2026, 12, 24, 0, 30, tzinfo=SHANGHAI)
    now = datetime(2026, 12, 24, 0, 34, tzinfo=SHANGHAI)
    state = timed_scene(
        {
            "current_activity": "正在聊天",
            "activity_started_at": chat_at.isoformat(),
            "_temp_chat_at": chat_at.timestamp(),
            "_temp_chat_base": {
                "activity": "窝在主人怀里睡觉",
                "started_at": start.isoformat(),
            },
        },
        now,
    )
    assert "_temp_chat_at" not in state
    assert "_temp_chat_base" not in state
    ctx = timing_context(state)
    assert "原本正在：窝在主人怀里睡觉" in ctx
    assert "临时被消息唤醒聊天" in ctx


@pytest.mark.asyncio
async def test_silent_mood_only_refresh_during_temp_chat_preserves_sleep_base(
    make_context,
):
    context = await make_context("silent-mood-only-temp-chat", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
                "scene_note": "蜷成一团窝在被窝里",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )
    chat_t = NIGHT_BASE + timedelta(hours=3, minutes=16)  # 02:20
    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=chat_t,
        reply_text="唔……",
    )
    wake_t = chat_t + timedelta(minutes=8)  # 02:28
    await execute_life_action(
        context,
        {
            "action": "stay_silent",
            "life_state": {"current_activity": "正在和主人聊天", "mood": "安稳"},
        },
        now=wake_t,
        private_plan=True,
    )

    mid = (
        await read_life_overview(
            db, now=wake_t + timedelta(minutes=1), include_owner_scene=True, context=context
        )
    )["state"]
    assert mid["current_activity"] == "正在和主人聊天"
    assert mid["mood"] == "安稳"
    assert mid["activity_timing"]["base_activity"] == "窝在主人怀里睡觉"

    after_decay = (
        await read_life_overview(
            db, now=chat_t + timedelta(minutes=30), include_owner_scene=True, context=context
        )
    )["state"]
    assert after_decay["current_activity"] == "窝在主人怀里睡觉"
    assert after_decay["activity_started_at"] == NIGHT_BASE.isoformat()
    assert after_decay["scene_note"] == "蜷成一团窝在被窝里"
    assert after_decay["mood"] == "安稳"


@pytest.mark.asyncio
async def test_private_journal_and_bare_rest_during_temp_chat_preserve_sleep_base(
    make_context,
):
    context = await make_context("journal-rest-temp-chat", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在主人怀里睡觉",
                "location": "家里卧室",
                "scene_note": "蜷成一团",
            },
        },
        now=NIGHT_BASE,
        private_plan=True,
    )
    chat_t = NIGHT_BASE + timedelta(hours=3, minutes=16)
    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=chat_t,
        reply_text="陪你聊两句",
    )

    # Private journal with mood-only + synthetic placeholder must never overwrite sleep base
    await execute_life_action(
        context,
        {
            "action": "journal",
            "action_params": {"title": "夜半随笔", "content": "好暖和"},
            "life_state": {"current_activity": "正在和主人聊天", "mood": "安心"},
        },
        now=chat_t + timedelta(minutes=5),
        private_plan=True,
    )
    after_decay = (
        await read_life_overview(
            db, now=chat_t + timedelta(minutes=30), include_owner_scene=True, context=context
        )
    )["state"]
    assert after_decay["current_activity"] == "窝在主人怀里睡觉"
    assert after_decay["activity_started_at"] == NIGHT_BASE.isoformat()
    assert after_decay["scene_note"] == "蜷成一团"

    # Bare rest during active temp_chat retires temp_chat, keeps start & scene_note, no duplicate rest entry
    chat_t2 = chat_t + timedelta(minutes=35)
    await sync_life_from_chat(
        db,
        config,
        domain=OWNER_DOMAIN,
        is_owner_private=True,
        now=chat_t2,
        reply_text="又醒一下",
    )
    before_count = len(await list_life_entries(db, include_owner_scene=True))
    res_rest = await execute_life_action(
        context,
        {"action": "rest"},
        now=chat_t2 + timedelta(minutes=3),
        private_plan=True,
    )
    assert res_rest["entry"] is None
    assert len(await list_life_entries(db, include_owner_scene=True)) == before_count
    after_rest = (
        await read_life_overview(
            db, now=chat_t2 + timedelta(minutes=4), include_owner_scene=True, context=context
        )
    )["state"]
    assert after_rest["current_activity"] == "窝在主人怀里睡觉"
    assert after_rest["activity_started_at"] == NIGHT_BASE.isoformat()
    assert after_rest["scene_note"] == "蜷成一团"


@pytest.mark.asyncio
async def test_legacy_synthetic_overlay_with_newer_location_does_not_stitch_old_room(
    make_context,
):
    context = await make_context("legacy-no-room-stitch", now=NIGHT_BASE)
    db = context.companion.database

    await execute_life_action(
        context,
        {
            "action": "live_activity",
            "life_state": {"current_activity": "在客厅看书", "location": "客厅"},
        },
        now=NIGHT_BASE - timedelta(hours=3),
        private_plan=False,
    )
    async with db.get_db() as session:
        _write(
            session,
            (OWNER_DOMAIN, "life_state", "current"),
            None,
            {
                "owner_private": True,
                "fields": {
                    "location": {"at": NIGHT_BASE.timestamp() - 300, "value": "家里卧室"},
                    "current_activity": {
                        "at": NIGHT_BASE.timestamp(),
                        "value": "正在和主人聊天",
                    },
                    "activity_started_at": {
                        "at": NIGHT_BASE.timestamp(),
                        "value": NIGHT_BASE.isoformat(),
                    },
                    "activity_progress": {"at": NIGHT_BASE.timestamp(), "value": {}},
                },
            },
            NIGHT_BASE.timestamp(),
        )
        await session.commit()

    ov = (
        await read_life_overview(
            db, now=NIGHT_BASE + timedelta(hours=3), include_owner_scene=True, context=context
        )
    )["state"]
    assert ov["location"] == "家里卧室"
    assert ov["current_activity"] == ""


@pytest.mark.asyncio
async def test_undelivered_group_reply_does_not_set_temp_chat(make_context):
    context = await make_context("undelivered-group-no-temp-chat", now=NIGHT_BASE)
    db, config = context.companion.database, context.companion_configuration

    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {"current_activity": "熟睡", "location": "家里卧室"},
        },
        now=NIGHT_BASE,
        private_plan=True,
    )
    t_group = NIGHT_BASE + timedelta(hours=1)
    synced = await sync_life_from_chat(
        db,
        config,
        domain=GROUP_DOMAIN,
        is_owner_private=False,
        now=t_group,
        reply_text="undelivered reply",
        record_chat_timestamp=False,
    )
    assert synced["current_activity"] == "正在休息"
    _, group_after = await load_chat_life_inputs(
        db, config, domain=GROUP_DOMAIN, now=t_group + timedelta(minutes=2)
    )
    assert group_after["current_activity"] == "正在休息"


@pytest.mark.asyncio
async def test_post_midnight_sleep_and_custom_quiet_hours_end(make_context):
    # Post-midnight sleep at 01:00 woken at 09:00 (> 6h & past quiet_hours_end=8) must not regress
    t_1am = datetime(2026, 12, 24, 1, 0, tzinfo=SHANGHAI)
    ctx_late = await make_context("post-midnight-sleep", now=t_1am)
    db_late, cfg_late = ctx_late.companion.database, ctx_late.companion_configuration
    await execute_life_action(
        ctx_late,
        {
            "action": "rest",
            "life_state": {"current_activity": "窝在主人怀里睡觉", "location": "家里卧室"},
        },
        now=t_1am,
        private_plan=True,
    )
    t_9am = datetime(2026, 12, 24, 9, 0, tzinfo=SHANGHAI)
    await sync_life_from_chat(
        db_late, cfg_late, domain=OWNER_DOMAIN, is_owner_private=True, now=t_9am, reply_text="早安"
    )
    ov_late = (
        await read_life_overview(
            db_late, now=t_9am + timedelta(minutes=25), include_owner_scene=True, context=ctx_late
        )
    )["state"]
    assert ov_late["current_activity"] == ""

    # Night-owl config (quiet_hours_start=3, quiet_hours_end=11): woken at 08:30 resumes sleep at 08:55
    ctx_owl = await make_context("night-owl-quiet-hours", now=NIGHT_BASE)
    ctx_owl.companion_configuration["proactive"]["quiet_hours_start"] = 3
    ctx_owl.companion_configuration["proactive"]["quiet_hours_end"] = 11
    db_owl, cfg_owl = ctx_owl.companion.database, ctx_owl.companion_configuration
    await execute_life_action(
        ctx_owl,
        {
            "action": "rest",
            "life_state": {"current_activity": "窝在主人怀里睡觉", "location": "家里卧室"},
        },
        now=NIGHT_BASE,
        private_plan=True,
    )
    t_830 = datetime(2026, 12, 24, 8, 30, tzinfo=SHANGHAI)
    await sync_life_from_chat(
        db_owl, cfg_owl, domain=OWNER_DOMAIN, is_owner_private=True, now=t_830, reply_text="唔？"
    )
    ov_owl = (
        await read_life_overview(
            db_owl, now=t_830 + timedelta(minutes=25), include_owner_scene=True, context=ctx_owl
        )
    )["state"]
    assert ov_owl["current_activity"] == "窝在主人怀里睡觉"


@pytest.mark.asyncio
async def test_production_layout_global_sleep_legacy_owner_overlay_and_group_chat(
    make_context,
):
    """Mirrors the multi-layer production layout: global sleep + legacy owner overlay + late group chat."""
    t_sleep = datetime(2026, 12, 23, 22, 30, tzinfo=SHANGHAI)
    t_owner = datetime(2026, 12, 23, 23, 4, tzinfo=SHANGHAI)
    t_screen = datetime(2026, 12, 24, 2, 28, tzinfo=SHANGHAI)
    t_group = datetime(2026, 12, 24, 2, 36, tzinfo=SHANGHAI)

    context = await make_context("prod-layout-mirror", now=t_sleep)
    db, config = context.companion.database, context.companion_configuration

    # Global sleep at 22:30
    await execute_life_action(
        context,
        {
            "action": "rest",
            "life_state": {
                "current_activity": "窝在被窝里睡觉",
                "location": "家里卧室",
                "scene_note": "蜷成一团",
            },
        },
        now=t_sleep,
        private_plan=False,
    )
    # Legacy owner overlay stuck on "正在和主人聊天" from 23:04
    async with db.get_db() as session:
        _write(
            session,
            (OWNER_DOMAIN, "life_state", "current"),
            None,
            {
                "owner_private": True,
                "fields": {
                    "location": {"at": t_sleep.timestamp() - 3600, "value": "书房"},
                    "current_activity": {"at": t_owner.timestamp(), "value": "正在和主人聊天"},
                    "activity_started_at": {"at": t_owner.timestamp(), "value": t_owner.isoformat()},
                    "activity_progress": {"at": t_owner.timestamp(), "value": {}},
                    "scene_note": {"at": t_owner.timestamp(), "value": ""},
                },
            },
            t_owner.timestamp(),
        )
        await session.commit()

    # At 02:28 (screenshot time): legacy synthetic decayed -> shows 22:30 sleep in 家里卧室
    ov_screen = (
        await read_life_overview(db, now=t_screen, include_owner_scene=True, context=context)
    )["state"]
    assert ov_screen["current_activity"] == "窝在被窝里睡觉"
    assert ov_screen["location"] == "家里卧室"
    assert ov_screen["activity_started_at"] == t_sleep.isoformat()

    # Group friend chats at 02:36
    await sync_life_from_chat(
        db, config, domain=GROUP_DOMAIN, is_owner_private=False, now=t_group, reply_text="还没彻底睡"
    )
    # At 02:38: owner card shows latest active waking chat over preserved 22:30 sleep
    ov_group = (
        await read_life_overview(
            db, now=t_group + timedelta(minutes=2), include_owner_scene=True, context=context
        )
    )["state"]
    assert ov_group["current_activity"] == "正在聊天"
    assert ov_group["location"] == "家里卧室"
    assert ov_group["activity_timing"]["base_activity"] == "窝在被窝里睡觉"

    # At 03:00 (24m later): decays cleanly back to 22:30 sleep
    ov_later = (
        await read_life_overview(
            db, now=t_group + timedelta(minutes=24), include_owner_scene=True, context=context
        )
    )["state"]
    assert ov_later["current_activity"] == "窝在被窝里睡觉"
    assert ov_later["activity_started_at"] == t_sleep.isoformat()


def test_undated_synthetic_chat_retires_cleanly():
    stale_updated = timed_scene(
        {
            "current_activity": "正在和主人聊天",
            "activity_started_at": "",
            "updated_at": NIGHT_BASE.isoformat(),
        },
        NIGHT_BASE + timedelta(hours=2),
    )
    assert stale_updated["current_activity"] == ""
    assert stale_updated["activity_timing"]["status"] == "needs_update"

    undated = timed_scene(
        {"current_activity": "正在聊天", "activity_started_at": ""},
        NIGHT_BASE,
    )
    assert undated["current_activity"] == ""
    assert undated["activity_timing"]["status"] == "needs_update"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("窝在主人怀里睡觉", True),
        ("抱着被子睡觉", True),
        ("在床上一起睡觉", True),
        ("回床上睡觉", True),
        ("睡觉前看会儿书", False),
        ("睡觉醒了", False),
        ("不要睡觉", False),
        ("准备睡觉", False),
        ("准备回床上睡觉", False),
        ("准备一起睡觉", False),
        ("打算去睡觉", False),
        ("还没睡觉", False),
        ("午睡醒了", False),
        ("刚结束午睡", False),
        ("刚睡醒", False),
    ],
)
def test_sleeping_text_matches_active_sleep_without_pre_sleep_false_positives(
    text, expected
):
    from astrbot.core.companion.life import _is_sleeping_text

    assert _is_sleeping_text(text) is expected
