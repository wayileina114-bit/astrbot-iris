import random
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.companion import memes
from astrbot.core.companion.memes import HostMemes, select_meme_candidate
from astrbot.core.platform.message_type import MessageType
from astrbot.core.source_manager import SourceManager


def test_six_distinct_memes_with_fixed_rng():
    candidates = [
        {"identifier": f"meme:{index}", "category": "happy"} for index in range(6)
    ]
    recent = []
    rng = random.Random(42)
    for _ in candidates:
        selected = select_meme_candidate(candidates, recent_ids=recent, rng=rng)
        recent.append(selected["identifier"])
    assert len(set(recent)) == 6


def test_hard_exclusion_tracks_stable_ids_across_categories():
    sent = {"identifier": "meme:shared", "category": "happy"}
    recategorized = {**sent, "category": "sad"}
    fresh = {"identifier": "meme:fresh", "category": "sad"}
    assert (
        select_meme_candidate(
            [recategorized, fresh],
            recent_ids=[sent["identifier"]],
            requested_category="sad",
        )
        is fresh
    )


def test_fallback_identity_uses_normalized_path():
    previous = {"path": "Pack\\A.PNG", "category": "happy"}
    renamed = {"path": "pack/./a.png", "category": "sad"}
    assert select_meme_candidate([previous], explicit_id="pack/a.png") is previous
    assert select_meme_candidate([renamed], recent_ids=["pack/a.png"]) is None


def test_soft_cooldown_and_recovery():
    cooled = {"identifier": "meme:cooled", "category": "happy"}
    fresh = {"identifier": "meme:fresh", "category": "happy"}
    candidates = [cooled, fresh]
    recent = [cooled["identifier"], *(f"other:{i}" for i in range(5))]
    timestamps = {cooled["identifier"]: 100}
    rng = Mock(wraps=random.Random(3))
    assert (
        select_meme_candidate(
            candidates,
            recent_ids=recent,
            recent_timestamps=timestamps,
            now_ts=1899,
            rng=rng,
        )
        is fresh
    )
    rng.choices.assert_called_once_with(candidates, weights=[0.25, 1], k=1)
    rng = Mock(wraps=random.Random(3))
    assert (
        select_meme_candidate(
            candidates,
            recent_ids=recent,
            recent_timestamps=timestamps,
            now_ts=1901,
            rng=rng,
        )
        is cooled
    )
    rng.choice.assert_called_once_with(candidates)


def test_soft_cooldown_keeps_only_the_latest_twelve_entries():
    first = {"identifier": "meme:oldest"}
    second = {"identifier": "meme:fresh"}
    timestamps = {"meme:oldest": 100, **{f"other:{i}": 101 + i for i in range(12)}}
    assert (
        select_meme_candidate(
            [first, second],
            recent_timestamps=timestamps,
            now_ts=120,
            rng=random.Random(3),
        )
        is first
    )


def test_sparse_pack_skips_immediate_repeat_and_uses_least_recent_candidate():
    first = {"identifier": "meme:first"}
    second = {"identifier": "meme:second"}
    assert select_meme_candidate([]) is None
    assert select_meme_candidate([first], recent_ids=["meme:first"]) is None
    assert select_meme_candidate([first], recent_ids=["meme:first", "other"]) is first
    assert (
        select_meme_candidate([first, second], recent_ids=["meme:second", "meme:first"])
        is second
    )


def test_exact_id_bypasses_recency_even_for_a_single_candidate():
    candidate = {"identifier": "meme:repeat"}
    assert (
        select_meme_candidate(
            [candidate], recent_ids=["meme:repeat"], explicit_id="meme:repeat"
        )
        is candidate
    )


def test_mood_bias_is_owner_dm_only_and_respects_requested_category():
    candidates = [
        {"identifier": "meme:warm", "category": "cute"},
        {"identifier": "meme:cool", "category": "daily"},
    ]
    mood_hint = {"warmth": 1, "energy": 1}
    unbiased = select_meme_candidate(candidates, rng=random.Random(7))
    assert (
        select_meme_candidate(candidates, mood_hint=object(), rng=random.Random(7))
        is unbiased
    )
    assert (
        select_meme_candidate(
            candidates,
            mood_hint=mood_hint,
            is_owner_dm=True,
            requested_category="daily",
            rng=random.Random(7),
        )
        is unbiased
    )
    rng = Mock(wraps=random.Random(7))
    assert (
        select_meme_candidate(
            candidates, mood_hint=mood_hint, is_owner_dm=True, rng=rng
        )
        is candidates[0]
    )
    rng.choices.assert_called_once_with(candidates, weights=[1.25, 0.75], k=1)


@pytest.mark.asyncio
async def test_send_partitions_history_and_records_only_acknowledged_delivery(
    monkeypatch,
):
    now = 1.0
    monkeypatch.setattr(memes, "time", SimpleNamespace(monotonic=lambda: now))
    candidate = SimpleNamespace(
        identifier="meme:one",
        category="happy",
        pack_id="pack",
        sha256="digest",
        media_type="image/png",
        width=64,
        height=64,
        frames=1,
    )

    @asynccontextmanager
    async def delivery_dependencies(*args, **kwargs):
        yield

    async def disk(callback):
        return callback()

    async def run(event, prepared, namespace, request, perform, **kwargs):
        return await perform()

    sources = SimpleNamespace(
        _scope=SourceManager._scope,
        delivery_dependencies=delivery_dependencies,
        read_external_source=AsyncMock(
            return_value={"state": "available", "revision": "1"}
        ),
    )
    authority = SimpleNamespace(domain=lambda event: "persona")
    host = HostMemes(
        SimpleNamespace(
            companion=authority,
            sources=sources,
            companion_actions=SimpleNamespace(authority=authority, run=run),
            companion_images=SimpleNamespace(sources=sources, _disk=disk),
        ),
        catalog=object(),
    )
    host._snapshot = Mock(
        return_value=SimpleNamespace(
            entries=[candidate], categories=[("happy", "Happy")], pack_ids=("pack",)
        )
    )
    host._allowed = AsyncMock(return_value=True)
    host.prepare_source = AsyncMock(
        return_value=(
            {"source_id": "sticker", "revision": "1"},
            candidate,
            SimpleNamespace(path="sticker.png"),
        )
    )

    def make_event(kind, *, accepted=True):
        extras = {
            "_companion_prepared": SimpleNamespace(sources=()),
            "source_deliveries": [],
        }

        async def send(chain):
            if accepted:
                extras["source_deliveries"].append(
                    {
                        "state": "protocol_accepted",
                        "delivery_kind": "image",
                        "message_id": "1",
                    }
                )

        return SimpleNamespace(
            get_extra=extras.get,
            get_message_type=lambda: kind,
            get_group_id=lambda: "42",
            get_sender_id=lambda: "42",
            get_platform_name=lambda: "aiocqhttp",
            get_platform_id=lambda: "qq",
            get_self_id=lambda: "bot",
            message_obj=SimpleNamespace(),
            session_id="42",
            send=AsyncMock(side_effect=send),
        )

    dm = make_event(MessageType.FRIEND_MESSAGE)
    group = make_event(MessageType.GROUP_MESSAGE)
    unacknowledged_dm = make_event(MessageType.FRIEND_MESSAGE, accepted=False)
    assert (await host.send(unacknowledged_dm, "happy", automatic=True))[
        "state"
    ] == "unknown"
    assert not host._recent_by_scope
    assert (await host.send(dm, "happy", automatic=True))["state"] == "acknowledged"
    assert (await host.send(dm, "happy", automatic=True))["reason"] == "recent_repeat"
    assert (await host.send(group, "happy", automatic=True))["state"] == "acknowledged"
    dm.send.assert_awaited_once()
    group.send.assert_awaited_once()
    assert set(host._recent_by_scope) == {sources._scope(dm), sources._scope(group)}

    now += 24 * 60 * 60
    assert (await host.send(dm, "happy", automatic=True))["state"] == "acknowledged"
    assert list(host._recent_by_scope[sources._scope(dm)]) == [
        (candidate.identifier, now)
    ]
