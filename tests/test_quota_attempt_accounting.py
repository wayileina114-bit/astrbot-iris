from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from mcp.types import CallToolResult, ImageContent, TextContent

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import SourceReference
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_result import HostToolResult
from astrbot.core.provider.entities import LLMResponse, ProviderRequest, TokenUsage
from astrbot.core.provider.provider import Provider
from astrbot.core.utils.turn_timing import TurnTiming, attach_turn_timing
from astrbot.dashboard.services.stat_service import StatService


class _ScriptedProvider(Provider):
    def __init__(self, provider_id: str, responses):
        super().__init__({"id": provider_id}, {})
        self.provider_id = provider_id
        self.responses = list(responses)
        self.calls = 0

    def get_current_key(self) -> str:
        return "test-key"

    def set_key(self, key: str):
        pass

    async def get_models(self) -> list[str]:
        return ["test-model"]

    async def text_chat(self, **kwargs) -> LLMResponse:
        idx = self.calls
        self.calls += 1
        item = self.responses[idx]
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return await item(**kwargs)
        return item

    async def text_chat_stream(self, **kwargs):
        idx = self.calls
        self.calls += 1
        item = self.responses[idx]
        if callable(item):
            async for chunk in item(**kwargs):
                yield chunk
            return
        if isinstance(item, BaseException):
            raise item
        yield item


class _ScriptedToolExecutor:
    def __init__(self, results_by_call_id: dict[str, CallToolResult]):
        self._results_by_call_id = results_by_call_id
        self._index = 0
        self._ordered = list(results_by_call_id.values())

    def execute(self, tool, run_context, **tool_args):
        result = self._ordered[self._index]
        self._index += 1

        async def _gen():
            yield result

        return _gen()


class _NoOpHooks(BaseAgentRunHooks[object]):
    pass


def _make_event():
    event = MagicMock()
    extras: dict[str, object] = {}

    def _get_extra(key=None, default=None):
        if key is None:
            return dict(extras)
        return extras.get(key, default)

    event.is_stopped.return_value = False
    event.get_extra.side_effect = _get_extra
    event.set_extra.side_effect = lambda key, value: extras.__setitem__(key, value)
    event.get_platform_name.return_value = "webchat"
    event.trace = MagicMock()
    return event


def _make_request(tool_names: tuple[str, ...] = ("anysearch_search",)) -> ProviderRequest:
    tool_set = ToolSet()
    for name in tool_names:
        tool_set.add_tool(
            FunctionTool(
                name=name,
                description=f"Test tool {name}",
                parameters={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            )
        )
    return ProviderRequest(
        prompt="Find the answer",
        system_prompt="You are a test assistant.",
        func_tool=tool_set,
    )


def _tool_call_response(tool_name: str, call_id: str, query: str) -> LLMResponse:
    return LLMResponse(
        role="assistant",
        tools_call_name=[tool_name],
        tools_call_args=[{"query": query}],
        tools_call_ids=[call_id],
        usage=TokenUsage(input_other=10, output=5),
    )


@pytest.mark.asyncio
async def test_turn_with_two_tool_continuations_counts_exact_upstream_attempts():
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()
    runner = ToolLoopAgentRunner()
    event = _make_event()
    trace = TurnTiming(turn_id="turn_3_calls")
    attach_turn_timing(event, trace)

    provider = _ScriptedProvider(
        "primary-model",
        [
            _tool_call_response("anysearch_search", "c1", "q1"),
            _tool_call_response("anysearch_search", "c2", "q2"),
            LLMResponse(
                role="assistant",
                completion_text="done",
                usage=TokenUsage(input_other=10, output=5),
            ),
        ],
    )
    executor = _ScriptedToolExecutor(
        {
            "c1": CallToolResult(content=[TextContent(type="text", text="ok 1")]),
            "c2": CallToolResult(content=[TextContent(type="text", text="ok 2")]),
        }
    )

    await runner.reset(
        provider=provider,
        request=_make_request(),
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=executor,
        agent_hooks=_NoOpHooks(),
    )
    runner.main_turn_timing = (trace.turn_id, {})

    async for _ in runner.step_until_done(5):
        pass

    assert provider.calls == 3
    assert runner.request_attempt_summary == {
        "upstream_attempts": 3,
        "initial_attempts": 1,
        "tool_continuation_attempts": 2,
        "fallback_switches": 0,
        "cooldown_skips": 0,
        "cancelled_after_submit": 0,
    }
    assert trace.counters["model_upstream_attempts"] == 3
    assert trace.counters["model_initial_attempts"] == 1
    assert trace.counters["model_tool_continuation_attempts"] == 2
    assert trace.counters.get("model_cooldown_skips", 0) == 0
    assert trace.counters.get("model_cancelled_after_submit", 0) == 0


@pytest.mark.asyncio
async def test_cooldown_skip_increments_cooldown_skips_without_upstream_attempt():
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()
    try:
        runner = ToolLoopAgentRunner()
        event = _make_event()
        trace = TurnTiming(turn_id="turn_cooldown")
        attach_turn_timing(event, trace)

        primary = _ScriptedProvider(
            "cooling-primary",
            [LLMResponse(role="assistant", completion_text="should not be called")],
        )
        fallback = _ScriptedProvider(
            "ready-fallback",
            [LLMResponse(role="assistant", completion_text="served by fallback")],
        )
        ToolLoopAgentRunner._mark_provider_rate_limited(
            "cooling-primary",
            RuntimeError("429 Too Many Requests; retry after 60s"),
        )

        await runner.reset(
            provider=primary,
            request=_make_request(),
            run_context=ContextWrapper(context=SimpleNamespace(event=event)),
            tool_executor=_ScriptedToolExecutor({}),
            agent_hooks=_NoOpHooks(),
            fallback_providers=[fallback],
        )
        runner.main_turn_timing = (trace.turn_id, {})

        async for _ in runner.step_until_done(3):
            pass

        assert primary.calls == 0
        assert fallback.calls == 1
        summary = runner.request_attempt_summary
        assert summary["upstream_attempts"] == 1
        assert summary["initial_attempts"] == 1
        assert summary["tool_continuation_attempts"] == 0
        assert summary["cooldown_skips"] == 1
        assert summary["fallback_switches"] == 0
        assert trace.counters["model_cooldown_skips"] == 1
        assert trace.counters["model_upstream_attempts"] == 1
    finally:
        ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()


@pytest.mark.asyncio
async def test_cancel_after_submit_increments_cancelled_after_submit():
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()
    runner = ToolLoopAgentRunner()
    event = _make_event()
    trace = TurnTiming(turn_id="turn_cancel")
    attach_turn_timing(event, trace)

    submitted = asyncio.Event()

    async def _hang_forever(**kwargs) -> LLMResponse:
        submitted.set()
        await asyncio.sleep(60)
        return LLMResponse(role="assistant", completion_text="never")

    provider = _ScriptedProvider("slow-provider", [_hang_forever])
    await runner.reset(
        provider=provider,
        request=_make_request(),
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=_ScriptedToolExecutor({}),
        agent_hooks=_NoOpHooks(),
    )
    runner.main_turn_timing = (trace.turn_id, {})

    async def _run_step():
        async for _ in runner.step():
            pass

    task = asyncio.create_task(_run_step())
    await asyncio.wait_for(submitted.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert provider.calls == 1
    summary = runner.request_attempt_summary
    assert summary["upstream_attempts"] == 1
    assert summary["initial_attempts"] == 1
    assert summary["cancelled_after_submit"] == 1
    assert trace.counters["model_upstream_attempts"] == 1
    assert trace.counters["model_cancelled_after_submit"] == 1


@pytest.mark.asyncio
async def test_normal_stream_completion_does_not_mark_cancelled_after_submit():
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()
    runner = ToolLoopAgentRunner()
    event = _make_event()
    trace = TurnTiming(turn_id="turn_stream_ok")
    attach_turn_timing(event, trace)

    async def _stream_ok(**kwargs):
        yield LLMResponse(role="assistant", completion_text="hel", is_chunk=True)
        yield LLMResponse(role="assistant", completion_text="hello", is_chunk=False)

    provider = _ScriptedProvider("stream-provider", [_stream_ok])
    await runner.reset(
        provider=provider,
        request=_make_request(),
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=_ScriptedToolExecutor({}),
        agent_hooks=_NoOpHooks(),
        streaming=True,
    )
    runner.main_turn_timing = (trace.turn_id, {})

    async for _ in runner.step_until_done(2):
        pass

    assert provider.calls == 1
    assert runner.request_attempt_summary["upstream_attempts"] == 1
    assert runner.request_attempt_summary["cancelled_after_submit"] == 0
    assert trace.counters.get("model_cancelled_after_submit", 0) == 0


@pytest.mark.asyncio
async def test_stream_cancel_before_final_marks_cancelled_after_submit():
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()
    runner = ToolLoopAgentRunner()
    event = _make_event()
    trace = TurnTiming(turn_id="turn_stream_cancel")
    attach_turn_timing(event, trace)

    first_chunk_sent = asyncio.Event()

    async def _slow_stream(**kwargs):
        first_chunk_sent.set()
        yield LLMResponse(role="assistant", completion_text="partial", is_chunk=True)
        await asyncio.sleep(60)

    provider = _ScriptedProvider("stream-slow", [_slow_stream])
    await runner.reset(
        provider=provider,
        request=_make_request(),
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=_ScriptedToolExecutor({}),
        agent_hooks=_NoOpHooks(),
        streaming=True,
    )
    runner.main_turn_timing = (trace.turn_id, {})

    async def _run_step():
        async for _ in runner.step():
            pass

    task = asyncio.create_task(_run_step())
    await asyncio.wait_for(first_chunk_sent.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert provider.calls == 1
    assert runner.request_attempt_summary["upstream_attempts"] == 1
    assert runner.request_attempt_summary["cancelled_after_submit"] == 1
    assert trace.counters["model_cancelled_after_submit"] == 1


@pytest.mark.asyncio
async def test_fallback_switch_counts_failed_primary_and_retry():
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()
    runner = ToolLoopAgentRunner()
    event = _make_event()
    trace = TurnTiming(turn_id="turn_fallback_switch")
    attach_turn_timing(event, trace)

    primary = _ScriptedProvider("p1", [RuntimeError("502 Bad Gateway")])
    fallback = _ScriptedProvider(
        "p2",
        [LLMResponse(role="assistant", completion_text="recovered")],
    )
    await runner.reset(
        provider=primary,
        request=_make_request(),
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=_ScriptedToolExecutor({}),
        agent_hooks=_NoOpHooks(),
        fallback_providers=[fallback],
    )
    runner.main_turn_timing = (trace.turn_id, {})

    async for _ in runner.step_until_done(2):
        pass

    assert primary.calls == 1
    assert fallback.calls == 1
    assert runner.request_attempt_summary == {
        "upstream_attempts": 2,
        "initial_attempts": 2,
        "tool_continuation_attempts": 0,
        "fallback_switches": 1,
        "cooldown_skips": 0,
        "cancelled_after_submit": 0,
    }


def test_quota_cycle_bounds_and_summary_respect_16_00_reset():
    cst = timezone(timedelta(hours=8))

    before_reset = datetime(2026, 12, 28, 15, 59, 59, tzinfo=cst)
    start_b, end_b = StatService.get_quota_cycle_bounds(
        before_reset, reset_hour=16, tz=cst
    )
    assert start_b == datetime(2026, 12, 27, 16, 0, 0, tzinfo=cst)
    assert end_b == datetime(2026, 12, 28, 16, 0, 0, tzinfo=cst)

    at_reset = datetime(2026, 12, 28, 16, 0, 0, tzinfo=cst)
    start_a, end_a = StatService.get_quota_cycle_bounds(
        at_reset, reset_hour=16, tz=cst
    )
    assert start_a == datetime(2026, 12, 28, 16, 0, 0, tzinfo=cst)
    assert end_a == datetime(2026, 12, 29, 16, 0, 0, tzinfo=cst)

    with pytest.raises(ValueError):
        StatService.get_quota_cycle_bounds(at_reset, reset_hour=24, tz=cst)

    records = [
        # Excluded: 1 second before cycle start (2026-12-28 07:59:59 UTC == 15:59:59+08:00)
        {
            "created_at": datetime(2026, 12, 28, 7, 59, 59),  # naive UTC
            "provider_id": "gemini",
            "status": "completed",
            "token_input_other": 100,
            "token_input_cached": 0,
            "token_output": 20,
        },
        # Included: exact cycle start (16:00:00+08:00)
        SimpleNamespace(
            created_at=datetime(2026, 12, 28, 8, 0, 0, tzinfo=timezone.utc),
            provider_id="gemini",
            status="completed",
            token_input_other=50,
            token_input_cached=10,
            token_output=40,
        ),
        # Included: inside cycle with error status
        {
            "created_at": datetime(2026, 12, 28, 18, 30, 0, tzinfo=cst),
            "provider_id": "backup",
            "status": "error",
            "token_input_other": 30,
            "token_input_cached": 0,
            "token_output": 5,
        },
        # Excluded: exact cycle end (next day 16:00:00+08:00)
        {
            "created_at": datetime(2026, 12, 29, 16, 0, 0, tzinfo=cst),
            "provider_id": "gemini",
            "status": "completed",
            "token_input_other": 999,
            "token_input_cached": 0,
            "token_output": 1,
        },
    ]

    summary = StatService.summarize_quota_cycle(
        records,
        now=datetime(2026, 12, 28, 20, 0, 0, tzinfo=cst),
        reset_hour=16,
        tz=cst,
    )
    assert summary["call_count_basis"] == "agent_runs"
    assert summary["agent_runs"] == 2
    assert summary["completed_runs"] == 1
    assert summary["total_tokens"] == 135
    # Raw provider_stats rows omit upstream_attempts, so never pretend runs == attempts.
    assert summary["upstream_attempts"] is None
    assert summary["upstream_attempts_known_runs"] == 0
    assert summary["by_provider"]["gemini"]["agent_runs"] == 1
    assert summary["by_provider"]["gemini"]["upstream_attempts"] is None
    assert summary["by_provider"]["backup"]["agent_runs"] == 1

    enriched = [
        {**vars(records[1]), "upstream_attempts": 3},
        {**records[2], "upstream_attempts": 2},
    ]
    enriched_summary = StatService.summarize_quota_cycle(
        enriched,
        now=datetime(2026, 12, 28, 20, 0, 0, tzinfo=cst),
        reset_hour=16,
        tz=cst,
    )
    assert enriched_summary["upstream_attempts"] == 5
    assert enriched_summary["upstream_attempts_known_runs"] == 2
    assert enriched_summary["by_provider"]["gemini"]["upstream_attempts"] == 3


@pytest.mark.asyncio
async def test_provider_token_stats_preserves_legacy_keys_and_marks_basis():
    now_utc = datetime.now(timezone.utc)
    row = SimpleNamespace(
        created_at=now_utc,
        status="completed",
        umo="webchat:FriendMessage:u1",
        provider_id="gemini",
        provider_model="gemini-test",
        token_input_other=12,
        token_input_cached=3,
        token_output=5,
        start_time=10.0,
        end_time=11.0,
        time_to_first_token=0.2,
    )

    class _FakeResult:
        def all(self):
            return [row]

    class _FakeSession:
        async def execute(self, stmt):
            return _FakeResult()

    class _FakeDB:
        @asynccontextmanager
        async def get_db(self):
            yield _FakeSession()

        async def get_umo_aliases(self, umos):
            return {}

    service = StatService(_FakeDB(), MagicMock(), {"platform": []})
    payload = await service.get_provider_token_stats(1)
    assert payload["range_total_calls"] == 1
    assert payload["today_total_calls"] == 1
    assert payload["range_total_agent_runs"] == 1
    assert payload["today_total_agent_runs"] == 1
    assert payload["call_count_basis"] == "agent_runs"


@pytest.mark.asyncio
async def test_search_url_tracker_integration_appends_hint_and_preserves_source_refs(
    tmp_path, monkeypatch
):
    from astrbot.core.agent.runners import tool_loop_agent_runner as runner_mod

    monkeypatch.setattr(
        runner_mod.tool_image_cache,
        "save_image",
        lambda **kwargs: SimpleNamespace(
            file_path=str(tmp_path / "mock.png"),
            mime_type=kwargs.get("mime_type", "image/png"),
        ),
    )
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()
    runner = ToolLoopAgentRunner()
    event = _make_event()

    ref_1 = SourceReference(
        scope="external",
        persona_id="default",
        namespace="web",
        source_id="src-1",
        revision="r1",
    )
    ref_2 = SourceReference(
        scope="external",
        persona_id="default",
        namespace="web",
        source_id="src-2",
        revision="r1",
    )
    batch_1 = (
        "Results:\n"
        "https://example.com/a\n"
        "https://example.com/b\n"
        "https://example.com/c\n"
    )
    batch_2 = (
        "Results:\n"
        "https://example.com/d\n"
        "https://example.com/e\n"
        "https://example.com/f\n"
    )
    batch_3_dup = (
        "Results:\n"
        "https://example.com/a?utm_source=test\n"
        "https://example.com/b/\n"
        "https://example.com/c#section\n"
        "https://example.com/g\n"
    )
    mixed_text = (
        "Mixed:\n"
        "https://example.com/a\n"
        "https://example.com/b\n"
        "https://example.com/c\n"
    )

    provider = _ScriptedProvider(
        "search-provider",
        [
            _tool_call_response("anysearch_search", "s1", "q1"),
            _tool_call_response("anysearch_search", "s2", "q2"),
            _tool_call_response("anysearch_search", "s3", "q3"),
            _tool_call_response("anysearch_search", "s4", "q4"),
            LLMResponse(role="assistant", completion_text="summary"),
        ],
    )
    executor = _ScriptedToolExecutor(
        {
            "s1": HostToolResult(
                content=[TextContent(type="text", text=batch_1)],
                content_sources={0: (ref_1,)},
            ),
            "s2": CallToolResult(content=[TextContent(type="text", text=batch_2)]),
            "s3": HostToolResult(
                content=[TextContent(type="text", text=batch_3_dup)],
                content_sources={0: (ref_1, ref_2)},
            ),
            "s4": HostToolResult(
                content=[
                    ImageContent(type="image", data="dGVzdA==", mimeType="image/png"),
                    TextContent(type="text", text=mixed_text),
                ],
                content_sources={1: (ref_2,)},
            ),
        }
    )

    await runner.reset(
        provider=provider,
        request=_make_request(("anysearch_search",)),
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=executor,
        agent_hooks=_NoOpHooks(),
    )

    async for _ in runner.step_until_done(6):
        pass

    tool_messages = [m for m in runner.run_context.messages if m.role == "tool"]
    assert len(tool_messages) == 4

    # Calls 1 and 2 have no duplicate hints.
    assert "[Search progress note]" not in tool_messages[0].content[0].text
    assert tool_messages[0].content[0].text == batch_1
    assert tool_messages[0].content[0].source_refs == (ref_1,)
    assert "[Search progress note]" not in tool_messages[1].content

    # Call 3 has 3/4 duplicate URLs (1 new): hint appended, original text & source_refs intact.
    msg3_part = tool_messages[2].content[0]
    assert msg3_part.text.startswith(batch_3_dup)
    assert "[Search progress note]" in msg3_part.text
    assert "(3/4)" in msg3_part.text
    assert msg3_part.source_refs == (ref_1, ref_2)

    # Call 4 contains ImageContent (non-plain-text), so tracker was not invoked for it.
    msg4_part = tool_messages[3].content[0]
    assert "[Search progress note]" not in msg4_part.text
    assert mixed_text in msg4_part.text
    assert msg4_part.source_refs == (ref_2,)
    assert runner._search_url_tracker.stats["search_calls"] == 3
    assert runner._search_url_tracker.stats["hints_emitted"] == 1

    # Reset gives a fresh isolated tracker and clears attempt counters.
    prev_tracker = runner._search_url_tracker
    await runner.reset(
        provider=provider,
        request=_make_request(("anysearch_search",)),
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=executor,
        agent_hooks=_NoOpHooks(),
    )
    assert runner._search_url_tracker is not prev_tracker
    assert runner._search_url_tracker.stats["search_calls"] == 0
    assert runner.request_attempt_summary["upstream_attempts"] == 0
