"""Exercise background account selection and stale owner snapshots on isolated stores."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from astrbot.core.companion.soul.service import (
    resolve_owner_rem_domain,
    resolve_soul_persona_id,
)
from astrbot.core.companion.soul.sleep_memory import scope_domain_hash
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_live_autonomy_recovery import owner_runtime
from tests.iris_stage2.test_qq_turn import (
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    _request_evidence_text,
    seed_real_source,
)

OTHER_OWNER = "205"
OTHER_BOT = "109"
DEFAULT = "historical-default"


def _domain(*, owner=OWNER_ID, bot=SELF_ID, persona=PERSONA):
    return json.dumps(
        ["aiocqhttp", "default", bot, persona, "FriendMessage", owner],
        separators=(",", ":"),
    )


async def _turn(
    ctx, mid, body, *, owner=OWNER_ID, bot=SELF_ID, persona=PERSONA, remember=False
):
    domain = _domain(owner=owner, bot=bot, persona=persona)
    event = _make_qq_event(ctx, domain, message_id=mid, sender_id=owner, text=body)
    event.message_obj.raw_message["self_id"] = bot
    event.get_self_id = lambda: bot
    event.set_extra("_trace_persona_id", persona)
    mgr = ctx.companion
    assert mgr.domain(event) == domain
    await seed_real_source(
        mgr.database,
        ctx.sources,
        event,
        mid,
        sender_id=owner,
        text=body,
        occurred_at=time.time() - 3,
    )
    if remember:
        wrote = await mgr.remember(
            event,
            await mgr.prepare(event),
            [{"key": mid, "type": "event", "content": body, "source_ids": [mid]}],
        )
        assert len(wrote) == 1
    return event


async def _consumer(ctx, mid, *, owner=OWNER_ID):
    ev = await _turn(ctx, mid, "回来啦", owner=owner)
    req = ProviderRequest(
        conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
    )
    await ctx.companion_hooks.prepare(ev, req)
    return ev, _request_evidence_text(req)


def _stored(soul):
    with closing(sqlite3.connect(soul.store.db_path)) as conn:
        return {
            (pid, domain): (text, metadata, ts)
            for pid, domain, text, metadata, ts in conn.execute(
                "SELECT persona_id,domain_hash,digest_text,atmosphere_summary_json,built_at FROM sleep_digests"
            )
        }


def _key(**scope):
    return scope.get("persona", PERSONA), scope_domain_hash(_domain(**scope))


@pytest.mark.asyncio
async def test_background_uses_selected_persona_and_current_numeric_account(
    tmp_path, monkeypatch
):
    """#05. Advance an actual planner tick twice with a new connected QQ account."""
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, wire, clock, _):
        ctx = scheduler.context
        soul = ctx.companion_soul
        soul.context = ctx
        ctx.companion.persona_id = None
        ctx.persona_manager.default_persona_id = DEFAULT
        ctx.persona_manager.selected_default_persona = SimpleNamespace(
            persona_id=PERSONA
        )
        assert resolve_soul_persona_id(ctx) == PERSONA
        for mid, marker, bot, persona in (
            ("551", "ALPHA_WOOD", SELF_ID, PERSONA),
            ("552", "BETA_SEA", OTHER_BOT, PERSONA),
            ("553", "PAST_DEFAULT", SELF_ID, DEFAULT),
            ("554", "PAST_OTHER", OTHER_BOT, DEFAULT),
        ):
            await _turn(
                ctx,
                mid,
                "昨天去了书店 " + marker,
                bot=bot,
                persona=persona,
                remember=True,
            )
        clock[0] = time.time()
        original_domain = _domain(persona=DEFAULT)
        old = await soul.maybe_run_sleep_cycle(
            persona_id=DEFAULT, domain=original_domain, now_ts=clock[0]
        )
        assert old["state"] == "built" and "PAST_DEFAULT" in old["digest_text"], old
        before = _stored(soul)
        assert set(before) == {_key(persona=DEFAULT)}
        assert await resolve_owner_rem_domain(ctx, persona_id=PERSONA) == _domain()
        await scheduler.run_once()
        first = _stored(soul)
        assert set(first) == {_key(persona=DEFAULT), _key()}, first
        assert "ALPHA_WOOD" in first[_key()][0]
        assert "BETA_SEA" not in first[_key()][0] and "PAST_" not in first[_key()][0]
        wire._wsr_api_clients = {OTHER_BOT: object()}
        assert await resolve_owner_rem_domain(ctx, persona_id=PERSONA) == _domain(
            bot=OTHER_BOT
        )
        clock[0] += 2
        await scheduler.run_once()
        second = _stored(soul)
        assert set(second) == {*first, _key(bot=OTHER_BOT)}, second
        assert all(second[k] == v for k, v in first.items())
        assert second[_key(persona=DEFAULT)] == before[_key(persona=DEFAULT)]
        assert "BETA_SEA" in second[_key(bot=OTHER_BOT)][0]
        assert (
            "ALPHA_WOOD" not in second[_key(bot=OTHER_BOT)][0]
            and "PAST_" not in second[_key(bot=OTHER_BOT)][0]
        )
        assert not wire.sends


async def _flush(cache):
    while cache._tasks:
        await asyncio.gather(*tuple(cache._tasks), return_exceptions=True)
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoke", "switch", "unchanged"])
async def test_real_living_publish_across_authority_change(
    tmp_path, monkeypatch, change
):
    """#06. Pause after the real cache loader has captured data, before publication."""
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, wire, _, _):
        ctx = scheduler.context
        hooks = ctx.companion_hooks
        cache = hooks.owner_living_cache
        soul = ctx.companion_soul
        soul.context = ctx
        src = await _turn(ctx, "611", "一起去野餐 OWNER_OLD_PLUM", remember=True)
        await _turn(ctx, "612", "散步还能继续 OWNER_OLD_PEAR", remember=True)
        result = await soul.maybe_run_sleep_cycle(
            persona_id=PERSONA, domain=_domain(), now_ts=time.time()
        )
        assert result["state"] == "built"
        before = _stored(soul)
        assert (
            "OWNER_OLD_PLUM" in before[_key()][0]
            and "OWNER_OLD_PEAR" in before[_key()][0]
        )
        ev, _ = await _consumer(ctx, "613")
        scope, pid, zone = ev.get_extra("_companion_living_binding")
        await _flush(cache)
        _, positive = await _consumer(ctx, "614")
        assert "记忆余韵" in positive and "OWNER_OLD_PLUM" in positive, positive
        await _flush(cache)
        cache.invalidate(scope)
        ready = asyncio.Event()
        resume = asyncio.Event()
        cancelled = asyncio.Event()
        loads = []

        async def late():
            data = await hooks._load_owner_living(pid, zone, scope)
            loads.append(data)
            if len(loads) == 1:
                ready.set()
                try:
                    await resume.wait()
                except asyncio.CancelledError:
                    # A slow dependency can finish even after cancellation.
                    cancelled.set()
                    await resume.wait()
            return data

        cache.schedule_refresh(scope, late)
        try:
            await asyncio.wait_for(ready.wait(), 3)
            assert "OWNER_OLD_PLUM" in loads[0]["digest_text"], loads
            assert any(ref[1] == "611" for ref in loads[0]["digest_deps"])
            if change == "revoke":
                await ctx.sources.record(
                    SourceObservation(ctx.sources._scope(src), "611", "revoke")
                )
            elif change == "switch":
                ctx.companion_configuration["identity"]["owner_ids"] = [OTHER_OWNER]
                await _turn(
                    ctx,
                    "621",
                    "换了主人独立资料 OWNER_NEW_PINE",
                    owner=OTHER_OWNER,
                    remember=True,
                )
                fresh = await soul.maybe_run_sleep_cycle(
                    persona_id=PERSONA,
                    domain=_domain(owner=OTHER_OWNER),
                    now_ts=time.time(),
                )
                assert fresh["state"] == "built", fresh
                ev2, cold = await _consumer(ctx, "622", owner=OTHER_OWNER)
                assert "OWNER_OLD" not in cold
                scope2, _, _ = ev2.get_extra("_companion_living_binding")
                assert scope2 != scope
        finally:
            resume.set()
            await asyncio.wait_for(_flush(cache), 5)
        if change == "switch":
            assert cancelled.is_set() and len(loads) == 1
            assert cache.peek(scope, time.time()) is None
            assert "OWNER_NEW_PINE" in cache.peek(scope2, time.time()).digest_text
            _, view = await _consumer(ctx, "623", owner=OTHER_OWNER)
            assert (
                "记忆余韵" in view
                and "OWNER_NEW_PINE" in view
                and "OWNER_OLD" not in view
            ), view
            after = _stored(soul)
            assert after[_key()] == before[_key()]
            assert "OWNER_OLD" not in str(after[_key(owner=OTHER_OWNER)])
            assert "OWNER_NEW_PINE" in after[_key(owner=OTHER_OWNER)][0]
        else:
            snapshot = cache.peek(scope, time.time())
            assert snapshot and "OWNER_OLD_PEAR" in snapshot.digest_text, loads
            ev3, view = await _consumer(ctx, "615")
            assert "记忆余韵" in view and "OWNER_OLD_PEAR" in view
            after = _stored(soul)
            if change == "revoke":
                assert len(loads) >= 2
                assert "OWNER_OLD_PLUM" not in snapshot.digest_text
                assert "OWNER_OLD_PLUM" not in view
                assert all(
                    ref[1] != "611"
                    for ref in ev3.get_extra("_companion_living_source_deps")
                )
                assert (
                    "OWNER_OLD_PLUM" not in after[_key()][0]
                    and "OWNER_OLD_PEAR" in after[_key()][0]
                )
                deps = json.loads(after[_key()][1])["_deps"]["memory_refs"]
                assert {ref["message_id"] for ref in deps} == {"612"}
            else:
                assert len(loads) == 1 and "OWNER_OLD_PLUM" in view
                assert before == after
        assert not wire.sends


@pytest.mark.asyncio
async def test_dream_bound_to_authorized_owner(tmp_path, monkeypatch):
    """A dream from a revoked or different QQ private message cannot survive a refresh."""
    from unittest.mock import AsyncMock

    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, wire, _, _):
        ctx = scheduler.context
        cache = ctx.companion_hooks.owner_living_cache
        soul = ctx.companion_soul
        soul.context = ctx
        event = await _turn(ctx, "630", "去桔梗湾折纸船", remember=True)
        await _turn(ctx, "631", "逛书店", owner=OTHER_OWNER, remember=True)
        dream = {
            "title": "桔梗湾的飞船",
            "narrative": "我在桔梗湾把一张纸折成了一条小船，风把它吹到了云上，变成了一片紫色的小岛。我们一起坐着小船从月亮背后绕了一圈，海鸥在天边追着星星。",
            "atmosphere_tags": ["桔梗湾", "折纸"],
        }
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=dream))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        result = await soul.dream_now(
            persona_id=PERSONA, domain=_domain(), now_ts=time.time()
        )
        assert result and result["is_dream"] and result["source_memory_ids"], result
        await _consumer(ctx, "632")
        await _flush(cache)
        _, view = await _consumer(ctx, "633")
        assert "桔梗湾的飞船" in view, view
        ctx.companion_configuration["identity"]["owner_ids"] = [OTHER_OWNER]
        await _consumer(ctx, "634", owner=OTHER_OWNER)
        await _flush(cache)
        _, other = await _consumer(ctx, "635", owner=OTHER_OWNER)
        assert "桔梗湾" not in other and "紫色的小岛" not in other, other
        ctx.companion_configuration["identity"]["owner_ids"] = [OWNER_ID]
        await _consumer(ctx, "636")
        await _flush(cache)
        _, own = await _consumer(ctx, "637")
        assert "桔梗湾的飞船" in own, own
        await ctx.sources.record(
            SourceObservation(ctx.sources._scope(event), "630", "revoke")
        )
        await _consumer(ctx, "638")
        await _flush(cache)
        _, after = await _consumer(ctx, "639")
        assert "桔梗湾" not in after and "紫色的小岛" not in after, after
        assert not wire.sends


@pytest.mark.asyncio
async def test_recovery_with_same_qq_window_but_three_distinct_conversations(
    tmp_path, monkeypatch
):
    """#05. A background repair can only advance the previously selected account's receipt."""
    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, wire, _, store):
        ctx = scheduler.context
        manager = ctx.conversation_manager
        ctx.companion.persona_id = None
        ctx.persona_manager.default_persona_id = DEFAULT
        ctx.persona_manager.selected_default_persona = SimpleNamespace(
            persona_id=PERSONA
        )
        umo = f"default:FriendMessage:{OWNER_ID}"
        conversations = {}
        for n, (bot, persona) in enumerate(
            ((SELF_ID, PERSONA), (OTHER_BOT, PERSONA), (SELF_ID, DEFAULT))
        ):
            await _turn(
                ctx, str(561 + n), "夜间问候", bot=bot, persona=persona, remember=True
            )
            cid = await manager.new_conversation(umo, "default", persona_id=persona)
            conversations[n] = cid
            assert store.record_share_receipt(
                persona,
                f"receipt:{n}",
                dm_scope=json.dumps(
                    ["aiocqhttp", "default", bot, "FriendMessage", OWNER_ID],
                    separators=(",", ":"),
                ),
                protocol_message_id=str(580 + n),
                target_cid=cid,
                umo=umo,
                text_out=f"FOR_{n}",
            )

        async def history(index):
            conv = await manager.get_conversation(umo, conversations[index])
            return json.loads(conv.history or "[]")

        assert await manager.get_curr_conversation_id(umo) == conversations[2]
        wire._wsr_api_clients = {OTHER_BOT: object()}
        assert await scheduler.reconcile_unrecorded_owner_shares() == 1
        claim = await history(1)
        assert len(claim) == 1 and claim[0]["content"][0]["text"] == "FOR_1"
        assert claim[0]["_source_binding"]["source_refs"][0][0] == "581"
        assert not await history(0) and not await history(2)
        assert not store.get_share_receipt(DEFAULT, "receipt:2")["history_recorded"]
        wire._wsr_api_clients = {SELF_ID: object()}
        assert await scheduler.reconcile_unrecorded_owner_shares() == 1
        assert await scheduler.reconcile_unrecorded_owner_shares() == 0
        first = await history(0)
        assert len(first) == 1 and first[0]["content"][0]["text"] == "FOR_0"
        assert first[0]["_source_binding"]["source_refs"][0][0] == "580"
        assert await history(1) == claim and not await history(2)
        assert await manager.get_curr_conversation_id(umo) == conversations[2]
        assert not store.get_share_receipt(DEFAULT, "receipt:2")["history_recorded"]
        assert not wire.sends


@pytest.mark.asyncio
async def test_rem_exact_submicrosecond_boundary(tmp_path, monkeypatch):
    import math
    from datetime import datetime

    from astrbot.core.companion import memory

    async with owner_runtime(tmp_path, monkeypatch) as (planner, _, _, _):
        ctx = planner.context
        soul = ctx.companion_soul
        soul.context = ctx
        boundary = math.nextafter(float(int(time.time())), math.inf)
        assert datetime.fromtimestamp(boundary).timestamp() < boundary
        clock = [boundary]
        monkeypatch.setattr(memory, "time", SimpleNamespace(time=lambda: clock[0]))
        await _turn(ctx, "631", "EXACT_BOUNDARY", remember=True)
        clock[0] = math.nextafter(boundary, math.inf)
        await _turn(ctx, "632", "FUTURE_BOUNDARY", remember=True)
        rows = await soul._dream_records(boundary, _domain())
        assert "EXACT_BOUNDARY" in str(rows)
        assert "FUTURE_BOUNDARY" not in str(rows)
