"""Private, low-overhead companion turn telemetry.

Only allowlisted numeric counters, bounded hashes and validated enum labels are
persisted. Message text, principals, prompts, paths and credentials never enter
the ring buffer, writer queue or JSONL file.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from astrbot.core.utils.astrbot_path import get_astrbot_data_path

MAX_RING_BUFFER = 200
MAX_FILE_BYTES = 2 * 1024 * 1024


def _default_path() -> str:
    return str(Path(get_astrbot_data_path()) / "companion_soul" / "mind_telemetry.jsonl")


def redact_node_label(node_id: str, category: str) -> str:
    """Return only an ASCII category prefix and a short content-free label."""
    clean_category = re.sub(r"[^A-Za-z0-9_:]", "", category or "")[:8]
    if not clean_category:
        clean_category = "node"
    digest = re.sub(r"[^A-Za-z0-9]", "", node_id or "")[:8]
    return f"{clean_category}:{digest or 'redacted'}"


@dataclass(frozen=True, slots=True)
class TurnTelemetryRecord:
    ts: float
    realm_kind: str
    prefix_hash: str
    prefix_cache_hit: bool | None
    cached_tokens: int
    prompt_tokens: int
    prefix_chars: int
    dynamic_chars: int
    assembly_ms: float
    history_ms: float
    memory_ms: float
    coalesced_count: int
    recalled_nodes: tuple[str, ...] = ()
    mood_vector: dict[str, float] = field(default_factory=dict)
    restraint_mode: str = "normal"
    aesthetic_tags: tuple[str, ...] = ()


_FIELDS = tuple(TurnTelemetryRecord.__dataclass_fields__)
_COUNTERS = ("cached_tokens", "prompt_tokens", "prefix_chars", "dynamic_chars", "coalesced_count")
_LATENCIES = ("assembly_ms", "history_ms", "memory_ms")
_ENUMS = {
    "realm_kind": {"private", "other_private", "group", "system"},
    "restraint_mode": {"normal", "gentle_brief", "playful", "sleepy_cozy", "guarded", "silent"},
}


def serialize_safe(record: TurnTelemetryRecord | dict) -> dict[str, Any]:
    """Serialize exactly the public fields, coercing untrusted values safely."""
    raw = asdict(record) if isinstance(record, TurnTelemetryRecord) else record
    if not isinstance(raw, dict):
        raise TypeError("Telemetry must be a record or mapping")
    result: dict[str, Any] = {}
    now = time.time()
    ts = raw.get("ts", now)
    result["ts"] = float(ts) if type(ts) in (int, float) and 0 <= ts < 1e12 else now
    for name in _ENUMS:
        value = raw.get(name)
        result[name] = value if value in _ENUMS[name] else sorted(_ENUMS[name])[0]
    prefix_hash = raw.get("prefix_hash", "")
    result["prefix_hash"] = (
        prefix_hash[:16] if isinstance(prefix_hash, str) and re.fullmatch(r"[0-9a-fA-F]{1,16}", prefix_hash) else ""
    )
    hit = raw.get("prefix_cache_hit")
    result["prefix_cache_hit"] = hit if type(hit) is bool else None
    for name in _COUNTERS:
        value = raw.get(name, 0)
        result[name] = max(0, value) if type(value) is int and value < 2**63 else 0
    for name in _LATENCIES:
        value = raw.get(name, 0.0)
        result[name] = round(max(0.0, float(value)), 3) if type(value) in (int, float) and 0 <= value < 1e9 else 0.0
    nodes = raw.get("recalled_nodes", ())
    result["recalled_nodes"] = [
        redact_node_label(str(value), "memory")
        for value in (nodes[:16] if isinstance(nodes, (list, tuple)) else ())
    ][:16]
    mood = raw.get("mood_vector", {})
    result["mood_vector"] = {
        key[:32]: round(float(value), 4)
        for key, value in list(mood.items())[:16]
        if isinstance(key, str)
        and re.fullmatch(r"[a-z_]{1,32}", key)
        and type(value) in (int, float)
        and -1e6 <= value <= 1e6
    } if isinstance(mood, dict) else {}
    tags = raw.get("aesthetic_tags", ())
    result["aesthetic_tags"] = [
        tag
        for tag in (tags[:16] if isinstance(tags, (list, tuple)) else ())
        if isinstance(tag, str) and re.fullmatch(r"[a-z0-9_ -]{1,32}", tag)
    ][:16]
    return result


class MindTelemetryObserver:
    """Ring buffer plus a single lazy daemon writer with 2 MiB rotation."""

    def __init__(
        self,
        *,
        jsonl_path: str | None = None,
        max_ring: int = MAX_RING_BUFFER,
        max_bytes: int = MAX_FILE_BYTES,
    ) -> None:
        if max_ring <= 0 or max_bytes <= 0:
            raise ValueError("Telemetry limits must be positive")
        self._jsonl_path = jsonl_path
        self._ring: deque[dict[str, Any]] = deque(maxlen=max_ring)
        self._pending: deque[str] = deque(maxlen=256)
        self._max_bytes = max_bytes
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._closed = False
        self._writing = False
        self._dropped_count = 0
        self._thread: threading.Thread | None = None
        self._prefix_hashes: dict[str, str] = {}
        self._sequence = 0
        self._hydrated_path: Path | None = None

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence

    def hydrate_from_disk(self, *, min_ts: float = 1_577_836_800.0) -> int:
        """Load persisted tail records into an empty ring buffer once per path."""
        path = self.jsonl_path
        with self._lock:
            if self._ring or self._hydrated_path == path:
                return 0
            self._hydrated_path = path
        if not path.is_file():
            return 0
        try:
            size = path.stat().st_size
            with path.open("rb") as handle:
                if size > 512 * 1024:
                    handle.seek(size - 512 * 1024)
                    handle.readline()
                raw_lines = handle.read().decode("utf-8", errors="ignore").splitlines()
        except OSError:
            return 0
        loaded: list[dict[str, Any]] = []
        for raw in raw_lines:
            if not raw.strip():
                continue
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    continue
                ts = parsed.get("ts")
                if type(ts) not in (int, float) or ts < min_ts:
                    continue
                loaded.append(serialize_safe(parsed))
            except (ValueError, TypeError):
                continue
        if not loaded:
            return 0
        with self._lock:
            if self._ring:
                return 0
            tail = loaded[-self._ring.maxlen :] if self._ring.maxlen else loaded
            self._ring.extend(tail)
            self._sequence += len(tail)
            return len(tail)

    def track_prefix_hit(self, scope_key: str, prefix_hash: str) -> bool | None:
        """Compare and remember the latest prefix hash for a session scope."""
        if not scope_key or not prefix_hash:
            return None
        with self._lock:
            previous = self._prefix_hashes.get(scope_key)
            if len(self._prefix_hashes) >= 256 and scope_key not in self._prefix_hashes:
                oldest = next(iter(self._prefix_hashes))
                del self._prefix_hashes[oldest]
            self._prefix_hashes[scope_key] = prefix_hash
            return (previous == prefix_hash) if previous is not None else None

    @property
    def jsonl_path(self) -> Path:
        # Resolve lazily so ASTRBOT_ROOT isolation works even when modules were
        # imported before a test/process changed its data root.
        return Path(self._jsonl_path or _default_path())

    @property
    def dropped_count(self) -> int:
        with self._lock:
            return self._dropped_count

    def record(self, rec: TurnTelemetryRecord | dict) -> None:
        self.record_turn(rec)

    def record_turn(self, record: TurnTelemetryRecord | dict) -> None:
        try:
            safe = serialize_safe(record)
            line = json.dumps(safe, ensure_ascii=False, separators=(",", ":")) + "\n"
        except (TypeError, ValueError, OverflowError):
            return
        with self._condition:
            if self._closed:
                return
            self._ring.append(safe)
            self._sequence += 1
            if len(self._pending) >= 256:
                self._pending.popleft()
                self._dropped_count += 1
            self._pending.append(line)
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._writer, name="mind-telemetry", daemon=True
                )
                self._thread.start()
            self._condition.notify_all()

    def _rotate_if_needed(self, path: Path, incoming: int) -> None:
        try:
            if not (path.exists() and path.stat().st_size + incoming > self._max_bytes):
                return
        except FileNotFoundError:
            return
        target = str(path) + ".1"
        for attempt in range(4):
            try:
                os.replace(path, target)
                return
            except FileNotFoundError:
                return
            except PermissionError:
                if attempt < 3:
                    time.sleep(0.02 * (attempt + 1))
                else:
                    return

    def _write_line(self, path: Path, line: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_if_needed(path, len(line.encode("utf-8")))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)

    def _writer(self) -> None:
        while True:
            with self._condition:
                while not self._pending and not self._closed:
                    self._condition.wait()
                if not self._pending:
                    return
                line = self._pending.popleft()
                self._writing = True
            try:
                self._write_line(self.jsonl_path, line)
            except (OSError, UnicodeError):
                # Observability cannot fail a chat turn or block later writes.
                continue
            finally:
                with self._condition:
                    self._writing = False
                    if not self._pending:
                        self._condition.notify_all()

    def flush(self, timeout: float = 2.0) -> bool:
        """Wait for an idle writer without asking its reusable thread to exit."""
        with self._condition:
            if self._thread is threading.current_thread():
                return False
            return self._condition.wait_for(
                lambda: not self._pending and not self._writing, timeout=timeout
            )

    async def flush_and_close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            await asyncio.to_thread(thread.join, 2.0)
        with self._condition:
            self._thread = None

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in list(self._ring)[-max(0, limit):]] if limit > 0 else []

    def recent_records(self, limit: int = 60) -> list[dict[str, Any]]:
        return self.recent(limit)

    def summary_stats(self) -> dict[str, Any]:
        with self._lock:
            records = list(self._ring)
        # A turn without a prior prefix observation (cold start) is a real
        # cache miss; excluding it would inflate every session to 100%.
        hits = sum(item["prefix_cache_hit"] is True for item in records)
        recent = records[-10:]

        def avg(name):
            values = [item[name] for item in records]
            return round(sum(values) / len(values), 3) if values else 0.0

        latency = [item["assembly_ms"] for item in recent]
        token_turns = [
            (int(item.get("prompt_tokens") or 0), int(item.get("cached_tokens") or 0))
            for item in records
            if int(item.get("prompt_tokens") or 0) > 0
        ]
        total_prompt = sum(prompt for prompt, _ in token_turns)
        total_cached = sum(min(prompt, max(0, cached)) for prompt, cached in token_turns)
        recent_token_turns = token_turns[-10:]
        recent_prompt = sum(prompt for prompt, _ in recent_token_turns)
        recent_cached = sum(
            min(prompt, max(0, cached)) for prompt, cached in recent_token_turns
        )
        return {
            "total_turns": len(records),
            "prefix_cache_hit_rate": round(hits / len(records), 4) if records else 0.0,
            "total_prompt_tokens": total_prompt,
            "total_cached_tokens": total_cached,
            "token_cache_hit_rate": (
                round(total_cached / total_prompt, 4) if total_prompt > 0 else None
            ),
            "recent_token_cache_hit_rate": (
                round(recent_cached / recent_prompt, 4) if recent_prompt > 0 else None
            ),
            "avg_assembly_ms": avg("assembly_ms"),
            "avg_history_ms": avg("history_ms"),
            "avg_memory_ms": avg("memory_ms"),
            "coalesced_messages_saved": sum(max(0, item["coalesced_count"] - 1) for item in records),
            "recent_latency_ms": round(sum(latency) / len(latency), 3) if latency else 0.0,
            "recent_cache_hits": sum(item["prefix_cache_hit"] is True for item in recent),
            "dropped_records": self.dropped_count,
        }

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Yield content-free records to one local SSE consumer."""
        last_seq = 0
        while True:
            with self._lock:
                seq = self._sequence
                records = list(self._ring)
            oldest_seq = seq - len(records)
            if last_seq < oldest_seq:
                # Jump forward when the consumer fell behind the ring buffer.
                last_seq = oldest_seq
            offset = last_seq - oldest_seq
            while offset < len(records):
                yield dict(records[offset])
                offset += 1
                last_seq += 1
            await asyncio.sleep(0.1)


_default_telemetry: MindTelemetryObserver | None = None
_default_lock = threading.Lock()


def get_default_telemetry() -> MindTelemetryObserver:
    global _default_telemetry
    with _default_lock:
        if _default_telemetry is None:
            _default_telemetry = MindTelemetryObserver()
        return _default_telemetry
