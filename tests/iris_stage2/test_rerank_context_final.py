"""Check reranked evidence at the real scheduler-to-provider boundary."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import TextPart
from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.input_journal import HostInputSubmission
from astrbot.core.companion.memory_references import NAMESPACE
from astrbot.core.companion.vector_reads import CompanionVectorReads
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.exceptions import NativeInputRecalled
from astrbot.core.provider.provider import EmbeddingProvider
from astrbot.core.provider.sources.vllm_rerank_source import VLLMRerankProvider
from astrbot.core.utils import turn_timing
from tests.iris_stage2.test_iris_iv_self_memory_m01_m16 import (
    _attach_notes,
    _run_prepare,
)
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "stream", "preferred"),
    [
        ("default", False, "ALPHA_551"),
        ("normal", False, "BETA_552"),
        ("normal", True, "BETA_552"),
        ("disabled", False, "BETA_552"),
        ("duplicate", False, "ALPHA_551"),
        ("revoked", False, "ALPHA_551"),
        ("not_submitted", False, "ALPHA_551"),
    ],
)
async def test_rerank_count_at_submission(
    tmp_path, monkeypatch, case, stream, preferred
):
    """Exercise real recall, reference issuance, projection and provider admission."""
    if case != "default":
        monkeypatch.setattr(turn_timing, "_ENABLED", case != "disabled")
    requests = []

    @asynccontextmanager
    async def respond(_url, **kwargs):
        body = kwargs["json"]
        requests.append(body)
        results = [
            {
                "index": 0 if case == "duplicate" else i,
                "relevance_score": 0.99 if preferred in doc else 0.01,
            }
            for i, doc in enumerate(body["documents"])
        ]
        yield SimpleNamespace(
            status=200,
            raise_for_status=lambda: None,
            read=AsyncMock(return_value=json.dumps({"results": results}).encode()),
        )

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=stream) as (
        host,
        scheduler,
        provider,
        _times,
    ):
        ctx = host.ctx
        ranker = VLLMRerankProvider({"id": "offline_rank", "type": "vllm_rerank"}, {})
        monkeypatch.setattr(ranker.client, "post", respond)
        original_provider = ctx.get_provider_by_id
        ctx.get_provider_by_id = lambda key: (
            ranker if key == "offline_rank" else original_provider(key)
        )
        ctx.companion_configuration["memory"].update(
            enabled=True,
            memory_injection={"enabled": True, "top_k": 4, "max_chars": 3200},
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
            for i, marker in enumerate(("ALPHA_551", "BETA_552")):
                text = f"lantern festival {marker}"
                ev = await host.incoming_event(9400 + i, text)
                ev.set_extra("_trace_persona_id", PERSONA)
                mid = str(ev.message_obj.message_id)
                await seed_real_source(
                    host.db,
                    ctx.companion.sources,
                    ev,
                    mid,
                    sender_id=ev.get_sender_id(),
                    text=text,
                    occurred_at=time.time() - 3600 + i * 5,
                )
                await ctx.companion.remember(
                    ev,
                    await ctx.companion.prepare(ev),
                    [
                        {
                            "type": "fact",
                            "key": mid,
                            "content": text,
                            "source_ids": [mid],
                        }
                    ],
                    automatic=False,
                )

            turn = await host.incoming_event(9450, "tell me about lantern festival")
            provider.response = {
                "choice": "continue",
                "delivery": "text",
                "reply": "ok",
                "private": {},
            }
            rejected = []
            if case == "revoked":
                check = ctx.sources.external_revision_access_in_session

                async def deny_memory(*args, **kwargs):
                    allowed = await check(*args, **kwargs)
                    for ref in allowed:
                        if ref.namespace == NAMESPACE:
                            allowed[ref] = False
                            rejected.append(ref)
                    return allowed

                monkeypatch.setattr(
                    ctx.sources, "external_revision_access_in_session", deny_memory
                )
            if case == "not_submitted":

                async def reject_transport(self, runner, *, prepare):
                    rejected.append(self)
                    raise NativeInputRecalled

                monkeypatch.setattr(
                    HostInputSubmission, "begin_transport", reject_transport
                )

            snapshots = []
            original_chat = provider.text_chat

            async def capture(**kwargs):
                snapshots.append(dict(turn_timing.get_turn_timing(turn).counters))
                return await original_chat(**kwargs)

            monkeypatch.setattr(provider, "text_chat", capture)
            await asyncio.wait_for(scheduler.execute(turn), 20)
            assert len(requests) == 1
            assert not ctx.companion_vectors._rerank_consumers
            timing = turn_timing.get_turn_timing(turn)
            assert timing.enabled == (case != "disabled")
            counters = timing.counters
            if case != "disabled":
                assert counters["rerank_http_requests"] == 1
                assert counters["rerank_response_received"] == 1
                assert counters["rerank_schema_parsed"] == 1
                if case == "duplicate":
                    assert len(host.generations) == len(snapshots) == 1
                    assert counters["rerank_business_invalid"] == 1
                    assert "rerank_business_valid" not in counters
                    assert (
                        counters["rerank_adopted"] == counters["rerank_selected"] == 0
                    )
                    assert snapshots[0]["rerank_in_model_context"] == 0
                    return
                assert counters["rerank_selected"] == 2
                assert (
                    counters["rerank_business_valid"] == counters["rerank_adopted"] == 1
                )
            if case == "not_submitted":
                assert rejected and not host.generations and not snapshots
                assert "rerank_in_model_context" not in counters
                return
            assert len(host.generations) == len(snapshots) == 1
            contexts = str(host.generations[0]["contexts"])
            if case == "revoked":
                assert (
                    rejected
                    and "ALPHA_551" not in contexts
                    and "BETA_552" not in contexts
                )
                assert snapshots[0]["rerank_in_model_context"] == 0
            else:
                other = "BETA_552" if preferred == "ALPHA_551" else "ALPHA_551"
                assert 0 <= contexts.find(preferred) < contexts.find(other)
                if case == "disabled":
                    assert not any(key.startswith("rerank_") for key in snapshots[0])
                else:
                    assert snapshots[0]["rerank_in_model_context"] == 2
        finally:
            await ranker.terminate()
            await ctx.companion_vectors.close()
            await ctx.companion_actions.close()


def test_context_retry_refresh_and_projection():
    """Repeated attempts replace the count and cannot borrow unrelated prompt text."""
    owner = CompanionHooks.__new__(CompanionHooks)
    timing = turn_timing.TurnTiming("offline")
    part = TextPart(text="temporary evidence").mark_as_temp()
    rows = [{"memory_id": "a", "revision": 1}, {"memory_id": "b", "revision": 3}]
    extra = {
        "_turn_timing_ctx": timing,
        "_companion_rerank_selection": frozenset({("a", 1), ("b", 3)}),
        "_companion_evidence_part": (owner, None, part),
        "_companion_evidence_data": {"memory": rows},
    }
    event = SimpleNamespace(get_extra=extra.get)
    block = {"type": "text", "text": part.text}
    payload = {"contexts": [{"role": "user", "content": [block]}]}
    key = "rerank_in_model_context"
    for _ in range(2):
        owner.record_rerank_context(event, payload)
        assert timing.counters[key] == 2
    rows[0] = {"memory_id": "a", "revision": 2}
    owner.record_rerank_context(event, payload)
    assert timing.counters[key] == 1
    block["text"] = part.text.encode().decode()
    assert block["text"] == part.text and block["text"] is not part.text
    owner.record_rerank_context(event, payload)
    assert timing.counters[key] == 0


@pytest.mark.asyncio
async def test_older_note_indexed_through_real_builder(tmp_path, monkeypatch):
    """Check exact note selection through submission, publication and index reads."""
    db, sources, companion, soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    notes = await _attach_notes(ctx)
    submitted = []

    class LocalEmbeddings(EmbeddingProvider):
        def get_model(self):
            return "offline-notes"

        def get_dim(self):
            return 2

        async def get_embedding(self, text):
            submitted.append(json.loads(text))
            return [1.0, 0.0]

        async def get_embeddings(self, text):
            return [await self.get_embedding(row) for row in text]

    try:
        event = _make_qq_event(
            ctx, OWNER_DM, message_id="n-1", sender_id=OWNER_ID, text="record notes"
        )
        await seed_real_source(
            db, sources, event, "n-1", sender_id=OWNER_ID, text=event.message_str
        )
        await _run_prepare(hooks, db, sources, event)
        prepared = event.get_extra("_companion_prepared")
        stamps = iter((time.time() - 30, time.time() - 10))
        monkeypatch.setattr(
            "astrbot.core.companion.notes.time",
            SimpleNamespace(time=lambda: next(stamps)),
        )
        receipts = [
            await notes.operate(
                event, prepared, "create", title=label, content=f"body {label}"
            )
            for label in ("old", "new")
        ]
        async with db.get_db() as session:
            visible = await notes.records(session, event)
        assert len(visible) == 2
        target = visible[-1][0].entry_id
        assert target == receipts[0]["memory_id"]
        local = LocalEmbeddings({"id": "local", "type": "openai_embedding"}, {})
        ctx._db = db
        ctx.get_provider_by_id = lambda pid: local if pid == "local" else None
        ctx.companion_configuration["memory"].update(
            retrieval={"embedding_enabled": True, "embedding_provider_id": "local"},
            retrieval_advanced={"embedding_backfill_enabled": True},
        )
        vectors = ctx.companion_vectors = CompanionVectorReads(ctx)
        try:
            indexer = vectors.indexer
            outcomes = await indexer.index(event, [target], kind="note", backfill=True)
            assert outcomes == [{"state": "complete"}]
            assert submitted == [{"title": "old", "content": "body old"}]
            (indexed,) = await indexer.available(event, kind="note")
            assert indexed["memory_id"] == target
            assert indexed["memory_revision"] == receipts[0]["revision"]
            assert await indexer.index(event, ["missing"], kind="note") == [
                {"state": "unavailable"}
            ]
            assert len(submitted) == 1
        finally:
            await vectors.close()
    finally:
        await notes.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_time_window_rechecks_after_snapshot_exit(tmp_path, monkeypatch):
    """A withdrawal after the candidate snapshot must reach the caller of recall."""
    from datetime import datetime, timedelta, timezone

    from astrbot.core.source_manager import SourceObservation

    db, sources, companion, soul, *_ = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        now = datetime.now(timezone(timedelta(hours=8))).replace(hour=18, minute=0)
        msg = "lantern festival cobalt"
        ev = _make_qq_event(
            companion.context, OWNER_DM, message_id="9510", sender_id=OWNER_ID, text=msg
        )
        await seed_real_source(
            db,
            sources,
            ev,
            "9510",
            sender_id=OWNER_ID,
            text=msg,
            occurred_at=now.timestamp() - 3600,
        )
        await companion.remember(
            ev,
            await companion.prepare(ev),
            [
                {
                    "type": "fact",
                    "key": "lantern",
                    "content": msg,
                    "source_ids": ["9510"],
                }
            ],
            automatic=False,
        )
        query = "今天下午我们说过什么"
        companion.context.companion_configuration["memory"]["retrieval"] = {
            "mode": "basic",
            "embedding_enabled": False,
        }
        before = await companion.recall(ev, query, now=now)
        assert len(before) == 1 and msg in str(before)
        original = db.get_db
        lookup = companion.memory._temporal_records
        candidates = set()
        revoked = []

        async def observe(session, *args, **kwargs):
            rows = await lookup(session, *args, **kwargs)
            if rows:
                candidates.add(session)
            return rows

        @asynccontextmanager
        async def after_snapshot(*args, **kwargs):
            async with original(*args, **kwargs) as session:
                yield session
            if session in candidates and not revoked:
                revoked.append(True)
                await sources.record(
                    SourceObservation(sources._scope(ev), "9510", "revoke")
                )

        monkeypatch.setattr(companion.memory, "_temporal_records", observe)
        monkeypatch.setattr(db, "get_db", after_snapshot)
        during = await companion.recall(ev, query, now=now)
        assert revoked
        assert not during
        assert not await companion.recall(ev, query, now=now)
    finally:
        await soul.close()
        await db.close()
