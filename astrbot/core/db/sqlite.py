import asyncio
import copy
import hashlib
import json
import random
import sqlite3
import threading
import time
import typing as T
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from deprecated import deprecated
from sqlalchemy import CursorResult, Row, Text, case, cast, literal, not_
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlmodel import col, delete, desc, func, or_, select, text, update

from astrbot.core.agent.message import _binding_digest
from astrbot.core.db import (
    BaseDatabase,
    FairWriteCoordinator,
    is_retryable_sqlite_error,
    run_idempotent_tx,
)
from astrbot.core.db.po import (
    ApiKey,
    Attachment,
    ChatUIProject,
    CommandConfig,
    CommandConflict,
    ConversationV2,
    CronJob,
    Persona,
    PersonaFolder,
    PlatformMessageHistory,
    PlatformSession,
    PlatformStat,
    Preference,
    ProviderStat,
    SessionProjectRelation,
    SQLModel,
    UmoAlias,
    UmoSender,
    WebChatThread,
)
from astrbot.core.db.po import (
    Platform as DeprecatedPlatformStat,
)
from astrbot.core.db.po import (
    Stats as DeprecatedStats,
)
from astrbot.core.sentinels import NOT_GIVEN
from astrbot.core.utils.turn_timing import (
    get_turn_timing,
    record_lock_contention,
    register_write_lock_holder,
    release_write_lock_holder,
)

TxResult = T.TypeVar("TxResult")
CRON_FIELD_NOT_SET = object()


def _chunked_blake2b_str(value: str, chunk_size: int = 262_144) -> str:
    """Compute a 16-byte blake2b hex digest without encoding the full string at once."""
    hasher = hashlib.blake2b(digest_size=16)
    for idx in range(0, len(value), chunk_size):
        hasher.update(value[idx : idx + chunk_size].encode("utf-8"))
    return hasher.hexdigest()


def _iter_history_items_with_offsets(
    raw: str, deserialize: Callable
) -> T.Iterator[tuple[object, int, int]]:
    """Yield ``(item, start, end)`` for streaming JSON arrays so callers can re-read one row lazily."""
    bounds = (
        _json_array_bounds(raw)
        if deserialize is json.loads and len(raw) > 1_048_576
        else None
    )
    if bounds is None:
        rows = deserialize(raw)
        if isinstance(rows, list):
            for item in rows:
                yield item, -1, -1
        return
    start, end = bounds
    pos = start + 1
    decoder = json.JSONDecoder()
    while pos < end and raw[pos] in " \n\r\t":
        pos += 1
    if pos == end:
        return
    while True:
        item_start = pos
        item, pos = decoder.raw_decode(raw, pos)
        yield item, item_start, pos
        del item
        while pos < end and raw[pos] in " \n\r\t":
            pos += 1
        if pos == end:
            return
        if pos > end or raw[pos] != ",":
            raise json.JSONDecodeError("Expected a comma", raw, pos)
        pos += 1
        while pos < end and raw[pos] in " \n\r\t":
            pos += 1


def _history_items(raw: str, deserialize: Callable) -> T.Iterator[object]:
    """Scan large archives one row at a time without retaining the full JSON tree.

    Consume the iterator fully before committing. The stock decoder handles
    individual rows so nested arrays, escaped text and numeric values keep the
    same semantics. Configured deserializers always own the complete document.
    """
    for item, _start, _end in _iter_history_items_with_offsets(raw, deserialize):
        yield item


def _json_array_bounds(raw: str) -> tuple[int, int] | None:
    """Return inclusive ``(start, end)`` indexes if ``raw`` is a ``[...]`` array."""
    if not raw:
        return None
    end_idx = len(raw) - 1
    while end_idx >= 0 and raw[end_idx] in " \t\r\n":
        end_idx -= 1
    if end_idx < 1 or raw[end_idx] != "]":
        return None
    start_idx = 0
    while start_idx < end_idx and raw[start_idx] in " \t\r\n":
        start_idx += 1
    if raw[start_idx] != "[":
        return None
    return start_idx, end_idx


def _extract_binding_parts(
    item: object,
) -> (
    tuple[
        str,
        str,
        bool,
        frozenset[tuple[str, str]],
        frozenset[tuple[str, ...]],
        frozenset[tuple[str, str, str]],
    ]
    | None
):
    if not isinstance(item, dict):
        return None
    binding = item.get("_source_binding")
    if not isinstance(binding, dict):
        return None
    scope = str(binding.get("scope") or "")
    persona_id = str(binding.get("persona_id") or "")
    complete = bool(binding.get("complete"))
    own_keys: set[tuple[str, str]] = set()
    own_native: list[tuple[str, ...]] = []
    own_ext: list[tuple[str, str, str]] = []
    refs = binding.get("source_refs")
    if isinstance(refs, list):
        for ref in refs:
            if isinstance(ref, (list, tuple)) and len(ref) >= 1 and ref[0]:
                if scope:
                    own_keys.add((scope, str(ref[0])))
                own_native.append(tuple(str(part) for part in ref))
            elif isinstance(ref, dict) and ref.get("message_id"):
                if scope:
                    own_keys.add((scope, str(ref["message_id"])))
    ext_refs = binding.get("external_refs")
    if isinstance(ext_refs, list):
        for ref in ext_refs:
            if not isinstance(ref, dict):
                continue
            ref_scope = str(ref.get("scope") or scope)
            ns = str(ref.get("namespace") or "")
            sid = str(ref.get("source_id") or "")
            rev = str(ref.get("revision") or "")
            if ref_scope and sid:
                own_keys.add((ref_scope, f"ext:{ns}:{sid}:{rev}"))
            own_ext.append((ns, sid, rev))
    return (
        scope,
        persona_id,
        complete,
        frozenset(own_keys),
        frozenset(own_native),
        frozenset(own_ext),
    )

def _extract_intent_id(item: object) -> str:
    if not isinstance(item, dict):
        return ""
    raw = item.get("_delivery_intent_id")
    return str(raw).strip() if isinstance(raw, str) and raw.strip() else ""

def _extract_segment_id(item: object) -> str:
    if not isinstance(item, dict):
        return ""
    raw = item.get("_turn_segment_id")
    return str(raw).strip() if isinstance(raw, str) and raw.strip() else ""

def _user_content_fingerprint(item: object) -> str | None:
    if not isinstance(item, dict):
        return None
    payload = json.dumps(
        item.get("content"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_APPEND_SUMMARY_CACHE_MAX = 8
_APPEND_SUMMARY_TAIL_BINDINGS = 8
_ACTIVE_BINDING_FRONTIER_MAX = 16
_APPEND_SUMMARY_CACHE_LOCK = threading.Lock()


@dataclass(slots=True)
class _AppendPhase1Summary:
    """Lightweight read-only dedup/binding summary (never retains raw history JSON).

    Only retains cumulative binding frozensets for the most recent
    ``_APPEND_SUMMARY_TAIL_BINDINGS`` messages (indices >= ``tail_start``) so
    long histories never pin O(N^2) frozenset pyramids in process RAM.
    """

    db_ref: weakref.ref[object]
    had_existing: bool
    existing_count: int
    tail_start: int
    seen_user_sources: frozenset[tuple[str, str]]
    seen_intents: frozenset[str]
    seen_segments: frozenset[str]
    existing_bindings: dict[
        int,
        tuple[
            str,
            str,
            bool,
            frozenset[tuple[str, ...]],
            frozenset[tuple[str, str, str]],
            str,
        ],
    ]
    existing_keys: dict[int, frozenset[tuple[str, str]]]
    existing_digests: dict[int, str]
    existing_user_indices: tuple[int, ...]
    existing_user_content_fps: dict[int, str | None]
    intent_to_existing: dict[str, int]
    seg_to_existing: dict[str, int]
    array_bounds: tuple[int, int] | None


@dataclass(slots=True)
class _AppendSummaryUpdate:
    new_len: int
    new_digest: str
    summary: _AppendPhase1Summary


class _SummaryCacheFallback(Exception):
    """Internal signal to fall back from cached summary to full JSON scan."""


_APPEND_SUMMARY_CACHE: OrderedDict[
    tuple[int, str, int, str], _AppendPhase1Summary
] = OrderedDict()


def _lookup_append_summary(
    db: object, cid: str, prev_len: int, prev_digest: str
) -> _AppendPhase1Summary | None:
    key = (id(db), cid, prev_len, prev_digest)
    with _APPEND_SUMMARY_CACHE_LOCK:
        entry = _APPEND_SUMMARY_CACHE.get(key)
        if entry is None:
            return None
        if entry.db_ref() is not db:
            _APPEND_SUMMARY_CACHE.pop(key, None)
            return None
        _APPEND_SUMMARY_CACHE.move_to_end(key)
        return entry


def _store_append_summary(
    db: object, cid: str, update_info: _AppendSummaryUpdate
) -> None:
    db_id = id(db)
    new_key = (db_id, cid, update_info.new_len, update_info.new_digest)
    with _APPEND_SUMMARY_CACHE_LOCK:
        # Evict older digests for the same conversation so one active chat
        # cannot consume multiple LRU slots across turns.
        stale_keys = [
            k
            for k in _APPEND_SUMMARY_CACHE
            if k[0] == db_id and k[1] == cid and k != new_key
        ]
        for k in stale_keys:
            _APPEND_SUMMARY_CACHE.pop(k, None)
        _APPEND_SUMMARY_CACHE[new_key] = update_info.summary
        _APPEND_SUMMARY_CACHE.move_to_end(new_key)
        while len(_APPEND_SUMMARY_CACHE) > _APPEND_SUMMARY_CACHE_MAX:
            _APPEND_SUMMARY_CACHE.popitem(last=False)


def _prepare_append_phase1_with_summary(
    prev_raw: str | None,
    messages: T.Sequence[object],
    *,
    use_digest_cas: bool,
    serializer: Callable,
    deserializer: Callable,
    db: object | None = None,
    cid: str = "",
    _zerocopy_summary: _AppendPhase1Summary | None = None,
    _zerocopy_prev_len: int | None = None,
    _zerocopy_prev_digest: str | None = None,
    _zerocopy_bounds: tuple[int, int] | None = None,
) -> tuple[str | None, bool, str | None, _AppendSummaryUpdate | None, bool]:
    """Pure phase-1 conversation append preparation with optional summary cache.

    When ``_zerocopy_summary`` is supplied, ``prev_raw`` is ``None`` and the
    returned ``new_raw`` holds only the UTF-8 JSON tail snippet (``",...]"``)
    to splice directly inside SQLite without allocating a full-history Python
    string. In that mode ``summary_update.new_len`` and ``new_digest`` are
    placeholders filled from SQLite's ``UPDATE ... RETURNING`` clause.
    """
    zerocopy_mode = _zerocopy_summary is not None
    prev_digest: str | None = (
        _zerocopy_prev_digest
        if zerocopy_mode
        else (_chunked_blake2b_str(prev_raw) if use_digest_cas else None)
    )
    can_use_cache = (
        use_digest_cas
        and db is not None
        and bool(cid)
        and (zerocopy_mode or isinstance(prev_raw, str))
        and serializer is json.dumps
        and deserializer is json.loads
    )
    cached_summary = (
        _zerocopy_summary
        if zerocopy_mode
        else (
            _lookup_append_summary(db, cid, len(prev_raw), prev_digest)
            if can_use_cache and prev_digest is not None and isinstance(prev_raw, str)
            else None
        )
    )

    def _run(
        summary: _AppendPhase1Summary | None,
    ) -> tuple[bool, str | None, _AppendSummaryUpdate | None]:
        had_existing = False
        existing_count = 0
        seen_user_sources: set[tuple[str, str]] = set()
        seen_intents: set[str] = set()
        seen_segments: set[str] = set()
        existing_bindings: dict[
            int,
            tuple[
                str,
                str,
                bool,
                frozenset[tuple[str, ...]],
                frozenset[tuple[str, str, str]],
                str,
            ],
        ] = {}
        existing_keys: dict[int, frozenset[tuple[str, str]]] = {}
        existing_digests: dict[int, str] = {}
        existing_user_indices: list[int] = []
        existing_user_items: dict[int, dict] = {}
        existing_user_offsets: dict[int, tuple[int, int]] = {}
        existing_user_content_fps: dict[int, str | None] = {}
        # Cold-scan compact delta storage: O(N) own-parts + bounded cumulative
        # frontier so 2,700+ chained rows never pin O(N^2) frozenset pyramids.
        own_parts: dict[
            int,
            tuple[
                str,
                str,
                bool,
                frozenset[tuple[str, str]],
                frozenset[tuple[str, ...]],
                frozenset[tuple[str, str, str]],
                str,
                int | None,
            ],
        ] = {}
        active_cum: OrderedDict[
            int,
            tuple[
                tuple[
                    str,
                    str,
                    bool,
                    frozenset[tuple[str, ...]],
                    frozenset[tuple[str, str, str]],
                    str,
                ],
                frozenset[tuple[str, str]],
            ],
        ] = OrderedDict()
        use_compact_cold = summary is None
        intent_to_existing: dict[str, int] = {}
        seg_to_existing: dict[str, int] = {}
        cached_bounds: tuple[int, int] | None = None

        def _remember_cum(
            idx: int,
            meta: tuple[
                str,
                str,
                bool,
                frozenset[tuple[str, ...]],
                frozenset[tuple[str, str, str]],
                str,
            ],
            keys: frozenset[tuple[str, str]],
        ) -> None:
            active_cum[idx] = (meta, keys)
            active_cum.move_to_end(idx)
            while len(active_cum) > _ACTIVE_BINDING_FRONTIER_MAX:
                active_cum.popitem(last=False)

        def _resolve_existing(
            idx: int,
        ) -> (
            tuple[
                tuple[
                    str,
                    str,
                    bool,
                    frozenset[tuple[str, ...]],
                    frozenset[tuple[str, str, str]],
                    str,
                ],
                frozenset[tuple[str, str]],
            ]
            | None
        ):
            if not use_compact_cold:
                meta = existing_bindings.get(idx)
                if meta is None:
                    return None
                return meta, existing_keys.get(idx, frozenset())
            hit = active_cum.get(idx)
            if hit is not None:
                active_cum.move_to_end(idx)
                return hit
            if idx not in own_parts:
                return None
            # Rare backtrack outside the active frontier: reconstruct only this
            # single ancestor chain with cycle and (scope, persona) guards.
            chain: list[int] = [idx]
            cur = idx
            visited = {idx}
            base_state: (
                tuple[
                    tuple[
                        str,
                        str,
                        bool,
                        frozenset[tuple[str, ...]],
                        frozenset[tuple[str, str, str]],
                        str,
                    ],
                    frozenset[tuple[str, str]],
                ]
                | None
            ) = None
            while True:
                part = own_parts[cur]
                b_idx = part[7]
                if (
                    type(b_idx) is not int
                    or not (0 <= b_idx < cur)
                    or b_idx not in own_parts
                    or b_idx in visited
                ):
                    break
                parent = own_parts[b_idx]
                if parent[0] != part[0] or parent[1] != part[1]:
                    break
                cached_anc = active_cum.get(b_idx)
                if cached_anc is not None:
                    base_state = cached_anc
                    break
                visited.add(b_idx)
                chain.append(b_idx)
                cur = b_idx
            anc_meta = base_state[0] if base_state is not None else None
            anc_keys = base_state[1] if base_state is not None else frozenset()
            anc_native = anc_meta[3] if anc_meta is not None else frozenset()
            anc_ext = anc_meta[4] if anc_meta is not None else frozenset()
            cur_meta = None
            cur_keys: frozenset[tuple[str, str]] = frozenset()
            for node_idx in reversed(chain):
                sc, pid, comp, o_keys, o_native, o_ext, role, _ = own_parts[
                    node_idx
                ]
                cur_keys = (
                    (
                        anc_keys
                        if o_keys.issubset(anc_keys)
                        else (anc_keys | o_keys)
                    )
                    if anc_keys
                    else o_keys
                )
                cur_native = (
                    (
                        anc_native
                        if o_native.issubset(anc_native)
                        else (anc_native | o_native)
                    )
                    if anc_native
                    else o_native
                )
                cur_ext = (
                    (
                        anc_ext
                        if o_ext.issubset(anc_ext)
                        else (anc_ext | o_ext)
                    )
                    if anc_ext
                    else o_ext
                )
                cur_meta = (sc, pid, comp, cur_native, cur_ext, role)
                anc_keys = cur_keys
                anc_native = cur_native
                anc_ext = cur_ext
            assert cur_meta is not None
            _remember_cum(idx, cur_meta, cur_keys)
            return cur_meta, cur_keys

        def _has_existing_binding(idx: int) -> bool:
            return (idx in own_parts) if use_compact_cold else (idx in existing_bindings)

        def _existing_scope_persona(idx: int) -> tuple[str, str] | None:
            if use_compact_cold:
                part = own_parts.get(idx)
                return (part[0], part[1]) if part is not None else None
            meta = existing_bindings.get(idx)
            return (meta[0], meta[1]) if meta is not None else None

        if summary is not None:
            had_existing = summary.had_existing
            existing_count = summary.existing_count
            seen_user_sources = set(summary.seen_user_sources)
            seen_intents = set(summary.seen_intents)
            seen_segments = set(summary.seen_segments)
            existing_bindings = dict(summary.existing_bindings)
            existing_keys = dict(summary.existing_keys)
            existing_digests = dict(summary.existing_digests)
            existing_user_indices = list(summary.existing_user_indices)
            existing_user_content_fps = dict(summary.existing_user_content_fps)
            intent_to_existing = dict(summary.intent_to_existing)
            seg_to_existing = dict(summary.seg_to_existing)
            cached_bounds = summary.array_bounds
        elif isinstance(prev_raw, str) and prev_raw not in (
            "",
            "null",
            "false",
            "0",
            '""',
            "{}",
        ):
            for existing, item_start, item_end in _iter_history_items_with_offsets(
                prev_raw, deserializer
            ):
                e_idx = existing_count
                existing_count += 1
                had_existing = True
                parts = _extract_binding_parts(existing)
                if parts is not None:
                    scope, persona_id, complete, own_keys, own_native, own_ext = (
                        parts
                    )
                    b_dict = existing["_source_binding"]
                    raw_base = b_dict.get("base")
                    base_idx = raw_base if type(raw_base) is int else None
                    row_role = (
                        str(existing.get("role") or "")
                        if isinstance(existing, dict)
                        else ""
                    )
                    valid_base = (
                        base_idx is not None
                        and 0 <= base_idx < e_idx
                        and base_idx in own_parts
                        and own_parts[base_idx][0] == scope
                        and own_parts[base_idx][1] == persona_id
                    )
                    own_parts[e_idx] = (
                        scope,
                        persona_id,
                        complete,
                        own_keys,
                        own_native,
                        own_ext,
                        row_role,
                        base_idx if valid_base else None,
                    )
                    if valid_base:
                        anc_resolved = _resolve_existing(base_idx)
                        assert anc_resolved is not None
                        anc_meta, anc_keys = anc_resolved
                        anc_native, anc_ext = anc_meta[3], anc_meta[4]
                        row_keys = (
                            (
                                anc_keys
                                if own_keys.issubset(anc_keys)
                                else (anc_keys | own_keys)
                            )
                            if anc_keys
                            else own_keys
                        )
                        row_native = (
                            (
                                anc_native
                                if own_native.issubset(anc_native)
                                else (anc_native | own_native)
                            )
                            if anc_native
                            else own_native
                        )
                        row_ext = (
                            (
                                anc_ext
                                if own_ext.issubset(anc_ext)
                                else (anc_ext | own_ext)
                            )
                            if anc_ext
                            else own_ext
                        )
                    else:
                        row_keys = own_keys
                        row_native = own_native
                        row_ext = own_ext
                    _remember_cum(
                        e_idx,
                        (
                            scope,
                            persona_id,
                            complete,
                            row_native,
                            row_ext,
                            row_role,
                        ),
                        row_keys,
                    )
                    if (
                        isinstance(existing, dict)
                        and existing.get("role") == "user"
                    ):
                        if row_keys:
                            seen_user_sources.update(row_keys)
                        existing_user_indices.append(e_idx)
                        if item_start >= 0:
                            existing_user_offsets[e_idx] = (
                                item_start,
                                item_end,
                            )
                        else:
                            existing_user_items[e_idx] = existing
                intent = _extract_intent_id(existing)
                if intent:
                    seen_intents.add(intent)
                    intent_to_existing.setdefault(intent, e_idx)
                seg_id = _extract_segment_id(existing)
                if seg_id:
                    seen_segments.add(seg_id)
                    seg_to_existing.setdefault(seg_id, e_idx)

        summary_tail_start = summary.tail_start if summary is not None else 0

        def _require_full_existing_index(idx: int) -> None:
            if summary is not None and idx < summary_tail_start:
                raise _SummaryCacheFallback

        def _get_existing_digest(idx: int) -> str | None:
            _require_full_existing_index(idx)
            cached = existing_digests.get(idx)
            if cached is not None:
                return cached
            resolved = _resolve_existing(idx)
            if resolved is None:
                return None
            sc, pid, comp, fn, fe, role = resolved[0]
            cached = _binding_digest(sc, pid, comp, fn, fe, role=role)
            existing_digests[idx] = cached
            return cached

        def _get_existing_user_fp(idx: int) -> str | None:
            if idx not in existing_user_content_fps:
                if summary is not None:
                    raise _SummaryCacheFallback
                offset = existing_user_offsets.get(idx)
                if offset is not None and isinstance(prev_raw, str):
                    row_obj = json.loads(prev_raw[offset[0] : offset[1]])
                    existing_user_content_fps[idx] = _user_content_fingerprint(
                        row_obj
                    )
                else:
                    existing_user_content_fps[idx] = _user_content_fingerprint(
                        existing_user_items.get(idx)
                    )
            return existing_user_content_fps[idx]

        to_append: list[dict] = []
        delta_target_idx: list[int] = []
        delta_bindings: dict[
            int,
            tuple[
                str,
                str,
                bool,
                frozenset[tuple[str, ...]],
                frozenset[tuple[str, str, str]],
                str,
            ],
        ] = {}
        delta_keys: dict[int, frozenset[tuple[str, str]]] = {}
        delta_digests: dict[int, str] = {}
        to_append_bindings: dict[int, tuple[str, str]] = {}
        to_append_meta: dict[
            int,
            tuple[
                str,
                str,
                bool,
                frozenset[tuple[str, ...]],
                frozenset[tuple[str, str, str]],
                str,
            ],
        ] = {}
        to_append_full: dict[
            int,
            tuple[
                frozenset[tuple[str, str]],
                frozenset[tuple[str, ...]],
                frozenset[tuple[str, str, str]],
            ],
        ] = {}
        appended_user_indices: list[int] = []
        appended_user_fps: dict[int, str | None] = {}
        seg_to_target: dict[str, int] = dict(seg_to_existing)
        intent_to_target: dict[str, int] = dict(intent_to_existing)
        candidate_offsets: set[int] | None = None
        dedup_offset_hints: set[int] = set()

        for j, msg in enumerate(messages):
            if (
                isinstance(msg, dict)
                and "_source_binding" in msg
                and msg["_source_binding"] is not None
                and not isinstance(msg["_source_binding"], dict)
            ):
                raise ValueError("Invalid persisted history source binding")

            parts = _extract_binding_parts(msg)
            resolved_base_merged_idx: int | None = None
            resolved_base_digest: str | None = None
            b_dict = (
                msg.get("_source_binding")
                if parts is not None and isinstance(msg, dict)
                else None
            )
            if parts is not None and b_dict is not None:
                scope, persona_id, complete, own_keys, own_native, own_ext = parts
                has_base = "base" in b_dict
                has_digest = "base_digest" in b_dict
                anc_keys: frozenset[tuple[str, str]] = frozenset()
                anc_native: frozenset[tuple[str, ...]] = frozenset()
                anc_ext: frozenset[tuple[str, str, str]] = frozenset()
                if has_digest:
                    base_digest = b_dict.get("base_digest")
                    b = b_dict.get("base")
                    if (
                        not has_base
                        or type(b) is not int
                        or b < 0
                        or not isinstance(base_digest, str)
                        or not base_digest
                    ):
                        raise ValueError("Invalid prior history source binding")
                    if 0 <= b < existing_count:
                        _require_full_existing_index(b)
                    if 0 <= b < existing_count and _has_existing_binding(b):
                        b_sp = _existing_scope_persona(b)
                        if (
                            b_sp is not None
                            and b_sp[0] == scope
                            and b_sp[1] == persona_id
                            and _get_existing_digest(b) == base_digest
                        ):
                            b_resolved = _resolve_existing(b)
                            assert b_resolved is not None
                            resolved_base_merged_idx = b
                            anc_keys = b_resolved[1]
                            anc_native = b_resolved[0][3]
                            anc_ext = b_resolved[0][4]
                    if resolved_base_merged_idx is None:
                        matching_k: list[int] = []
                        for k in range(j):
                            if k not in delta_bindings:
                                continue
                            d_sc, d_pid, d_comp, d_fn, d_fe, d_role = (
                                delta_bindings[k]
                            )
                            if d_sc != scope or d_pid != persona_id:
                                continue
                            k_digest = delta_digests.get(k)
                            if k_digest is None:
                                k_digest = _binding_digest(
                                    d_sc,
                                    d_pid,
                                    d_comp,
                                    d_fn,
                                    d_fe,
                                    role=d_role,
                                )
                                delta_digests[k] = k_digest
                            if k_digest == base_digest and b - k >= 0:
                                matching_k.append(k)
                        if matching_k:
                            offsets_here = {b - k for k in matching_k}
                            if candidate_offsets is not None:
                                offsets_here = offsets_here & candidate_offsets
                            if offsets_here:
                                hinted = offsets_here & dedup_offset_hints
                                if hinted:
                                    offsets_here = hinted
                                candidate_offsets = offsets_here
                                if (
                                    existing_count == 0
                                    and 0 in offsets_here
                                    and b in matching_k
                                ):
                                    chosen_k = b
                                else:
                                    chosen_k = b - max(offsets_here)
                                resolved_base_merged_idx = delta_target_idx[
                                    chosen_k
                                ]
                                anc_keys = delta_keys.get(chosen_k, frozenset())
                                anc_native = delta_bindings[chosen_k][3]
                                anc_ext = delta_bindings[chosen_k][4]
                    if resolved_base_merged_idx is None and b >= existing_count:
                        if summary is not None and summary_tail_start > 0:
                            raise _SummaryCacheFallback
                        all_b_ids = own_parts if use_compact_cold else existing_bindings
                        existing_matches = [
                            e_idx
                            for e_idx in all_b_ids
                            if (sp := _existing_scope_persona(e_idx)) is not None
                            and sp[0] == scope
                            and sp[1] == persona_id
                            and _get_existing_digest(e_idx) == base_digest
                        ]
                        if len(existing_matches) == 1:
                            e_match = existing_matches[0]
                            m_resolved = _resolve_existing(e_match)
                            assert m_resolved is not None
                            resolved_base_merged_idx = e_match
                            anc_keys = m_resolved[1]
                            anc_native = m_resolved[0][3]
                            anc_ext = m_resolved[0][4]
                    if resolved_base_merged_idx is None:
                        raise ValueError("Invalid prior history source binding")
                elif has_base:
                    b = b_dict.get("base")
                    current_merged_len = existing_count + len(to_append)
                    if type(b) is not int or b < 0:
                        raise ValueError("Invalid prior history source binding")

                    candidates: dict[
                        tuple[int, str],
                        tuple[
                            int,
                            frozenset[tuple[str, str]],
                            frozenset[tuple[str, ...]],
                            frozenset[tuple[str, str, str]],
                            str,
                        ],
                    ] = {}
                    if len(to_append) < j:
                        offsets_to_try = list(
                            dict.fromkeys([*sorted(dedup_offset_hints), 0])
                        )
                        delta_k_list = [
                            b - off
                            for off in offsets_to_try
                            if 0 <= b - off < j and (b - off) in delta_bindings
                        ]
                    elif 0 <= b < j and b in delta_bindings:
                        delta_k_list = [b]
                    else:
                        delta_k_list = []

                    for k in delta_k_list:
                        d_sc, d_pid, d_comp, d_fn, d_fe, d_role = delta_bindings[k]
                        if d_sc != scope or d_pid != persona_id:
                            continue
                        t_idx = delta_target_idx[k]
                        k_digest = _binding_digest(
                            d_sc,
                            d_pid,
                            d_comp,
                            d_fn,
                            d_fe,
                            role=d_role,
                        )
                        candidates.setdefault(
                            (t_idx, k_digest),
                            (
                                t_idx,
                                delta_keys.get(k, frozenset()),
                                d_fn,
                                d_fe,
                                k_digest,
                            ),
                        )
                        if t_idx < existing_count:
                            _require_full_existing_index(t_idx)
                        if t_idx < existing_count and _has_existing_binding(t_idx):
                            e_digest = _get_existing_digest(t_idx)
                            if e_digest is not None and e_digest != k_digest:
                                e_resolved = _resolve_existing(t_idx)
                                assert e_resolved is not None
                                e_sc, e_pid = e_resolved[0][0], e_resolved[0][1]
                                candidates.setdefault(
                                    (t_idx, e_digest),
                                    (
                                        t_idx,
                                        e_resolved[1]
                                        if e_sc == scope and e_pid == persona_id
                                        else frozenset(),
                                        e_resolved[0][3]
                                        if e_sc == scope and e_pid == persona_id
                                        else frozenset(),
                                        e_resolved[0][4]
                                        if e_sc == scope and e_pid == persona_id
                                        else frozenset(),
                                        e_digest,
                                    ),
                                )

                    abs_cand = None
                    if b < current_merged_len:
                        if b < existing_count:
                            _require_full_existing_index(b)
                            if _has_existing_binding(b):
                                b_sp = _existing_scope_persona(b)
                                abs_digest = (
                                    _get_existing_digest(b)
                                    if b_sp is not None
                                    and b_sp[0] == scope
                                    and b_sp[1] == persona_id
                                    else None
                                )
                                if abs_digest is not None:
                                    b_resolved = _resolve_existing(b)
                                    assert b_resolved is not None
                                    abs_cand = (
                                        b,
                                        b_resolved[1],
                                        b_resolved[0][3],
                                        b_resolved[0][4],
                                        abs_digest,
                                    )
                        else:
                            app_pos = b - existing_count
                            if app_pos in to_append_bindings:
                                t_sc, t_pid = to_append_bindings[app_pos]
                                if t_sc == scope and t_pid == persona_id:
                                    a_keys, a_native, a_ext = to_append_full[
                                        app_pos
                                    ]
                                    a_sc, a_pid, a_comp, a_fn, a_fe, a_role = (
                                        to_append_meta[app_pos]
                                    )
                                    abs_cand = (
                                        b,
                                        a_keys,
                                        a_native,
                                        a_ext,
                                        _binding_digest(
                                            a_sc,
                                            a_pid,
                                            a_comp,
                                            a_fn,
                                            a_fe,
                                            role=a_role,
                                        ),
                                    )

                    if abs_cand is not None:
                        candidates.setdefault((abs_cand[0], abs_cand[4]), abs_cand)

                    if len(candidates) > 1:
                        raise ValueError(
                            "Ambiguous prior history source binding without base_digest"
                        )
                    if not candidates:
                        raise ValueError("Invalid prior history source binding")
                    chosen = next(iter(candidates.values()))
                    (
                        resolved_base_merged_idx,
                        anc_keys,
                        anc_native,
                        anc_ext,
                        resolved_base_digest,
                    ) = chosen

                row_keys = (anc_keys | own_keys) if own_keys else anc_keys
                row_native = (anc_native | own_native) if own_native else anc_native
                row_ext = (anc_ext | own_ext) if own_ext else anc_ext
                row_role = (
                    str(msg.get("role") or "") if isinstance(msg, dict) else ""
                )
                delta_bindings[j] = (
                    scope,
                    persona_id,
                    complete,
                    row_native,
                    row_ext,
                    row_role,
                )
                if row_keys:
                    delta_keys[j] = row_keys

            msg_seg = _extract_segment_id(msg)
            if msg_seg and msg_seg in seen_segments:
                target_idx = seg_to_target[msg_seg]
                delta_target_idx.append(target_idx)
                if 0 <= target_idx - j and target_idx < existing_count:
                    dedup_offset_hints.add(target_idx - j)
                continue
            msg_intent = _extract_intent_id(msg)
            if msg_intent and msg_intent in seen_intents:
                target_idx = intent_to_target[msg_intent]
                delta_target_idx.append(target_idx)
                if 0 <= target_idx - j and target_idx < existing_count:
                    dedup_offset_hints.add(target_idx - j)
                continue
            is_user_msg = isinstance(msg, dict) and msg.get("role") == "user"
            msg_sources = (
                delta_keys.get(j, frozenset()) if is_user_msg else frozenset()
            )
            if (
                is_user_msg
                and not msg_seg
                and not msg_intent
                and msg_sources
                and msg_sources.issubset(seen_user_sources)
            ):
                cur_content_fp = _user_content_fingerprint(msg)
                matched_idx: int | None = None
                if cur_content_fp is not None and j in delta_bindings:
                    d_sc, d_pid, d_comp, d_fn, d_fe, d_role = delta_bindings[j]
                    j_digest = delta_digests.get(j)
                    if j_digest is None:
                        j_digest = _binding_digest(
                            d_sc,
                            d_pid,
                            d_comp,
                            d_fn,
                            d_fe,
                            role=d_role,
                        )
                        delta_digests[j] = j_digest
                    for e_idx in reversed(existing_user_indices):
                        if (
                            _has_existing_binding(e_idx)
                            and (sp := _existing_scope_persona(e_idx)) is not None
                            and sp[0] == d_sc
                            and sp[1] == d_pid
                            and _get_existing_digest(e_idx) == j_digest
                            and _get_existing_user_fp(e_idx) == cur_content_fp
                        ):
                            matched_idx = e_idx
                            break
                if cur_content_fp is not None and matched_idx is None:
                    for e_idx in reversed(existing_user_indices):
                        _require_full_existing_index(e_idx)
                        e_resolved = _resolve_existing(e_idx)
                        e_keys = (
                            e_resolved[1]
                            if e_resolved is not None
                            else frozenset()
                        )
                        if (
                            msg_sources.issubset(e_keys)
                            and _get_existing_user_fp(e_idx) == cur_content_fp
                        ):
                            matched_idx = e_idx
                            break
                if (
                    cur_content_fp is not None
                    and matched_idx is None
                    and summary is not None
                    and summary_tail_start > 0
                ):
                    raise _SummaryCacheFallback
                if cur_content_fp is not None and matched_idx is None:
                    for prev_k in range(j - 1, -1, -1):
                        prev_msg = messages[prev_k]
                        if (
                            isinstance(prev_msg, dict)
                            and prev_msg.get("role") == "user"
                            and msg_sources.issubset(
                                delta_keys.get(prev_k, frozenset())
                            )
                            and _user_content_fingerprint(prev_msg)
                            == cur_content_fp
                        ):
                            matched_idx = delta_target_idx[prev_k]
                            break
                if matched_idx is not None:
                    if 0 <= matched_idx - j and matched_idx < existing_count:
                        dedup_offset_hints.add(matched_idx - j)
                    delta_target_idx.append(matched_idx)
                    continue

            need_base_update = (
                b_dict is not None
                and resolved_base_merged_idx is not None
                and resolved_base_merged_idx != b_dict.get("base")
            )
            need_digest_backfill = (
                b_dict is not None
                and "base_digest" not in b_dict
                and resolved_base_digest is not None
            )
            if need_base_update or need_digest_backfill:
                new_binding = dict(b_dict)
                if resolved_base_merged_idx is not None:
                    new_binding["base"] = resolved_base_merged_idx
                if need_digest_backfill:
                    new_binding["base_digest"] = resolved_base_digest
                msg_out = dict(msg)
                msg_out["_source_binding"] = new_binding
            else:
                msg_out = msg

            app_pos = len(to_append)
            merged_pos = existing_count + app_pos
            to_append.append(msg_out)
            delta_target_idx.append(merged_pos)
            if j in delta_bindings:
                to_append_bindings[app_pos] = (
                    delta_bindings[j][0],
                    delta_bindings[j][1],
                )
                to_append_meta[app_pos] = delta_bindings[j]
                to_append_full[app_pos] = (
                    delta_keys.get(j, frozenset()),
                    delta_bindings[j][3],
                    delta_bindings[j][4],
                )
            if is_user_msg:
                seen_user_sources.update(msg_sources)
                if msg_sources:
                    appended_user_indices.append(merged_pos)
                    appended_user_fps[merged_pos] = _user_content_fingerprint(
                        msg_out
                    )
            if msg_intent:
                seen_intents.add(msg_intent)
                intent_to_target[msg_intent] = merged_pos
            if msg_seg:
                seen_segments.add(msg_seg)
                seg_to_target[msg_seg] = merged_pos

        changed = bool(to_append)
        new_raw: str | None = None
        summary_update: _AppendSummaryUpdate | None = None
        if changed:
            used_tail_splice = False
            new_bounds: tuple[int, int] | None = None
            if zerocopy_mode:
                if (
                    not had_existing
                    or existing_count <= 0
                    or _zerocopy_bounds is None
                    or _zerocopy_prev_len is None
                ):
                    raise _SummaryCacheFallback()
                ser_new = serializer(to_append).lstrip()
                if not (ser_new.startswith("[") and ser_new.endswith("]")):
                    raise _SummaryCacheFallback()
                tail_str = f",{ser_new[1:]}"
                if "\x00" in tail_str:
                    raise _SummaryCacheFallback()
                new_raw = tail_str
                new_bounds = (
                    _zerocopy_bounds[0],
                    _zerocopy_bounds[1] + len(tail_str) - 1,
                )
                used_tail_splice = True
            elif not had_existing:
                new_raw = serializer(to_append)
                new_bounds = _json_array_bounds(new_raw)
            else:
                bounds = (
                    cached_bounds
                    if cached_bounds is not None
                    and isinstance(prev_raw, str)
                    and cached_bounds[1] < len(prev_raw)
                    and prev_raw[cached_bounds[0]] == "["
                    and prev_raw[cached_bounds[1]] == "]"
                    else _json_array_bounds(prev_raw)
                    if isinstance(prev_raw, str)
                    else None
                )
                ser_new = serializer(to_append).lstrip()
                if bounds is not None and ser_new.startswith("["):
                    # Splice only newly appended messages onto the verified
                    # existing JSON array so large histories avoid full re-dump.
                    new_raw = f"{prev_raw[: bounds[1]]},{ser_new[1:]}"
                    candidate_end = len(new_raw) - 1
                    if (
                        bounds[0] < candidate_end
                        and new_raw[bounds[0]] == "["
                        and new_raw[candidate_end] == "]"
                    ):
                        new_bounds = (bounds[0], candidate_end)
                        used_tail_splice = True
                else:
                    reparsed = deserializer(prev_raw)
                    fallback_history = (
                        list(reparsed) if isinstance(reparsed, list) else []
                    )
                    del reparsed
                    fallback_history.extend(to_append)
                    new_raw = serializer(fallback_history)
                    del fallback_history
            if (
                can_use_cache
                and new_raw is not None
                and (zerocopy_mode or len(new_raw) > 1_048_576)
                and (used_tail_splice or not had_existing)
                and new_bounds is not None
            ):
                try:
                    db_ref = weakref.ref(db)
                except TypeError:
                    db_ref = None
                if db_ref is not None:
                    next_count = existing_count + len(to_append)
                    next_tail_start = max(
                        0, next_count - _APPEND_SUMMARY_TAIL_BINDINGS
                    )
                    new_existing_bindings = {
                        idx: meta
                        for idx, meta in existing_bindings.items()
                        if idx >= next_tail_start
                    }
                    new_existing_keys = {
                        idx: keys
                        for idx, keys in existing_keys.items()
                        if idx >= next_tail_start
                    }
                    if use_compact_cold:
                        for idx in range(next_tail_start, existing_count):
                            resolved_tail = _resolve_existing(idx)
                            if resolved_tail is not None:
                                new_existing_bindings[idx] = resolved_tail[0]
                                if resolved_tail[1]:
                                    new_existing_keys[idx] = resolved_tail[1]
                    new_existing_digests = {
                        idx: dg
                        for idx, dg in existing_digests.items()
                        if idx >= next_tail_start
                    }
                    for app_pos, meta in to_append_meta.items():
                        m_pos = existing_count + app_pos
                        if m_pos >= next_tail_start:
                            new_existing_bindings[m_pos] = meta
                            a_keys = to_append_full[app_pos][0]
                            if a_keys:
                                new_existing_keys[m_pos] = a_keys
                    new_user_indices = tuple(
                        idx
                        for idx in (*existing_user_indices, *appended_user_indices)
                        if idx >= next_tail_start
                    )
                    new_user_fps = {
                        idx: fp
                        for idx, fp in existing_user_content_fps.items()
                        if idx >= next_tail_start
                    }
                    for idx, fp in appended_user_fps.items():
                        if idx >= next_tail_start:
                            new_user_fps[idx] = fp
                    next_summary = _AppendPhase1Summary(
                        db_ref=db_ref,
                        had_existing=True,
                        existing_count=next_count,
                        tail_start=next_tail_start,
                        seen_user_sources=frozenset(seen_user_sources),
                        seen_intents=frozenset(seen_intents),
                        seen_segments=frozenset(seen_segments),
                        existing_bindings=new_existing_bindings,
                        existing_keys=new_existing_keys,
                        existing_digests=new_existing_digests,
                        existing_user_indices=new_user_indices,
                        existing_user_content_fps=new_user_fps,
                        intent_to_existing=dict(intent_to_target),
                        seg_to_existing=dict(seg_to_target),
                        array_bounds=new_bounds,
                    )
                    summary_update = _AppendSummaryUpdate(
                        new_len=(
                            (_zerocopy_prev_len + len(new_raw) - 1)
                            if zerocopy_mode and _zerocopy_prev_len is not None
                            else len(new_raw)
                        ),
                        new_digest=(
                            "" if zerocopy_mode else _chunked_blake2b_str(new_raw)
                        ),
                        summary=next_summary,
                    )
        return changed, new_raw, summary_update

    used_cache = cached_summary is not None
    if cached_summary is not None:
        if zerocopy_mode:
            changed, new_raw, summary_update = _run(cached_summary)
            return prev_digest, changed, new_raw, summary_update, True
        try:
            changed, new_raw, summary_update = _run(cached_summary)
            return prev_digest, changed, new_raw, summary_update, True
        except _SummaryCacheFallback:
            used_cache = False
    changed, new_raw, summary_update = _run(None)
    return prev_digest, changed, new_raw, summary_update, used_cache


def _prepare_append_phase1(
    prev_raw: str | None,
    messages: T.Sequence[object],
    *,
    use_digest_cas: bool,
    serializer: Callable,
    deserializer: Callable,
    db: object | None = None,
    cid: str = "",
    _summary_out: list[tuple[_AppendSummaryUpdate | None, bool]] | None = None,
) -> tuple[str | None, bool, str | None]:
    """Pure phase-1 conversation append preparation safe to run off the event loop."""
    prev_digest, changed, new_raw, summary_update, cache_hit = (
        _prepare_append_phase1_with_summary(
            prev_raw,
            messages,
            use_digest_cas=use_digest_cas,
            serializer=serializer,
            deserializer=deserializer,
            db=db,
            cid=cid,
        )
    )
    if _summary_out is not None:
        _summary_out.append((summary_update, cache_hit))
    return prev_digest, changed, new_raw


def _webchat_session_title_match(keyword: str):
    """Build a correlated EXISTS condition matching WebChat session titles.

    WebChat generates its title on the platform session instead of the
    conversation row, so the conversation is matched through the unified
    message origin suffix ``!<session_id>``.

    Args:
        keyword: Search text matched against the session display name.

    Returns:
        A SQLAlchemy EXISTS expression usable inside a conversation query.
    """
    return (
        select(1)
        .where(col(PlatformSession.display_name).icontains(keyword, autoescape=True))
        .where(
            func.substr(
                col(ConversationV2.user_id),
                -(func.length(col(PlatformSession.session_id)) + 1),
            ) == literal("!").concat(col(PlatformSession.session_id))
        )
        .exists()
    )


class SQLiteDatabase(BaseDatabase):
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.DATABASE_URL = f"sqlite+aiosqlite:///{db_path}"
        self.inited = False
        self._bg_coordinators: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, FairWriteCoordinator
        ] = weakref.WeakKeyDictionary()
        self._close_task: asyncio.Task[None] | None = None
        super().__init__()

    def _active_bg_coordinator(self) -> FairWriteCoordinator | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        return self._bg_coordinators.get(loop)

    def _get_bg_coordinator(self) -> FairWriteCoordinator:
        if self._close_task is not None:
            raise RuntimeError("Background writes are closed")
        loop = asyncio.get_running_loop()
        coord = self._bg_coordinators.get(loop)
        if coord is None:
            coord = FairWriteCoordinator(
                self._flush_bg_stat_batch,
                bg_max_items=512,
                bg_batch_size=8,
                max_bg_age_ms=250.0,
                max_consecutive_interactive=4,
            )
            self._bg_coordinators[loop] = coord
        return coord

    async def _flush_bg_stat_batch(self, items: list[tuple[str, dict]]) -> None:
        provider_rows = [payload for kind, payload in items if kind == "provider"]
        platform_rows: dict[tuple, int] = {}
        for kind, payload in items:
            if kind == "platform":
                key = (
                    payload["timestamp"],
                    payload["platform_id"],
                    payload["platform_type"],
                )
                platform_rows[key] = platform_rows.get(key, 0) + int(payload["count"])

        async def _write(session: AsyncSession) -> None:
            if provider_rows:
                session.add_all([ProviderStat(**row) for row in provider_rows])
            if platform_rows:
                await session.execute(
                    text("""
                    INSERT INTO platform_stats (timestamp, platform_id, platform_type, count)
                    VALUES (:timestamp, :platform_id, :platform_type, :count)
                    ON CONFLICT(timestamp, platform_id, platform_type) DO UPDATE SET
                        count = platform_stats.count + EXCLUDED.count
                    """),
                    [
                        {
                            "timestamp": ts,
                            "platform_id": pid,
                            "platform_type": ptype,
                            "count": cnt,
                        }
                        for (ts, pid, ptype), cnt in platform_rows.items()
                    ],
                )

        if not self.inited:
            async with self.get_db():
                pass
        await run_idempotent_tx(
            self.AsyncSessionLocal,
            _write,
            op_tag="bg_stats_batch",
            budget_s=0.6,
            max_attempts=3,
            begin_mode="write_first",
        )

    def enqueue_provider_stat(
        self,
        *,
        umo: str,
        provider_id: str,
        provider_model: str | None = None,
        conversation_id: str | None = None,
        status: str = "completed",
        stats: dict | None = None,
        agent_type: str = "internal",
    ) -> bool:
        """Queue a provider stat record without blocking the caller."""
        stats = stats or {}
        token_usage = stats.get("token_usage", {})
        payload = {
            "agent_type": agent_type,
            "status": status,
            "umo": umo,
            "conversation_id": conversation_id,
            "provider_id": provider_id,
            "provider_model": provider_model,
            "token_input_other": int(token_usage.get("input_other", 0) or 0),
            "token_input_cached": int(token_usage.get("input_cached", 0) or 0),
            "token_output": int(token_usage.get("output", 0) or 0),
            "start_time": float(stats.get("start_time", 0.0) or 0.0),
            "end_time": float(stats.get("end_time", 0.0) or 0.0),
            "time_to_first_token": float(stats.get("time_to_first_token", 0.0) or 0.0),
        }
        try:
            coord = self._get_bg_coordinator()
        except RuntimeError:
            return False
        return coord.enqueue_bg(("provider", payload))

    def enqueue_platform_stats(
        self,
        platform_id,
        platform_type,
        count: int = 1,
        timestamp=None,
    ) -> bool:
        """Queue a platform stat increment without blocking the caller."""
        if timestamp is None:
            timestamp = datetime.now().replace(minute=0, second=0, microsecond=0)
        payload = {
            "timestamp": timestamp,
            "platform_id": platform_id,
            "platform_type": platform_type,
            "count": count,
        }
        try:
            coord = self._get_bg_coordinator()
        except RuntimeError:
            return False
        return coord.enqueue_bg(("platform", payload))

    async def flush_background_writes(self, timeout_s: float = 2.0) -> None:
        """Drain pending coalesced stat writes on the active event loop."""
        coord = self._active_bg_coordinator()
        if coord is not None:
            await coord.flush(timeout_s=timeout_s)

    async def close(self, timeout_s: float = 32.0) -> None:
        """Seal the queues before yielding, then drain them before engine disposal.

        Args:
            timeout_s: Drain budget per worker. The default allows for SQLite's
                30-second busy timeout plus a short catch-up period.
        """
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._drain_and_dispose(timeout_s))
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            # Shutdown callers may be cancelled independently of each other.
            await asyncio.shield(self._close_task)
            raise

    async def _drain_and_dispose(self, timeout_s: float) -> None:
        """Run shutdown once, joining workers on their owning event loops."""
        loop = asyncio.get_running_loop()
        try:
            for coord in list(self._bg_coordinators.values()):
                task = coord._task
                if task is None or task.done() or task.get_loop() is loop:
                    await coord.close(timeout_s=timeout_s)
                    continue
                owner = task.get_loop()
                if not owner.is_running():
                    raise RuntimeError(
                        "Cannot drain background writes on a stopped event loop"
                    )
                await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(coord.close(timeout_s), owner)
                )
        finally:
            self._bg_coordinators.clear()
            await self.engine.dispose()

    async def initialize(self) -> None:
        """Initialize the database by creating tables if they do not exist."""
        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.execute(text("PRAGMA busy_timeout=30000"))
            await conn.execute(text("PRAGMA synchronous=NORMAL"))
            await conn.execute(text("PRAGMA cache_size=-8000"))
            await conn.execute(text("PRAGMA temp_store=MEMORY"))
            enc_row = (await conn.execute(text("PRAGMA encoding"))).fetchone()
            self._sqlite_is_utf8 = bool(enc_row and str(enc_row[0]).upper() == "UTF-8")
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_companion_revisions_domain_kind_created "
                    "ON companion_revisions (domain, kind, created_at DESC, entry_id, revision)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_companion_heads_kind_entry "
                    "ON companion_heads (kind, entry_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_companion_vector_jobs_lookup "
                    "ON companion_vector_jobs (domain, configuration_hash, state, updated_at DESC)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_companion_vector_jobs_state "
                    "ON companion_vector_jobs (state)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_history_summary_domain_conv_state "
                    "ON history_summary_parts (domain, conversation_id, state, start, stop)"
                )
            )
            # 确保 personas 表有 folder_id、sort_order、skills 列（前向兼容）
            await self._ensure_persona_folder_columns(conn)
            await self._ensure_persona_skills_column(conn)
            await self._ensure_persona_custom_error_message_column(conn)
            await self._ensure_platform_message_history_checkpoint_column(conn)
            await self._ensure_chatui_project_workspace_columns(conn)
            await self._ensure_conversation_indexes(conn)
            await self._ensure_provider_stats_indexes(conn)
            columns = await conn.execute(
                text("PRAGMA table_info(external_source_heads)")
            )
            if "fetch_generation" not in {row[1] for row in columns.fetchall()}:
                await conn.execute(
                    text(
                        "ALTER TABLE external_source_heads ADD COLUMN fetch_generation INTEGER NOT NULL DEFAULT 0"
                    )
                )
            columns = await conn.execute(
                text("PRAGMA table_info(external_source_grants)")
            )
            if "source_revision" not in {row[1] for row in columns.fetchall()}:
                # Old grants have no evidence of observing any particular revision.
                await conn.execute(
                    text(
                        "ALTER TABLE external_source_grants ADD COLUMN source_revision VARCHAR"
                    )
                )
            columns = await conn.execute(
                text("PRAGMA table_info(history_summary_parts)")
            )
            if "chunk_ids" not in {row[1] for row in columns.fetchall()}:
                await conn.execute(
                    text("ALTER TABLE history_summary_parts ADD COLUMN chunk_ids TEXT")
                )
            columns = await conn.execute(
                text("PRAGMA table_info(external_visual_jobs)")
            )
            present = {row[1] for row in columns.fetchall()}
            if "view_key" not in present:
                await conn.execute(
                    text(
                        "ALTER TABLE external_visual_jobs ADD COLUMN view_key TEXT NOT NULL DEFAULT 'source_images'"
                    )
                )
            for name in ("provider_id", "provider_model", "claim_token", "usage"):
                if name not in present:
                    await conn.execute(
                        text(f"ALTER TABLE external_visual_jobs ADD COLUMN {name} TEXT")
                    )
            columns = await conn.execute(text("PRAGMA table_info(source_audio_jobs)"))
            if "audio_metadata" not in {row[1] for row in columns.fetchall()}:
                await conn.execute(
                    text("ALTER TABLE source_audio_jobs ADD COLUMN audio_metadata TEXT")
                )
            columns = await conn.execute(
                text("PRAGMA table_info(external_action_jobs)")
            )
            if "parent_job_id" not in {row[1] for row in columns.fetchall()}:
                await conn.execute(
                    text(
                        "ALTER TABLE external_action_jobs ADD COLUMN parent_job_id TEXT"
                    )
                )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_external_action_jobs_parent_job_id ON external_action_jobs (parent_job_id)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_external_action_jobs_state_updated "
                    "ON external_action_jobs (state, updated_at)"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_numeric_receipt_candidate "
                    "ON external_action_jobs (account, namespace, state, "
                    "json_extract(request, '$.configuration'), "
                    "json_extract(request, '$.kind'), json_extract(request, '$.identity')) "
                    "WHERE json_valid(request)"
                )
            )
            # The table-level unique constraint already provides an index for UMO
            # lookups. Older schemas also created this redundant explicit index.
            await conn.execute(text("DROP INDEX IF EXISTS ix_umo_aliases_umo"))
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_source_heads_scope_live "
                    "ON source_heads (scope, allowed, conflicted)"
                )
            )
            await self._ensure_companion_authority_stamp(conn)
            await conn.execute(text("PRAGMA optimize"))
            await conn.commit()
        self.inited = True

    async def _ensure_companion_authority_stamp(self, conn) -> None:
        """Maintain atomic SQLite-level version counters for authority tables.

        Writes to unrelated telemetry/job tables (``provider_stats``,
        ``platform_stats``, ``external_action_jobs``, ``conversations``, etc.),
        non-policy runtime preference cursors (``companion_proactive_state``,
        ``companion_life_weather``), and ``accepted_input`` journal rows do not
        spuriously invalidate authority snapshots. New clean source inserts
        (``allowed = 1 AND conflicted = 0``) advance per-scope stamps in
        ``_companion_scope_stamp`` (plus ``'__all__'`` for unscoped callers),
        while any source revoke/update/delete or any authority/policy mutation
        atomically bumps the global ``_companion_authority_stamp`` counter.

        Two narrower counters support verified-ref memo reuse (N2-B):
        - ``_companion_native_authority_stamp`` bumps only on core
          native/policy/persona mutations (12 triggers on ``preferences``,
          ``source_heads``, ``source_revisions``, and ``personas``).
        - ``_companion_replay_authority_stamp`` bumps on all authority changes
          except ``companion_vector_jobs``, the exempt journal/life kinds on
          clean ``INSERT`` (``allowed = 1`` for ``companion_heads``), clean
          ``external_source_heads`` ``INSERT`` (``allowed = 1``), matching
          ``external_source_revisions`` ``INSERT``, and the first grant
          ``INSERT`` per ``(scope, namespace, source_id, persona_id)``.
        """
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS _companion_authority_stamp ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "version INTEGER NOT NULL DEFAULT 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT OR IGNORE INTO _companion_authority_stamp (id, version) "
                "VALUES (1, 0)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS _companion_native_authority_stamp ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "version INTEGER NOT NULL DEFAULT 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT OR IGNORE INTO _companion_native_authority_stamp (id, version) "
                "VALUES (1, 0)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS _companion_replay_authority_stamp ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "version INTEGER NOT NULL DEFAULT 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT OR IGNORE INTO _companion_replay_authority_stamp (id, version) "
                "VALUES (1, 0)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS _companion_scope_stamp ("
                "scope TEXT PRIMARY KEY, "
                "version INTEGER NOT NULL DEFAULT 0)"
            )
        )
        await conn.execute(
            text(
                "INSERT OR IGNORE INTO _companion_scope_stamp (scope, version) "
                "VALUES ('__all__', 0)"
            )
        )
        existing_rows = (
            await conn.execute(
                text(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type = 'trigger' AND name LIKE 'tr_cas_%'"
                )
            )
        ).fetchall()
        existing_triggers = {row[0]: row[1] for row in existing_rows}

        bump_global = (
            "UPDATE _companion_authority_stamp SET version = version + 1 WHERE id = 1;"
        )
        bump_native = (
            "UPDATE _companion_native_authority_stamp "
            "SET version = version + 1 WHERE id = 1;"
        )
        bump_replay = (
            "UPDATE _companion_replay_authority_stamp "
            "SET version = version + 1 WHERE id = 1;"
        )
        bump_core = f"{bump_global} {bump_native} {bump_replay}"
        bump_global_replay = f"{bump_global} {bump_replay}"
        bump_scope = (
            "INSERT INTO _companion_scope_stamp (scope, version) "
            "VALUES (NEW.scope, 1) "
            "ON CONFLICT(scope) DO UPDATE SET version = version + 1; "
            "UPDATE _companion_scope_stamp SET version = version + 1 "
            "WHERE scope = '__all__';"
        )
        exempt_companion_kinds = (
            "('reflection', 'consolidation_turn', 'life_entry', "
            "'memory_reviewed', 'life_state')"
        )
        exempt_duplicate_grant_namespaces = "('qzone', 'qzone_feed', 'meme')"
        non_policy_pref_new = (
            "COALESCE(NEW.scope = 'global' AND NEW.scope_id = 'global' "
            "AND NEW.key IN ('companion_proactive_state', 'companion_life_weather'), 0)"
        )
        non_policy_pref_old = (
            "COALESCE(OLD.scope = 'global' AND OLD.scope_id = 'global' "
            "AND OLD.key IN ('companion_proactive_state', 'companion_life_weather'), 0)"
        )

        desired_triggers: list[tuple[str, str]] = [
            (
                "tr_cas_preferences_insert",
                f"CREATE TRIGGER tr_cas_preferences_insert AFTER INSERT ON preferences "
                f"WHEN {non_policy_pref_new} = 0 "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_preferences_update",
                f"CREATE TRIGGER tr_cas_preferences_update AFTER UPDATE ON preferences "
                f"WHEN NOT ({non_policy_pref_old} = 1 AND {non_policy_pref_new} = 1) "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_preferences_delete",
                f"CREATE TRIGGER tr_cas_preferences_delete AFTER DELETE ON preferences "
                f"WHEN {non_policy_pref_old} = 0 "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_source_heads_insert",
                f"CREATE TRIGGER tr_cas_source_heads_insert AFTER INSERT ON source_heads "
                f"WHEN NEW.allowed IS NOT 1 OR NEW.conflicted IS NOT 0 "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_source_heads_insert_scoped",
                f"CREATE TRIGGER tr_cas_source_heads_insert_scoped AFTER INSERT ON source_heads "
                f"WHEN NEW.allowed IS 1 AND NEW.conflicted IS 0 "
                f"BEGIN {bump_scope} END",
            ),
            (
                "tr_cas_source_heads_update",
                f"CREATE TRIGGER tr_cas_source_heads_update AFTER UPDATE ON source_heads "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_source_heads_delete",
                f"CREATE TRIGGER tr_cas_source_heads_delete AFTER DELETE ON source_heads "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_source_revisions_insert",
                "CREATE TRIGGER tr_cas_source_revisions_insert AFTER INSERT ON source_revisions "
                "WHEN EXISTS ("
                "SELECT 1 FROM source_heads "
                "WHERE scope = NEW.scope AND source_id = NEW.source_id "
                "AND (allowed IS NOT 1 OR conflicted IS NOT 0 OR revision IS NOT NEW.revision)"
                f") BEGIN {bump_core} END",
            ),
            (
                "tr_cas_source_revisions_insert_scoped",
                "CREATE TRIGGER tr_cas_source_revisions_insert_scoped AFTER INSERT ON source_revisions "
                f"BEGIN {bump_scope} END",
            ),
            (
                "tr_cas_source_revisions_update",
                f"CREATE TRIGGER tr_cas_source_revisions_update AFTER UPDATE ON source_revisions "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_source_revisions_delete",
                f"CREATE TRIGGER tr_cas_source_revisions_delete AFTER DELETE ON source_revisions "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_companion_heads_insert",
                "CREATE TRIGGER tr_cas_companion_heads_insert AFTER INSERT ON companion_heads "
                "WHEN NEW.kind IS NOT 'accepted_input' "
                f"BEGIN {bump_global} "
                "UPDATE _companion_replay_authority_stamp SET version = version + 1 "
                f"WHERE id = 1 AND COALESCE(NEW.kind IN {exempt_companion_kinds} AND NEW.allowed IS 1, 0) = 0; END",
            ),
            (
                "tr_cas_companion_heads_update",
                "CREATE TRIGGER tr_cas_companion_heads_update AFTER UPDATE ON companion_heads "
                "WHEN NOT (OLD.kind IS 'accepted_input' AND NEW.kind IS 'accepted_input') "
                f"BEGIN {bump_global} "
                "UPDATE _companion_replay_authority_stamp SET version = version + 1 "
                "WHERE id = 1 AND NOT (OLD.kind IS 'life_state' AND NEW.kind IS 'life_state' "
                "AND OLD.allowed IS 1 AND NEW.allowed IS 1); END",
            ),
            (
                "tr_cas_companion_heads_delete",
                "CREATE TRIGGER tr_cas_companion_heads_delete AFTER DELETE ON companion_heads "
                "WHEN OLD.kind IS NOT 'accepted_input' "
                f"BEGIN {bump_global_replay} END",
            ),
            (
                "tr_cas_companion_revisions_insert",
                "CREATE TRIGGER tr_cas_companion_revisions_insert AFTER INSERT ON companion_revisions "
                "WHEN NEW.kind IS NOT 'accepted_input' "
                f"BEGIN {bump_global} "
                "UPDATE _companion_replay_authority_stamp SET version = version + 1 "
                f"WHERE id = 1 AND COALESCE(NEW.kind IN {exempt_companion_kinds}, 0) = 0; END",
            ),
            (
                "tr_cas_companion_revisions_update",
                "CREATE TRIGGER tr_cas_companion_revisions_update AFTER UPDATE ON companion_revisions "
                "WHEN NOT (OLD.kind IS 'accepted_input' AND NEW.kind IS 'accepted_input') "
                f"BEGIN {bump_global_replay} END",
            ),
            (
                "tr_cas_companion_revisions_delete",
                "CREATE TRIGGER tr_cas_companion_revisions_delete AFTER DELETE ON companion_revisions "
                "WHEN OLD.kind IS NOT 'accepted_input' "
                f"BEGIN {bump_global_replay} END",
            ),
            (
                "tr_cas_personas_insert",
                f"CREATE TRIGGER tr_cas_personas_insert AFTER INSERT ON personas "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_personas_update",
                f"CREATE TRIGGER tr_cas_personas_update AFTER UPDATE ON personas "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_personas_delete",
                f"CREATE TRIGGER tr_cas_personas_delete AFTER DELETE ON personas "
                f"BEGIN {bump_core} END",
            ),
            (
                "tr_cas_external_source_heads_insert",
                "CREATE TRIGGER tr_cas_external_source_heads_insert AFTER INSERT ON external_source_heads "
                f"BEGIN {bump_global} "
                "UPDATE _companion_replay_authority_stamp SET version = version + 1 "
                "WHERE id = 1 AND NEW.allowed IS NOT 1; END",
            ),
            (
                "tr_cas_external_source_heads_update",
                f"CREATE TRIGGER tr_cas_external_source_heads_update AFTER UPDATE ON external_source_heads "
                f"BEGIN {bump_global_replay} END",
            ),
            (
                "tr_cas_external_source_heads_delete",
                f"CREATE TRIGGER tr_cas_external_source_heads_delete AFTER DELETE ON external_source_heads "
                f"BEGIN {bump_global_replay} END",
            ),
            (
                "tr_cas_external_source_revisions_insert",
                "CREATE TRIGGER tr_cas_external_source_revisions_insert AFTER INSERT ON external_source_revisions "
                f"BEGIN {bump_global} "
                "UPDATE _companion_replay_authority_stamp SET version = version + 1 "
                "WHERE id = 1 AND EXISTS ("
                "SELECT 1 FROM external_source_heads "
                "WHERE scope IS NEW.scope AND namespace IS NEW.namespace AND source_id IS NEW.source_id "
                "AND (allowed IS NOT 1 OR revision IS NOT NEW.revision)"
                "); END",
            ),
            (
                "tr_cas_external_source_revisions_update",
                f"CREATE TRIGGER tr_cas_external_source_revisions_update AFTER UPDATE ON external_source_revisions "
                f"BEGIN {bump_global_replay} END",
            ),
            (
                "tr_cas_external_source_revisions_delete",
                f"CREATE TRIGGER tr_cas_external_source_revisions_delete AFTER DELETE ON external_source_revisions "
                f"BEGIN {bump_global_replay} END",
            ),
            (
                "tr_cas_external_source_grants_insert",
                "CREATE TRIGGER tr_cas_external_source_grants_insert AFTER INSERT ON external_source_grants "
                f"BEGIN {bump_global} "
                "UPDATE _companion_replay_authority_stamp SET version = version + 1 "
                f"WHERE id = 1 AND COALESCE(NEW.namespace IN {exempt_duplicate_grant_namespaces}, 0) = 0 "
                "AND EXISTS ("
                "SELECT 1 FROM external_source_grants g "
                "WHERE g.scope IS NEW.scope AND g.namespace IS NEW.namespace "
                "AND g.source_id IS NEW.source_id AND g.persona_id IS NEW.persona_id "
                "AND g.origin_id IS NOT NEW.origin_id"
                "); END",
            ),
            (
                "tr_cas_external_source_grants_update",
                f"CREATE TRIGGER tr_cas_external_source_grants_update AFTER UPDATE ON external_source_grants "
                f"BEGIN {bump_global_replay} END",
            ),
            (
                "tr_cas_external_source_grants_delete",
                f"CREATE TRIGGER tr_cas_external_source_grants_delete AFTER DELETE ON external_source_grants "
                f"BEGIN {bump_global_replay} END",
            ),
        ]
        replay_authority_tables = (
            "external_source_observations",
            "external_source_fetches",
            "external_source_media",
            "history_summary_parts",
            "history_summary_chunks",
        )
        for tbl in replay_authority_tables:
            for op in ("INSERT", "UPDATE", "DELETE"):
                name = f"tr_cas_{tbl}_{op.lower()}"
                desired_triggers.append(
                    (
                        name,
                        f"CREATE TRIGGER {name} AFTER {op} ON {tbl} "
                        f"BEGIN {bump_global_replay} END",
                    )
                )
        for op in ("INSERT", "UPDATE", "DELETE"):
            name = f"tr_cas_companion_vector_jobs_{op.lower()}"
            desired_triggers.append(
                (
                    name,
                    f"CREATE TRIGGER {name} AFTER {op} ON companion_vector_jobs "
                    f"BEGIN {bump_global} END",
                )
            )
        for name, create_sql in desired_triggers:
            if existing_triggers.get(name) != create_sql:
                await conn.execute(text(f"DROP TRIGGER IF EXISTS {name}"))
                await conn.execute(text(create_sql))

    async def _ensure_conversation_indexes(self, conn) -> None:
        """Create indexes used by the dashboard conversation list.

        Args:
            conn: Active SQLAlchemy connection used during SQLite initialization.
        """
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_conversations_created_at_inner_id "
                "ON conversations (created_at DESC, inner_conversation_id DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_conversations_platform_created_at_inner_id "
                "ON conversations (platform_id, created_at DESC, inner_conversation_id DESC)"
            )
        )

    async def _ensure_provider_stats_indexes(self, conn) -> None:
        """Create composite time-range index used by dashboard provider stats queries.

        Args:
            conn: Active SQLAlchemy connection used during SQLite initialization.
        """
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_provider_stats_agent_type_created_at "
                "ON provider_stats (agent_type, created_at)"
            )
        )

    async def _ensure_persona_folder_columns(self, conn) -> None:
        """确保 personas 表有 folder_id 和 sort_order 列。

        这是为了支持旧版数据库的平滑升级。新版数据库通过 SQLModel
        的 metadata.create_all 自动创建这些列。
        """
        result = await conn.execute(text("PRAGMA table_info(personas)"))
        columns = {row[1] for row in result.fetchall()}

        if "folder_id" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE personas ADD COLUMN folder_id VARCHAR(36) DEFAULT NULL"
                )
            )
        if "sort_order" not in columns:
            await conn.execute(
                text("ALTER TABLE personas ADD COLUMN sort_order INTEGER DEFAULT 0")
            )

    async def _ensure_persona_skills_column(self, conn) -> None:
        """确保 personas 表有 skills 列。

        这是为了支持旧版数据库的平滑升级。新版数据库通过 SQLModel
        的 metadata.create_all 自动创建这些列。
        """
        result = await conn.execute(text("PRAGMA table_info(personas)"))
        columns = {row[1] for row in result.fetchall()}

        if "skills" not in columns:
            await conn.execute(text("ALTER TABLE personas ADD COLUMN skills JSON"))

    async def _ensure_persona_custom_error_message_column(self, conn) -> None:
        """确保 personas 表有 custom_error_message 列。"""
        result = await conn.execute(text("PRAGMA table_info(personas)"))
        columns = {row[1] for row in result.fetchall()}

        if "custom_error_message" not in columns:
            await conn.execute(
                text("ALTER TABLE personas ADD COLUMN custom_error_message TEXT")
            )

    async def _ensure_platform_message_history_checkpoint_column(self, conn) -> None:
        """Ensure platform_message_history has llm_checkpoint_id."""
        result = await conn.execute(text("PRAGMA table_info(platform_message_history)"))
        columns = {row[1] for row in result.fetchall()}

        if "llm_checkpoint_id" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE platform_message_history "
                    "ADD COLUMN llm_checkpoint_id VARCHAR DEFAULT NULL"
                )
            )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_platform_message_history_llm_checkpoint_id "
                "ON platform_message_history (llm_checkpoint_id)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_platform_message_history_platform_user_id "
                "ON platform_message_history (platform_id, user_id, id)"
            )
        )

    async def _ensure_chatui_project_workspace_columns(self, conn) -> None:
        """Ensure chatui_projects has workspace configuration columns."""
        result = await conn.execute(text("PRAGMA table_info(chatui_projects)"))
        columns = {row[1] for row in result.fetchall()}

        if "workspace_type" not in columns:
            await conn.execute(
                text(
                    "ALTER TABLE chatui_projects "
                    "ADD COLUMN workspace_type VARCHAR(32) NOT NULL DEFAULT 'session'"
                )
            )
        if "workspace_path" not in columns:
            await conn.execute(
                text("ALTER TABLE chatui_projects ADD COLUMN workspace_path VARCHAR")
            )
        await conn.execute(
            text(
                "UPDATE chatui_projects SET "
                "workspace_type = CASE "
                "WHEN LOWER(workspace_type) = 'custom' THEN 'project' "
                "ELSE workspace_type END, "
                "workspace_path = NULL "
                "WHERE SUBSTR(creator, 1, 8) = 'api_key:' "
                "AND (LOWER(workspace_type) = 'custom' OR workspace_path IS NOT NULL)"
            )
        )

    # ====
    # Platform Statistics
    # ====

    async def insert_platform_stats(
        self,
        platform_id,
        platform_type,
        count=1,
        timestamp=None,
    ) -> None:
        """Insert a new platform statistic record."""
        if timestamp is None:
            timestamp = datetime.now().replace(
                minute=0,
                second=0,
                microsecond=0,
            )
        current_hour = timestamp
        if not self.inited:
            async with self.get_db():
                pass

        async def _write(session: AsyncSession) -> None:
            await session.execute(
                text("""
                INSERT INTO platform_stats (timestamp, platform_id, platform_type, count)
                VALUES (:timestamp, :platform_id, :platform_type, :count)
                ON CONFLICT(timestamp, platform_id, platform_type) DO UPDATE SET
                    count = platform_stats.count + EXCLUDED.count
                """),
                {
                    "timestamp": current_hour,
                    "platform_id": platform_id,
                    "platform_type": platform_type,
                    "count": count,
                },
            )

        await run_idempotent_tx(
            self.AsyncSessionLocal,
            _write,
            op_tag="insert_platform_stats",
            budget_s=1.5,
            max_attempts=4,
            begin_mode="write_first",
        )

    async def count_platform_stats(self) -> int:
        """Count the number of platform statistics records."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(func.count(col(PlatformStat.platform_id))).select_from(
                    PlatformStat,
                ),
            )
            count = result.scalar_one_or_none()
            return count if count is not None else 0

    async def get_platform_stats(self, offset_sec: int = 86400) -> list[PlatformStat]:
        """Get platform statistics within the specified offset in seconds and group by platform_id."""
        async with self.get_db() as session:
            session: AsyncSession
            now = datetime.now()
            start_time = now - timedelta(seconds=offset_sec)
            ranked = (
                select(
                    col(PlatformStat.id),
                    func.row_number().over(
                        partition_by=col(PlatformStat.platform_id),
                        order_by=(col(PlatformStat.timestamp).desc(), col(PlatformStat.id).desc()),
                    ).label("position"),
                )
                .where(col(PlatformStat.timestamp) >= start_time)
                .subquery()
            )
            result = await session.execute(
                select(PlatformStat)
                .join(ranked, ranked.c.id == PlatformStat.id)
                .where(ranked.c.position == 1)
                .order_by(col(PlatformStat.timestamp).desc(), col(PlatformStat.id).desc())
            )
            return list(result.scalars().all())

    async def insert_provider_stat(
        self,
        *,
        umo: str,
        provider_id: str,
        provider_model: str | None = None,
        conversation_id: str | None = None,
        status: str = "completed",
        stats: dict | None = None,
        agent_type: str = "internal",
    ) -> ProviderStat:
        """Insert a provider stat record for a single agent response."""
        stats = stats or {}
        token_usage = stats.get("token_usage", {})

        token_input_other = int(token_usage.get("input_other", 0) or 0)
        token_input_cached = int(token_usage.get("input_cached", 0) or 0)
        token_output = int(token_usage.get("output", 0) or 0)

        start_time = float(stats.get("start_time", 0.0) or 0.0)
        end_time = float(stats.get("end_time", 0.0) or 0.0)
        time_to_first_token = float(stats.get("time_to_first_token", 0.0) or 0.0)
        if not self.inited:
            async with self.get_db():
                pass

        async def _write(session: AsyncSession) -> ProviderStat:
            record = ProviderStat(
                agent_type=agent_type,
                status=status,
                umo=umo,
                conversation_id=conversation_id,
                provider_id=provider_id,
                provider_model=provider_model,
                token_input_other=token_input_other,
                token_input_cached=token_input_cached,
                token_output=token_output,
                start_time=start_time,
                end_time=end_time,
                time_to_first_token=time_to_first_token,
            )
            session.add(record)
            await session.flush()
            await session.refresh(record)
            return record

        return await run_idempotent_tx(
            self.AsyncSessionLocal,
            _write,
            op_tag="insert_provider_stat",
            budget_s=1.5,
            max_attempts=4,
            begin_mode="write_first",
        )

    # ====
    # Conversation Management
    # ====

    async def get_conversations(self, user_id=None, platform_id=None):
        async with self.get_db() as session:
            session: AsyncSession
            query = select(ConversationV2)

            if user_id:
                query = query.where(ConversationV2.user_id == user_id)
            if platform_id:
                query = query.where(ConversationV2.platform_id == platform_id)
            # order by
            query = query.order_by(desc(ConversationV2.created_at))
            result = await session.execute(query)

            return result.scalars().all()

    async def get_conversation_by_id(self, cid):
        async with self.get_db() as session:
            session: AsyncSession
            query = select(ConversationV2).where(ConversationV2.conversation_id == cid)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_conversation_with_history_json(
        self, cid: str, *, include_history: bool = True
    ) -> tuple[ConversationV2, str] | None:
        """Read metadata with raw history only for consumers that use it."""
        query = (
            select(ConversationV2)
            .options(defer(ConversationV2.content))
            .where(ConversationV2.conversation_id == cid)
        )
        async with self.get_db() as session:
            if not include_history:
                conversation = await session.scalar(query)
                return (conversation, "[]") if conversation is not None else None
            result = await session.execute(
                query.add_columns(cast(ConversationV2.content, Text))
            )
            row = result.one_or_none()
            if row is None:
                return None
            conversation, raw = row
            return conversation, "[]" if raw in (
                None,
                "null",
                "false",
                "0",
                '""',
                "{}",
            ) else raw

    async def get_all_conversations(self, page=1, page_size=20):
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            result = await session.execute(
                select(ConversationV2)
                .order_by(desc(ConversationV2.created_at))
                .offset(offset)
                .limit(page_size),
            )
            return result.scalars().all()

    async def get_filtered_conversations(
        self,
        page=1,
        page_size=20,
        platform_ids=None,
        search_query="",
        include_history=True,
        **kwargs,
    ):
        async with self.get_db() as session:
            session: AsyncSession
            # Build the base query with filters
            base_query = select(ConversationV2)
            # Cast JSON explicitly for portable substring searches.
            content_text = cast(ConversationV2.content, Text)
            conditions = []

            if platform_ids:
                conditions.append(col(ConversationV2.platform_id).in_(platform_ids))
            # WebChat titles live on the platform session, not on the
            # conversation row, so the search also matches session titles.
            if search_query:
                escaped_search_query = json.dumps(
                    search_query,
                    ensure_ascii=True,
                )[1:-1]
                conditions.append(
                    or_(
                        col(ConversationV2.title).icontains(search_query, autoescape=True),
                        col(ConversationV2.user_id).icontains(search_query, autoescape=True),
                        col(ConversationV2.conversation_id).icontains(search_query, autoescape=True),
                        content_text.icontains(search_query, autoescape=True),
                        content_text.icontains(escaped_search_query, autoescape=True),
                        _webchat_session_title_match(search_query),
                    )
                )
            keyword_query = str(kwargs.get("keyword_query") or "").strip()
            if keyword_query:
                escaped_keyword_query = json.dumps(
                    keyword_query,
                    ensure_ascii=True,
                )[1:-1]
                conditions.append(
                    or_(
                        col(ConversationV2.title).icontains(keyword_query, autoescape=True),
                        content_text.icontains(keyword_query, autoescape=True),
                        content_text.icontains(escaped_keyword_query, autoescape=True),
                        _webchat_session_title_match(keyword_query),
                    )
                )
            message_types = kwargs.get("message_types") or []
            if message_types:
                conditions.append(
                    or_(
                        *(
                            col(ConversationV2.user_id).contains(f":{msg_type}:", autoescape=True)
                            for msg_type in message_types
                        )
                    )
                )
            platforms = kwargs.get("platforms") or []
            if platforms:
                conditions.append(col(ConversationV2.platform_id).in_(platforms))
            exclude_ids = kwargs.get("exclude_ids") or []
            for exclude_id in exclude_ids:
                # Match the whole UMO or its platform segment only, so an id
                # like "astrbot" does not swallow platforms such as
                # "astrbotweb". Escape LIKE wildcards inside the id itself.
                escaped = (
                    exclude_id.replace("\\", "\\\\")
                    .replace("%", r"\%")
                    .replace("_", r"\_")
                )
                conditions.append(
                    not_(
                        or_(
                            col(ConversationV2.user_id) == exclude_id,
                            col(ConversationV2.user_id).like(
                                f"{escaped}:%", escape="\\"
                            ),
                        )
                    )
                )
            exclude_platforms = kwargs.get("exclude_platforms") or []
            if exclude_platforms:
                conditions.append(
                    not_(col(ConversationV2.platform_id).in_(exclude_platforms))
                )
            umo_query = str(kwargs.get("umo_query") or "").strip()
            if umo_query:
                conditions.append(col(ConversationV2.user_id).icontains(umo_query, autoescape=True))

            if conditions:
                base_query = base_query.where(*conditions)

            group_by_session = bool(kwargs.get("group_by_session", False))

            # Get total count matching the filters
            count_target = (
                func.distinct(ConversationV2.user_id)
                if group_by_session
                else ConversationV2.inner_conversation_id
            )
            count_query = select(func.count(count_target))
            if conditions:
                count_query = count_query.where(*conditions)
            total_count = await session.execute(count_query)
            total = total_count.scalar_one()

            # Get paginated results
            offset = (page - 1) * page_size
            sort_by = kwargs.get("sort_by", "created_at")
            sort_order = kwargs.get("sort_order", "desc")
            sort_column = (
                ConversationV2.updated_at
                if sort_by == "updated_at"
                else ConversationV2.created_at
            )
            order = sort_column.asc if sort_order == "asc" else sort_column.desc
            tie_breaker = (
                ConversationV2.inner_conversation_id.asc
                if sort_order == "asc"
                else ConversationV2.inner_conversation_id.desc
            )
            if group_by_session:
                session_sort = func.max(sort_column).label("session_sort")
                session_tie_breaker = func.max(
                    ConversationV2.inner_conversation_id
                ).label("session_tie_breaker")
                session_query = select(
                    ConversationV2.user_id,
                    session_sort,
                    session_tie_breaker,
                )
                if conditions:
                    session_query = session_query.where(*conditions)
                session_order = (
                    session_sort.asc if sort_order == "asc" else session_sort.desc
                )
                session_tie_order = (
                    session_tie_breaker.asc
                    if sort_order == "asc"
                    else session_tie_breaker.desc
                )
                session_rows = await session.execute(
                    session_query.group_by(ConversationV2.user_id)
                    .order_by(session_order())
                    .order_by(session_tie_order())
                    .offset(offset)
                    .limit(page_size)
                )
                session_ids = [row[0] for row in session_rows.all()]
                if not session_ids:
                    return [], total
                session_rank = case(
                    {session_id: index for index, session_id in enumerate(session_ids)},
                    value=ConversationV2.user_id,
                    else_=len(session_ids),
                )
                result_query = (
                    base_query.where(col(ConversationV2.user_id).in_(session_ids))
                    .order_by(session_rank)
                    .order_by(order())
                    .order_by(tie_breaker())
                )
            else:
                result_query = (
                    base_query.order_by(order())
                    .order_by(tie_breaker())
                    .offset(offset)
                    .limit(page_size)
                )
            if not include_history:
                result_query = result_query.options(defer(ConversationV2.content))
            if (
                not group_by_session
                and sort_by == "created_at"
                and (len(platforms) > 1 or len(platform_ids or []) > 1)
            ):
                # SQLite may choose the narrow platform index for IN queries and
                # then materialize a temporary sort. Force the global ordering
                # index for multi-platform pages while keeping ORM row mapping.
                compiled = result_query.compile(
                    dialect=sqlite_dialect(paramstyle="named"),
                    compile_kwargs={"render_postcompile": True},
                )
                indexed_sql = compiled.string.replace(
                    "FROM conversations",
                    "FROM conversations INDEXED BY "
                    "ix_conversations_created_at_inner_id",
                    1,
                )
                conversation_columns = [
                    column
                    for column in ConversationV2.__table__.columns
                    if include_history or column.name != "content"
                ]
                result_query = select(ConversationV2).from_statement(
                    text(indexed_sql).columns(*conversation_columns),
                )
                if not include_history:
                    result_query = result_query.options(
                        defer(ConversationV2.content),
                    )
                result = await session.execute(result_query, compiled.params)
            else:
                result = await session.execute(result_query)
            conversations = result.scalars().all()

            return conversations, total

    async def get_conversation_platform_ids(self) -> list[str]:
        """Return distinct platform IDs referenced by conversation history.

        Returns:
            Sorted platform IDs that have at least one conversation.
        """
        async with self.get_db() as session:
            result = await session.execute(
                select(ConversationV2.platform_id)
                .distinct()
                .order_by(ConversationV2.platform_id)
            )
            return [platform_id for platform_id in result.scalars() if platform_id]

    async def create_conversation(
        self,
        user_id,
        platform_id,
        content=None,
        title=None,
        persona_id=None,
        cid=None,
        created_at=None,
        updated_at=None,
    ):
        kwargs = {}
        if cid:
            kwargs["conversation_id"] = cid
        if created_at:
            kwargs["created_at"] = created_at
        if updated_at:
            kwargs["updated_at"] = updated_at
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_conversation = ConversationV2(
                    user_id=user_id,
                    content=content or [],
                    platform_id=platform_id,
                    title=title,
                    persona_id=persona_id,
                    **kwargs,
                )
                session.add(new_conversation)
                return new_conversation

    async def update_conversation(
        self,
        cid,
        title=None,
        persona_id=None,
        content=None,
        token_usage=None,
        *,
        return_record: bool = True,
        expected_content: list | None = None,
        if_exists: bool = False,
    ) -> ConversationV2 | None:
        async with self.get_db() as session:
            session: AsyncSession
            if expected_content is not None or if_exists:
                await session.execute(text("BEGIN IMMEDIATE"))
                try:
                    row = (
                        await session.execute(
                            select(ConversationV2).where(
                                col(ConversationV2.conversation_id) == cid
                            )
                        )
                    ).scalar_one_or_none()
                    if row is None:
                        await session.rollback()
                        return None
                    if (
                        expected_content is not None
                        and (row.content or []) != expected_content
                    ):
                        await session.rollback()
                        return None
                    values = {}
                    if title is not None:
                        values["title"] = title
                    if persona_id is not None:
                        values["persona_id"] = persona_id
                    if content is not None:
                        values["content"] = content
                    if token_usage is not None:
                        values["token_usage"] = token_usage
                    if not values:
                        await session.rollback()
                        return None
                    await session.execute(
                        update(ConversationV2)
                        .where(col(ConversationV2.conversation_id) == cid)
                        .values(**values)
                    )
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise
            else:
                async with session.begin():
                    query = update(ConversationV2).where(
                        col(ConversationV2.conversation_id) == cid,
                    )
                    values = {}
                    if title is not None:
                        values["title"] = title
                    if persona_id is not None:
                        values["persona_id"] = persona_id
                    if content is not None:
                        values["content"] = content
                    if token_usage is not None:
                        values["token_usage"] = token_usage
                    if not values:
                        return None
                    query = query.values(**values)
                    await session.execute(query)
        if return_record:
            return await self.get_conversation_by_id(cid)
        return None

    async def append_conversation_messages(
        self,
        cid: str,
        messages: list[dict],
        *,
        expected_user_id: str | None = None,
        expected_persona_id: str | None = None,
        token_usage: int | None = None,
    ) -> bool:
        """Atomically append messages to an existing conversation with full-history idempotency.

        Args:
            cid: Target conversation ID. Must still exist; deleted conversations are never resurrected.
            messages: Ordered list of message dicts to append.
            expected_user_id: Optional expected conversation owner (unified_msg_origin).
            expected_persona_id: Optional expected conversation persona ID.
            token_usage: Optional updated token usage to persist in the same transaction.

        Returns:
            True if the conversation existed and matched ownership (even if all messages were
            already recorded idempotently); False if missing or owned by another user/persona.
        """
        if not cid:
            return False
        if not messages and token_usage is None:
            return True

        if not self.inited:
            async with self.get_db():
                pass

        # Fast path: pure token_usage update without messages never reads the
        # conversation content blob or runs content CAS.
        if not messages:
            if token_usage <= 0:
                async with self.get_db() as session:
                    row = (
                        await session.execute(
                            select(
                                col(ConversationV2.user_id),
                                col(ConversationV2.persona_id),
                            ).where(col(ConversationV2.conversation_id) == cid)
                        )
                    ).one_or_none()
                if row is None:
                    return False
                if expected_user_id is not None and row[0] != expected_user_id:
                    return False
                if (
                    expected_persona_id is not None
                    and (row[1] or "") != expected_persona_id
                ):
                    return False
                return True

            async def _update_usage_only(session: AsyncSession) -> bool:
                row = (
                    await session.execute(
                        select(
                            col(ConversationV2.user_id),
                            col(ConversationV2.persona_id),
                            col(ConversationV2.token_usage),
                        ).where(col(ConversationV2.conversation_id) == cid)
                    )
                ).one_or_none()
                if row is None:
                    return False
                if expected_user_id is not None and row[0] != expected_user_id:
                    return False
                if (
                    expected_persona_id is not None
                    and (row[1] or "") != expected_persona_id
                ):
                    return False
                live_usage = int(row[2] or 0)
                if token_usage > live_usage:
                    updated_at_utc = (
                        datetime.now(timezone.utc)
                        .replace(tzinfo=None)
                        .isoformat(sep=" ")
                    )
                    await session.execute(
                        text(
                            "UPDATE conversations "
                            "SET token_usage = MAX(COALESCE(token_usage, 0), :req_usage), "
                            "updated_at = :updated_at "
                            "WHERE conversation_id = :cid "
                            "AND COALESCE(token_usage, 0) < :req_usage"
                        ),
                        {
                            "cid": cid,
                            "req_usage": token_usage,
                            "updated_at": updated_at_utc,
                        },
                    )
                return True

            coord = self._active_bg_coordinator()
            scope_cm = coord.interactive_scope() if coord is not None else nullcontext()
            with scope_cm:
                return await run_idempotent_tx(
                    self.AsyncSessionLocal,
                    _update_usage_only,
                    op_tag="append_conversation_token_usage",
                    budget_s=2.0,
                    max_attempts=5,
                    base_delay_s=0.015,
                    immediate=True,
                )

        serializer = (
            getattr(self.engine.dialect, "_json_serializer", None) or json.dumps
        )
        deserializer = (
            getattr(self.engine.dialect, "_json_deserializer", None) or json.loads
        )
        deadline = time.monotonic() + 2.0
        last_err: Exception | None = None
        messages_snapshot: tuple[object, ...] | None = None
        can_probe_zerocopy = (
            bool(getattr(self, "_has_blake2b_udf", False))
            and bool(getattr(self, "_sqlite_is_utf8", False))
            and serializer is json.dumps
            and deserializer is json.loads
        )
        for attempt in range(5):
            # Phase 1: Prepare immutable payload OUTSIDE the write lock.
            zerocopy_tail_blob: bytes | None = None
            zerocopy_keep_blob_len: int | None = None
            zerocopy_prev_digest: str | None = None
            zerocopy_prev_len: int | None = None
            zerocopy_summary_update: _AppendSummaryUpdate | None = None
            zerocopy_changed = False
            zerocopy_row_token_usage = 0
            used_zerocopy = False

            if can_probe_zerocopy:
                async with self.get_db() as meta_session:
                    meta_row = (
                        await meta_session.execute(
                            text(
                                "SELECT user_id, persona_id, token_usage, "
                                "typeof(content), "
                                "length(CAST(content AS TEXT)), "
                                "length(CAST(content AS BLOB)), "
                                "iris_blake2b(CAST(content AS BLOB)), "
                                "instr(CAST(content AS BLOB), X'00'), "
                                "substr(CAST(content AS BLOB), "
                                "MAX(1, length(CAST(content AS BLOB)) - 63)) "
                                "FROM conversations WHERE conversation_id = :cid"
                            ),
                            {"cid": cid},
                        )
                    ).one_or_none()
                if meta_row is None:
                    return False
                (
                    meta_user_id,
                    meta_persona_id,
                    meta_token_usage,
                    meta_typeof,
                    meta_text_len,
                    meta_blob_len,
                    meta_digest,
                    meta_nul_pos,
                    meta_tail64,
                ) = meta_row
                if expected_user_id is not None and meta_user_id != expected_user_id:
                    return False
                if (
                    expected_persona_id is not None
                    and (meta_persona_id or "") != expected_persona_id
                ):
                    return False
                if (
                    meta_typeof == "text"
                    and isinstance(meta_blob_len, int)
                    and meta_blob_len > 1_048_576
                    and isinstance(meta_text_len, int)
                    and isinstance(meta_digest, str)
                    and meta_nul_pos == 0
                    and isinstance(meta_tail64, (bytes, bytearray))
                ):
                    cached_zc = _lookup_append_summary(
                        self, cid, meta_text_len, meta_digest
                    )
                    if (
                        cached_zc is not None
                        and cached_zc.had_existing
                        and cached_zc.existing_count > 0
                        and cached_zc.array_bounds is not None
                    ):
                        tail_bytes = bytes(meta_tail64)
                        pos = len(tail_bytes) - 1
                        while pos >= 0 and tail_bytes[pos] in b" \t\r\n":
                            pos -= 1
                        if pos >= 0 and tail_bytes[pos] == 0x5D:  # ']'
                            trailing_ws = len(tail_bytes) - 1 - pos
                            expected_end = meta_text_len - 1 - trailing_ws
                            if cached_zc.array_bounds[1] == expected_end:
                                phase1_start_ns = time.perf_counter_ns()
                                try:
                                    if messages_snapshot is None:
                                        messages_snapshot = tuple(
                                            copy.deepcopy(m) for m in messages
                                        )
                                    (
                                        zerocopy_prev_digest,
                                        zerocopy_changed,
                                        zc_tail_str,
                                        zerocopy_summary_update,
                                        _zc_hit,
                                    ) = _prepare_append_phase1_with_summary(
                                        None,
                                        messages_snapshot,
                                        use_digest_cas=True,
                                        serializer=serializer,
                                        deserializer=deserializer,
                                        db=self,
                                        cid=cid,
                                        _zerocopy_summary=cached_zc,
                                        _zerocopy_prev_len=meta_text_len,
                                        _zerocopy_prev_digest=meta_digest,
                                        _zerocopy_bounds=cached_zc.array_bounds,
                                    )
                                    if zerocopy_changed and zc_tail_str is not None:
                                        zc_tail_bytes = zc_tail_str.encode("utf-8")
                                        if b"\x00" not in zc_tail_bytes:
                                            zerocopy_tail_blob = zc_tail_bytes
                                            zerocopy_keep_blob_len = (
                                                meta_blob_len
                                                - len(tail_bytes)
                                                + pos
                                            )
                                            zerocopy_prev_len = meta_text_len
                                            zerocopy_row_token_usage = int(
                                                meta_token_usage or 0
                                            )
                                            used_zerocopy = True
                                    elif not zerocopy_changed:
                                        zerocopy_prev_len = meta_text_len
                                        zerocopy_row_token_usage = int(
                                            meta_token_usage or 0
                                        )
                                        used_zerocopy = True
                                except _SummaryCacheFallback:
                                    used_zerocopy = False
                                if used_zerocopy:
                                    phase1_ms = (
                                        time.perf_counter_ns() - phase1_start_ns
                                    ) / 1_000_000.0
                                    _p1_timing = get_turn_timing()
                                    if _p1_timing is not None and _p1_timing.enabled:
                                        _p1_timing.record_counter(
                                            "history_append_phase1_ms",
                                            int(round(phase1_ms)),
                                        )
                                        _p1_timing.record_counter(
                                            "history_append_phase1_cache_hit", 1
                                        )

            if used_zerocopy:
                prev_raw = None
                prev_len = zerocopy_prev_len
                prev_digest = zerocopy_prev_digest
                use_digest_cas = True
                use_blob_udf = True
                changed = zerocopy_changed
                new_raw = None
                summary_update = zerocopy_summary_update
                row_token_usage = zerocopy_row_token_usage
            else:
                async with self.get_db() as read_session:
                    read_row = (
                        await read_session.execute(
                            select(
                                col(ConversationV2.user_id),
                                col(ConversationV2.persona_id),
                                col(ConversationV2.token_usage),
                                cast(ConversationV2.content, Text),
                            ).where(col(ConversationV2.conversation_id) == cid)
                        )
                    ).one_or_none()
                if read_row is None:
                    return False
                row_user_id, row_persona_id, row_token_usage, prev_raw = read_row
                del read_row
                if expected_user_id is not None and row_user_id != expected_user_id:
                    return False
                if (
                    expected_persona_id is not None
                    and (row_persona_id or "") != expected_persona_id
                ):
                    return False
                prev_len = len(prev_raw) if isinstance(prev_raw, str) else None
                use_digest_cas = (
                    bool(getattr(self, "_has_blake2b_udf", False))
                    and isinstance(prev_raw, str)
                    and len(prev_raw) > 1_048_576
                )
                use_blob_udf = use_digest_cas and bool(
                    getattr(self, "_sqlite_is_utf8", False)
                )
                phase1_start_ns = time.perf_counter_ns()
                summary_out: list[tuple[_AppendSummaryUpdate | None, bool]] = []
                if isinstance(prev_raw, str) and len(prev_raw) >= 65536:
                    if messages_snapshot is None:
                        messages_snapshot = tuple(copy.deepcopy(m) for m in messages)
                    prev_digest, changed, new_raw = await asyncio.to_thread(
                        _prepare_append_phase1,
                        prev_raw,
                        messages_snapshot,
                        use_digest_cas=use_digest_cas,
                        serializer=serializer,
                        deserializer=deserializer,
                        db=self,
                        cid=cid,
                        _summary_out=summary_out,
                    )
                else:
                    prev_digest, changed, new_raw = _prepare_append_phase1(
                        prev_raw,
                        messages,
                        use_digest_cas=use_digest_cas,
                        serializer=serializer,
                        deserializer=deserializer,
                        db=self,
                        cid=cid,
                        _summary_out=summary_out,
                    )
                summary_update, phase1_cache_hit = (
                    summary_out[0] if summary_out else (None, False)
                )
                phase1_ms = (time.perf_counter_ns() - phase1_start_ns) / 1_000_000.0
                _p1_timing = get_turn_timing()
                if _p1_timing is not None and _p1_timing.enabled:
                    _p1_timing.record_counter(
                        "history_append_phase1_ms", int(round(phase1_ms))
                    )
                    if use_digest_cas:
                        _p1_timing.record_counter(
                            "history_append_phase1_cache_hit",
                            1 if phase1_cache_hit else 0,
                        )
                if use_digest_cas:
                    # Drop the large raw snapshot before entering Phase 2.
                    del prev_raw
                    prev_raw = None
            if use_digest_cas:
                digest_expr = (
                    "iris_blake2b(CAST(content AS BLOB))"
                    if use_blob_udf
                    else "iris_blake2b(CAST(content AS TEXT))"
                )
                cas_sql = (
                    "length(CAST(content AS TEXT)) = :prev_len "
                    f"AND {digest_expr} = :prev_digest"
                )
                cas_param: dict[str, object] = {
                    "prev_len": prev_len,
                    "prev_digest": prev_digest,
                }
            else:
                cas_sql = "CAST(content AS TEXT) IS :prev_raw"
                cas_param = {"prev_raw": prev_raw}
            stale_needs_usage_check = token_usage is not None and token_usage > int(
                row_token_usage or 0
            )
            if not changed and not stale_needs_usage_check:
                return True

            # Phase 2: Short BEGIN IMMEDIATE with exact CAS verification on both
            # content and live token_usage, preserving ORM updated_at semantics.
            t_wait_ns = time.monotonic_ns()
            holder_token: str | None = None
            cas_conflict = False
            coord = self._active_bg_coordinator()
            scope_cm = coord.interactive_scope() if coord is not None else nullcontext()
            try:
                with scope_cm:
                    async with self.get_db() as session:
                        session: AsyncSession
                        await session.execute(text("BEGIN IMMEDIATE"))
                        holder_token = register_write_lock_holder(
                            "append_conversation_messages"
                        )
                        try:
                            check_row = (
                                await session.execute(
                                    select(
                                        col(ConversationV2.user_id),
                                        col(ConversationV2.persona_id),
                                        col(ConversationV2.token_usage),
                                    ).where(col(ConversationV2.conversation_id) == cid)
                                )
                            ).one_or_none()
                            if check_row is None:
                                await session.rollback()
                                return False
                            if (
                                expected_user_id is not None
                                and check_row[0] != expected_user_id
                            ):
                                await session.rollback()
                                return False
                            if (
                                expected_persona_id is not None
                                and (check_row[1] or "") != expected_persona_id
                            ):
                                await session.rollback()
                                return False
                            live_usage = int(check_row[2] or 0)
                            if not changed:
                                if token_usage is not None and token_usage > live_usage:
                                    res = await session.execute(
                                        update(ConversationV2)
                                        .where(
                                            col(ConversationV2.conversation_id) == cid,
                                            func.coalesce(ConversationV2.token_usage, 0)
                                            < token_usage,
                                            text(cas_sql),
                                        )
                                        .values(token_usage=token_usage),
                                        cas_param,
                                    )
                                    if (res.rowcount or 0) != 1:
                                        # Re-check whether content changed vs usage bumped.
                                        still_same = (
                                            await session.execute(
                                                text(
                                                    "SELECT token_usage FROM conversations "
                                                    "WHERE conversation_id = :cid "
                                                    f"AND {cas_sql}"
                                                ),
                                                {"cid": cid, **cas_param},
                                            )
                                        ).scalar_one_or_none()
                                        if still_same is None:
                                            await session.rollback()
                                            cas_conflict = True
                                        else:
                                            await session.commit()
                                            return True
                                    else:
                                        await session.commit()
                                        return True
                                else:
                                    await session.commit()
                                    return True
                            else:
                                # Recompute token_usage against the live row under
                                # BEGIN IMMEDIATE and mirror TimestampMixin.onupdate.
                                updated_at_utc = (
                                    datetime.now(timezone.utc)
                                    .replace(tzinfo=None)
                                    .isoformat(sep=" ")
                                )
                                params: dict[str, object] = {
                                    "cid": cid,
                                    "updated_at": updated_at_utc,
                                    **cas_param,
                                }
                                usage_clause = ""
                                if token_usage == 0:
                                    usage_clause = ", token_usage = 0"
                                elif (
                                    token_usage is not None and token_usage > live_usage
                                ):
                                    usage_clause = (
                                        ", token_usage = MAX(COALESCE(token_usage, 0), "
                                        ":req_usage)"
                                    )
                                    params["req_usage"] = token_usage
                                if used_zerocopy and zerocopy_tail_blob is not None:
                                    params["keep_blob_len"] = zerocopy_keep_blob_len
                                    params["tail_blob"] = zerocopy_tail_blob
                                    zc_res = (
                                        await session.execute(
                                            text(
                                                "UPDATE conversations "
                                                "SET content = CAST("
                                                "substr(CAST(content AS BLOB), 1, :keep_blob_len) "
                                                "|| :tail_blob AS TEXT), "
                                                "updated_at = :updated_at"
                                                + usage_clause
                                                + " WHERE conversation_id = :cid"
                                                + f" AND {cas_sql}"
                                                + " RETURNING length(CAST(content AS TEXT)), "
                                                "iris_blake2b(CAST(content AS BLOB))"
                                            ),
                                            params,
                                        )
                                    ).one_or_none()
                                    if zc_res is None:
                                        await session.rollback()
                                        cas_conflict = True
                                    else:
                                        post_len, post_digest = zc_res
                                        await session.commit()
                                        if (
                                            summary_update is not None
                                            and isinstance(post_len, int)
                                            and isinstance(post_digest, str)
                                        ):
                                            _store_append_summary(
                                                self,
                                                cid,
                                                _AppendSummaryUpdate(
                                                    new_len=post_len,
                                                    new_digest=post_digest,
                                                    summary=summary_update.summary,
                                                ),
                                            )
                                        return True
                                else:
                                    params["content"] = new_raw
                                    res = await session.execute(
                                        text(
                                            "UPDATE conversations "
                                            "SET content = :content, updated_at = :updated_at"
                                            + usage_clause
                                            + " WHERE conversation_id = :cid"
                                            + f" AND {cas_sql}"
                                        ),
                                        params,
                                    )
                                    if (res.rowcount or 0) != 1:
                                        await session.rollback()
                                        cas_conflict = True
                                    else:
                                        await session.commit()
                                        if summary_update is not None:
                                            _store_append_summary(
                                                self, cid, summary_update
                                            )
                                        return True
                        except BaseException:
                            await session.rollback()
                            raise
                        finally:
                            if holder_token is not None:
                                held_ms = release_write_lock_holder(holder_token)
                                holder_token = None
                                timing = get_turn_timing()
                                if timing is not None and held_ms is not None:
                                    timing.record_sql(
                                        "append_conversation_messages",
                                        held_ms,
                                        write_lock_hold_ms=held_ms,
                                    )
            except OperationalError as exc:
                wait_ms = (time.monotonic_ns() - t_wait_ns) / 1_000_000
                record_lock_contention(
                    exc, op="append_conversation_messages", wait_ms=wait_ms
                )
                if not is_retryable_sqlite_error(exc) or attempt >= 4:
                    raise
                last_err = exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                await asyncio.sleep(
                    min(remaining, 0.015 * (2**attempt) * (0.7 + 0.6 * random.random()))
                )
                continue
            finally:
                if holder_token is not None:
                    release_write_lock_holder(holder_token)
            if cas_conflict:
                if attempt >= 4:
                    raise RuntimeError(
                        "Concurrent conversation update conflict exhausted retry budget"
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        "Concurrent conversation update conflict exhausted retry budget"
                    )
                await asyncio.sleep(
                    min(remaining, 0.01 * (attempt + 1) * (0.7 + 0.6 * random.random()))
                )
                continue
        if last_err is not None:
            raise last_err
        return False

    async def delete_conversation(self, cid) -> None:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(ConversationV2).where(
                        col(ConversationV2.conversation_id) == cid,
                    ),
                )

    async def delete_conversations_by_user_id(self, user_id: str) -> None:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(ConversationV2).where(
                        col(ConversationV2.user_id) == user_id
                    ),
                )

    async def get_session_conversations(
        self,
        page=1,
        page_size=20,
        search_query=None,
        platform=None,
    ) -> tuple[list[dict], int]:
        """Get paginated session conversations with joined conversation and persona details."""
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            conversation_id = col(Preference.value)["val"].as_string()

            base_query = (
                select(
                    col(Preference.scope_id).label("session_id"),
                    conversation_id.label("conversation_id"),
                    col(ConversationV2.persona_id).label("persona_id"),
                    col(ConversationV2.title).label("title"),
                    col(Persona.persona_id).label("persona_name"),
                )
                .select_from(Preference)
                .outerjoin(
                    ConversationV2,
                    conversation_id == ConversationV2.conversation_id,
                )
                .outerjoin(
                    Persona,
                    col(ConversationV2.persona_id) == Persona.persona_id,
                )
                .where(Preference.scope == "umo", Preference.key == "sel_conv_id")
            )

            # 搜索筛选
            if search_query:
                base_query = base_query.where(
                    or_(
                        col(Preference.scope_id).icontains(search_query, autoescape=True),
                        col(ConversationV2.title).icontains(search_query, autoescape=True),
                        col(Persona.persona_id).icontains(search_query, autoescape=True),
                    ),
                )

            # 平台筛选
            if platform:
                base_query = base_query.where(
                    col(Preference.scope_id).startswith(f"{platform}:", autoescape=True),
                )

            # 排序
            base_query = base_query.order_by(Preference.scope_id)

            # 分页结果
            result_query = base_query.offset(offset).limit(page_size)
            result = await session.execute(result_query)
            rows = result.fetchall()

            # 查询总数（应用相同的筛选条件）
            count_base_query = (
                select(func.count(col(Preference.scope_id)))
                .select_from(Preference)
                .outerjoin(
                    ConversationV2,
                    conversation_id == ConversationV2.conversation_id,
                )
                .outerjoin(
                    Persona,
                    col(ConversationV2.persona_id) == Persona.persona_id,
                )
                .where(Preference.scope == "umo", Preference.key == "sel_conv_id")
            )

            # 应用相同的搜索和平台筛选条件到计数查询
            if search_query:
                count_base_query = count_base_query.where(
                    or_(
                        col(Preference.scope_id).icontains(search_query, autoescape=True),
                        col(ConversationV2.title).icontains(search_query, autoescape=True),
                        col(Persona.persona_id).icontains(search_query, autoescape=True),
                    ),
                )

            if platform:
                count_base_query = count_base_query.where(
                    col(Preference.scope_id).startswith(f"{platform}:", autoescape=True),
                )

            total_result = await session.execute(count_base_query)
            total = total_result.scalar() or 0

            sessions_data = [
                {
                    "session_id": row.session_id,
                    "conversation_id": row.conversation_id,
                    "persona_id": row.persona_id,
                    "title": row.title,
                    "persona_name": row.persona_name,
                }
                for row in rows
            ]
            return sessions_data, total

    async def insert_platform_message_history(
        self,
        platform_id,
        user_id,
        content,
        sender_id=None,
        sender_name=None,
        llm_checkpoint_id=None,
        max_messages=None,
    ):
        """Insert a new platform message history record."""
        if not self.inited:
            async with self.get_db():
                pass

        async def _write(session: AsyncSession) -> PlatformMessageHistory:
            new_history = PlatformMessageHistory(
                platform_id=platform_id,
                user_id=user_id,
                content=content,
                sender_id=sender_id,
                sender_name=sender_name,
                llm_checkpoint_id=llm_checkpoint_id,
            )
            session.add(new_history)
            await session.flush()
            if max_messages is not None:
                keep_ids = (
                    select(PlatformMessageHistory.id)
                    .where(
                        col(PlatformMessageHistory.platform_id) == platform_id,
                        col(PlatformMessageHistory.user_id) == user_id,
                    )
                    .order_by(desc(PlatformMessageHistory.id))
                    .limit(max(1, int(max_messages)))
                )
                await session.execute(
                    delete(PlatformMessageHistory).where(
                        col(PlatformMessageHistory.platform_id) == platform_id,
                        col(PlatformMessageHistory.user_id) == user_id,
                        col(PlatformMessageHistory.id).not_in(keep_ids),
                    )
                )
            return new_history

        coord = self._active_bg_coordinator()
        scope_cm = coord.interactive_scope() if coord is not None else nullcontext()
        with scope_cm:
            return await run_idempotent_tx(
                self.AsyncSessionLocal,
                _write,
                op_tag="insert_platform_message_history",
                budget_s=2.0,
                max_attempts=5,
                begin_mode="write_first",
            )

    async def update_platform_message_history(
        self,
        message_id: int,
        content: dict | None = None,
        llm_checkpoint_id: str | None = None,
    ) -> None:
        """Update a platform message history record."""
        values = {}
        if content is not None:
            values["content"] = content
        if llm_checkpoint_id is not None:
            values["llm_checkpoint_id"] = llm_checkpoint_id
        if not values:
            return

        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    update(PlatformMessageHistory)
                    .where(col(PlatformMessageHistory.id) == message_id)
                    .values(**values)
                )

    async def delete_platform_message_history_by_id(self, message_id: int) -> None:
        """Delete a platform message history record by ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(PlatformMessageHistory).where(
                        col(PlatformMessageHistory.id) == message_id
                    )
                )

    async def delete_platform_message_offset(
        self,
        platform_id,
        user_id,
        offset_sec=86400,
    ) -> None:
        """Delete platform message history records newer than the specified offset."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                # created_at stores UTC wall-clock values, so compare in UTC.
                now = datetime.now(timezone.utc)
                cutoff_time = now - timedelta(seconds=offset_sec)
                await session.execute(
                    delete(PlatformMessageHistory).where(
                        col(PlatformMessageHistory.platform_id) == platform_id,
                        col(PlatformMessageHistory.user_id) == user_id,
                        col(PlatformMessageHistory.created_at) >= cutoff_time,
                    ),
                )

    async def get_platform_message_history(
        self,
        platform_id,
        user_id,
        page=1,
        page_size=20,
    ):
        """Get platform message history records."""
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            query = (
                select(PlatformMessageHistory)
                .where(
                    PlatformMessageHistory.platform_id == platform_id,
                    PlatformMessageHistory.user_id == user_id,
                )
                .order_by(
                    desc(PlatformMessageHistory.created_at),
                    desc(PlatformMessageHistory.id),
                )
            )
            result = await session.execute(query.offset(offset).limit(page_size))
            return result.scalars().all()

    async def count_platform_message_history(
        self,
        platform_id: str,
        user_id: str,
    ) -> int:
        """Count platform message history records for a scope.

        Args:
            platform_id: Platform identifier used to partition history.
            user_id: Platform user or session identifier.

        Returns:
            Number of records matching the platform/user scope.
        """
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(func.count(PlatformMessageHistory.id)).where(
                    PlatformMessageHistory.platform_id == platform_id,
                    PlatformMessageHistory.user_id == user_id,
                )
            )
            return int(result.scalar_one() or 0)

    async def get_platform_message_history_by_id(
        self, message_id: int
    ) -> PlatformMessageHistory | None:
        """Get a platform message history record by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(PlatformMessageHistory).where(
                PlatformMessageHistory.id == message_id
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def create_webchat_thread(
        self,
        creator: str,
        parent_session_id: str,
        parent_message_id: int,
        base_checkpoint_id: str,
        selected_text: str,
    ) -> WebChatThread:
        """Create a WebChat side thread."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                thread = WebChatThread(
                    creator=creator,
                    parent_session_id=parent_session_id,
                    parent_message_id=parent_message_id,
                    base_checkpoint_id=base_checkpoint_id,
                    selected_text=selected_text,
                )
                session.add(thread)
                await session.flush()
                await session.refresh(thread)
                return thread

    async def get_webchat_thread_by_id(
        self,
        thread_id: str,
    ) -> WebChatThread | None:
        """Get a WebChat side thread by thread_id."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(WebChatThread).where(WebChatThread.thread_id == thread_id)
            )
            return result.scalar_one_or_none()

    async def get_webchat_threads_by_parent_session(
        self,
        parent_session_id: str,
        creator: str | None = None,
    ) -> list[WebChatThread]:
        """Get side threads for a parent WebChat session."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(WebChatThread).where(
                WebChatThread.parent_session_id == parent_session_id
            )
            if creator is not None:
                query = query.where(WebChatThread.creator == creator)
            query = query.order_by(col(WebChatThread.created_at))
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_webchat_thread_by_parent_message_and_text(
        self,
        parent_session_id: str,
        parent_message_id: int,
        selected_text: str,
        creator: str | None = None,
    ) -> WebChatThread | None:
        """Get an existing side thread for the same selected text."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(WebChatThread).where(
                WebChatThread.parent_session_id == parent_session_id,
                WebChatThread.parent_message_id == parent_message_id,
                WebChatThread.selected_text == selected_text,
            )
            if creator is not None:
                query = query.where(WebChatThread.creator == creator)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def delete_webchat_thread(self, thread_id: str) -> None:
        """Delete a WebChat side thread."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(WebChatThread).where(
                        col(WebChatThread.thread_id) == thread_id
                    )
                )

    async def delete_webchat_threads_by_parent_session(
        self,
        parent_session_id: str,
    ) -> list[str]:
        """Delete side threads for a parent WebChat session."""
        threads = await self.get_webchat_threads_by_parent_session(parent_session_id)
        thread_ids = [thread.thread_id for thread in threads]
        if not thread_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(WebChatThread).where(
                        col(WebChatThread.thread_id).in_(thread_ids)
                    )
                )
        return thread_ids

    async def delete_webchat_threads_by_parent_message_ids(
        self,
        parent_session_id: str,
        parent_message_ids: list[int],
    ) -> list[str]:
        """Delete side threads linked to parent message IDs."""
        if not parent_message_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(WebChatThread.thread_id).where(
                    WebChatThread.parent_session_id == parent_session_id,
                    col(WebChatThread.parent_message_id).in_(parent_message_ids),
                )
            )
            thread_ids = list(result.scalars().all())
        if not thread_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(WebChatThread).where(
                        col(WebChatThread.thread_id).in_(thread_ids)
                    )
                )
        return thread_ids

    async def insert_attachment(self, path, type, mime_type):
        """Insert a new attachment record."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_attachment = Attachment(
                    path=path,
                    type=type,
                    mime_type=mime_type,
                )
                session.add(new_attachment)
                return new_attachment

    async def get_attachment_by_id(self, attachment_id):
        """Get an attachment by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Attachment).where(Attachment.attachment_id == attachment_id)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_attachments(self, attachment_ids: list[str]) -> list:
        """Get multiple attachments by their IDs."""
        if not attachment_ids:
            return []
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Attachment).where(
                col(Attachment.attachment_id).in_(attachment_ids)
            )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def delete_attachment(self, attachment_id: str) -> bool:
        """Delete an attachment by its ID.

        Returns True if the attachment was deleted, False if it was not found.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = delete(Attachment).where(
                    col(Attachment.attachment_id) == attachment_id
                )
                result = T.cast(CursorResult, await session.execute(query))
                return result.rowcount > 0

    async def delete_attachments(self, attachment_ids: list[str]) -> int:
        """Delete multiple attachments by their IDs.

        Returns the number of attachments deleted.
        """
        if not attachment_ids:
            return 0
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = delete(Attachment).where(
                    col(Attachment.attachment_id).in_(attachment_ids)
                )
                result = T.cast(CursorResult, await session.execute(query))
                return result.rowcount

    async def create_api_key(
        self,
        name: str,
        key_hash: str,
        key_prefix: str,
        scopes: list[str] | None,
        created_by: str,
        expires_at: datetime | None = None,
    ) -> ApiKey:
        """Create a new API key record."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                api_key = ApiKey(
                    name=name,
                    key_hash=key_hash,
                    key_prefix=key_prefix,
                    scopes=scopes,
                    created_by=created_by,
                    expires_at=expires_at,
                )
                session.add(api_key)
                await session.flush()
                await session.refresh(api_key)
                return api_key

    async def list_api_keys(self) -> list[ApiKey]:
        """List all API keys."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(ApiKey).order_by(desc(ApiKey.created_at))
            )
            return list(result.scalars().all())

    async def get_api_key_by_id(self, key_id: str) -> ApiKey | None:
        """Get an API key by key_id."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(ApiKey).where(ApiKey.key_id == key_id)
            )
            return result.scalar_one_or_none()

    async def get_active_api_key_by_hash(self, key_hash: str) -> ApiKey | None:
        """Get an active API key by hash (not revoked, not expired)."""
        async with self.get_db() as session:
            session: AsyncSession
            now = datetime.now(timezone.utc)
            query = select(ApiKey).where(
                ApiKey.key_hash == key_hash,
                col(ApiKey.revoked_at).is_(None),
                or_(col(ApiKey.expires_at).is_(None), col(ApiKey.expires_at) > now),
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def touch_api_key(self, key_id: str) -> None:
        """Update last_used_at of an API key."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    update(ApiKey)
                    .where(col(ApiKey.key_id) == key_id)
                    .values(last_used_at=datetime.now(timezone.utc)),
                )

    async def revoke_api_key(self, key_id: str) -> bool:
        """Revoke an API key."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = (
                    update(ApiKey)
                    .where(col(ApiKey.key_id) == key_id)
                    .values(revoked_at=datetime.now(timezone.utc))
                )
                result = T.cast(CursorResult, await session.execute(query))
                return result.rowcount > 0

    async def delete_api_key(self, key_id: str) -> bool:
        """Delete an API key."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                result = T.cast(
                    CursorResult,
                    await session.execute(
                        delete(ApiKey).where(col(ApiKey.key_id) == key_id)
                    ),
                )
                return result.rowcount > 0

    async def insert_persona(
        self,
        persona_id,
        system_prompt,
        begin_dialogs=None,
        tools=None,
        skills=None,
        custom_error_message=None,
        folder_id=None,
        sort_order=0,
    ):
        """Insert a new persona record."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_persona = Persona(
                    persona_id=persona_id,
                    system_prompt=system_prompt,
                    begin_dialogs=begin_dialogs or [],
                    tools=tools,
                    skills=skills,
                    custom_error_message=custom_error_message,
                    folder_id=folder_id,
                    sort_order=sort_order,
                )
                session.add(new_persona)
                await session.flush()
                await session.refresh(new_persona)
                return new_persona

    async def get_persona_by_id(self, persona_id):
        """Get a persona by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Persona).where(Persona.persona_id == persona_id)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_personas(self):
        """Get all personas for a specific bot."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Persona)
            result = await session.execute(query)
            return result.scalars().all()

    async def update_persona(
        self,
        persona_id,
        system_prompt=None,
        begin_dialogs=None,
        tools=NOT_GIVEN,
        skills=NOT_GIVEN,
        custom_error_message=NOT_GIVEN,
    ):
        """Update a persona's system prompt or begin dialogs."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = update(Persona).where(col(Persona.persona_id) == persona_id)
                values = {}
                if system_prompt is not None:
                    values["system_prompt"] = system_prompt
                if begin_dialogs is not None:
                    values["begin_dialogs"] = begin_dialogs
                if tools is not NOT_GIVEN:
                    values["tools"] = tools
                if skills is not NOT_GIVEN:
                    values["skills"] = skills
                if custom_error_message is not NOT_GIVEN:
                    values["custom_error_message"] = custom_error_message
                if not values:
                    return None
                query = query.values(**values)
                await session.execute(query)
        return await self.get_persona_by_id(persona_id)

    async def delete_persona(self, persona_id) -> None:
        """Delete a persona by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(Persona).where(col(Persona.persona_id) == persona_id),
                )

    # ====
    # Persona Folder Management
    # ====

    async def insert_persona_folder(
        self,
        name: str,
        parent_id: str | None = None,
        description: str | None = None,
        sort_order: int = 0,
    ) -> PersonaFolder:
        """Insert a new persona folder."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_folder = PersonaFolder(
                    name=name,
                    parent_id=parent_id,
                    description=description,
                    sort_order=sort_order,
                )
                session.add(new_folder)
                await session.flush()
                await session.refresh(new_folder)
                return new_folder

    async def get_persona_folder_by_id(self, folder_id: str) -> PersonaFolder | None:
        """Get a persona folder by its folder_id."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(PersonaFolder).where(PersonaFolder.folder_id == folder_id)
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_persona_folders(
        self, parent_id: str | None = None
    ) -> list[PersonaFolder]:
        """Get all persona folders, optionally filtered by parent_id.

        Args:
            parent_id: If None, returns root folders only. If specified, returns
                       children of that folder.
        """
        async with self.get_db() as session:
            session: AsyncSession
            if parent_id is None:
                # Get root folders (parent_id is NULL)
                query = (
                    select(PersonaFolder)
                    .where(col(PersonaFolder.parent_id).is_(None))
                    .order_by(col(PersonaFolder.sort_order), col(PersonaFolder.name))
                )
            else:
                query = (
                    select(PersonaFolder)
                    .where(PersonaFolder.parent_id == parent_id)
                    .order_by(col(PersonaFolder.sort_order), col(PersonaFolder.name))
                )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_all_persona_folders(self) -> list[PersonaFolder]:
        """Get all persona folders."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(PersonaFolder).order_by(
                col(PersonaFolder.sort_order), col(PersonaFolder.name)
            )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def update_persona_folder(
        self,
        folder_id: str,
        name: str | None = None,
        parent_id: T.Any = NOT_GIVEN,
        description: T.Any = NOT_GIVEN,
        sort_order: int | None = None,
    ) -> PersonaFolder | None:
        """Update a persona folder."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                query = update(PersonaFolder).where(
                    col(PersonaFolder.folder_id) == folder_id
                )
                values: dict[str, T.Any] = {}
                if name is not None:
                    values["name"] = name
                if parent_id is not NOT_GIVEN:
                    if parent_id is not None:
                        parents = dict((await session.execute(
                            select(col(PersonaFolder.folder_id), col(PersonaFolder.parent_id))
                        )).all())
                        ancestor = parent_id
                        visited = {folder_id}
                        while ancestor is not None:
                            if ancestor in visited:
                                raise ValueError("Persona folder cycle")
                            if ancestor not in parents:
                                raise ValueError("Parent folder does not exist")
                            visited.add(ancestor)
                            ancestor = parents[ancestor]
                    values["parent_id"] = parent_id
                if description is not NOT_GIVEN:
                    values["description"] = description
                if sort_order is not None:
                    values["sort_order"] = sort_order
                if not values:
                    return None
                query = query.values(**values)
                await session.execute(query)
        return await self.get_persona_folder_by_id(folder_id)

    async def delete_persona_folder(self, folder_id: str) -> None:
        """Delete a folder, moving its direct personas and child folders to root.

        Descendant folders retain their contents and internal hierarchy.

        Args:
            folder_id: ID of the folder to delete.
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                # Move personas to root directory
                await session.execute(
                    update(Persona)
                    .where(col(Persona.folder_id) == folder_id)
                    .values(folder_id=None)
                )
                # Preserve child subtrees by moving them to the root directory.
                await session.execute(
                    update(PersonaFolder)
                    .where(col(PersonaFolder.parent_id) == folder_id)
                    .values(parent_id=None)
                )
                # Delete the folder
                await session.execute(
                    delete(PersonaFolder).where(
                        col(PersonaFolder.folder_id) == folder_id
                    ),
                )

    async def move_persona_to_folder(
        self, persona_id: str, folder_id: str | None
    ) -> Persona | None:
        """Move a persona to a folder (or root if folder_id is None)."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    update(Persona)
                    .where(col(Persona.persona_id) == persona_id)
                    .values(folder_id=folder_id)
                )
        return await self.get_persona_by_id(persona_id)

    async def get_personas_by_folder(
        self, folder_id: str | None = None
    ) -> list[Persona]:
        """Get all personas in a specific folder.

        Args:
            folder_id: If None, returns personas in root directory.
        """
        async with self.get_db() as session:
            session: AsyncSession
            if folder_id is None:
                query = (
                    select(Persona)
                    .where(col(Persona.folder_id).is_(None))
                    .order_by(col(Persona.sort_order), col(Persona.persona_id))
                )
            else:
                query = (
                    select(Persona)
                    .where(Persona.folder_id == folder_id)
                    .order_by(col(Persona.sort_order), col(Persona.persona_id))
                )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def batch_update_sort_order(
        self,
        items: list[dict],
    ) -> None:
        """Batch update sort_order for personas and/or folders.

        Args:
            items: List of dicts with keys:
                - id: The persona_id or folder_id
                - type: Either "persona" or "folder"
                - sort_order: The new sort_order value
        """
        if not items:
            return

        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                for item in items:
                    item_id = item.get("id")
                    item_type = item.get("type")
                    sort_order = item.get("sort_order")

                    if item_id is None or item_type is None or sort_order is None:
                        continue

                    if item_type == "persona":
                        await session.execute(
                            update(Persona)
                            .where(col(Persona.persona_id) == item_id)
                            .values(sort_order=sort_order)
                        )
                    elif item_type == "folder":
                        await session.execute(
                            update(PersonaFolder)
                            .where(col(PersonaFolder.folder_id) == item_id)
                            .values(sort_order=sort_order)
                        )

    async def insert_preference_or_update(self, scope, scope_id, key, value):
        """Insert a new preference record or update if it exists."""
        if not self.inited:
            async with self.get_db():
                pass

        async def _write(session: AsyncSession) -> Preference:
            query = select(Preference).where(
                Preference.scope == scope,
                Preference.scope_id == scope_id,
                Preference.key == key,
            )
            result = await session.execute(query)
            existing_preference = result.scalar_one_or_none()
            if existing_preference:
                existing_preference.value = value
                return existing_preference
            new_preference = Preference(
                scope=scope,
                scope_id=scope_id,
                key=key,
                value=value,
            )
            session.add(new_preference)
            return new_preference

        return await run_idempotent_tx(
            self.AsyncSessionLocal,
            _write,
            op_tag="insert_preference_or_update",
            budget_s=2.0,
            max_attempts=5,
            base_delay_s=0.005,
        )

    async def get_preference(self, scope, scope_id, key):
        """Get a preference by key."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Preference).where(
                Preference.scope == scope,
                Preference.scope_id == scope_id,
                Preference.key == key,
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    def get_preference_sync(
        self,
        scope: str,
        scope_id: str,
        key: str,
    ) -> dict | None:
        """Synchronous point query for a single preference value.

        Uses a dedicated stdlib sqlite3 connection instead of the async
        SQLAlchemy pool, so deprecated synchronous SharedPreferences APIs never
        wait on (or deadlock against) the event-loop-owned pool. The database
        runs in WAL mode, so this short index lookup can read concurrently with
        the async writer.

        Args:
            scope: Preference scope.
            scope_id: Identifier within the preference scope.
            key: Preference key.

        Returns:
            The stored value dict (e.g. ``{"val": ...}``), or None if missing.
        """
        conn = sqlite3.connect(Path(self.db_path), timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            row = conn.execute(
                "SELECT value FROM preferences "
                "WHERE scope = ? AND scope_id = ? AND key = ?",
                (scope, scope_id, key),
            ).fetchone()
            if row is None:
                return None
            value = row[0]
            return (
                json.loads(value)
                if isinstance(value, (str, bytes, bytearray))
                else value
            )
        finally:
            conn.close()

    def get_preferences_sync(
        self,
        scope: str,
        scope_id: str | None = None,
        key: str | None = None,
    ) -> list[Preference]:
        """Synchronously query preferences within a scope.

        This compatibility path uses a dedicated sqlite3 connection instead of
        the async SQLAlchemy pool. It only loads the range explicitly requested
        by the deprecated synchronous API and is never called during startup.

        Args:
            scope: Preference scope to query.
            scope_id: Optional identifier within the scope.
            key: Optional preference key.

        Returns:
            Preferences matching the supplied filters.
        """
        query = "SELECT scope, scope_id, key, value FROM preferences WHERE scope = ?"
        params: list[str] = [scope]
        if scope_id is not None:
            query += " AND scope_id = ?"
            params.append(scope_id)
        if key is not None:
            query += " AND key = ?"
            params.append(key)

        conn = sqlite3.connect(Path(self.db_path), timeout=30)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            rows = conn.execute(query, params).fetchall()
            preferences = []
            for row_scope, row_scope_id, row_key, row_value in rows:
                value = (
                    json.loads(row_value)
                    if isinstance(row_value, (str, bytes, bytearray))
                    else row_value
                )
                preferences.append(
                    Preference(
                        scope=row_scope,
                        scope_id=row_scope_id,
                        key=row_key,
                        value=value,
                    )
                )
            return preferences
        finally:
            conn.close()

    async def get_preferences(self, scope=None, scope_id=None, key=None):
        """Get preferences, optionally filtered by scope, scope ID, or key."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(Preference)
            if scope is not None:
                query = query.where(Preference.scope == scope)
            if scope_id is not None:
                query = query.where(Preference.scope_id == scope_id)
            if key is not None:
                query = query.where(Preference.key == key)
            result = await session.execute(query)
            return result.scalars().all()

    async def remove_preference(self, scope, scope_id, key) -> None:
        """Remove a preference by scope ID and key."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(Preference).where(
                        col(Preference.scope) == scope,
                        col(Preference.scope_id) == scope_id,
                        col(Preference.key) == key,
                    ),
                )
            await session.commit()

    async def clear_preferences(self, scope, scope_id) -> None:
        """Clear all preferences for a specific scope ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(Preference).where(
                        col(Preference.scope) == scope,
                        col(Preference.scope_id) == scope_id,
                    ),
                )
            await session.commit()

    # ====
    # Command Configuration & Conflict Tracking
    # ====

    async def _run_in_tx(
        self,
        fn: Callable[[AsyncSession], Awaitable[TxResult]],
    ) -> TxResult:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                return await fn(session)

    @staticmethod
    def _apply_updates(model, **updates) -> None:
        for field, value in updates.items():
            if value is not None:
                setattr(model, field, value)

    @staticmethod
    def _new_command_config(
        handler_full_name: str,
        plugin_name: str,
        module_path: str,
        original_command: str,
        *,
        resolved_command: str | None = None,
        enabled: bool | None = None,
        keep_original_alias: bool | None = None,
        conflict_key: str | None = None,
        resolution_strategy: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_managed: bool | None = None,
    ) -> CommandConfig:
        return CommandConfig(
            handler_full_name=handler_full_name,
            plugin_name=plugin_name,
            module_path=module_path,
            original_command=original_command,
            resolved_command=resolved_command,
            enabled=True if enabled is None else enabled,
            keep_original_alias=False
            if keep_original_alias is None
            else keep_original_alias,
            conflict_key=conflict_key or original_command,
            resolution_strategy=resolution_strategy,
            note=note,
            extra_data=extra_data,
            auto_managed=bool(auto_managed),
        )

    @staticmethod
    def _new_command_conflict(
        conflict_key: str,
        handler_full_name: str,
        plugin_name: str,
        *,
        status: str | None = None,
        resolution: str | None = None,
        resolved_command: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_generated: bool | None = None,
    ) -> CommandConflict:
        return CommandConflict(
            conflict_key=conflict_key,
            handler_full_name=handler_full_name,
            plugin_name=plugin_name,
            status=status or "pending",
            resolution=resolution,
            resolved_command=resolved_command,
            note=note,
            extra_data=extra_data,
            auto_generated=bool(auto_generated),
        )

    async def get_command_configs(self) -> list[CommandConfig]:
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(select(CommandConfig))
            return list(result.scalars().all())

    async def get_command_config(
        self,
        handler_full_name: str,
    ) -> CommandConfig | None:
        async with self.get_db() as session:
            session: AsyncSession
            return await session.get(CommandConfig, handler_full_name)

    async def upsert_command_config(
        self,
        handler_full_name: str,
        plugin_name: str,
        module_path: str,
        original_command: str,
        *,
        resolved_command: str | None = None,
        enabled: bool | None = None,
        keep_original_alias: bool | None = None,
        conflict_key: str | None = None,
        resolution_strategy: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_managed: bool | None = None,
    ) -> CommandConfig:
        async def _op(session: AsyncSession) -> CommandConfig:
            config = await session.get(CommandConfig, handler_full_name)
            if not config:
                config = self._new_command_config(
                    handler_full_name,
                    plugin_name,
                    module_path,
                    original_command,
                    resolved_command=resolved_command,
                    enabled=enabled,
                    keep_original_alias=keep_original_alias,
                    conflict_key=conflict_key,
                    resolution_strategy=resolution_strategy,
                    note=note,
                    extra_data=extra_data,
                    auto_managed=auto_managed,
                )
                session.add(config)
            else:
                self._apply_updates(
                    config,
                    plugin_name=plugin_name,
                    module_path=module_path,
                    original_command=original_command,
                    resolved_command=resolved_command,
                    enabled=enabled,
                    keep_original_alias=keep_original_alias,
                    conflict_key=conflict_key,
                    resolution_strategy=resolution_strategy,
                    note=note,
                    extra_data=extra_data,
                    auto_managed=auto_managed,
                )
            await session.flush()
            await session.refresh(config)
            return config

        return await self._run_in_tx(_op)

    async def delete_command_config(self, handler_full_name: str) -> None:
        await self.delete_command_configs([handler_full_name])

    async def delete_command_configs(self, handler_full_names: list[str]) -> None:
        if not handler_full_names:
            return

        async def _op(session: AsyncSession) -> None:
            await session.execute(
                delete(CommandConfig).where(
                    col(CommandConfig.handler_full_name).in_(handler_full_names),
                ),
            )

        await self._run_in_tx(_op)

    async def list_command_conflicts(
        self,
        status: str | None = None,
    ) -> list[CommandConflict]:
        async with self.get_db() as session:
            session: AsyncSession
            query = select(CommandConflict)
            if status:
                query = query.where(CommandConflict.status == status)
            result = await session.execute(query)
            return list(result.scalars().all())

    async def upsert_command_conflict(
        self,
        conflict_key: str,
        handler_full_name: str,
        plugin_name: str,
        *,
        status: str | None = None,
        resolution: str | None = None,
        resolved_command: str | None = None,
        note: str | None = None,
        extra_data: dict | None = None,
        auto_generated: bool | None = None,
    ) -> CommandConflict:
        async def _op(session: AsyncSession) -> CommandConflict:
            result = await session.execute(
                select(CommandConflict).where(
                    CommandConflict.conflict_key == conflict_key,
                    CommandConflict.handler_full_name == handler_full_name,
                ),
            )
            record = result.scalar_one_or_none()
            if not record:
                record = self._new_command_conflict(
                    conflict_key,
                    handler_full_name,
                    plugin_name,
                    status=status,
                    resolution=resolution,
                    resolved_command=resolved_command,
                    note=note,
                    extra_data=extra_data,
                    auto_generated=auto_generated,
                )
                session.add(record)
            else:
                self._apply_updates(
                    record,
                    plugin_name=plugin_name,
                    status=status,
                    resolution=resolution,
                    resolved_command=resolved_command,
                    note=note,
                    extra_data=extra_data,
                    auto_generated=auto_generated,
                )
            await session.flush()
            await session.refresh(record)
            return record

        return await self._run_in_tx(_op)

    async def delete_command_conflicts(self, ids: list[int]) -> None:
        if not ids:
            return

        async def _op(session: AsyncSession) -> None:
            await session.execute(
                delete(CommandConflict).where(col(CommandConflict.id).in_(ids)),
            )

        await self._run_in_tx(_op)

    # ====
    # Deprecated Methods
    # ====

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    def get_base_stats(self, offset_sec=86400):
        """Get base statistics within the specified offset in seconds."""

        async def _inner():
            async with self.get_db() as session:
                session: AsyncSession
                now = datetime.now()
                start_time = now - timedelta(seconds=offset_sec)
                result = await session.execute(
                    select(PlatformStat).where(PlatformStat.timestamp >= start_time),
                )
                all_datas = result.scalars().all()
                deprecated_stats = DeprecatedStats()
                for data in all_datas:
                    deprecated_stats.platform.append(
                        DeprecatedPlatformStat(
                            name=data.platform_id,
                            count=data.count,
                            timestamp=int(data.timestamp.timestamp()),
                        ),
                    )
                return deprecated_stats

        result = None

        def runner() -> None:
            nonlocal result
            result = asyncio.run(_inner())

        t = threading.Thread(target=runner)
        t.start()
        t.join()
        return result

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    def get_total_message_count(self):
        """Get the total message count from platform statistics."""

        async def _inner():
            async with self.get_db() as session:
                session: AsyncSession
                result = await session.execute(
                    select(func.sum(PlatformStat.count)).select_from(PlatformStat),
                )
                total_count = result.scalar_one_or_none()
                return total_count if total_count is not None else 0

        result = None

        def runner() -> None:
            nonlocal result
            result = asyncio.run(_inner())

        t = threading.Thread(target=runner)
        t.start()
        t.join()
        return result

    @deprecated(version="4.0.0", reason="Use get_platform_stats instead")
    def get_grouped_base_stats(self, offset_sec=86400):
        # group by platform_id
        async def _inner():
            async with self.get_db() as session:
                session: AsyncSession
                now = datetime.now()
                start_time = now - timedelta(seconds=offset_sec)
                result = await session.execute(
                    select(PlatformStat.platform_id, func.sum(PlatformStat.count))
                    .where(PlatformStat.timestamp >= start_time)
                    .group_by(PlatformStat.platform_id),
                )
                grouped_stats = result.all()
                deprecated_stats = DeprecatedStats()
                for platform_id, count in grouped_stats:
                    deprecated_stats.platform.append(
                        DeprecatedPlatformStat(
                            name=platform_id,
                            count=count,
                            timestamp=int(start_time.timestamp()),
                        ),
                    )
                return deprecated_stats

        result = None

        def runner() -> None:
            nonlocal result
            result = asyncio.run(_inner())

        t = threading.Thread(target=runner)
        t.start()
        t.join()
        return result

    # ====
    # Platform Session Management
    # ====

    async def create_platform_session(
        self,
        creator: str,
        platform_id: str = "webchat",
        session_id: str | None = None,
        display_name: str | None = None,
        is_group: int = 0,
    ) -> PlatformSession:
        """Create a new Platform session."""
        kwargs = {}
        if session_id:
            kwargs["session_id"] = session_id

        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                new_session = PlatformSession(
                    creator=creator,
                    platform_id=platform_id,
                    display_name=display_name,
                    is_group=is_group,
                    **kwargs,
                )
                session.add(new_session)
                await session.flush()
                await session.refresh(new_session)
                return new_session

    async def get_platform_session_by_id(
        self, session_id: str
    ) -> PlatformSession | None:
        """Get a Platform session by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            query = select(PlatformSession).where(
                PlatformSession.session_id == session_id,
            )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_platform_sessions_by_ids(
        self, session_ids: list[str]
    ) -> list[PlatformSession]:
        """Get platform sessions by IDs."""
        if not session_ids:
            return []

        async with self.get_db() as session:
            session: AsyncSession
            query = select(PlatformSession).where(
                col(PlatformSession.session_id).in_(session_ids)
            )
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_platform_sessions_by_creator(
        self,
        creator: str,
        platform_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> list[dict]:
        """Get all Platform sessions for a specific creator (username) and optionally platform.

        Returns a list of dicts containing session info and project info (if session belongs to a project).
        """
        (
            sessions_with_projects,
            _,
        ) = await self.get_platform_sessions_by_creator_paginated(
            creator=creator,
            platform_id=platform_id,
            page=page,
            page_size=page_size,
            exclude_project_sessions=False,
        )
        return sessions_with_projects

    @staticmethod
    def _build_platform_sessions_query(
        creator: str,
        platform_id: str | None = None,
        exclude_project_sessions: bool = False,
    ):
        query = (
            select(
                PlatformSession,
                col(ChatUIProject.project_id),
                col(ChatUIProject.title).label("project_title"),
                col(ChatUIProject.emoji).label("project_emoji"),
            )
            .outerjoin(
                SessionProjectRelation,
                col(PlatformSession.session_id)
                == col(SessionProjectRelation.session_id),
            )
            .outerjoin(
                ChatUIProject,
                col(SessionProjectRelation.project_id) == col(ChatUIProject.project_id),
            )
            .where(col(PlatformSession.creator) == creator)
        )

        if platform_id:
            query = query.where(PlatformSession.platform_id == platform_id)
        if exclude_project_sessions:
            query = query.where(col(ChatUIProject.project_id).is_(None))

        return query

    @staticmethod
    def _rows_to_session_dicts(rows: T.Sequence[Row[tuple]]) -> list[dict]:
        sessions_with_projects = []
        for row in rows:
            platform_session = row[0]
            project_id = row[1]
            project_title = row[2]
            project_emoji = row[3]

            session_dict = {
                "session": platform_session,
                "project_id": project_id,
                "project_title": project_title,
                "project_emoji": project_emoji,
            }
            sessions_with_projects.append(session_dict)

        return sessions_with_projects

    async def get_platform_sessions_by_creator_paginated(
        self,
        creator: str,
        platform_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
        exclude_project_sessions: bool = False,
    ) -> tuple[list[dict], int]:
        """Get paginated Platform sessions for a creator with total count."""
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size

            base_query = self._build_platform_sessions_query(
                creator=creator,
                platform_id=platform_id,
                exclude_project_sessions=exclude_project_sessions,
            )

            total_result = await session.execute(
                select(func.count()).select_from(base_query.subquery())
            )
            total = int(total_result.scalar_one() or 0)

            result_query = (
                base_query.order_by(
                    desc(PlatformSession.updated_at), desc(PlatformSession.session_id)
                )
                .offset(offset)
                .limit(page_size)
            )
            result = await session.execute(result_query)

            sessions_with_projects = self._rows_to_session_dicts(result.all())
            return sessions_with_projects, total

    async def update_platform_session(
        self,
        session_id: str,
        display_name: str | None = None,
    ) -> None:
        """Update a Platform session's updated_at timestamp and optionally display_name."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                values: dict[str, T.Any] = {"updated_at": datetime.now(timezone.utc)}
                if display_name is not None:
                    values["display_name"] = display_name

                await session.execute(
                    update(PlatformSession)
                    .where(col(PlatformSession.session_id) == session_id)
                    .values(**values),
                )

    async def delete_platform_session(self, session_id: str) -> None:
        """Delete a Platform session by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(PlatformSession).where(
                        col(PlatformSession.session_id) == session_id,
                    ),
                )

    # ====
    # UMO Alias Management
    # ====

    async def upsert_umo_alias(
        self,
        umo: str,
        creator_sender_id: str,
        auto_name: str | None,
        user_alias: str | None,
    ) -> UmoAlias:
        """Create or replace user-controlled alias metadata for a UMO.

        Args:
            umo: Unified message origin to name.
            creator_sender_id: Sender responsible for the manual alias update.
            auto_name: Latest name discovered from platform metadata.
            user_alias: User-controlled display alias.

        Returns:
            Persisted UMO alias record.
        """
        now = datetime.now(timezone.utc)
        statement = sqlite_insert(UmoAlias).values(
            umo=umo,
            creator_sender_id=creator_sender_id,
            auto_name=auto_name,
            user_alias=user_alias,
            created_at=now,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[UmoAlias.umo],
            set_={
                "creator_sender_id": statement.excluded.creator_sender_id,
                "auto_name": statement.excluded.auto_name,
                "user_alias": statement.excluded.user_alias,
                "updated_at": now,
            },
        )
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(statement)
                result = await session.execute(
                    select(UmoAlias).where(col(UmoAlias.umo) == umo)
                )
                return result.scalar_one()

    async def upsert_umo_auto_name(
        self,
        umo: str,
        creator_sender_id: str,
        auto_name: str,
    ) -> None:
        """Persist an automatic UMO name without changing its manual alias.

        Args:
            umo: Unified message origin to name.
            creator_sender_id: Sender that first caused the UMO to be recorded.
            auto_name: Name discovered from the inbound platform message.
        """
        now = datetime.now(timezone.utc)
        statement = sqlite_insert(UmoAlias).values(
            umo=umo,
            creator_sender_id=creator_sender_id,
            auto_name=auto_name,
            user_alias=None,
            created_at=now,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[UmoAlias.umo],
            set_={
                "auto_name": statement.excluded.auto_name,
                "updated_at": now,
            },
            where=col(UmoAlias.auto_name).is_distinct_from(
                statement.excluded.auto_name
            ),
        )
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(statement)

    async def get_umo_alias(self, umo: str) -> UmoAlias | None:
        """Get alias metadata for one UMO."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(UmoAlias).where(col(UmoAlias.umo) == umo)
            )
            return result.scalar_one_or_none()

    async def get_umo_aliases(self, umos: list[str] | None = None) -> list[UmoAlias]:
        """Get alias metadata, optionally restricted to a UMO list."""
        if umos is not None and not umos:
            return []

        async with self.get_db() as session:
            session: AsyncSession
            query = select(UmoAlias)
            if umos is not None:
                query = query.where(col(UmoAlias.umo).in_(umos))
            result = await session.execute(query)
            return list(result.scalars().all())

    # ====
    # UMO Sender Management
    # ====

    async def upsert_umo_sender(
        self, umo: str, sender_id: str, sender_name: str
    ) -> None:
        """Insert a sender or update a changed, nonempty name.

        Args:
            umo: Unified message origin containing the sender.
            sender_id: Sender identifier reported by the platform.
            sender_name: Latest display name, or an empty string if unavailable.
        """
        if not sender_id:
            return
        now = datetime.now(timezone.utc)
        statement = sqlite_insert(UmoSender).values(
            umo=umo,
            sender_id=sender_id,
            sender_name=sender_name,
            created_at=now,
            updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            index_elements=[UmoSender.umo, UmoSender.sender_id],
            set_={"sender_name": statement.excluded.sender_name, "updated_at": now},
            where=(statement.excluded.sender_name != "")
            & col(UmoSender.sender_name).is_distinct_from(
                statement.excluded.sender_name
            ),
        )
        async with self.get_db() as session:
            async with session.begin():
                await session.execute(statement)

    async def get_umo_senders(
        self,
        search: str = "",
        limit: int = 50,
        sender_ids: list[str] | None = None,
        offset: int = 0,
    ) -> list[tuple[UmoSender, UmoAlias | None]]:
        """Search sender metadata joined to session aliases.

        Args:
            search: Literal substring matched against sender and session metadata.
            limit: Maximum number of results to return.
            sender_ids: Resolve the latest record per exact sender ID when provided.
            offset: Number of deduplicated results to skip.

        Returns:
            The latest matching sender and optional alias per platform and sender
            ID, most recently updated first. Exact ID resolution returns one
            record per ID instead.
        """
        query = select(UmoSender, UmoAlias).outerjoin(
            UmoAlias, col(UmoSender.umo) == col(UmoAlias.umo)
        )
        if sender_ids is not None:
            if not sender_ids:
                return []
            query = query.where(col(UmoSender.sender_id).in_(sender_ids))
        if search:
            query = query.where(
                or_(
                    *(
                        column.icontains(search, autoescape=True)
                        for column in (
                            col(UmoSender.sender_id),
                            col(UmoSender.sender_name),
                            col(UmoSender.umo),
                            col(UmoAlias.auto_name),
                            col(UmoAlias.user_alias),
                        )
                    )
                )
            )
        # Derive the instance ID from UMO; deduplicate before limiting results.
        platform_id = func.substr(
            UmoSender.umo, 1, func.instr(col(UmoSender.umo) + ":", ":") - 1
        )
        ranked = query.with_only_columns(
            col(UmoSender.id),
            func.row_number()
            .over(
                partition_by=(
                    [UmoSender.sender_id]
                    if sender_ids is not None
                    else [platform_id, UmoSender.sender_id]
                ),
                order_by=(col(UmoSender.updated_at).desc(), col(UmoSender.id).desc()),
            )
            .label("rank"),
        ).subquery()
        query = query.where(
            col(UmoSender.id).in_(select(ranked.c.id).where(ranked.c.rank == 1))
        )
        query = (
            query.order_by(col(UmoSender.updated_at).desc(), col(UmoSender.id).desc())
            .offset(offset)
            .limit(limit)
        )
        async with self.get_db() as session:
            result = await session.execute(query)
            return [(sender, alias) for sender, alias in result.all()]

    # ====
    # ChatUI Project Management
    # ====

    async def create_chatui_project(
        self,
        creator: str,
        title: str,
        emoji: str | None = "📁",
        description: str | None = None,
        workspace_type: str = "session",
        workspace_path: str | None = None,
    ) -> ChatUIProject:
        """Create a new ChatUI project."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                project = ChatUIProject(
                    creator=creator,
                    title=title,
                    emoji=emoji,
                    description=description,
                    workspace_type=workspace_type,
                    workspace_path=workspace_path,
                )
                session.add(project)
                await session.flush()
                await session.refresh(project)
                return project

    async def get_chatui_project_by_id(self, project_id: str) -> ChatUIProject | None:
        """Get a ChatUI project by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(ChatUIProject).where(
                    col(ChatUIProject.project_id) == project_id,
                ),
            )
            return result.scalar_one_or_none()

    async def get_chatui_projects_by_creator(
        self,
        creator: str,
        page: int = 1,
        page_size: int = 100,
    ) -> list[ChatUIProject]:
        """Get all ChatUI projects for a specific creator."""
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            result = await session.execute(
                select(ChatUIProject)
                .where(col(ChatUIProject.creator) == creator)
                .order_by(desc(ChatUIProject.updated_at))
                .limit(page_size)
                .offset(offset),
            )
            return list(result.scalars().all())

    async def update_chatui_project(
        self,
        project_id: str,
        title: str | None = None,
        emoji: str | None = None,
        description: str | None = None,
        workspace_type: str | None = None,
        workspace_path: str | None = None,
    ) -> None:
        """Update a ChatUI project."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                values: dict[str, T.Any] = {"updated_at": datetime.now(timezone.utc)}
                if title is not None:
                    values["title"] = title
                if emoji is not None:
                    values["emoji"] = emoji
                if description is not None:
                    values["description"] = description
                if workspace_type is not None:
                    values["workspace_type"] = workspace_type
                    values["workspace_path"] = workspace_path

                await session.execute(
                    update(ChatUIProject)
                    .where(col(ChatUIProject.project_id) == project_id)
                    .values(**values),
                )

    async def delete_chatui_project(self, project_id: str) -> None:
        """Delete a ChatUI project by its ID."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                # First remove all session relations
                await session.execute(
                    delete(SessionProjectRelation).where(
                        col(SessionProjectRelation.project_id) == project_id,
                    ),
                )
                # Then delete the project
                await session.execute(
                    delete(ChatUIProject).where(
                        col(ChatUIProject.project_id) == project_id,
                    ),
                )

    async def add_session_to_project(
        self,
        session_id: str,
        project_id: str,
    ) -> SessionProjectRelation:
        """Add a session to a project."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                # First remove existing relation if any
                await session.execute(
                    delete(SessionProjectRelation).where(
                        col(SessionProjectRelation.session_id) == session_id,
                    ),
                )
                # Then create new relation
                relation = SessionProjectRelation(
                    session_id=session_id,
                    project_id=project_id,
                )
                session.add(relation)
                await session.flush()
                await session.refresh(relation)
                return relation

    async def remove_session_from_project(self, session_id: str) -> None:
        """Remove a session from its project."""
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(SessionProjectRelation).where(
                        col(SessionProjectRelation.session_id) == session_id,
                    ),
                )

    async def get_project_sessions(
        self,
        project_id: str,
        page: int = 1,
        page_size: int = 100,
    ) -> list[PlatformSession]:
        """Get all sessions in a project."""
        async with self.get_db() as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            result = await session.execute(
                select(PlatformSession)
                .join(
                    SessionProjectRelation,
                    col(PlatformSession.session_id)
                    == col(SessionProjectRelation.session_id),
                )
                .where(col(SessionProjectRelation.project_id) == project_id)
                .order_by(desc(PlatformSession.updated_at))
                .limit(page_size)
                .offset(offset),
            )
            return list(result.scalars().all())

    async def get_project_by_session(
        self, session_id: str, creator: str
    ) -> ChatUIProject | None:
        """Get the project that a session belongs to."""
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(ChatUIProject)
                .join(
                    SessionProjectRelation,
                    col(ChatUIProject.project_id)
                    == col(SessionProjectRelation.project_id),
                )
                .where(
                    col(SessionProjectRelation.session_id) == session_id,
                    col(ChatUIProject.creator) == creator,
                ),
            )
            return result.scalar_one_or_none()

    # ====
    # Cron Job Management
    # ====

    async def create_cron_job(
        self,
        name: str,
        job_type: str,
        cron_expression: str | None,
        *,
        timezone: str | None = None,
        payload: dict | None = None,
        description: str | None = None,
        enabled: bool = True,
        persistent: bool = True,
        run_once: bool = False,
        status: str | None = None,
        job_id: str | None = None,
    ) -> CronJob:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                job = CronJob(
                    name=name,
                    job_type=job_type,
                    cron_expression=cron_expression,
                    timezone=timezone,
                    payload=payload or {},
                    description=description,
                    enabled=enabled,
                    persistent=persistent,
                    run_once=run_once,
                    status=status or "scheduled",
                )
                if job_id:
                    job.job_id = job_id
                session.add(job)
                await session.flush()
                await session.refresh(job)
                return job

    async def update_cron_job(
        self,
        job_id: str,
        *,
        name: str | None | object = CRON_FIELD_NOT_SET,
        cron_expression: str | None | object = CRON_FIELD_NOT_SET,
        timezone: str | None | object = CRON_FIELD_NOT_SET,
        payload: dict | None | object = CRON_FIELD_NOT_SET,
        description: str | None | object = CRON_FIELD_NOT_SET,
        enabled: bool | None | object = CRON_FIELD_NOT_SET,
        persistent: bool | None | object = CRON_FIELD_NOT_SET,
        run_once: bool | None | object = CRON_FIELD_NOT_SET,
        status: str | None | object = CRON_FIELD_NOT_SET,
        next_run_time: datetime | None | object = CRON_FIELD_NOT_SET,
        last_run_at: datetime | None | object = CRON_FIELD_NOT_SET,
        last_error: str | None | object = CRON_FIELD_NOT_SET,
    ) -> CronJob | None:
        if not self.inited:
            async with self.get_db():
                pass
        updates: dict = {}
        for key, val in {
            "name": name,
            "cron_expression": cron_expression,
            "timezone": timezone,
            "payload": payload,
            "description": description,
            "enabled": enabled,
            "persistent": persistent,
            "run_once": run_once,
            "status": status,
            "next_run_time": next_run_time,
            "last_run_at": last_run_at,
            "last_error": last_error,
        }.items():
            if val is CRON_FIELD_NOT_SET:
                continue
            updates[key] = val

        async def _write(session: AsyncSession) -> CronJob | None:
            stmt = (
                update(CronJob)
                .where(col(CronJob.job_id) == job_id)
                .values(**updates)
                .execution_options(synchronize_session="fetch")
            )
            await session.execute(stmt)
            result = await session.execute(
                select(CronJob).where(col(CronJob.job_id) == job_id)
            )
            return result.scalar_one_or_none()

        return await run_idempotent_tx(
            self.AsyncSessionLocal,
            _write,
            op_tag="update_cron_job",
            budget_s=2.0,
            max_attempts=5,
            begin_mode="write_first",
        )

    async def delete_cron_job(self, job_id: str) -> None:
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(CronJob).where(col(CronJob.job_id) == job_id)
                )

    async def get_cron_job(self, job_id: str) -> CronJob | None:
        async with self.get_db() as session:
            session: AsyncSession
            result = await session.execute(
                select(CronJob).where(col(CronJob.job_id) == job_id)
            )
            return result.scalar_one_or_none()

    async def list_cron_jobs(self, job_type: str | None = None) -> list[CronJob]:
        async with self.get_db() as session:
            session: AsyncSession
            query = select(CronJob)
            if job_type:
                query = query.where(col(CronJob.job_type) == job_type)
            query = query.order_by(desc(CronJob.created_at))
            result = await session.execute(query)
            return list(result.scalars().all())
