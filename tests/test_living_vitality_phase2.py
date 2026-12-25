"""Deterministic regressions for Phase 2 owner-private mood physics."""

import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio

from astrbot.core import companion_hooks
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.soul.living_snapshot import (
    LivingSnapshot,
    OwnerScope,
    compose_vitality_cue,
    render_owner_brief,
)
from astrbot.core.companion.soul.memory_echoes import (
    EchoExposureTracker,
    choose_care_echo,
    extract_short_term_care_candidate,
)
from astrbot.core.companion.soul.mood_physics import (
    MoodPhysicsEngine,
    MoodVector,
    classify_owner_affect,
)
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceManager

NOW = datetime(2026, 1, 15, 14).timestamp()
HOUR = 3600
REUNION_CAPS = {"warmth": 0.025, "curiosity": 0.020}


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("", {}),
        ("我不难过了", {}),
        ("别担心", {}),
        ("她说她难过", {}),
        ("书里写着开心", {}),
        ("我朋友说‘我很累’", {}),
        ("我朋友说我很累", {}),
        ("她说，我很难过", {}),
        ("小明：我很难过", {}),
        ("比如，我很难过", {}),
        ("他今天好累", {}),
        ("他今天，很累", {}),
        ("我朋友今天很累，觉得很困", {}),
        (
            "她很累，我今天其实挺期待",
            {"energy": 0.07, "curiosity": 0.04, "pout_level": -0.04},
        ),
        ("不是不开心", {}),
        ("假如我很累", {}),
        ("如果今天放假，我会很开心", {}),
        ("开玩笑说好难过", {}),
        ("我很难过吗？", {}),
        ("“我不”难过", {}),
        ("“我很累” \"I'm excited\" 「好难过」 '期待'", {}),
        ("“我很累；我今天其实挺期待", {}),
        ("我很累”", {}),
        ("> 我很累\n  > 我好开心", {}),
        ("```text\n我很累；我好开心\n```", {}),
        ("```text\n我很累；我好开心", {}),
        ("I'm not tired; I'm not unhappy", {}),
        ("I am just joking, I'm tired", {}),
        ("If I'm tired, I'm sad", {}),
        ("My friend said, I'm tired", {}),
        ("I am tired of this", {}),
        ("I am tireder than yesterday", {}),
        ("I finished school and took notes", {}),
        (
            "I'm excited about the news",
            {"energy": 0.07, "curiosity": 0.04, "pout_level": -0.04},
        ),
        (
            "I'm exhausted and tired",
            {"energy": -0.12, "owner_fatigue_est": 0.30, "warmth": 0.02},
        ),
        (
            "我今天有点难过",
            {"energy": -0.08, "owner_fatigue_est": 0.18, "warmth": 0.025},
        ),
        ("难过难过", {"energy": -0.08, "owner_fatigue_est": 0.18, "warmth": 0.025}),
        (
            "‘I’m so tired’; 我很开心",
            {"energy": 0.07, "curiosity": 0.04, "pout_level": -0.04},
        ),
        ("我现在真有点期待", {"energy": 0.07, "curiosity": 0.04, "pout_level": -0.04}),
        (
            "她很累；我今天其实挺期待",
            {"energy": 0.07, "curiosity": 0.04, "pout_level": -0.04},
        ),
        (
            "> 我很疲惫\n我今天有点难过",
            {"energy": -0.08, "owner_fatigue_est": 0.18, "warmth": 0.025},
        ),
        (
            "我很累；累，累，累！",
            {"energy": -0.12, "owner_fatigue_est": 0.30, "warmth": 0.02},
        ),
        ("累累累", {"energy": -0.12, "owner_fatigue_est": 0.30, "warmth": 0.02}),
    ],
)
def test_classify_current_owner_affect(message, expected):
    assert classify_owner_affect(message) == pytest.approx(expected)


@pytest.fixture
def mood_engine(tmp_path):
    store = SoulStateStore(tmp_path / "phase2.sqlite3")
    try:
        yield MoodPhysicsEngine(store)
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["", "“我很累”", "她说她难过", "不是不开心"])
async def test_neutral_content_agrees_with_owner_preview(mood_engine, message):
    await mood_engine.store.save_mood_state(
        {"persona_id": "cat", **MoodVector(last_updated_ts=NOW - 100).to_dict()}
    )
    neutral = await mood_engine.whatif_preview(
        persona_id="cat", message="你好", now_ts=NOW
    )
    preview = await mood_engine.whatif_preview(
        persona_id="cat", message=message, now_ts=NOW
    )
    assert preview["mood"] == neutral["mood"]
    observed = await mood_engine.on_owner_message(
        persona_id="cat", message_text=message, now_ts=NOW
    )
    assert {axis: observed[axis] for axis in preview["mood"]} == preview["mood"]


def test_reunion_bonus_rises_smoothly_to_existing_caps():
    update = MoodPhysicsEngine._owner_message_state
    baseline = update(None, "你好", NOW)
    gaps = (
        6 * HOUR - 60,
        6 * HOUR,
        6 * HOUR + 1,
        12 * HOUR,
        24 * HOUR,
        72 * HOUR,
        365 * 24 * HOUR,
    )
    previous = dict.fromkeys(REUNION_CAPS, 0.0)
    for gap in gaps:
        initial = MoodVector(last_owner_msg_ts=NOW - gap).to_dict()
        state = update(initial, "你好", NOW)
        assert state["last_owner_msg_ts"] == NOW
        factor = -math.expm1(-max(0, gap / HOUR - 6) / 12)
        for axis, cap in REUNION_CAPS.items():
            delta = state[axis] - baseline[axis]
            assert delta == pytest.approx(cap * factor)
            if gap <= 6 * HOUR:
                assert delta == 0
            else:
                assert previous[axis] < delta <= cap + 1e-15
            if gap == 6 * HOUR + 1:
                assert 0 < delta < 1e-6
            previous[axis] = delta


@pytest.mark.asyncio
@pytest.mark.parametrize("next_gap", [0, 1, 59, -1])
async def test_reunion_is_consumed_by_first_owner_turn(mood_engine, next_gap):
    store = mood_engine.store
    await store.save_mood_state(
        {"persona_id": "cat", **MoodVector(last_owner_msg_ts=NOW - 24 * HOUR).to_dict()}
    )
    first = await mood_engine.on_owner_message(
        persona_id="cat", message_text="你好", now_ts=NOW
    )
    await store.save_mood_state(
        {**first, "persona_id": "control", "last_owner_msg_ts": NOW - 59}
    )
    second = await mood_engine.on_owner_message(
        persona_id="cat", message_text="你好", now_ts=NOW + next_gap
    )
    # Curiosity has no rapid-turn correction and should receive only the contact delta.
    control = await mood_engine.on_owner_message(
        persona_id="control", message_text="你好", now_ts=NOW + next_gap
    )
    assert second["curiosity"] == control["curiosity"]
    assert second["last_owner_msg_ts"] == NOW + max(0, next_gap)
    assert (await store.get_mood_state("cat"))["last_owner_msg_ts"] == second[
        "last_owner_msg_ts"
    ]


@pytest.mark.parametrize("last_owner", [None, 0, math.nan, math.inf, NOW + 24 * HOUR])
def test_absent_or_future_owner_timestamp_does_not_earn_reunion(last_owner):
    update = MoodPhysicsEngine._owner_message_state
    initial = MoodVector(last_owner_msg_ts=last_owner).to_dict()
    current = update(initial, "你好", NOW)
    baseline = update(None, "你好", NOW)
    for axis in REUNION_CAPS:
        assert current[axis] == baseline[axis]
    expected_watermark = NOW + 24 * HOUR if last_owner == NOW + 24 * HOUR else NOW
    assert current["last_owner_msg_ts"] == expected_watermark


def test_clock_rollback_across_long_owner_gap_does_not_earn_reunion():
    update = MoodPhysicsEngine._owner_message_state
    initial = MoodVector(last_owner_msg_ts=NOW - 24 * HOUR, last_updated_ts=NOW + HOUR)
    current = update(initial.to_dict(), "你好", NOW)
    baseline = update(MoodVector(last_updated_ts=NOW + HOUR).to_dict(), "你好", NOW)
    for axis in REUNION_CAPS:
        assert current[axis] == baseline[axis]
    assert current["last_owner_msg_ts"] >= initial.last_owner_msg_ts
    assert current["last_updated_ts"] == initial.last_updated_ts


CARE_FRIDAY = datetime(2026, 1, 16, 14, tzinfo=timezone(timedelta(hours=8)))
CARE_MONDAY = CARE_FRIDAY + timedelta(days=3)
CARE_OWNER = "12345"
CARE_DOMAIN = json.dumps([
    "aiocqhttp", "adapter", "67890", "cat", MessageType.FRIEND_MESSAGE.value, CARE_OWNER,
])
CARE_SCOPE = OwnerScope("instance", "adapter", CARE_OWNER, 1, CARE_DOMAIN)


def _care_candidate(text):
    return extract_short_term_care_candidate(
        text, scope_key=CARE_SCOPE.scope_key, persona_id="cat", source_id="original",
        local_now=CARE_FRIDAY, config_generation=CARE_SCOPE.config_generation,
    )


@pytest_asyncio.fixture
async def care_turn(monkeypatch):
    sources = SourceManager(None)
    journal = SimpleNamespace(
        is_diary_owner=lambda event: event.get_sender_id() == CARE_OWNER,
        authority=SimpleNamespace(domain=lambda event: CARE_DOMAIN),
    )
    hooks = companion_hooks.CompanionHooks(SimpleNamespace(
        sources=sources, companion=SimpleNamespace(journal=journal),
        companion_configuration={"identity": {"owner_ids": [CARE_OWNER]}},
    ))
    monkeypatch.setattr(hooks.owner_living_cache, "schedule_refresh", Mock())
    request = ProviderRequest(prompt="hello", conversation=SimpleNamespace(persona_id="cat"))
    sequence = 0

    async def turn(text, when, *, sender=CARE_OWNER, group="", subtype="friend", recalled=False):
        nonlocal sequence
        sequence += 1
        identity = str(sequence)
        extras = {}
        event = Mock(
            get_extra=extras.get, set_extra=extras.__setitem__,
            get_group_id=lambda: group, get_sender_id=lambda: sender,
            get_platform_name=lambda: "aiocqhttp", get_platform_id=lambda: "adapter",
            get_self_id=lambda: "67890", get_message_str=lambda: text,
            get_message_type=lambda: MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE,
            message_obj=SimpleNamespace(message_id=identity, raw_message={
                "sub_type": subtype, "message_type": "private", "post_type": "message",
                "user_id": int(sender), "self_id": 67890,
            }),
        )
        prepared = PreparedCompanionInput(
            CARE_DOMAIN, identity, (PreparedSource(identity, "revision", sender, (), text),),
        )
        recall_notice = asyncio.Event()
        if recalled:
            recall_notice.set()
        monkeypatch.setattr(companion_hooks, "time", when.timestamp)
        part = await hooks._owner_living_part(
            event, request, local_zone=when.tzinfo, prepared=prepared, recalled=recall_notice,
        )
        return part, extras.get("_companion_living_binding")

    try:
        yield hooks, sources, turn
    finally:
        await hooks.close()
        assert not sources._recall_watches


@pytest.mark.asyncio
async def test_care_echo_owner_related_once_and_settles(care_turn):
    hooks, _, turn = care_turn
    first, (scope, _, _) = await turn("我周日考试", CARE_FRIDAY)
    assert first is None
    # A paraphrase of the same Sunday plan shares the original candidate and window.
    await turn("我明天有一场期末考", CARE_FRIDAY + timedelta(days=1))
    assert hooks.owner_living_cache.publish(
        scope, generation=1, updated_at_ts=CARE_MONDAY.timestamp(), activity_kind="整理书桌",
    )
    snapshot = hooks.owner_living_cache.peek(scope, CARE_MONDAY.timestamp())
    assert len(snapshot.echo_candidates) == 1
    assert snapshot.echo_candidates[0].created_at == CARE_FRIDAY.timestamp()

    part, _ = await turn("今天学校挺热闹的", CARE_MONDAY)
    assert part is not None
    assert part.text.splitlines() == [
        "[主人私聊近况（参考资料）]", "此刻在做：整理书桌",
        "主人之前提过考试。",
    ]
    assert part.model_dump_for_context()["_no_save"] is True
    part, _ = await turn("今天又聊到学校了", CARE_MONDAY + timedelta(seconds=1))
    assert part.text.splitlines() == ["[主人私聊近况（参考资料）]", "此刻在做：整理书桌"]
    part, _ = await turn("学校今天开门", CARE_MONDAY + timedelta(days=1))
    assert part is None


@pytest.mark.parametrize(("text", "age", "expected"), [
    ("我不参加考试了", 12, False),
    ("他说周日考试", 12, False),
    ("‘我明天考试’是台词", 12, False),
    ("开玩笑说明天答辩", 12, False),
    ("她要交付", 12, False),
    ("我最近头疼身体不舒服", 12, False),
    ("假如我明天考试", 12, False),
    ("我明天考试取消了", 12, False),
    ("我明天考试，但我最近头疼", 12, False),
    ("我最近要考试", 12 - 1 / 60, False),
    ("我最近要考试", 12, True),
    ("我最近要考试", 7 * 24 - 1 / 60, True),
    ("我最近要考试", 7 * 24, False),
    ("我周日考试，预计下午三点半考完", 49.5 - 1 / 60, False),
    ("我周日考试，预计下午三点半考完", 49.5, True),
    ("我周日考试，预计下午三点半考完", 49.5 + 48 - 1 / 60, True),
    ("我周日考试，预计下午三点半考完", 49.5 + 48, False),
    ("我今晚考试，预计晚上九点结束", 12 - 1 / 60, False),
    ("我今晚考试，预计晚上九点结束", 12, True),
])
def test_care_echo_filters_and_windows(text, age, expected):
    candidate = _care_candidate(text)
    if age == 12 and not expected:
        assert candidate is None
    when = CARE_FRIDAY + timedelta(hours=age)
    result = choose_care_echo(
        (candidate,) if candidate else (), current_text="今天聊到了学校", now_ts=when.timestamp(),
        scope_key=CARE_SCOPE.scope_key, persona_id="cat",
    )
    assert (result is not None) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("closure", [None, "考完了", "结束了", "别提了", "别提这个", "我不参加考试了"])
async def test_care_echo_yields_without_consuming(care_turn, closure):
    _, _, turn = care_turn
    await turn("我周日考试", CARE_FRIDAY)
    for text in (
        'Traceback (most recent call last):\n  File "学校.py"\nValueError: invalid',
        "Error: 学校服务启动失败", "Exception 学校服务挂了", "/学校", "紧急排障，学校系统宕机",
        "请立即重启学校服务", "今天吃了什么",
    ):
        part, _ = await turn(text, CARE_MONDAY)
        assert part is None
    if closure is not None:
        part, _ = await turn(closure, CARE_MONDAY)
        assert part is None
    part, _ = await turn("学校今天很热闹", CARE_MONDAY)
    assert (part is not None) is (closure is None)
    if part is not None:
        assert "主人之前提过考试" in part.text
    part, _ = await turn("又聊到学校了", CARE_MONDAY + timedelta(seconds=1))
    assert part is None


@pytest.mark.asyncio
@pytest.mark.parametrize("untrusted", [
    {"group": "77"}, {"sender": "333"}, {"subtype": "group"},
], ids=["group", "non-owner", "temporary-session"])
async def test_care_echo_owner_private_isolation(care_turn, untrusted):
    _, _, turn = care_turn
    assert await turn("我周日答辩", CARE_FRIDAY, **untrusted) == (None, None)
    await turn("我周日考试", CARE_FRIDAY)
    assert await turn("学校这周有好多考试", CARE_MONDAY, **untrusted) == (None, None)
    assert (await turn("今天聊聊答辩", CARE_MONDAY))[0] is None
    assert "主人之前提过考试" in (await turn("学校这周有好多考试", CARE_MONDAY))[0].text


@pytest.mark.asyncio
async def test_care_echo_obeys_native_source_recall(care_turn):
    _, sources, turn = care_turn
    await turn("我周日考试", CARE_FRIDAY, recalled=True)
    assert not sources._recall_watches
    await turn("我周日考试", CARE_FRIDAY)
    (_, source_id), watchers = next(iter(sources._recall_watches.items()))
    assert source_id == "2"
    for watcher in tuple(watchers):
        watcher.set()
    assert (await turn("今天聊聊学校", CARE_MONDAY))[0] is None
    assert not sources._recall_watches


def test_care_echo_does_not_charge_when_digest_occupies_optional_line():
    candidate = _care_candidate("我周日考试")
    now = CARE_MONDAY.timestamp()
    snapshot = LivingSnapshot(
        CARE_SCOPE, 1, updated_at_ts=now, digest_text="已有的记忆",
        digest_valid_until=now + 1, echo_candidates=(candidate,),
    )
    tracker = EchoExposureTracker()
    kwargs = {"current_text": "聊聊学校", "local_date": CARE_MONDAY.date().isoformat(), "tracker": tracker}
    assert compose_vitality_cue(snapshot, now_ts=now, **kwargs) is None
    assert not tracker.is_finished(candidate, now)
    cue = compose_vitality_cue(snapshot, now_ts=now + 1, **kwargs)
    assert render_owner_brief(snapshot, now_ts=now + 1, cue=cue).splitlines() == [
        "[主人私聊近况（参考资料）]", "主人之前提过考试。",
    ]
