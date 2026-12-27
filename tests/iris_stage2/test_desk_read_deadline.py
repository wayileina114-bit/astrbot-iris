"""The desk must have an independent I/O path without bypassing live authority."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from astrbot.core.companion.desk_sources import DESK_EVIDENCE_TIMEOUT
from tests.iris_stage2.test_continuity_desk import channels  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("existing", [False, True])
async def test_owner_desk_survives_default_pool_backlog(
    channels,  # noqa: F811
    monkeypatch,
    existing,
):
    c = channels
    assert DESK_EVIDENCE_TIMEOUT == 0.35
    body = "桂花画册的书桌便签-ORIGINAL"
    if existing:
        key = await c.drop(body)
    ev, _ = await c.ask("seed-pooled")
    if not existing:
        key = await c.drop(body)
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    release = threading.Event()
    # A real, occupied single-worker default executor. Keep SQLite's own
    # driver and all live hub/authority reads intact.
    with ThreadPoolExecutor(max_workers=1) as busy:
        blocker = busy.submit(release.wait, 5)
        with monkeypatch.context() as patch:
            patch.setattr(
                loop,
                "run_in_executor",
                lambda pool, fn, *args: submit(
                    busy if pool is None else pool, fn, *args
                ),
            )
            evidence = {}
            try:
                refs = await c.hooks._desk_evidence(ev, evidence)
                assert not blocker.done()
                assert [n["body"] for n in evidence.get("desk_notes", ())] == [body]
                assert [r.source_id for r in refs] == [key]
            finally:
                release.set()
    await c.deny(ev, key)
    assert not await c.hooks._desk_evidence(ev, evidence)
    assert "desk_notes" not in evidence


@pytest.mark.parametrize(
    "race", ["none", "concurrent", "denied", "withdrawn", "persona"]
)
async def test_new_note_hint_never_grants_access(channels, monkeypatch, race):  # noqa: F811
    """A negative lookup must never authorize an item or restore a lost grant."""
    from sqlalchemy import select

    from astrbot.core.companion.desk_sources import NAMESPACE
    from astrbot.core.db.po import ExternalSourceGrant, ExternalSourceHead
    from tests.iris_stage2.test_detail_contract import call_real_page

    c = channels
    ev, _ = await c.ask("seed-before-card")
    key = await c.drop("桂花画册的书桌便签-FRESH")
    insert = c.source.observe_new_external_sources
    read = c.source.read_external_source
    calls = []

    async def observe(event, ns, entries):
        assert event is ev and ns == NAMESPACE and set(entries) == {key}
        calls.append("new")
        if race in ("denied", "concurrent"):
            assert set(await insert(event, ns, entries)) == {key}
            if race == "denied":
                await c.deny(ev, key)
        elif race == "withdrawn":
            status, _ = await call_real_page(
                c.page.page_desk_item_action, body={"id": key, "action": "dismiss"}
            )
            assert status == 200
        elif race == "persona":
            event.set_extra("_trace_persona_id", "another-persona")
        return await insert(event, ns, entries)

    async def lookup(*args, **kwargs):
        calls.append("existing")
        return await read(*args, **kwargs)

    monkeypatch.setattr(c.source, "observe_new_external_sources", observe)
    monkeypatch.setattr(c.source, "read_external_source", lookup)
    notes, refs = await c.hooks.desk_sources.issue(ev)
    assert calls[0] == "new" and calls.count("new") == 1
    if race in ("none", "withdrawn", "persona"):
        assert calls == ["new"]
    if race in ("none", "concurrent"):
        assert [n["item_id"] for n in notes] == [key]
        assert [r.source_id for r in refs] == [key]
    else:
        assert not notes and not refs
    async with c.db.get_db() as session:
        head = await session.get(
            ExternalSourceHead, (c.source._scope(ev), NAMESPACE, key)
        )
        grants = (
            await session.scalars(
                select(ExternalSourceGrant).where(ExternalSourceGrant.source_id == key)
            )
        ).all()
        assert len(grants) == int(race in ("denied", "concurrent", "none"))
        if race == "denied":
            assert head is not None and not head.allowed
        elif race in ("withdrawn", "persona"):
            assert head is None or not head.allowed


async def test_overdue_desk_read_drops_old_evidence_and_releases_worker(
    channels,  # noqa: F811
    monkeypatch,
):
    c = channels
    event, _ = await c.ask("seed-deadline")
    await c.drop("桂花画册的书桌便签-LATE")
    desk = c.hooks.desk_sources
    original = desk._hub_version
    release = threading.Event()
    entered = threading.Event()
    returned = threading.Event()

    def pause(path):
        entered.set()
        try:
            release.wait(4)
            return original(path)
        finally:
            returned.set()

    evidence = {"desk_notes": [{"body": "OLD"}], "shared_stories": [{"body": "OLD"}]}
    with monkeypatch.context() as patch:
        patch.setattr(desk, "_hub_version", pause)
        try:
            refs = await c.hooks._desk_evidence(event, evidence)
            assert entered.is_set() and not returned.is_set()
            assert not refs and not evidence
        finally:
            release.set()
    assert await asyncio.to_thread(returned.wait, 3)
    assert not evidence
    assert await c.hooks._desk_evidence(event, evidence)
    assert evidence["desk_notes"][0]["body"].endswith("LATE")
