"""Verify authoritative v2 AGY sessions hit cache on stock community opencode-agy-cli-auth."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import Any

import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import (
    ImageURLPart,
    Message,
    TextPart,
    dump_messages_with_checkpoints,
)
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.modalities import _HISTORY_IMAGE
from astrbot.core.provider.sources.agy_cli_session import (
    _is_silent_reply_envelope,
    build_raw_assistant_wire_message,
)
from astrbot.core.source_manager import SourceObservation
from openai.types.chat.chat_completion import ChatCompletion, Choice
from openai.types.chat.chat_completion_message import ChatCompletionMessage
pytest.importorskip(
    "tests.test_agy_cli_session_cache",
    reason="External upstream test harness module not bundled in core snapshot",
)
from tests.test_agy_authoritative_v2 import _companion_stack, _record_event
from tests.test_agy_cli_session_cache import (
    _FakeAgyBridgeServer,
    _build_turn_contexts,
    _collect_stream,
    _make_provider,
)
from tests.test_source_authority import event_factory as event_factory
from tests.test_source_authority import sources as sources


def _completion(content: str, reasoning: str | None = None) -> ChatCompletion:
    msg_kwargs: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning is not None:
        msg_kwargs["reasoning_content"] = reasoning
    return ChatCompletion(
        id="chatcmpl-silent",
        created=1700000000,
        model="agy-cli/gemini-4-hydrogen",
        object="chat.completion",
        choices=[
            Choice(
                index=0,
                finish_reason="stop",
                message=ChatCompletionMessage(**msg_kwargs),
            )
        ],
    )


def test_silent_reply_envelope_detection():
    assert _is_silent_reply_envelope(
        '{"choice":"silent","delivery":"text","reply":"","private":{"reflection":"先听着"}}'
    )
    assert _is_silent_reply_envelope(
        '```json\n{"choice":"wait","delivery":"text","reply":"","private":{}}\n```'
    )
    assert _is_silent_reply_envelope(
        '{"choice":"end","delivery":"text","reply":"","private":{}}'
    )
    assert not _is_silent_reply_envelope(
        '{"choice":"continue","delivery":"text","reply":"你好呀","private":{}}'
    )
    assert not _is_silent_reply_envelope(
        '{"choice":"end","delivery":"text","reply":"晚安喵","private":{}}'
    )
    assert not _is_silent_reply_envelope("普通纯文本回复")

    wire, pending, is_silent = build_raw_assistant_wire_message(
        _completion(
            '{"choice":"silent","delivery":"text","reply":"","private":{"reflection":"沉默"}}',
            reasoning="先不插嘴",
        ),
        "先不插嘴",
    )
    assert wire is not None and not pending and is_silent is True


@pytest.mark.asyncio
async def test_stock_community_bridge_hits_cache_with_json_envelope_evidence_reborn_and_revocation(
    sources, event_factory
):
    """Unmodified _FakeAgyBridgeServer (stock 0.1.227 semantics) must hit cache on v2."""
    companion, hooks, _ = _companion_stack(sources)
    context = companion.context
    nonce = companion.history._boot_nonce
    server = _FakeAgyBridgeServer(
        [
            {
                "reasoning_content": "r1",
                "content": '{"choice":"continue","delivery":"text","reply":"早安主人喵~","private":{"reflection":"开心","life":{"mood":"开心"}}}',
            },
            {
                "reasoning_content": "r2",
                "content": '{"choice":"continue","delivery":"text","reply":"记得呢，刚才刚说过早安","private":{"reflection":"记着呢"}}',
            },
            {
                "reasoning_content": "r3",
                "content": '{"choice":"continue","delivery":"text","reply":"重新聊起新话题啦","private":{"reflection":"刷新了"}}',
            },
            {
                "reasoning_content": "r4",
                "content": '{"choice":"continue","delivery":"text","reply":"新会话也命中缓存啦","private":{"reflection":"流畅"}}',
            },
        ]
    )
    provider = _make_provider(server)
    cid = "conv-stock-community-v2"
    db_history: list[dict[str, Any]] = []
    reborn_prefix = [
        {"role": "user", "content": '<reborn_route v="2.5">route-1</reborn_route>', "_no_save": True},
        {"role": "assistant", "content": "ack-1", "_no_save": True},
        {"role": "user", "content": "route-2", "_no_save": True},
        {"role": "assistant", "content": "ack-2", "_no_save": True},
    ]
    try:
        # Turn 1: cold start with reborn prefix + durable user + temp companion evidence
        e1 = await _record_event(sources, event_factory, identity="901", body="早安")
        req1 = ProviderRequest(
            prompt="早安",
            system_prompt="BASE_PERSONA",
            contexts=[*copy.deepcopy(reborn_prefix), *copy.deepcopy(db_history)],
            extra_user_content_parts=[
                TextPart(text="<system_reminder>User ID: 100000001</system_reminder>"),
                TextPart(text="<reborn_tail>t1</reborn_tail>").mark_as_temp(),
            ],
            conversation=SimpleNamespace(cid=cid, token_usage=0),
        )
        await hooks.prepare(e1, req1)
        runner1 = ToolLoopAgentRunner()
        await runner1.reset(
            provider=provider,
            request=req1,
            run_context=ContextWrapper(context=SimpleNamespace(context=context, event=e1)),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=True,
        )
        _ = [frame async for frame in runner1.step()]
        assert server.calls[0]["reused"] is False
        assert server.calls[0]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:{nonce}-0"

        # DB persists ONLY durable user parts and public prose reply (no JSON envelope, no temp evidence)
        turn_1_user = next(
            m for m in reversed(runner1.run_context.messages) if m.role == "user"
        )
        turn_1_msgs = [turn_1_user, Message(role="assistant", content="早安主人喵~")]
        companion.history.bind_tail(e1, turn_1_msgs, prefix_length=1)
        db_history.extend(dump_messages_with_checkpoints(turn_1_msgs))

        # Turn 2: stock community server MUST hit exact history match & KV cache!
        e2 = await _record_event(sources, event_factory, identity="902", body="记得刚才说啥吗")
        req2 = ProviderRequest(
            prompt="记得刚才说啥吗",
            system_prompt="BASE_PERSONA",
            contexts=[*copy.deepcopy(reborn_prefix), *copy.deepcopy(db_history)],
            extra_user_content_parts=[
                TextPart(text="<reborn_tail>t2</reborn_tail>").mark_as_temp(),
            ],
            conversation=SimpleNamespace(cid=cid, token_usage=0),
        )
        await hooks.prepare(e2, req2)
        runner2 = ToolLoopAgentRunner()
        await runner2.reset(
            provider=provider,
            request=req2,
            run_context=ContextWrapper(context=SimpleNamespace(context=context, event=e2)),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=True,
        )
        _ = [frame async for frame in runner2.step()]
        assert server.calls[1]["reused"] is True, f"Turn 2 missed stock bridge cache: {server.calls[1]['reason']}"
        assert server.calls[1]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:{nonce}-0"
        assert len(server.calls[1]["tail"]) == 1
        assert "reborn_route" not in json.dumps(server.calls[1]["tail"], ensure_ascii=False)

        turn_2_user = next(
            m for m in reversed(runner2.run_context.messages) if m.role == "user"
        )
        turn_2_msgs = [turn_2_user, Message(role="assistant", content="记得呢，刚才刚说过早安")]
        companion.history.bind_tail(e2, turn_2_msgs, prefix_length=1)
        db_history.extend(dump_messages_with_checkpoints(turn_2_msgs))

        # Revoke Turn 1 source "901" -> epoch bumps 0 -> 1, old wire session evicted immediately
        await sources[0].record(SourceObservation(sources[0]._scope(e1), "901", "revoke"))
        e3 = await _record_event(sources, event_factory, identity="903", body="聊点别的")
        req3 = ProviderRequest(
            prompt="聊点别的",
            system_prompt="BASE_PERSONA",
            contexts=[*copy.deepcopy(reborn_prefix), *copy.deepcopy(db_history)],
            extra_user_content_parts=[
                TextPart(text="<reborn_tail>t3</reborn_tail>").mark_as_temp(),
            ],
            conversation=SimpleNamespace(cid=cid, token_usage=0),
        )
        await hooks.prepare(e3, req3)
        runner3 = ToolLoopAgentRunner()
        await runner3.reset(
            provider=provider,
            request=req3,
            run_context=ContextWrapper(context=SimpleNamespace(context=context, event=e3)),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=True,
        )
        _ = [frame async for frame in runner3.step()]
        assert server.calls[2]["reused"] is False
        assert server.calls[2]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:{nonce}-1"
        wire_3_dump = json.dumps(server.calls[2]["messages"], ensure_ascii=False)
        assert "早安" not in wire_3_dump
        assert "早安主人喵~" not in wire_3_dump
        assert all(key[1] == f"{nonce}-1" for key in provider._agy_session_manager._sessions if key[0] == cid)

        turn_3_user = next(
            m for m in reversed(runner3.run_context.messages) if m.role == "user"
        )
        turn_3_msgs = [turn_3_user, Message(role="assistant", content="重新聊起新话题啦")]
        companion.history.bind_tail(e3, turn_3_msgs, prefix_length=1)
        db_history.extend(dump_messages_with_checkpoints(turn_3_msgs))

        # Turn 4 immediately hits cache again on epoch 1
        e4 = await _record_event(sources, event_factory, identity="904", body="继续继续")
        req4 = ProviderRequest(
            prompt="继续继续",
            system_prompt="BASE_PERSONA",
            contexts=[*copy.deepcopy(reborn_prefix), *copy.deepcopy(db_history)],
            conversation=SimpleNamespace(cid=cid, token_usage=0),
        )
        await hooks.prepare(e4, req4)
        runner4 = ToolLoopAgentRunner()
        await runner4.reset(
            provider=provider,
            request=req4,
            run_context=ContextWrapper(context=SimpleNamespace(context=context, event=e4)),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=True,
        )
        _ = [frame async for frame in runner4.step()]
        assert server.calls[3]["reused"] is True
        assert server.calls[3]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:{nonce}-1"
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_json_silent_turns_both_dropped_and_think_only_preserve_v2_cache():
    """Silent JSON envelopes keep KV cache whether DB drops the turn or keeps think-only."""
    server = _FakeAgyBridgeServer(
        [
            {"reasoning_content": "t1", "content": '{"choice":"silent","delivery":"text","reply":"","private":{"reflection":"先旁听"}}'},
            {"reasoning_content": "t2", "content": '{"choice":"continue","delivery":"text","reply":"我来接一句~","private":{"reflection":"插话"}}'},
            {"reasoning_content": "t3", "content": '{"choice":"silent","delivery":"text","reply":"","private":{"reflection":"再听听"}}'},
            {"reasoning_content": "t4", "content": '{"choice":"continue","delivery":"text","reply":"看到啦","private":{"reflection":"回复"}}'},
        ]
    )
    provider = _make_provider(server)
    cid = "conv-silent-json-v2"
    epoch = "boot99-0"
    db_history: list[dict[str, Any]] = []

    # Turn 1 is silent and NOT persisted to DB
    c1 = _build_turn_contexts(db_history, "GROUP_SYS", "群友A: 随便聊聊", ["[Current companion evidence]\nev1"])
    await _collect_stream(
        provider,
        contexts=c1,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch,
    )
    assert server.calls[0]["reused"] is False

    # Turn 2 arrives with empty db_history (Turn 1 silent was not persisted) -> must NOT treat as /reset!
    c2 = _build_turn_contexts(db_history, "GROUP_SYS", "群友B: 猫猫在吗", ["[Current companion evidence]\nev2"])
    r2 = await _collect_stream(
        provider,
        contexts=c2,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch,
    )
    assert server.calls[1]["reused"] is True
    assert r2.usage.input_cached == 50000

    db_history.extend(
        [
            {"role": "user", "content": [{"type": "text", "text": "群友B: 猫猫在吗"}]},
            {"role": "assistant", "content": "我来接一句~"},
        ]
    )

    # Turn 3 is silent AND persisted with think-only assistant (which sanitizer turns into [companion:silent])
    c3 = _build_turn_contexts(db_history, "GROUP_SYS", "群友C: 午饭吃啥", ["[Current companion evidence]\nev3"])
    r3 = await _collect_stream(
        provider,
        contexts=c3,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch,
    )
    assert server.calls[2]["reused"] is True
    assert r3.usage.input_cached == 50000

    db_history.extend(
        [
            {"role": "user", "content": [{"type": "text", "text": "群友C: 午饭吃啥"}]},
            {"role": "assistant", "content": [{"type": "think", "think": "t3"}]},
        ]
    )

    # Turn 4 arrives with sanitized [companion:silent] in DB -> wire replay still hits cache!
    c4 = _build_turn_contexts(db_history, "GROUP_SYS", "群友B: 猫猫看这个", ["[Current companion evidence]\nev4"])
    r4 = await _collect_stream(
        provider,
        contexts=c4,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch,
    )
    assert server.calls[3]["reused"] is True
    assert r4.usage.input_cached == 50000


@pytest.mark.asyncio
async def test_history_image_and_multiframe_placeholder_preserve_v2_cache():
    """Downgrading Turn 1 still image or GIF frames to _HISTORY_IMAGE keeps v2 cache warm."""
    server = _FakeAgyBridgeServer(
        [
            {"content": '{"choice":"continue","delivery":"text","reply":"好可爱的猫猫图！","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"确实很可爱~","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"左下角是毛线球","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"新图片已切 epoch","private":{}}'},
        ]
    )
    provider = _make_provider(server)
    cid = "conv-img-v2"
    epoch0 = "bootimg-0"
    img_data_url = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="

    # Turn 1: user sends text + temporal multi-frame attachment + temp evidence
    c1 = [
        {"role": "system", "content": "SYS"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看看这个动图"},
                {"type": "text", "text": '[Temporal image source] {"kind":"animation","frames":[1,2]}'},
                {"type": "image_url", "image_url": {"url": img_data_url}},
                {"type": "image_url", "image_url": {"url": img_data_url}},
                {"type": "text", "text": "[Current companion evidence]\nev1", "_no_save": True},
            ],
        },
    ]
    await _collect_stream(
        provider,
        contexts=c1,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch0,
    )
    assert server.calls[0]["reused"] is False

    # Turn 2: modalities.py collapsed the 3-block frame group into one _HISTORY_IMAGE placeholder
    c2 = [
        {"role": "system", "content": "SYS"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看看这个动图"},
                {"type": "text", "text": _HISTORY_IMAGE},
            ],
        },
        {"role": "assistant", "content": "好可爱的猫猫图！"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "是不是很萌"},
                {"type": "text", "text": "[Current companion evidence]\nev2", "_no_save": True},
            ],
        },
    ]
    r2 = await _collect_stream(
        provider,
        contexts=c2,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch0,
    )
    assert server.calls[1]["reused"] is True
    assert r2.usage.input_cached == 50000

    # Turn 3: user explicitly recalls "上一张动图", restoring the attachment blocks
    c3 = [
        {"role": "system", "content": "SYS"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看看这个动图"},
                {"type": "text", "text": '[Temporal image source] {"kind":"animation","frames":[1,2]}'},
                {"type": "image_url", "image_url": {"url": img_data_url}},
                {"type": "image_url", "image_url": {"url": img_data_url}},
            ],
        },
        {"role": "assistant", "content": "好可爱的猫猫图！"},
        {"role": "user", "content": [{"type": "text", "text": "是不是很萌"}]},
        {"role": "assistant", "content": "确实很可爱~"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "刚才那张动图左下角是什么"},
                {"type": "text", "text": "[Current companion evidence]\nev3", "_no_save": True},
            ],
        },
    ]
    r3 = await _collect_stream(
        provider,
        contexts=c3,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch0,
    )
    assert server.calls[2]["reused"] is True
    assert r3.usage.input_cached == 50000

    # Turn 4: image revoked -> epoch rotates to bootimg-1 -> cache resets with zero old image
    c4 = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": [{"type": "text", "text": "是不是很萌"}]},
        {"role": "assistant", "content": "确实很可爱~"},
        {"role": "user", "content": [{"type": "text", "text": "撤回之后继续聊"}]},
    ]
    r4 = await _collect_stream(
        provider,
        contexts=c4,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch="bootimg-1",
    )
    assert server.calls[3]["reused"] is False
    assert r4.usage.input_cached == 0
    assert "iVBORw0KGgo" not in json.dumps(server.calls[3]["messages"])


@pytest.mark.asyncio
async def test_sliding_window_drop_and_cron_run_isolation():
    """Window truncation cleanly re-bootstraps, and separate cron runs get distinct v1 scopes."""
    server = _FakeAgyBridgeServer(
        [
            {"content": '{"choice":"continue","delivery":"text","reply":"r1","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"r2","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"r3","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"r4","private":{}}'},
            {"content": "cron-1-ok"},
            {"content": "cron-2-ok"},
        ]
    )
    provider = _make_provider(server)
    cid = "conv-window-v2"
    epoch = "bootwin-0"

    # Turn 1 + Turn 2 hit cache
    c1 = _build_turn_contexts([], "SYS", "turn-1", ["ev1"], include_reborn=False)
    await provider.text_chat(contexts=c1, conversation_id=cid, _authoritative_history=True, _authoritative_epoch=epoch)
    c2 = _build_turn_contexts(
        [{"role": "user", "content": [{"type": "text", "text": "turn-1"}]}, {"role": "assistant", "content": "r1"}],
        "SYS", "turn-2", ["ev2"], include_reborn=False,
    )
    await provider.text_chat(contexts=c2, conversation_id=cid, _authoritative_history=True, _authoritative_epoch=epoch)
    assert server.calls[1]["reused"] is True

    # Turn 3: sliding window drops turn-1 -> cleanly re-bootstraps without turn-1
    c3 = _build_turn_contexts(
        [{"role": "user", "content": [{"type": "text", "text": "turn-2"}]}, {"role": "assistant", "content": "r2"}],
        "SYS", "turn-3", ["ev3"], include_reborn=False,
    )
    await provider.text_chat(contexts=c3, conversation_id=cid, _authoritative_history=True, _authoritative_epoch=epoch)
    assert server.calls[2]["reused"] is False
    assert "turn-1" not in json.dumps(server.calls[2]["messages"])

    # Turn 4: immediately hits cache again on the new window!
    c4 = _build_turn_contexts(
        [
            {"role": "user", "content": [{"type": "text", "text": "turn-2"}]},
            {"role": "assistant", "content": "r2"},
            {"role": "user", "content": [{"type": "text", "text": "turn-3"}]},
            {"role": "assistant", "content": "r3"},
        ],
        "SYS", "turn-4", ["ev4"], include_reborn=False,
    )
    await provider.text_chat(contexts=c4, conversation_id=cid, _authoritative_history=True, _authoritative_epoch=epoch)
    assert server.calls[3]["reused"] is True

    # Two distinct CronMessageEvent runs on the same cid receive distinct v1 run scopes
    cron_headers = []
    for idx in (1, 2):
        cron_event = CronMessageEvent(
            context=SimpleNamespace(),
            session=MessageSession(
                platform_name="cron",
                message_type=MessageType.FRIEND_MESSAGE,
                session_id="cron-shared",
            ),
            message=f"cron tick {idx}",
        )
        req = ProviderRequest(
            prompt=f"cron tick {idx}",
            system_prompt="SYS",
            conversation=SimpleNamespace(cid="shared-cron-cid", token_usage=0),
        )
        runner = ToolLoopAgentRunner()
        await runner.reset(
            provider=provider,
            request=req,
            run_context=ContextWrapper(context=SimpleNamespace(event=cron_event)),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=False,
        )
        _ = [frame async for frame in runner.step()]
        cron_headers.append(server.calls[-1]["headers"]["x-magpie-session"])

    assert cron_headers[0].startswith("astrbot-authoritative-v1:shared-cron-cid:")
    assert cron_headers[1].startswith("astrbot-authoritative-v1:shared-cron-cid:")
    assert cron_headers[0] != cron_headers[1]
    assert not any(k[0] == "shared-cron-cid" for k in provider._agy_session_manager._sessions)


@pytest.mark.asyncio
async def test_cold_placeholder_upgraded_to_restored_image_and_ephemeral_visual_part():
    """Restoring pixels after a placeholder-only cold start must re-bootstrap instead of blinding the model."""
    img_data_url = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
    )
    server = _FakeAgyBridgeServer(
        [
            {"content": '{"choice":"continue","delivery":"text","reply":"先聊别的","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"我看见图上的字啦","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"记住了","private":{}}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"临时图也看过啦","private":{}}'},
        ]
    )
    provider = _make_provider(server)
    cid = "conv-placeholder-upgrade-v2"
    epoch = "bootupg-0"

    # Turn 1 (cold start after restart): earlier image is already downgraded to _HISTORY_IMAGE
    c1 = [
        {"role": "system", "content": "SYS"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "旧图消息"},
                {"type": "text", "text": _HISTORY_IMAGE},
            ],
        },
        {"role": "assistant", "content": "旧回复"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "今天天气不错"},
                {"type": "text", "text": "[Current companion evidence]\nev1", "_no_save": True},
            ],
        },
    ]
    await _collect_stream(
        provider,
        contexts=c1,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch,
    )
    assert server.calls[0]["reused"] is False
    assert "iVBORw0KGgo" not in json.dumps(server.calls[0]["messages"])

    # Turn 2: user asks about the old image -> AstrBot restores real image_url pixels.
    # Must NOT replay the placeholder-only wire history; must re-bootstrap with the real pixels!
    c2 = [
        {"role": "system", "content": "SYS"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "旧图消息"},
                {"type": "image_url", "image_url": {"url": img_data_url}},
            ],
        },
        {"role": "assistant", "content": "旧回复"},
        {"role": "user", "content": [{"type": "text", "text": "今天天气不错"}]},
        {"role": "assistant", "content": "先聊别的"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "刚才那张旧图里写了啥"},
                {"type": "image_url", "image_url": {"url": img_data_url}, "_no_save": True},
                {"type": "text", "text": "[Current companion evidence]\nev2", "_no_save": True},
            ],
        },
    ]
    await _collect_stream(
        provider,
        contexts=c2,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch,
    )
    assert server.calls[1]["reused"] is False
    assert "iVBORw0KGgo" in json.dumps(server.calls[1]["messages"])

    # Turn 3: historical image returns to _HISTORY_IMAGE and Turn 2's ephemeral _no_save image is gone -> hits cache!
    c3 = [
        {"role": "system", "content": "SYS"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "旧图消息"},
                {"type": "text", "text": _HISTORY_IMAGE},
            ],
        },
        {"role": "assistant", "content": "旧回复"},
        {"role": "user", "content": [{"type": "text", "text": "今天天气不错"}]},
        {"role": "assistant", "content": "先聊别的"},
        {"role": "user", "content": [{"type": "text", "text": "刚才那张旧图里写了啥"}]},
        {"role": "assistant", "content": "我看见图上的字啦"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "好嘞谢谢"},
                {"type": "text", "text": "[Current companion evidence]\nev3", "_no_save": True},
            ],
        },
    ]
    r3 = await _collect_stream(
        provider,
        contexts=c3,
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch=epoch,
    )
    assert server.calls[2]["reused"] is True
    assert r3.usage.input_cached == 50000
