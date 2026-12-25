"""Drive the registered AstrBot stages with an isolated OneBot peer and model."""

import asyncio
import copy
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.pipeline.context import PipelineContext
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.pipeline.stage_order import STAGES_ORDER
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.star import session_llm_manager
from astrbot.core.tools import knowledge_base_tools
from tests.iris_stage2.test_autonomy_pipeline import _UMO, dialogue_transport
from tests.iris_stage2.test_qq_turn import PERSONA


@asynccontextmanager
async def scheduled_dialogue(tmp_path, monkeypatch, *, stream, resume=False):
    """Use the registered dispatcher, model runner, source store and reply pipeline.

    Args:
        tmp_path: Fresh storage for this host and QQ transport.
        monkeypatch: Scoped replacement of the external endpoints.
        stream: Whether to run streaming delivery.

    Yields:
        Local host, real scheduler, model endpoint and timestamps from the boundaries.
    """
    async with dialogue_transport(
        tmp_path, monkeypatch, full_context=True, resume=resume
    ) as host:
        ctx = host.ctx
        provider = ctx.get_provider_by_id("offline")
        provider.offer_tool = False
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["provider_settings"].update(enable=True, streaming_response=stream)
        cfg["platform_settings"]["segmented_reply"]["enable"] = False
        cfg["timezone"] = "Asia/Shanghai"
        cfg["admins_id"] = []
        ctx.get_config = lambda *args, **kwargs: cfg
        ctx.get_platform_inst = lambda pid: host.adapter if pid == "default" else None
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        ctx.persona_manager.personas_v3 = []
        ctx.persona_manager.resolve_selected_persona = AsyncMock(
            return_value=(PERSONA, None, None, False)
        )
        ctx.subagent_orchestrator = None
        ctx._db = host.db
        tools = FunctionToolManager()
        ctx.get_llm_tool_manager = lambda: tools
        preferences = host.preferences
        monkeypatch.setattr(session_llm_manager, "sp", preferences)
        monkeypatch.setattr(knowledge_base_tools, "sp", preferences)
        monkeypatch.setattr(internal.Metric, "upload", AsyncMock())
        scheduler = PipelineScheduler(
            PipelineContext(cfg, SimpleNamespace(context=ctx), "offline", host.db)
        )
        await scheduler.initialize()
        assert [type(stage).__name__ for stage in scheduler.stages] == STAGES_ORDER

        times = {}
        journal = ctx.companion_hooks.input_journal
        accept = journal.accept
        model = provider.text_chat
        wire = host.bot.call_action

        async def accepted(*args, **kwargs):
            ticket = await accept(*args, **kwargs)
            if ticket is not None:
                times.setdefault("accepted", time.perf_counter())
            return ticket

        async def requested(**kwargs):
            times.setdefault("provider", time.perf_counter())
            return await model(**kwargs)

        async def sent(action, **kwargs):
            if action == "send_private_msg":
                times.setdefault("first_send", time.perf_counter())
            result = await wire(action, **kwargs)
            if action == "send_private_msg" and result.get("message_id"):
                times.setdefault("first_ack", time.perf_counter())
            return result

        monkeypatch.setattr(journal, "accept", accepted)
        monkeypatch.setattr(provider, "text_chat", requested)
        monkeypatch.setattr(host.bot, "call_action", sent)
        yield host, scheduler, provider, times


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_registered_qq_pipeline_reply_silence_and_replay(
    tmp_path, monkeypatch, stream
):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=stream) as (
        host,
        scheduler,
        provider,
        times,
    ):
        incoming = "今早在院子里看见了什么？"
        first = "第一朵木槿开了。"
        second = "我想再看看它。"
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": first + ("\n\n" if stream else "") + second,
            "private": {},
        }
        turn = await host.incoming_event(7201, incoming)
        times["dispatch"] = time.perf_counter()
        await asyncio.wait_for(scheduler.execute(turn), 12)
        times["completed"] = time.perf_counter()
        assert len(host.generations) == 1
        assert incoming in str(host.generations[0]["contexts"])
        assert turn.get_extra("_host_delivery_done").result()
        assert turn.get_extra("_host_conversation_reply_accepted") is True
        assert turn.get_extra("_history_archive_state") == "archived"
        sends = [
            payload
            for action, payload in host.bot.sends
            if action == "send_private_msg"
        ]
        assert len(sends) == (2 if stream else 1)
        assert first in str(sends[0]) and second in str(sends[-1])
        assert list(times) == [
            "dispatch",
            "accepted",
            "provider",
            "first_send",
            "first_ack",
            "completed",
        ]
        print(
            "IRIS_PIPELINE_MS",
            stream,
            {
                key: round((stamp - times["dispatch"]) * 1000, 2)
                for key, stamp in times.items()
            },
        )
        saved = json.loads(
            (
                await host.ctx.conversation_manager.get_conversation(_UMO, host.cid)
            ).history
        )
        assert first in str(saved) and second in str(saved)

        provider.response = {
            "choice": "silent",
            "delivery": "text",
            "reply": "",
            "private": {},
        }
        next_turn = await host.incoming_event(7202, "刚才你说了什么？")
        await asyncio.wait_for(scheduler.execute(next_turn), 12)
        assert len(host.generations) == 2
        replay = str(host.generations[-1]["contexts"])
        assert first in replay and second in replay
        assert next_turn.get_extra("companion_choice") == "silent"
        assert not next_turn.get_extra("_host_conversation_reply_accepted")
        assert [
            payload
            for action, payload in host.bot.sends
            if action == "send_private_msg"
        ] == sends


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["timeout", "no_id"])
async def test_real_scheduler_unwinds_delivery_without_reviving_a_draft(
    tmp_path, monkeypatch, loss
):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=True) as (
        host,
        scheduler,
        provider,
        times,
    ):
        original = host.bot.send_private_msg
        sent = []

        async def send(**payload):
            sent.append(payload["message"][0]["data"]["text"].strip())
            if len(sent) == 2:
                if loss == "timeout":
                    raise TimeoutError("Lost second receipt")
                return {"status": "ok", "retcode": 0, "data": {}}
            return await original(**payload)

        monkeypatch.setattr(host.bot, "send_private_msg", send)
        pieces = ["手心的花瓣。", "陌生的纸船。", "窗台的小风铃。"]
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "\n\n".join(pieces),
            "private": {},
        }
        turn = await host.incoming_event(7301, "那天你在窗边看到了什么？")
        if loss == "timeout":
            with pytest.raises(TimeoutError, match="Lost second receipt"):
                await asyncio.wait_for(scheduler.execute(turn), 12)
        else:
            await asyncio.wait_for(scheduler.execute(turn), 12)
        assert sent == (pieces[:2] if loss == "timeout" else pieces)
        assert turn.get_extra("_host_delivery_done").result() is (loss != "timeout")
        assert turn.get_extra("_host_conversation_reply_accepted") is True
        receipt = turn.get_extra("_host_response_send_receipt")
        assert receipt.accepted_sends == (1 if loss == "timeout" else 2)
        assert receipt.incomplete
        assert times["first_ack"] >= times["accepted"]

        provider.response = {
            "choice": "silent",
            "delivery": "text",
            "reply": "",
            "private": {},
        }
        next_turn = await host.incoming_event(7302, "刚才那条呢？")
        await asyncio.wait_for(scheduler.execute(next_turn), 12)
        saved = json.loads(
            (
                await host.ctx.conversation_manager.get_conversation(_UMO, host.cid)
            ).history
        )
        assert len(host.generations) == 2
        replay = str(
            [
                msg.content
                for msg in host.generations[-1]["contexts"]
                if msg.role == "assistant"
            ]
        )
        for content in (replay, str(saved)):
            assert pieces[0] in content and pieces[1] not in content
            assert (pieces[2] in content) == (loss != "timeout")
        assert next_turn.get_extra("companion_choice") == "silent"
        assert sent == (pieces[:2] if loss == "timeout" else pieces)
