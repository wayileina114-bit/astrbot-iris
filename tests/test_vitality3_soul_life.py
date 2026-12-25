"""Deterministic contracts for Living Vitality 3.0 Soul and life state."""

import json
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock

import pytest

from astrbot.core import companion_hooks
from astrbot.core.astr_main_agent import _wire_nextgen_turn_seams
from astrbot.core.companion import life
from astrbot.core.companion.soul import SoulService, SoulStateStore
from astrbot.core.companion.soul.mood_physics import (
    MoodVector,
    format_activity_age,
    mood_activity_bias,
)
from astrbot.core.platform import MessageType
from astrbot.core.provider.entities import ProviderRequest

OWNER = "12345"
PERSONA = "vitality-cat"
NOW = datetime(2030, 1, 15, 14, tzinfo=UTC)
NOW_TS = NOW.timestamp()


@pytest.fixture
def soul(tmp_path):
    store = SoulStateStore(tmp_path / "soul.sqlite3")
    try:
        yield SoulService(store=store)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_vitality_event_decays_then_clamps_and_is_applied_only_once(soul):
    previous = MoodVector(
        warmth=0.25,
        energy=0.95,
        curiosity=0.98,
        pout_level=0.06,
        owner_fatigue_est=0.45,
        last_updated_ts=NOW_TS - 3600,
        last_owner_msg_ts=NOW_TS - 7200,
    )
    await soul.store.save_mood_state({"persona_id": PERSONA, **previous.to_dict()})

    deltas = {
        "warmth": 0.9,
        "energy": -0.9,
        "curiosity": 0.9,
        "pout_level": -0.9,
        "owner_fatigue_est": 0.04,
    }
    updated = await soul.apply_vitality_event(
        PERSONA, "drawing-1", "create_art", deltas, now_ts=NOW_TS
    )

    assert updated["warmth"] == pytest.approx(
        0.65 + (0.25 - 0.65) * math.exp(-0.5) + 0.1
    )
    assert updated["energy"] == pytest.approx(
        0.65 + (0.95 - 0.65) * math.exp(-0.25) - 0.1
    )
    assert updated["curiosity"] == 1.0
    assert updated["pout_level"] == 0.0
    assert updated["owner_fatigue_est"] == pytest.approx(0.45 * math.exp(-0.5) + 0.04)
    assert all(0.0 <= updated[axis] <= 1.0 for axis in deltas)
    assert updated["last_updated_ts"] == NOW_TS
    assert updated["last_owner_msg_ts"] == previous.last_owner_msg_ts
    assert await soul.store.get_mood_state(PERSONA) == updated

    history = await soul.store.get_mood_history(PERSONA)
    assert len(history) == 2
    replayed = await soul.apply_vitality_event(
        PERSONA, "drawing-1", "create_art", deltas, now_ts=NOW_TS + 1800
    )
    assert replayed == updated
    assert await soul.store.get_mood_state(PERSONA) == updated
    assert await soul.store.get_mood_history(PERSONA) == history


def test_mood_activity_bias_is_bounded_and_shifts_relative_preferences():
    active = MoodVector(warmth=1.0, energy=1.0, curiosity=1.0, pout_level=0.0)
    quiet = {"warmth": 0.0, "energy": 0.0, "curiosity": 0.0, "pout_level": 1.0}
    actions = (
        "explore_web",
        "explore_pixiv",
        "create_art",
        "rest",
        "speak",
        "reach_out",
    )
    active_bias = {action: mood_activity_bias(active, action) for action in actions}
    quiet_bias = {action: mood_activity_bias(quiet, action) for action in actions}
    assert all(
        0.8 <= bias <= 1.2 for bias in (*active_bias.values(), *quiet_bias.values())
    )
    for action in ("explore_web", "explore_pixiv", "create_art"):
        assert active_bias[action] > active_bias["rest"]
        assert quiet_bias[action] < quiet_bias["rest"]
    assert active_bias["reach_out"] > quiet_bias["reach_out"]
    assert mood_activity_bias(None, "rest") == 1.0


@pytest.mark.parametrize(
    ("started_at", "expected"),
    [
        (NOW_TS - 299, "刚开始"),
        (NOW_TS - 42 * 60, "约 40 分钟"),
        (None, None),
        (NOW_TS + 1, None),
    ],
    ids=["just-started", "rounded-age", "missing", "future"],
)
def test_format_activity_age(started_at, expected):
    assert format_activity_age(started_at, NOW_TS) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("age_seconds", "weather_hint"),
    [(25 * 60, "小雨"), (60 * 60, "小雨"), (60 * 60 + 1, None)],
    ids=["fresh", "one-hour-old", "stale"],
)
async def test_owner_activity_card_uses_only_fresh_location_free_weather(
    monkeypatch, age_seconds, weather_hint
):
    snapshot = {
        "observed_at": (NOW - timedelta(seconds=age_seconds)).isoformat(),
        "summary": "小雨，PRIVATE_CITY",
        "city": "PRIVATE_CITY",
        "latitude": 27.83,
        "longitude": 112.94,
    }
    database = SimpleNamespace(
        get_preference=AsyncMock(return_value=SimpleNamespace(value=snapshot))
    )
    monkeypatch.setattr(
        life,
        "read_life_state",
        AsyncMock(
            return_value={
                "current_activity": "画画",
                "activity_started_at": (NOW - timedelta(minutes=42)).isoformat(),
            }
        ),
    )
    fetch = AsyncMock(
        side_effect=AssertionError("Activity card must never fetch weather")
    )
    monkeypatch.setattr(life, "_fetch_weather", fetch)

    card = await life.read_owner_activity_card(database, now=NOW)

    expected = {
        "sky_phase": "午后",
        "current_activity": "画画",
        "activity_age": "约 40 分钟",
    }
    if weather_hint is not None:
        expected["weather_hint"] = weather_hint
    assert card == expected
    database.get_preference.assert_awaited_once_with(
        "global", "global", "companion_life_weather"
    )
    fetch.assert_not_called()


@pytest.fixture
def chat_event():
    def make_event(sender, group, platform="test", qzone_run=None):
        return SimpleNamespace(
            unified_msg_origin="test-window",
            message_obj=SimpleNamespace(group_id=group, raw_message={
                "post_type": "message",
                "message_type": "group" if group else "private",
                "sub_type": "normal" if group else "friend",
                "user_id": int(sender),
                "self_id": 67890,
            }),
            message_str="hello",
            get_message_str=lambda: "hello",
            get_message_type=lambda: (
                MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
            ),
            get_group_id=lambda: group,
            is_private_chat=lambda: not group,
            get_sender_id=lambda: sender,
            get_platform_name=lambda: platform,
            get_platform_id=lambda: "qq-main",
            get_self_id=lambda: "67890",
            get_extra={"_qzone_automation_run": qzone_run}.get,
        )

    return make_event


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "group", "platform", "qzone_run", "owner_dm"),
    [
        (OWNER, "", "aiocqhttp", None, True),
        (OWNER, "group", "aiocqhttp", None, False),
        ("54321", "", "aiocqhttp", None, False),
        (OWNER, "", "qzone", None, False),
        (OWNER, "", "aiocqhttp", object(), False),
    ],
    ids=[
        "owner-dm",
        "owner-in-group",
        "non-owner-dm",
        "qzone-platform",
        "qzone-automation",
    ],
)
async def test_owner_living_hook_isolates_private_soul_and_card(
    monkeypatch, chat_event, sender, group, platform, qzone_run, owner_dm
):
    card = AsyncMock(return_value={"current_activity": "PRIVATE_CARD"})
    monkeypatch.setattr(companion_hooks, "read_owner_activity_card", card)
    brief = AsyncMock(
        return_value={
            "scope_tag": "owner_private",
            "desk_inbox": [{"title": "PRIVATE_SOUL"}],
            "dreams": [{"title": "PRIVATE_DREAM"}],
        }
    )
    database = object()
    context = Mock(
        companion_configuration={"identity": {"owner_ids": [OWNER]}},
        companion=SimpleNamespace(database=database, journal=chat_journal()),
        get_config=lambda _: {"timezone": "UTC"},
    )
    # Track access to the whole Soul service, including any future mood reader.
    soul_access = PropertyMock(
        return_value=SimpleNamespace(
            owner_private_living_brief=brief,
            get_frozen_digest=AsyncMock(return_value=None),
            store=SimpleNamespace(get_mood_state=AsyncMock(return_value=None)),
            mood=SimpleNamespace(on_owner_message=AsyncMock()),
        )
    )
    monkeypatch.setattr(type(context), "companion_soul", soul_access, raising=False)
    event = chat_event(sender, group, platform, qzone_run)
    request = ProviderRequest(
        prompt="hello", conversation=SimpleNamespace(persona_id=PERSONA)
    )

    hooks = companion_hooks.CompanionHooks(context)
    part = await hooks._owner_living_part(event, request)

    if owner_dm:
        assert part is None
        soul_access.assert_not_called()
        brief.assert_not_awaited()
        card.assert_not_awaited()
        cache = hooks.owner_living_cache
        (refresh,) = cache._tasks
        await refresh

        part = await hooks._owner_living_part(event, request)

        assert part is not None
        assert not cache._tasks
        assert soul_access.call_count == 3  # Mood observation and both preview lookups.
        brief.assert_awaited_once_with(PERSONA)
        card.assert_awaited_once()
        assert card.await_args.args == (database,)
        assert part.text.splitlines() == [
            "[主人私聊近况（参考资料）]",
            "此刻在做：PRIVATE_CARD",
            "书桌留有一则：PRIVATE_SOUL",
        ]
        assert part.model_dump_for_context()["_no_save"] is True
    else:
        soul_access.assert_not_called()
        brief.assert_not_called()
        card.assert_not_called()
        assert part is None
    await hooks.close()


def chat_journal():
    def domain(event):
        return json.dumps(
            [event.get_platform_name(), event.get_platform_id(), event.get_self_id(),
             PERSONA, MessageType.FRIEND_MESSAGE.value, event.get_sender_id()],
            separators=(",", ":"),
        )

    return SimpleNamespace(
        is_diary_owner=lambda event: (
            event.get_platform_name() == "aiocqhttp"
            and event.is_private_chat() and event.get_sender_id() == OWNER
        ),
        authority=SimpleNamespace(domain=domain),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "group", "expected_scope"),
    [
        (OWNER, "", "owner_private"),
        (OWNER, "group", "public_group"),
        ("54321", "", "public_group"),
    ],
    ids=["owner-dm", "owner-in-group", "non-owner-dm"],
)
async def test_chat_mood_reads_and_prompt_content_follow_owner_scope(
    chat_event, sender, group, expected_scope
):
    digest = AsyncMock(
        side_effect=lambda **kwargs: (
            {"digest_text": "PRIVATE_DIGEST"}
            if kwargs["viewer_scope"] == "owner_private"
            else None
        )
    )
    mood = AsyncMock(return_value={"energy": 0.12345})
    tail = AsyncMock(return_value="PRIVATE_MOOD_TAIL")
    soul = SimpleNamespace(
        get_frozen_digest=digest,
        mood=SimpleNamespace(on_owner_message=mood),
        render_dynamic_tail=tail,
        store=SimpleNamespace(
            list_desk_inbox=AsyncMock(return_value=[]),
            get_ambient_state=AsyncMock(return_value=[]),
            list_active_obsessions=AsyncMock(return_value=[]),
        ),
        aesthetics=SimpleNamespace(prompt_genes=AsyncMock(return_value=[])),
        radar=SimpleNamespace(ingest_group_moment=AsyncMock()),
    )
    context = SimpleNamespace(
        companion_configuration={"identity": {"owner_ids": [OWNER]}},
        companion=SimpleNamespace(journal=chat_journal()),
        companion_soul=soul,
        companion_telemetry=Mock(),
    )
    request = ProviderRequest(
        prompt="hello", conversation=SimpleNamespace(persona_id=PERSONA)
    )

    await _wire_nextgen_turn_seams(chat_event(sender, group, "aiocqhttp"), request, context)

    context.companion_telemetry.record_turn.assert_called_once()
    assert context.companion_telemetry.record_turn.call_args.args[0]["realm_kind"] == (
        "private" if expected_scope == "owner_private" else "group"
    )
    if group:
        digest.assert_awaited_once_with(
            persona_id=PERSONA, domain="test-window", viewer_scope="public_group"
        )
    else:
        digest.assert_not_called()
    rendered = "\n".join(
        [
            request.system_prompt,
            *(part.text for part in request.extra_user_content_parts),
        ]
    )
    mood.assert_not_called()
    tail.assert_not_called()
    soul.store.list_desk_inbox.assert_not_called()
    soul.store.get_ambient_state.assert_not_called()
    assert "PRIVATE_MOOD_TAIL" not in rendered
    assert "PRIVATE_DIGEST" not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["public_group", "public_life", "unknown"])
async def test_whatif_public_scope_never_reads_owner_mood(soul, monkeypatch, scope):
    private_mood = MoodVector(warmth=0.123456, energy=0.012345, last_updated_ts=NOW_TS)
    await soul.store.save_mood_state({"persona_id": PERSONA, **private_mood.to_dict()})
    statements = []
    readonly_connection = soul.store.readonly_connection

    def traced_connection():
        connection = readonly_connection()
        assert connection is not None
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(soul.store, "readonly_connection", traced_connection)
    live_mood = AsyncMock(wraps=soul.store.get_mood_state)
    monkeypatch.setattr(soul.store, "get_mood_state", live_mood)
    params = {"message": "hello", "now_ts": NOW_TS}

    owner = await soul.whatif_simulate(
        persona_id=PERSONA, scope="owner_private", **params
    )
    assert owner["predicted_mood"]["warmth"] == pytest.approx(
        private_mood.warmth + 0.005
    )
    assert any("mood_state" in sql.lower() for sql in statements)
    statements.clear()
    live_mood.reset_mock()

    public = await soul.whatif_simulate(persona_id=PERSONA, scope=scope, **params)

    live_mood.assert_not_called()
    assert not any(
        "mood_state" in sql.lower() or "mood_history" in sql.lower()
        for sql in statements
    )
    if scope == "unknown":
        assert public["allowed"] is False
        assert "predicted_mood" not in public
    else:
        assert public["firewall"]["decision"] == "public_only"
        assert all(
            node["scope_tag"] != "owner_private" for node in public["activated_nodes"]
        )
        assert public["dynamic_tail"] == ""
        assert public["predicted_mood"]["warmth"] == pytest.approx(
            MoodVector().warmth + 0.005
        )
