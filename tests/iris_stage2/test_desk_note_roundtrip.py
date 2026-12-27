"""Verify real rendered desk controls, the HTTP handlers and private turn consumers."""

import asyncio
import json

import pytest

from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_console import host as host
from tests.iris_stage2.test_live_console import open_console
from tests.iris_stage2.test_qq_turn import PERSONA

pytestmark = pytest.mark.asyncio


async def test_music_card_is_a_real_parent_not_an_implied_preference(channels):
    c = channels
    event, _ = await c.ask("original", text="分享一首")
    await desk_mri_api.append_desk_music_card(
        c.ctx,
        track="天色微蓝",
        uploader="钢琴版",
        song_id="piano",
        event=event,
    )
    code, state = await call_real_page(c.page.page_desk_state)
    assert code == 200
    music = next(item for item in state["items"] if item["kind"] == "music_card")
    code, note = await call_real_page(
        c.page.page_desk_drop,
        body={
            "kind": "note",
            "text": "下次我们试试另一版",
            "experience_key": music["id"],
            "source_refs": [
                {
                    "namespace": "desk",
                    "source_id": music["id"],
                    "revision": music["version"],
                }
            ],
        },
    )
    assert code == 201
    _, before = await c.ask("read", text="刚才的留言")
    assert "下次我们试试另一版" in str(before)
    assert "天色微蓝" in str(before) and "钢琴版" in str(before)
    assert "referenced_card" in str(before)
    assert "一起听过" not in str(before)
    code, _ = await call_real_page(
        c.page.page_desk_item_action, body={"id": music["id"], "action": "dismiss"}
    )
    assert code == 200
    _, later = await c.ask("again", text="这些东西还在吗")
    assert "下次我们试试另一版" not in str(later)
    code, _ = await call_real_page(
        c.page.page_experience_detail, query={"item_id": note["item"]["id"]}
    )
    assert code in (403, 404)


@pytest.mark.parametrize("width", [360, 960])
async def test_browser_retries_the_same_note_then_links_a_new_one(
    host, channels, width
):
    """Drop the first acknowledgement after committing to the real desk."""
    c = channels
    await host.set_viewport_size({"width": width, "height": 800})
    root_id = await c.drop("胶片里的蓝风铃")
    status, state = await call_real_page(c.page.page_desk_state)
    assert status == 200
    source = next(item for item in state["items"] if item["id"] == root_id)
    requests = []
    responses = []
    received = asyncio.Event()
    release = asyncio.Event()

    async def drop(body):
        requests.append(body)
        code, result = await call_real_page(c.page.page_desk_drop, body=body)
        responses.append((code, result))
        if len(responses) == 1:
            return {"ok": False, "status": 504, "error": "timeout"}
        if len(responses) == 3:
            received.set()
            await asyncio.wait_for(release.wait(), timeout=8)
        return {"ok": code in {200, 201}, "status": code, "data": result}

    await host.expose_function("handleDeskWrite", drop)
    await host.evaluate("() => {writeProbe = 'page/desk/drop'}")
    frame = await open_console(host, "shared-desk", {"page/desk/state": state})
    assert await frame.evaluate("document.documentElement.scrollWidth <= innerWidth")
    quote = frame.locator(f'[data-item-id="{root_id}"] .dk-reply-chip')
    await quote.click()
    field = frame.get_by_role("textbox", name="留给猫猫的话")
    await field.wait_for()
    assert await field.evaluate("el => document.activeElement === el")
    assert await frame.locator(".dk-side-backdrop").is_visible()
    cancel = frame.get_by_role("button", name="取消引用")
    await cancel.click()
    assert await cancel.count() == 0
    # Close the stationery drawer and backdrop before re-selecting the card at 360/960px.
    await frame.locator("#dk-stationery-drawer").get_by_role("button", name="收起信笺夹").click()
    await frame.locator("#dk-stationery-drawer").wait_for(state="detached")
    await frame.locator(".dk-side-backdrop").wait_for(state="detached")
    await quote.click()
    await field.wait_for()
    text = "还是第二张好，柔和一些"
    await field.fill(text)
    submit = frame.get_by_role("button", name="放到书桌", exact=True)
    await submit.click()
    await frame.locator(".nso-toast").filter(has_text="重试").wait_for()
    assert await field.input_value() == text
    await submit.click()
    await frame.wait_for_function("!document.querySelector('.dk-stationery-input').value")
    assert len(requests) == 2 and requests[0] == requests[1]
    assert requests[0]["client_receipt_id"]
    assert requests[0]["experience_key"] == "flower"
    assert requests[0]["source_refs"] == [
        {
            "namespace": "desk",
            "role": "reference",
            "source_id": root_id,
            "revision": source["version"],
        }
    ]
    assert [r[0] for r in responses] == [201, 200]
    original = responses[0][1]
    repeated = responses[1][1]
    assert repeated["deduplicated"] and repeated["version"] == original["version"]
    assert repeated["item"]["id"] == original["item"]["id"]
    assert len(await c.soul.store.list_desk_inbox(PERSONA)) == 2
    conflict, error = await call_real_page(
        c.page.page_desk_drop, body={**requests[0], "text": "别的内容"}
    )
    assert conflict == 409 and error["error"] == "receipt_conflict"

    _, before = await c.ask("q1", text="你收到的那张便签还在吗")
    assert text in str(before)
    assert "referenced_card" in str(before) and "胶片里的蓝风铃" in str(before)
    _, detail = await call_real_page(
        c.page.page_experience_detail,
        query={"item_id": original["item"]["id"], "experience_key": "flower"},
    )
    assert {root_id, original["item"]["id"]} <= {v["id"] for v in detail["versions"]}
    await field.fill(text)
    await submit.click()
    await asyncio.wait_for(received.wait(), timeout=6)
    await field.fill("这段是另一个草稿")
    release.set()
    await frame.locator(".nso-toast").filter(has_text="已放到").wait_for()
    assert await field.input_value() == "这段是另一个草稿"
    assert len(responses) == 3 and responses[2][0] == 201
    assert requests[2]["client_receipt_id"] != requests[0]["client_receipt_id"]
    assert "source_refs" not in requests[2]
    assert "experience_key" not in requests[2]
    assert await frame.evaluate("document.documentElement.scrollWidth <= innerWidth")
    second_id = responses[2][1]["item"]["id"]
    assert second_id != original["item"]["id"]
    # Verify non-owner / unauthenticated access is rejected by the desk guard.
    denied_state, denied_body = await call_real_page(
        c.page.page_desk_state, username=None
    )
    assert denied_state == 401 and denied_body["state"] == "unauthenticated"
    denied_drop, _ = await call_real_page(
        c.page.page_desk_drop, body={"kind": "note", "text": "nope"}, username=None
    )
    assert denied_drop == 401
    code, _ = await call_real_page(
        c.page.page_desk_item_action, body={"id": root_id, "action": "dismiss"}
    )
    assert code == 200
    _, after = await c.ask("q2", text="现在还有什么")
    assert second_id in str(after) and original["item"]["id"] not in str(after)
    assert "蓝风铃" not in str(after)
    code, invalid = await call_real_page(c.page.page_desk_drop, body=requests[0])
    assert code in {403, 409} and text not in json.dumps(invalid, ensure_ascii=False)


@pytest.mark.parametrize("withdraw", [False, True])
async def test_delayed_desk_read_rechecks_current_authority(
    channels, monkeypatch, withdraw
):
    c = channels
    body = "桂花画册的烫印位置移到右边。"
    note = await c.drop(body)
    original = c.soul.store.list_desk_inbox
    gate = asyncio.Event()
    started = asyncio.Event()

    async def delayed(*args, **kwargs):
        if not started.is_set():
            started.set()
            await gate.wait()
        return await original(*args, **kwargs)

    # Stall the first targeted authority read. This is still inside the
    # desk's existing 350ms overall preparation deadline.
    lookup = c.hooks.desk_sources.for_domain

    async def select(*args, **kwargs):
        if kwargs.get("session") is not None and not started.is_set():
            with monkeypatch.context() as patch:
                patch.setattr(c.soul.store, "list_desk_inbox", delayed)
                return await lookup(*args, **kwargs)
        return await lookup(*args, **kwargs)

    monkeypatch.setattr(c.hooks.desk_sources, "for_domain", select)
    pending = asyncio.create_task(c.ask("desk-rolled"))
    try:
        await asyncio.wait_for(started.wait(), 3)
        await asyncio.sleep(0.175)
        if withdraw:
            # Remove the original from the live hub before the stalled read
            # completes. No dashboard event is sent to the consumer.
            cache = c.page._hub_paths()[2]

            def remove():
                state = cache.load()
                state["items"] = [x for x in state["items"] if x["id"] != note]
                cache.save(state)

            await cache.run_write(remove)
    finally:
        gate.set()
    _, seen = await asyncio.wait_for(pending, 6)
    assert (body in str(seen)) == (not withdraw)


async def test_live_desk_batches_qq_links_and_keeps_independent_sources(
    channels, monkeypatch
):
    from sqlalchemy import event as sql_event

    from astrbot.core.source_manager import SourceObservation
    from tests.iris_stage2.test_qq_turn import OWNER_DM, OWNER_ID, _make_qq_event

    c = channels
    cards = {}
    for index in range(8):
        mid = str(7750 + index)
        ev = _make_qq_event(
            c.ctx,
            OWNER_DM,
            message_id=mid,
            sender_id=OWNER_ID,
            text=f"剪纸样品{index}号",
        )
        receipt = await c.source.record(c.source.freeze(ev))
        assert receipt["state"] == "recorded"
        status, saved = await call_real_page(
            c.page.page_desk_drop,
            body={
                "kind": "note",
                "text": f"这是第{index}张的说明。",
                "source_refs": [
                    {
                        "source_id": mid,
                        "namespace": "qq",
                        "role": "origin",
                        "revision": receipt["revision"],
                    }
                ],
            },
        )
        assert status == 201
        cards[mid] = saved["item"]["id"]

    queries = []

    def collect(conn, cursor, sql, values, ctx, many):
        if "from source_heads" in sql.casefold():
            queries.append(sql)

    engine = c.db.engine.sync_engine
    sql_event.listen(engine, "before_cursor_execute", collect)
    try:
        first = await c.hooks.desk_sources.for_domain(OWNER_DM, PERSONA)
        assert set(first) == set(cards.values())
        count = len(queries)
        await c.source.record(SourceObservation(c.source._scope(ev), "7752", "revoke"))
        queries.clear()
        second = await c.hooks.desk_sources.for_domain(OWNER_DM, PERSONA)
        assert set(second) == set(first) - {cards["7752"]}
        print("IRIS_DESK_NATIVE_STATEMENTS", count, len(queries))
        assert count == len(queries) == 1
    finally:
        sql_event.remove(engine, "before_cursor_execute", collect)


async def test_desk_validation_reuses_only_a_live_transaction(channels, monkeypatch):
    from sqlalchemy import text

    from astrbot.core.companion.desk_sources import NAMESPACE

    c = channels
    keys = [await c.drop("小画册的第一页"), await c.drop("小画册的第二页")]
    ev, _ = await c.ask("desk-duplicates", text="桂花画册的便签")
    reads = 0
    original = c.soul.store.list_desk_inbox

    async def counted(*args, **kwargs):
        nonlocal reads
        reads += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(c.soul.store, "list_desk_inbox", counted)
    async with c.db.get_db() as session:

        async def state(key):
            row = await c.source._read_external_in_session(session, ev, NAMESPACE, key)
            return row["state"]

        await session.execute(text("BEGIN"))
        for key in keys:
            assert await state(key) == "available"
        assert reads == 1
        await session.rollback()
        await session.execute(text("BEGIN"))
        assert await state(keys[0]) == "available"
        assert reads == 2
        cache = c.page._hub_paths()[2]

        def mutate():
            snapshot = cache.load()
            snapshot["items"] = [
                item for item in snapshot["items"] if item["id"] != keys[0]
            ]
            cache.save(snapshot)

        await cache.run_write(mutate)
        assert await state(keys[0]) != "available"
        assert await state(keys[1]) == "available"
        assert reads == 3


async def test_batch_never_renews_a_revoked_source_or_leaves_grants_on_failure(
    channels,
):
    from sqlalchemy import select

    from astrbot.core.companion.desk_sources import NAMESPACE
    from astrbot.core.db.po import (
        ExternalSourceGrant,
        ExternalSourceHead,
        ExternalSourceRevision,
    )
    from tests.iris_stage2.test_qq_turn import OWNER_DM

    c = channels
    ev, _ = await c.ask("batch-owner")
    first, second, third = [await c.drop(f"有关第{i}份的选择") for i in range(3)]
    rows = await c.hooks.desk_sources.for_domain(OWNER_DM, PERSONA)
    bundle = c.source.observe_new_external_sources

    async def persisted():
        async with c.db.get_db() as session:
            return [
                set(
                    await session.scalars(
                        select(model.source_id).where(model.namespace == NAMESPACE)
                    )
                )
                for model in (
                    ExternalSourceHead,
                    ExternalSourceGrant,
                    ExternalSourceRevision,
                )
            ]

    with pytest.raises(ValueError):
        await bundle(
            ev,
            NAMESPACE,
            {first: rows[first][0], second: {**rows[second][0], "digest": "wrong"}},
        )
    assert await persisted() == [set()] * 3
    done = await bundle(ev, NAMESPACE, {first: rows[first][0], second: rows[second][0]})
    assert set(done) == {first, second}
    assert await persisted() == [{first, second}] * 3
    await c.deny(ev, first)
    receipt = await bundle(
        ev, NAMESPACE, {k: rows[k][0] for k in (first, second, third)}
    )
    assert set(receipt) == {third}
    assert (await c.source.read_external_source(ev, NAMESPACE, first))[
        "state"
    ] != "available"
    for key in (second, third):
        assert (await c.source.read_external_source(ev, NAMESPACE, key))[
            "state"
        ] == "available"
