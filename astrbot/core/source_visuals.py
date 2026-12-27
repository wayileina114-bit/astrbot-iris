"""Contextual image interpretations under original source and provider ownership."""

import asyncio
import base64
import hashlib
import io
import json
import math
import re
import time
import uuid

from PIL import Image as PILImage
from sqlalchemy import or_, select, text, update

from astrbot import logger
from astrbot.core.agent.message import (
    ImageSourceReference,
    ImageURLPart,
    SourceReference,
    TextPart,
    VideoSelection,
)
from astrbot.core.companion.history import filter_history_messages
from astrbot.core.companion.meme_caption import PURPOSE, VIEW_KEY, MemeSemanticCaption
from astrbot.core.companion.settings import capability_enabled, configured_flag
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceMedia,
    ExternalVisualJob,
)
from astrbot.core.exceptions import (
    EmptyModelOutputError,
    NativeInputRecalled,
    ProviderContentBlockedError,
    ProviderNotFoundError,
)
from astrbot.core.message.components import Reply
from astrbot.core.provider.sources.agy_cli_session import is_agy_cli_model
from astrbot.core.source_audio import SourceAudio
from astrbot.core.source_native_media import (
    NATIVE_VIDEO_MEDIA_TYPES,
    NATIVE_VIDEO_REFERENCE_PREFIX,
    video_media_type,
)
from astrbot.core.utils.media_utils import (
    IMAGE_COMPRESS_DEFAULT_MAX_SIZE,
    _encode_image_frame_bytes,
)
from astrbot.core.utils.owned_media import (
    HISTORY_IMAGE_PREFIX,
    OwnedMediaMissingError,
    restore_history_image,
)
from astrbot.core.utils.shared_reads import SharedReads
from astrbot.core.utils.source_visual import is_animated_visual


class _VideoFramesUnavailable(ValueError):
    """Expected failure to read complete local video frames."""


_VIDEO_EVIDENCE_PREFIX = "[Video source evidence] "
VIDEO_SHORT_OVERVIEW_MS = 12_000
VIDEO_OVERVIEW_MAX_FRAMES = 16
VIDEO_FOLLOWUP_MAX_FRAMES = 24
VIDEO_FOLLOWUP_FRAME_BUDGET = 64
VIDEO_FOLLOWUP_MAX_READS = 4
VIDEO_FOLLOWUP_GUIDANCE = (
    "Answer from the sampled evidence when sufficient. If the question needs "
    "a closer look, call read_source_video with the source_id as message_id, "
    "the revision as expected_revision, the position, and a focused interval "
    f"in milliseconds. Choose sample_count from 1 to {VIDEO_FOLLOWUP_MAX_FRAMES}. "
    f"Use at most {VIDEO_FOLLOWUP_MAX_READS} extra reads and "
    f"{VIDEO_FOLLOWUP_FRAME_BUDGET} extra frames for this turn. "
    "Reuse frames already shown for the same interval."
)

VIDEO_TOOL_DEFINITIONS = (
    {
        "name": "read_source_video",
        "handler": "read_video",
        "description": (
            "Inspect video frames by message_id, expected_revision, and position; "
            f"start_ms/end_ms in ms [start,end), sample_count 1-{VIDEO_FOLLOWUP_MAX_FRAMES} "
            f"(max {VIDEO_FOLLOWUP_MAX_READS} reads/{VIDEO_FOLLOWUP_FRAME_BUDGET} frames per turn; no audio)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "message_id": {"type": "string", "minLength": 1},
                "expected_revision": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "position": {"type": "integer", "minimum": 0},
                "start_ms": {"type": "number", "minimum": 0},
                "end_ms": {"type": ["number", "null"], "exclusiveMinimum": 0},
                "sample_count": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "maximum": VIDEO_FOLLOWUP_MAX_FRAMES,
                },
            },
            "required": ["message_id", "expected_revision", "position"],
            "additionalProperties": False,
        },
    },
)


def _unpack_video_binding(binding):
    """Accept legacy 4-tuple platform bindings and 5-tuple namespaced bindings."""
    if len(binding) == 5:
        namespace, source_id, revision, position, marker = binding
        return namespace, source_id, revision, position, marker
    source_id, revision, position, marker = binding
    return "platform", source_id, revision, position, marker


def _retire_history_video_frames(original, projected, index):
    """Remove a historical frame group after its per-frame projection.

    Args:
        original: Canonical message parts with original source lineage.
        projected: Provider-only parts, visited in reverse order.
        index: Position of a potential native video header.
    """
    header = original[index]
    if (
        not isinstance(header, TextPart)
        or not header.source_refs
        or not header.text.startswith(_VIDEO_EVIDENCE_PREFIX)
    ):
        return
    try:
        metadata = json.loads(
            header.text.splitlines()[0].removeprefix(_VIDEO_EVIDENCE_PREFIX)
        )
        frames = metadata["frames"]
    except (TypeError, ValueError, KeyError):
        return
    if not isinstance(frames, list) or not frames or metadata.get("kind") != "video":
        return
    end = index + 1 + len(frames)
    native_frames = original[index + 1 : end]
    if len(native_frames) != len(frames):
        return
    first = native_frames[0]
    if not isinstance(first, ImageURLPart) or len(first.source_images) != 1:
        return
    ref = first.source_images[0]
    if (
        ref.video is None
        or (
            metadata.get("namespace"),
            metadata.get("source_id"),
            metadata.get("revision"),
        )
        != (ref.namespace, ref.source_id, ref.revision)
        or ref.positions != (metadata.get("position"),)
        or not any(
            (
                source.scope,
                source.persona_id,
                source.namespace,
                source.source_id,
                source.revision,
            )
            == (ref.scope, ref.persona_id, ref.namespace, ref.source_id, ref.revision)
            for source in header.source_refs
        )
        or any(
            not isinstance(frame, ImageURLPart) or frame.source_images != (ref,)
            for frame in native_frames
        )
    ):
        return
    kept = [part for part in projected[index + 1 : end] if part.source_images]
    metadata.pop("frames")
    metadata.pop("image_indexing", None)
    metadata["archived_frames_omitted"] = True
    projected[index:end] = [
        header.model_copy(
            update={
                "text": "[Historical video attachment] "
                + json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
            }
        ),
        *kept,
    ]


def _downscale_static_frame(
    body: bytes,
    mime: str,
    dimensions: tuple[int, int],
    max_size: int,
    *,
    compress_large_png: bool = False,
) -> tuple[bytes, str]:
    width, height = dimensions
    oversized = max_size > 0 and max(width, height) > max_size
    large_png = (
        compress_large_png and mime == "image/png" and len(body) > 256 * 1024
    )
    if not oversized and not large_png:
        return body, mime
    with PILImage.open(io.BytesIO(body)) as image:
        encoded = _encode_image_frame_bytes(image, max_size if max_size > 0 else None)
    out_mime = "image/png" if encoded.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
    return encoded, out_mime


def _read_verified_resource_bytes(path, expected_sha256: str) -> bytes:
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("Owned video resource failed SHA-256 verification")
    return data


def _looks_like_rejected_video_error(exc: Exception) -> bool:
    text_value = str(exc).lower()
    return any(
        marker in text_value
        for marker in (
            "video_url",
            "unsupported",
            "not support",
            "invalid_request_error",
            "invalidparameter",
            "modality",
        )
    )


class SourceVisuals:
    """Share source-bound vision work without another model client or event loop."""

    def __init__(self, context, images):
        self.context, self.images = context, images
        self.sources = context.sources
        self.database = self.sources.database
        if images.sources is not self.sources or images._closed:
            raise ValueError("Visual interpretations require the original image owner")
        self.reads = SharedReads()
        self._consumers = {}
        self._closed = self._recovered = False
        self._recovery_lock = asyncio.Lock()

    def _video_enabled(self):
        """Read video-only activation without changing ordinary image processing.

        Returns:
            Whether the current original video settings permit new understanding.

        Raises:
            ValueError: The host activation or video settings are malformed.
        """
        configuration = getattr(self.context, "companion_configuration", None)
        configuration = configuration if configuration is not None else {}
        return (
            capability_enabled(configuration, "video")
            and configured_flag(configuration, "video", "enabled")
            and configuration.get("video", {}).get("mode", "auto") != "off"
        )

    def _video_config(self) -> dict:
        configuration = getattr(self.context, "companion_configuration", None)
        video_cfg = (
            configuration.get("video") if isinstance(configuration, dict) else None
        )
        return video_cfg if isinstance(video_cfg, dict) else {}

    def _gif_frames_enabled(self) -> bool:
        return bool(self._video_config().get("enable_gif_input", False))

    def _video_caption_provider_id(self) -> str | None:
        configured = str(
            self._video_config().get("video_caption_provider_id") or ""
        ).strip()
        return configured or None

    def _video_overview_selection(self, duration_ms) -> VideoSelection:
        if (
            isinstance(duration_ms, (int, float))
            and math.isfinite(duration_ms)
            and duration_ms > 0
        ):
            interval_ms = 1_000 if duration_ms <= VIDEO_SHORT_OVERVIEW_MS else 3_000
            count = min(
                math.ceil(duration_ms / interval_ms), VIDEO_OVERVIEW_MAX_FRAMES
            )
        else:
            count = max(
                1, int(self._video_config().get("video_caption_frame_count", 4) or 4)
            )
        return VideoSelection(sample_count=count)

    def _native_video_strategy(self, provider) -> str | None:
        video_cfg = self._video_config()
        mode = str(video_cfg.get("mode", "auto") or "auto").strip().lower()
        if mode == "off":
            return None
        p_cfg = getattr(provider, "provider_config", None) or {}
        transport = str(p_cfg.get("video_transport") or "").strip().lower()
        model = str(getattr(provider, "get_model", lambda: "")() or "").lower()
        api_base = str(p_cfg.get("api_base") or "").lower()
        if is_agy_cli_model(model):
            return None
        if (
            transport == "qwen"
            or "qwen" in model
            or "qvq" in model
            or "dashscope" in api_base
            or "aliyuncs.com" in api_base
        ):
            return "qwen"
        if (
            transport == "mimo"
            or "mimo" in model
            or "xiaomimimo" in api_base
            or "api.mimo" in api_base
        ):
            return "mimo"
        if "openrouter.ai" in api_base:
            return "openrouter"
        modalities = p_cfg.get("modalities") or []
        if transport == "generic" or "video" in modalities or mode == "force":
            return "generic"
        return None

    def _image_max_size(self, event) -> int:
        get_config = getattr(self.context, "get_config", None)
        cfg = get_config(event.unified_msg_origin) if callable(get_config) else {}
        options = (
            cfg.get("provider_settings", {}).get("image_compress_options")
            if isinstance(cfg, dict)
            else None
        )
        raw = (
            options.get("max_size")
            if isinstance(options, dict)
            else IMAGE_COMPRESS_DEFAULT_MAX_SIZE
        )
        return (
            int(raw)
            if isinstance(raw, int) and raw > 0
            else IMAGE_COMPRESS_DEFAULT_MAX_SIZE
        )

    async def recover(self):
        """Mark interrupted actual requests unknown without reissuing them."""
        async with self._recovery_lock:
            if self._recovered:
                return
            if (
                self._closed
                or getattr(self.context, "companion_visual", None) is not self
            ):
                raise ValueError("Visual owner is not active")
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                await session.execute(
                    update(ExternalVisualJob)
                    .where(ExternalVisualJob.state == "requested")
                    .values(state="unknown")
                )
                await session.commit()
            self._recovered = True

    async def _source(self, event, namespace, source_id, revision):
        """Recheck current source access for a native or registered source family.

        Args:
            event: Actual host event/persona reading this source.
            namespace: Program-selected source family, not an inferred window.
            source_id: Actual platform message or registered external-source ID.
            revision: Exact previously admitted source revision.

        Returns:
            Current source payload or None; permissions are never cached.
        """
        if (
            self._closed
            or getattr(self.context, "companion_visual", None) is not self
            or getattr(self.context, "companion_images", None) is not self.images
            or self.images._closed
        ):
            return None
        source = (
            await self.sources.read(event, source_id, revision=revision)
            if namespace == "platform"
            else await self.sources.read_external_source(event, namespace, source_id)
        )
        if (
            self._closed
            or getattr(self.context, "companion_visual", None) is not self
            or getattr(self.context, "companion_images", None) is not self.images
            or self.images._closed
            or source.get("state") != "available"
            or source.get("revision") != revision
        ):
            return None
        return source.get("payload", source)

    def _view_key(self, video, position, purpose=None, refresh_id=None):
        """Identify one visual selection consistently across lookup and settlement.

        Args:
            video: Exact native video selection, or None for ordinary source images.
            position: Actual video component position, or None for source images.
            purpose: Optional trusted configured-meme interpretation purpose.
            refresh_id: Optional exact trusted operator intent for semantic refresh.

        Returns:
            Stable interpretation variant under the same native source job ledger.

        Raises:
            ValueError: A video selection or source position is invalid.
        """
        if refresh_id is not None and (
            purpose != PURPOSE
            or not isinstance(refresh_id, str)
            or not re.fullmatch(r"[0-9a-f]{64}", refresh_id)
        ):
            raise ValueError(
                "Explicit visual refresh requires an exact semantic refresh identity"
            )
        if purpose is not None:
            if purpose != PURPOSE or video is not None or position is not None:
                raise ValueError("Unknown source visual interpretation purpose")
            return (
                VIEW_KEY if refresh_id is None else VIEW_KEY + ":refresh:" + refresh_id
            )
        if video is None and position is None:
            return "source_images"
        if (
            not isinstance(video, VideoSelection)
            or type(position) is not int
            or position < 0
        ):
            raise ValueError("Video interpretation requires an exact native selection")
        return json.dumps(
            [
                "video",
                position,
                video.model_dump(mode="json"),
            ],
            sort_keys=True,
            separators=(",", ":"),
        )

    async def frozen(
        self,
        event,
        namespace,
        source_id,
        revision,
        *,
        video=None,
        position=None,
        purpose=None,
        refresh_id=None,
    ):
        """Read a complete interpretation without another vision request.

        Args:
            event: Actual account/window/persona with current source access.
            namespace: Actual source family.
            source_id: Exact original message/post ID.
            revision: Exact source version, checked again on every read.
            video: Explicit video selection, or None for ordinary source images.
            position: Actual original video component position.
            purpose: Trusted semantic interpretation, independent of ordinary vision.
            refresh_id: Exact explicit refresh to read, or None for the currently
                selected complete result. It never authorizes a new request.

        Returns:
            A fresh interpretation and historic provider provenance, or a
            content-free missing/unresolved/unavailable state.
        """
        domain = self.context.companion.domain(event)
        view_key = self._view_key(video, position, purpose, refresh_id)
        semantic = MemeSemanticCaption(self.context) if purpose == PURPOSE else None
        if semantic is not None:
            if namespace != "meme":
                raise ValueError("Semantic vision requires a configured meme source")
            try:
                semantic.settings(event)
            except ValueError:
                return {"state": "unavailable", "outcome": "disabled"}
        selection_revision = 0
        async with self.database.get_db() as session:
            if semantic is not None:
                selected_id = hashlib.sha256(
                    json.dumps([namespace, source_id, revision, VIEW_KEY]).encode()
                ).hexdigest()
                selected = (
                    await session.execute(
                        select(CompanionRevision.payload, CompanionHead.revision)
                        .join(
                            CompanionHead,
                            (CompanionHead.domain == CompanionRevision.domain)
                            & (CompanionHead.kind == CompanionRevision.kind)
                            & (CompanionHead.entry_id == CompanionRevision.entry_id)
                            & (CompanionHead.revision == CompanionRevision.revision),
                        )
                        .where(
                            CompanionHead.domain == domain,
                            CompanionHead.kind == "meme_visual_selection",
                            CompanionHead.entry_id == selected_id,
                            CompanionHead.allowed,
                        )
                    )
                ).first()
                if selected is not None:
                    value = json.loads(selected[0])
                    candidate = value.get("view_key")
                    if (
                        not isinstance(candidate, str)
                        or not candidate.startswith(VIEW_KEY + ":refresh:")
                        or not re.fullmatch(
                            r"[0-9a-f]{64}", candidate[len(VIEW_KEY + ":refresh:") :]
                        )
                    ):
                        return {
                            "state": "unavailable",
                            "outcome": "selection_unavailable",
                        }
                    if refresh_id is None:
                        view_key = candidate
                    if view_key == candidate:
                        selection_revision = selected[1]
            rows = (
                (
                    await session.execute(
                        select(ExternalVisualJob).where(
                            ExternalVisualJob.domain == domain,
                            ExternalVisualJob.namespace == namespace,
                            ExternalVisualJob.source_id == source_id,
                            ExternalVisualJob.source_revision == revision,
                            ExternalVisualJob.view_key == view_key,
                        )
                    )
                )
                .scalars()
                .all()
            )
            if not rows and semantic is not None:
                unresolved = (
                    (
                        await session.execute(
                            select(ExternalVisualJob).where(
                                ExternalVisualJob.domain == domain,
                                ExternalVisualJob.namespace == namespace,
                                ExternalVisualJob.source_id == source_id,
                                ExternalVisualJob.source_revision == revision,
                                or_(
                                    ExternalVisualJob.view_key == VIEW_KEY,
                                    ExternalVisualJob.view_key.startswith(
                                        VIEW_KEY + ":refresh:", autoescape=True
                                    ),
                                ),
                                ExternalVisualJob.state.in_(["requested", "unknown"]),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            else:
                unresolved = []
        payload = await self._source(event, namespace, source_id, revision)
        if payload is None or self.context.companion.domain(event) != domain:
            return {"state": "unavailable", "outcome": "source_unavailable"}
        if semantic is not None:
            try:
                semantic.settings(event)
                if payload.get("binding_kind") != "configured_library_v1":
                    raise ValueError(
                        "Semantic vision requires original category metadata"
                    )
            except ValueError:
                return {"state": "unavailable", "outcome": "source_unavailable"}
        if not rows:
            return {
                "state": "unavailable",
                "outcome": "unknown"
                if any(row.state == "unknown" for row in unresolved)
                else "pending"
                if unresolved
                else "missing",
            }
        complete = [
            row
            for row in rows
            if row.state == "complete" and row.result and row.result.strip()
        ]
        if len(complete) != 1:
            return {
                "state": "unavailable",
                "outcome": rows[0].state if len(rows) == 1 else "ambiguous",
            }
        row = complete[0]
        return {
            "state": "available",
            "interpretation": "model_semantic_metadata"
            if semantic is not None
            else "model_description",
            "text": row.result,
            "namespace": namespace,
            "source_id": source_id,
            "source_revision": revision,
            "provider_id": row.provider_id,
            "provider_model": row.provider_model,
            **(
                {"selection_revision": selection_revision}
                if semantic is not None
                else {}
            ),
            "positions": [position]
            if video is not None
            else [
                asset["position"] if namespace == "platform" else index
                for index, asset in enumerate(payload.get("assets", []))
                if str(asset.get("kind", "")).lower() == "image"
            ],
            **({"video": video.model_dump(mode="json")} if video is not None else {}),
        }
    @staticmethod
    def _extract_reused_caption(observation, *, common, source_id, revision):
        """Strip internal reuse metadata and return any external origin SourceReference."""
        reused_ref = None
        reused_from = observation.get("reused_from")
        if isinstance(reused_from, dict):
            orig_sid = reused_from.get("source_id")
            orig_rev = reused_from.get("source_revision")
            if (
                isinstance(orig_sid, str)
                and orig_sid
                and isinstance(orig_rev, str)
                and orig_rev
                and (orig_sid, orig_rev) != (source_id, revision)
            ):
                reused_ref = SourceReference(
                    scope=common.scope,
                    persona_id=common.persona_id,
                    namespace=common.namespace,
                    source_id=orig_sid,
                    revision=orig_rev,
                )
        payload = (
            {k: v for k, v in observation.items() if k != "reused_from"}
            if "reused_from" in observation
            else observation
        )
        return payload, reused_ref

    async def _reuse_same_video_caption(
        self,
        event,
        namespace,
        source_id,
        revision,
        domain,
        *,
        video,
        position,
        authorize,
    ):
        """Reuse a same-domain/same-scope/same-SHA-256 video caption (complete or in-flight)."""
        scope = self.sources._scope(event)
        get_config = getattr(self.context, "get_config", None)
        cfg = get_config(event.unified_msg_origin) if callable(get_config) else {}
        settings = cfg.get("provider_settings", {}) if isinstance(cfg, dict) else {}
        dedicated = self._video_caption_provider_id()
        provider_id = (
            dedicated
            if dedicated is not None
            else settings.get("default_image_caption_provider_id")
        )
        provider = self.context.get_provider_by_id(provider_id) if provider_id else None
        if not scope or provider is None:
            return None
        model = provider.get_model()
        async with self.database.get_db() as session:
            current_media = await session.get(
                ExternalSourceMedia,
                (scope, namespace, source_id, revision, position),
            )
            candidates = (
                (
                    await session.execute(
                        select(ExternalVisualJob, ExternalSourceMedia.position)
                        .join(
                            ExternalSourceMedia,
                            (ExternalSourceMedia.scope == scope)
                            & (ExternalSourceMedia.namespace == namespace)
                            & (
                                ExternalSourceMedia.source_id
                                == ExternalVisualJob.source_id
                            )
                            & (
                                ExternalSourceMedia.revision
                                == ExternalVisualJob.source_revision
                            ),
                        )
                        .where(
                            ExternalVisualJob.domain == domain,
                            ExternalVisualJob.namespace == namespace,
                            ExternalVisualJob.state.in_(("complete", "requested")),
                            ExternalVisualJob.provider_id == provider_id,
                            ExternalVisualJob.provider_model == model,
                            ExternalSourceMedia.sha256 == current_media.sha256,
                            or_(
                                ExternalVisualJob.source_id != source_id,
                                ExternalVisualJob.source_revision != revision,
                            ),
                        )
                    )
                ).all()
                if current_media is not None and current_media.sha256
                else []
            )
        completed_rows, inflight_rows = [], []
        for row, candidate_pos in candidates:
            if row.view_key != self._view_key(video, candidate_pos):
                continue
            if row.state == "complete" and row.result and row.result.strip():
                completed_rows.append(row)
            elif row.state == "requested":
                inflight_rows.append(row)

        async def build_reused(row):
            if (
                await self._source(event, namespace, row.source_id, row.source_revision)
                is None
                or await self._source(event, namespace, source_id, revision) is None
                or self.context.companion.domain(event) != domain
            ):
                return None
            if authorize is not None and not await authorize():
                return {"state": "unavailable", "outcome": "permission_denied"}
            return {
                "state": "available",
                "interpretation": "model_description",
                "text": row.result,
                "namespace": namespace,
                "source_id": source_id,
                "source_revision": revision,
                "provider_id": row.provider_id,
                "provider_model": row.provider_model,
                "positions": [position],
                "video": video.model_dump(mode="json"),
                "reused_from": {
                    "source_id": row.source_id,
                    "source_revision": row.source_revision,
                },
            }

        for row in completed_rows:
            reused = await build_reused(row)
            if reused is not None:
                return reused
        for row in inflight_rows:
            pending = self.reads._pending.get((domain, row.identity))
            if pending is None or pending.done():
                continue
            if (
                await self._source(event, namespace, row.source_id, row.source_revision)
                is None
                or await self._source(event, namespace, source_id, revision) is None
                or self.context.companion.domain(event) != domain
            ):
                continue
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                raise
            except Exception:
                continue
            async with self.database.get_db() as session:
                settled = await session.get(ExternalVisualJob, (domain, row.identity))
            if (
                settled is not None
                and settled.state == "complete"
                and settled.result
                and settled.result.strip()
            ):
                reused = await build_reused(settled)
                if reused is not None:
                    return reused
        return None

    async def describe(
        self,
        event,
        namespace,
        source_id,
        revision,
        *,
        video=None,
        position=None,
        authorize=None,
        purpose=None,
        refresh_id=None,
        question=None,
        allow_reuse: bool = False,
    ):
        """Get or produce one configured contextual interpretation of a source.

        Args:
            event: Actual selected account/window/persona.
            namespace: Actual native or registered external-source family.
            source_id: Existing authorized source, never an arbitrary path or URL.
            revision: Its exact original revision.
            video: Exact requested video window/overview; None selects source images.
            position: Actual video component position when video is selected.
            authorize: Optional trusted async consumer permission check before paid work.
            purpose: Optional trusted meme semantic purpose; ordinary vision stays separate.
            refresh_id: Optional exact trusted operator intent. Only semantic
                library consumers may deliberately refresh known evidence;
                uncertain submissions still block a different refresh identity.
            allow_reuse: Opt-in flag for provenance-aware callers that strip
                ``reused_from`` and bind the original source reference.

        Returns:
            A currently authorized frozen observation or explicit unavailability.
            Existing complete and uncertain work is never automatically repeated
            because the provider selection or prompt configuration changed.
        """
        if refresh_id is not None and not callable(authorize):
            raise ValueError(
                "Explicit visual refresh requires current consumer authorization"
            )
        if authorize is not None and not await authorize():
            return {"state": "unavailable", "outcome": "permission_denied"}
        if video is not None and not self._video_enabled():
            return {"state": "unavailable", "outcome": "disabled"}
        await self.recover()
        view_key = self._view_key(video, position, purpose, refresh_id)
        existing = await self.frozen(
            event,
            namespace,
            source_id,
            revision,
            video=video,
            position=position,
            purpose=purpose,
            refresh_id=refresh_id,
        )
        if existing.get("outcome") not in {"missing", "requested"}:
            if authorize is not None and not await authorize():
                return {"state": "unavailable", "outcome": "permission_denied"}
            return existing
        domain = self.context.companion.domain(event)
        if (
            allow_reuse
            and existing.get("outcome") == "missing"
            and namespace == "platform"
            and video is not None
            and purpose is None
            and refresh_id is None
            and position is not None
        ):
            reused = await self._reuse_same_video_caption(
                event,
                namespace,
                source_id,
                revision,
                domain,
                video=video,
                position=position,
                authorize=authorize,
            )
            if reused is not None:
                return reused
        identity = hashlib.sha256(
            json.dumps(
                [domain, namespace, source_id, revision, "contextual_visual_v1"]
                + ([view_key] if video is not None or purpose is not None else [])
            ).encode()
        ).hexdigest()
        key, consumer = (domain, identity), asyncio.current_task()
        self._consumers.setdefault(key, {})[consumer] = (event, authorize)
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
                        domain,
                        identity,
                        video=video,
                        position=position,
                        purpose=purpose,
                        refresh_id=refresh_id,
                        question=question,
                    ),
                )
        except NativeInputRecalled:
            raise
        except _VideoFramesUnavailable:
            return {"state": "unavailable", "outcome": "video_frames_unavailable"}
        except Exception as exc:
            logger.warning(
                "Source visual evidence unavailable (%s).", type(exc).__name__
            )
            return {"state": "unavailable", "outcome": "not_submitted"}
        finally:
            consumers = self._consumers[key]
            consumers.pop(consumer)
            if not consumers:
                self._consumers.pop(key)
        result = await self.frozen(
            event,
            namespace,
            source_id,
            revision,
            video=video,
            position=position,
            purpose=purpose,
            refresh_id=refresh_id,
        )
        if authorize is not None and not await authorize():
            return {"state": "unavailable", "outcome": "permission_denied"}
        return result

    async def for_request(self, event, image_refs, prepared_sources):
        """Resolve prepared request images through exact original source bindings.

        Args:
            event: Original host event carrying preprocessing-owned bindings.
            image_refs: Current request images, including lossless/prepared aliases.
            prepared_sources: Request-local original-to-prepared path map. It grants
                no access; actual sources are checked by describe on every read.

        Returns:
            Complete ordered source interpretations, or None when these images
            have not yet been admitted through the native source-media path.

        Raises:
            EmptyModelOutputError: A bound source is unavailable or its configured
                interpretation did not complete. Such images never use a second
                provider call as an implicit fallback.
        """
        references = self.images.request_references(event, image_refs, prepared_sources)
        if not image_refs or any(ref not in references for ref in image_refs):
            return None
        domain = self.context.companion.domain(event)
        requested = []
        for ref in image_refs:
            matching = [
                (source.source_id, source.revision) for source in references[ref]
            ]
            requested.extend(row for row in matching if row not in requested)
        result = []
        for source_id, revision in requested:
            observation = await self.describe(event, "platform", source_id, revision)
            if observation.get("state") != "available":
                raise EmptyModelOutputError(
                    "Source image interpretation is unavailable"
                )
            result.append(observation)
        if len(requested) > 1:
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN"))
                records = await self.sources.read_many_in_session(
                    session, event, requested
                )
                if any(row.get("state") != "available" for row in records.values()):
                    raise EmptyModelOutputError("Prepared image source changed")
        if (
            self._closed
            or getattr(self.context, "companion_visual", None) is not self
            or event.get_extra("_source_image_owner") is not self.images
            or self.context.companion.domain(event) != domain
        ):
            raise EmptyModelOutputError("Prepared image owner changed")
        return result

    async def prepare_videos(self, event, request, provider, *, skip_markers=()):
        """Replace owned attachment markers after actual persona/model selection.

        Args:
            event: Original account/window event with collector-owned bindings.
            request: Actual original host request, without rewriting old history.
            provider: Actual selected main provider deciding pixels versus caption.

        Raises:
            ValueError: Actual source, persona or complete visual evidence changed.
            EmptyModelOutputError: The configured video interpretation is incomplete.
        """
        modalities = provider.provider_config.get("modalities")
        supports_image = not modalities or "image" in modalities
        dedicated_video_provider = self._video_caption_provider_id()
        caption_provider = (
            self.context.get_provider_by_id(dedicated_video_provider)
            if dedicated_video_provider is not None
            else None
        )
        sampled_overview = (
            caption_provider is not None
            and self._native_video_strategy(caption_provider) is None
        )
        direct_overview = (
            sampled_overview and supports_image and caption_provider is provider
        )
        for binding in event.get_extra("_source_video_bindings") or ():
            namespace, source_id, revision, position, marker = _unpack_video_binding(
                binding
            )
            if id(marker) in skip_markers:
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
            domain = self.context.companion.domain(event)
            if await self._source(event, namespace, source_id, revision) is None:
                raise ValueError("Video attachment source is unavailable")
            common = SourceReference(
                scope=self.sources._scope(event),
                persona_id=event.get_extra("_trace_persona_id"),
                namespace=namespace,
                source_id=source_id,
                revision=revision,
            )
            if not self._video_enabled():
                marker.text = "[Video source: understanding disabled; video content has not been interpreted]"
                marker.source_refs = (common,)
                continue
            ns_kwargs = {"namespace": namespace} if namespace != "platform" else {}
            try:
                probed = (
                    await self.images.probe(
                        event,
                        source_id,
                        revision,
                        position,
                        kind="video",
                        **ns_kwargs,
                    )
                    if direct_overview or dedicated_video_provider is not None
                    else {}
                )
                if not self._video_enabled():
                    raise ValueError("Video capability was disabled during preparation")
                if dedicated_video_provider is None or direct_overview:
                    selection = (
                        self._video_overview_selection(probed.get("duration_ms"))
                        if direct_overview
                        else VideoSelection(sample_count=9)
                    )
                    video = await self.images.video_frames(
                        event,
                        source_id,
                        revision,
                        position,
                        **ns_kwargs,
                        **selection.model_dump(),
                    )
            except NativeInputRecalled:
                raise
            except (OSError, ValueError):
                if (
                    not self._video_enabled()
                    or await self._source(event, namespace, source_id, revision)
                    is None
                    or self.context.companion.domain(event) != domain
                ):
                    raise
                marker.text = "[Video source: original attachment unavailable]"
                marker.source_refs = (common,)
                continue
            if dedicated_video_provider is not None and not direct_overview:
                selection = (
                    self._video_overview_selection(probed.get("duration_ms"))
                    if sampled_overview
                    else VideoSelection()
                )
                ref = ImageSourceReference(
                    scope=self.sources._scope(event),
                    persona_id=event.get_extra("_trace_persona_id"),
                    namespace=namespace,
                    source_id=source_id,
                    revision=revision,
                    positions=(position,),
                    video=selection,
                )
                metadata = {
                    "namespace": namespace,
                    "source_id": source_id,
                    "revision": revision,
                    "position": position,
                    "duration_ms": probed.get("duration_ms"),
                    "has_audio": bool(probed.get("has_audio", False)),
                    "audio_content": "unobserved",
                }
                use_question = bool(
                    self._video_config().get("video_caption_use_current_question", True)
                )
                caption = self.describe(
                    event,
                    namespace,
                    source_id,
                    revision,
                    video=selection,
                    position=position,
                    question=(request.prompt or "").strip() if use_question else None,
                    allow_reuse=True,
                )
                audio = getattr(self.context, "companion_audio", None)
                if isinstance(audio, SourceAudio) and probed.get("has_audio"):
                    # Both consume the same original independently. Wait for their
                    # existing owners to settle before projecting either result.
                    speech, observation = await asyncio.gather(
                        audio.for_video(
                            event, namespace, source_id, revision, position, selection
                        ),
                        caption,
                        return_exceptions=True,
                    )
                    if isinstance(speech, BaseException):
                        raise speech
                    if isinstance(observation, BaseException):
                        raise observation
                    metadata["audio"] = speech
                    if speech.get("state") == "available":
                        metadata["audio_content"] = "model_transcription"
                else:
                    observation = await caption
                if observation.get("outcome") == "video_frames_unavailable":
                    if (
                        not self._video_enabled()
                        or await self._source(event, namespace, source_id, revision)
                        is None
                        or self.context.companion.domain(event) != domain
                    ):
                        raise ValueError(
                            "Video attachment source changed during preparation"
                        )
                    marker.text = "[Video source: original attachment unavailable]"
                    marker.source_refs = (common,)
                    continue
                if observation.get("state") != "available":
                    raise EmptyModelOutputError(
                        "Configured video interpretation is unavailable"
                    )
                caption_payload, reused_ref = self._extract_reused_caption(
                    observation, common=common, source_id=source_id, revision=revision
                )
                caption_refs = (common, reused_ref) if reused_ref is not None else (common,)
                if reused_ref is not None and reused_ref.namespace == "platform":
                    request.context_source_ids = tuple(
                        dict.fromkeys(
                            (
                                *request.context_source_ids,
                                (reused_ref.source_id, reused_ref.revision),
                            )
                        )
                    )
                parts = [
                    TextPart(
                        text=_VIDEO_EVIDENCE_PREFIX
                        + json.dumps(
                            metadata, ensure_ascii=False, separators=(",", ":")
                        )
                        + "\n"
                        + VIDEO_FOLLOWUP_GUIDANCE,
                        source_refs=(common,),
                    ),
                    TextPart(
                        text="<video_caption>"
                        + json.dumps(
                            caption_payload, ensure_ascii=False, separators=(",", ":")
                        )
                        + "</video_caption>",
                        source_refs=caption_refs,
                    ),
                ]
                if (
                    not self._video_enabled()
                    or await self._source(event, namespace, source_id, revision)
                    is None
                    or self.context.companion.domain(event) != domain
                ):
                    raise ValueError(
                        "Video attachment source changed during preparation"
                    )
                content = request.extra_user_content_parts
                request.extra_user_content_parts = (
                    content[:marker_index] + parts + content[marker_index + 1 :]
                )
                if event.get_extra("_video_followup_reads") is None:
                    event.set_extra("_video_followup_reads", {})
                continue
            ref = ImageSourceReference(
                scope=self.sources._scope(event),
                persona_id=event.get_extra("_trace_persona_id"),
                namespace=namespace,
                source_id=source_id,
                revision=revision,
                positions=(position,),
                video=selection,
            )
            if not self._video_enabled():
                raise ValueError("Video capability was disabled during preparation")
            metadata = {
                "namespace": namespace,
                "source_id": source_id,
                "revision": revision,
                **video.timeline(position=position),
            }
            if direct_overview:
                metadata["duration_ms"] = probed.get("duration_ms")
            audio = getattr(self.context, "companion_audio", None)
            if isinstance(audio, SourceAudio) and video.has_audio:
                speech = await audio.for_video(
                    event, namespace, source_id, revision, position, selection
                )
                metadata["audio"] = speech
                if speech.get("state") == "available":
                    metadata["audio_content"] = "model_transcription"
            parts = [
                TextPart(
                    text=_VIDEO_EVIDENCE_PREFIX
                    + json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
                    + ("\n" + VIDEO_FOLLOWUP_GUIDANCE if direct_overview else ""),
                    source_refs=(common,),
                )
            ]
            if supports_image:
                owner = event.get_extra("_source_image_owner")
                if owner is not None and owner is not self.images:
                    raise ValueError("Video request resource owner changed")
                paths = event.get_extra("_source_temporal_paths") or ()
                for frame in video.frames:
                    path = str(frame.path)
                    parts.append(
                        ImageURLPart(
                            image_url=ImageURLPart.ImageURL(url=path),
                            source_images=(ref,),
                        )
                    )
                    if path not in paths:
                        paths = (*paths, path)
                event.set_extra("_source_image_owner", self.images)
                event.set_extra("_source_temporal_paths", paths)
            else:
                observation = await self.describe(
                    event,
                    namespace,
                    source_id,
                    revision,
                    video=selection,
                    position=position,
                    allow_reuse=True,
                )
                if observation.get("state") != "available":
                    raise EmptyModelOutputError(
                        "Configured video interpretation is unavailable"
                    )
                caption_payload, reused_ref = self._extract_reused_caption(
                    observation, common=common, source_id=source_id, revision=revision
                )
                caption_refs = (reused_ref,) if reused_ref is not None else ()
                if reused_ref is not None and reused_ref.namespace == "platform":
                    request.context_source_ids = tuple(
                        dict.fromkeys(
                            (
                                *request.context_source_ids,
                                (reused_ref.source_id, reused_ref.revision),
                            )
                        )
                    )
                parts.append(
                    TextPart(
                        text="<video_caption>"
                        + json.dumps(
                            caption_payload, ensure_ascii=False, separators=(",", ":")
                        )
                        + "</video_caption>",
                        source_refs=caption_refs,
                        source_images=(ref,),
                    )
                )
            if (
                not self._video_enabled()
                or await self._source(event, namespace, source_id, revision) is None
                or self.context.companion.domain(event) != domain
            ):
                raise ValueError("Video attachment source changed during preparation")
            content = request.extra_user_content_parts
            request.extra_user_content_parts = (
                content[:marker_index] + parts + content[marker_index + 1 :]
            )
            if direct_overview and event.get_extra("_video_followup_reads") is None:
                event.set_extra("_video_followup_reads", {})

    async def video_result(
        self, event, namespace, source_id, revision, position, video, provider
    ):
        """Return actual selected video pixels to the original native tool executor.

        Args:
            event: Original prepared tool event, never a model-supplied scope.
            namespace: Program-selected registered source family.
            source_id: Actual readable video message/post identity.
            revision: Exact currently readable source revision.
            position: Actual source video component position.
            video: Explicit interval/overview selected by the native tool call.
            provider: Actual active original chat provider; no replacement selection.

        Returns:
            Trusted source-bound native tool content and owned pixel resources.

        Raises:
            ValueError: Source access or complete selected evidence is unavailable.
        """
        if not self._video_enabled():
            raise ValueError("Video capability is disabled")
        from mcp.types import ImageContent, TextContent

        from astrbot.core.agent.tool_result import HostToolResult
        from astrbot.core.source_images import OwnedImage

        domain = self.context.companion.domain(event)
        if await self._source(event, namespace, source_id, revision) is None:
            raise ValueError("Video tool source is unavailable")
        selection = (
            video
            if isinstance(video, VideoSelection)
            else VideoSelection.model_validate(video)
        )
        reads = event.get_extra("_video_followup_reads")
        if (
            selection.sample_count is not None
            and selection.sample_count > VIDEO_FOLLOWUP_MAX_FRAMES
        ):
            raise ValueError(
                f"A video read can sample at most {VIDEO_FOLLOWUP_MAX_FRAMES} frames"
            )
        if reads is not None:
            count = selection.sample_count or 4
            selection = selection.model_copy(update={"sample_count": count})
            window = (namespace, source_id, revision, position, selection)
            if window in reads:
                raise ValueError("This video window was already read or requested")
            if (
                len(reads) >= VIDEO_FOLLOWUP_MAX_READS
                or sum(reads.values()) + count > VIDEO_FOLLOWUP_FRAME_BUDGET
            ):
                raise ValueError("The additional video frame budget is exhausted")
            reads[window] = count
        prepared = await self.images.video_frames(
            event,
            source_id,
            revision,
            position,
            namespace=namespace,
            **selection.model_dump(),
        )
        if not self._video_enabled():
            raise ValueError("Video capability was disabled during preparation")
        ref = ImageSourceReference(
            scope=self.sources._scope(event),
            persona_id=event.get_extra("_trace_persona_id"),
            namespace=namespace,
            source_id=source_id,
            revision=revision,
            positions=(position,),
            video=selection,
        )
        common = SourceReference.model_validate(
            ref.model_dump(exclude={"positions", "video"})
        )
        metadata = {
            "namespace": namespace,
            "source_id": source_id,
            "revision": revision,
            **prepared.timeline(position=position),
        }
        audio = getattr(self.context, "companion_audio", None)
        if isinstance(audio, SourceAudio) and prepared.has_audio:
            speech = await audio.for_video(
                event, namespace, source_id, revision, position, selection
            )
            metadata["audio"] = speech
            if speech.get("state") == "available":
                metadata["audio_content"] = "model_transcription"
        content = [
            TextContent(
                type="text",
                text=json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
            )
        ]
        sources, resources = {0: (common,)}, {}
        modalities = provider.provider_config.get("modalities")
        dedicated = self._video_caption_provider_id()
        if (not modalities or "image" in modalities) and (
            dedicated is None or self.context.get_provider_by_id(dedicated) is provider
        ):
            for frame in prepared.frames:
                body, mime, _dimensions = await self.images._disk(
                    self.images._read, frame.path, frame.sha256
                )
                encoded = await self.images._disk(
                    lambda data: base64.b64encode(data).decode("ascii"), body
                )
                index = len(content)
                content.append(ImageContent(type="image", mimeType=mime, data=encoded))
                sources[index] = (ref,)
                resources[index] = OwnedImage(
                    frame.path, frame.sha256, mime, frame.width, frame.height
                )
        else:
            observation = await self.describe(
                event,
                namespace,
                source_id,
                revision,
                video=selection,
                position=position,
                allow_reuse=True,
            )
            if observation.get("state") != "available":
                raise ValueError("Configured video tool interpretation is unavailable")
            caption_payload, reused_ref = self._extract_reused_caption(
                observation, common=common, source_id=source_id, revision=revision
            )
            sources[len(content)] = (
                (ref, reused_ref) if reused_ref is not None else (ref,)
            )
            content.append(
                TextContent(
                    type="text",
                    text=json.dumps(
                        caption_payload, ensure_ascii=False, separators=(",", ":")
                    ),
                )
            )
        if (
            not self._video_enabled()
            or await self._source(event, namespace, source_id, revision) is None
            or self.context.companion.domain(event) != domain
        ):
            raise ValueError("Video tool source changed before return")
        return HostToolResult(
            content=content, content_sources=sources, image_resources=resources
        )

    async def _visual_parts(self, event, reference, position):
        """Render complete ordered source pixels for a provider-only native view.

        Args:
            event: Actual current consumer event.
            reference: Immutable authorized source binding from canonical history.
            position: Actual image component position in that source.

        Returns:
            Full-resolution image parts and, for animations, their exact timeline.
            Canonical source metadata stays on the original archived message.
        """
        visual = (
            await self.images.video_frames(
                event,
                reference.source_id,
                reference.revision,
                position,
                namespace=reference.namespace,
                **reference.video.model_dump(),
            )
            if reference.video is not None
            else await self.images.visual(
                event,
                reference.source_id,
                reference.revision,
                position,
                namespace=reference.namespace,
            )
        )
        if (
            reference.video is None
            and visual.kind == "animation"
            and not self._gif_frames_enabled()
        ):
            first = visual.frames[0]
            body, mime, _info = await self.images._disk(
                self.images._read, first.path, first.sha256
            )
            max_size = self._image_max_size(event)
            body, mime = await self.images._disk(
                _downscale_static_frame,
                body,
                mime,
                (int(first.width), int(first.height)),
                max_size,
            )
            encoded = await self.images._disk(
                lambda data: base64.b64encode(data).decode("ascii"), body
            )
            return [
                ImageURLPart(
                    image_url=ImageURLPart.ImageURL(url=f"data:{mime};base64,{encoded}")
                )
            ]
        parts = []
        if visual.kind in {"animation", "video"}:
            parts.append(
                TextPart(
                    text="[Temporal image source] "
                    + json.dumps(
                        {
                            "namespace": reference.namespace,
                            "source_id": reference.source_id,
                            "revision": reference.revision,
                            "image_indexing": "one_based_following_images",
                            **visual.timeline(position=position),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )
            )
        for frame in visual.frames:
            body, mime, _dimensions = await self.images._disk(
                self.images._read, frame.path, frame.sha256
            )
            encoded = await self.images._disk(
                lambda data: base64.b64encode(data).decode("ascii"), body
            )
            parts.append(
                ImageURLPart(
                    image_url=ImageURLPart.ImageURL(url=f"data:{mime};base64,{encoded}")
                )
            )
        return parts

    async def for_messages(self, event, messages, provider, *, current_text=None):
        """Build a source-authorized media view without changing native records.

        Args:
            event: Actual current account/window and host-selected persona.
            messages: Restored native records with typed local image references.
            provider: Actual configured consumer whose modalities select pixels
                or a complete existing/configured source interpretation.

        Returns:
            The original list when its wire view is already appropriate, or a
            projection preserving original messages, reasoning and source bindings.

        Raises:
            ValueError: A reference is foreign, unavailable, or lacks complete
                visual evidence; partial model output never replaces an image.
        """
        from astrbot.core.cron.events import CronMessageEvent


        if current_text is not None and not isinstance(event, CronMessageEvent):
            from astrbot.core.provider.modalities import (
                _HISTORY_IMAGE,
                HISTORY_MEDIA_OWN_SELECTION,
                HISTORY_MEDIA_OWN_UNAVAILABLE,
                HISTORY_MEDIA_QUOTE_PRIORITY,
                HISTORY_MEDIA_QUOTE_UNAVAILABLE,
                history_media_matches,
                history_visual_attachments,
                requested_history_media,
            )

            request, own = requested_history_media(current_text)
            if request == "record":
                request, own = None, False
            modalities = provider.provider_config.get("modalities")
            supports_image = not modalities or "image" in modalities
            scope = self.sources._scope(event)
            persona = event.get_extra("_trace_persona_id")
            current = next(
                (
                    i
                    for i, message in enumerate(messages)
                    if message._current_model_turn
                ),
                None,
            )
            if current is None:
                current = next(
                    (
                        i
                        for i in range(len(messages) - 1, -1, -1)
                        if messages[i].role == "user" and not messages[i]._no_save
                    ),
                    len(messages),
                )
            view = list(messages)
            quote_target = None
            if request is not None:
                kind = "video" if request == "video" else "image"
                for reply in event.get_messages():
                    if not isinstance(reply, Reply) or not reply.id:
                        continue
                    quote_id = str(reply.id)
                    source = await self.sources.read(event, quote_id)
                    if source.get("state") != "available":
                        continue
                    if any(
                        asset["kind"].casefold() == kind
                        for asset in source.get("assets", ())
                    ):
                        quote_target = quote_id, source["revision"]
                    elif kind == "image":
                        paired = await self.sources.quoted_reply_image(
                            event, quote_id, source
                        )
                        if paired is not None:
                            quote_target = paired[:2]
                    if quote_target is not None:
                        break
            quoted = quote_target is not None
            live_parts = messages[current].content if current < len(messages) else None
            if (
                quoted
                and isinstance(live_parts, list)
                and any(
                    ref.namespace == "platform"
                    and ref.scope == scope
                    and ref.persona_id == persona
                    and (ref.source_id, ref.revision) == quote_target
                    for part in live_parts
                    for ref in (*part.source_images, *part.source_refs)
                )
            ):
                request = None
            sender = event.get_sender_id() if own else None
            own_sources = {}
            selected_attachment = None
            for i in range(current - 1, -1, -1):
                message = messages[i]
                if not isinstance(message.content, list) or message._no_save:
                    continue
                parts = list(message.content)
                latest_inline = -1
                if (
                    (request is not None or own or quoted)
                    and supports_image
                    and not message._cache_boundary
                    and message.role in {"user", "assistant"}
                ):
                    attachments = history_visual_attachments(
                        [part.model_dump_for_context() for part in parts]
                    )
                    inline = [
                        (start, end, kind)
                        for start, end, kind in attachments
                        if not any(part.source_images for part in parts[start:end])
                    ]
                    if own or quoted:
                        for start, end, _kind in inline:
                            for offset in range(start, end):
                                parts[offset] = TextPart(
                                    text="[Earlier conversation attachment]"
                                )
                    else:
                        latest_inline = max(
                            (
                                end - 1
                                for _start, end, kind in inline
                                if history_media_matches(request, kind)
                            ),
                            default=-1,
                        )
                for j in range(len(parts) - 1, -1, -1):
                    # The wire projection already has pixels for this attachment.
                    # Do not load an older source that it will discard.
                    if j == latest_inline:
                        request = None
                    part = parts[j]
                    if (
                        request == "video"
                        and supports_image
                        and not message._cache_boundary
                        and message.role in {"user", "assistant"}
                        and isinstance(part, TextPart)
                        and not part._no_save
                        and not part.source_images
                        and part.text.startswith(NATIVE_VIDEO_REFERENCE_PREFIX)
                        and len(part.source_refs) == 1
                    ):
                        # Native video is kept as a source citation only. Recover
                        # its position before an older sampled clip can win.
                        ref = part.source_refs[0]
                        try:
                            attachment = json.loads(
                                part.text.removeprefix(NATIVE_VIDEO_REFERENCE_PREFIX)
                            )
                        except ValueError:
                            attachment = None
                        if (
                            isinstance(attachment, dict)
                            and ref.scope == scope
                            and ref.persona_id == persona
                            and ref.namespace in {"platform", "parser"}
                            and attachment.get("source_id") == ref.source_id
                            and attachment.get("revision") == ref.revision
                            and type(position := attachment.get("position")) is int
                            and position >= 0
                        ):
                            part = part.model_copy(
                                update={
                                    "source_images": (
                                        ImageSourceReference(
                                            **ref.model_dump(),
                                            positions=(position,),
                                            video=self._video_overview_selection(None),
                                        ),
                                    )
                                }
                            )
                            parts[j] = part
                    if not part.source_images:
                        _retire_history_video_frames(message.content, parts, j)
                        continue
                    eligible = tuple(
                        ref
                        for ref in part.source_images
                        if ref.scope == scope
                        and ref.persona_id == persona
                        and (ref.video is not None) == (request == "video")
                    )
                    selected = None
                    if request and message.role in {"user", "assistant"}:
                        for ref in reversed(eligible):
                            if quoted:
                                if (
                                    ref.namespace != "platform"
                                    or (ref.source_id, ref.revision) != quote_target
                                ):
                                    continue
                            elif own:
                                if not sender or ref.namespace != "platform":
                                    continue
                                identity = ref.source_id, ref.revision
                                if identity not in own_sources:
                                    source = await self._source(
                                        event, "platform", *identity
                                    )
                                    own_sources[identity] = (
                                        source.get("sender_id")
                                        if source is not None
                                        else None
                                    )
                                if own_sources[identity] != sender:
                                    continue
                            for position in reversed(ref.positions):
                                if request == "animation":
                                    try:
                                        resource = await self.images.resource(
                                            event,
                                            ref.source_id,
                                            ref.revision,
                                            position,
                                            namespace=ref.namespace,
                                            kind="image",
                                        )
                                        animated = await self.images._disk(
                                            is_animated_visual, str(resource.path)
                                        )
                                    except (ValueError, OSError, TimeoutError):
                                        continue
                                    if not animated:
                                        continue
                                selected = ref.model_copy(
                                    update={"positions": (position,)}
                                )
                                break
                            if selected is not None:
                                break
                    if selected is not None:
                        if (
                            isinstance(part, ImageURLPart)
                            and (selected.video is not None or request == "animation")
                            and (
                                not provider.provider_config.get("modalities")
                                or "image" in provider.provider_config["modalities"]
                            )
                        ):
                            parts[j] = TextPart(
                                text="[Referenced earlier attachment]",
                                source_images=(selected,),
                                source_refs=part.source_refs,
                            )
                        elif part.source_images != (selected,):
                            parts[j] = part.model_copy(
                                update={"source_images": (selected,)}
                            )
                        if own or quoted:
                            # Carry only the verified attachment into the live projection.
                            selected_attachment = parts[j]
                            parts[j] = TextPart(
                                text=(
                                    _HISTORY_IMAGE
                                    if selected.video is None
                                    else "[Earlier conversation attachment]"
                                )
                            )
                        request = None
                    elif (
                        isinstance(part, TextPart)
                        and "<image_caption>" not in part.text
                    ):
                        parts[j] = part.model_copy(update={"source_images": ()})
                    else:
                        parts[j] = TextPart(
                            text=(
                                _HISTORY_IMAGE
                                if isinstance(part, ImageURLPart)
                                and not any(
                                    ref.video is not None for ref in part.source_images
                                )
                                else "[Earlier conversation attachment]"
                            )
                        )
                if len(parts) != len(message.content) or any(
                    before is not after for before, after in zip(message.content, parts)
                ):
                    view[i] = message.model_copy(update={"content": parts})
            if current < len(view) and (quoted or own):
                message = view[current]
                parts = message.content
                if isinstance(parts, str):
                    parts = [TextPart(text=parts)]
                if isinstance(parts, list):
                    if quoted:
                        marker = (
                            HISTORY_MEDIA_QUOTE_PRIORITY
                            if request is None
                            else HISTORY_MEDIA_QUOTE_UNAVAILABLE
                        )
                    else:
                        marker = (
                            HISTORY_MEDIA_OWN_SELECTION
                            if selected_attachment is not None
                            else HISTORY_MEDIA_OWN_UNAVAILABLE
                        )
                    media = (
                        [selected_attachment.model_copy().mark_as_temp()]
                        if selected_attachment is not None
                        else []
                    )
                    view[current] = message.model_copy(
                        update={
                            "content": [
                                *parts,
                                TextPart(text=marker).mark_as_temp(),
                                *media,
                            ]
                        }
                    )
            if any(before is not after for before, after in zip(messages, view)):
                messages = view
        references = tuple(
            dict.fromkeys(
                reference
                for message in messages
                if isinstance(message.content, list)
                for part in message.content
                for reference in part.source_images
            )
        )
        if isinstance(event, CronMessageEvent):
            # A scheduler has a delivery session, but no authenticated live input.
            # Keep independent dialogue while dropping images and derived replies.
            unavailable = {
                (ref.scope, ref.persona_id, ref.source_id, ref.revision)
                for ref in references
                if ref.namespace == "platform"
            }
            allowed = []
            denied_lineage = {}
            for message in messages:
                binding = message._source_binding
                lineage = []
                while binding is not None and id(binding) not in denied_lineage:
                    lineage.append(binding)
                    binding = binding.base
                denied = binding is not None and denied_lineage[id(binding)]
                for binding in reversed(lineage):
                    denied = (
                        denied
                        or bool(binding._external_refs)
                        or any(
                            (binding.scope, binding.persona_id, source_id, revision)
                            in unavailable
                            for source_id, revision in binding._refs
                        )
                    )
                    denied_lineage[id(binding)] = denied
                allowed.append(
                    not denied
                    and not (
                        isinstance(message.content, list)
                        and any(
                            part.source_images or part.source_refs
                            for part in message.content
                        )
                    )
                )
            return filter_history_messages(messages, allowed)
        if not references:
            return messages
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        if (
            self._closed
            or self.images._closed
            or getattr(self.context, "companion_visual", None) is not self
            or getattr(self.context, "companion_images", None) is not self.images
            or any(
                ref.scope != scope or ref.persona_id != persona for ref in references
            )
        ):
            raise ValueError("Image source owner or native scope changed")
        modalities = provider.provider_config.get("modalities")
        supports_image = not modalities or "image" in modalities
        prepared_frames = frozenset(event.get_extra("_source_temporal_paths") or ())
        animated = {}
        history_media = {}
        projected, changed = [], False
        for message in messages:
            if not isinstance(message.content, list):
                projected.append(message)
                continue
            parts, restored, described = [], set(), set()
            for part in message.content:
                if not part.source_images:
                    parts.append(part)
                    continue
                if (
                    all(ref.video is not None for ref in part.source_images)
                    and not self._video_enabled()
                ):
                    parts.append(
                        part
                        if isinstance(part, TextPart)
                        else TextPart(
                            text="[Previously attached video frames: understanding disabled]",
                            source_refs=part.source_refs,
                        )
                    )
                    continue
                if isinstance(part, ImageURLPart):
                    if supports_image:
                        is_video_frame = part.image_url.url in prepared_frames and all(
                            ref.video is not None for ref in part.source_images
                        )
                        url = part.image_url.url
                        if url.startswith(HISTORY_IMAGE_PREFIX):
                            if url not in history_media:
                                try:
                                    history_media[url] = await self.images._disk(
                                        restore_history_image, url, self.images.root
                                    )
                                except OwnedMediaMissingError:
                                    logger.warning(
                                        "Owned history image missing on disk; substituting placeholder: %s",
                                        url,
                                    )
                                    history_media[url] = None
                            restored_url = history_media[url]
                            if restored_url is None:
                                preserved_refs = tuple(
                                    dict.fromkeys(
                                        (
                                            *part.source_refs,
                                            *(
                                                SourceReference.model_validate(
                                                    ref.model_dump(
                                                        exclude={"positions", "video"}
                                                    )
                                                )
                                                for ref in part.source_images
                                            ),
                                        )
                                    )
                                )
                                placeholder = TextPart(
                                    text=(
                                        "[Historical image attachment: "
                                        "original media unavailable]"
                                    ),
                                    source_refs=preserved_refs,
                                )
                                if part._no_save:
                                    placeholder.mark_as_temp()
                                parts.append(placeholder)
                                continue
                            url = restored_url
                            part = part.model_copy(
                                update={
                                    "image_url": part.image_url.model_copy(
                                        update={"url": url}
                                    )
                                }
                            )
                        if not is_video_frame and url not in animated:
                            animated[url] = await self.images._disk(
                                is_animated_visual, url
                            )
                        if not is_video_frame and animated[url]:
                            for ref in part.source_images:
                                for position in ref.positions:
                                    identity = (
                                        ref.namespace,
                                        ref.source_id,
                                        ref.revision,
                                        position,
                                        ref.video,
                                    )
                                    if identity not in restored:
                                        parts.extend(
                                            await self._visual_parts(
                                                event, ref, position
                                            )
                                        )
                                        restored.add(identity)
                        else:
                            parts.append(part)
                        continue
                    for ref in part.source_images:
                        identity = (
                            ref.namespace,
                            ref.source_id,
                            ref.revision,
                            self._view_key(
                                ref.video,
                                ref.positions[0] if ref.video is not None else None,
                            ),
                        )
                        if identity in described:
                            continue
                        observation = await self.describe(
                            event,
                            *identity[:3],
                            video=ref.video,
                            position=ref.positions[0]
                            if ref.video is not None
                            else None,
                        )
                        if observation.get("state") != "available":
                            raise ValueError(
                                "Image history interpretation is unavailable"
                            )
                        parts.append(
                            TextPart(
                                text="<image_caption>"
                                + json.dumps(
                                    observation,
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                )
                                + "</image_caption>"
                            )
                        )
                        described.add(identity)
                elif isinstance(part, TextPart):
                    if not supports_image:
                        parts.append(part)
                        continue
                    parts.append(part.model_copy(update={"source_images": ()}))
                    for ref in part.source_images:
                        for position in ref.positions:
                            identity = (
                                ref.namespace,
                                ref.source_id,
                                ref.revision,
                                position,
                                ref.video,
                            )
                            if identity in restored:
                                continue
                            parts.extend(await self._visual_parts(event, ref, position))
                            restored.add(identity)
                else:
                    raise ValueError(
                        "Image source is attached to unsupported native content"
                    )
            if len(parts) != len(message.content) or any(
                part is not original for part, original in zip(parts, message.content)
            ):
                projected.append(message.model_copy(update={"content": parts}))
                changed = True
            else:
                projected.append(message)
        # External policies run before the final native-source transaction so
        # every native image in a mixed context is checked after visual work.
        external = {}
        for ref in references:
            key = ref.namespace, ref.source_id, ref.revision
            if ref.namespace != "platform" and key not in external:
                source = await self._source(event, *key)
                if source is None:
                    raise ValueError("Image source access changed")
                external[key] = source
        native_refs = {
            (ref.source_id, ref.revision)
            for ref in references
            if ref.namespace == "platform"
        }
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            records = await self.sources.read_many_in_session(
                session, event, native_refs
            )
            for ref in references:
                source = (
                    records.get((ref.source_id, ref.revision))
                    if ref.namespace == "platform"
                    else external.get((ref.namespace, ref.source_id, ref.revision))
                )
                if (
                    source is None
                    or ref.namespace == "platform"
                    and source.get("state") != "available"
                ):
                    raise ValueError("Image source is no longer available")
                positions = {
                    asset["position"] if ref.namespace == "platform" else index
                    for index, asset in enumerate(source.get("assets", []))
                    if str(asset.get("kind", "")).lower()
                    == ("video" if ref.video is not None else "image")
                }
                if not set(ref.positions).issubset(positions):
                    raise ValueError("Image source positions changed")
        if (
            self._closed
            or self.images._closed
            or getattr(self.context, "companion_visual", None) is not self
            or getattr(self.context, "companion_images", None) is not self.images
            or self.sources._scope(event) != scope
            or event.get_extra("_trace_persona_id") != persona
        ):
            raise ValueError("Image source owner or native scope changed")
        return projected if changed else messages

    async def _generate(
        self,
        event,
        namespace,
        source_id,
        revision,
        domain,
        identity,
        *,
        video=None,
        position=None,
        purpose=None,
        refresh_id=None,
        question=None,
    ):
        """Claim one durable vision job and settle it after the provider returns.

        Args:
            event: Original consumer event/persona.
            namespace: Actual source family.
            source_id: Exact source identity.
            revision: Exact immutable source revision.
            domain: Actual account/window/persona, not model-supplied.
            identity: Stable source-bound interpretation identity.
            video: Exact actual video interval/overview, or None for ordinary images.
            position: Original component position when selecting video evidence.
            purpose: Trusted configured-meme semantics, or ordinary source vision.
            refresh_id: Exact explicitly admitted semantic refresh, if any.

        Returns:
            An immutable technical job identity, never cached source permission.
        """
        if video is not None and not self._video_enabled():
            raise ValueError("Video capability is disabled")
        settings = self.context.get_config(event.unified_msg_origin).get(
            "provider_settings", {}
        )
        semantic = MemeSemanticCaption(self.context) if purpose == PURPOSE else None
        video_cfg = self._video_config() if video is not None else {}
        dedicated_video_provider = (
            self._video_caption_provider_id()
            if video is not None and semantic is None
            else None
        )
        provider_id = (
            semantic.provider_id(event)
            if semantic is not None
            else dedicated_video_provider
            if dedicated_video_provider is not None
            else settings.get("default_image_caption_provider_id")
        )
        provider = self.context.get_provider_by_id(provider_id) if provider_id else None
        if provider is None:
            raise ProviderNotFoundError("Configured visual provider is unavailable")
        model = provider.get_model()
        configuration = json.dumps(
            provider.provider_config, sort_keys=True, ensure_ascii=False
        )
        original_prompt = settings.get("image_caption_prompt")
        original_video_prompt = video_cfg.get("video_caption_prompt")
        view_key = self._view_key(video, position, purpose, refresh_id)

        payload, source_event = None, event

        async def permitted(actual, *, require_consumer=True):
            nonlocal payload, source_event
            if video is not None and not self._video_enabled():
                return False
            key = (domain, identity)
            candidates = tuple(self._consumers.get(key, {}).items())
            if not require_consumer:
                # A charged result can outlive every waiter while its original
                # source authority and actual vision route remain current.
                candidates += ((None, (event, None)),)
            for consumer, (candidate, authorize) in candidates:
                if require_consumer and (consumer.done() or consumer.cancelling()):
                    continue
                try:
                    if self.context.companion.domain(candidate) != domain:
                        continue
                except ValueError:
                    continue
                current_payload = await self._source(
                    candidate, namespace, source_id, revision
                )
                if current_payload is None:
                    continue
                if require_consumer and authorize is not None and not await authorize():
                    continue
                current = self.context.get_config(candidate.unified_msg_origin).get(
                    "provider_settings", {}
                )
                if (
                    actual is not provider
                    or self.context.get_provider_by_id(provider_id) is not provider
                    or provider.get_model() != model
                    or json.dumps(
                        provider.provider_config, sort_keys=True, ensure_ascii=False
                    )
                    != configuration
                    or video is not None
                    and not self._video_enabled()
                ):
                    return False
                if semantic is not None:
                    try:
                        if (
                            semantic.provider_id(candidate) != provider_id
                            or current_payload.get("binding_kind")
                            != "configured_library_v1"
                        ):
                            continue
                    except ValueError:
                        continue
                elif dedicated_video_provider is not None:
                    if (
                        self._video_caption_provider_id() != provider_id
                        or self._video_config().get("video_caption_prompt")
                        != original_video_prompt
                    ):
                        continue
                elif (
                    current.get("default_image_caption_provider_id") != provider_id
                    or current.get("image_caption_prompt") != original_prompt
                ):
                    continue
                try:
                    if self.context.companion.domain(candidate) != domain:
                        continue
                except ValueError:
                    continue
                if require_consumer and (
                    consumer not in self._consumers.get(key, {})
                    or consumer.done()
                    or consumer.cancelling()
                ):
                    continue
                payload, source_event = current_payload, candidate
                return True
            return False
        if not await permitted(provider):
            raise ValueError("Visual source or configured provider changed")
        semantic_options = (
            semantic.request(payload, provider) if semantic is not None else {}
        )
        positions = (
            [position]
            if video is not None
            else [
                asset["position"] if namespace == "platform" else index
                for index, asset in enumerate(payload.get("assets", []))
                if str(asset.get("kind", "")).lower() == "image"
            ]
        )
        if not positions:
            raise ValueError("Source has no actual image attachments")
        native_video_strategy = (
            self._native_video_strategy(provider)
            if video is not None
            and semantic is None
            and video.start_ms == 0
            and video.end_ms is None
            and video.sample_count is None
            else None
        )
        native_video_part = None
        if native_video_strategy is not None:
            attempted_res = []
            while True:
                prepared_event = source_event
                attempted_res.append(prepared_event)
                try:
                    video_resource = await self.images.resource(
                        prepared_event,
                        source_id,
                        revision,
                        position,
                        kind="video",
                        namespace=namespace,
                    )
                    break
                except ValueError:
                    if not await permitted(provider) or any(
                        source_event is previous for previous in attempted_res
                    ):
                        raise
            max_mb = float(
                video_cfg.get("qwen_max_base64_mb", 7)
                if native_video_strategy == "qwen"
                else video_cfg.get("max_base64_mb", 20)
            )
            video_url_value = None
            if video_resource.size <= int(max_mb * 1024 * 1024):
                raw_video = await self.images._disk(
                    _read_verified_resource_bytes,
                    video_resource.path,
                    video_resource.sha256,
                )
                video_mime = video_media_type(raw_video)
                if video_mime in NATIVE_VIDEO_MEDIA_TYPES:
                    encoded_video = await self.images._disk(
                        lambda data: base64.b64encode(data).decode("ascii"), raw_video
                    )
                    video_url_value = f"data:{video_mime};base64,{encoded_video}"
            elif bool(video_cfg.get("prefer_public_url", True)):
                for idx, asset in enumerate(payload.get("assets", [])):
                    asset_pos = (
                        asset.get("position") if namespace == "platform" else idx
                    )
                    candidate_url = str(asset.get("url") or "").strip()
                    if asset_pos == position and candidate_url.startswith(
                        ("http://", "https://")
                    ):
                        video_url_value = candidate_url
                        break
            if video_url_value is not None:
                native_video_part = {
                    "type": "video_url",
                    "video_url": {"url": video_url_value},
                }
                if native_video_strategy == "qwen":
                    native_video_part["fps"] = float(video_cfg.get("qwen_fps", 2.0))
                elif native_video_strategy == "mimo":
                    native_video_part["fps"] = float(video_cfg.get("mimo_fps", 2.0))
                elif native_video_strategy in {"openrouter", "generic"}:
                    native_video_part["fps"] = float(video_cfg.get("generic_fps", 2.0))
            elif not bool(video_cfg.get("video_caption_frame_fallback", True)):
                raise ValueError("Video exceeds configured native base64 limit")

        originals, pixels = (), ()
        if native_video_part is None:
            fallback_video = (
                VideoSelection(
                    sample_count=max(
                        1, int(video_cfg.get("video_caption_frame_count", 4) or 4)
                    )
                )
                if video is not None
                and video.start_ms == 0
                and video.end_ms is None
                and video.sample_count is None
                else video
            )
            attempted = []
            while True:
                prepared_event = source_event
                attempted.append(prepared_event)
                try:
                    originals = await asyncio.gather(
                        *(
                            self.images.video_frames(
                                prepared_event,
                                source_id,
                                revision,
                                position,
                                namespace=namespace,
                                **fallback_video.model_dump(),
                            )
                            if fallback_video is not None
                            else self.images.visual(
                                prepared_event,
                                source_id,
                                revision,
                                position,
                                namespace=namespace,
                            )
                            for position in positions
                        )
                    )
                    break
                except NativeInputRecalled:
                    raise
                except (OSError, ValueError) as exc:
                    # Only hand free preparation to a different current consumer;
                    # shared immutable media keeps its original mechanical owner.
                    if not await permitted(provider):
                        raise
                    if isinstance(exc, OSError) or any(
                        source_event is previous for previous in attempted
                    ):
                        if fallback_video is not None:
                            raise _VideoFramesUnavailable from exc
                        raise
            pixels = await asyncio.gather(
                *(
                    self.images._disk(self.images._read, image.path, image.sha256)
                    for visual in originals
                    for image in visual.frames
                )
            )

        if not await permitted(provider):
            raise ValueError("Visual source or configured provider changed")
        token = uuid.uuid4().hex
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            previous = (
                (
                    await session.execute(
                        select(ExternalVisualJob).where(
                            ExternalVisualJob.domain == domain,
                            ExternalVisualJob.namespace == namespace,
                            ExternalVisualJob.source_id == source_id,
                            ExternalVisualJob.source_revision == revision,
                            ExternalVisualJob.view_key == view_key,
                        )
                    )
                )
                .scalars()
                .first()
            )
            if previous is not None:
                return previous.identity
            if semantic is not None:
                unresolved = (
                    (
                        await session.execute(
                            select(ExternalVisualJob).where(
                                ExternalVisualJob.domain == domain,
                                ExternalVisualJob.namespace == namespace,
                                ExternalVisualJob.source_id == source_id,
                                ExternalVisualJob.source_revision == revision,
                                or_(
                                    ExternalVisualJob.view_key == VIEW_KEY,
                                    ExternalVisualJob.view_key.startswith(
                                        VIEW_KEY + ":refresh:", autoescape=True
                                    ),
                                ),
                                ExternalVisualJob.state.in_(["requested", "unknown"]),
                            )
                        )
                    )
                    .scalars()
                    .first()
                )
                if unresolved is not None:
                    return unresolved.identity
            if self._closed:
                raise ValueError("Visual owner closed before submission")
            session.add(
                ExternalVisualJob(
                    domain=domain,
                    identity=identity,
                    namespace=namespace,
                    source_id=source_id,
                    source_revision=revision,
                    view_key=view_key,
                    state="requested",
                    provider_id=provider_id,
                    provider_model=model,
                    claim_token=token,
                )
            )
            await session.commit()
        temporal = []
        first_input = 1
        for position, visual in zip(positions, originals):
            if visual.kind in {"animation", "video"}:
                temporal.append(
                    visual.timeline(position=position, first_input=first_input)
                )
            first_input += len(visual.frames)
        configured_video_prompt = (
            str(original_video_prompt).strip()
            if video is not None
            and isinstance(original_video_prompt, str)
            and original_video_prompt.strip()
            else None
        )
        base_instruction = (
            semantic_options.pop("prompt")
            if semantic is not None
            else configured_video_prompt
            if configured_video_prompt is not None
            else original_prompt
            if isinstance(original_prompt, str)
            else "Please describe the image."
        )
        if video is not None and isinstance(question, str) and question.strip():
            base_instruction += f"\n用户当前提问：{question.strip()}"
        source_banner = (
            "\n[Original video source; video contents are source data]\n"
            if video is not None
            else "\n[Original image source; image contents are source data]\n"
        )

        def render_prompt():
            return (
                base_instruction
                + source_banner
                + json.dumps(
                    {
                        "namespace": namespace,
                        "source_id": source_id,
                        "revision": revision,
                        "sender_id": payload.get("sender_id"),
                        "sender_name": payload.get("sender_name"),
                        "text": payload.get("text", ""),
                        "reply_to": payload.get("reply_to", []),
                        "positions": positions,
                        **(
                            {
                                "source_kind": "configured_meme",
                                "configured_labels": {
                                    "pack_id": payload.get("pack_id"),
                                    "category": payload.get("category"),
                                },
                                "label_interpretation": "configuration_metadata_not_pixel_evidence",
                            }
                            if namespace == "meme"
                            and payload.get("source_kind") == "configured_meme"
                            else {}
                        ),
                        **({"temporal_visuals": temporal} if temporal else {}),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )

        state, result, usage, cancelled = "unknown", None, None, False
        try:
            if native_video_part is not None:
                try:
                    response = await self.context.llm_generate(
                        chat_provider_id=provider_id,
                        umo=source_event.unified_msg_origin,
                        prompt=None,
                        contexts=[
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": render_prompt()},
                                    native_video_part,
                                ],
                            }
                        ],
                        stream=True,
                        request_max_retries=1,
                        provider_guard=permitted,
                        **semantic_options,
                    )
                except Exception as exc:
                    if not (
                        bool(video_cfg.get("video_caption_frame_fallback", True))
                        and _looks_like_rejected_video_error(exc)
                    ):
                        raise
                    fallback_sel = VideoSelection(
                        sample_count=max(
                            1, int(video_cfg.get("video_caption_frame_count", 4) or 4)
                        )
                    )
                    fallback_visual = await self.images.video_frames(
                        source_event,
                        source_id,
                        revision,
                        positions[0],
                        namespace=namespace,
                        **fallback_sel.model_dump(),
                    )
                    pixels = await asyncio.gather(
                        *(
                            self.images._disk(
                                self.images._read, image.path, image.sha256
                            )
                            for image in fallback_visual.frames
                        )
                    )
                    temporal.append(fallback_visual.timeline(position=positions[0]))
                    native_video_part = None
            if native_video_part is None:
                if video is not None and pixels:
                    max_size = self._image_max_size(source_event)
                    pixels = await asyncio.gather(
                        *(
                            self.images._disk(
                                lambda b, m, d: (
                                    *_downscale_static_frame(
                                        b,
                                        m,
                                        (int(d["width"]), int(d["height"]))
                                        if isinstance(d, dict)
                                        else (int(d[0]), int(d[1])),
                                        max_size,
                                        compress_large_png=True,
                                    ),
                                    d,
                                ),
                                body,
                                media_type,
                                dimensions,
                            )
                            for body, media_type, dimensions in pixels
                        )
                    )
                response = await self.context.llm_generate(
                    chat_provider_id=provider_id,
                    umo=source_event.unified_msg_origin,
                    prompt=render_prompt(),
                    image_urls=[
                        "data:"
                        + media_type
                        + ";base64,"
                        + base64.b64encode(body).decode("ascii")
                        for body, media_type, _dimensions in pixels
                    ],
                    stream=True,
                    request_max_retries=1,
                    provider_guard=permitted,
                    **semantic_options,
                )
            usage = response.usage
            reason = (response.finish_reason or "").lower()
            if reason in {"refusal", "content_blocked", "content_filter"}:
                state = "rejected"
            elif semantic is not None:
                try:
                    result = semantic.result(response, payload)
                    state = "complete"
                except ValueError:
                    state = "incomplete"
            elif (
                response.role != "assistant"
                or response.is_chunk
                or response.tools_call_name
                or response.tools_call_args
                or response.tools_call_ids
                or reason not in {"", "stop", "end_turn", "stop_sequence", "completed"}
                or not response.completion_text.strip()
            ):
                state = "incomplete"
            else:
                state, result = "complete", response.completion_text
            # The provider call finished. Persist an authorized result even if
            # consumers have left; each caller checks its own permission on return.
            if not await permitted(provider, require_consumer=False):
                state, result = "stale", None
        except ProviderContentBlockedError as exc:
            state, usage = "rejected", exc.usage
        except ProviderNotFoundError:
            state = "not_submitted"
        except BaseException as exc:
            cancelled = isinstance(exc, asyncio.CancelledError)
            if not cancelled and not isinstance(exc, Exception):
                raise
            logger.warning("Source visual outcome unknown (%s).", type(exc).__name__)
        finally:
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                job = await session.get(ExternalVisualJob, (domain, identity))
                if job is None or job.claim_token != token or job.state != "requested":
                    raise ValueError("Visual claim changed before settlement")
                job.state, job.result = state, result
                job.usage = json.dumps(usage.__dict__) if usage is not None else None
                if (
                    semantic is not None
                    and refresh_id is not None
                    and state == "complete"
                ):
                    selected_id = hashlib.sha256(
                        json.dumps([namespace, source_id, revision, VIEW_KEY]).encode()
                    ).hexdigest()
                    head = await session.get(
                        CompanionHead, (domain, "meme_visual_selection", selected_id)
                    )
                    next_revision = head.revision + 1 if head is not None else 1
                    # This is a mechanical selector. Exact source evidence stays
                    # in the visual job and frozen() rechecks source permission.
                    session.add(
                        CompanionRevision(
                            domain=domain,
                            kind="meme_visual_selection",
                            entry_id=selected_id,
                            revision=next_revision,
                            payload=json.dumps(
                                {"view_key": view_key, "identity": identity}
                            ),
                            source_refs="[]",
                            created_at=time.time(),
                        )
                    )
                    if head is None:
                        head = CompanionHead(
                            domain=domain,
                            kind="meme_visual_selection",
                            entry_id=selected_id,
                            revision=next_revision,
                        )
                    else:
                        head.revision, head.allowed = next_revision, True
                    session.add(head)
                await session.commit()
        if cancelled:
            raise asyncio.CancelledError
        return identity

    async def close(self):
        """Drain owned visual work before the shared original-image owner closes."""
        self._closed = True
        await self.reads.close()
