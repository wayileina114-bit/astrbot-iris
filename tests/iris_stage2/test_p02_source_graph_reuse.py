"""Isolated regression & equivalence tests for P02 source-graph and desk read reuse."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from urllib.parse import unquote

import pytest
from sqlalchemy import text

from astrbot.core.companion.desk_sources import DeskSources
from astrbot.core.companion.life import shared_chat_scenes
from astrbot.core.source_manager import SourceManager, SourceObservation
from astrbot.core.utils.turn_timing import (
    TURN_TIMING_EVENT_EXTRA_KEY,
    TurnTiming,
)
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


def _reference_visibility(
    nodes: dict[str, dict],
    ext_visible: dict[tuple[str, str], bool],
    delivery_visible: dict[str, bool],
    root_id: str,
    expected_rev: str | None,
) -> tuple[bool, set[str]]:
    """Independent reference traversal checking every edge, revision, and cycle."""
    root = nodes.get(root_id)
    if (
        root is None
        or not root["allowed"]
        or root["conflicted"]
        or (expected_rev is not None and root["revision"] != expected_rev)
    ):
        return False, set()

    reachable: set[str] = set()
    # 0=unvisited, 1=visiting, 2=verified ok
    color: dict[str, int] = {}

    def walk(nid: str, rev: str) -> bool:
        state = color.get(nid, 0)
        if state == 1:
            return False
        node = nodes.get(nid)
        if (
            node is None
            or not node["allowed"]
            or node["conflicted"]
            or node["revision"] != rev
        ):
            return False
        if state == 2:
            return True
        color[nid] = 1
        reachable.add(nid)
        if node.get("has_withdrawal") and not delivery_visible.get(nid, False):
            return False
        for dep in node.get("ext_deps", ()):
            if not ext_visible.get((dep["namespace"], dep["source_id"]), False):
                return False
        for parent_id, parent_rev in node.get("parents", ()):
            if not walk(parent_id, parent_rev):
                return False
        color[nid] = 2
        return True

    ok = walk(root_id, root["revision"])
    return ok, (reachable if ok else set())


async def _seed_graph(
    db,
    sources: SourceManager,
    ev,
    scope: str,
    *,
    node_count: int,
    parent_target: int,
    ext_dep_occurrences: int,
    ext_note_count: int,
    include_withdrawal: bool = True,
):
    """Build a deterministic DAG matching exact node/edge/ext-dep counts."""
    origin_id = "orig_0"
    origin_rev = await seed_real_source(
        db, sources, ev, origin_id, sender_id=OWNER_ID, text="owner seed"
    )
    ext_refs = []
    for i in range(ext_note_count):
        sid = f"desk_note_{i}"
        receipt = await sources.observe_external_source(
            ev,
            "desk_synth",
            sid,
            {"note": i, "origin": origin_id},
            grant_source=(origin_id, origin_rev),
        )
        ext_refs.append(
            {
                "namespace": "desk_synth",
                "source_id": sid,
                "revision": receipt["revision"],
            }
        )

    # First node is the root layer base (index 0 .. node_count-1).
    # We reserve 2 roots at the top: node_count-2 and node_count-1.
    assert node_count >= 4
    revs: dict[str, str] = {}
    meta: dict[str, dict] = {}
    edges_added = 0
    ext_added = 0

    for idx in range(node_count):
        nid = f"g_{idx:03d}"
        parents: list[tuple[str, str]] = []
        if idx > 0:
            # Chain edge keeps every node connected to the ancestor DAG.
            if idx < node_count - 2:
                pid = f"g_{idx - 1:03d}"
                parents.append((pid, revs[pid]))
                edges_added += 1
                # Extra fan-in edges to hit exact parent_target.
                remaining_nodes = max(1, (node_count - 2) - idx)
                want_extra = max(
                    0,
                    min(
                        idx - 1,
                        (parent_target - edges_added) - remaining_nodes - 2,
                    ),
                )
                for step in range(1, want_extra + 1):
                    p2 = f"g_{idx - 1 - step:03d}"
                    parents.append((p2, revs[p2]))
                    edges_added += 1
            else:
                # Both roots connect to the top shared internal nodes.
                pid = f"g_{node_count - 3:03d}"
                parents.append((pid, revs[pid]))
                edges_added += 1
                if idx == node_count - 1:
                    # Top up any remaining edges on the second root.
                    k = node_count - 4
                    while edges_added < parent_target and k >= 0:
                        pk = f"g_{k:03d}"
                        parents.append((pk, revs[pk]))
                        edges_added += 1
                        k -= 1
                elif node_count - 4 >= 0 and edges_added < parent_target - 1:
                    pk = f"g_{node_count - 4:03d}"
                    parents.append((pk, revs[pk]))
                    edges_added += 1

        node_ext: list[dict] = []
        if ext_added < ext_dep_occurrences and ext_refs:
            # Attach external dependencies cycling across the few distinct notes.
            node_ext.append(ext_refs[ext_added % len(ext_refs)])
            ext_added += 1

        withdrawal_refs = (
            [
                {
                    "namespace": "desk_synth",
                    "source_id": "desk_note_0",
                    "revision": ext_refs[0]["revision"],
                }
            ]
            if include_withdrawal and idx % 3 == 0 and ext_refs
            else None
        )

        # Build valid platform or protocol_accepted record via freeze_delivery / SourceObservation.
        if withdrawal_refs is not None:
            rec = sources.freeze_delivery(
                scope,
                nid,
                [{"type": "text", "data": {"text": f"node {nid}"}}],
                persona_id=PERSONA,
                origin_refs=[
                    {"message_id": pid, "revision": prev} for pid, prev in parents
                ],
                external_refs=node_ext,
                withdrawal_refs=withdrawal_refs,
            )
        else:
            payload = {
                "source_kind": "platform_message",
                "sender_id": OWNER_ID,
                "text": f"node {nid}",
                "assets": [],
                "origin_sources": [
                    {"message_id": pid, "revision": prev} for pid, prev in parents
                ],
                "external_dependencies": node_ext,
            }
            content = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            rev = hashlib.sha256(content.encode()).hexdigest()
            rec = SourceObservation(
                scope=scope,
                source_id=nid,
                operation="record",
                revision=rev,
                content=content,
            )
        await sources.record(rec)
        revs[nid] = rec.revision
        meta[nid] = {
            "revision": rec.revision,
            "allowed": True,
            "conflicted": False,
            "parents": parents,
            "ext_deps": node_ext,
            "has_withdrawal": withdrawal_refs is not None,
        }

    roots = [
        (f"g_{node_count - 2:03d}", revs[f"g_{node_count - 2:03d}"]),
        (f"g_{node_count - 1:03d}", revs[f"g_{node_count - 1:03d}"]),
    ]
    return roots, meta, ext_refs, edges_added, ext_added


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node_count", "parent_target", "ext_dep_occurrences", "ext_note_count"),
    [
        (6, 5, 2, 2),
        (117, 444, 82, 2),
    ],
)
async def test_deep_and_shallow_dag_reuse_and_equivalence(
    tmp_path,
    monkeypatch,
    node_count,
    parent_target,
    ext_dep_occurrences,
    ext_note_count,
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="900", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)
        timing = TurnTiming(turn_id="p02-dag")

        policy_calls = {"ext": 0, "delivery": 0}
        decode_calls = {"native": 0}

        class DeskPolicy:
            visible = True

            def __call__(self, event, source, grant):
                policy_calls["ext"] += 1
                return True

            async def delivery_still_visible(self, session, event, items):
                policy_calls["delivery"] += 1
                return self.visible

        policy = DeskPolicy()
        sources.external_source_policies["desk_synth"] = policy
        orig_decode = sources._decode_native_source

        def counted_decode(content, revision):
            decode_calls["native"] += 1
            return orig_decode(content, revision)

        monkeypatch.setattr(sources, "_decode_native_source", counted_decode)

        roots, meta, ext_refs, edges_added, ext_added = await _seed_graph(
            db,
            sources,
            ev,
            scope,
            node_count=node_count,
            parent_target=parent_target,
            ext_dep_occurrences=ext_dep_occurrences,
            ext_note_count=ext_note_count,
        )
        assert edges_added == parent_target
        assert ext_added == ext_dep_occurrences

        policy_calls["ext"] = 0
        policy_calls["delivery"] = 0
        decode_calls["native"] = 0
        ev.set_extra(TURN_TIMING_EVENT_EXTRA_KEY, timing)

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            results = await sources.read_many_in_session(session, ev, roots)
            epoch_after_first = session.info.get("_delivery_check_epoch", 0)

        # Independent reference traversal comparison.
        ext_vis = {
            ("desk_synth", f"desk_note_{i}"): True for i in range(ext_note_count)
        }
        del_vis = dict.fromkeys(meta, True)
        for rid, rev in roots:
            expected_ok, _ = _reference_visibility(meta, ext_vis, del_vis, rid, rev)
            assert (results[(rid, rev)].get("state") == "available") is expected_ok

        # Every node with withdrawal_refs is checked at most ONCE (no epoch storm).
        with_withdrawal = sum(1 for m in meta.values() if m["has_withdrawal"])
        assert policy_calls["delivery"] == with_withdrawal
        assert epoch_after_first == with_withdrawal
        # External policy evaluated once in _read_external_in_session and once
        # rechecked by _authority_current per distinct note (NOT 82 times!).
        assert policy_calls["ext"] == ext_note_count * 2
        # Native JSON decode runs at most once per unique node + origin.
        assert decode_calls["native"] <= node_count + 1

        # P08 aggregate source_graph counters populated and bounded.
        snap = timing.summary()
        sg = snap["source_graph"]
        assert sg is not None
        assert sg["transactions"] == 1
        assert sg["nodes"] >= node_count
        assert sg["ref_occurrences"] >= parent_target + ext_dep_occurrences
        assert sg["policy_calls"] == policy_calls["delivery"] + ext_note_count
        assert len(snap.get("counters", {})) <= 64

        # Withdrawal-during-read (between two calls in the SAME transaction) takes effect immediately.
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            r1 = await sources.read_many_in_session(session, ev, roots)
            assert all(r1[pair]["state"] == "available" for pair in roots)
            policy.visible = False
            r2 = await sources.read_many_in_session(session, ev, roots)
            assert all(r2[pair]["state"] != "available" for pair in roots)
            policy.visible = True
            r3 = await sources.read_many_in_session(session, ev, roots)
            assert all(r3[pair]["state"] == "available" for pair in roots)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_diamond_revisions_authors_revoked_cycle_and_sibling_isolation(
    tmp_path, monkeypatch
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="700", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)

        async def put_native(sid, text_body, sender_id, parents=(), ext_deps=()):
            payload = {
                "source_kind": "platform_message",
                "sender_id": sender_id,
                "text": text_body,
                "assets": [],
                "origin_sources": [
                    {"message_id": p, "revision": r} for p, r in parents
                ],
                "external_dependencies": list(ext_deps),
            }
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

        # Shared diamond ancestor & same text different author.
        anc_owner = await put_native("anc_owner", "same text", OWNER_ID)
        anc_other = await put_native("anc_other", "same text", "999999")
        left = await put_native(
            "left", "L", OWNER_ID, parents=[("anc_owner", anc_owner)]
        )
        right = await put_native(
            "right", "R", OWNER_ID, parents=[("anc_owner", anc_owner)]
        )
        good_root = await put_native(
            "good_root", "G", OWNER_ID, parents=[("left", left), ("right", right)]
        )
        author_root = await put_native(
            "author_root", "A", OWNER_ID, parents=[("anc_other", anc_other)]
        )

        # Same ID different revision -> stale rejected while current stays valid.
        rev_old = await put_native("ver_node", "v1", OWNER_ID)
        rev_new = await put_native("ver_node", "v2", OWNER_ID)

        # Revoked ancestor only poisons its own branch, NOT good_root sibling.
        bad_anc = await put_native("bad_anc", "bad", OWNER_ID)
        bad_root = await put_native(
            "bad_root", "B", OWNER_ID, parents=[("bad_anc", bad_anc)]
        )
        await sources.record(
            SourceObservation(scope=scope, source_id="bad_anc", operation="revoke")
        )

        # Cross-family cycle: cyc_native -> cyc_ext -> cyc_native.
        class AllowPolicy:
            def __call__(self, event, source, grant):
                return True

        sources.external_source_policies["cyc_ns"] = AllowPolicy()
        cyc_origin = await put_native("cyc_origin", "orig", OWNER_ID)
        cyc_ext_receipt = await sources.observe_external_source(
            ev, "cyc_ns", "cyc_ext", {"x": 1}, grant_source=("cyc_origin", cyc_origin)
        )
        cyc_dep = {
            "namespace": "cyc_ns",
            "source_id": "cyc_ext",
            "revision": cyc_ext_receipt["revision"],
        }
        cyc_native = await put_native("cyc_native", "C", OWNER_ID, ext_deps=[cyc_dep])

        # Re-read under active cycle visiting set to ensure cycle-tainted results are never reused.
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            res = await sources.read_many_in_session(
                session,
                ev,
                [
                    ("good_root", good_root),
                    ("good_root", "0" * 64),
                    ("author_root", author_root),
                    ("ver_node", rev_old),
                    ("ver_node", rev_new),
                    ("bad_root", bad_root),
                    ("cyc_native", cyc_native),
                ],
            )
            assert res[("good_root", good_root)]["state"] == "available"
            assert res[("good_root", "0" * 64)]["state"] == "stale"
            assert res[("author_root", author_root)]["state"] == "available"
            assert res[("ver_node", rev_old)]["state"] == "ambiguous"
            assert res[("ver_node", rev_new)]["state"] == "ambiguous"
            assert res[("bad_root", bad_root)]["state"] == "unavailable"
            assert res[("cyc_native", cyc_native)]["state"] == "available"

            # Direct ancestor in _visiting must reject cyc_native without poisoning normal read.
            cyc_check = await sources.read_many_in_session(
                session,
                ev,
                [("cyc_native", cyc_native)],
                _visiting=frozenset({("platform", "cyc_origin", cyc_origin)}),
            )
            assert cyc_check[("cyc_native", cyc_native)]["state"] == "unavailable"

            # Re-reading without cycle visiting still succeeds.
            after_cyc = await sources.read_many_in_session(
                session, ev, [("cyc_native", cyc_native), ("good_root", good_root)]
            )
            assert after_cyc[("cyc_native", cyc_native)]["state"] == "available"
            assert after_cyc[("good_root", good_root)]["state"] == "available"
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_two_process_revocation_invalidates_immediately(tmp_path, monkeypatch):
    """Two separate processes sharing one isolated SQLite DB observe revocation immediately."""
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="601", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)
        rev = await seed_real_source(
            db, sources, ev, "shared_msg", sender_id=OWNER_ID, text="hello cross proc"
        )

        # Locate the isolated sqlite file backing `db`.
        db_url = str(db.engine.url)
        assert db_url.startswith("sqlite")
        db_path = unquote(db_url.split("///", 1)[1])

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            res = await sources.read_many_in_session(session, ev, [("shared_msg", rev)])
            assert res[("shared_msg", rev)]["state"] == "available"

        # Separate OS process revokes the source in the same isolated SQLite file.
        script = (
            "import sqlite3, sys; "
            "con = sqlite3.connect(sys.argv[1]); "
            "con.execute('UPDATE source_heads SET allowed=0 WHERE scope=? AND source_id=?', (sys.argv[2], sys.argv[3])); "
            "con.commit(); con.close()"
        )
        proc = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-c",
                script,
                db_path,
                scope,
                "shared_msg",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.returncode == 0

        # New transaction in process 1 sees the revocation immediately.
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            res2 = await sources.read_many_in_session(
                session, ev, [("shared_msg", rev)]
            )
            assert res2[("shared_msg", rev)]["state"] == "revoked"
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_shared_chat_scenes_enables_validation_snapshot(tmp_path, monkeypatch):
    """shared_chat_scenes calls share_source_validation_rows on its own read-only BEGIN."""
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        called = []
        orig_share = sources.share_source_validation_rows

        def spy_share(session):
            called.append(session)
            return orig_share(session)

        monkeypatch.setattr(sources, "share_source_validation_rows", spy_share)
        from datetime import datetime, timezone

        import astrbot.core.companion.desk_sources as ds_mod
        import astrbot.core.companion.life as life_mod

        monkeypatch.setattr(life_mod, "resolve_soul_persona_id", lambda _ctx: PERSONA)
        monkeypatch.setattr(ds_mod, "unique_owner_domain", lambda _ctx, _p: OWNER_DM)
        monkeypatch.setattr(comp.journal, "is_diary_owner", lambda _ev: True)

        await shared_chat_scenes(
            comp.context, datetime.now(timezone.utc), domain=OWNER_DM, session=None
        )
        assert len(called) == 1

        # Existing caller transaction must NOT be overwritten by shared_chat_scenes.
        called.clear()
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            await shared_chat_scenes(
                comp.context,
                datetime.now(timezone.utc),
                domain=OWNER_DM,
                session=session,
            )
        assert called == []
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_desk_sources_reuses_linked_messages_and_skips_irrelevant_rows(
    tmp_path, monkeypatch
):
    """for_domain caches _read_linked_messages per transaction and skips non-target rows."""
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="501", sender_id=OWNER_ID, text="hi"
        )
        r1 = await seed_real_source(
            db, sources, ev, "m1", sender_id=OWNER_ID, text="msg 1"
        )
        r2 = await seed_real_source(
            db, sources, ev, "m2", sender_id=OWNER_ID, text="msg 2"
        )
        from astrbot.core.companion.desk_sources import desk_audience
        from astrbot.core.companion.soul.sleep_memory import scope_domain_hash

        audience = desk_audience(comp.context)
        domain_key = scope_domain_hash(OWNER_DM)
        hub_path = tmp_path / "hub.json"
        now = time.time() - 10
        target_payload = {
            "title": "t1",
            "text": "body1",
            "source_refs": [
                {"namespace": "qq", "source_id": "m1", "revision": r1},
                {"namespace": "qq", "source_id": "m2", "revision": r2},
            ],
        }
        other_payload = {"title": "t2", "text": "body2"}
        items = [
            {
                "id": "card_target",
                "persona_id": PERSONA,
                "visibility": "owner_private",
                "kind": "note",
                "sender": "owner",
                "domain_hash": domain_key,
                "created_at": now,
                "payload": target_payload,
            },
            {
                "id": "card_other",
                "persona_id": PERSONA,
                "visibility": "owner_private",
                "kind": "note",
                "sender": "owner",
                "domain_hash": domain_key,
                "created_at": now,
                "payload": other_payload,
            },
        ]
        hub_path.write_text(
            json.dumps({"items": items, "revoked_ids": []}, ensure_ascii=False),
            encoding="utf-8",
        )
        monkeypatch.setattr(soul.store, "desk_snapshot_path", hub_path)

        async def fake_inbox(persona, limit=100):
            return [
                {
                    "item_id": "card_target",
                    "sender_role": "owner",
                    "kind": "note",
                    "status": "unread",
                    "created_at": now,
                    "content": {
                        **target_payload,
                        "_desk_audience": audience,
                        "_desk_domain": domain_key,
                    },
                },
                {
                    "item_id": "card_other",
                    "sender_role": "owner",
                    "kind": "note",
                    "status": "unread",
                    "created_at": now,
                    "content": {
                        **other_payload,
                        "_desk_audience": audience,
                        "_desk_domain": domain_key,
                    },
                },
            ]

        monkeypatch.setattr(soul.store, "list_desk_inbox", fake_inbox)

        desk_reader = DeskSources(comp.context)
        linked_calls = []
        ext_calls = []
        orig_linked = desk_reader._read_linked_messages
        orig_ext = desk_reader._validate_external_source_refs

        async def spy_linked(cards, domain, event, session):
            linked_calls.append(tuple(sorted(cards.keys())))
            return await orig_linked(cards, domain, event, session)

        async def spy_ext(domain, raw_refs, **kwargs):
            ext_calls.append(raw_refs)
            return await orig_ext(domain, raw_refs, **kwargs)

        monkeypatch.setattr(desk_reader, "_read_linked_messages", spy_linked)
        monkeypatch.setattr(desk_reader, "_validate_external_source_refs", spy_ext)

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            out1 = await desk_reader.for_domain(
                OWNER_DM, PERSONA, session=session, event=ev, target="card_target"
            )
            out2 = await desk_reader.for_domain(
                OWNER_DM, PERSONA, session=session, event=ev, target="card_target"
            )
            assert "card_target" in out1 and "card_other" not in out1
            assert out1 == out2
            assert linked_calls == [("card_target",)]
            # Only the targeted card had its external source refs validated.
            assert len(ext_calls) == 2

        # A new transaction must NOT reuse the previous transaction's _read_linked_messages.
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            out3 = await desk_reader.for_domain(
                OWNER_DM, PERSONA, session=session, event=ev, target="card_target"
            )
            assert "card_target" in out3
            assert len(linked_calls) == 2

        # Changing the snapshot file version invalidates the cache immediately.
        items[0]["payload"] = {**target_payload, "text": "body1-updated"}
        hub_path.write_text(
            json.dumps({"items": items, "revoked_ids": []}, ensure_ascii=False),
            encoding="utf-8",
        )
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            out4 = await desk_reader.for_domain(
                OWNER_DM, PERSONA, session=session, event=ev, target="card_target"
            )
            assert out4 == {}
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


def test_read_adjacent_in_scope_keeps_not_indexed_for_rowid_seek():
    """Confirm NOT INDEXED avoids SQLite's scope-scan + TEMP B-TREE regression."""
    con = sqlite3.connect(":memory:")
    con.execute(
        "CREATE TABLE source_heads ("
        "scope VARCHAR NOT NULL, source_id VARCHAR NOT NULL, "
        "revision VARCHAR, allowed BOOLEAN NOT NULL, conflicted BOOLEAN NOT NULL, "
        "PRIMARY KEY (scope, source_id))"
    )
    con.executemany(
        "INSERT INTO source_heads VALUES (?,?,?,?,?)",
        [(f"s{i % 2}", f"m{i}", f"r{i}", 1, 0) for i in range(200)],
    )
    q = """
        WITH anchors AS (
            SELECT rowid AS pos, source_id FROM source_heads
            WHERE scope=:scope AND allowed=1 AND conflicted=0
            AND source_id IN (SELECT value FROM json_each(:ids))
        )
        SELECT source_id FROM source_heads WHERE scope=:scope AND source_id IN (
        SELECT source_id FROM anchors
        UNION
        SELECT prior.value FROM anchors AS a, json_each((
            SELECT json_group_array(source_id) FROM (
                SELECT source_id FROM source_heads NOT INDEXED
                WHERE rowid<a.pos AND scope=:scope AND allowed=1 AND conflicted=0
                ORDER BY rowid DESC LIMIT :width
            )
        )) AS prior
        UNION
        SELECT following.value FROM anchors AS a, json_each((
            SELECT json_group_array(source_id) FROM (
                SELECT source_id FROM source_heads NOT INDEXED
                WHERE rowid>a.pos AND scope=:scope AND allowed=1 AND conflicted=0
                ORDER BY rowid ASC LIMIT :width
            )
        )) AS following
        ) ORDER BY rowid
    """
    params = {"scope": "s0", "ids": json.dumps(["m100"]), "width": 2}
    plan = [r[3] for r in con.execute("EXPLAIN QUERY PLAN " + q, params)]
    assert any("INTEGER PRIMARY KEY (rowid<?)" in step for step in plan)
    assert any("INTEGER PRIMARY KEY (rowid>?)" in step for step in plan)
    assert [r[0] for r in con.execute(q, params)] == [
        "m96",
        "m98",
        "m100",
        "m102",
        "m104",
    ]
    con.close()


@pytest.mark.asyncio
async def test_external_revision_access_shares_call_memo_and_preserves_withdrawals(
    tmp_path,
    monkeypatch,
):
    from astrbot.core.agent.message import SourceReference

    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="910", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)
        timing = TurnTiming(turn_id="p02-ext-batch")

        policy_calls = {"ext": 0, "delivery": 0}

        class SharedDeskPolicy:
            visible = True

            def __call__(self, event, source, grant):
                policy_calls["ext"] += 1
                return True

            async def delivery_still_visible(self, session, event, items):
                policy_calls["delivery"] += 1
                return self.visible

        policy = SharedDeskPolicy()
        sources.external_source_policies["desk_synth"] = policy
        roots, meta, ext_refs, _edges_added, _ext_added = await _seed_graph(
            db,
            sources,
            ev,
            scope,
            node_count=20,
            parent_target=40,
            ext_dep_occurrences=10,
            ext_note_count=2,
        )
        # Create 6 external refs that all depend on the same shared native roots
        # containing withdrawal_refs.
        ext_batch = []
        for i in range(6):
            sid = f"shared_ext_{i}"
            receipt = await sources.observe_external_source(
                ev,
                "desk_synth",
                sid,
                {
                    "idx": i,
                    "dependencies": [
                        {
                            "namespace": "platform",
                            "source_id": rid,
                            "revision": rev,
                        }
                        for rid, rev in roots
                    ],
                },
                grant_source=roots[0],
            )
            ext_batch.append(
                SourceReference(
                    scope=scope,
                    persona_id=PERSONA,
                    namespace="desk_synth",
                    source_id=sid,
                    revision=receipt["revision"],
                )
            )

        policy_calls["ext"] = 0
        policy_calls["delivery"] = 0
        ev.set_extra(TURN_TIMING_EVENT_EXTRA_KEY, timing)
        with_withdrawal = sum(1 for m in meta.values() if m["has_withdrawal"])

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            r1 = await sources.external_revision_access_in_session(
                session, ev, ext_batch
            )
            assert all(r1.get(ref) is True for ref in ext_batch)
            assert policy_calls["delivery"] == with_withdrawal
            # Each distinct external node runs policy once inside _read_external_in_session
            # (8), then _authority_current rechecks each batch ref's own collected checks
            # (6 * (1 + 2) = 18).
            assert policy_calls["ext"] == (
                len(ext_batch) + len(ext_refs) + len(ext_batch) * (1 + len(ext_refs))
            )

            # Toggle withdrawal between two calls in the SAME transaction.
            policy.visible = False
            r2 = await sources.external_revision_access_in_session(
                session, ev, ext_batch
            )
            assert all(not r2.get(ref, False) for ref in ext_batch)

            policy.visible = True
            r3 = await sources.external_revision_access_in_session(
                session, ev, ext_batch
            )
            assert all(r3.get(ref) is True for ref in ext_batch)

        snap = timing.summary()
        sg = snap["source_graph"]
        assert sg is not None
        assert sg["transactions"] == 3
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()


@pytest.mark.asyncio
async def test_authorized_records_shares_call_memo_and_preserves_withdrawals(
    tmp_path,
    monkeypatch,
):
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="920", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)
        domain = comp.domain(ev)
        timing = TurnTiming(turn_id="p02-auth-records")

        policy_calls = {"delivery": 0}

        class WithdrawalPolicy:
            visible = True

            def __call__(self, event, source, grant):
                return True

            async def delivery_still_visible(self, session, event, items):
                policy_calls["delivery"] += 1
                return self.visible

        policy = WithdrawalPolicy()
        sources.external_source_policies["desk_synth"] = policy
        roots, meta, _ext_refs, _edges_added, _ext_added = await _seed_graph(
            db,
            sources,
            ev,
            scope,
            node_count=12,
            parent_target=20,
            ext_dep_occurrences=4,
            ext_note_count=1,
        )
        with_withdrawal = sum(1 for m in meta.values() if m["has_withdrawal"])
        shared_citation = [{"message_id": roots[0][0], "revision": roots[0][1]}]
        # Seed 5 memories with _derivation pointing to the same native root containing withdrawal_refs.
        async with db.get_db() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            for i in range(5):
                eid = f"mem_shared_{i}"
                payload = json.dumps(
                    {
                        "content": f"memory {i}",
                        "_derivation": {
                            "memory": [],
                            "external": [],
                            "native": shared_citation,
                        },
                    },
                    ensure_ascii=False,
                )
                srefs = json.dumps(shared_citation)
                await session.execute(
                    text(
                        "INSERT INTO companion_heads (domain, kind, entry_id, revision, allowed) "
                        "VALUES (:d, 'memory', :id, 1, 1)"
                    ),
                    {"d": domain, "id": eid},
                )
                await session.execute(
                    text(
                        "INSERT INTO companion_revisions "
                        "(domain, kind, entry_id, revision, payload, source_refs, created_at) "
                        "VALUES (:d, 'memory', :id, 1, :p, :s, 1.0)"
                    ),
                    {"d": domain, "id": eid, "p": payload, "s": srefs},
                )
            await session.commit()

        policy_calls["delivery"] = 0
        ev.set_extra(TURN_TIMING_EVENT_EXTRA_KEY, timing)
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            rows1 = await comp._authorized_records(session, ev, "memory")
            assert len(rows1) == 5
            assert policy_calls["delivery"] == with_withdrawal

            # Withdrawal toggled between calls in the same transaction takes effect immediately.
            policy.visible = False
            rows2 = await comp._authorized_records(session, ev, "memory")
            assert len(rows2) == 0

            policy.visible = True
            rows3 = await comp._authorized_records(session, ev, "memory")
            assert len(rows3) == 5

        snap = timing.summary()
        sg = snap["source_graph"]
        assert sg is not None
        assert sg["transactions"] == 3
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()
