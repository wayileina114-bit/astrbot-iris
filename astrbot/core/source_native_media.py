"""Send current native attachments to the verified local Gemini bridge."""

import asyncio
import base64
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass
from urllib.parse import urlsplit

from aiocqhttp.exceptions import Error as OneBotError
from openai import APIError

from astrbot import logger
from astrbot.core.agent.message import (
    Message,
    SourceReference,
    TextPart,
    bind_checkpoint_messages,
)
from astrbot.core.exceptions import NativeInputRecalled
from astrbot.core.message.components import Reply
from astrbot.core.provider.entities import ProviderRequest, TokenUsage
from astrbot.core.provider.modalities import requested_history_media
from astrbot.core.provider.sources.agy_cli_session import is_agy_cli_model

NATIVE_VIDEO_REFERENCE_PREFIX = "[Video attachment reference] "
NATIVE_AUDIO_REFERENCE_PREFIX = "[Audio attachment reference] "
NATIVE_VIDEO_MEDIA_TYPES = frozenset({"video/mp4", "video/quicktime", "video/webm"})
_NATIVE_MEDIA_MAX_BYTES = 20 * 1024 * 1024


def supports_native_media(provider, model=None, *, kind=None):
    model = str(model or provider.get_model() or "")
    cfg = getattr(provider, "provider_config", None) or {}
    # Local AGY bridge does not preserve OpenAI video_url/input_audio parts.
    if is_agy_cli_model(model):
        return False
    # Local magpie-gemini-web (ai-studio / gemini-web) only accepts text and image_url.
    low = model.casefold()
    host = urlsplit(str(cfg.get("api_base") or "")).hostname
    if host in {"127.0.0.1", "localhost", "::1"} and (
        low.startswith(("ai-studio/", "gemini-web/"))
        or "/ai-studio/" in low
        or "/gemini-web/" in low
    ):
        return False
    if cfg.get("native_media") is True:
        return True
    modalities = {
        str(item).casefold()
        for item in (cfg.get("modalities") or ())
        if isinstance(item, str)
    }
    if kind == "video":
        return "video" in modalities
    if kind in {"record", "audio"}:
        return "audio" in modalities
    return bool(modalities & {"video", "audio"})


def media_rejected(error):
    """Retry only explicit format/size rejections before provider output."""
    usage = getattr(error, "usage", None)
    if isinstance(usage, TokenUsage) and usage.total > 0:
        return False
    status = getattr(error, "status_code", None)
    message = str(error).lower()
    if any(word in message for word in ("safety", "policy", "content_filter")):
        return False
    if isinstance(error, APIError) and isinstance(error.body, dict):
        body = error.body
        category, code = body.get("type"), body.get("code")
        excluded = (
            "content_filter",
            "content_policy_violation",
            "context_length_exceeded",
        )
        if category in excluded or code in excluded:
            return False
        if status is None:
            # Streaming headers may still be HTTP 200. Use the SSE error object.
            status = body.get("status")
            if type(status) is not int:
                status = code if type(code) is int else None
            if status is None and category == "request_too_large":
                status = 413
            if status is None and "invalid_request_error" in (category, code):
                status = 400
    if status in {413, 415}:
        return True
    if status not in {400, 422}:
        return False
    return any(word in message for word in ("audio", "video", "base64")) and any(
        word in message
        for word in ("unsupported", "not support", "require", "invalid", "too large")
    )


def _read_verified_media(path, digest, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        return None
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Original media checksum changed")
    return data


def _encode(path, digest, limit):
    data = _read_verified_media(path, digest, limit)
    return base64.b64encode(data).decode("ascii") if data is not None else None


def video_media_type(data: bytes) -> str:
    """Identify a video container from the header of verified original bytes."""
    header = data[:4096]
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand == b"qt  ":
            return "video/quicktime"
        if brand.startswith((b"3gp", b"3g2")):
            return "video/3gpp" if brand.startswith(b"3gp") else "video/3gpp2"
        if brand.startswith((b"iso", b"mp4")) or brand in {
            b"avc1",
            b"dash",
            b"M4V ",
            b"MSNV",
        }:
            return "video/mp4"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        if b"\x42\x82\x84webm" in header:
            return "video/webm"
        if b"\x42\x82\x88matroska" in header:
            return "video/x-matroska"
    if header.startswith(b"RIFF") and header[8:12] == b"AVI ":
        return "video/x-msvideo"
    if header.startswith(b"FLV"):
        return "video/x-flv"
    return "application/octet-stream"


def _video_data_url(resource, limit):
    data = _read_verified_media(resource.path, resource.sha256, limit)
    if data is None:
        return None
    mime = video_media_type(data)
    if mime not in NATIVE_VIDEO_MEDIA_TYPES:
        return None
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _unpack_binding(binding):
    if len(binding) == 5:
        namespace, source_id, revision, position, marker = binding
        return namespace, source_id, revision, position, marker
    source_id, revision, position, marker = binding
    return "platform", source_id, revision, position, marker


async def _native_block(
    owner, event, source_id, revision, position, kind, limit, *, namespace="platform"
):
    ns_kwargs = {"namespace": namespace} if namespace != "platform" else {}
    if kind == "record":
        resource = await owner.images.audio(
            event, source_id, revision, position, kind="record", **ns_kwargs
        )
        encoded = await owner.images._disk(
            _encode, resource.path, resource.sha256, limit
        )
        return (
            {"type": "input_audio", "input_audio": {"data": encoded, "format": "wav"}}
            if encoded is not None
            else None
        )

    resource = await owner.images.resource(
        event, source_id, revision, position, kind="video", **ns_kwargs
    )
    if resource.size > limit:
        return None
    url = await owner.images._disk(_video_data_url, resource, limit)
    return {"type": "video_url", "video_url": {"url": url}} if url is not None else None


@dataclass
class NativeMedia:
    marker: str
    block: dict
    authorized: Callable[[], Awaitable[bool]]
    fallback: Callable[..., Awaitable[list[dict]]]
    watch_recall: Callable[[], AbstractContextManager[asyncio.Event]] | None = None
    size_bytes: int = 0


class NativeChatMedia:
    """Keep attachment bytes outside canonical history and prepare fallbacks on demand."""

    def __init__(self, entries, *, trace_id=""):
        self.entries = {entry.marker: entry for entry in entries}
        self.fallbacks = {}
        self.native_failed = False
        self.trace_id = trace_id

    @property
    def remaining_bytes(self):
        return _NATIVE_MEDIA_MAX_BYTES - sum(
            entry.size_bytes for entry in self.entries.values()
        )

    async def payload(self, provider, payload, *, force_fallback=False, canonical_contexts=None):
        started = time.monotonic()
        if force_fallback:
            self.native_failed = True
        use_native = not self.native_failed and supports_native_media(
            provider, payload.get("model")
        )
        # Some adapters discard private flags during message conversion. Resolve
        # only the exact temporary markers of the current approved source view.
        originals = (
            payload["contexts"] if canonical_contexts is None else canonical_contexts
        )
        marker_slots = {}
        for original in originals:
            if isinstance(original, Message):
                role, parts = original.role, original.content
            else:
                role, parts = original.get("role"), original.get("content")
            if role != "user" or not isinstance(parts, list):
                continue
            for part in parts:
                if isinstance(part, TextPart):
                    text, transient = part.text, part._no_save
                elif isinstance(part, dict) and part.get("type") == "text":
                    text, transient = part.get("text"), part.get("_no_save") is True
                else:
                    continue
                if isinstance(text, str) and text in self.entries:
                    # Some adapters drop _no_save. Keep the occurrence order so
                    # identical quoted text cannot be mistaken for the attachment.
                    marker_slots.setdefault(text, []).append(transient)
        slots = {key: iter(flags) for key, flags in marker_slots.items()}
        projected_markers = set()
        rows = provider._ensure_message_to_dicts(payload["contexts"])
        projected = []
        videos = audio = 0
        recall_watches = {}
        with ExitStack() as watches:
            for row in rows:
                parts = row.get("content")
                if row.get("role") != "user" or not isinstance(parts, list):
                    projected.append(row)
                    continue
                content = []
                for part in parts:
                    text = part.get("text")
                    entry = (
                        self.entries.get(text)
                        if part.get("type") == "text"
                        and isinstance(text, str)
                        and text in slots
                        and next(slots[text], False)
                        else None
                    )
                    if entry is None:
                        content.append(part)
                        continue
                    if entry.marker in projected_markers:
                        raise ValueError("Duplicate current media marker")
                    projected_markers.add(entry.marker)
                    if entry.marker not in recall_watches and entry.watch_recall:
                        recall_watches[entry.marker] = watches.enter_context(
                            entry.watch_recall()
                        )
                    authorized = await entry.authorized()
                    if any(recalled.is_set() for recalled in recall_watches.values()):
                        raise NativeInputRecalled(
                            "An attachment was recalled during projection"
                        )
                    if not authorized:
                        raise ValueError(
                            "Original media source changed before submission"
                        )
                    videos += entry.block["type"] == "video_url"
                    audio += entry.block["type"] == "input_audio"
                    if use_native:
                        content.extend([part, entry.block])
                        continue
                    key = (id(provider), entry.marker)
                    if key not in self.fallbacks:
                        self.fallbacks[key] = await entry.fallback(provider)
                    authorized = await entry.authorized()
                    if any(recalled.is_set() for recalled in recall_watches.values()):
                        raise NativeInputRecalled(
                            "An attachment was recalled during fallback"
                        )
                    if not authorized:
                        raise ValueError(
                            "Original media source changed during fallback"
                        )
                    content.extend(self.fallbacks[key])
                projected.append({**row, "content": content})
        used = use_native and bool(videos or audio)
        result = {**payload, "contexts": projected}
        if used and (
            conversation := payload.get("conversation_id") or payload.get("session_id")
        ):
            # Media sessions enable a distinct bridge tool and workspace.
            result["conversation_id"] = f"{conversation}:native-media"
        if self.trace_id and (videos or audio):
            logger.info(
                "QQ media projection %s native=%s retry=%s video=%d audio=%d elapsed_ms=%d",
                self.trace_id,
                used,
                force_fallback,
                videos,
                audio,
                round((time.monotonic() - started) * 1000),
            )
        return result, used


def _entry(event, request, owner, binding, kind, block, marker_index, size_bytes, media_budget):
    namespace, source_id, revision, position, marker = _unpack_binding(binding)
    reference = SourceReference(
        scope=owner.sources._scope(event),
        persona_id=event.get_extra("_trace_persona_id"),
        namespace=namespace,
        source_id=source_id,
        revision=revision,
    )
    media_kind = "video" if kind == "video" else "audio"
    prefix = (
        NATIVE_VIDEO_REFERENCE_PREFIX
        if kind == "video"
        else NATIVE_AUDIO_REFERENCE_PREFIX
    )
    ref_payload = {"source_id": source_id, "revision": revision, "position": position}
    if namespace != "platform":
        ref_payload["namespace"] = namespace
    marker.text = prefix + json.dumps(ref_payload, separators=(",", ":"))
    marker.source_refs = (reference,)
    wire_marker = (
        f"[Original {media_kind} attachment "
        f"{uuid.uuid4().hex}] Read this attachment before responding. "
        "Keep temporary file paths out of the reply. If the original cannot be read, "
        "use the source reference with the available media tool."
    )
    request.extra_user_content_parts.insert(
        marker_index + 1,
        TextPart(text=wire_marker, source_refs=(reference,)).mark_as_temp(),
    )
    if kind == "video" and event.get_extra("_video_followup_reads") is None:
        event.set_extra("_video_followup_reads", {})
    question = request.prompt

    async def authorized():
        if (
            owner.sources._scope(event) != reference.scope
            or event.get_extra("_trace_persona_id") != reference.persona_id
        ):
            return False
        if kind == "video":
            return (
                owner._video_enabled()
                and owner._video_config().get("mode") != "off"
                and await owner._source(event, namespace, source_id, revision)
                is not None
            )
        return await owner._authorized(
            event, namespace, source_id, revision, position, "record"
        )

    async def fallback(provider):
        fallback_request = ProviderRequest(
            prompt=question, extra_user_content_parts=[marker]
        )
        try:
            async with (
                media_budget.spend() if media_budget is not None else nullcontext()
            ):
                if kind == "video":
                    await owner.prepare_videos(event, fallback_request, provider)
                else:
                    await owner.prepare_records(event, fallback_request)
        except TimeoutError:
            logger.warning("Media fallback exceeded the shared media budget.")
            return [
                {
                    "type": "text",
                    "text": "[Video unavailable]"
                    if kind == "video"
                    else "[Voice unavailable]",
                }
            ]
        fallback_request.prompt = None
        message = Message.model_validate(await fallback_request.assemble_context())
        parts = provider._ensure_message_to_dicts([message])[0]["content"]
        return parts if isinstance(parts, list) else [{"type": "text", "text": parts}]

    def watch_recall():
        return owner.sources.watch_recalls(((reference.scope, source_id),))

    return NativeMedia(
        wire_marker, block, authorized, fallback, watch_recall, size_bytes
    )


async def _historical_record(event, request, audio, own, audio_bindings):
    """Select one voice attachment from the currently bound conversation archive.

    Args:
        event: Current request with its authenticated window and selected persona.
        request: Current request carrying the conversation selected by Core.
        audio: Active voice resource owner.
        own: Whether the current speaker referred to their own attachment.
        audio_bindings: Exact same-message and explicitly quoted voice selections.

    Returns:
        Exact source binding and temporary current-turn marker, if selected.
    """
    from astrbot.core.cron.events import CronMessageEvent

    if request.conversation is None or isinstance(event, CronMessageEvent):
        return None
    quote_ids = {
        str(part.id) for part in event.get_messages() if isinstance(part, Reply)
    }
    if any(source_id in quote_ids for source_id, *_ in audio_bindings):
        return None
    scope = audio.sources._scope(event)
    persona = event.get_extra("_trace_persona_id")
    sender = event.get_sender_id() if own else None
    if not persona or (own and not sender):
        return None
    history = bind_checkpoint_messages(json.loads(request.conversation.history))
    for row in reversed(history):
        binding = row._source_binding
        if (
            row.role != "user"
            or row._no_save
            or row._cache_boundary
            or not isinstance(row.content, list)
            or binding is None
            or not binding.complete
            or binding.scope != scope
            or binding.persona_id != persona
        ):
            continue
        for part in reversed(row.content):
            if (
                not isinstance(part, TextPart)
                or part._no_save
                or not part.text.startswith(NATIVE_AUDIO_REFERENCE_PREFIX)
                or len(part.source_refs) != 1
            ):
                continue
            ref = part.source_refs[0]
            if (
                ref.namespace != "platform"
                or ref.scope != scope
                or ref.persona_id != persona
                or (ref.source_id, ref.revision) not in binding.source_refs
            ):
                continue
            try:
                attachment = json.loads(
                    part.text.removeprefix(NATIVE_AUDIO_REFERENCE_PREFIX)
                )
            except ValueError:
                continue
            if (
                not isinstance(attachment, dict)
                or attachment.get("source_id") != ref.source_id
                or attachment.get("revision") != ref.revision
                or type(position := attachment.get("position")) is not int
                or position < 0
            ):
                continue
            source = await audio.sources.read(
                event, ref.source_id, revision=ref.revision
            )
            if (
                source.get("state") != "available"
                or sender is not None
                and source.get("sender_id") != sender
                or not any(
                    asset["kind"].casefold() == "record"
                    and asset["position"] == position
                    for asset in source.get("assets", ())
                )
                or not await audio._authorized(
                    event, "platform", ref.source_id, ref.revision, position, "record"
                )
            ):
                continue
            marker = TextPart(text="[Earlier voice attachment]").mark_as_temp()
            return ref.source_id, ref.revision, position, marker
    return None


async def prepare_native_chat_media(
    event, request, provider, *, video, audio, remaining_bytes=None, history_text=None, media_budget=None
):
    video_bindings = event.get_extra("_source_video_bindings") or ()
    audio_bindings = event.get_extra("_source_record_bindings") or ()
    kind, own = requested_history_media(history_text)
    history_requested = kind == "record" and audio is not None
    video_native = bool(video_bindings) and supports_native_media(
        provider, request.model, kind="video"
    )
    audio_native = bool(audio_bindings or history_requested) and supports_native_media(
        provider, request.model, kind="record"
    )
    if not (video_native or audio_native):
        return frozenset()
    historical = (
        await _historical_record(event, request, audio, own, audio_bindings)
        if history_requested and audio_native
        else None
    )
    if historical is not None:
        audio_bindings = (*audio_bindings, historical)
        historical[3].text = "[Earlier voice attachment unavailable]"
        request.extra_user_content_parts.append(historical[3])
    if not (video_bindings or audio_bindings):
        return frozenset()
    started = time.monotonic()
    trace_id = getattr(event, "qq_timing_id", "")
    prepared = NativeChatMedia((), trace_id=trace_id)
    skip = set()
    remaining = _NATIVE_MEDIA_MAX_BYTES if remaining_bytes is None else remaining_bytes
    for kind, owner, bindings in (
        ("video", video, video_bindings if video_native else ()),
        ("record", audio, audio_bindings if audio_native else ()),
    ):
        if owner is None or not bindings:
            continue
        if kind == "video":
            if not owner._video_enabled() or owner._video_config().get("mode") == "off":
                continue
            configured_limit = int(
                float(owner._video_config().get("max_base64_mb", 20)) * 1024 * 1024
            )
        else:
            configured_limit = remaining
        for binding in bindings:
            namespace, source_id, revision, position, marker = _unpack_binding(binding)
            limit = min(remaining, configured_limit)
            if limit <= 0:
                continue
            marker_index = next(
                (
                    index
                    for index, part in enumerate(request.extra_user_content_parts)
                    if part is marker
                ),
                None,
            )
            if marker_index is None:
                continue
            try:
                block = await _native_block(
                    owner,
                    event,
                    source_id,
                    revision,
                    position,
                    kind,
                    limit,
                    namespace=namespace,
                )
            except NativeInputRecalled:
                raise
            except (OneBotError, OSError, ValueError):
                continue
            if block is None:
                continue
            if kind == "video":
                url = block["video_url"]["url"]
                encoded_length = len(url) - url.index(",") - 1
            else:
                encoded_length = len(block["input_audio"]["data"])
            encoded = url if kind == "video" else block["input_audio"]["data"]
            size_bytes = encoded_length * 3 // 4 - encoded[-2:].count("=")
            remaining -= size_bytes
            # Publish each marker with its bytes, without an await between them.
            # A stalled later attachment must not detach an already prepared input.
            entry = _entry(
                event,
                request,
                owner,
                binding,
                kind,
                block,
                marker_index,
                size_bytes,
                media_budget,
            )
            prepared.entries[entry.marker] = entry
            request.native_chat_media = prepared
            skip.add(id(marker))
            if historical is not None and marker is historical[3]:
                event.set_extra("_source_record_bindings", audio_bindings)
                request.context_source_ids = tuple(
                    dict.fromkeys((*request.context_source_ids, (source_id, revision)))
                )
    if trace_id:
        logger.info(
            "QQ media preparation %s video_bindings=%d audio_bindings=%d native=%d elapsed_ms=%d",
            trace_id,
            len(video_bindings),
            len(audio_bindings),
            len(prepared.entries),
            round((time.monotonic() - started) * 1000),
        )
    return frozenset(skip)
