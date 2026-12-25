"""Round 4 lifecycle reproducer and integration tests:
- History A->B->A chronological order (no dict.fromkeys collapse)
- Explicit quote priority (same/different message_id, punctuation equivalence, text-only quote outside context_source_ids)
- Long-text temporal boundary (239/240/241 chars & total > 1000 chars)
- Shared afternoon period distribution vs contiguous range & morning distractor exclusion
- Real ConversationManager SQLite history loading + OnLLMRequestEvent entry replay with redacted recall trace
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

import astrbot.core.companion.temporal as temporal_mod
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.companion.temporal import parse_time_intent
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.pipeline.context_utils import call_event_hook
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import (
    EventType,
    StarHandlerMetadata,
    star_handlers_registry,
)
from tests.test_iris_iv_round3_e2e_chain import (
    FIXED_NOW,
    TZ8,
    _add_memory,
    _add_native_source,
    _build_real_stack,
    _CapturingProvider,
    _DummyToolExecutor,
    _extract_evidence_from_payload,
    _FrozenDateTime,
    _make_event,
    _run_real_turn,
)


@pytest.mark.asyncio
async def test_r4_history_aba_order_quote_equivalence_and_text_only_quote_lookup(
    tmp_path, monkeypatch
):
    """Blocker 1 + Lifecycle #3: A->B->A preserves latest A; quote beats B even with identical text or without context_source_ids; explicit current date still wins."""
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)
    db, ctx, _, hooks, scope, domain, _ = await _build_real_stack(tmp_path)
    try:
        a, b = "再说说12月13日那次", "再说说12月16日那次"

        # 1. History A -> B -> A (no quote): latest A MUST NOT be collapsed back to index 0 by dict.fromkeys!
        r_aba = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id="ABA-1",
            query_text="那天下午聊了什么",
            prior_contexts=[
                {"role": "user", "content": a},
                {"role": "assistant", "content": "嗯"},
                {"role": "user", "content": b},
                {"role": "assistant", "content": "好"},
                {"role": "user", "content": a},
                {"role": "assistant", "content": "好的"},
            ],
            stale_bump_memory_id="MEM-DEC13-PM",
        )
        for stage in ("initial", "refreshed"):
            assert "MEM-DEC13-PM" in r_aba[stage + "_memory_ids"]
            assert "MEM-DEC16-PM" not in r_aba[stage + "_memory_ids"]
            assert "樱桃木书立" in r_aba[stage + "_evidence"]
            assert "银杏叶标本" not in r_aba[stage + "_evidence"]

        # 2. Text-only QQ quote: quote exists in SourceManager and current.reply_to points to it,
        #    even when request.context_source_ids is empty (matching astr_main_agent.py text-only quote path!)
        q_id = "QUOTE-TEXT-ONLY"
        await _add_native_source(
            db, scope, source_id=q_id, sender_id="owner-r3", text=a,
            occurred_at=FIXED_NOW.timestamp() - 300,
        )
        await _add_native_source(
            db, scope, source_id="TURN-TEXT-QUOTE", sender_id="owner-r3",
            text="那天下午聊了什么", occurred_at=FIXED_NOW.timestamp(), reply_to=[q_id],
        )
        ev_tq = _make_event("那天下午聊了什么", message_id="TURN-TEXT-QUOTE")
        req_tq = ProviderRequest(
            prompt="那天下午聊了什么",
            session_id=ev_tq.session_id,
            contexts=[
                {"role": "user", "content": a},
                {"role": "assistant", "content": "嗯"},
                {"role": "user", "content": b},
                {"role": "assistant", "content": "好"},
            ],
            system_prompt="You are Gemini.",
            model="gemini-4-neon-high",
            conversation=SimpleNamespace(cid="cid-tq", history="[]", token_usage=0),
        )
        req_tq.context_source_ids = ()  # text-only quote NOT pre-attached
        await hooks.prepare(ev_tq, req_tq)
        tq_ids = [
            item["memory_id"]
            for item in (ev_tq.get_extra("_companion_evidence_data") or {}).get("memory", [])
        ]
        assert "MEM-DEC13-PM" in tq_ids
        assert "MEM-DEC16-PM" not in tq_ids

        # 3. Quote with identical text under different message_id (with/without trailing "。")
        #    AND no-quote B->好->A->嗯 control produce identical Dec-13 selection!
        r_no_quote = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id="CTL-NOQUOTE",
            query_text="那天下午聊了什么",
            prior_contexts=[
                {"role": "user", "content": b},
                {"role": "assistant", "content": "好"},
                {"role": "user", "content": a},
                {"role": "assistant", "content": "嗯"},
            ],
        )
        r_diff_id_plain = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id="CTL-DIFFID-1",
            query_text="那天下午聊了什么",
            prior_contexts=[
                {"role": "user", "content": a},
                {"role": "assistant", "content": "嗯"},
                {"role": "user", "content": b},
                {"role": "assistant", "content": "好"},
            ],
            quoted_source=("QUOTE-DIFF-ID-A", a),
        )
        r_diff_id_punct = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id="CTL-DIFFID-2",
            query_text="那天下午聊了什么",
            prior_contexts=[
                {"role": "user", "content": a},
                {"role": "assistant", "content": "嗯"},
                {"role": "user", "content": b},
                {"role": "assistant", "content": "好"},
            ],
            quoted_source=("QUOTE-DIFF-ID-B", a + "。"),
        )
        assert (
            r_no_quote["initial_memory_ids"]
            == r_diff_id_plain["initial_memory_ids"]
            == r_diff_id_punct["initial_memory_ids"]
        )
        assert "MEM-DEC13-PM" in r_no_quote["initial_memory_ids"]
        assert "MEM-DEC16-PM" not in r_no_quote["initial_memory_ids"]

        # 4. Current query explicitly specifies Dec 16 -> MUST override quote A (Dec 13)!
        r_override = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id="EX-OVERRIDE",
            query_text="今天下午聊了什么",
            prior_contexts=[
                {"role": "user", "content": a},
                {"role": "assistant", "content": "嗯"},
            ],
            quoted_source=("QUOTE-OVR", a),
        )
        assert "MEM-DEC16-PM" in r_override["initial_memory_ids"]
        assert "MEM-DEC13-PM" not in r_override["initial_memory_ids"]
        assert "银杏叶标本" in r_override["initial_evidence"]
        assert "樱桃木书立" not in r_override["initial_evidence"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("pad_len", [239, 240, 241])
async def test_r4_long_text_boundary_239_240_241_and_over_1000(
    tmp_path, monkeypatch, pad_len
):
    """Blocker 2: Dates at char 239/240/241 AND total merged context > 1000 chars survive without enlarging injected private text."""
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)
    db, ctx, _, hooks, scope, domain, _ = await _build_real_stack(tmp_path)
    try:
        filler_unit = "平时整理笔记的普通文字。"
        long_pad = (filler_unit * ((pad_len // len(filler_unit)) + 2))[:pad_len]
        date_tail = "再说说12月13日那次"

        # 1. Exact 239/240/241 boundary inside quoted message (with Dec 16 in prior history)
        r_quote_long = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id=f"LONG-Q-{pad_len}",
            query_text="那天下午聊了什么",
            prior_contexts=[
                {"role": "user", "content": "再说说12月16日那次"},
                {"role": "assistant", "content": "好"},
            ],
            quoted_source=(f"QLONG-{pad_len}", long_pad + date_tail),
            stale_bump_memory_id="MEM-DEC13-PM",
        )
        for stage in ("initial", "refreshed"):
            assert "MEM-DEC13-PM" in r_quote_long[stage + "_memory_ids"]
            assert "MEM-DEC16-PM" not in r_quote_long[stage + "_memory_ids"]
            assert "樱桃木书立" in r_quote_long[stage + "_evidence"]
            assert "银杏叶标本" not in r_quote_long[stage + "_evidence"]

        # 2. Total context > 1000 chars (4 turns x 320 chars = 1280+ chars) with Dec 13 at the tail
        if pad_len == 241:
            long_filler_320 = ("普通聊天背景内容记录。" * 35)[:320]
            r_over_1k = await _run_real_turn(
                db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
                message_id="LONG-OVER-1K",
                query_text="那天下午聊了什么",
                prior_contexts=[
                    {"role": "user", "content": "12月16日那次" + long_filler_320},
                    {"role": "assistant", "content": long_filler_320},
                    {"role": "user", "content": long_filler_320},
                    {"role": "assistant", "content": long_filler_320},
                    {"role": "user", "content": long_filler_320 + "我想问的是12月13日那次"},
                    {"role": "assistant", "content": "好的"},
                ],
                stale_bump_memory_id="MEM-DEC13-PM",
            )
            for stage in ("initial", "refreshed"):
                assert "MEM-DEC13-PM" in r_over_1k[stage + "_memory_ids"]
                assert "MEM-DEC16-PM" not in r_over_1k[stage + "_memory_ids"]
                assert "樱桃木书立" in r_over_1k[stage + "_evidence"]
                assert "银杏叶标本" not in r_over_1k[stage + "_evidence"]
                # Verify private filler was NOT dumped into the companion evidence memo
                assert long_filler_320 not in r_over_1k[stage + "_evidence"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_r4_shared_afternoon_comparison_excludes_morning_and_differs_from_range(
    tmp_path, monkeypatch
):
    """Distinguish discrete afternoon-only comparison (excluding AM & intermediate-day distractors) from continuous date range."""
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)
    db, ctx, _, hooks, scope, domain, _ = await _build_real_stack(tmp_path)
    try:
        ts_13_am = datetime(2026, 12, 13, 10, 0, tzinfo=TZ8).timestamp()
        ts_16_am = datetime(2026, 12, 16, 9, 30, tzinfo=TZ8).timestamp()
        rev_13_am = await _add_native_source(
            db, scope, source_id="SRC-DEC13-AM", sender_id="owner-r3",
            text="12月13日上午聊了青釉茶杯", occurred_at=ts_13_am,
        )
        rev_16_am = await _add_native_source(
            db, scope, source_id="SRC-DEC16-AM", sender_id="owner-r3",
            text="12月16日上午聊了白瓷小碗", occurred_at=ts_16_am,
        )
        await _add_memory(
            db, domain, entry_id="MEM-DEC13-AM",
            payload={"memory_type": "event", "content": "12月13日上午聊了青釉茶杯"},
            source_id="SRC-DEC13-AM", source_rev=rev_13_am, created_at=ts_13_am,
        )
        await _add_memory(
            db, domain, entry_id="MEM-DEC16-AM",
            payload={"memory_type": "event", "content": "12月16日上午聊了白瓷小碗"},
            source_id="SRC-DEC16-AM", source_rev=rev_16_am, created_at=ts_16_am,
        )

        # Explicit "两天都只看下午" AND "12月13日和12月16日下午分别聊了什么" both restrict BOTH days to afternoon
        for idx, query in enumerate(
            (
                "12月13日和12月16日两天都只看下午，分别聊了什么",
                "12月13日和12月16日下午分别聊了什么",
            )
        ):
            intent = parse_time_intent(query, now=FIXED_NOW)
            assert intent.active is True
            assert len(intent.windows) == 2
            assert intent.windows[0] == ("2026-12-13T04:00:00+00:00", "2026-12-13T10:00:00+00:00")
            assert intent.windows[1] == ("2026-12-16T04:00:00+00:00", "2026-12-16T10:00:00+00:00")

            r = await _run_real_turn(
                db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
                message_id=f"SHARED-PM-{idx}",
                query_text=query,
            )
            assert "MEM-DEC13-PM" in r["initial_memory_ids"]
            assert "MEM-DEC16-PM" in r["initial_memory_ids"]
            assert "MEM-DEC13-AM" not in r["initial_memory_ids"]
            assert "MEM-DEC16-AM" not in r["initial_memory_ids"]
            assert "MEM-DEC14-DIST" not in r["initial_memory_ids"]
            assert "MEM-DEC15-DIST" not in r["initial_memory_ids"]
            assert "青釉茶杯" not in r["initial_evidence"]
            assert "白瓷小碗" not in r["initial_evidence"]

        # Contrast: continuous range "12月13日到12月16日聊了什么" MUST keep intermediate & morning records!
        range_intent = parse_time_intent("12月13日到12月16日聊了什么", now=FIXED_NOW)
        assert range_intent.active is True
        assert range_intent.windows == ()
        r_range = await _run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id="CONT-RANGE",
            query_text="12月13日到12月16日聊了什么",
        )
        assert "MEM-DEC15-DIST" in r_range["initial_memory_ids"]
        assert "MEM-DEC13-AM" in r_range["initial_memory_ids"]
        assert "MEM-DEC16-AM" in r_range["initial_memory_ids"]
        # Full page recall (limit=12) confirms BOTH Dec 14 and Dec 15 survive continuous range filtering
        full_range = await ctx.companion.recall(
            r_range["event"], "12月13日到12月16日聊了什么", limit=12, now=FIXED_NOW
        )
        full_range_ids = {item["memory_id"] for item in full_range}
        assert {"MEM-DEC13-AM", "MEM-DEC13-PM", "MEM-DEC14-DIST", "MEM-DEC15-DIST", "MEM-DEC16-AM", "MEM-DEC16-PM"} <= full_range_ids
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_r4_real_conversation_manager_and_on_llm_request_event_replay(
    tmp_path, monkeypatch
):
    """Real SQLite ConversationManager history loading -> OnLLMRequestEvent dispatch -> CompanionHooks -> ToolLoopAgentRunner -> Provider.text_chat, with redacted initial+refresh trace."""
    monkeypatch.setattr(temporal_mod, "datetime", _FrozenDateTime)
    db, ctx, _, hooks, scope, domain, _ = await _build_real_stack(tmp_path)
    conv_mgr = ConversationManager(db)

    async def on_llm_handler(event, request):
        await hooks.prepare(event, request)

    mod_path = "tests.test_iris_iv_round4_lifecycle_chain"
    handler_meta = StarHandlerMetadata(
        event_type=EventType.OnLLMRequestEvent,
        handler_full_name="tests.r4_on_llm_handler",
        handler_name="on_llm_handler",
        handler_module_path=mod_path,
        handler=on_llm_handler,
        event_filters=[],
        desc="Round 4 real OnLLMRequestEvent replay handler",
    )
    star_map[mod_path] = SimpleNamespace(
        name="r4_companion_replay",
        display_name="r4_companion_replay",
        activated=True,
        reserved=False,
    )
    star_handlers_registry.append(handler_meta)
    try:
        ev = _make_event("那天下午聊了什么", message_id="ONLLM-1")
        ev.plugins_name = None
        ev.trace = SimpleNamespace(record=lambda *_a, **_kw: None)

        # 1. Persist real history through ConversationManager into SQLite
        cid = await conv_mgr.new_conversation(ev.unified_msg_origin, platform_id="aiocqhttp")
        a, b = "再说说12月13日那次", "再说说12月16日那次"
        await conv_mgr.update_conversation(
            ev.unified_msg_origin,
            cid,
            history=[
                {"role": "user", "content": a},
                {"role": "assistant", "content": "嗯"},
                {"role": "user", "content": b},
                {"role": "assistant", "content": "好"},
            ],
        )
        loaded_conv = await conv_mgr.get_conversation(ev.unified_msg_origin, cid)
        assert loaded_conv is not None

        # Seed quoted source A and current message
        q_rev = await _add_native_source(
            db, scope, source_id="QUOTE-ONLLM", sender_id="owner-r3", text=a,
            occurred_at=FIXED_NOW.timestamp() - 180,
        )
        await _add_native_source(
            db, scope, source_id="ONLLM-1", sender_id="owner-r3",
            text="那天下午聊了什么", occurred_at=FIXED_NOW.timestamp(), reply_to=["QUOTE-ONLLM"],
        )

        req = ProviderRequest(
            prompt="那天下午聊了什么",
            session_id=ev.session_id,
            contexts=json.loads(loaded_conv.history),
            system_prompt="You are Gemini.",
            model="gemini-4-neon-high",
            conversation=loaded_conv,
        )
        req.context_source_ids = (("QUOTE-ONLLM", q_rev),)

        # 2. Dispatch through real call_event_hook(OnLLMRequestEvent)
        aborted = await call_event_hook(ev, EventType.OnLLMRequestEvent, req)
        assert aborted is False

        provider = _CapturingProvider()
        runner = ToolLoopAgentRunner()
        await runner.reset(
            provider=provider,
            request=req,
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=ctx)),
            tool_executor=_DummyToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=False,
        )
        async for _ in runner.step():
            pass

        initial_evidence = _extract_evidence_from_payload(provider.captured_payloads[-1])
        assert "樱桃木书立" in initial_evidence
        assert "银杏叶标本" not in initial_evidence

        # Verify redacted initial trace exists and contains zero raw user text
        init_trace = ev.get_extra("_companion_recall_trace")
        assert isinstance(init_trace, dict)
        assert init_trace["stage"] == "initial"
        assert init_trace["source_kind"] == "quote"
        assert init_trace["window"]["display_start"] == "2026-12-13"
        assert init_trace["window"]["display_end"] == "2026-12-13"
        assert "MEM-DEC13-PM" in init_trace["selected_ids"]
        assert "MEM-DEC16-PM" not in init_trace["selected_ids"]
        assert a not in json.dumps(init_trace, ensure_ascii=False)

        # 3. Force stale revision in SQLite and verify refresh pass + refreshed trace
        from sqlalchemy import update

        from astrbot.core.db.po import CompanionHead, CompanionRevision

        async with db.get_db() as session:
            head = await session.get(CompanionHead, (domain, "memory", "MEM-DEC13-PM"))
            assert head is not None
            cur_rev = int(head.revision)
            row = await session.get(CompanionRevision, (domain, "memory", "MEM-DEC13-PM", cur_rev))
            assert row is not None
            session.add(
                CompanionRevision(
                    domain=domain, kind="memory", entry_id="MEM-DEC13-PM",
                    revision=cur_rev + 1, payload=row.payload,
                    source_refs=row.source_refs, created_at=row.created_at,
                )
            )
            await session.execute(
                update(CompanionHead)
                .where(
                    CompanionHead.domain == domain,
                    CompanionHead.kind == "memory",
                    CompanionHead.entry_id == "MEM-DEC13-PM",
                )
                .values(revision=cur_rev + 1)
            )
            await session.commit()

        runner2 = ToolLoopAgentRunner()
        await runner2.reset(
            provider=provider,
            request=req,
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=ctx)),
            tool_executor=_DummyToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=False,
        )
        async for _ in runner2.step():
            pass

        refreshed_evidence = _extract_evidence_from_payload(provider.captured_payloads[-1])
        assert "樱桃木书立" in refreshed_evidence
        assert "银杏叶标本" not in refreshed_evidence
        ref_trace = ev.get_extra("_companion_recall_trace")
        assert isinstance(ref_trace, dict)
        assert ref_trace["stage"] == "refresh"
        assert ref_trace["source_kind"] == "quote"
        assert ref_trace["window"]["display_start"] == "2026-12-13"
        assert "MEM-DEC13-PM" in ref_trace["selected_ids"]
    finally:
        star_handlers_registry.remove(handler_meta)
        star_map.pop(mod_path, None)
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_r4_life_memory_consumer_supersedes_keyed_events_and_skips_cancelled(tmp_path):
    """Lifecycle #5: Autonomous life / REM memory consumption supersedes keyed events and skips cancelled plans."""
    from astrbot.core.companion.life import _owner_private_context

    db, ctx, _manager, _hooks, scope, domain, _ = await _build_real_stack(tmp_path)
    try:
        ts_old = datetime(2026, 12, 15, 13, 0, tzinfo=TZ8).timestamp()
        ts_new = datetime(2026, 12, 15, 16, 0, tzinfo=TZ8).timestamp()
        rev_old = await _add_native_source(
            db, scope, source_id="LIFE-OLD", sender_id="owner-r3",
            text="青色书签", occurred_at=ts_old,
        )
        rev_new = await _add_native_source(
            db, scope, source_id="LIFE-NEW", sender_id="owner-r3",
            text="铜色书签", occurred_at=ts_new,
        )
        await _add_memory(
            db, domain, entry_id="LIFE-BM-OLD",
            payload={
                "memory_type": "event",
                "_continuity_key": "bookmark:color",
                "subject_id": "owner-r3",
                "content": "决定选青色书签",
            },
            source_id="LIFE-OLD", source_rev=rev_old, created_at=ts_old,
        )
        await _add_memory(
            db, domain, entry_id="LIFE-BM-NEW",
            payload={
                "memory_type": "event",
                "_continuity_key": "bookmark:color",
                "subject_id": "owner-r3",
                "content": "最终改成铜色书签",
            },
            source_id="LIFE-NEW", source_rev=rev_new, created_at=ts_new,
        )
        await _add_memory(
            db, domain, entry_id="LIFE-CANCELLED",
            payload={
                "memory_type": "event",
                "continuity_status": "cancelled",
                "content": "已取消的旧滑雪安排",
            },
            source_id="LIFE-NEW", source_rev=rev_new, created_at=ts_new,
        )
        life_ctx, _ = await _owner_private_context(
            ctx,
            "2026-12-16",
            "2026-12-15",
            FIXED_NOW,
            {},
            rem_domain=domain,
        )
        summaries = [item.get("summary", "") for item in life_ctx.get("rem_records", [])]
        assert any("铜色书签" in s for s in summaries)
        assert not any("青色书签" in s for s in summaries)
        assert not any("已取消的旧滑雪安排" in s for s in summaries)
    finally:
        await db.engine.dispose()
