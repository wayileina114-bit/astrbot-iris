"""Ownership boundaries for complete turns, including idle queue consumers."""

import asyncio
import gc
import weakref
from types import SimpleNamespace

import pytest

from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.db import FairWriteCoordinator
from astrbot.core.event_bus import EventBus
from astrbot.core.message.components import Plain
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.platform.astr_message_event import (
    AstrMessageEvent,
    current_message_event,
    event_context,
)
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata


def _event():
    """Build a real event with synthetic payloads and no platform connection."""
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "bot"
    message.sender = MessageMember(user_id="sender")
    message.message = [Plain("test")]
    message.raw_message = SimpleNamespace(message_type="text")
    event = AstrMessageEvent(
        "test", message, PlatformMetadata("demo", "test", "platform"), "user"
    )
    event.set_extra("provider_request", SimpleNamespace(history=bytearray(64 * 1024)))
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "unavailable", "cancelled"])
async def test_idle_bus_releases_last_event_before_another_arrives(outcome):
    scheduler = PipelineScheduler.__new__(PipelineScheduler)
    scheduler.ctx = SimpleNamespace(astrbot_config={})
    scheduler.stages = []
    bus = EventBus(
        asyncio.Queue(),
        {} if outcome == "unavailable" else {"default": scheduler},
        SimpleNamespace(get_conf_info=lambda origin: {"id": "default"}),
    )
    if outcome == "cancelled":
        bus.stopped_platforms.add("platform")
    dispatch = asyncio.create_task(bus.dispatch())
    try:
        event = _event()
        done = asyncio.get_running_loop().create_future()
        event.set_extra("_host_execution_completion", done)
        ref = weakref.ref(event)
        bus.event_queue.put_nowait(event)
        del event
        assert (await asyncio.wait_for(done, 3))["state"] == outcome
        for _ in range(3):
            await asyncio.sleep(0)
        assert not bus._pending_tasks
        assert not dispatch.done()
        gc.collect()
        assert ref() is None
    finally:
        dispatch.cancel()
        await asyncio.gather(dispatch, return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_writer_releases_first_turn_context_and_can_restart():
    written = []

    async def flush(batch):
        written.extend(batch)

    coord = FairWriteCoordinator(flush)
    try:
        for index in range(2):
            event = _event()
            ref = weakref.ref(event)
            with event_context(event):
                assert current_message_event.get() is event
                assert coord.enqueue_bg(index)
            del event
            await asyncio.wait_for(asyncio.shield(coord._task), 3)
            await asyncio.sleep(0)
            gc.collect()
            assert ref() is None
        assert written == [0, 1]
        assert coord.committed_bg == 2
    finally:
        await coord.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_commit_task_keeps_live_context_but_not_finished_turn(cancel):
    hooks = CompanionHooks.__new__(CompanionHooks)
    hooks.context = SimpleNamespace()
    hooks.tasks = set()
    hooks.active = True
    hooks._schedule_afterglow = lambda *_: None
    hooks._schedule_synergy_settlement = lambda *_: None
    started = asyncio.Event()
    release = asyncio.Event()

    async def commit(owner, feedback, **kwargs):
        assert current_message_event.get() is owner
        started.set()
        await release.wait()
        assert current_message_event.get() is owner
        return len(owner.get_extra("provider_request").history)

    hooks._commit = commit
    event = _event()
    ref = weakref.ref(event)
    event.set_extra("_companion_hook_owner", hooks)
    event.set_extra("companion_feedback", {"memory": ["test"]})
    response = SimpleNamespace(
        role="assistant",
        is_chunk=False,
        tools_call_name=[],
        finish_reason="stop",
        completion_text="reply",
    )
    with event_context(event):
        hooks.completed(event, response)
        task = event.get_extra("_companion_commit_task")
        await asyncio.wait_for(started.wait(), 3)
        assert task in hooks.tasks
        if cancel:
            task.cancel()
        release.set()
        await asyncio.wait({task}, timeout=3)
        assert task.done()
        if cancel:
            # Join the task so the caller consumes the cancellation traceback.
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.sleep(0)
        assert task.get_context().get(current_message_event) is None
        assert current_message_event.get() is event
        hooks.completed(event, response)
        assert event.get_extra("_companion_commit_task") is task
        assert not hooks.tasks
    del event
    gc.collect()
    assert ref() is None
    if cancel:
        assert task.cancelled()
    else:
        assert task.result() == 64 * 1024


@pytest.mark.asyncio
async def test_reply_callbacks_do_not_own_the_finished_event(tmp_path, monkeypatch):
    import time

    from astrbot.core.companion.speech import HostSpeech
    from astrbot.core.provider.entities import ProviderRequest
    from tests.iris_stage2.test_qq_turn import (
        OWNER_DM,
        OWNER_ID,
        _make_qq_event,
        build_real_qq_runtime,
        seed_real_source,
    )

    async def no_speech(*args, **kwargs):
        return None

    db, sources, comp, _, hooks, _ = await build_real_qq_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(HostSpeech, "configured_for", no_speech)
    try:
        event = _make_qq_event(
            comp.context, OWNER_DM, message_id="turn", sender_id=OWNER_ID, text="hi"
        )
        await seed_real_source(
            db,
            sources,
            event,
            "turn",
            sender_id=OWNER_ID,
            text="hi",
            occurred_at=time.time(),
        )
        await hooks.prepare(event, ProviderRequest(prompt="hi", contexts=[]))
        factory = event.get_extra("llm_response_filter_factory")
        interrupted = event.get_extra("llm_reply_interrupted_callback")
        assert factory().event is event
        assert callable(interrupted)
        await asyncio.gather(*hooks.tasks)
        await asyncio.sleep(0)
        ref = weakref.ref(event)
        del event
        gc.collect()
        assert ref() is None
        with pytest.raises(RuntimeError):
            factory()
        interrupted("late")
        assert not hooks.tasks
    finally:
        await hooks.close()
        await db.close()
