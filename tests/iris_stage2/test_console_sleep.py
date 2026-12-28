"""Offline lifecycle checks for the shipped Companion view and its events."""

import asyncio
import json

import pytest
import pytest_asyncio
from playwright.async_api import expect
from starlette.requests import Request

from astrbot.api.web import PluginRequest, bind_request_context
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from tests.iris_stage2.test_detail_contract import make_real_page_api
from tests.iris_stage2.test_live_console import (
    DESK,
    HOST,
    MRI,
    ORIGIN,
    open_console,
    open_draft,
)
from tests.iris_stage2.test_live_console import (
    host as live_host,  # noqa: F401
)

pytestmark = pytest.mark.asyncio
VISIBILITY = """hidden => {
  Object.defineProperty(document,'hidden',{value:hidden,configurable:true});
  Object.defineProperty(document,'visibilityState',{
    value:hidden?'hidden':'visible',configurable:true});
  document.dispatchEvent(new Event('visibilitychange'));
}"""


@pytest_asyncio.fixture(name="host")
async def revision_host(live_host):  # noqa: F811
    page = live_host
    mock = HOST.replace(
        "calls.push(q);",
        """if(q.action==='sse:subscribe' && q.endpoint==='page/events'
               && q.params?.watch==='revocations' || q.action==='sse:unsubscribe'){
             answer(q.requestId,{subscriptionId:q.subscriptionId});return;
           }
           calls.push(q);""",
    )
    await page.route(
        ORIGIN + "/sleep",
        lambda route: route.fulfill(content_type="text/html", body=mock),
    )
    await page.goto(ORIGIN + "/sleep")
    await page.evaluate("replies['page/live-revision']={revocation:'a'.repeat(32)}")
    return page


async def desktop_frames(host):
    """Use nested frames and the real SDK while only the native host hides."""
    dashboard = HOST.replace(
        "calls.push(q);",
        """calls.push(q);
        if (q.action==='sse:subscribe'){
          window.sub=q.subscriptionId;answer(q.requestId,{subscriptionId:sub});return;
        }
        if (q.action==='sse:unsubscribe'){answer(q.requestId,{});return;}""",
    ).replace("...message}, location.origin", '...message}, "*"')
    dashboard += """
    <script>
      replies["page/live-revision"]={revocation:"a".repeat(32)};
      window.notify=(hidden,key="a")=>send({kind:"sse_message",subscriptionId:sub,
        data: JSON.stringify({revocation:key.repeat(32),launcher_hidden:hidden})});
    </script>
    <iframe sandbox="allow-scripts allow-forms allow-downloads" referrerpolicy="no-referrer"
      src="/companion/index.html?embed=host"></iframe>"""
    await host.route(
        "http://tauri.localhost/",
        lambda route: route.fulfill(
            content_type="text/html",
            body=f'<script>window.calls=[]</script><iframe width="950" height="800" src="{ORIGIN}/dash"></iframe>',
        ),
    )
    await host.route(
        ORIGIN + "/dash",
        lambda route: route.fulfill(content_type="text/html", body=dashboard),
    )
    await host.goto("http://tauri.localhost/")
    await host.emulate_media(reduced_motion="no-preference")
    dash, frame = host.frames[1:]
    await frame.locator(".ps-root canvas").first.wait_for()
    await dash.wait_for_function("window.sub")
    assert await dash.evaluate("calls.find(q=>q.action==='sse:subscribe').params") == {
        "watch": "revocations",
        "launcher": "1",
    }
    await host.clock.install()
    return dash, frame


async def test_launcher_sleep_with_visible_webview(host):  # noqa: F811
    dash, frame = await desktop_frames(host)
    await frame.evaluate("dispatchEvent(new PageTransitionEvent('pageshow'))")
    await dash.evaluate("notify(true)")
    await frame.wait_for_function(
        "document.visibilityState==='visible' && !document.body.dataset.instrument"
    )
    await host.clock.fast_forward(55_000)
    assert await frame.locator(".ps-root").count() == 1
    await dash.evaluate("notify(false)")
    await frame.wait_for_function("document.body.dataset.instrument==='home'")
    await host.clock.fast_forward(10_000)
    assert await frame.locator(".ps-root").count() == 1
    await dash.evaluate("notify(true)")
    await frame.wait_for_function("!document.body.dataset.instrument")
    await host.clock.fast_forward(61_000)
    await expect(frame.locator(".nso-root")).to_have_count(0)
    assert not await frame.evaluate("document.getAnimations().length")
    reads = await dash.evaluate("calls.length")
    await dash.evaluate("notify(true,'b')")
    await host.clock.fast_forward(180_000)
    assert await dash.evaluate("calls.length") == reads
    assert not await frame.locator("canvas").count()
    await dash.evaluate("""() => {
      replies['page/live-revision']={revocation:'b'.repeat(32)};
      notify(false,'b');
    }""")
    await frame.locator(".ps-root canvas").first.wait_for()
    await dash.wait_for_function(
        "calls.filter(q=>q.endpoint==='page/desk/state').length===2"
    )
    assert (
        await dash.evaluate("calls.filter(q=>q.action==='sse:subscribe').length") == 1
    )
    assert not await dash.evaluate("calls.some(q=>q.action==='api:post')")


async def test_lost_stream_cannot_wake_or_accept_old_visibility(host):  # noqa: F811
    dash, frame = await desktop_frames(host)
    await dash.evaluate("notify(true)")
    await frame.wait_for_function("!document.body.dataset.instrument")
    await host.clock.fast_forward(61_000)
    await expect(frame.locator(".nso-stage")).to_have_count(0)
    await dash.evaluate("""() => {
      window.oldId=sub;
      send({kind:'sse_state',subscriptionId:sub,state:'error'});
    }""")
    await dash.wait_for_function("calls.some(q=>q.action==='sse:unsubscribe')")
    await host.clock.fast_forward(4000)
    await dash.wait_for_function("sub!==oldId")
    await dash.evaluate("""() => {
      send({kind:'sse_message',subscriptionId:oldId,data:JSON.stringify({
        revocation:"a".repeat(32),launcher_hidden:false})});
      notify(undefined);
    }""")
    await host.clock.fast_forward(65_000)
    await expect(frame.locator(".nso-stage")).to_have_count(0)
    assert (
        await dash.evaluate("calls.filter(q=>q.endpoint==='page/desk/state').length")
        == 1
    )
    await dash.evaluate("notify(false)")
    await frame.locator(".ps-root canvas").first.wait_for()


async def test_resume_waits_for_current_revision(host):  # noqa: F811
    frame = await open_console(host)
    await host.clock.install()
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(61_000)
    await host.evaluate("hold=['page/live-revision']")
    await frame.evaluate(VISIBILITY, False)
    await host.wait_for_function("pending.length===1")
    await expect(frame.locator(".nso-stage")).to_have_count(0)
    await frame.evaluate(VISIBILITY, True)
    await frame.evaluate(VISIBILITY, False)
    await host.wait_for_function("pending.length===2")
    await host.evaluate("answer(pending.shift().requestId,{revocation:'a'.repeat(32)})")
    await host.evaluate("answer(pending.shift().requestId,{revocation:'invalid'})")
    await host.clock.fast_forward(500)
    await expect(frame.locator(".nso-stage")).to_have_count(0)
    assert (
        await host.evaluate("calls.filter(q=>q.endpoint==='page/desk/state').length")
        == 1
    )
    await host.evaluate(
        "hold=[];replies['page/live-revision']={revocation:'b'.repeat(32)}"
    )
    await host.clock.fast_forward(5000)
    await frame.locator(".ps-root").wait_for()
    await host.wait_for_function(
        "calls.filter(q=>q.endpoint==='page/desk/state').length===2"
    )


async def test_hidden_graph_rejects_late_read_and_resumes_once(host):  # noqa: F811
    """Reopen the same instrument and ignore late data from the detached one."""
    frame = await open_console(host, "subconscious-mri", hold=[MRI])
    await host.wait_for_function("pending.length===1")
    await host.clock.install()
    await frame.evaluate("window.dispatchEvent(new Event('blur'))")
    await host.clock.fast_forward(65_000)
    assert await frame.locator(".mri-canvas").count() == 1
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(61_000)
    await expect(frame.locator(".nso-stage")).to_have_count(0)
    await host.evaluate("""() => {
      hold=[]; replies['page/mri/snapshot']={ok:true,edges:[],
        nodes:[{id:"new",label:"FRESH",color:"#A69AF4"}]};
      answer(pending.pop().requestId,{ok:true,edges:[],
        nodes:[{id:"old",label:"STALE",color:"#A69AF4"}]});
    }""")
    await frame.evaluate(VISIBILITY, False)
    await frame.locator(".mri-stat-btn").click()
    await expect(frame.locator(".mri-index-item")).to_contain_text("FRESH")
    await expect(frame.locator("body")).not_to_contain_text("STALE")
    assert (
        await host.evaluate("calls.filter(q=>q.endpoint==='page/mri/snapshot').length")
        == 2
    )
    assert not await host.evaluate("calls.some(q=>q.params?.launcher)")


@pytest.mark.parametrize("switch", [False, True])
async def test_sleep_preserves_only_same_scope_drafts(host, switch):  # noqa: F811
    """Open editors stay mounted, closed drafts remain scoped across sleep."""
    state = {"ok": True, "draft_scope": "same", "items": []}
    frame = await open_console(host, "shared-desk", {DESK: state})
    await host.clock.install()
    draft = await open_draft(frame)
    await draft.fill("UNSENT")
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(61_000)
    await expect(draft).to_have_value("UNSENT")
    await frame.evaluate(VISIBILITY, False)
    await frame.locator(".dk-side-close").click()
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(61_000)
    await expect(frame.locator(".dk-shell")).to_have_count(0)
    await host.evaluate(
        "kind=>send({kind,itemId:'removed'})",
        "auth_changed" if switch else "source_revoked",
    )
    await host.clock.fast_forward(80_000)
    assert (
        await host.evaluate("calls.filter(q=>q.endpoint==='page/desk/state').length")
        == 1
    )
    await frame.evaluate(VISIBILITY, False)
    await host.wait_for_function(
        "calls.filter(q=>q.endpoint==='page/desk/state').length===2"
    )
    await expect(await open_draft(frame)).to_have_value("" if switch else "UNSENT")


@pytest.mark.parametrize("screen", ["shared-desk", "life", "memory"])
async def test_local_editors_survive_hide(host, screen):  # noqa: F811
    """Protect component-local input even after closing the stationery drawer."""
    frame = await open_console(host, screen)
    await host.clock.install()
    if screen == "shared-desk":
        await open_draft(frame)
        await frame.locator(".dk-tabs button").nth(1).click()
        await frame.locator(".dk-pane details summary").click()
        await frame.locator(".dk-pane textarea").fill("LETTER")
        await frame.locator(".dk-side-close").click()
    elif screen == "life":
        await frame.locator(".lf-bm-in").fill("INTEREST")
    await frame.evaluate("window.activeStage=document.querySelector('.nso-stage')")
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(61_000)
    assert await frame.evaluate("activeStage.isConnected")
    await frame.evaluate(VISIBILITY, False)
    if screen == "life":
        await expect(frame.locator(".lf-bm-in")).to_have_value("INTEREST")
    elif screen == "shared-desk":
        await open_draft(frame)
        await frame.locator(".dk-tabs button").nth(1).click()
        await expect(frame.locator(".dk-pane textarea")).to_have_value("LETTER")


async def test_pending_write_is_never_detached_or_replayed(host):  # noqa: F811
    """Hide while a real bridge mutation is waiting for acknowledgement."""
    frame = await open_console(
        host, "shared-desk", {DESK: {"ok": True, "draft_scope": "one", "items": []}}
    )
    await host.evaluate("""() => {
      writeProbe='page/desk/drop';
      window.handleDeskWrite=()=>new Promise(r=>window.finish=r);
    }""")
    await (await open_draft(frame)).fill("SENDING")
    await frame.get_by_role("button", name="放到书桌", exact=True).click()
    await host.wait_for_function("!!window.finish")
    await frame.locator(".dk-side-close").click()
    await host.clock.install()
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(61_000)
    assert await frame.locator(".dk-shell").count() == 1
    await host.evaluate("finish({ok:true,data:{ok:true,item:{id:'saved'}}})")
    await frame.evaluate(VISIBILITY, False)
    # The leaving drawer can still exist during the hidden CSS transition.
    await expect(frame.locator(".dk-stationery-input")).to_have_count(0)
    await expect(frame.locator(".dk-compose-trigger")).to_be_visible()
    await expect(await open_draft(frame)).to_have_value("")
    assert await host.evaluate("calls.filter(q=>q.action==='api:post').length") == 1


async def test_session_reset_while_asleep_stays_signed_out(host):  # noqa: F811
    """A wake must not reload protected data after the bridge session ends."""
    frame = await open_console(host)
    await host.clock.install()
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(61_000)
    await expect(frame.locator(".nso-stage")).to_have_count(0)
    reads = await host.evaluate("calls.length")
    await host.evaluate("send({kind:'session_reset'})")
    await frame.evaluate(VISIBILITY, False)
    await frame.locator('[data-error-kind="unauthorized"]').wait_for()
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(65_000)
    await frame.evaluate(VISIBILITY, False)
    await expect(frame.locator('[data-error-kind="unauthorized"]')).to_be_visible()
    await expect(frame.locator(".ps-root")).to_have_count(0)
    assert await host.evaluate("calls.length") == reads


async def test_editor_waits_for_verification_and_denies_expired_session(host):
    state = {"ok": True, "draft_scope": "same", "items": []}
    frame = await open_console(host, "shared-desk", {DESK: state})
    await host.clock.install()
    draft = await open_draft(frame)
    await draft.fill("PRIVATE-DRAFT")
    await frame.evaluate(VISIBILITY, True)
    await host.clock.fast_forward(61_000)
    await host.evaluate("hold=['page/live-revision']")
    await frame.evaluate(VISIBILITY, False)
    await host.wait_for_function("pending.length===1")
    await expect(draft).to_have_value("PRIVATE-DRAFT")
    await expect(draft).to_be_hidden()
    await host.evaluate("""send({kind:'response', requestId:pending.shift().requestId,
      ok:false, status:403, error:'access denied'})""")
    await expect(frame.locator('[data-error-kind="unauthorized"]')).to_be_visible()
    await expect(frame.locator(".dk-shell")).to_have_count(0)
    assert not await host.evaluate("calls.some(q=>q.action==='api:post')")


@pytest.mark.parametrize("peer", ["127.0.0.1", "forwarded", "192.0.2.1"])
async def test_visibility_hint_is_local_and_optional(tmp_path, monkeypatch, peer):
    """Nonlocal streams must neither inspect the window nor receive its state."""
    api, soul = make_real_page_api(tmp_path, monkeypatch)
    headers = [(b"host", b"localhost")]
    if peer == "forwarded":
        headers.append((b"forwarded", b"for=192.0.2.1"))
    raw = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/page/events",
            "client": ("127.0.0.1" if peer == "forwarded" else peer, 1234),
            "query_string": b"watch=revocations&launcher=1",
            "headers": headers,
        }
    )
    probed = []
    monkeypatch.setattr(
        desk_mri_api,
        "_launcher_window_probe",
        lambda: probed.append(True) or iter([True, None]).__next__,
    )
    stream = None
    try:
        req = PluginRequest(raw, username="owner", plugin_name="cat_companion")
        with bind_request_context(req):
            stream = (await api.page_live_events()).body_iterator
        first = json.loads((await anext(stream)).removeprefix("data: "))
        if peer == "127.0.0.1":
            assert first.pop("launcher_hidden") is True
            next_packet = await asyncio.wait_for(anext(stream), timeout=3)
            assert json.loads(next_packet.removeprefix("data: ")) == {
                **first,
                "launcher_hidden": False,
            }
        else:
            assert not probed
        assert set(first) == {"revocation"}
    finally:
        if stream:
            await stream.aclose()
        await soul.close()
