"""Read-only projection regressions using temporary stores and the compiled bridge."""

import pytest
from sqlalchemy import text

from astrbot.core.db.po import ExternalSourceGrant, ExternalSourceHead
from tests.iris_stage2.test_live_console import host as host
from tests.iris_stage2.test_qq_turn import build_real_qq_runtime


@pytest.mark.asyncio
async def test_large_grant_set_resumes_after_first_without_truncating(
    tmp_path, monkeypatch
):
    db, src, *_ = await build_real_qq_runtime(tmp_path, monkeypatch)
    try:
        async with db.get_db() as session:
            for sid, size in [("a", 2102), ("b", 417), ("c", 3)]:
                session.add(
                    ExternalSourceHead(
                        scope="w", namespace="ns", source_id=sid, revision="r"
                    )
                )
                session.add_all(
                    [
                        ExternalSourceGrant(
                            scope="w",
                            namespace="ns",
                            source_id=sid,
                            persona_id="p",
                            origin_id=f"{i:05d}",
                            origin_revision="v",
                            granted_by="test",
                            source_revision="r",
                        )
                        for i in range(size)
                    ]
                )
            await session.commit()
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            src.share_source_validation_rows(session)
            ids = ["a", "b", "c"]
            await src._prefetch_external_grants(
                session,
                "w",
                "p",
                [("ns", sid, "r") for sid in ids],
                {("w", "ns", sid): ("r", "{}") for sid in ids},
            )
            assert len(src.source_validation_rows(session, "grant_prefix")) == 3
            for sid, size in zip(ids, [2102, 417, 3], strict=True):
                for _ in range(2):
                    assert [
                        g.origin_id
                        async for g in src._iter_external_grants(
                            session, "w", "ns", sid, "p", "r"
                        )
                    ] == [f"{i:05d}" for i in range(size)]
                assert not [
                    g
                    async for g in src._iter_external_grants(
                        session, "w", "ns", sid, "other", "r"
                    )
                ]
            await session.rollback()
            assert src.source_validation_rows(session, "grant_prefix") is None
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_pending_navigation_coalesces_until_refresh(host):
    await host.route(
        "**/api/plugin/page/bridge-sdk.js",
        lambda route: route.fulfill(path="astrbot/dashboard/plugin_page_bridge.js"),
    )
    await host.evaluate(
        """()=>{hold.push("page/mri/snapshot");const f=document.createElement("iframe");f.src="/companion/index.html";document.body.appendChild(f)}"""
    )
    await host.wait_for_function("calls.length>0")
    frame = host.frames[1]
    mri = frame.locator('.nso-nav button[title^="潜意识 MRI"]')
    await mri.click()
    await host.wait_for_function("pending.length===1")
    await frame.locator('.nso-nav button[title^="共享书桌"]').click()
    await host.wait_for_timeout(450)
    await mri.click()
    await host.wait_for_timeout(550)
    assert await host.evaluate("pending.length") == 1
    await frame.locator('button[title="刷新"]').click()
    await host.wait_for_function("pending.length===2")
    await host.evaluate(
        """()=>{let data={...replies['page/mri/snapshot'],stats:{},cache_hit:[],latency:[],mood_curve:[],genes:[],dream_cards:[]};answer(pending.pop().requestId,data);answer(pending.pop().requestId,data)}"""
    )
    await frame.locator('button[aria-label="重新扫描"]:enabled').wait_for()
    await mri.focus()
