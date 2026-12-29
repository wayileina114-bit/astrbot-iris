"""Offline browser contract for the shipped Vue console."""

import os
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

SDK = """
window.reads=[];
window.held=[];
window.AstrBotPluginPage={
  ready: async()=>{},
  apiGet: async (path,params={})=>{
    reads.push([path,params.projection,Math.round(performance.now())]);
    if(path==='page/status'){
      if(params.projection!=='summary')await new Promise(r=>held.push(r));
      return {state:'active',records:params.projection==='summary'?{}:{derived_index_health:{state:'healthy',fts_ok:true}}};
    }
    if(path==='page/life/overview')return {state:{current_activity:'IRIS_BEACON'},entries:[]};
    return {ok:true,items:[],capsules:[]};
  }
};
new MutationObserver(()=>{
 if(!window.beacon&&document.body?.textContent.includes('IRIS_BEACON')) window.beacon=Math.round(performance.now());
}).observe(document,{childList:true,subtree:true,characterData:true});
"""


def _resolve_console_dir() -> Path:
    stage = os.getenv("COMPANION_UI_STAGE_DIR", "").strip()
    if stage:
        return (Path(stage) / "companion").resolve()
    return Path(
        os.getenv(
            "IRIS_CONSOLE_DIR",
            "data/plugins/astrbot_plugin_cat_companion/views/companion",
        )
    ).resolve()


@pytest.mark.asyncio
async def test_navigation_requests():
    base = _resolve_console_dir()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            for suffix, width in [
                ("overview", 1280),
                ("shared-desk", 360),
                ("life", 960),
                ("subconscious-mri", 1440),
            ]:
                page = await browser.new_page(viewport={"width": width, "height": 800})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))

                async def serve(route):
                    url = route.request.url
                    if url == "https://iris.test/api/plugin/page/bridge-sdk.js":
                        await route.fulfill(
                            content_type="application/javascript", body=SDK
                        )
                        return
                    path = (base / url.split("iris.test/")[-1].split("#")[0]).resolve()
                    if (
                        url.startswith("https://iris.test/")
                        and base in path.parents
                        and path.is_file()
                    ):
                        await route.fulfill(path=path)
                    else:
                        await route.abort()

                await page.route("**/*", serve)
                await page.goto("https://iris.test/index.html#" + suffix)
                await page.wait_for_timeout(650)
                calls = await page.evaluate("reads")
                paths = [row[0] for row in calls]
                print(suffix, calls, await page.evaluate("window.beacon"))
                if suffix == "overview":
                    assert await page.evaluate(
                        "Boolean(window.beacon && held.length===1)"
                    )
                    assert await page.get_by_title("刷新", exact=True).is_enabled()
                    await page.evaluate("window.t=performance.now()")
                    await page.keyboard.press("Alt+2")
                    await page.wait_for_timeout(600)
                    new_calls = await page.evaluate(
                        "reads.slice(" + str(len(paths)) + ")"
                    )
                    assert [r[0] for r in new_calls] == ["page/desk/state"]
                    print(
                        "SWITCH_MS", new_calls[0][2] - await page.evaluate("window.t")
                    )
                    # Lazy capsule loading: opening capsules tab fetches page/desk/capsules once!
                    await page.locator(".dk-compose-trigger").click()
                    await page.locator('#dk-stationery-drawer [role="tablist"] button:has-text("胶囊")').click()
                    await page.wait_for_timeout(300)
                    capsule_calls = await page.evaluate(
                        "reads.filter(r => r[0] === 'page/desk/capsules').length"
                    )
                    assert capsule_calls == 1
                    # Switching back to overview and returning to desk must NOT eagerly refetch capsules.
                    await page.keyboard.press("Alt+1")
                    await page.wait_for_timeout(600)
                    await page.keyboard.press("Alt+2")
                    await page.wait_for_timeout(350)
                    assert await page.evaluate(
                        "reads.filter(r => r[0] === 'page/desk/capsules').length"
                    ) == 1
                    await page.keyboard.press("Alt+1")
                    await page.wait_for_timeout(600)
                    # Deduplicated in-flight health diagnostic settles cleanly without blocking first paint.
                    assert await page.evaluate("held.length >= 1")
                    await page.evaluate("while(held.length) held.shift()()")
                    await page.wait_for_timeout(80)
                    assert await page.evaluate("held.length === 0")
                    assert "IRIS_BEACON" in await page.locator("body").inner_text()
                    assert await page.get_by_title("刷新", exact=True).is_enabled()
                    await page.evaluate("""() => {
                        window.AstrBotPluginPage.apiGet = async () => new Promise(()=>{});
                        document.dispatchEvent(new CustomEvent('iris:auth-changed',{detail:{reason:'bridge_http_401'}}));
                    }""")
                    await page.wait_for_timeout(400)
                    assert "IRIS_BEACON" not in await page.locator("body").inner_text()
                else:
                    assert paths.count("page/desk/state") == int(
                        suffix == "shared-desk"
                    )
                    assert paths.count("page/life/overview") == int(suffix == "life")
                    assert paths.count("page/mri/snapshot") == int(
                        suffix == "subconscious-mri"
                    )
                    assert len([r for r in calls if r[1] == "health"]) == 0
                assert not errors, errors
                await page.close()
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_host_bridge_late_identity_and_failure():
    base = _resolve_console_dir()
    host = """<script>
    let account='first',blocked=null;
    const send=m=>document.querySelector('iframe').contentWindow.postMessage({channel:'astrbot-plugin-page',...m},location.origin);
    window.switchUser=()=>{account='second'; send({kind:'context',context:{username:account,isDark:true}})};
    window.release=()=>send(blocked);
    window.addEventListener('message',({data:q})=>{
      if(q.channel!=='astrbot-plugin-page')return;
      if(q.kind==='ready')send({kind:'context',context:{username:account,isDark:false}});
      if(q.kind!=='request')return;
      let data={ok:true,items:[]};
      if(q.endpoint==='page/status')data={state:'active',records:{}};
      if(q.endpoint==='page/life/overview')data={state:{current_activity:'LIFE_'+account},entries:[]};
      const msg={kind:'response',requestId:q.requestId,ok:true,data};
      if(q.endpoint==='page/life/overview'&&account==='first'){blocked=msg;return;}
      if(q.params?.projection==='health'){msg.ok=false;msg.status=503;msg.error='unavailable'}
      send(msg);
    });
    </script><iframe width="1024" height="700" src="/index.html"></iframe>"""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()

            async def serve(route):
                url = route.request.url
                if url == "https://iris.test/":
                    await route.fulfill(content_type="text/html", body=host)
                elif url == "https://iris.test/api/plugin/page/bridge-sdk.js":
                    await route.fulfill(
                        path="astrbot/dashboard/plugin_page_bridge.js",
                        content_type="application/javascript",
                    )
                else:
                    path = (base / url.split("iris.test/")[-1]).resolve()
                    if (
                        url.startswith("https://iris.test/")
                        and base in path.parents
                        and path.is_file()
                    ):
                        await route.fulfill(path=path)
                    else:
                        await route.abort()

            await page.route("**/*", serve)
            await page.goto("https://iris.test/")
            await page.wait_for_function("!!blocked", timeout=4000)
            await page.evaluate("switchUser()")
            frame = page.frames[1]
            await frame.get_by_text("LIFE_second", exact=False).first.wait_for(
                timeout=4000
            )
            await page.evaluate("release()")
            await page.wait_for_timeout(300)
            body = await frame.locator("body").inner_text()
            assert "LIFE_second" in body and "LIFE_first" not in body
            assert await frame.get_by_title("刷新", exact=True).is_enabled()
        finally:
            await browser.close()
