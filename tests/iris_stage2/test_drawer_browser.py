"""R1 / D01 + D02 + D04 (#07, #62, #97): Real headless Chromium browser tests against real
`iris-handbook.js` + real `CompanionPageApi.page_experience_detail` + real 40-order async revocation."""

from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from tests.iris_stage2._harness import CORE_ROOT
from tests.iris_stage2.test_detail_contract import call_real_page, make_real_page_api

HANDBOOK_JS = (
    CORE_ROOT
    / "data/plugins/astrbot_plugin_cat_companion/views/companion/iris-handbook.js"
)
BRIDGE_JS = CORE_ROOT / "astrbot/dashboard/plugin_page_bridge.js"


def _enumerate_40_orders() -> list[tuple[str, ...]]:
    """Enumerate all 40 valid permutations of {S, R, V, P, C, T} with S first and R before P and T."""
    orders = []
    for perm in itertools.permutations(("R", "V", "P", "C", "T")):
        seq = ("S", *perm)
        if seq.index("R") < seq.index("P") and seq.index("R") < seq.index("T"):
            orders.append(seq)
    assert len(orders) == 40
    assert sum(1 for seq in orders if seq.index("R") < seq.index("V") < seq.index("P")) == 15
    return orders


@pytest.mark.asyncio
async def test_remote_change_visible_and_not_local_guess(tmp_path: Path, monkeypatch):
    """D01 + D02 + D04: Real browser click -> real CompanionPageApi -> real DOM + copy + 403 revocation."""
    page_api, soul = make_real_page_api(tmp_path, monkeypatch)
    exp_key = "exp-browser-d02"
    try:
        # 1. Seed n1 (V1) and remote update n1_v2 (B) under same experience_key, plus unrelated n2 (C)
        st1, r1 = await call_real_page(
            page_api.page_desk_drop,
            body={"kind": "note", "title": "Sketch", "text": "PREVIEW_A_LOCAL", "experience_key": exp_key},
        )
        assert st1 in (200, 201)
        n1_id = r1["item"]["id"]

        st2, r2 = await call_real_page(
            page_api.page_desk_drop,
            body={"kind": "note", "title": "Sketch V2", "text": "REMOTE_B_AUTHORITATIVE", "experience_key": exp_key},
        )
        assert st2 in (200, 201)

        st3, r3 = await call_real_page(
            page_api.page_desk_drop,
            body={"kind": "note", "title": "Other Secret", "text": "UNRELATED_C_MARKER"},
        )
        assert st3 in (200, 201)
        n2_id = r3["item"]["id"]

        captured_calls: list[dict] = []

        async def _py_bridge_get(endpoint: str, params: dict):
            captured_calls.append({"endpoint": endpoint, "params": dict(params or {})})
            if endpoint == "page/experience/detail":
                status, data = await call_real_page(
                    page_api.page_experience_detail,
                    query={k: str(v) for k, v in (params or {}).items() if v is not None},
                )
                return {"status": status, "data": data}
            return {"status": 404, "data": {"ok": False, "error": "not_found"}}

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            context = await browser.new_context(viewport={"width": 1280, "height": 800})
            page = await context.new_page()
            await page.expose_function("__pyBridgeGet", _py_bridge_get)

            html = f"""<!doctype html>
<html><body>
  <div id="workspace-content" tabindex="-1"></div>
  <section id="shared-desk" data-screen="shared-desk">
    <div class="desk-stage">
      <article class="desk-polaroid" data-item-id="{n1_id}" data-kind="note">
        <h4>Sketch</h4>
        <p class="desk-card-copy">PREVIEW_A_LOCAL</p>
        <div class="desk-card-actions"></div>
      </article>
      <article class="desk-polaroid" data-item-id="{n2_id}" data-kind="note">
        <h4>Other Secret</h4>
        <p class="desk-card-copy">UNRELATED_C_MARKER</p>
        <div class="desk-card-actions"></div>
      </article>
    </div>
  </section>
  <script>
    window.AstrBotPluginView = {{
      async apiGet(endpoint, params) {{
        const res = await window.__pyBridgeGet(endpoint, params || {{}});
        if (res.status >= 400) {{
          const err = new Error((res.data && res.data.error) || ("HTTP " + res.status));
          err.status = res.status;
          err.data = res.data;
          throw err;
        }}
        return res.data;
      }}
    }};
  </script>
</body></html>"""
            await page.set_content(html)
            await page.evaluate("() => { window.location.hash = '#shared-desk'; }")
            await page.add_script_tag(path=str(HANDBOOK_JS), type="module")
            await page.wait_for_timeout(120)

            # A. Open by experience_key to observe remote B replacing stale local A
            await page.evaluate(
                """([expKey, n1Id]) => {
                  document.dispatchEvent(new CustomEvent("iris:open-detail", {
                    detail: {
                      sourceKind: "desk",
                      id: n1Id,
                      experienceKey: expKey,
                      title: "Sketch",
                      thenText: "PREVIEW_A_LOCAL"
                    }
                  }));
                }""",
                [exp_key, n1_id],
            )
            await page.wait_for_selector("#iris-detail-drawer:not([hidden])")
            await page.wait_for_function(
                "() => document.querySelector('#iris-detail-drawer .iris-drawer-status')?.dataset?.tone === 'ok'"
            )
            body_text = await page.locator("#iris-detail-drawer").inner_text()
            assert "REMOTE_B_AUTHORITATIVE" in body_text
            assert "UNRELATED_C_MARKER" not in body_text
            assert "已同步真实版本与后续演进记录" in body_text
            assert captured_calls[-1]["params"].get("item_id") == n1_id
            assert captured_calls[-1]["params"].get("experience_key") == exp_key

            # B. Click actual trigger button on n1 card (single item_id, no follow-up -> honest "暂无后续")
            await page.evaluate("() => document.querySelector('#iris-detail-drawer button[aria-label=\"关闭详情抽屉\"]').click()")
            await page.locator(f'.desk-polaroid[data-item-id="{n1_id}"] .v2-detail-trigger').click()
            await page.wait_for_function(
                "() => document.querySelector('#iris-detail-drawer .iris-drawer-status')?.dataset?.tone === 'ok'"
            )
            single_text = await page.locator("#iris-detail-drawer").inner_text()
            assert "PREVIEW_A_LOCAL" in single_text
            assert "UNRELATED_C_MARKER" not in single_text
            assert "已核对，暂无后续演进" in single_text
            assert captured_calls[-1]["params"].get("item_id") == n1_id

            # C. Non-existent ID MUST NOT display false green sync success
            await page.evaluate(
                """() => {
                  document.dispatchEvent(new CustomEvent("iris:open-detail", {
                    detail: { sourceKind: "desk", id: "missing-id-999", title: "Missing", thenText: "LOCAL_ONLY" }
                  }));
                }"""
            )
            await page.wait_for_function(
                "() => document.querySelector('#iris-detail-drawer .iris-drawer-status')?.dataset?.tone === 'muted'"
            )
            miss_text = await page.locator("#iris-detail-drawer").inner_text()
            assert "远端未找到匹配溯源记录" in miss_text
            assert "已同步真实版本" not in miss_text

            # D. Dismiss n1 on real backend -> Bridge rejects with 403 revoked -> Drawer purges history & copy!
            st_dis, _ = await call_real_page(
                page_api.page_desk_item_action,
                body={"id": n1_id, "action": "dismiss"},
            )
            assert st_dis == 200
            await page.evaluate(
                """(n1Id) => {
                  document.dispatchEvent(new CustomEvent("iris:open-detail", {
                    detail: { sourceKind: "desk", id: n1Id, title: "Sketch", thenText: "PREVIEW_A_LOCAL" }
                  }));
                }""",
                n1_id,
            )
            await page.wait_for_function(
                "() => document.querySelector('#iris-detail-drawer .iris-drawer-status')?.dataset?.tone === 'error'"
            )
            revoked_state = await page.evaluate(
                """() => {
                  const root = document.getElementById("iris-detail-drawer");
                  const copyBtn = root.querySelector(".iris-drawer-foot button");
                  const backBtn = root.querySelector("button[aria-label='返回上一条溯源记录']");
                  return {
                    text: root.innerText,
                    copyHidden: copyBtn.hidden,
                    copyDisabled: copyBtn.disabled,
                    backHidden: backBtn.hidden,
                  };
                }"""
            )
            assert "PREVIEW_A_LOCAL" not in revoked_state["text"]
            assert "已被撤回" in revoked_state["text"]
            assert revoked_state["copyHidden"] is True
            assert revoked_state["copyDisabled"] is True
            assert revoked_state["backHidden"] is True

            await browser.close()
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_revoke_real_dispatch_and_late_render_40_orders():
    """D04 + #97 + #07 + #62: All 40 async orderings of {S, R, V, P, C, T} inside real Chromium
    against real `iris-handbook.js` IrisDetailDrawer — zero post-revocation resurrection."""
    orders = _enumerate_40_orders()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        context = await browser.new_context(viewport={"width": 1024, "height": 768})
        page = await context.new_page()
        await page.set_content(
            """<!doctype html>
<html><body>
  <div id="workspace-content" tabindex="-1"></div>
  <script>
    window.__deferred = {};
    window.AstrBotPluginView = {
      apiGet(endpoint, params) {
        return new Promise((resolve, reject) => {
          window.__deferred[params.item_id || "default"] = { resolve, reject };
        });
      }
    };
  </script>
</body></html>"""
        )
        await page.add_script_tag(path=str(HANDBOOK_JS), type="module")
        await page.wait_for_timeout(80)

        results = await page.evaluate(
            """async (orders) => {
              const failures = [];
              const SECRET = "SECRET_PRIVATE_NOTE_40_ORDER";
              const tick = () => new Promise((r) => setTimeout(r, 0));

              for (let idx = 0; idx < orders.length; idx++) {
                const seq = orders[idx];
                const itemId = "item-order-" + idx;
                let revoked = false;
                let cachedPayload = null;
                let dupPayload = null;

                // Prime a prior history entry before starting S so we prove history is wiped on V!
                document.dispatchEvent(new CustomEvent("iris:open-detail", {
                  detail: { sourceKind: "desk", id: "prior-" + idx, title: "Prior", thenText: SECRET + "_PRIOR" }
                }));
                await tick();

                for (const step of seq) {
                  if (step === "S") {
                    document.dispatchEvent(new CustomEvent("iris:open-detail", {
                      detail: { sourceKind: "desk", id: itemId, title: "Target", thenText: SECRET }
                    }));
                    await tick();
                  } else if (step === "R") {
                    const def = window.__deferred[itemId];
                    const payload = {
                      ok: true,
                      match_state: "matched",
                      versions: [{ id: itemId, kind: "note", text: SECRET + "_REMOTE", version: "v2", badges: {} }],
                      timeline: { origin: { ref_id: itemId, text: SECRET + "_REMOTE", timestamp: 1797426000 }, changes: [], current_state: { delivery_state: "seen" } },
                      detail: { state: "matched", then: { text: SECRET + "_REMOTE" }, now: null, version: "v2", status: "seen", provenance: "desk_hub" },
                      state_meta: { status: "live", source: "desk_hub", observed_at: "2026-12-16T14:00:00Z" }
                    };
                    cachedPayload = payload;
                    dupPayload = payload;
                    if (def) def.resolve(payload);
                    await tick();
                  } else if (step === "V") {
                    revoked = true;
                    document.dispatchEvent(new CustomEvent("iris:source-revoked", {
                      detail: { reason: "order_test_" + idx, itemId }
                    }));
                    await tick();
                  } else if (step === "P") {
                    // Attempt browser back / popstate or back button click to resurrect
                    const backBtn = document.querySelector("#iris-detail-drawer button[aria-label='返回上一条溯源记录']");
                    if (backBtn && !backBtn.hidden) backBtn.click();
                    window.dispatchEvent(new PopStateEvent("popstate"));
                    await tick();
                  } else if (step === "C") {
                    // Stale cache / late image decode microtask trying to settle after V
                    await Promise.resolve(cachedPayload);
                    await tick();
                  } else if (step === "T") {
                    // Duplicate completion on old deferred
                    const def = window.__deferred[itemId];
                    if (def && dupPayload) def.resolve(dupPayload);
                    await tick();
                  }

                  if (revoked) {
                    const root = document.getElementById("iris-detail-drawer");
                    const text = root ? root.innerText : "";
                    const copyBtn = root ? root.querySelector(".iris-drawer-foot button") : null;
                    const backBtn = root ? root.querySelector("button[aria-label='返回上一条溯源记录']") : null;
                    if (text.includes(SECRET)) {
                      failures.push({ idx, seq, step, err: "secret_resurrected_in_dom" });
                    }
                    if (copyBtn && (!copyBtn.hidden || !copyBtn.disabled)) {
                      failures.push({ idx, seq, step, err: "copy_still_enabled_after_revoke" });
                    }
                    if (backBtn && !backBtn.hidden) {
                      failures.push({ idx, seq, step, err: "history_back_still_visible_after_revoke" });
                    }
                  }
                }
              }

              // Finally verify a fresh authorized item CAN open cleanly after revocation!
              const freshId = "fresh-authorized-item";
              document.dispatchEvent(new CustomEvent("iris:open-detail", {
                detail: { sourceKind: "desk", id: freshId, title: "Fresh OK", thenText: "FRESH_AUTHORIZED_CONTENT" }
              }));
              await tick();
              const freshDef = window.__deferred[freshId];
              if (freshDef) {
                freshDef.resolve({
                  ok: true,
                  match_state: "matched",
                  versions: [{ id: freshId, kind: "note", text: "FRESH_AUTHORIZED_REMOTE", version: "v1", badges: {} }],
                  timeline: { origin: { ref_id: freshId, text: "FRESH_AUTHORIZED_REMOTE", timestamp: 1797426000 }, changes: [], current_state: { delivery_state: "seen" } },
                  detail: { state: "matched", then: { text: "FRESH_AUTHORIZED_REMOTE" }, now: null, version: "v1", status: "seen", provenance: "desk_hub" },
                  state_meta: { status: "live", source: "desk_hub", observed_at: "2026-12-16T14:00:00Z" }
                });
              }
              await tick();
              const freshText = document.getElementById("iris-detail-drawer").innerText;
              return { total: orders.length, failures, freshOk: freshText.includes("FRESH_AUTHORIZED_REMOTE") };
            }""",
            [list(seq) for seq in orders],
        )
        assert results["total"] == 40
        assert results["failures"] == [], f"Revocation failures: {results['failures']}"
        assert results["freshOk"] is True
        await browser.close()
