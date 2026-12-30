"""Regression tests for daily_actions_count / private_actions_count rollover in life.py."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.companion.life import (
    _PRIVATE_STATE_KEY,
    _STATE_KEY,
    _load,
    _refresh_stale_life_state_on_silent,
    _write,
    execute_life_action,
    load_life_wake_inputs,
)
from astrbot.core.db.sqlite import SQLiteDatabase

SHANGHAI = timezone(timedelta(hours=8))
OWNER_DOMAIN = '["onebot","bot","42","cat","FriendMessage","123"]'
GROUP_DOMAIN = '["onebot","bot","42","cat","GroupMessage","456"]'
DAY1_EVENING = datetime(2026, 12, 24, 19, 30, 56, tzinfo=SHANGHAI)
DAY2_MORNING = datetime(2026, 12, 25, 7, 54, 42, tzinfo=SHANGHAI)
DAY2_LATER = datetime(2026, 12, 25, 9, 10, 0, tzinfo=SHANGHAI)


@pytest_asyncio.fixture
async def make_context(tmp_path):
    databases = []

    async def make(name, *, limit=6):
        database = SQLiteDatabase(str(tmp_path / f"{name}.db"))
        databases.append(database)
        await database.initialize()
        return SimpleNamespace(
            persona_id="cat",
            companion=SimpleNamespace(
                database=database,
                domain=lambda event: GROUP_DOMAIN,
                journal=SimpleNamespace(
                    find_owner_diary_domains=AsyncMock(return_value=[OWNER_DOMAIN])
                ),
            ),
            sources=SimpleNamespace(database=database),
            companion_configuration={
                "proactive": {
                    "enabled": True,
                    "life_enabled": True,
                    "life_provider_id": "test-provider",
                    "life_daily_action_limit": limit,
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
                    get_mood_state=AsyncMock(return_value={"energy": 0.6}),
                ),
            ),
        )

    yield make
    for database in databases:
        await database.engine.dispose()


async def _seed_day1_states(db, *, public_count=6, private_count=0):
    pub_ts = DAY1_EVENING.timestamp()
    pub_iso = DAY1_EVENING.isoformat()
    priv_iso = DAY1_EVENING.isoformat()
    async with db.get_db() as session:
        _write(
            session,
            _STATE_KEY,
            None,
            {
                "day": "2026-12-24",
                "daily_actions_count": public_count,
                "energy": 26,
                "current_activity": "窝在沙发上休息",
                "activity_started_at": pub_iso,
                "location": "客厅",
                "outfit": "毛衣",
                "mood": "惬意",
                "scene_note": "",
                "updated_at": pub_iso,
                "autonomous_fields": {
                    "current_activity": pub_ts,
                    "activity_started_at": pub_ts,
                    "location": pub_ts,
                    "outfit": pub_ts,
                    "mood": pub_ts,
                    "energy": pub_ts,
                },
            },
            pub_ts,
        )
        _write(
            session,
            _PRIVATE_STATE_KEY,
            None,
            {
                "day": "2026-12-24",
                "daily_actions_count": public_count + private_count,
                "private_actions_count": private_count,
                "energy": 68,
                "current_activity": "靠在床头看书",
                "activity_started_at": priv_iso,
                "location": "卧室",
                "outfit": "家居服",
                "mood": "安心",
                "scene_note": "",
                "updated_at": priv_iso,
                "field_stamps": {
                    "current_activity": pub_ts,
                    "activity_started_at": pub_ts,
                    "location": pub_ts,
                    "outfit": pub_ts,
                    "mood": pub_ts,
                },
            },
            pub_ts,
        )
        await session.commit()


@pytest.mark.asyncio
async def test_private_silent_refresh_rollover_resets_counts_when_public_is_stale(
    make_context,
):
    """Reproduce rev=160 -> rev=161: public still on day 1 with daily=6, private silent refresh on day 2."""
    context = await make_context("priv-rollover", limit=6)
    db = context.companion.database
    await _seed_day1_states(db, public_count=6, private_count=0)

    state = await _refresh_stale_life_state_on_silent(
        db,
        {
            "current_activity": "早起伸懒腰准备洗漱",
            "location": "卧室",
            "mood": "清醒",
        },
        now=DAY2_MORNING,
        stamp=DAY2_MORNING.isoformat(),
        day="2026-12-25",
        private_plan=True,
        initial_state=None,
        context=context,
    )

    assert state["day"] == "2026-12-25"
    assert state["daily_actions_count"] == 0

    async with db.get_db() as session:
        _, priv_saved = await _load(session, _PRIVATE_STATE_KEY)
        _, pub_saved = await _load(session, _STATE_KEY)

    assert priv_saved["day"] == "2026-12-25"
    assert priv_saved["daily_actions_count"] == 0
    assert priv_saved["private_actions_count"] == 0
    assert pub_saved["day"] == "2026-12-24"
    assert pub_saved["daily_actions_count"] == 6

    # Enabling life_daily_action_limit > 0 must NOT falsely lock out day 2.
    public_ctx, _ = await load_life_wake_inputs(context, now=DAY2_LATER)
    assert public_ctx["remaining_life_actions"] == 6

    result = await execute_life_action(
        context,
        {
            "action": "live_activity",
            "life_state": {
                "current_activity": "泡一杯热牛奶",
                "location": "厨房",
                "mood": "轻快",
            },
        },
        now=DAY2_LATER,
        private_plan=True,
    )
    assert result["outcome"] == "live_activity"
    assert result["entry"] is not None
    assert result["entry"]["outcome"] == "completed"


@pytest.mark.asyncio
async def test_public_silent_refresh_rollover_resets_daily_actions_count(
    make_context,
):
    """Public silent refresh across midnight must also reset stale daily_actions_count."""
    context = await make_context("pub-rollover", limit=6)
    db = context.companion.database
    await _seed_day1_states(db, public_count=6, private_count=0)

    state = await _refresh_stale_life_state_on_silent(
        db,
        {
            "current_activity": "早上拉开窗帘看天气",
            "location": "客厅",
            "mood": "精神不错",
        },
        now=DAY2_MORNING,
        stamp=DAY2_MORNING.isoformat(),
        day="2026-12-25",
        private_plan=False,
        initial_state=None,
        context=context,
    )

    assert state["day"] == "2026-12-25"
    assert state["daily_actions_count"] == 0

    async with db.get_db() as session:
        _, pub_saved = await _load(session, _STATE_KEY)
    assert pub_saved["day"] == "2026-12-25"
    assert pub_saved["daily_actions_count"] == 0


@pytest.mark.asyncio
async def test_same_day_private_silent_refresh_preserves_real_private_actions_count(
    make_context,
):
    """Same-day silent refresh must keep accumulated real private and public counts intact."""
    context = await make_context("same-day-preserve", limit=6)
    db = context.companion.database
    await _seed_day1_states(db, public_count=2, private_count=3)

    # Advance clock past activity staleness but remain on the same calendar day.
    same_day_later = datetime(2026, 12, 24, 22, 45, 0, tzinfo=SHANGHAI)
    state = await _refresh_stale_life_state_on_silent(
        db,
        {
            "current_activity": "整理书桌准备睡前发呆",
            "location": "书房",
            "mood": "平静",
        },
        now=same_day_later,
        stamp=same_day_later.isoformat(),
        day="2026-12-24",
        private_plan=True,
        initial_state=None,
        context=context,
    )

    assert state["day"] == "2026-12-24"
    assert state["daily_actions_count"] == 5

    async with db.get_db() as session:
        _, priv_saved = await _load(session, _PRIVATE_STATE_KEY)
    assert priv_saved["day"] == "2026-12-24"
    assert priv_saved["daily_actions_count"] == 5
    assert priv_saved["private_actions_count"] == 3

    public_ctx, _ = await load_life_wake_inputs(context, now=same_day_later)
    assert public_ctx["remaining_life_actions"] == 1
