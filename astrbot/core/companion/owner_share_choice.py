"""Separate protocol outputs from spontaneous private message text."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .settings import capability_enabled

_CONTROL_KEYS = frozenset(
    {
        "action",
        "choice",
        "tool",
        "tool_name",
        "tools",
        "command",
        "decision",
        "stay_silent",
    }
)
_CONTROL_ACTION_VALUES = frozenset(
    {
        "stay_silent",
        "silent",
        "defer",
        "keep",
        "desk",
        "private",
        "send_private_msg",
        "send_group_msg",
        "choose_artwork_destination",
        "noop",
        "skip",
        "cancel",
        "daily_moment",
        "create_art",
        "speak",
    }
)
_TRUNCATED_CONTROL_RE = re.compile(
    r'\{\s*"(?:action|choice|tool|tool_name|command|decision|stay_silent)"\s*:'
)
_TOOL_PARAM_NAMES = frozenset(
    {"tools", "tool_choice", "functions", "function_call", "additionalProperties"}
)
_TOOL_ERROR_CODES = frozenset(
    {
        "tools_not_supported",
        "unsupported_tools",
        "invalid_tools",
        "function_calling_not_supported",
        "tool_use_not_supported",
    }
)
_TOOL_SCHEMA_HINT_RE = re.compile(
    r"\b(?:tools|tool_choice|function[_\s-]?call(?:ing)?|additionalproperties|tool\s+use)\b",
    re.I,
)


def _is_control_mapping(obj: object) -> bool:
    """Identify an internal routing/silence control payload, not ordinary JSON data."""
    if not isinstance(obj, Mapping) or not obj:
        return False
    keys = {str(k) for k in obj.keys()}
    if not (keys & _CONTROL_KEYS):
        return False
    for key in ("action", "choice", "decision", "tool", "tool_name", "command"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip().lower() in _CONTROL_ACTION_VALUES:
            return True
    if "stay_silent" in keys:
        return True
    if keys <= {"action", "choice", "text", "reason", "thought", "user_id", "target_id", "action_params"}:
        return True
    return False


def _is_control_value(value: object) -> bool:
    if isinstance(value, Mapping):
        return _is_control_mapping(value)
    if isinstance(value, list):
        return any(_is_control_mapping(row) for row in value)
    return False


def _scan_text_for_controls(raw_text: str) -> str:
    """Classify full raw text BEFORE display truncation.

    Returns:
        "none": Natural prose without internal protocol control payloads.
        "bare_json": Entire text is a non-prose JSON object or list of objects.
        "control": Text is or embeds an internal protocol control payload (start,
            middle, fenced, tail, or truncated control JSON).
    """
    stripped = raw_text.lstrip("\ufeff").strip()
    if not stripped:
        return "none"

    decoder = json.JSONDecoder()
    # 1. Check whole-body fenced or raw JSON first.
    unfenced = stripped
    if unfenced.startswith("```"):
        unfenced = re.sub(r"^```(?:json)?\s*", "", unfenced, flags=re.I)
        if unfenced.endswith("```"):
            unfenced = unfenced[:-3].strip()
    if unfenced.startswith(("{", "[")):
        try:
            value, end = decoder.raw_decode(unfenced)
        except (ValueError, RecursionError):
            if re.match(r'^\[?\s*\{\s*["\']', unfenced):
                return "control"
        else:
            if _is_control_value(value):
                return "control"
            if end == len(unfenced) and (
                isinstance(value, dict)
                or (isinstance(value, list) and any(isinstance(r, dict) for r in value))
            ):
                return "bare_json"

    # 2. Scan embedded top-level JSON objects/arrays and fenced blocks across the
    # full raw text (never truncated beforehand).
    pos = 0
    length = len(stripped)
    while pos < length:
        ch = stripped[pos]
        if ch in "{[":
            try:
                value, end = decoder.raw_decode(stripped, pos)
            except (ValueError, RecursionError):
                tail = stripped[pos:]
                if _TRUNCATED_CONTROL_RE.match(tail):
                    return "control"
                pos += 1
            else:
                if _is_control_value(value):
                    return "control"
                pos = max(pos + 1, end)
        else:
            pos += 1
    return "none"


def private_copy(response) -> str | None:
    """Preserve natural text. A structured control is never a chat message."""
    if getattr(response, "tools_call_name", None) or getattr(
        response, "tools_call_args", None
    ):
        return None
    body = (
        response
        if isinstance(response, str)
        else getattr(response, "completion_text", "")
    )
    if not isinstance(body, str):
        return None
    body = body.strip()
    if not body:
        return ""
    if _scan_text_for_controls(body) != "none":
        return None
    return body[:200]


def is_non_retryable_provider_error(exc: BaseException) -> bool:
    """Return True for timeouts, auth/permission denials, rate limits, and cancellation."""
    if isinstance(
        exc,
        (
            asyncio.CancelledError,
            TimeoutError,
            PermissionError,
            ConnectionError,
            OSError,
        ),
    ):
        return True
    name = type(exc).__name__.lower()
    if any(
        token in name
        for token in (
            "timeout",
            "permission",
            "authentication",
            "unauthorized",
            "forbidden",
            "ratelimit",
            "apiconnection",
            "internalserver",
        )
    ):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
    if isinstance(status, int) and status in {401, 403, 408, 429} or (
        isinstance(status, int) and status >= 500
    ):
        return True
    return False


def is_structured_tool_incompatibility(exc: BaseException) -> bool:
    """Return True ONLY on structured HTTP 400/422 proof of tool parameter incompatibility."""
    if is_non_retryable_provider_error(exc):
        return False
    status = getattr(exc, "status_code", None)
    resp = getattr(exc, "response", None)
    if status is None and resp is not None:
        status = getattr(resp, "status_code", None)
    if status not in {400, 422}:
        return False

    body = getattr(exc, "body", None)
    if body is None and resp is not None:
        json_fn = getattr(resp, "json", None)
        if callable(json_fn):
            try:
                body = json_fn()
            except Exception:
                body = None
    err_obj = (
        body.get("error")
        if isinstance(body, Mapping) and isinstance(body.get("error"), Mapping)
        else body
        if isinstance(body, Mapping)
        else {}
    )
    param = str(getattr(exc, "param", None) or err_obj.get("param") or "").strip()
    code = str(getattr(exc, "code", None) or err_obj.get("code") or "").strip().lower()
    err_type = str(err_obj.get("type") or "").strip().lower()
    err_msg = str(err_obj.get("message") or "").strip()

    if param in _TOOL_PARAM_NAMES:
        return True
    if code in _TOOL_ERROR_CODES:
        return True
    if (
        code in {"unsupported_parameter", "invalid_request_error", "bad_request"}
        or err_type == "invalid_request_error"
    ) and _TOOL_SCHEMA_HINT_RE.search(f"{param} {err_msg}"):
        return True
    return False


@dataclass(frozen=True)
class ArtworkChoice:
    """The model chooses the channel. The host owns the destination and bytes."""

    choice: str
    text: str = ""


@dataclass(frozen=True)
class Artwork:
    entry_id: str
    owner_domain_hash: str
    sha256: str
    desk_caption: str | None

    async def original(self, context) -> tuple[bytes, str] | None:
        """Reopen only an active, completed original inside the owned image store."""
        from .life import life_settings, read_shareable_life_artwork

        cfg = context.companion_configuration
        database = context.companion.database
        images = getattr(getattr(context, "companion_drawing", None), "images", None)
        if (
            images is None
            or getattr(images, "_closed", False)
            or not capability_enabled(cfg, "drawing")
            or not life_settings(cfg)["life_enabled"]
        ):
            return None
        pref = await database.get_preference(
            "global", "global", "inactivated_llm_tools"
        )
        disabled = (pref.value or {}).get("val", []) if pref else []
        if not isinstance(disabled, list) or "life_share_artwork" in disabled:
            return None
        current = await read_shareable_life_artwork(
            database, self.entry_id, owner_private=False,choice_sha=self.sha256
        )
        if not current or current.get("sha256") != self.sha256:
            return None

        def read():
            raw = Path(current["path"])
            if not raw.is_absolute() or ".." in raw.parts:
                return None
            owned = raw.resolve(strict=True)
            if not owned.is_relative_to(images.root.resolve()):
                return None
            return images._read(owned, self.sha256)[:2]

        try:
            return await images._disk(read)
        except (OSError, ValueError):
            return None

    async def factual_clue(self, context, *, fallback: str = "") -> str:
        """Resolve versioned, authorized artwork facts for the existing detail slot."""
        from .life import life_settings, read_shareable_life_artwork_facts

        cfg = context.companion_configuration
        database = context.companion.database
        if not capability_enabled(cfg, "drawing") or not life_settings(cfg)["life_enabled"]:
            return ""
        pref = await database.get_preference(
            "global", "global", "inactivated_llm_tools"
        )
        disabled = (pref.value or {}).get("val", []) if pref else []
        if not isinstance(disabled, list) or "life_share_artwork" in disabled:
            return ""
        facts = await read_shareable_life_artwork_facts(
            database,
            self.entry_id,
            expected_sha256=self.sha256,
            owner_private=False,choice_sha=self.sha256,
        )
        if not facts:
            return ""
        title = facts.get("title", "")
        theme_intent = facts.get("theme_intent", "")
        if title and _scan_text_for_controls(title) != "none":
            title = ""
        if theme_intent and _scan_text_for_controls(theme_intent) != "none":
            theme_intent = ""
        parts = []
        if title:
            parts.append(f"标题：{title}")
        if theme_intent:
            parts.append(f"主题意图：{theme_intent}")
        base = fallback or "完成了一幅画"
        if parts:
            return f"{base}（" + "；".join(parts) + "）"
        return base


def artwork_tools(*, local_only: bool = False):
    """This call-local schema has no registered execution handler or address fields."""
    from astrbot.core.agent.tool import FunctionTool, ToolSet

    choices = ["keep", "desk", "defer"] if local_only else ["keep", "desk", "private", "defer"]
    description = (
        "Destination of this finished drawing. keep: personal collection, desk: shared desk, defer: undecided."
        if local_only
        else "Destination of this finished drawing. keep: personal collection, desk: shared desk, private: owner's QQ, defer: undecided."
    )
    text_description = (
        "Optional caption for the shared desk."
        if local_only
        else "Optional caption for the shared desk or the private image."
    )
    return ToolSet(
        tools=[
            FunctionTool(
                name="choose_artwork_destination",
                description=description,
                parameters={
                    "type": "object",
                    "properties": {
                        "choice": {
                            "type": "string",
                            "enum": choices,
                        },
                        "text": {
                            "type": "string",
                            "description": text_description,
                        },
                    },
                    "additionalProperties": False,
                    "required": ["choice"],
                },
            )
        ]
    )


def _dedupe_tool_calls(response) -> tuple[list[str], list[object]] | None:
    """Deduplicate identical tool call IDs; conflicting same-ID payloads return None."""
    names = getattr(response, "tools_call_name", None)
    args = getattr(response, "tools_call_args", None)
    ids = getattr(response, "tools_call_ids", None)
    if not names and not args:
        return [], []
    if (
        not isinstance(names, list)
        or not isinstance(args, list)
        or len(names) != len(args)
    ):
        return None
    if not ids:
        return list(names), list(args)
    if not isinstance(ids, list) or len(ids) != len(names):
        return None
    seen_by_id: dict[str, tuple[str, object]] = {}
    out_names: list[str] = []
    out_args: list[object] = []
    for call_id, name, arg in zip(ids, names, args):
        cid = str(call_id or "")
        if cid:
            prev = seen_by_id.get(cid)
            if prev is not None:
                if prev != (name, arg):
                    return None
                continue
            seen_by_id[cid] = (name, arg)
        out_names.append(name)
        out_args.append(arg)
    return out_names, out_args


def artwork_choice(response) -> ArtworkChoice | None:
    """Accept exactly one known tool choice with no conflicting control in prose."""
    raw_text = getattr(response, "completion_text", "")
    if isinstance(raw_text, str) and raw_text.strip():
        if _scan_text_for_controls(raw_text) != "none":
            return None
    deduped = _dedupe_tool_calls(response)
    if deduped is None:
        return None
    names, args = deduped
    if names != ["choose_artwork_destination"] or len(args) != 1:
        return None
    raw = args[0]
    if not isinstance(raw, dict) or set(raw) - {"choice", "text"}:
        return None
    choice = raw.get("choice")
    caption = raw.get("text", "")
    if (
        not isinstance(choice, str)
        or choice not in {"keep", "desk", "defer", "private"}
        or not isinstance(caption, str)
    ):
        return None
    if choice in {"keep", "defer"}:
        if caption.strip() and _scan_text_for_controls(caption) != "none":
            return None
        return ArtworkChoice(choice)
    text = private_copy(caption)
    if text is None:
        return None
    return ArtworkChoice(choice, text)


def resolve_share_response(
    response, *, allow_artwork_tool: bool
) -> tuple[str, ArtworkChoice | str | None]:
    """Atomically classify one model response into a single host decision.

    Returns:
        Tuple of (outcome_kind, value) where outcome_kind is one of:
        - "artwork": valid single ArtworkChoice (keep|desk|private|defer)
        - "text": valid natural private message string
        - "empty": blank generation with no tools and no controls
        - "conflict": mutually exclusive controls/tools or malformed tool calls
        - "control": structured control in prose (e.g. stay_silent)
    """
    has_tools = bool(
        getattr(response, "tools_call_name", None)
        or getattr(response, "tools_call_args", None)
    )
    if has_tools:
        if not allow_artwork_tool:
            return "conflict", None
        choice = artwork_choice(response)
        if choice is None:
            return "conflict", None
        return "artwork", choice
    body = (
        response
        if isinstance(response, str)
        else getattr(response, "completion_text", "")
    )
    if not isinstance(body, str) or not body.strip():
        return "empty", None
    scan = _scan_text_for_controls(body)
    if scan != "none":
        return "control", None
    return "text", body.strip()[:200]


async def place_artwork(context, store, impulse, art, choice, preflight) -> bool:
    """Persist desk intent first. A retry can only finish this same local operation."""
    from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import (
        append_desk_artwork,
    )

    if not await asyncio.to_thread(
        store.choose_local_artwork, impulse, choice="desk", caption=choice.text
    ):
        return False
    original = await art.original(context)
    if not original:
        return False
    if not await append_desk_artwork(
        context,
        persona_id=impulse.persona_id,
        artwork=art,
        caption=choice.text,
        image=original,
        preflight=preflight,
    ):
        return False
    return await asyncio.to_thread(store.choose_local_artwork, impulse, choice="placed")
