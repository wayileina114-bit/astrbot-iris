"""Exercise the shipped SDK inside an offline, opaque sandbox."""

from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from astrbot.dashboard.services.plugin_page_service import (
    PluginPageService,
    _launcher_origins,
)

VIEWS = (
    Path(__file__).resolve().parents[1]
    / "data/plugins/astrbot_plugin_cat_companion/views"
)
CHILD = "http://127.0.0.1:17654"


def test_launcher_ancestors_are_exact_and_scoped(monkeypatch):
    monkeypatch.setenv(
        "ASTRBOT_LAUNCHER_FRAME_ANCESTORS",
        "https://project.example * https://bad.example/path http://user@other.example",
    )
    monkeypatch.delenv("ASTRBOT_LAUNCHER", raising=False)
    assert _launcher_origins(CHILD) == []
    assert PluginPageService.build_security_headers()["X-Frame-Options"] == "SAMEORIGIN"
    monkeypatch.setenv("ASTRBOT_LAUNCHER", "1")
    origins = _launcher_origins(CHILD)
    assert {
        "tauri://localhost",
        "https://tauri.localhost",
        "http://tauri.localhost",
        "http://localhost:17654",
        "https://project.example",
        CHILD,
    } == set(origins)
    headers = PluginPageService.build_security_headers(request_url=CHILD)
    assert all(origin in headers["Content-Security-Policy"] for origin in origins)
    assert "http://localhost:*" not in headers["Content-Security-Policy"]


@pytest.mark.asyncio
async def test_real_sdk_origin_binding_and_header_revocation(monkeypatch):
    playwright = pytest.importorskip("playwright.async_api")
    monkeypatch.delenv("ASTRBOT_LAUNCHER_FRAME_ANCESTORS", raising=False)
    root = (VIEWS / "模型分工").resolve()
    service = PluginPageService(None)
    async with playwright.async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            for parent, launcher, allowed in (
                (CHILD, False, True),
                ("http://tauri.localhost", True, True),
                ("http://localhost:17654", True, True),
                ("http://localhost:17655", True, False),
                ("http://tauri.localhost", False, False),
                ("http://untrusted.invalid", True, False),
            ):
                monkeypatch.setenv("ASTRBOT_LAUNCHER", "1" if launcher else "0")
                sdk = await service.serve_bridge_sdk(
                    asset_token="",
                    locale="zh-CN",
                    theme=None,
                    request_url=CHILD + "/bridge.js",
                )
                context = await browser.new_context(service_workers="block")
                page = await context.new_page()
                page.set_default_timeout(4000)
                unexpected = []
                page.on(
                    "pageerror", lambda error: unexpected.append(type(error).__name__)
                )

                async def serve(route):
                    url = route.request.url
                    path = unquote(urlsplit(url).path)
                    if url == parent + "/host":
                        return await route.fulfill(
                            content_type="text/html",
                            body="""
                        <script>
                        const channel = 'astrbot-plugin-page';
                        window.received = [];
                        window.send = data => frames[0].postMessage({channel, ...data}, '*');
                        window.addEventListener('message', event => {
                            const q = event.data;
                            if (event.source !== frames[0] || event.origin !== 'null' || q.channel !== channel) return;
                            received.push(q);
                            if (q.kind === 'ready') send({kind:'context',context:{isEmbedded:true,isDark:true}});
                            if (q.kind === 'request') send({kind:'response',requestId:q.requestId,ok:true,
                                data:{ok:true,providers:[],defaults:[],groups:[]}});
                        });
                        </script>
                        <iframe sandbox="allow-scripts" src="""
                            + '"'
                            + CHILD
                            + '/index.html?embed=host"></iframe>',
                        )
                    if not url.startswith(CHILD + "/"):
                        unexpected.append("unexpected origin")
                        return await route.abort()
                    public = {"Access-Control-Allow-Origin": "null"}
                    if path == "/api/plugin/page/bridge-sdk.js":
                        return await route.fulfill(
                            content_type="application/javascript",
                            body=sdk.content,
                            headers=public,
                        )
                    resource = (root / path.lstrip("/")).resolve()
                    if not resource.is_relative_to(root) or not resource.is_file():
                        unexpected.append(path)
                        return await route.abort()
                    await route.fulfill(path=resource, headers=public)

                await context.route("**/*", serve)
                await page.goto(parent + "/host")
                child = page.frames[1]
                await child.wait_for_function(
                    "!!window.AstrBotPluginView && !!document.querySelector('.rtp-shell')"
                )
                await page.evaluate(
                    "send({type:'astrbot:plugin:hostCapabilities',headerSlot:true})"
                )
                await page.evaluate(
                    "send({kind:'context',context:{isEmbedded:true,isDark:true,hostHeaderSlot:true}})"
                )
                await child.evaluate(
                    "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
                )
                if allowed:
                    await page.wait_for_function(
                        "received.some(q=>q.endpoint === 'page/model-routes')"
                    )
                    await page.wait_for_function(
                        "received.some(q=>q.type === 'astrbot:host:headerSlot' && q.title)"
                    )
                    assert (
                        await child.evaluate("AstrBotPluginView.getHostOrigin()")
                        == parent
                    )
                    assert await child.locator(".rtp-bar").count() == 0
                    await page.evaluate(
                        "send({type:'astrbot:plugin:hostCapabilities',headerSlot:false})"
                    )
                    await child.locator(".rtp-bar").wait_for()
                    await page.wait_for_function(
                        "received.some(q=>q.type === 'astrbot:host:headerSlot' && q.active === false)"
                    )
                    assert (
                        await page.evaluate(
                            "received.filter(q=>q.active === false).length"
                        )
                        == 1
                    )
                else:
                    assert (
                        await child.evaluate("AstrBotPluginView.getContext()") is None
                    )
                    assert await page.evaluate("received.length") == 0
                assert unexpected == [], (parent, unexpected)
                await context.close()
        finally:
            await browser.close()
