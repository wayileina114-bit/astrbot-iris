"""Native source-bound speech interpretation through the original STT providers."""

import asyncio
import copy
import hashlib
import inspect
import json
import math
import re
import uuid

from sqlalchemy import case, text, update

from astrbot import logger
from astrbot.core.agent.message import SourceReference, TextPart
from astrbot.core.companion.settings import configured_flag
from astrbot.core.db.po import SourceAudioJob
from astrbot.core.message.components import Reply
from astrbot.core.provider.sources.qwen_audio_stt_api import (
    ASRSubmissionRejected,
    ASRTaskExpired,
    QwenAudioSTTProvider,
)
from astrbot.core.source_native_media import supports_native_media
from astrbot.core.utils.shared_reads import SharedReads

AUDIO_TOOL_DEFINITIONS = (
    {
        "name": "read_source_audio",
        "handler": "read_audio",
        "description": "Read a complete source-bound speech transcript from an actual same-window record/video attachment and exact revision. A known pending task is queried without submitting it again. Audio speaker/channel labels are not QQ identities. Missing, pending or unknown is not a transcript; do not invent unheard dialogue.",
        "parameters": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "minLength": 1},
                "expected_revision": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "position": {"type": "integer", "minimum": 0},
                "kind": {"type": "string", "enum": ["record", "video"]},
            },
            "required": ["message_id", "expected_revision", "position", "kind"],
            "additionalProperties": False,
        },
    },
)


class _SpeechUnavailable(Exception):
    """An expected unavailable result, never a cacheable completed transcript."""


class SourceAudio:
    """Own charged ASR intents, known-task queries and frozen source transcripts."""

    def __init__(self, context, images):
        self.context, self.images = context, images
        self.sources, self.database = context.sources, context.sources.database
        if images.sources is not self.sources or images._closed:
            raise ValueError(
                "Audio interpretation requires the original resource owner"
            )
        self.reads = SharedReads()
        self._closed = self._recovered = False
        self._recovery_lock = asyncio.Lock()

    def _owner_active(self):
        return (
            not self._closed and getattr(self.context, "companion_audio", None) is self
        )

    def _stt_enabled(self, event):
        return configured_flag(
            self.context.get_config(event.unified_msg_origin),
            "provider_stt_settings",
            "enable",
            False,
        )

    @staticmethod
    def _provider_accepts_audio(provider) -> bool:
        if provider is None:
            return False
        cfg = getattr(provider, "provider_config", None) or {}
        modalities = {
            str(item).casefold()
            for item in (cfg.get("modalities") or ())
            if isinstance(item, str)
        }
        return "audio" in modalities

    def defer_records(self, event, *, provider=None):
        """Keep original components for post-persona speech preparation.

        Args:
            event: Actual original incoming account/window event.
            provider: Optional resolved chat provider for this event.

        Returns:
            Whether this current resource owner handles records via ASR or native media.
        """
        if not self._owner_active():
            return False
        if self._stt_enabled(event):
            return True
        if provider is None:
            get_provider = getattr(self.context, "get_using_provider", None)
            if callable(get_provider):
                try:
                    provider = get_provider(umo=event.unified_msg_origin)
                except ValueError:
                    provider = None
        if provider is None:
            return False
        return supports_native_media(
            provider, kind="record"
        ) or not self._provider_accepts_audio(provider)

    async def should_defer_records(self, event, *, provider=None):
        """Async check for record ownership without deprecated sync preference reads."""
        if not self._owner_active():
            return False
        if self._stt_enabled(event):
            return True
        if provider is None:
            get_async = getattr(self.context, "get_using_provider_async", None)
            if callable(get_async):
                try:
                    provider = await get_async(umo=event.unified_msg_origin)
                except ValueError:
                    provider = None
            else:
                return self.defer_records(event)
        if provider is None:
            return False
        return supports_native_media(
            provider, kind="record"
        ) or not self._provider_accepts_audio(provider)

    async def collect(
        self,
        event,
        request,
        component,
        *,
        provider=None,
        quoted_binding: tuple[str, int, str] | None = None,
    ):
        """Bind actual voice provenance under the selected persona, without ASR calls.

        Args:
            event: Original platform event with its admitted source barrier.
            request: Original native request receiving an owned deferred marker.
            component: Actual record component object, not a model path/reference.
            provider: Optional resolved chat provider for this event.
            quoted_binding: Exact original source ID, position and revision for an ID-only quote.

        Returns:
            Whether this native owner accepted the actual record for preparation.

        Raises:
            ValueError: Its actual original source is unavailable or ambiguous.
        """
        if quoted_binding is not None:
            if not self._owner_active():
                return False
            source_id, position, expected_revision = quoted_binding
            if not any(
                isinstance(reply, Reply)
                and not reply.chain
                and str(reply.id) == source_id
                for reply in event.get_messages()
            ):
                raise ValueError("Voice attachment has no matching ID-only quote")
        else:
            if not await self.should_defer_records(event, provider=provider):
                return False
            candidates = [
                (str(event.message_obj.message_id), index)
                for index, item in enumerate(event.get_messages())
                if item is component
            ]
            candidates.extend(
                (str(reply.id), index)
                for reply in event.get_messages()
                if isinstance(reply, Reply)
                for index, item in enumerate(reply.chain or ())
                if item is component
            )
            if len(candidates) != 1:
                raise ValueError("Voice attachment has no unique actual source")
            source_id, position = candidates[0]
            expected_revision = None
        pending = event.get_extra("_source_record_task")
        if pending is not None:
            await asyncio.shield(pending)
        source = await self.sources.read(event, source_id, revision=expected_revision)
        if source.get("state") != "available" or (
            quoted_binding is not None
            and not any(
                item["kind"].casefold() == "record" and item.get("position") == position
                for item in source.get("assets", ())
            )
        ):
            raise ValueError("Original voice source is unavailable")
        marker = TextPart(text="[Voice source: awaiting source-bound transcription]")
        request.extra_user_content_parts.append(marker)
        request.context_source_ids = tuple(
            dict.fromkeys(
                (*request.context_source_ids, (source_id, source["revision"]))
            )
        )
        bindings = event.get_extra("_source_record_bindings") or ()
        event.set_extra(
            "_source_record_bindings",
            (*bindings, (source_id, source["revision"], position, marker)),
        )
        return True

    async def prepare_records(self, event, request, *, skip_markers=()):
        """Inject full attributed voice transcripts once under the selected persona.

        Args:
            event: Actual original event after host persona selection.
            request: Actual original request containing collector-owned markers.

        Raises:
            ValueError: Current source/persona authority changed during preparation.
        """
        bindings = [
            row
            for row in event.get_extra("_source_record_bindings") or ()
            if id(row[3]) not in skip_markers
            and any(part is row[3] for part in request.extra_user_content_parts)
        ]
        if not bindings:
            return
        domain = self.context.companion.domain(event)
        observations = await asyncio.gather(
            *(
                self.describe(
                    event, "platform", source_id, revision, position, kind="record"
                )
                for source_id, revision, position, _marker in bindings
            )
        )
        for (source_id, revision, position, marker), observation in zip(
            bindings, observations
        ):
            if (
                not await self._authorized(
                    event, "platform", source_id, revision, position, "record"
                )
                or self.context.companion.domain(event) != domain
            ):
                raise ValueError("Voice source changed during transcript preparation")
            reference = SourceReference(
                scope=self.sources._scope(event),
                persona_id=event.get_extra("_trace_persona_id"),
                namespace="platform",
                source_id=source_id,
                revision=revision,
            )
            if observation.get("outcome") == "disabled":
                label = "[Voice audio was not transcribed because speech-to-text is disabled] "
            elif observation.get("state") == "available":
                label = "[Voice model transcription] "
            else:
                label = "[Voice transcription unavailable] "
            replacement = TextPart(
                text=label
                + json.dumps(observation, ensure_ascii=False, separators=(",", ":")),
                source_refs=(reference,),
            )
            request.extra_user_content_parts = [
                replacement if part is marker else part
                for part in request.extra_user_content_parts
            ]

    async def recover(self):
        """Recover acknowledged queries only; unknown submissions are never replayed."""
        async with self._recovery_lock:
            if self._recovered:
                return
            if (
                self._closed
                or getattr(self.context, "companion_audio", None) is not self
            ):
                raise ValueError("Original audio owner is not active")
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                await session.execute(
                    update(SourceAudioJob)
                    .where(SourceAudioJob.state.in_(("preparing", "requested")))
                    .values(
                        state=case(
                            (SourceAudioJob.task_id.is_not(None), "pending"),
                            (SourceAudioJob.state == "preparing", "not_submitted"),
                            (SourceAudioJob.audio_metadata.is_(None), "not_submitted"),
                            else_="unknown",
                        )
                    )
                )
                await session.commit()
            self._recovered = True

    async def _authorized(self, event, namespace, source_id, revision, position, kind):
        """Recheck every source consumer without caching private authority.

        Args:
            event: Original selected persona/account/window.
            namespace: Actual source family.
            source_id: Actual message/post ID.
            revision: Exact immutable source revision.
            position: Original attachment position.
            kind: Actual record or video source.

        Returns:
            Whether original lifecycle and exact source access are still current.
        """
        if (
            self._closed
            or getattr(self.context, "companion_audio", None) is not self
            or getattr(self.context, "companion_images", None) is not self.images
            or self.images._closed
        ):
            return False
        try:
            await self.images._reference(
                event, namespace, source_id, revision, position, kind=kind
            )
        except ValueError:
            return False
        return (
            not self._closed and getattr(self.context, "companion_audio", None) is self
        )

    async def describe(self, event, namespace, source_id, revision, position, *, kind):
        """Return a full attributed transcript or the actual unresolved outcome.

        Args:
            event: Original account/window event after current persona selection.
            namespace: Program-owned original source family.
            source_id: Actual record/video message or post ID.
            revision: Exact admitted immutable source revision.
            position: Actual original record/video component position.
            kind: Record or video; no type inferred from paths or model text.

        Returns:
            Complete model_transcription with available sentence times, or an
            explicit unavailable/pending/unknown outcome without partial text.
        """
        if kind not in {"record", "video"}:
            raise ValueError("Speech requires an actual record/video source")
        if not self._stt_enabled(event):
            outcome = {"state": "unavailable", "outcome": "disabled"}
            if kind == "video":
                outcome["detail"] = (
                    "The video audio track was not listened to because speech-to-text is disabled."
                )
            return outcome
        await self.recover()
        domain = self.context.companion.domain(event)
        identity = hashlib.sha256(
            json.dumps(
                [domain, namespace, source_id, revision, position, kind, "audio-v1"]
            ).encode()
        ).hexdigest()
        if not await self._authorized(
            event, namespace, source_id, revision, position, kind
        ):
            return {"state": "unavailable", "outcome": "source_unavailable"}
        async with self.database.get_db() as session:
            previous = await session.get(SourceAudioJob, (domain, identity))
        unresolved = None
        recoverable_unknown = (
            previous is not None
            and previous.state == "unknown"
            and previous.task_id is None
            and previous.audio_metadata is None
        )
        if (
            previous is None
            or previous.state in {"pending", "preparing", "requested", "not_submitted"}
            or recoverable_unknown
        ):
            try:
                async with self.reads.scope(domain):
                    await self.reads.read(
                        domain,
                        identity,
                        lambda: self._generate(
                            event,
                            namespace,
                            source_id,
                            revision,
                            position,
                            kind,
                            domain,
                            identity,
                            previous,
                        ),
                    )
            except _SpeechUnavailable as error:
                unresolved = str(error)
            async with self.database.get_db() as session:
                previous = await session.get(SourceAudioJob, (domain, identity))
        if (
            not await self._authorized(
                event, namespace, source_id, revision, position, kind
            )
            or self.context.companion.domain(event) != domain
        ):
            return {"state": "unavailable", "outcome": "source_unavailable"}
        if unresolved is not None:
            return {"state": "unavailable", "outcome": unresolved}
        if previous is None:
            return {"state": "unavailable", "outcome": "not_submitted"}
        if previous.state != "complete" or not previous.result:
            return {"state": "unavailable", "outcome": previous.state}
        return {
            "state": "available",
            "interpretation": "model_transcription",
            "namespace": namespace,
            "source_id": source_id,
            "source_revision": revision,
            "position": position,
            "provider_id": previous.provider_id,
            "provider_model": previous.provider_model,
            "speaker_identity": "audio_labels_not_platform_people",
            **json.loads(previous.result),
            "usage": json.loads(previous.usage) if previous.usage is not None else None,
        }

    async def result(self, event, namespace, source_id, revision, position, *, kind):
        """Return trusted source evidence to the original native tool executor.

        Args:
            event: Actual prepared account/window/persona event.
            namespace: Actual registered source family.
            source_id: Original record/video source ID.
            revision: Exact original source revision.
            position: Actual attachment component position.
            kind: Actual record or video kind.

        Returns:
            Complete or explicit unresolved content, with native source provenance
            only while the actual source remains authorized.
        """
        from mcp.types import TextContent

        from astrbot.core.agent.tool_result import HostToolResult

        observation = await self.describe(
            event, namespace, source_id, revision, position, kind=kind
        )
        references = {}
        if await self._authorized(
            event, namespace, source_id, revision, position, kind
        ):
            references[0] = (
                SourceReference(
                    scope=self.sources._scope(event),
                    persona_id=event.get_extra("_trace_persona_id"),
                    namespace=namespace,
                    source_id=source_id,
                    revision=revision,
                ),
            )
        return HostToolResult(
            content=[
                TextContent(
                    type="text",
                    text=json.dumps(
                        observation, ensure_ascii=False, separators=(",", ":")
                    ),
                )
            ],
            content_sources=references,
        )

    async def for_video(
        self, event, namespace, source_id, revision, position, selection
    ):
        """Project complete sentences overlapping an actual video window.

        Args:
            event: Actual source consumer with a selected original persona.
            namespace: Actual source family.
            source_id: Original video source identity.
            revision: Exact source revision.
            position: Actual video attachment position.
            selection: Original video interval/overview, independent of ASR creation.

        Returns:
            Source-attributed transcript; a complete-source ASR task is reused for
            all windows. Untimed sentences remain available without claiming
            alignment to the requested interval.
        """
        observation = await self.describe(
            event, namespace, source_id, revision, position, kind="video"
        )
        if observation.get("state") != "available":
            return observation
        offset = observation["time_offset_ms"]
        segments = observation["segments"]
        if offset is not None:
            segments = [
                row
                for row in segments
                if row["start_ms"] is None
                or row["end_ms"] is None
                or (
                    row["end_ms"] + offset > selection.start_ms
                    and (
                        selection.end_ms is None
                        or row["start_ms"] + offset < selection.end_ms
                    )
                )
            ]
        return {
            **observation,
            "text": "\n".join(row["text"] for row in segments),
            "segments": segments,
            "transcript_coverage": {
                "start_ms": selection.start_ms,
                "end_ms": selection.end_ms,
                "sentence_boundaries_preserved": True,
                "alignment_known": offset is not None
                and all(
                    row["start_ms"] is not None and row["end_ms"] is not None
                    for row in segments
                ),
            },
        }

    async def _generate(
        self,
        event,
        namespace,
        source_id,
        revision,
        position,
        kind,
        domain,
        identity,
        previous,
    ):
        """Own preparation, durable paid intent, acknowledgement and final settlement.

        Args:
            event: Original current persona and physical source consumer.
            namespace: Trusted source family.
            source_id: Actual admitted message/post ID.
            revision: Exact source revision.
            position: Actual original attachment position.
            kind: Actual record/video attachment kind.
            domain: Frozen account/window/persona identity for this operation.
            identity: Stable source-bound job key, independent of model tool IDs.
            previous: Original read of an existing job, rechecked before claiming.

        Returns:
            None; complete or unresolved job state is settled in the original DB.
        """
        provider = await self.context.get_using_stt_provider_async(
            event.unified_msg_origin
        )
        if provider is None:
            raise _SpeechUnavailable("provider_unavailable")
        provider_id = provider.provider_config.get("id")
        model = provider.get_model()
        signature = hashlib.sha256(
            json.dumps(
                [model, provider.provider_config], sort_keys=True, allow_nan=False
            ).encode()
        ).hexdigest()
        method = getattr(provider, "get_segments", None)
        native_filetrans = (
            model.endswith("filetrans")
            and getattr(method, "__func__", None) is QwenAudioSTTProvider.get_segments
        )
        resume_task = None
        if previous is not None and previous.state == "pending":
            if previous.provider_signature != signature:
                raise _SpeechUnavailable("provider_changed")
            if not previous.task_id:
                raise _SpeechUnavailable("pending_task_unavailable")
            if native_filetrans:
                resume_task = previous.task_id

        empty_metadata = {
            "time_offset_ms": None,
            "stream_index": None,
            "sample_rate": None,
            "channels": None,
            "audio_duration_ms": None,
            "representation": None,
        }
        audio_path, metadata = None, None
        if resume_task and previous.audio_metadata:
            try:
                saved = json.loads(previous.audio_metadata)
            except (ValueError, TypeError):
                saved = None
            if isinstance(saved, dict) and saved.keys() == empty_metadata.keys():
                metadata = saved
        if metadata is None:
            try:
                original = await self.images.audio(
                    event,
                    source_id,
                    revision,
                    position,
                    kind=kind,
                    namespace=namespace,
                    native_formats=getattr(provider, "native_file_formats", ()),
                )
            except (ValueError, OSError):
                if not resume_task:
                    raise _SpeechUnavailable("media_unavailable") from None
                original = None
            if original is not None:
                audio_path = str(original.path)
                metadata = {
                    "time_offset_ms": original.time_offset_ms,
                    "stream_index": original.stream_index,
                    "sample_rate": original.sample_rate,
                    "channels": original.channels,
                    "audio_duration_ms": original.duration_ms,
                    "representation": original.representation,
                }
            elif not resume_task:
                raise _SpeechUnavailable("no_audio")

        async def permitted(actual):
            return (
                actual is provider
                and self.context.companion.domain(event) == domain
                and await self._authorized(
                    event, namespace, source_id, revision, position, kind
                )
                and configured_flag(
                    self.context.get_config(event.unified_msg_origin),
                    "provider_stt_settings",
                    "enable",
                    False,
                )
                and await self.context.get_using_stt_provider_async(
                    event.unified_msg_origin
                )
                is provider
                and hashlib.sha256(
                    json.dumps(
                        [provider.get_model(), provider.provider_config],
                        sort_keys=True,
                        allow_nan=False,
                    ).encode()
                ).hexdigest()
                == signature
            )

        if (
            not isinstance(provider_id, str)
            or not provider_id
            or not await permitted(provider)
        ):
            raise _SpeechUnavailable("configuration_changed")
        token = uuid.uuid4().hex
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            job = await session.get(SourceAudioJob, (domain, identity))
            if job is not None:
                recoverable_unknown = (
                    job.state == "unknown"
                    and job.task_id is None
                    and job.audio_metadata is None
                )
                if (
                    job.state not in {"pending", "not_submitted"}
                    and not recoverable_unknown
                ):
                    return
                if job.state == "pending" and job.provider_signature != signature:
                    raise _SpeechUnavailable("provider_changed")
                if audio_path is None and (
                    job.state != "pending" or job.task_id != resume_task
                ):
                    raise _SpeechUnavailable("claim_changed")
                if job.state == "not_submitted" or recoverable_unknown:
                    job.provider_id, job.provider_model, job.provider_signature = (
                        provider_id,
                        model,
                        signature,
                    )
                job.state, job.claim_token = (
                    ("requested" if job.task_id else "preparing"),
                    token,
                )
            else:
                if audio_path is None:
                    raise _SpeechUnavailable("claim_changed")
                job = SourceAudioJob(
                    domain=domain,
                    identity=identity,
                    namespace=namespace,
                    source_id=source_id,
                    source_revision=revision,
                    position=position,
                    kind=kind,
                    state="preparing",
                    provider_id=provider_id,
                    provider_model=model,
                    provider_signature=signature,
                    claim_token=token,
                )
                session.add(job)
            if metadata is not None:
                job.audio_metadata = json.dumps(
                    metadata, separators=(",", ":"), allow_nan=False
                )
            task_id = job.task_id
            await session.commit()

        async def checkpoint(*, task=None, usage=None, state=None, result=None):
            async def persist():
                async with self.database.get_db() as session:
                    await session.execute(text("BEGIN IMMEDIATE"))
                    job = await session.get(SourceAudioJob, (domain, identity))
                    if (
                        job is None
                        or job.claim_token != token
                        or job.state not in {"preparing", "requested"}
                    ):
                        raise ValueError("ASR source claim changed before settlement")
                    if task is not None:
                        job.task_id = task
                    if usage is not None:
                        job.usage = json.dumps(
                            usage, separators=(",", ":"), allow_nan=False
                        )
                    if state is not None:
                        job.state, job.result = state, result
                    await session.commit()

            pending = asyncio.create_task(persist())
            cancelled = False
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    cancelled = True
            pending.result()
            if cancelled:
                raise asyncio.CancelledError

        async def acknowledged(value):
            nonlocal task_id
            task_id = value
            await checkpoint(task=value)

        async def usage(value):
            await checkpoint(usage=value)

        submission_started = False

        async def mark_submission():
            nonlocal submission_started
            await checkpoint(state="requested")
            submission_started = True

        outcome, result, cancelled = "unknown", None, False
        try:
            if not await permitted(provider):
                outcome = "not_submitted" if task_id is None else "pending"
                # A later source consumer must retry the check after routing recovers.
                raise _SpeechUnavailable(outcome)
            if callable(method) and model.endswith("filetrans"):
                parameters = inspect.signature(method).parameters
                variadic = any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
                arguments = {
                    "task_id": task_id,
                    "on_task": acknowledged,
                    "on_usage": usage,
                    "provider_guard": permitted,
                }
                if not variadic and not arguments.keys() <= parameters.keys():
                    outcome = "configuration_unavailable"
                    return
                if "on_submit" in parameters and native_filetrans:
                    arguments["on_submit"] = mark_submission
                else:
                    await mark_submission()
                rows = await method(audio_path, **arguments)
            else:
                if task_id is not None:
                    outcome = "configuration_unavailable"
                    return
                await mark_submission()
                transcript = await provider.get_text(audio_url=audio_path)
                rows = [{"text": transcript, "start": None, "end": None}]
            if not isinstance(rows, list):
                raise ValueError("ASR response is not a complete transcript")
            normalized = []
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("text"), str):
                    raise ValueError("ASR sentence is malformed")
                start, end = row.get("start"), row.get("end")
                if (
                    any(
                        value is not None
                        and (
                            type(value) not in {int, float}
                            or not math.isfinite(value)
                            or value < 0
                        )
                        for value in [start, end]
                    )
                    or start is not None
                    and end is not None
                    and end < start
                ):
                    raise ValueError("ASR sentence timing is invalid")
                normalized.append(
                    {
                        **copy.deepcopy(row),
                        "start_ms": None if start is None else start * 1000,
                        "end_ms": None if end is None else end * 1000,
                    }
                )
            result = json.dumps(
                {
                    "text": "\n".join(row["text"] for row in normalized),
                    "segments": normalized,
                    **(metadata if metadata is not None else empty_metadata),
                    "time_basis": (
                        "decoded_audio_samples; add time_offset_ms for video-relative time"
                        if metadata is not None
                        else "provider_transcript; source alignment unavailable"
                    ),
                },
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            outcome = "complete" if await permitted(provider) else "stale"
            if outcome != "complete":
                result = None
        except _SpeechUnavailable:
            raise
        except ASRTaskExpired:
            outcome = "failed"
        except ASRSubmissionRejected as error:
            outcome = "pending" if task_id else "not_submitted"
            raw_code = str(error).strip()
            safe_code = (
                raw_code
                if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", raw_code)
                else "rejected"
            )
            logger.warning(
                "Source speech submission rejected by provider (%s: %s).",
                type(error).__name__,
                safe_code,
            )
        except BaseException as error:
            cancelled = isinstance(error, asyncio.CancelledError)
            if not cancelled and not isinstance(error, Exception):
                raise
            if task_id:
                outcome = "pending"
            elif isinstance(error, ValueError) and submission_started:
                outcome = "failed"
            else:
                outcome = "unknown" if submission_started else "not_submitted"
            if not cancelled:
                if outcome == "not_submitted":
                    reason_text = "preparation failed before submission"
                elif outcome == "failed":
                    reason_text = "failed"
                else:
                    reason_text = "outcome unresolved"
                logger.warning(
                    "Source speech %s (%s).",
                    reason_text,
                    type(error).__name__,
                )
        finally:
            await checkpoint(state=outcome, result=result)
        if cancelled:
            raise asyncio.CancelledError
        if outcome in {"pending", "not_submitted", "failed"}:
            raise _SpeechUnavailable(outcome)

    async def close(self):
        """Drain only this source owner's requests and checkpoint pending task IDs."""
        self._closed = True
        await self.reads.close()
