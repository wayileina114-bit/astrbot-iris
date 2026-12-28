"""Request-local projection timings. No SQL text, parameters or user data."""

import asyncio
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

_current = ContextVar("projection_metrics", default=None)
_active = 0


class ProjectionTiming:
    """Observe a single read, including overlapping requests on this loop."""

    def __init__(self, request_id):
        self.request_id = request_id
        self.values = Counter()
        self.cpu = time.thread_time()
        self.handle = None
        self.deadline = time.perf_counter() + 0.05

    def elapsed(self, name, started):
        self.values[name] += (time.perf_counter() - started) * 1000

    def sample(self):
        now = time.perf_counter()
        self.values["loop_lag_ms"] = max(
            self.values["loop_lag_ms"], (now - self.deadline) * 1000
        )
        self.deadline = now + 0.05
        self.handle = asyncio.get_running_loop().call_later(0.05, self.sample)

    def observe_session(self, session):
        """Attach only to this short-lived projection session's connections."""
        if not isinstance(session, AsyncSession):
            return

        def begin(_session, _transaction, connection):
            started = 0.0

            def before(*_):
                nonlocal started
                started = time.perf_counter()
                self.values["sql_count"] += 1

            def after(*_):
                self.elapsed("sql_wall_ms", started)

            event.listen(connection, "before_cursor_execute", before)
            event.listen(connection, "after_cursor_execute", after)

        event.listen(session.sync_session, "after_begin", begin)
        session.info["projection_timing"] = self


def current_timing():
    return _current.get()


@contextmanager
def measure_projection(request_id):
    global _active
    timing = ProjectionTiming(request_id)
    token = _current.set(timing)
    _active += 1
    try:
        timing.values["active_start"] = _active
        timing.handle = asyncio.get_running_loop().call_later(0.05, timing.sample)
        yield timing
    finally:
        _active -= 1
        _current.reset(token)
        if timing.handle is not None:
            timing.handle.cancel()
