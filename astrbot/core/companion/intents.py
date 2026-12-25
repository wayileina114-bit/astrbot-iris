"""Durable scoped intention claims; scheduling and model execution remain host-owned."""

import hashlib
import json
import math
import re
import time
import uuid

from sqlalchemy import func, select, text

from astrbot.core.db.po import CompanionHead, CompanionRevision

from .evidence import IntentionGrant, extends_preparation
from .reference_resolver import is_short_response

_ALLOWED_PROPOSAL_FIELDS = frozenset(
    {
        "key",
        "operation",
        "due_at",
        "delay_seconds",
        "reason",
        "source_ids",
        "wake_on_message",
        "intent_id",
        "expected_revision",
    }
)

_HIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "run_token",
        "_retained_thought",
        "_retained_initial_operation",
        "_retained_promoted_only",
        "_configured_action",
        "_derivation",
    }
)


def intention_correction_operations(state):
    """Return the model's correction operations for an existing intention."""
    if state in {"pending", "platform_blocked"}:
        return ("revise", "cancel", "complete")
    if state == "running":
        return ("cancel",)
    return ()


class IntentionFeedbackRejected(ValueError):
    """A rejected model proposal with a reason safe for operational logs."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _short_response_batch(event, prepared, evidence, proposals):
    """Identify definitions whose only new authority is a minimal response.

    Keep independently cited intentions in the same batch. A reply to one
    question cannot choose between several inferred actions on the user's behalf.
    """
    current = evidence.get(prepared.current_id)
    if (
        prepared.execution is not None
        or not current
        or not is_short_response(current.text.strip())
    ):
        return (), None
    context = event.get_extra("_companion_response_sources")
    if context and extends_preparation(prepared, context[0]):
        for item in context[1]:
            evidence.setdefault(item.message_id, item)
    resolution = event.get_extra("_companion_reference_resolution") or {}
    response = resolution.get("short_response") or {}
    target = response.get("bound_target") or {}
    target_id = target.get("source_id")
    candidate = evidence.get(target_id)
    dependent = [
        index
        for index, item in enumerate(proposals)
        if isinstance(item, dict)
        and isinstance(ids := item.get("source_ids"), list)
        and prepared.current_id in ids
        and all(isinstance(sid, str) for sid in ids)
        and all(
            sid in {prepared.current_id, target_id}
            or (sid in evidence and evidence[sid].source_kind == "protocol_accepted")
            for sid in ids
        )
    ]
    if (
        len(dependent) != 1
        or response.get("ambiguous") is not False
        or not candidate
        or candidate.revision != target.get("revision")
        or target.get("in_quotation")
        or not target.get("authorized")
    ):
        return dependent, None
    operation = proposals[dependent[0]].get("operation")
    if response.get("kind") == "dismissal":
        return dependent, candidate if operation == "cancel" else None
    if (
        response.get("authorized_action_count") == 1
        and candidate.source_kind == "protocol_accepted"
        and candidate.sender_id == str(event.get_self_id())
    ):
        if operation == "schedule":
            # This applies only to new jobs supported solely by a brief reply.
            # A topic in an earlier statement is not the question being answered.
            questions = re.split(r"[?？]+", candidate.text.strip().rstrip("?？"))
            if len(questions) != 1:
                return dependent, None
            phrase = re.sub(
                r"[，,]\s*(?:好不好|行不行|好吗|可以吗|好么|行吗|怎么样|好嘛)\s*$",
                "",
                questions[0],
            )
            question = re.split(r"[，,。！!；;\n]", phrase)[-1]
            if re.search(r".+(?:还是|或者|或是).+", question):
                return dependent, None
            reason = proposals[dependent[0]].get("reason")
            if not isinstance(reason, str):
                return dependent, None
            # Strip generic schedule wording before comparing the actual object.
            # Keep single-character names and alphanumeric identifiers intact.
            boilerplate = (
                r"(?:[0-9零〇一二两三四五六七八九十]+[年月日号时点分秒]|\d{1,2}[:：]\d{2})|"
                r"提醒|通知|记得|记住|一下|需要|要不要|帮忙|主人|明天|今天|后天|"
                r"晚上|上午|下午|今晚|明早|早上|到时|[帮把给你我吗呢吧啊呀了嘛]"
            )
            target = re.sub(boilerplate, " ", question.casefold())
            proposal = re.sub(boilerplate, " ", reason.casefold())
            words = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", proposal)
            topics = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", target)
            # A shared prefix may only name a location or an appointment.
            # Require the proposed action itself, not an arbitrary common bigram.
            if (
                not words
                or not topics
                or not (
                    words[-1] in topics
                    or not words[-1].isascii()
                    and (
                        words[-1] in topics[-1]
                        or topics[-1] in words[-1]
                        or len(words[-1]) >= 2
                        and topics[-1].endswith(words[-1][-2:])
                    )
                )
            ):
                return dependent, None
        return dependent, candidate
    return dependent, None


def _thread_binding_matches(payload, refs, domain, owner, persona):
    """Apply the same ownership and origin rules in both private interfaces."""
    if payload.get("origin_kind") != "self_originated":
        return bool(refs)
    return (
        not refs
        and payload.get("creator_domain") == domain
        and payload.get("owner_id") == owner
        and payload.get("persona_id") == persona
        and payload.get("scope_tag") == "self_private"
    )


class IntentionService:
    """Separate an explicit future intention from fee-generating work and its result."""

    def __init__(self, authority):
        self.authority = authority

    async def _append(
        self, session, domain, identity, head, payload, refs, *, kind="intention"
    ):
        """Use one durable revision path for definition, claim, result and recovery.

        Args:
            session: Original host write transaction.
            domain: Runtime-selected account/window/persona.
            identity: Stable local intention ID.
            head: Existing current head, or None for a new definition.
            payload: Validated interpretation and technical lifecycle state.
            refs: Exact actual source revisions.

        Returns:
            The new revision after flush, before the owning transaction commits.
        """
        revision = head.revision + 1 if head else 1
        if head is None:
            head = CompanionHead(
                domain=domain, kind=kind, entry_id=identity, revision=revision
            )
        head.revision = revision
        session.add(head)
        session.add(
            CompanionRevision(
                domain=domain,
                kind=kind,
                entry_id=identity,
                revision=revision,
                payload=json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                ),
                source_refs=json.dumps(refs, separators=(",", ":")),
                created_at=time.time(),
            )
        )
        await session.flush()
        return revision

    async def planning_threads(self, domain, *, now, include_revision=False):
        """Project active plans for a freshly resolved private planning domain."""
        from pydantic_core import from_json

        from .consolidation_schedule import build_domain_event
        from .desk_sources import unique_owner_domain
        from .diary import DiaryRead, _domain_scope, _sources_valid
        from .settings import capability_enabled, configured_flag, memory_scope_enabled
        from .soul.service import resolve_owner_rem_domain, resolve_soul_persona_id

        ctx = self.authority.context
        cfg = ctx.companion_configuration
        mem = cfg.get("memory", {})
        if (
            not domain
            or not capability_enabled(cfg, "memory")
            or not configured_flag(mem, "memory_tools", "enable_note_tools")
        ):
            return []
        persona = resolve_soul_persona_id(ctx)
        # Use the same live account proof as life._owner_private_context.
        # The first personal plan may predate the first diary and reflection.
        live = unique_owner_domain(ctx, persona)

        def live_current():
            return unique_owner_domain(
                ctx, persona
            ) == domain and ctx.companion.journal.is_diary_owner(
                build_domain_event(ctx, domain)
            )

        if live:
            if live != domain or not live_current():
                return []
        elif await resolve_owner_rem_domain(ctx, persona_id=persona) != domain:
            return []
        parts = json.loads(domain)
        out = []
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN"))
            if not await memory_scope_enabled(
                session, None, mem, "recall", origin=("private", parts[5])
            ):
                return []
            stmt = (
                select(CompanionRevision)
                .join(
                    CompanionHead,
                    (CompanionRevision.domain == CompanionHead.domain)
                    & (CompanionRevision.entry_id == CompanionHead.entry_id)
                    & (CompanionRevision.revision == CompanionHead.revision)
                    & (CompanionRevision.kind == CompanionHead.kind),
                )
                .where(
                    CompanionHead.domain == domain,
                    CompanionHead.kind == "personal_thread",
                    CompanionHead.allowed,
                    CompanionRevision.created_at <= now,
                )
                .where(
                    func.json_extract(CompanionRevision.payload, "$.state").in_(
                        ["active", "paused"] if include_revision else ["active"]
                    ),
                    func.coalesce(
                        func.json_extract(CompanionRevision.payload, "$.target_start"),
                        0,
                    )
                    <= now,
                    func.coalesce(
                        func.json_extract(CompanionRevision.payload, "$.target_end"),
                        253402300800,
                    )
                    > now,
                )
                .order_by(
                    (
                        func.json_extract(CompanionRevision.payload, "$.state")
                        == "active"
                    ).desc(),
                    func.json_extract(CompanionRevision.payload, "$.target_end")
                    .asc()
                    .nullslast(),
                    CompanionRevision.created_at.desc(),
                    CompanionRevision.entry_id,
                )
            )
            # Bound decoding and source validation, but continue past invalid pages.
            offset = 0
            while len(out) < 4:
                read = DiaryRead()
                batch = (await session.scalars(stmt.offset(offset).limit(32))).all()
                offset += len(batch)
                candidates = []
                ids = set()
                for row in batch:
                    payload = json.loads(row.payload)
                    # Refs are arrays of string pairs. Use the installed Rust parser
                    # without caching private values. Keep the legacy JSON fallback.
                    try:
                        refs = from_json(
                            row.source_refs, cache_strings=False, allow_inf_nan=False
                        )
                    except (ValueError, TypeError):
                        refs = json.loads(row.source_refs)
                    candidates.append((row, payload, refs))
                    if (
                        isinstance(refs, list)
                        and payload.get("origin_kind") != "self_originated"
                    ):
                        ids.update(
                            r["message_id"]
                            for r in refs
                            if isinstance(r, dict)
                            and isinstance(r.get("message_id"), str)
                        )
                # Reuse the diary validator's batch within this page and transaction.
                if ids:
                    await read.prime_refs(
                        session,
                        _domain_scope(domain),
                        [{"message_id": sid} for sid in ids],
                    )
                for row, payload, refs in candidates:
                    if not _thread_binding_matches(
                        payload, refs, domain, parts[5], persona
                    ):
                        continue
                    if refs and not await _sources_valid(
                        session, domain, refs, payload, context=ctx, read=read
                    ):
                        continue
                    out.append(
                        {"text": payload["text"], "scope_tag": payload["scope_tag"]}
                    )
                    if include_revision:
                        out[-1]["_thread_ref"] = (row.entry_id, row.revision)
                        out[-1]["_details"] = {
                            "identity": row.entry_id,
                            "revision": row.revision,
                            **{
                                k: payload[k]
                                for k in (
                                    "created_at",
                                    "target_start",
                                    "target_end",
                                    "origin_kind",
                                    "state",
                                )
                                if k in payload
                            },
                        }
                    if len(out) == 4:
                        break
                if len(batch) < 32:
                    break
        return (
            out
            if cfg is ctx.companion_configuration
            and persona == resolve_soul_persona_id(ctx)
            and (
                live_current()
                if live
                else await resolve_owner_rem_domain(ctx, persona_id=persona) == domain
            )
            else []
        )

    async def apply_life_thread(self, domain, shown, options, current):
        """Apply one local choice against the exact private snapshot, never a QQ wake."""
        from .consolidation_schedule import build_domain_event
        from .desk_sources import unique_owner_domain
        from .diary import _sources_valid
        from .settings import capability_enabled, configured_flag, memory_scope_enabled
        from .soul.service import resolve_soul_persona_id

        ctx = self.authority.context
        cfg = ctx.companion_configuration
        mem = cfg.get("memory", {})
        parts = json.loads(domain)

        def authorized():
            return (
                current()
                and cfg is ctx.companion_configuration
                and capability_enabled(cfg, "memory")
                and configured_flag(mem, "memory_tools", "enable_note_tools")
                and resolve_soul_persona_id(ctx) == parts[3]
                and unique_owner_domain(ctx, parts[3]) == domain
                and ctx.companion.journal.is_diary_owner(
                    build_domain_event(ctx, domain)
                )
            )

        if (
            not authorized()
            or not isinstance(options, dict)
            or options.keys()
            - {
                "action",
                "identity",
                "revision",
                "text",
                "target_start",
                "target_end",
                "clear_window",
            }
        ):
            return False
        action = options.get("action")
        body = options.get("text", "")
        identity = options.get("identity")
        version = options.get("revision")
        start, end = options.get("target_start"), options.get("target_end")
        clear = options.get("clear_window", False)
        if not isinstance(body, str) or len(body) > 180 or not isinstance(action, str):
            return False
        try:
            self._validate_window(action, start, end, clear)
        except ValueError:
            return False
        kind = "personal_thread"
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            for feature in ("capture", "recall"):
                if not await memory_scope_enabled(
                    session, None, mem, feature, origin=("private", parts[5])
                ):
                    return False
            if action == "create":
                if not body.strip() or identity is not None or version is not None:
                    return False
                identity = uuid.uuid4().hex
                head = None
                refs = []
                payload = {
                    "state": "active",
                    "scope_tag": "self_private",
                    "origin_kind": "self_originated",
                    "creator_domain": domain,
                    "owner_id": parts[5],
                    "persona_id": parts[3],
                    "created_at": time.time(),
                    "text": body.strip(),
                }
            else:
                if type(version) is not int or not any(
                    x["_thread_ref"] == (identity, version) for x in shown
                ):
                    return False
                head = await session.get(CompanionHead, (domain, kind, identity))
                if not head or not head.allowed or head.revision != version:
                    return False
                row = await session.get(
                    CompanionRevision, (domain, kind, identity, version)
                )
                if row is None:
                    return False
                payload = json.loads(row.payload)
                refs = json.loads(row.source_refs)
                if not _thread_binding_matches(
                    payload, refs, domain, parts[5], parts[3]
                ):
                    return False
                if refs and not await _sources_valid(
                    session, domain, refs, payload, context=ctx
                ):
                    return False
                try:
                    self._transition(payload, action, body, start is not None or clear)
                except ValueError:
                    return False
            if clear:
                payload.pop("target_start", None)
                payload.pop("target_end", None)
            elif start is not None:
                payload.update(target_start=start, target_end=end)
            await self._append(
                session, domain, identity, head, payload, refs, kind=kind
            )
            if not authorized():
                return False
            await session.commit()
            return True

    @staticmethod
    def _validate_window(action, start, end, clear):
        window = start is not None or end is not None
        if (
            type(clear) is not bool
            or (clear and (action != "update" or window))
            or (
                window
                and (
                    action not in ("create", "update")
                    or type(start) is not int
                    or type(end) is not int
                    or not 0 <= start < end <= 253402300799
                )
            )
        ):
            raise ValueError("Invalid plan window")

    @staticmethod
    def _transition(payload, action, body, window_change):
        states = {
            "update": "active",
            "pause": "paused",
            "resume": "active",
            "complete": "completed",
            "changed_mind": "changed_mind",
            "drop": "dropped",
        }
        if (
            payload["state"] not in {"active", "paused"}
            or action not in states
            or (action == "update" and not (body.strip() or window_change))
        ):
            raise ValueError("Invalid thread transition")
        payload["state"] = states[action]
        if body.strip():
            payload["text"] = body.strip()

    async def personal_thread(
        self,
        event,
        prepared,
        *,
        action,
        identity="",
        revision=None,
        text="",
        scope_tag=None,
        target_start=None,
        target_end=None,
        clear_window=False,
        origin_kind=None,
        offset=0,
    ):
        """Read or change a private plan without granting a scheduled wake."""
        from .settings import capability_enabled, configured_flag
        from .soul.service import verified_owner_turn_domain

        def authorized():
            ctx = self.authority.context
            config = ctx.companion_configuration
            return (
                prepared.execution is None
                and capability_enabled(config, "memory")
                and configured_flag(
                    config.get("memory", {}), "memory_tools", "enable_note_tools"
                )
                and verified_owner_turn_domain(
                    ctx, persona_id=event.get_extra("_trace_persona_id"), event=event
                )
                == prepared.domain
                and ctx.companion_hooks is event.get_extra("_companion_hook_owner")
                and ctx.companion_hooks.active
            )

        if not authorized() or not isinstance(text, str) or len(text) > 180:
            raise ValueError("Invalid personal thread context")
        if origin_kind is not None and (
            action != "create"
            or origin_kind not in ("turn_rooted", "self_originated")
            or (
                origin_kind == "self_originated"
                and scope_tag not in (None, "self_private")
            )
        ):
            raise ValueError("Invalid thread origin")
        kind = "personal_thread"
        listing = action in {"list", "paused"}
        window = target_start is not None or target_end is not None
        if (
            scope_tag not in (None, "self_private", "owner_shared_context")
            or type(offset) is not int
            or offset < 0
            or (offset and not listing)
        ):
            raise ValueError("Invalid plan scope or offset")
        self._validate_window(action, target_start, target_end, clear_window)
        async with self.authority._feedback_transaction(
            event, prepared, [], read_only=listing, check_all_sources=True
        ) as (session, evidence):
            if action != "create":
                if not listing and (not identity or type(revision) is not int):
                    raise ValueError("Missing thread revision")
                if not isinstance(identity, str):
                    raise ValueError("Invalid plan identity")
                if not listing:
                    rows = await self.authority._authorized_records(
                        session, event, kind, entry_id=identity
                    )
            if listing:
                filters = [
                    CompanionHead.domain == prepared.domain,
                    CompanionHead.kind == kind,
                    CompanionHead.allowed,
                    func.json_extract(CompanionRevision.payload, "$.state")
                    == ("paused" if action == "paused" else "active"),
                ]
                if identity:
                    filters.append(CompanionHead.entry_id == identity)
                if scope_tag:
                    filters.append(
                        func.json_extract(CompanionRevision.payload, "$.scope_tag")
                        == scope_tag
                    )
                stmt = (
                    select(CompanionHead.entry_id)
                    .join(
                        CompanionRevision,
                        (CompanionRevision.domain == CompanionHead.domain)
                        & (CompanionRevision.kind == CompanionHead.kind)
                        & (CompanionRevision.entry_id == CompanionHead.entry_id)
                        & (CompanionRevision.revision == CompanionHead.revision),
                    )
                    .where(*filters)
                    .order_by(
                        CompanionRevision.created_at.desc(), CompanionRevision.entry_id
                    )
                )
                items = []
                scan = 0
                next_offset = offset + 4
                while len(items) < 5:
                    keys = (await session.scalars(stmt.offset(scan).limit(32))).all()
                    if not keys:
                        break
                    scan += len(keys)
                    rows = await self.authority._authorized_records(
                        session,
                        event,
                        kind,
                        entry_ids=keys,
                        order_by=(
                            CompanionRevision.created_at.desc(),
                            CompanionRevision.entry_id,
                        ),
                    )
                    for h, _, p, sources in rows:
                        if not _thread_binding_matches(
                            p,
                            sources,
                            prepared.domain,
                            str(event.get_sender_id()),
                            event.get_extra("_trace_persona_id"),
                        ):
                            continue
                        if offset:
                            offset -= 1
                            continue
                        items.append(
                            {
                                "memory_id": h.entry_id,
                                "identity": h.entry_id,
                                "origin_kind": p.get("origin_kind", "turn_rooted"),
                                "revision": h.revision,
                                "state": p["state"],
                                "scope_tag": p["scope_tag"],
                                **{
                                    k: p[k]
                                    for k in (
                                        "created_at",
                                        "target_start",
                                        "target_end",
                                    )
                                    if k in p
                                },
                                "text": p["text"],
                            }
                        )
                        if len(items) == 5:
                            break
                    if len(keys) < 32:
                        break
                if not authorized():
                    raise ValueError("Thread owner changed")
                return {
                    "items": items[:4],
                    **({"next_offset": next_offset} if len(items) > 4 else {}),
                }
            if action == "create":
                if not text.strip() or identity or revision is not None:
                    raise ValueError("Invalid new thread")
                identity = uuid.uuid4().hex
                head = None
                payload = {
                    "state": "active",
                    "scope_tag": scope_tag or "self_private",
                    "origin_kind": origin_kind or "turn_rooted",
                    "creator_domain": prepared.domain,
                    "owner_id": str(event.get_sender_id()),
                    "persona_id": event.get_extra("_trace_persona_id"),
                    "created_at": time.time(),
                    "text": text.strip(),
                }
                refs = []
            else:
                if len(rows) != 1 or scope_tag is not None:
                    raise ValueError("Unavailable thread")
                head, _, payload, refs = rows[0]
                if head.revision != revision or not _thread_binding_matches(
                    payload,
                    refs,
                    prepared.domain,
                    str(event.get_sender_id()),
                    event.get_extra("_trace_persona_id"),
                ):
                    raise ValueError("Stale thread revision")
                self._transition(payload, action, text, window or clear_window)
            if window:
                payload.update(target_start=target_start, target_end=target_end)
            elif clear_window:
                payload.pop("target_start", None)
                payload.pop("target_end", None)
            seen = {(r["message_id"], r["revision"]) for r in refs}
            for src in (
                ()
                if payload.get("origin_kind") == "self_originated"
                else evidence.values()
            ):
                if (src.message_id, src.revision) not in seen:
                    refs.append(
                        {"message_id": src.message_id, "revision": src.revision}
                    )
            version = await self._append(
                session, prepared.domain, identity, head, payload, refs, kind=kind
            )
            if not authorized():
                raise ValueError("Thread owner changed")
            return {
                "id": identity,
                "identity": identity,
                "revision": version,
                "state": payload["state"],
            }

    async def schedule(self, event, prepared, proposals):
        """Commit explicit optional future intentions without starting a model call.

        Args:
            event: Actual current host event and selected persona.
            prepared: Immutable input sources made available in that generation.
            proposals: Schedule, revise or cancel definitions from the same response.

        Returns:
            Durable definition receipts after the whole batch commits.

        Raises:
            ValueError: Identity, timing, source access or expected revision is invalid.
        """
        domain = self.authority.domain(event)
        results = []
        async with self.authority._feedback_transaction(event, prepared, proposals) as (
            session,
            evidence,
        ):
            retained = getattr(self.authority.context, "companion_retained_state", None)
            configured_owner = getattr(
                self.authority.context, "companion_configured_actions", None
            )
            configured_grant = event.get_extra("_companion_configured_action")
            configured_route = None
            if (
                configured_owner is not None
                and configured_grant is not None
                and configured_owner.is_current(event, configured_grant)
            ):
                _f, _i, _b, scope_kind, _t = json.loads(configured_grant.scope)
                configured_route = {
                    "namespace": configured_grant.namespace,
                    "group_id": event.get_group_id()
                    if scope_kind == "GroupMessage"
                    else "",
                    "target_id": configured_grant.target_id,
                }
            running_origin = None
            if prepared.execution is not None:
                exec_head = await session.get(
                    CompanionHead, (domain, "intention", prepared.execution.intent_id)
                )
                exec_record = (
                    await session.get(
                        CompanionRevision,
                        (
                            domain,
                            "intention",
                            prepared.execution.intent_id,
                            exec_head.revision,
                        ),
                    )
                    if exec_head is not None
                    else None
                )
                if exec_record is not None:
                    running_origin = json.loads(exec_record.payload).get(
                        "_retained_thought"
                    )
            checked_retained = []
            dependent, bound = _short_response_batch(
                event, prepared, evidence, proposals
            )
            withheld = 0
            for index, item in enumerate(proposals):
                if not isinstance(item, dict) or set(item) - _ALLOWED_PROPOSAL_FIELDS:
                    raise IntentionFeedbackRejected(
                        "unknown_fields", "Unknown intention fields"
                    )
                key, operation, due, delay = (
                    item.get("key"),
                    item.get("operation"),
                    item.get("due_at"),
                    item.get("delay_seconds"),
                )
                reason, identifiers, wake = (
                    item.get("reason"),
                    item.get("source_ids"),
                    item.get("wake_on_message", True),
                )
                if due is not None and delay is not None:
                    raise IntentionFeedbackRejected(
                        "conflicting_timing",
                        "Intention timing cannot specify both due_at and delay_seconds",
                    )
                if delay is not None:
                    if (
                        type(delay) not in {int, float}
                        or not math.isfinite(delay)
                        or delay <= 0
                    ):
                        raise IntentionFeedbackRejected(
                            "invalid_delay",
                            "Invalid intention definition or unprepared source",
                        )
                    due = time.time() + float(delay)
                if (
                    not isinstance(key, str)
                    or not key.strip()
                    or operation not in {"schedule", "revise", "cancel", "complete"}
                    or (
                        due is not None
                        and (
                            type(due) not in {int, float}
                            or not math.isfinite(due)
                            or due <= 0
                        )
                    )
                    or not isinstance(reason, str)
                    or not reason.strip()
                    or type(wake) is not bool
                ):
                    raise IntentionFeedbackRejected(
                        "invalid_definition",
                        "Invalid intention definition or unprepared source",
                    )
                if due is not None:
                    due = float(due)
                if (
                    not isinstance(identifiers, list)
                    or not identifiers
                    or any(
                        not isinstance(sid, str) or sid not in evidence
                        for sid in identifiers
                    )
                ):
                    raise IntentionFeedbackRejected(
                        "unprepared_source",
                        "Invalid intention definition or unprepared source",
                    )
                if index in dependent:
                    if bound is None:
                        withheld += 1
                        continue
                    identifiers = [*identifiers, bound.message_id]
                refs = []
                for sid in dict.fromkeys(identifiers):
                    prepared_source = evidence[sid]
                    source = await self.authority.sources.read_in_session(
                        session,
                        event,
                        prepared_source.message_id,
                        revision=prepared_source.revision,
                    )
                    if source.get("state") != "available":
                        raise IntentionFeedbackRejected(
                            "source_unavailable",
                            "Intention source is no longer available",
                        )
                    refs.append(
                        {
                            "message_id": prepared_source.message_id,
                            "revision": prepared_source.revision,
                        }
                    )
                if operation == "schedule":
                    identity = (
                        "intent_"
                        + hashlib.sha256(
                            json.dumps(
                                [domain, prepared.current_id, key], ensure_ascii=False
                            ).encode()
                        ).hexdigest()[:48]
                    )
                else:
                    identity = item.get("intent_id")
                    if not isinstance(identity, str) or not identity:
                        raise IntentionFeedbackRejected(
                            "missing_intent_id",
                            "An intention correction requires its actual ID",
                        )
                head = await session.get(CompanionHead, (domain, "intention", identity))
                record = (
                    await session.get(
                        CompanionRevision,
                        (domain, "intention", identity, head.revision),
                    )
                    if head
                    else None
                )
                old = json.loads(record.payload) if record else {}
                if index in dependent and operation != "schedule":
                    related = {bound.message_id, *bound.reply_to}
                    previous = json.loads(record.source_refs) if record else ()
                    if old.get("origin_id") not in related and not any(
                        ref.get("message_id") in related for ref in previous
                    ):
                        withheld += 1
                        continue
                retained_origin = old.get("_retained_thought")
                first_retained = (
                    operation != "schedule"
                    and type(item.get("expected_revision")) is int
                    and item.get("expected_revision") == 0
                )
                if first_retained and head is None and retained is not None:
                    retained_origin = await retained.initial_decision(
                        session, event, prepared, identity, key
                    )
                if (
                    operation == "schedule"
                    and head is None
                    and retained_origin is None
                    and running_origin is not None
                ):
                    retained_origin = running_origin
                if retained_origin is not None and (
                    retained is None
                    or not await retained.decision_available(
                        session, event, retained_origin
                    )
                ):
                    raise ValueError("Retained thought source changed")
                if retained_origin is not None:
                    checked_retained.append(retained_origin)
                definition = {
                    "key": key,
                    "due_at": due,
                    "reason": reason,
                    "wake_on_message": wake,
                    "origin_id": prepared.current_id,
                    "origin_umo": str(event.unified_msg_origin),
                    "origin_actor_id": event.get_sender_id(),
                }
                if operation == "schedule" and head:
                    if (
                        old.get("definition_revision") != 1
                        or any(
                            old.get(name) != value for name, value in definition.items()
                        )
                        or old.get("_configured_action") != configured_route
                        or json.loads(record.source_refs) != refs
                    ):
                        raise IntentionFeedbackRejected(
                            "conflicting_definition",
                            "Intention identity has conflicting definitions",
                        )
                    results.append(
                        {
                            "state": "duplicate",
                            "intent_id": identity,
                            "revision": head.revision,
                        }
                    )
                    continue
                if operation != "schedule":
                    if (
                        first_retained
                        and head is not None
                        and old.get("_retained_initial_operation") == operation
                        and head.revision == 1
                        and all(
                            old.get(name) == value for name, value in definition.items()
                        )
                        and json.loads(record.source_refs) == refs
                    ):
                        results.append(
                            {
                                "state": "duplicate",
                                "intent_id": identity,
                                "revision": head.revision,
                            }
                        )
                        continue
                    if (
                        (head is None and retained_origin is None)
                        or (
                            head is not None
                            and (not head.allowed or old.get("key") != key)
                        )
                        or type(item.get("expected_revision")) is not int
                        or item["expected_revision"] != (head.revision if head else 0)
                    ):
                        raise IntentionFeedbackRejected(
                            "stale_definition",
                            "Intention correction is stale or already executing",
                        )
                    if head is not None and operation not in intention_correction_operations(
                        old.get("state")
                    ):
                        raise IntentionFeedbackRejected(
                            "operation_not_allowed",
                            "Intention correction is stale or already executing",
                        )
                payload = {
                    **definition,
                    "state": "cancelled"
                    if operation == "cancel"
                    else "completed"
                    if operation == "complete"
                    else "pending",
                    "definition_revision": old.get("definition_revision", 0) + 1,
                    "run_token": None,
                    **(
                        {
                            "_retained_thought": retained_origin,
                            "_retained_initial_operation": old.get(
                                "_retained_initial_operation", operation
                            ),
                            **(
                                {
                                    "retained_reflection_id": retained_origin[
                                        "reflection_id"
                                    ]
                                }
                                if operation != "schedule"
                                or "retained_reflection_id" in old
                                else {}
                            ),
                        }
                        if retained_origin is not None
                        else {}
                    ),
                    **(
                        {"_configured_action": configured_route}
                        if configured_route is not None
                        else {}
                    ),
                }
                revision = await self._append(
                    session, domain, identity, head, payload, refs
                )
                results.append(
                    {"state": "committed", "intent_id": identity, "revision": revision}
                )
            if withheld:
                if not results:
                    raise IntentionFeedbackRejected(
                        "unbound_short_response",
                        "A brief reply does not identify the proposed actions",
                    )
                event.set_extra("_companion_withheld_intentions", withheld)
            for origin in checked_retained:
                if not await retained.decision_available(session, event, origin):
                    raise ValueError("Retained thought source changed before commit")
        return results

    async def promote_retained(
        self, event, *, intent_id, key, due_at, reason, provenance
    ):
        """Materialize one untouched active retained commitment without running models.

        Args:
            event: Actual configured-action event owning the target window.
            intent_id: Deterministic native intention ID matching retained projection.
            key: Deterministic native key matching retained projection.
            due_at: Positive finite Unix timestamp from the original commitment.
            reason: Retained commitment description.
            provenance: Verified retained binding and reflection provenance.

        Returns:
            Committed or duplicate native intention receipt.
        """
        retained = getattr(self.authority.context, "companion_retained_state", None)
        configured = getattr(
            self.authority.context, "companion_configured_actions", None
        )
        grant = event.get_extra("_companion_configured_action")
        if (
            retained is None
            or configured is None
            or grant is None
            or not configured.is_current(event, grant)
            or not isinstance(intent_id, str)
            or not intent_id
            or not isinstance(key, str)
            or not key.strip()
            or type(due_at) not in {int, float}
            or not math.isfinite(due_at)
            or due_at <= 0
            or not isinstance(reason, str)
            or not reason.strip()
            or not isinstance(provenance, dict)
            or not isinstance(provenance.get("reflection_id"), str)
            or not provenance["reflection_id"]
        ):
            raise ValueError("Invalid retained commitment promotion")
        domain = self.authority.domain(event)
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            if not await retained.decision_available(
                session, event, provenance
            ) or not configured.is_current(event, grant):
                raise ValueError("Retained commitment source is unavailable")
            source = await self.authority.sources.read_in_session(
                session, event, grant.source_id
            )
            if source.get("state") != "available":
                raise ValueError("Configured promotion source is unavailable")
            head = await session.get(CompanionHead, (domain, "intention", intent_id))
            if head is not None:
                record = await session.get(
                    CompanionRevision, (domain, "intention", intent_id, head.revision)
                )
                existing = json.loads(record.payload) if record is not None else {}
                prior_origin = existing.get("_retained_thought")
                if (
                    not head.allowed
                    or not isinstance(prior_origin, dict)
                    or prior_origin.get("reflection_id") != provenance["reflection_id"]
                ):
                    raise ValueError("Retained commitment identity conflict")
                if (
                    not existing.get("_retained_promoted_only")
                    or existing.get("state") != "pending"
                    or (
                        existing.get("due_at") == float(due_at)
                        and existing.get("reason") == reason
                        and prior_origin == provenance
                    )
                ):
                    return {
                        "state": "duplicate",
                        "intent_id": intent_id,
                        "revision": head.revision,
                    }
                updated = {
                    **existing,
                    "due_at": float(due_at),
                    "reason": reason,
                    "definition_revision": existing.get("definition_revision", 0)
                    + (1 if existing.get("due_at") != float(due_at) else 0),
                    "retained_reflection_id": provenance["reflection_id"],
                    "_retained_thought": provenance,
                    "_retained_promoted_only": True,
                }
                refs = [{"message_id": grant.source_id, "revision": source["revision"]}]
                revision = await self._append(
                    session, domain, intent_id, head, updated, refs
                )
                if not await retained.decision_available(
                    session, event, provenance
                ) or not configured.is_current(event, grant):
                    raise ValueError("Retained commitment source changed before commit")
                await session.commit()
                return {
                    "state": "committed",
                    "intent_id": intent_id,
                    "revision": revision,
                }
            _family, _instance, _bot, kind, _target = json.loads(grant.scope)
            payload = {
                "key": key,
                "due_at": float(due_at),
                "reason": reason,
                "wake_on_message": False,
                "origin_id": grant.source_id,
                "origin_umo": str(event.unified_msg_origin),
                "origin_actor_id": event.get_sender_id(),
                "state": "pending",
                "definition_revision": 1,
                "run_token": None,
                "_retained_thought": provenance,
                "_retained_initial_operation": "promote",
                "_retained_promoted_only": True,
                "retained_reflection_id": provenance["reflection_id"],
                "_configured_action": {
                    "namespace": grant.namespace,
                    "group_id": event.get_group_id() if kind == "GroupMessage" else "",
                    "target_id": grant.target_id,
                },
            }
            refs = [{"message_id": grant.source_id, "revision": source["revision"]}]
            revision = await self._append(
                session, domain, intent_id, None, payload, refs
            )
            if not await retained.decision_available(
                session, event, provenance
            ) or not configured.is_current(event, grant):
                raise ValueError("Retained commitment source changed before commit")
            await session.commit()
        return {"state": "committed", "intent_id": intent_id, "revision": revision}

    async def pending(self, event):
        """Read current authorized pending, running or uncertain intentions.

        Args:
            event: Actual host-selected persona and physical window.

        Returns:
            Scoped intentions with public audit IDs, excluding execution grant tokens.
        """
        async with self.authority.database.get_db() as session:
            result = []
            for (
                head,
                _record,
                payload,
                refs,
            ) in await self.authority._authorized_records(session, event, "intention"):
                if payload["state"] not in {
                    "pending",
                    "platform_blocked",
                    "running",
                    "unknown",
                    "delivery_blocked",
                }:
                    continue
                result.append(
                    {
                        "intent_id": head.entry_id,
                        "revision": head.revision,
                        **{
                            key: value
                            for key, value in payload.items()
                            if key not in _HIDDEN_PAYLOAD_KEYS
                        },
                        "source_refs": refs,
                    }
                )
            return sorted(
                result,
                key=lambda item: (
                    item["due_at"] is None,
                    item["due_at"] or 0,
                    item["intent_id"],
                ),
            )

    async def wake_on_message(self, event, prepared):
        """Consume opted-in waits in the ordinary request, without a second model run.

        Args:
            event: Actual incoming message in the current account/window/persona.
            prepared: Frozen current-source authority for this normal generation.

        Returns:
            Current-message wake evidence, repeatable for the same exact source.
            A wake transition does not claim delivery or successful execution.
        """
        raw_message = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if (
            prepared.execution is not None
            or not isinstance(raw_message, dict)
            or raw_message.get("post_type") != "message"
        ):
            return []
        domain = self.authority.domain(event)
        async with self.authority._feedback_transaction(
            event, prepared, [], read_only=True
        ) as (session, evidence):
            current = evidence[prepared.current_id]
            payload_col = CompanionRevision.payload
            state_col = func.json_extract(payload_col, "$.state")
            candidate = await session.scalar(
                select(CompanionHead.entry_id)
                .join(
                    CompanionRevision,
                    (CompanionRevision.domain == CompanionHead.domain)
                    & (CompanionRevision.kind == CompanionHead.kind)
                    & (CompanionRevision.entry_id == CompanionHead.entry_id)
                    & (CompanionRevision.revision == CompanionHead.revision),
                )
                .where(
                    CompanionHead.domain == domain,
                    CompanionHead.kind == "intention",
                    CompanionHead.allowed,
                    (
                        (state_col == "pending")
                        & (func.json_extract(payload_col, "$.wake_on_message") == 1)
                        & (
                            func.json_extract(payload_col, "$.origin_id")
                            != current.message_id
                        )
                    )
                    | (
                        (state_col == "message_woken")
                        & (
                            func.json_extract(payload_col, "$.wake_source_id")
                            == current.message_id
                        )
                        & (
                            func.json_extract(payload_col, "$.wake_source_revision")
                            == current.revision
                        )
                    ),
                )
                .limit(1)
            )
            if candidate is None:
                return []
        # An eligible wake or replay still uses the original serialized transition.
        result = []
        async with self.authority._feedback_transaction(event, prepared, []) as (
            session,
            evidence,
        ):
            current = evidence[prepared.current_id]
            rows = await self.authority._authorized_records(session, event, "intention")
            for head, _record, payload, refs in rows:
                if (
                    payload["state"] == "pending"
                    and payload["wake_on_message"]
                    and payload["origin_id"] != current.message_id
                ):
                    payload = {
                        **payload,
                        "state": "message_woken",
                        "wake_source_id": current.message_id,
                        "wake_source_revision": current.revision,
                    }
                    refs = [
                        *refs,
                        {
                            "message_id": current.message_id,
                            "revision": current.revision,
                        },
                    ]
                    await self._append(
                        session, domain, head.entry_id, head, payload, refs
                    )
                if (
                    payload["state"] == "message_woken"
                    and payload["wake_source_id"] == current.message_id
                    and payload["wake_source_revision"] == current.revision
                ):
                    result.append(
                        {
                            "intent_id": head.entry_id,
                            "revision": head.revision,
                            **{
                                key: value
                                for key, value in payload.items()
                                if key not in _HIDDEN_PAYLOAD_KEYS
                            },
                            "source_refs": refs,
                        }
                    )
        return sorted(
            result,
            key=lambda item: (
                item["due_at"] is None,
                item["due_at"] or 0,
                item["intent_id"],
            ),
        )

    async def claim(self, event, identity, *, now=None, definition_revision=None):
        """Durably claim a due authorized intention before any possible paid work.

        Args:
            event: Trusted target account, physical window and current persona.
            identity: An actual scheduled intention ID.
            now: Optional controlled clock for deterministic offline replay.
            definition_revision: Expected scheduled definition, supplied by the original host job.

        Returns:
            One immutable execution grant, or None for ineligible/withdrawn work.

        Raises:
            ValueError: The clock or local identity is invalid.
        """
        domain = self.authority.domain(event)
        now = time.time() if now is None else now
        if (
            not isinstance(identity, str)
            or not identity
            or type(now) not in {int, float}
            or not math.isfinite(now)
        ):
            raise ValueError("Invalid due intention claim")
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            head = await session.get(CompanionHead, (domain, "intention", identity))
            if head is None or not head.allowed:
                return None
            record = await session.get(
                CompanionRevision, (domain, "intention", identity, head.revision)
            )
            payload, refs = json.loads(record.payload), json.loads(record.source_refs)
            if definition_revision is not None and (
                type(definition_revision) is not int
                or definition_revision != payload["definition_revision"]
            ):
                return None
            if (
                payload["state"] != "pending"
                or payload["due_at"] is None
                or payload["due_at"] > now
            ):
                return None
            authorized = await self.authority._interpretation_dependencies_available(
                session, event, payload
            )
            for ref in refs:
                source = await self.authority.sources.read_in_session(
                    session, event, ref["message_id"], revision=ref["revision"]
                )
                if source.get("state") != "available":
                    authorized = False
                    break
            payload["state"] = "running" if authorized else "source_unavailable"
            payload["run_token"] = uuid.uuid4().hex if authorized else None
            await self._append(session, domain, identity, head, payload, refs)
            await session.commit()
            if not authorized:
                return None
        return IntentionGrant(
            domain,
            identity,
            payload["definition_revision"],
            payload["run_token"],
            tuple((ref["message_id"], ref["revision"]) for ref in refs),
            payload["due_at"],
            payload["reason"],
        )

    async def finish(self, event, grant, state):
        """Record only an actual owned execution result, without replaying it.

        Args:
            event: Actual host event matching the claimed domain.
            grant: Immutable claim returned by ``claim()``.
            state: Final execution state for this run token.

        Returns:
            A committed, duplicate or stale result receipt.

        Raises:
            ValueError: Grant, domain or final state is invalid.
        """
        domain = self.authority.domain(event)
        if (
            not isinstance(grant, IntentionGrant)
            or grant.domain != domain
            or state not in {"completed", "failed", "unknown", "delivery_blocked"}
        ):
            raise ValueError("Invalid actual intention execution grant")
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            head = await session.get(
                CompanionHead, (domain, "intention", grant.intent_id)
            )
            if head is None or not head.allowed:
                return {"state": "stale", "intent_id": grant.intent_id}
            record = await session.get(
                CompanionRevision, (domain, "intention", grant.intent_id, head.revision)
            )
            if record is None:
                return {"state": "stale", "intent_id": grant.intent_id}
            payload = json.loads(record.payload)
            refs = json.loads(record.source_refs)
            if (
                payload.get("run_token") != grant.run_token
                or payload.get("definition_revision") != grant.definition_revision
            ):
                return {
                    "state": "stale",
                    "intent_id": grant.intent_id,
                    "revision": head.revision,
                }
            if payload.get("state") == state:
                return {
                    "state": "duplicate",
                    "intent_id": grant.intent_id,
                    "revision": head.revision,
                }
            if payload.get("state") != "running":
                return {
                    "state": "stale",
                    "intent_id": grant.intent_id,
                    "revision": head.revision,
                }
            payload["state"] = state
            revision = await self._append(
                session, domain, grant.intent_id, head, payload, refs
            )
            await session.commit()
        return {
            "state": "committed",
            "intent_id": grant.intent_id,
            "revision": revision,
        }

    async def recover(self):
        """Transition orphaned running intentions to unknown without replaying them."""
        recovered = 0
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            heads = (
                (
                    await session.execute(
                        select(CompanionHead).where(CompanionHead.kind == "intention")
                    )
                )
                .scalars()
                .all()
            )
            for head in heads:
                if not head.allowed:
                    continue
                record = await session.get(
                    CompanionRevision,
                    (head.domain, "intention", head.entry_id, head.revision),
                )
                if record is None:
                    continue
                payload = json.loads(record.payload)
                if payload.get("state") != "running":
                    continue
                payload["state"] = "unknown"
                payload["run_token"] = None
                await self._append(
                    session,
                    head.domain,
                    head.entry_id,
                    head,
                    payload,
                    json.loads(record.source_refs),
                )
                recovered += 1
            await session.commit()
        return recovered
