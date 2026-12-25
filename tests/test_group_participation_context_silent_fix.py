import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from astrbot.core.agent.message import Message, TextPart
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.companion.evidence import PreparedSource
from astrbot.core.companion.participation import (
    _GROUP_JOIN_SYSTEM_PROMPT,
    DirectAdmission,
    GroupAdmission,
    GroupAdmissionCoordinator,
    _is_active_same_speaker_followup,
    _select_nearby_group_keys,
    load_direct_group_nearby_refs,
    should_join_group,
)
from astrbot.core.companion_hooks import (
    LIVE_REPLY_CHANNEL_INSTRUCTION,
    REPLY_CHANNEL_INSTRUCTION,
    CompanionHooks,
)
from astrbot.core.db.po import SourceHead
from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
    InternalAgentSubStage,
)
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.source_manager import SourceManager


class _FakeDB:
    def __init__(self, session_factory):
        self._factory = session_factory

    @asynccontextmanager
    async def get_db(self):
        async with self._factory() as session:
            yield session


class _FakeSources:
    def __init__(self, db, records, scope=""):
        self.database = db
        self._records = records
        self._fixed_scope = scope

    def _scope(self, event):
        return self._fixed_scope

    async def read_many_in_session(self, session, event, keys, states_only=False):
        out = {}
        for key in keys:
            rec = self._records.get(key)
            if rec is None:
                out[key] = {"state": "unavailable"}
            elif states_only:
                out[key] = {"state": rec.get("state", "available")}
            else:
                out[key] = dict(rec)
        return out

    @contextmanager
    def watch_recalls(self, watched):
        yield asyncio.Event()


class _FakeEvent:
    def __init__(self, *, sender_id, group_id, bot_id, text, message_id):
        self._extras = {}
        self.unified_msg_origin = (
            f"default:{'GroupMessage' if group_id else 'FriendMessage'}:{group_id or sender_id}"
        )
        self.message_obj = SimpleNamespace(message_id=message_id, group_id=group_id)
        self._sender_id = sender_id
        self._group_id = group_id
        self._bot_id = bot_id
        self._text = text
        self.is_at_or_wake_command = False

    def get_self_id(self):
        return self._bot_id

    def get_sender_id(self):
        return self._sender_id

    def get_group_id(self):
        return self._group_id

    def get_message_str(self):
        return self._text

    def get_messages(self):
        return []

    def get_platform_name(self):
        return "aiocqhttp"

    def is_private_chat(self):
        return not bool(self._group_id)

    def get_extra(self, k, default=None):
        return self._extras.get(k, default)

    def set_extra(self, k, v):
        self._extras[k] = v

    def is_stopped(self):
        return False


def _make_event(*, sender_id="88189588", group_id="655127877", bot_id="100000002", text="hello", message_id="m_cur"):
    ev = _FakeEvent(
        sender_id=sender_id,
        group_id=group_id,
        bot_id=bot_id,
        text=text,
        message_id=message_id,
    )
    return ev, ev._extras


def test_same_speaker_followup_rejects_prereply_cross_speaker_and_captionless():
    bot = "100000002"
    base_visible = [
        (("m1", "r1"), {"sender_id": "88189588", "occurred_at": 1000.0, "text": "hi"}),
        (
            ("b1", "rb1"),
            {
                "sender_id": bot,
                "occurred_at": 1040.0,
                "origin_source": {"message_id": "m1", "revision": "r1"},
                "text": "reply",
            },
        ),
    ]
    # 1. Message sent BEFORE bot reply finished (1025 < 1040) -> False
    prereply = [{"sender_id": "88189588", "occurred_at": 1025.0, "text": "还是塔菲可爱", "mentions": (), "reply_to": ()}]
    assert not _is_active_same_speaker_followup(base_visible + [(("m2", "r2"), prereply[0])], 2, prereply, bot)

    # 2. Cross-speaker merged batch -> False
    cross = [
        {"sender_id": "100000001", "occurred_at": 1045.0, "text": "图", "mentions": (), "reply_to": ()},
        {"sender_id": "88189588", "occurred_at": 1046.0, "text": "继续", "mentions": (), "reply_to": ()},
    ]
    assert not _is_active_same_speaker_followup(base_visible, 2, cross, bot)

    # 3. Captionless image only -> False
    img_only = [{"sender_id": "88189588", "occurred_at": 1045.0, "text": "", "assets": [{"kind": "Image"}], "mentions": (), "reply_to": ()}]
    assert not _is_active_same_speaker_followup(base_visible, 2, img_only, bot)

    # 4. Too long after reply (> 60s) -> False
    late = [{"sender_id": "88189588", "occurred_at": 1105.0, "text": "过了一分钟", "mentions": (), "reply_to": ()}]
    assert not _is_active_same_speaker_followup(base_visible, 2, late, bot)

    # 5. Clean single-speaker text strictly after reply within 60s -> True
    ok = [{"sender_id": "88189588", "occurred_at": 1052.0, "text": "真的吗", "mentions": (), "reply_to": ()}]
    assert _is_active_same_speaker_followup(base_visible, 2, ok, bot)
    receipt = base_visible[1][1]
    origin = receipt.pop("origin_source")
    receipt["origin_sources"] = [origin]
    assert _is_active_same_speaker_followup(base_visible, 2, ok, bot)
    receipt["origin_sources"].append({"message_id": "unknown", "revision": "r2"})
    assert not _is_active_same_speaker_followup(base_visible, 2, ok, bot)
    receipt.pop("origin_sources")
    receipt["origin_source"] = origin
    assert not _is_active_same_speaker_followup(
        base_visible, 2, [dict(ok[0], reply_to=["unknown"])], bot
    )
    base_visible[1][1]["occurred_at"] = None
    assert not _is_active_same_speaker_followup(base_visible, 2, ok, bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [False, True])
async def test_delivery_clock_preserves_first_receipt_and_conflict_checks(
    monkeypatch, media
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(SourceHead.metadata.create_all)
    manager = SourceManager(_FakeDB(async_sessionmaker(engine, expire_on_commit=False)))
    scope = '["aiocqhttp","default","42","GroupMessage","123"]'
    clock = SimpleNamespace(time=lambda: 1234.9)
    monkeypatch.setattr("astrbot.core.source_manager.time", clock)
    monkeypatch.setattr(
        "astrbot.core.source_manager.compact_inline_reference",
        lambda _: "owned://" + "a" * 64,
    )

    def receipt(mid, text="hello"):
        components = [{"type": "text", "data": {"text": text}}]
        if media:
            components.append({"type": "image", "data": {"file": "base64://YQ=="}})
        return manager.freeze_delivery(scope, mid, components)

    try:
        current = receipt("new")
        assert json.loads(current.content)["occurred_at"] == 1234
        first = await manager.record(current)
        legacy = receipt("old")
        content = legacy.content.replace('"occurred_at":1234', '"occurred_at":null')
        old = await manager.record(
            replace(
                legacy,
                content=content,
                revision=hashlib.sha256(content.encode()).hexdigest(),
            )
        )
        clock.time = lambda: 1500.2
        for original in (first, old):
            mid = original["message_id"]
            assert await manager.record(receipt(mid)) == {
                **original,
                "state": "duplicate",
            }
            assert (await manager.record(receipt(mid, "different")))[
                "state"
            ] == "ambiguous"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_passive_group_bursts_keep_speakers_separate_even_after_judgment():
    scope = '["aiocqhttp","default","42","GroupMessage","123"]'
    context = SimpleNamespace(sources=SimpleNamespace(_scope=lambda _: scope))
    owner = context.companion_hooks = SimpleNamespace(context=context, active=True)
    coordinator = GroupAdmissionCoordinator()

    def admit(sender, mid):
        event, _ = _make_event(
            sender_id=sender, bot_id="42", group_id="123", message_id=mid
        )
        event.set_extra(
            "_companion_group_admission",
            GroupAdmission(owner, scope, event.unified_msg_origin, mid, "r"),
        )
        coordinator.add(event)
        return event

    try:
        first = admit("1", "first")
        second = admit("2", "second")
        followup = admit("1", "followup")
        assert coordinator.start(first) == (followup,)
        later = admit("2", "later")
        assert coordinator.claim_all_pending(first) == ()
        assert second.get_extra("_companion_group_merged_into") is None
        assert coordinator.start(second) == (later,)
        assert later.get_extra("_companion_group_merged_into").source_id == "second"
    finally:
        coordinator.close()


@pytest.mark.asyncio
async def test_group_judge_retains_older_quotes_and_checks_their_live_sources():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(SourceHead.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    scope = '["aiocqhttp","default","42","GroupMessage","123"]'
    records = {
        (str(i), "r"): {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "1" if i < 19 else "2",
            "text": "猫猫刚才说过" if i == 0 else "真的吗",
            "occurred_at": 500 + i,
            "reply_to": ["0"] if i == 19 else [],
        }
        for i in range(20)
    }
    records["18", "r"].update(
        source_kind="protocol_accepted",
        sender_id="42",
        occurred_at=None,
        origin_source={"message_id": "17", "revision": "r"},
    )
    async with factory() as session:
        for sid, rev in records:
            session.add(SourceHead(scope=scope, source_id=sid, revision=rev))
        await session.commit()
    sources = _FakeSources(_FakeDB(factory), records, scope)
    provider = SimpleNamespace(
        get_model=lambda: "kimi-k2.8-preview", provider_config={"id": "p"}
    )
    judge = AsyncMock()
    context = SimpleNamespace(
        sources=sources,
        get_all_providers=lambda: [provider],
        llm_generate=judge,
        companion_configuration={
            "proactive": {"quiet_hours_start": 0, "quiet_hours_end": 0}
        },
    )
    context.companion_hooks = SimpleNamespace(context=context, active=True)
    event, _ = _make_event(sender_id="2", bot_id="42", group_id="123", message_id="19")
    admission = GroupAdmission(
        context.companion_hooks, scope, event.unified_msg_origin, "19", "r"
    )
    event.set_extra("_companion_group_admission", admission)
    try:
        judge.return_value = LLMResponse(role="assistant", completion_text="**JOIN**")
        assert await should_join_group(event, admission)
        kwargs = judge.call_args.kwargs
        excerpt = json.loads(kwargs["prompt"].split("\n\n")[0])
        assert excerpt[-1]["reply_context"][0]["text"] == "猫猫刚才说过"
        assert excerpt[-2]["replies"] == [excerpt[-3]["line"]]
        assert "几分钟内刚在本群发言" not in kwargs["prompt"]
        assert await kwargs["provider_guard"](provider)
        records["0", "r"]["state"] = "unavailable"
        assert not await kwargs["provider_guard"](provider)
        records["0", "r"]["state"] = "available"
        # A sparse group may have gone quiet overnight. Preserve its quoted
        # message, but don't present old chatter as the current conversation.
        records["19", "r"]["occurred_at"] = 16300
        assert await should_join_group(event, admission)
        prompt = judge.call_args.kwargs["prompt"]
        (current,) = json.loads(prompt.split("\n\n")[0])
        assert current["new"] and current["reply_context"][0]["text"] == "猫猫刚才说过"
        assert current["reply_context"][0]["seconds_before_new"] == 15800
        assert "几分钟内刚在本群发言" not in prompt
        assert not event.get_extra("_companion_group_context_sources")
        for verdict, finish in (("LISTEN, do not JOIN", "stop"), ("JOIN", "length")):
            judge.return_value = LLMResponse(
                role="assistant", completion_text=verdict, finish_reason=finish
            )
            assert not await should_join_group(event, admission)
        records["19", "r"]["state"] = "unavailable"
        judge.return_value = LLMResponse(role="assistant", completion_text="JOIN")
        assert not await should_join_group(event, admission)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_long_group_exchange_and_verified_direct_quotes(monkeypatch):
    from astrbot.core.message.components import Image, Reply

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(SourceHead.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    scope = '["aiocqhttp","default","42","GroupMessage","123"]'
    records = {
        (str(i), "r"): {
            "state": "available",
            "source_kind": "protocol_accepted" if i % 2 else "platform_message",
            "sender_id": "42" if i % 2 else "2",
            "text": f"turn {i}",
            "reply_to": [],
            "mentions": [],
            "occurred_at": 1000 + i,
        }
        for i in range(13)
    }
    async with factory() as session:
        for sid, rev in records:
            session.add(SourceHead(scope=scope, source_id=sid, revision=rev))
        await session.commit()
    judge = AsyncMock(
        return_value=LLMResponse(role="assistant", completion_text="JOIN")
    )
    provider = SimpleNamespace(
        get_model=lambda: "kimi-k2.8-preview", provider_config={"id": "p"}
    )
    context = SimpleNamespace(
        sources=_FakeSources(_FakeDB(factory), records, scope),
        get_all_providers=lambda: [provider],
        llm_generate=judge,
        companion_configuration={
            "proactive": {"quiet_hours_start": 0, "quiet_hours_end": 8}
        },
    )
    context.companion_hooks = SimpleNamespace(context=context, active=True)
    event, _ = _make_event(sender_id="2", bot_id="42", group_id="123", message_id="12")
    admission = GroupAdmission(
        context.companion_hooks, scope, event.unified_msg_origin, "12", "r"
    )
    event.set_extra("_companion_group_admission", admission)
    hour = 12
    monkeypatch.setattr(
        "astrbot.core.companion.participation._resolve_local_now",
        lambda *_: datetime(2026, 12, 14, hour),
    )
    try:
        assert await should_join_group(event, admission)
        judge.assert_awaited_once()
        judge.return_value = LLMResponse(role="assistant", completion_text="LISTEN")
        assert not await should_join_group(event, admission)
        records["9", "r"]["delivery_kind"] = "parser_notice"
        records["11", "r"]["origin_sources"] = [{"message_id": "10", "revision": "r"}]
        records["12", "r"].update(text="", assets=[{"kind": "Image"}])
        event.get_message_str = lambda: ""
        event.get_messages = lambda: [Image.fromURL("https://example.org/example.png")]
        assert not await should_join_group(event, admission)
        excerpt = json.loads(judge.call_args.kwargs["prompt"].split("\n\n")[0])
        assert excerpt[-1]["has_media"] and excerpt[-1]["new"]
        assert all(item["text"] != "turn 9" for item in excerpt)
        assert excerpt[-2]["replies"] == [excerpt[-3]["line"]]
        judge.return_value = LLMResponse(role="assistant", completion_text="JOIN")
        assert await should_join_group(event, admission)
        records["12", "r"].update(text="继续", assets=[])
        event.get_message_str = lambda: "继续"
        event.get_messages = lambda: []
        judge.reset_mock()
        hour = 1
        assert not await should_join_group(event, admission)
        event.get_messages = lambda: [Reply(id="11", sender_id="42")]
        records["12", "r"]["reply_to"] = ["11"]
        assert await should_join_group(event, admission)
        records["11", "r"]["delivery_kind"] = "parser_notice"
        assert not await should_join_group(event, admission)
        records["11", "r"]["state"] = "unavailable"
        assert not await should_join_group(event, admission)
        records["12", "r"]["reply_to"] = ["10"]
        assert not await should_join_group(event, admission)
        judge.assert_not_awaited()
    finally:
        await engine.dispose()


def test_select_nearby_group_keys_window_and_media():
    visible = []
    # 15 messages within 600s (one is media-only, one is bot reply) plus 1 message >600s old
    visible.append((("old", "r0"), {"source_kind": "platform_message", "occurred_at": 300.0, "text": "too old"}))
    for i in range(1, 15):
        visible.append((
            (f"m{i}", f"r{i}"),
            {
                "source_kind": "platform_message",
                "occurred_at": 500.0 + i * 20.0,
                "text": "" if i == 10 else f"msg {i}",
                "assets": [{"kind": "Image", "position": 0}] if i == 10 else [],
            },
        ))
    visible.append((("bot1", "rb"), {"source_kind": "protocol_accepted", "occurred_at": 810.0, "text": "bot msg"}))
    own = [{"source_kind": "platform_message", "occurred_at": 850.0, "text": "current"}]
    visible.append((("cur", "rc"), own[0]))

    keys = _select_nearby_group_keys(visible, len(visible) - 1, own)
    assert len(keys) == 12
    assert ("old", "r0") not in keys
    assert ("bot1", "rb") not in keys
    assert ("m10", "r10") in keys  # media-only message preserved
    assert keys[0] == ("m3", "r3")
    assert keys[-1] == ("m14", "r14")


@pytest.mark.asyncio
async def test_should_join_group_timeout_defaults_listen_and_same_speaker_uses_judge(
    monkeypatch,
):
    monkeypatch.setattr(
        "astrbot.core.companion.participation._resolve_local_now",
        lambda _context, _event: datetime(2025, 1, 1, 14),
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SourceHead.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    db = _FakeDB(session_factory)

    scope = '["aiocqhttp","default","100000002","GroupMessage","369028300"]'
    bot_id = "100000002"
    records = {
        ("m1", "r1"): {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "3087694633",
            "sender_name": "飞行雪绒",
            "occurred_at": 1000.0,
            "text": "不是，这家叙拉古是什么玩意儿？",
            "mentions": [],
            "reply_to": [],
            "assets": [],
        },
        ("b1", "rb1"): {
            "state": "available",
            "source_kind": "protocol_accepted",
            "sender_id": bot_id,
            "occurred_at": 1005.0,
            "origin_source": {"message_id": "m1", "revision": "r1"},
            "text": "又被叙拉古恶心到了吗",
            "mentions": [],
            "reply_to": [],
            "assets": [],
        },
        ("m2", "r2"): {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "483983469",
            "sender_name": "纸鸢",
            "occurred_at": 1615.0,  # 10 min after bot reply!
            "text": "没仇白",
            "mentions": [],
            "reply_to": [],
            "assets": [],
        },
        ("m3", "r3"): {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "3087694633",
            "sender_name": "飞行雪绒",
            "occurred_at": 1020.0,  # 15s after bot reply to SAME speaker!
            "text": "难绷",
            "mentions": [],
            "reply_to": [],
            "assets": [],
        },
    }
    async with session_factory() as s:
        for sid, rev in [("m1", "r1"), ("b1", "rb1"), ("m2", "r2")]:
            s.add(SourceHead(scope=scope, source_id=sid, revision=rev, allowed=True, conflicted=False))
        await s.commit()

    sources = _FakeSources(db, records, scope=scope)
    fake_provider = SimpleNamespace(
        get_model=lambda: "workbuddy/kimi-k2.8-preview",
        provider_config={"id": "p_kimi"},
    )

    # Case 1: Classifier times out when previous_turn == bot (10 min ago) -> MUST return False (LISTEN)!
    captured_prompts = []
    async def slow_classify(**kwargs):
        captured_prompts.append(kwargs.get("prompt", ""))
        await asyncio.sleep(5)
        return LLMResponse(role="assistant", completion_text="JOIN")

    ctx = SimpleNamespace(
        sources=sources,
        companion_configuration={},
        get_all_providers=lambda: [fake_provider],
        llm_generate=slow_classify,
        get_config=lambda umo=None: {},
    )
    owner = SimpleNamespace(context=ctx, active=True)
    ctx.companion_hooks = owner
    ev2, extras2 = _make_event(sender_id="483983469", group_id="369028300", text="没仇白", message_id="m2")
    adm2 = GroupAdmission(owner=owner, scope=scope, origin=ev2.unified_msg_origin, source_id="m2", revision="r2")
    ev2.set_extra("_companion_group_admission", adm2)

    # Use short deadline by monkeypatching _REASONING_CLASSIFIER_TIMEOUT_SECONDS
    import astrbot.core.companion.participation as part_mod
    orig_r_timeout = part_mod._REASONING_CLASSIFIER_TIMEOUT_SECONDS
    orig_g_timeout = part_mod._GROUP_JUDGE_TIMEOUT_SECONDS
    part_mod._REASONING_CLASSIFIER_TIMEOUT_SECONDS = 0.08
    part_mod._GROUP_JUDGE_TIMEOUT_SECONDS = 0.08
    try:
        joined_timeout = await should_join_group(ev2, adm2)
    finally:
        part_mod._REASONING_CLASSIFIER_TIMEOUT_SECONDS = orig_r_timeout
        part_mod._GROUP_JUDGE_TIMEOUT_SECONDS = orig_g_timeout
    assert joined_timeout is False
    assert captured_prompts and "距今已约 10 分钟未在本群发言" in captured_prompts[0]

    # Case 2: Same speaker follows up 15s after bot reply -> MUST consult judge (NOT blind local join!)
    async with session_factory() as s:
        await s.execute(SourceHead.__table__.delete())
        for sid, rev in [("m1", "r1"), ("b1", "rb1"), ("m3", "r3")]:
            s.add(SourceHead(scope=scope, source_id=sid, revision=rev, allowed=True, conflicted=False))
        await s.commit()

    judge_called = []
    async def listen_classify(**kwargs):
        judge_called.append(kwargs.get("prompt", ""))
        return LLMResponse(role="assistant", completion_text="LISTEN")

    ctx.llm_generate = listen_classify
    ev3, _ = _make_event(sender_id="3087694633", group_id="369028300", text="难绷", message_id="m3")
    adm3 = GroupAdmission(owner=owner, scope=scope, origin=ev3.unified_msg_origin, source_id="m3", revision="r3")
    ev3.set_extra("_companion_group_admission", adm3)
    joined_same = await should_join_group(ev3, adm3)
    assert len(judge_called) == 1
    assert joined_same is False

    # Case 3: DirectAdmission in group loads nearby group context!
    direct_ev, _ = _make_event(sender_id="100000001", group_id="369028300", text="他说MC", message_id="m3")
    direct_adm = DirectAdmission(
        owner=owner,
        scope=scope,
        origin=direct_ev.unified_msg_origin,
        source_id="m3",
        revision="r3",
        actor_id="100000001",
        handler=object(),
    )
    nearby = await load_direct_group_nearby_refs(direct_ev, direct_adm)
    assert ("m1", "r1") in nearby
    assert ("b1", "rb1") not in nearby  # bot protocol_accepted excluded from platform_message nearby

    # Private DirectAdmission returns ()
    priv_ev, _ = _make_event(sender_id="100000001", group_id="", text="hi", message_id="m3")
    assert await load_direct_group_nearby_refs(priv_ev, direct_adm) == ()

    # Case 4: Classifier returning error when previous_turn == bot also defaults to False (LISTEN)
    async def bad_classify(**kwargs):
        return LLMResponse(role="err", completion_text="bad")

    ctx.llm_generate = bad_classify
    joined_err = await should_join_group(ev3, adm3)
    assert joined_err is False

    # Case 5: Direct QQ reply to bot still returns True immediately without calling classifier
    records[("m4", "r4")] = {
        "state": "available",
        "source_kind": "platform_message",
        "sender_id": "483983469",
        "sender_name": "纸鸢",
        "occurred_at": 1030.0,
        "text": "你说得对",
        "mentions": [],
        "reply_to": ["b1"],
        "assets": [],
    }
    async with session_factory() as s:
        s.add(SourceHead(scope=scope, source_id="m4", revision="r4", allowed=True, conflicted=False))
        await s.commit()
    called_reply = []
    async def fail_if_called(**kwargs):
        called_reply.append(kwargs)
        return LLMResponse(role="assistant", completion_text="LISTEN")
    ctx.llm_generate = fail_if_called
    ev4, _ = _make_event(sender_id="483983469", group_id="369028300", text="你说得对", message_id="m4")
    adm4 = GroupAdmission(owner=owner, scope=scope, origin=ev4.unified_msg_origin, source_id="m4", revision="r4")
    ev4.set_extra("_companion_group_admission", adm4)
    assert await should_join_group(ev4, adm4) is True
    assert called_reply == []
    await engine.dispose()


def test_prepared_source_preserves_reply_to_and_occurred_at():
    src = {
        "revision": "rev1",
        "sender_id": "88189588",
        "sender_name": "福生玄黄天尊",
        "mentions": ["2939306772"],
        "text": "其实我家其他房间都是正常的网速",
        "reply_to": ["-375146403"],
        "occurred_at": 1796699630,
        "assets": [],
    }
    ps = PreparedSource.from_source("-365942776", src)
    assert ps.reply_to == ("-375146403",)
    assert ps.occurred_at == 1796699630.0
    # Backwards-compatible positional construction still works
    legacy = PreparedSource("id1", "r1", "u1", (), "hi")
    assert legacy.reply_to == ()
    assert legacy.occurred_at is None


@pytest.mark.asyncio
async def test_silent_turn_does_not_append_think_only_or_save_group_history():
    # 1. ToolLoopAgentRunner skips think-only assistant message on intentional silence
    ev_grp, _ = _make_event(group_id="655127877")
    ev_grp.set_extra("llm_silent_turn", True)
    runner = object.__new__(ToolLoopAgentRunner)
    runner.final_llm_resp = None
    runner._transition_state = lambda state: None
    runner.stats = SimpleNamespace(end_time=0.0)
    runner.run_context = SimpleNamespace(
        context=SimpleNamespace(event=ev_grp),
        messages=[Message(role="user", content=[TextPart(text="60w方块")])],
    )
    runner._resolve_unconsumed_follow_ups = lambda: None
    runner.agent_hooks = SimpleNamespace(on_agent_done=AsyncMock())

    silent_resp = LLMResponse(
        role="assistant",
        completion_text="",
        reasoning_content="Just side chat, stay silent.",
    )
    await runner._complete_with_assistant_response(silent_resp)
    assert len(runner.run_context.messages) == 1
    assert runner.run_context.messages[0].role == "user"

    # Non-silent turn WITH reasoning + public text still appends assistant message
    ev_grp.set_extra("llm_silent_turn", False)
    spoken_resp = LLMResponse(
        role="assistant",
        completion_text="喵~",
        reasoning_content="Thinking...",
    )
    await runner._complete_with_assistant_response(spoken_resp)
    assert len(runner.run_context.messages) == 2
    assert runner.run_context.messages[1].role == "assistant"

    # 2. InternalAgentSubStage._save_to_history skips saving group silent turn, keeps private silent turn
    stage = object.__new__(InternalAgentSubStage)
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    req = ProviderRequest(prompt="test")
    req.conversation = SimpleNamespace(cid="cid-1", token_usage=100)
    req.tool_calls_result = []

    # Group silent turn -> update_conversation called WITHOUT history (or only token_usage)
    ev_grp.set_extra("llm_silent_turn", True)
    await stage._save_to_history(
        ev_grp,
        req,
        LLMResponse(role="assistant", completion_text=""),
        [Message(role="user", content=[TextPart(text="那之后要不要玩一点整合包")])],
        SimpleNamespace(),
    )
    assert stage.conv_manager.update_conversation.await_count == 1
    call_kwargs = stage.conv_manager.update_conversation.await_args.kwargs
    assert "history" not in call_kwargs

    # Private silent turn -> keeps saving user message into history
    stage.conv_manager.update_conversation.reset_mock()
    ev_priv, _ = _make_event(group_id="", sender_id="100000001")
    ev_priv.set_extra("llm_silent_turn", True)
    await stage._save_to_history(
        ev_priv,
        req,
        LLMResponse(role="assistant", completion_text=""),
        [Message(role="user", content=[TextPart(text="等等我先发完")])],
        SimpleNamespace(),
    )
    assert stage.conv_manager.update_conversation.await_count == 1
    call_kwargs_priv = stage.conv_manager.update_conversation.await_args.kwargs
    assert "history" in call_kwargs_priv and len(call_kwargs_priv["history"]) == 1


def test_prompt_instructions_have_tightened_guards():
    assert "一律 LISTEN" not in _GROUP_JOIN_SYSTEM_PROMPT
    assert "交给当前人格决定是否回复" in _GROUP_JOIN_SYSTEM_PROMPT
    assert "无文字说明的纯图片/表情包" in _GROUP_JOIN_SYSTEM_PROMPT
    for prompt in (LIVE_REPLY_CHANNEL_INSTRUCTION, REPLY_CHANNEL_INSTRUCTION):
        assert "instead of guessing" in prompt
        assert "Group admission does not require a reply" in prompt
        assert "meaningful exchanges" not in prompt
        assert "stay silent (" not in prompt


@pytest.mark.asyncio
async def test_companion_hooks_prepare_injects_enriched_nearby_for_direct_group_mention():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SourceHead.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    db = _FakeDB(session_factory)

    scope = '["aiocqhttp","default","100000002","GroupMessage","655127877"]'
    records = {
        ("m_ask", "r_ask"): {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "2939306772",
            "sender_name": "今朝为上",
            "occurred_at": 1796699529,
            "text": "什么宽带套餐?",
            "mentions": [],
            "reply_to": [],
            "assets": [],
            "revision": "r_ask",
        },
        ("m_ans", "r_ans"): {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "88189588",
            "sender_name": "福生玄黄天尊",
            "occurred_at": 1796699630,
            "text": "其实我家其他房间都是正常的网速",
            "mentions": ["2939306772"],
            "reply_to": ["m_ask"],
            "assets": [],
            "revision": "r_ans",
        },
        ("m_img", "r_img"): {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "100000001",
            "sender_name": "OwnerUser",
            "occurred_at": 1796699635,
            "text": "",
            "mentions": [],
            "reply_to": [],
            "assets": [{"kind": "Image", "position": 0}],
            "revision": "r_img",
        },
        ("m_cur", "r_cur"): {
            "state": "available",
            "source_kind": "platform_message",
            "sender_id": "100000001",
            "sender_name": "OwnerUser",
            "occurred_at": 1796699640,
            "text": "他说MC",
            "mentions": ["100000002"],
            "reply_to": [],
            "assets": [],
            "revision": "r_cur",
        },
    }
    async with session_factory() as s:
        for sid, rev in [("m_ask", "r_ask"), ("m_ans", "r_ans"), ("m_img", "r_img"), ("m_cur", "r_cur")]:
            s.add(SourceHead(scope=scope, source_id=sid, revision=rev, allowed=True, conflicted=False))
        await s.commit()

    sources = _FakeSources(db, records, scope=scope)
    ctx = SimpleNamespace(sources=sources)
    ev, _ = _make_event(sender_id="100000001", group_id="655127877", text="他说MC", message_id="m_cur")
    ev.is_at_or_wake_command = True
    ev.set_extra("_trace_persona_id", "Gemini")
    ev.set_extra("_companion_group_admission", None)

    # Invoke CompanionHooks._prepare end-to-end with mocked companion authority!
    import astrbot.core.companion_hooks as hooks_mod
    from astrbot.core.companion.evidence import PreparedCompanionInput

    captured_nearby = []

    async def fake_prepare(event, *, source_ids=(), nearby_refs=()):
        captured_nearby.append(nearby_refs)
        # Intentionally place m_ask BEFORE m_ans and OMIT a revoked ref to test order & skip
        ordered = [("m_cur", "r_cur"), ("m_ask", "r_ask"), ("m_ans", "r_ans"), ("m_img", "r_img")]
        srcs = tuple(PreparedSource.from_source(sid, records[(sid, rev)]) for sid, rev in ordered)
        return PreparedCompanionInput(domain="d_grp", current_id="m_cur", sources=srcs)

    fake_companion = SimpleNamespace(
        prepare=fake_prepare,
        recall=AsyncMock(return_value=[]),
        affect=AsyncMock(return_value={}),
        read_recent_diaries=AsyncMock(return_value=[]),
        interruptions=AsyncMock(return_value=[]),
        core=SimpleNamespace(blocks=AsyncMock(return_value=[])),
        dossier=SimpleNamespace(injected_view=AsyncMock(return_value=None)),
        read_reflections=AsyncMock(return_value={"reflections": [], "source_refs": ()}),
        database=db,
    )
    ctx.companion = fake_companion
    ctx.companion_configuration = {"memory": {"memory_injection": {"enabled": False}}}
    ctx.get_config = lambda umo=None: {"timezone": "Asia/Shanghai"}
    hooks = CompanionHooks(ctx)
    ctx.companion_hooks = hooks
    # Bind owner on DirectAdmission to hooks so direct_admission(ev) sees it
    direct_adm_bound = DirectAdmission(
        owner=hooks,
        scope=scope,
        origin=ev.unified_msg_origin,
        source_id="m_cur",
        revision="r_cur",
        actor_id="100000001",
        handler=object(),
    )
    ev.set_extra("_companion_direct_admission", direct_adm_bound)

    req = ProviderRequest(prompt="他说MC")
    req.conversation = SimpleNamespace(cid="cid-g", history="[]")
    req.context_source_ids = ()
    req.image_urls = []
    req.extra_user_content_parts = []
    req.prepared_image_sources = {}

    orig_direct = hooks_mod.direct_admission
    hooks_mod.direct_admission = lambda e: direct_adm_bound if e is ev else None
    try:
        await hooks._prepare(ev, req, asyncio.Event(), ())
    finally:
        hooks_mod.direct_admission = orig_direct

    assert captured_nearby == [(("m_ask", "r_ask"), ("m_ans", "r_ans"), ("m_img", "r_img"))]
    nearby_parts = [
        p.text for p in req.extra_user_content_parts
        if isinstance(p, TextPart) and p.text.startswith("[Nearby group conversation]\n")
    ]
    assert len(nearby_parts) == 1
    assert any(
        isinstance(p, TextPart) and p.text.startswith("[Nearby group conversation]\n") and p._no_save
        for p in req.extra_user_content_parts
    )
    lines = nearby_parts[0].split("\n", 1)[1].splitlines()
    assert len(lines) == 3
    assert "id=m_ask" in lines[0] and "id=m_ans" in lines[1] and "id=m_img" in lines[2]
    assert "福生玄黄天尊" in lines[1]
    assert "提及:2939306772" in lines[1]
    assert "回复:m_ask:今朝为上(2939306772)" in lines[1]
    assert "[图片]" in lines[2]
    assert re.match(r"^- \[\d{2}:\d{2}:\d{2}\] ", lines[0])
    assert all('"sender_id"' not in line and not line.startswith("{") for line in lines)
    await engine.dispose()
