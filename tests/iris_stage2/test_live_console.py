"""Offline Chromium contracts for the shipped console, iframe bridge and view lifetimes."""

from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import pytest_asyncio
from playwright.async_api import async_playwright, expect

CORE = Path(__file__).resolve().parents[2]
VIEWS = CORE / "data/plugins/astrbot_plugin_cat_companion/views"
ORIGIN = "http://companion.local"
PIXEL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
HOST = """
<!doctype html><meta charset="utf-8">
<style>html,body,iframe{border:none;margin:0;width:100%;height:100%;display:block}</style>
<script>
const channel = "astrbot-plugin-page";
window.calls = [];
window.writeProbe = "";
window.pending = [];
window.hold = [];
window.replies = {
  "page/status": {state:"active",records:{}},
  "page/desk/state": {ok:true, items:[]},
  "page/life/overview": {state:{},entries:[]},
  "page/mri/snapshot": {ok:true, nodes:[], edges:[]},
  "page/model-routes": {state:"available",defaults:[],providers:[],groups:[]}
};
window.send = message => document.querySelector("iframe").contentWindow.postMessage(
   {channel,...message}, location.origin);
window.answer = (id,data) => send({kind:"response",requestId:id,ok:!!data,data});
window.addEventListener("message",({data:q})=>{
  if (q?.channel!==channel) return;
  if(q.kind==="ready") send({kind:"context",context:{username:"a",isDark:false}});
  if(q.kind!=="request") return;
  calls.push(q);
  if (q.action==="api:get" && q.endpoint==="page/desk/qq-references"
      && typeof window.handleQQSources === "function") {
    window.handleQQSources().then(result =>
      send({kind:"response", requestId:q.requestId, ...result}));
    return;
  }
  if(q.action==="api:post" && q.endpoint===writeProbe) {
    if (typeof window.handleDeskWrite === "function") {
      window.handleDeskWrite(q.body).then(result =>
        send({kind:"response", requestId:q.requestId, ...result}));
      return;
    }
    send({kind:"response", requestId:q.requestId, ok:false, status:409, error:"Request failed",
        errorData:{error:"desk_full",retryable:true}});
    return;
  }
  if (hold.includes(q.endpoint)) pending.push(q);
  else answer(q.requestId,replies[q.endpoint]);
});
</script>
"""
DESK = "page/desk/state"
PHOTO = "page/desk/media"
MRI = "page/mri/snapshot"
LIFE = "page/life/overview"
SETTINGS = "page/settings"


@pytest_asyncio.fixture
async def host():
    errors = []
    denied = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(
                viewport={"width": 960, "height": 820},
                reduced_motion="reduce",
                service_workers="block",
            )
            page.set_default_timeout(4500)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on(
                "console",
                lambda m: errors.append(m.text) if m.type == "error" else None,
            )

            async def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc == "companion.local" and url.scheme == "http":
                    if url.path == "/host":
                        return await route.fulfill(content_type="text/html", body=HOST)
                    if url.path == "/bridge.js":
                        return await route.fulfill(
                            path=CORE / "astrbot/dashboard/plugin_page_bridge.js"
                        )
                    path = (VIEWS / unquote(url.path.lstrip("/"))).resolve()
                    if path.is_relative_to(VIEWS) and path.is_file():
                        if path.name == "index.html":
                            html = path.read_text(encoding="utf-8").replace(
                                "</head>", '<script src="/bridge.js"></script></head>'
                            )
                            return await route.fulfill(
                                content_type="text/html", body=html
                            )
                        return await route.fulfill(path=path)
                denied.append(route.request.url[:80])
                await route.abort()

            await page.context.route("**/*", serve)
            await page.goto(ORIGIN + "/host")
            yield page
            assert not errors
            assert not denied
            assert not await page.evaluate("""calls.filter(q => q.action !== 'api:get'
                && (q.action !== 'api:post' || q.endpoint !== writeProbe))""")
        finally:
            await browser.close()


async def open_console(host, screen="overview", replies=None, hold=(), routes=False):
    path = "/模型分工/index.html" if routes else "/companion/index.html#" + screen
    await host.evaluate(
        """([path,values,blocked]) => {
      Object.assign(replies,values);
      hold=blocked;
      const frame=document.createElement("iframe");
      frame.src=path;document.body.append(frame);
    }""",
        [path, replies or {}, hold],
    )
    await host.wait_for_function("calls.length>0")
    frame = host.frames[1]
    if not routes:
        await frame.wait_for_function("document.documentElement.dataset.activeScreen")
    return frame


async def go(frame, screen):
    await frame.evaluate("name=>location.hash=name", screen)
    await frame.wait_for_function(
        "name=>document.documentElement.dataset.activeScreen===name", arg=screen
    )


def photo(i):
    return {
        "id": str(i),
        "kind": "photo",
        "created_at": i,
        "payload": {
            "title": f"PHOTO-{i}",
            "media": f"/astrbot_plugin_cat_companion/page/desk/media?sha256={i:064x}",
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [360, 960])
async def test_active_service_and_local_settings_failure(host, width):
    """#59 The global connection cannot override a local failure, including mobile."""
    await host.set_viewport_size({"width": width, "height": 800})
    frame = await open_console(host, "memory")
    connection = frame.locator("#connection")
    status = frame.locator("#memory-settings-slot .settings-notice")
    await expect(status).to_contain_text("无法读取配置")
    await expect(status).to_be_visible()
    await expect(connection).to_have_text("服务已连接")
    await expect(connection).to_be_visible()
    assert "已同步最新" not in await frame.locator("#notice").inner_text()
    await host.evaluate(
        """() => {
          replies['page/settings'] = {
            state: 'available',
            fields: [
              {path: 'capability_activation.memory', label: '长期记忆开关', type: 'bool', value: true}
            ]
          };
        }"""
    )
    await frame.locator("#memory-settings-slot .settings-reload").click()
    await expect(status).to_contain_text("已读取当前配置")
    await expect(status).to_have_attribute("data-state", "ready")
    await expect(connection).to_have_text("服务已连接")
    # Success -> failure transition: failing reload must show local error while #connection stays active.
    await host.evaluate("delete replies['page/settings']")
    await frame.locator("#memory-settings-slot .settings-reload").click()
    await expect(status).to_contain_text("无法读取配置")
    await expect(status).to_have_attribute("data-state", "error")
    await expect(status).to_be_visible()
    await expect(connection).to_have_text("服务已连接")
    await expect(connection).to_be_visible()


@pytest.mark.asyncio
async def test_late_settings_response_from_non_current_route_does_not_overwrite(host):
    """#59 A late settings response from a non-current route must not overwrite the active view."""
    frame = await open_console(host, "memory", hold=[SETTINGS])
    await host.wait_for_function("pending.length === 1")
    assert await host.evaluate("pending[0].params.section") == "memory"

    # Navigate away to #drawing while #memory settings are still in flight.
    await go(frame, "drawing")
    await host.wait_for_function("pending.length === 2")
    assert await host.evaluate("pending[1].params.section") == "drawing"

    # Resolve current route (#drawing) first with valid fields.
    await host.evaluate(
        """() => answer(pending[1].requestId, {
          state: 'available',
          fields: [{path: 'capability_activation.drawing', label: 'DRAWING-CURRENT-FIELD', type: 'bool', value: true}]
        })"""
    )
    drawing_slot = frame.locator("#drawing")
    await expect(drawing_slot.locator(".settings-notice")).to_contain_text("已读取当前配置")
    await expect(drawing_slot).to_contain_text("DRAWING-CURRENT-FIELD")

    # Now resolve the stale non-current (#memory) settings response with failure.
    await host.evaluate("answer(pending[0].requestId, null)")
    await frame.evaluate(
        "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert await frame.evaluate("document.documentElement.dataset.activeScreen") == "drawing"
    await expect(drawing_slot.locator(".settings-notice")).to_contain_text("已读取当前配置")
    await expect(drawing_slot).to_contain_text("DRAWING-CURRENT-FIELD")
    await expect(frame.locator("#connection")).to_have_text("服务已连接")

    # Navigate back to #memory -> its own panel reflects the failure, then test late success from #qzone.
    await go(frame, "memory")
    await expect(frame.locator("#memory-settings-slot .settings-notice")).to_contain_text(
        "无法读取配置"
    )
    await go(frame, "qzone")
    await host.wait_for_function("pending.length === 3")
    assert await host.evaluate("pending[2].params.section") == "qzone"

    await go(frame, "memory")
    await frame.locator("#memory-settings-slot .settings-reload").click()
    await host.wait_for_function("pending.length === 4")
    assert await host.evaluate("pending[3].params.section") == "memory"
    await host.evaluate(
        """() => {
          answer(pending[3].requestId, {
            state: 'available',
            fields: [{path: 'capability_activation.memory', label: 'MEMORY-CURRENT-FIELD', type: 'bool', value: true}]
          });
          answer(pending[2].requestId, {
            state: 'available',
            fields: [{path: 'capability_activation.qzone', label: 'LATE-QZONE-FIELD', type: 'bool', value: true}]
          });
        }"""
    )
    await frame.evaluate(
        "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    memory_slot = frame.locator("#memory-settings-slot")
    assert await frame.evaluate("document.documentElement.dataset.activeScreen") == "memory"
    await expect(memory_slot.locator(".settings-notice")).to_contain_text("已读取当前配置")
    await expect(memory_slot).to_contain_text("MEMORY-CURRENT-FIELD")
    assert "LATE-QZONE-FIELD" not in await memory_slot.text_content()


@pytest.mark.asyncio
async def test_missing_data_is_not_a_measurement(host):
    """#58, #75 A missing field and a zero are not the same value."""
    frame = await open_console(host)
    await expect(frame.locator("#memory-count")).to_have_text("—")
    await expect(frame.locator("#overview-stale-pill")).to_be_visible()
    await host.evaluate(
        "replies['page/status'].records={entries:{memory:{available:0}}}"
    )
    await frame.locator("#refresh").click()
    await expect(frame.locator("#memory-count")).to_have_text("0")
    await go(frame, "life")
    rhythm = frame.locator("#life-rhythm")
    await expect(rhythm).to_contain_text("待确认")
    assert "已关闭" not in await rhythm.inner_text()
    assert "0 条" not in await rhythm.inner_text()
    await host.evaluate("""() => Object.assign(replies["page/life/overview"],
          {schedule:{enabled:false},today_count:0})""")
    await frame.locator("#life-refresh").click()
    await expect(rhythm).to_contain_text("自主唤醒已关闭")
    await expect(rhythm).to_contain_text("今日 0 条")
    await go(frame, "subconscious-mri")
    await expect(frame.locator(".mri-data-time")).to_contain_text("未提供")
    await expect(frame.locator(".stat-stars strong")).to_have_text("—")
    await go(frame, "shared-desk")
    await expect(frame.locator(".desk-inbox-pill")).to_contain_text("待同步")
    await host.evaluate("replies['page/mri/snapshot'].stats={active_nodes:0}")
    await go(frame, "subconscious-mri")
    await expect(frame.locator(".stat-stars strong")).to_have_text("0")


@pytest.mark.asyncio
async def test_account_switch_clears_private_draft_and_late_images(host):
    """#07, #97 The next account sees its own photo even with reused identifiers."""
    card = {"ok": True, "owner_scope": "reused", "items": [photo(1)]}
    frame = await open_console(host, "shared-desk", {DESK: card}, [PHOTO])
    draft = frame.locator(".desk-note-input")
    await draft.fill("OLD-SCOPE-DRAFT")
    await frame.locator(".desk-polaroid").scroll_into_view_if_needed()
    await host.wait_for_function("pending.length===1")
    await host.evaluate(
        """pixel=>{
        hold=[];
        replies['page/desk/media']={image:pixel};
        replies['page/desk/state'].items[0].payload.title='NEW-ACCOUNT';
        send({kind:'context',context:{username:'b'}});
    }""",
        PIXEL,
    )
    await expect(frame.locator(".desk-polaroid")).to_have_count(0)
    await frame.get_by_role("button", name="刷新书桌").click()
    current = frame.locator('.desk-polaroid img[alt="NEW-ACCOUNT"]')
    await current.wait_for()
    await current.evaluate("img=>img.decode()")
    await host.evaluate(
        "answer(pending[0].requestId,{image:'data:image/png;base64,AAAA'})"
    )
    await frame.evaluate(
        "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    await expect(draft).to_have_value("")
    assert "OLD-SCOPE-DRAFT" not in await frame.evaluate(
        "JSON.stringify(sessionStorage)"
    )
    await expect(current).to_have_attribute("src", PIXEL)
    assert "PHOTO-1" not in await frame.locator("#shared-desk").text_content()


@pytest.mark.asyncio
async def test_reentry_never_commits_a_previous_read(host):
    """#62 Initiate actual fetches before and after navigation, complete in reverse."""
    frame = await open_console(host, "shared-desk", hold=[DESK])
    await host.wait_for_function("pending.length===1")
    await go(frame, "memory")
    await go(frame, "shared-desk")
    await host.wait_for_function("pending.length===2")
    await host.evaluate("""()=>{
      const note=text=>({ok:true,items:[{id:"same",kind:"note",payload:{text}}]});
      answer(pending[1].requestId,note("NEW-READ"));
      answer(pending[0].requestId,note("STALE-READ"));
    }""")
    await expect(frame.locator(".note-card-body")).to_have_text("NEW-READ")
    await frame.evaluate(
        "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert "STALE-READ" not in await frame.locator("#shared-desk").text_content()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,button", [("drop", "留下便签"), ("cat-reply", "摇一摇叫猫猫来看")]
)
async def test_pinned_capacity_conflict_preserves_draft(host, operation, button):
    """#56 Observe the real bridge's structured 409 and count requests outside the iframe."""
    frame = await open_console(host, "shared-desk")
    await host.evaluate("path => {writeProbe=path}", "page/desk/" + operation)
    draft = frame.locator(".desk-note-input")
    await draft.fill("KEEP MY UNSENT TEXT")
    await frame.get_by_role("button", name=button, exact=True).click()
    await expect(frame.locator(".drop-status")).to_contain_text(
        "书桌已满，取消一张卡片的置顶后再试"
    )
    await expect(draft).to_have_value("KEEP MY UNSENT TEXT")
    assert await host.evaluate("calls.filter(q=>q.action==='api:post').length") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [360, 960])
async def test_keyboard_routes_and_legacy_hashes(host, width):
    """#58, #60 Actual hash navigation and keyboard activation of the last tab."""
    await host.set_viewport_size({"width": width, "height": 810})
    frame = await open_console(host)
    nav = frame.locator(".workspace-nav a")
    links = await nav.evaluate_all("list=>list.map(a=>a.hash.slice(1))")
    assert len(links) == 12
    aliases = {"record-management": "memory", "qzone-review": "qzone"}
    for name in [*links[1:], *aliases, links[0]]:
        active = aliases.get(name, name)
        await frame.evaluate("value=>location.hash=value", name)
        await frame.wait_for_function(
            "id=>document.documentElement.dataset.activeScreen===id", arg=active
        )
        await expect(
            frame.locator('.workspace-nav a[aria-current="page"]')
        ).to_have_attribute("href", "#" + active)
        await frame.evaluate(
            "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
        )
        check = await frame.evaluate("""()=>{
          const h=document.querySelector('#page-heading').getBoundingClientRect();
          const n=document.querySelector('.workspace-nav').getBoundingClientRect();
          const focus=document.activeElement;
          return [focus.id,h.top,h.bottom,innerHeight,
            Math.min(h.right,n.right)>Math.max(h.left,n.left)+1 &&
              Math.min(h.bottom,n.bottom)>Math.max(h.top,n.top)+1,
            document.documentElement.scrollWidth-innerWidth]
        }""")
        assert check[0] in {
            "workspace-content",
            "tab-memory-maintenance",
            "tab-qzone-drafts",
        }, (name, check)
        assert (
            -0.5 <= check[1] < check[2] < check[3] and not check[4] and check[5] == 0
        ), (name, check)
        if name in aliases:
            await expect(frame.locator("#" + name)).to_be_visible()
    await nav.first.focus()
    for _ in links[1:]:
        await host.keyboard.press("Tab")
    await expect(nav.last).to_be_focused()
    await host.keyboard.press("Enter")
    await expect(frame.locator("#groups .settings-notice")).to_contain_text(
        "无法读取配置"
    )
    await expect(frame.locator("#workspace-content")).to_be_focused()
    await host.keyboard.press("Shift+Tab")
    await expect(nav.last).to_be_focused()
    await frame.evaluate("history.back()")
    await expect(frame.locator("html")).to_have_attribute(
        "data-active-screen", "overview"
    )


@pytest.mark.asyncio
async def test_hostile_text_long_reader_and_broken_image(host):
    """#61, #64 Keep text inert, decoding failures explicit and focus recoverable."""
    await host.set_viewport_size({"width": 360, "height": 800})
    marker = (
        '<img id="unsafe" src="https://invalid.test/a" onerror="alert(1)"> & ‘猫’ 🎨'
    )
    body = marker + "书桌" * 650 + " THE END"
    card = {
        "ok": True,
        "items": [
            {
                "id": "note",
                "kind": "note",
                "payload": {"text": body, "title": "长便签"},
            },
            {
                "id": "bad",
                "kind": "link",
                "payload": {"url": "javascript:alert(1)", "text": marker},
            },
            {
                "id": "url",
                "kind": "link",
                "payload": {"url": "https://invalid.test/" + "a" * 3000},
            },
            photo(3),
        ],
    }
    frame = await open_console(
        host,
        "shared-desk",
        {DESK: card, PHOTO: {"image": "data:image/png;base64,AAAA"}},
    )
    await host.evaluate("send({kind:'context',context:{isDark:true}})")
    await expect(frame.locator("html")).to_have_attribute("data-theme", "dark")
    await frame.locator('[data-item-id="3"]').scroll_into_view_if_needed()
    await expect(frame.locator('[data-item-id="3"] .polaroid-photo')).to_have_text(
        "照片暂时无法显示"
    )
    assert not await frame.locator("#unsafe").count()
    assert not await frame.locator('[data-item-id="bad"] a').count()
    link = frame.locator('[data-item-id="url"] a')
    assert "noopener" in await link.get_attribute("rel")
    draft = frame.locator(".desk-note-input")
    await draft.focus()
    await frame.evaluate(
        """text=>{
      const data=new DataTransfer();data.setData("text/plain",text);
      const accepted=document.activeElement.dispatchEvent(new ClipboardEvent('paste',
        {clipboardData:data,bubbles:true,cancelable:true}));
      if(accepted) document.execCommand("insertText",false,text);
    }""",
        marker,
    )
    await expect(draft).to_have_value(marker)
    button = frame.locator('[data-item-id="note"] .desk-reader-trigger')
    await button.focus()
    await host.keyboard.press("Enter")
    await expect(frame.locator(".desk-reader-copy")).to_have_text(body)
    assert await frame.evaluate("document.documentElement.dataset.irisQuality") == "eco"
    for dark in [False, True]:
        await host.evaluate("isDark=>send({kind:'context',context:{isDark}})", dark)
        await expect(frame.locator("html")).to_have_attribute(
            "data-theme", "dark" if dark else "light"
        )
        assert await frame.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert await frame.locator(".desk-reader-body").evaluate("""node=>{
          node.scrollTop=node.scrollHeight;
          return node.scrollHeight>node.clientHeight && node.scrollTop>0 &&
            node.scrollWidth<=node.clientWidth+1;
        }""")
        assert not await frame.locator("#unsafe").count()
        assert not await frame.evaluate("""document.getAnimations().some(
            a=>a.playState==='running' && a.effect.getTiming().iterations===Infinity)""")
    await host.keyboard.press("Escape")
    await expect(button).to_be_focused()
    await frame.locator('[data-item-id="3"] .desk-reader-trigger').press("Enter")
    await expect(frame.locator(".desk-reader-photo")).to_contain_text("暂时无法显示")
    await host.keyboard.press("Escape")
    await expect(frame.locator(".desk-reader-body img")).to_have_count(0)


@pytest.mark.asyncio
async def test_200_cards_30_returns_no_hidden_work(host):
    """#57, #63 Instrument actual calls, settled DOM, decoding and canvas draws in Chromium."""
    await host.add_init_script("""if (window.parent!==window) {
      window.measured={frames:0,paints:0,loads:0};
      const request=window.requestAnimationFrame.bind(window);
      window.requestAnimationFrame=cb=>request(time=>{
        if(cb.name==='draw') measured.frames++;
        return cb(time);
      });
      const clear=CanvasRenderingContext2D.prototype.clearRect;
      CanvasRenderingContext2D.prototype.clearRect=function(...args){
        if(this.canvas.classList?.contains('constellation-canvas')) measured.paints++;
        return clear.apply(this,args);
      };
      document.addEventListener('load',ev=>{
        if(ev.target instanceof HTMLImageElement && ev.target.closest('#shared-desk') &&
           ev.target.src.startsWith('data:image/')) {
          ev.target.decode().then(()=>{ measured.loads++ });
        }
      },true);
    }""")
    cards = {
        "ok": True,
        "items": [photo(i) for i in range(1, 201)],
        "limits": {"stage_limit": 4},
        "unread_inbox": 9,
    }
    graph = {
        "ok": True,
        "nodes": [
            {"id": "n1", "label": "REACHABLE", "color": "#A69AF4", "kind": "memory"}
        ],
        "edges": [],
    }
    frame = await open_console(
        host, "shared-desk", {DESK: cards, PHOTO: {"image": PIXEL}, MRI: graph}
    )
    await frame.locator(".desk-stage").scroll_into_view_if_needed()
    await frame.wait_for_function("measured.loads===4")
    await expect(frame.locator(".desk-polaroid")).to_have_count(4)
    await frame.locator(".desk-drawer-summary").click()
    await expect(frame.locator(".desk-drawer-row")).to_have_count(196)
    await expect(frame.locator(".desk-drawer img")).to_have_count(0)
    await frame.locator(".desk-drawer-row").last.scroll_into_view_if_needed()
    media = await host.evaluate(
        "calls.filter(q=>q.endpoint==='page/desk/media').map(q=>q.params.sha256)"
    )
    assert sorted(media) == [f"{i:064x}" for i in range(197, 201)]
    await frame.locator(".desk-drawer-summary").click()
    cdp = await host.context.new_cdp_session(host)
    await cdp.send("Performance.enable")
    counts = []
    for n in range(30):
        await go(frame, "subconscious-mri")
        await frame.locator(".constellation-canvas").scroll_into_view_if_needed()
        await expect(frame.locator(".mri-node-list-btn")).to_contain_text("REACHABLE")
        await frame.wait_for_function("measured.paints>0")
        if n == 0:
            await host.wait_for_timeout(350)
            idle = await frame.evaluate("measured")
            await host.wait_for_timeout(300)
            assert await frame.evaluate("measured") == idle
        await go(frame, "shared-desk")
        await frame.wait_for_function(
            "!document.querySelector('.desk-header button[aria-busy=true]')"
        )
        hidden = await frame.evaluate("measured")
        await frame.evaluate(
            "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
        )
        assert await frame.evaluate("measured") == hidden
        if n in [1, 14, 29]:
            await cdp.send("HeapProfiler.collectGarbage")
            dom_counters = await cdp.send("Memory.getDOMCounters")
            perf_metrics = {
                m["name"]: m["value"]
                for m in (await cdp.send("Performance.getMetrics"))["metrics"]
            }
            counts.append(
                {**dom_counters, "jsHeapUsedSize": perf_metrics["JSHeapUsedSize"]}
            )
    assert 0 < counts[0]["jsEventListeners"]
    assert (
        max(c["jsEventListeners"] for c in counts) <= counts[0]["jsEventListeners"] + 5
    ), counts
    assert max(c["nodes"] for c in counts) <= counts[0]["nodes"] + 50, counts
    assert 0 < counts[0]["jsHeapUsedSize"]
    assert counts[-1]["jsHeapUsedSize"] <= max(
        counts[0]["jsHeapUsedSize"] * 2.0,
        counts[0]["jsHeapUsedSize"] + 16 * 1024 * 1024,
    ), counts
    assert await frame.evaluate("measured.loads") == 4
    assert (
        await host.evaluate("calls.filter(q=>q.endpoint==='page/desk/media').length")
        == 4
    )
    await expect(frame.locator(".desk-inbox-pill")).to_contain_text("9 条")
    assert (
        await host.evaluate("calls.filter(q=>q.endpoint==='page/mri/snapshot').length")
        >= 30
    )


@pytest.mark.asyncio
async def test_service_cutoffs_after_valid_read(host):
    """#75 The same visual surface must distinguish a last reading from live activity."""
    frame = await open_console(
        host,
        replies={
            DESK: {"ok": True, "presence": {"status": "live", "activity_kind": "画画"}},
            LIFE: {"state": {"current_activity": "散步"}, "entries": []},
            MRI: {
                "ok": True,
                "source": "live",
                "generated_at": 1700000000,
                "nodes": [],
                "stats": {"active_nodes": 0},
            },
        },
    )
    await expect(frame.locator("#overview-posture-title")).to_contain_text("画画")
    await go(frame, "life")
    await expect(frame.locator("#life-activity")).to_contain_text("散步")
    await go(frame, "subconscious-mri")
    await expect(frame.locator(".mri-data-time")).to_contain_text("星图生成")
    await expect(frame.locator(".mri-live-badge")).to_have_attribute(
        "data-live", "true"
    )
    await host.evaluate(
        """keys=>keys.forEach(k=>delete replies[k])""", [MRI, LIFE, DESK]
    )
    await go(frame, "life")
    await expect(frame.locator("#life-notice")).to_contain_text("上次读取")
    await go(frame, "subconscious-mri")
    await expect(frame.locator(".mri-live-badge")).to_have_attribute(
        "data-live", "false"
    )
    await expect(frame.locator(".mri-live-badge")).to_contain_text("未更新")
    await go(frame, "overview")
    await expect(frame.locator("#overview-stale-pill")).to_contain_text("上次同步")
    await expect(frame.locator("#notice")).to_contain_text("部分状态同步失败")


@pytest.mark.asyncio
async def test_routing_snapshot_freshness_and_auth(host):
    """#75 A failed re-read keeps its date, an identity change removes the old catalogue."""
    response = {
        "state": "available",
        "defaults": [{"task": "摘要", "model": "FIRST-ACCOUNT"}],
        "providers": [],
        "groups": [],
    }
    frame = await open_console(
        host, replies={"page/model-routes": response}, routes=True
    )
    status = frame.locator("#status")
    await expect(status).to_have_attribute("data-state", "ready")
    await expect(frame.locator("#defaults")).to_contain_text("FIRST-ACCOUNT")
    await host.evaluate("delete replies['page/model-routes']")
    await frame.locator("#refresh").click()
    await expect(status).to_have_attribute("data-state", "error")
    await expect(status).to_contain_text("上次读取")
    await expect(status).to_contain_text("模型配置")
    await host.evaluate("send({kind:'session_reset'})")
    await expect(frame.locator("#defaults")).not_to_contain_text("FIRST-ACCOUNT")
    await expect(status).to_contain_text("重新读取")


@pytest.mark.asyncio
async def test_old_life_read_and_old_graph_cannot_return_on_new_identity(host):
    """#07, #62 Drop cross-tab private state and a late hidden page response."""
    secret = "OLD-ACCOUNT-SNAPSHOT"
    frame = await open_console(
        host,
        "overview",
        replies={
            MRI: {
                "ok": True,
                "nodes": [{"id": "memory", "label": secret, "color": "#A69AF4"}],
                "edges": [],
            },
            LIFE: {"state": {"current_activity": secret}, "entries": []},
            DESK: {"ok": True, "presence": {"status": "live", "activity_kind": secret}},
        },
    )
    await expect(frame.locator("#overview-posture-title")).to_contain_text(secret)
    await go(frame, "subconscious-mri")
    await expect(frame.locator(".mri-node-list-btn")).to_contain_text(secret)
    await go(frame, "life")
    await expect(frame.locator("#life-activity")).to_contain_text(secret)
    await host.evaluate("hold=['page/life/overview']")
    await frame.locator("#life-refresh").click()
    await host.wait_for_function("pending.length===1")
    await go(frame, "shared-desk")
    await host.evaluate("""()=>{
      send({kind:'context',context:{username:'b'}});
      answer(pending[0].requestId,replies['page/life/overview']);
    }""")
    await expect(frame.locator("body")).not_to_contain_text(secret)
    await frame.evaluate(
        "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert secret not in await frame.locator("body").text_content()
    await host.evaluate("""()=>{
      hold=[];
      replies['page/life/overview']={state:{current_activity:'NEW-LIFE'},entries:[]};
      replies['page/desk/state']={ok:true,items:[]};
      replies['page/mri/snapshot']={ok:true,nodes:[{id:'memory',label:'NEW-GRAPH',color:'#A69AF4'}],edges:[]};
    }""")
    await go(frame, "life")
    await expect(frame.locator("#life-activity")).to_contain_text("NEW-LIFE")
    await go(frame, "subconscious-mri")
    await expect(frame.locator(".mri-node-list-btn")).to_contain_text("NEW-GRAPH")


@pytest.mark.asyncio
async def test_mri_canvas_and_raf_stop_when_hidden_under_no_preference_motion():
    """#63 With reduced_motion='no-preference', MRI canvas/RAF stops when hidden or backgrounded."""
    errors = []
    denied = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            context = await browser.new_context(
                viewport={"width": 960, "height": 820},
                reduced_motion="no-preference",
                service_workers="block",
            )
            page = await context.new_page()
            page.set_default_timeout(4500)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on(
                "console",
                lambda m: errors.append(m.text) if m.type == "error" else None,
            )

            async def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc == "companion.local" and url.scheme == "http":
                    if url.path == "/host":
                        return await route.fulfill(content_type="text/html", body=HOST)
                    if url.path == "/bridge.js":
                        return await route.fulfill(
                            path=CORE / "astrbot/dashboard/plugin_page_bridge.js"
                        )
                    path = (VIEWS / unquote(url.path.lstrip("/"))).resolve()
                    if path.is_relative_to(VIEWS) and path.is_file():
                        if path.name == "index.html":
                            html = path.read_text(encoding="utf-8").replace(
                                "</head>", '<script src="/bridge.js"></script></head>'
                            )
                            return await route.fulfill(
                                content_type="text/html", body=html
                            )
                        return await route.fulfill(path=path)
                denied.append(route.request.url[:80])
                await route.abort()

            await context.route("**/*", serve)
            await page.add_init_script("""if (window.parent!==window) {
              window.measured={frames:0,paints:0};
              const request=window.requestAnimationFrame.bind(window);
              window.requestAnimationFrame=cb=>request(ts=>{
                if(cb.name==='draw') measured.frames++;
                return cb(ts);
              });
              const clear=CanvasRenderingContext2D.prototype.clearRect;
              CanvasRenderingContext2D.prototype.clearRect=function(...args){
                if(this.canvas.classList?.contains('constellation-canvas')) measured.paints++;
                return clear.apply(this,args);
              };
            }""")
            await page.goto(ORIGIN + "/host")
            graph = {
                "ok": True,
                "nodes": [
                    {"id": "n1", "label": "STAR-A", "color": "#A69AF4", "kind": "memory"},
                    {"id": "n2", "label": "STAR-B", "color": "#7AC7FF", "kind": "memory"},
                ],
                "edges": [{"source": "n1", "target": "n2", "weight": 0.8}],
            }
            frame = await open_console(page, "subconscious-mri", {MRI: graph})
            assert not await frame.evaluate(
                "matchMedia('(prefers-reduced-motion: reduce)').matches"
            )
            await frame.locator(".constellation-canvas").scroll_into_view_if_needed()
            await expect(frame.locator(".mri-node-list-btn").first).to_contain_text(
                "STAR-A"
            )
            await frame.wait_for_function("measured.paints > 0")

            # Trigger active camera animation under no-preference motion.
            before_anim = await frame.evaluate("measured")
            await frame.locator('button[aria-label="放大星图"]').click()
            await frame.wait_for_function(
                "prev => measured.frames > prev.frames && measured.paints > prev.paints",
                arg=before_anim,
            )

            # 1) Navigate away (hidden screen): active RAF & canvas draws must stop immediately.
            await go(frame, "shared-desk")
            hidden = await frame.evaluate("measured")
            await page.wait_for_timeout(350)
            await frame.evaluate(
                "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
            )
            assert await frame.evaluate("measured") == hidden

            # 2) Return to MRI, start another animation, verify it settles with zero idle RAF loop
            # under no-preference motion, and verify a backgrounded/scrolled-off canvas stops drawing.
            await go(frame, "subconscious-mri")
            await frame.locator('button[aria-label="缩小星图"]').click()
            await frame.wait_for_function(
                "prev => measured.frames > prev.frames", arg=hidden
            )
            await page.wait_for_timeout(450)
            settled = await frame.evaluate("measured")
            await page.wait_for_timeout(350)
            assert await frame.evaluate("measured") == settled

            # Start a fresh zoom animation and immediately hide the iframe host (backgrounded/hidden).
            await frame.locator('button[aria-label="放大星图"]').click()
            await frame.wait_for_function(
                "prev => measured.frames > prev.frames", arg=settled
            )
            await page.evaluate("document.querySelector('iframe').style.display = 'none'")
            await page.wait_for_timeout(80)
            backgrounded = await frame.evaluate("measured")
            await page.wait_for_timeout(400)
            assert await frame.evaluate("measured") == backgrounded
            await page.evaluate("document.querySelector('iframe').style.display = 'block'")
            await context.close()

            assert not errors
            assert not denied
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [360, 960])
async def test_reading_grid_reaches_every_card_without_saving_positions(host, width):
    """Exercise narrow mode and older snapshots with overlapping coordinates."""
    await host.set_viewport_size({"width": width, "height": 760})
    cards = [
        {
            "id": str(i),
            "kind": "note",
            "x": 0.5,
            "y": 0.5,
            "version": f"v{i}",
            "payload": {"text": f"NOTE-{i} " + "一场在海边的午后阵雨。" * 30},
        }
        for i in range(8)
    ]
    cards.append(
        {
            "id": "m",
            "kind": "music_card",
            "x": 0.5,
            "y": 0.5,
            "version": "m1",
            "payload": {"track": "青色的湖", "uploader": "大提琴版"},
        }
    )
    frame = await open_console(
        host, "shared-desk", {DESK: {"ok": True, "items": cards}}
    )
    await expect(frame.locator(".desk-polaroid")).to_have_count(9)
    await expect(frame.locator(".desk-reading-btn")).to_have_attribute(
        "aria-pressed", "true"
    )
    for dark in [False, True]:
        await host.evaluate(
            "isDark=>send({kind:'context',context:{username:'a',isDark}})", dark
        )
        await frame.wait_for_function(
            "v=>document.documentElement.dataset.theme===v",
            arg="dark" if dark else "light",
        )
        details = await frame.evaluate("""() => {
            const query = s=>document.querySelector(s);
            const rect = el=>el.getBoundingClientRect();
            const footer = rect(query('.desk-stage-caption'));
            const panel = rect(query('.desk-stage'));
            const cards = [...document.querySelectorAll('.desk-polaroid')].map(rect);
            const visible = cards.every(b=>b.left>=panel.left && b.right<=panel.right &&
               b.top>=panel.top && b.bottom<=footer.top);
            const filter = query('.desk-filter-pills');
            const lum = rgb=>{
                const v = rgb.match(/[\\d.]+/g).slice(0,3).map(Number).map(n=>n/255)
                    .map(n=>n<=.04045?n/12.92:((n+.055)/1.055)**2.4);
                return .2126*v[0]+.7152*v[1]+.0722*v[2];
            };
            const paper = lum(getComputedStyle(query('.desk-kind-music_card')).backgroundColor);
            const contrast = ['title', 'artist', 'eyebrow'].map(k=>{
                const ink = lum(getComputedStyle(query('.music-card-'+k)).color);
                return (Math.max(ink,paper)+.05)/(Math.min(ink,paper)+.05);
            });
            return [visible,filter.scrollWidth-filter.clientWidth,Math.min(...contrast)];
        }""")
        assert details[0] and details[1] == 0 and details[2] >= 4.5, details
        last = frame.locator(".desk-polaroid[data-item-id='7'] .desk-reader-trigger")
        await last.click()
        await expect(frame.locator(".desk-reader-body")).to_contain_text("NOTE-7")
        await frame.locator(".desk-reader-header button").click()
    assert not await host.evaluate("calls.filter(q=>q.action==='api:post')")


@pytest.mark.asyncio
async def test_rejected_desk_batch_is_not_retried_as_individual_writes(host):
    """An ambiguous response or authorization failure must not trigger new writes."""
    endpoint = "page/desk/item_action"
    await host.evaluate("p => { writeProbe=p }", endpoint)
    items = [
        {"kind": "note", "id": str(i), "payload": {"text": "Test"}} for i in range(3)
    ]
    frame = await open_console(
        host, "shared-desk", {DESK: {"ok": True, "items": items}}
    )
    await frame.locator(".desk-tidy-btn").click()
    await host.wait_for_function(
        "calls.filter(q=>q.endpoint==='page/desk/state').length>=2"
    )
    assert await host.evaluate(
        "calls.filter(q=>q.action==='api:post').map(q=>q.body.action)"
    ) == ["batch_move"]


@pytest.mark.asyncio
async def test_overview_uses_last_observation_without_inventing_presence(host):
    """A stale desk signal may coexist with a real, separately dated life entry."""
    desk = {
        "ok": True,
        "items": [],
        "presence": {"status": "live"},
        "state_meta": {"status": "stale"},
        "cat_posture": {"label": "SUPERSEDED"},
        "mood": {"warmth": 0.8},
    }
    life = {
        "state": {"current_activity": "书架边看画册", "updated_at": 1720394000},
        "entries": [],
    }
    frame = await open_console(host, "overview", {DESK: desk, LIFE: life})
    await expect(frame.locator("#overview-stale-pill")).to_be_visible()
    hero = frame.locator("#overview-heartbeat")
    await expect(hero).not_to_contain_text("SUPERSEDED")
    await expect(hero).to_contain_text("上次记录")
    await expect(hero).to_contain_text("书架边看画册")
    assert "80%" not in await hero.inner_text()
    await host.evaluate("""() => {
        replies['page/desk/state'].state_meta.status='live';
        replies['page/desk/state'].cat_posture={label:'CURRENT'};
    }""")
    await frame.locator("#refresh").click()
    await expect(hero).to_contain_text("CURRENT")
    await expect(hero).to_contain_text("80%")
    await expect(hero).not_to_contain_text("书架边看画册")
