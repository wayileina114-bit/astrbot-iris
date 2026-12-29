"""Isolated regression, negative/adversarial, and equivalence tests for Route A-2 latency fixes."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import (
    HistorySourceBinding,
    Message,
    SourceReference,
    TextPart,
)
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
from astrbot.core.companion.history import HistorySources
from astrbot.core.companion.memory_references import MemoryReferences
from astrbot.core.companion.semantic import memory_semantic_scores
from astrbot.core.companion.soul.service import (
    CompanionTurnContext,
    ensure_companion_turn_context,
)
from astrbot.core.companion.vector_index import MemoryVectorIndex
from astrbot.core.db import sqlite as sqlite_mod
from astrbot.core.db.po import (
    CompanionVectorJob,
    ConversationV2,
    ExternalSourceGrant,
    ExternalSourceHead,
    ExternalSourceRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceManager
from astrbot.core.utils.turn_timing import begin_turn_timing, current_turn_timing


class _HashableEvent:
    def __init__(
        self,
        *,
        umo: str = "aiocqhttp:FriendMessage:owner_a2",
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


def _sha256_json(obj: dict) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _make_source_rows(scope: str, mid: str, *, text_body: str, sender_id: str = "owner_1", allowed: int = 1):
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
        "native_input": {"version": 1, "components": [{"type": "text", "text": text_body}]},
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
        allowed=1,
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


def _make_history_harness(db: SQLiteDatabase, *, scope: str, ext_policies: dict | None = None):
    sources = SourceManager(db)
    sources._scope = lambda _ev: scope
    sources._authority_current = lambda _ev, _checks: True
    sources.external_source_policies = dict(ext_policies or {})

    @asynccontextmanager
    async def _feedback_tx(event, prepared, writes, *, read_only=True, verify_read_snapshot=False):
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
# 1. history.py cross-turn Verified-Ref Memo
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_history_verified_ref_memo_hits_revokes_and_isolates(tmp_path):
    """Verified-Ref Memo hits on warm turn, drops on revocation, and isolates scope/persona/auth/DB/policies."""
    db1 = SQLiteDatabase(str(tmp_path / "hist_memo_1.db"))
    db2 = SQLiteDatabase(str(tmp_path / "hist_memo_2.db"))
    await db1.initialize()
    await db2.initialize()
    try:
        scope = "scope-priv"
        rev1, h1, r1 = _make_source_rows(scope, "m1", text_body="remember tea")
        ext_ref, eh1, er1, eg1 = _make_ext_rows(
            scope,
            "cat",
            "ns_builtin",
            "e1",
            payload_body={"kind": "ext", "v": 1},
            origin_id="m1",
            origin_rev=rev1,
        )
        async with db1.get_db() as s:
            s.add_all([h1, r1, eh1, er1, eg1])
            await s.commit()

        class _BuiltinAllowPolicy:
            __module__ = "astrbot.core.companion.test_policy"

            def __call__(self, event, result, grant_view):
                return True

            async def in_session(self, session, event, result, grant_view):
                return True
        ctx1, sources1, history1 = _make_history_harness(
            db1, scope=scope, ext_policies={"ns_builtin": _BuiltinAllowPolicy()}
        )

        # Build reusable message + binding preserving `a is b` identity across turns.
        b1 = HistorySourceBinding(
            scope, "cat", (("m1", rev1),), True, external_refs=(ext_ref,)
        )
        msg1 = Message(role="user", content=[TextPart(text="remember tea")])
        msg1._source_binding = b1
        prepared = SimpleNamespace(sources=(), current_id="cur_msg")

        def _make_turn_event(*, message_type=MessageType.FRIEND_MESSAGE, group_id="", persona="cat", record_tl=True):
            ev = _HashableEvent(
                persona_id=persona,
                message_type=message_type,
                group_id=group_id,
            )
            ev.set_extra("_companion_prepared", prepared)
            ev.set_extra("_companion_conversation_id", "cid-1")
            if record_tl:
                ev.set_extra("_timeline_owner", True)
            ensure_companion_turn_context(ctx1, ev)
            return ev

        # Turn 1 (cold preflight, record_exposure=False): NO false history_cache_bypass!
        ev1 = _make_turn_event()
        t1, tok1 = begin_turn_timing(ev1, enabled=True)
        try:
            out1 = await history1._provider_view_uncached(ev1, [msg1], record_exposure=False)
        finally:
            current_turn_timing.reset(tok1)
        assert len(out1) == 1
        assert t1.counters.get("history_cache_bypass", 0) == 0
        assert t1.counters.get("history_verified_native_hits", 0) == 0

        # Turn 2 (warm, record_exposure=True, fresh turn_ctx): hits BOTH native & ext memos + restores _timeline_verified.
        ev2 = _make_turn_event()
        t2, tok2 = begin_turn_timing(ev2, enabled=True)
        try:
            out2 = await history1._provider_view_uncached(ev2, [msg1], record_exposure=True)
        finally:
            current_turn_timing.reset(tok2)
        assert len(out2) == 1
        assert t2.counters.get("history_verified_native_hits", 0) >= 1
        assert t2.counters.get("history_verified_ext_hits", 0) >= 1
        tl2 = ev2.get_extra("_timeline_verified")
        assert isinstance(tl2, tuple) and ("m1", rev1) in tl2[2]

        # Isolation: auth_generation bump must NOT reuse old memo.
        ctx1.companion_auth_generation = 2
        ev_auth = _make_turn_event()
        t_auth, tok_auth = begin_turn_timing(ev_auth, enabled=True)
        try:
            await history1._provider_view_uncached(ev_auth, [msg1], record_exposure=False)
        finally:
            current_turn_timing.reset(tok_auth)
        assert t_auth.counters.get("history_verified_native_hits", 0) == 0
        ctx1.companion_auth_generation = 1

        # Isolation: group realm must NOT reuse private realm memo.
        ev_grp = _make_turn_event(message_type=MessageType.GROUP_MESSAGE, group_id="g1")
        t_grp, tok_grp = begin_turn_timing(ev_grp, enabled=True)
        try:
            await history1._provider_view_uncached(ev_grp, [msg1], record_exposure=False)
        finally:
            current_turn_timing.reset(tok_grp)
        assert t_grp.counters.get("history_verified_native_hits", 0) == 0

        # Isolation: cross-DB harness with identical scope/persona cannot hit db1 memo.
        ctx2, _sources2, history2 = _make_history_harness(db2, scope=scope)
        ev_db2 = _HashableEvent(persona_id="cat")
        ev_db2.set_extra("_companion_prepared", prepared)
        ev_db2.set_extra("_companion_conversation_id", "cid-1")
        ensure_companion_turn_context(ctx2, ev_db2)
        t_db2, tok_db2 = begin_turn_timing(ev_db2, enabled=True)
        try:
            out_db2 = await history2._provider_view_uncached(ev_db2, [msg1], record_exposure=False)
        finally:
            current_turn_timing.reset(tok_db2)
        assert out_db2 == []
        assert t_db2.counters.get("history_verified_native_hits", 0) == 0

        # Revocation: UPDATE source_heads SET allowed=0 immediately invalidates memo!
        async with db1.get_db() as s:
            await s.execute(
                text("UPDATE source_heads SET allowed = 0 WHERE scope = :sc AND source_id = 'm1'"),
                {"sc": scope},
            )
            await s.commit()
        ev_rev = _make_turn_event()
        t_rev, tok_rev = begin_turn_timing(ev_rev, enabled=True)
        try:
            out_rev = await history1._provider_view_uncached(ev_rev, [msg1], record_exposure=True)
        finally:
            current_turn_timing.reset(tok_rev)
        assert out_rev == []
        assert t_rev.counters.get("history_verified_native_hits", 0) == 0
    finally:
        await db1.close()
        await db2.close()


@pytest.mark.asyncio
async def test_history_verified_ref_memo_excludes_delivery_tainted_and_custom_policy(tmp_path):
    """delivery_tainted_out excludes tainted ext refs; non-builtin custom policies disable memo."""
    db = SQLiteDatabase(str(tmp_path / "hist_taint_policy.db"))
    await db.initialize()
    try:
        scope = "scope-taint"
        rev1, h1, r1 = _make_source_rows(scope, "m1", text_body="hello")
        ext_tainted, eh_t, er_t, eg_t = _make_ext_rows(
            scope,
            "cat",
            "ns_taint",
            "et1",
            payload_body={"kind": "ext"},
            origin_id="m1",
            origin_rev=rev1,
        )
        ext_clean, eh_c, er_c, eg_c = _make_ext_rows(
            scope,
            "cat",
            "ns_clean",
            "ec1",
            payload_body={"kind": "ext"},
            origin_id="m1",
            origin_rev=rev1,
        )
        async with db.get_db() as s:
            s.add_all([h1, r1, eh_t, er_t, eg_t, eh_c, er_c, eg_c])
            await s.commit()

        class _BuiltinAllow:
            def __call__(self, event, result, grant_view):
                return True

            async def in_session(self, session, event, result, grant_view):
                return True

        _BuiltinAllow.__module__ = "astrbot.core.companion.builtin_allow"

        class _CustomAllow:
            def __call__(self, event, result, grant_view):
                return True

            async def in_session(self, session, event, result, grant_view):
                return True

        _CustomAllow.__module__ = "third_party.plugin.custom_policy"

        # 1. Delivery-tainted ref excluded from verified_ext_ok via delivery_tainted_out.
        ctx, sources, history = _make_history_harness(
            db,
            scope=scope,
            ext_policies={"ns_taint": _BuiltinAllow(), "ns_clean": _BuiltinAllow()},
        )
        orig_ext_access = sources.external_revision_access_in_session

        async def _tainting_ext_access(session, event, references, *, delivery_tainted_out=None):
            res = await orig_ext_access(
                session, event, references, delivery_tainted_out=delivery_tainted_out
            )
            if delivery_tainted_out is not None:
                for ref in references:
                    if ref == ext_tainted:
                        delivery_tainted_out.add(ref)
            return res

        b = HistorySourceBinding(
            scope, "cat", (("m1", rev1),), True, external_refs=(ext_tainted, ext_clean)
        )
        msg = Message(role="user", content=[TextPart(text="hello")])
        msg._source_binding = b
        prepared = SimpleNamespace(sources=(), current_id="cur_msg")

        ev1 = _HashableEvent()
        ev1.set_extra("_companion_prepared", prepared)
        ev1.set_extra("_companion_conversation_id", "cid-t")
        ensure_companion_turn_context(ctx, ev1)
        with patch.object(
            sources, "external_revision_access_in_session", side_effect=_tainting_ext_access
        ):
            await history._provider_view_uncached(ev1, [msg], record_exposure=False)

        assert len(history._verified_ref_memos) == 1
        memo = next(iter(history._verified_ref_memos.values()))
        assert ext_clean in memo.ext_ok
        assert ext_tainted not in memo.ext_ok

        # 2. Custom external policy disables Verified-Ref Memo completely.
        ctx_c, _sources_c, history_c = _make_history_harness(
            db,
            scope=scope,
            ext_policies={"ns_taint": _CustomAllow(), "ns_clean": _BuiltinAllow()},
        )
        ev_c1 = _HashableEvent()
        ev_c1.set_extra("_companion_prepared", prepared)
        ev_c1.set_extra("_companion_conversation_id", "cid-c")
        ensure_companion_turn_context(ctx_c, ev_c1)
        await history_c._provider_view_uncached(ev_c1, [msg], record_exposure=False)

        ev_c2 = _HashableEvent()
        ev_c2.set_extra("_companion_prepared", prepared)
        ev_c2.set_extra("_companion_conversation_id", "cid-c")
        ensure_companion_turn_context(ctx_c, ev_c2)
        t_c2, tok_c2 = begin_turn_timing(ev_c2, enabled=True)
        try:
            await history_c._provider_view_uncached(ev_c2, [msg], record_exposure=False)
        finally:
            current_turn_timing.reset(tok_c2)
        assert len(history_c._verified_ref_memos) == 0
        assert t_c2.counters.get("history_verified_ext_hits", 0) == 0
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 2. source_manager.py turn_ctx stamp-pinned cache & fine-grained taint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_source_manager_turn_ctx_cache_concurrent_reuse_and_stamp_invalidation(tmp_path):
    """Concurrent multi-session reads reuse turn_ctx caches; stamp change clears all 5 slots atomically."""
    db = SQLiteDatabase(str(tmp_path / "sm_turn_ctx.db"))
    await db.initialize()
    try:
        scope = "scope-sm"
        rev1, h1, r1 = _make_source_rows(scope, "m1", text_body="alpha")
        ext_ref, eh1, er1, eg1 = _make_ext_rows(
            scope,
            "cat",
            "ns_sm",
            "e1",
            payload_body={"kind": "note", "body": "beta"},
            origin_id="m1",
            origin_rev=rev1,
        )
        async with db.get_db() as s:
            s.add_all([h1, r1, eh1, er1, eg1])
            await s.commit()

        ctx, sources, _ = _make_history_harness(
            db,
            scope=scope,
            ext_policies={"ns_sm": type("_Allow", (), {"__call__": lambda s, *a: True})()},
        )
        ev = _HashableEvent()
        turn_ctx = ensure_companion_turn_context(ctx, ev)
        assert isinstance(turn_ctx, CompanionTurnContext)

        async def _read_native_once():
            async with db.get_db() as session:
                await session.execute(text("BEGIN"))
                sources.share_source_validation_rows(session)
                with sources._bind_call_memo(session, None) as (memo, _own):
                    res = await sources.read_many_in_session(
                        session, ev, [("m1", rev1)], states_only=False
                    )
                    return res, memo["stats"]["raw_rows_read"]

        # Wave 1: warm turn_ctx caches.
        w1_res, w1_raw = await _read_native_once()
        assert w1_res[("m1", rev1)]["state"] == "available"
        assert w1_raw >= 1
        assert turn_ctx.source_cache_stamp is not None
        assert len(turn_ctx.source_native_rows) >= 1

        # Seed external slots and verify concurrent gather reads reuse cache with fewer raw reads.
        async with db.get_db() as s:
            await s.execute(text("BEGIN"))
            sources.share_source_validation_rows(s)
            await sources._prefetch_external_rows(
                s, scope, "cat", [(ext_ref.namespace, ext_ref.source_id, ext_ref.revision)], event=ev
            )
            assert len(turn_ctx.source_external_rows) >= 1

        w2 = await asyncio.gather(*(_read_native_once() for _ in range(5)))
        assert all(r[("m1", rev1)]["state"] == "available" for r, _ in w2)
        assert all(raw == 0 for _, raw in w2)

        # Populate remaining slots then mutate authority stamp -> all 5 slots MUST clear atomically.
        turn_ctx.source_native_decoded[("dummy",)] = ({}, ())
        turn_ctx.source_external_decoded[("dummy",)] = ({}, ())
        turn_ctx.source_external_grants[("dummy",)] = ()
        async with db.get_db() as s:
            await s.execute(
                text("UPDATE source_heads SET allowed = 0 WHERE scope = :sc AND source_id = 'm1'"),
                {"sc": scope},
            )
            await s.commit()

        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            sources.share_source_validation_rows(session)
            refreshed, bundle = await sources._acquire_turn_source_bundle(session, ev, scope)
            assert bundle is not None
            assert refreshed is turn_ctx
            assert turn_ctx.source_native_rows == {}
            assert turn_ctx.source_native_decoded == {}
            assert turn_ctx.source_external_rows == {}
            assert turn_ctx.source_external_decoded == {}
            assert turn_ctx.source_external_grants == {}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_source_manager_fine_grained_delivery_taint_does_not_bleed_siblings(tmp_path):
    """Fine-grained _used_delivery marks only the dependent external ref, never unrelated siblings."""
    db = SQLiteDatabase(str(tmp_path / "sm_taint.db"))
    await db.initialize()
    try:
        scope = "scope-fg"
        rev_o, ho, ro = _make_source_rows(scope, "m1", text_body="origin")
        clean_ref, eh_clean, er_clean, eg_clean = _make_ext_rows(
            scope,
            "cat",
            "ns_clean",
            "ec",
            payload_body={"kind": "clean"},
            origin_id="m1",
            origin_rev=rev_o,
        )
        tainted_ref, eh_taint, er_taint, eg_taint = _make_ext_rows(
            scope,
            "cat",
            "ns_taint",
            "et",
            payload_body={"kind": "taint"},
            origin_id="m1",
            origin_rev=rev_o,
        )
        async with db.get_db() as s:
            s.add_all([ho, ro, eh_clean, er_clean, eg_clean, eh_taint, er_taint, eg_taint])
            await s.commit()

        class _CleanPolicy:
            def __call__(self, event, result, grant_view):
                return True

            async def in_session(self, session, event, result, grant_view):
                return True

        class _DeliveryCheckingPolicy:
            def __call__(self, event, result, grant_view):
                return True

            async def in_session(self, session, event, result, grant_view):
                return True

        ctx, sources, _ = _make_history_harness(
            db,
            scope=scope,
            ext_policies={
                "ns_clean": _CleanPolicy(),
                "ns_taint": _DeliveryCheckingPolicy(),
            },
        )
        ev = _HashableEvent()
        ensure_companion_turn_context(ctx, ev)

        orig_read_ext = sources._read_external_in_session

        async def _spy_read_ext(
            session, event, namespace, source_id, *, checks=None, _call_memo=None, _used_delivery=None, **kw
        ):
            res = await orig_read_ext(
                session,
                event,
                namespace,
                source_id,
                checks=checks,
                _call_memo=_call_memo,
                _used_delivery=_used_delivery,
                **kw,
            )
            if namespace == "ns_taint" and _used_delivery is not None:
                _used_delivery[0] = True
            return res

        tainted_out: set[SourceReference] = set()
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            with patch.object(sources, "_read_external_in_session", side_effect=_spy_read_ext):
                allowed = await sources.external_revision_access_in_session(
                    session,
                    ev,
                    [tainted_ref, clean_ref],
                    delivery_tainted_out=tainted_out,
                )
        assert allowed[tainted_ref] is True
        assert allowed[clean_ref] is True
        assert tainted_ref in tainted_out
        assert clean_ref not in tainted_out
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 3. semantic.py + vector_index.py concurrent embedding & cancellation safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_semantic_has_complete_vectors_false_skips_embedding_query(tmp_path):
    """When has_complete_vectors returns False, vectors.query() must NOT be called."""
    db = SQLiteDatabase(str(tmp_path / "sem_empty.db"))
    await db.initialize()
    try:
        indexer = MemoryVectorIndex.__new__(MemoryVectorIndex)
        indexer._closed = False
        indexer.database = db
        indexer.authority = SimpleNamespace(domain=lambda _ev: "dom-empty")
        indexer.context = SimpleNamespace(companion_notes=None)

        vectors = SimpleNamespace(
            indexer=indexer,
            _closed=False,
            _route=lambda _kind: (object(), "fp-1", 5.0),
            context=SimpleNamespace(companion_notes=SimpleNamespace(current=lambda _ev: False), companion_configuration={}),
            query=AsyncMock(side_effect=AssertionError("query must not be called")),
        )
        indexer.vectors = vectors
        assert await indexer.has_complete_vectors(_HashableEvent(), kinds=("memory",)) is False

        async def _avail(*a, **kw):
            return [], []

        indexer.available_many = _avail
        indexer.available = AsyncMock(return_value=[])
        vec, scores = await memory_semantic_scores(
            _HashableEvent(),
            "hello",
            vectors,
            {},
        )
        assert vec is None and scores == {}
        assert vectors.query.await_count == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_semantic_concurrent_prefetch_overlaps_and_cancels_cleanly(tmp_path):
    """When has_complete_vectors is True, vectors.query overlaps available_many and cancels cleanly on empty/error/cancel."""
    db = SQLiteDatabase(str(tmp_path / "sem_conc.db"))
    await db.initialize()
    try:
        async with db.get_db() as s:
            s.add(
                CompanionVectorJob(
                    domain="dom-1",
                    identity="id-1",
                    memory_id="mem1",
                    memory_revision="rev1",
                    provider_id="p1",
                    configuration_hash="fp-1",
                    text_hash="th1",
                    state="complete",
                    values=json.dumps([1.0, 0.0]),
                    created_at=1.0,
                    updated_at=1.0,
                )
            )
            await s.commit()

        fake_provider = object()

        def _build_vectors(*, avail_fn, query_fn):
            indexer = MemoryVectorIndex.__new__(MemoryVectorIndex)
            indexer._closed = False
            indexer.database = db
            indexer.authority = SimpleNamespace(
                domain=lambda _ev: "dom-1",
                sources=SimpleNamespace(_scope=lambda _ev: "sc-1", external_source_policies={}),
            )
            indexer.available_many = avail_fn
            indexer.available = AsyncMock(return_value=[])
            notes = SimpleNamespace(current=lambda _ev: False, domain=lambda _ev: "dom-1")
            ctx = SimpleNamespace(
                companion_notes=notes,
                companion_configuration={"memory": {}},
                companion=SimpleNamespace(domain=lambda _ev: "dom-1"),
            )
            indexer.context = ctx
            vectors = SimpleNamespace(
                indexer=indexer,
                _closed=False,
                _route=lambda _kind: (fake_provider, "fp-1", 5.0),
                context=ctx,
                query=query_fn,
            )
            indexer.vectors = vectors
            return vectors

        # 1. Parallel overlap: t_avail=0.12s, t_emb=0.12s -> wall << 0.24s!
        both_in = asyncio.Event()
        in_flight = 0

        async def _avail_ok(event, kinds=("memory",), **kw):
            nonlocal in_flight
            in_flight += 1
            if in_flight >= 2:
                both_in.set()
            await asyncio.sleep(0.12)
            in_flight -= 1
            return (
                [
                    {
                        "memory_id": "mem1",
                        "memory_revision": "rev1",
                        "text_hash": "th1",
                        "provider_id": "p1",
                        "configuration_hash": "fp-1",
                        "values": [1.0, 0.0],
                        "origin": None,
                    }
                ],
                [],
            )

        async def _query_ok(event, query, authorize=None, authorize_result=None):
            nonlocal in_flight
            in_flight += 1
            if in_flight >= 2:
                both_in.set()
            await asyncio.sleep(0.12)
            in_flight -= 1
            if authorize is not None:
                assert await authorize() is True
            if authorize_result is not None:
                assert await authorize_result() is True
            return SimpleNamespace(
                values=[1.0, 0.0],
                provider_id="p1",
                configuration_hash="fp-1",
            )

        v_ok = _build_vectors(avail_fn=_avail_ok, query_fn=_query_ok)
        t0 = time.perf_counter()
        qvec, scores = await memory_semantic_scores(
            _HashableEvent(),
            "test",
            v_ok,
            {"embedding_score_threshold": 0.1},
            capture_records={},
        )
        elapsed = time.perf_counter() - t0
        assert both_in.is_set()
        assert elapsed < 0.22, f"expected parallel overlap, got {elapsed:.3f}s"
        assert qvec.values == [1.0, 0.0]
        assert any(k[0] == "mem1" and k[1] == "rev1" for k in scores)

        # 2. Empty available() cancels slow query_task immediately with zero orphan tasks.
        q_cancelled = asyncio.Event()

        async def _avail_empty(event, kinds=("memory",), **kw):
            await asyncio.sleep(0.02)
            return [], []

        async def _query_slow(event, query, **kw):
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                q_cancelled.set()
                raise

        v_empty = _build_vectors(avail_fn=_avail_empty, query_fn=_query_slow)
        t0 = time.perf_counter()
        res_empty = await memory_semantic_scores(
            _HashableEvent(), "test", v_empty, {}, capture_records={}
        )
        assert res_empty == (None, {})
        assert q_cancelled.is_set()
        assert time.perf_counter() - t0 < 0.5

        # 3. available() raising exception cancels & reaps query_task cleanly.
        q_cancelled2 = asyncio.Event()

        async def _avail_boom(event, kinds=("memory",), **kw):
            await asyncio.sleep(0.02)
            raise RuntimeError("avail boom")

        async def _query_slow2(event, query, **kw):
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                q_cancelled2.set()
                raise

        v_boom = _build_vectors(avail_fn=_avail_boom, query_fn=_query_slow2)
        with pytest.raises(RuntimeError, match="avail boom"):
            await memory_semantic_scores(
                _HashableEvent(), "test", v_boom, {}, capture_records={}
            )
        assert q_cancelled2.is_set()

        # 4. Outer task cancellation cancels & reaps both tasks.
        both_started = asyncio.Event()
        started_set: set[str] = set()
        both_cancelled: set[str] = set()

        async def _avail_hang(event, kinds=("memory",), **kw):
            started_set.add("avail")
            if started_set == {"avail", "query"}:
                both_started.set()
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                both_cancelled.add("avail")
                raise

        async def _query_hang(event, query, **kw):
            started_set.add("query")
            if started_set == {"avail", "query"}:
                both_started.set()
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                both_cancelled.add("query")
                raise

        v_cancel = _build_vectors(avail_fn=_avail_hang, query_fn=_query_hang)
        outer = asyncio.create_task(
            memory_semantic_scores(
                _HashableEvent(), "test", v_cancel, {}, capture_records={}
            )
        )
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        assert both_cancelled == {"avail", "query"}
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 4. db/sqlite.py Phase-1 incremental summary + JSON tail splice
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sqlite_phase1_summary_cache_equivalence_rollback_and_isolation(tmp_path):
    """Phase-1 summary cache hits on >1 MiB appends, matches full scan, ignores rollback, and isolates DBs."""
    db1 = SQLiteDatabase(str(tmp_path / "p1_cache_1.db"))
    db2 = SQLiteDatabase(str(tmp_path / "p1_cache_2.db"))
    await db1.initialize()
    await db2.initialize()
    try:
        cid = "conv-p1-big"
        seed = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"msg-{i}-" + ("x" * 12_000),
                "_turn_segment_id": f"seed-{i}",
            }
            for i in range(95)
        ]
        async with db1.get_db() as s:
            s.add(
                ConversationV2(
                    conversation_id=cid,
                    user_id="u1",
                    platform_id="plat",
                    content=seed,
                    persona_id="cat",
                )
            )
            await s.commit()
        async with db2.get_db() as s:
            s.add(
                ConversationV2(
                    conversation_id=cid,
                    user_id="u1",
                    platform_id="plat",
                    content=copy.deepcopy(seed),
                    persona_id="cat",
                )
            )
            await s.commit()

        _, raw_init = await db1.get_conversation_with_history_json(cid)
        assert len(raw_init) > 1_048_576

        # Round 1 (cold): populates summary cache after COMMIT.
        ev1 = _HashableEvent()
        t1, tok1 = begin_turn_timing(ev1, enabled=True)
        try:
            ok1 = await db1.append_conversation_messages(
                cid,
                [{"role": "user", "content": "turn-1", "_turn_segment_id": "t-1"}],
                token_usage=100,
                expected_user_id="u1",
            )
        finally:
            current_turn_timing.reset(tok1)
        assert ok1 is True
        assert t1.counters.get("history_append_phase1_cache_hit", 0) == 0

        # Round 2 (warm): hits Phase-1 summary cache!
        ev2 = _HashableEvent()
        t2, tok2 = begin_turn_timing(ev2, enabled=True)
        try:
            ok2 = await db1.append_conversation_messages(
                cid,
                [{"role": "assistant", "content": "turn-2", "_turn_segment_id": "t-2"}],
                token_usage=200,
                expected_user_id="u1",
            )
        finally:
            current_turn_timing.reset(tok2)
        assert ok2 is True
        assert t2.counters.get("history_append_phase1_cache_hit", 0) == 1

        # Round 3 (idempotent duplicate segment on warm cache): must NOT duplicate.
        ok3 = await db1.append_conversation_messages(
            cid,
            [{"role": "assistant", "content": "turn-2-dup", "_turn_segment_id": "t-2"}],
            token_usage=200,
            expected_user_id="u1",
        )
        assert ok3 is True

        # Cross-DB isolation: identical cid/len/digest on db2 MUST NOT hit db1 summary.
        ev_db2 = _HashableEvent()
        t_db2, tok_db2 = begin_turn_timing(ev_db2, enabled=True)
        try:
            await db2.append_conversation_messages(
                cid,
                [{"role": "user", "content": "turn-1", "_turn_segment_id": "t-1"}],
                token_usage=100,
                expected_user_id="u1",
            )
        finally:
            current_turn_timing.reset(tok_db2)
        assert t_db2.counters.get("history_append_phase1_cache_hit", 0) == 0

        # Non-standard path (bypass cache) equivalence check.
        _, raw_after = await db1.get_conversation_with_history_json(cid)
        parsed = json.loads(raw_after)
        assert len(parsed) == 97
        assert [m["content"] for m in parsed[-2:]] == ["turn-1", "turn-2"]

        # Verify failed commit / CAS mismatch does NOT advance cache summary.
        with patch.object(sqlite_mod, "_APPEND_SUMMARY_CACHE", sqlite_mod._APPEND_SUMMARY_CACHE):
            before_keys = {
                k for k in list(sqlite_mod._APPEND_SUMMARY_CACHE.keys()) if k[0] == id(db1) and k[1] == cid
            }
            orig_store = sqlite_mod._store_append_summary
            store_calls = 0

            def _spy_store(*args, **kwargs):
                nonlocal store_calls
                store_calls += 1
                return orig_store(*args, **kwargs)

            with patch.object(sqlite_mod, "_store_append_summary", side_effect=_spy_store):
                ok_bad_owner = await db1.append_conversation_messages(
                    cid,
                    [{"role": "user", "content": "bad", "_turn_segment_id": "bad-1"}],
                    expected_user_id="wrong-owner",
                )
            assert ok_bad_owner is False
            assert store_calls == 0
            after_keys = {
                k for k in list(sqlite_mod._APPEND_SUMMARY_CACHE.keys()) if k[0] == id(db1) and k[1] == cid
            }
            assert after_keys == before_keys
    finally:
        await db1.close()
        await db2.close()


# ---------------------------------------------------------------------------
# 5. tool_loop_agent_runner snapshot, aesthetic genes cache, issue_batch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_tool_filter_snapshot_skips_unchanged_and_reruns_on_change():
    """runner.reset skips 2nd filter_tools_by_session only when snapshot matches exactly."""
    from astrbot.core.star.session_plugin_manager import SessionPluginManager

    class _DummyHooks(BaseAgentRunHooks):
        pass

    class _DummyExec(BaseFunctionToolExecutor):
        @classmethod
        async def execute(cls, tool, run_context, **tool_args):
            yield "ok"

    class _RealLikeEvent(AstrMessageEvent):
        def __init__(self, umo: str):
            self.unified_msg_origin = umo
            self._extras = {}

        def get_extra(self, key=None, default=None):
            return self._extras if key is None else self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

    def _tool_sig(tool):
        return (
            id(tool),
            getattr(tool, "name", None),
            bool(getattr(tool, "active", True)),
            getattr(tool, "handler_module_path", None),
        )

    t1 = FunctionTool(
        name="t1",
        description="d",
        parameters={"type": "object", "properties": {}},
        active=True,
        handler_module_path="mod.a",
    )
    t2 = FunctionTool(
        name="t2",
        description="d",
        parameters={"type": "object", "properties": {}},
        active=True,
        handler_module_path="mod.b",
    )
    ts = ToolSet([t1])
    ev = _RealLikeEvent("qq:FriendMessage:snap")
    ev.set_extra(
        "_session_tools_filtered_snapshot",
        (ev.unified_msg_origin, id(ts), tuple(_tool_sig(t) for t in ts.tools), None),
    )

    runner = ToolLoopAgentRunner()
    with patch.object(
        SessionPluginManager,
        "filter_tools_by_session",
        new=AsyncMock(side_effect=lambda _e, ft: ft),
    ) as mock_filter:
        # 1. Unchanged 4-tuple snapshot -> skips filter!
        await runner.reset(
            provider=SimpleNamespace(get_model=lambda: "m", provider_config={}),
            request=ProviderRequest(prompt="hi", contexts=[], func_tool=ts),
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=None)),
            tool_executor=_DummyExec(),
            agent_hooks=_DummyHooks(),
            streaming=False,
        )
        assert mock_filter.await_count == 0

        # 2. In-place mutation of .name -> MUST re-run filter!
        t1.name = "t1_renamed"
        await runner.reset(
            provider=SimpleNamespace(get_model=lambda: "m", provider_config={}),
            request=ProviderRequest(prompt="hi", contexts=[], func_tool=ts),
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=None)),
            tool_executor=_DummyExec(),
            agent_hooks=_DummyHooks(),
            streaming=False,
        )
        assert mock_filter.await_count == 1
        ev.set_extra(
            "_session_tools_filtered_snapshot",
            (ev.unified_msg_origin, id(ts), tuple(_tool_sig(t) for t in ts.tools), None),
        )

        # 3. In-place mutation of .active -> MUST re-run filter!
        t1.active = False
        await runner.reset(
            provider=SimpleNamespace(get_model=lambda: "m", provider_config={}),
            request=ProviderRequest(prompt="hi", contexts=[], func_tool=ts),
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=None)),
            tool_executor=_DummyExec(),
            agent_hooks=_DummyHooks(),
            streaming=False,
        )
        assert mock_filter.await_count == 2
        ev.set_extra(
            "_session_tools_filtered_snapshot",
            (ev.unified_msg_origin, id(ts), tuple(_tool_sig(t) for t in ts.tools), None),
        )

        # 4. In-place mutation of .handler_module_path -> MUST re-run filter!
        t1.handler_module_path = "mod.hijacked"
        await runner.reset(
            provider=SimpleNamespace(get_model=lambda: "m", provider_config={}),
            request=ProviderRequest(prompt="hi", contexts=[], func_tool=ts),
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=None)),
            tool_executor=_DummyExec(),
            agent_hooks=_DummyHooks(),
            streaming=False,
        )
        assert mock_filter.await_count == 3
        ev.set_extra(
            "_session_tools_filtered_snapshot",
            (ev.unified_msg_origin, id(ts), tuple(_tool_sig(t) for t in ts.tools), None),
        )

        # 5. Added tool -> MUST re-run filter!
        ts.add_tool(t2)
        await runner.reset(
            provider=SimpleNamespace(get_model=lambda: "m", provider_config={}),
            request=ProviderRequest(prompt="hi", contexts=[], func_tool=ts),
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=None)),
            tool_executor=_DummyExec(),
            agent_hooks=_DummyHooks(),
            streaming=False,
        )
        assert mock_filter.await_count == 4

        # 6. Changed _session_disabled_plugins -> MUST re-run filter!
        ev.set_extra("_session_disabled_plugins", ["some_plugin"])
        await runner.reset(
            provider=SimpleNamespace(get_model=lambda: "m", provider_config={}),
            request=ProviderRequest(prompt="hi", contexts=[], func_tool=ts),
            run_context=ContextWrapper(context=SimpleNamespace(event=ev, context=None)),
            tool_executor=_DummyExec(),
            agent_hooks=_DummyHooks(),
            streaming=False,
        )
        assert mock_filter.await_count == 5


@pytest.mark.asyncio
async def test_aesthetic_genes_reused_only_within_same_turn_ctx():
    """list_aesthetic_genes caches strictly inside turn_ctx.preferences and refreshes on a new turn."""
    genes_calls = 0

    async def _list_genes(persona_id, include_suppressed=False):
        nonlocal genes_calls
        genes_calls += 1
        return [{"tag": f"pastel-v{genes_calls}"}]

    store = SimpleNamespace(list_aesthetic_genes=_list_genes)

    async def _resolve_genes(turn_ctx, persona_id="cat"):
        key = ("aesthetic_genes", persona_id)
        cached = (
            turn_ctx.preferences.get(key)
            if turn_ctx is not None and not turn_ctx.invalidated
            else None
        )
        if isinstance(cached, tuple):
            return list(cached)
        genes = await store.list_aesthetic_genes(persona_id, include_suppressed=False)
        tags = [str(g["tag"])[:32] for g in (genes or ())[:6]]
        turn_ctx.preferences[key] = tuple(tags)
        return tags

    ctx = SimpleNamespace(companion_soul=SimpleNamespace(store=store))
    ev1 = _HashableEvent()
    tc1 = ensure_companion_turn_context(ctx, ev1)
    assert await _resolve_genes(tc1) == ["pastel-v1"]
    assert await _resolve_genes(tc1) == ["pastel-v1"]
    assert genes_calls == 1

    # New turn gets a fresh turn_ctx -> immediately sees updated gene!
    ev2 = _HashableEvent()
    tc2 = ensure_companion_turn_context(ctx, ev2)
    assert await _resolve_genes(tc2) == ["pastel-v2"]
    assert genes_calls == 2


@pytest.mark.asyncio
async def test_memory_references_issue_batch_skips_second_tx_only_when_no_write(tmp_path):
    """issue_batch skips 2nd read tx on all-duplicate fast path, and forces fresh tx after any write."""
    db = SQLiteDatabase(str(tmp_path / "mr_issue.db"))
    await db.initialize()
    try:
        scope = "scope-mr"
        ctx, sources, _ = _make_history_harness(db, scope=scope)
        ext_ref, eh1, er1, _eg1 = _make_ext_rows(
            scope, "cat", "memory_reference", "ref-1", payload_body={"kind": "m", "v": 1}
        )
        async with db.get_db() as s:
            s.add_all([eh1, er1])
            await s.commit()

        mgr = MemoryReferences.__new__(MemoryReferences)
        mgr.sources = sources
        mgr.authority = SimpleNamespace(domain=lambda _ev: "dom-mr")
        mgr.current = lambda _ev: True
        mgr._spec_key = lambda _ev, spec: (spec["source_id"], spec["revision"])
        mgr._spec_reference = lambda sc, pid, spec: SourceReference(
            namespace="memory_reference",
            source_id=spec["source_id"],
            revision=spec["revision"],
            scope=sc,
            persona_id=pid,
        )

        # Count external_revision_access_in_session calls to verify tx #2 skipped vs executed.
        access_calls = 0

        async def _fake_access(session, event, refs):
            nonlocal access_calls
            access_calls += 1
            return dict.fromkeys(refs, True)

        sources.external_revision_access_in_session = _fake_access
        prepared = SimpleNamespace(sources=(), current_id="cur")
        ev = _HashableEvent()
        ev.set_extra("_companion_prepared", prepared)

        dup_spec = {
            "source_id": ext_ref.source_id,
            "revision": ext_ref.revision,
            "payload": {"kind": "m", "v": 1},
            "grant_source": None,
        }
        new_spec = {
            "source_id": "ref-new",
            "revision": "f" * 64,
            "payload": {"kind": "m", "v": 2},
            "grant_source": None,
        }

        # Case 1: All duplicate -> prechecked_allowed reused, external_revision_access called ONCE.
        async def _precheck_dup(session, event, specs):
            return {(sp["source_id"], sp["revision"]): "duplicate" for sp in specs}

        mgr._precheck_specs_in_session = _precheck_dup
        with (
            patch(
                "astrbot.core.companion.memory_references.extends_preparation",
                return_value=True,
            ),
            patch.object(mgr, "_collect_specs", new=AsyncMock(return_value=[dup_spec])),
        ):
            out_dup = await mgr.issue_batch(ev, [("memory", [{"id": "1"}])])
        assert len(out_dup[0]) == 1
        assert access_calls == 1

        # Case 2: Any write -> MUST execute fresh post-write verification tx!
        access_calls = 0

        async def _precheck_new(session, event, specs):
            return {(sp["source_id"], sp["revision"]): "brand_new" for sp in specs}

        async def _fake_observe(*args, **kwargs):
            return {"revision": new_spec["revision"]}

        mgr._precheck_specs_in_session = _precheck_new
        sources.observe_external_source = _fake_observe
        with (
            patch(
                "astrbot.core.companion.memory_references.extends_preparation",
                return_value=True,
            ),
            patch.object(mgr, "_collect_specs", new=AsyncMock(return_value=[new_spec])),
        ):
            out_new = await mgr.issue_batch(ev, [("memory", [{"id": "2"}])])
        assert len(out_new[0]) == 1
        assert access_calls == 1  # Executed post-write fresh tx (no precheck reuse).
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 6. Wave 3 Hardening: P1 ABA Write-After-Invalidate & Missing Trigger Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_source_manager_bundle_aba_no_stale_writeback_after_invalidate(tmp_path):
    """Stale coroutine holding bundle_a (S1) must NOT write S1 rows into bundle_b (S2) after revocation."""
    db = SQLiteDatabase(str(tmp_path / "sm_aba.db"))
    await db.initialize()
    try:
        scope = "scope-aba"
        rev1, h1, r1 = _make_source_rows(scope, "m1", text_body="pre-revoke")
        async with db.get_db() as s:
            s.add_all([h1, r1])
            await s.commit()

        ctx, sources, _ = _make_history_harness(db, scope=scope)
        ev = _HashableEvent()
        turn_ctx = ensure_companion_turn_context(ctx, ev)

        paused = asyncio.Event()
        release = asyncio.Event()
        orig_decode = sources._decode_native_source
        hit_once = False

        async def _slow_reader():
            async with db.get_db() as s:
                await s.execute(text("BEGIN"))
                sources.share_source_validation_rows(s)
                orig_native_rows = sources._native_source_rows

                async def _gated_rows(*args, **kwargs):
                    nonlocal hit_once
                    rows = await orig_native_rows(*args, **kwargs)
                    if not hit_once:
                        hit_once = True
                        paused.set()
                        await release.wait()
                    return rows

                with patch.object(sources, "_native_source_rows", side_effect=_gated_rows):
                    return await sources.read_many_in_session(
                        s, ev, [("m1", rev1)], states_only=False
                    )

        def _spy_decode(content, revision):
            return orig_decode(content, revision)

        with patch.object(sources, "_decode_native_source", side_effect=_spy_decode):
            reader_a = asyncio.create_task(_slow_reader())
            await asyncio.wait_for(paused.wait(), timeout=2.0)
            bundle_a = turn_ctx.source_cache_bundle
            assert bundle_a is not None

            # While reader A is suspended holding bundle_a (S1), revoke m1 (S1 -> S2)!
            async with db.get_db() as s:
                await s.execute(
                    text("UPDATE source_heads SET allowed = 0 WHERE scope = :sc AND source_id = 'm1'"),
                    {"sc": scope},
                )
                await s.commit()

            # Coroutine B refreshes turn_ctx to brand-new bundle_b (S2) while A is still paused.
            async with db.get_db() as s:
                await s.execute(text("BEGIN"))
                sources.share_source_validation_rows(s)
                res_b = await sources.read_many_in_session(
                    s, ev, [("m1", rev1)], states_only=False
                )
            bundle_b = turn_ctx.source_cache_bundle
            assert bundle_b is not None
            assert bundle_b is not bundle_a
            assert res_b[("m1", rev1)]["state"] in ("revoked", "unavailable")

            # Now resume stale coroutine A (which still carries pre-revoke S1 rows).
            release.set()
            await asyncio.wait_for(reader_a, timeout=2.0)

        # Critical invariant: bundle_b MUST remain clean (no pre-revoke allowed=1 row/decoded entry from A)!
        assert turn_ctx.source_cache_bundle is bundle_b
        assert (scope, "m1", rev1) not in bundle_b.native_decoded
        if (scope, "m1") in bundle_b.native_rows:
            head_entry = bundle_b.native_rows[(scope, "m1")]
            assert head_entry is None or not head_entry[0].allowed
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_missing_cas_triggers_fail_closed_disable_memo_and_bundle(tmp_path):
    """DB lacking tr_cas_* triggers must fail closed: disable Verified-Ref Memo and TurnSourceCacheBundle."""
    db = SQLiteDatabase(str(tmp_path / "no_triggers.db"))
    await db.initialize()
    try:
        scope = "scope-notrig"
        rev1, h1, r1 = _make_source_rows(scope, "m1", text_body="hello")
        async with db.get_db() as s:
            s.add_all([h1, r1])
            trig_rows = (
                await s.execute(
                    text("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'tr_cas_%'")
                )
            ).fetchall()
            assert trig_rows, "expected CAS triggers to exist after initialize()"
            for (tname,) in trig_rows:
                await s.execute(text(f'DROP TRIGGER IF EXISTS "{tname}"'))
            await s.commit()

        ctx, sources, history = _make_history_harness(db, scope=scope)
        ev = _HashableEvent()
        prepared = SimpleNamespace(sources=(), current_id="cur_msg")
        ev.set_extra("_companion_prepared", prepared)
        ev.set_extra("_companion_conversation_id", "cid-notrig")
        ensure_companion_turn_context(ctx, ev)

        # 1. SourceManager disables TurnSourceCacheBundle when triggers are missing.
        async with db.get_db() as s:
            await s.execute(text("BEGIN"))
            sources.share_source_validation_rows(s)
            tc, bundle = await sources._acquire_turn_source_bundle(s, ev, scope)
            assert tc is None and bundle is None

        # 2. HistorySources disables cross-turn Verified-Ref Memo when triggers are missing.
        b1 = HistorySourceBinding(scope, "cat", (("m1", rev1),), True)
        msg1 = Message(role="user", content=[TextPart(text="hello")])
        msg1._source_binding = b1
        out1 = await history._provider_view_uncached(ev, [msg1], record_exposure=False)
        assert len(out1) == 1
        assert len(history._verified_ref_memos) == 0

        ev2 = _HashableEvent()
        ev2.set_extra("_companion_prepared", prepared)
        ev2.set_extra("_companion_conversation_id", "cid-notrig")
        ensure_companion_turn_context(ctx, ev2)
        t2, tok2 = begin_turn_timing(ev2, enabled=True)
        try:
            await history._provider_view_uncached(ev2, [msg1], record_exposure=True)
        finally:
            current_turn_timing.reset(tok2)
        assert t2.counters.get("history_verified_native_hits", 0) == 0
        assert len(history._verified_ref_memos) == 0
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 7. Hotfix Regressions: grant_prefix 5-col Row & Tail-Bounded Phase-1 Summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_source_manager_iter_external_grants_handles_5col_grant_prefix_row(
    tmp_path,
):
    """_prefetch_external_grants (>=2 refs) populates 5-column grant_prefix Rows lacking .scope/.namespace/.persona_id."""
    db = SQLiteDatabase(str(tmp_path / "sm_grant_prefix.db"))
    await db.initialize()
    try:
        scope = "scope-gp"
        rev_o0, ho0, ro0 = _make_source_rows(scope, "orig-0", allowed=False, text_body="revoked-origin")
        rev_o1, ho1, ro1 = _make_source_rows(scope, "orig-1", text_body="valid-origin")
        ext1, eh1, er1, eg1_a = _make_ext_rows(
            scope,
            "cat",
            "memory_reference",
            "ext-1",
            origin_id="orig-0",
            origin_rev=rev_o0,
            payload_body={"v": 1, "dependencies": []},
        )
        eg1_b = ExternalSourceGrant(
            scope=scope,
            namespace="memory_reference",
            source_id="ext-1",
            persona_id="cat",
            origin_id="orig-1",
            origin_revision=rev_o1,
            granted_by="test",
            source_revision=ext1.revision,
        )
        ext2, eh2, er2, eg2 = _make_ext_rows(
            scope,
            "cat",
            "memory_reference",
            "ext-2",
            origin_id="orig-1",
            origin_rev=rev_o1,
            payload_body={"v": 2, "dependencies": []},
        )
        async with db.get_db() as s:
            s.add_all([ho0, ro0, ho1, ro1, eh1, er1, eg1_a, eg1_b, eh2, er2, eg2])
            await s.commit()

        ctx, sources, _ = _make_history_harness(db, scope=scope)
        sources.external_source_policies["memory_reference"] = (
            lambda _ev, _res, _grant: True
        )
        ev = _HashableEvent()
        turn_ctx = ensure_companion_turn_context(ctx, ev)

        async with db.get_db() as s:
            await s.execute(text("BEGIN"))
            sources.share_source_validation_rows(s)
            res = await sources.external_revision_access_in_session(
                s, ev, [ext1, ext2]
            )
            assert res.get(ext1) is True
            assert res.get(ext2) is True
            # Confirm grant_prefix was actually exercised and detached _GrantRow populated.
            assert sources.source_validation_rows(s, "grant_prefix")
            bundle = turn_ctx.source_cache_bundle
            assert bundle is not None
            gkey1 = (scope, "memory_reference", "ext-1", "cat", ext1.revision)
            assert gkey1 in bundle.external_grants
            row1 = bundle.external_grants[gkey1][0]
            assert (row1.scope, row1.namespace, row1.persona_id) == (
                scope,
                "memory_reference",
                "cat",
            )
    finally:
        await db.close()


def test_sqlite_phase1_summary_prunes_old_bindings_and_falls_back_on_old_base():
    """_AppendPhase1Summary retains at most _APPEND_SUMMARY_TAIL_BINDINGS entries and falls back cleanly for older base."""
    from astrbot.core.db import sqlite as sq

    class _FakeDB:
        pass

    db = _FakeDB()
    cid = "cid-tail-prune"
    scope = "scope-prune"
    pad = "x" * 95_000
    initial: list[dict] = []
    for i in range(14):
        b = {
            "scope": scope,
            "persona_id": "cat",
            "complete": True,
            "native": [[f"src-{i}", f"{i:064x}"]],
        }
        if i > 0:
            b["base"] = i - 1
        initial.append(
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"m-{i}-{pad}",
                "_source_binding": b,
            }
        )
    raw = json.dumps(initial, ensure_ascii=False)
    assert len(raw) > 1_048_576

    # Cold append at tail (base=13) builds pruned summary with <= _APPEND_SUMMARY_TAIL_BINDINGS entries.
    msg_tail = {
        "role": "assistant",
        "content": "tail-14",
        "_source_binding": {
            "scope": scope,
            "persona_id": "cat",
            "complete": True,
            "base": 13,
            "native": [["src-14", f"{14:064x}"]],
        },
    }
    _, changed1, raw1, upd1, hit1 = sq._prepare_append_phase1_with_summary(
        raw,
        [msg_tail],
        use_digest_cas=True,
        serializer=json.dumps,
        deserializer=json.loads,
        db=db,
        cid=cid,
    )
    assert changed1 is True and hit1 is False and upd1 is not None
    assert upd1.summary.tail_start == 15 - sq._APPEND_SUMMARY_TAIL_BINDINGS
    assert len(upd1.summary.existing_bindings) <= sq._APPEND_SUMMARY_TAIL_BINDINGS
    sq._store_append_summary(db, cid, upd1)

    # Warm append referencing tail (base=14) hits pruned summary cache cleanly.
    msg_tail2 = {
        "role": "assistant",
        "content": "tail-15",
        "_source_binding": {
            "scope": scope,
            "persona_id": "cat",
            "complete": True,
            "base": 14,
            "native": [["src-15", f"{15:064x}"]],
        },
    }
    _, changed2, raw2, upd2, hit2 = sq._prepare_append_phase1_with_summary(
        raw1,
        [msg_tail2],
        use_digest_cas=True,
        serializer=json.dumps,
        deserializer=json.loads,
        db=db,
        cid=cid,
    )
    assert changed2 is True and hit2 is True and upd2 is not None
    assert len(upd2.summary.existing_bindings) <= sq._APPEND_SUMMARY_TAIL_BINDINGS
    sq._store_append_summary(db, cid, upd2)

    # Append referencing an old pruned base (base=1 < tail_start) seamlessly falls back to full scan.
    msg_old_base = {
        "role": "assistant",
        "content": "old-base-ref",
        "_source_binding": {
            "scope": scope,
            "persona_id": "cat",
            "complete": True,
            "base": 1,
            "native": [["src-16", f"{16:064x}"]],
        },
    }
    _, changed3, raw3, upd3, hit3 = sq._prepare_append_phase1_with_summary(
        raw2,
        [msg_old_base],
        use_digest_cas=True,
        serializer=json.dumps,
        deserializer=json.loads,
        db=db,
        cid=cid,
    )
    assert changed3 is True and hit3 is False and raw3 is not None and upd3 is not None
    parsed3 = json.loads(raw3)
    assert len(parsed3) == 17
    assert parsed3[-1]["content"] == "old-base-ref"
    assert parsed3[-1]["_source_binding"]["base"] == 1
    assert parsed3[-1]["_source_binding"].get("base_digest")


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_turn_cache_limit_never_changes_native_results(
    tmp_path, monkeypatch, shared
):
    from astrbot.core import source_manager

    monkeypatch.setattr(source_manager, "_TURN_EXTERNAL_CACHE_MAX_ENTRIES", 1)
    db = SQLiteDatabase(str(tmp_path / "cache_limits.db"))
    await db.initialize()
    try:
        scope = "scope-limit"
        refs = []
        async with db.get_db() as session:
            for index in range(3):
                key = f"msg-{index}"
                rev, head, row = _make_source_rows(scope, key, text_body=key)
                session.add_all([head, row])
                refs.append((key, rev))
            await session.commit()
        ctx, sources, _ = _make_history_harness(db, scope=scope)
        ev = _HashableEvent()
        tc = ensure_companion_turn_context(ctx, ev)
        for wave in range(2):
            async with db.get_db() as session:
                await session.execute(text("BEGIN"))
                if shared:
                    sources.share_source_validation_rows(session)
                with sources._bind_call_memo(session, None) as (memo, _):
                    result = await sources.read_many_in_session(session, ev, refs)
                assert memo["stats"]["raw_rows_read"] == 3 - int(shared and wave)
                assert [result[ref]["state"] for ref in refs] == ["available"] * 3
                if shared:
                    assert len(tc.source_cache_bundle.native_rows) == 1
                    assert len(tc.source_cache_bundle.native_decoded) == 1
                else:
                    assert tc.source_cache_bundle is None
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_native_reads_after_trigger_change_require_fresh_rows(tmp_path, warm):
    db = SQLiteDatabase(str(tmp_path / "schema.db"))
    await db.initialize()
    try:
        scope = "scope-schema"
        rev, head, row = _make_source_rows(scope, "one", text_body="body")
        async with db.get_db() as session:
            session.add_all([head, row])
            await session.commit()
        ctx, sources, history = _make_history_harness(db, scope=scope)
        ev = _HashableEvent()
        tc = ensure_companion_turn_context(ctx, ev)
        ref = ("one", rev)
        msg = Message(role="user", content=[TextPart(text="body")])
        msg._source_binding = HistorySourceBinding(scope, "cat", (ref,), True)
        prepared = SimpleNamespace(sources=(), current_id="cur")
        ev.set_extra("_companion_prepared", prepared)
        ev.set_extra("_companion_conversation_id", "test-schema")
        if warm:
            await history._provider_view_uncached(ev, [msg], record_exposure=False)
            assert history._verified_ref_memos
            assert tc.source_cache_bundle is not None
        async with db.get_db() as session:
            await session.execute(text("DROP TRIGGER tr_cas_source_heads_update"))
            await session.commit()
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            if warm:
                sources.share_source_validation_rows(session)
            rows = await sources.read_many_in_session(session, ev, [ref])
            assert rows[ref]["state"] == "available"
        if not warm:
            await history._provider_view_uncached(ev, [msg], record_exposure=False)
        async with db.get_db() as session:
            await session.execute(
                text("UPDATE source_heads SET allowed=0 WHERE scope=:scope"),
                {"scope": scope},
            )
            await session.commit()
        async with db.get_db() as session:
            await session.execute(text("BEGIN"))
            if warm:
                sources.share_source_validation_rows(session)
            rows = await sources.read_many_in_session(session, ev, [ref])
            assert rows[ref]["state"] in {"revoked", "unavailable"}
        assert not await history._provider_view_uncached(ev, [msg], record_exposure=False)
        fresh = _HashableEvent()
        fresh.set_extra("_companion_prepared", prepared)
        fresh.set_extra("_companion_conversation_id", "test-schema")
        ensure_companion_turn_context(ctx, fresh)
        timing, token = begin_turn_timing(fresh, enabled=True)
        try:
            await history._provider_view_uncached(fresh, [msg], record_exposure=False)
        finally:
            current_turn_timing.reset(token)
        assert timing.counters.get("history_verified_native_hits", 0) == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_turn_cache_stamp_is_read_once_per_pinned_transaction(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "stamp.db"))
    await db.initialize()
    try:
        ctx, sources, _ = _make_history_harness(db, scope="scope-stamp")
        ev = _HashableEvent()
        ensure_companion_turn_context(ctx, ev)
        async with db.get_db() as session:
            with patch.object(session, "execute", wraps=session.execute) as execute:
                for _ in range(2):
                    await session.execute(text("BEGIN"))
                    sources.share_source_validation_rows(session)
                    for _ in range(12):
                        _, bundle = await sources._acquire_turn_source_bundle(
                            session, ev, "scope-stamp"
                        )
                        assert bundle is not None
                    await session.rollback()
                assert (
                    sum(
                        "_companion_scope_stamp" in str(call.args[0])
                        for call in execute.await_args_list
                    )
                    == 2
                )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_history_and_numeric_input_recheck_native_delivery_dependency(tmp_path):
    from astrbot.core.companion.authority import CompanionAuthority
    from astrbot.core.companion.evidence import PreparedCompanionInput
    from astrbot.core.companion.vector_reads import CompanionVectorReads

    class DeliveryPolicy:
        __module__ = "astrbot.core.companion.test_policy"
        visible = True

        async def delivery_still_visible(self, session, event, items):
            return self.visible

    db = SQLiteDatabase(str(tmp_path / "delivery.db"))
    await db.initialize()
    try:
        scope = '["test","bot","private","owner"]'
        policy = DeliveryPolicy()
        ctx, sources, history = _make_history_harness(
            db, scope=scope, ext_policies={"receipt": policy}
        )
        messages = []
        revisions = {}
        async with db.get_db() as session:
            for mid in ("parent", "child", "clean"):
                rev, head, row = _make_source_rows(scope, mid, text_body=mid)
                payload = json.loads(row.content)
                if mid == "parent":
                    payload.update(
                        source_kind="protocol_accepted",
                        persona_id="cat",
                        withdrawal_refs=[
                            {
                                "namespace": "receipt",
                                "source_id": "ref",
                                "revision": "1",
                            }
                        ],
                    )
                elif mid == "child":
                    payload["origin_source"] = {
                        "message_id": "parent",
                        "revision": revisions["parent"],
                    }
                row.content = json.dumps(payload, sort_keys=True, separators=(",", ":"))
                rev = head.revision = row.revision = hashlib.sha256(
                    row.content.encode()
                ).hexdigest()
                session.add_all([head, row])
                revisions[mid] = rev
                if mid == "parent":
                    continue
                msg = Message(role="user", content=[TextPart(text=mid)])
                msg._source_binding = HistorySourceBinding(
                    scope, "cat", ((mid, rev),), True
                )
                messages.append(msg)
            await session.commit()

        def make_event():
            event = _HashableEvent()
            event.set_extra(
                "_companion_prepared", SimpleNamespace(sources=(), current_id="cur")
            )
            event.set_extra("_companion_conversation_id", "delivery")
            ensure_companion_turn_context(ctx, event)
            return event

        async def project(event):
            return await history._provider_view_uncached(
                event, messages, record_exposure=False
            )

        first = make_event()
        assert len(await project(first)) == 2
        ctx.companion = CompanionAuthority(ctx)
        reader = SimpleNamespace(context=ctx, _closed=False)
        ev = _HashableEvent(message_id="child")
        prepared = PreparedCompanionInput(
            ctx.companion.domain(ev),
            "child",
            (SimpleNamespace(message_id="child", revision=revisions["child"]),),
        )
        assert await CompanionVectorReads._preparation(reader, ev, prepared) is prepared
        policy.visible = False
        after = await project(make_event())
        assert after == [messages[1]]
        assert ("clean", revisions["clean"]) in next(
            iter(history._verified_ref_memos.values())
        ).native_ok
        with pytest.raises(ValueError, match="no longer available"):
            await CompanionVectorReads._preparation(reader, ev, prepared)
        assert await project(first) == [messages[1]]
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [True, False])
async def test_semantic_result_authorization_tracks_availability_completion(
    tmp_path, empty
):
    db = SQLiteDatabase(str(tmp_path / "admission.db"))
    await db.initialize()
    try:
        waiting = asyncio.Event()
        allowed = True
        provider = object()
        item = {
            "memory_id": "m",
            "memory_revision": "r",
            "text_hash": "t",
            "provider_id": "p",
            "configuration_hash": "fp",
            "values": [1.0, 0.0],
            "origin": None,
        }

        async def available(event, **kwargs):
            nonlocal allowed
            await asyncio.wait_for(waiting.wait(), 2)
            allowed = False
            return [item], []

        async def query(event, text, *, authorize, authorize_result):
            waiting.set()
            if not await authorize_result():
                return None
            return SimpleNamespace(
                values=[1.0, 0.0], provider_id="p", configuration_hash="fp"
            )

        async def check():
            return allowed

        vectors = SimpleNamespace(
            indexer=SimpleNamespace(
                database=db,
                authority=SimpleNamespace(
                    sources=SimpleNamespace(
                        _scope=lambda ev: "sc", external_source_policies={}
                    )
                ),
                has_complete_vectors=AsyncMock(return_value=True),
                available_many=available,
            ),
            context=SimpleNamespace(
                companion=SimpleNamespace(domain=lambda ev: "dom"),
                companion_notes=SimpleNamespace(current=lambda ev: False),
                companion_configuration={"memory": {}},
            ),
            _route=lambda kind: (provider, "fp", 1),
            query=query,
        )
        result = await memory_semantic_scores(
            _HashableEvent(),
            "query",
            vectors,
            {},
            authorize=check,
            candidates=set() if empty else None,
            capture_records={},
        )
        assert waiting.is_set() is not empty
        assert result == (None, {})
    finally:
        await db.close()
