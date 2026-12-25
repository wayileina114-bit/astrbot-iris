"""Exercise the actual page handler and observe its persistent cleanup boundary."""

import pytest

from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_detail_contract import call_real_page


@pytest.mark.asyncio
async def test_unknown_dismiss_never_removes_life_facts(channels, monkeypatch):
    calls = []
    monkeypatch.setattr(
        desk_mri_api, "_revoke_desk_facts", lambda *args: calls.append(args)
    )
    page = channels.page
    action = page.page_desk_item_action
    status, _ = await call_real_page(action, body={"id": "f" * 24, "action": "dismiss"})
    assert not calls
    assert status in (200, 404)
    status, created = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "雨后翻开的画册"}
    )
    assert status in (200, 201)
    key = created["item"]["id"]
    body = {"id": key, "action": "dismiss"}
    assert (await call_real_page(action, body=body))[0] == 200
    assert len(calls) == 1 and key in calls[0][-1]
    assert (await call_real_page(action, body=body))[0] == 200


@pytest.mark.asyncio
async def test_desk_state_validates_qq_links_in_one_snapshot(channels, monkeypatch):
    from sqlalchemy import event as sql_event

    from astrbot.core.source_manager import SourceObservation

    async def visible():
        status, state = await call_real_page(channels.page.page_desk_state)
        assert status == 200
        return {card["id"] for card in state["items"]}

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
        first = await visible()
        assert set(first) == set(cards.values())
        count = len(queries)
        await c.source.record(SourceObservation(c.source._scope(ev), "7752", "revoke"))
        queries.clear()
        second = await visible()
        assert set(second) == set(first) - {cards["7752"]}
        print("IRIS_DESK_NATIVE_STATEMENTS", count, len(queries))
        assert count == len(queries) == 1
    finally:
        sql_event.remove(engine, "before_cursor_execute", collect)


@pytest.mark.asyncio
async def test_receipt_repairs_missing_inbox_without_replaying_user_action(
    channels, monkeypatch
):
    from tests.iris_stage2.test_qq_turn import OWNER_DM, PERSONA

    c = channels
    store = c.soul.store
    body = {
        "kind": "note",
        "text": "昨晚留下的桂花画册",
        "client_receipt_id": "retry-14",
    }

    async def unavailable(*args, **kwargs):
        raise OSError("simulated mirror outage")

    with monkeypatch.context() as patch:
        patch.setattr(store, "add_desk_inbox", unavailable)
        status, saved = await call_real_page(c.page.page_desk_drop, body=body)
        assert status == 201
        assert saved["inbox_pending"]
        key = saved["item"]["id"]
        assert key not in await c.hooks.desk_sources.for_domain(OWNER_DM, PERSONA)
    for bad in (
        {"repair_item_id": "f" * 24},
        {"client_receipt_id": "missing", "repair_item_id": key},
    ):
        assert (await call_real_page(c.page.page_desk_drop, body={**body, **bad}))[
            0
        ] == 409
    status, repaired = await call_real_page(
        c.page.page_desk_drop, body={**body, "repair_item_id": key}
    )
    assert status == 200 and repaired["deduplicated"]
    assert not repaired["inbox_pending"]
    assert key == repaired["item"]["id"]
    assert key in await c.hooks.desk_sources.for_domain(OWNER_DM, PERSONA)
    rows = await store.list_desk_inbox(PERSONA)
    assert len(rows) == 1 and rows[0]["created_at"] == saved["item"]["created_at"]
    await store.mark_desk_inbox_discovered(key, PERSONA)
    seen = await store.list_desk_inbox(PERSONA)
    assert (await call_real_page(c.page.page_desk_drop, body=body))[0] == 200
    assert await store.list_desk_inbox(PERSONA) == seen
    await call_real_page(
        c.page.page_desk_item_action, body={"id": key, "action": "dismiss"}
    )
    assert (await call_real_page(c.page.page_desk_drop, body=body))[0] == 409
    assert key not in await c.hooks.desk_sources.for_domain(OWNER_DM, PERSONA)
