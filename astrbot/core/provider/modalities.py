from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from astrbot import logger
from astrbot.core.agent.message import Message


@dataclass(slots=True)
class ContextSanitizeStats:
    fixed_image_blocks: int = 0
    fixed_audio_blocks: int = 0
    fixed_tool_messages: int = 0
    removed_tool_calls: int = 0

    @property
    def changed(self) -> bool:
        return bool(
            self.fixed_image_blocks
            or self.fixed_audio_blocks
            or self.fixed_tool_messages
            or self.removed_tool_calls
        )


_ZH_TIME = r"(?:上次|刚才|刚刚|刚|之前|先前|上面|前面)"
_ZH_MEDIA_NOUN = r"图(?:片)?|照片|截图|动图|视频|GIF|语音(?:消息)?|录音"
_ZH_OWN_ACTION = (
    rf"(?<!给)我(?:{_ZH_TIME}\s*)?(?:发|传|上传|分享|拍|截)(?:好|完|出来)?(?:给?你)?的"
)
_ZH_OWN_AUDIO = (
    r"(?<!给)我(?:的(?:上|前)一[条段]|(?:刚才|刚刚|之前|先前)(?:的|那?[条段]))"
    r"(?=\s*(?:语音(?:消息)?|录音))"
)
_ZH_GENERAL_ACTION = (
    rf"(?:你\s*(?:{_ZH_TIME})?|{_ZH_TIME}(?:\s*(?:刚才|刚刚|刚))?)\s*"
    r"(?:发|传|上传|分享|生成|画)(?:好|完|出来)?(?:给?我)?的"
)
_ZH_OWN_PREFIX = rf"(?:{_ZH_OWN_ACTION}(?:那[张段个条幅])?|{_ZH_OWN_AUDIO})"
_ZH_GENERAL_PREFIX = (
    rf"(?:(?:上|前)一[张段个条幅]"
    rf"|{_ZH_GENERAL_ACTION}(?:那[张段个条幅])?"
    rf"|{_ZH_TIME}(?:的?那[张段个条幅]|的)"
    rf"|那[张段个条幅])"
)
_ZH_BARE_IMAGE_GUARD = r"(?=$|[\s呢啊呀吧嘛吗里中是好真太很怎么啥什发看])"
_ZH_EXPLICIT_MEDIA_RE = re.compile(
    rf"(?:(?P<own>{_ZH_OWN_PREFIX})|{_ZH_GENERAL_PREFIX})\s*(?P<media>{_ZH_MEDIA_NOUN})",
    re.IGNORECASE,
)
_ZH_BARE_IMAGE_RE = re.compile(
    rf"(?:(?P<own>{_ZH_OWN_ACTION}那[张幅])"
    rf"|{_ZH_GENERAL_ACTION}那[张幅]|{_ZH_TIME}的?那[张幅]|(?:上|前)一[张幅])"
    rf"{_ZH_BARE_IMAGE_GUARD}",
)
_EN_PREVIOUS_MEDIA_RE = re.compile(
    r"\b(?P<own>my\s+)?(?:previous|last|earlier)\s+"
    r"(?P<media>image|photo|picture|screenshot|gif|video|voice (?:message|note)|(?:audio )?recording)\b",
    re.IGNORECASE,
)
_HISTORY_MEDIA_NEGATION_RE = re.compile(
    r"(?:不是|别|不要|不用|不必|无需|不想|停止)|\b(?:don't|do not|ignore|stop)\b",
    re.IGNORECASE,
)
_MEDIA_KIND_BY_TOKEN = {
    "视频": "video",
    "video": "video",
    "语音": "record",
    "语音消息": "record",
    "录音": "record",
    "voice message": "record",
    "voice note": "record",
    "recording": "record",
    "audio recording": "record",
    "动图": "animation",
    "gif": "animation",
}
_TEMPORAL_SOURCE = "[Temporal image source] "
_VIDEO_EVIDENCE = "[Video source evidence] "
_HISTORY_IMAGE = "[历史图片引用：媒体属于较早对话轮次]"
HISTORY_MEDIA_OWN_SELECTION = "[Earlier attachment from the current speaker]"
HISTORY_MEDIA_QUOTE_PRIORITY = "[Use the attachment in the explicit quoted target]"
HISTORY_MEDIA_QUOTE_UNAVAILABLE = (
    "[The media in the explicit quoted target is unavailable]"
)
HISTORY_MEDIA_OWN_UNAVAILABLE = (
    "[No matching earlier attachment from the current speaker is available]"
)
VISUAL_ABSENCE_INSTRUCTION = (
    "Current turn has no image or video evidence. "
    "Historical images may be recalled only when the user explicitly "
    "refers to them. Do not describe a historical image as something "
    "attached to the current turn, and do not infer current visual facts "
    "from it."
)


def remove_legacy_visual_reminders(rows: list[dict], current_start: int) -> list[dict]:
    """Remove former host instructions from historical user metadata only."""
    opening, closing = "<system_reminder>", "</system_reminder>"
    prefix = opening + VISUAL_ABSENCE_INSTRUCTION
    metadata_fields = ("User ID: ", "Group name: ", "Current datetime: ")
    projected = rows
    for index, row in enumerate(rows[:current_start]):
        parts = row.get("content")
        if row.get("role") != "user" or not isinstance(parts, list) or len(parts) < 2:
            continue
        replacement = [parts[0]]
        for part in parts[1:]:
            text = part.get("text") if isinstance(part, dict) else None
            if (
                isinstance(text, str)
                and part.get("type") == "text"
                and not part.get("_no_save")
                and text.startswith(prefix)
                and text.endswith(closing)
            ):
                metadata = text[len(prefix) : -len(closing)]
                if not metadata:
                    continue
                if metadata.startswith("\n") and metadata[1:].startswith(
                    metadata_fields
                ):
                    part = {**part, "text": opening + metadata[1:] + closing}
            replacement.append(part)
        if replacement != parts:
            if projected is rows:
                projected = list(rows)
            projected[index] = {**row, "content": replacement}
    return projected


def _match_history_media_clause(clause: str) -> tuple[re.Match[str], str, bool] | None:
    for pattern, default_kind in (
        (_ZH_EXPLICIT_MEDIA_RE, "image"),
        (_ZH_BARE_IMAGE_RE, "image"),
        (_EN_PREVIOUS_MEDIA_RE, "image"),
    ):
        match = pattern.search(clause)
        if match is None:
            continue
        token = (match.groupdict().get("media") or "").lower()
        return match, _MEDIA_KIND_BY_TOKEN.get(token, default_kind), bool(match["own"])
    return None


def requested_history_media(text: str | None) -> tuple[str | None, bool]:
    """Identify the previous attachment type and whether it must belong to the speaker."""
    if not isinstance(text, str) or not text:
        return None, False
    for clause in re.split(r"[。！？!?，,；;\n]", text):
        matched = _match_history_media_clause(clause)
        if matched is None:
            continue
        match, kind, own_only = matched
        if _HISTORY_MEDIA_NEGATION_RE.search(
            clause[: match.start()]
        ) or _HISTORY_MEDIA_NEGATION_RE.search(clause[match.end() :]):
            continue
        return kind, own_only
    return None, False


def temporal_frame_group(
    content: Sequence[dict[str, Any]], start: int, *, image_type: str = "image_url"
) -> tuple[int, str] | None:
    """Return the exclusive end and type of a complete numbered frame group."""
    header = content[start]
    if not isinstance(header, dict) or header.get("type") != "text":
        return None
    timeline = header.get("text")
    if not isinstance(timeline, str):
        return None
    if timeline.startswith(_TEMPORAL_SOURCE):
        raw = timeline[len(_TEMPORAL_SOURCE) :]
        is_video_evidence = False
    elif timeline.startswith(_VIDEO_EVIDENCE):
        raw = timeline[len(_VIDEO_EVIDENCE) :].split("\n", 1)[0]
        is_video_evidence = True
    else:
        return None
    try:
        metadata = json.loads(raw)
        frames = metadata["frames"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(frames, list) or not frames:
        return None
    kind = metadata.get("kind")
    if is_video_evidence and (
        kind != "video"
        or metadata.get("image_indexing") != "one_based_following_images"
    ):
        return None
    end = start + 1 + len(frames)
    if end > len(content) or not all(
        isinstance(part, dict) and part.get("type") == image_type
        for part in content[start + 1 : end]
    ):
        return None
    return end, "video" if kind == "video" else "animation"


def history_visual_attachments(
    content: Sequence[dict[str, Any]],
) -> list[tuple[int, int, str]]:
    """Locate still images and complete frame groups by their block positions."""
    attachments: list[tuple[int, int, str]] = []
    offset = 0
    while offset < len(content):
        part = content[offset]
        end = offset + 1
        kind = "image"
        if isinstance(part, dict):
            group = temporal_frame_group(content, offset)
            if group is not None:
                end, kind = group
            elif part.get("type") == "image_url":
                image = part.get("image_url")
                if isinstance(image, dict) and str(image.get("url", "")).startswith(
                    "data:image/gif;"
                ):
                    kind = "animation"
            if (part.get("type") == "image_url" or end > offset + 1) and not any(
                flag in block
                for block in content[offset:end]
                for flag in ("_no_save", "_cache_boundary", "cache_control")
            ):
                attachments.append((offset, end, kind))
        offset = end

    return attachments


def history_media_matches(requested: str | None, kind: str) -> bool:
    """Use the same attachment type rules before and after source restoration."""
    return requested == kind or (requested == "image" and kind == "animation")


def reference_repeated_history_images(
    rows: list[dict],
    *,
    current_text: str | None = None,
    current_start: int | None = None,
) -> list[dict]:
    """Project visual evidence into the current request.

    Args:
        rows: Ordered provider messages after source and modality checks.
        current_text: Authenticated current input when available.
        current_start: First live-turn message, if known to the runner.

    Returns:
        A provider-only view retaining current media and, when requested,
        the most recent historical attachment with all of its frames.
    """
    last_user = next(
        (
            index
            for index in range(len(rows) - 1, -1, -1)
            if rows[index].get("role") == "user" and not rows[index].get("_no_save")
        ),
        None,
    )
    if last_user is None:
        last_user = next(
            (
                index
                for index in range(len(rows) - 1, -1, -1)
                if rows[index].get("role") == "user"
            ),
            len(rows),
        )
    if current_text is None and last_user < len(rows):
        current = rows[last_user].get("content")
        if isinstance(current, str):
            current_text = current
        elif isinstance(current, list):
            current_text = " ".join(
                str(part.get("text") or "")
                for part in current
                if isinstance(part, dict)
                and part.get("type") == "text"
                and not part.get("_no_save")
            )
    requested, own = requested_history_media(current_text)
    projected = rows
    history_end = last_user if current_start is None else current_start
    current_media_labels = {
        part.get("text")
        for row in rows[history_end:]
        if isinstance(row.get("content"), list)
        for part in row["content"]
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    }
    quoted = bool(
        {HISTORY_MEDIA_QUOTE_PRIORITY, HISTORY_MEDIA_QUOTE_UNAVAILABLE}
        & current_media_labels
    )
    if quoted or own:
        requested = None
    for index in range(history_end - 1, -1, -1):
        row = rows[index]
        content = row.get("content")
        if (
            not isinstance(content, list)
            or row.get("_no_save")
            or row.get("_cache_boundary")
        ):
            continue

        attachments = history_visual_attachments(content)

        if attachments:
            replacement = list(content)
            for start, end, kind in reversed(attachments):
                if history_media_matches(requested, kind) and row.get("role") in (
                    "user",
                    "assistant",
                ):
                    requested = None
                    continue
                replacement[start:end] = [{"type": "text", "text": _HISTORY_IMAGE}]
            if len(attachments) == 1 and replacement == content:
                continue
            if projected is rows:
                projected = list(rows)
            projected[index] = {**row, "content": replacement}
    if (
        own
        and not quoted
        and HISTORY_MEDIA_OWN_SELECTION not in current_media_labels
        and HISTORY_MEDIA_OWN_UNAVAILABLE not in current_media_labels
        and last_user < len(rows)
    ):
        row = projected[last_user]
        content = row.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if isinstance(content, list):
            if projected is rows:
                projected = list(rows)
            projected[last_user] = {
                **row,
                "content": [
                    *content,
                    {"type": "text", "text": HISTORY_MEDIA_OWN_UNAVAILABLE},
                ],
            }
    return projected


def _message_to_dict(message: dict[str, Any] | Message) -> dict[str, Any] | None:
    if isinstance(message, Message):
        return dict(message.model_dump())
    if isinstance(message, dict):
        # Copy-on-Write: shallow-copy top-level message dict without deep-copying
        # nested multimodal payloads (images/audio); rewrite paths allocate fresh lists/parts.
        return dict(message)
    return None


def sanitize_contexts_by_modalities(
    contexts: Sequence[dict[str, Any] | Message],
    modalities: list[str] | None,
) -> tuple[list[dict[str, Any]], ContextSanitizeStats]:
    if not contexts:
        return [], ContextSanitizeStats()
    if not modalities or not isinstance(modalities, list):
        copied_contexts = []
        for msg in contexts:
            copied_msg = _message_to_dict(msg)
            if copied_msg:
                copied_contexts.append(copied_msg)
        return copied_contexts, ContextSanitizeStats()

    supports_image = "image" in modalities
    supports_audio = "audio" in modalities
    supports_tool_use = "tool_use" in modalities
    if supports_image and supports_audio and supports_tool_use:
        copied_contexts = []
        for msg in contexts:
            copied_msg = _message_to_dict(msg)
            if copied_msg:
                copied_contexts.append(copied_msg)
        return copied_contexts, ContextSanitizeStats()

    sanitized_contexts: list[dict[str, Any]] = []
    stats = ContextSanitizeStats()

    for raw_msg in contexts:
        msg = _message_to_dict(raw_msg)
        if not msg:
            continue
        role = msg.get("role")
        if not role:
            continue

        if not supports_tool_use:
            if role == "tool":
                stats.fixed_tool_messages += 1
                fixed_msg: dict[str, Any] = {
                    "role": "user",
                    "content": _tool_result_placeholder(msg.get("content")),
                }
                msg = fixed_msg
            if role == "assistant" and "tool_calls" in msg:
                stats.removed_tool_calls += 1
                msg.pop("tool_calls", None)
                msg.pop("tool_call_id", None)

        if not supports_image or not supports_audio:
            content = msg.get("content")
            if isinstance(content, list):
                filtered_parts: list[Any] = []
                removed_any_multimodal = False
                for part in content:
                    if isinstance(part, dict):
                        part_type = str(part.get("type", "")).lower()
                        if not supports_image and part_type in {"image_url", "image"}:
                            removed_any_multimodal = True
                            stats.fixed_image_blocks += 1
                            filtered_parts.append({"type": "text", "text": "[Image]"})
                            if part.get("_no_save"):
                                filtered_parts[-1]["_no_save"] = True
                            continue
                        if not supports_audio and part_type in {
                            "audio_url",
                            "input_audio",
                        }:
                            removed_any_multimodal = True
                            stats.fixed_audio_blocks += 1
                            filtered_parts.append({"type": "text", "text": "[Audio]"})
                            if part.get("_no_save"):
                                filtered_parts[-1]["_no_save"] = True
                            continue
                    filtered_parts.append(part)
                if removed_any_multimodal:
                    msg["content"] = filtered_parts

        if role == "assistant":
            content = msg.get("content")
            has_tool_calls = bool(msg.get("tool_calls"))
            if not has_tool_calls:
                if not content:
                    continue
                if isinstance(content, str) and not content.strip():
                    continue

        sanitized_contexts.append(msg)

    return sanitized_contexts, stats


def _tool_result_placeholder(content: Any) -> str:
    if isinstance(content, str):
        content_text = content.strip()
    elif isinstance(content, list):
        text_parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                part_type = str(part.get("type", "")).lower()
                if part_type == "text":
                    text_parts.append(str(part.get("text", "")))
                elif part_type in {"image_url", "image"}:
                    text_parts.append("[Image]")
                elif part_type in {"audio_url", "input_audio"}:
                    text_parts.append("[Audio]")
        content_text = "\n".join(part for part in text_parts if part).strip()
    else:
        content_text = ""
    if not content_text:
        return "[Tool result]"
    return f"[Tool result]\n{content_text}"


def log_context_sanitize_stats(stats: ContextSanitizeStats) -> None:
    if not stats.changed:
        return
    logger.debug(
        "context modality fix applied: "
        "fixed_image_blocks=%s, fixed_audio_blocks=%s, "
        "fixed_tool_messages=%s, removed_tool_calls=%s",
        stats.fixed_image_blocks,
        stats.fixed_audio_blocks,
        stats.fixed_tool_messages,
        stats.removed_tool_calls,
    )
