"""Original retrieval contract under acceleration, corruption and fallback."""

from __future__ import annotations

import builtins
import hashlib
import importlib
import importlib.util
import json
import math
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from astrbot.core.companion import semantic
from astrbot.core.db.po import CompanionRevision, CompanionVectorJob
from tests.iris_stage2.test_live_retrieval import (
    _archive,
    _indexed,
    _message,
    _project,
)
from tests.iris_stage2.test_live_retrieval import (
    retrieval_runtime as retrieval_runtime,
)


def reference(q, v):
    qn = math.sqrt(sum(x * x for x in q))
    vn = math.sqrt(sum(x * x for x in v))
    if len(q) != len(v) or not qn or not vn:
        return None
    return sum(x * y for x, y in zip(q, v)) / (qn * vn)


def test_exact_warm_and_fallback_math(monkeypatch):
    active = getattr(semantic, "_native_cosine", None)
    if os.environ.get("IRIS_REQUIRE_NATIVE") == "1":
        assert active is not None
        assert (
            active
            is importlib.import_module("astrbot.core.companion._vector_math").cosine
        )
    rng = random.Random(25655)
    for size in (1, 3, 8, 97, 1024, 4096):
        a = tuple(rng.uniform(-0.5, 0.5) for _ in range(size))
        rows = [a, tuple(-x for x in a), tuple(0.0 for _ in a), a[1:]]
        rows.extend(tuple(rng.uniform(-1, 1) for _ in a) for _ in range(32))
        for row in rows:
            expected = reference(a, row)
            if active:
                assert active(a, row) == expected
            with monkeypatch.context() as force:
                force.setattr(semantic, "_native_cosine", None)
                assert (
                    semantic._cosine(a, row, math.sqrt(sum(x * x for x in a)))
                    == expected
                )
    assert semantic._cosine((3.0, 4.0), (3, 4), 5.0) == 1.0
    assert semantic._cosine((3.0, 4.0), (math.inf, 4.0), 5.0) is None
    assert semantic._cosine((3.0, 4.0), (float("nan"), 4.0), 5.0) is None
    assert semantic._cosine((3.0, 4.0), (1.0e308, 1.0e308), 5.0) is None
    assert semantic._cosine((0.0, 0.0), (1.0, 1.0), 0.0) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        "null",
        "[" + "9" * 400 + ",1,1]",
        "[" * 1500 + "1" + "]" * 1500,
        "[0,0,0]",
        "[5,4]",
        "[true,1,1]",
        "[1,1,1e1000]",
        "[9,8,7]",
    ],
)
async def test_overwrite_without_timestamp_change_does_not_reuse_warm_values(
    retrieval_runtime, bad
):
    ctx, db, _, _ = retrieval_runtime
    ev = await _message(ctx, db, "97011", "山野大桥")
    idx = await _indexed(ctx, db, ev)
    (old,) = await idx.available(ev)
    assert old["values"] == (1.0, 0.0, 0.0)
    async with db.get_db() as session:
        job = (await session.execute(select(CompanionVectorJob))).scalar_one()
        job.values = bad
        await session.commit()
    tried = await idx.available(ev)
    if bad == "[9,8,7]":
        assert [r["values"] for r in tried] == [(9.0, 8.0, 7.0)]
    else:
        assert not tried


@pytest.mark.asyncio
async def test_ties_thresholds_and_revoked_revision_are_backend_independent(
    monkeypatch,
):
    query = SimpleNamespace(
        provider_id="provider", configuration_hash="A", values=(1.0, 0.0, 0.0)
    )
    values = [
        (1.0, 0.0, 0.0),
        (1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, 0.0, 0.0),
        (0.6, 0.8, 0.0),
        (0.6, 0.8, 0.0),
        (0.6, 0.8),
    ]
    rows = [
        {
            "memory_id": f"item{index}",
            "memory_revision": 1,
            "text_hash": f"hash{index}",
            "provider_id": "provider",
            "configuration_hash": "A",
            "values": v,
        }
        for index, v in enumerate(values)
    ]

    class Vectors:
        def __init__(self):
            self.indexer = self
            self.answered = False

        async def available(self, event):
            return rows[1:] if self.answered else rows

        async def query(self, event, body, **kwargs):
            self.answered = True
            return query

    for backend in (getattr(semantic, "_native_cosine", None), None):
        monkeypatch.setattr(semantic, "_native_cosine", backend)
        for threshold in [0.6, math.nextafter(0.6, 0), math.nextafter(0.6, 1), 1.0]:
            vector, scores = await semantic.memory_semantic_scores(
                object(),
                "text",
                Vectors(),
                {
                    "embedding_top_k": 2,
                    "embedding_score_threshold": threshold,
                    "embedding_weight": 1,
                },
            )
            assert vector is query
            assert list(scores) == (
                [("item1", 1), ("item4", 1)] if threshold <= 0.6 else [("item1", 1)]
            )
            assert scores[("item1", 1)] == 1.0


@pytest.mark.asyncio
async def test_repaired_content_without_bumped_revision_cannot_reuse_old_embedding(
    retrieval_runtime,
):
    ctx, db, _, _ = retrieval_runtime
    ev = await _message(ctx, db, "97012", "山野大桥")
    idx = await _indexed(ctx, db, ev)
    (old,) = await idx.available(ev)
    async with db.get_db() as session:
        row = (
            await session.execute(
                select(CompanionRevision).where(
                    CompanionRevision.entry_id == old["memory_id"],
                    CompanionRevision.revision == old["memory_revision"],
                )
            )
        ).scalar_one()
        assert "VECTOR_BRIDGE" in row.payload
        row.payload = row.payload.replace("VECTOR_BRIDGE", "COAST_TRAIN")
        await session.commit()
    assert not await idx.available(ev)


@pytest.mark.asyncio
async def test_repaired_vector_during_query_does_not_get_scored_using_old_coordinates():
    old = {
        "memory_id": "one",
        "memory_revision": 2,
        "provider_id": "p",
        "configuration_hash": "f",
        "text_hash": "t",
        "values": (1.0, 0.0),
    }

    class Vectors:
        def __init__(self):
            self.indexer = self
            self.answered = False

        async def available(self, event):
            return [{**old, "values": (0.0, 1.0)}] if self.answered else [old]

        async def query(self, event, body, **kwargs):
            self.answered = True
            return SimpleNamespace(
                provider_id="p", configuration_hash="f", values=(1.0, 0.0)
            )

    vector, scores = await semantic.memory_semantic_scores(
        object(), "query", Vectors(), {"embedding_score_threshold": 0.1}
    )
    assert vector and scores == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_values", ["[NaN,1,1]", "[-Infinity,1,1]"])
async def test_nan_and_neg_inf_in_db_rejected_without_poisoning_sibling(
    retrieval_runtime, bad_values
):
    """Non-finite JSON tokens in one DB row must be rejected without hurting siblings."""
    ctx, db, _, _ = retrieval_runtime
    ev = await _message(ctx, db, "97021", "山野大桥附近的木屋和灯塔")
    stamp = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=5)).isoformat()
    archived = await _archive(
        db,
        "siblings",
        stamp,
        [
            ("bad_row", "山野大桥附近有间木屋 CORRUPT_SIBLING", "approved"),
            ("good_row", "山野大桥附近有座灯塔 HEALTHY_SIBLING", "approved"),
        ],
    )
    bad_id = archived["memories"]["bad_row"]["memory_id"]
    good_id = archived["memories"]["good_row"]["memory_id"]
    ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
    idx = ctx.companion_vectors.indexer
    receipts = await idx.index(ev, [bad_id, good_id])
    assert receipts == [{"state": "complete"}, {"state": "complete"}]
    warm = await idx.available(ev)
    assert {row["memory_id"] for row in warm} == {bad_id, good_id}

    async with db.get_db() as session:
        bad_job = (
            await session.execute(
                select(CompanionVectorJob).where(CompanionVectorJob.memory_id == bad_id)
            )
        ).scalar_one()
        bad_job.values = bad_values
        await session.commit()

    available = await idx.available(ev)
    assert [row["memory_id"] for row in available] == [good_id]
    assert available[0]["values"] == (1.0, 0.0, 0.0)
    integrity = await idx.verify_scope_integrity(ev)
    assert integrity["corrupted_count"] == 1
    assert integrity["indexed_count"] == 1
    projected = await _project(ctx, ev)
    assert "HEALTHY_SIBLING" in projected


@pytest.mark.asyncio
async def test_current_values_cache_bounds_and_close_clears(retrieval_runtime):
    """_current_values enforces entry and byte caps, and close() clears all cached data."""
    ctx, _, _, _ = retrieval_runtime
    idx = ctx.companion_vectors.indexer

    def make_job(mid: str, values_json: str, dim: int):
        cfg_hash = "cfg"
        text_hash = f"th-{mid}"
        identity = hashlib.sha256(
            json.dumps([mid, 1, cfg_hash, text_hash], separators=(",", ":")).encode()
        ).hexdigest()
        return SimpleNamespace(
            state="complete",
            identity=identity,
            memory_id=mid,
            memory_revision=1,
            configuration_hash=cfg_hash,
            text_hash=text_hash,
            values=values_json,
            dimension=dim,
            updated_at=1.0,
        )

    # 1. Exceed the 4096-entry bound.
    for i in range(4100):
        job = make_job(f"small-{i}", "[1,0,0]", 3)
        assert idx._current_values("dom", job, 3) == (1.0, 0.0, 0.0)
    assert len(idx._vector_values_cache) == 4096
    assert idx._vector_cache_bytes > 0
    cached_mids = {key[2] for key in idx._vector_values_cache}
    assert "small-0" not in cached_mids
    assert "small-3" not in cached_mids
    assert "small-4099" in cached_mids

    # 2. Exceed the 64 MiB byte bound with fewer than 4096 entries.
    big_dim = 100_000
    big_json = "[" + ",".join(["1"] * big_dim) + "]"
    for i in range(25):
        job = make_job(f"big-{i}", big_json, big_dim)
        decoded = idx._current_values("dom", job, big_dim)
        assert decoded is not None and len(decoded) == big_dim
    assert idx._vector_cache_bytes <= 64 * 1024 * 1024
    assert len(idx._vector_values_cache) < 25
    big_mids = {key[2] for key in idx._vector_values_cache}
    assert "big-0" not in big_mids
    assert "big-24" in big_mids

    # 3. close() clears cache and resets byte counter.
    await idx.close()
    assert len(idx._vector_values_cache) == 0
    assert idx._vector_cache_bytes == 0


@pytest.mark.asyncio
async def test_embedding_max_text_chars_change_invalidates_without_revision_bump(
    retrieval_runtime,
):
    """Changing embedding_max_text_chars invalidates stored projections without revision bump."""
    ctx, db, _, _ = retrieval_runtime
    ev = await _message(ctx, db, "97031", "长文本投影配置校验")
    stamp = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=3)).isoformat()
    long_content = "山野大桥长文本记录 " + ("海风与潮汐的观测细节" * 40)
    archived = await _archive(
        db, "longproj", stamp, [("long1", long_content, "approved")]
    )
    mem_id = archived["memories"]["long1"]["memory_id"]
    ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
    ctx.companion_configuration["memory"]["retrieval_advanced"][
        "embedding_max_text_chars"
    ] = 1200
    idx = ctx.companion_vectors.indexer
    assert await idx.index(ev, [mem_id]) == [{"state": "complete"}]
    (initial,) = await idx.available(ev)
    assert initial["memory_id"] == mem_id
    initial_rev = initial["memory_revision"]

    ctx.companion_configuration["memory"]["retrieval_advanced"][
        "embedding_max_text_chars"
    ] = 210
    assert await idx.available(ev) == []

    async with db.get_db() as session:
        rev_row = (
            await session.execute(
                select(CompanionRevision).where(CompanionRevision.entry_id == mem_id)
            )
        ).scalar_one()
        assert rev_row.revision == initial_rev

    ctx.companion_configuration["memory"]["retrieval_advanced"][
        "embedding_max_text_chars"
    ] = 1200
    (restored,) = await idx.available(ev)
    assert restored["memory_id"] == mem_id
    assert restored["memory_revision"] == initial_rev


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["revoke_all", "mutate_vector"])
async def test_memory_semantic_scores_verify_result_rejects_mid_query_changes(mode):
    """With notes enabled, verify_result rejects mid-query revocation and vector mutation."""
    kept = {
        "memory_id": "kept",
        "memory_revision": 1,
        "provider_id": "p",
        "configuration_hash": "cfg",
        "text_hash": "tk",
        "values": (1.0, 0.0, 0.0),
    }
    target = {
        "memory_id": "target",
        "memory_revision": 1,
        "provider_id": "p",
        "configuration_hash": "cfg",
        "text_hash": "tt",
        "values": (1.0, 0.0, 0.0),
    }
    note_row = {
        "memory_id": "note1",
        "memory_revision": 1,
        "provider_id": "p",
        "configuration_hash": "cfg",
        "text_hash": "tn",
        "values": (0.8, 0.6, 0.0),
    }
    query_vec = SimpleNamespace(
        provider_id="p", configuration_hash="cfg", values=(1.0, 0.0, 0.0)
    )

    class VectorsWithNotes:
        def __init__(self):
            self.indexer = self
            self.mutated = False
            self.saw_authorize_result = False
            self.context = SimpleNamespace(
                companion_notes=SimpleNamespace(current=lambda event: True),
                companion_configuration={
                    "memory": {"visibility": {"allow_self_timeline_everywhere": True}}
                },
            )

        async def available(self, event, *, kind="memory", native_entry_id=None):
            if kind == "note":
                return [] if (self.mutated and mode == "revoke_all") else [note_row]
            if self.mutated:
                if mode == "revoke_all":
                    return []
                rows = [kept, {**target, "values": (0.0, 1.0, 0.0)}]
            else:
                rows = [kept, target]
            if native_entry_id is not None:
                return [r for r in rows if r["memory_id"] == native_entry_id]
            return rows

        async def query(self, event, body, **kwargs):
            authorize = kwargs.get("authorize")
            authorize_result = kwargs.get("authorize_result")
            assert authorize is not None and authorize_result is not None
            self.saw_authorize_result = True
            assert await authorize() is True
            self.mutated = True
            allowed = await authorize_result()
            if not allowed:
                return None
            return query_vec

    vectors = VectorsWithNotes()
    vector, scores = await semantic.memory_semantic_scores(
        object(), "query", vectors, {"embedding_score_threshold": 0.5}
    )
    assert vectors.saw_authorize_result is True
    if mode == "revoke_all":
        assert vector is None
        assert scores == {}
    else:
        assert vector is query_vec
        assert ("kept", 1) in scores
        assert ("note1", 1) in scores
        assert ("target", 1) not in scores


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_type", [ImportError, OSError])
async def test_live_import_error_and_os_error_fallback_matches_native(
    monkeypatch, exc_type
):
    """Real ImportError/OSError on _vector_math falls back cleanly with identical ranking."""
    real_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if (
            name == "_vector_math"
            or (level > 0 and name.endswith("_vector_math"))
            or "_vector_math" in (fromlist or ())
        ):
            raise exc_type("Simulated native extension load failure")
        return real_import(name, globals, locals, fromlist, level)

    spec = importlib.util.spec_from_file_location(
        "astrbot.core.companion._semantic_fallback_probe",
        Path(semantic.__file__),
    )
    assert spec is not None and spec.loader is not None
    fallback_mod = importlib.util.module_from_spec(spec)
    fallback_mod.__package__ = "astrbot.core.companion"
    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", guarded_import)
        spec.loader.exec_module(fallback_mod)

    assert fallback_mod._native_cosine is None
    if os.environ.get("IRIS_REQUIRE_NATIVE") == "1":
        assert semantic._native_cosine is not None

    query = SimpleNamespace(
        provider_id="provider", configuration_hash="A", values=(1.0, 0.0, 0.0)
    )
    rows = [
        {
            "memory_id": f"m{i}",
            "memory_revision": 1,
            "text_hash": f"h{i}",
            "provider_id": "provider",
            "configuration_hash": "A",
            "values": vals,
        }
        for i, vals in enumerate(
            [
                (1.0, 0.0, 0.0),
                (1.0, 0.0, 0.0),
                (0.6, 0.8, 0.0),
                (0.6, 0.8, 0.0),
                (0.0, 1.0, 0.0),
                (0.0, 0.0, 0.0),
                (0.6, 0.8),
            ]
        )
    ]

    class Vectors:
        def __init__(self):
            self.indexer = self

        async def available(self, event):
            return rows

        async def query(self, event, body, **kwargs):
            return query

    for threshold in (0.6, math.nextafter(0.6, 0), math.nextafter(0.6, 1), 1.0):
        cfg = {
            "embedding_top_k": 3,
            "embedding_score_threshold": threshold,
            "embedding_weight": 0.75,
        }
        v_live, s_live = await semantic.memory_semantic_scores(
            object(), "q", Vectors(), cfg
        )
        v_fb, s_fb = await fallback_mod.memory_semantic_scores(
            object(), "q", Vectors(), cfg
        )
        assert v_live is v_fb is query
        assert list(s_live.items()) == list(s_fb.items())
