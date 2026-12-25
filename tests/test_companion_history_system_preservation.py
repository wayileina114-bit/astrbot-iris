import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import Message
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.companion.history import HistorySources
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.provider.provider import Provider


@pytest.mark.parametrize("system_count", [1, 3])
def test_recent_history_preserves_leading_system_messages(system_count):
    leading_system = [
        Message(role="system", content=f"Instruction {i}") for i in range(system_count)
    ]
    conversation = [
        Message(role="user" if i % 2 == 0 else "assistant", content=f"Message {i}")
        for i in range(50)
    ]

    assert HistorySources._recent_history_view(leading_system + conversation) == [
        *leading_system,
        *conversation[-40:],
    ]


def test_recent_history_trims_orphan_tools_after_preserved_system():
    system = Message(role="system", content="Instruction")
    older = [Message(role="user", content=f"Older message {i}") for i in range(10)]
    orphan_tools = [
        Message(role="tool", content=f"Tool result {i}", tool_call_id=f"call-{i}")
        for i in range(2)
    ]
    recent = [Message(role="user", content=f"Recent message {i}") for i in range(38)]

    assert HistorySources._recent_history_view(
        [system, *older, *orphan_tools, *recent]
    ) == [system, *recent]


@pytest.mark.parametrize("with_system", [False, True])
@pytest.mark.parametrize("message_count", [3, 40])
def test_recent_history_preserves_short_history_behavior(with_system, message_count):
    leading_system = [Message(role="system", content="Instruction")] if with_system else []
    tool = Message(role="tool", content="Tool result", tool_call_id="call-1")
    recent = [
        Message(role="user", content=f"Message {i}")
        for i in range(message_count - len(leading_system) - 1)
    ]
    messages = [*leading_system, tool, *recent]

    assert HistorySources._recent_history_view(messages) == (
        messages if with_system else recent
    )


@pytest.mark.asyncio
async def test_stream_interruption_logs_exception(caplog, monkeypatch):
    async def interrupted_stream(**_kwargs):
        yield LLMResponse(role="assistant", completion_text="Partial", is_chunk=True)
        raise ConnectionError("stream connection dropped")

    provider = MagicMock(spec=Provider, provider_config={})
    provider.get_model.return_value = "test-model"
    provider.text_chat_stream = interrupted_stream
    event = SimpleNamespace(
        set_extra=MagicMock(),
        get_extra=MagicMock(return_value=None),
        trace=None,
    )
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=ProviderRequest(prompt="Hello"),
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=MagicMock(),
        agent_hooks=BaseAgentRunHooks(),
        streaming=True,
    )

    monkeypatch.setattr(logging.getLogger("astrbot"), "propagate", True)
    with caplog.at_level(logging.WARNING, logger="astrbot"):
        responses = [response async for response in runner.step()]

    assert responses[0].type == "streaming_delta"
    assert responses[-1].type == "err"
    assert responses[-1].data["failure_reason"] == "stream_interrupted"
    assert any(
        record.levelno == logging.WARNING
        and record.getMessage()
        == "LLM streaming interrupted (ConnectionError): stream connection dropped"
        and record.exc_info is not None
        for record in caplog.records
    )
