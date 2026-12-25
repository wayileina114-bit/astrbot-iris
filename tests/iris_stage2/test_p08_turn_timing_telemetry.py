"""Isolated unit tests for P08 turn timing telemetry and lightweight aggregations."""

from __future__ import annotations

import asyncio
import json

import pytest

from astrbot.core.utils.turn_timing import (
    HISTORY_REPLAY_PHASES,
    MAX_COUNTERS,
    MAX_SPANS_PER_TURN,
    REFERENCE_BINDING_SEGMENTS,
    RERANK_FUNNEL_STAGES,
    SOURCE_GRAPH_COUNTERS,
    TurnTiming,
    _read_env_enabled,
    begin_turn_timing,
    current_turn_timing,
    format_sanitized_error,
    get_turn_timing,
    sanitize_error,
    set_turn_timing_enabled,
)


class _FakeClock:
    """Deterministic monotonic nanosecond clock for offline tests."""

    def __init__(self, start_ns: int = 1_000_000_000) -> None:
        self.value = start_ns
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.value

    def advance_ms(self, ms: float) -> int:
        self.value += int(ms * 1_000_000)
        return self.value


class _FakeEvent:
    """Minimal event double exposing extra storage without touching core types."""

    def __init__(
        self, *, qq_timing_id: str | None = None, created_at: float | None = None
    ) -> None:
        self.qq_timing_id = qq_timing_id
        self.created_at = created_at
        self._extras: dict[str, object] = {}

    def set_extra(self, key: str, value: object) -> None:
        self._extras[key] = value

    def get_extra(self, key: str, default: object = None) -> object:
        return self._extras.get(key, default)


class _CustomCancelledError(asyncio.CancelledError):
    """Subclass ensuring cancellation detection checks MRO, not exact type name."""


def _make_timing(
    *,
    enabled: bool = True,
    clock: _FakeClock | None = None,
) -> tuple[TurnTiming, _FakeClock]:
    clk = clock or _FakeClock()
    timing = TurnTiming(
        turn_id="p08test000000001",
        enabled=enabled,
        _clock_ns=clk,
        _wall_clock=lambda: 1700000000.0,
    )
    if enabled:
        timing.mark("t_in", at_ns=clk.value)
    return timing, clk


def test_modes_default_explicit_enabled_and_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default env (unset) => enabled
    monkeypatch.delenv("IRIS_TURN_TIMING", raising=False)
    assert _read_env_enabled() is True

    # Explicit disabled env values
    for raw in ("0", "false", "OFF", " no "):
        monkeypatch.setenv("IRIS_TURN_TIMING", raw)
        assert _read_env_enabled() is False

    # Explicit enabled env values
    for raw in ("1", "true", "on", "yes"):
        monkeypatch.setenv("IRIS_TURN_TIMING", raw)
        assert _read_env_enabled() is True

    prev = set_turn_timing_enabled(True)
    try:
        # Mode 1: default enabled via global toggle
        clk1 = _FakeClock()
        ev1 = _FakeEvent()
        t1, tok1 = begin_turn_timing(ev1, clock_ns=clk1, wall_clock=lambda: 100.0)
        try:
            assert t1.enabled is True
            assert get_turn_timing(ev1) is t1
            assert clk1.calls == 1
            assert t1.milestones_ns["t_in"] == 1_000_000_000
        finally:
            current_turn_timing.reset(tok1)

        # Mode 2: explicit enabled overrides global disabled
        set_turn_timing_enabled(False)
        clk2 = _FakeClock()
        ev2 = _FakeEvent()
        t2, tok2 = begin_turn_timing(
            ev2, enabled=True, clock_ns=clk2, wall_clock=lambda: 100.0
        )
        try:
            assert t2.enabled is True
            assert clk2.calls == 1
            t2.record_source_graph_reads(transactions=1)
            assert t2.summary()["source_graph"]["transactions"] == 1
        finally:
            current_turn_timing.reset(tok2)

        # Mode 3: explicit disabled has zero clock reads and zero recording overhead
        set_turn_timing_enabled(True)
        clk3 = _FakeClock()
        wall_calls = 0

        def _wall() -> float:
            nonlocal wall_calls
            wall_calls += 1
            return 100.0

        ev3 = _FakeEvent()
        t3, tok3 = begin_turn_timing(
            ev3, enabled=False, clock_ns=clk3, wall_clock=_wall
        )
        try:
            assert t3.enabled is False
            assert clk3.calls == 0
            assert wall_calls == 0
            assert t3.wall_t_in is None
            assert t3.milestones_ns["t_in"] is None
            assert t3.record_span_duration("s", 10, 20) is None
            with t3.span("s2") as sp:
                assert sp is None
            with t3.reference_binding_segment("issue_batch"):
                pass
            with t3.history_replay_phase("preflight"):
                pass
            t3.record_rerank_funnel_stage("eligible", count=5, start_ns=10, end_ns=20)
            t3.record_source_graph_reads(transactions=2, nodes=10)
            emitted: list[str] = []
            assert (
                t3.emit_summary(lambda msg, *args: emitted.append(msg % args)) is None
            )
            assert emitted == []
            assert clk3.calls == 0
            assert wall_calls == 0
            assert t3.spans == []
            assert t3.counters == {}
            summary = t3.summary()
            assert summary["reference_binding"] is None
            assert summary["rerank_funnel"] is None
            assert summary["source_graph"] is None
            assert summary["history_replay"] is None
        finally:
            current_turn_timing.reset(tok3)
    finally:
        set_turn_timing_enabled(prev)


def test_exception_and_cancellation_paths_close_spans_without_interference() -> None:
    timing, clk = _make_timing()

    def _business_ok() -> str:
        with timing.span("ok_stage"):
            clk.advance_ms(5)
        with timing.reference_binding_segment("issue_batch"):
            clk.advance_ms(3)
        with timing.history_replay_phase("preflight"):
            clk.advance_ms(2)
        return "business_result_42"

    assert _business_ok() == "business_result_42"

    with pytest.raises(RuntimeError, match="boom"):
        with timing.span("err_stage"):
            clk.advance_ms(7)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="bind_fail"):
        with timing.reference_binding_segment("desk_evidence"):
            clk.advance_ms(4)
            raise RuntimeError("bind_fail")

    with pytest.raises(RuntimeError, match="verify_fail"):
        with timing.history_replay_phase("final_verify"):
            clk.advance_ms(6)
            raise RuntimeError("verify_fail")

    with pytest.raises(_CustomCancelledError):
        with timing.span("cancel_stage"):
            clk.advance_ms(8)
            raise _CustomCancelledError()

    with pytest.raises(asyncio.CancelledError):
        with timing.reference_binding_segment("adjacent_sources"):
            clk.advance_ms(9)
            raise asyncio.CancelledError()

    with pytest.raises(GeneratorExit):
        with timing.history_replay_phase("tool_continuation"):
            clk.advance_ms(11)
            raise GeneratorExit()

    states = {s.name: (s.state, s.duration_ms) for s in timing.spans}
    assert states["ok_stage"] == ("done", 5.0)
    assert states["err_stage"] == ("error", 7.0)
    assert states["cancel_stage"] == ("cancelled", 8.0)

    summary = timing.summary(include_details=True)
    rb = summary["reference_binding"]
    assert rb["issue_batch"] == {
        "calls": 1,
        "duration_ms": 3.0,
        "errors": 0,
        "cancelled": 0,
        "items": None,
    }
    assert rb["desk_evidence"] == {
        "calls": 1,
        "duration_ms": 4.0,
        "errors": 1,
        "cancelled": 0,
        "items": None,
    }
    assert rb["adjacent_sources"] == {
        "calls": 1,
        "duration_ms": 9.0,
        "errors": 0,
        "cancelled": 1,
        "items": None,
    }
    assert rb["speech_and_tail"] is None
    assert rb["total_duration_ms"] == 16.0

    hr = summary["history_replay"]
    assert hr["preflight"]["duration_ms"] == 2.0
    assert hr["preflight"]["errors"] == 0
    assert hr["final_verify"]["duration_ms"] == 6.0
    assert hr["final_verify"]["errors"] == 1
    assert hr["tool_continuation"]["duration_ms"] == 11.0
    assert hr["tool_continuation"]["cancelled"] == 1


def test_fault_isolation_when_clock_or_logger_raises() -> None:
    def _broken_clock() -> int:
        raise RuntimeError("clock_broken")

    timing = TurnTiming(
        turn_id="p08fault00000001", enabled=True, _clock_ns=_broken_clock
    )

    def _run_work() -> int:
        with timing.reference_binding_segment("issue_batch"):
            pass
        with timing.history_replay_phase("preflight"):
            pass
        with timing.span("safe_span"):
            pass
        return 123

    assert _run_work() == 123

    def _broken_log(*_args: object) -> None:
        raise OSError("log_broken")

    assert timing.emit_summary(_broken_log) is None
    assert timing.record_rerank_transport(1.0, 2.0) is None
    # Passing invalid non-numeric values never crashes live path
    timing.record_rerank_funnel_stage("eligible", count="not_an_int")  # type: ignore[arg-type]
    timing.record_source_graph_reads(nodes=True)  # type: ignore[arg-type]
    assert timing.summary()["rerank_funnel"] is None
    assert timing.summary()["source_graph"] is None


def test_aggregation_schemas_and_null_semantics() -> None:
    timing, _ = _make_timing()

    # Uncollected turn: all 4 sections are None (JSON null)
    empty_summary = timing.summary()
    assert empty_summary["reference_binding"] is None
    assert empty_summary["rerank_funnel"] is None
    assert empty_summary["source_graph"] is None
    assert empty_summary["history_replay"] is None

    # 1. reference_binding accumulation + items
    timing.record_reference_binding_segment(
        "issue_batch", 10_000_000, 14_500_000, items=3
    )
    timing.record_reference_binding_segment(
        "issue_batch", 20_000_000, 22_000_000, items=2
    )
    # Reversed timestamps clamped to 0, never negative
    timing.record_reference_binding_segment(
        "speech_and_tail", 50_000_000, 40_000_000, items=0
    )

    # 2. rerank 8-stage funnel (partial + replace semantics)
    timing.record_rerank_funnel_stage("eligible", count=15)
    timing.record_rerank_funnel_stage(
        "submitted", start_ns=1_000_000, end_ns=12_000_000
    )
    timing.record_rerank_funnel_stage(
        "schema_parsed", count=1, start_ns=12_000_000, end_ns=13_500_000
    )
    timing.record_rerank_funnel_stage("business_valid", count=1)
    timing.record_rerank_funnel_stage("adopted", count=10)
    timing.record_rerank_funnel_stage("selected", count=4)
    timing.record_rerank_funnel_stage("in_model_context", count=3)
    timing.record_rerank_funnel_stage("in_model_context", count=1, replace=True)
    # Notice `acknowledged` intentionally left uncollected => null

    # 3. source_graph partial accumulation (uncollected fields stay None)
    timing.record_source_graph_reads(transactions=1, cache_hits=2)
    timing.record_source_graph_reads(transactions=2, raw_rows_read=0, policy_calls=5)

    # 4. history_replay breakdown
    timing.record_history_replay_phase(
        "preflight", 100_000_000, 104_250_000, messages=24, refs=6, cache_hits=1
    )
    timing.record_history_replay_phase(
        "final_verify", 200_000_000, 206_750_000, messages=24, refs=6, cache_misses=1
    )

    # Fast OK turn WITHOUT include_details=True still carries the 4 P08 blocks
    payload = timing.summary(include_details=False)
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    parsed = json.loads(encoded)

    rb = parsed["reference_binding"]
    assert set(REFERENCE_BINDING_SEGMENTS).issubset(rb.keys())
    assert rb["issue_batch"] == {
        "calls": 2,
        "duration_ms": 6.5,
        "errors": 0,
        "cancelled": 0,
        "items": 5,
    }
    assert rb["desk_evidence"] is None
    assert rb["adjacent_sources"] is None
    assert rb["speech_and_tail"] == {
        "calls": 1,
        "duration_ms": 0.0,
        "errors": 0,
        "cancelled": 0,
        "items": 0,
    }
    assert rb["total_duration_ms"] == 6.5

    rf = parsed["rerank_funnel"]
    assert tuple(rf.keys()) == RERANK_FUNNEL_STAGES
    assert rf["eligible"] == {
        "count": 15,
        "duration_ms": None,
        "errors": 0,
        "cancelled": 0,
    }
    assert rf["submitted"] == {
        "count": None,
        "duration_ms": 11.0,
        "errors": 0,
        "cancelled": 0,
    }
    assert rf["schema_parsed"] == {
        "count": 1,
        "duration_ms": 1.5,
        "errors": 0,
        "cancelled": 0,
    }
    assert rf["business_valid"] == {
        "count": 1,
        "duration_ms": None,
        "errors": 0,
        "cancelled": 0,
    }
    assert rf["acknowledged"] is None
    assert rf["adopted"] == {
        "count": 10,
        "duration_ms": None,
        "errors": 0,
        "cancelled": 0,
    }
    assert rf["selected"] == {
        "count": 4,
        "duration_ms": None,
        "errors": 0,
        "cancelled": 0,
    }
    assert rf["in_model_context"] == {
        "count": 1,
        "duration_ms": None,
        "errors": 0,
        "cancelled": 0,
    }

    sg = parsed["source_graph"]
    assert tuple(sg.keys()) == SOURCE_GRAPH_COUNTERS
    assert sg == {
        "transactions": 3,
        "nodes": None,
        "ref_occurrences": None,
        "raw_rows_read": 0,
        "cache_hits": 2,
        "policy_calls": 5,
    }

    hr = parsed["history_replay"]
    assert tuple(hr.keys()) == HISTORY_REPLAY_PHASES
    assert hr["preflight"] == {
        "calls": 1,
        "duration_ms": 4.25,
        "errors": 0,
        "cancelled": 0,
        "messages": 24,
        "refs": 6,
        "cache_hits": 1,
        "cache_misses": None,
    }
    assert hr["final_verify"] == {
        "calls": 1,
        "duration_ms": 6.75,
        "errors": 0,
        "cancelled": 0,
        "messages": 24,
        "refs": 6,
        "cache_hits": None,
        "cache_misses": 1,
    }
    assert hr["tool_continuation"] is None

    # Dedicated P08 fields consume zero span/counter slots
    assert timing.spans == []
    assert timing.counters == {}
    assert timing.dropped_spans == 0
    assert timing.dropped_events == 0


def test_redaction_negative_control() -> None:
    canaries = (
        "user_987654321",
        "group_123456789",
        "session_alpha_secret",
        "hello private message body",
        "https://secret.example.invalid/token?key=xyz",
        "sha256:deadbeefcafebabe",
        "SYSTEM PROMPT TOP SECRET",
        "SELECT * FROM memories WHERE owner = 'alice'",
        "param_secret_val",
    )
    timing, _ = _make_timing()

    joined = " | ".join(canaries)
    exc = ValueError(joined)
    diag = sanitize_error(exc, op="memory.read")
    timing.record_error(exc, op="memory.read")
    formatted = format_sanitized_error(exc, op="memory.read", turn_id=timing.turn_id)

    # Attempt to smuggle sensitive strings via unknown segment/stage/phase names
    for canary in canaries:
        timing.record_reference_binding_segment(canary, 0, 1000)
        timing.record_rerank_funnel_stage(canary, count=1, start_ns=0, end_ns=1000)
        timing.record_history_replay_phase(canary, 0, 1000)

    # Non-int values cannot leak strings into source_graph / rerank_funnel
    timing.record_source_graph_reads(nodes=joined)  # type: ignore[arg-type]
    timing.record_rerank_funnel_stage("eligible", count=joined)  # type: ignore[arg-type]

    # Record legitimate SQL op tag only (no SQL text/params)
    timing.record_sql("memory.fetch", exec_ms=1.2)

    lines: list[str] = []
    payload = timing.emit_summary(
        lambda msg, *args: lines.append(msg % args),
        include_details=True,
    )
    assert payload is not None
    assert len(lines) == 1
    assert timing.dropped_events == len(canaries) * 3

    # Verify emit_summary is single-shot unless force=True
    assert timing.emit_summary(lambda msg, *args: lines.append(msg % args)) is None
    assert (
        timing.emit_summary(lambda msg, *args: lines.append(msg % args), force=True)
        is not None
    )
    assert len(lines) == 2

    blob = (
        json.dumps(payload, ensure_ascii=True)
        + "\n"
        + json.dumps(diag)
        + "\n"
        + formatted
        + "\n"
        + lines[0]
    )
    for canary in canaries:
        assert canary not in blob
    assert payload["reference_binding"] is None
    assert payload["rerank_funnel"] is None
    assert payload["source_graph"] is None
    assert payload["history_replay"] is None


def test_bounds_64_spans_and_64_counters_without_crowding() -> None:
    assert MAX_SPANS_PER_TURN == 64
    assert MAX_COUNTERS == 64

    timing, _ = _make_timing()

    # Fill all 64 existing span slots and 64 existing counter slots
    for i in range(MAX_SPANS_PER_TURN):
        timing.record_span_duration(
            f"legacy_span_{i}", i * 1_000_000, (i + 1) * 1_000_000
        )
    for i in range(MAX_COUNTERS):
        timing.record_counter(f"legacy_counter_{i}", 1)

    # Record ALL P08 aggregations on top of a full 64/64 turn
    for seg in REFERENCE_BINDING_SEGMENTS:
        timing.record_reference_binding_segment(seg, 1_000_000, 2_000_000, items=1)
    for stage in RERANK_FUNNEL_STAGES:
        timing.record_rerank_funnel_stage(
            stage, count=1, start_ns=1_000_000, end_ns=2_000_000
        )
    timing.record_source_graph_reads(
        transactions=1,
        nodes=2,
        ref_occurrences=3,
        raw_rows_read=4,
        cache_hits=5,
        policy_calls=6,
    )
    for phase in HISTORY_REPLAY_PHASES:
        timing.record_history_replay_phase(
            phase, 1_000_000, 2_000_000, messages=1, refs=1
        )

    assert len(timing.spans) == MAX_SPANS_PER_TURN
    assert len(timing.counters) == MAX_COUNTERS
    assert timing.dropped_spans == 0
    assert timing.dropped_events == 0
    assert timing.spans[0].name == "legacy_span_0"
    assert timing.spans[-1].name == "legacy_span_63"
    assert timing.counters["legacy_counter_0"] == 1
    assert timing.counters["legacy_counter_63"] == 1

    # Overflowing beyond 64 increments dropped counters cleanly without raising
    assert timing.record_span_duration("overflow_span", 0, 1_000_000) is None
    timing.record_counter("overflow_counter", 1)
    assert timing.dropped_spans == 1
    assert timing.dropped_events == 1
    assert len(timing.spans) == MAX_SPANS_PER_TURN
    assert len(timing.counters) == MAX_COUNTERS
