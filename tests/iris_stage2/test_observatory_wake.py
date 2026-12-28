"""Browser contracts for the separate home projection and full desk."""

import pytest

from tests.iris_stage2.test_live_console import (  # noqa: F401
    DESK,
    go,
    host,
    open_console,
)

pytestmark = pytest.mark.asyncio


async def test_projection_separated_from_desk(host):  # noqa: F811
    frame = await open_console(
        host, "overview", {DESK: {"ok": True, "unread_inbox": 4}}
    )
    await frame.locator(".ps-inbox").wait_for()
    await frame.wait_for_function(
        "performance.getEntriesByName('companion.home.dom').length === 1"
    )
    await go(frame, "shared-desk")
    await host.wait_for_function(
        "calls.filter(q=>q.endpoint==='page/desk/state').length>=2"
    )
    params = await host.evaluate(
        "calls.filter(q=>q.endpoint==='page/desk/state').map(q=>q.params||{})"
    )
    assert params[0] == {"projection": "observatory", "origin": "companion_home"}
    assert not params[1]


async def test_pending_summary_reused_only_until_withdrawal(host):  # noqa: F811
    frame = await open_console(host, "overview", hold=[DESK])
    await host.wait_for_function("pending.length===1")
    await go(frame, "subconscious-mri")
    await go(frame, "overview")
    await host.wait_for_function(
        "calls.filter(q=>q.endpoint==='page/life/overview').length===2"
    )
    assert await host.evaluate("pending.length") == 1
    await frame.evaluate("""document.dispatchEvent(new CustomEvent('iris:source-revoked', {
        detail:{reason:'desk_scope_withdrawn'}}))""")
    await host.wait_for_function("pending.length===2")
    await host.evaluate("""() => {
      answer(pending.pop().requestId,{ok:true,unread_inbox:3});
      answer(pending.pop().requestId,{ok:true,unread_inbox:98});
    }""")
    await frame.locator(".ps-inbox").wait_for()
    assert (await frame.locator(".ps-inbox").inner_text()).strip().endswith("3")
    await go(frame, "subconscious-mri")
    await go(frame, "overview")
    await host.wait_for_function("pending.length===1")


async def test_health_follows_page_data(host):  # noqa: F811
    frame = await open_console(host, "overview", hold=[DESK])
    await host.wait_for_function("pending.length===1")
    health = "calls.filter(q=>q.endpoint==='page/status' && q.params?.projection==='health').length"
    assert await host.evaluate(health) == 0
    await host.evaluate("answer(pending.pop().requestId,{ok:true,unread_inbox:3})")
    await host.wait_for_function(health + "===1")
    assert await frame.locator(".ps-inbox").is_visible()
