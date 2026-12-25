"""Bot-owned private notes using original state, source policy and lifecycle."""

import hashlib
import json
import re
import time
from collections.abc import Mapping
from contextlib import nullcontext

from sqlalchemy import false, func, select, text

from astrbot import logger
from astrbot.core.agent.message import HistorySourceBinding, SourceReference
from astrbot.core.db.po import CompanionHead, CompanionRevision, ExternalSourceHead
from astrbot.core.platform.message_type import MessageType

from .evidence import PreparedCompanionInput, extends_preparation
from .settings import capability_enabled, configured_flag, memory_scope_enabled

NAMESPACE = "companion_note"


class CompanionNotes:
    """Own one bot/persona notebook without another store, client or model role."""

    def __init__(self, context):
        self.context, self.authority, self.sources = (
            context,
            context.companion,
            context.sources,
        )
        self._active, self._closed = False, False

    def initialize(self):
        """Register only this exact original lifecycle's metadata source policy.

        Raises:
            ValueError: Another owner is attached or this instance was closed.
        """
        if (
            self._closed
            or getattr(self.context, "companion_notes", None) not in (None, self)
            or self.sources.external_source_policies.get(NAMESPACE) not in (None, self)
        ):
            raise ValueError("Another companion note owner is attached")
        self.context.companion_notes = self
        self.sources.external_source_policies[NAMESPACE] = self
        self._active = True

    def domain(self, event):
        """Use actual account/persona ownership without borrowing a human window.

        Args:
            event: Actual selected consumer.

        Returns:
            Explicit bot-self state domain shared across this persona's sessions.
        """
        parts = json.loads(self.authority.domain(event))
        return json.dumps(
            [*parts[:4], "bot_self", "notes"], ensure_ascii=False, separators=(",", ":")
        )

    def current(self, event):
        """Check live original owners without conflating note tools and recall.

        Args:
            event: Actual prepared consumer.

        Returns:
            Whether current same-owner notes are available to this consumer.
        """
        config = getattr(self.context, "companion_configuration", {})
        current_owner = getattr(self.context, "companion_hooks", None)
        owner = event.get_extra("_companion_hook_owner") or current_owner
        return (
            self._active
            and not self._closed
            and self.context.companion is self.authority
            and getattr(self.context, "companion_notes", None) is self
            and self.sources.external_source_policies.get(NAMESPACE) is self
            and owner is not None
            and owner.active
            and owner.context is self.context
            and current_owner in (None, owner)
            and isinstance(config, Mapping)
            and capability_enabled(config, "memory")
        )

    def is_owner_private(self, event):
        """Whether the reader is the configured owner in a private chat."""
        config = getattr(self.context, "companion_configuration", {})
        if not isinstance(config, Mapping) or not event.is_private_chat():
            return False
        sender = str(event.get_sender_id() or "")
        identity = config.get("identity")
        owners = identity.get("owner_ids", []) if isinstance(identity, Mapping) else []
        return sender.isdecimal() and sender in {
            str(owner).strip() for owner in owners if type(owner) in (str, int)
        }

    def personal_domain(self, event):
        """Bind explicitly shared notes to a real OneBot speaker and persona."""
        raw = event.message_obj.raw_message
        actor = event.get_sender_id()
        if (
            event.get_platform_name() != "aiocqhttp"
            or not isinstance(raw, dict)
            or raw.get("post_type") != "message"
            or not isinstance(actor, str)
            or re.fullmatch(r"[1-9][0-9]*", actor) is None
            or actor == str(event.get_self_id())
            or (
                not event.is_private_chat()
                and (
                    event.get_message_type() != MessageType.GROUP_MESSAGE
                    or not event.get_group_id()
                )
            )
        ):
            return None
        parts = json.loads(self.authority.domain(event))
        return json.dumps(
            [*parts[:4], "personal_notes", actor],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def share(
        self,
        event,
        prepared,
        *,
        title="",
        content="",
        group="",
        revoke="",
    ):
        """Persist or revoke an explicitly sender-authorized shared personal summary."""
        domain = self.personal_domain(event)
        if (
            domain is None
            or not self.current(event)
            or not isinstance(prepared, PreparedCompanionInput)
            or prepared.domain != self.authority.domain(event)
        ):
            return {"ok": False}
        if revoke:
            if not isinstance(revoke, str) or re.fullmatch(r"[a-f0-9]{64}", revoke) is None:
                return {"ok": False}
            identity = revoke
        else:
            if (
                not isinstance(title, str)
                or not isinstance(content, str)
                or not isinstance(group, str)
            ):
                return {"ok": False}
            title = title.strip()
            content = content.strip()
            group = group.strip()
            if (
                not title
                or len(title) > 120
                or not content
                or len(content) > 4000
                or (group and re.fullmatch(r"[1-9][0-9]*", group) is None)
            ):
                return {"ok": False}
            identity = hashlib.sha256(
                json.dumps([domain, title, group], ensure_ascii=False).encode()
            ).hexdigest()
        async with self.authority._feedback_transaction(event, prepared, []) as (
            session,
            evidence,
        ):
            origin = evidence.get(prepared.current_id)
            if origin is None or origin.sender_id != event.get_sender_id():
                return {"ok": False}
            head = await session.get(CompanionHead, (domain, "note", identity))
            if revoke and (head is None or not head.allowed):
                return {"ok": False}
            payload = (
                {"deleted": True}
                if revoke
                else {
                    "title": title,
                    "content": content,
                    "share_group": group,
                    "session_id": "",
                }
            )
            refs = json.dumps(
                [
                    {
                        "scope": self.sources._scope(event),
                        "message_id": origin.message_id,
                        "revision": origin.revision,
                    }
                ],
                separators=(",", ":"),
            )
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            previous = (
                await session.get(
                    CompanionRevision, (domain, "note", identity, head.revision)
                )
                if head is not None and head.allowed
                else None
            )
            if not self.current(event) or self.personal_domain(event) != domain:
                raise ValueError("Personal memory owner changed")
            if (
                previous is not None
                and previous.payload == encoded
                and previous.source_refs == refs
            ):
                return {"ok": True, "memory_id": identity, "revision": head.revision}
            if head is None:
                head = CompanionHead(
                    domain=domain, kind="note", entry_id=identity, revision=0
                )
            head.revision += 1
            head.allowed = not revoke
            session.add(head)
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="note",
                    entry_id=identity,
                    revision=head.revision,
                    payload=encoded,
                    source_refs=refs,
                    created_at=time.time(),
                )
            )
            await session.flush()
            return {"ok": True, "memory_id": identity, "revision": head.revision}
    async def records(
        self,
        session,
        event,
        *,
        for_recall=False,
        entry_id=None,
        entry_ids=None,
        only_personal=False,
    ):
        """Read currently authorized notes without granting their original chats.

        Args:
            session: Original consumer transaction for all provenance checks.
            event: Actual bot/persona and consuming window.
            for_recall: Respect the original general self-timeline visibility flag.
            entry_id: Optional exact note identity for native read/index consumers.
            entry_ids: Optional exact set for an already ranked navigation page.
            only_personal: When True with ``for_recall=True``, query only the
                sender's shared personal notes (skipping ``bot_self`` notes).

        Returns:
            Current head/revision/public interpretation/source tuples. The empty
            platform citation list is intentional: foreign origin chats remain
            private, and consumers use companion_note metadata references instead.
        """
        config = getattr(self.context, "companion_configuration", {}).get("memory", {})
        if not self.current(event):
            return []
        if for_recall and not await memory_scope_enabled(
            session, event, config, "recall"
        ):
            return []
        domain = self.domain(event)
        personal = self.personal_domain(event) if for_recall else None
        own = not only_personal and (
            not for_recall
            or configured_flag(
                config, "visibility", "allow_self_timeline_everywhere"
            )
        )
        if not own and not personal:
            return []
        domains = CompanionHead.domain == domain if own else false()
        if personal:
            personal_match = CompanionHead.domain == personal
            if group := event.get_group_id():
                personal_match &= (
                    func.json_extract(CompanionRevision.payload, "$.share_group")
                    == group
                )
            domains |= personal_match
        rows = (
            await session.execute(
                select(CompanionHead, CompanionRevision)
                .join(
                    CompanionRevision,
                    (CompanionHead.domain == CompanionRevision.domain)
                    & (CompanionHead.kind == CompanionRevision.kind)
                    & (CompanionHead.entry_id == CompanionRevision.entry_id)
                    & (CompanionHead.revision == CompanionRevision.revision),
                )
                .where(
                    domains,
                    CompanionHead.kind == "note",
                    CompanionHead.allowed,
                    *(
                        [CompanionHead.entry_id == entry_id]
                        if entry_id is not None
                        else []
                    ),
                    *(
                        [CompanionHead.entry_id.in_(entry_ids)]
                        if entry_ids is not None
                        else []
                    ),
                )
                .order_by(CompanionRevision.created_at.desc(), CompanionHead.entry_id)
            )
        ).all()
        selected = []
        if (
            session.in_transaction()
            and hasattr(self.sources, "source_validation_rows")
            and self.sources.source_validation_rows(session, "native") is None
            and hasattr(self.sources, "share_source_validation_rows")
        ):
            self.sources.share_source_validation_rows(session)
        bind_call_memo = getattr(self.sources, "_bind_call_memo", None)
        record_timing = getattr(self.sources, "_record_source_graph_timing", None)
        memo_cm = (
            bind_call_memo(session, None)
            if callable(bind_call_memo)
            else nullcontext((None, False))
        )
        with memo_cm as (call_memo, own_memo):
            try:
                for head, record in rows:
                    if await self.visible(session, event, head, record):
                        payload = json.loads(record.payload)
                        is_personal = head.domain == personal
                        note_author = str(payload.get("session_id") or "").strip()
                        selected.append(
                            (
                                head,
                                record,
                                {
                                    "title": payload["title"],
                                    "content": payload["content"],
                                    "session_id": payload["session_id"],
                                    **(
                                        {
                                            "author_id": note_author,
                                            "subject_id": note_author,
                                        }
                                        if not is_personal and note_author
                                        else {}
                                    ),
                                    "created_at": record.created_at,
                                    "interpretation": "user_shared_summary"
                                    if is_personal
                                    else "bot_authored_note",
                                    "visibility": "shared_personal"
                                    if is_personal
                                    else "bot_self",
                                    "memory_type": "companion_note",
                                },
                                [],
                            )
                        )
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
        if (
            not self.current(event)
            or self.domain(event) != domain
            or for_recall
            and self.personal_domain(event) != personal
        ):
            return []
        if for_recall and not configured_flag(
            getattr(self.context, "companion_configuration", {}).get("memory", {}),
            "visibility",
            "allow_self_timeline_everywhere",
        ):
            return [row for row in selected if row[0].domain == personal]
        return selected

    async def references(self, event, selected, *, for_recall=False):
        """Issue exact note-version pointers in the actual consuming window.

        Args:
            event: Actual prepared native tool or injected-evidence consumer.
            selected: Complete selected records containing actual ID and revision.
            for_recall: Bind general-recall references to self-timeline visibility,
                independently of an explicit note tool's direct read.

        Returns:
            Typed metadata-only references for still-current selected notes, in
            their input order. No original chat grant or note body is copied.

        Raises:
            ValueError: The actual owner/prepared generation changes during work.
        """
        prepared = event.get_extra("_companion_prepared")
        if not self.current(event) or not isinstance(prepared, PreparedCompanionInput):
            raise ValueError("Note reference input is unavailable")
        domain = self.domain(event)
        personal = self.personal_domain(event)
        references = []
        for note in selected:
            identity = note.get("memory_id", note.get("id"))
            source_id = identity + ":recall" if for_recall else identity
            if not self.current(event) or self.domain(event) != domain:
                raise ValueError("Note reference consumer changed")
            observed = await self.sources.observe_external_source(
                event,
                NAMESPACE,
                source_id,
                {
                    "source_kind": "bot_authored_note",
                    "note_domain": personal
                    if note.get("visibility") == "shared_personal"
                    else domain,
                    "note_id": identity,
                    "note_revision": note["revision"],
                    **({"for_recall": True} if for_recall else {}),
                    "sender_id": event.get_self_id(),
                    "text": "",
                    "assets": [],
                },
                grant_source=prepared.execution.source_refs[0]
                if prepared.execution is not None and prepared.execution.source_refs
                else None,
            )
            source = await self.sources.read_external_source(
                event, NAMESPACE, source_id
            )
            if (
                source.get("state") == "available"
                and source["revision"] == observed["revision"]
            ):
                references.append(
                    SourceReference(
                        namespace=NAMESPACE,
                        source_id=source_id,
                        revision=source["revision"],
                        scope=self.sources._scope(event),
                        persona_id=event.get_extra("_trace_persona_id"),
                    )
                )
        if (
            not self.current(event)
            or self.domain(event) != domain
            or self.personal_domain(event) != personal
            or not extends_preparation(event.get_extra("_companion_prepared"), prepared)
        ):
            raise ValueError("Note reference owner/input changed before return")
        return tuple(references)

    def __call__(self, event, source, grant):
        payload = source.get("payload", {})
        return (
            self.current(event)
            and payload.get("source_kind") == "bot_authored_note"
            and (
                payload.get("note_domain") == self.domain(event)
                and (
                    not payload.get("for_recall")
                    or configured_flag(
                        getattr(self.context, "companion_configuration", {}).get(
                            "memory", {}
                        ),
                        "visibility",
                        "allow_self_timeline_everywhere",
                    )
                )
                or payload.get("for_recall")
                and (personal := self.personal_domain(event)) is not None
                and payload.get("note_domain") == personal
            )
            and grant.get("persona_id") == event.get_extra("_trace_persona_id")
        )

    async def in_session(self, session, event, source, grant):
        """Authorize an actual note pointer and its complete retained provenance.

        Args:
            session: Original source consumer's transaction.
            event: Actual current reading window and persona.
            source: Metadata-only note pointer issued by the original note reader.
            grant: Actual same-window source grant; it cannot grant original chats.

        Returns:
            Whether the exact note is still present and all origins remain valid.
        """
        if not self(event, source, grant):
            return False
        payload = source["payload"]
        if payload.get("for_recall") and not await memory_scope_enabled(
            session,
            event,
            getattr(self.context, "companion_configuration", {}).get("memory", {}),
            "recall",
        ):
            return False
        head = await session.get(
            CompanionHead, (payload["note_domain"], "note", payload.get("note_id"))
        )
        if (
            head is None
            or not head.allowed
            or head.revision != payload.get("note_revision")
        ):
            return False
        record = await session.get(
            CompanionRevision, (head.domain, "note", head.entry_id, head.revision)
        )
        return (
            record is not None
            and await self.visible(session, event, head, record)
            and self(event, source, grant)
        )

    async def _external_heads_match(self, session, event, current_scope, ext_refs):
        """Fast index-only head-revision precheck before deep native/external DAG walks.

        Returns False immediately when any required external source is missing,
        disallowed, unregistered, or moved to a newer revision. Never grants
        permission on its own; full policy and transitive verification still run.
        """
        if not ext_refs:
            return True
        from astrbot.core.source_manager import SourceManager

        read_ext = getattr(self.sources, "_read_external_in_session", None)
        if (
            not isinstance(self.sources, SourceManager)
            or getattr(read_ext, "__func__", None)
            is not SourceManager._read_external_in_session
        ):
            return True
        persona = event.get_extra("_trace_persona_id")
        if current_scope is None or not isinstance(persona, str) or not persona:
            return False
        unique_ext = []
        seen = set()
        for ref in ext_refs:
            if not isinstance(ref, dict):
                return False
            ns = ref.get("namespace")
            sid = ref.get("source_id")
            rev = ref.get("revision")
            if not (
                isinstance(ns, str)
                and ns
                and isinstance(sid, str)
                and sid
                and isinstance(rev, str)
                and rev
            ):
                return False
            if not callable(self.sources.external_source_policies.get(ns)):
                return False
            key = (ns, sid, rev)
            if key not in seen:
                seen.add(key)
                unique_ext.append(key)
        ext_rows = self.sources.source_validation_rows(session, "external")
        head_revs = self.sources.source_validation_rows(session, "external_head_revs")
        missing_by_ns: dict[str, dict[str, set[str]]] = {}
        for ns, sid, rev in unique_ext:
            ident = (current_scope, ns, sid)
            if ext_rows is not None and ident in ext_rows:
                row = ext_rows[ident]
                if row is None or row[0] != rev:
                    return False
                continue
            if head_revs is not None and ident in head_revs:
                if head_revs[ident] != rev:
                    return False
                continue
            missing_by_ns.setdefault(ns, {}).setdefault(sid, set()).add(rev)
        for ns, expected_by_sid in missing_by_ns.items():
            ordered_ids = sorted(expected_by_sid)
            for offset in range(0, len(ordered_ids), 300):
                batch = ordered_ids[offset : offset + 300]
                found_rows = (
                    await session.execute(
                        select(
                            ExternalSourceHead.source_id,
                            ExternalSourceHead.revision,
                        ).where(
                            ExternalSourceHead.scope == current_scope,
                            ExternalSourceHead.namespace == ns,
                            ExternalSourceHead.allowed,
                            ExternalSourceHead.source_id.in_(batch),
                        )
                    )
                ).all()
                found = dict(found_rows)
                if head_revs is not None:
                    for sid in batch:
                        head_revs[(current_scope, ns, sid)] = found.get(sid)
                for sid in batch:
                    actual_rev = found.get(sid)
                    if any(exp_rev != actual_rev for exp_rev in expected_by_sid[sid]):
                        return False
        if unique_ext:
            await self.sources._prefetch_external_rows(
                session, current_scope, persona, unique_ext
            )
        # Fast index-only CompanionHead precheck for companion_memory / companion_note
        # references before deep native source_refs checks or per-ref policy walks.
        ext_rows = self.sources.source_validation_rows(session, "external")
        if ext_rows is not None and unique_ext:
            from .memory_references import (
                CONTINUITY_KIND,
                INTERPRETATION_KINDS,
                SELF_UTTERANCE_KIND,
                _revision_covers,
            )
            from .memory_references import NAMESPACE as MEM_NAMESPACE

            expected_comp_heads: dict[tuple[str, str], dict[str, set]] = {}
            replay_mode = bool(event.get_extra("_companion_history_replay"))
            for ns, sid, rev in unique_ext:
                if ns not in (MEM_NAMESPACE, NAMESPACE):
                    continue
                row = ext_rows.get((current_scope, ns, sid))
                if row is None or row[0] != rev:
                    return False
                try:
                    ext_payload = json.loads(row[1])
                except (ValueError, TypeError):
                    return False
                if not isinstance(ext_payload, dict):
                    return False
                if ns == MEM_NAMESPACE:
                    if ext_payload.get("source_kind") != "memory_interpretation":
                        return False
                    mem_domain = ext_payload.get("memory_domain")
                    kind = ext_payload.get("memory_kind", "memory")
                    if (
                        not isinstance(mem_domain, str)
                        or not mem_domain
                        or kind not in INTERPRETATION_KINDS
                    ):
                        return False
                    if kind in {CONTINUITY_KIND, SELF_UTTERANCE_KIND}:
                        continue
                    mem_refs = ext_payload.get("memory_refs")
                    if not isinstance(mem_refs, list):
                        return False
                    bucket = expected_comp_heads.setdefault((mem_domain, kind), {})
                    for item in mem_refs:
                        if (
                            not isinstance(item, dict)
                            or not isinstance(item.get("memory_id"), str)
                            or not item["memory_id"]
                            or "revision" not in item
                        ):
                            return False
                        bucket.setdefault(item["memory_id"], set()).add(
                            item["revision"]
                        )
                elif ns == NAMESPACE:
                    if ext_payload.get("source_kind") != "bot_authored_note":
                        return False
                    note_domain = ext_payload.get("note_domain")
                    note_id = ext_payload.get("note_id")
                    note_rev = ext_payload.get("note_revision")
                    if (
                        isinstance(note_domain, str)
                        and note_domain
                        and isinstance(note_id, str)
                        and note_id
                        and note_rev is not None
                    ):
                        expected_comp_heads.setdefault(
                            (note_domain, "note"), {}
                        ).setdefault(note_id, set()).add(note_rev)

            if expected_comp_heads:
                comp_head_cache = self.sources.source_validation_rows(
                    session, "companion_head_revs"
                )
                for (dom, kind), expected_by_id in expected_comp_heads.items():
                    exact_required = (
                        not replay_mode or kind in {"note", "personal_thread"}
                    )
                    missing_ids: list[str] = []
                    for eid, exp_revs in expected_by_id.items():
                        ckey = (dom, kind, eid)
                        if comp_head_cache is not None and ckey in comp_head_cache:
                            cached_head = comp_head_cache[ckey]
                            if cached_head is None:
                                return False
                            actual_rev = cached_head
                            if exact_required:
                                if any(exp != actual_rev for exp in exp_revs):
                                    return False
                            elif any(
                                not _revision_covers(actual_rev, exp)
                                for exp in exp_revs
                            ):
                                return False
                        else:
                            missing_ids.append(eid)
                    missing_ids.sort()
                    for offset in range(0, len(missing_ids), 300):
                        batch = missing_ids[offset : offset + 300]
                        found_heads = dict(
                            (
                                await session.execute(
                                    select(
                                        CompanionHead.entry_id,
                                        CompanionHead.revision,
                                    ).where(
                                        CompanionHead.domain == dom,
                                        CompanionHead.kind == kind,
                                        CompanionHead.allowed,
                                        CompanionHead.entry_id.in_(batch),
                                    )
                                )
                            ).all()
                        )
                        if comp_head_cache is not None:
                            for eid in batch:
                                comp_head_cache[(dom, kind, eid)] = found_heads.get(eid)
                        for eid in batch:
                            actual_rev = found_heads.get(eid)
                            if actual_rev is None:
                                return False
                            exp_revs = expected_by_id[eid]
                            if exact_required:
                                if any(exp != actual_rev for exp in exp_revs):
                                    return False
                            elif any(
                                not _revision_covers(actual_rev, exp)
                                for exp in exp_revs
                            ):
                                return False

        # All external and companion head prechecks passed; warm policy row caches
        # for multi-ref notes so full verification runs in O(1) batched SQL.
        if len(unique_ext) >= 2:
            by_ns: dict[str, list[SourceReference]] = {}
            for ns, sid, rev in unique_ext:
                by_ns.setdefault(ns, []).append(
                    SourceReference(
                        scope=current_scope,
                        persona_id=persona,
                        namespace=ns,
                        source_id=sid,
                        revision=rev,
                    )
                )
            for ns, ns_refs in by_ns.items():
                policy = self.sources.external_source_policies.get(ns)
                prefetch = getattr(policy, "prefetch_in_session", None)
                if callable(prefetch):
                    await prefetch(session, event, ns_refs)
        return True

    async def visible(self, session, event, head, record):
        """Recheck scoped native and current-window external note dependencies.

        Args:
            session: Current original transaction, including recursive note policy.
            event: Actual current reader, never an origin-window event clone.
            head: Actual current notebook head in this bot/persona domain.
            record: Its actual immutable revision with scoped origin references.

        Returns:
            True for a complete current bot-owned note. Cyclic note derivations
            remain unavailable; transaction-local traversal is not a permission cache.
        """
        key = self, head.domain, head.entry_id, head.revision
        visiting = session.info.setdefault("companion_note_visiting", set())
        if key in visiting:
            return False
        visiting.add(key)
        try:
            payload = json.loads(record.payload)
            personal = self.personal_domain(event)
            owner_private = (
                payload.get("owner_private")
                or payload.get("scope") == "owner_private"
                or payload.get("visibility") == "owner_private"
            )
            # Owner-private material is only readable by the SAME owner in a
            # private chat: never in groups, never in a non-owner Friend DM,
            # and never by a different owner after owner_ids switches.
            if owner_private:
                if not self.is_owner_private(event):
                    return False
                origin_owner = str(payload.get("origin_owner_id") or "").strip()
                if origin_owner and str(event.get_sender_id() or "") != origin_owner:
                    return False
            current_scope = self.sources._scope(event)
            origin_scope = str(payload.get("origin_scope") or "").strip()
            shared = head.domain == personal
            if not shared and origin_scope and origin_scope != current_scope:
                return False
            if (
                not self.current(event)
                or (
                    not shared
                    and head.domain != self.domain(event)
                    or shared
                    and (
                        "share_group" not in payload
                        or event.get_group_id()
                        and event.get_group_id() != payload["share_group"]
                    )
                )
                or not head.allowed
            ):
                return False
            refs = json.loads(record.source_refs)
            scopes = list(dict.fromkeys(ref["scope"] for ref in refs))
            if not shared and any(scope != current_scope for scope in scopes):
                return False
            ext_refs = payload.get("external_sources", [])
            if ext_refs and not await self._external_heads_match(
                session, event, current_scope, ext_refs
            ):
                return False
            bind_call_memo = getattr(self.sources, "_bind_call_memo", None)
            record_timing = getattr(self.sources, "_record_source_graph_timing", None)
            memo_cm = (
                bind_call_memo(session, None)
                if callable(bind_call_memo)
                else nullcontext((None, False))
            )
            with memo_cm as (call_memo, own_memo):
                try:
                    for scope in scopes:
                        pairs = tuple(
                            (ref["message_id"], ref["revision"])
                            for ref in refs
                            if ref["scope"] == scope
                        )
                        states = await self.sources.retained_source_states_in_session(
                            session, event, scope, pairs
                        )
                        if any(
                            value["state"] != "available" for value in states.values()
                        ):
                            return False
                    for ref in ext_refs:
                        result = await self.sources._read_external_in_session(
                            session, event, ref["namespace"], ref["source_id"]
                        )
                        if (
                            result.get("state") != "available"
                            or result.get("revision") != ref["revision"]
                        ):
                            return False
                finally:
                    if (
                        own_memo
                        and call_memo is not None
                        and callable(record_timing)
                    ):
                        cstats = call_memo["stats"]
                        if (
                            cstats["nodes"]
                            or cstats["ref_occurrences"]
                            or cstats["raw_rows_read"]
                            or cstats["cache_hits"]
                            or cstats["policy_calls"]
                        ):
                            record_timing(event, cstats)
            return self.current(event) and (
                head.domain == self.personal_domain(event)
                and (
                    not event.get_group_id()
                    or event.get_group_id() == payload["share_group"]
                )
                if shared
                else head.domain == self.domain(event)
            )
        finally:
            visiting.remove(key)


    async def save_life_note(self, title, content):
        """Retain an original self-authored note without creating a chat source."""
        from .life import life_settings, resolve_life_account

        def permitted():
            config = self.context.companion_configuration
            settings = life_settings(config)
            return (
                self._active
                and not self._closed
                and self.context.companion_notes is self
                and self.sources.external_source_policies.get(NAMESPACE) is self
                and capability_enabled(config, "memory")
                and configured_flag(
                    config.get("memory", {}), "memory_tools", "enable_note_tools"
                )
                and settings["life_enabled"]
            )

        if not permitted() or not isinstance(title, str) or not isinstance(content, str):
            return {}
        title, content = title.strip()[:120], content.strip()[:3000]
        if not title or not content:
            return {}
        family, platform, account, persona = await resolve_life_account(self.context)
        domain = json.dumps(
            [family, platform, str(account), str(persona), "bot_self", "notes"],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        identity = hashlib.sha256(
            json.dumps([domain, "life", title, content], ensure_ascii=False).encode()
        ).hexdigest()
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            if not permitted():
                return {}
            head = await session.get(CompanionHead, (domain, "note", identity))
            if head is not None:
                return {"note_id": identity} if head.allowed else {}
            head = CompanionHead(
                domain=domain, kind="note", entry_id=identity, revision=1, allowed=True
            )
            payload = {
                "title": title,
                "content": content,
                "interpretation": "bot_authored_note",
                "visibility": "bot_self",
                "session_id": str(account),
                "external_sources": [],
            }
            session.add(head)
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="note",
                    entry_id=identity,
                    revision=1,
                    payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    source_refs="[]",
                    created_at=time.time(),
                )
            )
            await session.commit()
        return {"note_id": identity}

    async def operate(
        self,
        event,
        prepared,
        operation,
        *,
        title="",
        content="",
        query="",
        limit=5,
        memory_id="",
    ):
        """Create, read, or delete owned bot-self notes under original source authority.

        Args:
            event: Current original prepared host event.
            prepared: Prepared input bound to this turn.
            operation: Trusted create/read/delete entry selected by the native tool.
            title: Optional note title.
            content: Optional note content; defaults to title on create.
            query: Original local substring query over ID/title/content.
            limit: Maximum notes returned for read.
            memory_id: Exact owned note ID for delete.

        Returns:
            Actual committed create/delete receipt or complete internal notes with
            metadata-only references.

        Raises:
            ValueError: Current input, owner or account/persona changed.
        """
        config = getattr(self.context, "companion_configuration", {})
        if (
            not self.current(event)
            or not configured_flag(
                config.get("memory", {}), "memory_tools", "enable_note_tools"
            )
        ):
            if operation == "read":
                return {"ok": False, "state": "disabled", "notes": []}
            return {"ok": False, "state": "disabled"}
        owner = event.get_extra("_companion_hook_owner")
        if (
            not isinstance(prepared, PreparedCompanionInput)
            or owner is None
            or not owner.active
            or owner.context is not self.context
            or getattr(self.context, "companion_hooks", None) not in (None, owner)
            or prepared.domain != self.authority.domain(event)
        ):
            raise ValueError("Note tool has no active prepared input")
        if (
            not isinstance(title, str)
            or not isinstance(content, str)
            or not isinstance(query, str)
            or not isinstance(memory_id, str)
            or type(limit) is not int
            or limit < 1
            or limit > 20
            or len(title) > 120
            or len(content) > 3000
            or len(query) > 500
            or len(memory_id) > 120
        ):
            raise ValueError("Invalid native note arguments")
        domain = self.domain(event)
        refs = [
            {
                "scope": self.sources._scope(event),
                "message_id": row.message_id,
                "revision": row.revision,
            }
            for row in prepared.sources
        ]
        external = []
        binding = event.get_extra("_companion_history_binding")
        if isinstance(binding, HistorySourceBinding):
            if binding.scope != self.sources._scope(
                event
            ) or binding.persona_id != event.get_extra("_trace_persona_id"):
                raise ValueError("Note history belongs to another consumer")
            refs.extend(
                {"scope": binding.scope, "message_id": identity, "revision": revision}
                for identity, revision in binding.source_refs
            )
            external.extend(ref.model_dump() for ref in binding.external_refs)
        dedup_refs = list(
            {
                (ref["scope"], ref["message_id"], ref["revision"]): ref for ref in refs
            }.values()
        )
        dedup_external = list(
            {
                (ref["namespace"], ref["source_id"], ref["revision"]): ref
                for ref in external
                if isinstance(ref, Mapping)
                and "namespace" in ref
                and "source_id" in ref
                and "revision" in ref
            }.values()
        )
        encoded_refs = json.dumps(dedup_refs, ensure_ascii=False, separators=(",", ":"))

        def permitted():
            return (
                self.current(event)
                and configured_flag(
                    getattr(self.context, "companion_configuration", {}).get(
                        "memory", {}
                    ),
                    "memory_tools",
                    "enable_note_tools",
                )
                and self.domain(event) == domain
                and event.get_extra("_companion_hook_owner") is owner
                and owner is not None
                and owner.active
                and owner.context is self.context
                and getattr(self.context, "companion_hooks", None) in (None, owner)
                and extends_preparation(event.get_extra("_companion_prepared"), prepared)
            )

        selected = []
        result = {}
        async with self.authority._feedback_transaction(
            event, prepared, [], read_only=(operation == "read")
        ) as (session, _evidence):
            if not permitted():
                raise ValueError("Note consumer changed before execution")
            if operation == "create":
                clean_title = title.strip()
                clean_content = content.strip() or clean_title
                if not clean_title or not clean_content:
                    result = {"ok": False, "reason": "empty_note"}
                else:
                    identity = hashlib.sha256(
                        json.dumps([domain, clean_title], ensure_ascii=False).encode()
                    ).hexdigest()
                    head = await session.get(CompanionHead, (domain, "note", identity))
                    old = (
                        await session.get(
                            CompanionRevision, (domain, "note", identity, head.revision)
                        )
                        if head is not None
                        else None
                    )
                    filtered_external = []
                    for ref in dedup_external:
                        if (
                            ref["namespace"] == NAMESPACE
                            and ref["source_id"] in {identity, identity + ":recall"}
                        ):
                            continue
                        prior = await self.sources._read_external_in_session(
                            session, event, ref["namespace"], ref["source_id"]
                        )
                        if (
                            prior.get("state") == "available"
                            and prior.get("revision") == ref["revision"]
                        ):
                            filtered_external.append(
                                {
                                    "namespace": ref["namespace"],
                                    "source_id": ref["source_id"],
                                    "revision": ref["revision"],
                                }
                            )
                    if old is not None and head.allowed:
                        merged = [*json.loads(encoded_refs), *json.loads(old.source_refs)]
                        merged_dedup = list(
                            {
                                (item["scope"], item["message_id"], item["revision"]): item
                                for item in merged
                            }.values()
                        )
                        encoded_refs = json.dumps(
                            merged_dedup, ensure_ascii=False, separators=(",", ":")
                        )
                    is_private_origin = bool(event.is_private_chat())
                    is_owner_origin = self.is_owner_private(event)
                    payload = {
                        "title": clean_title,
                        "content": clean_content,
                        "interpretation": "bot_authored_note",
                        "visibility": "bot_self",
                        "session_id": str(event.get_self_id() or ""),
                        "external_sources": filtered_external,
                        "origin_scope": self.sources._scope(event),
                        **({"origin_private": True} if is_private_origin else {}),
                        **(
                            {
                                "owner_private": True,
                                "origin_owner_id": str(event.get_sender_id() or ""),
                            }
                            if is_owner_origin
                            else {}
                        ),
                    }
                    encoded_payload = json.dumps(
                        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    )
                    if (
                        old is not None
                        and head.allowed
                        and old.payload == encoded_payload
                        and old.source_refs == encoded_refs
                    ):
                        result = {
                            "ok": True,
                            "memory_id": identity,
                            "title": clean_title,
                            "revision": head.revision,
                            "unchanged": True,
                        }
                    else:
                        if head is None:
                            head = CompanionHead(
                                domain=domain, kind="note", entry_id=identity, revision=0
                            )
                        version = head.revision + 1
                        head.revision, head.allowed = version, True
                        session.add(head)
                        session.add(
                            CompanionRevision(
                                domain=domain,
                                kind="note",
                                entry_id=identity,
                                revision=version,
                                payload=encoded_payload,
                                source_refs=encoded_refs,
                                created_at=time.time(),
                            )
                        )
                        await session.flush()
                        result = {
                            "ok": True,
                            "memory_id": identity,
                            "title": clean_title,
                            "revision": version,
                        }
            elif operation in {"read", "delete"}:
                rows = (
                    await session.execute(
                        select(CompanionHead, CompanionRevision)
                        .join(
                            CompanionRevision,
                            (CompanionHead.domain == CompanionRevision.domain)
                            & (CompanionHead.kind == CompanionRevision.kind)
                            & (CompanionHead.entry_id == CompanionRevision.entry_id)
                            & (CompanionHead.revision == CompanionRevision.revision),
                        )
                        .where(
                            CompanionHead.domain == domain,
                            CompanionHead.kind == "note",
                            CompanionHead.allowed,
                        )
                        .order_by(
                            CompanionRevision.created_at.desc(), CompanionHead.entry_id
                        )
                    )
                ).all()
                visible_rows = []
                for head, record in rows:
                    if await self.visible(session, event, head, record):
                        visible_rows.append((head, record, json.loads(record.payload)))
                if operation == "read":
                    needle = query.strip().casefold()
                    for head, record, payload in visible_rows:
                        haystack = (
                            f"{head.entry_id}\n{payload.get('title', '')}\n"
                            f"{payload.get('content', '')}"
                        ).casefold()
                        if needle and needle not in haystack:
                            continue
                        selected.append(
                            {
                                "id": head.entry_id,
                                "memory_id": head.entry_id,
                                "revision": head.revision,
                                "title": payload["title"],
                                "content": payload["content"],
                                "created_at": record.created_at,
                                "interpretation": "bot_authored_note",
                                "visibility": "bot_self",
                            }
                        )
                        if len(selected) >= limit:
                            break
                else:
                    clean_id = memory_id.strip()
                    clean_title = title.strip()
                    exact = []
                    matches = []
                    if clean_id:
                        exact = [
                            row for row in visible_rows if row[0].entry_id == clean_id
                        ]
                    elif clean_title:
                        exact = [
                            row
                            for row in visible_rows
                            if row[2].get("title") == clean_title
                        ]
                        needle = clean_title.casefold()
                        matches = [
                            row
                            for row in visible_rows
                            if needle in str(row[2].get("title", "")).casefold()
                        ]
                    if len(exact) != 1:
                        result = {
                            "ok": False,
                            "deleted": False,
                            "reason": "not_found"
                            if not (exact or matches)
                            else "ambiguous",
                            "candidates": [
                                {
                                    "id": head.entry_id,
                                    "memory_id": head.entry_id,
                                    "title": payload["title"],
                                    "revision": head.revision,
                                }
                                for head, _record, payload in (exact or matches)[:10]
                            ],
                        }
                    else:
                        head, _record, payload = exact[0]
                        head.revision += 1
                        head.allowed = False
                        session.add(head)
                        session.add(
                            CompanionRevision(
                                domain=domain,
                                kind="note",
                                entry_id=head.entry_id,
                                revision=head.revision,
                                payload=json.dumps(
                                    {"deleted": True, "title": payload["title"]}
                                ),
                                source_refs=encoded_refs,
                                created_at=time.time(),
                            )
                        )
                        await session.flush()
                        result = {
                            "ok": True,
                            "deleted": True,
                            "memory_id": head.entry_id,
                            "title": payload["title"],
                            "revision": head.revision,
                        }
            else:
                raise ValueError("Unknown native note operation")
            if not permitted():
                raise ValueError("Note consumer changed before commit")
        if operation != "read":
            if operation == "create" and result.get("ok"):
                vectors = getattr(self.context, "companion_vectors", None)
                try:
                    if vectors is not None and vectors._route("embedding") is not None:
                        vectors.indexer.schedule(
                            event, [result["memory_id"]], kind="note"
                        )
                except Exception as exc:
                    logger.warning(
                        "Committed note indexing unavailable (%s)", type(exc).__name__
                    )
            return result
        references = {
            ref.source_id: ref for ref in await self.references(event, selected)
        }
        notes = [
            {**note, "_reference": references[note["id"]].model_dump()}
            for note in selected
            if note["id"] in references
        ]
        if not permitted():
            raise ValueError("Note consumer changed before return")
        return {"ok": True, "notes": notes}

    async def close(self):
        """Detach only this original note owner without closing shared services."""
        self._active, self._closed = False, True
        if getattr(self.context, "companion_notes", None) is self:
            self.context.companion_notes = None
        if self.sources.external_source_policies.get(NAMESPACE) is self:
            self.sources.external_source_policies.pop(NAMESPACE)
