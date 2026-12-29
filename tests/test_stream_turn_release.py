"""Verify reference lifetimes across the real QQ reply and delivery pipeline."""

import asyncio
import gc
import weakref

import pytest

from astrbot.core.companion.speech import HostSpeech
from astrbot.core.platform.astr_message_event import (
    current_message_event,
    event_context,
)
from astrbot.core.utils.metrics import Metric
from tests.iris_stage2.test_autonomy_pipeline import PERSONA, dialogue_transport
from tests.test_turn_memory_lifetime import _event


@pytest.mark.asyncio
async def test_periodic_metrics_do_not_inherit_the_scheduling_event(monkeypatch):
    monkeypatch.setattr(Metric, "_flush_task", None)
    monkeypatch.setattr(Metric, "_lock", None)
    monkeypatch.setattr(Metric, "_lock_loop", None)
    monkeypatch.setattr(Metric, "_upload_interval_seconds", 3600)
    event = _event()
    with event_context(event):
        async with Metric._get_lock():
            Metric._ensure_flush_task_locked()
            task = Metric._flush_task
            Metric._ensure_flush_task_locked()
            assert Metric._flush_task is task
        try:
            await asyncio.sleep(0)
            assert not task.done()
            assert current_message_event.get() is event
            assert task.get_context().get(current_message_event) is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert Metric._flush_task is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_delivered_reply_releases_runner_and_request(
    tmp_path, monkeypatch, stream
):
    """A successful reply must not depend on the next cyclic GC pass."""

    async def no_speech(*args, **kwargs):
        return None

    async def persona(**kwargs):
        return PERSONA, None, None, False

    monkeypatch.setenv("ASTRBOT_DISABLE_METRICS", "1")
    async with dialogue_transport(tmp_path, monkeypatch) as local:
        # The fixture's AsyncMock would keep all event arguments in call_args.
        monkeypatch.setattr(HostSpeech, "configured_for", no_speech)
        local.ctx.persona_manager.resolve_selected_persona = persona
        local.ctx.get_platform_inst = lambda pid: (
            local.adapter if pid == "default" else None
        )
        hooks = local.ctx.companion_hooks
        journal = hooks.input_journal
        original_bind = journal.bind
        runners = []

        def bind(event, runner):
            binding = original_bind(event, runner)
            assert binding.runner is runner
            runners.append(weakref.ref(runner))
            return binding

        monkeypatch.setattr(journal, "bind", bind)
        enabled = gc.isenabled()
        gc.disable()
        try:
            for i in range(2):
                event = await local.speak(
                    601 + i,
                    "continue",
                    f"reply {i}",
                    f"input {i}",
                    collect=True,
                    stream=stream,
                )
                assert len(local.bot.sends) == i + 1
                assert len(runners) == i + 1
                assert len(local.generations) == 1
                local.generations.clear()
                request = weakref.ref(event.get_extra("provider_request"))
                observed = weakref.ref(event)
                await asyncio.gather(*hooks.tasks)
                del event
                for _ in range(4):
                    await asyncio.sleep(0)
                assert runners[-1]() is None
                assert observed() is None
                assert request() is None
        finally:
            if enabled:
                gc.enable()
