"""Isolated verification suite for P04 (reference binding) and P05 (history & tool continuation)."""

from __future__ import annotations

import ast
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import update

from astrbot.core.agent.message import (
    HistorySourceBinding,
    Message,
    TextPart,
    ToolCall,
)
from astrbot.core.companion import contact_history as ch_contact
from astrbot.core.companion import history as ch_history
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.history import HistorySources, _refresh_contact_history
from astrbot.core.companion.memory_references import NAMESPACE
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    ExternalSourceHead,
    SourceHead,
    SourceRevision,
)
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.utils.turn_timing import (
    REFERENCE_BINDING_SEGMENTS,
    TurnTiming,
    attach_turn_timing,
)
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


async def _seed_companion_entry(
    db,
    *,
    domain: str,
    kind: str,
    entry_id: str,
    revision: str,
    payload: dict,
    source_refs: list[dict],
    allowed: bool = True,
) -> None:
    encoded_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    encoded_refs = json.dumps(source_refs, ensure_ascii=False, sort_keys=True)
    async with db.get_db() as session:
        session.add(
            CompanionHead(
                domain=domain,
                kind=kind,
                entry_id=entry_id,
                revision=revision,
                allowed=allowed,
            )
        )
        session.add(
            CompanionRevision(
                domain=domain,
                kind=kind,
                entry_id=entry_id,
                revision=revision,
                payload=encoded_payload,
                source_refs=encoded_refs,
                created_at=time.time(),
            )
        )
        await session.commit()


def _prepare_event(event, scope: str, msg_id: str, rev: str) -> PreparedCompanionInput:
    del scope
    prepared = PreparedCompanionInput(
        domain=OWNER_DM,
        current_id=msg_id,
        sources=(
            PreparedSource(
                message_id=msg_id,
                revision=rev,
                sender_id=OWNER_ID,
                mentions=(),
                text="",
                occurred_at=100.0,
            ),
        ),
    )
    event.set_extra("_companion_prepared", prepared)
    event.set_extra("_companion_conversation_id", "conv_p04_p05")
    return prepared


def _count_begin_immediate(db) -> tuple[list[int], object]:
    """Attach a real SQLAlchemy SQL counter for BEGIN IMMEDIATE statements."""
    counter = [0]
    engine = db.engine.sync_engine

    def _before_exec(_conn, _cursor, statement, _params, _ctx, _executemany):
        if "BEGIN IMMEDIATE" in str(statement).upper():
            counter[0] += 1

    sa_event.listen(engine, "before_cursor_execute", _before_exec)
    return counter, _before_exec


@pytest.mark.asyncio
async def test_p04_reference_binding_segments_redaction_and_fault_isolation(
    tmp_path: Path, monkeypatch
):
    db, sources, comp, _soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        canary = "TOP_SECRET_CANARY_982341"
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="m_bind", sender_id=OWNER_ID, text=canary
        )
        await seed_real_source(
            db,
            sources,
            ev,
            "m_bind",
            sender_id=OWNER_ID,
            text=canary,
            occurred_at=time.time(),
        )
        timing = TurnTiming(turn_id="p04_bind_01", enabled=True)
        req = ProviderRequest(prompt=canary, system_prompt="sys", contexts=[])
        attach_turn_timing(ev, timing)
        await hooks.prepare(ev, req)

        prep_timings = ev.get_extra("_companion_prepare_timings")
        assert isinstance(prep_timings, dict)
        for key in (
            "reference_binding",
            "bind_issue_batch",
            "bind_desk_evidence",
            "bind_adjacent_sources",
            "bind_speech_config",
        ):
            assert key in prep_timings, f"missing timing key: {key}"
            assert isinstance(prep_timings[key], (int, float))
            assert prep_timings[key] >= 0.0

        summary = timing.summary(include_details=True)
        rb = summary["reference_binding"]
        assert rb is not None
        for seg in REFERENCE_BINDING_SEGMENTS:
            assert rb[seg] is not None, f"missing segment {seg}"
            assert rb[seg]["calls"] == 1
            assert rb[seg]["errors"] == 0
            assert rb[seg]["cancelled"] == 0
        assert canary not in json.dumps(summary, ensure_ascii=False)
        assert canary not in json.dumps(prep_timings, ensure_ascii=False)

        # Fault isolation: a failing turn_timing recorder must never break _prepare.
        ev2 = _make_qq_event(
            comp.context, OWNER_DM, message_id="m_bind_2", sender_id=OWNER_ID, text="hi"
        )
        await seed_real_source(
            db,
            sources,
            ev2,
            "m_bind_2",
            sender_id=OWNER_ID,
            text="hi",
            occurred_at=time.time(),
        )
        broken_timing = TurnTiming(turn_id="p04_bind_02", enabled=True)

        def _boom(*_args, **_kwargs):
            raise RuntimeError("timing recorder boom")

        broken_timing.record_reference_binding_segment = _boom  # type: ignore[method-assign]
        req2 = ProviderRequest(prompt="hi", system_prompt="sys", contexts=[])
        attach_turn_timing(ev2, broken_timing)
        await hooks.prepare(ev2, req2)
        assert ev2.get_extra("_companion_filter_factory") is not None
    finally:
        await hooks.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_p04_issue_batch_dedup_write_reduction_and_withdrawal_non_resurrection(
    tmp_path: Path, monkeypatch
):
    db, sources, comp, _soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    comp.context.companion_configuration["memory"].update(
        {
            "core_memory": {"enabled": True},
            "companion_dossier": {"enabled": True},
        }
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="m_iss", sender_id=OWNER_ID, text="check"
        )
        ev.set_extra("_companion_hook_owner", hooks)
        scope = sources._scope(ev)
        rev = await seed_real_source(
            db,
            sources,
            ev,
            "m_iss",
            sender_id=OWNER_ID,
            text="check",
            occurred_at=time.time(),
        )
        _prepare_event(ev, scope, "m_iss", rev)
        src_ref = [{"message_id": "m_iss", "revision": rev}]

        await _seed_companion_entry(
            db,
            domain=OWNER_DM,
            kind="memory",
            entry_id="mem_1",
            revision="r1",
            payload={"text": "alpha", "memory_id": "mem_1"},
            source_refs=src_ref,
        )
        await _seed_companion_entry(
            db,
            domain=OWNER_DM,
            kind="core_memory",
            entry_id="core_1",
            revision="c1",
            payload={"text": "beta", "target_id": OWNER_ID},
            source_refs=src_ref,
        )
        await _seed_companion_entry(
            db,
            domain=OWNER_DM,
            kind="companion_dossier",
            entry_id="dos_1",
            revision="d1",
            payload={"text": "gamma"},
            source_refs=src_ref,
        )

        categories = (
            ("memory", [{"memory_id": "mem_1", "revision": "r1"}]),
            ("core_memory", [{"id": "core_1", "revision": "c1"}]),
            ("companion_dossier", [{"id": "dos_1", "revision": "d1"}]),
        )

        counter, listener = _count_begin_immediate(db)
        try:
            # Cold batch: 3 categories should commit in 1 BEGIN IMMEDIATE tx (not 3).
            cold_res = await refs.issue_batch(
                ev,
                categories,
                optional_kinds=("memory", "core_memory", "companion_dossier"),
            )
            assert all(len(batch) == 1 for batch in cold_res)
            cold_writes = counter[0]
            assert cold_writes == 1, f"expected 1 cold write tx, got {cold_writes}"

            # Warm duplicate batch: 0 BEGIN IMMEDIATE write transactions.
            counter[0] = 0
            warm_res = await refs.issue_batch(
                ev,
                categories,
                optional_kinds=("memory", "core_memory", "companion_dossier"),
            )
            assert warm_res == cold_res
            assert counter[0] == 0, f"expected 0 warm write txs, got {counter[0]}"

            # A later real QQ turn has a fresh origin even when the same
            # facts are recalled. It needs its own grants, not the first turn's.
            later = _make_qq_event(
                comp.context,
                OWNER_DM,
                message_id="m_again",
                sender_id=OWNER_ID,
                text="again",
            )
            later.set_extra("_companion_hook_owner", hooks)
            next_rev = await seed_real_source(
                db,
                sources,
                later,
                "m_again",
                sender_id=OWNER_ID,
                text="again",
                occurred_at=time.time(),
            )
            _prepare_event(later, scope, "m_again", next_rev)
            counter[0] = 0
            assert await refs.issue_batch(later, categories) == cold_res
            assert counter[0] == 1
            from astrbot.core.db.po import ExternalSourceGrant

            async with db.get_db() as session:
                for batch in cold_res:
                    grant = await session.get(
                        ExternalSourceGrant,
                        (scope, NAMESPACE, batch[0].source_id, PERSONA, "m_again"),
                    )
                    assert grant and grant.origin_revision == next_rev
                    assert grant.source_revision == batch[0].revision
            counter[0] = 0
            assert await refs.issue_batch(later, categories) == cold_res
            assert counter[0] == 0

            # Withdraw external head for core_memory -> must NOT resurrect.
            core_ref = cold_res[1][0]
            event3 = _make_qq_event(
                comp.context,
                OWNER_DM,
                message_id="m_race",
                sender_id=OWNER_ID,
                text="later",
            )
            event3.set_extra("_companion_hook_owner", hooks)
            rev3 = await seed_real_source(
                db,
                sources,
                event3,
                "m_race",
                sender_id=OWNER_ID,
                text="later",
                occurred_at=time.time(),
            )
            _prepare_event(event3, scope, "m_race", rev3)
            issue = sources.observe_new_external_sources

            async def withdraw_between_reads(*args, **kwargs):
                async with db.get_db() as session:
                    await session.execute(
                        update(ExternalSourceHead)
                        .where(
                            ExternalSourceHead.scope == scope,
                            ExternalSourceHead.namespace == NAMESPACE,
                            ExternalSourceHead.source_id == core_ref.source_id,
                        )
                        .values(allowed=False)
                    )
                    await session.commit()

                return await issue(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(
                    sources, "observe_new_external_sources", withdraw_between_reads
                )
                with pytest.raises(ValueError, match="withdrawn"):
                    await refs.issue_batch(event3, categories)
            async with db.get_db() as session:
                assert (
                    await session.get(
                        ExternalSourceGrant,
                        (scope, NAMESPACE, core_ref.source_id, PERSONA, "m_race"),
                    )
                    is None
                )

            # Required category raises ValueError and stays allowed=False.
            with pytest.raises(ValueError, match="withdrawn"):
                await refs.issue_batch(ev, categories, optional_kinds=())

            # Optional category drops cleanly, keeps valid siblings, runs _feedback_transaction(check_all_sources=True).
            feedback_calls = []
            orig_fb = comp._feedback_transaction

            class _WrapFb:
                def __init__(self, *args, **kwargs):
                    feedback_calls.append(kwargs)
                    self._cm = orig_fb(*args, **kwargs)

                async def __aenter__(self):
                    return await self._cm.__aenter__()

                async def __aexit__(self, *exc):
                    return await self._cm.__aexit__(*exc)

            monkeypatch.setattr(comp, "_feedback_transaction", _WrapFb)
            dropped_res = await refs.issue_batch(
                ev, categories, optional_kinds=("core_memory",)
            )
            assert len(dropped_res[0]) == 1
            assert dropped_res[1] == ()
            assert len(dropped_res[2]) == 1
            assert any(kw.get("check_all_sources") is True for kw in feedback_calls)

            async with db.get_db() as session:
                head = await session.get(
                    ExternalSourceHead, (scope, NAMESPACE, core_ref.source_id)
                )
                assert head is not None and head.allowed is False
        finally:
            sa_event.remove(db.engine.sync_engine, "before_cursor_execute", listener)

        # Duplicate external head whose underlying CompanionHead is revoked must be rejected.
        async with db.get_db() as session:
            await session.execute(
                update(CompanionHead)
                .where(
                    CompanionHead.domain == OWNER_DM,
                    CompanionHead.kind == "memory",
                    CompanionHead.entry_id == "mem_1",
                )
                .values(allowed=False)
            )
            await session.commit()
        after_revoke = await refs.issue_batch(
            ev,
            (("memory", [{"memory_id": "mem_1", "revision": "r1"}]),),
            optional_kinds=("memory",),
        )
        assert after_revoke == ((),)
    finally:
        await hooks.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_p05_lineage_prefix_incremental_reuse_and_live_revocation(
    tmp_path: Path, monkeypatch
):
    db, sources, comp, _soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="m_cur", sender_id=OWNER_ID, text="go"
        )
        ev.set_extra("_companion_hook_owner", hooks)
        scope = sources._scope(ev)
        rev_cur = await seed_real_source(
            db, sources, ev, "m_cur", sender_id=OWNER_ID, text="go", occurred_at=100.0
        )
        rev_p = await seed_real_source(
            db, sources, ev, "m_p", sender_id=OWNER_ID, text="prefix", occurred_at=90.0
        )
        rev_tool = await seed_real_source(
            db, sources, ev, "m_tool", sender_id=OWNER_ID, text="note", occurred_at=95.0
        )
        _prepare_event(ev, scope, "m_cur", rev_cur)

        prefix_messages = []
        for idx in range(20):
            role = "user" if idx % 2 == 0 else "assistant"
            msg = Message(role=role, content=f"turn {idx}")
            msg._source_binding = HistorySourceBinding(
                scope, PERSONA, (("m_p", rev_p),)
            )
            prefix_messages.append(msg)

        # Call 1: populates event-local _companion_history_lineage
        t1 = TurnTiming(turn_id="p05_lin_1", enabled=True)
        attach_turn_timing(ev, t1)
        v1 = await comp.history.provider_view(
            ev,
            prefix_messages,
            record_exposure=False,
            max_messages=160,
            window_stride=48,
        )
        assert v1 == prefix_messages
        assert t1.counters.get("history_lineage_incremental", 0) == 0

        # Call 2: tool continuation appends assistant tool_call + tool result
        tc = ToolCall(
            id="call_1",
            function=ToolCall.FunctionBody(name="read_note", arguments="{}"),
        )
        asst_tc = Message(role="assistant", content="", tool_calls=[tc])
        asst_tc._source_binding = HistorySourceBinding(
            scope, PERSONA, (("m_p", rev_p),)
        )
        tool_res = Message(role="tool", tool_call_id="call_1", content="sensitive note")
        tool_res._source_binding = HistorySourceBinding(
            scope, PERSONA, (("m_tool", rev_tool),)
        )
        continued = [*prefix_messages, asst_tc, tool_res]

        t2 = TurnTiming(turn_id="p05_lin_2", enabled=True)
        attach_turn_timing(ev, t2)
        v2 = await comp.history.provider_view(
            ev, continued, record_exposure=False, max_messages=160, window_stride=48
        )
        assert v2 == continued
        assert t2.counters.get("history_lineage_incremental") == 1

        # Exact prefix tamper forces full rebuild (no incremental reuse).
        tampered = list(continued)
        tampered_head = Message(role="user", content="turn 0")
        tampered_head._source_binding = HistorySourceBinding(
            scope, PERSONA, (("m_p", rev_p),)
        )
        tampered[0] = tampered_head
        t3 = TurnTiming(turn_id="p05_lin_3", enabled=True)
        attach_turn_timing(ev, t3)
        v3 = await comp.history.provider_view(
            ev, tampered, record_exposure=False, max_messages=160, window_stride=48
        )
        assert v3 == tampered
        assert t3.counters.get("history_lineage_incremental", 0) == 0

        # Live revocation between call 1 and tool continuation omits the revoked exchange.
        async with db.get_db() as session:
            await session.execute(
                update(SourceHead)
                .where(SourceHead.scope == scope, SourceHead.source_id == "m_tool")
                .values(allowed=False)
            )
            await session.commit()
        v4 = await comp.history.provider_view(
            ev, continued, record_exposure=False, max_messages=160, window_stride=48
        )
        assert v4 is not continued
        assert len(v4) == len(prefix_messages)
        assert all(m.role != "tool" for m in v4)
    finally:
        await hooks.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_p05_invalid_group_words_domain_dedup_and_live_revocation(
    tmp_path: Path, monkeypatch
):
    db, sources, comp, _soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    memory_cfg = comp.context.companion_configuration["memory"]
    memory_cfg.update(
        {
            "core_memory": {"enabled": True},
            "memory_tools": {"enable_recall_tool": True},
            "memory_injection": {"enabled": True},
            "visibility": {
                "allow_self_timeline_everywhere": True,
                "owner_continuity_groups": ["10001", "10002"],
            },
        }
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="m_gw", sender_id=OWNER_ID, text="recall"
        )
        scope_dm = sources._scope(ev)
        rev_dm = await seed_real_source(
            db,
            sources,
            ev,
            "m_gw",
            sender_id=OWNER_ID,
            text="recall",
            occurred_at=100.0,
        )
        prepared = _prepare_event(ev, scope_dm, "m_gw", rev_dm)

        word_refs = {}
        rev_map = {}
        async with db.get_db() as session:
            for group in ("10001", "10002"):
                g_scope = json.dumps(
                    ["aiocqhttp", "default", SELF_ID, "GroupMessage", group],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                origin_payload = json.dumps(
                    {
                        "source_kind": "platform_message",
                        "sender_id": "999",
                        "text": f"trigger {group}",
                        "assets": [],
                        "occurred_at": datetime.now(timezone.utc).timestamp() - 60,
                    },
                    ensure_ascii=False,
                )
                origin_rev = hashlib.sha256(origin_payload.encode("utf-8")).hexdigest()
                origin_id = f"{group}_origin"
                session.add(
                    SourceHead(
                        scope=g_scope,
                        source_id=origin_id,
                        revision=origin_rev,
                        allowed=True,
                    )
                )
                session.add(
                    SourceRevision(
                        scope=g_scope,
                        source_id=origin_id,
                        revision=origin_rev,
                        content=origin_payload,
                    )
                )
                origin_ref = {"message_id": origin_id, "revision": origin_rev}
                for idx in range(5):
                    mid = f"{group}_msg_{idx}"
                    content = json.dumps(
                        {
                            "source_kind": "protocol_accepted",
                            "sender_id": SELF_ID,
                            "text": f"word {mid}",
                            "persona_id": PERSONA,
                            "assets": [],
                            "occurred_at": datetime.now(timezone.utc).timestamp(),
                            "origin_source": origin_ref,
                            "origin_sources": [origin_ref],
                        },
                        ensure_ascii=False,
                    )
                    rev = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    rev_map[mid] = (g_scope, rev)
                    session.add(
                        SourceHead(
                            scope=g_scope, source_id=mid, revision=rev, allowed=True
                        )
                    )
                    session.add(
                        SourceRevision(
                            scope=g_scope, source_id=mid, revision=rev, content=content
                        )
                    )
                    word_refs[(OWNER_DM, group, mid, rev, True)] = {
                        "group_id": group,
                        "own_words": f"word {mid}",
                    }
            await session.commit()
        ev.set_extra("_companion_group_word_refs", word_refs)

        loads_calls = [0]
        orig_loads = json.loads

        def _spy_loads(s, *args, **kwargs):
            if s == OWNER_DM:
                loads_calls[0] += 1
            return orig_loads(s, *args, **kwargs)

        state_calls = [0]
        orig_states = sources.retained_source_states_in_session

        async def _spy_states(*args, **kwargs):
            state_calls[0] += 1
            return await orig_states(*args, **kwargs)

        monkeypatch.setattr(ch_contact.json, "loads", _spy_loads)
        monkeypatch.setattr(sources, "retained_source_states_in_session", _spy_states)

        # 10 refs sharing 1 domain must do O(1) domain parses (not 10x), matching 1-ref baseline.
        one_ref_loads = [0]
        first_item = next(iter(word_refs.items()))
        ev.set_extra("_companion_group_word_refs", {first_item[0]: first_item[1]})
        loads_calls[0] = 0
        async with db.get_db() as session:
            assert (
                await ch_contact.invalid_group_words(
                    comp.context, session, ev, prepared
                )
                == []
            )
        one_ref_loads[0] = loads_calls[0]

        ev.set_extra("_companion_group_word_refs", word_refs)
        loads_calls[0] = 0
        state_calls[0] = 0
        async with db.get_db() as session:
            invalid_1 = await ch_contact.invalid_group_words(
                comp.context, session, ev, prepared
            )
        assert invalid_1 == []
        assert loads_calls[0] == one_ref_loads[0]
        # 2 groups -> batched retained_source_states_in_session called once per group.
        assert state_calls[0] == 2

        # Revoke one group message -> next call immediately strips it (no auth cache).
        g1_scope, _g1_rev = rev_map["10001_msg_2"]
        async with db.get_db() as session:
            await session.execute(
                update(SourceHead)
                .where(
                    SourceHead.scope == g1_scope, SourceHead.source_id == "10001_msg_2"
                )
                .values(allowed=False)
            )
            await session.commit()

        async with db.get_db() as session:
            invalid_2 = await ch_contact.invalid_group_words(
                comp.context, session, ev, prepared
            )
        assert invalid_2 == [{"group_id": "10001", "own_words": "word 10001_msg_2"}]
    finally:
        await hooks.close()
        await db.engine.dispose()


def test_p05_refresh_contact_history_skips_irrelevant_and_replaces_verified_contacts(
    monkeypatch,
):
    loads_calls = [0]
    orig_loads = json.loads

    def _spy_loads(s, *args, **kwargs):
        loads_calls[0] += 1
        return orig_loads(s, *args, **kwargs)

    monkeypatch.setattr(ch_history.json, "loads", _spy_loads)

    tc1 = ToolCall(
        id="c1",
        function=ToolCall.FunctionBody(name="memory_companion_recall", arguments="{}"),
    )
    tc2 = ToolCall(
        id="c2",
        function=ToolCall.FunctionBody(name="memory_companion_recall", arguments="{}"),
    )
    tc3 = ToolCall(
        id="c3",
        function=ToolCall.FunctionBody(name="memory_companion_recall", arguments="{}"),
    )
    msgs = [
        Message(role="user", content="earlier"),
        Message(role="assistant", content="", tool_calls=[tc1, tc2, tc3]),
        Message(
            role="tool",
            tool_call_id="c1",
            content='{"contact_context":"Historical lookup. Recall again for current contacts."}',
        ),
        Message(
            role="tool",
            tool_call_id="c2",
            content='plain error mentioning "verified_contacts" key',
        ),
        Message(
            role="tool",
            tool_call_id="c3",
            content=[
                TextPart(
                    text='{"verified_contacts":[{"id":"u1"}],"memories":["keep_me"]}'
                )
            ],
        ),
        Message(role="user", content="now"),
    ]

    projected = _refresh_contact_history(msgs)
    assert loads_calls[0] == 1
    out_c3 = json.loads(projected[4].content[0].text)
    assert "verified_contacts" not in out_c3
    assert out_c3["memories"] == ["keep_me"]
    assert "Historical lookup" in out_c3["contact_context"]


def test_p05_tool_loop_runner_provider_view_alignment_and_window_capacity():
    runner_path = (
        Path(__file__).resolve().parents[2]
        / "astrbot"
        / "core"
        / "agent"
        / "runners"
        / "tool_loop_agent_runner.py"
    )
    tree = ast.parse(runner_path.read_text(encoding="utf-8"))
    calls = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "provider_view"
        ):
            kw = {k.arg: k.value for k in node.keywords if k.arg}
            assert "max_messages" in kw and "window_stride" in kw, (
                f"provider_view at line {node.lineno} missing max_messages/window_stride"
            )
            stride = kw["window_stride"]
            assert isinstance(stride, ast.Constant) and stride.value == 48
            cap = kw["max_messages"]
            if isinstance(cap, ast.Constant):
                assert cap.value == 160
            calls.append(node.lineno)
    assert len(calls) >= 6

    # 80-message history stays intact under max_messages=160, window_stride=48
    # (whereas default max_messages=40 would truncate it and falsely signal change).
    msgs = [
        Message(role="user" if i % 2 == 0 else "assistant", content=f"m{i}")
        for i in range(80)
    ]
    assert (
        len(
            HistorySources._recent_history_view(
                msgs, max_messages=160, window_stride=48
            )
        )
        == 80
    )
    assert len(HistorySources._recent_history_view(msgs)) < 80
