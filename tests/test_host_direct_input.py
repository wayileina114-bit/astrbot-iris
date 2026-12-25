"""Direct human inputs retain native permission, source and submission ownership."""

import asyncio
import json
from contextlib import asynccontextmanager
from copy import copy
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiocqhttp import Event
from sqlalchemy import event as sql_event
from sqlalchemy import select

from astrbot.core.db.po import CompanionHead, CompanionRevision, Preference
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import star_handlers_registry
from astrbot.core.utils.session_lock import session_lock_manager
pytest.importorskip(
    "tests.test_companion_lifecycle",
    reason="External upstream test harness module not bundled in core snapshot",
)
from tests.test_companion_lifecycle import host
from tests.test_companion_plugin_adapter import adapter_type
from tests.test_companion_plugin_adapter import (
    isolated_registration as isolated_registration,
)
from tests.test_source_authority import event_factory as event_factory
from tests.test_source_authority import sources as sources


async def direct_host(sources, event_factory, monkeypatch, *, kind="private"):
    def create(**kwargs):
        actual = event_factory(group="" if kind == "private" else "300", **kwargs)
        raw = {**actual.message_obj.raw_message, "self_id": 999, "user_id": 200}
        if actual.get_group_id():
            raw["group_id"] = 300
        actual.message_obj.raw_message = Event(raw)
        return actual

    context, event, _prepared = await host(
        sources,
        create,
    )
    context.get_all_stars = lambda: []
    plugin = adapter_type()(context, config={"memory": {}})
    await plugin.initialize()
    event.is_at_or_wake_command = True
    handlers = []
    for registered in star_handlers_registry.get_handlers_by_module_name(
        type(plugin).__module__
    ):
        if registered.handler_name == "prepare_reply":
            handler = copy(registered)
            handler.handler = partial(type(plugin).prepare_reply, plugin)
            handlers.append(handler)
    assert len(handlers) == 1
    monkeypatch.setattr(star_handlers_registry, "_handlers", handlers)
    star_map[type(plugin).__module__] = SimpleNamespace(
        name="astrbot_plugin_cat_companion",
        display_name="Companion",
        star_cls=plugin,
        activated=True,
        reserved=False,
    )
    return context, event, plugin


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["private", "addressed_group"])
async def test_original_direct_waiter_is_durable_before_native_session_lock(
    sources, event_factory, isolated_registration, monkeypatch, kind
):
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal

    context, event, plugin = await direct_host(
        sources, event_factory, monkeypatch, kind=kind
    )
    event.send_typing, event.stop_typing = AsyncMock(), AsyncMock()
    monkeypatch.setattr(internal, "stop_changed_model_runs", AsyncMock())
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    builder = AsyncMock(
        side_effect=AssertionError("Held original lock allowed model construction")
    )
    monkeypatch.setattr(internal, "build_main_agent", builder)
    stage = internal.InternalAgentSubStage()
    from astrbot.core.astr_main_agent import MainAgentBuildConfig

    stage.main_agent_cfg = MainAgentBuildConfig(tool_call_timeout=30)
    stage.streaming_response, stage.show_reasoning = True, False
    stage.ctx = SimpleNamespace(plugin_manager=SimpleNamespace(context=context))
    reached_lock = asyncio.Event()
    acquire = session_lock_manager.acquire_lock

    @asynccontextmanager
    async def actual_lock(umo):
        reached_lock.set()
        async with acquire(umo):
            yield

    monkeypatch.setattr(session_lock_manager, "acquire_lock", actual_lock)

    async def run():
        return [frame async for frame in stage.process(event, "")]

    task = None
    try:
        async with acquire(event.unified_msg_origin):
            task = asyncio.create_task(run())
            await asyncio.wait_for(reached_lock.wait(), 5)
            builder.assert_not_awaited()
            async with sources[1].get_db() as session:
                rows = (
                    (
                        await session.execute(
                            select(CompanionHead).where(
                                CompanionHead.kind == "accepted_input"
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows) == 1, (
                    "Original direct waiter exists only in process memory"
                )
                row = await session.get(
                    CompanionRevision,
                    (rows[0].domain, rows[0].kind, rows[0].entry_id, rows[0].revision),
                )
            saved = json.loads(row.payload)
            assert saved["state"] == "accepted" and saved["admission_kind"] == "direct"
            assert saved["scope"] == sources[0]._scope(event)
            assert saved["origin"] == str(event.unified_msg_origin)
            assert "Original words" not in row.payload
            assert event.get_extra("_companion_group_admission") is None
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["private", "addressed_group"])
async def test_direct_admission_remains_available_with_spontaneous_autonomy_disabled(
    sources, event_factory, isolated_registration, monkeypatch, kind
):
    context, event, plugin = await direct_host(
        sources, event_factory, monkeypatch, kind=kind
    )
    try:
        async with sources[1].get_db() as session:
            session.add(
                Preference(
                    scope="global",
                    scope_id="global",
                    key="companion_autonomy_enabled",
                    value={"val": False},
                )
            )
            await session.commit()
        admitted = await plugin.services.hooks.admit_direct(event)
        assert admitted is not None
        assert admitted.actor_id == event.get_sender_id()
        identity = await plugin.services.hooks.input_journal.accept(event)
        assert identity is not None
        assert event.get_extra("_companion_group_admission") is None
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["inactive", "excluded", "session_disabled", "missing", "revoked", "technical"],
)
async def test_direct_admission_requires_actual_native_selection_and_source(
    sources, event_factory, isolated_registration, monkeypatch, mode
):
    from astrbot.core.source_manager import SourceObservation

    context, event, plugin = await direct_host(sources, event_factory, monkeypatch)
    try:
        if mode == "inactive":
            star_map[type(plugin).__module__].activated = False
        elif mode == "excluded":
            context.get_config = lambda umo=None: {"plugin_set": ["other"]}
        elif mode == "missing":
            monkeypatch.setattr(star_handlers_registry, "_handlers", [])
        elif mode == "session_disabled":
            async with sources[1].get_db() as session:
                session.add(
                    Preference(
                        scope="umo",
                        scope_id=str(event.unified_msg_origin),
                        key="session_plugin_config",
                        value={
                            "val": {
                                str(event.unified_msg_origin): {
                                    "disabled_plugins": ["astrbot_plugin_cat_companion"]
                                }
                            }
                        },
                    )
                )
                await session.commit()
        elif mode == "technical":
            event.message_obj.raw_message = {"post_type": "internal"}
        elif mode == "revoked":
            await sources[0].record(
                SourceObservation(sources[0]._scope(event), "101", "revoke")
            )
        if mode == "revoked":
            with pytest.raises(ValueError, match="source is unavailable"):
                await plugin.services.hooks.admit_direct(event)
        else:
            assert await plugin.services.hooks.admit_direct(event) is None
        assert event.get_extra("_companion_direct_admission") is None
        assert await plugin.services.hooks.input_journal.accept(event) is None
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["private", "addressed_group"])
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
async def test_direct_original_native_sdk_uses_one_claim_without_group_trigger(
    sources,
    event_factory,
    isolated_registration,
    monkeypatch,
    kind,
    protocol,
    late_change=None,
    reconstructed=False,
    continuation=False,
):
    from astrbot.core.agent.hooks import BaseAgentRunHooks
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.astr_main_agent import MainAgentBuildConfig
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
    from astrbot.core.provider.entities import ProviderRequest
    from astrbot.core.star.star_handler import EventType
    from tests.host_sdk import make_sdk_provider, sdk_httpx
    from tests.test_companion_memory_sdk import response_body

    context, event, plugin = await direct_host(
        sources, event_factory, monkeypatch, kind=kind
    )
    calls, deliveries = [], []
    prepare_timings = []
    trace_type = type(event.trace)
    record_trace = trace_type.record

    def record(trace, action, **fields):
        if trace is event.trace and action == "astr_agent_prepare":
            prepare_timings.append(fields)
        return record_trace(trace, action, **fields)

    monkeypatch.setattr(trace_type, "record", record)
    claim_transactions = []
    claim_record_reads = []
    if continuation:
        from astrbot.core.companion.input_journal import HostInputSubmission

        original_submit = HostInputSubmission.submit
        engine = sources[1].engine.sync_engine

        async def record_claim(submission, actual_runner):
            statements = []
            input_reads = []

            def observe(_conn, _cursor, statement, _params, _context, _many):
                if statement in {"BEGIN", "BEGIN IMMEDIATE"}:
                    statements.append(statement)
                if any(
                    f"FROM {table}" in statement
                    for table in ("companion_heads", "companion_revisions")
                ):
                    input_reads.append(statement)

            sql_event.listen(engine, "before_cursor_execute", observe)
            try:
                await original_submit(submission, actual_runner)
            finally:
                sql_event.remove(engine, "before_cursor_execute", observe)
            claim_transactions.append(statements)
            claim_record_reads.append(input_reads)

        monkeypatch.setattr(HostInputSubmission, "submit", record_claim)
    if late_change == "model_after_claim":
        from astrbot.core.companion.input_journal import HostInputSubmission

        original_submit = HostInputSubmission.submit

        async def change_after_claim(submission, actual_runner):
            await original_submit(submission, actual_runner)
            event.set_extra("selected_model", "Different selected model after claim")

        monkeypatch.setattr(HostInputSubmission, "submit", change_after_claim)

    async def remote(request):
        calls.append(json.loads(request.content))
        async with sources[1].get_db() as session:
            head = (
                await session.execute(
                    select(CompanionHead).where(CompanionHead.kind == "accepted_input")
                )
            ).scalar_one()
            row = await session.get(
                CompanionRevision,
                (head.domain, head.kind, head.entry_id, head.revision),
            )
        saved = json.loads(row.payload)
        assert saved["state"] == "started" and saved["admission_kind"] == "direct"
        assert "observed_group_message" not in json.dumps(calls[-1])
        public = json.dumps(
            {
                "choice": "continue",
                "delivery": "text",
                "reply": "Actual direct reply.",
                "private": {},
            }
        )
        if continuation:
            split = public.index("direct reply")
            body = response_body(
                protocol,
                len(calls),
                None,
                {},
                public=public[:split] if len(calls) == 1 else public[split:],
            )
            if len(calls) == 1:
                body = body.replace(
                    b'"stop_reason": "end_turn"', b'"stop_reason": "max_tokens"'
                )
                body = body.replace(
                    b'"finish_reason": "stop"', b'"finish_reason": "length"'
                )
        else:
            body = response_body(protocol, 0, None, {}, public=public)
        return sdk_httpx.Response(
            200,
            content=body,
            headers={"content-type": "text/event-stream"},
        )

    provider = await make_sdk_provider(protocol, remote)
    provider.provider_config["type"] = (
        "openai_chat_completion"
        if protocol == "openai"
        else "anthropic_chat_completion"
    )
    context.provider_manager.inst_map = {provider.provider_config["id"]: provider}

    async def build(**kwargs):
        if reconstructed:
            event.set_extra("_trace_persona_id", "cat")
        request = ProviderRequest(
            prompt=event.message_str,
            session_id=str(event.unified_msg_origin),
            system_prompt="Exact current persona.",
        )
        runner = ToolLoopAgentRunner()
        return SimpleNamespace(
            agent_runner=runner,
            provider_request=request,
            provider=provider,
            reset_coro=runner.reset(
                provider=provider,
                request=request,
                run_context=ContextWrapper(
                    context=SimpleNamespace(context=context, event=event)
                ),
                tool_executor=SimpleNamespace(),
                agent_hooks=BaseAgentRunHooks(),
                streaming=True,
                request_max_retries=kwargs["config"].request_max_retries,
            ),
        )

    async def hook(actual, kind, *args):
        if kind == EventType.OnLLMRequestEvent:
            await plugin.prepare_reply(actual, args[0])
            if late_change in {"plugin", "ai"}:
                async with sources[1].get_db() as session:
                    session.add(
                        Preference(
                            scope="umo",
                            scope_id=str(actual.unified_msg_origin),
                            key="session_plugin_config"
                            if late_change == "plugin"
                            else "session_service_config",
                            value={
                                "val": {
                                    str(actual.unified_msg_origin): {
                                        "disabled_plugins": [
                                            "astrbot_plugin_cat_companion"
                                        ]
                                    }
                                }
                                if late_change == "plugin"
                                else {"llm_enabled": False}
                            },
                        )
                    )
                    await session.commit()
            elif late_change == "source":
                from astrbot.core.source_manager import SourceObservation

                await sources[0].record(
                    SourceObservation(sources[0]._scope(actual), "101", "revoke")
                )
            elif late_change == "model":
                actual.set_extra("selected_model", "Different selected model")
        return False

    async def send(**kwargs):
        deliveries.append(kwargs)
        return {"message_id": 6101}

    event.bot.send_private_msg = event.bot.send_group_msg = AsyncMock(side_effect=send)
    event.send_typing, event.stop_typing = AsyncMock(), AsyncMock()
    monkeypatch.setattr(internal, "build_main_agent", build)
    monkeypatch.setattr(internal, "call_event_hook", hook)
    monkeypatch.setattr(internal, "stop_changed_model_runs", AsyncMock())
    monkeypatch.setattr(internal, "_record_internal_agent_stats", AsyncMock())
    monkeypatch.setattr(internal.Metric, "upload", AsyncMock())
    stage = internal.InternalAgentSubStage()
    stage.ctx = SimpleNamespace(plugin_manager=SimpleNamespace(context=context))
    stage.main_agent_cfg = MainAgentBuildConfig(tool_call_timeout=30)
    stage.streaming_response, stage.show_reasoning = True, False
    stage.unsupported_streaming_strategy = "segment"
    stage.max_step, stage.show_tool_use, stage.show_tool_call_result = 3, False, False
    stage.buffer_intermediate_messages = False
    stage._save_to_history = AsyncMock()
    try:
        if reconstructed:
            assert await plugin.services.hooks.admit_direct(event)
            identity = await plugin.services.hooks.input_journal.accept(event)
            event.bot._wsr_api_clients = {"999": object()}
            platform = SimpleNamespace(bot=event.bot, meta=lambda: event.platform_meta)
            context.get_platform_inst = lambda platform_id: platform
            event = await plugin.services.hooks.input_journal.reconstruct(
                identity, platform
            )
            assert event.get_extra("_host_input_recovery").admission_kind == "direct"
            assert event.get_extra("_trace_persona_id") is None
            event.is_at_or_wake_command = True
            event.send_typing, event.stop_typing = AsyncMock(), AsyncMock()
            assert await plugin.services.hooks.admit_direct(event)
        async with sources[0].bind(event):
            generator = stage.process(event, "")
            try:
                async for _ in generator:
                    result = event.get_result()
                    if result is not None and result.async_stream is not None:
                        await event.send_streaming(
                            result.async_stream, use_fallback=True
                        )
                    elif result is not None and result.chain:
                        await event.send(result)
            finally:
                await generator.aclose()
        if late_change:
            assert calls == [], (
                "A disabled or rerouted direct input still submitted model work"
            )
        else:
            assert len(calls) == (2 if continuation else 1) and len(deliveries) == 1
            (timing,) = prepare_timings
            for key in (
                "session_queue_ms",
                "admission_ms",
                "agent_build_ms",
                "request_hooks_ms",
                "image_prepare_ms",
                "total_prepare_ms",
            ):
                assert timing[key] >= 0
        if continuation:
            assert "Actual direct reply." in json.dumps(deliveries)
            assert claim_transactions == [["BEGIN IMMEDIATE"], ["BEGIN"]]
            assert [len(reads) for reads in claim_record_reads] == [1, 1]
            assert all(
                "JOIN companion_revisions" in reads[0] for reads in claim_record_reads
            )
        if late_change == "source":
            assert deliveries == []
            assert event.get_extra("llm_reply_failure_reason") == "source_revoked"
        else:
            assert deliveries[0]["self_id"] == 999
            assert deliveries[0]["user_id" if kind == "private" else "group_id"] == (
                200 if kind == "private" else 300
            )
        async with sources[1].get_db() as session:
            head = (
                await session.execute(
                    select(CompanionHead).where(CompanionHead.kind == "accepted_input")
                )
            ).scalar_one()
            row = await session.get(
                CompanionRevision,
                (head.domain, head.kind, head.entry_id, head.revision),
            )
        assert json.loads(row.payload)["state"] == (
            "accepted" if late_change else "completed"
        )
        assert event.get_extra("_companion_input_execution_owner") is None
        assert event.get_extra("_companion_group_admission") is None
    finally:
        await provider.terminate()
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
async def test_native_sdk_continuation_checks_existing_claim_without_reserving_writer(
    sources, event_factory, isolated_registration, monkeypatch, protocol
):
    await test_direct_original_native_sdk_uses_one_claim_without_group_trigger(
        sources,
        event_factory,
        isolated_registration,
        monkeypatch,
        "private",
        protocol,
        continuation=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "late_change", ["plugin", "ai", "source", "model", "model_after_claim"]
)
async def test_direct_sdk_checks_current_source_session_and_route_after_preparation(
    sources, event_factory, isolated_registration, monkeypatch, late_change
):
    await test_direct_original_native_sdk_uses_one_claim_without_group_trigger(
        sources,
        event_factory,
        isolated_registration,
        monkeypatch,
        "private",
        "openai",
        late_change=late_change,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["private", "addressed_group"])
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
async def test_exact_direct_reconstruction_uses_original_sdk_without_group_impersonation(
    sources, event_factory, isolated_registration, monkeypatch, kind, protocol
):
    await test_direct_original_native_sdk_uses_one_claim_without_group_trigger(
        sources,
        event_factory,
        isolated_registration,
        monkeypatch,
        kind,
        protocol,
        reconstructed=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selection", ["enabled", "inactive", "excluded", "session_disabled"]
)
async def test_original_pipeline_direct_resume_uses_selected_llm_hook_without_handler_replay(
    sources, event_factory, isolated_registration, monkeypatch, selection
):
    from astrbot.core.pipeline.process_stage.method.star_request import (
        StarRequestSubStage,
    )
    from astrbot.core.pipeline.process_stage.stage import ProcessStage
    from astrbot.core.pipeline.scheduler import PipelineScheduler
    from astrbot.core.pipeline.waking_check.stage import WakingCheckStage

    context, event, plugin = await direct_host(sources, event_factory, monkeypatch)
    event.bot._wsr_api_clients = {"999": object()}
    platform = SimpleNamespace(bot=event.bot, meta=lambda: event.platform_meta)
    context.get_platform_inst = lambda identity: platform
    try:
        assert await plugin.services.hooks.admit_direct(event)
        identity = await plugin.services.hooks.input_journal.accept(event)
        restored = await plugin.services.hooks.input_journal.reconstruct(
            identity, platform
        )
        config = {
            "admins_id": [],
            "wake_prefix": ["/"],
            "platform_settings": {},
            "plugin_set": ["other"] if selection == "excluded" else ["*"],
            "provider_settings": {"enable": True},
        }
        context.get_config = lambda umo=None: config
        if selection == "inactive":
            star_map[type(plugin).__module__].activated = False
        elif selection == "session_disabled":
            async with sources[1].get_db() as session:
                session.add(
                    Preference(
                        scope="umo",
                        scope_id=str(event.unified_msg_origin),
                        key="session_plugin_config",
                        value={
                            "val": {
                                str(event.unified_msg_origin): {
                                    "disabled_plugins": ["astrbot_plugin_cat_companion"]
                                }
                            }
                        },
                    )
                )
                await session.commit()
        ctx = SimpleNamespace(
            astrbot_config=config, plugin_manager=SimpleNamespace(context=context)
        )
        wake = WakingCheckStage()
        wake.ctx = ctx
        wake.friend_message_needs_wake_prefix = False
        wake.ignore_bot_self_message = wake.ignore_at_all = (
            wake.disable_builtin_commands
        ) = False
        wake._umo_auto_name_recorder = SimpleNamespace(schedule=Mock())
        process = ProcessStage()
        process.ctx = ctx
        process.star_request_sub_stage = StarRequestSubStage()
        process.star_request_sub_stage.process = Mock(
            side_effect=AssertionError(
                "Recovered input repeated completed plugin handlers"
            )
        )
        native = []

        async def main(actual):
            native.append(actual)
            assert actual.get_extra("_companion_direct_admission") is not None
            assert actual.get_extra("_companion_group_admission") is None
            yield

        process.agent_sub_stage = SimpleNamespace(process=main)
        scheduler = PipelineScheduler.__new__(PipelineScheduler)
        scheduler.ctx, scheduler.stages = ctx, [wake, process]
        await scheduler.execute(restored)
        assert native == ([restored] if selection == "enabled" else [])
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("preparation", ["denied", "recalled", "fallback_recalled"])
async def test_native_media_rechecks_before_model_transport(
    sources, event_factory, isolated_registration, monkeypatch, streaming, preparation
):
    from astrbot.core.agent.hooks import BaseAgentRunHooks
    from astrbot.core.agent.message import TextPart
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.exceptions import NativeInputRecalled
    from astrbot.core.provider.entities import LLMResponse, ProviderRequest
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
    from astrbot.core.source_manager import SourceObservation
    from astrbot.core.source_native_media import NativeChatMedia, NativeMedia

    manager, database = sources
    context, event, plugin = await direct_host(sources, event_factory, monkeypatch)
    provider = ProviderOpenAIOfficial(
        {
            "id": "test",
            "model": "gemini-4-hydrogen",
            "key": ["test"],
            "api_base": "http://127.0.0.1:3425/v1",
            "modalities": ["text", "image", "video", "audio", "tool_use"],
        },
        {},
    )
    context.get_provider_by_id = lambda identity: (
        provider if identity == provider.provider_config["id"] else None
    )

    class MediaError(ValueError):
        status_code = 415

    retrying = preparation == "fallback_recalled"
    answer = LLMResponse(role="assistant", completion_text="answer")
    transport = AsyncMock(
        return_value=answer,
        side_effect=[MediaError("unsupported video"), answer] if retrying else None,
    )

    async def stream(**payload):
        yield await transport(**payload)

    provider.text_chat = transport
    provider.text_chat_stream = stream

    async def authorize():
        if preparation == "recalled":
            await manager.record(
                SourceObservation(manager._scope(event), "101", "revoke")
            )
            # Model media has its own check. This recall arrives after that
            # check's read and before the prepared payload is returned.
            return True
        return retrying

    fallback = AsyncMock(return_value=[{"type": "text", "text": "frame evidence"}])
    if retrying:
        history = context.companion.history
        provider_view = history.provider_view

        async def recall_after_history_snapshot(actual, messages, **kwargs):
            checked = await provider_view(actual, messages, **kwargs)
            if fallback.await_count:
                await manager.record(
                    SourceObservation(manager._scope(event), "101", "revoke")
                )
            return checked

        monkeypatch.setattr(history, "provider_view", recall_after_history_snapshot)

    marker = "[Read current source video]"
    req = ProviderRequest(
        prompt=event.get_message_str(),
        extra_user_content_parts=[TextPart(text=marker).mark_as_temp()],
        native_chat_media=NativeChatMedia(
            [
                NativeMedia(
                    marker,
                    {
                        "type": "video_url",
                        "video_url": {"url": "data:video/mp4;base64,AAAA"},
                    },
                    authorize,
                    fallback,
                )
            ]
        ),
    )
    runner = ToolLoopAgentRunner()
    journal = plugin.services.hooks.input_journal
    try:
        assert await journal.hooks.admit_direct(event)
        identity = await journal.accept(event)
        assert identity
        await plugin.prepare_reply(event, req)
        await runner.reset(
            provider=provider,
            request=req,
            run_context=ContextWrapper(
                context=SimpleNamespace(context=context, event=event)
            ),
            tool_executor=SimpleNamespace(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=streaming,
        )
        submission = journal.bind(event, runner)
        runner._host_input_submission = submission
        error = ValueError if preparation == "denied" else NativeInputRecalled
        try:
            with pytest.raises(error):
                _ = [result async for result in runner._iter_llm_responses()]
        finally:
            await submission.finish(runner)
        if retrying:
            transport.assert_awaited_once()
            fallback.assert_awaited_once()
        else:
            transport.assert_not_awaited()
            fallback.assert_not_awaited()
        domain = json.dumps(
            ["native_input", manager._scope(event)], separators=(",", ":")
        )
        async with database.get_db() as session:
            head = await session.get(
                CompanionHead, (domain, "accepted_input", identity)
            )
            row = await session.get(
                CompanionRevision, (domain, "accepted_input", identity, head.revision)
            )
        assert json.loads(row.payload)["state"] == (
            "unknown" if retrying else "accepted"
        )
    finally:
        await provider.terminate()
        await plugin.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("container", "codec", "mime"),
    [
        ("mp4", "mpeg4", "video/mp4"),
        ("mov", "mpeg4", "video/quicktime"),
        ("webm", "libvpx-vp9", "video/webm"),
    ],
)
async def test_native_qq_video_preserves_container_after_owned_file_renaming(
    sources, event_factory, tmp_path, container, codec, mime
):
    import base64
    import hashlib
    import shutil
    import subprocess

    from astrbot.core.message.components import Video
    from astrbot.core.source_images import SourceImages
    from astrbot.core.source_native_media import _native_block

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is required for a complete video fixture")
    original = tmp_path / f"qq.{container}"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=24x24:r=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=16000",
            "-t",
            "0.5",
            "-c:v",
            codec,
            "-c:a",
            "libopus" if container == "webm" else "aac",
            str(original),
        ],
        check=True,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    manager, _ = sources
    event = event_factory()
    event.message_obj.message = [Video(file=original.as_uri())]
    captured = manager.freeze(event)
    await manager.record(captured)
    images = SourceImages(manager, root=tmp_path / "owned")
    try:
        async with manager.bind(event):
            resource = await images.resource(
                event, captured.source_id, captured.revision, 0, kind="video"
            )
            assert resource.path.suffix == ".media"
            assert resource.media_type == "application/octet-stream"
            prepared = await _native_block(
                SimpleNamespace(images=images),
                event,
                captured.source_id,
                captured.revision,
                0,
                "video",
                1024 * 1024,
            )
        assert prepared is not None and prepared["type"] == "video_url"
        url = prepared["video_url"]["url"]
        header, body = url.split(",", 1)
        assert header == f"data:{mime};base64"
        assert hashlib.sha256(base64.b64decode(body)).hexdigest() == resource.sha256
    finally:
        await images.close()


def test_supports_native_media_gates_local_bridges_and_checks_modalities():
    from astrbot.core.source_native_media import supports_native_media

    def _prov(model, *, api_base="http://127.0.0.1:3425/v1", modalities=None, native_media=None):
        cfg = {"api_base": api_base}
        if modalities is not None:
            cfg["modalities"] = modalities
        if native_media is not None:
            cfg["native_media"] = native_media
        return SimpleNamespace(get_model=lambda: model, provider_config=cfg)

    assert not supports_native_media(_prov("agy-cli/gemini-4-hydrogen", modalities=["text", "image", "video", "audio"]))
    assert not supports_native_media(_prov("ai-studio/gemini-4-hydrogen", modalities=["text", "image", "video", "audio"]))
    assert not supports_native_media(_prov("gemini-web/gemini-2.5-pro", modalities=["text", "image", "video"]))
    video_only = _prov("gemini-2.5-pro", api_base="https://api.example.com/v1", modalities=["text", "image", "video"])
    assert supports_native_media(video_only)
    assert supports_native_media(video_only, kind="video")
    assert not supports_native_media(video_only, kind="record")
    audio_only = _prov("gpt-4o-audio-preview", api_base="https://api.openai.com/v1", modalities=["text", "audio"])
    assert supports_native_media(audio_only, kind="record")
    assert not supports_native_media(audio_only, kind="video")
    assert supports_native_media(_prov("custom-mm", api_base="https://api.example.com/v1", native_media=True))
