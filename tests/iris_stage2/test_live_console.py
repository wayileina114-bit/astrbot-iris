"""Offline Chromium contracts for the shipped console, iframe bridge and view lifetimes."""

import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import pytest_asyncio
from playwright.async_api import async_playwright, expect

CORE = Path(__file__).resolve().parents[2]
_STAGE_ENV = os.environ.get("COMPANION_UI_STAGE_DIR", "").strip()
VIEWS = (
    (CORE / _STAGE_ENV).resolve()
    if _STAGE_ENV
    else CORE / "data/plugins/astrbot_plugin_cat_companion/views"
)


def _resolve_view_file(url_path: str) -> Path | None:
    rel = unquote(url_path.lstrip("/"))
    if _STAGE_ENV and rel.startswith("模型分工/"):
        rel = "routing/" + rel[len("模型分工/") :]
    candidate = (VIEWS / rel).resolve()
    if candidate.is_relative_to(VIEWS) and candidate.is_file():
        return candidate
    return None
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
REFRESH = '.nso-tool-btn[aria-label="刷新"]'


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
                    if url.path == "/api/plugin/page/bridge-sdk.js":
                        return await route.fulfill(
                            path=CORE / "astrbot/dashboard/plugin_page_bridge.js"
                        )
                    path = _resolve_view_file(url.path)
                    if path is not None:
                        if path.name == "index.html":
                            html = path.read_text(encoding="utf-8")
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
        await wait_for_instrument(frame, screen)
    return frame


async def go(frame, screen):
    await frame.evaluate("name=>location.hash=name", screen)
    await wait_for_instrument(frame, screen)


async def wait_for_instrument(frame, screen):
    screen = {"record-management": "memory", "qzone-review": "qzone"}.get(
        screen, screen
    )
    instrument = {
        "overview": "home",
        "subconscious-mri": "mri",
        "shared-desk": "desk",
        "diaries": "codex",
        "thoughts": "codex",
        "life": "codex",
    }.get(screen, "rack")
    await frame.wait_for_function(
        "name => document.body.dataset.instrument === name", arg=instrument
    )
    await frame.locator(
        {
            "home": ".ps-root",
            "mri": ".mri-canvas",
            "desk": ".dk-shell",
            "rack": ".rk-shell",
            "codex": ".nso-stage > *",
        }[instrument]
    ).first.wait_for()
    await frame.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    await frame.wait_for_function(
        "!document.querySelector('.nso-view-enter-active, .nso-view-leave-active, .rk-swap-leave-active')"
    )


async def open_draft(frame):
    draft = frame.locator(".dk-stationery-input")
    if not await draft.count():
        await frame.locator(".dk-compose-trigger").click()
    await draft.wait_for()
    return draft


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
    connection = frame.locator(".nso-led")
    status = frame.locator(".st-status")
    await expect(status).to_contain_text("无法读取配置")
    await expect(status).to_be_visible()
    await expect(connection).to_have_attribute("title", "系统在线")
    await expect(connection).to_be_visible()
    assert "已同步最新" not in await frame.locator(".st-form").inner_text()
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
    await frame.locator(".st-toolbar-btns button:first-child").click()
    await expect(status).to_contain_text("已同步当前生效配置")
    await expect(status).to_have_attribute("data-state", "ready")
    await expect(connection).to_have_attribute("title", "系统在线")
    # Success -> failure transition: failing reload must show local error while .nso-led stays active.
    await host.evaluate("delete replies['page/settings']")
    await frame.locator(".st-toolbar-btns button:first-child").click()
    await expect(status).to_contain_text("无法读取配置")
    await expect(status).to_have_attribute("data-state", "error")
    await expect(status).to_be_visible()
    await expect(connection).to_have_attribute("title", "系统在线")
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
    drawing_slot = frame.locator(".st-form")
    await expect(drawing_slot.locator(".st-status")).to_contain_text(
        "已同步当前生效配置"
    )
    await expect(drawing_slot).to_contain_text("DRAWING-CURRENT-FIELD")

    # Now resolve the stale non-current (#memory) settings response with failure.
    await host.evaluate("answer(pending[0].requestId, null)")
    await frame.evaluate(
        "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert await frame.evaluate("location.hash.slice(1)") == "drawing"
    await expect(drawing_slot.locator(".st-status")).to_contain_text(
        "已同步当前生效配置"
    )
    await expect(drawing_slot).to_contain_text("DRAWING-CURRENT-FIELD")
    await expect(frame.locator(".nso-led")).to_have_attribute("title", "系统在线")

    # Navigate back to #memory -> its own panel reflects the failure, then test late success from #qzone.
    await expect(frame.locator(".nso-toast")).to_have_count(0)
    await go(frame, "qzone")
    await host.wait_for_function("pending.length === 3")
    assert await host.evaluate("pending[2].params.section") == "qzone"

    await go(frame, "memory")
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
    memory_slot = frame.locator(".st-form")
    assert await frame.evaluate("location.hash.slice(1)") == "memory"
    await expect(memory_slot.locator(".st-status")).to_contain_text(
        "已同步当前生效配置"
    )
    await expect(memory_slot).to_contain_text("MEMORY-CURRENT-FIELD")
    assert "LATE-QZONE-FIELD" not in await memory_slot.text_content()


@pytest.mark.asyncio
async def test_missing_data_is_not_a_measurement(host):
    """#58, #75 A missing field and a zero are not the same value."""
    frame = await open_console(host)
    await expect(frame.locator(".ps-stale-dot")).to_be_visible()
    await frame.locator(".star-face").click()
    readings = frame.locator(".ps-astrolabe dialog .readings")
    await expect(readings).to_contain_text("温暖 —")
    await expect(readings).to_contain_text("活力 —")
    await expect(readings).to_contain_text("好奇 —")
    await frame.locator('.ps-astrolabe dialog [aria-label="关闭星盘"]').click()
    await host.evaluate("""() => Object.assign(replies['page/desk/state'], {
        presence: { status: 'live' },
        mood: { warmth: 0, energy: 0, curiosity: 0 },
    })""")
    await frame.locator(REFRESH).click()
    await expect(frame.locator(".ps-stale-dot")).to_have_count(0)
    await frame.locator(".star-face").click()
    await expect(readings).to_contain_text("温暖 0%")
    await expect(readings).to_contain_text("活力 0%")
    await expect(readings).to_contain_text("好奇 0%")
    await frame.locator('.ps-astrolabe dialog [aria-label="关闭星盘"]').click()
    await go(frame, "life")
    rhythm = frame.locator(".lf-side")
    await expect(rhythm).to_contain_text("待确认")
    await expect(rhythm).not_to_contain_text("已暂停")
    await expect(rhythm).not_to_contain_text("今日 0 条")
    await host.evaluate("""() => Object.assign(replies["page/life/overview"],
          {schedule:{enabled:false},today_count:0})""")
    await frame.locator(REFRESH).click()
    await expect(rhythm).to_contain_text("已暂停")
    await expect(rhythm).to_contain_text("今日 0 条")
    await go(frame, "subconscious-mri")
    await expect(frame.locator(".mri-time")).to_contain_text("未提供")
    await expect(frame.locator(".mri-active")).to_have_text("活跃 —")
    await go(frame, "shared-desk")
    await expect(frame.locator(".dk-inbox")).to_contain_text("待同步")
    await host.evaluate("replies['page/mri/snapshot'].stats={active_nodes:0}")
    await go(frame, "subconscious-mri")
    await frame.locator(REFRESH).click()
    await expect(frame.locator(".mri-active")).to_have_text("活跃 0")


@pytest.mark.asyncio
async def test_account_switch_clears_private_draft_and_late_images(host):
    """#07, #97 The next account sees its own photo even with reused identifiers."""
    card = {"ok": True, "owner_scope": "reused", "items": [photo(1)]}
    frame = await open_console(host, "shared-desk", {DESK: card}, [PHOTO])
    draft = await open_draft(frame)
    await draft.fill("OLD-SCOPE-DRAFT")
    await frame.locator(".dk-card.mat-photo").scroll_into_view_if_needed()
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
    await expect(frame.locator(".dk-stationery-input")).to_have_count(0)
    current = frame.locator('.dk-card-img[alt="NEW-ACCOUNT"]')
    await current.wait_for()
    await current.evaluate("img=>img.decode()")
    await host.evaluate(
        "answer(pending[0].requestId,{image:'data:image/png;base64,AAAA'})"
    )
    await frame.evaluate(
        "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    draft = await open_draft(frame)
    await expect(draft).to_have_value("")
    assert "OLD-SCOPE-DRAFT" not in await frame.evaluate(
        "JSON.stringify(sessionStorage)"
    )
    await expect(current).to_have_attribute("src", PIXEL)
    assert "PHOTO-1" not in await frame.locator(".dk-shell").text_content()


@pytest.mark.asyncio
async def test_reentry_never_commits_a_previous_read(host):
    """#62 Initiate actual fetches before and after navigation, complete in reverse."""
    frame = await open_console(host, "shared-desk", hold=[DESK])
    await host.wait_for_function("pending.length===1")
    await go(frame, "memory")
    await go(frame, "shared-desk")
    await frame.locator(".nso-tool-btn[aria-label=刷新]").click()
    await host.wait_for_function("pending.length===2")
    await host.evaluate("""()=>{
      const note=text=>({ok:true,items:[{id:"same",kind:"note",payload:{text}}]});
      answer(pending[1].requestId,note("NEW-READ"));
      answer(pending[0].requestId,note("STALE-READ"));
    }""")
    await expect(frame.locator(".dk-card-body")).to_have_text("NEW-READ")
    await frame.evaluate(
        "()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))"
    )
    assert "STALE-READ" not in await frame.locator(".dk-shell").text_content()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,button", [("drop", "放到书桌"), ("cat-reply", "请猫猫回信")]
)
async def test_pinned_capacity_conflict_preserves_draft(host, operation, button):
    """#56 Observe the real bridge's structured 409 and count requests outside the iframe."""
    frame = await open_console(host, "shared-desk")
    await host.evaluate("path => {writeProbe=path}", "page/desk/" + operation)
    draft = await open_draft(frame)
    await draft.fill("KEEP MY UNSENT TEXT")
    await frame.get_by_role("button", name=button, exact=True).click()
    await expect(frame.locator(".nso-toast")).to_contain_text(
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
    nav = frame.locator(".nso-nav-btn")
    await expect(nav).to_have_count(5)
    rack = {
        "memory": "记忆与维护",
        "meme-library": "表情图库",
        "qzone": "QQ 空间",
        "drawing": "绘图节点",
        "media": "视频与语音",
        "groups": "群聊与工具",
        "routing": "模型分工",
    }
    tabs = {"life": "自主生活", "diaries": "日记", "thoughts": "独白"}
    aliases = {
        "record-management": ("memory", "记录修订与索引"),
        "qzone-review": ("qzone", "草稿审校"),
    }
    for name in ["shared-desk", "subconscious-mri", *tabs, *rack, *aliases, "overview"]:
        await go(frame, name)
        await expect(frame.locator('.nso-nav-btn[aria-current="page"]')).to_have_count(
            1
        )
        target = aliases[name][0] if name in aliases else name
        if target in rack:
            await expect(
                frame.locator('.rk-item[aria-current="page"] .rk-item-label')
            ).to_have_text(rack[target])
        if name in tabs:
            await expect(
                frame.locator('.cdx-tabs [aria-selected="true"]')
            ).to_have_text(tabs[name])
        if name in aliases:
            await expect(frame.locator('.st-tabs [aria-selected="true"]')).to_have_text(
                aliases[name][1]
            )
        check = await frame.evaluate("""()=>{
          const h=document.querySelector('.nso-stage').getBoundingClientRect();
          const n=document.querySelector('.nso-nav').getBoundingClientRect();
          return [h.top,h.bottom,innerHeight,
            Math.min(h.right,n.right)>Math.max(h.left,n.left)+1 &&
              Math.min(h.bottom,n.bottom)>Math.max(h.top,n.top)+1,
            document.documentElement.scrollWidth-innerWidth]
        }""")
        assert (
            -0.5 <= check[0] < check[1] <= check[2] + 0.5
            and not check[3]
            and check[4] == 0
        ), (name, check)
    await nav.first.focus()
    for _ in range(4):
        await host.keyboard.press("Tab")
    await expect(nav.last).to_be_focused()
    await host.keyboard.press("Enter")
    await wait_for_instrument(frame, "qzone")
    await expect(nav.last).to_have_attribute("aria-current", "page")
    group = frame.locator(".rk-item").filter(has_text="群聊与工具")
    await group.focus()
    await host.keyboard.press("Enter")
    await expect(group).to_have_attribute("aria-current", "page")
    await wait_for_instrument(frame, "groups")
    await expect(frame.locator(".st-wrap")).to_contain_text("无法读取配置")
    await expect(group).to_be_focused()
    await go(frame, "overview")
    await frame.evaluate("history.back()")
    await wait_for_instrument(frame, "groups")
    await expect(group).to_have_attribute("aria-current", "page")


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
                "id": "overlong",
                "kind": "link",
                "payload": {"url": "https://invalid.test/" + "a" * 3000},
            },
            {
                "id": "url",
                "kind": "link",
                "payload": {"url": "https://invalid.test/" + "a" * 1800},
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
    await expect(frame.locator('[data-item-id="3"] .dk-img-skeleton')).to_have_text(
        "照片暂时无法显示"
    )
    assert not await frame.locator("#unsafe").count()
    assert not await frame.locator('[data-item-id="bad"] a').count()
    assert not await frame.locator('[data-item-id="overlong"] a').count()
    link = frame.locator('[data-item-id="url"] a')
    assert "noopener" in await link.get_attribute("rel")
    draft = await open_draft(frame)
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
    await host.keyboard.press("Escape")
    button = frame.locator('[data-item-id="note"] .dk-read-btn')
    await button.focus()
    await host.keyboard.press("Enter")
    await expect(frame.locator(".dk-modal-text")).to_have_text(body)
    assert await frame.evaluate(
        "matchMedia('(prefers-reduced-motion: reduce)').matches"
    )
    for dark in [False, True]:
        await host.evaluate("isDark=>send({kind:'context',context:{isDark}})", dark)
        await expect(frame.locator("html")).to_have_attribute(
            "data-theme", "dark" if dark else "light"
        )
        assert await frame.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert await frame.locator(".dk-modal-body").evaluate("""node=>{
          node.scrollTop=node.scrollHeight;
          return node.scrollHeight>node.clientHeight && node.scrollTop>0 &&
            node.scrollWidth<=node.clientWidth+1;
        }""")
        assert not await frame.locator("#unsafe").count()
        assert not await frame.evaluate("""document.getAnimations().some(
            a=>a.playState==='running' && a.effect.getTiming().iterations===Infinity)""")
    await host.keyboard.press("Escape")
    await expect(button).to_be_focused()
    await frame.locator('[data-item-id="3"] .dk-read-btn').press("Enter")
    await expect(frame.locator(".dk-modal-body")).to_contain_text("暂时无法显示")
    await host.keyboard.press("Escape")
    await expect(frame.locator(".dk-modal-body img")).to_have_count(0)


@pytest.mark.asyncio
async def test_200_cards_30_returns_no_hidden_work(host):
    """#57, #63 Instrument actual calls, settled DOM, decoding and canvas draws in Chromium."""
    await host.add_init_script("""if (window.parent!==window) {
      window.measured={frames:0,paints:0,loads:0};
      const request=window.requestAnimationFrame.bind(window);
      window.requestAnimationFrame=cb=>request(time=>{
        if (document.querySelector('.mri-canvas')) measured.frames++;
        return cb(time);
      });
      const clear=CanvasRenderingContext2D.prototype.fillRect;
      CanvasRenderingContext2D.prototype.fillRect=function(...args){
        if(this.canvas.classList?.contains('mri-canvas')) measured.paints++;
        return clear.apply(this,args);
      };
      document.addEventListener('load',ev=>{
        if(ev.target instanceof HTMLImageElement && ev.target.closest('.dk-shell') &&
           ev.target.src.startsWith('data:image/')) {
          ev.target.decode().then(()=>{ measured.loads++ });
        }
      },true);
    }""")
    cards = {
        "ok": True,
        "items": [photo(i) for i in range(1, 201)],
        "limits": {"stage_limit": 4},
        "draft_scope": "test-account",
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
    await frame.locator(".dk-stage-inner").scroll_into_view_if_needed()
    await frame.wait_for_function("measured.loads===4")
    await expect(frame.locator(".dk-card")).to_have_count(4)
    await frame.locator(".dk-overflow summary").click()
    await expect(frame.locator(".dk-overflow button")).to_have_count(196)
    await expect(frame.locator(".dk-overflow img")).to_have_count(0)
    await frame.locator(".dk-overflow button").last.scroll_into_view_if_needed()
    media = await host.evaluate(
        "calls.filter(q=>q.endpoint==='page/desk/media').map(q=>q.params.sha256)"
    )
    assert sorted(media) == [f"{i:064x}" for i in range(197, 201)]
    await frame.locator(".dk-overflow summary").click()
    cdp = await host.context.new_cdp_session(host)
    await cdp.send("Performance.enable")
    counts = []
    for n in range(30):
        await go(frame, "subconscious-mri")
        await frame.locator(".mri-canvas").scroll_into_view_if_needed()
        await frame.locator(".mri-stat-btn").click()
        await expect(frame.locator(".mri-index-item")).to_contain_text("REACHABLE")
        await frame.wait_for_function("measured.paints>0")
        if n == 0:
            await host.wait_for_timeout(350)
            idle = await frame.evaluate("measured")
            await host.wait_for_timeout(300)
            assert await frame.evaluate("measured") == idle
        await go(frame, "shared-desk")
        await frame.wait_for_function(
            "count => measured.loads === count", arg=(n + 2) * 4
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
    assert await frame.evaluate("measured.loads") == 4 * 31
    assert (
        await host.evaluate("calls.filter(q=>q.endpoint==='page/desk/media').length")
        == 4
    )
    await expect(frame.locator(".dk-inbox")).to_contain_text("等她看 · 9")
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
    await expect(frame.locator(".ps-posture")).to_contain_text("画画")
    await host.evaluate("delete replies['page/desk/state']")
    await frame.locator(REFRESH).click()
    await expect(frame.locator(".ps-stale-dot")).to_contain_text("上次同步")
    await expect(frame.locator(".ps-posture")).not_to_contain_text("画画")
    await expect(frame.locator("body")).to_contain_text("书桌摘要读取失败")
    await go(frame, "life")
    await expect(frame.locator(".lf-activity")).to_contain_text("散步")
    await host.evaluate("delete replies['page/life/overview']")
    await frame.locator(REFRESH).click()
    await expect(frame.locator(".lf-stale")).to_contain_text("上次读取")
    await expect(frame.locator(".lf-activity")).to_contain_text("散步")
    await go(frame, "subconscious-mri")
    badge = frame.locator(".mri-stat-chip[data-live]")
    await expect(badge).to_have_attribute("data-live", "true")
    await expect(badge).to_contain_text("快照")
    await host.evaluate("delete replies['page/mri/snapshot']")
    await frame.locator(REFRESH).click()
    await expect(badge).to_have_attribute("data-live", "false")
    await expect(badge).to_contain_text("未更新")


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
    body = frame.locator("body")
    await expect(body).to_contain_text("FIRST-ACCOUNT")
    await host.evaluate("delete replies['page/model-routes']")
    await frame.locator(".pb-refresh").click()
    status = frame.locator(".pb-err.is-stale")
    await expect(status).to_contain_text("上次读取")
    await expect(status).to_contain_text("模型配置")
    await expect(body).to_contain_text("FIRST-ACCOUNT")
    await host.evaluate("hold=['page/model-routes']")
    await frame.locator(".pb-refresh").click()
    await host.wait_for_function("pending.length===1")
    await host.evaluate("send({kind:'session_reset'})")
    await expect(frame.locator(".rtp-error-banner[role=alert]")).to_contain_text(
        "重新读取"
    )
    await expect(body).not_to_contain_text("FIRST-ACCOUNT")
    await host.evaluate(
        """old=>{
        hold=[];
        replies['page/model-routes']={...old,defaults:[{task:"摘要",model:"NEXT-ACCOUNT"}]};
        send({kind:'context',context:{username:'b'}});
    }""",
        response,
    )
    await expect(body).to_contain_text("NEXT-ACCOUNT")
    await host.evaluate("old=>answer(pending[0].requestId,old)", response)
    await frame.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    await expect(body).not_to_contain_text("FIRST-ACCOUNT")
    await expect(body).to_contain_text("NEXT-ACCOUNT")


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
    await expect(frame.locator(".ps-posture")).to_contain_text(secret)
    await go(frame, "subconscious-mri")
    await frame.locator(".mri-stat-btn").click()
    await expect(frame.locator(".mri-index-item")).to_contain_text(secret)
    await go(frame, "life")
    await expect(frame.locator(".lf-activity")).to_contain_text(secret)
    await host.evaluate("hold=['page/life/overview']")
    await frame.locator(REFRESH).click()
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
    await expect(frame.locator(".lf-activity")).to_contain_text("NEW-LIFE")
    await go(frame, "subconscious-mri")
    await frame.locator(".mri-stat-btn").click()
    await expect(frame.locator(".mri-index-item")).to_contain_text("NEW-GRAPH")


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
                    if url.path == "/api/plugin/page/bridge-sdk.js":
                        return await route.fulfill(
                            path=CORE / "astrbot/dashboard/plugin_page_bridge.js"
                        )
                    path = _resolve_view_file(url.path)
                    if path is not None:
                        if path.name == "index.html":
                            html = path.read_text(encoding="utf-8")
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
                if (document.querySelector('.mri-canvas')) measured.frames++;
                return cb(ts);
              });
              const clear=CanvasRenderingContext2D.prototype.fillRect;
              CanvasRenderingContext2D.prototype.fillRect=function(...args){
                if(this.canvas.classList?.contains('mri-canvas')) measured.paints++;
                return clear.apply(this,args);
              };
            }""")
            await page.goto(ORIGIN + "/host")
            graph = {
                "ok": True,
                "nodes": [
                    {
                        "id": "n1",
                        "label": "STAR-A",
                        "color": "#A69AF4",
                        "kind": "memory",
                    },
                    {
                        "id": "n2",
                        "label": "STAR-B",
                        "color": "#7AC7FF",
                        "kind": "memory",
                    },
                ],
                "edges": [{"source": "n1", "target": "n2", "weight": 0.8}],
            }
            frame = await open_console(page, "subconscious-mri", {MRI: graph})
            assert not await frame.evaluate(
                "matchMedia('(prefers-reduced-motion: reduce)').matches"
            )
            await frame.locator(".mri-canvas").scroll_into_view_if_needed()
            await frame.locator(".mri-stat-btn").click()
            await expect(frame.locator(".mri-index-item").first).to_contain_text(
                "STAR-A"
            )
            await frame.wait_for_function("measured.paints > 0")

            # Trigger active camera animation under no-preference motion.
            before_anim = await frame.evaluate("measured")
            await frame.locator('button[title="放大"]').click()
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

            # 2) Return to MRI under no-preference motion: calm ambient radar/comet animation
            # continues past interactive settling at a throttled cadence (~30fps) instead of
            # freezing after 1-2s, while blur and hidden/backgrounded states stop all work.
            await go(frame, "subconscious-mri")
            await frame.locator('button[title="缩小"]').click()
            await frame.wait_for_function(
                "prev => measured.frames > prev.frames", arg=hidden
            )
            await page.wait_for_timeout(450)
            running_a = await frame.evaluate("measured")
            await page.wait_for_timeout(350)
            running_b = await frame.evaluate("measured")
            frames_delta = running_b["frames"] - running_a["frames"]
            paints_delta = running_b["paints"] - running_a["paints"]
            assert paints_delta >= 4, f"Expected continuous ambient MRI animation, got {running_a} -> {running_b}"
            assert paints_delta < frames_delta, (
                f"Expected throttled ambient canvas paints (< frames), got paints={paints_delta}, frames={frames_delta}"
            )

            # 3) Window blur pauses the ambient loop cleanly (0 frames/paints), focus resumes it.
            await frame.evaluate("window.dispatchEvent(new Event('blur'))")
            await page.wait_for_timeout(80)
            blurred = await frame.evaluate("measured")
            await page.wait_for_timeout(350)
            assert await frame.evaluate("measured") == blurred
            await frame.evaluate("window.dispatchEvent(new Event('focus'))")
            await frame.wait_for_function(
                "prev => measured.paints > prev.paints", arg=blurred
            )

            # 4) Hiding the iframe host (backgrounded/hidden) stops all RAF & canvas draws.
            await page.evaluate(
                "document.querySelector('iframe').style.display = 'none'"
            )
            await page.wait_for_timeout(80)
            backgrounded = await frame.evaluate("measured")
            await page.wait_for_timeout(400)
            assert await frame.evaluate("measured") == backgrounded
            await page.evaluate(
                "document.querySelector('iframe').style.display = 'block'"
            )
            await frame.wait_for_function(
                "prev => measured.paints > prev.paints", arg=backgrounded
            )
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
    gallery = frame.locator(".dk-view-toggle button").first
    await gallery.click()
    await expect(gallery).to_have_attribute("aria-pressed", "true")
    items = frame.locator(".dk-card[data-item-id]")
    await expect(items).to_have_count(9)
    for dark in [False, True]:
        await host.evaluate(
            "isDark=>send({kind:'context',context:{username:'a',isDark}})", dark
        )
        await frame.wait_for_function(
            "v=>document.documentElement.dataset.theme===v",
            arg="dark" if dark else "light",
        )
        await frame.evaluate(
            "() => Promise.all(document.getAnimations().filter(a=>a.effect.getTiming().iterations===1).map(a=>a.finished.catch(()=>{})))"
        )
        details = await frame.evaluate(r"""() => {
            const query = s=>document.querySelector(s);
            const rect = el=>el.getBoundingClientRect();
            const panel = rect(query('.dk-shell'));
            const cards = [...document.querySelectorAll('.dk-card[data-item-id]')].map(rect);
            const inside = cards.every(b=>b.left>=panel.left-.5 && b.right<=panel.right+.5);
            const overlaps = cards.some((a,i)=>cards.slice(i+1).some(b=>
                Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1 &&
                Math.min(a.right,b.right)-Math.max(a.left,b.left)>1));
            const lum = rgb=>{
                const v = rgb.match(/[\d.]+/g).slice(0,3).map(Number).map(n=>n/255)
                    .map(n=>n<=.04045?n/12.92:((n+.055)/1.055)**2.4);
                return .2126*v[0]+.7152*v[1]+.0722*v[2];
            };
            const paper=lum(getComputedStyle(query('.dk-card.mat-music')).backgroundColor);
            const contrast=['.dk-card-title','.dk-card-body','.dk-sub'].map(k=>{
                const ink=lum(getComputedStyle(query('.dk-card.mat-music '+k)).color);
                return (Math.max(ink,paper)+.05)/(Math.min(ink,paper)+.05);
            });
            return [inside,overlaps,document.documentElement.scrollWidth-innerWidth,contrast];
        }""")
        assert (
            details[0] and not details[1] and details[2] == 0 and min(details[3]) >= 4.5
        ), details
        for card in cards:
            trigger = frame.locator(
                ".dk-card[data-item-id='" + card["id"] + "'] .dk-read-btn"
            )
            await trigger.scroll_into_view_if_needed()
            await expect(trigger).to_be_in_viewport()
            await trigger.click(trial=True)
        last = frame.locator(".dk-card[data-item-id='7'] .dk-read-btn")
        await last.click()
        await expect(frame.locator(".dk-modal-body")).to_contain_text("NOTE-7")
        await frame.locator(".dk-modal-head button").click()
        await expect(last).to_be_focused()
    assert not await host.evaluate("calls.filter(q=>q.action==='api:post')")


@pytest.mark.asyncio
async def test_artwork_only_loads_lightbox_on_read(host):
    artifact = "page/life/artifact"
    item = photo(2)
    item["payload"]["media"] = (
        "/astrbot_plugin_cat_companion/"
        + artifact
        + "?entry_id=example&sha256="
        + "a" * 64
        + "&format=original"
    )
    frame = await open_console(
        host,
        "shared-desk",
        {DESK: {"ok": True, "items": [item]}, artifact: {"image": PIXEL}},
    )
    await frame.locator(".dk-card-img").wait_for()
    formats = (
        "calls.filter(q=>q.endpoint==='page/life/artifact').map(q=>q.params.format)"
    )
    assert await host.evaluate(formats) == ["thumbnail"]
    await host.evaluate("hold=['page/life/artifact']")
    await frame.locator(".dk-read-btn").click()
    await host.wait_for_function("pending.length===1")
    assert await host.evaluate(formats) == ["thumbnail", "lightbox"]
    await expect(frame.locator(".dk-modal-img")).to_have_attribute("src", PIXEL)
    # The decoding error can arrive during the closing transition.
    await frame.evaluate("""() => {
        const old = document.querySelector('.dk-modal-img');
        document.querySelector('.dk-modal-head button').click();
        old.dispatchEvent(new Event('error'));
    }""")
    await host.evaluate(
        "answer(pending[0].requestId,{image:'data:image/png;base64,AAAA'})"
    )
    await expect(frame.locator(".dk-card-img")).to_have_attribute("src", PIXEL)
    await expect(frame.locator(".dk-modal-img")).to_have_count(0)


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
    # The current gallery auto-arranges cards locally. A rejected pin, like
    # a rejected legacy batch, must never be replayed as other writes.
    await frame.locator('button[title="置顶"]').first.click()
    await expect(frame.locator(".nso-toast")).to_contain_text("操作未能完成")
    assert await host.evaluate(
        "calls.filter(q=>q.action==='api:post').map(q=>q.body.action)"
    ) == ["pin"]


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
    await expect(frame.locator(".ps-stale-dot")).to_be_visible()
    hero = frame.locator(".ps-root")
    await expect(hero).not_to_contain_text("SUPERSEDED")
    await expect(hero).to_contain_text("上次记录")
    await expect(hero).to_contain_text("书架边看画册")
    assert "80%" not in await hero.inner_text()
    await host.evaluate("""() => {
        replies['page/desk/state'].state_meta.status='live';
        replies['page/desk/state'].cat_posture={label:'CURRENT'};
    }""")
    await frame.locator(REFRESH).click()
    await expect(hero).to_contain_text("CURRENT")
    await expect(hero).to_contain_text("80%")
    await expect(frame.locator(".ps-posture")).not_to_contain_text("书架边看画册")


@pytest.mark.asyncio
async def test_shared_desk_scope_switch_clears_media_and_refresh_preserves_lightbox(
    host,
):
    """Switching draft_scope must clear mediaUrls, while same-scope refresh preserves lightbox."""
    artifact = "page/life/artifact"
    sha = "b" * 64
    item = {
        "kind": "artwork_card",
        "id": "art-scope-1",
        "version": "v1",
        "payload": {
            "title": "画作",
            "media": f"/astrbot_plugin_cat_companion/{artifact}?entry_id=e1&index=0&sha256={sha}&format=original",
        },
    }
    lightbox_pixel = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
    )
    scope_b_pixel = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    frame = await open_console(
        host,
        "shared-desk",
        {
            DESK: {"ok": True, "draft_scope": "scope-a", "items": [item]},
            artifact: {"image": PIXEL},
        },
    )
    await expect(frame.locator(".dk-card-img")).to_have_attribute("src", PIXEL)

    # Open modal and let lightbox load a distinct image.
    await host.evaluate("px => { replies['page/life/artifact'] = { image: px }; }", lightbox_pixel)
    await frame.locator(".dk-read-btn").click()
    await expect(frame.locator(".dk-modal-img")).to_have_attribute("src", lightbox_pixel)

    # Same-scope refresh must keep the loaded lightbox image without wiping it.
    await host.evaluate("hold = ['page/life/artifact']")
    await frame.locator(REFRESH).evaluate("el => el.click()")
    await host.wait_for_function("calls.filter(q=>q.endpoint==='page/desk/state').length>=2")
    await expect(frame.locator(".dk-modal-img")).to_have_attribute("src", lightbox_pixel)
    await frame.locator(".dk-modal-head button").click()

    # Switching draft_scope while modal is open and an old-scope lightbox fetch resolves late
    # must discard the stale response and show only the new scope's lightbox & card media.
    stale_scope_a_pixel = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    await host.evaluate("() => { hold = ['page/life/artifact']; pending.length = 0; }")
    await frame.locator(".dk-read-btn").click()
    await host.wait_for_function("pending.filter(p => p.endpoint === 'page/life/artifact').length >= 1")
    await host.evaluate(
        """() => {
            replies['page/desk/state'] = { ...replies['page/desk/state'], draft_scope: 'scope-b' };
        }"""
    )
    await frame.locator(REFRESH).evaluate("el => el.click()")
    await host.wait_for_function("calls.filter(q=>q.endpoint==='page/desk/state').length>=3")
    await host.wait_for_function(
        "pending.filter(p => p.endpoint === 'page/life/artifact' && p.params?.format === 'lightbox').length >= 2"
    )
    # Resolve the stale scope-a lightbox request first, then scope-b requests.
    await host.evaluate(
        """([stalePx, nextPx]) => {
            const stale = pending.find(p => p.endpoint === 'page/life/artifact' && p.params?.format === 'lightbox');
            answer(stale.requestId, { image: stalePx });
            for (const req of pending.filter(p => p.endpoint === 'page/life/artifact' && p.requestId !== stale.requestId)) {
                answer(req.requestId, { image: nextPx });
            }
            hold = [];
            replies['page/life/artifact'] = { image: nextPx };
        }""",
        [stale_scope_a_pixel, scope_b_pixel],
    )
    await expect(frame.locator(".dk-modal-img")).to_have_attribute("src", scope_b_pixel)
    await frame.locator(".dk-modal-head button").click()
    await expect(frame.locator(".dk-card-img")).to_have_attribute("src", scope_b_pixel)


@pytest.mark.asyncio
async def test_shared_desk_gallery_overflow_dedupes_pins_and_hides_in_list_mode(host):
    """Explicit pinned items must not duplicate into galleryOverflow, and list mode hides overflow."""
    items = [
        {"kind": "note", "id": f"n{i}", "version": "v1", "payload": {"title": f"NOTE-{i}", "text": f"body-{i}"}}
        for i in range(1, 5)
    ]
    items.append(
        {"kind": "note", "id": "p-late", "version": "v1", "pinned": True, "payload": {"title": "PINNED-LATE", "text": "pinned"}}
    )
    frame = await open_console(
        host,
        "shared-desk",
        {
            DESK: {
                "ok": True,
                "draft_scope": "scope-overflow",
                "limits": {"stage_limit": 3},
                "items": items,
            }
        },
    )
    await expect(frame.locator(".dk-spotlight-zone")).to_contain_text("PINNED-LATE")
    await expect(frame.locator(".dk-overflow")).to_have_count(1)
    await expect(frame.locator(".dk-overflow summary")).to_contain_text("更多卡片（2）")
    await frame.locator(".dk-overflow summary").click()
    await expect(frame.locator(".dk-overflow")).to_contain_text("NOTE-3")
    await expect(frame.locator(".dk-overflow")).to_contain_text("NOTE-4")
    await expect(frame.locator(".dk-overflow")).not_to_contain_text("PINNED-LATE")

    # Switching to list mode shows all 5 items inline with zero overflow section.
    await frame.get_by_role("button", name="列表").click()
    await expect(frame.locator(".dk-overflow")).to_have_count(0)
    await expect(frame.locator(".dk-spotlight-zone")).to_have_count(0)
    await expect(frame.locator("main article")).to_have_count(5)
    for title in ("NOTE-1", "NOTE-2", "NOTE-3", "NOTE-4", "PINNED-LATE"):
        await expect(frame.locator("main")).to_contain_text(title)


@pytest.mark.asyncio
async def test_routing_failed_bridge_stays_not_ready_on_scope_event(host):
    """If connectBridge() fails, scope events must not force bridgeReady=true."""
    await host.context.route(
        "**/api/plugin/page/bridge-sdk.js",
        lambda route: route.fulfill(
            content_type="application/javascript",
            body=(
                "window.AstrBotPluginView = {"
                "ready: () => Promise.reject(new Error('ready rejected')),"
                "apiGet: () => Promise.reject(new Error('not ready')),"
                "apiPost: () => Promise.reject(new Error('not ready')),"
                "onContext: () => () => {},"
                "onHostCapabilities: () => () => {},"
                "onHeaderCommand: () => () => {},"
                "};"
            ),
        ),
    )
    await host.evaluate("""() => {
        const frame = document.createElement('iframe');
        frame.src = '/模型分工/index.html';
        document.body.append(frame);
    }""")
    await host.wait_for_function("document.querySelectorAll('iframe').length === 1")
    frame = host.frames[1]
    await expect(frame.locator(".rtp-error-banner")).to_contain_text("ready rejected")
    await frame.evaluate("""() => {
        document.dispatchEvent(new CustomEvent('iris:source-revoked'));
        document.dispatchEvent(new CustomEvent('iris:auth-changed', { detail: { reason: 'context_identity_changed' } }));
    }""")
    await expect(frame.locator(".rtp-error-banner")).to_contain_text("ready rejected")
    await expect(frame.locator(".pb-refresh")).to_have_count(0)
