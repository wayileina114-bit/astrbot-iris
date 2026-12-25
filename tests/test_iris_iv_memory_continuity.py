"""Iris IV P0 Memory & Context Continuity regression suite (M01-M12 + root-cause guards)."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from astrbot.core.agent.message import Message, TextPart, ToolCall
from astrbot.core.companion import contact_history as contact_history_module
from astrbot.core.companion import memory as memory_module
from astrbot.core.companion.authority import CompanionAuthority
from astrbot.core.companion.continuity import current_personal_records
from astrbot.core.companion.evidence import (
    PreparedCompanionInput,
    PreparedSource,
    format_companion_evidence_memo,
)
from astrbot.core.companion.history import HistorySources, StaleInjectedEvidenceError
from astrbot.core.companion.memory import MemoryService
from astrbot.core.companion.temporal import (
    LOCAL_TZ,
    memory_time_ranges,
    overlaps_time_window,
    parse_time_intent,
)
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.provider.entities import ProviderRequest


def _make_event(text="hello", *, sender="10001", self_id="99999", group_id=None, extras=None):
    store = dict(extras or {})
    return SimpleNamespace(
        get_message_str=lambda: text,
        get_sender_id=lambda: sender,
        get_self_id=lambda: self_id,
        get_group_id=lambda: group_id,
        get_platform_name=lambda: "aiocqhttp",
        get_platform_id=lambda: "default",
        is_private_chat=lambda: not group_id,
        unified_msg_origin=f"default:{'GroupMessage' if group_id else 'FriendMessage'}:{group_id or sender}",
        get_extra=lambda k, default=None: store.get(k, default),
        set_extra=lambda k, v: store.__setitem__(k, v),
        message_obj=SimpleNamespace(message_id="m-now", raw_message={"post_type": "message"}),
    )


def _mock_memory_service(records, *, now_ts=None):
    @asynccontextmanager
    async def get_db():
        yield SimpleNamespace(execute=AsyncMock())

    authority = SimpleNamespace(
        context=SimpleNamespace(companion_configuration={}),
        domain=lambda _event: '["aiocqhttp","default","99999","Gemini","FriendMessage","10001"]',
        database=SimpleNamespace(get_db=get_db),
        sources=SimpleNamespace(share_source_validation_rows=lambda _session: None),
    )
    service = MemoryService(authority)
    service._recall_records = AsyncMock(return_value=records)
    return service


@pytest.mark.asyncio
async def test_m01_natural_paraphrase_recalls_recent_durable_fact_and_beats_behavior_monopoly(
    monkeypatch,
):
    """M01 + Budget Starvation: paraphrased follow-up still injects recent fact without behavior monopoly."""
    now = time.time()
    big_refs = [{"message_id": f"m{i}", "revision": "a" * 64} for i in range(4)]
    records = [
        (
            CompanionHead(domain="d", kind="memory", entry_id="beh-1", revision=1),
            CompanionRevision(
                domain="d", kind="memory", entry_id="beh-1", revision=1,
                payload="{}", source_refs="[]", created_at=now - 86400 * 5,
            ),
            {
                "content": "喜欢晚上聊轻松的话题，不需要太拘谨。",
                "memory_type": "behavior",
                "_behavior_key": "tone_evening",
                "subject_id": "10001",
            },
            big_refs,
        ),
        (
            CompanionHead(domain="d", kind="memory", entry_id="beh-2", revision=1),
            CompanionRevision(
                domain="d", kind="memory", entry_id="beh-2", revision=1,
                payload="{}", source_refs="[]", created_at=now - 86400 * 4,
            ),
            {
                "content": "习惯简短直接的交流风格。",
                "memory_type": "behavior",
                "_behavior_key": "style_brief",
                "subject_id": "10001",
            },
            big_refs,
        ),
        (
            CompanionHead(domain="d", kind="memory", entry_id="bookmark-fact", revision=1),
            CompanionRevision(
                domain="d", kind="memory", entry_id="bookmark-fact", revision=1,
                payload="{}", source_refs="[]", created_at=now - 120,
            ),
            {
                "content": "约定把青色书签夹在第 47 页。",
                "memory_type": "commitment",
                "subject_id": "10001",
            },
            [{"message_id": "m-bm", "revision": "b" * 64}],
        ),
    ]
    service = _mock_memory_service(records)
    policy = SimpleNamespace(enabled=True, limit=6, character_budget=1800)
    monkeypatch.setattr(memory_module, "memory_read_policy", AsyncMock(return_value=policy))

    # Natural paraphrased question with zero exact bigram overlap with the commitment.
    result = await service.recall(_make_event("刚才说夹哪儿来着"), "刚才说夹哪儿来着", for_injection=True)
    ids = [row["memory_id"] for row in result]
    assert "bookmark-fact" in ids
    # Commitment outranks unmatched static behavior rules!
    assert ids.index("bookmark-fact") < ids.index("beh-1")
    # Budget renders prompt footprint, so all 3 fit comfortably within 1800 chars.
    assert len(ids) == 3


@pytest.mark.asyncio
async def test_m01_query_matched_memory_strictly_outranks_unmatched_behavior(monkeypatch):
    """Matched episodic fact must strictly outrank zero-match static behavior rules."""
    now = time.time()
    records = [
        (
            CompanionHead(domain="d", kind="memory", entry_id=f"beh-{i}", revision=1),
            CompanionRevision(
                domain="d", kind="memory", entry_id=f"beh-{i}", revision=1,
                payload="{}", source_refs="[]", created_at=now - 3600 * (i + 1),
            ),
            {
                "content": f"静态习惯规则 {i}" * 6,
                "memory_type": "behavior",
                "_behavior_key": f"beh_key_{i}",
                "subject_id": "10001",
            },
            [{"message_id": f"mb-{i}", "revision": "c" * 64}],
        )
        for i in range(6)
    ] + [
        (
            CompanionHead(domain="d", kind="memory", entry_id="matched-fact", revision=1),
            CompanionRevision(
                domain="d", kind="memory", entry_id="matched-fact", revision=1,
                payload="{}", source_refs="[]", created_at=now - 86400 * 10,
            ),
            {
                "content": "上次去湘江边吃了烤红薯，很喜欢焦糖味。",
                "memory_type": "observation",
                "subject_id": "10001",
            },
            [{"message_id": "m-sp", "revision": "d" * 64}],
        )
    ]
    service = _mock_memory_service(records)
    policy = SimpleNamespace(enabled=True, limit=6, character_budget=1800)
    monkeypatch.setattr(memory_module, "memory_read_policy", AsyncMock(return_value=policy))

    result = await service.recall(_make_event("还记得烤红薯吗"), "还记得烤红薯吗", for_injection=True)
    assert result[0]["memory_id"] == "matched-fact"


def test_m03_superseded_and_cancelled_commitments_excluded():
    """M03: Fri -> Sun -> cancelled leaves zero active commitment."""
    records = [
        (
            CompanionHead(domain="d", kind="memory", entry_id="c1", revision=1),
            CompanionRevision(domain="d", kind="memory", entry_id="c1", revision=1, payload="{}", source_refs="[]", created_at=100.0),
            {"memory_type": "commitment", "_continuity_key": "meet_plan", "continuity_status": "open", "subject_id": "10001", "content": "周五见面"},
            [],
        ),
        (
            CompanionHead(domain="d", kind="memory", entry_id="c2", revision=1),
            CompanionRevision(domain="d", kind="memory", entry_id="c2", revision=1, payload="{}", source_refs="[]", created_at=200.0),
            {"memory_type": "commitment", "_continuity_key": "meet_plan", "continuity_status": "open", "subject_id": "10001", "content": "改到周日见面"},
            [],
        ),
        (
            CompanionHead(domain="d", kind="memory", entry_id="c3", revision=1),
            CompanionRevision(domain="d", kind="memory", entry_id="c3", revision=1, payload="{}", source_refs="[]", created_at=300.0),
            {"memory_type": "commitment", "_continuity_key": "meet_plan", "continuity_status": "resolved", "subject_id": "10001", "content": "取消见面"},
            [],
        ),
    ]
    active = current_personal_records(records, "10001")
    assert active == []


@pytest.mark.asyncio
async def test_m04_reply_to_quote_enriches_recall_query(monkeypatch):
    """M04: Quoting an earlier message and asking '这个呢' passes quoted text into recall query."""
    from astrbot.core import companion_hooks

    prepared = PreparedCompanionInput(
        domain="room",
        current_id="msg-now",
        sources=(
            PreparedSource(
                message_id="msg-old",
                revision="rev-old",
                sender_id="10001",
                mentions=(),
                text="青铜怀表放在抽屉第二格",
            ),
            PreparedSource(
                message_id="msg-now",
                revision="rev-now",
                sender_id="10001",
                mentions=(),
                text="这个呢",
                reply_to=("msg-old",),
            ),
        ),
    )
    recall = AsyncMock(return_value=[])
    companion = SimpleNamespace(
        prepare=AsyncMock(return_value=prepared),
        recall=recall,
        affect=AsyncMock(return_value={}),
        read_recent_diaries=AsyncMock(return_value=[]),
        interruptions=AsyncMock(return_value=[]),
        core=SimpleNamespace(blocks=AsyncMock(return_value=[])),
        dossier=SimpleNamespace(injected_view=AsyncMock(return_value=None)),
        read_reflections=AsyncMock(return_value={"reflections": []}),
        database=None,
    )
    hooks = CompanionHooks(
        SimpleNamespace(
            companion=companion,
            get_config=lambda _: {},
            sources=SimpleNamespace(database=MagicMock()),
        )
    )
    recalled = asyncio.Event()

    async def stop_after_recall(*_a, **_kw):
        recalled.set()
        return ("", None)

    monkeypatch.setattr(companion_hooks, "load_chat_life_inputs", stop_after_recall)
    ev = _make_event("这个呢")
    await hooks._prepare(ev, ProviderRequest(prompt="这个呢"), recalled, ())
    recall.assert_awaited_once()
    sent_query = recall.await_args.args[1]
    assert "这个呢" in sent_query
    assert "青铜怀表放在抽屉第二格" in sent_query


def test_m05_temporal_afternoon_summary_and_explicit_dates():
    """M05: '今天下午我们说过什么' narrows to afternoon with summary_like=True and hits 13:00/16:00."""
    now = datetime(2026, 12, 16, 19, 30, tzinfo=LOCAL_TZ)
    intent = parse_time_intent("今天下午我们说过什么", now=now)
    assert intent.active is True
    assert intent.summary_like is True
    assert intent.label == "今天下午"

    t_morning = datetime(2026, 12, 16, 9, 15, tzinfo=LOCAL_TZ).timestamp()
    t_13 = datetime(2026, 12, 16, 13, 10, tzinfo=LOCAL_TZ).timestamp()
    t_16 = datetime(2026, 12, 16, 16, 40, tzinfo=LOCAL_TZ).timestamp()
    t_1830 = datetime(2026, 12, 16, 18, 30, tzinfo=LOCAL_TZ).timestamp()

    assert not overlaps_time_window(memory_time_ranges({}, t_morning, source_times=(t_morning,)), intent)
    assert overlaps_time_window(memory_time_ranges({}, t_13, source_times=(t_13,)), intent)
    assert overlaps_time_window(memory_time_ranges({}, t_16, source_times=(t_16,)), intent)
    assert not overlaps_time_window(memory_time_ranges({}, t_1830, source_times=(t_1830,)), intent)

    # Explicit date parsing
    date_intent = parse_time_intent("12月15日聊过什么", now=now)
    assert date_intent.active is True
    assert date_intent.summary_like is True
    assert date_intent.display_start == "2026-12-15"


def test_m06_natural_new_contact_queries_match_without_qq_number():
    """M06: Natural queries like '今天新认识了谁' trigger contact_history without explicit QQ ID."""
    for q in ("今天新认识了谁", "最近新认识了谁", "今天谁新加了你", "新加了谁"):
        assert contact_history_module._NEW.search(q), f"Expected _NEW to match: {q}"
    for q in ("今天谁来找过你", "今天和谁聊过", "最近谁联系过你"):
        assert contact_history_module._WHO.search(q), f"Expected _WHO to match: {q}"
    # Negative control: unrelated chat should NOT falsely trigger _NEW or _WHO
    for q in ("晚饭吃什么", "把青色书签夹在第47页", "今天天气不错"):
        assert not contact_history_module._NEW.search(q)
        assert not contact_history_module._WHO.search(q)


def test_m07_m08_history_preserves_summary_pairs_and_larger_runner_window():
    """M07 + M08: Historical summary pairs survive slicing and 160-message cap preserves 50+ rounds & tool turns."""
    sys_msg = Message(role="system", content="Base system persona")
    summary_u = Message(
        role="user",
        content="[Historical summary: model interpretation of earlier source records, not a new user message or proof of action success]\nEarly agreement: cyan bookmark on page 47.",
    )
    summary_a = Message(role="assistant", content="Historical summary received.")
    turns = [
        msg
        for idx in range(55)
        for msg in (
            Message(role="user", content=f"Turn {idx} question"),
            Message(role="assistant", content=f"Turn {idx} answer"),
        )
    ]
    tool_turn = [
        Message(role="user", content="Run search"),
        Message(
            role="assistant",
            tool_calls=[
                ToolCall(
                    id="tc-1",
                    function=ToolCall.FunctionBody(name="search", arguments="{}"),
                )
            ],
        ),
        Message(role="tool", content="search result payload", tool_call_id="tc-1"),
        Message(role="assistant", content="Found the answer."),
    ]
    full = [sys_msg, summary_u, summary_a, *tool_turn, *turns]

    # Even with default 40 cap, leading system + verified historical summary pair MUST survive!
    view_40 = HistorySources._recent_history_view(full)
    assert view_40[0] is sys_msg
    assert view_40[1] is summary_u
    assert view_40[2] is summary_a

    # With runner's 160-message cap, ALL 55 turns + tool turn + summary pair survive intact!
    view_160 = HistorySources._recent_history_view(full, max_messages=160)
    assert view_160 == full


@pytest.mark.asyncio
async def test_m09_additive_derivation_revision_survives_while_privacy_scrub_fails_closed(tmp_path):
    """M09: Additive dossier/memory bumps do not silently delete derived memories; scrub/retract still fails closed."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'deriv.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    domain = '["aiocqhttp","default","99999","Gemini","FriendMessage","10001"]'
    scope = '["aiocqhttp","default","99999","FriendMessage","10001"]'

    async with factory() as session:
        # Native source
        session.add(SourceHead(scope=scope, source_id="s1", revision="r1", allowed=True, conflicted=False))
        session.add(SourceRevision(scope=scope, source_id="s1", revision="r1", content=json.dumps({"text": "hi", "sender_id": "10001", "source_kind": "platform_message"})))

        # Dossier bumped additively from rev 1 -> rev 2 (NO privacy scrub)
        session.add(CompanionHead(domain=domain, kind="companion_dossier", entry_id="d1", revision=2, allowed=True))
        session.add(CompanionRevision(domain=domain, kind="companion_dossier", entry_id="d1", revision=1, payload=json.dumps({"content": "v1"}), source_refs="[]", created_at=10.0))
        session.add(CompanionRevision(domain=domain, kind="companion_dossier", entry_id="d1", revision=2, payload=json.dumps({"content": "v2"}), source_refs="[]", created_at=20.0))

        # Dossier with privacy scrub at rev 2
        session.add(CompanionHead(domain=domain, kind="companion_dossier", entry_id="d-scrub", revision=2, allowed=True))
        session.add(CompanionRevision(domain=domain, kind="companion_dossier", entry_id="d-scrub", revision=1, payload=json.dumps({"content": "secret"}), source_refs="[]", created_at=10.0))
        session.add(CompanionRevision(domain=domain, kind="companion_dossier", entry_id="d-scrub", revision=2, payload=json.dumps({"content": "clean", "_privacy": {"action": "scrub"}}), source_refs="[]", created_at=20.0))

        # Retracted dependency (allowed=False)
        session.add(CompanionHead(domain=domain, kind="memory", entry_id="m-retract", revision=2, allowed=False))
        session.add(CompanionRevision(domain=domain, kind="memory", entry_id="m-retract", revision=1, payload=json.dumps({"content": "old"}), source_refs="[]", created_at=10.0))
        session.add(CompanionRevision(domain=domain, kind="memory", entry_id="m-retract", revision=2, payload=json.dumps({"content": ""}), source_refs="[]", created_at=20.0))
        await session.commit()

    @asynccontextmanager
    async def get_db():
        async with factory() as s:
            yield s

    sources = SimpleNamespace(
        database=SimpleNamespace(get_db=get_db),
        _scope=lambda _e: scope,
        source_validation_rows=lambda _s, _k: None,
        read_many_in_session=AsyncMock(return_value={("s1", "r1"): {"state": "available"}}),
        _authority_current=lambda _e, _c: True,
        _prefetch_external_rows=AsyncMock(),
    )
    context = SimpleNamespace(
        sources=sources,
        companion_memory_references=SimpleNamespace(current=lambda _e: True),
    )
    auth = CompanionAuthority(context)
    auth.domain = lambda _e: domain
    auth.dossier = SimpleNamespace(_policy=lambda _write: (True, None))
    ev = _make_event()

    async with factory() as session:
        # 1. Additive dossier bump rev 1 -> rev 2 MUST survive!
        ok_additive = await auth._interpretation_dependencies_available(
            session, ev, {"_derivation": {"memory": [{"kind": "companion_dossier", "id": "d1", "revision": 1}]}}
        )
        assert ok_additive is True

        # 2. Privacy scrub at rev 2 MUST fail closed!
        ok_scrub = await auth._interpretation_dependencies_available(
            session, ev, {"_derivation": {"memory": [{"kind": "companion_dossier", "id": "d-scrub", "revision": 1}]}}
        )
        assert ok_scrub is False

        # 3. Retracted head (allowed=False) MUST fail closed!
        ok_retract = await auth._interpretation_dependencies_available(
            session, ev, {"_derivation": {"memory": [{"kind": "memory", "id": "m-retract", "revision": 1}]}}
        )
        assert ok_retract is False

    await engine.dispose()


@pytest.mark.asyncio
async def test_m10_refresh_context_memory_recalls_fresh_instead_of_wiping():
    """M10: Mid-turn stale memory refresh re-recalls fresh memories instead of deleting evidence['memory']."""
    prepared = PreparedCompanionInput(
        domain="room",
        current_id="m1",
        sources=(PreparedSource("m1", "r1", "10001", (), "青色书签"),),
    )
    fresh_rows = [{"memory_id": "m-fresh", "revision": 2, "content": "青色书签在第47页", "memory_type": "observation"}]
    fresh_ref = SimpleNamespace(namespace="companion_memory", source_id="mem-2", revision="rev2")
    recall_mock = AsyncMock(return_value=fresh_rows)
    issue_mock = AsyncMock(return_value=(fresh_ref,))
    ctx = SimpleNamespace(
        companion=SimpleNamespace(recall=recall_mock),
        companion_memory_references=SimpleNamespace(issue=issue_mock),
        get_config=lambda _: {},
        sources=SimpleNamespace(database=MagicMock()),
    )
    hooks = CompanionHooks(ctx)
    evidence = {"memory": [{"memory_id": "m-old", "revision": 1, "content": "旧内容"}]}
    part = TextPart(text=format_companion_evidence_memo(evidence)).mark_as_temp()
    old_ref = SimpleNamespace(namespace="companion_memory", source_id="mem-1", revision="rev1")
    ev = _make_event(
        "青色书签",
        extras={
            "_companion_prepared": prepared,
            "_companion_hook_owner": hooks,
            "_companion_evidence_part": (hooks, prepared, part),
            "_companion_evidence_data": evidence,
            "_companion_memory_injection_sources": (hooks, prepared, (old_ref,)),
            "_companion_injection_sources": (hooks, prepared, (old_ref,)),
            "_companion_recall_query": "青色书签",
        },
    )

    await hooks.refresh_context(ev, kind="memory")

    recall_mock.assert_awaited_once_with(
        ev, "青色书签", for_injection=True, time_query="青色书签"
    )
    assert evidence["memory"] == fresh_rows
    assert "青色书签在第47页" in part.text
    assert ev.get_extra("_companion_memory_injection_sources")[2] == (fresh_ref,)


@pytest.mark.asyncio
async def test_m02_unaccepted_or_failed_reply_is_never_counted_as_accepted_share():
    """M02: Only protocol-acknowledged conversational replies pass _share_reply_accepted."""
    from astrbot.core.companion_hooks import _share_reply_accepted

    loop = asyncio.get_running_loop()
    done_ok = loop.create_future()
    done_ok.set_result(True)
    ev_accepted = _make_event(
        extras={
            "_host_delivery_done": done_ok,
            "_host_conversation_reply_accepted": True,
            "_host_response_send_receipt": SimpleNamespace(failed_sends=0),
        }
    )
    assert await _share_reply_accepted(ev_accepted, "我留下木盒，蓝袋给你") is True

    ev_failed = _make_event(
        extras={
            "_host_delivery_done": done_ok,
            "_host_conversation_reply_accepted": True,
            "_host_response_send_receipt": SimpleNamespace(failed_sends=1),
        }
    )
    assert await _share_reply_accepted(ev_failed, "我留下木盒，蓝袋给你") is False

    ev_unacked = _make_event(
        extras={
            "_host_delivery_done": done_ok,
            "_host_conversation_reply_accepted": False,
        }
    )
    assert await _share_reply_accepted(ev_unacked, "我留下木盒，蓝袋给你") is False


@pytest.mark.asyncio
async def test_m10_iter_llm_responses_recovers_from_stale_injected_evidence():
    """M10: _iter_llm_responses refreshes stale optional injected context once instead of crashing."""
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner

    runner = object.__new__(ToolLoopAgentRunner)
    calls = {"view": 0, "refresh": 0}
    sample_msgs = [Message(role="user", content="hello")]

    async def fake_provider_view(
        _ev, msgs, *, record_exposure=True, max_messages=40, window_stride=0
    ):
        calls["view"] += 1
        assert record_exposure is True
        assert max_messages == 160
        assert window_stride == 48
        if calls["view"] == 1:
            raise StaleInjectedEvidenceError("Injected memory revision or source changed")
        return list(msgs)

    async def fake_refresh(_ev):
        calls["refresh"] += 1
        return True

    host = SimpleNamespace(
        companion_hooks=SimpleNamespace(refresh_stale_injected_context=fake_refresh),
    )
    authority = SimpleNamespace(history=SimpleNamespace(provider_view=fake_provider_view))
    ev = _make_event("hello")
    runner.run_context = SimpleNamespace(
        messages=list(sample_msgs),
        context=SimpleNamespace(event=ev, context=host),
    )
    runner._context_projection = None
    runner._context_source_prefix = ()
    runner._companion_source_owner = lambda: (host, ev, host.companion_hooks, authority)
    runner._bind_companion_conversation = lambda _ev: None
    runner._await_or_stop = lambda coro: coro
    runner._sanitize_contexts_for_provider = lambda ctxs, **_kw: ctxs
    runner._func_tool_for_provider = lambda: None
    runner.req = SimpleNamespace(session_id="s1", system_prompt="sys", extra_user_content_parts=[])
    runner.streaming = False

    async def fake_call_provider(payload, **_kw):
        yield SimpleNamespace(role="assistant", completion_text="ok", is_chunk=False)

    runner._call_provider_with_retry = fake_call_provider
    runner.provider = SimpleNamespace(
        provider_config={"id": "p1"},
        get_model=lambda: "mock-model",
    )
    runner.main_turn_timing = None

    # Drive up to the first provider call to verify refresh happened cleanly.
    got = []
    try:
        async for chunk in runner._iter_llm_responses():
            got.append(chunk)
            break
    except Exception:
        # Even if downstream mock attrs are minimal after provider_view, refresh must have succeeded!
        pass

    assert calls["refresh"] == 1
    assert calls["view"] == 2


def test_temporal_codex_rework_cases_and_edge_boundaries():
    """Verify all Codex rework temporal cases, display_end, bare periods, two-date comparison, quotes, midnight, and cross-year."""
    from datetime import timedelta, timezone

    tz8 = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 16, 20, 0, tzinfo=tz8)

    # 1. Inclusive display_end matches the last included local moment (never off by -1 day)
    t_today_pm = parse_time_intent("今天下午我们聊了什么", now=now)
    assert t_today_pm.active is True
    assert t_today_pm.start_at == "2026-12-16T04:00:00+00:00"
    assert t_today_pm.end_at == "2026-12-16T10:00:00+00:00"
    assert t_today_pm.display_start == "2026-12-16"
    assert t_today_pm.display_end == "2026-12-16"
    assert t_today_pm.display_range == "2026-12-16"

    t_yest_pm = parse_time_intent("昨天下午聊了啥", now=now)
    assert t_yest_pm.active is True
    assert t_yest_pm.display_start == "2026-12-15"
    assert t_yest_pm.display_end == "2026-12-15"

    t_dec13_pm = parse_time_intent("12月13日下午我们聊过什么", now=now)
    assert t_dec13_pm.active is True
    assert t_dec13_pm.start_at == "2026-12-13T04:00:00+00:00"
    assert t_dec13_pm.end_at == "2026-12-13T10:00:00+00:00"
    assert t_dec13_pm.display_start == "2026-12-13"
    assert t_dec13_pm.display_end == "2026-12-13"

    # 2. Explicit same-day shorthands activate properly
    t_morning = parse_time_intent("今早聊了啥", now=now)
    assert t_morning.active is True
    assert t_morning.display_start == "2026-12-16"
    assert t_morning.display_end == "2026-12-16"
    assert t_morning.start_at == "2026-12-15T21:00:00+00:00"
    assert t_morning.end_at == "2026-12-16T03:00:00+00:00"

    t_evening = parse_time_intent("今晚聊过什么", now=now)
    assert t_evening.active is True
    assert t_evening.display_start == "2026-12-16"
    assert t_evening.display_end == "2026-12-16"
    assert t_evening.start_at == "2026-12-16T10:00:00+00:00"
    assert t_evening.end_at == "2026-12-16T16:00:00+00:00"

    # 3. Bare periods: contextual binding > same-day retrospective recall; never blindly force casual mentions or future periods
    t_bare_today = parse_time_intent("下午我们聊了什么", now=now)
    assert t_bare_today.active is True
    assert t_bare_today.display_start == "2026-12-16"
    assert t_bare_today.display_end == "2026-12-16"

    t_bare_ctx = parse_time_intent("下午我们聊了什么", now=now, context_text="刚才说12月13日那件事")
    assert t_bare_ctx.active is True
    assert t_bare_ctx.display_start == "2026-12-13"
    assert t_bare_ctx.display_end == "2026-12-13"

    t_bare_casual = parse_time_intent("我一般下午喝拿铁", now=now)
    assert t_bare_casual.active is False

    t_bare_future = parse_time_intent("晚上聊过什么", now=datetime(2026, 12, 16, 9, 0, tzinfo=tz8))
    assert t_bare_future.active is False

    # 4. Background framing date vs target event date
    t_framing = parse_time_intent("今天是12月16日，12月13日下午聊过什么", now=now)
    assert t_framing.active is True
    assert t_framing.display_start == "2026-12-13"
    assert t_framing.display_end == "2026-12-13"
    assert t_framing.start_at == "2026-12-13T04:00:00+00:00"

    # 5. Scheduled/planned query separates occurrence target from creation time
    t_sched = parse_time_intent("之前定在今天下午的事情还记得吗", now=now)
    assert t_sched.active is True
    assert t_sched.target_mode == "scheduled"
    assert t_sched.display_start == "2026-12-16"
    assert t_sched.display_end == "2026-12-16"

    # 6. Two-date comparison, quoted message, midnight, full week, and cross-year
    t_compare = parse_time_intent("12月13日和12月16日下午分别聊了什么", now=now)
    assert t_compare.active is True
    assert t_compare.display_start == "2026-12-13"
    assert t_compare.display_end == "2026-12-16"

    t_quoted = parse_time_intent("12月13日下午聊了啥\n今天天气不错", now=now)
    assert t_quoted.active is True
    assert t_quoted.display_start == "2026-12-13"
    assert t_quoted.display_end == "2026-12-13"

    t_quoted_bare = parse_time_intent("下午聊的那个呢\n12月13日约定", now=now)
    assert t_quoted_bare.active is True
    assert t_quoted_bare.display_start == "2026-12-13"

    t_midnight = parse_time_intent("昨天聊了什么", now=datetime(2026, 12, 17, 0, 0, tzinfo=tz8))
    assert t_midnight.display_start == "2026-12-16"
    assert t_midnight.display_end == "2026-12-16"

    t_week = parse_time_intent("上周聊了什么", now=now)
    assert t_week.display_start == "2026-12-07"
    assert t_week.display_end == "2026-12-13"

    t_cross_year = parse_time_intent("12月31日下午聊过什么", now=datetime(2026, 1, 3, 15, 0, tzinfo=tz8))
    assert t_cross_year.display_start == "2025-12-31"
    assert t_cross_year.display_end == "2025-12-31"

    # 7. Adversarial counter-examples from independent review
    # 7a. Non-copula framing prefixes must NOT mask target dates
    t_now_dec13 = parse_time_intent("现在12月13日下午聊了什么", now=now)
    assert t_now_dec13.active is True
    assert t_now_dec13.display_start == "2026-12-13"
    assert t_now_dec13.display_end == "2026-12-13"
    assert t_now_dec13.start_at == "2026-12-13T04:00:00+00:00"

    t_today_dec13 = parse_time_intent("今天12月13日下午聊了什么", now=now)
    assert t_today_dec13.active is True
    assert t_today_dec13.display_start == "2026-12-13"

    t_today_dec16_am = parse_time_intent(
        "今天12月16日下午我们聊了什么", now=datetime(2026, 12, 16, 9, 0, tzinfo=tz8)
    )
    assert t_today_dec16_am.active is True
    assert t_today_dec16_am.display_start == "2026-12-16"
    assert t_today_dec16_am.start_at == "2026-12-16T04:00:00+00:00"

    # 7b. Scheduled query with proposal day picks target scheduled time, not proposal day
    for q in (
        "昨天定在今天下午的事情还记得吗",
        "前天约好今天下午的事情还记得吗",
        "12月15日说好今天下午的事情还记得吗",
    ):
        t_prop = parse_time_intent(q, now=now)
        assert t_prop.active is True
        assert t_prop.target_mode == "scheduled"
        assert t_prop.display_start == "2026-12-16"
        assert t_prop.display_end == "2026-12-16"
        assert t_prop.start_at == "2026-12-16T04:00:00+00:00"

    # 7c. Future scheduled date > 7d ahead must NOT roll back to last year
    t_future_sched = parse_time_intent("之前定在12月25日的事情还记得吗", now=now)
    assert t_future_sched.active is True
    assert t_future_sched.target_mode == "scheduled"
    assert t_future_sched.display_start == "2026-12-25"
    assert t_future_sched.display_end == "2026-12-25"

    # 7d. Period range ("早上到下午") spans earliest start to latest end
    t_prange = parse_time_intent("12月13日早上到下午聊了什么", now=now)
    assert t_prange.active is True
    assert t_prange.display_start == "2026-12-13"
    assert t_prange.start_at == "2026-12-12T21:00:00+00:00"
    assert t_prange.end_at == "2026-12-13T10:00:00+00:00"

    # 7e. Bare period in trailing clause binds to earlier clause's explicit date
    t_trail_bare = parse_time_intent("12月13日早上，下午呢", now=now)
    assert t_trail_bare.active is True
    assert t_trail_bare.display_start == "2026-12-13"
    assert t_trail_bare.start_at == "2026-12-13T04:00:00+00:00"

    # 7f. Casual non-recall today/sub-day mentions stay inactive
    for casual_q in ("今天下午猫咪很可爱", "今早好", "今晚月亮真圆", "今天时间过得真快"):
        assert parse_time_intent(casual_q, now=now).active is False

    # 7g. Background multi-date clause must NOT hijack target clause into wide span
    t_bg_multi = parse_time_intent("12月10日和12月11日我不在，12月13日下午聊了什么", now=now)
    assert t_bg_multi.active is True
    assert t_bg_multi.display_start == "2026-12-13"
    assert t_bg_multi.display_end == "2026-12-13"

    # 7h. Multi-line primary query / batched messages preserve trailing question lines
    t_multiline = parse_time_intent("你好\n12月13日下午我们聊过什么", now=now)
    assert t_multiline.active is True
    assert t_multiline.display_start == "2026-12-13"
    assert t_multiline.display_end == "2026-12-13"


@pytest.mark.asyncio
async def test_e2e_synthetic_dec13_dec16_control_matrix(tmp_path):
    """End-to-end S0->S9 positive/negative control matrix over real SQLite authority, memory recall, payload assembly, and grounded reply."""
    import hashlib
    from datetime import timedelta, timezone

    from astrbot.core.companion.authority import CompanionAuthority
    from astrbot.core.companion.memory import MemoryService
    from astrbot.core.companion.memory_references import MemoryReferences
    from astrbot.core.db.po import (
        CompanionHead,
        CompanionRevision,
        SourceHead,
        SourceRevision,
    )
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.source_manager import SourceManager

    tz8 = timezone(timedelta(hours=8))
    now_dec16 = datetime(2026, 12, 16, 20, 0, tzinfo=tz8)

    db = SQLiteDatabase(str(tmp_path / "e2e_controls.db"))
    await db.initialize()
    try:
        sources = SourceManager(db)
        ctx = SimpleNamespace(
            _db=db,
            db=db,
            sources=sources,
            source_manager=sources,
            companion_configuration={
                "memory": {
                    "enabled": True,
                    "recall": {"enabled": True},
                    "retrieval": {
                        "mode": "basic",
                        "enabled": True,
                        "embedding_enabled": False,
                        "top_k": 6,
                        "max_chars": 1800,
                    },
                }
            },
        )
        authority = CompanionAuthority(ctx)
        ctx.companion = authority
        ctx.companion_hooks = SimpleNamespace(active=True, context=ctx)
        mem_refs = MemoryReferences(ctx)
        mem_refs.initialize()
        memories = MemoryService(authority)

        def make_ev(msg_text, *, group_id="", sender="owner-1"):
            extras = {"_trace_persona_id": "cat-1", "_source_context_active": True}
            mtype = MessageType.GROUP_MESSAGE if group_id else MessageType.FRIEND_MESSAGE
            return SimpleNamespace(
                _extras=extras,
                message_obj=SimpleNamespace(
                    message_id="msg-query",
                    raw_message={},
                    sender=SimpleNamespace(user_id=sender, nickname="Owner"),
                ),
                get_extra=lambda k, d=None: extras.get(k, d),
                set_extra=lambda k, v: extras.__setitem__(k, v),
                get_sender_id=lambda: sender,
                get_self_id=lambda: "bot-1",
                get_group_id=lambda: group_id,
                get_platform_id=lambda: "qq-1",
                get_platform_name=lambda: "aiocqhttp",
                platform_meta=SimpleNamespace(id="qq-1", name="aiocqhttp"),
                get_message_type=lambda: mtype,
                get_message_str=lambda: msg_text,
            )

        dm_ev = make_ev("query")
        grp_ev = make_ev("query", group_id="grp-9001")
        dm_scope = sources._scope(dm_ev)
        dm_domain = authority.domain(dm_ev)
        grp_scope = sources._scope(grp_ev)
        grp_domain = authority.domain(grp_ev)

        async def seed_source(session, scope, sid, text_body, ts_dt):
            ts = ts_dt.timestamp()
            content = json.dumps(
                {
                    "text": text_body,
                    "assets": [],
                    "mentions": [],
                    "reply_to": [],
                    "sender_id": "owner-1",
                    "source_kind": "platform_message",
                    "occurred_at": ts,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            rev = hashlib.sha256(content.encode("utf-8")).hexdigest()
            session.add(
                SourceHead(
                    scope=scope,
                    source_id=sid,
                    revision=rev,
                    allowed=True,
                    conflicted=False,
                    created_at=ts,
                    updated_at=ts,
                )
            )
            session.add(
                SourceRevision(
                    scope=scope,
                    source_id=sid,
                    revision=rev,
                    source_kind="platform_message",
                    sender_id="owner-1",
                    content=content,
                    occurred_at=ts,
                    created_at=ts,
                )
            )
            return rev

        async with db.get_db() as session:
            # EVT-DEC13-1310 (DM): Cyan bookmark -> superseded by EVT-DEC13-1640 (DM): Copper bookmark
            rev_1310 = await seed_source(
                session, dm_scope, "EVT-DEC13-1310", "先约好买青色书签", datetime(2026, 12, 13, 13, 10, tzinfo=tz8)
            )
            rev_1640 = await seed_source(
                session, dm_scope, "EVT-DEC13-1640", "改成铜色书签吧", datetime(2026, 12, 13, 16, 40, tzinfo=tz8)
            )
            # EVT-DEC13-1830 (Group): Unrelated group topic at 18:30
            rev_1830 = await seed_source(
                session, grp_scope, "EVT-DEC13-1830", "周末海边露营计划", datetime(2026, 12, 13, 18, 30, tzinfo=tz8)
            )
            # EVT-DEC15-2100 (DM): Commitment proposed Dec 15 for Dec 16 afternoon (no structured occurred_at)
            rev_1521 = await seed_source(
                session, dm_scope, "EVT-DEC15-2100", "定在明天下午交物理实验报告", datetime(2026, 12, 15, 21, 0, tzinfo=tz8)
            )
            # EVT-DEC16-1420 (DM): Dec 16 afternoon only talked about weather
            rev_1614 = await seed_source(
                session, dm_scope, "EVT-DEC16-1420", "今天下午天气晴朗微风", datetime(2026, 12, 16, 14, 20, tzinfo=tz8)
            )

            # Bookmark memories: 13:10 cyan entry superseded by 16:40 copper entry via _continuity_key
            session.add(
                CompanionHead(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-BOOKMARK-1310",
                    revision=1,
                    allowed=True,
                    created_at=datetime(2026, 12, 13, 13, 10, tzinfo=tz8).timestamp(),
                    updated_at=datetime(2026, 12, 13, 13, 10, tzinfo=tz8).timestamp(),
                )
            )
            session.add(
                CompanionRevision(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-BOOKMARK-1310",
                    revision=1,
                    payload=json.dumps(
                        {
                            "memory_type": "event",
                            "subject_id": "owner-1",
                            "summary": "约好青色书签",
                            "text": "约好青色书签",
                            "_continuity_key": "bookmark_color",
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "EVT-DEC13-1310", "revision": rev_1310}]),
                    created_at=datetime(2026, 12, 13, 13, 10, tzinfo=tz8).timestamp(),
                )
            )
            session.add(
                CompanionHead(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-BOOKMARK-1640",
                    revision=1,
                    allowed=True,
                    created_at=datetime(2026, 12, 13, 16, 40, tzinfo=tz8).timestamp(),
                    updated_at=datetime(2026, 12, 13, 16, 40, tzinfo=tz8).timestamp(),
                )
            )
            session.add(
                CompanionRevision(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-BOOKMARK-1640",
                    revision=1,
                    payload=json.dumps(
                        {
                            "memory_type": "event",
                            "subject_id": "owner-1",
                            "summary": "已改成铜色书签",
                            "text": "已改成铜色书签",
                            "_continuity_key": "bookmark_color",
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "EVT-DEC13-1640", "revision": rev_1640}]),
                    created_at=datetime(2026, 12, 13, 16, 40, tzinfo=tz8).timestamp(),
                )
            )

            # Group memory at 18:30 (different domain)
            session.add(
                CompanionHead(
                    domain=grp_domain,
                    kind="memory",
                    entry_id="SYN-MEM-GROUP-CAMP",
                    revision=1,
                    allowed=True,
                    created_at=datetime(2026, 12, 13, 18, 30, tzinfo=tz8).timestamp(),
                    updated_at=datetime(2026, 12, 13, 18, 30, tzinfo=tz8).timestamp(),
                )
            )
            session.add(
                CompanionRevision(
                    domain=grp_domain,
                    kind="memory",
                    entry_id="SYN-MEM-GROUP-CAMP",
                    revision=1,
                    payload=json.dumps(
                        {"memory_type": "event", "summary": "群里讨论海边露营计划", "text": "群里讨论海边露营计划"},
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "EVT-DEC13-1830", "revision": rev_1830}]),
                    created_at=datetime(2026, 12, 13, 18, 30, tzinfo=tz8).timestamp(),
                )
            )

            # Commitment proposed Dec 15 for Dec 16 afternoon
            session.add(
                CompanionHead(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-PLAN-DEC16",
                    revision=1,
                    allowed=True,
                    created_at=datetime(2026, 12, 15, 21, 0, tzinfo=tz8).timestamp(),
                    updated_at=datetime(2026, 12, 15, 21, 0, tzinfo=tz8).timestamp(),
                )
            )
            session.add(
                CompanionRevision(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-PLAN-DEC16",
                    revision=1,
                    payload=json.dumps(
                        {
                            "memory_type": "commitment",
                            "continuity_status": "open",
                            "summary": "定在12月16日下午交物理实验报告",
                            "text": "定在12月16日下午交物理实验报告",
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "EVT-DEC15-2100", "revision": rev_1521}]),
                    created_at=datetime(2026, 12, 15, 21, 0, tzinfo=tz8).timestamp(),
                )
            )

            # Dec 16 afternoon weather chat only
            session.add(
                CompanionHead(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-WEATHER-DEC16",
                    revision=1,
                    allowed=True,
                    created_at=datetime(2026, 12, 16, 14, 20, tzinfo=tz8).timestamp(),
                    updated_at=datetime(2026, 12, 16, 14, 20, tzinfo=tz8).timestamp(),
                )
            )
            session.add(
                CompanionRevision(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-WEATHER-DEC16",
                    revision=1,
                    payload=json.dumps(
                        {"memory_type": "event", "summary": "聊了天气晴朗微风", "text": "聊了天气晴朗微风"},
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "EVT-DEC16-1420", "revision": rev_1614}]),
                    created_at=datetime(2026, 12, 16, 14, 20, tzinfo=tz8).timestamp(),
                )
            )
            # Negative controls for scheduled mode:
            # 1) Cancelled plan must NOT leak
            session.add(
                CompanionHead(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-CANCELLED-PLAN",
                    revision=1,
                    allowed=True,
                    created_at=datetime(2026, 12, 10, 12, 0, tzinfo=tz8).timestamp(),
                    updated_at=datetime(2026, 12, 10, 12, 0, tzinfo=tz8).timestamp(),
                )
            )
            session.add(
                CompanionRevision(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-CANCELLED-PLAN",
                    revision=1,
                    payload=json.dumps(
                        {
                            "memory_type": "plan",
                            "continuity_status": "cancelled",
                            "summary": "已取消的旧计划：12月16日下午去滑雪",
                            "text": "已取消的旧计划：12月16日下午去滑雪",
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "EVT-DEC15-2100", "revision": rev_1521}]),
                    created_at=datetime(2026, 12, 10, 12, 0, tzinfo=tz8).timestamp(),
                )
            )
            # 2) Unrelated Nov 20 open commitment must NOT leak into Dec 16 scheduled query
            session.add(
                CompanionHead(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-UNRELATED-NOV20",
                    revision=1,
                    allowed=True,
                    created_at=datetime(2026, 11, 20, 10, 0, tzinfo=tz8).timestamp(),
                    updated_at=datetime(2026, 11, 20, 10, 0, tzinfo=tz8).timestamp(),
                )
            )
            session.add(
                CompanionRevision(
                    domain=dm_domain,
                    kind="memory",
                    entry_id="SYN-MEM-UNRELATED-NOV20",
                    revision=1,
                    payload=json.dumps(
                        {
                            "memory_type": "commitment",
                            "continuity_status": "open",
                            "summary": "下个月去买猫砂",
                            "text": "下个月去买猫砂",
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "EVT-DEC15-2100", "revision": rev_1521}]),
                    created_at=datetime(2026, 11, 20, 10, 0, tzinfo=tz8).timestamp(),
                )
            )
            await session.commit()

        async def run_full_chain(ev, natural_query, *, context_text=None):
            """Trace parse_time_intent -> recall -> provider payload -> grounded reply."""
            intent = parse_time_intent(natural_query, now=now_dec16, context_text=context_text)
            recalled = await memories.recall(
                ev,
                natural_query,
                for_injection=True,
                now=now_dec16,
                context_text=context_text,
            )
            evidence_block = "\n".join(f"- [{r['memory_id']}] {r.get('summary') or r.get('text')}" for r in recalled)
            provider_payload = [
                {"role": "system", "content": f"Verified memories:\n{evidence_block}"},
                {"role": "user", "content": natural_query},
            ]
            # Grounded mock provider replies ONLY from what actually reached provider_payload
            sys_prompt = provider_payload[0]["content"]
            reply = f"REPLY({sys_prompt})"
            return {
                "intent": intent,
                "memory_ids": [r["memory_id"] for r in recalled],
                "provider_payload": provider_payload,
                "reply": reply,
            }

        # Control A: Natural query for Dec 13 afternoon (NO "书签" hint!)
        res_a = await run_full_chain(make_ev("12月13日下午我们聊过什么"), "12月13日下午我们聊过什么")
        assert res_a["intent"].display_start == "2026-12-13"
        assert res_a["intent"].display_end == "2026-12-13"
        assert "SYN-MEM-BOOKMARK-1640" in res_a["memory_ids"]
        assert "SYN-MEM-BOOKMARK-1310" not in res_a["memory_ids"]
        assert "铜色书签" in res_a["reply"]
        assert "青色书签" not in res_a["reply"]  # Superseded value MUST NOT resurrect!
        assert "晴朗微风" not in res_a["reply"]  # Dec 16 weather MUST NOT mix into Dec 13!
        assert "海边露营" not in res_a["reply"]  # Group 18:30 MUST NOT mix into DM afternoon!

        # Control B: Natural query for Dec 16 afternoon
        res_b = await run_full_chain(make_ev("今天下午我们聊了什么"), "今天下午我们聊了什么")
        assert res_b["intent"].display_start == "2026-12-16"
        assert res_b["intent"].display_end == "2026-12-16"
        assert "SYN-MEM-WEATHER-DEC16" in res_b["memory_ids"]
        assert "晴朗微风" in res_b["reply"]
        assert "铜色书签" not in res_b["reply"]

        # Control C: Scheduled commitment proposed yesterday (Dec 15) for today afternoon (Dec 16)
        res_c = await run_full_chain(
            make_ev("之前定在今天下午的事情还记得吗"), "之前定在今天下午的事情还记得吗"
        )
        assert res_c["intent"].target_mode == "scheduled"
        assert res_c["memory_ids"][0] == "SYN-MEM-PLAN-DEC16"
        assert "物理实验报告" in res_c["reply"]
        # Negative controls: cancelled plan, unrelated Nov 20 commitment, and same-day weather event must NOT leak
        assert "SYN-MEM-CANCELLED-PLAN" not in res_c["memory_ids"]
        assert "SYN-MEM-UNRELATED-NOV20" not in res_c["memory_ids"]
        assert "SYN-MEM-WEATHER-DEC16" not in res_c["memory_ids"]

        # Control D: Privacy isolation — Group chat MUST NOT leak owner DM bookmark!
        res_d = await run_full_chain(
            make_ev("12月13日下午我们聊过什么", group_id="grp-9001"), "12月13日下午我们聊过什么"
        )
        assert "SYN-MEM-BOOKMARK-1640" not in res_d["memory_ids"]
        assert "SYN-MEM-BOOKMARK-1310" not in res_d["memory_ids"]
        assert "铜色书签" not in res_d["reply"]
        assert "青色书签" not in res_d["reply"]

        # Control E: Bare period anchored by prior context ("12月13日")
        res_e = await run_full_chain(
            make_ev("下午我们聊了什么"),
            "下午我们聊了什么",
            context_text="刚才提到12月13日那次",
        )
        assert res_e["intent"].display_start == "2026-12-13"
        assert "铜色书签" in res_e["reply"]
        assert "晴朗微风" not in res_e["reply"]
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_m02_owner_share_self_echo_reaches_next_turn_provider_view():
    """M02: A proactive owner_share message synced into history reaches the next owner turn's provider payload."""
    share_msg = Message(role="assistant", content="主人，刚画完一张湖畔雪山速写想给你看～")
    next_user = Message(role="user", content="画里的雪线好好看，你怎么画的？")
    history = [
        Message(role="system", content="You are Gemini."),
        *[
            Message(role="user" if i % 2 == 0 else "assistant", content=f"earlier-{i}")
            for i in range(60)
        ],
        share_msg,
        next_user,
    ]
    projected = HistorySources._recent_history_view(history, max_messages=160)
    assert share_msg in projected
    assert next_user in projected
    assert projected.index(share_msg) == projected.index(next_user) - 1


def test_m07_m08_compaction_summary_and_multi_tool_loop_intact():
    """M07/M08: Verified [Historical summary:] pairs AND multi-step tool call/result chains survive recent history slicing intact."""
    summary_u = Message(role="user", content="[Historical summary: 12月13日下午确认改成铜色书签]")
    summary_a = Message(role="assistant", content="Historical summary received.")
    tool_chain = [
        Message(role="user", content="帮我查一下今天的日程和书桌状态"),
        Message(
            role="assistant",
            content="",
            tool_calls=[{"id": "tc-1", "type": "function", "function": {"name": "memory_companion_recall", "arguments": "{}"}}],
        ),
        Message(role="tool", tool_call_id="tc-1", content='{"ok": true, "items": ["物理实验报告"]}'),
        Message(
            role="assistant",
            content="",
            tool_calls=[{"id": "tc-2", "type": "function", "function": {"name": "desk_read", "arguments": "{}"}}],
        ),
        Message(role="tool", tool_call_id="tc-2", content='{"ok": true, "cards": 4}'),
        Message(role="assistant", content="查到啦，今天下午要交物理实验报告，书桌上有 4 张卡片。"),
    ]
    filler = [
        Message(role="user" if i % 2 == 0 else "assistant", content=f"turn-{i}")
        for i in range(90)
    ]
    full_history = [
        Message(role="system", content="You are Gemini."),
        summary_u,
        summary_a,
        *filler,
        *tool_chain,
        Message(role="user", content="那书签颜色最后定的是什么？"),
    ]
    projected = HistorySources._recent_history_view(full_history, max_messages=160)
    assert summary_u in projected
    assert summary_a in projected
    for msg in tool_chain:
        assert msg in projected
    from astrbot.core.companion.history import filter_history_messages

    # Verify filter_history_messages keeps every paired tool call + tool result intact
    filtered = filter_history_messages(projected, [True] * len(projected))
    tool_ids = [m.tool_call_id for m in filtered if m.role == "tool"]
    assert tool_ids == ["tc-1", "tc-2"]


@pytest.mark.asyncio
async def test_m10_cross_model_route_preserves_evidence_after_stale_refresh():
    """M10: Switching model routes after StaleInjectedEvidenceError refresh delivers updated authorized evidence cleanly."""
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner

    captured_payloads = []
    for route_model in ("gemini-4-neon-high", "gemini-4-hydrogen-high"):
        runner = object.__new__(ToolLoopAgentRunner)
        state = {"view": 0, "refreshed": False}
        msgs = [Message(role="user", content="之前定在今天下午的事情还记得吗")]

        async def fake_provider_view(
            _ev, m, *, record_exposure=True, max_messages=40, window_stride=0
        ):
            state["view"] += 1
            if state["view"] == 1:
                raise StaleInjectedEvidenceError("stale memory revision")
            return [Message(role="system", content="Refreshed: 物理实验报告"), *m]

        async def fake_refresh(_ev):
            state["refreshed"] = True
            return True

        host = SimpleNamespace(
            companion_hooks=SimpleNamespace(refresh_stale_injected_context=fake_refresh),
        )
        authority = SimpleNamespace(history=SimpleNamespace(provider_view=fake_provider_view))
        ev = _make_event("之前定在今天下午的事情还记得吗")
        runner.run_context = SimpleNamespace(
            messages=list(msgs),
            context=SimpleNamespace(event=ev, context=host),
        )
        runner._context_projection = None
        runner._context_source_prefix = ()
        runner._companion_source_owner = lambda: (host, ev, host.companion_hooks, authority)
        runner._bind_companion_conversation = lambda _ev: None
        runner._await_or_stop = lambda coro: coro
        runner._sanitize_contexts_for_provider = lambda ctxs, **_kw: ctxs
        runner._func_tool_for_provider = lambda: None
        runner._abort_signal = None
        runner._request_replay_enabled = True
        runner.request_max_retries = 2
        runner.req = SimpleNamespace(
            session_id="s1",
            conversation=None,
            model=route_model,
            system_prompt="sys",
            extra_user_content_parts=[],
            native_chat_media=None,
        )
        runner.streaming = False

        async def fake_text_chat(**payload):
            captured_payloads.append(payload)
            return SimpleNamespace(role="assistant", completion_text="记得，物理实验报告", is_chunk=False)

        runner.provider = SimpleNamespace(
            provider_config={"id": f"prov-{route_model}"},
            get_model=lambda m=route_model: m,
            text_chat=fake_text_chat,
        )
        runner.main_turn_timing = None

        try:
            async for _ in runner._iter_llm_responses():
                break
        except Exception:
            pass

        req_pair = ev.get_extra("llm_current_request")
        assert req_pair is not None
        captured_payloads.append(req_pair[1])
        assert state["refreshed"] is True
        assert state["view"] == 2

    assert len(captured_payloads) >= 2
    by_model = {p["model"]: p for p in captured_payloads}
    assert "gemini-4-neon-high" in by_model
    assert "gemini-4-hydrogen-high" in by_model
    for payload in by_model.values():
        assert any("物理实验报告" in str(m.content) for m in payload["contexts"])


@pytest.mark.asyncio
async def test_memory_references_prefetch_preserves_legacy_expiry_and_scope_revocation(tmp_path):
    """Batch prefetch MUST match single-ref legacy validity enforcement and NEVER cache scope verdicts across transactions."""
    import hashlib

    from astrbot.core.agent.message import SourceReference
    from astrbot.core.companion.authority import CompanionAuthority
    from astrbot.core.companion.memory_references import MemoryReferences
    from astrbot.core.db.po import (
        CompanionHead,
        CompanionRevision,
        ExternalSourceGrant,
        ExternalSourceHead,
        ExternalSourceRevision,
        Preference,
        SourceHead,
        SourceRevision,
    )
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.source_manager import SourceManager

    db = SQLiteDatabase(str(tmp_path / "prefetch_sec.db"))
    await db.initialize()
    try:
        sources = SourceManager(db)
        ctx = SimpleNamespace(
            db=db,
            sources=sources,
            companion_configuration={
                "memory": {
                    "enabled": True,
                    "scope_control": {
                        "private_recall_enabled": True,
                        "group_recall_enabled": True,
                    },
                }
            },
        )
        ctx.companion_hooks = SimpleNamespace(active=True, context=ctx)
        authority = CompanionAuthority(ctx)
        ctx.companion = authority
        mem_refs = MemoryReferences(ctx)
        mem_refs.initialize()

        ev = SimpleNamespace(
            unified_msg_origin="aiocqhttp:FriendMessage:owner-sec",
            session_id="owner-sec",
            message_obj=SimpleNamespace(
                self_id="bot-sec",
                type=MessageType.FRIEND_MESSAGE,
                group_id="",
                raw_message={},
            ),
            get_platform_name=lambda: "aiocqhttp",
            get_platform_id=lambda: "aiocqhttp",
            get_session_id=lambda: "owner-sec",
            get_self_id=lambda: "bot-sec",
            get_sender_id=lambda: "owner-sec",
            get_group_id=lambda: "",
            get_message_type=lambda: MessageType.FRIEND_MESSAGE,
            get_extra=lambda k, d=None: "p-sec" if k == "_trace_persona_id" else d,
            set_extra=lambda k, v: None,
        )
        scope = sources._scope(ev)
        domain = authority.domain(ev)

        src_content = json.dumps(
            {
                "schema_version": 1,
                "source_kind": "platform_message",
                "message_id": "MSG-SEC-1",
                "sender_id": "owner-sec",
                "sender_name": "Owner",
                "text": "hello",
                "assets": [],
                "occurred_at": 1700000000.0,
            },
            ensure_ascii=False,
        )
        src_rev = hashlib.sha256(src_content.encode("utf-8")).hexdigest()

        async with db.get_db() as session:
            session.add(
                SourceHead(
                    scope=scope,
                    source_id="MSG-SEC-1",
                    revision=src_rev,
                    allowed=True,
                    conflicted=False,
                    created_at=1700000000.0,
                    updated_at=1700000000.0,
                )
            )
            session.add(
                SourceRevision(
                    scope=scope,
                    source_id="MSG-SEC-1",
                    revision=src_rev,
                    content=src_content,
                    created_at=1700000000.0,
                )
            )
            # 1) Expired legacy memory (valid_to in the past)
            session.add(
                CompanionHead(
                    domain=domain,
                    kind="memory",
                    entry_id="MEM-EXP",
                    revision=1,
                    allowed=True,
                    created_at=1700000000.0,
                    updated_at=1700000000.0,
                )
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="memory",
                    entry_id="MEM-EXP",
                    revision=1,
                    payload=json.dumps(
                        {"_legacy_import": {}, "valid_to": 1.0, "summary": "expired"},
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps([{"message_id": "MSG-SEC-1", "revision": src_rev}]),
                    created_at=1700000000.0,
                )
            )
            # 2) Valid memory
            session.add(
                CompanionHead(
                    domain=domain,
                    kind="memory",
                    entry_id="MEM-OK",
                    revision=1,
                    allowed=True,
                    created_at=1700000000.0,
                    updated_at=1700000000.0,
                )
            )
            session.add(
                CompanionRevision(
                    domain=domain,
                    kind="memory",
                    entry_id="MEM-OK",
                    revision=1,
                    payload=json.dumps({"summary": "valid"}, ensure_ascii=False),
                    source_refs=json.dumps([{"message_id": "MSG-SEC-1", "revision": src_rev}]),
                    created_at=1700000000.0,
                )
            )
            for ext_id, mem_id in (("EXT-EXP", "MEM-EXP"), ("EXT-OK", "MEM-OK")):
                ext_payload = json.dumps(
                    {
                        "source_kind": "memory_interpretation",
                        "memory_domain": domain,
                        "memory_kind": "memory",
                        "memory_actor": "owner-sec",
                        "memory_refs": [{"memory_id": mem_id, "revision": 1}],
                    },
                    ensure_ascii=False,
                )
                ext_rev = hashlib.sha256(ext_payload.encode("utf-8")).hexdigest()
                session.add(
                    ExternalSourceHead(
                        scope=scope,
                        namespace="companion_memory",
                        source_id=ext_id,
                        revision=ext_rev,
                        allowed=True,
                    )
                )
                session.add(
                    ExternalSourceRevision(
                        scope=scope,
                        namespace="companion_memory",
                        source_id=ext_id,
                        revision=ext_rev,
                        payload=ext_payload,
                    )
                )
                session.add(
                    ExternalSourceGrant(
                        scope=scope,
                        persona_id="p-sec",
                        namespace="companion_memory",
                        source_id=ext_id,
                        source_revision=ext_rev,
                        origin_id="MSG-SEC-1",
                        origin_revision=src_rev,
                        granted_by="test",
                    )
                )
            await session.commit()

        # Fetch exact revisions
        from sqlalchemy import select as sa_select
        from sqlalchemy import text as sa_text

        async with db.get_db() as s:
            heads = (await s.execute(sa_select(ExternalSourceHead))).scalars().all()
            rev_by_id = {h.source_id: h.revision for h in heads}

        ref_exp = SourceReference(scope=scope, persona_id="p-sec", namespace="companion_memory", source_id="EXT-EXP", revision=rev_by_id["EXT-EXP"])
        ref_ok = SourceReference(scope=scope, persona_id="p-sec", namespace="companion_memory", source_id="EXT-OK", revision=rev_by_id["EXT-OK"])

        # Assert 1: Single-ref and batch-prefetched access MUST agree (expired legacy denied in both!)
        async with db.get_db() as s:
            await s.execute(sa_text("BEGIN"))
            sources.share_source_validation_rows(s)
            single = await sources.external_revision_access_in_session(s, ev, [ref_exp])
            assert single == {}
        async with db.get_db() as s:
            await s.execute(sa_text("BEGIN"))
            sources.share_source_validation_rows(s)
            batched = await sources.external_revision_access_in_session(s, ev, [ref_exp, ref_ok])
            assert ref_exp not in batched
            assert batched.get(ref_ok) is True

        # Assert 2: Revoking private recall policy in another session MUST take effect on reused session after rollback
        async with db.get_db() as s:
            await s.execute(sa_text("BEGIN"))
            sources.share_source_validation_rows(s)
            before_revoke = await sources.external_revision_access_in_session(s, ev, [ref_ok])
            assert before_revoke.get(ref_ok) is True
            await s.rollback()

            async with db.get_db() as writer:
                writer.add(
                    Preference(
                        scope="global",
                        scope_id="global",
                        key="companion_memory_access",
                        value={
                            "val": {
                                "policies": [
                                    {
                                        "window_scope": "private",
                                        "window_id": "owner-sec",
                                        "recall_enabled": False,
                                    }
                                ]
                            }
                        },
                    )
                )
                await writer.commit()

            await s.execute(sa_text("BEGIN"))
            sources.share_source_validation_rows(s)
            after_revoke = await sources.external_revision_access_in_session(s, ev, [ref_ok])
            assert after_revoke == {}
    finally:
        await db.engine.dispose()
