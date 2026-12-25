"""#66, #68. Run with -s and IRIS_LOAD_WARM_TURNS=34 for 102 warm samples per window.
Measures local ingress to final request, excluding any model response or QQ delivery.
"""

import asyncio
import json
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from astrbot.core.companion.life import list_life_entries
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.companion.vector_reads import CompanionVectorReads
from astrbot.core.external_qzone.drafts import HostQzoneDraftStore
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_autonomy_pipeline import _EVENING, OfflineOneBot
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_retrieval import LocalVectors
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
)


def _stats(samples):
    values = sorted(round(s, 2) for s in samples)
    return {
        "n": len(values),
        "longest_ms": values[-10:][::-1],
        **{
            f"p{q}": values[math.ceil(q * len(values) / 100) - 1]
            for q in (50, 95, 99)
            if q != 99 or len(values) >= 100
        },
    }


async def _pass(root, patch, loaded, warm):
    root.mkdir()
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(root, patch)
    ctx = companion.context
    ctx._db = db
    bot = OfflineOneBot(root)
    scheduler = bot.attach(companion, _EVENING.timestamp, sharing=False)
    ctx.companion_configuration["proactive"]["life_allow_qzone_draft"] = True

    async def selected(**kwargs):
        return PERSONA, ctx.persona_manager.selected_default_persona, False, False

    ctx.persona_manager.resolve_selected_persona = selected
    vector = LocalVectors()
    ctx.get_provider_by_id = {"offline-vector": vector}.get
    ctx.companion_configuration["memory"].update(
        {
            "retrieval": {
                "mode": "basic",
                "embedding_enabled": False,
                "embedding_provider_id": "offline-vector",
            },
            "retrieval_advanced": {
                "embedding_backfill_enabled": True,
                "embedding_backfill_batch_size": 8,
            },
        }
    )
    ctx.companion_vectors = vectors = CompanionVectorReads(ctx)
    idx = vectors.indexer
    events = VitalityEventStore(soul.store.db_path)
    hooks.vitality_event_store = events
    patch.setattr(desk_mri_api, "_desk_directory", lambda: root / "desk")
    plugin = SimpleNamespace(
        context=ctx,
        tools=[],
        services=SimpleNamespace(hooks=hooks, scheduler=scheduler),
    )
    page = plugin.page_api = CompanionPageApi(plugin)
    auto = SimpleNamespace(_active=True, _closed=False)
    pub = SimpleNamespace(
        context=ctx,
        automation=auto,
        service=SimpleNamespace(_active=True, automation=auto),
        actions=SimpleNamespace(),
    )
    pub.drafts = HostQzoneDraftStore(pub)
    now = datetime(2030, 1, 15, 12, tzinfo=timezone.utc).timestamp()
    entered, release = asyncio.Event(), asyncio.Event()
    windows = [OWNER_DM] + [
        GROUP_WIN.replace('"300"', f'"{300 + i}"') for i in range(5)
    ]
    times = []
    jobs = []
    finished = []
    milestones = {}

    def complete(kind):
        finished.append(kind)
        milestones.setdefault(kind, round((time.perf_counter() - enqueued) * 1000, 2))

    def event(i, n):
        e = _make_qq_event(
            ctx,
            windows[i],
            message_id=str(100000 + i + 10 * n),
            sender_id=OWNER_ID if not i else str(500 + i),
            text="山野大桥附近的小屋呢？",
        )
        e.message_obj.raw_message["time"] = int(time.time())
        return e

    async def turn(i, n):
        e = event(i, n)
        start = time.perf_counter()
        receipt = await sources.record(sources.freeze(e))
        assert receipt["state"] == "recorded", receipt
        req = ProviderRequest(
            prompt=e.get_message_str(),
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
        )
        await hooks.prepare(e, req)
        elapsed = (time.perf_counter() - start) * 1000
        view = e.get_extra("_companion_turn_view")
        assert view.scope.viewer_kind == ("group" if i else "owner_private")
        assert ("PRIVATE_LOAD" in _request_evidence_text(req)) == (not i)
        return elapsed

    async def model(system, prompt):
        entered.set()
        await release.wait()
        return json.dumps({"diary": {"title": "纸船", "content": "今天画了一艘纸船。"}})

    async def write_diary():
        result = await companion.consolidator.write_missing_diary(
            event(0, warm + 11), now=now, llm_call=model
        )
        assert (
            result["state"] == "completed"
            and result["diary"][0]["state"] == "committed"
        ), result
        [saved] = await companion.read_diary(event(0, warm + 11), day="2030-01-14")
        assert saved["vitality_fact_ids"] == ["draw-1"]
        complete("diary")

    async def desk():
        status, body = await call_real_page(page.page_desk_state)
        assert status == 200 and "error" not in body, body
        complete("desk")

    async def background(e):
        outcome = await scheduler.run_once()
        assert outcome == "daily_moment", outcome
        [entry] = await list_life_entries(db)
        assert entry["outcome"] == "completed"
        complete("life")

        async def draft():
            return await pub.drafts.draft_for_life(
                "收好画笔", source_entry_id=entry["entry_id"], now=_EVENING.timestamp()
            )

        receipt = await draft()
        assert (
            receipt["state"] == "acknowledged" and receipt["draft_state"] == "pending"
        ), receipt
        assert await draft() == receipt
        complete("qzone")
        rebuild = await idx.rebuild_scope(e)
        assert rebuild["state"] == "rebuilt" and rebuild["integrity"]["fts_ok"]
        task = idx.schedule_backfill(e)
        assert task is not None
        receipts = await task
        assert receipts == [{"state": "complete"}], receipts
        assert {row["memory_id"] for row in await idx.available(e)} == expected
        complete("backfill")

    try:
        assert events.record_fact(
            LifeFact(
                "draw-1",
                PERSONA,
                now - 86400,
                "drawing_done",
                "art-1",
                "画完了窗边的纸船",
            )
        )
        seed = event(0, warm + 10)
        assert (await sources.record(sources.freeze(seed)))["state"] == "recorded"
        saved_rows = await companion.remember(
            seed,
            await companion.prepare(seed),
            [
                {
                    "type": "fact",
                    "key": "house",
                    "content": "山野大桥附近的小屋 PRIVATE_LOAD",
                    "source_ids": [seed.message_obj.message_id],
                }
            ],
            automatic=False,
        )
        expected = {row["memory_id"] for row in saved_rows}
        assert len(expected) == 1
        ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
        enqueued = time.perf_counter()
        if loaded:
            jobs.append(asyncio.create_task(write_diary()))
            await asyncio.wait_for(entered.wait(), 5)
            jobs.append(asyncio.create_task(background(event(0, warm + 12))))
        for n in range(warm + 1):
            wave = [asyncio.create_task(turn(i, n)) for i in range(6)]
            if loaded:
                wave.append(asyncio.create_task(desk()))
            jobs.extend(wave)
            values = await asyncio.wait_for(asyncio.gather(*wave), 10)
            times.append(values[:6])
            if loaded and n == 0:
                assert not jobs[0].done()
                # All six independent writes completed during the diary model wait.
                milestones["diary_model_wait_end"] = round(
                    (time.perf_counter() - enqueued) * 1000, 2
                )
                release.set()
        if loaded:
            await asyncio.wait_for(asyncio.gather(*jobs[:2]), 10)
            assert not bot.sends
            counts = {kind: finished.count(kind) for kind in sorted(set(finished))}
            assert counts == {
                "desk": warm + 1,
                "diary": 1,
                "life": 1,
                "qzone": 1,
                "backfill": 1,
            }
            print(
                "IRIS_PROGRESS",
                json.dumps(
                    {
                        "completed": counts,
                        "first_observed_ms": milestones,
                        "cancelled": sum(job.cancelled() for job in jobs),
                        "missed_life": 1 - counts["life"],
                    }
                ),
            )
        return times, finished
    finally:
        release.set()
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await scheduler.close()
        await vectors.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


def test_saturated_executor_slow_read_and_connection_fallback(tmp_path, monkeypatch):
    """Force real contention. The disk stall is injected inside a worker-side SQLite function."""
    store = SoulStateStore(tmp_path / "contention.db")
    path = tmp_path / "payload"
    path.write_bytes(b"42")
    stamp = time.perf_counter
    costs = {}

    async def exercise():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        await store.run(lambda c: c.execute("CREATE TABLE pressure (value INTEGER)"))
        await store.run(lambda c: c.execute("INSERT INTO pressure VALUES (42)"))
        writer = store._conn
        waiting = asyncio.Event()
        gate = threading.Event()
        reading = asyncio.Event()
        release_io = threading.Event()

        def occupy():
            loop.call_soon_threadsafe(waiting.set)
            assert gate.wait(4)

        def slow_read(conn):
            assert conn is not writer
            costs["queue_ms"] = (stamp() - start) * 1000

            def file_length():
                loop.call_soon_threadsafe(reading.set)
                assert release_io.wait(4)
                return int(path.read_bytes())

            conn.create_function("delayed_file", 0, file_length)
            began = stamp()
            answer = conn.execute(
                "SELECT value FROM pressure WHERE value=delayed_file()"
            ).fetchone()[0]
            costs["file_wait_ms"] = (stamp() - began) * 1000
            return answer

        busy = loop.run_in_executor(None, occupy)
        await asyncio.wait_for(waiting.wait(), 2)
        start = stamp()
        request = asyncio.create_task(store.run_readonly(slow_read))
        try:
            await asyncio.sleep(0.03)
            assert not request.done() and not reading.is_set()
            ran = threading.Event()
            cancelled = asyncio.create_task(store.run_readonly(lambda c: ran.set()))
            await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            gate.set()
            await asyncio.wait_for(reading.wait(), 2)
            await asyncio.sleep(0.03)
            assert not request.done()
            release_io.set()
            assert await asyncio.wait_for(request, 2) == 42
        finally:
            gate.set()
            release_io.set()
            await busy
        # Wait behind all prior submissions before checking for a cancelled read.
        await asyncio.to_thread(lambda: None)
        assert not ran.is_set()
        assert costs["queue_ms"] >= 20 and costs["file_wait_ms"] >= 20

        failed = asyncio.Event()
        connect = sqlite3.connect

        def unavailable(name, *args, **kwargs):
            if name == store.db_path.resolve().as_uri() + "?mode=ro":
                loop.call_soon_threadsafe(failed.set)
                raise sqlite3.OperationalError("unable to open database file")
            return connect(name, *args, **kwargs)

        def fetch(c):
            return c is writer, c.execute("SELECT value FROM pressure").fetchone()[0]

        def fallback(c):
            assert c is writer and c.in_transaction
            costs["fallback_lock_ms"] = (stamp() - began) * 1000
            result = fetch(c)
            # A write made inside the fallback read must never commit.
            c.execute("UPDATE pressure SET value=0")
            return result

        with store._lock:
            assert await asyncio.wait_for(store.run_readonly(fetch), 2) == (False, 42)
            with monkeypatch.context() as p:
                p.setattr(sqlite3, "connect", unavailable)
                began = stamp()
                pending = asyncio.create_task(store.run_readonly(fallback))
                await asyncio.wait_for(failed.wait(), 2)
                await asyncio.sleep(0.03)
                assert not pending.done()
        assert await asyncio.wait_for(pending, 2) == (True, 42)
        assert not writer.in_transaction and costs["fallback_lock_ms"] >= 20
        assert await store.run_readonly(fetch) == (False, 42)
        await store.run(lambda c: c.execute("UPDATE pressure SET value=43"))
        assert await store.run_readonly(fetch) == (False, 43)
        print(
            "IRIS_LOAD sqlite_ro_open_failure",
            json.dumps({k: round(v, 2) for k, v in costs.items()}),
        )

    try:
        asyncio.run(exercise())
    finally:
        store.close()


@pytest.mark.asyncio
async def test_five_groups_owner_and_life(tmp_path, monkeypatch):
    warm = max(1, int(os.environ.get("IRIS_LOAD_WARM_TURNS", "2")))
    result = {False: [], True: []}
    for rep in range(3):
        for loaded in (not bool(rep % 2), bool(rep % 2)):
            with monkeypatch.context() as patch:
                times, finished = await asyncio.wait_for(
                    _pass(tmp_path / f"r{rep}-{loaded}", patch, loaded, warm),
                    30 + 10 * warm,
                )
            result[loaded].append(times)
            print(
                "IRIS_ROUND",
                rep,
                loaded,
                len(finished),
                _stats([s for wave in times[1:] for s in wave]),
            )
    regressions = {}
    for label, indices in (("owner", [0]), ("groups", range(1, 6)), ("all", range(6))):
        for cold in (True, False):
            stats = [
                _stats(
                    [
                        wave[i]
                        for rep in result[mode]
                        for n, wave in enumerate(rep)
                        if (n == 0) == cold
                        for i in indices
                    ]
                )
                for mode in (False, True)
            ]
            enforce = not cold and min(row["n"] for row in stats) >= 100
            within = stats[1]["p95"] <= stats[0]["p95"] * 1.1 if enforce else None
            if within is False:
                regressions[label] = (stats[0]["p95"], stats[1]["p95"])
            print(
                "IRIS_LOAD",
                label,
                "cold" if cold else "warm",
                json.dumps(
                    {
                        "baseline": stats[0],
                        "loaded": stats[1],
                        "warm_p95_within_10pct": within,
                        "p95_ratio": round(
                            stats[1]["p95"] / max(stats[0]["p95"], 0.01), 3
                        ),
                    }
                ),
            )
    assert not regressions, f"Warm p95 exceeded +10% (baseline, loaded): {regressions}"


@pytest.mark.asyncio
async def test_warm_group_violation_fails_even_when_owner_metrics_pass(
    tmp_path, monkeypatch, capsys
):
    """A regression in one population cannot be hidden by a green summary."""
    from tests.iris_stage2 import test_live_load

    async def known_violation(root, patch, loaded, warm):
        return [[100, *([111 if loaded else 100] * 5)] for _ in range(warm + 1)], []

    monkeypatch.setenv("IRIS_LOAD_WARM_TURNS", "34")
    monkeypatch.setattr(test_live_load, "_pass", known_violation)
    with pytest.raises(AssertionError, match="groups"):
        await test_live_load.test_five_groups_owner_and_life(tmp_path, monkeypatch)
    assert '"warm_p95_within_10pct": false' in capsys.readouterr().out


@pytest.mark.asyncio
async def test_source_first_write_and_concurrent_retries_keep_tombstones(tmp_path):
    """Read live SQL instead of assuming a fast path from the receipt."""
    from dataclasses import replace

    from sqlalchemy import event as sql_events

    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.source_manager import SourceManager, SourceObservation

    db = SQLiteDatabase(str(tmp_path / "source.db"))
    await db.initialize()
    sources = SourceManager(db)
    sql = []

    def collect(connection, cursor, statement, parameters, context, many):
        sql.append(" ".join(statement.casefold().split()))

    observation = sources.freeze(
        _make_qq_event(
            SimpleNamespace(companion=SimpleNamespace(domain=lambda e: OWNER_DM)),
            OWNER_DM,
            message_id="878",
            sender_id=OWNER_ID,
            text="山茶花",
        )
    )
    assert observation.operation == "record"
    engine = db.engine.sync_engine
    sql_events.listen(engine, "before_cursor_execute", collect)
    try:
        receipt = await sources.record(observation)
        assert receipt["state"] == "recorded"
        recorded_sql = list(sql)
        copies = await asyncio.gather(*(sources.record(observation) for _ in range(6)))
        assert {copy["state"] for copy in copies} == {"duplicate"}
        import hashlib

        changed = observation.content.replace("山茶花", "木槿花")
        assert changed != observation.content
        conflict = replace(
            observation,
            content=changed,
            revision=hashlib.sha256(changed.encode()).hexdigest(),
        )
        assert (await sources.record(conflict))["state"] == "ambiguous"
        assert (await sources.record(observation))["state"] == "ambiguous"
        revoke = SourceObservation(observation.scope, "878", "revoke")
        assert (await sources.record(revoke))["state"] == "revoked"
        assert (await sources.record(observation))["state"] == "revoked"
        fresh = replace(revoke, source_id="879")
        await asyncio.gather(sources.record(fresh), sources.record(fresh))
        assert (await sources.record(fresh))["state"] == "revoked"
        print("IRIS_NEW_SOURCE_STATEMENTS", len(recorded_sql))
        assert sum("insert into source_" in query for query in recorded_sql) == 2
        assert not any(
            "update source_heads" in query or "from source_heads" in query
            for query in recorded_sql
        )
    finally:
        sql_events.remove(engine, "before_cursor_execute", collect)
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_repeated_file_sqlite_read_fanout_reuses_workers(tmp_path):
    """The same simultaneous fan-out should not keep rebuilding SQLite workers."""
    from sqlalchemy import event as sql_events
    from sqlalchemy import text

    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "fanout.db"))
    await db.initialize()
    engine = db.engine.sync_engine
    created = 0

    def count(*args):
        nonlocal created
        created += 1

    sql_events.listen(engine, "connect", count)

    async def query(barrier):
        async with db.get_db() as session:
            assert await session.scalar(text("SELECT 1")) == 1
            await barrier.wait()

    async def burst():
        barrier = asyncio.Barrier(12)
        async with asyncio.timeout(6):
            await asyncio.gather(*(query(barrier) for _ in range(12)))

    try:
        await burst()
        first = created
        await burst()
        print("IRIS_CONNECTIONS", first, created - first)
        assert created == first
    finally:
        sql_events.remove(engine, "connect", count)
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_memory_sqlite_connections_still_share_one_database():
    from sqlalchemy import text

    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(":memory:")
    try:
        async with db.engine.begin() as conn:
            await conn.execute(text("CREATE TABLE probe (n INTEGER)"))
            await conn.execute(text("INSERT INTO probe VALUES (17)"))
        async with db.engine.connect() as first, db.engine.connect() as second:
            for conn in (first, second):
                assert await conn.scalar(text("SELECT n FROM probe")) == 17
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [False, True])
async def test_turn_life_reads_current_snapshots_in_one_query(tmp_path, owner):
    from sqlalchemy import event

    from astrbot.core.companion import life
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "live.db"))
    await db.initialize()
    now = datetime(2030, 1, 14, 14, 0, tzinfo=timezone.utc)
    stamp = now.timestamp()
    domain = "owner" if owner else "group"
    group_key = ("group", "life_state", "current")
    queries = []

    def collect(conn, cursor, sql, values, ctx, many):
        if sql.lstrip().lower().startswith("select"):
            queries.append((sql, values))

    try:
        async with db.get_db() as session:
            for key, value in [
                (
                    life._STATE_KEY,
                    {"location": "湖畔", "autonomous_fields": {"location": stamp - 40}},
                ),
                (
                    life._PRIVATE_STATE_KEY,
                    {"location": "私人花房", "field_stamps": {"location": stamp - 20}},
                ),
                (
                    group_key,
                    {"fields": {"location": {"value": "群里的阁楼", "at": stamp - 15}}},
                ),
                (
                    ("other", "life_state", "current"),
                    {"fields": {"location": {"value": "别的群", "at": stamp - 10}}},
                ),
            ]:
                life._write(session, key, None, value, stamp)
            await session.commit()
        event.listen(db.engine.sync_engine, "before_cursor_execute", collect)

        async def read():
            queries.clear()
            prompt, state = await life.load_chat_life_inputs(
                db, {}, now=now, domain=domain, owner_private=owner, render_prompt=False
            )
            assert not prompt and "别的群" not in str(state)
            return state["location"]

        assert await read() == ("私人花房" if owner else "群里的阁楼")
        initial = list(queries)
        async with db.get_db() as session:
            head = await session.get(
                life.CompanionHead, life._PRIVATE_STATE_KEY if owner else group_key
            )
            head.allowed = False
            await session.commit()
        # In groups, a newer private move hides the stale public location
        # without borrowing the new private location.
        assert await read() == ("湖畔" if owner else "")
        async with db.get_db() as session:
            head, _ = await life._load(session, life._STATE_KEY)
            life._write(
                session,
                life._STATE_KEY,
                head,
                {"location": "灯塔", "autonomous_fields": {"location": stamp}},
                stamp + 1,
            )
            await session.commit()
        assert await read() == "灯塔"
        if not owner:
            assert life._PRIVATE_LIFE_DOMAIN not in str(initial[0])
            assert "json_extract" in initial[-1][0]
        print("IRIS_LIFE_READ", owner, len(initial), len(queries))
        # In addition to the snapshot, resolve the latest private overlay
        # for the owner or just the private activity clocks for groups.
        assert len(initial) == len(queries) == 2
    finally:
        await db.engine.dispose()
