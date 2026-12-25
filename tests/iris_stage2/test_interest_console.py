import pytest
from playwright.async_api import async_playwright

from tests.iris_stage2.test_live_console import CORE, HOST, ORIGIN, VIEWS


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [360, 658, 940, 1154, 1280])
async def test_interest_details(width):
    history = [
        {
            "occurred_at": "2026-12-19T" + clock + ":00+08:00",
            "kind": kind,
            "progress": progress,
        }
        for clock, kind, progress in [
            ("20:51", "live_activity", "喝茶"),
            ("20:39", "live_activity", "分杯"),
            ("20:29", "共同经历", "收拾餐桌后煮热果茶"),
        ]
    ]
    payload = {
        "entries": [],
        "state": {},
        "active_obsessions": [
            {
                "id": "tea",
                "title": "冬日居家自制热饮",
                "stage": "tinkering",
                "intensity": 0.585,
                "progress": 0.585,
                "history": history,
            }
        ],
    }
    payload["state"]["active_interests"] = [
        {"topic": "冬日居家自制热饮" + str(i), "progress": "在家尝试新的热饮做法。" * 4}
        for i in range(5)
    ]
    payload["active_obsessions"].extend(
        {
            "id": f"note{i}",
            "title": "绘画" + str(i),
            "stage": "discovery",
            "notes": ["雪夜与星光" * 60],
        }
        for i in range(7)
    )
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            host = await browser.new_page(viewport={"width": width, "height": 800})
            errors = []
            host.on("pageerror", lambda exc: errors.append(str(exc)))
            host.on(
                "console",
                lambda m: errors.append(m.text) if m.type == "error" else None,
            )

            async def serve(route):
                from urllib.parse import urlsplit

                url = urlsplit(route.request.url)
                if url.netloc == "companion.local":
                    if url.path == "/host":
                        return await route.fulfill(content_type="text/html", body=HOST)
                    if url.path == "/api/plugin/page/bridge-sdk.js":
                        return await route.fulfill(
                            path=CORE / "astrbot/dashboard/plugin_page_bridge.js"
                        )
                    path = (VIEWS / url.path.lstrip("/")).resolve()
                    if VIEWS in path.parents and path.is_file():
                        return await route.fulfill(path=path)
                await route.abort()

            await host.route("**/*", serve)
            await host.goto(ORIGIN + "/host")
            await host.evaluate(
                """data=>{replies["page/life/overview"]=data;const f=document.createElement("iframe");f.src="/companion/index.html#life";document.body.append(f)}""",
                payload,
            )
            frame = host.frame_locator("iframe")
            await frame.locator(".lf-record summary").first.click(timeout=4500)
            panel = frame.locator(".lf-history")
            stats = await panel.evaluate("""e=>{
                const box=e.getBoundingClientRect(), left=document.querySelector('.lf-interests').getBoundingClientRect();
                const list=e.querySelector('.lf-scroll');
                return [innerWidth, box.height, left.height, list.clientHeight, list.scrollHeight,
                  document.querySelector('.lf-main').getBoundingClientRect().top-box.bottom]
            }""")
            print("panel", stats)
            w, height, left, inner, total, gap = stats
            if 640 <= w <= 960:
                assert abs(height - left) < 3 and gap < 40
            if w <= 960:
                assert 100 < inner < total and height < 560
            note = panel.locator(".lf-note").last
            await note.locator("summary").click(timeout=3000)
            assert await note.evaluate(
                "e=>e.open && e.querySelector('.lf-trace').scrollHeight<=e.querySelector('.lf-trace').clientHeight+1"
            )
            if w <= 960:
                assert abs((await panel.bounding_box())["height"] - height) < 2
            assert await frame.locator(".lf-record time").count() == 3
            text = await frame.locator(".lf-obs-list").first.inner_text()
            assert "继续尝试" in text and "收拾餐桌" in text and "%" not in text
            assert await frame.locator("html").evaluate("e=>e.scrollWidth<=innerWidth")
            assert (
                await host.evaluate(
                    "calls.filter(x=>x.endpoint==='page/desk/state').length"
                )
                == 0
            )
            assert not errors
        finally:
            await browser.close()
