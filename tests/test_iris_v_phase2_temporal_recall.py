"""Iris V Phase 2 failing reproducers & regression guards (T01-T06, Q01 / F06-F12, F15).

All tests run in strict isolation using temporary SQLite databases, synthetic IDs,
and mock providers. No real network calls or production database access occur.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from astrbot.core.companion import temporal as temporal_mod
from astrbot.core.companion.temporal import (
    TemporalContextEntry,
    parse_time_intent,
)

# Reuse the real SQLite + Hooks + Manager + MemoryService + ToolLoopAgentRunner stack.
from tests import test_iris_iv_round3_e2e_chain as r3

TZ = timezone(timedelta(hours=8))


# ---------------------------------------------------------------------------
# T01 (F06 & F07-source_clock): Frozen question clock across midnight +
# original source clock for quoted relative words
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t01_midnight_refresh_freezes_question_clock_and_new_turn_advances(
    tmp_path: Path, monkeypatch
):
    """F06: 23:59 query refreshed at 00:01 keeps 12-15 target; a brand-new 00:01 turn advances to 12-16."""
    start = datetime(2026, 12, 16, 23, 59, tzinfo=TZ)
    clock = [start]

    class _ProbeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    orig_chat = r3._CapturingProvider.text_chat

    async def _advance_after_first_call(self, **payload):
        res = await orig_chat(self, **payload)
        clock[0] = start + timedelta(minutes=2)  # 2026-12-17 00:01
        return res

    monkeypatch.setattr(temporal_mod, "datetime", _ProbeClock)
    monkeypatch.setattr(r3, "FIXED_NOW", start)
    monkeypatch.setattr(r3._CapturingProvider, "text_chat", _advance_after_first_call)

    db, ctx, manager, hooks, scope, domain, _ = await r3._build_real_stack(tmp_path)
    try:
        res = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-MIDNIGHT-1",
            query_text="昨天下午我们聊了什么",
            prior_contexts=[{"role": "user", "content": "再说说12月16日那次"}],
            stale_bump_memory_id="MEM-DEC15-DIST",
        )
        assert "雨伞修补" in res["initial_evidence"]
        assert "银杏叶标本" not in res["initial_evidence"]
        assert "雨伞修补" in res["refreshed_evidence"], (
            f"Midnight stale refresh drifted away from 12-15: ids={res['refreshed_memory_ids']}"
        )
        assert "银杏叶标本" not in res["refreshed_evidence"]

        # Now on 2026-12-17 00:01, a BRAND-NEW user turn asking "昨天下午我们聊了什么" MUST advance to 12-16.
        clock[0] = start + timedelta(minutes=2)
        monkeypatch.setattr(r3, "FIXED_NOW", clock[0])
        res_new = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-MIDNIGHT-2",
            query_text="昨天下午我们聊了什么",
            prior_contexts=[],
        )
        assert "银杏叶标本" in res_new["initial_evidence"]
        assert "雨伞修补" not in res_new["initial_evidence"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_t01_quoted_source_clock_resolves_relative_today_and_tomorrow(
    tmp_path: Path, monkeypatch
):
    """F07 source_clock: quoting a Dec-13 message saying '今天下午聊了书立' on Dec-16 resolves to Dec-13."""
    now_dec16 = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)

    class _FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now_dec16.astimezone(tz) if tz else now_dec16.replace(tzinfo=None)

    orig_add = r3._add_native_source

    async def _add_with_dec13_ts(*args, **kwargs):
        if kwargs.get("source_id") == "OLD-QUOTE-DEC13":
            kwargs["occurred_at"] = datetime(2026, 12, 13, 20, 0, tzinfo=TZ).timestamp()
        return await orig_add(*args, **kwargs)

    monkeypatch.setattr(temporal_mod, "datetime", _FixedClock)
    monkeypatch.setattr(r3, "FIXED_NOW", now_dec16)
    monkeypatch.setattr(r3, "_add_native_source", _add_with_dec13_ts)

    db, ctx, manager, hooks, scope, domain, _ = await r3._build_real_stack(tmp_path)
    try:
        res = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-SRC-CLOCK",
            query_text="那天下午聊了什么",
            prior_contexts=[{"role": "user", "content": "再说说12月16日那次"}],
            quoted_source=("OLD-QUOTE-DEC13", "今天下午聊了书立"),
        )
        assert "樱桃木书立" in res["initial_evidence"], (
            f"Quoted '今天' failed to anchor to Dec-13 source clock: ids={res['initial_memory_ids']}"
        )
        assert "银杏叶标本" not in res["initial_evidence"]

        # Pure temporal cross-year check: Dec 31 message saying "明天" quoted on Jan 2 -> Jan 1 next year.
        dec31_ts = datetime(2026, 12, 31, 18, 0, tzinfo=TZ).timestamp()
        jan2 = datetime(2027, 1, 2, 10, 0, tzinfo=TZ)
        intent_ny = parse_time_intent(
            "当时约的是哪天",
            now=jan2,
            context_text=(
                TemporalContextEntry(
                    source_kind="quote",
                    text="明早见",
                    message_id="Q-NY",
                    turn_index=0,
                    occurred_at=dec31_ts,
                ),
            ),
        )
        assert intent_ny.active
        assert intent_ny.display_start == "2027-01-01"
    finally:
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# T02 (F07-negation): Negation vs rhetorical confirmation vs explicit switch
# ---------------------------------------------------------------------------


def test_t02_negation_rhetorical_question_and_explicit_switch():
    """F07 negation: excluded dates never win; single-date rhetorical question stays active."""
    now = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)

    # 1. Explicit positive + explicit negated trailing date
    i1 = parse_time_intent(
        "那天下午聊了什么",
        now=now,
        context_text=(
            TemporalContextEntry(
                source_kind="quote",
                text="12月13日下午聊过书立。不是12月16日。",
                message_id="M1",
                turn_index=0,
            ),
        ),
    )
    assert i1.active and i1.display_start == "2026-12-13", f"Got {i1}"

    # 2. Negated date in query followed by bare period -> falls back to history Dec 16
    i2 = parse_time_intent(
        "不是12月13日，下午我们聊了什么",
        now=now,
        context_text=(
            TemporalContextEntry(
                source_kind="history",
                text="刚才提到12月16日那次",
                message_id="H1",
                turn_index=0,
            ),
        ),
    )
    assert i2.active and i2.display_start == "2026-12-16", f"Got {i2}"

    # 3. Positive clause followed by negated clause ending with 吗
    i3 = parse_time_intent("是12月16日下午聊的，不是12月13日下午吗", now=now)
    assert i3.active and i3.display_start == "2026-12-16", f"Got {i3}"

    # 4. Single-date rhetorical confirmation: "不是说16日见吗？" -> must NOT drop Dec 16
    i4 = parse_time_intent("不是说12月16日见吗？", now=now)
    assert i4.active and i4.display_start == "2026-12-16", f"Got {i4}"

    # 5. Explicit pivot away from old quote: "先不看那次，今天下午聊了什么" -> Dec 16
    dec13_ts = datetime(2026, 12, 13, 20, 0, tzinfo=TZ).timestamp()
    i5 = parse_time_intent(
        "先不看那次，今天下午聊了什么",
        now=now,
        context_text=(
            TemporalContextEntry(
                source_kind="quote",
                text="今天下午聊了书立",
                message_id="Q13",
                turn_index=0,
                occurred_at=dec13_ts,
            ),
        ),
    )
    assert i5.active and i5.display_start == "2026-12-16", f"Got {i5}"


# ---------------------------------------------------------------------------
# T03 (F08): Empty explicit time window must NOT pull unrelated dates as hits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t03_empty_time_window_does_not_leak_other_days_into_answer_evidence(
    tmp_path: Path, monkeypatch
):
    """F08: asking about empty Dec-12 afternoon with keyword '书立' must NOT surface Dec-13 樱桃木书立."""
    now = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)
    monkeypatch.setattr(r3, "FIXED_NOW", now)

    db, ctx, manager, hooks, scope, domain, _ = await r3._build_real_stack(tmp_path)
    try:
        res_empty = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-EMPTY-12",
            query_text="12月12日下午聊过书立吗",
            prior_contexts=[],
        )
        assert "MEM-DEC13-PM" not in res_empty["initial_memory_ids"], (
            f"Empty Dec-12 window leaked Dec-13 memory: {res_empty['initial_memory_ids']}"
        )
        assert "樱桃木书立" not in res_empty["initial_evidence"], (
            f"Empty Dec-12 window injected Dec-13 content into evidence: {res_empty['initial_evidence']}"
        )

        # Positive control: after adding a real Dec-12 afternoon memory, same query finds it.
        dec12_pm = datetime(2026, 12, 12, 15, 0, tzinfo=TZ).timestamp()
        rev_dec12 = await r3._add_native_source(
            db,
            scope,
            source_id="SRC-DEC12-PM",
            sender_id="owner-r3",
            text="12月12日下午挑了一套胡桃木书立样品",
            occurred_at=dec12_pm,
        )
        await r3._add_memory(
            db,
            domain,
            entry_id="MEM-DEC12-PM",
            payload={
                "memory_type": "event",
                "content": "12月12日下午聊过胡桃木书立样品",
                "importance": 0.7,
            },
            source_id="SRC-DEC12-PM",
            source_rev=rev_dec12,
            created_at=dec12_pm,
        )
        from astrbot.core.companion.memory import MemoryService

        calls = []
        read_temporal = MemoryService._temporal_records

        async def trace_candidates(service, session, *args, **kwargs):
            calls.append((session, kwargs.get("entry_ids")))
            return await read_temporal(service, session, *args, **kwargs)

        monkeypatch.setattr(MemoryService, "_temporal_records", trace_candidates)
        res_hit = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-HIT-12",
            query_text="12月12日下午聊过书立吗",
            prior_contexts=[],
        )
        assert "MEM-DEC12-PM" in res_hit["initial_memory_ids"]
        assert calls[0][1] is None
        assert any(
            session is not calls[0][0] and ids == {"MEM-DEC12-PM"}
            for session, ids in calls[1:]
        )
        assert "胡桃木书立" in res_hit["initial_evidence"]
        assert "樱桃木书立" not in res_hit["initial_evidence"]
    finally:
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# T04 (F09 & F11): Proposal vs target execution time + source date vs recorded date
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t04_proposal_vs_scheduled_target_and_source_vs_recorded_visibility(
    tmp_path: Path, monkeypatch
):
    """F09 + F11: Dec-16 proposal for Dec-19 must not appear as Dec-16 schedule; Dec-13 source recorded Dec-16 shows both dates."""
    now = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)
    monkeypatch.setattr(r3, "FIXED_NOW", now)

    db, ctx, manager, hooks, scope, domain, _ = await r3._build_real_stack(tmp_path)
    try:
        dec16_pm = datetime(2026, 12, 16, 14, 0, tzinfo=TZ).timestamp()
        rev_prop19 = await r3._add_native_source(
            db,
            scope,
            source_id="SRC-DEC16-PROP19",
            sender_id="owner-r3",
            text="今天下午约好12月19日去青峰山看雾凇",
            occurred_at=dec16_pm,
        )
        await r3._add_memory(
            db,
            domain,
            entry_id="MEM-PLAN-DEC19",
            payload={
                "memory_type": "commitment",
                "content": "12月16日下午约定12月19日去青峰山看雾凇",
                "continuity_status": "open",
                "_continuity_key": "hill-trip",
                "subject_id": "owner-r3",
                "importance": 0.8,
            },
            source_id="SRC-DEC16-PROP19",
            source_rev=rev_prop19,
            created_at=dec16_pm,
        )

        # F09a: Asking what is scheduled ON Dec 16 afternoon must NOT return the Dec-19 plan.
        res_sched16 = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-SCHED-16",
            query_text="定在12月16日下午的安排是什么",
            prior_contexts=[],
        )
        assert "MEM-PLAN-DEC19" not in res_sched16["initial_memory_ids"], (
            f"Dec-19 plan proposed on Dec-16 wrongly matched Dec-16 schedule: {res_sched16['initial_memory_ids']}"
        )

        # F09b: Asking what was proposed/talked about on Dec 16 afternoon SHOULD still find it.
        res_prop16 = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-PROP-16",
            query_text="12月16日下午提出了什么约定",
            prior_contexts=[],
        )
        assert "MEM-PLAN-DEC19" in res_prop16["initial_memory_ids"]

        # F11: A Dec-13 source recorded on Dec-16 must expose 2026-12-13 (not only recorded=2026-12-16) to the LLM.
        dec13_pm = datetime(2026, 12, 13, 13, 30, tzinfo=TZ).timestamp()
        rev_late = await r3._add_native_source(
            db,
            scope,
            source_id="SRC-DEC13-LATE",
            sender_id="owner-r3",
            text="13号下午聊完去海边看潮汐的事",
            occurred_at=dec13_pm,
        )
        await r3._add_memory(
            db,
            domain,
            entry_id="MEM-DEC13-LATE",
            payload={
                "memory_type": "event",
                "content": "聊完看海看潮汐的计划",
                "importance": 0.7,
            },
            source_id="SRC-DEC13-LATE",
            source_rev=rev_late,
            created_at=dec16_pm,
        )
        res_late = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-LATE-13",
            query_text="12月13日下午聊了看海吗",
            prior_contexts=[],
        )
        assert "MEM-DEC13-LATE" in res_late["initial_memory_ids"]
        assert "2026-12-13" in res_late["initial_evidence"], (
            f"Late-recorded Dec-13 memory hid its source date 2026-12-13 in LLM evidence: {res_late['initial_evidence']}"
        )
    finally:
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# T05 (F10): Fair multi-window quota allocation under uneven event counts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t05_multi_window_fair_quota_preserves_sparse_day_under_dense_day(
    tmp_path: Path, monkeypatch
):
    """F10: With 11 events on Dec-16 and 1 on Dec-13, both explicit & relative two-day comparisons must cover BOTH days."""
    now = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)
    monkeypatch.setattr(r3, "FIXED_NOW", now)

    db, ctx, manager, hooks, scope, domain, _ = await r3._build_real_stack(tmp_path)
    try:
        base_dec16 = datetime(2026, 12, 16, 13, 0, tzinfo=TZ).timestamp()
        for idx in range(10):
            ts = base_dec16 + idx * 600
            sid = f"SRC-DEC16-EXTRA-{idx}"
            rev_e = await r3._add_native_source(
                db,
                scope,
                source_id=sid,
                sender_id="owner-r3",
                text=f"12月16日下午额外聊天话题第{idx}条关于桌面整理与手工笔记",
                occurred_at=ts,
            )
            await r3._add_memory(
                db,
                domain,
                entry_id=f"MEM-DEC16-EXTRA-{idx}",
                payload={
                    "memory_type": "event",
                    "content": f"12月16日下午额外聊天话题第{idx}条关于桌面整理",
                    "importance": 0.7,
                },
                source_id=sid,
                source_rev=rev_e,
                created_at=ts,
            )

        for q_id, query in [
            ("Q-MW-EXP", "12月13日和12月16日下午分别聊了什么"),
            ("Q-MW-REV", "12月16日和12月13日下午分别聊了什么"),
            ("Q-MW-REL", "大前天和今天下午分别聊了什么"),
        ]:
            res = await r3._run_real_turn(
                db=db,
                ctx=ctx,
                hooks=hooks,
                scope=scope,
                domain=domain,
                message_id=q_id,
                query_text=query,
                prior_contexts=[],
            )
            ids = res["initial_memory_ids"]
            assert "MEM-DEC13-PM" in ids, (
                f"Sparse Dec-13 window evicted by dense Dec-16 events for {query!r}: {ids}"
            )
            assert any(
                mid == "MEM-DEC16-PM" or mid.startswith("MEM-DEC16-EXTRA-")
                for mid in ids
            ), f"Dec-16 window missing for {query!r}: {ids}"
            assert "MEM-DEC14-DIST" not in ids and "MEM-DEC15-DIST" not in ids
    finally:
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# T06 & Q01 (F12 & F15): Head date in >8192-char text + punctuation perf guard
# ---------------------------------------------------------------------------


def test_t06_head_date_survives_over_8500_chars_and_q01_punctuation_fast_path():
    """F12 + F15: head date in 8500-char context must survive; 8x8192 dense punctuation parses in <50ms."""
    now = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)
    long_head_date = "12月13日下午聊过书立。" + ("这是一段无关的背景补充说明。" * 650)
    assert len(long_head_date) > 8500

    intent_head = parse_time_intent(
        "那天下午聊了什么",
        now=now,
        context_text=(
            TemporalContextEntry(
                source_kind="quote",
                text=long_head_date,
                message_id="LONG-HEAD",
                turn_index=0,
            ),
        ),
    )
    assert intent_head.active and intent_head.display_start == "2026-12-13", (
        f"Head date in >8500-char text was truncated away: {intent_head}"
    )

    # F15 microbenchmark: 8x8192 chars of dense "收到。" with zero dates
    dense_chunk = ("收到。" * 2731)[:8192]
    dense_ctx = tuple(
        TemporalContextEntry(
            source_kind="history",
            text=dense_chunk,
            message_id=f"H-{i}",
            turn_index=i,
        )
        for i in range(8)
    )
    # Warm up once, then sample 5 runs and assert median < 50ms (baseline was ~526.5ms).
    parse_time_intent("那天下午聊了什么", now=now, context_text=dense_ctx)
    samples_ms = []
    for _ in range(5):
        t0 = time.perf_counter()
        res = parse_time_intent("那天下午聊了什么", now=now, context_text=dense_ctx)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res.context_source != "history"
    samples_ms.sort()
    median_ms = samples_ms[len(samples_ms) // 2]
    assert median_ms < 50.0, (
        f"Dense punctuation parse too slow: median={median_ms:.1f}ms (samples={samples_ms})"
    )
