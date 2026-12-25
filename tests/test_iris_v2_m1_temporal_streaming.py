"""Iris V.2 M1 regression suite: streaming long-text temporal extraction."""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from astrbot.core.companion.temporal import (
    TemporalContextEntry,
    extract_mentioned_windows,
    extract_salient_excerpt,
    parse_time_intent,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
FIXED_NOW = datetime(2026, 12, 16, 17, 0, 0, tzinfo=SHANGHAI)


def test_m1_doc_baseline_repro_all_four_lengths():
    expected = ("2026-12-15T04:00:00+00:00", "2026-12-15T10:00:00+00:00")
    for n in (0, 6000, 13000, 30000):
        query = "x" * n + "。昨天下午我们聊了什么？" + "y" * n
        res = parse_time_intent(query, now=FIXED_NOW)
        assert res.active is True, f"n={n} lost temporal window"
        assert (res.start_at, res.end_at) == expected, f"n={n} mismatch: {res}"


@pytest.mark.parametrize(
    "total_len",
    [4095, 4096, 4097, 16383, 16384, 16385, 32767, 32768, 32769, 65535, 65536, 65537, 131072],
)
@pytest.mark.parametrize("ratio", [0.1, 0.5, 0.9])
def test_m1_boundary_lengths_and_positions(total_len, ratio):
    marker = "。昨天下午我们聊了什么？"
    pad_total = max(0, total_len - len(marker))
    left = int(pad_total * ratio)
    right = pad_total - left
    query = ("a" * left) + marker + ("b" * right)
    res = parse_time_intent(query, now=FIXED_NOW)
    assert res.active is True
    assert res.start_at == "2026-12-15T04:00:00+00:00"
    assert res.end_at == "2026-12-15T10:00:00+00:00"


def test_m1_chunk_boundary_date_not_split_and_non_adjacent_not_glued():
    # Place date right across the 8192 chunk seam.
    left = "x" * 8188
    query = left + "。昨天下午我们聊了什么？" + ("y" * 20000)
    res = parse_time_intent(query, now=FIXED_NOW)
    assert res.active is True
    assert res.start_at == "2026-12-15T04:00:00+00:00"
    assert res.end_at == "2026-12-15T10:00:00+00:00"

    # Non-adjacent fragments "12月" at head and "15日" 50k chars later must NEVER glue into 12月15日.
    fake_glue = "12月" + ("z" * 50000) + "15日聊了什么？"
    res_fake = parse_time_intent(fake_glue, now=FIXED_NOW)
    assert res_fake.active is False


def test_m1_negation_correction_cancellation_and_quote_swap():
    long_pad = "p" * 20000
    query = (
        long_pad
        + "。不是昨天，后来改到南岸，取消的是周五那一场。12月13日下午聊了什么？"
        + long_pad
    )
    res = parse_time_intent(query, now=FIXED_NOW)
    assert res.active is True
    assert res.display_start == "2026-12-13"
    assert "2026-12-15" in res.excluded_days

    # Extract salient excerpt from >100k text preserves both mid-text corrections and dates.
    excerpt = extract_salient_excerpt(query, 320, preserve_dates=True, preserve_decisions=True)
    assert len(excerpt) <= 320
    assert "南岸" in excerpt
    assert "周五" in excerpt

    # Swap: short bare-period query + 100k quoted message with mid-text date anchor.
    huge_quote = ("q" * 50000) + "。12月13日我们去湖边散步，后来改到南岸。" + ("r" * 50000)
    ctx = (
        TemporalContextEntry(
            source_kind="quote",
            text=huge_quote,
            message_id="Q-100K",
            turn_index=0,
        ),
    )
    swapped = parse_time_intent("下午我们聊了什么？", now=FIXED_NOW, context_text=ctx)
    assert swapped.active is True
    assert swapped.display_start == "2026-12-13"
    assert swapped.context_source == "quote"

    # Reverse swap: 100k current question with date + short quote.
    short_ctx = (
        TemporalContextEntry(
            source_kind="quote",
            text="普通日常闲聊",
            message_id="Q-SHORT",
            turn_index=0,
        ),
    )
    rev_swapped = parse_time_intent(
        ("m" * 50000) + "。12月12日下午发生了什么？" + ("n" * 50000),
        now=FIXED_NOW,
        context_text=short_ctx,
    )
    assert rev_swapped.active is True
    assert rev_swapped.display_start == "2026-12-12"


def test_m1_weekday_and_overflow_partial_coverage_and_speed():
    # Wednesday 2026-12-16 -> Friday is 2026-12-18, Saturday is 2026-12-19.
    res_fri = parse_time_intent("周五有什么安排？", now=FIXED_NOW)
    assert res_fri.active is True
    assert res_fri.display_start == "2026-12-18"
    assert res_fri.target_mode == "scheduled"

    res_sat = parse_time_intent("周五约定改到周六了，周六有什么计划？", now=FIXED_NOW)
    assert res_sat.active is True
    assert res_sat.display_start == "2026-12-19"

    # Extract mentioned windows beyond 1000 chars.
    long_mem = ("k" * 5000) + "。后来改到12月19日周六在南岸见面。" + ("j" * 5000)
    windows = extract_mentioned_windows(long_mem, now=FIXED_NOW, allow_future=True)
    assert len(windows) >= 1

    # >64 temporal clauses triggers bounded partial_coverage while keeping explicit question.
    many = "".join(f"12月{(i % 10) + 1}日普通记录。" + ("w" * 120) for i in range(90))
    many += "昨天下午我们聊了什么？"
    t0 = time.perf_counter()
    res_over = parse_time_intent(many, now=FIXED_NOW)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert res_over.partial_coverage is True
    assert res_over.active is True
    assert res_over.display_start == "2026-12-15"
    assert elapsed_ms < 200
