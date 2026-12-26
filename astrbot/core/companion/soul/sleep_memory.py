"""Frozen memory digests and private REM dream cards."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, tzinfo
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .aesthetic_ledger import sanitize_tags
from .store import SoulStateStore
from .vitality_events import FACT_LABELS, LifeFact, VitalityEventStore, sanitize_label

logger = logging.getLogger(__name__)
DreamGenerator = Callable[[dict], Awaitable[str | Mapping | None]]
_DIGEST_MAX_CHARS = 600
_DREAM_DEDUPE_WINDOW_S = 30.0
_DREAM_REALITY_LEVEL = "dream"
_MAX_DREAM_SOURCE_MEMORY_IDS = 12
_CONTINUITY_ID_RE = re.compile(r"[\w.+-]+@[\w.-]+|@[\w.-]+|\b\d{5,}\b|\b[\da-f]{16,}\b|\b[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}\b", re.IGNORECASE)
_HAN = re.compile(r"[\u3400-\u9fff]")

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_TOKEN_RE = re.compile(r"(?i)\b(bearer\s+\S+|sk-[a-z0-9]{8,}|api[_-]?key\s*[:=]\s*\S+)")
_LOCAL_TZ = datetime.now().astimezone().tzinfo


def scope_domain_hash(domain: str | None) -> str:
    """Hash only scope identity, never message text (stable across turns)."""
    if not domain:
        return "life"
    return hashlib.sha256(str(domain).encode("utf-8")).hexdigest()[:24]


def _resolve_tz(tz: tzinfo | str | None) -> tzinfo | None:
    if isinstance(tz, tzinfo):
        return tz
    if isinstance(tz, str):
        name = tz.strip()
        if not name:
            return None
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            return None
    return None


def day_key(now_ts: float | None = None, *, tz: tzinfo | str | None = None) -> str:
    ts = time.time() if now_ts is None else now_ts
    resolved = _resolve_tz(tz)
    if resolved is not None:
        return datetime.fromtimestamp(ts, resolved).date().isoformat()
    return datetime.fromtimestamp(ts).astimezone().date().isoformat()


def _atmosphere_text(values: list[float]) -> str:
    if not values:
        return "quiet"
    average = sum(values) / len(values)
    return "warm" if average >= 0.65 else "reflective" if average < 0.40 else "open"


def scrub_digest(text: str) -> str:
    text = _TOKEN_RE.sub("[redacted]", _EMAIL_RE.sub("[email redacted]", str(text)))
    return " ".join(text.split())



def build_dream_context(
    memories, diary_excerpts, mood_state, *, desk_clues=(), prior_titles=(), max_chars=600,
) -> str:
    """Render one bounded context from a shared automatic/manual REM snapshot.

    Args:
        memories: Memory text or mappings with a summary, text, or content field.
        diary_excerpts: Recent diary excerpts in snapshot order.
        mood_state: Recorded Soul mood values.
        desk_clues: Recent note and music labels in snapshot order.
        prior_titles: Previously saved dream titles.
        max_chars: Maximum character count for the result.

    Returns:
        Formatted source material with stable ordering and per-section budgets.
    """
    mood = [
        f"{key}={value:.2f}"
        for key in ("warmth", "energy", "curiosity", "pout_level", "owner_fatigue_est")
        if type(value := (mood_state or {}).get(key)) in (int, float) and math.isfinite(value)
    ]
    lines = []
    for heading, values, budget in (
        ("近期记忆", memories, 190), ("日记摘录", diary_excerpts, 100),
        ("当前情绪", mood, 100), ("书桌线索", desk_clues, 108),
        ("近期梦卡标题", prior_titles, 68),
    ):
        labels = []
        for value in values or ():
            if isinstance(value, Mapping):
                value = value.get("summary") or value.get("text") or value.get("content")
            if isinstance(value, str) and (label := sanitize_label(scrub_digest(value), 100)):
                labels.append(label)
        if labels:
            lines.append(f"{heading}：{'；'.join(dict.fromkeys(labels))}"[:budget])
    return "\n".join(lines)[:max(0, max_chars)]


def _attach_dream_reality_meta(dream: Mapping | None) -> dict | None:
    """Attach explicit non-real dream metadata so dreams are never mistaken for real events."""
    if not isinstance(dream, Mapping):
        return None
    enriched = dict(dream)
    enriched["reality_level"] = _DREAM_REALITY_LEVEL
    enriched["is_dream"] = True
    return enriched


class SleepMemoryEngine:
    def __init__(
        self,
        store: SoulStateStore,
        *,
        validate_dreams=None,
        desk_authority=None,
        get_zone=None,
        tz: tzinfo | str | None = None,
    ):
        self.store = store
        self._validate_dreams = validate_dreams
        self._get_zone = get_zone
        self._desk_authority = desk_authority
        self._tz = tz
        self._dream_locks: dict[tuple[str, str, str], asyncio.Lock] = {}

    def _effective_tz(self, tz: tzinfo | str | None) -> tzinfo | str | None:
        """Prefer the explicit caller or engine zone, then the current service zone."""
        if tz is not None:
            return tz
        if self._tz is not None or self._get_zone is None:
            return self._tz
        return self._get_zone()

    def cycle_cached(self, digest: Mapping, now: float, *, tz: tzinfo | str | None = None) -> bool:
        """Check the daily cycle independently of digest availability.

        Args:
            digest: Previously authorized sleep digest with optional retry metadata.
            now: Current Unix time.
            tz: Optional local time zone override.

        Returns:
            Whether generation is settled or still backing off for this local day.
        """
        tz = self._effective_tz(tz)
        if day_key(digest["built_at"], tz=tz) != day_key(now, tz=tz):
            return False
        retry_at = digest.get("dream_retry_at")
        return retry_at is None or now < retry_at

    def _dream_lock(self, persona_id: str, domain_hash: str, today: str) -> asyncio.Lock:
        key = (persona_id, domain_hash, today)
        lock = self._dream_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._dream_locks[key] = lock
        return lock

    @staticmethod
    def _dream_id_prefix(persona_id: str, domain: str | None, digest: Mapping) -> str:
        domain_hash = digest["domain_hash"] if domain and domain != "life" else None
        return f"rem:{domain_hash}:" if domain_hash else f"{persona_id}:"

    @staticmethod
    def _derive_id_prefix(dream: Mapping) -> str:
        dream_id = str(dream.get("dream_id") or "")
        today = str(dream.get("day_key") or "")
        if today and today in dream_id:
            return dream_id.split(today, 1)[0]
        return f"{dream.get('persona_id') or ''}:"

    def _find_settled_dream_sync(
        self,
        conn: sqlite3.Connection,
        *,
        persona_id: str,
        id_prefix: str,
        today: str,
        source_memory_ids: list[str] | tuple[str, ...],
        now: float,
        same_day_any_time: bool = False,
    ) -> dict | None:
        """Locate an already-settled dream card for the same source/window to avoid duplicates.

        When ``same_day_any_time`` is True (automatic daily REM consolidation),
        any same-day card with the exact same ``(persona_id, id_prefix, day_key,
        source_memory_ids)`` settles onto the original card regardless of how
        many hours have elapsed, preventing an expired or already-shared dream
        root from resurrecting under a date-only fallback key.
        """
        try:
            if same_day_any_time:
                rows = conn.execute(
                    """SELECT * FROM dream_cards
                    WHERE persona_id=? AND day_key=? AND scope_tag='owner_private'
                      AND substr(dream_id, 1, ?) = ?
                    ORDER BY created_at ASC, dream_id ASC""",
                    (persona_id, today, len(id_prefix), id_prefix),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM dream_cards
                    WHERE persona_id=? AND day_key=? AND scope_tag='owner_private'
                      AND substr(dream_id, 1, ?) = ?
                      AND abs(created_at - ?) <= ?
                    ORDER BY created_at ASC, dream_id ASC""",
                    (
                        persona_id,
                        today,
                        len(id_prefix),
                        id_prefix,
                        now,
                        _DREAM_DEDUPE_WINDOW_S,
                    ),
                ).fetchall()
        except sqlite3.OperationalError:
            return None
        target_ids = list(source_memory_ids or ())
        for row in rows:
            decoded = self.store._decode([dict(row)])[0]
            if list(decoded.get("source_memory_ids") or ()) == target_ids:
                return _attach_dream_reality_meta(decoded)
        return None

    async def get_frozen_digest(self, *, persona_id: str, domain: str | None = None, viewer_scope: str = "owner_private", now_ts: float | None = None) -> dict | None:
        if viewer_scope not in {"owner_private", "public_life", "public_group"}:
            return None
        now = time.time() if now_ts is None else now_ts
        return await self.store.get_latest_sleep_digest(
            persona_id, scope_domain_hash(domain), viewer_scope=viewer_scope, now=now,
        )

    async def compile_memory_digest(
        self,
        *,
        persona_id: str,
        domain: str | None = None,
        records: list[Mapping],
        scope_tag: str | None = None,
        now_ts: float | None = None,
        tz: tzinfo | str | None = None,
    ) -> dict | None:
        now = time.time() if now_ts is None else now_ts
        effective_tz = self._effective_tz(tz)
        today = day_key(now, tz=effective_tz)
        scope = scope_tag or ("owner_private" if not domain or domain == "life" else "public_group")
        if scope not in {"owner_private", "public_life", "public_group"}:
            raise ValueError("Unsupported digest scope")
        prepared = []
        for index, record in enumerate(records or []):
            if not isinstance(record, Mapping) or record.get("scope_tag", scope) != scope:
                continue
            summary = next((
                clean for key in ("summary", "text", "content")
                if isinstance(value := record.get(key), str) and (clean := scrub_digest(value))
            ), "")
            if not summary:
                continue
            raw_id = record.get("memory_id") or record.get("id")
            if raw_id is not None and type(raw_id) not in (str, int):
                continue
            rid = str(raw_id or f"{persona_id}:sleep:{today}:{index}")
            try:
                raw_timestamp = record.get("timestamp", record.get("created_at"))
                timestamp = now if raw_timestamp is None else float(raw_timestamp)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(timestamp) or timestamp > now:
                continue
            weights = []
            for field, default in (("importance", 0.0), ("warmth", 0.5)):
                try:
                    weight = float(record.get(field, default))
                except (TypeError, ValueError, OverflowError):
                    weight = default
                weights.append(weight if math.isfinite(weight) else default)
            importance, warmth = weights
            raw_refs = record.get("source_refs")
            norm_refs = []
            if isinstance(raw_refs, (list, tuple)):
                for ref in raw_refs:
                    mid = None
                    rev = None
                    if isinstance(ref, Mapping):
                        mid = ref.get("message_id")
                        rev = ref.get("source_revision") if "source_revision" in ref else ref.get("revision")
                    elif isinstance(ref, (list, tuple)) and len(ref) == 2:
                        mid, rev = ref[0], ref[1]
                    if not isinstance(mid, str) or not mid.strip():
                        continue
                    if isinstance(rev, str) and rev.strip():
                        norm_refs.append({
                            "message_id": mid.strip(),
                            "revision": rev.strip(),
                            "revision_kind": "source",
                        })
                    elif type(rev) is int and rev > 0:
                        norm_refs.append({
                            "message_id": mid.strip(),
                            "revision": rev,
                            "revision_kind": "memory",
                        })
            refs = tuple(norm_refs)
            ongoing = (
                record.get("continuity_status") == "open" and bool(refs)
                and timestamp >= now - 7 * 86400
            )
            rank = (ongoing, math.floor(timestamp / 86400), importance, timestamp, warmth, rid)
            if len(summary) > 180:
                from ..temporal import extract_salient_excerpt

                clipped_summary = extract_salient_excerpt(summary, 180)
            else:
                clipped_summary = summary.rstrip()
            m_kind = str(record.get("memory_kind") or "memory")
            m_rev = record.get("memory_revision")
            m_rev_norm = m_rev if isinstance(m_rev, (int, str)) and not isinstance(m_rev, bool) and m_rev != 0 else None
            c_key = str(record.get("continuity_key") or record.get("_continuity_key") or "").strip()
            version_dep: dict[str, object] = {"entry_id": rid, "kind": m_kind}
            if m_rev_norm is not None:
                version_dep["revision"] = m_rev_norm
            if c_key:
                version_dep["continuity_key"] = c_key
            prepared.append((rank, rid, clipped_summary, timestamp, warmth, refs, record.get("aesthetic_tag"), version_dep))

        # Reserve space in priority order, then render the retained fragments chronologically.
        retained, seen = [], set()
        remaining = _DIGEST_MAX_CHARS
        for item in sorted(prepared, key=lambda item: item[0], reverse=True):
            _, rid, summary, *_ = item
            cost = len(summary) + (3 if retained else 0)
            if rid in seen or cost > remaining:
                continue
            retained.append(item)
            seen.add(rid)
            remaining -= cost
            if len(retained) == 8:
                break
        selected = tuple(sorted(retained, key=lambda item: (item[3], item[1])))
        if not selected:
            return None

        ids = [rid for _, rid, *_ in selected]
        refs = [ref for item in selected for ref in item[5]]
        memory_versions = [item[7] for item in selected]
        continuity_keys = sorted(
            {
                str(v["continuity_key"])
                for v in memory_versions
                if isinstance(v, Mapping) and v.get("continuity_key")
            }
        )
        warmth_values = [item[4] for item in selected]
        atmosphere = {
            "valence": round(sum(warmth_values) / len(selected), 3),
            "label": _atmosphere_text(warmth_values),
        }
        digest_text = " | ".join(item[2] for item in selected)
        fingerprint = {"ids": ids, "refs": refs, "text": digest_text, "atmosphere": atmosphere}
        digest_hash = hashlib.sha256(json.dumps(fingerprint, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        return {
            "persona_id": persona_id, "domain_hash": scope_domain_hash(domain), "scope_tag": scope,
            "digest_text": digest_text, "digest_hash": digest_hash, "memory_count": len(selected),
            "memory_ids": ids, "memory_refs": refs, "memory_versions": memory_versions,
            "continuity_keys": continuity_keys, "atmosphere_summary": atmosphere,
            "aesthetic_tags": sorted({tag for item in selected for tag in sanitize_tags([item[6]])})[:8],
            "day_key": today, "built_at": now, "valid_until": now + self.store.TTLS["sleep_digests"],
        }

    async def maybe_run_sleep_cycle(
        self, *, persona_id: str, domain: str | None = None, records: list[Mapping] | None = None,
        scope_tag: str | None = None, now_ts: float | None = None,
        synthesizer: DreamGenerator | None = None, dream_generator: DreamGenerator | None = None,
        persistence_callback: Callable[[dict], Awaitable] | None = None,
        continuity_members: Mapping[str, list] | None = None,
        tz: tzinfo | str | None = None, **_,
    ) -> dict:
        now = time.time() if now_ts is None else now_ts
        effective_tz = self._effective_tz(tz)
        scope = scope_tag or ("owner_private" if not domain or domain == "life" else "public_group")
        domain_hash = scope_domain_hash(domain)
        today = day_key(now, tz=effective_tz)
        async with self._dream_lock(persona_id, domain_hash, today):
            valid = await self.get_frozen_digest(persona_id=persona_id, domain=domain, viewer_scope=scope, now_ts=now)
            if valid and self.cycle_cached(valid, now, tz=effective_tz):
                return {"state": "cached", **valid}
            compiled = await self.compile_memory_digest(persona_id=persona_id, domain=domain, records=records or [], scope_tag=scope, now_ts=now, tz=effective_tz)
            if compiled is None:
                return {"state": "empty"}
            id_prefix = self._dream_id_prefix(persona_id, domain, compiled)
            dream = None
            reused_existing = False
            if compiled.get("scope_tag") == "owner_private":
                existing = await self.store.run_readonly(
                    lambda conn: self._find_settled_dream_sync(
                        conn,
                        persona_id=persona_id,
                        id_prefix=id_prefix,
                        today=compiled["day_key"],
                        source_memory_ids=compiled["memory_ids"],
                        now=now,
                        same_day_any_time=True,
                    )
                )
                if existing is not None and (
                    not self._validate_dreams
                    or not domain
                    or domain == "life"
                    or await self._validate_dreams([existing], persona_id, domain, now)
                ):
                    dream = existing
                    reused_existing = True
            retry = {}
            if dream is None:
                dream = await self.rem_dream_alchemy(
                    retry=retry,
                    persona_id=persona_id, records=records or [], digest=compiled,
                    domain=domain, dream_generator=dream_generator or synthesizer, now_ts=now,
                    strict=dream_generator is not None, tz=effective_tz,
                )

            packed_atmo = dict(compiled["atmosphere_summary"])
            packed_atmo["_deps"] = {
                "domain": domain or "",
                "memory_ids": list(compiled.get("memory_ids") or ()),
                "memory_refs": list(compiled.get("memory_refs") or ()),
                "memory_versions": list(compiled.get("memory_versions") or ()),
                "continuity_keys": list(compiled.get("continuity_keys") or ()),
                "continuity_members": dict(continuity_members) if isinstance(continuity_members, Mapping) else {},
            }
            if retry and dream is None:
                # Keep the frozen digest available. Retry at most twice today,
                # with fresh authority checks and fresh source records each time.
                attempts = 1
                if valid and day_key(valid["built_at"], tz=effective_tz) == today:
                    attempts += valid.get("dream_failures", 0)
                if attempts < 3:
                    packed_atmo["_deps"]["dream_retry_at"] = now + 600 * attempts
                    packed_atmo["_deps"]["dream_failures"] = attempts
            packed_atmo_json = json.dumps(packed_atmo, ensure_ascii=False)

            def write(conn):
                conn.execute("INSERT INTO sleep_digests VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(persona_id,domain_hash) DO UPDATE SET scope_tag=excluded.scope_tag,digest_text=excluded.digest_text,digest_hash=excluded.digest_hash,memory_count=excluded.memory_count,atmosphere_summary_json=excluded.atmosphere_summary_json,built_at=excluded.built_at,valid_until=excluded.valid_until", (persona_id, domain_hash, scope, compiled["digest_text"], compiled["digest_hash"], compiled["memory_count"], packed_atmo_json, now, compiled["valid_until"]))
                inserted = False
                saved = None
                if dream is not None:
                    if reused_existing:
                        row = conn.execute("SELECT * FROM dream_cards WHERE dream_id=?", (dream["dream_id"],)).fetchone()
                        saved = _attach_dream_reality_meta(self.store._decode([dict(row)])[0]) if row is not None else _attach_dream_reality_meta(dream)
                    else:
                        saved, inserted = self._persist_dream_settled(
                            conn, dream, now, same_day_any_time=True
                        )
                self.store.prune_expired(conn, now)
                return saved, inserted

            dream, inserted = await self.store.run(write)
            if inserted and dream is not None:
                await self._record_dream_fact(dream)
        # Already persisted before the callback: timeout/crash cannot retry the LLM call.
        if persistence_callback is not None:
            try:
                await persistence_callback(compiled)
            except Exception:
                pass
        return {"state": "built", **compiled, "dream": dream}

    async def refresh_frozen_digest(
        self,
        *,
        persona_id: str,
        domain: str | None = None,
        records: list[Mapping] | None = None,
        scope_tag: str | None = None,
        now_ts: float | None = None,
        extra_continuity_keys: list[str] | tuple[str, ...] = (),
        continuity_members: Mapping[str, list] | None = None,
        tz: tzinfo | str | None = None,
    ) -> dict | None:
        """Recompile and store only the digest text without generating any dream."""
        now = time.time() if now_ts is None else now_ts
        effective_tz = self._effective_tz(tz)
        scope = scope_tag or ("owner_private" if not domain or domain == "life" else "public_group")
        domain_hash = scope_domain_hash(domain)
        compiled = await self.compile_memory_digest(
            persona_id=persona_id,
            domain=domain,
            records=records or [],
            scope_tag=scope,
            now_ts=now,
            tz=effective_tz,
        )
        if compiled is None:
            await self.store.delete_sleep_digest(persona_id, domain_hash, viewer_scope=scope)
            return None
        merged_ckeys = sorted(
            {
                *(compiled.get("continuity_keys") or ()),
                *(str(k).strip() for k in (extra_continuity_keys or ()) if str(k).strip()),
            }
        )
        compiled["continuity_keys"] = merged_ckeys
        members_map = dict(continuity_members) if isinstance(continuity_members, Mapping) else {}
        compiled["continuity_members"] = members_map
        packed = dict(compiled["atmosphere_summary"])
        packed["_deps"] = {
            "domain": domain or "",
            "memory_ids": list(compiled.get("memory_ids") or ()),
            "memory_refs": list(compiled.get("memory_refs") or ()),
            "memory_versions": list(compiled.get("memory_versions") or ()),
            "continuity_keys": merged_ckeys,
            "continuity_members": members_map,
        }
        def write(conn):
            # Preserve retry state from this exact scope inside the same write
            # transaction. A concurrent successful dream must not be retried.
            previous = conn.execute(
                "SELECT built_at, atmosphere_summary_json FROM sleep_digests "
                "WHERE persona_id=? AND domain_hash=? AND scope_tag=? AND valid_until>?",
                (persona_id, domain_hash, scope, now),
            ).fetchone()
            if previous and day_key(previous[0], tz=effective_tz) == day_key(now, tz=effective_tz):
                try:
                    deps = json.loads(previous[1]).get("_deps", {})
                    retry_at = deps.get("dream_retry_at")
                    failures = deps.get("dream_failures")
                except (AttributeError, TypeError, ValueError):
                    retry_at, failures = None, None
                if isinstance(retry_at, (int, float)) and isinstance(failures, int) and 0 < failures < 3:
                    packed["_deps"].update(dream_retry_at=retry_at, dream_failures=failures)
                    compiled.update(dream_retry_at=retry_at, dream_failures=failures)
            packed_json = json.dumps(packed, ensure_ascii=False)
            conn.execute(
                "INSERT INTO sleep_digests VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(persona_id,domain_hash) DO UPDATE SET "
                "scope_tag=excluded.scope_tag,digest_text=excluded.digest_text,"
                "digest_hash=excluded.digest_hash,memory_count=excluded.memory_count,"
                "atmosphere_summary_json=excluded.atmosphere_summary_json,"
                "built_at=excluded.built_at,valid_until=excluded.valid_until",
                (
                    persona_id,
                    domain_hash,
                    scope,
                    compiled["digest_text"],
                    compiled["digest_hash"],
                    compiled["memory_count"],
                    packed_json,
                    now,
                    compiled["valid_until"],
                ),
            )
            self.store.prune_expired(conn, now)

        await self.store.run(write)
        return compiled

    @staticmethod
    async def _synthesize(generator: DreamGenerator, digest: Mapping, context: str, *, desk_clues: tuple, previous_titles: tuple, retry=None):
        try:
            return await asyncio.wait_for(generator({
                "digest": context, "persona_id": digest["persona_id"],
                "day_key": digest["day_key"], "memory_ids": digest["memory_ids"],
                "desk_clues": desk_clues, "previous_titles": previous_titles,
            }), timeout=25)
        except Exception as exc:
            from astrbot.core.provider.sources.request_retry import (
                BackgroundProviderCoolingDown,
                BackgroundProviderError,
                _is_retryable_provider_request_error,
                is_rate_limit_error,
            )

            if retry is not None and (
                isinstance(exc, (TimeoutError, BackgroundProviderCoolingDown, BackgroundProviderError))
                or is_rate_limit_error(exc)
                or _is_retryable_provider_request_error(exc, retry_rate_limits=True)
            ):
                retry["transient"] = True
            logger.warning("REM dream synthesis failed (%s)", type(exc).__name__)
            return None

    @staticmethod
    def _parse_dream(generated, *, strict: bool):
        if isinstance(generated, str):
            start, end = generated.find("{"), generated.rfind("}")
            try:
                generated = json.loads(generated[start:end + 1]) if start >= 0 else None
            except ValueError:
                return None
        if not isinstance(generated, Mapping):
            return None
        title = generated.get("title")
        narrative = generated.get("narrative") or generated.get("text")
        tags = generated.get("atmosphere_tags", [])
        if not isinstance(title, str) or not isinstance(narrative, str):
            return None
        title, narrative = scrub_digest(title), scrub_digest(narrative)
        tags = list(dict.fromkeys(scrub_digest(tag)[:40] for tag in tags if isinstance(tag, str) and tag.strip())) if isinstance(tags, (list, tuple)) else []
        if not title or not narrative:
            return None
        if strict and not (
            4 <= len(_HAN.findall(title)) <= len(title) <= 14
            and 60 <= len(narrative) <= 160 and len(_HAN.findall(narrative)) >= len(narrative) * 0.7
            and "我" in narrative and 2 <= len(tags) <= 4
            and all(re.fullmatch(r"[\u3400-\u9fff]{1,12}", tag) for tag in tags)
        ):
            logger.warning(
                "Strict REM dream rejected (title_len=%d narrative_len=%d tags=%d)",
                len(title),
                len(narrative),
                len(tags),
            )
            return None
        return title[:80], narrative[:320], tags[:8]

    def _persist_dream_settled(
        self, conn, dream: dict, now: float, *, same_day_any_time: bool = False
    ) -> tuple[dict | None, bool]:
        """Atomically persist one dream card or settle onto an existing same-window dream."""
        id_prefix = self._derive_id_prefix(dream)
        existing = self._find_settled_dream_sync(
            conn,
            persona_id=dream["persona_id"],
            id_prefix=id_prefix,
            today=dream["day_key"],
            source_memory_ids=dream.get("source_memory_ids") or (),
            now=now,
            same_day_any_time=same_day_any_time,
        )
        if existing is not None:
            return existing, False
        if (
            id_prefix.startswith("rem:")
            and conn.execute(
                """SELECT 1 FROM dream_cards
            WHERE persona_id=? AND scope_tag='owner_private'
              AND substr(dream_id, 1, ?) <> ? AND title=? AND narrative=?
            LIMIT 1""",
                (
                    dream["persona_id"],
                    len(id_prefix),
                    id_prefix,
                    dream["title"],
                    dream["narrative"],
                ),
            ).fetchone()
        ):
            # A cached provider response may replay another window's entire
            # private card. Do not relabel that card with the current inputs.
            return None, False
        inserted = conn.execute(
            "INSERT INTO dream_cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(dream_id) DO NOTHING",
            (dream["dream_id"], dream["persona_id"], dream["day_key"], dream["title"], dream["narrative"],
             json.dumps(dream["atmosphere_tags"], ensure_ascii=False), json.dumps(dream["source_memory_ids"]),
             json.dumps(dream["aesthetic_tags"], ensure_ascii=False), "", 0, 0, "owner_private",
             now, now + self.store.TTLS["dream_cards"]),
        ).rowcount
        if inserted:
            conn.execute(
                "INSERT OR IGNORE INTO desk_inbox VALUES (?,?,?,?,?,?,?,?,?)",
                (f"dream:{dream['dream_id']}", dream["persona_id"], "companion", "dream_card",
                 json.dumps(
                     {"dream_id": dream["dream_id"], "reality_level": _DREAM_REALITY_LEVEL, "is_dream": True},
                     ensure_ascii=False,
                 ),
                 "unread", "owner_private", now, now + self.store.TTLS["desk_inbox"]),
            )
        row = conn.execute("SELECT * FROM dream_cards WHERE dream_id=?", (dream["dream_id"],)).fetchone()
        saved = _attach_dream_reality_meta(self.store._decode([dict(row)])[0]) if row is not None else _attach_dream_reality_meta(dream)
        return saved, bool(inserted)

    def _persist_dream(self, conn, dream: dict, now: float) -> bool:
        _, inserted = self._persist_dream_settled(conn, dream, now)
        return inserted

    async def _record_dream_fact(self, dream: Mapping) -> None:
        if str(self.store.db_path) == ":memory:":
            return
        try:
            event_store = VitalityEventStore(self.store.db_path)
            fact = LifeFact(
                f"dream:{dream['dream_id']}", dream["persona_id"], dream["created_at"],
                "dream_saved", dream["dream_id"], FACT_LABELS["dream_saved"],
            )
            await asyncio.to_thread(event_store.record_shareable_fact, fact)
        except (OSError, sqlite3.Error, ValueError) as exc:
            logger.debug("Dream LifeFact or Impulse unavailable (%s)", type(exc).__name__)

    async def dream_now(
        self,
        *,
        persona_id: str,
        domain: str | None = None,
        records: list[Mapping],
        dream_generator: DreamGenerator | None = None,
        now_ts: float | None = None,
        tz: tzinfo | str | None = None,
    ) -> dict | None:
        now = time.time() if now_ts is None else now_ts
        effective_tz = self._effective_tz(tz)
        domain_hash = scope_domain_hash(domain)
        today = day_key(now, tz=effective_tz)
        async with self._dream_lock(persona_id, domain_hash, today):
            compiled = await self.compile_memory_digest(
                persona_id=persona_id, domain=domain, records=records, scope_tag="owner_private", now_ts=now, tz=effective_tz,
            )
            if compiled is None or compiled["scope_tag"] != "owner_private":
                return None
            id_prefix = self._dream_id_prefix(persona_id, domain, compiled)
            existing = await self.store.run_readonly(
                lambda conn: self._find_settled_dream_sync(
                    conn,
                    persona_id=persona_id,
                    id_prefix=id_prefix,
                    today=compiled["day_key"],
                    source_memory_ids=compiled["memory_ids"],
                    now=now,
                )
            )
            if existing is not None and (
                not self._validate_dreams
                or not domain
                or domain == "life"
                or await self._validate_dreams([existing], persona_id, domain, now)
            ):
                return existing
            dream = await self.rem_dream_alchemy(
                persona_id=persona_id, domain=domain, records=records, digest=compiled,
                dream_generator=dream_generator, manual=True, now_ts=now, tz=effective_tz,
            )
            if dream is None:
                return None

            def write(conn):
                saved, inserted = self._persist_dream_settled(conn, dream, now)
                self.store.prune_expired(conn, now)
                return saved, inserted

            try:
                saved, inserted = await self.store.run(write)
                if inserted and saved is not None:
                    await self._record_dream_fact(saved)
                return saved
            except (OSError, sqlite3.Error) as exc:
                logger.debug("Manual dream persistence failed (%s)", type(exc).__name__)
            return None

    async def rem_dream_alchemy(
        self, *, persona_id: str, records: list[Mapping], digest: Mapping | None = None,
        generated: str | Mapping | None = None, dream_generator: DreamGenerator | None = None,
        dream_id: str | None = None, now_ts: float | None = None, strict: bool = True,
        domain: str | None = None, manual: bool = False,
        tz: tzinfo | str | None = None,
        retry: dict | None = None,
    ) -> dict | None:
        now = time.time() if now_ts is None else now_ts
        effective_tz = self._effective_tz(tz)
        today = day_key(now, tz=effective_tz)
        if digest is None:
            digest = await self.compile_memory_digest(
                persona_id=persona_id, domain=domain, records=records, scope_tag="owner_private", now_ts=now, tz=effective_tz,
            )
        if digest is None or digest["scope_tag"] != "owner_private":
            return None
        domain_hash = digest["domain_hash"] if domain and domain != "life" else None
        id_prefix = f"rem:{domain_hash}:" if domain_hash else f"{persona_id}:"
        if dream_id is None:
            dream_id = f"{id_prefix}{today}"
            if manual:
                dream_id += f":{uuid4().hex}"
        dependencies = list(digest["memory_ids"])
        if dream_generator is not None:
            clues: list[tuple[str, str]] = []
            if str(self.store.db_path) != ":memory:":
                from pathlib import Path

                from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import (
                    _desk_directory,
                    read_recent_desk_clue_records,
                )

                hub_path = getattr(self.store, "desk_snapshot_path", None)
                if (
                    not hub_path
                    or hub_path == self.store.DEFAULT_PATH.parent / "desk_hub.json"
                ):
                    hub_path = _desk_directory() / "desk_hub.json"
                clues = await asyncio.to_thread(
                    read_recent_desk_clue_records,
                    Path(hub_path),
                    authority=self._desk_authority(domain)
                    if self._desk_authority
                    else None,
                    now_ts=now,
                    persona_id=persona_id,
                    domain_hash=domain_hash,
                    max_notes=1,
                    max_music=1,
                )
            try:
                mood = await self.store.get_mood_state(persona_id)
                prior = await self.store.list_dream_cards(persona_id, now=now, id_prefix=id_prefix)
            except (OSError, sqlite3.Error):
                mood, prior = None, []
            if self._validate_dreams and domain_hash and prior:
                prior = await self._validate_dreams(prior, persona_id, domain, now)
            desk_clues = ()
            for value, card_id in clues:
                label = sanitize_label(
                    _CONTINUITY_ID_RE.sub("", scrub_digest(value)), 48
                )
                if label:
                    desk_clues = (label,)
                    if card_id:
                        dependencies.append(f"desk_note:{card_id}")
                    break
            titles = {}
            for row in prior:
                if (
                    row.get("scope_tag") != "owner_private"
                    or not now - 7 * 86400 <= row["created_at"] <= now
                ):
                    continue
                title = sanitize_label(
                    _CONTINUITY_ID_RE.sub("", scrub_digest(row["title"])), 48
                )
                if title and title not in titles:
                    titles[title] = row
                if len(titles) == 2:
                    break
            previous_titles = tuple(titles)
            for row in titles.values():
                dependencies.extend(row.get("source_memory_ids") or ())
            # The digest alone does not include the desk clue or prior titles.
            # Only deduplicate against the same, still authorized inputs.
            dependencies = list(dict.fromkeys(dependencies))[:_MAX_DREAM_SOURCE_MEMORY_IDS]
            for row in prior:
                if (
                    row.get("day_key") == today
                    and 0 <= now - row["created_at"] <= _DREAM_DEDUPE_WINDOW_S
                    and row.get("source_memory_ids") == dependencies
                ):
                    return _attach_dream_reality_meta(row)
            context = f"近期记忆：{digest['digest_text']}"
            if mood_context := build_dream_context((), (), mood):
                context += f"\n{mood_context}"
            generated = await self._synthesize(
                dream_generator, digest, context, desk_clues=desk_clues, previous_titles=previous_titles, retry=retry,
            )
        parsed = self._parse_dream(generated, strict=dream_generator is not None and strict)
        if parsed is None:
            return None
        title, narrative, atmosphere = parsed
        dream = {
            "dream_id": dream_id,
            "persona_id": persona_id,
            "day_key": today,
            "title": title,
            "narrative": narrative,
            "atmosphere_tags": list(atmosphere),
            "source_memory_ids": list(dict.fromkeys(dependencies))[:_MAX_DREAM_SOURCE_MEMORY_IDS],
            "aesthetic_tags": digest["aesthetic_tags"],
            "art_sha256": "",
            "shown_on_desk": False,
            "shared_in_dm": False,
            "created_at": now,
            "reality_level": _DREAM_REALITY_LEVEL,
            "is_dream": True,
        }

        if self._validate_dreams and domain_hash and dream_generator is not None:
            if not await self._validate_dreams([dream], persona_id, domain, now):
                return None
        return dream

    async def mark_dream_shared(self, *, persona_id: str, dream_id: str) -> bool:
        """Retire only this unattempted handoff on a confirmed DM acknowledgement."""
        def settle(conn):
            changed = conn.execute(
                """UPDATE dream_cards SET shared_in_dm=1
                WHERE dream_id=? AND persona_id=? AND scope_tag='owner_private'""",
                (dream_id, persona_id),
            ).rowcount
            if changed and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vitality_impulses'"
            ).fetchone():
                conn.execute(
                    """UPDATE vitality_impulses SET state='void', lease_token=''
                    WHERE persona_id=? AND impulse_id=? AND kind='dream_saved'
                    AND state IN ('pending','leased') AND attempt_id IS NULL""",
                    (persona_id, f"dream:{dream_id}"),
                )
            return changed > 0

        return await self.store.run(settle)
