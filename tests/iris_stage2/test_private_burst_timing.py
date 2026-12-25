"""Verify private burst handling through the registered QQ pipeline."""

import asyncio
import time

import pytest

from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_private_two_parts(tmp_path, monkeypatch, stream):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=stream) as (
        host,
        scheduler,
        provider,
        times,
    ):
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "一起去吧。",
            "private": {},
        }
        first = await host.incoming_event(8651, "我刚才想说的是")
        second = await host.incoming_event(8652, "周末去看海")
        started = time.perf_counter()

        async def follow():
            await asyncio.sleep(1.35)
            await scheduler.execute(second)

        async def third():
            await asyncio.sleep(2.65)
            await scheduler.execute(await host.incoming_event(8653, "如果不下雨的话"))

        pending = [third()] if stream else []
        await asyncio.gather(scheduler.execute(first), follow(), *pending)
        print(
            "dispatch",
            round(times["provider"] - started, 3),
            len(host.generations),
            len(host.bot.sends),
        )
        assert len(host.generations) == 1
        body = str(host.generations[0]["contexts"])
        assert 0 <= body.find("我刚才想说的是") < body.find("周末去看海")
        if stream:
            assert body.find("周末去看海") < body.find("如果不下雨的话")
        assert len(host.bot.sends) == 1
        import json

        from tests.iris_stage2.test_autonomy_pipeline import _UMO

        archive = str(
            json.loads(
                (
                    await host.ctx.conversation_manager.get_conversation(_UMO, host.cid)
                ).history
            )
        )
        assert "我刚才想说的是" in archive and "周末去看海" in archive
        assert "[QQ " not in archive
        if stream:
            assert "如果不下雨的话" in archive
        assert not first.get_extra("_timeline_last_attempt")["focus"]


@pytest.mark.asyncio
async def test_private_burst_boundaries(monkeypatch):
    from types import SimpleNamespace

    from astrbot.core.companion import participation as part
    from astrbot.core.message.components import Image, Plain

    group = part.GroupAdmissionCoordinator()
    key = ("scope", "session", "actor", None, None, None)
    loop = asyncio.get_running_loop()
    extras = {
        "_companion_group_queue_key": key,
        "_companion_group_queue_entered": loop.time(),
    }
    item = SimpleNamespace(
        get_extra=extras.get,
        is_stopped=lambda: False,
        message_str="ok",
        get_sender_id=lambda: "actor",
        get_platform_name=lambda: "aiocqhttp",
        is_private_chat=lambda: True,
        get_messages=lambda: [Plain("ok")],
    )
    assert group._private_text(item)
    item.is_private_chat = lambda: False
    assert not group._private_text(item)
    item.is_private_chat = lambda: True
    item.get_platform_name = lambda: "other"
    assert not group._private_text(item)
    item.get_platform_name = lambda: "aiocqhttp"
    item.get_messages = lambda: [Plain("ok"), Image()]
    assert not group._private_text(item)
    item.get_messages = lambda: [Plain("ok")]
    await asyncio.wait_for(
        group.wait_for_burst(item, started_at=loop.time() - 4.6), timeout=0.25
    )


@pytest.mark.asyncio
async def test_private_second_message_arrives_during_recall(tmp_path, monkeypatch):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        host,
        scheduler,
        provider,
        times,
    ):
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "看海。",
            "private": {},
        }
        front = await host.incoming_event(8951, "我说的是周末")
        tail = await host.incoming_event(8952, "一起去海边的事情")
        started = asyncio.Event()
        release = asyncio.Event()
        old = host.ctx.companion.recall
        queries = []

        async def recall(event, query, *args, **kwargs):
            queries.append(query)
            if len(queries) == 1:
                started.set()
                await asyncio.wait_for(release.wait(), 8)
            return await old(event, query, *args, **kwargs)

        monkeypatch.setattr(host.ctx.companion, "recall", recall)
        turn = asyncio.create_task(scheduler.execute(front))
        await asyncio.wait_for(started.wait(), 10)
        next_turn = asyncio.create_task(scheduler.execute(tail))
        try:
            for _ in range(300):
                if tail.get_extra("_companion_group_queue_key"):
                    break
                await asyncio.sleep(0.01)
        finally:
            release.set()
        await asyncio.gather(turn, next_turn)
        assert len(host.generations) == len(host.bot.sends) == 1
        body = str(host.generations[0]["contexts"])
        assert 0 <= body.find("我说的是周末") < body.find("一起去海边的事情")
        assert "我说的是周末" in queries[-1] and "一起去海边的事情" in queries[-1]
        from tests.iris_stage2.test_autonomy_pipeline import _UMO

        archive = (
            await host.ctx.conversation_manager.get_conversation(_UMO, host.cid)
        ).history
        import json

        archive = str(json.loads(archive))
        assert "我说的是周末" in archive and "一起去海边的事情" in archive
