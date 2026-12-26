"""Regression tests for Wave B audit fixes (isolated, synthetic data only)."""

from __future__ import annotations

import asyncio
import gc
import sqlite3
import sys
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from sqlalchemy.exc import OperationalError

from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.db.vec_db.faiss_impl.document_storage import DocumentStorage
from astrbot.dashboard.services.plugin_page_service import (
    PLUGIN_PAGE_ASSET_TOKEN_TYPE,
    PluginPageService,
)

CORE_ROOT = Path(__file__).resolve().parent.parent


# ── 1. DocumentStorage idempotent partial migration ───────────────────────────


@pytest.mark.asyncio
async def test_document_storage_migrates_partial_legacy_db_missing_user_id(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id TEXT NOT NULL,
                text TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}',
                created_at TEXT,
                updated_at TEXT,
                kb_doc_id TEXT GENERATED ALWAYS AS (json_extract(metadata, '$.kb_doc_id')) STORED
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    storage = DocumentStorage(str(db_path))
    await storage.initialize()
    try:
        verify = sqlite3.connect(str(db_path))
        try:
            cols = {
                row[1]
                for row in verify.execute("PRAGMA table_xinfo(documents)").fetchall()
            }
            idxs = {
                row[1]
                for row in verify.execute("PRAGMA index_list(documents)").fetchall()
            }
        finally:
            verify.close()
        assert "kb_doc_id" in cols
        assert "user_id" in cols
        assert "idx_documents_kb_doc_id" in idxs
        assert "idx_documents_user_id" in idxs
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_document_storage_does_not_swallow_cancelled_or_unexpected_ddl_error(
    tmp_path: Path,
):
    storage = DocumentStorage(str(tmp_path / "err.db"))

    class _FakeConn:
        def __init__(self, exc: BaseException):
            self._exc = exc
            self.calls = 0

        async def run_sync(self, _fn):
            return None

        async def execute(self, _stmt):
            self.calls += 1
            if self.calls == 1:
                raise self._exc

        async def commit(self):
            return None

    class _FakeBegin:
        def __init__(self, conn):
            self._conn = conn

        async def __aenter__(self):
            return self._conn

        async def __aexit__(self, *_args):
            return False

    with patch.object(storage, "connect", new=AsyncMock()):
        storage.engine = SimpleNamespace(
            begin=lambda: _FakeBegin(_FakeConn(asyncio.CancelledError()))
        )
        with pytest.raises(asyncio.CancelledError):
            await storage.initialize()

        unexpected = OperationalError("ALTER TABLE", {}, Exception("disk I/O error"))
        storage.engine = SimpleNamespace(begin=lambda: _FakeBegin(_FakeConn(unexpected)))
        with pytest.raises(OperationalError, match="disk I/O error"):
            await storage.initialize()


# ── 2. AstrBotCoreLifecycle.restart joins curr_tasks & falls back to dispose ──


@pytest.mark.asyncio
async def test_core_lifecycle_restart_awaits_curr_tasks_and_disposes_engine():
    events: list[str] = []

    async def worker():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            events.append("worker_cleaned")
            raise

    worker_task = asyncio.create_task(worker(), name="bg-worker")
    await asyncio.sleep(0)

    engine = SimpleNamespace(dispose=AsyncMock(side_effect=lambda: events.append("engine_disposed")))

    lc = AstrBotCoreLifecycle.__new__(AstrBotCoreLifecycle)
    lc.temp_dir_cleaner = None
    lc.curr_tasks = [worker_task]
    lc.cron_manager = None
    lc.event_bus = None
    lc.star_context = SimpleNamespace(platform_state=None)
    lc.plugin_manager = SimpleNamespace(
        context=SimpleNamespace(get_all_stars=lambda: []),
        _terminate_plugin=AsyncMock(),
    )
    lc.provider_manager = SimpleNamespace(terminate=AsyncMock())
    lc.platform_manager = SimpleNamespace(terminate=AsyncMock())
    lc.kb_manager = SimpleNamespace(terminate=AsyncMock())
    lc.dashboard_shutdown_event = MagicMock()
    lc.db = SimpleNamespace(engine=engine)  # No .close() -> must fall back to engine.dispose()

    with (
        patch("astrbot.core.core_lifecycle.shutdown_local_booter", new=AsyncMock()),
        patch("astrbot.core.utils.trace_store.close_trace_store"),
        patch("astrbot.core.core_lifecycle.restart_process"),
    ):
        await lc.restart()

    assert events == ["worker_cleaned", "engine_disposed"]
    engine.dispose.assert_awaited_once()


# ── 3. SQLiteDatabase._bg_coordinators uses WeakKeyDictionary ─────────────────


def test_sqlite_bg_coordinators_is_weak_key_dictionary(tmp_path: Path):
    db = SQLiteDatabase(str(tmp_path / "weak.db"))
    assert isinstance(db._bg_coordinators, weakref.WeakKeyDictionary)

    loop = asyncio.new_event_loop()
    try:
        sentinel = object()
        db._bg_coordinators[loop] = sentinel  # type: ignore[assignment]
        assert db._bg_coordinators[loop] is sentinel
    finally:
        loop.close()
    del loop
    gc.collect()
    assert len(db._bg_coordinators) == 0


# ── 4. PluginPageService.build_initial_context rejects inactive plugins ───────


def test_plugin_page_build_initial_context_rejects_inactive_plugin():
    secret = "test-plugin-page-secret-32-bytes!!"
    token = jwt.encode(
        {
            "token_type": PLUGIN_PAGE_ASSET_TOKEN_TYPE,
            "plugin_name": "demo_plugin",
            "page_name": "index",
            "locale": "zh-CN",
        },
        secret,
        algorithm="HS256",
    )
    svc = PluginPageService.__new__(PluginPageService)
    svc._jwt_secret = lambda: secret  # type: ignore[method-assign]
    svc.get_plugin_metadata_by_name = lambda _name: SimpleNamespace(
        name="demo_plugin", activated=False, i18n={}
    )  # type: ignore[method-assign]

    assert (
        svc.build_initial_context(
            asset_token=token,
            jwt_secret=secret,
            locale="zh-CN",
            theme="light",
        )
        is None
    )


# ── 5. desk_mri_api capsule request ID validation & SSE publish ───────────────


@pytest.mark.asyncio
async def test_desk_capsule_request_rejects_65_char_id_and_publishes_sse():
    plugin_dir = str(CORE_ROOT / "data" / "plugins" / "astrbot_plugin_cat_companion")
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    import desk_mri_api

    hub = desk_mri_api.DeskMriApiMixin.__new__(desk_mri_api.DeskMriApiMixin)
    hub._life_page_guard = lambda: None
    hub._desk_owner_scope = lambda: "owner-1"
    hub._persona_id = lambda: "cat"
    hub._resolve_owner_domain = AsyncMock()
    hub._hub_paths = lambda: (SimpleNamespace(db_path=None), None, None)
    hub._resolve_runtime_handles = lambda: {"context": None}

    hub._read_json = AsyncMock(return_value=({"client_request_id": "a" * 65}, None))
    resp = await hub._desk_capsule_request("seal", "client_request_id")
    assert resp.status_code == 400

    captured_window: dict[str, float] = {}

    def fake_list_facts(*_a, **kw):
        captured_window["start_ts"] = kw["start_ts"]
        captured_window["end_ts"] = kw["end_ts"]
        return []

    hub._read_json = AsyncMock(return_value=({"client_request_id": "req_ok_1"}, None))
    fake_service = SimpleNamespace(
        seal_capsule=AsyncMock(return_value=(200, {"ok": True, "state": "sealed", "capsule_id": "c1"}))
    )
    with (
        patch.object(desk_mri_api, "DeskCapsuleService", return_value=fake_service),
        patch.object(desk_mri_api, "VitalityEventStore") as mock_store,
        patch.object(desk_mri_api._LIVE_BUS, "publish") as mock_publish,
    ):
        mock_store.return_value.list_facts_in_window = fake_list_facts
        resp = await hub._desk_capsule_request("seal", "client_request_id")
    assert resp.status_code == 200
    mock_publish.assert_called_once_with("desk")
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now_local = datetime.fromtimestamp(captured_window["end_ts"], ZoneInfo(desk_mri_api.PULSE_TIMEZONE))
    start_local = datetime.fromtimestamp(captured_window["start_ts"], ZoneInfo(desk_mri_api.PULSE_TIMEZONE))
    assert start_local.weekday() == 0
    assert (start_local.hour, start_local.minute, start_local.second) == (0, 0, 0)
    assert start_local.isocalendar()[:2] == now_local.isocalendar()[:2]
