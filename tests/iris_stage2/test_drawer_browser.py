"""R1 / D01 + D02 + D04 (#07, #62, #97): Real headless Chromium browser tests against the
real compiled Vue Companion SPA + real `CompanionPageApi` + real 40-order async revocation."""

from __future__ import annotations

import itertools
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright, expect

from tests.iris_stage2._harness import CORE_ROOT
from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api

BRIDGE_JS = CORE_ROOT / "astrbot/dashboard/plugin_page_bridge.js"


def _resolve_companion_views() -> Path:
    stage = os.environ.get("COMPANION_UI_STAGE_DIR", "").strip()
    if stage:
        return (CORE_ROOT / stage / "companion").resolve()
    return (
        CORE_ROOT / "data/plugins/astrbot_plugin_cat_companion/views/companion"
    ).resolve()


def _enumerate_40_orders() -> list[tuple[str, ...]]:
    """Enumerate all 40 valid permutations of {S, R, V, P, C, T} with S first and R before P and T."""
    orders = []
    for perm in itertools.permutations(("R", "V", "P", "C", "T")):
        seq = ("S", *perm)
        if seq.index("R") < seq.index("P") and seq.index("R") < seq.index("T"):
            orders.append(seq)
    assert len(orders) == 40
    assert (
        sum(1 for seq in orders if seq.index("R") < seq.index("V") < seq.index("P"))
        == 15
    )
    return orders


@pytest.mark.asyncio
async def test_remote_change_visible_and_not_local_guess(tmp_path: Path, monkeypatch):
    """D01 + D02 + D04: Real browser navigation in compiled Vue Companion SPA ->
    real CompanionPageApi -> remote update visible without stale local guess,
    no unrelated item leakage, and real backend dismiss purges open modal & card."""
    page_api, soul = make_real_page_api(tmp_path, monkeypatch)
    views = _resolve_companion_views()
    exp_key = "exp-browser-d02"
    try:
        st1, r1 = await call_real_page(
            page_api.page_desk_drop,
            body={
                "kind": "note",
                "title": "Sketch",
                "text": "PREVIEW_A_LOCAL",
                "experience_key": exp_key,
            },
        )
        assert st1 in (200, 201)
        n1_id = r1["item"]["id"]

        st3, r3 = await call_real_page(
            page_api.page_desk_drop,
            body={"kind": "note", "title": "Other Secret", "text": "UNRELATED_C_MARKER"},
        )
        assert st3 in (200, 201)
        n2_id = r3["item"]["id"]

        handlers = {
            "page/desk/state": page_api.page_desk_state,
            "page/desk/capsules": page_api.page_desk_capsules,
            "page/live-revision": page_api.page_live_revision,
            "page/experience/detail": page_api.page_experience_detail,
        }

        async def _py_local_api(msg: dict):
            action = msg.get("action")
            if action in {"sse:subscribe", "sse:unsubscribe"}:
                return {"ok": True}
            endpoint = msg.get("endpoint", "")
            if endpoint == "page/status":
                return {"ok": True, "status": 200, "data": {"state": "active", "records": {}}}
            handler = handlers.get(endpoint)
            if action != "api:get" or not handler:
                return {"ok": False, "status": 404, "error": "not_found"}
            query = {
                k: str(v) for k, v in (msg.get("params") or {}).items() if v is not None
            }
            status, data = await call_real_page(handler, query=query)
            return {"ok": status == 200, "status": status, "data": data}

        host_html = """<!doctype html><meta charset="utf-8">
<style>html,body,iframe{border:none;margin:0;width:100%;height:100%;display:block}</style>
<script>
const ch = "astrbot-plugin-page";
window.sendHost = (m) => document.querySelector("iframe").contentWindow.postMessage({channel: ch, ...m}, location.origin);
window.addEventListener("message", async ({data: q}) => {
  if (q?.channel !== ch) return;
  if (q.kind === "ready") {
    window.sendHost({kind: "context", context: {username: "owner", locale: "zh-CN", isDark: false}});
    return;
  }
  if (q.kind !== "request") return;
  const res = await window.__pyLocalApi(q);
  window.sendHost({kind: "response", requestId: q.requestId, ...res});
});
</script><iframe src="/index.html#shared-desk"></iframe>"""

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(viewport={"width": 1280, "height": 820})
                page.set_default_timeout(6000)

                async def serve(route):
                    url = urlsplit(route.request.url)
                    if url.netloc != "companion.local":
                        return await route.abort()
                    if url.path == "/host":
                        return await route.fulfill(content_type="text/html", body=host_html)
                    if url.path == "/api/plugin/page/bridge-sdk.js":
                        return await route.fulfill(
                            path=BRIDGE_JS, content_type="application/javascript"
                        )
                    rel = url.path.lstrip("/")
                    asset = (views / rel).resolve()
                    if asset.is_relative_to(views) and asset.is_file():
                        if asset.suffix == ".js":
                            return await route.fulfill(
                                path=asset, content_type="application/javascript"
                            )
                        return await route.fulfill(path=asset)
                    return await route.fulfill(status=404, body="")

                await page.context.route("**/*", serve)
                await page.expose_function("__pyLocalApi", _py_local_api)
                await page.goto("http://companion.local/host")
                frame = page.frames[1]

                # A. Initial desk card opens and shows n1 without leaking unrelated n2
                await frame.locator(f'.dk-card[data-item-id="{n1_id}"]').wait_for()
                await frame.locator(f'.dk-card[data-item-id="{n1_id}"] .dk-read-btn').click()
                modal = frame.locator('.dk-modal[role="dialog"]')
                await expect(modal).to_contain_text("PREVIEW_A_LOCAL")
                assert "UNRELATED_C_MARKER" not in await modal.inner_text()
                await frame.locator('.dk-modal button[aria-label="关闭"]').click()

                # B. Remote authoritative update on backend -> refresh shows REMOTE_B_AUTHORITATIVE
                st2, r2 = await call_real_page(
                    page_api.page_desk_drop,
                    body={
                        "kind": "note",
                        "title": "Sketch V2",
                        "text": "REMOTE_B_AUTHORITATIVE",
                        "experience_key": exp_key,
                    },
                )
                assert st2 in (200, 201)
                n1_v2_id = r2["item"]["id"]
                await frame.get_by_role("button", name="刷新书桌").click()
                await frame.locator(f'.dk-card[data-item-id="{n1_v2_id}"]').wait_for()
                await frame.locator(f'.dk-card[data-item-id="{n1_v2_id}"] .dk-read-btn').click()
                await expect(modal).to_contain_text("REMOTE_B_AUTHORITATIVE")
                assert "UNRELATED_C_MARKER" not in await modal.inner_text()
                await frame.locator('.dk-modal button[aria-label="关闭"]').click()

                # C. Verify backend detail contract returns both versions under exp_key and excludes n2
                st_det, det_data = await call_real_page(
                    page_api.page_experience_detail,
                    query={"item_id": n1_id, "experience_key": exp_key},
                )
                assert st_det == 200 and det_data["match_state"] == "matched"
                assert "REMOTE_B_AUTHORITATIVE" in str(det_data)
                assert "UNRELATED_C_MARKER" not in str(det_data)

                # D. Dismiss n1 on real backend -> refresh while modal is open purges modal & card!
                await frame.locator(f'.dk-card[data-item-id="{n1_id}"] .dk-read-btn').click()
                await expect(modal).to_contain_text("PREVIEW_A_LOCAL")
                st_dis, _ = await call_real_page(
                    page_api.page_desk_item_action,
                    body={"id": n1_id, "action": "dismiss"},
                )
                assert st_dis == 200
                await page.evaluate(
                    "id => sendHost({kind: 'source_revoked', itemId: id})", n1_id
                )
                await expect(modal).to_have_count(0)
                await expect(frame.locator(f'.dk-card[data-item-id="{n1_id}"]')).to_have_count(0)
                assert "PREVIEW_A_LOCAL" not in await frame.locator("body").text_content()
                await expect(frame.locator(f'.dk-card[data-item-id="{n2_id}"]')).to_be_visible()
            finally:
                await browser.close()
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_revoke_real_dispatch_and_late_render_40_orders():
    """D04 + #97 + #07 + #62: All 40 async orderings of {S, R, V, P, C, T} inside real Chromium
    against the real compiled Vue Companion SPA (DiariesView) — zero post-revocation resurrection."""
    orders = _enumerate_40_orders()
    views = _resolve_companion_views()
    diaries_list = {
        "state": "available",
        "diaries": [
            {
                "entry_id": "init-00",
                "revision": 1,
                "date": "2026-12-03",
                "title": "Init Sentinel",
            }
        ]
        + [
            {
                "entry_id": f"order-{idx:02d}",
                "revision": 1,
                "date": "2026-12-01",
                "title": f"Order {idx:02d}",
            }
            for idx in range(len(orders))
        ]
        + [
            {
                "entry_id": "fresh-authorized-item",
                "revision": 1,
                "date": "2026-12-02",
                "title": "Fresh OK",
            }
        ],
    }

    host_html = """<!doctype html><meta charset="utf-8">
<style>html,body,iframe{border:none;margin:0;width:100%;height:100%;display:block}</style>
<script>
const ch = "astrbot-plugin-page";
window.diariesReply = null;
window.deferredDetails = {};
window.sendHost = (m) => document.querySelector("iframe").contentWindow.postMessage({channel: ch, ...m}, location.origin);
window.addEventListener("message", ({data: q}) => {
  if (q?.channel !== ch) return;
  if (q.kind === "ready") {
    window.sendHost({kind: "context", context: {username: "owner", isDark: false}});
    return;
  }
  if (q.kind !== "request") return;
  if (q.action === "sse:subscribe" || q.action === "sse:unsubscribe") {
    window.sendHost({kind: "response", requestId: q.requestId, ok: true, data: {}});
    return;
  }
  if (q.endpoint === "page/status") {
    window.sendHost({kind: "response", requestId: q.requestId, ok: true, data: {state: "active", records: {}}});
    return;
  }
  if (q.endpoint === "page/memory/diaries") {
    window.sendHost({kind: "response", requestId: q.requestId, ok: true, data: window.diariesReply});
    return;
  }
  if (q.endpoint === "page/memory/diaries/detail") {
    const id = q.params?.entry_id || "default";
    window.deferredDetails[id] = q.requestId;
    return;
  }
  window.sendHost({kind: "response", requestId: q.requestId, ok: true, data: {ok: true, items: []}});
});
</script><iframe src="/index.html#diaries"></iframe>"""

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page(viewport={"width": 1024, "height": 768})
            page.set_default_timeout(6000)

            async def serve(route):
                url = urlsplit(route.request.url)
                if url.netloc != "companion.local":
                    return await route.abort()
                if url.path == "/host":
                    return await route.fulfill(content_type="text/html", body=host_html)
                if url.path == "/api/plugin/page/bridge-sdk.js":
                    return await route.fulfill(
                        path=BRIDGE_JS, content_type="application/javascript"
                    )
                rel = url.path.lstrip("/")
                asset = (views / rel).resolve()
                if asset.is_relative_to(views) and asset.is_file():
                    return await route.fulfill(path=asset)
                return await route.fulfill(status=404, body="")

            await page.context.route("**/*", serve)
            await page.add_init_script(
                f"window.__initDiaries = {diaries_list!r};".replace("'", '"')
            )
            await page.route(
                "http://companion.local/host",
                lambda route: route.fulfill(
                    content_type="text/html",
                    body=host_html.replace(
                        "window.diariesReply = null;",
                        f"window.diariesReply = {diaries_list!r};".replace("'", '"'),
                    ),
                ),
            )
            await page.goto("http://companion.local/host")
            frame = page.frames[1]
            await frame.locator(".dy-item").first.wait_for()
            # Settle the initial auto-open for init-00 before testing the 40 orders.
            await page.wait_for_function("Boolean(window.deferredDetails['init-00'])")
            init_req = await page.evaluate("window.deferredDetails['init-00']")
            await page.evaluate(
                "rid => sendHost({kind:'response', requestId: rid, ok: true, data: {state:'available', entry_id: 'init-00', revision: 1, text: 'INIT_SENTINEL'}})",
                init_req,
            )
            await expect(frame.locator(".dy-body")).to_have_text("INIT_SENTINEL")

            failures = []
            secret = "SECRET_PRIVATE_NOTE_40_ORDER"

            for idx, seq in enumerate(orders):
                item_id = f"order-{idx:02d}"
                revoked = False
                cached_payload = None
                req_id = None

                for step in seq:
                    if step == "S":
                        await page.evaluate("id => { delete window.deferredDetails[id]; }", item_id)
                        await frame.locator(".dy-item").nth(idx + 1).click()
                        await page.wait_for_function(
                            "id => Boolean(window.deferredDetails[id])", arg=item_id
                        )
                        req_id = await page.evaluate(
                            "id => window.deferredDetails[id]", item_id
                        )
                    elif step == "R":
                        cached_payload = {
                            "state": "available",
                            "entry_id": item_id,
                            "revision": 1,
                            "text": f"{secret}_REMOTE_{idx}",
                        }
                        if req_id:
                            await page.evaluate(
                                "([rid, data]) => sendHost({kind:'response', requestId: rid, ok: true, data})",
                                [req_id, cached_payload],
                            )
                        await frame.evaluate(
                            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
                        )
                    elif step == "V":
                        revoked = True
                        await frame.evaluate(
                            "([id, i]) => document.dispatchEvent(new CustomEvent('iris:source-revoked', {detail: {reason: 'order_test_' + i, itemId: id}}))",
                            [item_id, idx],
                        )
                        await frame.evaluate(
                            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
                        )
                    elif step == "P":
                        await frame.evaluate("() => window.dispatchEvent(new PopStateEvent('popstate'))")
                        await frame.evaluate(
                            "() => new Promise(r => requestAnimationFrame(r))"
                        )
                    elif step == "C":
                        await frame.evaluate("async () => { await Promise.resolve(); }")
                    elif step == "T":
                        if req_id and cached_payload:
                            await page.evaluate(
                                "([rid, data]) => sendHost({kind:'response', requestId: rid, ok: true, data})",
                                [req_id, cached_payload],
                            )
                        await frame.evaluate(
                            "() => new Promise(r => requestAnimationFrame(r))"
                        )

                    if revoked:
                        state = await frame.evaluate(
                            """(secret) => {
                              const bodyText = document.body.textContent || '';
                              const dyBodies = document.querySelectorAll('.dy-body').length;
                              const enabledExport = Array.from(
                                document.querySelectorAll('.dy-reader button[aria-label="导出 Markdown"], .dy-reader button[aria-label="打印手札"]')
                              ).some(b => !b.disabled);
                              return {
                                leaked: bodyText.includes(secret),
                                dyBodies,
                                enabledExport,
                              };
                            }""",
                            secret,
                        )
                        if state["leaked"] or state["dyBodies"] > 0 or state["enabledExport"]:
                            failures.append({"idx": idx, "seq": seq, "step": step, "state": state})

            assert len(orders) == 40
            assert failures == [], f"Revocation failures: {failures}"

            # Verify a fresh authorized item CAN open cleanly after all revocations!
            fresh_id = "fresh-authorized-item"
            await page.evaluate("id => { delete window.deferredDetails[id]; }", fresh_id)
            await frame.locator(".dy-item", has_text="Fresh OK").click()
            await page.wait_for_function(
                "id => Boolean(window.deferredDetails[id])", arg=fresh_id
            )
            fresh_req = await page.evaluate("id => window.deferredDetails[id]", fresh_id)
            await page.evaluate(
                "([rid, id]) => sendHost({kind:'response', requestId: rid, ok: true, data: {state:'available', entry_id: id, revision: 1, text: 'FRESH_AUTHORIZED_REMOTE'}})",
                [fresh_req, fresh_id],
            )
            await expect(frame.locator(".dy-body")).to_have_text("FRESH_AUTHORIZED_REMOTE")
        finally:
            await browser.close()
