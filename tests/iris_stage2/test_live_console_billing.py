"""Measure passive navigation independently of the companion's own counters."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_autonomy_pipeline import _EVENING, OfflineOneBot
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_negative_controls import _navigate_desk
from tests.iris_stage2.test_qq_turn import build_real_qq_runtime


@pytest.mark.asyncio
async def test_navigation_meter_at_transport_and_db(tmp_path, monkeypatch):
    """#57, #90 Exercise the supplied billing meter before and after passive navigation."""
    db, _, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    now = [_EVENING.timestamp()]
    bot = OfflineOneBot(tmp_path)
    scheduler = bot.attach(companion, lambda: now[0])
    ctx = companion.context
    ctx.registered_web_apis = {}

    def register(route, handler, methods, description):
        ctx.registered_web_apis[route] = handler

    ctx.register_web_api = register
    plugin = SimpleNamespace(
        context=ctx, tools=[], services=SimpleNamespace(hooks=hooks, scheduler=None)
    )
    page = plugin.page_api = CompanionPageApi(plugin)
    page.register_routes()
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    monkeypatch.setattr(
        desk_mri_api,
        "_clock",
        lambda: {
            "tod": "night",
            "local_time": "22:00",
            "timezone": "Asia/Shanghai",
            "timestamp": now[0],
        },
    )

    async def meter():
        async with db.get_db() as session:
            stats = (
                await session.execute(
                    text(
                        "SELECT provider_id, status, token_input_other, token_input_cached, token_output "
                        "FROM provider_stats ORDER BY id"
                    )
                )
            ).all()
            drawing = (
                await session.execute(
                    text("SELECT * FROM drawing_usage_days ORDER BY rowid")
                )
            ).all()
        inbox = await soul.store.list_desk_inbox(page._persona_id())
        return (
            [json.loads(p)["available_life_actions"] for p in bot.generations],
            bot.sends,
            [r["status"] for r in inbox],
            stats,
            drawing,
        )

    try:
        baseline = await meter()
        assert await scheduler.run_once() == "daily_moment"
        code, saved = await call_real_page(
            page.page_desk_drop, body={"kind": "note", "text": "PARITY_SAME_BODY"}
        )
        assert code == 201
        before = await meter()
        assert len(before[0]) > len(baseline[0])
        assert before[2] == ["unread"]
        await _navigate_desk(ctx.registered_web_apis, saved["item"]["id"])
        assert await meter() == before
        now[0] += 3600
        bot.plan = '{"action":"live_activity","thought":"STILL_AVAILABLE"}'
        assert await scheduler.run_once() == "live_activity"
        assert len((await meter())[0]) > len(before[0])
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_passive_desk_reads_art_once_without_recalculating_lifetime_counts(
    tmp_path, monkeypatch
):
    import hashlib

    from PIL import Image
    from sqlalchemy import event as sql_events

    from astrbot.core.companion.life import append_life_entry
    from tests.iris_stage2.test_autonomy_pipeline import dialogue_transport

    async with dialogue_transport(tmp_path, monkeypatch) as host:
        root = tmp_path / "art"
        root.mkdir()
        path = root / "drawing.png"
        Image.new("RGB", (18, 18), color="navy").save(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        host.ctx.companion_images = SimpleNamespace(root=root)
        await append_life_entry(
            host.db,
            {
                "entry_id": "night",
                "kind": "create_art",
                "title": "夜里的山",
                "artifacts": [
                    {"path": str(path), "sha256": digest},
                    {"path": str(tmp_path / "not_art.png"), "sha256": digest},
                ],
            },
        )
        await append_life_entry(
            host.db,
            {
                "entry_id": "active",
                "kind": "create_art",
                "outcome": "running",
            },
        )
        sql = []

        def statement(conn, cursor, statement, args, context, many):
            sql.append(" ".join(statement.lower().split()))

        engine = host.db.engine.sync_engine
        sql_events.listen(engine, "before_cursor_execute", statement)
        try:
            status, desk = await call_real_page(host.page.page_desk_state)
        finally:
            sql_events.remove(engine, "before_cursor_execute", statement)
        assert status == 200
        assert desk["presence"]["activity_kind"] == "create_art"
        assert len(desk["polaroids"]) == len(desk["polaroid_cards_v1"]) == 1
        assert digest in desk["polaroids"][0]["image"]
        assert str(root) not in str(desk)
        assert any("json_extract" in query or "companion" in query for query in sql)
        print(
            "IRIS_DESK_READS",
            len(sql),
            "group_counts",
            sum("group by" in s for s in sql),
        )
        assert not any("group by" in s and "count(" in s for s in sql)
        full = await host.page._life_overview(limit=20)
        assert full["counts_by_kind"]["create_art"] == 2
        assert len(full["entries"]) == 2
