import asyncio
import inspect
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrbot.core import companion_hooks
from astrbot.core.companion.soul.living_snapshot import (
    LivingSnapshot,
    OwnerLivingSnapshotCache,
    OwnerScope,
    render_owner_brief,
)
from astrbot.core.platform import MessageType
from astrbot.core.provider.entities import ProviderRequest

NOW = 1_800_000_000.0
OWNER = OwnerScope("test-instance", "test-adapter", "12345", 1)
PRIVATE_BRIEF = '{"dreams":[{"title":"PRIVATE_VITALITY35_CANARY"}]}'


@pytest.mark.asyncio
async def test_peek_is_synchronous_while_loader_is_blocked():
    cache = OwnerLivingSnapshotCache(refresh_timeout=60)
    loader_started = asyncio.Event()
    never_released = asyncio.Event()

    async def load():
        loader_started.set()
        await never_released.wait()

    try:
        assert cache.publish(
            OWNER, generation=1, soul_brief=PRIVATE_BRIEF, updated_at_ts=NOW
        )
        cache.schedule_refresh(OWNER, load)
        await asyncio.wait_for(loader_started.wait(), timeout=5)

        assert not inspect.iscoroutinefunction(cache.peek)
        snapshot = cache.peek(OWNER, NOW)
        assert isinstance(snapshot, LivingSnapshot)
        assert snapshot.soul_brief == PRIVATE_BRIEF
    finally:
        await cache.close()


def test_cold_start_peek_returns_none():
    cache = OwnerLivingSnapshotCache()
    assert cache.peek(OWNER, NOW) is None
    assert cache.activate(OWNER)
    assert cache.peek(OWNER, NOW) is None


def test_stale_generation_cannot_overwrite_snapshot():
    cache = OwnerLivingSnapshotCache()
    assert cache.publish(
        OWNER, generation=2, soul_brief=PRIVATE_BRIEF, updated_at_ts=NOW
    )
    snapshot = cache.peek(OWNER, NOW)
    assert snapshot is not None

    assert not cache.publish(
        OWNER, generation=1, soul_brief="STALE", updated_at_ts=NOW + 1
    )
    assert cache.peek(OWNER, NOW + 1) is snapshot


def test_invalidate_immediately_clears_snapshot():
    cache = OwnerLivingSnapshotCache()
    assert cache.publish(
        OWNER, generation=1, soul_brief=PRIVATE_BRIEF, updated_at_ts=NOW
    )
    assert cache.peek(OWNER, NOW) is not None

    cache.invalidate(OWNER)

    assert cache.peek(OWNER, NOW) is None


def test_owner_switch_immediately_clears_previous_snapshot():
    cache = OwnerLivingSnapshotCache()
    new_owner = replace(OWNER, principal_id="54321", config_generation=2)
    assert cache.publish(
        OWNER, generation=1, soul_brief=PRIVATE_BRIEF, updated_at_ts=NOW
    )
    assert cache.peek(OWNER, NOW) is not None

    assert cache.activate(new_owner)

    assert cache.peek(OWNER, NOW) is None
    assert cache.peek(new_owner, NOW) is None
    assert not cache.publish(
        OWNER, generation=2, soul_brief=PRIVATE_BRIEF, updated_at_ts=NOW
    )
    assert cache.publish(
        new_owner, generation=1, soul_brief="OWNER_B", updated_at_ts=NOW
    )
    snapshot = cache.peek(new_owner, NOW)
    assert snapshot is not None
    assert snapshot.soul_brief == "OWNER_B"
    assert cache.peek(OWNER, NOW) is None


@pytest.mark.parametrize(
    ("started_ts", "render_ts"),
    [(NOW - 1, NOW - 2), (NOW + 1, NOW)],
    ids=["clock-regression", "future-activity-start"],
)
def test_render_omits_activity_age_when_clock_precedes_start(started_ts, render_ts):
    snapshot = LivingSnapshot(
        OWNER,
        generation=1,
        activity_kind="reading",
        activity_started_ts=started_ts,
        updated_at_ts=NOW,
    )

    expected = "[主人私聊近况（参考资料）]\n此刻在做：reading"
    assert render_owner_brief(snapshot, now_ts=render_ts) == expected
    assert render_owner_brief(snapshot, now_ts=NOW + 2) == expected


def test_render_prefers_valid_rem_then_returns_to_desk_preview_at_expiry():
    snapshot = LivingSnapshot(
        OWNER, generation=1, digest_text="REM_CANARY", digest_valid_until=NOW,
        soul_brief='{"desk_inbox":[{"title":"DESK_CANARY"}]}',
    )

    assert render_owner_brief(snapshot, now_ts=NOW - 1).splitlines()[1:] == [
        "记忆余韵：REM_CANARY",
    ]
    assert render_owner_brief(snapshot, now_ts=NOW).splitlines()[1:] == [
        "书桌留有一则：DESK_CANARY",
    ]


@pytest.mark.parametrize("weather_age", [3600, 3601])
def test_render_omits_weather_at_and_beyond_ttl(weather_age):
    snapshot = LivingSnapshot(
        OWNER,
        generation=1,
        weather_label="晴",
        weather_observed_ts=NOW - weather_age,
        updated_at_ts=NOW,
    )

    assert render_owner_brief(snapshot, now_ts=NOW) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "group", "platform", "qzone_run"),
    [
        (OWNER.principal_id, "group", "aiocqhttp", None),
        ("54321", "", "aiocqhttp", None),
        (OWNER.principal_id, "", "qzone", None),
        (OWNER.principal_id, "", "aiocqhttp", "automation-run"),
    ],
    ids=["group", "non-owner", "qzone-platform", "qzone-automation"],
)
async def test_private_snapshot_canary_is_blocked(
    monkeypatch, sender, group, platform, qzone_run
):
    native_domain = json.dumps([
        "aiocqhttp", OWNER.adapter_id, "67890", "cat",
        MessageType.FRIEND_MESSAGE.value, OWNER.principal_id,
    ])
    journal = SimpleNamespace(
        is_diary_owner=lambda event: (
            event.get_platform_name() == "aiocqhttp" and event.is_private_chat()
            and event.get_sender_id() == OWNER.principal_id
        ),
        authority=SimpleNamespace(domain=lambda event: native_domain),
    )
    hooks = companion_hooks.CompanionHooks(Mock(
        companion_configuration={"identity": {"owner_ids": [OWNER.principal_id]}},
        companion=SimpleNamespace(journal=journal),
    ))
    monkeypatch.setattr(companion_hooks, "time", lambda: NOW)
    cache = hooks.owner_living_cache
    scope = replace(OWNER, instance_id=hooks._living_instance_id, native_domain=native_domain)
    assert cache.publish(
        scope, generation=1, soul_brief=PRIVATE_BRIEF, updated_at_ts=NOW,
        activity_kind=None, weather_label=None, afterglow_cues=(),
    )
    peek = Mock(wraps=cache.peek)
    refresh = Mock()
    monkeypatch.setattr(cache, "peek", peek)
    monkeypatch.setattr(cache, "schedule_refresh", refresh)
    event = Mock(
        **{
            "get_group_id.return_value": "",
            "is_private_chat.return_value": True,
            "get_sender_id.return_value": OWNER.principal_id,
            "get_platform_name.return_value": "aiocqhttp",
            "get_platform_id.return_value": OWNER.adapter_id,
            "get_extra.return_value": None,
            "get_self_id.return_value": "67890",
            "get_message_type.return_value": MessageType.FRIEND_MESSAGE,
        }
    )
    event.message_obj = SimpleNamespace(raw_message={
        "sub_type": "friend", "message_type": "private", "post_type": "message",
        "user_id": int(OWNER.principal_id), "self_id": 67890,
    })
    request = ProviderRequest(
        prompt="hello", conversation=SimpleNamespace(persona_id="cat")
    )

    part = await hooks._owner_living_part(event, request)
    assert part is not None
    assert part.text.splitlines() == [
        "[主人私聊近况（参考资料）]", "梦的余韵：PRIVATE_VITALITY35_CANARY",
    ]
    assert part.model_dump_for_context()["_no_save"] is True
    peek.assert_called_once_with(scope, NOW)
    peek.reset_mock()

    event.get_group_id.return_value = group
    event.is_private_chat.return_value = not group
    event.get_sender_id.return_value = sender
    event.get_platform_name.return_value = platform
    event.get_extra.side_effect = {"_qzone_automation_run": qzone_run}.get

    assert await hooks._owner_living_part(event, request) is None
    peek.assert_not_called()
    refresh.assert_not_called()
    await hooks.close()
