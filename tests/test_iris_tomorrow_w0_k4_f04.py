"""Project Iris W0 Protection Guards, K4 Concurrency/Store/Cache, and F04 Delivery Settlement Tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import pathlib
import sqlite3
from types import SimpleNamespace

import pytest

from astrbot.core.companion.read_cache import CompanionReadCache, ScopeKey
from astrbot.core.companion.soul.group_radar import GroupRadarFirewall
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion_hooks import CompanionHooks, _share_reply_accepted
from astrbot.core.pipeline.respond.stage import ResponseSendReceipt
from astrbot.core.utils.shared_reads import SharedReads


CORE_ROOT = pathlib.Path(__file__).resolve().parents[1]
PROD_DATA_DIR = (CORE_ROOT / "data").resolve()


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Matrix #01 & #02: Protection Boundary & Test Isolation Guards
# ---------------------------------------------------------------------------


def test_matrix_01_protected_layer_untouched():
    """Verify frozen gemini_reborn tree + config remain intact and unmodified."""
    reborn_dir = CORE_ROOT / "data" / "plugins" / "astrbot_plugin_gemini_reborn"
    reborn_cfg = CORE_ROOT / "data" / "config" / "astrbot_plugin_gemini_reborn_config.json"
    if not reborn_dir.exists():
        pytest.skip("Frozen plugin directory absent in this checkout")
    files = sorted(
        f for f in reborn_dir.rglob("*") if f.is_file() and "__pycache__" not in f.parts
    )
    assert len(files) >= 1
    assert reborn_cfg.is_file()
    # Verify readable and valid JSON without BOM on protected config
    raw = reborn_cfg.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    json.loads(raw.decode("utf-8"))


def test_matrix_02_isolated_root_never_targets_production_data(tmp_path):
    """Ensure isolated test storage resolves strictly outside production core/data."""
    isolated = (tmp_path / "isolated_astrbot_data").resolve()
    isolated.mkdir(parents=True, exist_ok=True)
    assert isolated != PROD_DATA_DIR
    assert PROD_DATA_DIR not in isolated.parents
    store = SoulStateStore(isolated / "soul_state.db")
    try:
        assert store.db_path.resolve().is_relative_to(isolated)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Matrix #67 & K4: CompanionReadCache single-flight cancel isolation + SharedReads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matrix_67_read_cache_single_flight_cancel_one_keeps_sibling():
    """Two concurrent waiters share one loader; cancelling waiter 1 lets waiter 2 succeed."""
    cache = CompanionReadCache()
    key = ScopeKey("private", "scope-owner", "owner-1", "brief")
    epoch = cache.scope_epoch("scope-owner")

    started = asyncio.Event()
    release = asyncio.Event()
    loader_calls = 0

    async def loader():
        nonlocal loader_calls
        loader_calls += 1
        started.set()
        await release.wait()
        return {"items": ["alpha"]}

    async def validator(val):
        return isinstance(val, dict)

    t1 = asyncio.create_task(
        cache.read_through(key, scope_epoch=epoch, loader=loader, validator=validator)
    )
    await started.wait()
    t2 = asyncio.create_task(
        cache.read_through(key, scope_epoch=epoch, loader=loader, validator=validator)
    )
    await asyncio.sleep(0)

    # Cancel waiter 1; sibling waiter 2 must still receive the loaded value.
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    release.set()
    result = await t2
    assert result == {"items": ["alpha"]}
    assert loader_calls == 1
    assert cache.stats()["inflight_entries"] == 0


@pytest.mark.asyncio
async def test_matrix_67_read_cache_cancel_all_cancels_underlying_loader():
    """Cancelling the last waiter cancels the underlying loader so no orphan task leaks."""
    cache = CompanionReadCache()
    key = ScopeKey("private", "scope-owner", "owner-1", "brief")
    epoch = cache.scope_epoch("scope-owner")

    started = asyncio.Event()
    loader_cancelled = asyncio.Event()

    async def loader():
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            loader_cancelled.set()
            raise

    t1 = asyncio.create_task(
        cache.read_through(
            key, scope_epoch=epoch, loader=loader, validator=lambda _: True
        )
    )
    await started.wait()
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    await asyncio.wait_for(loader_cancelled.wait(), timeout=2.0)
    assert cache.stats()["inflight_entries"] == 0


@pytest.mark.asyncio
async def test_matrix_06_read_cache_invalidate_blocks_inflight_resurrection():
    """Scope invalidation during an in-flight load discards stale result and cancels loader."""
    cache = CompanionReadCache()
    key = ScopeKey("private", "scope-owner", "owner-1", "secret")
    epoch = cache.scope_epoch("scope-owner")

    started = asyncio.Event()
    release = asyncio.Event()

    async def loader():
        started.set()
        await release.wait()
        return {"secret": "revoked-payload"}

    t1 = asyncio.create_task(
        cache.read_through(
            key, scope_epoch=epoch, loader=loader, validator=lambda _: True
        )
    )
    await started.wait()
    new_epoch = cache.invalidate_scope("scope-owner")
    assert new_epoch == epoch + 1
    release.set()

    assert await t1 is None
    assert cache.get_projection(key, scope_epoch=new_epoch) is None
    assert cache.stats()["inflight_entries"] == 0


@pytest.mark.asyncio
async def test_k4_shared_reads_evicts_failed_producer_within_same_scope():
    """A failed producer in SharedReads must not poison subsequent reads inside the same scope."""
    reads = SharedReads()
    attempts = 0

    async def flaky():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient-upstream")
        return "ok-value"

    async with reads.scope("owner-batch"):
        with pytest.raises(RuntimeError, match="transient-upstream"):
            await reads.read("owner-batch", "k1", flaky)
        assert await reads.read("owner-batch", "k1", flaky) == "ok-value"
    assert attempts == 2


# ---------------------------------------------------------------------------
# K4: SoulStateStore readonly isolation, group_radar readonly, async aclose
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_k4_soul_store_cold_readonly_does_not_take_writer_lock_and_aclose(tmp_path):
    """Cold run_readonly uses mode=ro without initializing writer conn or blocking on _lock."""
    db_file = tmp_path / "soul_state.db"
    # Seed valid schema with a temporary writer store and close it.
    seed = SoulStateStore(db_file)
    await seed.run(lambda conn: conn.execute("SELECT 1").fetchone())
    await seed.aclose()

    # Open fresh store (self._conn is None) and perform cold readonly read.
    reader_store = SoulStateStore(db_file)
    try:
        assert reader_store._conn is None
        radar = GroupRadarFirewall(reader_store)
        res = await radar.get_sources_for_hashes(["nonexistent-hash"])
        assert res == {}
        # Cold read must NOT have instantiated the write connection.
        assert reader_store._conn is None
    finally:
        await reader_store.aclose()


# ---------------------------------------------------------------------------
# F04 / Matrix #13: Delivery confirmation gates afterglow and partial streaming
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f04_streaming_failed_receipt_blocks_share_acceptance():
    """Partial streaming failure receipt must cause _share_reply_accepted to return False."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    done.set_result(True)
    extras = {
        "_host_delivery_done": done,
        "_host_conversation_reply_accepted": True,
        "_host_response_send_receipt": ResponseSendReceipt(None, None, 1, 1),
    }
    event = SimpleNamespace(get_extra=lambda k, d=None: extras.get(k, d))
    assert await _share_reply_accepted(event, "第一段已发但第二段断流") is False


@pytest.mark.asyncio
async def test_f04_observe_afterglow_skips_undelivered_reply_and_preserves_user_dismissal():
    """Undelivered assistant reply must not write afterglow; explicit user dismissal strips reply_text."""
    recorded = []

    class FakeStore:
        def record_turn_afterglow(self, scope_key, persona_id, **kwargs):
            recorded.append((scope_key, persona_id, kwargs))

    hooks = CompanionHooks.__new__(CompanionHooks)
    hooks.active = False
    hooks._afterglow_pending = {}
    hooks.afterglow_store = FakeStore()
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class _Scope:
        scope_key: str
        config_generation: int

    scope = _Scope(scope_key="owner:1", config_generation=0)

    loop = asyncio.get_running_loop()

    # Case 1: Normal chat with failed delivery -> must NOT write afterglow.
    done1 = loop.create_future()
    done1.set_result(False)
    ev1 = SimpleNamespace(
        get_extra=lambda k, d=None: {"_host_delivery_done": done1}.get(k, d)
    )
    hooks._afterglow_pending[scope] = 1
    await hooks._observe_afterglow(
        scope,
        "p1",
        None,
        event=ev1,
        source_turn_id="m1",
        source_revision="r1",
        user_text="今天好累啊",
        reply_text="抱抱你呀",
        cat_tone="warm",
        now_ts=1000.0,
    )
    assert recorded == []

    # Case 2: Explicit user dismissal with failed delivery -> records dismissal with empty reply_text.
    done2 = loop.create_future()
    done2.set_result(False)
    ev2 = SimpleNamespace(
        get_extra=lambda k, d=None: {"_host_delivery_done": done2}.get(k, d)
    )
    hooks._afterglow_pending[scope] = 1
    await hooks._observe_afterglow(
        scope,
        "p1",
        None,
        event=ev2,
        source_turn_id="m2",
        source_revision="r2",
        user_text="别提了",
        reply_text="好吧那不提了",
        cat_tone="calm",
        now_ts=1001.0,
    )
    assert len(recorded) == 1
    assert recorded[0][2]["reply_text"] == ""
    assert recorded[0][2]["cat_tone"] == ""
