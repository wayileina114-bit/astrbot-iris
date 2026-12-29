"""Exercise real plugin bridge identity changes while a QQ Space review is open."""

import pytest
from playwright.async_api import expect

from tests.iris_stage2.test_live_console import host as host
from tests.iris_stage2.test_live_console import open_console


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [360, 960])
async def test_patrol_receipt_and_late_draft_cannot_cross_an_account_change(
    host, width
):
    endpoint = "page/qzone/drafts"
    old = {
        "state": "available",
        "review_scope": "owner-a",
        "drafts": [
            {
                "draft_id": "shared",
                "revision": 1,
                "state": "pending",
                "content": "OLD-DRAFT",
            }
        ],
        "patrol_receipts": [
            {
                "operation": "reply",
                "manual": False,
                "status": "partial_success",
                "confirmed": 2,
                "failed": 0,
                "unknown": 0,
                "skipped_unresolved": 1,
                "finished_at": 1700000000,
            }
        ],
    }
    await host.set_viewport_size({"width": width, "height": 830})
    f = await open_console(host, "qzone-review", {endpoint: old})
    panel = f.locator(".qz-layout")
    editor = f.locator(".qz-card textarea").first
    refresh_btn = f.get_by_role("button", name="刷新空间草稿与最近活动")
    await expect(editor).to_have_value("OLD-DRAFT")
    await editor.fill("LOCAL-OLD")
    await expect(panel).to_contain_text("确认 2 项操作")
    await expect(panel).to_contain_text("旧未决 1 项")
    await expect(f.locator(".qz-activity .qz-badge").first).to_have_text("有待核对项")
    assert await f.evaluate("document.documentElement.scrollWidth<=innerWidth")

    await host.evaluate("p=>hold=[p]", endpoint)
    await refresh_btn.click()
    await host.wait_for_function("pending.length===1")
    await host.evaluate("""() => {
       hold=[];
       replies['page/qzone/drafts']={state:'available',review_scope:'owner-b',
         drafts:[{draft_id:'shared',revision:1,state:'pending',content:'NEW-DRAFT'}]};
       send({kind:'context',context:{username:'b',isDark:true}});
    }""")
    await expect(editor).to_have_value("NEW-DRAFT")
    await host.evaluate("x=>answer(pending[0].requestId,x)", old)
    await f.evaluate(
        "()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)))"
    )
    await expect(editor).to_have_value("NEW-DRAFT")
    await expect(panel).not_to_contain_text("旧未决 1 项")
    assert not await f.evaluate(
        "[...document.querySelectorAll('.qz-card textarea')].some(n=>n.value.includes('OLD'))"
    )

    # A real scope transition can also happen without changing the dashboard login.
    await editor.fill("LOCAL-B")
    await host.evaluate("""() => {
       replies['page/qzone/drafts'].review_scope='owner-c';
       replies['page/qzone/drafts'].drafts[0].content='THIRD';
    }""")
    await refresh_btn.click()
    await expect(editor).to_have_value("THIRD")
    await expect(f.locator(".qz-activity .qz-badge").first).to_have_text("暂无记录")

    await host.evaluate("() => {replies['page/qzone/drafts'].patrol_receipts=null;}")
    await refresh_btn.click()
    await expect(panel).to_contain_text("账本暂不可读，不影响草稿审校")
    await expect(editor).to_have_value("THIRD")
