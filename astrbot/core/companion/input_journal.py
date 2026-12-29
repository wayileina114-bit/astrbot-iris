"""Accepted native inputs retain their exact source intent before waiting."""

import asyncio
import hashlib
import json
import time
import uuid
import weakref
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace

from sqlalchemy import func, select, text

from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceRevision
from astrbot.core.exceptions import NativeInputRecalled
from astrbot.core.message.message_event_result import ResponseSendReceipt

from .participation import (
    DirectAdmission,
    GroupAdmission,
    PokeAdmission,
    input_admission,
)
from .prepared_requests import NativePreparedRequests


@dataclass(frozen=True, eq=False)
class NativeFollowUp:
    """One accepted original input offered to the actual existing native runner."""

    owner: object = field(repr=False)
    event: object = field(repr=False)
    runner: object = field(repr=False)
    admission: object = field(repr=False)
    configuration: object = field(repr=False)
    domain: str
    conversation_id: str | None
    conversation_owner: object = field(repr=False)

    def current(self, runner):
        """Check exact original source and compatible active native consumer.

        Args:
            runner: Actual original main runner that owns the held tool.

        Returns:
            Whether this source still belongs to this current runner and domain.
        """
        parent = getattr(runner, "_host_input_submission", None)
        actual = getattr(getattr(runner.run_context, "context", None), "event", None)
        from astrbot.core.provider.entities import ProviderRequest

        request = self.event.get_extra("provider_request")
        if request is not None and (
            not isinstance(request, ProviderRequest)
            or request.model
            and request.model != (runner.req.model or runner.provider.get_model())
            or request.session_id
            and request.session_id != runner.req.session_id
            or request.conversation
            and request.conversation.cid != self.conversation_id
            or request.system_prompt
            and request.system_prompt != runner.req.system_prompt
            or request.func_tool is not None
            and request.func_tool is not runner.req.func_tool
            or request.tool_calls_result is not None
            or request.context_prefix_parts
            or request.context_anchored_parts
            or request.context_source_references
        ):
            # A different actual request keeps its selected original consumer;
            # it is not silently converted into this held tool's continuation.
            return False
        return (
            self.runner is runner
            and isinstance(parent, HostInputSubmission)
            and parent.owner is self.owner
            and actual is parent.event
            and self.owner._current(self.event, self.admission)
            and self.owner.context.companion.domain(self.event) == self.domain
            and self.owner.context.companion.domain(actual) == self.domain
            and self.event.get_sender_id() == actual.get_sender_id()
            and all(
                self.event.get_extra(key) == actual.get_extra(key)
                for key in ("selected_provider", "selected_model")
            )
            and (runner.req.conversation.cid if runner.req.conversation else None)
            == self.conversation_id
            and self.owner.context.conversation_manager is self.conversation_owner
            and getattr(self.conversation_owner, "session_conversations", {}).get(
                self.event.unified_msg_origin, self.conversation_id
            )
            == self.conversation_id
        )


@dataclass(frozen=True, eq=False)
class NativeInputRecovery:
    """Exact canonical provenance issued by the current journal, never a flag."""

    owner: object = field(repr=False)
    event: object = field(repr=False)
    platform: object = field(repr=False)
    identity: str
    origin: str
    actor_id: str
    route: tuple
    observation: object = field(repr=False)
    admission_kind: str = "group"
    prepared_persona: str | None = None

    def current(self, event, sources):
        """Check the actual issuer, physical account and unchanged resume event.

        Args:
            event: Exact reconstructed original platform event.
            sources: Source owner about to bind or consume the original revision.

        Returns:
            Whether the typed resume grant still belongs to these native owners.
        """
        owner = self.owner
        return (
            self.event() is event
            and owner.hooks.active
            and owner.context.companion_hooks is owner.hooks
            and owner.context.companion is owner._authority
            and owner.context.sources is sources is owner.sources
            and owner._reconstructed.get(self.identity) is event
            and owner.context.get_platform_inst(event.get_platform_id())
            is self.platform
            and self.platform.bot is event.bot
            and any(
                str(account) == event.get_self_id()
                for account in getattr(event.bot, "_wsr_api_clients", {})
            )
            and sources._scope(event) == self.observation.scope
            and str(event.message_obj.message_id) == self.observation.source_id
            and str(event.unified_msg_origin) == self.origin
            and event.get_sender_id() == self.actor_id
            and (
                self.prepared_persona is None
                or event.get_extra("_trace_persona_id") == self.prepared_persona
            )
            and tuple(
                event.get_extra(key) for key in ("selected_provider", "selected_model")
            )
            == self.route
        )


@dataclass(frozen=True, eq=False)
class HostInputSubmission:
    """A native runner's exact accepted inputs, never decoded from model fields."""

    owner: object = field(repr=False)
    _runner: object = field(repr=False)
    event: object = field(repr=False)
    inputs: tuple = field(repr=False)
    routes: tuple = field(default=(), repr=False)
    token: str = field(default_factory=lambda: uuid.uuid4().hex, repr=False)

    @property
    def runner(self):
        """Return the exact live runner without keeping its turn alive."""
        if isinstance(self._runner, weakref.ReferenceType):
            return self._runner()
        return self._runner

    @property
    def claimed(self):
        """Whether this owner received the committed submission claim."""
        return self in self.owner._claimed

    def enter_transport(self, runner):
        """Check live ownership after claim awaits, before possible SDK work."""
        if (
            self.runner is not runner
            or not self.claimed
            or runner.run_context.context.event is not self.event
            or any(
                not self.owner._current(actual, admission)
                for actual, _domain, _identity, admission in self.inputs
            )
            or len(self.routes) != len(self.inputs)
            or any(
                tuple(
                    actual.get_extra(key)
                    for key in ("selected_provider", "selected_model")
                )
                != route
                for (actual, _domain, _identity, _admission), route in zip(
                    self.inputs, self.routes
                )
            )
            or self.owner.context.get_provider_by_id(
                runner.provider.provider_config["id"]
            )
            is not runner.provider
            or any(
                ticket.native_collected
                and not ticket.consumed
                and not ticket.native_source.current(runner)
                for ticket in getattr(runner, "_native_follow_ups", ())
            )
        ):
            raise ValueError("Native input owner changed before transport")
        entered = self.owner._entered.setdefault(self, set())
        if len(self.inputs) > 1 and len(entered) < len(self.inputs):
            # Only a newly entered model request can add a source to later output.
            self.event.set_extra(
                "_source_group_reply_inputs",
                tuple(
                    (admission.scope, admission.source_id, admission.revision)
                    for actual, _domain, _identity, admission in self.inputs
                    if actual is not self.event
                ),
            )
        entered.update(
            (domain, identity) for _event, domain, identity, _ in self.inputs
        )
        for ticket in getattr(runner, "_native_follow_ups", ()):
            continuation = ticket.native_source
            if (
                continuation is None
                or not ticket.native_collected
                or ticket.consumed
                or not any(
                    actual is continuation.event and admission is continuation.admission
                    for actual, _, _, admission in self.inputs
                )
            ):
                continue
            # A later tool-loop input joins the memory batch only once
            # its model request enters transport. Quoted sources and
            # collected-but-cancelled tickets must stay out of the batch.
            admission = continuation.admission
            if (
                isinstance(admission, DirectAdmission)
                and admission.actor_id == self.event.get_sender_id()
                and admission.scope == self.owner.sources._scope(self.event)
                and admission.origin == str(self.event.unified_msg_origin)
            ):
                refs = self.event.get_extra("_companion_batch_refs") or ()
                ref = (admission.source_id, admission.revision)
                if ref not in refs:
                    self.event.set_extra("_companion_batch_refs", (*refs, ref))
            ticket.consumed = True
            ticket.resolved.set()

    async def submit(self, runner):
        """Commit potential submission before the actual original SDK is invoked."""
        await self.owner.submit(self, runner)

    async def begin_transport(self, runner, *, prepare):
        """Prepare a claimed request before marking its actual SDK entry.

        Args:
            runner: The original runner owning this native request.
            prepare: Async preparation of the provider payload before SDK entry.

        Returns:
            The prepared provider payload, or None if the runner was stopped.

        Raises:
            NativeInputRecalled: An exact input was recalled before SDK entry.
        """
        references = (
            (admission.scope, admission.source_id)
            for _event, _domain, _identity, admission in self.inputs
        )
        with self.owner.sources.watch_recalls(references) as recalled:
            await self.submit(runner)
            if recalled.is_set():
                raise NativeInputRecalled
            if runner._is_stop_requested():
                return None
            payload = await prepare()
            if recalled.is_set():
                raise NativeInputRecalled
            if runner._is_stop_requested():
                return None
            from .participation import group_join_current

            if not group_join_current(self.event):
                raise NativeInputRecalled
            self.enter_transport(runner)
            return payload

    async def finish(self, runner):
        """Settle this exact claim without granting access to the original input."""
        current = getattr(runner, "_host_input_submission", self)
        if (
            not isinstance(current, HostInputSubmission)
            or current.owner is not self.owner
            or current.token != self.token
        ):
            raise ValueError("Native input submission replacement is invalid")
        await self.owner.finish(current, runner)


class HostInputJournal:
    """Keep original source intents and exact handler data without owning dispatch."""

    def __init__(self, hooks):
        self.hooks, self.context = hooks, hooks.context
        self.sources = self.context.sources
        self.database = self.sources.database
        self._authority = None
        self._accepted = weakref.WeakKeyDictionary()
        self._claimed = weakref.WeakSet()
        self._entered = weakref.WeakKeyDictionary()
        self._followup_adoptions = weakref.WeakKeyDictionary()
        self._recovered = False
        self._recovery_lock = asyncio.Lock()
        self._reconstruction_lock = asyncio.Lock()
        self._reconstructed = weakref.WeakValueDictionary()
        self.requests = NativePreparedRequests(self.context)

    async def followup(self, event, configuration):
        """Offer a committed direct source only to its actual compatible native run.

        Args:
            event: Original post-handler source already accepted by this journal.
            configuration: Original collection configuration for this selected input.

        Returns:
            Typed continuation or None when the old runner cannot consume it.
        """
        from astrbot.core.pipeline.process_stage.follow_up import _ACTIVE_AGENT_RUNNERS

        from .command_input import prepare_command_input

        runner = _ACTIVE_AGENT_RUNNERS.get(event.unified_msg_origin)
        parent = getattr(runner, "_host_input_submission", None)
        accepted = self._accepted.get(event)
        if (
            not isinstance(parent, HostInputSubmission)
            or parent.owner is not self
            or accepted is None
            or not isinstance(accepted[2], DirectAdmission)
            or parent.event.get_sender_id() != event.get_sender_id()
            or runner.done()
            or runner._is_stop_requested()
        ):
            return None
        current = await self.context.conversation_manager.get_curr_conversation_id(
            event.unified_msg_origin
        )
        if current != (
            runner.req.conversation.cid if runner.req.conversation else None
        ):
            return None
        if await prepare_command_input(self.context, event) is None:
            return None
        continuation = NativeFollowUp(
            self,
            event,
            runner,
            accepted[2],
            configuration,
            self.context.companion.domain(event),
            current,
            self.context.conversation_manager,
        )
        return continuation if continuation.current(runner) else None

    async def collect_followups(self, runner, tickets):
        """Collect complete later inputs into this original runner, without a model.

        Args:
            runner: Actual original native tool-loop consumer.
            tickets: Selected original tickets with program-issued continuations.

        Raises:
            ValueError: A source, conversation, account, route or native owner changed.
        """
        from astrbot.core.agent.message import (
            HistorySourceBinding,
            Message,
            TextPart,
            bind_checkpoint_messages,
        )
        from astrbot.core.astr_main_agent import (
            _collect_group_inputs,
            _MediaPreparationBudget,
            _prepare_bound_media,
        )
        from astrbot.core.provider.entities import ProviderRequest
        from astrbot.core.source_native_media import NativeChatMedia
        from astrbot.core.utils.image_input import prepare_request_images
        from astrbot.core.utils.media_utils import normalize_model_image_max_size

        from .evidence import PreparedSource, extends_preparation

        parent = runner._host_input_submission
        event = parent.event
        prepared = event.get_extra("_companion_prepared")
        additions, snapshots = [], []
        active_media = runner.req.native_chat_media
        media_additions = NativeChatMedia(
            (), trace_id=getattr(event, "qq_timing_id", "")
        )
        remaining_media_bytes = (active_media or media_additions).remaining_bytes
        media_budget=None
        for ticket in tickets:
            continuation = ticket.native_source
            if not isinstance(continuation, NativeFollowUp) or not continuation.current(
                runner
            ):
                raise ValueError("Native follow-up consumer changed before collection")
            actual = continuation.event
            if await self.hooks.admit_direct(actual) is None:
                raise ValueError("Later native input is no longer selected")
            selected = await self.context.conversation_manager.get_curr_conversation_id(
                actual.unified_msg_origin
            )
            if selected != continuation.conversation_id:
                raise ValueError("Later native conversation changed before collection")
            collected = ProviderRequest(
                session_id=runner.req.session_id, model=runner.req.model
            )
            settings = (
                continuation.configuration.provider_settings
                or self.context.get_config(umo=event.unified_msg_origin).get(
                    "provider_settings", {}
                )
            )
            if media_budget is None:
                media_budget = _MediaPreparationBudget(
                    settings.get("media_prepare_timeout")
                )
            previous = event.get_extra("_companion_group_pending_inputs")
            try:
                event.set_extra(
                    "_companion_group_pending_inputs",
                    ((actual, input_admission(actual)),),
                )
                await _collect_group_inputs(
                    event,
                    self.context,
                    continuation.configuration,
                    collected,
                    set(),
                    provider=runner.provider,
                    media_budget=media_budget,
                )
            finally:
                event.set_extra("_companion_group_pending_inputs", previous)
            await _prepare_bound_media(
                event,
                collected,
                runner.provider,
                self.context,
                media_budget,
                remaining_bytes=remaining_media_bytes,
            )
            if projected := collected.native_chat_media:
                media_additions.entries.update(projected.entries)
                remaining_media_bytes -= sum(
                    entry.size_bytes for entry in projected.entries.values()
                )
            options = settings.get("image_compress_options", {})
            await prepare_request_images(
                collected,
                event,
                max_size=normalize_model_image_max_size(
                    options.get("max_size") if isinstance(options, dict) else None
                ),
                prepared={},
            )
            images = self.context.companion_images
            collected.image_source_metadata = images.request_references(
                event, collected.image_urls, collected.prepared_image_sources
            )
            if not continuation.current(runner) or not extends_preparation(
                event.get_extra("_companion_prepared"), prepared
            ):
                raise ValueError("Later source owner changed during collection")
            actual_sources = []
            for identity, revision in collected.context_source_ids:
                source = await self.sources.read(event, identity, revision=revision)
                if source.get("state") != "available":
                    raise ValueError(
                        "Later native source was withdrawn during collection"
                    )
                actual_sources.append(PreparedSource.from_source(identity, source))
            source = await self.sources.read(
                event,
                continuation.admission.source_id,
                revision=continuation.admission.revision,
            )
            if source.get("state") != "available":
                raise ValueError("Later original source is unavailable")
            actual_sources.append(
                PreparedSource.from_source(continuation.admission.source_id, source)
            )
            if not additions:
                collected.extra_user_content_parts.insert(
                    0,
                    TextPart(
                        text=runner.FOLLOW_UP_NOTICE_TEMPLATE.format(
                            follow_up_lines="\n".join(
                                f"{index}. Source {item.native_source.admission.source_id} "
                                f"revision {item.native_source.admission.revision}; "
                                "complete content and media follow."
                                for index, item in enumerate(tickets, 1)
                            )
                        ),
                    ),
                )
            # Keep canonical pixels; the original provider-only visual projector
            # selects original images or the configured caption route afterwards.
            body = await collected.assemble_context()
            if await self.context.conversation_manager.get_curr_conversation_id(
                actual.unified_msg_origin
            ) != continuation.conversation_id or not continuation.current(runner):
                raise ValueError("Later native conversation changed during collection")
            message = Message.model_validate(body)
            message._source_binding = HistorySourceBinding(
                self.sources._scope(event),
                event.get_extra("_trace_persona_id"),
                tuple(
                    dict.fromkeys(
                        (item.message_id, item.revision) for item in actual_sources
                    )
                ),
            )
            for context_message in bind_checkpoint_messages(collected.contexts):
                context_message._source_binding = (
                    HistorySourceBinding(
                        message._source_binding.scope,
                        message._source_binding.persona_id,
                        message._source_binding.source_refs,
                        complete=context_message._source_binding.complete,
                        base=context_message._source_binding,
                    )
                    if context_message._source_binding is not None
                    else message._source_binding
                )
                additions.append(context_message)
            additions.append(message)
            snapshots.extend(actual_sources)
        current = event.get_extra("_companion_prepared")
        if not extends_preparation(current, prepared) or any(
            not ticket.native_source.current(runner) for ticket in tickets
        ):
            raise ValueError("Native follow-up source changed before adoption")
        combined = {item.message_id: item for item in current.sources}
        combined.update((item.message_id, item) for item in snapshots)
        inputs, routes = list(parent.inputs), list(parent.routes)
        for ticket in tickets:
            actual = ticket.native_source.event
            accepted = self._accepted.get(actual)
            if accepted is None or not self._current(actual, accepted[2]):
                raise ValueError("Later source has no current accepted intent")
            if not any(item[0] is actual for item in inputs):
                inputs.append((actual, *accepted))
                routes.append(
                    tuple(
                        actual.get_extra(key)
                        for key in ("selected_provider", "selected_model")
                    )
                )
        extended = replace(parent, inputs=tuple(inputs), routes=tuple(routes))
        if parent in self._claimed:
            self._claimed.add(extended)
        self._entered[extended] = set(self._entered.get(parent, ()))
        adopted = replace(current, sources=tuple(combined.values()))
        self._followup_adoptions.setdefault(runner, []).append(
            (
                current,
                adopted,
                tuple(additions),
                frozenset(media_additions.entries),
                frozenset((domain, identity) for _, domain, identity, _ in inputs)
                - frozenset(
                    (domain, identity) for _, domain, identity, _ in parent.inputs
                ),
            )
        )
        event.set_extra("_companion_prepared", adopted)
        runner._host_input_submission = extended
        if media_additions.entries:
            if active_media is None:
                runner.req.native_chat_media = media_additions
            else:
                active_media.entries.update(media_additions.entries)
        runner.run_context.messages.extend(additions)

    def discard_unsubmitted_followups(self, runner):
        """Remove only unsubmitted adoptions before releasing their native waiters.

        Args:
            runner: Actual original consumer whose tickets are being resolved.

        Known submitted sources and existing tool/thinking messages are retained.
        The durable accepted-input claim is settled separately by ``finish``.
        """
        from .evidence import extends_preparation

        submission = getattr(runner, "_host_input_submission", None)
        if (
            not isinstance(submission, HostInputSubmission)
            or submission.owner is not self
        ):
            return
        entered = self._entered.get(submission, ())
        for before, adopted, messages, media_markers, identities in reversed(
            self._followup_adoptions.pop(runner, ())
        ):
            if identities.intersection(entered):
                continue
            media = runner.req.native_chat_media
            if media and media_markers:
                for marker in media_markers:
                    media.entries.pop(marker, None)
                media.fallbacks = {
                    key: value
                    for key, value in media.fallbacks.items()
                    if key[1] not in media_markers
                }
                if not media.entries:
                    runner.req.native_chat_media = None
            runner.run_context.messages[:] = [
                message
                for message in runner.run_context.messages
                if not any(message is addition for addition in messages)
            ]
            current = submission.event.get_extra("_companion_prepared")
            if extends_preparation(current, adopted):
                introduced = set(adopted.sources) - set(before.sources)
                retained = tuple(
                    source for source in current.sources if source not in introduced
                )
                submission.event.set_extra(
                    "_companion_prepared",
                    before
                    if current is adopted
                    else replace(current, sources=retained),
                )

    async def reconstruct(self, identity, platform):
        """Rebuild one accepted original without running handlers or dispatching it.

        Args:
            identity: Exact accepted-input handle stored in the original database.
            platform: Current original adapter with the same connected bot account.

        Returns:
            Original native event carrying typed canonical source provenance.

        Raises:
            ValueError: Input is not accepted, is live, or its source/route changed.
        """
        from aiocqhttp import Event

        from astrbot.core.message.components import (
            ComponentTypes,
            File,
            Node,
            Nodes,
            Reply,
        )
        from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
        from astrbot.core.platform.message_type import MessageType
        from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
            AiocqhttpMessageEvent,
        )
        from astrbot.core.source_manager import SourceObservation

        await self.recover()
        async with self._reconstruction_lock, AsyncExitStack() as rollback:
            if identity in self._reconstructed:
                raise ValueError("Accepted input already has a recovery event")
            if any(
                accepted[1] == identity
                and (
                    getattr(event, "_execution_active", False)
                    or (
                        (
                            execution := event.get_extra(
                                "_companion_input_execution_owner"
                            )
                        )
                        is not None
                        and execution[0] is self
                        and not execution[1].done()
                    )
                    or event.get_extra("_companion_group_queue_key") is not None
                    and not event.get_extra("_companion_group_execution_closed")
                )
                for event, accepted in self._accepted.items()
            ):
                raise ValueError("Original accepted input is still executing")
            async with self.database.get_db() as session:
                rows = (
                    await session.execute(
                        select(CompanionHead, CompanionRevision)
                        .join(
                            CompanionRevision,
                            (CompanionHead.domain == CompanionRevision.domain)
                            & (CompanionHead.kind == CompanionRevision.kind)
                            & (CompanionHead.entry_id == CompanionRevision.entry_id)
                            & (CompanionHead.revision == CompanionRevision.revision),
                        )
                        .where(
                            CompanionHead.kind == "accepted_input",
                            CompanionHead.entry_id == identity,
                        )
                    )
                ).all()
                if len(rows) != 1 or not rows[0][0].allowed:
                    raise ValueError("Accepted input is unavailable")
                payload = json.loads(rows[0][1].payload)
                if payload.get("state") != "accepted":
                    raise ValueError("Submitted or uncertain input cannot be replayed")
                snapshot = None
                if payload.get(
                    "resume_point"
                ) == "prepared_provider_request" and payload.get("request_ref"):
                    saved_request = await session.get(
                        CompanionRevision,
                        (
                            rows[0][0].domain,
                            "native_prepared_request",
                            payload["request_ref"],
                            1,
                        ),
                    )
                    request_head = await session.get(
                        CompanionHead,
                        (
                            rows[0][0].domain,
                            "native_prepared_request",
                            payload["request_ref"],
                        ),
                    )
                    if (
                        saved_request is None
                        or request_head is None
                        or not request_head.allowed
                        or request_head.revision != 1
                        or hashlib.sha256(saved_request.payload.encode()).hexdigest()
                        != payload["request_ref"]
                    ):
                        raise ValueError(
                            "Accepted prepared request snapshot is unavailable"
                        )
                    snapshot = json.loads(saved_request.payload)
                elif payload.get("resume_point") != "original_native_input":
                    raise ValueError(
                        "Accepted prepared request requires its exact derived context"
                    )
                family, instance, account, kind, target = json.loads(payload["scope"])
                if (
                    family != "aiocqhttp"
                    or platform.meta().name != family
                    or platform.meta().id != instance
                ):
                    raise ValueError("Original platform changed")
                source = await session.get(
                    SourceRevision,
                    (
                        payload["scope"],
                        payload["source_id"],
                        payload["source_revision"],
                    ),
                )
                if (
                    source is None
                    or hashlib.sha256(source.content.encode()).hexdigest()
                    != source.revision
                ):
                    raise ValueError("Original source revision is unavailable")
                original = json.loads(source.content)
                native = original.get("native_input", {})
                if native.get("version") != 1 or native.get("post_type") not in {
                    "message",
                    "notice",
                }:
                    raise ValueError(
                        "Original source has no complete native resume structure"
                    )

                def component(data):
                    fields = dict(data)
                    cls = ComponentTypes.get(fields.pop("type").lower())
                    if cls is None:
                        raise ValueError("Original component type is unavailable")
                    if cls is File and "file_" in fields:
                        fields["file"] = fields.pop("file_")
                    if cls is Reply and fields.get("chain") is not None:
                        fields["chain"] = [component(item) for item in fields["chain"]]
                    if cls is Node:
                        fields["content"] = [
                            component(item) for item in fields["content"]
                        ]
                    if cls is Nodes:
                        fields["nodes"] = [component(item) for item in fields["nodes"]]
                    return cls(**fields)

                message = AstrBotMessage()
                message.type = MessageType(kind)
                message.self_id, message.message_id = account, payload["source_id"]
                message.sender = MessageMember(
                    original["sender_id"], original.get("sender_name")
                )
                message.group_id = (
                    target if message.type == MessageType.GROUP_MESSAGE else ""
                )
                message.session_id = target
                message.message_str = original["text"]
                message.message = [component(item) for item in native["components"]]
                message.timestamp = original["occurred_at"]
                message.raw_message = {
                    "post_type": native["post_type"],
                    "self_id": account,
                    "user_id": original["sender_id"],
                    "message_id": message.message_id,
                    "time": message.timestamp,
                    "sender": {
                        "user_id": original["sender_id"],
                        "role": original.get("group_role"),
                    },
                }
                if message.group_id:
                    message.raw_message["group_id"] = message.group_id
                elif (
                    message.type == MessageType.FRIEND_MESSAGE
                    and native["post_type"] == "message"
                    and native.get("friend_message") is True
                    and original.get("source_kind") == "platform_message"
                    and original["sender_id"] == target
                    and original["message_id"] == message.message_id
                ):
                    message.raw_message.update(
                        message_type="private", sub_type="friend"
                    )
                if native["post_type"] == "notice":
                    action = original.get("platform_action", {})
                    if action.get("kind") != "poke":
                        raise ValueError(
                            "Original notice is not a supported native action"
                        )
                    message.raw_message.update(
                        notice_type="notify",
                        sub_type="poke",
                        target_id=action["target_id"],
                    )
                message.raw_message = Event(
                    {**message.raw_message, "self_id": int(account)}
                )
                event = AiocqhttpMessageEvent.for_platform(platform, message)
                configuration = self.context.get_config(umo=event.unified_msg_origin)
                if (
                    configuration.get("platform_settings", {}).get(
                        "unique_session", False
                    )
                    and message.group_id
                ):
                    event.session_id = f"{message.sender.user_id}_{message.group_id}"
                if str(event.unified_msg_origin) != payload["origin"]:
                    raise ValueError("Accepted input session routing changed")
                for key, value in payload["route"].items():
                    if value is not None:
                        event.set_extra(f"selected_{key}", value)
                available = await self.sources.read_in_session(
                    session,
                    event,
                    payload["source_id"],
                    revision=payload["source_revision"],
                )
                if available.get("state") != "available":
                    raise ValueError("Original source was withdrawn")
                grant = NativeInputRecovery(
                    self,
                    weakref.ref(event),
                    platform,
                    identity,
                    payload["origin"],
                    original["sender_id"],
                    tuple(
                        event.get_extra(key)
                        for key in ("selected_provider", "selected_model")
                    ),
                    SourceObservation(
                        payload["scope"],
                        payload["source_id"],
                        "record",
                        source.revision,
                        source.content,
                    ),
                    payload.get(
                        "admission_kind",
                        "poke" if native["post_type"] == "notice" else "group",
                    ),
                    snapshot["persona"] if snapshot is not None else None,
                )
                if snapshot is not None:
                    event.set_extra("_trace_persona_id", snapshot["persona"])
                self._reconstructed[identity] = event
                rollback.callback(self._reconstructed.pop, identity, None)
                if not grant.current(event, self.sources):
                    raise ValueError("Original recovery owners or account changed")
                event.set_extra("_host_input_recovery", grant)
                rollback.callback(event.set_extra, "_host_input_recovery", None)
                if snapshot is not None:
                    request = await self.requests.restore(event, snapshot)
                    if not grant.current(event, self.sources):
                        raise ValueError("Prepared recovery owner changed")
                    event.set_extra("provider_request", request)
            # Session exit can suspend before the caller takes ownership.
            rollback.pop_all()
            return event

    async def recover(self):
        """Normalize old submissions once, without dispatching or retrying inputs.

        Raises:
            ValueError: Original source or hook ownership changed during recovery.
            Exception: Original runtime storage is unavailable.
        """
        async with self._recovery_lock:
            if self._recovered:
                return
            if (
                not self.hooks.active
                or getattr(self.context, "companion_hooks", None) is not self.hooks
                or self.context.sources is not self.sources
            ):
                raise ValueError("Native input recovery owner is unavailable")
            if self._authority is None:
                self._authority = self.context.companion
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                rows = (
                    await session.execute(
                        select(CompanionHead, CompanionRevision)
                        .join(
                            CompanionRevision,
                            (CompanionHead.domain == CompanionRevision.domain)
                            & (CompanionHead.kind == CompanionRevision.kind)
                            & (CompanionHead.entry_id == CompanionRevision.entry_id)
                            & (CompanionHead.revision == CompanionRevision.revision),
                        )
                        .where(
                            CompanionHead.kind == "accepted_input",
                            CompanionHead.domain.startswith(
                                '["native_input",', autoescape=True
                            ),
                            func.json_extract(CompanionRevision.payload, "$.state")
                            == "started",
                        )
                    )
                ).all()
                for head, row in rows:
                    payload = json.loads(row.payload)
                    payload.update(
                        state="unknown",
                        transport_state="unknown_after_owner_reconstruction",
                    )
                    await self._append(session, head, payload, row.source_refs)
                if (
                    not self.hooks.active
                    or self.context.companion_hooks is not self.hooks
                    or self.context.sources is not self.sources
                    or self.context.companion is not self._authority
                ):
                    raise ValueError("Native input recovery owner changed")
                await session.commit()
            self._recovered = True

    @staticmethod
    async def _load_accepted_input(session, domain, identity):
        """Read the head and exact current revision in the caller's transaction."""
        result = await session.execute(
            select(CompanionHead, CompanionRevision)
            .outerjoin(
                CompanionRevision,
                (CompanionRevision.domain == CompanionHead.domain)
                & (CompanionRevision.kind == CompanionHead.kind)
                & (CompanionRevision.entry_id == CompanionHead.entry_id)
                & (CompanionRevision.revision == CompanionHead.revision),
            )
            .where(
                CompanionHead.domain == domain,
                CompanionHead.kind == "accepted_input",
                CompanionHead.entry_id == identity,
            )
        )
        row = result.one_or_none()
        return (row[0], row[1]) if row is not None else (None, None)

    async def _append(self, session, head, payload, references):
        """Append the next runtime state in the caller's original transaction.

        Args:
            session: Original local acceptance, submission or settlement transaction.
            head: Exact locked runtime head, possibly its initial revision zero.
            payload: Source intent, technical state or exact private request data.
            references: Original immutable source references, already JSON encoded.
        """
        head.revision += 1
        session.add(head)
        session.add(
            CompanionRevision(
                domain=head.domain,
                kind=head.kind,
                entry_id=head.entry_id,
                revision=head.revision,
                payload=json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ),
                source_refs=references,
                created_at=time.time(),
            )
        )

    def _current(self, event, admission):
        """Check the same actual source admission around original database awaits."""
        return (
            self.hooks.active
            and getattr(self.context, "companion_hooks", None) is self.hooks
            and self.context.sources is self.sources
            and (self._authority is None or self.context.companion is self._authority)
            and input_admission(event) == admission
            and admission.owner is self.hooks
            and (
                event.get_extra("_host_input_recovery") is None
                or isinstance(
                    event.get_extra("_host_input_recovery"), NativeInputRecovery
                )
                and event.get_extra("_host_input_recovery").owner is self
                and event.get_extra("_host_input_recovery").current(event, self.sources)
            )
        )

    async def accept(self, event):
        """Persist one exact unstarted observation before the native session lock.

        Args:
            event: Actually admitted direct/group message or action after
                original handler selection and required file preparation.

        Returns:
            Stable runtime handle for an accepted source, or None when the live
            owner, source or explicit route no longer matches. The record is not
            a model-submission receipt and contains no copied source body.

        Raises:
            Exception: Original storage is unavailable; no model may start through
                this acceptance path until its source intent has been committed.
        """
        admission = input_admission(event)
        if admission is None or not self._current(event, admission):
            return None
        await self.recover()
        if not self._current(event, admission):
            return None
        if self._authority is None:
            self._authority = self.context.companion
        route = {
            "provider": event.get_extra("selected_provider"),
            "model": event.get_extra("selected_model"),
        }
        if any(
            value is not None and not isinstance(value, str) for value in route.values()
        ):
            return None
        domain = json.dumps(["native_input", admission.scope], separators=(",", ":"))
        identity = hashlib.sha256(
            json.dumps(
                [
                    admission.scope,
                    admission.source_id,
                    admission.revision,
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        payload = {
            "state": "accepted",
            "scope": admission.scope,
            "origin": admission.origin,
            "source_id": admission.source_id,
            "source_revision": admission.revision,
            "route": route,
            "admission_kind": "direct"
            if isinstance(admission, DirectAdmission)
            else "poke"
            if isinstance(admission, PokeAdmission)
            else "group",
            "model_submitted": False,
            "resume_point": "original_native_input"
            if event.get_extra("provider_request") is None
            else "prepared_provider_request",
        }
        request_snapshot = None
        if event.get_extra("provider_request") is not None:
            request_snapshot = await self.requests.freeze(
                event, event.get_extra("provider_request")
            )
            encoded_request = json.dumps(
                request_snapshot,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            payload["request_ref"] = hashlib.sha256(
                encoded_request.encode()
            ).hexdigest()
        references = [
            {
                "scope": admission.scope,
                "message_id": admission.source_id,
                "revision": admission.revision,
            }
        ]
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            if isinstance(admission, DirectAdmission):
                try:
                    direct = await self.hooks.admit_direct(event, session=session)
                except NativeInputRecalled:
                    return None
                if direct is None:
                    return None
            else:
                source = await self.context.sources.read_in_session(
                    session, event, admission.source_id, revision=admission.revision
                )
                if source.get("state") != "available":
                    return None
            if not self._current(event, admission):
                return None
            head, previous = await self._load_accepted_input(session, domain, identity)
            if head is not None:
                saved = json.loads(previous.payload) if previous else {}
                if (
                    not head.allowed
                    or previous is None
                    or saved.get("state") != "accepted"
                    or any(
                        saved.get(name) != payload.get(name)
                        for name in (
                            "scope",
                            "origin",
                            "source_id",
                            "source_revision",
                            "route",
                            "resume_point",
                            "request_ref",
                        )
                    )
                    or not self._current(event, admission)
                ):
                    return None
                self._accepted[event] = (domain, identity, admission)
                return identity
            if not self._current(event, admission):
                return None
            if request_snapshot is not None:
                request_key = domain, "native_prepared_request", payload["request_ref"]
                previous_request = await session.get(
                    CompanionRevision, (*request_key, 1)
                )
                if previous_request is None:
                    await self._append(
                        session,
                        CompanionHead(
                            domain=domain,
                            kind=request_key[1],
                            entry_id=request_key[2],
                            revision=0,
                        ),
                        request_snapshot,
                        json.dumps(references, sort_keys=True, separators=(",", ":")),
                    )
                elif previous_request.payload != encoded_request:
                    raise ValueError("Prepared request snapshot identity changed")
            await self._append(
                session,
                CompanionHead(
                    domain=domain, kind="accepted_input", entry_id=identity, revision=0
                ),
                payload,
                json.dumps(references, sort_keys=True, separators=(",", ":")),
            )
            await session.commit()
        if not self._current(event, admission):
            return None
        self._accepted[event] = (domain, identity, admission)
        return identity

    async def settle_expired_recovery(self, event, *, accepted_at):
        """Retire an expired passive input before it enters the live queue.

        Args:
            event: Exact reconstructed native input, without a live admission.
            accepted_at: Candidate revision time observed by the dispatcher.

        Returns:
            True only when the same unsubmitted input is still current and
            has been marked observed without entering the model.
        """
        from .input_dispatch import replay_expired

        grant = event.get_extra("_host_input_recovery")
        if (
            not isinstance(grant, NativeInputRecovery)
            or grant.owner is not self
            or not grant.current(event, self.sources)
            or not replay_expired(grant.admission_kind, accepted_at)
        ):
            return False
        obs = grant.observation
        domain = json.dumps(["native_input", obs.scope], separators=(",", ":"))
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            head, row = await self._load_accepted_input(session, domain, grant.identity)
            if (
                head is None
                or not head.allowed
                or row is None
                or row.created_at != accepted_at
            ):
                return False
            payload = json.loads(row.payload)
            if (
                payload.get("state") != "accepted"
                or payload.get("model_submitted") is not False
                or payload.get("admission_kind") != grant.admission_kind
                or payload.get("scope") != obs.scope
                or payload.get("source_id") != obs.source_id
                or payload.get("source_revision") != obs.revision
                or payload.get("origin") != grant.origin
            ):
                return False
            source = await self.sources.read_in_session(
                session, event, obs.source_id, revision=obs.revision
            )
            if (
                source.get("state") != "available"
                or event.get_extra("_host_input_recovery") is not grant
                or not grant.current(event, self.sources)
            ):
                return False
            payload.update(
                state="observed",
                transport_state="not_submitted",
                reason="replay_expired",
            )
            await self._append(session, head, payload, row.source_refs)
            await session.commit()
        return True

    async def settle_incompatible_recovery(self, identity):
        """Retire an accepted input whose prepared request schema is obsolete.

        Args:
            identity: Durable accepted input identity whose snapshot cannot load.

        Returns:
            True when the unsubmitted prepared recovery entry was marked observed.
        """
        if (
            not self.hooks.active
            or getattr(self.context, "companion_hooks", None) is not self.hooks
            or self.context.sources is not self.sources
        ):
            return False
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            rows = (
                await session.execute(
                    select(CompanionHead, CompanionRevision)
                    .join(
                        CompanionRevision,
                        (CompanionHead.domain == CompanionRevision.domain)
                        & (CompanionHead.kind == CompanionRevision.kind)
                        & (CompanionHead.entry_id == CompanionRevision.entry_id)
                        & (CompanionHead.revision == CompanionRevision.revision),
                    )
                    .where(
                        CompanionHead.kind == "accepted_input",
                        CompanionHead.entry_id == identity,
                    )
                )
            ).all()
            if len(rows) != 1:
                return False
            head, row = rows[0]
            if not head.allowed or row is None:
                return False
            payload = json.loads(row.payload)
            if (
                payload.get("state") != "accepted"
                or payload.get("model_submitted") is not False
                or payload.get("resume_point") != "prepared_provider_request"
            ):
                return False
            if (
                not self.hooks.active
                or getattr(self.context, "companion_hooks", None) is not self.hooks
                or self.context.sources is not self.sources
            ):
                return False
            payload.update(
                state="observed",
                transport_state="not_submitted",
                reason="prepared_request_schema_changed",
            )
            await self._append(session, head, payload, row.source_refs)
            await session.commit()
        return True

    async def settle_passive_group(self, event):
        """Record a batch that was observed without submitting a main-model turn."""
        batch = [
            event,
            *(
                item
                for item, _ in (
                    event.get_extra("_companion_group_pending_inputs") or ()
                )
            ),
        ]
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            records, grants = [], []
            for item in batch:
                accepted = self._accepted.get(item)
                if (
                    accepted is None
                    or not isinstance(accepted[2], (GroupAdmission, PokeAdmission))
                    or not self._current(item, accepted[2])
                ):
                    return False
                domain, identity, admission = accepted
                grants.append(admission)
                head, row = await self._load_accepted_input(session, domain, identity)
                if head is None or not head.allowed:
                    return False
                payload = json.loads(row.payload) if row else {}
                if payload.get("state") != "accepted":
                    return False
                records.append((head, row, payload))
            current_sources = await self.sources.read_many_in_session(
                session,
                event,
                [(grant.source_id, grant.revision) for grant in grants],
            )
            if any(
                value.get("state") != "available" for value in current_sources.values()
            ) or not all(
                self._current(item, grant)
                for item, grant in zip(batch, grants, strict=True)
            ):
                return False
            for head, row, payload in records:
                payload.update(state="observed", transport_state="not_submitted")
                await self._append(session, head, payload, row.source_refs)
            await session.commit()
        return True

    async def settle_aborted_group(self, event, *, reason: str) -> bool:
        """Record a group decision aborted by transport or provider failure."""
        batch = [
            event,
            *(
                item
                for item, _ in (
                    event.get_extra("_companion_group_pending_inputs") or ()
                )
            ),
        ]
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            records = []
            for item in batch:
                accepted = self._accepted.get(item)
                if accepted is None or not isinstance(
                    accepted[2], (GroupAdmission, PokeAdmission)
                ):
                    continue
                domain, identity, _admission = accepted
                head, row = await self._load_accepted_input(session, domain, identity)
                if head is None or not head.allowed:
                    continue
                payload = json.loads(row.payload) if row else {}
                if payload.get("state") != "accepted":
                    continue
                records.append((head, row, payload))
            if not records:
                return False
            for head, row, payload in records:
                payload.update(
                    state="aborted",
                    transport_state="not_submitted",
                    model_submitted=False,
                    reason=str(reason or "error"),
                )
                await self._append(session, head, payload, row.source_refs)
            await session.commit()
        return True

    async def settle_cancelled_input(self, event, *, reason: str = "cancelled") -> bool:
        """Settle an accepted input cancelled before main model submission."""
        batch = [
            event,
            *(
                item
                for item, _ in (
                    event.get_extra("_companion_group_pending_inputs") or ()
                )
            ),
        ]
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            records = []
            for item in batch:
                accepted = self._accepted.get(item)
                if accepted is None:
                    continue
                domain, identity, _admission = accepted
                head, row = await self._load_accepted_input(session, domain, identity)
                if head is None or not head.allowed:
                    continue
                payload = json.loads(row.payload) if row else {}
                if payload.get("state") != "accepted":
                    continue
                records.append((head, row, payload))
            if not records:
                return False
            for head, row, payload in records:
                payload.update(
                    state="cancelled",
                    transport_state="not_submitted",
                    model_submitted=False,
                    reason=str(reason or "cancelled"),
                )
                await self._append(session, head, payload, row.source_refs)
            await session.commit()
        return True

    def bind(self, event, runner):
        """Bind the actual reset main runner after source and media preparation.

        Args:
            event: Original turn owner holding the native session lock.
            runner: Actual reset main runner, not a nested caption or summary runner.

        Returns:
            Typed ownership of only the accepted sources included in this request.

        Raises:
            ValueError: The main input or a current journal owner is unavailable.
        """
        prepared = event.get_extra("_companion_prepared")
        if prepared is None:
            raise ValueError("Main input has no companion preparation")
        included = {(source.message_id, source.revision) for source in prepared.sources}
        pending_key = "_companion_group_pending_inputs"
        pending = event.get_extra(pending_key) or ()
        inputs = []
        for actual in [event, *(item for item, _ in pending)]:
            accepted = self._accepted.get(actual)
            if accepted is None or not self._current(actual, accepted[2]):
                raise ValueError("Main request has no current accepted source intent")
            if (accepted[2].source_id, accepted[2].revision) in included:
                inputs.append((actual, *accepted))
            elif actual is event:
                raise ValueError("Main input was not prepared for this native request")
        if len(inputs) != len(pending) + 1:
            # Only inputs in the finalized request can be consumed by this turn.
            included_events = {actual for actual, *_ in inputs}
            event.set_extra(
                pending_key,
                tuple(item for item in pending if item[0] in included_events),
            )
            for sibling, _ in pending:
                if sibling not in included_events:
                    sibling.set_extra("_companion_group_merged_into", None)
                    self.hooks.group_coordinator.add(sibling)
        # The runner owns its submission. Keep only a reverse identity check.
        try:
            runner_ref = weakref.ref(runner)
        except TypeError:
            runner_ref = runner
        return HostInputSubmission(
            self,
            runner_ref,
            event,
            tuple(inputs),
            tuple(
                tuple(
                    actual.get_extra(key)
                    for key in ("selected_provider", "selected_model")
                )
                for actual, *_ in inputs
            ),
        )

    async def submit(self, submission, runner):
        """Atomically claim all actual sources before the first possible transport.

        Args:
            submission: Program-issued actual main-runner binding.
            runner: Exact caller; child model work cannot borrow its binding.

        Raises:
            ValueError: A source, owner, original provider or existing claim changed.
        """
        if (
            submission.owner is not self
            or submission.runner is not runner
            or runner.run_context.context.event is not submission.event
        ):
            raise ValueError("Native input submission owner changed")
        provider = runner.provider
        identity = provider.provider_config.get("id")
        if not identity or self.context.get_provider_by_id(identity) is not provider:
            raise ValueError("Native input provider changed before submission")
        for ticket in getattr(runner, "_native_follow_ups", ()):
            if ticket.consumed or not ticket.native_collected:
                continue
            continuation = ticket.native_source
            if (
                not continuation.current(runner)
                or await self.context.conversation_manager.get_curr_conversation_id(
                    continuation.event.unified_msg_origin
                )
                != continuation.conversation_id
            ):
                raise ValueError("Later native conversation changed before submission")
        # A continuation can reuse its committed claim. A newly admitted input
        # still needs the writer even if it inherited the runner's claim token.
        entered = self._entered.get(submission, ())
        rechecking = submission.claimed and all(
            (domain, identity) in entered
            for _actual, domain, identity, _admission in submission.inputs
        )
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN" if rechecking else "BEGIN IMMEDIATE"))
            for actual, domain, identity, admission in submission.inputs:
                direct = isinstance(admission, DirectAdmission)
                if (
                    direct
                    and await self.hooks.admit_direct(actual, session=session) is None
                ):
                    raise ValueError("Direct native consumer changed before submission")
                if not self._current(actual, admission):
                    raise ValueError("Accepted input owner changed before submission")
                # Direct admission already verified the exact source in this transaction.
                if not direct:
                    source = await self.context.sources.read_in_session(
                        session,
                        actual,
                        admission.source_id,
                        revision=admission.revision,
                    )
                    if source.get("state") == "revoked":
                        raise NativeInputRecalled
                    if source.get("state") != "available":
                        raise ValueError(
                            "Accepted source changed before model submission"
                        )
                head, row = await self._load_accepted_input(session, domain, identity)
                payload = json.loads(row.payload) if row else {}
                if (
                    row is None
                    or not head.allowed
                    or not self._current(actual, admission)
                ):
                    raise ValueError("Accepted source changed before model submission")
                if payload.get("route") != {
                    "provider": actual.get_extra("selected_provider"),
                    "model": actual.get_extra("selected_model"),
                }:
                    raise ValueError(
                        "Explicit native route changed after input acceptance"
                    )
                if (
                    payload.get("state") == "started"
                    and payload.get("claim_token") == submission.token
                ):
                    continue
                if rechecking or payload.get("state") != "accepted":
                    raise ValueError("Accepted source already has a model owner")
                payload.pop("model_submitted", None)
                payload.update(
                    state="started",
                    submission_claimed=True,
                    transport_state="unknown_until_response",
                    claim_token=submission.token,
                    first_provider_id=provider.provider_config["id"],
                    first_model=runner.req.model or provider.get_model(),
                )
                await self._append(session, head, payload, row.source_refs)
            if (
                any(
                    not self._current(actual, admission)
                    for actual, _domain, _identity, admission in submission.inputs
                )
                or self.context.get_provider_by_id(provider.provider_config["id"])
                is not provider
            ):
                raise ValueError(
                    "Native input permission changed during submission claim"
                )
            if not rechecking:
                await session.commit()

        self._claimed.add(submission)

    async def finish(self, submission, runner):
        """Persist known completion or uncertainty under the original claim token.

        Args:
            submission: Typed binding whose actual main SDK may have been called.
            runner: Exact original main runner, including during lifecycle cleanup.
        """
        if submission.owner is not self or submission.runner is not runner:
            raise ValueError("Cannot settle another native input submission")
        response = runner.get_final_llm_resp()
        send_receipt = submission.event.get_extra("_host_response_send_receipt")
        silent_turn = submission.event.get_extra("llm_silent_turn") is True
        delivery_unacked = (
            not silent_turn
            and isinstance(send_receipt, ResponseSendReceipt)
            and send_receipt.accepted_sends == 0
            and (send_receipt.failed_sends > 0 or send_receipt.unconfirmed_sends > 0)
        )
        if runner.done() and response is not None and response.role == "assistant":
            outcome = "unacknowledged" if delivery_unacked else "completed"
        elif submission.event.get_extra("llm_reply_failure_reason") == "content_blocked":
            outcome = "rejected"
        else:
            outcome = "unknown"
        transport_state = (
            "response_complete"
            if outcome == "completed"
            else "send_failed"
            if outcome == "unacknowledged"
            and isinstance(send_receipt, ResponseSendReceipt)
            and send_receipt.failed_sends > 0
            else "unacknowledged"
            if outcome == "unacknowledged"
            else "explicit_rejection"
            if outcome == "rejected"
            else "unknown"
        )
        entered_inputs = self._entered.get(submission, ())
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            for _event, domain, identity, _admission in submission.inputs:
                entered = (domain, identity) in entered_inputs
                head, row = await self._load_accepted_input(session, domain, identity)
                payload = json.loads(row.payload) if row else {}
                if (
                    payload.get("state") not in {"started", "unknown"}
                    or payload.get("claim_token") != submission.token
                ):
                    continue
                if not entered:
                    for key in ("claim_token", "first_provider_id", "first_model"):
                        payload.pop(key, None)
                    payload.update(
                        state="accepted",
                        model_submitted=False,
                        submission_claimed=False,
                        transport_state="not_submitted",
                    )
                else:
                    payload.update(
                        state=outcome,
                        transport_state=transport_state,
                    )
                await self._append(session, head, payload, row.source_refs)
            await session.commit()
        if not entered_inputs:
            self._claimed.discard(submission)
        resolve = getattr(runner, "_resolve_unconsumed_follow_ups", None)
        if callable(resolve):
            resolve()
