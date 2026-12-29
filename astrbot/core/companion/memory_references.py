"""Revision-bound interpretation references using the original source registry."""

import hashlib
import json

from sqlalchemy import and_, func, or_, select, text, tuple_

from astrbot.core.agent.message import SourceReference
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceGrant,
    ExternalSourceHead,
    ExternalSourceRevision,
    SourceHead,
)
from astrbot.core.exceptions import NativeInputRecalled

from .continuity import VISIBILITY as CONTINUITY_VISIBILITY
from .continuity import continuity_records, continuity_scope, recent_continuity_context
from .evidence import PreparedCompanionInput, extends_preparation
from .settings import capability_enabled, memory_scope_enabled

NAMESPACE = "companion_memory"
RETAINED_KINDS = frozenset(
    {"retained_relationship", "retained_identity", "retained_timeline"}
)
CONTINUITY_KIND = "personal_continuity"
RESUME_KIND = "reflection"
RESUME_KINDS = (RESUME_KIND, "consolidation_turn")
ACTOR_SCOPED_KINDS = frozenset({CONTINUITY_KIND, *RESUME_KINDS})
SELF_UTTERANCE_KIND = "self_utterance"
INTERPRETATION_KINDS = frozenset(
    {
        "memory",
        "core_memory",
        "companion_dossier",
        SELF_UTTERANCE_KIND,
        "personal_thread",
        *ACTOR_SCOPED_KINDS,
        *RETAINED_KINDS,
    }
)


def revision_invalidates(payload, *, marker_revision, ref_revision):
    """Decode a privacy marker from one existing companion JSON payload.

    ``_privacy.min_valid_revision`` defaults to zero. Without it, a bare
    redaction/scrub tombstone invalidates the marker revision and every older
    revision it covers; a floor narrows that to revisions below the floor, so
    a valid revision at or above the floor remains usable. Ordinary payloads
    carry no marker and never invalidate. Integer revisions compare as
    ordered tuples; opaque revisions cannot be ordered, so a marker only
    condemns its own revision and a declared floor is honoured without ever
    mixing ``int`` and ``str``.
    """
    try:
        body = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
    except (TypeError, ValueError):
        # Undecodable stored payload cannot prove it is harmless.
        return True
    if not isinstance(body, dict):
        return True
    privacy = body.get("_privacy", body.get("_privacy_tombstone", {}))
    if privacy is None:
        privacy = {}
    if not isinstance(privacy, dict):
        return True
    try:
        minimum = int(privacy.get("min_valid_revision", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return True
    marked = (
        str(privacy.get("action", "")).casefold()
        in {
            "redact",
            "scrub",
            "revoke",
            "retract",
            "forget",
            "delete",
            "scope_narrow",
            "scope_narrowing",
        }
        or any(
            truthy(body.get(flag))
            for flag in (
                "redacted",
                "scrubbed",
                "revoked",
                "deleted",
                "scope_narrowed",
                "_redacted",
                "_scrubbed",
                "_revoked",
                "_deleted",
                "_scope_narrowed",
            )
        )
        or any(
            truthy(privacy.get(flag))
            for flag in ("redacted", "scrubbed", "revoked", "deleted", "scope_narrowed")
        )
    )
    if not marked:
        return False
    marker = _revision_order(marker_revision)
    ref = _revision_order(ref_revision)
    if marker[0] == 0 and ref[0] == 0:
        # An explicit floor replaces the default self-and-older coverage.
        threshold = minimum if minimum > 0 else marker[1] + 1
        return marker >= ref and ref[1] < threshold
    # Opaque revisions cannot be ordered: only an exact marker hit or a
    # declared floor applies.
    return bool(minimum) or marker == ref


def _revision_covers(head_revision, ref_revision):
    """Whether the current head revision still covers the referenced revision.

    Integer revisions are ordered, so an additive head bump keeps the older
    valid revision. Opaque revisions cannot be ordered; the head must then
    still name the exact stored revision. Mixed kinds never compare.
    """
    head = _revision_order(head_revision)
    ref = _revision_order(ref_revision)
    if head[0] != ref[0]:
        return False
    return head >= ref if head[0] == 0 else head == ref


def truthy(value):
    """Read JSON boolean flags without treating the string ``"false"`` as true."""
    return value is True or value == 1 or (
        isinstance(value, str) and value.casefold() in {"1", "true", "yes"}
    )


def _revision_order(revision):
    try:
        return 0, int(revision)
    except (TypeError, ValueError, OverflowError):
        return 1, str(revision)


class MemoryReferences:
    """Make a memory correction invalidate its earlier tool/history interpretation."""

    # The grant supplies the checked persona. The selected revision and its
    # provenance decide access independently of which event issued the reference.
    grant_independent = True

    def __init__(self, context):
        self.context, self.authority, self.sources = (
            context,
            context.companion,
            context.sources,
        )
        self._active, self._closed = False, False

    def initialize(self):
        """Attach one exact original lifecycle's content-free reference policy.

        Raises:
            ValueError: Closed owner or an existing namespace/context owner.
        """
        if (
            self._closed
            or getattr(self.context, "companion_memory_references", None)
            not in (None, self)
            or self.sources.external_source_policies.get(NAMESPACE) not in (None, self)
        ):
            raise ValueError("Another memory reference owner is attached")
        self.context.companion_memory_references = self
        self.sources.external_source_policies[NAMESPACE] = self
        self._active = True

    @staticmethod
    def _sqlite_json_type(mapping, key):
        if key not in mapping:
            return None
        val = mapping[key]
        if val is None:
            return "null"
        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, int):
            return "integer"
        if isinstance(val, float):
            return "real"
        if isinstance(val, str):
            return "text"
        if isinstance(val, list):
            return "array"
        if isinstance(val, dict):
            return "object"
        return None

    async def prefetch_in_session(self, session, event, references):
        """Batch-load CompanionHead/CompanionRevision and native origins for one transaction.

        Stores only raw rows in ``session.info`` (never cached access verdicts) so
        validating 100+ historical ``companion_memory`` external refs uses O(1)
        batched SQL queries instead of O(N) roundtrips.
        """
        if len(references) < 2 or not self.current(event):
            return
        ext_rows = self.sources.source_validation_rows(session, "external")
        ext_decoded = self.sources.source_validation_rows(session, "external_decoded")
        mem_cache = self.sources.source_validation_rows(session, "memory")
        replay_cache = self.sources.source_validation_rows(session, "replay_memory_heads")
        if ext_rows is None or mem_cache is None:
            return
        scope = self.sources._scope(event)
        if not scope:
            return
        by_domain_kind: dict[tuple[str, str], set[str]] = {}
        native_ids = set()
        for ref in references:
            row = ext_rows.get((scope, ref.namespace, ref.source_id))
            if row is None or row[0] != ref.revision:
                continue
            payload = None
            if ext_decoded is not None:
                parsed_ext = ext_decoded.get(
                    (scope, ref.namespace, ref.source_id, ref.revision)
                )
                if parsed_ext is not None:
                    payload = parsed_ext[0]
            if payload is None:
                try:
                    payload = json.loads(row[1])
                except (ValueError, TypeError):
                    continue
            if not isinstance(payload, dict) or payload.get("source_kind") != "memory_interpretation":
                continue
            if payload.get("memory_kind") == CONTINUITY_KIND:
                pointers = self.sources.source_validation_rows(
                    session, "continuity_pointers"
                )
                if pointers is not None:
                    pointers[(scope, ref.source_id, ref.revision)] = True
                if payload.get("memory_domain") == self.authority.domain(
                    event
                ) and self._actor_payload_allowed(payload, event):
                    pending = self.sources.source_validation_rows(
                        session, "continuity_candidates"
                    )
                    if pending is not None:
                        items = payload.get("memory_refs")
                        if isinstance(items, list):
                            actor = (
                                self._group_replay_actor(payload, event)
                                or event.get_sender_id()
                            )
                            pending.setdefault(
                                (self.authority.domain(event), actor),
                                set(),
                            ).update(
                                item["memory_id"]
                                for item in items
                                if isinstance(item, dict)
                                and isinstance(item.get("memory_id"), str)
                            )
                continue
            if payload.get("memory_kind") == SELF_UTTERANCE_KIND:
                items = payload.get("memory_refs")
                if isinstance(items, list):
                    native_ids.update(
                        item["source_id"]
                        for item in items
                        if isinstance(item, dict)
                        and isinstance(item.get("source_id"), str)
                    )
                continue
            mem_domain = payload.get("memory_domain")
            kind = payload.get("memory_kind", "memory")
            if (
                not isinstance(mem_domain, str)
                or not mem_domain
                or kind in {CONTINUITY_KIND, SELF_UTTERANCE_KIND}
                or kind not in INTERPRETATION_KINDS
            ):
                continue
            mem_refs = payload.get("memory_refs")
            if not isinstance(mem_refs, list):
                continue
            bucket = by_domain_kind.setdefault((mem_domain, kind), set())
            for item in mem_refs:
                if isinstance(item, dict) and isinstance(item.get("memory_id"), str):
                    bucket.add(item["memory_id"])
        all_origins: list[tuple[str, str]] = []
        for (mem_domain, kind), ids in by_domain_kind.items():
            prefix = (mem_domain, kind)
            missing_mem = sorted(i for i in ids if (*prefix, i) not in mem_cache)
            if not missing_mem:
                continue
            for offset in range(0, len(missing_mem), 500):
                batch = missing_mem[offset : offset + 500]
                rows = (
                    await session.execute(
                        select(
                            CompanionHead.entry_id,
                            CompanionHead.revision,
                            CompanionHead.allowed,
                            CompanionRevision.source_refs,
                            CompanionRevision.payload,
                        )
                        .join(
                            CompanionRevision,
                            (CompanionRevision.domain == CompanionHead.domain)
                            & (CompanionRevision.kind == CompanionHead.kind)
                            & (CompanionRevision.entry_id == CompanionHead.entry_id)
                            & (CompanionRevision.revision == CompanionHead.revision),
                        )
                        .where(
                            CompanionHead.domain == mem_domain,
                            CompanionHead.kind == kind,
                            CompanionHead.entry_id.in_(batch),
                        )
                    )
                ).all()
                for identity in batch:
                    mem_cache[(*prefix, identity)] = None
                    if replay_cache is not None:
                        replay_cache[(mem_domain, kind, identity)] = None
                target_tail = None
                if kind == "core_memory":
                    try:
                        target_tail = json.loads(mem_domain)[-1]
                    except (ValueError, IndexError, TypeError):
                        target_tail = None
                for entry_id, revision, allowed, encoded_refs, raw_payload in rows:
                    if replay_cache is not None:
                        replay_cache[(mem_domain, kind, entry_id)] = (
                            revision,
                            allowed,
                            raw_payload,
                            encoded_refs,
                        )
                    if not allowed:
                        continue
                    try:
                        parsed_payload = json.loads(raw_payload)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(parsed_payload, dict):
                        continue
                    if kind == "core_memory" and parsed_payload.get("target_id") != target_tail:
                        continue
                    projected_payload = {
                        "_derivation": parsed_payload.get("_derivation"),
                        "_legacy_import": self._sqlite_json_type(
                            parsed_payload, "_legacy_import"
                        ),
                        "valid_from": parsed_payload.get("valid_from"),
                        "valid_to": parsed_payload.get("valid_to"),
                        "message_id": parsed_payload.get("message_id"),
                        "timeline_message_id": parsed_payload.get(
                            "timeline_message_id"
                        ),
                    }
                    parsed_origins = ()
                    try:
                        raw_origins = json.loads(encoded_refs)
                        if isinstance(raw_origins, list):
                            origin_pairs = []
                            for origin in raw_origins:
                                if (
                                    isinstance(origin, dict)
                                    and isinstance(origin.get("message_id"), str)
                                    and isinstance(origin.get("revision"), str)
                                ):
                                    pair = (origin["message_id"], origin["revision"])
                                    origin_pairs.append(pair)
                                    all_origins.append(pair)
                            parsed_origins = tuple(origin_pairs)
                    except (ValueError, TypeError):
                        parsed_origins = encoded_refs
                    mem_cache[(*prefix, entry_id)] = (
                        entry_id,
                        revision,
                        parsed_origins,
                        projected_payload,
                    )
        # Prefetch bytes only. Each actual use still walks its own dependencies.
        native_ids.update(identity for identity, _ in all_origins)
        await self.sources.prime_native_rows(session, scope, native_ids)

    def current(self, event):
        """Check the actual live lifecycle without caching a source permission.

        Args:
            event: Actual current tool or history consumer.

        Returns:
            Whether this exact original source owner may validate references.
        """
        current = getattr(self.context, "companion_hooks", None)
        hooks = event.get_extra("_companion_hook_owner") or current
        return (
            self._active
            and not self._closed
            and self.context.companion is self.authority
            and getattr(self.context, "companion_memory_references", None) is self
            and self.sources.external_source_policies.get(NAMESPACE) is self
            and hooks is not None
            and hooks.active
            and hooks.context is self.context
            and current in (None, hooks)
            and event.get_extra("_companion_hook_owner") in (None, hooks)
            and capability_enabled(
                getattr(self.context, "companion_configuration", {}), "memory"
            )
        )

    @staticmethod
    def _group_replay_actor(payload, event):
        """Return the payload's actor when same-group history replay applies."""
        if (
            bool(event.get_group_id())
            and bool(event.get_extra("_companion_history_replay"))
            and bool(event.get_extra("_companion_group_replay"))
            and isinstance(actor := payload.get("memory_actor"), str)
            and actor
        ):
            return actor
        return None

    @staticmethod
    def _actor_payload_allowed(payload, event):
        """Enforce actor scope, except an authorized same-group history replay.

        The waiver exists only for a replay copy of a real group event; an
        ordinary tool read never borrows another actor's memory, and a
        private chat never carries the waiver even if the flag is forged.
        """
        if payload.get("memory_kind", "memory") not in ACTOR_SCOPED_KINDS:
            return True
        actor = payload.get("memory_actor")
        if not isinstance(actor, str) or not actor:
            return False
        return actor == event.get_sender_id() or (
            bool(event.get_group_id())
            and bool(event.get_extra("_companion_history_replay"))
            and bool(event.get_extra("_companion_group_replay"))
        )

    def __call__(self, event, source, grant):
        payload = source.get("payload", {})
        return (
            self.current(event)
            and payload.get("source_kind") == "memory_interpretation"
            and payload.get("memory_domain") == self.authority.domain(event)
            and payload.get("memory_kind", "memory") in INTERPRETATION_KINDS
            and self._actor_payload_allowed(payload, event)
            # The group actor waiver is scoped to the window that issued it.
            and (
                payload.get("memory_actor") == event.get_sender_id()
                or payload.get("memory_kind", "memory") not in ACTOR_SCOPED_KINDS
                or payload.get("replay_mode") != "group"
                or payload.get("memory_domain") == self.authority.domain(event)
            )
            and (
                payload.get("memory_kind") != CONTINUITY_KIND
                or (
                    continuity_scope(
                        self.authority,
                        event,
                        replay_actor=self._group_replay_actor(payload, event),
                    )
                    is not None
                )
            )
            and (
                payload.get("memory_kind", "memory") != "core_memory"
                or not event.get_group_id()
            )
            and grant.get("persona_id") == event.get_extra("_trace_persona_id")
        )

    async def in_session(self, session, event, source, grant):
        """Validate all exact referenced heads and their retained provenance.

        Args:
            session: Original source consumer transaction.
            event: Actual account/window/persona, never a model-selected target.
            source: Content-free interpretation pointer for one tool text block.
            grant: Original same-window namespace grant.

        Returns:
            Whether every referenced revision and source remains available.
            Transaction-local cycle detection stores no permission cache.
        """
        if not self(event, source, grant):
            return False
        payload = source["payload"]
        kind = payload.get("memory_kind", "memory")
        pairs = tuple(
            (row["memory_id"], row["revision"]) for row in payload["memory_refs"]
        )
        if kind == "personal_thread":
            from .settings import capability_enabled, configured_flag
            from .soul.service import verified_owner_turn_domain

            cfg = self.context.companion_configuration
            if not capability_enabled(cfg, "memory") or not configured_flag(
                cfg.get("memory", {}), "memory_tools", "enable_note_tools"
            ):
                return False
            if (
                verified_owner_turn_domain(
                    self.context,
                    persona_id=event.get_extra("_trace_persona_id"),
                    event=event,
                )
                != payload["memory_domain"]
            ):
                return False
        key = self, payload["memory_domain"], kind, pairs
        visiting = session.info.setdefault("companion_memory_visiting", set())
        if key in visiting:
            return False
        visiting.add(key)
        try:
            if kind == SELF_UTTERANCE_KIND:
                configuration = getattr(self.context, "companion_configuration", {}).get(
                    "memory", {}
                )
                if not await memory_scope_enabled(
                    session, event, configuration, "recall"
                ):
                    return False
                source_pairs = []
                for row in payload["memory_refs"]:
                    sid = row.get("source_id")
                    srev = row.get("source_revision")
                    if (
                        not isinstance(sid, str)
                        or not sid
                        or not isinstance(srev, str)
                        or not srev
                    ):
                        return False
                    source_pairs.append((sid, srev))
                if not source_pairs:
                    return False
                unique_source_pairs = tuple(dict.fromkeys(source_pairs))
                try:
                    checked = await self.sources.read_many_in_session(
                        session, event, unique_source_pairs, _copy_payload=False
                    )
                except TypeError:
                    checked = await self.sources.read_many_in_session(
                        session, event, unique_source_pairs
                    )
                self_id = str(event.get_self_id() or "")
                persona = event.get_extra("_trace_persona_id")
                origin_pairs = []
                for pair in source_pairs:
                    item = checked.get(pair, {})
                    if (
                        item.get("state") != "available"
                        or item.get("source_kind") != "protocol_accepted"
                        or str(item.get("sender_id") or "") != self_id
                    ):
                        return False
                    rec_persona = item.get("persona_id")
                    if rec_persona and persona and str(rec_persona) != str(persona):
                        return False
                    origin = item.get("origin_source")
                    if (
                        isinstance(origin, dict)
                        and origin.get("message_id")
                        and origin.get("revision")
                    ):
                        origin_pairs.append(
                            (str(origin["message_id"]), str(origin["revision"]))
                        )
                if origin_pairs:
                    origins_checked = await self.sources.read_many_in_session(
                        session,
                        event,
                        tuple(dict.fromkeys(origin_pairs)),
                        states_only=True,
                    )
                    if any(
                        origins_checked.get(pair, {}).get("state") != "available"
                        for pair in origin_pairs
                    ):
                        return False
                return self(event, source, grant)
            if kind == CONTINUITY_KIND:
                replay_actor = self._group_replay_actor(payload, event)
                available = await continuity_records(
                    self.authority,
                    session,
                    event,
                    ids=tuple(identity for identity, _ in pairs),
                    # Re-validating a stored reply may cite a task that was
                    # open when the tool read it. Only that explicit replay
                    # keeps resolved heads readable; ordinary tool reads and
                    # active prompt injection never resolve citations to
                    # resolved tasks or closure tombstones.
                    include_resolved=bool(
                        event.get_extra("_companion_history_replay")
                    ),
                    replay_actor=replay_actor,
                )
                unresolved = {identity for identity, _ in pairs} - {
                    head.entry_id for head, *_ in available
                }
                if unresolved:
                    available += await recent_continuity_context(
                        self.authority,
                        session,
                        event,
                        ids=tuple(sorted(unresolved)),
                        replay_actor=replay_actor,
                    )
                return set(pairs) == {
                    (head.entry_id, head.revision) for head, *_ in available
                } and self(event, source, grant)
            configuration = getattr(self.context, "companion_configuration", {}).get(
                "memory", {}
            )
            if kind in {
                "memory",
                "companion_dossier",
                *RESUME_KINDS,
                *RETAINED_KINDS,
            } and not await memory_scope_enabled(
                session, event, configuration, "recall"
            ):
                return False
            if kind == "core_memory" and not self.authority.core._policy(False)[0]:
                return False
            if (
                kind == "companion_dossier"
                and not self.authority.dossier._policy(False)[0]
            ):
                return False
            identifiers = tuple(identity for identity, _revision in pairs)
            cache = self.sources.source_validation_rows(session, "memory")
            prefix = payload["memory_domain"], kind
            missing = (
                identifiers
                if cache is None
                else tuple(
                    identity
                    for identity in identifiers
                    if (*prefix, identity) not in cache
                )
            )
            rows = ()
            if missing:
                rows = (
                    await session.execute(
                        select(
                            CompanionHead.entry_id,
                            CompanionHead.revision,
                            CompanionRevision.source_refs,
                            func.json_object(
                                "_derivation",
                                func.json_extract(
                                    CompanionRevision.payload, "$._derivation"
                                ),
                                "_legacy_import",
                                func.json_type(
                                    CompanionRevision.payload, "$._legacy_import"
                                ),
                                "valid_from",
                                func.json_extract(
                                    CompanionRevision.payload, "$.valid_from"
                                ),
                                "valid_to",
                                func.json_extract(
                                    CompanionRevision.payload, "$.valid_to"
                                ),
                                "message_id",
                                func.json_extract(
                                    CompanionRevision.payload, "$.message_id"
                                ),
                                "timeline_message_id",
                                func.json_extract(
                                    CompanionRevision.payload, "$.timeline_message_id"
                                ),
                            ),
                        )
                        .join(
                            CompanionRevision,
                            (CompanionRevision.domain == CompanionHead.domain)
                            & (CompanionRevision.kind == CompanionHead.kind)
                            & (CompanionRevision.entry_id == CompanionHead.entry_id)
                            & (CompanionRevision.revision == CompanionHead.revision),
                        )
                        .where(
                            CompanionHead.domain == payload["memory_domain"],
                            CompanionHead.kind == kind,
                            CompanionHead.allowed,
                            CompanionHead.entry_id.in_(missing),
                            *(
                                [
                                    func.json_extract(
                                        CompanionRevision.payload, "$.target_id"
                                    )
                                    == json.loads(payload["memory_domain"])[-1]
                                ]
                                if kind == "core_memory"
                                else []
                            ),
                        )
                    )
                ).all()
                if cache is not None:
                    cache.update(
                        dict.fromkeys((*prefix, identity) for identity in missing)
                    )
                    cache.update(((*prefix, row[0]), row) for row in rows)
            if cache is not None:
                # Overlapping aggregate pointers share rows, never access decisions.
                rows = [
                    row
                    for identity in dict.fromkeys(identifiers)
                    if (row := cache[(*prefix, identity)]) is not None
                ]
            replay = kind!="personal_thread" and bool(event.get_extra("_companion_history_replay"))
            if replay:
                # RC-1: a replayed reply may cite an older additive revision.
                # The head must still exist, be allowed and cover that
                # revision; privacy floors are checked below.
                heads = {identity: revision for identity, revision, _refs, _derived in rows}
                if any(
                    identity not in heads
                    or not _revision_covers(heads[identity], revision)
                    for identity, revision in pairs
                ):
                    return False
            elif {
                (identity, revision) for identity, revision, _refs, _derived in rows
            } != set(pairs):
                return False
            origins_list = []
            for _identity, _revision, encoded, _derived in rows:
                if isinstance(encoded, tuple):
                    origins_list.extend(encoded)
                else:
                    for ref in json.loads(encoded):
                        origins_list.append((ref["message_id"], ref["revision"]))
            origins = tuple(dict.fromkeys(origins_list))
            states = await self.sources.read_many_in_session(
                session,
                event,
                origins,
                states_only=kind not in RESUME_KINDS,
            )
            if any(value["state"] != "available" for value in states.values()):
                return False
            group_replay = (
                bool(event.get_group_id())
                and replay
                and bool(event.get_extra("_companion_group_replay"))
            )
            expected_actor = (
                payload.get("memory_actor")
                if group_replay and payload.get("memory_actor")
                else event.get_sender_id()
            )
            if kind in RESUME_KINDS and (
                not origins
                or any(
                    value.get("sender_id") != expected_actor
                    or value.get("source_kind") != "platform_message"
                    for value in states.values()
                )
            ):
                return False
            timeline_messages = set()
            derived_items = []
            for identity, revision, _encoded, encoded_payload in rows:
                memory = (
                    encoded_payload
                    if isinstance(encoded_payload, dict)
                    else json.loads(encoded_payload)
                )
                if not self.authority._legacy_memory_available(memory):
                    return False
                if kind in {"retained_timeline", "retained_relationship"}:
                    for field in ("message_id", "timeline_message_id"):
                        msg_id = memory.get(field)
                        if isinstance(msg_id, str) and msg_id:
                            timeline_messages.add(msg_id)
                if memory.get("_derivation") is not None:
                    derived_items.append((identity, revision, memory))
            if derived_items:
                deriv_memo = self.sources.source_validation_rows(
                    session, "verified_memory_derivations"
                )
                preval_cache = self.sources.source_validation_rows(
                    session, "prevalidated_deriv_native"
                )
                delivery_epoch = session.info.get("_delivery_check_epoch", 0)
                scope_now = self.sources._scope(event)
                persona_now = event.get_extra("_trace_persona_id")
                ctx_key = (
                    payload["memory_domain"],
                    scope_now,
                    persona_now,
                    bool(event.get_extra("_companion_history_replay")),
                    bool(event.get_extra("_companion_group_replay")),
                    not bool(event.get_group_id()),
                )
                unchecked_derived = []
                if deriv_memo is not None:
                    for identity, revision, memory in derived_items:
                        cached_deriv = deriv_memo.get(
                            (ctx_key, kind, identity, revision)
                        )
                        if cached_deriv is not None and cached_deriv[0] == delivery_epoch:
                            if cached_deriv[1] and not self.sources._authority_current(
                                event, cached_deriv[1]
                            ):
                                return False
                            continue
                        unchecked_derived.append((identity, revision, memory))
                else:
                    unchecked_derived = derived_items
                if unchecked_derived:
                    from astrbot.core.source_manager import _UniqueChecksList

                    out_checks = _UniqueChecksList()
                    preval_set = None
                    if preval_cache is not None:
                        p_entry = preval_cache.get(ctx_key)
                        if p_entry is None or p_entry[0] != delivery_epoch:
                            p_entry = (delivery_epoch, set())
                            preval_cache[ctx_key] = p_entry
                        preval_set = p_entry[1]
                    try:
                        deriv_ok = await self.authority._interpretation_dependencies_available(
                            session,
                            event,
                            *(m for _, _, m in unchecked_derived),
                            _prevalidated_native=preval_set,
                            _out_checks=out_checks,
                        )
                    except TypeError:
                        deriv_ok = await self.authority._interpretation_dependencies_available(
                            session,
                            event,
                            *(m for _, _, m in unchecked_derived),
                        )
                        out_checks = None
                    if not deriv_ok:
                        return False
                    if (
                        deriv_memo is not None
                        and out_checks is not None
                        and session.info.get("_delivery_check_epoch", 0) == delivery_epoch
                        and self.sources._scope(event) == scope_now
                        and event.get_extra("_trace_persona_id") == persona_now
                    ):
                        saved_checks = tuple(out_checks)
                        if not saved_checks or len(unchecked_derived) == 1:
                            for identity, revision, _ in unchecked_derived:
                                deriv_memo[(ctx_key, kind, identity, revision)] = (
                                    delivery_epoch,
                                    saved_checks,
                                )
            if timeline_messages:
                scope = self.sources._scope(event)
                if scope is None:
                    return False
                source_heads = (
                    await session.execute(
                        select(SourceHead).where(
                            SourceHead.scope == scope,
                            SourceHead.source_id.in_(sorted(timeline_messages)),
                        )
                    )
                ).scalars()
                if any(
                    not source_head.allowed or source_head.conflicted
                    for source_head in source_heads
                ):
                    return False
            if replay:
                # Replay of an earlier interpretation is stricter than the
                # original tool read: the exact revision must still be the
                # allowed head, its own payload must not be a privacy
                # tombstone without a floor covering it, and every native
                # source it cites must still be an allowed head.
                if not await self._replay_lineage_allowed(
                    session, event, domain=payload["memory_domain"], kind=kind, pairs=pairs
                ):
                    return False
            return self(event, source, grant)
        finally:
            visiting.remove(key)

    async def _replay_lineage_allowed(self, session, event, *, domain, kind, pairs):
        """Check RC-1 privacy floors and allowed native lineage for one replay."""
        identities = sorted({identity for identity, _revision in pairs})
        source_validation_rows = getattr(
            getattr(self, "sources", None), "source_validation_rows", None
        )
        head_cache = (
            source_validation_rows(session, "replay_memory_heads")
            if callable(source_validation_rows)
            else None
        )
        inv_cache = (
            source_validation_rows(session, "derivation_invalidation")
            if callable(source_validation_rows)
            else None
        )
        sref_cache = (
            source_validation_rows(session, "replay_parsed_source_refs")
            if callable(source_validation_rows)
            else None
        )
        missing_ids = (
            identities
            if head_cache is None
            else [
                identity
                for identity in identities
                if (domain, kind, identity) not in head_cache
            ]
        )
        fetched_heads = {}
        if missing_ids:
            fetched_heads = {
                row.entry_id: (row.revision, row.allowed, row.payload, row.source_refs)
                for row in (
                    await session.execute(
                        select(
                            CompanionHead.entry_id,
                            CompanionHead.revision,
                            CompanionHead.allowed,
                            CompanionRevision.payload,
                            CompanionRevision.source_refs,
                        )
                        .join(
                            CompanionRevision,
                            (CompanionRevision.domain == CompanionHead.domain)
                            & (CompanionRevision.kind == CompanionHead.kind)
                            & (CompanionRevision.entry_id == CompanionHead.entry_id)
                            & (CompanionRevision.revision == CompanionHead.revision),
                        )
                        .where(
                            CompanionHead.domain == domain,
                            CompanionHead.kind == kind,
                            CompanionHead.entry_id.in_(missing_ids),
                        )
                    )
                ).all()
            }
            if head_cache is not None:
                for identity in missing_ids:
                    head_cache[(domain, kind, identity)] = fetched_heads.get(identity)
        heads = (
            {
                identity: head_cache[(domain, kind, identity)]
                for identity in identities
                if head_cache[(domain, kind, identity)] is not None
            }
            if head_cache is not None
            else fetched_heads
        )
        additive_pairs = []
        encoded_rows = []
        for identity, revision in pairs:
            head = heads.get(identity)
            if head is None or not head[1]:
                return False
            head_revision, _allowed, head_payload, head_source_refs = head
            if not _revision_covers(head_revision, revision):
                return False
            if inv_cache is not None:
                ikey = (domain, kind, identity, head_revision, revision)
                head_invalidated = inv_cache.get(ikey)
                if head_invalidated is None:
                    head_invalidated = revision_invalidates(
                        head_payload,
                        marker_revision=head_revision,
                        ref_revision=revision,
                    )
                    inv_cache[ikey] = head_invalidated
            else:
                head_invalidated = revision_invalidates(
                    head_payload, marker_revision=head_revision, ref_revision=revision
                )
            if head_invalidated:
                return False
            if head_revision == revision:
                encoded_rows.append(head_source_refs)
            else:
                additive_pairs.append((identity, revision))
        if additive_pairs:
            additive_cache = (
                source_validation_rows(session, "replay_additive_revisions")
                if callable(source_validation_rows)
                else None
            )
            # Group needed minimum revision per identity so one pinned transaction
            # fetches additive revisions at most once per identity instead of twice
            # per historical pointer.
            min_needed: dict[str, object] = {}
            for identity, revision in additive_pairs:
                prev = min_needed.get(identity)
                if prev is None or (
                    type(prev) is type(revision) and revision < prev
                ):
                    min_needed[identity] = revision
            revs_by_id: dict[str, list[tuple[object, str, str]]] = {}
            to_fetch: list[tuple[str, object]] = []
            for identity, need_rev in sorted(min_needed.items()):
                cached_revs = (
                    additive_cache.get((domain, kind, identity))
                    if additive_cache is not None
                    else None
                )
                if (
                    cached_revs is not None
                    and type(cached_revs[0]) is type(need_rev)
                    and cached_revs[0] <= need_rev
                ):
                    revs_by_id[identity] = cached_revs[1]
                else:
                    to_fetch.append((identity, need_rev))
            if to_fetch:
                fetched_rows = (
                    await session.execute(
                        select(
                            CompanionRevision.entry_id,
                            CompanionRevision.revision,
                            CompanionRevision.payload,
                            CompanionRevision.source_refs,
                        ).where(
                            CompanionRevision.domain == domain,
                            CompanionRevision.kind == kind,
                            or_(
                                *(
                                    and_(
                                        CompanionRevision.entry_id == identity,
                                        CompanionRevision.revision >= need_rev,
                                    )
                                    for identity, need_rev in to_fetch
                                )
                            ),
                        )
                    )
                ).all()
                fetched_by_id: dict[str, list[tuple[object, str, str]]] = {
                    identity: [] for identity, _ in to_fetch
                }
                for identity, row_revision, row_payload, row_source_refs in fetched_rows:
                    fetched_by_id.setdefault(identity, []).append(
                        (row_revision, row_payload, row_source_refs)
                    )
                for identity, need_rev in to_fetch:
                    entry_rows = fetched_by_id.get(identity, [])
                    revs_by_id[identity] = entry_rows
                    if additive_cache is not None:
                        additive_cache[(domain, kind, identity)] = (
                            need_rev,
                            entry_rows,
                        )
            seen_exact: dict[tuple[str, object], str] = {}
            for identity, revision in additive_pairs:
                entry_rows = revs_by_id.get(identity, ())
                # A later additive revision need not copy an earlier privacy floor.
                # Inspect the retained lineage itself so that floor cannot be lost.
                found_source_refs = None
                for row_revision, row_payload, row_source_refs in entry_rows:
                    if row_revision == revision:
                        found_source_refs = row_source_refs
                    if type(row_revision) is type(revision) and row_revision >= revision:
                        if inv_cache is not None:
                            ikey = (domain, kind, identity, row_revision, revision)
                            invalidated = inv_cache.get(ikey)
                            if invalidated is None:
                                invalidated = revision_invalidates(
                                    row_payload,
                                    marker_revision=row_revision,
                                    ref_revision=revision,
                                )
                                inv_cache[ikey] = invalidated
                        else:
                            invalidated = revision_invalidates(
                                row_payload,
                                marker_revision=row_revision,
                                ref_revision=revision,
                            )
                        if invalidated:
                            return False
                # The exact cited revision must still exist; an additive head bump
                # keeps it, a redaction or revocation removes or replaces it.
                if found_source_refs is None:
                    return False
                seen_exact[(identity, revision)] = found_source_refs
            encoded_rows.extend(seen_exact.values())
        # Every native source cited by the referenced revisions must still be
        # an allowed head (one keyed lookup, never a table scan).
        scope = self.sources._scope(event)
        if scope is None:
            return False
        # Continuity lineage can cite native messages from its original Owner
        # DM scope, so preserve each reference's stored scope rather than
        # restricting the lookup to the current group window.
        if sref_cache is not None:
            ref_keys = set()
            for row in encoded_rows:
                parsed_refs = sref_cache.get(row)
                if parsed_refs is None:
                    parsed_refs = tuple(
                        (ref.get("scope"), ref["message_id"])
                        for ref in json.loads(row)
                    )
                    sref_cache[row] = parsed_refs
                for ref_scope, msg_id in parsed_refs:
                    ref_keys.add((ref_scope or scope, msg_id))
        else:
            ref_keys = {
                (ref.get("scope") or scope, ref["message_id"])
                for row in encoded_rows
                for ref in json.loads(row)
            }
        if ref_keys:
            source_validation_rows = getattr(
                getattr(self, "sources", None), "source_validation_rows", None
            )
            allowed_cache = (
                source_validation_rows(session, "replay_source_allowed")
                if callable(source_validation_rows)
                else None
            )
            missing_keys = (
                sorted(ref_keys)
                if allowed_cache is None
                else [key for key in sorted(ref_keys) if key not in allowed_cache]
            )
            native_rows = (
                source_validation_rows(session, "native")
                if allowed_cache is not None
                else None
            )
            if native_rows:
                for key in missing_keys:
                    if key in native_rows:
                        row = native_rows[key]
                        allowed_cache[key] = bool(row and row[0].allowed)
                missing_keys = [key for key in missing_keys if key not in allowed_cache]
            fetched_allowed = {}
            if missing_keys:
                fetched_allowed = {
                    (row.scope, row.source_id): bool(row.allowed)
                    for row in (
                        await session.execute(
                            select(
                                SourceHead.scope,
                                SourceHead.source_id,
                                SourceHead.allowed,
                            ).where(
                                tuple_(SourceHead.scope, SourceHead.source_id).in_(
                                    missing_keys
                                )
                            )
                        )
                    ).all()
                }
                if allowed_cache is not None:
                    for key in missing_keys:
                        allowed_cache[key] = fetched_allowed.get(key, False)
            allowed_heads = (
                allowed_cache if allowed_cache is not None else fetched_allowed
            )
            if any(not allowed_heads.get(ref_key, False) for ref_key in ref_keys):
                return False
        return True

    async def issue(self, event, memories, *, kind="memory"):
        """Issue one content-free revision pointer for the complete tool text.

        Args:
            event: Actual prepared original tool consumer.
            memories: Selected dictionaries with actual memory_id and revision.
            kind: Trusted original state category, ordinary memory or core_memory.

        Returns:
            One aggregate typed source reference, or none for empty evidence.
            Origin and revision checks are batched without copying note text.

        Raises:
            ValueError: Owner, interpretation, origin or actual input changed.
        """
        return await self._issue(event, memories, kind=kind, verify=True)

    def _build_spec(self, event, memories, *, kind, domain, grant_source):
        """Build deterministic content-free interpretation identity and payload."""
        if kind == SELF_UTTERANCE_KIND:
            self_ref_rows = []
            for memory in memories:
                srefs = memory.get("source_refs") or []
                if (
                    not isinstance(srefs, list)
                    or len(srefs) != 1
                    or not isinstance(srefs[0], dict)
                    or not srefs[0].get("message_id")
                    or not srefs[0].get("revision")
                ):
                    raise ValueError(
                        "Self-utterance memory requires an exact native source reference"
                    )
                self_ref_rows.append(
                    {
                        "memory_id": memory["memory_id"],
                        "revision": memory["revision"],
                        "source_id": str(srefs[0]["message_id"]),
                        "source_revision": str(srefs[0]["revision"]),
                    }
                )
            self_ref_rows.sort(
                key=lambda item: (
                    item["memory_id"],
                    item["source_id"],
                    item["source_revision"],
                )
            )
            source_id = hashlib.sha256(
                json.dumps([domain, kind, self_ref_rows], sort_keys=True).encode()
            ).hexdigest()
            payload = {
                "source_kind": "memory_interpretation",
                "memory_domain": domain,
                "memory_kind": kind,
                "memory_refs": self_ref_rows,
                "sender_id": event.get_self_id(),
                "text": "",
                "assets": [],
            }
        else:
            pairs = sorted(
                {
                    (
                        memory["id"]
                        if kind in {"core_memory", "companion_dossier"}
                        else memory["memory_id"],
                        memory["revision"],
                    )
                    for memory in memories
                }
            )
            source_id = hashlib.sha256(
                json.dumps(
                    [domain, pairs]
                    if kind == "memory"
                    else [domain, kind, event.get_sender_id(), pairs]
                    if kind in ACTOR_SCOPED_KINDS
                    else [domain, kind, pairs]
                ).encode()
            ).hexdigest()
            payload = {
                "source_kind": "memory_interpretation",
                "memory_domain": domain,
                **({"memory_kind": kind} if kind != "memory" else {}),
                **(
                    {
                        "memory_actor": event.get_sender_id(),
                        **({"replay_mode": "group"} if event.get_group_id() else {}),
                    }
                    if kind in ACTOR_SCOPED_KINDS
                    else {}
                ),
                "memory_refs": [
                    {"memory_id": identity, "revision": revision}
                    for identity, revision in pairs
                ],
                "sender_id": event.get_self_id(),
                "text": "",
                "assets": [],
            }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        revision = hashlib.sha256(encoded.encode()).hexdigest()
        return {
            "kind": kind,
            "source_id": source_id,
            "payload": payload,
            "encoded": encoded,
            "revision": revision,
            "grant_source": grant_source,
        }

    async def _collect_specs(
        self, event, memories, *, kind, prepared, domain, grant_source
    ):
        """Split a category into ordered leaf specs and any note references."""
        if kind not in INTERPRETATION_KINDS:
            raise ValueError("Memory reference kind is unavailable")
        if not self.current(event) or not isinstance(prepared, PreparedCompanionInput):
            raise ValueError("Memory reference input is unavailable")
        if not memories:
            return []
        if kind == "memory":
            portable = [
                row
                for row in memories
                if row.get("visibility") == CONTINUITY_VISIBILITY
            ]
            if portable:
                remaining = [
                    row
                    for row in memories
                    if row.get("visibility") != CONTINUITY_VISIBILITY
                ]
                return [
                    *await self._collect_specs(
                        event,
                        remaining,
                        kind="memory",
                        prepared=prepared,
                        domain=domain,
                        grant_source=grant_source,
                    ),
                    *await self._collect_specs(
                        event,
                        portable,
                        kind=CONTINUITY_KIND,
                        prepared=prepared,
                        domain=domain,
                        grant_source=grant_source,
                    ),
                ]
        if kind == "memory" and any(
            row.get("memory_type")
            in {"companion_note", SELF_UTTERANCE_KIND, *RETAINED_KINDS}
            for row in memories
        ):
            notes = [
                row for row in memories if row.get("memory_type") == "companion_note"
            ]
            self_utts = [
                row for row in memories if row.get("memory_type") == SELF_UTTERANCE_KIND
            ]
            items = []
            ordinary = [
                row
                for row in memories
                if row.get("memory_type")
                not in {"companion_note", SELF_UTTERANCE_KIND, *RETAINED_KINDS}
            ]
            items.extend(
                await self._collect_specs(
                    event,
                    ordinary,
                    kind="memory",
                    prepared=prepared,
                    domain=domain,
                    grant_source=grant_source,
                )
            )
            for subkind in sorted(RETAINED_KINDS):
                grouped = [row for row in memories if row.get("memory_type") == subkind]
                if grouped:
                    items.extend(
                        await self._collect_specs(
                            event,
                            grouped,
                            kind=subkind,
                            prepared=prepared,
                            domain=domain,
                            grant_source=grant_source,
                        )
                    )
            if self_utts:
                items.extend(
                    await self._collect_specs(
                        event,
                        self_utts,
                        kind=SELF_UTTERANCE_KIND,
                        prepared=prepared,
                        domain=domain,
                        grant_source=grant_source,
                    )
                )
            if notes:
                owner = self.context.companion_notes
                issued = await owner.references(event, notes, for_recall=True)
                if len(issued) != len({row["memory_id"] for row in notes}):
                    raise ValueError(
                        "Selected note revision changed before reference publication"
                    )
                items.extend(issued)
            return items
        return [
            self._build_spec(
                event, memories, kind=kind, domain=domain, grant_source=grant_source
            )
        ]

    async def _precheck_specs_in_session(self, session, event, specs):
        """Classify specs as duplicate/brand_new/needs_observe/withdrawn in one read snapshot.

        Never caches authorization verdicts: callers still verify every returned
        reference via ``external_revision_access_in_session`` or
        ``read_external_source``.
        """
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        actor = event.get_sender_id()
        if not scope or not isinstance(persona, str) or not persona or not specs:
            return {}
        source_ids = tuple(dict.fromkeys(spec["source_id"] for spec in specs))
        heads = {
            row.source_id: row
            for row in (
                await session.execute(
                    select(ExternalSourceHead).where(
                        ExternalSourceHead.scope == scope,
                        ExternalSourceHead.namespace == NAMESPACE,
                        ExternalSourceHead.source_id.in_(source_ids),
                    )
                )
            ).scalars()
        }
        rev_keys = tuple(
            dict.fromkeys((spec["source_id"], spec["revision"]) for spec in specs)
        )
        revisions = {
            (row.source_id, row.revision): row
            for row in (
                await session.execute(
                    select(ExternalSourceRevision).where(
                        ExternalSourceRevision.scope == scope,
                        ExternalSourceRevision.namespace == NAMESPACE,
                        tuple_(
                            ExternalSourceRevision.source_id,
                            ExternalSourceRevision.revision,
                        ).in_(rev_keys),
                    )
                )
            ).scalars()
        }
        origin_cache = {}
        msg_obj = getattr(event, "message_obj", None)
        default_origin_id = str(getattr(msg_obj, "message_id", "") or "")
        grant_keys = []
        spec_origins = []
        for spec in specs:
            gs = spec["grant_source"]
            origin_id, origin_revision = (
                gs if gs is not None else (default_origin_id, None)
            )
            spec_origins.append((origin_id, origin_revision))
            if origin_id:
                grant_keys.append((spec["source_id"], origin_id))
        grants = {}
        if grant_keys:
            grants = {
                (row.source_id, row.origin_id): row
                for row in (
                    await session.execute(
                        select(ExternalSourceGrant).where(
                            ExternalSourceGrant.scope == scope,
                            ExternalSourceGrant.namespace == NAMESPACE,
                            ExternalSourceGrant.persona_id == persona,
                            tuple_(
                                ExternalSourceGrant.source_id,
                                ExternalSourceGrant.origin_id,
                            ).in_(tuple(dict.fromkeys(grant_keys))),
                        )
                    )
                ).scalars()
            }
        statuses = {}
        for spec, (origin_id, origin_revision) in zip(specs, spec_origins):
            sid = spec["source_id"]
            rev = spec["revision"]
            key = (sid, rev, origin_id, origin_revision)
            if key in statuses:
                continue
            head = heads.get(sid)
            if head is not None and not head.allowed:
                statuses[key] = "withdrawn"
                continue
            rev_row = revisions.get((sid, rev))
            grant = grants.get((sid, origin_id)) if origin_id else None
            if (
                origin_id
                and head is not None
                and head.revision == rev
                and rev_row is not None
                and rev_row.payload == spec["encoded"]
                and grant is None
            ):
                statuses[key] = "new_origin"
                continue
            if head is None and rev_row is None and grant is None:
                statuses[key] = "brand_new"
                continue
            if (
                origin_id
                and head is not None
                and head.allowed
                and head.revision == rev
                and rev_row is not None
                and rev_row.payload == spec["encoded"]
                and grant is not None
                and grant.source_revision == rev
                and grant.granted_by == actor
            ):
                origin_key = (origin_id, origin_revision)
                if origin_key not in origin_cache:
                    origin_cache[origin_key] = await self.sources.read_in_session(
                        session, event, origin_id, revision=origin_revision
                    )
                original = origin_cache[origin_key]
                if original.get(
                    "state"
                ) == "available" and grant.origin_revision == original.get("revision"):
                    statuses[key] = "duplicate"
                    continue
            statuses[key] = "needs_observe"
        return statuses

    def _spec_key(self, event, spec):
        gs = spec["grant_source"]
        if gs is not None:
            origin_id, origin_revision = gs
        else:
            msg_obj = getattr(event, "message_obj", None)
            origin_id, origin_revision = (
                str(getattr(msg_obj, "message_id", "") or ""),
                None,
            )
        return (spec["source_id"], spec["revision"], origin_id, origin_revision)

    def _spec_reference(self, scope, persona, spec):
        return SourceReference(
            namespace=NAMESPACE,
            source_id=spec["source_id"],
            revision=spec["revision"],
            scope=scope,
            persona_id=persona,
        )

    async def issue_batch(self, event, categories, *, optional_kinds=()):
        """Issue and reverify all selected categories in one read snapshot.

        Args:
            event: Actual prepared original tool consumer.
            categories: Ordered pairs of trusted kind and selected memory rows.
            optional_kinds: Categories whose evidence may be omitted on rejection.

        Returns:
            One tuple of typed references per category, in the supplied order.
            An empty tuple for a rejected optional category after input validation.

        Raises:
            ValueError: A required category or the actual input changed before publication.
        """
        prepared = event.get_extra("_companion_prepared")
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        actor = event.get_sender_id()
        domain = self.authority.domain(event) if categories else None
        grant_source = (
            prepared.execution.source_refs[0]
            if isinstance(prepared, PreparedCompanionInput)
            and prepared.execution is not None
            and prepared.execution.source_refs
            else None
        )
        dropped = False
        category_items = []
        for kind, memories in categories:
            try:
                items = await self._collect_specs(
                    event,
                    memories,
                    kind=kind,
                    prepared=prepared,
                    domain=domain,
                    grant_source=grant_source,
                )
            except NativeInputRecalled:
                raise
            except ValueError:
                if kind not in optional_kinds or not memories:
                    raise
                items = None
                dropped = True
            category_items.append((kind, memories, items))

        all_specs = [
            item
            for _, _, items in category_items
            if items
            for item in items
            if isinstance(item, dict)
        ]
        statuses = {}
        prechecked_allowed = None
        if all_specs:
            async with self.sources.database.get_db() as session:
                await session.execute(text("BEGIN"))
                self.sources.share_source_validation_rows(session)
                statuses = await self._precheck_specs_in_session(
                    session, event, all_specs
                )
                if (
                    statuses
                    and all(
                        status in ("duplicate", "withdrawn")
                        for status in statuses.values()
                    )
                    and any(status == "duplicate" for status in statuses.values())
                ):
                    dup_refs = tuple(
                        dict.fromkeys(
                            self._spec_reference(scope, persona, spec)
                            for spec in all_specs
                            if statuses.get(self._spec_key(event, spec)) == "duplicate"
                        )
                    )
                    prechecked_allowed = (
                        await self.sources.external_revision_access_in_session(
                            session, event, dup_refs
                        )
                    )

        # Publish independent leaves and fresh grants for this turn together.
        msg_obj = getattr(event, "message_obj", None)
        default_origin_id = str(getattr(msg_obj, "message_id", "") or "")
        batch_new_entries = {}
        if default_origin_id and callable(
            getattr(self.sources, "observe_new_external_sources", None)
        ):
            for spec in all_specs:
                if (
                    spec["grant_source"] is None
                    and statuses.get(self._spec_key(event, spec))
                    in ("brand_new", "new_origin")
                    and spec["payload"].get("dependencies", []) == []
                ):
                    batch_new_entries.setdefault(spec["source_id"], spec["payload"])
        committed_new = {}
        if len(batch_new_entries) >= 2:
            try:
                committed_new = await self.sources.observe_new_external_sources(
                    event, NAMESPACE, batch_new_entries, memory_policy=self
                )
            except NativeInputRecalled:
                raise
            except ValueError:
                # Fall back to per-spec observation so an optional denial never
                # drops required categories in the same turn.
                committed_new = {}

        observed_refs = {}
        did_write = bool(committed_new)
        issued = []
        for kind, memories, items in category_items:
            if not items:
                issued.append((kind, ()))
                continue
            refs = []
            try:
                for item in items:
                    if isinstance(item, SourceReference):
                        refs.append(item)
                        continue
                    skey = self._spec_key(event, item)
                    if skey in observed_refs:
                        refs.append(observed_refs[skey])
                        continue
                    status = statuses.get(skey, "needs_observe")
                    if status == "withdrawn":
                        raise ValueError(
                            "Memory interpretation was withdrawn and cannot be restored"
                        )
                    if status == "duplicate" or (
                        committed_new.get(item["source_id"]) == item["revision"]
                    ):
                        ref = self._spec_reference(scope, persona, item)
                    else:
                        did_write = True
                        observed = await self.sources.observe_external_source(
                            event,
                            NAMESPACE,
                            item["source_id"],
                            item["payload"],
                            grant_source=item["grant_source"],
                            reject_withdrawn=True,
                        )
                        ref = SourceReference(
                            namespace=NAMESPACE,
                            source_id=item["source_id"],
                            revision=observed["revision"],
                            scope=scope,
                            persona_id=persona,
                        )
                    observed_refs[skey] = ref
                    refs.append(ref)
            except NativeInputRecalled:
                raise
            except ValueError:
                if kind not in optional_kinds or not memories:
                    raise
                refs = []
                dropped = True
            issued.append((kind, tuple(refs)))

        references = tuple(ref for _, refs in issued for ref in refs)
        if references:
            # Never reuse a pre-write authorization verdict across any write.
            if (
                not did_write
                and prechecked_allowed is not None
                and all(ref in prechecked_allowed for ref in references)
            ):
                allowed = prechecked_allowed
            else:
                async with self.sources.database.get_db() as session:
                    await session.execute(text("BEGIN"))
                    self.sources.share_source_validation_rows(session)
                    allowed = await self.sources.external_revision_access_in_session(
                        session, event, references
                    )
            for index, (kind, refs) in enumerate(issued):
                if all(allowed.get(ref) for ref in refs):
                    continue
                if kind not in optional_kinds:
                    raise ValueError(
                        "Memory interpretation changed before reference publication"
                    )
                issued[index] = (kind, ())
                dropped = True
        if dropped:
            # A reference denial can also come from the grant's actual input.
            async with self.authority._feedback_transaction(
                event, prepared, [], read_only=True, check_all_sources=True
            ):
                pass
        if (references or dropped) and (
            not self.current(event)
            or self.sources._scope(event) != scope
            or event.get_extra("_trace_persona_id") != persona
            or event.get_sender_id() != actor
            or not extends_preparation(event.get_extra("_companion_prepared"), prepared)
        ):
            raise ValueError(
                "Memory interpretation changed before reference publication"
            )
        return tuple(refs for _, refs in issued)

    async def _issue(self, event, memories, *, kind, verify):
        """Observe selected references and optionally verify each immediately.

        Args:
            event: Actual prepared original tool consumer.
            memories: Selected dictionaries containing memory IDs and revisions.
            kind: Trusted original state category.
            verify: Whether this caller needs an immediate authorization read.

        Returns:
            Observed references in the original evidence order.

        Raises:
            ValueError: Owner, interpretation, origin or actual input changed.
        """
        prepared = event.get_extra("_companion_prepared")
        if kind not in INTERPRETATION_KINDS:
            raise ValueError("Memory reference kind is unavailable")
        if not self.current(event) or not isinstance(prepared, PreparedCompanionInput):
            raise ValueError("Memory reference input is unavailable")
        if not memories:
            return ()
        domain = self.authority.domain(event)
        grant_source = (
            prepared.execution.source_refs[0]
            if prepared.execution is not None and prepared.execution.source_refs
            else None
        )
        items = await self._collect_specs(
            event,
            memories,
            kind=kind,
            prepared=prepared,
            domain=domain,
            grant_source=grant_source,
        )
        specs = [item for item in items if isinstance(item, dict)]
        statuses = {}
        if specs:
            async with self.sources.database.get_db() as session:
                await session.execute(text("BEGIN"))
                self.sources.share_source_validation_rows(session)
                statuses = await self._precheck_specs_in_session(session, event, specs)
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        out = []
        for item in items:
            if isinstance(item, SourceReference):
                out.append(item)
                continue
            status = statuses.get(self._spec_key(event, item), "needs_observe")
            if status == "withdrawn":
                raise ValueError(
                    "Memory interpretation was withdrawn and cannot be restored"
                )
            if status == "duplicate":
                observed_revision = item["revision"]
            else:
                observed = await self.sources.observe_external_source(
                    event,
                    NAMESPACE,
                    item["source_id"],
                    item["payload"],
                    grant_source=item["grant_source"],
                    reject_withdrawn=True,
                )
                observed_revision = observed["revision"]
            if verify:
                actual = await self.sources.read_external_source(
                    event, NAMESPACE, item["source_id"]
                )
                if (
                    actual.get("state") != "available"
                    or actual.get("revision") != observed_revision
                ):
                    raise ValueError(
                        "Self-utterance reference changed before publication"
                        if item["kind"] == SELF_UTTERANCE_KIND
                        else "Memory interpretation changed before reference publication"
                    )
            out.append(
                SourceReference(
                    namespace=NAMESPACE,
                    source_id=item["source_id"],
                    revision=observed_revision,
                    scope=scope,
                    persona_id=persona,
                )
            )
        if (
            specs
            and any(item["kind"] != SELF_UTTERANCE_KIND for item in specs)
            and (
                not self.current(event)
                or self.authority.domain(event) != domain
                or not extends_preparation(
                    event.get_extra("_companion_prepared"), prepared
                )
            )
        ):
            raise ValueError(
                "Memory interpretation changed before reference publication"
            )
        return tuple(out)

    async def close(self):
        """Detach only this exact policy/context owner; shared services stay owned."""
        self._active, self._closed = False, True
        if getattr(self.context, "companion_memory_references", None) is self:
            self.context.companion_memory_references = None
        if self.sources.external_source_policies.get(NAMESPACE) is self:
            self.sources.external_source_policies.pop(NAMESPACE)
