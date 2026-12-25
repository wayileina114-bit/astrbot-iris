"""Persona-authored reflections and the retained original thought feed."""

import hashlib
import json
import time
from collections.abc import Iterable
from datetime import UTC, datetime

from sqlalchemy import and_, func, select, text

from astrbot.core.db.po import CompanionHead, CompanionRevision, Preference, SourceHead

from .proactive_schedule import PROACTIVE_STATE_KEY

_TECHNICAL_PLACEHOLDERS = frozenset(
    {
        "本轮模型仅返回参与选择，未提供独立的简短理由。",
    }
)


async def record_reflection(
    authority,
    event,
    prepared,
    narration,
    *,
    batch_refs: Iterable[tuple[str, str]] = (),
):
    """Save a voluntary in-character note once for its actual prepared source.

    Prepares immutable identity, recalled candidates, and JSON payloads before
    acquiring ``BEGIN IMMEDIATE``, then runs a short idempotent transaction with
    bounded retry on transient SQLite lock errors. Distinguishes ``revoked`` and
    ``conflict`` from true ``unchanged`` when the identity key already exists.

    Args:
        authority: Current native companion transaction and source owner.
        event: The original event that produced the note.
        prepared: Exact evidence selected for that generation.
        narration: Persona-authored prose intended for the local diary page.
        batch_refs: Optional additional exact ``(message_id, revision)`` pairs.

    Returns:
        A local receipt with state ``committed``, ``unchanged``, ``revoked``,
        ``conflict``, or ``unavailable``. No model or delivery side effect.

    Raises:
        ValueError: Narration is empty or prepared input ownership changed.
        NativeInputRecalled: Current trigger source was recalled before commit.
    """
    from astrbot.core.companion.evidence import PreparedCompanionInput
    from astrbot.core.db import run_idempotent_tx
    from astrbot.core.exceptions import NativeInputRecalled

    from .turn_timeline import recalled

    if not isinstance(narration, str) or not narration.strip():
        raise ValueError("Reflection must be nonempty text")
    if not isinstance(prepared, PreparedCompanionInput) or prepared.current_id != str(
        getattr(getattr(event, "message_obj", None), "message_id", prepared.current_id)
    ):
        domain_check = getattr(authority, "domain", None)
        if callable(domain_check) and (
            not isinstance(prepared, PreparedCompanionInput)
            or prepared.domain != domain_check(event)
            or prepared.current_id != str(event.message_obj.message_id)
        ):
            raise ValueError("Feedback does not match the prepared input")
    domain_fn = getattr(authority, "domain", None)
    if callable(domain_fn) and prepared.domain != domain_fn(event):
        raise ValueError("Feedback does not match the prepared input")

    # Prepare immutable materials BEFORE acquiring BEGIN IMMEDIATE.
    evidence = {item.message_id: item for item in prepared.sources}
    source_scope = authority.sources._scope(event)
    execution = prepared.execution
    if execution is None:
        current = evidence.get(prepared.current_id)
        if current is None:
            return {"state": "unavailable"}
        refs = [(prepared.current_id, current.revision)]
        for source_id, revision in batch_refs or ():
            source = evidence.get(source_id)
            candidate = (source_id, revision)
            if (
                source is not None
                and source.revision == revision
                and candidate not in refs
            ):
                refs.append(candidate)
    else:
        refs = list(execution.source_refs)
    if not source_scope or not refs:
        return {"state": "unavailable"}

    domain = prepared.domain
    operation = (
        [execution.intent_id, execution.definition_revision]
        if execution is not None
        else None
    )
    identity = hashlib.sha256(
        json.dumps([domain, source_scope, operation, refs]).encode()
    ).hexdigest()

    # turn_timeline.recalled() is pure and side-effect-free on immutable _timeline_context.
    candidates = (
        recalled(event, prepared, narration)
        if execution is None and event.get_extra("_timeline_owner")
        else []
    )
    linked = [
        {
            "message_id": pair[0],
            "revision": pair[1],
            "relation": "recalled",
            "occurred_at": ts,
        }
        for pair, ts in candidates
        if pair not in refs
    ]
    payload_json = json.dumps(
        {
            "text": narration,
            **({"time_basis": "impression"} if linked else {}),
            "scope": source_scope,
            "mode": "autonomous" if execution is not None else "current",
        },
        ensure_ascii=False,
    )
    source_refs_json = json.dumps(
        [
            {"message_id": identifier, "revision": revision}
            for identifier, revision in refs
        ]
        + linked
    )
    check_refs = tuple(dict.fromkeys([*refs, *(pair for pair, _ in candidates)]))
    key = domain, "reflection", identity
    created_ts = time.time()

    async def _write(session):
        if execution is None:
            current_src = evidence[prepared.current_id]
            verified = await authority.sources.read_many_in_session(
                session, event, check_refs, states_only=True
            )
            trigger_state = verified.get(
                (current_src.message_id, current_src.revision), {}
            ).get("state")
            if trigger_state == "revoked":
                raise NativeInputRecalled(
                    "Current generation source is no longer available"
                )
            if trigger_state != "available":
                raise ValueError("Current generation source is no longer available")
            for pair, _ in candidates:
                if verified.get(pair, {}).get("state") != "available":
                    return {"state": "unavailable"}
        else:
            from .intents import IntentionGrant

            if (
                not isinstance(execution, IntentionGrant)
                or execution.domain != prepared.domain
            ):
                raise ValueError("Technical execution has no actual owned grant")
            intent_head = await session.get(
                CompanionHead, (prepared.domain, "intention", execution.intent_id)
            )
            intent_rec = (
                await session.get(
                    CompanionRevision,
                    (
                        prepared.domain,
                        "intention",
                        execution.intent_id,
                        intent_head.revision,
                    ),
                )
                if intent_head
                else None
            )
            intent_payload = json.loads(intent_rec.payload) if intent_rec else {}
            if (
                event.get_extra("companion_technical_wake") is not execution
                or not intent_head
                or not intent_head.allowed
                or intent_payload.get("state") != "running"
                or intent_payload.get("run_token") != execution.run_token
                or intent_payload.get("definition_revision")
                != execution.definition_revision
                or tuple(
                    (ref["message_id"], ref["revision"])
                    for ref in json.loads(intent_rec.source_refs)
                )
                != execution.source_refs
            ):
                raise ValueError("Technical execution grant is stale or cancelled")
            dep_check = getattr(
                authority, "_interpretation_dependencies_available", None
            )
            if callable(dep_check) and not await dep_check(
                session, event, intent_payload
            ):
                raise ValueError("Technical execution interpretation source changed")
            all_exec_refs = tuple(
                dict.fromkeys(
                    (
                        *execution.source_refs,
                        *(
                            (item.message_id, item.revision)
                            for item in prepared.sources
                        ),
                    )
                )
            )
            states = await authority.sources.read_many_in_session(
                session, event, all_exec_refs, states_only=True
            )
            if any(source.get("state") != "available" for source in states.values()):
                raise ValueError("Technical execution source is no longer available")

        head = await session.get(CompanionHead, key)
        if head is not None:
            if not head.allowed:
                return {"state": "revoked"}
            existing = await session.get(CompanionRevision, (*key, head.revision))
            if existing is None:
                return {"state": "conflict"}
            try:
                existing_payload = json.loads(existing.payload)
            except (TypeError, ValueError):
                return {"state": "conflict"}
            if (
                isinstance(existing_payload, dict)
                and existing_payload.get("text") == narration
                and existing_payload.get("scope") == source_scope
            ):
                return {"state": "unchanged"}
            return {"state": "conflict"}

        session.add(
            CompanionHead(
                domain=domain, kind="reflection", entry_id=identity, revision=1
            )
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind="reflection",
                entry_id=identity,
                revision=1,
                created_at=created_ts,
                payload=payload_json,
                source_refs=source_refs_json,
            )
        )
        return {"state": "committed"}

    return await run_idempotent_tx(
        authority.database.get_db,
        _write,
        op_tag="record_reflection",
        budget_s=2.0,
    )


async def _dialogue_page(authority, session, event, matching, limit):
    """Bind subjective impressions to their actual triggers in this window."""
    keys = tuple(
        dict.fromkeys(
            (ref["message_id"], ref["revision"])
            for _, _, refs in matching
            for ref in refs
        )
    )
    if not keys:
        return []
    sources = await authority.sources.read_many_in_session(session, event, keys)
    from .diary import _owner_ids_from_config

    owners = (
        _owner_ids_from_config(
            getattr(authority.context, "companion_configuration", {})
        )
        if event.get_platform_name() == "aiocqhttp"
        else []
    )
    speaker = str(event.get_sender_id() or "")
    in_group = bool(event.get_group_id())
    candidates = []
    for row, narration, refs in matching:
        inputs = [sources.get((ref["message_id"], ref["revision"])) for ref in refs]
        if not inputs or not all(
            item
            and item.get("state") == "available"
            and item.get("source_kind") == "platform_message"
            for item in inputs
        ):
            continue
        inputs = [
            item
            for item, ref in zip(inputs, refs, strict=True)
            if ref.get("relation") != "recalled"
        ]
        if not inputs:
            continue
        message = inputs[0]
        sender = str(message.get("sender_id") or "")
        if not sender or sender == str(event.get_self_id()):
            continue
        if not in_group and sender != speaker:
            continue
        # A multi-speaker batch cannot support a personal impression.
        if any(str(item.get("sender_id") or "") != sender for item in inputs):
            continue
        from .turn_timeline import times

        trigger = {
            "sender_id": sender,
            "same_speaker": sender == speaker,
            **times(refs),
        }
        if owners:
            trigger["role"] = "主人" if sender in owners else "非主人"
        if sender == speaker and len(inputs) == 1:
            body = str(message.get("text") or "")
            trigger["excerpt"] = " ".join(body[:72].split()) + (
                "…" if len(body) > 72 else ""
            )
        candidates.append((row, narration, refs, trigger))
    # Preserve the latest group context and reserve room for this speaker's
    # earlier exchanges even when other participants have since been active.
    if not candidates:
        return []
    selected = [candidates[0]]
    selected.extend(item for item in candidates[1:] if item[3]["same_speaker"])
    return selected[:limit]


async def read_domain_reflections(
    authority,
    event,
    *,
    limit=10,
    query="",
    offset=0,
    max_text_chars=600,
    include_total=True,
    for_dialogue=False,
):
    """Search authorized reflections from the current persona and window.

    Args:
        authority: Host companion transaction and source owner.
        event: Current host event with its selected persona.
        limit: Page size clamped to the inclusive range 1–30.
        query: Whitespace-separated terms matched against complete note text.
        offset: Number of matching notes to skip.
        max_text_chars: Maximum length of each returned note.
        include_total: Count all matches for paginated readers. Context injection
            can request an exact page without the full authorized count.
        for_dialogue: Select a bounded speaker-aware context for an incoming turn.

    Returns:
        The matching page, pagination metadata, and its distinct exact source refs.

    Raises:
        ValueError: The search or pagination arguments are invalid.
    """
    if (
        type(limit) is not int
        or type(offset) is not int
        or offset < 0
        or type(max_text_chars) is not int
        or max_text_chars < 1
        or not isinstance(query, str)
        or (for_dialogue and (include_total or offset or query))
    ):
        raise ValueError("Invalid reflection search arguments")
    limit = max(1, min(limit, 30))
    terms = query.casefold().split()
    domain = authority.domain(event)
    scope = authority.sources._scope(event)
    async with authority.database.get_db() as session:

        async def authorized_matches(scan_limit=None):
            records = await authority._authorized_records(
                session,
                event,
                "reflection",
                limit=scan_limit,
                order_by=(
                    CompanionRevision.created_at.desc(),
                    CompanionRevision.entry_id,
                ),
            )
            if authority.domain(event) != domain:
                return []
            matching = []
            for _head, row, payload, refs in records:
                if for_dialogue and payload.get("mode") == "autonomous":
                    continue
                if (
                    payload.get("scope") != scope
                    or not refs
                    or any(not ref["revision"] for ref in refs)
                ):
                    continue
                narration = payload["text"]
                searchable = narration.casefold()
                if all(term in searchable for term in terms):
                    matching.append((row, narration, refs))
            return matching

        page_end = offset + limit
        matching = await authorized_matches(
            None if include_total else max(16, page_end + 1)
        )
        if not for_dialogue and not include_total and len(matching) <= page_end:
            # Invalid sources or nonmatching reflections can hide older rows.
            matching = await authorized_matches()

        if for_dialogue:
            page = await _dialogue_page(authority, session, event, matching, limit)
            if (
                authority.domain(event) != domain
                or authority.sources._scope(event) != scope
            ):
                page = []
        else:
            page = [(*item, None) for item in matching[offset:page_end]]
        items = [
            {
                "entry_id": row.entry_id,
                "revision": row.revision,
                "time": datetime.fromtimestamp(row.created_at, UTC).isoformat(),
                "text": narration[:max_text_chars],
                "source_refs": refs,
                **({"trigger": trigger} if trigger else {}),
            }
            for row, narration, refs, trigger in page
        ]
    refs = {
        (ref["message_id"], ref["revision"]): ref
        for item in items
        for ref in item["source_refs"]
    }
    return {
        "state": "available",
        "reflections": items,
        "total": len(matching) if include_total else None,
        "offset": offset,
        "has_more": offset + len(items) < len(matching),
        "source_refs": list(refs.values()),
    }


async def read_reflections(database):
    """Read notes for the authenticated local panel and verify their origins.

    Args:
        database: The original companion database.

    Returns:
        Recent current and archived narration, with no raw state or source IDs.
    """
    recent, retained = [], []
    async with database.get_db() as session:
        await session.execute(text("BEGIN"))
        query = (
            select(CompanionRevision)
            .join(
                CompanionHead,
                (CompanionHead.domain == CompanionRevision.domain)
                & (CompanionHead.kind == CompanionRevision.kind)
                & (CompanionHead.entry_id == CompanionRevision.entry_id)
                & (CompanionHead.revision == CompanionRevision.revision),
            )
            .where(CompanionHead.allowed)
        )
        references = func.json_each(CompanionRevision.source_refs).table_valued("value")
        missing_source = (
            select(1)
            .select_from(references)
            .outerjoin(
                SourceHead,
                and_(
                    SourceHead.scope
                    == func.json_extract(CompanionRevision.payload, "$.scope"),
                    SourceHead.source_id
                    == func.json_extract(references.c.value, "$.message_id"),
                    SourceHead.revision
                    == func.json_extract(references.c.value, "$.revision"),
                    SourceHead.allowed,
                    ~SourceHead.conflicted,
                ),
            )
            .where(SourceHead.source_id.is_(None))
            .correlate(CompanionRevision)
            .exists()
        )
        rows = (
            await session.scalars(
                query.where(
                    CompanionHead.kind == "reflection",
                    func.json_array_length(CompanionRevision.source_refs) > 0,
                    ~missing_source,
                )
                .order_by(
                    CompanionRevision.created_at.desc(), CompanionRevision.entry_id
                )
                .limit(30)
            )
        ).all()
        for row in rows:
            from .attribution import projected

            payload = projected(row, json.loads(row.payload))
            recent.append(
                {
                    "text": payload["text"],
                    "time": datetime.fromtimestamp(row.created_at, UTC).isoformat(),
                    "kind": "current",
                    "mode": "autonomous"
                    if payload.get("mode") == "autonomous"
                    else "current",
                }
            )
        scope, scope_id, key = PROACTIVE_STATE_KEY
        planner = await session.scalar(
            select(Preference.value).where(
                Preference.scope == scope,
                Preference.scope_id == scope_id,
                Preference.key == key,
            )
        )
        history = planner.get("history") if isinstance(planner, dict) else None
        if isinstance(history, list):
            for entry in reversed(history[-5:]):
                thought = entry.get("thought") if isinstance(entry, dict) else None
                if isinstance(thought, str) and thought.strip():
                    stamp = entry.get("time")
                    recent.append(
                        {
                            "text": thought.strip(),
                            "time": stamp if isinstance(stamp, str) else "",
                            "kind": "current",
                            "mode": "autonomous",
                        }
                    )
            def _entry_sort_ts(entry):
                raw_stamp = entry.get("time")
                if not isinstance(raw_stamp, str) or not raw_stamp.strip():
                    return float("-inf")
                try:
                    dt = datetime.fromisoformat(raw_stamp.strip().replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    return dt.timestamp()
                except ValueError:
                    return float("-inf")

            recent.sort(key=lambda entry: (_entry_sort_ts(entry), str(entry.get("time") or "")), reverse=True)
        files = (
            await session.scalars(
                query.where(
                    CompanionHead.kind == "legacy_memory_file",
                    func.json_extract(CompanionRevision.payload, "$.name")
                    == "mind_state.json",
                ).order_by(CompanionRevision.created_at.desc())
            )
        ).all()
        for row in files:
            identity = json.loads(row.domain)[1]
            manifest_key = row.domain, "legacy_memory_files", identity
            head = await session.get(CompanionHead, manifest_key)
            if head is None or not head.allowed:
                continue
            manifest = await session.get(
                CompanionRevision, (*manifest_key, head.revision)
            )
            if (
                manifest is None
                or {"id": row.entry_id, "revision": row.revision}
                not in json.loads(manifest.payload)["files"]
            ):
                continue
            file = json.loads(row.payload)
            raw = bytes.fromhex(file["raw_hex"])
            if hashlib.sha256(raw).hexdigest() != file["sha256"]:
                raise ValueError("Retained thought file digest differs")
            archive = json.loads(raw.decode("utf-8-sig"))
            for item in reversed(archive.get("recent_thoughts", [])):
                if not isinstance(item, dict):
                    continue
                narration = next(
                    (
                        item[key].strip()
                        for key in ("thought", "decision_note", "impulse")
                        if isinstance(item.get(key), str)
                        and item[key].strip()
                        and item[key].strip() not in _TECHNICAL_PLACEHOLDERS
                    ),
                    None,
                )
                if narration is not None:
                    stamp = item.get("time") or item.get("planned_at") or ""
                    retained.append(
                        {
                            "text": narration,
                            "time": stamp if isinstance(stamp, str) else "",
                            "kind": "retained",
                            "mode": "autonomous"
                            if item.get("type") == "autonomous_reflection"
                            else "chat",
                        }
                    )
    return {"state": "available", "thoughts": [*recent, *retained[:30]]}
