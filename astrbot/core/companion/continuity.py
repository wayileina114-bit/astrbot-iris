"""Recall the same real speaker's eligible memories across isolated chats."""

import hashlib
import json
import re
import time
from collections import defaultdict
from collections.abc import Mapping

from sqlalchemy import and_, case, func, null, or_, select, text, tuple_

from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceRevision
from astrbot.core.platform.message_type import MessageType

from .read_cache import CompanionReadCache, ScopeKey
from .settings import capability_enabled, configured_flag, memory_scope_enabled

VISIBILITY = "cross_window_personal"
RECENT_CONTINUITY_CANDIDATE_LIMIT = 256
FOLLOWUP_TYPES = ("commitment", "open_task")
LOCAL_CONTINUITY_TYPES = ("behavior", *FOLLOWUP_TYPES)
_read_cache = CompanionReadCache(
    max_projection_entries=128, projection_ttl_s=2.0
)


def invalidate_continuity_cache(authority_scope: str) -> int:
    """Fail closed after a memory write/revoke/tombstone in this authority."""
    return _read_cache.invalidate_scope(authority_scope)


ALL_GROUP_INSTRUCTION = re.compile(
    r"^(?:在)?(?:所有|每个|各个|任何)群(?:聊)?(?:里|中)?都"
    r"\s*(?!\s|不|别|禁止)(?=\S)"
)


def current_personal_records(
    records, actor=None, *, preserve_other_speakers: bool = False, self_id=None
):
    """Apply the newest authorized correction per speaker before time or relevance filters.

    Args:
        records: Authorized memory rows, including matching newer corrections.
        actor: Optional current sender ID. When set and ``preserve_other_speakers`` is
            False, keyed personal records belonging to unrelated third-party speakers
            are filtered out while keeping records for ``actor`` and ``self_id``
            (preserving both partner and companion self-continuity contracts). When
            ``preserve_other_speakers`` is True (e.g. group/multi-speaker recall) or
            ``actor`` is None, keyed records for all speakers are preserved and
            deduplicated independently per ``(subject_id, memory_type, key)``.
        self_id: Optional companion account ID so self-subject keyed memories survive
            in private chats alongside the current speaker's keyed memories.

    Returns:
        Active facts and unkeyed memories in their original order.
    """
    latest = {}
    for head, row, payload, _ in records:
        key = payload.get("_behavior_key") or payload.get("_continuity_key")
        if isinstance(key, str) and key:
            subject = payload.get("subject_id")
            subject_key = subject if isinstance(subject, str) and subject else ""
            identity = (subject_key, payload.get("memory_type"), key)
            latest[identity] = max(
                latest.get(identity, (0, "")), (row.created_at, head.entry_id)
            )
    allowed_subjects = {actor} if actor is not None else set()
    if isinstance(self_id, str) and self_id:
        allowed_subjects.add(self_id)
    current = []
    for item in records:
        head, row, payload, _ = item
        key = payload.get("_behavior_key") or payload.get("_continuity_key")
        if payload.get("continuity_status") in ("resolved", "closure"):
            continue
        if key:
            if not isinstance(key, str):
                continue
            subject = payload.get("subject_id")
            subject_key = subject if isinstance(subject, str) and subject else ""
            if (
                actor is not None
                and not preserve_other_speakers
                and subject_key not in allowed_subjects
            ):
                continue
            identity = (subject_key, payload.get("memory_type"), key)
            if latest.get(identity) != (row.created_at, head.entry_id):
                continue
        current.append(item)
    return current


def continuity_scope(authority, event, *, replay_actor=None):
    """Resolve the actual speaker and the only allowed foreign domain range.

    Args:
        authority: Companion authority resolving the active domain and config.
        event: Current live or history-replay event.
        replay_actor: Optional original actor ID during an authorized same-group
            history replay. Never permitted for live reads or private chats.

    Returns:
        Tuple of ``(actor, groups_prefix, private_domain, group_id, extended)``
        when continuity is allowed, or ``None`` otherwise.
    """
    raw = event.message_obj.raw_message
    group_replay = (
        replay_actor is not None
        and bool(event.get_group_id())
        and bool(event.get_extra("_companion_history_replay"))
        and bool(event.get_extra("_companion_group_replay"))
        and event.get_message_type() == MessageType.GROUP_MESSAGE
    )
    if replay_actor is not None and not group_replay:
        return None
    actor = replay_actor if group_replay else event.get_sender_id()
    configuration = getattr(authority.context, "companion_configuration", {})
    if (
        event.get_platform_name() != "aiocqhttp"
        or (not group_replay and (not isinstance(raw, dict) or raw.get("post_type") != "message"))
        or not isinstance(actor, str)
        or not actor.isascii()
        or not actor.isdecimal()
        or int(actor) <= 0
        or actor == str(event.get_self_id())
        or not capability_enabled(configuration, "memory")
    ):
        return None
    parts = json.loads(authority.domain(event))
    groups = (
        json.dumps(
            [*parts[:4], MessageType.GROUP_MESSAGE.value],
            ensure_ascii=False,
            separators=(",", ":"),
        )[:-1]
        + ","
    )
    if event.is_private_chat():
        return actor, groups, None, "", False
    if event.get_message_type() != MessageType.GROUP_MESSAGE:
        return None
    identity = configuration.get("identity", {})
    owners = identity.get("owner_ids", []) if isinstance(identity, Mapping) else []
    if not isinstance(owners, list) or actor not in {
        str(owner).strip() for owner in owners if type(owner) in (str, int)
    }:
        return None
    private = json.dumps(
        [*parts[:4], MessageType.FRIEND_MESSAGE.value, actor],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    group = event.get_group_id()
    visibility = configuration.get("memory", {}).get("visibility", {})
    approved = (
        visibility.get("owner_continuity_groups", [])
        if isinstance(visibility, Mapping)
        else []
    )
    extended = isinstance(approved, list) and group in {
        str(value).strip() for value in approved if type(value) in (str, int)
    }
    return actor, groups, private, group, extended


async def continuity_records(
    authority,
    session,
    event,
    *,
    ids=None,
    terms=(),
    include_resolved=False,
    replay_actor=None,
):
    """Read bounded personal projections with live validation of exact reads.

    Active injection remains uncached so newly written memories are visible on
    the next turn. Exact-id reads may reuse a detached projection only while
    its current head/revision and every native provenance source still pass.
    """
    permitted = continuity_scope(authority, event, replay_actor=replay_actor)
    sources = getattr(authority, "sources", None)
    cache_capable = (
        getattr(authority, "database", None) is not None
        and all(
            callable(getattr(sources, name, None))
            for name in (
                "source_validation_rows",
                "read_many_in_session",
                "share_source_validation_rows",
                "_authority_current",
            )
        )
    )
    if (
        not cache_capable
        # Exact snapshot reads already batch raw rows and recheck each policy.
        # A detached cache would open another transaction per pointer.
        or (
            ids is not None
            and getattr(session, "sync_session", None) is not None
            and sources.source_validation_rows(session, "continuity_candidates")
            is not None
        )
        or permitted is None
        or ids is None
        or not isinstance(ids, (list, tuple, set, frozenset))
        or not ids
    ):
        return await _continuity_records_uncached(
            authority,
            session,
            event,
            ids=ids,
            terms=terms,
            include_resolved=include_resolved,
            replay_actor=replay_actor,
        )
    domain = authority.domain(event)
    actor = permitted[0]
    realm = "private" if event.is_private_chat() else "group"
    key = ScopeKey(
        realm,
        domain,
        actor,
        "continuity:"
        + hashlib.sha256(
            json.dumps(
                {
                    "ids": sorted(str(value) for value in ids),
                    "scope": permitted,
                    "include_resolved": bool(include_resolved),
                    "terms": list(terms),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest(),
    )

    async def load():
        async with authority.database.get_db() as load_session:
            await load_session.execute(text("BEGIN"))
            if callable(getattr(authority.sources, "share_source_validation_rows", None)):
                authority.sources.share_source_validation_rows(load_session)
            return await _continuity_records_uncached(
                authority,
                load_session,
                event,
                ids=ids,
                terms=terms,
                include_resolved=include_resolved,
                replay_actor=replay_actor,
            )

    async def validate(records):
        if (
            not records
            or continuity_scope(authority, event, replay_actor=replay_actor)
            != permitted
        ):
            return False
        async with authority.database.get_db() as check_session:
            await check_session.execute(text("BEGIN"))
            authority.sources.share_source_validation_rows(check_session)
            if not include_resolved and any(
                payload.get("_continuity_key") or payload.get("_behavior_key")
                for _, _, payload, _ in records
            ):
                # A different entry can replace a fact while its original
                # revision and every source remain valid.
                fresh = await _continuity_records_uncached(
                    authority,
                    check_session,
                    event,
                    ids=ids,
                    terms=terms,
                    replay_actor=replay_actor,
                )
                current = {(h.domain, h.entry_id, r.revision) for h, r, *_ in fresh}
                if current != {
                    (h.domain, h.entry_id, r.revision) for h, r, *_ in records
                }:
                    return False
            raw_heads = []
            id_list = sorted(str(value) for value in dict.fromkeys(ids))
            for start in range(0, len(id_list), 400):
                batch = id_list[start : start + 400]
                raw_heads.extend(
                    (
                        await check_session.execute(
                            select(
                                CompanionHead.entry_id,
                                CompanionHead.domain,
                                CompanionHead.revision,
                                CompanionHead.allowed,
                                CompanionRevision.source_refs,
                            ).join(
                                CompanionRevision,
                                (CompanionRevision.domain == CompanionHead.domain)
                                & (CompanionRevision.kind == CompanionHead.kind)
                                & (CompanionRevision.entry_id == CompanionHead.entry_id)
                                & (CompanionRevision.revision == CompanionHead.revision),
                            ).where(
                                CompanionHead.kind == "memory",
                                CompanionHead.entry_id.in_(batch),
                            )
                        )
                    ).all()
                )
            heads = {
                (row[0], row[1]): (row[1], row[2], row[3], row[4])
                for row in raw_heads
            }
            by_scope = defaultdict(set)
            for head, revision, payload, closure_only in records:
                current = heads.get((head.entry_id, head.domain))
                if current is None:
                    return False
                domain_value, revision_value, allowed, source_refs = current
                if not allowed or revision_value != revision.revision:
                    return False
                origin = json.loads(domain_value)
                provenance = json.dumps(
                    origin[:3] + origin[4:], ensure_ascii=False, separators=(",", ":")
                )
                refs = {
                    (ref["message_id"], ref["revision"])
                    for ref in json.loads(source_refs)
                }
                if not refs:
                    return False
                by_scope[provenance].update(refs)
            checks = []
            for provenance, refs in by_scope.items():
                checked = await authority.sources.read_many_in_session(
                    check_session,
                    event,
                    tuple(refs),
                    _checks=checks,
                    _provenance_scope=provenance,
                )
                if not all(
                    checked.get(ref, {}).get("state") == "available"
                    and checked.get(ref, {}).get("sender_id") == actor
                    and checked.get(ref, {}).get("source_kind") == "platform_message"
                    for ref in refs
                ):
                    return False
            return authority.sources._authority_current(event, checks)

    return await _read_cache.read_through(
        key, scope_epoch=_read_cache.scope_epoch(domain),
        loader=load, validator=validate,
    ) or []


async def _exact_projection_rows(
    authority, session, event, ids, selection, order, bucket, policy, *, actor=None
):
    """Batch raw rows, preserving each caller's limit, ordering and independent checks."""
    cache = authority.sources.source_validation_rows(session, bucket)
    candidates = authority.sources.source_validation_rows(
        session, "continuity_candidates"
    )
    domain = authority.domain(event)
    requested = frozenset(ids)
    plan = (domain, actor if actor is not None else event.get_sender_id())
    key = (plan, policy, len(ids), requested)
    if cache is not None and key in cache:
        return cache[key]
    extra = candidates.get(plan, set()) if candidates is not None else set()
    grouped = requested | extra
    if cache is not None and requested and requested < grouped and len(grouped) <= 500:
        shared = (plan, policy, "rows", frozenset(grouped))
        if shared not in cache:
            cache[shared] = (
                await session.execute(
                    selection.where(CompanionHead.entry_id.in_(grouped)).order_by(
                        *order
                    )
                )
            ).all()
        rows = [row for row in cache[shared] if row[0].entry_id in requested][
            : len(ids)
        ]
    elif len(ids) <= 400:
        rows = (
            await session.execute(
                selection.where(CompanionHead.entry_id.in_(ids))
                .order_by(*order)
                .limit(len(ids))
            )
        ).all()
    else:
        ordered_ids = sorted(requested)
        rows = []
        for start in range(0, len(ordered_ids), 400):
            batch = ordered_ids[start : start + 400]
            rows.extend(
                (
                    await session.execute(
                        selection.where(CompanionHead.entry_id.in_(batch)).order_by(
                            *order
                        )
                    )
                ).all()
            )
        rows.sort(key=lambda row: (-row[1].created_at, row[0].entry_id))
        rows = rows[: len(ids)]
    if cache is not None:
        cache[key] = rows
    return rows


async def _continuity_records_uncached(
    authority,
    session,
    event,
    *,
    ids=None,
    terms=(),
    include_resolved=False,
    replay_actor=None,
):
    """Read bounded personal projections and validate exact source ownership.

    Active prompt injection (``ids is None``) and ordinary exact reads never
    receive resolved follow-ups or closure tombstones. Only history replay
    authorization, which re-validates a reply that legitimately cited a task
    while it was still open, passes ``include_resolved=True``.
    """
    include_resolved = include_resolved is True
    permitted = continuity_scope(authority, event, replay_actor=replay_actor)
    if permitted is None:
        return []
    actor, groups, private, group, extended = permitted
    config = getattr(authority.context, "companion_configuration", {}).get("memory", {})
    if not await memory_scope_enabled(session, event, config, "recall"):
        return []
    body = CompanionRevision.payload
    memory_type = func.json_extract(body, "$.memory_type")
    sensitivity = func.json_extract(body, "$.sensitivity")
    group_scope = and_(
        CompanionHead.domain >= groups,
        CompanionHead.domain < groups[:-1] + "-",
        sensitivity == "internal",
    )
    if private is not None:
        private_scope = and_(CompanionHead.domain == private, sensitivity == "private")
        target = func.json_extract(body, "$._continuity_group")
        followup_scope = or_(
            and_(or_(group_scope, private_scope), target.in_((group, "all"))),
            and_(private_scope, target.is_(None), extended),
        )
        scope_filter = and_(
            CompanionHead.domain != authority.domain(event),
            or_(
                and_(memory_type == "behavior", or_(group_scope, private_scope)),
                and_(memory_type.in_(FOLLOWUP_TYPES), followup_scope),
            ),
        )
    else:
        scope_filter = and_(
            group_scope,
            memory_type.in_(
                (
                    "behavior",
                    "preference",
                    "event",
                    "observation",
                    "jargon",
                    "expression",
                    *FOLLOWUP_TYPES,
                )
            ),
        )
    ownership = (
        CompanionHead.kind == "memory",
        CompanionHead.allowed,
        func.json_extract(body, "$.subject_id") == actor,
        func.json_extract(body, "$.interpretation") == "model_memory",
        func.json_type(body, "$._derivation").is_(None),
    )
    order = [
        CompanionRevision.created_at.desc(),
        CompanionHead.entry_id,
    ]
    if ids is None:
        matches = [
            case(
                (
                    func.instr(func.lower(func.json_extract(body, "$.content")), term)
                    > 0,
                    1,
                ),
                else_=0,
            )
            for term in sorted(terms)[:12]
        ]
        if matches:
            order.insert(0, sum(matches).desc())
    selection = (
        select(CompanionHead, CompanionRevision)
        .join(
            CompanionRevision,
            (CompanionRevision.domain == CompanionHead.domain)
            & (CompanionRevision.kind == CompanionHead.kind)
            & (CompanionRevision.entry_id == CompanionHead.entry_id)
            & (CompanionRevision.revision == CompanionHead.revision),
        )
        .where(*ownership)
    )
    query = selection.where(scope_filter)
    if not include_resolved:
        continuity_status = func.json_extract(body, "$.continuity_status")
        query = query.where(
            or_(
                continuity_status.not_in(("resolved", "closure")),
                continuity_status.is_(None),
            )
        )
    if ids is not None:
        rows = await _exact_projection_rows(
            authority,
            session,
            event,
            ids,
            query,
            order,
            "continuity_memory_rows",
            (permitted, include_resolved),
            actor=actor,
        )
    else:
        rows=(await session.execute(query.order_by(*order).limit(24))).all()
    records = [
        (head, revision, json.loads(revision.payload), False) for head, revision in rows
    ]
    if not include_resolved:
        keys = {
            (payload["memory_type"], key)
            for _head, _revision, payload, _ in records
            if isinstance(
                key := payload.get("_continuity_key") or payload.get("_behavior_key"),
                str,
            )
            and key
        }
        if keys:
            # Relevance and exact-ID selection can omit a later correction.
            # Use it only to suppress the old item, never to expose its text.
            closing_scope = (
                or_(group_scope, private_scope) if private is not None else group_scope
            )
            min_created_at = min(row[1].created_at for row in records)
            sorted_keys = sorted(keys)
            selected = {(head.domain, head.entry_id) for head, *_ in records}
            for start in range(0, len(sorted_keys), 200):
                batch_keys = sorted_keys[start : start + 200]
                updates = await session.execute(
                    selection.where(
                        CompanionRevision.created_at >= min_created_at,
                        or_(
                            scope_filter,
                            and_(
                                closing_scope,
                                func.json_extract(body, "$.continuity_status").in_(
                                    ("resolved", "closure")
                                ),
                            ),
                        ),
                        tuple_(
                            memory_type,
                            func.coalesce(
                                func.json_extract(body, "$._continuity_key"),
                                func.json_extract(body, "$._behavior_key"),
                            ),
                        ).in_(batch_keys),
                    )
                )
                for head, revision in updates:
                    if (head.domain, head.entry_id) not in selected:
                        selected.add((head.domain, head.entry_id))
                        records.append((head, revision, json.loads(revision.payload), True))
    by_scope, candidates = defaultdict(set), []
    for head, revision, payload, suppression_only in records:
        origin = json.loads(head.domain)
        scope = json.dumps(
            origin[:3] + origin[4:], ensure_ascii=False, separators=(",", ":")
        )
        refs = tuple(
            (ref["message_id"], ref["revision"])
            for ref in json.loads(revision.source_refs)
        )
        if not refs:
            continue
        by_scope[scope].update(refs)
        candidates.append((scope, refs, head, revision, payload, suppression_only))
    allowed = {}
    for scope, refs in by_scope.items():
        checked = await authority.sources.read_many_in_session(
            session, event, tuple(refs), _provenance_scope=scope
        )
        allowed[scope] = {
            ref
            for ref, source in checked.items()
            if source.get("state") == "available"
            and source.get("sender_id") == actor
            and source.get("source_kind") == "platform_message"
        }
    if continuity_scope(authority, event, replay_actor=replay_actor) != permitted:
        return []
    verified = [
        (head, revision, payload, suppression_only)
        for scope, refs, head, revision, payload, suppression_only in candidates
        if allowed[scope].issuperset(refs)
    ]
    if not include_resolved:
        verified = current_personal_records(verified, actor)
    result = []
    for head, revision, payload, suppression_only in verified:
        if not head.allowed or suppression_only:
            continue
        result.append(
            (
                head,
                revision,
                {
                    "content": payload["content"],
                    "memory_type": payload["memory_type"],
                    "subject_id": actor,
                    "interpretation": "model_memory",
                    "visibility": VISIBILITY,
                    **(
                        {"_behavior_key": payload["_behavior_key"]}
                        if "_behavior_key" in payload
                        else {}
                    ),
                    **(
                        {
                            "_continuity_key": payload["_continuity_key"],
                            "continuity_status": payload["continuity_status"],
                        }
                        if "_continuity_key" in payload
                        else {}
                    ),
                },
                [],
            )
        )
    return result


async def recent_continuity_context(
    authority, session, event, *, ids=None, terms=(), replay_actor=None
):
    """Recover one relevant recent own source or verify exact citations."""
    permitted = continuity_scope(authority, event, replay_actor=replay_actor)
    if permitted is None:
        return []
    actor, groups, private, destination_group, _extended = permitted
    config = getattr(authority.context, "companion_configuration", {}).get("memory", {})
    if (
        not configured_flag(config, "memory_capture", "enabled")
        or not configured_flag(config, "memory_capture", "capture_user_messages")
        or not await memory_scope_enabled(session, event, config, "recall")
    ):
        return []
    scope = func.json_extract(CompanionRevision.payload, "$.scope")
    source_id = func.json_extract(CompanionRevision.source_refs, "$[0].message_id")
    revision = func.json_extract(CompanionRevision.source_refs, "$[0].revision")
    source_text = func.json_extract(SourceRevision.content, "$.text")
    search_terms = terms if ids is None else ()

    def relevance(value):
        if not isinstance(value, str):
            return 0
        value = value.strip()
        if private is not None:
            value = re.split(r"[。！？!?；;\r\n]", value, maxsplit=1)[0].strip()
        folded = value[:280].casefold()
        return sum(term in folded for term in search_terms)

    if private is None:
        domains = and_(
            CompanionHead.domain >= groups, CompanionHead.domain < groups[:-1] + "-"
        )
        eligible = True
    else:
        domains = CompanionHead.domain == private
        eligible = func.instr(source_text, "群") > 0
    named_group = (
        re.compile(
            rf"^(?:到|去|在)?群(?:聊|号)?\s*[:：]?\s*{re.escape(destination_group)}"
            r"(?:时|里|中|[，,：:])\s*(?!\s|不|别|禁止)(?=\S)"
        )
        if private is not None
        else None
    )
    query = (
        select(
            CompanionHead,
            CompanionRevision,
            scope,
            source_id,
            revision,
            source_text if search_terms else null(),
        )
        .join(
            CompanionRevision,
            (CompanionHead.domain == CompanionRevision.domain)
            & (CompanionHead.kind == CompanionRevision.kind)
            & (CompanionHead.entry_id == CompanionRevision.entry_id)
            & (CompanionHead.revision == CompanionRevision.revision),
        )
        .join(
            SourceRevision,
            (SourceRevision.scope == scope)
            & (SourceRevision.source_id == source_id)
            & (SourceRevision.revision == revision),
        )
        .where(
            domains,
            CompanionHead.kind.in_(("reflection", "consolidation_turn")),
            CompanionHead.allowed,
            func.json_array_length(CompanionRevision.source_refs) == 1,
            func.json_extract(SourceRevision.content, "$.sender_id") == actor,
            func.json_extract(SourceRevision.content, "$.source_kind")
            == "platform_message",
            eligible,
        )
    )
    order = (CompanionRevision.created_at.desc(), CompanionHead.entry_id)
    if ids is not None:
        rows = await _exact_projection_rows(
            authority,
            session,
            event,
            ids,
            query,
            order,
            "continuity_reflection_rows",
            permitted,
            actor=actor,
        )
    else:
        rows=(await session.execute(query.where(CompanionRevision.created_at >= time.time() - 86400).order_by(*order).limit(RECENT_CONTINUITY_CANDIDATE_LIMIT))).all()
    if search_terms:
        rows = sorted(rows, key=lambda row: relevance(row[-1]), reverse=True)
    result, window_permissions = [], {}
    eligible_rows = []
    refs_by_scope = {}
    for head, ref, origin_scope, origin_id, origin_revision, raw_text in rows:
        if search_terms and not relevance(raw_text):
            break
        domain = json.loads(head.domain)
        if origin_scope != json.dumps(
            domain[:3] + domain[4:], ensure_ascii=False, separators=(",", ":")
        ):
            continue
        window = ("group" if private is None else "private", domain[-1])
        if window not in window_permissions:
            window_permissions[window] = await memory_scope_enabled(
                session, event, config, "capture", origin=window
            )
        if not window_permissions[window]:
            continue
        identity = (origin_id, origin_revision)
        eligible_rows.append((head, ref, origin_scope, identity))
        refs_by_scope.setdefault(origin_scope, []).append(identity)
    sources_by_scope = {}
    for origin_scope, scope_identities in refs_by_scope.items():
        sources_by_scope[origin_scope] = await authority.sources.read_many_in_session(
            session,
            event,
            tuple(dict.fromkeys(scope_identities)),
            _provenance_scope=origin_scope,
        )
        if continuity_scope(authority, event, replay_actor=replay_actor) != permitted:
            return []
    for head, ref, origin_scope, identity in eligible_rows:
        item = sources_by_scope[origin_scope][identity]
        if (
            item.get("state") != "available"
            or item.get("source_kind") != "platform_message"
            or item.get("sender_id") != actor
        ):
            continue
        body = item.get("text", "").strip()
        if len(body) < 2 or body.startswith(("/", "／", "!", "！", "#", "＃", "﹟")):
            continue
        if named_group is not None:
            body = re.split(r"[。！？!?；;\r\n]", body, maxsplit=1)[0].strip()
            if not (ALL_GROUP_INSTRUCTION.match(body) or named_group.match(body)):
                continue
        body = body[:280]
        if search_terms and not relevance(body):
            continue
        result.append(
            (
                head,
                ref,
                {
                    "content": body,
                    "memory_type": "recent_context",
                    "subject_id": actor,
                    "interpretation": (
                        "own_recent_group_message"
                        if private is None
                        else "own_explicit_group_instruction"
                    ),
                    "visibility": VISIBILITY,
                },
                [],
            )
        )
        if ids is None:
            break
    return result
