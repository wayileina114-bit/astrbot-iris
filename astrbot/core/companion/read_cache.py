"""Bounded, scope-isolated read cache with explicit fail-closed validation.

Payload caching never replaces source authorization. A cache hit must carry the
same realm/scope and epoch as its caller and, for read-through access, pass a
live validator. Validators run before every cached value is returned.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ScopeKey:
    realm_kind: str
    authority_scope: str
    viewer_principal: str
    projection: str
    time_bucket: int = 0

    def __post_init__(self) -> None:
        if self.realm_kind not in ("private", "group", "system"):
            raise ValueError("Unknown cache realm")
        if not all(
            isinstance(value, str)
            for value in (self.authority_scope, self.viewer_principal, self.projection)
        ):
            raise ValueError("Cache scope components must be strings")


@dataclass(slots=True)
class _Entry(Generic[T]):
    value: T
    epoch: int
    expires_at: float
    size_bytes: int


@dataclass(slots=True)
class _InFlight(Generic[T]):
    task: asyncio.Task[T | None]
    waiters: int = 0


def _size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=repr).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


class CompanionReadCache:
    """Thread-safe LRU cache; mutations and epoch bumps are atomic.

    ``invalidate_scope`` invalidates projections *and* immutable payloads for the
    scope, so revoke/tombstone/write epochs cannot expose a formerly valid value.
    """

    def __init__(
        self,
        *,
        max_immutable_entries: int = 4096,
        max_projection_entries: int = 256,
        max_bytes: int = 16 * 1024 * 1024,
        projection_ttl_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if min(max_immutable_entries, max_projection_entries, max_bytes) <= 0:
            raise ValueError("Cache limits must be positive")
        self.max_immutable_entries = max_immutable_entries
        self.max_projection_entries = max_projection_entries
        self.max_bytes = max_bytes
        self.projection_ttl_s = projection_ttl_s
        self._clock = clock
        self._immutable: OrderedDict[tuple[Any, ...], _Entry] = OrderedDict()
        self._projections: OrderedDict[tuple[Any, ...], _Entry] = OrderedDict()
        self._epochs: dict[str, int] = {}
        self._inflight: dict[tuple[str, ScopeKey, int], _InFlight[Any]] = {}
        self._bytes = 0
        self._lock = threading.RLock()

    def scope_epoch(self, scope_id: str) -> int:
        with self._lock:
            return self._epochs.get(scope_id, 0)

    def invalidate_scope(self, scope_id: str) -> int:
        """Immediately forget all values owned by one authority scope."""
        with self._lock:
            epoch = self._epochs.get(scope_id, 0) + 1
            self._epochs[scope_id] = epoch
            for table in (self._immutable, self._projections):
                for key in [key for key in table if key[0] == scope_id]:
                    self._bytes -= table.pop(key).size_bytes
            for inflight_key in [k for k in self._inflight if k[0] == scope_id]:
                entry = self._inflight.pop(inflight_key, None)
                if entry is not None and not entry.task.done():
                    entry.task.cancel()
            self._bytes = max(0, self._bytes)
            return epoch

    def invalidate_all(self) -> None:
        with self._lock:
            self._immutable.clear()
            self._projections.clear()
            self._epochs.clear()
            for entry in list(self._inflight.values()):
                if not entry.task.done():
                    entry.task.cancel()
            self._inflight.clear()
            self._bytes = 0

    def _expired(self, entry: _Entry) -> bool:
        return entry.expires_at <= self._clock()

    def _put(self, table, key, value, epoch, ttl, size_fn=None):
        size = size_fn(value) if size_fn is not None else _size(value)
        if size > self.max_bytes:
            return
        old = table.pop(key, None)
        if old is not None:
            self._bytes -= old.size_bytes
        table[key] = _Entry(value, epoch, self._clock() + ttl, size)
        self._bytes += size
        limit = (
            self.max_immutable_entries
            if table is self._immutable
            else self.max_projection_entries
        )
        while len(table) > limit or self._bytes > self.max_bytes:
            _, removed = table.popitem(last=False)
            self._bytes -= removed.size_bytes

    def get_immutable(
        self,
        source_id: str,
        revision: str,
        *,
        scope_id: str,
        scope_epoch: int,
    ) -> Any | None:
        """Get payload only after the caller's current epoch matches."""
        with self._lock:
            key = (scope_id, source_id, revision)
            entry = self._immutable.get(key)
            if entry is None:
                return None
            if self._expired(entry) or entry.epoch != scope_epoch or entry.epoch != self._epochs.get(scope_id, 0):
                self._bytes -= self._immutable.pop(key).size_bytes
                return None
            self._immutable.move_to_end(key)
            return copy.deepcopy(entry.value)

    def set_immutable(
        self,
        source_id: str,
        revision: str,
        value: Any,
        *,
        scope_id: str,
        scope_epoch: int,
    ) -> None:
        with self._lock:
            if scope_epoch != self._epochs.get(scope_id, 0):
                return
            self._put(
                self._immutable,
                (scope_id, source_id, revision),
                copy.deepcopy(value),
                scope_epoch,
                float("inf"),
            )

    def get_projection(
        self,
        key: ScopeKey,
        *,
        scope_epoch: int,
        copy_value: bool = True,
    ) -> Any | None:
        scope_id = key.authority_scope
        with self._lock:
            cache_key = (scope_id, key)
            entry = self._projections.get(cache_key)
            if entry is None:
                return None
            if self._expired(entry) or entry.epoch != scope_epoch or entry.epoch != self._epochs.get(scope_id, 0):
                self._bytes -= self._projections.pop(cache_key).size_bytes
                return None
            self._projections.move_to_end(cache_key)
            return copy.deepcopy(entry.value) if copy_value else entry.value

    def set_projection(
        self,
        key: ScopeKey,
        value: Any,
        *,
        scope_epoch: int,
        ttl_s: float | None = None,
        copy_value: bool = True,
        size_fn: Callable[[Any], int] | None = None,
    ) -> None:
        scope_id = key.authority_scope
        with self._lock:
            if scope_epoch != self._epochs.get(scope_id, 0):
                return
            self._put(
                self._projections,
                (scope_id, key),
                copy.deepcopy(value) if copy_value else value,
                scope_epoch,
                self.projection_ttl_s if ttl_s is None else max(0.0, ttl_s),
                size_fn=size_fn,
            )

    async def read_through(
        self,
        key: ScopeKey,
        *,
        scope_epoch: int,
        loader: Callable[[], Awaitable[T] | T],
        validator: Callable[[T], Awaitable[bool] | bool],
        validate_on_miss: bool = True,
        copy_value: bool = True,
        size_fn: Callable[[Any], int] | None = None,
    ) -> T | None:
        """Validate a hit live, otherwise single-flight reload with cancel-isolated waiters.

        If multiple callers miss on the same ``(key, scope_epoch)``, they share
        one in-flight loader task. Cancelling one caller never cancels sibling
        waiters; cancelling the last waiter cancels the underlying loader so no
        orphaned background task leaks. Each caller independently runs
        ``validator`` and re-checks ``scope_epoch``.
        """
        def epoch_current() -> bool:
            with self._lock:
                return scope_epoch == self._epochs.get(key.authority_scope, 0)

        if not epoch_current():
            return None
        cached = self.get_projection(key, scope_epoch=scope_epoch, copy_value=copy_value)
        if cached is not None:
            valid = validator(cached)
            if inspect.isawaitable(valid):
                valid = await valid
            if valid and epoch_current():
                return cached
            with self._lock:
                cache_key = (key.authority_scope, key)
                entry = self._projections.get(cache_key)
                if entry is not None and entry.value == cached:
                    self._bytes -= self._projections.pop(cache_key).size_bytes

        inflight_key = (key.authority_scope, key, scope_epoch)
        created = False
        with self._lock:
            if scope_epoch != self._epochs.get(key.authority_scope, 0):
                return None
            inflight = self._inflight.get(inflight_key)
            if inflight is None or inflight.task.done():
                async def _run_loader() -> T | None:
                    res = loader()
                    if inspect.isawaitable(res):
                        res = await res
                    return res

                task: asyncio.Task[T | None] = asyncio.create_task(_run_loader())
                inflight = _InFlight(task=task, waiters=0)
                self._inflight[inflight_key] = inflight
                created = True

                def _cleanup(done_task: asyncio.Task[Any]) -> None:
                    if not done_task.cancelled():
                        try:
                            done_task.exception()
                        except asyncio.CancelledError:
                            pass
                    with self._lock:
                        if self._inflight.get(inflight_key) is inflight:
                            self._inflight.pop(inflight_key, None)

                task.add_done_callback(_cleanup)
            inflight.waiters += 1

        try:
            loaded = await asyncio.shield(inflight.task)
        except asyncio.CancelledError:
            with self._lock:
                inflight.waiters = max(0, inflight.waiters - 1)
                should_cancel = inflight.waiters == 0 and not inflight.task.done()
                if should_cancel and self._inflight.get(inflight_key) is inflight:
                    self._inflight.pop(inflight_key, None)
            if should_cancel:
                inflight.task.cancel()
            current_task = asyncio.current_task()
            if not epoch_current() and (
                current_task is None or current_task.cancelling() == 0
            ):
                return None
            raise
        else:
            with self._lock:
                inflight.waiters = max(0, inflight.waiters - 1)
        if loaded is None:
            return None
        if copy_value:
            loaded = copy.deepcopy(loaded)
        if validate_on_miss:
            valid = validator(loaded)
            if inspect.isawaitable(valid):
                valid = await valid
            if not valid:
                return None
        if not epoch_current():
            return None
        if created or self.get_projection(key, scope_epoch=scope_epoch, copy_value=False) is None:
            self.set_projection(
                key,
                loaded,
                scope_epoch=scope_epoch,
                copy_value=copy_value,
                size_fn=size_fn,
            )
        return loaded if epoch_current() else None

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "immutable_entries": len(self._immutable),
                "projection_entries": len(self._projections),
                "inflight_entries": len(self._inflight),
                "bytes": self._bytes,
                "scope_epochs": len(self._epochs),
            }
