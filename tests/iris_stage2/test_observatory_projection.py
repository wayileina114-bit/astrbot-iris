"""Offline projection equivalence, invalidation and privacy contracts."""

import asyncio

import pytest

from astrbot.core.companion.projection_timing import current_timing
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api as api
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_detail_contract import call_real_page

pytestmark = pytest.mark.asyncio


async def test_projection_counters_are_isolated(channels, caplog):
    async def observe(delay):
        with api._trace_projection_span("desk", origin="NOT_A_REAL_ORIGIN") as span:
            monitor = current_timing()
            assert monitor.request_id == span.req_id
            async with channels.db.get_db() as session:
                from sqlalchemy import text

                monitor.observe_session(session)
                await session.execute(text("SELECT 1"))
                await asyncio.sleep(delay)
                assert current_timing() is monitor
                assert monitor.values["sql_count"] == 1
        assert current_timing() is None
        return monitor

    caplog.set_level("INFO", logger=api.logger.name)
    a, b = await asyncio.gather(observe(0.32), observe(0))
    assert a is not b and a.request_id != b.request_id
    assert a.handle.cancelled() and b.handle.cancelled()
    assert "NOT_A_REAL_ORIGIN" not in caplog.text
    assert a.request_id in caplog.text and "sql_wall_ms" in caplog.text
    assert b.request_id not in caplog.text
    assert current_timing() is None


HOME = {"projection": "observatory", "origin": "companion_home"}


async def test_home_matches_full_without_private_payloads(channels, monkeypatch):
    page = channels.page
    assert (await call_real_page(page.page_desk_state, username=None, query=HOME))[
        0
    ] == 401
    await channels.drop("never-return-body")
    status, full = await call_real_page(page.page_desk_state)
    assert status == 200 and full["items"]
    assert full["unread_inbox"] == 1
    calls = []

    async def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("Unrelated REM graph requested")

    monkeypatch.setattr(page, "_projection_access", forbidden)
    status, summary = await call_real_page(page.page_desk_state, query=HOME)
    assert status == 200 and not calls
    assert set(summary) == {
        "ok",
        "unread_inbox",
        "mood",
        "sky_phase",
        "presence",
        "state_meta",
        "cat_posture",
        "obsession",
        "active_obsessions",
    }
    assert "never-return-body" not in str(summary)
    for key in summary:
        if key == "state_meta":
            assert summary[key]["status"] == full[key]["status"]
        elif key == "presence":
            assert summary[key] == {
                k: full[key][k] for k in ("status", "activity_kind")
            }
        else:
            assert summary[key] == full[key]


async def test_badge_dependency_path_includes_replies_and_ancestors():
    dream = {"id": "d", "kind": "dream_card"}
    note = {"id": "n", "kind": "note"}
    reply = {"id": "r", "kind": "cat_reply", "payload": {"reply_to": "n"}}
    ancestor = {"id": "a", "source_refs": [{"source_id": "d"}]}
    state = {"items": [note, reply, ancestor, dream]}
    assert not api._badge_needs_rem(state, {"n"})
    reply["source_refs"] = ["a"]
    assert api._badge_needs_rem(state, {"n"})
    reply["source_refs"] = []
    note["payload"] = {"source_refs": ["a"]}
    assert api._badge_needs_rem(state, {"n"})
    assert api._badge_needs_rem({"items": [note, note]}, {"n"})
    assert api._badge_needs_rem({"items": [{}] * 101}, {"n"})


async def test_summary_does_not_revive_a_dismissed_note(channels):
    page = channels.page
    key = await channels.drop("remove")
    _, full = await call_real_page(page.page_desk_state)
    note = next(i for i in full["items"] if i["id"] == key)
    code, _ = await call_real_page(
        page.page_desk_item_action,
        body={"action": "dismiss", "id": key, "version": note["version"]},
    )
    assert code == 200
    for params in (HOME, {}):
        status, response = await call_real_page(page.page_desk_state, query=params)
        assert status == 200 and response["unread_inbox"] == 0


async def test_pinned_sources_recheck_revisions_and_revocation(channels):
    import json

    from sqlalchemy import event, text

    from astrbot.core.companion import diary
    from astrbot.core.db.po import SourceHead

    domain = json.dumps(["aiocqhttp", "p", "self", "cat", "FriendMessage", "u"])
    scope = diary._domain_scope(domain)
    refs = [{"message_id": str(i), "revision": "exact"} for i in range(48)]
    async with channels.db.get_db() as session:
        session.add_all(
            [
                SourceHead(scope=scope, source_id=r["message_id"], revision="exact")
                for r in refs
            ]
        )
        await session.commit()

    queries = []

    def capture(_conn, _cursor, sql, *_):
        if "from source_heads" in sql.lower():
            queries.append(1)

    engine = channels.db.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with channels.db.get_db() as session:
            await session.execute(text("BEGIN"))
            channels.source.share_source_validation_rows(session)
            await channels.source._native_source_rows(
                session, scope, [r["message_id"] for r in refs]
            )
            assert len(queries) == 1
            assert await diary._sources_valid(session, domain, refs, {})
            assert not await diary._sources_valid(
                session, domain, [dict(refs[0], revision="wrong")], {}
            )
            assert len(queries) == 1
            assert not await diary._sources_valid(
                session, domain.replace('"u"', '"v"'), refs, {}
            )
            await session.rollback()
            assert diary._validation_rows(session, "native") is None
        async with channels.db.get_db() as session:
            head = await session.get(SourceHead, (scope, "0"))
            head.allowed = False
            await session.commit()
        async with channels.db.get_db() as session:
            await session.execute(text("BEGIN"))
            channels.source.share_source_validation_rows(session)
            assert not await diary._sources_valid(session, domain, refs, {})
    finally:
        event.remove(engine, "before_cursor_execute", capture)


async def test_decoded_revision_is_local_to_transaction(channels):
    from sqlalchemy import text

    from astrbot.core.companion.diary import _projection_revision
    from astrbot.core.db.po import CompanionRevision

    async with channels.db.get_db() as session:
        await session.execute(text("BEGIN"))
        channels.source.share_source_validation_rows(session)
        model = CompanionRevision(
            domain="a",
            kind="memory",
            entry_id="i",
            revision=1,
            payload='{"x":1}',
            source_refs="[]",
            created_at=0,
        )
        first = _projection_revision(session, model)
        assert _projection_revision(session, model) is first
        model.revision = 2
        model.payload = '{"x":2}'
        assert _projection_revision(session, model)[0]["x"] == 2
        await session.rollback()
        assert _projection_revision(session, model) is not first


async def test_ancestry_frontier_reads_once(channels):
    import json
    from types import SimpleNamespace

    from sqlalchemy import text

    from astrbot.core.companion.diary import DiaryRead

    domain = json.dumps(["aiocqhttp", "p", "self", "cat", "FriendMessage", "u"])
    batches = []

    class Store:
        async def list_dream_cards(self, persona_id, *, limit, dream_ids):
            assert persona_id == "cat"
            batches.append(list(dream_ids))
            return [{"dream_id": i, "source_memory_ids": ["x"]} for i in dream_ids]

    store = Store()
    records = [
        (
            SimpleNamespace(domain=domain),
            None,
            {"vitality_fact_ids": [f"dream:{i}"]},
            [],
        )
        for i in range(8)
    ]
    records.append(
        (
            records[0][0],
            None,
            {"vitality_fact_ids": ["dream:secret"], "sensitivity": "restricted"},
            [],
        )
    )
    async with channels.db.get_db() as session:
        await session.execute(text("BEGIN"))
        reader = DiaryRead()
        await reader.prime_diary_dreams(session, domain, "cat", records, store)
        for i in range(8):
            assert str(i) in await reader.load_dreams(domain, "cat", [str(i)], store)
        assert batches == [[str(i) for i in range(8)]]
        assert (domain, "x") in reader.heads
        assert not reader.checked


async def test_fact_batches_keep_missing_wrong_kind_and_persona_separate(
    tmp_path, monkeypatch
):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from astrbot.core.companion import diary

    path = tmp_path / "facts.db"
    store = SimpleNamespace(db_path=path)
    keys = [f"desk_note:{i}" for i in range(410)]
    assert diary._life_fact_source_refs(store, "a", keys[:1]) == {keys[0]: None}
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("create table life_facts(persona_id, event_id, kind, source_ref)")
        conn.executemany(
            "insert into life_facts values(?,?,?,?)",
            [("a", k, "desk_note", k) for k in keys[2:]]
            + [("b", keys[0], "desk_note", "private"), ("a", keys[1], "other", "bad")],
        )
        conn.commit()
    opened = []
    connect = sqlite3.connect

    def count(url, **opts):
        assert url.endswith("?mode=ro")
        opened.append(url)
        return connect(url, **opts)

    monkeypatch.setattr(sqlite3, "connect", count)
    refs = diary._life_fact_source_refs(store, "a", keys)
    assert len(opened) == 1
    assert refs[keys[0]] is False and refs[keys[1]] is False
    assert all(refs[k] == k for k in keys[2:])


async def test_real_rem_home_and_native_withdrawal(channels, monkeypatch):
    import json
    import time
    from statistics import median

    from sqlalchemy import event

    from astrbot.core.companion.soul.sleep_memory import scope_domain_hash
    from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceHead
    from tests.iris_stage2.test_qq_turn import (
        OWNER_DM,
        OWNER_ID,
        PERSONA,
        _make_qq_event,
        seed_real_source,
    )

    c = channels
    c.soul.context = c.ctx
    now = time.time()
    ev = _make_qq_event(
        c.ctx, OWNER_DM, message_id="seed", sender_id=OWNER_ID, text="synthetic"
    )
    rev = await seed_real_source(
        c.db,
        c.source,
        ev,
        "seed",
        sender_id=OWNER_ID,
        text="test",
        occurred_at=now - 1000,
    )
    keys = [f"{i + 1:064x}" for i in range(44)]
    dreams = [f"rem:{scope_domain_hash(OWNER_DM)}:bench{i}" for i in range(11)]
    async with c.db.get_db() as session:
        for i, key in enumerate(keys):
            kind = "memory" if i < 31 else "diary"
            attrs = {"domain": OWNER_DM, "kind": kind, "entry_id": key, "revision": 1}
            session.add(CompanionHead(**attrs))
            data = {"content": "test", "day": "2026-12-01"}
            if i >= 31:
                data["vitality_fact_ids"] = ["dream:" + dreams[(i - 31) % 8]]
            session.add(
                CompanionRevision(
                    **attrs,
                    created_at=now - 600,
                    payload=json.dumps(data),
                    source_refs=json.dumps([{"message_id": "seed", "revision": rev}]),
                )
            )
        await session.commit()

    def seed(conn):
        for i, did in enumerate(dreams):
            conn.execute(
                "INSERT INTO dream_cards (dream_id,persona_id,day_key,title,narrative,"
                "source_memory_ids_json,scope_tag,created_at,expires_at) "
                "VALUES (?,?,?,?,?,?,'owner_private',?,?)",
                (
                    did,
                    PERSONA,
                    "test",
                    "fixture",
                    "synthetic",
                    json.dumps(keys[:20] if i < 8 else keys),
                    now - 500 + i,
                    now + 5000,
                ),
            )

    await c.soul.store.run(seed)
    await c.drop("independent note")
    reads = []
    queries = []
    orig = c.soul.store.list_dream_cards

    async def counted(persona_id, *, limit, dream_ids=None, **kw):
        reads.append(len(dream_ids or ()))
        return await orig(persona_id, limit=limit, dream_ids=dream_ids, **kw)

    monkeypatch.setattr(c.soul.store, "list_dream_cards", counted)

    def count(*_):
        queries.append(1)

    event.listen(c.db.engine.sync_engine, "before_cursor_execute", count)
    try:
        for mode in ("full", "summary"):
            times = []
            for i in range(9):
                queries.clear()
                reads.clear()
                start = time.perf_counter()
                code, data = await call_real_page(
                    c.page.page_desk_state, query={} if mode == "full" else HOME
                )
                times.append((time.perf_counter() - start) * 1000)
                assert code == 200 and data["unread_inbox"] == 1
                if mode == "full":
                    assert len(data["dream_cards"]) == 3, (
                        reads,
                        len(data["dream_cards"]),
                    )
                else:
                    assert "dream_cards" not in data and not reads
            print(
                "BENCH",
                mode,
                "cold",
                round(times[0], 2),
                "median",
                round(median(times[1:]), 2),
                "max",
                round(max(times), 2),
                "sql",
                len(queries),
                "dream batches",
                reads,
            )
            if mode == "full":
                assert reads == [3, 8]
        async with c.db.get_db() as session:
            head = await session.get(SourceHead, (c.source._scope(ev), "seed"))
            head.allowed = False
            await session.commit()
        code, full = await call_real_page(c.page.page_desk_state)
        assert code == 200 and not full["dream_cards"]
        code, summary = await call_real_page(c.page.page_desk_state, query=HOME)
        assert code == 200 and summary["unread_inbox"] == full["unread_inbox"] == 1
    finally:
        event.remove(c.db.engine.sync_engine, "before_cursor_execute", count)


async def test_summary_ignores_pre_switch_response(channels, monkeypatch):
    page = channels.page
    await channels.drop("private")
    old = page._desk_owner_scope
    original = page._owner_presence
    changed = False

    async def switch(*args, **kwargs):
        nonlocal changed
        result = await original(*args, **kwargs)
        changed = True
        return result

    monkeypatch.setattr(page, "_owner_presence", switch)
    monkeypatch.setattr(
        page, "_desk_owner_scope", lambda: "other" if changed else old()
    )
    code, data = await call_real_page(page.page_desk_state, query=HOME)
    assert code in {403, 409, 503}
    assert not {"mood", "items", "unread_inbox", "presence"}.intersection(data)


async def test_replied_and_revoked_badges_match(channels):
    page = channels.page
    first = await channels.drop("one")
    await channels.drop("two")

    async def check():
        a, full = await call_real_page(page.page_desk_state)
        b, summary = await call_real_page(page.page_desk_state, query=HOME)
        assert a == b == 200
        assert summary["unread_inbox"] == full["unread_inbox"]
        return full["unread_inbox"]

    assert await check() == 2
    code, result = await call_real_page(
        page.page_desk_cat_reply, body={"note_id": first, "request_id": "badge-reply-1"}
    )
    assert code == 201
    assert await check() == 1
    code, _ = await call_real_page(
        page.page_desk_item_action,
        body={"action": "dismiss", "id": result["item"]["id"]},
    )
    assert code == 200
    await check()


async def test_expired_prefetch_and_persona_do_not_reuse_dreams():
    import time

    from astrbot.core.companion.diary import DiaryRead

    class Store:
        count = 0

        async def list_dream_cards(self, persona_id, *, limit, dream_ids):
            self.count += 1
            if persona_id == "other" or self.count > 1:
                return []
            return [{"dream_id": "id", "expires_at": time.time() - 1}]

    cache = DiaryRead()
    store = Store()
    await cache.load_dreams("domain", "cat", ["id"], store)
    assert not await cache.load_dreams("domain", "other", ["id"], store)
    assert not await cache.load_dreams("domain", "cat", ["id"], store)
    assert store.count == 3
