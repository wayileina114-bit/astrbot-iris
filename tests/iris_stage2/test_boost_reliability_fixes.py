"""Comprehensive regressions for P0-1, P0-2, and P1 runtime reliability fixes."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiocqhttp.exceptions import ActionFailed

from astrbot.core.agent.message import (
    CheckpointData,
    HistorySourceBinding,
    Message,
    SourceReference,
    TextPart,
    bind_checkpoint_messages,
    bind_recent_checkpoint_messages,
    dump_messages_with_checkpoints,
)
from astrbot.core.astr_main_agent import finalize_nextgen_turn_telemetry
from astrbot.core.companion.notes import CompanionNotes
from astrbot.core.companion.semantic import memory_semantic_scores
from astrbot.core.companion.soul.service import ensure_companion_turn_context
from astrbot.core.companion.vector_index import (
    _authority_commit_stamp,
    _authority_stamp_matches,
    _sqlite_commit_stamp,
)
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ConversationV2,
    ExternalActionJob,
    ExternalSourceHead,
    ExternalSourceRevision,
    ProviderStat,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.button_interaction import _ButtonCallbackRegistry
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)
from astrbot.core.platform_state import PlatformSendBlocked
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.utils.turn_timing import TurnTiming, attach_turn_timing
from scripts.compact_conversation_bindings import (
    compact_history_records,
    run_compaction,
)
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


def _hex64(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_authority_commit_stamp_ignores_noise_tables_and_catches_authority_writes(
    tmp_path,
):
    """Noise writes (external_action_jobs/provider_stats/conversations) keep authority stamp valid."""
    db_path = str(tmp_path / "auth_stamp.db")
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain="d", kind="memory", entry_id="m1", revision=1, allowed=True
                )
            )
            await session.commit()

        wal0 = _sqlite_commit_stamp(db)
        auth0 = _authority_commit_stamp(db)
        assert wal0 is not None
        assert auth0 is not None
        assert _authority_stamp_matches(db, auth0)

        # Write to noise tables: external_action_jobs + provider_stats + conversations.
        now = datetime.now(UTC).timestamp()
        async with db.get_db() as session:
            session.add(
                ExternalActionJob(
                    job_id="job-1",
                    account="acc",
                    namespace="embedding",
                    domain="d",
                    fingerprint="fp1",
                    source_refs="[]",
                    claim_token="",
                    state="acknowledged",
                    request="{}",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                ProviderStat(
                    agent_type="internal",
                    status="completed",
                    umo="aiocqhttp:FriendMessage:200",
                    provider_id="p1",
                    token_input_other=10,
                    token_input_cached=0,
                    token_output=5,
                    start_time=now,
                    end_time=now,
                )
            )
            await session.commit()

        wal1 = _sqlite_commit_stamp(db)
        assert wal1 != wal0  # Raw WAL moved!
        assert _authority_stamp_matches(db, auth0)  # Authority stamp still matches!

        # External independent SQLite connection updates an authority table -> MUST fail closed!
        conn2 = sqlite3.connect(db_path)
        try:
            conn2.execute("PRAGMA journal_mode=WAL")
            conn2.execute(
                "UPDATE companion_heads SET allowed=0 WHERE domain='d' AND entry_id='m1'"
            )
            conn2.commit()
        finally:
            conn2.close()

        assert not _authority_stamp_matches(db, auth0)
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_semantic_scores_reuses_stamp_despite_external_action_job_write(tmp_path):
    """vectors.query() writing external_action_jobs does not bust semantic_stamp_reused."""
    db_path = str(tmp_path / "sem_noise.db")
    db = SQLiteDatabase(db_path)
    await db.initialize()
    domain = json.dumps(
        ["aiocqhttp", "default", SELF_ID, PERSONA, "FriendMessage", OWNER_ID],
        separators=(",", ":"),
    )
    try:
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=domain, kind="memory", entry_id="m1", revision=1, allowed=True
                )
            )
            await session.commit()

        row = {
            "memory_id": "m1",
            "memory_revision": 1,
            "provider_id": "p1",
            "configuration_hash": "fp1",
            "text_hash": "h1",
            "values": (1.0, 0.0),
        }
        calls = 0

        class FakeIndexer:
            _closed = False
            database = db

            async def available(self, _event, kind="memory", **_kwargs):
                nonlocal calls
                if kind == "memory":
                    calls += 1
                return [row] if kind == "memory" else []

        provider = SimpleNamespace()

        class FakeVectors:
            _closed = False
            indexer = FakeIndexer()
            context = SimpleNamespace(
                companion=SimpleNamespace(domain=lambda _e: domain),
                companion_configuration={"memory": {}},
                companion_notes=SimpleNamespace(current=lambda _e: False),
            )

            def _route(self, _kind):
                return (provider, "fp1", 5.0)

            async def query(
                self, _event, _query, *, authorize=None, authorize_result=None
            ):
                # Simulate durable embedding job write + provider stat flush during query!
                now = datetime.now(UTC).timestamp()
                async with db.get_db() as session:
                    session.add(
                        ExternalActionJob(
                            job_id="emb-job-1",
                            account="acc",
                            namespace="memory_embedding",
                            domain=domain,
                            fingerprint="fp-emb",
                            source_refs="[]",
                            claim_token="",
                            state="acknowledged",
                            request="{}",
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    await session.commit()
                if authorize_result is not None and not await authorize_result():
                    return None
                return SimpleNamespace(
                    provider_id="p1", configuration_hash="fp1", values=(1.0, 0.0)
                )

        timing = TurnTiming(turn_id="t-sem", enabled=True)
        extras: dict[str, object] = {}
        ev = SimpleNamespace(
            get_group_id=lambda: "",
            get_sender_id=lambda: OWNER_ID,
            get_extra=lambda k, d=None: extras.get(k, d),
            set_extra=lambda k, v: extras.__setitem__(k, v),
        )
        attach_turn_timing(ev, timing)
        vec, scores = await memory_semantic_scores(
            ev, "hello", FakeVectors(), {"embedding_score_threshold": 0.1}
        )
        assert vec is not None
        assert ("m1", 1) in scores
        assert calls == 1
        assert timing.counters.get("semantic_stamp_reused") == 1
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_notes_fast_external_head_precheck_short_circuits_stale_note(
    tmp_path, monkeypatch
):
    """Stale note failing on a late external_source skips 800 native refs and earlier external checks."""
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = manager.context
    notes = CompanionNotes(ctx)
    notes.initialize()
    try:
        ev = _make_qq_event(
            ctx, OWNER_DM, message_id="m-note-1", sender_id=OWNER_ID, text="hi"
        )
        src_rev = await seed_real_source(
            db, sources, ev, "m-note-1", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)
        sources.external_source_policies["test_ext"] = lambda *_args: True

        # Seed 5 external sources; the 5th is at rev_new while the note pins rev_old.
        ext_refs = []
        async with db.get_db() as session:
            for idx in range(5):
                payload = json.dumps({"idx": idx, "dependencies": []})
                rev = hashlib.sha256(payload.encode()).hexdigest()
                sid = f"ext-{idx}"
                session.add(
                    ExternalSourceHead(
                        scope=scope,
                        namespace="test_ext",
                        source_id=sid,
                        revision=rev,
                        allowed=True,
                    )
                )
                session.add(
                    ExternalSourceRevision(
                        scope=scope,
                        namespace="test_ext",
                        source_id=sid,
                        revision=rev,
                        payload=payload,
                    )
                )
                expected_rev = _hex64("stale-rev") if idx == 4 else rev
                ext_refs.append(
                    {
                        "namespace": "test_ext",
                        "source_id": sid,
                        "revision": expected_rev,
                    }
                )
            note_domain = notes.domain(ev)
            note_payload = json.dumps(
                {
                    "title": "stale-note",
                    "content": "body",
                    "session_id": OWNER_ID,
                    "origin_scope": scope,
                    "external_sources": ext_refs,
                },
                ensure_ascii=False,
            )
            session.add(
                CompanionHead(
                    domain=note_domain,
                    kind="note",
                    entry_id="note-stale-1",
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=note_domain,
                    kind="note",
                    entry_id="note-stale-1",
                    revision=1,
                    payload=note_payload,
                    source_refs=json.dumps(
                        [{"scope": scope, "message_id": "m-note-1", "revision": src_rev}]
                    ),
                    created_at=1700000000.0,
                )
            )
            await session.commit()

        native_calls = 0
        orig_retained = sources.retained_source_states_in_session

        async def spy_retained(*args, **kwargs):
            nonlocal native_calls
            native_calls += 1
            return await orig_retained(*args, **kwargs)

        monkeypatch.setattr(sources, "retained_source_states_in_session", spy_retained)

        async with db.get_db() as session:
            sources.share_source_validation_rows(session)
            found = await notes.records(session, ev)
        assert found == []
        # Fast head-revision precheck rejected BEFORE touching native source_refs!
        assert native_calls == 0
    finally:
        await notes.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


def test_dump_delta_and_bind_recent_match_full_roundtrip():
    """start_index delta dump and bind_recent_checkpoint_messages match full dump/bind exactly."""
    scope = '["aiocqhttp","default","100","p1","FriendMessage","200"]'
    persona = "p1"
    msgs: list[Message] = []
    prev_binding = None
    for i in range(40):
        role = "user" if i % 2 == 0 else "assistant"
        ref = (f"msg-{i}", _hex64(f"msg-{i}"))
        ext = (
            (
                SourceReference(
                    scope=scope,
                    persona_id=persona,
                    namespace="companion_memory",
                    source_id=f"mem-{i}",
                    revision=_hex64(f"mem-{i}"),
                ),
            )
            if i % 5 == 0
            else ()
        )
        binding = HistorySourceBinding(
            scope=scope,
            persona_id=persona,
            source_refs=(ref,),
            complete=True,
            base=prev_binding,
            external_refs=ext,
        )
        m = Message(role=role, content=f"text-{i}")
        m._source_binding = binding
        if i in (10, 25):
            m._checkpoint_after = CheckpointData(id=f"ckpt-{i}")
        msgs.append(m)
        prev_binding = binding

    full_dumped = dump_messages_with_checkpoints(msgs)
    # Prefix is first 36 messages -> 36 + 2 checkpoints = 38 records.
    delta_dumped = dump_messages_with_checkpoints(msgs, start_index=36)
    assert len(delta_dumped) == 4
    recombined = full_dumped[:38] + delta_dumped
    restored_full = bind_checkpoint_messages(full_dumped)
    restored_recombined = bind_checkpoint_messages(recombined)
    assert len(restored_full) == len(restored_recombined) == 40
    for a, b in zip(restored_full, restored_recombined):
        assert a.role == b.role and a.content == b.content
        assert a._source_binding.source_refs == b._source_binding.source_refs
        assert a._source_binding.external_refs == b._source_binding.external_refs

    # bind_recent_checkpoint_messages returns exact last 6 messages with identical resolved refs.
    tail = bind_recent_checkpoint_messages(full_dumped, limit=6)
    assert len(tail) == 6
    for a, b in zip(restored_full[-6:], tail):
        assert a.role == b.role and a.content == b.content
        assert a._source_binding.source_refs == b._source_binding.source_refs
        assert a._source_binding.external_refs == b._source_binding.external_refs

    # Corrupted base_digest in active tail chain MUST fail closed with ValueError.
    corrupted = [dict(r) for r in full_dumped]
    last_b = dict(corrupted[-1]["_source_binding"])
    last_b["base_digest"] = "0000000000000000"
    corrupted[-1]["_source_binding"] = last_b
    with pytest.raises(ValueError, match="Invalid prior history source binding"):
        bind_recent_checkpoint_messages(corrupted, limit=6)


@pytest.mark.asyncio
async def test_offline_compaction_script_dry_run_apply_and_lossless_fields(tmp_path):
    """Offline compactor shrinks legacy cumulative bindings while preserving every extra field."""
    db_path = tmp_path / "compact_test.db"
    db = SQLiteDatabase(str(db_path))
    await db.initialize()
    scope = '["aiocqhttp","default","100","p1","FriendMessage","200"]'
    persona = "p1"
    cumulative_refs = []
    cumulative_ext = []
    legacy_records = []
    for i in range(40):
        cumulative_refs.append([f"m-{i}", _hex64(f"m-{i}")])
        if i % 3 == 0:
            cumulative_ext.append(
                {
                    "scope": scope,
                    "persona_id": persona,
                    "namespace": "companion_memory",
                    "source_id": f"e-{i}",
                    "revision": _hex64(f"e-{i}"),
                }
            )
        rec = {
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"hello-{i}",
            "_turn_segment_id": f"turn:{i // 2}:{i % 2}",
            "_source_binding": {
                "version": 1,
                "scope": scope,
                "persona_id": persona,
                "source_refs": list(cumulative_refs),
                "complete": True,
                **(
                    {"external_refs": list(cumulative_ext)}
                    if cumulative_ext
                    else {}
                ),
            },
        }
        if i == 15:
            rec["_delivery_intent_id"] = "intent-share-1"
            rec["reasoning_content"] = "thinking..."
        legacy_records.append(rec)
        if i == 20:
            legacy_records.append({"role": "_checkpoint", "content": {"id": "ck-20"}})

    try:
        raw_before = json.dumps(legacy_records, ensure_ascii=False, separators=(",", ":"))
        async with db.get_db() as session:
            session.add(
                ConversationV2(
                    conversation_id="cid-legacy-1",
                    platform_id="default",
                    user_id="aiocqhttp:FriendMessage:200",
                    content=legacy_records,
                    persona_id=persona,
                )
            )
            await session.commit()
    finally:
        await db.engine.dispose()

    # Dry-run verifies compaction without mutating DB.
    dry = run_compaction(db_path, apply=False, cids=["cid-legacy-1"], min_bytes=0)
    assert len(dry) == 1
    assert dry[0].verified is True
    assert dry[0].applied is False
    assert dry[0].after_bytes < dry[0].before_bytes * 0.35

    # Apply with explicit backup path.
    bak = tmp_path / "backup.db"
    applied = run_compaction(
        db_path, apply=True, cids=["cid-legacy-1"], min_bytes=0, backup_path=bak
    )
    assert applied[0].applied is True
    assert bak.is_file()

    # Verify DB content preserves all extra fields and exact bindings.
    conn = sqlite3.connect(str(db_path))
    try:
        raw_after = conn.execute(
            "SELECT CAST(content AS TEXT) FROM conversations WHERE conversation_id='cid-legacy-1'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert len(raw_after) < len(raw_before) * 0.35
    parsed_after = json.loads(raw_after)
    assert parsed_after[15]["_delivery_intent_id"] == "intent-share-1"
    assert parsed_after[15]["reasoning_content"] == "thinking..."
    assert parsed_after[21] == {"role": "_checkpoint", "content": {"id": "ck-20"}}
    # Running again is a no-op (idempotent).
    compacted_again, _ = compact_history_records(parsed_after)
    assert len(bind_checkpoint_messages(compacted_again)) == 40


@pytest.mark.asyncio
async def test_non_friend_json_card_dropped_and_send_error_gracefully_blocked():
    """Non-friend JSON cards are skipped before LLM; ActionFailed(result=16) raises PlatformSendBlocked."""
    AiocqhttpMessageEvent._non_friend_blocked.clear()

    # 1. Outbound ActionFailed(retcode=100, result=16) -> PlatformSendBlocked + cached.
    bot = SimpleNamespace(
        send_private_msg=AsyncMock(
            side_effect=ActionFailed(
                {
                    "retcode": 100,
                    "wording": "发送失败，请先添加对方为好友 (result=16)",
                }
            )
        )
    )
    with pytest.raises(PlatformSendBlocked):
        await AiocqhttpMessageEvent._dispatch_send(
            bot,
            None,
            is_group=False,
            session_id="2010741172",
            messages=[{"type": "text", "data": {"text": "hi"}}],
        )
    assert AiocqhttpMessageEvent._is_known_non_friend("", "2010741172")

    # 2. Inbound adapter tests.
    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter._friend_ids_cache = {}
    adapter.bot = SimpleNamespace(
        call_action=AsyncMock(return_value=[{"user_id": 111}, {"user_id": 222}])
    )

    from aiocqhttp import Event as CQEvent

    # Known non-friend blocked immediately.
    ev_known = CQEvent(
        post_type="message",
        message_type="private",
        sub_type="friend",
        self_id=999,
        message_id=1,
        sender={"user_id": 2010741172, "nickname": "svc"},
        message=[{"type": "json", "data": {"data": '{"app":"com.tencent.miniapp"}'}}],
    )
    assert await adapter.convert_message(ev_known) is None

    # Clear cache and test friend_list check on pure JSON card from non-friend.
    AiocqhttpMessageEvent._non_friend_blocked.clear()
    assert await adapter.convert_message(ev_known) is None
    assert AiocqhttpMessageEvent._is_known_non_friend("999", "2010741172")

    # Actual friend sending a pure JSON card passes through!
    ev_friend = CQEvent(
        post_type="message",
        message_type="private",
        sub_type="friend",
        self_id=999,
        message_id=2,
        sender={"user_id": 111, "nickname": "friend"},
        message=[{"type": "json", "data": {"data": '{"app":"com.tencent.structmsg"}'}}],
    )
    abm_friend = await adapter.convert_message(ev_friend)
    assert abm_friend is not None
    assert abm_friend.sender.user_id == "111"

    # sub_type="other" pure JSON card dropped without calling get_friend_list.
    adapter.bot.call_action.reset_mock()
    ev_other = CQEvent(
        post_type="message",
        message_type="private",
        sub_type="other",
        self_id=999,
        message_id=3,
        sender={"user_id": 333333, "nickname": "stranger"},
        message=[{"type": "json", "data": {"data": '{"app":"com.tencent.notify"}'}}],
    )
    assert await adapter.convert_message(ev_other) is None
    adapter.bot.call_action.assert_not_awaited()

    # friend_add notice clears non-friend block.
    ev_add = CQEvent(
        post_type="notice",
        notice_type="friend_add",
        self_id=999,
        user_id=2010741172,
    )
    await adapter.convert_message(ev_add)
    assert not AiocqhttpMessageEvent._is_known_non_friend("999", "2010741172")


@pytest.mark.asyncio
async def test_preflight_history_reuses_snapshot_across_message_copies_and_fails_closed(
    tmp_path, monkeypatch
):
    """provider_view reuses preflight snapshot after visual/context model_copy while preserving new content."""
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = manager.context
    try:
        ev = _make_qq_event(
            ctx, OWNER_DM, message_id="m-pf-1", sender_id=OWNER_ID, text="look at this"
        )
        rev1 = await seed_real_source(
            db, sources, ev, "m-pf-1", sender_id=OWNER_ID, text="look at this"
        )
        req = ProviderRequest(prompt="look at this")
        await hooks.prepare(ev, req)

        timing = TurnTiming(turn_id="t-pf", enabled=True)
        attach_turn_timing(ev, timing)
        scope = sources._scope(ev)
        turn_ctx = ensure_companion_turn_context(ctx, ev, req=req)
        assert turn_ctx is not None
        binding = HistorySourceBinding(
            scope=scope,
            persona_id=PERSONA,
            source_refs=(("m-pf-1", rev1),),
            complete=True,
        )
        m_sys = Message(role="system", content="sys")
        m_usr = Message(role="user", content="look at this")
        m_usr._source_binding = binding

        # Call 1: preflight (record_exposure=False)
        out1 = await manager.history.provider_view(
            ev, [m_sys, m_usr], record_exposure=False
        )
        assert len(out1) == 2

        # Simulate visual.for_messages() creating a new Message copy + noise WAL write.
        m_usr_visual = m_usr.model_copy(
            update={"content": [TextPart(text="look at this [image described]")]}
        )
        assert id(m_usr_visual) != id(m_usr)
        assert m_usr_visual._source_binding is binding

        now = datetime.now(UTC).timestamp()
        async with db.get_db() as session:
            session.add(
                ProviderStat(
                    agent_type="internal",
                    status="completed",
                    umo="aiocqhttp:FriendMessage:200",
                    provider_id="p1",
                    token_input_other=1,
                    token_input_cached=0,
                    token_output=1,
                    start_time=now,
                    end_time=now,
                )
            )
            await session.commit()

        # Call 2: submission (record_exposure=True) -> MUST reuse preflight AND preserve visual copy!
        out2 = await manager.history.provider_view(
            ev, [m_sys, m_usr_visual], record_exposure=True
        )
        assert timing.counters.get("history_preflight_reused") == 1
        assert out2[1] is m_usr_visual
        assert out2[1].content[0].text == "look at this [image described]"

        # Fail-closed check: withdraw source via external SQLite connection -> MUST NOT reuse!
        conn2 = sqlite3.connect(db.db_path)
        try:
            conn2.execute("PRAGMA journal_mode=WAL")
            conn2.execute(
                "UPDATE source_heads SET allowed=0 WHERE scope=? AND source_id='m-pf-1'",
                (scope,),
            )
            conn2.commit()
        finally:
            conn2.close()

        # Re-check: stamp changed -> fails closed (raises ValueError for revoked current input).
        with pytest.raises(ValueError):
            await manager.history.provider_view(
                ev, [m_sys, m_usr_visual], record_exposure=True
            )
        assert timing.counters.get("history_preflight_reused") == 1
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


def test_button_registry_bounded_lru_and_sqlite_reload(tmp_path):
    """_ButtonCallbackRegistry bounds in-memory cache and reloads evicted tokens from SQLite."""
    db_file = tmp_path / "buttons.db"
    reg = _ButtonCallbackRegistry(max_cache_size=3)
    reg.configure(db_file)
    tokens = [reg.register(f"act-{i}", {"n": i}) for i in range(6)]
    assert len(reg._cache) == 3
    # Oldest token was evicted from RAM cache, but resolves cleanly from SQLite!
    assert tokens[0] not in reg._cache
    action_id, data = reg.resolve(tokens[0])
    assert action_id == "act-0"
    assert data == {"n": 0}
    assert len(reg._cache) == 3


@pytest.mark.parametrize(
    ("authorized", "realm"), [(True, "private"), (False, "private"), (False, "other_private")]
)
def test_finalize_nextgen_turn_telemetry_backfills_mood_vector(monkeypatch, authorized, realm):
    """finalize_nextgen_turn_telemetry fills mood_vector from updated turn_ctx.mood_state."""
    recorded = []
    fake_telemetry = SimpleNamespace(
        track_prefix_hit=lambda _s, _h: True,
        record_turn=lambda rec: recorded.append(rec),
    )
    plugin_ctx = SimpleNamespace(
        companion_auth_generation=0,
        companion_configuration={},
    )
    extras: dict[str, object] = {}
    ev = SimpleNamespace(
        get_extra=lambda k, d=None: extras.get(k, d),
        set_extra=lambda k, v: extras.__setitem__(k, v),
        get_group_id=lambda: "",
        get_sender_id=lambda: "200",
    )
    monkeypatch.setattr(
        "astrbot.core.companion.soul.service.verified_owner_turn_domain",
        lambda *_args, **_kwargs: "test-owner-domain" if authorized else None,
    )
    turn_ctx = ensure_companion_turn_context(plugin_ctx, ev)
    assert turn_ctx is not None
    assert (turn_ctx.owner_domain is not None) == authorized
    turn_ctx.set_mood_state(
        {
            "warmth": 0.71234,
            "energy": 0.65,
            "curiosity": 0.8,
            "pout_level": 0.1,
            "owner_fatigue_est": 0.2,
            "restraint_mode": "gentle",
        }
    )
    req = ProviderRequest(prompt="hi")
    req._nextgen_pending_telemetry = {
        "telemetry": fake_telemetry,
        "scope_key": "p1:d1",
        "previous_prefix_hash": None,
        "started": 0.0,
        "history_ms": 1.0,
        "mood_vector": {},
        "restraint_mode": "normal",
        "aesthetic_tags": [],
        "realm_kind": realm,
    }
    finalize_nextgen_turn_telemetry(ev, req, plugin_ctx)
    assert len(recorded) == 1
    if not authorized:
        assert recorded[0]["mood_vector"] == {}
        assert recorded[0]["restraint_mode"] == "normal"
        return
    assert recorded[0]["mood_vector"] == {
        "warmth": 0.7123,
        "energy": 0.65,
        "curiosity": 0.8,
        "pout_level": 0.1,
        "owner_fatigue_est": 0.2,
    }
    assert recorded[0]["restraint_mode"] == "gentle"


@pytest.mark.asyncio
async def test_preflight_history_reuses_with_builtin_bound_method_policies_and_rejects_custom(
    tmp_path, monkeypatch
):
    """Built-in bound-method policies (e.g. external_parser/search) allow preflight reuse; custom lambdas fail closed."""
    from astrbot.core.companion.history import HistorySources
    from astrbot.core.external_parser.service import HostParser
    from astrbot.core.external_search import HostSearch

    parser_svc = object.__new__(HostParser)
    search_svc = object.__new__(HostSearch)
    assert HistorySources._is_builtin_ext_policy(parser_svc._allowed) is True
    assert HistorySources._is_builtin_ext_policy(search_svc._allowed) is True
    assert HistorySources._is_builtin_ext_policy(lambda *_a: True) is False

    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = manager.context
    try:
        # Register a real built-in bound-method policy just like production.
        sources.external_source_policies["parser"] = parser_svc._allowed

        ev = _make_qq_event(
            ctx, OWNER_DM, message_id="m-pf-ext-1", sender_id=OWNER_ID, text="check ext"
        )
        rev1 = await seed_real_source(
            db, sources, ev, "m-pf-ext-1", sender_id=OWNER_ID, text="check ext"
        )
        req = ProviderRequest(prompt="check ext")
        await hooks.prepare(ev, req)

        scope = sources._scope(ev)
        mem_domain = manager.domain(ev)
        # Seed one valid companion_memory external ref + CompanionHead/Revision.
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=mem_domain,
                    kind="memory",
                    entry_id="mem-pf-1",
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=mem_domain,
                    kind="memory",
                    entry_id="mem-pf-1",
                    revision=1,
                    payload=json.dumps({"content": "fact", "memory_type": "observation"}),
                    source_refs=json.dumps(
                        [{"message_id": "m-pf-ext-1", "revision": rev1}]
                    ),
                    created_at=1700000000.0,
                )
            )
            ext_payload = json.dumps(
                {
                    "source_kind": "memory_interpretation",
                    "memory_domain": mem_domain,
                    "memory_kind": "memory",
                    "memory_refs": [{"memory_id": "mem-pf-1", "revision": 1}],
                    "dependencies": [],
                },
                separators=(",", ":"),
            )
            ext_rev = hashlib.sha256(ext_payload.encode()).hexdigest()
            from astrbot.core.db.po import ExternalSourceGrant

            session.add(
                ExternalSourceHead(
                    scope=scope,
                    namespace="companion_memory",
                    source_id="ext-mem-pf-1",
                    revision=ext_rev,
                    allowed=True,
                )
            )
            session.add(
                ExternalSourceRevision(
                    scope=scope,
                    namespace="companion_memory",
                    source_id="ext-mem-pf-1",
                    revision=ext_rev,
                    payload=ext_payload,
                )
            )
            session.add(
                ExternalSourceGrant(
                    scope=scope,
                    persona_id=PERSONA,
                    namespace="companion_memory",
                    source_id="ext-mem-pf-1",
                    origin_id="m-pf-ext-1",
                    origin_revision=rev1,
                    granted_by=OWNER_ID,
                    source_revision=ext_rev,
                )
            )
            await session.commit()

        ext_ref = SourceReference(
            scope=scope,
            persona_id=PERSONA,
            namespace="companion_memory",
            source_id="ext-mem-pf-1",
            revision=ext_rev,
        )
        binding = HistorySourceBinding(
            scope=scope,
            persona_id=PERSONA,
            source_refs=(("m-pf-ext-1", rev1),),
            complete=True,
            external_refs=(ext_ref,),
        )
        m_sys = Message(role="system", content="sys")
        m_usr = Message(role="user", content="check ext")
        m_usr._source_binding = binding

        timing = TurnTiming(turn_id="t-pf-ext", enabled=True)
        attach_turn_timing(ev, timing)
        turn_ctx = ensure_companion_turn_context(ctx, ev, req=req)
        assert turn_ctx is not None

        # Call 1: preflight with external refs + bound-method built-in policy registered.
        out1 = await manager.history.provider_view(
            ev, [m_sys, m_usr], record_exposure=False
        )
        assert len(out1) == 2
        assert turn_ctx.preflight_history is not None

        # Call 2: transformed copy + synthetic unbound summary Message -> MUST reuse!
        m_summary = Message(role="system", content="compressed summary")
        m_usr_copy = m_usr.model_copy(update={"content": "check ext [visual]"})
        out2 = await manager.history.provider_view(
            ev, [m_sys, m_summary, m_usr_copy], record_exposure=True
        )
        assert timing.counters.get("history_preflight_reused") == 1
        assert len(out2) == 3 and out2[2] is m_usr_copy

        # Register a non-core custom lambda policy -> MUST fail closed (no reuse)!
        sources.external_source_policies["custom_plugin"] = lambda *_a: True
        await manager.history.provider_view(
            ev, [m_sys, m_usr_copy], record_exposure=True
        )
        assert timing.counters.get("history_preflight_reused") == 1
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_notes_fast_companion_head_precheck_short_circuits_stale_dossier_ref(
    tmp_path, monkeypatch
):
    """Exact cbf74c03e64f7d8a shape: all ExternalSourceHeads match, late companion_dossier rev=73 vs head=88."""
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = manager.context
    notes = CompanionNotes(ctx)
    notes.initialize()
    try:
        ev = _make_qq_event(
            ctx, OWNER_DM, message_id="m-cbf-1", sender_id=OWNER_ID, text="hi"
        )
        src_rev = await seed_real_source(
            db, sources, ev, "m-cbf-1", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)
        mem_domain = manager.domain(ev)
        note_domain = notes.domain(ev)

        from astrbot.core.db.po import ExternalSourceGrant

        ext_refs = []
        valid_ext_refs = []
        async with db.get_db() as session:
            # 3 valid memory heads + 1 stale companion_dossier head (head=88, ref pins 73).
            for idx in range(3):
                mid = f"mem-ok-{idx}"
                session.add(
                    CompanionHead(
                        domain=mem_domain,
                        kind="memory",
                        entry_id=mid,
                        revision=1,
                        allowed=True,
                    )
                )
                session.add(
                    CompanionRevision(
                        domain=mem_domain,
                        kind="memory",
                        entry_id=mid,
                        revision=1,
                        payload=json.dumps({"content": f"ok-{idx}", "memory_type": "observation"}),
                        source_refs=json.dumps(
                            [{"message_id": "m-cbf-1", "revision": src_rev}]
                        ),
                        created_at=1700000000.0 + idx,
                    )
                )
                ep = json.dumps(
                    {
                        "source_kind": "memory_interpretation",
                        "memory_domain": mem_domain,
                        "memory_kind": "memory",
                        "memory_refs": [{"memory_id": mid, "revision": 1}],
                        "dependencies": [],
                    },
                    separators=(",", ":"),
                )
                erev = hashlib.sha256(ep.encode()).hexdigest()
                sid = f"ext-ok-{idx}"
                session.add(
                    ExternalSourceHead(
                        scope=scope,
                        namespace="companion_memory",
                        source_id=sid,
                        revision=erev,
                        allowed=True,
                    )
                )
                session.add(
                    ExternalSourceRevision(
                        scope=scope,
                        namespace="companion_memory",
                        source_id=sid,
                        revision=erev,
                        payload=ep,
                    )
                )
                session.add(
                    ExternalSourceGrant(
                        scope=scope,
                        persona_id=PERSONA,
                        namespace="companion_memory",
                        source_id=sid,
                        origin_id="m-cbf-1",
                        origin_revision=src_rev,
                        granted_by=OWNER_ID,
                        source_revision=erev,
                    )
                )
                ref_dict = {
                    "namespace": "companion_memory",
                    "source_id": sid,
                    "revision": erev,
                }
                ext_refs.append(ref_dict)
                valid_ext_refs.append(ref_dict)

            # Stale companion_dossier: ExternalSourceHead matches, but CompanionHead is at rev 88 vs ref rev 73!
            session.add(
                CompanionHead(
                    domain=mem_domain,
                    kind="companion_dossier",
                    entry_id="dossier-1",
                    revision=88,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=mem_domain,
                    kind="companion_dossier",
                    entry_id="dossier-1",
                    revision=88,
                    payload=json.dumps({"content": "dossier-88"}),
                    source_refs=json.dumps(
                        [{"message_id": "m-cbf-1", "revision": src_rev}]
                    ),
                    created_at=1700000100.0,
                )
            )
            stale_ep = json.dumps(
                {
                    "source_kind": "memory_interpretation",
                    "memory_domain": mem_domain,
                    "memory_kind": "companion_dossier",
                    "memory_refs": [{"memory_id": "dossier-1", "revision": 73}],
                    "dependencies": [],
                },
                separators=(",", ":"),
            )
            stale_erev = hashlib.sha256(stale_ep.encode()).hexdigest()
            session.add(
                ExternalSourceHead(
                    scope=scope,
                    namespace="companion_memory",
                    source_id="ext-stale-dossier",
                    revision=stale_erev,
                    allowed=True,
                )
            )
            session.add(
                ExternalSourceRevision(
                    scope=scope,
                    namespace="companion_memory",
                    source_id="ext-stale-dossier",
                    revision=stale_erev,
                    payload=stale_ep,
                )
            )
            ext_refs.append(
                {
                    "namespace": "companion_memory",
                    "source_id": "ext-stale-dossier",
                    "revision": stale_erev,
                }
            )

            # Seed stale note (like cbf74c03e64f7d8a).
            session.add(
                CompanionHead(
                    domain=note_domain,
                    kind="note",
                    entry_id="note-cbf-stale",
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=note_domain,
                    kind="note",
                    entry_id="note-cbf-stale",
                    revision=1,
                    payload=json.dumps(
                        {
                            "title": "stale-dossier-note",
                            "content": "body",
                            "session_id": OWNER_ID,
                            "origin_scope": scope,
                            "external_sources": ext_refs,
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps(
                        [{"scope": scope, "message_id": "m-cbf-1", "revision": src_rev}]
                    ),
                    created_at=1700000200.0,
                )
            )
            await session.commit()

        native_calls = 0
        orig_retained = sources.retained_source_states_in_session

        async def spy_retained(*args, **kwargs):
            nonlocal native_calls
            native_calls += 1
            return await orig_retained(*args, **kwargs)

        monkeypatch.setattr(sources, "retained_source_states_in_session", spy_retained)

        async with db.get_db() as session:
            found = await notes.records(session, ev)
        assert found == []
        # CompanionHead precheck short-circuited BEFORE native source_refs check!
        assert native_calls == 0

        # Now also add a VALID multi-ref note and verify prefetch_in_session runs and note is returned.
        prefetch_calls = 0
        orig_prefetch = refs.prefetch_in_session

        async def spy_prefetch(*args, **kwargs):
            nonlocal prefetch_calls
            prefetch_calls += 1
            return await orig_prefetch(*args, **kwargs)

        monkeypatch.setattr(refs, "prefetch_in_session", spy_prefetch)

        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=note_domain,
                    kind="note",
                    entry_id="note-cbf-valid",
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=note_domain,
                    kind="note",
                    entry_id="note-cbf-valid",
                    revision=1,
                    payload=json.dumps(
                        {
                            "title": "valid-multi-ref-note",
                            "content": "valid body",
                            "session_id": OWNER_ID,
                            "origin_scope": scope,
                            "external_sources": valid_ext_refs,
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps(
                        [{"scope": scope, "message_id": "m-cbf-1", "revision": src_rev}]
                    ),
                    created_at=1700000300.0,
                )
            )
            await session.commit()

        async with db.get_db() as session:
            found2 = await notes.records(session, ev)
        assert len(found2) == 1
        assert found2[0][0].entry_id == "note-cbf-valid"
        assert prefetch_calls == 1
    finally:
        await notes.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_authority_commit_stamp_survives_wal_checkpoint_truncate(
    tmp_path, monkeypatch
):
    """PRAGMA wal_checkpoint(TRUNCATE) leaving a 0-byte -wal file keeps authority stamp valid and fail-closed."""
    from astrbot.core.companion import vector_index as vi

    db_path = str(tmp_path / "truncate_stamp.db")
    db = SQLiteDatabase(db_path)
    await db.initialize()
    try:
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain="d", kind="memory", entry_id="m1", revision=1, allowed=True
                )
            )
            await session.commit()

        vi._AUTHORITY_VERSION_CACHE.clear()
        connect_calls = 0
        orig_connect = sqlite3.connect

        def counting_connect(*args, **kwargs):
            nonlocal connect_calls
            connect_calls += 1
            return orig_connect(*args, **kwargs)

        monkeypatch.setattr(vi.sqlite3, "connect", counting_connect)
        s0 = _authority_commit_stamp(db)
        assert s0 is not None
        assert connect_calls == 1
        # Repeated capture on unchanged WAL uses cache -> 0 extra sqlite3.connect calls.
        s0_again = _authority_commit_stamp(db)
        assert s0_again == s0
        assert connect_calls == 1

        # Checkpoint TRUNCATE produces a 0-byte -wal file.
        conn = orig_connect(db_path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

        assert _sqlite_commit_stamp(db) is not None
        assert _authority_stamp_matches(db, s0)

        # Authority write followed by TRUNCATE MUST fail closed!
        conn2 = orig_connect(db_path)
        try:
            conn2.execute("PRAGMA journal_mode=WAL")
            conn2.execute(
                "UPDATE companion_heads SET allowed=0 WHERE domain='d' AND entry_id='m1'"
            )
            conn2.commit()
            conn2.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn2.close()

        assert not _authority_stamp_matches(db, s0)
    finally:
        await db.engine.dispose()


def test_dump_delta_edge_cases_checkpoint_boundary_and_deep_base_chain():
    """start_index right after _checkpoint_after and >64-hop chains match full dump semantics."""
    scope_a = '["aiocqhttp","default","100","p1","FriendMessage","200"]'
    scope_b = '["aiocqhttp","default","100","p2","FriendMessage","200"]'
    msgs: list[Message] = []
    prev_a = None
    for i in range(72):
        role = "user" if i % 2 == 0 else "assistant"
        if i % 15 == 7:
            b = HistorySourceBinding(
                scope=scope_b,
                persona_id="p2",
                source_refs=((f"b-{i}", _hex64(f"b-{i}")),),
                complete=True,
            )
        else:
            b = HistorySourceBinding(
                scope=scope_a,
                persona_id="p1",
                source_refs=((f"a-{i}", _hex64(f"a-{i}")),),
                complete=True,
                base=prev_a,
            )
            prev_a = b
        m = Message(role=role, content=f"msg-{i}")
        m._source_binding = b
        if i == 69:
            # Checkpoint lands immediately before start_index=70!
            m._checkpoint_after = CheckpointData(id="ckpt-69")
        msgs.append(m)

    full = dump_messages_with_checkpoints(msgs)
    # 70 messages + 1 checkpoint at msg 69 = 71 prefix records.
    delta = dump_messages_with_checkpoints(msgs, start_index=70)
    assert len(delta) == 2
    recombined = full[:71] + delta
    r_full = bind_checkpoint_messages(full)
    r_delta = bind_checkpoint_messages(recombined)
    assert len(r_full) == len(r_delta) == 72
    for a, b in zip(r_full, r_delta):
        assert a.role == b.role and a.content == b.content
        assert a._source_binding.source_refs == b._source_binding.source_refs
        assert a._source_binding.scope == b._source_binding.scope
        # Verify base chain depth never exceeds 64.
        depth = 0
        walk = b._source_binding.base
        while walk is not None:
            depth += 1
            walk = walk.base
        assert depth <= 64


@pytest.mark.asyncio
async def test_non_friend_forward_msg_and_adapter_without_init_cache():
    """send_private_forward_msg catches non-friend ActionFailed (even retcode=1200) and uninit adapter works."""
    AiocqhttpMessageEvent._non_friend_blocked.clear()
    from astrbot.core.message.components import Node, Plain
    from astrbot.core.message.message_event_result import MessageChain

    bot = SimpleNamespace(
        call_action=AsyncMock(
            side_effect=ActionFailed(
                {
                    "retcode": 1200,
                    "message": "发送失败，请先添加对方为好友",
                }
            )
        )
    )
    node = Node(uin="100", name="bot", content=[Plain("hello")])
    with pytest.raises(PlatformSendBlocked):
        await AiocqhttpMessageEvent.send_message(
            bot,
            MessageChain([node]),
            event=None,
            is_group=False,
            session_id="2010741172",
        )
    assert AiocqhttpMessageEvent._is_known_non_friend("", "2010741172")

    # Adapter constructed via __new__ WITHOUT _friend_ids_cache initialized must not raise AttributeError.
    AiocqhttpMessageEvent._non_friend_blocked.clear()
    adapter = AiocqhttpAdapter.__new__(AiocqhttpAdapter)
    adapter.bot = SimpleNamespace(call_action=AsyncMock(return_value=[{"user_id": 111}]))
    from aiocqhttp import Event as CQEvent

    ev_json = CQEvent(
        post_type="message",
        message_type="private",
        sub_type="friend",
        self_id=999,
        message_id=10,
        sender={"user_id": 2010741172, "nickname": "svc"},
        message=[{"type": "json", "data": {"data": '{"app":"com.tencent.notify"}'}}],
    )
    assert await adapter.convert_message(ev_json) is None
    assert hasattr(adapter, "_friend_ids_cache")


@pytest.mark.asyncio
async def test_memory_timeout_local_skips_cooldown_while_provider_sets_cooldown(
    tmp_path, monkeypatch
):
    """timeout_local during recall_available_1 does not poison 20s provider cooldown; timeout_provider does."""
    from astrbot.core.companion import memory as mem_mod

    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = manager.context
    try:
        ev = _make_qq_event(
            ctx, OWNER_DM, message_id="m-to-1", sender_id=OWNER_ID, text="remember coffee"
        )
        await seed_real_source(
            db, sources, ev, "m-to-1", sender_id=OWNER_ID, text="remember coffee"
        )
        ctx.companion_vectors = SimpleNamespace(_route=lambda _kind: (object(), "fp", 3.5))
        cooldown_key = manager.domain(ev)

        # Case 1: local timeout (recall_available_1 ran, recall_embedding_submitted == 0) -> NO cooldown.
        timing_local = TurnTiming(turn_id="t-loc", enabled=True)
        attach_turn_timing(ev, timing_local)

        async def fake_semantic_local_timeout(*_args, **_kwargs):
            t0 = timing_local.now_ns()
            timing_local.record_span_duration("recall_available_1", t0, t0 + 1000)
            raise TimeoutError()

        monkeypatch.setattr(mem_mod, "memory_semantic_scores", fake_semantic_local_timeout)
        manager.memory._semantic_injection_cooldown.clear()
        await manager.memory.recall(ev, "remember coffee", for_injection=True)
        assert cooldown_key not in manager.memory._semantic_injection_cooldown

        # Case 2: the provider itself timed out after submission -> SETS cooldown.
        timing_prov = TurnTiming(turn_id="t-prov", enabled=True)
        attach_turn_timing(ev, timing_prov)

        async def fake_semantic_provider_timeout(*_args, **_kwargs):
            from astrbot.core.companion.vector_reads import recall_embedding_attempt

            timing_prov.record_counter("recall_embedding_submitted", 1)
            recall_embedding_attempt.get().action.window.timed_out = True
            raise TimeoutError()

        monkeypatch.setattr(
            mem_mod, "memory_semantic_scores", fake_semantic_provider_timeout
        )
        await manager.memory.recall(ev, "remember coffee", for_injection=True)
        assert cooldown_key in manager.memory._semantic_injection_cooldown
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_save_to_history_emits_delta_dump_span():
    """_save_to_history emits history_dump_checkpoints(hit_path='delta') on atomic-append saves."""
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
        InternalAgentSubStage,
    )
    from astrbot.core.provider.entities import LLMResponse

    stage = InternalAgentSubStage.__new__(InternalAgentSubStage)
    appended = []

    class FakeConvMgr:
        async def append_conversation_messages(
            self, umo, cid, delta_messages, **kwargs
        ):
            appended.append((umo, cid, delta_messages))
            return True

    stage.conv_manager = FakeConvMgr()
    timing = TurnTiming(turn_id="t-save", enabled=True)
    extras: dict[str, object] = {}
    ev = SimpleNamespace(
        unified_msg_origin="aiocqhttp:FriendMessage:200",
        get_extra=lambda k, d=None: extras.get(k, d),
        set_extra=lambda k, v: extras.__setitem__(k, v),
        get_group_id=lambda: "",
        message_obj=SimpleNamespace(message_id="m-save-1"),
    )
    attach_turn_timing(ev, timing)

    req = ProviderRequest(prompt="new user msg")
    req.conversation = SimpleNamespace(
        cid="cid-span-1", persona_id="p1", token_usage=0, history="[]"
    )
    all_messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="old u"),
        Message(role="assistant", content="old a"),
        Message(role="user", content="new u"),
        Message(role="assistant", content="new a"),
    ]
    llm_resp = LLMResponse(role="assistant", completion_text="new a")
    await stage._save_to_history(
        ev,
        req,
        llm_resp,
        all_messages,
        None,
        canonical_prefix_length=3,
    )
    assert len(appended) == 1
    assert len(appended[0][2]) == 2
    dump_spans = [
        sp for sp in timing.spans if sp.name == "history_dump_checkpoints"
    ]
    assert len(dump_spans) == 1
    assert dump_spans[0].hit_path == "delta"

