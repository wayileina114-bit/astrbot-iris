"""Exercise the callbacks that share a QQ event with its full request history."""

import asyncio
import gc
import inspect
import weakref
from types import SimpleNamespace

import pytest

from astrbot.core.companion.answer_card import AnswerCardDelivery
from astrbot.core.companion.vector_index import MemoryVectorIndex
from astrbot.core.platform.astr_message_event import (
    current_message_event,
    event_context,
)
from tests.test_turn_memory_lifetime import _event


class _DeliveryEvent:
    def __init__(self):
        self.sent = []
        self.skip = False

    def get_platform_name(self):
        return "aiocqhttp"

    def get_extra(self, key, default=None):
        return self.skip if key == "answer_card_skip" else default

    async def send(self, message):
        self.sent.append(message)

    async def send_streaming(self, messages, use_fallback=False):
        async for message in messages:
            await self.send(message)
        return use_fallback


@pytest.mark.asyncio
@pytest.mark.parametrize("close_first", [False, True])
async def test_answer_card_releases_bound_senders_without_gc(close_first):
    delivery = AnswerCardDelivery(None, {})
    event = _DeliveryEvent()
    request = SimpleNamespace(system_prompt="")

    async def transform(message):
        return f"formatted {message}"

    async def transform_stream(messages):
        async for message in messages:
            yield f"stream {message}"

    async def chunks():
        yield "two"

    delivery.transform_chain = transform
    delivery.transform_stream = transform_stream
    await delivery.attach_delivery_renderer(event, request)
    await delivery.attach_delivery_renderer(event, request)
    await event.send("one")
    assert await event.send_streaming(chunks(), use_fallback=True)
    event.skip = True
    await event.send("three")
    assert event.sent == ["formatted one", "stream two", "three"]
    if close_first:
        await delivery.close()
        assert event.send == _DeliveryEvent.send.__get__(event)
        assert event.send_streaming == _DeliveryEvent.send_streaming.__get__(event)
    ref = weakref.ref(event)
    del event
    assert ref() is None
    await delivery.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_queued_send_keeps_event_until_delivery(stream):
    delivery = AnswerCardDelivery(None, {})
    event = _DeliveryEvent()
    event.skip = True
    sent = event.sent
    await delivery.attach_delivery_renderer(event, SimpleNamespace(system_prompt=""))

    async def chunks():
        yield "queued"

    assert inspect.iscoroutinefunction(event.send)
    assert inspect.iscoroutinefunction(event.send_streaming)
    ref = weakref.ref(event)
    pending = event.send_streaming(chunks()) if stream else event.send("queued")
    del event
    await pending
    assert sent == ["queued"]
    assert ref() is None
    await delivery.close()


@pytest.mark.asyncio
async def test_answer_card_close_preserves_custom_and_later_senders():
    event = _DeliveryEvent()
    delivery = AnswerCardDelivery(None, {})

    async def custom(message):
        return message

    async def replacement(messages, use_fallback=False):
        return use_fallback

    event.send = custom
    event.skip = True
    await delivery.attach_delivery_renderer(event, SimpleNamespace(system_prompt=""))
    assert await event.send("original") == "original"
    event.send_streaming = replacement
    await delivery.close()
    assert event.send is custom
    assert event.send_streaming is replacement


@pytest.mark.asyncio
@pytest.mark.parametrize("chained", [False, True])
async def test_reborn_factory_shares_live_event_only(chained):
    plugin = pytest.importorskip("data.plugins.astrbot_plugin_gemini_reborn.main")
    reborn = plugin.GeminiRebornPlugin.__new__(plugin.GeminiRebornPlugin)
    event = _event()
    ref = weakref.ref(event)
    cfg = {}
    if chained:

        async def previous(response):
            return "previous " + response

        event.set_extra("llm_response_filter_factory", lambda: previous)

    def observe(response, config, chat_key, *, event):
        assert event is ref() and event is not None
        assert event.get_extra("provider_request").history
        assert config is cfg and chat_key == "window"
        return response

    reborn._filter_response = observe
    reborn._install_response_filter(event, cfg, "window")
    factory = event.get_extra("llm_response_filter_factory")
    apply = factory()
    assert callable(getattr(apply, "stream_public_prefix", None)) is not chained
    assert await apply("reply") == ("previous reply" if chained else "reply")
    del apply, event
    assert ref() is None
    with pytest.raises(RuntimeError):
        factory()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_finished_backfill_releases_only_its_private_context(cancel):
    authority = SimpleNamespace(database=None, domain=lambda event: "domain")
    route = (object(), "model")
    index = MemoryVectorIndex(
        SimpleNamespace(companion=authority), SimpleNamespace(_route=lambda kind: route)
    )
    started, release = asyncio.Event(), asyncio.Event()

    async def run(owner, batch, selected):
        assert selected is route and current_message_event.get() is owner
        started.set()
        await release.wait()
        assert current_message_event.get() is owner
        return len(owner.get_extra("provider_request").history)

    index._backfill = run
    event = _event()
    ref = weakref.ref(event)
    with event_context(event):
        task = index.schedule_backfill(event)
        event.set_extra("_companion_backfill_task", task)
        await asyncio.wait_for(started.wait(), 3)
        assert index.schedule_backfill(event) is task
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release.set()
            assert await task == 64 * 1024
        await asyncio.sleep(0)
        assert current_message_event.get() is event
        assert not index._tasks and not index._backfills
        assert task.get_context().get(current_message_event) is None
    del event
    gc.collect()
    assert ref() is None
