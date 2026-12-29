"""Staged first-party adapter; installed only after whole-instance acceptance."""

import asyncio
import base64
import copy
import hashlib
import io
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import AsyncExitStack
from datetime import UTC, date, datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import mcp.types
from PIL import Image, ImageOps, features
from starlette.responses import Response

# isort: split
from astrbot.api.event import filter
from astrbot.api.star import Star
from astrbot.api.web import file_response, json_response, request, stream_response
from astrbot.core.agent.message import SourceReference, TextPart, VideoSelection
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.agent.tool_result import HostToolResult
from astrbot.core.companion import workspace_settings
from astrbot.core.companion.command_input import prepare_command_input
from astrbot.core.companion.consolidation_schedule import HostConsolidationSchedule
from astrbot.core.companion.diary import (
    name_panel_diary_title,
    read_panel_diaries,
    read_panel_diary,
)
from astrbot.core.companion.drawing import DRAWING_TOOL_DEFINITIONS
from astrbot.core.companion.evidence import extends_preparation
from astrbot.core.companion.group_signin import HostGroupSignin
from astrbot.core.companion.group_signin_commands import run_group_signin_command
from astrbot.core.companion.group_signin_schedule import HostGroupSigninSchedule
from astrbot.core.companion.life import (
    LIFE_DOMAIN,
    life_settings,
    list_life_entries,
    read_life_overview,
    update_life_interests,
    update_life_shares,
)
from astrbot.core.companion.lifecycle import CompanionLifecycle
from astrbot.core.companion.likes import (
    LIKE_TOOL_DEFINITIONS,
    HostLikes,
)
from astrbot.core.companion.likes_commands import (
    _LIKE_CMD_RE,
    run_like_command,
    run_profile_list_command,
    run_subscription_command,
)
from astrbot.core.companion.likes_daily import HostLikesDaily
from astrbot.core.companion.management import (
    list_authorized_windows,
    read_companion_status,
)
from astrbot.core.companion.memes import MEME_TOOL_DEFINITIONS, HostMemes
from astrbot.core.companion.memory_tools import (
    MEMORY_TOOL_DEFINITIONS,
    CompanionMemoryTools,
)
from astrbot.core.companion.model_routes import read_model_routes
from astrbot.core.companion.participation import strip_non_speaker_supplements
from astrbot.core.companion.poke import POKE_TOOL_DEFINITIONS, HostPoke
from astrbot.core.companion.poke_commands import run_poke_command
from astrbot.core.companion.poke_timer import HostPokeTimer
from astrbot.core.companion.proactive_schedule import (
    PROACTIVE_STATE_KEY,
    HostProactiveSchedule,
)
from astrbot.core.companion.reflections import read_reflections
from astrbot.core.companion.self_recall import SELF_RECALL_TOOL, OwnMessageRecall
from astrbot.core.companion.settings import (
    capability_enabled,
    configured_flag,
)
from astrbot.core.companion.shared_memory_commands import (
    SharedMemoryCommandFilter,
    run_shared_memory_command,
)
from astrbot.core.companion.speech import VOICE_TOOL_DEFINITIONS, HostSpeech
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.db.po import CompanionHead, CompanionRevision
from astrbot.core.drawing_options import (
    drawing_selection,
    parse_command,
)
from astrbot.core.external_parser.commands import run_parser_control_command
from astrbot.core.external_parser.failures import failure_message
from astrbot.core.external_parser.service import HostParser
from astrbot.core.external_pixiv.commands import (
    parse_natural_pixiv_query,
    run_pixiv_command,
    should_auto_trigger_pixiv,
)
from astrbot.core.external_pixiv.service import HostPixivService
from astrbot.core.external_qzone.actions import (
    QZONE_ACTION_TOOL_DEFINITIONS,
    HostQzoneActions,
)
from astrbot.core.external_qzone.automation import HostQzoneAutomation
from astrbot.core.external_qzone.review_commands import (
    run_publication_command,
    run_review_command,
    run_submission_command,
)
from astrbot.core.external_qzone.service import QZONE_TOOL_DEFINITIONS, HostQzoneService
from astrbot.core.external_search import SEARCH_TOOL_DEFINITIONS, HostSearch
from astrbot.core.message.components import Plain, Reply
from astrbot.core.message.message_event_result import (
    MessageChain,
    ResponseSendReceipt,
    ResultContentType,
)
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.search_commands import run_search_command
from astrbot.core.source_audio import AUDIO_TOOL_DEFINITIONS
from astrbot.core.source_manager import SourceObservation
from astrbot.core.source_visuals import VIDEO_TOOL_DEFINITIONS
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.tools.computer_tools.util import LOCAL_NETWORK_POLICY_NOTICE

from .desk_mri_api import DeskMriApiMixin

_LOCAL_COMPUTER_TOOL_NAMES = frozenset(
    {
        "astrbot_execute_shell",
        "astrbot_shell_session",
        "astrbot_execute_python",
        "astrbot_file_read_tool",
        "astrbot_file_write_tool",
        "astrbot_file_edit_tool",
        "astrbot_grep_tool",
    }
)
_QZONE_TOOL_NAMES = frozenset(
    tool["name"]
    for tool in (*QZONE_TOOL_DEFINITIONS, *QZONE_ACTION_TOOL_DEFINITIONS)
)
class PluginPixivAutoTriggerFilter(filter.CustomFilter):
    """Adapt the shared Pixiv gate to the host's CustomFilter constructor/API."""

    def __init__(self, raise_error: bool = True) -> None:
        self.raise_error = raise_error

    def filter(self, event, cfg=None) -> bool:
        return should_auto_trigger_pixiv(event)


_LOCAL_MODE_PROMPT_RE = re.compile(
    r"Local computer tools are available subject to your role's file and "
    r"execution permissions\.[^\n]*?ordinary long-running commands\.",
    re.DOTALL,
)
_SKILLS_PROMPT_RE = re.compile(
    r"## Skills\n\nYou have specialized skills — reusable instruction bundles "
    r"stored in `SKILL\.md` files\..*?7\. \*\*Failure handling\*\* — If a skill "
    r"cannot be applied, state the issue clearly and continue with the best "
    r"alternative\.",
    re.DOTALL,
)
_LOCAL_NETWORK_POLICY_RE = re.compile(re.escape(LOCAL_NETWORK_POLICY_NOTICE))


def _strip_prompt_block(prompt: str, pattern: re.Pattern[str]) -> str:
    while (match := pattern.search(prompt)) is not None:
        prefix = prompt[: match.start()].rstrip("\n")
        suffix = prompt[match.end() :].lstrip("\n")
        if prefix and suffix:
            prompt = f"{prefix}\n\n{suffix}"
        elif prefix:
            prompt = f"{prefix}\n" if prompt.endswith("\n") else prefix
        else:
            prompt = suffix
    return prompt


def _member_local_execution_allowed(provider_settings: Mapping[str, object]) -> bool:
    permissions = provider_settings.get("computer_use_local_permissions")
    if isinstance(permissions, Mapping):
        member_policy = permissions.get("member")
        if not isinstance(member_policy, Mapping):
            return False
        filesystem_scope = member_policy.get("filesystem_scope", "workspace")
        if filesystem_scope not in {"none", "workspace", "host"}:
            filesystem_scope = "workspace"
        return (
            filesystem_scope != "none"
            and member_policy.get("allow_execution", False) is True
        )
    return not provider_settings.get("computer_use_require_admin", True)


class CompanionTool(FunctionTool):
    """Retain the real plugin module as original tool lifecycle ownership."""


class _QzoneToolArgumentsError(ValueError):
    """An explicit validation rejection from the QQ-space tool adapter."""


def _qzone_tool_arguments(handler):
    @wraps(handler)
    async def invoke(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except _QzoneToolArgumentsError as error:
            result = {"state": "invalid_arguments", "reason": str(error)}
            return HostToolResult(
                isError=True,
                structuredContent=result,
                content=[
                    mcp.types.TextContent(
                        type="text", text=json.dumps(result, ensure_ascii=False)
                    )
                ],
            )

    return invoke


_LIFE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_MEME_THUMBNAIL_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}
_MEME_THUMBNAIL_MAX_EDGE = 320
_MEME_THUMBNAIL_LRU_MAX_ITEMS = 600
_MEME_THUMBNAIL_LRU_MAX_BYTES = 24 * 1024 * 1024
_MEME_SNAPSHOT_TTL_SECONDS = 30.0
_MEME_FORMAT_MEDIA_TYPES = {
    "GIF": "image/gif",
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "JPG": "image/jpeg",
    "WEBP": "image/webp",
}
_MEME_EXT_MEDIA_TYPES = {
    ".gif": "image/gif",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _build_meme_pack_snapshot(owner, pack_id):
    """Build an exact entry_id -> (entry, revision) map for one installed pack."""
    catalog = owner.catalog
    indexer = owner.semantic.indexer
    owner.jobs.configuration(pack_id)
    snapshot = catalog.snapshot(installed_pack=pack_id)
    categories = {
        category: description
        for pack, category, description in snapshot.category_definitions
        if pack == pack_id
    }
    folder = catalog.root / "semantic_indexes" / pack_id
    selector = folder / "index_manifest.json"
    manifest = catalog._read_json(selector)
    if not catalog._owned(selector) or (selector.exists() and not manifest):
        raise ValueError("Selected library metadata is invalid")
    metadata, _digest, _legacy = indexer.metadata(pack_id, manifest)
    entries = {}
    for entry in snapshot.entries:
        relative = f"memes/{entry.category}/{entry._filename}"
        identity = hashlib.sha256(
            f"{entry.sha256}\0{entry.category}\0{relative}".encode()
        ).hexdigest()
        raw = metadata["images"].get(identity)
        row = raw if isinstance(raw, dict) else {}
        revision = hashlib.sha256(
            json.dumps(
                [identity, row, categories], ensure_ascii=False, sort_keys=True
            ).encode()
        ).hexdigest()
        entries[identity] = (entry, revision)
    return entries


def _render_meme_thumbnail(owner, pack_id, entry):
    """Validate and render a single-frame thumbnail for one verified meme entry."""
    path = owner.catalog.entry_path(entry, installed_pack=pack_id)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != entry.sha256:
        raise ValueError("Selected entry bytes changed")
    with Image.open(io.BytesIO(raw)) as img:
        img.seek(0)
        animated = bool(getattr(img, "is_animated", False))
        source_media_type = _MEME_FORMAT_MEDIA_TYPES.get(
            (img.format or "").upper()
        ) or _MEME_EXT_MEDIA_TYPES.get(path.suffix.lower())
        if not source_media_type:
            raise ValueError("Unsupported meme image format")
        frame = ImageOps.exif_transpose(img)
        try:
            has_alpha = (
                frame.mode in {"RGBA", "LA"}
                or (frame.mode == "P" and "transparency" in frame.info)
                or "transparency" in frame.info
            )
            converted = frame.convert("RGBA" if has_alpha else "RGB")
        finally:
            if frame is not img:
                frame.close()
        try:
            converted.thumbnail(
                (_MEME_THUMBNAIL_MAX_EDGE, _MEME_THUMBNAIL_MAX_EDGE),
                Image.Resampling.LANCZOS,
            )
            output = io.BytesIO()
            if features.check("webp"):
                converted.save(output, format="WEBP", quality=80, method=4)
                media_type = "image/webp"
            else:
                if converted.mode == "RGBA":
                    background = Image.new("RGB", converted.size, (255, 255, 255))
                    background.paste(converted, mask=converted.getchannel("A"))
                    try:
                        background.save(output, format="JPEG", quality=82)
                    finally:
                        background.close()
                else:
                    converted.convert("RGB").save(output, format="JPEG", quality=82)
                media_type = "image/jpeg"
            width, height = converted.size
        finally:
            converted.close()
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return {
        "state": "available",
        "image": f"data:{media_type};base64,{encoded}",
        "media_type": media_type,
        "source_media_type": source_media_type,
        "animated": animated,
        "width": width,
        "height": height,
    }


def _resolve_safe_life_media_paths(root: Path, artifacts: list[dict]) -> set[tuple[str, str]]:
    """Resolve a bounded overview batch on one worker thread."""
    try:
        resolved_root = root.resolve()
    except OSError:
        return set()
    safe_pairs = set()
    for artifact in artifacts:
        raw_path = artifact.get("path")
        digest = artifact.get("sha256", "")
        if (
            isinstance(raw_path, str)
            and isinstance(digest, str)
            and re.fullmatch(r"[a-f0-9]{64}", digest)
            and _resolve_safe_life_media_path(
                root, raw_path, digest, resolved_root=resolved_root
            )
            is not None
        ):
            safe_pairs.add((raw_path, digest))
    return safe_pairs


def _resolve_safe_life_media_path(
    root: Path,
    raw_path: object,
    recorded_digest: str = "",
    *,
    resolved_root: Path | None = None,
) -> Path | None:
    """Resolve an existing life image confined to its image cache."""
    if not isinstance(raw_path, str) or not raw_path:
        return None
    try:
        path = Path(raw_path)
        if not path.is_absolute() or ".." in path.parts:
            return None
        base_root = resolved_root if resolved_root is not None else root.resolve()
        if path.drive.lower() != base_root.drive.lower():
            return None
        resolved = path.resolve(strict=True)
        extension = resolved.suffix.lower()
        if (
            not resolved.is_relative_to(base_root)
            or not resolved.is_file()
            or extension not in {".media", ".jpg", ".jpeg", ".png", ".webp", ".gif"}
            or (
                extension == ".media"
                and recorded_digest
                and resolved.stem != recorded_digest
            )
        ):
            return None
        return resolved
    except (OSError, ValueError):
        return None


class CompanionPageApi(DeskMriApiMixin):
    """Expose local state through the original AstrBot dashboard registry."""

    def __init__(self, plugin):
        self.plugin = plugin
        self._management_configuration = self._management_policy
        self._meme_thumb_cache = OrderedDict()
        self._meme_thumb_cache_bytes = 0
        self._meme_snapshot_cache = {}
        self._meme_snapshot_locks = {}
        self._meme_pack_generation = {}
        self._settings_reload_failed = False
        self._applied_revisions: dict[str, str] = {}

    def register_routes(self):
        """Register local job controls under the original dashboard authentication."""
        register_web_api = getattr(self.plugin.context, "register_web_api", None)
        if callable(register_web_api) and hasattr(self.plugin.context, "registered_web_apis"):

            def register(
                route,
                handler,
                methods,
                description,
                *,
                stream_body=False,
                stale_headers=None,
            ):
                headers_for_stale = (
                    _LIFE_HEADERS if stale_headers is None else stale_headers
                )

                @wraps(handler)
                async def guarded(**kwargs):
                    if self.plugin.page_api is not self:
                        return json_response(
                            {"state": "unavailable"},
                            status_code=409,
                            headers=headers_for_stale,
                        )
                    return await handler(**kwargs)

                guarded._astrbot_stream_body = stream_body
                register_web_api(route, guarded, methods, description)

            register(
                "/astrbot_plugin_cat_companion/page/presence",
                self.page_presence,
                ["GET"],
                "Lightweight companion presence status for the host pulse bar",
                stale_headers={
                    "Cache-Control": "private, no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )

            register(
                "/astrbot_plugin_cat_companion/page/status",
                self.status,
                ["GET"],
                "Unified companion lifecycle status",
            )
            register(
                "/astrbot_plugin_cat_companion/page/model-routes",
                self.model_routes,
                ["GET"],
                "Read model assignments and provider names",
            )
            register(
                "/astrbot_plugin_cat_companion/page/settings",
                self.settings,
                ["GET", "POST"],
                "Read and save scoped companion settings",
            )
            register(
                "/astrbot_plugin_cat_companion/page/records",
                self.inspect_record,
                ["GET"],
                "Read one authorized original source or memory",
            )
            register(
                "/astrbot_plugin_cat_companion/page/records",
                self.correct_record,
                ["POST"],
                "Explicit source or memory correction",
            )
            register(
                "/astrbot_plugin_cat_companion/page/windows",
                self.windows,
                ["GET"],
                "Authorized conversation windows and unknown-task counts",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memory/index",
                self.manage_memory_index,
                ["POST"],
                "Verify or rebuild scoped local memory indexes",
            )
            register(
                "/astrbot_plugin_cat_companion/page/thoughts",
                self.thoughts,
                ["GET"],
                "Read local companion reflections and retained thoughts",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memory/diaries",
                self.memory_diaries,
                ["GET"],
                "Read-only retained original diary library",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memory/diaries/detail",
                self.memory_diary_detail,
                ["GET"],
                "Exact retained original diary revision",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memory/diaries/title",
                self.memory_diary_title,
                ["POST"],
                "Generate a title for an exact companion diary revision",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memes/libraries",
                self.meme_libraries,
                ["GET"],
                "Installed library metadata and original workflow handles",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memes/jobs",
                self.meme_job_status,
                ["GET"],
                "Original library workflow status",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memes/jobs",
                self.meme_job_control,
                ["POST"],
                "Explicit installed-library start, pause and resume",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memes/entries",
                self.meme_entries,
                ["GET"],
                "Current installed-library descriptions and edit revisions",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memes/entries",
                self.meme_entry_control,
                ["POST"],
                "Explicit exact-revision description or category correction",
            )
            register(
                "/astrbot_plugin_cat_companion/page/memes/entry-image",
                self.meme_entry_image,
                ["GET"],
                "Complete original for the selected revision",
            )
            register(
                "/astrbot_plugin_cat_companion/page/qzone/drafts",
                self.qzone_drafts,
                ["GET"],
                "Current configured persona's actual QQ-space drafts",
            )
            register(
                "/astrbot_plugin_cat_companion/page/qzone/drafts",
                self.qzone_draft_control,
                ["POST"],
                "Explicit current-version draft review",
            )
            register(
                "/astrbot_plugin_cat_companion/page/qzone/draft-image",
                self.qzone_draft_image,
                ["GET"],
                "Exact saved original draft image",
            )
            for action, handler, method, description in (
                (
                    "overview",
                    self.life_overview,
                    "GET",
                    "Read autonomous life and its schedule",
                ),
                (
                    "trigger",
                    self.life_trigger,
                    "POST",
                    "Request one autonomous planning pass",
                ),
                (
                    "interests",
                    self.life_interests,
                    "POST",
                    "Update active life interests",
                ),
                (
                    "shares",
                    self.life_shares,
                    "POST",
                    "Dismiss pending life shares",
                ),
                (
                    "artifact",
                    self.life_artifact,
                    "GET",
                    "Read a recorded autonomous drawing",
                ),
            ):
                register(
                    f"/astrbot_plugin_cat_companion/page/life/{action}",
                    handler,
                    [method],
                    description,
                )

            for route, handler, method, description in (
                ("/astrbot_plugin_cat_companion/page/desk/state", self.page_desk_state, "GET", "Shared desk and ambient projection"),
                ("/astrbot_plugin_cat_companion/page/desk/capsules", self.page_desk_capsules, "GET", "List private desk envelopes"),
                ("/astrbot_plugin_cat_companion/page/desk/capsule/seal", self.page_desk_capsule_seal, "POST", "Seal a private desk envelope"),
                ("/astrbot_plugin_cat_companion/page/desk/capsule/open", self.page_desk_capsule_open, "POST", "Open a private desk envelope"),
                ("/astrbot_plugin_cat_companion/page/desk/capsule/archive", self.page_desk_capsule_archive, "POST", "Archive a private desk envelope"),
                ("/astrbot_plugin_cat_companion/page/desk/ritual", self.page_desk_ritual, "POST", "Leave an owner micro-ritual on the desk"),
                ("/astrbot_plugin_cat_companion/page/desk/drop", self.page_desk_drop, "POST", "Drop a note, link or validated photo"),
                ("/astrbot_plugin_cat_companion/page/desk/qq-references", self.page_desk_qq_references, "GET", "Choose verified current owner QQ sources for a note"),
                ("/astrbot_plugin_cat_companion/page/desk/cat-reply", self.page_desk_cat_reply, "POST", "Create a handwritten cat reply"),
                ("/astrbot_plugin_cat_companion/page/desk/pin-dream", self.page_desk_pin_dream, "POST", "Pin a private dream card"),
                ("/astrbot_plugin_cat_companion/page/desk/media", self.page_desk_media, "GET", "Read one digest-pinned desk photo"),
                ("/astrbot_plugin_cat_companion/page/desk/item_action", self.page_desk_item_action, "POST", "Pin, move or dismiss a desk item"),
                ("/astrbot_plugin_cat_companion/page/mri/snapshot", self.page_mri_snapshot, "GET", "Read-only memory constellation and telemetry"),
                ("/astrbot_plugin_cat_companion/page/vitality/share-preview", self.page_vitality_share_preview, "GET", "Read-only owner share preview"),
                ("/astrbot_plugin_cat_companion/page/vitality/pulse", self.page_vitality_pulse, "GET", "Read-only daily vitality pulse"),
                ("/astrbot_plugin_cat_companion/page/mri/whatif", self.page_mri_whatif, "POST", "Read-only memory dry-run simulator"),
                ("/astrbot_plugin_cat_companion/page/mri/dream-now", self.page_mri_dream_now, "POST", "Synthesize a private REM dream postcard"),
                ("/astrbot_plugin_cat_companion/page/ambient/state", self.page_ambient_state, "GET", "Read localhost ambient switch and token"),
                ("/astrbot_plugin_cat_companion/page/ambient/toggle", self.page_ambient_toggle, "POST", "Set ambient master switch"),
                ("/astrbot_plugin_cat_companion/page/ambient/signal", self.page_ambient_signal, "POST", "Accept a token-authenticated ambient signal"),
                ("/astrbot_plugin_cat_companion/page/live-revision", self.page_live_revision, "GET", "Lightweight live revision counter for Desk/MRI"),
                ("/astrbot_plugin_cat_companion/page/events", self.page_live_events, "GET", "Server-Sent Events live stream for Desk/MRI"),
                ("/astrbot_plugin_cat_companion/page/experience/detail", self.page_experience_detail, "GET", "Read-only co-created experience and exhibition projection"),
            ):
                register(route, handler, [method], description, stream_body=method == "POST")

    async def thoughts(self):
        """Show authored and retained reflections to the original local user."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        if not self._management_policy()["enabled"]:
            return json_response({"state": "unavailable"}, status_code=409)
        try:
            result = await read_reflections(self.plugin.context.sources.database)
        except (ValueError, RuntimeError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        if not self._management_policy()["enabled"]:
            return json_response({"state": "unavailable"}, status_code=409)
        return json_response(result, headers={"Cache-Control": "no-store"})

    def _life_page_guard(self):
        """Require the original authenticated dashboard operator and live owner."""
        if not request.username:
            return json_response(
                {"state": "unauthenticated"}, status_code=401, headers=_LIFE_HEADERS
            )
        if not self._management_policy()["enabled"]:
            return json_response(
                {"state": "unavailable"}, status_code=409, headers=_LIFE_HEADERS
            )
        return None

    def _life_schedule_enabled(self):
        config = self.plugin.context.companion_configuration
        proactive = config.get("proactive")
        return (
            isinstance(proactive, Mapping)
            and proactive.get("enabled") is True
            and capability_enabled(config, "proactive")
        )

    def _quiet_hours_active(self):
        """Report quiet hours without mutating policy or scheduler state."""
        config = self.plugin.context.companion_configuration
        raw = config.get("proactive", {}) if isinstance(config, Mapping) else {}
        if not isinstance(raw, Mapping):
            raw = {}
        start, end = raw.get("quiet_hours_start", 0), raw.get("quiet_hours_end", 8)
        if type(start) is not int or type(end) is not int or not 0 <= start < 24 or not 0 <= end < 24:
            return False
        tz = None
        get_cfg = getattr(self.plugin.context, "get_config", None)
        if callable(get_cfg):
            try:
                raw_tz = (get_cfg() or {}).get("timezone")
                if isinstance(raw_tz, str) and raw_tz.strip():
                    from zoneinfo import ZoneInfo

                    tz = ZoneInfo(raw_tz.strip())
            except Exception:
                tz = None
        now = datetime.now(tz) if tz is not None else datetime.now().astimezone()
        if start <= end:
            return start <= now.hour < end
        return now.hour >= start or now.hour < end

    async def _life_overview(
        self,
        *,
        limit=25,
        day=None,
        kind=None,
        entries_only=False,
        before=None,
        desk_entries=None,
    ):
        """Project private scheduler state and recorded artwork for the console.

        Args:
            limit: Maximum number of most recent visible life entries.
            day: Optional exact local calendar date.
            kind: Optional exact stored entry kind.
            entries_only: Project the same recent artwork for the desk without
                computing lifetime totals, schedule or a second presence snapshot.

        Returns:
            Projected entries and, for the full overview, state, counts and settings.
        """
        context = self.plugin.context
        database = context.companion.database
        images = getattr(context, "companion_images", None)
        filtered = day is not None or kind is not None or before is not None
        result = {}
        if not entries_only:
            result = await read_life_overview(
                database,
                limit=0 if filtered else limit,
                include_owner_scene=True,
                context=context,
            )
            _, mood = await self._owner_presence(
                self._persona_id(), {"timestamp": time.time()}, state=result["state"]
            )
            if isinstance(mood.get("energy"), (int, float)):
                result["state"]["energy"] = round(mood["energy"] * 100)
        if entries_only and not filtered and limit == 20 and desk_entries is not None:
            result["entries"] = desk_entries
        elif filtered or entries_only:
            result["entries"] = await list_life_entries(
                database,
                limit=limit,
                day=day,
                kinds=kind,
                include_owner_scene=True,
                history=not entries_only,
                before=before,
            )
        if entries_only:
            result["entries"] = [
                entry
                for entry in result["entries"]
                if not (
                    entry.get("kind") == "create_art" and entry.get("desk_by_choice")
                )
            ]
        entries = result["entries"]
        candidate_artifacts = [
            artifact
            for entry in entries
            if entry.get("kind") in {"create_art", "explore_pixiv"}
            and entry.get("outcome") == "completed"
            for artifact in entry.get("artifacts", [])
        ]
        safe_pairs = (
            await asyncio.to_thread(
                _resolve_safe_life_media_paths, images.root, candidate_artifacts
            )
            if images is not None and candidate_artifacts
            else set()
        )
        for entry in entries:
            kind_name = entry.get("kind")
            completed_visual = (
                kind_name in {"create_art", "explore_pixiv"}
                and entry.get("outcome") == "completed"
            )
            projected = []
            artifacts = entry.get("artifacts", [])
            for index, artifact in enumerate(artifacts):
                raw_path = artifact.pop("path", None)
                artifact.pop("preview_url", None)
                artifact.pop("lightbox_url", None)
                digest = artifact.get("sha256", "")
                if (
                    completed_visual
                    and raw_path
                    and isinstance(digest, str)
                    and re.fullmatch(r"[a-f0-9]{64}", digest)
                    and (raw_path, digest) in safe_pairs
                ):
                    preview_query = urlencode(
                        {
                            "entry_id": entry["entry_id"],
                            "index": index,
                            "sha256": digest,
                        }
                    )
                    lightbox_query = urlencode(
                        {
                            "entry_id": entry["entry_id"],
                            "index": index,
                            "sha256": digest,
                            "format": "lightbox",
                        }
                    )
                    preview_url = f"page/life/artifact?{preview_query}"
                    lightbox_url = f"page/life/artifact?{lightbox_query}"
                    artifact["preview_url"] = preview_url
                    artifact["lightbox_url"] = lightbox_url
                    projected.append((artifact, preview_url, lightbox_url))
            evidences = entry.get("evidence", [])
            for evidence in evidences:
                evidence.pop("preview_url", None)
                evidence.pop("lightbox_url", None)
                url = evidence.pop("url", None)
                if isinstance(url, str):
                    try:
                        parts = urlsplit(url)
                        if (
                            parts.scheme in {"http", "https"}
                            and parts.hostname
                            and parts.username is None
                            and parts.password is None
                        ):
                            evidence["url"] = url
                    except ValueError:
                        pass
            if kind_name == "explore_pixiv" and entry.get("outcome") == "completed" and evidences:
                for artifact, preview_url, lightbox_url in projected:
                    ev_idx = artifact.get("evidence_index")
                    target_ev = None
                    if type(ev_idx) is int and 0 <= ev_idx < len(evidences):
                        target_ev = evidences[ev_idx]
                    else:
                        art_pid = artifact.get("pid", "")
                        art_page = artifact.get("image_page")
                        if isinstance(art_pid, str) and art_pid:
                            target_ev = next(
                                (
                                    ev_row
                                    for ev_row in evidences
                                    if ev_row.get("pid") == art_pid
                                    and (
                                        art_page is None
                                        or ev_row.get("image_page") == art_page
                                    )
                                    and "preview_url" not in ev_row
                                ),
                                None,
                            )
                    if target_ev is not None:
                        target_ev["preview_url"] = preview_url
                        target_ev["lightbox_url"] = lightbox_url
        if entries_only:
            return result
        preference = await database.get_preference(*PROACTIVE_STATE_KEY)
        schedule = getattr(preference, "value", None)
        schedule = schedule if isinstance(schedule, Mapping) else {}
        stamp, count = schedule.get("next_think_at"), schedule.get("daily_count")
        result["schedule"] = {
            "enabled": self._life_schedule_enabled(),
            "next_think_at": stamp
            if type(stamp) in {int, float} and 0 < stamp < 253_402_300_799
            else None,
            "last_outcome": schedule.get("last_outcome", "")[:64]
            if isinstance(schedule.get("last_outcome"), str)
            else "",
            "day": schedule.get("day", "")[:10]
            if isinstance(schedule.get("day"), str)
            else "",
            "daily_count": count if type(count) is int and count >= 0 else 0,
        }
        result["schedule"]["quiet_hours_active"] = self._quiet_hours_active()
        result["quiet_hours_active"] = result["schedule"]["quiet_hours_active"]
        result["settings"] = life_settings(context.companion_configuration)
        return result

    async def life_overview(self):
        """Read the current life state and requested slice of the local timeline."""
        if (denied := self._life_page_guard()) is not None:
            return denied
        limit = max(1, min(100, request.query.get("limit", 25, type=int)))
        day, kind = request.query.get("day"), request.query.get("kind")
        cursor = request.query.get("cursor")
        before = None
        try:
            if cursor:
                if not isinstance(cursor, str) or len(cursor) > 512:
                    raise ValueError("Invalid cursor")
                date_text, _, identity = cursor.partition("|")
                instant = datetime.fromisoformat(date_text)
                if instant.tzinfo is None or not identity or len(identity) > 128:
                    raise ValueError("Invalid cursor")
                before = instant.timestamp(), identity
            if day is not None and date.fromisoformat(day).isoformat() != day:
                raise ValueError("Life entry date must be an ISO calendar date")
            if kind is not None and not 0 < len(kind) <= 64:
                raise ValueError("Life entry kind is invalid")
        except (ValueError, OverflowError, OSError):
            return json_response(
                {"state": "invalid_request"}, status_code=400, headers=_LIFE_HEADERS
            )
        try:
            from astrbot.core.companion.interest_history import interest_paths

            from .desk_mri_api import _obsession_projection

            paged = cursor is not None or request.query.get("paged") == "1"
            result = await self._life_overview(
                limit=limit + int(paged), day=day, kind=kind, before=before
            )
            if kind in (None, "共同经历"):
                from astrbot.core.companion.life import (
                    merge_chat_scenes,
                    shared_chat_scenes,
                )

                _, scenes = await shared_chat_scenes(
                    self.plugin.context, datetime.now().astimezone()
                )
                if scenes:
                    result["entries"] = merge_chat_scenes(
                        result["entries"],
                        [row for row in scenes if not day or row["day"] == day],
                    )
            if paged:
                def order(row):
                    return (
                        datetime.fromisoformat(row["occurred_at"]).timestamp(),
                        row["entry_id"],
                    )

                page = sorted(
                    (r for r in result["entries"] if before is None or order(r) < before),
                    key=order,
                    reverse=True,
                )
                result["entries"] = page[:limit]
                result["next_cursor"] = None
                if len(page) > limit:
                    last = page[limit - 1]
                    result["next_cursor"] = f"{last['occurred_at']}|{last['entry_id']}"
            arcs = await self._maybe_store(
                "list_active_obsessions", self._persona_id(), include_owner_private=True
            )
            paths = interest_paths(
                arcs or [],
                result.get("entries", []),
                result.get("state", {}).get("active_interests", []),
            )
            result["active_obsessions"] = [
                {**_obsession_projection(item), "history": item["history"]}
                for item in paths[:8]
            ]
        except (OSError, RuntimeError, ValueError):
            return json_response(
                {"state": "unavailable"}, status_code=409, headers=_LIFE_HEADERS
            )
        if (denied := self._life_page_guard()) is not None:
            return denied
        return json_response(result, headers=_LIFE_HEADERS)

    async def life_trigger(self):
        """Request a run through the active native scheduler and return its update."""
        if (denied := self._life_page_guard()) is not None:
            return denied
        if await request.body() and await request.json() != {}:
            return json_response(
                {"state": "invalid_request"}, status_code=400, headers=_LIFE_HEADERS
            )
        schedule = getattr(self.plugin.context, "companion_proactive_schedule", None)
        try:
            if not self._life_schedule_enabled():
                result = {"state": "disabled"}
            elif schedule is None or schedule is not self.plugin.proactive_schedule:
                result = {"state": "unavailable"}
            else:
                outcome = await schedule.run_once(force=True)
                result = (
                    {"state": outcome}
                    if outcome in {"disabled", "unavailable"}
                    else {
                        "state": "completed",
                        "outcome": outcome,
                        "overview": await self._life_overview(),
                    }
                )
        except (OSError, RuntimeError, ValueError):
            result = {"state": "unavailable"}
        if (denied := self._life_page_guard()) is not None:
            return denied
        if result["state"] == "completed":
            try:
                from .desk_mri_api import _LIVE_BUS
                _LIVE_BUS.publish("life")
            except Exception:
                pass
        return json_response(
            result,
            status_code=200 if result["state"] == "completed" else 409,
            headers=_LIFE_HEADERS,
        )

    async def life_interests(self):
        """Merge or remove operator-supplied interest topics in native life state."""
        if (denied := self._life_page_guard()) is not None:
            return denied
        body = await request.json()
        if not isinstance(body, dict) or not body or body.keys() - {"add", "remove"}:
            return json_response(
                {"state": "invalid_request"}, status_code=400, headers=_LIFE_HEADERS
            )
        add, remove = body.get("add", []), body.get("remove", [])
        additions = add if isinstance(add, list) else [add]
        removals = remove if isinstance(remove, list) else [remove]
        if (
            not (additions or removals)
            or not all(
                isinstance(item, str)
                and item.strip()
                or isinstance(item, dict)
                and item.keys() <= {"topic", "why", "progress", "updated_at"}
                and all(isinstance(value, str) for value in item.values())
                and item.get("topic", "").strip()
                for item in additions
            )
            or not all(isinstance(item, str) and item.strip() for item in removals)
        ):
            return json_response(
                {"state": "invalid_request"}, status_code=400, headers=_LIFE_HEADERS
            )
        try:
            state = await update_life_interests(
                self.plugin.context.companion.database, add=additions, remove=removals
            )
        except (OSError, RuntimeError, ValueError):
            return json_response(
                {"state": "unavailable"}, status_code=409, headers=_LIFE_HEADERS
            )
        try:
            from .desk_mri_api import _LIVE_BUS
            _LIVE_BUS.publish("life")
        except Exception:
            pass
        return json_response(
            {"state": "completed", "life_state": state}, headers=_LIFE_HEADERS
        )

    async def life_shares(self):
        """Dismiss pending shares on behalf of the authenticated operator."""
        if (denied := self._life_page_guard()) is not None:
            return denied
        try:
            body = await request.json()
        except (TypeError, ValueError):
            body = None
        valid = isinstance(body, dict) and body and body.keys() <= {
            "dismiss_entry_id", "dismiss_summary", "clear_all",
        }
        if valid:
            entry_id = body.get("dismiss_entry_id", "")
            summary = body.get("dismiss_summary", "")
            clear_all = body.get("clear_all", False)
            valid = (
                isinstance(entry_id, str)
                and isinstance(summary, str)
                and len(entry_id) <= 80
                and len(summary) <= 300
                and type(clear_all) is bool
                and (clear_all or bool(entry_id.strip() or summary.strip()))
            )
        if not valid:
            return json_response(
                {"state": "invalid_request"}, status_code=400, headers=_LIFE_HEADERS
            )
        try:
            state = await update_life_shares(
                self.plugin.context.companion.database,
                dismiss_entry_ids=[entry_id], dismiss_summaries=[summary],
                clear_all=clear_all,
            )
        except Exception:
            return json_response(
                {"state": "unavailable"}, status_code=409, headers=_LIFE_HEADERS
            )
        try:
            from .desk_mri_api import _LIVE_BUS
            _LIVE_BUS.publish("life")
        except Exception:
            pass
        return json_response(
            {"state": "completed", "life_state": state}, headers=_LIFE_HEADERS
        )

    async def life_artifact(self):
        """Read verified image bytes from the exact visible life drawing entry."""
        if (denied := self._life_page_guard()) is not None:
            return denied
        identity = request.query.get("entry_id", "")
        digest = request.query.get("sha256")
        index = request.query.get("index")
        raw_format = request.query.get("format")
        if (
            not 0 < len(identity) <= 80
            or digest is None
            and index is None
            or digest is not None
            and re.fullmatch(r"[a-f0-9]{64}", digest) is None
            or index is not None
            and re.fullmatch(r"[0-9]{1,6}", index) is None
            or raw_format is not None
            and raw_format not in {"thumbnail", "lightbox", "original"}
        ):
            return json_response(
                {"state": "invalid_request"}, status_code=400, headers=_LIFE_HEADERS
            )
        context = self.plugin.context
        images = getattr(context, "companion_images", None)
        if images is None:
            return json_response(
                {"state": "unavailable"}, status_code=409, headers=_LIFE_HEADERS
            )
        try:
            key = (LIFE_DOMAIN, "life_entry", identity)
            async with context.companion.database.get_db() as session:
                head = await session.get(CompanionHead, key)
                revision = (
                    await session.get(CompanionRevision, (*key, head.revision))
                    if head is not None and head.allowed
                    else None
                )
            entry = json.loads(revision.payload) if revision is not None else {}
            entry_kind = entry.get("kind")
            if (
                entry_kind not in {"create_art", "explore_pixiv"}
                or entry.get("outcome") != "completed"
            ):
                raise ValueError("Life artifact entry is unavailable")
            format_ = (
                raw_format
                if raw_format is not None
                else ("thumbnail" if entry_kind == "explore_pixiv" else "original")
            )
            if entry_kind == "explore_pixiv" and format_ == "original":
                raise ValueError("Original download is unavailable for explore_pixiv")
            artifacts = entry.get("artifacts", [])
            if index is not None:
                position = int(index)
                artifacts = artifacts[position : position + 1]
            artifact = next(
                (
                    item
                    for item in artifacts
                    if item.get("path")
                    and (digest is None or item.get("sha256") == digest)
                ),
                {},
            )
            recorded_digest = artifact.get("sha256", "")
            if re.fullmatch(r"[a-f0-9]{64}", recorded_digest) is None:
                raise ValueError("Life drawing identity is unavailable")
            raw_path = artifact.get("path")

            def read_image():
                resolved = _resolve_safe_life_media_path(
                    images.root, raw_path, recorded_digest
                )
                if resolved is None:
                    raise ValueError("Life drawing escaped its image cache")
                # Serve the checked bytes from the native image store without reopening the file.
                body, media_type, _ = images._read(resolved, recorded_digest)
                if format_ == "original":
                    return body, media_type
                max_side, quality = (960, 85) if format_ == "lightbox" else (480, 82)
                with Image.open(io.BytesIO(body)) as original:
                    original.thumbnail((max_side, max_side))
                    output = io.BytesIO()
                    original.convert("RGB").save(output, format="JPEG", quality=quality)
                    return output.getvalue(), "image/jpeg"

            body, media_type = await asyncio.to_thread(read_image)
        except (
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            Image.DecompressionBombError,
        ):
            return json_response(
                {"state": "not_found"}, status_code=404, headers=_LIFE_HEADERS
            )
        if (denied := self._life_page_guard()) is not None:
            return denied
        if format_ in {"thumbnail", "lightbox"}:
            encoded = base64.b64encode(body).decode("ascii")
            return json_response(
                {"image": f"data:image/jpeg;base64,{encoded}"}, headers=_LIFE_HEADERS
            )
        return Response(body, media_type=media_type, headers=_LIFE_HEADERS)

    async def memory_diaries(self):
        """Read retained diary metadata through original local authentication."""
        services = getattr(self.plugin, "services", None)
        if services is None or not services.hooks or not services.hooks.active:
            return json_response({"state": "unavailable"}, status_code=409)
        try:
            result = await read_panel_diaries(self.plugin.context.sources.database)
        except (ValueError, RuntimeError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        if (
            self.plugin.services is not services
            or not services.hooks
            or not services.hooks.active
        ):
            return json_response({"state": "unavailable"}, status_code=409)
        return json_response(result)

    async def memory_diary_detail(self):
        """Read a displayed exact diary revision without accepting a local path."""
        identity = request.query.get("entry_id", "")
        version = request.query.get("expected_revision", "")
        if (
            re.fullmatch(r"[a-f0-9]{64}", identity) is None
            or not version.isascii()
            or not version.isdigit()
            or int(version) < 1
        ):
            return json_response({"state": "invalid_request"}, status_code=400)
        services = getattr(self.plugin, "services", None)
        if services is None or not services.hooks or not services.hooks.active:
            return json_response({"state": "unavailable"}, status_code=409)
        try:
            result = await read_panel_diary(
                self.plugin.context.sources.database,
                identity,
                expected_revision=int(version),
            )
        except (ValueError, RuntimeError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        if (
            self.plugin.services is not services
            or not services.hooks
            or not services.hooks.active
        ):
            return json_response({"state": "unavailable"}, status_code=409)
        return json_response(
            result, status_code=200 if result["state"] == "available" else 409
        )

    async def memory_diary_title(self):
        """Generate an authored title for the requested companion diary.

        Returns:
            An authenticated, uncached title receipt or a validation/conflict response.
        """
        if not request.username:
            return json_response(
                {"state": "unauthenticated"}, status_code=401, headers=_LIFE_HEADERS
            )
        services = getattr(self.plugin, "services", None)
        hooks = getattr(services, "hooks", None)
        if not getattr(hooks, "active", False):
            return json_response(
                {"state": "unavailable", "error": "unavailable"},
                status_code=409,
                headers=_LIFE_HEADERS,
            )
        try:
            body = await request.json()
        except ValueError:
            body = None
        if (
            not isinstance(body, dict)
            or set(body) != {"entry_id", "expected_revision"}
            or not isinstance(body["entry_id"], str)
            or re.fullmatch(r"[a-f0-9]{64}", body["entry_id"]) is None
            or type(body["expected_revision"]) is not int
            or body["expected_revision"] < 1
        ):
            return json_response(
                {"state": "invalid_request"}, status_code=400, headers=_LIFE_HEADERS
            )
        context = self.plugin.context
        try:
            result = await name_panel_diary_title(
                context.sources.database,
                context,
                body["entry_id"],
                expected_revision=body["expected_revision"],
            )
        except (ValueError, RuntimeError, OSError):
            result = {"state": "unavailable"}
        status = {"completed": 200, "invalid_request": 400}.get(result["state"], 409)
        if status == 409:
            result = {**result, "error": result["state"]}
        return json_response(result, status_code=status, headers=_LIFE_HEADERS)

    async def _draft_review_context(self):
        """Resolve the native review owner using the original authenticated principal.

        Returns:
            Actual native store and prepared local-review event.

        Raises:
            ValueError: The original authenticated review owner is unavailable.
        """
        automation = getattr(self.plugin, "qzone_automation", None)
        if automation is None:
            raise ValueError("Original QQ-space draft review is unavailable")
        store = automation.publication.drafts
        return store, await store.management.prepare(operator=request.username)

    @staticmethod
    def _safe_publish_timestamp(value) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            ts = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if ts != ts or ts in (float("inf"), float("-inf")) or ts <= 0:
            return None
        return ts / 1000.0 if ts >= 100_000_000_000 else ts

    @staticmethod
    def _safe_publish_reason(raw) -> str:
        if isinstance(raw, str) and re.fullmatch(r"[a-z0-9_]{1,80}", raw):
            return raw
        return ""

    @classmethod
    async def _read_publish_receipts(cls, session, domain: str):
        """Read at most one latest manual and auto publish outcome for this scope.

        Never returns post text, post IDs, URLs, account IDs, cookies, or raw errors.
        Returns None when the ledger cannot be read so drafts stay usable.
        """
        from sqlalchemy import case, func, select
        from sqlalchemy.exc import SQLAlchemyError

        from astrbot.core.db.po import ExternalActionJob

        try:
            parts = json.loads(domain)
        except (TypeError, ValueError):
            return None
        if (
            not isinstance(parts, list)
            or len(parts) != 6
            or not all(isinstance(x, str) and x for x in parts[:4])
        ):
            return None
        account = json.dumps(parts[:3], ensure_ascii=False, separators=(",", ":"))
        persona_prefix = (
            json.dumps(parts[:4], ensure_ascii=False, separators=(",", ":"))[:-1] + ","
        )
        op_expr = case(
            (
                func.json_valid(ExternalActionJob.request) == 1,
                func.json_extract(ExternalActionJob.request, "$.operation"),
            ),
            else_=None,
        )
        try:
            rows = (
                await session.execute(
                    select(
                        ExternalActionJob.domain,
                        ExternalActionJob.request,
                        ExternalActionJob.state,
                        ExternalActionJob.receipt,
                        ExternalActionJob.created_at,
                        ExternalActionJob.updated_at,
                    )
                    .where(
                        ExternalActionJob.account == account,
                        ExternalActionJob.domain.startswith(
                            persona_prefix, autoescape=True
                        ),
                        ExternalActionJob.namespace == "qzone",
                        op_expr == "publish",
                    )
                    .order_by(ExternalActionJob.updated_at.desc())
                    .limit(40)
                )
            ).all()
        except SQLAlchemyError as exc:
            logging.getLogger(__name__).warning(
                "Qzone publish history unavailable (%s)", type(exc).__name__
            )
            return None

        latest: dict[bool, dict] = {}
        for dom_raw, req_raw, state_raw, ack_raw, created_raw, updated_raw in rows:
            if len(latest) == 2:
                break
            try:
                job_domain = json.loads(dom_raw)
                req = json.loads(req_raw)
            except (TypeError, ValueError):
                continue
            if (
                not isinstance(job_domain, list)
                or len(job_domain) != 6
                or job_domain[:4] != parts[:4]
                or not isinstance(req, dict)
                or req.get("operation") != "publish"
            ):
                continue
            ack = None
            if isinstance(ack_raw, str) and ack_raw:
                try:
                    parsed_ack = json.loads(ack_raw)
                    if isinstance(parsed_ack, dict):
                        ack = parsed_ack
                except (TypeError, ValueError):
                    ack = None

            parent_intent = req.get("parent_intent")
            if job_domain[4:] == ["bot_self", "qzone_drafts"]:
                manual, entry = True, "draft"
            elif isinstance(parent_intent, str) and parent_intent.startswith(
                "qzone-life:"
            ):
                manual, entry = False, "life"
            elif "configured" in job_domain[4:]:
                manual, entry = False, "scheduled"
            else:
                manual, entry = True, "manual"

            state = state_raw if isinstance(state_raw, str) else ""
            raw_post_id = ack.get("post_id") if ack else None
            valid_post_id = (
                isinstance(raw_post_id, (str, int))
                and not isinstance(raw_post_id, bool)
                and str(raw_post_id).strip() not in {"", "0"}
            )
            uploaded_count = (
                ack.get("uploaded_count")
                if ack
                and type(ack.get("uploaded_count")) is int
                and ack.get("uploaded_count") >= 0
                else None
            )
            publish_started = (
                ack.get("publish_started")
                if ack and type(ack.get("publish_started")) is bool
                else None
            )
            if state == "acknowledged" and valid_post_id:
                status = "confirmed"
            elif state in {"unknown", "requested"} or (
                state == "acknowledged" and not valid_post_id
            ):
                status = "unknown"
            elif (
                state == "not_submitted"
                and uploaded_count is not None
                and uploaded_count > 0
                and publish_started is False
            ):
                status = "uploaded_not_published"
            elif state == "not_submitted":
                status = "not_submitted"
            elif state in {"rejected", "failed"}:
                status = "failed"
            else:
                status = "unknown"

            ack_ts = cls._safe_publish_timestamp(ack.get("published_at") if ack else None)
            updated_ts = cls._safe_publish_timestamp(updated_raw)
            started_ts = cls._safe_publish_timestamp(created_raw) or updated_ts
            # Anchor recency to the local settlement clock (same clock domain as
            # PatrolSummary.finish) so a fast remote clock never masks a newer skip.
            finished_ts = updated_ts or started_ts or ack_ts
            if finished_ts is None:
                continue

            item = {
                "operation": "publish",
                "manual": manual,
                "entry": entry,
                "status": status,
                "started_at": started_ts or finished_ts,
                "finished_at": finished_ts,
                "confirmed": 1 if status == "confirmed" else 0,
                "published": 1 if status == "confirmed" else 0,
                "unknown": 1 if status == "unknown" else 0,
                "failed": 1 if status == "failed" else 0,
                "not_submitted": (
                    1 if status in {"not_submitted", "uploaded_not_published"} else 0
                ),
                "skipped_unresolved": 0,
                "unreadable": 0,
            }
            if status == "confirmed":
                item["unique_posts"] = 1
            if uploaded_count is not None:
                item["uploaded_count"] = uploaded_count
            if publish_started is not None:
                item["publish_started"] = publish_started
            reason = cls._safe_publish_reason(ack.get("reason") if ack else None)
            if reason:
                item["reason"] = reason
            stage = cls._safe_publish_reason(ack.get("stage") if ack else None)
            if stage:
                item["stage"] = stage
            existing = latest.get(manual)
            if existing is None or finished_ts > existing["finished_at"]:
                latest[manual] = item
        return sorted(latest.values(), key=lambda x: x["finished_at"], reverse=True)

    async def qzone_drafts(self):
        """Read complete drafts without an independent model or chat request."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        try:
            store, event = await self._draft_review_context()
            result = await store.list(event)
            if result.get("state") == "available":
                from astrbot.core.external_qzone.patrol import (
                    patrol_audience,
                    read_patrol_receipts,
                )

                domain = store.domain(event)
                async with store.database.get_db() as session:
                    receipts = await read_patrol_receipts(session, domain)
                async with store.database.get_db() as session:
                    publish_receipts = await self._read_publish_receipts(
                        session, domain
                    )
                if (
                    not store.management.is_current(event)
                    or store.domain(event) != domain
                ):
                    return json_response({"state": "unavailable"}, status_code=409)
                result["review_scope"] = patrol_audience(domain)
                result["patrol_receipts"] = receipts
                result["publish_receipts"] = publish_receipts
        except (ValueError, RuntimeError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        return json_response(
            result,
            status_code=200 if result.get("state") == "available" else 409,
            headers={"Cache-Control": "no-store"},
        )

    async def qzone_draft_control(self):
        """Apply only an explicit displayed version through original draft/effect rows.

        Returns:
            Actual committed, stale, acknowledged or unknown result. Identity,
            persona, model, local paths and operator cannot come from JSON fields.
        """
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        body = await request.json()
        fields = {
            "publish": set(),
            "edit": {"content"},
            "reject": {"reason"},
            "recall": set(),
        }
        required = {"operation", "draft_id", "expected_revision"}
        if isinstance(body, dict) and "review_scope" in body:
            required.add("review_scope")
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("operation"), str)
            or body["operation"] not in fields
            or set(body) != required | fields[body["operation"]]
            or not isinstance(body.get("draft_id"), str)
            or re.fullmatch(r"[a-f0-9]{64}", body["draft_id"]) is None
            or type(body.get("expected_revision")) is not int
            or body["expected_revision"] < 1
            or any(not isinstance(body[key], str) for key in fields[body["operation"]])
            or body["operation"] == "edit"
            and not body["content"].strip()
        ):
            return json_response({"state": "invalid_request"}, status_code=400)
        try:
            store, event = await self._draft_review_context()
            if "review_scope" in body:
                from astrbot.core.external_qzone.patrol import patrol_audience

                if body["review_scope"] != patrol_audience(store.domain(event)):
                    return json_response({"state": "account_changed"}, status_code=409)
            if body["operation"] == "publish":
                result = await store.publish(
                    event, body["draft_id"], expected_revision=body["expected_revision"]
                )
            else:
                result = await store.update(
                    event,
                    body["draft_id"],
                    expected_revision=body["expected_revision"],
                    operation=body["operation"],
                    content=body.get("content", ""),
                    reason=body.get("reason", ""),
                )
        except (ValueError, RuntimeError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        return json_response(
            result,
            status_code=200
            if result.get("state") in {"committed", "acknowledged", "unknown"}
            else 409,
        )

    async def qzone_draft_image(self):
        """Download only the exact current draft's complete original image."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        identity, version, position = (
            request.query.get(key, "")
            for key in ("draft_id", "expected_revision", "position")
        )
        if (
            re.fullmatch(r"[a-f0-9]{64}", identity) is None
            or not all(
                value.isascii() and value.isdigit() for value in (version, position)
            )
            or int(version) < 1
        ):
            return json_response({"state": "invalid_request"}, status_code=400)
        try:
            store, event = await self._draft_review_context()
            if "review_scope" in request.query:
                from astrbot.core.external_qzone.patrol import patrol_audience

                if request.query["review_scope"] != patrol_audience(
                    store.domain(event)
                ):
                    return json_response({"state": "account_changed"}, status_code=409)
            image = await store.management.image(
                event, identity, expected_revision=int(version), position=int(position)
            )
        except (ValueError, RuntimeError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        extension = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
        }.get(image.media_type, ".image")
        return file_response(
            image.path,
            filename=f"qzone-draft-{identity[:12]}-{int(position) + 1}{extension}",
            content_type=image.media_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def meme_libraries(self):
        """Return local installed libraries without resolving accounts or models."""
        owner = self.plugin.memes
        if owner is None:
            return json_response({"state": "unavailable"}, status_code=409)
        try:
            result = await owner.jobs.libraries()
        except (ValueError, RuntimeError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        return json_response(result)

    async def meme_job_status(self):
        """Read an actual durable handle through the existing authenticated route."""
        owner = self.plugin.memes
        if owner is None:
            return json_response({"state": "unavailable"}, status_code=409)
        result = await owner.jobs.status(request.query.get("id"))
        return json_response(result)

    async def meme_entries(self):
        """Inspect only the chosen installed library under original authentication."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        owner = self.plugin.memes
        if owner is None:
            return json_response({"state": "unavailable"}, status_code=409)
        raw_limit = request.query.get("limit", "30")
        try:
            limit = int(raw_limit) if raw_limit.isdecimal() else 0
        except ValueError:
            limit = 0
        category = request.query.get("category", "").strip()
        query = request.query.get("q", "").strip()
        if not 1 <= limit <= 200 or len(category) > 120 or len(query) > 120:
            return json_response({"state": "invalid_request"}, status_code=400)
        try:
            result = await owner.jobs.entries(
                request.query.get("pack_id"),
                offset=int(request.query.get("offset", "0")),
                limit=limit,
                category=category or None, query=query or None,
            )
        except (ValueError, TypeError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        return json_response(result)

    async def meme_entry_control(self):
        """Use the original operator and exact displayed entry for every edit."""
        operator = request.username
        if not isinstance(operator, str) or not operator.strip():
            return json_response({"state": "unauthenticated"}, status_code=401)
        owner = self.plugin.memes
        if owner is None:
            return json_response({"state": "unavailable"}, status_code=409)
        body = await request.json()
        common = {"pack_id", "entry_id", "revision", "operation"}
        fields = {
            "edit": {"caption", "tags", "visible_text"},
            "confirm": set(),
            "move": {"category"},
            "restore_auto": set(),
        }
        if (
            not isinstance(body, dict)
            or any(not isinstance(body.get(key), str) for key in common)
            or body["operation"] not in fields
            or set(body) != common | fields[body["operation"]]
        ):
            return json_response({"state": "invalid_request"}, status_code=400)
        try:
            result = await owner.jobs.correct_entry(
                body["pack_id"],
                body["entry_id"],
                body["revision"],
                operation=body["operation"],
                operator=operator,
                **{key: body[key] for key in fields[body["operation"]]},
            )
        except (ValueError, OSError):
            return json_response({"state": "unavailable"}, status_code=409)
        self._invalidate_meme_pack_cache(body["pack_id"])
        return json_response(result)

    def _invalidate_meme_pack_cache(self, pack_id):
        """Drop snapshot and thumbnail caches for a pack after metadata/file edits."""
        if not isinstance(pack_id, str) or not pack_id:
            return
        self._meme_pack_generation[pack_id] = (
            self._meme_pack_generation.get(pack_id, 0) + 1
        )
        self._meme_snapshot_cache.pop(pack_id, None)
        stale_keys = [
            key for key in self._meme_thumb_cache if key[0] == pack_id
        ]
        for key in stale_keys:
            _payload, size_bytes = self._meme_thumb_cache.pop(key)
            self._meme_thumb_cache_bytes = max(
                0, self._meme_thumb_cache_bytes - size_bytes
            )

    def _meme_thumb_cache_get(self, cache_key):
        """Return a cached thumbnail payload and refresh its LRU position."""
        cached = self._meme_thumb_cache.get(cache_key)
        if cached is None:
            return None
        self._meme_thumb_cache.move_to_end(cache_key)
        return cached[0]

    def _meme_thumb_cache_put(self, cache_key, payload):
        """Insert one thumbnail payload into the bounded LRU cache."""
        size_bytes = len(payload["image"]) + 256
        if size_bytes > _MEME_THUMBNAIL_LRU_MAX_BYTES:
            return
        existing = self._meme_thumb_cache.pop(cache_key, None)
        if existing is not None:
            self._meme_thumb_cache_bytes = max(
                0, self._meme_thumb_cache_bytes - existing[1]
            )
        self._meme_thumb_cache[cache_key] = (payload, size_bytes)
        self._meme_thumb_cache_bytes += size_bytes
        while self._meme_thumb_cache and (
            len(self._meme_thumb_cache) > _MEME_THUMBNAIL_LRU_MAX_ITEMS
            or self._meme_thumb_cache_bytes > _MEME_THUMBNAIL_LRU_MAX_BYTES
        ):
            _old_key, (_old_payload, old_bytes) = self._meme_thumb_cache.popitem(
                last=False
            )
            self._meme_thumb_cache_bytes = max(
                0, self._meme_thumb_cache_bytes - old_bytes
            )

    async def _get_meme_pack_snapshot(self, owner, pack_id):
        """Return a short-lived single-flight entry map for one installed pack."""
        now = time.monotonic()
        cached = self._meme_snapshot_cache.get(pack_id)
        if cached is not None and cached[0] > now:
            return cached[1]
        lock = self._meme_snapshot_locks.setdefault(pack_id, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            cached = self._meme_snapshot_cache.get(pack_id)
            if cached is not None and cached[0] > now:
                return cached[1]
            generation = self._meme_pack_generation.get(pack_id, 0)
            entries = await asyncio.to_thread(
                _build_meme_pack_snapshot, owner, pack_id
            )
            if self._meme_pack_generation.get(pack_id, 0) == generation:
                self._meme_snapshot_cache[pack_id] = (
                    time.monotonic() + _MEME_SNAPSHOT_TTL_SECONDS,
                    entries,
                )
            return entries

    async def meme_entry_image(self):
        """Return original validated local image bytes to the authenticated operator."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        format_ = request.query.get("format", "original")
        if format_ not in {"original", "thumbnail"}:
            return json_response({"state": "invalid_request"}, status_code=400)
        owner = self.plugin.memes
        if owner is None:
            return json_response({"state": "unavailable"}, status_code=409)
        pack_id = request.query.get("pack_id")
        entry_id = request.query.get("entry_id")
        revision = request.query.get("revision")
        if format_ == "thumbnail":
            try:
                if not all(
                    isinstance(value, str) and value
                    for value in (pack_id, entry_id, revision)
                ):
                    raise ValueError("Invalid meme entry parameters")
                current_check = getattr(owner.jobs, "_current", None)
                if callable(current_check) and not current_check():
                    raise ValueError("Original library management owner is unavailable")
                cache_key = (pack_id, entry_id, revision)
                cached_payload = self._meme_thumb_cache_get(cache_key)
                if cached_payload is not None:
                    return json_response(
                        cached_payload, headers=_MEME_THUMBNAIL_HEADERS
                    )
                generation = self._meme_pack_generation.get(pack_id, 0)
                entries = await self._get_meme_pack_snapshot(owner, pack_id)
                matched = entries.get(entry_id)
                if matched is None or matched[1] != revision:
                    raise ValueError("Selected entry image is unavailable")
                payload = await asyncio.to_thread(
                    _render_meme_thumbnail, owner, pack_id, matched[0]
                )
                if callable(current_check) and not current_check():
                    raise ValueError("Original library management owner is unavailable")
                if self._meme_pack_generation.get(pack_id, 0) == generation:
                    self._meme_thumb_cache_put(cache_key, payload)
            except (
                Image.DecompressionBombError,
                OSError,
                ValueError,
                TypeError,
                KeyError,
            ):
                return json_response({"state": "unavailable"}, status_code=409)
            return json_response(payload, headers=_MEME_THUMBNAIL_HEADERS)
        try:
            result = await owner.jobs.entry_image(
                pack_id,
                entry_id,
                revision,
            )
            if result.get("state") != "available":
                raise ValueError("Selected entry image is unavailable")
            image = result["image"]
            extension = {
                "image/png": ".png",
                "image/gif": ".gif",
                "image/jpeg": ".jpg",
                "image/webp": ".webp",
            }[image.media_type]
        except (ValueError, TypeError, OSError, KeyError):
            return json_response({"state": "unavailable"}, status_code=409)
        return stream_response(
            iter((image.body,)),
            content_type=image.media_type,
            headers={
                "Content-Disposition": f'attachment; filename="meme-original{extension}"',
                "Cache-Control": "no-store",
            },
        )

    async def meme_job_control(self):
        """Admit only explicit operations using the real dashboard principal.

        Returns:
            Actual durable job state or a non-sensitive operation error. A JSON
            body cannot supply an operator, QQ identity, model route or file path.
        """
        owner = self.plugin.memes
        if owner is None:
            return json_response({"state": "unavailable"}, status_code=409)
        operator = request.username
        if not isinstance(operator, str) or not operator.strip():
            return json_response({"state": "unauthenticated"}, status_code=401)
        body = await request.json()
        expected = {
            "start": {"operation", "pack_id", "request_id"},
            "pause": {"operation", "job_id"},
            "resume": {"operation", "job_id", "request_id"},
            "recover": {"operation", "job_id", "request_id", "expected_revision"},
        }
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("operation"), str)
            or body["operation"] not in expected
            or not expected[body["operation"]]
            <= set(body)
            <= (
                expected[body["operation"]]
                | (
                    {"mode", "force", "concurrency"}
                    if body["operation"] == "start"
                    else {"concurrency"}
                    if body["operation"] == "resume"
                    else set()
                )
            )
            or any(
                not isinstance(value, str) or not value
                for key, value in body.items()
                if key not in {"force", "concurrency"}
            )
            or "mode" in body
            and body["mode"]
            not in {"full", "caption_only", "retry_failed", "index_only"}
            or "force" in body
            and type(body["force"]) is not bool
            or "concurrency" in body
            and (
                type(body["concurrency"]) is not int
                or not 1 <= body["concurrency"] <= 16
            )
        ):
            return json_response({"state": "invalid_request"}, status_code=400)
        try:
            if body["operation"] == "recover":
                result = await owner.jobs.recover_unknown(
                    body["job_id"],
                    operator=operator,
                    request_id=body["request_id"],
                    expected_revision=body["expected_revision"],
                )
            elif body["operation"] == "start":
                result = await owner.jobs.start(
                    body["pack_id"],
                    operator=operator,
                    request_id=body["request_id"],
                    **{
                        key: body[key]
                        for key in ("mode", "force", "concurrency")
                        if key in body
                    },
                )
            elif body["operation"] == "pause":
                result = await owner.jobs.pause(body["job_id"])
            else:
                result = await owner.jobs.resume(
                    body["job_id"],
                    operator=operator,
                    request_id=body["request_id"],
                    **(
                        {"concurrency": body["concurrency"]}
                        if "concurrency" in body
                        else {}
                    ),
                )
        except (ValueError, RuntimeError, OSError):
            return json_response({"state": "operation_unavailable"}, status_code=409)
        return json_response(result)

    def _management_policy(self):
        context, services = self.plugin.context, self.plugin.services
        return {
            "enabled": self.plugin.page_api is self
            and services.hooks is not None
            and context.companion_hooks is services.hooks
            and services.hooks.active
        }

    async def _management_event(self, window, operation, *, principal=None):
        """Resolve an explicit native window using the original local principal."""
        if not self._management_policy()["enabled"]:
            raise ValueError("Original PC management owner is unavailable")
        if not isinstance(window, str) or not window or len(window) > 256:
            raise ValueError("Original management window is invalid")
        session = MessageSession.from_str(window)
        if session.message_type not in {
            MessageType.GROUP_MESSAGE,
            MessageType.FRIEND_MESSAGE,
        }:
            raise ValueError("Original management message type is unavailable")
        context = self.plugin.context
        grants = context.companion_configured_actions
        platform, account = await grants.resolve_account()
        if platform.meta().id != session.platform_id:
            raise ValueError(
                "Management window does not belong to the authenticated account"
            )
        grants.register("companion.pc", self._management_configuration)
        now = datetime.now(UTC)
        actor = request.username if principal is None else principal
        return await grants.prepare(
            "companion.pc",
            occurrence_id=hashlib.sha256(
                json.dumps([actor, str(session), operation]).encode()
            ).hexdigest(),
            scheduled_for=now.replace(hour=0, minute=0, second=0, microsecond=0),
            platform_id=session.platform_id,
            bot_id=account,
            group_id=session.session_id
            if session.message_type is MessageType.GROUP_MESSAGE
            else "",
            target_id=session.session_id,
        )

    async def windows(self):
        """List authorized conversation windows for direct UI selection."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        if not self._management_policy()["enabled"]:
            return json_response({"state": "unavailable"}, status_code=409)
        only_unknown = request.query.get("only_unknown") in {"1", "true"}
        try:
            items = await list_authorized_windows(
                self.plugin.context, only_unknown=only_unknown
            )
        except (ValueError, TypeError, RuntimeError):
            return json_response({"state": "unavailable"}, status_code=409)
        if not self._management_policy()["enabled"]:
            return json_response({"state": "unavailable"}, status_code=409)
        return json_response(
            {
                "state": "available",
                "items": items,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def inspect_record(self):
        """Display a single authorized current revision without enumerating private chats."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        identity = request.query.get("id")
        kind = request.query.get("kind")
        if (
            not isinstance(identity, str)
            or not 0 < len(identity) <= 256
            or kind not in {"source", "memory"}
        ):
            return json_response({"state": "invalid_request"}, status_code=400)
        context = self.plugin.context
        try:
            event = await self._management_event(request.query.get("window"), "inspect")
            if kind == "memory":
                result = await context.companion.read_memory(event, identity)
                record = result.get("memory", {})
                content = record.get("content")
            else:
                result = record = await context.sources.read(event, identity)
                content = record.get("text")
            await event.get_extra("_platform_send_guard")()
            if (
                result.get("state") != "available"
                or record.get("source_kind") == "configured_intention"
            ):
                raise ValueError("Current management record is unavailable")
        except (ValueError, TypeError):
            return json_response({"state": "unavailable"}, status_code=404)
        return json_response(
            {
                "state": "available",
                "id": identity,
                "kind": kind,
                "revision": record["revision"],
                "content": content,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def correct_record(self):
        """Consume an exact displayed revision through the original authority."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        body = await request.json()
        fields = {"window", "id", "revision", "operation"}
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("operation"), str)
            or body["operation"] not in {"revise", "retract", "revoke"}
            or set(body)
            != (fields | {"content"} if body["operation"] == "revise" else fields)
            or not isinstance(body["id"], str)
            or not 0 < len(body["id"]) <= 256
        ):
            return json_response({"state": "invalid_request"}, status_code=400)
        context = self.plugin.context
        identity, revision, operation = body["id"], body["revision"], body["operation"]
        try:
            event = await self._management_event(body["window"], operation)
            if operation == "revoke":
                if not isinstance(revision, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", revision
                ):
                    raise ValueError("Source revision is invalid")
                source = await context.sources.read(event, identity, revision=revision)
                if (
                    source.get("state") != "available"
                    or source.get("source_kind") == "configured_intention"
                ):
                    raise ValueError("Current source cannot be withdrawn")
                await event.get_extra("_platform_send_guard")()
                receipt = await context.sources.record(
                    SourceObservation(
                        context.sources._scope(event), identity, "revoke", revision
                    )
                )
                if receipt["state"] != "revoked":
                    raise ValueError("Source withdrawal was not confirmed")
                return json_response({"state": "committed"})
            if type(revision) is not int or revision < 1:
                raise ValueError("Memory revision is invalid")
            result = await context.companion.read_memory(
                event, identity, expected_revision=revision
            )
            if result.get("state") != "available":
                raise ValueError("Memory is stale or unavailable")
            record = result["memory"]
            references = {
                ref["message_id"]: ref["revision"]
                for ref in record.get("source_refs", [])
            }
            prepared = await context.companion.prepare(event, source_ids=references)
            if any(
                ref.message_id in references
                and ref.revision != references[ref.message_id]
                for ref in prepared.sources
            ):
                raise ValueError("Memory evidence changed")
            proposal = {
                "key": "pc-memory-correction",
                "operation": operation,
                "memory_id": identity,
                "expected_revision": revision,
                "source_ids": list(references) or [prepared.current_id],
            }
            if operation == "revise":
                if not isinstance(body["content"], str) or not body["content"].strip():
                    raise ValueError("Memory correction content is missing")
                proposal.update(
                    {
                        key: record[key]
                        for key in (
                            "subject_id",
                            "memory_type",
                            "confidence",
                            "sensitivity",
                            "jargon",
                            "expression",
                            "tags",
                            "participants",
                            "topics",
                            "key_facts",
                            "associations",
                            "occurred_at",
                            "time_range",
                        )
                        if key in record
                    }
                )
                proposal["content"] = body["content"]
            await event.get_extra("_platform_send_guard")()
            receipts = await context.companion.memory.remember(
                event, prepared, [proposal]
            )
            if len(receipts) != 1 or receipts[0]["state"] != "committed":
                raise ValueError("Memory correction was not committed")
            return json_response(receipts[0])
        except (ValueError, TypeError, KeyError):
            return json_response({"state": "stale_or_unavailable"}, status_code=409)



    async def manage_memory_index(self):
        """Run explicitly selected local index maintenance without starting backfill."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        body = await request.json()
        if (
            not isinstance(body, dict)
            or set(body) != {"window", "operation"}
            or body["operation"] not in ("verify", "rebuild")
        ):
            return json_response({"state": "invalid_request"}, status_code=400)
        try:
            event = await self._management_event(body["window"], "memory_index")
            index = self.plugin.context.companion_vectors.indexer
            await event.get_extra("_platform_send_guard")()
            result = (
                await index.verify_scope_integrity(event, kind="memory")
                if body["operation"] == "verify"
                else await index.rebuild_scope(
                    event, kind="memory", trigger_backfill=False
                )
            )
            await event.get_extra("_platform_send_guard")()
            return json_response(result)
        except (ValueError, TypeError, AttributeError, RuntimeError):
            return json_response({"state": "unavailable"}, status_code=409)

    async def settings(self):
        """Edit known fields through the authenticated plugin dashboard."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        headers = {"Cache-Control": "no-store"}
        body = await request.json() if request.method == "POST" else None
        section = (
            request.query.get("section")
            if request.method == "GET"
            else (body.get("section") if isinstance(body, dict) else None)
        )
        if not isinstance(section, str) or section not in workspace_settings.SECTIONS:
            return json_response({"state": "invalid_request"}, headers=headers)
        context, config = self.plugin.context, self.plugin.config
        if getattr(
            context, "companion_configuration", None
        ) is not config or not hasattr(config, "schema"):
            return json_response({"state": "unavailable"}, headers=headers)
        current = workspace_settings.snapshot(context, config, section)
        applied_revisions = getattr(self, "_applied_revisions", None)
        if not isinstance(applied_revisions, dict):
            applied_revisions = {}
            self._applied_revisions = applied_revisions
        if section not in applied_revisions and not getattr(
            self, "_settings_reload_failed", False
        ):
            applied_revisions[section] = current["revision"]
        current["applied_revision"] = applied_revisions.get(
            section, current["revision"]
        )
        current["reload_state"] = (
            "reload_failed"
            if getattr(self, "_settings_reload_failed", False)
            else "ok"
        )
        if request.method == "GET":
            return json_response(current, headers=headers)
        if set(body) != {"section", "revision", "changes"} or not isinstance(
            body["changes"], dict
        ):
            return json_response({"state": "invalid_request"}, headers=headers)
        if body["revision"] != current["revision"]:
            return json_response({"state": "conflict"}, headers=headers)
        manager = getattr(context, "_star_manager", None)
        if manager is None:
            return json_response({"state": "unavailable"}, headers=headers)
        try:
            updated = workspace_settings.merge_changes(
                context, config, section, body["changes"]
            )
        except (KeyError, TypeError, ValueError):
            return json_response({"state": "invalid_value"}, headers=headers)
        if updated == dict(config):
            return json_response(current, headers=headers)
        applied_revisions.setdefault(section, current["revision"])
        try:
            updates = {
                key: value for key, value in updated.items() if config[key] != value
            }
            committed = await config.compare_update_fields_async(
                updates,
                expected={key: config[key] for key in updates},
                guard=lambda: (
                    getattr(context, "companion_configuration", None) is config
                ),
            )
            if not committed:
                return json_response({"state": "conflict"}, headers=headers)
        except OSError:
            return json_response({"state": "save_failed"}, headers=headers)
        try:
            reloaded, _ = await manager.reload("astrbot_plugin_cat_companion")
        except Exception:
            reloaded = False
        active_config = getattr(context, "companion_configuration", None)
        if not reloaded or active_config is None:
            self._settings_reload_failed = True
            post_revision = None
            try:
                post_snapshot = workspace_settings.snapshot(context, config, section)
                if isinstance(post_snapshot, dict) and "revision" in post_snapshot:
                    post_revision = post_snapshot["revision"]
            except Exception:
                post_revision = None
            failure_payload: dict[str, Any] = {
                "state": "saved_reload_failed",
                "reload_state": "reload_failed",
                "revision": post_revision,
                "applied_revision": applied_revisions.get(section),
            }
            return json_response(failure_payload, headers=headers)
        self._settings_reload_failed = False
        result = workspace_settings.snapshot(context, active_config, section)
        applied_revisions.clear()
        applied_revisions[section] = result["revision"]
        result["state"] = "saved"
        result["reload_state"] = "ok"
        result["applied_revision"] = result["revision"]
        return json_response(result, headers=headers)

    async def model_routes(self):
        """Read model assignments through the original local dashboard login."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        result = await read_model_routes(self.plugin.context, self.plugin.config)
        return json_response(result, headers={"Cache-Control": "no-store"})

    async def status(self):
        """Return non-sensitive state for the original dashboard page."""
        if not request.username:
            return json_response({"state": "unauthenticated"}, status_code=401)
        if self.plugin.page_api is not self:
            return json_response({"state": "unavailable"}, status_code=409, headers=_LIFE_HEADERS)
        lifecycle = self.plugin.services
        vector = getattr(lifecycle, "vector_reads", None)
        database = self.plugin.context.companion.database
        force_check = request.query.get("force_check") in {"1", "true"}
        projection = request.query.get("projection")
        if force_check or projection not in ("summary", "health"):
            projection = "full"
        if projection == "health":
            # Concurrent dashboard readers share only in-flight anonymous counts.
            task = getattr(self, "_health_read", None)
            if task is None or task.done() or self._health_database is not database:
                task = asyncio.create_task(
                    read_companion_status(
                        database, health_check_ttl=300.0, projection="health"
                    )
                )
                self._health_read = task
                self._health_database = database

                def release(done):
                    if self._health_read is done:
                        self._health_read = self._health_database = None
                    if not done.cancelled():
                        done.exception()

                task.add_done_callback(release)
            records = await asyncio.shield(task)
        else:
            records = await read_companion_status(
                database,
                health_check_ttl=0.0 if force_check else 300.0,
                projection=projection,
            )
        if (
            self.plugin.page_api is not self
            or self.plugin.context.companion.database is not database
        ):
            return json_response({"state": "unavailable"}, status_code=409, headers=_LIFE_HEADERS)
        return json_response(
            {
                "state": "active"
                if lifecycle.hooks and lifecycle.hooks.active
                else "inactive",
                "scheduler": bool(lifecycle.scheduler and lifecycle.scheduler.active),
                "vector_index": bool(vector and not vector._closed),
                "tools": sorted(tool.name for tool in self.plugin.tools if tool.active),
                "dashboard_owner": "astrbot",
                "configuration_owner": "astrbot_plugin_cat_companion",
                "records": records,
                "quiet_hours_active": self._quiet_hours_active(),
            },
            headers={"Cache-Control": "no-store"},
        )


_PROACTIVE_OUTCOMES = {
    "disabled": "主动思考已关闭。",
    "quiet_hours": "当前处于免打扰时段，主动搭话已推迟到 08:00；自主生活模式仍会静默更新。",
    "daily_cap": "今日主动发起次数已达上限。",
    "global_cooldown": "仍在全局发言冷却期。",
    "target_cooldown": "该目标仍在发言冷却期。",
    "target_unavailable": "所选会话当前不可用。",
    "wake_unavailable": "原生唤醒当前不可用。",
    "stay_silent": "本次决定保持安静。",
    "dispatched": "已向所选会话安排原生唤醒。",
    "error": "本轮思考或调度失败，已安排稍后重试。",
}


class CatCompanionPlugin(Star):
    """Connect one companion service owner to original AstrBot hook lifecycles."""

    def __init__(self, context, config=None):
        super().__init__(context)
        self.config = config
        self.services = CompanionLifecycle(context, configuration=config)
        self.memory = CompanionMemoryTools(context)
        self.self_recall = OwnMessageRecall(self.memory)
        self.tools = []
        self.replaced_plugin_owners = frozenset()
        self._displaced_tools = []
        self.page_api = None
        self.qzone = None
        self.qzone_actions = None
        self.qzone_automation = None
        self.search = None
        self.poke = None
        self.poke_timer = None
        self.likes = None
        self.likes_daily = None
        self.group_signin = None
        self.group_signin_schedule = None
        self.parser = None
        self.pixiv = None
        self.memes = None
        self.consolidation_schedule = None
        self.proactive_schedule = None
        self.answer_cards = None
        definitions = (SELF_RECALL_TOOL,)
        if (
            isinstance(config, Mapping)
            and isinstance(config.get("parser"), Mapping)
            and capability_enabled(config, "parser")
        ):
            definitions = (
                *definitions,
                {
                    "name": "parse_media_url",
                    "handler": "parse_media_url",
                    "description": "Download the supplied original media/post link and send it here when requested. Verify acknowledgement before treating delivery as successful.",
                    "parameters": {
                        "type": "object",
                        "properties": {"url": {"type": "string"}},
                        "required": ["url"],
                        "additionalProperties": False,
                    },
                },
            )
        if (
            isinstance(config, Mapping)
            and isinstance(config.get("likes"), Mapping)
            and capability_enabled(config, "likes")
        ):
            definitions = (*definitions, *LIKE_TOOL_DEFINITIONS)
        if capability_enabled(config or {}, "memory"):
            definitions = (*definitions, *MEMORY_TOOL_DEFINITIONS)
        if (
            isinstance(config, Mapping)
            and isinstance(config.get("poke"), Mapping)
            and capability_enabled(config, "poke")
        ):
            definitions = (*definitions, *POKE_TOOL_DEFINITIONS)
        if capability_enabled(config or {}, "video"):
            definitions = (*definitions, *VIDEO_TOOL_DEFINITIONS)
        if (
            isinstance(config, Mapping)
            and isinstance(config.get("expression"), Mapping)
            and isinstance(config["expression"].get("meme"), Mapping)
            and capability_enabled(config, "expression.meme", default=False)
            and configured_flag(
                config["expression"]["meme"].get("generation", {}),
                "emotion",
                "send_tool_enabled",
                True,
            )
        ):
            definitions = (*definitions, *MEME_TOOL_DEFINITIONS)
        if (
            isinstance(config, Mapping)
            and isinstance(config.get("search"), Mapping)
            and capability_enabled(config, "search")
        ):
            definitions = (*definitions, *SEARCH_TOOL_DEFINITIONS)
        if (
            isinstance(config, Mapping)
            and isinstance(config.get("voice"), Mapping)
            and capability_enabled(config, "voice")
        ):
            definitions = (*definitions, *VOICE_TOOL_DEFINITIONS)
        if (
            isinstance(config, Mapping)
            and isinstance(config.get("drawing"), Mapping)
            and capability_enabled(config, "drawing")
        ):
            definitions = (*definitions, *DRAWING_TOOL_DEFINITIONS)
        if (
            isinstance(config, Mapping)
            and isinstance(config.get("qzone"), Mapping)
            and capability_enabled(config, "qzone")
        ):
            definitions = (
                *definitions,
                *QZONE_TOOL_DEFINITIONS,
                *QZONE_ACTION_TOOL_DEFINITIONS,
            )
        for specification in definitions:
            definition = copy.deepcopy(specification)
            handler = getattr(self, definition.pop("handler"))
            self.tools.append(CompanionTool(**definition, handler=handler))

    async def _audio_route_available(self, umo=None):
        """Check the same provider and enable flag used by the source audio owner."""
        if not configured_flag(
            self.context.get_config(umo), "provider_stt_settings", "enable", False
        ):
            return False
        try:
            return await self.context.get_using_stt_provider_async(umo) is not None
        except ValueError:
            return False

    async def _available_audio_tools(self):
        """Build audio tools only when the default profile or a routed profile has STT."""
        router = getattr(getattr(self.context, "astrbot_config_mgr", None), "ucr", None)
        routes = getattr(router, "umop_to_conf_id", {})
        for umo in (None, *routes):
            if await self._audio_route_available(umo):
                tools = []
                for specification in AUDIO_TOOL_DEFINITIONS:
                    definition = copy.deepcopy(specification)
                    handler = getattr(self, definition.pop("handler"))
                    tools.append(CompanionTool(**definition, handler=handler))
                return tools
        return []

    async def _disabled_tool_names(self):
        """Read the original host preference used to activate registered tools."""
        preference = await self.context.companion.database.get_preference(
            "global", "global", "inactivated_llm_tools"
        )
        disabled = (preference.value or {}).get("val", []) if preference else []
        if not isinstance(disabled, list) or any(
            not isinstance(name, str) for name in disabled
        ):
            raise ValueError("Original disabled tool configuration is invalid")
        return disabled

    @filter.on_astrbot_loaded()
    async def register_source_audio(self):
        """Expose source audio after the host has initialized providers at startup."""
        if any(tool.name == "read_source_audio" for tool in self.tools):
            return
        if not (tools := await self._available_audio_tools()):
            return
        disabled = await self._disabled_tool_names()
        if self.services.hooks is None or not self.services.hooks.active:
            return
        registry = self.context.get_llm_tool_manager()
        names = {tool.name for tool in tools}
        if any(tool.name in names for tool in registry.func_list):
            raise ValueError("An existing tool owner must be unbound before replacement")
        for tool in tools:
            tool.active = tool.name not in disabled
        self.context.add_llm_tools(*tools)
        self.tools.extend(tools)

    def _check_tool_owners(self, registry):
        """Find inactive tool definitions owned by the explicitly replaced plugins."""
        retired = [
            item
            for item in self.context.get_all_stars()
            if item.name in self.replaced_plugin_owners
            or getattr(item, "root_dir_name", None) in self.replaced_plugin_owners
        ]
        if any(item.activated for item in retired):
            raise ValueError("An active replaced plugin owner is still attached")
        owners = {
            item.module_path: item
            for item in retired
            if getattr(item, "module_path", None)
        }
        names = {tool.name for tool in self.tools}
        displaced = []
        for tool in registry.func_list:
            if tool.name not in names or any(tool is own for own in self.tools):
                continue
            owner = owners.get(tool.handler_module_path)
            if owner is None or tool.active:
                raise ValueError(
                    "An existing tool owner must be unbound before replacement"
                )
            displaced.append((tool, owner))
        return displaced

    def _release_tools(self, registry):
        """Release exact current registrations and reattach verified inactive definitions."""
        registry.func_list[:] = [
            tool
            for tool in registry.func_list
            if not any(tool is own for own in self.tools)
        ]
        stars = self.context.get_all_stars()
        for tool, owner in self._displaced_tools:
            if (
                not tool.active
                and not owner.activated
                and any(owner is item for item in stars)
                and not any(tool.name == other.name for other in registry.func_list)
            ):
                registry.func_list.append(tool)
        self._displaced_tools.clear()

    async def initialize(self):
        """Reject competing owners before binding the original host services.

        Raises:
            ValueError: An active replaced plugin still owns memory or the channel.
        """
        competing = {
            "astrbot_plugin_autonomous_soul",
            "astrbot_plugin_memory_companion",
            "MemoryCompanion",
        }
        if isinstance(self.config, Mapping) and "qzone" in self.config:
            competing.add("astrbot_plugin_qzone_ultra")
        if isinstance(self.config, Mapping) and "voice" in self.config:
            competing.add("astrbot_plugin_voice_reply")
        if isinstance(self.config, Mapping) and "drawing" in self.config:
            competing.add("astrbot_plugin_omnidraw")
        if isinstance(self.config, Mapping) and "search" in self.config:
            competing.add("astrbot_plugin_anysearch")
        if isinstance(self.config, Mapping) and "poke" in self.config:
            competing.add("astrbot_plugin_pokepro")
        if isinstance(self.config, Mapping) and "likes" in self.config:
            competing.add("astrbot_plugin_zanwo")
        if isinstance(self.config, Mapping) and "group_signin" in self.config:
            competing.add("astrbot_plugin_group_signin")
        if isinstance(self.config, Mapping) and "parser" in self.config:
            competing.add("astrbot_plugin_parser")
        if isinstance(self.config, Mapping) and "identity" in self.config:
            competing.add("astrbot_plugin_identity_context")
        if isinstance(self.config, Mapping) and "pixiv" in self.config:
            competing.add("astrbot_plugin_get_px")
        if isinstance(self.config, Mapping) and "video" in self.config:
            competing.add("astrbot_plugin_video_reference_vision")
        if (
            isinstance(self.config, Mapping)
            and isinstance(self.config.get("presentation"), Mapping)
            and "answer_card" in self.config["presentation"]
        ):
            competing.add("astrbot_plugin_answer_card")
        if (
            isinstance(self.config, Mapping)
            and isinstance(self.config.get("expression"), Mapping)
            and "meme" in self.config["expression"]
        ):
            competing.add("meme_manager")
        self.replaced_plugin_owners = frozenset(competing)
        if not isinstance(self.config, Mapping) or not isinstance(
            self.config.get("memory"), Mapping
        ):
            raise ValueError("Original host feature configuration is unavailable")
        registry = self.context.get_llm_tool_manager()
        self.tools.extend(await self._available_audio_tools())
        self._check_tool_owners(registry)
        await self.services.initialize()
        try:
            card_settings = self.config.get("presentation", {}).get("answer_card")
            if isinstance(card_settings, Mapping):
                from astrbot.core.companion.answer_card import AnswerCardDelivery

                self.answer_cards = AnswerCardDelivery(self.context, card_settings)
            if capability_enabled(self.config, "memory"):
                if (
                    getattr(self.context, "companion_consolidation_schedule", None)
                    is not None
                ):
                    raise ValueError("Another consolidation schedule owner is attached")
                self.consolidation_schedule = HostConsolidationSchedule(self.context)
                self.context.companion_consolidation_schedule = (
                    self.consolidation_schedule
                )
                await self.consolidation_schedule.initialize()
            if (
                isinstance(self.config.get("expression"), Mapping)
                and isinstance(self.config["expression"].get("meme"), Mapping)
                and capability_enabled(self.config, "expression.meme", default=False)
            ):
                self.memes = HostMemes(self.context)
                self.memes.initialize()
            if "parser" in self.config and capability_enabled(self.config, "parser"):
                self.parser = HostParser(self.context)
                self.parser.initialize()
            if "pixiv" in self.config and capability_enabled(self.config, "pixiv"):
                self.pixiv = HostPixivService(self.context)
                await self.pixiv.initialize()
            if "group_signin" in self.config and capability_enabled(
                self.config, "group_signin"
            ):
                self.group_signin = HostGroupSignin(self.context)
                self.group_signin_schedule = HostGroupSigninSchedule(
                    self.context, self.group_signin
                )
                await self.group_signin_schedule.initialize()
            if "likes" in self.config and capability_enabled(self.config, "likes"):
                self.likes = HostLikes(self.context)
                self.likes_daily = HostLikesDaily(self.context, self.likes)
                await self.likes_daily.initialize()
            if "poke" in self.config and capability_enabled(self.config, "poke"):
                self.poke = HostPoke(self.context)
                self.poke_timer = HostPokeTimer(self.context, self.poke)
                await self.poke_timer.initialize()
            if "search" in self.config and capability_enabled(self.config, "search"):
                self.search = HostSearch(self.context)
                self.search.initialize()
            if "qzone" in self.config and capability_enabled(self.config, "qzone"):
                self.qzone = HostQzoneService(self.context)
                await self.qzone.initialize()
                self.qzone_actions = HostQzoneActions(self.qzone)
                self.qzone_automation = HostQzoneAutomation(self.qzone_actions)
                await self.qzone_automation.initialize()
            if "proactive" in self.config:
                self.proactive_schedule = HostProactiveSchedule(self.context)
                await self.proactive_schedule.initialize()
            disabled = await self._disabled_tool_names()
            for tool in self.tools:
                feature_enabled = (
                    configured_flag(
                        self.config["memory"], "memory_tools", "enable_remember_tool"
                    )
                    if tool.name == "memory_companion_remember"
                    else configured_flag(
                        self.config["memory"], "memory_tools", "enable_recall_tool"
                    )
                    if tool.name
                    in {
                        "memory_companion_read",
                        "memory_companion_recall",
                        "memory_companion_diary_read",
                        "memory_companion_reflection_read",
                        "memory_companion_history_read",
                    }
                    else configured_flag(
                        self.config["memory"], "core_memory", "llm_management_enabled"
                    )
                    if tool.name == "memory_companion_core_memory"
                    else (
                        configured_flag(
                            self.config["memory"], "dossier", "llm_management_enabled"
                        )
                        if isinstance(self.config["memory"].get("dossier"), dict)
                        and "llm_management_enabled" in self.config["memory"]["dossier"]
                        else configured_flag(
                            self.config["memory"],
                            "core_memory",
                            "llm_management_enabled",
                        )
                    )
                    if tool.name == "memory_companion_dossier"
                    else (
                        configured_flag(
                            self.config["memory"],
                            "memory_tools",
                            "enable_reconstruction_tool",
                        )
                        and configured_flag(
                            self.config["memory"], "memory_reconstruction", "enabled"
                        )
                    )
                    if tool.name == "memory_companion_navigate"
                    else configured_flag(
                        self.config["memory"], "memory_tools", "enable_note_tools"
                    )
                    if tool.name
                    in {
                        "memory_companion_note_create",
                        "memory_companion_thread",
                        "memory_companion_note_read",
                        "memory_companion_note_delete",
                    }
                    else True
                )
                tool.active = feature_enabled and tool.name not in disabled
            if (
                not self.services.hooks.active
                or not self.services.scheduler.active
                or self.services.actions._closed
                or self.services.vector_reads._closed
                or any(
                    getattr(self.context, name, None) is not owner
                    for name, owner in (
                        ("companion_hooks", self.services.hooks),
                        ("companion_scheduler", self.services.scheduler),
                        ("companion_vectors", self.services.vector_reads),
                        ("companion_actions", self.services.actions),
                    )
                )
            ):
                raise ValueError("Companion owner closed during tool initialization")
            self._displaced_tools = self._check_tool_owners(registry)
            registry.func_list[:] = [
                tool
                for tool in registry.func_list
                if not any(
                    tool is inactive for inactive, _owner in self._displaced_tools
                )
            ]
            self.context.add_llm_tools(*self.tools)
            self.page_api = CompanionPageApi(self)
            self.page_api.register_routes()
            from astrbot.core.companion.desk_mri_hooks import register_desk_mri_hooks

            try:
                from .desk_mri_api import (
                    _LIVE_BUS,
                    _desk_directory,
                    append_desk_artwork,
                    auto_place_dream_on_desk,
                    read_recent_desk_clue_records,
                )
            except ImportError:
                from desk_mri_api import (
                    _LIVE_BUS,
                    _desk_directory,
                    append_desk_artwork,
                    auto_place_dream_on_desk,
                    read_recent_desk_clue_records,
                )
            register_desk_mri_hooks(
                desk_directory=_desk_directory,
                live_bus_publish=_LIVE_BUS.publish,
                auto_place_dream=auto_place_dream_on_desk,
                read_recent_desk_clue_records=read_recent_desk_clue_records,
                append_desk_artwork=append_desk_artwork,
            )
            await self.services.start_input_recovery()
        except BaseException:
            try:
                from astrbot.core.companion.desk_mri_hooks import clear_desk_mri_hooks

                clear_desk_mri_hooks()
            except Exception:
                pass
            self._cleanup_page_api_and_routes()
            self._release_tools(registry)
            async with AsyncExitStack() as closing:
                if self.qzone is not None:
                    closing.push_async_callback(self.qzone.close)
                closing.push_async_callback(self.services.close)
                if self.consolidation_schedule is not None:
                    closing.push_async_callback(self._close_consolidation_schedule)
                if self.memes is not None:
                    closing.push_async_callback(self.memes.close)
                if self.pixiv is not None:
                    closing.push_async_callback(self.pixiv.close)
                if self.qzone_actions is not None:
                    closing.push_async_callback(self.qzone_actions.close)
                if self.qzone_automation is not None:
                    closing.push_async_callback(self.qzone_automation.close)
                if self.search is not None:
                    closing.push_async_callback(self.search.close)
                if self.poke is not None:
                    closing.push_async_callback(self.poke.close)
                if self.poke_timer is not None:
                    closing.push_async_callback(self.poke_timer.close)
                if self.likes is not None:
                    closing.push_async_callback(self.likes.close)
                if self.likes_daily is not None:
                    closing.push_async_callback(self.likes_daily.close)
                if self.group_signin is not None:
                    closing.push_async_callback(self.group_signin.close)
                if self.group_signin_schedule is not None:
                    closing.push_async_callback(self.group_signin_schedule.close)
                if self.parser is not None:
                    closing.push_async_callback(self.parser.close)
                if self.proactive_schedule is not None:
                    closing.push_async_callback(self.proactive_schedule.close)
                if self.answer_cards is not None:
                    closing.push_async_callback(self.answer_cards.close)
            raise

    @filter.event_message_type(filter.EventMessageType.ALL, priority=10)
    async def observe_parser(self, event):
        """Start independent native parsing under original host plugin filtering."""
        if self.parser is not None:
            await self.parser.observe(event)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("开启解析", alias={"关闭解析"}, desc="管理员切换当前会话的链接解析")
    async def parser_control_command(self, event):
        """Preserve original administrator/window selection and atomic settings.

        Args:
            event: Actual original command event; its current window is the target.
        """
        await run_parser_control_command(self.parser, event)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "登录B站",
        alias={"blogin", "登录b站"},
        desc="管理员扫码登录本实例的 B 站账号，视频解析与音乐共用",
    )
    async def parser_login_command(self, event):
        """Use original administrator filters and the native finite login job.

        Args:
            event: Actual explicit login command, never an agent tool request.
        """
        if self.parser is not None:
            await self.parser.login.run(event)

    @filter.command("下载链接", desc="手动下载链接媒体，使用手动下载大小上限")
    async def parser_download_command(self, event, url: GreedyStr = ""):
        """Download the exact link explicitly supplied in the authorized window."""
        event.stop_event()
        if (
            self.parser is None
            or await prepare_command_input(self.context, event) is None
        ):
            return
        target = url.strip()
        if not target:
            links = await self.parser.quoted_links(event)
            if len(links) != 1:
                yield event.plain_result("请引用一张包含单个链接的卡片，或提供原链接。")
                return
            target = links[0].url
        result = await self.parser.parse_and_send(event, target)
        if result["state"] == "unsupported":
            yield event.plain_result("请提供一条支持的原链接。")
        elif result["state"] == "unavailable":
            yield event.plain_result(
                failure_message(result.get("reason"), result.get("error_code"))
            )

    async def parse_media_url(self, event, url):
        """Use the same actual source-bound parser job as automatic observation.

        Args:
            event: Actual prepared main-tool event, with no model-selected scope.
            url: Explicit source URL; signed resources stay in the private ledger.

        Returns:
            Actual technical delivery outcome, without an extra model invocation.
        """
        if self.parser is None:
            return json.dumps({"state": "permission_denied"})
        return json.dumps(
            await self.parser.parse_and_send(event, url),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "立即打卡",
        alias={"打卡统计", "打卡帮助", "添加打卡", "查看打卡", "删除打卡", "一键打卡"},
        desc="管理员群打卡与实际回执统计",
    )
    async def group_signin_command(self, event, query: GreedyStr):
        """Run the retained command through original permission and source owners.

        Args:
            event: Actual original administrator-filter-selected command event.
            query: Parsed complete target arguments, never a model-selected scope.
        """
        event.stop_event()
        await run_group_signin_command(
            self.group_signin, self.group_signin_schedule, event, query
        )

    def _strip_non_admin_group_local_tools(self, event, request) -> None:
        """Hide admin-only local computer tools, prompts, and skills uniformly in group chats."""
        if (
            isinstance(event, CronMessageEvent)
            or event.get_message_type() != MessageType.GROUP_MESSAGE
        ):
            return
        cfg = self.context.get_config(event.unified_msg_origin)
        if not isinstance(cfg, Mapping):
            return
        provider_settings = cfg.get("provider_settings")
        if (
            not isinstance(provider_settings, Mapping)
            or provider_settings.get("computer_use_runtime") != "local"
            or _member_local_execution_allowed(provider_settings)
        ):
            return
        func_tool = getattr(request, "func_tool", None)
        if func_tool is not None:
            present = [
                name
                for name in _LOCAL_COMPUTER_TOOL_NAMES
                if func_tool.get_tool(name) is not None
            ]
            if present:
                func_tool = copy.copy(func_tool)
                for name in present:
                    func_tool.remove_tool(name)
                request.func_tool = func_tool
        system_prompt = getattr(request, "system_prompt", None)
        if isinstance(system_prompt, str) and system_prompt:
            for pattern in (
                _LOCAL_MODE_PROMPT_RE,
                _LOCAL_NETWORK_POLICY_RE,
                _SKILLS_PROMPT_RE,
            ):
                system_prompt = _strip_prompt_block(system_prompt, pattern)
            request.system_prompt = system_prompt
        parts = getattr(request, "extra_user_content_parts", None)
        if isinstance(parts, list) and parts:
            request.extra_user_content_parts = [
                part
                for part in parts
                if not (
                    isinstance(part, TextPart)
                    and getattr(part, "_no_save", False)
                    and "Current workspace: `" in part.text
                    and "astrbot_execute_shell" in part.text
                )
            ]

    def _qzone_sender_allowed(self, event) -> bool:
        """Mirror HostQzoneService._allowed admin_uins and automated/review scope."""
        companion_cfg = getattr(self.context, "companion_configuration", None)
        if isinstance(companion_cfg, Mapping) and not capability_enabled(
            companion_cfg, "qzone"
        ):
            return False
        qzone = getattr(self, "qzone", None)
        if qzone is not None and not getattr(qzone, "_active", False):
            return False
        configured = event.get_extra("_companion_configured_action")
        if configured is not None and qzone is not None:
            automation = getattr(qzone, "automation", None)
            review = (
                automation.publication.drafts.management
                if automation is not None
                else None
            )
            if (automation is not None and automation.is_current(event)) or (
                review is not None and review.is_current(event)
            ):
                return True
        plugin_cfg = getattr(self, "config", None)
        qzone_cfg = (
            companion_cfg.get("qzone")
            if isinstance(companion_cfg, Mapping)
            and isinstance(companion_cfg.get("qzone"), Mapping)
            else plugin_cfg.get("qzone")
            if isinstance(plugin_cfg, Mapping)
            and isinstance(plugin_cfg.get("qzone"), Mapping)
            else None
        )
        if not isinstance(qzone_cfg, Mapping):
            return False
        admins = qzone_cfg.get("admin_uins", [])
        if isinstance(admins, str):
            admins = admins.replace("\n", ",").split(",")
        if not isinstance(admins, (list, tuple)):
            return False
        admin_set = {str(value).strip() for value in admins if str(value).strip()}
        sender_id = event.get_sender_id()
        sender = str(sender_id).strip() if type(sender_id) in (str, int) else ""
        return configured is None and bool(sender) and sender in admin_set

    def _qzone_group_tools_allowed(self, event) -> bool:
        """Keep group Qzone tool exposure invariant across speakers for cache stability."""
        companion_cfg = getattr(self.context, "companion_configuration", None)
        if isinstance(companion_cfg, Mapping) and not capability_enabled(
            companion_cfg, "qzone"
        ):
            return False
        qzone = getattr(self, "qzone", None)
        if qzone is not None and not getattr(qzone, "_active", False):
            return False
        configured = event.get_extra("_companion_configured_action")
        if configured is not None and qzone is not None:
            automation = getattr(qzone, "automation", None)
            review = (
                automation.publication.drafts.management
                if automation is not None
                else None
            )
            if (automation is not None and automation.is_current(event)) or (
                review is not None and review.is_current(event)
            ):
                return True
        plugin_cfg = getattr(self, "config", None)
        qzone_cfg = (
            companion_cfg.get("qzone")
            if isinstance(companion_cfg, Mapping)
            and isinstance(companion_cfg.get("qzone"), Mapping)
            else plugin_cfg.get("qzone")
            if isinstance(plugin_cfg, Mapping)
            and isinstance(plugin_cfg.get("qzone"), Mapping)
            else None
        )
        if not isinstance(qzone_cfg, Mapping):
            return False
        manage_group = str(qzone_cfg.get("manage_group") or "").strip()
        group_id = str(event.get_group_id() or "").strip()
        return configured is None and bool(manage_group) and group_id == manage_group

    def _strip_out_of_scope_companion_tools(self, event, request) -> None:
        """Hide Qzone and private-only companion tools outside their allowed scope."""
        if isinstance(event, CronMessageEvent):
            return
        func_tool = getattr(request, "func_tool", None)
        if func_tool is None:
            return
        names_to_strip = []
        from astrbot.core.companion.soul.service import verified_owner_turn_domain

        thread = func_tool.get_tool("memory_companion_thread")
        if (
            thread is not None
            and any(
                getattr(thread, "_wrapped", thread) is owned for owned in self.tools
            )
            and not verified_owner_turn_domain(
                self.context,
                persona_id=event.get_extra("_trace_persona_id"),
                event=event,
            )
        ):
            names_to_strip.append(thread.name)
        is_group = bool(
            event.get_message_type() == MessageType.GROUP_MESSAGE
            or event.get_group_id()
        )
        if is_group:
            core_tool = func_tool.get_tool("memory_companion_core_memory")
            if core_tool is not None and any(
                core_tool is owned for owned in self.tools
            ):
                names_to_strip.append("memory_companion_core_memory")
        qzone_visible = (
            self._qzone_group_tools_allowed(event)
            if is_group
            else self._qzone_sender_allowed(event)
        )
        if not qzone_visible:
            for name in _QZONE_TOOL_NAMES:
                tool = func_tool.get_tool(name)
                if tool is not None and any(
                    tool is owned for owned in self.tools
                ):
                    names_to_strip.append(name)
        if names_to_strip:
            func_tool = copy.copy(func_tool)
            for name in names_to_strip:
                func_tool.remove_tool(name)
            request.func_tool = func_tool

    @filter.on_llm_request(priority=-110)
    async def prepare_reply(self, event, request):
        """Use the original selected request without a second generation path.

        Args:
            event: Original event after host source and persona selection.
            request: Original main-agent provider request.
        """
        audio_tool = (
            request.func_tool.get_tool("read_source_audio")
            if request.func_tool
            else None
        )
        if any(audio_tool is tool for tool in self.tools) and not await (
            self._audio_route_available(event.unified_msg_origin)
        ):
            request.func_tool = copy.copy(request.func_tool)
            request.func_tool.remove_tool("read_source_audio")
        voice_tool = (
            request.func_tool.get_tool("send_voice_reply")
            if request.func_tool
            else None
        )
        if any(voice_tool is tool for tool in self.tools) and (
            await HostSpeech.configured_for(self.context, event) is None
        ):
            request.func_tool = copy.copy(request.func_tool)
            request.func_tool.remove_tool("send_voice_reply")
        self._strip_non_admin_group_local_tools(event, request)
        if isinstance(event, CronMessageEvent):
            return
        self._strip_out_of_scope_companion_tools(event, request)
        await self.services.hooks.prepare(event, request)
        if self.memes is not None and not event.is_stopped():
            self.memes.prepare(event, request)
        if self.answer_cards is not None and not event.is_stopped():
            await self.answer_cards.attach_delivery_renderer(event, request)

    @filter.command("卡片", alias={"渲图", "html渲染", "HTML渲染"})
    async def render_answer_card(self, event, content: GreedyStr = ""):
        """Render explicit Markdown or a quoted message locally."""
        event.stop_event()
        cards = self.answer_cards
        if cards is None or not cards.enabled():
            yield event.plain_result("本地答题卡未启用。")
            return
        content = content.strip()
        if not content:
            for part in event.get_messages():
                if not isinstance(part, Reply):
                    continue
                if pending := event.get_extra("_source_record_task"):
                    await asyncio.shield(pending)
                source = await self.context.sources.read(event, str(part.id))
                if source.get("state") == "available":
                    content = str(source.get("text") or "").strip()
                break
        if not content:
            yield event.plain_result(
                "引用要渲染的回复后发「渲图」，或在命令后附上 Markdown／公式。"
            )
            return
        images = await cards.render_explicit(content)
        if images:
            yield event.chain_result(images)
        else:
            fallback = cards.renderer.as_plain_text(content)
            yield event.plain_result("本地答题卡渲染失败，保留原文字：\n" + fallback)

    @filter.on_decorating_result(priority=99999)
    async def decorate_meme_reply(self, event):
        """Finish stream/image-only attachments at the original result boundary.

        Args:
            event: Original stage event after its public stream was consumed.
        """
        result = event.get_result()
        receipt = event.get_extra("_host_response_send_receipt")
        if (
            self.memes is not None
            and result is not None
            and not (isinstance(receipt, ResponseSendReceipt) and receipt.incomplete)
            and (
                result.result_content_type == ResultContentType.STREAMING_FINISH
                or not result.chain
            )
        ):
            await self.memes.deliver_reply(event)

    @filter.after_message_sent()
    async def finish_meme_reply(self, event):
        """Attach selected originals after the host delivered ordinary reply text.

        Args:
            event: Original non-streaming response with actual delivery receipts.
        """
        result = event.get_result()
        receipt = event.get_extra("_host_response_send_receipt")
        if (
            self.memes is not None
            and result is not None
            and result.is_llm_result()
            and isinstance(receipt, ResponseSendReceipt)
            and receipt.context is self.context
            and receipt.result is result
            and receipt.accepted_sends > 0
            and not receipt.incomplete
        ):
            await self.memes.deliver_reply(event)

    async def search_memes(self, event, query):
        """Read attributed configured labels through the original native tool loop.

        Args:
            event: Actual prepared original host event.
            query: Original literal catalog metadata query.

        Returns:
            Compact local candidates without private locators or visual claims.
        """
        result = await self.memes.search(event, query)
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    async def send_meme(self, event, target):
        """Send an exact current library selection through the existing host sender.

        Args:
            event: Actual prepared original host event.
            target: Literal category or an exact candidate offered in this turn.

        Returns:
            Actual technical receipt; a configured label is not pixel evidence.
        """
        result = await self.memes.send(event, target)
        references = ()
        if result.get("state") == "acknowledged" and result.get("image", {}).get(
            "reference"
        ):
            reference = result["image"]["reference"]
            references = (
                SourceReference(
                    scope=self.context.sources._scope(event),
                    persona_id=event.get_extra("_trace_persona_id"),
                    namespace=reference["namespace"],
                    source_id=reference["source_id"],
                    revision=reference["revision"],
                ),
            )
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                )
            ],
            content_sources={0: references} if references else {},
        )

    @filter.command(
        "anysearch",
        alias={"搜索", "websearch"},
        desc="AnySearch 搜索、批量检索与网页提取",
    )
    async def search_command(self, event, query: GreedyStr):
        """Handle the retained explicit command without ordinary chat generation.

        Args:
            event: Original command event selected by AstrBot's command filters.
            query: Original rest-of-command argument, with no private caller scope.
        """
        event.stop_event()
        if self.search is not None:
            await run_search_command(self.search, event, query)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "看稿",
        alias={
            "查看稿件",
            "过稿",
            "通过稿件",
            "通过投稿",
            "拒稿",
            "拒绝稿件",
            "拒绝投稿",
            "回评",
            "回复评论",
            "查评",
            "检查回评",
            "自动回评",
        },
        desc="查看或审核实际保存的QQ空间稿件",
    )
    async def qzone_review_command(self, event, query: GreedyStr):
        """Preserve original QQ review syntax on actual native draft versions.

        Args:
            event: Actual original command selected by native administrator filters.
            query: Original numeric draft ID and optional explicit rejection reason.
        """
        event.stop_event()
        if self.qzone_automation is not None:
            await run_review_command(
                self.qzone_automation.publication.drafts, event, query
            )

    @filter.command(
        "投稿", alias={"匿名投稿", "撤稿"}, desc="提交或撤回待审核的QQ空间投稿"
    )
    async def qzone_submission_command(self, event, query: GreedyStr):
        """Run an explicit member submission command without chat generation.

        Args:
            event: Actual original command selected by native entry filters.
            query: Parsed command remainder. The stored original supplies content.
        """
        await run_submission_command(
            self.qzone_automation.publication.drafts
            if self.qzone_automation is not None
            else None,
            event,
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "写说说", alias={"写稿"}, desc="按当前模型配置撰写待审核的QQ空间稿件"
    )
    async def qzone_write_command(self, event):
        await run_submission_command(
            self.qzone_automation.publication.drafts
            if self.qzone_automation is not None
            else None,
            event,
            generated=True,
        )

    @filter.command_group("qzone")
    def qzone_commands(self):
        """Expose explicit native QQ-space commands to the authorized administrator."""

    @filter.permission_type(filter.PermissionType.ADMIN)
    @qzone_commands.command("post")
    async def qzone_post_command(self, event, content: GreedyStr):
        """Publish the literal command text and its original attachments."""
        await run_publication_command(self.qzone_actions, event)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @qzone_commands.command("status", alias={"videoauth", "autovideoauth"})
    async def qzone_status_command(self, event):
        """Report the current native account and H5 credential binding."""
        await run_publication_command(self.qzone_actions, event, status=True)

    @filter.command("p", desc="按当前来源与画质搜索并发送图片")
    async def pixiv_command(self, event, query: GreedyStr):
        """Use the original image command under the host command lifecycle.

        Args:
            event: Original source-bound command event.
            query: Complete original rest-of-command text.
        """
        if self.pixiv is not None:
            event.stop_event()
            await run_pixiv_command(self.pixiv, event, query)

    @filter.custom_filter(PluginPixivAutoTriggerFilter)
    async def pixiv_auto_trigger(self, event):
        """Retain the configured optional natural-language image entry.

        Args:
            event: Actual original message matched by the original expression.
        """
        if self.pixiv is None:
            return
        settings = self.pixiv.configuration
        source = settings.get("pixiv_source", settings)
        if source.get("auto_trigger_enabled", False) is not True:
            return
        text = event.get_message_str()
        max_count = source.get("max_count", 5)
        if parse_natural_pixiv_query(text, max_count=max_count) is None:
            return
        result = await run_pixiv_command(
            self.pixiv, event, text, natural=True
        )
        if isinstance(result, dict) and result.get("state") in {
            "acknowledged",
            "submitted",
            "unknown",
            "rate_limited",
        }:
            event.stop_event()

    @filter.command("戳", alias={"戳我", "戳全体成员"}, desc="按当前配置执行戳一戳")
    async def poke_command(self, event, query: GreedyStr):
        """Retain explicit commands under original plugin and permission filters.

        Args:
            event: Actual command event, never a model-created synthetic message.
            query: Complete original rest-of-command argument.
        """
        event.stop_event()
        if self.poke is not None:
            await run_poke_command(self.poke, event, query)

    @filter.custom_filter(SharedMemoryCommandFilter)
    async def shared_memory_command(self, event):
        """Apply explicit sharing from the actual platform sender."""
        notes = getattr(self.context, "companion_notes", None)
        if notes is not None:
            await run_shared_memory_command(notes, event)

    @filter.regex(r"^/?赞(?:我|\s*\d{5,15})?\s*$")
    async def like_command(self, event):
        """Keep literal like commands in the original filtered command pipeline.

        Args:
            event: Actual original source event, already regex-selected by AstrBot.
        """
        # Apply the same literal guard used by HostLikes even when a platform
        # mention was consumed separately from message_str. Prose is not a like.
        text = re.sub(r"<@!?\d+>|@\S+", "", (event.message_str or "")).strip()
        if _LIKE_CMD_RE.fullmatch(text) is None:
            return
        if (
            not event.is_private_chat()
            and not text.startswith("/")
            and not bool(getattr(event, "is_at_or_wake_command", False))
        ):
            return
        if self.likes is not None:
            result = await run_like_command(self.likes, event)
            if result.get("results"):
                event.stop_event()

    async def like_profile(self, event, target="self"):
        """Return profile-like receipts through the original native tool loop.

        Args:
            event: Actual source-bound original tool event.
            target: Actual current speaker alias or an explicit numeric QQ ID.

        Returns:
            Compact truthful per-operation receipts, without a second model call.
        """
        return json.dumps(
            await self.likes.send(event, target),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @filter.command(
        "订阅点赞", alias={"取消订阅点赞", "订阅点赞列表"}, desc="管理每日名片点赞订阅"
    )
    async def like_subscription_command(self, event):
        """Retain self-subscription commands under original host command filters.

        Args:
            event: Actual explicit command, with no model-controlled identity.
        """
        await run_subscription_command(self.likes, self.likes_daily, event)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command(
        "谁赞了bot", alias={"谁赞了你"}, desc="管理员查看当前账号名片点赞记录"
    )
    async def profile_like_list_command(self, event):
        """Keep the original admin read and image rendering on the current account.

        Args:
            event: Original administrator command with current source authority.
        """
        await run_profile_list_command(self.likes, event, self.text_to_image)

    async def recall_own_message(self, event, message_id="", before=0):
        """List or withdraw this bot's own exact messages in the current chat."""
        return json.dumps(
            await self.self_recall.run(event, message_id, before),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def poke_user(self, event, user_id, times=1):
        """Return real per-operation outcomes through the original native tool.

        Args:
            event: Actual source-bound original agent event.
            user_id: Exact QQ target, without model-selected account or window.
            times: Count bounded by the retained functional configuration.

        Returns:
            Compact technical outcomes, never a fabricated success sentence.
        """
        return json.dumps(
            await self.poke.send(event, user_id, times=times),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def send_voice_reply(self, event, spoken_text, delivery_style=""):
        """Use the original configured TTS and actual source-bound delivery receipt.

        Args:
            event: Actual prepared host event and original platform sender.
            spoken_text: Exact selected public spoken dialogue.
            delivery_style: Optional existing turn-specific prosody instruction.

        Returns:
            Compact technical receipt, excluding audio resources and credentials.
        """
        return json.dumps(
            await self.services.speech.send(
                event, spoken_text, delivery_style=delivery_style
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @filter.on_llm_response()
    async def complete_reply(self, event, response):
        """Queue same-response private feedback after public streaming.

        Args:
            event: Original event owning actual source and delivery records.
            response: Original runner's filtered final response.
        """
        self.services.hooks.completed(event, response)

    @staticmethod
    def _tool_optimizer_option(prompt, explicit, selection):
        if explicit is not None:
            return explicit
        try:
            options = drawing_selection(
                prompt,
                extra_params=selection.get("extra_params", ""),
                parameters=selection.get("parameters"),
            )
        except (ValueError, TypeError):
            # Let the native service return its usual invalid request receipt.
            return None
        return None if "use_optimizer" in options else False

    async def generate_image(self, event, prompt, *, use_optimizer=None, **selection):
        """Submit one exact image intention through the original native tool owner.

        Args:
            event: Actual source-bound original tool event.
            prompt: Complete explicit drawing description.
            use_optimizer: Explicit opt-in to the translation pass.
            **selection: Explicit route/count/seed/reference/delivery options.

        Returns:
            Compact technical creation/resource/delivery receipt.
        """
        return json.dumps(
            await self.services.drawing.generate(
                event,
                prompt,
                mode="draw",
                use_optimizer=self._tool_optimizer_option(
                    prompt, use_optimizer, selection
                ),
                **selection,
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def generate_selfie(self, event, action, *, use_optimizer=None, **selection):
        """Preserve the configured persona and requested selfie action.

        Args:
            event: Actual original tool event.
            action: Requested pose, clothing or scene, without replacing appearance.
            use_optimizer: Explicit opt-in to the translation pass.
            **selection: Explicit route/count/seed/reference/delivery options.

        Returns:
            Compact actual drawing receipt, not a real-world photograph claim.
        """
        return json.dumps(
            await self.services.drawing.generate(
                event,
                action,
                mode="selfie",
                use_optimizer=self._tool_optimizer_option(
                    action, use_optimizer, selection
                ),
                **selection,
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def share_life_artwork(self, event, entry_id):
        """Send one authorized saved artwork from an autonomous life entry."""
        return json.dumps(
            await self.services.drawing.share_life_artwork(event, entry_id),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def drawing_status(self, event, job_id):
        """Read one exact same-domain job without external requests.

        Args:
            event: Current source-bound event.
            job_id: Exact actual creation or delivery job identity.

        Returns:
            Sanitized local state with no signed URL or raw image content.
        """
        return json.dumps(
            await self.services.drawing.status(event, job_id),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def list_recent_drawings(self, event, limit=5):
        """Return scoped drawing references through the native tool loop.

        Args:
            event: Original prepared drawing consumer.
            limit: Maximum number of recent authorized creation jobs.

        Returns:
            Native JSON tool output, with exact source replay dependencies.
        """
        result = await self.services.drawing.list_recent(event, limit=limit)
        refs = tuple(
            SourceReference(
                scope=self.context.sources._scope(event),
                persona_id=event.get_extra("_trace_persona_id"),
                namespace="drawing",
                source_id=row["creation_job_id"],
                revision=row["images"][0]["reference"]["revision"],
            )
            for row in result["drawings"]
        )
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                )
            ],
            content_sources={0: refs} if refs else {},
        )

    async def search_novelai_artists(self, event, query="", **selection):
        """Read optional explicit catalog choices through the original native tools.

        Args:
            event: Actual selected original host event.
            query: Literal metadata phrase, not an automatic artist decision.
            **selection: Exact kind/page choices from the original tool request.

        Returns:
            Public local metadata without another model or generation request.
        """
        return json.dumps(
            await self.services.drawing.search_artists(event, query, **selection),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def observe_platform(self, event):
        """Reconcile committed platform notices without a synthetic user message.

        Args:
            event: Actual original platform event, already source-bound by the pipeline.
        """
        await self.services.scheduler.platform_changed(event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-80)
    async def observe_poke(self, event):
        """Admit real platform action evidence without fabricating user dialogue.

        Args:
            event: Actual authenticated notice after original plugin/access filters.
        """
        await self.services.hooks.admit_poke(event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-80)
    async def observe_group(self, event):
        """Let actual group input use the original agent's participation decision.

        Args:
            event: Actual original event after earlier commands and parser dispatch.
        """
        await self.services.hooks.admit_group(event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=80)
    async def drawing_command(self, event):
        """Recognize explicit original drawing requests before ordinary chat handling.

        Args:
            event: Original actual received event; quoted text is not a command.
        """
        if not isinstance(self.config, Mapping) or not isinstance(
            self.config.get("drawing"), Mapping
        ):
            return
        settings = self.context.get_config(event.unified_msg_origin)
        raw = strip_non_speaker_supplements(
            event.message_obj.message_str or event.get_message_str()
        )
        command = parse_command(
            raw,
            prefixes=settings.get("wake_prefix") or ["/"],
            # Bare prompts belong only to owner DMs or an actual @bot mention,
            # never to unaddressed group messages or wake words.
            allow_bare=bool(
                event.is_private_chat()
                or (
                    event.get_group_id()
                    and any(
                        getattr(item, "type", None) == "At"
                        and str(getattr(item, "qq", "")) == str(event.get_self_id())
                        for item in event.get_messages()
                    )
                )
            ),
            configuration=self.config["drawing"],
        )
        if command is None:
            return
        event.stop_event()
        before = len(event.get_extra("source_deliveries") or [])
        result = await self.services.drawing.command(event, command)
        if (
            result.get("state") not in {"available", "acknowledged"}
            and len(event.get_extra("source_deliveries") or []) == before
        ):
            await event.send(
                MessageChain(
                    [
                        Plain(
                            "绘图命令未执行：请检查当前提示词、参考图、权限或绘图配置。"
                        )
                    ],
                    type="drawing_status",
                )
            )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("主动状态", desc="查看主动思考时间和发起额度")
    async def proactive_status(self, event):
        """Report proactive planning status to an administrator."""
        if self.proactive_schedule is None:
            yield event.plain_result("主动思考未配置。")
            return
        status = await self.proactive_schedule.status()
        due = status["next_think_at"]
        next_think = (
            datetime.fromtimestamp(due, ZoneInfo(status["timezone"])).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            if due is not None
            else "未安排"
        )
        start, end = status["quiet_hours_start"], status["quiet_hours_end"]
        quiet = f"{start:02d}:00–{end:02d}:00" if start != end else "未设置"
        yield event.plain_result(
            f"主动思考｜{'开启' if status['enabled'] else '关闭'}\n"
            f"下次思考 {next_think}\n"
            f"今日主动发起 {status['daily_count']}/{status['daily_limit']} 次\n"
            f"免打扰 {quiet}（{status['timezone']}）\n"
            f"上次结果 {_PROACTIVE_OUTCOMES.get(status['last_outcome'], '暂无')}"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("主动思考", desc="按当前权限立即运行一轮主动思考")
    async def proactive_think(self, event):
        """Run one normal planning pass outside the existing wait timer."""
        if self.proactive_schedule is None:
            yield event.plain_result("主动思考未配置。")
            return
        outcome = await self.proactive_schedule.run_once(force=True)
        yield event.plain_result(_PROACTIVE_OUTCOMES.get(outcome, "思考暂缓。"))

    async def _close_consolidation_schedule(self):
        """Close and detach this plugin's background consolidation schedule owner."""
        schedule = self.consolidation_schedule
        if schedule is None:
            return
        try:
            await schedule.close()
        finally:
            if (
                getattr(self.context, "companion_consolidation_schedule", None)
                is schedule
            ):
                self.context.companion_consolidation_schedule = None

    def _cleanup_page_api_and_routes(self):
        """Release CompanionPageApi caches and remove registered plugin web routes."""
        page_api = self.page_api
        self.page_api = None
        if page_api is not None:
            thumb_cache = getattr(page_api, "_meme_thumb_cache", None)
            if isinstance(thumb_cache, dict):
                thumb_cache.clear()
            snap_cache = getattr(page_api, "_meme_snapshot_cache", None)
            if isinstance(snap_cache, dict):
                snap_cache.clear()
        unregister = getattr(self.context, "unregister_web_apis_by_module", None)
        if callable(unregister) and hasattr(self.context, "registered_web_apis"):
            unregister(type(self).__module__)
        routes = getattr(self.context, "registered_web_apis", None)
        if isinstance(routes, list):
            plugin_mod = type(self).__module__
            routes[:] = [
                route for route in routes
                if not (
                    (isinstance(route, (tuple, list)) and route and str(route[0]).startswith("/astrbot_plugin_cat_companion/"))
                    or (isinstance(route, (tuple, list)) and len(route) > 1 and getattr(route[1], "__module__", None) == plugin_mod)
                )
            ]

    async def terminate(self):
        """Drain only these original-host services on disable/reload/shutdown."""
        try:
            from astrbot.core.companion.desk_mri_hooks import clear_desk_mri_hooks

            clear_desk_mri_hooks()
        except Exception:
            pass
        self._cleanup_page_api_and_routes()
        try:
            try:
                from .desk_mri_api import shutdown_desk_mri_runtime
            except ImportError:
                from desk_mri_api import shutdown_desk_mri_runtime
            await shutdown_desk_mri_runtime()
        except Exception as exc:
            logging.getLogger(__name__).warning("Desk/MRI runtime shutdown failed (%s)", type(exc).__name__)
        try:
            async with AsyncExitStack() as closing:
                if self.qzone is not None:
                    closing.push_async_callback(self.qzone.close)
                closing.push_async_callback(self.services.close)
                if self.answer_cards is not None:
                    closing.push_async_callback(self.answer_cards.close)
                if self.consolidation_schedule is not None:
                    closing.push_async_callback(self._close_consolidation_schedule)
                if self.pixiv is not None:
                    closing.push_async_callback(self.pixiv.close)
                if self.memes is not None:
                    closing.push_async_callback(self.memes.close)
                if self.qzone_actions is not None:
                    closing.push_async_callback(self.qzone_actions.close)
                if self.qzone_automation is not None:
                    closing.push_async_callback(self.qzone_automation.close)
                if self.search is not None:
                    closing.push_async_callback(self.search.close)
                if self.poke is not None:
                    closing.push_async_callback(self.poke.close)
                if self.poke_timer is not None:
                    closing.push_async_callback(self.poke_timer.close)
                if self.likes is not None:
                    closing.push_async_callback(self.likes.close)
                if self.likes_daily is not None:
                    closing.push_async_callback(self.likes_daily.close)
                if self.group_signin is not None:
                    closing.push_async_callback(self.group_signin.close)
                if self.group_signin_schedule is not None:
                    closing.push_async_callback(self.group_signin_schedule.close)
                if self.parser is not None:
                    closing.push_async_callback(self.parser.close)
                if self.proactive_schedule is not None:
                    closing.push_async_callback(self.proactive_schedule.close)
        finally:
            registry = self.context.get_llm_tool_manager()
            self._release_tools(registry)
            self._cleanup_page_api_and_routes()

    async def search_web(
        self, event, query, max_results=5, freshness="", content_types=None
    ):
        """Run the retained web-search tool using the original prepared event.

        Args:
            event: Original host event with the selected persona and input sources.
            query: Actual search text.
            max_results: Retained remote result count.
            freshness: Retained optional freshness filter.
            content_types: Retained content-type selection.

        Returns:
            Complete external evidence and a trusted native source citation.
        """
        if self.search is None:
            raise ValueError("Original search owner is unavailable")
        return await self.search.search(
            event,
            query,
            max_results=max_results,
            freshness=freshness,
            content_types=content_types,
        )

    async def extract_web_page(self, event, url):
        """Read one public page through the retained configured search service.

        Args:
            event: Original prepared host event.
            url: Explicit public page URL, never a local path or a new chat scope.

        Returns:
            Full external page evidence or a content-free unavailable result.
        """
        if self.search is None:
            raise ValueError("Original search owner is unavailable")
        return await self.search.extract(event, url)

    async def batch_search_web(
        self, event, queries, max_results=5, freshness="", content_types=""
    ):
        """Execute one original remote batch using the same source/access owner.

        Args:
            event: Original prepared host event.
            queries: Retained JSON array or comma-separated query syntax.
            max_results: Default count for each query.
            freshness: Default freshness for each query.
            content_types: Default retained content types.

        Returns:
            Complete results in their original order, with one native citation.
        """
        if self.search is None:
            raise ValueError("Original search owner is unavailable")
        return await self.search.batch(
            event,
            queries,
            max_results=max_results,
            freshness=freshness,
            content_types=content_types,
        )

    async def navigate_memory(
        self,
        event,
        action="",
        query="",
        cue="",
        tag="",
        memory_ids=None,
        node_type="",
        limit=0,
    ):
        """Execute the original memory navigation step through the native tool loop.

        Args:
            event: Actual prepared host consumer.
            action: Original one-step navigation action.
            query: Optional natural-language evidence question.
            cue: Actual previous evidence's cue.
            tag: Stored association dimension.
            memory_ids: Actual prior memory citations.
            node_type: Optional original graph endpoint type.
            limit: Original configured page size override.

        Returns:
            Complete attributed evidence with private native history lineage.
        """
        result = await self.memory.navigate(
            event,
            action,
            query=query,
            cue=cue,
            tag=tag,
            memory_ids=memory_ids,
            node_type=node_type,
            limit=limit,
        )
        references = result.pop("_references", ())
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                )
            ],
            content_sources={0: references} if references else {},
        )

    async def personal_thread(self, event, **options):
        """Return a non-scheduling receipt or revision-bound private reading."""
        result = await self.memory.personal_thread(event, **options)
        if "items" not in result:
            return json.dumps(result, ensure_ascii=False)
        references = await self.context.companion_memory_references.issue(
            event, result["items"], kind="personal_thread"
        )
        return HostToolResult(content=[mcp.types.TextContent(type="text",text=json.dumps(result,ensure_ascii=False))],content_sources={0:references} if references else {})

    async def create_companion_note(self, event, title="", content=""):
        """Create one complete internal bot-owned note in the original store.

        Args:
            event: Actual current prepared main-agent input.
            title: Original title or category.
            content: Original body; omitted content uses the title.

        Returns:
            Actual committed note identity/revision or an explicit failure.
        """
        result = await self.memory.note_create(event, title, content)
        if result.get("ok"):
            await self.services.hooks.refresh_context(
                event, kind="note", identity=result["memory_id"]
            )
        return json.dumps(
            result,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def read_companion_notes(self, event, query="", limit=5):
        """Read current owned notes with original history-safe source pointers.

        Args:
            event: Actual prepared consumer in the current reading window.
            query: Original optional literal ID/title/content query.
            limit: Original whole-note page size.

        Returns:
            Complete bot-authored notes and trusted private source metadata.
        """
        result = await self.memory.note_read(event, query, limit)
        references = tuple(
            SourceReference.model_validate(row.pop("_reference"))
            for row in result.get("notes", [])
        )
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                )
            ],
            content_sources={0: references} if references else {},
        )

    async def read_companion_life(self, event, limit=10):
        return json.dumps(
            await self.memory.life(event, limit=limit),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def delete_companion_note(self, event, memory_id="", title=""):
        """Delete the exact owned ID or uniquely matching original title.

        Args:
            event: Actual prepared current note consumer.
            memory_id: Actual ID returned by note_read.
            title: Original optional exact title.

        Returns:
            Actual deletion receipt, candidates or explicit failure.
        """
        result = await self.memory.note_delete(event, memory_id, title=title)
        if result.get("ok") and result.get("deleted"):
            await self.services.hooks.refresh_context(
                event, kind="note", identity=result["memory_id"]
            )
        return json.dumps(
            result,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def manage_core_memory(
        self,
        event,
        action="",
        label="",
        content="",
        kind="fact",
        priority=50,
        enabled=True,
    ):
        """Manage the actual private user's source-bound core agreements.

        Args:
            event: Original prepared main-agent event.
            action: Original list/set/delete operation or alias.
            label: Stable short block name.
            content: Complete explicitly requested agreement.
            kind: Original block category.
            priority: Original resident priority.
            enabled: Whether the block participates in resident context.

        Returns:
            Durable revision or explicit failure; reads retain actual sources.
        """
        result = await self.memory.core_memory(
            event,
            action=action,
            label=label,
            content=content,
            kind=kind,
            priority=priority,
            enabled=enabled,
        )
        if result.get("ok") and result.get("state") == "committed":
            await self.services.hooks.refresh_context(event)
        return await self._memory_evidence_result(
            event, result, result.get("blocks", []), kind="core_memory"
        )

    async def manage_dossier(
        self,
        event,
        action,
        content="",
        expected_revision=None,
        source_ids=None,
        allow_shrink=False,
    ):
        """Read or update the current window's structured five-section dossier."""
        result = await self.memory.dossier(
            event,
            action=action,
            content=content,
            expected_revision=expected_revision,
            source_ids=source_ids,
            allow_shrink=allow_shrink,
        )
        if result.get("ok") and result.get("state") == "committed":
            await self.services.hooks.refresh_context(event, kind="companion_dossier")
        records = [result["dossier"]] if result.get("dossier") else []
        return await self._memory_evidence_result(
            event, result, records, kind="companion_dossier"
        )

    async def _memory_evidence_result(self, event, result, records, *, kind="memory"):
        """Preserve complete original tool text and its exact interpretation revisions.

        Args:
            event: Actual prepared native tool consumer.
            result: Original public JSON result, never source grants from a model.
            records: Actual selected ordinary or private core agreement revisions.
            kind: Trusted original state category selected by the owning wrapper.

        Returns:
            One actual native text block with private source provenance. Empty
            results publish no source and make no model or network requests.

        Raises:
            ValueError: Current owner, source, revision, feature or input changed.
        """
        refs = ()
        if records:
            prepared = await self.memory._prepared(event)
            owner = self.context.companion_memory_references
            refs = await owner.issue(event, records, kind=kind)
            scope = self.context.sources._scope(event)
            persona = event.get_extra("_trace_persona_id")
            refs = tuple(
                dict.fromkeys(
                    (
                        *refs,
                        *(
                            SourceReference(
                                namespace="platform",
                                source_id=ref["message_id"],
                                revision=ref["revision"],
                                scope=scope,
                                persona_id=persona,
                            )
                            for record in records
                            for ref in record.get("source_refs", [])
                        ),
                    )
                )
            )
            actual = await self.memory._prepared(event)
            allowed = (
                configured_flag(
                    self.config["memory"], "core_memory", "llm_management_enabled"
                )
                if kind == "core_memory"
                else (
                    configured_flag(
                        self.config["memory"], "dossier", "llm_management_enabled"
                    )
                    if isinstance(self.config["memory"].get("dossier"), dict)
                    and "llm_management_enabled" in self.config["memory"]["dossier"]
                    else configured_flag(
                        self.config["memory"], "core_memory", "llm_management_enabled"
                    )
                )
                if kind == "companion_dossier"
                else configured_flag(
                    self.config["memory"], "memory_tools", "enable_recall_tool"
                )
            )
            if (
                not extends_preparation(actual, prepared)
                or not owner.current(event)
                or not allowed
            ):
                raise ValueError("Memory tool consumer changed before result return")
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                )
            ],
            content_sources={0: refs} if refs else {},
        )

    def _platform_evidence_result(self, event, result):
        """Wrap read-only tool output with exact platform SourceReference lineage."""
        scope = self.context.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        refs = tuple(
            SourceReference(
                namespace="platform",
                source_id=str(ref["message_id"]),
                revision=ref["revision"],
                scope=scope,
                persona_id=persona,
            )
            for ref in result.get("source_refs", ())
            if isinstance(ref, Mapping)
            and ref.get("message_id")
            and ref.get("revision")
        )
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                )
            ],
            content_sources={0: refs} if refs else {},
        )

    async def read_companion_diaries(
        self, event, day="", query="", limit=7, include_archived=True
    ):
        """Read own recent native diaries and permitted archived diaries."""
        result = await self.memory.diaries(
            event,
            day=day or None,
            query=query,
            limit=limit,
            include_archived=include_archived,
        )
        return self._platform_evidence_result(event, result)

    async def read_companion_reflections(self, event, query="", limit=10, offset=0):
        """Read own recent private reflections in this conversation window."""
        result = await self.memory.reflections(
            event, query=query, limit=limit, offset=offset
        )
        return self._platform_evidence_result(event, result)

    async def read_native_history(
        self,
        event,
        query="",
        start_time="",
        end_time="",
        sender_id="",
        include_bot_replies=True,
        limit=15,
        offset=0,
        order="desc",
    ):
        """Search and read native chat messages in this conversation window."""
        result = await self.memory.native_history(
            event,
            query=query,
            start_time=start_time,
            end_time=end_time,
            sender_id=sender_id,
            include_bot_replies=include_bot_replies,
            limit=limit,
            offset=offset,
            order=order,
        )
        return self._platform_evidence_result(event, result)

    async def recall_memory(self, event, query, top_k=5):
        """Return complete current candidates to the original native tool loop.

        Args:
            event: Actual original tool event.
            query: Requested memory query.
            top_k: Requested complete-record count.

        Returns:
            Private JSON tool result with attributed interpretations.
        """
        result = await self.memory.recall(event, query, limit=top_k)
        return await self._memory_evidence_result(
            event, result, result.get("memories", [])
        )

    async def read_video(
        self,
        event,
        message_id,
        expected_revision,
        position,
        start_ms=0,
        end_ms=None,
        sample_count=None,
    ):
        """Read selected actual video evidence through the original native tool loop.

        Args:
            event: Actual already prepared event and selected original provider.
            message_id: Actual same-window source ID, not a URL or path.
            expected_revision: Exact revision previously made available to this turn.
            position: Actual video component position.
            start_ms: Inclusive presentation time relative to the original first frame.
            end_ms: Exclusive time, or None through the original end.
            sample_count: Explicit overview size, or None for all interval frames.

        Returns:
            Trusted native media result with exact source and selection provenance.

        Raises:
            ValueError: Source, current native provider or prepared owner is unavailable.
        """
        namespace = "platform"
        source = await self.memory.source(event, message_id)
        if (
            source.get("state") != "available"
            or source.get("revision") != expected_revision
        ):
            ext = await self.context.sources.read_external_source(
                event, "parser", message_id
            )
            if (
                ext.get("state") != "available"
                or ext.get("revision") != expected_revision
            ):
                raise ValueError("Video tool source revision is unavailable")
            namespace = "parser"
        provider = event.get_extra("_companion_chat_provider")
        visual = self.services.visual
        if (
            provider is None
            or visual is None
            or self.context.companion_visual is not visual
        ):
            raise ValueError("Actual native video consumer is unavailable")
        result = await visual.video_result(
            event,
            namespace,
            message_id,
            expected_revision,
            position,
            VideoSelection(start_ms=start_ms, end_ms=end_ms, sample_count=sample_count),
            provider,
        )
        await self.memory._prepared(event)
        return result

    async def read_audio(self, event, message_id, expected_revision, position, kind):
        """Read full actual speech through the same original source/tool ownership.

        Args:
            event: Actual prepared original agent event.
            message_id: Actual same-window source identity.
            expected_revision: Previously observed exact source revision.
            position: Actual record/video component position.
            kind: Original record or video attachment type.

        Returns:
            Complete attributed transcription or explicit unresolved task state.

        Raises:
            ValueError: Source, original audio owner or prepared authority changed.
        """
        namespace = "platform"
        source = await self.memory.source(event, message_id)
        if (
            source.get("state") != "available"
            or source.get("revision") != expected_revision
        ):
            ext = await self.context.sources.read_external_source(
                event, "parser", message_id
            )
            if (
                ext.get("state") != "available"
                or ext.get("revision") != expected_revision
            ):
                raise ValueError("Audio tool source revision is unavailable")
            namespace = "parser"
        audio = self.services.audio
        if audio is None or self.context.companion_audio is not audio:
            raise ValueError("Actual original audio owner is unavailable")
        result = await audio.result(
            event, namespace, message_id, expected_revision, position, kind=kind
        )
        await self.memory._prepared(event)
        return result

    async def publish_qzone_post(
        self, event, content, sync_weibo=False, media=None, verbatim=False
    ):
        """Publish through the same host intent/account owner.

        Args:
            event: Original source-bound admin event.
            content: Complete supplied post text.
            sync_weibo: Explicit cross-post choice.
            media: Actual owned source-media references.
            verbatim: Explicit admin/user opt-out of Layer 1+2 review. Never set
                by model inference; default chat-tool calls remain reviewed.

        Returns:
            A compact actual technical receipt for the original native tool loop.
        """
        if type(verbatim) is not bool or type(sync_weibo) is not bool:
            raise ValueError("verbatim and sync_weibo must be booleans")
        prepared = await self.memory._prepared(event)
        # HostQzoneActions.publish owns Layer 1+2 exactly once. Do not review
        # here as well, and keep autonomous direct publishing (no PC drafts).
        return json.dumps(
            await self.qzone_actions.publish(
                event,
                prepared,
                text=content,
                sync_weibo=sync_weibo,
                media=() if media is None else media,
                review_mode="literal" if verbatim else "auto",
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def _qzone_action_targets(
        self,
        event,
        *,
        source_id=None,
        expected_revision=None,
        target_uin=0,
        hostuin=0,
        selector="latest",
        fid="",
        appid=311,
        latest=False,
        index=0,
        delete=False,
        detail=False,
    ):
        """Resolve exact or original natural action arguments through one owner.

        Args:
            event: Actual original administrator event and current persona.
            source_id: Exact observed post citation, paired with its revision.
            expected_revision: Previously observed source revision.
            target_uin: Original explicit account argument.
            hostuin: Original compatibility account argument.
            selector: Original latest, ordinal, range or actual post ID.
            fid: Original exact post ID argument.
            appid: Original application ID, currently 311.
            latest: Select the latest post when no other selector is supplied.
            index: Original one-based ordinal compatibility argument.
            delete: Restrict natural selection to the authenticated bot profile.
            detail: Resolve actual comments before comment/reply deletion.

        Returns:
            Exact ordered post/revision pairs and optional selection metadata.

        Raises:
            _QzoneToolArgumentsError: The supplied action arguments are invalid.
            ValueError: The source cannot be resolved.
        """
        if (source_id is None) != (expected_revision is None):
            raise _QzoneToolArgumentsError(
                "QQ-space source ID and revision must be supplied together"
            )
        if (
            not isinstance(selector, str)
            or not isinstance(fid, str)
            or type(latest) is not bool
            or type(index) is not int
            or index < 0
        ):
            raise _QzoneToolArgumentsError("Invalid QQ-space action selector")
        if source_id is not None:
            if (
                not isinstance(source_id, str)
                or not source_id
                or not isinstance(expected_revision, str)
                or not expected_revision
            ):
                raise _QzoneToolArgumentsError("QQ-space source revision is invalid")
            if (
                target_uin
                or hostuin
                or selector not in {"", "latest"}
                or fid
                or appid != 311
                or latest
                or index
            ):
                raise _QzoneToolArgumentsError(
                    "Exact QQ-space source targets cannot be mixed with natural selectors"
                )
            return ((source_id, expected_revision),), None
        return await self.qzone_actions.resolve_selection(
            event,
            target_uin=target_uin,
            hostuin=hostuin,
            selector=selector,
            fid=fid,
            appid=appid,
            latest=latest,
            index=index,
            delete=delete,
            detail=detail,
        )

    @staticmethod
    def _qzone_action_result(items, *, selection=None):
        """Preserve exact receipts while exposing incomplete requested ranges.

        Args:
            items: Actual per-target technical receipts from the common owner.
            selection: Requested and available range counts, or None for exact IDs.

        Returns:
            One unchanged exact receipt, or explicit aggregate counts and outcomes.
        """
        complete = selection is None or selection.get("range_complete") is True
        if len(items) == 1 and complete:
            return {**items[0], **({"selection": selection} if selection else {})}
        acknowledged = [item for item in items if item.get("state") == "acknowledged"]
        return {
            "state": "acknowledged"
            if len(acknowledged) == len(items) and complete
            else "partial",
            "items": items,
            "count": len(items),
            "acknowledged_count": len(acknowledged),
            **({"selection": selection} if selection else {}),
        }

    @_qzone_tool_arguments
    async def comment_qzone_post(
        self,
        event,
        source_id=None,
        expected_revision=None,
        content="",
        private=False,
        target_uin=0,
        selector="latest",
        hostuin=0,
        fid="",
        appid=311,
        latest=False,
        index=0,
        auto_generate=True,
        like_after_comment=False,
    ):
        """Comment with supplied text on exact or naturally selected actual posts.

        Args:
            event: Original source-bound admin event.
            source_id: Actual author/post citation.
            expected_revision: Exact observed post revision.
            content: Complete supplied comment text.
            private: Explicit private-comment choice.
            target_uin: Original target account, or the actual mention/self default.
            selector: Original latest, ordinal, range or exact post selector.
            hostuin: Original account compatibility alias.
            fid: Original exact post identifier.
            appid: Original application ID, currently 311.
            latest: Original latest compatibility flag.
            index: Original one-based ordinal compatibility argument.
            auto_generate: Use the currently configured comment model once when
                supplied content is empty; nonempty literal content is preserved.
            like_after_comment: Submit a separate like only after actual comment acknowledgment.

        Returns:
            A compact actual receipt or uncertainty; literal content adds no model call.
        """
        if (
            not isinstance(content, str)
            or type(auto_generate) is not bool
            or type(private) is not bool
            or type(like_after_comment) is not bool
        ):
            raise _QzoneToolArgumentsError("Invalid QQ-space comment")
        if not content.strip() and not auto_generate:
            raise _QzoneToolArgumentsError("QQ-space comment content is empty")
        prepared = await self.memory._prepared(event)
        targets, selection = await self._qzone_action_targets(
            event,
            source_id=source_id,
            expected_revision=expected_revision,
            target_uin=target_uin,
            hostuin=hostuin,
            selector=selector,
            fid=fid,
            appid=appid,
            latest=latest,
            index=index,
        )
        if not content.strip():
            targets = await self.qzone_actions.drafts.prepare(
                event, targets, strict=source_id is not None
            )
        results = []
        for post, revision in targets:
            text, binding = content, None
            if not content.strip():
                draft = await self.qzone_actions.drafts.comment(
                    event, prepared, post, revision
                )
                if draft.get("state") != "acknowledged":
                    results.append(
                        {
                            "state": draft.get("state", "unknown"),
                            "reason": draft.get(
                                "reason", "comment_generation_unavailable"
                            ),
                            "draft_job_id": draft.get("job_id"),
                            "post_id": post.split("/", 1)[1],
                        }
                    )
                    continue
                text, binding = draft["content"], draft["generation_binding"]
            receipt = await self.qzone_actions.comment(
                event,
                prepared,
                source_id=post,
                expected_revision=revision,
                text=text,
                private=private,
                generation_binding=binding,
            )
            if like_after_comment and receipt.get("state") == "acknowledged":
                liked = await self.qzone_actions.like(
                    event,
                    prepared,
                    source_id=post,
                    expected_revision=revision,
                )
                receipt = {
                    **receipt,
                    "state": "acknowledged"
                    if liked.get("state") == "acknowledged"
                    else "partial",
                    "comment_result": receipt,
                    "like_result": liked,
                }
            results.append(receipt)
        return json.dumps(
            self._qzone_action_result(results, selection=selection),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @_qzone_tool_arguments
    async def delete_qzone_post(
        self,
        event,
        source_id=None,
        expected_revision=None,
        target_uin=0,
        selector="latest",
        hostuin=0,
        fid="",
        appid=311,
        latest=False,
        index=0,
    ):
        """Delete this bot's latest post with `latest=True` or use an exact target.

        Args:
            event: Original source-bound admin event.
            source_id: Actual owned post citation.
            expected_revision: Exact observed post revision.
            target_uin: Explicit account, which must be this authenticated bot.
            selector: Original self-profile latest, ordinal, range or exact ID.
            hostuin: Original account alias, also restricted to this bot.
            fid: Original exact post identifier.
            appid: Original application ID, currently 311.
            latest: Original latest compatibility flag.
            index: Original one-based ordinal compatibility argument.

        Returns:
            A compact actual target acknowledgment or uncertainty.

        Raises:
            ValueError: Target arguments conflict or select another account.
        """
        prepared = await self.memory._prepared(event)
        targets, selection = await self._qzone_action_targets(
            event,
            source_id=source_id,
            expected_revision=expected_revision,
            target_uin=target_uin,
            hostuin=hostuin,
            selector=selector,
            fid=fid,
            appid=appid,
            latest=latest,
            index=index,
            delete=True,
        )
        results = [
            await self.qzone_actions.delete(
                event, prepared, source_id=post, expected_revision=revision
            )
            for post, revision in targets
        ]
        return json.dumps(
            self._qzone_action_result(results, selection=selection),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @_qzone_tool_arguments
    async def delete_qzone_comment(
        self,
        event,
        target_uin=0,
        selector="latest",
        comment_selector="latest",
        comment_id="",
        reply_id="",
        fid="",
        hostuin=0,
        appid=311,
        source_id=None,
        expected_revision=None,
    ):
        """Delete one exact observed comment or child with original tool arguments.

        Args:
            event: Original prepared administrator event.
            target_uin: Explicit original post owner, or actual mention/self default.
            selector: Original post selector; exactly one post must be selected.
            comment_selector: Latest observed root, ordinal or unique keyword.
            comment_id: Optional exact root comment ID.
            reply_id: Optional child ID under that selected root.
            fid: Original exact post identifier.
            hostuin: Original post-owner compatibility alias.
            appid: Original post application, currently 311.
            source_id: Optional actual previously observed post citation.
            expected_revision: Its exact actual revision, paired with source_id.

        Returns:
            Actual target and acknowledgment/unknown receipt. No model rewrites
            the result; an unmatched or ambiguous selector never deletes a row.
        """
        prepared = await self.memory._prepared(event)
        targets, _selection = await self._qzone_action_targets(
            event,
            source_id=source_id,
            expected_revision=expected_revision,
            target_uin=target_uin,
            hostuin=hostuin,
            selector=selector,
            fid=fid,
            appid=appid,
            detail=True,
        )
        if len(targets) != 1:
            return json.dumps(
                {"state": "ambiguous_target", "available_posts": len(targets)}
            )
        post, revision = targets[0]
        try:
            result = await self.qzone_actions.delete_comment(
                event,
                prepared,
                source_id=post,
                expected_revision=revision,
                comment_selector=comment_selector,
                comment_id=comment_id,
                reply_id=reply_id,
            )
        except ValueError:
            result = {
                "state": "target_unavailable",
                "reason": "comment_missing_or_ambiguous",
            }
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    @_qzone_tool_arguments
    async def like_qzone_post(
        self,
        event,
        source_id=None,
        expected_revision=None,
        unlike=False,
        target_uin=0,
        selector="latest",
        hostuin=0,
        fid="",
        appid=311,
        latest=False,
        index=0,
    ):
        """Like or unlike exact or naturally selected primary posts.

        Args:
            event: Original source-bound admin event.
            source_id: Actual author/post citation.
            expected_revision: Exact observed post revision.
            unlike: True to remove the like instead of adding it.
            target_uin: Original target account, or actual mention/self default.
            selector: Original latest, ordinal, range or exact post selector.
            hostuin: Original account compatibility alias.
            fid: Original exact post identifier.
            appid: Original application ID, currently 311.
            latest: Original latest compatibility flag.
            index: Original one-based ordinal compatibility argument.

        Returns:
            A compact actual technical receipt or uncertainty.
        """
        if type(unlike) is not bool:
            raise _QzoneToolArgumentsError("Invalid QQ-space unlike choice")
        prepared = await self.memory._prepared(event)
        targets, selection = await self._qzone_action_targets(
            event,
            source_id=source_id,
            expected_revision=expected_revision,
            target_uin=target_uin,
            hostuin=hostuin,
            selector=selector,
            fid=fid,
            appid=appid,
            latest=latest,
            index=index,
        )
        results = [
            await self.qzone_actions.like(
                event,
                prepared,
                source_id=post,
                expected_revision=revision,
                liked=not unlike,
            )
            for post, revision in targets
        ]
        return json.dumps(
            self._qzone_action_result(results, selection=selection),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def get_qzone_status(self, event):
        """Read the current administrator's actual QQ-space service status.

        Args:
            event: Original prepared source-bound tool consumer.

        Returns:
            Safe actual local readiness, never credentials or a fabricated login.
        """
        await self.memory._prepared(event)
        return json.dumps(
            await self.qzone.status(event), ensure_ascii=False, separators=(",", ":")
        )

    async def qzone_action_status(self, event, job_id):
        """Read a current authorized local result without external verification.

        Args:
            event: Original source-bound admin event.
            job_id: Exact actual QQ-space job citation.

        Returns:
            A compact current authorized receipt or content-free unavailability.
        """
        await self.memory._prepared(event)
        return json.dumps(
            await self.qzone_actions.status(event, job_id),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def view_qzone_post(
        self,
        event,
        author_id=None,
        post_id=None,
        target_uin=0,
        selector="latest",
        detail=True,
        hostuin=0,
        fid="",
        appid=311,
    ):
        """Inspect this bot's latest post by default in an administrator private chat.

        Args:
            event: Actual host event carrying the selected persona and source.
            author_id: Actual post author ID.
            post_id: Exact post identifier.
            target_uin: Original optional explicit author account.
            selector: Original latest, ordinal, range or post ID selection.
            detail: Whether complete selected detail/comments are requested.
            hostuin: Original author alias.
            fid: Original exact post ID alias.
            appid: Original application ID, currently 311.

        Returns:
            Native text/image tool result, without a public protocol send.
        """
        await self.memory._prepared(event)
        return await self.qzone.read_selection(
            event,
            author_id=author_id,
            post_id=post_id,
            target_uin=target_uin,
            selector=selector,
            detail=detail,
            hostuin=hostuin,
            fid=fid,
            appid=appid,
        )

    async def detail_qzone_post(self, event, hostuin, fid, appid=311):
        """Restore the original detail tool using the same source/visual owner.

        Args:
            event: Actual prepared tool event.
            hostuin: Explicit original author account.
            fid: Explicit original post identifier.
            appid: Original application ID, currently 311.

        Returns:
            Complete native source text and prepared original-image evidence.
        """
        await self.memory._prepared(event)
        return await self.qzone.read_selection(
            event, hostuin=hostuin, fid=fid, appid=appid
        )

    async def list_qzone_drafts(self, event, limit=5):
        """Inspect pending drafts via their actual reviewer and source owner.

        Args:
            event: Current source-bound reviewer.
            limit: Maximum number of pending drafts to show.

        Returns:
            Existing draft text and review evidence, without publishing.
        """
        await self.memory._prepared(event)
        return await self.qzone_automation.publication.drafts.list_pending_for_tool(
            event, limit=limit
        )

    async def list_qzone_posts(
        self,
        event,
        author_id=None,
        offset=0,
        count=None,
        target_uin=0,
        hostuin=0,
        limit=None,
        cursor="",
        scope="auto",
    ):
        """Read a feed, including recent own posts with `scope="self"`.

        Args:
            event: Original prepared host event.
            author_id: Actual author account.
            offset: Explicit page offset.
            count: Configured-bounded page count.
            target_uin: Original feed author argument, zero for account feed.
            hostuin: Original author compatibility alias.
            limit: Original maximum requested feed items.
            cursor: Local opaque continuation returned by this source owner.
            scope: Original auto/self/profile selection, or explicit active feed.

        Returns:
            Complete attributed source evidence and prepared original images.
        """
        await self.memory._prepared(event)
        if (
            author_id is not None
            and not cursor
            and scope == "auto"
            and not target_uin
            and not hostuin
            and limit is None
        ):
            return await self.qzone.list_posts(
                event,
                author_id=author_id,
                offset=offset,
                count=20 if count is None else count,
            )
        if offset or count is not None and limit is not None and count != limit:
            raise ValueError("Conflicting QQ-space feed pagination arguments")
        if author_id is not None:
            if target_uin and str(target_uin) != str(author_id):
                raise ValueError("Conflicting QQ-space feed authors")
            target_uin = author_id
        return await self.qzone.feeds.list(
            event,
            target_uin=target_uin,
            hostuin=hostuin,
            limit=limit if limit is not None else count if count is not None else 5,
            cursor=cursor,
            scope=scope,
        )

    async def read_retained_history(self, event, source_id="", query="", offset=0):
        """Read original h_/i_/q_ archive pages with native source/media lineage."""
        await self.memory._prepared(event)
        return await self.context.companion_retained_history.read(
            event, source_id, query, offset
        )

    async def read_memory(self, event, memory_id, expected_revision=None):
        """Read an exact authorized current citation through the original tool loop.

        Args:
            event: Actual original tool event.
            memory_id: Exact memory citation.
            expected_revision: Optional expected current revision.

        Returns:
            Complete private tool result or explicit unavailable/stale state.
        """
        result = await self.memory.read(
            event, memory_id, expected_revision=expected_revision
        )
        return await self._memory_evidence_result(
            event,
            result,
            [result["memory"]] if result.get("state") == "available" else [],
        )

    async def remember_memory(
        self,
        event,
        content,
        tags=None,
        memory_type=None,
        continuity_status=None,
        continuity_key=None,
        target_group=None,
    ):
        """Write an explicit source-bound manual memory without another model request.

        Args:
            event: Actual original tool event and prepared evidence.
            content: Attributed interpretation to retain.
            tags: Optional original manual-memory tag metadata.
            memory_type: Optional canonical memory type; defaults to observation.
            continuity_status: Optional open/resolved state for follow-up memories.
            continuity_key: Optional stable key grouping revisions of one follow-up.
            target_group: Optional group id or "all" for follow-up memories.

        Returns:
            Durable private tool receipts, never an invented external action result.
        """
        prepared = event.get_extra("_companion_prepared")
        if prepared is None:
            raise ValueError("Memory tool has no actual prepared input")
        key = hashlib.sha256(
            json.dumps([content, tags or []], ensure_ascii=False).encode()
        ).hexdigest()
        proposal = {
            "key": key,
            "operation": "remember",
            "content": content,
            "source_ids": [
                identity
                for identity, _revision in prepared.execution.source_refs
            ]
            if prepared.execution is not None
            else [prepared.current_id],
            "tags": [] if tags is None else tags,
        }
        # Only forward fields the model actually supplied, so an omitted field
        # keeps the original default instead of overriding it with None.
        for field, value in (
            ("memory_type", memory_type),
            ("continuity_status", continuity_status),
            ("continuity_key", continuity_key),
            ("target_group", target_group),
        ):
            if value is not None:
                proposal[field] = value
        result = await self.memory.remember(
            event,
            [proposal],
        )
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    async def read_source(self, event, message_id):
        """Read real same-window source evidence through the original native tool loop.

        Args:
            event: Actual original tool event.
            message_id: Actual original platform source identity.

        Returns:
            The complete sanitized projection and actual native source reference.
            Media remain references, without asserting that pixels were inspected.
        """
        result = await self.memory.source(event, message_id)
        refs = (
            (
                SourceReference(
                    namespace="platform",
                    source_id=str(message_id),
                    revision=result["revision"],
                    scope=self.context.sources._scope(event),
                    persona_id=event.get_extra("_trace_persona_id"),
                ),
            )
            if result.get("state") == "available"
            else ()
        )
        return HostToolResult(
            content=[
                mcp.types.TextContent(
                    type="text",
                    text=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                )
            ],
            content_sources={0: refs} if refs else {},
        )
