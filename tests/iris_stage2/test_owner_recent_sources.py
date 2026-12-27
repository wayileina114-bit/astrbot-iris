"""Compare both owner activity query plans with the complete scoped lookup."""

import json

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from astrbot.core.companion.life import _recent_owner_sources
from astrbot.core.db.po import SourceHead, SourceRevision


@pytest.mark.asyncio
async def test_dense_sparse_stale_legacy_and_fallback():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
            heads, revisions = [], []
            for i in range(2600):
                scope = "sparse" if i == 1 else "other" if i % 7 == 0 else "owner"
                key = {"scope": scope, "source_id": str(i), "revision": "current"}
                heads.append(dict(**key, allowed=i % 19 != 0, conflicted=i % 23 == 0))
                payload = {"source_kind": "platform_message", "occurred_at": i}
                if i % 11 == 0:
                    payload = {
                        "source_kind": "protocol_accepted",
                        "delivery_kind": "voice",
                    }
                elif i % 13 == 0:
                    payload["source_kind"] = "private_other"
                revisions.append(dict(**key, content=json.dumps(payload)))
                revisions.append(
                    dict(**{**key, "revision": "old"}, content="invalid JSON")
                )
            await conn.execute(SourceHead.__table__.insert(), heads)
            await conn.execute(SourceRevision.__table__.insert(), revisions)
        queries = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def record(conn, cur, sql, args, ctx, many):
            queries.append((sql, args))

        async with async_sessionmaker(engine)() as session:
            await session.execute(text("BEGIN"))
            for scope, limit, start, stop, expected_count in [
                ("owner", 60, 0, 2600, 2),
                ("owner", 256, 0, 2600, 2),
                ("owner", 60, 100, 150, 3),
                ("sparse", 60, 0, 2600, 2),
            ]:
                queries.clear()
                fast = await _recent_owner_sources(
                    session, (scope,), start, stop, limit
                )
                assert len(queries) == expected_count
                if scope == "owner":
                    sql, args = queries[1]
                    plan = await session.connection()
                    steps = (
                        await plan.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args)
                    ).all()
                    assert any("INTEGER PRIMARY KEY" in step[3] for step in steps)
                    assert not any("TEMP B-TREE" in step[3] for step in steps)
                full = await _recent_owner_sources(
                    session, (scope, "missing"), start, stop, limit
                )
                assert fast == full and fast
                assert all(r.scope == scope and r.revision == "current" for r in fast)
                if scope == "owner":
                    assert any("protocol_accepted" in r.content for r in fast)
    finally:
        await engine.dispose()
