"""Scoped contact recall and destination-side continuity for OneBot chats."""

import json
import re
from collections.abc import Mapping
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, literal_column, or_, select, text, tuple_
from sqlalchemy.orm import aliased

from astrbot.core import logger
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    SourceHead,
    SourceRevision,
)

from .diary import _domain_scope, _sources_valid
from .evidence import FRIEND_NOTICE_TEXT, _visible_turn_text
from .memory import _extract_lexical_terms
from .settings import capability_enabled, configured_flag, memory_scope_enabled
from .soul.service import verified_owner_turn_domain

_NEW = re.compile(
    r"新(?:加|认识|来|的)?(?:了|的)?(?:好友|朋友|伙伴|小伙伴|谁|哪位|哪些人|人)"
    r"|加.{0,6}好友|好友申请|新加(?:了|过)?(?:谁|哪位)?"
    r"|谁.{0,5}(?:新)?加(?:了|过)?(?:你|猫猫)|(?:你|猫猫).{0,5}(?:新)?加(?:了|过)?谁"
    r"|谁.{0,5}新认识|(?:你|猫猫).{0,5}新认识(?:了|过)?谁"
)
_WHO = re.compile(
    r"(?:谁|哪位|哪些人).{0,16}(?:私聊|聊过|找你|找猫猫|找过你|找过猫猫|联系过你|联系你)"
    r"|(?:和|跟)(?:谁|哪位|哪些人).{0,6}聊"
    r"|(?:私聊|聊过|聊了|聊天|找你|联系过).{0,12}(?:谁|哪位|哪些人)"
)
_ID = re.compile(r"(?<!\d)[1-9][0-9]{4,11}(?!\d)")
_OUTREACH = re.compile(
    r"主动.{0,8}(?:找|联系|发|聊|搭话|招呼)|(?:给|找|联系).{0,8}主动"
)
_FOLLOWUP = re.compile(
    r"记忆互通|(?:找|给|跟|对|和|联系|转告|问问)[他她]|你们.{0,8}聊|[他她]呢|再看看|现在看看|想起来了?吗"
)
_UNCONFIRMED_DELIVERY_STATUSES = frozenset(
    {"planned", "draft", "pending", "failed", "unsent", "rejected"}
)


def _normalize_reply_ids(value) -> tuple[str, ...]:
    if isinstance(value, str) and value.strip():
        return (value.strip(),)
    if isinstance(value, (list, tuple)):
        return tuple(
            str(item).strip()
            for item in value
            if isinstance(item, (str, int)) and str(item).strip()
        )
    return ()


def _extract_turn_text_and_media(item) -> tuple[str, tuple[str, ...]]:
    """Extract visible dialogue text and media markers without stripping media turns."""
    content = (
        item.get("content")
        if isinstance(item, Mapping)
        else getattr(item, "content", None)
    )
    if content is None:
        content = (
            item.get("text")
            if isinstance(item, Mapping)
            else getattr(item, "text", None)
        )
    text_parts: list[str] = []
    media_markers: list[str] = []

    def _add_media_kind(raw_kind: str) -> None:
        kind = str(raw_kind or "").strip().casefold()
        if "image" in kind or kind in {"img", "photo", "picture"}:
            marker = "[image]"
        elif "audio" in kind or kind in {"voice", "music", "record"}:
            marker = "[audio]"
        elif "video" in kind:
            marker = "[video]"
        elif kind:
            marker = f"[{kind}]"
        else:
            marker = "[media]"
        media_markers.append(marker)

    if isinstance(content, str):
        if content.strip():
            text_parts.append(content.strip())
    elif isinstance(content, (list, tuple)):
        for part in content:
            if isinstance(part, Mapping):
                ptype = str(part.get("type") or "").strip().casefold()
                if ptype == "think":
                    continue
                if ptype == "text" and isinstance(part.get("text"), str):
                    if part["text"].strip():
                        text_parts.append(part["text"].strip())
                elif ptype in {
                    "image_url",
                    "image",
                    "input_audio",
                    "audio",
                    "video",
                    "video_url",
                    "file",
                }:
                    _add_media_kind(ptype)
            else:
                ptype = str(getattr(part, "type", "") or "").strip().casefold()
                if ptype == "think":
                    continue
                if ptype == "text" and isinstance(getattr(part, "text", None), str):
                    if part.text.strip():
                        text_parts.append(part.text.strip())
                elif ptype:
                    _add_media_kind(ptype)

    extra_media = (
        item.get("media") or item.get("assets")
        if isinstance(item, Mapping)
        else (getattr(item, "media", None) or getattr(item, "assets", None))
    )
    if isinstance(extra_media, (list, tuple)) and not media_markers:
        for asset in extra_media:
            if isinstance(asset, Mapping):
                _add_media_kind(str(asset.get("kind") or asset.get("type") or "media"))
            elif isinstance(asset, str):
                _add_media_kind(asset)

    return " ".join(text_parts).strip(), tuple(media_markers)


def _is_confirmed_assistant_turn(item) -> bool:
    if isinstance(item, Mapping):
        if item.get("confirmed") is False:
            return False
        status = str(item.get("delivery_status") or "").strip().casefold()
        source_kind = str(item.get("source_kind") or "").strip().casefold()
    else:
        if getattr(item, "confirmed", True) is False:
            return False
        status = str(getattr(item, "delivery_status", "") or "").strip().casefold()
        source_kind = str(getattr(item, "source_kind", "") or "").strip().casefold()
    if status in _UNCONFIRMED_DELIVERY_STATUSES:
        return False
    if source_kind in {"planned", "draft", "configured_intention"}:
        return False
    return True


def extract_adjacent_context(contexts, *, reply_to_id=None, max_turns=6) -> list[dict]:
    """Retrieve adjacent multi-turn context preserving reply_to links, order, and media.

    Keeps chronological ``user`` + confirmed ``assistant`` + media-marker turns,
    excludes ``tool`` / tool-call / unconfirmed draft turns, and follows explicit
    ``reply_to`` links across interruptions without silently stripping bot replies
    or media-bearing turns.
    """
    if not isinstance(contexts, (list, tuple)) or not contexts:
        return []
    eligible: list[dict] = []
    by_message_id: dict[str, int] = {}
    for raw_idx, item in enumerate(contexts):
        if isinstance(item, Mapping):
            role = str(item.get("role") or "").strip().lower()
            has_tool_calls = bool(item.get("tool_calls"))
            msg_id = str(
                item.get("message_id")
                or item.get("source_id")
                or item.get("id")
                or ""
            ).strip()
            sender_id = str(item.get("sender_id") or "").strip()
            sender_name = str(
                item.get("sender_name") or item.get("name") or ""
            ).strip()
            reply_links = _normalize_reply_ids(
                item.get("reply_to") or item.get("reply_to_id")
            )
        else:
            role = str(getattr(item, "role", "") or "").strip().lower()
            has_tool_calls = bool(getattr(item, "tool_calls", None))
            msg_id = str(
                getattr(item, "message_id", "")
                or getattr(item, "source_id", "")
                or getattr(item, "id", "")
                or ""
            ).strip()
            sender_id = str(getattr(item, "sender_id", "") or "").strip()
            sender_name = str(
                getattr(item, "sender_name", "") or getattr(item, "name", "") or ""
            ).strip()
            reply_links = _normalize_reply_ids(
                getattr(item, "reply_to", None) or getattr(item, "reply_to_id", None)
            )
        if role not in {"user", "assistant"} or has_tool_calls:
            continue
        if role == "assistant" and not _is_confirmed_assistant_turn(item):
            continue
        text, media_markers = _extract_turn_text_and_media(item)
        if not text and not media_markers:
            # Fallback to _visible_turn_text for plain dict payloads if needed.
            plain = _visible_turn_text(item, role) if isinstance(item, Mapping) else ""
            if not plain:
                continue
            text = plain
        entry = {
            "index": raw_idx,
            "role": role,
            "message_id": msg_id,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "text": text,
            "media_markers": list(media_markers),
            "reply_to": list(reply_links),
            "confirmed": True,
        }
        pos = len(eligible)
        eligible.append(entry)
        if msg_id:
            by_message_id[msg_id] = pos

    if not eligible:
        return []

    cap = max(1, int(max_turns))
    selected_positions: set[int] = set(range(max(0, len(eligible) - cap), len(eligible)))

    queue: list[str] = list(_normalize_reply_ids(reply_to_id))
    for pos in list(selected_positions):
        queue.extend(eligible[pos]["reply_to"])

    visited_ids: set[str] = set()
    hops = 0
    while queue and hops < 16:
        target_id = queue.pop(0)
        if not target_id or target_id in visited_ids:
            continue
        visited_ids.add(target_id)
        hops += 1
        target_pos = by_message_id.get(target_id)
        if target_pos is None:
            continue
        selected_positions.add(target_pos)
        # Walk upward along explicit reply_to links.
        for parent_id in eligible[target_pos]["reply_to"]:
            if parent_id not in visited_ids:
                queue.append(parent_id)
        # Also include direct confirmed replies referencing this anchor so
        # multi-turn exchanges (e.g. user media -> assistant remark -> user callback)
        # stay intact across interruptions.
        for child_pos, candidate in enumerate(eligible):
            if target_id in candidate["reply_to"] and child_pos not in selected_positions:
                selected_positions.add(child_pos)

    return [eligible[pos] for pos in sorted(selected_positions)]


def _current_sources(scope, *columns):
    return (
        select(*columns)
        .select_from(SourceHead)
        .join(
            SourceRevision,
            and_(
                SourceRevision.scope == SourceHead.scope,
                SourceRevision.source_id == SourceHead.source_id,
                SourceRevision.revision == SourceHead.revision,
            ),
        )
        .where(SourceHead.scope == scope, SourceHead.allowed, ~SourceHead.conflicted)
    )


def _field(key):
    return func.json_extract(SourceRevision.content, "$." + key)


def _origin(key):
    # OneBot direct replies have a primary input. Scheduled wakes and
    # replayed single-input turns can instead cite one item in origin_sources.
    return case(
        (_field("origin_source").is_not(None), _field("origin_source." + key)),
        (
            func.json_array_length(SourceRevision.content, "$.origin_sources") == 1,
            _field("origin_sources[0]." + key),
        ),
    )


def _outreach(domain):
    """Identify a submitted cross-chat message or a source-bound autonomous wake."""
    _, _, bot, persona, _, peer = json.loads(domain)
    refs = CompanionRevision.source_refs
    triggers = (
        _current_sources(
            _domain_scope(domain), SourceHead.source_id, SourceHead.revision
        )
        .join(
            CompanionRevision,
            and_(
                CompanionRevision.domain == domain,
                CompanionRevision.kind == "intention",
                func.json_array_length(refs) == 1,
                func.json_extract(refs, "$[0].message_id") == SourceHead.source_id,
                func.json_extract(refs, "$[0].revision") == SourceHead.revision,
            ),
        )
        .join(
            CompanionHead,
            and_(
                CompanionHead.domain == CompanionRevision.domain,
                CompanionHead.kind == CompanionRevision.kind,
                CompanionHead.entry_id == CompanionRevision.entry_id,
                CompanionHead.revision == CompanionRevision.revision,
            ),
        )
        .where(
            CompanionHead.allowed,
            _field("source_kind") == "configured_intention",
            _field("configuration.namespace") == "proactive.thinking",
            _field("sender_id") == bot,
            _field("planned_target_id") == peer,
        )
        .correlate(None)
    )
    # Both callers check the sender and protocol receipt separately. A plan,
    # pending wake or failed send cannot by itself establish contact.
    stamp = _field("persona_id")
    return or_(
        and_(_field("delivery_kind") == "cross_session", stamp == persona),
        and_(
            or_(stamp.is_(None), stamp == persona),
            tuple_(_origin("message_id"), _origin("revision")).in_(triggers),
        ),
    )


def _direct_reply(domain):
    """Require a live input and a matching persona on the receipt or its legacy turn."""
    _, _, bot, persona, kind, peer = json.loads(domain)
    refs = CompanionRevision.source_refs
    legacy = (
        select(
            func.json_extract(refs, "$[0].message_id"),
            func.json_extract(refs, "$[0].revision"),
        )
        .join(
            CompanionHead,
            and_(
                CompanionHead.domain == CompanionRevision.domain,
                CompanionHead.kind == CompanionRevision.kind,
                CompanionHead.entry_id == CompanionRevision.entry_id,
                CompanionHead.revision == CompanionRevision.revision,
            ),
        )
        .where(
            CompanionHead.allowed,
            CompanionHead.domain == domain,
            CompanionHead.kind.in_(("reflection", "consolidation_turn")),
            func.json_array_length(refs) == 1,
        )
    )
    head, source = aliased(SourceHead), aliased(SourceRevision)
    sender = func.json_extract(source.content, "$.sender_id")
    origin = (
        select(head.source_id)
        .join(
            source,
            and_(
                source.scope == head.scope,
                source.source_id == head.source_id,
                source.revision == head.revision,
            ),
        )
        .where(
            head.scope == _domain_scope(domain),
            head.allowed,
            ~head.conflicted,
            head.source_id == _origin("message_id"),
            head.revision == _origin("revision"),
            func.json_extract(source.content, "$.source_kind") == "platform_message",
            sender == peer if kind == "FriendMessage" else sender != bot,
            func.json_extract(source.content, "$.occurred_at") <= _field("occurred_at"),
            or_(
                _field("persona_id") == persona,
                and_(
                    _field("persona_id").is_(None),
                    tuple_(head.source_id, head.revision).in_(legacy),
                ),
            ),
        )
        .correlate(SourceRevision)
    )
    return and_(
        func.coalesce(_field("delivery_kind"), "").in_(("", "text", "voice", "image")),
        origin.exists(),
    )


async def private_outbox(session, domain, start, stop):
    """Project counts and clocks for change detection without reading chat bodies."""
    scope = _domain_scope(domain)
    clock = _field("occurred_at")
    initiated = func.coalesce(_outreach(domain), False)
    rows = await session.execute(
        _current_sources(
            scope,
            initiated,
            func.max(clock),
            func.count(),
            func.max(literal_column("source_revisions.rowid")),
        )
        .where(
            _field("sender_id") == json.loads(domain)[2],
            _field("source_kind") == "protocol_accepted",
            func.json_type(SourceRevision.content, "$.occurred_at").in_(
                ("integer", "real")
            ),
            clock.between(start, stop),
            or_(initiated, _direct_reply(domain)),
        )
        .group_by(initiated)
    )
    return {
        ("last_initiated_at" if kind else "last_reply_at"): (at, count, newest)
        for kind, at, count, newest in rows
    }


def _matches_name(name, query):
    if not isinstance(name, str):
        return False
    name = name.strip().casefold()
    if not name:
        return False
    return (
        name == query.strip()
        or len(name) >= 2
        and (
            name in query
            or any(
                part in query
                for part in re.findall(r"[\u4e00-\u9fff]{2,}|[a-z]{3,}", name)
            )
        )
    )


def _recent_ids(scope):
    return (
        select(SourceHead.source_id)
        .where(
            SourceHead.scope == scope,
            SourceHead.allowed,
            ~SourceHead.conflicted,
            ~SourceHead.source_id.startswith("configured:"),
        )
        .order_by(literal_column("source_heads.rowid").desc())
        .limit(24)
    )


def _approved_group_ids(memory):
    groups = memory.get("visibility", {}).get("owner_continuity_groups", [])
    return (
        {
            str(g).strip()
            for g in groups
            if type(g) in (int, str)
            and str(g).strip().isascii()
            and str(g).strip().isdigit()
        }
        if isinstance(groups, list)
        else set()
    )


async def own_group_words(
    context,
    event,
    domain,
    query,
    *,
    for_tool=False,
    start=None,
    stop=None,
    group_id=None,
    keyword="",
    limit=8,
    offset=0,
    latest=True,
):
    """Project only this persona's accepted text from approved, still readable groups."""
    if not domain or not isinstance(query, str):
        return []
    parts = json.loads(domain)
    config = context.companion_configuration
    memory = config.get("memory", {})
    if (
        len(parts) != 6
        or parts[0] != "aiocqhttp"
        or parts[4] != "FriendMessage"
        or verified_owner_turn_domain(context, persona_id=parts[3], event=event)
        != domain
        or not capability_enabled(config, "memory")
        or not configured_flag(memory, "core_memory", "enabled")
        or not configured_flag(
            memory, "visibility", "allow_self_timeline_everywhere", False
        )
        or not configured_flag(
            memory,
            "memory_tools" if for_tool else "memory_injection",
            "enable_recall_tool" if for_tool else "enabled",
        )
    ):
        return []
    approved = _approved_group_ids(memory)
    ids = {str(group_id)} if group_id is not None else set(_ID.findall(query))
    if not ids and not re.search(
        "群里|群聊|群中|群内|哪个群|那些群|在群|那个群|这个群|群发言", query
    ):
        return []
    if ids and not (for_tool or "群" in query):
        return []
    targets = approved.intersection(ids) if ids else approved
    sources = getattr(context, "sources", None)
    if not targets or not sources:
        return []
    now = datetime.now().astimezone().timestamp()
    stop = min(now, stop) if stop is not None else now
    if start is None:
        start = stop - 86400
    if start > stop:
        return []
    hits = []
    async with context.companion.database.get_db() as session:
        await session.execute(text("BEGIN"))
        session.info.setdefault("external_source_read_snapshot", {})
        if not await memory_scope_enabled(session, event, memory, "recall"):
            return []
        sources.share_source_validation_rows(session)
        from contextlib import nullcontext

        bind_call_memo = getattr(sources, "_bind_call_memo", None)
        record_timing = getattr(sources, "_record_source_graph_timing", None)
        memo_cm = (
            bind_call_memo(session, None)
            if callable(bind_call_memo)
            else nullcontext((None, False))
        )
        with memo_cm as (call_memo, own_memo):
            try:
                for group in sorted(targets):
                    if not await memory_scope_enabled(
                        session, None, memory, "recall", origin=("group", group)
                    ):
                        continue
                    target = json.dumps(
                        [*parts[:4], "GroupMessage", group],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    scope = _domain_scope(target)
                    clock = _field("occurred_at")
                    body = _field("text")
                    order = literal_column("source_heads.rowid")
                    stmt = _current_sources(
                        scope,
                        SourceHead.source_id,
                        SourceHead.revision,
                        clock,
                        body,
                        order,
                    ).where(
                        _field("source_kind") == "protocol_accepted",
                        _field("sender_id") == parts[2],
                        _field("persona_id") == parts[3],
                        func.coalesce(_field("delivery_kind"), "").in_(
                            ("", "text", "voice", "cross_session")
                        ),
                        func.length(func.trim(body)) > 0,
                        clock.between(start, stop),
                        or_(_direct_reply(target), _outreach(target)),
                    )
                    if keyword:
                        stmt = stmt.where(
                            func.instr(func.lower(body), keyword.lower()) > 0
                        )
                    stmt = (
                        stmt.order_by(clock.desc(), order.desc())
                        if latest
                        else stmt.order_by(clock, order)
                    )
                    cursor = 0
                    remaining = offset + limit
                    while remaining > 0:
                        width = max(8, min(64, remaining))
                        rows = (
                            await session.execute(stmt.limit(width).offset(cursor))
                        ).all()
                        if not rows:
                            break
                        refs = [(mid, rev) for mid, rev, *_ in rows]
                        states = await sources.retained_source_states_in_session(
                            session, event, scope, refs
                        )
                        for mid, rev, at, words, pos in rows:
                            if states.get((mid, rev), {}).get(
                                "state"
                            ) == "available" and isinstance(words, str):
                                hits.append((at, pos, group, words, mid, rev))
                                remaining -= 1
                        if len(rows) < width:
                            break
                        cursor += len(rows)
            finally:
                if own_memo and call_memo is not None and callable(record_timing):
                    cstats = call_memo["stats"]
                    if (
                        cstats["nodes"]
                        or cstats["ref_occurrences"]
                        or cstats["raw_rows_read"]
                        or cstats["cache_hits"]
                        or cstats["policy_calls"]
                    ):
                        record_timing(event, cstats)
    if verified_owner_turn_domain(
        context, persona_id=parts[3], event=event
    ) != domain or not targets.issubset(_approved_group_ids(memory)):
        return []
    hits.sort(reverse=latest)
    zone = context.get_config(event.unified_msg_origin).get("timezone")
    tz = ZoneInfo(zone) if zone else datetime.now().astimezone().tzinfo
    result = []
    stored = event.get_extra("_companion_group_word_refs")
    if not isinstance(stored, dict):
        stored = {}
        event.set_extra("_companion_group_word_refs", stored)
    for at, _, group, words, mid, rev in sorted(hits[offset : offset + limit]):
        item = {
            "group_id": group,
            "sent_at": datetime.fromtimestamp(at, tz).isoformat(timespec="seconds"),
            "own_words": words,
        }
        result.append(item)
        stored[domain, group, mid, rev, for_tool] = item
    return result


async def invalid_group_words(context, session, event, prepared):
    """Revalidate the private projection in the same snapshot as native history."""
    refs = event.get_extra("_companion_group_word_refs")
    if not isinstance(refs, dict) or not refs:
        return []
    config = context.companion_configuration
    memory = config.get("memory", {})
    prepared_domain = getattr(prepared, "domain", None) if prepared else None
    global_ok = (
        bool(prepared)
        and capability_enabled(config, "memory")
        and configured_flag(memory, "core_memory", "enabled")
        and configured_flag(
            memory, "visibility", "allow_self_timeline_everywhere", False
        )
    )
    if not global_ok:
        return list(refs.values())
    approved = _approved_group_ids(memory)
    tool_ok_cache = {}
    domain_cache = {}
    scope_cache = {}
    pending = {}
    pending_personas = set()
    invalid = []
    for (domain, group, mid, rev, tool), word in tuple(refs.items()):
        cached_domain = domain_cache.get(domain)
        if cached_domain is None:
            parts = json.loads(domain)
            persona_id = (
                parts[3] if isinstance(parts, list) and len(parts) > 3 else None
            )
            domain_ok = (
                prepared_domain == domain
                and persona_id is not None
                and verified_owner_turn_domain(
                    context, persona_id=persona_id, event=event
                )
                == domain
            )
            cached_domain = (parts, domain_ok, persona_id)
            domain_cache[domain] = cached_domain
        parts, domain_ok, persona_id = cached_domain
        tool_flag = bool(tool)
        if tool_flag not in tool_ok_cache:
            tool_ok_cache[tool_flag] = configured_flag(
                memory,
                "memory_tools" if tool_flag else "memory_injection",
                "enable_recall_tool" if tool_flag else "enabled",
            )
        if not domain_ok or group not in approved or not tool_ok_cache[tool_flag]:
            invalid.append(word)
            continue
        scope_key = (domain, group)
        scope = scope_cache.get(scope_key)
        if scope is None:
            scope = json.dumps(
                [*parts[:3], "GroupMessage", group],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            scope_cache[scope_key] = scope
        pending.setdefault((scope, group), {}).setdefault((mid, rev), []).append(word)
        pending_personas.add(persona_id)
    if pending and not await memory_scope_enabled(session, event, memory, "recall"):
        return list(refs.values())
    for (scope, group), rows in pending.items():
        if not await memory_scope_enabled(
            session, None, memory, "recall", origin=("group", group)
        ):
            for items in rows.values():
                invalid.extend(items)
            continue
        states = await context.sources.retained_source_states_in_session(
            session, event, scope, list(rows)
        )
        for key, items in rows.items():
            if states.get(key, {}).get("state") != "available":
                invalid.extend(items)
    if pending and any(
        verified_owner_turn_domain(context, persona_id=persona_id, event=event)
        != prepared_domain
        for persona_id in pending_personas
    ):
        return list(refs.values())
    return invalid


async def contact_history(
    context, event, domain, query, *, now=None, for_tool=False, contexts=()
):
    """Look up the companion's own exchanges, never the other party's DM text."""
    if not isinstance(query, str) or not query.strip():
        return []
    ids = set(_ID.findall(query))
    new, who = bool(_NEW.search(query)), bool(_WHO.search(query))
    outreach = bool(
        _OUTREACH.search(query)
        and re.search("谁|哪位|哪些|找过?我|联系过?我|给我|跟我", query)
    )
    followup = not (ids or new or who or outreach) and _FOLLOWUP.search(query)
    if not re.search(r"\w", query):
        return []
    try:
        parts = json.loads(domain)
        if (
            len(parts) != 6
            or parts[0] != "aiocqhttp"
            or parts[4] != "FriendMessage"
            or verified_owner_turn_domain(context, persona_id=parts[3], event=event)
            != domain
        ):
            return []
        if followup and isinstance(contexts, (tuple, list)):
            # Resolve ellipsis against adjacent visible turns (preserving explicit
            # reply_to links, chronological user/assistant order, and media turns).
            # An assistant guess or tool output cannot supply a routing number.
            reply_to_id = None
            prepared = event.get_extra("_companion_prepared")
            if prepared is not None and hasattr(prepared, "sources"):
                current_src = next(
                    (
                        s
                        for s in prepared.sources
                        if getattr(s, "message_id", None)
                        == getattr(prepared, "current_id", None)
                    ),
                    None,
                )
                if current_src is not None and getattr(current_src, "reply_to", ()):
                    reply_to_id = current_src.reply_to
            adjacent = extract_adjacent_context(
                contexts, reply_to_id=reply_to_id, max_turns=6
            )
            explicit_ids = set(_normalize_reply_ids(reply_to_id))
            last_user_pos = max(
                (i for i, turn in enumerate(adjacent) if turn["role"] == "user"),
                default=0,
            )
            previous = []
            for pos, turn in enumerate(adjacent):
                is_explicit = bool(turn["message_id"] and turn["message_id"] in explicit_ids)
                if not is_explicit and pos < last_user_pos:
                    continue
                rendered = " ".join(
                    part
                    for part in (turn["text"], " ".join(turn["media_markers"]))
                    if part
                )[:256]
                if not rendered:
                    continue
                if turn["role"] == "user":
                    previous.append(rendered)
                else:
                    previous.append(_ID.sub("", rendered))
            query = "\n".join([query, *previous])
            ids = set(_ID.findall(query))
            new = bool(_NEW.search(query))
        config = context.companion_configuration
        memory = config.get("memory", {})
        if (
            not capability_enabled(config, "memory")
            or not configured_flag(
                memory, "visibility", "allow_self_timeline_everywhere", False
            )
            or not configured_flag(
                memory,
                "memory_tools" if for_tool else "memory_injection",
                "enable_recall_tool" if for_tool else "enabled",
            )
        ):
            return []
        if now is None:
            zone = context.get_config(event.unified_msg_origin).get("timezone")
            now = datetime.now(ZoneInfo(zone)) if zone else datetime.now().astimezone()
        day = now.date()
        if match := re.search(r"\d{4}-\d\d-\d\d", query):
            day = datetime.strptime(match.group(), "%Y-%m-%d").date()
        elif "前天" in query:
            day -= timedelta(days=2)
        elif "昨天" in query or "昨日" in query:
            day -= timedelta(days=1)
        start = datetime.combine(day, time.min, now.tzinfo)
        stop = min(now.timestamp(), (start + timedelta(days=1)).timestamp() - 0.000001)
        if not match and not re.search("今天|今日|昨天|昨日|前天", query):
            start -= timedelta(days=6 if new or who else 29)
        async with context.companion.database.get_db() as session:
            await session.execute(text("BEGIN"))
            session.info.setdefault("external_source_read_snapshot", {})
            if not await memory_scope_enabled(session, event, memory, "recall"):
                return []
            result = await _read_contacts(
                session,
                parts,
                memory,
                start,
                stop,
                query,
                ids,
                new,
                who,
                outreach=outreach,
                for_tool=for_tool,
            )
        if "群" in query or (ids and for_tool):
            words = await own_group_words(
                context,
                event,
                domain,
                query,
                for_tool=for_tool,
                start=start.timestamp()
                if ids or match or re.search("今天|今日|昨天|昨日|前天", query)
                else stop - 86400,
                stop=stop,
            )
            for word in words:
                target = f"{parts[1]}:GroupMessage:{word['group_id']}"
                row = next(
                    (item for item in result if item.get("target_session") == target),
                    None,
                )
                if row is None:
                    row = {"target_session": target}
                    result.append(row)
                row.setdefault("own_group_replies", []).append(word)
        if (
            verified_owner_turn_domain(context, persona_id=parts[3], event=event)
            == domain
        ):
            return result
    except Exception as exc:
        logger.warning("Contact history unavailable (%s)", type(exc).__name__)
    return []


async def _read_contacts(
    session, parts, memory, start, stop, query, ids, new, who, *, outreach, for_tool
):
    prefix = (
        json.dumps(
            parts[:3] if ids else [*parts[:3], "FriendMessage"],
            ensure_ascii=False,
            separators=(",", ":"),
        )[:-1]
        + ","
    )
    statement = select(SourceHead.scope).where(
        SourceHead.allowed,
        ~SourceHead.conflicted,
        SourceHead.scope.between(prefix, prefix + "\uffff"),
    )
    if ids:
        statement = statement.where(
            SourceHead.scope.in_(
                [
                    json.dumps(
                        [*parts[:3], kind, peer],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    for kind in ("FriendMessage", "GroupMessage")
                    for peer in sorted(ids)[:16]
                ]
            )
        )
    scopes = await session.scalars(
        statement.group_by(SourceHead.scope)
        .order_by(func.max(literal_column("source_heads.rowid")).desc())
        .limit(64)
    )
    found = []
    folded = query.casefold()
    for scope in scopes:
        window = json.loads(scope)
        if len(window) != 5 or window[:3] != parts[:3]:
            continue
        kind, peer = window[-2:]
        if not peer.isascii() or not peer.isdecimal() or peer == "0":
            continue
        if kind == "GroupMessage":
            if peer not in ids or "群" not in query:
                continue
        elif kind != "FriendMessage" or peer == parts[2]:
            continue
        elif peer == parts[5]:
            if outreach:
                clock = _field("occurred_at")
                latest = await session.scalar(
                    _current_sources(scope, func.max(clock)).where(
                        _field("source_kind") == "protocol_accepted",
                        _field("sender_id") == parts[2],
                        clock.between(start.timestamp(), stop),
                        _outreach(
                            json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
                        ),
                    )
                )
                if latest:
                    found.append(
                        {
                            "current_chat": True,
                            "last_initiated_at": datetime.fromtimestamp(
                                latest, start.tzinfo
                            ).isoformat(timespec="seconds"),
                        }
                    )
            continue
        if outreach and not re.search("谁|哪位|哪些", query):
            continue
        origin = ("private" if kind == "FriendMessage" else "group", peer)
        if not await memory_scope_enabled(
            session, None, memory, "recall", origin=origin
        ):
            continue
        # A nickname by itself can be the whole request. Filter on a small
        # tail of authorized names before reading any larger message history.
        # A name hit cannot establish an exchange or supply a destination.
        if not (ids or new or who or outreach or for_tool):
            names = await session.scalars(
                _current_sources(scope, _field("sender_name")).where(
                    SourceHead.source_id.in_(_recent_ids(scope)),
                    _field("source_kind") == "platform_message",
                    _field("sender_id") == peer,
                )
            )
            if not any(_matches_name(name, folded) for name in names):
                continue
        domain = json.dumps(
            [*parts[:4], kind, peer], ensure_ascii=False, separators=(",", ":")
        )
        evidence = await _contact(session, scope, domain, start, stop, query)
        if not evidence:
            continue
        named = _matches_name(evidence.get("display_name"), folded)
        topic_match = evidence.pop("_topic_match", False)
        if (
            ids
            or named
            or (for_tool and topic_match)
            or (outreach and "last_initiated_at" in evidence)
            or (who and not new and not outreach and "last_reply_at" in evidence)
            or (new and "friend_notice_at" in evidence)
        ):
            evidence["target_session"] = f"{parts[1]}:{kind}:{peer}"
            found.append(evidence)
    found.sort(
        key=lambda item: item.get(
            "friend_notice_at"
            if new
            else "last_initiated_at"
            if outreach
            else "last_reply_at",
            "",
        ),
        reverse=True,
    )
    return found[:5]


async def _contact(session, scope, domain, start, stop, query):
    _, _, bot, persona, kind, peer = json.loads(domain)
    # Legacy receipts predate persona stamps. Require the same exact turn to
    # have a current binding in the requested persona, not just the same QQ.
    refs = await session.execute(
        select(
            CompanionRevision.source_refs,
            CompanionRevision.kind,
            CompanionRevision.payload,
            CompanionRevision.created_at,
            CompanionRevision.entry_id,
            CompanionRevision.revision,
        )
        .join(
            CompanionHead,
            and_(
                CompanionHead.domain == CompanionRevision.domain,
                CompanionHead.kind == CompanionRevision.kind,
                CompanionHead.entry_id == CompanionRevision.entry_id,
                CompanionHead.revision == CompanionRevision.revision,
            ),
        )
        .where(
            CompanionHead.allowed,
            CompanionHead.domain == domain,
            CompanionHead.kind.in_(("reflection", "consolidation_turn")),
            CompanionRevision.created_at.between(start.timestamp(), stop),
        )
        .order_by(CompanionRevision.created_at.desc())
        .limit(1500)
    )
    clock = _field("occurred_at")
    rows = await session.execute(
        _current_sources(
            scope,
            SourceHead.source_id,
            SourceHead.revision,
            _field("source_kind"),
            clock,
            _field("sender_id"),
            _field("sender_name"),
            _origin("message_id"),
            _origin("revision"),
            func.rtrim(func.trim(_field("text")), "~～。！!") == FRIEND_NOTICE_TEXT,
            _field("persona_id"),
            _field("delivery_kind"),
            _outreach(domain),
        )
        .where(clock.between(start.timestamp(), stop))
        .order_by(clock.desc())
        .limit(4096)
    )
    incoming, replies = {}, {}
    last_outbound = None
    for (
        mid,
        revision,
        source_kind,
        at,
        sender,
        name,
        origin,
        version,
        notice,
        stamp,
        delivery,
        initiated,
    ) in rows:
        if source_kind == "platform_message" and (
            str(sender) == peer or kind == "GroupMessage"
        ):
            incoming[mid, revision] = (at, name, notice)
        elif (
            source_kind == "protocol_accepted"
            and str(sender) == bot
            and stamp in (None, persona)
        ):
            if initiated:
                last_outbound = last_outbound or at
            elif origin and version and delivery in (None, "", "text", "voice", "image"):
                replies.setdefault((origin, version), (at, stamp))
    valid = set()
    impressions = []
    if len(query) > 256:
        from astrbot.core.companion.temporal import extract_salient_excerpt

        query_for_terms = extract_salient_excerpt(
            query, 256, preserve_dates=True, preserve_decisions=True
        )
    else:
        query_for_terms = query
    terms, _ = _extract_lexical_terms(query_for_terms)
    from .attribution import corrected_text

    for raw, record_kind, payload, created, eid, version in refs:
        group = json.loads(raw or "[]")
        if group and all(
            isinstance(ref, dict)
            and (ref.get("message_id"), ref.get("revision")) in incoming
            for ref in group
        ):
            keys = [(ref["message_id"], ref["revision"]) for ref in group]
            valid.update(keys)
            if kind != "FriendMessage" or record_kind != "reflection":
                continue
            impression = json.loads(payload)
            body = corrected_text(
                domain, record_kind, eid, version, payload, raw, impression.get("text")
            )
            if (
                impression.get("scope") == scope
                and impression.get("mode") == "current"
                and impression.get("sensitivity") not in ("private", "restricted")
                and isinstance(body, str)
                and body.strip()
                and any(
                    key in replies and replies[key][0] >= incoming[key][0]
                    for key in keys
                )
            ):
                body = " ".join(body.split())[:180]
                score = sum(term in body.casefold() for term in terms)
                impressions.append((score, created, body))
    exchanges = [
        (at, name, notice, replies[key][0])
        for key, (at, name, notice) in incoming.items()
        if key in replies
        and replies[key][0] >= at
        and (key in valid or replies[key][1] == persona)
    ]

    def local(at):
        return datetime.fromtimestamp(at, start.tzinfo).isoformat(timespec="seconds")

    if not exchanges:
        return {"last_initiated_at": local(last_outbound)} if last_outbound else None

    result = {
        "first_exchange_at": local(exchanges[-1][0]),
        "last_reply_at": local(max(x[3] for x in exchanges)),
    }
    if last_outbound:
        result["last_initiated_at"] = local(last_outbound)
    if impressions:
        # As in the owner's diary, these are personal impressions, never
        # verbatim conversation history or proof of what the other person said.
        best = max(impressions)
        if len(query.strip()) >= 2 and query.strip().casefold() in best[2].casefold():
            result["_topic_match"] = True
        selected = {best, impressions[0], impressions[-1]}
        result["own_impressions"] = [
            {"time": local(ts), "impression": body}
            for _, ts, body in sorted(selected, key=lambda row: row[1])
        ]
    if kind == "FriendMessage":
        for at, name, notice, _ in exchanges:
            if notice:
                result["friend_notice_at"] = local(at)
            elif "last_conversation_at" not in result:
                result["last_conversation_at"] = local(at)
            if isinstance(name, str) and name.strip():
                result.setdefault("display_name", " ".join(name.split())[:48])
    return result


async def speech_evidence(context, event, domain, query, marker, *, now=None):
    """Check the bot's own recent wording without exposing other speakers or their texts."""
    if (
        not isinstance(marker, str)
        or len(marker) != 1
        or not isinstance(query, str)
        or not (
            re.search("口癖|语气词|语尾", query)
            or marker in query
            and re.search(
                rf"(?:带|用|加|说|发|叫|只有|只跟|只对|从来不|总是).{{0,15}}{re.escape(marker)}"
                rf"|{re.escape(marker)}.{{0,6}}(?:这个字|字呢|字去哪|只[跟对有]|怎么没|去哪了)",
                query,
            )
        )
    ):
        return ""
    try:
        parts = json.loads(domain)
        config = context.companion_configuration
        memory = config["memory"]
        if (
            len(parts) != 6
            or parts[0] != "aiocqhttp"
            or parts[4] != "FriendMessage"
            or verified_owner_turn_domain(context, persona_id=parts[3], event=event)
            != domain
            or not capability_enabled(config, "memory")
            or not configured_flag(memory, "core_memory", "enabled")
            or not configured_flag(memory, "memory_injection", "enabled")
            or not configured_flag(
                memory, "visibility", "allow_self_timeline_everywhere", False
            )
        ):
            return ""
        end = (now or datetime.now().astimezone()).timestamp()
        seen = {}
        async with context.companion.database.get_db() as session:
            await session.execute(text("BEGIN"))
            session.info.setdefault("external_source_read_snapshot", {})
            if not await memory_scope_enabled(session, event, memory, "recall"):
                return ""
            prefix = (
                json.dumps(parts[:3], ensure_ascii=False, separators=(",", ":"))[:-1]
                + ","
            )
            scopes = await session.scalars(
                select(SourceHead.scope)
                .where(
                    SourceHead.scope.between(prefix, prefix + "\uffff"),
                    SourceHead.allowed,
                    ~SourceHead.conflicted,
                )
                .group_by(SourceHead.scope)
                .order_by(func.max(literal_column("source_heads.rowid")).desc())
                .limit(64)
            )
            for scope in scopes:
                window = json.loads(scope)
                if (
                    len(window) != 5
                    or window[:3] != parts[:3]
                    or window[3] not in ("FriendMessage", "GroupMessage")
                    or window[4] == parts[2]
                ):
                    continue
                group = window[3] == "GroupMessage"
                if not await memory_scope_enabled(
                    session,
                    None,
                    memory,
                    "recall",
                    origin=("group" if group else "private", window[4]),
                ):
                    continue
                target = json.dumps(
                    [*parts[:4], *window[3:]], ensure_ascii=False, separators=(",", ":")
                )
                values = await session.scalars(
                    _current_sources(
                        scope, func.instr(_field("text"), marker) > 0
                    ).where(
                        SourceHead.source_id.in_(_recent_ids(scope)),
                        _field("source_kind") == "protocol_accepted",
                        _field("sender_id") == parts[2],
                        func.coalesce(_field("delivery_kind"), "").in_(
                            ("", "text", "cross_session")
                        ),
                        func.length(func.trim(_field("text"))) > 0,
                        _field("occurred_at").between(end - 86400, end),
                        or_(_direct_reply(target), _outreach(target)),
                    )
                )
                label = (
                    "群聊"
                    if group
                    else "当前私聊"
                    if window[4] == parts[5]
                    else "其他私聊"
                )
                for used in values:
                    seen[label] = seen.get(label, False) or used
        if (
            not seen
            or verified_owner_turn_domain(context, persona_id=parts[3], event=event)
            != domain
        ):
            return ""
        summary = "，".join(
            label + ("出现过" if used else "样本中未见")
            for label, used in sorted(seen.items())
        )
        return (
            f"[近24小时你实际发出的部分文字里「{marker}」的出现情况]\n{summary}。"
            "没列出的场景缺少样本。出现也可能是称呼或引用，无法证明原因、亲疏或长期习惯。"
        )
    except Exception as exc:
        logger.warning("Speech evidence unavailable (%s)", type(exc).__name__)
        return ""


async def conversation_continuity(context, event, domain, *, now=None):
    """Return sent words and, only for owner usage checks, an opt-in marker."""
    try:
        config = context.companion_configuration
        memory = config.get("memory", {})
        parts = json.loads(domain)
        if (
            len(parts) != 6
            or parts[0] != "aiocqhttp"
            or not capability_enabled(config, "memory")
            or not configured_flag(memory, "memory_injection", "enabled")
            or context.companion.domain(event) != domain
        ):
            return [], False
        zone = context.get_config(event.unified_msg_origin).get("timezone")
        if now is None:
            now = datetime.now(ZoneInfo(zone)) if zone else datetime.now().astimezone()
        async with context.companion.database.get_db() as session:
            await session.execute(text("BEGIN"))
            session.info.setdefault("external_source_read_snapshot", {})
            # A technical wake can have the bot itself as sender. The bound
            # physical destination owns the per-window memory policy.
            if parts[4] not in (
                "GroupMessage",
                "FriendMessage",
            ) or not await memory_scope_enabled(
                session,
                event,
                memory,
                "recall",
                origin=("group" if parts[4] == "GroupMessage" else "private", parts[5]),
            ):
                return [], False
            # Restrict the tail before extracting message contents. A remote
            # greeting can precede the first inbound message of a new chat.
            tail = _recent_ids(_domain_scope(domain))
            clock = _field("occurred_at")
            rows = await session.execute(
                _current_sources(_domain_scope(domain), clock, _field("text"))
                .where(
                    SourceHead.source_id.in_(tail),
                    _field("source_kind") == "protocol_accepted",
                    _outreach(domain),
                    _field("sender_id") == parts[2],
                    func.length(func.trim(_field("text"))) > 0,
                    clock.between(now.timestamp() - 86400, now.timestamp()),
                )
                .order_by(clock.desc(), literal_column("source_heads.rowid").desc())
                .limit(3)
            )
            sent = [
                {
                    "time": datetime.fromtimestamp(at, now.tzinfo).isoformat(
                        timespec="seconds"
                    ),
                    "text": body[:500],
                }
                for at, body in rows
                if isinstance(body, str) and body.strip()
            ]
            shared_voice = False
            if (
                parts[4] == "FriendMessage"
                and capability_enabled(config, "identity")
                and verified_owner_turn_domain(
                    context, persona_id=parts[3], event=event
                )
                == domain
                and configured_flag(memory, "core_memory", "enabled")
                and configured_flag(
                    memory, "visibility", "allow_self_timeline_everywhere", False
                )
            ):
                shared_voice = await _shared_voice(session, config, parts)
        if context.companion.domain(event) == domain:
            return list(reversed(sent)), shared_voice
    except Exception as exc:
        logger.warning("Conversation continuity unavailable (%s)", type(exc).__name__)
    return [], False


async def _shared_voice(session, config, parts):
    # Never copy a block, private sentence, label or owner ID into another chat.
    # Only an explicit preference about the companion's own voice across
    # windows can opt in. Re-check the original citations on every read.
    owners = config.get("identity", {}).get("owner_ids", [])
    if not isinstance(owners, list):
        return False
    for owner in owners:
        owner = str(owner)
        if not owner.isdecimal() or not await memory_scope_enabled(
            session, None, config["memory"], "recall", origin=("private", owner)
        ):
            continue
        domain = json.dumps(
            [*parts[:4], "FriendMessage", owner],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        rows = await session.execute(
            select(CompanionRevision.payload, CompanionRevision.source_refs)
            .join(
                CompanionHead,
                and_(
                    CompanionHead.domain == CompanionRevision.domain,
                    CompanionHead.kind == CompanionRevision.kind,
                    CompanionHead.entry_id == CompanionRevision.entry_id,
                    CompanionHead.revision == CompanionRevision.revision,
                ),
            )
            .where(
                CompanionHead.domain == domain,
                CompanionHead.allowed,
                CompanionHead.kind == "core_memory",
            )
            .order_by(CompanionRevision.created_at.desc())
            .limit(200)
        )
        for raw, refs in rows:
            pref = json.loads(raw)
            body = pref.get("content", "")
            if (
                pref.get("enabled") is True
                and pref.get("kind") == "preference"
                and pref.get("target_id") == owner
                and pref.get("interpretation") == "explicit_user_requested_block"
                and re.search("口癖|拟声|语气词|语尾", body)
                and re.search("群聊|群里|所有人|对谁|其他人|各个窗口|所有窗口", body)
                and await _sources_valid(session, domain, json.loads(refs), pref)
            ):
                if re.search("不要|不应|不再|不许|禁止|别用|避免|取消|去掉|不用", body):
                    return False
                if not re.search("也保持|保持一致|都可以|都要|同样|也要", body):
                    continue
                # Accept one explicitly quoted syllable only, and only if the
                # owner used that very syllable in the cited platform input.
                marker = re.search(
                    r"""[“‘「"']([\u3400-\u9fff])[”’」"']的?(?:口癖|语气词|语尾)""",
                    body,
                )
                if not marker:
                    continue
                if await session.scalar(
                    _current_sources(_domain_scope(domain), SourceHead.source_id)
                    .where(
                        SourceHead.source_id.in_(
                            [ref["message_id"] for ref in json.loads(refs)]
                        ),
                        _field("source_kind") == "platform_message",
                        _field("sender_id") == owner,
                        func.instr(_field("text"), marker[1]) > 0,
                    )
                    .limit(1)
                ):
                    return marker[1]
    return False
