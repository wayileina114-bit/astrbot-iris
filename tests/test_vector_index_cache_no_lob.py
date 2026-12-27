"""Isolated tests for MemoryVectorIndex metadata-first cache hits (no values LOB reads)."""

from __future__ import annotations

import hashlib
import json
import math
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event as sa_event
from sqlalchemy import text

from astrbot.core.companion.authority import CompanionAuthority
from astrbot.core.companion.vector_index import MemoryVectorIndex
from astrbot.core.db.po import CompanionHead, CompanionRevision, CompanionVectorJob
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_type import MessageType
from astrbot.core.source_manager import SourceManager
from astrbot.core.utils.turn_timing import TurnTiming, current_turn_timing


class _StubEvent:
    def __init__(self, sender_id: str = "user-1", self_id: str = "bot-1"):
        self._sender_id = sender_id
        self._self_id = self_id
        self._group_id = ""
        self._platform_name = "onebot"
        self._platform_id = "plat-1"
        self._extras = {"_trace_persona_id": "iris"}
        self.message_obj = SimpleNamespace(
            message_id="msg-1",
            sender=SimpleNamespace(sender_id=sender_id),
            raw_message="",
        )
        self.unified_msg_origin = (
            f"{self._platform_id}:{MessageType.FRIEND_MESSAGE.value}:{sender_id}"
        )

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_sender_id(self):
        return self._sender_id

    def get_self_id(self):
        return self._self_id

    def get_group_id(self):
        return self._group_id

    def get_platform_name(self):
        return self._platform_name

    def get_platform_id(self):
        return self._platform_id

    def get_message_type(self):
        return MessageType.FRIEND_MESSAGE

    def get_session_id(self):
        return self._group_id or self._sender_id

    def is_private_chat(self):
        return not bool(self._group_id)


class _DummyEmbeddingProvider:
    def __init__(self, pid: str = "emb-test", dim: int = 8):
        self.provider_config = {"id": pid, "embedding_dimensions": dim}
        self._dim = dim

    def get_dim(self) -> int:
        return self._dim


class _DummyVectors:
    def __init__(self, context, provider):
        self.context = context
        self._provider = provider
        self._fingerprint = "fp-no-lob-test"
        self._closed = False

    def _route(self, kind: str):
        if kind == "embedding":
            return (self._provider, self._fingerprint, 5000)
        return None


def _cosine(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _job_id_for(mid: str, rev: int, fp: str, text_hash: str) -> str:
    return hashlib.sha256(
        json.dumps([mid, rev, fp, text_hash], separators=(",", ":")).encode()
    ).hexdigest()


@pytest_asyncio.fixture
async def vector_env(tmp_path):
    db_path = tmp_path / "test_vec_no_lob.db"
    db = SQLiteDatabase(str(db_path))
    await db.initialize()
    sources = SourceManager(db)
    cfg = {
        "memory": {
            "scope_control": {"private_recall_enabled": True},
            "retrieval_advanced": {
                "embedding_candidate_limit": 1200,
                "embedding_background_concurrency": 1,
                "embedding_max_text_chars": 1200,
            },
        },
        "identity": {"owner_ids": ["user-1"]},
    }
    ctx = SimpleNamespace(
        db=db,
        sources=sources,
        companion_configuration=cfg,
        read_source=None,
    )
    authority = CompanionAuthority(ctx)
    authority.history = SimpleNamespace(_injected_refs=lambda *_args, **_kwargs: ())
    ctx.companion = authority
    provider = _DummyEmbeddingProvider("emb-test", dim=8)
    vectors = _DummyVectors(ctx, provider)
    ctx.companion_vectors = vectors
    index = MemoryVectorIndex(ctx, vectors, configuration=cfg)
    index._recovered = True
    try:
        yield SimpleNamespace(
            db=db,
            authority=authority,
            context=ctx,
            vectors=vectors,
            index=index,
            event=_StubEvent(),
        )
    finally:
        await index.close()
        await db.engine.dispose()


async def _seed_memory_with_job(
    env,
    *,
    mid: str,
    content: str,
    values: list[float],
    updated_at: float,
    raw_values: str | bytes | None = None,
) -> tuple[str, str]:
    domain = env.authority.domain(env.event)
    payload = {
        "content": content,
        "memory_type": "observation",
        "subject_id": "user-1",
        "sensitivity": "private",
    }
    text_hash = hashlib.sha256(env.index._embedding_text(payload).encode()).hexdigest()
    jid = _job_id_for(mid, 1, env.vectors._fingerprint, text_hash)
    serialized = (
        raw_values
        if raw_values is not None
        else json.dumps(values, separators=(",", ":"))
    )
    async with env.db.get_db() as session:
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
                payload=json.dumps(payload, sort_keys=True),
                source_refs="[]",
                created_at=updated_at,
            )
        )
        session.add(
            CompanionVectorJob(
                domain=domain,
                identity=jid,
                memory_id=mid,
                memory_revision=1,
                provider_id="emb-test",
                configuration_hash=env.vectors._fingerprint,
                text_hash=text_hash,
                state="complete",
                values=serialized,
                created_at=updated_at,
                updated_at=updated_at,
            )
        )
        await session.commit()
    return domain, jid


def _capture_sql(engine):
    statements: list[str] = []

    def _listener(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa_event.listen(engine.sync_engine, "before_cursor_execute", _listener)
    return statements, lambda: sa_event.remove(
        engine.sync_engine, "before_cursor_execute", _listener
    )


def _selects_raw_values_lob(stmt: str) -> bool:
    low = stmt.lower()
    if "from companion_vector_jobs" not in low:
        return False
    # Strip octet_length(...values...) before checking whether the raw LOB column is projected.
    cleaned = low.replace('octet_length(companion_vector_jobs."values")', "")
    cleaned = cleaned.replace("octet_length(companion_vector_jobs.values)", "")
    return '"values"' in cleaned or "companion_vector_jobs.values" in cleaned


def _run_with_timing(event):
    timing = TurnTiming(turn_id="t-vec-test", enabled=True)
    token = current_turn_timing.set(timing)
    return timing, token


@pytest.mark.asyncio
async def test_cold_miss_then_hot_hit_skips_values_lob(vector_env):
    env = vector_env
    base_ts = time.time()
    n = 12
    expected_vecs = {}
    for i in range(n):
        vec = [float((i % 8) == j) + (0.1 * (i // 8 + 1) if j == 0 else 0.0) for j in range(8)]
        expected_vecs[f"mem-{i:02d}"] = tuple(vec)
        await _seed_memory_with_job(
            env,
            mid=f"mem-{i:02d}",
            content=f"memory item {i}",
            values=vec,
            updated_at=base_ts - i,
        )

    # 1. Cold read: fetches values LOB once and populates cache.
    t1, tok1 = _run_with_timing(env.event)
    stmts1, stop1 = _capture_sql(env.db.engine)
    try:
        res1 = await env.index.available(env.event)
    finally:
        stop1()
        current_turn_timing.reset(tok1)

    assert len(res1) == n
    assert [r["memory_id"] for r in res1] == [f"mem-{i:02d}" for i in range(n)]
    assert t1.counters.get("vec_cache_misses") == n
    assert t1.counters.get("vec_cache_hits", 0) == 0
    assert t1.counters.get("vec_raw_bytes", 0) > 0
    lob_reads_cold = [s for s in stmts1 if _selects_raw_values_lob(s)]
    assert len(lob_reads_cold) == 1

    # 2. Hot read: zero raw values LOB queries and zero vec_raw_bytes!
    t2, tok2 = _run_with_timing(env.event)
    stmts2, stop2 = _capture_sql(env.db.engine)
    try:
        res2 = await env.index.available(env.event)
    finally:
        stop2()
        current_turn_timing.reset(tok2)

    assert [r["memory_id"] for r in res2] == [f"mem-{i:02d}" for i in range(n)]
    for r in res2:
        assert r["values"] == expected_vecs[r["memory_id"]]
    assert t2.counters.get("vec_cache_hits") == n
    assert t2.counters.get("vec_cache_misses", 0) == 0
    assert t2.counters.get("vec_raw_bytes", 0) == 0
    lob_reads_hot = [s for s in stmts2 if _selects_raw_values_lob(s)]
    assert lob_reads_hot == []

    # Verify cosine similarity ranking matches reference vectors identically.
    query = (0.1, 0.2, 0.9, 0.1, 0.0, 0.0, 0.0, 0.0)
    rank1 = sorted(
        ((_cosine(query, r["values"]), r["memory_id"]) for r in res1), reverse=True
    )
    rank2 = sorted(
        ((_cosine(query, r["values"]), r["memory_id"]) for r in res2), reverse=True
    )
    assert rank1 == rank2


@pytest.mark.asyncio
async def test_in_place_update_invalidates_only_changed_row(vector_env):
    env = vector_env
    base_ts = time.time()
    domain, jid0 = await _seed_memory_with_job(
        env,
        mid="mem-00",
        content="first item",
        values=[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        updated_at=base_ts,
    )
    _, jid1 = await _seed_memory_with_job(
        env,
        mid="mem-01",
        content="second item",
        values=[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        updated_at=base_ts - 1.0,
    )
    await _seed_memory_with_job(
        env,
        mid="mem-02",
        content="third item",
        values=[0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        updated_at=base_ts - 2.0,
    )

    # Warm cache.
    initial = await env.index.available(env.event)
    assert len(initial) == 3

    # Case A: in-place update bumping updated_at.
    new_vec_0 = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0]
    new_raw_0 = json.dumps(new_vec_0, separators=(",", ":"))
    async with env.db.get_db() as session:
        await session.execute(
            text(
                'UPDATE companion_vector_jobs SET "values" = :v, updated_at = :ts '
                "WHERE domain = :d AND identity = :i"
            ),
            {"v": new_raw_0, "ts": base_ts + 10.0, "d": domain, "i": jid0},
        )
        await session.commit()

    t_a, tok_a = _run_with_timing(env.event)
    try:
        res_a = await env.index.available(env.event)
    finally:
        current_turn_timing.reset(tok_a)

    by_id_a = {r["memory_id"]: r["values"] for r in res_a}
    assert by_id_a["mem-00"] == tuple(new_vec_0)
    assert t_a.counters.get("vec_cache_hits") == 2
    assert t_a.counters.get("vec_cache_misses") == 1
    assert t_a.counters.get("vec_raw_bytes") == len(new_raw_0.encode("utf-8"))

    # Case B: in-place update keeping updated_at identical but changing byte length.
    new_vec_1 = [0.123456, 0.234567, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    new_raw_1 = json.dumps(new_vec_1, separators=(",", ":"))
    async with env.db.get_db() as session:
        await session.execute(
            text(
                'UPDATE companion_vector_jobs SET "values" = :v '
                "WHERE domain = :d AND identity = :i"
            ),
            {"v": new_raw_1, "d": domain, "i": jid1},
        )
        await session.commit()

    t_b, tok_b = _run_with_timing(env.event)
    try:
        res_b = await env.index.available(env.event)
    finally:
        current_turn_timing.reset(tok_b)

    by_id_b = {r["memory_id"]: r["values"] for r in res_b}
    assert by_id_b["mem-01"] == tuple(new_vec_1)
    assert t_b.counters.get("vec_cache_hits") == 2
    assert t_b.counters.get("vec_cache_misses") == 1
    assert t_b.counters.get("vec_raw_bytes") == len(new_raw_1.encode("utf-8"))

    # Case C: explicit in-process eviction handles same updated_at and same byte length.
    same_len_vec_1 = [0.234567, 0.123456, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    same_len_raw_1 = json.dumps(same_len_vec_1, separators=(",", ":"))
    assert len(same_len_raw_1) == len(new_raw_1)
    async with env.db.get_db() as session:
        await session.execute(
            text(
                'UPDATE companion_vector_jobs SET "values" = :v '
                "WHERE domain = :d AND identity = :i"
            ),
            {"v": same_len_raw_1, "d": domain, "i": jid1},
        )
        await session.commit()
    env.index._evict_cached_job(domain, jid1)

    res_c = await env.index.available(env.event)
    by_id_c = {r["memory_id"]: r["values"] for r in res_c}
    assert by_id_c["mem-01"] == tuple(same_len_vec_1)


@pytest.mark.asyncio
async def test_corrupt_row_does_not_starve_valid_rows_under_limit(vector_env):
    env = vector_env
    env.context.companion_configuration["memory"]["retrieval_advanced"][
        "embedding_candidate_limit"
    ] = 2
    base_ts = time.time()

    # Corrupt newest row (invalid JSON) followed by two valid rows.
    await _seed_memory_with_job(
        env,
        mid="mem-corrupt",
        content="bad vector row",
        values=[0.0] * 8,
        updated_at=base_ts + 5.0,
        raw_values="{not-json",
    )
    await _seed_memory_with_job(
        env,
        mid="mem-v1",
        content="valid 1",
        values=[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        updated_at=base_ts,
    )
    await _seed_memory_with_job(
        env,
        mid="mem-v2",
        content="valid 2",
        values=[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        updated_at=base_ts - 1.0,
    )

    res = await env.index.available(env.event)
    assert [r["memory_id"] for r in res] == ["mem-v1", "mem-v2"]


@pytest.mark.asyncio
async def test_chunked_64_row_flush_bounds_cold_fetch_batches(vector_env):
    """Cold scan flushes pending_misses in batches of 64 to cap peak raw JSON memory."""
    env = vector_env
    base_ts = time.time()
    n = 140
    for i in range(n):
        vec = [float((i % 8) == j) + (0.01 * (i + 1) if j == 0 else 0.0) for j in range(8)]
        await _seed_memory_with_job(
            env,
            mid=f"mem-b-{i:03d}",
            content=f"batch memory {i}",
            values=vec,
            updated_at=base_ts - i,
        )

    batch_sizes: list[int] = []

    def _listener(_conn, _cursor, statement, parameters, _context, _executemany):
        if _selects_raw_values_lob(statement):
            # Count bound job identity parameters inside WHERE identity IN (...).
            low = statement.lower()
            if "identity in (" in low:
                # Extract placeholder count between "identity in (" and ")".
                start = low.index("identity in (") + len("identity in (")
                end = low.index(")", start)
                batch_sizes.append(statement[start:end].count("?"))

    sa_event.listen(env.db.engine.sync_engine, "before_cursor_execute", _listener)
    t1, tok1 = _run_with_timing(env.event)
    try:
        res = await env.index.available(env.event)
    finally:
        sa_event.remove(env.db.engine.sync_engine, "before_cursor_execute", _listener)
        current_turn_timing.reset(tok1)

    assert [r["memory_id"] for r in res] == [f"mem-b-{i:03d}" for i in range(n)]
    assert t1.counters.get("vec_cache_misses") == n
    assert t1.counters.get("vec_cache_hits", 0) == 0
    assert batch_sizes == [64, 64, 12]


@pytest.mark.asyncio
async def test_over_400_rows_uses_join_companion_head_and_skips_lob_on_hot_hit(
    vector_env,
):
    """Working sets >400 rows take the JOIN CompanionHead branch with zero hot LOB reads."""
    env = vector_env
    base_ts = time.time()
    n = 415
    domain = env.authority.domain(env.event)
    heads = []
    revs = []
    jobs = []
    for i in range(n):
        mid = f"mem-j-{i:03d}"
        payload = {
            "content": f"join item {i}",
            "memory_type": "observation",
            "subject_id": "user-1",
            "sensitivity": "private",
        }
        text_hash = hashlib.sha256(
            env.index._embedding_text(payload).encode()
        ).hexdigest()
        jid = _job_id_for(mid, 1, env.vectors._fingerprint, text_hash)
        vec = [float((i % 8) == j) + 0.001 * i for j in range(8)]
        ts = base_ts - i
        heads.append(
            CompanionHead(
                domain=domain, kind="memory", entry_id=mid, revision=1, allowed=True
            )
        )
        revs.append(
            CompanionRevision(
                domain=domain,
                kind="memory",
                entry_id=mid,
                revision=1,
                payload=json.dumps(payload, sort_keys=True),
                source_refs="[]",
                created_at=ts,
            )
        )
        jobs.append(
            CompanionVectorJob(
                domain=domain,
                identity=jid,
                memory_id=mid,
                memory_revision=1,
                provider_id="emb-test",
                configuration_hash=env.vectors._fingerprint,
                text_hash=text_hash,
                state="complete",
                values=json.dumps(vec, separators=(",", ":")),
                created_at=ts,
                updated_at=ts,
            )
        )
    async with env.db.get_db() as session:
        session.add_all(heads)
        session.add_all(revs)
        session.add_all(jobs)
        await session.commit()

    stmts1, stop1 = _capture_sql(env.db.engine)
    try:
        cold = await env.index.available(env.event)
    finally:
        stop1()

    assert len(cold) == n
    assert any(
        "join companion_heads" in s.lower() and "from companion_vector_jobs" in s.lower()
        for s in stmts1
    )

    stmts2, stop2 = _capture_sql(env.db.engine)
    t2, tok2 = _run_with_timing(env.event)
    try:
        hot = await env.index.available(env.event)
    finally:
        stop2()
        current_turn_timing.reset(tok2)

    assert [r["memory_id"] for r in hot] == [r["memory_id"] for r in cold]
    assert t2.counters.get("vec_cache_hits") == n
    assert t2.counters.get("vec_cache_misses", 0) == 0
    assert t2.counters.get("vec_raw_bytes", 0) == 0
    assert [s for s in stmts2 if _selects_raw_values_lob(s)] == []


@pytest.mark.asyncio
async def test_note_kind_and_candidates_filter_path(vector_env):
    """kind='note' and explicit candidates filtering stay exact on cold and hot reads."""
    env = vector_env
    base_ts = time.time()
    domain = env.authority.domain(env.event)

    note_rows = [
        ("note-01", "first note", [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], base_ts),
        ("note-02", "second note", [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], base_ts - 1),
        ("note-03", "third note", [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0], base_ts - 2),
    ]
    async with env.db.get_db() as session:
        for nid, body, vec, ts in note_rows:
            payload = {
                "title": nid,
                "content": body,
                "subject_id": "user-1",
                "sensitivity": "private",
            }
            text_hash = hashlib.sha256(
                env.index._embedding_text(payload, "note").encode()
            ).hexdigest()
            jid = _job_id_for(nid, 1, env.vectors._fingerprint, text_hash)
            session.add(
                CompanionHead(
                    domain=domain, kind="note", entry_id=nid, revision=1, allowed=True
                )
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="note",
                    entry_id=nid,
                    revision=1,
                    payload=json.dumps(payload, sort_keys=True),
                    source_refs="[]",
                    created_at=ts,
                )
            )
            session.add(
                CompanionVectorJob(
                    domain=domain,
                    identity=jid,
                    memory_id=nid,
                    memory_revision=1,
                    provider_id="emb-test",
                    configuration_hash=env.vectors._fingerprint,
                    text_hash=text_hash,
                    state="complete",
                    values=json.dumps(vec, separators=(",", ":")),
                    created_at=ts,
                    updated_at=ts,
                )
            )
        await session.commit()

    async def _note_records(session, _event, entry_id=None):
        from sqlalchemy import select as sa_select

        stmt = (
            sa_select(CompanionHead, CompanionRevision)
            .join(
                CompanionRevision,
                (CompanionRevision.domain == CompanionHead.domain)
                & (CompanionRevision.kind == CompanionHead.kind)
                & (CompanionRevision.entry_id == CompanionHead.entry_id)
                & (CompanionRevision.revision == CompanionHead.revision),
            )
            .where(
                CompanionHead.domain == domain,
                CompanionHead.kind == "note",
                CompanionHead.allowed.is_(True),
            )
        )
        if entry_id is not None:
            stmt = stmt.where(CompanionHead.entry_id == entry_id)
        out = []
        for head, rec in (await session.execute(stmt)).all():
            out.append((head, rec, json.loads(rec.payload), ()))
        return out

    env.context.companion_notes = SimpleNamespace(
        current=lambda _ev: True,
        domain=lambda _ev: domain,
        records=_note_records,
    )

    subset = {("note-01", 1), ("note-03", 1)}
    cold = await env.index.available(env.event, kind="note", candidates=subset)
    assert [r["memory_id"] for r in cold] == ["note-01", "note-03"]

    t_hot, tok_hot = _run_with_timing(env.event)
    stmts_hot, stop_hot = _capture_sql(env.db.engine)
    try:
        hot = await env.index.available(env.event, kind="note", candidates=subset)
    finally:
        stop_hot()
        current_turn_timing.reset(tok_hot)

    assert [r["memory_id"] for r in hot] == ["note-01", "note-03"]
    assert t_hot.counters.get("vec_cache_hits") == 2
    assert t_hot.counters.get("vec_cache_misses", 0) == 0
    assert t_hot.counters.get("vec_raw_bytes", 0) == 0
    assert [s for s in stmts_hot if _selects_raw_values_lob(s)] == []


@pytest.mark.asyncio
async def test_sqlite_below_343_fallback_omits_octet_length_and_checks_values(
    vector_env, monkeypatch
):
    """When SQLite < 3.43.0, fallback omits octet_length and compares raw values directly."""
    import astrbot.core.companion.vector_index as vector_index_mod

    monkeypatch.setattr(vector_index_mod, "_SQLITE_HAS_OCTET_LENGTH", False)
    env = vector_env
    base_ts = time.time()
    domain, jid0 = await _seed_memory_with_job(
        env,
        mid="mem-fb-0",
        content="fallback item 0",
        values=[0.123456, 0.234567, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        updated_at=base_ts,
    )
    await _seed_memory_with_job(
        env,
        mid="mem-fb-1",
        content="fallback item 1",
        values=[0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        updated_at=base_ts - 1.0,
    )

    # Cold read: no octet_length emitted, misses=2.
    stmts1, stop1 = _capture_sql(env.db.engine)
    t1, tok1 = _run_with_timing(env.event)
    try:
        res1 = await env.index.available(env.event)
    finally:
        stop1()
        current_turn_timing.reset(tok1)

    assert [r["memory_id"] for r in res1] == ["mem-fb-0", "mem-fb-1"]
    assert not any("octet_length" in s.lower() for s in stmts1)
    assert t1.counters.get("vec_cache_misses") == 2
    assert t1.counters.get("vec_cache_hits", 0) == 0

    # Hot read: still no octet_length, hits=2.
    stmts2, stop2 = _capture_sql(env.db.engine)
    t2, tok2 = _run_with_timing(env.event)
    try:
        res2 = await env.index.available(env.event)
    finally:
        stop2()
        current_turn_timing.reset(tok2)

    assert [r["memory_id"] for r in res2] == ["mem-fb-0", "mem-fb-1"]
    assert not any("octet_length" in s.lower() for s in stmts2)
    assert t2.counters.get("vec_cache_hits") == 2
    assert t2.counters.get("vec_cache_misses", 0) == 0

    # Same updated_at and exact same byte length update is still caught via value equality.
    swapped_vec = [0.234567, 0.123456, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    swapped_raw = json.dumps(swapped_vec, separators=(",", ":"))
    async with env.db.get_db() as session:
        await session.execute(
            text(
                'UPDATE companion_vector_jobs SET "values" = :v '
                "WHERE domain = :d AND identity = :i"
            ),
            {"v": swapped_raw, "d": domain, "i": jid0},
        )
        await session.commit()

    t3, tok3 = _run_with_timing(env.event)
    try:
        res3 = await env.index.available(env.event)
    finally:
        current_turn_timing.reset(tok3)

    assert {r["memory_id"]: r["values"] for r in res3}["mem-fb-0"] == tuple(swapped_vec)
    assert t3.counters.get("vec_cache_hits") == 1
    assert t3.counters.get("vec_cache_misses") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("octets", [False, True])
async def test_mixed_vector_encodings_verify_and_score_identically(
    vector_env, monkeypatch, octets
):
    from astrbot.core.companion import vector_index
    from astrbot.core.companion.management import _count_vectors
    from astrbot.core.companion.vector_codec import exact_f32_blob

    if octets and not vector_index._SQLITE_HAS_OCTET_LENGTH:
        pytest.skip("SQLite lacks octet_length")
    monkeypatch.setattr(vector_index, "_SQLITE_HAS_OCTET_LENGTH", octets)
    values = [0.25, -0.125, 1.0, -0.0, 0.0, 0.0, 0.0, 0.0]
    packed = exact_f32_blob(values)
    damaged = packed[:-1] + bytes([packed[-1] ^ 1])
    rows = [json.dumps(values), packed, damaged]
    assert _count_vectors(rows, set()) == (2, 1)
    for i, row in enumerate(rows):
        await _seed_memory_with_job(
            vector_env,
            mid=str(i),
            content=str(i),
            values=values,
            raw_values=row,
            updated_at=time.time() - i,
        )
    for _ in range(2):
        hits = await vector_env.index.available(vector_env.event)
        assert [(r["memory_id"], r["values"]) for r in hits] == [
            ("0", tuple(values)),
            ("1", tuple(values)),
        ]


def test_f32_loss_and_corruption_are_never_accepted():
    import struct

    from astrbot.core.companion.vector_codec import decode_vector, exact_f32_blob

    for invalid in (
        [],
        [0.0],
        [0.1],
        [True],
        [math.nan],
        [math.inf],
        [1e200],
        [2**24 + 1],
    ):
        assert exact_f32_blob(invalid) is None
    values = [0.5, -0.0, 2**-149, -1.0] * 1024
    packed = exact_f32_blob(values)
    assert len(packed) == 4 * len(values) + 44
    for raw in (packed, bytearray(packed), memoryview(packed)):
        assert decode_vector(raw, validate_only=True)
        assert struct.pack("<4096d", *decode_vector(raw)) == struct.pack(
            "<4096d", *values
        )
    for bad in (packed[:12], packed[1:], packed[:-1], packed + b"x", packed[::-1]):
        assert decode_vector(bad) is None
        assert not decode_vector(bad, validate_only=True)
