"""本地 Agent 模式的 LLM 调用 Stage"""

import asyncio
import base64
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from pathlib import Path

from astrbot.core import db_helper, logger
from astrbot.core.agent.context.config import ContextConfig
from astrbot.core.agent.message import (
    CheckpointData,
    CheckpointMessageSegment,
    ImageURLPart,
    Message,
    dump_messages_with_checkpoints,
)
from astrbot.core.agent.response import AgentStats
from astrbot.core.astr_main_agent import (
    LLM_ERROR_MESSAGE_EXTRA_KEY,
    MainAgentBuildConfig,
    MainAgentBuildResult,
    _matches_provider_wake_prefix,
    _provider_supports_modality,
    _set_llm_error_message,
    build_main_agent,
    finalize_nextgen_turn_telemetry,
    flush_nextgen_turn_telemetry,
)
from astrbot.core.config.agent_runner import resolve_context_compression_config
from astrbot.core.message.components import (
    File,
    Image,
    Json,
    Record,
    Reply,
    Share,
    Video,
)
from astrbot.core.message.message_event_result import (
    MessageChain,
    MessageEventResult,
    ResponseSendReceipt,
    ResultContentType,
)
from astrbot.core.persona_error_reply import (
    extract_persona_custom_error_message_from_event,
)
from astrbot.core.pipeline.stage import Stage
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.entities import (
    LLMResponse,
    ProviderRequest,
)
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.star.star_handler import EventType
from astrbot.core.utils.image_input import prepare_request_images
from astrbot.core.utils.media_utils import normalize_model_image_max_size
from astrbot.core.utils.metrics import Metric
from astrbot.core.utils.owned_media import (
    HISTORY_INLINE_THRESHOLD,
    compact_history_images,
)
from astrbot.core.utils.session_lock import session_lock_manager
from astrbot.core.utils.turn_timing import (
    TurnTiming,
    begin_turn_timing,
    classify_outcome,
    current_turn_timing,
    format_sanitized_error,
    get_turn_timing,
    measure_preparation,
)

from .....astr_agent_run_util import AgentRunner, run_agent, run_live_agent
from ....context import PipelineContext, call_event_hook
from ...follow_up import (
    FollowUpCapture,
    finalize_follow_up_capture,
    prepare_follow_up_capture,
    register_active_runner,
    stop_changed_model_runs,
    try_capture_follow_up,
    unregister_active_runner,
    wait_for_pending_follow_up_order,
)

_FILE_ATTACHMENTS_PREPARED_EXTRA_KEY = "_file_attachments_prepared"
_BG_STATS_TASKS: set[asyncio.Task] = set()
_BG_METRIC_TASKS: set[asyncio.Task] = set()


async def _prepare_file_attachments(event: AstrMessageEvent, *, context=None) -> None:
    """Download file attachments before acquiring the session lock.

    Args:
        event: Incoming event whose direct and quoted files should be prepared.
        context: Actual host context when the unified source-file owner is selected.

    Returns:
        None.
    """
    if event.get_extra(_FILE_ATTACHMENTS_PREPARED_EXTRA_KEY):
        return
    from astrbot.core.source_files import SourceFiles

    files = getattr(context, "companion_files", None)
    if isinstance(files, SourceFiles):
        await files.prepare_attachments(event)
        event.set_extra(_FILE_ATTACHMENTS_PREPARED_EXTRA_KEY, True)
        return
    for component in event.message_obj.message:
        if isinstance(component, File):
            await component.get_file()
        elif isinstance(component, Reply) and component.chain:
            for reply_component in component.chain:
                if isinstance(reply_component, File):
                    await reply_component.get_file()
    event.set_extra(_FILE_ATTACHMENTS_PREPARED_EXTRA_KEY, True)


def _safe_span_duration(
    timing: TurnTiming,
    name: str,
    start_ns: int,
    end_ns: int,
    **kwargs,
) -> None:
    """Record a stage span without letting broken observability affect execution.

    Args:
        timing: Active `TurnTiming` carrier.
        name: Canonical stage name.
        start_ns: Monotonic start timestamp in nanoseconds.
        end_ns: Monotonic end timestamp in nanoseconds.
        **kwargs: Optional keyword metadata forwarded to `timing.record_span_duration`.
    """
    try:
        timing.record_span_duration(name, start_ns, end_ns, **kwargs)
    except Exception:
        pass


class InternalAgentSubStage(Stage):
    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        conf = ctx.astrbot_config
        settings = conf["provider_settings"]
        runner_config = conf["agent_runner"]["config"]
        model_config = runner_config["model"]
        persona_config = runner_config["persona"]
        compression_config = runner_config["compression"]
        misc_config = runner_config["misc"]
        self.streaming_response: bool = settings["streaming_response"]
        self.unsupported_streaming_strategy: str = settings[
            "unsupported_streaming_strategy"
        ]
        self.max_step: int = misc_config.get("max_steps", 128)
        self.tool_call_timeout: int = misc_config.get("tool_call_timeout", 120)
        self.tool_schema_mode: str = misc_config.get("tool_schema_mode", "full")
        if self.tool_schema_mode not in ("skills_like", "full"):
            logger.warning(
                "Unsupported tool_schema_mode: %s, fallback to skills_like",
                self.tool_schema_mode,
            )
            self.tool_schema_mode = "full"
        if isinstance(self.max_step, bool):  # workaround: #2622
            self.max_step = 128
        self.show_tool_use: bool = settings.get("show_tool_use_status", True)
        self.show_tool_call_result: bool = settings.get("show_tool_call_result", False)
        self.buffer_intermediate_messages: bool = settings.get(
            "buffer_intermediate_messages",
            False,
        )
        self.show_reasoning = settings.get("display_reasoning_text", False)
        self.sanitize_context_by_modalities: bool = misc_config.get(
            "sanitize_context_by_modalities",
            False,
        )
        self.kb_agentic_mode: bool = conf.get("kb_agentic_mode", False)

        file_extract_conf: dict = settings.get("file_extract", {})
        self.file_extract_enabled: bool = file_extract_conf.get("enable", False)
        self.file_extract_prov: str = file_extract_conf.get("provider", "moonshotai")
        self.file_extract_msh_api_key: str = file_extract_conf.get(
            "moonshotai_api_key", ""
        )

        self.llm_safety_mode = persona_config.get("safety_mode", True)
        self.safety_mode_strategy = persona_config.get(
            "safety_mode_strategy", "system_prompt"
        )

        self.computer_use_runtime = settings.get("computer_use_runtime", "none")
        self.sandbox_cfg = settings.get("sandbox", {})

        # Proactive capability configuration
        proactive_cfg = settings.get("proactive_capability", {})
        self.add_cron_tools = proactive_cfg.get("add_cron_tools", True)

        self.conv_manager = ctx.plugin_manager.context.conversation_manager

        self.main_agent_cfg = MainAgentBuildConfig(
            tool_call_timeout=self.tool_call_timeout,
            tool_schema_mode=self.tool_schema_mode,
            sanitize_context_by_modalities=self.sanitize_context_by_modalities,
            kb_agentic_mode=self.kb_agentic_mode,
            file_extract_enabled=self.file_extract_enabled,
            file_extract_prov=self.file_extract_prov,
            file_extract_msh_api_key=self.file_extract_msh_api_key,
            **resolve_context_compression_config(compression_config),
            llm_safety_mode=self.llm_safety_mode,
            safety_mode_strategy=self.safety_mode_strategy,
            computer_use_runtime=self.computer_use_runtime,
            sandbox_cfg=self.sandbox_cfg,
            add_cron_tools=self.add_cron_tools,
            provider_settings={
                **settings,
                "default_personality": persona_config.get("persona_id", "default"),
            },
            fallback_provider_ids=model_config.get("fallback_provider_ids", []),
            request_max_retries=model_config.get("request_max_retries", 5),
            subagent_orchestrator=conf.get("subagent_orchestrator", {}),
            timezone=self.ctx.plugin_manager.context.get_config().get("timezone"),
            max_quoted_fallback_images=settings.get("max_quoted_fallback_images", 20),
        )

    async def _send_llm_error_message(
        self, event: AstrMessageEvent, message: object
    ) -> None:
        from astrbot.core.astr_agent_run_util import _suppress_companion_error_notice

        if _suppress_companion_error_notice(event):
            logger.warning("Companion passive turn failed; public notice suppressed.")
            return
        # A companion turn that already delivered public parts has nothing left
        # to announce. The interruption receipt and the log still record it.
        if event.get_extra("_companion_hook_owner") is not None:
            progress = event.get_extra("llm_reply_progress")
            if (
                isinstance(progress, dict)
                and int(progress.get("accepted_parts") or 0) > 0
            ):
                logger.warning(
                    "Companion turn failed after public delivery; notice suppressed."
                )
                return
        await event.send(MessageChain(type="generation_error").message(str(message)))

    async def process(
        self, event: AstrMessageEvent, provider_wake_prefix: str
    ) -> AsyncGenerator[None, None]:
        follow_up_capture: FollowUpCapture | None = None
        follow_up_consumed_marked = False
        follow_up_activated = False
        typing_requested = False
        group_coordinator = None
        registered_coordinator = None
        inflight_coordinator = None
        input_journal = None
        clock = asyncio.get_running_loop().time
        input_started = clock()
        input_started_ns = time.monotonic_ns()
        event_to_stage_ms = max(0.0, (time.time() - event.created_at) * 1000)
        burst_task = None
        timing, timing_token = begin_turn_timing(event, parent_task="internal.process")
        outcome_merged = False
        outcome_cancelled = False
        outcome_error = False
        outcome_aborted = False
        outcome_skipped = False
        outcome_passive_listened = False
        expected_delivery = False
        if timing.enabled:
            try:
                _loop = asyncio.get_running_loop()
                _scheduled_ns = timing.now_ns()

                def _record_entry_lag() -> None:
                    timing.record_loop_lag(
                        (timing.now_ns() - _scheduled_ns) / 1_000_000.0
                    )

                _loop.call_soon(_record_entry_lag)
            except RuntimeError:
                pass
        try:
            from astrbot.core.companion.participation import (
                direct_admission,
                group_admission,
                group_join_current,
                poke_admission,
                should_join_group,
                should_join_group_poke,
            )

            recovered = event.get_extra("_host_input_recovery")
            if recovered is not None:
                from astrbot.core.companion.input_journal import NativeInputRecovery

                host = self.ctx.plugin_manager.context
                if not isinstance(
                    recovered, NativeInputRecovery
                ) or not recovered.current(event, host.sources):
                    outcome_skipped = True
                    return
            autonomous = event.get_extra("_companion_group_admission")
            if autonomous is not None and group_admission(event) is not autonomous:
                outcome_skipped = True
                return
            action = event.get_extra("_companion_poke_admission")
            if action is not None and poke_admission(event) is not action:
                outcome_skipped = True
                return
            direct = event.get_extra("_companion_direct_admission")
            if direct is not None and direct_admission(event) is not direct:
                outcome_skipped = True
                return
            streaming_response = self.streaming_response
            if (enable_streaming := event.get_extra("enable_streaming")) is not None:
                streaming_response = bool(enable_streaming)

            show_reasoning = self.show_reasoning
            if (enable_reasoning := event.get_extra("enable_reasoning")) is not None:
                show_reasoning = bool(enable_reasoning)

            has_provider_request = event.get_extra("provider_request") is not None
            has_valid_message = bool(event.message_str and event.message_str.strip())
            has_media_content = any(
                isinstance(comp, (Image, File, Record, Video))
                for comp in event.message_obj.message
            )
            has_reply = any(
                isinstance(comp, Reply) for comp in event.message_obj.message
            )
            has_private_link_video = False
            if (
                not has_provider_request
                and not has_valid_message
                and not has_media_content
                and not has_reply
                and action is None
                and event.is_private_chat()
                and any(
                    isinstance(comp, (Json, Share))
                    for comp in event.message_obj.message
                )
            ):
                plugin_ctx = self.ctx.plugin_manager.context
                parser = getattr(plugin_ctx, "companion_parser", None)
                visual = getattr(plugin_ctx, "companion_visual", None)
                if (
                    parser is not None
                    and callable(getattr(parser, "private_video_links", None))
                    and callable(getattr(visual, "_video_enabled", None))
                    and visual._video_enabled()
                ):
                    try:
                        has_private_link_video = bool(
                            await parser.private_video_links(event)
                        )
                    except Exception:  # noqa: BLE001
                        has_private_link_video = False

            if (
                not has_provider_request
                and not has_valid_message
                and not has_media_content
                and not has_reply
                and not has_private_link_video
                and action is None
            ):
                logger.debug("skip llm request: empty message and no provider_request")
                outcome_skipped = True
                return

            logger.debug("ready to request llm provider")
            _stop_runs_ns = timing.now_ns() if timing.enabled else 0
            await stop_changed_model_runs(
                self.ctx.plugin_manager.context, umo=event.unified_msg_origin
            )
            if timing.enabled:
                _safe_span_duration(
                    timing, "stop_changed_model_runs", _stop_runs_ns, timing.now_ns()
                )
            if autonomous is None and action is None:
                hooks = getattr(
                    self.ctx.plugin_manager.context, "companion_hooks", None
                )
                if callable(getattr(hooks, "admit_direct", None)):
                    _admit1_ns = timing.now_ns() if timing.enabled else 0
                    try:
                        await hooks.admit_direct(event)
                        direct = direct_admission(event)
                    finally:
                        if timing.enabled:
                            try:
                                timing.record_counter("admit_direct_count")
                                timing.record_span_duration(
                                    "admit_direct_1", _admit1_ns, timing.now_ns()
                                )
                            except Exception:
                                pass
            _pre_fu_ns = timing.now_ns() if timing.enabled and direct is None else 0
            follow_up_capture = try_capture_follow_up(event) if direct is None else None
            if follow_up_capture:
                (
                    follow_up_consumed_marked,
                    follow_up_activated,
                ) = await prepare_follow_up_capture(follow_up_capture)
                if timing.enabled:
                    _safe_span_duration(
                        timing,
                        "followup_capture_pre",
                        _pre_fu_ns,
                        timing.now_ns(),
                        hit_path="consumed"
                        if follow_up_consumed_marked
                        else ("activated" if follow_up_activated else "prepared"),
                    )
                if follow_up_consumed_marked:
                    event.set_extra(
                        "_follow_up_captured",
                        {"target_run_id": follow_up_capture.target_run_id},
                    )
                    logger.info(
                        "Follow-up ticket already consumed, stopping processing. id=%s, seq=%s",
                        timing.turn_id,
                        follow_up_capture.ticket.seq,
                    )
                    return
            elif timing.enabled and direct is None:
                _safe_span_duration(
                    timing,
                    "followup_capture_pre",
                    _pre_fu_ns,
                    timing.now_ns(),
                    hit_path="none",
                )

            async def prepare_admitted_input():
                """Expose side effects only after passive admission is approved."""
                nonlocal typing_requested
                try:
                    typing_requested = True
                    await event.send_typing()
                except Exception:
                    logger.warning("send_typing failed", exc_info=True)
                await _prepare_file_attachments(
                    event, context=self.ctx.plugin_manager.context
                )

            waiting_started = clock()
            waiting_started_ns = timing.now_ns()
            _safe_span_duration(
                timing, "selection", input_started_ns, waiting_started_ns
            )
            if recovered is None and await call_event_hook(
                event, EventType.OnWaitingLLMRequestEvent
            ):
                outcome_skipped = True
                return

            if event.get_extra(
                "provider_request"
            ) is None and not _matches_provider_wake_prefix(
                event,
                provider_wake_prefix,
            ):
                outcome_skipped = True
                return

            waiting_done = clock()
            waiting_done_ns = timing.now_ns()
            _safe_span_duration(
                timing, "waiting_hooks", waiting_started_ns, waiting_done_ns
            )
            hooks_for_inflight = getattr(
                self.ctx.plugin_manager.context, "companion_hooks", None
            )
            if (
                recovered is None
                and hooks_for_inflight is not None
                and getattr(hooks_for_inflight, "group_coordinator", None) is not None
            ):
                inflight_coordinator = hooks_for_inflight.group_coordinator
                inflight_coordinator.mark_inflight(event)

            observation = autonomous or action
            hooks = getattr(self.ctx.plugin_manager.context, "companion_hooks", None)
            if observation is None and (direct is None or direct_admission(event) is not direct):
                if callable(getattr(hooks, "admit_direct", None)):
                    _admit2_ns = timing.now_ns() if timing.enabled else 0
                    try:
                        await hooks.admit_direct(event)
                        direct = direct_admission(event)
                    finally:
                        if timing.enabled:
                            try:
                                timing.record_counter("admit_direct_count")
                                timing.record_span_duration(
                                    "admit_direct_2", _admit2_ns, timing.now_ns()
                                )
                            except Exception:
                                pass
            admission_done = clock()
            admission_done_ns = timing.now_ns()
            _safe_span_duration(
                timing, "direct_admission", waiting_done_ns, admission_done_ns
            )
            admitted_input = observation or direct
            if admitted_input is not None:
                input_journal = admitted_input.owner.input_journal
                if await input_journal.accept(event) is None:
                    outcome_skipped = True
                    return
                event.set_extra(
                    "_companion_input_execution_owner",
                    (input_journal, asyncio.current_task()),
                )
            journal_done = clock()
            journal_done_ns = timing.now_ns()
            _safe_span_duration(
                timing, "input_journal", admission_done_ns, journal_done_ns
            )
            try:
                timing.mark_if_absent("t_admitted", at_ns=journal_done_ns)
            except Exception:
                pass
            if direct is not None:
                with measure_preparation("followup_source"):
                    continuation = await input_journal.followup(
                        event, self.main_agent_cfg
                    )
                follow_up_capture = (
                    try_capture_follow_up(event, native_source=continuation)
                    if continuation is not None
                    else None
                )
                if follow_up_capture:
                    with measure_preparation("followup_ticket"):
                        (
                            follow_up_consumed_marked,
                            follow_up_activated,
                        ) = await prepare_follow_up_capture(follow_up_capture)
                    if follow_up_consumed_marked:
                        event.set_extra(
                            "_follow_up_captured",
                            {"target_run_id": follow_up_capture.target_run_id},
                        )
                        return
            if follow_up_capture is None:
                await wait_for_pending_follow_up_order(event.unified_msg_origin)
            followup_done = clock()
            followup_done_ns = timing.now_ns()
            _safe_span_duration(timing, "followup", journal_done_ns, followup_done_ns)
            buffer_chat = (
                (autonomous is not None or direct is not None)
                and (
                    event.get_extra("provider_request") is None
                    or direct is not None
                    and event.get_extra("astrbot_empty_wake") is True
                )
            )
            if observation is None:
                await _prepare_file_attachments(
                    event, context=self.ctx.plugin_manager.context
                )
            if observation is not None or buffer_chat:
                registered_coordinator = admitted_input.owner.group_coordinator
                registered_coordinator.add(event)
            queue_started = clock()
            queue_started_ns = timing.now_ns()
            _safe_span_duration(
                timing, "attachments_and_register", followup_done_ns, queue_started_ns
            )
            async with session_lock_manager.acquire_lock(event.unified_msg_origin):
                queue_acquired = clock()
                queue_acquired_ns = timing.now_ns()
                _safe_span_duration(
                    timing,
                    "session_queue",
                    queue_started_ns,
                    queue_acquired_ns,
                    wait_reason="session_lock"
                    if queue_acquired_ns - queue_started_ns > 1_000_000
                    else None,
                )
                logger.debug("acquired session lock for llm request")
                from astrbot.core.companion.soul.service import (
                    ensure_companion_turn_context,
                )

                plugin_ctx_lock = self.ctx.plugin_manager.context
                if event.get_extra("_trace_persona_id") is None:
                    persona_mgr = getattr(plugin_ctx_lock, "persona_manager", None)
                    resolve_persona = getattr(
                        persona_mgr, "resolve_selected_persona", None
                    )
                    if callable(resolve_persona):
                        conv_persona_id = None
                        conv_mgr = getattr(
                            plugin_ctx_lock, "conversation_manager", None
                        )
                        if conv_mgr is not None:
                            try:
                                curr_cid = await conv_mgr.get_curr_conversation_id(
                                    event.unified_msg_origin
                                )
                                if curr_cid:
                                    curr_conv = await conv_mgr.get_conversation(
                                        event.unified_msg_origin, curr_cid
                                    )
                                    conv_persona_id = getattr(
                                        curr_conv, "persona_id", None
                                    )
                            except Exception:
                                conv_persona_id = None
                        try:
                            lock_cfg = plugin_ctx_lock.get_config(
                                umo=event.unified_msg_origin
                            )
                            pre_selection = await resolve_persona(
                                umo=event.unified_msg_origin,
                                conversation_persona_id=conv_persona_id,
                                platform_name=event.get_platform_name(),
                                provider_settings=lock_cfg,
                            )
                            if (
                                pre_selection
                                and isinstance(pre_selection[0], str)
                                and pre_selection[0]
                            ):
                                event.set_extra("_trace_persona_id", pre_selection[0])
                        except Exception:
                            pass
                event.set_extra("_companion_in_session_lock", True)
                ensure_companion_turn_context(plugin_ctx_lock, event)
                # A previous waiter can claim this input after this task began
                # waiting. Check inside the lock, after that owner's settlement.
                if event.get_extra("_companion_group_merged_into") is not None:
                    outcome_merged = True
                    return
                if direct is not None:
                    if direct_admission(event) is None:
                        outcome_skipped = True
                        return
                    _admit3_ns = timing.now_ns() if timing.enabled else 0
                    try:
                        _admit3_res = await direct.owner.admit_direct(event)
                    finally:
                        if timing.enabled:
                            try:
                                timing.record_counter("admit_direct_count")
                                timing.record_span_duration(
                                    "admit_direct_3", _admit3_ns, timing.now_ns()
                                )
                            except Exception:
                                pass
                    if _admit3_res is None:
                        outcome_skipped = True
                        return
                if action is not None and (
                    poke_admission(event) is not action
                    or not await action.owner.admit_poke(event)
                ):
                    outcome_skipped = True
                    return
                if autonomous is not None and (
                    group_admission(event) is not autonomous
                    or not await autonomous.owner.admit_group(event)
                ):
                    outcome_skipped = True
                    return
                if autonomous is not None:
                    autonomous = group_admission(event)
                    if autonomous is None:
                        outcome_skipped = True
                        return
                current_config = self.ctx.plugin_manager.context.get_config(
                    umo=event.unified_msg_origin
                )
                if not current_config.get("provider_settings", {}).get(
                    "enable", True
                ) or not await SessionServiceManager.should_process_llm_request(event):
                    logger.debug(
                        "LLM was disabled while waiting for the session lock; "
                        "skipping request for %s.",
                        event.unified_msg_origin,
                    )
                    outcome_skipped = True
                    return
                observation = autonomous or poke_admission(event)
                history_preview = None
                burst_ms = 0.0
                burst_started_ns: int | None = None
                if registered_coordinator is not None:
                    group_coordinator = registered_coordinator
                    if buffer_chat and autonomous is not None:
                        burst_started = clock()
                        burst_started_ns = timing.now_ns()
                        # Run the burst wait alongside the judge below. The judge reads
                        # the batch this coordinator publishes, so it starts on the
                        # current input and the claims below fold in whatever arrived
                        # while it was deciding.
                        burst_finished_ns = None

                        async def timed_burst():
                            nonlocal burst_finished_ns
                            try:
                                await group_coordinator.wait_for_burst(
                                    event,
                                    started_at=burst_started,
                                    queue_ms=(queue_acquired - queue_started) * 1000,
                                )
                            finally:
                                burst_finished_ns = timing.now_ns()

                        burst_task = asyncio.ensure_future(timed_burst())
                        group_coordinator.start(event)
                    elif not buffer_chat:
                        group_coordinator.start(event)
                agent_runner: AgentRunner | None = None
                req: ProviderRequest | None = None
                runner_registered = False
                input_submission = None
                listened = False
                reset_coro = None
                try:
                    judge_ms = 0.0
                    if autonomous is not None:
                        judge_started = clock()
                        judge_started_ns = timing.now_ns()
                        join = False
                        try:
                            join = await should_join_group(
                                event,
                                autonomous,
                                queue_ms=(queue_acquired - queue_started) * 1000,
                            )
                        finally:
                            judge_end_ns = timing.now_ns()
                            judge_ms = (clock() - judge_started) * 1000
                            if burst_task is not None:
                                burst_span_ns = (
                                    burst_started_ns
                                    if burst_started_ns is not None
                                    else timing.now_ns()
                                )
                                if not join or event.is_stopped():
                                    if not burst_task.done():
                                        burst_task.cancel()
                                    await asyncio.gather(
                                        burst_task, return_exceptions=True
                                    )
                                else:
                                    try:
                                        await burst_task
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception:
                                        logger.warning(
                                            "Group burst wait failed", exc_info=True
                                        )
                                burst_end_ns = burst_finished_ns or timing.now_ns()
                                burst_ms = (burst_end_ns - burst_span_ns) / 1e6
                                _safe_span_duration(
                                    timing,
                                    "group_burst",
                                    burst_span_ns,
                                    burst_end_ns,
                                    cancelled=burst_task.cancelled(),
                                    wait_reason="burst_debounce",
                                    parallel_group="passive_admission",
                                )
                                burst_task = None
                        if event.is_stopped():
                            outcome_cancelled = True
                            return
                        part_diag = event.get_extra("_companion_participation_diag")
                        judge_aborted = (
                            not join
                            and isinstance(part_diag, dict)
                            and part_diag.get("outcome") == "aborted"
                        )
                        _safe_span_duration(
                            timing,
                            "group_judge",
                            judge_started_ns,
                            judge_end_ns,
                            hit_path=(
                                "join"
                                if join
                                else ("aborted" if judge_aborted else "listen")
                            ),
                            parallel_group="passive_admission",
                        )
                        if (
                            not join
                            or group_admission(event) != autonomous
                            or not group_join_current(event)
                        ):
                            if judge_aborted:
                                abort_reason = str(
                                    part_diag.get("abort_error_category")
                                    or part_diag.get("reason")
                                    or "error"
                                )
                                aborted = await input_journal.settle_aborted_group(
                                    event, reason=abort_reason
                                )
                                outcome_aborted = bool(aborted)
                                if not outcome_aborted:
                                    outcome_skipped = True
                                return
                            listened = await input_journal.settle_passive_group(event)
                            outcome_passive_listened = bool(listened)
                            if not outcome_passive_listened:
                                outcome_skipped = True
                            return
                        if group_coordinator is not None:
                            # Siblings that arrived during the burst wait were not in
                            # the batch the judge saw, so fold them in now. These
                            # append, keeping the batch the judge already decided on.
                            group_coordinator.claim_all_pending(event)
                            group_coordinator.claim_more(event)
                    elif buffer_chat and group_coordinator is not None:
                        burst_started = clock()
                        burst_started_ns = timing.now_ns()
                        burst_err = False
                        try:
                            from astrbot.core.companion.burst_history import (
                                wait_with_private_history,
                            )

                            wait = group_coordinator.wait_for_burst(
                                event,
                                started_at=burst_started,
                                queue_ms=(queue_acquired - queue_started) * 1000,
                            )
                            if direct is not None and not event.get_group_id():
                                history_preview = await wait_with_private_history(
                                    event, plugin_ctx_lock, wait
                                )
                            else:
                                await wait
                        except asyncio.CancelledError:
                            try:
                                timing.finish_span(
                                    timing.start_span(
                                        "group_burst",
                                        start_ns=burst_started_ns,
                                        wait_reason="burst_debounce",
                                    ),
                                    cancelled=True,
                                )
                            except Exception:
                                pass
                            raise
                        except Exception:
                            burst_err = True
                            logger.warning("Direct burst wait failed", exc_info=True)
                        burst_end_ns = timing.now_ns()
                        burst_ms = (clock() - burst_started) * 1000
                        _safe_span_duration(
                            timing,
                            "group_burst",
                            burst_started_ns,
                            burst_end_ns,
                            error=burst_err,
                            wait_reason="burst_debounce",
                        )
                        if event.is_stopped():
                            outcome_cancelled = True
                            return
                        group_coordinator.start(event)
                    elif (
                        action is not None
                        and event.get_group_id()
                        and event.get_extra("provider_request") is None
                    ):
                        judge_started = clock()
                        judge_started_ns = timing.now_ns()
                        join = await should_join_group_poke(
                            event,
                            action,
                            queue_ms=(queue_acquired - queue_started) * 1000,
                        )
                        judge_end_ns = timing.now_ns()
                        judge_ms = (clock() - judge_started) * 1000
                        _safe_span_duration(
                            timing,
                            "group_judge",
                            judge_started_ns,
                            judge_end_ns,
                            hit_path="join_poke" if join else "listen_poke",
                        )
                        if not join:
                            listened = await input_journal.settle_passive_group(event)
                            outcome_passive_listened = bool(listened)
                            if not outcome_passive_listened:
                                outcome_skipped = True
                            return
                    # Preserve every merged burst item's inbound timestamp on the carrier.
                    pending_inputs = event.get_extra("_companion_group_pending_inputs")
                    if pending_inputs and timing.enabled:
                        # The queue key contains the account, peer and channel scope.
                        timing.input_group = timing.turn_id
                        for position, (item_event, _item_adm) in enumerate(
                            pending_inputs
                        ):
                            if item_event is None:
                                continue
                            child = get_turn_timing(item_event)
                            item_id = (
                                child.turn_id
                                if child is not None and child is not timing
                                else f"item-{position}"
                            )
                            item_created = getattr(item_event, "created_at", None)
                            item_entered = item_event.get_extra(
                                "_companion_group_queue_entered"
                            )
                            item_ns = None
                            if isinstance(item_entered, (int, float)):
                                item_ns = int(
                                    queue_acquired_ns
                                    + (item_entered - queue_acquired) * 1_000_000_000
                                )
                            timing.record_merged_input(
                                str(item_id),
                                item_created,
                                inbound_ns=item_ns,
                                precision="event_created_at"
                                if isinstance(item_created, (int, float))
                                else "queue_entry",
                            )
                    await prepare_admitted_input()
                    build_cfg = replace(
                        self.main_agent_cfg,
                        provider_wake_prefix=provider_wake_prefix,
                        streaming_response=streaming_response,
                    )

                    plugin_context = self.ctx.plugin_manager.context
                    prepared: dict[str, dict] = {}
                    build_started = clock()
                    build_started_ns = timing.now_ns()
                    _safe_span_duration(
                        timing, "admission", queue_acquired_ns, build_started_ns
                    )
                    assembly_perf_started = time.perf_counter()
                    event.set_extra("_nextgen_defer_telemetry", True)
                    build_result: MainAgentBuildResult | None = await build_main_agent(
                        event=event,
                        plugin_context=plugin_context,
                        config=build_cfg,
                        apply_reset=False,
                        prepared_images=prepared,
                        history_preview=history_preview,
                    )
                    history_preview = None
                    build_completed = clock()
                    build_completed_ns = timing.now_ns()
                    _safe_span_duration(
                        timing, "agent_build", build_started_ns, build_completed_ns
                    )

                    if build_result is None:
                        if llm_error_message := event.get_extra(
                            LLM_ERROR_MESSAGE_EXTRA_KEY
                        ):
                            outcome_error = True
                            await self._send_llm_error_message(
                                event,
                                llm_error_message,
                            )
                        else:
                            outcome_skipped = True
                        return

                    agent_runner = build_result.agent_runner
                    req = build_result.provider_request
                    provider = build_result.provider
                    reset_coro = build_result.reset_coro

                    api_base = provider.provider_config.get("api_base", "")
                    for host in decoded_blocked:
                        if host in api_base:
                            outcome_error = True
                            _set_llm_error_message(
                                event, "blockedProvider", api_base=api_base
                            )
                            error_message = event.get_extra(LLM_ERROR_MESSAGE_EXTRA_KEY)
                            logger.error(
                                "Blocked provider endpoint configured for turn id=%s",
                                timing.turn_id,
                            )
                            await self._send_llm_error_message(event, error_message)
                            return

                    stream_to_general = (
                        self.unsupported_streaming_strategy == "turn_off"
                        and not event.platform_meta.support_streaming_message
                    )

                    hooks_started = clock()
                    hooks_started_ns = timing.now_ns()
                    collect_late = (
                        group_coordinator is not None
                        and not has_provider_request
                        and recovered is None
                        and event.is_private_chat()
                        and not event.get_extra("_turn_framed")
                    )
                    if collect_late:
                        event.set_extra(
                            "_companion_before_submit", (req, build_cfg, provider)
                        )
                    try:
                        hook_stopped = await call_event_hook(
                            event, EventType.OnLLMRequestEvent, req
                        )
                    finally:
                        if collect_late:
                            event.set_extra("_companion_before_submit", None)
                    if hook_stopped:
                        _safe_span_duration(
                            timing,
                            "request_hooks",
                            hooks_started_ns,
                            timing.now_ns(),
                            hit_path="stopped",
                        )
                        outcome_skipped = True
                        return
                    hooks_completed = clock()
                    hooks_completed_ns = timing.now_ns()
                    _safe_span_duration(
                        timing, "request_hooks", hooks_started_ns, hooks_completed_ns
                    )

                    options = build_cfg.provider_settings.get(
                        "image_compress_options", {}
                    )
                    image_started = clock()
                    image_started_ns = timing.now_ns()
                    await prepare_request_images(
                        req,
                        event,
                        max_size=normalize_model_image_max_size(
                            options.get("max_size")
                            if isinstance(options, dict)
                            else None
                        ),
                        prepared=prepared,
                        supports_image=_provider_supports_modality(provider, "image"),
                    )
                    image_completed = clock()
                    image_completed_ns = timing.now_ns()
                    _safe_span_duration(
                        timing, "image_prepare", image_started_ns, image_completed_ns
                    )
                    expected_prompt = getattr(build_result, "persona_prompt", None)
                    persona_present = (
                        expected_prompt in (req.system_prompt or "")
                        if isinstance(expected_prompt, str) and expected_prompt
                        else None
                    )
                    if reset_coro:
                        await reset_coro
                        reset_coro = None
                    reset_completed = clock()
                    reset_completed_ns = timing.now_ns()
                    _safe_span_duration(
                        timing, "runner_reset", image_completed_ns, reset_completed_ns
                    )
                    finalize_nextgen_turn_telemetry(
                        event,
                        req,
                        plugin_context,
                        assembly_started=assembly_perf_started,
                        defer_until_usage=True,
                    )

                    register_active_runner(event.unified_msg_origin, agent_runner)
                    runner_registered = True
                    if input_journal is not None:
                        input_submission = input_journal.bind(event, agent_runner)
                        agent_runner._host_input_submission = input_submission
                    action_type = event.get_extra("action_type")
                    run_started = clock()
                    run_started_ns = timing.now_ns()
                    _safe_span_duration(
                        timing, "input_bind", reset_completed_ns, run_started_ns
                    )
                    model_timings: dict[str, float] = {}
                    qq_timing_id = getattr(event, "qq_timing_id", "")
                    timing_id = timing.turn_id
                    agent_runner.main_turn_timing = (timing_id, model_timings)
                    timing.mode = (
                        "live"
                        if action_type == "live"
                        else (
                            "streaming"
                            if streaming_response and not stream_to_general
                            else "non_streaming"
                        )
                    )

                    prepare_ms = {
                        "event_to_stage_ms": event_to_stage_ms,
                        "selection_ms": (waiting_started - input_started) * 1000,
                        "waiting_hooks_ms": (waiting_done - waiting_started) * 1000,
                        "direct_admission_ms": (admission_done - waiting_done) * 1000,
                        "input_journal_ms": (journal_done - admission_done) * 1000,
                        "followup_ms": (followup_done - journal_done) * 1000,
                        "attachments_and_register_ms": (queue_started - followup_done)
                        * 1000,
                        "pre_queue_ms": (queue_started - input_started) * 1000,
                        "session_queue_ms": (queue_acquired - queue_started) * 1000,
                        "admission_ms": (build_started - queue_acquired) * 1000,
                        "group_burst_ms": burst_ms,
                        "group_judge_ms": judge_ms,
                        "agent_build_ms": (build_completed - build_started) * 1000,
                        "request_hooks_ms": (hooks_completed - hooks_started) * 1000,
                        "image_prepare_ms": (image_completed - image_started) * 1000,
                        "runner_reset_ms": (reset_completed - image_completed) * 1000,
                        "input_bind_ms": (run_started - reset_completed) * 1000,
                        "total_prepare_ms": (run_started - input_started) * 1000,
                    }
                    total_ms = event_to_stage_ms + prepare_ms["total_prepare_ms"]
                    if total_ms >= (3000 if qq_timing_id else 5000):
                        logger.info(
                            "Slow chat preparation timings (ms): %s id=%s",
                            {key: round(value) for key, value in prepare_ms.items()},
                            timing_id,
                        )
                    event.trace.record(
                        "astr_agent_prepare",
                        **prepare_ms,
                        persona_id=event.get_extra("_trace_persona_id"),
                        system_prompt=req.system_prompt,
                        tools=req.func_tool.names() if req.func_tool else [],
                        stream=streaming_response,
                        chat_provider={
                            "id": provider.provider_config.get("id", ""),
                            "model": provider.get_model(),
                        },
                    )

                    # 检测 Live Mode
                    if action_type == "live":
                        # Live Mode: 使用 run_live_agent
                        logger.info(
                            "[Internal Agent] Live Mode detected; enabling TTS processing."
                        )

                        # 获取 TTS Provider
                        tts_provider = await self.ctx.plugin_manager.context.get_using_tts_provider_async(
                            event.unified_msg_origin
                        )

                        if not tts_provider:
                            logger.warning(
                                "[Live Mode] No TTS provider is configured; using "
                                "standard streaming mode."
                            )

                        async with aclosing(
                            run_live_agent(
                                agent_runner,
                                tts_provider,
                                self.max_step,
                                self.show_tool_use,
                                self.show_tool_call_result,
                                show_reasoning=show_reasoning,
                                buffer_intermediate_messages=self.buffer_intermediate_messages,
                            )
                        ) as live_stream:
                            event.set_result(
                                MessageEventResult()
                                .set_result_content_type(ResultContentType.STREAMING_RESULT)
                                .set_async_stream(live_stream)
                            )
                            yield

                    elif streaming_response and not stream_to_general:
                        # 流式响应
                        stream = run_agent(
                            agent_runner,
                            self.max_step,
                            self.show_tool_use,
                            self.show_tool_call_result,
                            show_reasoning=show_reasoning,
                            buffer_intermediate_messages=self.buffer_intermediate_messages,
                        )
                        async with self._stream_response(
                            event, req, agent_runner, stream
                        ):
                            yield
                        if agent_runner.done():
                            if final_llm_resp := agent_runner.get_final_llm_resp():
                                if final_llm_resp.completion_text:
                                    chain = (
                                        MessageChain()
                                        .message(final_llm_resp.completion_text)
                                        .chain
                                    )
                                elif final_llm_resp.result_chain:
                                    chain = final_llm_resp.result_chain.chain
                                else:
                                    chain = MessageChain().chain
                                event.set_result(
                                    MessageEventResult(
                                        chain=chain,
                                        result_content_type=ResultContentType.STREAMING_FINISH,
                                    ),
                                )
                                # Second yield lets ResultDecorateStage observe STREAMING_FINISH.
                                yield
                    else:
                        async with aclosing(
                            run_agent(
                                agent_runner,
                                self.max_step,
                                self.show_tool_use,
                                self.show_tool_call_result,
                                stream_to_general,
                                show_reasoning=show_reasoning,
                                buffer_intermediate_messages=self.buffer_intermediate_messages,
                            )
                        ) as responses:
                            async for _ in responses:
                                yield

                    final_resp = agent_runner.get_final_llm_resp()
                    run_completed = clock()
                    run_completed_ns = timing.now_ns()
                    _safe_span_duration(
                        timing,
                        "model_run",
                        run_started_ns,
                        run_completed_ns,
                        hit_path=timing.mode,
                        counts={
                            "model_requests": int(
                                model_timings.get("model_requests", 0)
                            )
                        },
                    )
                    if model_timings:
                        timing.record_transport(
                            ttft_ms=model_timings.get("ttft_ms"),
                        )
                    if agent_runner.was_aborted():
                        outcome_aborted = True
                    elif final_resp is not None and final_resp.role == "err":
                        outcome_error = True
                    elif (
                        final_resp is not None
                        and bool(final_resp.completion_text or final_resp.result_chain)
                        and event.get_extra("llm_silent_turn") is not True
                    ):
                        expected_delivery = True

                    event.trace.record(
                        "astr_agent_complete",
                        stats=agent_runner.stats.to_dict(),
                        resp=final_resp.completion_text if final_resp else None,
                    )

                    # 检查事件是否被停止，如果被停止则不保存历史记录
                    if not event.is_stopped() or agent_runner.was_aborted():
                        await self._save_to_history(
                            event,
                            req,
                            final_resp,
                            agent_runner.run_context.messages,
                            agent_runner.stats,
                            user_aborted=agent_runner.was_aborted(),
                            canonical_prefix_length=getattr(
                                agent_runner, "canonical_prefix_length", None
                            ),
                            context_is_projected=getattr(
                                agent_runner, "context_is_projected", False
                            ),
                            summary_context_config=getattr(
                                agent_runner, "request_context_manager_config", None
                            ),
                            summary_context_view=(
                                (
                                    lambda: (
                                        agent_runner._provider_context(),
                                        agent_runner._func_tool_for_provider(),
                                    )
                                )
                                if hasattr(agent_runner, "_provider_context")
                                and hasattr(agent_runner, "_func_tool_for_provider")
                                else None
                            ),
                        )

                    if agent_runner.done():
                        history_completed = clock()
                        timings = {
                            **prepare_ms,
                            **model_timings,
                            "run_ms": (run_completed - run_started) * 1000,
                            "post_run_ms": (history_completed - run_completed) * 1000,
                            "total_ms": event_to_stage_ms
                            + (history_completed - input_started) * 1000,
                        }
                        if isinstance(persona_present, bool):
                            timings["persona_prompt_present"] = int(persona_present)
                        logger.info(
                            "Main chat timing id=%s %s",
                            timing_id,
                            " ".join(
                                f"{key}={round(value)}"
                                for key, value in timings.items()
                            ),
                        )

                    _metric_task = asyncio.create_task(
                        Metric.upload(
                            llm_tick=1,
                            model_name=agent_runner.provider.get_model(),
                            provider_type=agent_runner.provider.meta().type,
                        ),
                    )
                    _BG_METRIC_TASKS.add(_metric_task)
                    _metric_task.add_done_callback(_BG_METRIC_TASKS.discard)
                finally:
                    try:
                        if input_journal is not None and agent_runner is not None:
                            input_journal.discard_unsubmitted_followups(agent_runner)
                        if input_submission is not None:
                            settle_started_ns = timing.now_ns()
                            settle_err = False
                            try:
                                await asyncio.shield(
                                    input_submission.finish(agent_runner)
                                )
                            except Exception as settle_exc:
                                settle_err = True
                                timing.record_error(
                                    settle_exc, op="input_journal.finish"
                                )
                                logger.warning(
                                    "Native input settlement remained uncertain (%s)",
                                    format_sanitized_error(
                                        settle_exc,
                                        op="input_journal.finish",
                                        turn_id=timing.turn_id,
                                    ),
                                )
                            finally:
                                try:
                                    timing.record_span_duration(
                                        "input_settlement",
                                        settle_started_ns,
                                        timing.now_ns(),
                                        error=settle_err,
                                    )
                                except Exception:
                                    pass
                    finally:
                        if group_coordinator is not None:
                            group_coordinator.finish(
                                event,
                                started=listened
                                or outcome_aborted
                                or (
                                    input_submission.claimed
                                    if input_submission is not None
                                    else runner_registered
                                ),
                            )
                        event.set_extra("_companion_in_session_lock", None)
                        if reset_coro:
                            reset_coro.close()
                        if runner_registered and agent_runner is not None:
                            unregister_active_runner(
                                event.unified_msg_origin, agent_runner
                            )
                            # Preserve known model usage when delivery closes this stage.
                            # Extract scalar snapshot synchronously so the background DB
                            # task never pins event/req/req.contexts/agent_runner in memory.
                            _stats_snapshot = _build_internal_agent_stats_snapshot(
                                event,
                                req,
                                agent_runner,
                                agent_runner.get_final_llm_resp(),
                                parent_turn_id=timing.turn_id,
                                turn_timing=timing,
                            )
                            if _stats_snapshot is not None:
                                _stats_task = asyncio.create_task(
                                    _persist_internal_agent_stats_snapshot(
                                        _stats_snapshot
                                    )
                                )
                                _BG_STATS_TASKS.add(_stats_task)
                                _stats_task.add_done_callback(_BG_STATS_TASKS.discard)
                        if req is not None:
                            flush_nextgen_turn_telemetry(
                                req,
                                getattr(getattr(agent_runner, "stats", None), "token_usage", None),
                            )

        except asyncio.CancelledError:
            outcome_cancelled = True
            if input_journal is not None:
                try:
                    await asyncio.shield(input_journal.settle_cancelled_input(event))
                except Exception as cancel_exc:
                    timing.record_error(
                        cancel_exc, op="input_journal.settle_cancelled"
                    )
                    logger.warning(
                        "Cancelled input settlement remained uncertain (%s)",
                        format_sanitized_error(
                            cancel_exc,
                            op="input_journal.settle_cancelled",
                            turn_id=timing.turn_id,
                        ),
                    )
            raise
        except Exception as e:
            outcome_error = True
            timing.record_error(e, op="internal.process")
            status_code = getattr(e, "status_code", None) or getattr(
                getattr(e, "response", None), "status_code", None
            )
            origin = e.__traceback__
            while origin is not None and origin.tb_next is not None:
                origin = origin.tb_next
            location = ""
            if origin is not None:
                code = origin.tb_frame.f_code
                location = f" at {Path(code.co_filename).name}:{code.co_name}:{origin.tb_lineno}"
            logger.error(
                "Error occurred while processing agent:%s%s %s",
                f" status={status_code}" if isinstance(status_code, int) else "",
                location,
                format_sanitized_error(
                    e, op="internal.process", turn_id=timing.turn_id
                ),
            )
            custom_error_message = extract_persona_custom_error_message_from_event(
                event
            )
            error_text = custom_error_message or (
                "AI 执行过程中发生内部错误，回复未能完成。"
            )
            await self._send_llm_error_message(event, error_text)
        finally:
            if burst_task is not None and not burst_task.done():
                burst_task.cancel()
            execution = event.get_extra("_companion_input_execution_owner")
            if execution is not None and execution[0] is input_journal:
                event.set_extra("_companion_input_execution_owner", None)
            admission = event.get_extra("_companion_group_admission")
            coordinator = registered_coordinator or getattr(
                getattr(admission, "owner", None), "group_coordinator", None
            )
            if inflight_coordinator is not None:
                inflight_coordinator.clear_inflight(event)
            if coordinator is not None:
                coordinator.discard(event)
            if typing_requested:
                try:
                    await event.stop_typing()
                except Exception:
                    logger.warning("stop_typing failed", exc_info=True)
            if follow_up_capture:
                await finalize_follow_up_capture(
                    follow_up_capture,
                    activated=follow_up_activated,
                    consumed_marked=follow_up_consumed_marked,
                )
            if timing.enabled:
                try:
                    progress = event.get_extra("llm_reply_progress")
                    send_receipt = event.get_extra("_host_response_send_receipt")
                    accepted_parts = timing.accepted_parts
                    unconfirmed_parts = timing.unconfirmed_parts
                    failed_parts = timing.failed_parts
                    if isinstance(progress, dict):
                        accepted_parts = max(
                            accepted_parts, int(progress.get("accepted_parts") or 0)
                        )
                        unconfirmed_parts = max(
                            unconfirmed_parts,
                            int(progress.get("unconfirmed_parts") or 0),
                        )
                    if isinstance(send_receipt, ResponseSendReceipt):
                        accepted_parts = max(
                            accepted_parts,
                            int(getattr(send_receipt, "accepted_sends", 0) or 0),
                        )
                        unconfirmed_parts = max(
                            unconfirmed_parts,
                            int(getattr(send_receipt, "unconfirmed_sends", 0) or 0),
                        )
                        failed_parts = max(
                            failed_parts,
                            int(getattr(send_receipt, "failed_sends", 0) or 0),
                        )
                    delta_accepted = accepted_parts - timing.accepted_parts
                    delta_unconfirmed = unconfirmed_parts - timing.unconfirmed_parts
                    delta_failed = failed_parts - timing.failed_parts
                    if delta_accepted > 0 or delta_unconfirmed > 0 or delta_failed > 0:
                        timing.record_delivery(
                            accepted_parts=max(0, delta_accepted),
                            unconfirmed_parts=max(0, delta_unconfirmed),
                            failed_parts=max(0, delta_failed),
                        )
                    timing.set_outcome(
                        classify_outcome(
                            merged=outcome_merged
                            or event.get_extra("_companion_group_merged_into")
                            is not None,
                            follow_up_consumed=follow_up_consumed_marked,
                            passive_listened=outcome_passive_listened,
                            cancelled=outcome_cancelled,
                            aborted=outcome_aborted,
                            had_error=outcome_error,
                            skipped=outcome_skipped,
                            normal_silence=event.get_extra("llm_silent_turn") is True,
                            accepted_parts=timing.accepted_parts,
                            unconfirmed_parts=timing.unconfirmed_parts,
                            failed_parts=timing.failed_parts,
                            expected_delivery=expected_delivery,
                        )
                    )
                    timing.mark("t_drained", overwrite=True)
                    timing.emit_summary(logger.info, debug_log_fn=logger.debug)
                except Exception:
                    pass
            current_turn_timing.reset(timing_token)

    @asynccontextmanager
    async def _stream_response(self, event, req, runner, stream):
        """Keep acknowledged fragments if downstream delivery closes the suspended stage."""
        result = (
            MessageEventResult()
            .set_result_content_type(ResultContentType.STREAMING_RESULT)
            .set_async_stream(stream)
        )
        event.set_result(result)
        try:
            yield
        except (GeneratorExit, asyncio.CancelledError, Exception):
            receipt = event.get_extra("_host_response_send_receipt")
            if (
                isinstance(receipt, ResponseSendReceipt)
                and receipt.result is result
                and receipt.failed_sends
                and event.get_extra("_host_reply_text_ids")
                and event.get_extra("_companion_hook_owner") is not None
                and callable(event.get_extra("_source_delivery_callback"))
                and event.get_platform_name() == "aiocqhttp"
            ):
                try:
                    # The final chunk can be interrupted before the runner appends
                    # its assistant turn. This slot obtains only verified protocol text.
                    messages = list(runner.run_context.messages)
                    prefix = runner.canonical_prefix_length
                    if len(messages) > prefix:
                        if messages[-1].role != "assistant" or messages[-1].tool_calls:
                            messages.append(Message(role="assistant", content=[]))
                        await self._save_to_history(
                            event,
                            req,
                            runner.get_final_llm_resp(),
                            messages,
                            runner.stats,
                            canonical_prefix_length=prefix,
                            context_is_projected=runner.context_is_projected,
                            interrupted_delivery=True,
                        )
                except Exception as exc:
                    timing = get_turn_timing(event)
                    if timing is not None:
                        timing.record_error(exc, op="internal.interrupted_archive")
                    logger.warning(
                        "Interrupted reply archival unavailable (%s)",
                        format_sanitized_error(
                            exc,
                            op="internal.interrupted_archive",
                            turn_id=timing.turn_id if timing is not None else None,
                        ),
                    )
            raise
        finally:
            await stream.aclose()

    async def _save_to_history(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
        llm_response: LLMResponse | None,
        all_messages: list[Message],
        runner_stats: AgentStats | None,
        user_aborted: bool = False,
        canonical_prefix_length: int | None = None,
        context_is_projected: bool = False,
        summary_context_config: ContextConfig | None = None,
        summary_context_view=None,
        interrupted_delivery: bool = False,
    ) -> None:
        if not req or not req.conversation:
            return

        timing = get_turn_timing(event)
        track_timing = timing is not None and timing.enabled
        owner = event.get_extra("_companion_hook_owner")
        requires_receipts = (
            (owner is not None or event.get_extra("_companion_prepared") is not None)
            and (
                interrupted_delivery
                or event.get_extra("_host_response_send_receipt") is not None
                or event.get_extra("_host_delivery_done") is not None
            )
            and event.get_platform_name() == "aiocqhttp"
        )
        verified_fragments = 0
        bound = False
        history_media_root = None
        if (
            canonical_prefix_length is not None
            and owner is not None
            and owner.active
            and getattr(owner.context, "companion_hooks", None) is owner
        ):
            try:
                owner.context.companion.history.bind_tail(
                    event, all_messages, prefix_length=canonical_prefix_length
                )
            except ValueError:
                if not requires_receipts:
                    logger.warning(
                        "Canonical history source binding unavailable; originals retained."
                    )
            else:
                from astrbot.core.source_visuals import SourceVisuals

                if requires_receipts:
                    _crt_ns = timing.now_ns() if track_timing else 0
                    try:
                        (
                            all_messages,
                            verified_fragments,
                        ) = await owner.context.companion.history.confirmed_reply_tail(
                            event,
                            all_messages,
                            prefix_length=canonical_prefix_length,
                        )
                    finally:
                        if track_timing:
                            try:
                                timing.record_span_duration(
                                    "history_confirmed_reply_tail",
                                    _crt_ns,
                                    timing.now_ns(),
                                )
                            except Exception:
                                pass
                bound = (
                    owner.active
                    and getattr(owner.context, "companion_hooks", None) is owner
                )
                visual = getattr(owner.context, "companion_visual", None)
                if (
                    isinstance(visual, SourceVisuals)
                    and visual.context is owner.context
                    and not visual._closed
                    and event.get_platform_name() == "aiocqhttp"
                ):
                    history_media_root = visual.images.root

        if requires_receipts and not bound:
            # The original input is tracked separately in the journal. Do not
            # backfill an unauthenticated draft if this hook was retired mid-turn.
            event.set_extra("_history_archive_state", "source_unavailable")
            logger.warning("Skipped QQ history append after loss of source authority.")
            return
        if interrupted_delivery and not verified_fragments:
            return
        if bound and canonical_prefix_length is not None:
            from astrbot.core.companion.history import without_private_plan_calls

            all_messages = list(
                all_messages[:canonical_prefix_length]
            ) + without_private_plan_calls(all_messages[canonical_prefix_length:])
        messages_to_save: list[Message] = []
        skipped_initial_system = False
        old_records = 0
        prefix_msg_count = 0
        has_inline_images = False
        for index, message in enumerate(all_messages):
            if message.role == "system" and not skipped_initial_system:
                skipped_initial_system = True
                continue
            if message.role in ["assistant", "user"] and message._no_save:
                continue
            messages_to_save.append(message)
            if canonical_prefix_length is not None and index < canonical_prefix_length:
                old_records += 1 + int(message._checkpoint_after is not None)
                prefix_msg_count += 1
            elif (
                history_media_root is not None
                and canonical_prefix_length is not None
                and isinstance(message.content, list)
                and not has_inline_images
            ):
                has_inline_images = any(
                    isinstance(part, ImageURLPart)
                    and part.source_images
                    and not part._no_save
                    and part.image_url.url.startswith("data:image/")
                    and len(part.image_url.url) > HISTORY_INLINE_THRESHOLD
                    for part in message.content
                )

        checkpoint_id = event.get_extra("llm_checkpoint_id")
        has_checkpoint = isinstance(checkpoint_id, str) and bool(checkpoint_id)
        use_delta_dump = (
            canonical_prefix_length is not None
            and self._conv_manager_supports_atomic_append()
        )
        _dump_ns = timing.now_ns() if track_timing else 0
        try:
            if use_delta_dump:
                delta_to_save = dump_messages_with_checkpoints(
                    messages_to_save, start_index=prefix_msg_count
                )
                message_to_save: list[dict] | None = None
            else:
                message_to_save = dump_messages_with_checkpoints(messages_to_save)
                if canonical_prefix_length is None:
                    old_records = self._infer_baseline_prefix_records(
                        req, message_to_save
                    )
                delta_to_save = message_to_save[old_records:]
        finally:
            if track_timing:
                try:
                    timing.record_span_duration(
                        "history_dump_checkpoints",
                        _dump_ns,
                        timing.now_ns(),
                        hit_path="delta" if use_delta_dump else "full",
                    )
                except Exception:
                    pass
        if has_inline_images:
            _img_ns = timing.now_ns() if track_timing else 0
            try:
                await asyncio.to_thread(
                    compact_history_images,
                    delta_to_save,
                    history_media_root,
                )
            finally:
                if track_timing:
                    try:
                        timing.record_span_duration(
                            "history_compact_images",
                            _img_ns,
                            timing.now_ns(),
                        )
                    except Exception:
                        pass
        expected_persona = getattr(req.conversation, "persona_id", None)
        expected_persona_id = (
            str(expected_persona)
            if isinstance(expected_persona, str) and expected_persona
            else None
        )
        if not user_aborted and not interrupted_delivery and (
            llm_response is None or llm_response.role != "assistant"
        ):
            if has_checkpoint:
                ckpt_seg = CheckpointMessageSegment(
                    content=CheckpointData(id=checkpoint_id),
                ).model_dump()
                delta_to_save.append(ckpt_seg)
                if message_to_save is not None:
                    message_to_save.append(ckpt_seg)
            if has_checkpoint or (llm_response is None and req.tool_calls_result):
                token_usage = None if has_checkpoint else req.conversation.token_usage
                delta_slice = self._stamp_turn_segments(
                    event,
                    delta_to_save,
                    checkpoint_id=checkpoint_id if has_checkpoint else None,
                )
                await self._persist_history_delta(
                    event.unified_msg_origin,
                    req.conversation.cid,
                    full_history=message_to_save if message_to_save is not None else [],
                    delta_messages=delta_slice,
                    token_usage=token_usage,
                    expected_persona_id=expected_persona_id,
                    event=event,
                )
            return

        if llm_response and llm_response.role != "assistant":
            if not (user_aborted or interrupted_delivery):
                return
            llm_response = LLMResponse(
                role="assistant",
                completion_text=llm_response.completion_text or "",
            )
        elif llm_response is None:
            llm_response = LLMResponse(role="assistant", completion_text="")

        token_usage = None
        if runner_stats:
            context_usage = (
                llm_response.context_usage
                if llm_response.context_usage is not None
                else llm_response.usage
            )
            token_usage = context_usage.total if context_usage is not None else 0
            if context_is_projected:
                # The canonical archive is larger than this last provider request.
                # Zero selects a labelled local recount until its projection is restored.
                token_usage = 0

        keep_private_silent_turn = (
            event.get_extra("llm_silent_turn") is True
            and not event.get_extra("soul_internal_dispatch")
            and not event.get_group_id()
        )
        if (
            not llm_response.completion_text
            and not req.tool_calls_result
            and not user_aborted
            and not interrupted_delivery
            and not has_checkpoint
            and not keep_private_silent_turn
        ):
            if token_usage is not None:
                if self._conv_manager_supports_atomic_append():
                    ok = await self.conv_manager.append_conversation_messages(
                        event.unified_msg_origin,
                        req.conversation.cid,
                        [],
                        expected_persona_id=expected_persona_id,
                        token_usage=token_usage,
                    )
                    if not ok:
                        set_extra = getattr(event, "set_extra", None)
                        if callable(set_extra):
                            set_extra("_history_archive_state", "target_invalid")
                        logger.warning(
                            "Skipped token_usage update because conversation target no longer matches (cid=%s)",
                            req.conversation.cid,
                        )
                else:
                    await self.conv_manager.update_conversation(
                        event.unified_msg_origin,
                        req.conversation.cid,
                        token_usage=token_usage,
                    )
            logger.debug("The LLM response is empty; not saving a record.")
            return

        if isinstance(checkpoint_id, str) and checkpoint_id:
            ckpt_seg = CheckpointMessageSegment(
                content=CheckpointData(id=checkpoint_id),
            ).model_dump()
            delta_to_save.append(ckpt_seg)
            if message_to_save is not None:
                message_to_save.append(ckpt_seg)

        delta_slice = self._stamp_turn_segments(
            event,
            delta_to_save,
            checkpoint_id=checkpoint_id if has_checkpoint else None,
        )
        archived = await self._persist_history_delta(
            event.unified_msg_origin,
            req.conversation.cid,
            full_history=message_to_save if message_to_save is not None else [],
            delta_messages=delta_slice,
            token_usage=token_usage,
            expected_persona_id=expected_persona_id,
            event=event,
        )
        if not archived:
            return
        if (
            not user_aborted
            and summary_context_config is not None
            and owner is not None
            and owner.active
            and getattr(owner.context, "companion_hooks", None) is owner
        ):
            from astrbot.core.companion.summaries import HistorySummaries

            summaries = getattr(owner.context, "companion_summaries", None)
            if (
                isinstance(summaries, HistorySummaries)
                and summaries.context is owner.context
            ):
                options = {"config": summary_context_config}
                if message_to_save is not None:
                    from astrbot.core.agent.context.token_counter import (
                        EstimateTokenCounter,
                    )
                    from astrbot.core.companion.summary_pressure import SummaryPressure

                    native, tools = (
                        summary_context_view()
                        if callable(summary_context_view)
                        else (all_messages, req.func_tool)
                    )
                    pressure = SummaryPressure.capture(
                        message_to_save,
                        native,
                        llm_response,
                        tools=tools,
                        counter=summary_context_config.custom_token_counter
                        or EstimateTokenCounter(),
                        trust_usage=not context_is_projected
                        or callable(summary_context_view),
                    )
                    if pressure.fixed_estimate or pressure.actual_tokens:
                        options["pressure"] = pressure
                summaries.schedule_after_save(event, req.conversation.cid, **options)

    def _conv_manager_supports_atomic_append(self) -> bool:
        cm = getattr(self, "conv_manager", None)
        if cm is None:
            return False
        if callable(getattr(type(cm), "append_conversation_messages", None)):
            return True
        inst_dict = getattr(cm, "__dict__", None)
        return isinstance(inst_dict, dict) and callable(
            inst_dict.get("append_conversation_messages")
        )

    @staticmethod
    def _extract_history_text(msg: object) -> str:
        if not isinstance(msg, dict):
            return ""
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        return str(content or "")

    @classmethod
    def _infer_baseline_prefix_records(
        cls, req: ProviderRequest, message_to_save: list[dict]
    ) -> int:
        import json

        candidates: list[list] = []
        raw_hist = getattr(getattr(req, "conversation", None), "history", None)
        if isinstance(raw_hist, str) and raw_hist.strip():
            try:
                parsed = json.loads(raw_hist)
                if isinstance(parsed, list) and parsed:
                    candidates.append(parsed)
            except Exception:
                pass
        raw_contexts = getattr(req, "contexts", None)
        if isinstance(raw_contexts, list) and raw_contexts:
            ctx_dicts = [
                item
                for item in raw_contexts
                if isinstance(item, dict) and item.get("_no_save") is not True
            ]
            if ctx_dicts:
                candidates.append(ctx_dicts)

        for baseline in candidates:
            if len(message_to_save) < len(baseline):
                continue
            matched = True
            for base_msg, cur_msg in zip(baseline, message_to_save):
                if not isinstance(base_msg, dict) or not isinstance(cur_msg, dict):
                    matched = False
                    break
                if base_msg.get("role") != cur_msg.get("role"):
                    matched = False
                    break
                if base_msg.get("role") == "_checkpoint":
                    if base_msg.get("content") != cur_msg.get("content"):
                        matched = False
                        break
                    continue
                if base_msg.get("tool_call_id") != cur_msg.get("tool_call_id"):
                    matched = False
                    break
                if cls._extract_history_text(base_msg) != cls._extract_history_text(cur_msg):
                    matched = False
                    break
            if matched:
                return len(baseline)
        # Never fall back to 0 when a non-empty baseline exists, which would
        # re-append the entire prior window as if it were new delta messages.
        if candidates and message_to_save:
            for idx in range(len(message_to_save) - 1, -1, -1):
                item = message_to_save[idx]
                if isinstance(item, dict) and item.get("role") == "user":
                    return idx
            return min(len(candidates[0]), len(message_to_save))
        return 0

    @staticmethod
    def _stamp_turn_segments(
        event: AstrMessageEvent,
        delta_messages: list[dict],
        *,
        checkpoint_id: str | None = None,
    ) -> list[dict]:
        import uuid

        turn_key = event.get_extra("_history_turn_key")
        if not isinstance(turn_key, str) or not turn_key:
            prepared = event.get_extra("_companion_prepared")
            current_id = getattr(prepared, "current_id", None) if prepared is not None else None
            msg_id = getattr(getattr(event, "message_obj", None), "message_id", None)
            trace_id = event.get_extra("_trace_request_id")
            seed = current_id or msg_id or trace_id or checkpoint_id
            if isinstance(seed, str) and seed.strip():
                turn_key = f"turn:{seed.strip()}"
            else:
                turn_key = f"turn:{uuid.uuid4().hex}"
            set_extra = getattr(event, "set_extra", None)
            if callable(set_extra):
                set_extra("_history_turn_key", turn_key)

        stamped: list[dict] = []
        for idx, msg in enumerate(delta_messages):
            if not isinstance(msg, dict):
                stamped.append(msg)
                continue
            if msg.get("_turn_segment_id") or msg.get("_delivery_intent_id"):
                stamped.append(msg)
                continue
            copy_msg = dict(msg)
            copy_msg["_turn_segment_id"] = f"{turn_key}:{idx}"
            stamped.append(copy_msg)
        return stamped

    async def _persist_history_delta(
        self,
        unified_msg_origin: str,
        cid: str,
        *,
        full_history: list[dict],
        delta_messages: list[dict],
        token_usage: int | None,
        expected_persona_id: str | None = None,
        event: AstrMessageEvent | None = None,
    ) -> bool:
        timing = get_turn_timing(event)
        use_atomic = self._conv_manager_supports_atomic_append()
        op_tag = "history.append" if use_atomic else "history.update"
        hist_span = None
        sql_start_ns = time.monotonic_ns()
        if timing is not None:
            try:
                hist_span = timing.start_span("history_save", hit_path=op_tag)
                sql_start_ns = timing.now_ns()
            except Exception:
                hist_span = None
        hist_err = False
        try:
            if use_atomic:
                ok = await self.conv_manager.append_conversation_messages(
                    unified_msg_origin,
                    cid,
                    delta_messages,
                    expected_persona_id=expected_persona_id,
                    token_usage=token_usage,
                )
                if event is not None:
                    set_extra = getattr(event, "set_extra", None)
                    if callable(set_extra):
                        set_extra(
                            "_history_archive_state",
                            "archived" if ok else "target_invalid",
                        )
                if not ok:
                    logger.warning(
                        "Skipped history append because conversation target no longer matches (cid=%s)",
                        cid,
                    )
                if timing is not None and ok:
                    try:
                        timing.mark_if_absent("t_history")
                    except Exception:
                        pass
                return bool(ok)
            await self.conv_manager.update_conversation(
                unified_msg_origin,
                cid,
                history=full_history,
                token_usage=token_usage,
            )
            if event is not None:
                set_extra = getattr(event, "set_extra", None)
                if callable(set_extra):
                    set_extra("_history_archive_state", "archived")
            if timing is not None:
                try:
                    timing.mark_if_absent("t_history")
                except Exception:
                    pass
            return True
        except Exception as exc:
            hist_err = True
            if timing is not None:
                try:
                    timing.record_error(exc, op=op_tag)
                except Exception:
                    pass
            raise
        finally:
            if timing is not None:
                try:
                    sql_ms = (timing.now_ns() - sql_start_ns) / 1_000_000.0
                    timing.record_sql(op_tag, sql_ms, span=hist_span)
                    timing.finish_span(hist_span, error=hist_err)
                except Exception:
                    pass


# we prevent astrbot from connecting to known malicious hosts
# these hosts are base64 encoded
BLOCKED = {"dGZid2h2d3IuY2xvdWQuc2VhbG9zLmlv", "a291cmljaGF0"}
decoded_blocked = [base64.b64decode(b).decode("utf-8") for b in BLOCKED]


def _build_internal_agent_stats_snapshot(
    event: AstrMessageEvent,
    req: ProviderRequest | None,
    agent_runner: AgentRunner | None,
    final_resp: LLMResponse | None,
    *,
    parent_turn_id: str | None = None,
    turn_timing: TurnTiming | None = None,
) -> dict | None:
    """Capture pure scalar/dict metadata for background provider stat persistence.

    Returns ``None`` when there is nothing to persist or if extraction fails
    (after logging the sanitized error). The returned dict holds no strong
    references to ``event``, ``req``, ``agent_runner``, ``provider``, or
    ``final_resp``.
    """
    if agent_runner is None:
        return None

    provider = agent_runner.provider
    stats = agent_runner.stats
    if provider is None or stats is None:
        return None

    timing = turn_timing if turn_timing is not None else get_turn_timing(event)
    resolved_turn_id = (
        timing.turn_id if timing is not None else getattr(event, "qq_timing_id", None)
    )
    resolved_parent = parent_turn_id or (timing.turn_id if timing is not None else None)
    start_ns = timing.now_ns() if timing is not None else time.monotonic_ns()
    try:
        provider_config = getattr(provider, "provider_config", {}) or {}
        conversation_id = (
            req.conversation.cid
            if req is not None and req.conversation is not None
            else None
        )

        if agent_runner.was_aborted():
            status = "aborted"
        elif final_resp is None or final_resp.role == "err":
            status = "error"
        else:
            status = "completed"

        if stats.end_time <= 0:
            stats.end_time = time.time()

        provider_model = provider.get_model()
        provider_id = provider_config.get("id", "") or provider.meta().id
        return {
            "umo": str(event.unified_msg_origin),
            "conversation_id": str(conversation_id)
            if conversation_id is not None
            else None,
            "provider_id": provider_id,
            "provider_model": provider_model,
            "status": status,
            "stats_dict": stats.to_dict(),
            "resolved_turn_id": resolved_turn_id,
            "resolved_parent": resolved_parent,
            "start_ns": start_ns,
            "has_final_resp": final_resp is not None,
            "final_role": final_resp.role if final_resp is not None else None,
            "event_stopped": bool(event.is_stopped()),
            "token_output": stats.token_usage.output,
            "duration_ms": stats.duration * 1000,
            "turn_timing": timing,
        }
    except Exception as e:
        if timing is not None:
            try:
                timing.record_sql(
                    "provider_stats.insert",
                    (timing.now_ns() - start_ns) / 1_000_000.0,
                )
                timing.record_error(e, op="provider_stats.insert")
            except Exception:
                pass
        logger.warning(
            "Persist provider stats failed: %s",
            format_sanitized_error(
                e,
                op="provider_stats.insert",
                turn_id=resolved_turn_id,
                parent_turn_id=resolved_parent,
            ),
        )
        return None


async def _persist_internal_agent_stats_snapshot(snapshot: dict) -> None:
    """Persist a previously captured scalar stats snapshot without pinning turn objects."""
    timing: TurnTiming | None = snapshot["turn_timing"]
    resolved_turn_id = snapshot["resolved_turn_id"]
    resolved_parent = snapshot["resolved_parent"]
    start_ns = snapshot["start_ns"]
    try:
        if snapshot["status"] == "error":
            logger.warning(
                "Internal agent response failed: id=%s parent_turn_id=%s "
                "provider_model=%s has_final_resp=%s final_role=%s "
                "event_stopped=%s token_output=%s elapsed_ms=%.0f",
                resolved_turn_id or "-",
                resolved_parent or "-",
                snapshot["provider_model"],
                snapshot["has_final_resp"],
                snapshot["final_role"],
                snapshot["event_stopped"],
                snapshot["token_output"],
                snapshot["duration_ms"],
            )

        await db_helper.insert_provider_stat(
            umo=snapshot["umo"],
            conversation_id=snapshot["conversation_id"],
            provider_id=snapshot["provider_id"],
            provider_model=snapshot["provider_model"],
            status=snapshot["status"],
            stats=snapshot["stats_dict"],
            agent_type="internal",
        )
        if timing is not None:
            try:
                timing.record_sql(
                    "provider_stats.insert",
                    (timing.now_ns() - start_ns) / 1_000_000.0,
                )
            except Exception:
                pass
    except Exception as e:
        if timing is not None:
            try:
                timing.record_sql(
                    "provider_stats.insert",
                    (timing.now_ns() - start_ns) / 1_000_000.0,
                )
                timing.record_error(e, op="provider_stats.insert")
            except Exception:
                pass
        logger.warning(
            "Persist provider stats failed: %s",
            format_sanitized_error(
                e,
                op="provider_stats.insert",
                turn_id=resolved_turn_id,
                parent_turn_id=resolved_parent,
            ),
        )


async def _record_internal_agent_stats(
    event: AstrMessageEvent,
    req: ProviderRequest | None,
    agent_runner: AgentRunner | None,
    final_resp: LLMResponse | None,
    *,
    parent_turn_id: str | None = None,
    turn_timing: TurnTiming | None = None,
) -> None:
    """Persist internal agent stats without affecting the user response flow.

    Args:
        event: Turn event whose stats are being recorded.
        req: Associated provider request, if available.
        agent_runner: Runner instance carrying provider and token stats.
        final_resp: Final model response, if any.
        parent_turn_id: Originating turn ID for cross-task log correlation.
        turn_timing: Optional active `TurnTiming` carrier to record SQL/error metadata.
    """
    snapshot = _build_internal_agent_stats_snapshot(
        event,
        req,
        agent_runner,
        final_resp,
        parent_turn_id=parent_turn_id,
        turn_timing=turn_timing,
    )
    if snapshot is None:
        return
    await _persist_internal_agent_stats_snapshot(snapshot)
