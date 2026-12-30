"""Source identity and current read authority owned by the original AstrBot host."""

import asyncio
import copy
import hashlib
import json
import math
import re
import time
from collections import OrderedDict
from contextlib import aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache
from pathlib import Path

from sqlalchemy import func, text
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import select, update

from astrbot import logger
from astrbot.core.db import run_idempotent_tx, session_transaction_invalid
from astrbot.core.db.po import (
    ExternalSourceFetch,
    ExternalSourceGrant,
    ExternalSourceHead,
    ExternalSourceObservation,
    ExternalSourceRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.exceptions import SourceAttachmentUnavailable
from astrbot.core.message.components import At, File, Image, Record, Reply, Video
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.media_utils import file_uri_to_path, is_file_uri
from astrbot.core.utils.owned_media import (
    SOURCE_INLINE_THRESHOLD,
    compact_inline_reference,
    legacy_owned_media_digest,
    resolve_legacy_owned_media,
)

_delivery_dependencies = ContextVar("host_delivery_dependencies", default=None)
_ACTIVE_SOURCE_CALL_MEMO: ContextVar[tuple[int, dict] | None] = ContextVar(
    "_active_source_call_memo", default=None
)


@lru_cache(maxsize=512)
def _parse_scope_or_domain_tuple(raw: str) -> tuple:
    """Parse an immutable JSON list string (scope/domain) into a cached tuple."""
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("Expected JSON list")
    return tuple(parsed)


_SESSION_RO_JSON_MEMO_MAX_ENTRIES = 512
_TURN_EXTERNAL_CACHE_MAX_ENTRIES = 4096
_REQUIRED_SOURCE_CAS_TRIGGERS = frozenset(
    {
        "tr_cas_source_heads_insert",
        "tr_cas_source_heads_insert_scoped",
        "tr_cas_source_heads_update",
        "tr_cas_source_heads_delete",
        "tr_cas_source_revisions_insert",
        "tr_cas_source_revisions_insert_scoped",
        "tr_cas_source_revisions_update",
        "tr_cas_source_revisions_delete",
        "tr_cas_external_source_heads_insert",
        "tr_cas_external_source_heads_update",
        "tr_cas_external_source_heads_delete",
        "tr_cas_external_source_revisions_insert",
        "tr_cas_external_source_revisions_update",
        "tr_cas_external_source_revisions_delete",
        "tr_cas_external_source_grants_insert",
        "tr_cas_external_source_grants_update",
        "tr_cas_external_source_grants_delete",
    }
)


@dataclass(frozen=True, slots=True)
class _GrantRow:
    """Detached grant fields safe to share across read sessions in one turn."""

    scope: str
    namespace: str
    source_id: str
    persona_id: str
    origin_id: str
    origin_revision: str
    granted_by: str
    source_revision: str | None


class _BoundedSessionMemo(dict):
    """Transaction-scoped read-only decode memo that stops growing at max_entries."""

    __slots__ = ("_max_entries",)

    def __init__(self, max_entries: int = _SESSION_RO_JSON_MEMO_MAX_ENTRIES) -> None:
        super().__init__()
        self._max_entries = max_entries

    def __setitem__(self, key, value) -> None:
        if key not in self and len(self) >= self._max_entries:
            return
        super().__setitem__(key, value)


def _session_ro_json_memo(session) -> dict | None:
    """Return a bounded transaction-pinned read-only JSON decode memo on ``session.info``."""
    info = getattr(session, "info", None)
    sync_session = getattr(session, "sync_session", None)
    if not isinstance(info, dict) or sync_session is None:
        return None
    tx = sync_session.get_transaction()
    if tx is None:
        return None
    entry = info.get("_ro_json_memo")
    if entry is not None and entry[0] is tx:
        return entry[1]
    memo: dict = _BoundedSessionMemo()
    info["_ro_json_memo"] = (tx, memo)
    return memo


def _normalize_component_json_value(value, encoder):
    if value is None or type(value) in (str, int, float, bool):
        return value
    if isinstance(value, Enum):
        return _normalize_component_json_value(value.value, encoder)
    if isinstance(value, dict):
        return {
            (k.value if isinstance(k, Enum) else str(k)): _normalize_component_json_value(
                v, encoder
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_normalize_component_json_value(item, encoder) for item in value]
    encoded = encoder(value)
    if encoded is not value:
        return _normalize_component_json_value(encoded, encoder)
    return encoded


def _component_to_json_dict(component):
    """Serialize a message component to its exact JSON-decoded dict without round-tripping JSON."""
    if hasattr(component, "model_dump"):
        return component.model_dump(mode="json")
    if hasattr(component, "dict") and hasattr(component, "__json_encoder__"):
        return _normalize_component_json_value(
            component.dict(), component.__json_encoder__
        )
    return json.loads(component.json())


@dataclass(frozen=True, slots=True)
class _NativeHead:
    """Detached head fields used by read-only source validation."""

    scope: str
    source_id: str
    revision: str
    allowed: bool
    conflicted: bool


@dataclass(frozen=True, slots=True)
class _NativeContent:
    """Original bytes as text, still subject to revision and payload checks."""

    content: str


# Sentinel stored in transaction-local native row caches once original.content
# has been verified and decoded into native_decoded, releasing large raw JSON strings.
_DECODED_NATIVE_SENTINEL = _NativeContent("")


def _check_key(c):
    return (
        c[0],
        id(c[1]),
        c[2],
        c[3],
        c[4].get("source_id"),
        c[4].get("revision"),
        c[5].get("origin_id"),
    )


class _UniqueChecksList(list):
    __slots__ = ("_seen",)

    def __init__(self, iterable=()):
        super().__init__()
        self._seen: set = set()
        for item in iterable:
            self.append(item)

    def append(self, item) -> None:
        key = _check_key(item)
        if key not in self._seen:
            self._seen.add(key)
            super().append(item)


@dataclass(frozen=True)
class SourceObservation:
    """An immutable pre-processing snapshot, with private content excluded from repr."""

    scope: str
    source_id: str
    operation: str
    revision: str | None = None
    content: str | None = field(default=None, repr=False)
    compact_delivery: bool = False


@lru_cache(maxsize=256)
def _encode_scope_key(
    platform_name: str, platform_id: str, self_id: str, kind_value: str, target: str
) -> str:
    return json.dumps(
        [platform_name, platform_id, self_id, kind_value, target],
        ensure_ascii=False,
        separators=(",", ":"),
    )


class SourceManager:
    """Use host sessions without another runtime, client or event queue.

    Notes:
        Namespace policies are trusted synchronous, side-effect-free callables
        and can be checked again before a result is returned. A policy may also
        expose async ``in_session(session, event, source, grant)`` to read local
        configuration in the same source transaction. In that case the callable
        remains a synchronous live-owner/configuration guard; it is rechecked
        after traversal, while ``in_session`` authorizes database-backed rules.
        Neither method may do network work; publication can hold a write lock.
        A policy whose decision is identical for every valid origin grant of
        the selected persona may set ``grant_independent = True``.
    """

    def __init__(self, database):
        self.database = database
        self.platform_state = None
        self.external_source_policies = {}
        self._recall_watches: dict[tuple[str, str], set[asyncio.Event]] = {}
        self._recall_listeners: set = set()
        self._revoked_keys: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._error_notice_claims: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._write_epoch: int = 0
        self._source_trigger_schema: int | None = None

    def add_recall_listener(self, listener) -> None:
        if callable(listener):
            self._recall_listeners.add(listener)

    def remove_recall_listener(self, listener) -> None:
        self._recall_listeners.discard(listener)

    def is_recently_revoked(self, scope: str, source_id: str) -> bool:
        return (str(scope), str(source_id)) in self._revoked_keys

    def _emit_recall_listeners(self, scope: str, source_id: str) -> None:
        key = (str(scope), str(source_id))
        self._revoked_keys[key] = None
        self._revoked_keys.move_to_end(key)
        while len(self._revoked_keys) > 4096:
            self._revoked_keys.popitem(last=False)
        for listener in tuple(self._recall_listeners):
            try:
                listener(key[0], key[1])
            except Exception:
                continue

    @contextmanager
    def watch_recalls(self, references):
        """Track recalls while a native request crosses the storage/SDK boundary.

        Args:
            references: Exact trusted account/window scope and source ID pairs.

        Yields:
            An event set when any of those sources is recalled.
        """
        keys = set(references)
        recalled = asyncio.Event()
        for key in keys:
            self._recall_watches.setdefault(key, set()).add(recalled)
        try:
            yield recalled
        finally:
            for key in keys:
                watchers = self._recall_watches[key]
                watchers.remove(recalled)
                if not watchers:
                    del self._recall_watches[key]

    async def reserve_external_fetch(self, event, namespace, source_id):
        """Claim an ordered generation across one window's external namespace.

        Args:
            event: Actual account/window whose external read is being started.
            namespace: Registered source family.
            source_id: Canonical request identity known before provider response.

        Returns:
            A positive generation used to reject late older results.

        Raises:
            ValueError: The acquisition identity is malformed.
        """
        scope = self._scope(event)
        if (
            not isinstance(scope, str)
            or not isinstance(namespace, str)
            or not namespace
            or not isinstance(source_id, str)
            or not source_id
        ):
            raise ValueError("External fetch identity is invalid")
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            # The empty identity is reserved for the namespace sequence; callers
            # cannot reserve it. Existing per-key counters seed its first value.
            sequence = await session.get(ExternalSourceFetch, (scope, namespace, ""))
            if sequence is None:
                previous = (
                    await session.execute(
                        select(func.max(ExternalSourceFetch.generation)).where(
                            ExternalSourceFetch.scope == scope,
                            ExternalSourceFetch.namespace == namespace,
                        )
                    )
                ).scalar_one()
                sequence = ExternalSourceFetch(
                    scope=scope,
                    namespace=namespace,
                    source_id="",
                    generation=previous or 0,
                )
                session.add(sequence)
            sequence.generation += 1
            sequence.updated_at = time.time()
            row = await session.get(ExternalSourceFetch, (scope, namespace, source_id))
            if row is None:
                row = ExternalSourceFetch(
                    scope=scope,
                    namespace=namespace,
                    source_id=source_id,
                    generation=sequence.generation,
                )
                session.add(row)
            else:
                row.generation = sequence.generation
                row.updated_at = time.time()
            await session.commit()
            return row.generation

    async def _authorize_observation(
        self,
        session,
        event,
        scope,
        namespace,
        source_id,
        revision,
        payload,
        policy,
        persona,
        origin_id,
        original,
        checks,
    ):
        """Check a grant against its exact origin and the current policy."""
        grant_view = {
            "persona_id": persona,
            "origin_id": origin_id,
            "origin_revision": original["revision"],
            "granted_by": event.get_sender_id(),
            "source_revision": revision,
        }
        source_view = {
            "scope": scope,
            "namespace": namespace,
            "source_id": source_id,
            "revision": revision,
            "payload": payload,
        }
        transactional = getattr(policy, "in_session", None)
        allowed = (
            await transactional(session, event, source_view, grant_view)
            if callable(transactional)
            else policy(event, source_view, grant_view)
        )
        if (
            not allowed
            or self.external_source_policies.get(namespace) is not policy
            or self._scope(event) != scope
            or event.get_extra("_trace_persona_id") != persona
        ):
            raise ValueError("External source authority denied access")
        checks.append((namespace, policy, scope, persona, source_view, grant_view))

    async def observe_new_external_sources(
        self, event, namespace, entries, *, memory_policy=None
    ):
        """Publish independent new immutable leaves in one owner transaction.

        Args:
            event: Original platform message used to grant each item.
            namespace: Single source family with a transactional policy.
            entries: Mapping from exact source IDs to independent payloads.
            memory_policy: Only the active memory interpreter may grant an
                unchanged interpretation to a new real message in this batch.

        Returns:
            Newly committed IDs and revisions. Existing grants, changed
            revisions and dependencies follow the single-source path.

        Raises:
            ValueError: Invalid inputs or a changed origin, policy or audience.
        """
        scope = self._scope(event)
        persona = event.get_extra("_trace_persona_id")
        policy = self.external_source_policies.get(namespace)
        origin_id = str(event.message_obj.message_id or "")
        if (
            not isinstance(scope, str)
            or not scope
            or not origin_id
            or not isinstance(namespace, str)
            or not namespace
            or not isinstance(persona, str)
            or not persona
            or not callable(policy)
            or not callable(getattr(policy, "in_session", None))
            or not isinstance(entries, dict)
        ):
            raise ValueError("Invalid external source batch")
        if memory_policy is not None and (
            namespace != "companion_memory" or policy is not memory_policy
        ):
            raise ValueError("Memory interpretation owner changed")
        actor = event.get_sender_id()
        incoming = {}
        for identity, payload in entries.items():
            if (
                not isinstance(identity, str)
                or not identity
                or not isinstance(payload, dict)
            ):
                raise ValueError("Invalid external source identity")
            if payload.get("dependencies", []) != []:
                continue
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            incoming[identity] = (encoded, hashlib.sha256(encoded.encode()).hexdigest())
        if not incoming:
            return {}
        checks = []
        committed = {}
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            self.share_source_validation_rows(session)
            original = await self.read_in_session(
                session, event, origin_id, _checks=checks
            )
            if original.get("state") != "available":
                raise ValueError("External grant requires an actual available source")

            def occupied(model):
                return select(model.source_id).where(
                    model.scope == scope,
                    model.namespace == namespace,
                    model.source_id.in_(tuple(incoming)),
                )

            existing = set(
                await session.scalars(
                    occupied(ExternalSourceHead).union_all(
                        occupied(ExternalSourceRevision), occupied(ExternalSourceGrant)
                    )
                )
            )
            renewable = set()
            if memory_policy is not None and existing:
                h, r, g = (
                    ExternalSourceHead,
                    ExternalSourceRevision,
                    ExternalSourceGrant,
                )
                rows = await session.execute(
                    select(h.source_id, h.revision, r.payload)
                    .join(
                        r,
                        (h.scope == r.scope)
                        & (h.namespace == r.namespace)
                        & (h.source_id == r.source_id)
                        & (h.revision == r.revision),
                    )
                    .where(
                        h.scope == scope,
                        h.namespace == namespace,
                        h.source_id.in_(existing),
                        h.allowed,
                        ~select(g.source_id)
                        .where(
                            g.scope == scope,
                            g.namespace == namespace,
                            g.source_id == h.source_id,
                            g.persona_id == persona,
                            g.origin_id == origin_id,
                        )
                        .exists(),
                    )
                )
                renewable = {
                    sid for sid, rev, raw in rows if incoming[sid] == (raw, rev)
                }
            pending = []
            for identity, (encoded, revision) in incoming.items():
                if identity in existing and identity not in renewable:
                    continue
                await self._authorize_observation(
                    session,
                    event,
                    scope,
                    namespace,
                    identity,
                    revision,
                    json.loads(encoded),
                    policy,
                    persona,
                    origin_id,
                    original,
                    checks,
                )
                key = {"scope": scope, "namespace": namespace, "source_id": identity}
                if identity not in renewable:
                    pending.extend(
                        (
                            ExternalSourceHead(**key, revision=revision, allowed=True),
                            ExternalSourceRevision(
                                **key, revision=revision, payload=encoded
                            ),
                        )
                    )
                pending.append(
                    ExternalSourceGrant(
                        **key,
                        persona_id=persona,
                        origin_id=origin_id,
                        origin_revision=original["revision"],
                        granted_by=actor,
                        source_revision=revision,
                    )
                )
                committed[identity] = revision
            if (
                event.get_sender_id() != actor
                or str(event.message_obj.message_id or "") != origin_id
                or not self._authority_current(event, checks)
            ):
                raise ValueError("External source authority changed during the batch")
            session.info.pop("source_validation_read_snapshot", None)
            session.add_all(pending)
            await session.flush()
            if (
                event.get_sender_id() != actor
                or str(event.message_obj.message_id or "") != origin_id
                or not self._authority_current(event, checks)
            ):
                raise ValueError("External source authority changed during the batch")
            await session.commit()
        return committed

    async def observe_external_source(
        self,
        event,
        namespace,
        source_id,
        payload,
        *,
        grant_source=None,
        immutable=False,
        reject_withdrawn=False,
        observation=None,
        acquisition_key=None,
        acquisition_generation=None,
    ):
        """Record an authorized external post without inserting a chat event.

        Args:
            event: Actual admin/viewing event owning the external grant.
            namespace: External source family, such as ``qzone``.
            source_id: Provider-owned author/post identity.
            payload: Exact normalized content projection selected by its producer.
            grant_source: Optional trusted exact native source ID/revision for a
                technical wake. No fabricated current user message is inserted.
            reject_withdrawn: Recheck withdrawal under the write lock.
            immutable: An actual execution artifact cannot be revised or re-granted
                through old-receipt reuse after explicit withdrawal.
            observation: Optional complete API metadata, retained atomically under
                this content revision without becoming its semantic identity.
            acquisition_key: Optional canonical read identity used for stale-result
                protection before the provider's actual source ID is known.
            acquisition_generation: Generation reserved when this read started.

        Returns:
            Content-free durable receipt; source text and media stay in the external table.

        Raises:
            ValueError: Scope, namespace, identity or payload is invalid.
        """
        scope = self._scope(event)
        if (
            not isinstance(scope, str)
            or not isinstance(namespace, str)
            or not namespace
            or not isinstance(source_id, str)
            or not source_id
            or not isinstance(payload, dict)
            or type(immutable) is not bool
            or observation is not None
            and not isinstance(observation, dict)
            or acquisition_key is not None
            and (
                not isinstance(acquisition_key, str)
                or not acquisition_key
                or type(acquisition_generation) is not int
                or acquisition_generation < 1
            )
        ):
            raise ValueError("External source identity is invalid")
        if grant_source is not None and (
            not isinstance(grant_source, tuple)
            or len(grant_source) != 2
            or any(not isinstance(value, str) or not value for value in grant_source)
        ):
            raise ValueError("External grant requires an exact native source revision")
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        revision = hashlib.sha256(encoded.encode()).hexdigest()
        payload = json.loads(encoded)
        observation_encoded, observation_revision = None, None
        if observation is not None:
            observation_encoded = json.dumps(
                observation,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            observation_revision = hashlib.sha256(
                observation_encoded.encode()
            ).hexdigest()
        dependencies = payload.get("dependencies", [])
        if not isinstance(dependencies, list):
            raise ValueError("Dependencies must be exact source citations")
        policy = self.external_source_policies.get(namespace)
        persona = event.get_extra("_trace_persona_id")
        if not callable(policy) or not isinstance(persona, str) or not persona:
            raise ValueError("External source authority is unavailable")
        checks = []
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            origin_id, origin_revision = grant_source or (
                str(event.message_obj.message_id or ""),
                None,
            )
            if len(dependencies) >= 2:
                # No mutations occur until the authority has checked every
                # dependency. Share raw rows only during that read phase.
                self.share_source_validation_rows(session)
            original = await self.read_in_session(
                session, event, origin_id, revision=origin_revision, _checks=checks
            )
            if original.get("state") != "available":
                raise ValueError("External grant requires an actual available source")
            if not await self._dependencies_available(
                session, event, dependencies, checks=checks
            ):
                raise ValueError("Dependency is unavailable for source publication")
            await self._authorize_observation(
                session,
                event,
                scope,
                namespace,
                source_id,
                revision,
                payload,
                policy,
                persona,
                origin_id,
                original,
                checks,
            )
            session.info.pop("source_validation_read_snapshot", None)
            stale = False
            if acquisition_key is not None:
                fetch = await session.get(
                    ExternalSourceFetch, (scope, namespace, acquisition_key)
                )
                if fetch is None or acquisition_generation > fetch.generation:
                    raise ValueError("External fetch generation is unavailable")
                stale = acquisition_generation < fetch.generation
            head = await session.get(ExternalSourceHead, (scope, namespace, source_id))
            if reject_withdrawn and head is not None and not head.allowed:
                raise ValueError(
                    "Memory interpretation was withdrawn and cannot be restored"
                )
            if acquisition_key is not None and head is not None:
                stale = stale or acquisition_generation < head.fetch_generation
            if stale and not (
                head is not None and head.allowed and head.revision == revision
            ):
                if (
                    await session.get(
                        ExternalSourceRevision, (scope, namespace, source_id, revision)
                    )
                    is None
                ):
                    session.add(
                        ExternalSourceRevision(
                            scope=scope,
                            namespace=namespace,
                            source_id=source_id,
                            revision=revision,
                            payload=encoded,
                        )
                    )
                if observation_encoded is not None:
                    identity = (
                        scope,
                        namespace,
                        source_id,
                        revision,
                        observation_revision,
                    )
                    if await session.get(ExternalSourceObservation, identity) is None:
                        session.add(
                            ExternalSourceObservation(
                                scope=scope,
                                namespace=namespace,
                                source_id=source_id,
                                source_revision=revision,
                                revision=observation_revision,
                                payload=observation_encoded,
                            )
                        )
                if not self._authority_current(event, checks):
                    raise ValueError("External source authority denied access")
                await session.commit()
                stale_receipt = {
                    "state": "stale",
                    "namespace": namespace,
                    "source_id": source_id,
                    "revision": revision,
                }
                if observation_revision is not None:
                    stale_receipt["observation_revision"] = observation_revision
                return stale_receipt
            if (
                immutable
                and head is not None
                and (
                    not head.allowed
                    or head.revision != revision
                    or (
                        getattr(policy, "allow_verified_origin_renewal", False) is not True
                        and await session.get(
                            ExternalSourceGrant,
                            (scope, namespace, source_id, persona, origin_id),
                        ) is None
                    )
                )
            ):
                raise ValueError(
                    "An immutable source cannot be restored from an old receipt"
                )
            duplicate = head is not None and head.revision == revision and head.allowed
            if head is None:
                head = ExternalSourceHead(
                    scope=scope, namespace=namespace, source_id=source_id
                )
                session.add(head)
            head.revision, head.allowed = revision, True
            if acquisition_key is not None:
                # An older alias may confirm identical authorized content, but
                # cannot let an intermediate different result rewind the head.
                head.fetch_generation = max(
                    head.fetch_generation, acquisition_generation
                )
            if (
                await session.get(
                    ExternalSourceRevision, (scope, namespace, source_id, revision)
                )
                is None
            ):
                session.add(
                    ExternalSourceRevision(
                        scope=scope,
                        namespace=namespace,
                        source_id=source_id,
                        revision=revision,
                        payload=encoded,
                    )
                )
            grant = await session.get(
                ExternalSourceGrant, (scope, namespace, source_id, persona, origin_id)
            )
            if grant is None:
                grant = ExternalSourceGrant(
                    scope=scope,
                    namespace=namespace,
                    source_id=source_id,
                    persona_id=persona,
                    origin_id=origin_id,
                    origin_revision=original["revision"],
                    granted_by=event.get_sender_id(),
                )
                session.add(grant)
            elif (
                grant.origin_revision != original["revision"]
                or grant.granted_by != event.get_sender_id()
            ):
                raise ValueError(
                    "External source grant conflicts with its original source"
                )
            grant.source_revision = revision
            if observation_encoded is not None:
                identity = scope, namespace, source_id, revision, observation_revision
                if await session.get(ExternalSourceObservation, identity) is None:
                    session.add(
                        ExternalSourceObservation(
                            scope=scope,
                            namespace=namespace,
                            source_id=source_id,
                            source_revision=revision,
                            revision=observation_revision,
                            payload=observation_encoded,
                        )
                    )
            if not self._authority_current(event, checks):
                raise ValueError("External source authority denied access")
            await session.commit()
        receipt = {
            "state": "duplicate" if duplicate else "recorded",
            "namespace": namespace,
            "source_id": source_id,
            "revision": revision,
        }
        if observation_revision is not None:
            receipt["observation_revision"] = observation_revision
        return receipt

    async def read_external_source(
        self, event, namespace, source_id, *, observation_revision=None
    ):
        """Read current source authority before selecting any private API observation.

        Args:
            event: Actual account/window and current selected persona.
            namespace: Registered source family, retaining its live policy.
            source_id: Exact source identity selected by a trusted consumer.
            observation_revision: Optional exact API-observation fingerprint.

        Returns:
            Current source projection, optionally including its exact full API
            observation. Default reads keep the existing result and prompt shape.

        Raises:
            ValueError: Source or observation identity is malformed.
        """
        scope = self._scope(event)
        if (
            not isinstance(scope, str)
            or not isinstance(namespace, str)
            or not namespace
            or not isinstance(source_id, str)
            or not source_id
            or observation_revision is not None
            and (
                not isinstance(observation_revision, str)
                or len(observation_revision) != 64
                or any(
                    character not in "0123456789abcdef"
                    for character in observation_revision
                )
            )
        ):
            raise ValueError("External source identity is invalid")
        policy = self.external_source_policies.get(namespace)
        persona = event.get_extra("_trace_persona_id")
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            # Retain raw rows only for this read transaction and its nested policies.
            session.info["external_source_read_snapshot"] = {}
            checks = []
            result = await self._read_external_in_session(
                session, event, namespace, source_id, checks=checks
            )
            if observation_revision is not None and result.get("state") == "available":
                observation = await session.get(
                    ExternalSourceObservation,
                    (
                        scope,
                        namespace,
                        source_id,
                        result["revision"],
                        observation_revision,
                    ),
                )
                if (
                    observation is None
                    or hashlib.sha256(observation.payload.encode()).hexdigest()
                    != observation_revision
                ):
                    return {"state": "unavailable"}
                try:
                    payload = json.loads(observation.payload)
                except ValueError:
                    return {"state": "unavailable"}
                result["observation"] = {
                    "revision": observation_revision,
                    "observed_at": observation.observed_at,
                    "payload": payload,
                }
            if (
                self.external_source_policies.get(namespace) is not policy
                or self._scope(event) != scope
                or event.get_extra("_trace_persona_id") != persona
                or not self._authority_current(event, checks)
            ):
                return {"state": "unavailable"}
            return result

    async def _acquire_turn_source_bundle(self, session, event, scope):
        """Acquire a snapshot-pinned TurnSourceCacheBundle inside an active read tx.

        Reads ``_companion_authority_stamp`` and ``_companion_scope_stamp`` on
        ``session`` itself so there is no micro-window between ``BEGIN`` and
        stamp capture. Replaces ``turn_ctx.source_cache_bundle`` with a fresh
        instance on mismatch instead of mutating an existing bundle in place.
        """
        if not scope or not (
            callable(getattr(session, "in_transaction", None))
            and session.in_transaction()
        ):
            return None, None
        from astrbot.core.companion.soul.service import (
            TurnSourceCacheBundle,
            get_companion_turn_context,
        )

        turn_ctx = get_companion_turn_context(event)
        if turn_ctx is None or turn_ctx.invalidated:
            return None, None
        # Only callers that explicitly pin a read-only snapshot may share rows.
        # An implicit SQLAlchemy transaction alone is not a read-only contract.
        stamps = self.source_validation_rows(session, "turn_stamps")
        if stamps is None:
            return None, None
        db_id = id(self.database)
        key = (db_id, scope)
        if key not in stamps:
            try:
                row = (
                    await session.execute(
                        text(
                            "SELECT version, COALESCE((SELECT version FROM "
                            "_companion_scope_stamp WHERE scope = :sc), 0), "
                            "(SELECT schema_version FROM pragma_schema_version) "
                            "FROM _companion_authority_stamp WHERE id = 1"
                        ),
                        {"sc": scope},
                    )
                ).one_or_none()
                if row is None or any(type(value) is not int for value in row):
                    return None, None
                if self._source_trigger_schema != row[2]:
                    present = await session.scalars(
                        text(
                            "SELECT name FROM sqlite_master "
                            "WHERE type = 'trigger' AND name LIKE 'tr_cas_%'"
                        )
                    )
                    if not _REQUIRED_SOURCE_CAS_TRIGGERS.issubset(present):
                        stamps[key] = None
                        return None, None
                    self._source_trigger_schema = row[2]
                stamps[key] = (db_id, self._write_epoch, *row, scope)
            except Exception:
                return None, None
        stamp = stamps[key]
        if stamp is None or stamp[1] != self._write_epoch:
            return None, None
        if turn_ctx.invalidated:
            return None, None
        bundle = turn_ctx.get_source_cache_bundle(key)
        if (
            bundle is None
            or bundle.db_id != db_id
            or bundle.scope != scope
            or bundle.write_epoch != self._write_epoch
            or bundle.stamp != stamp
        ):
            bundle = TurnSourceCacheBundle(
                stamp=stamp,
                write_epoch=self._write_epoch,
                db_id=db_id,
                scope=scope,
            )
            turn_ctx.set_source_cache_bundle(key, bundle)
        return turn_ctx, bundle

    async def external_revision_access_in_session(
        self, session, event, references, *, delivery_tainted_out: set | None = None
    ):
        """Check exact external history references in the caller's source snapshot."""
        scope = self._scope(event)
        persona = event.get_extra("_trace_persona_id")
        session.info.setdefault("external_source_read_snapshot", {})
        scoped = [
            ref
            for ref in references
            if ref.scope == scope and ref.persona_id == persona
        ]
        if scoped:
            await self._prefetch_external_rows(
                session,
                scope,
                persona,
                [(ref.namespace, ref.source_id, ref.revision) for ref in scoped],
                event=event,
            )
        if len(scoped) >= 2:
            by_ns: dict[str, list] = {}
            for ref in scoped:
                by_ns.setdefault(ref.namespace, []).append(ref)
            for namespace, ns_refs in by_ns.items():
                policy = self.external_source_policies.get(namespace)
                prefetch = getattr(policy, "prefetch_in_session", None)
                if callable(prefetch):
                    await prefetch(session, event, ns_refs)
        verified = {}
        with self._bind_call_memo(session, None) as (call_memo, own_memo):
            for ref in scoped:
                checks = _UniqueChecksList()
                ref_used_delivery = [False]
                result = await self._read_external_in_session(
                    session,
                    event,
                    ref.namespace,
                    ref.source_id,
                    checks=checks,
                    _call_memo=call_memo,
                    _used_delivery=ref_used_delivery,
                )
                if ref_used_delivery[0] and delivery_tainted_out is not None:
                    delivery_tainted_out.add(ref)
                if (
                    result.get("state") == "available"
                    and result["revision"] == ref.revision
                ):
                    verified[ref] = checks
            if own_memo:
                self._record_source_graph_timing(event, call_memo["stats"])
        if (
            self._scope(event) != scope
            or event.get_extra("_trace_persona_id") != persona
        ):
            return {}
        return {
            ref: self._authority_current(event, checks)
            for ref, checks in verified.items()
        }

    async def _prefetch_external_rows(
        self, session, scope, persona, references, *, event=None
    ):
        """Recursively BFS-load raw rows and decoded deps in a caller-owned read tx."""
        rows = self.source_validation_rows(session, "external")
        if rows is None or not references or not scope or not persona:
            return
        turn_ctx, turn_bundle = (
            await self._acquire_turn_source_bundle(session, event, scope)
            if event is not None
            else (None, None)
        )
        turn_ext_rows = (
            turn_bundle.external_rows if turn_bundle is not None else None
        )
        turn_ext_decoded = (
            turn_bundle.external_decoded if turn_bundle is not None else None
        )
        turn_ext_grants = (
            turn_bundle.external_grants if turn_bundle is not None else None
        )
        prefetched = self.source_validation_rows(session, "prefetched_ext_roots")
        if prefetched is not None:
            unseen = [
                ref
                for ref in references
                if (scope, persona, ref[0], ref[1], ref[2]) not in prefetched
            ]
            if not unseen:
                return
            for ref in unseen:
                prefetched[(scope, persona, ref[0], ref[1], ref[2])] = True
            references = unseen
        decoded_cache = self.source_validation_rows(session, "external_decoded")
        grant_cache = self.source_validation_rows(session, "external_grants")
        grant_firsts = self.source_validation_rows(session, "grant_prefix")
        pending_ext: dict[str, set[str]] = {}
        for namespace, source_id, _revision in references:
            key = scope, namespace, source_id
            if key not in rows and turn_ext_rows is not None and key in turn_ext_rows:
                rows[key] = turn_ext_rows[key]
            if key not in rows and callable(
                self.external_source_policies.get(namespace)
            ):
                pending_ext.setdefault(namespace, set()).add(source_id)
        if not pending_ext:
            if len(references) < 2:
                return
            if grant_cache is not None and grant_firsts is not None:
                missing_grant = any(
                    (scope, ns, sid, persona, rev) not in grant_cache
                    and (
                        turn_ext_grants is None
                        or (scope, ns, sid, persona, rev) not in turn_ext_grants
                    )
                    and (scope, ns, sid, persona, rev) not in grant_firsts
                    and rows.get((scope, ns, sid)) is not None
                    and rows[(scope, ns, sid)][0] == rev
                    for ns, sid, rev in references
                )
                if not missing_grant:
                    return
        all_ext_refs: list[tuple[str, str, str]] = list(references)
        native_ids: set[str] = set()
        seen_decoded: set[tuple[str, str, str, str]] = set()
        while pending_ext:
            wave = pending_ext
            pending_ext = {}
            fetched_identities: list[tuple[str, str]] = []
            for namespace, identities in wave.items():
                ordered = sorted(identities)
                statement = self._external_source_query(scope, namespace).add_columns(
                    ExternalSourceHead.source_id
                )
                for offset in range(0, len(ordered), 300):
                    batch = ordered[offset : offset + 300]
                    found = await session.execute(
                        statement.where(ExternalSourceHead.source_id.in_(batch))
                    )
                    for identity in batch:
                        rows[(scope, namespace, identity)] = None
                    for revision, payload, identity in found:
                        pair = (revision, payload)
                        rows[(scope, namespace, identity)] = pair
                        if (
                            turn_ext_rows is not None
                            and turn_ctx is not None
                            and turn_bundle is not None
                            and turn_ctx.is_current_source_bundle(
                                (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                            )
                            and len(turn_ext_rows) < _TURN_EXTERNAL_CACHE_MAX_ENTRIES
                        ):
                            turn_ext_rows[(scope, namespace, identity)] = pair
                        fetched_identities.append((namespace, identity))
                    if (
                        turn_ext_rows is not None
                        and turn_ctx is not None
                        and turn_bundle is not None
                        and turn_ctx.is_current_source_bundle(
                            (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                        )
                    ):
                        for identity in batch:
                            ekey = (scope, namespace, identity)
                            if (
                                rows.get(ekey) is None
                                and ekey not in turn_ext_rows
                                and len(turn_ext_rows)
                                < _TURN_EXTERNAL_CACHE_MAX_ENTRIES
                            ):
                                turn_ext_rows[ekey] = None
            for namespace, identity in fetched_identities:
                entry = rows.get((scope, namespace, identity))
                if not entry:
                    continue
                revision, encoded = entry
                if not revision or not isinstance(encoded, str):
                    continue
                dkey = (scope, namespace, identity, revision)
                if dkey in seen_decoded:
                    continue
                seen_decoded.add(dkey)
                if decoded_cache is not None and dkey in decoded_cache:
                    parsed = decoded_cache[dkey]
                elif turn_ext_decoded is not None and dkey in turn_ext_decoded:
                    parsed = turn_ext_decoded[dkey]
                    if decoded_cache is not None:
                        decoded_cache[dkey] = parsed
                else:
                    if hashlib.sha256(encoded.encode()).hexdigest() != revision:
                        parsed = None
                    else:
                        try:
                            payload = json.loads(encoded)
                            deps = (
                                payload.get("dependencies", [])
                                if isinstance(payload, dict)
                                else None
                            )
                            parsed = (
                                (payload, deps)
                                if isinstance(payload, dict) and isinstance(deps, list)
                                else None
                            )
                        except (ValueError, TypeError, AttributeError):
                            parsed = None
                    if decoded_cache is not None:
                        decoded_cache[dkey] = parsed
                    if (
                        turn_ext_decoded is not None
                        and turn_ctx is not None
                        and turn_bundle is not None
                        and turn_ctx.is_current_source_bundle(
                            (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                        )
                        and len(turn_ext_decoded) < _TURN_EXTERNAL_CACHE_MAX_ENTRIES
                    ):
                        turn_ext_decoded[dkey] = parsed
                if parsed is None:
                    continue
                all_ext_refs.append((namespace, identity, revision))
                if prefetched is not None:
                    prefetched[(scope, persona, namespace, identity, revision)] = True
                for dep in parsed[1]:
                    try:
                        dep_ns, dep_id, _dep_rev = self._dependency(dep)
                    except (ValueError, TypeError):
                        continue
                    if dep_ns == "platform":
                        native_ids.add(dep_id)
                    else:
                        d_row_key = (scope, dep_ns, dep_id)
                        if (
                            d_row_key not in rows
                            and turn_ext_rows is not None
                            and d_row_key in turn_ext_rows
                        ):
                            rows[d_row_key] = turn_ext_rows[d_row_key]
                        if d_row_key not in rows and callable(
                            self.external_source_policies.get(dep_ns)
                        ):
                            pending_ext.setdefault(dep_ns, set()).add(dep_id)
        unique_ext_refs = list(dict.fromkeys(all_ext_refs))
        # Only pay the correlated-subquery grant prefetch when actually batching
        # multiple external rows; single-leaf reads use _iter_external_grants directly.
        if len(unique_ext_refs) >= 2:
            await self._prefetch_external_grants(
                session, scope, persona, unique_ext_refs, rows
            )
        grants = self.source_validation_rows(session, "grant_prefix")
        if grants:
            native_ids.update(
                group.origin_id
                for ns, sid, rev in unique_ext_refs
                if (group := grants.get((scope, ns, sid, persona, rev)))
            )
        if native_ids:
            native_cache = self.source_validation_rows(session, "native")
            unprimed = (
                {nid for nid in native_ids if (scope, nid) not in native_cache}
                if native_cache is not None
                else native_ids
            )
            if unprimed:
                await self.prime_native_rows(session, scope, unprimed)

    async def _prefetch_external_grants(
        self, session, scope, persona, references, rows
    ):
        """Read exact grant rows for a batch without caching authorization results."""
        cache = self.source_validation_rows(session, "external_grants")
        if cache is None:
            # A lazy transaction may have begun during the preceding row read.
            # Keep the per-source grant lookup authoritative in that case.
            return
        by_namespace = {}
        for namespace, source_id, revision in references:
            identity = scope, namespace, source_id
            if (row := rows.get(identity)) is not None and row[0] == revision:
                key = (*identity, persona, revision)
                if key not in cache:
                    by_namespace.setdefault(namespace, {})[source_id] = key
        firsts = self.source_validation_rows(session, "grant_prefix")
        if firsts is None:
            return
        from sqlalchemy.orm import aliased

        grant = ExternalSourceGrant
        candidate = aliased(grant)
        # One ordered index seek per exact source. A prefix is never a complete grant set.
        for namespace, keys in by_namespace.items():
            ids = sorted(sid for sid, key in keys.items() if key not in firsts)
            if not ids:
                continue
            for start in range(0, len(ids), 128):
                batch = ids[start : start + 128]
                first = (
                    select(candidate.origin_id)
                    .where(
                        candidate.scope == ExternalSourceHead.scope,
                        candidate.namespace == ExternalSourceHead.namespace,
                        candidate.source_id == ExternalSourceHead.source_id,
                        candidate.persona_id == persona,
                        candidate.source_revision == ExternalSourceHead.revision,
                    )
                    .order_by(candidate.origin_id)
                    .limit(1)
                    .correlate(ExternalSourceHead)
                    .scalar_subquery()
                )
                if (metrics := session.info.get("rem_metrics")) is not None:
                    metrics["grant_queries"] = metrics.get("grant_queries", 0) + 1
                result = await session.execute(
                    select(
                        grant.source_id,
                        grant.origin_id,
                        grant.origin_revision,
                        grant.granted_by,
                        grant.source_revision,
                    )
                    .select_from(ExternalSourceHead)
                    .join(
                        grant,
                        (grant.scope == ExternalSourceHead.scope)
                        & (grant.namespace == ExternalSourceHead.namespace)
                        & (grant.source_id == ExternalSourceHead.source_id)
                        & (grant.persona_id == persona)
                        & (grant.origin_id == first)
                        & (grant.source_revision == ExternalSourceHead.revision),
                    )
                    .where(
                        ExternalSourceHead.scope == scope,
                        ExternalSourceHead.namespace == namespace,
                        ExternalSourceHead.allowed,
                        ExternalSourceHead.source_id.in_(batch),
                    )
                )
                for row in result:
                    key = keys[row.source_id]
                    if row.source_revision == key[-1]:
                        firsts[key] = row
                        if (metrics := session.info.get("rem_metrics")) is not None:
                            metrics["prefix"] = metrics.get("prefix", 0) + 1

    def _authority_current(self, event, checks):
        """Check all transaction-local authorities after asynchronous traversal.

        Args:
            event: The original event whose physical domain must remain current.
            checks: Policies and arguments authorized during this transaction.

        Returns:
            Whether every policy owner and its event domain remain authorized.
        """
        for namespace, policy, scope, persona, source, grant in checks:
            if (
                self.external_source_policies.get(namespace) is not policy
                or self._scope(event) != scope
                or event.get_extra("_trace_persona_id") != persona
                or not policy(event, source, grant)
            ):
                return False
        return True

    @staticmethod
    def _dependency(reference):
        """Validate one exact typed source identity, never a path or model permission.

        Args:
            reference: Program-selected namespace/source/revision citation.

        Returns:
            Immutable source identity suitable for scoped cycle checks.

        Raises:
            ValueError: The dependency is malformed.
        """
        if (
            not isinstance(reference, dict)
            or set(reference) != {"namespace", "source_id", "revision"}
            or any(
                not isinstance(value, str) or not value for value in reference.values()
            )
        ):
            raise ValueError("Dependency requires an exact typed source revision")
        return reference["namespace"], reference["source_id"], reference["revision"]

    @staticmethod
    def _new_call_memo() -> dict:
        return {
            "delivery_ok": {},
            "delivery_hits": 0,
            "ext_resolved": {},
            "verified_subgraphs": {},
            "verified_nodes": {},
            "verified_vkeys": {},
            "deps_ok": {},
            "deps_vkeys": {},
            "native_ext_deps": set(),
            "stats": {
                "nodes": set(),
                "ref_occurrences": 0,
                "raw_rows_read": 0,
                "cache_hits": 0,
                "policy_calls": 0,
            },
        }

    @staticmethod
    @contextmanager
    def _bind_call_memo(session, call_memo: dict | None):
        active = _ACTIVE_SOURCE_CALL_MEMO.get()
        if call_memo is not None:
            if (
                active is not None
                and active[0] == id(session)
                and active[1] is call_memo
            ):
                yield call_memo, False
                return
            token = _ACTIVE_SOURCE_CALL_MEMO.set((id(session), call_memo))
            try:
                yield call_memo, False
            finally:
                _ACTIVE_SOURCE_CALL_MEMO.reset(token)
            return
        if active is not None and active[0] == id(session):
            yield active[1], False
            return
        memo = SourceManager._new_call_memo()
        token = _ACTIVE_SOURCE_CALL_MEMO.set((id(session), memo))
        try:
            yield memo, True
        finally:
            _ACTIVE_SOURCE_CALL_MEMO.reset(token)

    @staticmethod
    def _extract_visiting_keys(checks) -> frozenset:
        if not checks:
            return frozenset()
        keys = set()
        for c in checks:
            keys.add((c[0], c[4].get("source_id"), c[4].get("revision")))
            keys.add(("platform", c[5].get("origin_id"), c[5].get("origin_revision")))
        return frozenset(keys)

    @staticmethod
    def _append_unique_checks(checks, items):
        """Append unseen policy checks while preserving caller check order."""
        if checks is None or not items:
            return
        if isinstance(checks, _UniqueChecksList):
            for item in items:
                checks.append(item)
            return
        existing_keys = {_check_key(c) for c in checks}
        for item in items:
            item_key = _check_key(item)
            if item_key not in existing_keys:
                existing_keys.add(item_key)
                checks.append(item)

    @staticmethod
    def _record_source_graph_timing(event, stats):
        """Record bounded per-call source-graph counters if turn timing is active."""
        try:
            from astrbot.core.utils.turn_timing import get_turn_timing

            timing = get_turn_timing(event)
            if timing is not None and timing.enabled:
                timing.record_source_graph_reads(
                    transactions=1,
                    nodes=len(stats["nodes"]),
                    ref_occurrences=stats["ref_occurrences"],
                    raw_rows_read=stats["raw_rows_read"],
                    cache_hits=stats["cache_hits"],
                    policy_calls=stats["policy_calls"],
                )
        except Exception:
            return

    async def _dependencies_available(
        self,
        session,
        event,
        references,
        *,
        visiting=frozenset(),
        checks=None,
        _cycle_flag=None,
        _call_memo=None,
        _used_delivery=None,
        _used_ext_dep=None,
    ):
        """Batch native inputs while checking each external policy in one snapshot.

        Args:
            session: Current authoritative source transaction, never a shared cache.
            event: Actual selected account/window/persona.
            references: Exact typed dependency revisions supplied by a Core producer.
            visiting: Current ancestry for bounded native/external cycle rejection.

        Returns:
            True only when every exact dependency is currently available. Equal
            native inputs share the existing batched query; no permission survives
            this transaction or bypasses a later source withdrawal.
        """
        if not isinstance(references, list):
            return False
        try:
            references = tuple(
                dict.fromkeys(self._dependency(ref) for ref in references)
            )
        except (ValueError, TypeError):
            return False
        native = [
            (identity, revision)
            for family, identity, revision in references
            if family == "platform"
        ]
        if native:
            actual = await self.read_many_in_session(
                session,
                event,
                native,
                _visiting=visiting,
                _checks=checks,
                _cycle_flag=_cycle_flag,
                _call_memo=_call_memo,
                _used_delivery=_used_delivery,
                _used_ext_dep=_used_ext_dep,
            )
            if any(
                actual[ref].get("state") != "available"
                or actual[ref]["revision"] != ref[1]
                for ref in native
            ):
                return False
        ext_deps = [row for row in references if row[0] != "platform"]
        if ext_deps and _used_ext_dep is not None:
            _used_ext_dep[0] = True
        if len(ext_deps) > 1:
            await self._prefetch_external_rows(
                session,
                self._scope(event),
                event.get_extra("_trace_persona_id"),
                ext_deps,
                event=event,
            )
        for family, identity, expected in ext_deps:
            parent = await self._read_external_in_session(
                session,
                event,
                family,
                identity,
                visiting=visiting,
                checks=checks,
                _cycle_flag=_cycle_flag,
                _call_memo=_call_memo,
                _used_delivery=_used_delivery,
            )
            if parent.get("state") != "available" or parent["revision"] != expected:
                return False
        return True

    @staticmethod
    def _external_source_query(scope, namespace):
        return (
            select(ExternalSourceRevision.revision, ExternalSourceRevision.payload)
            .select_from(ExternalSourceHead)
            .join(
                ExternalSourceRevision,
                (ExternalSourceRevision.scope == ExternalSourceHead.scope)
                & (ExternalSourceRevision.namespace == ExternalSourceHead.namespace)
                & (ExternalSourceRevision.source_id == ExternalSourceHead.source_id)
                & (ExternalSourceRevision.revision == ExternalSourceHead.revision),
            )
            .where(
                ExternalSourceHead.scope == scope,
                ExternalSourceHead.namespace == namespace,
                ExternalSourceHead.allowed,
            )
        )

    async def _read_external_in_session(
        self,
        session,
        event,
        namespace,
        source_id,
        *,
        visiting=frozenset(),
        checks=None,
        _cycle_flag=None,
        _call_memo=None,
        _used_delivery=None,
    ):
        """Resolve grants and transitive dependencies in the same read snapshot.

        Memoizes resolved nodes strictly within the active read transaction
        (keyed by replay mode, scope, persona, namespace, source_id, revision,
        and live policy identity) so shared DAGs run in O(V+E) instead of O(2^d).
        Cycle-tainted results are never memoized, and every memoized node
        replays its collected policy checks into the caller's ``checks`` list.

        Args:
            session: Original consumer transaction, never a second writable store.
            event: Actual account/window and selected persona.
            namespace: Registered external or generated source family.
            source_id: Exact source identity in that family.
            visiting: Transaction-local ancestors; cyclic grants cannot authorize themselves.

        Returns:
            Authorized external source or content-free unavailability.
        """
        scope = self._scope(event)
        policy = self.external_source_policies.get(namespace)
        persona = event.get_extra("_trace_persona_id")
        if _call_memo is None:
            active_memo = _ACTIVE_SOURCE_CALL_MEMO.get()
            if active_memo is not None and active_memo[0] == id(session):
                _call_memo = active_memo[1]
        if (
            scope is None
            or not callable(policy)
            or not isinstance(persona, str)
            or not persona
        ):
            return {"state": "unavailable"}
        rows = self.source_validation_rows(session, "external")
        turn_ctx, turn_bundle = (
            await self._acquire_turn_source_bundle(session, event, scope)
            if rows is not None
            else (None, None)
        )
        turn_ext_rows = (
            turn_bundle.external_rows if turn_bundle is not None else None
        )
        turn_ext_decoded = (
            turn_bundle.external_decoded if turn_bundle is not None else None
        )
        identity = scope, namespace, source_id
        if rows is not None and identity in rows:
            current = rows[identity]
            if _call_memo is not None:
                _call_memo["stats"]["cache_hits"] += 1
        elif turn_ext_rows is not None and identity in turn_ext_rows:
            current = turn_ext_rows[identity]
            if rows is not None:
                rows[identity] = current
            if _call_memo is not None:
                _call_memo["stats"]["cache_hits"] += 1
        else:
            current = (
                await session.execute(
                    self._external_source_query(scope, namespace).where(
                        ExternalSourceHead.source_id == source_id
                    )
                )
            ).one_or_none()
            if _call_memo is not None and current is not None:
                _call_memo["stats"]["raw_rows_read"] += 1
            if rows is not None:
                rows[identity] = current
            if (
                turn_ext_rows is not None
                and turn_ctx is not None
                and turn_bundle is not None
                and turn_ctx.is_current_source_bundle(
                    (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                )
                and len(turn_ext_rows) < _TURN_EXTERNAL_CACHE_MAX_ENTRIES
            ):
                turn_ext_rows[identity] = current
        if current is None:
            return {"state": "unavailable"}
        revision, encoded = current
        key = namespace, source_id, revision
        if not revision:
            return {"state": "unavailable"}
        if key in visiting:
            if _cycle_flag is not None:
                _cycle_flag[0] = True
            return {"state": "unavailable"}

        dag_stats = session.info.get("_ext_dag_stats")
        if dag_stats is None:
            dag_stats = {"visits": 0, "memo_hits": 0}
            session.info["_ext_dag_stats"] = dag_stats
        resolved_cache = (
            self.source_validation_rows(session, "external_resolved")
            if rows is not None
            else None
        )
        local_ext_cache = _call_memo["ext_resolved"] if _call_memo is not None else None
        # Track delivery-visibility dependency precisely along the actual ancestor
        # chain instead of tainting unrelated siblings via a session-global counter.
        local_used_delivery = [False]

        def delivery_tainted():
            return local_used_delivery[0]

        def local_reusable():
            return (
                local_ext_cache is not None
                and memo_key is not None
                and not child_cycle[0]
            )

        def reusable():
            return (
                resolved_cache is not None
                and memo_key is not None
                and not child_cycle[0]
                and not delivery_tainted()
            )

        memo_key = None
        if resolved_cache is not None or local_ext_cache is not None:
            memo_key = (
                bool(event.get_extra("_companion_history_replay")),
                bool(event.get_extra("_companion_group_replay")),
                scope,
                persona,
                namespace,
                source_id,
                revision,
                id(policy),
            )
            memo_entry = (
                resolved_cache.get(memo_key) if resolved_cache is not None else None
            )
            used_delivery = False
            if memo_entry is None and local_ext_cache is not None:
                local_entry = local_ext_cache.get(memo_key)
                if local_entry is not None:
                    cached_result, cached_checks, used_delivery = local_entry
                    memo_entry = (cached_result, cached_checks)
            if memo_entry is not None and not (
                visiting
                and any(
                    (c[0], c[4].get("source_id"), c[4].get("revision")) in visiting
                    or ("platform", c[5].get("origin_id"), c[5].get("origin_revision"))
                    in visiting
                    for c in memo_entry[1]
                )
            ):
                dag_stats["memo_hits"] += 1
                if _call_memo is not None:
                    _call_memo["stats"]["cache_hits"] += 1
                    if used_delivery:
                        _call_memo["delivery_hits"] += 1
                if used_delivery and _used_delivery is not None:
                    _used_delivery[0] = True
                cached_result, cached_checks = memo_entry
                if (
                    self.external_source_policies.get(namespace) is not policy
                    or self._scope(event) != scope
                    or event.get_extra("_trace_persona_id") != persona
                ):
                    return {"state": "unavailable"}
                self._append_unique_checks(checks, cached_checks)
                return cached_result

        dag_stats["visits"] += 1
        visiting = visiting | {key}
        decoded_cache = (
            self.source_validation_rows(session, "external_decoded")
            if rows is not None
            else None
        )
        dkey = (scope, namespace, source_id, revision)
        if decoded_cache is not None and dkey in decoded_cache:
            parsed = decoded_cache[dkey]
            if _call_memo is not None:
                _call_memo["stats"]["cache_hits"] += 1
        elif turn_ext_decoded is not None and dkey in turn_ext_decoded:
            parsed = turn_ext_decoded[dkey]
            if decoded_cache is not None:
                decoded_cache[dkey] = parsed
            if _call_memo is not None:
                _call_memo["stats"]["cache_hits"] += 1
        else:
            if hashlib.sha256(encoded.encode()).hexdigest() != revision:
                parsed = None
            else:
                try:
                    payload = json.loads(encoded)
                    dependencies = (
                        payload.get("dependencies", [])
                        if isinstance(payload, dict)
                        else None
                    )
                    parsed = (
                        (payload, dependencies)
                        if isinstance(payload, dict) and isinstance(dependencies, list)
                        else None
                    )
                except (ValueError, TypeError, AttributeError):
                    parsed = None
            if decoded_cache is not None:
                decoded_cache[dkey] = parsed
            if (
                turn_ext_decoded is not None
                and turn_ctx is not None
                and turn_bundle is not None
                and turn_ctx.is_current_source_bundle(
                    (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                )
                and len(turn_ext_decoded) < _TURN_EXTERNAL_CACHE_MAX_ENTRIES
            ):
                turn_ext_decoded[dkey] = parsed
        if parsed is None:
            return {"state": "unavailable"}
        payload, dependencies = parsed
        local_checks = _UniqueChecksList()
        child_cycle = [False]
        try:
            if not await self._dependencies_available(
                session,
                event,
                dependencies,
                visiting=visiting,
                checks=local_checks,
                _cycle_flag=child_cycle,
                _call_memo=_call_memo,
                _used_delivery=local_used_delivery,
            ):
                if local_used_delivery[0] and _used_delivery is not None:
                    _used_delivery[0] = True
                if child_cycle[0] and _cycle_flag is not None:
                    _cycle_flag[0] = True
                unavailable = {"state": "unavailable"}
                if local_reusable():
                    local_ext_cache[memo_key] = (unavailable, (), delivery_tainted())
                if reusable():
                    resolved_cache[memo_key] = (unavailable, ())
                return unavailable
        except (ValueError, TypeError, AttributeError):
            if local_used_delivery[0] and _used_delivery is not None:
                _used_delivery[0] = True
            return {"state": "unavailable"}
        result = {
            "state": "available",
            "namespace": namespace,
            "source_id": source_id,
            "revision": revision,
            "payload": payload,
        }
        denied = False
        async with aclosing(
            self._iter_external_grants(
                session, event, scope, namespace, source_id, persona, revision
            )
        ) as grants:
            async for grant in grants:
                pair = (grant.origin_id, grant.origin_revision)
                source = None
                if (
                    _call_memo is not None
                    and pair[1] is not None
                    and not any(v[0] == "platform" for v in visiting)
                ):
                    native_cache = self.source_validation_rows(session, "native")
                    cached_row = (
                        native_cache.get((scope, pair[0]))
                        if native_cache is not None
                        else None
                    )
                    if cached_row is not None:
                        head_obj, orig_obj = cached_row
                        if (
                            head_obj.allowed
                            and not head_obj.conflicted
                            and orig_obj is not None
                            and head_obj.revision == pair[1]
                        ):
                            history_replay = bool(
                                event.get_extra("_companion_history_replay")
                            )
                            group_replay = bool(
                                event.get_extra("_companion_group_replay")
                            )
                            vkey = (
                                scope,
                                persona,
                                history_replay,
                                group_replay,
                                pair[0],
                                head_obj.revision,
                            )
                            verified_nodes = _call_memo.get("verified_nodes")
                            entry = (
                                verified_nodes.get(vkey)
                                if verified_nodes is not None
                                else None
                            )
                            if entry is not None:
                                if len(entry) == 3:
                                    sub_ok, sub_checks, sub_deliv = entry
                                    sub_ext = False
                                else:
                                    sub_ok, sub_checks, sub_deliv, sub_ext = entry
                                conflict = False
                                if visiting and sub_checks:
                                    verified_vkeys = _call_memo.setdefault(
                                        "verified_vkeys", {}
                                    )
                                    vkeys = verified_vkeys.get(vkey)
                                    if vkeys is None:
                                        vkeys = self._extract_visiting_keys(sub_checks)
                                        verified_vkeys[vkey] = vkeys
                                    conflict = not vkeys.isdisjoint(visiting)
                                if not conflict:
                                    _call_memo["stats"]["cache_hits"] += 1
                                    if sub_deliv:
                                        _call_memo["delivery_hits"] += 1
                                        local_used_delivery[0] = True
                                    if sub_ext:
                                        _call_memo.setdefault(
                                            "native_ext_deps", set()
                                        ).add((pair[0], head_obj.revision))
                                    if sub_ok:
                                        self._append_unique_checks(
                                            local_checks, sub_checks
                                        )
                                        source = {"state": "available"}
                                    else:
                                        source = {"state": "unavailable"}
                if source is None:
                    source = (
                        await self.read_many_in_session(
                            session,
                            event,
                            [pair],
                            _visiting=visiting,
                            _checks=local_checks,
                            _cycle_flag=child_cycle,
                            _call_memo=_call_memo,
                            states_only=True,
                            _used_delivery=local_used_delivery,
                        )
                    )[pair]
                if source.get("state") != "available":
                    continue
                grant_view = {
                    "persona_id": persona,
                    "origin_id": grant.origin_id,
                    "origin_revision": grant.origin_revision,
                    "granted_by": grant.granted_by,
                    "source_revision": grant.source_revision,
                }
                transactional = getattr(policy, "in_session", None)
                if _call_memo is not None:
                    _call_memo["stats"]["policy_calls"] += 1
                allowed = (
                    await transactional(session, event, result, grant_view)
                    if callable(transactional)
                    else policy(event, result, grant_view)
                )
                if (
                    self.external_source_policies.get(namespace) is not policy
                    or self._scope(event) != scope
                    or event.get_extra("_trace_persona_id") != persona
                ):
                    if local_used_delivery[0] and _used_delivery is not None:
                        _used_delivery[0] = True
                    return {"state": "unavailable"}
                if allowed:
                    if local_used_delivery[0] and _used_delivery is not None:
                        _used_delivery[0] = True
                    local_checks.append(
                        (namespace, policy, scope, persona, result, grant_view)
                    )
                    checks_tuple = tuple(local_checks)
                    if local_reusable():
                        local_ext_cache[memo_key] = (
                            result,
                            checks_tuple,
                            delivery_tainted(),
                        )
                    if reusable():
                        resolved_cache[memo_key] = (result, checks_tuple)
                    self._append_unique_checks(checks, local_checks)
                    return result
                denied = True
                if getattr(policy, "grant_independent", False) is True:
                    break
        if local_used_delivery[0] and _used_delivery is not None:
            _used_delivery[0] = True
        if child_cycle[0] and _cycle_flag is not None:
            _cycle_flag[0] = True
        final = {"state": "permission_denied" if denied else "unavailable"}
        if local_reusable():
            local_ext_cache[memo_key] = (final, (), delivery_tainted())
        if reusable():
            resolved_cache[memo_key] = (final, ())
        return final

    async def _iter_external_grants(
        self, session, event, scope, namespace, source_id, persona, revision
    ):
        cache = self.source_validation_rows(session, "external_grants")
        turn_ctx, turn_bundle = (
            await self._acquire_turn_source_bundle(session, event, scope)
            if cache is not None
            else (None, None)
        )
        turn_grants = (
            turn_bundle.external_grants if turn_bundle is not None else None
        )
        key = scope, namespace, source_id, persona, revision
        if cache is not None and key in cache:
            for grant in cache[key]:
                yield grant
            return
        if turn_grants is not None and key in turn_grants:
            cached_batch = turn_grants[key]
            if cache is not None:
                cache[key] = cached_batch
            for grant in cached_batch:
                yield grant
            return
        prefixes = self.source_validation_rows(session, "grant_prefix")
        first_row = prefixes.get(key) if prefixes is not None else None
        if first_row is not None:
            yield first_row
            if (metrics := session.info.get("rem_metrics")) is not None:
                metrics["tail"] = metrics.get("tail", 0) + 1
        cursor_origin_id = first_row.origin_id if first_row is not None else None
        is_first_batch = True
        while True:
            if (metrics := session.info.get("rem_metrics")) is not None:
                metrics["grant_queries"] = metrics.get("grant_queries", 0) + 1
            stmt = (
                select(ExternalSourceGrant)
                .where(
                    ExternalSourceGrant.scope == scope,
                    ExternalSourceGrant.namespace == namespace,
                    ExternalSourceGrant.source_id == source_id,
                    ExternalSourceGrant.persona_id == persona,
                    ExternalSourceGrant.source_revision == revision,
                )
                .order_by(ExternalSourceGrant.origin_id)
                .limit(33)
            )
            if cursor_origin_id is not None:
                stmt = stmt.where(ExternalSourceGrant.origin_id > cursor_origin_id)
            rows = (await session.scalars(stmt)).all()
            has_more = len(rows) > 32
            batch = rows[:32]
            if is_first_batch and cache is not None and not has_more:
                # Nested dependencies can visit the same grant set repeatedly.
                # Only cache a complete small batch, keeping large sets paged.
                detached = tuple(
                    _GrantRow(
                        scope=scope,
                        namespace=namespace,
                        source_id=g.source_id,
                        persona_id=persona,
                        origin_id=g.origin_id,
                        origin_revision=g.origin_revision,
                        granted_by=g.granted_by,
                        source_revision=g.source_revision,
                    )
                    for g in (([first_row] if first_row is not None else []) + list(batch))
                )
                cache[key] = detached
                if (
                    turn_grants is not None
                    and turn_ctx is not None
                    and turn_bundle is not None
                    and turn_ctx.is_current_source_bundle(
                        (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                    )
                    and len(turn_grants) < _TURN_EXTERNAL_CACHE_MAX_ENTRIES
                ):
                    turn_grants[key] = detached
            is_first_batch = False
            if not batch:
                return
            cursor_origin_id = batch[-1].origin_id
            for grant in batch:
                yield grant
            if not has_more:
                return

    @asynccontextmanager
    async def delivery_dependencies(self, event, references):
        """Bind authorized derivation inputs to only this task's actual outgoing ACK.

        Args:
            event: Actual original account/window event used by the native sender.
            references: Exact typed source revisions used by trusted Core business code.

        Yields:
            Control without another model request or a parallel delivery owner.

        Raises:
            ValueError: An exact dependency is unavailable or malformed before send.
        """
        scope = self._scope(event)
        frozen = tuple(dict.fromkeys(self._dependency(ref) for ref in references))
        previous = _delivery_dependencies.get()
        if previous is not None and previous[:3] == (self, event, scope):
            frozen = tuple(dict.fromkeys((*previous[3], *frozen)))
        for family, identity, revision in frozen:
            source = (
                await self.read(event, identity, revision=revision)
                if family == "platform"
                else await self.read_external_source(event, family, identity)
            )
            if source.get("state") != "available" or source["revision"] != revision:
                raise ValueError("Dependency is no longer available for delivery")
        token = _delivery_dependencies.set((self, event, scope, frozen))
        try:
            yield
        finally:
            _delivery_dependencies.reset(token)

    @asynccontextmanager
    async def bind(self, event, *, origin_refs=()):
        """Own one frozen source write across the original event lifecycle.

        Args:
            event: Current host event, shared with source readers through its extras.
            origin_refs: Exact same-window source revisions for a trusted technical trigger.

        Yields:
            Control without waiting for disk before ordinary response generation.
        """
        if (
            event.get_extra("_source_context_active")
            or event.get_extra("_source_record_task") is not None
        ):
            if origin_refs:
                raise ValueError(
                    "Technical source lineage requires the outer event owner"
                )
            yield
            return
        recovered = event.get_extra("_host_input_recovery")
        if recovered is not None:
            from astrbot.core.companion.input_journal import NativeInputRecovery

            if not isinstance(recovered, NativeInputRecovery) or not recovered.current(
                event, self
            ):
                raise ValueError("Recovered input binding is no longer current")
            original = await self.read(
                event,
                recovered.observation.source_id,
                revision=recovered.observation.revision,
            )
            if original.get("state") != "available" or not recovered.current(
                event, self
            ):
                raise ValueError("Recovered original source is unavailable")
        event.set_extra("_source_context_active", True)
        task = None
        observation = None
        delivery_tasks = []
        previous_callback = event.get_extra("_source_delivery_callback")
        previous_guard = event.get_extra("_platform_send_guard")
        previous_error_claim = event.get_extra("_source_generation_error_claim")
        active = True
        scope = None
        event.set_extra("_source_delivery_tasks", [])
        write_tasks = {}
        event.set_extra("_source_write_tasks", write_tasks)

        def delivered(
            receipt,
            messages,
            *,
            delivery_kind=None,
            reply_inputs=(),
            target_window=None,
        ):
            if not active:
                return
            # A proactive send belongs to its actual destination. Never attach
            # the requesting window's private inputs, assets or receipt counts.
            destination = scope
            prepared = event.get_extra("_companion_prepared")
            persona = None
            if scope and getattr(prepared, "domain", None):
                parts = _parse_scope_or_domain_tuple(prepared.domain)
                if len(parts) == 6 and parts[:3] + parts[4:] == _parse_scope_or_domain_tuple(
                    scope
                ):
                    persona = parts[3]
            if not persona:
                trace_persona = event.get_extra("_trace_persona_id")
                if isinstance(trace_persona, str) and trace_persona.strip():
                    persona = trace_persona.strip()
            if target_window is not None:
                if not persona:
                    return
                kind, peer = target_window
                if (
                    kind not in ("FriendMessage", "GroupMessage")
                    or not peer.isascii()
                    or not peer.isdecimal()
                    or int(peer) <= 0
                ):
                    return
                destination = json.dumps(
                    [*parts[:3], kind, peer], ensure_ascii=False, separators=(",", ":")
                )
                if destination == scope:
                    return
                delivery_kind = "cross_session"
            raw_id = receipt.get("message_id") if isinstance(receipt, dict) else None
            identity = (
                str(raw_id)
                if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
                else None
            )
            if identity in {"", "0"}:
                identity = None
            descriptor = {
                "message_id": identity,
                "state": "protocol_accepted",
                "recipient_delivery_confirmed": False,
                "source_state": "pending",
                "delivery_kind": delivery_kind,
            }
            if target_window is None:
                receipts = event.get_extra("source_deliveries")
                if receipts is None:
                    receipts = []
                    event.set_extra("source_deliveries", receipts)
                receipts.append(descriptor)
            if identity is not None and scope is not None:
                try:
                    dependencies = _delivery_dependencies.get()
                    native_refs = list(origin_refs)
                    for input_scope, source_id, revision in reply_inputs:
                        reference = {"message_id": source_id, "revision": revision}
                        if input_scope == scope and reference not in native_refs:
                            native_refs.append(reference)
                    external_refs = [
                        dict(ref)
                        for ref in (
                            event.get_extra("_source_origin_external_refs") or ()
                        )
                    ]
                    # Keep native delivery evidence consistent with the last
                    # authorized provider projection, never with a different DM.
                    binding = event.get_extra("_companion_history_binding")
                    if (
                        target_window is None and persona
                        and getattr(binding, "scope", None) == scope
                        and binding.persona_id == persona
                    ):
                        marker = event.get_extra("_companion_adjacent_sources")
                        if marker and marker[0] is event.get_extra("_companion_hook_owner"):
                            for mid, revision in marker[2]:
                                entry = {"message_id": mid, "revision": revision}
                                if (mid, revision) in binding.source_refs and entry not in native_refs:
                                    native_refs.append(entry)
                        for ref in binding.external_refs:
                            if ref.namespace == "companion_desk_note" and ref.scope == scope:
                                entry = {
                                    "namespace": ref.namespace, "source_id": ref.source_id,
                                    "revision": ref.revision,
                                }
                                if entry not in external_refs:
                                    external_refs.append(entry)
                    if dependencies is not None and dependencies[:3] == (
                        self,
                        event,
                        scope,
                    ):
                        for family, source_id, revision in dependencies[3]:
                            if family == "platform":
                                reference = {
                                    "message_id": source_id,
                                    "revision": revision,
                                }
                                if reference not in native_refs:
                                    native_refs.append(reference)
                            else:
                                entry = {
                                    "namespace": family,
                                    "source_id": source_id,
                                    "revision": revision,
                                }
                                if entry not in external_refs:
                                    external_refs.append(entry)
                    snapshot = self.freeze_delivery(
                        destination,
                        identity,
                        messages,
                        origin=observation if target_window is None else None,
                        delivery_kind=delivery_kind,
                        origin_refs=native_refs if target_window is None else (),
                        external_refs=external_refs if target_window is None else (),
                        persona_id=persona,
                    )
                    predecessors = [delivery_tasks[-1][0]] if delivery_tasks else []
                    if delivery_kind == "image" and task is not None:
                        predecessors.append(task)

                    async def record_delivery():
                        # Quoted reply lookup follows the source ledger's row order.
                        if predecessors:
                            await asyncio.shield(
                                asyncio.gather(*predecessors, return_exceptions=True)
                            )
                        return await self.record(snapshot)

                    pending = asyncio.create_task(record_delivery())
                except Exception:
                    descriptor["source_state"] = "unavailable"
                    raise
                delivery_tasks.append((pending, descriptor))
                if (
                    target_window is None
                    and task is not None
                    and observation.operation == "record"
                ):
                    write_tasks.setdefault((scope, identity), []).append(task)
                write_tasks.setdefault((destination, identity), []).append(pending)
                event.get_extra("_source_delivery_tasks").append(pending)
            else:
                descriptor["source_state"] = "unidentified"

        event.set_extra("_source_delivery_callback", delivered)
        try:
            frozen_refs = []
            for ref in origin_refs:
                if not isinstance(ref, dict) or set(ref) != {"message_id", "revision"}:
                    raise ValueError("Technical output requires exact source citations")
                original = await self.read(
                    event, ref["message_id"], revision=ref["revision"]
                )
                if original.get("state") != "available":
                    raise ValueError(
                        "Technical output source is not available in target window"
                    )
                frozen_refs.append(
                    {
                        "message_id": str(ref["message_id"]),
                        "revision": original["revision"],
                    }
                )
            origin_refs = tuple(frozen_refs)
            if origin_refs or self.platform_state is not None:

                async def before_send():
                    if callable(previous_guard):
                        await previous_guard()
                    for ref in origin_refs:
                        original = await self.read(
                            event, ref["message_id"], revision=ref["revision"]
                        )
                        if original.get("state") != "available":
                            raise ValueError(
                                "Technical output source was withdrawn before send"
                            )
                    if self.platform_state is not None:
                        await self.platform_state.before_send(event)

                event.set_extra("_platform_send_guard", before_send)
            if self.platform_state is not None and recovered is None:
                try:
                    receipt = await self.platform_state.observe(event)
                    if receipt is not None:
                        event.set_extra("platform_notice_receipt", receipt)
                except Exception as exc:
                    event.set_extra("platform_notice_receipt", {"state": "unavailable"})
                    logger.warning(
                        "Platform notice unavailable (%s)", type(exc).__name__
                    )
            try:
                observation = (
                    recovered.observation
                    if recovered is not None
                    else self.freeze(event)
                )
                scope = (
                    observation.scope if observation is not None else self._scope(event)
                )
                if observation is not None and observation.operation == "record":
                    error_key = observation.scope, observation.source_id

                    def claim_error_notice():
                        claims = self._error_notice_claims
                        if error_key in claims:
                            return False
                        claims[error_key] = None
                        if len(claims) > 1024:
                            claims.popitem(last=False)
                        return True

                    event.set_extra(
                        "_source_generation_error_claim", claim_error_notice
                    )
                if observation is not None and recovered is None:
                    quotes = tuple(
                        quote
                        for quote in getattr(event.message_obj, "_source_quotes", ())
                        if isinstance(quote, SourceObservation)
                        and quote.operation == "record"
                        and quote.scope == observation.scope
                        and quote.source_id
                        in {
                            str(component.id)
                            for component in event.get_messages()
                            if isinstance(component, Reply)
                        }
                    )

                    async def record_input():
                        result = await self.record(observation)
                        for quote in quotes:
                            await self.record(quote, only_if_missing=True)
                        return result

                    task = asyncio.create_task(record_input())
                    write_tasks.setdefault((scope, observation.source_id), []).append(
                        task
                    )
                    event.set_extra("_source_record_task", task)
            except Exception as exc:
                event.set_extra("source_receipt", {"state": "unavailable"})
                logger.warning("Source snapshot unavailable (%s)", type(exc).__name__)
            yield
        finally:
            active = False
            event.set_extra("_source_delivery_callback", previous_callback)
            event.set_extra("_platform_send_guard", previous_guard)
            event.set_extra("_source_generation_error_claim", previous_error_claim)
            event.set_extra("_source_group_reply_inputs", None)
            pending = ([task] if task is not None else []) + [
                item[0] for item in delivery_tasks
            ]
            if pending:
                try:
                    # Receiving a real message and generating a reply are distinct
                    # actions. Finish this short owned write even if generation stops.
                    settled = asyncio.gather(*pending, return_exceptions=True)
                    cancellation = None
                    while not settled.done():
                        try:
                            await asyncio.shield(settled)
                        except asyncio.CancelledError as exc:
                            cancellation = exc
                    results = settled.result()
                    if task is not None:
                        result = results[0]
                        event.set_extra(
                            "source_receipt",
                            {"state": "unavailable"}
                            if isinstance(result, BaseException)
                            else result,
                        )
                    for (_pending, descriptor), result in zip(
                        delivery_tasks, results[1:] if task is not None else results
                    ):
                        descriptor["source_state"] = (
                            "unavailable"
                            if isinstance(result, BaseException)
                            else result.get("state", "unavailable")
                        )
                    for result in results:
                        if isinstance(result, BaseException) and not isinstance(
                            result, asyncio.CancelledError
                        ):
                            logger.warning(
                                "Source record unavailable (%s)", type(result).__name__
                            )
                    if cancellation is not None:
                        raise cancellation
                finally:
                    event.set_extra("_source_record_task", None)
                    event.set_extra("_source_delivery_tasks", None)
                    event.set_extra("_source_write_tasks", None)
                    event.set_extra("_source_context_active", False)
            else:
                event.set_extra("_source_delivery_tasks", None)
                event.set_extra("_source_write_tasks", None)
                event.set_extra("_source_context_active", False)

    @staticmethod
    def freeze_delivery(
        scope,
        identity,
        messages,
        *,
        origin=None,
        delivery_kind=None,
        origin_refs=(),
        external_refs=(),
        withdrawal_refs=(),
        persona_id=None,
        receipted_image_sha256=None,
    ) -> SourceObservation:
        """Freeze exact submitted wire components after an actual protocol acknowledgement.

        Args:
            scope: Native account/window frozen by the host event.
            identity: Actual nonzero protocol message ID; never a generated substitute.
            messages: Actual serialized protocol batch, without routing credentials.
            origin: Optional received source that caused this reply.
            delivery_kind: Actual host message purpose, including technical notices.
            origin_refs: Actual same-window original sources of a technical trigger.
            external_refs: Actual same-domain authorized external/generated dependencies.
            withdrawal_refs: Additional revocation checks that cannot grant access.
            persona_id: Current companion persona bound to the native account.
            receipted_image_sha256: Host-only digest from the accepted original-image receipt.

        Returns:
            A bot-authored immutable source distinct from recipient visibility or truth.
        """
        actor = _parse_scope_or_domain_tuple(scope)[2]
        words, mentions, reply_to, assets = [], [], [], []
        media_kinds = {
            "image": "Image",
            "record": "Record",
            "video": "Video",
            "file": "File",
            "forward": "Forward",
        }
        for position, item in enumerate(messages):
            kind, data = item.get("type"), item.get("data") or {}
            if kind == "text":
                words.append(str(data.get("text", "")))
            elif kind == "at":
                target = str(data.get("qq", ""))
                if target and target != "all" and target not in mentions:
                    mentions.append(target)
            elif kind == "reply":
                reply_to.append(str(data.get("id", "")))
            elif kind in media_kinds:
                asset = {
                    "kind": media_kinds[kind],
                    "position": position,
                    "reference": str(
                        data.get("file") or data.get("url") or data.get("id") or ""
                    ),
                }
                if kind == "file" and isinstance(data.get("name"), str):
                    asset["name"] = data["name"]
                assets.append(asset)
        if receipted_image_sha256 is not None:
            if (
                delivery_kind != "image"
                or len(assets) != 1
                or assets[0]["kind"] != "Image"
                or assets[0]["reference"]
                or not re.fullmatch("[0-9a-f]{64}", receipted_image_sha256)
            ):
                raise ValueError("Invalid original artwork receipt")
            assets[0].pop("reference")
            assets[0]["owned_sha256"] = receipted_image_sha256
        payload = {
            "message_id": identity,
            "sender_id": actor,
            "sender_name": "",
            "text": "".join(words),
            # Local protocol acknowledgement, at the same resolution as OneBot
            # inbound timestamps. This does not confirm recipient delivery.
            "occurred_at": int(time.time()),
            "mentions": mentions,
            "reply_to": reply_to,
            "assets": assets,
            "source_kind": "protocol_accepted",
            "recipient_delivery_confirmed": False,
            "delivery_kind": delivery_kind,
        }
        if persona_id:
            payload["persona_id"] = persona_id
        if origin is not None and origin.operation == "record":
            payload["origin_source"] = {
                "message_id": origin.source_id,
                "revision": origin.revision,
            }
        if origin_refs:
            payload["origin_sources"] = list(origin_refs)
        if external_refs:
            payload["external_dependencies"] = list(external_refs)
        if withdrawal_refs:
            payload["withdrawal_refs"] = list(withdrawal_refs)
        content = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return SourceObservation(
            scope,
            identity,
            "record",
            hashlib.sha256(content.encode()).hexdigest(),
            content,
            compact_delivery=any(
                asset.get("reference","").startswith(("base64://", "data:"))
                for asset in assets
            ),
        )

    @staticmethod
    def _scope(event):
        """Bind actual transport account and native window, never display names."""
        configured = event.get_extra("_companion_configured_action")
        if configured is not None:
            from astrbot.core.companion.configured_actions import (
                ConfiguredActionInput,
                ConfiguredActions,
            )

            if (
                isinstance(configured, ConfiguredActionInput)
                and isinstance(configured.owner, ConfiguredActions)
                and configured.owner.is_current(event, configured)
            ):
                return configured.scope
            return None
        kind = event.get_message_type()
        if kind not in {MessageType.GROUP_MESSAGE, MessageType.FRIEND_MESSAGE}:
            return None
        target = (
            event.get_group_id()
            if kind == MessageType.GROUP_MESSAGE
            else event.get_sender_id()
        )
        raw = getattr(event.message_obj, "raw_message", None)
        if (
            kind == MessageType.FRIEND_MESSAGE
            and isinstance(raw, dict)
            and raw.get("post_type") == "notice"
            and raw.get("notice_type") == "notify"
            and raw.get("sub_type") == "poke"
            and event.get_sender_id() == event.get_self_id()
        ):
            target = str(raw.get("target_id", ""))
            if (
                str(raw.get("self_id")) != event.get_self_id()
                or str(raw.get("user_id")) != event.get_self_id()
                or not target.isascii()
                or not target.isdigit()
                or int(target) <= 0
                or target == event.get_self_id()
                or event.get_session_id() != target
            ):
                return None
        parts = (
            event.get_platform_name(),
            event.get_platform_id(),
            event.get_self_id(),
            kind.value,
            target,
        )
        if any(not isinstance(part, str) or not part or part == "0" for part in parts):
            return None
        return _encode_scope_key(*parts)

    @staticmethod
    def freeze(event) -> SourceObservation | None:
        """Snapshot original platform data before components or prompt text mutate.

        Args:
            event: Actual host event, whose account and physical window own the source.

        Returns:
            An immutable input or recall observation, or None for unknown/synthetic input.
        """
        scope = SourceManager._scope(event)
        if scope is None or event.get_extra("soul_internal_dispatch"):
            return None
        raw = getattr(event.message_obj, "raw_message", None)
        action = None
        if isinstance(raw, dict) and raw.get("post_type") == "notice":
            if raw.get("notice_type") in {"group_recall", "friend_recall"}:
                identity = str(raw.get("message_id") or "")
                if identity not in {"", "0"}:
                    return SourceObservation(scope, identity, "revoke")
                return None
            if (
                raw.get("notice_type") != "notify"
                or raw.get("sub_type") != "poke"
                or event.get_platform_name() != "aiocqhttp"
            ):
                return None
            actor, target, account = (
                str(raw.get(key, "")) for key in ("user_id", "target_id", "self_id")
            )
            occurred = raw.get("time")
            group = str(raw.get("group_id") or "")
            if (
                any(
                    not value.isascii() or not value.isdigit() or int(value) <= 0
                    for value in (actor, target, account)
                )
                or account != event.get_self_id()
                or actor != event.get_sender_id()
                or group != str(event.get_group_id() or "")
                or bool(group)
                != (event.get_message_type() == MessageType.GROUP_MESSAGE)
                or group
                and (not group.isascii() or not group.isdigit() or int(group) <= 0)
                or type(occurred) not in {int, float}
                or not math.isfinite(occurred)
                or occurred < 0
                or not group
                and (
                    (actor != account and target != account)
                    or event.get_session_id() != (target if actor == account else actor)
                )
            ):
                return None
            action = {
                "kind": "poke",
                "actor_id": actor,
                "target_id": target,
                "occurred_at": occurred,
                "identity_kind": "local_reception",
            }
        elif isinstance(raw, dict) and raw.get("post_type") not in {None, "message"}:
            return None
        identity = str(getattr(event.message_obj, "message_id", "") or "")
        sender = event.get_sender_id()
        if identity in {"", "0"} or not sender:
            return None
        mentions, reply_to, assets = [], [], []
        for position, component in enumerate(
            event.get_messages() if action is None else []
        ):
            if isinstance(component, At):
                identity_target = str(component.qq)
                if identity_target != "all" and identity_target not in mentions:
                    mentions.append(identity_target)
            elif isinstance(component, Reply):
                if component.id:
                    reply_to.append(str(component.id))
            elif isinstance(component, Image | Record | Video | File):
                assets.append(
                    {
                        "kind": component.type.value,
                        "position": position,
                        "reference": str(
                            getattr(component, "url", None)
                            or getattr(component, "file", "")
                            or ""
                        ),
                    }
                )
        payload = {
            "message_id": identity,
            "sender_id": sender,
            "sender_name": event.get_sender_name(),
            "text": event.get_message_str() if action is None else "",
            "occurred_at": getattr(event.message_obj, "timestamp", None)
            if action is None
            else action["occurred_at"],
            "mentions": mentions,
            "reply_to": reply_to,
            "assets": assets,
            "source_kind": "platform_message" if action is None else "platform_action",
        }
        if action is not None:
            payload["platform_action"] = action
        elif (
            event.get_platform_name() == "aiocqhttp"
            and event.get_group_id()
            and isinstance(raw, dict)
            and raw.get("post_type") == "message"
        ):
            member = raw.get("sender")
            if (
                isinstance(member, dict)
                and str(member.get("user_id", "")) == str(sender)
                and isinstance(member.get("role"), str)
                and member.get("role") in {"owner", "admin", "member"}
            ):
                payload["group_role"] = member["role"]
        if event.get_platform_name() == "aiocqhttp" and isinstance(raw, dict):
            payload["native_input"] = {
                "version": 1,
                "components": [
                    _component_to_json_dict(component)
                    for component in event.get_messages()
                ],
                "post_type": raw.get("post_type"),
            }
            # A private window alone does not prove a QQ friend message. Keep
            # its verified transport subtype, never a cached owner grant.
            if (
                action is None
                and event.get_message_type() == MessageType.FRIEND_MESSAGE
                and not event.get_group_id()
                and raw.get("post_type") == "message"
                and raw.get("message_type") == "private"
                and raw.get("sub_type") == "friend"
                and str(raw.get("user_id")) == sender
                and str(raw.get("self_id")) == event.get_self_id()
                and str(raw.get("message_id")) == identity
            ):
                payload["native_input"]["friend_message"] = True
            wire_time = raw.get("time")
            if (
                raw.get("post_type") == "message"
                and type(wire_time) is int
                and 0 < wire_time <= 253402300799
            ):
                payload["occurred_at"] = wire_time
                payload["native_input"]["occurred_at_basis"] = "onebot"
        content = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return SourceObservation(
            scope,
            identity,
            "record",
            hashlib.sha256(content.encode()).hexdigest(),
            content,
        )

    async def record(
        self, observation: SourceObservation, *, only_if_missing: bool = False
    ) -> dict:
        """Commit duplicate-safe originals or a persistent recall tombstone.

        Args:
            observation: Frozen trusted input, independent of later event mutations.
            only_if_missing: Authenticated historical lookups may fill a missing
                original, never change a live source or restore a recall tombstone.

        Returns:
            A content-free recorded/duplicate/ambiguous/revoked receipt after commit.

        Raises:
            ValueError: Snapshot identity or contents are invalid.
        """
        if observation.operation not in {"record", "revoke"}:
            raise ValueError("Unknown source operation")
        if observation.operation == "record" and (
            observation.content is None
            or hashlib.sha256(observation.content.encode()).hexdigest()
            != observation.revision
        ):
            raise ValueError("Source snapshot changed before commit")
        wire_revision = observation.revision
        if observation.operation == "record" and observation.compact_delivery:

            def compact_delivery():
                payload = json.loads(observation.content)
                # Match the pre-timestamp wire digest on retries, even when the
                # original inline media is no longer in the stored revision.
                wire = json.dumps(
                    {**payload, "occurred_at": None},
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                digest = hashlib.sha256(wire.encode()).hexdigest()
                compacted_any = False
                for asset in payload["assets"]:
                    reference = asset["reference"]
                    compacted = compact_inline_reference(
                        reference, threshold=SOURCE_INLINE_THRESHOLD
                    )
                    if compacted != reference:
                        asset["owned_sha256"] = compacted.removeprefix("owned://")
                        del asset["reference"]
                        compacted_any = True
                if not compacted_any:
                    return observation.content, digest
                payload["wire_revision"] = digest
                return json.dumps(
                    payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ), digest

            content, wire_revision = await asyncio.to_thread(compact_delivery)
            if content != observation.content:
                observation = replace(
                    observation,
                    content=content,
                    revision=hashlib.sha256(content.encode()).hexdigest(),
                )
        if observation.operation == "revoke":
            for watcher in self._recall_watches.get(
                (observation.scope, observation.source_id), ()
            ):
                watcher.set()
            self._emit_recall_listeners(observation.scope, observation.source_id)
        if not getattr(self.database, "inited", True):
            async with self.database.get_db():
                pass

        async def _record_tx(session):
            local_only_if_missing = only_if_missing
            statement = insert(SourceHead).values(
                scope=observation.scope,
                source_id=observation.source_id,
                revision=observation.revision,
                allowed=observation.operation == "record",
                conflicted=False,
            )
            result = await session.execute(statement.on_conflict_do_nothing())
            created = result.rowcount == 1
            matching = (
                SourceHead.scope == observation.scope,
                SourceHead.source_id == observation.source_id,
            )
            if (
                not created
                and observation.operation == "record"
                and not local_only_if_missing
            ):
                existing = await session.get(
                    SourceHead, (observation.scope, observation.source_id)
                )
                if existing.revision == wire_revision:
                    local_only_if_missing = True
                elif (
                    existing.revision is not None
                    and existing.revision != observation.revision
                ):
                    prior = await session.get(
                        SourceRevision,
                        (
                            observation.scope,
                            observation.source_id,
                            existing.revision,
                        ),
                    )
                    if (
                        prior is not None
                        and hashlib.sha256(prior.content.encode()).hexdigest()
                        == existing.revision
                    ):
                        old_payload = json.loads(prior.content)
                        if (
                            observation.compact_delivery
                            and "wire_revision" in old_payload
                        ):
                            local_only_if_missing = old_payload.get(
                                "wire_revision"
                            ) == (wire_revision)
                        else:
                            incoming = json.loads(observation.content)
                            if (
                                incoming.get("source_kind") == "protocol_accepted"
                                and old_payload.get("source_kind")
                                == "protocol_accepted"
                            ):
                                # Preserve the first acknowledgement and all
                                # exact references on duplicate receipts.
                                incoming["occurred_at"] = old_payload.get("occurred_at")
                            incoming_native = incoming.get("native_input") or {}
                            old_native = old_payload.get("native_input") or {}
                            if (
                                observation.scope.startswith('["aiocqhttp",')
                                and isinstance(incoming_native, dict)
                                and isinstance(old_native, dict)
                                and "friend_message" not in old_native
                            ):
                                # A retry cannot upgrade a legacy source to
                                # a verified friend or invalidate its citations.
                                incoming_native.pop("friend_message", None)
                            if (
                                observation.scope.startswith('["aiocqhttp",')
                                and isinstance(incoming_native, dict)
                                and incoming_native.get("occurred_at_basis") == "onebot"
                                and isinstance(old_native, dict)
                                and "occurred_at_basis" not in old_native
                                and old_payload.get("source_kind") == "platform_message"
                            ):
                                # Earlier builds used the local receipt time.
                                # Keep exact references if only that time differs.
                                incoming_native.pop("occurred_at_basis")
                                incoming["occurred_at"] = old_payload.get("occurred_at")
                            if "native_input" not in old_payload:
                                # Earlier builds could also omit resume metadata.
                                incoming.pop("native_input", None)
                            local_only_if_missing = incoming == old_payload
            if observation.operation == "revoke":
                await session.execute(
                    update(SourceHead).where(*matching).values(allowed=False)
                )
            elif created or not local_only_if_missing:
                await session.execute(
                    insert(SourceRevision)
                    .values(
                        scope=observation.scope,
                        source_id=observation.source_id,
                        revision=observation.revision,
                        content=observation.content,
                    )
                    .on_conflict_do_nothing()
                )
                if created:
                    # The new head and original were inserted in the same
                    # SQLite transaction. Commit on context exit before
                    # returning, without rereading or updating our own row.
                    return {
                        "state": "recorded",
                        "message_id": observation.source_id,
                        "revision": observation.revision,
                    }
                await session.execute(
                    update(SourceHead)
                    .where(
                        *matching,
                        SourceHead.revision.is_not(None),
                        SourceHead.revision != observation.revision,
                    )
                    .values(conflicted=True)
                )
            head = (
                await session.execute(select(SourceHead).where(*matching))
            ).scalar_one()
            state = (
                "revoked"
                if not head.allowed
                else "ambiguous"
                if head.conflicted
                else "duplicate"
            )
            return {
                "state": state,
                "message_id": observation.source_id,
                "revision": head.revision,
            }

        session_factory = (
            getattr(self.database, "AsyncSessionLocal", None) or self.database.get_db
        )
        receipt = await run_idempotent_tx(
            session_factory,
            _record_tx,
            op_tag="source_record",
            budget_s=2.0,
            max_attempts=5,
            begin_mode="write_first",
        )
        self._write_epoch += 1
        if observation.operation == "revoke":
            self._emit_recall_listeners(observation.scope, observation.source_id)
        return receipt

    async def wait_for_source(self, event, message_id):
        """Wait for only this event's exact accepted source commit, never network work.

        Args:
            event: Original native event owning pending immutable source records.
            message_id: Exact source identity within the actual current account/window.

        Returns:
            False if this source's write failed, otherwise True. Cancelling a reader
            does not cancel the source owner's durable write.
        """
        writes = event.get_extra("_source_write_tasks") or {}
        pending = tuple(writes.get((self._scope(event), str(message_id)), ()))
        if not pending:
            return True
        results = await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
        return not any(isinstance(result, BaseException) for result in results)

    async def read(
        self, event, message_id: str, *, revision: str | None = None
    ) -> dict:
        """Read only this event's native window and currently available revision.

        Args:
            event: Runtime-selected account/window; callers cannot pass another scope.
            message_id: Actual platform ID from a citation or quote.
            revision: Optional exact input revision required by a derived consumer.

        Returns:
            Authorized original text/identity and media positions, or content-free unavailability.
            Media references do not expose signed URLs, local paths or unseen pixels.
        """
        scope = self._scope(event)
        if scope is None or not await self.wait_for_source(event, message_id):
            return {"state": "unavailable"}
        async with self.database.get_db() as session:
            return await self.read_in_session(
                session, event, message_id, revision=revision
            )

    async def before_send(self, event) -> None:
        """Enforce active platform send restrictions before outbound delivery."""
        if self.platform_state is not None:
            await self.platform_state.before_send(event)

    async def current_revision(self, event, message_id: str) -> str | None:
        """Return the current available revision hash for a native source, or None."""
        original = await self.read(event, message_id)
        if original.get("state") == "available":
            rev = original.get("revision")
            return rev if isinstance(rev, str) and rev else None
        return None

    async def retained_source_states_in_session(
        self, session, event, scope, references
    ):
        """Check owned-artifact provenance without disclosing another window's text.

        Args:
            session: Original consumer transaction.
            event: Actual current consumer, never an origin-window impersonation.
            scope: Trusted stored origin scope of an account-owned artifact.
            references: Exact stored source ID/revision pairs.

        Returns:
            Content-free states for sources in the same actual transport/account.
            Recursive native withdrawals still apply. External dependencies use
            the actual consumer's current permissions, never the origin sender.

        Raises:
        Raises:
            ValueError: Reference pairs are malformed.
        """
        actual = self._scope(event)
        try:
            origin = _parse_scope_or_domain_tuple(scope)
            current = _parse_scope_or_domain_tuple(actual)
        except (TypeError, ValueError) as error:
            raise ValueError("Retained provenance scope is invalid") from error
        if (
            len(origin) != 5
            or not all(isinstance(item, str) and item for item in origin)
            or origin[:3] != current[:3]
        ):
            raise ValueError("Retained provenance belongs to another account")
        results = await self.read_many_in_session(
            session, event, references, _provenance_scope=scope, states_only=True
        )
        return results

    @staticmethod
    def share_source_validation_rows(session):
        """Reuse raw rows throughout one source validation transaction with no writes."""
        session.info["source_validation_read_snapshot"] = (
            session.sync_session.get_transaction(),
            {},
        )

    @staticmethod
    def source_validation_rows(session, category):
        """Get the raw row cache only for the reader that owns this transaction."""
        snapshot = session.info.get("source_validation_read_snapshot")
        if (
            snapshot is None
            or snapshot[0] is None
            or snapshot[0] is not session.sync_session.get_transaction()
        ):
            return None
        return snapshot[1].setdefault(category, {})

    async def prime_native_rows(self, session, scope, identifiers):
        """Warm raw origin and parent rows without invoking any policy."""
        cache = self.source_validation_rows(session, "native")
        decoded = self.source_validation_rows(session, "native_decoded")
        if cache is None or decoded is None or not scope:
            return
        pending = set(identifiers)
        while pending:
            ids = sorted(key for key in pending if (scope, key) not in cache)
            pending.clear()
            for start in range(0, len(ids), 400):
                for head, original in await self._native_source_rows(
                    session, scope, ids[start : start + 400]
                ):
                    if not head.allowed or head.conflicted or original is None:
                        continue
                    key = (scope, head.source_id, head.revision)
                    if key in decoded:
                        parsed = decoded[key]
                    else:
                        parsed = self._decode_native_source(
                            original.content, head.revision
                        )
                        decoded[key] = parsed
                    if original is not _DECODED_NATIVE_SENTINEL:
                        cache[(scope, head.source_id)] = (
                            head,
                            _DECODED_NATIVE_SENTINEL,
                        )
                    if parsed:
                        pending.update(parent for parent, _ in parsed[1])

    async def _native_source_rows(
        self,
        session,
        scope,
        identifiers,
        *,
        turn_cache=None,
        turn_ctx=None,
        turn_bundle=None,
        stats=None,
    ):
        cache = self.source_validation_rows(session, "native")
        missing = []
        for identity in identifiers:
            nkey = (scope, identity)
            if cache is not None:
                if nkey in cache:
                    continue
                if turn_cache is not None and nkey in turn_cache:
                    cache[nkey] = turn_cache[nkey]
                    continue
            missing.append(identity)
        if stats is not None:
            stats["cache_hits"] += len(identifiers) - len(missing)
        if (metrics := session.info.get("rem_metrics")) is not None:
            metrics["native_hits"] = (
                metrics.get("native_hits", 0) + len(identifiers) - len(missing)
            )
            metrics["native_queries"] = metrics.get("native_queries", 0) + int(
                bool(missing)
            )
        if missing:
            # Only a pinned, read-only transaction may skip ORM identity
            # resolution. Keep the original semantics for writable sessions.
            query = (
                select(
                    SourceHead.scope,
                    SourceHead.source_id,
                    SourceHead.revision,
                    SourceHead.allowed,
                    SourceHead.conflicted,
                    SourceRevision.content,
                )
                if cache is not None
                else select(SourceHead, SourceRevision)
            )
            rows = (
                await session.execute(
                    query.outerjoin(
                        SourceRevision,
                        (SourceHead.scope == SourceRevision.scope)
                        & (SourceHead.source_id == SourceRevision.source_id)
                        & (SourceHead.revision == SourceRevision.revision),
                    ).where(
                        SourceHead.scope == scope, SourceHead.source_id.in_(missing)
                    )
                )
            ).all()
            if stats is not None:
                stats["raw_rows_read"] += len(rows)
            if cache is None:
                return rows
            # The result for this transaction must not be truncated when the
            # optional cross-session cache fills or is replaced during the read.
            cache.update(dict.fromkeys((scope, identity) for identity in missing))
            for row_scope, source_id, revision, allowed, conflicted, content in rows:
                cache[(row_scope, source_id)] = (
                    _NativeHead(row_scope, source_id, revision, allowed, conflicted),
                    _NativeContent(content) if content is not None else None,
                )
            if (
                turn_cache is not None
                and turn_ctx is not None
                and turn_bundle is not None
                and turn_ctx.is_current_source_bundle(
                    (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                )
            ):
                for identity in missing:
                    if len(turn_cache) >= _TURN_EXTERNAL_CACHE_MAX_ENTRIES:
                        break
                    key = (scope, identity)
                    turn_cache[key] = cache[key]
        if cache is None:
            return []
        return [
            row
            for identity in identifiers
            if (row := cache.get((scope, identity))) is not None
        ]

    @staticmethod
    def _decode_native_source(content, revision):
        """Validate stored bytes and prepare source fields for projection."""
        if hashlib.sha256(content.encode()).hexdigest() != revision:
            return None
        try:
            payload = json.loads(content)
            if not isinstance(payload, dict) or not isinstance(
                payload.get("assets"), list
            ):
                return None
            origins = list(payload.get("origin_sources", []))
            if payload.get("origin_source") is not None:
                origins.append(payload["origin_source"])
            refs = []
            for origin in origins:
                if (
                    not isinstance(origin, dict)
                    or not isinstance(origin.get("message_id"), str)
                    or not isinstance(origin.get("revision"), str)
                ):
                    return None
                refs.append((origin["message_id"], origin["revision"]))
            assets = []
            for asset in payload["assets"]:
                if (
                    not isinstance(asset, dict)
                    or "kind" not in asset
                    or "position" not in asset
                ):
                    return None
                assets.append({"kind": asset["kind"], "position": asset["position"]})
        except (ValueError, TypeError):
            return None
        # Projection and dependency checks never use the native continuation
        # payload or media locators. Do not retain them in the decoded snapshot.
        payload.pop("native_input", None)
        payload.pop("wire_revision", None)
        payload["assets"] = assets
        return payload, tuple(refs)

    async def _delivery_still_visible(self, session, event, payload):
        """Recheck withdrawal-only restrictions without manufacturing external grants.

        Args:
            session: The current source read transaction.
            event: The authenticated reader of a protocol receipt.
            payload: Frozen bot-authored receipt with typed references.

        Returns:
            Whether all producers still authorize replay of their inputs.
        """
        session.info["_delivery_check_epoch"] = (
            session.info.get("_delivery_check_epoch", 0) + 1
        )
        refs = payload["withdrawal_refs"]
        if (
            payload.get("source_kind") != "protocol_accepted"
            or not isinstance(refs, list)
            or payload.get("persona_id") != event.get_extra("_trace_persona_id")
        ):
            return False
        by_family = {}
        try:
            for ref in refs:
                family, identity, revision = self._dependency(ref)
                by_family.setdefault(family, set()).add((identity, revision))
            for family, items in by_family.items():
                policy = self.external_source_policies.get(family)
                check = getattr(policy, "delivery_still_visible", None)
                if (
                    not callable(check)
                    or not await check(session, event, items)
                    or self.external_source_policies.get(family) is not policy
                ):
                    return False
        except (TypeError, ValueError, AttributeError, OSError, TimeoutError):
            if session_transaction_invalid(session):
                raise
            return False
        return True

    async def read_many_in_session(
        self,
        session,
        event,
        references,
        *,
        _visiting=frozenset(),
        _checks=None,
        _provenance_scope=None,
        _cycle_flag=None,
        _call_memo=None,
        states_only=False,
        _copy_payload=True,
        _used_delivery=None,
        _used_ext_dep=None,
    ):
        """Read exact current sources and shared recursive dependencies in batches.

        Args:
            session: Original consumer transaction; access is never cached outside it.
            event: Actual host account and physical window.
            references: Source ID and optional exact revision pairs.
            _visiting: Internal transaction-local dependency ancestors.
            _provenance_scope: Validated account-owned artifact origin, internal
                to the content-free retained-source checker; never a tool argument.
            states_only: Return only authorization states after the same validation.

        Returns:
            Independent redacted source projections keyed by the requested pairs.
            Current revisions, withdrawals, ambiguity, content integrity and every
            transitive origin obey the same authority as an individual read.

        Raises:
            ValueError: Reference pairs are malformed.
        """
        own_checks = _checks is None
        if own_checks:
            _checks = _UniqueChecksList()
        with self._bind_call_memo(session, _call_memo) as (_call_memo, own_memo):
            stats = _call_memo["stats"]
            delivery_ok = _call_memo["delivery_ok"]
            verified_nodes = _call_memo.setdefault("verified_nodes", {})
            verified_vkeys = _call_memo.setdefault("verified_vkeys", {})
            deps_ok = _call_memo.setdefault("deps_ok", {})
            deps_vkeys = _call_memo.setdefault("deps_vkeys", {})
            native_ext_deps = _call_memo.setdefault("native_ext_deps", set())
            session.info.setdefault("external_source_read_snapshot", {})
            try:
                references = list(references)
            except TypeError as exc:
                raise ValueError(
                    "Source references must be exact ID/revision pairs"
                ) from exc
            if any(
                not isinstance(ref, tuple)
                or len(ref) != 2
                or not isinstance(ref[0], str)
                or (ref[1] is not None and not isinstance(ref[1], str))
                for ref in references
            ):
                raise ValueError("Source references must be exact ID/revision pairs")
            references = list(dict.fromkeys(references))
            actual_scope = self._scope(event)
            scope = actual_scope if _provenance_scope is None else _provenance_scope
            if scope is None:
                return {ref: {"state": "unavailable"} for ref in references}
            persona = event.get_extra("_trace_persona_id")
            history_replay = bool(event.get_extra("_companion_history_replay"))
            group_replay = bool(event.get_extra("_companion_group_replay"))
            has_platform_visiting = any(v[0] == "platform" for v in _visiting)

            def _unpack_verified(entry):
                if len(entry) == 3:
                    return entry[0], entry[1], entry[2], False
                return entry[0], entry[1], entry[2], entry[3]

            def _can_reuse_verified(item_id: str, item_rev: str):
                if has_platform_visiting:
                    return None
                vkey = (
                    scope,
                    persona,
                    history_replay,
                    group_replay,
                    item_id,
                    item_rev,
                )
                entry = verified_nodes.get(vkey)
                if entry is None:
                    return None
                if _visiting and entry[1]:
                    vkeys = verified_vkeys.get(vkey)
                    if vkeys is None:
                        vkeys = self._extract_visiting_keys(entry[1])
                        verified_vkeys[vkey] = vkeys
                    if not vkeys.isdisjoint(_visiting):
                        return None
                return entry

            pending = {identity for identity, _revision in references}
            heads, payloads, parents = {}, {}, {}
            native_cache = self.source_validation_rows(session, "native")
            decoded = self.source_validation_rows(session, "native_decoded")
            turn_native_cache = None
            turn_native_decoded = None
            turn_ctx, turn_bundle = await self._acquire_turn_source_bundle(
                session, event, scope
            )
            if turn_bundle is not None:
                turn_native_cache = turn_bundle.native_rows
                turn_native_decoded = turn_bundle.native_decoded
            # Fast path for repeated states_only checks inside the same call memo
            # (e.g. external grant origin checks) when every requested source is
            # already cached and verified in this snapshot.
            if (
                states_only
                and native_cache is not None
                and references
                and not has_platform_visiting
            ):
                fast_entries = []
                all_fast = True
                for ref in references:
                    identity, revision = ref
                    cached_row = native_cache.get((scope, identity))
                    if cached_row is None:
                        all_fast = False
                        break
                    head, original = cached_row
                    if (
                        not head.allowed
                        or head.conflicted
                        or original is None
                        or (revision is not None and revision != head.revision)
                    ):
                        all_fast = False
                        break
                    verified = _can_reuse_verified(identity, head.revision)
                    if verified is None:
                        all_fast = False
                        break
                    fast_entries.append((ref, head.revision, verified))
                if all_fast:
                    results = {}
                    for ref, head_rev, entry in fast_entries:
                        (
                            ok,
                            sub_checks,
                            sub_used_delivery,
                            sub_used_ext_dep,
                        ) = _unpack_verified(entry)
                        stats["cache_hits"] += 1
                        if sub_used_delivery:
                            _call_memo["delivery_hits"] += 1
                            if _used_delivery is not None:
                                _used_delivery[0] = True
                        if sub_used_ext_dep:
                            native_ext_deps.add((ref[0], head_rev))
                            if _used_ext_dep is not None:
                                _used_ext_dep[0] = True
                        if ok:
                            self._append_unique_checks(_checks, sub_checks)
                            results[ref] = {"state": "available"}
                        else:
                            results[ref] = {"state": "unavailable"}
                    if (
                        self._scope(event) != actual_scope
                        or own_checks
                        and not self._authority_current(event, _checks)
                    ):
                        results = {ref: {"state": "unavailable"} for ref in references}
                    if own_memo:
                        self._record_source_graph_timing(event, stats)
                    return results
            while pending:
                identifiers = sorted(pending)
                pending = set()
                for offset in range(0, len(identifiers), 300):
                    batch = identifiers[offset : offset + 300]
                    heads.update(dict.fromkeys(batch))
                    rows = await self._native_source_rows(
                        session,
                        scope,
                        batch,
                        turn_cache=turn_native_cache,
                        turn_ctx=turn_ctx,
                        turn_bundle=turn_bundle,
                        stats=stats,
                    )
                    for head, original in rows:
                        identity = head.source_id
                        heads[identity] = head
                        if not head.allowed or head.conflicted or original is None:
                            continue
                        key = (scope, identity, head.revision)
                        if decoded is not None and key in decoded:
                            parsed = decoded[key]
                            stats["cache_hits"] += 1
                        elif (
                            turn_native_decoded is not None
                            and key in turn_native_decoded
                        ):
                            parsed = turn_native_decoded[key]
                            if decoded is not None:
                                decoded[key] = parsed
                            stats["cache_hits"] += 1
                        else:
                            parsed = self._decode_native_source(
                                original.content, head.revision
                            )
                            if decoded is not None:
                                decoded[key] = parsed
                            if (
                                turn_native_decoded is not None
                                and turn_ctx is not None
                                and turn_bundle is not None
                                and turn_ctx.is_current_source_bundle(
                                    (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                                )
                                and len(turn_native_decoded)
                                < _TURN_EXTERNAL_CACHE_MAX_ENTRIES
                            ):
                                turn_native_decoded[key] = parsed
                        if (
                            decoded is not None
                            and native_cache is not None
                            and original is not _DECODED_NATIVE_SENTINEL
                        ):
                            native_cache[(scope, identity)] = (
                                head,
                                _DECODED_NATIVE_SENTINEL,
                            )
                        if (
                            turn_native_cache is not None
                            and turn_native_decoded is not None
                            and turn_ctx is not None
                            and turn_bundle is not None
                            and turn_ctx.is_current_source_bundle(
                                (turn_bundle.db_id, turn_bundle.scope), turn_bundle
                            )
                            and key in turn_native_decoded
                            and (scope, identity) in turn_native_cache
                            and original is not _DECODED_NATIVE_SENTINEL
                        ):
                            turn_native_cache[(scope, identity)] = (
                                head,
                                _DECODED_NATIVE_SENTINEL,
                            )
                        if parsed is None:
                            continue
                        payloads[identity], refs = parsed
                        parents[identity] = refs
                        if _can_reuse_verified(identity, head.revision) is None:
                            pending.update(
                                parent
                                for parent, parent_rev in refs
                                if parent not in heads
                                and _can_reuse_verified(parent, parent_rev) is None
                            )
                pending.difference_update(heads)

            # Batch raw reads for receipts that each cite a single external
            # source. The walk below still checks every edge, grant and policy.
            if (
                native_cache is not None
                and not _visiting
                and len(references) > 1
                and len(payloads) > 1
                and scope == actual_scope
                and isinstance(persona, str)
                and persona
            ):
                external = {}
                for payload in payloads.values():
                    deps = payload.get("external_dependencies")
                    if not isinstance(deps, list) or len(deps) != 1:
                        continue
                    try:
                        dep = self._dependency(deps[0])
                    except (ValueError, TypeError):
                        continue  # The authoritative check rejects malformed edges.
                    if dep[0] != "platform":
                        external[dep] = None
                if len(external) > 1:
                    await self._prefetch_external_rows(
                        session, scope, persona, list(external), event=event
                    )

            async def _verify_native_iterative(
                root_id: str, root_rev: str
            ) -> tuple[bool, bool]:
                cached = _can_reuse_verified(root_id, root_rev)
                if cached is not None:
                    (
                        ok,
                        sub_checks,
                        sub_used_delivery,
                        sub_used_ext_dep,
                    ) = _unpack_verified(cached)
                    stats["cache_hits"] += 1
                    if sub_used_delivery:
                        _call_memo["delivery_hits"] += 1
                        if _used_delivery is not None:
                            _used_delivery[0] = True
                    if sub_used_ext_dep:
                        native_ext_deps.add((root_id, root_rev))
                        if _used_ext_dep is not None:
                            _used_ext_dep[0] = True
                    self._append_unique_checks(_checks, sub_checks)
                    return ok, False

                local_ok: dict[tuple[str, str], tuple[bool, tuple, bool, bool]] = {}
                active_native: set[tuple[str, str, str]] = set()
                # Frame: [nid, nrev, stage, parent_idx, node_checks, used_delivery, child_cycle, used_ext_dep]
                stack: list[list] = [
                    [root_id, root_rev, 0, 0, _UniqueChecksList(), False, False, False]
                ]
                last_result: tuple[bool, tuple, bool, bool, bool] | None = None

                while stack:
                    frame = stack[-1]
                    nid, nrev, stage = frame[0], frame[1], frame[2]
                    plat_key = ("platform", nid, nrev)

                    if stage == 0:
                        if plat_key in _visiting or plat_key in active_native:
                            last_result = (False, (), False, True, False)
                            stack.pop()
                            continue
                        entry = _can_reuse_verified(nid, nrev)
                        if entry is None and has_platform_visiting:
                            entry = local_ok.get((nid, nrev))
                        if entry is not None:
                            (
                                ok,
                                sub_checks,
                                sub_used_delivery,
                                sub_used_ext_dep,
                            ) = _unpack_verified(entry)
                            stats["cache_hits"] += 1
                            if sub_used_delivery:
                                _call_memo["delivery_hits"] += 1
                            if sub_used_ext_dep:
                                native_ext_deps.add((nid, nrev))
                            last_result = (
                                ok,
                                sub_checks,
                                sub_used_delivery,
                                False,
                                sub_used_ext_dep,
                            )
                            stack.pop()
                            continue
                        nhead = heads.get(nid)
                        if (
                            nhead is None
                            or not nhead.allowed
                            or nhead.conflicted
                            or nhead.revision != nrev
                            or nid not in payloads
                        ):
                            if not has_platform_visiting:
                                verified_nodes[
                                    (
                                        scope,
                                        persona,
                                        history_replay,
                                        group_replay,
                                        nid,
                                        nrev,
                                    )
                                ] = (False, (), False, False)
                            local_ok[(nid, nrev)] = (False, (), False, False)
                            last_result = (False, (), False, False, False)
                            stack.pop()
                            continue
                        stats["nodes"].add((scope, nid, nrev))
                        stats["ref_occurrences"] += len(parents[nid])
                        if "withdrawal_refs" in payloads[nid]:
                            dkey = (
                                scope,
                                persona,
                                history_replay,
                                group_replay,
                                nid,
                                nrev,
                            )
                            cached_delivery = delivery_ok.get(dkey)
                            if cached_delivery is None:
                                stats["policy_calls"] += 1
                                cached_delivery = await self._delivery_still_visible(
                                    session, event, payloads[nid]
                                )
                                delivery_ok[dkey] = cached_delivery
                            else:
                                _call_memo["delivery_hits"] += 1
                                stats["cache_hits"] += 1
                            frame[5] = True
                            if not cached_delivery:
                                if not has_platform_visiting:
                                    verified_nodes[
                                        (
                                            scope,
                                            persona,
                                            history_replay,
                                            group_replay,
                                            nid,
                                            nrev,
                                        )
                                    ] = (False, (), True, False)
                                local_ok[(nid, nrev)] = (False, (), True, False)
                                last_result = (False, (), True, False, False)
                                stack.pop()
                                continue
                        active_native.add(plat_key)
                        frame[2] = 1
                        last_result = None
                        continue

                    if stage == 1:
                        if last_result is not None:
                            (
                                p_ok,
                                p_checks,
                                p_used_delivery,
                                p_cycle,
                                p_used_ext_dep,
                            ) = last_result
                            last_result = None
                            if p_used_delivery:
                                frame[5] = True
                            if p_cycle:
                                frame[6] = True
                            if p_used_ext_dep:
                                frame[7] = True
                            if not p_ok:
                                active_native.discard(plat_key)
                                if frame[7]:
                                    native_ext_deps.add((nid, nrev))
                                if not frame[6]:
                                    if not has_platform_visiting:
                                        verified_nodes[
                                            (
                                                scope,
                                                persona,
                                                history_replay,
                                                group_replay,
                                                nid,
                                                nrev,
                                            )
                                        ] = (False, (), frame[5], frame[7])
                                    local_ok[(nid, nrev)] = (
                                        False,
                                        (),
                                        frame[5],
                                        frame[7],
                                    )
                                last_result = (
                                    False,
                                    (),
                                    frame[5],
                                    frame[6],
                                    frame[7],
                                )
                                stack.pop()
                                continue
                            # Overlapping parents often share the same prefix.
                            # Skip only identical tuples already present here.
                            # Other checks still use the full policy/grant key.
                            node_checks = frame[4]
                            count = len(node_checks)
                            for pos, check in enumerate(p_checks):
                                if pos >= count or node_checks[pos] is not check:
                                    node_checks.append(check)
                        node_parents = parents[nid]
                        pidx = frame[3]
                        if pidx < len(node_parents):
                            parent_id, parent_rev = node_parents[pidx]
                            frame[3] = pidx + 1
                            stack.append(
                                [
                                    parent_id,
                                    parent_rev,
                                    0,
                                    0,
                                    _UniqueChecksList(),
                                    False,
                                    False,
                                    False,
                                ]
                            )
                            continue
                        frame[2] = 2
                        continue

                    # stage == 2: check own external_dependencies after all parents pass.
                    dependencies = payloads[nid].get("external_dependencies", [])
                    if dependencies != []:
                        stats["ref_occurrences"] += len(dependencies)
                        dep_key = (
                            scope,
                            persona,
                            history_replay,
                            group_replay,
                            nid,
                            nrev,
                        )
                        combined_visiting = _visiting | active_native
                        dep_entry = deps_ok.get(dep_key)
                        dep_conflict = False
                        if dep_entry is not None and combined_visiting and dep_entry[1]:
                            dvkeys = deps_vkeys.get(dep_key)
                            if dvkeys is None:
                                dvkeys = self._extract_visiting_keys(dep_entry[1])
                                deps_vkeys[dep_key] = dvkeys
                            dep_conflict = not dvkeys.isdisjoint(combined_visiting)
                        if dep_entry is not None and not dep_conflict:
                            stats["cache_hits"] += 1
                            (
                                dep_ok_val,
                                dep_checks_val,
                                dep_used_delivery,
                                dep_used_ext_dep,
                            ) = _unpack_verified(dep_entry)
                            if dep_used_delivery:
                                _call_memo["delivery_hits"] += 1
                                frame[5] = True
                            if dep_used_ext_dep:
                                frame[7] = True
                            self._append_unique_checks(frame[4], dep_checks_val)
                            ok = dep_ok_val
                        else:
                            item_cycle = [False]
                            dep_checks = _UniqueChecksList()
                            dep_delivery_flag = [False]
                            dep_ext_dep_flag = [False]
                            ok = await self._dependencies_available(
                                session,
                                event,
                                dependencies,
                                visiting=combined_visiting,
                                checks=dep_checks,
                                _cycle_flag=item_cycle,
                                _call_memo=_call_memo,
                                _used_delivery=dep_delivery_flag,
                                _used_ext_dep=dep_ext_dep_flag,
                            )
                            dep_used_delivery = dep_delivery_flag[0]
                            dep_used_ext_dep = dep_ext_dep_flag[0]
                            if dep_used_delivery:
                                frame[5] = True
                            if dep_used_ext_dep:
                                frame[7] = True
                            self._append_unique_checks(frame[4], dep_checks)
                            if item_cycle[0]:
                                frame[6] = True
                            else:
                                dep_checks_tuple = tuple(dep_checks)
                                deps_ok[dep_key] = (
                                    ok,
                                    dep_checks_tuple,
                                    dep_used_delivery,
                                    dep_used_ext_dep,
                                )
                                if dep_checks_tuple:
                                    deps_vkeys[dep_key] = self._extract_visiting_keys(
                                        dep_checks_tuple
                                    )
                                else:
                                    deps_vkeys.pop(dep_key, None)
                        if not ok:
                            active_native.discard(plat_key)
                            if frame[7]:
                                native_ext_deps.add((nid, nrev))
                            if not frame[6]:
                                if not has_platform_visiting:
                                    verified_nodes[
                                        (
                                            scope,
                                            persona,
                                            history_replay,
                                            group_replay,
                                            nid,
                                            nrev,
                                        )
                                    ] = (False, (), frame[5], frame[7])
                                local_ok[(nid, nrev)] = (
                                    False,
                                    (),
                                    frame[5],
                                    frame[7],
                                )
                            last_result = (
                                False,
                                (),
                                frame[5],
                                frame[6],
                                frame[7],
                            )
                            stack.pop()
                            continue

                    active_native.discard(plat_key)
                    checks_tuple = tuple(frame[4])
                    if frame[5]:
                        _call_memo.setdefault("native_delivery", set()).add((nid, nrev))
                    if frame[7]:
                        native_ext_deps.add((nid, nrev))
                    if not frame[6]:
                        if not has_platform_visiting:
                            verified_nodes[
                                (
                                    scope,
                                    persona,
                                    history_replay,
                                    group_replay,
                                    nid,
                                    nrev,
                                )
                            ] = (True, checks_tuple, frame[5], frame[7])
                            vkey_ok = (
                                scope,
                                persona,
                                history_replay,
                                group_replay,
                                nid,
                                nrev,
                            )
                            if checks_tuple:
                                verified_vkeys[vkey_ok] = self._extract_visiting_keys(
                                    checks_tuple
                                )
                            else:
                                verified_vkeys.pop(vkey_ok, None)
                        local_ok[(nid, nrev)] = (
                            True,
                            checks_tuple,
                            frame[5],
                            frame[7],
                        )
                    last_result = (True, checks_tuple, frame[5], frame[6], frame[7])
                    stack.pop()

                if last_result is None:
                    return False, False
                (
                    root_ok,
                    root_checks,
                    root_used_delivery,
                    root_cycle,
                    root_used_ext_dep,
                ) = last_result
                if root_used_delivery and _used_delivery is not None:
                    _used_delivery[0] = True
                if root_used_ext_dep and _used_ext_dep is not None:
                    _used_ext_dep[0] = True
                if root_ok:
                    self._append_unique_checks(_checks, root_checks)
                return root_ok, root_cycle

            results = {}
            for ref in references:
                identity, revision = ref
                head = heads.get(identity)
                state = (
                    "unavailable"
                    if head is None
                    else "revoked"
                    if not head.allowed
                    else "ambiguous"
                    if head.conflicted
                    else "stale"
                    if revision is not None and revision != head.revision
                    else "available"
                    if identity in payloads
                    else "unavailable"
                )
                if state == "available":
                    ok, had_cycle = await _verify_native_iterative(
                        identity, head.revision
                    )
                    if not ok:
                        state = "unavailable"
                        if had_cycle and _cycle_flag is not None:
                            _cycle_flag[0] = True
                if states_only or state != "available":
                    results[ref] = {"state": state}
                    continue
                payload = (
                    copy.deepcopy(payloads[identity])
                    if _copy_payload
                    else payloads[identity]
                )
                results[ref] = {
                    "state": "available",
                    "revision": head.revision,
                    **payload,
                    "media_state": "references_only" if payload["assets"] else "none",
                }
            if (
                self._scope(event) != actual_scope
                or own_checks
                and not self._authority_current(event, _checks)
            ):
                results = {ref: {"state": "unavailable"} for ref in references}
            if own_memo:
                self._record_source_graph_timing(event, stats)
            return results

    async def read_adjacent_in_scope(
        self,
        session,
        event,
        target_ids,
        *,
        radius: int = 1,
        max_window_seconds: float = 3600.0,
    ) -> list[dict]:
        """Read authorized immediate neighbor sources in the SAME scope around target_ids.

        Strictly stays inside `self._scope(event)`, validates every candidate through
        `read_many_in_session` (so revoked/conflicted/invalid items are excluded), and
        bounds retrieval to immediate SQLite rowid neighbors around the target sources.
        """
        scope = self._scope(event)
        clean_targets = [str(tid) for tid in (target_ids or ()) if isinstance(tid, str) and tid]
        if scope is None or not clean_targets or radius < 0:
            return []
        # Seek from each anchor in both directions. The composite primary key
        # locates the anchor, while rowid order preserves interleaved conversations.
        query = text("""
            WITH anchors AS (
                SELECT rowid AS pos, source_id FROM source_heads
                WHERE scope=:scope AND allowed=1 AND conflicted=0
                AND source_id IN (SELECT value FROM json_each(:ids))
            )
            SELECT source_id FROM source_heads WHERE scope=:scope AND source_id IN (
            SELECT source_id FROM anchors
            UNION
            SELECT prior.value FROM anchors AS a, json_each((
                SELECT json_group_array(source_id) FROM (
                    SELECT source_id FROM source_heads NOT INDEXED
                    WHERE rowid<a.pos AND scope=:scope AND allowed=1 AND conflicted=0
                    ORDER BY rowid DESC LIMIT :width
                )
            )) AS prior
            UNION
            SELECT following.value FROM anchors AS a, json_each((
                SELECT json_group_array(source_id) FROM (
                    SELECT source_id FROM source_heads NOT INDEXED
                    WHERE rowid>a.pos AND scope=:scope AND allowed=1 AND conflicted=0
                    ORDER BY rowid ASC LIMIT :width
                )
            )) AS following
            ) ORDER BY rowid
        """)
        rows = await session.execute(
            query, {"scope": scope, "ids": json.dumps(clean_targets), "width": radius + 1}
        )
        candidate_refs = [(str(sid), None) for sid in rows.scalars()]
        if not candidate_refs:
            return []
        target_set = set(clean_targets)
        projections = await self.read_many_in_session(session, event, candidate_refs)
        target_times: list[float] = []
        available: list[dict] = []
        for (sid, _), proj in projections.items():
            if not isinstance(proj, dict) or proj.get("state") != "available":
                continue
            item = dict(proj)
            item.setdefault("message_id", sid)
            item.setdefault("scope", scope)
            available.append(item)
            occ = item.get("occurred_at")
            if sid in target_set and isinstance(occ, (int, float)):
                target_times.append(float(occ))
        if not target_times or max_window_seconds <= 0:
            return available
        filtered: list[dict] = []
        for item in available:
            sid = str(item.get("message_id") or "")
            if sid in target_set:
                filtered.append(item)
                continue
            occ = item.get("occurred_at")
            if isinstance(occ, (int, float)):
                if any(abs(float(occ) - t) <= max_window_seconds for t in target_times):
                    filtered.append(item)
            else:
                filtered.append(item)
        return filtered

    async def read_in_session(
        self,
        session,
        event,
        message_id,
        *,
        revision=None,
        _visiting=frozenset(),
        _checks=None,
    ):
        """Read authorized source data within a consumer's existing transaction.

        Args:
            session: Original host database transaction owned by the consumer.
            event: Actual host-selected account and physical window.
            message_id: Exact platform identity.
            revision: Optional prepared source revision.
            _visiting: Internal transaction-local derivation ancestors.

        Returns:
            The same source projection and access states as the public reader.
        """
        reference = (str(message_id), revision)
        values = await self.read_many_in_session(
            session, event, [reference], _visiting=_visiting, _checks=_checks
        )
        return values[reference]

    async def quoted_reply_image(self, event, message_id, quote):
        """Find a unique original image sent before a text part of the same reply.

        Args:
            event: Actual event quoting the bot's text in this window.
            message_id: Exact quoted text source ID.
            quote: Currently authorized read of the quoted source.

        Returns:
            Exact image source identity, revision and position, or None.
        """
        scope = self._scope(event)
        origin = quote.get("origin_source")
        if (
            scope is None
            or quote.get("source_kind") != "protocol_accepted"
            or quote.get("sender_id") != event.get_self_id()
            or quote.get("delivery_kind") not in {None, "text"}
            or not quote.get("text")
            or quote.get("assets")
            or not isinstance(origin, dict)
        ):
            return None
        async with self.database.get_db() as session:
            rows = (
                await session.execute(
                    text("""
                    SELECT r.source_id, r.revision
                    FROM source_revisions r
                    WHERE r.scope = :scope
                      AND r.rowid > (SELECT rowid FROM source_revisions
                          WHERE scope = :scope AND source_id = :origin_id
                            AND revision = :origin_revision)
                      AND r.rowid < (SELECT rowid FROM source_revisions
                          WHERE scope = :scope AND source_id = :quote_id
                            AND revision = :quote_revision)
                      AND json_extract(r.content, '$.source_kind') = 'protocol_accepted'
                      AND json_extract(r.content, '$.delivery_kind') = 'image'
                      AND json_extract(r.content, '$.origin_source.message_id') = :origin_id
                      AND json_extract(r.content, '$.origin_source.revision') = :origin_revision
                    LIMIT 2
                """),
                    {
                        "scope": scope,
                        "origin_id": origin.get("message_id"),
                        "origin_revision": origin.get("revision"),
                        "quote_id": message_id,
                        "quote_revision": quote["revision"],
                    },
                )
            ).all()
            if len(rows) != 1:
                return None
            source_id, revision = rows[0]
            source = await self.read_in_session(
                session, event, source_id, revision=revision
            )
            assets = source.get("assets", ())
            if (
                source.get("state") == "available"
                and source.get("sender_id") == event.get_self_id()
                and len(assets) == 1
                and assets[0]["kind"] == "Image"
            ):
                return source_id, revision, assets[0]["position"]
        return None

    async def asset_reference(
        self, event, message_id, revision, position, *, kind, root=None
    ):
        """Resolve one original attachment privately for a trusted host media consumer.

        Args:
            event: Actual account/window event, never a model-supplied scope.
            message_id: Exact currently authorized source identity.
            revision: Exact immutable source revision made available to the consumer.
            position: Original message component position.
            kind: Required actual attachment kind selected by the trusted consumer.
            root: Owned media directory used to verify historical delivery assets.

        Returns:
            The source-owned original reference, never exposed as a model tool result.

        Raises:
            ValueError: The source or citation is unavailable or invalid.
            SourceAttachmentUnavailable: The authorized source lacks the attachment.
        """
        if (
            type(position) is not int
            or position < 0
            or not isinstance(revision, str)
            or not revision
            or kind not in {"image", "record", "video", "file"}
        ):
            raise ValueError("Invalid original image identity")
        if not await self.wait_for_source(event, message_id):
            raise ValueError("Original image source write failed")
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            source = await self.read_in_session(
                session, event, message_id, revision=revision
            )
            if source.get("state") != "available":
                raise ValueError("Original image source is unavailable")
            row = await session.get(
                SourceRevision, (self._scope(event), message_id, revision)
            )
            ro_memo = _session_ro_json_memo(session)
            memo_key = ("source_rev", self._scope(event), message_id, revision)
            if ro_memo is not None and memo_key in ro_memo:
                row_payload = ro_memo[memo_key]
            else:
                row_payload = json.loads(row.content)
                if ro_memo is not None:
                    ro_memo[memo_key] = row_payload
            assets = row_payload.get("assets", [])
            matches = [
                item
                for item in assets
                if item.get("position") == position
                and str(item.get("kind", "")).casefold() == kind
            ]
            if len(matches) != 1:
                raise SourceAttachmentUnavailable(
                    "Original image attachment is unavailable"
                )
            asset = matches[0]
            if source.get("source_kind") == "protocol_accepted" and (
                digest := asset.get("owned_sha256")
            ):
                return f"owned://{digest}"
            reference = asset.get("reference")
            if (
                source.get("source_kind") == "protocol_accepted"
                and isinstance(reference, str)
                and reference.lower().startswith("file:")
                and legacy_owned_media_digest(reference)
            ):
                owned = await asyncio.to_thread(
                    resolve_legacy_owned_media, reference, root=root
                )
                if owned is None:
                    raise SourceAttachmentUnavailable(
                        "Owned historical source attachment is unavailable"
                    )
                return owned
            if (
                not isinstance(reference, str)
                or not reference
                or reference.startswith("owned://")
            ):
                raise SourceAttachmentUnavailable(
                    "Original image attachment is unavailable"
                )
            return reference

    async def asset_local_candidates(
        self, event, message_id, revision, position, *, kind
    ) -> tuple[str, ...]:
        """Return verified frozen local file paths carried by a platform component."""
        if (
            type(position) is not int
            or position < 0
            or not isinstance(revision, str)
            or not revision
            or kind not in {"image", "record", "video", "file"}
        ):
            return ()
        if not await self.wait_for_source(event, message_id):
            return ()
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            source = await self.read_in_session(
                session, event, message_id, revision=revision
            )
            if source.get("state") != "available":
                return ()
            row = await session.get(
                SourceRevision, (self._scope(event), message_id, revision)
            )
            if row is None:
                return ()
            ro_memo = _session_ro_json_memo(session)
            memo_key = ("source_rev", self._scope(event), message_id, revision)
            if ro_memo is not None and memo_key in ro_memo:
                payload = ro_memo[memo_key]
            else:
                payload = json.loads(row.content)
                if ro_memo is not None:
                    ro_memo[memo_key] = payload
        native_input = payload.get("native_input")
        components = (
            native_input.get("components")
            if isinstance(native_input, dict)
            else None
        )
        if not isinstance(components, list) or position >= len(components):
            return ()
        component = components[position]
        if not isinstance(component, dict):
            return ()
        comp_type = str(component.get("type", "")).casefold()
        if comp_type and comp_type != kind:
            return ()
        candidates = []
        for field_name in ("path", "file"):
            raw = component.get(field_name)
            if not isinstance(raw, str):
                continue
            value = raw.strip()
            if not value or value.lower().startswith(
                ("http://", "https://", "base64://", "data:", "owned://")
            ):
                continue
            if is_file_uri(value):
                resolved = file_uri_to_path(value)
                if resolved and resolved not in candidates:
                    candidates.append(resolved)
                continue
            try:
                if Path(value).is_absolute() and value not in candidates:
                    candidates.append(value)
            except OSError:
                continue
        return tuple(candidates)

    async def image_reference(
        self, event, message_id, revision, position, *, root=None
    ):
        """Resolve a static/animated image reference with the original API.

        Args:
            event: Actual authorized account/window.
            message_id: Original message identity.
            revision: Exact immutable source revision.
            position: Actual image component position.
            root: Owned media directory used to verify historical delivery assets.

        Returns:
            Original private image reference, without granting another media kind.
        """
        return await self.asset_reference(
            event, message_id, revision, position, kind="image", root=root
        )
