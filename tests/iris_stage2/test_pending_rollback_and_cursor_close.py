"""Targeted regressions for PendingRollbackError propagation and cursor cleanup."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import PendingRollbackError, SQLAlchemyError

from astrbot.core.companion import continuity as continuity_module
from astrbot.core.companion import desk_sources as desk_sources_module
from astrbot.core.companion import life
from astrbot.core.companion.desk_sources import DeskSources
from astrbot.core.companion.read_cache import CompanionReadCache
from astrbot.core.db import session_transaction_invalid
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceGrant,
    ExternalSourceHead,
)
from tests.iris_stage2.test_qq_turn import (
    OWNER_ID,
    PERSONA,
    SELF_ID,
    build_real_qq_runtime,
)


@pytest.mark.asyncio
async def test_iter_external_grants_cancel_mid_stream_has_no_error_closing_cursor(
    tmp_path, monkeypatch, caplog
):
    """Cancelling _iter_external_grants mid-page must not leave an open streaming cursor."""
    db, src, *_ = await build_real_qq_runtime(tmp_path, monkeypatch)
    sa_logger = logging.getLogger("sqlalchemy.pool")
    orig_level = sa_logger.level
    caplog.set_level(logging.ERROR)
    try:
        async with db.get_db() as session:
            session.add(
                ExternalSourceHead(
                    scope="w", namespace="ns", source_id="big", revision="r"
                )
            )
            session.add_all(
                [
                    ExternalSourceGrant(
                        scope="w",
                        namespace="ns",
                        source_id="big",
                        persona_id="p",
                        origin_id=f"{i:05d}",
                        origin_revision="v",
                        granted_by="test",
                        source_revision="r",
                    )
                    for i in range(100)
                ]
            )
            session.add(
                ExternalSourceHead(
                    scope="w", namespace="ns", source_id="exact32", revision="r"
                )
            )
            session.add_all(
                [
                    ExternalSourceGrant(
                        scope="w",
                        namespace="ns",
                        source_id="exact32",
                        persona_id="p",
                        origin_id=f"{i:05d}",
                        origin_revision="v",
                        granted_by="test",
                        source_revision="r",
                    )
                    for i in range(32)
                ]
            )
            await session.commit()

        # Exactly 32 rows must take 1 query (limit(33) avoids empty trailing page).
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            src.share_source_validation_rows(session)
            metrics = {}
            session.info["rem_metrics"] = metrics
            rows32 = [
                g.origin_id
                async for g in src._iter_external_grants(
                    session, "w", "ns", "exact32", "p", "r"
                )
            ]
            assert len(rows32) == 32
            assert metrics["grant_queries"] == 1
            await session.rollback()

        # Simulate mid-iteration cancellation on an invalidated/closing connection.
        seen = []
        started = asyncio.Event()

        async def consume():
            async with db.get_db() as session:
                await session.execute(text("BEGIN"))
                src.share_source_validation_rows(session)
                async for grant in src._iter_external_grants(
                    session, "w", "ns", "big", "p", "r"
                ):
                    seen.append(grant.origin_id)
                    if len(seen) == 35:
                        conn = await session.connection()
                        await conn.invalidate()
                        started.set()
                        await asyncio.sleep(10)

        task = asyncio.create_task(consume())
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(seen) == 35
        cursor_errors = [
            rec.getMessage()
            for rec in caplog.records
            if "Error closing cursor" in rec.getMessage()
            or "Connection closed" in rec.getMessage()
        ]
        assert not cursor_errors, f"Unexpected cursor close errors: {cursor_errors}"
    finally:
        sa_logger.setLevel(orig_level)
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_desk_sources_timeout_and_shared_chat_scenes_do_not_reuse_inactive_session(
    tmp_path, monkeypatch
):
    """Real asyncio.timeout invalidation (tx.is_active=True, conn.invalidated=True) must propagate."""
    db, _src, companion, _soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch, full_context=True
    )
    context = companion.context
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    domain = json.dumps(
        ["aiocqhttp", "default", SELF_ID, PERSONA, "FriendMessage", OWNER_ID],
        separators=(",", ":"),
    )
    try:
        ds = hooks.desk_sources
        assert isinstance(ds, DeskSources)
        event = SimpleNamespace(
            get_sender_id=lambda: OWNER_ID,
            get_self_id=lambda: SELF_ID,
            get_platform_name=lambda: "aiocqhttp",
            get_extra=lambda name, default=None: PERSONA if name == "_trace_persona_id" else default,
            is_private_chat=lambda: True,
        )
        source = {
            "source_id": "note-1",
            "payload": {"domain": domain},
        }
        grant = {"persona_id": PERSONA}
        monkeypatch.setattr(DeskSources, "__call__", lambda *_a, **_k: True)
        monkeypatch.setattr(ds, "_read_domain", lambda *_a, **_k: domain)
        monkeypatch.setattr(desk_sources_module, "DESK_EVIDENCE_TIMEOUT", 0.02)

        async def slow_for_domain(*_args, session=None, **_kwargs):
            await session.execute(
                text(
                    "WITH RECURSIVE c(x) AS ("
                    "SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 5000000"
                    ") SELECT sum(x) FROM c"
                )
            )
            return {}

        monkeypatch.setattr(ds, "for_domain", slow_for_domain)

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            with pytest.raises(RuntimeError, match="Desk evidence transaction interrupted"):
                await ds.in_session(session, event, source, grant)
            # Verify the exact SQLAlchemy 2.0 state after asyncio.timeout cancellation:
            # tx.is_active stays True while the underlying connection is invalidated.
            tx = session.sync_session.get_transaction()
            assert tx is not None and tx.is_active is True
            conns = [
                entry[0] if isinstance(entry, tuple) and entry else entry
                for entry in (getattr(tx, "_connections", None) or {}).values()
            ]
            assert any(getattr(c, "invalidated", False) for c in conns)
            assert session_transaction_invalid(session) is True

            # Part B: shared_chat_scenes with this invalidated session must propagate.
            monkeypatch.setattr(
                life,
                "_shared_chat_scenes",
                AsyncMock(side_effect=RuntimeError("Desk evidence transaction interrupted")),
            )
            with pytest.raises(RuntimeError, match="Desk evidence transaction interrupted"):
                await life.shared_chat_scenes(
                    context, now, domain=domain, session=session
                )
            # Also verify non-matching exception still propagates when session is invalid.
            monkeypatch.setattr(
                life,
                "_shared_chat_scenes",
                AsyncMock(side_effect=ValueError("post-invalidation failure")),
            )
            with pytest.raises(ValueError, match="post-invalidation failure"):
                await life.shared_chat_scenes(
                    context, now, domain=domain, session=session
                )
            await session.rollback()

        # Part C: _read_owner_live_life_state must isolate shared_chat_scenes with session=None.
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=domain, kind="life_state", entry_id="current", revision=1
                )
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="life_state",
                    entry_id="current",
                    revision=1,
                    payload=json.dumps(
                        {
                            "owner_private": True,
                            "fields": {
                                "current_activity": {
                                    "value": "reading",
                                    "at": now.timestamp(),
                                    "receipts": [["m1", "r1"]],
                                }
                            },
                        }
                    ),
                    source_refs="[]",
                    created_at=now.timestamp(),
                )
            )
            await session.commit()

        seen_sessions = []

        async def fake_shared_chat_scenes(
            _ctx, _now, *, domain=None, session=None, current_scene=None
        ):
            seen_sessions.append(session)
            return None, []

        monkeypatch.setattr(life, "shared_chat_scenes", fake_shared_chat_scenes)
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            state, _ = await life._read_owner_live_life_state(
                session,
                {"day": "2026-12-21", "daily_actions_count": 0, "autonomous_fields": {}},
                private={"day": "2026-12-21", "private_actions_count": 1},
                now=now,
                context=context,
            )
            assert seen_sessions == [None]
            assert state["daily_actions_count"] == 1
            await session.rollback()
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_continuity_records_concurrent_cancel_does_not_poison_sibling_caller(
    tmp_path, monkeypatch
):
    """Caller A cancelling while sharing a cache miss must not share session_a in loader."""
    db, _src, _companion, _soul, _hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        domain = json.dumps(
            ["aiocqhttp", "default", SELF_ID, PERSONA, "FriendMessage", OWNER_ID]
        )
        ref = ("msg-1", "rev-1")
        head = SimpleNamespace(entry_id="mem-1", domain=domain)
        revision = SimpleNamespace(revision=1)
        expected = [(head, revision, {"text": "hello"}, False)]

        async with db.get_db() as session:
            session.add(
                CompanionHead(domain=domain, kind="memory", entry_id="mem-1", revision=1)
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="memory",
                    entry_id="mem-1",
                    revision=1,
                    payload=json.dumps({"text": "hello"}),
                    source_refs=json.dumps([{"message_id": ref[0], "revision": ref[1]}]),
                    created_at=1.0,
                )
            )
            await session.commit()

        class FakeSources:
            def source_validation_rows(self, _session, _kind):
                return None

            def share_source_validation_rows(self, _session):
                pass

            async def read_many_in_session(
                self, _session, _event, refs, *, _checks, _provenance_scope
            ):
                for item in refs:
                    _checks.append(item)
                return {
                    item: {
                        "state": "available",
                        "sender_id": OWNER_ID,
                        "source_kind": "platform_message",
                    }
                    for item in refs
                }

            def _authority_current(self, _event, checks):
                return checks == [ref]

        event = SimpleNamespace(
            message_obj=SimpleNamespace(raw_message={"post_type": "message"}),
            get_sender_id=lambda: OWNER_ID,
            get_platform_name=lambda: "aiocqhttp",
            get_self_id=lambda: SELF_ID,
            is_private_chat=lambda: True,
        )
        authority = SimpleNamespace(
            context=SimpleNamespace(
                companion_configuration={"memory": {"enabled": True}}
            ),
            domain=lambda _event: domain,
            database=db,
            sources=FakeSources(),
        )
        cache = CompanionReadCache(projection_ttl_s=60)
        monkeypatch.setattr(continuity_module, "_read_cache", cache)

        entered = asyncio.Event()
        release = asyncio.Event()
        loader_sessions = []

        async def fake_uncached(_auth, sess, _evt, **_kwargs):
            loader_sessions.append(sess)
            entered.set()
            await release.wait()
            await sess.execute(text("SELECT 1"))
            return expected

        monkeypatch.setattr(
            continuity_module, "_continuity_records_uncached", fake_uncached
        )

        async with db.get_db() as session_a, db.get_db() as session_b:
            await session_a.execute(text("BEGIN"))
            await session_b.execute(text("BEGIN"))

            task_a = asyncio.create_task(
                continuity_module.continuity_records(
                    authority, session_a, event, ids=["mem-1"]
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=5)
            task_b = asyncio.create_task(
                continuity_module.continuity_records(
                    authority, session_b, event, ids=["mem-1"]
                )
            )
            await asyncio.sleep(0.05)

            task_a.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_a
            await session_a.close()

            release.set()
            result_b = await asyncio.wait_for(task_b, timeout=5)
            assert result_b == expected
            assert len(loader_sessions) == 1
            assert loader_sessions[0] is not session_a
            assert loader_sessions[0] is not session_b
            await session_b.rollback()
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_load_life_payload_uses_ttl_cache_and_never_retries_invalid_session(
    tmp_path, monkeypatch
):
    """Real SQLiteDatabase/AsyncSession must keep TTL cache active and never retry invalid session."""
    db, *_ = await build_real_qq_runtime(tmp_path, monkeypatch)
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    try:
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=life._STATE_KEY[0],
                    kind=life._STATE_KEY[1],
                    entry_id=life._STATE_KEY[2],
                    revision=1,
                )
            )
            session.add(
                CompanionRevision(
                    domain=life._STATE_KEY[0],
                    kind=life._STATE_KEY[1],
                    entry_id=life._STATE_KEY[2],
                    revision=1,
                    payload=json.dumps({"current_activity": "stargazing"}),
                    source_refs="[]",
                    created_at=now.timestamp(),
                )
            )
            await session.commit()

        cache = life._read_cache_for(db.engine)
        assert cache is not None
        cache.invalidate_all()

        real_load = life._load
        load_sessions = []

        async def spy_load(sess, key):
            load_sessions.append(sess)
            return await real_load(sess, key)

        monkeypatch.setattr(life, "_load", spy_load)

        async with db.get_db() as session:
            first = await life._load_life_payload(session, now=now)
            assert first == (1, {"current_activity": "stargazing"})
            assert cache.stats()["projection_entries"] == 1
            assert session not in load_sessions
            first_count = len(load_sessions)
            assert first_count == 2  # miss loader + validate_on_miss validator

            # Second call hits TTL cache (only 1 live revision validation read, not miss+load).
            second = await life._load_life_payload(session, now=now)
            assert second == first
            assert len(load_sessions) == first_count + 1
            assert session not in load_sessions

        # Case A: read_through raises SQLAlchemyError -> propagate, never retry on caller session.
        cache.invalidate_all()
        retry_calls = []

        async def raise_sa(sess, _key):
            retry_calls.append(sess)
            raise PendingRollbackError("simulated pending rollback")

        monkeypatch.setattr(life, "_load", raise_sa)
        async with db.get_db() as session:
            with pytest.raises(SQLAlchemyError):
                await life._load_life_payload(session, now=now)
            assert session not in retry_calls

        # Case B: invalidated connection (tx.is_active=True, conn.invalidated=True)
        # + non-SQLAlchemy error -> propagate, never retry on caller session.
        cache.invalidate_all()
        retry_calls.clear()

        async def raise_runtime(sess, _key):
            retry_calls.append(sess)
            raise RuntimeError("cache task exploded")

        monkeypatch.setattr(life, "_load", raise_runtime)
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            conn = await session.connection()
            await conn.invalidate()
            assert session.sync_session.get_transaction().is_active is True
            assert session_transaction_invalid(session) is True
            with pytest.raises(RuntimeError, match="cache task exploded"):
                await life._load_life_payload(session, now=now)
            assert session not in retry_calls
            await session.rollback()
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_visible_dialogue_refs_propagates_on_invalid_session(
    tmp_path, monkeypatch
):
    """_visible_dialogue_refs must propagate SQLAlchemyError / invalid session instead of returning set()."""
    db, src, companion, _soul, _hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch, full_context=True
    )
    context = companion.context
    domain = json.dumps(
        ["aiocqhttp", "default", SELF_ID, PERSONA, "FriendMessage", OWNER_ID],
        separators=(",", ":"),
    )
    try:
        monkeypatch.setattr(companion.journal, "is_diary_owner", lambda _e: True)
        monkeypatch.setattr(
            "astrbot.core.companion.desk_sources.unique_owner_domain",
            lambda _ctx, _persona: domain,
        )
        # Case A: SQLAlchemyError raised while using caller session -> propagate.
        monkeypatch.setattr(
            src,
            "read_many_in_session",
            AsyncMock(side_effect=PendingRollbackError("dialogue tx poisoned")),
        )
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            with pytest.raises(PendingRollbackError):
                await life._visible_dialogue_refs(
                    context, domain, [("m1", "r1")], session=session
                )
            await session.rollback()

        # Case B: non-SQLAlchemy error with invalidated connection -> propagate.
        async def fail_after_invalidate(sess, *_args, **_kwargs):
            conn = await sess.connection()
            await conn.invalidate()
            raise RuntimeError("cancelled during dialogue check")

        monkeypatch.setattr(src, "read_many_in_session", fail_after_invalidate)
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            with pytest.raises(RuntimeError, match="cancelled during dialogue check"):
                await life._visible_dialogue_refs(
                    context, domain, [("m1", "r1")], session=session
                )
            assert session_transaction_invalid(session) is True
            await session.rollback()
    finally:
        await db.engine.dispose()
