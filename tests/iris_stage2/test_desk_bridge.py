"""Exercise the shipped bridge with actual desk renderers and service responses."""

import pytest
from playwright.async_api import async_playwright

from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api
from tests.iris_stage2.test_drawer_browser import BRIDGE_JS, HANDBOOK_JS


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["auth_changed", "session_reset", "source_revoked"])
async def test_parent_revocation_invalidates_desk_and_late_get(
    tmp_path, monkeypatch, reason
):
    api, soul = make_real_page_api(tmp_path, monkeypatch)
    secret = "DESK_PENDING_PRIVATE"
    try:
        _, saved = await call_real_page(
            api.page_desk_drop, body={"kind": "note", "text": secret}
        )
        item_id = saved["item"]["id"]
        _, state = await call_real_page(api.page_desk_state)
        assert secret in str(state)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page()
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                await page.route(
                    "**/*",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="text/html",
                        body='<iframe src="/desk"></iframe>'
                        if route.request.url.endswith("/host")
                        else '<main id="workspace-content"><section id="shared-desk"></section></main>',
                    ),
                )
                await page.goto("http://companion.local/host")
                frame = page.frames[1]
                await page.evaluate("""() => {
                    window.requests = [];
                    window.send = data => document.querySelector("iframe").contentWindow.postMessage({
                        channel:"astrbot-plugin-page", ...data
                    }, location.origin);
                    window.addEventListener("message", e => {
                        if(e.data.kind === "request") requests.push(e.data);
                    });
                }""")
                await frame.add_script_tag(path=str(BRIDGE_JS))
                await frame.add_script_tag(path=str(HANDBOOK_JS), type="module")
                source = (HANDBOOK_JS.parent / "shared-desk.js").read_text(
                    encoding="utf-8"
                )
                await frame.add_script_tag(
                    content=source
                    + "\nwindow.desk = initSharedDesk(window.AstrBotPluginView);",
                    type="module",
                )
                await frame.wait_for_function("() => !!window.desk")
                await frame.evaluate("() => { void desk.reload(); }")
                await page.wait_for_function("() => requests.length === 1")
                assert await page.evaluate("requests[0].endpoint") == "page/desk/state"
                await page.evaluate(
                    "state => send({kind:'response',requestId:requests[0].requestId,ok:true,data:state})",
                    state,
                )
                await frame.wait_for_function(
                    "s => document.body.textContent.includes(s)", arg=secret
                )
                await frame.evaluate(
                    """id => {
                    document.dispatchEvent(new CustomEvent("iris:open-detail",{detail:{id,sourceKind:"desk"}}));
                    void desk.reload();
                }""",
                    item_id,
                )
                await page.wait_for_function("() => requests.length === 3")
                request = await page.evaluate(
                    "requests.find(r=>r.endpoint==='page/experience/detail')"
                )
                assert request["params"]["item_id"] == item_id
                code, detail = await call_real_page(
                    api.page_experience_detail, query=request["params"]
                )
                assert code == 200
                if reason == "source_revoked":
                    code, _ = await call_real_page(
                        api.page_desk_item_action,
                        body={"action": "dismiss", "id": item_id},
                    )
                    assert code == 200
                await page.evaluate(
                    """([kind,itemId,detail,state])=>{
                    send({kind,itemId});
                    for(const request of requests.slice(1)){
                        send({kind:"response",requestId:request.requestId,ok:true,
                             data:request.endpoint.endsWith("state") ? state : detail});
                    }
                }""",
                    [reason, item_id, detail, state],
                )
                await frame.evaluate(
                    "() => new Promise(r => requestAnimationFrame(()=>requestAnimationFrame(()=>r())))"
                )
                assert errors == []
                assert secret not in await frame.locator("body").text_content()
                assert not await frame.locator("[data-item-id]").count()
                await frame.evaluate("() => desk.stop()")
            finally:
                await browser.close()
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_withdrawal_at_bridge_in_all_40_orders(tmp_path, monkeypatch):
    """Replay independent media, detail and duplicate request completions through the real bridge."""
    import base64

    from tests.iris_stage2.test_drawer_browser import _enumerate_40_orders

    api, soul = make_real_page_api(tmp_path, monkeypatch)
    # A single local pixel. Each round gets an independent item and request IDs.
    pixel = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    assert base64.b64decode(pixel).startswith(b"\x89PNG")
    errors = []
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page()
                page.set_default_timeout(4000)
                page.on("pageerror", lambda ex: errors.append(str(ex)))
                await page.route(
                    "**/*",
                    lambda r: r.fulfill(
                        content_type="text/html",
                        body='<iframe width="960" height="820" src="/desk"></iframe>'
                        if r.request.url.endswith("/host")
                        else '<main id="workspace-content"><section id="shared-desk"></section></main>',
                    ),
                )
                await page.goto("http://companion.local/host")
                frame = page.frames[1]
                await page.evaluate("""() => {
                    window.requests = [];
                    window.send = msg => document.querySelector('iframe').contentWindow.postMessage(
                        {channel:'astrbot-plugin-page',...msg},location.origin);
                    addEventListener('message',e=>{
                        if(e.data?.kind==='request')requests.push(e.data);
                    });
                }""")
                await frame.add_script_tag(path=str(BRIDGE_JS))
                await frame.add_script_tag(path=str(HANDBOOK_JS), type="module")
                source = (HANDBOOK_JS.parent / "shared-desk.js").read_text(
                    encoding="utf8"
                )
                await frame.add_script_tag(
                    content=source
                    + "\nwindow.desk = initSharedDesk(window.AstrBotPluginView);",
                    type="module",
                )
                await frame.wait_for_function("()=>!!window.desk")
                await frame.evaluate("""()=>{
                    window.failures = [];
                    window.revoked = false;
                    document.addEventListener("iris:source-revoked",()=>{window.revoked=true;});
                    const check=()=>{
                      if(!window.revoked)return;
                      const root=document.querySelector('#iris-detail-drawer');
                      const copy=root?.querySelector('.iris-drawer-foot button');
                      const back=root?.querySelector('button[aria-label="返回上一条溯源记录"]');
                      if(document.body.textContent.includes('PRIVATE_PHOTO_') ||
                         document.querySelector('#shared-desk [data-item-id],#shared-desk img[src^="data:image"],.desk-reader-body img[src]') ||
                         (copy && (!copy.hidden || !copy.disabled)) || (back && !back.hidden))
                        failures.push(window.order);
                    };
                    new MutationObserver(check).observe(document.body,{childList:true,subtree:true,attributes:true});
                    const tick=()=>{check();requestAnimationFrame(tick);};tick();
                }""")
                for index, order in enumerate(_enumerate_40_orders()):
                    marker = f"PRIVATE_PHOTO_{index}"
                    code, saved = await call_real_page(
                        api.page_desk_drop,
                        body={"kind": "photo", "title": marker, "data_base64": pixel},
                    )
                    assert code == 201
                    key = saved["item"]["id"]
                    await page.evaluate("()=>{requests.length=0;}")
                    await frame.evaluate(
                        "order=>{window.order=order;window.revoked=false;void desk.reload()}",
                        order,
                    )
                    await page.wait_for_function("()=>requests.length===1")
                    _, state = await call_real_page(api.page_desk_state)
                    await page.evaluate(
                        "state=>send({kind:'response',requestId:requests[0].requestId,ok:true,data:state})",
                        state,
                    )
                    await frame.wait_for_function(
                        "()=>!!document.querySelector('.polaroid-photo')"
                    )
                    await frame.evaluate(
                        """([id,marker])=>{
                        const open=k=>document.dispatchEvent(new CustomEvent('iris:open-detail',
                            {detail:{id:k,sourceKind:'desk',title:marker}}));
                        open(id);open('other-'+id);open(id);
                        document.querySelector('.polaroid-photo').scrollIntoView();
                    }""",
                        [key, marker],
                    )
                    await page.wait_for_function(
                        "()=>requests.some(r=>r.endpoint==='page/desk/media') && requests.filter(r=>r.endpoint==='page/experience/detail').length===3"
                    )
                    requests = await page.evaluate("requests")
                    replies = {}
                    details = [
                        req
                        for req in requests
                        if req["endpoint"] == "page/experience/detail"
                    ]
                    for tag, req in [
                        (
                            "C",
                            next(
                                r
                                for r in requests
                                if r["endpoint"] == "page/desk/media"
                            ),
                        ),
                        ("R", details[-1]),
                        ("T", details[0]),
                    ]:
                        handler = (
                            api.page_desk_media
                            if tag == "C"
                            else api.page_experience_detail
                        )
                        status, data = await call_real_page(
                            handler, query=req["params"]
                        )
                        assert status == 200
                        if tag != "C":
                            assert data["match_state"] == "matched"
                        replies[tag] = {
                            "kind": "response",
                            "ok": True,
                            "requestId": req["requestId"],
                            "data": data,
                        }
                    assert replies["R"]["requestId"] != replies["T"]["requestId"]
                    await page.evaluate(
                        "id=>send({kind:'response',ok:false,status:404,requestId:id})",
                        details[1]["requestId"],
                    )
                    for step in order[1:]:
                        if step == "V":
                            code, _ = await call_real_page(
                                api.page_desk_item_action,
                                body={"id": key, "action": "dismiss"},
                            )
                            assert code == 200
                            await page.evaluate(
                                "id=>send({kind:'source_revoked',itemId:id})", key
                            )
                            await frame.wait_for_function("()=>window.revoked")
                        elif step == "P":
                            await frame.evaluate("""()=>{
                                const b=document.querySelector('#iris-detail-drawer button[aria-label="返回上一条溯源记录"]');
                                if(b&&!b.hidden)b.click();
                                window.dispatchEvent(new PopStateEvent('popstate'));
                            }""")
                        else:
                            await page.evaluate("reply=>send(reply)", replies[step])
                        await frame.evaluate(
                            "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r())))"
                        )
                    failure = await frame.evaluate("""() => ({
                        frames: failures.length,
                        markers: [...document.querySelectorAll("body *")].filter(el=>!el.childElementCount&&el.textContent.includes("PRIVATE_PHOTO_")).map(el=>el.className),
                        items: document.querySelectorAll('#shared-desk [data-item-id],#shared-desk img[src^="data:image"],.desk-reader-body img[src]').length,
                        buttons: [...document.querySelectorAll('#iris-detail-drawer button')].map(el=>[el.className,el.hidden,el.disabled])
                    })""")
                    assert not failure["frames"], (order, failure)
                    assert not errors
                # Positive control (#97): after all 40 revocation orderings, a brand-new legal photo MUST display cleanly!
                legal_code, legal_saved = await call_real_page(
                    api.page_desk_drop,
                    body={"kind": "photo", "title": "LEGAL_NEW_PHOTO_AFTER_40", "data_base64": pixel},
                )
                assert legal_code == 201
                await page.evaluate("()=>{requests.length=0;}")
                await frame.evaluate("()=>{window.revoked=false;void desk.reload();}")
                await page.wait_for_function("()=>requests.length===1")
                _, legal_state = await call_real_page(api.page_desk_state)
                await page.evaluate(
                    "state=>send({kind:'response',requestId:requests[0].requestId,ok:true,data:state})",
                    legal_state,
                )
                await frame.wait_for_function(
                    "()=>document.body.textContent.includes('LEGAL_NEW_PHOTO_AFTER_40') && !!document.querySelector('.polaroid-photo')"
                )
                await frame.evaluate("()=>document.querySelector('.polaroid-photo').scrollIntoView()")
                await page.wait_for_function("()=>requests.some(r=>r.endpoint==='page/desk/media')")
                media_req = await page.evaluate("()=>requests.find(r=>r.endpoint==='page/desk/media')")
                m_st, m_data = await call_real_page(api.page_desk_media, query=media_req["params"])
                assert m_st == 200
                await page.evaluate(
                    "reply=>send(reply)",
                    {"kind": "response", "ok": True, "requestId": media_req["requestId"], "data": m_data},
                )
                await frame.wait_for_function("()=>!!document.querySelector('#shared-desk img[src^=\"data:image\"]')")
                assert not errors
                await frame.evaluate("()=>desk.stop()")
            finally:
                await browser.close()
    finally:
        await soul.close()
