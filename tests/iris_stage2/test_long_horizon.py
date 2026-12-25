"""180 synthetic days with explicit maintenance passes, not an online soak test."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.agent.message import (
    Message,
    bind_checkpoint_messages,
    dump_messages_with_checkpoints,
)
from astrbot.core.companion.consolidation import record_consolidation_turn
from astrbot.core.companion.summaries import HistorySummaries
from astrbot.core.companion.vector_index import MemoryVectorIndex
from astrbot.core.companion.vector_reads import CompanionVectorReads
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)

SHANGHAI = timezone(timedelta(hours=8))


def _day_ts(day_num: int, hour: int = 20) -> float:
    return (
        datetime(2026, 6, 1, hour, 0, tzinfo=SHANGHAI) + timedelta(days=day_num - 1)
    ).timestamp()


@pytest.mark.asyncio
async def test_continuous_180_day_real_memory_evolution_and_qq_recall(
    tmp_path: Path, monkeypatch
):
    """Use durable daily inputs, consolidation, summaries, revocation and a cold reopen.

    Synthetic messages carry the calendar. Maintenance is triggered explicitly;
    all model calls are local. No delivery or real-time scheduling is inferred.
    """
    batches = []
    generations = []
    provider = SimpleNamespace(
        provider_config={"id": "summary-test"},
        get_model=lambda: "offline",
    )

    async def summarize(*, contexts, provider_guard, **kwargs):
        assert provider_guard(provider)
        generations.append([msg.content for msg in contexts])
        token = (
            "EARLY_MONTH"
            if "MARKER_DAY1_REVOKED_SECRET" in str(contexts)
            else "LATER_MONTH"
        )
        return LLMResponse(role="assistant", completion_text=token)

    async def consolidate(_system, prompt):
        payload = json.loads(prompt)
        rows = payload.get("batch", [])
        if rows:
            batches.append([item["message_id"] for item in rows])
        return json.dumps(
            {
                "memory_reviewed": True,
                "memories": [
                    {
                        "type": "preference"
                        if item["message_id"] == "day-30"
                        else "event",
                        "key": item["message_id"],
                        "content": item["text"],
                        "source_ids": [item["message_id"]],
                    }
                    for item in rows
                ],
            }
        )

    async def reopen():
        db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
            tmp_path, monkeypatch
        )
        ctx = companion.context
        ctx.llm_generate = summarize
        ctx.get_provider_by_id = lambda pid: provider if pid == "summary-test" else None
        ctx.companion_configuration["memory"]["retrieval"] = {
            "mode": "basic",
            "embedding_enabled": False,
        }
        ctx.companion_vectors = vectors = CompanionVectorReads(ctx)
        return db, sources, companion, soul, hooks, refs, HistorySummaries(ctx), vectors

    async def close():
        await summaries.close()
        await vectors.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()

    async def authorized(ev, cid):
        return cid == conversation_id and companion.domain(ev) == OWNER_DM

    route = {"provider": provider, "instruction": "", "authorize": authorized}
    db, sources, companion, soul, hooks, refs, summaries, vectors = await reopen()
    try:
        manager = ConversationManager(db)
        history = []
        texts = {
            1: "这只青瓷小猫杯就叫它茶杯督军吧。我一直喝热美式",
            2: "后来要撤回的旧提示 MARKER_DAY1_REVOKED_SECRET",
            30: "最近不喝热美式了，改喝桂花乌龙茶",
        }
        for day in range(1, 181):
            mid = f"day-{day}"
            body = texts.get(day, f"散步听歌看云，第{day}天")
            event = _make_qq_event(
                companion.context,
                OWNER_DM,
                message_id=mid,
                sender_id=OWNER_ID,
                text=body,
            )
            event.message_obj.raw_message["time"] = int(_day_ts(day))
            frozen = sources.freeze(event)
            assert (await sources.record(frozen))["state"] == "recorded"
            if day == 1:
                conversation_id = await manager.new_conversation(
                    event.unified_msg_origin,
                    event.get_platform_id(),
                    persona_id=PERSONA,
                )
                await seed_real_source(
                    db,
                    sources,
                    event,
                    "d1_cat_reply",
                    sender_id=SELF_ID,
                    text="以后茶杯督军专门守着你的茶 MARKER_DAY1_TEACUP_GENERAL",
                    reply_to=[mid],
                    occurred_at=_day_ts(day) + 20,
                )
            prepared = await companion.prepare(event)
            event.set_extra("_companion_prepared", prepared)
            recorded = await record_consolidation_turn(companion, event, prepared)
            assert recorded["state"] == "committed"
            pair = [
                Message(role="user", content=body),
                Message(role="assistant", content=f"第{day}天"),
            ]
            companion.history.bind_tail(event, pair, prefix_length=0)
            history.extend(pair)
            # Binding indices refer to the archive, so take the delta only after serialization.
            delta = dump_messages_with_checkpoints(history)[-2:]
            assert await manager.append_conversation_messages(
                event.unified_msg_origin,
                conversation_id,
                delta,
                expected_persona_id=PERSONA,
            )
            if day % 15 == 0:
                result = await companion.consolidator.consolidate(
                    event,
                    llm_call=consolidate,
                    batch_size=15,
                    now=_day_ts(day),
                    update_dossier=False,
                )
                assert result["reviewed_count"] == 15, result
                assert len(result["memories"]) == 15
                assert set(batches[-1]) == {
                    f"day-{d}" for d in range(day - 14, day + 1)
                }
            if day % 30 == 0:
                summary = await summaries.prepare(
                    event,
                    conversation_id,
                    start=2 * (day - 30),
                    stop=2 * day,
                    **route,
                )
                assert summary["state"] == "complete", summary
                assert len(summary["source_refs"]) == 30
                assert len(generations[-1]) == 60
            if day == 90:
                saved = await db.get_conversation_by_id(cid=conversation_id)
                before = await summaries.project(
                    event,
                    conversation_id,
                    bind_checkpoint_messages(saved.content),
                    **route,
                )
                assert len(before) == 6
                assert "EARLY_MONTH" in str(before)
                old = await companion.recall(
                    event, "MARKER_DAY1_REVOKED_SECRET", for_injection=True
                )
                assert any(
                    "MARKER_DAY1_REVOKED_SECRET" in row["content"] for row in old
                )
                receipt = await sources.record(
                    SourceObservation(sources._scope(event), "day-2", "revoke")
                )
                assert receipt["state"] == "revoked"
                await close()
                (
                    db,
                    sources,
                    companion,
                    soul,
                    hooks,
                    refs,
                    summaries,
                    vectors,
                ) = await reopen()
                manager = ConversationManager(db)
                history = bind_checkpoint_messages(
                    (await db.get_conversation_by_id(cid=conversation_id)).content
                )
                await summaries.recover()
                await vectors.indexer.recover()
            if day in (91, 180):
                maintenance = await vectors.indexer.rebuild_scope(event)
                assert maintenance["state"] == "rebuilt", maintenance
                assert maintenance["integrity"]["sqlite_ok"]
                assert maintenance["integrity"]["fts_ok"]
                assert (
                    maintenance["integrity"]["canonical_count"]
                    == (90 if day == 91 else 180) - 1
                )
        assert len(batches) == 12
        assert len(generations) == 6
        saved = await db.get_conversation_by_id(cid=conversation_id)
        canonical = bind_checkpoint_messages(saved.content)
        assert len(canonical) == 360
        after = await summaries.project(event, conversation_id, canonical, **route)
        assert "EARLY_MONTH" not in str(after)
        assert sum("LATER_MONTH" in str(msg.content) for msg in after) == 5
        assert len(after) == 70
        # A reopened summary with the same source range must not generate a second bill.
        reusable = await summaries.prepare(
            event, conversation_id, start=60, stop=120, **route
        )
        assert reusable["state"] == "complete"
        assert len(generations) == 6

        question = "茶杯督军还在吗？我现在爱喝什么茶来着？"
        ev180 = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="ask180",
            sender_id=OWNER_ID,
            text=question,
        )
        ev180.message_obj.raw_message["time"] = int(_day_ts(180, 21))
        await sources.record(sources.freeze(ev180))
        request = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await hooks.prepare(ev180, request)
        memo = _request_evidence_text(request)
        assert "青瓷小猫杯" in memo
        assert "MARKER_DAY1_TEACUP_GENERAL" in memo
        assert "桂花乌龙茶" in memo, [
            r.get("content")
            for r in await companion.recall(ev180, question, for_injection=True)
        ]
        assert "MARKER_DAY1_REVOKED_SECRET" not in memo
        revoked = await companion.recall(
            ev180, "MARKER_DAY1_REVOKED_SECRET", for_injection=True
        )
        assert not any(
            "MARKER_DAY1_REVOKED_SECRET" in row["content"] for row in revoked
        )
    finally:
        await close()


def test_vector_index_rejects_mismatched_dimension_and_bad_hash():
    """#25: MemoryVectorIndex._valid_complete_values rejects old-dimension vectors and hash mismatches."""
    idx = MemoryVectorIndex.__new__(MemoryVectorIndex)
    ident = hashlib.sha256(
        json.dumps(["m1", "r1", "cfg1", "txt1"], separators=(",", ":")).encode()
    ).hexdigest()
    good_job = SimpleNamespace(
        state="complete",
        memory_id="m1",
        memory_revision="r1",
        configuration_hash="cfg1",
        text_hash="txt1",
        identity=ident,
        values=json.dumps([0.2, 0.4, 0.6, 0.8]),
        dimension=4,
    )
    assert idx._valid_complete_values(good_job, dim=4) == (0.2, 0.4, 0.6, 0.8)
    # Dimension switched to 8 -> old 4-dim vector MUST be rejected!
    assert idx._valid_complete_values(good_job, dim=8) is None
    # Corrupted identity hash -> MUST be rejected!
    bad_job = SimpleNamespace(**{**good_job.__dict__, "identity": "0" * 64})
    assert idx._valid_complete_values(bad_job, dim=4) is None
