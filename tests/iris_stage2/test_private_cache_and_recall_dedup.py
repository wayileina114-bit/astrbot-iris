"""Isolated regressions for private prefix cache stability and memory_recall dedup."""

import json
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import Message
from astrbot.core.companion.history import HistorySources
from astrbot.core.companion.semantic import memory_semantic_scores
from astrbot.core.companion.vector_index import (
    MemoryVectorIndex,
    _sqlite_commit_stamp,
)
from astrbot.core.db.po import CompanionHead, CompanionRevision, CompanionVectorJob
from astrbot.core.db.sqlite import SQLiteDatabase
from tests.iris_stage2.test_qq_turn import OWNER_ID, PERSONA, SELF_ID


def _make_turn_history(pair_count: int) -> list[Message]:
    msgs = [Message(role="system", content="system prompt")]
    for i in range(pair_count):
        msgs.append(Message(role="user", content=f"u{i}"))
        msgs.append(Message(role="assistant", content=f"a{i}"))
    return msgs


def test_recent_history_view_window_stride_locks_prefix_anchor():
    """window_stride=48 keeps messages[1] (first visible user) stable across 180->182->206."""
    m180 = _make_turn_history(90)  # 1 system + 180 dialogue msgs
    m182 = _make_turn_history(91)  # 1 system + 182 dialogue msgs
    m206 = _make_turn_history(103)  # 1 system + 206 dialogue msgs (excess=46 < 48)
    m208 = _make_turn_history(104)  # 1 system + 208 dialogue msgs (excess=48 == stride)

    v180 = HistorySources._recent_history_view(m180, max_messages=160, window_stride=48)
    v182 = HistorySources._recent_history_view(m182, max_messages=160, window_stride=48)
    v206 = HistorySources._recent_history_view(m206, max_messages=160, window_stride=48)
    v208 = HistorySources._recent_history_view(m208, max_messages=160, window_stride=48)

    assert v180[0].role == "system"
    assert v180[1].content == v182[1].content == v206[1].content == "u0"
    # Crossing stride boundary advances the visible window start by 48 messages (24 turns).
    assert v208[1].content == "u24"
    assert len(v208) == 1 + 160

    # Default window_stride=0 preserves exact <= cap behavior (system + newest 160).
    default_182 = HistorySources._recent_history_view(m182, max_messages=160)
    assert len(default_182) == 1 + 160
    assert default_182[1].content == "u11"


@pytest.mark.asyncio
async def test_sqlite_commit_stamp_detects_cross_connection_wal_updates(tmp_path):
    """Real file SQLite WAL stamp stays equal without writes, changes on external UPDATE."""
    db_path = str(tmp_path / "stamp_wal.db")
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

        s0 = _sqlite_commit_stamp(db)
        assert s0 is not None
        assert _sqlite_commit_stamp(db) == s0

        # Second independent connection performing an in-place UPDATE companion_heads SET allowed=0.
        conn2 = sqlite3.connect(db_path)
        try:
            conn2.execute("PRAGMA journal_mode=WAL")
            conn2.execute(
                "UPDATE companion_heads SET allowed=0 WHERE domain='d' AND entry_id='m1'"
            )
            conn2.commit()
            s1 = _sqlite_commit_stamp(db)
            assert s1 is not None and s1 != s0

            # Equal-length update (0 -> 1) must still move the stamp.
            conn2.execute(
                "UPDATE companion_heads SET allowed=1 WHERE domain='d' AND entry_id='m1'"
            )
            conn2.commit()
            s2 = _sqlite_commit_stamp(db)
            assert s2 is not None and s2 != s1
        finally:
            conn2.close()

        # In-memory / missing DBs always fail closed to None.
        assert _sqlite_commit_stamp(SimpleNamespace(db_path=":memory:")) is None
        assert (
            _sqlite_commit_stamp(
                SimpleNamespace(db_path="file:memdb?mode=memory&cache=shared")
            )
            is None
        )
        assert _sqlite_commit_stamp(SimpleNamespace(db_path=None)) is None
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_text_hash_cache_invalidates_on_repaired_payload_and_max_chars(tmp_path):
    """_text_hash_cache hits on identical content, misses on repaired payload or max_chars change."""
    db_path = str(tmp_path / "hash_cache.db")
    db = SQLiteDatabase(db_path)
    await db.initialize()
    domain = json.dumps(
        ["aiocqhttp", "default", SELF_ID, PERSONA, "FriendMessage", OWNER_ID],
        separators=(",", ":"),
    )
    now_ts = datetime(2026, 12, 22, 12, 0, tzinfo=UTC).timestamp()
    payload_v1 = json.dumps(
        {"content": "A" * 300, "memory_type": "observation", "interpretation": "fact"},
        ensure_ascii=False,
    )
    payload_v2 = json.dumps(
        {"content": "B" * 300, "memory_type": "observation", "interpretation": "fact"},
        ensure_ascii=False,
    )
    try:
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=domain,
                    kind="memory",
                    entry_id="m1",
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="memory",
                    entry_id="m1",
                    revision=1,
                    payload=payload_v1,
                    source_refs="[]",
                    created_at=now_ts,
                )
            )
            await session.commit()

        class FakeProvider:
            def get_dim(self):
                return 2

        provider = FakeProvider()
        authority = SimpleNamespace(
            database=db,
            domain=lambda _e: domain,
            sources=SimpleNamespace(share_source_validation_rows=lambda _s: None),
            _authorized_records=AsyncMock(return_value=[]),
        )
        cfg = {
            "memory": {
                "enabled": True,
                "retrieval": {"embedding_enabled": True},
                "retrieval_advanced": {"embedding_max_text_chars": 250},
            }
        }
        context = SimpleNamespace(
            companion=authority, companion_configuration=cfg
        )
        vectors = SimpleNamespace(
            _closed=False, _route=lambda _kind: (provider, "fp1", 5.0)
        )
        indexer = MemoryVectorIndex(context, vectors)
        vectors.indexer = indexer

        import hashlib

        h1_250 = hashlib.sha256(
            indexer._embedding_text(json.loads(payload_v1), "memory").encode()
        ).hexdigest()
        job_identity = hashlib.sha256(
            json.dumps(["m1", 1, "fp1", h1_250], separators=(",", ":")).encode()
        ).hexdigest()
        async with db.get_db() as session:
            session.add(
                CompanionVectorJob(
                    identity=job_identity,
                    domain=domain,
                    memory_id="m1",
                    memory_revision=1,
                    provider_id="p1",
                    configuration_hash="fp1",
                    text_hash=h1_250,
                    state="complete",
                    values=json.dumps([1.0, 0.0]),
                    created_at=now_ts,
                    updated_at=now_ts,
                )
            )
            await session.commit()

        head_obj = SimpleNamespace(entry_id="m1", revision=1)
        rev_obj = SimpleNamespace(payload=payload_v1)
        authority._authorized_records = AsyncMock(
            return_value=[(head_obj, rev_obj, json.loads(payload_v1), [])]
        )
        ev = SimpleNamespace(
            get_group_id=lambda: "", get_sender_id=lambda: OWNER_ID
        )
        # First call populates cache; second call hits cache.
        indexer._recovered = True
        r1 = await indexer.available(ev)
        assert len(r1) == 1
        assert len(indexer._text_hash_cache) == 1
        cached_key = next(iter(indexer._text_hash_cache))
        assert cached_key == (domain, "memory", "m1", 1, 250)

        emb_calls = 0
        orig_emb = indexer._embedding_text

        def spy_emb(payload, kind="memory"):
            nonlocal emb_calls
            emb_calls += 1
            return orig_emb(payload, kind)

        indexer._embedding_text = spy_emb
        r2 = await indexer.available(ev)
        assert len(r2) == 1
        assert emb_calls == 0  # Cache hit!

        # Same (id, rev) but repaired raw_payload -> must miss and recompute (mismatch rejects stale vector).
        rev_obj_repaired = SimpleNamespace(payload=payload_v2)
        authority._authorized_records = AsyncMock(
            return_value=[(head_obj, rev_obj_repaired, json.loads(payload_v2), [])]
        )
        r3 = await indexer.available(ev)
        assert r3 == []
        assert emb_calls == 1

        # Different embedding_max_text_chars -> must miss cache key.
        cfg["memory"]["retrieval_advanced"]["embedding_max_text_chars"] = 500
        authority._authorized_records = AsyncMock(
            return_value=[(head_obj, rev_obj, json.loads(payload_v1), [])]
        )
        await indexer.available(ev)
        assert emb_calls == 2
        assert (domain, "memory", "m1", 1, 500) in indexer._text_hash_cache
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_memory_semantic_scores_dedups_when_clean_and_rescans_on_external_write(
    tmp_path,
):
    """Unchanged WAL stamp skips 2nd available() scan; external commit forces fail-closed rescan."""
    db_path = str(tmp_path / "semantic_dedup.db")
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
                    domain=domain,
                    kind="memory",
                    entry_id="m1",
                    revision=1,
                    allowed=True,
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
        external_withdraw = False
        withdrawn = False

        class FakeIndexer:
            _closed = False
            database = db

            async def available(self, _event, kind="memory", **_kwargs):
                nonlocal calls
                if kind == "memory":
                    calls += 1
                if withdrawn:
                    return []
                return [row] if kind == "memory" else []

        class FakeProvider:
            pass

        provider = FakeProvider()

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
                nonlocal withdrawn
                if external_withdraw:
                    conn2 = sqlite3.connect(db_path)
                    try:
                        conn2.execute("PRAGMA journal_mode=WAL")
                        conn2.execute(
                            "UPDATE companion_heads SET allowed=0 "
                            "WHERE domain=? AND entry_id='m1'",
                            (domain,),
                        )
                        conn2.commit()
                    finally:
                        conn2.close()
                    withdrawn = True
                if authorize_result is not None and not await authorize_result():
                    return None
                return SimpleNamespace(
                    provider_id="p1", configuration_hash="fp1", values=(1.0, 0.0)
                )

        ev = SimpleNamespace(
            get_group_id=lambda: "", get_sender_id=lambda: OWNER_ID
        )
        # Case 1: No external write -> 2nd available() scan is skipped (calls == 1).
        vec, scores = await memory_semantic_scores(
            ev, "hello", FakeVectors(), {"embedding_score_threshold": 0.1}
        )
        assert vec is not None
        assert ("m1", 1) in scores
        assert calls == 1

        # Case 2: External connection withdraws memory during query() -> stamp changes -> rescan & reject!
        calls = 0
        external_withdraw = True
        vec2, scores2 = await memory_semantic_scores(
            ev, "hello", FakeVectors(), {"embedding_score_threshold": 0.1}
        )
        assert vec2 is None
        assert scores2 == {}
        assert calls == 2
    finally:
        await db.engine.dispose()
