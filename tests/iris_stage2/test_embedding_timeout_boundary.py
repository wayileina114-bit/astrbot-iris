"""P2-B1: exercise the real semantic chain using only the local QQ fixture."""

import asyncio
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from astrbot.core.companion import actions, memory
from astrbot.core.db.po import ExternalActionJob
from astrbot.core.utils.turn_timing import TurnTiming, attach_turn_timing
from tests.iris_stage2.test_live_retrieval import (
    _indexed,
    _message,
    retrieval_runtime,  # noqa: F401
)

pytestmark = pytest.mark.asyncio
TEXT = "山野大桥附近有间木屋吗？"


async def start(runtime, enabled=True):
    ctx, db, embed, _ = runtime
    ev = await _message(ctx, db, "90101", TEXT)
    await _indexed(ctx, db, ev)
    embed.calls.clear()
    ev.set_extra("_companion_prepared", await ctx.companion.prepare(ev))
    timing = attach_turn_timing(ev, TurnTiming(turn_id="test-p2b1", enabled=enabled))
    return SimpleNamespace(
        ev=ev,
        ctx=ctx,
        db=db,
        embed=embed,
        vectors=ctx.companion_vectors,
        timing=timing,
        domain=ctx.companion.domain(ev),
        service=ctx.companion.memory,
        adv=ctx.companion_configuration["memory"]["retrieval_advanced"],
    )


def outcome(timing):
    spans = [s for s in timing.spans if s.name == "memory_recall_detail"]
    return spans[-1].counts["semantic_outcome"] if spans else None


async def recall(x, ev=None):
    rows = await x.service.recall(ev or x.ev, TEXT, for_injection=True)
    assert any("VECTOR_BRIDGE" in row["content"] for row in rows)
    return rows


async def receipts(x):
    async with x.db.get_db() as session:
        found = await session.execute(
            select(ExternalActionJob.state, ExternalActionJob.receipt).where(
                ExternalActionJob.namespace == "numeric_embedding"
            )
        )
        return [(s, json.loads(r or "{}").get("reason")) for s, r in found]


@pytest.mark.parametrize("enabled", [True, False], ids=["timing_on", "timing_off"])
@pytest.mark.parametrize(
    "phase",
    [
        "before",
        "after",
        "after_error",
        "provider",
        "reported",
        "settlement",
        "late_cleanup",
        "partial",
        "budget",
        "cancel",
    ],
)
async def test_attribution(retrieval_runtime, monkeypatch, phase, enabled):  # noqa: F811
    x = await start(retrieval_runtime, enabled)
    gate = asyncio.Event()
    reached = asyncio.Event()
    original = x.vectors.query
    settle = actions.run_idempotent_tx
    calls = []
    if phase in {"after", "after_error", "partial"}:
        # Use the unmodified 5 s + 2 s production ceiling for post-return.
        x.adv["embedding_timeout_ms"] = 5000 if phase == "after" else 10000

    async def query(*args, **kwargs):
        if phase in {"before", "cancel", "budget"}:
            reached.set()
            await gate.wait()
        value = await original(*args, **kwargs)
        if phase in {"after", "after_error"}:
            assert (await receipts(x)) == [("acknowledged", None)]
            reached.set()
            if phase == "after_error":
                raise TimeoutError("local after success")
            await gate.wait()
        return value

    async def provider(text):
        calls.append(text)
        if phase == "reported":
            reached.set()
            raise TimeoutError("upstream")
        if phase in {"provider", "settlement", "late_cleanup", "partial"}:
            try:
                if phase == "partial":
                    reached.set()
                await gate.wait()
            except asyncio.CancelledError:
                if phase == "late_cleanup":
                    reached.set()
                    await gate.wait()
                elif phase == "provider":
                    reached.set()
                raise
        await asyncio.sleep(0.05)
        return [1.0, 0.0, 0.0]

    async def settle_tx(*args, **kwargs):
        if phase == "settlement" and kwargs.get("op_tag") == "actions_settle":
            reached.set()
            await gate.wait()
        return await settle(*args, **kwargs)

    monkeypatch.setattr(actions, "run_idempotent_tx", settle_tx)
    monkeypatch.setattr(x.embed, "get_embedding", provider)
    monkeypatch.setattr(x.vectors, "query", query)
    expected = (
        "timeout_provider"
        if phase in {"provider", "reported", "settlement", "late_cleanup"}
        else "timeout_budget"
        if phase == "budget"
        else "timeout_local"
    )
    clock = asyncio.get_running_loop().time
    begin = clock()
    try:
        if phase == "cancel":
            task = asyncio.create_task(recall(x))
            await asyncio.wait_for(reached.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not calls and x.domain not in x.service._semantic_injection_cooldown
            return
        with (
            memory.chat_recall_budget(SimpleNamespace(when=lambda: clock() + 2.8))
            if phase == "budget"
            else nullcontext()
        ):
            await asyncio.wait_for(recall(x), 10)
        assert reached.is_set()
        assert len(calls) == int(phase not in {"before", "budget"})
        if phase == "after":
            assert 6.8 <= clock() - begin < 8.5
        if phase == "budget":
            assert clock() - begin < 2.6
        cooldown = x.service._semantic_injection_cooldown.get(x.domain)
        if expected == "timeout_provider":
            assert cooldown is not None and 18.0 <= cooldown - time.monotonic() <= 20.0
        else:
            assert cooldown is None, (phase, outcome(x.timing))
        assert outcome(x.timing) == (expected if enabled else None)
    finally:
        gate.set()
        await asyncio.wait_for(
            asyncio.gather(*tuple(x.ctx.companion_actions._tasks.values())), 3
        )
    if expected == "timeout_provider":
        assert (await receipts(x)) == [("unknown", "provider_timeout")]
    if phase in {"after", "provider", "before"}:
        # The following independent turn is the user-visible effect.
        ev = await _message(x.ctx, x.db, "90102", TEXT)
        tm = attach_turn_timing(ev, TurnTiming(turn_id="test-next", enabled=True))
        monkeypatch.setattr(x.vectors, "query", original)
        await recall(x, ev)
        assert outcome(tm) == ("cooldown" if phase == "provider" else "ok")
        if phase == "provider":
            assert len(calls) == 1
    assert not x.vectors._embedding_consumers


@pytest.mark.parametrize("same_job", [True, False])
@pytest.mark.parametrize("mode", ["fail", "cancel_owner", "budget"])
async def test_join(retrieval_runtime, monkeypatch, same_job, mode):  # noqa: F811
    x = await start(retrieval_runtime)
    x.adv["embedding_timeout_ms"] = 1800
    other = x.ev if same_job else await _message(x.ctx, x.db, "90103", TEXT)
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def provider(text):
        calls.append(text)
        started.set()
        await finish.wait()
        if mode == "fail":
            raise TimeoutError("upstream")
        return [1.0, 0.0, 0.0]

    monkeypatch.setattr(x.embed, "get_embedding", provider)
    owner = asyncio.create_task(recall(x))
    await asyncio.wait_for(started.wait(), 3)
    clock = asyncio.get_running_loop().time
    with (
        memory.chat_recall_budget(SimpleNamespace(when=lambda: clock() + 2.8))
        if mode == "budget"
        else nullcontext()
    ):
        follower = asyncio.create_task(recall(x, other))
    try:
        async with asyncio.timeout(1.3):
            await asyncio.sleep(0.15)
            assert sum(map(len, x.vectors._embedding_consumers.values())) == 2
        if mode == "cancel_owner":
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
        if mode == "budget":
            await follower
            assert x.domain not in x.service._semantic_injection_cooldown
        finish.set()
        await follower
        if mode != "cancel_owner":
            await owner
        assert len(calls) == 1
        assert (x.domain in x.service._semantic_injection_cooldown) == (mode == "fail")
        outcomes = [
            s.counts["semantic_outcome"]
            for s in x.timing.spans
            if s.name == "memory_recall_detail"
        ]
        if mode == "fail":
            assert outcomes == ["timeout_provider"] * (2 if same_job else 1)
        if mode == "budget" and same_job:
            assert sorted(outcomes) == ["ok", "timeout_budget"]
        assert not x.vectors._embedding_consumers
    finally:
        finish.set()
        await asyncio.gather(owner, follower, return_exceptions=True)


@pytest.mark.parametrize("mode", ["reverse", "solo"])
async def test_pruned_recompute(retrieval_runtime, monkeypatch, mode):  # noqa: F811
    """A owns the action, B owns the numeric read after a pruned receipt."""
    x = await start(retrieval_runtime)
    x.adv["embedding_timeout_ms"] = 5000
    host = x.ctx.companion_actions
    returned = asyncio.Event()
    original_run = host.run
    original_read = x.vectors.reads.read
    first, both, entered, joined, release = (asyncio.Event() for _ in range(5))
    action_tasks, numeric_tasks, results, calls = [], [], [], []
    attempts = []

    async def run(event, prepared, namespace, request, perform, **kwargs):
        if namespace != "numeric_embedding":
            return await original_run(
                event, prepared, namespace, request, perform, **kwargs
            )
        from astrbot.core.companion.vector_reads import recall_embedding_attempt

        attempts.append(recall_embedding_attempt.get())
        owner = len(attempts) == 1
        register = kwargs.pop("register_task")

        def observe(task):
            register(task)
            action_tasks.append(task)
            (first if owner else both).set()

        async def archived():
            # Stand in for a pruned result appearing after the initial lookup.
            await both.wait()
            return {"state": "acknowledged", "pruned": True, "dim": 3}

        result = await original_run(
            event,
            prepared,
            namespace,
            request,
            archived,
            register_task=observe,
            **kwargs,
        )
        results.append(result)
        if len(results) == 2:
            returned.set()
        if owner:
            await (entered if mode == "reverse" else release).wait()
        return result

    async def read(domain, identity, generate, *, register_task=None):
        def observe(task):
            register_task(task)
            numeric_tasks.append(task)
            if len(numeric_tasks) == 2:
                joined.set()

        return await original_read(domain, identity, generate, register_task=observe)

    async def provider(text):
        calls.append(text)
        entered.set()
        await release.wait()
        raise TimeoutError("pruned recompute upstream")

    monkeypatch.setattr(host, "run", run)
    monkeypatch.setattr(x.vectors.reads, "read", read)
    monkeypatch.setattr(x.embed, "get_embedding", provider)
    tasks = [asyncio.create_task(recall(x))]
    try:
        async with asyncio.timeout(9):
            await first.wait()
            tasks.append(asyncio.create_task(recall(x)))
            await entered.wait()
            if mode == "reverse":
                await joined.wait()
                assert len(numeric_tasks) == 2 and numeric_tasks[0] is numeric_tasks[1]
            else:
                await returned.wait()
                tasks[0].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tasks[0]
                assert len(numeric_tasks) == 1
            assert len(action_tasks) == 2 and action_tasks[0] is action_tasks[1]
            assert len(results) == 2 and all(r.get("pruned") is True for r in results)
            assert attempts[0] is not attempts[1]
            if (
                getattr(attempts[0], "shared", None) is attempts[1]
                and getattr(attempts[1], "shared", None) is attempts[0]
            ):
                print(
                    "R1: reciprocal links observed before provider timeout", flush=True
                )
            release.set()
            await asyncio.gather(*tasks[0 if mode == "reverse" else 1 :])
        outcomes = [
            s.counts["semantic_outcome"]
            for s in x.timing.spans
            if s.name == "memory_recall_detail"
        ]
        assert len(calls) == 1
        assert outcomes.count("timeout_provider") == (2 if mode == "reverse" else 1), (
            outcomes
        )
        assert all(o in {"timeout_provider", "cancelled"} for o in outcomes)
        remaining = x.service._semantic_injection_cooldown[x.domain] - time.monotonic()
        assert 18 <= remaining <= 20
        assert not x.vectors._embedding_attempts
        assert not x.vectors._embedding_consumers
        assert not host._tasks
        async with x.db.get_db() as session:
            receipt = await session.scalar(
                select(ExternalActionJob.receipt).where(
                    ExternalActionJob.namespace == "numeric_embedding"
                )
            )
        assert json.loads(receipt)["pruned"] is True
    finally:
        release.set()
        both.set()
        entered.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("mode", ["reported", "deadline"])
async def test_shortened_budget(retrieval_runtime, monkeypatch, mode):  # noqa: F811
    """The outer ceiling can be reduced without being the first to expire."""
    x = await start(retrieval_runtime)
    x.adv["embedding_timeout_ms"] = 5000
    clock = asyncio.get_running_loop().time
    available, calls = [], []
    original = memory._optional_ranking_timeout

    def measured(seconds, **kwargs):
        result = original(seconds, **kwargs)
        if seconds == 7.0:
            available.append(result)
        return result

    async def provider(text):
        calls.append(text)
        if mode == "reported":
            await asyncio.sleep(0.05)
            raise TimeoutError("early provider timeout")
        await asyncio.Event().wait()

    monkeypatch.setattr(x.embed, "get_embedding", provider)
    monkeypatch.setattr(memory, "_optional_ranking_timeout", measured)
    with memory.chat_recall_budget(SimpleNamespace(when=lambda: clock() + 8.5)):
        await asyncio.wait_for(recall(x), 9)
    assert any(6.4 < value < 6.6 for value in available), available
    assert len(calls) == 1
    assert (await receipts(x)) == [("unknown", "provider_timeout")]
    assert outcome(x.timing) == "timeout_provider"
    remaining = x.service._semantic_injection_cooldown[x.domain] - time.monotonic()
    assert 18 <= remaining <= 20
    assert not x.vectors._embedding_attempts
