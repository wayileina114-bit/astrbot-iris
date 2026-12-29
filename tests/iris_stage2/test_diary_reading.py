"""Desktop diary navigation and in-memory reading position in the real plugin frame."""

import pytest
from playwright.async_api import expect

from tests.iris_stage2.test_live_console import (
    go,
    host,  # noqa: F401
    open_console,
)

LIST = "page/memory/diaries"
DETAIL = LIST + "/detail"
REPLIES = {
    LIST: {
        "state": "available",
        "diaries": [
            {"entry_id": day, "revision": 1, "date": day, "title": title, "kind": kind}
            for day, title, kind in [
                ("2026-12-26", "灯", "current"),
                ("2026-11-13", "雨", "current"),
                ("2026-11-02", "风", "retained"),
                ("2026-10-01", "云", "retained"),
            ]
        ],
    },
    DETAIL: {"state": "available", "text": "A paragraph for reading.\n\n" * 100},
}


@pytest.mark.asyncio
async def test_search_limits_navigation_and_preserves_text_input(host):  # noqa: F811
    await host.set_viewport_size({"width": 720, "height": 700})
    frame = await open_console(host, "diaries", REPLIES)
    title = frame.locator(".dy-heading h2")
    await expect(title).to_have_text("灯")
    await expect(frame.locator(".dy-month")).to_have_count(3)
    search = frame.locator(".dy-search-wrap input")
    await search.fill("11月")
    await search.press("ArrowRight")
    await expect(title).to_have_text("灯")
    await search.press("Enter")
    await expect(title).to_have_text("雨")
    await host.keyboard.press("ArrowRight")
    await expect(title).to_have_text("风")
    await expect(frame.get_by_role("button", name="下一篇")).to_be_disabled()
    await search.fill("旧藏")
    await expect(frame.locator(".dy-item")).to_have_count(2)
    await search.press("Escape")
    await expect(frame.locator(".dy-item")).to_have_count(4)
    await frame.locator(".dy-latest").click()
    await expect(title).to_have_text("灯")


@pytest.mark.asyncio
async def test_resume_requires_the_same_revision(host):  # noqa: F811
    frame = await open_console(host, "diaries", REPLIES)
    await frame.locator(".dy-item").nth(1).click()
    title = frame.locator(".dy-heading h2")
    await expect(title).to_have_text("雨")
    paper = frame.locator(".dy-reader-stage")
    await paper.evaluate(
        """el => new Promise(resolve => {
          el.addEventListener('scroll', () => resolve(), {once:true});
          el.scrollTop = (el.scrollHeight - el.clientHeight) / 2;
        })"""
    )
    await frame.locator(".dy-size").click()
    await frame.get_by_role("button", name="专注阅读").click()
    await expect(frame.locator(".dy-list-card")).to_be_hidden()
    await host.keyboard.press("Escape")
    await expect(frame.locator(".dy-list-card")).to_be_visible()
    await go(frame, "shared-desk")
    await go(frame, "diaries")
    await expect(title).to_have_text("雨")
    assert await paper.evaluate(
        "el => Math.abs(el.scrollTop / (el.scrollHeight - el.clientHeight) - .5) < .01"
    )
    await host.evaluate(
        """([list,detail]) => {
          replies[list].diaries[1].revision++;
          replies[detail].text = 'Second revision ' + replies[detail].text;
        }""",
        [LIST, DETAIL],
    )
    await frame.locator('.dy-index-head [aria-label="刷新"]').click()
    await expect(frame.locator(".dy-body")).to_contain_text("Second revision")
    assert await paper.evaluate("el => el.scrollTop === 0")


@pytest.mark.asyncio
async def test_pending_diary_keeps_rows_and_controls_steady(host):  # noqa: F811
    """A detail read must not reflow a near-full title or flash the toolbar."""
    await host.set_viewport_size({"width": 924, "height": 522})
    entries = [dict(entry) for entry in REPLIES[LIST]["diaries"]]
    entries[1]["title"] = "金色的车窗与冬日清晨的风"
    replies = {**REPLIES, LIST: {"state": "available", "diaries": entries}}
    frame = await open_console(host, "diaries", replies)
    await expect(frame.locator(".dy-heading h2")).to_have_text("灯")
    await host.evaluate("path => hold.push(path)", DETAIL)
    rows = frame.locator(".dy-item")
    top = "els => els.map(el => el.offsetTop)"
    before = await rows.evaluate_all(top)
    immediate = await rows.nth(1).evaluate(
        """async row => {
            row.click();
            await Promise.resolve();
            const action = document.querySelector('.dy-explore');
            return [row.getAttribute('aria-busy'), action.disabled,
                    getComputedStyle(action).opacity,
                    !!document.querySelector('.dy-reader [role=progressbar]')];
        }"""
    )
    assert immediate == ["true", True, "1", False]
    await host.wait_for_function("pending.length === 1")
    await expect(frame.locator(".dy-reader [role=progressbar]")).to_be_visible()
    assert await rows.evaluate_all(top) == before
    await expect(frame.locator(".dy-heading h2")).to_have_text("灯")
    await host.evaluate(
        "answer(pending.pop().requestId, {state:'available', text:'Second entry'})"
    )
    await expect(frame.locator(".dy-body")).to_have_text("Second entry")
    await expect(frame.locator(".dy-explore")).to_be_enabled()
    await expect(frame.locator(".dy-reader [role=progressbar]")).to_have_count(0)
    assert await rows.evaluate_all(top) == before


@pytest.mark.asyncio
async def test_confirmed_diary_turn_moves_highlight_and_reuses_article(host):  # noqa: F811
    """Check both directions, repeated reads and the system motion preference."""
    frame = await open_console(host, "diaries", REPLIES)
    await expect(frame.locator(".dy-heading h2")).to_have_text("灯")
    await host.emulate_media(reduced_motion="no-preference")
    turn = """async row => {
        const article = document.querySelector('.dy-article');
        row.click();
        await Promise.resolve();
        const deadline = performance.now() + 3500;
        while (row.getAttribute('aria-busy') === 'true') {
            if (performance.now() > deadline) throw new Error('Diary read timed out');
            await new Promise(requestAnimationFrame);
        }
        const marker = row.querySelector('.dy-marker');
        const offset = element => {
            const transform = getComputedStyle(element).transform;
            return new DOMMatrixReadOnly(transform === 'none' ? undefined : transform);
        };
        const result = [Math.sign(offset(marker).m42), Math.sign(offset(article).m41),
                        article === document.querySelector('.dy-article')];
        await Promise.all(document.getAnimations().filter(a =>
            a.effect.target.matches('.dy-marker, .dy-article, .dy-heading-text, .dy-landscape')
        ).map(a => a.finished));
        return result;
    }"""
    rows = frame.locator(".dy-item")
    assert await rows.nth(1).evaluate(turn) == [-1, 1, True]
    assert await rows.nth(0).evaluate(turn) == [1, -1, True]
    assert await rows.nth(0).evaluate(turn) == [0, 0, True]
    await host.emulate_media(reduced_motion="reduce")
    assert await rows.nth(1).evaluate(turn) == [0, 0, True]
