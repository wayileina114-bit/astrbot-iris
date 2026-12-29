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


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [409, 403])
async def test_cached_diary_revalidates_and_purges_on_revocation(host, status):  # noqa: F811
    """Switching back to a cached non-active diary must still revalidate and purge on denial."""
    frame = await open_console(
        host,
        "diaries",
        {LIST: DIARIES, DETAIL: {"state": "available", "text": "CACHED_PRIVATE_A"}},
    )
    await frame.locator(".dy-body").get_by_text("CACHED_PRIVATE_A").wait_for()
    # Switch to diary b so diary a remains in detailCache while no longer selected.
    await host.evaluate("replies['page/memory/diaries/detail']={state:'available',text:'SECOND_PRIVATE_B'}")
    await frame.locator(".dy-item").nth(1).click()
    await frame.locator(".dy-body").get_by_text("SECOND_PRIVATE_B").wait_for()
    # Hold detail requests and navigate back to cached diary a (isSameSelected == false).
    await host.evaluate("hold.push('page/memory/diaries/detail')")
    await frame.locator(".dy-item").nth(0).click()
    await host.wait_for_function("pending.length === 1")
    await host.evaluate(
        """st => send({kind:'response', requestId:pending.pop().requestId,
        ok:false, status:st, error:'Revoked', errorData:{state:'unavailable', revoked:true}})""",
        status,
    )
    await frame.evaluate(
        "() => new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert not await frame.locator(".dy-body").count()
    assert not await frame.locator(".dy-reader button").count()
    assert "CACHED_PRIVATE_A" not in await frame.locator("body").text_content()
    if status == 403:
        assert not await frame.locator(".dy-item").count()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["403", "409", "timeout", "valid_updated"])
async def test_f02_diary_revalidation_middle_frame_no_stale_leak(host, outcome):  # noqa: F811
    """F02: Hold revalidation for 2s across B -> previously visited A; assert 0 frames of stale A,
    neutral loading skeleton, disabled export/print/explore buttons, and clean handling on 403/409/timeout/valid."""
    from playwright.async_api import expect

    frame = await open_console(
        host,
        "diaries",
        {LIST: DIARIES, DETAIL: {"state": "available", "text": "CACHED_PRIVATE_A"}},
    )
    await frame.locator(".dy-body").get_by_text("CACHED_PRIVATE_A").wait_for()

    # Visit diary b so diary a was previously visited (layout hint exists).
    await host.evaluate(
        "replies['page/memory/diaries/detail']={state:'available',text:'SECOND_PRIVATE_B'}"
    )
    await frame.locator(".dy-item").nth(1).click()
    await frame.locator(".dy-body").get_by_text("SECOND_PRIVATE_B").wait_for()

    # Install a MutationObserver + rAF frame spy inside the iframe to detect ANY frame leaking CACHED_PRIVATE_A.
    await frame.evaluate("""() => {
        window.__leakedFrames = 0;
        const check = () => {
            if ((document.body.textContent || '').includes('CACHED_PRIVATE_A')) {
                window.__leakedFrames += 1;
            }
        };
        window.__leakObserver = new MutationObserver(check);
        window.__leakObserver.observe(document.body, { childList: true, subtree: true, characterData: true });
    }""")

    await host.evaluate("hold.push('page/memory/diaries/detail')")
    await frame.locator(".dy-item").nth(0).click()
    await host.wait_for_function("pending.length === 1")

    # Hold revalidation pending for 2.0s and inspect middle frames across the wait.
    for _ in range(4):
        await host.wait_for_timeout(500)
        body_text = await frame.locator("body").text_content()
        aria_tree = await frame.locator(".dy-reader").aria_snapshot()
        assert "CACHED_PRIVATE_A" not in body_text
        assert "CACHED_PRIVATE_A" not in aria_tree
        await expect(frame.locator(".dy-revalidate-skeleton")).to_be_visible()
        for label in ("导出 Markdown", "打印手札", "去星图", "让猫猫起标题"):
            await expect(
                frame.locator(f'.dy-reader button[aria-label="{label}"]')
            ).to_be_disabled()

    assert await frame.evaluate("window.__leakedFrames") == 0

    if outcome == "403":
        await host.evaluate(
            """send({kind:'response', requestId:pending.pop().requestId,
            ok:false, status:403, error:'Forbidden', errorData:{state:'unavailable', revoked:true}})"""
        )
    elif outcome == "409":
        await host.evaluate(
            """send({kind:'response', requestId:pending.pop().requestId,
            ok:false, status:409, error:'Conflict', errorData:{state:'unavailable', revoked:true}})"""
        )
    elif outcome == "timeout":
        await host.evaluate(
            """send({kind:'response', requestId:pending.pop().requestId,
            ok:false, status:504, error:'Request timeout', errorData:{code:'timeout'}})"""
        )
    else:
        await host.evaluate(
            """answer(pending.pop().requestId, {state:'available', text:'VERIFIED_NEW_REV_A'})"""
        )

    await frame.evaluate(
        "() => new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert await frame.evaluate("window.__leakedFrames") == 0
    assert "CACHED_PRIVATE_A" not in await frame.locator("body").text_content()
    assert "CACHED_PRIVATE_A" not in await frame.locator(".dy-reader").aria_snapshot()

    if outcome == "valid_updated":
        await expect(frame.locator(".dy-body")).to_have_text("VERIFIED_NEW_REV_A")
        await expect(
            frame.locator('.dy-reader button[aria-label="导出 Markdown"]')
        ).to_be_enabled()
        await expect(
            frame.locator('.dy-reader button[aria-label="打印手札"]')
        ).to_be_enabled()
    else:
        assert not await frame.locator(".dy-body").count()
        assert not await frame.locator(".dy-reader button").count()
        if outcome == "403":
            assert not await frame.locator(".dy-item").count()


@pytest.mark.asyncio
async def test_f03_shared_desk_dismiss_blocks_early_get_and_refresh_nonce_races(host):  # noqa: F811
    """F03: An early in-flight GET resolving after dismiss begins, and a refreshNonce firing while
    the dismiss POST is pending, must NEVER lift the veil or restore parent/reply cards."""
    from playwright.async_api import expect

    from tests.iris_stage2.test_live_console import DESK, REFRESH, open_draft

    parent_card = {
        "id": "parent-1",
        "kind": "note",
        "payload": {"text": "SECRET_PARENT_CARD"},
    }
    reply_card = {
        "id": "reply-1",
        "kind": "note",
        "reply_to": "parent-1",
        "payload": {"text": "SECRET_REPLY_CARD"},
    }
    keep_card = {
        "id": "keep-1",
        "kind": "note",
        "payload": {"text": "SURVIVING_CARD"},
    }
    initial_state = {
        "ok": True,
        "draft_scope": "scope-a",
        "items": [parent_card, reply_card, keep_card],
    }

    await host.evaluate("writeProbe='page/desk/item_action'")
    await host.evaluate("""() => {
      window.postCount = 0;
      window.handleDeskWrite = (body) => {
        window.postCount += 1;
        return new Promise(resolve => { window.finishWrite = resolve; });
      };
    }""")

    frame = await open_console(host, "shared-desk", {DESK: initial_state})
    await frame.locator('.dk-card[data-item-id="parent-1"]').wait_for()
    await frame.locator('.dk-card[data-item-id="reply-1"]').wait_for()

    # Preserve an unreferenced plain draft in the same scope, then close the drawer via Escape.
    await (await open_draft(frame)).fill("PLAIN_DRAFT_KEEP")
    await host.keyboard.press("Escape")
    await expect(frame.locator("#dk-stationery-drawer")).to_be_hidden()

    # 1. Start an early GET before dismiss begins and hold it in pending.
    await host.evaluate("hold.push('page/desk/state')")
    await frame.locator('button[aria-label="刷新书桌"]').click()
    await host.wait_for_function(
        "pending.filter(r => r.endpoint === 'page/desk/state').length === 1"
    )
    early_get_id = await host.evaluate(
        "pending.find(r => r.endpoint === 'page/desk/state').requestId"
    )

    # 2. Trigger dismiss of parent-1 -> veil engages & readVersion advances immediately.
    await frame.locator('.dk-card[data-item-id="parent-1"] button[aria-label="撤回卡片"]').click()
    await frame.get_by_role("button", name="确认撤回").click()
    await host.wait_for_function("!!window.finishWrite")

    # Install a frame spy to catch ANY frame restoring parent or reply cards during veil.
    await frame.evaluate("""() => {
        window.__deskLeaks = 0;
        const scan = () => {
            const txt = document.body.textContent || '';
            if (txt.includes('SECRET_PARENT_CARD') || txt.includes('SECRET_REPLY_CARD')) {
                window.__deskLeaks += 1;
            }
        };
        scan();
        window.__deskObs = new MutationObserver(scan);
        window.__deskObs.observe(document.body, { childList: true, subtree: true, characterData: true });
    }""")
    assert await frame.evaluate("window.__deskLeaks") == 0

    # 3. Resolve the early in-flight GET with stale pre-dismiss items!
    await host.evaluate(
        "([id, data]) => answer(id, data)",
        [early_get_id, initial_state],
    )
    await frame.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    assert await frame.evaluate("window.__deskLeaks") == 0
    assert await frame.locator(".dk-card").count() == 0

    # 4. Fire refreshNonce (top toolbar refresh) while POST is STILL pending -> must coalesce (0 new desk GETs)!
    desk_gets_before = await host.evaluate(
        "calls.filter(c => c.endpoint === 'page/desk/state' && !c.params?.projection).length"
    )
    await frame.locator(REFRESH).click()
    await frame.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    desk_gets_during = await host.evaluate(
        "calls.filter(c => c.endpoint === 'page/desk/state' && !c.params?.projection).length"
    )
    assert desk_gets_during == desk_gets_before
    assert await frame.evaluate("window.__deskLeaks") == 0

    # 5. Finish the dismiss POST with updated authoritative server state -> veil lifts cleanly.
    await host.evaluate("""() => {
      hold.length = 0;
      replies['page/desk/state'] = {
        ok: true,
        draft_scope: 'scope-a',
        items: [{ id: 'keep-1', kind: 'note', payload: { text: 'SURVIVING_CARD' } }],
      };
      finishWrite({ ok: true, data: { ok: true, action: 'dismiss' } });
    }""")
    await frame.locator('.dk-card[data-item-id="keep-1"]').wait_for()
    assert await frame.evaluate("window.__deskLeaks") == 0
    assert await host.evaluate("window.postCount") == 1
    assert "SECRET_PARENT_CARD" not in await frame.locator("body").text_content()
    assert "SECRET_REPLY_CARD" not in await frame.locator("body").text_content()
    await expect(await open_draft(frame)).to_have_value("PLAIN_DRAFT_KEEP")


@pytest.mark.asyncio
async def test_f03_shared_desk_dismiss_timeout_no_retry_and_authoritative_reconcile(host):  # noqa: F811
    """F03: Dismiss POST timeout shows explicit '结果待核对', never auto-retries POST,
    and lifts veil only after authoritative GET confirms final server state."""
    from tests.iris_stage2.test_live_console import DESK

    card = {"id": "timeout-1", "kind": "note", "payload": {"text": "TIMEOUT_CARD_BODY"}}
    await host.evaluate("writeProbe='page/desk/item_action'")
    await host.evaluate("""() => {
      window.timeoutPostCount = 0;
      window.handleDeskWrite = () => {
        window.timeoutPostCount += 1;
        return new Promise(resolve => { window.finishTimeoutWrite = resolve; });
      };
    }""")

    frame = await open_console(
        host, "shared-desk", {DESK: {"ok": True, "draft_scope": "scope-t", "items": [card]}}
    )
    await frame.locator('.dk-card[data-item-id="timeout-1"]').wait_for()

    await frame.locator('.dk-card[data-item-id="timeout-1"] button[aria-label="撤回卡片"]').click()
    await frame.get_by_role("button", name="确认撤回").click()
    await host.wait_for_function("!!window.finishTimeoutWrite")
    assert await frame.locator(".dk-card").count() == 0

    # Simulate timeout on client even though server actually completed the dismiss.
    await host.evaluate("""() => {
      replies['page/desk/state'] = { ok: true, draft_scope: 'scope-t', items: [] };
      finishTimeoutWrite({ ok: false, status: 504, error: 'Request timeout', errorData: { code: 'timeout' } });
    }""")
    await frame.get_by_text("结果待核对", exact=False).first.wait_for(timeout=4000)
    await frame.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    assert await host.evaluate("window.timeoutPostCount") == 1
    assert await frame.locator(".dk-card").count() == 0
    assert "TIMEOUT_CARD_BODY" not in await frame.locator("body").text_content()


@pytest.mark.asyncio
async def test_f06_f07_routing_app_dedups_settings_gets_and_preserves_drafts_across_6_outcomes(host):  # noqa: F811
    """F06+F07: Verify exact page/settings GET counts (0 first paint, <=6 discovery, 1 known-section reload/save)
    and draft preservation + submit locking across conflict, partial failure, save_failed, saved_reload_failed, timeout, and saved."""
    import json

    from playwright.async_api import expect

    model_routes = {
        "state": "available",
        "defaults": [],
        "providers": [{"id": "prov-a"}, {"id": "prov-b"}],
        "groups": [
            {
                "plugin": "astrbot_plugin_cat_companion",
                "name": "记忆与摘要",
                "routes": [
                    {
                        "task": "摘要模型",
                        "model": "gpt-4o",
                        "provider": "prov-a",
                        "state": "direct",
                        "path": "memory.memory_summary.provider_id",
                    }
                ],
            }
        ],
    }

    await host.set_viewport_size({"width": 1280, "height": 820})

    # Serve a clean dedicated host document on http://companion.local/f06-host for deterministic GET/POST tracking.
    custom_host_html = (
        """<!doctype html><meta charset="utf-8">
<style>html,body,iframe{border:none;margin:0;width:100%;height:100%;display:block}</style>
<script>
(() => {
  const ch = "astrbot-plugin-page";
  window.calls = [];
  window.writeProbe = "page/settings";
  window.settingsGets = [];
  window.settingsPosts = [];
  window.failMemoryGet = false;
  window.postMode = "conflict";
  window.serverRev = 1;
  window.serverVal = "prov-a";
  window.routesReply = """
        + json.dumps(model_routes)
        + """;
  const send = m => document.querySelector("iframe").contentWindow.postMessage({channel: ch, ...m}, location.origin);
  window.addEventListener("message", ({data: q}) => {
    if (q?.channel !== ch) return;
    if (q.kind === "ready") send({kind: "context", context: {username: "u1", isDark: false}});
    if (q.kind !== "request") return;
    window.calls.push(q);
    if (q.action === "api:get" && q.endpoint === "page/model-routes") {
      send({kind: "response", requestId: q.requestId, ok: true, data: window.routesReply});
      return;
    }
    if (q.action === "api:get" && q.endpoint === "page/settings") {
      const sec = q.params?.section || "";
      window.settingsGets.push(sec);
      if (sec === "memory" && window.failMemoryGet) {
        send({kind: "response", requestId: q.requestId, ok: false, status: 503, error: "section down"});
        return;
      }
      const fields = sec === "memory"
        ? [{ path: "memory.memory_summary.provider_id", label: "摘要模型", type: "text", value: window.serverVal }]
        : [];
      send({kind: "response", requestId: q.requestId, ok: true, data: { state: "available", section: sec, revision: window.serverRev, fields }});
      return;
    }
    if (q.action === "api:post" && q.endpoint === "page/settings") {
      window.settingsPosts.push(q.body);
      if (window.postMode === "timeout") {
        send({kind: "response", requestId: q.requestId, ok: false, status: 504, error: "Request timeout", errorData: { code: "timeout" }});
        return;
      }
      if (window.postMode === "saved") {
        window.serverRev += 1;
        window.serverVal = q.body.changes["memory.memory_summary.provider_id"];
        send({kind: "response", requestId: q.requestId, ok: true, data: {
          state: "saved", section: "memory", revision: window.serverRev,
          fields: [{ path: "memory.memory_summary.provider_id", label: "摘要模型", type: "text", value: window.serverVal }]
        }});
        return;
      }
      send({kind: "response", requestId: q.requestId, ok: true, data: { state: window.postMode }});
    }
  });
})();
</script><iframe src="/模型分工/index.html"></iframe>"""
    )
    await host.route(
        "http://companion.local/f06-host",
        lambda route: route.fulfill(content_type="text/html", body=custom_host_html),
    )
    await host.goto("http://companion.local/f06-host")

    frame = host.frames[1]
    await frame.locator(".pb-bank").first.wait_for()
    await frame.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

    # F07: Read-only first paint must emit 0 page/settings GETs!
    assert await host.evaluate("window.settingsGets.length") == 0

    # Open the bank and select the route -> first unknown discovery <= 6 GETs (never 12).
    await frame.locator(".pb-open").first.click()
    await frame.locator(".pb-port").first.click()
    editor = frame.locator(".pb-quick-bar input.od-input")
    await expect(editor).to_have_value("prov-a")
    discovery_gets = await host.evaluate("window.settingsGets.length")
    assert 1 <= discovery_gets <= 6

    # Edit draft to "prov-b" and submit -> conflict outcome preserves draft!
    await editor.fill("prov-b")
    save_btn = frame.locator(".pb-quick-bar button.od-btn--primary")
    await save_btn.click()
    await frame.locator('.pb-quick-notice[role="alert"]').first.wait_for()
    await expect(editor).to_have_value("prov-b")

    # Partial section failure during conflict reload: must NOT clear conflictNotice OR discard draft!
    await host.evaluate("window.settingsGets.length = 0; window.failMemoryGet = true;")
    await frame.get_by_role("button", name="重新读取最新值").click()
    await frame.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    # F07: Only the 1 known owning section ('memory') was requested!
    assert await host.evaluate("window.settingsGets") == ["memory"]
    await expect(frame.locator('.pb-quick-notice[role="alert"]').first).to_be_visible()
    assert "prov-b" in await frame.locator(".pb-quick-bar").inner_text()

    # Now memory section recovers with serverRev=2 -> conflictNotice clears AND draft "prov-b" is STILL preserved!
    await host.evaluate("window.settingsGets.length = 0; window.failMemoryGet = false; window.serverRev = 2;")
    await frame.get_by_role("button", name="重新读取最新值").click()
    await expect(editor).to_have_value("prov-b")
    assert await host.evaluate("window.settingsGets") == ["memory"]
    await expect(frame.locator('.pb-quick-notice[role="alert"]')).to_have_count(0)

    # save_failed -> keeps draft & allows retry
    await host.evaluate("window.postMode = 'save_failed'")
    await save_btn.click()
    await frame.locator('.pb-quick-notice[role="alert"]').first.wait_for()
    await expect(editor).to_have_value("prov-b")
    await expect(save_btn).to_be_enabled()

    # saved_reload_failed -> locks submit button against reusing stale revision & 0 auto-POST!
    await host.evaluate("window.postMode = 'saved_reload_failed'")
    posts_before = await host.evaluate("window.settingsPosts.length")
    await save_btn.click()
    await expect(save_btn).to_contain_text("请先刷新核对")
    await expect(save_btn).to_be_disabled()
    assert await host.evaluate("window.settingsPosts.length") == posts_before + 1

    # Verify after reload failure -> strictly 1 GET for known section; server still has prov-a vs draft prov-b,
    # so R02 reconciliation keeps submit locked with diverged-value notice until explicit user acknowledgement!
    await host.evaluate("window.settingsGets.length = 0; window.serverRev = 3;")
    await frame.get_by_role("button", name="刷新核对", exact=True).click()
    await expect(frame.locator('.pb-quick-notice[role="alert"]').first).to_contain_text("prov-a")
    await expect(frame.locator('.pb-quick-notice[role="alert"]').first).to_contain_text("prov-b")
    assert await host.evaluate("window.settingsGets") == ["memory"]
    await expect(save_btn).to_be_disabled()
    await frame.get_by_role("button", name="确认已知晓并解锁", exact=True).click()
    await expect(save_btn).to_be_enabled()

    # Timeout -> unknown/timeout outcome locks submit & never auto-POSTs!
    await host.evaluate("window.postMode = 'timeout'")
    posts_before = await host.evaluate("window.settingsPosts.length")
    await save_btn.click()
    await expect(save_btn).to_contain_text("请先刷新核对")
    await expect(save_btn).to_be_disabled()
    assert await host.evaluate("window.settingsPosts.length") == posts_before + 1

    # Verify (server still has prov-a -> diverged -> explicit acknowledge) then perform final successful save!
    await host.evaluate("window.settingsGets.length = 0; window.serverRev = 4; window.postMode = 'saved';")
    await frame.get_by_role("button", name="刷新核对", exact=True).click()
    await expect(save_btn).to_be_disabled()
    await frame.get_by_role("button", name="确认已知晓并解锁", exact=True).click()
    await expect(save_btn).to_be_enabled()
    await host.evaluate("window.settingsGets.length = 0")
    await save_btn.click()
    await expect(save_btn).to_contain_text("已保存")
    await expect(editor).to_have_value("prov-b")
    await expect(save_btn).to_be_disabled()  # Clean again after saved!
    assert await host.evaluate("window.settingsGets") == ["memory"]


@pytest.mark.asyncio
async def test_f06_rack_hub_settings_view_unifies_outcomes_and_preserves_draft_across_tabs(host):  # noqa: F811
    """F06: SettingsView inside RackHubView locks submit on saved_reload_failed/unknown, keeps
    notices until refresh succeeds, and preserves unsaved edits across RackHubView tab switches."""
    from playwright.async_api import expect

    from tests.iris_stage2.test_live_console import open_console

    memory_settings = {
        "state": "available",
        "section": "memory",
        "revision": 1,
        "fields": [
            {
                "path": "memory.memory_summary.provider_id",
                "label": "摘要模型",
                "type": "text",
                "value": "old-model",
            }
        ],
    }

    await host.evaluate("writeProbe='page/settings'")
    await host.evaluate("""() => {
      window.settingsPostOutcome = { ok: true, data: { state: 'saved_reload_failed' } };
      window.handleDeskWrite = async () => window.settingsPostOutcome;
    }""")

    frame = await open_console(
        host,
        "memory",
        {"page/settings": memory_settings},
    )
    field_input = frame.locator('#st-field-memory\\.memory_summary\\.provider_id')
    await expect(field_input).to_have_value("old-model")
    await field_input.fill("new-model-draft")

    # Switch to another RackHub module ('绘图节点') and back to '记忆与维护' -> draft MUST survive!
    await frame.locator('.rk-nav button:has-text("绘图节点")').click()
    await expect(frame.locator('.rk-nav button.is-active')).to_contain_text("绘图节点")
    await frame.locator('.rk-nav button:has-text("记忆与维护")').click()
    await expect(frame.locator('.rk-nav button.is-active')).to_contain_text("记忆与维护")
    visible_input = frame.locator('#st-field-memory\\.memory_summary\\.provider_id >> visible=true')
    await expect(visible_input).to_have_value("new-model-draft")

    # Submit -> saved_reload_failed locks submit button and shows alert notice!
    submit_btn = frame.locator('.st-toolbar-btns button[type="submit"] >> visible=true')
    await submit_btn.click()
    await frame.locator('.st-outcome-notice[role="alert"]').wait_for()
    await expect(submit_btn).to_be_disabled()
    await expect(visible_input).to_have_value("new-model-draft")

    # Click '刷新核对' -> server still returns old-model vs submitted new-model-draft,
    # so R02 keeps submit locked with diverged-value notice until explicit user acknowledgement!
    await frame.locator('.st-outcome-notice button', has_text="刷新核对").click()
    await expect(frame.locator('.st-outcome-notice[role="alert"]')).to_contain_text("old-model")
    await expect(frame.locator('.st-outcome-notice[role="alert"]')).to_contain_text("new-model-draft")
    await expect(submit_btn).to_be_disabled()
    await frame.locator('.st-outcome-notice button', has_text="确认已知晓并解锁").click()
    await expect(frame.locator('.st-outcome-notice')).to_have_count(0)
    await expect(submit_btn).to_be_enabled()
    await expect(visible_input).to_have_value("new-model-draft")


@pytest.mark.asyncio
async def test_f02_diary_load_list_removing_revalidating_entry_clears_skeleton(host):  # noqa: F811
    """F02: If loadList removes a previously visited diary while its detail revalidation is pending,
    the revalidation skeleton clears instead of sticking permanently."""
    from playwright.async_api import expect

    frame = await open_console(
        host,
        "diaries",
        {LIST: DIARIES, DETAIL: {"state": "available", "text": "CACHED_PRIVATE_A"}},
    )
    await frame.locator(".dy-body").get_by_text("CACHED_PRIVATE_A").wait_for()

    await host.evaluate(
        "replies['page/memory/diaries/detail']={state:'available',text:'SECOND_PRIVATE_B'}"
    )
    await frame.locator(".dy-item").nth(1).click()
    await frame.locator(".dy-body").get_by_text("SECOND_PRIVATE_B").wait_for()

    # Click diary a to enter revalidating skeleton state, holding detail request.
    await host.evaluate("hold.push('page/memory/diaries/detail')")
    await frame.locator(".dy-item").nth(0).click()
    await host.wait_for_function("pending.length === 1")
    await expect(frame.locator(".dy-revalidate-skeleton")).to_be_visible()

    # Refresh list with diary a removed (only diary b remains with its original entry_id & revision).
    await host.evaluate(
        "d => { replies['page/memory/diaries'] = { state: 'available', diaries: [d] }; }",
        DIARIES["diaries"][1],
    )
    await frame.locator('.dy-index-head button[aria-label="刷新"]').click()
    await expect(frame.locator(".dy-revalidate-skeleton")).to_have_count(0)
    await expect(frame.locator(".dy-body")).to_have_text("SECOND_PRIVATE_B")
    await expect(
        frame.locator('.dy-reader button[aria-label="导出 Markdown"]')
    ).to_be_enabled()


@pytest.mark.asyncio
async def test_f03_sse_source_revoked_during_inflight_dismiss_keeps_veil_until_post_settles(host):  # noqa: F811
    """F03: An SSE iris:source-revoked event arriving while a local dismiss POST is still in-flight
    must NOT prematurely lift the veil or issue pre-dismiss desk GETs, and must reconcile once POST settles."""
    from tests.iris_stage2.test_live_console import DESK

    parent_card = {"id": "p-race", "kind": "note", "payload": {"text": "STALE_PARENT_RACE"}}
    keep_card = {"id": "k-race", "kind": "note", "payload": {"text": "KEEP_CARD_RACE"}}
    initial_state = {"ok": True, "draft_scope": "scope-r", "items": [parent_card, keep_card]}

    await host.evaluate("writeProbe='page/desk/item_action'")
    await host.evaluate("""() => {
      window.racePostCount = 0;
      window.handleDeskWrite = () => {
        window.racePostCount += 1;
        return new Promise(resolve => { window.finishRaceWrite = resolve; });
      };
    }""")

    frame = await open_console(host, "shared-desk", {DESK: initial_state})
    await frame.locator('.dk-card[data-item-id="p-race"]').wait_for()

    # Start local dismiss -> veil engages and POST is held in-flight.
    await frame.locator('.dk-card[data-item-id="p-race"] button[aria-label="撤回卡片"]').click()
    await frame.get_by_role("button", name="确认撤回").click()
    await host.wait_for_function("!!window.finishRaceWrite")

    await frame.evaluate("""() => {
        window.__raceLeaks = 0;
        const scan = () => {
            if ((document.body.textContent || '').includes('STALE_PARENT_RACE')) {
                window.__raceLeaks += 1;
            }
        };
        scan();
        window.__raceObs = new MutationObserver(scan);
        window.__raceObs.observe(document.body, { childList: true, subtree: true, characterData: true });
    }""")
    desk_gets_before = await host.evaluate(
        "calls.filter(c => c.endpoint === 'page/desk/state' && !c.params?.projection).length"
    )

    # Dispatch concurrent SSE iris:source-revoked while the dismiss POST is STILL pending!
    await frame.evaluate(
        "document.dispatchEvent(new CustomEvent('iris:source-revoked', { detail: { reason: 'desk_scope_withdrawn' } }))"
    )
    await frame.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    desk_gets_during = await host.evaluate(
        "calls.filter(c => c.endpoint === 'page/desk/state' && !c.params?.projection).length"
    )
    assert desk_gets_during == desk_gets_before
    assert await frame.locator(".dk-card").count() == 0
    assert await frame.evaluate("window.__raceLeaks") == 0

    # Now finish the dismiss POST with updated authoritative state -> single GET reconciles cleanly!
    await host.evaluate("""() => {
      replies['page/desk/state'] = {
        ok: true,
        draft_scope: 'scope-r',
        items: [{ id: 'k-race', kind: 'note', payload: { text: 'KEEP_CARD_RACE' } }],
      };
      finishRaceWrite({ ok: true, data: { ok: true, action: 'dismiss' } });
    }""")
    await frame.locator('.dk-card[data-item-id="k-race"]').wait_for()
    assert await frame.evaluate("window.__raceLeaks") == 0
    assert await host.evaluate("window.racePostCount") == 1
    assert "STALE_PARENT_RACE" not in await frame.locator("body").text_content()


@pytest.mark.asyncio
async def test_f06_cross_account_auth_changed_clears_settings_drafts_and_retry_preserves_same_scope(host):  # noqa: F811
    """F06: (1) Switching back to a SettingsView tab when GET fails and clicking '重读' must NOT discard
    same-scope persisted drafts; (2) iris:auth-changed while RackHubView is unmounted must clear all drafts."""
    from playwright.async_api import expect

    from tests.iris_stage2.test_live_console import open_console

    memory_settings = {
        "state": "available",
        "section": "memory",
        "revision": 1,
        "fields": [
            {
                "path": "memory.memory_summary.provider_id",
                "label": "摘要模型",
                "type": "text",
                "value": "old-model",
            }
        ],
    }

    frame = await open_console(host, "memory", {"page/settings": memory_settings})
    field_input = frame.locator('#st-field-memory\\.memory_summary\\.provider_id')
    await expect(field_input).to_have_value("old-model")
    await field_input.fill("USER_A_PRIVATE_DRAFT")

    # 1. Switch to Drawing tab, break memory GET (503), switch back -> snapshot is null.
    await frame.locator('.rk-nav button:has-text("绘图节点")').click()
    await expect(frame.locator('.rk-nav button.is-active')).to_contain_text("绘图节点")
    await host.evaluate("replies['page/settings'] = { state: 'unavailable' }")
    await frame.locator('.rk-nav button:has-text("记忆与维护")').click()
    await expect(frame.locator('.rk-nav button.is-active')).to_contain_text("记忆与维护")
    await frame.locator('.st-status[data-state="error"] >> visible=true').wait_for()

    # Recover memory GET and click manual '重读' -> same-scope draft MUST be preserved!
    await host.evaluate(
        "s => { replies['page/settings'] = s; }",
        memory_settings,
    )
    await frame.locator('.st-toolbar-btns button:has-text("重读") >> visible=true').click()
    visible_input = frame.locator('#st-field-memory\\.memory_summary\\.provider_id >> visible=true')
    await expect(visible_input).to_have_value("USER_A_PRIVATE_DRAFT")

    # 2. Navigate away to Home (unmounting RackHubView & SettingsView), then fire iris:auth-changed!
    await frame.locator('.nso-nav-btn[aria-label="观星台"]').click()
    await expect(frame.locator(".rk-shell")).to_have_count(0)
    await frame.evaluate(
        "document.dispatchEvent(new CustomEvent('iris:auth-changed', { detail: { reason: 'context_identity_changed' } }))"
    )
    await frame.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )

    # User B navigates back to RackHub memory settings -> MUST NOT see USER_A_PRIVATE_DRAFT!
    await frame.locator('.nso-nav-btn[aria-label="机架中枢"]').click()
    await frame.locator('.rk-nav button:has-text("记忆与维护")').click()
    user_b_input = frame.locator('#st-field-memory\\.memory_summary\\.provider_id >> visible=true')
    await expect(user_b_input).to_have_value("old-model")
    assert "USER_A_PRIVATE_DRAFT" not in await frame.locator("body").text_content()


@pytest.mark.asyncio
async def test_r02_decoupled_pending_write_ledger_survives_close_reset_remount_and_reconciles(host):  # noqa: F811
    """R02: PendingWriteRecord is decoupled from editable drafts: closing PatchBay quickbar,
    resetting SettingsView draft, or switching RackHub modules NEVER clears the pending lock/warning;
    read-only reconcile distinguishes field_missing, value_diverged, value_matched_reload_unconfirmed,
    and verified_match with ZERO duplicate POSTs."""
    from playwright.async_api import expect

    model_routes = {
        "state": "available",
        "defaults": [],
        "providers": [{"id": "prov-a"}, {"id": "prov-b"}],
        "groups": [
            {
                "plugin": "astrbot_plugin_cat_companion",
                "name": "记忆与摘要",
                "routes": [
                    {
                        "task": "摘要模型",
                        "model": "gpt-4o",
                        "provider": "prov-a",
                        "state": "direct",
                        "path": "memory.memory_summary.provider_id",
                    }
                ],
            }
        ],
    }
    memory_settings = {
        "state": "available",
        "section": "memory",
        "revision": 1,
        "fields": [
            {
                "path": "memory.memory_summary.provider_id",
                "label": "摘要模型",
                "type": "text",
                "value": "prov-a",
            }
        ],
    }

    await host.set_viewport_size({"width": 1280, "height": 820})
    await host.evaluate("writeProbe='page/settings'")
    await host.evaluate("""() => {
      window.r02Posts = [];
      window.r02NextPost = { ok: true, data: { state: 'saved_reload_failed' } };
      window.handleDeskWrite = async (body) => {
        window.r02Posts.push(body);
        return window.r02NextPost;
      };
    }""")

    frame = await open_console(
        host,
        "routing",
        {"page/model-routes": model_routes, "page/settings": memory_settings},
    )

    # 1. PatchBay: edit -> saved_reload_failed -> closeQuickBar() -> switch module -> remount -> reopen!
    await frame.locator(".pb-open").first.click()
    await frame.locator(".pb-port").first.click()
    editor = frame.locator(".pb-quick-bar input.od-input")
    save_btn = frame.locator(".pb-quick-bar button.od-btn--primary")
    await expect(editor).to_have_value("prov-a")
    await editor.fill("prov-b")
    await save_btn.click()
    await expect(save_btn).to_be_disabled()
    await expect(frame.locator('.pb-quick-notice[role="alert"]')).to_be_visible()
    assert await host.evaluate("window.r02Posts.length") == 1

    # Close quickbar (abandons editable draft ONLY) -> switch module to 绘图节点 -> return to 模型分工 -> reopen!
    await frame.locator(".pb-quick-bar .pb-close").click()
    await expect(frame.locator(".pb-quick-bar")).to_have_count(0)
    await frame.locator('.rk-nav button:has-text("绘图节点")').click()
    await expect(frame.locator('.rk-nav button.is-active')).to_contain_text("绘图节点")
    await frame.locator('.rk-nav button:has-text("模型分工")').click()
    await frame.locator(".pb-open").first.click()
    await frame.locator(".pb-port").first.click()

    # Pending write lock & notice MUST STILL BE ENFORCED even though editable draft was abandoned!
    await expect(save_btn).to_be_disabled()
    await expect(save_btn).to_contain_text("请先刷新核对")
    await expect(frame.locator('.pb-quick-notice[role="alert"]')).to_be_visible()

    # 2a. Read-only reconcile: field_missing -> MUST stay locked & NEVER allow blind unlock!
    await host.evaluate("""() => {
      replies['page/settings'] = { state: 'available', section: 'memory', revision: 2, fields: [] };
    }""")
    await frame.get_by_role("button", name="刷新核对", exact=True).click()
    await expect(frame.locator('.pb-quick-notice[role="alert"]')).to_contain_text("未在最新配置中找到该字段")
    await expect(frame.get_by_role("button", name="确认已知晓并解锁")).to_have_count(0)

    # 2b. Read-only reconcile: value_diverged -> shows BOTH server value & submitted value, stays locked!
    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory', revision: 2,
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-c' }],
      };
    }""")
    await frame.get_by_role("button", name="刷新核对", exact=True).click()
    notice = frame.locator('.pb-quick-notice[role="alert"]').first
    await expect(notice).to_contain_text("prov-c")
    await expect(notice).to_contain_text("prov-b")
    await expect(save_btn).to_be_disabled()

    # 2c. Read-only reconcile: value_matched_reload_unconfirmed (after saved_reload_failed) ->
    # notes reload unconfirmed and stays locked until explicit user acknowledgement!
    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory', revision: 3,
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-b' }],
      };
    }""")
    await frame.get_by_role("button", name="刷新核对", exact=True).click()
    await expect(notice).to_contain_text("值已核对")
    await expect(notice).to_contain_text("热重载运行状态待确认")
    await expect(save_btn).to_be_disabled()
    assert await host.evaluate("window.r02Posts.length") == 1  # Zero duplicate POSTs!

    # Explicit user confirmation clears lock!
    await frame.get_by_role("button", name="确认已知晓并解锁", exact=True).click()
    await expect(frame.locator('.pb-quick-notice[role="alert"]')).to_have_count(0)

    # 3. SettingsView: timeout -> resetDraft() ('撤销') -> lock & warning STILL enforced ->
    # pure timeout reconciled with matching server value -> verified_match unlocks cleanly!
    await frame.locator('.rk-nav button:has-text("记忆与维护")').click()
    st_input = frame.locator('#st-field-memory\\.memory_summary\\.provider_id >> visible=true')
    st_submit = frame.locator('.st-toolbar-btns button[type="submit"] >> visible=true')
    st_reset = frame.locator('.st-toolbar-btns button:has-text("撤销") >> visible=true')
    await expect(st_input).to_have_value("prov-b")
    await host.evaluate("""() => {
      window.r02NextPost = { ok: false, status: 504, error: 'Request timeout', errorData: { code: 'timeout' } };
    }""")
    await st_input.fill("prov-timeout-val")
    await st_submit.click()
    await expect(frame.locator('.st-outcome-notice[role="alert"]')).to_be_visible()
    await expect(st_submit).to_be_disabled()
    assert await host.evaluate("window.r02Posts.length") == 2

    # Click '撤销' (resetDraft) -> resets editable input ONLY, NEVER clears PendingWriteRecord!
    await st_reset.click()
    await expect(st_input).to_have_value("prov-b")
    await expect(frame.locator('.st-outcome-notice[role="alert"]')).to_be_visible()
    await expect(st_submit).to_contain_text("请先刷新核对")
    await expect(st_submit).to_be_disabled()

    # Reconcile pure timeout against server value matching submitted 'prov-timeout-val' -> verified_match unlocks!
    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory', revision: 4,
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-timeout-val' }],
      };
    }""")
    await frame.locator('.st-outcome-notice button', has_text="刷新核对").click()
    await expect(frame.locator('.st-outcome-notice')).to_have_count(0)
    await expect(st_input).to_have_value("prov-timeout-val")
    assert await host.evaluate("window.r02Posts.length") == 2  # Zero duplicate POSTs!


@pytest.mark.asyncio
async def test_r03_shared_desk_delayed_commit_after_timeout_masks_until_absent(host):  # noqa: F811
    """R03: Dismiss POST times out (504), first GET still returns timeout-1 + referencing reply + keep-2 ->
    zero body/image flash for timeout-1 & reply, zero media GET for timeout-1, keep-2 remains usable,
    zero retry POST, and second GET without timeout-1 clears placeholder cleanly."""
    from playwright.async_api import expect

    from tests.iris_stage2.test_live_console import DESK, PIXEL

    timeout_sha = "a" * 64
    timeout_card = {
        "id": "timeout-1",
        "kind": "photo",
        "pinned": True,
        "payload": {
            "title": "SECRET_TIMEOUT_TITLE",
            "text": "SECRET_TIMEOUT_BODY",
            "media": f"/astrbot_plugin_cat_companion/page/desk/media?sha256={timeout_sha}",
        },
    }
    reply_card = {
        "id": "reply-timeout-1",
        "kind": "note",
        "reply_to": "timeout-1",
        "payload": {
            "title": "SECRET_REPLY_TITLE",
            "text": "SECRET_REPLY_BODY",
        },
    }
    keep_card = {
        "id": "keep-2",
        "kind": "note",
        "payload": {
            "title": "KEEP_TITLE",
            "text": "KEEP_CONFIRMED_BODY",
        },
    }
    initial_state = {
        "ok": True,
        "draft_scope": "scope-r03",
        "items": [timeout_card, reply_card, keep_card],
    }

    await host.evaluate("writeProbe='page/desk/item_action'")
    await host.evaluate("""() => {
      window.r03PostCount = 0;
      window.handleDeskWrite = () => {
        window.r03PostCount += 1;
        return new Promise(resolve => { window.finishR03Write = resolve; });
      };
    }""")

    frame = await open_console(
        host,
        "shared-desk",
        {DESK: initial_state, "page/desk/media": {"image": PIXEL}},
    )
    await frame.locator('.dk-card[data-item-id="timeout-1"]').wait_for()
    await frame.locator('.dk-card[data-item-id="keep-2"]').wait_for()

    # Dismiss timeout-1
    await frame.locator('.dk-card[data-item-id="timeout-1"] button[aria-label="撤回卡片"]').click()
    await frame.get_by_role("button", name="确认撤回").click()
    await host.wait_for_function("!!window.finishR03Write")

    # Reset media call baseline & install frame-by-frame leak spy BEFORE resolving timeout!
    media_before = await host.evaluate(
        "calls.filter(c => c.endpoint === 'page/desk/media').length"
    )
    await frame.evaluate("""() => {
      window.__r03Leaks = 0;
      const check = () => {
        const txt = document.body.textContent || '';
        const badTokens = ['SECRET_TIMEOUT_TITLE', 'SECRET_TIMEOUT_BODY', 'SECRET_REPLY_TITLE', 'SECRET_REPLY_BODY'];
        if (badTokens.some(t => txt.includes(t))) window.__r03Leaks += 1;
        const placeholderImgs = document.querySelectorAll('[data-unconfirmed-dismiss="true"] img');
        if (placeholderImgs.length > 0) window.__r03Leaks += 1;
      };
      check();
      window.__r03Obs = new MutationObserver(check);
      window.__r03Obs.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true });
    }""")

    # Simulate client timeout (504) while server's first GET STILL returns timeout-1 + reply + keep-2!
    await host.evaluate("""() => {
      finishR03Write({ ok: false, status: 504, error: 'Request timeout', errorData: { code: 'timeout' } });
    }""")

    # Wait for keep-2 to render normally alongside unconfirmed placeholders
    await frame.locator('.dk-card[data-item-id="keep-2"]').wait_for()
    await expect(frame.locator('[data-item-id="timeout-1"][data-unconfirmed-dismiss="true"]')).to_be_visible()
    await expect(frame.locator('[data-item-id="timeout-1"]')).to_contain_text("撤回结果待核对")
    await expect(frame.locator('[data-item-id="reply-timeout-1"][data-unconfirmed-dismiss="true"]')).to_be_visible()
    assert await frame.evaluate("window.__r03Leaks") == 0
    assert await host.evaluate("window.r03PostCount") == 1
    assert await host.evaluate(
        "calls.filter(c => c.endpoint === 'page/desk/media').length"
    ) == media_before

    # Confirmed sibling keep-2 remains fully usable!
    await frame.locator('.dk-card[data-item-id="keep-2"] .dk-read-btn').click()
    await expect(frame.locator('.dk-modal[role="dialog"]')).to_contain_text("KEEP_CONFIRMED_BODY")
    await frame.locator('.dk-modal button[aria-label="关闭"]').click()

    # Remounting SharedDesk within the same account STILL protects against flash!
    await frame.locator('.nso-nav-btn[aria-label="观星台"]').click()
    await frame.locator(".ps-root").wait_for()
    await frame.locator('.nso-nav-btn[aria-label="共享书桌"]').click()
    await frame.locator('.dk-card[data-item-id="keep-2"]').wait_for()
    await expect(frame.locator('[data-item-id="timeout-1"][data-unconfirmed-dismiss="true"]')).to_be_visible()
    assert await frame.evaluate("window.__r03Leaks") == 0
    assert await host.evaluate("window.r03PostCount") == 1

    # Second authoritative GET returns only [keep-2] -> placeholder clears cleanly!
    await host.evaluate("""(keep) => {
      replies['page/desk/state'] = { ok: true, draft_scope: 'scope-r03', items: [keep] };
    }""", keep_card)
    await frame.locator('[data-item-id="timeout-1"] button:has-text("重新核对")').click()
    await expect(frame.locator('[data-unconfirmed-dismiss="true"]')).to_have_count(0)
    await expect(frame.locator('.dk-card[data-item-id="keep-2"]')).to_be_visible()
    assert await frame.evaluate("window.__r03Leaks") == 0
    assert await host.evaluate("window.r03PostCount") == 1


@pytest.mark.asyncio
async def test_f02_r03_diary_same_entry_first_visit_print_guard_and_ttl_visibility_revalidate(host):  # noqa: F811
    """F02/R03: (a) same-entry refresh hides .dy-body behind skeleton & print media hides body;
    (b) first visit to entry without layout hint hides previous .dy-body;
    (c) visibilitychange after LAYOUT_HINT_TTL_MS triggers revalidation."""
    from playwright.async_api import expect

    frame = await open_console(
        host,
        "diaries",
        {LIST: DIARIES, DETAIL: {"state": "available", "text": "FIRST_ENTRY_PRIVATE"}},
    )
    await frame.locator(".dy-body").get_by_text("FIRST_ENTRY_PRIVATE").wait_for()

    # (b) First visit to diary b (no layout hint yet!) -> previous .dy-body MUST be hidden behind skeleton!
    await host.evaluate("hold.push('page/memory/diaries/detail')")
    await frame.locator(".dy-item").nth(1).click()
    await host.wait_for_function("pending.length === 1")
    await expect(frame.locator(".dy-revalidate-skeleton")).to_be_visible()
    assert await frame.locator(".dy-body").count() == 0
    assert "FIRST_ENTRY_PRIVATE" not in await frame.locator("body").text_content()

    # Also verify @media print guard while revalidating!
    await host.emulate_media(media="print")
    await expect(frame.locator(".dy-reader.dy-reader--revalidating")).to_have_count(1)
    assert await frame.locator(".dy-body").count() == 0
    assert await frame.locator(".dy-revalidate-skeleton").evaluate(
        "el => getComputedStyle(el).display"
    ) == "none"
    await host.emulate_media(media="screen")

    await host.evaluate(
        "answer(pending.pop().requestId, {state:'available', text:'SECOND_ENTRY_PRIVATE'})"
    )
    await expect(frame.locator(".dy-body")).to_have_text("SECOND_ENTRY_PRIVATE")

    # (a) Same-entry refresh (clicking currently selected diary b) -> hides .dy-body behind skeleton!
    await frame.locator(".dy-item").nth(1).click()
    await host.wait_for_function("pending.length === 1")
    await expect(frame.locator(".dy-revalidate-skeleton")).to_be_visible()
    assert await frame.locator(".dy-body").count() == 0
    assert "SECOND_ENTRY_PRIVATE" not in await frame.locator("body").text_content()
    await host.evaluate(
        "answer(pending.pop().requestId, {state:'available', text:'SECOND_ENTRY_REFRESHED'})"
    )
    await expect(frame.locator(".dy-body")).to_have_text("SECOND_ENTRY_REFRESHED")

    # (c) Advance Date.now() past LAYOUT_HINT_TTL_MS (60s) and fire visibilitychange -> triggers revalidation!
    await frame.evaluate("""() => {
      const realNow = Date.now.bind(Date);
      Date.now = () => realNow() + 65_000;
      document.dispatchEvent(new Event('visibilitychange'));
    }""")
    await host.wait_for_function("pending.length === 1")
    await expect(frame.locator(".dy-revalidate-skeleton")).to_be_visible()
    assert await frame.locator(".dy-body").count() == 0
    await host.evaluate(
        "answer(pending.pop().requestId, {state:'available', text:'SECOND_ENTRY_AFTER_TTL'})"
    )
    await expect(frame.locator(".dy-body")).to_have_text("SECOND_ENTRY_AFTER_TTL")


@pytest.mark.asyncio
async def test_r11_sandboxed_iframe_preload_error_no_infinite_reload_and_banner():
    """R11: Inside an opaque-origin sandboxed iframe (sandbox='allow-scripts allow-forms allow-downloads',
    NO allow-same-origin), sessionStorage throws SecurityError; a 404 lazy chunk triggers at most 1
    reload via window.name fallback, renders the inline recovery banner, notifies parent, and NEVER loops."""
    from urllib.parse import urlsplit

    from playwright.async_api import async_playwright, expect

    from tests.iris_stage2.test_live_console import CORE, _resolve_view_file

    sandbox_host_html = """<!doctype html><meta charset="utf-8">
<style>html,body,iframe{border:none;margin:0;width:100%;height:100%;display:block}</style>
<script>
  window.preloadMessages = [];
  window.iframeLoadCount = 0;
  window.addEventListener("message", (ev) => {
    if (ev.data?.type === "iris:preload-error") {
      window.preloadMessages.push(ev.data);
    }
    if (ev.data?.channel === "astrbot-plugin-page") {
      const q = ev.data;
      const target = document.querySelector("iframe").contentWindow;
      if (q.kind === "ready") {
        target.postMessage({ channel: q.channel, kind: "context", context: { username: "u1", isDark: false } }, "*");
      } else if (q.kind === "request") {
        const data = q.endpoint === "page/status"
          ? { state: "active", records: {} }
          : { ok: true, items: [] };
        target.postMessage({ channel: q.channel, kind: "response", requestId: q.requestId, ok: true, data }, "*");
      }
    }
  });
</script>
<iframe
  sandbox="allow-scripts allow-forms allow-downloads"
  src="/companion/index.html#shared-desk"
  onload="window.iframeLoadCount += 1"
></iframe>"""

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": 960, "height": 820})
            page.set_default_timeout(6000)

            async def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc != "companion.local":
                    return await route.abort()
                if url.path == "/sandbox-host":
                    return await route.fulfill(content_type="text/html", body=sandbox_host_html)
                if url.path == "/api/plugin/page/bridge-sdk.js":
                    return await route.fulfill(
                        path=CORE / "astrbot/dashboard/plugin_page_bridge.js",
                        content_type="application/javascript",
                    )
                if "SharedDeskView-" in url.path and url.path.endswith(".js"):
                    return await route.fulfill(status=404, body="Not found")
                path = _resolve_view_file(url.path)
                if path is not None:
                    return await route.fulfill(path=path)
                return await route.fulfill(status=404, body="Not found")

            await page.context.route("**/*", serve)
            await page.goto("http://companion.local/sandbox-host")

            # Wait for recovery banner inside the sandboxed iframe + parent postMessage
            await page.wait_for_function("window.preloadMessages.length >= 1", timeout=6000)
            frame = page.frames[1]
            banner = frame.locator('#iris-preload-recovery-banner[role="alert"]')
            await expect(banner).to_be_visible()
            await expect(banner).to_contain_text("资源已更新或加载失败，点击刷新恢复")
            await expect(banner.get_by_role("button", name="刷新页面")).to_be_visible()

            loads_after_banner = await page.evaluate("window.iframeLoadCount")
            assert loads_after_banner <= 2, f"Expected <= 2 loads (1 initial + max 1 reload), got {loads_after_banner}"

            # Verify sessionStorage really throws SecurityError in this opaque-origin iframe!
            storage_threw = await frame.evaluate("""() => {
              try { window.sessionStorage.getItem('test'); return false; } catch { return true; }
            }""")
            assert storage_threw is True

            # Wait 1.0s and confirm ZERO infinite reload loop!
            await page.wait_for_timeout(1000)
            assert await page.evaluate("window.iframeLoadCount") == loads_after_banner
            msgs = await page.evaluate("window.preloadMessages")
            assert any(m.get("type") == "iris:preload-error" and m.get("entry") == "companion" for m in msgs)
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_r02_reload_state_server_verified_recovery(host, tmp_path, monkeypatch):  # noqa: F811
    """N03-B: Backend P/main.py settings() emits reload_state + post-write revision on saved_reload_failed,
    and frontend R02 reconciliation keeps submit locked while reload_state=='reload_failed' and automatically
    unlocks as verified_match once server reports matching value with reload_state=='ok'."""
    from types import SimpleNamespace

    from playwright.async_api import expect

    from data.plugins.astrbot_plugin_cat_companion import main as companion_main
    from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api

    # Part A: Real P/main.py CompanionPageApi.settings() reload_state & revision contract
    api, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        class FakeConfig(dict):
            schema = {}

            async def compare_update_fields_async(self, updates, *, expected, guard):
                if not guard():
                    return False
                for k, v in expected.items():
                    if self.get(k) != v:
                        return False
                self.update(updates)
                return True

        cfg = FakeConfig({"k": "old-model"})
        reload_ok = [False]

        class FakeManager:
            async def reload(self, name):
                return reload_ok[0], None

        api.plugin.config = cfg
        api.plugin.context.companion_configuration = cfg
        api.plugin.context._star_manager = FakeManager()

        monkeypatch.setattr(
            companion_main.workspace_settings,
            "snapshot",
            lambda _ctx, c, sec: {
                "state": "available",
                "section": sec,
                "revision": f"rev-{c['k']}",
                "fields": [{"path": "k", "label": "K", "type": "text", "value": c["k"]}],
            },
        )
        monkeypatch.setattr(
            companion_main.workspace_settings,
            "merge_changes",
            lambda _ctx, c, _sec, changes: {**dict(c), **changes},
        )

        st_get0, d_get0 = await call_real_page(api.settings, query={"section": "memory"})
        assert st_get0 == 200 and d_get0["reload_state"] == "ok"

        st_post_fail, d_post_fail = await call_real_page(
            api.settings,
            body={"section": "memory", "revision": "rev-old-model", "changes": {"k": "new-model"}},
        )
        assert st_post_fail == 200
        assert d_post_fail["state"] == "saved_reload_failed"
        assert d_post_fail["reload_state"] == "reload_failed"
        assert d_post_fail["revision"] == "rev-new-model"

        st_get1, d_get1 = await call_real_page(api.settings, query={"section": "memory"})
        assert st_get1 == 200 and d_get1["reload_state"] == "reload_failed"

        # A fresh CompanionPageApi instance (after plugin restart/reload) resets reload_state to "ok"
        fresh_api = companion_main.CompanionPageApi(api.plugin)
        st_get_fresh, d_get_fresh = await call_real_page(
            fresh_api.settings, query={"section": "memory"}
        )
        assert st_get_fresh == 200 and d_get_fresh["reload_state"] == "ok"

        # Successful POST on the original instance also clears reload_state to "ok"
        reload_ok[0] = True
        st_post_ok, d_post_ok = await call_real_page(
            api.settings,
            body={"section": "memory", "revision": "rev-new-model", "changes": {"k": "final-model"}},
        )
        assert st_post_ok == 200 and d_post_ok["state"] == "saved" and d_post_ok["reload_state"] == "ok"
    finally:
        await soul.close()

    # Part B: Frontend SettingsView R02 reconciliation with reload_state='reload_failed' -> 'ok'
    memory_settings = {
        "state": "available",
        "section": "memory",
        "revision": 1,
        "reload_state": "ok",
        "fields": [
            {
                "path": "memory.memory_summary.provider_id",
                "label": "摘要模型",
                "type": "text",
                "value": "old-model",
            }
        ],
    }

    await host.evaluate("writeProbe='page/settings'")
    await host.evaluate("""() => {
      window.handleDeskWrite = async () => ({
        ok: true,
        data: { state: 'saved_reload_failed', reload_state: 'reload_failed', revision: 2 },
      });
    }""")

    frame = await open_console(host, "memory", {"page/settings": memory_settings})
    field_input = frame.locator('#st-field-memory\\.memory_summary\\.provider_id')
    submit_btn = frame.locator('.st-toolbar-btns button[type="submit"]')
    await expect(field_input).to_have_value("old-model")
    await field_input.fill("verified-model")
    await submit_btn.click()
    await expect(frame.locator('.st-outcome-notice[role="alert"]')).to_be_visible()
    await expect(submit_btn).to_be_disabled()

    # GET returns matching value but reload_state='reload_failed' -> MUST remain locked/warned!
    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory', revision: 2, reload_state: 'reload_failed',
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'verified-model' }],
      };
    }""")
    await frame.locator('.st-outcome-notice button', has_text="刷新核对").click()
    notice = frame.locator('.st-outcome-notice[role="alert"]')
    await expect(notice).to_contain_text("值已核对")
    await expect(notice).to_contain_text("热重载运行状态待确认")
    await expect(submit_btn).to_be_disabled()

    # Server recovers (reload_state='ok') with matching value -> automatically unlocks as verified_match!
    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory', revision: 2, reload_state: 'ok',
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'verified-model' }],
      };
    }""")
    await frame.locator('.st-outcome-notice button', has_text="刷新核对").click()
    await expect(frame.locator('.st-outcome-notice')).to_have_count(0)
    await expect(field_input).to_have_value("verified-model")


@pytest.mark.asyncio
async def test_n04_mri_dense_cluster_labels_no_overlap(host):  # noqa: F811
    """N04-B: Dense cluster of adjacent star nodes in MriView avoids label collisions (0 overlapping
    placed rects), emits iris:build-meta handshake on startup, and runs 0 idle rAF ticks."""
    from tests.iris_stage2.test_live_console import MRI

    await host.set_viewport_size({"width": 1280, "height": 820})
    await host.evaluate("""() => {
      window.buildMetaEvents = [];
      window.addEventListener('message', (ev) => {
        if (ev.data?.type === 'iris:build-meta') window.buildMetaEvents.push(ev.data);
      });
    }""")

    # Dense cluster of 16 tightly packed adjacent nodes (simulating Star Node 13/2 & 14/3 overlap)
    nodes = [
        {
            "id": f"star-{i}",
            "kind": ["memory", "dream", "obsession", "aesthetic", "mood"][i % 5],
            "label": f"Star Node {i + 1}/{(i % 4) + 1}",
            "x": 0.42 + (i % 4) * 0.032,
            "y": 0.40 + (i // 4) * 0.032,
            "weight": 1.15 - i * 0.03,
        }
        for i in range(16)
    ]
    edges = [
        {"source": f"star-{i}", "target": f"star-{(i + 1) % 16}", "weight": 0.7}
        for i in range(16)
    ]

    frame = await open_console(
        host,
        "subconscious-mri",
        {MRI: {"ok": True, "stats": {"active_nodes": 16, "connections": 16}, "nodes": nodes, "edges": edges}},
    )
    canvas = frame.locator(".mri-canvas")
    await canvas.wait_for()
    await frame.wait_for_function(
        "() => Number(document.querySelector('.mri-canvas')?.dataset?.placedLabels || '0') >= 3"
    )

    placed = int(await canvas.get_attribute("data-placed-labels") or "0")
    overlaps = int(await canvas.get_attribute("data-label-overlaps") or "-1")
    assert placed >= 3, f"Expected >=3 placed labels, got {placed}"
    assert overlaps == 0, f"Expected 0 label collisions in dense cluster, got {overlaps}"

    # Verify build-meta handshake was posted to parent with companion buildId!
    build_events = await host.evaluate("window.buildMetaEvents")
    assert any(
        e.get("entry") == "companion" and isinstance(e.get("buildId"), str) and e["buildId"].startswith("companion-")
        for e in build_events
    ), f"Missing companion iris:build-meta handshake: {build_events}"

    # Verify 0 idle rAF ticks once canvas settles
    raf_ticks = await frame.evaluate("""() => new Promise(resolve => {
      const orig = window.requestAnimationFrame;
      let count = 0;
      window.requestAnimationFrame = function(cb) { count += 1; return orig.call(window, cb); };
      setTimeout(() => { window.requestAnimationFrame = orig; resolve(count); }, 450);
    })""")
    assert raf_ticks == 0, f"Expected 0 idle rAF ticks on static MRI canvas, got {raf_ticks}"


@pytest.mark.asyncio
async def test_r5_settings_applied_revision_and_patchbay_reload_exception_and_timeout_diverge(
    host, tmp_path, monkeypatch  # noqa: F811
):
    """5A-2: (1) Backend P/main.py settings() tracks whole-plugin reload_state & applied_revision
    even when manager.reload() raises RuntimeError; (2) both PatchBayView & SettingsView stay locked
    on timeout when applied_revision != revision or value diverged, and unlock cleanly only when
    applied_revision == revision, reload_state == 'ok', and value matches."""
    from playwright.async_api import expect

    from data.plugins.astrbot_plugin_cat_companion import main as companion_main
    from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api

    # Part A: Backend P/main.py reload raising RuntimeError
    api, soul = make_real_page_api(tmp_path, monkeypatch)
    try:
        class FakeConfig(dict):
            schema = {}

            async def compare_update_fields_async(self, updates, *, expected, guard):
                if not guard():
                    return False
                for k, v in expected.items():
                    if self.get(k) != v:
                        return False
                self.update(updates)
                return True

        cfg = FakeConfig({"k": "v1"})
        reload_mode = ["raise"]

        class FakeManager:
            async def reload(self, name):
                if reload_mode[0] == "raise":
                    raise RuntimeError("boom reload failed")
                return True, None

        api.plugin.config = cfg
        api.plugin.context.companion_configuration = cfg
        api.plugin.context._star_manager = FakeManager()
        monkeypatch.setattr(
            companion_main.workspace_settings,
            "snapshot",
            lambda _ctx, c, sec: {
                "state": "available",
                "section": sec,
                "revision": f"rev-{c['k']}",
                "fields": [{"path": "k", "label": "K", "type": "text", "value": c["k"]}],
            },
        )
        monkeypatch.setattr(
            companion_main.workspace_settings,
            "merge_changes",
            lambda _ctx, c, _sec, changes: {**dict(c), **changes},
        )

        st0, d0 = await call_real_page(api.settings, query={"section": "memory"})
        assert st0 == 200
        assert d0["revision"] == "rev-v1"
        assert d0["applied_revision"] == "rev-v1"
        assert d0["reload_state"] == "ok"

        st_exc, d_exc = await call_real_page(
            api.settings,
            body={"section": "memory", "revision": "rev-v1", "changes": {"k": "v2"}},
        )
        assert st_exc == 200
        assert d_exc["state"] == "saved_reload_failed"
        assert d_exc["reload_state"] == "reload_failed"
        assert d_exc["revision"] == "rev-v2"
        assert d_exc["applied_revision"] == "rev-v1"
        assert d_exc["revision"] != d_exc["applied_revision"]

        # Subsequent GET still reports applied_revision != revision and reload_state='reload_failed'
        st1, d1 = await call_real_page(api.settings, query={"section": "memory"})
        assert st1 == 200
        assert d1["revision"] == "rev-v2"
        assert d1["applied_revision"] == "rev-v1"
        assert d1["reload_state"] == "reload_failed"

        # Whole-plugin reload succeeds -> applied_revision catches up & reload_state becomes 'ok'
        reload_mode[0] = "ok"
        st2, d2 = await call_real_page(
            api.settings,
            body={"section": "memory", "revision": "rev-v2", "changes": {"k": "v3"}},
        )
        assert st2 == 200
        assert d2["state"] == "saved"
        assert d2["reload_state"] == "ok"
        assert d2["revision"] == "rev-v3"
        assert d2["applied_revision"] == "rev-v3"
    finally:
        await soul.close()

    # Part B: Frontend PatchBayView + SettingsView timeout reconciliation with applied_revision mismatch & divergence
    model_routes = {
        "state": "available",
        "defaults": [],
        "providers": [{"id": "prov-a"}, {"id": "prov-b"}],
        "groups": [
            {
                "plugin": "astrbot_plugin_cat_companion",
                "name": "记忆与摘要",
                "routes": [
                    {
                        "task": "摘要模型",
                        "model": "gpt-4o",
                        "provider": "prov-a",
                        "state": "direct",
                        "path": "memory.memory_summary.provider_id",
                    }
                ],
            }
        ],
    }
    memory_settings = {
        "state": "available",
        "section": "memory",
        "revision": "rev-1",
        "applied_revision": "rev-1",
        "reload_state": "ok",
        "fields": [
            {
                "path": "memory.memory_summary.provider_id",
                "label": "摘要模型",
                "type": "text",
                "value": "prov-a",
            }
        ],
    }

    await host.set_viewport_size({"width": 1280, "height": 820})
    await host.evaluate("writeProbe='page/settings'")
    await host.evaluate("""() => {
      window.handleDeskWrite = async () => ({
        ok: false, status: 504, error: 'Request timeout', errorData: { code: 'timeout' },
      });
    }""")

    frame = await open_console(
        host,
        "routing",
        {"page/model-routes": model_routes, "page/settings": memory_settings},
    )

    # 1. PatchBayView: timeout write -> GET has matching value BUT applied_revision != revision -> MUST stay locked!
    await frame.locator(".pb-open").first.click()
    await frame.locator(".pb-port").first.click()
    pb_input = frame.locator(".pb-quick-bar input.od-input")
    pb_save = frame.locator(".pb-quick-bar button.od-btn--primary")
    await pb_input.fill("prov-b")
    await pb_save.click()
    await expect(pb_save).to_be_disabled()

    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory',
        revision: 'rev-2', applied_revision: 'rev-1', reload_state: 'ok',
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-b' }],
      };
    }""")
    await frame.get_by_role("button", name="刷新核对", exact=True).click()
    pb_notice = frame.locator('.pb-quick-notice[role="alert"]').first
    await expect(pb_notice).to_contain_text("热重载运行状态待确认")
    await expect(pb_save).to_be_disabled()

    # Now GET has value diverged -> stays locked and displays conflict
    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory',
        revision: 'rev-2', applied_revision: 'rev-2', reload_state: 'ok',
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-other' }],
      };
    }""")
    await frame.get_by_role("button", name="刷新核对", exact=True).click()
    await expect(pb_notice).to_contain_text("prov-other")
    await expect(pb_notice).to_contain_text("prov-b")
    await expect(pb_save).to_be_disabled()

    # Now GET has applied_revision == revision, reload_state == 'ok', and value matches -> unlocks cleanly!
    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory',
        revision: 'rev-2', applied_revision: 'rev-2', reload_state: 'ok',
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-b' }],
      };
    }""")
    await frame.get_by_role("button", name="刷新核对", exact=True).click()
    await expect(frame.locator('.pb-quick-notice[role="alert"]')).to_have_count(0)
    await expect(pb_input).to_have_value("prov-b")

    # 2. SettingsView: timeout write -> GET with applied_revision != revision stays locked ->
    # GET with value diverged stays locked -> GET with matching value & applied_revision == revision unlocks!
    await frame.locator('.rk-nav button:has-text("记忆与维护")').click()
    st_input = frame.locator('#st-field-memory\\.memory_summary\\.provider_id >> visible=true')
    st_save = frame.locator('.st-toolbar-btns button[type="submit"] >> visible=true')
    await expect(st_input).to_have_value("prov-b")
    await st_input.fill("prov-c")
    await st_save.click()
    await expect(st_save).to_be_disabled()

    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory',
        revision: 'rev-3', applied_revision: 'rev-2', reload_state: 'ok',
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-c' }],
      };
    }""")
    await frame.locator('.st-outcome-notice button', has_text="刷新核对").click()
    st_notice = frame.locator('.st-outcome-notice[role="alert"]')
    await expect(st_notice).to_contain_text("热重载运行状态待确认")
    await expect(st_save).to_be_disabled()

    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory',
        revision: 'rev-3', applied_revision: 'rev-3', reload_state: 'ok',
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-diverged' }],
      };
    }""")
    await frame.locator('.st-outcome-notice button', has_text="刷新核对").click()
    await expect(st_notice).to_contain_text("prov-diverged")
    await expect(st_notice).to_contain_text("prov-c")
    await expect(st_save).to_be_disabled()

    await host.evaluate("""() => {
      replies['page/settings'] = {
        state: 'available', section: 'memory',
        revision: 'rev-3', applied_revision: 'rev-3', reload_state: 'ok',
        fields: [{ path: 'memory.memory_summary.provider_id', label: '摘要模型', type: 'text', value: 'prov-c' }],
      };
    }""")
    await frame.locator('.st-outcome-notice button', has_text="刷新核对").click()
    await expect(frame.locator('.st-outcome-notice')).to_have_count(0)
    await expect(st_input).to_have_value("prov-c")


@pytest.mark.asyncio
async def test_r5_ctrl_k_cross_iframe_sandboxed_companion_and_routing():
    """5C-1: Inside a real opaque-origin sandboxed iframe (sandbox='allow-scripts allow-forms allow-downloads'),
    Ctrl+K forwards commandPalette postMessage to parent host cleanly across companion & routing,
    on body focus, button focus, input focus, and after tab switches (0 page errors)."""
    from urllib.parse import urlsplit

    from playwright.async_api import async_playwright

    from tests.iris_stage2.test_live_console import CORE, _resolve_view_file

    def make_host_html(iframe_src: str) -> str:
        return f"""<!doctype html><meta charset="utf-8">
<style>html,body,iframe{{border:none;margin:0;width:100%;height:100%;display:block}}</style>
<script>
  const ch = "astrbot-plugin-page";
  window.shortcuts = [];
  window.addEventListener("message", (ev) => {{
    const q = ev.data;
    if (!q || typeof q !== "object") return;
    if (q.type === "astrbot:host:shortcut") {{
      window.shortcuts.push(q.shortcut);
      return;
    }}
    if (q.channel !== ch) return;
    const target = document.querySelector("iframe").contentWindow;
    if (q.kind === "ready") {{
      target.postMessage({{ channel: ch, kind: "context", context: {{ username: "u1", isDark: false, isEmbedded: true }} }}, "*");
      return;
    }}
    if (q.kind !== "request") return;
    let data = {{ ok: true, items: [] }};
    if (q.endpoint === "page/status") data = {{ state: "active", records: {{}} }};
    else if (q.endpoint === "page/life/overview") data = {{ state: {{}}, entries: [] }};
    else if (q.endpoint === "page/model-routes") data = {{ state: "available", defaults: [], providers: [], groups: [] }};
    else if (q.endpoint === "page/settings") data = {{ state: "available", section: q.params?.section || "memory", revision: 1, fields: [] }};
    target.postMessage({{ channel: ch, kind: "response", requestId: q.requestId, ok: true, data }}, "*");
  }});
</script>
<iframe sandbox="allow-scripts allow-forms allow-downloads" src="{iframe_src}"></iframe>"""

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            for entry, src in [
                ("companion", "/companion/index.html?embed=host#overview"),
                ("routing", "/模型分工/index.html?embed=host"),
            ]:
                page = await browser.new_page(viewport={"width": 1100, "height": 800})
                page.set_default_timeout(6000)
                errors: list[str] = []
                page.on("pageerror", lambda err: errors.append(str(err)))

                html_body = make_host_html(src)

                async def serve(route):
                    url = urlsplit(route.request.url)
                    if url.netloc != "companion.local":
                        return await route.abort()
                    if url.path == "/sandbox-shortcut-host":
                        return await route.fulfill(content_type="text/html", body=html_body)
                    if url.path == "/api/plugin/page/bridge-sdk.js":
                        return await route.fulfill(
                            path=CORE / "astrbot/dashboard/plugin_page_bridge.js",
                            content_type="application/javascript",
                        )
                    path = _resolve_view_file(url.path)
                    if path is not None:
                        return await route.fulfill(path=path)
                    return await route.fulfill(status=404, body="")

                await page.context.route("**/*", serve)
                await page.goto("http://companion.local/sandbox-shortcut-host")
                frame = page.frames[1]

                if entry == "companion":
                    await frame.locator(".ps-root").wait_for()
                    # 1. Body focus -> Ctrl+K
                    await frame.locator("body").click(position={"x": 10, "y": 10})
                    await page.keyboard.press("Control+k")
                    await page.wait_for_function("window.shortcuts.length === 1")

                    # 2. Button focus -> Ctrl+K
                    await frame.locator('.nso-nav-btn[aria-label="共享书桌"]').focus()
                    await page.keyboard.press("Control+k")
                    await page.wait_for_function("window.shortcuts.length === 2")

                    # 3. After switching tab to SharedDesk + input/textarea focus -> Ctrl+K
                    await frame.locator('.nso-nav-btn[aria-label="共享书桌"]').click()
                    await frame.locator(".dk-shell").wait_for()
                    await frame.locator(".dk-compose-trigger").click()
                    await frame.locator(".dk-stationery-input").focus()
                    await page.keyboard.press("Control+k")
                    await page.wait_for_function("window.shortcuts.length === 3")
                    assert await page.evaluate("window.shortcuts") == [
                        "commandPalette",
                        "commandPalette",
                        "commandPalette",
                    ]
                else:
                    await frame.locator(".pb-bay").wait_for()
                    # 1. Body focus -> Ctrl+K
                    await frame.locator("body").click(position={"x": 10, "y": 10})
                    await page.keyboard.press("Control+k")
                    await page.wait_for_function("window.shortcuts.length === 1")

                    # 2. Button focus -> Ctrl+K
                    await frame.locator('.pb-refresh').focus()
                    await page.keyboard.press("Control+k")
                    await page.wait_for_function("window.shortcuts.length === 2")

                    # 3. Search input focus -> Ctrl+K
                    await frame.locator('.pb-search input').focus()
                    await page.keyboard.press("Control+k")
                    await page.wait_for_function("window.shortcuts.length === 3")
                    assert await page.evaluate("window.shortcuts") == [
                        "commandPalette",
                        "commandPalette",
                        "commandPalette",
                    ]

                assert not errors, f"Page errors in {entry}: {errors}"
                await page.close()
        finally:
            await browser.close()


def test_r5_build_mjs_routing_build_id_tracks_patchbay():
    """5A-3: Verify companion-ui/build.mjs transitive source hashing includes PatchBayView.vue
    in routing's buildId inputs, and changing 1 byte of PatchBayView.vue changes routing's buildId."""
    import hashlib
    import json
    import subprocess

    from tests.iris_stage2.test_live_console import CORE

    proc = subprocess.run(
        ["node", "companion-ui/build.mjs", "--inspect-build-id", "routing"],
        cwd=str(CORE),
        capture_output=True,
        text=True,
        check=True,
    )
    report = json.loads(proc.stdout)
    assert len(report) == 1
    entry = report[0]
    assert entry["entry"] == "routing"
    files = entry["files"]
    patchbay_rel = "companion-ui/src/console/views/PatchBayView.vue"
    assert patchbay_rel in files, f"PatchBayView.vue missing from routing buildId inputs: {files}"
    assert "companion-ui/src/shared/settingsOutcome.ts" in files

    # Independently recompute SHA-256 with the real bytes vs 1-byte perturbed PatchBayView.vue
    def hash_with_override(override_path: str | None = None) -> str:
        h = hashlib.sha256()
        h.update(b"routing")
        for rel in files:
            h.update(b"\x00")
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            raw = (CORE / rel).read_bytes()
            if rel == override_path:
                raw = raw + b" "
            h.update(raw)
        return f"routing-{h.hexdigest()[:12]}"

    assert hash_with_override() == entry["buildId"]
    assert hash_with_override(patchbay_rel) != entry["buildId"]
