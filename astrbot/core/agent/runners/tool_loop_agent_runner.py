import asyncio
import copy
import inspect
import json
import sys
import time
import traceback
import typing as T
import uuid
from contextlib import aclosing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
)
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from astrbot import logger
from astrbot.core.agent.message import (
    ImageSourceReference,
    ImageURLPart,
    SourceReference,
    TextPart,
    ThinkPart,
)
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_image_cache import tool_image_cache
from astrbot.core.agent.tool_result import HostToolResult
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.exceptions import (
    EmptyModelOutputError,
    NativeInputRecalled,
    ProviderContentBlockedError,
)
from astrbot.core.message.components import Json, Plain
from astrbot.core.message.message_event_result import (
    MessageChain,
)
from astrbot.core.persona_error_reply import (
    extract_persona_custom_error_message_from_event,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.entities import (
    OUTPUT_LIMIT_FINISH_REASONS,
    LLMResponse,
    ProviderRequest,
    TokenUsage,
    ToolCallsResult,
)
from astrbot.core.provider.modalities import (
    log_context_sanitize_stats,
    reference_repeated_history_images,
    remove_legacy_visual_reminders,
    sanitize_contexts_by_modalities,
)
from astrbot.core.provider.provider import Provider
from astrbot.core.provider.sources.request_retry import (
    PROVIDER_RATE_LIMIT_UNTIL,
)
from astrbot.core.provider.sources.request_retry import (
    RATE_LIMIT_COOLDOWN_DEFAULT_S as _SHARED_RATE_LIMIT_COOLDOWN_DEFAULT_S,
)
from astrbot.core.provider.sources.request_retry import (
    RATE_LIMIT_COOLDOWN_MAX_S as _SHARED_RATE_LIMIT_COOLDOWN_MAX_S,
)
from astrbot.core.provider.sources.request_retry import (
    RATE_LIMIT_COOLDOWN_MIN_S as _SHARED_RATE_LIMIT_COOLDOWN_MIN_S,
)
from astrbot.core.provider.sources.request_retry import (
    clear_all_rate_limit_cooldowns as _clear_shared_rate_limit_cooldowns,
)
from astrbot.core.provider.sources.request_retry import (
    clear_provider_rate_limit as _clear_shared_provider_rate_limit,
)
from astrbot.core.provider.sources.request_retry import (
    is_rate_limit_error as _is_shared_rate_limit_error,
)
from astrbot.core.provider.sources.request_retry import (
    mark_provider_rate_limited as _mark_shared_provider_rate_limited,
)
from astrbot.core.provider.sources.request_retry import (
    parse_retry_after_seconds as _parse_shared_retry_after_seconds,
)
from astrbot.core.source_native_media import media_rejected
from astrbot.core.utils.async_generator import iterate_in_task

from ..context.compressor import ContextCompressor
from ..context.config import ContextConfig
from ..context.manager import ContextManager
from ..context.token_counter import EstimateTokenCounter, TokenCounter
from ..hooks import BaseAgentRunHooks
from ..message import (
    AssistantMessageSegment,
    Message,
    ToolCallMessageSegment,
    bind_checkpoint_messages,
    is_checkpoint_message,
)
from ..response import AgentResponseData, AgentStats
from ..run_context import ContextWrapper, TContext
from ..tool_executor import BaseFunctionToolExecutor
from .base import AgentResponse, AgentState, BaseAgentRunner

if sys.version_info >= (3, 12):
    from typing import override
else:
    from typing_extensions import override


@dataclass(slots=True)
class _HandleFunctionToolsResult:
    kind: T.Literal[
        "message_chain", "tool_call_result_blocks", "cached_image", "source_review"
    ]
    message_chain: MessageChain | None = None
    tool_call_result_blocks: list[ToolCallMessageSegment] | None = None
    cached_image: T.Any = None
    source_images: tuple[ImageSourceReference, ...] = ()
    source_review: Message | None = None

    @classmethod
    def from_message_chain(cls, chain: MessageChain) -> "_HandleFunctionToolsResult":
        return cls(kind="message_chain", message_chain=chain)

    @classmethod
    def from_tool_call_result_blocks(
        cls, blocks: list[ToolCallMessageSegment]
    ) -> "_HandleFunctionToolsResult":
        return cls(kind="tool_call_result_blocks", tool_call_result_blocks=blocks)

    @classmethod
    def from_cached_image(
        cls, image: T.Any, source_images=()
    ) -> "_HandleFunctionToolsResult":
        return cls(kind="cached_image", cached_image=image, source_images=source_images)


@dataclass(slots=True)
class FollowUpTicket:
    seq: int
    text: str
    consumed: bool = False
    resolved: asyncio.Event = field(default_factory=asyncio.Event)
    native_source: object | None = field(default=None, repr=False)
    native_collected: bool = False


class _ToolExecutionInterrupted(Exception):
    """Raised when a running tool call is interrupted by a stop request."""


ToolExecutorResultT = T.TypeVar("ToolExecutorResultT")
AwaitableResultT = T.TypeVar("AwaitableResultT")

# Only request-local plain-data retry state belongs in a deep-copied snapshot.
# Service objects and callables also use llm_*/companion_* names, but must stay
# attached to the original event rather than being copied or removed on retry.
_RETRY_SNAPSHOT_KEYS = frozenset(
    {
        "companion_terminal",
        "companion_feedback",
        "companion_choice",
        "companion_delivery",
        "llm_silent_turn",
        "_reflection_decoded",
        "llm_reply_progress",
        "_companion_text_output_started",
        "source_deliveries",
    }
)


class ToolLoopAgentRunner(BaseAgentRunner[TContext]):
    _context_projection: list[Message] | None = None
    _context_source_prefix: tuple[Message, ...] = ()
    _synthetic_prefix_turns: tuple[Message, ...] = ()
    _in_invalid_envelope_retry: bool = False
    SUPPORTS_RESPONSE_FILTER = True
    SUPPORTS_ASYNC_RESPONSE_FILTER = True

    TOOL_RESULT_MAX_ESTIMATED_TOKENS = 27_500
    TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS = 7000
    EMPTY_OUTPUT_RETRY_ATTEMPTS = 3
    EMPTY_OUTPUT_RETRY_WAIT_MIN_S = 1
    EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 4
    RATE_LIMIT_COOLDOWN_DEFAULT_S = _SHARED_RATE_LIMIT_COOLDOWN_DEFAULT_S
    RATE_LIMIT_COOLDOWN_MIN_S = _SHARED_RATE_LIMIT_COOLDOWN_MIN_S
    RATE_LIMIT_COOLDOWN_MAX_S = _SHARED_RATE_LIMIT_COOLDOWN_MAX_S
    _provider_rate_limit_until: dict[str, float] = PROVIDER_RATE_LIMIT_UNTIL
    REPLY_ENVELOPE_ANCHOR_TEXT = (
        '\nRespond with the required [Reply channel] JSON object starting with '
        '{"choice":...}.'
    )
    INVALID_REPLY_ENVELOPE_MAX_RETRIES = 2
    INVALID_REPLY_ENVELOPE_RETRY_PROMPT = (
        "[Format error] Your previous response was rejected because it did not start "
        "with a valid [Reply channel] JSON object. Do NOT output plain text, "
        "greetings, explanations, or markdown before '{'. Output ONLY one valid JSON "
        'object starting directly with {"choice": such as '
        '{"choice":"continue","delivery":"text","reply":"...","private":{}}.'
    )
    USER_INTERRUPTION_REQUEST = "Stop output."
    USER_INTERRUPTION_MESSAGE = "Output stopped."
    FOLLOW_UP_NOTICE_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] User sent follow-up messages while tool execution "
        "was in progress. Prioritize these follow-up instructions in your next "
        "actions. In your very next action, briefly acknowledge to the user "
        "that their follow-up message(s) were received before continuing.\n"
        "{follow_up_lines}"
    )
    MAX_STEPS_REACHED_PROMPT = (
        "[SYSTEM NOTICE: Agent step budget exhausted] "
        "Remaining steps: 0. Stop using tools; summarize results and unfinished work. "
        "If unfinished, tell the user they can simply ask you to continue with a fresh "
        "step budget. Optionally, they can raise the tool-call round limit in "
        "AstrBot WebUI to allow longer runs."
    )
    SKILLS_LIKE_REQUERY_INSTRUCTION_TEMPLATE = (
        "You have decided to call tool(s): {tool_names}. Now call the tool(s) "
        "with required arguments using the tool schema, and follow the existing "
        "tool-use rules."
    )
    SKILLS_LIKE_REQUERY_REPAIR_INSTRUCTION = (
        "This is the second-stage tool execution step. "
        "You must do exactly one of the following: "
        "1. Call one of the selected tools using the provided tool schema. "
        "2. If calling a tool is no longer possible or appropriate, reply to the user "
        "with a brief explanation of why. "
        "Do not return an empty response. "
        "Do not ignore the selected tools without explanation."
    )
    REPEATED_TOOL_NOTICE_L1_THRESHOLD = 3
    REPEATED_TOOL_NOTICE_L2_THRESHOLD = 4
    REPEATED_TOOL_NOTICE_L3_THRESHOLD = 5
    MALFORMED_TOOL_NAME_PLACEHOLDER = "__malformed_tool_name__"
    REPEATED_TOOL_NOTICE_L1_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] By the way, you have executed the same tool "
        "`{tool_name}` with the same arguments {streak} times consecutively. "
        "Double-check whether another tool, different arguments, or a summary would "
        "move the task forward better."
    )
    REPEATED_TOOL_NOTICE_L2_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] Important: you have executed the same tool "
        "`{tool_name}` with the same arguments {streak} times consecutively. "
        "Unless this repetition is clearly necessary, stop repeating the same action "
        "and either switch tools, refine parameters, or summarize what is still "
        "missing."
    )
    REPEATED_TOOL_NOTICE_L3_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] Important: you have executed the same tool "
        "`{tool_name}` with the same arguments {streak} times consecutively. "
        "Repetition is now very high. Continue only if each call is clearly producing "
        "new information. Otherwise, change strategy, adjust arguments, or explain "
        "the limitation to the user."
    )
    TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE = (
        "Truncated tool output preview shown above. "
        "The tool output was too large to include directly and was written to "
        "`{overflow_path}`. Use {read_tool_hint} to inspect it. "
        "Use a narrower window when reading large files."
    )

    def _get_persona_custom_error_message(self) -> str | None:
        """Read persona-level custom error message from event extras when available."""
        event = getattr(self.run_context.context, "event", None)
        return extract_persona_custom_error_message_from_event(event)

    async def _complete_with_assistant_response(self, llm_resp: LLMResponse) -> None:
        """Finalize the current step as a plain assistant response with no tool calls."""
        self.final_llm_resp = llm_resp
        self._transition_state(AgentState.DONE)
        self.stats.end_time = time.time()

        parts = []
        if llm_resp.reasoning_content or llm_resp.reasoning_signature:
            parts.append(
                ThinkPart(
                    think=llm_resp.reasoning_content or "",
                    encrypted=llm_resp.reasoning_signature,
                )
            )
        if llm_resp.completion_text:
            parts.append(TextPart(text=llm_resp.completion_text))
        event = getattr(self.run_context.context, "event", None)
        get_extra = getattr(event, "get_extra", lambda key: None)
        intentional_silence = get_extra("llm_silent_turn") is True
        has_public_text = bool(llm_resp.completion_text)
        if len(parts) == 0 and not intentional_silence:
            logger.warning("LLM returned empty assistant message with no tool calls.")
        if not intentional_silence or has_public_text:
            completed_message = Message(role="assistant", content=parts)
            completed_message._reply_delivery = getattr(
                llm_resp, "reply_delivery", None
            )
            self.run_context.messages.append(completed_message)

        # A terminal runner cannot submit another step. Let unconsumed inputs
        # join the session queue while this turn still owns the session lock.
        self._close_follow_up_intake()
        try:
            await self.agent_hooks.on_agent_done(self.run_context, llm_resp)
        except Exception as e:
            logger.error(f"Error in on_agent_done hook: {e}", exc_info=True)

    @override
    async def reset(
        self,
        provider: Provider,
        request: ProviderRequest,
        run_context: ContextWrapper[TContext],
        tool_executor: BaseFunctionToolExecutor[TContext],
        agent_hooks: BaseAgentRunHooks[TContext],
        streaming: bool = False,
        # enforce max turns, will discard older turns when exceeded BEFORE compression
        # -1 means no limit
        enforce_max_turns: int = -1,
        # llm compressor
        llm_compress_instruction: str | None = None,
        llm_compress_keep_recent_ratio: float = 0.15,
        llm_compress_provider: Provider | None = None,
        # truncate by turns compressor
        truncate_turns: int = 1,
        # customize
        custom_token_counter: TokenCounter | None = None,
        custom_compressor: ContextCompressor | None = None,
        tool_schema_mode: str | None = "full",
        fallback_providers: list[Provider] | None = None,
        request_max_retries: int | None = None,
        tool_result_overflow_dir: str | None = None,
        read_tool: FunctionTool | None = None,
        **kwargs: T.Any,
    ) -> None:
        self.req = request
        event = getattr(run_context.context, "event", None)
        if isinstance(event, AstrMessageEvent):
            from astrbot.core.star.session_plugin_manager import SessionPluginManager

            cur_snapshot = (
                event.unified_msg_origin,
                id(request.func_tool),
                tuple(
                    (
                        id(tool),
                        getattr(tool, "name", None),
                        bool(getattr(tool, "active", True)),
                        getattr(tool, "handler_module_path", None),
                    )
                    for tool in request.func_tool.tools
                )
                if request.func_tool
                else (),
                event.get_extra("_session_disabled_plugins"),
            )
            prev_snapshot = event.get_extra("_session_tools_filtered_snapshot")
            # Request hooks can add tools after the main agent assembles its defaults.
            if prev_snapshot != cur_snapshot:
                request.func_tool = await SessionPluginManager.filter_tools_by_session(
                    event,
                    request.func_tool,
                )
        self._request_replay_enabled = False
        self.main_turn_timing: tuple[str, dict[str, float]] | None = None
        self._timing_tool_steps = 0
        self._reset_attempt_counters()
        self._search_url_tracker = self._create_search_url_tracker()
        self.streaming = streaming
        self.enforce_max_turns = enforce_max_turns
        self.llm_compress_instruction = llm_compress_instruction
        self.llm_compress_keep_recent_ratio = llm_compress_keep_recent_ratio
        self.llm_compress_provider = llm_compress_provider
        self.truncate_turns = truncate_turns
        self.custom_token_counter = custom_token_counter
        self.custom_compressor = custom_compressor
        self.request_max_retries = request_max_retries
        self.tool_result_overflow_dir = tool_result_overflow_dir
        self.read_tool = read_tool
        self._tool_result_token_counter = EstimateTokenCounter()
        self.request_context_manager_config = ContextConfig(
            # <=0 disables token-based guarding.
            max_context_tokens=provider.provider_config.get("max_context_tokens", 0),
            # Enforce max turns before token-based guarding.
            enforce_max_turns=self.enforce_max_turns,
            truncate_turns=self.truncate_turns,
            llm_compress_instruction=self.llm_compress_instruction,
            llm_compress_keep_recent_ratio=self.llm_compress_keep_recent_ratio,
            llm_compress_provider=self.llm_compress_provider,
            custom_token_counter=self.custom_token_counter,
            custom_compressor=self.custom_compressor,
        )
        self.request_context_manager = ContextManager(
            self.request_context_manager_config
        )

        self.provider = provider
        self._selected_chat_provider = provider
        self.fallback_providers = list(fallback_providers or ())
        self.final_llm_resp = None
        self._state = AgentState.IDLE
        self.tool_executor = tool_executor
        self.agent_hooks = agent_hooks
        self.run_context = run_context
        self._companion_request_owner = None
        self._reply_drawing_tools: frozenset[str] = frozenset()
        self._host_input_submission = None
        self._companion_source_owner()
        self._aborted = False
        self._abort_signal = asyncio.Event()
        self._pending_follow_ups: list[FollowUpTicket] = []
        self._native_follow_ups: list[FollowUpTicket] = []
        self._follow_up_seq = 0
        self._follow_up_intake_closed = False
        self._last_tool_name: str | None = None
        self._last_tool_args: dict[str, T.Any] | None = None
        self._same_tool_streak = 0
        self._step_budget_max: int | None = None
        self._step_budget_used = 0
        self._step_budget_notified: set[int] = set()

        # These two are used for tool schema mode handling
        # We now have two modes:
        # - "full": use full tool schema for LLM calls, default.
        # - "skills_like": use light tool schema for LLM calls, and re-query with param-only schema when needed.
        #   Light tool schema does not include tool parameters.
        #   This can reduce token usage when tools have large descriptions.
        # See #4681
        self.tool_schema_mode = tool_schema_mode
        self._tool_schema_param_set = None
        self._skill_like_raw_tool_set = None
        if tool_schema_mode == "skills_like" and self.req.func_tool:
            tool_set = self.req.func_tool
            self._skill_like_raw_tool_set = tool_set
            light_set = tool_set.get_light_tool_set()
            self._tool_schema_param_set = tool_set.get_param_only_tool_set()
            # MODIFIE the req.func_tool to use light tool schemas
            self.req.func_tool = light_set

        # append existing messages in the run context
        raw_contexts = list(request.contexts or [])
        synthetic_turns: list[Message] = []
        for idx, item in enumerate(raw_contexts):
            is_no_save = (
                item._no_save
                if isinstance(item, Message)
                else isinstance(item, dict) and item.get("_no_save") is True
            )
            role = (
                item.role
                if isinstance(item, Message)
                else item.get("role")
                if isinstance(item, dict)
                else None
            )
            if not (is_no_save and role == "user"):
                continue
            content = item.content if isinstance(item, Message) else item.get("content")
            text = (
                content
                if isinstance(content, str)
                else "".join(
                    part.get("text", "")
                    if isinstance(part, dict)
                    else getattr(part, "text", "")
                    for part in content or []
                )
                if isinstance(content, list)
                else ""
            )
            if "<reborn_route " not in text:
                continue
            end = idx
            while end + 1 < len(raw_contexts):
                first, second = raw_contexts[end], raw_contexts[end + 1]
                first_no_save = (
                    first._no_save
                    if isinstance(first, Message)
                    else isinstance(first, dict) and first.get("_no_save") is True
                )
                second_no_save = (
                    second._no_save
                    if isinstance(second, Message)
                    else isinstance(second, dict) and second.get("_no_save") is True
                )
                first_role = (
                    first.role
                    if isinstance(first, Message)
                    else first.get("role")
                    if isinstance(first, dict)
                    else None
                )
                second_role = (
                    second.role
                    if isinstance(second, Message)
                    else second.get("role")
                    if isinstance(second, dict)
                    else None
                )
                if not (
                    first_no_save
                    and second_no_save
                    and first_role == "user"
                    and second_role == "assistant"
                ):
                    break
                for entry in (first, second):
                    msg = (
                        entry.model_copy(deep=True)
                        if isinstance(entry, Message)
                        else Message.model_validate(entry)
                    )
                    msg._no_save = True
                    synthetic_turns.append(msg)
                end += 2
            if synthetic_turns:
                raw_contexts = raw_contexts[:idx] + raw_contexts[end:]
            break
        self._synthetic_prefix_turns = tuple(synthetic_turns)
        messages = bind_checkpoint_messages(raw_contexts)
        self.canonical_prefix_length = len(messages) + int(bool(request.system_prompt))
        if (
            request.prompt is not None
            or request.image_urls
            or request.audio_urls
            or request.extra_user_content_parts
            or request.context_prefix_parts
        ):
            m = await self._assemble_request_context_for_provider(request)
            messages.append(Message.model_validate(m))
        if request.system_prompt:
            messages.insert(
                0,
                Message(role="system", content=request.system_prompt),
            )
        if request.context_prefix_parts:
            # Keep current evidence in the latest round during compression.
            # Only the provider-facing copy moves it into a reusable prefix.
            for index in range(len(messages) - 1, -1, -1):
                message = messages[index]
                if message.role == "user":
                    original = message.content
                    if isinstance(original, str):
                        original = [TextPart(text=original)]
                    message.content = list(original or []) + [
                        part.model_copy(deep=True).mark_as_temp()
                        for part in request.context_prefix_parts
                    ]
                    if not original:
                        message._no_save = True
                    messages[index] = message
                    break
        self.run_context.messages = messages
        self._context_projection: list[Message] | None = None
        self._context_source_prefix: tuple[Message, ...] = ()

        self.stats = AgentStats()
        self.stats.start_time = time.time()
        self._invalid_reply_envelope_retries = 0
        self._in_invalid_envelope_retry = False

    _ATTEMPT_COUNTER_NAMES = (
        "upstream_attempts",
        "initial_attempts",
        "tool_continuation_attempts",
        "fallback_switches",
        "cooldown_skips",
        "cancelled_after_submit",
    )

    def _reset_attempt_counters(self) -> None:
        self._attempt_counters: dict[str, int] = dict.fromkeys(
            self._ATTEMPT_COUNTER_NAMES, 0
        )

    def _ensure_attempt_counters(self) -> dict[str, int]:
        counters = getattr(self, "_attempt_counters", None)
        if counters is None:
            self._reset_attempt_counters()
            counters = self._attempt_counters
        return counters

    def _record_attempt_counter(self, name: str, delta: int = 1) -> None:
        counters = self._ensure_attempt_counters()
        counters[name] = counters.get(name, 0) + delta
        main_timing = getattr(self, "main_turn_timing", None)
        if main_timing is None:
            return
        run_context = getattr(self, "run_context", None)
        event = getattr(getattr(run_context, "context", None), "event", None)
        if event is None:
            return
        with suppress(Exception):
            from astrbot.core.utils.turn_timing import get_turn_timing

            carrier = get_turn_timing(event)
            if (
                carrier is not None
                and carrier.enabled
                and carrier.turn_id == main_timing[0]
            ):
                carrier.record_counter(f"model_{name}", delta)

    @property
    def request_attempt_summary(self) -> dict[str, int]:
        """Return a read-only snapshot of upstream model request counters."""
        return dict(self._ensure_attempt_counters())

    @staticmethod
    def _create_search_url_tracker() -> T.Any:
        try:
            from astrbot.core.agent.search_dedup import TurnSearchUrlTracker
        except ImportError:
            return None
        return TurnSearchUrlTracker()

    def _get_search_url_tracker(self) -> T.Any:
        if not hasattr(self, "_search_url_tracker"):
            self._search_url_tracker = self._create_search_url_tracker()
        return self._search_url_tracker

    def _read_tool_hint(self) -> str:
        if self.read_tool is not None:
            return f"`{self.read_tool.name}`"
        return "the available file-read tool"

    async def _assemble_request_context_for_provider(
        self,
        request: ProviderRequest,
    ) -> dict[str, T.Any]:
        modalities = self.provider.provider_config.get("modalities", None)
        if not modalities:  # Unconfigured (None or empty list) defaults to support all modalities for backward compatibility
            return await request.assemble_context()

        supports_image = "image" in modalities
        supports_audio = "audio" in modalities
        if supports_image and supports_audio:
            return await request.assemble_context()

        adjusted_request = replace(
            request,
            image_urls=request.image_urls if supports_image else [],
            audio_urls=request.audio_urls if supports_audio else [],
        )
        context = await adjusted_request.assemble_context()
        content = context.get("content")
        if isinstance(content, str):
            content_blocks: list[dict[str, T.Any]] = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            content_blocks = content
        else:
            content_blocks = []

        if not supports_image:
            for _ in request.image_urls:
                content_blocks.append({"type": "text", "text": "[Image]"})
        if not supports_audio:
            for _ in request.audio_urls:
                content_blocks.append({"type": "text", "text": "[Audio]"})

        return {"role": "user", "content": content_blocks}

    async def _write_tool_result_overflow_file(
        self,
        *,
        tool_call_id: str,
        content: str,
    ) -> str:
        if self.tool_result_overflow_dir is None:
            raise ValueError("tool_result_overflow_dir is not configured")

        overflow_dir = Path(self.tool_result_overflow_dir).resolve(strict=False)
        safe_tool_call_id = (
            "".join(
                ch if ch.isalnum() or ch in {"-", "_", "."} else "_"
                for ch in tool_call_id
            ).strip("._")
            or "tool_call"
        )
        file_name = f"{safe_tool_call_id}_{uuid.uuid4().hex[:8]}.txt"
        overflow_path = overflow_dir / file_name

        def _run() -> str:
            overflow_dir.mkdir(parents=True, exist_ok=True)
            overflow_path.write_text(content, encoding="utf-8")
            return str(overflow_path)

        return await asyncio.to_thread(_run)

    async def _materialize_large_tool_result(
        self,
        *,
        tool_call_id: str,
        content: str,
    ) -> str:
        if self.tool_result_overflow_dir is None or self.read_tool is None:
            return content

        estimated_tokens = self._tool_result_token_counter.count_tokens(
            [Message(role="tool", content=content, tool_call_id=tool_call_id)]
        )
        if estimated_tokens <= self.TOOL_RESULT_MAX_ESTIMATED_TOKENS:
            return content

        preview = self._truncate_tool_result_preview(content, tool_call_id=tool_call_id)
        try:
            overflow_path = await self._write_tool_result_overflow_file(
                tool_call_id=tool_call_id,
                content=content,
            )
        except Exception as exc:
            logger.warning(
                "Failed to spill oversized tool result for %s: %s",
                tool_call_id,
                exc,
                exc_info=True,
            )
            error_notice = (
                "Tool output exceeded the inline result limit "
                f"({estimated_tokens} estimated tokens > "
                f"{self.TOOL_RESULT_MAX_ESTIMATED_TOKENS}) and could not be written "
                f"to `{self.tool_result_overflow_dir}`: {exc}"
            )
            if not preview:
                return error_notice
            return f"{preview}\n\n{error_notice}"

        notice = self.TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE.format(
            overflow_path=overflow_path,
            read_tool_hint=self._read_tool_hint(),
        )
        if not preview:
            return notice
        return f"{preview}\n\n{notice}"

    def _truncate_tool_result_preview(
        self,
        content: str,
        *,
        tool_call_id: str,
    ) -> str:
        preview = content
        while preview:
            estimated_tokens = self._tool_result_token_counter.count_tokens(
                [Message(role="tool", content=preview, tool_call_id=tool_call_id)]
            )
            if estimated_tokens <= self.TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS:
                return preview
            next_len = len(preview) // 2
            if next_len <= 0:
                break
            preview = preview[:next_len]
        return preview

    async def _await_or_stop(
        self,
        awaitable: T.Awaitable[AwaitableResultT],
    ) -> AwaitableResultT | None:
        """Await work while allowing a stop request to cancel it immediately.

        Args:
            awaitable: Provider or context-processing operation to execute.

        Returns:
            The operation result, or None when user cancellation wins the race.

        Raises:
            asyncio.CancelledError: If the outer Agent task is cancelled.
            Exception: Any exception raised by the awaited operation.
        """
        operation_task = asyncio.create_task(awaitable)
        abort_task = asyncio.create_task(self._abort_signal.wait())
        try:
            done, _ = await asyncio.wait(
                {operation_task, abort_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if abort_task in done:
                if not operation_task.done():
                    operation_task.cancel()
                await asyncio.gather(operation_task, return_exceptions=True)
                return None
            return operation_task.result()
        except asyncio.CancelledError:
            if not operation_task.done():
                operation_task.cancel()
            await asyncio.gather(operation_task, return_exceptions=True)
            raise
        finally:
            if not abort_task.done():
                abort_task.cancel()
            await asyncio.gather(abort_task, return_exceptions=True)

    def _companion_source_owner(self):
        """Retain a prepared request's actual owner through asynchronous work.

        Returns:
            The original host, event, hooks and authority, or None for ordinary
            requests without a companion preparation. This stores identity only;
            current source permissions remain checked by HistorySources.

        Raises:
            ValueError: A prepared request's owner was closed, replaced or detached.
        """
        host = getattr(self.run_context.context, "context", None)
        event = getattr(self.run_context.context, "event", None)
        original = getattr(self, "_companion_request_owner", None)
        if original is None:
            if (
                host is None
                or event is None
                or not callable(getattr(event, "get_extra", None))
            ):
                return None
            hooks = getattr(host, "companion_hooks", None)
            if (
                hooks is None
                or getattr(hooks, "active", False) is not True
                or getattr(hooks, "context", None) is not host
                or event.get_extra("_companion_hook_owner") is not hooks
            ):
                return None
            original = host, event, hooks, host.companion
            self._companion_request_owner = original
        original_host, original_event, hooks, authority = original
        if (
            host is not original_host
            or event is not original_event
            or getattr(host, "companion_hooks", None) is not hooks
            or not hooks.active
            or hooks.context is not host
            or event.get_extra("_companion_hook_owner") is not hooks
            or getattr(host, "companion", None) is not authority
        ):
            raise ValueError("Prepared model request owner changed before submission")
        return original

    def _bind_companion_conversation(self, event) -> None:
        cid = self.req.conversation.cid if self.req and self.req.conversation else None
        if isinstance(cid, str) and cid and callable(getattr(event, "set_extra", None)):
            event.set_extra("_companion_conversation_id", cid)

    def _provider_context(self) -> list[Message]:
        """Combine a request projection with new canonical tool or reply messages.

        Returns:
            Provider-only context. Replaced source objects invalidate a previous
            projection; the canonical archive is never overwritten by summaries.
        """
        messages = self.run_context.messages
        prefix = self._context_source_prefix
        if (
            self._context_projection is None
            or len(messages) < len(prefix)
            or any(message is not source for message, source in zip(messages, prefix))
        ):
            return messages
        return self._context_projection + messages[len(prefix) :]

    def _recent_history_view(
        self, messages: list[Message], summarized: list[Message]
    ) -> list[Message]:
        """Select complete recent rounds without mutating stored history.

        Args:
            messages: Canonical history followed by current input and tool messages.
            summarized: Current authorized summary projection of those messages.

        Returns:
            A provider view with the latest 32–55 archived rounds, current
            messages, and verified summaries entirely before the window.

        Notes:
            The window start only moves in coarse steps, so an ordinary new
            round keeps the previous prefix byte-identical. Provider-side
            prefix caches stay valid across those rounds.
        """
        starts = [
            index
            for index, message in enumerate(messages[: self.canonical_prefix_length])
            if message.role == "user"
        ]
        dropped = max(0, (len(starts) - 32) // 24 * 24)
        if not dropped:
            return summarized
        cutoff = starts[dropped]
        preamble = [
            message for message in messages[: starts[0]] if message.role == "system"
        ]
        summaries = []
        if summarized is not messages:
            positions = {id(message): index for index, message in enumerate(messages)}
            next_position = len(messages)
            for message in reversed(summarized):
                position = positions.get(id(message))
                if position is not None:
                    next_position = position
                elif next_position <= cutoff:
                    summaries.append(message)
        return [*preamble, *reversed(summaries), *messages[cutoff:]]

    @property
    def context_is_projected(self) -> bool:
        """Whether last-request occupancy describes a projection of canonical history.

        Returns:
            True when the provider used a truncated, summarized, or modified
            view compared to the canonical records being saved.
        """
        current = self._provider_context()
        original = self.run_context.messages
        if len(current) != len(original):
            return True
        return any(
            projected is not canonical
            and (
                projected.role != canonical.role
                or projected.content != canonical.content
            )
            for projected, canonical in zip(current, original)
        )

    async def _iter_llm_responses(
        self,
        *,
        include_model: bool = True,
        payload_override: dict | None = None,
        retry_request: bool = False,
    ) -> T.AsyncGenerator[LLMResponse, None]:
        """Yields chunks *and* a final LLMResponse."""
        preparation_started = time.monotonic()
        provider_view_ms = 0.0
        context_sanitize_ms = 0.0
        tool_prepare_ms = 0.0
        ctx = getattr(self.run_context, "context", None)
        runner_event = getattr(ctx, "event", None)
        trace = getattr(runner_event, "trace", None)
        contexts = (
            payload_override.get("contexts", self._provider_context())
            if payload_override
            else self._provider_context()
        )
        source_owner = self._companion_source_owner()
        source_guarded = source_owner is not None
        if source_guarded:
            view_started = time.monotonic()
            host, event, _hooks, authority = source_owner
            self._bind_companion_conversation(event)
            from astrbot.core.companion.history import StaleInjectedEvidenceError

            history_cap = 160
            try:
                authorized = await self._await_or_stop(
                    authority.history.provider_view(
                        event,
                        contexts,
                        record_exposure=True,
                        max_messages=history_cap,
                        window_stride=48,
                    )
                )
            except StaleInjectedEvidenceError:
                hooks = getattr(host, "companion_hooks", None)
                refresh = getattr(hooks, "refresh_stale_injected_context", None)
                if not callable(refresh):
                    raise
                refreshed = await self._await_or_stop(refresh(event))
                if refreshed is None:
                    return
                if not refreshed:
                    raise
                authorized = await self._await_or_stop(
                    authority.history.provider_view(
                        event,
                        contexts,
                        record_exposure=True,
                        max_messages=history_cap,
                        window_stride=48,
                    )
                )
            if authorized is None:
                return
            self._companion_source_owner()
            if authorized is not contexts and not payload_override:
                self._context_projection = list(authorized)
                self._context_source_prefix = tuple(self.run_context.messages)
            contexts = authorized
            provider_view_ms = (time.monotonic() - view_started) * 1000
        scheduled = isinstance(runner_event, CronMessageEvent)
        sanitize_started = time.monotonic()
        inserted_rows = []
        outgoing_context = self._sanitize_contexts_for_provider(
            contexts,
            inserted_rows=inserted_rows,
            current_visual_text=(event.get_message_str() or "")
            if source_guarded
            else ""
            if scheduled
            else None,
        )
        if source_guarded and event.get_extra("_timeline_owner"):
            from astrbot.core.companion.turn_timeline import project

            outgoing_context = project(
                event, outgoing_context, contexts, inserted_rows=inserted_rows
            )
        if payload_override is None or payload_override.get(
            "_apply_reply_envelope_anchor"
        ):
            outgoing_context = self._append_wire_reply_envelope_anchor(
                outgoing_context, runner_event
            )
        context_sanitize_ms = (time.monotonic() - sanitize_started) * 1000
        tool_prepare_started = time.monotonic()
        payload = {
            "contexts": outgoing_context,
            "func_tool": self._func_tool_for_provider(),
            "session_id": self.req.session_id,
            "conversation_id": (
                self.req.conversation.cid if self.req.conversation else None
            ),
            "extra_user_content_parts": self.req.extra_user_content_parts,  # list[ContentPart]
            "abort_signal": self._abort_signal,
            "request_max_retries": self.request_max_retries,
        }
        if source_guarded or scheduled:
            payload["_authoritative_history"] = True
            if source_guarded:
                epoch = event.get_extra("_companion_agy_authority_epoch")
                if isinstance(epoch, str) and epoch:
                    payload["_authoritative_epoch"] = epoch
            elif scheduled and runner_event is not None:
                run_id = runner_event.get_extra("_cron_agy_run_id")
                if not isinstance(run_id, str) or not run_id:
                    run_id = uuid.uuid4().hex[:12]
                    runner_event.set_extra("_cron_agy_run_id", run_id)
                payload["_authoritative_run_id"] = run_id
        if include_model:
            # For primary provider we keep explicit model selection if provided.
            payload["model"] = self.req.model
        if payload_override:
            payload.update(
                {
                    key: value
                    for key, value in payload_override.items()
                    if key not in {"contexts", "_apply_reply_envelope_anchor"}
                }
            )
        self._reply_drawing_tools = frozenset()
        if source_owner is not None and not scheduled and self._request_replay_enabled:
            from astrbot.core.companion.drawing import (
                REPLY_DRAWING_INSTRUCTION,
                REPLY_DRAWING_TOOLS,
                HostDrawing,
            )
            from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool
            from astrbot.core.provider.sources.agy_cli_session import is_agy_cli_model

            event.set_extra("_companion_reply_drawing_binding", None)
            model = payload.get("model") or self.provider.get_model()
            drawing = getattr(host, "companion_drawing", None)
            if (
                is_agy_cli_model(model)
                and model.split("/", 1)[1].lower().startswith("gemini")
                and isinstance(drawing, HostDrawing)
                and drawing.context is host
                and event.get_extra("_companion_filter_factory") is not None
            ):
                original_tools = self._skill_like_raw_tool_set or self.req.func_tool
                drawing_tools = set()
                for tool in original_tools or ():
                    if tool.name not in REPLY_DRAWING_TOOLS or not tool.active:
                        continue
                    concrete = (
                        tool._wrapped
                        if isinstance(tool, _PermissionGuardedTool)
                        else tool
                    )
                    handler = concrete.handler
                    owner = getattr(handler, "__self__", None)
                    if isinstance(handler, partial):
                        owner = getattr(handler.func, "__self__", None) or next(
                            iter(handler.args), None
                        )
                    if (
                        getattr(getattr(owner, "services", None), "drawing", None)
                        is drawing
                    ):
                        drawing_tools.add(tool.name)
                self._reply_drawing_tools = frozenset(drawing_tools)
                projected_tools = payload.get("func_tool")
                enabled = self._reply_drawing_tools.intersection(
                    projected_tools.names() if projected_tools else ()
                )
                if enabled:
                    payload["func_tool"] = ToolSet(
                        [tool for tool in projected_tools if tool.name not in enabled]
                    )
                if enabled and (
                    payload_override is None
                    or payload_override.get("_apply_reply_envelope_anchor")
                ):
                    modes = frozenset(REPLY_DRAWING_TOOLS[name] for name in enabled)
                    instruction = REPLY_DRAWING_INSTRUCTION.format(
                        modes=", ".join(sorted(modes))
                    )
                    wire = self.provider._ensure_message_to_dicts(outgoing_context)
                    if (
                        wire
                        and wire[0].get("role") == "system"
                        and isinstance(wire[0].get("content"), str)
                    ):
                        payload["contexts"] = [
                            {**wire[0], "content": wire[0]["content"] + instruction},
                            *wire[1:],
                        ]
                    else:
                        payload["system_prompt"] = instruction
                    manager = host.get_llm_tool_manager()
                    run_context = self.run_context

                    async def authorize_tool(tool_name):
                        return (
                            await manager._check_tool_permission(tool_name, run_context)
                            is None
                        )

                    event.set_extra(
                        "_companion_reply_drawing_binding",
                        (drawing, payload["conversation_id"], modes, authorize_tool),
                    )
        set_event_extra = getattr(runner_event, "set_extra", None)
        if callable(set_event_extra):
            from astrbot.core.companion.prompt_cache import measure_canonical_prefix

            try:
                prefix_len: int | None = measure_canonical_prefix(payload)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Skipping canonical prefix length measurement (%s).",
                    type(exc).__name__,
                )
                prefix_len = None
            set_event_extra("_companion_canonical_prefix_length", prefix_len)
            if self._request_replay_enabled:
                # Replay the actual provider request, including current tool results.
                set_event_extra("llm_current_request", (self.provider, payload))
        tool_prepare_ms = (time.monotonic() - tool_prepare_started) * 1000

        native_media = self.req.native_chat_media
        media_projection_ms = 0.0
        main_timing = self.main_turn_timing
        provider_timing: dict[str, float] = {}
        stream_final_received = False

        @contextmanager
        def capture_provider_timing(adapter_started, *, native_retry=False):
            nonlocal provider_timing
            attempt_bucket = (
                "tool_continuation_attempts"
                if getattr(self, "_timing_tool_steps", 0) > 0
                else "initial_attempts"
            )
            self._record_attempt_counter("upstream_attempts")
            self._record_attempt_counter(attempt_bucket)
            if main_timing is None:
                try:
                    yield
                except (asyncio.CancelledError, GeneratorExit):
                    if not stream_final_received:
                        self._record_attempt_counter("cancelled_after_submit")
                    raise
                return
            from astrbot.core.provider.sources.openai_source import (
                chat_completion_timing,
            )

            # Detached transport callbacks must not update a later attempt.
            provider_timing = {"adapter_started": adapter_started}
            from astrbot.core.utils.turn_timing import get_turn_timing

            carrier = get_turn_timing(runner_event)
            totals = main_timing[1]
            attempt_no = int(totals.get("model_requests", 0)) + 1
            totals["model_requests"] = attempt_no
            token = chat_completion_timing.set(provider_timing)
            status = "ok"
            try:
                yield
            except (asyncio.CancelledError, GeneratorExit):
                if not stream_final_received:
                    status = "cancelled"
                    self._record_attempt_counter("cancelled_after_submit")
                raise
            except BaseException:
                status = "error"
                raise
            finally:
                chat_completion_timing.reset(token)
                if (
                    carrier is not None
                    and carrier.enabled
                    and carrier.turn_id == main_timing[0]
                ):
                    with suppress(Exception):
                        started = provider_timing.get("transport_started")
                        first = provider_timing.get("first_token_received")
                        carrier.record_transport_meta(
                            stream_attempt=attempt_no,
                            retry_scope=(
                                "runner_media_fallback"
                                if native_retry
                                else ("runner_retry" if retry_request else "none")
                            ),
                            overwrite=bool(native_retry or retry_request),
                        )
                        carrier.record_attempt(
                            kind="model",
                            ttfb_ms=provider_timing.get("ttfb_ms"),
                            request_sent_ms=provider_timing.get("request_sent_ms"),
                            first_text_ms=provider_timing.get("first_text_ms"),
                            mode=carrier.mode,
                            attempt_no=attempt_no,
                            duration_ms=(time.monotonic() - adapter_started) * 1000,
                            ttft_ms=(first - started) * 1000
                            if first is not None and started is not None
                            else None,
                            status=status,
                            is_retry=retry_request or native_retry,
                            tool_loop_step=getattr(self, "_timing_tool_steps", 0),
                        )

        def trace_first_response(claim_started, adapter_started, retry_timing):
            response_at = time.monotonic()
            durations = {
                "pre_transport_ms": (claim_started - preparation_started) * 1000,
                **({"provider_view_ms": provider_view_ms} if provider_view_ms else {}),
                **(
                    {"context_sanitize_ms": context_sanitize_ms}
                    if context_sanitize_ms
                    else {}
                ),
                **({"tool_prepare_ms": tool_prepare_ms} if tool_prepare_ms else {}),
                "input_claim_ms": (adapter_started - claim_started) * 1000
                - media_projection_ms,
                "adapter_response_ms": (response_at - adapter_started) * 1000,
            }
            if retry_timing is not None:
                retry_started, retry_adapter_started = retry_timing
                durations["native_rejection_ms"] = (
                    retry_started - adapter_started
                ) * 1000
                durations["fallback_preparation_ms"] = (
                    retry_adapter_started - retry_started
                ) * 1000
                durations["adapter_response_ms"] = (
                    response_at - retry_adapter_started
                ) * 1000
            if media_projection_ms:
                durations["media_projection_ms"] = media_projection_ms
            if (
                transport_started := provider_timing.get("transport_started")
            ) is not None:
                durations["provider_payload_prepare_ms"] = provider_timing[
                    "provider_payload_prepare_ms"
                ]
                if (
                    received := provider_timing.get("first_token_received")
                ) is not None:
                    durations["ttft_ms"] = (received - transport_started) * 1000
                elif (received := provider_timing.get("response_received")) is not None:
                    durations["upstream_response_ms"] = (
                        received - transport_started
                    ) * 1000
            if main_timing is not None:
                timing_id, totals = main_timing
                for key, duration in durations.items():
                    if key in ("ttft_ms", "upstream_response_ms"):
                        totals.setdefault(key, duration)
                    else:
                        totals[key] = totals.get(key, 0) + duration
            else:
                timing_id = (
                    (native_media.trace_id if native_media is not None else "")
                    or getattr(runner_event, "qq_timing_id", "")
                    or "-"
                )
            if trace is not None:
                trace.record("model_adapter_first_response", **durations)
            if retry_timing is not None and native_media and timing_id != "-":
                logger.info(
                    "QQ media fallback response %s timings (ms): %s",
                    timing_id,
                    {key: round(value) for key, value in durations.items()},
                )
            elif source_guarded and (
                durations["pre_transport_ms"] + durations["input_claim_ms"] >= 3000
                or media_projection_ms + (response_at - adapter_started) * 1000 >= 10000
            ):
                logger.info(
                    "Slow model adapter timings (ms): %s id=%s",
                    {key: round(value) for key, value in durations.items()},
                    timing_id,
                )

        async def media_payload(*, force_fallback=False):
            nonlocal media_projection_ms
            if native_media is None:
                return payload, False
            projection_started = time.monotonic()
            outgoing, native = await native_media.payload(
                self.provider, payload, force_fallback=force_fallback, canonical_contexts=contexts
            )
            if source_guarded and not native:
                self._bind_companion_conversation(event)
                current = await authority.history.provider_view(
                    event,
                    contexts,
                    record_exposure=True,
                    max_messages=160,
                    window_stride=48,
                )
                self._companion_source_owner()
                if current is not contexts:
                    raise ValueError(
                        "Original context sources changed before media fallback"
                    )
            if not force_fallback:
                media_projection_ms = (time.monotonic() - projection_started) * 1000
            return outgoing, native

        async def prepare_transport(*, force_fallback=False):
            prepare = (
                partial(media_payload, force_fallback=True)
                if force_fallback
                else media_payload
            )
            if self._host_input_submission is None:
                result = await prepare()
            else:
                result = await self._host_input_submission.begin_transport(
                    self, prepare=prepare
                )
            if (
                result is not None
                and source_guarded
                and event.get_extra("_timeline_owner")
            ):
                from astrbot.core.companion.turn_timeline import trace_attempt

                trace_attempt(
                    event, self.provider, result[0], self.streaming, force_fallback
                )
            if result is not None and source_guarded:
                with suppress(Exception):
                    _hooks.record_rerank_context(event, result[0])
            return result

        if self.streaming:

            async def guarded_stream():
                claim_started = time.monotonic()
                prepared = await prepare_transport()
                if prepared is None:
                    return
                outgoing, native = prepared
                adapter_started = time.monotonic()
                first_response = True
                retry_timing = None

                for force_fallback in (False, True):
                    nonlocal stream_final_received
                    stream_final_received = False
                    if force_fallback:
                        retry_started = time.monotonic()
                        prepared = await prepare_transport(force_fallback=True)
                        if prepared is None:
                            return
                        outgoing, native = prepared
                        retry_timing = (retry_started, time.monotonic())
                    try:
                        with capture_provider_timing(
                            retry_timing[1] if retry_timing else adapter_started,
                            native_retry=force_fallback,
                        ):
                            async with aclosing(
                                self.provider.text_chat_stream(**outgoing)
                            ) as responses:
                                async for response in responses:
                                    if first_response:
                                        trace_first_response(
                                            claim_started, adapter_started, retry_timing
                                        )
                                        first_response = False
                                    # A provider can reuse its response object. Keep
                                    # queued chunks stable while prefetching the final.
                                    if response.is_chunk:
                                        response = copy.copy(response)
                                    else:
                                        stream_final_received = True
                                    yield response
                    except Exception as exc:
                        if not (native and first_response and media_rejected(exc)):
                            raise
                    else:
                        return

            previous_text = ""
            previous_reasoning = ""
            previous_usage = TokenUsage()
            previous_context_usage: TokenUsage | None = None
            for continuation in range(3):
                stream = None
                final_response = None
                stream_usage: TokenUsage | None = None
                stream_closed = False
                try:
                    if continuation and source_guarded:
                        self._companion_source_owner()
                        self._bind_companion_conversation(event)
                        current = await self._await_or_stop(
                            authority.history.provider_view(
                                event,
                                contexts,
                                record_exposure=True,
                                max_messages=160,
                                window_stride=48,
                            )
                        )
                        if current is None:
                            return
                        self._companion_source_owner()
                        if current is not contexts:
                            raise ValueError(
                                "Original context sources changed before model continuation"
                            )
                    # Check native authority in the task that actually opens the stream.
                    stream = iterate_in_task(guarded_stream(), prefetch=8)
                    while True:
                        try:
                            resp = await self._await_or_stop(anext(stream))  # type: ignore
                        except StopAsyncIteration:
                            break
                        if resp is None:
                            return
                        if resp.usage is not None:
                            stream_usage = resp.usage
                        if resp.is_chunk:
                            yield resp
                        else:
                            final_response = resp
                            break
                except (asyncio.CancelledError, GeneratorExit, NativeInputRecalled):
                    stream_closed = True
                    raise
                except Exception as exc:
                    error_usage = getattr(exc, "usage", None) or stream_usage
                    stream_usage = error_usage
                    if error_usage is not None or previous_text:
                        try:
                            exc.usage = (  # type: ignore[attr-defined]
                                previous_usage + (error_usage or TokenUsage())
                                if previous_text
                                else error_usage
                            )
                            if previous_text:
                                exc.context_usage = (  # type: ignore[attr-defined]
                                    error_usage or previous_context_usage
                                )
                        except Exception:
                            pass
                    raise
                finally:
                    if stream is not None:
                        await self._close_executor(stream)
                    if final_response is None and (
                        stream_closed or self._is_stop_requested()
                    ):
                        latest_usage = stream_usage or previous_context_usage
                        if latest_usage is not None:
                            self._record_model_usage(
                                previous_usage + (stream_usage or TokenUsage()),
                                latest_usage,
                            )
                if final_response is None:
                    if self._is_stop_requested():
                        return
                    stream_err = RuntimeError(
                        "The model stream ended without a final response; "
                        "the reply may be incomplete."
                    )
                    if stream_usage is not None or previous_text:
                        stream_err.usage = (  # type: ignore[attr-defined]
                            previous_usage + (stream_usage or TokenUsage())
                            if previous_text
                            else stream_usage
                        )
                    if previous_text:
                        stream_err.context_usage = (  # type: ignore[attr-defined]
                            stream_usage or previous_context_usage
                        )
                    raise stream_err
                resp = final_response
                if resp.usage is None and stream_usage is not None:
                    resp.usage = stream_usage
                raw = resp.raw_completion
                choices = getattr(raw, "choices", None)
                candidates = getattr(raw, "candidates", None)
                reason = (
                    resp.finish_reason
                    or getattr(raw, "stop_reason", None)
                    or (getattr(choices[0], "finish_reason", None) if choices else None)
                    or (
                        getattr(candidates[0], "finish_reason", None)
                        if candidates
                        else None
                    )
                )
                reason = str(getattr(reason, "value", reason)).lower()
                text = resp.completion_text or ""
                logger.debug(
                    "Model stream ended: finish_reason=%s, text_chars=%s, continuation=%s, tool_calls=%s",
                    reason,
                    len(text),
                    continuation,
                    len(resp.tools_call_name),
                )
                output_limited = reason in OUTPUT_LIMIT_FINISH_REASONS
                if output_limited:
                    resp.finish_reason = reason
                # Only output-limit truncations continue automatically; stream EOF must not replay.
                truncated = output_limited
                if truncated and continuation >= 2:
                    logger.warning(
                        "Streaming reply is still truncated after two continuations."
                    )
                can_continue = (
                    truncated
                    and continuation < 2
                    and resp.role == "assistant"
                    and text.strip()
                    and not resp.tools_call_name
                    and not self._is_stop_requested()
                    and (
                        not resp.result_chain
                        or all(
                            isinstance(comp, Plain) for comp in resp.result_chain.chain
                        )
                    )
                )
                if can_continue:
                    logger.info(
                        "Continuing truncated streaming reply (%s/2).", continuation + 1
                    )
                    previous_text += text
                    previous_reasoning += resp.reasoning_content or ""
                    previous_usage += resp.usage or TokenUsage()
                    previous_context_usage = (
                        resp.context_usage or resp.usage or TokenUsage()
                    )
                    payload["contexts"] = [
                        *payload["contexts"],
                        {"role": "assistant", "content": text},
                        {
                            "role": "user",
                            "content": (
                                "Continue exactly where the preceding response was cut off. "
                                "Output only the missing remainder; do not repeat or summarize "
                                "earlier text, add a preamble, or call tools."
                            ),
                        },
                    ]
                    payload["func_tool"] = None
                    payload["extra_user_content_parts"] = []
                    continue
                if reason == "incomplete_stream":
                    resp.role = "err"
                    resp.result_chain = None
                    resp.completion_text = "生成连接提前中断，回复未能完整生成。"
                    resp.tools_call_name, resp.tools_call_args, resp.tools_call_ids = (
                        [],
                        [],
                        [],
                    )
                    resp.reasoning_content = None
                    resp.reasoning_signature = None
                    if previous_text:
                        resp.context_usage = resp.usage or TokenUsage()
                        resp.usage = previous_usage + (resp.usage or TokenUsage())
                    yield resp
                    return
                if previous_text:
                    resp.result_chain = MessageChain().message(previous_text + text)
                    resp.reasoning_content = previous_reasoning + (
                        resp.reasoning_content or ""
                    )
                    resp.reasoning_signature = None
                    if resp.context_usage is None:
                        resp.context_usage = resp.usage or TokenUsage()
                    resp.usage = previous_usage + (resp.usage or TokenUsage())
                yield resp
                return
        else:

            async def guarded_completion():
                claim_started = time.monotonic()
                prepared = await prepare_transport()
                if prepared is None:
                    return None
                outgoing, native = prepared
                adapter_started = time.monotonic()
                retry_timing = None
                try:
                    with capture_provider_timing(adapter_started):
                        response = await self.provider.text_chat(**outgoing)
                except Exception as exc:
                    if not (native and media_rejected(exc)):
                        raise
                    retry_started = time.monotonic()
                    prepared = await prepare_transport(force_fallback=True)
                    if prepared is None:
                        return None
                    outgoing, _ = prepared
                    retry_timing = (retry_started, time.monotonic())
                    with capture_provider_timing(retry_timing[1], native_retry=True):
                        response = await self.provider.text_chat(**outgoing)
                if response is not None:
                    trace_first_response(claim_started, adapter_started, retry_timing)
                return response

            resp = await self._await_or_stop(guarded_completion())
            if resp is not None:
                yield resp

    @classmethod
    def _is_rate_limit_exception(cls, exc: BaseException) -> bool:
        return _is_shared_rate_limit_error(exc)

    @classmethod
    def _record_provider_request_error(
        cls, provider_id: str, exc: Exception, *, tool_requery: bool = False
    ) -> None:
        """Record cooldown for future turns independently of replay eligibility.

        Args:
            provider_id: Active route, including a selected fallback.
            exc: Failed request or stream. Never log the upstream body.
            tool_requery: Whether the request was for tool parameters.
        """
        status = getattr(exc, "status_code", None) or getattr(
            getattr(exc, "response", None), "status_code", None
        )
        detail = f" (status={status})" if isinstance(status, int) else ""
        if cls._is_rate_limit_exception(exc):
            duration = cls._mark_provider_rate_limited(provider_id, exc)
            detail += f" rate_limit=True cooldown_s={duration:.0f}"
        logger.warning(
            "%s request error: %s%s",
            "Tool re-query" if tool_requery else f"Chat Model {provider_id}",
            type(exc).__name__,
            detail,
        )

    @classmethod
    def _extract_retry_after_seconds(cls, exc: BaseException) -> float | None:
        return _parse_shared_retry_after_seconds(
            exc,
            min_s=cls.RATE_LIMIT_COOLDOWN_MIN_S,
            max_s=cls.RATE_LIMIT_COOLDOWN_MAX_S,
        )

    @classmethod
    def _mark_provider_rate_limited(cls, provider_id: str, exc: BaseException) -> float:
        return _mark_shared_provider_rate_limited(
            provider_id,
            exc,
            default_s=cls.RATE_LIMIT_COOLDOWN_DEFAULT_S,
            min_s=cls.RATE_LIMIT_COOLDOWN_MIN_S,
            max_s=cls.RATE_LIMIT_COOLDOWN_MAX_S,
            table=cls._provider_rate_limit_until,
        )

    @classmethod
    def _clear_provider_rate_limit(cls, provider_id: str) -> None:
        _clear_shared_provider_rate_limit(
            provider_id, table=cls._provider_rate_limit_until
        )

    @classmethod
    def _clear_all_rate_limit_cooldowns(cls) -> None:
        _clear_shared_rate_limit_cooldowns(table=cls._provider_rate_limit_until)

    @classmethod
    def _order_candidates_for_rate_limit(
        cls, candidates: list[Provider]
    ) -> tuple[list[Provider], float]:
        if len(candidates) <= 1:
            return candidates, 0.0
        now = time.monotonic()
        expired = [
            pid for pid, until in cls._provider_rate_limit_until.items() if until <= now
        ]
        for pid in expired:
            cls._provider_rate_limit_until.pop(pid, None)
        ready: list[Provider] = []
        cooled: list[Provider] = []
        for candidate in candidates:
            cid = str(candidate.provider_config.get("id", "") or "")
            if cid and cls._provider_rate_limit_until.get(cid, 0.0) > now:
                cooled.append(candidate)
            else:
                ready.append(candidate)
        if not cooled:
            return candidates, 0.0
        if not ready:
            # Keep foreground chat usable even when every route is cooling.
            cooled.sort(
                key=lambda p: cls._provider_rate_limit_until[
                    str(p.provider_config["id"])
                ]
            )
        primary_id = str(candidates[0].provider_config.get("id") or "")
        primary_remaining = max(
            0.0, cls._provider_rate_limit_until.get(primary_id, 0.0) - now
        )
        return [*ready, *cooled], primary_remaining

    async def _rebind_provider_override_for_candidate(
        self,
        candidate: Provider,
        *,
        is_primary: bool,
    ) -> dict[str, T.Any] | None:
        """Retire prior provider overrides and re-apply override handlers for candidate.

        Args:
            candidate: Target provider selected for the upcoming attempt.
            is_primary: Whether `candidate` is the original primary provider.

        Returns:
            Optional `payload_override` dict when an override handler modified
            the isolated request copy (e.g. non-Gemini -> Gemini fallback).
        """
        ctx = getattr(self.run_context, "context", None)
        event = getattr(ctx, "event", None)
        if (
            event is None
            or not callable(getattr(event, "get_extra", None))
            or not callable(getattr(event, "set_extra", None))
        ):
            return None

        old_override = event.get_extra("_gemini_reborn_override")
        if old_override is not None and hasattr(old_override, "finished"):
            old_override.finished = True
        event.set_extra("_gemini_reborn_override", None)

        if self.req is None:
            return None

        orig_system = str(getattr(self.req, "system_prompt", "") or "")
        orig_contexts = list(getattr(self.req, "contexts", None) or [])
        orig_extra_parts = list(
            getattr(self.req, "extra_user_content_parts", None) or []
        )

        req_copy = copy.copy(self.req)
        if isinstance(getattr(self.req, "contexts", None), (list, tuple)):
            req_copy.contexts = list(self.req.contexts)
        if isinstance(
            getattr(self.req, "extra_user_content_parts", None), (list, tuple)
        ):
            req_copy.extra_user_content_parts = list(self.req.extra_user_content_parts)
        if not is_primary:
            try:
                req_copy.model = candidate.get_model()
            except Exception:
                req_copy.model = None

        original_extra_provider = event.get_extra("_companion_chat_provider")
        event.set_extra("_companion_chat_provider", candidate)
        try:
            from astrbot.core.star.star_handler import (
                EventType,
                star_handlers_registry,
            )

            plugins_name = getattr(event, "plugins_name", None)
            handlers = star_handlers_registry.get_handlers_by_event_type(
                EventType.OnLLMRequestEvent,
                plugins_name=plugins_name,
            )
            for handler in handlers:
                inst = getattr(handler.handler, "__self__", None)
                if inst is None or not hasattr(inst, "_provider_overrides"):
                    continue
                try:
                    await handler.handler(event, req_copy)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Fallback provider override handler %s failed: %s",
                        handler.handler_name,
                        exc,
                        exc_info=True,
                    )
        finally:
            event.set_extra("_companion_chat_provider", original_extra_provider)

        self._request_replay_enabled = bool(
            event.get_extra("llm_response_filter_enabled") is True
            and callable(event.get_extra("llm_response_filter_factory"))
        )

        new_system = str(getattr(req_copy, "system_prompt", "") or "")
        new_contexts = list(getattr(req_copy, "contexts", None) or [])
        new_extra_parts = list(
            getattr(req_copy, "extra_user_content_parts", None) or []
        )
        orig_ctx_ids = {id(item) for item in orig_contexts}
        added_turns = [item for item in new_contexts if id(item) not in orig_ctx_ids]
        orig_part_ids = {id(part) for part in orig_extra_parts}
        added_parts = [
            part for part in new_extra_parts if id(part) not in orig_part_ids
        ]

        if new_system == orig_system and not added_turns and not added_parts:
            return None

        override_contexts = list(self._provider_context())
        if new_system != orig_system:
            if override_contexts and override_contexts[0].role == "system":
                cur_sys = override_contexts[0].content
                if (
                    orig_system
                    and new_system.startswith(orig_system)
                    and isinstance(cur_sys, str)
                ):
                    updated_sys = cur_sys + new_system[len(orig_system) :]
                else:
                    updated_sys = new_system
                override_contexts[0] = override_contexts[0].model_copy(
                    update={"content": updated_sys}
                )
            else:
                override_contexts.insert(0, Message(role="system", content=new_system))

        insert_idx = 0
        while (
            insert_idx < len(override_contexts)
            and override_contexts[insert_idx].role == "system"
        ):
            insert_idx += 1

        converted_turns: list[Message] = []
        if added_turns:
            for item in added_turns:
                if isinstance(item, Message):
                    msg = item.model_copy(deep=True)
                    if getattr(item, "_no_save", False):
                        msg._no_save = True
                else:
                    msg = Message.model_validate(item)
                    if isinstance(item, dict) and item.get("_no_save"):
                        msg._no_save = True
                converted_turns.append(msg)
            override_contexts[insert_idx:insert_idx] = converted_turns

        if added_parts:
            copied_parts = []
            for part in added_parts:
                if isinstance(part, dict):
                    tp = TextPart(text=str(part.get("text", "") or ""))
                    if part.get("_no_save"):
                        tp.mark_as_temp()
                    copied_parts.append(tp)
                else:
                    copied_part = part.model_copy(deep=True)
                    if getattr(part, "_no_save", False):
                        copied_part.mark_as_temp()
                    copied_parts.append(copied_part)
            min_user_idx = insert_idx + len(converted_turns) if converted_turns else 0
            user_idx = next(
                (
                    idx_u
                    for idx_u in range(len(override_contexts) - 1, min_user_idx - 1, -1)
                    if override_contexts[idx_u].role == "user"
                ),
                None,
            )
            if user_idx is not None:
                target_msg = override_contexts[user_idx]
                cur_content = target_msg.content
                if isinstance(cur_content, str):
                    cur_list = [TextPart(text=cur_content)]
                elif isinstance(cur_content, list):
                    cur_list = list(cur_content)
                else:
                    cur_list = []
                updated_user = target_msg.model_copy(
                    update={"content": cur_list + copied_parts}
                )
                if getattr(target_msg, "_no_save", False):
                    updated_user._no_save = True
                override_contexts[user_idx] = updated_user
            else:
                extra_msg = Message(role="user", content=copied_parts)
                extra_msg._no_save = True
                override_contexts.append(extra_msg)

        return {
            "contexts": override_contexts,
            "extra_user_content_parts": new_extra_parts,
            "_apply_reply_envelope_anchor": True,
        }

    async def _iter_llm_responses_with_fallback(
        self,
    ) -> T.AsyncGenerator[LLMResponse, None]:
        """Wrap _iter_llm_responses with provider fallback handling."""
        if not self._provider_context():
            logger.warning(
                "Skipping LLM request because no messages remain after agent/request "
                "hooks and context processing."
            )
            yield LLMResponse(
                role="err",
                completion_text="No messages remain for the LLM request.",
            )
            return

        # A tool step can leave self.provider bound to the previous fallback.
        primary_provider = (
            getattr(self, "_selected_chat_provider", None) or self.provider
        )
        raw_candidates: list[Provider] = []
        seen_ids: set[str] = set()
        seen_objects: set[int] = set()
        for provider in (primary_provider, *self.fallback_providers):
            pid = str(provider.provider_config.get("id") or "")
            if id(provider) in seen_objects or (pid and pid in seen_ids):
                continue
            raw_candidates.append(provider)
            seen_objects.add(id(provider))
            if pid:
                seen_ids.add(pid)
        candidates, primary_cooldown_remaining = self._order_candidates_for_rate_limit(
            raw_candidates
        )
        if primary_cooldown_remaining > 0 and candidates[0] is not primary_provider:
            self._record_attempt_counter("cooldown_skips")
            logger.warning(
                "Primary chat provider %s is in 429 cooldown (%.0fs remaining); "
                "preferring fallback chat provider: %s",
                primary_provider.provider_config.get("id", "<unknown>"),
                primary_cooldown_remaining,
                candidates[0].provider_config.get("id", "<unknown>"),
            )
        total_candidates = len(candidates)
        payload_override: dict[str, T.Any] | None = None
        last_exception: Exception | None = None
        last_err_response: LLMResponse | None = None

        for idx, candidate in enumerate(candidates):
            if self._is_stop_requested():
                return
            candidate_id = candidate.provider_config.get("id", "<unknown>")
            is_last_candidate = idx == total_candidates - 1
            is_primary = candidate is primary_provider
            if idx > 0:
                self._record_attempt_counter("fallback_switches")
                previous_id = candidates[idx - 1].provider_config.get("id")
                if previous_id and candidate_id and previous_id != candidate_id:
                    logger.warning(
                        "Switched from %s to %s chat provider: %s",
                        previous_id,
                        "primary" if is_primary else "fallback",
                        candidate_id,
                    )
            if not is_primary or candidate is not self.provider:
                payload_override = await self._rebind_provider_override_for_candidate(
                    candidate,
                    is_primary=is_primary,
                )
            self.provider = candidate
            has_stream_output = False
            stream_usage: TokenUsage | None = None
            closing = False
            try:
                retrying = AsyncRetrying(
                    retry=retry_if_exception(
                        lambda exc: (
                            isinstance(exc, EmptyModelOutputError)
                            and not has_stream_output
                            and not closing
                        )
                    ),
                    stop=stop_after_attempt(self.EMPTY_OUTPUT_RETRY_ATTEMPTS),
                    wait=wait_exponential(
                        multiplier=1,
                        min=self.EMPTY_OUTPUT_RETRY_WAIT_MIN_S,
                        max=self.EMPTY_OUTPUT_RETRY_WAIT_MAX_S,
                    ),
                    reraise=True,
                )

                async for attempt in retrying:
                    if self._is_stop_requested():
                        return
                    has_stream_output = False
                    stream_usage = None
                    closing = False
                    with attempt:
                        try:
                            async with aclosing(
                                self._iter_llm_responses(
                                    include_model=is_primary,
                                    payload_override=payload_override,
                                    retry_request=(not is_primary)
                                    or idx > 0
                                    or attempt.retry_state.attempt_number > 1,
                                )
                            ) as responses:
                                async for resp in responses:
                                    if resp.usage is not None:
                                        stream_usage = resp.usage
                                    if resp.is_chunk:
                                        chunk_has_output = bool(
                                            resp.completion_text
                                            or resp.reasoning_content
                                            or resp.result_chain
                                            or resp.tools_call_name
                                        )
                                        if chunk_has_output and not has_stream_output:
                                            self._clear_provider_rate_limit(
                                                candidate_id
                                            )
                                        has_stream_output = (
                                            has_stream_output or chunk_has_output
                                        )
                                        try:
                                            yield resp
                                        except GeneratorExit:
                                            closing = True
                                            raise
                                        continue

                                    if resp.finish_reason in {
                                        "incomplete_stream",
                                        "agy_agent_error",
                                        "provider_region_unsupported",
                                        "content_blocked",
                                    }:
                                        # Terminal transport and content outcomes must not replay.
                                        yield resp
                                        return
                                    if (
                                        resp.role == "err"
                                        and not has_stream_output
                                        and (not is_last_candidate)
                                    ):
                                        last_err_response = resp
                                        logger.warning(
                                            "Chat Model %s returns error response, trying fallback to next provider.",
                                            candidate_id,
                                        )
                                        break

                                    if resp.role == "err" and not resp.finish_reason:
                                        resp.finish_reason = (
                                            "stream_interrupted"
                                            if has_stream_output
                                            else "provider_error"
                                        )
                                    if resp.role != "err":
                                        self._clear_provider_rate_limit(candidate_id)
                                    self._sanitize_malformed_tool_calls(resp)
                                    # Closing after the terminal result is success.
                                    # Do not let the retry state retain an exception
                                    # traceback through the complete caller stack.
                                    try:
                                        yield resp
                                    except GeneratorExit:
                                        closing = True
                                        return
                                    return

                            if has_stream_output:
                                return
                        except EmptyModelOutputError as exc:
                            usage = exc.usage or stream_usage
                            if usage is not None and usage.total > 0:
                                yield LLMResponse(
                                    role="err",
                                    completion_text="模型未返回可用回复。",
                                    usage=usage,
                                    context_usage=getattr(exc, "context_usage", None),
                                    finish_reason="stream_interrupted"
                                    if has_stream_output
                                    else "provider_error",
                                )
                                return
                            if has_stream_output:
                                logger.warning(
                                    "Chat Model %s returned empty output after streaming started; skipping empty-output retry.",
                                    candidate_id,
                                )
                            else:
                                logger.warning(
                                    "Chat Model %s returned empty output on attempt %s/%s.",
                                    candidate_id,
                                    attempt.retry_state.attempt_number,
                                    self.EMPTY_OUTPUT_RETRY_ATTEMPTS,
                                )
                            raise
                    if self._is_stop_requested():
                        return
            except NativeInputRecalled:
                raise
            except ProviderContentBlockedError as exc:
                if closing:
                    raise
                # Content rejection is terminal, including relay responses with
                # HTTP 200. Do not resubmit it through empty-output retries or fallback.
                yield LLMResponse(
                    role="err",
                    completion_text="服务方拒绝了这次生成，回复未能完成。",
                    usage=exc.usage or stream_usage,
                    finish_reason="content_blocked",
                )
                return
            except Exception as exc:  # noqa: BLE001
                if closing:
                    raise
                last_exception = exc
                self._record_provider_request_error(candidate_id, exc)
                error_usage = getattr(exc, "usage", None)
                if has_stream_output or (
                    self.streaming
                    and isinstance(error_usage, TokenUsage)
                    and error_usage.total > 0
                ):
                    if error_usage is None and stream_usage is not None:
                        try:
                            exc.usage = stream_usage  # type: ignore[attr-defined]
                        except Exception:  # noqa: BLE001
                            pass
                    raise
                continue

        if last_err_response:
            if not last_err_response.finish_reason:
                last_err_response.finish_reason = "provider_error"
            yield last_err_response
            return
        yield LLMResponse(
            role="err",
            completion_text="模型服务暂时不可用，回复未能完成。",
            usage=getattr(last_exception, "usage", None) if last_exception else None,
            finish_reason="provider_error",
        )

    def _sanitize_contexts_for_provider(
        self,
        contexts: list[Message] | list[dict[str, T.Any]],
        *,
        current_visual_text: str | None = None,
        inserted_rows: list | None = None,
    ) -> list[Message] | list[dict[str, T.Any]]:
        current_start = None
        modalities = self.provider.provider_config.get("modalities")
        project_history = current_visual_text is not None and (
            not modalities or "image" in modalities
        )
        if current_visual_text is not None:
            current_start = next(
                (
                    index
                    for index, message in enumerate(
                        row for row in contexts if not is_checkpoint_message(row)
                    )
                    if isinstance(message, Message) and message._current_model_turn
                ),
                None,
            )
        placements = [(self.req.context_prefix_parts, None, None)]
        placements.extend(
            ([part], ordinal, anchor)
            for ordinal, anchor, part in self.req.context_anchored_parts
        )
        if self.req.context_prefix_parts or self.req.context_anchored_parts:
            # Work on the outgoing copy so source records stay temporary and
            # retain their current-round position for saving and compression.
            contexts = copy.deepcopy(self.provider._ensure_message_to_dicts(contexts))
            users = [message for message in contexts if message.get("role") == "user"]
            # Validate anchors against the untouched history, before another source
            # block changes the same target. Several revisions can share a boundary.
            anchor_ordinals = {
                ordinal
                for _parts, ordinal, _anchor in placements
                if ordinal is not None and 0 <= ordinal < len(users)
            }
            original_users = {
                ordinal: copy.deepcopy(users[ordinal]) for ordinal in anchor_ordinals
            }
        for parts, ordinal, anchor in placements:
            if not parts:
                continue
            if ordinal is None:
                target = users[0] if users else None
            else:
                expected = self.provider._ensure_message_to_dicts([anchor])[0]
                target = (
                    users[ordinal]
                    if ordinal in original_users and original_users[ordinal] == expected
                    else None
                )
            if target is None:
                continue
            prefix = [part.model_dump() for part in parts]
            # Follow-up notices may have been appended after these parts.
            for message in reversed(contexts):
                content = message.get("content")
                if message.get("role") != "user" or not isinstance(content, list):
                    continue
                start = next(
                    (
                        index
                        for index in range(len(content) - len(prefix), -1, -1)
                        if [
                            {
                                key: value
                                for key, value in part.items()
                                if key != "_no_save"
                            }
                            for part in content[index : index + len(prefix)]
                        ]
                        == prefix
                    ),
                    None,
                )
                if start is not None:
                    del content[start : start + len(prefix)]
                    break
            content = target.get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            target["content"] = (
                prefix + list(content or [])
                if ordinal is None
                else list(content or []) + prefix
            )
        if self.req.context_source_references:
            # Resolve references after compression, using only retained full replies.
            if not (self.req.context_prefix_parts or self.req.context_anchored_parts):
                contexts = copy.deepcopy(
                    self.provider._ensure_message_to_dicts(contexts)
                )
            assistant_texts = set()
            for message in contexts:
                if message.get("role") != "assistant":
                    continue
                content = message.get("content")
                text = (
                    content
                    if isinstance(content, str)
                    else "".join(
                        part.get("text", "")
                        for part in content or []
                        if part.get("type") == "text"
                    )
                )
                if text:
                    assistant_texts.add(text)
            for message in contexts:
                content = message.get("content")
                if message.get("role") != "user" or not isinstance(content, list):
                    continue
                for part in content:
                    if part.get("type") != "text":
                        continue
                    replacements = self.req.context_source_references.get(
                        part.get("text", "")
                    )
                    for row, reply, reference in replacements or []:
                        # A complete source may be one paragraph of a retained reply.
                        if any(reply in text for text in assistant_texts):
                            part["text"] = part["text"].replace(row, reference)
        rows = None
        if current_start is not None or project_history:
            # A text-only tool representation can be a synthetic user message.
            # Select turn media before the provider's modality conversion changes roles.
            rows = self.provider._ensure_message_to_dicts(contexts)
            original_rows = rows
            if current_start is not None:
                rows = remove_legacy_visual_reminders(rows, current_start)
            if project_history:
                rows = reference_repeated_history_images(
                    rows, current_text=current_visual_text, current_start=current_start
                )
            if rows is not original_rows:
                contexts = rows
        if modalities:
            out_contexts, stats = sanitize_contexts_by_modalities(
                rows
                if rows is not None
                else self.provider._ensure_message_to_dicts(contexts),
                modalities,
            )
            log_context_sanitize_stats(stats)
        else:
            out_contexts = contexts
        if self._synthetic_prefix_turns:
            has_reborn = False
            for item in out_contexts:
                content = (
                    item.content
                    if isinstance(item, Message)
                    else item.get("content")
                    if isinstance(item, dict)
                    else None
                )
                text = (
                    content
                    if isinstance(content, str)
                    else "".join(
                        part.get("text", "")
                        if isinstance(part, dict)
                        else getattr(part, "text", "")
                        for part in content or []
                    )
                    if isinstance(content, list)
                    else ""
                )
                if "<reborn_route " in text:
                    has_reborn = True
                    break
            if not has_reborn:
                out_contexts = list(out_contexts)
                insert_idx = 0
                while insert_idx < len(out_contexts):
                    item = out_contexts[insert_idx]
                    role = (
                        item.role
                        if isinstance(item, Message)
                        else item.get("role")
                        if isinstance(item, dict)
                        else None
                    )
                    if role != "system":
                        break
                    insert_idx += 1
                if out_contexts and isinstance(out_contexts[0], dict):
                    ensure_dicts = getattr(
                        self.provider, "_ensure_message_to_dicts", None
                    )
                    inserted = (
                        ensure_dicts(list(self._synthetic_prefix_turns))
                        if callable(ensure_dicts)
                        else [
                            turn.model_dump() for turn in self._synthetic_prefix_turns
                        ]
                    )
                else:
                    inserted = [
                        turn.model_copy(deep=True)
                        for turn in self._synthetic_prefix_turns
                    ]
                out_contexts[insert_idx:insert_idx] = inserted
                if inserted_rows is not None:
                    inserted_rows.extend(inserted)
        return out_contexts

    def _func_tool_for_provider(self) -> ToolSet | None:
        if not self.req.func_tool:
            return None
        modalities = self.provider.provider_config.get("modalities", None)
        if isinstance(modalities, list) and modalities and "tool_use" not in modalities:
            logger.debug(
                "Provider %s does not support tool_use, clearing tools for request.",
                self.provider,
            )
            return None
        return self.req.func_tool

    def _simple_print_message_role(self, tag: str, messages: list):
        roles = [m.role for m in messages]
        n = len(roles)
        if n > 10:
            summary = ",".join(roles[:4]) + ",...," + ",".join(roles[-4:])
        else:
            summary = ",".join(roles)
        logger.debug(f"{tag} messages -> [{n}] {summary}")

    def follow_up(
        self,
        *,
        message_text: str,
        native_source=None,
    ) -> FollowUpTicket | None:
        """Queue a follow-up message for the next tool result."""
        if (
            self.done()
            or self._is_stop_requested()
            or getattr(self, "_follow_up_intake_closed", False)
        ):
            return None
        text = (message_text or "").strip()
        if not text and native_source is None:
            return None
        if native_source is not None:
            from astrbot.core.companion.input_journal import NativeFollowUp

            if not isinstance(
                native_source, NativeFollowUp
            ) or not native_source.current(self):
                return None
            admission = native_source.admission
            for existing in self._pending_follow_ups + self._native_follow_ups:
                previous = existing.native_source
                if isinstance(previous, NativeFollowUp) and (
                    previous.owner is native_source.owner
                    and previous.admission.scope == admission.scope
                    and previous.admission.source_id == admission.source_id
                    and previous.admission.revision == admission.revision
                ):
                    return existing
        ticket = FollowUpTicket(
            seq=self._follow_up_seq, text=text, native_source=native_source
        )
        self._follow_up_seq += 1
        self._pending_follow_ups.append(ticket)
        return ticket

    def _resolve_unconsumed_follow_ups(self) -> None:
        if not self._pending_follow_ups and not self._native_follow_ups:
            return
        submission = self._host_input_submission
        if submission is not None:
            submission.owner.discard_unsubmitted_followups(self)
        follow_ups = self._pending_follow_ups + self._native_follow_ups
        self._pending_follow_ups = []
        self._native_follow_ups = []
        for ticket in follow_ups:
            ticket.resolved.set()

    def _close_follow_up_intake(self) -> None:
        """Close follow-up intake once this runner can no longer consume tickets."""
        self._follow_up_intake_closed = True
        self._resolve_unconsumed_follow_ups()

    def _consume_follow_up_notice(self) -> str:
        if (
            self.done()
            or self._is_stop_requested()
            or getattr(self, "_follow_up_intake_closed", False)
        ):
            self._resolve_unconsumed_follow_ups()
            return ""
        if not self._pending_follow_ups:
            return ""
        follow_ups = self._pending_follow_ups
        self._pending_follow_ups = []
        self._native_follow_ups.extend(
            ticket for ticket in follow_ups if ticket.native_source is not None
        )
        follow_ups = [ticket for ticket in follow_ups if ticket.native_source is None]
        if not follow_ups:
            return ""
        for ticket in follow_ups:
            ticket.consumed = True
            ticket.resolved.set()
        follow_up_lines = "\n".join(
            f"{idx}. {ticket.text}" for idx, ticket in enumerate(follow_ups, start=1)
        )
        return self.FOLLOW_UP_NOTICE_TEMPLATE.format(
            follow_up_lines=follow_up_lines,
        )

    def _merge_follow_up_notice(self, content: str) -> str:
        notice = self._consume_follow_up_notice()
        if not notice:
            return content
        return f"{content}{notice}"

    def _track_tool_call_streak(
        self,
        tool_name: str,
        tool_args: dict[str, T.Any] | None,
    ) -> int:
        """Track consecutive tool calls with the same name and arguments.

        Args:
            tool_name: Name of the called tool.
            tool_args: Arguments passed to the tool.

        Returns:
            Number of consecutive calls with the same name and arguments.
        """
        normalized_args = {} if tool_args is None else tool_args
        if (
            tool_name == self._last_tool_name
            and normalized_args == self._last_tool_args
        ):
            self._same_tool_streak += 1
        else:
            self._last_tool_name = tool_name
            self._last_tool_args = copy.deepcopy(normalized_args)
            self._same_tool_streak = 1
        return self._same_tool_streak

    def _build_repeated_tool_call_guidance(self, tool_name: str, streak: int) -> str:
        if streak < self.REPEATED_TOOL_NOTICE_L1_THRESHOLD:
            return ""

        if streak >= self.REPEATED_TOOL_NOTICE_L3_THRESHOLD:
            return self.REPEATED_TOOL_NOTICE_L3_TEMPLATE.format(
                tool_name=tool_name,
                streak=streak,
            )

        if streak >= self.REPEATED_TOOL_NOTICE_L2_THRESHOLD:
            return self.REPEATED_TOOL_NOTICE_L2_TEMPLATE.format(
                tool_name=tool_name,
                streak=streak,
            )

        return self.REPEATED_TOOL_NOTICE_L1_TEMPLATE.format(
            tool_name=tool_name,
            streak=streak,
        )

    def _sanitize_malformed_tool_calls(
        self,
        llm_resp: LLMResponse,
    ) -> None:
        """Normalize malformed tool call names.

        Args:
            llm_resp: The LLM response whose tool call lists should be sanitized.
        """
        llm_resp.tools_call_name = [
            self.MALFORMED_TOOL_NAME_PLACEHOLDER
            if tool_name is None or tool_name.strip() == ""
            else tool_name
            for tool_name in llm_resp.tools_call_name
        ]

    @override
    def _record_model_usage(
        self, usage: TokenUsage | None, context_usage: TokenUsage | None
    ) -> None:
        """Record provider usage separately from the latest context occupancy.

        Args:
            usage: Reported counters for the finished or interrupted generation.
            context_usage: Latest individual invocation, when usage aggregates calls.
        """
        if usage is not None:
            self.stats.token_usage += usage
        if context_usage is None:
            context_usage = usage
        self.stats.current_context_tokens = (
            context_usage.input if context_usage is not None else 0
        )
        if self.req.conversation:
            self.req.conversation.token_usage = (
                context_usage.total if context_usage is not None else 0
            )

    def _snapshot_companion_extras(self, event) -> dict:
        """Capture request-local reply state so a rejected attempt cannot leak it."""
        if event is None:
            return {}
        extras = event.get_extra() if callable(getattr(event, "get_extra", None)) else {}
        if not isinstance(extras, dict):
            return {}
        return {
            key: copy.deepcopy(extras[key])
            for key in _RETRY_SNAPSHOT_KEYS
            if key in extras
        }

    def _restore_companion_extras(self, event, snapshot: dict) -> None:
        extras = event.get_extra() if callable(getattr(event, "get_extra", None)) else {}
        if not isinstance(extras, dict):
            return
        for key in _RETRY_SNAPSHOT_KEYS:
            extras.pop(key, None)
        extras.update(copy.deepcopy(snapshot))

    def _append_reply_envelope_anchor(self, parts: list, event) -> None:
        if event is None or event.get_extra("llm_response_filter_enabled") is not True:
            return
        anchor = TextPart(text=self.REPLY_ENVELOPE_ANCHOR_TEXT)
        anchor.mark_as_temp()
        parts.append(anchor)

    def _append_wire_reply_envelope_anchor(
        self, outgoing_context: list, event
    ) -> list:
        get_extra = getattr(event, "get_extra", None)
        if (
            not callable(get_extra)
            or get_extra("llm_response_filter_enabled") is not True
            or not outgoing_context
        ):
            return outgoing_context
        last = outgoing_context[-1]
        if isinstance(last, Message):
            if last.role != "user":
                return outgoing_context
            content = last.content
            if isinstance(content, str):
                if "[Reply channel]" in content:
                    return outgoing_context
                updated_last = last.model_copy(
                    update={"content": content + self.REPLY_ENVELOPE_ANCHOR_TEXT}
                )
            elif isinstance(content, list):
                if any(
                    "[Reply channel]" in part.text
                    for part in content
                    if isinstance(part, TextPart) and isinstance(part.text, str)
                ) or any(
                    "[Reply channel]" in part["text"]
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                ):
                    return outgoing_context
                anchor_part = TextPart(text=self.REPLY_ENVELOPE_ANCHOR_TEXT)
                anchor_part.mark_as_temp()
                updated_last = last.model_copy(
                    update={"content": [*content, anchor_part]}
                )
            else:
                return outgoing_context
        elif isinstance(last, dict):
            if last.get("role") != "user":
                return outgoing_context
            content = last.get("content")
            if isinstance(content, str):
                if "[Reply channel]" in content:
                    return outgoing_context
                updated_last = {
                    **last,
                    "content": content + self.REPLY_ENVELOPE_ANCHOR_TEXT,
                }
            elif isinstance(content, list):
                if any(
                    "[Reply channel]" in part["text"]
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                ) or any(
                    "[Reply channel]" in part.text
                    for part in content
                    if isinstance(part, TextPart) and isinstance(part.text, str)
                ):
                    return outgoing_context
                updated_last = {
                    **last,
                    "content": [
                        *content,
                        {"type": "text", "text": self.REPLY_ENVELOPE_ANCHOR_TEXT},
                    ],
                }
            else:
                return outgoing_context
        else:
            return outgoing_context
        return [*outgoing_context[:-1], updated_last]

    def _missing_stream_deltas(
        self, response, response_filter, *, sent_text, sent_reasoning
    ):
        """Emit only the public suffix proven absent from the completed stream.

        Args:
            response: Successful terminal generation.
            response_filter: A companion filter owns all suffix and silence decisions.
            sent_text: Live chunks, with None for non-text output.
            sent_reasoning: Whether reasoning deltas already crossed the bridge.

        Yields:
            Missing public deltas. Mixed media or divergent text are never spliced.
        """
        if (
            not self.streaming
            or response_filter is not None
            or response.role != "assistant"
            or response.tools_call_name
            or getattr(response, "reply_delivery", None) is not None
            or self._is_stop_requested()
        ):
            return
        event = getattr(self.run_context.context, "event", None)
        extra = getattr(event, "get_extra", lambda key: None)
        if extra("llm_silent_turn") is True or extra("llm_reply_failure_reason"):
            return
        if not sent_reasoning and response.reasoning_content:
            yield AgentResponse(
                type="streaming_delta",
                data=AgentResponseData(
                    chain=MessageChain(type="reasoning").message(
                        response.reasoning_content
                    )
                ),
            )
        chain = response.result_chain
        if sent_text:
            if any(part is None for part in sent_text) or (
                chain and any(not isinstance(part, Plain) for part in chain.chain)
            ):
                return
            prefix = "".join(part for part in sent_text if part is not None)
            final = response.completion_text or ""
            if not final.startswith(prefix) or len(final) == len(prefix):
                return
            chain = MessageChain().message(final[len(prefix) :])
        if (chain is None or not chain.chain) and response.completion_text:
            chain = MessageChain().message(response.completion_text)
        if chain is not None and chain.chain:
            if self.stats.time_to_first_token == 0:
                self.stats.time_to_first_token = time.time() - self.stats.start_time
            yield AgentResponse(
                type="streaming_delta", data=AgentResponseData(chain=chain)
            )

    async def _apply_response_filter(
        self,
        response: LLMResponse,
        response_filter: T.Callable[
            [LLMResponse], LLMResponse | None | T.Awaitable[LLMResponse | None]
        ],
    ) -> LLMResponse | None:
        """Apply the request's local filter while keeping its final outcome explicit.

        Args:
            response: Original main response or tool-parameter re-query response.
            response_filter: The filter instance for that generation.

        Returns:
            A filtered response, no frame for a suppressed chunk, or a redacted
            error carrying the provider's usage for a rejected final response.
        """
        try:
            filtered = response_filter(response)
            if inspect.isawaitable(filtered):
                filtered = await self._await_or_stop(filtered)
        except NativeInputRecalled:
            raise
        except Exception as exc:
            if response.is_chunk:
                raise
            logger.warning("Final response filter failed (%s).", type(exc).__name__)
            filtered = None
        if (
            filtered is not None
            and filtered.is_chunk
            and filtered.result_chain is not None
            and not any(
                not isinstance(component, Plain) or component.text
                for component in filtered.result_chain.chain
            )
        ):
            # Filtered protocol headers can leave an empty Plain component.
            filtered = copy.copy(filtered)
            filtered.result_chain = None
            filtered.completion_text = ""
        if filtered is not None or response.is_chunk:
            return filtered
        # A rejected final response cannot initiate a replay or revive a tool draft.
        return LLMResponse(
            role="err",
            completion_text="回复处理未能完成。",
            usage=response.usage,
            context_usage=response.context_usage,
            finish_reason=response.finish_reason
            if response.role == "err"
            else "generation_error",
        )

    async def step(self):
        """Process a single step of the agent.
        This method should return the result of the step.
        """
        if not self.req:
            raise ValueError("Request is not set. Please call reset() first.")

        if self._step_budget_max is not None and not self._in_invalid_envelope_retry:
            self._step_budget_used += 1

        if self._state == AgentState.IDLE:
            try:
                await self.agent_hooks.on_agent_begin(self.run_context)
            except Exception as e:
                logger.error(f"Error in on_agent_begin hook: {e}", exc_info=True)

        # 开始处理，转换到运行状态
        self._transition_state(AgentState.RUNNING)
        llm_resp_result = None

        incoming = [
            ticket for ticket in self._native_follow_ups if not ticket.native_collected
        ]
        if incoming:
            try:
                await self._host_input_submission.owner.collect_followups(
                    self, incoming
                )
            except BaseException:
                self._resolve_unconsumed_follow_ups()
                raise
            for ticket in incoming:
                ticket.native_collected = True

        # Tool media belongs to this live turn even when it has a separate user role.
        for message in self.run_context.messages[self.canonical_prefix_length :]:
            message._current_model_turn = True

        # Process request-time context before sending it to the provider.
        context_started = time.monotonic()
        token_usage = self.req.conversation.token_usage if self.req.conversation else 0
        self._simple_print_message_role("[BefCompact]", self.run_context.messages)
        provider_messages = self._provider_context()
        host = getattr(self.run_context.context, "context", None)
        summaries = getattr(host, "companion_summaries", None)
        archive_view = self.run_context.messages
        allow_summary_generation = True
        if summaries is not None and self.req.conversation is not None:
            from astrbot.core.companion.summaries import HistorySummaries

            if isinstance(summaries, HistorySummaries) and summaries.context is host:
                if self.custom_compressor is None:
                    allow_summary_generation = False
                projected = await self._await_or_stop(
                    summaries.for_request(
                        self.run_context.context.event,
                        self.req.conversation.cid,
                        self.run_context.messages,
                        provider=self.llm_compress_provider,
                        instruction=self.llm_compress_instruction,
                    )
                )
                if projected is None:
                    yield await self._finalize_aborted_step()
                    return
                if projected is not self.run_context.messages:
                    archive_view = projected
                    provider_messages = projected
                    # Stored archive occupancy cannot measure a different projection.
                    token_usage = 0
        summary_completed = time.monotonic()
        event = getattr(self.run_context.context, "event", None)
        source_owner = self._companion_source_owner()
        if source_owner is not None:
            host, event, _hooks, authority = source_owner
            history_reader = (
                self.req.func_tool.get_tool("memory_companion_history_read")
                if self.req.func_tool
                else None
            )
            if (
                self.req.conversation is not None
                and history_reader
                and history_reader.active
            ):
                window = self._recent_history_view(
                    self.run_context.messages, archive_view
                )
                if window is not archive_view:
                    provider_messages, token_usage = window, 0
            host.companion.history.bind_tail(
                event,
                self.run_context.messages,
                prefix_length=self.canonical_prefix_length,
            )
            self._bind_companion_conversation(event)
            from astrbot.core.companion.history import StaleInjectedEvidenceError

            history_cap = 160
            try:
                authorized_messages = await self._await_or_stop(
                    host.companion.history.provider_view(
                        event,
                        provider_messages,
                        record_exposure=False,
                        max_messages=history_cap,
                        window_stride=48,
                    )
                )
            except StaleInjectedEvidenceError:
                hooks = getattr(host, "companion_hooks", None)
                refresh = getattr(hooks, "refresh_stale_injected_context", None)
                if not callable(refresh):
                    raise
                refreshed = await self._await_or_stop(refresh(event))
                if refreshed is None:
                    yield await self._finalize_aborted_step()
                    return
                if not refreshed:
                    raise
                authorized_messages = await self._await_or_stop(
                    host.companion.history.provider_view(
                        event,
                        provider_messages,
                        record_exposure=False,
                        max_messages=history_cap,
                        window_stride=48,
                    )
                )
            if authorized_messages is None:
                yield await self._finalize_aborted_step()
                return
            self._companion_source_owner()
            if authorized_messages is not provider_messages:
                provider_messages, token_usage = authorized_messages, 0
        history_completed = time.monotonic()
        visual = getattr(host, "companion_visual", None)
        if visual is not None and event is not None:
            from astrbot.core.source_visuals import SourceVisuals

            if isinstance(visual, SourceVisuals) and visual.context is host:
                image_view = await self._await_or_stop(
                    visual.for_messages(
                        event,
                        provider_messages,
                        self.provider,
                        current_text=(event.get_message_str() or "")
                        if source_owner
                        else None,
                    )
                )
                if image_view is None:
                    yield await self._finalize_aborted_step()
                    return
                if image_view is not provider_messages:
                    provider_messages, token_usage = image_view, 0
        visuals_completed = time.monotonic()
        context_options = {"trusted_token_usage": token_usage}
        if not allow_summary_generation:
            context_options["allow_summary_generation"] = False
        processed_messages = await self._await_or_stop(
            self.request_context_manager.process(provider_messages, **context_options)
        )
        if processed_messages is None:
            yield await self._finalize_aborted_step()
            return
        context_completed = time.monotonic()
        if source_owner is not None and context_completed - context_started >= 3:
            logger.info(
                "Slow runner context timings (ms): summary=%d history=%d visuals=%d "
                "context_processing=%d qq=%s",
                round((summary_completed - context_started) * 1000),
                round((history_completed - summary_completed) * 1000),
                round((visuals_completed - history_completed) * 1000),
                round((context_completed - visuals_completed) * 1000),
                getattr(event, "qq_timing_id", "") or "-",
            )
        self._context_projection = list(processed_messages)
        self._context_source_prefix = tuple(self.run_context.messages)
        self._simple_print_message_role("[AftCompact]", self._context_projection)

        # Opt-in, request-local filtering runs before transport, tools and history.
        event = getattr(self.run_context.context, "event", None)
        companion_retry_extras = self._snapshot_companion_extras(event)
        get_extra = getattr(event, "get_extra", lambda key: None)
        factory = (
            get_extra("llm_response_filter_factory")
            if get_extra("llm_response_filter_enabled") is True
            else None
        )
        active_factory = factory
        response_filter = factory() if callable(factory) else None
        self._request_replay_enabled = response_filter is not None
        sent_text: list[str | None] = []
        sent_reasoning = False
        aborted_invalid_envelope = False
        try:
            async with aclosing(self._iter_llm_responses_with_fallback()) as responses:
                async for llm_response in responses:
                    current_factory = (
                        get_extra("llm_response_filter_factory")
                        if get_extra("llm_response_filter_enabled") is True
                        else None
                    )
                    if current_factory is not active_factory:
                        active_factory = current_factory
                        response_filter = (
                            current_factory() if callable(current_factory) else None
                        )
                        self._request_replay_enabled = response_filter is not None
                    if not llm_response.is_chunk:
                        # Delivery can close at a filtered frame after the model has finished.
                        self._record_model_usage(
                            llm_response.usage, llm_response.context_usage
                        )
                    if response_filter is not None:
                        llm_response = await self._apply_response_filter(
                            llm_response, response_filter
                        )
                        if llm_response is None:
                            continue
                        if not llm_response.is_chunk:
                            for update in getattr(
                                llm_response, "filtered_context_updates", []
                            ):
                                self.run_context.messages.append(
                                    Message.model_validate(update)
                                )
                        replay_text = getattr(
                            llm_response, "filtered_stream_suffix", None
                        )
                        if replay_text is None and getattr(
                            llm_response, "replay_filtered_text", False
                        ):
                            replay_text = llm_response.completion_text
                        if not llm_response.is_chunk and self.streaming and replay_text:
                            if self.stats.time_to_first_token == 0:
                                self.stats.time_to_first_token = (
                                    time.time() - self.stats.start_time
                                )
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(
                                    chain=MessageChain().message(replay_text),
                                    stream_confirmed=getattr(
                                        llm_response, "stream_confirmed", False
                                    )
                                    is True,
                                ),
                            )
                    if llm_response.is_chunk:
                        if (
                            response_filter is not None
                            and llm_response.finish_reason == "invalid_reply_envelope"
                            and getattr(
                                response_filter, "can_retry_envelope", lambda: False
                            )()
                        ):
                            aborted_invalid_envelope = True
                            logger.warning(
                                "Aborting streaming response early after a "
                                "zero-public-emission invalid reply envelope rejection."
                            )
                            llm_resp_result = LLMResponse(
                                role="err",
                                completion_text="回复通道不完整，已保留实际发送记录。",
                                usage=llm_response.usage,
                                context_usage=llm_response.context_usage,
                                finish_reason="invalid_reply_envelope",
                            )
                            break
                        if self.stats.time_to_first_token == 0 and (
                            llm_response.completion_text
                            or (
                                llm_response.result_chain is not None
                                and llm_response.result_chain.chain
                            )
                        ):
                            self.stats.time_to_first_token = (
                                time.time() - self.stats.start_time
                            )

                        if llm_response.reasoning_content:
                            sent_reasoning=True
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(
                                    chain=MessageChain(type="reasoning").message(
                                        llm_response.reasoning_content,
                                    ),
                                ),
                            )
                        if llm_response.result_chain:
                            if (
                                response_filter is None
                                and llm_response.result_chain.chain
                            ):
                                sent_text.append(
                                    llm_response.result_chain.get_plain_text()
                                    if all(
                                        isinstance(p, Plain)
                                        for p in llm_response.result_chain.chain
                                    )
                                    else None
                                )
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(
                                    chain=llm_response.result_chain,
                                    stream_confirmed=getattr(
                                        llm_response, "stream_confirmed", False
                                    )
                                    is True,
                                ),
                            )
                        elif llm_response.completion_text:
                            if response_filter is None:
                                sent_text.append(llm_response.completion_text)
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(
                                    chain=MessageChain().message(
                                        llm_response.completion_text
                                    ),
                                    stream_confirmed=getattr(
                                        llm_response, "stream_confirmed", False
                                    )
                                    is True,
                                ),
                            )
                        if self._is_stop_requested():
                            break
                        continue
                    llm_resp_result = llm_response

                    # end_time must be set before the yield serializes to_dict().
                    self.stats.end_time = time.time()
                    yield AgentResponse(
                        type="agent_stats",
                        data=AgentResponseData(
                            chain=MessageChain(
                                type="agent_stats",
                                chain=[Json(data=self.stats.to_dict())],
                            )
                        ),
                    )
                    break  # got final response
        except NativeInputRecalled:
            raise
        except Exception as exc:  # noqa: BLE001
            if aborted_invalid_envelope:
                logger.debug(
                    "Ignored stream close error after early invalid reply envelope "
                    "abort (%s): %s",
                    type(exc).__name__,
                    exc,
                )
            elif not self._is_stop_requested():
                logger.warning(
                    "LLM streaming interrupted (%s): %s",
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
                usage = getattr(exc, "usage", None)
                err_response = LLMResponse(
                    role="err",
                    completion_text="生成连接在流式输出途中中断，回复未能完成。",
                    usage=usage,
                    finish_reason="stream_interrupted",
                    context_usage=getattr(exc, "context_usage", None),
                )
                current_factory = (
                    get_extra("llm_response_filter_factory")
                    if get_extra("llm_response_filter_enabled") is True
                    else None
                )
                if current_factory is not active_factory:
                    active_factory = current_factory
                    response_filter = (
                        current_factory() if callable(current_factory) else None
                    )
                    self._request_replay_enabled = response_filter is not None
                if response_filter is not None:
                    filtered = response_filter(err_response)
                    if inspect.isawaitable(filtered):
                        filtered = await self._await_or_stop(filtered)
                    if filtered is not None:
                        err_response = filtered
                llm_resp_result = err_response
                self._record_model_usage(err_response.usage, err_response.context_usage)
                self.stats.end_time = time.time()
                yield AgentResponse(
                    type="agent_stats",
                    data=AgentResponseData(
                        chain=MessageChain(
                            type="agent_stats",
                            chain=[Json(data=self.stats.to_dict())],
                        )
                    ),
                )

        if self._is_stop_requested():
            yield await self._finalize_aborted_step()
            return

        if not llm_resp_result:
            return

        # 处理 LLM 响应
        llm_resp = llm_resp_result

        if llm_resp.role == "err":
            can_retry = (
                llm_resp.finish_reason == "invalid_reply_envelope"
                and self._invalid_reply_envelope_retries
                < self.INVALID_REPLY_ENVELOPE_MAX_RETRIES
                and response_filter is not None
                and getattr(response_filter, "can_retry_envelope", lambda: False)()
            )
            if can_retry:
                self._invalid_reply_envelope_retries += 1
                logger.warning(
                    "Retrying invalid reply envelope (%d/%d) after a "
                    "zero-public-emission rejection.",
                    self._invalid_reply_envelope_retries,
                    self.INVALID_REPLY_ENVELOPE_MAX_RETRIES,
                )
                self._restore_companion_extras(event, companion_retry_extras)
                existing_retry = (
                    self.run_context.messages[-1]
                    if self.run_context.messages
                    and self.run_context.messages[-1].role == "user"
                    and self.run_context.messages[-1]._no_save
                    and self.run_context.messages[-1].content
                    == self.INVALID_REPLY_ENVELOPE_RETRY_PROMPT
                    else None
                )
                retry_message = None
                if existing_retry is None:
                    retry_message = Message(
                        role="user",
                        content=self.INVALID_REPLY_ENVELOPE_RETRY_PROMPT,
                    )
                    retry_message._no_save = True
                    self.run_context.messages.append(retry_message)
                prev_retry_flag = self._in_invalid_envelope_retry
                self._in_invalid_envelope_retry = True
                try:
                    async with aclosing(self.step()) as _retry_stream:
                        async for retry_response in _retry_stream:
                            yield retry_response
                finally:
                    self._in_invalid_envelope_retry = prev_retry_flag
                    if retry_message is not None:
                        self.run_context.messages[:] = [
                            message
                            for message in self.run_context.messages
                            if message is not retry_message
                        ]
                return
            if aborted_invalid_envelope:
                self.stats.end_time = time.time()
                yield AgentResponse(
                    type="agent_stats",
                    data=AgentResponseData(
                        chain=MessageChain(
                            type="agent_stats",
                            chain=[Json(data=self.stats.to_dict())],
                        )
                    ),
                )
            yield self._finalize_error(llm_resp)
            return

        if not llm_resp.tools_call_name:
            binding = get_extra("_companion_reply_drawing_binding")
            feedback = get_extra("companion_feedback")
            drawing_request = (
                feedback.get("drawing_request") if isinstance(feedback, dict) else None
            )
            if (
                binding is not None
                and source_owner is not None
                and isinstance(drawing_request, dict)
                and drawing_request.get("deliver") is False
                and get_extra("companion_reply_drawing_receipt") is None
                and get_extra("companion_choice") == "continue"
                and (llm_resp.finish_reason or "").lower()
                in {"", "stop", "end_turn", "stop_sequence", "completed"}
                and (
                    self._step_budget_max is None
                    or self._step_budget_used < self._step_budget_max
                )
            ):
                # The existing tool loop can use this image for a same-turn action.
                # Give it the actual artifact receipt as temporary local context.
                feedback.pop("drawing_request")
                receipt = await self._await_or_stop(
                    source_owner[2]._submit_reply_drawing(
                        event, binding, drawing_request, report_status=False
                    )
                )
                if self._is_stop_requested():
                    yield await self._finalize_aborted_step()
                    return
                continuation = Message(
                    role="user",
                    content=(
                        "[AstrBot drawing receipt] Use an actual images[].reference for "
                        "the requested follow-up action. Report the actual outcome. "
                        "Do not request another drawing for this intent.\n"
                        + json.dumps(
                            receipt or {"state": "unavailable"}, ensure_ascii=False
                        )
                    ),
                )
                continuation._no_save = True
                self.run_context.messages.append(continuation)
                return
            await self._complete_with_assistant_response(llm_resp)
            for delta in self._missing_stream_deltas(
                llm_resp,
                response_filter,
                sent_text=sent_text,
                sent_reasoning=sent_reasoning,
            ):
                yield delta

        # 返回 LLM 结果
        if llm_resp.reasoning_content:
            yield AgentResponse(
                type="llm_result",
                data=AgentResponseData(
                    chain=MessageChain(type="reasoning").message(
                        llm_resp.reasoning_content,
                    ),
                ),
            )
        if llm_resp.result_chain:
            yield AgentResponse(
                type="llm_result",
                data=AgentResponseData(chain=llm_resp.result_chain),
            )
        elif (
            llm_resp.completion_text
            and getattr(llm_resp, "reply_delivery", None) is None
        ):
            yield AgentResponse(
                type="llm_result",
                data=AgentResponseData(
                    chain=MessageChain().message(llm_resp.completion_text),
                ),
            )

        # 如果有工具调用，还需处理工具调用
        if llm_resp.tools_call_name:
            if self.tool_schema_mode == "skills_like":
                requery_filter = factory() if callable(factory) else None
                sent_text = []
                sent_reasoning = False
                async with aclosing(self._resolve_tool_exec(llm_resp)) as _requery_stream:
                    async for requery_resp in _requery_stream:
                        if requery_filter is not None:
                            requery_resp = await self._apply_response_filter(
                                requery_resp, requery_filter
                            )
                            if requery_resp is None:
                                continue
                        if not requery_resp.is_chunk:
                            for update in getattr(
                                requery_resp, "filtered_context_updates", []
                            ):
                                self.run_context.messages.append(
                                    Message.model_validate(update)
                                )
                            replay_text = getattr(
                                requery_resp, "filtered_stream_suffix", None
                            )
                            if replay_text is None and getattr(
                                requery_resp, "replay_filtered_text", False
                            ):
                                replay_text = requery_resp.completion_text
                            if self.streaming and replay_text:
                                if self.stats.time_to_first_token == 0:
                                    self.stats.time_to_first_token = (
                                        time.time() - self.stats.start_time
                                    )
                                yield AgentResponse(
                                    type="streaming_delta",
                                    data=AgentResponseData(
                                        chain=MessageChain().message(replay_text),
                                        stream_confirmed=getattr(
                                            requery_resp, "stream_confirmed", False
                                        )
                                        is True,
                                    ),
                                )
                            llm_resp = requery_resp
                            continue
                        if requery_resp.reasoning_content:
                            sent_reasoning=True
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(
                                    chain=MessageChain(type="reasoning").message(
                                        requery_resp.reasoning_content
                                    )
                                ),
                            )
                        chain = requery_resp.result_chain
                        if (
                            chain is None or not chain.chain
                        ) and requery_resp.completion_text:
                            chain = MessageChain().message(requery_resp.completion_text)
                        if chain is not None and chain.chain:
                            if requery_filter is None:
                                sent_text.append(
                                    chain.get_plain_text()
                                    if all(isinstance(p, Plain) for p in chain.chain)
                                    else None
                                )
                            if self.stats.time_to_first_token == 0:
                                self.stats.time_to_first_token = (
                                    time.time() - self.stats.start_time
                                )
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(
                                    chain=chain,
                                    stream_confirmed=getattr(
                                        requery_resp, "stream_confirmed", False
                                    )
                                    is True,
                                ),
                            )
                if self._is_stop_requested():
                    yield await self._finalize_aborted_step()
                    return
                self.stats.end_time = time.time()
                yield AgentResponse(
                    type="agent_stats",
                    data=AgentResponseData(
                        chain=MessageChain(
                            type="agent_stats", chain=[Json(data=self.stats.to_dict())]
                        )
                    ),
                )
                if llm_resp.role == "err":
                    yield self._finalize_error(llm_resp)
                    return
                if not llm_resp.tools_call_name:
                    logger.warning(
                        "skills_like tool re-query returned no tool calls; fallback to assistant response."
                    )
                    if llm_resp.reasoning_content:
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(
                                chain=MessageChain(type="reasoning").message(
                                    llm_resp.reasoning_content,
                                ),
                            ),
                        )
                    if llm_resp.result_chain:
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(chain=llm_resp.result_chain),
                        )
                    elif (
                        llm_resp.completion_text
                        and getattr(llm_resp, "reply_delivery", None) is None
                    ):
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(
                                chain=MessageChain().message(llm_resp.completion_text),
                            ),
                        )

                    await self._complete_with_assistant_response(llm_resp)
                    for delta in self._missing_stream_deltas(
                        llm_resp,
                        requery_filter,
                        sent_text=sent_text,
                        sent_reasoning=sent_reasoning,
                    ):
                        yield delta
                    return

            tool_call_result_blocks = []
            cached_images = []  # Collect cached images for LLM visibility
            source_reviews = []
            try:
                async with aclosing(self._handle_function_tools(self.req, llm_resp)) as _tool_results:
                    async for result in _tool_results:
                        if result.kind == "tool_call_result_blocks":
                            if result.tool_call_result_blocks is not None:
                                tool_call_result_blocks = result.tool_call_result_blocks
                        elif result.kind == "cached_image":
                            if result.cached_image is not None:
                                # Collect cached image info
                                cached_images.append(
                                    (result.cached_image, result.source_images)
                                )
                        elif result.kind == "source_review":
                            if result.source_review is not None:
                                source_reviews.append(result.source_review)
                        elif result.kind == "message_chain":
                            chain = result.message_chain
                            if chain is None or chain.type is None:
                                # should not happen
                                continue
                            if chain.type == "tool_direct_result":
                                ar_type = "tool_call_result"
                            else:
                                ar_type = chain.type
                            yield AgentResponse(
                                type=ar_type,
                                data=AgentResponseData(chain=chain),
                            )
            except _ToolExecutionInterrupted:
                yield await self._finalize_aborted_step()
                return

            # Keep budget state outside messages so compression cannot reset it.
            if tool_call_result_blocks:
                self._timing_tool_steps = getattr(self, "_timing_tool_steps", 0) + 1
                if self.main_turn_timing is not None:
                    with suppress(Exception):
                        from astrbot.core.utils.turn_timing import get_turn_timing

                        trace = get_turn_timing(self.run_context.context.event)
                        if (
                            trace is not None
                            and trace.enabled
                            and trace.turn_id == self.main_turn_timing[0]
                        ):
                            trace.tool_loop_steps = self._timing_tool_steps
            if tool_call_result_blocks and self._step_budget_max is not None:
                notices = []
                max_steps = self._step_budget_max
                used_steps = self._step_budget_used
                remaining = max(0, max_steps - used_steps)
                if max_steps >= 16:
                    for percent, guidance in (
                        (80, "Focus on the core goal; avoid new exploration."),
                        (
                            90,
                            "Wrap up; prioritize essential fixes and verification.",
                        ),
                        (
                            95,
                            "Finish verification and reply; report unfinished or unverified work.",
                        ),
                    ):
                        if (
                            used_steps * 100 >= max_steps * percent
                            and percent not in self._step_budget_notified
                        ):
                            self._step_budget_notified.add(percent)
                            notices.append(
                                f"[SYSTEM NOTICE: Agent step budget {percent}%] "
                                f"Steps used: {used_steps}/{max_steps}. Remaining steps: {remaining}. "
                                f"{guidance}"
                            )
                if used_steps >= max_steps and 100 not in self._step_budget_notified:
                    self._step_budget_notified.add(100)
                    notices.append(self.MAX_STEPS_REACHED_PROMPT)
                if notices:
                    # Annotate only this round's final result, preserving tool-call IDs.
                    notice = "\n\n" + "\n".join(notices)
                    last_result = tool_call_result_blocks[-1]
                    if isinstance(last_result.content, str):
                        last_result.content += notice
                    else:
                        last_result.content = [
                            *(last_result.content or []),
                            TextPart(text=notice),
                        ]

            # 将结果添加到上下文中
            parts = []
            if llm_resp.reasoning_content is not None or llm_resp.reasoning_signature:
                parts.append(
                    ThinkPart(
                        think=llm_resp.reasoning_content or "",
                        encrypted=llm_resp.reasoning_signature,
                    )
                )
            if llm_resp.completion_text:
                parts.append(TextPart(text=llm_resp.completion_text))
            if len(parts) == 0:
                parts = None
            tool_calls_result = ToolCallsResult(
                tool_calls_info=AssistantMessageSegment(
                    tool_calls=llm_resp.to_openai_tool_calls_model(),
                    content=parts,
                ),
                tool_calls_result=tool_call_result_blocks,
            )
            # record the assistant message with tool calls
            self.run_context.messages.extend(
                tool_calls_result.to_openai_messages_model()
            )

            # If there are cached images and the model supports image input,
            # append a user message with images so LLM can see them
            if cached_images:
                modalities = self.provider.provider_config.get("modalities", [])
                supports_image = (
                    not modalities or "image" in modalities
                )  # Empty list is treated as unconfigured for backward compatibility
                if supports_image:
                    # Build user message with images for LLM to review
                    image_parts = []
                    for cached_img, source_images in cached_images:
                        img_data = tool_image_cache.get_image_base64_by_path(
                            cached_img.file_path, cached_img.mime_type
                        )
                        if img_data:
                            base64_data, mime_type = img_data
                            image_parts.append(
                                TextPart(
                                    text=f"[Image from tool '{cached_img.tool_name}', path='{cached_img.file_path}']"
                                )
                            )
                            image_parts.append(
                                ImageURLPart(
                                    image_url=ImageURLPart.ImageURL(
                                        url=f"data:{mime_type};base64,{base64_data}",
                                        id=cached_img.file_path,
                                    ),
                                    source_images=source_images,
                                )
                            )
                    if image_parts:
                        self._append_reply_envelope_anchor(image_parts, event)
                        self.run_context.messages.append(
                            Message(role="user", content=image_parts)
                        )
                        logger.debug(
                            f"Appended {len(cached_images)} cached image(s) to context for LLM review"
                        )
            for source_review in source_reviews:
                if isinstance(source_review.content, list):
                    self._append_reply_envelope_anchor(source_review.content, event)
            self.run_context.messages.extend(source_reviews)

            self.req.append_tool_calls_result(tool_calls_result)

    async def step_until_done(
        self, max_step: int
    ) -> T.AsyncGenerator[AgentResponse, None]:
        """Process steps until the agent is done."""
        self._step_budget_max = max_step
        self._step_budget_used = 0
        self._step_budget_notified = set()
        step_count = 0
        while not self.done() and step_count < max_step:
            step_count += 1
            async with aclosing(self.step()) as responses:
                async for resp in responses:
                    yield resp

        #  如果循环结束了但是 agent 还没有完成，说明是达到了 max_step
        if not self.done():
            logger.warning(
                f"Agent reached max steps ({max_step}), forcing a final response."
            )
            # 拔掉所有工具
            if self.req:
                self.req.func_tool = None
            # No further tool calls can execute in this run; release waiting
            # follow-up tickets immediately so they enter the session queue in order.
            self._close_follow_up_intake()
            # 注入提示词
            self.run_context.messages.append(
                Message(
                    role="user",
                    content=self.MAX_STEPS_REACHED_PROMPT,
                )
            )
            # 再执行最后一步
            async with aclosing(self.step()) as responses:
                async for resp in responses:
                    yield resp

    async def _handle_function_tools(
        self,
        req: ProviderRequest,
        llm_response: LLMResponse,
    ) -> T.AsyncGenerator[_HandleFunctionToolsResult, None]:
        """处理函数工具调用。"""
        tool_call_result_blocks: list[ToolCallMessageSegment] = []
        logger.info(f"Agent 使用工具: {llm_response.tools_call_name}")

        def _append_tool_call_result(
            tool_call_id: str, content: str, source_refs=()
        ) -> None:
            text = self._merge_follow_up_notice(content)
            tool_call_result_blocks.append(
                ToolCallMessageSegment(
                    role="tool",
                    tool_call_id=tool_call_id,
                    content=[TextPart(text=text, source_refs=source_refs)]
                    if source_refs
                    else text,
                ),
            )

        # 执行函数调用
        for func_tool_name, func_tool_args, func_tool_id in zip(
            llm_response.tools_call_name,
            llm_response.tools_call_args,
            llm_response.tools_call_ids,
        ):
            private_thread = func_tool_name == "memory_companion_thread"
            tool_result_blocks_start = len(tool_call_result_blocks)
            tool_call_streak = self._track_tool_call_streak(
                func_tool_name,
                func_tool_args,
            )
            yield _HandleFunctionToolsResult.from_message_chain(
                MessageChain(
                    type="tool_call",
                    chain=[
                        Json(
                            data={
                                "id": func_tool_id,
                                "name": func_tool_name,
                                "args": {} if private_thread else func_tool_args,
                                "ts": time.time(),
                            }
                        )
                    ],
                )
            )
            try:
                if not req.func_tool:
                    return

                if (
                    self.tool_schema_mode == "skills_like"
                    and self._skill_like_raw_tool_set
                ):
                    # in 'skills_like' mode, raw.func_tool is light schema, does not have handler
                    # so we need to get the tool from the raw tool set
                    func_tool = self._skill_like_raw_tool_set.get_tool(func_tool_name)
                    available_tools = self._skill_like_raw_tool_set.names()
                else:
                    func_tool = req.func_tool.get_tool(func_tool_name)
                    available_tools = req.func_tool.names()

                if func_tool_name in self._reply_drawing_tools:
                    _append_tool_call_result(
                        func_tool_id,
                        "Use private.drawing_request in the final reply for drawing.",
                    )
                    continue

                #  Some API may return None for tools with no parameters
                if func_tool_args is None:
                    func_tool_args = {}
                if not private_thread:
                    logger.info(f"使用工具：{func_tool_name}，参数：{func_tool_args}")

                if not func_tool:
                    logger.warning(f"未找到指定的工具: {func_tool_name}，将跳过。")
                    _append_tool_call_result(
                        func_tool_id,
                        f"error: Tool {func_tool_name} not found. Available tools are: {', '.join(available_tools)}",
                    )
                    continue

                valid_params = {}  # 参数过滤：只传递函数实际需要的参数

                # 获取实际的 handler 函数
                if func_tool.handler:
                    logger.debug(
                        f"工具 {func_tool_name} 期望的参数: {func_tool.parameters}",
                    )
                    if func_tool.parameters and func_tool.parameters.get("properties"):
                        expected_params = set(func_tool.parameters["properties"].keys())

                        valid_params = {
                            k: v
                            for k, v in func_tool_args.items()
                            if k in expected_params
                        }

                    # 记录被忽略的参数
                    ignored_params = set(func_tool_args.keys()) - set(
                        valid_params.keys(),
                    )
                    if ignored_params:
                        logger.warning(
                            f"工具 {func_tool_name} 忽略非期望参数: {ignored_params}",
                        )
                else:
                    # 如果没有 handler（如 MCP 工具），使用所有参数
                    valid_params = func_tool_args

                try:
                    await self.agent_hooks.on_tool_start(
                        self.run_context,
                        func_tool,
                        {} if private_thread else valid_params,
                    )
                except Exception as e:
                    logger.error(f"Error in on_tool_start hook: {e}", exc_info=True)

                executor = self.tool_executor.execute(
                    tool=func_tool,
                    run_context=self.run_context,
                    **valid_params,  # 只传递有效的参数
                )

                _final_resp: CallToolResult | None = None
                async with aclosing(self._iter_tool_executor_results(executor)) as _exec_results:  # type: ignore
                    async for resp in _exec_results:
                        if isinstance(resp, CallToolResult):
                            res = resp
                            _final_resp = resp
                            if not res.content:
                                _append_tool_call_result(
                                    func_tool_id,
                                    "The tool returned no content.",
                                )
                                continue

                            result_parts: list[str] = []
                            is_plain_text_result = all(
                                isinstance(item, TextContent)
                                or (
                                    isinstance(item, EmbeddedResource)
                                    and isinstance(item.resource, TextResourceContents)
                                )
                                for item in res.content
                            )
                            native_sources = (
                                res.content_sources
                                if isinstance(res, HostToolResult)
                                else {}
                            )
                            for index, content_item in enumerate(res.content):
                                if isinstance(content_item, TextContent):
                                    result_parts.append(content_item.text)
                                    image_sources = tuple(
                                        ref
                                        for ref in native_sources.get(index, ())
                                        if isinstance(ref, ImageSourceReference)
                                    )
                                    if image_sources:
                                        yield _HandleFunctionToolsResult(
                                            kind="source_review",
                                            source_review=Message(
                                                role="user",
                                                content=[
                                                    TextPart(
                                                        text=f"[Original images from tool '{func_tool_name}'; the completed observation is in its preceding result.]",
                                                        source_images=image_sources,
                                                    )
                                                ],
                                            ),
                                        )
                                elif isinstance(content_item, ImageContent):
                                    resource = (
                                        res.image_resources.get(index)
                                        if isinstance(res, HostToolResult)
                                        else None
                                    )
                                    source_images = tuple(
                                        ref
                                        for ref in native_sources.get(index, ())
                                        if isinstance(ref, ImageSourceReference)
                                    )
                                    if resource is not None and source_images:
                                        result_parts.append(
                                            f"Original image available at path='{resource.path}'. "
                                            "Review the image below before deciding whether to send it."
                                        )
                                        yield _HandleFunctionToolsResult(
                                            kind="source_review",
                                            source_review=Message(
                                                role="user",
                                                content=[
                                                    TextPart(
                                                        text=f"[Original image from tool '{func_tool_name}', path='{resource.path}']"
                                                    ),
                                                    ImageURLPart(
                                                        image_url=ImageURLPart.ImageURL(
                                                            url=f"data:{content_item.mimeType};base64,{content_item.data}",
                                                            id=str(resource.path),
                                                        ),
                                                        source_images=source_images,
                                                    ),
                                                ],
                                            ),
                                        )
                                        continue
                                    # Cache the image instead of sending directly
                                    cached_img = tool_image_cache.save_image(
                                        base64_data=content_item.data,
                                        tool_call_id=func_tool_id,
                                        tool_name=func_tool_name,
                                        index=index,
                                        mime_type=content_item.mimeType or "image/png",
                                    )
                                    result_parts.append(
                                        f"Image returned and cached at path='{cached_img.file_path}'. "
                                        f"Review the image below. Use send_message_to_user to send it to the user if satisfied, "
                                        f"with type='image' and path='{cached_img.file_path}'."
                                    )
                                    # Yield image info for LLM visibility (will be handled in step())
                                    yield _HandleFunctionToolsResult.from_cached_image(
                                        cached_img,
                                        tuple(
                                            ref
                                            for ref in native_sources.get(index, ())
                                            if isinstance(ref, ImageSourceReference)
                                        ),
                                    )
                                elif isinstance(content_item, EmbeddedResource):
                                    resource = content_item.resource
                                    if isinstance(resource, TextResourceContents):
                                        result_parts.append(resource.text)
                                    elif (
                                        isinstance(resource, BlobResourceContents)
                                        and resource.mimeType
                                        and resource.mimeType.startswith("image/")
                                    ):
                                        # Cache the image instead of sending directly
                                        cached_img = tool_image_cache.save_image(
                                            base64_data=resource.blob,
                                            tool_call_id=func_tool_id,
                                            tool_name=func_tool_name,
                                            index=index,
                                            mime_type=resource.mimeType,
                                        )
                                        result_parts.append(
                                            f"Image returned and cached at path='{cached_img.file_path}'. "
                                            f"Review the image below. Use send_message_to_user to send it to the user if satisfied, "
                                            f"with type='image' and path='{cached_img.file_path}'."
                                        )
                                        # Yield image info for LLM visibility
                                        yield _HandleFunctionToolsResult.from_cached_image(
                                            cached_img,
                                            tuple(
                                                ref
                                                for ref in native_sources.get(index, ())
                                                if isinstance(ref, ImageSourceReference)
                                            ),
                                        )
                                    else:
                                        result_parts.append(
                                            "The tool has returned a data type that is not supported."
                                        )
                            if result_parts:
                                raw_inline_result = "\n\n".join(result_parts)
                                search_hint = ""
                                if is_plain_text_result:
                                    tracker = self._get_search_url_tracker()
                                    if tracker is not None:
                                        with suppress(Exception):
                                            hint = tracker.observe_tool_result(
                                                func_tool_name, raw_inline_result
                                            )
                                            if hint:
                                                search_hint = f"\n\n{hint}"
                                inline_result = await self._materialize_large_tool_result(
                                    tool_call_id=func_tool_id,
                                    content=raw_inline_result,
                                )
                                _append_tool_call_result(
                                    func_tool_id,
                                    inline_result
                                    + search_hint
                                    + self._build_repeated_tool_call_guidance(
                                        func_tool_name, tool_call_streak
                                    ),
                                    source_refs=tuple(
                                        dict.fromkeys(
                                            SourceReference.model_validate(
                                                ref.model_dump(
                                                    exclude={"positions", "video"}
                                                )
                                            )
                                            for refs in native_sources.values()
                                            for ref in refs
                                        )
                                    ),
                                )

                        elif resp is None:
                            # Tool 直接请求发送消息给用户
                            # 这里我们将直接结束 Agent Loop
                            # 发送消息逻辑在 ToolExecutor 中处理了
                            logger.warning(
                                f"{func_tool_name} 没有返回值，或者已将结果直接发送给用户。"
                            )
                            self._transition_state(AgentState.DONE)
                            self.stats.end_time = time.time()
                            # Direct-send tools terminate the loop; release unconsumed
                            # follow-ups before appending the terminal tool block so
                            # they are never silently marked consumed.
                            self._close_follow_up_intake()
                            _append_tool_call_result(
                                func_tool_id,
                                "The tool has no return value, or has sent the result directly to the user."
                                + self._build_repeated_tool_call_guidance(
                                    func_tool_name, tool_call_streak
                                ),
                            )
                        else:
                            # 不应该出现其他类型
                            logger.warning(
                                f"Tool 返回了不支持的类型: {type(resp)}。",
                            )
                            _append_tool_call_result(
                                func_tool_id,
                                "*The tool has returned an unsupported type. Please tell the user to check the definition and implementation of this tool.*"
                                + self._build_repeated_tool_call_guidance(
                                    func_tool_name, tool_call_streak
                                ),
                            )

                try:
                    await self.agent_hooks.on_tool_end(
                        self.run_context,
                        func_tool,
                        {} if private_thread else func_tool_args,
                        None if private_thread else _final_resp,
                    )
                except Exception as e:
                    logger.error(f"Error in on_tool_end hook: {e}", exc_info=True)
            except Exception as e:
                if isinstance(e, _ToolExecutionInterrupted):
                    raise
                logger.warning(traceback.format_exc())
                _append_tool_call_result(
                    func_tool_id,
                    f"error: {e!s}"
                    + self._build_repeated_tool_call_guidance(
                        func_tool_name, tool_call_streak
                    ),
                )

            if len(tool_call_result_blocks) > tool_result_blocks_start:
                tool_result_content = "[private]" if private_thread else str(tool_call_result_blocks[-1].content)
                yield _HandleFunctionToolsResult.from_message_chain(
                    MessageChain(
                        type="tool_call_result",
                        chain=[
                            Json(
                                data={
                                    "id": func_tool_id,
                                    "ts": time.time(),
                                    "result": tool_result_content,
                                }
                            )
                        ],
                    )
                )
                logger.info(f"Tool `{func_tool_name}` Result: {tool_result_content}")

        # 处理函数调用响应
        if tool_call_result_blocks:
            yield _HandleFunctionToolsResult.from_tool_call_result_blocks(
                tool_call_result_blocks
            )

    def _build_tool_requery_context(
        self,
        tool_names: list[str],
        extra_instruction: str | None = None,
    ) -> list[Message]:
        """Keep source bindings until the parameter request's final projection.

        Args:
            tool_names: Selected tools whose parameter schemas will be exposed.
            extra_instruction: Optional existing parameter repair instruction.

        Returns:
            Original message objects and one temporary provider-only instruction.
            Serialization happens after current source authorization.
        """
        contexts = list(self._provider_context())
        instruction = self.SKILLS_LIKE_REQUERY_INSTRUCTION_TEMPLATE.format(
            tool_names=", ".join(tool_names)
        )
        if extra_instruction:
            instruction = f"{instruction}\n{extra_instruction}"
        instruction_message = Message(role="user", content=instruction)
        instruction_message._no_save = True
        contexts.append(instruction_message)
        return contexts

    @staticmethod
    def _has_meaningful_assistant_reply(llm_resp: LLMResponse) -> bool:
        text = (llm_resp.completion_text or "").strip()
        return bool(text)

    def _build_tool_subset(self, tool_set: ToolSet, tool_names: list[str]) -> ToolSet:
        """Build a subset of tools from the given tool set based on tool names."""
        subset = ToolSet()
        for name in tool_names:
            tool = tool_set.get_tool(name)
            if tool:
                subset.add_tool(tool)
        return subset

    async def _resolve_tool_exec(
        self,
        llm_resp: LLMResponse,
    ) -> T.AsyncGenerator[LLMResponse, None]:
        """Re-query parameter schemas while forwarding actual streaming chunks.

        Args:
            llm_resp: Initial tool-selection response.

        Yields:
            Provider chunks followed by the resolved complete response.
        """
        tool_names = [
            name
            for name in llm_resp.tools_call_name
            if name not in self._reply_drawing_tools
        ]
        if not tool_names:
            yield llm_resp
            return
        full_tool_set = self.req.func_tool
        if not isinstance(full_tool_set, ToolSet):
            yield llm_resp
            return

        subset = self._build_tool_subset(full_tool_set, tool_names)
        if not subset.tools:
            yield llm_resp
            return

        if isinstance(self._tool_schema_param_set, ToolSet):
            param_subset = self._build_tool_subset(
                self._tool_schema_param_set, tool_names
            )
            if param_subset.tools and tool_names:
                for attempt in range(2):
                    contexts = self._build_tool_requery_context(
                        tool_names,
                        extra_instruction=self.SKILLS_LIKE_REQUERY_REPAIR_INSTRUCTION
                        if attempt
                        else None,
                    )
                    has_stream_output = False
                    stream_usage: TokenUsage | None = None
                    try:
                        async with aclosing(
                            self._iter_llm_responses(
                                retry_request=bool(attempt),
                                payload_override={
                                    "contexts": contexts,
                                    "func_tool": param_subset,
                                },
                            )
                        ) as responses:
                            async for response in responses:
                                if response.usage is not None:
                                    stream_usage = response.usage
                                if response.is_chunk:
                                    has_stream_output = has_stream_output or bool(
                                        response.completion_text
                                        or response.reasoning_content
                                        or response.result_chain
                                        or response.tools_call_name
                                    )
                                    yield response
                                else:
                                    if (
                                        response.role == "err"
                                        and not response.finish_reason
                                    ):
                                        response.finish_reason = (
                                            "stream_interrupted"
                                            if has_stream_output
                                            else "provider_error"
                                        )
                                    llm_resp = response
                                    self._record_model_usage(
                                        response.usage, response.context_usage
                                    )
                                    self._sanitize_malformed_tool_calls(llm_resp)
                    except NativeInputRecalled:
                        raise
                    except ProviderContentBlockedError as exc:
                        usage = exc.usage or stream_usage
                        if usage is not None:
                            self.stats.token_usage += usage
                        llm_resp = LLMResponse(
                            role="err",
                            completion_text="服务方拒绝了这次生成，回复未能完成。",
                            usage=usage,
                            finish_reason="content_blocked",
                        )
                        break
                    except Exception as exc:  # noqa: BLE001
                        self._record_provider_request_error(
                            self.provider.provider_config.get("id", "<unknown>"),
                            exc,
                            tool_requery=True,
                        )
                        usage = getattr(exc, "usage", None) or stream_usage
                        if usage is not None:
                            self.stats.token_usage += usage
                        llm_resp = LLMResponse(
                            role="err",
                            completion_text=(
                                "生成连接在流式输出途中中断，回复未能完成。"
                                if has_stream_output
                                else "模型服务暂时不可用，回复未能完成。"
                            ),
                            usage=usage,
                            finish_reason=(
                                "stream_interrupted"
                                if has_stream_output
                                else "provider_error"
                            ),
                        )
                        break
                    if self._is_stop_requested():
                        return
                    if (
                        llm_resp.role == "err"
                        or llm_resp.tools_call_name
                        or self._has_meaningful_assistant_reply(llm_resp)
                    ):
                        break
                    logger.warning(
                        "Tool re-query returned no calls or explanation; retrying."
                    )

        yield llm_resp

    def _finalize_error(self, response):
        """Keep main and tool-parameter generation failures out of success history.

        Args:
            response: Final technical error with its original usage and reason.

        Returns:
            The standard terminal error event consumed by the existing transport.
        """
        self.final_llm_resp = response
        self.stats.end_time = time.time()
        self._transition_state(AgentState.ERROR)
        self._close_follow_up_intake()
        error = self._get_persona_custom_error_message() or (
            f"LLM 响应错误: {response.completion_text or '未知错误'}"
        )
        return AgentResponse(
            type="err",
            data=AgentResponseData(
                chain=MessageChain(
                    type="content_blocked"
                    if response.finish_reason == "content_blocked"
                    else "generation_error"
                ).message(error),
                failure_reason=response.finish_reason or "generation_error",
            ),
        )

    def done(self) -> bool:
        """检查 Agent 是否已完成工作"""
        return self._state in (AgentState.DONE, AgentState.ERROR)

    def request_stop(self) -> None:
        self._abort_signal.set()

    def _is_stop_requested(self) -> bool:
        return self._abort_signal.is_set()

    def was_aborted(self) -> bool:
        return self._aborted

    def get_final_llm_resp(self) -> LLMResponse | None:
        return self.final_llm_resp

    async def _finalize_aborted_step(self) -> AgentResponse:
        logger.info("Agent execution was requested to stop by user.")

        self.run_context.messages.extend(
            [
                Message(
                    role="user",
                    content=[TextPart(text=self.USER_INTERRUPTION_REQUEST)],
                ),
                Message(
                    role="assistant",
                    content=[TextPart(text=self.USER_INTERRUPTION_MESSAGE)],
                ),
            ]
        )

        interrupted_resp = LLMResponse(
            role="assistant",
            completion_text=self.USER_INTERRUPTION_MESSAGE,
            finish_reason="user_aborted",
        )
        self.final_llm_resp = interrupted_resp
        self._aborted = True
        self._transition_state(AgentState.DONE)
        self.stats.end_time = time.time()

        self._close_follow_up_intake()
        try:
            await self.agent_hooks.on_agent_done(self.run_context, interrupted_resp)
        except Exception as e:
            logger.error(f"Error in on_agent_done hook: {e}", exc_info=True)

        return AgentResponse(
            type="aborted",
            data=AgentResponseData(chain=MessageChain(type="aborted")),
        )

    async def _close_executor(self, executor: T.Any) -> None:
        close_executor = getattr(executor, "aclose", None)
        if close_executor is None:
            return
        with suppress(asyncio.CancelledError, RuntimeError, StopAsyncIteration):
            await close_executor()

    async def _iter_tool_executor_results(
        self,
        executor: T.AsyncGenerator[ToolExecutorResultT, None],
    ) -> T.AsyncGenerator[ToolExecutorResultT, None]:
        executor = iterate_in_task(executor)

        async def _next_executor_result() -> ToolExecutorResultT:
            return await anext(executor)

        try:
            while True:
                if self._is_stop_requested():
                    raise _ToolExecutionInterrupted(
                        "Tool execution interrupted before reading the next tool result."
                    )

                next_result_task = asyncio.create_task(_next_executor_result())
                abort_task = asyncio.create_task(self._abort_signal.wait())
                try:
                    done, _ = await asyncio.wait(
                        {next_result_task, abort_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    if abort_task in done:
                        if not next_result_task.done():
                            next_result_task.cancel()
                            with suppress(asyncio.CancelledError, StopAsyncIteration):
                                await next_result_task
                        raise _ToolExecutionInterrupted(
                            "Tool execution interrupted by a stop request."
                        )

                    try:
                        yield next_result_task.result()
                    except StopAsyncIteration:
                        return
                except asyncio.CancelledError:
                    if not next_result_task.done():
                        next_result_task.cancel()
                    # The reader must finish before its async generator can be closed.
                    await asyncio.gather(next_result_task, return_exceptions=True)
                    raise
                finally:
                    if not abort_task.done():
                        abort_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await abort_task
        finally:
            await executor.aclose()
