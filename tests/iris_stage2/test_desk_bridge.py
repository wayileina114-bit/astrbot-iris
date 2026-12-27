"""Exercise the shipped bridge with the compiled Vue desk bundle and service responses."""

import base64
from urllib.parse import unquote, urlsplit

import pytest
from playwright.async_api import async_playwright

from tests.iris_stage2._harness import CORE_ROOT
from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api
from tests.iris_stage2.test_drawer_browser import _enumerate_40_orders

VIEWS_ROOT = CORE_ROOT / "data/plugins/astrbot_plugin_cat_companion/views"
BRIDGE_JS = CORE_ROOT / "astrbot/dashboard/plugin_page_bridge.js"
HOST_HTML = """<!doctype html><meta charset="utf-8">
<style>html,body,iframe{border:none;margin:0;width:100%;height:100%;display:block}</style>
<script>
const channel = "astrbot-plugin-page";
window.requests = [];
window.pending = [];
window.hold = ["page/desk/state", "page/desk/media"];
window.replies = {
  "page/status": {state: "active", records: {}},
  "page/desk/state": {ok: true, items: []}
};
window.send = data => document.querySelector("iframe").contentWindow.postMessage(
  {channel, ...data}, location.origin
);
window.answer = (id, data) => send({kind: "response", requestId: id, ok: !!data, data});
window.addEventListener("message", ({data: q}) => {
  if (q?.channel !== channel) return;
  if (q.kind === "ready") {
    send({kind: "context", context: {username: "owner", isDark: false}});
    return;
  }
  if (q.kind !== "request") return;
  requests.push(q);
  if (hold.includes(q.endpoint)) {
    pending.push(q);
  } else {
    answer(q.requestId, replies[q.endpoint]);
  }
});
</script>
<iframe width="960" height="820" src="/companion/index.html#shared-desk"></iframe>
"""


async def _serve_compiled_host(route, denied: list[str]) -> None:
    """Serve the isolated host HTML, real bridge SDK, and compiled companion views."""
    url = urlsplit(route.request.url)
    if url.scheme == "http" and url.netloc == "companion.local":
        if url.path == "/host":
            await route.fulfill(status=200, content_type="text/html", body=HOST_HTML)
            return
        if url.path == "/api/plugin/page/bridge-sdk.js":
            await route.fulfill(path=BRIDGE_JS)
            return
        target = (VIEWS_ROOT / unquote(url.path.lstrip("/"))).resolve()
        if target.is_relative_to(VIEWS_ROOT) and target.is_file():
            if target.name == "index.html":
                await route.fulfill(
                    status=200,
                    content_type="text/html",
                    body=target.read_text(encoding="utf-8"),
                )
            else:
                await route.fulfill(path=target)
            return
    denied.append(route.request.url[:80])
    await route.abort()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["auth_changed", "session_reset", "source_revoked"])
async def test_parent_revocation_invalidates_desk_and_late_get(
    tmp_path, monkeypatch, reason
):
    """Verify real bridge revocation clears the compiled desk and blocks stale responses."""
    api, soul = make_real_page_api(tmp_path, monkeypatch)
    secret = "DESK_PENDING_PRIVATE"
    errors: list[str] = []
    denied: list[str] = []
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
                page = await browser.new_page(viewport={"width": 960, "height": 820})
                page.set_default_timeout(4500)
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.on(
                    "console",
                    lambda m: errors.append(m.text) if m.type == "error" else None,
                )
                await page.context.route(
                    "**/*", lambda route: _serve_compiled_host(route, denied)
                )
                await page.goto("http://companion.local/host")
                frame = page.frames[1]
                await page.wait_for_function(
                    "() => pending.some(r => r.endpoint === 'page/desk/state')"
                )
                await page.evaluate(
                    """state => {
                        replies['page/desk/state'] = state;
                        const idx = pending.findIndex(r => r.endpoint === 'page/desk/state');
                        const first = pending.splice(idx, 1)[0];
                        answer(first.requestId, state);
                    }""",
                    state,
                )
                await frame.locator(f'.dk-card[data-item-id="{item_id}"]').wait_for()
                assert secret in (await frame.locator("body").text_content() or "")
                # Open the reader modal and queue two overlapping refreshes so late responses arrive after revocation.
                await frame.locator(
                    f'.dk-card[data-item-id="{item_id}"] .dk-read-btn'
                ).click()
                await frame.locator(".dk-modal").wait_for()
                await frame.locator(".dk-modal-head button").click()
                await frame.locator(".dk-modal").wait_for(state="detached")
                await frame.locator('.nso-tool-btn[aria-label="刷新"]').click()
                await page.wait_for_function(
                    "() => pending.filter(r => r.endpoint === 'page/desk/state').length === 1"
                )
                await frame.locator('.nso-tool-btn[aria-label="刷新"]').click()
                await page.wait_for_function(
                    "() => pending.filter(r => r.endpoint === 'page/desk/state').length === 2"
                )
                await frame.locator(
                    f'.dk-card[data-item-id="{item_id}"] .dk-read-btn'
                ).click()
                await frame.locator(".dk-modal").wait_for()
                if reason == "source_revoked":
                    code, _ = await call_real_page(
                        api.page_desk_item_action,
                        body={"action": "dismiss", "id": item_id},
                    )
                    assert code == 200
                    detail_code, _ = await call_real_page(
                        api.page_experience_detail, query={"item_id": item_id}
                    )
                    assert detail_code in (403, 404)
                await page.evaluate(
                    """([kind, itemId, staleState]) => {
                        const stale = pending.splice(0, pending.length);
                        send({kind, itemId});
                        for (const req of stale) {
                            send({kind: 'response', requestId: req.requestId, ok: true, data: staleState});
                        }
                    }""",
                    [reason, item_id, state],
                )
                await frame.evaluate(
                    "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r())))"
                )
                assert errors == []
                assert denied == []
                assert secret not in (await frame.locator("body").text_content() or "")
                assert await frame.locator("[data-item-id]").count() == 0
                assert await frame.locator(".dk-modal").count() == 0
                assert await frame.locator('img[src^="data:image"]').count() == 0
                # Positive control: a fresh legal note loads cleanly after revocation recovery.
                legal_marker = "LEGAL_NOTE_AFTER_REVOCATION"
                legal_api = api
                legal_soul = None
                if reason != "source_revoked":
                    account_b = tmp_path / "account_b"
                    account_b.mkdir()
                    legal_api, legal_soul = make_real_page_api(account_b, monkeypatch)
                try:
                    lcode, lsaved = await call_real_page(
                        legal_api.page_desk_drop,
                        body={"kind": "note", "text": legal_marker},
                    )
                    assert lcode == 201
                    legal_id = lsaved["item"]["id"]
                    _, legal_state = await call_real_page(legal_api.page_desk_state)
                finally:
                    if legal_soul is not None:
                        await legal_soul.close()
                if reason == "session_reset":
                    await page.evaluate(
                        """() => {
                            send({kind: 'auth_changed', reason: 'context_identity_changed'});
                        }"""
                    )
                await page.wait_for_function(
                    "() => pending.some(r => r.endpoint === 'page/desk/state')"
                )
                await page.evaluate(
                    """s => {
                        const latest = pending.filter(r => r.endpoint === 'page/desk/state').pop();
                        pending.length = 0;
                        answer(latest.requestId, s);
                    }""",
                    legal_state,
                )
                await frame.locator(f'.dk-card[data-item-id="{legal_id}"]').wait_for()
                assert legal_marker in (await frame.locator("body").text_content() or "")
                assert secret not in (await frame.locator("body").text_content() or "")
                assert errors == []
            finally:
                await browser.close()
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_ui_dismiss_dispatches_source_revoked(tmp_path, monkeypatch):
    """Verify dismissing a card in SharedDeskView notifies the host shell via iris:source-revoked."""
    api, soul = make_real_page_api(tmp_path, monkeypatch)
    errors: list[str] = []
    denied: list[str] = []
    try:
        _, saved = await call_real_page(
            api.page_desk_drop, body={"kind": "note", "text": "TO_DISMISS_CARD"}
        )
        item_id = saved["item"]["id"]
        _, state = await call_real_page(api.page_desk_state)

        async def handle_action(body):
            code, data = await call_real_page(api.page_desk_item_action, body=body)
            return {"ok": code == 200, "status": code, "data": data}

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(viewport={"width": 960, "height": 820})
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                await page.expose_function("pyItemAction", handle_action)
                await page.context.route(
                    "**/*", lambda route: _serve_compiled_host(route, denied)
                )
                await page.goto("http://companion.local/host")
                frame = page.frames[1]
                await page.wait_for_function(
                    "() => pending.some(r => r.endpoint === 'page/desk/state')"
                )
                await page.evaluate(
                    """state => {
                        replies['page/desk/state'] = state;
                        const idx = pending.findIndex(r => r.endpoint === 'page/desk/state');
                        const first = pending.splice(idx, 1)[0];
                        answer(first.requestId, state);
                        window.addEventListener('message', ({data: q}) => {
                            if (q?.channel === 'astrbot-plugin-page' && q.kind === 'request' && q.endpoint === 'page/desk/item_action') {
                                window.pyItemAction(q.body).then(res => {
                                    send({kind: 'response', requestId: q.requestId, ...res});
                                });
                            }
                        });
                    }""",
                    state,
                )
                await frame.evaluate(
                    """() => {
                        window.revokedEvents = [];
                        document.addEventListener('iris:source-revoked', e => {
                            window.revokedEvents.push(e.detail || {});
                        });
                    }"""
                )
                await frame.locator(f'.dk-card[data-item-id="{item_id}"]').wait_for()
                await page.evaluate(
                    """() => {
                        hold.length = 0;
                        hold.push('page/desk/item_action');
                        replies['page/desk/state'] = {ok: true, items: []};
                        pending.length = 0;
                    }"""
                )
                await frame.locator(
                    f'.dk-card[data-item-id="{item_id}"] button[aria-label="撤回卡片"]'
                ).click()
                await frame.get_by_role("button", name="确认撤回").click()
                await frame.wait_for_function("() => window.revokedEvents.length === 1")
                detail = await frame.evaluate("() => window.revokedEvents[0]")
                assert detail == {
                    "reason": "desk_item_dismissed",
                    "itemId": item_id,
                }
                assert await frame.locator(f'[data-item-id="{item_id}"]').count() == 0
                assert "TO_DISMISS_CARD" not in (
                    await frame.locator("body").text_content() or ""
                )
                assert errors == []
                assert denied == []
            finally:
                await browser.close()
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_withdrawal_at_bridge_in_all_40_orders(tmp_path, monkeypatch):
    """Replay independent media and duplicate desk state completions through the real bridge."""
    api, soul = make_real_page_api(tmp_path, monkeypatch)
    # A single local PNG pixel. Each round creates an independent item and request IDs.
    pixel = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    assert base64.b64decode(pixel).startswith(b"\x89PNG")
    errors: list[str] = []
    denied: list[str] = []
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                page = await browser.new_page(viewport={"width": 960, "height": 820})
                page.set_default_timeout(4500)
                page.on("pageerror", lambda ex: errors.append(str(ex)))
                page.on(
                    "console",
                    lambda m: errors.append(m.text) if m.type == "error" else None,
                )
                await page.context.route(
                    "**/*", lambda route: _serve_compiled_host(route, denied)
                )
                await page.goto("http://companion.local/host")
                frame = page.frames[1]
                await page.wait_for_function(
                    "() => pending.some(r => r.endpoint === 'page/desk/state')"
                )
                await page.evaluate(
                    """() => {
                        const init = pending.splice(0, pending.length);
                        for (const req of init) {
                            if (req.endpoint === 'page/desk/state') {
                                answer(req.requestId, {ok: true, items: []});
                            }
                        }
                    }"""
                )
                await frame.evaluate(
                    """() => {
                        window.failures = [];
                        window.revoked = false;
                        document.addEventListener("iris:source-revoked", () => {
                            window.revoked = true;
                        });
                        const check = () => {
                            if (!window.revoked) return;
                            const modal = document.querySelector('.dk-modal');
                            const activeBtns = modal
                                ? [...modal.querySelectorAll('button')].filter(b => !b.hidden && !b.disabled)
                                : [];
                            if (
                                (document.body.textContent || '').includes('PRIVATE_PHOTO_') ||
                                document.querySelector('[data-item-id], img[src^="data:image"], .dk-modal-img') ||
                                activeBtns.length > 0
                            ) {
                                window.failures.push(window.order);
                            }
                        };
                        new MutationObserver(check).observe(document.body, {
                            childList: true,
                            subtree: true,
                            attributes: true,
                        });
                        const tick = () => {
                            check();
                            requestAnimationFrame(tick);
                        };
                        tick();
                    }"""
                )
                for index, order in enumerate(_enumerate_40_orders()):
                    marker = f"PRIVATE_PHOTO_{index}"
                    code, saved = await call_real_page(
                        api.page_desk_drop,
                        body={"kind": "photo", "title": marker, "data_base64": pixel},
                    )
                    assert code == 201
                    key = saved["item"]["id"]
                    _, state = await call_real_page(api.page_desk_state)
                    await frame.evaluate(
                        "order => { window.order = order; window.revoked = false; }",
                        order,
                    )
                    await page.evaluate("() => { pending.length = 0; }")
                    await frame.locator('.nso-tool-btn[aria-label="刷新"]').click()
                    await page.wait_for_function(
                        "() => pending.some(r => r.endpoint === 'page/desk/state')"
                    )
                    await page.evaluate(
                        """state => {
                            const req = pending.splice(pending.findIndex(r => r.endpoint === 'page/desk/state'), 1)[0];
                            answer(req.requestId, state);
                        }""",
                        state,
                    )
                    card = frame.locator(f'.dk-card[data-item-id="{key}"]')
                    await card.wait_for()
                    await card.scroll_into_view_if_needed()
                    await page.wait_for_function(
                        "() => pending.some(r => r.endpoint === 'page/desk/media')"
                    )
                    # Queue two distinct in-flight page/desk/state requests (T then R) before opening modal.
                    await frame.locator('.nso-tool-btn[aria-label="刷新"]').click()
                    await page.wait_for_function(
                        "() => pending.filter(r => r.endpoint === 'page/desk/state').length === 1"
                    )
                    await frame.locator('.nso-tool-btn[aria-label="刷新"]').click()
                    await page.wait_for_function(
                        "() => pending.filter(r => r.endpoint === 'page/desk/state').length === 2"
                    )
                    await card.locator(".dk-read-btn").click()
                    await frame.locator(".dk-modal").wait_for()
                    pending_reqs = await page.evaluate("() => pending.slice()")
                    state_reqs = [
                        r for r in pending_reqs if r["endpoint"] == "page/desk/state"
                    ]
                    media_reqs = [
                        r for r in pending_reqs if r["endpoint"] == "page/desk/media"
                    ]
                    assert len(state_reqs) >= 2 and len(media_reqs) >= 1
                    t_req, r_req = state_reqs[0], state_reqs[-1]
                    assert r_req["requestId"] != t_req["requestId"]
                    media_replies = []
                    for m_req in media_reqs:
                        m_status, m_data = await call_real_page(
                            api.page_desk_media, query=m_req["params"]
                        )
                        assert m_status == 200
                        media_replies.append(
                            {
                                "kind": "response",
                                "ok": True,
                                "requestId": m_req["requestId"],
                                "data": m_data,
                            }
                        )
                    replies = {
                        "R": {
                            "kind": "response",
                            "ok": True,
                            "requestId": r_req["requestId"],
                            "data": state,
                        },
                        "T": {
                            "kind": "response",
                            "ok": True,
                            "requestId": t_req["requestId"],
                            "data": state,
                        },
                    }
                    await page.evaluate("() => { pending.length = 0; }")
                    for step in order[1:]:
                        if step == "V":
                            code, _ = await call_real_page(
                                api.page_desk_item_action,
                                body={"id": key, "action": "dismiss"},
                            )
                            assert code == 200
                            await page.evaluate(
                                "id => send({kind: 'source_revoked', itemId: id})", key
                            )
                            await frame.wait_for_function("() => window.revoked")
                        elif step == "P":
                            await frame.evaluate(
                                """() => {
                                    window.dispatchEvent(new PopStateEvent('popstate'));
                                }"""
                            )
                        elif step == "C":
                            await page.evaluate(
                                "list => { for (const reply of list) send(reply); }",
                                media_replies,
                            )
                        else:
                            await page.evaluate("reply => send(reply)", replies[step])
                        await frame.evaluate(
                            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r())))"
                        )
                    failure = await frame.evaluate(
                        """() => ({
                            frames: window.failures.length,
                            markers: [...document.querySelectorAll("body *")]
                                .filter(el => !el.childElementCount && (el.textContent || '').includes("PRIVATE_PHOTO_"))
                                .map(el => el.className),
                            items: document.querySelectorAll('[data-item-id], img[src^="data:image"], .dk-modal-img').length,
                        })"""
                    )
                    assert not failure["frames"], (order, failure)
                    assert not errors
                    assert not denied
                # Positive control: after all 40 revocation orderings, a new legal photo loads cleanly.
                legal_code, legal_saved = await call_real_page(
                    api.page_desk_drop,
                    body={
                        "kind": "photo",
                        "title": "LEGAL_NEW_PHOTO_AFTER_40",
                        "data_base64": pixel,
                    },
                )
                assert legal_code == 201
                legal_id = legal_saved["item"]["id"]
                _, legal_state = await call_real_page(api.page_desk_state)
                await frame.evaluate("() => { window.revoked = false; }")
                await page.wait_for_function(
                    "() => pending.some(r => r.endpoint === 'page/desk/state')"
                )
                await page.evaluate(
                    """state => {
                        const latest = pending.filter(r => r.endpoint === 'page/desk/state').pop();
                        pending.length = 0;
                        answer(latest.requestId, state);
                    }""",
                    legal_state,
                )
                legal_card = frame.locator(f'.dk-card[data-item-id="{legal_id}"]')
                await legal_card.wait_for()
                assert "LEGAL_NEW_PHOTO_AFTER_40" in (
                    await legal_card.text_content() or ""
                )
                await legal_card.scroll_into_view_if_needed()
                await page.wait_for_function(
                    "() => pending.some(r => r.endpoint === 'page/desk/media')"
                )
                media_req = await page.evaluate(
                    "() => pending.filter(r => r.endpoint === 'page/desk/media').pop()"
                )
                m_st, m_data = await call_real_page(
                    api.page_desk_media, query=media_req["params"]
                )
                assert m_st == 200
                await page.evaluate(
                    "reply => send(reply)",
                    {
                        "kind": "response",
                        "ok": True,
                        "requestId": media_req["requestId"],
                        "data": m_data,
                    },
                )
                await frame.locator(
                    f'.dk-card[data-item-id="{legal_id}"] img[src^="data:image"]'
                ).wait_for()
                assert not errors
                assert not denied
            finally:
                await browser.close()
    finally:
        await soul.close()
