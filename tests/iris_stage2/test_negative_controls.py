"""Independent negative controls, read-only GET checks and console usage parity."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core import companion_hooks as ch_mod
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)


def _dump_sqlite(db_path: Path) -> list[str]:
    if not db_path.is_file():
        return []
    with closing(sqlite3.connect(db_path)) as con:
        return list(con.iterdump())


@pytest.mark.asyncio
async def test_dual_lifecycle_console_navigation_zero_side_effects(
    tmp_path: Path, monkeypatch
):
    """Check 30 paired read-only state/detail requests against an untouched control."""
    page_a, soul_a = make_real_page_api(tmp_path / "inst_a", monkeypatch)
    page_b, soul_b = make_real_page_api(tmp_path / "inst_b", monkeypatch)
    try:
        # Seed identical desk note on both instances
        monkeypatch.setattr(
            desk_mri_api, "_desk_directory", lambda: tmp_path / "inst_a" / "desk"
        )
        st_a, _ = await call_real_page(
            page_a.page_desk_drop,
            body={"kind": "note", "title": "Parity Note", "text": "PARITY_SAME_BODY"},
        )
        assert st_a in (200, 201)
        _, _, cache_a = page_a._hub_paths()
        hub_a_before = cache_a.path.read_bytes()
        sql_a_before = _dump_sqlite(soul_a.store.db_path)

        monkeypatch.setattr(
            desk_mri_api, "_desk_directory", lambda: tmp_path / "inst_b" / "desk"
        )
        st_b, res_b = await call_real_page(
            page_b.page_desk_drop,
            body={"kind": "note", "title": "Parity Note", "text": "PARITY_SAME_BODY"},
        )
        assert st_b in (200, 201)
        id_b = res_b["item"]["id"]
        _, _, cache_b = page_b._hub_paths()
        hub_b_before = cache_b.path.read_bytes()
        sql_b_before = _dump_sqlite(soul_b.store.db_path)

        # Instance B performs 30 pairs of handler GETs (desk state + detail drawer)
        for _ in range(30):
            s1, d1 = await call_real_page(page_b.page_desk_state)
            assert s1 == 200 and d1["ok"] is True
            s2, d2 = await call_real_page(
                page_b.page_experience_detail, query={"item_id": id_b}
            )
            assert s2 == 200 and d2["match_state"] == "matched"

        # Instance B persisted state MUST be 100% byte-identical before vs after 30 GET pairs!
        assert cache_b.path.read_bytes() == hub_b_before
        assert _dump_sqlite(soul_b.store.db_path) == sql_b_before
        # And Instance A (untouched) remains identically unmutated
        monkeypatch.setattr(
            desk_mri_api, "_desk_directory", lambda: tmp_path / "inst_a" / "desk"
        )
        assert cache_a.path.read_bytes() == hub_a_before
        assert _dump_sqlite(soul_a.store.db_path) == sql_a_before
        # Verify inbox status stayed unread on both (opening console never falsely marked read!)
        inbox_a = await soul_a.store.list_desk_inbox(page_a._persona_id())
        inbox_b = await soul_b.store.list_desk_inbox(page_b._persona_id())
        assert [r["status"] for r in inbox_a] == ["unread"]
        assert [r["status"] for r in inbox_b] == ["unread"]
    finally:
        await soul_a.close()
        await soul_b.close()


@pytest.mark.asyncio
async def test_surprise_check_1_called_noop_resolver_caught(
    tmp_path: Path, monkeypatch
):
    """Section 9.2 Surprise Check #1: Turning resolve_turn_references into a called-but-no-op
    function MUST fail the ordinal reference assertion (proving real consumption, not call count!)."""
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev_seed = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="s1_seed",
            sender_id=OWNER_ID,
            text="seed",
        )
        rev_img = await seed_real_source(
            db,
            sources,
            ev_seed,
            "s1_imgs",
            sender_id=OWNER_ID,
            text="两张风景",
            assets=[{"kind": "image", "position": 0}, {"kind": "image", "position": 1}],
            occurred_at=1797400000.0,
        )
        calls = []

        def _noop_resolver(*a, **kw):
            calls.append(1)
            return {"resolved_target": None, "resolved_part": None, "ambiguous": False}

        monkeypatch.setattr(ch_mod, "resolve_turn_references", _noop_resolver)
        ev_ask = _make_qq_event(
            companion.context,
            OWNER_DM,
            message_id="s1_ask",
            sender_id=OWNER_ID,
            text="第二张真好",
        )
        await seed_real_source(
            db,
            sources,
            ev_ask,
            "s1_ask",
            sender_id=OWNER_ID,
            text="第二张真好",
            reply_to=["s1_imgs"],
            occurred_at=1797400010.0,
        )
        req = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
            context_source_ids=(("s1_imgs", rev_img),),
        )
        await hooks.prepare(ev_ask, req)
        assert len(calls) == 1  # Function WAS called!
        # Yet business assertion MUST detect missing ordinal binding!
        assert "引用指向消息 s1_imgs 第 2 项对象" not in _request_evidence_text(req)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_surprise_check_2_unrelated_object_in_200_response_rejected(
    tmp_path: Path, monkeypatch
):
    """Section 9.2 Surprise Check #2: Injecting an unrelated valid object n2 into a 200 response for n1
    MUST be caught by our single-item contract invariant."""
    page, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        _, r1 = await call_real_page(
            page.page_desk_drop, body={"kind": "note", "title": "A", "text": "N1"}
        )
        _, r2 = await call_real_page(
            page.page_desk_drop,
            body={"kind": "note", "title": "B", "text": "N2_UNRELATED"},
        )
        n1_id, n2_id = r1["item"]["id"], r2["item"]["id"]

        async def check_selection():
            st, data = await call_real_page(
                page.page_experience_detail, query={"item_id": n1_id}
            )
            assert st == 200
            assert [v["id"] for v in data["versions"]] == [n1_id], "unrelated item"
            assert "N2_UNRELATED" not in json.dumps(data)

        await check_selection()
        _, other = await call_real_page(
            page.page_experience_detail, query={"item_id": n2_id}
        )
        assert [v["id"] for v in other["versions"]] == [n2_id]
        original = desk_mri_api.json_response

        def mixed_projection(body, **kwargs):
            if body.get("match_state") == "matched":
                body["versions"].extend(other["versions"])
            return original(body, **kwargs)

        with monkeypatch.context() as broken:
            broken.setattr(desk_mri_api, "json_response", mixed_projection)
            with pytest.raises(AssertionError, match="unrelated item"):
                await check_selection()
        await check_selection()
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_surprise_check_5_revoked_ancestor_with_late_stale_cache(
    tmp_path: Path, monkeypatch
):
    """Check cache epoch rejection in isolation, without claiming end-to-end withdrawal."""
    from astrbot.core.companion.read_cache import CompanionReadCache, ScopeKey

    cache = CompanionReadCache()
    key = ScopeKey(
        realm_kind="private",
        authority_scope="owner_dm",
        viewer_principal="200",
        projection="detail:note-1",
    )
    ep0 = cache.scope_epoch("owner_dm")
    revoked_epoch = False

    async def _slow_stale_loader():
        nonlocal revoked_epoch
        # Simulate revocation occurring mid-flight before stale cache completes
        cache.invalidate_scope("owner_dm")
        revoked_epoch = True
        return {"secret": "STALE_BEFORE_REVOKE"}

    result = await cache.read_through(
        key,
        scope_epoch=ep0,
        loader=_slow_stale_loader,
        validator=lambda _v: True,
    )
    assert revoked_epoch is True
    assert result is None
    # Public read-through on the new epoch MUST NOT get a stale cache hit!
    recheck = await cache.read_through(
        key,
        scope_epoch=cache.scope_epoch("owner_dm"),
        loader=lambda: None,
        validator=lambda _v: True,
    )
    assert recheck is None


async def _navigate_desk(handlers, note_id):
    """Drive the shipped iframe via postMessage and the registered page handlers.

    Args:
        handlers: The isolated plugin's registered callback table.
        note_id: Note saved via the actual desk writer.
    """
    from playwright.async_api import async_playwright

    from astrbot.dashboard.services.plugin_page_service import PluginPageService
    from tests.iris_stage2._harness import CORE_ROOT

    views = CORE_ROOT / "data/plugins/astrbot_plugin_cat_companion/views/companion"
    service = PluginPageService(plugin_manager=SimpleNamespace())
    html = service.process_plugin_page_html(
        (views / "index.html").read_text(encoding="utf-8"), theme="light"
    )
    host = """<script>
    addEventListener("message", async e => {
      const {channel,kind,requestId} = e.data || {};
      if(channel!=="astrbot-plugin-page") return;
      if(kind==="ready"){
        e.source.postMessage({channel,kind:"context",context:{username:"owner",locale:"zh-CN",isDark:false}},e.origin);
      }else if(kind==="request"){
        const result=await window.localApi(e.data);
        e.source.postMessage({channel,kind:"response",requestId,...result},e.origin);
      }
    });
    </script><iframe width="960" height="820" src="/index.html#shared-desk"></iframe>"""
    calls = []
    failures = []

    async def serve(route):
        url = route.request.url
        if not url.startswith("http://companion.local/"):
            return await route.abort()
        path = url.split("?", 1)[0].removeprefix("http://companion.local/")
        if not path or path == "index.html":
            return await route.fulfill(
                content_type="text/html; charset=utf-8", body=html if path else host
            )
        if path == "api/plugin/page/bridge-sdk.js":
            return await route.fulfill(
                path=service.bridge_file, content_type="application/javascript"
            )
        asset = (views / path).resolve()
        if not asset.is_relative_to(views.resolve()) or not asset.is_file():
            return await route.fulfill(status=404, body="")
        if asset.suffix == ".js":
            return await route.fulfill(
                path=asset, content_type="application/javascript"
            )
        return await route.fulfill(path=asset)

    async def request(msg):
        action = msg["action"]
        if action in {"sse:subscribe", "sse:unsubscribe"}:
            return {"ok": True}
        endpoint = msg["endpoint"]
        calls.append((action, endpoint))
        handler = handlers.get("/astrbot_plugin_cat_companion/" + endpoint)
        if action != "api:get" or not handler:
            failures.append((action, endpoint))
            return {"ok": False, "status": 405}
        query = {
            k: str(v) for k, v in (msg.get("params") or {}).items() if v is not None
        }
        status, body = await call_real_page(handler, query=query)
        if status != 200:
            failures.append((endpoint, status))
        return {"ok": status == 200, "status": status, "data": body}

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": 1050, "height": 880})
            page.set_default_timeout(7000)
            page.on("pageerror", lambda ex: failures.append(str(ex)))
            await page.route("**/*", serve)
            await page.expose_function("localApi", request)
            await page.goto("http://companion.local/")
            app = page.frame_locator("iframe")
            await app.get_by_role("button", name="刷新书桌").click()
            await app.locator(
                f'.desk-polaroid[data-item-id="{note_id}"] .v2-detail-trigger'
            ).click()
            await app.locator(
                '#iris-detail-drawer .iris-drawer-status[data-tone="ok"]'
            ).wait_for()
            assert (
                "PARITY_SAME_BODY"
                in await app.locator("#iris-detail-drawer").inner_text()
            )
            await app.locator(
                '#iris-detail-drawer button[aria-label="关闭详情抽屉"]'
            ).click()
            await app.locator('.workspace-nav a[href="#life"]').click()
            await app.locator("#life").wait_for()
            await app.locator('.workspace-nav a[href="#shared-desk"]').click()
            await app.locator("#shared-desk").wait_for()
            assert ("api:get", "page/experience/detail") in calls
            assert ("api:get", "page/life/overview") in calls
            assert calls.count(("api:get", "page/desk/state")) >= 2
            assert not failures
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_navigation_does_not_change_the_next_choice(tmp_path, monkeypatch):
    """Compare persisted state, planner opportunities, actions and costs with vs without UI."""
    from astrbot.core.companion.life import list_life_entries
    from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
    from tests.iris_stage2.test_autonomy_pipeline import _EVENING, OfflineOneBot

    results = []
    for use_console in [False, True]:
        root = tmp_path / ("with" if use_console else "without")
        root.mkdir()
        db, _, companion, soul, hooks, refs = await build_real_qq_runtime(
            root, monkeypatch
        )
        now = [_EVENING.timestamp()]
        bot = OfflineOneBot(root)
        scheduler = bot.attach(companion, lambda: now[0])
        try:
            ctx = companion.context
            ctx.registered_web_apis = {}

            def register(route, handler, methods, description):
                ctx.registered_web_apis[route] = handler

            ctx.register_web_api = register
            plugin = SimpleNamespace(
                context=ctx,
                tools=[],
                services=SimpleNamespace(hooks=hooks, scheduler=None),
            )
            page = plugin.page_api = CompanionPageApi(plugin)
            page.register_routes()
            monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: root / "desk")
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
            assert await scheduler.run_once() == "daily_moment"
            status, saved = await call_real_page(
                page.page_desk_drop, body={"kind": "note", "text": "PARITY_SAME_BODY"}
            )
            assert status == 201
            _, _, cache = page._hub_paths()
            hub_before = cache.path.read_bytes()
            before = _dump_sqlite(soul.store.db_path)
            if use_console:
                await _navigate_desk(ctx.registered_web_apis, saved["item"]["id"])
            assert cache.path.read_bytes() == hub_before
            assert _dump_sqlite(soul.store.db_path) == before
            now[0] += 3600
            bot.plan = '{"action":"live_activity","thought":"PARITY_ACTIVITY"}'
            assert await scheduler.run_once() == "live_activity"
            entries = await list_life_entries(db)
            state = await scheduler._state()
            results.append(
                (
                    [json.loads(p)["available_life_actions"] for p in bot.generations],
                    [(e["kind"], e["thought"], e["outcome"]) for e in entries],
                    state["next_think_at"],
                    state["daily_count"],
                    bot.sends,
                    [
                        r["status"]
                        for r in await soul.store.list_desk_inbox(page._persona_id())
                    ],
                )
            )
        finally:
            await scheduler.close()
            await hooks.close()
            await refs.close()
            await soul.close()
            await db.engine.dispose()
    assert results[0] == results[1]
    assert results[0][-1] == ["unread"]
