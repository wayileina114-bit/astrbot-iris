"""Expose existing rich message content before native history and model setup."""

from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter

from astrbot.api.message_components import Plain, Reply

from .rich_message import extract_rich_segments, format_reply_segment

VOICE_TRANSCRIPT_PREFIX = "[语音转写（已成功识别）]\n"
QUOTE_BODY_PREFIX = "[引用消息正文]\n"
REPLY_TARGET_PREFIX = "[引用目标]\n"
DIRECT_BLOCK_PREFIXES = (
    "[消息自带内容补充]\n", VOICE_TRANSCRIPT_PREFIX, QUOTE_BODY_PREFIX, REPLY_TARGET_PREFIX,
)
REPLY_RICH_PREFIX = "[引用消息自带内容补充]\n"


def component_segment(component, depth=0):
    """Read stored fields only; in particular, never access File.file."""
    if isinstance(component, dict):
        return component
    values = vars(component)
    kind = values.get("type", getattr(component, "type", ""))
    kind = str(getattr(kind, "value", kind)).lower()
    if kind == "plain":
        kind = "text"
    data = {k: v for k, v in values.items() if k not in ("type", "path", "file_")}
    if kind == "node" and depth < 3:
        data["content"] = [component_segment(item, depth + 1) for item in data.get("content", [])[:20]]
    return {"type": kind, "data": data}


def rich_summary(chain, existing_text=""):
    rich = []
    for segment in chain[:80] if isinstance(chain, list) else []:
        if not isinstance(segment, dict):
            continue
        kind = str(segment.get("type", "")).lower()
        if kind in ("plain", "text", "at", "reply", "face"):
            continue
        text = extract_rich_segments([segment])
        if text and text not in existing_text:
            rich.append(segment)
    return extract_rich_segments(rich)


def _plain_text(chain):
    return "\n".join(c.text for c in chain if isinstance(c, Plain))


def _without_append(text, span):
    """Remove only the unchanged range appended by this plugin.

    Args:
        text: Current visible text, possibly extended by another hook.
        span: Previous offset and appended text, or None.

    Returns:
        Text with the verified insertion removed.
    """
    if span is not None:
        start, suffix = span
        if text.startswith(suffix, start):
            return text[:start] + text[start + len(suffix) :]
    return text


def _adapter_segments(raw_chain):
    """Mirror only deterministic adapter transforms before comparing positions.

    OneBot's adapter joins adjacent text segments, strips the joined text and
    skips empty text and mface. Other transforms may depend on API results, so
    mismatches must reject positional inference rather than shift an audio slot.
    """
    result = []
    for index, segment in enumerate(raw_chain):
        if not isinstance(segment, dict):
            return None
        kind = str(segment.get("type", "")).lower()
        data = segment.get("data")
        data = data if isinstance(data, dict) else {}
        if kind in ("text", "plain"):
            value = data.get("text", "")
            if not isinstance(value, str):
                return None
            if result and result[-1]["kind"] == "text" and result[-1]["last"] == index - 1:
                result[-1]["text"] += value
                result[-1]["last"] = index
            else:
                result.append({"kind": "text", "text": value, "indices": [index], "last": index})
        elif kind != "mface":
            result.append({"kind": kind, "text": "", "indices": [index], "last": index})
    for item in result:
        if item["kind"] == "text":
            item["text"] = item["text"].strip()
    return [item for item in result if item["kind"] != "text" or item["text"]]


def _resolved_audio(raw_chain, chain):
    """Identify actual Record -> Plain replacements without raw-index guessing.

    Partial success needs a complete guarded alignment. If another adapter
    transform prevents alignment, only infer transcripts when *all* Records are
    gone and the original plain text is still represented verbatim.
    """
    raw_records = {
        index for index, segment in enumerate(raw_chain)
        if isinstance(segment, dict) and str(segment.get("type", "")).lower() == "record"
    }
    if not raw_records:
        return raw_chain, []
    normalized = chain
    adapted = _adapter_segments(raw_chain)
    resolved = set()
    transcripts = []
    aligned = adapted is not None and len(adapted) == len(normalized)
    if aligned:
        for raw_part, component in zip(adapted, normalized):
            kind = component_segment(component)["type"]
            if raw_part["kind"] == "text":
                if not isinstance(component, Plain) or component.text != raw_part["text"]:
                    aligned = False
                    break
            elif raw_part["kind"] == "record" and isinstance(component, Plain) and component.text.strip():
                resolved.update(raw_part["indices"])
                transcripts.append(component.text)
            elif kind != raw_part["kind"]:
                aligned = False
                break
    if not aligned:
        resolved, transcripts = set(), []
        if adapted is not None and not any(component_segment(c)["type"] == "record" for c in normalized):
            expected = Counter(item["text"] for item in adapted if item["kind"] == "text")
            actual = Counter(c.text for c in normalized if isinstance(c, Plain) and c.text.strip())
            # No original text may have disappeared or been rewritten. Remaining
            # Plain components must cover every removed audio slot; otherwise
            # an unconverted/dropped attachment cannot be distinguished safely.
            extra_count = sum((actual - expected).values())
            if not (expected - actual) and extra_count == len(raw_records):
                remaining = actual - expected
                for component in normalized:
                    if isinstance(component, Plain) and remaining[component.text]:
                        transcripts.append(component.text)
                        remaining[component.text] -= 1
                resolved = raw_records
    return [segment for index, segment in enumerate(raw_chain) if index not in resolved], transcripts


def _has_incomplete_remote_resolution(segments) -> bool:
    """Return True if any forward segment failed, timed out, or hit read budget."""
    if not isinstance(segments, list):
        return False
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        data = segment.get("data")
        if not isinstance(data, dict):
            continue
        if data.get("_content_status") in ("failed", "timeout", "budget"):
            return True
        nested = data.get("content")
        if isinstance(nested, list):
            for node in nested:
                if not isinstance(node, dict):
                    continue
                inner = node.get("message") if "message" in node else node.get("content")
                if _has_incomplete_remote_resolution(inner):
                    return True
    return False


def _component_fingerprint(component, depth: int = 0):
    if isinstance(component, Plain):
        return ("plain", id(component), component.text)
    if isinstance(component, Reply):
        reply_chain = component.chain or ()
        return (
            "reply",
            id(component),
            str(getattr(component, "id", "")),
            str(getattr(component, "sender_nickname", "")),
            str(getattr(component, "message_str", "")),
            str(getattr(component, "text", "")),
            tuple(_component_fingerprint(rc, depth + 1) for rc in reply_chain)
            if depth < 5
            else len(reply_chain),
        )
    seg = component_segment(component)
    try:
        digest = hashlib.blake2b(
            json.dumps(seg, sort_keys=True, default=str).encode("utf-8"),
            digest_size=16,
        ).hexdigest()
    except Exception:
        digest = repr(seg)
    return ("other", id(component), digest)


def _enrichment_fingerprint(event, original_chain, bot, resolver):
    raw = getattr(event.message_obj, "raw_message", None)
    raw_chain = raw.get("message") if hasattr(raw, "get") else None
    raw_group = raw.get("group_id") if hasattr(raw, "get") else None
    raw_digest = None
    if isinstance(raw_chain, list):
        try:
            raw_digest = hashlib.blake2b(
                json.dumps(raw_chain, sort_keys=True, default=str).encode("utf-8"),
                digest_size=16,
            ).hexdigest()
        except Exception:
            raw_digest = repr(raw_chain)
    return (
        id(event.message_obj),
        id(getattr(event.message_obj, "message", None)),
        id(raw),
        id(raw_chain),
        str(raw_group) if raw_group is not None else None,
        raw_digest,
        tuple(_component_fingerprint(c) for c in original_chain),
        event.message_str or "",
        getattr(event, "unified_msg_origin", "") or "",
        event.get_group_id() or "",
        id(bot),
        id(resolver),
    )


async def enrich_event(event, resolver, *, resolve_remote: bool = True):
    if event.get_platform_name() != "aiocqhttp":
        return []
    original_chain = list(event.get_messages())
    bot = getattr(event, "bot", None)
    fingerprint = _enrichment_fingerprint(event, original_chain, bot, resolver)
    get_extra = getattr(event, "get_extra", None)
    set_extra = getattr(event, "set_extra", None)
    if callable(get_extra):
        cached = get_extra("_angel_eye_enriched_state")
        if (
            isinstance(cached, tuple)
            and len(cached) == 3
            and cached[0] == fingerprint
            and (not resolve_remote or cached[1])
        ):
            return list(cached[2])
    # Track the actual generated Plain instances on this message copy. A user
    # can type the same headings, or even the entire visible block.
    previous = getattr(event.message_obj, "_angel_eye_blocks", ())
    owned = {id(part): span for part, text, span in previous if part.text == text}
    chain = [
        part
        for part in original_chain
        if id(part) not in owned
        or not part.text.startswith((DIRECT_BLOCK_PREFIXES[0], REPLY_TARGET_PREFIX))
    ]
    generated = [(part, part.text, None) for part in chain if id(part) in owned]
    raw = getattr(event.message_obj, "raw_message", None)
    raw_chain = raw.get("message") if hasattr(raw, "get") else None
    group_id = event.get_group_id()
    if group_id and hasattr(raw, "get") and raw.get("group_id") is not None:
        if str(raw.get("group_id")) != str(group_id):
            raw_chain = None
    if not isinstance(raw_chain, list):
        raw_chain = [
            component_segment(c) for c in original_chain if not isinstance(c, Reply)
        ]
    raw_chain, transcripts = _resolved_audio(
        raw_chain, [c for c in chain if id(c) not in owned]
    )
    scope = event.unified_msg_origin
    budget = [3]
    remote_incomplete = False
    if bot is not None and resolve_remote:
        raw_chain = await resolver.enrich_chain(
            bot, raw_chain, scope=scope, budget=budget
        )
        if _has_incomplete_remote_resolution(raw_chain):
            remote_incomplete = True
    summary = rich_summary(raw_chain, _plain_text(chain))
    supplements = []
    changed = len(chain) != len(original_chain)
    targets = list(
        dict.fromkeys(
            format_reply_segment(vars(component))
            for component in original_chain
            if isinstance(component, Reply)
        )
    )
    targets = [target for target in targets if target != "[回复]"]
    if targets:
        block = REPLY_TARGET_PREFIX + "\n".join(targets)
        if not any(isinstance(c, Plain) and c.text == block for c in chain):
            chain.append(Plain(text=block))
            generated.append((chain[-1], block, None))
            changed = True
    if transcripts:
        block = VOICE_TRANSCRIPT_PREFIX + "\n".join(transcripts)
        if not any(isinstance(c, Plain) and c.text == block for c in chain):
            chain.append(Plain(text=block))
            generated.append((chain[-1], block, None))
            changed = True
    if summary:
        block = DIRECT_BLOCK_PREFIXES[0] + summary
        chain.append(Plain(text=block))
        generated.append((chain[-1], block, None))
        changed = True
        supplements.append(block)
    for i, component in enumerate(list(chain)):
        if not isinstance(component, Reply) or not component.chain:
            continue
        reply_chain = [c for c in component.chain if id(c) not in owned]
        reply_text = component.message_str or ""
        compatibility_text = getattr(component, "text", "") or ""
        for part in component.chain:
            if spans := owned.get(id(part)):
                reply_text = _without_append(reply_text, spans[0])
                compatibility_text = _without_append(compatibility_text, spans[1])
        segments = [component_segment(c) for c in reply_chain]
        if bot is not None and resolve_remote:
            segments = await resolver.enrich_chain(
                bot, segments, scope=scope, budget=budget
            )
            if _has_incomplete_remote_resolution(segments):
                remote_incomplete = True
        reply_summary = rich_summary(segments, _plain_text(reply_chain))
        block = REPLY_RICH_PREFIX + reply_summary if reply_summary else ""
        body_parts = [
            c.text for c in reply_chain if isinstance(c, Plain) and c.text.strip()
        ]
        missing_body = [
            text
            for text in body_parts
            if text not in reply_text or text not in compatibility_text
        ]
        if missing_body:
            # A native quoted STT replaces Reply.chain without updating its text
            # fields. The generic label also fits other newly exposed plaintext;
            # the chain alone cannot prove that it originated from speech.
            quote_block = QUOTE_BODY_PREFIX + "\n".join(body_parts)
            if not any(isinstance(c, Plain) and c.text == quote_block for c in chain):
                chain.append(Plain(text=quote_block))
                generated.append((chain[-1], quote_block, None))
                changed = True
        if block or missing_body or len(reply_chain) != len(component.chain):
            # The compatibility field can contain its own authored text.
            # Preserve each original independently, even if their lengths differ.
            fields = [reply_text, compatibility_text or reply_text]
            spans = []
            for index, value in enumerate(fields):
                for text in body_parts:
                    if text not in value:
                        value += ("\n" if value else "") + text
                span = None
                if block and block not in value:
                    suffix = ("\n" if value else "") + block
                    span = (len(value), suffix)
                    value += suffix
                fields[index] = value
                spans.append(span)
            if block:
                reply_chain.append(Plain(text=block))
                generated.append((reply_chain[-1], block, tuple(spans)))
                if block not in supplements:
                    supplements.append(block)
            replacement = copy.deepcopy(component)
            replacement.chain = reply_chain
            replacement.message_str, replacement.text = fields
            chain[i] = replacement
            changed = True

    current = _without_append(
        event.message_str or "", getattr(event.message_obj, "_angel_eye_tail", None)
    )
    start = len(current)
    for part in chain:
        if not isinstance(part, Plain) or not part.text.startswith(
            DIRECT_BLOCK_PREFIXES
        ):
            continue
        block = part.text
        if block not in current:
            current += ("\n" if current else "") + block
        if block not in supplements:
            supplements.append(block)
    mutated = changed or current != event.message_str
    if mutated:
        message_obj = copy.copy(event.message_obj)
        message_obj._angel_eye_blocks = tuple(generated)
        message_obj._angel_eye_tail = (
            (start, current[start:]) if len(current) > start else None
        )
        message_obj.message = chain
        message_obj.message_str = current
        event.message_obj = message_obj
        event.message_str = current
    if callable(set_extra):
        if mutated:
            final_chain = list(event.get_messages())
            final_fingerprint = _enrichment_fingerprint(
                event, final_chain, bot, resolver
            )
        else:
            final_fingerprint = fingerprint
        remote_resolved = bool(
            resolve_remote and bot is not None and not remote_incomplete
        )
        set_extra(
            "_angel_eye_enriched_state",
            (final_fingerprint, remote_resolved, tuple(supplements)),
        )
    return supplements


async def enrich_request(event, request, resolver):
    if event.get_platform_name() != "aiocqhttp":
        return
    previous = event.message_str or ""
    prompt = _without_append(
        request.prompt or "", getattr(request, "_angel_eye_tail", None)
    )
    blocks = await enrich_event(event, resolver)
    # Both native runners can initialize prompt from the earlier event text.
    if (
        previous
        and prompt == previous
        and getattr(event.message_obj, "_angel_eye_blocks", ())
    ):
        prompt = event.message_str or ""
    existing = [prompt]
    for part in request.extra_user_content_parts or []:
        if isinstance(part, str):
            text = part
        elif isinstance(part, dict):
            text = part.get("text") if part.get("type") == "text" else None
        else:
            text = getattr(part, "text", None)
        if isinstance(text, str):
            existing.append(text)
    missing = [block for block in blocks if not any(block in text for text in existing)]
    if missing:
        suffix = ("\n\n" if prompt else "") + "\n\n".join(missing)
        request._angel_eye_tail = (len(prompt), suffix)
        prompt += suffix
    elif getattr(request, "_angel_eye_tail", None) is not None:
        request._angel_eye_tail = None
    if prompt != (request.prompt or ""):
        request.prompt = prompt
