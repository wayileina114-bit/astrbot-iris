"""Regression & adversarial tests for call-scoped source-graph memoization and iterative DAG verification."""

from __future__ import annotations

import hashlib
import json

import pytest
from sqlalchemy import text

from astrbot.core.agent.message import SourceReference
from astrbot.core.companion.memory_references import NAMESPACE as MEM_NAMESPACE
from astrbot.core.source_manager import SourceObservation
from astrbot.core.utils.turn_timing import TURN_TIMING_EVENT_EXTRA_KEY, TurnTiming
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
)


async def _put_native(sources, scope, sid, text_body, *, sender_id=OWNER_ID, parents=(), ext_deps=(), withdrawal_refs=None):
    payload = {
        "source_kind": "platform_message",
        "sender_id": sender_id,
        "text": text_body,
        "assets": [],
        "origin_sources": [{"message_id": p, "revision": r} for p, r in parents],
        "external_dependencies": list(ext_deps),
    }
    if withdrawal_refs is not None:
        payload["withdrawal_refs"] = withdrawal_refs
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    rev = hashlib.sha256(content.encode()).hexdigest()
    await sources.record(
        SourceObservation(
            scope=scope,
            source_id=sid,
            operation="record",
            revision=rev,
            content=content,
        )
    )
    return rev


@pytest.mark.asyncio
async def test_nested_policy_in_session_inherits_call_memo_and_avoids_quadratic_explosion(
    tmp_path, monkeypatch
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="m0", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)
        domain = comp.domain(ev)

        # Build a 60-node native chain where each node cites up to 10 prior ancestors.
        node_count = 60
        max_fanin = 10
        revs: dict[str, str] = {}
        total_distinct_edges = 0
        for i in range(node_count):
            nid = f"n_{i:03d}"
            start = max(0, i - max_fanin)
            parents = [(f"n_{j:03d}", revs[f"n_{j:03d}"]) for j in range(start, i)]
            total_distinct_edges += len(parents)
            revs[nid] = await _put_native(
                sources, scope, nid, f"msg {i}", parents=parents
            )

        # Seed 30 memories with derivations along the chain, wrapped as external companion_memory pointers.
        ext_refs = []
        async with db.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            for k in range(30):
                nid = f"n_{20 + k:03d}"
                nrev = revs[nid]
                mid = f"mem_dag_{k:02d}"
                srefs = json.dumps([{"message_id": nid, "revision": nrev}])
                mem_payload = json.dumps(
                    {
                        "content": f"derived {k}",
                        "_derivation": {
                            "memory": (
                                [{"kind": "memory", "id": f"mem_dag_{k - 1:02d}", "revision": 1}]
                                if k > 0
                                else []
                            ),
                            "external": [],
                            "native": [{"message_id": nid, "revision": nrev}],
                        },
                    },
                    ensure_ascii=False,
                )
                await session.execute(
                    text(
                        "INSERT INTO companion_heads (domain, kind, entry_id, revision, allowed) "
                        "VALUES (:d, 'memory', :id, 1, 1)"
                    ),
                    {"d": domain, "id": mid},
                )
                await session.execute(
                    text(
                        "INSERT INTO companion_revisions "
                        "(domain, kind, entry_id, revision, payload, source_refs, created_at) "
                        "VALUES (:d, 'memory', :id, 1, :p, :s, 1.0)"
                    ),
                    {"d": domain, "id": mid, "p": mem_payload, "s": srefs},
                )
            await session.commit()

        for k in range(30):
            nid = f"n_{20 + k:03d}"
            nrev = revs[nid]
            mid = f"mem_dag_{k:02d}"
            sid = f"ext_mem_{k:02d}"
            receipt = await sources.observe_external_source(
                ev,
                MEM_NAMESPACE,
                sid,
                {
                    "source_kind": "memory_interpretation",
                    "memory_domain": domain,
                    "memory_kind": "memory",
                    "memory_refs": [{"memory_id": mid, "revision": 1}],
                },
                grant_source=(nid, nrev),
            )
            ext_refs.append(
                SourceReference(
                    scope=scope,
                    persona_id=PERSONA,
                    namespace=MEM_NAMESPACE,
                    source_id=sid,
                    revision=receipt["revision"],
                )
            )

        timing = TurnTiming(turn_id="dag-inherit")
        ev.set_extra(TURN_TIMING_EVENT_EXTRA_KEY, timing)
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            results = await sources.external_revision_access_in_session(
                session, ev, ext_refs
            )

        assert all(results.get(ref) is True for ref in ext_refs)
        sg = timing.summary()["source_graph"]
        assert sg is not None
        # Nested memory_references.in_session + authority._interpretation_dependencies_available
        # MUST share the single active call_memo instead of spawning 60+ transactions.
        assert sg["transactions"] == 1
        # Each native edge is traversed at most once inside the shared memo.
        assert sg["ref_occurrences"] <= total_distinct_edges * 2
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_withdrawal_between_calls_not_leaked_by_contextvar_memo(
    tmp_path, monkeypatch
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="w0", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)

        class NestedWithdrawalPolicy:
            visible = True

            def __call__(self, event, source, grant):
                return True

            async def in_session(self, session, event, source, grant):
                # Deliberately call read_many_in_session WITHOUT _call_memo to exercise ContextVar inheritance.
                origin = (grant["origin_id"], grant["origin_revision"])
                checked = await sources.read_many_in_session(
                    session, event, [origin], states_only=True
                )
                return checked[origin].get("state") == "available"

            async def delivery_still_visible(self, session, event, items):
                return self.visible

        policy = NestedWithdrawalPolicy()
        sources.external_source_policies["nested_w"] = policy

        w_seed_rev = await _put_native(
            sources, scope, "w_seed", "seed",
        )
        receipt = await sources.observe_external_source(
            ev,
            "nested_w",
            "ext_w_0",
            {"label": "w0"},
            grant_source=("w_seed", w_seed_rev),
        )
        w_parent_obs = sources.freeze_delivery(
            scope,
            "w_parent",
            [{"type": "text", "data": {"text": "withdrawn target"}}],
            persona_id=PERSONA,
            origin_refs=[{"message_id": "w_seed", "revision": w_seed_rev}],
            withdrawal_refs=[
                {
                    "namespace": "nested_w",
                    "source_id": "ext_w_0",
                    "revision": receipt["revision"],
                }
            ],
        )
        await sources.record(w_parent_obs)
        w_parent_rev = w_parent_obs.revision
        top_receipt = await sources.observe_external_source(
            ev,
            "nested_w",
            "ext_w_top",
            {"label": "top"},
            grant_source=("w_parent", w_parent_rev),
        )
        ext_top = SourceReference(
            scope=scope,
            persona_id=PERSONA,
            namespace="nested_w",
            source_id="ext_w_top",
            revision=top_receipt["revision"],
        )

        timing = TurnTiming(turn_id="dag-withdraw")
        ev.set_extra(TURN_TIMING_EVENT_EXTRA_KEY, timing)
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            r1 = await sources.external_revision_access_in_session(
                session, ev, [ext_top]
            )
            assert r1[ext_top] is True

            policy.visible = False
            r2 = await sources.external_revision_access_in_session(
                session, ev, [ext_top]
            )
            assert not r2.get(ext_top, False)

            policy.visible = True
            r3 = await sources.external_revision_access_in_session(
                session, ev, [ext_top]
            )
            assert r3[ext_top] is True

        sg = timing.summary()["source_graph"]
        assert sg is not None
        assert sg["transactions"] == 3
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["BA", "AB"])
async def test_native_external_native_cycle_rejected_even_after_sibling_cached(
    tmp_path, monkeypatch, order
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="c0", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)

        class AllowPolicy:
            def __call__(self, event, source, grant):
                return True

        sources.external_source_policies["cyc_ns"] = AllowPolicy()

        # Precompute ext_1 revision deterministically so native_A can depend on it.
        ext_payload = json.dumps({"cycle": True}, ensure_ascii=False, sort_keys=True)
        ext_rev = hashlib.sha256(ext_payload.encode()).hexdigest()
        ext_dep = {"namespace": "cyc_ns", "source_id": "ext_1", "revision": ext_rev}

        rev_a = await _put_native(sources, scope, "native_A", "A", ext_deps=[ext_dep])
        rev_b = await _put_native(
            sources, scope, "native_B", "B", parents=[("native_A", rev_a)]
        )
        rev_ok = await _put_native(sources, scope, "native_ok", "OK")

        # Complete the cycle directly in SQL: ext_1 is granted by native_B (whose parent is native_A).
        async with db.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            await session.execute(
                text(
                    "INSERT INTO external_source_heads "
                    "(scope, namespace, source_id, revision, allowed, fetch_generation) "
                    "VALUES (:s, 'cyc_ns', 'ext_1', :r, 1, 0)"
                ),
                {"s": scope, "r": ext_rev},
            )
            await session.execute(
                text(
                    "INSERT INTO external_source_revisions "
                    "(scope, namespace, source_id, revision, payload) "
                    "VALUES (:s, 'cyc_ns', 'ext_1', :r, :p)"
                ),
                {"s": scope, "r": ext_rev, "p": ext_payload},
            )
            await session.execute(
                text(
                    "INSERT INTO external_source_grants "
                    "(scope, namespace, source_id, persona_id, origin_id, origin_revision, granted_by, source_revision) "
                    "VALUES (:s, 'cyc_ns', 'ext_1', :per, 'native_B', :brev, :owner, :r)"
                ),
                {"s": scope, "per": PERSONA, "brev": rev_b, "owner": OWNER_ID, "r": ext_rev},
            )
            await session.commit()

        ref_a = ("native_A", rev_a)
        ref_b = ("native_B", rev_b)
        ref_ok = ("native_ok", rev_ok)
        batch = [ref_b, ref_a, ref_ok] if order == "BA" else [ref_a, ref_b, ref_ok]

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            results = await sources.read_many_in_session(
                session, ev, batch, states_only=True
            )

        assert results[ref_a]["state"] != "available"
        assert results[ref_b]["state"] != "available"
        assert results[ref_ok]["state"] == "available"
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_deep_native_parent_chain_1200_nodes_no_recursion_error(
    tmp_path, monkeypatch
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="d0", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)

        depth = 1200
        prev_ref = None
        async with db.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            for i in range(depth):
                sid = f"deep_{i:04d}"
                payload = {
                    "source_kind": "platform_message",
                    "sender_id": OWNER_ID,
                    "text": f"d{i}",
                    "assets": [],
                    "origin_sources": (
                        [{"message_id": prev_ref[0], "revision": prev_ref[1]}]
                        if prev_ref
                        else []
                    ),
                    "external_dependencies": [],
                }
                content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                rev = hashlib.sha256(content.encode()).hexdigest()
                await session.execute(
                    text(
                        "INSERT INTO source_heads (scope, source_id, revision, allowed, conflicted) "
                        "VALUES (:s, :id, :r, 1, 0)"
                    ),
                    {"s": scope, "id": sid, "r": rev},
                )
                await session.execute(
                    text(
                        "INSERT INTO source_revisions (scope, source_id, revision, content) "
                        "VALUES (:s, :id, :r, :c)"
                    ),
                    {"s": scope, "id": sid, "r": rev, "c": content},
                )
                prev_ref = (sid, rev)
            await session.commit()

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            results = await sources.read_many_in_session(
                session, ev, [prev_ref], states_only=True
            )

        assert results[prev_ref]["state"] == "available"
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()
