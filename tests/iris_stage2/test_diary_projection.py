"""Exercise the actual diary reader and the compiled console bridge."""

import json

import pytest
from sqlalchemy import event

from astrbot.core.companion import diary
from astrbot.core.companion.soul.sleep_memory import scope_domain_hash
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceHead,
    SourceHead,
)
from tests.iris_stage2.test_live_console import host  # noqa: F401
from tests.iris_stage2.test_qq_turn import build_real_qq_runtime


@pytest.mark.asyncio
async def test_diamond_and_revoked_leaf(tmp_path, monkeypatch):
    db, *_ = await build_real_qq_runtime(tmp_path, monkeypatch)
    domain = json.dumps(["aiocqhttp", "p", "self", "cat", "FriendMessage", "u"])
    scope = diary._domain_scope(domain)
    ids = [f"{i:064x}" for i in range(9)]
    edges = {str(i): ids[:i] for i in range(1, len(ids))}
    requested = []

    class Store:
        async def list_dream_cards(self, persona_id, *, limit, dream_ids):
            requested.extend(dream_ids)
            return [{"dream_id": d, "source_memory_ids": edges[d]} for d in dream_ids]

        def close(self):
            pass

    monkeypatch.setattr(diary, "SoulStateStore", Store)
    async with db.get_db() as session:
        for i, ident in enumerate(ids):
            attrs = {
                "domain": domain,
                "kind": "diary",
                "entry_id": ident,
                "revision": 1,
            }
            session.add(CompanionHead(**attrs))
            session.add(SourceHead(scope=scope, source_id=f"s{i}", revision="v1"))
            session.add(
                CompanionRevision(
                    **attrs,
                    created_at=float(i),
                    source_refs=json.dumps([{"message_id": f"s{i}", "revision": "v1"}]),
                    payload=json.dumps(
                        {
                            "content": "body",
                            "day": "2026-01-01",
                            "vitality_fact_ids": [f"dream:{i}"] if i else [],
                        }
                    ),
                )
            )
        await session.commit()
    queries = []

    @event.listens_for(db.engine.sync_engine, "before_cursor_execute")
    def count(conn, cursor, stmt, *args):
        queries.append(stmt.split()[0])

    async def read():
        return (await diary.read_panel_diary(db, ids[-1], expected_revision=1))["state"]

    try:
        assert await read() == "available"
        assert sorted(requested) == sorted(edges)
        assert queries.count("SELECT") < 25
        edges["1"] = [ids[-1]]
        assert await read() != "available"
        edges["1"] = ids[:1]
        assert await read() == "available"
        async with db.get_db() as session:
            leaf = await session.get(SourceHead, (scope, "s0"))
            leaf.allowed = False
            await session.commit()
        assert await read() != "available"
        assert not any(
            d["entry_id"] in ids
            for d in (await diary.read_panel_diaries(db))["diaries"]
        )
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [360, 1152])
async def test_current_views(host, width, tmp_path):  # noqa: F811
    await host.set_viewport_size({"width": width, "height": 740})
    await host.route(
        "**/api/plugin/page/bridge-sdk.js",
        lambda route: route.fulfill(path="astrbot/dashboard/plugin_page_bridge.js"),
    )
    await host.evaluate(
        """()=>{const f=document.createElement('iframe');f.src='/companion/index.html';document.body.appendChild(f)}"""
    )
    await host.wait_for_function("calls.length>0")
    await host.evaluate(
        "Object.assign(replies['page/mri/snapshot'],{stats:{},cache_hit:[],latency:[],mood_curve:[],genes:[],dream_cards:[]})"
    )
    f = host.frames[1]
    for label, path in [
        ("共享书桌", "page/desk/state"),
        ("潜意识 MRI", "page/mri/snapshot"),
    ]:
        await f.locator(f'.nso-nav button[title^="{label}"]').click(timeout=5500)
        await host.wait_for_function("key=>calls.some(x=>x.endpoint===key)", arg=path)

    await host.evaluate(
        """()=>{hold.push('page/memory/diaries/detail'); replies['page/memory/diaries']={state:'available',diaries:['a','b','c'].map((id,i)=>({entry_id:id,revision:1,title:id,date:'2026-12-1'+i,kind:'current'}))}}"""
    )
    await f.locator('.nso-nav button[title^="手札典籍"]').click()
    await host.wait_for_function("pending.length===1")
    await host.evaluate(
        "answer(pending.shift().requestId,{state:'available',text:'aaa_SECRET_A'})"
    )
    await f.locator(".dy-body").get_by_text("aaa_SECRET_A").wait_for()
    await host.emulate_media(reduced_motion="no-preference")
    items = f.locator(".dy-item")
    await items.nth(1).evaluate("b=>{b.click();b.click()}")
    await host.wait_for_function("pending.length===1")
    assert await items.nth(1).get_attribute("aria-busy") == "true"
    await items.nth(2).click()
    await host.wait_for_function("pending.length===2")
    await host.evaluate(
        "answer(pending.pop().requestId,{state:'available',text:'ccc_NEW_C'});answer(pending.pop().requestId,{state:'available',text:'bbb_SECRET_B'})"
    )
    await f.locator(".dy-body").wait_for(state="attached")
    # Immediately after entry switch (no animation wait), strictly one .dy-body exists
    # and the previous diary body must not linger in DOM text or accessibility tree.
    switch_state = await f.evaluate(
        """() => ({
            count: document.querySelectorAll('.dy-body').length,
            text: document.body.textContent || '',
            dyText: document.querySelector('.dy-body')?.textContent || '',
            overflow: document.documentElement.scrollWidth <= innerWidth,
        })"""
    )
    assert switch_state["count"] == 1, switch_state
    assert switch_state["dyText"] == "ccc_NEW_C"
    assert "aaa_SECRET_A" not in switch_state["text"]
    assert "bbb_SECRET_B" not in switch_state["text"]
    assert switch_state["overflow"]
    assert "aaa_SECRET_A" not in await f.locator(".dy-reader").aria_snapshot()
    await host.screenshot(path=tmp_path / f"diary{width}.png")

    # Returning unavailable must unmount .dy-body immediately without waiting 220ms.
    await items.nth(2).click()
    await host.wait_for_function("pending.length===1")
    await host.evaluate("answer(pending.pop().requestId,{state:'unavailable'})")
    await f.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    revoked_state = await f.evaluate(
        """() => ({
            count: document.querySelectorAll('.dy-body').length,
            text: document.body.textContent || '',
        })"""
    )
    assert revoked_state["count"] == 0, revoked_state
    assert "ccc_NEW_C" not in revoked_state["text"]
    assert "ccc_NEW_C" not in await f.locator(".dy-reader").aria_snapshot()

    # Role/account change via iris:auth-changed must clear the active diary immediately,
    # and a non-owner unavailable response must leave zero diary bodies rendered.
    await items.nth(0).click()
    await host.wait_for_function("pending.length===1")
    await host.evaluate(
        "answer(pending.pop().requestId,{state:'available',text:'ddd_ROLE_SECRET'})"
    )
    await f.locator(".dy-body").get_by_text("ddd_ROLE_SECRET").wait_for()
    await host.evaluate(
        """() => {
            replies['page/memory/diaries'] = {state: 'unavailable', diaries: []};
            send({kind: 'auth_changed', reason: 'role_switched'});
        }"""
    )
    await f.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    role_state = await f.evaluate(
        """() => ({
            count: document.querySelectorAll('.dy-body').length,
            text: document.body.textContent || '',
        })"""
    )
    assert role_state["count"] == 0, role_state
    assert "ddd_ROLE_SECRET" not in role_state["text"]
    assert "ddd_ROLE_SECRET" not in await f.locator(".nso-stage").aria_snapshot()


@pytest.mark.asyncio
async def test_diary_rejects_unauthenticated_and_non_owner_bridge_401(
    host, tmp_path, monkeypatch  # noqa: F811
):
    """Verify explicit 401 guard on diary title mutation and bridge 401 fail-closed UI."""
    from tests.iris_stage2.test_detail_contract import (
        call_real_page,
        make_real_page_api,
    )

    api, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        code, body = await call_real_page(
            api.memory_diary_title,
            body={"entry_id": "a" * 64, "expected_revision": 1},
            username=None,
        )
        assert code == 401 and body["state"] == "unauthenticated"
    finally:
        await soul.close()

    await host.route(
        "**/api/plugin/page/bridge-sdk.js",
        lambda route: route.fulfill(path="astrbot/dashboard/plugin_page_bridge.js"),
    )
    await host.evaluate(
        """() => {
            hold.push('page/memory/diaries', 'page/memory/diaries/detail');
            const f = document.createElement('iframe');
            f.src = '/companion/index.html#diaries';
            document.body.appendChild(f);
        }"""
    )
    await host.wait_for_function(
        "pending.some(p => p.endpoint === 'page/memory/diaries')"
    )
    await host.evaluate(
        """() => {
            const req = pending.splice(pending.findIndex(p => p.endpoint === 'page/memory/diaries'), 1)[0];
            send({kind: 'response', requestId: req.requestId, ok: false, status: 401, error: 'Unauthorized'});
        }"""
    )
    f = host.frames[1]
    await f.locator('.nso-banner[data-error-kind="unauthorized"]').wait_for()
    assert await f.locator(".dy-body").count() == 0
    assert await f.locator(".dy-item").count() == 0


@pytest.mark.asyncio
async def test_desk_ritual_64hex_resolves_life_fact_source_ref(tmp_path, monkeypatch):
    """Ensure desk_ritual:<64-hex> resolves its 24-hex source_ref without weakening revocation checks."""
    import sqlite3
    from contextlib import closing

    db, *_ = await build_real_qq_runtime(tmp_path, monkeypatch)
    domain = json.dumps(["aiocqhttp", "p", "self", "cat", "FriendMessage", "u"])
    scope = diary._domain_scope(domain)
    dom_hash = scope_domain_hash(domain)
    digest = "f6bc269a009d88f7cca1a48fcb16c92983a3cc4365a3bcd729aaf6e7c2360969"
    card_id = digest[:24]
    event_id = f"desk_ritual:{digest}"
    entry_id = "d" * 64

    soul_db = tmp_path / "soul_state.db"
    hub_path = tmp_path / "desk_hub.json"
    events = VitalityEventStore(soul_db)
    events.record_fact(
        LifeFact(event_id, "cat", 100.0, "desk_ritual", card_id, "主人留下一杯热饮")
    )

    def write_hub(items, revoked_ids=()):
        hub_path.write_text(
            json.dumps(
                {
                    "items": items,
                    "revoked_ids": [{"id": rid} for rid in revoked_ids],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    card = {
        "id": card_id,
        "persona_id": "cat",
        "kind": "ritual_card",
        "domain_hash": dom_hash,
        "created_at": 100.0,
        "payload": {"title": "热饮", "text": "主人留下一杯热饮"},
    }
    write_hub([card])

    monkeypatch.setattr(diary, "VitalityEventStore", lambda *a, **kw: events)
    monkeypatch.setattr(diary, "_resolve_desk_hub_path", lambda **kw: hub_path)

    async with db.get_db() as session:
        session.add(
            CompanionHead(
                domain=domain, kind="diary", entry_id=entry_id, revision=1, allowed=True
            )
        )
        session.add(SourceHead(scope=scope, source_id="m1", revision="v1", allowed=True))
        session.add(
            CompanionRevision(
                domain=domain,
                kind="diary",
                entry_id=entry_id,
                revision=1,
                created_at=100.0,
                source_refs=json.dumps([{"message_id": "m1", "revision": "v1"}]),
                payload=json.dumps(
                    {
                        "content": "今天收到了热饮。",
                        "day": "2026-12-24",
                        "vitality_fact_ids": [event_id],
                    }
                ),
            )
        )
        await session.commit()

    async def is_visible() -> bool:
        listed = await diary.read_panel_diaries(db)
        in_list = any(d["entry_id"] == entry_id for d in listed["diaries"])
        detail = await diary.read_panel_diary(db, entry_id, expected_revision=1)
        return in_list and detail["state"] == "available"

    try:
        # 1. Valid 64-hex event_id + 24-hex life_facts.source_ref + unrevoked desk card -> visible
        assert await is_visible() is True

        # 2. Revoked 24-hex card id in desk_hub.json (even with stale life_facts row) -> hidden
        write_hub([], revoked_ids=[card_id])
        assert await is_visible() is False

        # 3. Missing/evicted card from desk_hub.json -> hidden
        write_hub([])
        assert await is_visible() is False

        # 4. domain_hash mismatch on ritual_card -> hidden
        write_hub([{**card, "domain_hash": "0" * 24}])
        assert await is_visible() is False

        # Restore valid card for remaining checks
        write_hub([card])
        assert await is_visible() is True

        # 5. ExternalSourceHead revoked under 24-hex card_id -> hidden
        async with db.get_db() as session:
            session.add(
                ExternalSourceHead(
                    scope=scope,
                    namespace="companion_desk_note",
                    source_id=card_id,
                    revision="r1",
                    allowed=False,
                )
            )
            await session.commit()
        assert await is_visible() is False

        # 6. ExternalSourceHead revoked under 64-hex suffix -> hidden
        async with db.get_db() as session:
            ext24 = await session.get(
                ExternalSourceHead, (scope, "companion_desk_note", card_id)
            )
            ext24.allowed = True
            session.add(
                ExternalSourceHead(
                    scope=scope,
                    namespace="companion_desk_note",
                    source_id=digest,
                    revision="r1",
                    allowed=False,
                )
            )
            await session.commit()
        assert await is_visible() is False

        async with db.get_db() as session:
            ext64 = await session.get(
                ExternalSourceHead, (scope, "companion_desk_note", digest)
            )
            ext64.allowed = True
            await session.commit()
        assert await is_visible() is True

        # 7. Mismatched life_facts.kind -> hidden
        with closing(sqlite3.connect(soul_db)) as conn, conn:
            conn.execute(
                "UPDATE life_facts SET kind='desk_note' WHERE persona_id=? AND event_id=?",
                ("cat", event_id),
            )
        assert await is_visible() is False

        # 8. Empty life_facts.kind -> hidden
        with closing(sqlite3.connect(soul_db)) as conn, conn:
            conn.execute(
                "UPDATE life_facts SET kind='' WHERE persona_id=? AND event_id=?",
                ("cat", event_id),
            )
        assert await is_visible() is False

        # 9. Whitespace-only life_facts.source_ref -> hidden
        with closing(sqlite3.connect(soul_db)) as conn, conn:
            conn.execute(
                "UPDATE life_facts SET kind='desk_ritual', source_ref='   ' WHERE persona_id=? AND event_id=?",
                ("cat", event_id),
            )
        assert await is_visible() is False

        # 10. Deleted life_facts row -> hidden
        with closing(sqlite3.connect(soul_db)) as conn, conn:
            conn.execute(
                "DELETE FROM life_facts WHERE persona_id=? AND event_id=?",
                ("cat", event_id),
            )
        assert await is_visible() is False

        # 11. Absent life_facts table with hub_loaded=True -> fail-closed (no blind [:24] truncation)
        empty_db = tmp_path / "empty.db"
        sqlite3.connect(empty_db).close()
        empty_events = VitalityEventStore(empty_db)
        monkeypatch.setattr(diary, "VitalityEventStore", lambda *a, **kw: empty_events)
        assert await is_visible() is False
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_dream_forwards_custom_stores_for_desk_ritual_and_caches_by_db_path(
    tmp_path, monkeypatch
):
    """Recursive dream -> diary -> desk_ritual:<64-hex> must forward explicit stores/hub and key life_facts cache by db_path."""
    from astrbot.core.companion.soul.store import SoulStateStore

    db, *_ = await build_real_qq_runtime(tmp_path, monkeypatch)
    domain = json.dumps(["aiocqhttp", "p", "self", "cat", "FriendMessage", "u"])
    scope = diary._domain_scope(domain)
    dom_hash = scope_domain_hash(domain)
    digest = "3c54482e30cd3793577bd87843dd" + "a" * 36
    card_id = digest[:24]
    event_id = f"desk_ritual:{digest}"
    older_diary_id = "1" * 64
    dream_id = f"rem:{dom_hash}:2026-12-25"

    soul_dir = tmp_path / "isolated_soul"
    soul_dir.mkdir()
    soul_db = soul_dir / "soul_state.db"
    hub_path = soul_dir / "desk_hub.json"
    soul = SoulStateStore(soul_db)
    events = VitalityEventStore(soul_db)
    events.record_fact(
        LifeFact(event_id, "cat", 100.0, "desk_ritual", card_id, "主人留下一杯热饮")
    )
    import time as _time

    now_ts = _time.time()
    await soul.run(
        lambda conn: conn.execute(
            """INSERT INTO dream_cards (
                dream_id, persona_id, day_key, title, narrative,
                source_memory_ids_json, scope_tag, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'owner_private', ?, ?)""",
            (
                dream_id,
                "cat",
                "2026-12-25",
                "热饮梦",
                "梦见昨晚的杯子还温着。",
                json.dumps([older_diary_id]),
                now_ts,
                now_ts + 86400 * 30,
            ),
        )
    )

    def write_hub(items, revoked_ids=()):
        hub_path.write_text(
            json.dumps(
                {
                    "items": items,
                    "revoked_ids": [{"id": rid} for rid in revoked_ids],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    card = {
        "id": card_id,
        "persona_id": "cat",
        "kind": "ritual_card",
        "domain_hash": dom_hash,
        "created_at": 100.0,
        "payload": {"title": "热饮", "text": "主人留下一杯热饮"},
    }
    write_hub([card])

    # Trap default constructors to prove _dream_sources_valid forwards explicit stores/hub.
    def _fail_default(*a, **kw):
        raise AssertionError("fell back to default VitalityEventStore")

    monkeypatch.setattr(diary, "VitalityEventStore", _fail_default)
    monkeypatch.setattr(diary, "_resolve_desk_hub_path", lambda **kw: kw.get("desk_hub_path"))

    async with db.get_db() as session:
        session.add(
            CompanionHead(
                domain=domain, kind="diary", entry_id=older_diary_id, revision=1, allowed=True
            )
        )
        session.add(SourceHead(scope=scope, source_id="m1", revision="v1", allowed=True))
        session.add(
            CompanionRevision(
                domain=domain,
                kind="diary",
                entry_id=older_diary_id,
                revision=1,
                created_at=100.0,
                source_refs=json.dumps([{"message_id": "m1", "revision": "v1"}]),
                payload=json.dumps(
                    {
                        "content": "前一天收到了热饮。",
                        "day": "2026-12-24",
                        "vitality_fact_ids": [event_id],
                    }
                ),
            )
        )
        await session.commit()

    payload_with_dream = {
        "content": "梦到了前一天的热饮。",
        "day": "2026-12-25",
        "vitality_fact_ids": [f"dream:{dream_id}"],
    }

    try:
        # 1. Valid recursive chain through custom soul_store/event_store/desk_hub_path -> True
        async with db.get_db() as session:
            read = diary.DiaryRead()
            assert (
                await diary._sources_valid(
                    session,
                    domain,
                    [{"message_id": "m1", "revision": "v1"}],
                    payload_with_dream,
                    soul_store=soul,
                    event_store=events,
                    desk_hub_path=hub_path,
                    read=read,
                )
                is True
            )
            expected_key = (str(soul_db.resolve()), "cat", event_id)
            assert read.life_facts.get(expected_key) == card_id

        # 2. Revoking the ritual card invalidates the recursive dream chain -> False
        write_hub([], revoked_ids=[card_id])
        async with db.get_db() as session:
            assert (
                await diary._sources_valid(
                    session,
                    domain,
                    [{"message_id": "m1", "revision": "v1"}],
                    payload_with_dream,
                    soul_store=soul,
                    event_store=events,
                    desk_hub_path=hub_path,
                    read=diary.DiaryRead(),
                )
                is False
            )

        # 3. Same DiaryRead with a second db_path lacking the fact must NOT reuse the cached entry
        write_hub([card])
        other_db = tmp_path / "other_soul" / "soul_state.db"
        other_events = VitalityEventStore(other_db)
        other_events.record_fact(
            LifeFact("other:1", "cat", 100.0, "life_activity", "o1", "别的记录")
        )
        shared_read = diary.DiaryRead()
        async with db.get_db() as session:
            assert (
                await diary._sources_valid(
                    session,
                    domain,
                    [{"message_id": "m1", "revision": "v1"}],
                    {"content": "ok", "day": "2026-12-24", "vitality_fact_ids": [event_id]},
                    soul_store=soul,
                    event_store=events,
                    desk_hub_path=hub_path,
                    read=shared_read,
                )
                is True
            )
            assert (
                await diary._sources_valid(
                    session,
                    domain,
                    [{"message_id": "m1", "revision": "v1"}],
                    {"content": "nope", "day": "2026-12-24", "vitality_fact_ids": [event_id]},
                    soul_store=soul,
                    event_store=other_events,
                    desk_hub_path=hub_path,
                    read=shared_read,
                )
                is False
            )
    finally:
        soul.close()
        await db.engine.dispose()
