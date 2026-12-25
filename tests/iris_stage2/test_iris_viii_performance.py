"""Exercise status projections and vector reads through real host consumers."""

import asyncio
import time

import pytest
from sqlalchemy import event, select, update

from astrbot.core.db.po import CompanionVectorJob
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_retrieval import _indexed, _message
from tests.iris_stage2.test_live_retrieval import retrieval_runtime as retrieval_runtime


@pytest.mark.asyncio
async def test_status_projection(channels):
    c = channels
    c.page.plugin.services.scheduler = None
    c.page.plugin.tools = []
    statements = []
    event.listen(
        c.db.engine.sync_engine,
        "before_cursor_execute",
        lambda conn, cursor, sql, *a: statements.append(sql.lower()),
    )

    async def read(**query):
        code, payload = await call_real_page(c.page.status, query=query)
        assert code == 200
        return payload

    raw = "[0.1234567890123456," + "0.2345678901234567," * 4094 + "0.125]"
    async with c.db.get_db() as session:
        for k in range(137):
            session.add(
                CompanionVectorJob(
                    domain="test",
                    identity=str(k),
                    memory_id=str(k),
                    memory_revision=1,
                    provider_id="offline",
                    configuration_hash="route",
                    text_hash="synthetic",
                    state="complete",
                    values=raw.replace("0.125]", f"0.{k + 1}]"),
                    created_at=1,
                    updated_at=1,
                )
            )
        await session.commit()
    statements.clear()
    start = time.perf_counter()
    light = await read(projection="summary")
    print("SUMMARY_MS", round(1000 * (time.perf_counter() - start), 1))
    assert not any(
        "quick_check" in sql or "integrity-check" in sql or '."values"' in sql
        for sql in statements
    )
    assert "derived_index_health" not in light["records"]
    assert light["records"]["vector_jobs"]["complete"] == 137
    statements.clear()
    start = time.perf_counter()
    results = await asyncio.gather(*(read(projection="health") for _ in range(5)))
    print("FIVE_HEALTH_MS", round(1000 * (time.perf_counter() - start), 1))
    assert sum("quick_check" in sql for sql in statements) == 1
    assert sum('."values"' in sql for sql in statements) == 1
    health = results[0]["records"]["derived_index_health"]
    assert health["valid_vectors"] == 137 and health["state"] == "healthy"
    start = time.perf_counter()
    full = await read()
    print("WARM_FULL_MS", round(1000 * (time.perf_counter() - start), 1))
    assert len(c.db._companion_valid_vectors) == 137
    assert full["records"] == {**light["records"], "derived_index_health": health}
    async with c.db.get_db() as session:
        await session.execute(
            update(CompanionVectorJob)
            .where(CompanionVectorJob.identity == "1")
            .values(values="[0,false]")
        )
        await session.commit()
    bad = await read(projection="health")
    assert bad["records"]["derived_index_health"]["corrupted_vectors"] == 1
    statements.clear()
    await read(force_check="1", projection="summary")
    assert any("quick_check" in sql for sql in statements)
    assert (await call_real_page(c.page.status, username=None))[0] == 401


@pytest.mark.asyncio
async def test_vector_selection_excludes_old_coordinates(retrieval_runtime):
    ctx, db, _, _ = retrieval_runtime
    ev = await _message(ctx, db, "9301", "山野大桥附近有间木屋吗？")
    idx = await _indexed(ctx, db, ev)
    before = await idx.available(ev)
    async with db.get_db() as session:
        job = (await session.execute(select(CompanionVectorJob))).scalars().first()
        session.add(
            CompanionVectorJob(
                **{
                    **job.model_dump(),
                    "identity": "obsolete",
                    "memory_revision": job.memory_revision + 1,
                }
            )
        )
        await session.commit()
    loaded = []

    def observe(target, context):
        loaded.append(target.identity)

    event.listen(CompanionVectorJob, "load", observe)
    try:
        assert await idx.available(ev) == before
        assert "obsolete" not in loaded
    finally:
        event.remove(CompanionVectorJob, "load", observe)


@pytest.mark.asyncio
async def test_backfill_uses_only_current_validated_rows(
    retrieval_runtime, monkeypatch
):
    ctx, db, _, _ = retrieval_runtime
    ev = await _message(ctx, db, "9302", "我在山野大桥旁边画过一棵树。")
    await ctx.companion.remember(
        ev,
        await ctx.companion.prepare(ev),
        [
            {
                "key": "tree",
                "content": "我在山野大桥旁边画过一棵树。",
                "type": "event",
                "source_ids": ["9302"],
            }
        ],
    )
    ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
    idx = ctx.companion_vectors.indexer
    route = idx.vectors._route("embedding")
    await idx._backfill(ev, 8, route)
    rows = await idx.available(ev)
    assert len(rows) == 1
    async with db.get_db() as session:
        job = (await session.execute(select(CompanionVectorJob))).scalars().first()
        session.add(
            CompanionVectorJob(
                **{
                    **job.model_dump(),
                    "identity": "old",
                    "memory_revision": job.memory_revision + 1,
                }
            )
        )
        await session.commit()
    checks = []
    original = idx._valid_complete_values

    def validate(job, **kwargs):
        checks.append(job.identity)
        return original(job, **kwargs)

    monkeypatch.setattr(idx, "_valid_complete_values", validate)
    assert await idx._backfill(ev, 8, route) == []
    assert checks == []
    async with db.get_db() as session:
        await session.execute(
            update(CompanionVectorJob)
            .where(CompanionVectorJob.identity != "old")
            .values(values="[0,0,0]")
        )
        await session.commit()
    await idx._backfill(ev, 8, route)
    assert checks and "old" not in checks
    assert await idx.available(ev) == rows


@pytest.mark.asyncio
async def test_owner_card_matches_latest_scope_and_uses_two_reads(channels):
    from datetime import datetime, timezone

    from astrbot.core.companion import life
    from astrbot.core.db.po import CompanionHead

    now = datetime.now(timezone.utc)
    stamp = now.timestamp()
    async with channels.db.get_db() as session:
        for key, value in [
            (
                life._STATE_KEY,
                {
                    "current_activity": "reading",
                    "autonomous_fields": {"current_activity": stamp - 40},
                },
            ),
            (
                life._PRIVATE_STATE_KEY,
                {
                    "current_activity": "painting",
                    "field_stamps": {"current_activity": stamp - 20},
                },
            ),
        ]:
            life._write(session, key, None, value, stamp)
        await session.commit()
    queries = []

    def collect(conn, cursor, sql, *args):
        if sql.lstrip().lower().startswith("select") and "companion_" in sql.lower():
            queries.append(sql)

    event.listen(channels.db.engine.sync_engine, "before_cursor_execute", collect)
    first = await life.read_owner_activity_card(channels.db, now=now)
    print("OWNER_QUERIES", len(queries))
    assert first["current_activity"] == "painting", first
    assert len(queries) == 2
    async with channels.db.get_db() as session:
        head = await session.get(CompanionHead, life._PRIVATE_STATE_KEY)
        head.allowed = False
        await session.commit()
    assert (await life.read_owner_activity_card(channels.db, now=now))[
        "current_activity"
    ] == "reading"
