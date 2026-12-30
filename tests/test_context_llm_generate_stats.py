"""Isolated unit tests for Context.llm_generate() provider_stats recording."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlmodel import select

from astrbot.core.db.po import ProviderStat
from astrbot.core.exceptions import EmptyModelOutputError
from astrbot.core.provider.entities import LLMResponse, TokenUsage
from astrbot.core.provider.provider import Provider
from astrbot.core.star.context import Context


class _FakeProvider(Provider):
    def __init__(
        self,
        provider_id: str = "prov-bg",
        model: str = "gemini-test",
        *,
        response: LLMResponse | None = None,
        stream_responses: list[LLMResponse] | None = None,
        stream_delay_s: float = 0.0,
        error: BaseException | None = None,
    ) -> None:
        self.provider_config = {"id": provider_id, "type": "openai_chat_completion"}
        self._provider_id = provider_id
        self._model = model
        self._response = response
        self._stream_responses = stream_responses or []
        self._stream_delay_s = stream_delay_s
        self._error = error

    def meta(self):
        return SimpleNamespace(id=self._provider_id, type="openai_chat_completion")

    def get_model(self) -> str:
        return self._model

    async def text_chat(self, *args, **kwargs) -> LLMResponse:
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response

    async def text_chat_stream(self, *args, **kwargs):
        for item in self._stream_responses:
            if self._stream_delay_s > 0:
                await asyncio.sleep(self._stream_delay_s)
            yield item
        if self._error is not None:
            raise self._error

    async def get_models(self):
        return [self._model]

    async def pop_record(self, context):
        return None

    def get_current_key(self) -> str:
        return "test-key"

    def set_key(self, key: str) -> None:
        return None


def _make_context(db, provider: Provider) -> Context:
    ctx = object.__new__(Context)
    ctx._db = db
    ctx.provider_manager = SimpleNamespace(
        get_provider_by_id=AsyncMock(return_value=provider)
    )
    return ctx


async def _fetch_stats(temp_db) -> list[ProviderStat]:
    flush = getattr(temp_db, "flush_background_writes", None)
    if callable(flush):
        await flush()
    async with temp_db.get_db() as session:
        result = await session.execute(select(ProviderStat))
        return list(result.scalars().all())


@pytest.mark.asyncio
async def test_llm_generate_records_completed_usage_with_plugin_agent_type(temp_db):
    resp = LLMResponse(
        role="assistant",
        completion_text="ok",
        usage=TokenUsage(input_other=120, input_cached=80, output=35),
    )
    prov = _FakeProvider(provider_id="prov-a", model="model-default", response=resp)
    ctx = _make_context(temp_db, prov)

    result = await ctx.llm_generate(
        chat_provider_id="prov-a",
        umo="aiocqhttp:FriendMessage:u-1",
        prompt="hi",
        model="model-override",
    )

    assert result is resp
    rows = await _fetch_stats(temp_db)
    assert len(rows) == 1
    row = rows[0]
    assert row.agent_type == "plugin"
    assert row.status == "completed"
    assert row.umo == "aiocqhttp:FriendMessage:u-1"
    assert row.conversation_id is None
    assert row.provider_id == "prov-a"
    assert row.provider_model == "model-override"
    assert (row.token_input_other, row.token_input_cached, row.token_output) == (
        120,
        80,
        35,
    )
    assert row.start_time > 0
    assert row.end_time >= row.start_time
    assert row.time_to_first_token == 0.0


@pytest.mark.asyncio
async def test_llm_generate_stream_records_chunk_usage_and_ttft(temp_db):
    chunks = [
        LLMResponse(role="assistant", is_chunk=True, completion_text="hel"),
        LLMResponse(
            role="assistant",
            is_chunk=False,
            completion_text="hello",
            usage=TokenUsage(input_other=20, input_cached=50, output=9),
        ),
    ]
    prov = _FakeProvider(
        provider_id="prov-stream",
        model="stream-model",
        stream_responses=chunks,
        stream_delay_s=0.025,
    )
    ctx = _make_context(temp_db, prov)

    result = await ctx.llm_generate(
        chat_provider_id="prov-stream",
        umo="",
        prompt="hi",
        stream=True,
    )

    assert result is chunks[-1]
    rows = await _fetch_stats(temp_db)
    assert len(rows) == 1
    row = rows[0]
    assert row.agent_type == "plugin"
    assert row.status == "completed"
    assert row.umo == ""
    assert row.provider_model == "stream-model"
    assert (row.token_input_other, row.token_input_cached, row.token_output) == (
        20,
        50,
        9,
    )
    assert row.time_to_first_token > 0.0


@pytest.mark.asyncio
async def test_llm_generate_records_error_and_preserves_exception_usage(temp_db):
    chunk_usage = TokenUsage(input_other=15, input_cached=5, output=0)
    prov = _FakeProvider(
        provider_id="prov-empty",
        model="m-empty",
        stream_responses=[
            LLMResponse(
                role="assistant",
                is_chunk=True,
                completion_text="partial",
                usage=chunk_usage,
            )
        ],
    )
    ctx = _make_context(temp_db, prov)

    with pytest.raises(EmptyModelOutputError):
        await ctx.llm_generate(
            chat_provider_id="prov-empty",
            umo="webchat:FriendMessage:s-1",
            prompt="hi",
            stream=True,
        )

    rows = await _fetch_stats(temp_db)
    assert len(rows) == 1
    row = rows[0]
    assert row.agent_type == "plugin"
    assert row.status == "error"
    assert (row.token_input_other, row.token_input_cached, row.token_output) == (
        15,
        5,
        0,
    )


@pytest.mark.asyncio
async def test_llm_generate_records_error_for_role_err_and_exceptions(temp_db):
    err_resp = LLMResponse(
        role="err",
        completion_text="bad",
        usage=TokenUsage(input_other=3, input_cached=0, output=0),
    )
    ctx = _make_context(temp_db, _FakeProvider(response=err_resp))
    returned = await ctx.llm_generate(chat_provider_id="prov-bg", prompt="hi")
    assert returned is err_resp

    exc = RuntimeError("upstream boom")
    exc.usage = TokenUsage(input_other=7, input_cached=2, output=1)  # type: ignore[attr-defined]
    ctx_fail = _make_context(temp_db, _FakeProvider(error=exc))
    with pytest.raises(RuntimeError, match="upstream boom"):
        await ctx_fail.llm_generate(chat_provider_id="prov-bg", prompt="hi")

    rows = sorted(await _fetch_stats(temp_db), key=lambda r: r.id or 0)
    assert len(rows) == 2
    assert rows[0].status == "error"
    assert rows[0].token_input_other == 3
    assert rows[1].status == "error"
    assert (
        rows[1].token_input_other,
        rows[1].token_input_cached,
        rows[1].token_output,
    ) == (7, 2, 1)


@pytest.mark.asyncio
async def test_llm_generate_prefers_enqueue_even_for_completed_and_error():
    captured: list[dict] = []

    def enqueue_provider_stat(**kwargs):
        captured.append(kwargs)
        return True

    db = SimpleNamespace(
        insert_provider_stat=AsyncMock(
            side_effect=AssertionError("must prefer synchronous enqueue")
        ),
        enqueue_provider_stat=enqueue_provider_stat,
    )
    resp = LLMResponse(
        role="assistant",
        completion_text="ok",
        usage=TokenUsage(input_other=9, input_cached=4, output=2),
    )
    ctx = _make_context(db, _FakeProvider(response=resp))
    assert await ctx.llm_generate(chat_provider_id="prov-bg", prompt="hi") is resp

    ctx_err = _make_context(db, _FakeProvider(error=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        await ctx_err.llm_generate(chat_provider_id="prov-bg", prompt="hi")

    ctx_cancel = _make_context(
        db, _FakeProvider(error=asyncio.CancelledError("cancelled"))
    )
    with pytest.raises(asyncio.CancelledError):
        await ctx_cancel.llm_generate(chat_provider_id="prov-bg", prompt="hi")

    assert [item["status"] for item in captured] == ["completed", "error", "aborted"]
    assert all(item["agent_type"] == "plugin" for item in captured)
    assert db.insert_provider_stat.await_count == 0


@pytest.mark.asyncio
async def test_llm_generate_falls_back_to_insert_only_when_enqueue_missing():
    db = SimpleNamespace(insert_provider_stat=AsyncMock(return_value=None))
    resp = LLMResponse(
        role="assistant",
        completion_text="ok",
        usage=TokenUsage(input_other=11, input_cached=3, output=6),
    )
    ctx = _make_context(db, _FakeProvider(response=resp))
    assert await ctx.llm_generate(chat_provider_id="prov-bg", prompt="hi") is resp
    assert db.insert_provider_stat.await_count == 1
    assert db.insert_provider_stat.call_args.kwargs["status"] == "completed"
    assert db.insert_provider_stat.call_args.kwargs["agent_type"] == "plugin"

    ctx_cancel = _make_context(
        db, _FakeProvider(error=asyncio.CancelledError("cancelled"))
    )
    with pytest.raises(asyncio.CancelledError):
        await ctx_cancel.llm_generate(chat_provider_id="prov-bg", prompt="hi")
    # Must not await insert_provider_stat when task is cancelled
    assert db.insert_provider_stat.await_count == 1


@pytest.mark.asyncio
async def test_llm_generate_outer_timeout_not_triggered_by_stat_persistence():
    captured: list[dict] = []

    async def slow_insert(**kwargs):
        await asyncio.sleep(5.0)

    def enqueue_provider_stat(**kwargs):
        captured.append(kwargs)
        return True

    db = SimpleNamespace(
        insert_provider_stat=slow_insert,
        enqueue_provider_stat=enqueue_provider_stat,
    )
    resp = LLMResponse(
        role="assistant",
        completion_text="timely",
        usage=TokenUsage(input_other=4, input_cached=0, output=1),
    )
    ctx = _make_context(db, _FakeProvider(response=resp))

    async with asyncio.timeout(0.2):
        returned = await ctx.llm_generate(chat_provider_id="prov-bg", prompt="hi")

    assert returned is resp
    assert len(captured) == 1
    assert captured[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_llm_generate_stat_persistence_failure_is_fail_safe():
    def failing_enqueue(**kwargs):
        raise RuntimeError("queue broken")

    db_enqueue_err = SimpleNamespace(
        enqueue_provider_stat=failing_enqueue,
        insert_provider_stat=AsyncMock(
            side_effect=AssertionError("must not fall back when enqueue exists")
        ),
    )
    resp = LLMResponse(
        role="assistant",
        completion_text="ok",
        usage=TokenUsage(input_other=5, input_cached=1, output=2),
    )
    ctx = _make_context(db_enqueue_err, _FakeProvider(response=resp))
    assert await ctx.llm_generate(chat_provider_id="prov-bg", prompt="hi") is resp

    db_insert_err = SimpleNamespace(
        insert_provider_stat=AsyncMock(side_effect=RuntimeError("db locked"))
    )
    ctx_err = _make_context(
        db_insert_err, _FakeProvider(error=ValueError("model error"))
    )
    with pytest.raises(ValueError, match="model error"):
        await ctx_err.llm_generate(chat_provider_id="prov-bg", prompt="hi")
