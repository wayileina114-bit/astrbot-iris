"""Offline checks for rejected bridge reads and delayed scope changes."""

import pytest

from tests.iris_stage2.test_live_console import (
    host,  # noqa: F401
    open_console,
)

LIST = "page/memory/diaries"
DETAIL = LIST + "/detail"
DIARIES = {
    "state": "available",
    "diaries": [
        {"entry_id": key * 64, "revision": 1, "date": "2026-12-01", "title": key}
        for key in ("a", "b")
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [360, 420, 960])
async def test_diary_actions_leave_room_for_revision_date(host, width):  # noqa: F811
    await host.set_viewport_size({"width": width, "height": 800})
    frame = await open_console(
        host,
        "diaries",
        {LIST: DIARIES, DETAIL: {"state": "available", "text": "SAMPLE"}},
    )
    await frame.locator(".dy-body").wait_for()
    # Both rectangles must belong to the same frame of the panel transition.
    date, actions = await frame.locator(".dy-reader").evaluate(
        """reader => ['.od-panel-sub', '.od-panel-actions'].map(selector =>
          reader.querySelector(selector).getBoundingClientRect().toJSON())"""
    )
    assert all(box["width"] > 0 and box["height"] > 0 for box in (date, actions))
    assert date["x"] + date["width"] <= actions["x"] or (
        date["y"] + date["height"] <= actions["y"]
    )
    assert actions["x"] + actions["width"] <= width


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["detail", "list", "late_detail", "role"])
async def test_rejected_diary_clears_reader_and_actions(host, failure):  # noqa: F811
    """Reject real bridge errors, including a pending detail after list expiry."""
    frame = await open_console(
        host,
        "diaries",
        {LIST: DIARIES, DETAIL: {"state": "available", "text": "FIRST_PRIVATE"}},
    )
    await frame.locator(".dy-body").get_by_text("FIRST_PRIVATE").wait_for()
    await host.evaluate("paths => hold.push(...paths)", [LIST, DETAIL])
    if failure in ("detail", "late_detail", "role"):
        await frame.locator(".dy-item").nth(int(failure == "late_detail")).click()
        await host.wait_for_function("pending.length === 1")
    if failure in ("list", "late_detail"):
        await frame.locator(".dy-layout .od-btn[aria-label='刷新']").click()
        await host.wait_for_function(
            "pending.some(r => r.endpoint === 'page/memory/diaries')"
        )
    await host.evaluate(
        """status => send({kind:'response', requestId:pending.pop().requestId,
        ok:false, status, error:'Rejected', errorData:{state:'unavailable'}})""",
        403 if failure == "role" else 409,
    )
    if failure == "late_detail":
        await host.evaluate(
            "answer(pending.pop().requestId,{state:'available',text:'LATE_PRIVATE'})"
        )
    await frame.evaluate(
        "() => new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert not await frame.locator(".dy-body").count()
    assert not await frame.locator(".dy-reader button").count()
    for marker in ("FIRST_PRIVATE", "LATE_PRIVATE"):
        assert marker not in await frame.locator("body").text_content()
        assert marker not in await frame.locator(".dy-reader").aria_snapshot()
    if failure == "detail":
        await host.evaluate("hold.length = 0")
        await frame.locator(".dy-item").get_by_text("b", exact=True).click()
        await frame.locator(".dy-body").wait_for()


@pytest.mark.asyncio
async def test_cross_page_withdrawal_uses_scoped_event_and_preserves_plain_draft(
    tmp_path, monkeypatch
):
    """Feed the backend's actual stream to the SDK in another already open page."""
    import asyncio
    import json

    from playwright.async_api import async_playwright, expect

    from astrbot.api.web import json_response
    from tests.iris_stage2 import test_desk_bridge as desk
    from tests.iris_stage2.test_detail_contract import (
        call_real_page,
        make_real_page_api,
    )
    from tests.iris_stage2.test_live_console import open_draft

    api, soul = make_real_page_api(tmp_path, monkeypatch)
    stream = None
    params = {"watch": "revocations"}

    async def subscribe():
        nonlocal stream
        response = await api.page_live_events()
        stream = response.body_iterator
        return json_response({"ok": True})

    try:
        _, saved = await call_real_page(
            api.page_desk_drop, body={"kind": "note", "text": "WITHDRAW_THIS"}
        )
        item_id = saved["item"]["id"]
        _, state = await call_real_page(api.page_desk_state)
        _, watch = await call_real_page(api.page_live_revision, query=params)
        _, other = await call_real_page(
            api.page_live_revision, query=params, username="other"
        )
        assert watch["revocation"] != other["revocation"]
        assert (
            await call_real_page(api.page_live_revision, query=params, username=None)
        )[0] == 401
        await call_real_page(subscribe, query=params)
        hello = await anext(stream)
        assert watch["revocation"] in hello
        host_html = (
            desk.HOST_HTML.replace(
                'window.hold = ["page/desk/state", "page/desk/media"];',
                "window.hold = [];",
            )
            .replace(
                "requests.push(q);",
                """requests.push(q);
            if(q.action==='sse:subscribe'){
              window.sub=q.subscriptionId;answer(q.requestId,{subscriptionId:sub});return;
            }
            if(q.action==='sse:unsubscribe'){answer(q.requestId,{});return;}""",
            )
            .replace(
                "window.send =",
                "Object.assign(replies,"
                + json.dumps({"page/desk/state": state, "page/live-revision": watch})
                + ");window.send =",
            )
        )
        monkeypatch.setattr(desk, "HOST_HTML", host_html)
        denied = []
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(viewport={"width": 960, "height": 820})
                page.set_default_timeout(5000)
                await page.context.route(
                    "**/*", lambda route: desk._serve_compiled_host(route, denied)
                )
                await page.goto("http://companion.local/host")
                frame = page.frames[1]
                await frame.locator(f'.dk-card[data-item-id="{item_id}"]').wait_for()
                await page.wait_for_function("!!window.sub")
                await (await open_draft(frame)).fill("KEEP_UNRELATED")
                assert (
                    await call_real_page(
                        api.page_desk_item_action,
                        body={"id": item_id, "action": "dismiss"},
                    )
                )[0] == 200
                packet = await asyncio.wait_for(anext(stream), timeout=3)
                event = json.loads(packet.split("data: ")[1])
                assert set(event) == {"revocation"}
                assert item_id not in packet and "WITHDRAW_THIS" not in packet
                assert event["revocation"] != watch["revocation"]
                assert (
                    await call_real_page(
                        api.page_live_revision, query=params, username="other"
                    )
                )[1] == other
                _, updated = await call_real_page(api.page_desk_state)
                await page.evaluate(
                    """([state, data])=>{
                    replies['page/desk/state']=state;
                    send({kind:'sse_message',subscriptionId:sub,data:JSON.stringify(data)});
                }""",
                    [updated, event],
                )
                await frame.locator(".dk-card").wait_for(state="detached")
                await page.wait_for_function(
                    "requests.filter(r=>r.endpoint==='page/desk/state').length===2"
                )
                await expect(await open_draft(frame)).to_have_value("KEEP_UNRELATED")
                assert "WITHDRAW_THIS" not in await frame.locator("body").text_content()
                # Simulate a closed stream and a withdrawal during the gap.
                await page.evaluate("""() => {
                    window.oldSubscription = sub;
                    replies['page/live-revision']={revocation:'a'.repeat(32)};
                    send({kind:'sse_state',subscriptionId:sub,state:'closed'});
                }""")
                await page.wait_for_function("sub!==oldSubscription")
                await page.wait_for_function(
                    "requests.filter(r=>r.endpoint==='page/desk/state').length===3"
                )
                assert await page.evaluate("""requests.filter(q=>q.action==='sse:subscribe')
                    .every(q=>q.params?.watch==='revocations' && q.endpoint==='page/events')""")
                await page.evaluate("""() => send({kind:'sse_message',subscriptionId:oldSubscription,
                    data:JSON.stringify({revocation:'b'.repeat(32)})})""")
                await expect(await open_draft(frame)).to_have_value("KEEP_UNRELATED")
                assert (
                    await page.evaluate(
                        "requests.filter(r=>r.endpoint==='page/desk/state').length"
                    )
                    == 3
                )
                assert not denied
            finally:
                await browser.close()
    finally:
        if stream is not None:
            await stream.aclose()
        await soul.close()


@pytest.mark.asyncio
async def test_old_dismiss_cannot_clear_new_session(host):  # noqa: F811
    """A late write from the previous principal cannot invalidate a fresh desk."""
    from playwright.async_api import expect

    from tests.iris_stage2.test_live_console import DESK, open_draft

    card = {"id": "old", "kind": "note", "payload": {"text": "old"}}
    action = "page/desk/item_action"
    await host.evaluate("path => writeProbe=path", action)
    await host.evaluate("""() => {
      window.handleDeskWrite=()=>new Promise(resolve=>{window.finishWrite=resolve});
    }""")
    frame = await open_console(
        host, "shared-desk", {DESK: {"ok": True, "items": [card], "draft_scope": "old"}}
    )
    await frame.locator('.dk-card button[aria-label="撤回卡片"]').click()
    await frame.get_by_role("button", name="确认撤回").click()
    await host.wait_for_function("!!window.finishWrite")
    await host.evaluate("""() => {
      replies['page/desk/state']={ok:true,items:[],draft_scope:'new'};
      send({kind:'auth_changed',reason:'role_switched'});
    }""")
    await frame.locator(".dk-card").wait_for(state="detached")
    await (await open_draft(frame)).fill("NEW_UNSENT")
    await frame.evaluate(
        """()=>{window.notices=0;document.addEventListener('iris:source-revoked',()=>notices++)}"""
    )
    await host.evaluate("finishWrite({ok:true, data:{ok:true,action:'dismiss'}})")
    await frame.evaluate(
        "() => new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert await frame.evaluate("notices") == 0
    await expect(await open_draft(frame)).to_have_value("NEW_UNSENT")


@pytest.mark.asyncio
async def test_diary_title_rejection_clears_current_content(host):  # noqa: F811
    await host.evaluate("writeProbe='page/memory/diaries/title'")
    frame = await open_console(
        host,
        "diaries",
        {LIST: DIARIES, DETAIL: {"state": "available", "text": "PRIVATE_TITLE_SOURCE"}},
    )
    await frame.locator(".dy-body").wait_for()
    await frame.locator(".dy-reader .od-panel-actions button").last.click()
    await host.wait_for_function("calls.some(r=>r.endpoint===writeProbe)")
    await frame.locator(".dy-reader button").first.wait_for(state="detached")
    assert "PRIVATE_TITLE_SOURCE" not in await frame.locator("body").text_content()
    assert not await frame.locator(".dy-body").count()


@pytest.mark.asyncio
async def test_archive_notification_only_after_confirmation(tmp_path, monkeypatch):
    from tests.iris_stage2.test_detail_contract import (
        call_real_page,
        desk_mri_api,
        make_real_page_api,
    )

    api, soul = make_real_page_api(tmp_path, monkeypatch)

    async def current():
        status, value = await call_real_page(
            api.page_live_revision, query={"watch": "revocations"}
        )
        assert status == 200 and set(value) == {"revocation"}
        return value

    def archive(self, scope, persona, capsule_id, *, now_ts):
        if capsule_id == "missing":
            return 404, {"state": "unavailable"}
        return 200, {"state": "archived", "capsule_id": capsule_id}

    monkeypatch.setattr(desk_mri_api.DeskCapsuleService, "archive_capsule", archive)
    try:
        initial = await current()
        for capsule_id, status in [
            ("missing", 404),
            ("bad input", 400),
            ("confirmed", 200),
        ]:
            result = await call_real_page(
                api.page_desk_capsule_archive, body={"capsule_id": capsule_id}
            )
            assert result[0] == status
            assert (await current() != initial) == (status == 200)
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_identified_bridge_withdrawal_preserves_plain_draft_only_in_scope(host):  # noqa: F811
    from playwright.async_api import expect

    from tests.iris_stage2.test_live_console import DESK, open_draft

    frame = await open_console(
        host, "shared-desk", {DESK: {"ok": True, "draft_scope": "first", "items": []}}
    )
    await (await open_draft(frame)).fill("UNRELATED_DRAFT")
    await host.evaluate("send({kind:'source_revoked', itemId:'removed-item'})")
    await host.wait_for_function(
        "calls.filter(q=>q.endpoint==='page/desk/state').length===2"
    )
    await expect(await open_draft(frame)).to_have_value("UNRELATED_DRAFT")
    await host.evaluate("send({kind:'auth_changed', reason:'role_switched'})")
    await host.wait_for_function(
        "calls.filter(q=>q.endpoint==='page/desk/state').length===3"
    )
    await expect(await open_draft(frame)).to_have_value("")
