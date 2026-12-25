"""Isolated P03 verification: timely, authoritative numeric rerank consumption."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.vector_reads import CompanionVectorReads
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.provider.sources.vllm_rerank_source import VLLMRerankProvider
from astrbot.core.source_manager import SourceObservation
from astrbot.core.utils import turn_timing
from tests.iris_stage2.test_live_retrieval import _message
from tests.iris_stage2.test_live_retrieval import (
    retrieval_runtime as retrieval_runtime,
)
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    seed_real_source,
)


def _enable_rerank(ctx, ranker, *, timeout_ms=2000):
    original_provider = ctx.get_provider_by_id
    ctx.get_provider_by_id = lambda key: (
        ranker if key == ranker.provider_config["id"] else original_provider(key)
    )
    ctx.companion_configuration["memory"].update(
        enabled=True,
        memory_injection={"enabled": True, "top_k": 4, "max_chars": 4000},
        retrieval={
            "mode": "auto",
            "embedding_enabled": False,
            "rerank_provider_id": ranker.provider_config["id"],
        },
        retrieval_advanced={"rerank_timeout_ms": timeout_ms},
    )


def _http_rerank_response(
    requests, *, delay_s=0.0, prefer_marker=None, started=None, release=None
):
    @asynccontextmanager
    async def respond(_url, **kwargs):
        body = kwargs["json"]
        requests.append(body)
        if started is not None:
            started.set()
        if release is not None:
            await release.wait()
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        results = []
        for idx, doc in enumerate(body["documents"]):
            if prefer_marker and prefer_marker in doc:
                score = 0.99
            else:
                score = round(0.01 + (len(body["documents"]) - idx) * 0.001, 4)
            results.append({"index": idx, "relevance_score": score})
        yield SimpleNamespace(
            status=200,
            raise_for_status=lambda: None,
            read=AsyncMock(return_value=json.dumps({"results": results}).encode()),
        )

    return respond


@pytest.mark.asyncio
async def test_actions_negative_control_a_revoked_during_shield(
    retrieval_runtime, monkeypatch
):
    """Negative control (a): source revoked while shield(task) runs denies receipt."""
    ctx, db, _vec, _rank = retrieval_runtime
    actions = ctx.companion_actions
    event = await _message(ctx, db, "p03-a1", "first context")
    event2 = await _message(ctx, db, "p03-a2", "second trigger")
    prepared = await ctx.companion.prepare(event2, source_ids=("p03-a1", "p03-a2"))

    # Spy on DB session opens after perform starts and source read batching.
    read_many_calls = []
    read_in_calls = []
    orig_read_many = ctx.sources.read_many_in_session
    orig_read_in = ctx.sources.read_in_session

    async def spy_read_many(session, ev, refs, **kwargs):
        read_many_calls.append((list(refs), kwargs.get("states_only", False)))
        return await orig_read_many(session, ev, refs, **kwargs)

    async def spy_read_in(session, ev, mid, **kwargs):
        read_in_calls.append((mid, kwargs.get("revision")))
        return await orig_read_in(session, ev, mid, **kwargs)

    monkeypatch.setattr(ctx.sources, "read_many_in_session", spy_read_many)
    monkeypatch.setattr(ctx.sources, "read_in_session", spy_read_in)

    async def perform():
        await ctx.sources.record(
            SourceObservation(ctx.sources._scope(event), "p03-a1", "revoke")
        )
        # Clear pre-claim reads so assertions inspect only post-shield _status_in_session.
        read_many_calls.clear()
        read_in_calls.clear()
        return {"state": "acknowledged", "values": [[0, 0.9]]}

    async def authorize(_ev, _req):
        return True

    receipt = await actions.run(
        event2,
        prepared,
        "numeric_rerank",
        {"kind": "test", "id": "revoked-in-flight"},
        perform,
        authorize=authorize,
    )
    assert receipt == {"state": "permission_denied"}
    # Batch states_only=True must have been used in _status_in_session; no per-ref loop.
    assert any(states_only and len(refs) == 2 for refs, states_only in read_many_calls)
    assert not read_in_calls


@pytest.mark.asyncio
async def test_actions_negative_control_b_domain_mismatch(retrieval_runtime):
    """Negative control (b): cross-domain job returns existing_action / unknown."""
    ctx, db, _vec, _rank = retrieval_runtime
    actions = ctx.companion_actions
    dm_event = await _message(ctx, db, "p03-b-dm", "dm message", domain=OWNER_DM)
    grp_event = await _message(ctx, db, "p03-b-grp", "group message", domain=GROUP_WIN)
    dm_prepared = await ctx.companion.prepare(dm_event)

    for settled_state, expected_for_run in (
        ("acknowledged", "existing_action"),
        ("rejected", "existing_action"),
        ("unknown", "unknown"),
        ("requested", "unknown"),
    ):
        job_id = f"p03-cross-domain-{settled_state}"
        async with db.get_db() as session:
            session.add(
                ExternalActionJob(
                    job_id=job_id,
                    parent_job_id=None,
                    account=actions._account(grp_event),
                    namespace="numeric_rerank",
                    domain=ctx.companion.domain(grp_event),
                    fingerprint=f"fp-{settled_state}",
                    source_refs=json.dumps([["p03-b-grp", "rev-1"]]),
                    request=json.dumps({"k": settled_state}),
                    claim_token=f"tok-{settled_state}",
                    state=settled_state,
                    receipt=json.dumps({"state": settled_state, "values": [[0, 1.0]]})
                    if settled_state != "requested"
                    else None,
                    created_at=time.time(),
                    updated_at=time.time(),
                )
            )
            await session.commit()

        # status() must hide cross-domain jobs as unavailable.
        assert await actions.status(dm_event, job_id) == {"state": "unavailable"}

        # _status_in_session(..., for_run=True) must preserve run()'s exact contract.
        async with db.get_db() as session:
            out = await actions._status_in_session(
                session, dm_event, job_id, for_run=True
            )
        assert out == {"state": expected_for_run, "retry_allowed": False}

    # Also verify HostActions.run() directly returns existing_action for a cross-domain job.
    orig_perform = actions._perform
    target_job_id = "p03-cross-domain-acknowledged"

    async def fake_perform(*_args, **_kwargs):
        return target_job_id

    actions._perform = fake_perform
    try:
        out = await actions.run(
            dm_event,
            dm_prepared,
            "numeric_rerank",
            {"kind": "test", "id": "cross-dom"},
            lambda: None,
            authorize=lambda _e, _r: asyncio.sleep(0, result=True),
        )
    finally:
        actions._perform = orig_perform
    assert out == {"state": "existing_action", "retry_allowed": False}


@pytest.mark.asyncio
async def test_status_preserves_duplicate_id_different_revisions(
    retrieval_runtime, monkeypatch
):
    """Same source_id with both stale and current revision must fail closed."""
    ctx, db, _vec, _rank = retrieval_runtime
    actions = ctx.companion_actions
    event = await _message(ctx, db, "p03-dup", "hello world")
    prepared = await ctx.companion.prepare(event)
    cur_rev = prepared.sources[0].revision
    stale_rev = cur_rev + "-stale"
    job_id = "p03-dup-rev-job"
    async with db.get_db() as session:
        session.add(
            ExternalActionJob(
                job_id=job_id,
                parent_job_id=None,
                account=actions._account(event),
                namespace="numeric_rerank",
                domain=prepared.domain,
                fingerprint="fp-dup-rev",
                source_refs=json.dumps([["p03-dup", stale_rev], ["p03-dup", cur_rev]]),
                request=json.dumps({"k": "dup"}),
                claim_token="tok-dup",
                state="acknowledged",
                receipt=json.dumps({"state": "acknowledged", "values": [[0, 0.5]]}),
                created_at=time.time(),
                updated_at=time.time(),
            )
        )
        await session.commit()

    calls = []
    orig_read_many = ctx.sources.read_many_in_session

    async def spy_read_many(session, ev, refs, **kwargs):
        calls.append((list(refs), kwargs.get("states_only", False)))
        return await orig_read_many(session, ev, refs, **kwargs)

    monkeypatch.setattr(ctx.sources, "read_many_in_session", spy_read_many)
    assert await actions.status(event, job_id) == {"state": "unavailable"}
    assert calls == [([("p03-dup", stale_rev), ("p03-dup", cur_rev)], True)]


@pytest.mark.asyncio
async def test_shared_producer_cancel_and_revocation_isolation(
    retrieval_runtime, monkeypatch
):
    """Negative control (c): A cancel/deauth cannot harm B or leak B's permission."""
    ctx, db, _vec, _rank = retrieval_runtime
    requests = []
    started = asyncio.Event()
    release = asyncio.Event()
    ranker = VLLMRerankProvider({"id": "offline_rank", "type": "vllm_rerank"}, {})
    monkeypatch.setattr(
        ranker.client,
        "post",
        _http_rerank_response(
            requests, prefer_marker="WITNESS", started=started, release=release
        ),
    )
    _enable_rerank(ctx, ranker, timeout_ms=4000)

    ev_a1 = await _message(ctx, db, "p03-sa1", "turn A")
    ev_b1 = await _message(ctx, db, "p03-sb1", "turn B")
    docs = ("filler doc", "WITNESS doc")
    try:
        # (c1) A cancelled in-flight -> B still succeeds with a single HTTP call.
        task_a = asyncio.create_task(
            ctx.companion_vectors.rerank(
                ev_a1,
                "find witness",
                docs,
                authorize=lambda: asyncio.sleep(0, result=True),
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        task_b = asyncio.create_task(
            ctx.companion_vectors.rerank(
                ev_b1,
                "find witness",
                docs,
                authorize=lambda: asyncio.sleep(0, result=True),
            )
        )
        await asyncio.sleep(0.05)
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_a
        release.set()
        res_b = await asyncio.wait_for(task_b, 5)
        assert dict(res_b)[1] == 0.99
        assert len(requests) == 1
        assert not ctx.companion_vectors._rerank_consumers

        # (c2) A loses permission while B remains authorized -> A rejected, B succeeds.
        requests.clear()
        started = asyncio.Event()
        release = asyncio.Event()
        monkeypatch.setattr(
            ranker.client,
            "post",
            _http_rerank_response(
                requests, prefer_marker="WITNESS", started=started, release=release
            ),
        )
        a_allowed = True

        async def auth_a():
            return a_allowed

        async def auth_b():
            return True

        ev_a2 = await _message(ctx, db, "p03-sa2", "turn A2")
        ev_b2 = await _message(ctx, db, "p03-sb2", "turn B2")
        task_a2 = asyncio.create_task(
            ctx.companion_vectors.rerank(
                ev_a2, "find witness 2", docs, authorize=auth_a
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        task_b2 = asyncio.create_task(
            ctx.companion_vectors.rerank(
                ev_b2, "find witness 2", docs, authorize=auth_b
            )
        )
        await asyncio.sleep(0.05)
        a_allowed = False
        release.set()
        with pytest.raises(Exception) as exc_info:
            await asyncio.wait_for(task_a2, 5)
        assert exc_info.value.__class__.__name__ in {
            "ValueError",
            "NumericPreparationPermissionChanged",
        }
        res_b2 = await asyncio.wait_for(task_b2, 5)
        assert dict(res_b2)[1] == 0.99
        assert len(requests) == 1
        assert not ctx.companion_vectors._rerank_consumers

        # (c3) Last consumer exits before submission -> 0 HTTP requests, not_submitted.
        requests.clear()
        ev_c3 = await _message(ctx, db, "p03-sc3", "turn C3")
        gate_entered = asyncio.Event()
        release_pre = asyncio.Event()
        orig_perform = ctx.companion_actions._perform

        async def slow_pre_submit(*args, **kwargs):
            gate_entered.set()
            await release_pre.wait()
            return await orig_perform(*args, **kwargs)

        monkeypatch.setattr(ctx.companion_actions, "_perform", slow_pre_submit)
        task_c3 = asyncio.create_task(
            ctx.companion_vectors.rerank(
                ev_c3,
                "never submitted",
                docs,
                authorize=lambda: asyncio.sleep(0, result=True),
            )
        )
        await asyncio.wait_for(gate_entered.wait(), 5)
        task_c3.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_c3
        release_pre.set()
        await asyncio.sleep(0.15)
        assert not requests
        assert not ctx.companion_vectors._rerank_consumers

        # (c4) Last consumer exits after submission started -> settled acknowledged.
        monkeypatch.setattr(ctx.companion_actions, "_perform", orig_perform)
        requests.clear()
        started = asyncio.Event()
        release = asyncio.Event()
        monkeypatch.setattr(
            ranker.client,
            "post",
            _http_rerank_response(
                requests, prefer_marker="WITNESS", started=started, release=release
            ),
        )
        ev_c4 = await _message(ctx, db, "p03-sc4", "turn C4")
        task_c4 = asyncio.create_task(
            ctx.companion_vectors.rerank(
                ev_c4,
                "last waiter exits after submit",
                docs,
                authorize=lambda: asyncio.sleep(0, result=True),
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        task_c4.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_c4
        release.set()
        for _ in range(50):
            async with db.get_db() as session:
                rows = (
                    (
                        await session.execute(
                            select(ExternalActionJob).where(
                                ExternalActionJob.namespace == "numeric_rerank"
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            if rows and all(row.state != "requested" for row in rows):
                break
            await asyncio.sleep(0.02)
        assert len(requests) == 1
        assert all(row.state != "requested" for row in rows)
        assert any(
            row.state == "acknowledged" and "p03-sc4" in row.source_refs for row in rows
        )
        assert not ctx.companion_vectors._rerank_consumers
    finally:
        await ranker.terminate()


@pytest.mark.asyncio
async def test_authority_feedback_uses_states_only_and_dedupes_waiter_post_check(
    retrieval_runtime, monkeypatch
):
    """Verify states_only=True in _feedback_transaction and single post-check per waiter."""
    ctx, db, _vec, _rank = retrieval_runtime
    requests = []
    ranker = VLLMRerankProvider({"id": "offline_rank", "type": "vllm_rerank"}, {})
    monkeypatch.setattr(
        ranker.client, "post", _http_rerank_response(requests, prefer_marker="WITNESS")
    )
    _enable_rerank(ctx, ranker, timeout_ms=2000)

    read_many_flags = []
    orig_read_many = ctx.sources.read_many_in_session

    async def spy_read_many(session, ev, refs, **kwargs):
        refs_list = list(refs)
        if len(refs_list) > 1:
            read_many_flags.append(kwargs.get("states_only", False))
        return await orig_read_many(session, ev, refs, **kwargs)

    monkeypatch.setattr(ctx.sources, "read_many_in_session", spy_read_many)

    ev_ctx = await _message(ctx, db, "p03-d1", "older context")
    ev_cur = await _message(ctx, db, "p03-d2", "current trigger")
    prepared = await ctx.companion.prepare(ev_cur, source_ids=("p03-d1", "p03-d2"))
    ev_cur.set_extra("_companion_prepared", prepared)

    timing = turn_timing.TurnTiming("p03-timing-test")
    ev_cur.set_extra("_turn_timing_ctx", timing)

    for i in range(turn_timing.MAX_SPANS_PER_TURN):
        timing.record_span_duration(f"previous_{i}", 0, 10)
    post_auth_calls = 0
    post_phase = False

    async def auth():
        nonlocal post_auth_calls
        if post_phase:
            post_auth_calls += 1
        return True

    orig_perform = ctx.companion_vectors._perform

    async def wrap_perform(*args, **kwargs):
        nonlocal post_phase
        res = await orig_perform(*args, **kwargs)
        post_phase = True
        return res

    monkeypatch.setattr(ctx.companion_vectors, "_perform", wrap_perform)
    try:
        res = await ctx.companion_vectors.rerank(
            ev_cur, "find witness", ("other", "WITNESS"), authorize=auth
        )
        assert dict(res)[1] == 0.99
        assert len(requests) == 1
        # Every multi-source _feedback_transaction / _status_in_session call used states_only=True.
        assert read_many_flags and all(read_many_flags)
        # actions.run post-check (1) + _prepared_perform post-check (1); redundant rerank:1138 skipped!
        assert post_auth_calls == 2
        phases = timing.summary()["rerank_local_ms"]
        assert phases["settle"] > 0
        assert phases["post_check"] >= phases["status"] > 0
        assert "rerank_post_provider" not in {span.name for span in timing.spans}
        assert ev_ctx is not None
    finally:
        await ranker.terminate()


@pytest.mark.asyncio
async def test_performance_replay_625ms_12_candidates_and_revoked_witness(
    tmp_path, monkeypatch
):
    """625ms rerank with 12 candidates promotes last witness into model context; 0-cand skips HTTP."""
    requests = []
    witness = "UNIQUE_WITNESS_Z99"

    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        _times,
    ):
        ctx = host.ctx
        ranker = VLLMRerankProvider({"id": "offline_rank", "type": "vllm_rerank"}, {})
        monkeypatch.setattr(
            ranker.client,
            "post",
            _http_rerank_response(requests, delay_s=0.625, prefer_marker=witness),
        )
        _enable_rerank(ctx, ranker, timeout_ms=2000)
        ctx.companion_actions = HostActions(ctx.companion)
        ctx.companion_vectors = CompanionVectorReads(ctx)
        try:
            # 12 memories sharing "lantern festival"; witness is oldest/weakest locally.
            for i in range(12):
                is_witness = i == 0
                label = witness if is_witness else f"DISTRACTOR_{i:02d}"
                text = (
                    f"lantern {label}"
                    if is_witness
                    else f"lantern festival lantern festival detail {label}"
                )
                ev = await host.incoming_event(9600 + i, text)
                ev.set_extra("_trace_persona_id", PERSONA)
                mid = str(ev.message_obj.message_id)
                await seed_real_source(
                    host.db,
                    ctx.companion.sources,
                    ev,
                    mid,
                    sender_id=ev.get_sender_id(),
                    text=text,
                    occurred_at=time.time() - 7200 + i * 60,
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

            # Confirm witness is NOT in top-4 local candidates before reranking.
            probe = await host.incoming_event(9650, "lantern festival")
            probe.set_extra("_trace_persona_id", PERSONA)
            assert ctx.companion_configuration["memory"]["retrieval"]["mode"] == "auto"

            # Run full turn with 625ms external rerank.
            turn = await host.incoming_event(9651, "tell me about lantern festival")
            provider.response = {
                "choice": "continue",
                "delivery": "text",
                "reply": "found it",
                "private": {},
            }
            t0 = time.monotonic()
            await asyncio.wait_for(scheduler.execute(turn), 20)
            elapsed = time.monotonic() - t0
            assert len(requests) == 1
            assert len(requests[0]["documents"]) == 12
            assert elapsed < 12.0
            # Witness started outside local top-4 (index >= 4 in submitted candidate order)
            # and reranking (0.99 vs ~0.01) promotes it into top-4 memory evidence sent to model.
            witness_local_idx = next(
                i for i, doc in enumerate(requests[0]["documents"]) if witness in doc
            )
            assert witness_local_idx >= 4
            memory_rows = turn.get_extra("_companion_evidence_data")["memory"]
            assert len(memory_rows) == 4
            assert any(witness in row["content"] for row in memory_rows)
            _owner, _ref, evidence_part = turn.get_extra("_companion_evidence_part")
            assert witness in evidence_part.text
            contexts = str(host.generations[0]["contexts"])
            assert witness in contexts
            timing = turn_timing.get_turn_timing(turn)
            assert timing.counters["rerank_adopted"] == 1
            assert timing.counters["rerank_in_model_context"] >= 1
            phases = timing.summary()["rerank_local_ms"]
            assert phases["settle"] > 0
            assert phases["post_check"] >= phases["status"] > 0
            assert "rerank_post_provider" not in {span.name for span in timing.spans}

            # Revoked witness check: revoking witness source excludes it from model context.
            requests.clear()
            await ctx.sources.record(
                SourceObservation(ctx.sources._scope(turn), "9600", "revoke")
            )
            turn2 = await host.incoming_event(
                9652, "tell me about lantern festival again"
            )
            await asyncio.wait_for(scheduler.execute(turn2), 20)
            contexts2 = str(host.generations[1]["contexts"])
            assert witness not in contexts2

            # Zero-candidate control: calling rerank with empty docs sends 0 HTTP requests.
            requests.clear()
            ev_empty = _make_qq_event(
                ctx, OWNER_DM, message_id="9699", sender_id=OWNER_ID, text="empty"
            )
            out_empty = await ctx.companion_vectors.rerank(ev_empty, "nothing", ())
            assert out_empty is None
            assert requests == []
        finally:
            await ranker.terminate()
            await ctx.companion_vectors.close()
            await ctx.companion_actions.close()
