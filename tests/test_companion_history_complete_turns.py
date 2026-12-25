import asyncio
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from astrbot.core import companion_hooks
from astrbot.core.agent.message import Message, TextPart, ToolCall
from astrbot.core.astr_main_agent import _wire_nextgen_turn_seams
from astrbot.core.companion.evidence import (
    IntentionGrant,
    PreparedCompanionInput,
    PreparedSource,
)
from astrbot.core.companion.history import HistorySources
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.provider.entities import ProviderRequest


def _chat_turns(count):
    return [
        message
        for index in range(count)
        for message in (
            Message(role="user", content=f"Question {index}"),
            Message(role="assistant", content=f"Answer {index}"),
        )
    ]


def _tool_turn(*call_ids):
    return [
        Message(role="user", content="Check the forecast"),
        Message(role="assistant", content="I'll check"),
        Message(
            role="assistant",
            tool_calls=[
                ToolCall(
                    id=call_id,
                    function=ToolCall.FunctionBody(name="forecast", arguments="{}"),
                )
                for call_id in call_ids
            ],
        ),
        *[
            Message(role="tool", content=f"Forecast {call_id}", tool_call_id=call_id)
            for call_id in call_ids
        ],
        Message(role="assistant", content="Here is the forecast"),
    ]


def test_cap_on_assistant_starts_at_next_user_turn():
    messages = [*_chat_turns(21), Message(role="user", content="Latest question")]
    assert messages[-40].role == "assistant"
    assert HistorySources._recent_history_view(messages) == messages[-39:]
    assert messages[-39].role == "user"


@pytest.mark.parametrize(
    ("call_ids", "boundary_role", "boundary_call_id"),
    [
        pytest.param(("first",), "tool", "first", id="single-tool-result"),
        pytest.param(("first", "second"), "tool", "second", id="second-tool-result"),
        pytest.param(
            ("first", "second"), "assistant", None, id="multi-tool-call-message"
        ),
    ],
)
def test_cap_inside_tool_exchange_drops_entire_turn(
    call_ids, boundary_role, boundary_call_id
):
    newer = _chat_turns(19 if boundary_role == "tool" else 18)
    messages = [*_tool_turn(*call_ids), *newer]
    assert messages[-40].role == boundary_role
    assert messages[-40].tool_call_id == boundary_call_id
    if boundary_role == "assistant":
        assert [call.id for call in messages[-40].tool_calls] == list(call_ids)

    assert HistorySources._recent_history_view(messages) == newer


@pytest.mark.parametrize("call_ids", [("first",), ("first", "second")])
def test_complete_matched_tool_turn_survives_cap(call_ids):
    complete = [*_tool_turn(*call_ids), *_chat_turns(17)]
    messages = [*_chat_turns(1), *complete]
    assert len(messages) > 40
    assert HistorySources._recent_history_view(messages) == complete


def test_leading_system_and_developer_messages_are_preserved_once():
    system = Message(role="system", content=[TextPart(text="  Base rules\n")])
    # Message's validator lacks the provider-facing developer role.
    developer = Message.model_construct(role="developer", content="  Developer rules\n")
    dialogue = _chat_turns(22)

    view = HistorySources._recent_history_view([system, developer, *dialogue])

    assert view == [system, developer, *dialogue[-40:]]
    assert view[0] is system
    assert view[1] is developer
    assert system.content == [TextPart(text="  Base rules\n")]
    assert developer.content == "  Developer rules\n"


def test_oversized_sole_turn_leaves_only_leading_instructions():
    system = Message(role="system", content="Base rules")
    calls = tuple(f"call-{index}" for index in range(37))
    turn = _tool_turn(*calls)
    assert len(turn) == 41

    assert HistorySources._recent_history_view(turn) == []
    assert HistorySources._recent_history_view([system, *turn]) == [system]


@pytest.mark.asyncio
async def test_public_soul_digest_changes_only_dynamic_tail():
    digests = ("Mood: calm. Activity: reading.", "Mood: curious. Activity: drawing.")
    soul = SimpleNamespace(
        get_frozen_digest=AsyncMock(
            side_effect=[{"digest_text": digest} for digest in digests]
        ),
        mood=SimpleNamespace(on_owner_message=AsyncMock(return_value={})),
        radar=SimpleNamespace(ingest_group_moment=AsyncMock()),
        store=SimpleNamespace(
            list_active_obsessions=AsyncMock(return_value=[]),
        ),
    )
    telemetry = Mock()
    context = SimpleNamespace(
        companion_soul=soul,
        companion_configuration={"identity": {"owner_ids": ["owner"]}},
        companion_telemetry=telemetry,
    )
    event = SimpleNamespace(
        is_private_chat=lambda: False,
        get_group_id=lambda: "group",
        message_obj=SimpleNamespace(group_id="group"),
        get_sender_id=lambda: "member",
        get_extra=lambda _key: None,
        message_str="Hello",
    )
    requests = [
        ProviderRequest(prompt="Hello", system_prompt="Base rules", session_id="room")
        for _ in digests
    ]
    first, second = requests

    await _wire_nextgen_turn_seams(event, first, context)
    second._nextgen_prefix_hash = first._nextgen_prefix_hash
    await _wire_nextgen_turn_seams(event, second, context)

    assert first.system_prompt == second.system_prompt == "Base rules"
    assert first._nextgen_prefix_hash
    assert second._nextgen_prefix_hash == first._nextgen_prefix_hash
    assert second._nextgen_prefix_cache_hit is True
    assert soul.get_frozen_digest.await_count == 2
    assert all(
        call.kwargs["viewer_scope"] == "public_group"
        for call in soul.get_frozen_digest.await_args_list
    )
    soul.mood.on_owner_message.assert_not_awaited()
    assert [
        call.args[0]["prefix_hash"] for call in telemetry.record_turn.call_args_list
    ] == [first._nextgen_prefix_hash, first._nextgen_prefix_hash]
    for request, digest in zip(requests, digests, strict=True):
        assert [part.text for part in request.extra_user_content_parts] == [
            f"<Soul Digest>\n{digest}\n</Soul Digest>"
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("branch", "outcome", "count"),
    [("auto", "hit", 2), ("granted", "empty", 0), ("granted", "error", 0)],
)
async def test_recall_telemetry_contains_metrics_without_user_text(
    branch, outcome, count, caplog, monkeypatch
):
    raw_message = "Private user text that recall logs must never repeat"
    grant = (
        IntentionGrant(
            "room",
            "follow-up",
            1,
            "run",
            (("current", "revision"),),
            123.0,
            "Check the dinner arrangement",
        )
        if branch == "granted"
        else None
    )
    extras = {"companion_technical_wake": grant}
    event = SimpleNamespace(
        get_extra=extras.get,
        get_group_id=lambda: None,
        get_platform_name=lambda: "aiocqhttp",
        get_message_str=lambda: "" if grant else raw_message,
        get_self_id=lambda: "bot",
        unified_msg_origin="room",
    )
    prepared = PreparedCompanionInput(
        domain="room",
        current_id="current",
        execution=grant,
        sources=(
            PreparedSource(
                message_id="current",
                revision="revision",
                sender_id="owner",
                mentions=(),
                text=raw_message,
            ),
        ),
    )
    recall = AsyncMock(return_value=[{"memory_id": index} for index in range(count)])
    if outcome == "error":
        recall.side_effect = RuntimeError(raw_message)
    companion = SimpleNamespace(
        prepare=AsyncMock(return_value=prepared),
        prepare_wake=AsyncMock(return_value=prepared),
        recall=recall,
        affect=AsyncMock(return_value={}),
        read_recent_diaries=AsyncMock(return_value=[]),
        interruptions=AsyncMock(return_value=[]),
        core=SimpleNamespace(blocks=AsyncMock(return_value=[])),
        dossier=SimpleNamespace(injected_view=AsyncMock(return_value=None)),
        read_reflections=AsyncMock(return_value=[]),
        database=None,
    )
    hooks = CompanionHooks(
        SimpleNamespace(
            companion=companion,
            get_config=lambda _: {},
            sources=SimpleNamespace(database=MagicMock()),
        )
    )
    recalled = asyncio.Event()

    async def load_life_inputs(*_args, **_kwargs):
        # Stop downstream request preparation after recall has logged its outcome.
        recalled.set()

    monkeypatch.setattr(companion_hooks, "load_chat_life_inputs", load_life_inputs)
    monkeypatch.setattr(companion_hooks.logger, "handlers", [caplog.handler])
    monkeypatch.setattr(companion_hooks.logger, "propagate", False)
    with caplog.at_level(logging.DEBUG, logger=companion_hooks.logger.name):
        await hooks._prepare(event, ProviderRequest(prompt=raw_message), recalled, ())

    recall.assert_awaited_once()
    assert recall.await_args.args == (event, grant.reason if grant else raw_message)
    if grant:
        assert grant.reason not in caplog.text
    logs = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Companion recall ")
    ]
    assert len(logs) == 1
    assert re.fullmatch(
        rf"Companion recall branch={branch} outcome={outcome} count={count} "
        r"elapsed_ms=\d+\.\d+",
        logs[0],
    )
    assert raw_message not in caplog.text
