"""Isolated regression, equivalence, and adversarial tests for Route B-Next (N1, N2-A, N3-1, N3-2)."""

from __future__ import annotations

import gc
import hashlib
import json
import math
import time
import tracemalloc
import weakref
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from sqlalchemy import text

from astrbot.core.agent.message import (
    HistorySourceBinding,
    Message,
    SourceReference,
    TextPart,
    _binding_digest,
)
from astrbot.core.companion import semantic as semantic_mod
from astrbot.core.companion import vector_index as vector_index_mod
from astrbot.core.companion import vector_reads as vector_reads_mod
from astrbot.core.companion.history import HistorySources
from astrbot.core.companion.semantic import memory_semantic_scores
from astrbot.core.companion.soul.service import (
    _MAX_TURN_SOURCE_BUNDLES,
    CompanionTurnContext,
    TurnSourceCacheBundle,
    activate_companion_turn_context,
    ensure_companion_turn_context,
    reset_companion_turn_context,
)
from astrbot.core.companion.vector_index import (
    MemoryVectorIndex,
    _Float64Vector,
    _try_pack_float64,
)
from astrbot.core.db import sqlite as sqlite_mod
from astrbot.core.db.po import (
    ExternalSourceGrant,
    ExternalSourceHead,
    ExternalSourceRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.sources.openai_source import (
    ProviderOpenAIOfficial,
    chat_completion_timing,
)
from astrbot.core.source_manager import SourceManager
from astrbot.core.utils.turn_timing import (
    TurnTiming,
    begin_turn_timing,
    current_turn_timing,
)


class _HashableEvent:
    def __init__(
        self,
        *,
        umo: str = "aiocqhttp:FriendMessage:owner_bn",
        sender_id: str = "owner_1",
        self_id: str = "bot_1",
        group_id: str = "",
        persona_id: str = "cat",
        message_type=MessageType.FRIEND_MESSAGE,
        message_id: str = "cur_msg",
    ) -> None:
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self._self_id = self_id
        self._group_id = group_id
        self._message_type = message_type
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            raw_message={"post_type": "message"},
        )
        self._extras: dict[str, object] = {"_trace_persona_id": persona_id}

    def get_extra(self, key=None, default=None):
        return self._extras if key is None else self._extras.get(key, default)

    def set_extra(self, key, value) -> None:
        self._extras[key] = value

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_self_id(self) -> str:
        return self._self_id

    def get_group_id(self) -> str:
        return self._group_id

    def get_message_type(self):
        return self._message_type

    def is_stopped(self) -> bool:
        return False


def _make_source_rows(
    scope: str, mid: str, *, text_body: str, sender_id: str = "owner_1", allowed: int = 1
):
    payload = {
        "message_id": mid,
        "sender_id": sender_id,
        "sender_name": "owner",
        "text": text_body,
        "occurred_at": 1767000000,
        "mentions": [],
        "reply_to": [],
        "assets": [],
        "source_kind": "platform_message",
        "native_input": {
            "version": 1,
            "components": [{"type": "text", "text": text_body}],
        },
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    rev = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    head = SourceHead(
        scope=scope,
        source_id=mid,
        revision=rev,
        allowed=allowed,
        conflicted=0,
    )
    revision = SourceRevision(
        scope=scope,
        source_id=mid,
        revision=rev,
        content=raw,
    )
    return rev, head, revision


def _make_ext_rows(
    scope: str,
    persona_id: str,
    namespace: str,
    source_id: str,
    *,
    payload_body: dict,
    origin_id: str = "m1",
    origin_rev: str | None = None,
    allowed: int = 1,
):
    body = dict(payload_body)
    body.setdefault("dependencies", [])
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    rev = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    head = ExternalSourceHead(
        scope=scope,
        namespace=namespace,
        source_id=source_id,
        revision=rev,
        allowed=allowed,
        fetch_generation=1,
    )
    revision = ExternalSourceRevision(
        scope=scope,
        namespace=namespace,
        source_id=source_id,
        revision=rev,
        payload=raw,
    )
    grant = (
        ExternalSourceGrant(
            scope=scope,
            persona_id=persona_id,
            namespace=namespace,
            source_id=source_id,
            source_revision=rev,
            origin_id=origin_id,
            origin_revision=origin_rev,
            granted_by="owner_1",
        )
        if origin_rev is not None
        else None
    )
    ref = SourceReference(
        namespace=namespace,
        source_id=source_id,
        revision=rev,
        scope=scope,
        persona_id=persona_id,
    )
    return ref, head, revision, grant


def _build_chained_history(
    n_rows: int,
    *,
    scope: str = "scope-n1",
    persona_id: str = "cat",
    pad_each: int = 0,
) -> tuple[list[dict], list[str]]:
    """Build n_rows chained messages and return (rows, cumulative_digests)."""
    rows: list[dict] = []
    digests: list[str] = []
    cum_native: frozenset[tuple[str, ...]] = frozenset()
    cum_ext: frozenset[tuple[str, str, str]] = frozenset()
    pad = "p" * pad_each if pad_each else ""
    for i in range(n_rows):
        role = "user" if i % 2 == 0 else "assistant"
        own_nat = (f"m{i}", f"r{i}")
        own_ext = ("ns_a", f"e{i}", f"er{i}")
        cum_native = cum_native | {own_nat}
        cum_ext = cum_ext | {own_ext}
        binding: dict = {
            "scope": scope,
            "persona_id": persona_id,
            "complete": True,
            "source_refs": [list(own_nat)],
            "external_refs": [
                {
                    "scope": scope,
                    "namespace": own_ext[0],
                    "source_id": own_ext[1],
                    "revision": own_ext[2],
                }
            ],
        }
        if i > 0:
            binding["base"] = i - 1
            binding["base_digest"] = digests[i - 1]
        digest = _binding_digest(
            scope, persona_id, True, cum_native, cum_ext, role=role
        )
        digests.append(digest)
        rows.append(
            {
                "role": role,
                "content": f"msg-{i} {pad}" if pad else f"msg-{i}",
                "_source_binding": binding,
            }
        )
    return rows, digests


def _make_history_harness(
    db: SQLiteDatabase, *, scope: str, ext_policies: dict | None = None
):
    sources = SourceManager(db)
    sources._scope = lambda _ev: scope
    sources._authority_current = lambda _ev, _checks: True
    sources.external_source_policies = dict(ext_policies or {})

    @asynccontextmanager
    async def _feedback_tx(
        event, prepared, writes, *, read_only=True, verify_read_snapshot=False
    ):
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            yield session, None

    ctx = SimpleNamespace(
        companion_soul=None,
        companion_auth_generation=1,
        companion_configuration={},
        sources=sources,
    )
    authority = SimpleNamespace(
        context=ctx,
        sources=sources,
        database=db,
        _feedback_transaction=_feedback_tx,
    )
    sources.context = ctx
    history = HistorySources(authority)
    return ctx, sources, history


# ---------------------------------------------------------------------------
# N1: Compact cold scan frontier, offsets, backtrack, digest & loop guards
# ---------------------------------------------------------------------------


def test_n1_chained_520_cold_scan_low_peak_memory():
    """520+ chained rows cold scan uses compact frontier without O(N^2) peak RAM."""
    rows, digests = _build_chained_history(520)
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    assert sqlite_mod._ACTIVE_BINDING_FRONTIER_MAX == 16

    new_msg = [
        {
            "role": "assistant",
            "content": "append-after-520",
            "_source_binding": {
                "scope": "scope-n1",
                "persona_id": "cat",
                "complete": True,
                "base": 519,
                "base_digest": digests[519],
                "source_refs": [["m520", "r520"]],
            },
        }
    ]

    tracemalloc.start()
    try:
        prev_digest, changed, new_raw = sqlite_mod._prepare_append_phase1(
            raw,
            new_msg,
            use_digest_cas=True,
            serializer=json.dumps,
            deserializer=json.loads,
        )
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert prev_digest is not None
    assert changed is True
    assert new_raw is not None
    parsed = json.loads(new_raw)
    assert len(parsed) == 521
    assert parsed[-1]["_source_binding"]["base"] == 519
    assert parsed[-1]["_source_binding"]["base_digest"] == digests[519]
    # Compact frontier must stay far below O(N^2) frozenset pyramid (~hundreds of MB).
    assert peak < 40 * 1024 * 1024, f"Unexpected cold-scan peak: {peak / 1e6:.2f} MB"


def test_n1_old_base_evicted_from_frontier_rebuilds_digest_and_rejects_wrong_digest():
    """Base evicted past frontier=16 & tail=8 still rebuilds exact digest; wrong digest raises."""
    n = 60
    rows, digests = _build_chained_history(n)
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))

    # Reference index 5, far outside active frontier (last 16: 44..59) and tail 8.
    old_idx = 5
    good_msg = [
        {
            "role": "assistant",
            "content": "from-old-base",
            "_source_binding": {
                "scope": "scope-n1",
                "persona_id": "cat",
                "complete": True,
                "base": old_idx,
                "base_digest": digests[old_idx],
                "source_refs": [["m_old_ok", "r_old_ok"]],
            },
        }
    ]
    _pd, changed, new_raw = sqlite_mod._prepare_append_phase1(
        raw,
        good_msg,
        use_digest_cas=True,
        serializer=json.dumps,
        deserializer=json.loads,
    )
    assert changed is True
    assert new_raw is not None
    parsed = json.loads(new_raw)
    assert len(parsed) == n + 1
    assert parsed[-1]["_source_binding"]["base"] == old_idx
    assert parsed[-1]["_source_binding"]["base_digest"] == digests[old_idx]

    # Wrong base_digest must fail closed with ValueError.
    bad_msg = [
        {
            "role": "assistant",
            "content": "wrong-digest",
            "_source_binding": {
                "scope": "scope-n1",
                "persona_id": "cat",
                "complete": True,
                "base": old_idx,
                "base_digest": "0" * len(digests[old_idx]),
                "source_refs": [["m_old_bad", "r_old_bad"]],
            },
        }
    ]
    with pytest.raises(ValueError):
        sqlite_mod._prepare_append_phase1(
            raw,
            bad_msg,
            use_digest_cas=True,
            serializer=json.dumps,
            deserializer=json.loads,
        )


def test_n1_lazy_user_offset_dedup_over_1mib_without_segment_id():
    """Over 1 MiB streaming array deduplicates legacy user rows without _turn_segment_id."""
    pad = "x" * 2500
    rows = []
    # Build > 1 MiB of user rows with source bindings and NO _turn_segment_id.
    for i in range(440):
        rows.append(
            {
                "role": "user",
                "content": f"user-turn-{i}-{pad}",
                "_source_binding": {
                    "scope": "scope-n1",
                    "persona_id": "cat",
                    "complete": True,
                    "source_refs": [[f"u{i}", f"ur{i}"]],
                },
            }
        )
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    assert len(raw) > 1_048_576

    # Duplicate exact content & binding of index 10 (evicted from frontier).
    dup_msg = [
        {
            "role": "user",
            "content": f"user-turn-10-{pad}",
            "_source_binding": {
                "scope": "scope-n1",
                "persona_id": "cat",
                "complete": True,
                "source_refs": [["u10", "ur10"]],
            },
        }
    ]
    _pd, changed_dup, raw_dup = sqlite_mod._prepare_append_phase1(
        raw,
        dup_msg,
        use_digest_cas=True,
        serializer=json.dumps,
        deserializer=json.loads,
    )
    assert changed_dup is False
    assert raw_dup is None

    # Same binding source ref but DIFFERENT content must be appended (not falsely deduped).
    diff_msg = [
        {
            "role": "user",
            "content": f"user-turn-10-MODIFIED-{pad}",
            "_source_binding": {
                "scope": "scope-n1",
                "persona_id": "cat",
                "complete": True,
                "source_refs": [["u10", "ur10"]],
            },
        }
    ]
    _pd2, changed_diff, raw_diff = sqlite_mod._prepare_append_phase1(
        raw,
        diff_msg,
        use_digest_cas=True,
        serializer=json.dumps,
        deserializer=json.loads,
    )
    assert changed_diff is True
    assert raw_diff is not None
    assert len(json.loads(raw_diff)) == 441


def test_n1_self_loop_broken_and_cross_scope_base_defense():
    """Self-loop, forward base, out-of-range base, and cross-scope base never hang or leak."""
    d_scope_a = _binding_digest(
        "scope-A", "cat", True, frozenset({("m0", "r0")}), frozenset(), role="user"
    )
    rows = [
        {
            "role": "user",
            "content": "a0",
            "_source_binding": {
                "scope": "scope-A",
                "persona_id": "cat",
                "complete": True,
                "source_refs": [["m0", "r0"]],
            },
        },
        {
            "role": "assistant",
            "content": "self-loop",
            "_source_binding": {
                "scope": "scope-A",
                "persona_id": "cat",
                "complete": True,
                "base": 1,  # self-loop
                "source_refs": [["m1", "r1"]],
            },
        },
        {
            "role": "assistant",
            "content": "forward-and-oob",
            "_source_binding": {
                "scope": "scope-A",
                "persona_id": "cat",
                "complete": True,
                "base": 99,  # forward/oob
                "source_refs": [["m2", "r2"]],
            },
        },
        {
            "role": "assistant",
            "content": "cross-scope-parent",
            "_source_binding": {
                "scope": "scope-B",
                "persona_id": "cat",
                "complete": True,
                "base": 0,  # points to scope-A!
                "source_refs": [["m3", "r3"]],
            },
        },
    ]
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    # Append valid child referencing scope-A row 0 must succeed without touching scope-B.
    append_ok = [
        {
            "role": "assistant",
            "content": "ok-a",
            "_source_binding": {
                "scope": "scope-A",
                "persona_id": "cat",
                "complete": True,
                "base": 0,
                "base_digest": d_scope_a,
                "source_refs": [["m4", "r4"]],
            },
        }
    ]
    _pd, changed, new_raw = sqlite_mod._prepare_append_phase1(
        raw, append_ok, use_digest_cas=True, serializer=json.dumps, deserializer=json.loads
    )
    assert changed is True and new_raw is not None
    assert len(json.loads(new_raw)) == 5

    # Appending scope-B child claiming scope-A digest at base=0 must be rejected.
    append_cross = [
        {
            "role": "assistant",
            "content": "bad-cross-scope",
            "_source_binding": {
                "scope": "scope-B",
                "persona_id": "cat",
                "complete": True,
                "base": 0,
                "base_digest": d_scope_a,
                "source_refs": [["m5", "r5"]],
            },
        }
    ]
    with pytest.raises(ValueError):
        sqlite_mod._prepare_append_phase1(
            raw,
            append_cross,
            use_digest_cas=True,
            serializer=json.dumps,
            deserializer=json.loads,
        )


def test_n1_iter_history_items_with_offsets_edge_cases():
    """Streaming offset parser handles escapes, brackets in strings, whitespace, empty, non-array."""
    # Empty array (> 1 MiB padded with whitespace)
    empty_big = " \n\t[" + (" " * 1_048_600) + "]\r\n "
    assert list(sqlite_mod._iter_history_items_with_offsets(empty_big, json.loads)) == []

    # Escaped quotes and brackets inside string content (> 1 MiB)
    tricky = [{"role": "user", "content": 'a]b[c\\"d,e\\nf ' + ("z" * 1_048_600)}, {"role": "assistant", "content": "ok"}]
    raw_tricky = "  " + json.dumps(tricky, ensure_ascii=False) + "  "
    got = list(sqlite_mod._iter_history_items_with_offsets(raw_tricky, json.loads))
    assert len(got) == 2
    assert json.loads(raw_tricky[got[0][1] : got[0][2]]) == tricky[0]
    assert json.loads(raw_tricky[got[1][1] : got[1][2]]) == tricky[1]

    # Non-array JSON falls back cleanly without yielding items.
    assert list(sqlite_mod._iter_history_items_with_offsets('{"k": 1}', json.loads)) == []


# ---------------------------------------------------------------------------
# N2-A: Multi-scope LRU=8 TurnSourceCacheBundle, ABA guard, invalidate, miss counters
# ---------------------------------------------------------------------------


def test_n2a_turn_source_bundle_multi_scope_lru_eviction_and_aba_invalidate():
    """A->B->A->B reuse, LRU=8 eviction, ABA stale rejection, and full invalidate replacement."""
    assert _MAX_TURN_SOURCE_BUNDLES == 8
    turn_ctx = CompanionTurnContext(
        persona_id="cat",
        owner_domain="owner",
        scope="scope-A",
        viewer_kind="owner_private",
        conversation_id="cid-1",
        auth_generation=1,
        scope_epoch=1,
        context_id=1,
        config_id=1,
    )
    key_a = (101, "scope-A")
    key_b = (101, "scope-B")
    b_a = TurnSourceCacheBundle(stamp=(1,), write_epoch=0, db_id=101, scope="scope-A")
    b_b = TurnSourceCacheBundle(stamp=(2,), write_epoch=0, db_id=101, scope="scope-B")
    turn_ctx.set_source_cache_bundle(key_a, b_a)
    turn_ctx.set_source_cache_bundle(key_b, b_b)

    # A -> B -> A -> B must return exact same objects without eviction.
    assert turn_ctx.get_source_cache_bundle(key_a) is b_a
    assert turn_ctx.get_source_cache_bundle(key_b) is b_b
    assert turn_ctx.get_source_cache_bundle(key_a) is b_a
    assert turn_ctx.get_source_cache_bundle(key_b) is b_b
    assert turn_ctx.is_current_source_bundle(key_a, b_a) is True
    assert turn_ctx.is_current_source_bundle(key_b, b_b) is True

    # Insert 7 more scopes (total 9 > LRU 8): b_a is oldest because b_b was touched last.
    for idx in range(7):
        k = (101, f"scope-extra-{idx}")
        turn_ctx.set_source_cache_bundle(
            k, TurnSourceCacheBundle(stamp=(idx + 10,), write_epoch=0, db_id=101, scope=k[1])
        )
    assert len(turn_ctx.source_cache_bundles) == 8
    assert turn_ctx.get_source_cache_bundle(key_a) is None
    assert turn_ctx.get_source_cache_bundle(key_b) is b_b

    # ABA replacement: stale reference rejected while old dict stays intact.
    b_b_old = b_b
    b_b_old.native_rows[("m1", "r1")] = "stale"
    b_b_new = TurnSourceCacheBundle(stamp=(99,), write_epoch=1, db_id=101, scope="scope-B")
    turn_ctx.set_source_cache_bundle(key_b, b_b_new)
    assert turn_ctx.is_current_source_bundle(key_b, b_b_old) is False
    assert turn_ctx.is_current_source_bundle(key_b, b_b_new) is True
    assert b_b_new.native_rows == {}
    assert b_b_old.native_rows == {("m1", "r1"): "stale"}

    # invalidate() replaces the entire OrderedDict instead of clearing in place.
    prev_map = turn_ctx.source_cache_bundles
    turn_ctx.invalidate("unit_test")
    assert turn_ctx.source_cache_bundles is not prev_map
    assert len(turn_ctx.source_cache_bundles) == 0
    assert turn_ctx.is_current_source_bundle(key_b, b_b_new) is False


@pytest.mark.asyncio
async def test_n2a_source_manager_multi_scope_isolation_in_shared_tx(tmp_path):
    """_acquire_turn_source_bundle isolates A and B bundles and reuses each inside one tx."""
    db = SQLiteDatabase(str(tmp_path / "n2a_multi_scope.db"))
    await db.initialize()
    try:
        sm = SourceManager(db)
        ctx = SimpleNamespace(
            companion_soul=None,
            companion_auth_generation=1,
            companion_configuration={},
            sources=sm,
        )
        sm.context = ctx
        ev = _HashableEvent()
        turn_ctx = ensure_companion_turn_context(ctx, ev)
        assert turn_ctx is not None
        tok = activate_companion_turn_context(turn_ctx)
        try:
            async with db.get_db() as session:
                await session.execute(text("BEGIN"))
                sm.share_source_validation_rows(session)
                _, b_a1 = await sm._acquire_turn_source_bundle(session, ev, "scope-A")
                _, b_b1 = await sm._acquire_turn_source_bundle(session, ev, "scope-B")
                _, b_a2 = await sm._acquire_turn_source_bundle(session, ev, "scope-A")
                _, b_b2 = await sm._acquire_turn_source_bundle(session, ev, "scope-B")
        finally:
            reset_companion_turn_context(tok)

        assert b_a1 is not None and b_b1 is not None
        assert b_a1 is not b_b1
        assert b_a2 is b_a1
        assert b_b2 is b_b1
        assert b_a1.scope == "scope-A"
        assert b_b1.scope == "scope-B"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_n2a_history_sanitized_int_miss_counters(tmp_path):
    """history.py miss counters emit pure ints with zero string/content leakage."""
    db = SQLiteDatabase(str(tmp_path / "n2a_miss.db"))
    await db.initialize()
    try:
        scope = "scope-secret-name"
        secret_text = "SUPER_SECRET_PRIVATE_CHAT_TEXT"
        rev1, h1, r1 = _make_source_rows(scope, "m1", text_body=secret_text)
        ext_ref, eh1, er1, eg1 = _make_ext_rows(
            scope,
            "cat",
            "ns_custom",
            "e1",
            payload_body={"kind": "ext", "secret": secret_text},
            origin_id="m1",
            origin_rev=rev1,
        )
        async with db.get_db() as session:
            session.add_all([h1, r1, eh1, er1, eg1])
            await session.commit()

        class _CustomPolicy:
            __module__ = "external.custom.plugin_policy"

            async def in_session(self, session, event, result, grant_view):
                return True

            def __call__(self, event, result, grant_view):
                return True

        prepared = SimpleNamespace(sources=(), current_id="cur_msg")

        # Case 1: custom_policy miss counter
        ctx1, _sources1, history_custom = _make_history_harness(
            db, scope=scope, ext_policies={"ns_custom": _CustomPolicy()}
        )
        b_ext = HistorySourceBinding(
            scope, "cat", (("m1", rev1),), True, external_refs=(ext_ref,)
        )
        msg_ext = Message(role="user", content=[TextPart(text=secret_text)])
        msg_ext._source_binding = b_ext
        ev1 = _HashableEvent(message_id="m_custom")
        ev1.set_extra("_companion_prepared", prepared)
        ev1.set_extra("_companion_conversation_id", "cid-miss")
        ensure_companion_turn_context(ctx1, ev1)
        t1, tok_t1 = begin_turn_timing(ev1, enabled=True)
        try:
            await history_custom._provider_view_uncached(
                ev1, [msg_ext], record_exposure=False
            )
            counters1 = dict(t1.counters)
        finally:
            current_turn_timing.reset(tok_t1)

        assert counters1.get("history_verified_memo_miss_custom_policy") == 1
        for k, v in counters1.items():
            assert type(v) is int, f"Non-int counter {k}: {v!r}"
            assert secret_text not in k
            assert scope not in k

        # Case 2: built-in cold -> warm -> auth_ver miss counters
        ctx2, _sources2, history_builtin = _make_history_harness(
            db, scope=scope, ext_policies={}
        )
        b_nat = HistorySourceBinding(scope, "cat", (("m1", rev1),), True)
        msg_nat = Message(role="user", content=[TextPart(text=secret_text)])
        msg_nat._source_binding = b_nat

        async def _run_builtin(mid: str) -> dict[str, int]:
            ev = _HashableEvent(message_id=mid)
            ev.set_extra("_companion_prepared", prepared)
            ev.set_extra("_companion_conversation_id", "cid-miss")
            ensure_companion_turn_context(ctx2, ev)
            t_cur, tok = begin_turn_timing(ev, enabled=True)
            try:
                await history_builtin._provider_view_uncached(
                    ev, [msg_nat], record_exposure=False
                )
                return dict(t_cur.counters)
            finally:
                current_turn_timing.reset(tok)

        c_cold = await _run_builtin("m_cold")
        assert c_cold.get("history_verified_memo_miss_cold") == 1
        assert all(type(v) is int for v in c_cold.values())

        c_warm = await _run_builtin("m_warm")
        assert c_warm.get("history_verified_native_hits", 0) >= 1
        assert "history_verified_memo_miss_cold" not in c_warm

        # Mutate DB authority stamp by updating source allowed -> triggers auth_ver miss
        async with db.get_db() as session:
            await session.execute(
                text("UPDATE source_heads SET allowed = 0 WHERE source_id = 'm1'")
            )
            await session.commit()
        async with db.get_db() as session:
            await session.execute(
                text("UPDATE source_heads SET allowed = 1 WHERE source_id = 'm1'")
            )
            await session.commit()

        c_auth = await _run_builtin("m_auth")
        assert c_auth.get("history_verified_memo_miss_auth_ver") == 1
        for k, v in c_auth.items():
            assert type(v) is int
            assert secret_text not in k
            assert scope not in k
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# N3-1: TurnTiming transport_meta, retry reset, wire_prefix & cache usage
# ---------------------------------------------------------------------------


def test_n31_turn_timing_transport_meta_validation_and_retry_reset():
    """transport_meta accepts valid cache fields, rejects invalid/negative, and reset preserves wire marks."""
    t = TurnTiming(turn_id="bn_n31_meta", enabled=True)
    t.mark_if_absent("t_wire", at_ns=100_000_000)
    t.mark_if_absent("t_pool_begin", at_ns=101_000_000)
    t.mark_if_absent("t_request_sent", at_ns=102_000_000)
    t.mark_if_absent("t_headers", at_ns=110_000_000)
    t.record_transport_meta(
        cached_tokens=512,
        prompt_tokens=1024,
        prefix_cache_hit=True,
        wire_prefix_baseline=True,
        wire_prefix_hash="abc123",
        wire_prefix_chars=4096,
        prefix_hash_drift=False,
        headers_wait_ms=8.5,
        pool_wait_ms=1.2,
        connection_reused=True,
        http_proto="HTTP/1.1",
        overwrite=True,
    )
    snap = t.summary()
    meta = snap["transport_meta"]
    assert meta["cached_tokens"] == 512
    assert meta["prompt_tokens"] == 1024
    assert meta["prefix_cache_hit"] is True
    assert meta["wire_prefix_baseline"] is True

    # Invalid types & negative integers must be ignored.
    t.record_transport_meta(
        cached_tokens=-5,
        prompt_tokens=True,  # bool must not pass as int
        prefix_cache_hit="yes",
        wire_prefix_baseline=1,
        overwrite=True,
    )
    meta_after_bad = t.summary()["transport_meta"]
    assert meta_after_bad["cached_tokens"] == 512
    assert meta_after_bad["prompt_tokens"] == 1024
    assert meta_after_bad["prefix_cache_hit"] is True
    assert meta_after_bad["wire_prefix_baseline"] is True

    # Fresh TurnTiming must never materialize a fake zero on negative ints.
    t_fresh = TurnTiming(turn_id="bn_n31_fresh_neg", enabled=True)
    t_fresh.record_transport_meta(cached_tokens=-1, prompt_tokens=-9, overwrite=True)
    fresh_meta = t_fresh.summary().get("transport_meta") or {}
    assert "cached_tokens" not in fresh_meta
    assert "prompt_tokens" not in fresh_meta

    # reset_transport_attempt clears per-attempt HTTP/content/usage marks
    # while strictly preserving t_wire & wire_prefix_*.
    t.mark_if_absent("t_first_content", at_ns=120_000_000)
    t.mark_if_absent("t_first_reasoning", at_ns=121_000_000)
    t.mark_if_absent("t_first_text", at_ns=122_000_000)
    t.mark_if_absent("t_first_tool", at_ns=123_000_000)
    t.mark_if_absent("t_first_sendable", at_ns=124_000_000)
    t.mark_if_absent("t_first_send", at_ns=125_000_000)
    t.record_transport_meta(first_content_kind="text", overwrite=True)
    t.reset_transport_attempt()
    assert t.get_milestone_ns("t_wire") == 100_000_000
    for cleared_ms in (
        "t_headers",
        "t_pool_begin",
        "t_request_sent",
        "t_first_content",
        "t_first_reasoning",
        "t_first_text",
        "t_first_tool",
        "t_first_sendable",
        "t_first_send",
    ):
        assert t.get_milestone_ns(cleared_ms) is None, f"{cleared_ms} was not cleared"
    meta_reset = t.summary()["transport_meta"]
    for cleared_key in (
        "headers_wait_ms",
        "pool_wait_ms",
        "connection_reused",
        "http_proto",
        "cached_tokens",
        "prompt_tokens",
        "prefix_cache_hit",
        "first_content_kind",
    ):
        assert cleared_key not in meta_reset, f"{cleared_key} was not cleared"
    assert meta_reset["wire_prefix_hash"] == "abc123"
    assert meta_reset["wire_prefix_chars"] == 4096
    assert meta_reset["wire_prefix_baseline"] is True
    assert meta_reset["prefix_hash_drift"] is False


def test_n31_openai_source_wire_prefix_baseline_and_cache_usage_telemetry():
    """wire_prefix_baseline transitions accurately; usage avoids fake zero on unknown."""
    provider = ProviderOpenAIOfficial.__new__(ProviderOpenAIOfficial)
    t = TurnTiming(turn_id="bn_n31_prefix", enabled=True)
    payloads = {
        "model": "gpt-test",
        "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
    }
    provider._record_wire_prefix_telemetry(payloads, "conv-1", t)
    m1 = t.summary()["transport_meta"]
    assert m1["wire_prefix_baseline"] is True
    assert m1["prefix_hash_drift"] is False
    h1 = m1["wire_prefix_hash"]

    provider._record_wire_prefix_telemetry(payloads, "conv-1", t)
    m2 = t.summary()["transport_meta"]
    assert m2["wire_prefix_baseline"] is False
    assert m2["prefix_hash_drift"] is False
    assert m2["wire_prefix_hash"] == h1

    payloads_changed = {
        "model": "gpt-test",
        "messages": [{"role": "system", "content": "CHANGED"}, {"role": "user", "content": "hi"}],
    }
    provider._record_wire_prefix_telemetry(payloads_changed, "conv-1", t)
    m3 = t.summary()["transport_meta"]
    assert m3["wire_prefix_baseline"] is False
    assert m3["prefix_hash_drift"] is True
    assert m3["wire_prefix_hash"] != h1

    # Usage unknown: must NOT write fake cached_tokens=0 or prefix_cache_hit=False.
    t_unk = TurnTiming(turn_id="bn_n31_unk", enabled=True)
    provider._record_cache_usage_telemetry(t_unk, {"prompt_tokens": 100})
    meta_unk = t_unk.summary().get("transport_meta") or {}
    assert meta_unk.get("prompt_tokens") == 100
    assert "cached_tokens" not in meta_unk
    assert "prefix_cache_hit" not in meta_unk

    # Explicit miss (cached_tokens=0) records False + 0.
    t_miss = TurnTiming(turn_id="bn_n31_miss", enabled=True)
    provider._record_cache_usage_telemetry(
        t_miss,
        {"prompt_tokens": 120, "prompt_tokens_details": {"cached_tokens": 0}},
    )
    meta_miss = t_miss.summary()["transport_meta"]
    assert meta_miss["prompt_tokens"] == 120
    assert meta_miss["cached_tokens"] == 0
    assert meta_miss["prefix_cache_hit"] is False

    # Hit with DeepSeek prompt_cache_miss_tokens synthesis when prompt_tokens omitted.
    t_hit = TurnTiming(turn_id="bn_n31_hit", enabled=True)
    provider._record_cache_usage_telemetry(
        t_hit,
        {"cached_tokens": 300, "prompt_cache_miss_tokens": 50},
    )
    meta_hit = t_hit.summary()["transport_meta"]
    assert meta_hit["prompt_tokens"] == 350
    assert meta_hit["cached_tokens"] == 300
    assert meta_hit["prefix_cache_hit"] is True


@pytest.mark.asyncio
async def test_n31_openai_retry_resets_headers_preserves_wire_and_records_stream_usage():
    """Retry path clears stale t_headers/headers_wait_ms while preserving t_wire & recording usage."""
    provider = ProviderOpenAIOfficial.__new__(ProviderOpenAIOfficial)
    provider.provider_config = {"model": "gpt-test", "api_key": "sk-test"}
    provider.client = SimpleNamespace(api_key="sk-test", with_options=lambda **_: provider.client)

    ev = _HashableEvent(message_id="m_retry")
    obs, tok_obs = begin_turn_timing(ev, enabled=True)
    obs.mark_if_absent("t_wire", at_ns=10_000)
    obs.mark_if_absent("t_headers", at_ns=25_000)
    obs.record_transport_meta(
        headers_wait_ms=15.0,
        wire_prefix_hash="wh_keep",
        wire_prefix_baseline=True,
        overwrite=True,
    )
    tok_cc = chat_completion_timing.set({"adapter_started": 0.0})
    try:
        # Directly verify the adapter's reset helper contract invoked on retry.
        provider._reset_obs_transport_attempt(obs)
        assert obs.get_milestone_ns("t_wire") == 10_000
        assert obs.get_milestone_ns("t_headers") is None
        meta = obs.summary()["transport_meta"]
        assert "headers_wait_ms" not in meta
        assert meta["wire_prefix_hash"] == "wh_keep"
        assert meta["wire_prefix_baseline"] is True

        # Streaming chunk usage extraction (hit) records sanitized counts.
        stream_usage = SimpleNamespace(
            model_dump=lambda: {
                "prompt_tokens": 900,
                "completion_tokens": 40,
                "prompt_tokens_details": {"cached_tokens": 640},
            }
        )
        provider._record_cache_usage_telemetry(obs, stream_usage)
        meta2 = obs.summary()["transport_meta"]
        assert meta2["prompt_tokens"] == 900
        assert meta2["cached_tokens"] == 640
        assert meta2["prefix_cache_hit"] is True
    finally:
        chat_completion_timing.reset(tok_cc)
        current_turn_timing.reset(tok_obs)


# ---------------------------------------------------------------------------
# N3-2: _Float64Vector, VectorMatrixSnapshot, semantic boundary & fallback
# ---------------------------------------------------------------------------


def test_n32_float64_vector_exact_precision_equality_and_immutability():
    """_Float64Vector keeps 17-digit IEEE-754 float64 precision, immutability, and strict bool eq."""
    rng = np.random.default_rng(20261229)
    raw_tuple = tuple(float(x) for x in rng.standard_normal(64))
    packed = _try_pack_float64(raw_tuple)
    assert isinstance(packed, _Float64Vector)
    assert packed.array.dtype == np.float64
    assert packed.array.flags.writeable is False
    assert len(packed) == 64
    assert packed.nbytes == 64 * 8

    # Zero-bit loss vs original tuple
    max_err = max(abs(a - b) for a, b in zip(packed, raw_tuple, strict=True))
    assert max_err < 1e-12
    assert max_err == 0.0

    # Strict Python tuple-compatible equality & hash semantics (P1 contract)
    eq_tuple = packed == raw_tuple
    eq_list = packed == list(raw_tuple)
    eq_self = packed == packed
    eq_other = packed == _try_pack_float64(raw_tuple)
    eq_bad_list = packed == ([1.0, "bad"] + [0.0] * 62)
    eq_bool_tuple = packed == ((True,) + raw_tuple[1:])
    eq_dict = packed == {"a": 1}
    eq_short = packed == raw_tuple[:-1]
    for flag in (
        eq_tuple,
        eq_list,
        eq_self,
        eq_other,
        eq_bad_list,
        eq_bool_tuple,
        eq_dict,
        eq_short,
    ):
        assert type(flag) is bool
    assert eq_tuple and eq_self and eq_other
    assert not eq_list  # tuple-semantic: never equal to list
    assert not eq_bool_tuple  # bool inside tuple must be rejected
    assert not eq_bad_list and not eq_dict and not eq_short
    assert hash(packed) == hash(raw_tuple)
    assert hash(packed) == hash(_try_pack_float64(raw_tuple))
    assert {packed: "ok"}[raw_tuple] == "ok"
    assert packed[1:4] == raw_tuple[1:4]
    assert type(packed[0]) is float
    assert packed.to_tuple() == raw_tuple
    assert json.loads(json.dumps(packed.tolist())) == list(raw_tuple)

    # Explicit bool / int / big-int tuple edge cases
    small = _try_pack_float64((1.0, 2.0, 3.0))
    assert (small == (1, 2, 3)) is True
    assert (small == (True, 2, 3)) is False
    assert (small == (10**23 + 1, 2, 3)) is False

    # Non-finite / zero / empty vectors fall back cleanly without packing.
    assert _try_pack_float64(()) == ()
    assert isinstance(_try_pack_float64((0.0, 0.0)), tuple)
    assert isinstance(_try_pack_float64((1.0, float("nan"))), tuple)
    assert isinstance(_try_pack_float64((1.0, float("inf"))), tuple)


def test_n32_matrix_snapshot_immutability_hot_hit_and_invalidation():
    """VectorMatrixSnapshot is write-protected, O(N) pointer-hit stable, and drops on invalidation."""
    idx = MemoryVectorIndex.__new__(MemoryVectorIndex)
    idx._closed = False
    idx._matrix_snapshots = __import__("collections").OrderedDict()
    idx._matrix_version = 0
    idx._vector_values_cache = {}
    idx._vector_cache_bytes = 0

    v1 = _try_pack_float64((1.0, 0.0, 0.0, 0.0))
    v2 = _try_pack_float64((0.0, 1.0, 0.0, 0.0))
    items = [
        {
            "memory_id": "m1",
            "memory_revision": "r1",
            "text_hash": "t1",
            "provider_id": "p1",
            "configuration_hash": "cfg1",
            "values": v1,
        },
        {
            "memory_id": "m2",
            "memory_revision": "r1",
            "text_hash": "t2",
            "provider_id": "p1",
            "configuration_hash": "cfg1",
            "values": v2,
        },
    ]
    snap1 = idx._update_matrix_snapshot(
        domain="dom1",
        kind="memory",
        provider_id="p1",
        configuration_hash="cfg1",
        dim=4,
        items=items,
    )
    assert snap1 is not None
    assert snap1.normalized.flags.writeable is False
    assert not hasattr(snap1, "values_refs")  # no strong ref retention (P2 #2)

    # Hot hit with identical values_refs returns exact same snapshot object.
    snap1_hot = idx._update_matrix_snapshot(
        domain="dom1",
        kind="memory",
        provider_id="p1",
        configuration_hash="cfg1",
        dim=4,
        items=items,
    )
    assert snap1_hot is snap1

    # Space isolation: wrong configuration_hash/provider_id/dim returns None.
    assert (
        idx.get_matrix_snapshot(
            "dom1", kind="memory", provider_id="p1", configuration_hash="cfg-other", dim=4
        )
        is None
    )
    assert (
        idx.get_matrix_snapshot(
            "dom1", kind="memory", provider_id="p2", configuration_hash="cfg1", dim=4
        )
        is None
    )
    assert (
        idx.get_matrix_snapshot(
            "dom1", kind="memory", provider_id="p1", configuration_hash="cfg1", dim=8
        )
        is None
    )

    # Revoking one item immediately replaces the snapshot.
    snap2 = idx._update_matrix_snapshot(
        domain="dom1",
        kind="memory",
        provider_id="p1",
        configuration_hash="cfg1",
        dim=4,
        items=[items[0]],
    )
    assert snap2 is not None and snap2 is not snap1
    assert len(snap2.keys) == 1
    assert snap2.keys == (("m1", "r1", "t1"),)

    # Empty items removes snapshot completely.
    snap3 = idx._update_matrix_snapshot(
        domain="dom1",
        kind="memory",
        provider_id="p1",
        configuration_hash="cfg1",
        dim=4,
        items=[],
    )
    assert snap3 is None
    assert (
        idx.get_matrix_snapshot(
            "dom1", kind="memory", provider_id="p1", configuration_hash="cfg1", dim=4
        )
        is None
    )

    # Cache stats account physical float64 + matrix bytes.
    idx._vector_values_cache[("dom1", "m1", "r1", "p1", "cfg1", "t1")] = (1, v1, 32 * 4)
    idx._vector_cache_bytes = 32 * 4
    idx._update_matrix_snapshot(
        domain="dom1",
        kind="memory",
        provider_id="p1",
        configuration_hash="cfg1",
        dim=4,
        items=[items[0]],
    )
    stats = idx.vector_cache_stats()
    assert stats["float64_vector_entries"] == 1
    assert stats["physical_nbytes"] == 32
    assert stats["matrix_buffer_bytes"] == 16
    assert stats["total_physical_nbytes"] == 48

    # _evict_cached_job synchronously invalidates referencing matrix snapshots (P2 #2).
    idx._vector_values_cache.clear()
    idx._vector_cache_bytes = 0
    idx._vector_values_cache[("dom1", "job_m1", "m1", "r1", "t1", "p1", "cfg1")] = (
        1,
        v1,
        32 * 4,
    )
    idx._vector_cache_bytes = 32 * 4
    idx._evict_cached_job("dom1", "job_m1")
    assert ("dom1", "job_m1", "m1", "r1", "t1", "p1", "cfg1") not in idx._vector_values_cache
    assert (
        idx.get_matrix_snapshot(
            "dom1", kind="memory", provider_id="p1", configuration_hash="cfg1", dim=4
        )
        is None
    )


@pytest.mark.asyncio
async def test_n32_semantic_matrix_scoring_boundary_exact_and_np_none_fallback():
    """semantic.py uses matrix scoring, refines threshold +- 1e-9 in float64, and falls back with np=None."""
    threshold = 0.5
    q_vec = _try_pack_float64((1.0, 0.0, 0.0, 0.0))
    # Construct unit vectors with cosine = 0.5 + 1e-9 (above) and 0.5 - 1e-9 (below).
    cos_above = threshold + 1e-9
    cos_below = threshold - 1e-9
    v_above = _try_pack_float64((cos_above, math.sqrt(1.0 - cos_above * cos_above), 0.0, 0.0))
    v_below = _try_pack_float64((cos_below, math.sqrt(1.0 - cos_below * cos_below), 0.0, 0.0))
    v_wrong_space = _try_pack_float64((1.0, 0.0, 0.0, 0.0))

    items = [
        {
            "memory_id": "m_above",
            "memory_revision": "r1",
            "text_hash": "t1",
            "provider_id": "p1",
            "configuration_hash": "fp-1",
            "values": v_above,
        },
        {
            "memory_id": "m_below",
            "memory_revision": "r1",
            "text_hash": "t2",
            "provider_id": "p1",
            "configuration_hash": "fp-1",
            "values": v_below,
        },
        {
            "memory_id": "m_other_space",
            "memory_revision": "r1",
            "text_hash": "t3",
            "provider_id": "p2",
            "configuration_hash": "fp-2",
            "values": v_wrong_space,
        },
    ]

    indexer = MemoryVectorIndex.__new__(MemoryVectorIndex)
    indexer._closed = False
    indexer._matrix_snapshots = __import__("collections").OrderedDict()
    indexer._matrix_version = 0
    indexer._update_matrix_snapshot(
        domain="dom_b",
        kind="memory",
        provider_id="p1",
        configuration_hash="fp-1",
        dim=4,
        items=items,
    )
    indexer.has_complete_vectors = AsyncMock(return_value=True)
    indexer.available = AsyncMock(return_value=items)

    async def _avail_many(*a, **kw):
        return items, []

    indexer.available_many = _avail_many
    indexer.authority = SimpleNamespace(domain=lambda _ev: "dom_b")
    indexer.context = SimpleNamespace(companion_notes=None)
    indexer.database = SimpleNamespace()

    fake_provider = object()
    vectors = SimpleNamespace(
        indexer=indexer,
        _closed=False,
        context=SimpleNamespace(
            companion=SimpleNamespace(domain=lambda _ev: "dom_b"),
            companion_notes=SimpleNamespace(current=lambda _ev: False),
            companion_configuration={},
        ),
        _route=lambda kind: (fake_provider, "fp-1", 5000) if kind == "embedding" else None,
        query=AsyncMock(
            return_value=SimpleNamespace(
                values=q_vec.to_tuple(),
                provider_id="p1",
                configuration_hash="fp-1",
            )
        ),
    )
    sem_cfg = {
        "embedding_score_threshold": threshold,
        "embedding_weight": 1.0,
        "embedding_top_k": 5,
    }
    ev = _HashableEvent(message_id="m_sem")
    t_sem, tok = begin_turn_timing(ev, enabled=True)
    try:
        _vec, scores = await memory_semantic_scores(
            ev,
            "query",
            vectors,
            sem_cfg,
            candidates={("m_above", "r1"), ("m_below", "r1"), ("m_other_space", "r1")},
        )
        counters = dict(t_sem.counters)
    finally:
        current_turn_timing.reset(tok)

    assert counters.get("iris_recall_matrix_hits", 0) == 2
    assert ("m_above", "r1") in scores
    assert ("m_below", "r1") not in scores
    assert ("m_other_space", "r1") not in scores

    # Fallback with np=None must produce exact same inclusion/exclusion result.
    with (
        patch.object(semantic_mod, "np", None),
        patch.object(vector_index_mod, "np", None),
    ):
        _vec_fb, scores_fb = await memory_semantic_scores(
            ev,
            "query",
            vectors,
            sem_cfg,
            candidates={("m_above", "r1"), ("m_below", "r1"), ("m_other_space", "r1")},
        )
    assert set(scores_fb.keys()) == {("m_above", "r1")}


def test_n32_vector_reads_f32_helpers_and_np_none_guard():
    """vector_reads.to_readonly_f32_vector and cosine_scores_f32 guard zero, NaN, mismatch, and np=None."""
    arr = vector_reads_mod.to_readonly_f32_vector((3.0, 4.0))
    assert arr is not None and arr.flags.writeable is False
    assert vector_reads_mod.to_readonly_f32_vector((0.0, 0.0)) is None
    assert vector_reads_mod.to_readonly_f32_vector((1.0, float("nan"))) is None

    mat = np.asarray([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    scores = vector_reads_mod.cosine_scores_f32(mat, (1.0, 0.0))
    assert scores is not None
    assert math.isclose(float(scores[0]), 1.0, abs_tol=1e-6)
    assert math.isclose(float(scores[1]), 0.0, abs_tol=1e-6)
    assert vector_reads_mod.cosine_scores_f32(mat, (1.0, 0.0, 0.0)) is None

    with patch.object(vector_reads_mod, "np", None):
        assert vector_reads_mod.to_readonly_f32_vector((1.0, 2.0)) is None
        assert vector_reads_mod.cosine_scores_f32(mat, (1.0, 0.0)) is None


# ---------------------------------------------------------------------------
# N2-B: Split native & replay authority stamps + counterexample closures
# ---------------------------------------------------------------------------


def _make_source_rows_with_deps(
    scope: str,
    mid: str,
    *,
    text_body: str,
    origin_sources: list[dict] | None = None,
    external_dependencies: list[dict] | None = None,
    sender_id: str = "owner_1",
    allowed: int = 1,
):
    payload: dict = {
        "message_id": mid,
        "sender_id": sender_id,
        "sender_name": "owner",
        "text": text_body,
        "occurred_at": 1767000000,
        "mentions": [],
        "reply_to": [],
        "assets": [],
        "source_kind": "platform_message",
        "native_input": {
            "version": 1,
            "components": [{"type": "text", "text": text_body}],
        },
    }
    if origin_sources is not None:
        payload["origin_sources"] = origin_sources
    if external_dependencies is not None:
        payload["external_dependencies"] = external_dependencies
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    rev = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    head = SourceHead(
        scope=scope,
        source_id=mid,
        revision=rev,
        allowed=allowed,
        conflicted=0,
    )
    revision = SourceRevision(
        scope=scope,
        source_id=mid,
        revision=rev,
        content=raw,
    )
    return rev, head, revision


async def _read_split_stamps(db: SQLiteDatabase) -> tuple[int, int, int]:
    async with db.get_db() as s:
        row = (
            await s.execute(
                text(
                    "SELECT "
                    "(SELECT version FROM _companion_authority_stamp WHERE id = 1), "
                    "(SELECT version FROM _companion_native_authority_stamp WHERE id = 1), "
                    "(SELECT version FROM _companion_replay_authority_stamp WHERE id = 1)"
                )
            )
        ).one()
        return int(row[0]), int(row[1]), int(row[2])


@pytest.mark.asyncio
async def test_n2b_split_stamp_tables_triggers_and_idempotent_upgrade(tmp_path):
    """47 triggers exist, both split stamp tables enforce CHECK(id=1), and upgrade is idempotent."""
    db = SQLiteDatabase(str(tmp_path / "n2b_init.db"))
    await db.initialize()
    try:
        async with db.get_db() as s:
            triggers = list(
                await s.scalars(
                    text(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'trigger' AND name LIKE 'tr_cas_%'"
                    )
                )
            )
            assert len(triggers) == 47
            for tbl in (
                "_companion_native_authority_stamp",
                "_companion_replay_authority_stamp",
            ):
                with pytest.raises(Exception):
                    await s.execute(
                        text(f"INSERT INTO {tbl} (id, version) VALUES (2, 0)")
                    )
                await s.rollback()

        before = await _read_split_stamps(db)
        async with db.engine.begin() as conn:
            await db._ensure_companion_authority_stamp(conn)
        after = await _read_split_stamps(db)
        assert after == before
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_n2b_regular_turn_writes_and_memory_invalidation_split(tmp_path):
    """Regular turn writes keep native+ext double-hit; memory INSERT drops ext_ok only."""
    db = SQLiteDatabase(str(tmp_path / "n2b_split.db"))
    await db.initialize()
    try:
        scope = "scope-n2b"
        rev1, h1, r1 = _make_source_rows(scope, "m1", text_body="tea note")
        ext_ref, eh1, er1, eg1 = _make_ext_rows(
            scope,
            "cat",
            "ns_builtin",
            "e1",
            payload_body={"kind": "ext", "v": 1},
            origin_id="m1",
            origin_rev=rev1,
        )
        async with db.get_db() as s:
            s.add_all([h1, r1, eh1, er1, eg1])
            await s.commit()

        class _BuiltinAllow:
            __module__ = "astrbot.core.companion.test_n2b"

            def __call__(self, event, result, grant_view):
                return True

            async def in_session(self, session, event, result, grant_view):
                return True

        ctx, _sources, history = _make_history_harness(
            db, scope=scope, ext_policies={"ns_builtin": _BuiltinAllow()}
        )
        prepared = SimpleNamespace(sources=(), current_id="cur_msg")
        b1 = HistorySourceBinding(
            scope, "cat", (("m1", rev1),), True, external_refs=(ext_ref,)
        )
        msg = Message(role="user", content=[TextPart(text="tea note")])
        msg._source_binding = b1

        async def _turn(mid: str) -> tuple[list, dict[str, int]]:
            ev = _HashableEvent(message_id=mid)
            ev.set_extra("_companion_prepared", prepared)
            ev.set_extra("_companion_conversation_id", "cid-n2b")
            ensure_companion_turn_context(ctx, ev)
            t_cur, tok = begin_turn_timing(ev, enabled=True)
            try:
                out = await history._provider_view_uncached(
                    ev, [msg], record_exposure=False
                )
                return out, dict(t_cur.counters)
            finally:
                current_turn_timing.reset(tok)

        out0, _c0 = await _turn("t0")
        assert len(out0) == 1
        g0, n0, rp0 = await _read_split_stamps(db)

        # Regular turn writes: exempt companion kinds + vector jobs + brand-new ext/first grant
        rev2, h2, r2 = _make_source_rows(scope, "m2", text_body="second")
        _e2_ref, eh2, er2, eg2 = _make_ext_rows(
            scope,
            "cat",
            "ns_builtin",
            "e2",
            payload_body={"kind": "ext", "v": 2},
            origin_id="m2",
            origin_rev=rev2,
        )
        async with db.get_db() as s:
            for k in (
                "reflection",
                "consolidation_turn",
                "life_entry",
                "memory_reviewed",
            ):
                await s.execute(
                    text(
                        "INSERT INTO companion_heads (domain, kind, entry_id, revision, allowed) "
                        "VALUES ('dom', :k, :eid, 1, 1)"
                    ),
                    {"k": k, "eid": f"id_{k}"},
                )
                await s.execute(
                    text(
                        "INSERT INTO companion_revisions "
                        "(domain, kind, entry_id, revision, payload, source_refs, created_at) "
                        "VALUES ('dom', :k, :eid, 1, '{}', '[]', 1.0)"
                    ),
                    {"k": k, "eid": f"id_{k}"},
                )
            await s.execute(
                text(
                    "INSERT INTO companion_vector_jobs "
                    '(domain, identity, memory_id, memory_revision, provider_id, '
                    'configuration_hash, text_hash, state, "values", created_at, updated_at) '
                    "VALUES ('dom', 'j1', 'mm1', 1, 'p1', 'cfg', 'th', 'complete', '[1.0]', 1.0, 1.0)"
                )
            )
            await s.execute(
                text(
                    "UPDATE companion_vector_jobs SET state = 'pending' "
                    "WHERE domain = 'dom' AND identity = 'j1'"
                )
            )
            await s.execute(
                text(
                    "DELETE FROM companion_vector_jobs "
                    "WHERE domain = 'dom' AND identity = 'j1'"
                )
            )
            s.add_all([h2, r2, eh2, er2, eg2])
            await s.commit()

        g1, n1, rp1 = await _read_split_stamps(db)
        assert g1 > g0
        assert n1 == n0
        assert rp1 == rp0

        out1, c1 = await _turn("t1")
        assert len(out1) == 1
        assert c1.get("history_verified_native_hits", 0) >= 1
        assert c1.get("history_verified_ext_hits", 0) >= 1

        # Insert companion_heads kind='memory' -> bumps replay ONLY, keeps native alive
        async with db.get_db() as s:
            await s.execute(
                text(
                    "INSERT INTO companion_heads (domain, kind, entry_id, revision, allowed) "
                    "VALUES ('dom', 'memory', 'mem_new', 1, 1)"
                )
            )
            await s.commit()
        g2, n2, rp2 = await _read_split_stamps(db)
        assert g2 > g1
        assert n2 == n1
        assert rp2 == rp1 + 1

        out2, c2 = await _turn("t2")
        assert len(out2) == 1
        assert c2.get("history_verified_native_hits", 0) >= 1
        assert c2.get("history_verified_ext_hits", 0) == 0
        assert c2.get("history_verified_memo_miss_replay_auth_ver") == 1
        assert all(type(v) is int for v in c2.values())

        # Native/persona/policy mutations bump BOTH native & replay
        for sql_stmt in (
            "INSERT INTO preferences (created_at, updated_at, scope, scope_id, key, value) "
            "VALUES (CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'global', 'g', 'policy_k', '\"v\"')",
            "INSERT INTO personas (created_at, updated_at, persona_id, system_prompt, sort_order) "
            "VALUES (CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'p_new', 'sys', 1)",
            "UPDATE source_heads SET allowed = 0 WHERE source_id = 'm1'",
        ):
            ga, na, rpa = await _read_split_stamps(db)
            async with db.get_db() as s:
                await s.execute(text(sql_stmt))
                await s.commit()
            gb, nb, rpb = await _read_split_stamps(db)
            assert gb > ga and nb > na and rpb > rpa

        out3, c3 = await _turn("t3")
        assert out3 == []
        assert c3.get("history_verified_native_hits", 0) == 0
        assert c3.get("history_verified_ext_hits", 0) == 0
        assert c3.get("history_verified_memo_miss_auth_ver") == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_n2b_counterexamples_and_legacy_db_fallback(tmp_path):
    """Closes CE#1 (native_ext_deps), CE#2 (2nd grant insert), and legacy unupgraded fallback."""
    db = SQLiteDatabase(str(tmp_path / "n2b_ce.db"))
    await db.initialize()
    try:
        scope = "scope-ce"
        # Pure native + external source + native depending on ext + child depending on that native
        rev_pure, h_pure, r_pure = _make_source_rows(scope, "m_pure", text_body="pure")
        rev_orig1, h_orig1, r_orig1 = _make_source_rows(
            scope, "m_orig_1", text_body="orig1"
        )
        rev_orig0, h_orig0, r_orig0 = _make_source_rows(
            scope, "m_orig_0", text_body="orig0"
        )
        e_dep_ref, eh_dep, er_dep, eg_dep = _make_ext_rows(
            scope,
            "cat",
            "ns_builtin",
            "e_dep",
            payload_body={"kind": "ext", "v": 1},
            origin_id="m_orig_1",
            origin_rev=rev_orig1,
        )
        rev_nat_ext, h_nat_ext, r_nat_ext = _make_source_rows_with_deps(
            scope,
            "m_nat_ext",
            text_body="nat_with_ext",
            external_dependencies=[
                {
                    "namespace": e_dep_ref.namespace,
                    "source_id": e_dep_ref.source_id,
                    "revision": e_dep_ref.revision,
                }
            ],
        )
        rev_nat_child, h_nat_child, r_nat_child = _make_source_rows_with_deps(
            scope,
            "m_nat_child",
            text_body="nat_child",
            origin_sources=[
                {
                    "message_id": "m_nat_ext",
                    "revision": rev_nat_ext,
                }
            ],
        )
        async with db.get_db() as s:
            s.add_all(
                [
                    h_pure,
                    r_pure,
                    h_orig1,
                    r_orig1,
                    h_orig0,
                    r_orig0,
                    eh_dep,
                    er_dep,
                    eg_dep,
                    h_nat_ext,
                    r_nat_ext,
                    h_nat_child,
                    r_nat_child,
                ]
            )
            await s.commit()

        class _SelectiveBuiltin:
            __module__ = "astrbot.core.companion.test_ce"
            grant_independent = True

            def __init__(self) -> None:
                self.deny_origin0 = False

            def __call__(self, event, result, grant_view):
                oid = (
                    grant_view.get("origin_id", "")
                    if isinstance(grant_view, dict)
                    else getattr(grant_view, "origin_id", "")
                )
                return not (self.deny_origin0 and oid == "m_orig_0")

            async def in_session(self, session, event, result, grant_view):
                return self(event, result, grant_view)

        policy = _SelectiveBuiltin()
        ctx, _sources, history = _make_history_harness(
            db, scope=scope, ext_policies={"ns_builtin": policy}
        )
        prepared = SimpleNamespace(sources=(), current_id="cur_msg")

        def _make_msg(refs, ext_refs=()):
            m = Message(role="user", content=[TextPart(text="ce")])
            m._source_binding = HistorySourceBinding(
                scope, "cat", tuple(refs), True, external_refs=tuple(ext_refs)
            )
            return m

        async def _run(msgs, mid: str):
            ev = _HashableEvent(message_id=mid)
            ev.set_extra("_companion_prepared", prepared)
            ev.set_extra("_companion_conversation_id", "cid-ce")
            ensure_companion_turn_context(ctx, ev)
            t_cur, tok = begin_turn_timing(ev, enabled=True)
            try:
                out = await history._provider_view_uncached(
                    ev, msgs, record_exposure=False
                )
                return out, dict(t_cur.counters)
            finally:
                current_turn_timing.reset(tok)

        # Warm CE#1 + pure + ext
        msgs_ce1 = [
            _make_msg([("m_pure", rev_pure)]),
            _make_msg([("m_nat_child", rev_nat_child)]),
            _make_msg([("m_orig_1", rev_orig1)], [e_dep_ref]),
        ]
        out_warm, _ = await _run(msgs_ce1, "ce_warm")
        assert len(out_warm) == 3

        # Verify m_nat_child and m_nat_ext were excluded from native_ok memo
        memo = next(iter(history._verified_ref_memos.values()))
        assert ("m_pure", rev_pure) in memo.native_ok
        assert ("m_nat_child", rev_nat_child) not in memo.native_ok
        assert ("m_nat_ext", rev_nat_ext) not in memo.native_ok

        # CE#2: insert 2nd grant with lexicographically smaller origin_id='m_orig_0'
        policy.deny_origin0 = True
        g_before, n_before, rp_before = await _read_split_stamps(db)
        async with db.get_db() as s:
            s.add(
                ExternalSourceGrant(
                    scope=scope,
                    persona_id="cat",
                    namespace=e_dep_ref.namespace,
                    source_id=e_dep_ref.source_id,
                    source_revision=e_dep_ref.revision,
                    origin_id="m_orig_0",
                    origin_revision=rev_orig0,
                    granted_by="owner_1",
                )
            )
            await s.commit()
        g_after, n_after, rp_after = await _read_split_stamps(db)
        assert g_after > g_before and n_after == n_before and rp_after == rp_before + 1

        out_ce2, c_ce2 = await _run(
            [_make_msg([("m_orig_1", rev_orig1)], [e_dep_ref])], "ce2_check"
        )
        assert out_ce2 == []
        assert c_ce2.get("history_verified_ext_hits", 0) == 0

        # CE#1 revocation: revoke e_dep -> m_nat_child MUST be rejected immediately
        async with db.get_db() as s:
            await s.execute(
                text("UPDATE external_source_heads SET allowed = 0 WHERE source_id = 'e_dep'")
            )
            await s.commit()
        out_ce1_after, _ = await _run(
            [_make_msg([("m_nat_child", rev_nat_child)])], "ce1_check"
        )
        assert out_ce1_after == []

        # Legacy un-upgraded DB fallback: dropping split tables falls back to global_ver
        async with db.get_db() as s:
            await s.execute(text("DROP TABLE _companion_native_authority_stamp"))
            await s.execute(text("DROP TABLE _companion_replay_authority_stamp"))
            await s.commit()
        async with db.get_db() as s:
            vers = await history._verified_authority_version(s)
        assert vers is not None
        assert vers[0] == vers[1] == vers[2]
        assert history._verified_native_stamp_ok is False
        assert history._verified_replay_stamp_ok is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_n2b_preflight_20pair_interleaved_ab_speedup(tmp_path):
    """20-pair interleaved A/B verifies identical output & faster warm preflight after exempt writes."""
    db = SQLiteDatabase(str(tmp_path / "n2b_ab.db"))
    await db.initialize()
    try:
        scope = "scope-ab"
        rows = []
        refs = []
        ext_refs = []
        for i in range(40):
            rev, h, r = _make_source_rows(scope, f"ab_m{i}", text_body=f"body-{i}")
            rows.extend([h, r])
            refs.append((f"ab_m{i}", rev))
            if i < 20:
                eref, eh, er, eg = _make_ext_rows(
                    scope,
                    "cat",
                    "ns_builtin",
                    f"ab_e{i}",
                    payload_body={"kind": "ext", "i": i},
                    origin_id=f"ab_m{i}",
                    origin_rev=rev,
                )
                rows.extend([eh, er, eg])
                ext_refs.append(eref)
        async with db.get_db() as s:
            s.add_all(rows)
            await s.commit()

        class _AllowAll:
            __module__ = "astrbot.core.companion.test_ab"

            def __call__(self, event, result, grant_view):
                return True

            async def in_session(self, session, event, result, grant_view):
                return True

        ctx, _sources, history = _make_history_harness(
            db, scope=scope, ext_policies={"ns_builtin": _AllowAll()}
        )
        prepared = SimpleNamespace(sources=(), current_id="cur_msg")
        msg = Message(role="user", content=[TextPart(text="ab")])
        msg._source_binding = HistorySourceBinding(
            scope, "cat", tuple(refs), True, external_refs=tuple(ext_refs)
        )

        async def _run_once(mid: str) -> tuple[int, float, dict[str, int]]:
            ev = _HashableEvent(message_id=mid)
            ev.set_extra("_companion_prepared", prepared)
            ev.set_extra("_companion_conversation_id", "cid-ab")
            ensure_companion_turn_context(ctx, ev)
            t_cur, tok = begin_turn_timing(ev, enabled=True)
            t0 = time.perf_counter()
            try:
                out = await history._provider_view_uncached(
                    ev, [msg], record_exposure=False
                )
            finally:
                dt = (time.perf_counter() - t0) * 1000.0
                current_turn_timing.reset(tok)
            return len(out), dt, dict(t_cur.counters)

        # Warm memo once, then perform 20 interleaved cold vs exempt-write-warm pairs.
        n_init, _, _ = await _run_once("ab_init")
        assert n_init == 1
        cold_ms: list[float] = []
        warm_ms: list[float] = []
        for idx in range(20):
            # Exempt write simulates normal turn activity (reflection + vector job).
            async with db.get_db() as s:
                await s.execute(
                    text(
                        "INSERT INTO companion_heads (domain, kind, entry_id, revision, allowed) "
                        "VALUES ('dom', 'reflection', :eid, 1, 1)"
                    ),
                    {"eid": f"ref_{idx}"},
                )
                await s.commit()
            w_len, w_dt, w_cnt = await _run_once(f"ab_w_{idx}")
            assert w_len == 1
            assert w_cnt.get("history_verified_native_hits", 0) == 40
            assert w_cnt.get("history_verified_ext_hits", 0) == 20
            warm_ms.append(w_dt)

            # Cold baseline: clear memo to simulate pre-N2-B auth_ver invalidation.
            history._verified_ref_memos.clear()
            c_len, c_dt, _ = await _run_once(f"ab_c_{idx}")
            assert c_len == 1
            cold_ms.append(c_dt)

        cold_med = sorted(cold_ms)[len(cold_ms) // 2]
        warm_med = sorted(warm_ms)[len(warm_ms) // 2]
        assert warm_med < cold_med, f"Expected warm < cold: {warm_med:.2f} vs {cold_med:.2f}"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Phase 3: Zero-copy append, REPLAY_STAMP denoising, memory caps, vkeys/tx caches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_zerocopy_append_non_bmp_trailing_ws_and_cas_fallback(tmp_path):
    """Zero-copy append handles >1 MiB non-BMP emoji + trailing whitespace, low peak, and CAS fallback."""
    db = SQLiteDatabase(str(tmp_path / "p3_zc.db"))
    await db.initialize()
    try:
        cid = "cid-zc-p3"
        # Build >1 MiB history containing non-BMP emoji 0x1f913 (UCS-4 trigger) + trailing whitespace
        pad = "字" * 2000 + "\U0001f913"
        init_msgs = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"m-{i}-{pad}"}
            for i in range(200)
        ]
        raw_init = json.dumps(init_msgs, ensure_ascii=False, separators=(",", ":")) + "   \n"
        assert len(raw_init.encode("utf-8")) > 1_048_576
        async with db.get_db() as s:
            await s.execute(
                text(
                    "INSERT INTO conversations "
                    "(platform_id, user_id, conversation_id, content, title, persona_id, token_usage, created_at, updated_at) "
                    "VALUES ('aiocqhttp', 'u1', :cid, :content, 't', 'cat', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"cid": cid, "content": raw_init},
            )
            await s.commit()

        # Round 1 (cold): populates _APPEND_SUMMARY_CACHE
        m1 = [{"role": "user", "content": "round-1-\U0001f98a"}]
        assert await db.append_conversation_messages(cid, m1, expected_user_id="u1") is True

        # Rounds 2 & 3 (hot zero-copy): low tracemalloc peak + byte-exact emoji roundtrip
        m2 = [{"role": "assistant", "content": "round-2-\U0001f913"}]
        m3 = [{"role": "user", "content": "round-3-\U0001f680"}]
        tracemalloc.start()
        try:
            assert await db.append_conversation_messages(cid, m2, expected_user_id="u1") is True
            assert await db.append_conversation_messages(cid, m3, expected_user_id="u1") is True
            _cur, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak < 32 * 1024 * 1024, f"Zero-copy peak too high: {peak / 1e6:.2f} MB"
        async with db.get_db() as s:
            stored = (
                await s.execute(
                    text("SELECT content FROM conversations WHERE conversation_id = :cid"),
                    {"cid": cid},
                )
            ).scalar_one()
        parsed = json.loads(stored)
        assert parsed == init_msgs + m1 + m2 + m3
        assert parsed[-3]["content"] == "round-1-\U0001f98a"
        assert parsed[-2]["content"] == "round-2-\U0001f913"
        assert parsed[-1]["content"] == "round-3-\U0001f680"

        # Simulate out-of-band modification (CAS stale summary) -> must safely fall back
        mutated = init_msgs + m1 + m2 + m3 + [{"role": "assistant", "content": "oob-\U0001f913"}]
        async with db.get_db() as s:
            await s.execute(
                text("UPDATE conversations SET content = :c WHERE conversation_id = :cid"),
                {"c": json.dumps(mutated, ensure_ascii=False, separators=(",", ":")), "cid": cid},
            )
            await s.commit()
        m4 = [{"role": "user", "content": "after-oob"}]
        assert await db.append_conversation_messages(cid, m4, expected_user_id="u1") is True
        async with db.get_db() as s:
            final_raw = (
                await s.execute(
                    text("SELECT content FROM conversations WHERE conversation_id = :cid"),
                    {"cid": cid},
                )
            ).scalar_one()
        assert json.loads(final_raw) == mutated + m4
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p3_replay_stamp_life_state_and_fail_closed_duplicate_grants(tmp_path):
    """life_state allowed=1 I/U and non-independent 2nd grants stay exempt; others fail closed."""
    db = SQLiteDatabase(str(tmp_path / "p3_triggers.db"))
    await db.initialize()
    try:
        # life_state INSERT + allowed=1 UPDATE exempt from replay
        g0, n0, rp0 = await _read_split_stamps(db)
        async with db.get_db() as s:
            await s.execute(
                text(
                    "INSERT INTO companion_heads (domain, kind, entry_id, revision, allowed) "
                    "VALUES ('dom', 'life_state', 'ls1', 1, 1)"
                )
            )
            await s.execute(
                text(
                    "INSERT INTO companion_revisions "
                    "(domain, kind, entry_id, revision, payload, source_refs, created_at) "
                    "VALUES ('dom', 'life_state', 'ls1', 1, '{}', '[]', 1.0)"
                )
            )
            await s.execute(
                text(
                    "UPDATE companion_heads SET revision = 2 "
                    "WHERE domain = 'dom' AND kind = 'life_state' AND entry_id = 'ls1'"
                )
            )
            await s.commit()
        g1, n1, rp1 = await _read_split_stamps(db)
        assert g1 > g0 and n1 == n0 and rp1 == rp0

        # life_state allowed=0, cross-kind UPDATE, and DELETE must bump replay
        for stmt in (
            "UPDATE companion_heads SET allowed = 0 WHERE domain='dom' AND kind='life_state' AND entry_id='ls1'",
            "UPDATE companion_heads SET allowed = 1 WHERE domain='dom' AND kind='life_state' AND entry_id='ls1'",
            "UPDATE companion_heads SET kind = 'memory' WHERE domain='dom' AND kind='life_state' AND entry_id='ls1'",
            "DELETE FROM companion_heads WHERE domain='dom' AND kind='memory' AND entry_id='ls1'",
        ):
            ga, na, rpa = await _read_split_stamps(db)
            async with db.get_db() as s:
                await s.execute(text(stmt))
                await s.commit()
            gb, nb, rpb = await _read_split_stamps(db)
            assert gb > ga and nb == na and rpb == rpa + 1

        # 2nd grant INSERT: exempt for qzone/qzone_feed/meme, fail-closed for all others
        async def _grant_delta(ns: str, origin_id: str) -> tuple[int, int, int]:
            ga, na, rpa = await _read_split_stamps(db)
            async with db.get_db() as s:
                await s.execute(
                    text(
                        "INSERT INTO external_source_grants "
                        "(scope, namespace, source_id, persona_id, origin_id, origin_revision, granted_by, source_revision) "
                        "VALUES ('sc', :ns, 'sid', 'cat', :oid, 'r1', 'owner', 'sr1')"
                    ),
                    {"ns": ns, "oid": origin_id},
                )
                await s.commit()
            gb, nb, rpb = await _read_split_stamps(db)
            return gb - ga, nb - na, rpb - rpa

        for exempt_ns in ("qzone", "qzone_feed", "meme"):
            assert await _grant_delta(exempt_ns, "o_first") == (1, 0, 0)
            assert await _grant_delta(exempt_ns, "o_second") == (1, 0, 0)

        for strict_ns in (
            "companion_memory",
            "companion_desk_note",
            "retained_soul_state",
            "ns_builtin",
        ):
            assert await _grant_delta(strict_ns, "o_first") == (1, 0, 0)
            assert await _grant_delta(strict_ns, "o_second") == (1, 0, 1)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p3_memory_caps_and_weakref_gc_contracts(tmp_path):
    """Covers internal stats GC, shared_preferences dirty-safe LRU, vector/mcp/stat caps."""
    from astrbot.core.agent.mcp_client import _MAX_SERVER_ERRLOGS, MCPClient
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
        _build_internal_agent_stats_snapshot,
    )
    from astrbot.core.utils.shared_preferences import (
        _CACHE_MAX_ENTRIES,
        SharedPreferences,
    )
    from astrbot.dashboard.services.stat_service import _PROVIDER_TOKEN_STATS_CACHE_MAX

    # 1. internal.py stats snapshot holds ZERO strong refs to event/req/agent_runner/final_resp
    class _Obj:
        pass

    ev = _Obj()
    ev.unified_msg_origin = "aiocqhttp:FriendMessage:u1"
    ev.qq_timing_id = "tid-1"
    ev.get_extra = lambda k=None, d=None: d
    ev.get_message_type = lambda: MessageType.FRIEND_MESSAGE
    ev.get_sender_id = lambda: "u1"
    ev.get_group_id = lambda: ""

    req = _Obj()
    req.conversation = SimpleNamespace(cid="cid-gc")
    req.contexts = ["x" * 1024 * 1024]

    runner = _Obj()
    runner.provider = SimpleNamespace(
        provider_config={"id": "p1", "type": "openai", "model": "m1"},
        get_model=lambda: "m1",
        meta=lambda: SimpleNamespace(id="p1", type="openai", model="m1"),
    )
    runner.stats = SimpleNamespace(
        start_time=1.0,
        end_time=2.0,
        time_to_first_token=1.2,
        token_usage=SimpleNamespace(input_other=10, input_cached=5, output=3),
    )
    final_resp = _Obj()
    final_resp.usage = None
    final_resp.role = "assistant"
    final_resp.result_chain = None

    w_ev, w_req, w_run, w_resp = (
        weakref.ref(ev),
        weakref.ref(req),
        weakref.ref(runner),
        weakref.ref(final_resp),
    )
    snap = _build_internal_agent_stats_snapshot(ev, req, runner, final_resp)
    del ev, req, runner, final_resp
    gc.collect()
    assert snap is None or isinstance(snap, dict)
    assert w_ev() is None and w_req() is None and w_run() is None and w_resp() is None

    # 2. shared_preferences dirty writes protected before flush, LRU=512 after flush
    import warnings

    assert _CACHE_MAX_ENTRIES == 512
    sp_db = SQLiteDatabase(str(tmp_path / "sp_p3.db"))
    await sp_db.initialize()
    try:
        sp = SharedPreferences(
            db_helper=sp_db, json_storage_path=str(tmp_path / "sp_p3.json")
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            for i in range(600):
                sp.put(f"k{i}", i, scope="global", scope_id="g")
        assert len(sp._cache) == 600
        await sp.initialize()
        await sp.flush()
        assert len(sp._cache) <= _CACHE_MAX_ENTRIES
        assert ("global", "g", "k599") in sp._cache
        assert ("global", "g", "k0") not in sp._cache
        # Evicted key must still be durably readable from SQLite (zero data loss).
        assert await sp.get_async("global", "g", "k0") == 0
        assert not sp._dirty_write_counts
    finally:
        await sp_db.close()

    # 3. vector_index matrix snapshot caps (12 spaces, 32 MiB)
    assert vector_index_mod._MATRIX_SNAPSHOTS_MAX == 12
    assert vector_index_mod._MATRIX_SNAPSHOTS_MAX_BYTES == 32 * 1024 * 1024
    idx = MemoryVectorIndex.__new__(MemoryVectorIndex)
    idx._closed = False
    idx._matrix_snapshots = __import__("collections").OrderedDict()
    idx._matrix_snapshots_bytes = 0
    idx._matrix_version = 0
    vec = _try_pack_float64((1.0, 0.0, 0.0, 0.0))
    for i in range(15):
        idx._update_matrix_snapshot(
            domain=f"d{i}",
            kind="memory",
            provider_id="p1",
            configuration_hash="cfg",
            dim=4,
            items=[
                {
                    "memory_id": f"m{i}",
                    "memory_revision": "r1",
                    "text_hash": "t1",
                    "provider_id": "p1",
                    "configuration_hash": "cfg",
                    "values": vec,
                }
            ],
        )
    assert len(idx._matrix_snapshots) == 12
    assert idx.get_matrix_snapshot("d0", provider_id="p1", configuration_hash="cfg", dim=4) is None
    assert idx.get_matrix_snapshot("d14", provider_id="p1", configuration_hash="cfg", dim=4) is not None

    # 4. mcp_client server_errlogs bounded to 500
    assert _MAX_SERVER_ERRLOGS == 500
    client = MCPClient.__new__(MCPClient)
    client.server_errlogs = []
    for i in range(650):
        client._append_server_errlog(f"err-{i}")
    assert len(client.server_errlogs) == 500
    assert client.server_errlogs[0] == "err-150"
    assert client.server_errlogs[-1] == "err-649"

    # 5. stat_service provider token stats cache cap
    assert _PROVIDER_TOKEN_STATS_CACHE_MAX == 32


@pytest.mark.asyncio
async def test_p3_verified_vkeys_cycle_and_tx_scoped_mr_caches():
    """verified_vkeys preserves exact cycle keys; mr caches stay strictly inside session.info."""
    from astrbot.core.companion.memory_references import MemoryReferences

    sample_checks = (
        (
            "companion_memory",
            None,
            "sc",
            "cat",
            {"source_id": "ext1", "revision": "rev1"},
            {"origin_id": "orig1", "origin_revision": "orev1"},
        ),
    )
    vkeys = SourceManager._extract_visiting_keys(sample_checks)
    assert ("companion_memory", "ext1", "rev1") in vkeys
    assert ("platform", "orig1", "orev1") in vkeys
    assert SourceManager._extract_visiting_keys(()) == frozenset()

    # MemoryReferences caches live strictly inside session.info (isolated per transaction)
    class _FakeTx:
        pass

    class _FakeSession:
        def __init__(self, tx):
            self.info = {}
            self.sync_session = SimpleNamespace(get_transaction=lambda: tx)

    s1 = _FakeSession(_FakeTx())
    s2 = _FakeSession(_FakeTx())
    SourceManager.share_source_validation_rows(s1)
    SourceManager.share_source_validation_rows(s2)
    c1 = SourceManager.source_validation_rows(s1, "derivation_invalidation")
    c2 = SourceManager.source_validation_rows(s2, "derivation_invalidation")
    assert c1 is not None and c2 is not None and c1 is not c2
    c1[("d", "k", "id", "hr", "r")] = True
    assert ("d", "k", "id", "hr", "r") not in c2
    assert hasattr(MemoryReferences, "_replay_lineage_allowed")
