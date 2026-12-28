"""Regressions for fallback abort safety, 429 cooldown ordering, and wire reply anchors."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from openai import APIError

from astrbot.core.agent.message import Message, TextPart
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.companion_reply import CompanionReplyFilter
from astrbot.core.pipeline.process_stage import follow_up
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.provider.sources import request_retry
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial


class RateLimitError(Exception):
    def __init__(self, message: str = "rate limited", *, status_code: int = 429, headers=None):
        super().__init__(message)
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code, headers=headers or {})


@pytest.fixture(autouse=True)
def _reset_cooldowns():
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()
    yield
    ToolLoopAgentRunner._clear_all_rate_limit_cooldowns()


class _DummyEvent:
    def __init__(self, **extras):
        self._extras = dict(extras)

    def get_extra(self, key=None, default=None):
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_message_str(self):
        return "hello"

    def get_sender_id(self):
        return "10001"


def _make_event(**extras):
    return _DummyEvent(**extras)


def _make_provider(provider_id: str, model: str, *, handler=None, stream_handler=None):
    provider = MagicMock()
    provider.provider_config = {"id": provider_id, "modalities": []}
    provider.get_model.return_value = model
    provider.meta.return_value = SimpleNamespace(id=provider_id, model=model, type="openai")
    provider._ensure_message_to_dicts = lambda msgs: msgs
    provider.text_chat = AsyncMock(side_effect=handler) if handler else AsyncMock(
        return_value=LLMResponse(role="assistant", completion_text=f"from:{provider_id}")
    )

    async def _default_stream(**kwargs):
        if stream_handler is not None:
            async for item in stream_handler(**kwargs):
                yield item
            return
        resp = await provider.text_chat(**kwargs)
        yield resp

    provider.text_chat_stream = _default_stream
    return provider


async def _make_runner(primary, fallbacks=None, *, event=None, streaming=False, model="primary-model"):
    ev = event or _make_event()
    req = ProviderRequest(prompt="hi", session_id="s1", model=model, contexts=[])
    run_context = SimpleNamespace(
        context=SimpleNamespace(event=ev),
        messages=[],
    )
    tool_executor = SimpleNamespace()
    agent_hooks = SimpleNamespace(
        on_agent_begin=AsyncMock(),
        on_agent_done=AsyncMock(),
        on_tool_start=AsyncMock(),
        on_tool_end=AsyncMock(),
    )
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=primary,
        request=req,
        run_context=run_context,
        tool_executor=tool_executor,
        agent_hooks=agent_hooks,
        streaming=streaming,
        fallback_providers=fallbacks or [],
    )
    return runner, ev


@pytest.mark.asyncio
async def test_fallback_run_is_not_aborted_when_selected_provider_unchanged():
    umo = "default:GroupMessage:fallback-safe"
    fallback_started = asyncio.Event()
    allow_fallback_finish = asyncio.Event()
    calls = []

    async def primary_chat(**kwargs):
        calls.append(("primary", kwargs.get("model")))
        raise RateLimitError("429 quota exhausted")

    async def fallback_chat(**kwargs):
        calls.append(("fallback", kwargs.get("model")))
        fallback_started.set()
        await allow_fallback_finish.wait()
        return LLMResponse(role="assistant", completion_text="fallback reply")

    primary = _make_provider("primary/helium", "ai-studio/gemini-helium", handler=primary_chat)
    fallback = _make_provider("fallback/hydrogen", "ai-studio/gemini-4-hydrogen", handler=fallback_chat)
    runner, event = await _make_runner(primary, [fallback], model="ai-studio/gemini-helium")
    assert runner._selected_chat_provider is primary

    stop_spy = MagicMock(wraps=runner.request_stop)
    runner.request_stop = stop_spy
    follow_up.register_active_runner(umo, runner)
    try:
        context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=primary))

        async def consume():
            return [r async for r in runner._iter_llm_responses_with_fallback()]

        task = asyncio.create_task(consume())
        await asyncio.wait_for(fallback_started.wait(), timeout=2.0)
        assert runner.provider is fallback

        # Incoming message checks stop_changed_model_runs while fallback is mid-flight.
        await follow_up.stop_changed_model_runs(context, umo=umo)
        assert not stop_spy.called
        assert not event.get_extra("agent_stop_requested")
        assert not runner._is_stop_requested()

        allow_fallback_finish.set()
        responses = await asyncio.wait_for(task, timeout=2.0)
        assert len(responses) == 1
        assert responses[0].completion_text == "fallback reply"
        assert calls == [("primary", "ai-studio/gemini-helium"), ("fallback", None)]
    finally:
        follow_up.unregister_active_runner(umo, runner)


@pytest.mark.asyncio
async def test_real_model_change_still_stops_active_fallback_run():
    umo = "default:GroupMessage:real-switch"
    primary = _make_provider("primary/helium", "ai-studio/gemini-helium")
    fallback = _make_provider("fallback/hydrogen", "ai-studio/gemini-4-hydrogen")
    other = _make_provider("other/neon", "ai-studio/gemini-4-neon")
    runner, event = await _make_runner(primary, [fallback], model="ai-studio/gemini-helium")
    runner.provider = fallback  # Simulate fallback already active.

    follow_up.register_active_runner(umo, runner)
    try:
        context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=other))
        await follow_up.stop_changed_model_runs(context, umo=umo)
        assert event.get_extra("agent_stop_requested") is True
        assert runner._is_stop_requested() is True
    finally:
        follow_up.unregister_active_runner(umo, runner)


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_frame", ["none", "content", "usage"])
async def test_stream_429_cools_route_without_replaying_output(
    monkeypatch, caplog, prior_frame
):
    calls = []
    now = time.monotonic()
    monkeypatch.setattr(request_retry, "time", SimpleNamespace(monotonic=lambda: now))

    def respond(request):
        calls.append(json.loads(request.content)["stream"])
        frames = []
        if prior_frame != "none":
            frame = {
                "id": "test",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "primary-model",
                "choices": [],
            }
            if prior_frame == "content":
                frame["choices"] = [
                    {"index": 0, "delta": {"role": "assistant", "content": "part"}}
                ]
            else:
                frame["usage"] = {
                    "prompt_tokens": 3,
                    "completion_tokens": 0,
                    "total_tokens": 3,
                }
            frames.append(frame)
        frames.append({"error": {"code": 429, "message": "upstream diagnostic"}})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content="".join(f"data: {json.dumps(frame)}\n\n" for frame in frames),
        )

    monkeypatch.setattr(
        ProviderOpenAIOfficial,
        "_create_http_client",
        lambda *_: httpx.AsyncClient(
            transport=httpx.MockTransport(respond), trust_env=False
        ),
    )
    primary = ProviderOpenAIOfficial(
        {
            "type": "openai_chat_completion",
            "id": "primary",
            "model": "primary-model",
            "key": ["offline"],
            "api_base": "https://example.invalid/v1",
        },
        {},
    )
    fallback = _make_provider("backup", "backup-model")
    try:
        runner, _ = await _make_runner(primary, [fallback], streaming=True)
        stream = runner._iter_llm_responses_with_fallback()
        if prior_frame != "none":
            if prior_frame == "content":
                assert (await anext(stream)).completion_text == "part"
            with pytest.raises(APIError) as raised:
                await anext(stream)
            if prior_frame == "usage":
                assert raised.value.usage.total == 3
            fallback.text_chat.assert_not_awaited()
        else:
            assert [r.completion_text async for r in stream] == ["from:backup"]
            fallback.text_chat.assert_awaited_once()
        assert request_retry.provider_rate_limit_kind("primary") == "rate_limit"
        assert request_retry.provider_rate_limit_remaining("primary") == 300
        assert request_retry.provider_rate_limit_remaining("backup") == 0
        assert "rate_limit=True cooldown_s=300" in caplog.text
        assert "upstream diagnostic" not in caplog.text
        next_turn, _ = await _make_runner(primary, [fallback], streaming=True)
        replies = [r async for r in next_turn._iter_llm_responses_with_fallback()]
        assert replies[0].completion_text == "from:backup"
        assert calls == [True]
    finally:
        await primary.terminate()


@pytest.mark.asyncio
async def test_stream_429_on_fallback_cools_both_routes():
    primary = _make_provider("primary", "p", handler=RateLimitError())
    error = APIError(
        "Google AI Studio: You exceeded your current quota.",
        request=httpx.Request("POST", "https://example.invalid"),
        body=None,
    )
    fallback = _make_provider("backup", "f", handler=error)
    runner, _ = await _make_runner(primary, [fallback], streaming=True)
    result = [r async for r in runner._iter_llm_responses_with_fallback()]
    assert len(result) == 1 and result[0].role == "err"
    assert "Google AI Studio" not in result[0].completion_text
    for route in (primary, fallback):
        route.text_chat.assert_awaited_once()
        pid = route.provider_config["id"]
        assert request_retry.provider_rate_limit_kind(pid) == "rate_limit"


@pytest.mark.asyncio
async def test_tool_parameter_stream_429_cools_active_provider():
    error = APIError(
        "An error occurred during streaming",
        request=httpx.Request("POST", "https://example.invalid"),
        body={"code": "429"},
    )
    provider = _make_provider("active", "model", handler=error)
    runner, _ = await _make_runner(provider, streaming=True)
    tool = FunctionTool(
        name="lookup", description="test", parameters={}, handler=AsyncMock()
    )
    runner.req.func_tool = runner._tool_schema_param_set = ToolSet(tools=[tool])
    selection = LLMResponse(role="assistant", tools_call_name=["lookup"])
    result = [r async for r in runner._resolve_tool_exec(selection)]
    assert result[-1].role == "err"
    provider.text_chat.assert_awaited_once()
    assert request_retry.provider_rate_limit_kind("active") == "rate_limit"


@pytest.mark.asyncio
async def test_429_cooldown_deprioritizes_primary_omits_model_and_keeps_last_resort(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(
        "astrbot.core.agent.runners.tool_loop_agent_runner.time.monotonic",
        lambda: clock[0],
    )

    state = {"primary_fail": True, "fallback_fail": False}
    calls = []

    async def primary_chat(**kwargs):
        calls.append(("primary", kwargs.get("model")))
        if state["primary_fail"]:
            raise RateLimitError("429", headers={"Retry-After": "120"})
        return LLMResponse(role="assistant", completion_text="primary recovered")

    async def fallback_chat(**kwargs):
        calls.append(("fallback", kwargs.get("model")))
        if state["fallback_fail"]:
            raise RuntimeError("fallback temporary outage")
        return LLMResponse(role="assistant", completion_text="fallback ok")

    primary = _make_provider("primary/helium", "ai-studio/gemini-helium", handler=primary_chat)
    fallback = _make_provider("fallback/hydrogen", "ai-studio/gemini-4-hydrogen", handler=fallback_chat)

    # Turn 1: primary hits 429 -> fallback handles it and primary enters 120s cooldown.
    runner1, _ = await _make_runner(primary, [fallback], model="ai-studio/gemini-helium")
    res1 = [r async for r in runner1._iter_llm_responses_with_fallback()]
    assert res1[0].completion_text == "fallback ok"
    assert calls == [("primary", "ai-studio/gemini-helium"), ("fallback", None)]

    # Turn 2: inside cooldown -> fallback is preferred directly WITHOUT primary model override.
    calls.clear()
    clock[0] = 1050.0
    runner2, _ = await _make_runner(primary, [fallback], model="ai-studio/gemini-helium")
    res2 = [r async for r in runner2._iter_llm_responses_with_fallback()]
    assert res2[0].completion_text == "fallback ok"
    assert calls == [("fallback", None)]

    # Turn 3: fallback fails while primary is cooled -> primary is still tried as last resort,
    # and succeeding clears its cooldown.
    calls.clear()
    state["primary_fail"] = False
    state["fallback_fail"] = True
    runner3, _ = await _make_runner(primary, [fallback], model="ai-studio/gemini-helium")
    res3 = [r async for r in runner3._iter_llm_responses_with_fallback()]
    assert res3[0].completion_text == "primary recovered"
    assert calls == [("fallback", None), ("primary", "ai-studio/gemini-helium")]
    assert "primary/helium" not in ToolLoopAgentRunner._provider_rate_limit_until

    # Turn 4: cooldown cleared -> primary is tried first again.
    calls.clear()
    state["fallback_fail"] = False
    runner4, _ = await _make_runner(primary, [fallback], model="ai-studio/gemini-helium")
    res4 = [r async for r in runner4._iter_llm_responses_with_fallback()]
    assert res4[0].completion_text == "primary recovered"
    assert calls == [("primary", "ai-studio/gemini-helium")]


@pytest.mark.asyncio
async def test_429_cooldown_expires_and_single_provider_is_never_skipped(monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr(
        "astrbot.core.agent.runners.tool_loop_agent_runner.time.monotonic",
        lambda: clock[0],
    )

    calls = []

    async def primary_chat(**kwargs):
        calls.append("primary")
        if len(calls) == 1:
            raise RateLimitError("429", headers={"Retry-After": "10"})  # clamped to min 30s
        return LLMResponse(role="assistant", completion_text="ok")

    primary = _make_provider("primary/helium", "ai-studio/gemini-helium", handler=primary_chat)
    fallback = _make_provider("fallback/hydrogen", "ai-studio/gemini-4-hydrogen")

    # Single-provider runner: 429 marks cooldown, next call still invokes the sole provider.
    solo, _ = await _make_runner(primary, [], model="ai-studio/gemini-helium")
    res_solo = [r async for r in solo._iter_llm_responses_with_fallback()]
    assert res_solo[0].role == "err"
    assert ToolLoopAgentRunner._provider_rate_limit_until["primary/helium"] == pytest.approx(2030.0)
    solo2, _ = await _make_runner(primary, [], model="ai-studio/gemini-helium")
    res_solo2 = [r async for r in solo2._iter_llm_responses_with_fallback()]
    assert res_solo2[0].completion_text == "ok"
    assert calls == ["primary", "primary"]

    # Mark again with huge Retry-After -> clamped to max 600s, expires cleanly after 600s.
    big_exc = RateLimitError("429", headers={"Retry-After": "9999"})
    assert ToolLoopAgentRunner._mark_provider_rate_limited("primary/helium", big_exc) == 600.0
    ordered, rem = ToolLoopAgentRunner._order_candidates_for_rate_limit([primary, fallback])
    assert ordered == [fallback, primary]
    assert rem == pytest.approx(600.0)

    clock[0] = 2601.0
    ordered_after, rem_after = ToolLoopAgentRunner._order_candidates_for_rate_limit([primary, fallback])
    assert ordered_after == [primary, fallback]
    assert rem_after == 0.0

    # HTTP-date Retry-After is also supported and clamped.
    future = datetime.now(timezone.utc) + timedelta(seconds=90)
    date_exc = RateLimitError("429", headers={"Retry-After": format_datetime(future, usegmt=True)})
    parsed = ToolLoopAgentRunner._extract_retry_after_seconds(date_exc)
    assert parsed is not None
    assert 30.0 <= parsed <= 600.0


def test_wire_reply_envelope_anchor_appends_without_mutation_and_is_idempotent():
    runner = object.__new__(ToolLoopAgentRunner)
    enabled = _make_event(llm_response_filter_enabled=True)
    disabled = _make_event(llm_response_filter_enabled=False)

    # Message with str content
    msg_str = Message(role="user", content="hi there")
    ctx_str = [msg_str]
    out_str = runner._append_wire_reply_envelope_anchor(ctx_str, enabled)
    assert out_str is not ctx_str
    assert out_str[0] is not msg_str
    assert msg_str.content == "hi there"
    assert out_str[0].content.endswith(ToolLoopAgentRunner.REPLY_ENVELOPE_ANCHOR_TEXT)
    assert runner._append_wire_reply_envelope_anchor(out_str, enabled) is out_str

    # Message with list content
    orig_part = TextPart(text="hello")
    msg_list = Message(role="user", content=[orig_part])
    out_list = runner._append_wire_reply_envelope_anchor([msg_list], enabled)
    assert len(msg_list.content) == 1
    assert len(out_list[0].content) == 2
    assert out_list[0].content[-1].text == ToolLoopAgentRunner.REPLY_ENVELOPE_ANCHOR_TEXT
    assert getattr(out_list[0].content[-1], "_no_save", False) is True
    assert runner._append_wire_reply_envelope_anchor(out_list, enabled) is out_list

    # dict with str content
    d_str = {"role": "user", "content": "yo"}
    out_d_str = runner._append_wire_reply_envelope_anchor([d_str], enabled)
    assert d_str["content"] == "yo"
    assert out_d_str[0]["content"].endswith(ToolLoopAgentRunner.REPLY_ENVELOPE_ANCHOR_TEXT)
    assert runner._append_wire_reply_envelope_anchor(out_d_str, enabled) is out_d_str

    # dict with list content
    d_list = {"role": "user", "content": [{"type": "text", "text": "pic"}]}
    out_d_list = runner._append_wire_reply_envelope_anchor([d_list], enabled)
    assert len(d_list["content"]) == 1
    assert out_d_list[0]["content"][-1] == {
        "type": "text",
        "text": ToolLoopAgentRunner.REPLY_ENVELOPE_ANCHOR_TEXT,
    }
    assert runner._append_wire_reply_envelope_anchor(out_d_list, enabled) is out_d_list

    # No-op when disabled, non-user tail, or already anchored.
    assert runner._append_wire_reply_envelope_anchor(ctx_str, disabled) is ctx_str
    assistant_ctx = [Message(role="assistant", content="done")]
    assert runner._append_wire_reply_envelope_anchor(assistant_ctx, enabled) is assistant_ctx
    retry_ctx = [Message(role="user", content="[Format error] Output ONLY one valid [Reply channel] JSON object")]
    assert runner._append_wire_reply_envelope_anchor(retry_ctx, enabled) is retry_ctx


@pytest.mark.asyncio
async def test_invalid_reply_envelope_aborts_stream_early_and_retries_with_strong_prompt():
    ev = _make_event(
        llm_response_filter_enabled=True,
        llm_reply_progress={"generated_chars": 0},
    )
    ev.set_extra("llm_response_filter_factory", lambda: CompanionReplyFilter(ev))

    seen_contexts: list[list] = []
    first_stream_closed = asyncio.Event()
    never_unblocked = asyncio.Event()
    trailing_chunk_consumed = False
    attempt = 0

    async def stream_handler(**kwargs):
        nonlocal attempt, trailing_chunk_consumed
        attempt += 1
        seen_contexts.append(list(kwargs.get("contexts") or []))
        if attempt == 1:
            try:
                yield LLMResponse(
                    role="assistant",
                    completion_text="哈哈你好",
                    is_chunk=True,
                )
                # Would hang until timeout if step() tried to drain the rejected stream.
                await never_unblocked.wait()
                trailing_chunk_consumed = True
                yield LLMResponse(
                    role="assistant",
                    completion_text="后续正文",
                    is_chunk=True,
                )
                yield LLMResponse(
                    role="assistant",
                    completion_text="哈哈你好后续正文",
                    is_chunk=False,
                )
            finally:
                first_stream_closed.set()
            return

        payload = '{"choice":"continue","delivery":"text","reply":"你好呀","private":{}}'
        yield LLMResponse(
            role="assistant",
            completion_text='{"choice":"continue","delivery":"text","reply":"你好',
            is_chunk=True,
        )
        yield LLMResponse(
            role="assistant",
            completion_text='呀","private":{}}',
            is_chunk=True,
        )
        yield LLMResponse(
            role="assistant",
            completion_text=payload,
            is_chunk=False,
        )

    provider = _make_provider("primary/helium", "ai-studio/gemini-helium", stream_handler=stream_handler)
    runner, _ = await _make_runner(provider, event=ev, streaming=True)

    outputs = await asyncio.wait_for(_collect_step(runner), timeout=2.0)

    assert first_stream_closed.is_set()
    assert not trailing_chunk_consumed
    assert attempt == 2
    assert runner._invalid_reply_envelope_retries == 1

    # Second attempt received the strengthened transient retry prompt without double anchor.
    retry_tail = seen_contexts[1][-1]
    retry_text = retry_tail.content if isinstance(retry_tail, Message) else retry_tail["content"]
    assert retry_text == ToolLoopAgentRunner.INVALID_REPLY_ENVELOPE_RETRY_PROMPT
    assert '{"choice":' in retry_text
    assert "[Reply channel]" in retry_text
    assert ToolLoopAgentRunner.REPLY_ENVELOPE_ANCHOR_TEXT not in retry_text

    # Public reply came only from attempt 2 and no error was emitted.
    assert not any(resp.type == "err" for resp in outputs)
    deltas = [
        resp.data["chain"].get_plain_text()
        for resp in outputs
        if resp.type == "streaming_delta"
    ]
    assert "".join(deltas) == "你好呀"

    # Transient retry prompt was cleaned up from run_context.messages.
    assert all(
        msg.content != ToolLoopAgentRunner.INVALID_REPLY_ENVELOPE_RETRY_PROMPT
        for msg in runner.run_context.messages
    )


@pytest.mark.asyncio
async def test_invalid_reply_envelope_retries_up_to_two_times_and_stops_at_cap():
    # Case 1: fails twice, succeeds on 3rd attempt (retry 2/2).
    ev_ok = _make_event(
        llm_response_filter_enabled=True,
        llm_reply_progress={"generated_chars": 0},
    )
    ev_ok.set_extra("llm_response_filter_factory", lambda: CompanionReplyFilter(ev_ok))

    seen_retry_counts: list[int] = []
    closed_attempts: list[int] = []
    attempt_ok = 0

    async def succeed_on_third(**kwargs):
        nonlocal attempt_ok
        attempt_ok += 1
        current = attempt_ok
        contexts = list(kwargs.get("contexts") or [])
        seen_retry_counts.append(
            sum(
                1
                for msg in contexts
                if (msg.content if isinstance(msg, Message) else msg.get("content"))
                == ToolLoopAgentRunner.INVALID_REPLY_ENVELOPE_RETRY_PROMPT
            )
        )
        if current <= 2:
            try:
                yield LLMResponse(
                    role="assistant",
                    completion_text=f"纯文本开头{current}",
                    is_chunk=True,
                )
                await asyncio.Event().wait()
            finally:
                closed_attempts.append(current)
            return
        payload = '{"choice":"continue","delivery":"text","reply":"第三次成功","private":{}}'
        yield LLMResponse(role="assistant", completion_text=payload, is_chunk=True)
        yield LLMResponse(role="assistant", completion_text=payload, is_chunk=False)

    provider_ok = _make_provider("primary/helium", "ai-studio/gemini-helium", stream_handler=succeed_on_third)
    runner_ok, _ = await _make_runner(provider_ok, event=ev_ok, streaming=True)
    outputs_ok = await asyncio.wait_for(_collect_step(runner_ok), timeout=2.0)

    assert attempt_ok == 3
    assert closed_attempts == [1, 2]
    assert seen_retry_counts == [0, 1, 1]
    assert runner_ok._invalid_reply_envelope_retries == 2
    assert not any(resp.type == "err" for resp in outputs_ok)
    assert (
        "".join(
            resp.data["chain"].get_plain_text()
            for resp in outputs_ok
            if resp.type == "streaming_delta"
        )
        == "第三次成功"
    )
    assert all(
        msg.content != ToolLoopAgentRunner.INVALID_REPLY_ENVELOPE_RETRY_PROMPT
        for msg in runner_ok.run_context.messages
    )

    # Case 2: fails 3 times -> stops at retry cap (2 retries = 3 total attempts), aborts all 3 streams early.
    ev_fail = _make_event(
        llm_response_filter_enabled=True,
        llm_reply_progress={"generated_chars": 0},
    )
    ev_fail.set_extra("llm_response_filter_factory", lambda: CompanionReplyFilter(ev_fail))

    attempt_fail = 0
    closed_fail_attempts: list[int] = []

    async def always_plain_text(**kwargs):
        nonlocal attempt_fail
        attempt_fail += 1
        current = attempt_fail
        try:
            yield LLMResponse(
                role="assistant",
                completion_text=f"还是纯文本{current}",
                is_chunk=True,
            )
            await asyncio.Event().wait()
        finally:
            closed_fail_attempts.append(current)

    provider_fail = _make_provider("primary/helium", "ai-studio/gemini-helium", stream_handler=always_plain_text)
    runner_fail, _ = await _make_runner(provider_fail, event=ev_fail, streaming=True)
    outputs_fail = await asyncio.wait_for(_collect_step(runner_fail), timeout=2.0)

    assert attempt_fail == 3
    assert closed_fail_attempts == [1, 2, 3]
    assert runner_fail._invalid_reply_envelope_retries == 2
    assert sum(1 for resp in outputs_fail if resp.type == "agent_stats") == 1
    errs = [resp for resp in outputs_fail if resp.type == "err"]
    assert len(errs) == 1
    assert errs[0].data["failure_reason"] == "invalid_reply_envelope"
    assert runner_fail.done()
    assert all(
        msg.content != ToolLoopAgentRunner.INVALID_REPLY_ENVELOPE_RETRY_PROMPT
        for msg in runner_fail.run_context.messages
    )


@pytest.mark.asyncio
async def test_invalid_reply_envelope_never_retries_after_public_output_emitted():
    ev = _make_event(
        llm_response_filter_enabled=True,
        llm_reply_progress={"generated_chars": 0},
    )
    ev.set_extra("llm_response_filter_factory", lambda: CompanionReplyFilter(ev))

    attempts = 0

    async def partial_then_malformed(**kwargs):
        nonlocal attempts
        attempts += 1
        first = '{"choice":"continue","delivery":"text","reply":"已经发出去的话'
        bad = r'\x00坏转义"}'
        yield LLMResponse(role="assistant", completion_text=first, is_chunk=True)
        yield LLMResponse(role="assistant", completion_text=bad, is_chunk=True)
        yield LLMResponse(role="assistant", completion_text=first + bad, is_chunk=False)

    provider = _make_provider("primary/helium", "ai-studio/gemini-helium", stream_handler=partial_then_malformed)
    runner, _ = await _make_runner(provider, event=ev, streaming=True)
    outputs = await asyncio.wait_for(_collect_step(runner), timeout=2.0)

    assert attempts == 1
    assert runner._invalid_reply_envelope_retries == 0
    deltas = [
        resp.data["chain"].get_plain_text()
        for resp in outputs
        if resp.type == "streaming_delta"
    ]
    assert "".join(deltas) == "已经发出去的话"
    errs = [resp for resp in outputs if resp.type == "err"]
    assert len(errs) == 1
    assert errs[0].data["failure_reason"] == "invalid_reply_envelope"


@pytest.mark.asyncio
async def test_invalid_reply_envelope_early_abort_ignores_stream_close_error():
    from astrbot import logger as astrbot_logger

    ev = _make_event(
        llm_response_filter_enabled=True,
        llm_reply_progress={"generated_chars": 0},
    )
    ev.set_extra("llm_response_filter_factory", lambda: CompanionReplyFilter(ev))

    attempts = 0
    fallback_calls = 0

    async def close_error_then_valid(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            try:
                yield LLMResponse(role="assistant", completion_text="哈", is_chunk=True)
                await asyncio.Event().wait()
            finally:
                # Non-RuntimeError bypasses _close_executor suppression and exercises
                # both _iter_llm_responses_with_fallback's GeneratorExit guard and
                # step()'s aborted_invalid_envelope handler.
                raise ConnectionResetError("peer reset during abort")
        payload = '{"choice":"continue","delivery":"text","reply":"恢复成功","private":{}}'
        yield LLMResponse(role="assistant", completion_text=payload, is_chunk=True)
        yield LLMResponse(role="assistant", completion_text=payload, is_chunk=False)

    async def fallback_stream(**kwargs):
        nonlocal fallback_calls
        fallback_calls += 1
        yield LLMResponse(role="assistant", completion_text="fallback", is_chunk=False)

    provider = _make_provider(
        "primary/helium", "ai-studio/gemini-helium", stream_handler=close_error_then_valid
    )
    fallback = _make_provider(
        "fallback/hydrogen", "ai-studio/gemini-4-hydrogen", stream_handler=fallback_stream
    )
    runner, _ = await _make_runner(provider, [fallback], event=ev, streaming=True)

    captured_warnings: list[str] = []

    class _CaptureWarnings(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.WARNING:
                captured_warnings.append(record.getMessage())

    handler = _CaptureWarnings()
    astrbot_logger.addHandler(handler)
    try:
        outputs = await asyncio.wait_for(_collect_step(runner), timeout=2.0)
    finally:
        astrbot_logger.removeHandler(handler)

    assert attempts == 2
    assert fallback_calls == 0
    assert runner._invalid_reply_envelope_retries == 1
    assert not any("request error" in msg for msg in captured_warnings)
    assert not any(resp.type == "err" for resp in outputs)
    assert (
        "".join(
            resp.data["chain"].get_plain_text()
            for resp in outputs
            if resp.type == "streaming_delta"
        )
        == "恢复成功"
    )


@pytest.mark.asyncio
async def test_invalid_reply_envelope_retries_do_not_consume_step_budget():
    ev = _make_event(
        llm_response_filter_enabled=True,
        llm_reply_progress={"generated_chars": 0},
    )
    ev.set_extra("llm_response_filter_factory", lambda: CompanionReplyFilter(ev))

    attempts = 0

    async def fail_twice_then_succeed(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            yield LLMResponse(role="assistant", completion_text="哈", is_chunk=True)
            await asyncio.Event().wait()
            return
        payload = '{"choice":"continue","delivery":"text","reply":"预算正常","private":{}}'
        yield LLMResponse(role="assistant", completion_text=payload, is_chunk=True)
        yield LLMResponse(role="assistant", completion_text=payload, is_chunk=False)

    provider = _make_provider(
        "primary/helium", "ai-studio/gemini-helium", stream_handler=fail_twice_then_succeed
    )
    runner, _ = await _make_runner(provider, event=ev, streaming=True)
    outputs = await asyncio.wait_for(
        _collect_until_done(runner, max_step=3), timeout=2.0
    )

    assert attempts == 3
    assert runner._invalid_reply_envelope_retries == 2
    assert runner._step_budget_used == 1
    assert not runner._in_invalid_envelope_retry
    assert not any(resp.type == "err" for resp in outputs)
    assert (
        "".join(
            resp.data["chain"].get_plain_text()
            for resp in outputs
            if resp.type == "streaming_delta"
        )
        == "预算正常"
    )


@pytest.mark.asyncio
async def test_invalid_reply_envelope_retry_restores_decision_extras_with_post_filter():
    ev = _make_event(
        llm_response_filter_enabled=True,
        llm_reply_progress={"generated_chars": 0},
    )

    def post_filter(resp):
        return resp

    # Hold back streaming prefix until finalized so rejected attempt has zero public emission.
    post_filter.stream_public_prefix = lambda text: ""
    ev.set_extra(
        "llm_response_filter_factory",
        lambda: CompanionReplyFilter(ev, post_filter=post_filter),
    )

    attempts = 0
    attempt2_start_extras: dict = {}

    async def voice_fail_then_text_ok(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # Chunk 1 commits choice/delivery onto event; chunk 2 fails with zero public flush.
            yield LLMResponse(
                role="assistant",
                completion_text='{"choice":"continue","delivery":"voice","reply":"草稿',
                is_chunk=True,
            )
            yield LLMResponse(
                role="assistant",
                completion_text=r'\x00坏转义"}',
                is_chunk=True,
            )
            await asyncio.Event().wait()
            return
        attempt2_start_extras["choice"] = ev.get_extra("companion_choice")
        attempt2_start_extras["delivery"] = ev.get_extra("companion_delivery")
        attempt2_start_extras["silent"] = ev.get_extra("llm_silent_turn")
        payload = '{"choice":"continue","delivery":"text","reply":"干净回复","private":{}}'
        yield LLMResponse(role="assistant", completion_text=payload, is_chunk=True)
        yield LLMResponse(role="assistant", completion_text=payload, is_chunk=False)

    provider = _make_provider(
        "primary/helium", "ai-studio/gemini-helium", stream_handler=voice_fail_then_text_ok
    )
    runner, _ = await _make_runner(provider, event=ev, streaming=True)
    outputs = await asyncio.wait_for(_collect_step(runner), timeout=2.0)

    assert attempts == 2
    assert attempt2_start_extras == {
        "choice": None,
        "delivery": None,
        "silent": False,
    }
    assert ev.get_extra("companion_choice") == "continue"
    assert ev.get_extra("companion_delivery") == "text"
    assert not any(resp.type == "err" for resp in outputs)
    assert (
        "".join(
            resp.data["chain"].get_plain_text()
            for resp in outputs
            if resp.type == "streaming_delta"
        )
        == "干净回复"
    )


@pytest.mark.asyncio
async def test_invalid_reply_envelope_non_streaming_retries_up_to_cap_without_duplicate_stats():
    ev = _make_event(
        llm_response_filter_enabled=True,
        llm_reply_progress={"generated_chars": 0},
    )
    ev.set_extra("llm_response_filter_factory", lambda: CompanionReplyFilter(ev))

    attempts = 0

    async def always_plain_non_streaming(**kwargs):
        nonlocal attempts
        attempts += 1
        return LLMResponse(role="assistant", completion_text="不是JSON")

    provider = _make_provider(
        "primary/helium",
        "ai-studio/gemini-helium",
        handler=always_plain_non_streaming,
    )
    runner, _ = await _make_runner(provider, event=ev, streaming=False)
    outputs = await asyncio.wait_for(_collect_step(runner), timeout=2.0)

    assert attempts == 3
    assert runner._invalid_reply_envelope_retries == 2
    assert sum(1 for resp in outputs if resp.type == "agent_stats") == 3
    errs = [resp for resp in outputs if resp.type == "err"]
    assert len(errs) == 1
    assert errs[0].data["failure_reason"] == "invalid_reply_envelope"
    assert all(
        msg.content != ToolLoopAgentRunner.INVALID_REPLY_ENVELOPE_RETRY_PROMPT
        for msg in runner.run_context.messages
    )


async def _collect_step(runner: ToolLoopAgentRunner) -> list:
    return [item async for item in runner.step()]


async def _collect_until_done(runner: ToolLoopAgentRunner, *, max_step: int) -> list:
    return [item async for item in runner.step_until_done(max_step=max_step)]
