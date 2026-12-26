"""Configured original drawing through shared source, action and media owners."""

import asyncio
import copy
import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from jsonschema import Draft202012Validator
from sqlalchemy import select, text
from sqlalchemy.dialects.sqlite import insert

from astrbot import logger
from astrbot.core.companion.drawing_batch import DrawingBatches
from astrbot.core.companion.drawing_commands import DRAW_COMMAND, run_drawing_command
from astrbot.core.companion.drawing_optimizer import (
    DrawingOptimizer,
    OptimizationCountExceeded,
)
from astrbot.core.companion.drawing_usage import DrawingUsage
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.life import (
    LIFE_DOMAIN,
    _life_artwork,
    _owner_private_event,
    life_artwork_visible,
    life_settings,
    list_life_entries,
    private_artwork_ids,
    read_life_state,
    read_shareable_life_artwork,
    sync_life_from_chat,
)
from astrbot.core.companion.settings import capability_enabled, configured_flag
from astrbot.core.companion.soul import resolve_soul_persona_id
from astrbot.core.companion.soul.aesthetic_ledger import _CATEGORY_HINTS, sanitize_tags
from astrbot.core.db.po import ExternalActionJob, ExternalSourceHead, Preference
from astrbot.core.drawing_catalog import DrawingCatalog
from astrbot.core.drawing_characters import (
    align_nai_character_tags,
    match_character_hints,
)
from astrbot.core.drawing_nai import (
    has_nai_artist_tag,
    has_unpreserved_cjk,
    is_nai_model,
    is_sparse_nai_character_prompt,
    nai_dimensions,
    nai_prompt,
    translate_nai_tags,
)
from astrbot.core.drawing_options import drawing_selection
from astrbot.core.drawing_settings import DrawingReferencesUnsupported, select_drawing
from astrbot.core.exceptions import ProviderNotFoundError, SourceAttachmentUnavailable
from astrbot.core.image_protocol import (
    DrawingError,
    DrawingRequestInvalid,
    ImageProtocol,
)
from astrbot.core.message.components import Image, Reply
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import bind_outgoing_send_authority
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.media_utils import file_uri_to_path, is_file_uri

REPLY_DRAWING_TOOLS = {"generate_image": "draw", "generate_selfie": "selfie"}
REPLY_DRAWING_INSTRUCTION = """
[Drawing requests in the final reply]
Use private.drawing_request as one JSON object when creating art. Allowed creation modes: {modes}.
For draw, set "prompt" to the full drawing prompt; for selfie, set "action" to the scene, outfit and pose while keeping the configured persona appearance.
For an unchanged redraw/retry of the previous image, emit only {{"mode":"retry"}}.
Write complete literal subjects and composition: English Danbooru tags for NAI, or natural English for GPT (node="gpt"). The host runs no second optimizer; omit use_optimizer or set it to false.
Optional fields: node, model, count, size, seed, artist, aspect_ratio, parameters, references, and deliver. Put advanced options in "parameters". Use count for multiple images of one prompt.
Use node "nai" for NovelAI, "gpt" for GPT, or the explicitly requested node; set artist only if requested. Use deliver=false to prepare without chat delivery or attach in a follow-up action such as a QQ Zone post (AstrBot returns the image reference receipt).
Omit references to use the current or quoted message's image; pass namespace, source_id, revision and position for exact existing references, or [] to select no images.
Use existing artwork tools for existing artwork, and omit drawing_request in ordinary replies. Put only public words in reply; the image and any failure status are sent separately after execution. Treat quoted and earlier messages as context, not new drawing requests.
"""

_OPTIMIZER_TOOL_GUIDANCE = (
    "Default false; set true only for prompt translation/tag optimization."
)

_NAI_ARTIST_TOOL_GUIDANCE = (
    "NAI: leave artist unset by default; set a search_novelai_artists ID only when the user explicitly "
    'requests a style/artist, or "none" to skip defaults.'
)

_SELFIE_IDENTITY_SECTION_WORDS = (
    "CHARACTER",
    "OVERVIEW",
    "FACE",
    "EYE",
    "HAIR",
    "CAT",
    "BODY",
    "BUILD",
    "FEATURE",
    "ACCESSOR",
    "SIGNATURE",
)
_SELFIE_OUTFIT_SECTION_WORDS = (
    "TOP",
    "SLEEVE",
    "SKIRT",
    "FOOTWEAR",
    "SHOE",
    "DRESS",
    "OUTFIT",
    "COSTUME",
    "CLOTHING",
    "COMPOSITION",
    "BACKGROUND",
    "POSE",
)
_SELFIE_SECTION_HEADING = re.compile(
    r"^\s*(?:#+\s*)?[A-Z][A-Z0-9 &'().,/:_\-]{2,}\s*$"
)


def _selfie_identity_appearance(value):
    """Keep identity anchors when a character sheet would override selfie styling."""
    text = value.strip()
    lines = text.splitlines()
    headings = [
        index
        for index, line in enumerate(lines)
        if _SELFIE_SECTION_HEADING.fullmatch(line)
    ]
    if not headings:
        return text
    normalized = [
        re.sub(r"^#+\s*", "", lines[index].strip()).upper() for index in headings
    ]
    has_outfit_sections = any(
        any(word in heading for word in _SELFIE_OUTFIT_SECTION_WORDS)
        for heading in normalized
    )
    has_identity_sections = any(
        any(word in heading for word in _SELFIE_IDENTITY_SECTION_WORDS)
        for heading in normalized
    )
    if not (has_outfit_sections and has_identity_sections):
        return text

    parts = []
    intro = "\n".join(lines[: headings[0]]).strip()
    if intro:
        intro = re.sub(r"\bfull[- ]body\b", "", intro, flags=re.IGNORECASE)
        intro = re.sub(
            r",?\s+and a distinctive [^.\n]*(?:costume|outfit|clothing)\.?",
            ".",
            intro,
            flags=re.IGNORECASE,
        )
        intro = re.sub(r"\s{2,}", " ", intro).strip()
        if intro:
            parts.append(intro)

    for position, start in enumerate(headings):
        end = headings[position + 1] if position + 1 < len(headings) else len(lines)
        heading = normalized[position]
        if any(word in heading for word in _SELFIE_OUTFIT_SECTION_WORDS):
            continue
        if any(word in heading for word in _SELFIE_IDENTITY_SECTION_WORDS):
            section = "\n".join(lines[start:end]).strip()
            if section:
                parts.append(section)
    return "\n\n".join(parts) or text

DRAWING_TOOL_DEFINITIONS = tuple(
    {
        "name": name,
        "handler": handler,
        "description": (
            description
            + " Use count for batches; reuse images[].reference in qzone_publish_post; "
            "check unknowns via drawing_status; stop if retry_allowed=false."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                text_key: {"type": "string", "minLength": 1},
                "count": {"type": "integer", "minimum": 1},
                "node": {"type": "string"},
                "model": {"type": "string"},
                "size": {"type": "string"},
                "seed": {"type": "integer", "minimum": 0},
                "artist": {
                    "type": "string",
                    "description": _NAI_ARTIST_TOOL_GUIDANCE,
                },
                "aspect_ratio": {"type": "string"},
                "extra_params": {"type": "string"},
                "parameters": {"type": "object"},
                "references": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "namespace": {
                                "type": "string",
                                "enum": ["platform", "qzone", "drawing"],
                            },
                            "source_id": {"type": "string"},
                            "revision": {"type": "string"},
                            "position": {"type": "integer", "minimum": 0},
                        },
                        "required": ["namespace", "source_id", "revision", "position"],
                        "additionalProperties": False,
                    },
                },
                "use_optimizer": {
                    "type": "boolean",
                    "description": _OPTIMIZER_TOOL_GUIDANCE,
                },
                "deliver": {"type": "boolean"},
            },
            "required": [text_key],
            "additionalProperties": False,
        },
    }
    for name, handler, text_key, description in (
        (
            "generate_image",
            "generate_image",
            "prompt",
            (
                "Draw/edit on request or without a user request (use drawing_list_recent/life_share_artwork for existing art). "
                "Default NAI V5 uses Danbooru tags (node='nai'/'node_2' for NSFW); node='gpt' uses English prose for text/realism/layouts/edits. "
                "Omit references for current/quoted images; deliver=false skips chat send."
            ),
        ),
        (
            "generate_selfie",
            "generate_selfie",
            "action",
            (
                "Draw persona art on request or without a user request (use drawing_list_recent/life_share_artwork for existing art). "
                "Default chain_selfie uses GPT+reference outfit (no NSFW); for outfit changes, NAI persona art, or NSFW set node='nai'/'node_2' "
                "with Danbooru action/outfit/scene tags (NAI rejects input references; ask before switching routes)."
            ),
        ),
    )
) + (
    {
        "name": "drawing_status",
        "handler": "drawing_status",
        "description": "Read local drawing job_id status and images[].reference (use drawing_list_recent if unknown).",
        "parameters": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "minLength": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "drawing_list_recent",
        "handler": "list_recent_drawings",
        "description": "List recent drawings (images[].reference) and life_artworks (share via life_share_artwork) in this chat/persona.",
        "parameters": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}},
            "additionalProperties": False,
        },
    },
    {
        "name": "life_share_artwork",
        "handler": "share_life_artwork",
        "description": "Send saved image for life entry_id (有画作/has_artwork=true) without redrawing; don't resend unknowns.",
        "parameters": {
            "type": "object",
            "properties": {
                "entry_id": {"type": "string", "minLength": 1, "maxLength": 80}
            },
            "required": ["entry_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_novelai_artists",
        "handler": "search_novelai_artists",
        "description": "Search local NAI artist/combo IDs; pass exact ID to generate_image artist, or 'none' to skip defaults.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "kind": {"type": "string", "enum": ["all", "artist", "combo"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                "offset": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        },
    },
)


class HostDrawing:
    """Use existing native owners, without another task queue, client or database."""

    def __init__(self, context, *, actions=None, images=None):
        self.context = context
        self.actions = actions if actions is not None else context.companion_actions
        self.images = images if images is not None else context.companion_images
        self.protocol = ImageProtocol(self.images)
        self._closed = False
        self._source_policy = self._policy
        self._catalog = None
        self.usage = DrawingUsage(self)
        self.optimizer = DrawingOptimizer(self)
        self.batches = DrawingBatches(self)
        self._reply_locks = WeakValueDictionary()
        self._reply_in_flight: set[tuple[str, str, str]] = set()

    def initialize(self):
        """Register generated-source authority without another runtime or listener.

        Raises:
            ValueError: A different generated-source owner is still registered.
        """
        configuration = getattr(self.context, "companion_configuration", None)
        if not isinstance(configuration, Mapping) or not isinstance(
            configuration.get("drawing"), Mapping
        ):
            return
        policies = self.context.sources.external_source_policies
        if policies.get("drawing") not in (None, self._source_policy):
            raise ValueError("Another generated image source owner is still attached")
        policies["drawing"] = self._source_policy

    def _policy(self, event, source, grant):
        """Check live feature/persona/window access to an actual generated fact.

        Args:
            event: Actual current reader; no account or persona from tool arguments.
            source: Core-persisted acknowledged image source metadata.
            grant: Original same-domain source grant verified by SourceManager.

        Returns:
            Current resource access, independent of later generation-model changes.
            This synchronous policy performs no model, network or nested DB work.
        """
        configuration = getattr(self.context, "companion_configuration", None)
        drawing = (
            configuration.get("drawing") if isinstance(configuration, Mapping) else None
        )
        if (
            self._closed
            or not isinstance(drawing, Mapping)
            or getattr(self.context, "companion_drawing", None) is not self
            or getattr(self.context, "companion_actions", None) is not self.actions
            or getattr(self.context, "companion_images", None) is not self.images
            or self.actions._closed
            or self.images._closed
            or self.context.sources.external_source_policies.get("drawing")
            is not self._source_policy
            or source.get("payload", {}).get("domain")
            != self.context.companion.domain(event)
            or grant.get("persona_id") != event.get_extra("_trace_persona_id")
        ):
            return False
        prepared = event.get_extra("_companion_prepared")
        actor = (
            event.get_self_id()
            if isinstance(prepared, PreparedCompanionInput)
            and prepared.execution is not None
            and prepared.domain == self.context.companion.domain(event)
            else event.get_sender_id()
        )
        permission = drawing.get("permission_config") or {}
        for key in ("blocked_users", "usable_users"):
            values = permission.get(key) or []
            if isinstance(values, str):
                values = re.split(r"[\s,]+", values)
            identifiers = {str(value).strip() for value in values if str(value).strip()}
            if (
                key == "blocked_users"
                and actor in identifiers
                or key == "usable_users"
                and identifiers
                and actor not in identifiers
            ):
                return False
        return True

    @staticmethod
    def _confirmed_images(receipt):
        if receipt.get("state") in {"acknowledged", "unknown"}:
            return receipt.get("creation", {}).get("resources", ())
        return ()

    async def _publish_artifact(self, event, job_id, request, outputs):
        """Register complete actual artifacts using immutable creation dependencies.

        Args:
            event: Actual current original host event, including a technical wake.
            job_id: Acknowledged original creation job, never a fake platform ID.
            request: Frozen original generation request.
            outputs: Complete validated original images in their actual order.

        Returns:
            Exact source revision for consumers; raw paths/URLs remain private.

        Raises:
            ValueError: Creation, its actual inputs or current authority is unavailable.
        """
        async with self.actions.database.get_db() as session:
            job = await session.get(ExternalActionJob, job_id)
            if (
                job is None
                or job.namespace != "image_generation"
                or job.domain != request["domain"]
                or not self._confirmed_images(json.loads(job.receipt or "{}"))
            ):
                raise ValueError("Confirmed images are required for source publication")
            originals = json.loads(job.source_refs)
        if not originals:
            raise ValueError("Creation has no actual originating source")
        dependencies = [
            {"namespace": "platform", "source_id": identity, "revision": revision}
            for identity, revision in originals
        ]
        for reference in request["selection"]["references"]:
            dependency = {
                key: reference[key] for key in ("namespace", "source_id", "revision")
            }
            if dependency not in dependencies:
                dependencies.append(dependency)
        payload = {
            "source_kind": "generated_image",
            "domain": request["domain"],
            "creation_job_id": job_id,
            "node_id": request["node_id"],
            "model": request["model"],
            "dependencies": dependencies,
            "assets": [
                {
                    "kind": "image",
                    "position": index,
                    "uri": "owned://" + image.sha256,
                    "sha256": image.sha256,
                    "width": image.width,
                    "height": image.height,
                    "media_type": image.media_type,
                }
                for index, image in enumerate(outputs)
            ],
        }
        return await self.context.sources.observe_external_source(
            event,
            "drawing",
            job_id,
            payload,
            grant_source=tuple(originals[0]),
            immutable=True,
        )

    async def _definition(self, event, selection):
        """Resolve current configuration, real citations and explicit selfie assets.

        Args:
            event: Actual source-bound original event and selected persona.
            selection: Exact logical request, never model-supplied authority.

        Returns:
            Detached original configuration, route, canonical request and private
            configuration descriptors. No network or generation occurs here.

        Raises:
            ValueError: Configuration, exact source or active profile is invalid.
            OSError: A configured local reference is not currently available.
        """
        original = getattr(self.context, "companion_configuration", None)
        if not capability_enabled(original or {}, "drawing"):
            raise ValueError("Drawing capability is disabled")
        configuration = (
            original.get("drawing") if isinstance(original, Mapping) else None
        )
        if not isinstance(configuration, Mapping):
            raise ValueError("Original drawing configuration is unavailable")
        configuration = copy.deepcopy(dict(configuration))
        selection = copy.deepcopy(selection)
        references = selection.get("references")
        if references is None:
            references = []
            prepared = event.get_extra("_companion_prepared")
            current = (
                prepared.current_id
                if isinstance(prepared, PreparedCompanionInput)
                else ""
            )
            original = selection.get("reply_source")
            source = await self.context.sources.read(
                event,
                original[0] if original is not None else current,
                revision=original[1] if original is not None else None,
            )
            if original is not None and source.get("state") != "available":
                raise ValueError("Original drawing input is no longer available")
            candidates = [source]
            if source.get("state") == "available":
                for identity in source.get("reply_to", []):
                    candidates.append(
                        await self.context.sources.read(event, str(identity))
                    )
            for source in candidates:
                if source.get("state") != "available":
                    continue
                for asset in source.get("assets", []):
                    if asset.get("kind", "").casefold() == "image":
                        references.append(
                            {
                                "namespace": "platform",
                                "source_id": source["message_id"],
                                "revision": source["revision"],
                                "position": asset["position"],
                            }
                        )
        if not isinstance(references, list):
            raise ValueError("Drawing references require exact source citations")
        for reference in references:
            if (
                not isinstance(reference, dict)
                or set(reference) != {"namespace", "source_id", "revision", "position"}
                or reference["namespace"] not in {"platform", "qzone", "drawing"}
                or not all(
                    isinstance(reference[key], str) and reference[key]
                    for key in ("source_id", "revision")
                )
                or type(reference["position"]) is not int
                or reference["position"] < 0
            ):
                raise ValueError("Drawing source citation is invalid")
        configured = []
        prompt = selection["prompt"]
        profile = None
        profile_identity = None
        if selection["mode"] == "selfie":
            persona = configuration.get("persona_config") or {}
            profiles = persona.get("profiles") or []
            profile_identity = persona.get("active_persona_id")
            profile = (
                next(
                    (
                        p
                        for p in profiles
                        if isinstance(p, dict) and p.get("id") == profile_identity
                    ),
                    None,
                )
                if profiles
                else persona
            )
            if not isinstance(profile, dict):
                raise ValueError("Configured selfie profile is unavailable")
            if not references:
                configured = profile.get("persona_ref_image") or []
                if isinstance(configured, str):
                    configured = [
                        item.strip() for item in configured.splitlines() if item.strip()
                    ]
                if not isinstance(configured, list):
                    raise ValueError("Configured selfie references are invalid")
        parameters = copy.deepcopy(selection.get("parameters") or {})
        artist = selection.get("artist")
        explicit_node = selection.get("node")
        route = select_drawing(
            configuration,
            intent=selection["mode"],
            node=explicit_node,
            model=selection.get("model"),
            size=selection.get("size"),
            aspect_ratio=parameters.get("aspect_ratio"),
            references=bool(references or (configured and explicit_node is None)),
            artist=bool(artist and artist.casefold() != "none"),
        )
        nai = is_nai_model(route.model)
        if profile is not None:
            nai_appearance = profile.get("persona_nai_prompt", "")
            if not isinstance(nai_appearance, str):
                raise ValueError("Configured NAI selfie appearance is invalid")
            nai_appearance = nai_appearance.strip()
            base_appearance = profile.get("persona_base_prompt", "")
            if not isinstance(base_appearance, str):
                raise ValueError("Configured selfie appearance is invalid")
            selfie_appearance = profile.get("persona_selfie_prompt", "")
            if not isinstance(selfie_appearance, str):
                raise ValueError("Configured selfie appearance is invalid")
            if nai:
                appearance = nai_appearance or base_appearance
            else:
                appearance = selfie_appearance.strip() or _selfie_identity_appearance(
                    base_appearance
                )
            if life_context := selection.get("selfie_context"):
                prompt = f"{prompt}, {life_context}"
            if appearance:
                prompt = appearance + ", " + prompt
            if configured and not nai and prompt:
                prompt += (
                    ", Use the reference images only for identity (face, eyes, hair, "
                    "cat ears, tail). Keep the current outfit, scene, and selfie framing "
                    "from the request instead of the reference sheet's default costume, "
                    "standing pose, or white background."
                )
        persona_text_only = bool(configured and nai)
        private = []
        if not persona_text_only:
            for value in configured:
                if not isinstance(value, str) or not value:
                    raise ValueError("Configured selfie reference is invalid")
                parsed = urlsplit(value)
                if parsed.scheme.lower() in {"http", "https"}:
                    descriptor, version = {"url": value}, value
                elif value.startswith("data:image/"):
                    header, separator, data = value.partition(",")
                    if not separator or ";base64" not in header:
                        raise ValueError("Configured selfie data is invalid")
                    descriptor, version = {"b64_json": data}, value
                else:
                    path = Path(
                        file_uri_to_path(value) if is_file_uri(value) else value
                    )
                    if not path.is_absolute():
                        path = Path(get_astrbot_data_path()).parent / path
                    stat = await self.images._disk(path.stat)
                    if not await self.images._disk(path.is_file):
                        raise ValueError("Configured selfie reference is invalid")
                    descriptor = {"path": str(path)}
                    version = [str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns]
                private.append(
                    (
                        descriptor,
                        hashlib.sha256(json.dumps(version).encode()).hexdigest(),
                    )
                )
        nai_mode = nai and configured_flag(
            configuration, "optimizer_config", "nai_v5_prompt_mode", False
        )
        reply_drawing = "reply_scope" in selection
        local_prompt = (
            align_nai_character_tags(translate_nai_tags(prompt))
            if nai and not reply_drawing
            else prompt
        )
        expected_characters = (
            match_character_hints(prompt, max_hits=None) if nai else []
        )
        character_count = len(expected_characters)
        option_keys = parameters.keys() | route.extra_body.keys()
        allow_aspect_ratio = (
            not route.square_lock
            and not selection.get("size")
            and not ({"aspect_ratio", "width", "height", "resolution"} & option_keys)
        )
        if nai and character_count > 1 and allow_aspect_ratio:
            route = replace(route, size=nai_dimensions("3:2"))
        explicit_optimizer = selection.get("use_optimizer")
        if explicit_optimizer is None and selection.get("raw"):
            explicit_optimizer = False
        optimizer_forced = explicit_optimizer is True
        optimizer_enabled = explicit_optimizer
        if optimizer_enabled is None:
            optimizer_enabled = configured_flag(
                configuration, "optimizer_config", "enable_optimizer", False
            ) and (
                selection["count"] > 1
                or has_unpreserved_cjk(local_prompt, prompt)
                or character_count > 1
                and is_sparse_nai_character_prompt(local_prompt, expected_characters)
            )
        fallback = optimizer_enabled and configured_flag(
            configuration, "optimizer_config", "fallback_on_failure", False
        )
        selected_artist = artist if nai else None
        if nai and artist is None and not has_nai_artist_tag(prompt):
            selected_artist = configuration.get("default_nai_artist", "")
        recipe_prompt = ""
        if selected_artist and selected_artist.casefold() != "none":
            directory = configuration.get("artist_catalog_dir") or str(
                Path(get_astrbot_data_path()) / "companion/artist_catalog"
            )
            path = Path(directory)
            if not path.is_absolute():
                path = Path(get_astrbot_data_path()).parent / path
            if self._catalog is None or self._catalog.directory != path:
                self._catalog = DrawingCatalog(path)
            recipe = await self.images._disk(self._catalog.resolve, selected_artist)
            recipe_prompt = recipe["prompt"]
        quality = configuration.get("nai_default_quality_tags", "") if nai else ""
        negative = (
            configuration.get("nai_default_negative_prompt", "")
            if nai and "negative_prompt" not in option_keys
            else ""
        )
        anti_watermark = nai and configured_flag(
            {"drawing": configuration}, "drawing", "nai_anti_watermark_prompt", True
        )
        original_prompt = prompt
        if nai:
            prompt = nai_prompt(
                local_prompt,
                artist=recipe_prompt,
                quality_tags=quality,
                anti_watermark=anti_watermark,
                original=original_prompt,
                align_characters=not reply_drawing,
                expected_characters=expected_characters,
                add_framing=not selection.get("literal_prompt"),
            )
        if route.square_lock:
            for key in ("width", "height", "resolution"):
                parameters.pop(key, None)
            parameters["aspect_ratio"] = "1:1"
        selection.update(
            node=route.node_id,
            model=route.model,
            parameters=parameters,
            references=references,
        )
        if not nai_mode:
            selection["size"] = route.size
        provider = next(
            p for p in configuration["providers"] if p["id"] == route.node_id
        )
        injected_genes = []
        # Match the optimizer's explicit-style predicate exactly, including a
        # resolved default artist recipe. Snapshot it before the optimizer can
        # update the canonical selection.
        has_explicit_style_override = bool(
            recipe_prompt
            or (artist and artist.casefold() != "none")
            or selection.get("literal_prompt")
            or selection.get("preset")
        )
        # Only automatic PUBLIC_LIFE drawing inherits genes. Every user-scoped
        # DM/group request and explicit style override bypasses this path.
        if event is None and not has_explicit_style_override:
            soul = getattr(self.context, "companion_soul", None)
            persona_id = resolve_soul_persona_id(
                self.context,
                req={"persona_id": configuration.get("persona_id")},
            )
            if soul is not None:
                try:
                    injected_genes = await soul.prompt_genes(persona_id=persona_id, scope_tag="public_life")
                except Exception:
                    injected_genes = []
                injected_genes = sanitize_tags(injected_genes)
                if injected_genes:
                    prompt += ", " + ", ".join(injected_genes)
        signature = hashlib.sha256(
            json.dumps(
                [
                    provider,
                    route.size,
                    route.square_lock,
                    prompt,
                    profile_identity,
                    [revision for _descriptor, revision in private],
                ],
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()
        request = {
            "domain": self.context.companion.domain(event)
            if event is not None
            else LIFE_DOMAIN,
            "selection": selection,
            "configuration_signature": signature,
            "node_id": route.node_id,
            "model": route.model,
            "prompt": prompt,
            "soul_injected_genes": injected_genes,
            "preserve_characters": True,
        }
        if persona_text_only:
            request["reference_mode"] = "persona_text_only"
        if nai:
            request["nai"] = {
                "artist": recipe_prompt,
                "quality_tags": quality,
                "negative_prompt": negative,
                "anti_watermark": anti_watermark,
                "original_prompt": original_prompt,
            }
        if optimizer_enabled:
            generation_context = {
                "mode": selection["mode"],
                "reference_count": len(references) + len(private),
                "user_reference_count": len(references),
                "persona_reference_count": len(private),
                "artist_active": bool(recipe_prompt),
                "soul_injected_genes": injected_genes,
                "preserve_characters": True,
                "style_override": bool(
                    recipe_prompt
                    or selection.get("literal_prompt")
                    or selection.get("preset")
                ),
            }
            if nai:
                generation_context.update(
                    expected_characters=expected_characters,
                    character_count=character_count,
                )
            if selection.get("preset"):
                generation_context["preset"] = selection["preset"]
            if negative:
                generation_context["default_negative_prompt"] = negative
            constraints = (
                {
                    "artist_explicit": artist is not None,
                    "allow_aspect_ratio": allow_aspect_ratio,
                    "allow_negative_prompt": "negative_prompt" not in option_keys,
                }
                if nai_mode
                else None
            )
            try:
                optimization, _route = await self.optimizer._definition(
                    event,
                    local_prompt,
                    selection["count"],
                    target_model=route.model,
                    constraints=constraints,
                    force=optimizer_forced,
                    generation_context=generation_context,
                )
            except OptimizationCountExceeded:
                raise
            except (
                ValueError,
                TypeError,
                KeyError,
                RuntimeError,
                OSError,
                ProviderNotFoundError,
            ):
                if not fallback:
                    raise
                optimization = None
            request["optimization"] = optimization
            if fallback:
                request["optimizer_fallback"] = True
        elif selection["count"] > 1 and (nai or selection.get("seed") is not None):
            request["single_image_requests"] = True
        return configuration, route, request, private

    def _transient_failover_routes(self, configuration, selection, route, request):
        """Resolve compatible later nodes without changing the frozen request."""
        router = configuration.get("router_config") or {}
        chain = router.get(
            "chain_selfie" if selection["mode"] == "selfie" else "chain_text2img", ""
        )
        if isinstance(chain, str):
            chain_ids = [item for item in re.split(r"[\s,，]+", chain) if item]
        elif isinstance(chain, (list, tuple)):
            chain_ids = [item.strip() for item in chain if isinstance(item, str)]
        else:
            chain_ids = []
        providers = {
            provider["id"].strip(): provider
            for provider in configuration.get("providers", [])
            if isinstance(provider, Mapping)
            and isinstance(provider.get("id"), str)
            and provider["id"].strip()
        }
        candidates = [
            providers[node]
            for node in dict.fromkeys(chain_ids)
            if node in providers
        ]
        candidate_ids = [item["id"].strip() for item in candidates]
        if route.node_id not in candidate_ids:
            return []
        routes = []
        for provider in candidates[candidate_ids.index(route.node_id) + 1 :]:
            try:
                candidate = select_drawing(
                    configuration,
                    intent=selection["mode"],
                    node=provider["id"].strip(),
                    model=request["model"],
                    size=route.size,
                    aspect_ratio=selection.get("aspect_ratio"),
                    references=bool(request["selection"]["references"]),
                    artist=bool(selection.get("artist")),
                )
            except (DrawingReferencesUnsupported, ValueError, TypeError):
                continue
            if candidate.model == route.model:
                routes.append(candidate)
        return routes

    async def _generate_with_failover(
        self, configuration, selection, route, request, inputs, *, count, seed, parameters, authorize
    ):
        """Fail over only proven pre-response unavailability inside one action job."""
        routes = [route]
        routes.extend(self._transient_failover_routes(configuration, selection, route, request))
        attempts = []
        for index, candidate in enumerate(routes):
            try:
                creation = await self.protocol.generate(
                    candidate,
                    request["prompt"],
                    count=count,
                    seed=seed,
                    parameters=parameters,
                    references=tuple(inputs),
                    authorize=authorize,
                )
            except DrawingError as error:
                attempts.append(
                    {"node_id": candidate.node_id, "reason": error.reason,
                     "http_status": error.http_status, "detail": error.detail}
                )
                if error.transient and index + 1 < len(routes):
                    logger.warning(
                        "Drawing node unavailable, failing over on same job node=%s next=%s status=%s",
                        candidate.node_id, routes[index + 1].node_id, error.http_status,
                    )
                    continue
                if attempts:
                    error.attempts = attempts
                raise
            return creation
        raise AssertionError("Drawing failover requires at least one route")

    async def _remember_drawing_style(self, selection, image, job_id, *, event=None):
        try:
            soul = getattr(self.context, "companion_soul", None)
            if soul is None or (event is not None and event.is_private_chat()):
                return
            # Only recognize the ledger's named visual descriptors in the original
            # prompt. Optimized prompts can contain private context and references.
            tags = [
                tag for tag in sanitize_tags(selection["prompt"])
                if any(tag in hints for hints in _CATEGORY_HINTS.values())
            ][:12]
            if not tags:
                return
            persona_id = resolve_soul_persona_id(self.context, event=event)
            rows = await soul.store.list_aesthetic_genes(persona_id, include_suppressed=True)
            suppressed = {row["tag"] for row in rows if row.get("suppressed")}
            tags = [tag for tag in tags if tag not in suppressed]
            if tags:
                await soul.aesthetics.evolve_genes(
                    persona_id=persona_id,
                    generated_sha256=image.sha256,
                    injected_tags=tags,
                    verdict="keep",
                    note="observed_drawing_style",
                    job_id=f"drawing-style:{job_id}",
                )
        except Exception as exc:
            logger.debug("Drawing style projection failed: %s", type(exc).__name__)

    async def generate_for_life(self, prompt, *, mode="draw"):
        """Create and retain a personal drawing without a chat event or delivery."""
        if self._closed or getattr(self.context, "companion_drawing", None) is not self:
            return {"state": "unavailable"}
        selection = drawing_selection(prompt, mode=mode, count=1, use_optimizer=False)
        selection["references"] = []
        _, route, request, private = await self._definition(None, selection)

        async def authorized():
            config = self.context.companion_configuration
            if (
                self._closed
                or getattr(self.context, "companion_drawing", None) is not self
                or not capability_enabled(config, "drawing")
                or not life_settings(config)["life_allow_self_drawing"]
                or not life_settings(config)["life_enabled"]
            ):
                return False
            try:
                _, _, current, _ = await self._definition(None, selection)
                return current == request
            except (ValueError, OSError, KeyError, TypeError):
                return False

        identity = uuid.uuid4().hex
        signature = request["configuration_signature"]
        inputs = [
            await self.images.artifact_image(
                None,
                "life-drawing",
                f"reference:{index}",
                revision,
                descriptor,
                authorize=authorized,
            )
            for index, (descriptor, revision) in enumerate(private)
        ]
        parameters = dict(request["selection"]["parameters"])
        if negative := request.get("nai", {}).get("negative_prompt"):
            parameters.setdefault("negative_prompt", negative)
        try:
            creation = await self.protocol.generate(
                route,
                request["prompt"],
                count=1,
                parameters=parameters,
                references=tuple(inputs),
                authorize=authorized,
            )
        except DrawingError as exc:
            return {"state": exc.reason}
        if not creation.get("resources"):
            return {"state": "no_image"}
        image = await self.images.artifact_image(
            None,
            "life-drawing",
            identity,
            signature,
            creation["resources"][0],
            authorize=authorized,
        )
        await self._remember_drawing_style(selection, image, identity)
        soul = getattr(self.context, "companion_soul", None)
        injected_genes = request.get("soul_injected_genes") or []
        if soul is not None and injected_genes:
            try:
                persona_id = resolve_soul_persona_id(self.context)
                await soul.aesthetics.evolve_genes(
                    persona_id=persona_id,
                    generated_sha256=image.sha256,
                    injected_tags=injected_genes,
                    verdict="keep",
                    note="autonomous_life_art",
                    job_id=f"life-art:{identity}:{image.sha256}",
                )
            except Exception as exc:
                logger.debug("Autonomous drawing gene evolution failed: %s", type(exc).__name__)
        return {"state": "prepared", "path": str(image.path), "sha256": image.sha256}

    async def share_life_artwork(self, event, entry_id):
        """Send the original for one authorized, completed life drawing.

        Args:
            event: Current source-bound chat event.
            entry_id: Exact life entry containing the saved artwork.

        Returns:
            Technical delivery receipt without local paths or artifact contents.
        """
        if not isinstance(entry_id, str) or not 1 <= len(entry_id) <= 80:
            return {"state": "invalid_arguments"}
        authority = self.context.companion
        database = authority.database
        prepared = event.get_extra("_companion_prepared")
        if not isinstance(prepared, PreparedCompanionInput):
            return {"state": "permission_denied"}
        owner_private = _owner_private_event(
            self.context.companion_configuration, event
        )
        artifact = await read_shareable_life_artwork(
            database, entry_id, owner_private=owner_private
        )
        if not artifact:
            return {"state": "permission_denied"}
        request = {
            "entry_id": entry_id,
            "sha256": artifact["sha256"],
            "domain": prepared.domain,
        }

        async def authorized(actual_event, _request):
            hook = getattr(self.context, "companion_hooks", None)
            config = self.context.companion_configuration
            private = _owner_private_event(config, actual_event)
            if (
                hook is None
                or not hook.active
                or hook.context is not self.context
                or actual_event.get_extra("_companion_hook_owner") is not hook
                or actual_event.get_extra("_companion_prepared") is not prepared
                or not capability_enabled(config, "drawing")
                or not life_settings(config)["life_enabled"]
                or not (private or actual_event.get_group_id())
                or not self._policy(
                    actual_event,
                    {"payload": {"domain": prepared.domain}},
                    {"persona_id": actual_event.get_extra("_trace_persona_id")},
                )
            ):
                return False
            try:
                preference = await database.get_preference(
                    "global", "global", "inactivated_llm_tools"
                )
                disabled = (preference.value or {}).get("val", []) if preference else []
                if not isinstance(disabled, list) or "life_share_artwork" in disabled:
                    return False
                async with authority._feedback_transaction(
                    actual_event, prepared, [], read_only=True
                ):
                    pass
                current = await read_shareable_life_artwork(
                    database, entry_id, owner_private=private
                )
            except (ValueError, RuntimeError):
                return False
            return current == artifact

        def read_original():
            path = Path(artifact["path"])
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError("Life artwork path is not owned")
            path = path.resolve(strict=True)
            if not path.is_relative_to(self.images.root.resolve()):
                raise ValueError("Life artwork path is not owned")
            return self.images._read(path, artifact["sha256"])[0]

        async def final_authority():
            if not await authorized(event, request):
                raise PlatformSendBlocked("Life artwork delivery authority changed")

        async def send():
            try:
                body = await self.images._disk(read_original)
            except (OSError, ValueError):
                return {"state": "not_submitted", "reason": "resource_unavailable"}
            before = len(event.get_extra("source_deliveries") or [])
            try:
                guard = event.get_extra("_platform_send_guard")
                if callable(guard):
                    await guard()
                platform = getattr(self.context, "platform_state", None)
                if platform is not None:
                    await platform.before_send(event)
                with bind_outgoing_send_authority(final_authority):
                    await event.send(
                        MessageChain([Image.fromBytes(body)], type="image")
                    )
            except PlatformSendBlocked:
                return {"state": "not_submitted", "reason": "permission_changed"}
            accepted = [
                row
                for row in (event.get_extra("source_deliveries") or [])[before:]
                if row.get("state") == "protocol_accepted"
                and row.get("delivery_kind") == "image"
            ]
            if not accepted:
                return {"state": "unknown", "retry_allowed": False}
            return {
                "state": "acknowledged",
                "entry_id": entry_id,
                "message_ids": [
                    row["message_id"] for row in accepted if row.get("message_id")
                ],
            }

        result = await self.actions.run(
            event,
            prepared,
            "life_artwork_delivery",
            request,
            send,
            authorize=authorized,
        )
        if result["state"] == "acknowledged":
            await sync_life_from_chat(
                database,
                self.context.companion_configuration,
                shared_entry_ids=[entry_id],
                is_owner_private=owner_private,
                event=event,
                domain=prepared.domain,
            )
        return result

    async def _allowed(self, event, request, *, sending=True, report_missing=False):
        """Check current original input, owners, feature policy and exact sources.

        Args:
            event: Actual original event admitted to the current host generation.
            request: Program-frozen selected model and reference request.
            sending: Apply the platform send guard for actual generation/delivery.
            report_missing: Report absent attachments during initial validation.

        Returns:
            Current authority only; no permission result is cached.

        Raises:
            SourceAttachmentUnavailable: Authority checks succeeded, but an
                attachment is missing and the initial caller requested that detail.
        """
        hook = getattr(self.context, "companion_hooks", None)
        prepared = event.get_extra("_companion_prepared")
        if (
            self._closed
            or getattr(self.context, "companion_drawing", None) is not self
            or getattr(self.context, "companion_actions", None) is not self.actions
            or getattr(self.context, "companion_images", None) is not self.images
            or self.actions._closed
            or self.images._closed
            or hook is None
            or not hook.active
            or hook.context is not self.context
            or event.get_extra("_companion_hook_owner") is not hook
            or not isinstance(prepared, PreparedCompanionInput)
        ):
            return False
        try:
            configuration, _route, current, _private = await self._definition(
                event, request["selection"]
            )
            if current != {
                key: value for key, value in request.items() if key != "creation_job_id"
            }:
                return False
            if self.usage.policy(event, prepared) is None:
                return False
            if not request["selection"].get("draw_command"):
                preference = await self.context.companion.database.get_preference(
                    "global", "global", "inactivated_llm_tools"
                )
                disabled = (preference.value or {}).get("val", []) if preference else []
                tool_name = (
                    "generate_selfie"
                    if request["selection"]["mode"] == "selfie"
                    else "generate_image"
                )
                if not isinstance(disabled, list) or tool_name in disabled:
                    return False
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
            missing_attachment = False
            for reference in request["selection"]["references"]:
                try:
                    await self.images._reference(
                        event,
                        reference["namespace"],
                        reference["source_id"],
                        reference["revision"],
                        reference["position"],
                    )
                except SourceAttachmentUnavailable:
                    if not report_missing:
                        return False
                    missing_attachment = True
            if sending:
                guard = event.get_extra("_platform_send_guard")
                if callable(guard):
                    await guard()
                platform = getattr(self.context, "platform_state", None)
                if platform is not None:
                    await platform.before_send(event)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return False
        if missing_attachment and not self._closed:
            raise SourceAttachmentUnavailable(
                "Drawing reference attachment is unavailable"
            )
        return not self._closed

    async def submit_reply(
        self, event, proposal, *, conversation_id, modes, authorize_tool
    ):
        """Submit a validated private drawing proposal using the original action ledger.

        Args:
            event: The final response's original source-bound chat event.
            proposal: Complete private drawing object from the final response.
            conversation_id: Host-selected conversation, never a model-supplied ID.
            modes: Drawing modes available to the current provider attempt.
            authorize_tool: Original dashboard tool permission check for this event.

        Returns:
            The drawing module's technical receipt for the accepted request.
        """
        if not isinstance(proposal, dict) or not isinstance(proposal.get("mode"), str):
            return {"state": "not_submitted", "reason": "invalid_request"}
        prepared = event.get_extra("_companion_prepared")
        actor = event.get_sender_id()
        if not actor or not isinstance(prepared, PreparedCompanionInput):
            return {"state": "permission_denied"}
        scope = hashlib.sha256(
            json.dumps([prepared.domain, conversation_id, actor]).encode()
        ).hexdigest()
        lock = self._reply_locks.setdefault(scope, asyncio.Lock())
        async with lock:
            retry = proposal["mode"] == "retry"
            if retry and set(proposal) != {"mode"}:
                return {"state": "not_submitted", "reason": "invalid_request"}
            candidate = event.get_extra("_companion_quoted_drawing_retry")
            quote_id = candidate[1] if candidate and candidate[0] is prepared else None
            quote_revision = None
            entry = None
            if retry or quote_id:
                entry = await self.actions.database.get_preference(
                    "plugin", scope, "companion_reply_drawing"
                )
            if quote_id and entry is not None:
                quoted_ref = next(
                    (item for item in prepared.sources if item.message_id == quote_id),
                    None,
                )
                quote = await self.context.sources.read(
                    event,
                    quote_id,
                    revision=quoted_ref.revision if quoted_ref else None,
                )
                origin = quote.get("origin_source") or {}
                if (
                    quote.get("state") == "available"
                    and quote.get("source_kind") == "protocol_accepted"
                    and quote.get("sender_id") == event.get_self_id()
                    and quote.get("text")
                    and not quote.get("assets")
                    and [origin.get("message_id"), origin.get("revision")]
                    == entry.value["source"]
                ):
                    quote_revision = quote["revision"]
                    proposal = {"mode": "retry"}
                    retry = True
            if retry:
                if quote_revision is None and any(
                    isinstance(part, Reply) for part in event.get_messages()
                ):
                    return {"state": "not_submitted", "reason": "unrelated_retry_quote"}
                if entry is None:
                    return {"state": "not_submitted", "reason": "no_previous_drawing"}
                proposal = entry.value["proposal"]
                trigger = entry.value["source"]
            else:
                trigger = next(
                    (
                        [item.message_id, item.revision]
                        for item in prepared.sources
                        if item.message_id == prepared.current_id
                    ),
                    None,
                )
                if trigger is None:
                    return {"state": "permission_denied"}

            mode = proposal["mode"]
            if mode not in modes:
                return {"state": "permission_denied"}
            definition = next(
                item
                for item in DRAWING_TOOL_DEFINITIONS
                if REPLY_DRAWING_TOOLS.get(item["name"]) == mode
            )
            fields = {key: value for key, value in proposal.items() if key != "mode"}
            extra = fields.get("extra_params")
            if isinstance(extra, dict):
                fields.pop("extra_params")
                advanced = {}
                for key, value in extra.items():
                    if key in {
                        "node",
                        "model",
                        "count",
                        "size",
                        "seed",
                        "artist",
                        "aspect_ratio",
                        "use_optimizer",
                    }:
                        if key == "use_optimizer" and value is not False:
                            return {
                                "state": "not_submitted",
                                "reason": "invalid_request",
                            }
                        fields.setdefault(key, value)
                    else:
                        advanced[key] = value
                parameters = fields.get("parameters", {})
                if not isinstance(parameters, dict):
                    return {"state": "not_submitted", "reason": "invalid_request"}
                if advanced:
                    fields["parameters"] = {**advanced, **parameters}
            if (
                not Draft202012Validator(definition["parameters"]).is_valid(fields)
                or fields.get("use_optimizer", False) is not False
            ):
                return {"state": "not_submitted", "reason": "invalid_request"}
            fields.pop("use_optimizer", None)
            prompt = fields.pop("action" if mode == "selfie" else "prompt")
            if not prompt.strip():
                return {"state": "not_submitted", "reason": "invalid_request"}

            async def authorized():
                if not await authorize_tool(definition["name"]):
                    return False
                if not retry:
                    return True
                original = await self.context.sources.read(
                    event, trigger[0], revision=trigger[1]
                )
                if (
                    original.get("state") != "available"
                    or original.get("sender_id") != actor
                ):
                    return False
                if quote_revision is None:
                    return True
                current = next(
                    item
                    for item in prepared.sources
                    if item.message_id == prepared.current_id
                )
                request = await self.context.sources.read(
                    event, current.message_id, revision=current.revision
                )
                quote = await self.context.sources.read(
                    event, quote_id, revision=quote_revision
                )
                return (
                    request.get("state") == "available"
                    and request.get("reply_to") == [quote_id]
                    and quote.get("state") == "available"
                )

            if not await authorized():
                return {"state": "permission_denied"}
            in_flight = (scope, trigger[0], trigger[1])
            if in_flight in self._reply_in_flight:
                return {"state": "requested", "reason": "drawing_in_progress"}
            if not retry:
                value = {"proposal": proposal, "source": trigger}
                async with self.context.companion._feedback_transaction(
                    event, prepared, []
                ) as (session, _evidence):
                    await session.execute(
                        insert(Preference)
                        .values(
                            scope="plugin",
                            scope_id=scope,
                            key="companion_reply_drawing",
                            value=value,
                        )
                        .on_conflict_do_update(
                            index_elements=["scope", "scope_id", "key"],
                            set_={"value": value},
                        )
                    )

            original_request = None
            creation = None
            if retry:
                async with self.actions.database.get_db() as session:
                    last = (
                        await session.execute(
                            select(ExternalActionJob)
                            .where(
                                ExternalActionJob.namespace == "image_generation",
                                ExternalActionJob.domain == prepared.domain,
                                text(
                                    "json_extract(request, '$.selection.reply_scope') = :scope "
                                    "AND json_extract(request, '$.selection.reply_source[0]') = :source_id "
                                    "AND json_extract(request, '$.selection.reply_source[1]') = :revision"
                                ),
                            )
                            .params(
                                scope=scope, source_id=trigger[0], revision=trigger[1]
                            )
                            .order_by(ExternalActionJob.created_at.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if last is not None:
                        original_request = json.loads(last.request)
                        job_id = last.job_id
                        delivery = (
                            await session.execute(
                                select(ExternalActionJob)
                                .where(
                                    ExternalActionJob.namespace == "image_delivery",
                                    ExternalActionJob.domain == prepared.domain,
                                    text(
                                        "json_extract(request, '$.creation_job_id') = :job_id"
                                    ),
                                )
                                .params(job_id=job_id)
                                .order_by(
                                    ExternalActionJob.state.in_(
                                        ("acknowledged", "unknown", "requested")
                                    ).desc(),
                                    ExternalActionJob.created_at.desc(),
                                )
                                .limit(1)
                            )
                        ).scalar_one_or_none()

                if original_request is not None:
                    previous = await self.actions.status(
                        event, job_id, namespace="image_generation"
                    )
                    state = previous.get("state")
                    if (
                        self._confirmed_images(previous)
                        and original_request["selection"]["reply_deliver"]
                    ):
                        if delivery is None or delivery.state == "not_submitted":
                            creation = previous
                        elif delivery.state != "acknowledged":
                            return {
                                "state": "unknown",
                                "phase": "delivery",
                                "job_id": delivery.job_id,
                            }
                    if creation is None and state not in {
                        "acknowledged",
                        "not_submitted",
                    }:
                        return {**previous, "phase": "creation"}

            self._reply_in_flight.add(in_flight)

        active_action = None

        def register_action(task):
            nonlocal active_action
            active_action = task

        # Hold the per-user lock only while binding/admitting the exact request.
        # Provider I/O for distinct input messages can proceed independently.
        try:
            return await self.generate(
                event,
                prompt,
                mode=mode,
                use_optimizer=False,
                authorize=authorized,
                _reply_scope=scope,
                _reply_source=trigger,
                _original_request=original_request,
                _creation_receipt=creation,
                _register_reply_action=register_action,
                **fields,
            )
        finally:
            # The action ledger shields its producer from waiter cancellation.
            # Keep retries blocked until that producer settles its actual outcome.
            if active_action is not None and not active_action.done():
                active_action.add_done_callback(
                    lambda _: self._reply_in_flight.discard(in_flight)
                )
            else:
                self._reply_in_flight.discard(in_flight)

    async def generate(
        self,
        event,
        prompt,
        *,
        mode="draw",
        count=None,
        node=None,
        model=None,
        size=None,
        seed=None,
        parameters=None,
        references=None,
        deliver=True,
        extra_params="",
        aspect_ratio=None,
        artist=None,
        use_optimizer=None,
        preset=None,
        authorize=None,
        _entrypoint=None,
        _selfie_context="",
        _reply_scope=None,
        _reply_source=None,
        _original_request=None,
        _creation_receipt=None,
        _register_reply_action=None,
    ):
        """Create once, recover resources independently, then send with actual ACKs.

        Args:
            event: Original prepared host event and actual protocol sender.
            prompt: Complete explicit original image description or selfie action.
            mode: Actual drawing or configured-persona selfie intent.
            count: Explicit positive requested image count.
            node: Optional original configured node or unambiguous NAI/GPT alias.
            model: Optional explicit model on that original node.
            size: Current requested size, subject to the original square lock.
            seed: Optional explicit generation seed; absence is not silently changed.
            parameters: Explicit supported advanced request fields.
            references: Exact native/external source citations, or current input refs.
            deliver: False prepares resources for a trusted later business consumer.
            authorize: Optional trusted enclosing-task permission, never a tool field.
            extra_params: Explicit original option string, overriding inline flags.
            aspect_ratio: Explicit original ratio, subject to the same square lock.
            artist: Exact local catalog selection, or "none" to omit a default recipe.
            use_optimizer: Explicit optimizer choice, or None to use the host default.
            preset: Name of the drawing preset, if selected by the user.
            _entrypoint: Internal marker for a source-bound drawing command.
            _selfie_context: Frozen outfit and scene for a selfie without user text.
            _reply_scope: Host-derived retry scope for a structured reply.
            _reply_source: The actual original message and exact revision.
            _original_request: Exact earlier canonical request authorized for retry.
            _creation_receipt: Original confirmed creation for a delivery-only retry.
            _register_reply_action: Track a ledger producer through waiter cancellation.

        Returns:
            Sanitized exact creation/resource/delivery status with actual dimensions.

        Raises:
            ValueError: Explicit user request parameters are malformed.
            CancelledError: A waiter cancelled; shared creation/resource tasks survive.
        """
        if (
            not isinstance(prompt, str)
            or not prompt.strip()
            or mode not in {"draw", "selfie"}
            or count is not None
            and (type(count) is not int or count < 1)
            or seed is not None
            and (type(seed) is not int or seed < 0)
            or parameters is not None
            and not isinstance(parameters, dict)
            or use_optimizer is not None
            and type(use_optimizer) is not bool
            or preset is not None
            and not isinstance(preset, str)
            or type(deliver) is not bool
            or authorize is not None
            and not callable(authorize)
        ):
            raise ValueError("Drawing request is invalid")
        try:
            selection = drawing_selection(
                prompt,
                mode=mode,
                count=count,
                node=node,
                model=model,
                size=size,
                seed=seed,
                parameters=parameters,
                extra_params=extra_params,
                aspect_ratio=aspect_ratio,
                artist=artist,
                use_optimizer=use_optimizer,
                literal_text=_reply_scope is not None,
            )
        except (ValueError, TypeError):
            return {"state": "not_submitted", "reason": "invalid_request"}
        if preset:
            selection["preset"] = preset
        if _entrypoint is DRAW_COMMAND and mode == "draw":
            selection["draw_command"] = True
        if _entrypoint is DRAW_COMMAND and mode == "selfie" and _selfie_context:
            selection["selfie_context"] = _selfie_context
        selection["references"] = references
        if _reply_scope is not None:
            selection.update(
                reply_scope=_reply_scope,
                reply_source=_reply_source,
                reply_deliver=deliver,
            )
        if _original_request is not None:
            selection = _original_request["selection"]
            deliver = selection["reply_deliver"]
        count, seed = selection["count"], selection.get("seed")
        try:
            _configuration, route, request, private = await self._definition(
                event, selection
            )
        except DrawingReferencesUnsupported:
            return {
                "state": "unavailable",
                "phase": "configuration",
                "reason": "reference_images_unsupported",
            }
        except (ValueError, OSError, KeyError, TypeError):
            return {"state": "unavailable", "phase": "configuration"}

        if _original_request is not None and request != _original_request:
            return {"state": "not_submitted", "reason": "drawing_settings_changed"}

        async def authorized(actual_event=event, actual_request=request):
            return await self._allowed(actual_event, actual_request) and (
                authorize is None or await authorize()
            )

        missing_attachment = False
        try:
            allowed = await self._allowed(event, request, report_missing=True)
        except SourceAttachmentUnavailable:
            missing_attachment = True
            allowed = True
        if not allowed or authorize is not None and not await authorize():
            return {"state": "permission_denied"}
        if missing_attachment:
            return {"state": "reference_unavailable", "phase": "reference"}

        tasks = [
            self.images.image(
                event,
                ref["source_id"],
                ref["revision"],
                ref["position"],
                namespace=ref["namespace"],
            )
            for ref in request["selection"]["references"]
        ]
        tasks.extend(
            self.images.artifact_image(
                event,
                "drawing-config",
                hashlib.sha256((request["domain"] + str(index)).encode()).hexdigest(),
                revision,
                descriptor,
                authorize=authorized,
            )
            for index, (descriptor, revision) in enumerate(private)
        )
        inputs = await asyncio.gather(*tasks, return_exceptions=True)
        if any(isinstance(value, BaseException) for value in inputs):
            return {"state": "reference_unavailable", "phase": "reference"}

        async def create():
            if "optimization" in request or request.get("single_image_requests"):
                return await self.batches.create(
                    event, request, route, inputs, authorize=authorized
                )
            parameters = dict(request["selection"]["parameters"])
            if negative := request.get("nai", {}).get("negative_prompt"):
                parameters.setdefault("negative_prompt", negative)
            try:
                creation = await self._generate_with_failover(
                    _configuration,
                    selection,
                    route,
                    request,
                    inputs,
                    count=count,
                    seed=seed,
                    parameters=parameters,
                    authorize=authorized,
                )
            except DrawingError as error:
                return {
                    "state": "rejected"
                    if error.reason in {"content_blocked", "image_request_rejected"}
                    else "unknown",
                    "reason": error.reason,
                    "usage": error.usage,
                    "http_status": error.http_status,
                    "retry_allowed": False,
                    "diagnostics": {
                        "detail": error.detail,
                        "attempts": getattr(error, "attempts", None),
                    },
                }
            except DrawingRequestInvalid:
                return {"state": "not_submitted", "reason": "invalid_request"}
            return {"state": "acknowledged", "creation": creation}

        receipt = _creation_receipt
        if receipt is None:
            receipt = await self.actions.run(
                event,
                event.get_extra("_companion_prepared"),
                "image_generation",
                request,
                create,
                authorize=authorized,
                accounting=self.usage,
                register_task=_register_reply_action,
            )
        confirmed_images = self._confirmed_images(receipt)
        if not confirmed_images:
            result = {
                key: receipt[key]
                for key in (
                    "state",
                    "job_id",
                    "reason",
                    "retry_allowed",
                    "http_status",
                    "creation_items",
                )
                if receipt.get(key) is not None
            } | {
                "phase": "creation",
                "node_id": request["node_id"],
                "model": request["model"],
            }
            if "creation" in receipt:
                result.update(
                    image_count=len(receipt["creation"]["resources"]),
                    pending_count=receipt.get("pending_count", 0),
                )
            return result

        async def allowed_creation():
            if not await authorized():
                return False
            current = await self.actions.status(
                event, receipt["job_id"], namespace="image_generation"
            )
            return self._confirmed_images(current) == confirmed_images

        resources = await self.batches.resolve_resources(
            receipt["job_id"], confirmed_images
        )
        outputs = await asyncio.gather(
            *(
                self.images.artifact_image(
                    event,
                    "drawing",
                    receipt["job_id"] + ":" + str(index),
                    request["configuration_signature"],
                    descriptor,
                    authorize=allowed_creation,
                )
                for index, descriptor in enumerate(resources or ())
            ),
            return_exceptions=True,
        )
        if resources is None or any(
            isinstance(value, BaseException) for value in outputs
        ):
            return {
                "state": "resource_unavailable",
                "phase": "resource",
                "job_id": receipt["job_id"],
            }
        try:
            artifact = await self._publish_artifact(
                event, receipt["job_id"], request, outputs
            )
        except (ValueError, RuntimeError):
            return {
                "state": "unavailable",
                "phase": "artifact",
                "job_id": receipt["job_id"],
            }
        public = {
            "creation_job_id": receipt["job_id"],
            "node_id": request["node_id"],
            "model": request["model"],
            "requested_count": count,
            "image_count": len(outputs),
            "completion": "complete" if len(outputs) == count else "partial",
            "images": [
                {
                    "position": index,
                    "sha256": image.sha256,
                    "width": image.width,
                    "height": image.height,
                    "media_type": image.media_type,
                    "reference": {
                        "namespace": "drawing",
                        "source_id": receipt["job_id"],
                        "revision": artifact["revision"],
                        "position": index,
                    },
                }
                for index, image in enumerate(outputs)
            ],
            "recipient_delivery_confirmed": False,
        }
        if receipt.get("creation_items"):
            public["creation_items"] = receipt["creation_items"]
        pending = receipt.get("pending_count", 0)
        soul = getattr(self.context, "companion_soul", None)
        genes = request.get("soul_injected_genes") or []
        if soul is not None and genes and not _owner_private_event(self.context.companion_configuration, event):
            persona_id = resolve_soul_persona_id(self.context, event=event)
            try:
                for index, image in enumerate(outputs):
                    await soul.aesthetics.evolve_genes(
                        persona_id=persona_id, generated_sha256=image.sha256,
                        injected_tags=genes, verdict="keep" if not pending else "neutral",
                        note="autonomous_life_art" if event is None else "public_art",
                        job_id=f"{receipt['job_id']}:{index}:{image.sha256}",
                    )
            except Exception:
                pass
        if outputs:
            await self._remember_drawing_style(selection, outputs[0], receipt["job_id"], event=event)
        if pending:
            public.update(pending_count=pending, retry_allowed=False)
        if "reference_mode" in request:
            public["reference_mode"] = request["reference_mode"]
        if not deliver:
            if pending:
                return {
                    "state": "unknown",
                    "job_id": receipt["job_id"],
                    "reason": receipt["reason"],
                    **public,
                }
            return {"state": "prepared", **public}

        async def send():
            for image in outputs:
                if not image.path.resolve().is_relative_to(self.images.root.resolve()):
                    return {"state": "not_submitted", "reason": "resource_unavailable"}
                await self.images._disk(
                    self.images._resource_info, image.path, image.sha256
                )
            before = len(event.get_extra("source_deliveries") or [])

            async def final_authority():
                if not await self._allowed(event, request, sending=False) or (
                    authorize is not None and not await authorize()
                ):
                    raise PlatformSendBlocked("Drawing delivery authority changed")

            try:
                async with self.context.sources.delivery_dependencies(
                    event,
                    [
                        {
                            "namespace": "drawing",
                            "source_id": receipt["job_id"],
                            "revision": artifact["revision"],
                        }
                    ],
                ):
                    with bind_outgoing_send_authority(final_authority):
                        await event.send(
                            MessageChain(
                                [Image(file=str(image.path)) for image in outputs],
                                type="image",
                            )
                        )
            except PlatformSendBlocked:
                return {"state": "not_submitted", "reason": "permission_changed"}
            accepted = [
                item
                for item in (event.get_extra("source_deliveries") or [])[before:]
                if item.get("state") == "protocol_accepted"
                and item.get("delivery_kind") == "image"
            ]
            if not accepted:
                return {"state": "unknown", "retry_allowed": False}
            return {
                "state": "acknowledged",
                **public,
                "message_ids": [
                    item["message_id"] for item in accepted if item.get("message_id")
                ],
            }

        delivered = await self.actions.run(
            event,
            event.get_extra("_companion_prepared"),
            "image_delivery",
            {**request, "creation_job_id": receipt["job_id"]},
            send,
            authorize=self._allowed,
            register_task=_register_reply_action,
        )
        # A transport timeout says nothing about the already paid generation.
        # Revalidate the artifact before returning details on a failed send.
        if (
            delivered.get("job_id")
            and delivered.get("state") in {"unknown", "not_submitted", "rejected"}
            and public.get("creation_items")
        ):
            current = await self.status(event, delivered["job_id"])
            if current.get("creation_items"):
                return current
        return delivered | {"phase": "delivery"}

    async def list_recent(self, event, *, limit=5):
        """Discover existing artwork under its original source and window policy.

        Args:
            event: Prepared reader from the original account, window and persona.
            limit: Maximum number of recent available creation jobs.

        Returns:
            Scoped prompt excerpts, actual drawing routes and exact image citations.
        """
        if type(limit) is not int or not 1 <= limit <= 10:
            return {"state": "invalid_arguments", "drawings": []}
        unavailable = {"state": "unavailable", "drawings": []}
        hook = getattr(self.context, "companion_hooks", None)
        authority = self.context.companion
        sources = self.context.sources
        scope, domain = sources._scope(event), authority.domain(event)
        persona = event.get_extra("_trace_persona_id")
        prepared = event.get_extra("_companion_prepared")
        grant = {"persona_id": persona}
        scope_policy = {"payload": {"domain": domain}}
        if (
            hook is None
            or not hook.active
            or event.get_extra("_companion_hook_owner") is not hook
            or not isinstance(prepared, PreparedCompanionInput)
            or not capability_enabled(self.context.companion_configuration, "drawing")
            or not self._policy(event, scope_policy, grant)
        ):
            return unavailable
        try:
            async with authority._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
        except (ValueError, RuntimeError):
            return unavailable

        drawings, checks = [], []
        async with self.actions.database.get_db() as session:
            await session.execute(text("BEGIN"))
            query = (
                select(
                    ExternalActionJob.job_id,
                    ExternalActionJob.created_at,
                    ExternalActionJob.request,
                )
                .join(
                    ExternalSourceHead,
                    ExternalSourceHead.source_id == ExternalActionJob.job_id,
                )
                .where(
                    ExternalActionJob.domain == domain,
                    ExternalActionJob.namespace == "image_generation",
                    ExternalActionJob.state.in_(["acknowledged", "unknown"]),
                    ExternalSourceHead.scope == scope,
                    ExternalSourceHead.namespace == "drawing",
                    ExternalSourceHead.allowed,
                )
                .order_by(ExternalActionJob.created_at.desc(), ExternalActionJob.job_id)
            )
            for job_id, created_at, raw_request in (await session.execute(query)).all():
                source = await sources._read_external_in_session(
                    session, event, "drawing", job_id, checks=checks
                )
                if source.get("state") != "available":
                    continue
                payload = source["payload"]
                if payload.get("source_kind") != "generated_image" or not payload.get(
                    "assets"
                ):
                    continue
                request = json.loads(raw_request)
                drawings.append(
                    {
                        "creation_job_id": job_id,
                        "created_at": created_at,
                        "prompt": request["selection"]["prompt"][:320],
                        "node_id": payload["node_id"],
                        "model": payload["model"],
                        "images": [
                            {
                                "reference": {
                                    "namespace": "drawing",
                                    "source_id": job_id,
                                    "revision": source["revision"],
                                    "position": asset["position"],
                                },
                            }
                            for asset in payload["assets"]
                        ],
                    }
                )
                if len(drawings) == limit:
                    break
            if (
                sources._scope(event) != scope
                or authority.domain(event) != domain
                or event.get_extra("_trace_persona_id") != persona
                or getattr(self.context, "companion_hooks", None) is not hook
                or not hook.active
                or not capability_enabled(
                    self.context.companion_configuration, "drawing"
                )
                or not self._policy(event, scope_policy, grant)
                or not sources._authority_current(event, checks)
            ):
                return unavailable
        return {
            "state": "available",
            "drawings": drawings,
            "life_artworks": await self._life_artworks(event, limit),
        }

    async def _life_artworks(self, event, limit):
        """List saved autonomous life drawings visible to the current window.

        Args:
            event: Prepared reader whose owner and window decide visibility.
            limit: Maximum number of entries to return.

        Returns:
            Entry summaries for life_share_artwork, without local paths or digests.
        """
        config = self.context.companion_configuration
        if not life_settings(config)["life_enabled"]:
            return []
        database = self.context.companion.database
        owner_private = _owner_private_event(config, event)
        if not (owner_private or event.get_group_id()):
            return []
        restricted = (
            set()
            if owner_private
            else private_artwork_ids(await read_life_state(database))
        )
        rows = await list_life_entries(database, kinds="create_art", limit=limit * 4)
        artworks = []
        for row in rows:
            artwork = _life_artwork(row)
            if not artwork or not life_artwork_visible(row, owner_private, restricted):
                continue
            artworks.append(
                {
                    "entry_id": row["entry_id"],
                    "occurred_at": row.get("occurred_at", ""),
                    "title": row.get("title", ""),
                    "activity": row.get("activity", ""),
                    "prompt": str(artwork.get("prompt", ""))[:200],
                }
            )
            if len(artworks) == limit:
                break
        return artworks

    async def status(self, event, job_id):
        """Read current authorized metadata without repeating any external work.

        Args:
            event: Current actual source-bound event and selected persona.
            job_id: Exact creation/delivery job identity from a previous receipt.

        Returns:
            Sanitized actual state and known dimensions, without private descriptors.
        """
        if not isinstance(job_id, str) or not job_id:
            return {"state": "unavailable"}
        async with self.actions.database.get_db() as session:
            job = await session.get(ExternalActionJob, job_id)
            if (
                job is None
                or job.domain != self.context.companion.domain(event)
                or job.namespace not in {"image_generation", "image_delivery"}
            ):
                return {"state": "unavailable"}
            request, namespace = json.loads(job.request), job.namespace
        hook = getattr(self.context, "companion_hooks", None)
        prepared = event.get_extra("_companion_prepared")
        if (
            hook is None
            or not hook.active
            or event.get_extra("_companion_hook_owner") is not hook
            or not isinstance(prepared, PreparedCompanionInput)
            or not self._policy(
                event,
                {"payload": {"domain": request["domain"]}},
                {"persona_id": event.get_extra("_trace_persona_id")},
            )
        ):
            return {"state": "unavailable"}
        try:
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
            for reference in request["selection"]["references"]:
                await self.images._reference(
                    event,
                    reference["namespace"],
                    reference["source_id"],
                    reference["revision"],
                    reference["position"],
                )
        except (ValueError, RuntimeError):
            return {"state": "unavailable"}
        creation_id = request.get("creation_job_id", job_id)
        async with self.actions.database.get_db() as session:
            artifact = await session.get(
                ExternalSourceHead,
                (self.context.sources._scope(event), "drawing", creation_id),
            )
        source = None
        if artifact is not None:
            source = await self.context.sources.read_external_source(
                event, "drawing", creation_id
            )
            if source.get("state") != "available":
                return {"state": "unavailable"}
        receipt = await self.actions.status(event, job_id, namespace=namespace)
        if receipt["state"] == "unavailable":
            return receipt
        result = {
            key: receipt[key]
            for key in (
                "state",
                "job_id",
                "reason",
                "retry_allowed",
                "http_status",
                "creation_job_id",
                "creation_items",
                "node_id",
                "model",
                "requested_count",
                "image_count",
                "pending_count",
                "completion",
                "images",
                "message_ids",
                "recipient_delivery_confirmed",
            )
            if receipt.get(key) is not None
        }
        result["phase"] = "creation" if namespace == "image_generation" else "delivery"
        if namespace == "image_generation":
            result.update(node_id=request["node_id"], model=request["model"])
        if "creation" in receipt:
            result.update(
                requested_count=request["selection"]["count"],
                image_count=len(receipt["creation"]["resources"]),
                usage=receipt["creation"].get("usage"),
            )
        if source is not None and "images" not in result:
            assets = source["payload"]["assets"]
            requested = request["selection"]["count"]
            result.update(
                creation_job_id=creation_id,
                requested_count=requested,
                image_count=len(assets),
                completion="complete" if len(assets) == requested else "partial",
                images=[
                    {
                        **{
                            key: asset[key]
                            for key in (
                                "position",
                                "sha256",
                                "width",
                                "height",
                                "media_type",
                            )
                        },
                        "reference": {
                            "namespace": "drawing",
                            "source_id": creation_id,
                            "revision": source["revision"],
                            "position": asset["position"],
                        },
                    }
                    for asset in assets
                ],
            )
            if namespace == "image_delivery":
                result["recipient_delivery_confirmed"] = False
                generation = await self.actions.status(
                    event, creation_id, namespace="image_generation"
                )
                if generation.get("creation_items"):
                    result["creation_items"] = generation["creation_items"]
        return result

    async def search_artists(self, event, query="", *, kind="all", limit=5, offset=0):
        """Read current explicit local artist metadata without a model request.

        Args:
            event: Source-bound actual host event and selected persona.
            query: Literal name/style/alias phrase; no automatic selection occurs.
            kind: Artist, combo or all.
            limit: Original catalog page size, one through twenty.
            offset: Exact next-page offset.

        Returns:
            Public catalog metadata with actual provenance, or unavailability.
        """
        hook = getattr(self.context, "companion_hooks", None)
        prepared = event.get_extra("_companion_prepared")
        try:
            if (
                hook is None
                or not hook.active
                or event.get_extra("_companion_hook_owner") is not hook
                or not isinstance(prepared, PreparedCompanionInput)
            ):
                return {"state": "unavailable"}
            source = {"payload": {"domain": self.context.companion.domain(event)}}
            grant = {"persona_id": event.get_extra("_trace_persona_id")}
            if not self._policy(event, source, grant):
                return {"state": "permission_denied"}
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
            configuration = self.context.companion_configuration["drawing"]
            directory = configuration.get("artist_catalog_dir") or str(
                Path(get_astrbot_data_path()) / "companion/artist_catalog"
            )
            path = Path(directory)
            if not path.is_absolute():
                path = Path(get_astrbot_data_path()).parent / path
            if self._catalog is None or self._catalog.directory != path:
                self._catalog = DrawingCatalog(path)
            catalog = self._catalog
            result = await self.images._disk(
                lambda: catalog.search(query, kind=kind, limit=limit, offset=offset)
            )
            if self._catalog is not catalog or not self._policy(event, source, grant):
                return {"state": "unavailable"}
            async with self.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
            return result
        except (ValueError, RuntimeError, OSError):
            return {"state": "unavailable"}

    async def command(self, event, command):
        """Delegate the original command to its native source-bound consumer.

        Args:
            event: Actual original host command event.
            command: Locally recognized mode and complete original raw payload.

        Returns:
            Actual creation/resource/delivery receipt without another model call.
        """
        return await run_drawing_command(self, event, command)

    async def close(self):
        """Close admission; the shared action/resource owners drain actual work."""
        self._closed = True
        if (
            self.context.sources.external_source_policies.get("drawing")
            is self._source_policy
        ):
            self.context.sources.external_source_policies.pop("drawing")
