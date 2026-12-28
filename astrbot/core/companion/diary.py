"""DiaryService using shared original-host source and transaction authority."""

import asyncio
import hashlib
import json
import math
import re
import sqlite3
import sys
import time
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing, suppress
from datetime import date, datetime, timedelta
from datetime import time as day_time
from pathlib import Path
from weakref import WeakKeyDictionary

from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError

from astrbot import logger
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceHead,
    SourceHead,
    SourceRevision,
)
from astrbot.core.instance_memory_files import retained_diaries, retained_diary
from astrbot.core.platform.message_type import MessageType

from .attribution import actor, participants, projected
from .evidence import PreparedCompanionInput, PreparedSource
from .life import (
    _owner_private_event,
    life_settings,
    load_qzone_social_interactions,
    read_day_life_for_diary,
)
from .settings import capability_enabled, memory_scope_enabled
from .soul.store import SoulStateStore
from .soul.vitality_events import VitalityEventStore, sanitize_label

_BOUND_DIARY_DOMAINS: WeakKeyDictionary = WeakKeyDictionary()


def _has_identity_semantics(event) -> bool:
    cls = type(event)
    return cls.__eq__ is object.__eq__ and cls.__hash__ is object.__hash__


def bind_diary_domain_event(event, domain: str) -> None:
    """Register a host-rebuilt offline event with its verified canonical domain."""
    if not isinstance(domain, str) or not domain or not _has_identity_semantics(event):
        raise ValueError(
            "Diary domain binding requires an identity-hashed event and domain"
        )
    _BOUND_DIARY_DOMAINS[event] = domain
_DREAM_LABEL = "梦境片段（非现实发生）"
_DESK_REF_NAMESPACES = frozenset(
    {"", "desk", "desk_note", "desk_context", "companion_desk_note"}
)
_NATIVE_REF_NAMESPACES = frozenset(
    {"qq", "native", "platform_message", "aiocqhttp", "message"}
)
_MOOD_FIELDS = {
    "warmth": "温暖",
    "energy": "精力",
    "curiosity": "好奇",
    "pout_level": "闹别扭",
}

_DIARY_DATE = (
    r"(?:\d{4}(?:-\d{1,2}-\d{1,2}|/\d{1,2}/\d{1,2}|年\s*\d{1,2}月\s*\d{1,2}日))"
)
_DIARY_WEEKDAY = r"(?:星期|周)[一二三四五六日天]"
_DIARY_SEPARATOR = r"[\s·：:—\-|｜]*"
_DIARY_DATED_HEADING = rf"{_DIARY_DATE}(?:{_DIARY_SEPARATOR}{_DIARY_WEEKDAY})?"
_DIARY_TIME = (
    r"(?:(?:凌晨|清晨|早上|上午|中午|下午|傍晚|晚上|深夜|午夜)\s*)?"
    r"(?:\d{1,2}[:：]\d{2}(?:[:：]\d{2})?|"
    r"[零〇一二两三四五六七八九十百\d]+[点時时](?:半|"
    r"[零〇一二两三四五六七八九十百\d]+分?)?)"
)
_DIARY_WEATHER = r"(?:天气\s*[：:]?\s*)?(?:晴(?:天|朗)?|多云|阴(?:天)?|[小中大暴]?雨|雷阵雨|阵雨|[小中大]?雪|雾|雨夹雪)"
_DIARY_METADATA = re.compile(
    rf"(?:{_DIARY_DATED_HEADING}|{_DIARY_WEEKDAY}|{_DIARY_TIME}|{_DIARY_WEATHER})"
    rf"(?:{_DIARY_SEPARATOR}(?:{_DIARY_TIME}|{_DIARY_WEATHER}))*{_DIARY_SEPARATOR}"
)


def normalize_diary_title(raw_title, *, day: str = "") -> str:
    """Normalize an authored title or explicit diary heading.

    Args:
        raw_title: Candidate title, possibly absent or formatted by a model.
        day: The diary's ISO date.

    Returns:
        A title of at most 48 characters, or an empty string for date-only labels.
    """
    if not isinstance(raw_title, str):
        return ""
    title = re.sub(r"^#+\s*", "", " ".join(raw_title.split()))
    quoted = len(title) > 1 and title[0] in "\"'" and title[-1] == title[0]
    if quoted:
        title = re.sub(r"^#+\s*", "", title[1:-1].strip())
    if _DIARY_METADATA.fullmatch(title):
        return ""
    title = re.sub(rf"^{_DIARY_DATED_HEADING}{_DIARY_SEPARATOR}", "", title)
    title = re.sub(rf"{_DIARY_SEPARATOR}{_DIARY_DATED_HEADING}$", "", title)
    if not quoted and len(title) > 1 and title[0] in "\"'" and title[-1] == title[0]:
        title = title[1:-1].strip()
    title = re.sub(r"^#+\s*", "", title)
    if title == day or _DIARY_METADATA.fullmatch(title):
        return ""
    if len(title) > 48:
        title = title[:48].rstrip()
        while title and unicodedata.category(title[-1]).startswith("P"):
            title = title[:-1].rstrip()
    return title


def extract_diary_heading_title(content: str, *, day: str = "") -> str:
    """Read a short explicit Markdown heading at the start of a diary.

    Args:
        content: Complete original diary body.
        day: The diary's ISO date.

    Returns:
        A normalized heading, or an empty string if the diary opens with prose.
    """
    first = next((line for line in content.splitlines() if line.strip()), "")
    if len(first) <= 60 and re.match(r"^#+\s+\S", first.lstrip()):
        return normalize_diary_title(first, day=day)
    return ""


def resolve_diary_title(
    payload_title, content: str, *, day: str = ""
) -> tuple[str, str]:
    """Pick the diary title and report its origin.

    Args:
        payload_title: Optional title stored by the authoring model.
        content: Complete original diary body.
        day: The diary's ISO date.

    Returns:
        The title and its origin: authored, heading, or none.
    """
    authored = normalize_diary_title(payload_title, day=day)
    if authored:
        return authored, "authored"
    heading = extract_diary_heading_title(content, day=day)
    return (heading, "heading") if heading else ("", "none")


def diary_entry_id(domain: str, day: str) -> str:
    """Compute the deterministic daily journal entry ID for one domain and ISO date."""
    return hashlib.sha256(json.dumps([domain, day]).encode()).hexdigest()


def _evenly_sample(items: list, limit: int) -> list:
    """Sample up to limit items evenly across a chronological sequence."""
    if limit <= 0 or not items:
        return []
    if len(items) <= limit:
        return list(items)
    if limit == 1:
        return [items[-1]]
    step = (len(items) - 1) / (limit - 1)
    selected = []
    seen = set()
    for idx in range(limit):
        pos = round(idx * step)
        if pos not in seen:
            seen.add(pos)
            selected.append(items[pos])
    return selected


def _format_local_hhmm(timestamp, zone) -> str:
    """Format a Unix timestamp as local HH:MM when valid."""
    if not isinstance(timestamp, (int, float)) or timestamp <= 0:
        return ""
    return datetime.fromtimestamp(timestamp, tz=zone).strftime("%H:%M")


def _owner_ids_from_config(config) -> list[str]:
    """Extract valid numeric owner IDs when the identity capability is enabled."""
    if not isinstance(config, Mapping) or not capability_enabled(config, "identity"):
        return []
    identity = config.get("identity", {})
    owners = identity.get("owner_ids", []) if isinstance(identity, Mapping) else []
    if not isinstance(owners, list):
        return []
    valid = []
    for owner in owners:
        if type(owner) in (str, int):
            text_id = str(owner).strip()
            if text_id.isascii() and text_id.isdecimal() and int(text_id) > 0:
                valid.append(text_id)
    return sorted(set(valid))


def _resolve_desk_hub_path(
    *, soul_store=None, event_store=None, context=None, desk_hub_path=None
) -> Path | None:
    """Locate the active desk_hub.json snapshot without triggering heavy plugin imports."""
    candidates: list[Path] = []
    if desk_hub_path is not None:
        candidates.append(Path(desk_hub_path))
    snap = getattr(soul_store, "desk_snapshot_path", None)
    if snap is not None:
        candidates.append(Path(snap))
    ctx_soul = getattr(context, "companion_soul", None)
    ctx_store = getattr(ctx_soul, "store", None) if ctx_soul is not None else None
    ctx_snap = getattr(ctx_store, "desk_snapshot_path", None)
    if ctx_snap is not None:
        candidates.append(Path(ctx_snap))
    desk_mod = sys.modules.get("data.plugins.astrbot_plugin_cat_companion.desk_mri_api")
    if desk_mod is not None and callable(getattr(desk_mod, "_desk_directory", None)):
        with suppress(Exception):
            candidates.append(Path(desk_mod._desk_directory()) / "desk_hub.json")
    for st in (event_store, soul_store, ctx_store):
        db_p = getattr(st, "db_path", None)
        if db_p is not None:
            candidates.append(Path(db_p).parent / "desk_hub.json")
    for candidate in candidates:
        with suppress(OSError):
            if candidate.is_file():
                return candidate
    return None


def _load_desk_hub_state(
    hub_path: Path | None, persona_id: str = ""
) -> tuple[set[str], dict[str, dict], bool]:
    """Read desk_hub.json revoked IDs and transitively visible items."""
    if hub_path is None:
        return set(), {}, False
    try:
        raw = hub_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set(), {}, False
    except (OSError, ValueError):
        return set(), {}, True
    return _parse_desk_hub_state(raw, persona_id)


def _parse_desk_hub_state(raw: str, persona_id: str):
    """Project ancestry from the exact snapshot already read by this caller."""
    try:
        data = json.loads(raw)
    except ValueError:
        return set(), {}, True
    if not isinstance(data, Mapping):
        return set(), {}, True
    revoked: set[str] = {
        str(entry["id"])
        for entry in data.get("revoked_ids", ())
        if isinstance(entry, Mapping) and entry.get("id")
    }
    raw_items: dict[str, dict] = {}
    for card in data.get("items", ()):
        if not isinstance(card, Mapping) or not card.get("id"):
            continue
        if persona_id and card.get("persona_id", "default") != persona_id:
            continue
        raw_items[str(card["id"])] = dict(card)
    from .desk_lineage import desk_ancestry

    lineage = desk_ancestry(raw_items, revoked)
    revoked.update(raw_items.keys() - lineage.keys())
    # Project the full ancestry into this read only. Do not persist another
    # source of truth or rewrite the canonical hub when a grant is unavailable.
    validated = {}
    for key, ancestors in lineage.items():
        refs = []
        for origin in (key, *ancestors):
            card = raw_items[origin]
            refs.extend(card.get("source_refs") or ())
            refs.extend((card.get("payload") or {}).get("source_refs") or ())
            if origin != key:
                refs.append({"namespace": "desk", "source_id": origin})
        validated[key] = dict(raw_items[key], source_refs=refs)
    return revoked, validated, True


def _life_fact_source_refs(event_store, persona_id, event_ids):
    """Read original bindings as a batch, preserving absent vs invalid records."""
    db_path = getattr(event_store, "db_path", None)
    if db_path is None or not persona_id or not Path(db_path).is_file():
        return dict.fromkeys(event_ids)
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            result = dict.fromkeys(event_ids, False)
            conn.execute("BEGIN")
            for start in range(0, len(event_ids), 400):
                batch = event_ids[start : start + 400]
                slots = ",".join("?" for _ in batch)
                rows = conn.execute(
                    "SELECT event_id, kind, source_ref FROM life_facts "
                    f"WHERE persona_id=? AND event_id IN ({slots})",
                    (persona_id, *batch),
                )
                for fid, kind, ref in rows:
                    if kind == fid.partition(":")[0]:
                        result[fid] = str(ref or "").strip()
            return result
    except sqlite3.OperationalError as exc:
        if "no such table: life_facts" in str(exc):
            return dict.fromkeys(event_ids)
        return dict.fromkeys(event_ids, False)
    except (OSError, sqlite3.Error):
        return dict.fromkeys(event_ids, False)


async def _external_refs_valid(session, scope: str, raw_refs) -> bool:
    """Validate structured non-desk source_refs against SourceHead / ExternalSourceHead."""
    if not raw_refs:
        return True
    if session is None or not scope:
        return False
    for ref in raw_refs:
        if not isinstance(ref, Mapping) or not ref.get("source_id"):
            continue
        ns = str(ref.get("namespace") or "")
        sid = str(ref["source_id"])
        rev = str(ref.get("revision") or "")
        if ns in _NATIVE_REF_NAMESPACES:
            src = await session.get(SourceHead, (scope, sid))
            if (
                src is None
                or not src.allowed
                or src.conflicted
                or (rev and src.revision != rev)
            ):
                return False
        elif ns in _DESK_REF_NAMESPACES:
            ext = await session.get(
                ExternalSourceHead, (scope, "companion_desk_note", sid)
            )
            if ext is not None and not ext.allowed:
                return False
        else:
            ext = await session.get(ExternalSourceHead, (scope, ns, sid))
            if ext is None or not ext.allowed or (rev and ext.revision != rev):
                return False
    return True


def _validation_rows(session, category):
    """Use only the source manager's pinned, read-only transaction."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from astrbot.core.source_manager import SourceManager

    if (
        not isinstance(session, AsyncSession)
        or "source_validation_read_snapshot" not in session.info
    ):
        return None
    return SourceManager.source_validation_rows(session, category)


def _projection_revision(session, row):
    """Return raw decoded fields. Callers still validate every visibility rule."""
    cache = _validation_rows(session, "derived_memory_decoded")
    if cache is None:
        return json.loads(row.payload), json.loads(row.source_refs)
    key = row.domain, row.kind, row.entry_id, row.revision
    if key not in cache:
        cache[key] = json.loads(row.payload), json.loads(row.source_refs)
    return cache[key]


async def _prime_projection_sources(session, domain, scope, identities):
    """Pin matching ORM rows only within this read transaction.

    The existing per-reference checks still enforce permission, sensitivity,
    timestamp, version, vitality bindings and desk ancestry. No positive
    authorization decision survives the request.
    """
    from sqlalchemy import and_
    from sqlalchemy.ext.asyncio import AsyncSession

    if not scope or not isinstance(session, AsyncSession) or not identities:
        return {}, []
    heads = {}
    pinned = []
    native = set()
    for start in range(0, len(identities), 400):
        batch = identities[start : start + 400]
        rows = await session.execute(
            select(CompanionHead, CompanionRevision)
            .outerjoin(
                CompanionRevision,
                and_(
                    CompanionHead.domain == CompanionRevision.domain,
                    CompanionHead.kind == CompanionRevision.kind,
                    CompanionHead.entry_id == CompanionRevision.entry_id,
                    CompanionHead.revision == CompanionRevision.revision,
                ),
            )
            .where(
                CompanionHead.domain == domain,
                CompanionHead.kind.in_(("memory", "diary")),
                CompanionHead.entry_id.in_(batch),
            )
        )
        for sid in batch:
            for kind in ("memory", "diary"):
                heads[kind, sid] = None
        for head, record in rows:
            heads[head.kind, head.entry_id] = head
            if record is None or not head.allowed:
                continue
            pinned.append(record)
            try:
                if _validation_rows(session, "derived_memory_decoded") is None:
                    refs = json.loads(record.source_refs)
                else:
                    _, refs = _projection_revision(session, record)
            except (TypeError, ValueError):
                continue
            if isinstance(refs, list):
                native.update(
                    ref["message_id"]
                    for ref in refs
                    if isinstance(ref, dict) and isinstance(ref.get("message_id"), str)
                )
    shared = _validation_rows(session, "native")
    if shared:
        native = {sid for sid in native if (scope, sid) not in shared}
    ids = sorted(native | set(identities))
    for start in range(0, len(ids), 400):
        pinned.extend(
            await session.scalars(
                select(SourceHead).where(
                    SourceHead.scope == scope,
                    SourceHead.source_id.in_(ids[start : start + 400]),
                )
            )
        )
    return heads, pinned


class DiaryRead:
    """A single transaction's traversal, never carried into another request."""

    def __init__(self):
        self.checked = set()
        self.active = set()
        self.hubs = {}
        self.dreams = {}
        self.native = set()
        self.pinned = []
        self.heads = {}
        self.life_facts = {}
        self.dream_seconds = 0.0
        self.lookup_finished = None

    async def prime_diary_dreams(self, session, domain, persona_id, records, store):
        """Batch the first ancestry frontier only. Never infer a valid parent."""
        ids = set()
        for head, _, payload, _ in records:
            if head.domain != domain or payload.get("sensitivity") == "restricted":
                continue
            facts = payload.get("vitality_fact_ids")
            if isinstance(facts, list) and all(isinstance(x, str) and x for x in facts):
                ids.update(x[6:] for x in facts if x.startswith("dream:") and x[6:])
        if len(ids) < 2:
            return
        # Legacy stores only provide an unfiltered latest-page listing.
        # Preserve the per-diary lookup in that case.
        import inspect

        try:
            targeted = (
                "dream_ids" in inspect.signature(store.list_dream_cards).parameters
            )
        except (AttributeError, TypeError, ValueError):
            return
        if not targeted:
            return
        scope = _domain_scope(domain)
        if not scope:
            return
        dreams = await self.load_dreams(domain, persona_id, ids, store)
        await self.prime(
            session,
            domain,
            scope,
            [
                sid
                for key in ids
                if isinstance(
                    (links := dreams.get(key, {}).get("source_memory_ids")), list
                )
                for sid in links
                if isinstance(sid, str) and not sid.startswith("desk_note:")
            ],
        )

    async def load_dreams(self, domain, persona_id, ids, store):
        import inspect

        cache = self.dreams.setdefault((domain, persona_id, id(store)), {})
        # A prefetched card must still be live when its first consumer runs.
        requested = set(ids)
        now = time.time()
        for key in requested.intersection(cache):
            expiry = cache[key].get("expires_at")
            if isinstance(expiry, (int, float)) and expiry <= now:
                del cache[key]
        missing = sorted(requested.difference(cache))
        if not missing:
            return cache
        started = time.perf_counter()
        owned = store is None
        try:
            if owned:
                store = SoulStateStore()
            listing = store.list_dream_cards
            targeted = "dream_ids" in inspect.signature(listing).parameters
            for start in range(0, len(missing), 100):
                batch = missing[start : start + 100]
                opts = {"dream_ids": batch} if targeted else {}
                for row in await listing(persona_id, limit=100, **opts):
                    if isinstance(row, Mapping) and row.get("dream_id") in batch:
                        cache[row["dream_id"]] = dict(row)
            return cache
        except Exception as exc:
            logger.debug("Diary dream read unavailable (%s)", type(exc).__name__)
            return {}
        finally:
            if owned and store is not None:
                with suppress(Exception):
                    await asyncio.to_thread(store.close)
            self.dream_seconds += time.perf_counter() - started

    async def prime(self, session, domain, scope, mids):
        ids = sorted(
            {
                i
                for i in mids
                if isinstance(i, str) and i and (domain, i) not in self.heads
            }
        )
        if not ids:
            return
        heads, pinned = await _prime_projection_sources(session, domain, scope, ids)
        for sid in ids:
            if ("memory", sid) in heads:
                self.heads[domain, sid] = {
                    kind: heads[kind, sid] for kind in ("memory", "diary")
                }
        self.pinned.extend(pinned)
        self.native.update(
            (scope, row.source_id) for row in pinned if isinstance(row, SourceHead)
        )

    async def prime_refs(self, session, scope, refs, *, shared=None):
        from sqlalchemy.ext.asyncio import AsyncSession

        if not isinstance(session, AsyncSession) or not scope:
            return
        ids = sorted(
            {
                r["message_id"]
                for r in refs
                if isinstance(r, dict)
                and isinstance(r.get("message_id"), str)
                and (scope, r["message_id"]) not in self.native
                and (not shared or (scope, r["message_id"]) not in shared)
            }
        )
        for start in range(0, len(ids), 400):
            rows = list(
                await session.scalars(
                    select(SourceHead).where(
                        SourceHead.scope == scope,
                        SourceHead.source_id.in_(ids[start : start + 400]),
                    )
                )
            )
            self.pinned.extend(rows)
            self.native.update((scope, row.source_id) for row in rows)


async def _dream_sources_valid(
    dream: Mapping,
    *,
    session=None,
    domain: str | None = None,
    scope: str | None = None,
    revoked_desk_ids: set[str] | frozenset[str] = frozenset(),
    visible_desk_items: Mapping[str, Mapping] | None = None,
    hub_loaded: bool = False,
    context=None,
    soul_store=None,
    event_store=None,
    desk_hub_path=None,
    read=None,
) -> bool:
    """Revalidate a dream card against desk revocations and SourceManager heads."""
    dream_id = str(dream.get("dream_id") or "")
    if dream_id and dream_id in revoked_desk_ids:
        return False
    strict_rem = dream_id.startswith("rem:")
    if strict_rem and domain:
        from .soul.sleep_memory import scope_domain_hash

        if not dream_id.startswith(f"rem:{scope_domain_hash(domain)}:"):
            return False
    source_ids = dream.get("source_memory_ids")
    if not isinstance(source_ids, list) or not source_ids:
        return not (strict_rem and domain)
    if read is not None and session is not None and scope and domain:
        await read.prime(session, domain, scope, source_ids)
    for raw_sid in source_ids:
        sid = str(raw_sid or "").strip()
        if not sid:
            return False
        bare = sid.removeprefix("desk_note:")
        if sid in revoked_desk_ids or bare in revoked_desk_ids:
            return False
        if sid.startswith("desk_note:"):
            if (hub_loaded or (strict_rem and domain)) and bare not in (
                visible_desk_items or {}
            ):
                return False
            if (
                strict_rem
                and domain
                and visible_desk_items[bare].get("domain_hash")
                != scope_domain_hash(domain)
            ):
                return False
            if session is not None and scope:
                ext = await session.get(
                    ExternalSourceHead, (scope, "companion_desk_note", bare)
                )
                if ext is not None and not ext.allowed:
                    return False
                if visible_desk_items is not None and bare in visible_desk_items:
                    if not await _external_refs_valid(
                        session,
                        scope,
                        visible_desk_items[bare].get("source_refs") or (),
                    ):
                        return False
            continue
        if session is None or not domain or not scope:
            continue
        matched_companion = False
        for kind in ("memory", "diary"):
            pair = read.heads.get((domain, sid)) if read is not None else None
            head = (
                pair[kind]
                if pair
                else await session.get(CompanionHead, (domain, kind, sid))
            )
            if head is None:
                continue
            matched_companion = True
            if not head.allowed:
                return False
            rev_row = await session.get(
                CompanionRevision, (domain, kind, sid, head.revision)
            )
            if rev_row is None:
                return False
            try:
                mem_payload, mem_refs = _projection_revision(session, rev_row)
            except (TypeError, ValueError):
                return False
            if (
                isinstance(mem_payload, dict)
                and mem_payload.get("sensitivity") == "restricted"
            ):
                return False
            traversal = read or DiaryRead()
            key = (domain, kind, sid, head.revision)
            if key in traversal.active:
                return False
            if key not in traversal.checked:
                traversal.active.add(key)
                try:
                    if not await _sources_valid(
                        session,
                        domain,
                        mem_refs if isinstance(mem_refs, list) else [],
                        mem_payload if isinstance(mem_payload, dict) else {},
                        context=context,
                        soul_store=soul_store,
                        event_store=event_store,
                        desk_hub_path=desk_hub_path,
                        read=traversal,
                    ):
                        return False
                    traversal.checked.add(key)
                finally:
                    traversal.active.remove(key)
            break
        if matched_companion:
            continue
        src = await session.get(SourceHead, (scope, sid))
        if src is not None:
            if not src.allowed or src.conflicted:
                return False
            continue
        ext = await session.get(
            ExternalSourceHead, (scope, "companion_desk_note", bare)
        )
        if ext is not None:
            if not ext.allowed or (
                hub_loaded
                and visible_desk_items is not None
                and bare not in visible_desk_items
            ):
                return False
            continue
        if strict_rem:
            return False
    return True


async def build_vitality_day_context(
    persona_id, day_start_ts, day_end_ts, *, event_store=None, soul_store=None,
    max_chars=600, session=None, domain=None, authority=None, event=None,
    desk_hub_path=None,
) -> dict:
    """Gather bounded, owner-private diary material for a local-day interval.

    Args:
        persona_id: Selected Soul persona.
        day_start_ts: Inclusive start of the local day as a Unix timestamp.
        day_end_ts: Exclusive end of the observed interval as a Unix timestamp.
        event_store: Optional completed activity store.
        soul_store: Optional store for saved dreams and mood snapshots.
        max_chars: Maximum length of the rendered prompt material.
        session: Optional DB session for fail-closed SourceManager revalidation.
        domain: Optional companion domain for source/dream revalidation.
        authority: Optional CompanionManager authority.
        event: Optional active event.
        desk_hub_path: Optional explicit desk_hub.json path.

    Returns:
        Completed facts, a saved dream summary, sampled mood points, and prompt text.
    """
    raw_facts = []
    dream_summary = None
    mood_points = []
    ctx = getattr(authority, "context", None) if authority is not None else None
    scope = _domain_scope(domain) if isinstance(domain, str) and domain else None
    store = None
    with suppress(Exception):
        store = VitalityEventStore() if event_store is None else event_store
        raw_facts = list(await asyncio.to_thread(
            store.list_day_facts, persona_id, day_start_ts, day_end_ts, limit=32,
        ))
    soul = soul_store
    revoked_dream_ids: set[str] = set()
    hub_path = _resolve_desk_hub_path(
        soul_store=soul_store,
        event_store=store,
        context=ctx,
        desk_hub_path=desk_hub_path,
    )
    revoked_desk_ids, visible_desk_items, hub_loaded = await asyncio.to_thread(
        _load_desk_hub_state, hub_path, persona_id
    )
    try:
        with suppress(Exception):
            if soul is None:
                soul = SoulStateStore()
            if hub_path is None:
                hub_path = _resolve_desk_hub_path(
                    soul_store=soul, event_store=store, context=ctx, desk_hub_path=desk_hub_path
                )
                if hub_path is not None:
                    revoked_desk_ids, visible_desk_items, hub_loaded = await asyncio.to_thread(
                        _load_desk_hub_state, hub_path, persona_id
                    )
            dreams = await soul.list_dream_cards(persona_id, limit=100)
            for dream in sorted(dreams, key=lambda row: (row["created_at"], row.get("dream_id", "")), reverse=True):
                did = str(dream.get("dream_id") or "")
                valid_dream = await _dream_sources_valid(
                    dream,
                    session=session,
                    domain=domain,
                    scope=scope,
                    revoked_desk_ids=revoked_desk_ids,
                    visible_desk_items=visible_desk_items,
                    hub_loaded=hub_loaded,
                    context=ctx,
                    soul_store=soul,
                    event_store=store,
                    desk_hub_path=hub_path,
                )
                if not valid_dream:
                    if did:
                        revoked_dream_ids.add(did)
                    continue
                if dream_summary is None and day_start_ts <= dream["created_at"] < day_end_ts:
                    title = sanitize_label(dream.get("title"), 32)
                    narrative = sanitize_label(dream.get("narrative"), 88)
                    candidate_summary = "：".join(part for part in (title, narrative) if part)
                    if candidate_summary:
                        dream_summary = candidate_summary
            dream_summary = dream_summary or None
        with suppress(Exception):
            history = await soul.get_mood_history(persona_id, limit=48)
            points = sorted(
                (point for point in history
                 if day_start_ts <= point["last_updated_ts"] < day_end_ts
                 and any(type(point.get(key)) in (int, float) and math.isfinite(point[key])
                         for key in _MOOD_FIELDS)),
                key=lambda point: point["last_updated_ts"],
            )
            if len(points) > 5:
                # Keep the endpoints and the three largest observed changes.
                changes = [
                    (sum(abs(after[key] - before[key]) for key in _MOOD_FIELDS
                         if type(before.get(key)) in (int, float) and math.isfinite(before[key])
                         and type(after.get(key)) in (int, float) and math.isfinite(after[key])), i)
                    for i, (before, after) in enumerate(zip(points, points[1:-1]), start=1)
                ]
                indices = sorted(i for _, i in sorted(changes, reverse=True)[:3])
                points = [points[0], *(points[i] for i in indices), points[-1]]
            mood_points = points
    finally:
        if soul_store is None and soul is not None:
            with suppress(Exception):
                await asyncio.to_thread(soul.close)

    facts = []
    vitality_source_refs: list[dict] = []
    seen_vsr: set[tuple[str, str, str]] = set()
    for fact in raw_facts:
        if fact.kind in {"desk_note", "desk_ritual", "music_shared"}:
            note_id = fact.source_ref or fact.event_id.removeprefix(f"{fact.kind}:")
            if not note_id or note_id in revoked_desk_ids:
                continue
            if (
                hub_loaded or (session is not None and scope)
            ) and note_id not in visible_desk_items:
                continue
            if session is not None and scope:
                ext = await session.get(
                    ExternalSourceHead, (scope, "companion_desk_note", note_id)
                )
                if ext is not None and not ext.allowed:
                    continue
            card = visible_desk_items.get(note_id)
            if card is not None:
                card_refs = card.get("source_refs") or ()
                if domain and card.get("domain_hash"):
                    from .soul.sleep_memory import scope_domain_hash

                    if card["domain_hash"] != scope_domain_hash(domain):
                        continue
                if card_refs and not await _external_refs_valid(
                    session, scope, card_refs
                ):
                    continue
                for ref in card_refs:
                    if isinstance(ref, Mapping) and ref.get("source_id"):
                        ns = str(ref.get("namespace") or "")
                        sid = str(ref["source_id"])
                        rev = str(ref.get("revision") or "")
                        if ns and ns not in _DESK_REF_NAMESPACES:
                            key = (ns, sid, rev)
                            if key not in seen_vsr:
                                seen_vsr.add(key)
                                vitality_source_refs.append({
                                    "namespace": ns,
                                    "source_id": sid,
                                    "revision": rev,
                                })
        elif fact.kind == "dream_saved":
            did = fact.source_ref or fact.event_id.removeprefix("dream:")
            if did in revoked_desk_ids or did in revoked_dream_ids:
                continue
        facts.append(fact)
        if len(facts) >= 6:
            break

    lines = []
    if dream_summary:
        lines.append(f"{_DREAM_LABEL}：{dream_summary}")
    for fact in facts:
        if fact.kind == "dream_saved":
            if not dream_summary:
                lines.append(f"{_DREAM_LABEL}：{fact.safe_label[:48]}")
        else:
            lines.append(f"已完成：{fact.safe_label[:48]}")
    if mood_points:
        snapshots = []
        for point in mood_points:
            values = " ".join(
                f"{label}{point[key]:.2f}" for key, label in _MOOD_FIELDS.items()
                if type(point.get(key)) in (int, float) and math.isfinite(point[key])
            )
            snapshots.append(values)
        lines.append("情绪记录（按时间顺序）：" + " → ".join(snapshots))
    return {
        "facts": facts,
        "dream_summary": dream_summary,
        "mood_points": mood_points,
        "rendered": "\n".join(lines)[:max(0, max_chars)],
        "vitality_source_refs": vitality_source_refs,
    }


def render_quiet_day_diary_fallback(facts, dream_summary=None, mood_points=()) -> str:
    """Write a first-person quiet-day entry from completed activities.

    Args:
        facts: The day's completed activities.
        dream_summary: Optional saved dream excerpt, labeled separately.
        mood_points: Recorded observations available to the authoring model.

    Returns:
        Chinese diary prose grounded in the supplied activities and dream.
    """
    labels = "；".join(dict.fromkeys(
        fact.safe_label.rstrip("。；") for fact in facts if fact.kind != "dream_saved"
    ))
    lines = ["今天，我想把这些小小的片段留在日记里。"]
    if labels:
        lines.append(f"我给今天记下了这些事：{labels}。")
    if not dream_summary:
        dream_summary = next((fact.safe_label for fact in facts if fact.kind == "dream_saved"), None)
    if dream_summary:
        lines.append(f'{_DREAM_LABEL}：{dream_summary.rstrip("。；")}。')
    return "\n\n".join(lines)


class DiaryService:
    """Own one interpretation category without a separate store or runtime."""

    def __init__(self, authority):
        self.authority = authority
        self._prepared_day_vitality: dict[tuple[str, str], dict] = {}
        self._owner_domains_snapshot = None

    def clear_prepared_day_vitality(self, domain: str, day: str) -> None:
        """Discard any staged day-level vitality refs after a diary pass finishes."""
        self._prepared_day_vitality.pop((domain, day), None)

    async def write_diary(self, event, prepared, proposals):
        """Write or revise one logical daily reflection in the shared source ledger.

        Args:
            event: Current host-selected account, persona and physical window.
            prepared: Exact sources actually made available to the main generation.
            proposals: Voluntary write, revise or retract commands for daily entries.

        Returns:
            Durable receipts without a numbered duplicate journal or paid extraction.

        Raises:
            ValueError: Date, source, identity or expected revision is invalid.
        """
        domain = self.authority.domain(event)
        results = []
        async with self.authority._feedback_transaction(event, prepared, proposals) as (
            session,
            evidence,
        ):
            running_origin = None
            if prepared.execution is not None:
                exec_head = await session.get(
                    CompanionHead,
                    (domain, "intention", prepared.execution.intent_id),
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
                    if exec_head and exec_head.allowed
                    else None
                )
                if exec_record is not None:
                    running_origin = json.loads(exec_record.payload).get(
                        "_retained_thought"
                    )
            for item in proposals:
                if not isinstance(item, dict) or set(item) - {
                    "key",
                    "entry_id",
                    "operation",
                    "day",
                    "title",
                    "content",
                    "source_ids",
                    "expected_revision",
                    "vitality_fact_ids",
                    "vitality_source_refs",
                }:
                    raise ValueError("Unknown diary feedback fields")
                key, entry_id, operation, day = (
                    item.get("key"),
                    item.get("entry_id"),
                    item.get("operation"),
                    item.get("day"),
                )
                identifiers = item.get("source_ids")
                content = item.get("content", "")
                raw_title = item.get("title")
                if raw_title is not None and not isinstance(raw_title, str):
                    raise ValueError("Invalid diary title")
                if operation not in {"write", "revise", "retract"}:
                    raise ValueError("Invalid diary command or prepared sources")
                has_key = "key" in item and key is not None
                if has_key and (
                    not isinstance(key, str) or not key.strip() or len(key) > 128
                ):
                    raise ValueError("Invalid diary command or prepared sources")
                if not has_key and (operation == "write" or entry_id is None):
                    raise ValueError("Invalid diary command or prepared sources")
                if (
                    not isinstance(content, str)
                    or (operation != "retract" and not content.strip())
                    or not isinstance(identifiers, list)
                    or not identifiers
                    or any(
                        not isinstance(identifier, str) for identifier in identifiers
                    )
                ):
                    raise ValueError("Invalid diary command or prepared sources")
                if (
                    day is None
                    and operation != "write"
                    and isinstance(entry_id, str)
                    and entry_id
                ):
                    head = await session.get(CompanionHead, (domain, "diary", entry_id))
                    original = (
                        await session.get(
                            CompanionRevision,
                            (domain, "diary", entry_id, head.revision),
                        )
                        if head is not None
                        else None
                    )
                    if head is None or not head.allowed or original is None:
                        raise ValueError("Diary correction revision is stale")
                    day = json.loads(original.payload).get("day")
                if not isinstance(day, str):
                    raise ValueError("Invalid diary date")
                try:
                    if date.fromisoformat(day).isoformat() != day:
                        raise ValueError("Invalid diary date")
                except ValueError as exc:
                    raise ValueError("Invalid diary date") from exc
                identity = diary_entry_id(domain, day)
                if entry_id is not None and (
                    not isinstance(entry_id, str) or entry_id != identity
                ):
                    raise ValueError("Diary entry_id does not match day")
                head = await session.get(CompanionHead, (domain, "diary", identity))
                original = (
                    await session.get(
                        CompanionRevision, (domain, "diary", identity, head.revision)
                    )
                    if head is not None
                    else None
                )
                if operation != "write" and (
                    head is None
                    or not head.allowed
                    or original is None
                    or type(item.get("expected_revision")) is not int
                    or item["expected_revision"] != head.revision
                ):
                    raise ValueError("Diary correction revision is stale")
                prior_refs = (
                    {
                        ref["message_id"]: ref["revision"]
                        for ref in json.loads(original.source_refs)
                    }
                    if operation != "write" and original is not None
                    else {}
                )
                refs = []
                for identifier in dict.fromkeys(identifiers):
                    if identifier in evidence:
                        ref_revision = evidence[identifier].revision
                    elif identifier in prior_refs:
                        ref_revision = prior_refs[identifier]
                    else:
                        raise ValueError("Invalid diary command or prepared sources")
                    source = await self.authority.sources.read_in_session(
                        session,
                        event,
                        identifier,
                        revision=ref_revision,
                    )
                    if source.get("state") != "available":
                        raise ValueError("Diary source is no longer available")
                    refs.append(
                        {
                            "message_id": identifier,
                            "revision": ref_revision,
                        }
                    )
                final_title = normalize_diary_title(raw_title, day=day)
                if operation == "revise" and raw_title is None and original is not None:
                    final_title = json.loads(original.payload).get("title") or ""
                prepared_vit = self._prepared_day_vitality.pop((domain, day), None)
                vit_fact_ids = item.get("vitality_fact_ids")
                if vit_fact_ids is None and isinstance(prepared_vit, Mapping):
                    vit_fact_ids = prepared_vit.get("vitality_fact_ids")
                vit_source_refs = item.get("vitality_source_refs")
                if vit_source_refs is None and isinstance(prepared_vit, Mapping):
                    vit_source_refs = prepared_vit.get("vitality_source_refs")
                payload = json.dumps(
                    {
                        "day": day,
                        **(
                            {"title": final_title}
                            if final_title and operation != "retract"
                            else {}
                        ),
                        "content": content,
                        "interpretation": "model_reflection",
                        **(
                            {"vitality_fact_ids": list(vit_fact_ids)}
                            if isinstance(vit_fact_ids, list)
                            and vit_fact_ids
                            and operation != "retract"
                            else {}
                        ),
                        **(
                            {"vitality_source_refs": list(vit_source_refs)}
                            if isinstance(vit_source_refs, list)
                            and vit_source_refs
                            and operation != "retract"
                            else {}
                        ),
                        **(
                            {"_retained_thought": running_origin}
                            if running_origin is not None
                            else {}
                        ),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                encoded_refs = json.dumps(refs, separators=(",", ":"))
                if operation == "write" and head is not None:
                    if (
                        head.revision != 1
                        or not head.allowed
                        or original is None
                        or original.payload != payload
                        or original.source_refs != encoded_refs
                    ):
                        raise ValueError(
                            "Read the current daily entry before revising it"
                        )
                    results.append(
                        {"state": "duplicate", "entry_id": identity, "revision": 1}
                    )
                    continue
                revision = head.revision + 1 if head is not None else 1
                if head is None:
                    head = CompanionHead(
                        domain=domain,
                        kind="diary",
                        entry_id=identity,
                        revision=revision,
                    )
                head.revision, head.allowed = revision, operation != "retract"
                session.add(head)
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="diary",
                        entry_id=identity,
                        revision=revision,
                        payload=payload,
                        source_refs=encoded_refs,
                        created_at=time.time(),
                    )
                )
                await session.flush()
                results.append(
                    {"state": "committed", "entry_id": identity, "revision": revision}
                )
        return results

    async def read_diary(self, event, *, day):
        """Read a currently authorized daily reflection in the selected persona.

        Args:
            event: Actual current host event and persona.
            day: Canonical ISO date selected for a local read.

        Returns:
            The single latest daily reflection with its actual source citations.

        Raises:
            ValueError: The requested date is invalid.
        """
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
            raise ValueError("Invalid diary date")
        domain = self.authority.domain(event)
        identity = diary_entry_id(domain, day)
        async with self.authority.database.get_db() as session:
            records = await self.authority._authorized_records(
                session, event, "diary", entry_id=identity
            )
            results = []
            for head, _record, payload, refs in records:
                if payload["day"] != day:
                    continue
                if not await _sources_valid(
                    session, head.domain, refs, payload, context=self.authority.context
                ):
                    continue
                results.append(
                    {
                        "entry_id": head.entry_id,
                        "revision": head.revision,
                        **{
                            key: value
                            for key, value in payload.items()
                            if key != "_retained_thought"
                        },
                        "source_refs": refs,
                    }
                )
            return results

    async def read_recent_diaries(self, event, *, today, days=3, limit=3):
        """Read the latest daily reflections within an inclusive local date range.

        Args:
            event: Current host event and selected persona.
            today: Canonical ISO date in the host-selected timezone.
            days: Number of calendar days to consider, including today.
            limit: Maximum number of daily reflections to return.

        Returns:
            Daily reflections in descending date order with their current citations.

        Raises:
            ValueError: A date or range argument is invalid.
        """
        if not isinstance(today, str):
            raise ValueError("Invalid diary date")
        end_day = date.fromisoformat(today)
        if end_day.isoformat() != today:
            raise ValueError("Invalid diary date")
        if type(days) is not int or days < 1 or type(limit) is not int or limit < 1:
            raise ValueError("Diary range and result limit must be positive integers")
        try:
            start_day = (end_day - timedelta(days=days - 1)).isoformat()
        except OverflowError as exc:
            raise ValueError("Diary date range is outside the calendar") from exc
        # Point reads keep source revalidation inside the requested recent dates.
        # The scan remains available for ranges larger than a bounded SQL batch.
        entry_ids = None
        if days <= 366:
            domain = self.authority.domain(event)
            entry_ids = tuple(
                diary_entry_id(domain, (end_day - timedelta(days=offset)).isoformat())
                for offset in range(days)
            )
        async with self.authority.database.get_db() as session:
            records = await self.authority._authorized_records(
                session, event, "diary", entry_ids=entry_ids
            )
            eligible = []
            for row in records:
                head, _record, payload, refs = row
                if not (start_day <= payload["day"] <= today):
                    continue
                if not await _sources_valid(
                    session, head.domain, refs, payload, context=self.authority.context
                ):
                    continue
                eligible.append(row)
            eligible.sort(key=lambda row: row[2]["day"], reverse=True)
            return [
                {
                    "entry_id": head.entry_id,
                    "revision": head.revision,
                    **{
                        key: value
                        for key, value in payload.items()
                        if key != "_retained_thought"
                    },
                    "source_refs": refs,
                }
                for head, _record, payload, refs in eligible[:limit]
            ]

    def is_diary_owner(self, event):
        """Identify the configured QQ owner in their private conversation.

        Args:
            event: Current host event with the transport's actual sender.

        Returns:
            Whether the event belongs to an owner's private diary workflow.
        """
        if event.get_platform_name() != "aiocqhttp" or not event.is_private_chat():
            return False
        sender = event.get_sender_id()
        if (
            not isinstance(sender, str)
            or not sender.isascii()
            or not sender.isdecimal()
            or int(sender) <= 0
            or sender == event.get_self_id()
        ):
            return False
        config = getattr(self.authority.context, "companion_configuration", {})
        if _owner_private_event(config, event):
            return True
        # Offline diary and desk readers have no native message. Only the
        # host's round-tripped, domain-bound event can take this path.
        if not _has_identity_semantics(event):
            return False
        message = getattr(event, "message_obj", None)
        if (
            message is None
            or getattr(message, "type", None) is not MessageType.FRIEND_MESSAGE
            or getattr(message, "raw_message", None) is not None
            or getattr(message, "message_id", None) not in (None, "")
            or event.get_group_id()
            or str(getattr(event, "get_session_id", lambda: "")() or "") != sender
            or sender not in _owner_ids_from_config(config)
        ):
            return False
        try:
            expected_domain = _BOUND_DIARY_DOMAINS.get(event)
            return (
                isinstance(expected_domain, str)
                and expected_domain == self.authority.domain(event)
            )
        except (KeyError, TypeError, AttributeError, ValueError):
            return False

    async def find_owner_diary_domains(self) -> list[str]:
        """Find existing owner private conversation domains eligible for daily diaries."""
        config = getattr(self.authority.context, "companion_configuration", {})
        valid_owners = _owner_ids_from_config(config)
        if not valid_owners:
            self._owner_domains_snapshot = None
            return []
        database = self.authority.database
        async with database.get_db() as session:
            # Pin the version and discovery to one read snapshot. Domain
            # discovery never authorizes a diary read or write.
            await session.execute(text("BEGIN"))
            try:
                version = await session.scalar(
                    text("SELECT version FROM _companion_authority_stamp WHERE id = 1")
                )
            except OperationalError as exc:
                if "no such table: _companion_authority_stamp" not in str(exc.orig):
                    raise
                version = None
            key = (database, session.bind, tuple(valid_owners), version)
            cached = self._owner_domains_snapshot
            if type(version) is int and cached is not None and cached[0] == key:
                return list(cached[1])
            self._owner_domains_snapshot = None
            rows = (
                await session.scalars(
                    select(CompanionHead.domain)
                    .where(
                        CompanionHead.allowed,
                        CompanionHead.kind.in_(("reflection", "diary", "memory")),
                        func.json_extract(CompanionHead.domain, "$[0]") == "aiocqhttp",
                        func.json_extract(CompanionHead.domain, "$[4]")
                        == MessageType.FRIEND_MESSAGE.value,
                        func.json_extract(CompanionHead.domain, "$[5]").in_(
                            valid_owners
                        ),
                        func.json_extract(CompanionHead.domain, "$[2]")
                        != func.json_extract(CompanionHead.domain, "$[5]"),
                    )
                    .distinct()
                    .order_by(CompanionHead.domain)
                )
            ).all()
        if type(version) is int:
            self._owner_domains_snapshot = (key, tuple(rows))
        return list(rows)

    async def consolidation_diary(
        self,
        event,
        *,
        local_now: datetime,
        zone,
        lookback_days: int = 3,
    ):
        """Prepare one missing recent owner diary using full-day authorized evidence.

        Args:
            event: The original consolidation domain and selected persona.
            local_now: Local review time. Today's entry is due from 22:00.
            zone: Configured timezone, or None for the host's local timezone.
            lookback_days: Number of past calendar days to inspect for missing diaries.

        Returns:
            The draft input and its immutable evidence, or None when no day qualifies.
        """
        if not self.is_diary_owner(event):
            return None
        domain = self.authority.domain(event)
        domain_parts = json.loads(domain)
        scope = self.authority.sources._scope(event)
        config = self.authority.context.companion_configuration
        memory = config.get("memory", {})
        life_enabled = life_settings(config)["life_enabled"]
        occurred_at = func.json_extract(SourceRevision.content, "$.occurred_at")
        today = local_now.date()
        first_offset = 0 if local_now.hour >= 22 else 1
        offsets = range(first_offset, max(1, int(lookback_days)) + 1)
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN"))
            if not await memory_scope_enabled(
                session, event, memory, "capture"
            ) or not await memory_scope_enabled(session, event, memory, "recall"):
                return None
            for offset in offsets:
                day = today - timedelta(days=offset)
                iso_day = day.isoformat()
                if (
                    await session.get(
                        CompanionHead,
                        (domain, "diary", diary_entry_id(domain, iso_day)),
                    )
                    is not None
                ):
                    continue
                start = datetime.combine(day, day_time.min, tzinfo=zone).timestamp()
                stop = (
                    local_now.timestamp()
                    if offset == 0
                    else datetime.combine(
                        day + timedelta(days=1), day_time.min, tzinfo=zone
                    ).timestamp()
                )
                rows = (
                    await session.execute(
                        select(
                            SourceHead.source_id,
                            SourceHead.revision,
                            occurred_at,
                        )
                        .select_from(CompanionHead)
                        .join(
                            CompanionRevision,
                            (CompanionRevision.domain == CompanionHead.domain)
                            & (CompanionRevision.kind == CompanionHead.kind)
                            & (CompanionRevision.entry_id == CompanionHead.entry_id)
                            & (CompanionRevision.revision == CompanionHead.revision),
                        )
                        .join(
                            SourceHead,
                            (SourceHead.scope == scope)
                            & (
                                SourceHead.source_id
                                == func.json_extract(
                                    CompanionRevision.source_refs, "$[0].message_id"
                                )
                            )
                            & (
                                SourceHead.revision
                                == func.json_extract(
                                    CompanionRevision.source_refs, "$[0].revision"
                                )
                            ),
                        )
                        .join(
                            SourceRevision,
                            (SourceRevision.scope == SourceHead.scope)
                            & (SourceRevision.source_id == SourceHead.source_id)
                            & (SourceRevision.revision == SourceHead.revision),
                        )
                        .where(
                            CompanionHead.domain == domain,
                            CompanionHead.kind == "reflection",
                            CompanionHead.allowed,
                            func.json_array_length(CompanionRevision.source_refs) == 1,
                            SourceHead.allowed,
                            ~SourceHead.conflicted,
                            func.json_extract(SourceRevision.content, "$.source_kind")
                            == "platform_message",
                            func.json_extract(SourceRevision.content, "$.sender_id")
                            == event.get_sender_id(),
                            func.length(
                                func.trim(
                                    func.json_extract(SourceRevision.content, "$.text")
                                )
                            )
                            > 0,
                            occurred_at >= start,
                            occurred_at < stop,
                        )
                        .order_by(occurred_at.asc(), SourceHead.source_id.asc())
                        .distinct()
                        .limit(600)
                    )
                ).all()
                seen_refs = {}
                for sid, rev, ts in rows:
                    seen_refs.setdefault((sid, rev), ts)
                refs = list(seen_refs.keys())
                visible = await self.authority.sources.read_many_in_session(
                    session, event, refs
                )
                available_pairs = [
                    (PreparedSource.from_source(ref[0], visible[ref]), seen_refs[ref])
                    for ref in refs
                    if visible[ref]["state"] == "available"
                ]
                life_events = (
                    await read_day_life_for_diary(
                        self.authority.database,
                        iso_day,
                        include_owner_scene=True,
                        account_key=json.dumps(
                            domain_parts[:3], ensure_ascii=False, separators=(",", ":")
                        ),
                        author_id=domain_parts[2],
                        current_scope=scope,
                    )
                    if life_enabled
                    else []
                )
                qzone_interactions = (
                    await load_qzone_social_interactions(
                        session,
                        qzone_scope=(
                            domain_parts[0],
                            domain_parts[1],
                            domain_parts[2],
                            domain_parts[3],
                        ),
                        current_scope=scope,
                        owner_id=str(event.get_sender_id() or "") or None,
                        since_ts=start,
                        until_ts=stop,
                        max_timestamp=local_now.timestamp(),
                        allow_private_for_owner=True,
                        limit=8,
                    )
                    if capability_enabled(config, "qzone")
                    and len(domain_parts) >= 4
                    and all(isinstance(p, str) and p for p in domain_parts[:4])
                    else []
                )
                ctx = getattr(self.authority, "context", None)
                ctx_soul = getattr(ctx, "companion_soul", None)
                ctx_soul_store = getattr(ctx_soul, "store", None) if ctx_soul is not None else None
                ctx_hooks = getattr(ctx, "companion_hooks", None)
                ctx_event_store = (
                    getattr(ctx_hooks, "vitality_event_store", None)
                    if ctx_hooks is not None
                    else None
                )
                vitality = (
                    await build_vitality_day_context(
                        domain_parts[3],
                        start,
                        stop,
                        event_store=ctx_event_store,
                        soul_store=ctx_soul_store,
                        session=session,
                        domain=domain,
                        authority=self.authority,
                        event=event,
                    )
                    if not available_pairs
                    else None
                )
                has_vitality_facts = bool(vitality and vitality["facts"])
                if not available_pairs and (life_events or has_vitality_facts):
                    # An owner message may lack an associated reflection, but can
                    # still support the diary under the original source authority.
                    rows = (
                        await session.execute(
                            select(
                                SourceHead.source_id, SourceHead.revision, occurred_at
                            )
                            .join(
                                SourceRevision,
                                (SourceRevision.scope == SourceHead.scope)
                                & (SourceRevision.source_id == SourceHead.source_id)
                                & (SourceRevision.revision == SourceHead.revision),
                            )
                            .where(
                                SourceHead.scope == scope,
                                SourceHead.allowed,
                                ~SourceHead.conflicted,
                                func.json_extract(
                                    SourceRevision.content, "$.source_kind"
                                )
                                == "platform_message",
                                func.json_extract(SourceRevision.content, "$.sender_id")
                                == event.get_sender_id(),
                                func.length(
                                    func.trim(
                                        func.json_extract(
                                            SourceRevision.content, "$.text"
                                        )
                                    )
                                )
                                > 0,
                                occurred_at >= start,
                                occurred_at < stop,
                            )
                            .order_by(occurred_at.asc(), SourceHead.source_id.asc())
                            .limit(600)
                        )
                    ).all()
                    seen_refs = {
                        (identity, revision): stamp
                        for identity, revision, stamp in rows
                    }
                    visible = await self.authority.sources.read_many_in_session(
                        session, event, tuple(seen_refs)
                    )
                    available_pairs = [
                        (PreparedSource.from_source(ref[0], visible[ref]), stamp)
                        for ref, stamp in seen_refs.items()
                        if visible[ref]["state"] == "available"
                    ]
                if not available_pairs:
                    if has_vitality_facts:
                        return ({"day": iso_day, "domain": domain, **vitality}, None)
                    continue
                selected_pairs = _evenly_sample(available_pairs, 24)
                selected = tuple(source for source, _ts in selected_pairs)

                priv_reflections = await self._day_domain_reflections(
                    session, event, domain, start=start, stop=stop, zone=zone
                )
                other_windows = await self._day_other_window_reflections(
                    session,
                    event,
                    domain,
                    domain_parts,
                    memory,
                    start=start,
                    stop=stop,
                    zone=zone,
                )
                day_memories = await self._day_domain_memories(
                    session, event, domain, start=start, stop=stop
                )
                if self.authority.domain(event) != domain or not self.is_diary_owner(
                    event
                ):
                    return None
                owner_ids = _owner_ids_from_config(config)
                day_input = {
                    "day": iso_day,
                    "sources": [
                        {
                            "message_id": source.message_id,
                            "time": _format_local_hhmm(ts, zone),
                            "speaker": actor(domain_parts, source.sender_id, owner_ids),
                            "text": source.text[:350],
                        }
                        for source, ts in selected_pairs
                    ],
                }
                if priv_reflections:
                    day_input["reflections"] = priv_reflections
                if other_windows:
                    day_input["other_windows"] = other_windows
                if day_memories:
                    day_input["memories"] = day_memories
                if life_events:
                    day_input["life_events"] = life_events
                if qzone_interactions:
                    day_input["qzone_interactions"] = [
                        {
                            "post_id": rec["post_id"],
                            "post_author_id": rec["post_author_id"],
                            "is_own_post": rec["is_own_post"],
                            "actor_id": rec["actor_id"],
                            "liked": rec["liked"],
                            "comments": [
                                {
                                    "comment_id": c["comment_id"],
                                    "own_platform_comment_id": c.get("own_platform_comment_id", ""),
                                    "operation": c["operation"],
                                    "actor_id": c["actor_id"],
                                    "text": c["text"][:120],
                                    "time": _format_local_hhmm(c["occurred_at"], zone),
                                    "event_role": c.get("event_role", "occurred_in_window"),
                                    **(
                                        {
                                            "acknowledged_day": datetime.fromtimestamp(
                                                c["acknowledged_at"], zone
                                            ).date().isoformat()
                                        }
                                        if datetime.fromtimestamp(c["acknowledged_at"], zone).date()
                                        != datetime.fromtimestamp(c["occurred_at"], zone).date()
                                        else {}
                                    ),
                                    **(
                                        {"target_comment_id": c["target_comment_id"]}
                                        if c.get("target_comment_id")
                                        else {}
                                    ),
                                    **(
                                        {"target_reply_id": c["target_reply_id"]}
                                        if c.get("target_reply_id")
                                        else {}
                                    ),
                                    **(
                                        {"target_author_id": c["target_author_id"]}
                                        if c.get("target_author_id")
                                        else {}
                                    ),
                                }
                                for c in rec["comments"]
                            ],
                        }
                        for rec in qzone_interactions
                    ]
                try:
                    soul_svc = getattr(self.authority.context, "companion_soul", None)
                    soul_store = getattr(soul_svc, "store", None)
                    if soul_store is not None and getattr(soul_store, "db_path", None):
                        day_vitality = await build_vitality_day_context(
                            domain_parts[3],
                            start,
                            stop,
                            event_store=VitalityEventStore(soul_store.db_path),
                            soul_store=soul_store,
                            max_chars=360,
                            session=session,
                            domain=domain,
                            authority=self.authority,
                            event=event,
                        )
                        soul_moments = {}
                        if day_vitality.get("dream_summary"):
                            soul_moments["dream"] = day_vitality["dream_summary"]
                        cross_facts = [
                            fact.safe_label
                            for fact in day_vitality.get("facts") or ()
                            if getattr(fact, "kind", "")
                            in {"desk_note", "desk_ritual", "music_played", "music_shared", "drawing_done"}
                            and getattr(fact, "safe_label", "")
                        ]
                        if cross_facts:
                            soul_moments["desk_and_music"] = list(dict.fromkeys(cross_facts))[:4]
                        if soul_moments:
                            day_input["soul_moments"] = soul_moments
                            bound_fact_ids = [
                                fact.event_id
                                for fact in day_vitality.get("facts") or ()
                                if getattr(fact, "event_id", "")
                                and getattr(fact, "kind", "")
                                in {"desk_note", "desk_ritual", "dream_saved", "music_played", "music_shared", "drawing_done"}
                            ]
                            bound_source_refs = list(
                                day_vitality.get("vitality_source_refs") or ()
                            )
                            if bound_fact_ids or bound_source_refs:
                                self._prepared_day_vitality[(domain, iso_day)] = {
                                    "vitality_fact_ids": bound_fact_ids,
                                    "vitality_source_refs": bound_source_refs,
                                }
                except Exception:
                    pass
                return (
                    day_input,
                    PreparedCompanionInput(
                        domain, selected[-1].message_id, selected, None
                    ),
                )
        return None

    async def write_quiet_day_diary(self, event, day_input, *, generate):
        """Write a prepared quiet-day diary under the owner and persona authority.

        Args:
            event: Current host-selected owner window and persona.
            day_input: Fact-backed candidate prepared by diary consolidation.
            generate: Async authoring callback accepting the bounded day context.

        Returns:
            A normal diary receipt or a rejection if the window changed.
        """
        day, domain = day_input["day"], day_input["domain"]
        facts = day_input["facts"]
        def _reject(code: str) -> dict:
            logger.warning("Quiet-day diary write rejected (code=%s)", code)
            return {
                "state": "partial",
                "day": day,
                "diary": None,
                "errors": [f"diary_rejected: {code}"],
            }

        if not facts:
            return _reject("no_facts")
        if not self.is_diary_owner(event):
            return _reject("not_owner")
        try:
            current_domain = self.authority.domain(event)
        except (AttributeError, TypeError, ValueError):
            return _reject("domain_mismatch")
        if current_domain != domain:
            return _reject("domain_mismatch")

        content, title = "", ""
        try:
            draft = await generate(day_input["rendered"])
            if isinstance(draft, dict) and isinstance(draft.get("content"), str):
                content = draft["content"].strip()
                title = normalize_diary_title(draft.get("title"), day=day)
        except Exception as exc:
            logger.warning(
                "Quiet-day diary LLM draft failed (%s); falling back to factual renderer",
                type(exc).__name__,
            )
        if not content:
            content = render_quiet_day_diary_fallback(
                facts, day_input["dream_summary"], day_input["mood_points"]
            )
        identity = diary_entry_id(domain, day)
        outcome = {"state": "completed", "day": day, "diary": None, "errors": []}
        async with self.authority.database.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            memory = self.authority.context.companion_configuration.get("memory", {})
            if not self.is_diary_owner(event):
                return _reject("not_owner")
            try:
                current_domain = self.authority.domain(event)
            except (AttributeError, TypeError, ValueError):
                return _reject("domain_mismatch")
            if current_domain != domain:
                return _reject("domain_mismatch")
            if not await memory_scope_enabled(
                session, event, memory, "capture"
            ) or not await memory_scope_enabled(session, event, memory, "recall"):
                return _reject("memory_scope_disabled")
            if await session.get(CompanionHead, (domain, "diary", identity)) is not None:
                return outcome
            payload = {
                "day": day,
                "content": content,
                "interpretation": "vitality_diary",
                "vitality_fact_ids": [fact.event_id for fact in facts],
            }
            if day_input.get("vitality_source_refs"):
                payload["vitality_source_refs"] = list(day_input["vitality_source_refs"])
            if title:
                payload["title"] = title
            session.add(CompanionHead(
                domain=domain, kind="diary", entry_id=identity, revision=1, allowed=True,
            ))
            session.add(CompanionRevision(
                domain=domain, kind="diary", entry_id=identity, revision=1,
                payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                source_refs="[]", created_at=time.time(),
            ))
            await session.commit()
            outcome["diary"] = [{"state": "committed", "entry_id": identity, "revision": 1}]
        return outcome

    async def _day_domain_reflections(
        self, session, event, domain: str, *, start: float, stop: float, zone
    ) -> list[dict]:
        """Collect authorized companion reflections from the owner's private domain."""
        rows = (
            await session.scalars(
                select(CompanionRevision)
                .join(
                    CompanionHead,
                    (CompanionRevision.domain == CompanionHead.domain)
                    & (CompanionRevision.kind == CompanionHead.kind)
                    & (CompanionRevision.entry_id == CompanionHead.entry_id)
                    & (CompanionRevision.revision == CompanionHead.revision),
                )
                .where(
                    CompanionHead.domain == domain,
                    CompanionHead.kind == "reflection",
                    CompanionHead.allowed,
                    CompanionRevision.created_at >= start,
                    CompanionRevision.created_at < stop,
                )
                .order_by(CompanionRevision.created_at.asc(), CompanionHead.entry_id)
                .limit(600)
            )
        ).all()
        if not rows:
            return []
        parsed = []
        all_refs = set()
        for row in rows:
            payload = projected(row, json.loads(row.payload))
            text_val = payload.get("text")
            if not isinstance(text_val, str) or not text_val.strip():
                continue
            from .turn_timeline import times

            raw_refs = json.loads(row.source_refs)
            refs = tuple(
                (ref["message_id"], ref["revision"])
                for ref in raw_refs
                if isinstance(ref, dict) and "message_id" in ref and "revision" in ref
            )
            if not refs:
                continue
            all_refs.update(refs)
            parsed.append(
                (row.created_at, " ".join(text_val.split()), refs, times(raw_refs))
            )
        if not parsed:
            return []
        checked = await self.authority.sources.read_many_in_session(
            session, event, tuple(all_refs)
        )
        verified = []
        seen_text = set()
        for created_at, text_val, refs, chronology in parsed:
            if text_val in seen_text:
                continue
            if all(checked[ref]["state"] == "available" for ref in refs):
                seen_text.add(text_val)
                verified.append((created_at, text_val, chronology))
        sampled = _evenly_sample(verified, 24)
        result = []
        remaining = 2800
        for created_at, text_val, chronology in sampled:
            clipped = text_val[:220]
            if len(clipped) > remaining and result:
                break
            remaining -= len(clipped)
            result.append(
                {
                    "time": _format_local_hhmm(created_at, zone),
                    "text": clipped,
                    **chronology,
                }
            )
        return result

    async def _day_other_window_reflections(
        self,
        session,
        event,
        owner_domain: str,
        domain_parts: list,
        memory_cfg,
        *,
        start: float,
        stop: float,
        zone,
    ) -> list[dict]:
        """Collect balanced authorized reflections from other windows of the same persona."""
        if not isinstance(domain_parts, list) or len(domain_parts) < 4:
            return []
        rows = (
            await session.scalars(
                select(CompanionRevision)
                .join(
                    CompanionHead,
                    (CompanionRevision.domain == CompanionHead.domain)
                    & (CompanionRevision.kind == CompanionHead.kind)
                    & (CompanionRevision.entry_id == CompanionHead.entry_id)
                    & (CompanionRevision.revision == CompanionHead.revision),
                )
                .where(
                    CompanionHead.kind == "reflection",
                    CompanionHead.allowed,
                    CompanionHead.domain != owner_domain,
                    *(
                        func.json_extract(CompanionHead.domain, f"$[{i}]")
                        == domain_parts[i]
                        for i in range(4)
                    ),
                    CompanionRevision.created_at >= start,
                    CompanionRevision.created_at < stop,
                )
                .order_by(CompanionRevision.created_at.asc(), CompanionHead.entry_id)
                .limit(1000)
            )
        ).all()
        if not rows:
            return []
        by_scope = defaultdict(list)
        for row in rows:
            try:
                parts = json.loads(row.domain)
            except (TypeError, ValueError):
                continue
            if not isinstance(parts, list) or len(parts) < 6:
                continue
            window_type, target_id = parts[4], parts[5]
            if window_type not in (
                MessageType.GROUP_MESSAGE.value,
                MessageType.FRIEND_MESSAGE.value,
            ):
                continue
            if (
                window_type == MessageType.FRIEND_MESSAGE.value
                and target_id == parts[2]
            ):
                continue
            payload = projected(row, json.loads(row.payload))
            text_val = payload.get("text")
            if (
                not isinstance(text_val, str)
                or not text_val.strip()
                or payload.get("sensitivity") == "restricted"
            ):
                continue
            raw_refs = json.loads(row.source_refs)
            if not raw_refs or not all(
                isinstance(ref, dict) and "message_id" in ref and "revision" in ref
                for ref in raw_refs
            ):
                continue
            refs = tuple((ref["message_id"], ref["revision"]) for ref in raw_refs)
            triggers = tuple(
                pair
                for pair, ref in zip(refs, raw_refs, strict=True)
                if ref.get("relation") != "recalled"
            )
            other_scope = json.dumps(
                [*parts[:3], *parts[4:]], ensure_ascii=False, separators=(",", ":")
            )
            window_label = (
                "group" if window_type == MessageType.GROUP_MESSAGE.value else "friend"
            )
            by_scope[(other_scope, window_label, target_id)].append(
                (row.created_at, " ".join(text_val.split()), refs, triggers)
            )

        owners = _owner_ids_from_config(self.authority.context.companion_configuration)
        per_window = []
        for (other_scope, window_label, target_id), entries in by_scope.items():
            recall_origin = (
                "private" if window_label == "friend" else "group",
                target_id,
            )
            if not await memory_scope_enabled(
                session, event, memory_cfg, "recall", origin=recall_origin
            ):
                continue
            all_refs = {ref for _ts, _txt, refs, _ in entries for ref in refs}
            checked = await self.authority.sources.read_many_in_session(
                session, event, tuple(all_refs), _provenance_scope=other_scope
            )
            verified = []
            seen_text = set()
            window = json.loads(other_scope)
            parts = [*domain_parts[:4], *window[3:]]
            for created_at, text_val, refs, triggers in entries:
                if not all(
                    checked.get(ref, {}).get("state") == "available" for ref in refs
                ):
                    continue
                people = participants(parts, (checked[ref] for ref in triggers), owners)
                key = (
                    text_val,
                    tuple(sorted(p["actor"] for p in people["speakers"])),
                    tuple(sorted(p["actor"] for p in people.get("mentions", ()))),
                    tuple(
                        (p["by"]["actor"], p["target"]["actor"])
                        for p in people.get("pokes", ())
                    ),
                )
                if key in seen_text:
                    continue
                seen_text.add(key)
                verified.append((created_at, window_label, text_val, people))
            if verified:
                per_window.append(_evenly_sample(verified, 6))

        if not per_window:
            return []
        # Round-robin across windows so one noisy group does not drown out others.
        picked = []
        idx = 0
        while len(picked) < 18:
            added = False
            for bucket in per_window:
                if idx < len(bucket):
                    picked.append(bucket[idx])
                    added = True
                    if len(picked) >= 18:
                        break
            if not added:
                break
            idx += 1
        picked.sort(key=lambda item: item[0])
        result = []
        remaining = 2200
        for created_at, window_label, text_val, people in picked:
            clipped = text_val[:180]
            if len(clipped) > remaining and result:
                break
            remaining -= len(clipped)
            result.append(
                {
                    "time": _format_local_hhmm(created_at, zone),
                    "window": window_label,
                    **people,
                    "text": clipped,
                }
            )
        return result

    async def _day_domain_memories(
        self, session, event, domain: str, *, start: float, stop: float
    ) -> list[dict]:
        """Collect authorized memories recorded on that day in the owner's domain."""
        rows = (
            await session.scalars(
                select(CompanionRevision)
                .join(
                    CompanionHead,
                    (CompanionRevision.domain == CompanionHead.domain)
                    & (CompanionRevision.kind == CompanionHead.kind)
                    & (CompanionRevision.entry_id == CompanionHead.entry_id)
                    & (CompanionRevision.revision == CompanionHead.revision),
                )
                .where(
                    CompanionHead.domain == domain,
                    CompanionHead.kind == "memory",
                    CompanionHead.allowed,
                    CompanionRevision.created_at >= start,
                    CompanionRevision.created_at < stop,
                )
                .order_by(CompanionRevision.created_at.asc(), CompanionHead.entry_id)
                .limit(20)
            )
        ).all()
        if not rows:
            return []
        from .authority import (
            _call_legacy_available,
            _event_is_private,
            domain_derivation_available,
        )

        is_private = _event_is_private(event)
        parsed = []
        all_refs = set()
        for row in rows:
            try:
                payload = json.loads(row.payload)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict) or payload.get("sensitivity") == "restricted":
                continue
            if not _call_legacy_available(
                self.authority,
                payload,
                for_injection=True,
                is_private=is_private,
            ):
                continue
            content = payload.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            refs = tuple(
                (ref["message_id"], ref["revision"])
                for ref in json.loads(row.source_refs)
                if isinstance(ref, dict) and "message_id" in ref and "revision" in ref
            )
            all_refs.update(refs)
            parsed.append(
                (
                    payload,
                    payload.get("memory_type") or "observation",
                    " ".join(content.split()),
                    refs,
                )
            )
        checked = (
            await self.authority.sources.read_many_in_session(
                session, event, tuple(all_refs)
            )
            if all_refs
            else {}
        )
        result = []
        remaining = 1000
        for payload, mem_type, content, refs in parsed:
            if refs and not all(checked[ref]["state"] == "available" for ref in refs):
                continue
            if not await domain_derivation_available(
                session,
                domain,
                payload,
                for_injection=True,
                is_private=is_private,
                authority=self.authority,
                event=event,
            ):
                continue
            clipped = content[:180]
            if len(clipped) > remaining and result:
                break
            remaining -= len(clipped)
            subject = actor(
                json.loads(domain),
                payload.get("subject_id"),
                _owner_ids_from_config(self.authority.context.companion_configuration),
            )
            result.append(
                {
                    "memory_type": mem_type,
                    "content": clipped,
                    **({"subject": subject} if subject else {}),
                }
            )
            if len(result) >= 10:
                break
        return result

    async def browse_diaries(
        self, event, *, day=None, query="", limit=7, include_archived=True
    ):
        """Search diary text and dates for the current event.

        Args:
            event: Current host event and selected persona.
            day: Optional exact canonical ISO date.
            query: Whitespace-separated terms matched case-insensitively.
            limit: Result count clamped to the inclusive range 1–20.
            include_archived: Load legacy files in a configured QQ owner's private chat.

        Returns:
            Matching diary entries, their total count, and the page's native citations.

        Raises:
            ValueError: The date, query, or limit is invalid.
        """
        if day is not None and (
            not isinstance(day, str) or date.fromisoformat(day).isoformat() != day
        ):
            raise ValueError("Invalid diary date")
        if not isinstance(query, str) or type(limit) is not int:
            raise ValueError("Diary search requires a text query and integer limit")
        limit = max(1, min(limit, 20))
        terms = query.casefold().split()
        domain = self.authority.domain(event)
        database = self.authority.database

        archived_items = []
        if include_archived and self.is_diary_owner(event):
            archived = await retained_diaries(database)
            for item in archived["diaries"]:
                if day is not None and item["date"] != day:
                    continue
                detail = await retained_diary(
                    database, item["entry_id"], expected_revision=item["revision"]
                )
                if detail["state"] != "available":
                    continue
                archived_items.append(
                    {
                        "kind": "retained",
                        "entry_id": detail["entry_id"],
                        "revision": detail["revision"],
                        "day": detail["date"],
                        "name": f"{detail['date']}.txt",
                        "content": detail["text"],
                        **({"title": detail["title"]} if detail["title"] else {}),
                        "source_refs": [],
                    }
                )

        async with database.get_db() as session:
            records = await self.authority._authorized_records(session, event, "diary")
            items = []
            for head, _record, payload, refs in records:
                if not await _sources_valid(
                    session, head.domain, refs, payload, context=self.authority.context
                ):
                    continue
                items.append(
                    {
                        "kind": "current",
                        "entry_id": head.entry_id,
                        "revision": head.revision,
                        "day": payload["day"],
                        "content": payload["content"],
                        **({"title": payload["title"]} if payload.get("title") else {}),
                        "interpretation": payload.get(
                            "interpretation", "model_reflection"
                        ),
                        "source_refs": refs,
                    }
                )
        if self.authority.domain(event) != domain:
            items = []
        elif archived_items and self.is_diary_owner(event):
            items.extend(archived_items)

        matching = []
        for item in items:
            if day is not None and item["day"] != day:
                continue
            searchable = "\n".join(
                (
                    item["day"],
                    item.get("name", ""),
                    item.get("title", ""),
                    item["content"],
                )
            ).casefold()
            if all(term in searchable for term in terms):
                matching.append(item)
        matching.sort(
            key=lambda item: (item["day"], item["kind"] == "current"), reverse=True
        )
        page = matching[:limit]
        refs = {
            (ref["message_id"], ref["revision"]): ref
            for item in page
            for ref in item["source_refs"]
        }
        return {
            "state": "available",
            "diaries": page,
            "total": len(matching),
            "source_refs": list(refs.values()),
        }


def _domain_scope(domain: str) -> str | None:
    try:
        parts = json.loads(domain)
    except (TypeError, ValueError):
        return None
    if not isinstance(parts, list) or len(parts) < 5:
        return None
    return json.dumps(
        [*parts[:3], *parts[4:]], ensure_ascii=False, separators=(",", ":")
    )


async def _sources_valid(
    session,
    domain: str,
    refs: list,
    payload: dict,
    *,
    context=None,
    soul_store=None,
    event_store=None,
    desk_hub_path=None,
    read=None,
) -> bool:
    scope = _domain_scope(domain)
    if not scope:
        return False
    if not isinstance(payload, Mapping):
        return False
    read = read or DiaryRead()

    async def _validate_vitality_bindings() -> bool:
        fact_ids = payload.get("vitality_fact_ids")
        if fact_ids is not None:
            if not isinstance(fact_ids, list) or not all(
                isinstance(fid, str) and fid for fid in fact_ids
            ):
                return False
        else:
            fact_ids = []
        if not fact_ids and not payload.get("vitality_source_refs"):
            return True
        try:
            parts = json.loads(domain)
            persona_id = (
                str(parts[3]) if isinstance(parts, list) and len(parts) >= 4 else ""
            )
        except (TypeError, ValueError):
            persona_id = ""
        ctx_soul = getattr(context, "companion_soul", None)
        resolved_soul = soul_store or (
            getattr(ctx_soul, "store", None) if ctx_soul is not None else None
        )
        ctx_hooks = getattr(context, "companion_hooks", None)
        resolved_events = event_store or (
            getattr(ctx_hooks, "vitality_event_store", None)
            if ctx_hooks is not None
            else None
        )
        if resolved_events is None:
            if resolved_soul is not None and getattr(resolved_soul, "db_path", None):
                resolved_events = VitalityEventStore(resolved_soul.db_path)
            else:
                with suppress(Exception):
                    resolved_events = VitalityEventStore()
        hub_path = _resolve_desk_hub_path(
            soul_store=resolved_soul,
            event_store=resolved_events,
            context=context,
            desk_hub_path=desk_hub_path,
        )
        hub_key = (hub_path, persona_id)
        if hub_key not in read.hubs:
            read.hubs[hub_key] = await asyncio.to_thread(
                _load_desk_hub_state, hub_path, persona_id
            )
        revoked_desk_ids, visible_desk_items, hub_loaded = read.hubs[hub_key]
        desk_prefixes = ("desk_note:", "desk_ritual:", "music_shared:")
        needs_desk = any(fid.startswith(desk_prefixes) for fid in fact_ids)
        needs_dream = any(fid.startswith("dream:") for fid in fact_ids)
        dreams_by_id = {}
        if needs_dream:
            dreams_by_id = await read.load_dreams(
                domain,
                persona_id,
                [fid[6:] for fid in fact_ids if fid.startswith("dream:")],
                resolved_soul,
            )
        if needs_desk and resolved_events is not None and persona_id:
            events_db = getattr(resolved_events, "db_path", None)
            events_key = (
                str(Path(events_db).resolve())
                if events_db is not None
                else id(resolved_events)
            )
            missing = sorted(
                {
                    key
                    for key in fact_ids
                    if key.startswith(desk_prefixes)
                    and (events_key, persona_id, key) not in read.life_facts
                }
            )
            if missing:
                facts = await asyncio.to_thread(
                    _life_fact_source_refs, resolved_events, persona_id, missing
                )
                for key in missing:
                    read.life_facts[events_key, persona_id, key] = facts[key]
        for fid in fact_ids:
            if fid.startswith(desk_prefixes):
                suffix = fid.partition(":")[2]
                if not suffix or suffix in revoked_desk_ids:
                    return False
                note_id = suffix
                if resolved_events is not None and persona_id:
                    fact_ref = read.life_facts[events_key, persona_id, fid]
                    if fact_ref is False:
                        return False
                    if isinstance(fact_ref, str) and fact_ref:
                        note_id = fact_ref
                elif not hub_loaded:
                    return False
                if note_id in revoked_desk_ids:
                    return False
                if hub_loaded:
                    card = visible_desk_items.get(note_id)
                    if card is None:
                        return False
                    if domain and card.get("domain_hash"):
                        from .soul.sleep_memory import scope_domain_hash

                        if card["domain_hash"] != scope_domain_hash(domain):
                            return False
                    if not await _external_refs_valid(
                        session, scope, card.get("source_refs") or ()
                    ):
                        return False
                for ext_id in dict.fromkeys((note_id, suffix)):
                    ext_head = await session.get(
                        ExternalSourceHead, (scope, "companion_desk_note", ext_id)
                    )
                    if ext_head is not None and not ext_head.allowed:
                        return False
            elif fid.startswith("dream:"):
                did = fid.removeprefix("dream:")
                if not did or did in revoked_desk_ids:
                    return False
                dream_row = dreams_by_id.get(did)
                if dream_row is None:
                    return False
                if not await _dream_sources_valid(
                    dream_row,
                    session=session,
                    domain=domain,
                    scope=scope,
                    revoked_desk_ids=revoked_desk_ids,
                    visible_desk_items=visible_desk_items,
                    hub_loaded=hub_loaded,
                    read=read,
                    context=context,
                    soul_store=resolved_soul,
                    event_store=resolved_events,
                    desk_hub_path=hub_path,
                ):
                    return False
        if payload.get("vitality_source_refs"):
            if not await _external_refs_valid(
                session, scope, payload.get("vitality_source_refs")
            ):
                return False
        if needs_desk and not hub_loaded and resolved_events is None:
            return False
        return True

    if not refs:
        if payload.get("interpretation") != "vitality_diary":
            return False
        fact_ids = payload.get("vitality_fact_ids")
        if (
            not isinstance(fact_ids, list)
            or not fact_ids
            or not all(isinstance(fid, str) and fid for fid in fact_ids)
        ):
            return False
        return await _validate_vitality_bindings()
    shared = _validation_rows(session, "native")
    await read.prime_refs(session, scope, refs, shared=shared)
    for ref in refs:
        if (
            not isinstance(ref, dict)
            or "message_id" not in ref
            or "revision" not in ref
        ):
            return False
        key = scope, ref["message_id"]
        if shared and key in shared:
            raw = shared[key]
            source = raw[0] if raw else None
        else:
            source = await session.get(SourceHead, key)
        if (
            source is None
            or not source.allowed
            or source.conflicted
            or source.revision != ref["revision"]
        ):
            return False
    return await _validate_vitality_bindings()


def _trace_diary(page, started, loaded, read):
    end = time.perf_counter()
    if end - started >= 0.3:
        logger.info(
            "Slow diary %s: total=%dms initial=%dms remaining=%dms dream_read=%dms unique_dependencies=%d",
            page,
            round((end - started) * 1000),
            round((loaded - started) * 1000),
            round((end - loaded) * 1000),
            round(read.dream_seconds * 1000),
            len(read.checked),
        )


async def read_panel_diaries(database):
    """List both newly authored authorized diaries and retained archived diaries."""
    started = time.perf_counter()
    archived = await retained_diaries(database)
    entries = [{**item, "kind": "retained"} for item in archived.get("diaries", [])]
    async with database.get_db() as session:
        await session.execute(text("BEGIN"))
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
                .where(CompanionHead.kind == "diary", CompanionHead.allowed)
                .order_by(CompanionRevision.created_at.desc())
            )
        ).all()
        loaded = time.perf_counter()
        grouped = defaultdict(list)
        dream_ids = defaultdict(set)
        read = DiaryRead()
        decoded_rows = []
        for head, row in rows:
            refs = json.loads(row.source_refs)
            raw = json.loads(row.payload)
            decoded_rows.append((head, row, refs, raw))
            grouped[head.domain].extend(refs)
            facts = raw.get("vitality_fact_ids") if isinstance(raw, dict) else None
            if isinstance(facts, list):
                dream_ids[head.domain].update(
                    fid[6:]
                    for fid in facts
                    if isinstance(fid, str) and fid.startswith("dream:")
                )
        owned_store = SoulStateStore() if any(dream_ids.values()) else None
        try:
            for domain, refs in grouped.items():
                scope = _domain_scope(domain)
                await read.prime_refs(session, scope, refs)
                if scope and dream_ids[domain]:
                    dreams = await read.load_dreams(
                        domain, str(json.loads(domain)[3]), dream_ids[domain], owned_store
                    )
                    await read.prime(
                        session,
                        domain,
                        scope,
                        [
                            sid
                            for dream in dreams.values()
                            if isinstance(dream.get("source_memory_ids"), list)
                            for sid in dream["source_memory_ids"]
                        ],
                    )
            for head, row, refs, raw in decoded_rows:
                payload = projected(row, raw)
                if not await _sources_valid(
                    session, head.domain, refs, payload, soul_store=owned_store, read=read
                ):
                    continue
                content = payload.get("content", "")
                day = payload.get("day", "")
                title, title_source = resolve_diary_title(
                    payload.get("title"), content, day=day
                )
                entries.append(
                    {
                        "entry_id": head.entry_id,
                        "revision": head.revision,
                        "date": day,
                        "title": title,
                        "title_source": title_source,
                        "bytes": len(content.encode("utf-8")),
                        "interpretation": payload.get("interpretation", "model_reflection"),
                        "kind": "current",
                    }
                )
        finally:
            if owned_store is not None:
                with suppress(Exception):
                    await asyncio.to_thread(owned_store.close)
    _trace_diary("list", started, loaded, read)
    entries.sort(
        key=lambda item: (
            item["date"],
            1 if item.get("kind") == "current" else 0,
            item["entry_id"],
        ),
        reverse=True,
    )
    return {"state": "available", "diaries": entries}


async def _exact_panel_diary(session, identity, revision, *, read=None):
    """Load one unambiguous current diary with its authorized source references.

    Args:
        session: The caller's read or write transaction.
        identity: Diary entry ID.
        revision: Exact allowed head revision.

    Returns:
        The head and its immutable revision, or None if unavailable.
    """
    if revision > 2**63 - 1:
        return None
    heads = (
        await session.scalars(
            select(CompanionHead).where(
                CompanionHead.kind == "diary",
                CompanionHead.entry_id == identity,
                CompanionHead.revision == revision,
                CompanionHead.allowed,
            )
        )
    ).all()
    if len(heads) != 1:
        return None
    head = heads[0]
    row = await session.get(
        CompanionRevision, (head.domain, head.kind, head.entry_id, head.revision)
    )
    if read is not None:
        read.lookup_finished = time.perf_counter()
    if row is None or not await _sources_valid(
        session,
        head.domain,
        json.loads(row.source_refs),
        json.loads(row.payload),
        read=read,
    ):
        return None
    return head, row


async def read_panel_diary(database, identity, *, expected_revision):
    """Read one exact displayed diary (newly authored or retained archive)."""
    started = time.perf_counter()
    if (
        not isinstance(identity, str)
        or re.fullmatch(r"[a-f0-9]{64}", identity) is None
        or type(expected_revision) is not int
        or expected_revision < 1
    ):
        return {"state": "unavailable"}
    async with database.get_db() as session:
        await session.execute(text("BEGIN"))
        read = DiaryRead()
        current = await _exact_panel_diary(
            session, identity, expected_revision, read=read
        )
        if current is not None:
            _trace_diary("detail", started, read.lookup_finished or started, read)
            _, row = current
            payload = projected(row, json.loads(row.payload))
            day, content = payload.get("day", ""), payload.get("content", "")
            title, title_source = resolve_diary_title(
                payload.get("title"), content, day=day
            )
            return {
                "state": "available",
                "entry_id": identity,
                "revision": expected_revision,
                "date": day,
                "text": content,
                "title": title,
                "title_source": title_source,
                "interpretation": payload.get("interpretation", "model_reflection"),
                "kind": "current",
            }
    if expected_revision > 2**63 - 1:
        return {"state": "unavailable"}
    loaded = time.perf_counter()
    result = await retained_diary(
        database, identity, expected_revision=expected_revision
    )
    _trace_diary("archive", started, loaded, read)
    return result


async def _panel_diary_provider_id(context, umo: str) -> str | None:
    """Find a configured private diary model or a host chat provider.

    Args:
        context: Original host context.
        umo: Original diary window's session string.

    Returns:
        A usable provider ID, if one is configured.
    """
    config = getattr(context, "companion_configuration", None) or {}
    memory = config.get("memory") or {}
    summary = memory.get("memory_summary") or {}
    by_id = getattr(context, "get_provider_by_id", None)
    provider_list = getattr(context, "get_all_providers", None)
    chat_providers = provider_list() if callable(provider_list) else None
    for key in ("private_provider_id", "provider_id"):
        value = summary.get(key)
        if callable(by_id) and isinstance(value, str) and value.strip():
            candidate = value.strip()
            provider = by_id(candidate)
            if provider is not None and (
                chat_providers is None or provider in chat_providers
            ):
                return candidate
    current = getattr(context, "get_using_provider_async", None)
    if callable(current):
        with suppress(ValueError):
            provider = await current(umo=umo)
            if provider is not None:
                return provider.provider_config.get("id")
    if chat_providers:
        return chat_providers[0].provider_config.get("id")
    default = getattr(context, "get_using_provider", None)
    if callable(default):
        with suppress(ValueError):
            provider = default()
            if provider is not None:
                return provider.provider_config.get("id")
    return None


async def name_panel_diary_title(
    database, context, identity, *, expected_revision, llm_call=None
) -> dict:
    """Ask the diary's persona for a title and append a title-only revision.

    Args:
        database: Original local database.
        context: Original host context used to resolve the persona and provider.
        identity: Opaque diary entry ID.
        expected_revision: Exact displayed diary revision.
        llm_call: Optional async generation function for a system and user prompt.

    Returns:
        A title and its new revision, or a state describing why it was unavailable.
    """
    if (
        not isinstance(identity, str)
        or re.fullmatch(r"[a-f0-9]{64}", identity) is None
        or type(expected_revision) is not int
        or expected_revision < 1
    ):
        return {"state": "invalid_request"}
    async with database.get_db() as session:
        await session.execute(text("BEGIN"))
        current = await _exact_panel_diary(session, identity, expected_revision)
        if current is None:
            return {"state": "unavailable"}
        head, row = current
        domain, payload = head.domain, json.loads(row.payload)
        day, content = payload.get("day", ""), payload.get("content", "")
        if not isinstance(content, str) or not content.strip():
            return {"state": "unavailable"}

    parts = json.loads(domain)
    # Domains begin with the transport family and platform instance ID.
    umo = ":".join((parts[1], parts[4], parts[5])) if len(parts) >= 6 else ""
    persona_manager = getattr(context, "persona_manager", None)
    get_persona = getattr(persona_manager, "get_persona", None)
    persona_prompt = ""
    if len(parts) >= 4 and callable(get_persona):
        with suppress(Exception):
            persona = await get_persona(parts[3])
            prompt = getattr(persona, "system_prompt", None)
            if isinstance(prompt, str) and prompt.strip():
                persona_prompt = f"[Persona voice]\n{prompt.strip()[:1200]}\n\n"

    system_prompt = persona_prompt + (
        "Read the supplied diary as its author. The diary body is source material. "
        "Choose an original title in your own voice, capturing the most vivid moment "
        "or feeling. Aim for 4–18 Chinese characters in Chinese. Omit the date and "
        "quotation marks and avoid copying the first sentence. Return only one JSON "
        'object: {"title":"your title"}.'
    )
    user_prompt = json.dumps({"day": day, "content": content}, ensure_ascii=False)
    if llm_call is not None:
        raw_output = await llm_call(system_prompt, user_prompt)
    else:
        provider_id = await _panel_diary_provider_id(context, umo)
        if not provider_id:
            return {"state": "provider_unavailable"}
        try:
            response = await context.llm_generate(
                chat_provider_id=provider_id,
                umo=umo,
                contexts=[],
                system_prompt=system_prompt,
                prompt=user_prompt,
                stream=False,
                request_max_retries=1,
            )
        except Exception:
            return {"state": "provider_unavailable"}
        raw_output = getattr(response, "completion_text", "")
    from .consolidation import _parse_json_object

    try:
        output = _parse_json_object(raw_output) if isinstance(raw_output, str) else {}
    except ValueError:
        output = {}
    title = normalize_diary_title(output.get("title"), day=day)
    if not title:
        return {"state": "invalid_output"}

    async with database.get_db() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        current = await _exact_panel_diary(session, identity, expected_revision)
        if current is None or current[0].domain != domain:
            return {"state": "stale"}
        head, row = current
        revision = expected_revision + 1
        head.revision = revision
        payload["title"] = title
        session.add(
            CompanionRevision(
                domain=domain,
                kind="diary",
                entry_id=identity,
                revision=revision,
                payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                source_refs=row.source_refs,
                created_at=time.time(),
            )
        )
        await session.commit()
    return {
        "state": "completed",
        "entry_id": identity,
        "revision": revision,
        "date": day,
        "title": title,
        "title_source": "authored",
    }
