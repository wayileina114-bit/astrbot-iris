"""Exercise archived and live facts through the real QQ input and vector owners."""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio

from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.memory_import import (
    MemoryDatabaseSnapshot,
    MemoryTableSnapshot,
    import_memory_snapshot,
    memory_snapshot_digest,
)
from astrbot.core.companion.vector_reads import CompanionVectorReads
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.provider import EmbeddingProvider, RerankProvider
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    _request_evidence_text,
    build_real_qq_runtime,
    seed_real_source,
)


class LocalVectors(EmbeddingProvider):
    def __init__(self):
        super().__init__({"id": "offline-vector", "type": "embedding"}, {})
        self.calls = []
        self.dimension = 3
        self.stall = False
        self.cancelled = False

    def get_model(self):
        return "offline-model"

    def get_dim(self):
        return self.dimension

    async def get_embedding(self, text):
        self.calls.append(text)
        if self.stall:
            try:
                await asyncio.sleep(90)
            finally:
                self.cancelled = True
        return [1.0] + [0.0] * (self.dimension - 1)

    async def get_embeddings(self, texts):
        return [await self.get_embedding(t) for t in texts]


class LocalRank(RerankProvider):
    def __init__(self):
        super().__init__({"id": "offline-rank", "type": "rerank"}, {})
        self.calls = []
        self.cancelled = False

    def get_model(self):
        return "rank"

    async def rerank(self, query, documents, top_n=None):
        self.calls.append((query, documents))
        try:
            await asyncio.sleep(90)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("Provider deadline missing")


@pytest_asyncio.fixture
async def retrieval_runtime(tmp_path, monkeypatch):
    db, sources, manager, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = manager.context
    ctx._db = db
    vector, rank = LocalVectors(), LocalRank()
    ctx.get_provider_by_id = {"offline-vector": vector, "offline-rank": rank}.get
    ctx.companion_configuration["memory"].update(
        {
            "retrieval": {
                "mode": "basic",
                "embedding_enabled": False,
                "embedding_provider_id": "offline-vector",
                "rerank_provider_id": "offline-rank",
            },
            "retrieval_advanced": {
                "embedding_timeout_ms": 160,
                "rerank_timeout_ms": 120,
            },
        }
    )
    ctx.companion_actions = HostActions(manager)
    ctx.companion_vectors = CompanionVectorReads(ctx)
    try:
        yield ctx, db, vector, rank
    finally:
        await ctx.companion_vectors.close()
        await ctx.companion_actions.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


async def _message(ctx, db, mid, query, *, domain=OWNER_DM, when=None, reply=None):
    event = _make_qq_event(ctx, domain, message_id=mid, sender_id=OWNER_ID, text=query)
    await seed_real_source(
        db,
        ctx.sources,
        event,
        mid,
        sender_id=OWNER_ID,
        text=query,
        occurred_at=when or time.time(),
        reply_to=reply,
    )
    return event


async def _project(ctx, event):
    req = ProviderRequest(prompt=event.get_message_str())
    await ctx.companion_hooks.prepare(event, req)
    return _request_evidence_text(req)


async def _archive(db, identity, created, rows):
    cols = (
        "id",
        "session_id",
        "bot_id",
        "scope",
        "memory_type",
        "content",
        "evidence",
        "created_at",
        "review_status",
    )
    data = tuple(
        (
            key,
            "default:FriendMessage:200",
            SELF_ID,
            "private",
            "observation",
            body,
            "日记摘录，仅旧库证据",
            created,
            review,
        )
        for key, body, review in rows
    )
    table = MemoryTableSnapshot(
        "memories", "CREATE TABLE memories (" + ",".join(cols) + ")", cols, data
    )
    snapshot = MemoryDatabaseSnapshot((table,), memory_snapshot_digest((table,)))
    return await import_memory_snapshot(
        db, snapshot, [("default:FriendMessage:200", PERSONA)], source_identity=identity
    )


@pytest.mark.asyncio
async def test_legacy_import_quarantine_and_rebuild_into_qq(retrieval_runtime):
    """#23/24. Archive twice, rebuild and compare original day/current day and group."""
    ctx, db, _, _ = retrieval_runtime
    previous = datetime.now(timezone(timedelta(hours=8))) - timedelta(days=95)
    stamp = previous.replace(hour=12, minute=10).isoformat()
    day = stamp[:10]
    old = await _archive(
        db, "kept", stamp, [("m1", "那天在北溪站找望远镜 LEGACY_COPPER", "approved")]
    )
    blocked = await _archive(
        db,
        "denied",
        stamp,
        [("m2", "那天在北溪站找望远镜 LEGACY_DENIED", "quarantined")],
    )
    assert old["state"] == blocked["state"] == "committed"
    target = old["memories"]["m1"]
    assert target["domain"] == OWNER_DM
    query = f"{day} 在北溪站找望远镜是怎么回事？"
    event = await _message(ctx, db, "9201", query)
    rebuilt = await ctx.companion_vectors.indexer.rebuild_scope(event)
    assert rebuilt["state"] == "rebuilt", rebuilt
    found = await ctx.companion.recall(event, query, for_injection=True)
    assert len(found) == 1, found
    row = found[0]
    assert row["memory_id"] == target["memory_id"] and row["recorded_on"] == day
    assert not row["source_refs"]
    assert row["provenance"]["original_source_verified"] is False
    text = await _project(ctx, event)
    assert "LEGACY_COPPER" in text and "LEGACY_DENIED" not in text
    assert day in text
    for mid, question, domain in (
        ("9202", "今天在北溪站找望远镜是怎么回事？", OWNER_DM),
        ("9203", query, GROUP_WIN),
    ):
        other = await _message(ctx, db, mid, question, domain=domain)
        view = await _project(ctx, other)
        assert "LEGACY_COPPER" not in view and "LEGACY_DENIED" not in view


async def _indexed(ctx, db, ev):
    stamp = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=7)).isoformat()
    old = await _archive(
        db, "known", stamp, [("vec", "山野大桥附近有间木屋 VECTOR_BRIDGE", "approved")]
    )
    key = old["memories"]["vec"]["memory_id"]
    ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
    idx = ctx.companion_vectors.indexer
    receipt = await idx.index(ev, [key])
    assert receipt == [{"state": "complete"}]
    rows = await idx.available(ev)
    assert [r["memory_id"] for r in rows] == [key]
    assert len(rows[0]["values"]) == 3
    return idx


@pytest.mark.asyncio
async def test_live_dimension_fingerprint_fallback(retrieval_runtime):
    """#25. Warm real vector cache, mutate one route field, read again through QQ."""
    ctx, db, embed, _ = retrieval_runtime
    ev = await _message(ctx, db, "9300", "山野大桥附近有间木屋吗？")
    idx = await _indexed(ctx, db, ev)
    embed.dimension = 4
    assert not await idx.available(ev)
    assert "VECTOR_BRIDGE" in await _project(ctx, ev)
    embed.dimension = 3
    assert await idx.available(ev)
    embed.provider_config["route"] = "different"
    ev = await _message(ctx, db, "9301", "山野大桥附近有间木屋吗？")
    assert not await idx.available(ev)
    assert "VECTOR_BRIDGE" in await _project(ctx, ev)


@pytest.mark.asyncio
async def test_quote_under_numeric_failure(retrieval_runtime):
    """#30. A busy candidate pool, interrupted embedding and failed ranking."""
    ctx, db, embed, rank = retrieval_runtime
    stamp = datetime.now(timezone.utc).isoformat()
    pool = await _archive(
        db,
        "crowd",
        stamp,
        [(str(i), f"山野大桥附近有间木屋 火车站 {i}", "approved") for i in range(96)],
    )
    assert len(pool["memories"]) == 96
    src = await _message(ctx, db, "9410", "山野大桥附近的火车站 QUOTE_BRASS")
    prepared = await ctx.companion.prepare(src)
    rev = prepared.sources[0].revision
    await ctx.companion.remember(
        src,
        prepared,
        [
            {
                "key": "train",
                "content": "山野大桥附近的火车站 QUOTE_BRASS",
                "source_ids": ["9410"],
                "type": "event",
            }
        ],
    )
    ev = await _message(
        ctx, db, "9411", "山野大桥附近的火车站还记得吗？", reply=["9410"]
    )
    await _indexed(ctx, db, ev)
    ctx.companion_configuration["memory"]["retrieval"]["mode"] = "rerank"
    embed.stall = True
    req = ProviderRequest(
        prompt=ev.get_message_str(),
        conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
        context_source_ids=(("9410", rev),),
    )
    await asyncio.wait_for(ctx.companion_hooks.prepare(ev, req), timeout=4)
    view = _request_evidence_text(req)
    assert embed.cancelled, embed.calls
    assert rank.calls and len(rank.calls[0][1]) > 4, rank.calls
    assert rank.cancelled
    assert "QUOTE_BRASS" in view, view
    assert (
        ev.get_extra("_companion_reference_resolution")["resolved_target"]["source_id"]
        == "9410"
    )


@pytest.mark.asyncio
async def test_multiple_summaries_two_independent_origins(retrieval_runtime):
    """#93. Distinct writes against one message must not create five witnesses."""
    ctx, db, _, _ = retrieval_runtime
    body = "北沙滩我带了两块曲奇 ORIGIN_COOKIES"
    for mid, age, n in (("9511", 86400 * 2, 5), ("9512", 120, 1)):
        src = await _message(
            ctx, db, mid, f"北沙滩我带了两块曲奇 RAW_{mid}", when=time.time() - age
        )
        receipts = await ctx.companion.remember(
            src,
            await ctx.companion.prepare(src),
            [
                {
                    "key": f"cookies{mid}-{i}",
                    "content": body,
                    "type": "event" if i % 2 else "observation",
                    "source_ids": [mid],
                }
                for i in range(n)
            ],
        )
        assert len(receipts) == n
    query = "北沙滩我带了两块曲奇吗？"
    ask = await _message(ctx, db, "9599", query)
    rows = await ctx.companion.recall(ask, query, limit=10)
    assert len(rows) == 6, rows
    ctx.companion_configuration["memory"]["retrieval"]["embedding_enabled"] = True
    idx = ctx.companion_vectors.indexer
    keys = {row["memory_id"] for row in rows}
    for key in keys:
        assert await idx.index(ask, [key]) == [{"state": "complete"}]
    cached = {r["memory_id"]: r["values"] for r in await idx.available(ask)}
    assert set(cached) == keys
    for i in range(10):
        ev = await _message(ctx, db, str(9600 + i), query)
        fresh = await idx.available(ev)
        assert {r["memory_id"] for r in fresh} == keys
        assert all(r["values"] is cached[r["memory_id"]] for r in fresh)
        found = await ctx.companion.recall(ev, query, for_injection=True)
        assert len(found) == 2, found
        assert {row["source_refs"][0]["message_id"] for row in found} == {
            "9511",
            "9512",
        }
        view = await _project(ctx, ev)
        assert view.count("ORIGIN_COOKIES") == 2, view
    await ctx.sources.record(
        SourceObservation(ctx.sources._scope(ask), "9511", "revoke")
    )
    remaining = await idx.available(ask)
    assert len(remaining) == 1
    assert remaining[0]["memory_id"] == next(
        r["memory_id"] for r in rows if r["source_refs"][0]["message_id"] == "9512"
    )
    view = await _project(ctx, await _message(ctx, db, "9690", query))
    assert view.count("ORIGIN_COOKIES") == 1 and "RAW_9511" not in view, view


@pytest.mark.asyncio
async def test_separate_facts_sharing_one_source_survive(retrieval_runtime):
    ctx, db, _, _ = retrieval_runtime
    ev = await _message(ctx, db, "9521", "在白塔公园里捡到了松果和板栗")
    await ctx.companion.remember(
        ev,
        await ctx.companion.prepare(ev),
        [
            {
                "key": f"park-{i}",
                "content": f"白塔公园里有{fact}",
                "source_ids": ["9521"],
            }
            for i, fact in enumerate(("松果", "板栗", "松果"))
        ],
    )
    ask = await _message(ctx, db, "9522", "白塔公园里有什么？")
    trace = []
    facts = await ctx.companion.memory.recall(
        ask, ask.get_message_str(), for_injection=True, trace_out=trace
    )
    assert len(facts) == 2 and {r["content"] for r in facts} == {
        "白塔公园里有松果",
        "白塔公园里有板栗",
    }
    assert sum(t.get("drop_reason") == "same_source_fact" for t in trace) == 1, trace
    view = await _project(ctx, ask)
    assert (
        view.count("白塔公园里有松果") == 1 and view.count("白塔公园里有板栗") == 1
    ), view


@pytest.mark.asyncio
async def test_one_chat_reflection_diary_rem_and_second_day(tmp_path, monkeypatch):
    """#26. Follow one trigger through diary, reflection, REM and the QQ prompt."""
    from unittest.mock import AsyncMock

    from astrbot.core.companion.reflections import record_reflection
    from tests.iris_stage2.test_live_autonomy_recovery import owner_runtime, seed_owner

    async with owner_runtime(tmp_path, monkeypatch) as (scheduler, wire, clock, store):
        ctx = scheduler.context
        clock[0] = time.time() - 4
        await seed_owner(scheduler, clock[0])
        mgr = ctx.companion
        db = mgr.database
        body = "在桔梗湾练习折纸船"
        day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        ids = set()
        for mid, age in (("9710", 86400), ("9711", 3)):
            ev = await _message(ctx, db, mid, body, when=time.time() - age)
            prepared = await mgr.prepare(ev)
            receipt = await mgr.remember(
                ev,
                prepared,
                [
                    {
                        "key": mid,
                        "type": "event",
                        "content": body + " EXT_BOAT",
                        "source_ids": [mid],
                    }
                ],
            )
            ids.add(receipt[0]["memory_id"])
            if mid == "9711":
                shared_memory_id = receipt[0]["memory_id"]
                assert (
                    await record_reflection(
                        mgr, ev, prepared, "又想起桔梗湾的小纸船 REFLECT_BOAT"
                    )
                )["state"] == "committed"
                await mgr.write_diary(
                    ev,
                    prepared,
                    [
                        {
                            "key": "ship",
                            "operation": "write",
                            "day": day,
                            "content": body + " DIARY_BOAT",
                            "source_ids": [mid],
                        }
                    ],
                )
        ref = await mgr.read_reflections(ev, query="REFLECT_BOAT")
        dialogue = await mgr.read_reflections(
            ev, for_dialogue=True, include_total=False
        )
        assert dialogue["source_refs"] == ref["source_refs"]
        diary = await mgr.browse_diaries(ev, query="DIARY_BOAT", include_archived=False)
        assert ref["total"] == diary["total"] == 1
        assert ref["source_refs"] == diary["source_refs"]
        assert [r["message_id"] for r in ref["source_refs"]] == ["9711"]
        soul = ctx.companion_soul
        soul.context = ctx
        dream = {
            "title": "桔梗湾的飞船",
            "narrative": "我在桔梗湾把一张纸折成了一条小船，风把它吹到了云上，变成了一片紫色的小岛。我们一起坐着小船从月亮背后绕了一圈，海鸥在天边追着星星。",
            "atmosphere_tags": ["桔梗湾", "折纸"],
        }
        provider = SimpleNamespace(text_chat=AsyncMock(return_value=dream))
        ctx.get_using_provider_async = AsyncMock(return_value=provider)
        clock[0] = time.time()
        result = await soul.dream_now(
            persona_id=PERSONA, domain=OWNER_DM, now_ts=clock[0]
        )
        assert result and result["is_dream"] and result["reality_level"] == "dream", (
            result
        )
        assert result["source_memory_ids"] and ids.intersection(
            result["source_memory_ids"]
        ), result
        assert shared_memory_id in result["source_memory_ids"], result
        await _project(ctx, await _message(ctx, db, "9712", "回来了"))
        await asyncio.gather(*tuple(ctx.companion_hooks.owner_living_cache._tasks))
        ask = await _message(ctx, db, "9713", "我们真的在桔梗湾练习折纸船了吗？")
        facts = await mgr.recall(ask, ask.get_message_str(), for_injection=True)
        assert {r["memory_id"] for r in facts if "EXT_BOAT" in r["content"]} == ids
        assert {
            r["source_refs"][0]["message_id"]
            for r in facts
            if "EXT_BOAT" in r["content"]
        } == {"9710", "9711"}
        view = await _project(ctx, ask)
        assert view.count("EXT_BOAT") == 2, view
        assert "日记" in view and "DIARY_BOAT" in view
        assert "我当时的感受" in view and "REFLECT_BOAT" in view
        assert not any(
            "DIARY_BOAT" in row["content"]
            or "REFLECT_BOAT" in row["content"]
            or "紫色的小岛" in row["content"]
            for row in facts
        )
        rem = [
            line
            for line in view.splitlines()
            if "桔梗湾的飞船" in line or "紫色的小岛" in line
        ]
        assert rem and all("梦" in line for line in rem), view
        assert not wire.sends


@pytest.mark.asyncio
async def test_paraphrased_same_origin_lineage_dedupe_and_controls(
    retrieval_runtime, monkeypatch
):
    """#26/#93: Paraphrased same-source slot/lineage summaries collapse to 1 witness;
    distinct facts from 1 source and 3 real multi-date interactions all survive;
    disconnecting _injection_origin proves lineage dedupe is actively enforced."""
    import json

    from sqlalchemy import select

    from astrbot.core.companion import memory as memory_mod
    from astrbot.core.db.po import CompanionRevision

    ctx, db, _, _ = retrieval_runtime
    now = time.time()

    # (a1) Same logical slot ("beach_cookies") paraphrased across two passes from the EXACT
    # same source message "9811", plus 1 independent interaction on another day ("9813").
    src_day1 = await _message(
        ctx, db, "9811", "北沙滩我带了两块黄油曲奇 RAW_9811", when=now - 86400 * 3
    )
    r1 = await ctx.companion.remember(
        src_day1,
        await ctx.companion.prepare(src_day1),
        [
            {
                "key": "beach_cookies",
                "type": "event",
                "content": "北沙滩带了两块黄油曲奇 PARA_SLOT_A",
                "source_ids": ["9811"],
            }
        ],
    )
    assert len(r1) == 1
    # Second pass from a later turn writes a paraphrased summary for the SAME slot & source "9811".
    pass2 = await _message(ctx, db, "9812", "整理一下北沙滩记录", when=now - 86400 * 2)
    r2 = await ctx.companion.remember(
        pass2,
        await ctx.companion.prepare(pass2, source_ids=("9811",)),
        [
            {
                "key": "beach_cookies",
                "type": "observation",
                "content": "那天去北沙滩时准备了两块手工曲奇饼干 PARA_SLOT_B",
                "source_ids": ["9811"],
            }
        ],
    )
    assert len(r2) == 1 and r2[0]["memory_id"] != r1[0]["memory_id"]
    # Independent interaction on another day ("9813").
    src_day2 = await _message(
        ctx, db, "9813", "今天又去北沙滩带曲奇 RAW_9813", when=now - 300
    )
    r3 = await ctx.companion.remember(
        src_day2,
        await ctx.companion.prepare(src_day2),
        [
            {
                "key": "beach_cookies",
                "type": "event",
                "content": "北沙滩又带了两块曲奇 PARA_DAY2",
                "source_ids": ["9813"],
            }
        ],
    )
    assert len(r3) == 1

    query_slot = "北沙滩曲奇记得几次？"
    ask_slot = await _message(ctx, db, "9814", query_slot)
    # Inspection keeps all 3 stored rows; injection collapses same-origin paraphrases -> 2 evidences.
    all_rows = await ctx.companion.recall(ask_slot, query_slot, limit=10)
    assert len(all_rows) == 3, all_rows
    trace_slot = []
    injected_slot = await ctx.companion.memory.recall(
        ask_slot, query_slot, for_injection=True, trace_out=trace_slot
    )
    assert len(injected_slot) == 2, injected_slot
    assert {row["source_refs"][0]["message_id"] for row in injected_slot} == {
        "9811",
        "9813",
    }
    assert sum(t.get("drop_reason") == "same_source_fact" for t in trace_slot) == 1

    # (d) Disconnect-and-fail negative control: disabling _injection_origin MUST return 3 rows!
    orig_origin = memory_mod._injection_origin
    monkeypatch.setattr(memory_mod, "_injection_origin", lambda *a, **kw: None)
    unfiltered_slot = await ctx.companion.memory.recall(
        ask_slot, query_slot, for_injection=True
    )
    assert len(unfiltered_slot) == 3, unfiltered_slot
    monkeypatch.setattr(memory_mod, "_injection_origin", orig_origin)
    restored_slot = await ctx.companion.memory.recall(
        ask_slot, query_slot, for_injection=True
    )
    assert len(restored_slot) == 2, restored_slot

    # (a2) Explicit _derivation.memory lineage collapse with DIFFERENT keys & paraphrased wording.
    src_harbor1 = await _message(
        ctx, db, "9821", "海港栈桥看到白鹭 RAW_9821", when=now - 86400 * 4
    )
    base_receipt = await ctx.companion.remember(
        src_harbor1,
        await ctx.companion.prepare(src_harbor1),
        [
            {
                "key": "harbor-base",
                "type": "event",
                "content": "海港栈桥偶遇白鹭 LINEAGE_BASE",
                "source_ids": ["9821"],
            },
            {
                "key": "harbor-reflection-summary",
                "type": "observation",
                "content": "总结回想海港栈桥白鹭飞过 LINEAGE_DERIVED",
                "source_ids": ["9821"],
            },
        ],
    )
    assert len(base_receipt) == 2
    base_id = base_receipt[0]["memory_id"]
    derived_id = base_receipt[1]["memory_id"]
    # Attach explicit _derivation.memory pointer from derived summary back to base fact.
    async with db.get_db() as session:
        rev_row = (
            await session.scalars(
                select(CompanionRevision).where(
                    CompanionRevision.entry_id == derived_id,
                    CompanionRevision.kind == "memory",
                )
            )
        ).one()
        payload = json.loads(rev_row.payload)
        payload["_derivation"] = {
            "memory": [{"kind": "memory", "id": base_id, "revision": 1}],
            "external": [],
            "native": [],
        }
        rev_row.payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        await session.commit()
    src_harbor2 = await _message(
        ctx, db, "9822", "海港栈桥再次看到白鹭 RAW_9822", when=now - 600
    )
    await ctx.companion.remember(
        src_harbor2,
        await ctx.companion.prepare(src_harbor2),
        [
            {
                "key": "harbor-day2",
                "type": "event",
                "content": "海港栈桥第二天又见白鹭 LINEAGE_DAY2",
                "source_ids": ["9822"],
            }
        ],
    )
    ask_harbor = await _message(ctx, db, "9823", "海港栈桥的白鹭看过几次？")
    trace_harbor = []
    injected_harbor = await ctx.companion.memory.recall(
        ask_harbor, ask_harbor.get_message_str(), for_injection=True, trace_out=trace_harbor
    )
    assert len(injected_harbor) == 2, injected_harbor
    assert {row["source_refs"][0]["message_id"] for row in injected_harbor} == {
        "9821",
        "9822",
    }
    assert sum(t.get("drop_reason") == "same_source_fact" for t in trace_harbor) == 1

    # (b) Distinct independent facts sharing one source still BOTH survive.
    src_park = await _message(ctx, db, "9825", "在青松坡捡到了松果和板栗")
    await ctx.companion.remember(
        src_park,
        await ctx.companion.prepare(src_park),
        [
            {
                "key": "slope-pinecone",
                "content": "青松坡捡到了松果",
                "source_ids": ["9825"],
            },
            {
                "key": "slope-chestnut",
                "content": "青松坡捡到了板栗",
                "source_ids": ["9825"],
            },
        ],
    )
    ask_park = await _message(ctx, db, "9826", "青松坡捡到了什么？")
    park_rows = await ctx.companion.memory.recall(
        ask_park, ask_park.get_message_str(), for_injection=True
    )
    assert {row["content"] for row in park_rows} == {
        "青松坡捡到了松果",
        "青松坡捡到了板栗",
    }

    # (c) 3 real interactions (2 identical wording on different dates + 1 different) keep all 3.
    for mid, age, key_name, content in (
        ("9831", 86400 * 5, "cocoa", "灯塔下喝了热可可 COCOA_REAL"),
        ("9832", 86400 * 2, "cocoa", "灯塔下喝了热可可 COCOA_REAL"),
        ("9833", 180, "cocoa", "灯塔下买了热可可和司康 COCOA_SCONE"),
    ):
        ev_cocoa = await _message(ctx, db, mid, content, when=now - age)
        await ctx.companion.remember(
            ev_cocoa,
            await ctx.companion.prepare(ev_cocoa),
            [
                {
                    "key": key_name,
                    "type": "event",
                    "content": content,
                    "source_ids": [mid],
                }
            ],
        )
    ask_cocoa = await _message(ctx, db, "9834", "灯塔下喝热可可有几次？")
    cocoa_rows = await ctx.companion.memory.recall(
        ask_cocoa, ask_cocoa.get_message_str(), for_injection=True
    )
    assert len(cocoa_rows) == 3, cocoa_rows
    assert {row["source_refs"][0]["message_id"] for row in cocoa_rows} == {
        "9831",
        "9832",
        "9833",
    }
