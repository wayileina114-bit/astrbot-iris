"""Adversarial regression and equivalence tests for preflight and binding optimizations."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from astrbot.core.agent.message import (
    _BIND_PREFIX_CACHE,
    _binding_digest,
    bind_checkpoint_messages,
)
from astrbot.core.companion.authority import CompanionAuthority, SourceSnapshotChanged
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.memory_references import MemoryReferences
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    PlatformStat,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_type import MessageType
from astrbot.core.source_manager import _DECODED_NATIVE_SENTINEL, SourceManager


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_event(
    *,
    sender_id: str = "10001",
    self_id: str = "99999",
    message_id: str = "m1",
    persona: str = "Gemini",
    hooks=None,
    replay: bool = False,
):
    extras = {"_trace_persona_id": persona}
    if hooks is not None:
        extras["_companion_hook_owner"] = hooks
    if replay:
        extras["_companion_history_replay"] = True

    class _Event:
        message_obj = SimpleNamespace(
            message_id=message_id,
            timestamp=1700000000,
            raw_message={
                "post_type": "message",
                "message_type": "private",
                "sub_type": "friend",
                "user_id": sender_id,
                "self_id": self_id,
                "message_id": message_id,
            },
        )

        def get_message_type(self):
            return MessageType.FRIEND_MESSAGE

        def get_platform_name(self):
            return "aiocqhttp"

        def get_platform_id(self):
            return "default"

        def get_self_id(self):
            return self_id

        def get_group_id(self):
            return ""

        def get_sender_id(self):
            return sender_id

        def get_sender_name(self):
            return "owner"

        def get_session_id(self):
            return sender_id

        def get_message_str(self):
            return "hello"

        def get_messages(self):
            return []

        def is_private_chat(self):
            return True

        def get_extra(self, key, default=None):
            return extras.get(key, default)

        def set_extra(self, key, value):
            extras[key] = value

    return _Event()


def _native_payload(
    *,
    message_id: str,
    sender_id: str = "10001",
    text_body: str = "hello",
    source_kind: str = "platform_message",
    origin_sources: list[dict] | None = None,
    external_dependencies: list[dict] | None = None,
) -> tuple[str, str]:
    payload = {
        "message_id": message_id,
        "sender_id": sender_id,
        "sender_name": "owner",
        "text": text_body,
        "occurred_at": 1700000000,
        "mentions": [],
        "reply_to": [],
        "assets": [],
        "source_kind": source_kind,
        "native_input": {"version": 1, "components": [{"type": "text", "padding": "x" * 2048}]},
    }
    if origin_sources:
        payload["origin_sources"] = origin_sources
    if external_dependencies:
        payload["external_dependencies"] = external_dependencies
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def test_bind_checkpoint_messages_branching_unicode_and_strict_fingerprint():
    """Verify incremental digest matches _binding_digest on branching/unicode graphs
    and rejects subtle key/type tampering without deep-copying raw bindings."""
    _BIND_PREFIX_CACHE.clear()
    scope = '["aiocqhttp","default","99999","FriendMessage","10001"]'
    persona = 'Gem"ini\\猫'

    # Root (idx 0) -> Branch A (idx 1) and Branch B (idx 2, also referencing idx 0!)
    # -> Child of A (idx 3) -> Child of B (idx 4) -> linear chain up to 12.
    history: list[dict] = []
    acc_n: dict[int, dict[str, str]] = {}
    acc_e: dict[int, dict[tuple[str, str], str]] = {}
    roles: dict[int, str] = {}

    def add_node(idx: int, role: str, base_idx: int | None, complete: bool = True, add_ext: bool = False):
        sid = f'msg\\"{idx}'
        srev = _sha(sid)
        binding: dict = {
            "version": 1,
            "scope": scope,
            "persona_id": persona,
            "source_refs": [[sid, srev]],
            "complete": complete,
        }
        cur_n = dict(acc_n[base_idx]) if base_idx is not None else {}
        cur_e = dict(acc_e[base_idx]) if base_idx is not None else {}
        if base_idx is not None:
            binding["base"] = base_idx
            binding["base_digest"] = _binding_digest(
                scope,
                persona,
                history[base_idx]["_source_binding"]["complete"],
                acc_n[base_idx].items(),
                ((ns, esid, erev) for (ns, esid), erev in acc_e[base_idx].items()),
                role=roles[base_idx],
            )
        if add_ext:
            esid = f"ext_{idx}"
            erev = _sha(esid)
            binding["external_refs"] = [
                {
                    "scope": scope,
                    "persona_id": persona,
                    "namespace": "companion_memory",
                    "source_id": esid,
                    "revision": erev,
                }
            ]
            cur_e[("companion_memory", esid)] = erev
        cur_n[sid] = srev
        acc_n[idx] = cur_n
        acc_e[idx] = cur_e
        roles[idx] = role
        history.append({"role": role, "content": f"turn {idx}", "_source_binding": binding})

    add_node(0, "user", None, complete=True, add_ext=True)
    add_node(1, "assistant", 0, complete=False, add_ext=False)
    add_node(2, "assistant", 0, complete=True, add_ext=True)  # second child of idx 0!
    add_node(3, "user", 1, complete=False, add_ext=True)
    add_node(4, "user", 2, complete=True, add_ext=False)
    for i in range(5, 12):
        add_node(i, "user" if i % 2 == 0 else "assistant", i - 1, complete=True, add_ext=(i % 2 == 0))

    msgs = bind_checkpoint_messages(copy.deepcopy(history))
    assert len(msgs) == 12
    assert len(msgs[4]._source_binding.source_refs) == 3  # idx 0, 2, 4
    assert len(msgs[3]._source_binding.source_refs) == 3  # idx 0, 1, 3

    # Cache stores 32-byte digests, not deep-copied raw dicts.
    cached_entries = next(iter(_BIND_PREFIX_CACHE.values()))
    assert isinstance(cached_entries[0][2], bytes)
    assert len(cached_entries[0][2]) == 32

    # Warm hit reuses exact HistorySourceBinding identities.
    msgs_warm = bind_checkpoint_messages(copy.deepcopy(history))
    assert all(a._source_binding is b._source_binding for a, b in zip(msgs, msgs_warm, strict=True))

    # Extra unknown key in cached prefix MUST be rejected.
    tampered_key = copy.deepcopy(history)
    tampered_key[2]["_source_binding"]["injected"] = "bad"
    with pytest.raises(ValueError, match="Invalid persisted history source binding"):
        bind_checkpoint_messages(tampered_key)

    # Extra unknown key inside external_refs MUST be rejected.
    tampered_ext = copy.deepcopy(history)
    tampered_ext[0]["_source_binding"]["external_refs"][0]["extra"] = "bad"
    with pytest.raises(Exception):
        bind_checkpoint_messages(tampered_ext)


@pytest.mark.asyncio
async def test_feedback_transaction_ignores_unrelated_writes_but_fails_closed_on_authority_or_missing_triggers(
    tmp_path: Path,
):
    """Unrelated writes (e.g. platform_stats / accepted_input) must not trigger
    SourceSnapshotChanged when triggers are present; authority writes or missing
    triggers MUST still raise SourceSnapshotChanged."""
    db_file = tmp_path / "snapshot_auth.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        sm = SourceManager(db)
        ctx = SimpleNamespace(sources=sm, companion_configuration={})
        auth = CompanionAuthority(ctx)
        ev = _make_event(message_id="m_cur")
        scope = sm._scope(ev)
        content, rev = _native_payload(message_id="m_cur")
        async with db.get_db() as s:
            s.add(SourceHead(scope=scope, source_id="m_cur", revision=rev, allowed=True, conflicted=False))
            s.add(SourceRevision(scope=scope, source_id="m_cur", revision=rev, content=content))
            await s.commit()

        prepared = PreparedCompanionInput(
            domain=auth.domain(ev),
            current_id="m_cur",
            sources=(
                PreparedSource.from_source(
                    "m_cur",
                    {**json.loads(content), "revision": rev},
                ),
            ),
        )

        # 1. Unrelated write (platform_stats) during read snapshot -> NO SourceSnapshotChanged.
        async with auth._feedback_transaction(
            ev, prepared, [], read_only=True, verify_read_snapshot=True
        ) as (session, _):
            async with db.get_db() as other:
                other.add(
                    PlatformStat(
                        timestamp=datetime.now(timezone.utc),
                        platform_id="default",
                        platform_type="aiocqhttp",
                        count=1,
                    )
                )
                await other.commit()
            assert session is not None

        # 2. Unrelated accepted_input write during read snapshot -> NO SourceSnapshotChanged.
        async with auth._feedback_transaction(
            ev, prepared, [], read_only=True, verify_read_snapshot=True
        ):
            async with db.get_db() as other:
                other.add(CompanionHead(domain=auth.domain(ev), kind="accepted_input", entry_id="ai_1", revision=1, allowed=True))
                await other.commit()

        # 3. Clean insert in ANOTHER scope -> NO SourceSnapshotChanged for this scope.
        other_scope = '["aiocqhttp","default","99999","FriendMessage","20002"]'
        c_other, r_other = _native_payload(message_id="m_other", sender_id="20002")
        async with auth._feedback_transaction(
            ev, prepared, [], read_only=True, verify_read_snapshot=True
        ):
            async with db.get_db() as other:
                other.add(SourceHead(scope=other_scope, source_id="m_other", revision=r_other, allowed=True, conflicted=False))
                other.add(SourceRevision(scope=other_scope, source_id="m_other", revision=r_other, content=c_other))
                await other.commit()

        # 4. Authority mutation (companion memory head) -> MUST raise SourceSnapshotChanged!
        with pytest.raises(SourceSnapshotChanged):
            async with auth._feedback_transaction(
                ev, prepared, [], read_only=True, verify_read_snapshot=True
            ):
                async with db.get_db() as other:
                    other.add(CompanionHead(domain=auth.domain(ev), kind="memory", entry_id="mem_1", revision=1, allowed=True))
                    await other.commit()

        # 5. Same-scope source insert -> MUST raise SourceSnapshotChanged!
        c_same, r_same = _native_payload(message_id="m_same")
        with pytest.raises(SourceSnapshotChanged):
            async with auth._feedback_transaction(
                ev, prepared, [], read_only=True, verify_read_snapshot=True
            ):
                async with db.get_db() as other:
                    other.add(SourceHead(scope=scope, source_id="m_same", revision=r_same, allowed=True, conflicted=False))
                    other.add(SourceRevision(scope=scope, source_id="m_same", revision=r_same, content=c_same))
                    await other.commit()

        # 6. Missing trigger -> MUST fail closed to PRAGMA data_version on ANY write!
        async with db.get_db() as other:
            await other.execute(text("DROP TRIGGER tr_cas_source_heads_update"))
            await other.commit()
        with pytest.raises(SourceSnapshotChanged):
            async with auth._feedback_transaction(
                ev, prepared, [], read_only=True, verify_read_snapshot=True
            ):
                async with db.get_db() as other:
                    other.add(
                        PlatformStat(
                            timestamp=datetime.now(timezone.utc),
                            platform_id="default",
                            platform_type="aiocqhttp",
                            count=2,
                        )
                    )
                    await other.commit()
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_source_manager_releases_raw_content_and_fast_path_preserves_policy_flip(
    tmp_path: Path,
):
    """Native row cache releases raw JSON strings after decode while keeping
    states_only fast path live-checked against flipping external policies."""
    db_file = tmp_path / "sm_fast.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        sm = SourceManager(db)
        ev = _make_event(message_id="m1")
        scope = sm._scope(ev)
        c1, r1 = _native_payload(message_id="m1", text_body="first")
        async with db.get_db() as s:
            s.add(SourceHead(scope=scope, source_id="m1", revision=r1, allowed=True, conflicted=False))
            s.add(SourceRevision(scope=scope, source_id="m1", revision=r1, content=c1))
            await s.commit()

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sm.share_source_validation_rows(session)
            with sm._bind_call_memo(session, None) as (cm, _):
                res1 = await sm.read_many_in_session(session, ev, [("m1", r1)], states_only=True)
                assert res1[("m1", r1)]["state"] == "available"

                # Raw JSON string must have been replaced with lightweight sentinel!
                native_cache = sm.source_validation_rows(session, "native")
                assert native_cache[(scope, "m1")][1] is _DECODED_NATIVE_SENTINEL

                # Second states_only call hits O(1) fast path and bumps cache_hits.
                hits_before = cm["stats"]["cache_hits"]
                res2 = await sm.read_many_in_session(session, ev, [("m1", r1)], states_only=True)
                assert res2[("m1", r1)]["state"] == "available"
                assert cm["stats"]["cache_hits"] > hits_before

                # Default _copy_payload=True isolates caller mutations from native_decoded!
                full1 = await sm.read_many_in_session(session, ev, [("m1", r1)], states_only=False)
                full1[("m1", r1)]["text"] = "MUTATED"
                full2 = await sm.read_many_in_session(session, ev, [("m1", r1)], states_only=False)
                assert full2[("m1", r1)]["text"] == "first"

                # _copy_payload=False returns identical fields without deep-copying.
                ro = await sm.read_many_in_session(
                    session, ev, [("m1", r1)], states_only=False, _copy_payload=False
                )
                assert ro[("m1", r1)]["text"] == "first"

                # Simulate a cached verified node carrying a stateful external policy check
                # that flips False on second check: fast path MUST still fail closed!
                allow_flag = [True]

                def flaky_policy(e, src, grant):
                    return allow_flag[0]

                sm.external_source_policies["flaky"] = flaky_policy
                vkey = (scope, "Gemini", False, False, "m1", r1)
                fake_check = (
                    "flaky",
                    flaky_policy,
                    scope,
                    "Gemini",
                    {"source_id": "x1", "revision": "r1"},
                    {"origin_id": "m1", "origin_revision": r1},
                )
                cm["verified_nodes"][vkey] = (True, (fake_check,), False)
                ok_res = await sm.read_many_in_session(session, ev, [("m1", r1)], states_only=True)
                assert ok_res[("m1", r1)]["state"] == "available"

                allow_flag[0] = False
                denied_res = await sm.read_many_in_session(session, ev, [("m1", r1)], states_only=True)
                assert denied_res[("m1", r1)]["state"] == "unavailable"
            await session.execute(text("ROLLBACK"))
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_memory_references_additive_cache_respects_privacy_floor_and_missing_revision(
    tmp_path: Path,
):
    """Additive revision caching in _replay_lineage_allowed must preserve privacy
    tombstone invalidation and missing-revision rejection across repeated calls."""
    db_file = tmp_path / "mref_replay.db"
    db = SQLiteDatabase(str(db_file))
    await db.initialize()
    try:
        sm = SourceManager(db)
        hooks = SimpleNamespace(active=True, context=None)
        ctx = SimpleNamespace(
            sources=sm,
            companion_configuration={"memory": {"enabled": True}},
            companion_hooks=hooks,
        )
        hooks.context = ctx
        auth = CompanionAuthority(ctx)
        ctx.companion = auth
        mrefs = MemoryReferences(ctx)
        mrefs._active = True
        ctx.companion_memory_references = mrefs

        ev = _make_event(message_id="m1", hooks=hooks, replay=True)
        scope = sm._scope(ev)
        domain = auth.domain(ev)
        c1, r1 = _native_payload(message_id="m1")
        srefs = json.dumps([{"message_id": "m1", "revision": r1}])

        async with db.get_db() as s:
            s.add(SourceHead(scope=scope, source_id="m1", revision=r1, allowed=True, conflicted=False))
            s.add(SourceRevision(scope=scope, source_id="m1", revision=r1, content=c1))
            # Entry A: v1 -> v2 (privacy floor min_valid_revision=2) -> v3 (clean additive)
            s.add(CompanionHead(domain=domain, kind="memory", entry_id="mem_a", revision=3, allowed=True))
            s.add(CompanionRevision(domain=domain, kind="memory", entry_id="mem_a", revision=1, payload=json.dumps({"text": "v1"}), source_refs=srefs, created_at=1700000001.0))
            s.add(CompanionRevision(domain=domain, kind="memory", entry_id="mem_a", revision=2, payload=json.dumps({"text": "v2", "_privacy": {"action": "redact", "min_valid_revision": 2}}), source_refs=srefs, created_at=1700000002.0))
            s.add(CompanionRevision(domain=domain, kind="memory", entry_id="mem_a", revision=3, payload=json.dumps({"text": "v3"}), source_refs=srefs, created_at=1700000003.0))
            # Entry B: v1 deleted, only v2 exists
            s.add(CompanionHead(domain=domain, kind="memory", entry_id="mem_b", revision=2, allowed=True))
            s.add(CompanionRevision(domain=domain, kind="memory", entry_id="mem_b", revision=2, payload=json.dumps({"text": "v2"}), source_refs=srefs, created_at=1700000002.0))
            await s.commit()

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sm.share_source_validation_rows(session)
            # v2 is at the floor -> allowed (populates replay_additive_revisions at min_rev=2)
            assert await mrefs._replay_lineage_allowed(
                session, ev, domain=domain, kind="memory", pairs=(("mem_a", 2),)
            )
            # v1 is BELOW the v2 floor -> must re-fetch min_rev=1 and REJECT!
            assert not await mrefs._replay_lineage_allowed(
                session, ev, domain=domain, kind="memory", pairs=(("mem_a", 1),)
            )
            # Repeat v2 -> still allowed from cache!
            assert await mrefs._replay_lineage_allowed(
                session, ev, domain=domain, kind="memory", pairs=(("mem_a", 2),)
            )
            # Entry B v1 is missing -> MUST reject!
            assert not await mrefs._replay_lineage_allowed(
                session, ev, domain=domain, kind="memory", pairs=(("mem_b", 1),)
            )
            await session.execute(text("ROLLBACK"))
    finally:
        await db.engine.dispose()
