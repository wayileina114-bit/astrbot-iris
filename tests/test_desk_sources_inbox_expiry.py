"""Isolated regression tests for P2-A1a desk inbox expiry guard."""

from __future__ import annotations

import asyncio
import builtins
import io
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import text

from astrbot.core.companion import desk_sources as desk_sources_mod
from astrbot.core.companion.desk_sources import (
    DeskSources,
    desk_audience,
    desk_card_version,
)
from astrbot.core.companion.soul.sleep_memory import scope_domain_hash
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.vector_index import (
    _authority_commit_stamp,
    _authority_stamp_matches,
)
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_retrieval import (
    retrieval_runtime as retrieval_runtime,
)
from tests.iris_stage2.test_qq_turn import OWNER_DM, PERSONA

pytestmark = pytest.mark.asyncio


def _as_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _count_inbox_rows(db_path: Path, item_ids: tuple[str, ...]) -> int:
    placeholders = ",".join("?" for _ in item_ids)
    with sqlite3.connect(db_path) as con:
        return con.execute(
            f"SELECT count(*) FROM desk_inbox WHERE item_id IN ({placeholders})",
            item_ids,
        ).fetchone()[0]


@contextmanager
def _io_counter(store: SoulStateStore, engine, hub_path: Path):
    counts = Counter()
    hub_norm = str(hub_path.resolve()).replace("\\", "/").lower()

    def is_hub(path) -> bool:
        if not isinstance(path, (str, bytes, Path)):
            return False
        s = str(Path(path)).replace("\\", "/").lower()
        return s == hub_norm

    def wrap_open(open_fn):
        def opened(path, *args, **kwargs):
            handle = open_fn(path, *args, **kwargs)
            if not is_hub(path):
                return handle
            counts["hub_open"] += 1

            class Proxy:
                def __enter__(self):
                    handle.__enter__()
                    return self

                def __exit__(self, *exc):
                    return handle.__exit__(*exc)

                def __getattr__(self, name):
                    return getattr(handle, name)

                def read(self, *r_args, **r_kwargs):
                    counts["hub_read"] += 1
                    return handle.read(*r_args, **r_kwargs)

            return Proxy()

        return opened

    def on_main_sql(conn, cursor, sql, values, ctx, many):
        counts["main_sql"] += 1

    def on_soul_sql(sql):
        counts["soul_sql"] += 1

    soul_norm = str(store.db_path.resolve()).replace("\\", "/").lower()
    raw_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        con = raw_connect(database, *args, **kwargs)
        raw = os.fsdecode(database).replace("\\", "/").lower().split("?", 1)[0]
        if raw.startswith("file:///"):
            raw = raw[8:]
        if raw == soul_norm:
            con.set_trace_callback(on_soul_sql)
        return con

    orig_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        counts["to_thread"] += 1
        return await orig_to_thread(func, *args, **kwargs)

    conn = getattr(store, "_conn", None)
    if conn is not None:
        conn.set_trace_callback(on_soul_sql)
    sa_event.listen(engine, "before_cursor_execute", on_main_sql)
    try:
        with (
            patch.object(sqlite3, "connect", connect),
            patch.object(builtins, "open", wrap_open(builtins.open)),
            patch.object(io, "open", wrap_open(io.open)),
            patch.object(asyncio, "to_thread", spy_to_thread),
        ):
            yield counts
    finally:
        sa_event.remove(engine, "before_cursor_execute", on_main_sql)
        if conn is not None:
            conn.set_trace_callback(None)


async def _seed_real_inbox_card(
    store: SoulStateStore,
    ctx,
    domain: str,
    hub_path: Path,
    item_id: str,
    *,
    title: str,
    body: str,
    ttl: float,
    now: float | None = None,
    append: bool = False,
) -> dict:
    created = time.time() if now is None else now
    payload = {"title": title, "text": body}
    item = {
        "id": item_id,
        "persona_id": PERSONA,
        "visibility": "owner_private",
        "kind": "note",
        "sender": "owner",
        "domain_hash": scope_domain_hash(domain),
        "created_at": created,
        "payload": payload,
    }
    if append and hub_path.exists():
        existing = json.loads(hub_path.read_text(encoding="utf-8"))
        existing["items"].append(item)
    else:
        existing = {"items": [item], "revoked_ids": []}
    hub_path.parent.mkdir(parents=True, exist_ok=True)
    hub_path.write_text(_as_json(existing), encoding="utf-8")
    row = await store.add_desk_inbox(
        item_id,
        PERSONA,
        sender_role="owner",
        kind="note",
        content={
            **payload,
            "_desk_audience": desk_audience(ctx),
            "_desk_domain": scope_domain_hash(domain),
        },
        now=created,
        ttl=ttl,
    )
    return row


async def test_real_store_natural_expiry_in_cached_transaction(channels, monkeypatch):
    """A cached row expiring naturally without hub/DB/stamp changes must be dropped."""
    c = channels
    owner = c.hooks.desk_sources
    store = c.soul.store
    assert type(store) is SoulStateStore
    hub_path = store.desk_snapshot_path
    ev, _ = await c.ask("ttl-seed", text="看看书桌")
    scope = c.source._scope(ev)
    created = time.time() - 10.0
    row = await _seed_real_inbox_card(
        store,
        c.ctx,
        OWNER_DM,
        hub_path,
        "note_ttl_1",
        title="桂花",
        body="快要到期的便签",
        ttl=10.18,
        now=created,
    )
    assert row["expires_at"] > time.time()

    inbox_calls = 0
    orig_inbox = store.list_desk_inbox

    async def spy_inbox(*args, **kwargs):
        nonlocal inbox_calls
        inbox_calls += 1
        return await orig_inbox(*args, **kwargs)

    monkeypatch.setattr(store, "list_desk_inbox", spy_inbox)
    async with c.db.get_db() as session:
        await session.execute(text("BEGIN"))
        c.source.share_source_validation_rows(session)
        first = await owner.for_domain(OWNER_DM, PERSONA, session=session, event=ev)
        assert "note_ttl_1" in first
        assert inbox_calls == 1

        hub_ver = owner._hub_version(hub_path)
        main_stamp = _authority_commit_stamp(c.db, scope=scope)
        assert main_stamp is not None
        gap = row["expires_at"] - time.time()
        assert gap > 0
        await asyncio.sleep(gap + 0.04)

        second = await owner.for_domain(OWNER_DM, PERSONA, session=session, event=ev)
        assert "note_ttl_1" not in second
        assert second == {}
        assert inbox_calls == 1
        assert owner._hub_version(hub_path) == hub_ver
        assert _authority_stamp_matches(c.db, main_stamp)
        assert _count_inbox_rows(store.db_path, ("note_ttl_1",)) == 1
        assert await store.list_desk_inbox(PERSONA, limit=100) == []


@pytest.mark.parametrize(
    ("mode", "expected_present"),
    [
        ("eq", False),
        ("lt", False),
        ("gt", True),
        ("none", False),
        ("bool_true", False),
        ("bool_false", False),
        ("str", False),
        ("nan", False),
        ("inf", False),
        ("neg_inf", False),
        ("omitted_compat", True),
    ],
)
async def test_expires_at_boundaries_invalid_values_and_single_clock_sample(
    channels, monkeypatch, mode, expected_present
):
    """Verify SQL-aligned expires_at > now semantics and single time.time() per pass."""
    c = channels
    owner = c.hooks.desk_sources
    store = c.soul.store
    hub_path = store.desk_snapshot_path
    ev, _ = await c.ask("boundary-seed", text="边界检查")
    base = 1798300000.0
    created = base - 30.0
    payload = {"title": "边界", "text": f"case-{mode}"}
    hub_path.parent.mkdir(parents=True, exist_ok=True)
    hub_path.write_text(
        _as_json(
            {
                "items": [
                    {
                        "id": "note_b",
                        "persona_id": PERSONA,
                        "visibility": "owner_private",
                        "kind": "note",
                        "sender": "owner",
                        "domain_hash": scope_domain_hash(OWNER_DM),
                        "created_at": created,
                        "payload": payload,
                    }
                ],
                "revoked_ids": [],
            }
        ),
        encoding="utf-8",
    )
    hub = json.loads(hub_path.read_text(encoding="utf-8"))
    hub["items"].append({**hub["items"][0], "id": "note_b_extra"})
    hub_path.write_text(_as_json(hub), encoding="utf-8")
    fake_row = {
        "item_id": "note_b",
        "sender_role": "owner",
        "kind": "note",
        "status": "unread",
        "created_at": created,
        "content": {
            **payload,
            "_desk_audience": desk_audience(c.ctx),
            "_desk_domain": scope_domain_hash(OWNER_DM),
        },
    }
    expiry_map = {
        "eq": base + 10.0,
        "lt": base + 9.999,
        "gt": base + 10.001,
        "none": None,
        "bool_true": True,
        "bool_false": False,
        "str": str(base + 100.0),
        "nan": float("nan"),
        "inf": float("inf"),
        "neg_inf": float("-inf"),
    }
    if mode != "omitted_compat":
        fake_row["expires_at"] = expiry_map[mode]
    # Add a second row to verify only ONE time.time() call happens for the loop.
    second_row = {**fake_row, "item_id": "note_b_extra"}

    async def fake_inbox(persona, limit=100):
        return [fake_row, second_row]

    monkeypatch.setattr(store, "list_desk_inbox", fake_inbox)

    clock_values = iter([base])
    clock_calls = 0
    real_time = time.time

    def fake_time():
        nonlocal clock_calls
        frame = sys._getframe(1)
        while frame is not None and frame.f_code.co_filename.endswith(
            ("unittest\\mock.py", "unittest/mock.py")
        ):
            frame = frame.f_back
        if frame is not None and frame.f_code.co_name == "for_domain":
            clock_calls += 1
            return next(clock_values, base + 10.0)
        return real_time()

    async with c.db.get_db() as session:
        await session.execute(text("BEGIN"))
        with patch.object(desk_sources_mod.time, "time", side_effect=fake_time):
            first = await owner.for_domain(OWNER_DM, PERSONA, session=session, event=ev)
            assert ("note_b" in first) == (mode not in {"none", "bool_true", "bool_false", "str", "nan", "inf", "neg_inf"})
            # Advance to base + 10.0 on the second (cache-hit) call.
            calls_before = clock_calls
            second = await owner.for_domain(OWNER_DM, PERSONA, session=session, event=ev)
            calls_delta = clock_calls - calls_before
    assert ("note_b" in second) is expected_present
    # Single time.time() snapshot shared by created_at and expires_at for both rows.
    assert calls_delta == 1


async def test_mixed_valid_and_expired_preserves_valid_row_in_same_batch(
    channels, monkeypatch
):
    """When one cached row expires and another stays valid, keep only the valid row."""
    c = channels
    owner = c.hooks.desk_sources
    store = c.soul.store
    hub_path = store.desk_snapshot_path
    ev, _ = await c.ask("mix-seed", text="两条便签")
    now = time.time() - 5.0
    exp_row = await _seed_real_inbox_card(
        store,
        c.ctx,
        OWNER_DM,
        hub_path,
        "note_exp",
        title="旧便签",
        body="即将过期",
        ttl=5.18,
        now=now,
    )
    await _seed_real_inbox_card(
        store,
        c.ctx,
        OWNER_DM,
        hub_path,
        "note_keep",
        title="新便签",
        body="仍然有效",
        ttl=600.0,
        now=now,
        append=True,
    )

    inbox_calls = 0
    orig_inbox = store.list_desk_inbox

    async def spy_inbox(*args, **kwargs):
        nonlocal inbox_calls
        inbox_calls += 1
        return await orig_inbox(*args, **kwargs)

    monkeypatch.setattr(store, "list_desk_inbox", spy_inbox)
    async with c.db.get_db() as session:
        await session.execute(text("BEGIN"))
        c.source.share_source_validation_rows(session)
        first = await owner.for_domain(OWNER_DM, PERSONA, session=session, event=ev)
        assert set(first) == {"note_exp", "note_keep"}
        gap = exp_row["expires_at"] - time.time()
        assert gap > 0
        await asyncio.sleep(gap + 0.04)
        second = await owner.for_domain(OWNER_DM, PERSONA, session=session, event=ev)
    assert set(second) == {"note_keep"}
    assert inbox_calls == 1
    assert _count_inbox_rows(store.db_path, ("note_exp", "note_keep")) == 2


async def test_share_validation_cache_expiry_keeps_other_desk_card(
    channels, monkeypatch
):
    """A shared validation transaction must re-filter cached rows by TTL."""
    c = channels
    owner = c.hooks.desk_sources
    store = c.soul.store
    ev, _ = await c.ask("cache-two-card-seed", text="两张书桌便签")
    hub_path = store.desk_snapshot_path
    created = time.time() - 5.0
    exp_row = await _seed_real_inbox_card(
        store,
        c.ctx,
        OWNER_DM,
        hub_path,
        "cache_card_expired",
        title="过期卡片",
        body="将要过期",
        ttl=5.18,
        now=created,
    )
    await _seed_real_inbox_card(
        store,
        c.ctx,
        OWNER_DM,
        hub_path,
        "cache_card_live",
        title="有效卡片",
        body="继续有效",
        ttl=600.0,
        now=created,
        append=True,
    )

    inbox_calls = 0
    orig_inbox = store.list_desk_inbox

    async def spy_inbox(*args, **kwargs):
        nonlocal inbox_calls
        inbox_calls += 1
        return await orig_inbox(*args, **kwargs)

    monkeypatch.setattr(store, "list_desk_inbox", spy_inbox)
    async with c.db.get_db() as session:
        await session.execute(text("BEGIN"))
        c.source.share_source_validation_rows(session)
        warmed = await owner.for_domain(
            OWNER_DM,
            PERSONA,
            with_replies=True,
            session=session,
            event=ev,
            target="cache_card_expired",
        )
        assert set(warmed) == {"cache_card_expired"}
        assert inbox_calls == 1
        gap = exp_row["expires_at"] - time.time()
        assert gap > 0
        await asyncio.sleep(gap + 0.04)
        current = await owner.for_domain(
            OWNER_DM, PERSONA, with_replies=True, session=session, event=ev
        )
        assert set(current) == {"cache_card_live"}
        assert inbox_calls == 1


async def test_withdrawal_active_toggle_and_parent_child_cat_reply_compat(channels, monkeypatch):
    """Preserve hub revocation, active flag toggling, and parent-child cat_reply exclusion."""
    c = channels
    owner = c.hooks.desk_sources
    store = c.soul.store
    ev, _ = await c.ask("compat-seed", text="书桌回条")
    parent_id = await c.drop("需要留着的父便签")
    sibling_id = await c.drop("无关的兄弟便签")
    hub_path = store.desk_snapshot_path

    # 1. owner.active toggle fails closed immediately.
    live_before = await owner.for_domain(OWNER_DM, PERSONA, with_replies=True, event=ev)
    assert {parent_id, sibling_id} <= set(live_before)
    owner.active = False
    try:
        assert await owner.for_domain(OWNER_DM, PERSONA, with_replies=True, event=ev) == {}
    finally:
        owner.active = True

    # 2. Construct a valid cat_reply child whose expires_at is far in the future,
    # while expiring ONLY the parent row inside a cached transaction.
    now = time.time() - 5.0
    hub = json.loads(hub_path.read_text(encoding="utf-8"))
    parent_item = next(it for it in hub["items"] if it["id"] == parent_id)
    parent_item["created_at"] = now
    parent_ver = desk_card_version(parent_item)
    child_id = "reply_child_1"
    child_payload = {
        "title": "回条",
        "text": "子回条内容",
        "reply_source": "llm",
        "reply_to": parent_id,
        "reply_to_version": parent_ver,
    }
    child_item = {
        "id": child_id,
        "persona_id": PERSONA,
        "visibility": "owner_private",
        "kind": "cat_reply",
        "sender": "companion",
        "reply_source": "llm",
        "owner_scope": parent_item.get("owner_scope") or scope_domain_hash(OWNER_DM),
        "domain_hash": scope_domain_hash(OWNER_DM),
        "created_at": now,
        "source_refs": [
            {"namespace": "desk", "source_id": parent_id, "revision": parent_ver}
        ],
        "payload": child_payload,
    }
    hub["items"].append(child_item)
    hub_path.write_text(_as_json(hub), encoding="utf-8")

    # Adjust parent's real DB expires_at to expire in ~0.18s and insert child row with long TTL.
    parent_exp = time.time() + 0.18
    await store.run(
        lambda conn: conn.execute(
            "UPDATE desk_inbox SET created_at=?, expires_at=? WHERE item_id=?",
            (now, parent_exp, parent_id),
        )
    )
    await store.add_desk_inbox(
        child_id,
        PERSONA,
        sender_role="companion",
        kind="cat_reply",
        content={
            **child_payload,
            "_desk_audience": desk_audience(c.ctx),
            "_desk_domain": scope_domain_hash(OWNER_DM),
        },
        now=now,
        ttl=600.0,
    )

    inbox_calls = 0
    orig_inbox = store.list_desk_inbox

    async def spy_inbox(*args, **kwargs):
        nonlocal inbox_calls
        inbox_calls += 1
        return await orig_inbox(*args, **kwargs)

    monkeypatch.setattr(store, "list_desk_inbox", spy_inbox)
    async with c.db.get_db() as session:
        await session.execute(text("BEGIN"))
        c.source.share_source_validation_rows(session)
        before = await owner.for_domain(
            OWNER_DM, PERSONA, with_replies=True, session=session, event=ev
        )
        assert {parent_id, child_id, sibling_id} <= set(before)
        assert inbox_calls == 1
        gap = parent_exp - time.time()
        assert gap > 0
        await asyncio.sleep(gap + 0.04)
        after = await owner.for_domain(
            OWNER_DM, PERSONA, with_replies=True, session=session, event=ev
        )
        # Parent expires -> both parent and dependent child cat_reply are dropped; sibling stays.
        assert inbox_calls == 1
        assert parent_id not in after
        assert child_id not in after
        assert sibling_id in after

    # 3. desk_hub.json withdrawal (dismiss action) excludes sibling_id cleanly.
    code, _ = await call_real_page(
        c.page.page_desk_item_action, body={"id": sibling_id, "action": "dismiss"}
    )
    assert code == 200
    after_revoke = await owner.for_domain(OWNER_DM, PERSONA, with_replies=True, event=ev)
    assert sibling_id not in after_revoke


async def test_cache_hit_zero_extra_io_and_async_rechecks(channels, monkeypatch):
    """Cache hits must add zero list_desk_inbox, SQL, hub JSON reads, or extra thread/async checks."""
    c = channels
    owner = DeskSources(c.ctx)
    store = c.soul.store
    hub_path = store.desk_snapshot_path
    ev, _ = await c.ask("cost-seed", text="成本测试")
    created = time.time() - 5.0
    exp_row = await _seed_real_inbox_card(
        store,
        c.ctx,
        OWNER_DM,
        hub_path,
        "cost_exp",
        title="过期",
        body="待过期",
        ttl=5.18,
        now=created,
    )
    await _seed_real_inbox_card(
        store,
        c.ctx,
        OWNER_DM,
        hub_path,
        "cost_live",
        title="有效",
        body="保持有效",
        ttl=600.0,
        now=created,
        append=True,
    )

    inbox_calls = 0
    linked_calls = 0
    ext_calls = 0
    orig_inbox = store.list_desk_inbox
    orig_linked = owner._read_linked_messages
    orig_ext = owner._validate_external_source_refs

    async def spy_inbox(*args, **kwargs):
        nonlocal inbox_calls
        inbox_calls += 1
        return await orig_inbox(*args, **kwargs)

    async def spy_linked(*args, **kwargs):
        nonlocal linked_calls
        linked_calls += 1
        return await orig_linked(*args, **kwargs)

    async def spy_ext(*args, **kwargs):
        nonlocal ext_calls
        ext_calls += 1
        return await orig_ext(*args, **kwargs)

    monkeypatch.setattr(store, "list_desk_inbox", spy_inbox)
    monkeypatch.setattr(owner, "_read_linked_messages", spy_linked)
    monkeypatch.setattr(owner, "_validate_external_source_refs", spy_ext)

    async with c.db.get_db() as session:
        await session.execute(text("BEGIN"))
        c.source.share_source_validation_rows(session)
        # Ensure persistent store connection exists before tracing.
        await store.run(lambda conn: conn.execute("SELECT 1").fetchone())

        with _io_counter(store, c.db.engine.sync_engine, hub_path) as io1:
            r1 = await owner.for_domain(OWNER_DM, PERSONA, session=session, event=ev)
        assert set(r1) == {"cost_exp", "cost_live"}
        assert inbox_calls == 1
        assert linked_calls == 1
        assert ext_calls == 2
        assert io1["hub_open"] == 1 and io1["hub_read"] == 1

        # Wait until cost_exp naturally expires, keeping hub/main stamp/DB row intact.
        gap = exp_row["expires_at"] - time.time()
        assert gap > 0
        await asyncio.sleep(gap + 0.04)

        linked_before = linked_calls
        ext_before = ext_calls
        with _io_counter(store, c.db.engine.sync_engine, hub_path) as io2:
            r2 = await owner.for_domain(OWNER_DM, PERSONA, session=session, event=ev)
        assert set(r2) == {"cost_live"}
        # Zero additional inbox reads, SQL queries, hub JSON opens/reads, or linked-message reads.
        assert inbox_calls == 1
        assert io2["soul_sql"] == 0
        assert io2["main_sql"] == 0
        assert io2["hub_open"] == 0 and io2["hub_read"] == 0
        # Only the existing entry+exit _hub_version stat thread hops occur (no extra snapshot/inbox thread).
        assert io2["to_thread"] == 2
        assert linked_calls - linked_before == 0
        # Expired card skips _validate_external_source_refs; no second-round async recheck.
        assert ext_calls - ext_before == 1
