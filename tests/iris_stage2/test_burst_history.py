"""Private debounce consumes a parse once and never carries an authorization."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import event as sql_event

from astrbot.core.companion import burst_history as burst
from astrbot.core.companion.participation import DirectAdmission
from astrbot.core.db.po import ConversationV2
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_type import MessageType


def _enabled():
    return {"memory": {"retrieval_advanced": {"private_history_preparse": True}}}


@pytest.mark.asyncio
async def test_preview_is_exact_scoped_and_one_use(tmp_path):
    if sqlite3.sqlite_version_info < (3, 43):
        pytest.skip("SQLite lacks octet_length")
    db = SQLiteDatabase(str(tmp_path / "burst.db"))
    manager = SimpleNamespace(
        db=db, session_conversations={"umo": "cid"}, session_generation=lambda _: 1
    )
    hooks = SimpleNamespace(active=True)
    ctx = SimpleNamespace(
        companion_hooks=hooks,
        companion_configuration=_enabled(),
        conversation_manager=manager,
        companion=SimpleNamespace(database=db),
        sources=SimpleNamespace(_scope=lambda _: "window"),
    )
    domain = json.dumps(
        ["aiocqhttp", "plat", "self", "persona", "FriendMessage", "owner"]
    )
    ctx.companion.journal = SimpleNamespace(
        is_diary_owner=lambda _: True,
        authority=SimpleNamespace(domain=lambda _: domain),
    )
    turn = SimpleNamespace(
        invalidated=False,
        context_id=id(ctx),
        viewer_kind="owner_private",
        owner_domain=domain,
        scope="window",
        scope_epoch=0,
        auth_generation=0,
        trace_persona_id="persona",
        persona_id="persona",
        conversation_id="cid",
    )
    extras = {
        "_companion_turn_ctx": turn,
        "_trace_persona_id": "persona",
        "_companion_direct_admission": DirectAdmission(
            hooks, "window", "umo", "msg", "rev", "owner", object()
        ),
    }
    event = SimpleNamespace(
        get_extra=extras.get,
        unified_msg_origin="umo",
        get_sender_id=lambda: "owner",
        message_obj=SimpleNamespace(
            message_id="msg",
            raw_message={
                "user_id": "owner",
                "self_id": "self",
                "sub_type": "friend",
                "message_type": "private",
                "post_type": "message",
            },
        ),
        get_group_id=lambda: "",
        get_self_id=lambda: "self",
        get_message_type=lambda: MessageType.FRIEND_MESSAGE,
        get_platform_id=lambda: "plat",
        is_stopped=lambda: False,
    )
    try:
        async with db.get_db() as session:
            session.add(
                ConversationV2(
                    conversation_id="cid",
                    platform_id="plat",
                    user_id="umo",
                    persona_id="persona",
                    content=[{"content": "x" * 17000}],
                )
            )
            await session.commit()
        _, raw = await db.get_conversation_with_history_json("cid")
        fresh = SimpleNamespace(
            cid="cid",
            user_id="umo",
            platform_id="plat",
            persona_id="persona",
            history=raw,
        )
        statements = []

        @sql_event.listens_for(db.engine.sync_engine, "before_cursor_execute")
        def record(conn, cursor, statement, params, ctx, many):
            statements.append(statement)

        async def wait():
            await asyncio.wait_for(done.wait(), timeout=3)

        done = asyncio.Event()
        original = burst._prepare

        async def prepare(*args):
            try:
                return await original(*args)
            finally:
                done.set()

        from unittest.mock import patch

        with patch.object(burst, "_prepare", prepare):
            preview = await burst.wait_with_private_history(event, ctx, wait())
        expected = preview.parsed
        assert expected == json.loads(raw)
        assert burst.current_history(event, ctx, fresh, preview) is expected
        assert burst.current_history(event, ctx, fresh, preview) is not expected
        preview = await burst._prepare(event, ctx)
        fresh.history = "[]"
        assert burst.current_history(event, ctx, fresh, preview) == []
        fresh.history = raw
        for field, drift in [
            ("persona_id", "other"),
            ("cid", "other"),
            ("user_id", "other"),
            ("platform_id", "other"),
        ]:
            preview = await burst._prepare(event, ctx)
            previous = getattr(fresh, field)
            setattr(fresh, field, drift)
            assert preview.consume(event, ctx, fresh) is None
            setattr(fresh, field, previous)
        preview = await burst._prepare(event, ctx)
        extras["_companion_group_pending_inputs"] = [object()]
        assert preview.consume(event, ctx, fresh) is None
        extras.pop("_companion_group_pending_inputs")
        preview = await burst._prepare(event, ctx)
        ctx.companion.journal.is_diary_owner = lambda _: False
        assert preview.consume(event, ctx, fresh) is None
        assert await burst._prepare(event, ctx) is None
        ctx.companion.journal.is_diary_owner = lambda _: True
        preview = await burst._prepare(event, ctx)
        ctx.companion.history = SimpleNamespace(
            _read_cache=SimpleNamespace(scope_epoch=lambda _: 1)
        )
        assert preview.consume(event, ctx, fresh) is None
        ctx.companion.history = None
        preview = await burst._prepare(event, ctx)
        turn.invalidated = True
        assert preview.consume(event, ctx, fresh) is None
        assert statements and all(s.startswith("SELECT") for s in statements)
        statements.clear()
        assert await burst._prepare(event, ctx) is None
        turn.invalidated = False
        turn.viewer_kind = "group"
        assert await burst._prepare(event, ctx) is None
        assert not statements
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_wait_owns_and_drains_the_optional_reader(monkeypatch, cancel):
    ctx = SimpleNamespace(companion_configuration=_enabled())
    started, closed = asyncio.Event(), asyncio.Event()

    async def pending(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(burst, "_prepare", pending)

    async def wait():
        await started.wait()
        if cancel:
            raise asyncio.CancelledError

    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await burst.wait_with_private_history(None, ctx, wait())
    else:
        assert await burst.wait_with_private_history(None, ctx, wait()) is None
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "true", "false", 1, False])
async def test_default_path_only_waits(monkeypatch, value):
    from unittest.mock import AsyncMock

    prepare = AsyncMock()
    wait = AsyncMock()
    monkeypatch.setattr(burst, "_prepare", prepare)
    cfg = (
        {}
        if value is None
        else {"memory": {"retrieval_advanced": {"private_history_preparse": value}}}
    )
    ctx = SimpleNamespace(companion_configuration=cfg)
    assert await burst.wait_with_private_history(None, ctx, wait()) is None
    wait.assert_awaited_once()
    prepare.assert_not_awaited()
