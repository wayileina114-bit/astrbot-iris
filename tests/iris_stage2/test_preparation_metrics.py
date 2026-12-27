"""Offline timing contracts for retried requests and preparation waits."""

import asyncio
import time

import httpx
import pytest

from astrbot.core.provider.sources.openai_source import (
    _attach_httpx_timing_hooks,
    chat_completion_timing,
)
from astrbot.core.utils.turn_timing import (
    TurnTiming,
    current_turn_timing,
    measure_preparation,
)


@pytest.mark.asyncio
async def test_failed_headers_are_local_to_attempt():
    turn = TurnTiming("test")
    owner = current_turn_timing.set(turn)
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b""))
        ) as client:
            _attach_httpx_timing_hooks(client, has_proxy=False)
            for number, (duration, status) in enumerate(
                [(46, "error"), (2875, "ok"), (100, "ok")], 1
            ):
                attempt = {"transport_started": time.monotonic() - duration / 1000}
                token = chat_completion_timing.set(attempt)
                try:
                    await client.get("https://offline.invalid/private")
                finally:
                    chat_completion_timing.reset(token)
                assert attempt["ttfb_ms"] >= duration - 2
                turn.record_attempt(
                    status=status,
                    attempt_no=number,
                    is_retry=number == 2,
                    ttfb_ms=attempt["ttfb_ms"],
                    first_text_ms=3200 if number == 2 else None,
                )
                if number == 1:
                    assert turn.ttfb_ms is None
        assert turn.ttfb_ms == turn.attempts[1]["ttfb_ms"]
        assert turn.attempts[1]["first_text_ms"] == 3200
        assert "private" not in str(turn.summary(include_details=True))
    finally:
        current_turn_timing.reset(owner)


@pytest.mark.parametrize("enabled", [True, False])
def test_preparation_phases_do_not_affect_spans_or_cancellation(enabled):
    turn = TurnTiming("test", enabled=enabled)
    owner = current_turn_timing.set(turn)
    try:
        with measure_preparation("private-input"):
            pass
        with (
            pytest.raises(asyncio.CancelledError),
            measure_preparation("followup_ticket"),
        ):
            raise asyncio.CancelledError
        assert not turn.spans
        assert set(turn.preparation_ms) == ({"followup_ticket"} if enabled else set())
        assert "private-input" not in str(turn.summary(include_details=True))
    finally:
        current_turn_timing.reset(owner)


@pytest.mark.asyncio
async def test_numeric_waiters_share_only_computation_and_report_no_identifiers():
    from astrbot.core.companion.vector_reads import _record_numeric_read
    from astrbot.core.utils.shared_reads import SharedReads

    timing = TurnTiming("test")
    token = current_turn_timing.set(timing)
    now = 0
    reads = SharedReads(observer=_record_numeric_read, clock=lambda: now)
    calls = 0
    private = "synthetic-private"
    identity = ("embedding", private)

    async def generate():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return (calls,)

    try:
        async with reads.scope(private):
            assert await asyncio.gather(
                reads.read(private, identity, generate),
                reads.read(private, identity, generate),
            ) == [(1,), (1,)]
        async with reads.scope(private):
            assert await reads.read(private, identity, generate) == (1,)
        async with reads.scope("other"):
            assert await reads.read("other", identity, generate) == (2,)
        now = 300
        async with reads.scope(private):
            assert await reads.read(private, identity, generate) == (3,)
        assert timing.counters == {
            "numeric_embedding_hit": 1,
            "numeric_embedding_miss": 3,
            "numeric_embedding_join": 1,
        }
        assert private not in repr(timing.counters)
    finally:
        current_turn_timing.reset(token)
        await reads.close()
