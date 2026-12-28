"""One original-host database, scope and current source-authorization boundary."""

import json
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import replace
from functools import lru_cache

from sqlalchemy import func, literal, select, text
from sqlalchemy.orm import aliased

from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceHead,
    SourceHead,
    SourceRevision,
)
from astrbot.core.exceptions import NativeInputRecalled
from astrbot.core.source_manager import _UniqueChecksList

from .evidence import IntentionGrant, PreparedCompanionInput, PreparedSource
from .memory_references import revision_invalidates
from .settings import capability_enabled, configured_flag, memory_scope_enabled
from .temporal import timestamp

_NON_SAYABLE_LEVELS = frozenset(
    {
        "never",
        "forbidden",
        "do_not_say",
        "blocked",
        "restricted",
        "unsayable",
        "prohibited",
    }
)
_INJECTION_BLOCKED_SAYABILITY = frozenset(
    {
        "internal_only",
        "no_injection",
        "do_not_mention",
        "silent",
    }
)
_PRIVATE_ONLY_SAYABILITY = frozenset(
    {
        "private_only",
        "owner_only",
        "dm_only",
        "owner_private",
    }
)
NON_VERIFIED_REALITY_LEVELS = frozenset(
    {
        "dream",
        "speculation",
        "hypothesis",
        "inferred",
        "inference",
        "rumor",
        "unverified",
        "fiction",
        "roleplay",
        "imagined",
    }
)


def is_non_firsthand_reality(payload) -> bool:
    """Return True when a payload carries a non-firsthand/unverified reality_level."""
    if not isinstance(payload, Mapping):
        return False
    raw = payload.get("reality_level")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().casefold() in NON_VERIFIED_REALITY_LEVELS
    return False


def legacy_memory_available(
    payload,
    *,
    now=None,
    for_injection: bool = False,
    is_private: bool | None = None,
) -> bool:
    """Apply original validity and sayability rules at direct, derived, and injection reads.

    Non-firsthand ``reality_level`` values (e.g. ``dream``, ``speculation``,
    ``hypothesis``, ``inferred``) remain readable so they are never silently
    erased, while downstream projection/scoring preserves their epistemic grade.
    """
    if not isinstance(payload, Mapping):
        return False
    raw_sayability = payload.get("sayability")
    if isinstance(raw_sayability, str) and raw_sayability.strip():
        say = raw_sayability.strip().casefold()
        if say in _NON_SAYABLE_LEVELS:
            return False
        if for_injection and say in _INJECTION_BLOCKED_SAYABILITY:
            return False
        if say in _PRIVATE_ONLY_SAYABILITY and is_private is False:
            return False
    if not payload.get("_legacy_import"):
        return True
    now_ts = time.time() if now is None else timestamp(now)
    if now_ts is None:
        now_ts = time.time()
    valid_from, valid_to = payload.get("valid_from"), payload.get("valid_to")
    start, end = timestamp(valid_from), timestamp(valid_to)
    return not (
        valid_from
        and (start is None or start > now_ts)
        or valid_to
        and (end is None or end <= now_ts)
    )


def _event_is_private(event) -> bool | None:
    if event is None:
        return None
    get_group_id = getattr(event, "get_group_id", None)
    if callable(get_group_id):
        return not bool(get_group_id())
    return None


def _call_legacy_available(
    authority,
    payload,
    *,
    now=None,
    for_injection: bool = False,
    is_private: bool | None = None,
) -> bool:
    fn = getattr(authority, "_legacy_memory_available", None)
    if not callable(fn):
        return legacy_memory_available(
            payload, now=now, for_injection=for_injection, is_private=is_private
        )
    try:
        return bool(
            fn(
                payload,
                now=now,
                for_injection=for_injection,
                is_private=is_private,
            )
        )
    except TypeError:
        return bool(fn(payload))


@lru_cache(maxsize=256)
def _format_domain(scope: str, persona: str) -> str:
    parts = json.loads(scope)
    parts.insert(3, persona)
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def _scope_from_domain(domain: str) -> str | None:
    try:
        parts = json.loads(domain)
    except (TypeError, ValueError):
        return None
    if not isinstance(parts, list) or len(parts) != 6:
        return None
    return json.dumps([*parts[:3], *parts[4:]], ensure_ascii=False, separators=(",", ":"))


def _chunked(items, size: int = 400):
    """Yield bounded chunks from any sequence/set for safe SQLite IN clauses."""
    seq = list(items)
    for start in range(0, len(seq), size):
        yield seq[start : start + size]


async def domain_derivation_available(
    session,
    domain: str,
    payload,
    *,
    now=None,
    for_injection: bool = True,
    is_private: bool | None = None,
    authority=None,
    event=None,
) -> bool:
    """Validate legacy validity, sayability, and recursive derivations for a domain record.

    Used by background readers (e.g. autonomous life, diaries) that read committed
    interpretations without a live user event, as well as event-bound readers.
    Fails closed on expired legacy items, non-sayable flags, retracted/scrubbed
    upstream memories, or revoked native/external sources.
    """
    if not isinstance(payload, Mapping):
        return False
    if not _call_legacy_available(
        authority,
        payload,
        now=now,
        for_injection=for_injection,
        is_private=is_private,
    ):
        return False
    has_derivation = payload.get("_derivation") is not None
    has_retained = payload.get("_retained_thought") is not None
    if not has_derivation and not has_retained:
        return True
    if event is not None:
        dep_check = getattr(authority, "_interpretation_dependencies_available", None)
        if not callable(dep_check):
            return False
        return bool(await dep_check(session, event, payload, for_injection=for_injection))
    if has_retained:
        return False
    scope = _scope_from_domain(domain)
    if not scope:
        return False
    try:
        domain_parts = json.loads(domain)
        target_tail = domain_parts[-1]
    except (TypeError, ValueError, IndexError):
        return False
    pending = [(0, payload.get("_derivation"))]
    graph: dict = {}
    native: set[tuple[str, str]] = set()
    external: list[dict] = []
    timeline_messages: set[str] = set()
    while pending:
        missing: dict[str, set[tuple[str, str, int]]] = {}
        for node, derived in pending:
            if not isinstance(derived, Mapping):
                return False
            memory_refs = derived.get("memory", [])
            other_refs = derived.get("external", [])
            native_refs = derived.get("native", [])
            if (
                not isinstance(memory_refs, list)
                or not isinstance(other_refs, list)
                or not isinstance(native_refs, list)
            ):
                return False
            edges = graph.setdefault(node, set())
            external.extend(other_refs)
            for ref in native_refs:
                if (
                    not isinstance(ref, Mapping)
                    or not isinstance(ref.get("message_id"), str)
                    or not ref["message_id"]
                    or not isinstance(ref.get("revision"), str)
                    or not ref["revision"]
                ):
                    return False
                native.add((ref["message_id"], ref["revision"]))
            for ref in memory_refs:
                if (
                    not isinstance(ref, Mapping)
                    or ref.get("kind")
                    not in (
                        "memory",
                        "core_memory",
                        "companion_dossier",
                        "retained_relationship",
                        "retained_identity",
                        "retained_timeline",
                    )
                    or not isinstance(ref.get("id"), str)
                    or not ref["id"]
                    or type(ref.get("revision")) is not int
                    or ref["revision"] < 1
                ):
                    return False
                key = (ref["kind"], ref["id"], ref["revision"])
                edges.add(key)
                if key not in graph:
                    missing.setdefault(key[0], set()).add(key)
        pending = []
        for kind, keys in missing.items():
            keys.difference_update(graph)
            if not keys:
                continue
            identities = sorted({identity for _, identity, _ in keys})
            rows = []
            for batch in _chunked(identities, 400):
                chunk_rows = (
                    await session.execute(
                        select(
                            CompanionHead.entry_id,
                            CompanionHead.revision,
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
                            CompanionHead.domain == domain,
                            CompanionHead.kind == kind,
                            CompanionHead.allowed,
                            CompanionHead.entry_id.in_(batch),
                        )
                    )
                ).all()
                rows.extend(chunk_rows)
            by_identity = {
                entry_id: (revision, source_refs, raw_payload)
                for entry_id, revision, source_refs, raw_payload in rows
            }
            if set(by_identity) != set(identities):
                return False
            bumped = []
            for _k, identity, ref_revision in keys:
                head_revision = by_identity[identity][0]
                if head_revision < ref_revision:
                    return False
                if head_revision > ref_revision:
                    bumped.append((identity, ref_revision, head_revision))
            if bumped:
                bumped_ids = sorted({identity for identity, _, _ in bumped})
                min_rev = min(ref_rev for _, ref_rev, _ in bumped)
                inter_rows = []
                for batch in _chunked(bumped_ids, 300):
                    chunk_rows = (
                        await session.execute(
                            select(
                                CompanionRevision.entry_id,
                                CompanionRevision.revision,
                                CompanionRevision.payload,
                            ).where(
                                CompanionRevision.domain == domain,
                                CompanionRevision.kind == kind,
                                CompanionRevision.entry_id.in_(batch),
                                CompanionRevision.revision >= min_rev,
                            )
                        )
                    ).all()
                    inter_rows.extend(chunk_rows)
                revs_by_id: dict[str, list[tuple[int, str]]] = {}
                for entry_id, rev_no, rev_payload in inter_rows:
                    revs_by_id.setdefault(entry_id, []).append((rev_no, rev_payload))
                for identity, ref_revision, head_revision in bumped:
                    entry_revs = revs_by_id.get(identity, [])
                    if not any(r == head_revision for r, _ in entry_revs):
                        return False
                    if any(
                        r >= ref_revision
                        and revision_invalidates(
                            rev_payload,
                            marker_revision=r,
                            ref_revision=ref_revision,
                        )
                        for r, rev_payload in entry_revs
                    ):
                        return False
            for _k, identity, ref_revision in sorted(keys):
                _rev, raw_source_refs, raw_payload = by_identity[identity]
                try:
                    content = json.loads(raw_payload)
                    parsed_refs = json.loads(raw_source_refs or "[]")
                except (TypeError, ValueError):
                    return False
                if not isinstance(content, Mapping) or not isinstance(parsed_refs, list):
                    return False
                if not _call_legacy_available(
                    authority,
                    content,
                    now=now,
                    for_injection=for_injection,
                    is_private=is_private,
                ):
                    return False
                if kind in ("retained_timeline", "retained_relationship"):
                    for field in ("message_id", "timeline_message_id"):
                        msg_id = content.get(field)
                        if isinstance(msg_id, str) and msg_id:
                            timeline_messages.add(msg_id)
                if kind == "core_memory" and content.get("target_id") != target_tail:
                    return False
                for ref in parsed_refs:
                    if (
                        not isinstance(ref, Mapping)
                        or not isinstance(ref.get("message_id"), str)
                        or not isinstance(ref.get("revision"), str)
                    ):
                        return False
                    native.add((ref["message_id"], ref["revision"]))
                pending.append(((kind, identity, ref_revision), content.get("_derivation", {})))
    remaining = {node: set(edges) for node, edges in graph.items()}
    while remaining:
        leaves = {node for node, edges in remaining.items() if not edges}
        if not leaves:
            return False
        remaining = {
            node: edges - leaves for node, edges in remaining.items() if node not in leaves
        }
    native_ids = sorted({identity for identity, _ in native})
    heads = {}
    for start in range(0, len(native_ids), 400):
        rows = await session.execute(
            select(SourceHead).where(
                SourceHead.scope == scope,
                SourceHead.source_id.in_(native_ids[start : start + 400]),
            )
        )
        heads.update((source.source_id, source) for source in rows.scalars())
    for msg_id, rev in native:
        head = heads.get(msg_id)
        if (
            head is None
            or not head.allowed
            or head.conflicted
            or head.revision != rev
        ):
            return False
    if timeline_messages:
        for batch in _chunked(sorted(timeline_messages), 400):
            source_heads = (
                await session.execute(
                    select(SourceHead).where(
                        SourceHead.scope == scope,
                        SourceHead.source_id.in_(batch),
                    )
                )
            ).scalars()
            if any(not sh.allowed or sh.conflicted for sh in source_heads):
                return False
    external_keys = set()
    for ref in external:
        if (
            not isinstance(ref, Mapping)
            or ref.get("scope") != scope
            or ref.get("persona_id", domain_parts[3]) != domain_parts[3]
            or not all(
                isinstance(ref.get(k), str) and ref[k]
                for k in ("namespace", "source_id", "revision")
            )
        ):
            return False
        external_keys.add((ref["namespace"], ref["source_id"], ref["revision"]))
    if external_keys:
        from sqlalchemy import tuple_

        keys = sorted(external_keys)
        for start in range(0, len(keys), 200):
            batch = keys[start : start + 200]
            statement = select(ExternalSourceHead.source_id).where(
                ExternalSourceHead.scope == scope,
                ExternalSourceHead.allowed,
                tuple_(
                    ExternalSourceHead.namespace,
                    ExternalSourceHead.source_id,
                    ExternalSourceHead.revision,
                ).in_(batch),
            )
            if len((await session.execute(statement)).all()) != len(batch):
                return False
    return True


class SourceSnapshotChanged(RuntimeError):
    """A committed write invalidated a source snapshot during projection."""


class CompanionAuthority:
    """Bind all companion consumers to the current host source owner."""

    def __init__(self, context):
        self.context = context
        self.sources = context.sources
        self.database = self.sources.database

    def domain(self, event):
        """Bind one physical account/window to the host's explicit selection.

        Args:
            event: Original event after the host has resolved its selected persona.

        Returns:
            A stable domain key, including the host's explicit no-persona sentinel,
            distinct from display names and model payloads.

        Raises:
            ValueError: Account, window or selected persona is unknown.
        """
        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        if scope is None or not isinstance(persona, str) or not persona:
            raise ValueError("Companion state requires an actual selected persona")
        return _format_domain(scope, persona)

    async def prepare(self, event, *, source_ids=(), nearby_refs=()):
        """Freeze only source revisions actually available to the current model.

        Args:
            event: Host event with the selected persona and source-write barrier.
            source_ids: Additional exact IDs selected by the trusted context assembler.
            nearby_refs: Optional exact earlier group messages selected during admission.

        Returns:
            Immutable evidence for optional feedback from this generation.

        Raises:
            NativeInputRecalled: A requested platform source was recalled.
            ValueError: Any requested source is unavailable or has no actual identity.
        """
        domain = self.domain(event)
        current = str(event.message_obj.message_id or "")
        if not current or current == "0":
            raise ValueError("Companion input requires an actual current source")
        records = []
        for identifier in dict.fromkeys((current, *source_ids)):
            original = await self.context.read_source(identifier, event=event)
            state = original.get("state")
            if state == "revoked":
                raise NativeInputRecalled("Companion input source was recalled")
            if state != "available":
                raise ValueError("Companion input source is unavailable")
            records.append(PreparedSource.from_source(identifier, original))
        if nearby_refs:
            required = {item.message_id for item in records}
            refs = [ref for ref in nearby_refs if ref[0] not in required]
            async with self.database.get_db() as session:
                share = getattr(self.sources, "share_source_validation_rows", None)
                if callable(share):
                    share(session)
                nearby = await self.sources.read_many_in_session(session, event, refs)
            records.extend(
                PreparedSource.from_source(identifier, nearby[identifier, revision])
                for identifier, revision in refs
                if nearby[identifier, revision].get("state") == "available"
            )
        return PreparedCompanionInput(domain, current, tuple(records))

    async def prepare_wake(self, event, grant, *, review_memory=False):
        """Prepare exact original evidence for a real claimed technical execution.

        Args:
            event: Host-owned technical target event with the current selected persona.
            grant: Immutable actual claim, never a decoded model field.
            review_memory: Include bounded recent eligible text for this generation.

        Returns:
            Prepared evidence with an execution authority, without adding a user source.

        Raises:
            ValueError: The grant, current target or source authorization is invalid.
        """
        if (
            not isinstance(grant, IntentionGrant)
            or grant.domain != self.domain(event)
            or event.get_extra("companion_technical_wake") is not grant
        ):
            raise ValueError("Technical wake has no actual owned execution grant")
        records = []
        for identifier, revision in grant.source_refs:
            source = await self.context.read_source(
                identifier, event=event, revision=revision
            )
            if source.get("state") != "available":
                raise ValueError("Technical wake source is unavailable")
            records.append(PreparedSource.from_source(identifier, source))
        prepared = PreparedCompanionInput(
            grant.domain, str(event.message_obj.message_id), tuple(records), grant
        )
        async with self._feedback_transaction(event, prepared, []) as (session, _):
            if review_memory:
                recent = await self.recent_memory_sources(
                    session, event, prepared, pending=True
                )
                if recent:
                    prepared = replace(
                        prepared,
                        sources=(*prepared.sources, *(item[0] for item in recent)),
                    )
        return prepared

    async def recent_memory_sources(self, session, event, prepared, *, pending=False):
        """Select recent same-persona text from turns already processed by the bot.

        Args:
            session: Original transaction for the only authorized window.
            event: Current platform event and selected persona.
            prepared: Exact evidence for the live turn or running intention.
            pending: Prefer oldest unreviewed messages for incremental consolidation.

        Returns:
            Up to six messages with their exact binding revision, optional
            reflection and binding kind. A plain turn need not have a reflection.
        """
        configuration = getattr(self.context, "companion_configuration", {})
        memory = configuration.get("memory", {})
        actors = {
            item.sender_id
            for item in prepared.sources
            if item.source_kind == "platform_message"
            and item.sender_id != event.get_self_id()
        }
        if prepared.execution is None:
            actors.intersection_update({event.get_sender_id()})
        if (
            not actors
            or self.domain(event) != prepared.domain
            or not capability_enabled(configuration, "memory")
            or not configured_flag(memory, "memory_capture", "enabled")
            or not configured_flag(memory, "memory_capture", "capture_user_messages")
            or not await memory_scope_enabled(session, event, memory, "capture")
            or not await memory_scope_enabled(session, event, memory, "recall")
        ):
            return []
        source_id = func.json_extract(CompanionRevision.source_refs, "$[0].message_id")
        revision = func.json_extract(CompanionRevision.source_refs, "$[0].revision")
        scope = self.sources._scope(event)
        body = func.json_extract(SourceRevision.content, "$.text")
        reviewed = aliased(CompanionHead)
        pending_conditions = (
            (
                ~select(1)
                .where(
                    reviewed.domain == prepared.domain,
                    reviewed.kind == "memory_reviewed",
                    reviewed.entry_id
                    == SourceHead.source_id + literal(":") + SourceHead.revision,
                )
                .exists(),
                func.length(func.trim(body)) > 0,
                func.length(body) <= 900,
            )
            if pending
            else ()
        )
        recent = (
            await session.execute(
                select(
                    SourceHead.source_id,
                    SourceHead.revision,
                    CompanionHead.entry_id,
                    CompanionHead.revision,
                    CompanionHead.kind,
                    literal(None) if pending else CompanionRevision.payload,
                    CompanionRevision.source_refs,
                )
                .select_from(CompanionHead)
                .join(
                    CompanionRevision,
                    (CompanionHead.domain == CompanionRevision.domain)
                    & (CompanionHead.kind == CompanionRevision.kind)
                    & (CompanionHead.entry_id == CompanionRevision.entry_id)
                    & (CompanionHead.revision == CompanionRevision.revision),
                )
                .join(
                    SourceHead,
                    (SourceHead.scope == scope)
                    & (SourceHead.source_id == source_id)
                    & (SourceHead.revision == revision),
                )
                .join(
                    SourceRevision,
                    (SourceRevision.scope == SourceHead.scope)
                    & (SourceRevision.source_id == SourceHead.source_id)
                    & (SourceRevision.revision == SourceHead.revision),
                )
                .where(
                    CompanionHead.domain == prepared.domain,
                    CompanionHead.kind.in_(("reflection", "consolidation_turn")),
                    CompanionHead.allowed,
                    func.json_extract(CompanionRevision.payload, "$.scope") == scope,
                    func.json_array_length(CompanionRevision.source_refs) == 1,
                    SourceHead.allowed,
                    ~SourceHead.conflicted,
                    SourceHead.source_id.not_in(
                        item.message_id for item in prepared.sources
                    ),
                    func.json_extract(SourceRevision.content, "$.sender_id").in_(
                        sorted(actors)
                    ),
                    func.json_extract(SourceRevision.content, "$.source_kind")
                    == "platform_message",
                    *pending_conditions,
                )
                .order_by(
                    CompanionRevision.created_at.asc()
                    if pending
                    else CompanionRevision.created_at.desc(),
                    CompanionRevision.entry_id,
                )
                .limit(3 if pending else 6)
            )
        ).all()
        refs = {}
        from .attribution import corrected_text

        for identity, rev, entry_id, entry_revision, kind, raw, origins in recent:
            reflection = None
            if raw and kind == "reflection":
                reflection = corrected_text(
                    prepared.domain,
                    kind,
                    entry_id,
                    entry_revision,
                    raw,
                    origins,
                    json.loads(raw).get("text"),
                )
                if isinstance(reflection, str):
                    reflection = reflection[:451]
            refs.setdefault(
                (identity, rev), (entry_id, entry_revision, reflection, kind)
            )
        if not refs:
            return []
        records = await self.sources.read_many_in_session(session, event, tuple(refs))
        extra, remaining = [], 900 if pending else 1800
        for ref in refs:
            source = records[ref]
            body = source.get("text", "")
            if (
                source.get("state") == "available"
                and body.strip()
                and len(body) <= remaining
            ):
                extra.append((PreparedSource.from_source(ref[0], source), *refs[ref]))
                remaining -= len(body)
        return extra if self.domain(event) == prepared.domain else []

    @staticmethod
    async def _read_snapshot_authority_stamp(session, scope: str | None):
        """Read trigger-maintained authority/scope versions on this connection.

        Returns ``None`` (failing closed to ``PRAGMA data_version``) whenever
        the stamp tables or triggers are not installed on this database.
        """
        scope_key = scope if isinstance(scope, str) and scope else "__all__"
        try:
            row = (
                await session.execute(
                    text(
                        "SELECT "
                        "(SELECT version FROM _companion_authority_stamp WHERE id = 1), "
                        "COALESCE((SELECT version FROM _companion_scope_stamp WHERE scope = :scope), 0), "
                        "EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'trigger' "
                        "AND name = 'tr_cas_source_heads_update')"
                    ),
                    {"scope": scope_key},
                )
            ).one_or_none()
        except Exception:
            return None
        if row is None or row[0] is None or not row[2]:
            return None
        return (int(row[0]), int(row[1]), scope_key)

    @asynccontextmanager
    async def _feedback_transaction(
        self,
        event,
        prepared,
        proposals,
        *,
        read_only=False,
        check_all_sources=False,
        verify_read_snapshot=False,
    ):
        """Check prepared input within a consistent source-authority snapshot.

        Args:
            event: Actual current event and selected persona.
            prepared: Frozen evidence made available in this generation.
            proposals: One voluntary interpretation batch.
            read_only: Read without reserving the SQLite writer or committing changes.
            check_all_sources: Also validate every original input in the same snapshot.
            verify_read_snapshot: Reject a read-only projection when another
                connection commits before its snapshot has been closed.

        Yields:
            The original host transaction and its exact prepared-source index.

        Raises:
            ValueError: Ownership or the current trigger is no longer valid.
            SourceSnapshotChanged: The optimistic read needs a fresh authorization check.
        """
        if verify_read_snapshot and not read_only:
            raise ValueError("Snapshot verification requires a read-only transaction")
        if (
            not isinstance(prepared, PreparedCompanionInput)
            or prepared.domain != self.domain(event)
            or prepared.current_id != str(event.message_obj.message_id)
            or not isinstance(proposals, list)
        ):
            raise ValueError("Feedback does not match the prepared input")
        evidence = {item.message_id: item for item in prepared.sources}
        recalled = None
        changed = False
        async with AsyncExitStack() as stack:
            if read_only:
                # A WAL reader can still see the old revision after a recall commits.
                scope = self.sources._scope(event)
                grant = prepared.execution
                references = [(scope, source_id) for source_id in evidence]
                if isinstance(grant, IntentionGrant):
                    references.extend(
                        (scope, source_id) for source_id, _ in grant.source_refs
                    )
                recalled = stack.enter_context(self.sources.watch_recalls(references))
            session = await stack.enter_async_context(self.database.get_db())
            version = (
                await session.scalar(text("PRAGMA data_version"))
                if verify_read_snapshot
                else None
            )
            await session.execute(text("BEGIN" if read_only else "BEGIN IMMEDIATE"))
            if read_only and getattr(session, "sync_session", None) is not None:
                share = getattr(self.sources, "share_source_validation_rows", None)
                if callable(share):
                    share(session)
            if prepared.execution is None:
                current = evidence.get(prepared.current_id)
                records = {}
                if check_all_sources and len(prepared.sources) > 1:
                    refs = [
                        (item.message_id, item.revision) for item in prepared.sources
                    ]
                    records = await self.sources.read_many_in_session(
                        session, event, refs, states_only=True
                    )
                    trigger = (
                        records.get((current.message_id, current.revision), {})
                        if current
                        else {}
                    )
                else:
                    trigger = (
                        await self.sources.read_in_session(
                            session,
                            event,
                            prepared.current_id,
                            revision=current.revision,
                        )
                        if current is not None
                        else {}
                    )
                if trigger.get("state") == "revoked":
                    raise NativeInputRecalled(
                        "Current generation source is no longer available"
                    )
                if trigger.get("state") != "available":
                    raise ValueError("Current generation source is no longer available")
                if any(
                    record.get("state") != "available" for record in records.values()
                ):
                    raise ValueError("Prepared input source is unavailable")
            else:
                grant = prepared.execution
                if (
                    not isinstance(grant, IntentionGrant)
                    or grant.domain != prepared.domain
                ):
                    raise ValueError("Technical execution has no actual owned grant")
                head = await session.get(
                    CompanionHead, (prepared.domain, "intention", grant.intent_id)
                )
                record = (
                    await session.get(
                        CompanionRevision,
                        (prepared.domain, "intention", grant.intent_id, head.revision),
                    )
                    if head
                    else None
                )
                payload = json.loads(record.payload) if record else {}
                if (
                    event.get_extra("companion_technical_wake") is not grant
                    or not head
                    or not head.allowed
                    or payload.get("state") != "running"
                    or payload.get("run_token") != grant.run_token
                    or payload.get("definition_revision") != grant.definition_revision
                    or tuple(
                        (ref["message_id"], ref["revision"])
                        for ref in json.loads(record.source_refs)
                    )
                    != grant.source_refs
                ):
                    raise ValueError("Technical execution grant is stale or cancelled")
                if not await self._interpretation_dependencies_available(
                    session, event, payload
                ):
                    raise ValueError(
                        "Technical execution interpretation source changed"
                    )
                refs = tuple(
                    dict.fromkeys(
                        (
                            *grant.source_refs,
                            *(
                                (item.message_id, item.revision)
                                for item in prepared.sources
                            ),
                        )
                    )
                )
                states = await self.sources.read_many_in_session(
                    session, event, refs, states_only=True
                )
                if any(
                    source.get("state") != "available" for source in states.values()
                ):
                    raise ValueError(
                        "Technical execution source is no longer available"
                    )
            yield session, evidence
            if verify_read_snapshot:
                # Capture trigger-maintained authority/scope counters inside the
                # read snapshot before releasing it; if an unrelated table
                # (e.g. provider_stats or another scope's clean insert) bumped
                # PRAGMA data_version, we avoid discarding valid read work and
                # escalating to a serialized BEGIN IMMEDIATE write lock.
                stamp_before = await self._read_snapshot_authority_stamp(
                    session, scope
                )
                # End the SQLite snapshot while holding the same pooled connection.
                # A data_version read inside the snapshot still sees its old value.
                await session.execute(text("ROLLBACK"))
                changed = await session.scalar(text("PRAGMA data_version")) != version
                if changed and stamp_before is not None:
                    stamp_after = await self._read_snapshot_authority_stamp(
                        session, scope
                    )
                    if stamp_after is not None and stamp_after == stamp_before:
                        changed = False
            elif not read_only:
                await session.commit()
        if recalled is not None and recalled.is_set():
            raise NativeInputRecalled("Prepared source was recalled during validation")
        if changed:
            raise SourceSnapshotChanged(
                "Source authority changed during history projection"
            )

    async def _prime_derivations(self, session, event, decoded):
        """Batch exact pointers only. Never export policy decisions across roots."""
        from astrbot.core.agent.message import SourceReference

        from .memory_references import NAMESPACE

        scope = self.sources._scope(event)
        persona = event.get_extra("_trace_persona_id")
        if not scope or not persona:
            return
        # Canonicalize immutable identity strings only inside this domain and
        # batch. Keep separate mutable dictionaries, exact revision pairs,
        # duplicate edges, ordering and all other fields in projected payloads.
        native, external = {}, set()
        revisions = {}
        for _, _, payload, _ in decoded:
            derived = payload.get("_derivation")
            if not isinstance(derived, dict):
                continue
            local = derived.get("native")
            if isinstance(local, list):
                for item in local:
                    if not isinstance(item, dict):
                        continue
                    identifier = item.get("message_id")
                    revision = item.get("revision")
                    if isinstance(identifier, str):
                        item["message_id"] = native.setdefault(identifier, identifier)
                    if isinstance(revision, str):
                        item["revision"] = revisions.setdefault(revision, revision)
            refs = derived.get("external")
            if isinstance(refs, list):
                for item in refs:
                    if (
                        isinstance(item, dict)
                        and item.get("scope") == scope
                        and item.get("persona_id") == persona
                        and item.get("namespace") == NAMESPACE
                        and all(
                            isinstance(item.get(k), str) and item[k]
                            for k in ("source_id", "revision")
                        )
                    ):
                        external.add((NAMESPACE, item["source_id"], item["revision"]))
        await self.sources.prime_native_rows(session, scope, native)
        if len(external) > 1:
            await self.sources._prefetch_external_rows(
                session, scope, persona, external
            )
            policy = self.sources.external_source_policies.get(NAMESPACE)
            prefetch = getattr(policy, "prefetch_in_session", None)
            if callable(prefetch):
                await prefetch(
                    session,
                    event,
                    [
                        SourceReference(
                            scope=scope,
                            persona_id=persona,
                            namespace=ns,
                            source_id=sid,
                            revision=rev,
                        )
                        for ns, sid, rev in external
                    ],
                )

    async def _authorized_records(
        self,
        session,
        event,
        kind,
        *,
        entry_id=None,
        entry_ids=None,
        limit=None,
        order_by=(),
        for_injection=False,
    ):
        """Read one authorized revision snapshot for memory, affect and diary.

        Args:
            session: Original database read transaction.
            event: Runtime-selected persona and physical window.
            kind: Companion interpretation category.
            entry_id: Optional exact entry for point reads without scanning other records.
            entry_ids: Optional trusted batch of exact entries, mutually exclusive
                with entry_id; authorization and provenance are still fresh.
            limit: Optional trusted pre-authorization scan bound for a consumer.
            order_by: Trusted original database ordering, never model-supplied SQL.

        Returns:
            Current retained rows, decoded interpretation and authorized citations.
        """
        if entry_id is not None and entry_ids is not None:
            raise ValueError("Choose a single entry or a batch of exact entries")
        if not session.in_transaction():
            await session.execute(text("BEGIN"))
            share = getattr(self.sources, "share_source_validation_rows", None)
            if kind in ("diary", "reflection") and callable(share):
                share(session)
        meter = (
            session.info.get("projection_timing")
            if kind in ("memory", "diary")
            else None
        )
        if meter:
            started = time.perf_counter()
        domain = self.domain(event)
        base_stmt = (
            select(CompanionHead, CompanionRevision)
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
                CompanionHead.allowed,
                *(
                    [CompanionHead.entry_id == entry_id]
                    if entry_id is not None
                    else []
                ),
            )
        )
        if entry_ids is not None:
            unique_ids = list(dict.fromkeys(entry_ids))
            if not unique_ids:
                rows = []
            elif len(unique_ids) <= 400 or order_by or limit is not None:
                # One ordered query is required for a global LIMIT. Use a
                # single JSON bind above the portable SQLite parameter budget.
                ids = unique_ids
                if len(unique_ids) > 400:
                    ids = select(
                        func.json_each(json.dumps(unique_ids, ensure_ascii=False))
                        .table_valued("value")
                        .c.value
                    )
                rows = (
                    await session.execute(
                        base_stmt.where(CompanionHead.entry_id.in_(ids))
                        .order_by(*order_by)
                        .limit(limit)
                    )
                ).all()
            else:
                rows = []
                for batch in _chunked(unique_ids, 400):
                    stmt = base_stmt.where(CompanionHead.entry_id.in_(batch))
                    rows.extend((await session.execute(stmt)).all())
        else:
            rows = (
                await session.execute(base_stmt.order_by(*order_by).limit(limit))
            ).all()
        if meter:
            meter.elapsed(f"{kind}_rows_ms", started)
            meter.values[f"{kind}_rows"] += len(rows)
            started = time.perf_counter()
        decoded_cache = (
            self.sources.source_validation_rows(session, "derived_memory_decoded")
            if getattr(self.sources, "source_validation_rows", None)
            else None
        )
        decoded = []
        for head, record in rows:
            dkey = (domain, kind, head.entry_id, record.revision)
            if decoded_cache is not None and dkey in decoded_cache:
                parsed_payload, parsed_refs = decoded_cache[dkey]
            else:
                parsed_payload = json.loads(record.payload)
                parsed_refs = json.loads(record.source_refs)
                if decoded_cache is not None:
                    decoded_cache[dkey] = (parsed_payload, parsed_refs)
            decoded.append((head, record, parsed_payload, parsed_refs))
        refs = tuple(
            dict.fromkeys(
                (ref["message_id"], ref["revision"])
                for _head, _record, _payload, references in decoded
                for ref in references
            )
        )
        if meter:
            meter.elapsed(f"{kind}_decode_ms", started)
            started = time.perf_counter()
        if len(decoded) > 1 and getattr(self.sources, "source_validation_rows", None):
            shared = self.sources.source_validation_rows(session, "derived_memory")
            if shared is not None:
                for head, record, _, _refs in decoded:
                    shared[domain, kind, head.entry_id] = (
                        head.entry_id,
                        record.revision,
                        record.source_refs,
                        record.payload,
                    )
                if (
                    kind == "memory"
                    and entry_id is None
                    and entry_ids is None
                    and limit is None
                ):
                    cited_sids = self.sources.source_validation_rows(
                        session, "current_memory_cited_sids"
                    )
                    if cited_sids is not None:
                        sids = {
                            str(ref["message_id"])
                            for _h, _r, _p, references in decoded
                            for ref in references
                            if isinstance(ref, Mapping) and ref.get("message_id")
                        }
                        cited_sids[domain] = sids
                await self._prime_derivations(session, event, decoded)
                # Pre-fetch bumped ancestor revision rows in one chunked query
                # per kind instead of one query per root during the validation loop.
                versions_by_id = self.sources.source_validation_rows(
                    session, "derivation_versions_by_id"
                )
                if versions_by_id is not None:
                    bumped_needed: dict[str, dict[str, int]] = {}
                    for _h, _r, payload, _refs in decoded:
                        derived = payload.get("_derivation")
                        if not isinstance(derived, dict):
                            continue
                        mem_refs = derived.get("memory")
                        if not isinstance(mem_refs, list):
                            continue
                        for dref in mem_refs:
                            if (
                                not isinstance(dref, dict)
                                or not isinstance(dref.get("kind"), str)
                                or not isinstance(dref.get("id"), str)
                                or type(dref.get("revision")) is not int
                                or dref["revision"] < 1
                            ):
                                continue
                            dkind = dref["kind"]
                            did = dref["id"]
                            drev = dref["revision"]
                            head_row = shared.get((domain, dkind, did))
                            if head_row is None or head_row[1] <= drev:
                                continue
                            cached_ver = versions_by_id.get((domain, dkind, did))
                            if cached_ver is not None and cached_ver[0] <= drev:
                                continue
                            kind_map = bumped_needed.setdefault(dkind, {})
                            prev = kind_map.get(did)
                            if prev is None or drev < prev:
                                kind_map[did] = drev
                    for dkind, id_min_map in bumped_needed.items():
                        fetch_min_rev = min(id_min_map.values())
                        to_fetch_ids = sorted(id_min_map)
                        fetched_by_id: dict[str, list[tuple[int, str]]] = {
                            ident: [] for ident in to_fetch_ids
                        }
                        for batch in _chunked(to_fetch_ids, 300):
                            inter_rows = (
                                await session.execute(
                                    select(
                                        CompanionRevision.entry_id,
                                        CompanionRevision.revision,
                                        CompanionRevision.payload,
                                    ).where(
                                        CompanionRevision.domain == domain,
                                        CompanionRevision.kind == dkind,
                                        CompanionRevision.entry_id.in_(batch),
                                        CompanionRevision.revision >= fetch_min_rev,
                                    )
                                )
                            ).all()
                            for eid, rev_no, rev_payload in inter_rows:
                                fetched_by_id.setdefault(eid, []).append(
                                    (rev_no, rev_payload)
                                )
                        for ident, entry_revs in fetched_by_id.items():
                            versions_by_id[(domain, dkind, ident)] = (
                                fetch_min_rev,
                                entry_revs,
                            )
        if meter:
            meter.elapsed(f"{kind}_prime_ms", started)
            started = time.perf_counter()
        record_source_timing = getattr(
            self.sources, "_record_source_graph_timing", None
        )
        bind_call_memo = getattr(self.sources, "_bind_call_memo", None)
        memo_cm = (
            bind_call_memo(session, None)
            if callable(bind_call_memo)
            else nullcontext(
                (
                    {
                        "delivery_ok": {},
                        "delivery_hits": 0,
                        "ext_resolved": {},
                        "verified_subgraphs": {},
                        "verified_nodes": {},
                        "deps_ok": {},
                        "stats": {
                            "nodes": set(),
                            "ref_occurrences": 0,
                            "raw_rows_read": 0,
                            "cache_hits": 0,
                            "policy_calls": 0,
                        },
                    },
                    True,
                )
            )
            if callable(record_source_timing)
            else nullcontext((None, False))
        )
        call_memo, own_memo = memo_cm.__enter__()
        try:
            if refs:
                if call_memo is not None:
                    try:
                        checked = await self.sources.read_many_in_session(
                            session,
                            event,
                            refs,
                            states_only=True,
                            _call_memo=call_memo,
                        )
                    except TypeError:
                        checked = await self.sources.read_many_in_session(
                            session, event, refs, states_only=True
                        )
                else:
                    checked = await self.sources.read_many_in_session(
                        session, event, refs, states_only=True
                    )
            else:
                checked = {}
            if meter:
                meter.elapsed(f"{kind}_native_ms", started)
                started = time.perf_counter()
            if self.domain(event) != domain:
                return []
            retained = []
            is_private = _event_is_private(event)
            visiting = session.info.setdefault("companion_derivation_visiting", set())
            epoch_before_loop = session.info.get("_delivery_check_epoch", 0)
            # Only skip re-validating native refs whose entire reachable ancestor
            # chain in this pinned read transaction has no mutable withdrawal_refs
            # or external_dependencies and is already confirmed available/acyclic.
            native_cache = (
                self.sources.source_validation_rows(session, "native")
                if getattr(self.sources, "source_validation_rows", None)
                else None
            )
            native_decoded_cache = (
                self.sources.source_validation_rows(session, "native_decoded")
                if getattr(self.sources, "source_validation_rows", None)
                else None
            )
            scope_for_precheck = self.sources._scope(event)
            prevalidated_native = None
            native_is_pure = None
            if (
                checked
                and native_cache is not None
                and native_decoded_cache is not None
                and scope_for_precheck
            ):
                prevalidated_native = set()
                pure_memo: dict[tuple[str, str], bool] = {}

                def _is_pure_immutable_native(nid: str, nrev: str) -> bool:
                    cached_pure = pure_memo.get((nid, nrev))
                    if cached_pure is not None:
                        return cached_pure
                    # Iterative post-order DFS with cycle rejection and memoization.
                    stack: list[tuple[str, str, bool]] = [(nid, nrev, False)]
                    active_path: set[tuple[str, str]] = set()
                    while stack:
                        cid, crev, expanded = stack.pop()
                        ckey = (cid, crev)
                        if expanded:
                            active_path.discard(ckey)
                            nrow = native_cache.get((scope_for_precheck, cid))
                            parsed_n = native_decoded_cache.get(
                                (scope_for_precheck, cid, crev)
                            )
                            if not nrow or parsed_n is None:
                                pure_memo[ckey] = False
                            else:
                                pure_memo[ckey] = all(
                                    pure_memo.get((pid, prev), False)
                                    for pid, prev in parsed_n[1]
                                )
                            continue
                        if ckey in pure_memo:
                            continue
                        if ckey in active_path:
                            return False
                        nrow = native_cache.get((scope_for_precheck, cid))
                        if not nrow:
                            pure_memo[ckey] = False
                            continue
                        nhead = nrow[0]
                        if (
                            nhead is None
                            or not nhead.allowed
                            or nhead.conflicted
                            or nhead.revision != crev
                        ):
                            pure_memo[ckey] = False
                            continue
                        parsed_n = native_decoded_cache.get(
                            (scope_for_precheck, cid, crev)
                        )
                        if parsed_n is None:
                            pure_memo[ckey] = False
                            continue
                        n_payload, n_parents = parsed_n
                        if (
                            "withdrawal_refs" in n_payload
                            or n_payload.get("external_dependencies", []) != []
                        ):
                            pure_memo[ckey] = False
                            continue
                        if not n_parents:
                            pure_memo[ckey] = True
                            continue
                        active_path.add(ckey)
                        stack.append((cid, crev, True))
                        for pid, prev in n_parents:
                            if (pid, prev) in active_path:
                                return False
                            if (pid, prev) not in pure_memo:
                                stack.append((pid, prev, False))
                    return pure_memo.get((nid, nrev), False)

                native_is_pure = _is_pure_immutable_native
                for ref_pair, ref_state in checked.items():
                    if ref_state.get("state") == "available" and _is_pure_immutable_native(
                        ref_pair[0], ref_pair[1]
                    ):
                        prevalidated_native.add(ref_pair)
            for row in decoded:
                head, record, payload, citations = row
                if not _call_legacy_available(
                    self,
                    payload,
                    for_injection=for_injection,
                    is_private=is_private,
                ):
                    continue
                key = domain, kind, head.entry_id, record.revision
                if key in visiting or not all(
                    checked[(ref["message_id"], ref["revision"])].get("state")
                    == "available"
                    for ref in citations
                ):
                    continue
                visiting.add(key)
                try:
                    if (
                        payload.get("_derivation") is None
                        and payload.get("_retained_thought") is None
                    ) or await self._interpretation_dependencies_available(
                        session,
                        event,
                        payload,
                        for_injection=for_injection,
                        _prevalidated_native=(
                            prevalidated_native
                            if session.info.get("_delivery_check_epoch", 0)
                            == epoch_before_loop
                            and self.sources._scope(event) == scope_for_precheck
                            and self.domain(event) == domain
                            and native_cache is not None
                            and self.sources.source_validation_rows(session, "native")
                            is native_cache
                            else None
                        ),
                        _native_is_pure=native_is_pure,
                        _call_memo=call_memo,
                    ):
                        if kind in ("diary", "reflection"):
                            from .attribution import projected

                            row = (head, record, projected(record, payload), citations)
                        retained.append(row)
                finally:
                    visiting.remove(key)
            if meter:
                meter.elapsed(f"{kind}_dependencies_ms", started)
            return retained if self.domain(event) == domain else []
        finally:
            try:
                if (
                    own_memo
                    and call_memo is not None
                    and callable(record_source_timing)
                ):
                    cstats = call_memo["stats"]
                    if (
                        cstats["nodes"]
                        or cstats["ref_occurrences"]
                        or cstats["raw_rows_read"]
                        or cstats["cache_hits"]
                        or cstats["policy_calls"]
                    ):
                        record_source_timing(event, cstats)
            finally:
                memo_cm.__exit__(None, None, None)

    def _legacy_memory_available(
        self,
        payload,
        *,
        now=None,
        for_injection=False,
        is_private=None,
    ):
        """Apply original validity and sayability at direct, derived and tool-reference reads.

        Args:
            payload: Current committed interpretation from the original database.
            now: Optional evaluation timestamp (defaults to current wall time).
            for_injection: Whether this read feeds automatic prompt injection.
            is_private: Whether the target window is private/DM (gates ``private_only``).

        Returns:
            Whether the record is permitted by validity window and ``sayability``.
            Non-firsthand ``reality_level`` values (e.g. ``dream``, ``speculation``,
            ``hypothesis``, ``inferred``) remain readable so their epistemic grade
            can be surfaced explicitly rather than silently dropped or promoted.
        """
        return legacy_memory_available(
            payload,
            now=now,
            for_injection=for_injection,
            is_private=is_private,
        )

    async def _interpretation_dependencies_available(
        self,
        session,
        event,
        payload,
        *additional_payloads,
        for_injection=False,
        _prevalidated_native=None,
        _native_is_pure=None,
        _call_memo=None,
        _out_checks=None,
    ):
        """Validate private derivations through the original recursive authorities.

        Args:
            session: Current original database transaction, including recursive reads.
            event: Actual current window and selected persona.
            payload: Stored interpretation; models cannot supply derivation metadata.
            additional_payloads: Other interpretations in the same all-or-nothing
                reference, validated in this same transaction.
            for_injection: Apply automatic injection limits to every ancestor.

        Returns:
            Whether all exact consumed interpretations remain current and authorized.
            The traversal set is transaction-local cycle detection, not a cache.
        """
        record_source_timing = getattr(
            self.sources, "_record_source_graph_timing", None
        )
        bind_call_memo = getattr(self.sources, "_bind_call_memo", None)
        own_memo = False
        active_memo = _call_memo
        native_epoch = session.info.get("_delivery_check_epoch", 0)
        native_owner = (
            self.sources.source_validation_rows(session, "native")
            if _prevalidated_native is not None
            else None
        )
        native_domain = self.domain(event) if native_owner is not None else None
        pending = []
        for root, current_payload in enumerate((payload, *additional_payloads)):
            retained = current_payload.get("_retained_thought")
            if retained is not None:
                owner = getattr(self.context, "companion_retained_state", None)
                if owner is None or not await owner.decision_available(
                    session, event, retained
                ):
                    return False
            dependencies = current_payload.get("_derivation")
            if dependencies is None:
                continue
            if not isinstance(dependencies, dict):
                return False
            pending.append((root, dependencies))
        if not pending:
            return True
        domain = self.domain(event)
        domain_tail = json.loads(domain)[-1]
        is_private = _event_is_private(event)
        references = getattr(self.context, "companion_memory_references", None)
        rows_by_id = self.sources.source_validation_rows(session, "derived_memory")
        decoded_cache = (
            self.sources.source_validation_rows(session, "derived_memory_decoded")
            if rows_by_id is not None
            else None
        )
        inv_cache = (
            self.sources.source_validation_rows(session, "derivation_invalidation")
            if rows_by_id is not None
            else None
        )
        versions_by_id = (
            self.sources.source_validation_rows(session, "derivation_versions_by_id")
            if rows_by_id is not None
            else None
        )
        # Read-only validation snapshots share persisted rows. Each graph still
        # runs its own cycle, exact-revision, source and live-policy checks.
        graph, native, external, kinds = {}, set(), [], set()
        timeline_messages = set()
        needs_references = False
        while pending:
            missing = {}
            for node, derived in pending:
                if not isinstance(derived, dict):
                    return False
                memory, other = derived.get("memory", []), derived.get("external", [])
                native_refs = derived.get("native", [])
                if (
                    not isinstance(memory, list)
                    or not isinstance(other, list)
                    or not isinstance(native_refs, list)
                ):
                    return False
                if (
                    other
                    and rows_by_id is not None
                    and not (
                        bool(event.get_group_id())
                        and bool(event.get_extra("_companion_history_replay"))
                        and bool(event.get_extra("_companion_group_replay"))
                    )
                    and not isinstance(
                        getattr(
                            getattr(event, "message_obj", None), "raw_message", None
                        ),
                        dict,
                    )
                ):
                    from .memory_references import (
                        NAMESPACE,
                        MemoryReferences,
                        continuity_scope,
                    )

                    # An exact continuity pointer requires an actual message actor.
                    # Reject only impossible all-of graphs. Never cache permission.
                    pointers = self.sources.source_validation_rows(
                        session, "continuity_pointers"
                    )
                    if (
                        pointers
                        and type(references) is MemoryReferences
                        and self.sources.external_source_policies.get(NAMESPACE)
                        is references
                        and any(
                            isinstance(ref, dict)
                            and ref.get("namespace") == NAMESPACE
                            and ref.get("scope") == self.sources._scope(event)
                            and ref.get("persona_id")
                            == event.get_extra("_trace_persona_id")
                            and isinstance(ref.get("source_id"), str)
                            and isinstance(ref.get("revision"), str)
                            and (ref["scope"], ref["source_id"], ref["revision"])
                            in pointers
                            for ref in other
                        )
                        and continuity_scope(self, event) is None
                    ):
                        return False
                if memory or other or (isinstance(node, int) and not native_refs):
                    needs_references = True
                    if references is None or not references.current(event):
                        return False
                edges = graph.setdefault(node, set())
                external.extend(other)
                for ref in native_refs:
                    if (
                        not isinstance(ref, dict)
                        or not isinstance(ref.get("message_id"), str)
                        or not ref["message_id"]
                        or not isinstance(ref.get("revision"), str)
                        or not ref["revision"]
                    ):
                        return False
                    native.add((ref["message_id"], ref["revision"]))
                for ref in memory:
                    if (
                        not isinstance(ref, dict)
                        or ref.get("kind")
                        not in (
                            "memory",
                            "core_memory",
                            "companion_dossier",
                            "retained_relationship",
                            "retained_identity",
                            "retained_timeline",
                        )
                        or not isinstance(ref.get("id"), str)
                        or not ref["id"]
                        or type(ref.get("revision")) is not int
                        or ref["revision"] < 1
                    ):
                        return False
                    key = ref["kind"], ref["id"], ref["revision"]
                    edges.add(key)
                    if key not in graph:
                        missing.setdefault(key[0], set()).add(key)
            pending = []
            for kind, keys in missing.items():
                keys.difference_update(graph)
                if not keys:
                    continue
                kinds.add(kind)
                identities = {identity for _, identity, _ in keys}
                prefix = domain, kind
                missing_ids = (
                    identities
                    if rows_by_id is None
                    else {
                        identity
                        for identity in identities
                        if (*prefix, identity) not in rows_by_id
                    }
                )
                rows = ()
                if missing_ids:
                    fetched = []
                    for batch in _chunked(sorted(missing_ids), 300):
                        fetched.extend(
                            (
                                await session.execute(
                                    select(
                                        CompanionHead.entry_id,
                                        CompanionHead.revision,
                                        CompanionRevision.source_refs,
                                        CompanionRevision.payload,
                                    )
                                    .join(
                                        CompanionRevision,
                                        (CompanionRevision.domain == CompanionHead.domain)
                                        & (CompanionRevision.kind == CompanionHead.kind)
                                        & (
                                            CompanionRevision.entry_id
                                            == CompanionHead.entry_id
                                        )
                                        & (
                                            CompanionRevision.revision
                                            == CompanionHead.revision
                                        ),
                                    )
                                    .where(
                                        CompanionHead.domain == domain,
                                        CompanionHead.kind == kind,
                                        CompanionHead.allowed,
                                        CompanionHead.entry_id.in_(batch),
                                    )
                                )
                            ).all()
                        )
                    rows = fetched
                    if rows_by_id is not None:
                        rows_by_id.update(
                            dict.fromkeys((*prefix, i) for i in missing_ids)
                        )
                        rows_by_id.update(((*prefix, row[0]), row) for row in rows)
                if rows_by_id is not None:
                    rows = [
                        row
                        for identity in identities
                        if (row := rows_by_id[(*prefix, identity)]) is not None
                    ]
                by_identity = {
                    identity: (revision, source_refs, payload)
                    for identity, revision, source_refs, payload in rows
                }
                if set(by_identity) != identities:
                    return False
                # Additive revision bumps (e.g. background dossier consolidation
                # or non-scrub memory edits) remain valid unless a later revision
                # carries a privacy scrub/redaction/retraction marker.
                bumped = []
                for _k, identity, ref_revision in keys:
                    head_revision = by_identity[identity][0]
                    if head_revision < ref_revision:
                        return False
                    if head_revision > ref_revision:
                        bumped.append((identity, ref_revision, head_revision))
                if bumped:
                    min_needed_by_id: dict[str, int] = {}
                    for identity, ref_revision, _head_revision in bumped:
                        prev_min = min_needed_by_id.get(identity)
                        if prev_min is None or ref_revision < prev_min:
                            min_needed_by_id[identity] = ref_revision
                    revs_by_id: dict[str, list[tuple[int, str]]] = {}
                    to_fetch_ids: list[str] = []
                    fetch_min_rev = None
                    if versions_by_id is not None:
                        for identity, need_rev in sorted(min_needed_by_id.items()):
                            cached_ver = versions_by_id.get((domain, kind, identity))
                            if cached_ver is not None and cached_ver[0] <= need_rev:
                                revs_by_id[identity] = cached_ver[1]
                            else:
                                to_fetch_ids.append(identity)
                                fetch_min_rev = (
                                    need_rev
                                    if fetch_min_rev is None
                                    else min(fetch_min_rev, need_rev)
                                )
                    else:
                        to_fetch_ids = sorted(min_needed_by_id)
                        fetch_min_rev = min(min_needed_by_id.values())
                    if to_fetch_ids and fetch_min_rev is not None:
                        fetched_by_id: dict[str, list[tuple[int, str]]] = {
                            identity: [] for identity in to_fetch_ids
                        }
                        for batch in _chunked(to_fetch_ids, 300):
                            inter_rows = (
                                await session.execute(
                                    select(
                                        CompanionRevision.entry_id,
                                        CompanionRevision.revision,
                                        CompanionRevision.payload,
                                    ).where(
                                        CompanionRevision.domain == domain,
                                        CompanionRevision.kind == kind,
                                        CompanionRevision.entry_id.in_(batch),
                                        CompanionRevision.revision >= fetch_min_rev,
                                    )
                                )
                            ).all()
                            for entry_id, rev_no, rev_payload in inter_rows:
                                fetched_by_id.setdefault(entry_id, []).append(
                                    (rev_no, rev_payload)
                                )
                        for identity, entry_revs in fetched_by_id.items():
                            revs_by_id[identity] = entry_revs
                            if versions_by_id is not None:
                                versions_by_id[(domain, kind, identity)] = (
                                    fetch_min_rev,
                                    entry_revs,
                                )
                    for identity, ref_revision, head_revision in bumped:
                        entry_revs = revs_by_id.get(identity, [])
                        # Require at least the current head revision to exist and
                        # fail closed if any revision at or above ref_revision
                        # carries a privacy/retraction invalidation marker.
                        if not any(r == head_revision for r, _ in entry_revs):
                            return False
                        for r, rev_payload in entry_revs:
                            if r < ref_revision:
                                continue
                            if inv_cache is not None:
                                ikey = (domain, kind, identity, r, ref_revision)
                                invalidated = inv_cache.get(ikey)
                                if invalidated is None:
                                    invalidated = revision_invalidates(
                                        rev_payload,
                                        marker_revision=r,
                                        ref_revision=ref_revision,
                                    )
                                    inv_cache[ikey] = invalidated
                            else:
                                invalidated = revision_invalidates(
                                    rev_payload,
                                    marker_revision=r,
                                    ref_revision=ref_revision,
                                )
                            if invalidated:
                                return False
                for _k, identity, ref_revision in sorted(keys):
                    revision, source_refs, payload = by_identity[identity]
                    dkey = (domain, kind, identity, revision)
                    if decoded_cache is not None and dkey in decoded_cache:
                        content, parsed_refs = decoded_cache[dkey]
                    else:
                        content = json.loads(payload)
                        parsed_refs = json.loads(source_refs)
                        if decoded_cache is not None:
                            decoded_cache[dkey] = (content, parsed_refs)
                    if not _call_legacy_available(
                        self, content, is_private=is_private, for_injection=for_injection
                    ):
                        return False
                    if kind in ("retained_timeline", "retained_relationship"):
                        for field in ("message_id", "timeline_message_id"):
                            msg_id = content.get(field)
                            if isinstance(msg_id, str) and msg_id:
                                timeline_messages.add(msg_id)
                    if (
                        kind == "core_memory"
                        and content.get("target_id") != domain_tail
                    ):
                        return False
                    native.update(
                        (ref["message_id"], ref["revision"])
                        for ref in parsed_refs
                    )
                    pending.append(
                        (
                            (kind, identity, ref_revision),
                            content.get("_derivation", {}),
                        )
                    )
        # Eliminate leaves to detect internal cycles without recursive Python
        # calls or repeated authorization of a shared ancestral subgraph.
        remaining = {node: set(edges) for node, edges in graph.items()}
        while remaining:
            leaves = {node for node, edges in remaining.items() if not edges}
            if not leaves:
                return False
            remaining = {
                node: edges - leaves
                for node, edges in remaining.items()
                if node not in leaves
            }
        checks = _UniqueChecksList()
        memo_cm = (
            bind_call_memo(session, active_memo)
            if callable(bind_call_memo)
            else nullcontext(
                (
                    active_memo
                    if active_memo is not None
                    else {
                        "delivery_ok": {},
                        "delivery_hits": 0,
                        "ext_resolved": {},
                        "verified_subgraphs": {},
                        "verified_nodes": {},
                        "deps_ok": {},
                        "stats": {
                            "nodes": set(),
                            "ref_occurrences": 0,
                            "raw_rows_read": 0,
                            "cache_hits": 0,
                            "policy_calls": 0,
                        },
                    },
                    active_memo is None and callable(record_source_timing),
                )
            )
            if (active_memo is not None or callable(record_source_timing))
            else nullcontext((None, False))
        )
        active_memo, own_memo = memo_cm.__enter__()
        try:
            if native:
                if (
                    native_owner is None
                    or self.sources.source_validation_rows(session, "native")
                    is not native_owner
                    or domain != native_domain
                    or self.domain(event) != native_domain
                    or session.info.get("_delivery_check_epoch", 0) != native_epoch
                ):
                    _prevalidated_native = None
                to_check = (
                    tuple(ref for ref in native if ref not in _prevalidated_native)
                    if _prevalidated_native is not None
                    else tuple(native)
                )
                if to_check:
                    if active_memo is not None:
                        try:
                            states = await self.sources.read_many_in_session(
                                session,
                                event,
                                to_check,
                                _checks=checks,
                                states_only=True,
                                _call_memo=active_memo,
                            )
                        except TypeError:
                            states = await self.sources.read_many_in_session(
                                session,
                                event,
                                to_check,
                                _checks=checks,
                                states_only=True,
                            )
                    else:
                        states = await self.sources.read_many_in_session(
                            session, event, to_check, _checks=checks, states_only=True
                        )
                    if any(
                        states.get(ref, {}).get("state") != "available"
                        for ref in to_check
                    ):
                        return False
                    # Extend only the caller's pinned batch. Mixed graphs still
                    # recheck delivery restrictions and external policies.
                    if (
                        _prevalidated_native is not None
                        and _native_is_pure is not None
                        and self.sources.source_validation_rows(session, "native")
                        is native_owner
                        and self.domain(event) == domain
                        and session.info.get("_delivery_check_epoch", 0) == native_epoch
                    ):
                        _prevalidated_native.update(
                            ref for ref in to_check if _native_is_pure(*ref)
                        )
            if timeline_messages:
                scope = self.sources._scope(event)
                if scope is None:
                    return False
                timeline_cache = self.sources.source_validation_rows(
                    session, "timeline_heads"
                )
                missing_ids = sorted(
                    mid
                    for mid in timeline_messages
                    if timeline_cache is None or (scope, mid) not in timeline_cache
                )
                source_heads = []
                if missing_ids:
                    for batch in _chunked(missing_ids, 400):
                        source_heads.extend(
                            (
                                await session.execute(
                                    select(SourceHead).where(
                                        SourceHead.scope == scope,
                                        SourceHead.source_id.in_(batch),
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                    if timeline_cache is not None:
                        timeline_cache.update(
                            ((scope, row.source_id), row) for row in source_heads
                        )
                if timeline_cache is not None:
                    source_heads = [
                        timeline_cache[scope, mid]
                        for mid in timeline_messages
                        if (scope, mid) in timeline_cache
                    ]
                if any(
                    not source_head.allowed or source_head.conflicted
                    for source_head in source_heads
                ):
                    return False
            for ref in external:
                if (
                    not isinstance(ref, dict)
                    or ref.get("scope") != self.sources._scope(event)
                    or ref.get("persona_id") != event.get_extra("_trace_persona_id")
                    or not all(
                        isinstance(ref.get(key), str) and ref[key]
                        for key in ("namespace", "source_id", "revision")
                    )
                ):
                    return False
            unique_external = {
                (ref["namespace"], ref["source_id"], ref["revision"]): ref
                for ref in external
            }
            await self.sources._prefetch_external_rows(
                session,
                self.sources._scope(event),
                event.get_extra("_trace_persona_id"),
                unique_external,
            )
            if len(unique_external) > 1 and rows_by_id is not None:
                from astrbot.core.agent.message import SourceReference

                from .memory_references import NAMESPACE

                policy = self.sources.external_source_policies.get(NAMESPACE)
                prefetch = getattr(policy, "prefetch_in_session", None)
                if callable(prefetch):
                    await prefetch(
                        session,
                        event,
                        [
                            SourceReference(
                                scope=ref["scope"],
                                persona_id=ref["persona_id"],
                                namespace=ns,
                                source_id=sid,
                                revision=revision,
                            )
                            for (ns, sid, revision), ref in unique_external.items()
                            if ns == NAMESPACE
                        ],
                    )
            for ref in unique_external.values():
                if active_memo is not None:
                    try:
                        source = await self.sources._read_external_in_session(
                            session,
                            event,
                            ref["namespace"],
                            ref["source_id"],
                            checks=checks,
                            _call_memo=active_memo,
                        )
                    except TypeError:
                        source = await self.sources._read_external_in_session(
                            session,
                            event,
                            ref["namespace"],
                            ref["source_id"],
                            checks=checks,
                        )
                else:
                    source = await self.sources._read_external_in_session(
                        session,
                        event,
                        ref["namespace"],
                        ref["source_id"],
                        checks=checks,
                    )
                if (
                    source.get("state") != "available"
                    or source.get("revision") != ref["revision"]
                ):
                    return False
            for kind in kinds:
                if kind in (
                    "memory",
                    "companion_dossier",
                    "retained_relationship",
                    "retained_identity",
                    "retained_timeline",
                ) and not await memory_scope_enabled(
                    session,
                    event,
                    getattr(self.context, "companion_configuration", {}).get(
                        "memory", {}
                    ),
                    "recall",
                ):
                    return False
                if kind == "core_memory" and (
                    event.get_group_id() or not self.core._policy(False)[0]
                ):
                    return False
                if kind == "companion_dossier" and not self.dossier._policy(False)[0]:
                    return False
            authorized = (
                self.domain(event) == domain
                and (
                    not needs_references
                    or (references is not None and references.current(event))
                )
                and self.sources._authority_current(event, checks)
            )
            if authorized and _out_checks is not None and checks:
                self.sources._append_unique_checks(_out_checks, checks)
            return authorized
        finally:
            try:
                if (
                    own_memo
                    and active_memo is not None
                    and callable(record_source_timing)
                ):
                    cstats = active_memo["stats"]
                    if (
                        cstats["nodes"]
                        or cstats["ref_occurrences"]
                        or cstats["raw_rows_read"]
                        or cstats["cache_hits"]
                        or cstats["policy_calls"]
                    ):
                        record_source_timing(event, cstats)
            finally:
                memo_cm.__exit__(None, None, None)
