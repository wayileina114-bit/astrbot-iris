"""Iris V Phase 3 failing reproducers & long end-to-end scenarios (L01-L04 / F12-group, F13, F14).

All tests run in strict isolation using temporary SQLite databases, synthetic IDs,
and mock providers/transports. No real network calls or production DB writes occur.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.companion import temporal as temporal_mod
from astrbot.core.companion.life import _owner_private_context
from astrbot.core.companion.life_progress import wearable_text
from astrbot.core.companion.participation import GroupAdmission, should_join_group
from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.sleep_memory import SleepMemoryEngine
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.provider.entities import LLMResponse
from tests import test_group_participation_context_silent_fix as grp_fix
from tests import test_iris_iv_round3_e2e_chain as r3

TZ = timezone(timedelta(hours=8))
FIXED_NOW = datetime(2026, 12, 16, 20, 0, tzinfo=TZ)


def _domain(platform_id: str, bot_id: str, persona_id: str, owner_id: str) -> str:
    return json.dumps(
        ["aiocqhttp", platform_id, bot_id, persona_id, "FriendMessage", owner_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _scope(platform_id: str, bot_id: str, owner_id: str) -> str:
    return json.dumps(
        ["aiocqhttp", platform_id, bot_id, "FriendMessage", owner_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def _seed_event_memory(
    db: SQLiteDatabase,
    *,
    domain: str,
    scope: str,
    entry_id: str,
    source_id: str,
    source_rev: str,
    content: str,
    created_at: float,
    memory_type: str = "event",
    importance: float = 0.8,
) -> None:
    payload = {
        "memory_type": memory_type,
        "content": content,
        "importance": importance,
        "warmth": 0.6,
    }
    async with db.get_db() as session:
        session.add(
            SourceHead(
                scope=scope,
                source_id=source_id,
                revision=source_rev,
                allowed=True,
                conflicted=False,
            )
        )
        session.add(
            SourceRevision(
                scope=scope,
                source_id=source_id,
                revision=source_rev,
                content=json.dumps({"text": content, "timestamp": created_at}, ensure_ascii=False),
            )
        )
        session.add(
            CompanionHead(
                domain=domain,
                kind="memory",
                entry_id=entry_id,
                revision=1,
                allowed=True,
                updated_at=created_at,
            )
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind="memory",
                entry_id=entry_id,
                revision=1,
                created_at=created_at,
                payload=json.dumps(payload, ensure_ascii=False),
                source_refs=json.dumps([{"message_id": source_id, "revision": source_rev}]),
            )
        )
        await session.commit()


# ---------------------------------------------------------------------------
# F14 (L03): wearable_text must strip scene posture cleanly without fragments
# ---------------------------------------------------------------------------


def test_l03_wearable_text_strips_posture_cleanly_without_fragments_or_losing_prints():
    """F14: posture stripping leaves no dangling '脚还' or '（，', strips '双腿埋在毯子里', keeps prints."""
    assert wearable_text("睡衣，脚还缩在被窝里") == "睡衣"
    assert wearable_text("白毛衣（靠在椅背上，袖口有水渍）") == "白毛衣（袖口有水渍）"
    assert wearable_text("米色针织裙，双腿埋在毯子里") == "米色针织裙"
    # Positive controls: prints & footwear details must remain intact.
    assert "印着坐在月亮上的猫" in wearable_text("浅紫睡裙（印着坐在月亮上的猫），赤足")
    assert "赤足" in wearable_text("浅紫睡裙（印着坐在月亮上的猫），赤足")


# ---------------------------------------------------------------------------
# F13 (L01): 264-char event correction at tail survives life & REM digest budgets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l01_264_char_event_preserves_tail_correction_in_life_and_sleep_digest(
    tmp_path: Path,
):
    """F13: tail correction '最后改到南岸。' in a 264-char event must survive 240/180-char budgets."""
    db = SQLiteDatabase(str(tmp_path / "f13_life.db"))
    await db.initialize()
    soul_store = SoulStateStore(tmp_path / "f13_soul.db")
    try:
        owner_dom = _domain("qq1", "bot-A", "default", "owner-A")
        owner_sc = _scope("qq1", "bot-A", "owner-A")
        long_event = "约好北湖见面。" + ("相关说明。" * 50) + "最后改到南岸。"
        assert len(long_event) == 264

        await _seed_event_memory(
            db,
            domain=owner_dom,
            scope=owner_sc,
            entry_id="mem-264-event",
            source_id="src-264-event",
            source_rev="sha256:rev264",
            content=long_event,
            created_at=FIXED_NOW.timestamp() - 300,
            memory_type="event",
            importance=0.9,
        )

        class _Journal:
            async def find_owner_diary_domains(self):
                return [owner_dom]

        ctx = SimpleNamespace(
            companion=SimpleNamespace(database=db, journal=_Journal()),
            companion_configuration={"capabilities": {"memory": True}, "memory": {}},
        )
        local_ctx, _ = await _owner_private_context(
            ctx,
            FIXED_NOW.date().isoformat(),
            (FIXED_NOW - timedelta(days=1)).date().isoformat(),
            FIXED_NOW,
            {},
        )
        recent = local_ctx.get("recent_memories", [])
        assert recent, "Expected 264-char event in recent_memories"
        assert len(recent[0]["content"]) <= 240
        assert "南岸" in recent[0]["content"], (
            f"Tail correction lost in life recent_memories (240 cap): {recent[0]['content']}"
        )

        rem_ctx, _ = await _owner_private_context(
            ctx,
            FIXED_NOW.date().isoformat(),
            (FIXED_NOW - timedelta(days=1)).date().isoformat(),
            FIXED_NOW,
            {},
            rem_domain=owner_dom,
        )
        rem_records = rem_ctx.get("rem_records", [])
        assert rem_records
        assert len(rem_records[0]["summary"]) <= 240
        assert "南岸" in rem_records[0]["summary"], (
            f"Tail correction lost in rem_records (240 cap): {rem_records[0]['summary']}"
        )

        engine = SleepMemoryEngine(soul_store)
        digest = await engine.compile_memory_digest(
            persona_id="default",
            domain=owner_dom,
            records=rem_records,
            scope_tag="owner_private",
            now_ts=FIXED_NOW.timestamp(),
        )
        assert digest is not None
        assert "南岸" in digest["digest_text"], (
            f"Tail correction lost in sleep digest (180 cap): {digest['digest_text']}"
        )
    finally:
        soul_store.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# F12-group (L02): Group judge input preserves tail '已取消' & '不要插话'
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l02_group_judge_excerpt_preserves_tail_cancel_and_do_not_interrupt():
    """F12-group: 120/320 char budgets in should_join_group must preserve tail conclusions."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from astrbot.core.db.po import SQLModel

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    fake_db = grp_fix._FakeDB(factory)

    try:
        scope = '["aiocqhttp","default","42","GroupMessage","123"]'
        quote_text = "猫猫的旧计划" + ("说明" * 100) + "已取消"
        cur_text = ("这是群友的发言。" * 52) + "不要插话"
        assert len(quote_text) > 120 and len(cur_text) > 320

        records = {
            ("0", "r"): {
                "state": "available",
                "source_kind": "platform_message",
                "sender_id": "42",
                "text": quote_text,
                "occurred_at": 1000.0,
                "reply_to": [],
                "mentions": [],
                "assets": [],
            },
        }
        for idx in range(1, 19):
            records[(str(idx), "r")] = {
                "state": "available",
                "source_kind": "platform_message",
                "sender_id": "77",
                "text": f"群友中间闲聊第{idx}句",
                "occurred_at": 1000.0 + idx * 10,
                "reply_to": [],
                "mentions": [],
                "assets": [],
            }
        records[("19", "r")] = {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "2",
            "text": cur_text,
            "occurred_at": 1300.0,
            "reply_to": ["0"],
            "mentions": [],
            "assets": [],
        }

        async with factory() as session:
            for sid, rev in records:
                session.add(SourceHead(scope=scope, source_id=sid, revision=rev))
            await session.commit()

        sources = grp_fix._FakeSources(fake_db, records, scope)
        provider = SimpleNamespace(
            get_model=lambda: "kimi-k2.8-preview", provider_config={"id": "p"}
        )
        judge = AsyncMock(return_value=LLMResponse(role="assistant", completion_text="**LISTEN**"))
        context = SimpleNamespace(
            sources=sources,
            get_all_providers=lambda: [provider],
            llm_generate=judge,
            companion_configuration={
                "proactive": {"quiet_hours_start": 0, "quiet_hours_end": 0}
            },
        )
        context.companion_hooks = SimpleNamespace(context=context, active=True)
        event, _ = grp_fix._make_event(
            sender_id="2", bot_id="42", group_id="123", message_id="19", text=cur_text
        )
        admission = GroupAdmission(
            context.companion_hooks, scope, event.unified_msg_origin, "19", "r"
        )
        event.set_extra("_companion_group_admission", admission)

        await should_join_group(event, admission)
        assert judge.await_count >= 1, "Expected judge LLM to be invoked"
        prompt_text = judge.call_args.kwargs["prompt"]
        excerpt_json = json.loads(prompt_text.split("\n\n")[0])
        assert len(excerpt_json[-1]["reply_context"][0]["text"]) <= 120
        assert len(excerpt_json[-1]["text"]) <= 320
        assert "已取消" in excerpt_json[-1]["reply_context"][0]["text"], (
            f"Quoted tail '已取消' lost in reply_context: {excerpt_json[-1]['reply_context']}"
        )
        assert "不要插话" in excerpt_json[-1]["text"], (
            f"Current tail '不要插话' lost in excerpt: {excerpt_json[-1]['text']}"
        )
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# Long Scenario A (Ch 09): One experience across midnight + revocation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_long_scenario_a_experience_across_midnight_and_revocation(
    tmp_path: Path, monkeypatch
):
    """Long Scenario A: Dec-13 DM recorded Dec-15 -> quoted Dec-16 23:59 -> refreshed Dec-17 00:01 -> revoked."""
    start = datetime(2026, 12, 16, 23, 59, tzinfo=TZ)
    clock = [start]

    class _ScenarioClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    orig_chat = r3._CapturingProvider.text_chat
    orig_add = r3._add_native_source

    async def _advance_clock(self, **payload):
        res = await orig_chat(self, **payload)
        clock[0] = start + timedelta(minutes=2)  # 2026-12-17 00:01
        return res

    async def _tag_quote_ts(*args, **kwargs):
        if kwargs.get("source_id") == "SRC-SCENA-QUOTE":
            kwargs["occurred_at"] = datetime(2026, 12, 13, 19, 30, tzinfo=TZ).timestamp()
        return await orig_add(*args, **kwargs)

    monkeypatch.setattr(temporal_mod, "datetime", _ScenarioClock)
    monkeypatch.setattr(r3, "FIXED_NOW", start)
    monkeypatch.setattr(r3._CapturingProvider, "text_chat", _advance_clock)
    monkeypatch.setattr(r3, "_add_native_source", _tag_quote_ts)

    db, ctx, manager, hooks, dm_scope, dm_domain, _ = await r3._build_real_stack(tmp_path)
    soul_store = SoulStateStore(tmp_path / "scena_soul.db")
    try:
        dec13_ts = datetime(2026, 12, 13, 15, 10, tzinfo=TZ).timestamp()
        dec15_ts = datetime(2026, 12, 15, 11, 0, tzinfo=TZ).timestamp()
        rev_delayed = await orig_add(
            db,
            dm_scope,
            source_id="SRC-SCENA-13",
            sender_id="owner-r3",
            text="今天下午一起挑了胡桃木嵌铜书立",
            occurred_at=dec13_ts,
        )
        await r3._add_memory(
            db,
            dm_domain,
            entry_id="MEM-SCENA-DELAYED",
            payload={
                "memory_type": "event",
                "content": "挑了胡桃木嵌铜书立（15日整理入库）",
                "importance": 0.9,
            },
            source_id="SRC-SCENA-13",
            source_rev=rev_delayed,
            created_at=dec15_ts,
        )

        # Step 1 & 2: Quote Dec-13 "今天下午" at Dec-16 23:59, refresh at Dec-17 00:01.
        res = await r3._run_real_turn(
            db=db,
            ctx=ctx,
            hooks=hooks,
            scope=dm_scope,
            domain=dm_domain,
            message_id="TURN-SCENA-1",
            query_text="那天下午我们挑了什么书立",
            prior_contexts=[{"role": "user", "content": "12月16日聊的银杏叶真好看"}],
            quoted_source=("SRC-SCENA-QUOTE", "今天下午聊了书立"),
            stale_bump_memory_id="MEM-SCENA-DELAYED",
        )
        for step in ("initial", "refreshed"):
            ev_text = res[f"{step}_evidence"]
            assert "胡桃木嵌铜书立" in ev_text
            assert "2026-12-13" in ev_text
            assert "银杏叶标本" not in ev_text

        # Step 3: Build frozen sleep digest containing MEM-SCENA-DELAYED, then revoke SRC-SCENA-13.
        ctx.companion_configuration["capabilities"] = {"memory": True}
        soul = SoulService(store=soul_store, context=ctx)
        dream_calls = 0

        async def _no_dream(payload, *, now):
            nonlocal dream_calls
            dream_calls += 1
            return None

        soul._generate_dream = _no_dream
        built = await soul.maybe_run_sleep_cycle(
            persona_id="p-r3", domain=dm_domain, now_ts=start.timestamp()
        )
        assert built["state"] == "built"
        assert "胡桃木嵌铜书立" in built["digest_text"]
        dreams_before = dream_calls

        async with db.get_db() as session:
            src_row = await session.get(SourceHead, (dm_scope, "SRC-SCENA-13"))
            assert src_row is not None
            src_row.allowed = False
            await session.commit()

        # After revocation: sleep digest must drop revoked fact without extra dream!
        post_digest = await soul.get_frozen_digest(
            persona_id="p-r3",
            domain=dm_domain,
            viewer_scope="owner_private",
            now_ts=start.timestamp() + 120,
        )
        assert post_digest is None or "胡桃木嵌铜书立" not in post_digest.get("digest_text", "")
        assert dream_calls == dreams_before

        # Refreshing chat memory after revocation must also drop MEM-SCENA-DELAYED.
        await hooks.refresh_context(res["event"], kind="memory")
        ev_after = res["event"].get_extra("_companion_evidence") or {}
        assert all(
            row.get("memory_id") != "MEM-SCENA-DELAYED"
            for row in (ev_after.get("memory") or ())
        )
    finally:
        soul_store.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# L04 + Long Scenario C (Ch 09): Artwork clue preserved + concurrent chat + replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_long_scenario_c_artwork_clue_preserved_with_concurrent_chat_and_replay(
    tmp_path: Path,
):
    """L04 + Scenario C: artwork share preserves real title/clue, survives concurrent chat B, dedupes replay C."""
    db_file = tmp_path / "scen_c.db"
    db_share = SQLiteDatabase(str(db_file))
    db_chat = SQLiteDatabase(str(db_file))
    await db_share.initialize()
    await db_chat.initialize()
    soul_db = tmp_path / "scen_c_soul.db"
    soul_store = SoulStateStore(soul_db)
    event_store = VitalityEventStore(soul_db)
    try:
        owner_id = "10001"
        owner_dom = _domain("qq1", "bot-A", "default", owner_id)
        umo = f"qq1:FriendMessage:{owner_id}"

        conv_mgr_share = ConversationManager(db_share)
        conv_mgr_chat = ConversationManager(db_chat)
        cid = await conv_mgr_chat.new_conversation(umo, "qq1", persona_id="default")
        await conv_mgr_chat.update_conversation(
            umo, cid, history=[{"role": "user", "content": "msg-A"}]
        )

        # Record a completed artwork with a concrete title/clue.
        event_store.record_shareable_fact(
            LifeFact(
                event_id="draw:plum-snow-01",
                persona_id="default",
                kind="drawing_done",
                occurred_at_utc=FIXED_NOW.timestamp() - 60,
                safe_label="刚画完一幅《寒梅映雪》水彩小画",
                source_ref="draw:plum-snow-01",
            )
        )

        captured_llm_prompts = []

        async def _fake_llm(**kwargs):
            captured_llm_prompts.append(kwargs.get("prompt", ""))
            # Simulate concurrent user chat B arriving while share copy is being generated.
            await conv_mgr_chat.add_message_pair(
                cid,
                {"role": "user", "content": "msg-B-user"},
                {"role": "assistant", "content": "msg-B-reply"},
            )
            return "主人，我刚画完一幅《寒梅映雪》想拿给你看呀"

        sent = []

        async def _fake_call_action(action, **kwargs):
            sent.append((action, kwargs))
            return {"status": "ok", "retcode": 0, "data": {"message_id": "pm-art-1"}}

        platform = SimpleNamespace(
            meta=lambda: SimpleNamespace(id="qq1", name="aiocqhttp"),
            bot=SimpleNamespace(call_action=_fake_call_action),
        )

        class _Journal:
            async def find_owner_diary_domains(self):
                return [owner_dom]

        class _Configured:
            async def resolve_account(self):
                return platform, "bot-A"

        from astrbot.core.source_manager import SourceManager

        ctx = SimpleNamespace(
            companion=SimpleNamespace(database=db_share, journal=_Journal()),
            companion_configured_actions=_Configured(),
            companion_soul=SimpleNamespace(store=soul_store),
            sources=SourceManager(db_share),
            conversation_manager=conv_mgr_share,
            companion_configuration={
                "capabilities": {"proactive": True},
                "proactive": {
                    "enabled": True,
                    "allow_friends": True,
                    "owner_share_enabled": True,
                },
            },
            get_config=lambda _origin=None: {
                "plugin_set": ["*"],
                "provider_settings": {"enable": True},
            },
        )
        sched = HostProactiveSchedule(ctx, llm_call=_fake_llm)
        sched._local_now = lambda: FIXED_NOW

        res = await sched._maybe_run_owner_share(
            sched._config(),
            FIXED_NOW,
            platform=platform,
            account="bot-A",
            provider_ids=["mock-p"],
        )
        assert res and res.get("status") == "delivered"
        assert len(sent) == 1
        assert captured_llm_prompts and "寒梅映雪" in captured_llm_prompts[0], (
            f"Artwork title degraded to generic fallback label: {captured_llm_prompts}"
        )

        # Replay same receipt after 5 more messages -> still unique in history, B preserved.
        for idx in range(5):
            await conv_mgr_chat.add_message_pair(
                cid,
                {"role": "user", "content": f"u-{idx}"},
                {"role": "assistant", "content": f"a-{idx}"},
            )
        parts = ["aiocqhttp", "qq1", "bot-A", "default", "FriendMessage", owner_id]
        await sched._record_owner_share_context(
            parts=parts,
            owner_id=owner_id,
            persona_id="default",
            text_out="主人，我刚画完一幅《寒梅映雪》想拿给你看呀",
            protocol_message_id="pm-art-1",
            delivery_intent_id="draw:plum-snow-01",
        )
        conv = await db_chat.get_conversation_by_id(cid)
        all_items = [json.dumps(m, ensure_ascii=False) for m in (conv.content or [])]
        assert any("msg-A" in x for x in all_items)
        assert any("msg-B-reply" in x for x in all_items)
        assert sum("寒梅映雪" in x for x in all_items) == 1
    finally:
        soul_store.close()
        await db_share.engine.dispose()
        await db_chat.engine.dispose()
