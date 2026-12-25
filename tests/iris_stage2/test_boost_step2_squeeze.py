"""Regression & security tests for Step 2 companion latency squeeze.

Covers:
1. Scoped & filtered SQLite authority stamp triggers:
   - Non-policy runtime preference keys (companion_proactive_state, companion_life_weather)
     do NOT spuriously invalidate stamps; policy preference writes DO fail closed.
   - accepted_input rows in companion_heads/companion_revisions do NOT spuriously
     invalidate stamps; memory/note/diary/etc. writes and kind transitions DO fail closed.
   - Clean source_heads/source_revisions inserts in an unrelated group scope do NOT
     invalidate another scope's scoped stamp, while same-scope inserts, unscoped stamps,
     and ANY source update/delete/revocation across ANY scope DO fail closed.
   - Legacy v1 unconditional triggers auto-upgrade cleanly on initialize().
2. companion_hooks:
   - retained.view() runs AFTER parallel_reads so its external_source_grants insert
     cannot self-invalidate concurrent memory recall stamps.
   - Cold-start _owner_living_scope() does NOT spuriously bump companion_auth_generation
     or invalidate turn_ctx (preserving mood_vector & preflight_history on turn 1),
     while subsequent real config/owner/persona changes DO bump and invalidate.
   - Non-owner TurnView (owner_verified=False when owner_private was already False)
     does NOT invalidate turn_ctx; owner downgrade (True -> False) DOES invalidate.
3. MemoryService.recall():
   - available_many() record capture shares authorized memory + bot_self notes with
     recall_records without duplicate _authorized_records("memory") / bot_self scans.
   - current_consumer() and post-rerank check reuse verified stamp/config without
     redundant DB transactions when unchanged, and fail closed on DB write or
     in-memory config toggle.
4. bind_checkpoint_messages():
   - Cold, warm, and incremental append (+2) return identical HistorySourceBinding
     graphs and fresh independent Message copies.
   - Tampering any field in the cached prefix (base_digest, bool/int type confusion,
     ancestor revision conflict, _source_binding=None, role mutation) breaks out of
     prefix reuse and raises ValueError identically.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot.core.agent.message import (
    _BIND_PREFIX_CACHE,
    _binding_digest,
    bind_checkpoint_messages,
)
from astrbot.core.companion.manager import CompanionManager
from astrbot.core.companion.memory_references import MemoryReferences
from astrbot.core.companion.notes import CompanionNotes
from astrbot.core.companion.soul.service import (
    ensure_companion_turn_context,
    get_companion_turn_context,
)
from astrbot.core.companion.vector_index import (
    MemoryVectorIndex,
    _authority_commit_stamp,
    _authority_stamp_matches,
)
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.db.po import CompanionHead, CompanionRevision
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import (
    AstrBotMessage,
    MessageMember,
    MessageType,
)
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceManager


def _rev(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _make_event(
    text_body: str = "hello",
    *,
    message_id: str = "M1",
    sender_id: str = "10001",
    self_id: str = "99999",
    group_id: str = "",
    persona_id: str = "default",
) -> AstrMessageEvent:
    msg = AstrBotMessage()
    msg.message_id = message_id
    msg.self_id = self_id
    msg.sender = MessageMember(user_id=sender_id, nickname="User")
    msg.message_str = text_body
    if group_id:
        msg.type = MessageType.GROUP_MESSAGE
        msg.group_id = group_id
        msg.session_id = group_id
        msg.raw_message = {
            "post_type": "message",
            "message_type": "group",
            "group_id": int(group_id),
            "user_id": int(sender_id),
            "self_id": int(self_id),
            "message_id": message_id,
        }
    else:
        msg.type = MessageType.FRIEND_MESSAGE
        msg.group_id = ""
        msg.session_id = sender_id
        msg.raw_message = {
            "post_type": "message",
            "message_type": "private",
            "sub_type": "friend",
            "user_id": int(sender_id),
            "self_id": int(self_id),
            "message_id": message_id,
        }
    meta = PlatformMetadata(name="aiocqhttp", description="test", id="default")
    ev = AstrMessageEvent(
        text_body, msg, meta, session_id=group_id or sender_id
    )
    ev.set_extra("_trace_persona_id", persona_id)
    return ev


@pytest.mark.asyncio
async def test_scoped_and_filtered_authority_stamp_triggers(tmp_path: Path):
    db_file = tmp_path / "stamp_scoped.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        scope_owner = '["aiocqhttp","default","99999","FriendMessage","10001"]'
        scope_group = '["aiocqhttp","default","99999","GroupMessage","88888"]'

        # Seed initial row in owner scope so WAL is active.
        with closing(sqlite3.connect(str(db_file))) as raw:
            raw.execute(
                "INSERT INTO source_heads (scope, source_id, revision, allowed, conflicted) "
                "VALUES (?, ?, ?, 1, 0)",
                (scope_owner, "m0", _rev("m0")),
            )
            raw.commit()

        s_owner = _authority_commit_stamp(db, scope=scope_owner)
        s_group = _authority_commit_stamp(db, scope=scope_group)
        s_global = _authority_commit_stamp(db)
        assert s_owner is not None and s_group is not None and s_global is not None

        # 1. Non-policy runtime preferences (companion_proactive_state, companion_life_weather)
        #    MUST NOT invalidate any stamp on INSERT, UPDATE, or DELETE.
        await db.insert_preference_or_update(
            "global", "global", "companion_proactive_state", {"next_think_at": 123}
        )
        await db.insert_preference_or_update(
            "global", "global", "companion_proactive_state", {"next_think_at": 456}
        )
        await db.insert_preference_or_update(
            "global", "global", "companion_life_weather", {"temp": 20}
        )
        assert _authority_stamp_matches(db, s_owner)
        assert _authority_stamp_matches(db, s_group)
        assert _authority_stamp_matches(db, s_global)

        # 2. accepted_input rows in companion_heads/companion_revisions MUST NOT invalidate.
        with closing(sqlite3.connect(str(db_file))) as raw:
            raw.execute(
                "INSERT INTO companion_heads (domain, kind, entry_id, revision, allowed) "
                "VALUES (?, 'accepted_input', 'e1', 1, 1)",
                ('["native_input","grp"]',),
            )
            raw.execute(
                "INSERT INTO companion_revisions "
                "(domain, kind, entry_id, revision, payload, source_refs, created_at) "
                "VALUES (?, 'accepted_input', 'e1', 1, '{}', '[]', ?)",
                ('["native_input","grp"]', time.time()),
            )
            raw.execute(
                "UPDATE companion_heads SET revision = 2 "
                "WHERE kind = 'accepted_input' AND entry_id = 'e1'"
            )
            raw.commit()
        assert _authority_stamp_matches(db, s_owner)
        assert _authority_stamp_matches(db, s_group)
        assert _authority_stamp_matches(db, s_global)

        # 3. Clean source insert in GroupMessage MUST NOT invalidate owner private scope,
        #    MUST invalidate group scope, and MUST invalidate unscoped stamp.
        with closing(sqlite3.connect(str(db_file))) as raw:
            raw.execute(
                "INSERT INTO source_heads (scope, source_id, revision, allowed, conflicted) "
                "VALUES (?, 'g1', ?, 1, 0)",
                (scope_group, _rev("g1")),
            )
            raw.execute(
                "INSERT INTO source_revisions (scope, source_id, revision, content) "
                "VALUES (?, 'g1', ?, '{}')",
                (scope_group, _rev("g1")),
            )
            raw.commit()
        assert _authority_stamp_matches(db, s_owner)
        assert not _authority_stamp_matches(db, s_group)
        assert not _authority_stamp_matches(db, s_global)

        # 4. Revoking a source in GroupMessage MUST invalidate owner private scope too
        #    (fail-closed for cross-window references).
        with closing(sqlite3.connect(str(db_file))) as raw:
            raw.execute(
                "UPDATE source_heads SET allowed = 0 WHERE scope = ? AND source_id = 'g1'",
                (scope_group,),
            )
            raw.commit()
        assert not _authority_stamp_matches(db, s_owner)

        # 5. Policy preference write MUST fail closed for all scopes.
        s_owner2 = _authority_commit_stamp(db, scope=scope_owner)
        await db.insert_preference_or_update(
            "global", "global", "companion_memory_access", {"val": {"policies": []}}
        )
        assert not _authority_stamp_matches(db, s_owner2)

        # 6. Non-accepted_input companion_heads write (e.g. memory) MUST fail closed.
        s_owner3 = _authority_commit_stamp(db, scope=scope_owner)
        with closing(sqlite3.connect(str(db_file))) as raw:
            raw.execute(
                "INSERT INTO companion_heads (domain, kind, entry_id, revision, allowed) "
                "VALUES ('dom', 'memory', 'mem1', 1, 1)"
            )
            raw.commit()
        assert not _authority_stamp_matches(db, s_owner3)

        # 7. UPDATE transitioning preference key from non-policy to policy MUST fail closed.
        s_owner4 = _authority_commit_stamp(db, scope=scope_owner)
        with closing(sqlite3.connect(str(db_file))) as raw:
            raw.execute(
                "UPDATE preferences SET key = 'companion_autonomy_enabled' "
                "WHERE scope = 'global' AND scope_id = 'global' "
                "AND key = 'companion_life_weather'"
            )
            raw.commit()
        assert not _authority_stamp_matches(db, s_owner4)
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_legacy_v1_triggers_upgrade_cleanly(tmp_path: Path):
    db_file = tmp_path / "upgrade_v1.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        # Downgrade preferences trigger back to v1 unconditional trigger.
        with closing(sqlite3.connect(str(db_file))) as raw:
            raw.execute("DROP TRIGGER IF EXISTS tr_cas_preferences_update")
            raw.execute(
                "CREATE TRIGGER tr_cas_preferences_update AFTER UPDATE ON preferences "
                "BEGIN UPDATE _companion_authority_stamp SET version = version + 1 WHERE id = 1; END"
            )
            raw.commit()
        # Re-run initialize helper and verify upgrade took effect.
        async with db.engine.begin() as conn:
            await db._ensure_companion_authority_stamp(conn)
        await db.insert_preference_or_update(
            "global", "global", "companion_proactive_state", {"v": 1}
        )
        stamp = _authority_commit_stamp(db)
        await db.insert_preference_or_update(
            "global", "global", "companion_proactive_state", {"v": 2}
        )
        assert _authority_stamp_matches(db, stamp)
    finally:
        await db.engine.dispose()


def test_owner_living_scope_cold_start_preserves_turn_ctx_and_real_change_invalidates():
    cfg = {
        "capabilities": {"memory": True, "identity": True},
        "identity": {"owner_ids": ["10001"]},
    }
    ctx = SimpleNamespace(
        companion_configuration=cfg,
        companion_auth_generation=0,
        companion=None,
        sources=SimpleNamespace(database=None),
    )
    hooks = CompanionHooks(ctx)
    ev = _make_event("hi", sender_id="10001", self_id="99999")
    turn_ctx = ensure_companion_turn_context(ctx, ev)
    assert turn_ctx is not None
    turn_ctx.set_mood_state({"warmth": 0.75, "energy": 0.65, "curiosity": 0.6})
    turn_ctx.preflight_history = "sentinel-preflight"

    # Cold-start first call must NOT bump companion_auth_generation or invalidate turn_ctx.
    scope1 = hooks._owner_living_scope(ev, "default", cfg, "dm-domain")
    assert ctx.companion_auth_generation == 0
    live = get_companion_turn_context(ev, ctx)
    assert live is turn_ctx
    assert not live.invalidated
    assert live.has_mood_state and live.mood_state["warmth"] == 0.75
    assert live.preflight_history == "sentinel-preflight"

    # Real owner_ids config change MUST bump companion_auth_generation & invalidate turn_ctx.
    cfg2 = {
        "capabilities": {"memory": True, "identity": True},
        "identity": {"owner_ids": ["20002"]},
    }
    ctx.companion_configuration = cfg2
    scope2 = hooks._owner_living_scope(ev, "default", cfg2, "dm-domain")
    assert scope2.config_generation > scope1.config_generation
    assert ctx.companion_auth_generation == 1
    assert get_companion_turn_context(ev, ctx) is None
    assert turn_ctx.invalidated


@pytest.mark.asyncio
async def test_retained_view_runs_after_parallel_reads_and_non_owner_keeps_turn_ctx(
    tmp_path: Path,
):
    db_file = tmp_path / "hooks_order.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        cfg = {
            "capabilities": {"memory": True, "identity": True},
            "identity": {"owner_ids": ["10001"]},
            "memory": {
                "memory_injection": {"enabled": True, "top_k": 6, "max_chars": 1800},
                "memory_capture": {"capture_user_messages": False, "capture_bot_responses": False},
                "scope_control": {"group_recall_enabled": True, "private_recall_enabled": True},
                "visibility": {"allow_self_timeline_everywhere": False},
                "retrieval": {"mode": "basic", "embedding_enabled": False},
            },
            "life": {"enabled": False},
        }
        sources = SourceManager(db)

        async def read_source(message_id: str, *, event=None, revision=None):
            return await sources.read(event, message_id, revision=revision)

        ctx = SimpleNamespace(
            db=db,
            _db=db,
            sources=sources,
            read_source=read_source,
            platform_state=None,
            companion_configuration=cfg,
            companion_auth_generation=0,
            get_config=lambda _umo=None: {},
        )
        authority = CompanionManager(ctx)
        ctx.companion = authority
        mem_refs = MemoryReferences(ctx)
        mem_refs.initialize()
        hooks = CompanionHooks(ctx)
        ctx.companion_hooks = hooks

        order: list[str] = []
        orig_recall = authority.recall

        async def tracked_recall(*args, **kwargs):
            order.append("recall_begin")
            await asyncio.sleep(0.02)
            res = await orig_recall(*args, **kwargs)
            order.append("recall_end")
            return res

        authority.recall = tracked_recall

        class FakeRetained:
            async def view(self, event, prepared):
                order.append("retained_view")
                return None

        ctx.companion_retained_state = FakeRetained()

        # Non-owner private event: verify turn_ctx is NOT invalidated by TurnView(owner_verified=False)
        # and retained.view() runs strictly after recall_end.
        ev = _make_event("hello friend", message_id="F1", sender_id="20002", self_id="99999")
        await sources.record(SourceManager.freeze(ev))
        req = ProviderRequest(
            prompt="hello friend",
            session_id="20002",
            contexts=[],
            system_prompt="You are Iris.",
            conversation=SimpleNamespace(cid="cid-friend", history="[]", token_usage=0),
        )
        await hooks.prepare(ev, req)

        assert order.index("recall_end") < order.index("retained_view"), order
        turn_ctx = get_companion_turn_context(ev, ctx, req=req)
        assert turn_ctx is not None and not turn_ctx.invalidated
        assert turn_ctx.viewer_kind == "friend_private"

        # Owner downgrade case: if turn_view denies owner_verified on an owner-private turn,
        # turn_ctx MUST still be invalidated ("turn_view_owner_denied").
        ev_owner = _make_event("hi owner", message_id="O1", sender_id="10001", self_id="99999")
        await sources.record(SourceManager.freeze(ev_owner))
        orig_read_tv = authority.read_turn_view

        async def deny_owner_tv(*args, **kwargs):
            tv = await orig_read_tv(*args, **kwargs)
            return SimpleNamespace(
                scope=SimpleNamespace(owner_verified=False),
                freshness=tv.freshness,
                active_activities=(),
            )

        from astrbot.core.companion.turn_view import TurnScope, TurnView

        async def deny_owner_real_tv(*args, **kwargs):
            tv = await orig_read_tv(*args, **kwargs)
            denied_scope = TurnScope(
                instance=tv.scope.instance,
                platform=tv.scope.platform,
                self_account=tv.scope.self_account,
                resolved_persona=tv.scope.resolved_persona,
                persona_resolution_source=tv.scope.persona_resolution_source,
                domain=tv.scope.domain,
                session=tv.scope.session,
                actor=tv.scope.actor,
                viewer_kind="friend_private",
                owner_verified=False,
                auth_generation=tv.scope.auth_generation,
                local_zone=tv.scope.local_zone,
                turn_id=tv.scope.turn_id,
            )
            return TurnView(
                diag_id=tv.diag_id,
                scope=denied_scope,
                as_of=tv.as_of,
                purpose=tv.purpose,
                budget=tv.budget,
                input_refs=tv.input_refs,
                active_activities=(),
                freshness=tv.freshness,
                missing_reasons=tv.missing_reasons,
                version_set=tv.version_set,
            )

        del deny_owner_tv
        authority.read_turn_view = deny_owner_real_tv
        req_owner = ProviderRequest(
            prompt="hi owner",
            session_id="10001",
            contexts=[],
            system_prompt="You are Iris.",
            conversation=SimpleNamespace(cid="cid-owner", history="[]", token_usage=0),
        )
        await hooks.prepare(ev_owner, req_owner)
        assert get_companion_turn_context(ev_owner, ctx, req=req_owner) is None
        assert ev_owner.get_extra("_timeline_owner") is None
    finally:
        await hooks.owner_living_cache.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_memory_recall_shares_available_many_and_rerank_fast_path_fails_closed(
    tmp_path: Path,
):
    db_file = tmp_path / "recall_share.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        cfg = {
            "capabilities": {"memory": True, "identity": True},
            "identity": {"owner_ids": ["10001"]},
            "memory": {
                "memory_injection": {"enabled": True, "top_k": 6, "max_chars": 1800},
                "memory_tools": {"enable_recall_tool": True},
                "scope_control": {"group_recall_enabled": True, "private_recall_enabled": True},
                "visibility": {"allow_self_timeline_everywhere": True},
                "retrieval": {
                    "mode": "hybrid",
                    "embedding_enabled": True,
                    "rerank_candidate_multiplier": 5,
                    "rerank_candidate_limit": 32,
                },
                "retrieval_advanced": {
                    "embedding_score_threshold": 0.1,
                    "embedding_weight": 0.55,
                    "embedding_top_k": 32,
                    "embedding_max_text_chars": 1200,
                    "embedding_candidate_limit": 1200,
                },
            },
        }
        sources = SourceManager(db)

        async def read_source(message_id: str, *, event=None, revision=None):
            return await sources.read(event, message_id, revision=revision)

        ctx = SimpleNamespace(
            db=db,
            _db=db,
            sources=sources,
            read_source=read_source,
            platform_state=None,
            companion_configuration=cfg,
            companion_auth_generation=0,
            get_config=lambda _umo=None: {},
        )
        authority = CompanionManager(ctx)
        ctx.companion = authority
        mem_refs = MemoryReferences(ctx)
        mem_refs.initialize()
        hooks = CompanionHooks(ctx)
        ctx.companion_hooks = hooks
        notes = CompanionNotes(ctx)
        notes.initialize()
        ctx.companion_notes = notes

        ev = _make_event("猫猫喜欢吃三文鱼", message_id="SRC1", sender_id="10001", self_id="99999")
        ev.set_extra("_companion_hook_owner", hooks)
        await sources.record(SourceManager.freeze(ev))
        domain = authority.domain(ev)
        async with db.get_db() as session:
            src_row = await sources.read_in_session(session, ev, "SRC1")
        src_rev = src_row["revision"]

        # Seed 2 memories and 1 bot_self note.
        async with db.get_db() as session:
            for idx, (mid, content) in enumerate(
                [("mem_a", "主人最喜欢的猫猫叫小橘，爱吃三文鱼"), ("mem_b", "周末打算一起去看海边日落")]
            ):
                session.add(
                    CompanionHead(
                        domain=domain, kind="memory", entry_id=mid, revision=1, allowed=True
                    )
                )
                payload = {
                    "content": content,
                    "memory_type": "fact",
                    "importance": 0.8,
                    "created_at": time.time() - idx,
                }
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id=mid,
                        revision=1,
                        payload=json.dumps(payload, ensure_ascii=False),
                        source_refs=json.dumps([{"message_id": "SRC1", "revision": src_rev}]),
                        created_at=time.time() - idx,
                    )
                )
            note_dom = notes.domain(ev)
            session.add(
                CompanionHead(
                    domain=note_dom, kind="note", entry_id="note_1", revision=1, allowed=True
                )
            )
            session.add(
                CompanionRevision(
                    domain=note_dom,
                    kind="note",
                    entry_id="note_1",
                    revision=1,
                    payload=json.dumps(
                        {
                            "title": "日常备忘",
                            "content": "记得给猫猫准备三文鱼零食",
                            "interpretation": "bot_authored_note",
                            "visibility": "bot_self",
                            "session_id": "99999",
                            "external_sources": [],
                        },
                        ensure_ascii=False,
                    ),
                    source_refs="[]",
                    created_at=time.time(),
                )
            )
            await session.commit()

        class FakeProvider:
            provider_config = {"id": "fake_emb"}

            def get_dim(self):
                return 3

        class FakeRerankProvider:
            provider_config = {"id": "fake_rerank"}

        fake_emb = FakeProvider()
        fake_rr = FakeRerankProvider()

        class FakeVectors:
            _closed = False

            def __init__(self):
                self.context = ctx
                self.indexer = MemoryVectorIndex(ctx, self)
                self.rerank_auth_results: list[bool] = []
                self.mutate_config_on_rerank = False

            def _route(self, kind):
                if kind == "embedding":
                    return (fake_emb, "cfg-emb-1", 3000)
                if kind == "rerank":
                    return (fake_rr, "cfg-rr-1", 3000)
                return None

            async def query(self, event, query, *, authorize=None, authorize_result=None):
                if authorize is not None:
                    assert await authorize()
                if authorize_result is not None:
                    assert await authorize_result()
                return SimpleNamespace(
                    provider_id="fake_emb",
                    configuration_hash="cfg-emb-1",
                    values=(1.0, 0.0, 0.0),
                )

            async def rerank(self, event, query, documents, *, top_n=None, authorize=None):
                if authorize is not None:
                    self.rerank_auth_results.append(await authorize())
                    self.rerank_auth_results.append(await authorize())
                    if self.mutate_config_on_rerank:
                        cfg["memory"]["memory_injection"]["enabled"] = False
                        self.rerank_auth_results.append(await authorize())
                return [(i, 0.9 - 0.1 * i) for i in range(min(len(documents), top_n or len(documents)))]

        vectors = FakeVectors()
        ctx.companion_vectors = vectors

        # Insert complete vector jobs for mem_a and note_1 so semantic scoring has hits.
        async with db.get_db() as session:
            from astrbot.core.db.po import CompanionVectorJob

            for kind, dom_v, mid_v, text_payload in [
                (
                    "memory",
                    domain,
                    "mem_a",
                    {"content": "主人最喜欢的猫猫叫小橘，爱吃三文鱼", "memory_type": "fact", "importance": 0.8},
                ),
                (
                    "note",
                    notes.domain(ev),
                    "note_1",
                    {"title": "日常备忘", "content": "记得给猫猫准备三文鱼零食"},
                ),
            ]:
                th = hashlib.sha256(
                    vectors.indexer._embedding_text(text_payload, kind).encode()
                ).hexdigest()
                session.add(
                    CompanionVectorJob(
                        domain=dom_v,
                        identity=f"job_{mid_v}",
                        memory_id=mid_v,
                        memory_revision=1,
                        provider_id="fake_emb",
                        configuration_hash="cfg-emb-1",
                        text_hash=th,
                        state="complete",
                        values=json.dumps([1.0, 0.0, 0.0]),
                        created_at=time.time(),
                        updated_at=time.time(),
                    )
                )
            await session.commit()

        # Spy on _authorized_records and _recall_records to prove zero redundant scans!
        auth_mem_calls = 0
        orig_auth_rec = authority._authorized_records

        async def spy_auth_rec(session, event, kind, *args, **kwargs):
            nonlocal auth_mem_calls
            if kind == "memory":
                auth_mem_calls += 1
            return await orig_auth_rec(session, event, kind, *args, **kwargs)

        authority._authorized_records = spy_auth_rec

        recall_rec_calls = 0
        orig_recall_rec = authority.memory._recall_records

        async def spy_recall_rec(*args, **kwargs):
            nonlocal recall_rec_calls
            recall_rec_calls += 1
            return await orig_recall_rec(*args, **kwargs)

        authority.memory._recall_records = spy_recall_rec

        # Run normal recall: available_many authorizes memory+note ONCE;
        # rerank current_consumer() & post-rerank take fast path (0 extra _recall_records!).
        res = await authority.memory.recall(ev, "三文鱼", for_injection=True)
        assert any(r["memory_id"] == "mem_a" for r in res)
        assert vectors.rerank_auth_results == [True, True]
        assert auth_mem_calls == 1, f"Expected 1 memory scan, got {auth_mem_calls}"
        assert recall_rec_calls == 0, f"Expected 0 redundant _recall_records, got {recall_rec_calls}"

        # Now prove fail-closed when in-memory config toggles during rerank!
        vectors.rerank_auth_results.clear()
        vectors.mutate_config_on_rerank = True
        res2 = await authority.memory.recall(ev, "三文鱼", for_injection=True)
        assert vectors.rerank_auth_results == [True, True, False]
        assert res2 == []  # Post-rerank re-checks DB/policy and fails closed!
    finally:
        await hooks.owner_living_cache.close()
        await db.engine.dispose()


def test_bind_checkpoint_messages_prefix_cache_and_tamper_rejection():
    _BIND_PREFIX_CACHE.clear()
    scope = '["aiocqhttp","default","99999","FriendMessage","10001"]'
    persona = "Gemini"

    # Build a valid 14-message chain with base_digest on every linked node.
    history: list[dict] = []
    acc_native: dict[str, str] = {}
    acc_ext: dict[tuple[str, str], str] = {}
    prev_idx = None
    prev_role = ""
    for i in range(14):
        role = "user" if i % 2 == 0 else "assistant"
        sid = f"msg_{i}"
        srev = _rev(sid)
        binding: dict = {
            "version": 1,
            "scope": scope,
            "persona_id": persona,
            "source_refs": [[sid, srev]],
            "complete": True,
        }
        if prev_idx is not None:
            binding["base"] = prev_idx
            binding["base_digest"] = _binding_digest(
                scope,
                persona,
                True,
                acc_native.items(),
                ((ns, esid, erev) for (ns, esid), erev in acc_ext.items()),
                role=prev_role,
            )
        ext_list = []
        if i % 3 == 0:
            esid = f"ext_{i}"
            erev = _rev(esid)
            ext_list.append(
                {
                    "scope": scope,
                    "persona_id": persona,
                    "namespace": "companion_memory",
                    "source_id": esid,
                    "revision": erev,
                }
            )
            acc_ext[("companion_memory", esid)] = erev
            binding["external_refs"] = ext_list
        acc_native[sid] = srev
        history.append({"role": role, "content": f"turn {i}", "_source_binding": binding})
        prev_idx = i
        prev_role = role

    # Cold load of first 12 messages -> populates prefix cache.
    msgs_12 = bind_checkpoint_messages(copy.deepcopy(history[:12]))
    assert len(msgs_12) == 12
    # Mutating returned Message must not affect subsequent warm calls.
    msgs_12[0].content = "MUTATED"

    # Incremental append (+2 messages) reuses prefix of 12 and validates last 2.
    msgs_14 = bind_checkpoint_messages(copy.deepcopy(history))
    assert len(msgs_14) == 14
    assert msgs_14[0].content == "turn 0"
    assert msgs_14[13]._source_binding is not None
    assert len(msgs_14[13]._source_binding.source_refs) == 14

    # Tamper 1: corrupted base_digest in the cached prefix MUST raise ValueError.
    tampered_digest = copy.deepcopy(history)
    tampered_digest[5]["_source_binding"]["base_digest"] = "0000000000000000"
    with pytest.raises(ValueError, match="Invalid prior history source binding"):
        bind_checkpoint_messages(tampered_digest)

    # Tamper 2: bool/int type confusion ("complete": 1 instead of True) MUST raise ValueError.
    tampered_bool = copy.deepcopy(history)
    tampered_bool[3]["_source_binding"]["complete"] = 1
    with pytest.raises(ValueError, match="Invalid history source binding"):
        bind_checkpoint_messages(tampered_bool)

    # Tamper 3: version: True (bool instead of int 1) MUST raise ValueError.
    tampered_ver = copy.deepcopy(history)
    tampered_ver[2]["_source_binding"]["version"] = True
    with pytest.raises(ValueError, match="Invalid persisted history source binding"):
        bind_checkpoint_messages(tampered_ver)

    # Tamper 4: explicit _source_binding: None MUST raise ValueError.
    tampered_none = copy.deepcopy(history)
    tampered_none[4]["_source_binding"] = None
    with pytest.raises(ValueError, match="Invalid persisted history source binding"):
        bind_checkpoint_messages(tampered_none)

    # Tamper 5: conflicting revision for an ancestor native ref in newly appended tail.
    tampered_conflict = copy.deepcopy(history)
    tampered_conflict[13]["_source_binding"]["source_refs"].append(
        ["msg_0", _rev("different_rev")]
    )
    with pytest.raises(ValueError, match="Conflicting history source binding revision"):
        bind_checkpoint_messages(tampered_conflict)

    # Shorter matching prefix slice MUST NOT truncate the longer cached prefix.
    cached_before = next(iter(_BIND_PREFIX_CACHE.values()))
    assert len(cached_before) == 14
    msgs_10 = bind_checkpoint_messages(copy.deepcopy(history[:10]))
    assert len(msgs_10) == 10
    cached_after = next(iter(_BIND_PREFIX_CACHE.values()))
    assert len(cached_after) == 14


@pytest.mark.asyncio
async def test_shared_available_many_preserves_local_continuity_and_filters_tombstones_and_supersedes(
    tmp_path: Path,
):
    """Prove hybrid available_many record sharing preserves LOCAL_CONTINUITY_TYPES
    (behavior/commitment/open_task) AND applies current_personal_records() filtering
    (dropping resolved tombstones, superseded rules, and third-party keyed records)."""
    db_file = tmp_path / "continuity_share.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        cfg = {
            "capabilities": {"memory": True, "identity": True},
            "identity": {"owner_ids": ["10001"]},
            "memory": {
                "memory_injection": {"enabled": True, "top_k": 10, "max_chars": 4000},
                "memory_tools": {"enable_recall_tool": True},
                "scope_control": {"group_recall_enabled": True, "private_recall_enabled": True},
                "visibility": {"allow_self_timeline_everywhere": True},
                "retrieval": {
                    "mode": "hybrid",
                    "embedding_enabled": True,
                    "rerank_candidate_multiplier": 5,
                    "rerank_candidate_limit": 32,
                },
                "retrieval_advanced": {
                    "embedding_score_threshold": 0.1,
                    "embedding_weight": 0.55,
                    "embedding_top_k": 32,
                    "embedding_max_text_chars": 1200,
                    "embedding_candidate_limit": 1200,
                },
            },
        }
        sources = SourceManager(db)

        async def read_source(message_id: str, *, event=None, revision=None):
            return await sources.read(event, message_id, revision=revision)

        ctx = SimpleNamespace(
            db=db,
            _db=db,
            sources=sources,
            read_source=read_source,
            platform_state=None,
            companion_configuration=cfg,
            companion_auth_generation=0,
            get_config=lambda _umo=None: {},
        )
        authority = CompanionManager(ctx)
        ctx.companion = authority
        mem_refs = MemoryReferences(ctx)
        mem_refs.initialize()
        hooks = CompanionHooks(ctx)
        ctx.companion_hooks = hooks
        notes = CompanionNotes(ctx)
        notes.initialize()
        ctx.companion_notes = notes

        ev = _make_event("三文鱼计划提醒", message_id="SRC1", sender_id="10001", self_id="99999")
        ev.set_extra("_companion_hook_owner", hooks)
        await sources.record(SourceManager.freeze(ev))
        domain = authority.domain(ev)
        async with db.get_db() as session:
            src_row = await sources.read_in_session(session, ev, "SRC1")
        src_rev = src_row["revision"]
        now_ts = time.time()

        # Seed:
        # 1. fact (non-continuity)
        # 2. active local behavior (older + newer correction with same _behavior_key)
        # 3. active local open_task
        # 4. resolved commitment tombstone (MUST be filtered out!)
        # 5. unrelated third-party speaker keyed behavior in private chat (MUST be filtered out!)
        seeded = [
            (
                "fact_1",
                {
                    "content": "主人喜欢吃三文鱼",
                    "memory_type": "fact",
                    "importance": 0.8,
                    "created_at": now_ts - 50,
                },
                now_ts - 50,
            ),
            (
                "beh_old",
                {
                    "content": "旧规则：每天早起提醒喝水",
                    "memory_type": "behavior",
                    "_behavior_key": "morning_rule",
                    "subject_id": "10001",
                    "importance": 0.9,
                    "created_at": now_ts - 40,
                },
                now_ts - 40,
            ),
            (
                "beh_new",
                {
                    "content": "新规则：周末睡到自然醒不用提醒",
                    "memory_type": "behavior",
                    "_behavior_key": "morning_rule",
                    "subject_id": "10001",
                    "importance": 0.9,
                    "created_at": now_ts - 10,
                },
                now_ts - 10,
            ),
            (
                "task_open",
                {
                    "content": "周五晚上一起制定三文鱼大餐计划",
                    "memory_type": "open_task",
                    "_continuity_key": "salmon_plan",
                    "continuity_status": "open",
                    "subject_id": "10001",
                    "importance": 0.9,
                    "created_at": now_ts - 20,
                },
                now_ts - 20,
            ),
            (
                "task_closed",
                {
                    "content": "已经完成的三文鱼采购清单",
                    "memory_type": "commitment",
                    "_continuity_key": "salmon_buy",
                    "continuity_status": "resolved",
                    "subject_id": "10001",
                    "importance": 0.9,
                    "created_at": now_ts - 15,
                },
                now_ts - 15,
            ),
            (
                "beh_other_speaker",
                {
                    "content": "第三方路人的专属称呼规则",
                    "memory_type": "behavior",
                    "_behavior_key": "nickname_rule",
                    "subject_id": "77777",
                    "importance": 0.9,
                    "created_at": now_ts - 5,
                },
                now_ts - 5,
            ),
        ]
        async with db.get_db() as session:
            for mid, payload, c_at in seeded:
                session.add(
                    CompanionHead(
                        domain=domain, kind="memory", entry_id=mid, revision=1, allowed=True
                    )
                )
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id=mid,
                        revision=1,
                        payload=json.dumps(payload, ensure_ascii=False),
                        source_refs=json.dumps([{"message_id": "SRC1", "revision": src_rev}]),
                        created_at=c_at,
                    )
                )
            await session.commit()

        class FakeProvider:
            provider_config = {"id": "fake_emb"}

            def get_dim(self):
                return 3

        fake_emb = FakeProvider()

        class FakeVectors:
            _closed = False

            def __init__(self):
                self.context = ctx
                self.indexer = MemoryVectorIndex(ctx, self)

            def _route(self, kind):
                if kind == "embedding":
                    return (fake_emb, "cfg-emb-1", 3000)
                return None

            async def query(self, event, query, *, authorize=None, authorize_result=None):
                if authorize is not None:
                    assert await authorize()
                if authorize_result is not None:
                    assert await authorize_result()
                return SimpleNamespace(
                    provider_id="fake_emb",
                    configuration_hash="cfg-emb-1",
                    values=(1.0, 0.0, 0.0),
                )

        vectors = FakeVectors()
        ctx.companion_vectors = vectors

        # Complete vector job only for fact_1 (LOCAL_CONTINUITY_TYPES are never vector-indexed).
        async with db.get_db() as session:
            from astrbot.core.db.po import CompanionVectorJob

            th = hashlib.sha256(
                vectors.indexer._embedding_text(seeded[0][1], "memory").encode()
            ).hexdigest()
            session.add(
                CompanionVectorJob(
                    domain=domain,
                    identity="job_fact_1",
                    memory_id="fact_1",
                    memory_revision=1,
                    provider_id="fake_emb",
                    configuration_hash="cfg-emb-1",
                    text_hash=th,
                    state="complete",
                    values=json.dumps([1.0, 0.0, 0.0]),
                    created_at=now_ts,
                    updated_at=now_ts,
                )
            )
            await session.commit()

        res = await authority.memory.recall(ev, "三文鱼计划提醒", for_injection=True)
        recalled_ids = {r["memory_id"] for r in res}
        # Must include active fact, newer local behavior, and active open_task!
        assert "fact_1" in recalled_ids
        assert "beh_new" in recalled_ids, f"Local behavior dropped! got={recalled_ids}"
        assert "task_open" in recalled_ids, f"Local open_task dropped! got={recalled_ids}"
        # Must NOT leak superseded behavior, resolved tombstone, or third-party keyed record!
        assert "beh_old" not in recalled_ids, f"Superseded behavior leaked! got={recalled_ids}"
        assert "task_closed" not in recalled_ids, f"Resolved tombstone leaked! got={recalled_ids}"
        assert "beh_other_speaker" not in recalled_ids, (
            f"Third-party keyed record leaked! got={recalled_ids}"
        )
    finally:
        await hooks.owner_living_cache.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_rerank_fast_path_fails_closed_on_legacy_expiry_custom_policy_and_bool_int_confusion(
    tmp_path: Path,
):
    db_file = tmp_path / "rerank_fail_closed.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        cfg = {
            "capabilities": {"memory": True, "identity": True},
            "identity": {"owner_ids": ["10001"]},
            "memory": {
                "memory_injection": {"enabled": True, "top_k": 1, "max_chars": 1800},
                "memory_tools": {"enable_recall_tool": True},
                "scope_control": {"group_recall_enabled": True, "private_recall_enabled": True},
                "visibility": {"allow_self_timeline_everywhere": False},
                "retrieval": {
                    "mode": "basic",
                    "embedding_enabled": False,
                    "rerank_candidate_multiplier": 5,
                    "rerank_candidate_limit": 32,
                },
            },
        }
        sources = SourceManager(db)

        async def read_source(message_id: str, *, event=None, revision=None):
            return await sources.read(event, message_id, revision=revision)

        ctx = SimpleNamespace(
            db=db,
            _db=db,
            sources=sources,
            read_source=read_source,
            platform_state=None,
            companion_configuration=cfg,
            companion_auth_generation=0,
            get_config=lambda _umo=None: {},
        )
        authority = CompanionManager(ctx)
        ctx.companion = authority
        mem_refs = MemoryReferences(ctx)
        mem_refs.initialize()
        hooks = CompanionHooks(ctx)
        ctx.companion_hooks = hooks
        notes = CompanionNotes(ctx)
        notes.initialize()
        ctx.companion_notes = notes

        ev = _make_event("三文鱼", message_id="SRC1", sender_id="10001", self_id="99999")
        ev.set_extra("_companion_hook_owner", hooks)
        await sources.record(SourceManager.freeze(ev))
        domain = authority.domain(ev)
        async with db.get_db() as session:
            src_row = await sources.read_in_session(session, ev, "SRC1")
        src_rev = src_row["revision"]

        # Seed a time-bounded legacy memory whose valid_to expires mid-rerank, plus a durable memory.
        now_ts = time.time()
        expiring_payload = {
            "content": "限时三文鱼优惠券",
            "memory_type": "fact",
            "importance": 0.95,
            "created_at": now_ts - 10,
            "_legacy_import": True,
            "valid_to": now_ts + 0.15,
        }
        durable_payload = {
            "content": "主人最爱吃挪威三文鱼",
            "memory_type": "fact",
            "importance": 0.8,
            "created_at": now_ts - 20,
        }
        async with db.get_db() as session:
            for mid, pl in [("leg_exp", expiring_payload), ("mem_keep", durable_payload)]:
                session.add(
                    CompanionHead(
                        domain=domain, kind="memory", entry_id=mid, revision=1, allowed=True
                    )
                )
                session.add(
                    CompanionRevision(
                        domain=domain,
                        kind="memory",
                        entry_id=mid,
                        revision=1,
                        payload=json.dumps(pl, ensure_ascii=False),
                        source_refs=json.dumps([{"message_id": "SRC1", "revision": src_rev}]),
                        created_at=now_ts,
                    )
                )
            await session.commit()

        class FakeRerankProvider:
            provider_config = {"id": "fake_rr"}

        fake_rr = FakeRerankProvider()

        class RerankVectors:
            _closed = False

            def __init__(self):
                self.context = ctx
                self.mode = "expire_legacy"
                self.auth_after_mutate = None

            def _route(self, kind):
                if kind == "rerank":
                    return (fake_rr, "cfg-rr-1", 3000)
                return None

            async def rerank(self, event, query, documents, *, top_n=None, authorize=None):
                if self.mode == "expire_legacy":
                    # Wait until leg_exp's valid_to expires!
                    await asyncio.sleep(0.25)
                    if authorize is not None:
                        self.auth_after_mutate = await authorize()
                elif self.mode == "bool_int_confusion":
                    # Mutate top_k from int 1 to bool True (1 == True in Python!)
                    cfg["memory"]["memory_injection"]["top_k"] = True
                    if authorize is not None:
                        try:
                            self.auth_after_mutate = await authorize()
                        except ValueError:
                            self.auth_after_mutate = "ValueError"
                return [(0, 0.99), (1, 0.5)]

        vectors = RerankVectors()
        ctx.companion_vectors = vectors

        # Case 1: legacy valid_to expires mid-rerank -> authorize() returns False AND post-rerank
        # MUST NOT serve the expired legacy record!
        res = await authority.memory.recall(ev, "三文鱼", for_injection=True)
        assert vectors.auth_after_mutate is False
        assert all(r["memory_id"] != "leg_exp" for r in res)

        # Case 2: bool/int confusion (top_k = 1 -> True) MUST NOT fool snapshot equality!
        cfg["memory"]["memory_injection"]["top_k"] = 1
        # Add second durable memory so rerank runs with 2 valid candidates.
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=domain, kind="memory", entry_id="mem_keep2", revision=1, allowed=True
                )
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="memory",
                    entry_id="mem_keep2",
                    revision=1,
                    payload=json.dumps(
                        {
                            "content": "三文鱼刺身很新鲜",
                            "memory_type": "fact",
                            "importance": 0.7,
                            "created_at": now_ts - 30,
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "SRC1", "revision": src_rev}]),
                    created_at=now_ts,
                )
            )
            await session.commit()
        vectors.mode = "bool_int_confusion"
        vectors.auth_after_mutate = None
        with pytest.raises(ValueError, match="Invalid configured memory injection budget"):
            await authority.memory.recall(ev, "三文鱼", for_injection=True)
        assert vectors.auth_after_mutate == "ValueError"

        # Case 3: legacy int-only stamp format MUST fail closed after a WAL-advancing
        # clean source_heads insert (which bumps _companion_scope_stamp, not global id=1).
        s_now = _authority_commit_stamp(db)
        assert s_now is not None
        legacy_int_stamp = (s_now[0], s_now[1][0])
        with closing(sqlite3.connect(str(db_file))) as raw:
            raw.execute(
                "INSERT INTO source_heads (scope, source_id, revision, allowed, conflicted) "
                "VALUES ('other-scope', 'src_clean', ?, 1, 0)",
                (_rev("src_clean"),),
            )
            raw.commit()
        assert not _authority_stamp_matches(db, legacy_int_stamp)

        # Case 4: custom non-builtin external_source_policies MUST disable fast path
        # so rerank authorize() falls back to DB/policy verification.
        cfg["memory"]["memory_injection"]["top_k"] = 6
        sources.external_source_policies["custom_ext"] = lambda *_a, **_kw: True
        recall_rec_calls = 0
        orig_rr = authority.memory._recall_records

        async def spy_rr(*a, **kw):
            nonlocal recall_rec_calls
            recall_rec_calls += 1
            return await orig_rr(*a, **kw)

        authority.memory._recall_records = spy_rr
        vectors.mode = "custom_policy"

        async def rerank_custom(event, query, documents, *, top_n=None, authorize=None):
            if authorize is not None:
                assert await authorize()
            return [(0, 0.9), (1, 0.8)]

        vectors.rerank = rerank_custom
        await authority.memory.recall(ev, "三文鱼", for_injection=True)
        # Expect initial scan + rerank authorize() DB check + post-rerank DB check (> 1).
        assert recall_rec_calls >= 2
    finally:
        await hooks.owner_living_cache.close()
        await db.engine.dispose()
