"""Check request ownership across long-lived numeric and snapshot callbacks."""

import asyncio
import time
import weakref
from contextvars import ContextVar, copy_context
from types import SimpleNamespace

import pytest

from astrbot.core import companion_hooks
from astrbot.core.companion.soul.living_snapshot import (
    OwnerLivingSnapshotCache,
    OwnerScope,
)
from astrbot.core.companion.vector_reads import CompanionVectorReads
from astrbot.core.platform.astr_message_event import (
    current_message_event,
    event_context,
    streaming_response_event,
)
from tests.test_turn_memory_lifetime import _event


@pytest.mark.asyncio
async def test_owner_refresh_does_not_pin_stream_or_history():
    cache = OwnerLivingSnapshotCache()
    scope = OwnerScope("instance", "adapter", "owner", 1)
    started, release = asyncio.Event(), asyncio.Event()
    contexts = []

    async def load():
        contexts.append(copy_context())
        started.set()
        await release.wait()
        return {"activity_kind": "rest", "updated_at_ts": 100.0}

    async def latest():
        contexts.append(copy_context())
        return {"activity_kind": "reading", "updated_at_ts": 101.0}

    event = _event()
    ref = weakref.ref(event)
    try:
        with event_context(event):
            token = streaming_response_event.set(event)
            try:
                cache.schedule_refresh(scope, load)
                for _ in range(4):
                    if started.is_set():
                        break
                    await asyncio.sleep(0)
                assert started.is_set()
                cache.schedule_refresh(scope, latest)
                assert streaming_response_event.get() is event
                assert current_message_event.get() is event
            finally:
                streaming_response_event.reset(token)
        del event, token
        assert ref() is None
        release.set()
        await asyncio.gather(*cache._tasks)
        assert len(contexts) == 2
        assert all(ctx.get(current_message_event) is None for ctx in contexts)
        assert all(ctx.get(streaming_response_event) is None for ctx in contexts)
        assert cache.peek(scope, 101.0).activity_kind == "reading"
    finally:
        release.set()
        await cache.close()


@pytest.mark.asyncio
async def test_busy_background_previews_keep_activity_and_dreams(monkeypatch):
    hooks = companion_hooks.CompanionHooks.__new__(companion_hooks.CompanionHooks)
    cache = OwnerLivingSnapshotCache()
    scope = OwnerScope("instance", "adapter", "owner", 1)

    async def card(*args, **kwargs):
        await asyncio.sleep(0.33)
        return {"current_activity": "reading"}

    async def brief(persona):
        await asyncio.sleep(0.33)
        return {"scope_tag": "owner_private", "dreams": [{"title": "sailing"}]}

    async def synergy(persona, *, now_ts):
        await asyncio.sleep(0.33)
        return {"scope_tag": "owner_private", "unshared_dreams": ["sailing"]}

    monkeypatch.setattr(companion_hooks, "read_owner_activity_card", card)
    hooks.context = SimpleNamespace(
        companion=SimpleNamespace(database=None),
        companion_soul=SimpleNamespace(
            owner_private_living_brief=brief, owner_private_synergy_brief=synergy
        ),
    )
    try:
        cache.schedule_refresh(
            scope, lambda: hooks._load_owner_living("persona", "UTC")
        )
        assert cache.peek(scope, time.time()) is None
        await asyncio.gather(*cache._tasks)
        snapshot = cache.peek(scope, time.time())
        assert snapshot.activity_kind == "reading"
        assert "sailing" in snapshot.soul_brief
        assert "sailing" in snapshot.synergy_brief
    finally:
        await cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["embedding", "rerank"])
@pytest.mark.parametrize("outcome", ["success", "error", "cancel", "timeout"])
async def test_pooled_numeric_io_releases_event_and_preserves_job(kind, outcome):
    job = ContextVar("synthetic_job")
    token = job.set("active")
    contexts, rows = [], []

    async def perform(*args, **kwargs):
        # A pooled transport may keep an outstanding socket callback for minutes.
        contexts.append(copy_context())
        if outcome == "error":
            raise ValueError("provider error")
        if outcome == "cancel":
            raise asyncio.CancelledError
        if outcome == "timeout":
            await asyncio.Event().wait()
        if kind == "embedding":
            return [0.25, 0.5]
        return [SimpleNamespace(index=0, relevance_score=0.75)]

    provider = SimpleNamespace(
        get_embedding=perform,
        rerank=perform,
        get_dim=lambda: 2,
        get_model=lambda: "model",
        provider_config={"id": "test"},
    )
    route = (provider, "fingerprint", 10 if outcome == "timeout" else 1000)
    reads = CompanionVectorReads.__new__(CompanionVectorReads)
    reads._route = lambda _: route

    def enqueue(**kwargs):
        rows.append((kwargs["status"], current_message_event.get() is ref()))
        return True

    reads.context = SimpleNamespace(_db=SimpleNamespace(enqueue_provider_stat=enqueue))
    event = _event()
    ref = weakref.ref(event)
    try:
        with event_context(event):
            request = reads._perform(event, kind, route, "query", ["document"])
            if outcome == "success":
                result = await request
                if kind == "embedding":
                    assert result.values == (0.25, 0.5)
                else:
                    assert result == ((0, 0.75),)
            else:
                errors = {
                    "error": ValueError,
                    "cancel": asyncio.CancelledError,
                    "timeout": TimeoutError,
                }
                with pytest.raises(errors[outcome]):
                    await request
            assert current_message_event.get() is event
            assert job.get() == "active"
        del event, request
        # Drain the timeout's cancellation callbacks, leaving the simulated
        # pooled socket context alive without forcing a collection.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(contexts) == 1 and contexts[0].get(job) == "active"
        assert contexts[0].get(current_message_event) is None
        assert rows == [("completed" if outcome == "success" else "error", True)]
        assert ref() is None
    finally:
        job.reset(token)
