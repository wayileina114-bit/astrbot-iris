import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrbot.core import companion_hooks
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.soul.afterglow import (
    AFTERGLOW_TTL,
    AfterglowStore,
    extract_afterglow_cue,
    is_dismissal_text,
    is_topic_closed_text,
)
from astrbot.core.companion.soul.living_snapshot import (
    LivingSnapshot,
    OwnerLivingSnapshotCache,
    OwnerScope,
    compose_vitality_cue,
)
from astrbot.core.companion.soul.memory_echoes import (
    EchoCandidate,
    EchoExposureTracker,
    build_echo_candidates,
    select_echo_candidate,
)
from astrbot.core.companion.soul.vitality_events import (
    ALLOWED_FACT_KINDS,
    LifeFact,
    VitalityEventStore,
)
from astrbot.core.provider.entities import LLMResponse, ProviderRequest

DAY = 86400
NOW = 1_800_000_000.0
LOCAL_DATE = "2027-01-15"
OWNER = OwnerScope("instance", "qq", "12345", 1)
PERSONA = "cat"
SCOPE = OWNER.scope_key


def record(
    store,
    turn_id,
    text,
    *,
    now=NOW,
    scope=SCOPE,
    persona=PERSONA,
    tone="",
    reply="好的。",
    ttl=AFTERGLOW_TTL,
):
    return store.record_turn_afterglow(
        scope,
        persona,
        source_turn_id=turn_id,
        source_revision="rev-1",
        user_text=text,
        reply_text=reply,
        cat_tone=tone,
        now_ts=now,
        ttl_seconds=ttl,
    )


def echo(ref_id="art", **changes):
    return replace(
        EchoCandidate(
            ref_id,
            SCOPE,
            PERSONA,
            "2027-01-12",
            ("画画", "drawing"),
            "完成了一幅画",
            "life_fact",
            NOW - 3 * DAY,
        ),
        **changes,
    )


def select(candidates, tracker, *, now=NOW, local_date=LOCAL_DATE, text="继续画画吗"):
    return select_echo_candidate(
        candidates,
        current_text=text,
        now_ts=now,
        local_date=local_date,
        scope_key=SCOPE,
        persona_id=PERSONA,
        tracker=tracker,
    )


def test_duplicate_turn_cannot_replace_or_resurrect_cue(tmp_path):
    store = AfterglowStore(tmp_path / "space # and 中文" / "state.db")
    cue = record(store, "1", "下次再聊这幅画")
    assert cue.status == "eligible"
    assert cue.source_revision == "rev-1"
    assert record(store, "1", "下次再聊音乐", now=NOW + 1) is None
    assert store.list_active(SCOPE, PERSONA, now_ts=NOW + 1) == [cue]
    assert store.dismiss_cue(SCOPE, PERSONA, cue.cue_id) == 1
    assert record(store, "1", "下次再聊这幅画", now=NOW + 2) is None
    assert store.list_active(SCOPE, PERSONA, now_ts=NOW + 2) == []


def test_explicit_switch_closure_and_dismissal(tmp_path):
    store = AfterglowStore(tmp_path / "state.db")
    first = record(store, "draw", "下次再聊画画")
    second = record(store, "switch", "换个话题，下次再聊音乐", now=NOW + 1)
    assert first.topic_key != second.topic_key
    assert store.list_active(SCOPE, PERSONA, now_ts=NOW + 1) == [second]
    assert is_topic_closed_text("这个话题结束了")
    assert record(store, "close", "这个话题结束了", now=NOW + 2, tone="playful") is None
    assert store.list_active(SCOPE, PERSONA, now_ts=NOW + 2) == []
    followup = record(store, "follow-up", "下次提醒我浇花", now=NOW + 3)
    assert followup.kind == "owner_followup"
    assert is_dismissal_text("别提了")
    assert record(store, "dismiss", "别提了", now=NOW + 4, reply="下次再聊") is None
    assert store.list_active(SCOPE, PERSONA, now_ts=NOW + 4) == []
    assert record(store, "late", "明天再聊音乐", now=NOW + 3.5) is None


def test_scope_persona_isolation_and_topic_resolution(tmp_path):
    store = AfterglowStore(tmp_path / "state.db")
    first = record(store, "same", "下次再聊这幅画")
    second = record(store, "same", "下次再聊这幅画", scope="other-owner")
    other_persona = record(store, "same", "下次再聊这幅画", persona="other-cat")
    assert first.topic_key == second.topic_key == other_persona.topic_key
    assert store.dismiss_cue("other-owner", PERSONA, first.cue_id) == 0
    assert store.resolve_topic(SCOPE, PERSONA, first.topic_key) == 1
    assert store.list_active(SCOPE, PERSONA, now_ts=NOW) == []
    assert store.list_active("other-owner", PERSONA, now_ts=NOW) == [second]
    assert store.list_active(SCOPE, "other-cat", now_ts=NOW) == [other_persona]
    assert store.revoke_scope("other-owner", PERSONA) == 1
    assert store.list_active("other-owner", PERSONA, now_ts=NOW) == []


def test_two_active_cues_and_ttl(tmp_path):
    store = AfterglowStore(tmp_path / "state.db")
    assert record(store, "invalid", "下次再聊画画", ttl=AFTERGLOW_TTL + 1) is None
    old = record(store, "old", "下次再聊画画")
    newer = record(store, "newer", "下次再聊音乐", now=NOW + 1)
    newest = record(store, "newest", "下次再聊便签", now=NOW + 2, ttl=60)
    assert store.list_active(SCOPE, PERSONA, now_ts=NOW + 2) == [newest, newer]
    assert store.list_active(SCOPE, PERSONA, now_ts=newest.expires_at) == [newer]
    assert store.list_active(SCOPE, PERSONA, now_ts=newer.expires_at) == []
    assert old.expires_at - old.created_at == DAY


def test_cat_tone_fallback_is_bounded_and_cat_side_only():
    inputs = {"user_text": "我今天很累", "reply_text": "收到", "now_ts": NOW}
    assert extract_afterglow_cue(**inputs) is None
    assert extract_afterglow_cue(**inputs, cat_tone="主人心情不好") is None
    assert (
        extract_afterglow_cue(user_text="明天再见", reply_text="好的", now_ts=NOW)
        is None
    )
    cue = extract_afterglow_cue(**inputs, cat_tone="playful")
    assert (cue.kind, cue.cat_tone) == ("cat_tone", "俏皮")
    assert "小猫" in cue.safe_hint and inputs["user_text"] not in cue.safe_hint


def test_echo_window_uses_only_committed_fact_kinds_and_fixed_labels(tmp_path):
    path = tmp_path / "state.db"
    store = VitalityEventStore(path)
    options = {"scope_key": SCOPE, "persona_id": PERSONA, "now_ts": NOW}
    assert build_echo_candidates(store, **options) == []
    assert not path.exists()
    for ref, kind, age, persona in (
        ("fresh", "drawing_done", 2 * DAY - 1, PERSONA),
        ("edge-new", "desk_ritual", 2 * DAY, PERSONA),
        ("draw", "drawing_done", 3 * DAY, PERSONA),
        ("dream", "dream_saved", 4 * DAY, PERSONA),
        ("edge-old", "music_played", 30 * DAY, PERSONA),
        ("old", "desk_note", 30 * DAY + 1, PERSONA),
        ("other-persona", "desk_note", 3 * DAY, "other-cat"),
    ):
        assert store.record_fact(
            LifeFact(ref, persona, NOW - age, kind, ref, "未核实的日记段落")
        )
    assert "desk_ritual" in ALLOWED_FACT_KINDS
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE diary (text TEXT)")
        conn.execute("INSERT INTO diary VALUES ('一段想象中的日记')")
        conn.execute(
            "INSERT INTO life_facts VALUES (?, ?, ?, ?, ?, ?)",
            (
                "prose",
                PERSONA,
                NOW - 3 * DAY,
                "diary_prose",
                "prose",
                "一段未核实的日记",
            ),
        )
        conn.commit()
        conn.execute(
            "INSERT INTO life_facts VALUES (?, ?, ?, ?, ?, ?)",
            ("uncommitted", PERSONA, NOW - 3 * DAY, "desk_ritual", "pending", "未提交"),
        )
        candidates = build_echo_candidates(store, **options)
    assert [item.ref_id for item in candidates] == ["edge-new", "draw", "edge-old"]
    assert [
        item.ref_id for item in build_echo_candidates(store, **options, limit=1)
    ] == ["edge-new"]
    assert all(
        item.provenance == "life_fact" and "日记" not in item.fact_label
        for item in candidates
    )


def test_afterglow_takes_priority_and_total_cue_budget(tmp_path):
    cue = record(AfterglowStore(tmp_path / "state.db"), "1", "下次提醒我画画")
    tracker = EchoExposureTracker()
    snapshot = LivingSnapshot(
        OWNER, 1, updated_at_ts=NOW, afterglow_cues=(cue,), echo_candidates=(echo(),)
    )
    opts = {"current_text": "今天画画吗", "local_date": LOCAL_DATE, "tracker": tracker}
    assert compose_vitality_cue(snapshot, **opts) == cue.safe_hint
    assert compose_vitality_cue(snapshot, **opts, max_chars=7) == cue.safe_hint[:7]
    long_cue = replace(cue, safe_hint="猫" * 200)
    assert (
        len(
            compose_vitality_cue(
                replace(snapshot, afterglow_cues=(long_cue,)), **opts, max_chars=500
            )
        )
        == 120
    )
    assert compose_vitality_cue(snapshot, **{**opts, "current_text": "别提了"}) is None
    past = compose_vitality_cue(snapshot, now_ts=cue.expires_at, **opts)
    assert past == "过去记录：完成了一幅画。"
    assert compose_vitality_cue(snapshot, now_ts=cue.expires_at, **opts) is None


def test_revoke_source_immediately_suppresses_cue_in_already_cached_snapshot(tmp_path):
    cue = record(AfterglowStore(tmp_path / "state.db"), "turn-to-revoke", "下次再聊画画")
    cache = OwnerLivingSnapshotCache()
    assert cache.publish(OWNER, generation=1, updated_at_ts=NOW, afterglow_cues=(cue,))
    snapshot = cache.peek(OWNER, NOW)
    assert snapshot is not None
    assert compose_vitality_cue(snapshot, now_ts=NOW) == cue.safe_hint

    cache.revoke_source(SCOPE, PERSONA, cue.source_turn_id)

    assert snapshot.afterglow_cues == (cue,)
    assert compose_vitality_cue(snapshot, now_ts=NOW) is None


def test_echo_one_per_day_seven_day_ref_cooldown_and_isolation():
    tracker = EchoExposureTracker()
    first, second = echo("first"), echo("second")
    assert select([first], tracker) == first
    assert select([second], tracker) is None
    assert select([first], tracker, now=NOW + DAY, local_date="2027-01-16") is None
    assert (
        select([first, second], tracker, now=NOW + DAY, local_date="2027-01-16")
        == second
    )
    assert (
        select([first], tracker, now=NOW + 7 * DAY - 1, local_date="2027-01-22") is None
    )
    assert select([first], tracker, now=NOW + 7 * DAY, local_date="2027-01-22") == first
    assert tracker.reserve(
        scope_key="other",
        persona_id=PERSONA,
        ref_id="first",
        local_date="2027-01-22",
        now_ts=NOW + 7 * DAY,
    )


def test_echo_ranking_cutoff_dismissal_and_unready_tracker():
    first, second = echo("a"), echo("b")
    recent = echo("recent", created_at=NOW - 2 * DAY)
    assert select([second, first], EchoExposureTracker()) == first
    assert select([first, recent], EchoExposureTracker()) == recent
    assert select([first], EchoExposureTracker(ready=False)) is None
    assert select([first], None) is None
    assert select([first], EchoExposureTracker(), text="今天好") is None
    assert select([first], EchoExposureTracker(), text="别提了，之前画画的事") is None
    assert select([echo(scope_key="other")], EchoExposureTracker()) is None
    tracker = EchoExposureTracker()
    with tracker._lock:
        assert select([first], tracker) is None
    assert select([first], tracker) == first


def hooks_and_event(
    *,
    raw=None,
    sender=OWNER.principal_id,
    group="",
    platform="aiocqhttp",
    text="下次再聊画画",
):
    import json
    from astrbot.core.companion.authority import CompanionAuthority
    from astrbot.core.companion.diary import DiaryService
    from astrbot.core.platform.message_type import MessageType

    config = {"identity": {"owner_ids": [OWNER.principal_id]}}
    context = SimpleNamespace(
        companion_configuration=config,
        sources=SimpleNamespace(
            database=Mock(),
            _scope=lambda ev: json.dumps([
                ev.get_platform_name(),
                ev.get_platform_id(),
                ev.get_self_id(),
                ev.get_message_type().value,
                ev.get_group_id() or ev.get_sender_id(),
            ]),
        ),
        get_config=lambda: {},
    )
    authority = CompanionAuthority(context)
    context.companion = SimpleNamespace(
        journal=SimpleNamespace(
            authority=authority,
            is_diary_owner=lambda ev: DiaryService.is_diary_owner(
                SimpleNamespace(authority=authority), ev
            ),
        )
    )
    hooks = companion_hooks.CompanionHooks(context)
    extras = {"_companion_hook_owner": hooks, "_trace_persona_id": PERSONA}
    msg_type = MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
    event = SimpleNamespace(
        get_group_id=lambda: group,
        is_private_chat=lambda: not group,
        get_sender_id=lambda: sender,
        get_self_id=lambda: "67890",
        get_message_type=lambda: msg_type,
        get_platform_name=lambda: platform,
        get_platform_id=lambda: OWNER.adapter_id,
        get_extra=extras.get,
        set_extra=extras.__setitem__,
        get_message_str=lambda: text,
        message_obj=SimpleNamespace(
            message_id="turn-id", raw_message=raw, group_id=group or None
        ),
    )
    return hooks, event, extras


@pytest.mark.asyncio
async def test_owner_cold_start_does_not_suspend_and_refreshes_both_tracks(
    tmp_path, monkeypatch
):
    hooks, event, extras = hooks_and_event(
        raw={
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "user_id": OWNER.principal_id,
            "self_id": "67890",
        }
    )
    hooks.afterglow_store = AfterglowStore(tmp_path / "state.db")
    hooks.vitality_event_store = VitalityEventStore(tmp_path / "state.db")
    actual_now = companion_hooks.time()
    hooks.vitality_event_store.record_fact(
        LifeFact(
            "past",
            PERSONA,
            actual_now - 3 * DAY,
            "drawing_done",
            "drawing",
            "画画",
        )
    )
    monkeypatch.setattr(companion_hooks, "time", lambda: actual_now)
    request = ProviderRequest(
        prompt="hello", conversation=SimpleNamespace(persona_id=PERSONA)
    )
    # A coroutine that waits at any point yields instead of immediately returning.
    cold = hooks._owner_living_part(event, request)
    with pytest.raises(StopIteration) as result:
        cold.send(None)
    assert result.value.value is None
    scope, persona, _ = extras["_companion_living_binding"]
    assert persona == PERSONA
    assert hooks.owner_living_cache.peek(scope, actual_now) is None
    extras["_companion_prepared"] = PreparedCompanionInput(
        "test",
        "turn-id",
        (
            PreparedSource(
                "turn-id", "native-rev", OWNER.principal_id, (), "下次再聊画画"
            ),
        ),
    )
    response = LLMResponse(role="assistant", completion_text="好呀")
    try:
        hooks.completed(event, response)
        task = extras["_companion_afterglow_task"]
        await task
        active = hooks.afterglow_store.list_active(
            scope.scope_key, PERSONA, now_ts=actual_now
        )
        assert [cue.source_revision for cue in active] == ["native-rev"]
        data = await hooks._load_owner_living(PERSONA, "UTC", scope)
        assert data["afterglow_cues"] == tuple(active)
        assert [candidate.ref_id for candidate in data["echo_candidates"]] == ["past"]
        # Allow the background refresh to publish before exercising the hot path.
        async with asyncio.timeout(5):
            while hooks.owner_living_cache._tasks:
                await asyncio.gather(*tuple(hooks.owner_living_cache._tasks))
                # Completed futures can return synchronously before their discard callbacks run.
                await asyncio.sleep(0)
        monkeypatch.setattr(companion_hooks, "time", lambda: actual_now + 1)
        part = await hooks._owner_living_part(event, request)
        assert active[0].safe_hint in part.text and "过去记录" not in part.text
        del extras["_companion_afterglow_task"]
        extras["_companion_prepared"] = PreparedCompanionInput(
            "test",
            "next",
            (PreparedSource("next", "native-rev-2", OWNER.principal_id, (), "别提了"),),
        )
        hooks.completed(event, response)
        await extras["_companion_afterglow_task"]
        assert (
            hooks.afterglow_store.list_active(
                scope.scope_key, PERSONA, now_ts=actual_now + 1
            )
            == []
        )
    finally:
        await hooks.owner_living_cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_args",
    [
        {"raw": {"sub_type": "group"}},
        {"raw": SimpleNamespace(sub_type="other")},
        {"raw": {"sub_type": None}},
        pytest.param(
            {"raw": {"post_type": "message", "message_type": "private"}},
            id="onebot-private-missing-sub-type",
        ),
        {"sender": "54321"},
        {"group": "123"},
        {"platform": "qzone"},
    ],
)
async def test_unverified_events_never_peek_refresh_or_observe(event_args):
    hooks, event, extras = hooks_and_event(**event_args)
    hooks.owner_living_cache.peek = Mock()
    hooks.owner_living_cache.schedule_refresh = Mock()
    assert (
        await hooks._owner_living_part(event, ProviderRequest(prompt="hello")) is None
    )
    hooks.completed(event, LLMResponse(role="assistant", completion_text="好呀"))
    hooks.owner_living_cache.peek.assert_not_called()
    hooks.owner_living_cache.schedule_refresh.assert_not_called()
    assert "_companion_afterglow_task" not in extras
