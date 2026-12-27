"""Lifecycle-owned sharing for mechanical reads, never authorization or actions."""

import asyncio
import math
import time
from collections import OrderedDict
from contextlib import asynccontextmanager


class SharedReads:
    """Cache validated immutable success and share failures only in an active batch."""

    def __init__(
        self, *, ttl=300, max_entries=128, clock=time.monotonic, observer=None
    ):
        if (
            not math.isfinite(ttl)
            or ttl <= 0
            or type(max_entries) is not int
            or max_entries < 1
        ):
            raise ValueError("Shared read limits must be finite and positive")
        self.ttl, self.max_entries, self.clock = ttl, max_entries, clock
        self._observer = observer
        self._cache, self._pending, self._scopes = OrderedDict(), {}, {}
        self._closed, self._closing = False, None

    @asynccontextmanager
    async def scope(self, owner):
        """Keep one active batch open without retaining failures across later turns.

        Args:
            owner: Program-selected account, persona and physical window identity.

        Yields:
            No authority; all source checks remain the caller's responsibility.

        Raises:
            RuntimeError: This service is closed.
            ValueError: The explicit owner is absent.
        """
        if self._closed:
            raise RuntimeError("Shared reads are closed")
        if not isinstance(owner, str) or not owner:
            raise ValueError("Shared reads require an actual owner scope")
        self._scopes[owner] = self._scopes.get(owner, 0) + 1
        try:
            yield
        finally:
            self._scopes[owner] -= 1
            if not self._scopes[owner]:
                del self._scopes[owner]
                for key, task in tuple(self._pending.items()):
                    if key[0] == owner and task.done():
                        self._pending.pop(key, None)

    def _observe(self, identity, outcome):
        if self._observer is not None:
            try:
                self._observer(identity, outcome)
            except Exception:
                pass  # Diagnostics cannot affect submission or cancellation.

    async def read(self, owner, identity, generate, *, register_task=None):
        """Share a producer while each caller independently retains its authority.

        Args:
            owner: Active program-owned read batch.
            identity: Hashable provider instance/configuration and exact input key.
            generate: Async producer returning only complete immutable success;
                invalid, empty or incomplete results must raise in that producer.
            register_task: Optional synchronous observer of the exact producer
                this waiter joins. A cache hit does not join a task.

        Returns:
            The producer's immutable result; no permission or action is cached.

        Raises:
            RuntimeError: The owner batch is missing or the service is closed.
            Exception: The original producer error, without an implicit retry.
        """
        if self._closed or owner not in self._scopes:
            raise RuntimeError("Shared read has no active owner")
        key = (owner, identity)
        cached = self._cache.get(key)
        if cached is not None and cached[0] > self.clock():
            self._cache.move_to_end(key)
            self._observe(identity, "hit")
            return cached[1]
        task = self._pending.get(key)
        if task is None:

            async def complete():
                result = await generate()
                self._cache[key] = (self.clock() + self.ttl, result)
                self._cache.move_to_end(key)
                while len(self._cache) > self.max_entries:
                    self._cache.popitem(last=False)
                return result

            task = asyncio.create_task(complete())
            self._pending[key] = task

            def finished(result):
                failed = result.cancelled() or result.exception() is not None
                if failed or owner not in self._scopes:
                    if self._pending.get(key) is result:
                        self._pending.pop(key, None)

            task.add_done_callback(finished)
            self._observe(identity, "miss")
        else:
            self._observe(identity, "join")
        if register_task is not None:
            register_task(task)
        return await asyncio.shield(task)

    def invalidate(self, owner, identity=None, *, expected):
        """Forget one rejected complete value without touching its replacement.

        Args:
            owner: Original mechanical-read scope, never an access grant.
            identity: Exact input key, or None to forget aliases of the same value.
            expected: Actual result object returned by that producer.

        Returns:
            Whether a matching cached value or completed producer was removed.
            In-flight producers and newer values are never cancelled or removed.
        """
        keys = (
            {(owner, identity)}
            if identity is not None
            else {
                key
                for key in self._cache.keys() | self._pending.keys()
                if key[0] == owner
            }
        )
        removed = False
        for key in keys:
            cached = self._cache.get(key)
            if cached is not None and cached[1] is expected:
                self._cache.pop(key, None)
                removed = True
            pending = self._pending.get(key)
            if (
                pending is not None
                and pending.done()
                and not pending.cancelled()
                and pending.exception() is None
                and pending.result() is expected
            ):
                self._pending.pop(key, None)
                removed = True
        return removed

    async def close(self):
        """Drain only owned producers even if shutdown waiting is cancelled."""
        if self._closing is None:
            self._closed = True
            tasks = tuple(self._pending.values())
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
        self._pending.clear()
        self._cache.clear()
        if cancelled:
            raise asyncio.CancelledError
