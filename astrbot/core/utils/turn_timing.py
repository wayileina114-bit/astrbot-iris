"""Unified, bounded, non-blocking turn timing and correlation contract.

This module provides a lightweight in-memory carrier for cross-task latency
attribution and sanitized failure diagnostics. It has zero database or network
dependencies and never writes to SQLite or blocks the event loop.

Wall clock timestamps (`time.time`) are recorded only for cross-log alignment.
All in-process durations use `time.monotonic_ns()`. Unentered stages remain
`None` / `"unentered"` and are never coerced to `0`.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any

TURN_TIMING_EVENT_EXTRA_KEY = "_turn_timing_ctx"
TURN_TIMING_ID_EXTRA_KEY = "_companion_timing_id"

MAX_SPANS_PER_TURN = 64
MAX_ATTEMPTS_PER_TURN = 32
MAX_MERGED_INPUTS = 64
MAX_ERRORS_PER_TURN = 16
MAX_LAG_SAMPLES = 32
MAX_SQL_OPS = 32
MAX_COUNTERS = 64
MAX_OP_TAG_LEN = 64
MAX_ERROR_CHAIN_DEPTH = 6
MAX_LOCK_CONTENTION_LOG = 128
MAX_HISTORY_REPLAY_CALLS = 16
MAX_UNKNOWN_TAGS = 16
DEFAULT_SLOW_THRESHOLD_MS = 3000.0

MILESTONE_NAMES: tuple[str, ...] = (
    "t_in",
    "t_admitted",
    "t_recall_begin",
    "t_recall_end",
    "t_preflight_begin",
    "t_preflight_end",
    "t_final_verify_begin",
    "t_final_verify_end",
    "t_wire",
    "t_first_content",
    "t_first_accepted",
    "t_last_accepted",
    "t_history",
    "t_feedback",
    "t_drained",
)
_MILESTONE_NAME_SET: frozenset[str] = frozenset(MILESTONE_NAMES)

DETAIL_MILESTONE_NAMES: tuple[str, ...] = (
    "t_pool_begin",
    "t_pool_ready",
    "t_connect_begin",
    "t_connect_end",
    "t_tls_begin",
    "t_tls_end",
    "t_request_sent",
    "t_headers",
    "t_first_byte",
    "t_first_event",
    "t_first_reasoning",
    "t_first_tool",
    "t_first_text",
    "t_first_sendable",
    "t_first_send",
)
_DETAIL_MILESTONE_NAME_SET: frozenset[str] = frozenset(DETAIL_MILESTONE_NAMES)

_TRANSPORT_META_BOOL_KEYS: frozenset[str] = frozenset(
    {
        "connection_reused",
        "has_proxy",
        "sampled",
        "prefix_hash_drift",
        "prefix_cache_hit",
        "wire_prefix_baseline",
    }
)
_TRANSPORT_META_FLOAT_KEYS: frozenset[str] = frozenset(
    {"pool_wait_ms", "tls_ms", "request_send_ms", "headers_wait_ms"}
)
_TRANSPORT_META_INT_KEYS: frozenset[str] = frozenset(
    {
        "sdk_max_retries",
        "stream_attempt",
        "wire_prefix_chars",
        "cached_tokens",
        "prompt_tokens",
    }
)
_TRANSPORT_META_TAG_KEYS: frozenset[str] = frozenset(
    {"http_proto", "retry_scope", "first_content_kind", "wire_prefix_hash"}
)
_VALID_RETRY_SCOPES: frozenset[str] = frozenset(
    {
        "none",
        "provider_adapter",
        "runner_media_fallback",
        "runner_empty_retry",
        "runner_provider_fallback",
        "runner_retry",
        "sdk",
    }
)
_VALID_FIRST_CONTENT_KINDS: frozenset[str] = frozenset({"reasoning", "tool", "text"})

VALID_OUTCOMES: frozenset[str] = frozenset(
    {
        "normal_silence",
        "merged",
        "cancelled",
        "unacknowledged",
        "partial_delivery",
        "full_delivery",
        "error",
        "aborted",
        "passive_listened",
        "follow_up_consumed",
        "skipped",
        "unknown",
    }
)
NORMAL_TURN_OUTCOMES: frozenset[str] = frozenset(
    {
        "full_delivery",
        "normal_silence",
        "merged",
        "passive_listened",
        "follow_up_consumed",
        "skipped",
    }
)

REFERENCE_BINDING_SEGMENTS: tuple[str, ...] = (
    "issue_batch",
    "desk_evidence",
    "adjacent_sources",
    "speech_and_tail",
)
_REFERENCE_BINDING_SEGMENT_SET: frozenset[str] = frozenset(REFERENCE_BINDING_SEGMENTS)

RERANK_FUNNEL_STAGES: tuple[str, ...] = (
    "eligible",
    "submitted",
    "schema_parsed",
    "business_valid",
    "acknowledged",
    "adopted",
    "selected",
    "in_model_context",
)
_RERANK_FUNNEL_STAGE_SET: frozenset[str] = frozenset(RERANK_FUNNEL_STAGES)

SOURCE_GRAPH_COUNTERS: tuple[str, ...] = (
    "transactions",
    "nodes",
    "ref_occurrences",
    "raw_rows_read",
    "cache_hits",
    "policy_calls",
)

HISTORY_REPLAY_PHASES: tuple[str, ...] = (
    "preflight",
    "final_verify",
    "tool_continuation",
)
_HISTORY_REPLAY_PHASE_SET: frozenset[str] = frozenset(HISTORY_REPLAY_PHASES)

_SAFE_TAG_RE = re.compile(r"[^a-zA-Z0-9_.:/\-]")


def _read_env_enabled() -> bool:
    raw = os.environ.get("IRIS_TURN_TIMING")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "off", "no"}


_ENABLED: bool = _read_env_enabled()

current_turn_timing: ContextVar[TurnTiming | None] = ContextVar(
    "current_turn_timing", default=None
)

# Bounded, in-process, zero-DB registry for active SQLite write-lock holders.
# Survives when SQLite/provider_stats itself is locked or unwritable.
_ACTIVE_WRITE_LOCK_HOLDERS: dict[str, tuple[str, str, str | None, str | None, int]] = {}
_LOCK_CONTENTION_RING: deque[dict[str, Any]] = deque(maxlen=MAX_LOCK_CONTENTION_LOG)


def register_write_lock_holder(
    op_tag: str,
    *,
    db_tag: str = "main",
    turn_id: str | None = None,
    task_name: str | None = None,
    acquired_ns: int | None = None,
    clock_ns: Callable[[], int] = time.monotonic_ns,
) -> str:
    """Register the current in-process SQLite write-lock holder.

    Args:
        op_tag: Static operation tag acquiring `BEGIN IMMEDIATE`.
        db_tag: Logical database name (e.g. `"main"`, `"soul_state"`).
        turn_id: Optional active turn correlation ID.
        task_name: Optional asyncio task name or static label.
        acquired_ns: Optional explicit monotonic timestamp in nanoseconds.
        clock_ns: Monotonic nanosecond clock callable.

    Returns:
        Opaque holder token to pass to `release_write_lock_holder`.
    """
    try:
        token = uuid.uuid4().hex[:12]
        db_key = _clean_tag(db_tag, default="main")
        op_key = _clean_tag(op_tag)
        resolved_turn = _valid_timing_id(turn_id)
        if resolved_turn is None:
            active = current_turn_timing.get()
            if active is not None:
                resolved_turn = active.turn_id
        resolved_task = _clean_tag(task_name, default="") or None if task_name else None
        stamp = clock_ns() if acquired_ns is None else int(acquired_ns)
        _ACTIVE_WRITE_LOCK_HOLDERS[db_key] = (
            token,
            op_key,
            resolved_turn,
            resolved_task,
            stamp,
        )
        return token
    except Exception:
        return ""


def release_write_lock_holder(
    token: str,
    *,
    db_tag: str = "main",
    clock_ns: Callable[[], int] = time.monotonic_ns,
) -> float | None:
    """Clear an active write-lock holder entry if it still matches `token`.

    Args:
        token: Token returned by `register_write_lock_holder`.
        db_tag: Logical database name used when registering.
        clock_ns: Monotonic nanosecond clock callable.

    Returns:
        Held duration in milliseconds when matched, or `None` otherwise.
    """
    try:
        db_key = _clean_tag(db_tag, default="main")
        entry = _ACTIVE_WRITE_LOCK_HOLDERS.get(db_key)
        if entry is None or entry[0] != token:
            return None
        _ACTIVE_WRITE_LOCK_HOLDERS.pop(db_key, None)
        return _ns_to_ms(max(0, clock_ns() - entry[4]))
    except Exception:
        return None


def snapshot_write_lock_holder(
    *,
    db_tag: str = "main",
    clock_ns: Callable[[], int] = time.monotonic_ns,
) -> dict[str, Any]:
    """Inspect the current in-process write-lock holder without blocking.

    Args:
        db_tag: Logical database name.
        clock_ns: Monotonic nanosecond clock callable.

    Returns:
        Holder metadata dict, or `{"db_tag": ..., "op_tag": "external_or_unknown", "age_ms": None}`
        when no in-process holder is currently registered.
    """
    try:
        db_key = _clean_tag(db_tag, default="main")
        entry = _ACTIVE_WRITE_LOCK_HOLDERS.get(db_key)
        if entry is None:
            return {"db_tag": db_key, "op_tag": "external_or_unknown", "age_ms": None}
        _token, op_key, turn_id, task_name, acquired_ns = entry
        return {
            "db_tag": db_key,
            "op_tag": op_key,
            "turn_id": turn_id,
            "task_name": task_name,
            "age_ms": _ns_to_ms(max(0, clock_ns() - acquired_ns)),
        }
    except Exception:
        return {"db_tag": "main", "op_tag": "external_or_unknown", "age_ms": None}


def record_lock_contention(
    exc: BaseException,
    *,
    op: str,
    db_tag: str = "main",
    wait_ms: float | None = None,
    clock_ns: Callable[[], int] = time.monotonic_ns,
) -> dict[str, Any]:
    """Record a sanitized lock-contention event into the in-memory ring buffer.

    Never writes to SQLite, never retains SQL text, bound parameters, chat
    content, URLs, credentials, or vectors.

    Args:
        exc: Raised lock/operational exception.
        op: Static operation tag identifying the blocked caller.
        db_tag: Logical database name.
        wait_ms: Optional duration spent waiting before failure.
        clock_ns: Monotonic nanosecond clock callable.

    Returns:
        The redacted contention diagnostic dictionary appended to the ring buffer.
    """
    try:
        diag = sanitize_error(exc, op=op)
        holder = snapshot_write_lock_holder(db_tag=db_tag, clock_ns=clock_ns)
        active = current_turn_timing.get()
        entry: dict[str, Any] = {
            **diag,
            "db_tag": holder["db_tag"],
            "wait_ms": round(max(0.0, float(wait_ms)), 3)
            if wait_ms is not None
            else None,
            "holder_op": holder["op_tag"],
            "holder_age_ms": holder["age_ms"],
            "holder_turn_id": holder.get("turn_id"),
            "holder_task": holder.get("task_name"),
            "turn_id": active.turn_id if active is not None else None,
            "wall_ts": round(time.time(), 3),
        }
        _LOCK_CONTENTION_RING.append(entry)
        return entry
    except Exception:
        return {}


def get_recent_lock_contentions(limit: int = 32) -> list[dict[str, Any]]:
    """Return the most recent sanitized lock-contention diagnostics.

    Args:
        limit: Maximum number of records to return.

    Returns:
        Snapshot list from oldest to newest, bounded by `limit`.
    """
    try:
        if limit <= 0:
            return []
        return list(_LOCK_CONTENTION_RING)[-limit:]
    except Exception:
        return []


def is_turn_timing_enabled() -> bool:
    """Return whether lightweight turn timing collection is enabled.

    Returns:
        True when timing collection and summary emission are active.
    """
    return _ENABLED


def set_turn_timing_enabled(enabled: bool) -> bool:
    """Toggle turn timing collection globally for this process.

    Args:
        enabled: Desired enabled state.

    Returns:
        The previous enabled state so callers can restore it cleanly.
    """
    global _ENABLED
    previous = _ENABLED
    _ENABLED = bool(enabled)
    return previous


def _clean_tag(value: str | None, *, default: str = "unknown") -> str:
    if not isinstance(value, str) or not value.strip():
        return default
    cleaned = _SAFE_TAG_RE.sub("_", value.strip())
    return cleaned[:MAX_OP_TAG_LEN] or default


def _ns_to_ms(value_ns: int | None) -> float | None:
    if value_ns is None:
        return None
    return round(value_ns / 1_000_000.0, 3)


def _nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else 0


def _span_duration_ns(start_ns: object, end_ns: object) -> int | None:
    if (
        isinstance(start_ns, bool)
        or isinstance(end_ns, bool)
        or not isinstance(start_ns, int)
        or not isinstance(end_ns, int)
    ):
        return None
    delta = end_ns - start_ns
    return delta if delta >= 0 else 0


def _is_cancellation_exc(exc: BaseException) -> bool:
    return any(
        cls.__name__ in {"CancelledError", "GeneratorExit"} for cls in type(exc).__mro__
    )


def _valid_timing_id(candidate: object) -> str | None:
    if not isinstance(candidate, str):
        return None
    value = candidate.strip()
    if not value or value == "-":
        return None
    return _SAFE_TAG_RE.sub("_", value)[:64] or None


def sanitize_error(exc: BaseException, *, op: str = "unknown") -> dict[str, Any]:
    """Extract content-free diagnostic metadata from an exception chain.

    Keeps only exception classes, SQLite error name/code when present, and a
    static operation tag. Never retains exception messages, SQL text, bound
    parameters, chat content, URLs, credentials, or vectors.

    Args:
        exc: Raised exception instance.
        op: Static operation tag identifying where the failure occurred.

    Returns:
        A compact, JSON-serializable diagnostic dictionary.
    """
    try:
        root: BaseException = exc
        seen: set[int] = set()
        sqlite_name: str | None = None
        sqlite_code: int | None = None
        orig_class: str | None = None

        for _ in range(MAX_ERROR_CHAIN_DEPTH):
            if id(root) in seen:
                break
            seen.add(id(root))

            orig = getattr(root, "orig", None)
            if isinstance(orig, BaseException):
                orig_class = orig_class or type(orig).__name__
                if sqlite_name is None:
                    name_val = getattr(orig, "sqlite_errorname", None)
                    if isinstance(name_val, str) and name_val:
                        sqlite_name = _clean_tag(name_val, default="") or None
                if sqlite_code is None:
                    code_val = getattr(orig, "sqlite_errorcode", None)
                    if isinstance(code_val, int) and not isinstance(code_val, bool):
                        sqlite_code = code_val

            if sqlite_name is None:
                name_val = getattr(root, "sqlite_errorname", None)
                if isinstance(name_val, str) and name_val:
                    sqlite_name = _clean_tag(name_val, default="") or None
            if sqlite_code is None:
                code_val = getattr(root, "sqlite_errorcode", None)
                if isinstance(code_val, int) and not isinstance(code_val, bool):
                    sqlite_code = code_val

            nxt = root.__cause__ or root.__context__
            if nxt is None or id(nxt) in seen:
                break
            root = nxt

        diag: dict[str, Any] = {
            "op": _clean_tag(op),
            "error_class": type(exc).__name__,
        }
        if type(root) is not type(exc):
            diag["root_class"] = type(root).__name__
        if orig_class and orig_class not in {
            diag["error_class"],
            diag.get("root_class"),
        }:
            diag["orig_class"] = orig_class
        if sqlite_name is not None:
            diag["sqlite_errorname"] = sqlite_name
        if sqlite_code is not None:
            diag["sqlite_errorcode"] = sqlite_code
        return diag
    except Exception:
        return {"op": _clean_tag(op), "error_class": type(exc).__name__}


def format_sanitized_error(
    exc: BaseException,
    *,
    op: str,
    turn_id: str | None = None,
    parent_turn_id: str | None = None,
) -> str:
    """Format a sanitized single-line error diagnostic for logging.

    Args:
        exc: Raised exception instance.
        op: Static operation tag.
        turn_id: Optional turn correlation identifier.
        parent_turn_id: Optional parent turn correlation identifier.

    Returns:
        Compact single-line diagnostic string free of private or SQL payloads.
    """
    info = sanitize_error(exc, op=op)
    parts = [f"op={info['op']}", f"error_class={info['error_class']}"]
    if "root_class" in info:
        parts.append(f"root_class={info['root_class']}")
    if "orig_class" in info:
        parts.append(f"orig_class={info['orig_class']}")
    if "sqlite_errorname" in info:
        parts.append(f"sqlite_errorname={info['sqlite_errorname']}")
    if "sqlite_errorcode" in info:
        parts.append(f"sqlite_errorcode={info['sqlite_errorcode']}")
    if turn_id:
        parts.append(f"turn_id={_clean_tag(turn_id, default='')}")
    if parent_turn_id:
        parts.append(f"parent_turn_id={_clean_tag(parent_turn_id, default='')}")
    return " ".join(parts)


def interval_union_ns(intervals: Sequence[tuple[int, int]]) -> int:
    """Compute the exact total covered duration of possibly overlapping intervals.

    Args:
        intervals: Sequence of `(start_ns, end_ns)` monotonic nanosecond pairs.
            Intervals with `end_ns <= start_ns` contribute zero length.

    Returns:
        Total length in nanoseconds covered by at least one interval.
    """
    valid = sorted((int(start), int(end)) for start, end in intervals if end > start)
    if not valid:
        return 0
    total = 0
    cur_start, cur_end = valid[0]
    for start, end in valid[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    total += cur_end - cur_start
    return total


def compute_critical_path(spans: Sequence[StageSpan]) -> dict[str, Any]:
    """Identify the critical path and dominant bottleneck across entered spans.

    For parallel spans sharing the same `parallel_group`, only the longest
    branch in that group lies on the critical path; sequential spans and
    group winners are ordered by start time. Unentered spans are excluded.

    Args:
        spans: Recorded stage spans for one turn.

    Returns:
        Dictionary containing `stages`, `span_ms` (`None` if nothing entered),
        and `bottleneck` (`"unentered"` if nothing entered).
    """
    completed = [
        span
        for span in spans
        if span.start_ns is not None
        and span.end_ns is not None
        and span.end_ns >= span.start_ns
    ]
    if not completed:
        return {"stages": [], "span_ms": None, "bottleneck": "unentered"}

    grouped: dict[str, list[StageSpan]] = {}
    selected: list[StageSpan] = []
    for span in completed:
        if span.parallel_group:
            grouped.setdefault(span.parallel_group, []).append(span)
        else:
            selected.append(span)

    for members in grouped.values():
        winner = max(
            members,
            key=lambda item: item.end_ns - item.start_ns,  # type: ignore[operator]
        )
        selected.append(winner)

    selected.sort(key=lambda item: (item.start_ns or 0, item.name))
    bottleneck = max(
        selected,
        key=lambda item: item.end_ns - item.start_ns,  # type: ignore[operator]
    )
    intervals = [
        (item.start_ns, item.end_ns)
        for item in selected
        if item.start_ns is not None and item.end_ns is not None
    ]
    span_ns = interval_union_ns(intervals)
    return {
        "stages": [
            {
                "name": item.name,
                "duration_ms": _ns_to_ms(
                    item.end_ns - item.start_ns  # type: ignore[operator]
                ),
                **(
                    {"parallel_group": item.parallel_group}
                    if item.parallel_group
                    else {}
                ),
            }
            for item in selected
        ],
        "span_ms": _ns_to_ms(span_ns),
        "bottleneck": bottleneck.name,
    }


def classify_outcome(
    *,
    merged: bool = False,
    follow_up_consumed: bool = False,
    passive_listened: bool = False,
    cancelled: bool = False,
    aborted: bool = False,
    had_error: bool = False,
    skipped: bool = False,
    normal_silence: bool = False,
    accepted_parts: int = 0,
    unconfirmed_parts: int = 0,
    failed_parts: int = 0,
    expected_delivery: bool = False,
) -> str:
    """Classify the terminal outcome of a single turn without dropping failures.

    Args:
        merged: Whether this input was merged into an earlier active turn.
        follow_up_consumed: Whether a follow-up ticket consumed this event.
        passive_listened: Whether passive group judgement chose to listen only.
        cancelled: Whether execution ended via task cancellation.
        aborted: Whether the runner was explicitly aborted.
        had_error: Whether an exception or error response occurred.
        skipped: Whether the turn exited before invoking the model (empty/disabled).
        normal_silence: Whether the turn intentionally remained silent.
        accepted_parts: Count of protocol-accepted outbound fragments.
        unconfirmed_parts: Count of sent fragments lacking protocol confirmation.
        failed_parts: Count of failed outbound send attempts.
        expected_delivery: Whether a reply was generated and expected to be sent.

    Returns:
        One of the canonical outcome tags in `VALID_OUTCOMES`.
    """
    if merged:
        return "merged"
    if follow_up_consumed:
        return "follow_up_consumed"
    if passive_listened:
        return "passive_listened"
    if aborted:
        return "aborted"
    if cancelled:
        return "cancelled"
    if accepted_parts > 0:
        if failed_parts > 0 or unconfirmed_parts > 0 or had_error:
            return "partial_delivery"
        return "full_delivery"
    if had_error:
        return "error"
    if normal_silence:
        return "normal_silence"
    if unconfirmed_parts > 0 or failed_parts > 0 or expected_delivery:
        return "unacknowledged"
    if skipped:
        return "skipped"
    return "unknown"


@dataclass(slots=True)
class StageSpan:
    """Timing and execution metadata for one stage or parallel branch.

    Attributes:
        name: Canonical stage identifier.
        start_ns: Monotonic start timestamp in nanoseconds (`None` if unentered).
        end_ns: Monotonic end timestamp in nanoseconds (`None` if unentered/open).
        cancelled: Whether the stage exited via cancellation.
        error: Whether the stage exited with an exception.
        wait_reason: Optional short reason describing why the stage waited.
        remaining_budget_ms: Optional remaining budget upon entering/exiting.
        hit_path: Optional branch/cache/fallback path identifier.
        parallel_group: Optional group name for parallel interval-union calculation.
        counts: Optional bounded mapping of numeric/boolean/short-tag counters.
        sql_count: Number of SQL operations executed within this span.
        sql_ms: Cumulative SQL execution duration in milliseconds for this span.
    """

    name: str
    start_ns: int | None = None
    end_ns: int | None = None
    cancelled: bool = False
    error: bool = False
    wait_reason: str | None = None
    remaining_budget_ms: float | None = None
    hit_path: str | None = None
    parallel_group: str | None = None
    counts: dict[str, int | float | bool | str] | None = None
    sql_count: int = 0
    sql_ms: float = 0.0

    @property
    def state(self) -> str:
        """Return the explicit lifecycle state of this span."""
        if self.start_ns is None:
            return "unentered"
        if self.cancelled:
            return "cancelled"
        if self.error:
            return "error"
        if self.end_ns is None:
            return "in_progress"
        return "done"

    @property
    def duration_ms(self) -> float | None:
        """Return elapsed duration in milliseconds, or `None` if incomplete."""
        if self.start_ns is None or self.end_ns is None:
            return None
        return _ns_to_ms(max(0, self.end_ns - self.start_ns))

    def to_dict(self) -> dict[str, Any]:
        """Serialize this span into a compact content-free dictionary."""
        out: dict[str, Any] = {
            "name": self.name,
            "state": self.state,
            "duration_ms": self.duration_ms,
        }
        if self.wait_reason:
            out["wait_reason"] = self.wait_reason
        if self.remaining_budget_ms is not None:
            out["remaining_budget_ms"] = round(self.remaining_budget_ms, 3)
        if self.hit_path:
            out["hit_path"] = self.hit_path
        if self.parallel_group:
            out["parallel_group"] = self.parallel_group
        if self.counts:
            out["counts"] = dict(self.counts)
        if self.sql_count:
            out["sql_count"] = self.sql_count
            out["sql_ms"] = round(self.sql_ms, 3)
        return out


@dataclass
class TurnTiming:
    """Bounded, zero-DB timing and correlation carrier for one turn.

    Attributes:
        turn_id: Random or verified per-turn correlation ID (never `"-"`).
        parent_turn_id: Optional originating turn ID for background/child tasks.
        parent_task: Static tag naming the task that spawned this context.
        input_group: Optional identifier grouping merged burst inputs.
        segment_seq: Last assigned outbound delivery segment sequence number.
        mode: Execution mode (`"streaming"`, `"non_streaming"`, `"live"`, `"unentered"`).
        enabled: Whether this carrier records detailed spans and emits summaries.
    """

    turn_id: str
    parent_turn_id: str | None = None
    parent_task: str = "internal.process"
    input_group: str | None = None
    segment_seq: int = 0
    mode: str = "unentered"
    enabled: bool = True
    wall_t_in: float | None = None
    t_in_precision: str = "stage_entry"
    _clock_ns: Callable[[], int] = field(default=time.monotonic_ns, repr=False)
    _wall_clock: Callable[[], float] = field(default=time.time, repr=False)

    milestones_ns: dict[str, int | None] = field(
        default_factory=lambda: dict.fromkeys(MILESTONE_NAMES, None)
    )
    spans: list[StageSpan] = field(default_factory=list)
    _span_index: dict[str, StageSpan] = field(default_factory=dict, repr=False)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    merged_inputs: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    sql_ops: dict[str, dict[str, Any]] = field(default_factory=dict)
    preparation_ms: dict[str, float] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    lag_samples_ms: list[float] = field(default_factory=list)

    outcome: str = "unknown"
    attempt_count: int = 0
    retry_count: int = 0
    tool_loop_steps: int = 0
    accepted_parts: int = 0
    unconfirmed_parts: int = 0
    failed_parts: int = 0

    sql_count: int = 0
    sql_ms: float = 0.0
    sql_commit_ms: float = 0.0
    tx_begin_to_commit_ms: float = 0.0
    pool_wait_ms: float = 0.0
    write_lock_hold_ms: float = 0.0
    bg_queue_depth: int | None = None
    bg_oldest_age_ms: float | None = None
    bg_batches: int | None = None
    bg_dropped: int | None = None
    interactive_wait_ms: float | None = None

    connect_ms: float | None = None
    ttfb_ms: float | None = None
    ttft_ms: float | None = None
    body_ms: float | None = None
    rerank_headers_ms: float | None = None
    rerank_body_ms: float | None = None
    _rerank_local: dict[str, float] | None = field(default=None, repr=False)
    model_response_ms: float | None = None
    protocol_accepted_ms: float | None = None

    loop_lag_count: int = 0
    loop_lag_max_ms: float | None = None

    dropped_spans: int = 0
    dropped_events: int = 0
    _reference_binding: dict[str, dict[str, Any]] | None = field(
        default=None, repr=False
    )
    _rerank_funnel: dict[str, dict[str, Any]] | None = field(default=None, repr=False)
    _source_graph: dict[str, int | None] | None = field(default=None, repr=False)
    _history_replay: dict[str, dict[str, Any]] | None = field(default=None, repr=False)
    _detail_milestones_ns: dict[str, int] | None = field(default=None, repr=False)
    _transport_meta: dict[str, Any] | None = field(default=None, repr=False)
    _history_replay_calls: list[dict[str, Any]] | None = field(
        default=None, repr=False
    )
    _unknown_tags: list[str] | None = field(default=None, repr=False)
    _emitted: bool = field(default=False, repr=False)

    def now_ns(self) -> int:
        """Read the configured monotonic nanosecond clock."""
        return self._clock_ns()

    def get_milestone_ns(self, name: str) -> int | None:
        """Return the raw monotonic nanosecond timestamp for a milestone if recorded."""
        val = self.milestones_ns.get(name)
        if val is not None:
            return val
        detail = self._detail_milestones_ns
        if detail is not None:
            return detail.get(name)
        return None

    def mark(
        self,
        name: str,
        at_ns: int | None = None,
        *,
        overwrite: bool = False,
    ) -> int | None:
        """Record a monotonic milestone timestamp.

        Args:
            name: Canonical milestone key (e.g. `t_in`, `t_admitted`, `t_wire`).
            at_ns: Explicit monotonic nanosecond timestamp, or `None` for now.
            overwrite: Replace an existing value if True; otherwise keep the first.

        Returns:
            The recorded nanosecond value, or `None` when disabled.
        """
        if not self.enabled:
            return None
        try:
            if name in _DETAIL_MILESTONE_NAME_SET:
                detail = self._detail_milestones_ns
                if detail is None:
                    detail = {}
                    self._detail_milestones_ns = detail
                existing = detail.get(name)
                if existing is not None and not overwrite:
                    return existing
                value = self._clock_ns() if at_ns is None else int(at_ns)
                detail[name] = value
                return value
            key = name if name in _MILESTONE_NAME_SET else _clean_tag(name)
            existing = self.milestones_ns.get(key)
            if existing is not None and not overwrite:
                return existing
            value = self._clock_ns() if at_ns is None else int(at_ns)
            self.milestones_ns[key] = value
            return value
        except Exception:
            return None

    def mark_if_absent(self, name: str, at_ns: int | None = None) -> int | None:
        """Record a milestone only when it has not yet been entered."""
        return self.mark(name, at_ns=at_ns, overwrite=False)

    def elapsed_ms(self, start_mark: str, end_mark: str) -> float | None:
        """Return elapsed milliseconds between two milestones, or `None` if unentered.

        Args:
            start_mark: Starting milestone key.
            end_mark: Ending milestone key.

        Returns:
            Non-negative elapsed milliseconds, or `None` if either mark is missing.
        """
        start = self.get_milestone_ns(start_mark)
        end = self.get_milestone_ns(end_mark)
        if start is None or end is None:
            return None
        return _ns_to_ms(max(0, end - start))

    def start_span(
        self,
        name: str,
        *,
        start_ns: int | None = None,
        wait_reason: str | None = None,
        remaining_budget_ms: float | None = None,
        hit_path: str | None = None,
        parallel_group: str | None = None,
        counts: Mapping[str, int | float | bool | str] | None = None,
    ) -> StageSpan | None:
        """Open a bounded span for a stage or parallel branch.

        Args:
            name: Stage identifier.
            start_ns: Optional explicit monotonic start timestamp.
            wait_reason: Optional short reason describing a wait.
            remaining_budget_ms: Optional remaining budget in milliseconds.
            hit_path: Optional branch/cache/fallback label.
            parallel_group: Optional parallel group key for interval union.
            counts: Optional small dictionary of counters.

        Returns:
            The created `StageSpan`, or `None` when disabled or over bound.
        """
        if not self.enabled:
            return None
        try:
            if len(self.spans) >= MAX_SPANS_PER_TURN:
                self.dropped_spans += 1
                return None
            clean_name = _clean_tag(name)
            span = StageSpan(
                name=clean_name,
                start_ns=self._clock_ns() if start_ns is None else int(start_ns),
                wait_reason=_clean_tag(wait_reason, default="") or None
                if wait_reason
                else None,
                remaining_budget_ms=remaining_budget_ms,
                hit_path=_clean_tag(hit_path, default="") or None if hit_path else None,
                parallel_group=_clean_tag(parallel_group, default="") or None
                if parallel_group
                else None,
                counts=dict(counts) if counts else None,
            )
            self.spans.append(span)
            self._span_index[clean_name] = span
            return span
        except Exception:
            return None

    def finish_span(
        self,
        span: StageSpan | None,
        *,
        end_ns: int | None = None,
        cancelled: bool = False,
        error: bool = False,
        wait_reason: str | None = None,
        remaining_budget_ms: float | None = None,
        hit_path: str | None = None,
        counts: Mapping[str, int | float | bool | str] | None = None,
    ) -> None:
        """Close an open `StageSpan` with final state and optional metadata."""
        if span is None or not self.enabled:
            return
        try:
            span.end_ns = self._clock_ns() if end_ns is None else int(end_ns)
            if cancelled:
                span.cancelled = True
            if error:
                span.error = True
            if wait_reason is not None:
                span.wait_reason = _clean_tag(wait_reason, default="") or None
            if remaining_budget_ms is not None:
                span.remaining_budget_ms = remaining_budget_ms
            if hit_path is not None:
                span.hit_path = _clean_tag(hit_path, default="") or None
            if counts:
                if span.counts is None:
                    span.counts = dict(counts)
                else:
                    span.counts.update(counts)
        except Exception:
            return

    def record_span_duration(
        self,
        name: str,
        start_ns: int,
        end_ns: int,
        *,
        cancelled: bool = False,
        error: bool = False,
        wait_reason: str | None = None,
        remaining_budget_ms: float | None = None,
        hit_path: str | None = None,
        parallel_group: str | None = None,
        counts: Mapping[str, int | float | bool | str] | None = None,
    ) -> StageSpan | None:
        """Record a completed span from pre-captured monotonic timestamps."""
        if not self.enabled:
            return None
        try:
            span = self.start_span(
                name,
                start_ns=start_ns,
                wait_reason=wait_reason,
                remaining_budget_ms=remaining_budget_ms,
                hit_path=hit_path,
                parallel_group=parallel_group,
                counts=counts,
            )
            self.finish_span(span, end_ns=end_ns, cancelled=cancelled, error=error)
            return span
        except Exception:
            return None

    @contextmanager
    def span(
        self,
        name: str,
        *,
        wait_reason: str | None = None,
        remaining_budget_ms: float | None = None,
        hit_path: str | None = None,
        parallel_group: str | None = None,
        counts: Mapping[str, int | float | bool | str] | None = None,
    ) -> Iterator[StageSpan | None]:
        """Context manager recording one stage span and preserving exceptions.

        Args:
            name: Canonical stage identifier.
            wait_reason: Optional short reason describing a wait.
            remaining_budget_ms: Optional remaining budget in milliseconds.
            hit_path: Optional branch/cache/fallback label.
            parallel_group: Optional parallel group key for interval union.
            counts: Optional small dictionary of counters.

        Yields:
            The active `StageSpan`, or `None` if disabled/over bound.
        """
        if not self.enabled:
            yield None
            return
        try:
            active = self.start_span(
                name,
                wait_reason=wait_reason,
                remaining_budget_ms=remaining_budget_ms,
                hit_path=hit_path,
                parallel_group=parallel_group,
                counts=counts,
            )
        except Exception:
            active = None
        cancelled = False
        errored = False
        try:
            yield active
        except BaseException as exc:
            if _is_cancellation_exc(exc):
                cancelled = True
            else:
                errored = True
            raise
        finally:
            try:
                self.finish_span(active, cancelled=cancelled, error=errored)
            except Exception:
                pass

    def parallel_union_ms(self, parallel_group: str) -> float | None:
        """Compute covered wall duration for parallel spans in one group.

        Args:
            parallel_group: Group name assigned to parallel spans.

        Returns:
            Union duration in milliseconds, or `None` if no span finished.
        """
        try:
            group_key = _clean_tag(parallel_group)
            intervals = [
                (s.start_ns, s.end_ns)
                for s in self.spans
                if s.parallel_group == group_key
                and s.start_ns is not None
                and s.end_ns is not None
            ]
            if not intervals:
                return None
            return _ns_to_ms(interval_union_ns(intervals))
        except Exception:
            return None

    def record_sql(
        self,
        op: str,
        exec_ms: float | None = None,
        *,
        commit_ms: float | None = None,
        tx_begin_to_commit_ms: float | None = None,
        pool_wait_ms: float | None = None,
        write_lock_hold_ms: float | None = None,
        count: int = 1,
        span: StageSpan | None = None,
    ) -> None:
        """Accumulate SQL timing counters without recording SQL text or params."""
        if not self.enabled:
            return
        try:
            safe_count = max(0, int(count))
            self.sql_count += safe_count
            if exec_ms is not None and exec_ms >= 0:
                self.sql_ms += float(exec_ms)
            if commit_ms is not None and commit_ms >= 0:
                self.sql_commit_ms += float(commit_ms)
            if tx_begin_to_commit_ms is not None and tx_begin_to_commit_ms >= 0:
                self.tx_begin_to_commit_ms += float(tx_begin_to_commit_ms)
            if pool_wait_ms is not None and pool_wait_ms >= 0:
                self.pool_wait_ms += float(pool_wait_ms)
            if write_lock_hold_ms is not None and write_lock_hold_ms >= 0:
                self.write_lock_hold_ms += float(write_lock_hold_ms)
            if span is not None:
                span.sql_count += safe_count
                if exec_ms is not None and exec_ms >= 0:
                    span.sql_ms += float(exec_ms)

            op_key = _clean_tag(op)
            bucket = self.sql_ops.get(op_key)
            if bucket is None:
                if len(self.sql_ops) >= MAX_SQL_OPS:
                    self.dropped_events += 1
                    return
                bucket = {"count": 0, "exec_ms": 0.0}
                self.sql_ops[op_key] = bucket
            bucket["count"] += safe_count
            if exec_ms is not None and exec_ms >= 0:
                bucket["exec_ms"] += float(exec_ms)
        except Exception:
            return

    def record_counter(self, name: str, delta: int = 1) -> None:
        """Increment a bounded content-free numeric counter (e.g. cache/native hits)."""
        if not self.enabled:
            return
        try:
            key = _clean_tag(name)
            if key not in self.counters and len(self.counters) >= MAX_COUNTERS:
                self.dropped_events += 1
                return
            self.counters[key] = self.counters.get(key, 0) + int(delta)
        except Exception:
            return

    def record_bg_write_metrics(
        self,
        *,
        bg_queue_depth: int | None = None,
        bg_oldest_age_ms: float | None = None,
        bg_batches: int | None = None,
        bg_dropped: int | None = None,
        interactive_wait_ms: float | None = None,
    ) -> None:
        """Record background write coordinator queue and fairness counters."""
        if not self.enabled:
            return
        try:
            if bg_queue_depth is not None:
                self.bg_queue_depth = max(0, int(bg_queue_depth))
            if bg_oldest_age_ms is not None:
                self.bg_oldest_age_ms = round(max(0.0, float(bg_oldest_age_ms)), 3)
            if bg_batches is not None:
                self.bg_batches = max(0, int(bg_batches))
            if bg_dropped is not None:
                self.bg_dropped = max(0, int(bg_dropped))
            if interactive_wait_ms is not None:
                self.interactive_wait_ms = round(
                    max(0.0, float(interactive_wait_ms)), 3
                )
        except Exception:
            return

    def record_rerank_local(self, phase, start=None, end=None, *, duration_ms=None):
        """Accumulate local elapsed times without consuming generic span slots."""
        if not self.enabled or phase not in (
            "settle",
            "post_check",
            "authorization",
            "status",
        ):
            return
        if duration_ms is None:
            duration_ms = (end - start) / 1_000_000
        if duration_ms < 0:
            return
        if self._rerank_local is None:
            self._rerank_local = {}
        self._rerank_local[phase] = round(
            self._rerank_local.get(phase, 0.0) + duration_ms, 3
        )

    def record_rerank_transport(
        self, headers_ms: float | None, body_ms: float | None
    ) -> None:
        """Accumulate only observed rerank intervals, separate from model transport."""
        if not self.enabled:
            return
        try:
            if headers_ms is not None:
                self.rerank_headers_ms = round(
                    (self.rerank_headers_ms or 0.0) + max(0.0, headers_ms), 3
                )
            if body_ms is not None:
                self.rerank_body_ms = round(
                    (self.rerank_body_ms or 0.0) + max(0.0, body_ms), 3
                )
        except Exception:
            return

    def record_reference_binding_segment(
        self,
        segment: str,
        start_ns: int,
        end_ns: int,
        *,
        items: int | None = None,
        error: bool = False,
        cancelled: bool = False,
    ) -> None:
        """Aggregate one `reference_binding` sub-segment without using span slots.

        Args:
            segment: One of `REFERENCE_BINDING_SEGMENTS`.
            start_ns: Monotonic start timestamp in nanoseconds.
            end_ns: Monotonic end timestamp in nanoseconds.
            items: Optional non-negative integer count of bound references.
            error: Whether the segment exited with an exception.
            cancelled: Whether the segment exited via cancellation.
        """
        if not self.enabled:
            return
        try:
            if segment not in _REFERENCE_BINDING_SEGMENT_SET:
                self.dropped_events += 1
                return
            dur_ns = _span_duration_ns(start_ns, end_ns)
            if dur_ns is None:
                return
            if self._reference_binding is None:
                self._reference_binding = {}
            bucket = self._reference_binding.get(segment)
            if bucket is None:
                bucket = {
                    "calls": 0,
                    "duration_ns": 0,
                    "errors": 0,
                    "cancelled": 0,
                    "items": None,
                }
                self._reference_binding[segment] = bucket
            bucket["calls"] += 1
            bucket["duration_ns"] += dur_ns
            if error:
                bucket["errors"] += 1
            if cancelled:
                bucket["cancelled"] += 1
            clean_items = _nonneg_int(items)
            if clean_items is not None:
                bucket["items"] = (bucket["items"] or 0) + clean_items
        except Exception:
            return

    @contextmanager
    def reference_binding_segment(self, segment: str) -> Iterator[None]:
        """Measure one `reference_binding` segment across success, error, and cancel."""
        if not self.enabled:
            yield
            return
        try:
            start_ns = self._clock_ns()
        except Exception:
            yield
            return
        errored = False
        cancelled = False
        try:
            yield
        except BaseException as exc:
            if _is_cancellation_exc(exc):
                cancelled = True
            else:
                errored = True
            raise
        finally:
            try:
                self.record_reference_binding_segment(
                    segment,
                    start_ns,
                    self._clock_ns(),
                    error=errored,
                    cancelled=cancelled,
                )
            except Exception:
                pass

    def record_rerank_funnel_stage(
        self,
        stage: str,
        *,
        count: int | None = None,
        start_ns: int | None = None,
        end_ns: int | None = None,
        replace: bool = False,
        error: bool = False,
        cancelled: bool = False,
    ) -> None:
        """Aggregate one stage of the 8-stage rerank funnel without using counter slots.

        Unrecorded stages remain `None` (`null` in JSON). Unrecorded `count` or
        `duration_ms` inside an entered stage also remain `None`.

        Args:
            stage: One of `RERANK_FUNNEL_STAGES`.
            count: Optional non-negative integer item count for this stage.
            start_ns: Optional monotonic start timestamp in nanoseconds.
            end_ns: Optional monotonic end timestamp in nanoseconds.
            replace: If True, replace previous `count` (and `duration_ns` when
                both timestamps are provided) instead of accumulating.
            error: Whether this stage invocation ended with an error.
            cancelled: Whether this stage invocation was cancelled.
        """
        if not self.enabled:
            return
        try:
            if stage not in _RERANK_FUNNEL_STAGE_SET:
                self.dropped_events += 1
                return
            clean_count = _nonneg_int(count)
            dur_ns = _span_duration_ns(start_ns, end_ns)
            if clean_count is None and dur_ns is None and not error and not cancelled:
                return
            if self._rerank_funnel is None:
                self._rerank_funnel = {}
            bucket = self._rerank_funnel.get(stage)
            if bucket is None:
                bucket = {
                    "count": None,
                    "duration_ns": None,
                    "errors": 0,
                    "cancelled": 0,
                }
                self._rerank_funnel[stage] = bucket
            if clean_count is not None:
                if replace or bucket["count"] is None:
                    bucket["count"] = clean_count
                else:
                    bucket["count"] += clean_count
            if dur_ns is not None:
                if replace or bucket["duration_ns"] is None:
                    bucket["duration_ns"] = dur_ns
                else:
                    bucket["duration_ns"] += dur_ns
            if error:
                bucket["errors"] += 1
            if cancelled:
                bucket["cancelled"] += 1
        except Exception:
            return

    def record_source_graph_reads(
        self,
        *,
        transactions: int | None = None,
        nodes: int | None = None,
        ref_occurrences: int | None = None,
        raw_rows_read: int | None = None,
        cache_hits: int | None = None,
        policy_calls: int | None = None,
    ) -> None:
        """Accumulate bounded source-graph read counts without using counter slots.

        Any field never supplied remains `None` (`null` in JSON) instead of `0`.
        """
        if not self.enabled:
            return
        try:
            updates = (
                ("transactions", _nonneg_int(transactions)),
                ("nodes", _nonneg_int(nodes)),
                ("ref_occurrences", _nonneg_int(ref_occurrences)),
                ("raw_rows_read", _nonneg_int(raw_rows_read)),
                ("cache_hits", _nonneg_int(cache_hits)),
                ("policy_calls", _nonneg_int(policy_calls)),
            )
            if not any(val is not None for _, val in updates):
                return
            if self._source_graph is None:
                self._source_graph = dict.fromkeys(SOURCE_GRAPH_COUNTERS, None)
            for key, val in updates:
                if val is not None:
                    current = self._source_graph[key]
                    self._source_graph[key] = val if current is None else current + val
        except Exception:
            return

    def record_history_replay_phase(
        self,
        phase: str,
        start_ns: int,
        end_ns: int,
        *,
        messages: int | None = None,
        refs: int | None = None,
        cache_hits: int | None = None,
        cache_misses: int | None = None,
        error: bool = False,
        cancelled: bool = False,
        purpose: str | None = None,
        reason: str | None = None,
        call_index: int | None = None,
    ) -> None:
        """Aggregate history replay / tool continuation latency and read counts.

        Args:
            phase: One of `HISTORY_REPLAY_PHASES` (`preflight`, `final_verify`,
                `tool_continuation`).
            start_ns: Monotonic start timestamp in nanoseconds.
            end_ns: Monotonic end timestamp in nanoseconds.
            messages: Optional non-negative integer count of messages processed.
            refs: Optional non-negative integer count of references checked.
            cache_hits: Optional non-negative integer cache-hit count.
            cache_misses: Optional non-negative integer cache-miss count.
            error: Whether the phase exited with an exception.
            cancelled: Whether the phase exited via cancellation.
            purpose: Optional static tag describing why this call ran.
            reason: Optional static tag describing cache/change reason.
            call_index: Optional 1-based call sequence index within this turn.
        """
        if not self.enabled:
            return
        try:
            if phase not in _HISTORY_REPLAY_PHASE_SET:
                self.dropped_events += 1
                return
            dur_ns = _span_duration_ns(start_ns, end_ns)
            if dur_ns is None:
                return
            if self._history_replay is None:
                self._history_replay = {}
            bucket = self._history_replay.get(phase)
            if bucket is None:
                bucket = {
                    "calls": 0,
                    "duration_ns": 0,
                    "errors": 0,
                    "cancelled": 0,
                    "messages": None,
                    "refs": None,
                    "cache_hits": None,
                    "cache_misses": None,
                }
                self._history_replay[phase] = bucket
            bucket["calls"] += 1
            bucket["duration_ns"] += dur_ns
            if error:
                bucket["errors"] += 1
            if cancelled:
                bucket["cancelled"] += 1
            for field_name, raw_val in (
                ("messages", messages),
                ("refs", refs),
                ("cache_hits", cache_hits),
                ("cache_misses", cache_misses),
            ):
                clean_val = _nonneg_int(raw_val)
                if clean_val is not None:
                    current = bucket[field_name]
                    bucket[field_name] = (
                        clean_val if current is None else current + clean_val
                    )
            if purpose is not None or reason is not None or call_index is not None:
                calls = self._history_replay_calls
                if calls is None:
                    calls = []
                    self._history_replay_calls = calls
                if len(calls) < MAX_HISTORY_REPLAY_CALLS:
                    entry: dict[str, Any] = {
                        "phase": phase,
                        "call_index": _nonneg_int(call_index) or bucket["calls"],
                        "duration_ms": _ns_to_ms(dur_ns),
                        "messages": _nonneg_int(messages),
                        "refs": _nonneg_int(refs),
                        "error": bool(error),
                        "cancelled": bool(cancelled),
                    }
                    if purpose is not None:
                        entry["purpose"] = _clean_tag(purpose)
                    if reason is not None:
                        entry["reason"] = _clean_tag(reason)
                    calls.append(entry)
                else:
                    self.dropped_events += 1
        except Exception:
            return

    @contextmanager
    def history_replay_phase(self, phase: str) -> Iterator[None]:
        """Measure one history replay phase across success, error, and cancel."""
        if not self.enabled:
            yield
            return
        try:
            start_ns = self._clock_ns()
        except Exception:
            yield
            return
        errored = False
        cancelled = False
        try:
            yield
        except BaseException as exc:
            if _is_cancellation_exc(exc):
                cancelled = True
            else:
                errored = True
            raise
        finally:
            try:
                self.record_history_replay_phase(
                    phase,
                    start_ns,
                    self._clock_ns(),
                    error=errored,
                    cancelled=cancelled,
                )
            except Exception:
                pass

    def _serialize_reference_binding(self) -> dict[str, Any] | None:
        if not self._reference_binding:
            return None
        out: dict[str, Any] = {}
        total_ns = 0
        for seg in REFERENCE_BINDING_SEGMENTS:
            bucket = self._reference_binding.get(seg)
            if bucket is None:
                out[seg] = None
            else:
                total_ns += bucket["duration_ns"]
                out[seg] = {
                    "calls": bucket["calls"],
                    "duration_ms": _ns_to_ms(bucket["duration_ns"]),
                    "errors": bucket["errors"],
                    "cancelled": bucket["cancelled"],
                    "items": bucket["items"],
                }
        out["total_duration_ms"] = _ns_to_ms(total_ns)
        return out

    def _serialize_rerank_funnel(self) -> dict[str, Any] | None:
        if not self._rerank_funnel:
            return None
        out: dict[str, Any] = {}
        for stage in RERANK_FUNNEL_STAGES:
            bucket = self._rerank_funnel.get(stage)
            if bucket is None:
                out[stage] = None
            else:
                out[stage] = {
                    "count": bucket["count"],
                    "duration_ms": _ns_to_ms(bucket["duration_ns"]),
                    "errors": bucket["errors"],
                    "cancelled": bucket["cancelled"],
                }
        return out

    def _serialize_source_graph(self) -> dict[str, int | None] | None:
        if not self._source_graph:
            return None
        return {key: self._source_graph.get(key) for key in SOURCE_GRAPH_COUNTERS}

    def _serialize_history_replay(self) -> dict[str, Any] | None:
        if not self._history_replay:
            return None
        out: dict[str, Any] = {}
        for phase in HISTORY_REPLAY_PHASES:
            bucket = self._history_replay.get(phase)
            if bucket is None:
                out[phase] = None
            else:
                out[phase] = {
                    "calls": bucket["calls"],
                    "duration_ms": _ns_to_ms(bucket["duration_ns"]),
                    "errors": bucket["errors"],
                    "cancelled": bucket["cancelled"],
                    "messages": bucket["messages"],
                    "refs": bucket["refs"],
                    "cache_hits": bucket["cache_hits"],
                    "cache_misses": bucket["cache_misses"],
                }
        return out

    def record_transport(
        self,
        *,
        connect_ms: float | None = None,
        ttfb_ms: float | None = None,
        ttft_ms: float | None = None,
        body_ms: float | None = None,
        protocol_accepted_ms: float | None = None,
    ) -> None:
        """Record network and streaming transport timings when actually observed."""
        if not self.enabled:
            return
        try:
            if connect_ms is not None and self.connect_ms is None:
                self.connect_ms = round(max(0.0, float(connect_ms)), 3)
            if ttfb_ms is not None and self.ttfb_ms is None:
                self.ttfb_ms = round(max(0.0, float(ttfb_ms)), 3)
            if ttft_ms is not None and self.ttft_ms is None:
                self.ttft_ms = round(max(0.0, float(ttft_ms)), 3)
            if body_ms is not None and self.body_ms is None:
                self.body_ms = round(max(0.0, float(body_ms)), 3)
            if protocol_accepted_ms is not None and self.protocol_accepted_ms is None:
                self.protocol_accepted_ms = round(
                    max(0.0, float(protocol_accepted_ms)), 3
                )
        except Exception:
            return

    def record_transport_meta(self, *, overwrite: bool = False, **kwargs: Any) -> None:
        """Record bounded, content-free transport metadata without consuming span slots."""
        if not self.enabled or not kwargs:
            return
        try:
            meta = self._transport_meta
            for key, raw in kwargs.items():
                if raw is None:
                    continue
                if key in _TRANSPORT_META_BOOL_KEYS:
                    if not isinstance(raw, bool):
                        continue
                    val: Any = raw
                elif key in _TRANSPORT_META_FLOAT_KEYS:
                    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                        continue
                    val = round(max(0.0, float(raw)), 3)
                elif key in _TRANSPORT_META_INT_KEYS:
                    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                        continue
                    val = raw
                elif key in _TRANSPORT_META_TAG_KEYS:
                    if not isinstance(raw, str):
                        continue
                    cleaned = _clean_tag(raw, default="")
                    if not cleaned:
                        continue
                    if key == "retry_scope" and cleaned not in _VALID_RETRY_SCOPES:
                        self.dropped_events += 1
                        continue
                    if (
                        key == "first_content_kind"
                        and cleaned not in _VALID_FIRST_CONTENT_KINDS
                    ):
                        self.dropped_events += 1
                        continue
                    val = cleaned
                else:
                    self.dropped_events += 1
                    continue
                if meta is None:
                    meta = {}
                    self._transport_meta = meta
                if overwrite or key not in meta:
                    meta[key] = val
        except Exception:
            return

    def reset_transport_attempt(self) -> None:
        """Clear per-attempt HTTP transport, first-content, and usage state.

        Called before issuing a retry HTTP request so stale timings or partial
        usage from a failed earlier attempt cannot bleed into the winning
        attempt. Preserves ``t_wire`` and ``wire_prefix_*`` baseline state.
        """
        if not self.enabled:
            return
        try:
            self.milestones_ns.pop("t_first_content", None)
            detail = self._detail_milestones_ns
            if detail is not None:
                for key in (
                    "t_pool_begin",
                    "t_pool_ready",
                    "t_connect_begin",
                    "t_connect_end",
                    "t_tls_begin",
                    "t_tls_end",
                    "t_request_sent",
                    "t_headers",
                    "t_first_byte",
                    "t_first_reasoning",
                    "t_first_text",
                    "t_first_tool",
                    "t_first_sendable",
                    "t_first_send",
                ):
                    detail.pop(key, None)
            meta = self._transport_meta
            if meta is not None:
                for key in (
                    "pool_wait_ms",
                    "tls_ms",
                    "request_send_ms",
                    "headers_wait_ms",
                    "connection_reused",
                    "http_proto",
                    "cached_tokens",
                    "prompt_tokens",
                    "prefix_cache_hit",
                    "first_content_kind",
                ):
                    meta.pop(key, None)
        except Exception:
            return

    def record_unknown(self, tag: str) -> None:
        """Explicitly mark an unobservable metric/segment as unknown (never 0)."""
        if not self.enabled:
            return
        try:
            cleaned = _clean_tag(tag, default="")
            if not cleaned:
                return
            tags = self._unknown_tags
            if tags is None:
                self._unknown_tags = [cleaned]
                return
            if cleaned in tags:
                return
            if len(tags) >= MAX_UNKNOWN_TAGS:
                self.dropped_events += 1
                return
            tags.append(cleaned)
        except Exception:
            return

    def _serialize_detail_milestones(self, t_in: int | None) -> dict[str, float | None] | None:
        detail = self._detail_milestones_ns
        if not detail:
            return None
        out: dict[str, float | None] = {}
        for name in DETAIL_MILESTONE_NAMES:
            val = detail.get(name)
            if val is None or t_in is None:
                out[name] = None
            else:
                out[name] = _ns_to_ms(max(0, val - t_in))
        return out

    def _serialize_delivery_split(self) -> dict[str, float | None] | None:
        sendable_to_send = self.elapsed_ms("t_first_sendable", "t_first_send")
        send_to_accepted = self.elapsed_ms("t_first_send", "t_first_accepted")
        sendable_to_accepted = self.elapsed_ms("t_first_sendable", "t_first_accepted")
        if (
            sendable_to_send is None
            and send_to_accepted is None
            and sendable_to_accepted is None
        ):
            return None
        return {
            "sendable_to_send_ms": sendable_to_send,
            "send_to_accepted_ms": send_to_accepted,
            "sendable_to_accepted_ms": sendable_to_accepted,
        }

    def record_loop_lag(self, lag_ms: float) -> None:
        """Record one observed event-loop scheduling lag sample."""
        if not self.enabled:
            return
        try:
            value = round(max(0.0, float(lag_ms)), 3)
            self.loop_lag_count += 1
            if self.loop_lag_max_ms is None or value > self.loop_lag_max_ms:
                self.loop_lag_max_ms = value
            if len(self.lag_samples_ms) < MAX_LAG_SAMPLES:
                self.lag_samples_ms.append(value)
        except Exception:
            return

    def record_attempt(
        self,
        *,
        kind: str = "model",
        attempt_no: int | None = None,
        mode: str | None = None,
        status: str = "ok",
        duration_ms: float | None = None,
        is_retry: bool = False,
        tool_loop_step: int | None = None,
        ttft_ms: float | None = None,
        ttfb_ms: float | None = None,
        request_sent_ms: float | None = None,
        first_text_ms: float | None = None,
        connect_ms: float | None = None,
        hit_path: str | None = None,
        wait_reason: str | None = None,
        error: BaseException | None = None,
    ) -> None:
        """Record one model/tool/numeric attempt, keeping retries and loops separate."""
        if not self.enabled:
            return
        try:
            self.attempt_count += 1
            if is_retry:
                self.retry_count += 1
            if tool_loop_step is not None:
                self.tool_loop_steps = max(self.tool_loop_steps, int(tool_loop_step))
            if kind == "model" and status == "ok":
                # Failed headers belong only to that attempt. Keep the first
                # successful transport separate from later tool continuations.
                self.record_transport(
                    connect_ms=connect_ms, ttfb_ms=ttfb_ms, ttft_ms=ttft_ms
                )
            if len(self.attempts) >= MAX_ATTEMPTS_PER_TURN:
                self.dropped_events += 1
                return
            entry: dict[str, Any] = {
                "kind": _clean_tag(kind),
                "attempt": self.attempt_count
                if attempt_no is None
                else int(attempt_no),
                "mode": _clean_tag(mode or self.mode),
                "status": _clean_tag(status),
                "is_retry": bool(is_retry),
            }
            if tool_loop_step is not None:
                entry["tool_loop_step"] = int(tool_loop_step)
            if duration_ms is not None:
                entry["duration_ms"] = round(max(0.0, float(duration_ms)), 3)
            if ttft_ms is not None:
                entry["ttft_ms"] = round(max(0.0, float(ttft_ms)), 3)
            if request_sent_ms is not None:
                entry["request_sent_ms"] = round(max(0.0, float(request_sent_ms)), 3)
            if first_text_ms is not None:
                entry["first_text_ms"] = round(max(0.0, float(first_text_ms)), 3)
            if ttfb_ms is not None:
                entry["ttfb_ms"] = round(max(0.0, float(ttfb_ms)), 3)
            if connect_ms is not None:
                entry["connect_ms"] = round(max(0.0, float(connect_ms)), 3)
            if hit_path:
                entry["hit_path"] = _clean_tag(hit_path)
            if wait_reason:
                entry["wait_reason"] = _clean_tag(wait_reason)
            if error is not None:
                entry["error"] = sanitize_error(error, op=f"attempt.{kind}")
            self.attempts.append(entry)
        except Exception:
            return

    def record_merged_input(
        self,
        input_id: str,
        inbound_wall_s: float | None,
        *,
        inbound_ns: int | None = None,
        precision: str = "event_created_at",
    ) -> None:
        """Preserve the inbound timestamp of each message folded into a burst turn."""
        if not self.enabled:
            return
        try:
            if len(self.merged_inputs) >= MAX_MERGED_INPUTS:
                self.dropped_events += 1
                return
            item: dict[str, Any] = {
                "input_id": _clean_tag(input_id, default="item"),
                "inbound_wall_s": round(float(inbound_wall_s), 6)
                if isinstance(inbound_wall_s, (int, float)) and inbound_wall_s > 0
                else None,
                "precision": _clean_tag(precision),
            }
            if inbound_ns is not None:
                t_in = self.milestones_ns.get("t_in")
                if t_in is not None:
                    item["offset_from_t_in_ms"] = _ns_to_ms(inbound_ns - t_in)
            self.merged_inputs.append(item)
        except Exception:
            return

    def record_delivery(
        self,
        *,
        accepted_parts: int = 0,
        unconfirmed_parts: int = 0,
        failed_parts: int = 0,
        segment_seq: int | None = None,
        at_ns: int | None = None,
    ) -> int:
        """Track outbound delivery acknowledgements and assign segment sequence IDs.

        Returns:
            The updated `segment_seq` for this turn.
        """
        try:
            if segment_seq is not None:
                self.segment_seq = max(self.segment_seq, int(segment_seq))
            elif accepted_parts or unconfirmed_parts or failed_parts:
                self.segment_seq += max(
                    0, int(accepted_parts) + int(unconfirmed_parts) + int(failed_parts)
                )
            if self.enabled:
                stamp = self._clock_ns() if at_ns is None else int(at_ns)
                if accepted_parts > 0:
                    self.accepted_parts += int(accepted_parts)
                    self.mark_if_absent("t_first_accepted", at_ns=stamp)
                    self.mark("t_last_accepted", at_ns=stamp, overwrite=True)
                    if self.protocol_accepted_ms is None:
                        self.protocol_accepted_ms = self.elapsed_ms(
                            "t_in", "t_first_accepted"
                        )
                if unconfirmed_parts > 0:
                    self.unconfirmed_parts += int(unconfirmed_parts)
                if failed_parts > 0:
                    self.failed_parts += int(failed_parts)
        except Exception:
            pass
        return self.segment_seq

    def record_error(self, exc: BaseException, *, op: str) -> dict[str, Any]:
        """Record a sanitized error diagnostic on this turn."""
        diag = sanitize_error(exc, op=op)
        if self.enabled:
            try:
                if len(self.errors) < MAX_ERRORS_PER_TURN:
                    self.errors.append(diag)
                else:
                    self.dropped_events += 1
            except Exception:
                pass
        return diag

    def set_outcome(self, outcome: str) -> None:
        """Assign a canonical terminal outcome label."""
        try:
            self.outcome = outcome if outcome in VALID_OUTCOMES else "unknown"
        except Exception:
            return

    def child_context(self, parent_task: str) -> dict[str, str]:
        """Return correlation metadata for background or follow-up tasks.

        Args:
            parent_task: Static tag describing the child task operation.

        Returns:
            Mapping with `parent_turn_id`, `parent_task`, and optional `input_group`.
        """
        meta = {
            "parent_turn_id": self.turn_id,
            "parent_task": _clean_tag(parent_task),
        }
        if self.input_group:
            meta["input_group"] = self.input_group
        return meta

    def is_slow(self, threshold_ms: float = DEFAULT_SLOW_THRESHOLD_MS) -> bool:
        """Return True when total duration or SQL lock wait exceeds threshold."""
        total = self.elapsed_ms("t_in", "t_first_accepted") or self.elapsed_ms(
            "t_in", "t_drained"
        )
        if total is not None and total >= threshold_ms:
            return True
        if self.write_lock_hold_ms >= 500.0 or self.pool_wait_ms >= 500.0:
            return True
        return False

    def is_failed(self) -> bool:
        """Return True when the turn experienced an error or incomplete delivery."""
        return bool(
            self.errors
            or self.failed_parts > 0
            or self.outcome
            in {"error", "aborted", "cancelled", "partial_delivery", "unacknowledged"}
        )

    def summary(
        self,
        *,
        include_details: bool = False,
        slow_threshold_ms: float = DEFAULT_SLOW_THRESHOLD_MS,
    ) -> dict[str, Any]:
        """Build a bounded, content-free summary dictionary for this turn.

        Args:
            include_details: Force detailed spans/attempts/errors even on fast OK turns.
            slow_threshold_ms: Threshold classifying a turn as slow.

        Returns:
            Compact JSON-serializable turn summary. Unentered milestones are `None`.
        """
        t_in = self.milestones_ns.get("t_in")
        milestones_rel: dict[str, float | None] = {}
        unentered: list[str] = []
        for name in MILESTONE_NAMES:
            val = self.milestones_ns.get(name)
            if val is None:
                milestones_rel[name] = None
                unentered.append(name)
            elif name == "t_in":
                milestones_rel[name] = 0.0
            elif t_in is None:
                milestones_rel[name] = None
            else:
                milestones_rel[name] = _ns_to_ms(max(0, val - t_in))

        slow = self.is_slow(slow_threshold_ms)
        failed = self.is_failed()

        out: dict[str, Any] = {
            "turn_id": self.turn_id,
            "parent_turn_id": self.parent_turn_id,
            "parent_task": self.parent_task,
            "input_group": self.input_group,
            "segment_seq": self.segment_seq,
            "mode": self.mode,
            "outcome": self.outcome,
            "wall_t_in": round(self.wall_t_in, 6)
            if self.wall_t_in is not None
            else None,
            "t_in_precision": self.t_in_precision,
            "milestones_ms": milestones_rel,
            "unentered": unentered,
            "stage_states": {span.name: span.state for span in self.spans},
            "sql_count": self.sql_count,
            "sql_ms": round(self.sql_ms, 3) if self.sql_count else None,
            "sql_commit_ms": round(self.sql_commit_ms, 3)
            if self.sql_commit_ms > 0
            else None,
            "tx_begin_to_commit_ms": round(self.tx_begin_to_commit_ms, 3)
            if self.tx_begin_to_commit_ms > 0
            else None,
            "pool_wait_ms": round(self.pool_wait_ms, 3)
            if self.pool_wait_ms > 0
            else None,
            "write_lock_hold_ms": round(self.write_lock_hold_ms, 3)
            if self.write_lock_hold_ms > 0
            else None,
            "connect_ms": self.connect_ms,
            "ttfb_ms": self.ttfb_ms,
            "ttft_ms": self.ttft_ms,
            "body_ms": self.body_ms,
            "model_response_ms": self.model_response_ms,
            "rerank_headers_ms": self.rerank_headers_ms,
            "rerank_body_ms": self.rerank_body_ms,
            "rerank_local_ms": dict(self._rerank_local) if self._rerank_local else None,
            "protocol_accepted_ms": self.protocol_accepted_ms,
            "loop_lag_count": self.loop_lag_count,
            "loop_lag_max_ms": self.loop_lag_max_ms,
            "attempts": self.attempt_count,
            "retries": self.retry_count,
            "tool_loop_steps": self.tool_loop_steps,
            "accepted_parts": self.accepted_parts,
            "unconfirmed_parts": self.unconfirmed_parts,
            "failed_parts": self.failed_parts,
            "merged_count": len(self.merged_inputs),
            "error_count": len(self.errors),
            "dropped_spans": self.dropped_spans,
            "dropped_events": self.dropped_events,
            "reference_binding": self._serialize_reference_binding(),
            "rerank_funnel": self._serialize_rerank_funnel(),
            "source_graph": self._serialize_source_graph(),
            "history_replay": self._serialize_history_replay(),
            "slow": slow,
            "failed": failed,
        }
        detail_ms = self._serialize_detail_milestones(t_in)
        if detail_ms is not None:
            out["transport_milestones_ms"] = detail_ms
        if self._transport_meta:
            out["transport_meta"] = dict(self._transport_meta)
        delivery_split = self._serialize_delivery_split()
        if delivery_split is not None:
            out["delivery_split_ms"] = delivery_split
        if self._unknown_tags:
            out["unknown"] = list(self._unknown_tags)
        if include_details or slow or failed:
            if self.preparation_ms:
                out["preparation_ms"] = dict(self.preparation_ms)
            if self._history_replay_calls:
                out["history_replay_calls"] = list(self._history_replay_calls)
            parallel_groups = sorted(
                {span.parallel_group for span in self.spans if span.parallel_group}
            )
            out["spans"] = [span.to_dict() for span in self.spans]
            out["parallel_unions_ms"] = {
                group: self.parallel_union_ms(group) for group in parallel_groups
            }
            out["critical_path"] = compute_critical_path(self.spans)
            if self.attempts:
                out["attempt_details"] = list(self.attempts)
            if self.merged_inputs:
                out["merged_inputs"] = list(self.merged_inputs)
            if self.errors:
                out["errors"] = list(self.errors)
            if self.sql_ops:
                out["sql_ops"] = {
                    key: {
                        "count": val["count"],
                        "exec_ms": round(val["exec_ms"], 3),
                    }
                    for key, val in self.sql_ops.items()
                }
            if self.lag_samples_ms:
                out["lag_samples_ms"] = list(self.lag_samples_ms)
            if self.counters:
                out["counters"] = dict(self.counters)
            if any(
                val is not None
                for val in (
                    self.bg_queue_depth,
                    self.bg_oldest_age_ms,
                    self.bg_batches,
                    self.bg_dropped,
                    self.interactive_wait_ms,
                )
            ):
                out["bg_write"] = {
                    "bg_queue_depth": self.bg_queue_depth,
                    "bg_oldest_age_ms": self.bg_oldest_age_ms,
                    "bg_batches": self.bg_batches,
                    "bg_dropped": self.bg_dropped,
                    "interactive_wait_ms": self.interactive_wait_ms,
                }
        return out

    def emit_summary(
        self,
        log_fn: Callable[..., Any],
        *,
        slow_threshold_ms: float = DEFAULT_SLOW_THRESHOLD_MS,
        include_details: bool = False,
        force: bool = False,
        debug_log_fn: Callable[..., Any] | None = None,
    ) -> dict[str, Any] | None:
        """Emit one bounded, non-blocking summary line for this turn.

        Args:
            log_fn: Logging callable such as `logger.info` for slow or abnormal turns.
            slow_threshold_ms: Threshold classifying a turn as slow.
            include_details: Force detailed breakdown even when fast and healthy.
            force: Emit even if this turn already emitted once.
            debug_log_fn: Optional lower-severity callable (such as `logger.debug`)
                used when the turn is fast, healthy, and has a normal outcome.

        Returns:
            The emitted summary dict, or `None` when disabled or already emitted.
        """
        if not self.enabled or (self._emitted and not force):
            return None
        self._emitted = True
        try:
            payload = self.summary(
                include_details=include_details,
                slow_threshold_ms=slow_threshold_ms,
            )
            encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
            target_log_fn = log_fn
            if (
                debug_log_fn is not None
                and not payload.get("slow")
                and not payload.get("failed")
                and payload.get("outcome") in NORMAL_TURN_OUTCOMES
            ):
                target_log_fn = debug_log_fn
            target_log_fn("Turn timing id=%s %s", self.turn_id, encoded)
            return payload
        except Exception:
            # Observability must never interrupt or fail a live turn.
            return None


def attach_turn_timing(event: Any, timing: TurnTiming) -> TurnTiming:
    """Attach a `TurnTiming` carrier and its ID to an event object."""
    try:
        set_extra = getattr(event, "set_extra", None)
        if callable(set_extra):
            set_extra(TURN_TIMING_EVENT_EXTRA_KEY, timing)
            set_extra(TURN_TIMING_ID_EXTRA_KEY, timing.turn_id)
    except Exception:
        pass
    return timing


def get_turn_timing(event: Any = None) -> TurnTiming | None:
    """Resolve the active `TurnTiming` carrier from an event or ContextVar.

    Args:
        event: Optional `AstrMessageEvent`-like object.

    Returns:
        The active `TurnTiming`, or `None` if no turn is bound.
    """
    try:
        if event is not None:
            get_extra = getattr(event, "get_extra", None)
            if callable(get_extra):
                carrier = get_extra(TURN_TIMING_EVENT_EXTRA_KEY)
                if isinstance(carrier, TurnTiming):
                    return carrier
        return current_turn_timing.get()
    except Exception:
        return None


_PREPARATION_PHASES = frozenset(
    {
        "followup_source",
        "followup_ticket",
        "provider",
        "collect",
        "images",
        "file_extract",
        "quote",
        "decorate",
        "bound_media",
        "knowledge",
        "final_images",
    }
)


@contextmanager
def measure_preparation(phase: str) -> Iterator[None]:
    """Measure nested preparation work separately from critical-path spans.

    Args:
        phase: Static operation name. Never accept event or provider data.

    Yields:
        Control to the original operation without changing cancellation.
    """
    timing = current_turn_timing.get()
    if timing is None or not timing.enabled or phase not in _PREPARATION_PHASES:
        yield
        return
    started = time.monotonic_ns()
    try:
        yield
    finally:
        try:
            elapsed = (time.monotonic_ns() - started) / 1e6
            timing.preparation_ms[phase] = round(
                timing.preparation_ms.get(phase, 0.0) + elapsed, 3
            )
        except Exception:
            pass


def begin_turn_timing(
    event: Any = None,
    *,
    parent_turn_id: str | None = None,
    parent_task: str = "internal.process",
    input_group: str | None = None,
    clock_ns: Callable[[], int] = time.monotonic_ns,
    wall_clock: Callable[[], float] = time.time,
    enabled: bool | None = None,
) -> tuple[TurnTiming, Token[TurnTiming | None]]:
    """Create, attach, and activate a new `TurnTiming` carrier for a turn.

    Args:
        event: Optional incoming event whose `qq_timing_id` and `created_at`
            seed correlation and wall-clock alignment.
        parent_turn_id: Optional parent turn ID for child/follow-up turns.
        parent_task: Static tag describing the entry task.
        input_group: Optional burst/input group identifier.
        clock_ns: Monotonic nanosecond clock callable.
        wall_clock: Wall clock callable (cross-log alignment only).
        enabled: Optional explicit override; defaults to `is_turn_timing_enabled()`.

    Returns:
        A `(TurnTiming, context_token)` tuple. Always reset `context_token` in
        a `finally` block.
    """
    try:
        active = _ENABLED if enabled is None else bool(enabled)
        qq_id = _valid_timing_id(getattr(event, "qq_timing_id", None))
        extra_id = None
        if event is not None:
            get_extra = getattr(event, "get_extra", None)
            if callable(get_extra):
                extra_id = _valid_timing_id(get_extra(TURN_TIMING_ID_EXTRA_KEY))
        turn_id = qq_id or extra_id or uuid.uuid4().hex[:16]

        t_in_wall: float | None = None
        t_in_ns: int | None = None
        t_in_precision = "stage_entry"
        if active:
            now_ns = clock_ns()
            now_wall = wall_clock()
            created_at = (
                getattr(event, "created_at", None) if event is not None else None
            )
            t_in_wall = now_wall
            t_in_ns = now_ns
            if (
                isinstance(created_at, (int, float))
                and not isinstance(created_at, bool)
                and 0 < created_at < 253402214400
            ):
                t_in_wall = float(created_at)
                t_in_precision = "event_created_at"
                delta_s = now_wall - t_in_wall
                if 0.0 <= delta_s < 86400.0:
                    t_in_ns = now_ns - int(delta_s * 1_000_000_000)

        if parent_turn_id is None:
            inherited = current_turn_timing.get()
            if inherited is not None and inherited.turn_id != turn_id:
                parent_turn_id = inherited.turn_id

        timing = TurnTiming(
            turn_id=turn_id,
            parent_turn_id=_valid_timing_id(parent_turn_id),
            parent_task=_clean_tag(parent_task),
            input_group=_valid_timing_id(input_group),
            enabled=active,
            wall_t_in=t_in_wall,
            t_in_precision=t_in_precision,
            _clock_ns=clock_ns,
            _wall_clock=wall_clock,
        )
        if active and t_in_ns is not None:
            timing.mark("t_in", at_ns=t_in_ns, overwrite=True)
        if active and event is not None:
            get_extra = getattr(event, "get_extra", None)
            if callable(get_extra):
                adapter_convert_ms = get_extra("_adapter_convert_ms")
                if (
                    isinstance(adapter_convert_ms, (int, float))
                    and not isinstance(adapter_convert_ms, bool)
                    and math.isfinite(adapter_convert_ms)
                    and 0 <= adapter_convert_ms < 86_400_000.0
                ):
                    convert_ns = int(adapter_convert_ms * 1_000_000)
                    recv_ns = get_extra("_adapter_recv_ns")
                    if (
                        clock_ns is time.monotonic_ns
                        and isinstance(recv_ns, int)
                        and not isinstance(recv_ns, bool)
                        and recv_ns > 0
                    ):
                        span_start_ns = recv_ns
                        span_end_ns = recv_ns + convert_ns
                    else:
                        anchor_ns = t_in_ns if t_in_ns is not None else clock_ns()
                        span_start_ns = anchor_ns - convert_ns
                        span_end_ns = anchor_ns
                    timing.record_span_duration(
                        "adapter_convert",
                        span_start_ns,
                        span_end_ns,
                    )
        if event is not None:
            attach_turn_timing(event, timing)
    except Exception:
        timing = TurnTiming(
            turn_id=uuid.uuid4().hex[:16],
            parent_task="internal.process",
            enabled=False,
        )
    token = current_turn_timing.set(timing)
    return timing, token
