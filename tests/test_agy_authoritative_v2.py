import base64
import copy
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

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
from astrbot.core.companion.continuity import VISIBILITY as CONTINUITY_VISIBILITY
from astrbot.core.companion.history import MAX_TRACKED_CONVERSATIONS
from astrbot.core.companion.memory_references import MemoryReferences
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.headers import build_conversation_headers
from astrbot.core.source_manager import SourceObservation
pytest.importorskip(
    "tests.test_agy_cli_session_cache",
    reason="External upstream test harness module not bundled in core snapshot",
)
from tests.test_agy_cli_session_cache import (
    _collect_stream,
    _FakeAgyBridgeServer,
    _make_provider,
)
from tests.test_companion_memory import manager_for, proposal
from tests.test_source_authority import event_factory as event_factory
from tests.test_source_authority import sources as sources


def _png_data_url(color: str = "red") -> str:
    stream = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(stream, format="PNG")
    return "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode("ascii")


def _companion_stack(sources, *, config: dict | None = None):
    companion = manager_for(sources)
    companion.context.companion = companion
    if config is not None:
        companion.context.companion_configuration = config
    references = MemoryReferences(companion.context)
    references.initialize()
    sources[0]._test_resources.append(references)
    hooks = CompanionHooks(companion.context)
    companion.context.companion_hooks = hooks
    return companion, hooks, references


async def _record_event(
    sources,
    event_factory,
    *,
    identity: str,
    group: str = "",
    sender: str = "200",
    body: str = "hello",
    persona: str = "cat",
    conversation_id: str | None = None,
):
    event = event_factory(group=group, sender=sender, identity=identity, body=body)
    event.set_extra("_trace_persona_id", persona)
    if conversation_id is not None:
        event.set_extra("_companion_conversation_id", conversation_id)
    await sources[0].record(sources[0].freeze(event))
    return event


def test_build_conversation_headers_v1_and_v2():
    assert build_conversation_headers(None, authoritative_agy=True) == {}
    assert build_conversation_headers("", authoritative_agy=True, authoritative_epoch="x-0") == {}

    non_auth = build_conversation_headers(
        "conv-1", authoritative_agy=False, authoritative_epoch="abc123-0"
    )
    assert non_auth["x-magpie-session"] == "conv-1"
    assert non_auth["x-astrbot-conversation-id"] == "conv-1"
    assert non_auth["x-session-id"] == "conv-1"

    v1 = build_conversation_headers("conv-1", authoritative_agy=True)
    assert v1["x-magpie-session"] == "astrbot-authoritative-v1:conv-1"

    v1_empty_epoch = build_conversation_headers(
        "conv-1", authoritative_agy=True, authoritative_epoch=""
    )
    assert v1_empty_epoch["x-magpie-session"] == "astrbot-authoritative-v1:conv-1"

    v2 = build_conversation_headers(
        "conv-1", authoritative_agy=True, authoritative_epoch="abc123-0"
    )
    assert v2["x-magpie-session"] == "astrbot-authoritative-v2:conv-1:abc123-0"


@pytest.mark.asyncio
async def test_assemble_context_places_durable_parts_and_media_before_temp():
    img_main = _png_data_url("red")
    img_frame_1 = _png_data_url("green")
    img_frame_2 = _png_data_url("blue")
    req = ProviderRequest(
        prompt="看看这张图",
        image_urls=[img_main],
        extra_user_content_parts=[
            TextPart(text="<system_reminder>User ID: 200</system_reminder>"),
            TextPart(text="<system_reminder>Current turn has no image</system_reminder>").mark_as_temp(),
            TextPart(text="[Image 1: durable label]"),
            TextPart(text='[Temporal image source] {"kind":"animation"}'),
            ImageURLPart(image_url=ImageURLPart.ImageURL(url=img_frame_1)),
            ImageURLPart(image_url=ImageURLPart.ImageURL(url=img_frame_2)),
            TextPart(text="[My current life] drinking tea").mark_as_temp(),
            TextPart(text='[Temporal image source] {"kind":"video"}').mark_as_temp(),
            ImageURLPart(image_url=ImageURLPart.ImageURL(url=img_frame_1)).mark_as_temp(),
            {"type": "text", "text": "[Current companion evidence]", "_no_save": True},
        ],
    )

    assembled = await req.assemble_context()
    blocks = assembled["content"]
    labels = [
        b.get("text") if b.get("type") == "text" else ("temp_img" if b.get("_no_save") else "durable_img")
        for b in blocks
    ]
    assert labels == [
        "看看这张图",
        "<system_reminder>User ID: 200</system_reminder>",
        "[Image 1: durable label]",
        '[Temporal image source] {"kind":"animation"}',
        "durable_img",
        "durable_img",
        "durable_img",
        "<system_reminder>Current turn has no image</system_reminder>",
        "[My current life] drinking tea",
        '[Temporal image source] {"kind":"video"}',
        "temp_img",
        "[Current companion evidence]",
    ]

    saved = dump_messages_with_checkpoints([Message.model_validate(assembled)])
    saved_content = saved[0]["content"]
    assert len(saved_content) == 7
    prefix_blocks = Message.model_validate(
        {"role": "user", "content": blocks[: len(saved_content)]}
    ).model_dump()["content"]
    assert prefix_blocks == saved_content
    assert all(b.get("_no_save") for b in blocks[len(saved_content) :])


@pytest.mark.asyncio
async def test_assemble_context_image_capture_failed_placeholder():
    req = ProviderRequest(
        prompt="",
        extra_user_content_parts=[
            ImageURLPart(
                image_url=ImageURLPart.ImageURL(url="file:///nonexistent_missing_image_12345.png")
            )
        ],
    )
    assembled = await req.assemble_context()
    assert assembled == {"role": "user", "content": [{"type": "text", "text": "[Image unavailable]"}]}


@pytest.mark.asyncio
async def test_history_epoch_persists_across_turns_and_new_memories(sources, event_factory):
    companion, hooks, references = _companion_stack(sources)
    cid = "conv-persist"
    try:
        e1 = await _record_event(
            sources, event_factory, identity="101", body="First turn", conversation_id=cid
        )
        prep1 = await companion.prepare(e1)
        e1.set_extra("_companion_prepared", prep1)
        e1.set_extra("_companion_hook_owner", hooks)
        [m1] = await companion.remember(e1, prep1, [proposal(key="drink", source_ids=["101"])])
        refs1 = await references.issue(e1, [m1])
        e1.set_extra("_companion_injection_sources", (hooks, prep1, refs1))

        msgs1 = [Message(role="user", content="First turn")]
        companion.history.bind_tail(e1, msgs1, prefix_length=0)
        await companion.history.provider_view(e1, msgs1)
        epoch1 = e1.get_extra("_companion_agy_authority_epoch")
        assert epoch1 == f"{companion.history._boot_nonce}-0"

        # Second call within same turn preserves exact epoch
        await companion.history.provider_view(e1, msgs1)
        assert e1.get_extra("_companion_agy_authority_epoch") == epoch1

        msgs1.append(Message(role="assistant", content="Noted."))
        companion.history.bind_tail(e1, msgs1, prefix_length=1)

        e2 = await _record_event(
            sources, event_factory, identity="102", body="Second turn", conversation_id=cid
        )
        prep2 = await companion.prepare(e2)
        e2.set_extra("_companion_prepared", prep2)
        e2.set_extra("_companion_hook_owner", hooks)
        [m2] = await companion.remember(
            e2, prep2, [proposal(key="snack", content="Likes cakes.", source_ids=["102"])]
        )
        refs2 = await references.issue(e2, [m2])
        e2.set_extra("_companion_injection_sources", (hooks, prep2, refs2))

        msgs2 = [*msgs1, Message(role="user", content="Second turn")]
        companion.history.bind_tail(e2, msgs2, prefix_length=2)
        await companion.history.provider_view(e2, msgs2)
        assert e2.get_extra("_companion_agy_authority_epoch") == epoch1
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_history_epoch_bumps_on_recalled_message_or_nearby_source(sources, event_factory):
    companion, hooks, _ = _companion_stack(sources)
    cid = "conv-recall"
    try:
        nearby = await _record_event(
            sources, event_factory, group="500", identity="100", body="Earlier group chat", conversation_id=cid
        )
        e1 = await _record_event(
            sources, event_factory, group="500", identity="101", body="Current message", conversation_id=cid
        )
        prep1 = await companion.prepare(
            e1, nearby_refs=[("100", (await sources[0].read(nearby, "100"))["revision"])]
        )
        e1.set_extra("_companion_prepared", prep1)
        e1.set_extra("_companion_hook_owner", hooks)

        # Even with empty messages, nearby_ref in prepared.sources is tracked in epoch 0
        await companion.history.provider_view(e1, [])
        nonce = companion.history._boot_nonce
        assert e1.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        # Recall nearby source "100" before Turn 2
        await sources[0].record(SourceObservation(sources[0]._scope(e1), "100", "revoke"))
        e2 = await _record_event(
            sources, event_factory, group="500", identity="102", body="Next message", conversation_id=cid
        )
        e2.set_extra("_companion_prepared", await companion.prepare(e2))
        e2.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(e2, [])
        assert e2.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"

        # Also verify recalling a bound message bumps epoch from 1 -> 2
        msgs2 = [Message(role="user", content="Next message"), Message(role="assistant", content="Ok")]
        companion.history.bind_tail(e2, msgs2, prefix_length=0)
        await sources[0].record(SourceObservation(sources[0]._scope(e2), "102", "revoke"))

        e3 = await _record_event(
            sources, event_factory, group="500", identity="103", body="Third message", conversation_id=cid
        )
        e3.set_extra("_companion_prepared", await companion.prepare(e3))
        e3.set_extra("_companion_hook_owner", hooks)
        msgs3 = [*msgs2, Message(role="user", content="Third message")]
        companion.history.bind_tail(e3, msgs3, prefix_length=2)
        view3 = await companion.history.provider_view(e3, msgs3)
        assert len(view3) == 1
        assert e3.get_extra("_companion_agy_authority_epoch") == f"{nonce}-2"
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_history_epoch_bumps_on_retracted_or_revised_memory_core_and_dossier(sources, event_factory):
    config = {
        "capability_activation": {"memory": True},
        "memory": {
            "memory_core": {"enabled": True, "max_blocks": 8, "max_chars_per_block": 300},
            "dossier": {"enabled": True, "max_chars": 2400},
        },
    }
    companion, hooks, references = _companion_stack(sources, config=config)
    nonce = companion.history._boot_nonce
    try:
        # 1. Ordinary memory retracted/revised between turns (even with silent Turn 1)
        cid_mem = "conv-mem"
        e1 = await _record_event(sources, event_factory, identity="201", conversation_id=cid_mem)
        prep1 = await companion.prepare(e1)
        e1.set_extra("_companion_prepared", prep1)
        e1.set_extra("_companion_hook_owner", hooks)
        [m1] = await companion.remember(e1, prep1, [proposal(source_ids=["201"])])
        refs1 = await references.issue(e1, [m1])
        e1.set_extra("_companion_injection_sources", (hooks, prep1, refs1))
        await companion.history.provider_view(e1, [])
        assert e1.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        await companion.remember(
            e1,
            prep1,
            [
                proposal(
                    operation="revise",
                    memory_id=m1["memory_id"],
                    expected_revision=1,
                    content="Sender actually prefers coffee.",
                    source_ids=["201"],
                )
            ],
        )
        e2 = await _record_event(sources, event_factory, identity="202", conversation_id=cid_mem)
        e2.set_extra("_companion_prepared", await companion.prepare(e2))
        e2.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(e2, [])
        assert e2.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"
        # Subsequent clean turn stays on epoch 1
        e3 = await _record_event(sources, event_factory, identity="203", conversation_id=cid_mem)
        e3.set_extra("_companion_prepared", await companion.prepare(e3))
        e3.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(e3, [])
        assert e3.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"

        # 2. Core memory deleted/updated
        cid_core = "conv-core"
        c1 = await _record_event(sources, event_factory, identity="301", conversation_id=cid_core)
        cprep1 = await companion.prepare(c1)
        c1.set_extra("_companion_prepared", cprep1)
        c1.set_extra("_companion_hook_owner", hooks)
        core_receipt = await companion.core.manage(
            c1, cprep1, action="set", label="Rule", content="Keep concise.", kind="rule"
        )
        core_block = (await companion.core.blocks(c1))[0]
        core_refs = await references.issue(c1, [core_block], kind="core_memory")
        c1.set_extra("_companion_injection_sources", (hooks, cprep1, core_refs))
        await companion.history.provider_view(c1, [])
        assert c1.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        await companion.core.manage(c1, cprep1, action="delete", label="Rule")
        assert core_receipt["state"] == "committed"
        c2 = await _record_event(sources, event_factory, identity="302", conversation_id=cid_core)
        c2.set_extra("_companion_prepared", await companion.prepare(c2))
        c2.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(c2, [])
        assert c2.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"

        # 3. Dossier updated
        cid_dos = "conv-dossier"
        d1 = await _record_event(sources, event_factory, identity="401", conversation_id=cid_dos)
        dprep1 = await companion.prepare(d1)
        d1.set_extra("_companion_prepared", dprep1)
        d1.set_extra("_companion_hook_owner", hooks)
        dossier_body = "\n".join(
            [
                "## 他是谁",
                "- 主人",
                "## 怎么相处",
                "- 自然交流",
                "## 重要的事",
                "- 喜欢绿茶",
                "## 最近的状态",
                "- 2026-12-03：正在调试缓存",
                "## 进行中的事",
                "- 完成测试",
            ]
        )
        up1 = await companion.dossier.update(d1, dprep1, content=dossier_body)
        assert up1["ok"] is True
        dos_view = await companion.dossier.injected_view(d1, today="2026-12-03")
        dos_refs = await references.issue(d1, [dos_view], kind="companion_dossier")
        d1.set_extra("_companion_injection_sources", (hooks, dprep1, dos_refs))
        await companion.history.provider_view(d1, [])
        assert d1.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        up2 = await companion.dossier.update(
            d1,
            dprep1,
            content=dossier_body.replace("喜欢绿茶", "改喝乌龙茶"),
            expected_revision=up1["revision"],
        )
        assert up2["ok"] is True
        d2 = await _record_event(sources, event_factory, identity="402", conversation_id=cid_dos)
        d2.set_extra("_companion_prepared", await companion.prepare(d2))
        d2.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(d2, [])
        assert d2.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_group_chat_actor_scoped_memory_bumps_epoch_while_group_memory_reuses(
    sources, event_factory
):
    config = {
        "capability_activation": {"memory": True},
        "identity": {"owner_ids": ["200"]},
        "memory": {"visibility": {"owner_continuity_groups": ["301"]}},
    }
    companion, hooks, references = _companion_stack(sources, config=config)
    nonce = companion.history._boot_nonce
    try:
        # Create an actor-scoped personal_continuity memory owned by speaker 200 in private chat
        owner_priv = await _record_event(
            sources, event_factory, group="", sender="200", identity="500", body="记住在群里用轻松语气"
        )
        priv_prep = await companion.prepare(owner_priv)
        owner_priv.set_extra("_companion_prepared", priv_prep)
        owner_priv.set_extra("_companion_hook_owner", hooks)
        [behavior_receipt] = await companion.remember(
            owner_priv,
            priv_prep,
            [
                proposal(
                    key="tone-rule",
                    content="记住在群里用轻松语气",
                    memory_type="behavior",
                    source_ids=["500"],
                )
            ],
            automatic=True,
        )

        # Part A: Group chat turn 1 (speaker 200) exposes actor-scoped continuity memory -> epoch 0
        cid_actor = "group-301-actor"
        g_a = await _record_event(
            sources, event_factory, group="301", sender="200", identity="501", conversation_id=cid_actor
        )
        prep_a = await companion.prepare(g_a)
        g_a.set_extra("_companion_prepared", prep_a)
        g_a.set_extra("_companion_hook_owner", hooks)
        recalled_a = await companion.recall(g_a, "轻松语气", for_injection=True)
        behavior_mem = next(
            item for item in recalled_a if item["memory_id"] == behavior_receipt["memory_id"]
        )
        assert behavior_mem["visibility"] == CONTINUITY_VISIBILITY
        actor_refs = await references.issue(g_a, [behavior_mem])
        g_a.set_extra("_companion_injection_sources", (hooks, prep_a, actor_refs))
        await companion.history.provider_view(g_a, [])
        assert g_a.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        # Turn 2 (speaker 201 in SAME group) -> actor-scoped ref denied for 201 -> epoch bumps to 1!
        g_b = await _record_event(
            sources, event_factory, group="301", sender="201", identity="502", conversation_id=cid_actor
        )
        g_b.set_extra("_companion_prepared", await companion.prepare(g_b))
        g_b.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(g_b, [])
        assert g_b.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"

        # Part B: Ordinary group memory exposed to speaker 200 -> speaker 201 reuses SAME epoch 0!
        cid_group = "group-301-shared"
        g_s1 = await _record_event(
            sources, event_factory, group="301", sender="200", identity="503", conversation_id=cid_group
        )
        prep_s1 = await companion.prepare(g_s1)
        g_s1.set_extra("_companion_prepared", prep_s1)
        g_s1.set_extra("_companion_hook_owner", hooks)
        [shared_mem] = await companion.remember(
            g_s1, prep_s1, [proposal(key="group-plan", content="周末去吃火锅", source_ids=["503"])]
        )
        shared_refs = await references.issue(g_s1, [shared_mem])
        g_s1.set_extra("_companion_injection_sources", (hooks, prep_s1, shared_refs))
        await companion.history.provider_view(g_s1, [])
        assert g_s1.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        g_s2 = await _record_event(
            sources, event_factory, group="301", sender="201", identity="504", conversation_id=cid_group
        )
        g_s2.set_extra("_companion_prepared", await companion.prepare(g_s2))
        g_s2.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(g_s2, [])
        assert g_s2.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_history_epoch_bumps_on_persona_truncation_and_revoked_injection_error(
    sources, event_factory
):
    companion, hooks, references = _companion_stack(sources)
    nonce = companion.history._boot_nonce
    cid = "conv-edge"
    try:
        e1 = await _record_event(
            sources, event_factory, identity="601", persona="cat", conversation_id=cid
        )
        prep1 = await companion.prepare(e1)
        e1.set_extra("_companion_prepared", prep1)
        e1.set_extra("_companion_hook_owner", hooks)
        msgs = [
            Message(role="user", content="u1"),
            Message(role="assistant", content="a1"),
            Message(role="user", content="u2"),
        ]
        await companion.history.provider_view(e1, msgs)
        assert e1.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        # History truncation (3 -> 1) keeps epoch 0: the relay rejects the shortened
        # history on its own, so the dropped rows never survive upstream.
        e2 = await _record_event(
            sources, event_factory, identity="602", persona="cat", conversation_id=cid
        )
        e2.set_extra("_companion_prepared", await companion.prepare(e2))
        e2.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(e2, [Message(role="user", content="u3")])
        assert e2.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        # Persona switch ("cat" -> "dog") bumps 0 -> 1
        e3 = await _record_event(
            sources, event_factory, identity="603", persona="dog", conversation_id=cid
        )
        e3.set_extra("_companion_prepared", await companion.prepare(e3))
        e3.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(e3, [Message(role="user", content="u3")])
        assert e3.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"

        # Injected memory revoked mid-turn raises ValueError and bumps epoch 1 -> 2
        e4 = await _record_event(
            sources, event_factory, identity="604", persona="dog", conversation_id=cid
        )
        prep4 = await companion.prepare(e4)
        e4.set_extra("_companion_prepared", prep4)
        e4.set_extra("_companion_hook_owner", hooks)
        [mem] = await companion.remember(e4, prep4, [proposal(source_ids=["604"])])
        refs4 = await references.issue(e4, [mem])
        e4.set_extra("_companion_injection_sources", (hooks, prep4, refs4))
        await sources[0].record(SourceObservation(sources[0]._scope(e4), "604", "revoke"))
        with pytest.raises(ValueError, match="Injected memory|source"):
            await companion.history.provider_view(e4, [])
        assert e4.get_extra("_companion_agy_authority_epoch") is None

        # Next valid turn in same conversation gets bumped epoch 2
        e5 = await _record_event(
            sources, event_factory, identity="605", persona="dog", conversation_id=cid
        )
        e5.set_extra("_companion_prepared", await companion.prepare(e5))
        e5.set_extra("_companion_hook_owner", hooks)
        await companion.history.provider_view(e5, [])
        assert e5.get_extra("_companion_agy_authority_epoch") == f"{nonce}-2"

        # LRU eviction keeps bounded tracker size <= MAX_TRACKED_CONVERSATIONS
        for idx in range(MAX_TRACKED_CONVERSATIONS + 5):
            ev = await _record_event(
                sources,
                event_factory,
                identity=f"lru-{idx}",
                persona="cat",
                conversation_id=f"lru-conv-{idx}",
            )
            ev.set_extra("_companion_prepared", await companion.prepare(ev))
            ev.set_extra("_companion_hook_owner", hooks)
            await companion.history.provider_view(ev, [])
        assert len(companion.history._authority_epochs) == MAX_TRACKED_CONVERSATIONS
        assert cid not in companion.history._authority_epochs
    finally:
        await hooks.close()


@pytest.mark.asyncio
async def test_openai_source_forwards_v2_and_v1_headers_on_chat_and_stream():
    server = _FakeAgyBridgeServer(
        [
            {"content": "reply-1"},
            {"content": "reply-2"},
            {"content": "reply-3"},
            {"content": "reply-4"},
        ]
    )
    provider = _make_provider(server)
    cid = "conv-wire-v2"

    r1 = await provider.text_chat(
        prompt="hello",
        system_prompt="SYS",
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch="boot01-0",
    )
    assert r1.completion_text == "reply-1"
    assert server.calls[0]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:boot01-0"

    r2 = await _collect_stream(
        provider,
        contexts=[
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "reply-1"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "next"},
                    {"type": "text", "text": "temp-2", "_no_save": True},
                ],
            },
        ],
        conversation_id=cid,
        _authoritative_history=True,
        _authoritative_epoch="boot01-0",
    )
    assert r2.completion_text == "reply-2"
    assert r2.usage.input_cached == 50000
    assert server.calls[1]["reused"] is True
    assert server.calls[1]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:boot01-0"

    # Backward compatibility: without _authoritative_epoch, v1 header is used
    r3 = await provider.text_chat(
        prompt="cron-check",
        system_prompt="SYS",
        conversation_id=cid,
        _authoritative_history=True,
    )
    assert r3.completion_text == "reply-3"
    assert server.calls[2]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v1:{cid}"

    r4 = await _collect_stream(
        provider,
        contexts=[
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "cron-stream"},
        ],
        conversation_id=cid,
        _authoritative_history=True,
    )
    assert r4.completion_text == "reply-4"
    assert server.calls[3]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v1:{cid}"


@pytest.mark.asyncio
async def test_runner_end_to_end_v2_cache_hit_and_scheduled_v1_fallback(
    sources, event_factory
):
    class _V2PrefixAgyBridgeServer(_FakeAgyBridgeServer):
        def _handle(self, kwargs):
            headers = kwargs.get("extra_headers") or {}
            scope = headers.get("x-magpie-session", "")
            if scope.startswith("astrbot-authoritative-v2:"):
                messages = kwargs["messages"]
                non_sys = [m for m in messages if m.get("role") != "system"]
                # Simulate Magpie v2 matching Turn 1's durable user prefix and public reply
                if len(non_sys) >= 2 and isinstance(non_sys[0].get("content"), list):
                    from tests.test_agy_cli_session_cache import (
                        _agy_bridge_trailing_and_key,
                        _agy_history_key,
                    )

                    sys_norm, _, _ = _agy_bridge_trailing_and_key(messages)
                    new_first_key = _agy_history_key(non_sys[:1])
                    new_conv_key = f"{scope}|{sys_norm}|{new_first_key}"
                    n_dur = len(non_sys[0]["content"])
                    for old_key, existing in list(self.sessions.items()):
                        if not old_key.startswith(f"{scope}|{sys_norm}|"):
                            continue
                        exp = existing["expected"]
                        if (
                            len(exp) >= 2
                            and isinstance(exp[0].get("content"), list)
                            and exp[0]["content"][:n_dur] == non_sys[0]["content"]
                        ):
                            exp[0] = copy.deepcopy(non_sys[0])
                            if isinstance(exp[1].get("content"), str) and exp[1]["content"].startswith("{"):
                                try:
                                    parsed = json.loads(exp[1]["content"])
                                    if parsed.get("reply") == non_sys[1].get("content"):
                                        exp[1] = copy.deepcopy(non_sys[1])
                                except ValueError:
                                    pass
                            self.sessions[new_conv_key] = self.sessions.pop(old_key)
                            break
            return super()._handle(kwargs)

    companion, hooks, _ = _companion_stack(sources)
    context = companion.context
    nonce = companion.history._boot_nonce
    server = _V2PrefixAgyBridgeServer(
        [
            {"content": '{"choice":"continue","delivery":"text","reply":"你好呀"}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"记得的"}'},
            {"content": '{"choice":"continue","delivery":"text","reply":"重新开始啦"}'},
            {"content": "scheduled-ok"},
        ]
    )
    provider = _make_provider(server)
    cid = "conv-e2e-v2"
    db_history: list[dict] = []
    try:
        # Turn 1: durable prompt + durable extra + temp extra
        e1 = await _record_event(sources, event_factory, identity="701", body="早安")
        req1 = ProviderRequest(
            prompt="早安",
            system_prompt="SYS",
            contexts=copy.deepcopy(db_history),
            extra_user_content_parts=[
                TextPart(text="<system_reminder>User ID: 200</system_reminder>"),
                TextPart(text="temp-tail-1").mark_as_temp(),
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
        assert server.calls[0]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:{nonce}-0"
        wire_user_1 = server.calls[0]["messages"][-1]["content"]
        assert [b["text"] for b in wire_user_1[:2]] == [
            "早安",
            "<system_reminder>User ID: 200</system_reminder>",
        ]
        assert wire_user_1[2]["text"] == "temp-tail-1"
        assert "[Current companion evidence]" in wire_user_1[3]["text"]

        # Persist Turn 1 durable history (stripping _no_save parts & keeping cleaned reply)
        turn_1_msgs = [runner1.run_context.messages[1], Message(role="assistant", content="你好呀")]
        companion.history.bind_tail(e1, turn_1_msgs, prefix_length=1)
        db_history.extend(dump_messages_with_checkpoints(turn_1_msgs))

        # Turn 2: KV cache MUST hit because durable parts precede all _no_save parts and epoch stays 0!
        e2 = await _record_event(sources, event_factory, identity="702", body="刚才我说啥")
        req2 = ProviderRequest(
            prompt="刚才我说啥",
            system_prompt="SYS",
            contexts=copy.deepcopy(db_history),
            extra_user_content_parts=[TextPart(text="temp-tail-2").mark_as_temp()],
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
        assert server.calls[1]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:{nonce}-0"
        assert server.calls[1]["reused"] is True

        db_history.extend(dump_messages_with_checkpoints([runner2.run_context.messages[-2]]))
        db_history.append({"role": "assistant", "content": "记得的"})

        # Recall Turn 1 source "701" -> Turn 3 bumps epoch 0 -> 1 and starts fresh session without Turn 1
        await sources[0].record(SourceObservation(sources[0]._scope(e1), "701", "revoke"))
        e3 = await _record_event(sources, event_factory, identity="703", body="继续聊")
        req3 = ProviderRequest(
            prompt="继续聊",
            system_prompt="SYS",
            contexts=copy.deepcopy(db_history),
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
        assert server.calls[2]["headers"]["x-magpie-session"] == f"astrbot-authoritative-v2:{cid}:{nonce}-1"
        assert server.calls[2]["reused"] is False
        assert "早安" not in json.dumps(server.calls[2]["messages"], ensure_ascii=False)
        assert "你好呀" not in json.dumps(server.calls[2]["messages"], ensure_ascii=False)

        # Scheduled CronMessageEvent without source_guarded uses strict v1 header
        cron_event = CronMessageEvent(
            context=SimpleNamespace(),
            session=MessageSession(
                platform_name="cron",
                message_type=MessageType.FRIEND_MESSAGE,
                session_id="cron-1",
            ),
            message="cron tick",
        )
        req_cron = ProviderRequest(
            prompt="cron tick",
            system_prompt="SYS",
            conversation=SimpleNamespace(cid="cron-cid", token_usage=0),
        )
        runner_cron = ToolLoopAgentRunner()
        await runner_cron.reset(
            provider=provider,
            request=req_cron,
            run_context=ContextWrapper(context=SimpleNamespace(event=cron_event)),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=True,
        )
        _ = [frame async for frame in runner_cron.step()]
        cron_header = server.calls[3]["headers"]["x-magpie-session"]
        assert cron_header.startswith("astrbot-authoritative-v1:cron-cid:")
        assert len(cron_header.rsplit(":", 1)[1]) == 12
    finally:
        await hooks.close()
