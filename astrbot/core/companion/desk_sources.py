"""Content-free QQ dependencies on the owner's current desk entries."""

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Mapping
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.exc import SQLAlchemyError

from astrbot.core.agent.message import SourceReference
from astrbot.core.db import session_transaction_invalid
from astrbot.core.utils.astrbot_path import get_astrbot_root

from .desk_io import desk_read
from .desk_lineage import (
    DESK_NAMESPACES as _DESK_REF_NAMESPACES,
)
from .desk_lineage import (
    NATIVE_NAMESPACES as _NATIVE_REF_NAMESPACES,
)
from .desk_lineage import (
    desk_ancestry,
)
from .desk_lineage import (
    desk_card_version as desk_card_version,
)
from .diary import _owner_ids_from_config
from .memory import _extract_lexical_terms
from .soul.service import get_companion_turn_context, verified_owner_turn_domain
from .soul.sleep_memory import scope_domain_hash

NAMESPACE = "companion_desk_note"
DESK_EVIDENCE_TIMEOUT = 0.35


def _revision(stamp):
    raw = json.dumps(stamp,ensure_ascii=False,sort_keys=True,separators=(",", ":"),allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def desk_audience(context):
    """Fingerprint the configured audience at the time the owner saves a note."""
    owners = _owner_ids_from_config(getattr(context, "companion_configuration", {}))
    if not owners:
        return ""
    return hashlib.sha256(
        json.dumps([str(get_astrbot_root()), owners]).encode()
    ).hexdigest()


def unique_owner_domain(context, persona):
    """Resolve a single connected QQ account from local state when no diary exists."""
    owners = _owner_ids_from_config(getattr(context, "companion_configuration", {}))
    if len(owners) != 1:
        return None
    platforms = getattr(
        getattr(context, "platform_manager", None), "platform_insts", ()
    )
    accounts = []
    for platform in platforms or ():
        meta = platform.meta()
        if meta.name != "aiocqhttp":
            continue
        clients = getattr(getattr(platform, "bot", None), "_wsr_api_clients", {})
        if not isinstance(clients, dict):
            return None
        accounts.extend((meta.id, str(account)) for account in clients)
    if len(accounts) != 1:
        return None
    adapter, account = accounts[0]
    if (
        not adapter
        or not account.isdecimal()
        or int(account) <= 0
        or account == owners[0]
    ):
        return None
    return json.dumps(
        ["aiocqhttp", adapter, account, persona, "FriendMessage", owners[0]],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _delivery_snapshot(path, persona, domain, requested, previous):
    """Read the hub on every check, reusing only identical local projections.

    Args:
        path: The current owner's desk file.
        persona: Exact selected persona.
        domain: Verified account and conversation domain.
        requested: Card identifiers needed by the current delivery check.
        previous: Last transaction-local versions and source pointers.

    Returns:
        A content-bound index without card bodies or authorization results.
    """
    from .diary import _parse_desk_hub_state

    if path is None:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    key = (path, persona, domain, hashlib.sha256(raw).digest())
    index = {}
    if previous is not None and previous[0] == key:
        if requested.issubset(previous[1]):
            return previous
        index = previous[1].copy()
    try:
        revoked, cards, _ = _parse_desk_hub_state(raw.decode("utf-8"), persona)
    except UnicodeError:
        return None
    domain_hash = scope_domain_hash(domain)
    for card_id in requested.difference(index):
        card = cards.get(card_id)
        if (
            not card
            or card_id in revoked
            or card.get("visibility") != "owner_private"
            or card.get("domain_hash") != domain_hash
        ):
            continue
        refs = tuple(
            {field: ref.get(field) for field in ("namespace", "source_id", "revision")}
            for ref in card.get("source_refs", ())
            if isinstance(ref, Mapping)
        )
        index[card_id] = (desk_card_version(card), refs)
    return key, index


class DeskSources:
    """Use the existing external source authority for private desk evidence."""

    grant_independent = True
    allow_verified_origin_renewal = True

    def __init__(self, context):
        self.context = context
        self.active = True
        self._desk_readers = WeakKeyDictionary()

    def bind_management_reader(self, event, domain, *, is_current):
        """Bind a server-created reader to this authenticated page request only.

        Args:
            event: Reconstructed owner event, without a native message or ID.
            domain: Current single connected owner window.
            is_current: Recheck request principal, live host and persona.

        This is not an inbound event and cannot originate an external grant.
        """
        self._desk_readers[event] = (domain, is_current)

    def _read_domain(self, event, persona, source=None):
        turn_ctx = get_companion_turn_context(event, self.context)
        if turn_ctx is not None and turn_ctx.persona_id == persona:
            native = turn_ctx.owner_domain
        else:
            native = verified_owner_turn_domain(
                self.context, persona_id=persona, event=event
            )
        if native:
            return native
        # Only pre-existing source records have a read state. The publication
        # path constructs a source view with no state, even for a grant renewal.
        if source is not None and source.get("state") != "available":
            return None
        try:
            domain, is_current = self._desk_readers[event]
            if (
                self.active
                and is_current()
                and event.message_obj.raw_message is None
                and not event.message_obj.message_id
                and event.get_extra("_trace_persona_id") == persona
                and self.context.companion.domain(event) == domain
                and unique_owner_domain(self.context, persona) == domain
                and self.context.companion.journal.is_diary_owner(event)
            ):
                return domain
        except (KeyError, AttributeError, RuntimeError, TypeError, ValueError):
            return None
        return None

    def __call__(self, event, source, grant):
        persona = grant.get("persona_id")
        domain = self._read_domain(event, persona, source)
        return bool(
            self.active
            and domain
            and grant.get("granted_by") == event.get_sender_id()
            and source["payload"].get("domain") == scope_domain_hash(domain)
            and source["payload"].get("audience") == desk_audience(self.context)
        )

    async def _read_linked_messages(self, cards, domain, event, session):
        """Check the exact versions cited by this window in one source read."""
        pairs = set()
        for card in cards.values():
            payload = card.get("payload")
            if not isinstance(payload, Mapping):
                continue
            for ref in (
                *(card.get("source_refs") or ()),
                *(payload.get("source_refs") or ()),
            ):
                if (
                    not isinstance(ref, Mapping)
                    or ref.get("namespace") not in _NATIVE_REF_NAMESPACES
                ):
                    continue
                sid, rev = ref.get("source_id"), ref.get("revision")
                if isinstance(sid, str) and sid and isinstance(rev, str) and rev:
                    pairs.add((sid, rev))
        if len(pairs) < 2:
            return None
        from .consolidation_schedule import build_domain_event

        sources = self.context.sources
        try:
            reader = (
                event if event is not None else build_domain_event(self.context, domain)
            )
            if self.context.companion.domain(reader) != domain:
                return {}
            if session is not None:
                return await sources.read_many_in_session(session, reader, pairs)
            async with sources.database.get_db() as local:
                await local.execute(sql_text("BEGIN"))
                return await sources.read_many_in_session(local, reader, pairs)
        except (ValueError, TypeError, AttributeError, OSError, TimeoutError):
            if session is not None and session_transaction_invalid(session):
                raise
            # Never grant a link on lookup failure. Unrelated notes stay eligible.
            return {}

    async def _validate_external_source_refs(
        self,
        domain: str,
        raw_refs: Any,
        *,
        session=None,
        event=None,
        native_links=None,
        messages=None,
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Validate structured non-desk source_refs via SourceManager fail-closed."""
        ext_refs: list[Mapping[str, Any]] = [
            r
            for r in (raw_refs or ())
            if isinstance(r, Mapping)
            and r.get("source_id")
            and str(r.get("namespace") or "") not in _DESK_REF_NAMESPACES
        ]
        if not ext_refs:
            return True, []
        sources = getattr(self.context, "sources", None)
        if sources is None:
            return False, []
        from .consolidation_schedule import build_domain_event

        owner_event = (
            event if event is not None else build_domain_event(self.context, domain)
        )
        if owner_event is None or (
            event is not None and self.context.companion.domain(event) != domain
        ):
            return False, []
        validated: list[dict[str, Any]] = []
        for ref in ext_refs:
            ns = str(ref.get("namespace") or "")
            sid = str(ref.get("source_id") or "")
            rev = str(ref.get("revision") or "")
            part_index = ref.get("part_index")
            if not sid or not rev:
                return False, []
            try:
                if ns in _NATIVE_REF_NAMESPACES:
                    if messages is not None:
                        res = messages.get((sid, rev), {})
                    elif session is not None:
                        res = await sources.read_in_session(
                            session, owner_event, sid, revision=rev
                        )
                    else:
                        res = await sources.read(owner_event, sid, revision=rev)
                    if res.get("state") != "available":
                        return False, []
                    if part_index is not None:
                        positions = {
                            a.get("position")
                            for a in (res.get("assets") or ())
                            if isinstance(a, Mapping)
                        }
                        if part_index not in positions:
                            return False, []
                elif ns in getattr(sources, "external_source_policies", {}):
                    if session is not None:
                        res = await sources._read_external_in_session(
                            session, owner_event, ns, sid
                        )
                    else:
                        res = await sources.read_external_source(owner_event, ns, sid)
                    if res.get("state") != "available" or res.get("revision") != rev:
                        return False, []
                else:
                    return False, []
                if native_links is not None and ns in _NATIVE_REF_NAMESPACES:
                    # The declared role is input, never proof of authorship.
                    actor = str(res.get("sender_id") or "")
                    author = ""
                    if (
                        actor == str(owner_event.get_sender_id())
                        and res.get("source_kind", "platform_message")
                        == "platform_message"
                    ):
                        author = "owner"
                    if (
                        actor == str(owner_event.get_self_id())
                        and res.get("source_kind") == "protocol_accepted"
                        and res.get("persona_id")
                        == owner_event.get_extra("_trace_persona_id")
                    ):
                        author = "companion"
                    if author:
                        cue = {
                            "channel": "qq",
                            "source_id": sid,
                            "author": author,
                            "text": str(res.get("text") or "")[:180],
                        }
                        if part_index is not None:
                            cue["part_index"] = part_index
                            cue["kind"] = next(
                                str(a.get("kind") or "")[:20]
                                for a in res["assets"]
                                if isinstance(a, Mapping)
                                and a.get("position") == part_index
                            )
                        native_links.append(cue)
            except Exception as exc:
                if session is not None and (
                    isinstance(exc, SQLAlchemyError)
                    or session_transaction_invalid(session)
                ):
                    raise
                return False, []
            norm: dict[str, Any] = {
                "namespace": ns,
                "source_id": sid,
                "revision": rev,
            }
            if part_index is not None:
                norm["part_index"] = part_index
            if ref.get("role"):
                norm["role"] = str(ref["role"])
            validated.append(norm)
        return True, validated

    def _transaction_cache(self, session):
        """Keep projections local to one SQL transaction and live desk authority."""
        if session is None:
            return {}
        sync = getattr(session, "sync_session", session)
        tx = sync.get_nested_transaction() or sync.get_transaction()
        if tx is None:
            return {}
        slot = session.info.setdefault((NAMESPACE, id(self), "read"), {})
        if slot.get("transaction") is not tx:
            slot.clear()
            slot["transaction"] = tx
        return slot

    @staticmethod
    def _hub_version(path):
        """Identify a local atomic snapshot without reading any private body."""
        try:
            stat = path.stat()
            return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
        except OSError:
            return None

    async def for_domain(
        self,
        domain,
        persona,
        *,
        with_replies=False,
        session=None,
        linked=None,
        event=None,
        target=None,
        qq_links=None,
        story_query=None,
        unseen=None,
    ):
        """Intersect live hub and inbox records, excluding foreign or stale mirrors."""
        store = getattr(getattr(self.context, "companion_soul", None), "store", None)
        audience = desk_audience(self.context)
        if (
            not self.active
            or not domain
            or not audience
            or not getattr(store, "desk_snapshot_path", None)
        ):
            return {}
        if not isinstance(domain, str):
            return {}
        try:
            account = json.loads(domain)
        except ValueError:
            return {}
        if (
            not isinstance(account, list)
            or len(account) != 6
            or account[0] != "aiocqhttp"
            or account[3:5] != [persona, "FriendMessage"]
            or account[5]
            not in _owner_ids_from_config(self.context.companion_configuration)
        ):
            return {}
        domain_key = scope_domain_hash(domain)

        path = store.desk_snapshot_path
        cache = self._transaction_cache(session)
        slot = (persona, domain, audience, path)

        def snapshot():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
            revoked = {
                r.get("id") for r in data.get("revoked_ids", ()) if isinstance(r, dict)
            }
            return {
                c["id"]: c
                for c in data.get("items", ())
                if isinstance(c, dict)
                and c.get("id")
                and c["id"] not in revoked
                and c.get("persona_id") == persona
                and c.get("visibility") == "owner_private"
                and (
                    (
                        c.get("kind") in ("note", "photo")
                        and c.get("sender", "owner") == "owner"
                    )
                    or (
                        c.get("kind") == "cat_reply"
                        and c.get("sender") == "companion"
                        and c.get("reply_source") == "llm"
                    )
                    or c.get("kind")
                    in {"music_card", "ritual_card", "dream_card", "artwork_card"}
                )
                and not c.get("revoked_ancestor")
                and c.get("domain_hash") == domain_key
            }

        # Use isolated workers for evidence and its transactional rechecks.
        # Capture the version before reading, without a second executor queue.
        submit = (
            desk_read
            if story_query is not None or target is not None
            else asyncio.to_thread
        )
        cached = cache.get(slot)
        cached_version = cached[0] if cached else None

        def read_versioned():
            current = self._hub_version(path)
            if current is None or current == cached_version:
                return current, None
            return current, snapshot()

        version, cards = await submit(read_versioned)
        if version is None:
            return {}
        if cards is None:
            _, cards, rows = cached
        else:
            if not cards:
                return {}
            rows = await store.list_desk_inbox(persona, limit=100)
            if version != await submit(self._hub_version, path):
                return {}
            cache[slot] = (version, cards, rows)
        if target is not None:
            # Reuse only the raw graph of this transaction's exact snapshot.
            # Authorization and revoked ancestors are still checked below.
            graph_key = ("ancestry", slot)
            graph = cache.get(graph_key)
            if graph is None or graph[0] is not cards:
                graph = cache[graph_key] = (cards, desk_ancestry(cards))
            chain = graph[1]
            if target not in chain:
                return {}
            cards = {key: cards[key] for key in (target, *chain[target])}
        if not cards:
            return {}
        linked_key = None
        if event is None or self.context.companion.domain(event) == domain:
            event_flags = (
                (
                    bool(event.get_extra("_companion_history_replay")),
                    bool(event.get_extra("_companion_group_replay")),
                )
                if event is not None
                else None
            )
            linked_key = (
                "linked_messages",
                slot,
                version,
                tuple(sorted(cards.keys())),
                event_flags,
            )
        if linked_key is not None and linked_key in cache:
            messages = cache[linked_key]
        else:
            delivery_epoch = (
                session.info.get("_delivery_check_epoch", 0)
                if session is not None
                else None
            )
            messages = await self._read_linked_messages(cards, domain, event, session)
            if (
                linked_key is not None
                and session is not None
                and session.info.get("_delivery_check_epoch", 0) == delivery_epoch
            ):
                cache[linked_key] = messages
        now = time.time()
        eligible = {}
        for row in rows:
            key = row["item_id"]
            card = cards.get(key)
            if not card:
                continue
            body = row.get("content") or {}
            if "expires_at" in row:
                expires_at = row["expires_at"]
                if (
                    isinstance(expires_at, bool)
                    or not isinstance(expires_at, (int, float))
                    or not math.isfinite(expires_at)
                    or expires_at <= now
                ):
                    continue
            if (
                row["sender_role"] != card.get("sender", "owner")
                or row["kind"] != card["kind"]
                or row["status"] not in {"unread", "seen", "acted"}
                or row["created_at"] > now
                or not isinstance(body, dict)
                or body.get("_desk_audience", audience) != audience
                or body.get("_desk_domain", domain_key) != domain_key
            ):
                continue
            payload = card.get("payload")
            if not isinstance(payload, dict) or any(
                body.get(k) != v for k, v in payload.items()
            ):
                continue
            title, text = payload.get("title") or "", payload.get("text") or ""
            if not title and not text:
                continue
            raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
            stamp = {
                "domain": domain_key,
                "audience": audience,
                "digest": hashlib.sha256(raw).hexdigest(),
                "created_at": row["created_at"],
            }
            raw_refs = [
                *(card.get("source_refs") or ()),
                *(payload.get("source_refs") or ()),
            ]
            native_links = [] if qq_links is not None else None
            ok_ext, validated_ext = await self._validate_external_source_refs(
                domain,
                raw_refs,
                session=session,
                event=event,
                native_links=native_links,
                messages=messages,
            )
            if not ok_ext:
                continue
            if validated_ext:
                stamp["source_refs"] = validated_ext
            if native_links:
                qq_links[key] = native_links
            if card["kind"] == "cat_reply" and (
                not card.get("owner_scope")
                or payload.get("reply_source") != "llm"
                or not payload.get("reply_to")
                or not payload.get("reply_to_version")
            ):
                continue
            eligible[key] = (stamp, title, text, row["status"])

        # A cited music, ritual or REM card belongs to the desk, never to the
        # owner's utterances. Only use it through its exact, still-live parent.
        direct_refs = {
            key: [
                r["source_id"]
                for r in card.get("source_refs") or ()
                if isinstance(r, Mapping)
                and r.get("namespace") in _DESK_REF_NAMESPACES
                and r.get("source_id") in cards
                and r.get("source_kind") != "desk_context"
            ]
            for key, card in cards.items()
            if key in eligible
        }
        required = {sid for ids in direct_refs.values() for sid in ids}
        if story_query and not target:
            from .soul.memory_echoes import shared_story_score

            question, terms = story_query
            for sid, card in cards.items():
                data = card.get("payload") or {}
                if card.get("sender") != "companion" or not isinstance(data, dict):
                    continue
                if card["kind"] == "artwork_card":
                    if not data.get("original_sha256") or not data.get("entry_id"):
                        continue
                elif card["kind"] == "music_card":
                    if not (
                        data.get("playback_confirmed") is True
                        or data.get("share_confirmed") is True
                    ):
                        continue
                else:
                    continue
                if shared_story_score(
                    question,
                    terms,
                    str(data.get("track") or data.get("title") or ""),
                    str(data.get("author") or data.get("text") or ""),
                    time.time()
                    - float(data.get("shared_at") or card.get("created_at") or 0),
                ):
                    required.add(sid)
        if target and target in cards:
            # An explicitly requested context parent (music, ritual or dream)
            # is itself the root of this validation, with no citing child here.
            required.add(target)
        if required:
            required_dreams = {
                cards[sid]["payload"]["dream_id"]
                for sid in required
                if cards[sid].get("kind") == "dream_card"
                and (cards[sid].get("payload") or {}).get("dream_id")
            }
            valid_dreams = set()
            if required_dreams:
                soul = self.context.companion_soul
                now = time.time()
                dreams = await store.list_dream_cards(
                    persona,
                    dream_ids=required_dreams,
                    now=now,
                    limit=len(required_dreams),
                )
                valid_dreams = {
                    d["dream_id"]
                    for d in await soul._authorized_dream_rows(
                        dreams,
                        persona,
                        domain,
                        now,
                        context=self.context,
                    )
                }
            for key in required:
                card = cards[key]
                payload = card.get("payload") or {}
                kind = card["kind"]
                if kind not in {
                    "music_card",
                    "ritual_card",
                    "dream_card",
                    "artwork_card",
                }:
                    continue
                if (
                    kind == "music_card"
                    and payload.get("share_confirmed")
                    and not payload.get("shared_at")
                ):
                    continue
                if kind == "dream_card" and payload.get("dream_id") not in valid_dreams:
                    continue
                ok, _ = await self._validate_external_source_refs(
                    domain,
                    card.get("source_refs"),
                    session=session,
                    event=event,
                    messages=messages,
                )
                if not ok:
                    continue
                eligible[key] = (
                    {
                        "domain": domain_key,
                        "audience": audience,
                        "kind": kind,
                        "digest": _revision(payload),
                        "created_at": payload.get("shared_at") or card.get("created_at"),
                    },
                    payload.get("track") or payload.get("title") or "",
                    payload.get("author") or payload.get("text") or "",
                    "context",
                )
        if not eligible:
            return {}
        from astrbot.core.db.po import ExternalSourceHead

        from .consolidation_schedule import build_domain_event

        sources = self.context.sources
        owner_event = build_domain_event(self.context, domain)
        scope = sources._scope(owner_event) if owner_event else None
        if not scope:
            return {}
        # Check the actual QQ grant before expanding parents. A new desk card
        # can exist before the first grant, but cannot renew a denied ancestor.
        ids = tuple(cache[slot][1])
        heads = select(ExternalSourceHead.source_id).where(
            ExternalSourceHead.scope == scope,
            ExternalSourceHead.namespace == NAMESPACE,
            ExternalSourceHead.source_id.in_(ids),
        )
        query = heads.where(ExternalSourceHead.allowed.is_(False))
        if session is None:
            async with sources.database.get_db() as reader:
                if unseen is None:
                    denied = set(await reader.scalars(query))
                else:
                    # Absence is a lookup hint only. The grant transaction must
                    # recheck origin, policy, occupancy and the live desk.
                    existing = dict(
                        (
                            await reader.execute(
                                heads.add_columns(ExternalSourceHead.allowed)
                            )
                        ).all()
                    )
                    denied = {key for key, allowed in existing.items() if not allowed}
                    unseen.update(key for key in ids if key not in existing)
        else:
            raw = sources.source_validation_rows(session, "desk_denials")
            if raw is None:
                denied = set(await session.scalars(query))
            else:
                denial_key = (scope, slot, version)
                if denial_key not in raw:
                    raw[denial_key] = tuple(await session.scalars(query))
                denied = set(raw[denial_key])
        denied.update(cards.keys() - eligible.keys())
        lineage = desk_ancestry(cards, denied)
        result = {}
        for key, parents in lineage.items():
            stamp, title, text, status = eligible[key]
            if cards[key]["kind"] == "cat_reply":
                payload = cards[key]["payload"]
                stamp.update(
                    reply_to=payload["reply_to"],
                    version=payload["reply_to_version"],
                    dependencies=[
                        {
                            "namespace": NAMESPACE,
                            "source_id": parent,
                            "revision": _revision(result[parent][0]),
                        }
                        for parent in parents[:8]
                    ],
                )
            result[key] = (stamp, title, text, status)
        if (
            not self.active
            or path != store.desk_snapshot_path
            or desk_audience(self.context) != audience
            or version != await submit(self._hub_version, path)
        ):
            return {}
        if linked is not None:
            for key, ids in direct_refs.items():
                if key in result and ids:
                    linked[key] = [
                        (sid, cards[sid]["kind"]) for sid in ids if sid in result
                    ]
        if not with_replies:
            return {
                key: row
                for key, row in result.items()
                if row[3] != "context" and not row[0].get("reply_to")
            }
        return result

    async def for_planning(self, domain, persona):
        """Apply the same per-window withdrawal to unread previews before a private plan."""
        from astrbot.core.db.po import ExternalSourceHead

        from .consolidation_schedule import build_domain_event

        rows = await self.for_domain(domain, persona)
        if not rows:
            return {}
        sources = self.context.sources
        event = build_domain_event(self.context, domain)
        scope = sources._scope(event)
        if not scope:
            return {}
        async with sources.database.get_db() as session:
            heads = await session.scalars(
                select(ExternalSourceHead).where(
                    ExternalSourceHead.scope == scope,
                    ExternalSourceHead.namespace == NAMESPACE,
                    ExternalSourceHead.source_id.in_(list(rows)),
                )
            )
            for head in heads:
                if not head.allowed or _revision(rows[head.source_id][0]) != head.revision:
                    rows.pop(head.source_id, None)
        return rows if self.active else {}

    async def delivery_still_visible(self, session, event, items):
        """Check the exact hub inputs of a previously accepted private share.

        Args:
            session: Current source transaction.
            event: Real owner turn requesting the history.
            items: Required card IDs and content versions.

        Returns:
            Whether the cards and their ancestors are still visible.
        """
        from .diary import _domain_scope, _external_refs_valid

        persona = event.get_extra("_trace_persona_id")
        domain = self._read_domain(event, persona)
        if not self.active or not domain:
            return False
        store = self.context.companion_soul.store
        path = store.desk_snapshot_path
        cache = self._transaction_cache(session)
        items = tuple(items)
        snapshot = await desk_read(
            _delivery_snapshot,
            path,
            persona,
            domain,
            {key for key, _ in items},
            cache.get("delivery_snapshot"),
        )
        cache["delivery_snapshot"] = snapshot
        if snapshot is None:
            return False
        scope = _domain_scope(domain)
        for key, version in items:
            entry = snapshot[1].get(key)
            if (
                entry is None
                or entry[0] != version
                or not await _external_refs_valid(
                    session, scope, [{"namespace": "desk", "source_id": key}, *entry[1]]
                )
            ):
                return False
        return (
            self.active
            and event.get_extra("_trace_persona_id") == persona
            and self.context.companion_soul.store is store
            and store.desk_snapshot_path == path
            and self._read_domain(event, persona) == domain
        )

    async def in_session(self, session, event, source, grant):
        """Validate the precise live body before permitting any replay or generation."""
        if not self(event, source, grant):
            return False
        key = source["source_id"]
        cache = self._transaction_cache(session)
        pending = cache.setdefault("pending", set())
        guard_key = (grant["persona_id"], source["payload"]["domain"], key)
        if guard_key in pending:
            return False
        pending.add(guard_key)
        try:
            domain = self._read_domain(event, grant["persona_id"], source)
            if not domain:
                return False
            # Resolve only this root and its ancestors. Later notes may refer to
            # the reply we're checking. Reuse only the raw snapshot in this
            # transaction and always recheck exact dependencies and audience.
            async with asyncio.timeout(DESK_EVIDENCE_TIMEOUT):
                rows = await self.for_domain(
                    domain,
                    grant["persona_id"],
                    with_replies=True,
                    session=session,
                    event=event,
                    target=key,
                )
            row = rows.get(key)
            return bool(
                row and row[0] == source["payload"] and self(event, source, grant)
            )
        except TimeoutError as exc:
            # Cancellation inside the driver can invalidate the transaction.
            # Let its owner roll back; never continue or commit partial writes.
            if session_transaction_invalid(session):
                raise RuntimeError("Desk evidence transaction interrupted") from exc
            return False
        except (OSError, ValueError, TypeError, AttributeError):
            if session_transaction_invalid(session):
                raise
            return False
        finally:
            pending.discard(guard_key)

    async def issue(self, event):
        """Return factual desk evidence and a reference for each consumed source."""
        sources = self.context.sources
        turn_ctx = get_companion_turn_context(event, self.context)
        persona = (
            turn_ctx.persona_id
            if turn_ctx is not None
            else event.get_extra("_trace_persona_id")
        )
        domain = (
            turn_ctx.owner_domain
            if (turn_ctx is not None and turn_ctx.persona_id == persona)
            else verified_owner_turn_domain(
                self.context, persona_id=persona, event=event
            )
        )
        question = event.get_message_str() or ""
        wants_reply = any(
            word in question
            for word in ("回条", "回信", "手写回复", "便签回复", "你在书桌", "你在桌上")
        )
        asks_desk = wants_reply or any(
            word in question for word in ("便签", "书桌", "纸条", "桌上")
        )
        linked = {}
        qq_links = {}
        terms, _ = _extract_lexical_terms(question)
        unseen = set()
        rows = await self.for_domain(
            domain,
            persona,
            with_replies=True,
            linked=linked,
            qq_links=qq_links,
            story_query=(question, terms),
            unseen=unseen,
            event=event,
        )
        candidates = []
        replies = {}

        def _root_note(reply_key: str) -> str | None:
            seen = {reply_key}
            cur = rows[reply_key][0].get("reply_to")
            while cur and cur in rows and cur not in seen:
                seen.add(cur)
                nxt = rows[cur][0].get("reply_to")
                if not nxt:
                    return cur
                cur = nxt
            return None

        for key, (stamp, title, text, status) in rows.items():
            if wants_reply and stamp.get("reply_to"):
                root = _root_note(key)
                if root and (
                    root not in replies
                    or stamp["created_at"] > rows[replies[root]][0]["created_at"]
                ):
                    replies[root] = key
        for key, (stamp, title, text, status) in rows.items():
            if stamp.get("reply_to") or status == "context":
                continue
            direct = (title + " " + text).casefold()
            local_terms = {term for term in terms if term in direct}
            context = [cue["text"] for cue in qq_links.get(key, ())]
            for parent, _ in linked.get(key, ()):
                _, label, body, _ = rows[parent]
                context.extend((label, body))
            # Tie a later question to a cited subject even if the note itself
            # uses a pronoun. Related material cannot make a stale source live.
            context_terms = {
                term for value in context for term in terms if term in value.casefold()
            } - local_terms
            overlap = len(local_terms)
            if asks_desk or len(context_terms) >= 2:
                overlap += len(context_terms)
            if status == "unread" or overlap or key in replies:
                candidates.append((overlap, key in replies, stamp["created_at"], key))
        selected, refs, checked = [], {}, {}

        async def authorize(key):
            if key in checked:
                return checked[key]
            stamp = rows[key][0]
            try:
                current = await sources.read_external_source(event, NAMESPACE, key)
                if (
                    current.get("state") != "available"
                    or current.get("payload") != stamp
                ):
                    current = await sources.observe_external_source(
                        event, NAMESPACE, key, stamp, immutable=True
                    )
            except ValueError:
                checked[key] = None
                return None
            ref = SourceReference(
                namespace=NAMESPACE,
                source_id=key,
                revision=current["revision"],
                scope=sources._scope(event),
                persona_id=persona,
            )
            checked[key] = ref
            return ref

        async def authorize_group(ids):
            # Batch just the verified ancestors of the chosen reply. Neither
            # other candidates nor absent grants are considered readable here.
            group = {
                identity: rows[identity][0]
                for identity in ids
                if identity in rows and identity not in checked
            }
            if not group or (len(group) == 1 and not unseen.issuperset(group)):
                return
            scope = sources._scope(event)
            refs_by_id = {
                identity: SourceReference(
                    namespace=NAMESPACE,
                    source_id=identity,
                    revision=_revision(stamp),
                    scope=scope,
                    persona_id=persona,
                )
                for identity, stamp in group.items()
            }
            if not unseen.issuperset(group):
                async with sources.database.get_db() as session:
                    await session.execute(sql_text("BEGIN"))
                    sources.share_source_validation_rows(session)
                    allowed = await sources.external_revision_access_in_session(
                        session, event, refs_by_id.values()
                    )
                for identity, ref in refs_by_id.items():
                    if allowed.get(ref):
                        checked[identity] = ref
            fresh = {
                identity: stamp
                for identity, stamp in group.items()
                if identity not in checked and not stamp.get("dependencies")
            }
            if not fresh or (len(fresh) == 1 and not unseen.issuperset(fresh)):
                return
            try:
                created = await sources.observe_new_external_sources(
                    event, NAMESPACE, fresh
                )
            except ValueError:
                # A denied singleton is final. Only a failed multi-item batch
                # needs individual checks to preserve independent siblings.
                if len(fresh) == 1:
                    checked[next(iter(fresh))] = None
                return
            for identity, revision in created.items():
                if refs_by_id[identity].revision == revision:
                    checked[identity] = refs_by_id[identity]

        ranked = sorted(candidates, reverse=True)[:6]
        # A specific desk question should not trigger unrelated unread cards
        # or their entire reply trees. Keep ties and multi-subject matches.
        if asks_desk and ranked and ranked[0][0] >= 2:
            ranked = [item for item in ranked if item[0]]
        # Read the two highest-ranked cards together with their exact
        # ancestors, preserving individual validation on a miss or denial.
        batch = set()
        for *_, key in ranked[:2]:
            batch.add(key)
            if linked.get(key):
                batch.add(linked[key][0][0])
            if reply_id := replies.get(key):
                batch.add(reply_id)
                batch.update(
                    ref["source_id"] for ref in rows[reply_id][0]["dependencies"][:8]
                )
        await authorize_group(batch)
        for *_, key in ranked:
            if not self.active:
                return [], ()
            if not (ref := await authorize(key)):
                continue
            refs[key] = ref
            stamp, title, text, status = rows[key]
            note = {
                "item_id": key,
                "title": title[:64] if title != text else "",
                "body": text[:360],
                "created_at": stamp["created_at"],
                "status": status,
            }
            if stamp.get("source_refs"):
                note["source_refs"] = list(stamp["source_refs"])
            if qq_links.get(key) and (asks_desk or status != "unread"):
                note["referenced_messages"] = qq_links[key][:4]
            if linked.get(key):
                parent, kind = linked[key][0]
                parent_ref = await authorize(parent)
                if not parent_ref:
                    continue
                refs[parent] = parent_ref
                _, label, body, _ = rows[parent]
                note["referenced_card"] = {
                    "item_id": parent,
                    "kind": kind,
                    "title": label[:80],
                    "author": "companion"
                    if kind in {"cat_reply", "music_card", "dream_card", "artwork_card"}
                    else "owner",
                    "uploader" if kind == "music_card" else "body": body[:180],
                }
            if reply_id := replies.get(key):
                letter, _, body, _ = rows[reply_id]
                deps = [ref["source_id"] for ref in letter["dependencies"]][:8]
                verified = {}
                await authorize_group(deps)
                for source in [*deps, reply_id]:
                    dep = await authorize(source)
                    if not dep:
                        break
                    verified[source] = dep
                else:
                    note["desk_reply"] = {
                        "item_id": reply_id,
                        "reply_to": letter["reply_to"],
                        "version": letter["version"],
                        "author": "companion",
                        "channel": "desk",
                        "created_at": letter["created_at"],
                        "text": body[:360],
                    }
                    refs.update(verified)
            selected.append(note)
            if len(selected) == 2:
                break
        if domain and len(selected) < 2 and not asks_desk:
            from datetime import datetime

            from .soul.memory_echoes import EchoExposureTracker, shared_story_score

            now = time.time()
            options = []
            for key, (stamp, title, body, status) in rows.items():
                if (
                    status != "context"
                    or stamp.get("kind") not in {"artwork_card", "music_card"}
                    or key in refs
                ):
                    continue
                score = shared_story_score(
                    question, terms, title, body, now - stamp["created_at"]
                )
                if score:
                    options.append((score, stamp["created_at"], key))
            # A direct question about a named, verified item can follow an
            # incidental recollection even if its exposure was already charged.
            direct = set()
            if any(
                cue in question
                for cue in (
                    "谁唱",
                    "哪首",
                    "叫什么",
                    "哪一版",
                    "哪张画",
                    "哪幅画",
                    "什么时候分享",
                    "还记得",
                )
            ):
                for _, _, candidate in options:
                    stamp, title, body, _ = rows[candidate]
                    names = (title, body) if stamp["kind"] == "music_card" else (title,)
                    if any(
                        len(name.strip()) >= 2
                        and name.casefold() in question.casefold()
                        for name in names
                    ):
                        direct.add(candidate)
            ranked_stories = sorted(
                options, key=lambda row: (row[2] in direct, *row), reverse=True
            )
            for _, created, key in ranked_stories[:2]:
                stamp, title, body, status = rows[key]
                if not (ref := await authorize(key)):
                    continue
                scope = scope_domain_hash(domain)
                tracker = getattr(self, "_story_tracker", None)
                if tracker is None:
                    tracker = await asyncio.to_thread(
                        EchoExposureTracker,
                        db_path=self.context.companion_soul.store.db_path,
                    )
                    self._story_tracker = tracker
                token = (scope, persona, key, ref.revision)
                if event.get_extra("_shared_story_token") != token:
                    if not await asyncio.to_thread(
                        tracker.reserve,
                        scope_key=scope,
                        persona_id=persona,
                        ref_id=key,
                        local_date=datetime.fromtimestamp(now).date().isoformat(),
                        now_ts=now,
                    ) and not (len(direct) == 1 and key in direct):
                        continue
                    event.set_extra("_shared_story_token", token)
                if turn_ctx is not None:
                    current_ctx = get_companion_turn_context(event, self.context)
                    if (
                        current_ctx is None
                        or current_ctx.persona_id != persona
                        or current_ctx.owner_domain != domain
                    ):
                        return [], ()
                elif domain != verified_owner_turn_domain(
                    self.context, persona_id=persona, event=event
                ):
                    return [], ()
                refs[key] = ref
                selected.append(
                    {
                        "root_source_id": key,
                        "medium": stamp["kind"],
                        "date": datetime.fromtimestamp(created).date().isoformat(),
                        "title": title[:45],
                        "body": body[:90],
                    }
                )
                break
        return (selected, tuple(refs.values())) if self.active else ([], ())
