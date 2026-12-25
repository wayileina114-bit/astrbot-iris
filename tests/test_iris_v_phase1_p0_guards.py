"""Iris V Phase 1 P0 failing reproducers & regression guards (W01-W05 / F01-F05, F19-F20).

All tests run in strict isolation using temporary SQLite databases, synthetic IDs,
and mock transports. No real network calls or production database access occur.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.astr_main_agent import _wire_nextgen_turn_seams
from astrbot.core.companion.life import _owner_private_context
from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.companion.soul.service import SoulService, resolve_owner_rem_domain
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
from astrbot.core.provider.entities import ProviderRequest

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


async def _seed_native_memory(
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
    continuity_status: str | None = None,
    continuity_key: str | None = None,
    importance: float = 0.6,
    warmth: float = 0.6,
    allowed: bool = True,
) -> None:
    payload = {
        "memory_type": memory_type,
        "content": content,
        "importance": importance,
        "warmth": warmth,
    }
    if continuity_status is not None:
        payload["continuity_status"] = continuity_status
    if continuity_key is not None:
        payload["_continuity_key"] = continuity_key
    source_refs = [{"message_id": source_id, "revision": source_rev}]
    async with db.get_db() as session:
        session.add(
            SourceHead(
                scope=scope,
                source_id=source_id,
                revision=source_rev,
                allowed=allowed,
                conflicted=False,
            )
        )
        session.add(
            SourceRevision(
                scope=scope,
                source_id=source_id,
                revision=source_rev,
                content=json.dumps(
                    {"text": content, "timestamp": created_at}, ensure_ascii=False
                ),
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
                source_refs=json.dumps(source_refs, ensure_ascii=False),
            )
        )
        await session.commit()


# ---------------------------------------------------------------------------
# W01 (F01 & F02): Concurrent conversation append & full-history idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w01_owner_share_concurrent_append_preserves_chat_and_dedupes_full_history(
    tmp_path: Path,
):
    """F01 + F02: owner share must not overwrite concurrent chat B, and replay after 5+ turns must not duplicate C."""
    db_file = tmp_path / "conv.db"
    db_share = SQLiteDatabase(str(db_file))
    db_chat = SQLiteDatabase(str(db_file))
    await db_share.initialize()
    await db_chat.initialize()
    try:
        conv_mgr_share = ConversationManager(db_share)
        conv_mgr_chat = ConversationManager(db_chat)
        umo = "qq1:FriendMessage:10001"
        cid = await conv_mgr_chat.new_conversation(umo, "qq1", persona_id="default")
        await conv_mgr_chat.update_conversation(
            umo, cid, history=[{"role": "user", "content": "msg-A"}]
        )

        # Hook barrier between read and write if legacy path is taken, or verify atomic append.
        after_read = asyncio.Event()
        resume_write = asyncio.Event()
        orig_get_conv = conv_mgr_share.get_conversation

        async def _barrier_get_conv(*args, **kwargs):
            res = await orig_get_conv(*args, **kwargs)
            after_read.set()
            await asyncio.wait_for(resume_write.wait(), timeout=2.0)
            return res

        conv_mgr_share.get_conversation = _barrier_get_conv

        from astrbot.core.source_manager import SourceManager

        ctx = SimpleNamespace(
            companion=SimpleNamespace(database=db_share),
            sources=SourceManager(db_share),
            conversation_manager=conv_mgr_share,
            companion_configuration={},
        )
        scheduler = HostProactiveSchedule(ctx)
        parts = ["aiocqhttp", "qq1", "bot-A", "default", "FriendMessage", "10001"]

        share_task = asyncio.create_task(
            scheduler._record_owner_share_context(
                parts=parts,
                owner_id="10001",
                persona_id="default",
                text_out="share-C",
                protocol_message_id="pm-C",
            )
        )
        # Wait either until barrier fires (old racy path) or task finishes (new atomic path).
        done, _ = await asyncio.wait(
            [share_task, asyncio.create_task(after_read.wait())],
            return_when=asyncio.FIRST_COMPLETED,
            timeout=2.0,
        )
        if after_read.is_set() and not share_task.done():
            # Interleave normal chat B while share holds stale [A].
            await conv_mgr_chat.add_message_pair(
                cid,
                {"role": "user", "content": "msg-B-user"},
                {"role": "assistant", "content": "msg-B-assistant"},
            )
            resume_write.set()
            await share_task
        else:
            # Atomic path didn't even call racy get_conversation; also test concurrent chat B right after.
            await share_task
            await conv_mgr_chat.add_message_pair(
                cid,
                {"role": "user", "content": "msg-B-user"},
                {"role": "assistant", "content": "msg-B-assistant"},
            )

        # Verify A, B, and C all survive.
        conv = await db_chat.get_conversation_by_id(cid)
        assert conv is not None
        texts = [json.dumps(m, ensure_ascii=False) for m in (conv.content or [])]
        assert any("msg-A" in t for t in texts)
        assert any("msg-B-assistant" in t for t in texts), (
            f"Concurrent chat B was overwritten by owner share: {texts}"
        )
        assert any("share-C" in t for t in texts)

        # F02: Append 5 more messages (D..H), then replay the same protocol_message_id C.
        conv_mgr_share.get_conversation = orig_get_conv
        for idx in range(5):
            await conv_mgr_chat.add_message_pair(
                cid,
                {"role": "user", "content": f"msg-turn-{idx}"},
                {"role": "assistant", "content": f"reply-turn-{idx}"},
            )
        await scheduler._record_owner_share_context(
            parts=parts,
            owner_id="10001",
            persona_id="default",
            text_out="share-C",
            protocol_message_id="pm-C",
        )
        conv_after = await db_chat.get_conversation_by_id(cid)
        c_entries = [
            m
            for m in (conv_after.content or [])
            if "share-C" in json.dumps(m, ensure_ascii=False)
        ]
        assert len(c_entries) == 1, (
            f"Replayed protocol_message_id duplicated C after 5+ turns: count={len(c_entries)}"
        )

        # Cross-account / cross-platform same numeric protocol_message_id must NOT be swallowed.
        other_parts = ["aiocqhttp", "qq1", "bot-B", "default", "FriendMessage", "10001"]
        await scheduler._record_owner_share_context(
            parts=other_parts,
            owner_id="10001",
            persona_id="default",
            text_out="share-C-other-bot",
            protocol_message_id="pm-C",
        )
        conv_cross = await db_chat.get_conversation_by_id(cid)
        assert any(
            "share-C-other-bot" in json.dumps(m, ensure_ascii=False)
            for m in (conv_cross.content or [])
        )
    finally:
        await db_share.engine.dispose()
        await db_chat.engine.dispose()


@pytest.mark.asyncio
async def test_w01_deleted_conversation_not_resurrected_on_atomic_append(tmp_path: Path):
    """W01 edge: appending to a deleted cid must not resurrect it or contaminate another conversation."""
    db = SQLiteDatabase(str(tmp_path / "conv_del.db"))
    await db.initialize()
    try:
        conv_mgr = ConversationManager(db)
        umo = "qq1:FriendMessage:10001"
        cid_x = await conv_mgr.new_conversation(umo, "qq1", persona_id="default")
        cid_y = await conv_mgr.new_conversation(umo, "qq1", persona_id="default")
        await conv_mgr.delete_conversation(umo, cid_x)

        assert hasattr(conv_mgr, "append_conversation_messages"), (
            "ConversationManager must expose atomic append_conversation_messages"
        )
        ok = await conv_mgr.append_conversation_messages(
            umo,
            cid_x,
            [{"role": "assistant", "content": "late-share-for-X"}],
        )
        assert ok is False
        assert await db.get_conversation_by_id(cid_x) is None
        conv_y = await db.get_conversation_by_id(cid_y)
        assert conv_y is not None
        assert conv_y.content == []
    finally:
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# W02 (F03): Owner share must honor allow_friends=False & excluded_friend_ids
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w02_owner_share_blocks_when_friends_disabled_or_owner_excluded(
    tmp_path: Path,
):
    """F03: owner_share_enabled=True must NOT bypass allow_friends=False or excluded_friend_ids."""
    db = SQLiteDatabase(str(tmp_path / "proactive.db"))
    await db.initialize()
    soul_db = tmp_path / "soul.db"
    soul_store = SoulStateStore(soul_db)
    event_store = VitalityEventStore(soul_db)
    try:
        owner_id = "10001"
        owner_dom = _domain("qq1", "bot-A", "default", owner_id)
        event_store.record_shareable_fact(
            LifeFact(
                event_id="draw:plum-1",
                persona_id="default",
                kind="drawing_done",
                occurred_at_utc=FIXED_NOW.timestamp() - 60,
                safe_label="画了一幅梅花小画",
                source_ref="draw:plum-1",
            )
        )

        sent_calls = []

        async def _fake_call_action(action, **kwargs):
            sent_calls.append((action, kwargs))
            return {"status": "ok", "retcode": 0, "data": {"message_id": "999"}}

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

        proactive_cfg = {
            "enabled": True,
            "allow_friends": False,
            "excluded_friend_ids": [owner_id],
            "owner_share_enabled": True,
        }
        ctx = SimpleNamespace(
            companion=SimpleNamespace(database=db, journal=_Journal()),
            companion_configured_actions=_Configured(),
            companion_soul=SimpleNamespace(store=soul_store),
            companion_configuration={
                "capabilities": {"proactive": True},
                "proactive": proactive_cfg,
            },
            get_config=lambda _origin=None: {
                "plugin_set": ["*"],
                "provider_settings": {"enable": True},
            },
            get_using_provider=lambda _umo=None: None,
        )
        scheduler = HostProactiveSchedule(
            ctx,
            llm_call=lambda **kw: asyncio.sleep(0, result="主人，刚画完一幅梅花想给你看"),
        )
        scheduler._local_now = lambda: FIXED_NOW

        res = await scheduler._maybe_run_owner_share(
            scheduler._config(),
            FIXED_NOW,
            platform=platform,
            account="bot-A",
            provider_ids=["mock-p"],
        )
        assert len(sent_calls) == 0, (
            f"owner_share bypassed allow_friends=False/excluded_friend_ids: calls={sent_calls}, res={res}"
        )

        # Control: when allow_friends=True and owner is NOT excluded, owner_share is allowed.
        proactive_cfg["allow_friends"] = True
        proactive_cfg["excluded_friend_ids"] = []
        res_ok = await scheduler._maybe_run_owner_share(
            scheduler._config(),
            FIXED_NOW,
            platform=platform,
            account="bot-A",
            provider_ids=["mock-p"],
        )
        assert res_ok and res_ok.get("status") == "delivered"
        assert len(sent_calls) == 1
    finally:
        soul_store.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# W03 & W04 (F04 & F05): String source revisions preserved + revoked sources
# invalidated from frozen sleep digests without regenerating dreams
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w04_sleep_digest_accepts_opaque_string_source_revisions_and_keeps_open_commitment(
    tmp_path: Path,
):
    """F05: SourceHead.revision is an opaque string hash; open commitments must retain priority over 8 newer facts."""
    db = SQLiteDatabase(str(tmp_path / "rem_rev.db"))
    await db.initialize()
    soul_store = SoulStateStore(tmp_path / "soul_rev.db")
    try:
        owner_dom = _domain("qq1", "bot-A", "default", "owner-A")
        owner_sc = _scope("qq1", "bot-A", "owner-A")
        base_ts = FIXED_NOW.timestamp() - 3600

        # Open commitment with realistic opaque string hash revision.
        await _seed_native_memory(
            db,
            domain=owner_dom,
            scope=owner_sc,
            entry_id="mem-commit-tea",
            source_id="src-commit-tea",
            source_rev="sha256:opaque_commit_rev_abc123",
            content="约定周六下午一起去南岸喝桂花茶",
            created_at=base_ts - 7200,
            memory_type="commitment",
            continuity_status="open",
            continuity_key="tea-plan",
            importance=0.5,
        )
        # 8 newer ordinary facts that would evict the commitment if ongoing=False.
        for idx in range(8):
            await _seed_native_memory(
                db,
                domain=owner_dom,
                scope=owner_sc,
                entry_id=f"mem-fact-{idx}",
                source_id=f"src-fact-{idx}",
                source_rev=f"sha256:opaque_fact_rev_{idx}",
                content=f"普通日常记录第{idx}条今天窗外风很轻适合发呆",
                created_at=base_ts + idx * 60,
                memory_type="event",
                importance=0.8,
            )

        ctx = SimpleNamespace(
            companion=SimpleNamespace(database=db, journal=SimpleNamespace()),
            companion_configuration={"capabilities": {"memory": True}, "memory": {}},
        )
        rem_payload, _ = await _owner_private_context(
            ctx,
            FIXED_NOW.date().isoformat(),
            (FIXED_NOW - timedelta(days=1)).date().isoformat(),
            FIXED_NOW,
            {},
            rem_domain=owner_dom,
        )
        engine = SleepMemoryEngine(soul_store)
        digest = await engine.compile_memory_digest(
            persona_id="default",
            domain=owner_dom,
            records=rem_payload["rem_records"],
            scope_tag="owner_private",
            now_ts=FIXED_NOW.timestamp(),
        )
        assert digest is not None
        assert "mem-commit-tea" in digest["memory_ids"], (
            f"Open commitment with string source revision was evicted: {digest['memory_ids']}"
        )
        assert any(
            ref.get("message_id") == "src-commit-tea" for ref in digest["memory_refs"]
        )
    finally:
        soul_store.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_w03_revoked_source_invalidates_frozen_sleep_digest_without_extra_dream(
    tmp_path: Path,
):
    """F04: revoking a source after freezing sleep_digest must prevent stale text from being served 100s later."""
    db = SQLiteDatabase(str(tmp_path / "rem_revoke.db"))
    await db.initialize()
    soul_store = SoulStateStore(tmp_path / "soul_revoke.db")
    try:
        owner_dom = _domain("qq1", "bot-A", "default", "owner-A")
        owner_sc = _scope("qq1", "bot-A", "owner-A")
        t0 = FIXED_NOW.timestamp()

        await _seed_native_memory(
            db,
            domain=owner_dom,
            scope=owner_sc,
            entry_id="mem-secret-note",
            source_id="src-secret-note",
            source_rev="sha256:rev_secret_1",
            content="绝密待撤回的旧密码盒线索",
            created_at=t0 - 120,
            memory_type="event",
            importance=0.9,
        )
        await _seed_native_memory(
            db,
            domain=owner_dom,
            scope=owner_sc,
            entry_id="mem-keep-note",
            source_id="src-keep-note",
            source_rev="sha256:rev_keep_1",
            content="窗台上晒着一盆新修剪的迷迭香",
            created_at=t0 - 60,
            memory_type="event",
            importance=0.8,
        )

        ctx = SimpleNamespace(
            companion=SimpleNamespace(database=db, journal=SimpleNamespace()),
            companion_configuration={"capabilities": {"memory": True}, "memory": {}},
        )
        soul = SoulService(store=soul_store, context=ctx)

        dream_calls = 0

        async def _fake_dream(payload, *, now):
            nonlocal dream_calls
            dream_calls += 1
            return None

        soul._generate_dream = _fake_dream

        built = await soul.maybe_run_sleep_cycle(
            persona_id="default",
            domain=owner_dom,
            now_ts=t0,
        )
        assert built["state"] == "built"
        assert "绝密待撤回" in built["digest_text"]
        initial_dream_calls = dream_calls

        # Revoke the source of mem-secret-note.
        async with db.get_db() as session:
            row = await session.get(SourceHead, (owner_sc, "src-secret-note"))
            assert row is not None
            row.allowed = False
            await session.commit()

        # 100s later (still well within 24h TTL): get_frozen_digest MUST NOT return revoked text.
        later = await soul.get_frozen_digest(
            persona_id="default",
            domain=owner_dom,
            viewer_scope="owner_private",
            now_ts=t0 + 100,
        )
        assert later is None or "绝密待撤回" not in later.get("digest_text", ""), (
            f"Revoked source leaked back through frozen digest: {later}"
        )
        if later is not None:
            assert "迷迭香" in later["digest_text"]
        assert dream_calls == initial_dream_calls, (
            "Digest invalidation must NOT trigger extra dream generation"
        )
    finally:
        await soul.close()
        await db.engine.dispose()


# ---------------------------------------------------------------------------
# W05 (F19 & F20): Unified excluded_group_ids path + active owner domain match
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w05_top_level_excluded_group_ids_blocks_group_radar_ingest_and_dm_read(
    tmp_path: Path,
):
    """F19: top-level proactive.excluded_group_ids must block group 11 from radar while allowing group 22."""
    soul_store = SoulStateStore(tmp_path / "soul_radar.db")
    try:
        comp_cfg = {"proactive": {"excluded_group_ids": ["11"]}}
        ctx = SimpleNamespace(
            companion_configuration=comp_cfg,
            companion_hooks=None,
        )
        soul = SoulService(store=soul_store, context=ctx)
        ctx.companion_soul = soul

        for gid in ("11", "22"):
            event = SimpleNamespace(
                unified_msg_origin=f"qq1:GroupMessage:{gid}",
                message_str="周日到西湖参加采风顺便带相机拍照",
                message_obj=SimpleNamespace(
                    group_id=gid,
                    group=SimpleNamespace(group_name=f"测试群{gid}"),
                ),
                is_private_chat=lambda: False,
                get_extra=lambda _k, _d=None: None,
                get_group_id=lambda _g=gid: _g,
                get_platform_id=lambda: "qq1",
                get_self_id=lambda: "bot-A",
                get_sender_id=lambda: "member-1",
            )
            req = ProviderRequest(prompt="test", session_id=f"qq1:GroupMessage:{gid}")
            await _wire_nextgen_turn_seams(event, req, ctx)

        rows = await soul.radar.read_for_dm_entries(
            persona_id="default", viewer_is_owner_private=True
        )
        group_ids = {r["source_group_id"] for r in rows}
        assert "11" not in group_ids, (
            f"Excluded group 11 leaked into group_radar via config path mismatch: {rows}"
        )
        assert "22" in group_ids

        # Now add group 22 to excluded_group_ids dynamically; DM synergy projection must re-verify and exclude it.
        comp_cfg["proactive"]["excluded_group_ids"].append("22")
        synergy = await soul.owner_private_synergy_brief(persona_id="default")
        assert synergy.get("group_radar") == [], (
            f"Dynamically excluded group 22 leaked through cached group_radar in synergy brief: {synergy}"
        )
    finally:
        await soul.close()


@pytest.mark.asyncio
async def test_w05_active_owner_domain_consistent_between_rem_and_autonomous_life(
    tmp_path: Path,
):
    """F20: REM and autonomous life must select the active bot domain together and reject old-bot-only domains."""
    db = SQLiteDatabase(str(tmp_path / "domains.db"))
    await db.initialize()
    try:
        current_dom = _domain("qq1", "bot-new", "default", "owner-A")
        old_dom = _domain("qq1", "bot-old", "default", "owner-A")
        current_sc = _scope("qq1", "bot-new", "owner-A")

        await _seed_native_memory(
            db,
            domain=current_dom,
            scope=current_sc,
            entry_id="mem-cur",
            source_id="src-cur",
            source_rev="sha256:cur1",
            content="当前活跃账号的记忆",
            created_at=FIXED_NOW.timestamp() - 60,
            memory_type="event",
        )

        platform = SimpleNamespace(meta=lambda: SimpleNamespace(id="qq1", name="aiocqhttp"))

        class _Configured:
            async def resolve_account(self):
                return platform, "bot-new"

        # Case 1: Both current and old bot domains exist -> BOTH REM and life must pick current_dom.
        class _JournalBoth:
            async def find_owner_diary_domains(self):
                return [old_dom, current_dom]

        ctx_both = SimpleNamespace(
            companion=SimpleNamespace(database=db, journal=_JournalBoth()),
            companion_configured_actions=_Configured(),
            companion_configuration={"capabilities": {"memory": True}, "memory": {}},
        )
        rem_dom_both = await resolve_owner_rem_domain(ctx_both, persona_id="default")
        life_both, _ = await _owner_private_context(
            ctx_both,
            FIXED_NOW.date().isoformat(),
            (FIXED_NOW - timedelta(days=1)).date().isoformat(),
            FIXED_NOW,
            {},
        )
        assert rem_dom_both == current_dom
        assert any(
            "当前活跃账号的记忆" in item.get("content", "")
            for item in life_both.get("recent_memories", [])
        ), f"Autonomous life returned empty when current+old domains coexisted: {life_both}"

        # Case 2: Only old bot domain exists -> BOTH REM and life must reject it.
        old_sc = _scope("qq1", "bot-old", "owner-A")
        await _seed_native_memory(
            db,
            domain=old_dom,
            scope=old_sc,
            entry_id="mem-old",
            source_id="src-old",
            source_rev="sha256:old1",
            content="旧机器人账号的记忆",
            created_at=FIXED_NOW.timestamp() - 60,
            memory_type="event",
        )

        class _JournalOldOnly:
            async def find_owner_diary_domains(self):
                return [old_dom]

        ctx_old = SimpleNamespace(
            companion=SimpleNamespace(database=db, journal=_JournalOldOnly()),
            companion_configured_actions=_Configured(),
            companion_configuration={"capabilities": {"memory": True}, "memory": {}},
        )
        rem_dom_old = await resolve_owner_rem_domain(ctx_old, persona_id="default")
        life_old, _ = await _owner_private_context(
            ctx_old,
            FIXED_NOW.date().isoformat(),
            (FIXED_NOW - timedelta(days=1)).date().isoformat(),
            FIXED_NOW,
            {},
        )
        assert rem_dom_old is None
        assert life_old == {}, (
            f"Autonomous life wrongly selected old-bot domain rejected by REM: {life_old}"
        )
    finally:
        await db.engine.dispose()
