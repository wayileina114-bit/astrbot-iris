"""Local technical counts and authorized windows for the companion dashboard."""

import asyncio
import hashlib
import json
import sqlite3
import time
from collections import defaultdict

from sqlalchemy import func, literal, select, text, tuple_, union_all
from sqlalchemy.exc import DatabaseError, OperationalError, SQLAlchemyError

from astrbot.core.db.po import (
    CompanionHead,
    CompanionVectorJob,
    ExternalActionJob,
    ExternalVisualJob,
    HistorySummaryChunk,
    HistorySummaryPart,
    PlatformSession,
    SourceAudioJob,
    SourceHead,
)

from .vector_codec import decode_vector

_VALID_MESSAGE_TYPES = frozenset({"GroupMessage", "FriendMessage"})
_SAFE_REPAIRABLE_COMPUTE_NAMESPACES = frozenset(
    {
        "numeric_rerank",
        "numeric_embedding",
        "image_prompt_optimization",
        "qzone_generation",
    }
)
_UNKNOWN_MODELS = {
    "effect": ExternalActionJob,
    "vector": CompanionVectorJob,
    "visual": ExternalVisualJob,
    "audio": SourceAudioJob,
    "summary_part": HistorySummaryPart,
    "summary_chunk": HistorySummaryChunk,
}
_BLOCKING_SUMMARY_STATES = ("unknown", "blocked", "incomplete")
_BLOCKING_STATES_BY_FAMILY = {
    "summary_part": _BLOCKING_SUMMARY_STATES,
    "summary_chunk": _BLOCKING_SUMMARY_STATES,
}


def _chunked(items, size: int = 400):
    seq = list(items)
    for start in range(0, len(seq), size):
        yield seq[start : start + size]


def _job_key(family: str, job) -> str:
    if family == "effect":
        return job.job_id
    if family in {"summary_part", "summary_chunk"}:
        return job.part_id
    return job.identity


def action_review_revision(family: str, job, *, state: str | None = None) -> str:
    """Compute the review token for a job, or for its state before a legacy reset."""
    return hashlib.sha256(
        json.dumps(
            [
                family,
                _job_key(family, job),
                job.state if state is None else state,
                getattr(job, "updated_at", None),
                getattr(job, "claim_token", None),
            ]
        ).encode()
    ).hexdigest()


def is_safe_repairable_compute_job(family: str, job) -> bool:
    """Return whether an unknown or blocked job is eligible for a local reset."""
    state = getattr(job, "state", None)
    if family in {"summary_part", "summary_chunk"}:
        return (
            state in _BLOCKING_SUMMARY_STATES
            and getattr(job, "result", None) is None
        )
    if state != "unknown":
        return False
    if family == "effect":
        return getattr(job, "namespace", None) in _SAFE_REPAIRABLE_COMPUTE_NAMESPACES
    if family == "audio":
        # A file transcription may have been accepted before the task ID
        # reached us. Confirmed pre-submit failures already use not_submitted.
        if getattr(job, "provider_model", "").endswith("filetrans"):
            return False
        return (
            getattr(job, "task_id", None) is None
            and getattr(job, "audio_metadata", None) is None
            and getattr(job, "result", None) is None
        )
    if family == "visual":
        return getattr(job, "result", None) is None
    if family == "vector":
        return getattr(job, "values", None) is None
    return False


async def effect_source_head_state(session, job, *, heads=None) -> str:
    """Check exact effect-job source heads without reading any source payload."""
    try:
        domain = json.loads(job.domain)
        refs = json.loads(job.source_refs)
    except (TypeError, ValueError):
        return "unavailable"
    if refs == []:
        return "available"
    if (
        not isinstance(domain, list)
        or len(domain) != 6
        or not all(isinstance(part, str) and part for part in domain)
        or not isinstance(refs, list)
        or any(
            not isinstance(ref, list)
            or len(ref) != 2
            or not isinstance(ref[0], str)
            or not ref[0]
            or (ref[1] is not None and not isinstance(ref[1], str))
            for ref in refs
        )
    ):
        return "unavailable"
    scope = json.dumps(
        domain[:3] + domain[4:], ensure_ascii=False, separators=(",", ":")
    )
    heads = {} if heads is None else heads
    state = "available"
    for source_id, revision in refs:
        key = (scope, source_id)
        if key not in heads:
            heads[key] = await session.get(SourceHead, key)
        head = heads[key]
        if head is None or not head.allowed or head.revision != revision:
            return "withdrawn"
        if head.conflicted or not head.revision:
            state = "unavailable"
    return state


async def reset_unknown_compute_job(
    database,
    family: str,
    *,
    domain: str,
    job_id: str,
    expected_revision: str | None = None,
    summary_owner=None,
    vector_owner=None,
    reset_blocked_chunks: bool = True,
) -> dict:
    """Explicitly reset one unknown or blocked compute/summary job to not_submitted."""
    model = _UNKNOWN_MODELS.get(family)
    if model is None:
        raise ValueError(f"Unsupported job family: {family}")
    now = time.time()
    reset_chunk_ids: list[str] = []
    async with database.get_db() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        job = await session.get(model, (domain, job_id))
        if job is None:
            return {"state": "not_found", "family": family}
        if (
            expected_revision is not None
            and action_review_revision(family, job) != expected_revision
        ):
            return {"state": "stale", "family": family}
        if not is_safe_repairable_compute_job(family, job):
            return {"state": "not_repairable", "family": family}
        job.state = "not_submitted"
        job.updated_at = now
        if family == "summary_part" and reset_blocked_chunks and job.chunk_ids:
            try:
                chunk_ids = json.loads(job.chunk_ids)
            except (TypeError, ValueError):
                chunk_ids = []
            if isinstance(chunk_ids, list) and chunk_ids:
                for batch in _chunked(chunk_ids, 400):
                    chunks = (
                        (
                            await session.execute(
                                select(HistorySummaryChunk).where(
                                    HistorySummaryChunk.domain == domain,
                                    HistorySummaryChunk.part_id.in_(batch),
                                    HistorySummaryChunk.state.in_(
                                        _BLOCKING_SUMMARY_STATES
                                    ),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for chunk in chunks:
                        if is_safe_repairable_compute_job("summary_chunk", chunk):
                            chunk.state = "not_submitted"
                            chunk.updated_at = now
                            reset_chunk_ids.append(chunk.part_id)
        await session.commit()
    if family in {"summary_part", "summary_chunk"} and summary_owner is not None:
        reset_fn = getattr(summary_owner, "reset_retry_state", None)
        if callable(reset_fn):
            reset_fn(domain, job_id)
            for chunk_id in reset_chunk_ids:
                reset_fn(domain, chunk_id)
    elif family == "vector" and vector_owner is not None:
        reset_fn = getattr(vector_owner, "reset_retry_state", None)
        if callable(reset_fn):
            reset_fn(domain, job_id)
    return {
        "state": "reset",
        "family": family,
        "domain": domain,
        "job_id": job_id,
        "reset_chunks": len(reset_chunk_ids),
    }


def _parse_domain_window(domain: str, platform_id: str, account: str):
    """Extract (window, message_type, target_id, scope) from a Companion domain key."""
    try:
        parts = json.loads(domain)
    except (TypeError, ValueError):
        return None
    if not isinstance(parts, list) or len(parts) != 6:
        return None
    family, instance, bot, _persona, message_type, target_id = parts
    if (
        not isinstance(family, str)
        or not family.strip()
        or instance != platform_id
        or bot != account
        or message_type not in _VALID_MESSAGE_TYPES
        or not isinstance(target_id, str)
        or not target_id.strip()
    ):
        return None
    scope = json.dumps(
        [family, instance, bot, message_type, target_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"{platform_id}:{message_type}:{target_id}", message_type, target_id, scope


def _parse_scope_window(scope: str, platform_id: str, account: str):
    """Extract (window, message_type, target_id) from a SourceHead scope key."""
    try:
        parts = json.loads(scope)
    except (TypeError, ValueError):
        return None
    if not isinstance(parts, list) or len(parts) != 5:
        return None
    family, instance, bot, message_type, target_id = parts
    if (
        not isinstance(family, str)
        or not family.strip()
        or instance != platform_id
        or bot != account
        or message_type not in _VALID_MESSAGE_TYPES
        or not isinstance(target_id, str)
        or not target_id.strip()
    ):
        return None
    return f"{platform_id}:{message_type}:{target_id}", message_type, target_id


def _clean_display_name(value) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).strip()[:64]


def _window_label(message_type: str, target_id: str, display_name: str = "") -> str:
    prefix = "群聊" if message_type == "GroupMessage" else "私聊"
    if display_name and display_name != target_id:
        return f"{prefix} {display_name} ({target_id})"
    return f"{prefix} {target_id}"


async def list_authorized_windows(
    context,
    *,
    unknown_models=None,
    only_unknown: bool = False,
) -> list[dict]:
    """Enumerate authorized conversation windows with unknown-task counts."""
    models = unknown_models or _UNKNOWN_MODELS
    platform, account = await context.companion_configured_actions.resolve_account()
    platform_id = platform.meta().id
    database = context.sources.database

    windows: dict[str, dict] = {}
    session_names: dict[str, str] = {}

    async with database.get_db() as session:
        try:
            ps_rows = (
                await session.execute(
                    select(
                        PlatformSession.session_id,
                        PlatformSession.display_name,
                    ).where(PlatformSession.platform_id == platform_id)
                )
            ).all()
            for session_id, display_name in ps_rows:
                cleaned = _clean_display_name(display_name)
                if cleaned and isinstance(session_id, str):
                    session_names[session_id] = cleaned
        except Exception:
            pass

        reviewed_by_domain: dict[str, set[str]] = defaultdict(set)
        review_rows = (
            await session.execute(
                select(CompanionHead.domain, CompanionHead.entry_id).where(
                    CompanionHead.kind == "pc_action_review",
                    CompanionHead.allowed,
                )
            )
        ).all()
        for domain, entry_id in review_rows:
            reviewed_by_domain[domain].add(entry_id)

        allowed_sources: set[tuple[str, str]] = set()
        if not only_unknown:
            scope_rows = (
                (
                    await session.execute(
                        select(SourceHead.scope).where(SourceHead.allowed).distinct()
                    )
                )
                .scalars()
                .all()
            )
            for scope in scope_rows:
                parsed = _parse_scope_window(scope, platform_id, account)
                if parsed is None:
                    continue
                window, message_type, target_id = parsed
                windows.setdefault(
                    window,
                    {
                        "window": window,
                        "platform_id": platform_id,
                        "message_type": message_type,
                        "target_id": target_id,
                        "label": _window_label(
                            message_type,
                            target_id,
                            session_names.get(target_id, ""),
                        ),
                        "unknown_count": 0,
                        "unreviewed_count": 0,
                    },
                )

        pending_jobs: list[tuple[str, object, str, str, str, str]] = []
        needed_sources: set[tuple[str, str]] = set()
        for family, model in models.items():
            blocking_states = _BLOCKING_STATES_BY_FAMILY.get(family, ("unknown",))
            jobs = (
                await session.scalars(
                    select(model).where(model.state.in_(blocking_states))
                )
            ).all()
            for job in jobs:
                parsed = _parse_domain_window(job.domain, platform_id, account)
                if parsed is None:
                    continue
                window, message_type, target_id, scope_key = parsed
                pending_jobs.append(
                    (family, job, window, message_type, target_id, scope_key)
                )
                if family != "effect" and hasattr(job, "source_id") and job.source_id:
                    needed_sources.add((scope_key, job.source_id))

        if needed_sources:
            for batch in _chunked(needed_sources, 400):
                source_rows = (
                    await session.execute(
                        select(SourceHead.scope, SourceHead.source_id).where(
                            SourceHead.allowed,
                            tuple_(SourceHead.scope, SourceHead.source_id).in_(batch),
                        )
                    )
                ).all()
                for scope, source_id in source_rows:
                    allowed_sources.add((scope, source_id))

        effect_heads = {}
        for family, job, window, message_type, target_id, scope_key in pending_jobs:
            if family == "effect":
                source_state = await effect_source_head_state(
                    session, job, heads=effect_heads
                )
                if source_state != "available" and not (
                    source_state == "withdrawn"
                    and is_safe_repairable_compute_job(family, job)
                ):
                    continue
            elif hasattr(job, "source_id") and job.source_id:
                if (scope_key, job.source_id) not in allowed_sources:
                    continue
            entry = windows.setdefault(
                window,
                {
                    "window": window,
                    "platform_id": platform_id,
                    "message_type": message_type,
                    "target_id": target_id,
                    "label": _window_label(
                        message_type,
                        target_id,
                        session_names.get(target_id, ""),
                    ),
                    "unknown_count": 0,
                    "unreviewed_count": 0,
                },
            )
            entry["unknown_count"] += 1
            revision = action_review_revision(family, job)
            if revision not in reviewed_by_domain.get(job.domain, ()):
                entry["unreviewed_count"] += 1

    items = list(windows.values())
    if only_unknown:
        items = [item for item in items if item["unknown_count"] > 0]
    items.sort(
        key=lambda row: (
            -row["unreviewed_count"],
            -row["unknown_count"],
            0 if row["message_type"] == "FriendMessage" else 1,
            row["target_id"],
        )
    )
    return items


def _count_vectors(rows, checked):
    """Check complete vectors in bounded batches away from the host event loop."""
    valid = 0
    for raw in rows:
        if not isinstance(raw, str):
            if not isinstance(raw, (bytes, bytearray)):
                continue
            try:
                raw = raw.decode()
            except UnicodeError:
                continue
        # Cache only anonymous validation results, never the original coordinates.
        # Rehash each current payload even when the revision timestamp is unchanged.
        digest = hashlib.sha256(raw.encode()).digest()
        if digest in checked:
            valid += 1
            continue
        if decode_vector(raw, validate_only=True):
            valid += 1
            if len(checked) < 4096:
                checked.add(digest)
    return valid, len(rows) - valid


async def read_companion_status(
    database, *, health_check_ttl: float = 0.0, projection="full"
):
    """Keep the full operator snapshot by default. Summary never runs diagnostics."""
    if projection not in ("summary", "health", "full"):
        raise ValueError("Invalid status projection")
    result = (
        {
            "entries": {},
            "vector_jobs": {},
            "visual_jobs": {},
            "audio_jobs": {},
            "action_jobs": {},
            "summary_part_jobs": {},
            "summary_chunk_jobs": {},
            "source_records": {"available": 0, "withdrawn": 0, "conflicted": 0},
        }
        if projection != "health"
        else {}
    )
    async with database.get_db() as session:
        await session.execute(text("BEGIN"))
        if projection != "health":
            records = await session.execute(
                select(CompanionHead.kind, CompanionHead.allowed, func.count())
                .where(
                    CompanionHead.kind.not_in(
                        {"pc_self_heal_case", "pc_self_repair", "pc_action_review"}
                    ),
                    CompanionHead.domain != "__self_heal__",
                )
                .group_by(CompanionHead.kind, CompanionHead.allowed)
            )
            for kind, allowed, count in records:
                counts = result["entries"].setdefault(
                    kind, {"available": 0, "inactive": 0}
                )
                counts["available" if allowed else "inactive"] = count
            # Preserve independent grouping and conflict precedence in one trip.
            jobs = [
                select(literal(key), model.state, literal(None), func.count()).group_by(
                    model.state
                )
                for model, key in (
                    (CompanionVectorJob, "vector_jobs"),
                    (ExternalVisualJob, "visual_jobs"),
                    (SourceAudioJob, "audio_jobs"),
                    (ExternalActionJob, "action_jobs"),
                    (HistorySummaryPart, "summary_part_jobs"),
                    (HistorySummaryChunk, "summary_chunk_jobs"),
                )
            ]
            records = await session.execute(
                union_all(
                    *jobs,
                    select(
                        literal("source_records"),
                        SourceHead.allowed,
                        SourceHead.conflicted,
                        func.count(),
                    ).group_by(SourceHead.allowed, SourceHead.conflicted),
                )
            )
            for key, state, conflicted, count in records:
                if key == "source_records":
                    result[key][
                        "conflicted"
                        if conflicted
                        else "available"
                        if state
                        else "withdrawn"
                    ] += count
                else:
                    result[key][state] = count
        if projection == "summary":
            return result
        cached_health = getattr(database, "_companion_health_at", None)
        if (
            cached_health is not None
            and health_check_ttl > 0
            and time.monotonic() - cached_health < health_check_ttl
        ):
            sqlite_ok, fts_ok = True, True
        else:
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
            database._companion_health_at = (
                time.monotonic() if sqlite_ok and fts_ok else None
            )
        valid_vectors = corrupted_vectors = 0
        checked = (
            set(getattr(database, "_companion_valid_vectors", ()))
            if health_check_ttl
            else set()
        )
        if len(checked) >= 4096:
            checked.clear()
        stream = await session.stream_scalars(
            select(CompanionVectorJob.values)
            .where(CompanionVectorJob.state == "complete")
            .execution_options(yield_per=16)
        )
        try:
            async for rows in stream.partitions(16):
                valid, bad = await asyncio.to_thread(_count_vectors, rows, checked)
                valid_vectors += valid
                corrupted_vectors += bad
        finally:
            await stream.close()
        database._companion_valid_vectors = frozenset(checked)
        result["derived_index_health"] = {
            "state": (
                "healthy"
                if (sqlite_ok and fts_ok and corrupted_vectors == 0)
                else "corrupted"
            ),
            "sqlite_ok": sqlite_ok,
            "fts_ok": fts_ok,
            "valid_vectors": valid_vectors,
            "corrupted_vectors": corrupted_vectors,
        }
    return result
