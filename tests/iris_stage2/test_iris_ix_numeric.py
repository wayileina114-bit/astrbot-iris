import hashlib
import json
import math
import random
import struct
from types import SimpleNamespace

import pytest

from astrbot.core.companion.management import _count_vectors
from astrbot.core.companion.retained_vectors import (
    legacy_memory_embedding_hash,
    parse_retained_vector_lookup,
)
from astrbot.core.companion.vector_index import MemoryVectorIndex
from tests.iris_stage2.test_live_retrieval import retrieval_runtime as retrieval_runtime
from tests.test_iris_tomorrow_w3_memory_twogen import companion_env as companion_env


def job_for(raw, dim=3):
    return SimpleNamespace(
        state="complete",
        memory_id="a",
        memory_revision=1,
        configuration_hash="b",
        text_hash="c",
        values=raw,
        updated_at=1,
        dimension=dim,
        identity=hashlib.sha256(b'["a",1,"b","c"]').hexdigest(),
    )


@pytest.mark.asyncio
async def test_warm_job_requires_complete_state_and_dimensions(retrieval_runtime):
    ctx, _, _, _ = retrieval_runtime
    idx = ctx.companion_vectors.indexer
    job = job_for("[1,2,3]")
    assert idx._current_values("dom", job, 3) == (1.0, 2.0, 3.0)
    job.state = "unknown"
    assert idx._current_values("dom", job, 3) is None
    job.state = "complete"
    job.dimension = 2
    assert idx._current_values("dom", job, 3) is None


def table(rows):
    return json.dumps(
        {
            "columns": list(rows[0]),
            "rows": [[["text", v] for v in r.values()] for r in rows],
        }
    )


@pytest.mark.parametrize(
    "raw", ["[" + "9" * 400 + ",0,0]", "[" * 1500 + "1" + "]" * 1500]
)
def test_bad_archive_cannot_block_sibling(raw):
    memories = [{"id": i, "content": f"record {i}"} for i in range(2)]
    rows = [
        {
            "memory_id": m["id"],
            "provider_id": "p",
            "text_hash": legacy_memory_embedding_hash(m),
            "dimension": 3,
            "vector": value,
        }
        for m, value in zip(memories, [raw, "[1,0,0]"])
    ]
    lookup = parse_retained_vector_lookup(table(memories), table(rows), "p", 1200, 3)
    assert lookup(0) is None
    assert lookup(1)[1] == (1.0, 0.0, 0.0)


def test_strict_vector_results():
    rng = random.Random(123)
    samples = [struct.unpack("d", rng.randbytes(8))[0] for _ in range(20000)]
    samples = [x for x in samples if math.isfinite(x)]
    for vals in (
        samples,
        [0.0, -0.0, 1e-323, 1e308, 1.7976931348623157e308, 2**53 + 1],
        [0, -1, 0, 0],
    ):
        raw = json.dumps(vals, separators=(",", ":"))
        got = MemoryVectorIndex._valid_complete_values(None, job_for(raw, len(vals)))
        assert [v.hex() for v in got] == [float(x).hex() for x in vals]
    for bad in [
        "[1,]",
        "[.5]",
        "[1.]",
        "[+1]",
        "[01]",
        "[NaN]",
        "[1,Infinity]",
        "[true,1]",
        "[0,-0.0]",
        "[1e999]",
        "[1]x",
        "[1e]",
        "[1,,2]",
        "[1 2]",
        "[1,null]",
        "[1,{}]",
        "[]",
        "[1]\\u0000",
        "[1,\x00]",
    ]:
        assert (
            MemoryVectorIndex._valid_complete_values(None, job_for(bad, None)) is None
        )
        assert _count_vectors([bad], set()) == (0, 1)


@pytest.mark.asyncio
async def test_archive_rechecks_table_grant_after_warm_read(companion_env):
    import time

    from sqlalchemy import event as sql_event

    from astrbot.core.db.po import CompanionHead
    from tests.test_iris_tomorrow_w3_memory_twogen import (
        _add_legacy_archive,
        _add_memory_row,
        _DummyEmbeddingProvider,
        _DummyVectors,
        _StubEvent,
    )

    env = companion_env
    event = _StubEvent()
    domain = env.authority.domain(event)
    provider = _DummyEmbeddingProvider("emb-w3", dim=4)
    vectors = _DummyVectors(env.context, provider)
    env.context.companion_vectors = vectors
    index = MemoryVectorIndex(env.context, vectors)
    archive = "iris-nine"
    await _add_memory_row(
        env.db,
        domain,
        "one",
        {
            "content": "legacy retained memory",
            "memory_type": "observation",
            "subject_id": "user-1",
            "sensitivity": "private",
            "_legacy_import": {
                "archive_id": archive,
                "original_memory_id": "old",
                "original_created_at": "2025-11-01T10:00:00+08:00",
            },
        },
        created_at=time.time(),
    )
    await _add_legacy_archive(
        env.db,
        archive_id=archive,
        domain=domain,
        provider_id="emb-w3",
        fingerprint=vectors._fingerprint,
        entries=[("one", "old", 1, "legacy retained memory", [0.0, 1.0, 0.0, 0.0])],
    )
    owner = json.dumps(["legacy_memory", archive], separators=(",", ":"))
    queries = []

    def capture(conn, cursor, statement, args, *_):
        if owner in args:
            queries.append(statement)

    sql_event.listen(env.db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        assert [x["memory_id"] for x in await index.available(event)] == ["one"]
    finally:
        sql_event.remove(env.db.engine.sync_engine, "before_cursor_execute", capture)
    print("ARCHIVE_READS", len(queries))
    async with env.db.get_db() as session:
        head = await session.get(
            CompanionHead,
            (
                owner,
                "legacy_memory_table",
                hashlib.sha256(b"memory_embeddings").hexdigest(),
            ),
        )
        head.allowed = False
        await session.commit()
    assert await index.available(event) == []
    assert len(queries) == 2


def test_vector_backend(monkeypatch):
    import os

    from astrbot.core.companion import vector_codec as codec

    if os.getenv("IRIS_REQUIRE_NATIVE") == "1":
        assert codec._freeze and codec._valid
        original = [1.0, -0.0]
        frozen = codec._freeze(original)
        original[0] = 0.0
        assert frozen == (1.0, 0.0) and not codec._valid(original)
        assert codec._freeze([1]) is NotImplemented
        assert not codec._valid([float("inf")])
    if os.getenv("IRIS_EXPECT_PORTABLE") == "1":
        assert codec._freeze is codec._valid is None
    monkeypatch.setattr(codec, "_freeze", None)
    monkeypatch.setattr(codec, "_valid", None)
    assert codec.decode_vector("[1.5,0]") == (1.5, 0.0)
    assert not codec.decode_vector("[true,2]", validate_only=True)


@pytest.mark.asyncio
async def test_small_limit_stops_database_materialization(retrieval_runtime):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import event

    from astrbot.core.db.po import CompanionVectorJob
    from tests.iris_stage2.test_live_retrieval import _archive, _message

    ctx, db, vec, _ = retrieval_runtime
    n = 70
    vec.dimension = 3
    ev = await _message(ctx, db, "93871", "山野大桥旁边的木屋")
    stamp = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    await _archive(
        db,
        "known",
        stamp,
        [(f"key{i}", f"山野大桥旁边的木屋 {i}", "approved") for i in range(n)],
    )
    ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
    idx = ctx.companion_vectors.indexer
    _, fp, _ = idx.vectors._route("embedding")
    rng = random.Random(885)
    ids = []
    async with db.get_db() as session:
        domain, records = await idx._records(session, ev, "memory")
        assert len(records) == n
        for i, (head, _, payload, _) in enumerate(records):
            mid = head.entry_id
            th = hashlib.sha256(
                idx._embedding_text(payload, "memory").encode()
            ).hexdigest()
            identity = hashlib.sha256(
                json.dumps([mid, head.revision, fp, th], separators=(",", ":")).encode()
            ).hexdigest()
            v = json.dumps(
                [rng.uniform(-1, 1) for _ in range(vec.dimension)],
                separators=(",", ":"),
            )
            ids.append(mid)
            session.add(
                CompanionVectorJob(
                    domain=domain,
                    identity=identity,
                    memory_id=mid,
                    memory_revision=head.revision,
                    provider_id="offline-vector",
                    configuration_hash=fp,
                    text_hash=th,
                    values=v,
                    state="complete",
                    created_at=i,
                    updated_at=i,
                )
            )
        await session.commit()

    ctx.companion_configuration["memory"]["retrieval_advanced"][
        "embedding_candidate_limit"
    ] = 3
    loaded = []

    def capture(job, context):
        loaded.append(job.memory_id)

    event.listen(CompanionVectorJob, "load", capture)
    try:
        rows = await idx.available(ev)
    finally:
        event.remove(CompanionVectorJob, "load", capture)
    assert [r["memory_id"] for r in rows] == ids[::-1][:3]
    assert 3 <= len(loaded) <= 32
