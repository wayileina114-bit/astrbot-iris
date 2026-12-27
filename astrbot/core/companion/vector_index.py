"""Durable embedding intent under the original source and provider authorities."""

import asyncio
import hashlib
import json
import math
import os
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import closing, nullcontext
from functools import lru_cache, partial
from pathlib import Path

from sqlalchemy import func, literal_column, select, text, tuple_, update
from sqlalchemy.exc import DatabaseError, OperationalError, SQLAlchemyError

from astrbot import logger
from astrbot.core.db.po import CompanionHead, CompanionVectorJob

from .continuity import LOCAL_CONTINUITY_TYPES
from .evidence import extends_preparation
from .memory import memory_projection
from .retained_vectors import parse_retained_vector_lookup, retained_memory_vectors
from .settings import capability_enabled, configured_flag, memory_scope_enabled
from .vector_codec import decode_vector

try:
    from astrbot.core.provider.rate_limit_registry import (
        get_rate_limit_registry,
        is_rate_limit_exception,
    )
except ImportError:

    class _NoopRateLimitRegistry:
        def mark_rate_limited(
            self, provider_id, cooldown_s=None, retry_after_s=None, exc=None
        ) -> float:
            return 0.0

        def is_cooling_down(self, provider_id) -> bool:
            return False

        def cooldown_remaining(self, provider_id) -> float:
            return 0.0

        def cooldown_until(self, provider_id) -> float:
            return 0.0

        def earliest_ready_provider(self, provider_ids):
            return provider_ids[0] if provider_ids else None

        def clear(self, provider_id=None) -> None:
            return None

    _NOOP_RATE_LIMIT_REGISTRY = _NoopRateLimitRegistry()

    def get_rate_limit_registry():
        return _NOOP_RATE_LIMIT_REGISTRY

    def is_rate_limit_exception(exc) -> bool:
        if exc is None:
            return False
        seen = set()
        current = exc
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            for attr in ("status_code", "status", "code"):
                if getattr(current, attr, None) == 429:
                    return True
            response = getattr(current, "response", None)
            if response is not None and getattr(response, "status_code", None) == 429:
                return True
            name = type(current).__name__.lower()
            message = str(current).lower()
            if (
                "ratelimit" in name
                or "resourceexhausted" in name
                or "429" in message
                or "rate limit" in message
                or "resource_exhausted" in message
            ):
                return True
            current = getattr(current, "__cause__", None) or getattr(
                current, "__context__", None
            )
        return False


_TEXT_HASH_CACHE_MAX_ENTRIES = 4096
_TEXT_HASH_CACHE_MAX_BYTES = 16 * 1024 * 1024
_SQLITE_HAS_OCTET_LENGTH = sqlite3.sqlite_version_info >= (3, 43, 0)
_VECTOR_MISS_FETCH_BATCH = 64
MAX_VECTOR_AUTO_RETRIES = 2
_VECTOR_RETRY_BACKOFF_SECONDS = (30.0, 120.0)


def _sqlite_commit_stamp(database) -> tuple | None:
    """Read a cheap, zero-connection commit stamp for a file-backed SQLite DB.

    Returns ``None`` for in-memory, missing, or unreadable databases so callers
    always fail closed to a full re-scan.
    """
    db_path = getattr(database, "db_path", None)
    if not isinstance(db_path, str) or not db_path:
        return None
    if db_path == ":memory:" or "mode=memory" in db_path.lower():
        return None
    try:
        with open(db_path, "rb") as fh:
            header = fh.read(96)
        if len(header) < 96:
            return None
        hdr_24_28 = header[24:28]
        hdr_92_96 = header[92:96]
    except OSError:
        return None
    wal_path = f"{db_path}-wal"
    try:
        st = os.stat(wal_path)
    except FileNotFoundError:
        return (hdr_24_28, hdr_92_96, ("no_wal",))
    except OSError:
        return None
    if st.st_size == 0:
        return (hdr_24_28, hdr_92_96, ("empty_wal",))
    try:
        with open(wal_path, "rb") as fh:
            wal_hdr = fh.read(32)
            if len(wal_hdr) < 32:
                return None
            tail_hdr = b""
            if st.st_size >= 56:
                fh.seek(st.st_size - 24)
                tail_hdr = fh.read(24)
                if len(tail_hdr) < 24:
                    return None
        return (hdr_24_28, hdr_92_96, (st.st_size, st.st_mtime_ns, wal_hdr, tail_hdr))
    except OSError:
        return None


_AUTHORITY_VERSION_CACHE: OrderedDict[tuple[str, tuple, str], tuple] = OrderedDict()
_AUTHORITY_VERSION_CACHE_MAX = 64


def _has_active_wal_stamp(wal_stamp: tuple | None) -> bool:
    """Return True iff ``wal_stamp`` came from a non-empty active WAL file."""
    return (
        isinstance(wal_stamp, tuple)
        and len(wal_stamp) == 3
        and isinstance(wal_stamp[2], tuple)
        and len(wal_stamp[2]) == 4
    )


def _read_authority_stamp_version(
    database, *, wal_stamp: tuple | None = None, scope: str | None = None
) -> tuple[int, int | None, str] | None:
    """Read the trigger-maintained authority table versions for a file-backed SQLite DB.

    Returns ``(global_version, scope_version, scope_key)`` or ``None`` for
    in-memory, missing, unmigrated, or unreadable databases so callers always
    fail closed. When ``scope`` is provided, ``scope_version`` tracks clean
    ``source_heads``/``source_revisions`` inserts in that scope only while
    ``global_version`` tracks every revoke/update/delete and policy/authority
    mutation across all scopes. When ``scope`` is omitted, ``scope_key`` is
    ``'__all__'`` so all-scope source inserts are observed.
    """
    db_path = getattr(database, "db_path", None)
    if not isinstance(db_path, str) or not db_path:
        return None
    if db_path == ":memory:" or "mode=memory" in db_path.lower():
        return None
    scope_key = scope if isinstance(scope, str) and scope else "__all__"
    try:
        resolved = Path(db_path).resolve()
        cacheable = _has_active_wal_stamp(wal_stamp)
        cache_key = (str(resolved), wal_stamp, scope_key) if cacheable else None
        if cache_key is not None:
            cached = _AUTHORITY_VERSION_CACHE.get(cache_key)
            if cached is not None:
                _AUTHORITY_VERSION_CACHE.move_to_end(cache_key)
                return cached
        uri = f"{resolved.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as conn:
            try:
                row = conn.execute(
                    "SELECT "
                    "(SELECT version FROM _companion_authority_stamp WHERE id = 1), "
                    "COALESCE((SELECT version FROM _companion_scope_stamp WHERE scope = ?), 0)",
                    (scope_key,),
                ).fetchone()
                if row is None or row[0] is None:
                    return None
                version = (int(row[0]), int(row[1]), scope_key)
            except sqlite3.OperationalError:
                row = conn.execute(
                    "SELECT version FROM _companion_authority_stamp WHERE id = 1"
                ).fetchone()
                if row is None or row[0] is None:
                    return None
                version = (int(row[0]), None, scope_key)
        if cache_key is not None:
            _AUTHORITY_VERSION_CACHE[cache_key] = version
            _AUTHORITY_VERSION_CACHE.move_to_end(cache_key)
            while len(_AUTHORITY_VERSION_CACHE) > _AUTHORITY_VERSION_CACHE_MAX:
                _AUTHORITY_VERSION_CACHE.popitem(last=False)
        return version
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None


def _authority_commit_stamp(database, *, scope: str | None = None) -> tuple | None:
    """Capture a two-tier commit stamp: cheap WAL stamp + authority-table version."""
    wal_stamp = _sqlite_commit_stamp(database)
    if wal_stamp is None:
        return None
    auth_version = _read_authority_stamp_version(
        database, wal_stamp=wal_stamp, scope=scope
    )
    return (wal_stamp, auth_version)


def _authority_stamp_matches(database, before: tuple | None) -> bool:
    """Return True iff no relevant authority table committed since ``before``.

    Fast path (0 SQLite connections): when the active non-empty WAL stamp is
    unchanged, nothing in the database changed. When unrelated tables
    (``provider_stats``, ``platform_stats``, ``external_action_jobs``, etc.),
    non-policy runtime preference cursors, ``accepted_input`` journal rows, or
    clean source inserts in unrelated scopes advanced the WAL, or when the WAL
    is empty/absent (e.g. after ``PRAGMA wal_checkpoint(TRUNCATE)``), fall back
    to the trigger-maintained authority and scope counters while any authority
    mutation or source revocation still fails closed.
    """
    if before is None or not isinstance(before, tuple) or len(before) != 2:
        return False
    wal_before, auth_before = before
    wal_now = _sqlite_commit_stamp(database)
    if wal_now is None:
        return False
    if _has_active_wal_stamp(wal_now) and wal_now == wal_before:
        return True
    if auth_before is None:
        return False
    scope = None
    if isinstance(auth_before, tuple) and len(auth_before) == 3:
        scope_key = auth_before[2]
        scope = None if scope_key == "__all__" else scope_key
    auth_now = _read_authority_stamp_version(
        database, wal_stamp=wal_now, scope=scope
    )
    return auth_now is not None and auth_now == auth_before


class MemoryVectorIndex:
    """Publish only complete vectors for current authorized memory revisions."""

    def __init__(self, context, vectors, *, configuration=None, clock=time.time):
        self.context, self.vectors = context, vectors
        self.authority = context.companion
        self.database = self.authority.database
        self._clock = clock
        configuration = (
            configuration
            if configuration is not None
            else getattr(context, "companion_configuration", None)
        )
        if configuration is None:
            configuration = {}
        if not isinstance(configuration, Mapping) or not isinstance(
            configuration.get("memory", {}), Mapping
        ):
            raise ValueError("Original memory configuration is unavailable")
        configuration = configuration.get("memory", {})
        advanced = configuration.get("retrieval_advanced", {})
        if not isinstance(advanced, Mapping):
            raise ValueError("Original embedding feature configuration is invalid")
        concurrency = advanced.get("embedding_background_concurrency", 2)
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError("Invalid configured embedding background concurrency")
        self._slots = asyncio.Semaphore(concurrency)
        self._tasks, self._closing = set(), None
        self._recovery_lock = asyncio.Lock()
        self._closed, self._recovered = False, False
        self._backfills, self._last_backfill = {}, OrderedDict()
        self._vector_values_cache = OrderedDict()
        self._vector_cache_bytes = 0
        self._text_hash_cache = OrderedDict()
        self._text_hash_cache_bytes = 0
        self._retry_state: dict[tuple[str, str], dict] = {}
        self._retained_vector_lookup = lru_cache(maxsize=1)(
            parse_retained_vector_lookup
        )

    def _record_retryable_failure(
        self, domain: str, job_id: str, *, now: float | None = None
    ) -> None:
        ts = self._clock() if now is None else now
        key = (domain, job_id)
        entry = self._retry_state.get(key)
        if entry is None:
            self._retry_state[key] = {
                "retries_used": 0,
                "next_retry_at": ts + _VECTOR_RETRY_BACKOFF_SECONDS[0],
                "exhausted": False,
            }
            return
        used = int(entry.get("retries_used", 0))
        if used >= MAX_VECTOR_AUTO_RETRIES:
            entry["next_retry_at"] = None
            entry["exhausted"] = True
            return
        backoff = _VECTOR_RETRY_BACKOFF_SECONDS[
            min(used, len(_VECTOR_RETRY_BACKOFF_SECONDS) - 1)
        ]
        entry["next_retry_at"] = ts + backoff
        entry["exhausted"] = False

    def _can_auto_retry(
        self, domain: str, job_id: str, *, now: float | None = None
    ) -> bool:
        ts = self._clock() if now is None else now
        entry = self._retry_state.get((domain, job_id))
        if entry is None or entry.get("exhausted"):
            return False
        if int(entry.get("retries_used", 0)) >= MAX_VECTOR_AUTO_RETRIES:
            entry["next_retry_at"] = None
            entry["exhausted"] = True
            return False
        next_at = entry.get("next_retry_at")
        return next_at is not None and ts >= float(next_at)

    def _consume_auto_retry(self, domain: str, job_id: str) -> None:
        entry = self._retry_state.get((domain, job_id))
        if entry is not None:
            entry["retries_used"] = int(entry.get("retries_used", 0)) + 1
            entry["next_retry_at"] = None

    def reset_retry_state(self, domain: str, job_id: str) -> None:
        """Clear bounded retry counters after an explicit operator reset."""
        self._retry_state.pop((domain, job_id), None)

    def retry_exhausted(self, domain: str, job_id: str) -> bool:
        """Return True when automatic retries are exhausted for this vector job."""
        entry = self._retry_state.get((domain, job_id))
        return bool(entry and entry.get("exhausted"))

    async def _records(
        self, session, event, kind, *, entry_id=None, all_records_out=None
    ):
        """Read the exact category domain and currently authorized canonical rows.

        Args:
            session: Original index consumer transaction.
            event: Actual account/persona and input owning this work.
            kind: Trusted memory or note category, never a model-selected scope.
            entry_id: Optional exact identity to avoid scanning for one revision.
            all_records_out: Optional list populated with the complete authorized
                ``memory`` rows (including ``LOCAL_CONTINUITY_TYPES``) before
                filtering out non-embedded continuity rows.

        Returns:
            Domain and the original head/revision/payload/source record tuples.
            Note bodies remain in their existing revisions, without a second store.
        """
        if kind == "memory":
            domain = self.authority.domain(event)
            records = await self.authority._authorized_records(
                session, event, "memory", entry_id=entry_id
            )
            if all_records_out is not None:
                all_records_out.extend(records)
            return domain, [
                row
                for row in records
                if row[2].get("memory_type") not in LOCAL_CONTINUITY_TYPES
            ]
        if kind != "note":
            raise ValueError("Unknown native vector record category")
        notes = getattr(self.context, "companion_notes", None)
        if (
            notes is None
            or getattr(self.context, "companion_vectors", None) is not self.vectors
            or not notes.current(event)
        ):
            return None, []
        domain = notes.domain(event)
        return domain, await notes.records(session, event, entry_id=entry_id)

    def _effective_embedding_max_chars(self) -> int:
        configuration = getattr(self.context, "companion_configuration", {}).get(
            "memory", {}
        )
        advanced = configuration.get("retrieval_advanced", {})
        if not isinstance(advanced, Mapping):
            raise ValueError("Invalid original embedding feature configuration")
        maximum = advanced.get("embedding_max_text_chars", 1200)
        if type(maximum) is not int or maximum < 1:
            raise ValueError("Invalid configured embedding text length")
        return max(200, maximum)

    def _embedding_text(self, payload, kind="memory"):
        """Use one exact feature representation for admission, publication and reads.

        Args:
            payload: Canonical complete memory interpretation, not the source itself.

        Returns:
            Deterministic embedding input under the original configured character cap;
            canonical memory text and its citations remain complete in the host store.

        Raises:
            ValueError: The original feature configuration is invalid.
        """
        effective_max = self._effective_embedding_max_chars()
        return json.dumps(
            {key: payload[key] for key in ("title", "content")}
            if kind == "note"
            else memory_projection(payload),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )[:effective_max]

    def _valid_complete_values(
        self, job: CompanionVectorJob, *, dim: int = 0
    ) -> tuple[float, ...] | None:
        """Validate durable complete vector payload, finite values, dimension and hash.

        Args:
            job: Candidate persisted vector job row.
            dim: Expected provider embedding dimension, or 0 when unconstrained.

        Returns:
            Immutable float vector tuple when complete and intact, otherwise None.
        """
        if job.state != "complete":
            return None
        expected_identity = hashlib.sha256(
            json.dumps(
                [
                    job.memory_id,
                    job.memory_revision,
                    job.configuration_hash,
                    job.text_hash,
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if job.identity != expected_identity:
            return None
        values = decode_vector(job.values)
        if (
            values is None
            or (dim and len(values) != dim)
            or getattr(job, "dimension", None) not in (None, len(values))
        ):
            return None
        return values

    async def recover(self):
        """Mark pre-owner requested outcomes unknown without replaying any request."""
        async with self._recovery_lock:
            if self._recovered:
                return
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                await session.execute(
                    update(CompanionVectorJob)
                    .where(CompanionVectorJob.state == "requested")
                    .values(state="unknown", updated_at=time.time())
                )
                await session.commit()
            self._recovered = True

    def schedule(self, event, identifiers, *, kind="memory"):
        """Schedule actual committed IDs after public response without a new daemon.

        Args:
            event: Original account/window/persona used for current source checks.
            identifiers: Actual committed memory IDs, never a copied private database.
            kind: Original state category owned by this actual background consumer.

        Returns:
            Owned background task, drained by the original plugin lifecycle.

        Raises:
            RuntimeError: This owner has closed.
        """
        if self._closed:
            raise RuntimeError("Memory vector index is closed")
        if not capability_enabled(
            getattr(self.context, "companion_configuration", {}), "memory"
        ):
            return None
        task = asyncio.create_task(self.index(event, identifiers, kind=kind))
        self._tasks.add(task)

        def finished(result):
            self._tasks.discard(result)
            if not result.cancelled() and result.exception() is not None:
                logger.warning(
                    "Background memory index unavailable (%s)",
                    type(result.exception()).__name__,
                )

        task.add_done_callback(finished)
        return task

    def schedule_backfill(self, event):
        """Schedule one configured local scan after a real main reply completes.

        Args:
            event: Actual host persona/account/window; never a global synthetic user.

        Returns:
            The existing or new lifecycle-owned task, or None when disabled/throttled.

        Raises:
            ValueError: Original background settings are invalid.
            RuntimeError: The lifecycle owner is closed.
        """
        if self._closed:
            raise RuntimeError("Memory vector index is closed")
        configuration = getattr(self.context, "companion_configuration", {}).get(
            "memory", {}
        )
        if not configured_flag(
            configuration, "retrieval_advanced", "embedding_backfill_enabled"
        ):
            return None
        advanced = configuration.get("retrieval_advanced", {})
        batch = advanced.get("embedding_backfill_batch_size", 50)
        interval = advanced.get("embedding_backfill_interval_seconds", 300)
        if (
            type(batch) is not int
            or not 1 <= batch <= 200
            or type(interval) not in {int, float}
            or not math.isfinite(interval)
            or interval < 0
        ):
            raise ValueError("Invalid configured embedding backfill limits")
        route = self.vectors._route("embedding")
        if route is None:
            return None
        key = (self.authority.domain(event), route[1], id(route[0]))
        pending = self._backfills.get(key)
        if pending is not None and not pending.done():
            return pending
        now = time.monotonic()
        previous = self._last_backfill.get(key)
        if previous is not None and now - previous < interval:
            return None
        self._last_backfill[key] = now
        self._last_backfill.move_to_end(key)
        while len(self._last_backfill) > 256:
            self._last_backfill.popitem(last=False)
        task = asyncio.create_task(self._backfill(event, batch, route))
        self._backfills[key] = task
        self._tasks.add(task)

        def finished(result):
            self._tasks.discard(result)
            if self._backfills.get(key) is result:
                self._backfills.pop(key, None)
            if not result.cancelled() and result.exception() is not None:
                logger.warning(
                    "Memory index backfill unavailable (%s)",
                    type(result.exception()).__name__,
                )

        task.add_done_callback(finished)
        return task

    async def _backfill(self, event, batch, route):
        """Select only missing current authorized intents, including no uncertain retries.

        Args:
            event: Original scoped completion event.
            batch: Current configured per-scan maximum.
            route: Provider/configuration snapshot admitted by the scheduler.

        Returns:
            Results from the existing index writer, never a second embedding loop.
        """
        await self.recover()
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            configuration = getattr(self.context, "companion_configuration", {}).get(
                "memory", {}
            )
            if not await memory_scope_enabled(session, event, configuration, "recall"):
                return []
            self.authority.sources.share_source_validation_rows(session)
            records = await self.authority._authorized_records(session, event, "memory")
            candidates = [("memory", row) for row in records]
            domains = {self.authority.domain(event)}
            note_domain, notes = await self._records(session, event, "note")
            if note_domain is not None:
                domains.add(note_domain)
                candidates.extend(("note", row) for row in notes)
            wanted = {}
            for kind, (head, _record, payload, _refs) in candidates:
                # Migration must never trigger paid bulk regeneration.
                if kind == "memory" and payload.get("_legacy_import"):
                    continue
                digest = hashlib.sha256(
                    self._embedding_text(payload, kind).encode()
                ).hexdigest()
                wanted[(head.domain, head.entry_id, head.revision, digest)] = kind
            if not wanted:
                return []
            dim = route[0].get_dim() or 0
            now = self._clock()
            statement = select(CompanionVectorJob).where(
                CompanionVectorJob.configuration_hash == route[1],
                CompanionVectorJob.domain.in_(domains),
                CompanionVectorJob.state.in_(("complete", "requested", "unknown")),
            )
            # Keep the query below SQLite's legacy host parameter ceiling.
            if len(wanted) <= 220:
                statement = statement.where(
                    tuple_(
                        CompanionVectorJob.domain,
                        CompanionVectorJob.memory_id,
                        CompanionVectorJob.memory_revision,
                        CompanionVectorJob.text_hash,
                    ).in_(list(wanted))
                )
            async for job in _job_pages(
                session,
                statement.order_by(
                    CompanionVectorJob.domain, CompanionVectorJob.identity
                ),
            ):
                key = (job.domain, job.memory_id, job.memory_revision, job.text_hash)
                if key in wanted and (
                    job.state == "requested"
                    or (
                        job.state == "unknown"
                        and not self._can_auto_retry(job.domain, job.identity, now=now)
                    )
                    or self._current_values(job.domain, job, dim) is not None
                ):
                    del wanted[key]
                if not wanted:
                    break
            missing = [(kind, key[1]) for key, kind in wanted.items()][:batch]
        current = self.vectors._route("embedding")
        if current is None or current[0] is not route[0] or current[1] != route[1]:
            return []
        if all(kind == "memory" for kind, _identity in missing):
            return await self.index(
                event, [identity for _kind, identity in missing], backfill=True
            )
        results = await asyncio.gather(
            *(
                self.index(event, [identity], backfill=True, kind=kind)
                for kind, identity in missing
            )
        )
        return [result for group in results for result in group]

    async def index(self, event, identifiers, *, backfill=False, kind="memory"):
        """Index each current source-bound revision at most once for this configuration.

        Args:
            event: Actual account/window/persona, not supplied by model arguments.
            identifiers: Current actual memory identities.
            backfill: Recheck the configured missing-index switch at each admission.
            kind: Trusted original memory or bot-self note category.

        Returns:
            Per-ID technical outcomes, never claims about semantic truth.

        Raises:
            ValueError: The request has an invalid identity shape.
            RuntimeError: This owner has closed.
        """
        if self._closed:
            raise RuntimeError("Memory vector index is closed")
        if (
            kind not in {"memory", "note"}
            or not isinstance(identifiers, (list, tuple))
            or any(not isinstance(item, str) or not item for item in identifiers)
        ):
            raise ValueError("Invalid memory index identities")
        owner = asyncio.current_task()
        self._tasks.add(owner)
        try:
            await self.recover()
            return await asyncio.gather(
                *(
                    self._index_one(event, identity, backfill=backfill, kind=kind)
                    for identity in dict.fromkeys(identifiers)
                )
            )
        finally:
            self._tasks.discard(owner)

    async def _index_one(self, event, identity, *, backfill=False, kind="memory"):
        """Keep one paid intent, request and publication in a bounded lifecycle.

        Args:
            event: Actual original scope and selected persona.
            identity: Exact committed memory ID.
            backfill: Respect disabling background fill while waiting for a slot.
            kind: Original record category with its own actual authorization/domain.

        Returns:
            Complete, existing, stale, unavailable or unknown technical outcome.
        """
        async with self._slots:
            if self._closed:
                return {"state": "unavailable"}
            route = self.vectors._route("embedding")
            if route is None:
                return {"state": "disabled"}
            provider, fingerprint, _timeout = route
            provider_id = str(provider.provider_config.get("id") or "")
            registry = get_rate_limit_registry()
            dim = provider.get_dim() or 0
            domain = self.authority.domain(event)
            prepared = (
                event.get_extra("_companion_prepared") if kind == "note" else None
            )
            note_owner = getattr(self.context, "companion_notes", None)
            # Single BEGIN IMMEDIATE tx avoids doubling pool checkouts,
            # memory_scope_enabled queries, and _records scans under backfill load.
            # (Large JSON value serialization remains outside the write lock below.)
            async with self.database.get_db() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                configuration = getattr(
                    self.context, "companion_configuration", {}
                ).get("memory", {})
                if backfill and not configured_flag(
                    configuration, "retrieval_advanced", "embedding_backfill_enabled"
                ):
                    return {"state": "disabled"}
                if kind == "memory" and not await memory_scope_enabled(
                    session, event, configuration, "recall"
                ):
                    return {"state": "disabled"}
                domain, records = await self._records(
                    session, event, kind, entry_id=identity
                )
                if not records:
                    return {"state": "unavailable"}
                head, _record, payload, _refs = records[0]
                if backfill and kind == "memory" and payload.get("_legacy_import"):
                    return {"state": "legacy_index_migration_pending"}
                content = self._embedding_text(payload, kind)
                content_hash = hashlib.sha256(content.encode()).hexdigest()
                memory_revision = head.revision
                job_id = hashlib.sha256(
                    json.dumps(
                        [identity, memory_revision, fingerprint, content_hash],
                        separators=(",", ":"),
                    ).encode()
                ).hexdigest()
                previous = await session.get(CompanionVectorJob, (domain, job_id))
                now = self._clock()
                if previous is not None:
                    if previous.state == "requested":
                        return {"state": previous.state}
                    if self._valid_complete_values(previous, dim=dim) is not None:
                        return {"state": "complete"}
                    if previous.state == "not_submitted":
                        self.reset_retry_state(domain, job_id)
                    elif previous.state == "unknown":
                        if not self._can_auto_retry(domain, job_id, now=now):
                            return {
                                "state": "unknown",
                                "retry_exhausted": (
                                    self.retry_exhausted(domain, job_id)
                                    or (domain, job_id) not in self._retry_state
                                ),
                            }
                        if provider_id and registry.is_cooling_down(provider_id):
                            return {
                                "state": "rate_limited",
                                "cooldown_remaining_s": registry.cooldown_remaining(
                                    provider_id
                                ),
                            }
                        self._consume_auto_retry(domain, job_id)
                if (
                    (previous is None or previous.state != "unknown")
                    and provider_id
                    and registry.is_cooling_down(provider_id)
                ):
                    return {
                        "state": "rate_limited",
                        "cooldown_remaining_s": registry.cooldown_remaining(
                            provider_id
                        ),
                    }
                if previous is not None:
                    previous.memory_id = identity
                    previous.memory_revision = memory_revision
                    previous.provider_id = str(provider.provider_config["id"])
                    previous.configuration_hash = fingerprint
                    previous.text_hash = content_hash
                    previous.state = "requested"
                    previous.values = None
                    previous.updated_at = now
                else:
                    session.add(
                        CompanionVectorJob(
                            domain=domain,
                            identity=job_id,
                            memory_id=identity,
                            memory_revision=memory_revision,
                            provider_id=str(provider.provider_config["id"]),
                            configuration_hash=fingerprint,
                            text_hash=content_hash,
                            state="requested",
                            created_at=now,
                            updated_at=now,
                        )
                    )
                await session.commit()
                self._evict_cached_job(domain, job_id)
            try:
                current = self.vectors._route("embedding")
                if (
                    current is None
                    or current[0] is not provider
                    or current[1] != fingerprint
                ):
                    raise ValueError(
                        "Embedding provider changed before index admission"
                    )
                if kind == "note":

                    async def authorized(*, settling=False):
                        current_route = self.vectors._route("embedding")
                        if (
                            current_route is None
                            or current_route[0] is not provider
                            or current_route[1] != fingerprint
                        ):
                            return False
                        if settling:
                            # Numeric completion is private technical evidence;
                            # available() always rechecks current note visibility.
                            return True
                        if (
                            self._closed
                            or getattr(self.context, "companion_vectors", None)
                            is not self.vectors
                            or getattr(self.context, "companion_notes", None)
                            is not note_owner
                            or not extends_preparation(
                                event.get_extra("_companion_prepared"), prepared
                            )
                        ):
                            return False
                        async with self.authority._feedback_transaction(
                            event, prepared, [], read_only=True
                        ):
                            pass
                        async with self.database.get_db() as current_session:
                            actual_domain, actual = await self._records(
                                current_session, event, kind, entry_id=identity
                            )
                            return (
                                actual_domain == domain
                                and bool(actual)
                                and actual[0][0].revision == memory_revision
                                and self._embedding_text(actual[0][2], kind) == content
                                and getattr(self.context, "companion_vectors", None)
                                is self.vectors
                                and getattr(self.context, "companion_notes", None)
                                is note_owner
                                and extends_preparation(
                                    event.get_extra("_companion_prepared"), prepared
                                )
                            )

                    value = await self.vectors.embedding_from(
                        event,
                        content,
                        resolve=lambda: self.vectors._route("embedding"),
                        authorize=authorized,
                        authorize_result=partial(authorized, settling=True),
                        purpose="note_embedding",
                    )
                else:
                    value = await self.vectors.query(event, content, durable=False)
                # Serialize validated embedding coordinates outside the write lock.
                serialized_values = (
                    json.dumps(value.values, separators=(",", ":"), allow_nan=False)
                    if value is not None and value.configuration_hash == fingerprint
                    else None
                )
                async with self.database.get_db() as session:
                    await session.execute(text("BEGIN IMMEDIATE"))
                    current = self.vectors._route("embedding")
                    _domain, records = await self._records(
                        session, event, kind, entry_id=identity
                    )
                    job = await session.get(CompanionVectorJob, (domain, job_id))
                    if job is None:
                        return {"state": "unknown"}
                    valid = (
                        not self._closed
                        and serialized_values is not None
                        and value is not None
                        and value.configuration_hash == fingerprint
                        and current is not None
                        and current[0] is provider
                        and current[1] == fingerprint
                        and bool(records)
                        and records[0][0].revision == memory_revision
                        and hashlib.sha256(
                            self._embedding_text(records[0][2], kind).encode()
                        ).hexdigest()
                        == content_hash
                    )
                    configuration = getattr(
                        self.context, "companion_configuration", {}
                    ).get("memory", {})
                    if kind == "memory":
                        valid = valid and await memory_scope_enabled(
                            session, event, configuration, "recall"
                        )
                    job.state = "complete" if valid else "stale"
                    job.values = serialized_values if valid else None
                    job.updated_at = self._clock()
                    await session.commit()
                    self._evict_cached_job(domain, job_id)
                    if valid:
                        self.reset_retry_state(domain, job_id)
                    return {"state": job.state}
            except BaseException as exc:
                rate_limited = not isinstance(
                    exc, asyncio.CancelledError
                ) and is_rate_limit_exception(exc)
                if rate_limited and provider_id:
                    registry.mark_rate_limited(provider_id, exc=exc)
                terminal_state = "not_submitted" if rate_limited else "unknown"

                async def _mark_outcome():
                    async with self.database.get_db() as session:
                        await session.execute(text("BEGIN IMMEDIATE"))
                        job = await session.get(CompanionVectorJob, (domain, job_id))
                        if job is not None and job.state == "requested":
                            job.state, job.updated_at = terminal_state, self._clock()
                            await session.commit()

                try:
                    await asyncio.shield(_mark_outcome())
                except Exception as cleanup_exc:
                    logger.warning(
                        "Memory embedding %s-state cleanup failed (%s)",
                        terminal_state,
                        type(cleanup_exc).__name__,
                    )
                if isinstance(exc, asyncio.CancelledError):
                    raise
                if rate_limited:
                    logger.warning(
                        "Memory embedding deferred by provider 429 (%s)",
                        type(exc).__name__,
                    )
                    return {"state": "rate_limited"}
                self._record_retryable_failure(domain, job_id)
                logger.warning(
                    "Memory embedding outcome unknown (%s)", type(exc).__name__
                )
                return {"state": "unknown"}

    def _evict_cached_job(self, domain: str, job_id: str) -> None:
        """Drop any cached decoded vectors belonging to ``(domain, job_id)``."""
        cache = self._vector_values_cache
        stale_keys = [
            key for key in cache if key[0] == domain and key[1] == job_id
        ]
        for key in stale_keys:
            entry = cache.pop(key, None)
            if entry is not None:
                self._vector_cache_bytes -= entry[2]

    def _current_values(
        self,
        domain,
        job,
        dim,
        *,
        allow_evict: bool = True,
        _raw_digest: bytes | None = None,
        _raw_bytes_len: int | None = None,
    ):
        """Reuse immutable decoded values only while the serialized row matches."""
        if job.state != "complete":
            return None
        key = (
            domain,
            job.identity,
            job.memory_id,
            job.memory_revision,
            job.text_hash,
            job.configuration_hash,
            job.updated_at,
            dim,
        )
        cache = self._vector_values_cache
        if _raw_digest is not None and _raw_bytes_len is not None:
            raw_digest = _raw_digest
            raw_bytes_len = _raw_bytes_len
        else:
            raw_bytes = (
                job.values.encode("utf-8")
                if isinstance(job.values, str)
                else bytes(job.values)
                if isinstance(job.values, (bytes, bytearray, memoryview))
                else None
            )
            raw_bytes_len = len(raw_bytes) if raw_bytes is not None else 0
            raw_digest = (
                hashlib.sha256(raw_bytes).digest() if raw_bytes is not None else None
            )
        hit = cache.get(key)
        if hit is not None:
            if (
                raw_digest is not None
                and hit[0] == raw_digest
                and (len(hit) < 4 or hit[3] == raw_bytes_len)
                and getattr(job, "dimension", None) in (None, len(hit[1]))
            ):
                cache.move_to_end(key)
                return hit[1]
            # A rebuild or correction may preserve the job timestamp.
            self._vector_cache_bytes -= hit[2]
            del cache[key]
        values = self._valid_complete_values(job, dim=dim)
        if values is None or self._closed or raw_digest is None:
            return values
        # Store only a 32-byte SHA-256 digest instead of the full raw JSON string
        # (~88 KiB per 4096-dim row), cutting cache memory by ~40% while keeping
        # exact mutation detection. Eviction never drops a current candidate.
        size = 512 + len(raw_digest) + 32 * len(values)
        limit = 64 * 1024 * 1024
        if size <= limit:
            if not allow_evict and (
                self._vector_cache_bytes + size > limit or len(cache) >= 4096
            ):
                return values
            cache[key] = (raw_digest, values, size, raw_bytes_len)
            self._vector_cache_bytes += size
            while self._vector_cache_bytes > limit or len(cache) > 4096:
                _, (_, _, old_size, *_) = cache.popitem(last=False)
                self._vector_cache_bytes -= old_size
        return values

    async def _available_in_session(
        self,
        session,
        event,
        *,
        kind="memory",
        native_entry_id=None,
        route=None,
        candidates=None,
        timing=None,
        capture_records=None,
    ):
        """Read authorized complete vectors inside an already-open read transaction."""
        note_owner = (
            getattr(self.context, "companion_notes", None) if kind == "note" else None
        )
        if route is None:
            route = self.vectors._route("embedding")
        if route is None:
            return []
        provider, fingerprint, _timeout = route
        dim = provider.get_dim() or 0
        configuration = (
            getattr(self.context, "companion_configuration", {})
            .get("memory", {})
            .get("retrieval_advanced", {})
        )
        maximum = configuration.get("embedding_candidate_limit", 1200)
        if type(maximum) is not int or maximum < 1:
            raise ValueError("Invalid configured vector candidate limit")
        memory_configuration = getattr(
            self.context, "companion_configuration", {}
        ).get("memory", {})
        if kind == "memory" and not await memory_scope_enabled(
            session, event, memory_configuration, "recall"
        ):
            return []
        if native_entry_id is not None:
            if kind not in ("memory", "note") or (
                kind == "note" and (not note_owner or not note_owner.current(event))
            ):
                return []
            # At most one complete vector can match each current head:
            # the validated job identity includes its exact revision and text.
            upper_bound = await session.scalar(
                select(func.count())
                .select_from(CompanionHead)
                .where(
                    CompanionHead.domain
                    == (
                        self.authority.domain(event)
                        if kind == "memory"
                        else note_owner.domain(event)
                    ),
                    CompanionHead.kind == kind,
                    CompanionHead.allowed,
                )
            )
            if upper_bound > maximum:
                return []
        full_memory_rows: list | None = (
            []
            if (
                capture_records is not None
                and kind == "memory"
                and native_entry_id is None
                and candidates is None
            )
            else None
        )
        domain, rows = await self._records(
            session,
            event,
            kind,
            entry_id=native_entry_id,
            all_records_out=full_memory_rows,
        )
        if domain is None:
            return []
        records = {
            head.entry_id: (head.revision, payload)
            for head, _record, payload, _refs in rows
            if candidates is None or (head.entry_id, head.revision) in candidates
        }
        raw_payloads = {
            head.entry_id: (head.revision, getattr(_record, "payload", None))
            for head, _record, _payload, _refs in rows
            if candidates is None or (head.entry_id, head.revision) in candidates
        }
        tx_hashes = {}
        effective_max_chars = (
            self._effective_embedding_max_chars() if records else 0
        )
        use_octet_length = bool(_SQLITE_HAS_OCTET_LENGTH)
        if records:
            # Scan lightweight metadata + octet_length(values) first so hot
            # cache hits never read overflow LOB pages from SQLite (>=3.43.0).
            # On older SQLite builds fall back to full values projection.
            values_col = (
                func.octet_length(CompanionVectorJob.values).label(
                    "_iris_values_bytes"
                )
                if use_octet_length
                else CompanionVectorJob.values
            )
            meta_statement = select(
                CompanionVectorJob.domain,
                CompanionVectorJob.identity,
                CompanionVectorJob.memory_id,
                CompanionVectorJob.memory_revision,
                CompanionVectorJob.provider_id,
                CompanionVectorJob.configuration_hash,
                CompanionVectorJob.text_hash,
                CompanionVectorJob.state,
                values_col,
                CompanionVectorJob.updated_at,
            ).where(
                CompanionVectorJob.domain == domain,
                CompanionVectorJob.configuration_hash == fingerprint,
                CompanionVectorJob.state == "complete",
            )
            if native_entry_id is not None:
                meta_statement = meta_statement.where(
                    CompanionVectorJob.memory_id == native_entry_id
                )
            if len(records) <= 400:
                meta_statement = meta_statement.where(
                    tuple_(
                        CompanionVectorJob.memory_id,
                        CompanionVectorJob.memory_revision,
                    ).in_([(key, item[0]) for key, item in records.items()])
                )
            elif kind == "memory":
                meta_statement = meta_statement.join(
                    CompanionHead,
                    (CompanionHead.domain == CompanionVectorJob.domain)
                    & (CompanionHead.kind == "memory")
                    & (CompanionHead.entry_id == CompanionVectorJob.memory_id)
                    & (CompanionHead.revision == CompanionVectorJob.memory_revision)
                    & CompanionHead.allowed,
                )
        found = []
        cache_hits = 0
        cache_misses = 0
        raw_value_bytes = 0
        if records:
            # Preserve LRU order for most-recent entries; prevent scan thrashing
            # when working set exceeds the 64 MiB cache cap (e.g. 1200x4096).
            scan_evict = native_entry_id is not None or len(records) <= 256
            cache_ref = self._vector_values_cache

            def _expected_hash_for(meta):
                record = records.get(meta.memory_id)
                if record is None or record[0] != meta.memory_revision:
                    return None
                # Recreate the authorized projection. A repaired row or a new
                # feature limit can preserve the same entry ID and revision.
                hash_key = (meta.memory_id, meta.memory_revision)
                expected_hash = tx_hashes.get(hash_key)
                if expected_hash is None:
                    raw_entry = raw_payloads.get(meta.memory_id)
                    raw_payload_str = (
                        raw_entry[1]
                        if raw_entry is not None
                        and raw_entry[0] == meta.memory_revision
                        and isinstance(raw_entry[1], str)
                        else None
                    )
                    cache_key = (
                        domain,
                        kind,
                        meta.memory_id,
                        meta.memory_revision,
                        effective_max_chars,
                    )
                    if raw_payload_str is not None:
                        hit = self._text_hash_cache.get(cache_key)
                        if hit is not None and hit[0] == raw_payload_str:
                            self._text_hash_cache.move_to_end(cache_key)
                            expected_hash = hit[1]
                    if expected_hash is None:
                        expected_hash = hashlib.sha256(
                            self._embedding_text(record[1], kind).encode()
                        ).hexdigest()
                        if raw_payload_str is not None:
                            entry_size = (
                                len(raw_payload_str.encode("utf-8"))
                                + len(expected_hash)
                                + 64
                            )
                            if entry_size <= _TEXT_HASH_CACHE_MAX_BYTES:
                                old = self._text_hash_cache.pop(cache_key, None)
                                if old is not None:
                                    self._text_hash_cache_bytes -= old[2]
                                self._text_hash_cache[cache_key] = (
                                    raw_payload_str,
                                    expected_hash,
                                    entry_size,
                                )
                                self._text_hash_cache_bytes += entry_size
                                while (
                                    len(self._text_hash_cache)
                                    > _TEXT_HASH_CACHE_MAX_ENTRIES
                                    or self._text_hash_cache_bytes
                                    > _TEXT_HASH_CACHE_MAX_BYTES
                                ):
                                    _, evicted = self._text_hash_cache.popitem(
                                        last=False
                                    )
                                    self._text_hash_cache_bytes -= evicted[2]
                    tx_hashes[hash_key] = expected_hash
                return expected_hash

            def _make_item(meta, values):
                return {
                    "memory_id": meta.memory_id,
                    "memory_revision": meta.memory_revision,
                    "provider_id": meta.provider_id,
                    "configuration_hash": meta.configuration_hash,
                    "text_hash": meta.text_hash,
                    "values": values,
                }

            pending: list[tuple[object, object | None]] = []
            pending_misses: list[tuple[int, object]] = []

            async def _flush_pending():
                nonlocal cache_misses, raw_value_bytes
                if pending_misses:
                    miss_ids = [meta.identity for _, meta in pending_misses]
                    fetched_rows = (
                        (
                            await session.execute(
                                select(CompanionVectorJob).where(
                                    CompanionVectorJob.domain == domain,
                                    CompanionVectorJob.identity.in_(miss_ids),
                                    CompanionVectorJob.configuration_hash
                                    == fingerprint,
                                    CompanionVectorJob.state == "complete",
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    by_id = {job.identity: job for job in fetched_rows}
                    for slot_idx, meta in pending_misses:
                        cache_misses += 1
                        job = by_id.get(meta.identity)
                        if job is None:
                            continue
                        if timing is not None:
                            if isinstance(job.values, str):
                                raw_value_bytes += len(job.values.encode("utf-8"))
                            elif isinstance(job.values, (bytes, bytearray, memoryview)):
                                raw_value_bytes += len(job.values)
                        values = self._current_values(
                            domain, job, dim, allow_evict=scan_evict
                        )
                        if values is not None:
                            pending[slot_idx] = (job, values)
                    pending_misses.clear()
                for meta_or_job, values in pending:
                    if values is not None:
                        found.append(_make_item(meta_or_job, values))
                        if len(found) == maximum:
                            break
                pending.clear()

            async for meta in _job_meta_pages_keyset(
                session,
                meta_statement,
                max_items=maximum,
                include_values=not use_octet_length,
            ):
                expected_hash = _expected_hash_for(meta)
                if expected_hash is None or expected_hash != meta.text_hash:
                    continue
                hit_key = (
                    domain,
                    meta.identity,
                    meta.memory_id,
                    meta.memory_revision,
                    meta.text_hash,
                    meta.configuration_hash,
                    meta.updated_at,
                    dim,
                )
                hit_entry = cache_ref.get(hit_key)
                if not use_octet_length:
                    if (
                        not isinstance(meta.values, (str, bytes, bytearray, memoryview))
                        or not meta.values
                    ):
                        continue
                    meta_raw_bytes = (
                        meta.values.encode("utf-8")
                        if isinstance(meta.values, str)
                        else bytes(meta.values)
                    )
                    meta_raw_len = len(meta_raw_bytes)
                    meta_raw_digest = hashlib.sha256(meta_raw_bytes).digest()
                    if timing is not None:
                        raw_value_bytes += meta_raw_len
                    if (
                        hit_entry is not None
                        and hit_entry[0] == meta_raw_digest
                        and (len(hit_entry) < 4 or hit_entry[3] == meta_raw_len)
                    ):
                        cache_ref.move_to_end(hit_key)
                        cache_hits += 1
                        values = hit_entry[1]
                    else:
                        cache_misses += 1
                        values = self._current_values(
                            domain,
                            meta,
                            dim,
                            allow_evict=scan_evict,
                            _raw_digest=meta_raw_digest,
                            _raw_bytes_len=meta_raw_len,
                        )
                    if values is not None:
                        found.append(_make_item(meta, values))
                        if len(found) == maximum:
                            break
                    continue
                if meta.values_bytes is None or meta.values_bytes <= 0:
                    continue
                cached_byte_len = None
                if hit_entry is not None:
                    cached_byte_len = (
                        hit_entry[3]
                        if len(hit_entry) >= 4
                        else len(hit_entry[0].encode("utf-8"))
                        if isinstance(hit_entry[0], str)
                        else None
                    )
                if hit_entry is not None and cached_byte_len == meta.values_bytes:
                    cache_ref.move_to_end(hit_key)
                    cache_hits += 1
                    pending.append((meta, hit_entry[1]))
                else:
                    if hit_entry is not None:
                        # Byte length changed in place even if updated_at matched.
                        self._vector_cache_bytes -= hit_entry[2]
                        del cache_ref[hit_key]
                    pending_misses.append((len(pending), meta))
                    pending.append((meta, None))
                if (
                    len(pending_misses) >= _VECTOR_MISS_FETCH_BATCH
                    or len(found) + len(pending) >= maximum
                ):
                    await _flush_pending()
                    if len(found) == maximum:
                        break
            if pending and len(found) < maximum:
                await _flush_pending()
        if kind == "memory":
            indexed = {item["memory_id"] for item in found}
            legacy_unindexed = {
                identity: record
                for identity, record in records.items()
                if identity not in indexed
                and isinstance(record[1], Mapping)
                and record[1].get("_legacy_import")
            }
            if legacy_unindexed:
                # Reserve bounded capacity for retained legacy vectors so >=1200
                # native CompanionVectorJob rows cannot starve legacy vectors to zero.
                legacy_quota = (
                    max(1, maximum // 4)
                    if native_entry_id is None and maximum >= 2
                    else maximum
                )
                retained_limit = max(maximum - len(found), legacy_quota)
                retained = await retained_memory_vectors(
                    self,
                    session,
                    domain,
                    legacy_unindexed,
                    provider,
                    fingerprint,
                    retained_limit,
                )
                if retained:
                    if len(found) + len(retained) > maximum:
                        keep_native = max(0, maximum - len(retained))
                        found = found[:keep_native] + retained
                    else:
                        found = found + retained
        if timing is not None and getattr(timing, "enabled", False):
            try:
                timing.record_counter(f"vec_avail_{kind}_rows", len(found))
                if cache_hits:
                    timing.record_counter("vec_cache_hits", cache_hits)
                if cache_misses:
                    timing.record_counter("vec_cache_misses", cache_misses)
                if raw_value_bytes:
                    timing.record_counter("vec_raw_bytes", raw_value_bytes)
            except Exception:
                pass
        if (
            self._closed
            or self.vectors._closed
            or getattr(self.context, "companion_vectors", self.vectors)
            is not self.vectors
            or self.context.companion is not self.authority
            or (kind == "memory" and self.authority.domain(event) != domain)
        ):
            return []
        current_route = self.vectors._route("embedding")
        if (
            current_route is None
            or current_route[0] is not provider
            or current_route[1] != fingerprint
        ):
            return []
        if kind == "note" and (
            self._closed
            or getattr(self.context, "companion_vectors", None) is not self.vectors
            or getattr(self.context, "companion_notes", None) is not note_owner
            or not note_owner.current(event)
            or note_owner.domain(event) != domain
        ):
            return []
        if (
            capture_records is not None
            and native_entry_id is None
            and candidates is None
        ):
            captured = full_memory_rows if full_memory_rows is not None else rows
            capture_records[kind] = (domain, captured)
        return found

    async def available(self, event, *, kind="memory", native_entry_id=None, candidates=None):
        """Read only complete vectors matching current memory and source authority.

        Args:
            event: Actual original account/window/persona.
            kind: Trusted original memory or bot-self note category.
            native_entry_id: Optional exact memory to recheck, including a
                retained vector. Declines if the candidate limit could exclude it.
            candidates: Optional exact ``(memory_id, memory_revision)`` set to
                filter before transferring vector coordinate JSON blobs.

        Returns:
            Immutable numeric vector values with exact revision/configuration metadata.
            No query embedding is submitted by this local read.
        """
        if self._closed:
            raise RuntimeError("Memory vector index is closed")
        await self.recover()
        route = self.vectors._route("embedding")
        if route is None:
            return []
        from astrbot.core.utils.turn_timing import get_turn_timing

        timing = get_turn_timing(event)
        track = timing if timing is not None and timing.enabled else None
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            self.authority.sources.share_source_validation_rows(session)
            bind_call_memo = getattr(self.authority.sources, "_bind_call_memo", None)
            record_timing = getattr(
                self.authority.sources, "_record_source_graph_timing", None
            )
            memo_cm = (
                bind_call_memo(session, None)
                if callable(bind_call_memo)
                else nullcontext((None, False))
            )
            with memo_cm as (call_memo, own_memo):
                try:
                    return await self._available_in_session(
                        session,
                        event,
                        kind=kind,
                        native_entry_id=native_entry_id,
                        route=route,
                        candidates=candidates,
                        timing=track,
                    )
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

    async def available_many(
        self,
        event,
        kinds=("memory", "note"),
        *,
        candidates=None,
        capture_records=None,
    ):
        """Read multiple vector categories in one read transaction and snapshot."""
        if self._closed:
            raise RuntimeError("Memory vector index is closed")
        await self.recover()
        route = self.vectors._route("embedding")
        if route is None:
            return tuple([] for _ in kinds)
        from astrbot.core.utils.turn_timing import get_turn_timing

        timing = get_turn_timing(event)
        track = timing if timing is not None and timing.enabled else None
        results = []
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            self.authority.sources.share_source_validation_rows(session)
            bind_call_memo = getattr(self.authority.sources, "_bind_call_memo", None)
            record_timing = getattr(
                self.authority.sources, "_record_source_graph_timing", None
            )
            memo_cm = (
                bind_call_memo(session, None)
                if callable(bind_call_memo)
                else nullcontext((None, False))
            )
            with memo_cm as (call_memo, own_memo):
                try:
                    for kind in kinds:
                        results.append(
                            await self._available_in_session(
                                session,
                                event,
                                kind=kind,
                                route=route,
                                candidates=candidates,
                                timing=track,
                                capture_records=capture_records,
                            )
                        )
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
        return tuple(results)

    async def verify_scope_integrity(self, event, *, kind: str = "memory") -> dict:
        """Verify SQLite, FTS5 and scoped derived vector integrity without private text.

        Args:
            event: Actual authenticated account/window/persona scope.
            kind: Trusted original memory or bot-self note category.

        Returns:
            Aggregate integrity state and counts without exposing IDs or payloads.

        Raises:
            ValueError: Record category is invalid.
            RuntimeError: This lifecycle owner is closed.
        """
        if self._closed:
            raise RuntimeError("Memory vector index is closed")
        if kind not in {"memory", "note"}:
            raise ValueError("Unknown native vector record category")
        await self.recover()
        route = self.vectors._route("embedding")
        provider, fingerprint = (
            (route[0], route[1]) if route is not None else (None, None)
        )
        dim = (provider.get_dim() or 0) if provider is not None else 0
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN"))
            memory_configuration = getattr(
                self.context, "companion_configuration", {}
            ).get("memory", {})
            if kind == "memory" and not await memory_scope_enabled(
                session, event, memory_configuration, "recall"
            ):
                return {"state": "unavailable"}
            domain, rows = await self._records(session, event, kind)
            if domain is None:
                return {"state": "unavailable"}
            sqlite_ok, fts_ok = True, True
            try:
                quick_rows = (
                    (await session.execute(text("PRAGMA quick_check(1)")))
                    .scalars()
                    .all()
                )
                if quick_rows != ["ok"]:
                    if all(
                        isinstance(item, str) and item.lower().startswith("fts5:")
                        for item in quick_rows
                    ):
                        fts_ok = False
                        all_rows = (
                            (await session.execute(text("PRAGMA quick_check")))
                            .scalars()
                            .all()
                        )
                        sqlite_ok = bool(all_rows) and all(
                            isinstance(item, str)
                            and (item == "ok" or item.lower().startswith("fts5:"))
                            for item in all_rows
                        )
                    else:
                        sqlite_ok = False
            except (DatabaseError, OperationalError, SQLAlchemyError, sqlite3.Error):
                sqlite_ok = False
            if sqlite_ok:
                try:
                    fts_tables = (
                        (
                            await session.execute(
                                text(
                                    "SELECT name FROM sqlite_master "
                                    "WHERE type='table' AND sql LIKE '%USING fts5%'"
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                except (
                    DatabaseError,
                    OperationalError,
                    SQLAlchemyError,
                    sqlite3.Error,
                ):
                    sqlite_ok = False
                    fts_tables = []
                for table_name in fts_tables:
                    quoted = '"' + str(table_name).replace('"', '""') + '"'
                    try:
                        await session.execute(
                            text(
                                f"INSERT INTO {quoted}({quoted}) VALUES('integrity-check')"
                            )
                        )
                    except (
                        DatabaseError,
                        OperationalError,
                        SQLAlchemyError,
                        sqlite3.Error,
                    ):
                        fts_ok = False
            else:
                fts_ok = False
            native_canonical = {}
            legacy_records = {}
            all_canonical = {}
            for head, _record, payload, _refs in rows:
                digest = hashlib.sha256(
                    self._embedding_text(payload, kind).encode()
                ).hexdigest()
                sig = (head.revision, digest)
                all_canonical[head.entry_id] = sig
                if (
                    kind == "memory"
                    and isinstance(payload, Mapping)
                    and payload.get("_legacy_import")
                ):
                    legacy_records[head.entry_id] = (head.revision, payload)
                else:
                    native_canonical[head.entry_id] = sig
            stmt = select(CompanionVectorJob).where(CompanionVectorJob.domain == domain)
            if fingerprint is not None:
                stmt = stmt.where(CompanionVectorJob.configuration_hash == fingerprint)
            jobs = (await session.execute(stmt)).scalars().all()
            native_valid_ids = set()
            legacy_native_valid_ids = set()
            corrupted_count = 0
            orphan_complete_count = 0
            unknown_count = 0
            for job in jobs:
                if job.state == "unknown":
                    unknown_count += 1
                    continue
                if job.state != "complete":
                    continue
                if self._valid_complete_values(job, dim=dim) is None:
                    corrupted_count += 1
                    continue
                expected = all_canonical.get(job.memory_id)
                if (
                    expected is None
                    or job.memory_revision != expected[0]
                    or job.text_hash != expected[1]
                ):
                    orphan_complete_count += 1
                elif route is not None:
                    if job.memory_id in legacy_records:
                        legacy_native_valid_ids.add(job.memory_id)
                    else:
                        native_valid_ids.add(job.memory_id)
            legacy_retained_valid_ids = set()
            if kind == "memory" and route is not None and legacy_records:
                unindexed_legacy = {
                    identity: rec
                    for identity, rec in legacy_records.items()
                    if identity not in legacy_native_valid_ids
                }
                if unindexed_legacy:
                    retained = await retained_memory_vectors(
                        self,
                        session,
                        domain,
                        unindexed_legacy,
                        provider,
                        fingerprint,
                        len(unindexed_legacy),
                    )
                    legacy_retained_valid_ids = {
                        item["memory_id"] for item in retained
                    }
            native_canonical_count = len(native_canonical)
            native_valid_count = len(native_valid_ids) if route is not None else 0
            legacy_canonical_count = len(legacy_records)
            legacy_retained_valid_count = (
                len(legacy_retained_valid_ids) if route is not None else 0
            )
            canonical_count = native_canonical_count + legacy_canonical_count
            indexed_count = (
                native_valid_count
                + len(legacy_native_valid_ids)
                + legacy_retained_valid_count
                if route is not None
                else 0
            )
            missing_count = native_canonical_count - native_valid_count
            state = (
                "corrupted"
                if (not sqlite_ok or not fts_ok or corrupted_count > 0)
                else (
                    "mismatch"
                    if (missing_count > 0 or orphan_complete_count > 0)
                    else "healthy"
                )
            )
            return {
                "state": state,
                "sqlite_ok": sqlite_ok,
                "fts_ok": fts_ok,
                "canonical_count": canonical_count,
                "indexed_count": indexed_count,
                "missing_count": missing_count,
                "native_canonical": native_canonical_count,
                "native_valid": native_valid_count,
                "legacy_canonical": legacy_canonical_count,
                "legacy_retained_valid": legacy_retained_valid_count,
                "corrupted_count": corrupted_count,
                "orphan_complete_count": orphan_complete_count,
                "unknown_count": unknown_count,
            }

    async def rebuild_scope(
        self, event, *, kind: str = "memory", trigger_backfill: bool = False
    ) -> dict:
        """Rebuild derived FTS5 and invalidate broken vectors within the event scope.

        Args:
            event: Actual authenticated account/window/persona scope.
            kind: Trusted original memory or bot-self note category.
            trigger_backfill: Whether to schedule bounded background backfill after
                invalidating corrupted or stale derived vectors.

        Returns:
            Transactional rebuild outcome and refreshed scope integrity snapshot.

        Raises:
            ValueError: Record category is invalid.
            RuntimeError: This lifecycle owner is closed.
        """
        if self._closed:
            raise RuntimeError("Memory vector index is closed")
        if kind not in {"memory", "note"}:
            raise ValueError("Unknown native vector record category")
        await self.recover()
        route = self.vectors._route("embedding")
        provider, fingerprint = (
            (route[0], route[1]) if route is not None else (None, None)
        )
        dim = (provider.get_dim() or 0) if provider is not None else 0
        async with self.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            try:
                quick_rows = (
                    (await session.execute(text("PRAGMA quick_check(1)")))
                    .scalars()
                    .all()
                )
                if quick_rows != ["ok"]:
                    if not all(
                        isinstance(item, str) and item.lower().startswith("fts5:")
                        for item in quick_rows
                    ):
                        await session.rollback()
                        return {
                            "state": "failed",
                            "reason": "canonical_sqlite_corrupted",
                        }
                    all_rows = (
                        (await session.execute(text("PRAGMA quick_check")))
                        .scalars()
                        .all()
                    )
                    if not all_rows or not all(
                        isinstance(item, str)
                        and (item == "ok" or item.lower().startswith("fts5:"))
                        for item in all_rows
                    ):
                        await session.rollback()
                        return {
                            "state": "failed",
                            "reason": "canonical_sqlite_corrupted",
                        }
            except (DatabaseError, OperationalError, SQLAlchemyError, sqlite3.Error):
                await session.rollback()
                return {"state": "failed", "reason": "canonical_sqlite_corrupted"}
            memory_configuration = getattr(
                self.context, "companion_configuration", {}
            ).get("memory", {})
            if kind == "memory" and not await memory_scope_enabled(
                session, event, memory_configuration, "recall"
            ):
                await session.rollback()
                return {"state": "unavailable"}
            domain, rows = await self._records(session, event, kind)
            if domain is None:
                await session.rollback()
                return {"state": "unavailable"}
            try:
                fts_tables = (
                    (
                        await session.execute(
                            text(
                                "SELECT name FROM sqlite_master "
                                "WHERE type='table' AND sql LIKE '%USING fts5%'"
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            except (DatabaseError, OperationalError, SQLAlchemyError, sqlite3.Error):
                await session.rollback()
                return {"state": "failed", "reason": "canonical_sqlite_corrupted"}
            rebuilt_fts = False
            for table_name in fts_tables:
                quoted = '"' + str(table_name).replace('"', '""') + '"'
                try:
                    await session.execute(
                        text(
                            f"INSERT INTO {quoted}({quoted}) VALUES('integrity-check')"
                        )
                    )
                except (
                    DatabaseError,
                    OperationalError,
                    SQLAlchemyError,
                    sqlite3.Error,
                ):
                    try:
                        await session.execute(
                            text(f"INSERT INTO {quoted}({quoted}) VALUES('rebuild')")
                        )
                        await session.execute(
                            text(
                                f"INSERT INTO {quoted}({quoted}) VALUES('integrity-check')"
                            )
                        )
                        rebuilt_fts = True
                    except (
                        DatabaseError,
                        OperationalError,
                        SQLAlchemyError,
                        sqlite3.Error,
                    ):
                        await session.rollback()
                        return {"state": "failed", "reason": "fts_rebuild_failed"}
            if rebuilt_fts:
                try:
                    recheck = (
                        (await session.execute(text("PRAGMA quick_check(1)")))
                        .scalars()
                        .all()
                    )
                except (
                    DatabaseError,
                    OperationalError,
                    SQLAlchemyError,
                    sqlite3.Error,
                ):
                    recheck = []
                if recheck != ["ok"]:
                    await session.rollback()
                    return {"state": "failed", "reason": "fts_rebuild_failed"}
            canonical = {
                head.entry_id: (
                    head.revision,
                    hashlib.sha256(
                        self._embedding_text(payload, kind).encode()
                    ).hexdigest(),
                )
                for head, _record, payload, _refs in rows
            }
            jobs = (
                (
                    await session.execute(
                        select(CompanionVectorJob).where(
                            CompanionVectorJob.domain == domain
                        )
                    )
                )
                .scalars()
                .all()
            )
            invalidated_count = 0
            preserved_unknown_count = 0
            now = time.time()
            invalidated_jobs: list[tuple[str, str]] = []
            for job in jobs:
                if job.state in {"unknown", "requested"}:
                    preserved_unknown_count += 1
                    continue
                if job.state != "complete":
                    continue
                job_dim = (
                    dim
                    if (
                        fingerprint is not None
                        and job.configuration_hash == fingerprint
                    )
                    else 0
                )
                expected = canonical.get(job.memory_id)
                if (
                    self._valid_complete_values(job, dim=job_dim) is None
                    or expected is None
                    or job.memory_revision != expected[0]
                    or job.text_hash != expected[1]
                ):
                    job.state = "stale"
                    job.values = None
                    job.updated_at = now
                    invalidated_jobs.append((domain, job.identity))
                    invalidated_count += 1
            await session.commit()
            for inv_domain, inv_id in invalidated_jobs:
                self._evict_cached_job(inv_domain, inv_id)
        integrity = await self.verify_scope_integrity(event, kind=kind)
        if trigger_backfill and route is not None:
            self._last_backfill.pop(
                (self.authority.domain(event), route[1], id(route[0])), None
            )
            self.schedule_backfill(event)
        return {
            "state": "rebuilt",
            "invalidated_count": invalidated_count,
            "preserved_unknown_count": preserved_unknown_count,
            "integrity": integrity,
        }

    async def close(self):
        """Cancel owned indexing and finish durable unknown receipts before detaching."""
        if self._closing is None:
            self._closed = True
            self._retained_vector_lookup.cache_clear()
            self._vector_values_cache.clear()
            self._vector_cache_bytes = 0
            self._text_hash_cache.clear()
            self._text_hash_cache_bytes = 0
            tasks = tuple(self._tasks)
            for task in tasks:
                task.cancel()
            self._closing = asyncio.gather(*tasks, return_exceptions=True)
        cancelled = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                cancelled = True
        self._closing.result()
        self._tasks.clear()
        self._backfills.clear()
        self._last_backfill.clear()
        if cancelled:
            raise asyncio.CancelledError


async def _job_meta_pages_keyset(
    session, statement, *, max_items=None, include_values: bool = False
):
    """Keyset-paginated O(N) metadata scan without loading ``values`` LOBs.

    First page is capped at 32 rows so small candidate limits never materialize
    large result sets; subsequent pages scale up to 128 rows while preserving
    ``(updated_at DESC, rowid ASC)`` order with no cursor kept open across yields.
    Note: without a schema hash column, cache freshness relies on metadata
    columns, explicit in-process eviction on write, and ``octet_length(values)``
    (or direct ``values`` comparison when ``include_values=True`` on SQLite
    ``< 3.43.0``); an out-of-band raw SQL update that preserves both
    ``updated_at`` and exact byte length requires a schema-level content digest
    or explicit cache clear.
    """
    from types import SimpleNamespace

    rowid_col = literal_column("companion_vector_jobs.rowid")
    base = statement.add_columns(rowid_col.label("_iris_rowid")).order_by(
        CompanionVectorJob.updated_at.desc(),
        rowid_col,
    )
    last_ts = None
    last_rowid = None
    page_size = 32
    offset_fallback = None
    yielded_count = 0
    while True:
        if offset_fallback is not None:
            query = base.limit(page_size).offset(offset_fallback)
        elif last_ts is not None:
            query = base.where(
                (CompanionVectorJob.updated_at < last_ts)
                | (
                    (CompanionVectorJob.updated_at == last_ts)
                    & (rowid_col > last_rowid)
                )
            ).limit(page_size)
        else:
            query = base.limit(page_size)
        rows = (await session.execute(query)).all()
        for row in rows:
            (
                domain,
                identity,
                memory_id,
                memory_revision,
                provider_id,
                configuration_hash,
                text_hash,
                state,
                values_or_bytes,
                updated_at,
                rowid,
            ) = row
            yielded_count += 1
            yield SimpleNamespace(
                domain=domain,
                identity=identity,
                memory_id=memory_id,
                memory_revision=memory_revision,
                provider_id=provider_id,
                configuration_hash=configuration_hash,
                text_hash=text_hash,
                state=state,
                values_bytes=None if include_values else values_or_bytes,
                values=values_or_bytes if include_values else None,
                updated_at=updated_at,
            )
            if rowid is None or updated_at is None:
                if offset_fallback is None:
                    offset_fallback = yielded_count
            else:
                last_ts = updated_at
                last_rowid = rowid
        if len(rows) < page_size:
            return
        if offset_fallback is not None:
            offset_fallback = yielded_count
        elif max_items is None or max_items > 32:
            page_size = 128


async def _job_pages(session, statement):
    """Buffer bounded SQLite pages in the original read transaction.

    No cursor remains open across a consumer cancellation or early return.
    The ordering must include a unique tie breaker for equal timestamps.
    """
    offset = 0
    while True:
        jobs = (
            (await session.execute(statement.limit(32).offset(offset))).scalars().all()
        )
        for job in jobs:
            yield job
        if len(jobs) < 32:
            return
        offset += len(jobs)
