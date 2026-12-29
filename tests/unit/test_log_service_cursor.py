"""Unit tests for monotonic epoch:seq log cursors, cross-thread FIFO ordering, and atomic SSE replay."""

from __future__ import annotations

import asyncio
import json
import threading
from collections import deque

import pytest

from astrbot.core.log import LogBroker
from astrbot.dashboard.services.log_service import LogService


def _parse_sse_event(chunk: str) -> tuple[str, dict]:
    """Parse one formatted SSE `id:` + `data:` frame."""
    event_id = ""
    payload_raw = ""
    for line in chunk.strip().splitlines():
        if line.startswith("id: "):
            event_id = line[4:]
        elif line.startswith("data: "):
            payload_raw = line[6:]
    return event_id, json.loads(payload_raw)


def _make_service(
    broker: LogBroker | None = None, *, epoch: str | None = None
) -> tuple[LogBroker, LogService]:
    log_broker = broker or LogBroker(epoch=epoch)
    return log_broker, LogService(log_broker, config={})


@pytest.mark.asyncio
async def test_identical_float_timestamp_burst_zero_drops_on_seq_reconnect() -> None:
    """Reconnecting with integer seq Last-Event-ID replays all subsequent same-timestamp logs."""
    broker, service = _make_service(epoch="bootA")
    same_ts = 1700000000.123456
    for i in range(5):
        broker.publish({"level": "INFO", "time": same_ts, "data": f"burst-{i}"})

    history = service.get_log_history()
    assert history["epoch"] == "bootA"
    assert [entry["seq"] for entry in history["logs"]] == [1, 2, 3, 4, 5]
    assert all(entry["epoch"] == "bootA" for entry in history["logs"])

    replayed: list[tuple[str, dict]] = []
    async for chunk in service.replay_cached_logs("2"):
        replayed.append(_parse_sse_event(chunk))

    assert [event_id for event_id, _ in replayed] == ["bootA:3", "bootA:4", "bootA:5"]
    assert [payload["seq"] for _, payload in replayed] == [3, 4, 5]
    assert [payload["epoch"] for _, payload in replayed] == ["bootA", "bootA", "bootA"]
    assert [payload["data"] for _, payload in replayed] == [
        "burst-2",
        "burst-3",
        "burst-4",
    ]


@pytest.mark.asyncio
async def test_same_epoch_cursor_reconnect_zero_drops_zero_dupes() -> None:
    """Reconnecting with `cur:2` replays strictly seq > 2 and streams subsequent live logs."""
    broker, service = _make_service(epoch="cur")
    same_ts = 1700000050.25
    for i in range(1, 5):
        broker.publish({"level": "INFO", "time": same_ts, "data": f"msg-{i}"})

    stream = service.stream_log_events("cur:2")
    received: list[tuple[str, dict]] = []
    try:
        received.append(_parse_sse_event(await asyncio.wait_for(anext(stream), timeout=1.0)))
        received.append(_parse_sse_event(await asyncio.wait_for(anext(stream), timeout=1.0)))
        connected = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert connected == ": connected\n\n"

        broker.publish({"level": "INFO", "time": same_ts, "data": "msg-5"})
        received.append(_parse_sse_event(await asyncio.wait_for(anext(stream), timeout=1.0)))
    finally:
        await stream.aclose()

    assert [event_id for event_id, _ in received] == ["cur:3", "cur:4", "cur:5"]
    assert [payload["seq"] for _, payload in received] == [3, 4, 5]
    assert [payload["data"] for _, payload in received] == ["msg-3", "msg-4", "msg-5"]


@pytest.mark.asyncio
async def test_backend_restart_epoch_mismatch_replays_all_new_process_logs() -> None:
    """When Last-Event-ID carries an older boot epoch, all logs from the new process are replayed."""
    broker, service = _make_service(epoch="newepoch")
    for i in range(1, 4):
        broker.publish({"level": "INFO", "time": 1700000200.0 + i, "data": f"new-{i}"})

    stream = service.stream_log_events("oldepoch:500")
    received: list[tuple[str, dict]] = []
    try:
        for _ in range(3):
            received.append(_parse_sse_event(await asyncio.wait_for(anext(stream), timeout=1.0)))
        connected = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert connected == ": connected\n\n"

        broker.publish({"level": "INFO", "time": 1700000204.0, "data": "new-4"})
        received.append(_parse_sse_event(await asyncio.wait_for(anext(stream), timeout=1.0)))
    finally:
        await stream.aclose()

    assert [event_id for event_id, _ in received] == [
        "newepoch:1",
        "newepoch:2",
        "newepoch:3",
        "newepoch:4",
    ]
    assert [payload["seq"] for _, payload in received] == [1, 2, 3, 4]
    assert [payload["data"] for _, payload in received] == [
        "new-1",
        "new-2",
        "new-3",
        "new-4",
    ]


@pytest.mark.asyncio
async def test_concurrent_emission_during_replay_window_zero_drops_zero_dupes() -> None:
    """Logs emitted after snapshot and during replay are delivered once in strict monotonic order."""
    broker, service = _make_service(epoch="ep1")
    same_ts = 1700000100.5
    broker.publish({"level": "INFO", "time": same_ts, "data": "log-1"})
    broker.publish({"level": "INFO", "time": same_ts, "data": "log-2"})
    broker.publish({"level": "INFO", "time": same_ts, "data": "log-3"})

    stream = service.stream_log_events("ep1:1")
    received: list[tuple[str, dict]] = []
    try:
        # First yielded event is replayed seq=2; subscriber is already registered!
        first_chunk = await asyncio.wait_for(anext(stream), timeout=1.0)
        received.append(_parse_sse_event(first_chunk))

        # Emit live logs mid-replay BEFORE replay finishes and BEFORE live loop starts.
        broker.publish({"level": "INFO", "time": same_ts, "data": "log-4-during-replay"})
        broker.publish({"level": "INFO", "time": same_ts, "data": "log-5-during-replay"})

        second_chunk = await asyncio.wait_for(anext(stream), timeout=1.0)
        received.append(_parse_sse_event(second_chunk))

        connected_chunk = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert connected_chunk == ": connected\n\n"

        # Emit another live log after entering live loop.
        broker.publish({"level": "INFO", "time": same_ts, "data": "log-6-live"})

        for _ in range(3):
            chunk = await asyncio.wait_for(anext(stream), timeout=1.0)
            received.append(_parse_sse_event(chunk))
    finally:
        await stream.aclose()

    seqs = [payload["seq"] for _, payload in received]
    event_ids = [event_id for event_id, _ in received]
    datas = [payload["data"] for _, payload in received]

    assert seqs == [2, 3, 4, 5, 6]
    assert event_ids == ["ep1:2", "ep1:3", "ep1:4", "ep1:5", "ep1:6"]
    assert datas == [
        "log-2",
        "log-3",
        "log-4-during-replay",
        "log-5-during-replay",
        "log-6-live",
    ]


@pytest.mark.asyncio
async def test_cross_thread_publish_fifo_monotonic_ordering() -> None:
    """4 worker threads publishing 200 logs concurrently deliver strictly monotonic seq 1..200."""
    broker, service = _make_service(epoch="fifo")
    stream = service.stream_log_events(None)
    received_seqs: list[int] = []
    received_ids: list[str] = []

    try:
        connected = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert connected == ": connected\n\n"

        start_barrier = threading.Barrier(4)

        def worker(worker_id: int) -> None:
            start_barrier.wait()
            for idx in range(50):
                broker.publish(
                    {
                        "level": "INFO",
                        "time": 1700000300.0,
                        "data": f"w{worker_id}-{idx}",
                    }
                )

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()

        for _ in range(200):
            chunk = await asyncio.wait_for(anext(stream), timeout=5.0)
            event_id, payload = _parse_sse_event(chunk)
            received_ids.append(event_id)
            received_seqs.append(payload["seq"])

        for t in threads:
            t.join(timeout=5.0)
            assert not t.is_alive()
    finally:
        await stream.aclose()

    expected_seqs = list(range(1, 201))
    assert received_seqs == expected_seqs
    assert received_ids == [f"fifo:{s}" for s in expected_seqs]


@pytest.mark.asyncio
async def test_ring_buffer_overflow_replay_recovers_cleanly() -> None:
    """Client reconnecting with evicted cursor cur:1 cleanly receives remaining ring buffer [51..100]."""
    broker = LogBroker(epoch="cur")
    broker.log_cache = deque(maxlen=50)
    service = LogService(broker, config={})

    for i in range(1, 101):
        broker.publish({"level": "INFO", "time": 1700000400.0, "data": f"entry-{i}"})

    stream = service.stream_log_events("cur:1")
    replayed_seqs: list[int] = []
    try:
        for _ in range(50):
            chunk = await asyncio.wait_for(anext(stream), timeout=1.0)
            _, payload = _parse_sse_event(chunk)
            replayed_seqs.append(payload["seq"])

        connected = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert connected == ": connected\n\n"

        broker.publish({"level": "INFO", "time": 1700000401.0, "data": "entry-101"})
        live_chunk = await asyncio.wait_for(anext(stream), timeout=1.0)
        live_id, live_payload = _parse_sse_event(live_chunk)
        assert live_id == "cur:101"
        assert live_payload["seq"] == 101
    finally:
        await stream.aclose()

    assert replayed_seqs == list(range(51, 101))


@pytest.mark.asyncio
async def test_register_before_snapshot_deduplicates_overlapping_queue_item() -> None:
    """Even with a non-atomic broker where a log lands in both snapshot and queue, it is delivered once."""

    class OverlapBroker:
        """Minimal broker without register_with_history that injects an overlapping publish."""

        def __init__(self) -> None:
            self.log_cache: deque[dict] = deque(
                [
                    {"seq": 1, "time": 10.0, "data": "old-1"},
                    {"seq": 2, "time": 10.0, "data": "replay-2"},
                ]
            )
            self.queue: asyncio.Queue[dict] = asyncio.Queue()
            self.unregistered = False

        def register(self) -> asyncio.Queue[dict]:
            # Simulate a publish landing in both log_cache AND queue between register() and snapshot.
            overlap = {"seq": 3, "time": 10.0, "data": "overlap-3"}
            self.log_cache.append(overlap)
            self.queue.put_nowait(overlap)
            self.queue.put_nowait({"seq": 4, "time": 10.0, "data": "live-4"})
            return self.queue

        def unregister(self, q: asyncio.Queue[dict]) -> None:
            if q is self.queue:
                self.unregistered = True

    broker = OverlapBroker()
    service = LogService(broker, config={})  # type: ignore[arg-type]

    stream = service.stream_log_events("1")
    events: list[tuple[str, dict]] = []
    try:
        events.append(_parse_sse_event(await asyncio.wait_for(anext(stream), timeout=1.0)))
        events.append(_parse_sse_event(await asyncio.wait_for(anext(stream), timeout=1.0)))
        connected = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert connected == ": connected\n\n"
        events.append(_parse_sse_event(await asyncio.wait_for(anext(stream), timeout=1.0)))
    finally:
        await stream.aclose()

    assert broker.unregistered is True
    assert [payload["seq"] for _, payload in events] == [2, 3, 4]
    assert [payload["data"] for _, payload in events] == [
        "replay-2",
        "overlap-3",
        "live-4",
    ]


@pytest.mark.asyncio
async def test_legacy_float_last_event_id_backwards_compatibility() -> None:
    """Clients sending a legacy float Last-Event-ID replay logs with newer timestamps."""
    broker, service = _make_service(epoch="leg")
    broker.publish({"level": "INFO", "time": 100.1, "data": "older"})
    broker.publish({"level": "INFO", "time": 100.2, "data": "equal"})
    broker.publish({"level": "INFO", "time": 100.3, "data": "newer-1"})
    broker.publish({"level": "INFO", "time": 100.4, "data": "newer-2"})

    replayed: list[tuple[str, dict]] = []
    async for chunk in service.replay_cached_logs("100.2"):
        replayed.append(_parse_sse_event(chunk))

    assert [payload["data"] for _, payload in replayed] == ["newer-1", "newer-2"]
    # SSE id upgrades smoothly to epoch:seq once logs carry epoch + seq.
    assert [event_id for event_id, _ in replayed] == ["leg:3", "leg:4"]


@pytest.mark.asyncio
async def test_format_log_sse_preserves_legacy_fallback_without_seq() -> None:
    """format_log_sse emits epoch:seq when both present, seq when epoch absent, else timestamp."""
    with_epoch_seq = LogService.format_log_sse(
        {"epoch": "boot1", "seq": 42, "time": 123.45, "data": "a"}, 999.0
    )
    event_id, payload = _parse_sse_event(with_epoch_seq)
    assert event_id == "boot1:42"
    assert payload["epoch"] == "boot1"
    assert payload["seq"] == 42
    assert payload["type"] == "log"

    with_seq_only = LogService.format_log_sse({"seq": 42, "time": 123.45, "data": "a"}, 999.0)
    event_id, payload = _parse_sse_event(with_seq_only)
    assert event_id == "42"
    assert payload["seq"] == 42
    assert payload["type"] == "log"

    without_seq_time = LogService.format_log_sse({"time": 123.45, "data": "b"})
    event_id, payload = _parse_sse_event(without_seq_time)
    assert event_id == "123.45"
    assert "seq" not in payload

    without_seq_ts_arg = LogService.format_log_sse({"data": "c"}, 456.78)
    event_id, _ = _parse_sse_event(without_seq_ts_arg)
    assert event_id == "456.78"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_id",
    ["not-a-number", "", "   ", "nan", "inf", "-inf", ":5", "ep:", "ep:abc", "ep:1:2"],
)
async def test_malformed_last_event_id_does_not_crash_stream(bad_id: str) -> None:
    """Malformed or empty Last-Event-ID safely skips replay and keeps live stream healthy."""
    broker, service = _make_service(epoch="safe")
    broker.publish({"level": "INFO", "time": 500.0, "data": "cached"})

    replayed = [chunk async for chunk in service.replay_cached_logs(bad_id)]
    assert replayed == []

    stream = service.stream_log_events(bad_id)
    try:
        first = await asyncio.wait_for(anext(stream), timeout=1.0)
        assert first == ": connected\n\n"

        broker.publish({"level": "INFO", "time": 501.0, "data": "live-after-bad-id"})
        live = await asyncio.wait_for(anext(stream), timeout=1.0)
        event_id, payload = _parse_sse_event(live)
        assert event_id == "safe:2"
        assert payload["data"] == "live-after-bad-id"
    finally:
        await stream.aclose()


def test_get_log_history_monotonic_seq_and_thread_safety() -> None:
    """get_log_history returns epoch and strictly increasing integer seqs across concurrent threads."""
    broker, service = _make_service(epoch="hist")

    # Pre-set integer seq is preserved and advances the monotonic counter.
    broker.publish({"level": "INFO", "time": 1.0, "data": "preset", "seq": 10})
    broker.publish({"level": "INFO", "time": 1.0, "data": "next"})

    def worker(worker_id: int) -> None:
        template = {"level": "INFO", "time": 2.0, "data": f"t-{worker_id}"}
        for _ in range(25):
            broker.publish(template)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    history = service.get_log_history()
    assert history["epoch"] == "hist"
    logs = history["logs"]
    assert len(logs) == 102
    seqs = [entry["seq"] for entry in logs]
    assert seqs[0] == 10
    assert seqs[1] == 11
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)
    assert all(isinstance(s, int) and not isinstance(s, bool) for s in seqs)
    assert all(entry["epoch"] == "hist" for entry in logs)
