"""Parser, ambiguity and in-memory tracker unit checks. See test_autonomy_pipeline for effects."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.companion import life
from astrbot.core.companion_hooks import CompanionHooks


def test_life_decision_parser_accepts_native_actions_and_rejects_invalid_payloads():
    raw_silent = json.dumps(
        {"action": "stay_silent", "thought": "先安静待一会儿"}, ensure_ascii=False
    )
    dec_silent = life.parse_life_decision(raw_silent, require_action=True)
    assert dec_silent is not None
    assert dec_silent["action"] == "stay_silent"

    raw_plan = json.dumps(
        {
            "action": "accept_public_plan",
            "activity": "继续画星空草图",
            "location": "书房",
        },
        ensure_ascii=False,
    )
    dec_plan = life.parse_life_decision(raw_plan, require_action=True)
    assert dec_plan is not None
    assert dec_plan["action"] == "accept_public_plan"

    for bad_raw in (
        "",
        '{"action": "speak", "message": "半截',
        '{"action": "speak", "message": "hi"} {"action": "stay_silent"}',
        '{"thought": "no action field at all"}',
    ):
        with pytest.raises(life.LifeProviderError):
            life.parse_life_decision(bad_raw, require_action=True)


def test_short_reply_resolution_distinguishes_ambiguous_and_targeted_replies():
    from astrbot.core.companion.reference_resolver import resolve_turn_references

    history = [
        {
            "source_id": "m_prop_1",
            "revision": "r1",
            "role": "assistant",
            "sender_id": "100",
            "text": "待会儿要不要我提醒你吃晚饭？",
            "authorized": True,
            "confirmed_delivery": True,
        },
        {
            "source_id": "m_prop_2",
            "revision": "r1",
            "role": "assistant",
            "sender_id": "100",
            "text": "要不要把刚才的草图发到书桌？",
            "authorized": True,
            "confirmed_delivery": True,
        },
    ]

    # Minimal "嗯" with 2 open questions (#79) -> ambiguous, NEVER authorizes 2 actions at once!
    ack = resolve_turn_references("嗯", history_turns=history, current_sender_id="200")
    assert ack["short_response"]["ambiguous"] is True
    assert ack["short_response"]["authorized_action_count"] == 0

    # Scoped "算了" replying specifically to m_prop_1 (#78) -> reviews ONLY m_prop_1, never cancels unrelated tasks!
    dismiss = resolve_turn_references(
        "算了", reply_to_id="m_prop_1", history_turns=history, current_sender_id="200"
    )
    assert dismiss["short_response"]["bound_target"]["source_id"] == "m_prop_1"
    assert dismiss["short_response"]["cancel_unrelated_tasks"] is False
    assert dismiss["short_response"]["review_target_only"] is True


@pytest.mark.asyncio
async def test_hook_recreation_does_not_inherit_an_in_memory_reservation(
    tmp_path: Path,
):
    """Check tracker lifetime only. This does not exercise delivery or topic selection."""
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.source_manager import SourceManager

    db = SQLiteDatabase(str(tmp_path / "echo_a03.db"))
    await db.initialize()
    try:
        ctx = SimpleNamespace(sources=SourceManager(db))
        hooks1 = CompanionHooks(ctx)
        try:
            # Confirm production CompanionHooks keeps EchoExposureTracker in-memory (no hidden DB lock-out)
            assert getattr(hooks1.echo_exposure_tracker, "_store", None) is None
            assert getattr(hooks1.echo_exposure_tracker, "_db_path", None) is None

            ok_first = hooks1.echo_exposure_tracker.reserve(
                scope_key="scope-a",
                persona_id="Gemini",
                ref_id="ref-topic-1",
                now_ts=1_700_000_000.0,
                local_date="2026-12-16",
            )
            assert ok_first is True
        finally:
            await hooks1.close()

        # A new hooks instance has no pending reservation from the previous instance.
        hooks2 = CompanionHooks(ctx)
        try:
            ok_after_restart = hooks2.echo_exposure_tracker.reserve(
                scope_key="scope-a",
                persona_id="Gemini",
                ref_id="ref-topic-1",
                now_ts=1_700_000_100.0,
                local_date="2026-12-16",
            )
            assert ok_after_restart is True
        finally:
            await hooks2.close()
    finally:
        await db.engine.dispose()
