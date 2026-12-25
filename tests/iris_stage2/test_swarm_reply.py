"""Two closely spaced QQ replies on a populated database, offline endpoints only."""

import asyncio
import gc
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.vector_reads import CompanionVectorReads
from astrbot.core.provider.sources.vllm_rerank_source import VLLMRerankProvider
from tests.iris_stage2 import swarm_scale as scale
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue
from tests.iris_stage2.test_qq_turn import OWNER_ID, PERSONA, SELF_ID, seed_real_source

DIALOGUE = (
    "看完展览要到下午两点才能回去",
    "结束就回去",
    "我说过什么时候回来呀",
    "那我们还赶得上电影吗",
)
SAMPLES = (
    "exhibition",
    "cinnamon",
    "painting",
    "butterfly",
    "meteor",
    "nebula",
    "horizon",
    "lantern",
)


@pytest.mark.asyncio
async def test_context_and_ack_on_large_history(tmp_path, monkeypatch):
    """Drive both admissions from OneBot event conversion through final delivery."""
    requests = []

    @asynccontextmanager
    async def rank(_url, **kwargs):
        docs = kwargs["json"]["documents"]
        requests.append(len(docs))
        # Exercise both a provider timeout and a successful ranking.
        if len(requests) == 1:
            raise TimeoutError("offline ranker")
        result = [
            {"index": i, "relevance_score": (i + 1) / (1 + len(docs))}
            for i in reversed(range(len(docs)))
        ]
        yield SimpleNamespace(
            status=200,
            raise_for_status=lambda: None,
            read=AsyncMock(return_value=json.dumps({"results": result}).encode()),
            json=AsyncMock(return_value={"results": result}),
        )

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        h,
        scheduler,
        provider,
        times,
    ):
        ctx = h.ctx
        ranker = VLLMRerankProvider({"id": "offline_rank", "type": "vllm_rerank"}, {})
        monkeypatch.setattr(ranker.client, "post", rank)
        succeeded = []
        original = ranker.rerank

        async def submitted(*args, **kwargs):
            items = await original(*args, **kwargs)
            succeeded.append(len(items))
            return items

        monkeypatch.setattr(ranker, "rerank", submitted)
        other = ctx.get_provider_by_id
        ctx.get_provider_by_id = lambda key: (
            ranker if key == "offline_rank" else other(key)
        )
        ctx.companion_configuration["memory"].update(
            enabled=True,
            memory_injection={"enabled": True, "top_k": 8, "max_chars": 4800},
            retrieval={
                "mode": "auto",
                "embedding_enabled": False,
                "rerank_provider_id": "offline_rank",
            },
            retrieval_advanced={"rerank_timeout_ms": 2000},
        )
        ctx.companion_actions = HostActions(ctx.companion)
        ctx.companion_vectors = CompanionVectorReads(ctx)
        try:
            from tests.iris_stage2 import test_autonomy_pipeline as pipeline

            now = int(time.time())
            monkeypatch.setattr(
                pipeline, "_EVENING", datetime.fromtimestamp(now - 8900)
            )

            def allow(_event, row, _grant):
                return row.get("state") == "available"

            for namespace in ("desk_synth", "diary_synth"):
                h.sources.external_source_policies[namespace] = allow
            for i, tag in enumerate(SAMPLES):
                body = f"{DIALOGUE[2]} {DIALOGUE[3]} {tag}_fixture"
                event = await h.incoming_event(8500 + i, body)
                event.set_extra("_trace_persona_id", PERSONA)
                mid = str(event.message_obj.message_id)
                await seed_real_source(
                    h.db,
                    h.sources,
                    event,
                    mid,
                    sender_id=OWNER_ID,
                    text=body,
                    occurred_at=now - 24000 + i,
                )
                await ctx.companion.remember(
                    event,
                    await ctx.companion.prepare(event),
                    [
                        {
                            "type": "fact",
                            "key": mid,
                            "content": body,
                            "source_ids": [mid],
                        }
                    ],
                    automatic=False,
                )
            data = scale.build_valid_scale_payload(
                scope=h.sources._scope(event),
                persona_id=PERSONA,
                owner_id=OWNER_ID,
                self_id=SELF_ID,
                base_ts=now - 25000,
            )
            seeded = scale.seed_valid_sources_and_dag(
                Path(str(h.db.engine.url.database)), data
            )
            rows = data["messages"]
            rows[680]["_source_binding"]["external_refs"].append(seeded["diamond_root"])
            rows[679]["_source_binding"]["base"] = 69
            users = [r for r in rows[-90:] if r["role"] == "user"]
            dates = []
            for i, (row, delta) in enumerate(
                zip((users[-6], users[-4]), (13303, 10278), strict=True)
            ):
                body = DIALOGUE[i]
                mid = str(8600 + i)
                dates.append(
                    datetime.fromtimestamp(now - delta).astimezone().isoformat()
                )
                rev = await seed_real_source(
                    h.db,
                    h.sources,
                    event,
                    mid,
                    sender_id=OWNER_ID,
                    text=body,
                    occurred_at=now - delta,
                )
                row["content"] = body
                row["_source_binding"]["source_refs"].append([mid, rev])
            await h.db.update_conversation(h.cid, content=rows)
            del data, rows, users
            pauses = []

            def collect(phase, info):
                if info["generation"] == 2:
                    pauses.append((phase, time.perf_counter()))

            gc.callbacks.append(collect)
            try:
                for i in range(2):
                    times.clear()
                    pauses.clear()
                    turn = await h.incoming_event(8900 + 83 * i, DIALOGUE[2 + i])
                    provider.response = {
                        "choice": "continue",
                        "delivery": "text",
                        "reply": f"reply_{i}",
                        "private": {},
                    }
                    times["dispatch"] = time.perf_counter()
                    await asyncio.wait_for(scheduler.execute(turn), 90)
                    times["end"] = time.perf_counter()
                    elapsed = {
                        name: round((v - times["dispatch"]) * 1000, 1)
                        for name, v in times.items()
                    }
                    elapsed["gc2_ms"] = round(
                        1000
                        * sum(b[1] - a[1] for a, b in zip(pauses[::2], pauses[1::2])),
                        1,
                    )
                    print("IRIS_ROUTE", i, elapsed, requests, flush=True)
                    assert times["accepted"] <= times["provider"] <= times["first_ack"]
                    assert len(h.generations) == i + 1 and len(requests) == i + 1
                    contexts = h.generations[-1]["contexts"]
                    text = str(contexts)
                    timed = turn.get_extra("_timeline_last_attempt", {}).get(
                        "timed_inputs", 0
                    )
                    recalled = sum(f"{tag}_fixture" in text for tag in SAMPLES)
                    print("IRIS_CONTEXT", len(contexts), timed, recalled, flush=True)
                    assert "msg_0680" in text and len(contexts) >= 155
                    assert all(body in text for body in DIALOGUE[:2])
                    assert succeeded == [8] * i
                    assert recalled == 8 and timed >= 2
                    from astrbot.core.utils.turn_timing import get_turn_timing

                    trace = get_turn_timing(turn)
                    assert trace.ttfb_ms is None and trace.body_ms is None
                    assert (trace.rerank_headers_ms is not None) == bool(i)
                    assert (trace.rerank_body_ms is not None) == bool(i)
                    assert (
                        trace.attempt_count == 1
                        and trace.attempts[0]["kind"] == "model"
                    )
                    assert all(stamp in text for stamp in dates)
                    assert turn.get_extra("_host_conversation_reply_accepted") is True
                    if i:
                        assert "reply_0" in text
            finally:
                gc.callbacks.remove(collect)
        finally:
            await ranker.terminate()
            await ctx.companion_vectors.close()
            await ctx.companion_actions.close()


@pytest.mark.asyncio
async def test_burst_diagnostics_exclude_channel_identifiers(tmp_path, monkeypatch):
    from astrbot.core.utils.turn_timing import get_turn_timing

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _,
    ):
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "OK",
            "private": {},
        }
        first = await host.incoming_event(78132191, "first half")
        second = await host.incoming_event(78132192, "second half")

        async def follow():
            await asyncio.sleep(0.45)
            await scheduler.execute(second)

        await asyncio.gather(scheduler.execute(first), follow())
        trace = get_turn_timing(first)
        details = trace.summary(include_details=True)
        assert len(host.generations) == 1 and len(details["merged_inputs"]) == 1
        assert details["input_group"] == trace.turn_id
        assert (
            details["merged_inputs"][0]["input_id"] == get_turn_timing(second).turn_id
        )
        assert "78132192" not in json.dumps(details)
        assert details["merged_inputs"][0]["inbound_wall_s"] > 0


@pytest.mark.asyncio
async def test_decision_then_model_have_distinct_attempts(tmp_path, monkeypatch):
    import httpx

    from astrbot.core.companion import participation
    from astrbot.core.provider.decision import DecisionService
    from astrbot.core.provider.sources.system_one_decision_source import (
        SystemOneDecisionProvider,
    )
    from astrbot.core.utils.turn_timing import get_turn_timing
    from tests.test_participation_decision_provider import _FakeProviderManager

    seen = []

    async def handler(request):
        seen.append("decision")
        return httpx.Response(
            200,
            json={
                "model": "local",
                "answers": {
                    "answer": {
                        "type": "choice",
                        "choice": "o1",
                        "confidence": 0.8,
                        "probabilities": {"o1": 0.9, "o2": 0.1},
                    }
                },
            },
        )

    decision = SystemOneDecisionProvider(
        {
            "id": "local",
            "api_base": "https://example.invalid/v1/systemone",
            "model": "local",
            "key": "standin",
            "timeout": 2,
            "total_timeout": 4,
        },
        {},
        transport=httpx.MockTransport(handler),
    )
    try:
        async with scheduled_dialogue(tmp_path, monkeypatch, stream=True) as (
            host,
            scheduler,
            provider,
            _,
        ):
            provider.response = {
                "choice": "continue",
                "delivery": "text",
                "reply": "OK",
                "private": {},
            }
            first = await host.incoming_event(7821301, "more")
            before = host.ctx.companion_hooks.input_journal.accept

            async def enrich(*a, **kw):
                ticket = await before(*a, **kw)
                if ticket is not None and not seen:
                    await DecisionService(_FakeProviderManager(decision)).choose(
                        participation._GROUP_JOIN_DECISION_QUESTION,
                        participation._GROUP_JOIN_DECISION_CRITERIA,
                        state={"messages": [{"line": 1, "text": "hello", "new": True}]},
                    )
                return ticket

            monkeypatch.setattr(
                host.ctx.companion_hooks.input_journal, "accept", enrich
            )
            await scheduler.execute(first)
            assert len(host.generations) == 1 and seen == ["decision"]
            details = get_turn_timing(first).summary(include_details=True)
            assert [r["kind"] for r in details["attempt_details"]] == [
                "decision",
                "model",
            ]
            assert details["attempts"] == 2 and details["retries"] == 0
    finally:
        await decision.terminate()


@pytest.mark.asyncio
async def test_real_retry_then_tool_continuation(tmp_path, monkeypatch):
    from astrbot.core.exceptions import EmptyModelOutputError
    from astrbot.core.utils.turn_timing import get_turn_timing

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _,
    ):
        seen = []

        async def tool(*args, **kwargs):
            seen.append("tool")
            return "local result"

        host.ctx.get_llm_tool_manager().add_func("observe_turn", [], "Observe", tool)
        provider.offer_tool = True
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "OK",
            "private": {},
        }
        request = provider.text_chat

        async def flaky(**kwargs):
            seen.append("request")
            if len(seen) == 1:
                raise EmptyModelOutputError("local empty response")
            return await request(**kwargs)

        monkeypatch.setattr(provider, "text_chat", flaky)
        turn = await host.incoming_event(7821302, "look")
        await scheduler.execute(turn)
        assert seen == ["request", "request", "tool", "request"]
        assert turn.get_extra("_host_conversation_reply_accepted")
        trace = get_turn_timing(turn)
        assert trace.retry_count == 1 and trace.tool_loop_steps == 1
        assert [
            (item["is_retry"], item["tool_loop_step"], item["status"])
            for item in trace.attempts
        ] == [(False, 0, "error"), (True, 0, "ok"), (False, 1, "ok")]
