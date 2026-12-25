"""Iris V.1 Backend Verification Matrix (P01-P07, T01-T04, L01, R39, Joint Scenarios A & B)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import Message
from astrbot.core.companion import temporal as temporal_mod
from astrbot.core.companion.evidence import _format_memories
from astrbot.core.companion.life import _owner_private_context
from astrbot.core.companion.life_progress import timed_scene, wearable_text
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.companion.memory_references import MemoryReferences
from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.companion.soul.group_radar import GroupRadarFirewall
from astrbot.core.companion.soul.living_snapshot import (
    OwnerLivingSnapshotCache,
    OwnerScope,
)
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.companion.temporal import extract_salient_excerpt, parse_time_intent
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceHead
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
    InternalAgentSubStage,
)
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.source_manager import SourceManager
from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import DeskMriApiMixin
from tests import test_iris_iv_round3_e2e_chain as r3
from tests import test_iris_v1_repros_a02 as a02

TZ = timezone(timedelta(hours=8))
FIXED_NOW = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)


# ---------------------------------------------------------------------------
# P01 (R01, R04): Double normal writes, compression, user edit & deletion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p01_double_write_compression_edit_and_delete(tmp_path: Path):
    db_file = tmp_path / "p01_matrix.db"
    db1 = SQLiteDatabase(str(db_file))
    db2 = SQLiteDatabase(str(db_file))
    await db1.initialize()
    await db2.initialize()
    try:
        cm1 = ConversationManager(db1)
        cm2 = ConversationManager(db2)
        umo = "qq1:FriendMessage:10001"
        cid = await cm1.new_conversation(umo, "qq1", persona_id="default")
        await cm1.update_conversation(umo, cid, history=[{"role": "user", "content": "A0"}])
        snap = await cm1.get_conversation(umo, cid)

        stage1 = InternalAgentSubStage()
        stage1.conv_manager = cm1
        stage2 = InternalAgentSubStage()
        stage2.conv_manager = cm2

        ev1 = a02._make_platform_event("U1", message_id="m-u1")
        ev2 = a02._make_platform_event("U2", message_id="m-u2")
        req1 = ProviderRequest(prompt="U1", session_id="10001", conversation=snap)
        req2 = ProviderRequest(prompt="U2", session_id="10001", conversation=snap)

        # Two normal turns both starting from [A0] with tool call pairs
        msgs1 = [
            Message(role="user", content="A0"),
            Message(role="user", content="U1"),
            Message(role="assistant", content="T1-call"),
            Message(role="tool", content="T1-res", tool_call_id="tc1"),
            Message(role="assistant", content="R1"),
        ]
        msgs2 = [
            Message(role="user", content="A0"),
            Message(role="user", content="U2"),
            Message(role="assistant", content="R2"),
        ]
        await stage1._save_to_history(
            ev1, req1, LLMResponse(role="assistant", completion_text="R1"), msgs1, None, canonical_prefix_length=1
        )
        await stage2._save_to_history(
            ev2, req2, LLMResponse(role="assistant", completion_text="R2"), msgs2, None, canonical_prefix_length=1
        )
        row = await db1.get_conversation_by_id(cid)
        texts = [m.get("content") for m in (row.content or [])]
        assert texts == ["A0", "U1", "T1-call", "T1-res", "R1", "U2", "R2"]

        # Compression happens while an older turn is in flight: old full text must NOT resurrect
        cid_comp = await cm1.new_conversation(umo, "qq1", persona_id="default")
        await cm1.update_conversation(
            umo,
            cid_comp,
            history=[
                {"role": "user", "content": "OLD-1"},
                {"role": "assistant", "content": "OLD-2"},
            ],
        )
        snap_comp = await cm1.get_conversation(umo, cid_comp)
        await cm2.update_conversation(
            umo,
            cid_comp,
            history=[{"role": "assistant", "content": "SUMMARY-OF-OLD"}],
        )
        req_comp = ProviderRequest(prompt="NEW-U", session_id="10001", conversation=snap_comp)
        msgs_comp = [
            Message(role="user", content="OLD-1"),
            Message(role="assistant", content="OLD-2"),
            Message(role="user", content="NEW-U"),
            Message(role="assistant", content="NEW-A"),
        ]
        await stage1._save_to_history(
            ev1,
            req_comp,
            LLMResponse(role="assistant", completion_text="NEW-A"),
            msgs_comp,
            None,
            canonical_prefix_length=2,
        )
        row_comp = await db1.get_conversation_by_id(cid_comp)
        comp_texts = [m.get("content") for m in (row_comp.content or [])]
        assert comp_texts == ["SUMMARY-OF-OLD", "NEW-U", "NEW-A"]
        assert "OLD-1" not in comp_texts and "OLD-2" not in comp_texts

        # Deleted conversation during turn must NEVER resurrect
        await db2.delete_conversation(cid_comp)
        await stage1._save_to_history(
            ev1,
            req_comp,
            LLMResponse(role="assistant", completion_text="AFTER-DEL"),
            msgs_comp,
            None,
            canonical_prefix_length=2,
        )
        assert await db1.get_conversation_by_id(cid_comp) is None
    finally:
        await db1.engine.dispose()
        await db2.engine.dispose()


# ---------------------------------------------------------------------------
# P02 (R02, R03, R07) & P03 (R05, R06): Receipt binding, replay, account switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p02_receipt_bound_to_original_cid_and_restart_reconcile(tmp_path: Path):
    db = SQLiteDatabase(str(tmp_path / "p02.db"))
    await db.initialize()
    soul_store = SoulStateStore(tmp_path / "p02_soul.db")
    try:
        cm = ConversationManager(db)
        umo = "qq1:FriendMessage:10001"
        cid_x = await cm.new_conversation(umo, "qq1", persona_id="default")
        await cm.update_conversation(umo, cid_x, history=[{"role": "user", "content": "hi in X"}])
        cid_y = await cm.new_conversation(umo, "qq1", persona_id="persona-y")
        await cm.switch_conversation(umo, cid_y)

        ctx = SimpleNamespace(
            conversation_manager=cm,
            companion_soul=SimpleNamespace(store=soul_store),
            sources=SourceManager(db),
            companion=SimpleNamespace(persona_id="default", database=db),
        )
        sched = HostProactiveSchedule(ctx)
        parts = ["aiocqhttp", "qq1", "bot-A", "default", "FriendMessage", "10001"]

        # Record into original bound cid_x even though current active conversation is now cid_y
        await sched._record_owner_share_context(
            parts=parts,
            owner_id="10001",
            persona_id="default",
            text_out="梅花画完啦",
            protocol_message_id="pm-777",
            delivery_intent_id="imp-plum-1",
            target_cid=cid_x,
            allow_create_first_contact=False,
        )
        # Replay the same receipt while cid_y is active: must NOT pollute cid_y or duplicate in cid_x
        await sched._record_owner_share_context(
            parts=parts,
            owner_id="10001",
            persona_id="default",
            text_out="梅花画完啦",
            protocol_message_id="pm-777",
            delivery_intent_id="imp-plum-1",
            target_cid=None,
            allow_create_first_contact=False,
        )
        conv_x = await db.get_conversation_by_id(cid_x)
        conv_y = await db.get_conversation_by_id(cid_y)
        assert sum("梅花画完啦" in json.dumps(m, ensure_ascii=False) for m in (conv_x.content or [])) == 1
        assert all("梅花画完啦" not in json.dumps(m, ensure_ascii=False) for m in (conv_y.content or []))

        # Original conversation deleted before receipt write: must NOT recreate X or write into Y
        cid_del = await cm.new_conversation(umo, "qq1", persona_id="default")
        await db.delete_conversation(cid_del)
        await sched._record_owner_share_context(
            parts=parts,
            owner_id="10001",
            persona_id="default",
            text_out="删除后的分享",
            protocol_message_id="pm-888",
            delivery_intent_id="imp-del-1",
            target_cid=cid_del,
            allow_create_first_contact=False,
        )
        assert await db.get_conversation_by_id(cid_del) is None
        conv_y_after = await db.get_conversation_by_id(cid_y)
        assert all("删除后的分享" not in json.dumps(m, ensure_ascii=False) for m in (conv_y_after.content or []))

        # Crash between receipt acceptance and history write -> reconcile backfills cid_x with 0 sends
        ev_store = VitalityEventStore(soul_store.db_path)
        dm_scope = a02._dm_scope("qq1", "bot-A", "10001")
        ev_store.record_share_receipt(
            "default",
            "imp-crash-1",
            dm_scope=dm_scope,
            protocol_message_id="pm-999",
            target_cid=cid_x,
            umo=umo,
            text_out="重启补账分享",
            now_ts=time.time(),
        )
        reconciled = await sched.reconcile_unrecorded_owner_shares("default")
        assert reconciled == 1
        conv_x_rec = await db.get_conversation_by_id(cid_x)
        assert sum("重启补账分享" in json.dumps(m, ensure_ascii=False) for m in (conv_x_rec.content or [])) == 1
        assert await sched.reconcile_unrecorded_owner_shares("default") == 0
    finally:
        soul_store.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_p03_account_switch_and_provider_disable_during_generation(tmp_path: Path, monkeypatch):
    soul_store = SoulStateStore(tmp_path / "p03_soul.db")
    ev_store = VitalityEventStore(soul_store.db_path)
    now_dt = datetime(2026, 12, 16, 15, 0, tzinfo=TZ)
    ev_store.record_shareable_fact(
        LifeFact(
            event_id="art:plum-1",
            persona_id="default",
            occurred_at_utc=now_dt.timestamp() - 60,
            kind="drawing_done",
            source_ref="draw:plum",
            safe_label="画完了一幅寒梅雪景图",
        )
    )
    ev_store.record_shareable_fact(
        LifeFact(
            event_id="art:plum-2",
            persona_id="default",
            occurred_at_utc=now_dt.timestamp() - 30,
            kind="music_played",
            source_ref="music:2",
            safe_label="听了一首钢琴曲",
        )
    )

    domain_state = [a02._dm_domain("qq1", "bot-A", "default", "10001")]
    permitted_state = [True]
    sent_calls = []

    async def _call_action(action, **kwargs):
        sent_calls.append((action, kwargs))
        return {"status": "ok", "retcode": 0, "data": {"message_id": "9001"}}

    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="qq1", name="aiocqhttp"),
        bot=SimpleNamespace(call_action=_call_action, _wsr_api_clients={"bot-A": object()}),
    )
    ctx = SimpleNamespace(
        companion=SimpleNamespace(persona_id="default", database=None),
        companion_soul=SimpleNamespace(store=soul_store),
        companion_configuration={"proactive": {"enabled": True, "owner_share_enabled": True}},
        platform_manager=SimpleNamespace(platform_insts=[platform]),
        get_config=lambda _origin=None: {"provider_settings": {"enable": True}},
    )

    # Case 1: bot-A -> bot-B switch mid-generation
    async def _gen_switch_account(**_kwargs):
        domain_state[0] = a02._dm_domain("qq1", "bot-B", "default", "10001")
        platform.bot._wsr_api_clients = {"bot-B": object()}
        return "刚画完梅花图给你看"

    sched = HostProactiveSchedule(ctx, llm_call=_gen_switch_account)
    monkeypatch.setattr(sched, "_local_now", lambda: now_dt)
    monkeypatch.setattr(
        "astrbot.core.companion.proactive_schedule.resolve_owner_rem_domain",
        AsyncMock(side_effect=lambda *_a, **_kw: domain_state[0]),
    )
    res1 = await sched._maybe_run_owner_share(
        sched._config(),
        now_dt,
        platform=platform,
        account="bot-A",
        provider_ids=["p1"],
    )
    assert res1 is not None and res1["status"] in {"blocked", "not_sent"}
    assert len(sent_calls) == 0

    # Case 2: session provider disabled mid-generation -> must return not_sent (NEVER uncertain) and 0 sends
    domain_state[0] = a02._dm_domain("qq1", "bot-A", "default", "10001")
    platform.bot._wsr_api_clients = {"bot-A": object()}

    async def _gen_disable_provider(**_kwargs):
        permitted_state[0] = False
        return "刚听了一首曲子"

    sched2 = HostProactiveSchedule(ctx, llm_call=_gen_disable_provider)
    sched2.database = object()
    monkeypatch.setattr(sched2, "_local_now", lambda: now_dt)
    monkeypatch.setattr(sched2, "_permitted", AsyncMock(side_effect=lambda _o: permitted_state[0]))
    res2 = await sched2._maybe_run_owner_share(
        sched2._config(),
        now_dt,
        platform=platform,
        account="bot-A",
        provider_ids=["p1"],
    )
    assert res2 is not None and res2["status"] == "not_sent"
    assert res2.get("reason") == "not_permitted"
    assert len(sent_calls) == 0
    soul_store.close()


# ---------------------------------------------------------------------------
# P04 (R10): In-flight race + positive control (recall A, keep B)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p04_inflight_recall_blocks_publish_and_keeps_other_memory(tmp_path: Path):
    cache = OwnerLivingSnapshotCache()
    scope = OwnerScope("inst", "qq1", "10001", 1, a02._dm_domain("qq1", "bot-A", "default", "10001"))
    cache.activate(scope)
    read_started = asyncio.Event()
    allow_return = asyncio.Event()
    call_count = [0]

    async def _loader():
        call_count[0] += 1
        if call_count[0] == 1:
            read_started.set()
            await allow_return.wait()
            return {
                "digest_text": "已撤回的A | 保留的B",
                "digest_valid_until": time.time() + 3600,
                "digest_deps": ((a02._dm_scope("qq1", "bot-A", "10001"), "SRC-A", "rev-a"),),
                "updated_at_ts": time.time(),
            }
        return {
            "digest_text": "保留的B",
            "digest_valid_until": time.time() + 3600,
            "digest_deps": ((a02._dm_scope("qq1", "bot-A", "10001"), "SRC-B", "rev-b"),),
            "updated_at_ts": time.time(),
        }

    cache.schedule_refresh(scope, _loader)
    await asyncio.wait_for(read_started.wait(), timeout=2.0)
    # Recall happens AFTER loader read DB but BEFORE loader returns to publish
    cache.notify_source_revoked(a02._dm_scope("qq1", "bot-A", "10001"), "SRC-A")
    allow_return.set()
    for task in list(cache._tasks):
        await task

    snap = cache.peek(scope, time.time())
    assert snap is not None
    assert "已撤回的A" not in (snap.digest_text or "")
    assert "保留的B" in (snap.digest_text or "")
    await cache.close()


# ---------------------------------------------------------------------------
# P05 (R12, R13, R14): Revision 1->2, cancel by another entry, reopen, unrelated msg
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p05_digest_revision_cancellation_reopen_and_unrelated_stability(tmp_path: Path):
    db = SQLiteDatabase(str(tmp_path / "p05.db"))
    await db.initialize()
    soul_store = SoulStateStore(tmp_path / "p05_soul.db")
    dm_domain = a02._dm_domain("qq1", "bot-A", "default", "10001")
    dm_scope = a02._dm_scope("qq1", "bot-A", "10001")
    now_ts = FIXED_NOW.timestamp()
    dream_calls = [0]

    ctx = SimpleNamespace(
        companion=SimpleNamespace(database=db, journal=None),
        companion_configuration={"capabilities": {"memory": True}, "memory": {}},
    )
    soul = SoulService(store=soul_store, context=ctx)

    async def _fake_dream(payload, *, now):
        dream_calls[0] += 1
        return {"title": "梦卡", "narrative": "星光梦", "tags": ["dream"]}

    soul._generate_dream = _fake_dream
    try:
        r1 = await a02._seed_native_source_and_memory(
            db, domain=dm_domain, scope=dm_scope, entry_id="MEM-COLOR",
            source_id="S-COLOR", content="蓝色书签", created_at=now_ts - 300,
        )
        await r3._add_native_source(
            db, dm_scope, source_id="S-TEA", sender_id="10001", text="周末要去茶馆", occurred_at=now_ts - 240,
        )
        async with db.get_db() as session:
            rev_tea = (await session.get(SourceHead, (dm_scope, "S-TEA"))).revision
        await r3._add_memory(
            db, dm_domain, entry_id="MEM-TEA",
            payload={
                "memory_type": "commitment",
                "content": "周末要去茶馆",
                "continuity_status": "open",
                "_continuity_key": "plan:teahouse",
                "subject_id": "10001",
                "importance": 0.9,
            },
            source_id="S-TEA", source_rev=rev_tea, created_at=now_ts - 240,
        )
        await a02._seed_native_source_and_memory(
            db, domain=dm_domain, scope=dm_scope, entry_id="MEM-VANILLA",
            source_id="S-VAN", content="保留香草", created_at=now_ts - 180,
        )

        built = await soul.maybe_run_sleep_cycle(persona_id="default", domain=dm_domain, now_ts=now_ts)
        assert built["state"] == "built"
        assert "蓝色书签" in built["digest_text"] and "茶馆" in built["digest_text"] and "保留香草" in built["digest_text"]
        assert dream_calls[0] == 1

        # 1) Unrelated new message must NOT invalidate digest
        await a02._seed_native_source_and_memory(
            db, domain=dm_domain, scope=dm_scope, entry_id="MEM-UNRELATED",
            source_id="S-UNREL", content="普通闲聊一句", created_at=now_ts - 120,
        )
        d_same = await soul.get_frozen_digest(persona_id="default", domain=dm_domain, viewer_scope="owner_private", now_ts=now_ts + 1)
        assert d_same is not None and d_same["digest_hash"] == built["digest_hash"]

        # 2) Same memory revision 1 -> 2 (blue -> red)
        async with db.get_db() as session:
            head = await session.get(CompanionHead, (dm_domain, "memory", "MEM-COLOR"))
            head.revision = 2
            session.add(
                CompanionRevision(
                    domain=dm_domain, kind="memory", entry_id="MEM-COLOR", revision=2,
                    payload=json.dumps({"memory_type": "event", "content": "红色书签", "importance": 0.9}, ensure_ascii=False),
                    source_refs=json.dumps([{"message_id": "S-COLOR", "revision": r1}]),
                    created_at=now_ts - 90,
                )
            )
            await session.commit()
        d_red = await soul.get_frozen_digest(persona_id="default", domain=dm_domain, viewer_scope="owner_private", now_ts=now_ts + 2)
        assert d_red is not None and "红色书签" in d_red["digest_text"] and "蓝色书签" not in d_red["digest_text"]
        assert "保留香草" in d_red["digest_text"]
        assert dream_calls[0] == 1  # zero extra dreams

        # 3) Different entry sharing _continuity_key cancels teahouse
        await r3._add_native_source(
            db, dm_scope, source_id="S-TEA-CANCEL", sender_id="10001", text="茶馆取消不去了", occurred_at=now_ts - 60,
        )
        async with db.get_db() as session:
            rev_cancel = (await session.get(SourceHead, (dm_scope, "S-TEA-CANCEL"))).revision
        await r3._add_memory(
            db, dm_domain, entry_id="MEM-TEA-CANCEL",
            payload={
                "memory_type": "commitment",
                "content": "茶馆取消不去了",
                "continuity_status": "cancelled",
                "_continuity_key": "plan:teahouse",
                "subject_id": "10001",
                "importance": 0.95,
            },
            source_id="S-TEA-CANCEL", source_rev=rev_cancel, created_at=now_ts - 60,
        )
        d_cancel = await soul.get_frozen_digest(persona_id="default", domain=dm_domain, viewer_scope="owner_private", now_ts=now_ts + 3)
        assert d_cancel is not None and "茶馆" not in d_cancel["digest_text"] and "红色书签" in d_cancel["digest_text"] and "保留香草" in d_cancel["digest_text"]
        assert dream_calls[0] == 1

        # 4) Re-open with a new entry under the same _continuity_key
        await r3._add_native_source(
            db, dm_scope, source_id="S-TEA-REOPEN", sender_id="10001", text="重新约下周去新茶馆", occurred_at=now_ts - 10,
        )
        async with db.get_db() as session:
            rev_reopen = (await session.get(SourceHead, (dm_scope, "S-TEA-REOPEN"))).revision
        await r3._add_memory(
            db, dm_domain, entry_id="MEM-TEA-REOPEN",
            payload={
                "memory_type": "commitment",
                "content": "重新约下周去新茶馆",
                "continuity_status": "open",
                "_continuity_key": "plan:teahouse",
                "subject_id": "10001",
                "importance": 0.95,
            },
            source_id="S-TEA-REOPEN", source_rev=rev_reopen, created_at=now_ts - 10,
        )
        d_reopen = await soul.get_frozen_digest(persona_id="default", domain=dm_domain, viewer_scope="owner_private", now_ts=now_ts + 4)
        assert d_reopen is not None and "新茶馆" in d_reopen["digest_text"]
        assert "周末要去茶馆" not in d_reopen["digest_text"]
        assert dream_calls[0] == 1
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# P06 (R15): Quiet-hours account isolation with zero network
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p06_quiet_hours_rejects_old_account_with_zero_network(tmp_path: Path):
    db = SQLiteDatabase(str(tmp_path / "p06.db"))
    await db.initialize()
    try:
        old_domain = a02._dm_domain("qq1", "bot-OLD", "default", "10001")
        old_scope = a02._dm_scope("qq1", "bot-OLD", "10001")
        await a02._seed_native_source_and_memory(
            db, domain=old_domain, scope=old_scope, entry_id="M-OLD",
            source_id="S-OLD", content="旧账号私密记录", created_at=FIXED_NOW.timestamp() - 60,
        )
        resolve_mock = AsyncMock(return_value=(object(), "bot-NEW"))

        class _Journal:
            async def find_owner_diary_domains(self):
                return [old_domain]

        # Config points to bot-NEW while DB only has bot-OLD and quiet hours forbid network resolve
        ctx = SimpleNamespace(
            companion=SimpleNamespace(database=db, journal=_Journal()),
            companion_configuration={"capabilities": {"memory": True}, "memory": {}},
            companion_configured_actions=SimpleNamespace(resolve_account=resolve_mock),
            platform_manager=SimpleNamespace(platform_insts=[]),
            get_config=lambda _o=None: {"platform": [{"id": "qq1", "type": "aiocqhttp", "self_id": "bot-NEW"}]},
        )
        res, _ = await _owner_private_context(
            ctx, FIXED_NOW.date().isoformat(), (FIXED_NOW - timedelta(days=1)).date().isoformat(),
            FIXED_NOW, {}, allow_account_resolve=False,
        )
        assert res == {}
        resolve_mock.assert_not_awaited()
    finally:
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# P07 (R16, R17): Group radar same-text distinct IDs & same-ID revision replace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p07_group_radar_distinct_ids_and_same_id_revision(tmp_path: Path):
    store = SoulStateStore(tmp_path / "p07_radar.db")
    try:
        radar = GroupRadarFirewall(store)
        sc = '["aiocqhttp","qq1","bot-A","GroupMessage","22"]'
        # Two different message IDs with identical text -> both retained
        await radar.ingest_group_moment(
            persona_id="default", is_owner_private=False, scope_kind="group",
            group_id="22", group_name="群22", raw_summary="周末去西湖拍枫叶啦",
            source_event_id="M1", source_scope=sc, source_revision="rev1",
        )
        await radar.ingest_group_moment(
            persona_id="default", is_owner_private=False, scope_kind="group",
            group_id="22", group_name="群22", raw_summary="周末去西湖拍枫叶啦",
            source_event_id="M2", source_scope=sc, source_revision="rev2",
        )
        rows = await radar.read_for_dm_entries(persona_id="default", viewer_is_owner_private=True)
        assert len(rows) == 2

        # Same message ID M1 revised to cancelled -> replaces M1 in place (no duplicate old M1)
        await radar.ingest_group_moment(
            persona_id="default", is_owner_private=False, scope_kind="group",
            group_id="22", group_name="群22", raw_summary="周末去西湖拍枫叶啦，但已取消",
            source_event_id="M1", source_scope=sc, source_revision="rev1-b",
        )
        rows_after = await radar.read_for_dm_entries(persona_id="default", viewer_is_owner_private=True)
        assert len(rows_after) == 2
        summaries = [r["summary_text"] for r in rows_after]
        assert any("但已取消" in s for s in summaries)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# T01 (R18, R19, R20), T02 (R21, R22), T03 (R23, R24), T04 (R25-R27)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t01_queued_before_midnight_prepared_after_midnight(tmp_path: Path, monkeypatch):
    """T01: Message occurred 16th 23:59, first prepared 17th 00:01 -> '昨天' must resolve 15th, '今天下午' 16th."""
    dec16_2359 = datetime(2026, 12, 16, 23, 59, tzinfo=TZ)
    dec17_0001 = datetime(2026, 12, 17, 0, 1, tzinfo=TZ)
    clock = [dec17_0001]

    class _AfterMidnightClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(temporal_mod, "datetime", _AfterMidnightClock)
    monkeypatch.setattr(r3, "FIXED_NOW", dec16_2359)  # source occurred_at = Dec 16 23:59

    db, ctx, _mgr, hooks, scope, domain, _ = await r3._build_real_stack(tmp_path)
    try:
        res_yest = await r3._run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id="Q-QUEUE-YEST", query_text="昨天下午我们聊了什么", prior_contexts=[],
        )
        assert "雨伞修补" in res_yest["initial_evidence"]
        assert "银杏叶标本" not in res_yest["initial_evidence"]

        res_today = await r3._run_real_turn(
            db=db, ctx=ctx, hooks=hooks, scope=scope, domain=domain,
            message_id="Q-QUEUE-TODAY", query_text="今天下午聊了什么", prior_contexts=[],
        )
        assert "银杏叶标本" in res_today["initial_evidence"]
    finally:
        await db.engine.dispose()


def test_t02_t03_t04_l01_matrix():
    # T02: proposal vs execution
    i_prop = parse_time_intent("今天下午新约了什么", now=FIXED_NOW)
    assert i_prop.target_mode == "recorded" and i_prop.display_start == "2026-12-16"

    i_exec = parse_time_intent("明天下午有什么安排", now=FIXED_NOW)
    assert i_exec.active and i_exec.target_mode == "scheduled" and i_exec.display_start == "2026-12-17"

    i_dec19 = parse_time_intent("12月19日有什么计划", now=FIXED_NOW)
    assert i_dec19.active and i_dec19.target_mode == "scheduled" and i_dec19.display_start == "2026-12-19"

    # T03: colloquial negation + confirmation + excluded-day bare period
    i_mis = parse_time_intent("12月13日聊的，别误会成12月16日", now=FIXED_NOW)
    assert i_mis.active and i_mis.display_start == "2026-12-13"

    i_rhet = parse_time_intent("不是说12月16日见吗？", now=FIXED_NOW)
    assert i_rhet.active and i_rhet.display_start == "2026-12-16"

    i_not_today = parse_time_intent("不是今天，下午我们聊了什么", now=FIXED_NOW, context_text="今天天气真好")
    assert not i_not_today.active
    assert "2026-12-16" in i_not_today.excluded_days

    # T03 partial missing window formatting
    formatted = _format_memories(
        [{"memory_type": "event", "content": "16日下午银杏标本", "memory_id": "M16", "revision": 1}],
        empty_time_window={"label": "12月12日下午 与 12月16日下午", "missing_windows": ["2026-12-12下午"]},
    )
    assert "银杏标本" in formatted and "2026-12-12下午" in formatted and "暂无对应记忆记录" in formatted

    # T04: position sweep + reschedule followed by cancellation
    for pos_name, prefix_n, suffix_n in [
        ("start", 0, 50),
        ("quarter", 12, 38),
        ("middle", 25, 25),
        ("three_quarters", 38, 12),
        ("end", 50, 0),
    ]:
        text = ("相关说明。" * prefix_n) + "最后改到南岸。" + ("相关说明。" * suffix_n)
        ex = extract_salient_excerpt(text, 120)
        assert "南岸" in ex, f"Lost mid correction at {pos_name}: {ex}"

    double_change = "约好北湖见面。" + ("相关说明。" * 20) + "最后改到南岸。" + ("相关说明。" * 20) + "还是不去了。" + ("相关说明。" * 20)
    ex2 = extract_salient_excerpt(double_change, 140)
    assert "还是不去了" in ex2

    # L01 (R29): clean outfit/pose separation without residue or damaging print patterns
    assert wearable_text("睡裙，双腿依然埋在毯子里") == "睡裙"
    assert wearable_text("白毛衣（图案是猫坐在月亮上）") == "白毛衣（图案是猫坐在月亮上）"

    # L01 (R28): elapsed time without explicit completion stays needs_update, never fabricated done
    plated_at = datetime(2026, 12, 16, 18, 40, tzinfo=TZ)
    st = {
        "current_activity": "刚装盘准备吃晚饭",
        "activity_started_at": plated_at.isoformat(),
        "activity_progress": {"activity": "刚装盘准备吃晚饭", "started_at": plated_at.isoformat(), "duration_seconds": 1200},
    }
    at_1858 = timed_scene(st, datetime(2026, 12, 16, 18, 58, tzinfo=TZ))
    assert at_1858["activity_timing"]["status"] == "estimated"
    at_1906 = timed_scene(st, datetime(2026, 12, 16, 19, 6, tzinfo=TZ))
    assert at_1906["activity_timing"]["status"] == "needs_update"
    assert at_1906["current_activity"] == ""


def test_r39_short_temp_filename_for_deep_paths(tmp_path: Path):
    """R39: _write_media writes cleanly using a short unique temp filename."""
    deep = tmp_path / "a" / "b" / "c" / "desk_media"
    target = deep / ("f" * 64 + ".png")
    payload = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    DeskMriApiMixin._write_media(target, payload)
    assert target.exists() and target.read_bytes() == payload
    assert list(deep.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# Joint Scenario A (甲): Cross-midnight reschedule + revocation on refresh
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_joint_scenario_a_midnight_reschedule_and_revocation(tmp_path: Path, monkeypatch):
    """Joint A: 16th 23:59 asks about tomorrow afternoon -> 17th 00:01 first prepare hits Nan'an;
    after revoking the reschedule source and refreshing, Nan'an is purged and old 16th North Lake
    is NOT falsely promoted as a 17th confirmed commitment."""
    dec16_2359 = datetime(2026, 12, 16, 23, 59, tzinfo=TZ)
    dec17_0001 = datetime(2026, 12, 17, 0, 1, tzinfo=TZ)
    clock = [dec17_0001]

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(temporal_mod, "datetime", _Clock)
    monkeypatch.setattr(r3, "FIXED_NOW", dec16_2359)

    db, ctx, _mgr, hooks, scope, domain, _ = await r3._build_real_stack(tmp_path)
    try:
        res = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-JOINT-A",
            query_text="明天下午是不是还去北湖",
            prior_contexts=[],
        )
        assert "MEM-PLAN-RESCHED" in res["initial_memory_ids"]
        assert "南岸" in res["initial_evidence"]

        # Revoke the reschedule source and run controlled refresh
        async with db.get_db() as session:
            head = await session.get(SourceHead, (scope, "SRC-PLAN-RESCHED"))
            assert head is not None
            head.allowed = False
            await session.commit()

        # Re-run turn with same Dec-16 23:59 occurrence after revocation
        res_after = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=scope,
            domain=domain,
            message_id="Q-JOINT-A-AFTER",
            query_text="明天下午是不是还去北湖",
            prior_contexts=[],
        )
        assert "MEM-PLAN-RESCHED" not in res_after["initial_memory_ids"]
        assert "南岸" not in res_after["initial_evidence"]
        assert "MEM-PLAN-ORIG" not in res_after["initial_memory_ids"]
    finally:
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# Joint Scenario B (乙) & L02 (R30): Late share + switch + recall + friend privacy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_joint_scenario_b_late_share_switch_and_recall_and_l02_privacy(tmp_path: Path, monkeypatch):
    """Joint B + L02: Plum artwork share concurrent with normal chat B, switch to Y, recall,
    plus strict owner-private isolation vs non-owner friend turn."""
    monkeypatch.setattr("astrbot.core.companion_hooks.get_astrbot_root", lambda: str(tmp_path))
    db = SQLiteDatabase(str(tmp_path / "joint_b.db"))
    await db.initialize()
    soul_store = SoulStateStore(tmp_path / "joint_b_soul.db")
    sources = SourceManager(db)
    cm = ConversationManager(db)

    async def read_source(message_id: str, *, event=None, revision=None):
        return await sources.read(event, message_id, revision=revision)

    ctx = SimpleNamespace(
        db=db,
        _db=db,
        sources=sources,
        read_source=read_source,
        conversation_manager=cm,
        platform_state=None,
        companion_configuration={
            "identity": {"owner_ids": ["10001"]},
            "memory": {
                "enabled": True,
                "scope_control": {"private_recall_enabled": True, "group_recall_enabled": True},
                "memory_injection": {"enabled": True, "max_items": 8, "max_chars": 2400},
                "retrieval": {"mode": "basic", "embedding_enabled": False},
            },
            "life": {"enabled": False, "inject_into_chat": False},
            "proactive": {"enabled": True, "owner_share_enabled": True},
        },
        get_config=lambda _origin=None: {
            "timezone": "Asia/Shanghai",
            "plugin_set": ["*"],
            "provider_settings": {"enable": True},
        },
    )
    mgr = CompanionManager(ctx)
    ctx.companion = mgr
    MemoryReferences(ctx).initialize()
    soul = SoulService(store=soul_store, context=ctx)
    ctx.companion_soul = soul
    hooks = CompanionHooks(ctx)
    ctx.companion_hooks = hooks

    try:
        umo = "qq1:FriendMessage:10001"
        cid_x = await cm.new_conversation(umo, "qq1", persona_id="default")
        await cm.update_conversation(umo, cid_x, history=[{"role": "user", "content": "msg-A"}])
        snap_x = await cm.get_conversation(umo, cid_x)
        cid_y = await cm.new_conversation(umo, "qq1", persona_id="other-p")
        await cm.switch_conversation(umo, cid_y)

        # Normal chat B saves on cid_x while share receipt arrives bound to cid_x after switch to cid_y
        stage = InternalAgentSubStage()
        stage.conv_manager = cm
        ev_b = a02._make_platform_event("chat-B", message_id="m-chat-b")
        req_b = ProviderRequest(prompt="chat-B", session_id="10001", conversation=snap_x)
        await stage._save_to_history(
            ev_b,
            req_b,
            LLMResponse(role="assistant", completion_text="reply-B"),
            [Message(role="user", content="msg-A"), Message(role="user", content="chat-B"), Message(role="assistant", content="reply-B")],
            None,
            canonical_prefix_length=1,
        )
        sched = HostProactiveSchedule(ctx)
        parts = ["aiocqhttp", "qq1", "bot-A", "default", "FriendMessage", "10001"]
        await sched._record_owner_share_context(
            parts=parts,
            owner_id="10001",
            persona_id="default",
            text_out="寒梅雪景图画好啦",
            protocol_message_id="pm-plum-1",
            delivery_intent_id="imp-plum-joint",
            target_cid=cid_x,
        )
        conv_x = await db.get_conversation_by_id(cid_x)
        conv_y = await db.get_conversation_by_id(cid_y)
        ser_x = json.dumps(conv_x.content or [], ensure_ascii=False)
        ser_y = json.dumps(conv_y.content or [], ensure_ascii=False)
        assert "chat-B" in ser_x and "reply-B" in ser_x and "寒梅雪景图画好啦" in ser_x
        assert "寒梅雪景图画好啦" not in ser_y

        # L02 (R30): Non-owner friend turn must NEVER receive owner-private living brief or desk/mood state
        friend_ev = a02._make_platform_event("你好，昨天聊的那本书后来呢？", message_id="FR-1", sender_id="20002")
        await sources.record(SourceManager.freeze(friend_ev))
        friend_req = ProviderRequest(
            prompt="你好，昨天聊的那本书后来呢？",
            session_id="20002",
            contexts=[],
            system_prompt="You are Iris.",
            conversation=SimpleNamespace(cid="cid-friend", history="[]", token_usage=0),
        )
        await hooks.prepare(friend_ev, friend_req)
        friend_prompt = "\n".join(str(getattr(p, "text", p)) for p in friend_req.extra_user_content_parts)
        assert "主人私聊近况" not in friend_prompt
        assert "此刻跨组件见闻" not in friend_prompt
        assert "寒梅雪景图画好啦" not in friend_prompt
    finally:
        await hooks.close()
        await soul.close()
        await db.engine.dispose()
