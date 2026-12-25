"""Exercise real lifecycle methods and SQLite writes with isolated process boundaries."""

import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event

from astrbot.core import core_lifecycle
from astrbot.core.db import FairWriteCoordinator
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.utils import trace_store

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("method", ["stop", "restart"])
async def test_lifecycle_drains_stats_before_disposal(tmp_path, monkeypatch, method):
    """Block the first SQL write while stop or restart closes admission."""
    path = tmp_path / "shutdown.db"
    db = SQLiteDatabase(str(path))
    await db.initialize()
    lifecycle = core_lifecycle.AstrBotCoreLifecycle
    app = lifecycle.__new__(lifecycle)
    app.db = db
    app.curr_tasks = []
    app.temp_dir_cleaner = app.cron_manager = None
    app.plugin_manager = SimpleNamespace(context=SimpleNamespace(get_all_stars=list))
    app.provider_manager = AsyncMock()
    app.platform_manager = AsyncMock()
    app.kb_manager = AsyncMock()
    app.dashboard_shutdown_event = asyncio.Event()
    monkeypatch.setattr(core_lifecycle, "shutdown_local_booter", AsyncMock())
    monkeypatch.setattr(trace_store, "close_trace_store", Mock())
    restart, thread = Mock(), Mock()
    monkeypatch.setattr(core_lifecycle, "restart_process", restart)
    monkeypatch.setattr(core_lifecycle, "threading", SimpleNamespace(Thread=thread))

    coord = db._get_bg_coordinator()
    closing_queue = asyncio.Event()
    writer_started = asyncio.Event()
    close = coord.close
    disposed = []

    async def observe_close(*args, **kwargs):
        closing_queue.set()
        await close(*args, **kwargs)

    monkeypatch.setattr(coord, "close", observe_close)

    @event.listens_for(db.engine.sync_engine, "before_cursor_execute")
    def observe_statement(conn, cursor, statement, params, context, executemany):
        if "INSERT INTO provider_stats" in statement:
            writer_started.set()

    @event.listens_for(db.engine.sync_engine, "engine_disposed")
    def observe_dispose(engine):
        with closing(sqlite3.connect(path)) as reader:
            providers = reader.execute("SELECT COUNT(*) FROM provider_stats").fetchone()
            platform = reader.execute(
                "SELECT SUM(count) FROM platform_stats"
            ).fetchone()
            disposed.append((providers[0], platform[0], coord._task.done()))

    with closing(sqlite3.connect(path)) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        for i in range(25):
            assert db.enqueue_provider_stat(umo="test", provider_id=str(i))
        for _ in range(10):
            assert db.enqueue_platform_stats("test", "local")
        shutdown = asyncio.create_task(getattr(app, method)())
        try:
            await asyncio.wait_for(writer_started.wait(), 5)
            await asyncio.wait_for(closing_queue.wait(), 5)
            late = db.enqueue_provider_stat(umo="late", provider_id="late")
            if method == "stop":
                # SQLite can wait for the writer well beyond the former drain budget.
                await asyncio.sleep(2.1)
                assert not shutdown.done() and not disposed
        finally:
            blocker.rollback()
            await asyncio.wait_for(shutdown, 10)
    assert not late
    assert not db.enqueue_platform_stats("late", "local")
    assert not db._bg_coordinators
    assert disposed == [(25, 10, True)]
    assert app.dashboard_shutdown_event.is_set()
    restart.assert_not_called()
    if method == "restart":
        thread.assert_called_once_with(target=restart, name="restart", daemon=True)
        thread.return_value.start.assert_called_once_with()
    else:
        thread.assert_not_called()


async def test_cancelled_close_joins_worker_before_dispose(tmp_path):
    """A cancelled waiter must not abandon a worker or consume cancellation."""
    db = SQLiteDatabase(str(tmp_path / "cancel.db"))
    await db.initialize()
    started, release = asyncio.Event(), asyncio.Event()
    disposed = []

    async def delayed(items):
        started.set()
        await release.wait()

    coord = db._get_bg_coordinator()
    coord._flush_bg = delayed

    @event.listens_for(db.engine.sync_engine, "engine_disposed")
    def observe_dispose(engine):
        disposed.append((coord._task.done(), coord.committed_bg))

    assert db.enqueue_platform_stats("test", "local")
    await asyncio.wait_for(started.wait(), 5)
    shutdown = asyncio.create_task(db.close())
    concurrent = asyncio.create_task(db.close())
    await asyncio.sleep(0)
    shutdown.cancel()
    await asyncio.sleep(0)
    assert not concurrent.done() and not disposed
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await shutdown
    await concurrent
    await db.close()
    assert disposed == [(True, 1)]
    assert not db._bg_coordinators


async def test_permanent_error_isolated_in_real_sqlite_batch(tmp_path):
    """A failing insert must roll back without duplicating healthy rows."""
    path = tmp_path / "isolate.db"
    db = SQLiteDatabase(str(path))
    await db.initialize()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_one BEFORE INSERT ON provider_stats "
            "WHEN NEW.provider_id = 'bad' BEGIN SELECT RAISE(ABORT, 'invalid'); END"
        )
    coord = db._get_bg_coordinator()
    for provider in ("first", "bad", "last"):
        assert db.enqueue_provider_stat(umo="test", provider_id=provider)
    await db.close()
    assert (coord.failed_bg, coord.permanent_errors, coord.committed_bg) == (1, 1, 2)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute(
            "SELECT provider_id FROM provider_stats ORDER BY id"
        ).fetchall() == [("first",), ("last",)]


async def test_closed_coordinator_rejects_interactive_work():
    """Late requests must not restart the drained worker."""
    coord = FairWriteCoordinator(AsyncMock())
    await coord.close()
    callback = AsyncMock()
    with pytest.raises(RuntimeError):
        await coord.submit_interactive(callback)
    callback.assert_not_awaited()
    assert not coord.enqueue_bg("late")


async def test_timed_out_drain_waits_for_cleanup_and_accounts_for_writes():
    """Include both in-flight and untouched items in the shutdown failure count."""
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def blocked(items):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    coord = FairWriteCoordinator(blocked, bg_batch_size=8)
    for i in range(9):
        assert coord.enqueue_bg(i)
    await asyncio.wait_for(started.wait(), 5)
    callback = AsyncMock()
    pending = asyncio.create_task(coord.submit_interactive(callback))
    await asyncio.sleep(0)
    await coord.close(timeout_s=0.01)
    assert cleaned.is_set() and coord._task.done()
    assert coord.committed_bg == 0 and coord.failed_bg == 9
    assert not coord._bg and not coord._in_flight
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, 1)
    callback.assert_not_awaited()
