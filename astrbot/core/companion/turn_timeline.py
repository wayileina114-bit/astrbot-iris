"""Turn-local QQ chronology. No global transcript, new grants or model calls."""

import re
from datetime import datetime

from astrbot.core.agent.message import Message, TextPart

from .reference_resolver import is_short_response

try:
    from ._iris_recall import matches as _native_matches
except (ImportError, OSError):
    _native_matches = None


def stamp(value):
    if type(value) not in (int, float) or not 0 < value < 253402214400:
        return None
    try:
        return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def capture(event, session, sources, scope, records):
    """Reuse decoded versions in the authorization transaction, including cache hits."""
    if not event.get_extra("_timeline_owner") or not callable(
        getattr(sources, "source_validation_rows", None)
    ):
        return
    snapshot = sources.source_validation_rows(session, "native_decoded") or {}
    data = {}
    for ref, row in records.items():
        if row.get("state") != "available":
            continue
        parsed = snapshot.get((scope, *ref))
        if not parsed:
            continue
        item = parsed[0]
        kind = item.get("source_kind")
        role = (
            "user"
            if kind == "platform_message"
            else "assistant"
            if kind == "protocol_accepted"
            else None
        )
        if not role or str(item.get("sender_id")) != str(
            event.get_sender_id() if role == "user" else event.get_self_id()
        ):
            continue
        if role == "assistant" and item.get("persona_id") != event.get_extra(
            "_trace_persona_id"
        ):
            continue
        body = item.get("text")
        ts = item.get("occurred_at")
        if (
            isinstance(body, str)
            and body
            and type(ts) in (float, int)
            and 0 < ts < 253402214400
        ):
            data[ref] = (
                role,
                body.strip(),
                ts,
                (item.get("origin_source") or {}).get("message_id"),
            )
    event.set_extra(
        "_timeline_verified", (scope, event.get_extra("_trace_persona_id"), data)
    )


def _align_wire_positions(originals, out, inserted_rows=()):
    """Align only rows actually inserted by this call to the runner.

    No model content or private flags are interpreted as structural markers.
    A changed role or unexplained row leaves the wire copy untouched.
    """
    if not originals or not all(isinstance(x, Message) for x in originals):
        return None
    if not all(isinstance(x, dict) for x in out):
        return None
    indices = [i for i, m in enumerate(originals) if m.role != "_checkpoint"]
    if len(indices) + len(inserted_rows) != len(out):
        return None
    leading = 0
    while leading < len(indices) and originals[indices[leading]].role == "system":
        leading += 1
    for offset, row in enumerate(inserted_rows, leading):
        if row is not out[offset]:
            return None
    mapping = [None] * len(originals)
    for pos, idx in enumerate(indices):
        target = pos if pos < leading else pos + len(inserted_rows)
        if originals[idx].role != out[target].get("role"):
            return None
        mapping[idx] = target
    return mapping


def project(event, contexts, originals=None, *, inserted_rows=()):
    """Annotate the wire copy only, after authorization and history compaction."""
    from astrbot.core.utils.turn_timing import get_turn_timing

    timing = get_turn_timing(event)
    record_cnt = (
        timing.record_counter if (timing is not None and timing.enabled) else None
    )

    event.set_extra("_timeline_context", None)
    captured = event.get_extra("_timeline_verified")
    event.set_extra("_timeline_verified", None)
    prepared = event.get_extra("_companion_prepared")
    if (
        not captured
        or not prepared
        or prepared.execution
        or not event.get_extra("_timeline_owner")
    ):
        if record_cnt is not None:
            record_cnt("timeline_early_abort_no_captured")
        return contexts
    scope, persona, data = captured
    if persona != event.get_extra(
        "_trace_persona_id"
    ) or prepared.domain != event.get_extra("_timeline_owner"):
        if record_cnt is not None:
            record_cnt("timeline_early_abort_owner_mismatch")
        return contexts
    source = next(
        (s for s in prepared.sources if s.message_id == prepared.current_id), None
    )
    if (
        not source
        or not stamp(source.occurred_at)
        or source.sender_id != str(event.get_sender_id())
    ):
        if record_cnt is not None:
            record_cnt("timeline_early_abort_no_current")
        return contexts
    out = list(contexts)
    # Anchored evidence may have converted the outgoing copy to dictionaries.
    wire_dicts = bool(out and isinstance(out[0], dict))
    wire_map = None
    if wire_dicts:
        wire_map = _align_wire_positions(originals, out, inserted_rows)
        if wire_map is None:
            if record_cnt is not None:
                record_cnt("timeline_early_abort_wire_dict_len_mismatch")
            return contexts
        contexts = originals
    history = []
    last = None
    current = None
    answered = set()
    for pos, m in enumerate(contexts):
        if (
            not isinstance(m, Message)
            or m.role not in ("user", "assistant")
            or m._no_save
            or m.tool_calls
        ):
            continue
        if wire_dicts and wire_map[pos] is None:
            continue
        if record_cnt is not None:
            record_cnt("timeline_visible_roles")
        if m._current_model_turn and m.role == "user":
            if current is None:
                current = pos
            continue
        if current is not None:
            continue
        binding = m._source_binding
        if (
            not binding
            or not binding.complete
            or binding.scope != scope
            or binding.persona_id != persona
        ):
            if record_cnt is not None:
                record_cnt("timeline_drop_binding")
            last = None
            continue
        content = m.content
        if isinstance(content, list):
            content = "".join(
                p.text for p in content if isinstance(p, TextPart) and not p._no_save
            )
        if not isinstance(content, str) or not content.strip():
            if record_cnt is not None:
                record_cnt("timeline_drop_text_mismatch")
            last = None
            continue
        refs_in_data = [r for r in binding._refs if r in data]
        if not refs_in_data:
            if record_cnt is not None:
                record_cnt("timeline_drop_ref_missing")
            last = None
            continue
        matches = [
            (r, data[r])
            for r in refs_in_data
            if data[r][:2] == (m.role, content.strip())
        ]
        if not matches:
            if record_cnt is not None:
                record_cnt("timeline_drop_text_mismatch")
            last = None
            continue
        if len(matches) != 1:
            if record_cnt is not None:
                record_cnt("timeline_drop_ambiguous")
            last = None
            continue
        ref, (_, body, when, origin) = matches[0]
        if ref[0] == prepared.current_id:
            current = pos
            continue
        if when > source.occurred_at:
            if record_cnt is not None:
                record_cnt("timeline_drop_late")
            last = None
            continue
        if m.role == "assistant":
            if origin:
                answered.add(origin)
            last = (origin, when)
        else:
            last = None
            history.append((pos, ref, body, when))
    if current is None:
        if record_cnt is not None:
            record_cnt("timeline_early_abort_no_current")
        return out if wire_dicts else contexts

    def add(pos, label):
        msg = contexts[pos]
        if wire_dicts:
            target_pos = wire_map[pos]
            old = out[target_pos].get("content")
            if isinstance(old, list):
                out[target_pos] = {
                    **out[target_pos],
                    "content": [*old, {"type": "text", "text": label}],
                }
            elif isinstance(old, str):
                out[target_pos] = {**out[target_pos], "content": old + "\n" + label}
            return
        old = msg.content
        if isinstance(old, list):
            value = [*old, TextPart(text=label).mark_as_temp()]
        elif isinstance(old, str):
            value = old + "\n" + label
        else:
            return
        out[pos] = msg.model_copy(update={"content": value})

    for pos, ref, _, when in history:
        status = "answered" if ref[0] in answered else "history"
        add(pos, f"[QQ {stamp(when)} {status}]")
    short = bool(
        not source.reply_to
        and not source.media_parts
        and not event.get_extra("_companion_batch_refs")
        and is_short_response(source.text.strip())
    )
    focus = bool(
        short
        and history
        and last
        and history[-1][3] <= last[1]
        and last[0] == history[-1][1][0]
        and last[1] <= source.occurred_at
    )
    extra = f" short_ack previous_reply={stamp(last[1])}" if focus else ""
    add(current, f"[QQ {stamp(source.occurred_at)} current{extra}]")
    if record_cnt is not None:
        record_cnt("timeline_timed_inputs", len(history))
        record_cnt("timeline_answered", len(answered))
    event.set_extra(
        "_timeline_context",
        (
            prepared.domain,
            prepared.current_id,
            tuple(history),
            short,
            focus,
            len(answered),
        ),
    )
    return out


def recalled(event, prepared, narration):
    """Find distinctive verbatim overlaps, not inferred facts or new triggers."""
    view = event.get_extra("_timeline_context")
    if (
        not prepared
        or not view
        or view[:2] != (prepared.domain, prepared.current_id)
        or not view[3]
    ):
        return []
    rows = view[2]
    if _native_matches is not None and rows:
        # Two copies of the same source are not ambiguous. Defer these rare
        # histories to the reference path, which compares source identities.
        if len({r[1] for r in rows}) == len(rows):
            positions = _native_matches(narration, tuple(r[2] for r in rows))
            if positions is not NotImplemented:
                return [(rows[i][1], rows[i][3]) for i in positions[-6:]]
    terms = set()
    for word in re.findall(r"[\w]{4,}", narration[:1200]):
        terms.update(word[i : i + 4] for i in range(len(word) - 3))
    if not terms:
        return []
    hits = {}
    for _, ref, body, when in view[2]:
        for word in re.findall(r"[\w]{4,}", body[:600]):
            for i in range(len(word) - 3):
                key = word[i : i + 4]
                if key in terms:
                    hits[key] = ref if hits.get(key, ref) == ref else None
    matched = set(hits.values())
    return [(ref, when) for _, ref, _, when in view[2] if ref in matched][-6:]


def times(refs):
    values = [
        stamp(r.get("occurred_at"))
        for r in refs
        if isinstance(r, dict) and r.get("relation") == "recalled"
    ]
    return (
        {"recalled_at": list(dict.fromkeys(v for v in values if v))}
        if any(values)
        else {}
    )


def trace_attempt(event, provider, payload, streaming, media_retry):
    """Content-free submission metadata. An attempt is not a delivery."""
    from hashlib import sha256

    from astrbot import logger

    try:
        view = event.get_extra("_timeline_context")
        attempts = 1 + (event.get_extra("_timeline_attempts") or 0)
        event.set_extra("_timeline_attempts", attempts)
        route = str(provider.provider_config.get("id") or type(provider).__name__)
        token = sha256(route.encode()).hexdigest()[:10]
        old = view[2] if view else ()
        metrics = {
            "reflections_collapsed": event.get_extra("_timeline_dedup") or 0,
            "route": token,
            "attempt": attempts,
            "stream": bool(streaming),
            "media_retry": bool(media_retry),
            "messages": len(payload.get("contexts") or ()),
            "timed_inputs": len(old),
            "answered": view[5] if view else 0,
            "short": bool(view and view[3]),
            "focus": bool(view and view[4]),
            "span_s": int(max(x[3] for x in old) - min(x[3] for x in old))
            if old
            else 0,
            **(event.get_extra("_timeline_counts") or {}),
        }
        event.set_extra("_timeline_last_attempt", metrics)
        logger.info(
            "QQ context attempt id=%s metrics=%s",
            getattr(event, "qq_timing_id", "") or "-",
            metrics,
        )
    except Exception as exc:
        logger.debug("QQ timing metadata unavailable (%s)", type(exc).__name__)


def compact_evidence(evidence):
    """Keep the original proof graph. Collapse only exact duplicates on the wire."""
    counts = {}
    removed = 0
    for key in (
        "memory",
        "memory_review",
        "conversation_resume",
        "recent_reflections",
        "recent_diaries",
    ):
        rows = evidence.get(key)
        if not isinstance(rows, list):
            continue
        projected = []
        for row in rows:
            if isinstance(row, dict) and row in projected[-32:]:
                removed += 1
                continue
            projected.append(row)
        counts[key] = len(projected)
        if len(projected) != len(rows):
            evidence[key] = projected
    counts["duplicates"] = removed
    return counts
