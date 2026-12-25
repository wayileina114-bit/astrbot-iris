import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiocqhttp.exceptions import ActionFailed

from astrbot.core.companion import memes
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.memes import HostMemes, MemeReservationCoordinator
from astrbot.core.platform.astr_message_event import outgoing_send_authority
from astrbot.core.platform_state import PlatformSendBlocked


@pytest.fixture
def meme_host(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(memes, "time", SimpleNamespace(monotonic=lambda: clock.now))

    @asynccontextmanager
    async def delivery_dependencies(event, references):
        yield

    async def disk(callback, *args):
        return callback(*args)

    async def run(event, prepared, namespace, request, perform, **kwargs):
        return await perform()

    sources = SimpleNamespace(
        _scope=lambda event: "scope",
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
            companion_images=SimpleNamespace(
                sources=sources, _disk=disk, _resource_info=Mock()
            ),
        ),
        catalog=object(),
    )
    entries = [
        SimpleNamespace(
            identifier=f"meme:{name}",
            path=f"{name}.png",
            category="happy",
            pack_id="pack",
            sha256=f"digest-{name}",
            media_type="image/png",
            width=64,
            height=64,
            frames=1,
        )
        for name in ("first", "second")
    ]
    host._snapshot = Mock(
        return_value=SimpleNamespace(
            entries=entries, categories=[("happy", "Happy")], pack_ids=("pack",)
        )
    )
    host.choose = lambda candidates: candidates[0]
    host._allowed = AsyncMock(return_value=True)

    async def prepare_source(event, entry):
        return {"source_id": entry.identifier, "revision": "1"}, entry, entry

    host.prepare_source = AsyncMock(side_effect=prepare_source)

    def make_event(turn_id, *, transport=None):
        prepared = PreparedCompanionInput("persona", turn_id, ())
        extras = {
            "_companion_prepared": prepared,
            "_host_meme_candidates": (
                host,
                prepared,
                frozenset(entry.identifier for entry in entries),
            ),
            "source_deliveries": [],
        }

        async def send(chain):
            await outgoing_send_authority.get()()
            if transport is not None:
                outcome = await transport()
                if outcome is not None:
                    return outcome
            extras["source_deliveries"].append(
                {
                    "state": "protocol_accepted",
                    "delivery_kind": "image",
                    "message_id": turn_id,
                }
            )

        return SimpleNamespace(
            get_extra=extras.get,
            get_sender_id=lambda: "42",
            get_platform_id=lambda: "qq",
            message_obj=SimpleNamespace(),
            session_id="42",
            send=AsyncMock(side_effect=send),
        )

    return host, entries, make_event, clock


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_count", [1, 2])
async def test_concurrent_selection_retries_or_skips(meme_host, candidate_count):
    host, entries, make_event, clock = meme_host
    del entries[candidate_count:]
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def hold_transport():
        entered.set()
        await finish.wait()

    first = make_event("turn-1", transport=hold_transport)
    second = make_event("turn-2")
    first_task = asyncio.create_task(host.send(first, "happy", automatic=True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        result = await asyncio.wait_for(
            host.send(second, "happy", automatic=True), timeout=2
        )
        assert not first_task.done()
        if candidate_count == 2:
            assert result["image"]["identifier"] == "meme:second"
        else:
            assert result == {
                "state": "not_submitted",
                "reason": "reservation_conflict",
            }
            second.send.assert_not_awaited()
        assert [
            call.args[1].identifier for call in host.prepare_source.await_args_list
        ][:2] == ["meme:first", "meme:first"]
    finally:
        finish.set()
        first_result = await asyncio.wait_for(first_task, timeout=2)
    assert first_result["image"]["identifier"] == "meme:first"
    assert host.recent_window_stats("scope", clock.now) == {
        "count": candidate_count,
        "distinct": candidate_count,
    }


@pytest.mark.asyncio
async def test_exact_id_conflict_and_duplicate_turn(meme_host):
    host, _, make_event, clock = meme_host
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def hold_transport():
        entered.set()
        await finish.wait()

    first = make_event("turn-1", transport=hold_transport)
    same_meme = make_event("turn-2")
    same_turn = make_event("turn-1")
    first_task = asyncio.create_task(host.send(first, "meme:first"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        for event, target in ((same_meme, "meme:first"), (same_turn, "meme:second")):
            result = await asyncio.wait_for(host.send(event, target), timeout=2)
            assert result["reason"] == "reservation_conflict"
            event.send.assert_not_awaited()
    finally:
        finish.set()
        first_result = await asyncio.wait_for(first_task, timeout=2)
    assert first_result["state"] == "acknowledged"
    assert (await host.send(same_turn, "meme:second"))[
        "reason"
    ] == "reservation_conflict"
    assert (await host.send(same_meme, "meme:first"))["state"] == "acknowledged"
    assert host.recent_window_stats("scope", clock.now) == {"count": 2, "distinct": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "state"),
    [
        ({"state": "not_sent"}, "not_submitted"),
        (PlatformSendBlocked("blocked"), "not_submitted"),
        (ActionFailed({"retcode": 100}), "rejected"),
    ],
)
async def test_explicit_failure_releases_meme_and_turn(meme_host, outcome, state):
    host, _, make_event, clock = meme_host

    async def fail():
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    first = make_event("turn-1", transport=fail)
    second = make_event("turn-1")
    assert (await host.send(first, "meme:first"))["state"] == state
    assert host.recent_window_stats("scope", clock.now) == {"count": 0, "distinct": 0}
    assert (await host.send(second, "meme:first"))["state"] == "acknowledged"


@pytest.mark.asyncio
@pytest.mark.parametrize("raise_timeout", [True, False])
async def test_uncertain_handoff_quarantines_for_120_seconds(meme_host, raise_timeout):
    host, _, make_event, clock = meme_host

    async def uncertain():
        if raise_timeout:
            clock.now += 31  # A timeout can be reported after the lease deadline.
            raise asyncio.TimeoutError
        return {}  # Transport completed without an acceptance receipt.

    first = make_event("turn-1", transport=uncertain)
    second = make_event("turn-2")
    assert (await host.send(first, "meme:first")) == {
        "state": "unknown",
        "retry_allowed": False,
    }
    clock.now += 119.999
    assert (await host.send(second, "meme:first"))["reason"] == "reservation_conflict"
    second.send.assert_not_awaited()
    assert host.recent_window_stats("scope", clock.now) == {"count": 0, "distinct": 0}
    clock.now += 0.002
    assert (await host.send(second, "meme:first"))["state"] == "acknowledged"


def test_expired_and_replayed_acknowledgements_are_ignored():
    coordinator = MemeReservationCoordinator()
    first = coordinator.reserve("scope", "meme:first", "turn-1", 100)
    assert first is not None
    assert coordinator.reserve("scope", "meme:second", "turn-1", 129) is None
    assert not coordinator.confirm(first, accepted=True, now_ts=130)
    second = coordinator.reserve("scope", "meme:first", "turn-2", 130)
    assert second is not None and second != first
    assert not coordinator.confirm(first, accepted=True, now_ts=131)
    coordinator.quarantine(first, now_ts=131)
    coordinator.release(first)
    assert coordinator.reserve("scope", "meme:first", "turn-3", 131) is None
    assert coordinator.confirm(second, accepted=True, now_ts=131)
    assert not coordinator.confirm(second, accepted=True, now_ts=132)
    assert coordinator.recent_window_stats("scope", 132) == {"count": 1, "distinct": 1}


def test_recent_stats_cover_full_window_and_expose_only_aggregates():
    coordinator = MemeReservationCoordinator()
    window = 24 * 60 * 60
    for turn in range(15):
        meme_id = "meme:first" if turn == 0 else "meme:second"
        token = coordinator.reserve("scope", meme_id, str(turn), turn)
        assert token is not None
        assert coordinator.confirm(token, accepted=True, now_ts=turn)
    rejected = coordinator.reserve("scope", "meme:third", "rejected", 15)
    assert rejected is not None
    assert not coordinator.confirm(rejected, accepted=False, now_ts=15)
    assert coordinator.recent_window_stats("scope", 15) == {"count": 15, "distinct": 2}
    assert coordinator.recent_window_stats("another-scope", 15) == {
        "count": 0,
        "distinct": 0,
    }
    assert coordinator.recent_window_stats("scope", window) == {
        "count": 14,
        "distinct": 1,
    }
    assert coordinator.recent_window_stats("scope", window + 14) == {
        "count": 0,
        "distinct": 0,
    }
    assert coordinator.recent_window_stats("scope", 15) == {"count": 15, "distinct": 2}
